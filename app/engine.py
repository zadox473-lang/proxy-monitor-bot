"""Decision engine: target normalising, checking, consecutive-fail state machine, confirmation, story timer."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from typing import Awaitable, Callable

from . import avatars, providers
from .config import cfg
from .db import DB
from .proxies import ProxyPool
from .providers import Outcome
from .userbot import Userbot

log = logging.getLogger(__name__)

# (platform, ttype) -> default interval minutes
DEFAULT_IV = {
    ("instagram", "account"): 5, ("instagram", "reel"): 15, ("instagram", "story"): 15,
    ("instagram", "verify"): 30,
    ("facebook", "account"): 15, ("facebook", "reel"): 30,
    ("tiktok", "account"): 10, ("tiktok", "reel"): 30,
    ("telegram", "channel"): 10, ("telegram", "bot"): 15,
    ("snapchat", "account"): 10, ("x", "account"): 10, ("youtube", "account"): 15,
    ("github", "account"): 15, ("pinterest", "account"): 15,
}
# services that become usable as soon as the admin adds an API for them (Admin Panel -> Private APIs)
NEW_SERVICES = ("snapchat", "x", "youtube", "github", "pinterest")
MAIN_APIS = ("socialcrawl", "hasdata", "apify")          # paid / limited: only ever asked to CONFIRM a ban
CANARY = {"instagram": "instagram", "tiktok": "tiktok", "facebook": "facebook"}   # a profile that certainly exists
SERVICE_NAME = {"snapchat": "Snapchat", "x": "X (Twitter)", "youtube": "YouTube", "github": "GitHub", "pinterest": "Pinterest"}
_SVC = {   # url regex (captures the handle), handle regex, example
    "snapchat": (r"snapchat\.com/(?:add/|@)?([A-Za-z0-9._-]+)", r"[A-Za-z][A-Za-z0-9._-]{2,14}", "username"),
    "x": (r"(?:x|twitter)\.com/@?([A-Za-z0-9_]+)", r"[A-Za-z0-9_]{1,15}", "@username"),
    "youtube": (r"youtube\.com/@([A-Za-z0-9._-]+)", r"[A-Za-z0-9._-]{3,30}", "@handle"),
    "github": (r"github\.com/([A-Za-z0-9-]+)", r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", "username"),
    "pinterest": (r"pinterest\.[a-z.]+/([A-Za-z0-9_]+)", r"[A-Za-z0-9_]{3,30}", "username"),
}
SUPPORTED = set(DEFAULT_IV)
# shown in bot but not possible with current APIs (no endpoint exists in docs)
UNSUPPORTED_NOTE = {
    ("facebook", "story"): "Facebook story: no API endpoint is currently available (not listed in the SocialCrawl/HasData docs). Coming soon.",
    ("tiktok", "story"): "TikTok story: no API endpoint is currently available (not listed in the SocialCrawl docs). Coming soon.",
}
DOWN_STATES = {"banned", "private", "inaccessible", "restricted"}     # keep watching -> "back online"
FINISHED_STATES = {"deleted", "removed_early", "expired"}              # nothing more to watch
STORY_LIFETIME = 24 * 3600
IG_EPOCH_MS = 1314220021721

Event = Callable[..., Awaitable[None]]


# ------------------------------------------------------------------ normalising user input
def story_posted_at(story_id: str) -> float | None:
    """Instagram media ids embed the creation time (ms since IG epoch, bits >> 23)."""
    try:
        ts = ((int(story_id) >> 23) + IG_EPOCH_MS) / 1000
    except (ValueError, OverflowError):
        return None
    now = time.time()
    return ts if now - STORY_LIFETIME - 7200 <= ts <= now + 600 else None


def _normalize_service(p: str, raw: str) -> dict:
    url_rx, name_rx, ex = _SVC[p]
    m = re.search(url_rx, raw, re.I)
    u = (m.group(1) if m else raw).lstrip("@").strip("/ ")
    if not re.fullmatch(name_rx, u):
        raise ValueError(f"Invalid {SERVICE_NAME[p]} {ex}.")
    return {"norm": u.lower(), "value": u, "display": f"@{u}", "meta": {}}


def normalize_target(platform: str, ttype: str, raw: str) -> dict:
    """-> {norm, value, display, meta}. Raises ValueError(user-facing message)."""
    raw = raw.strip()
    if not raw:
        raise ValueError("Input is empty.")
    if (platform, ttype) not in SUPPORTED:
        raise ValueError(UNSUPPORTED_NOTE.get((platform, ttype), "This type is not supported."))

    if platform == "instagram" and ttype == "account":
        m = re.search(r"instagram\.com/([A-Za-z0-9._]+)", raw)
        u = (m.group(1) if m else raw).lstrip("@").strip("/ ").lower()
        if not re.fullmatch(r"[a-z0-9._]{1,30}", u) or u in ("p", "reel", "reels", "stories", "explore"):
            raise ValueError("Invalid Instagram username. Example: eluvieon")
        return {"norm": u, "value": u, "display": f"@{u}", "meta": {}}

    if platform == "instagram" and ttype == "verify":
        return normalize_target("instagram", "account", raw)           # same username rules

    if platform == "instagram" and ttype == "reel":
        m = re.search(r"instagram\.com/(?:[A-Za-z0-9._]+/)?(?:reels?|p|tv)/([A-Za-z0-9_-]+)", raw)
        if not m:
            raise ValueError("Invalid Reel link. Example: https://www.instagram.com/reel/XXXXXXXX/")
        code = m.group(1)
        return {"norm": code, "value": f"https://www.instagram.com/reel/{code}/", "display": f"reel/{code}", "meta": {}}

    if platform == "instagram" and ttype == "story":
        m = re.search(r"instagram\.com/stories/([A-Za-z0-9._]+)/(\d+)", raw)
        if not m:
            raise ValueError("The story link must include the story ID.\nExample: https://www.instagram.com/stories/username/3123456789012345678/")
        handle, sid = m.group(1).lower(), m.group(2)
        posted = story_posted_at(sid)
        estimated = posted is None
        start = posted or time.time()
        meta = {"handle": handle, "story_id": sid, "posted_at": start,
                "expires_at": start + STORY_LIFETIME, "estimated": estimated}
        return {"norm": sid, "value": f"https://www.instagram.com/stories/{handle}/{sid}/",
                "display": f"@{handle} story", "meta": meta}

    if platform == "tiktok" and ttype == "account":
        m = re.search(r"tiktok\.com/@([A-Za-z0-9._]+)", raw)
        u = (m.group(1) if m else raw).lstrip("@").strip("/ ").lower()
        if not re.fullmatch(r"[a-z0-9._]{1,24}", u):
            raise ValueError("Invalid TikTok username. Example: @username")
        return {"norm": u, "value": u, "display": f"@{u}", "meta": {}}

    if platform == "tiktok" and ttype == "reel":
        if not re.search(r"(tiktok\.com|vm\.tiktok\.com|vt\.tiktok\.com)/", raw):
            raise ValueError("Send a TikTok video link (tiktok.com/@user/video/...)")
        url = raw.split("?")[0].rstrip("/")
        return {"norm": url.lower(), "value": url, "display": "tiktok video", "meta": {}}

    if platform == "facebook" and ttype == "account":
        if re.search(r"(facebook\.com|fb\.com)/", raw):
            url = raw.split("#")[0]
            if "profile.php" not in url:
                url = url.split("?")[0]
            url = url.rstrip("/")
        else:
            name = raw.lstrip("@").strip("/ ")
            if not re.fullmatch(r"[A-Za-z0-9.\-]{3,80}", name):
                raise ValueError("Send a Facebook profile/page URL or username.")
            url = f"https://www.facebook.com/{name}"
        return {"norm": url.lower(), "value": url, "display": url.split("facebook.com/")[-1][:40], "meta": {}}

    if platform == "facebook" and ttype == "reel":
        if not re.search(r"(facebook\.com|fb\.com|fb\.watch)/", raw):
            raise ValueError("Send a Facebook reel/video link.")
        url = raw.split("#")[0].split("?")[0].rstrip("/")
        return {"norm": url.lower(), "value": url, "display": "facebook reel", "meta": {}}

    if platform == "telegram" and ttype == "channel":
        m = re.search(r"(?:t\.me|telegram\.me)/(?:\+|joinchat/)([A-Za-z0-9_-]+)", raw)
        if m:
            h = m.group(1)
            return {"norm": "+" + h, "value": f"https://t.me/+{h}", "display": "invite link", "meta": {"invite": h}}
        m = re.search(r"(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,31})", raw)
        u = (m.group(1) if m else raw).lstrip("@").strip("/ ")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", u):
            raise ValueError("Invalid channel username. Example: @example_channel")
        return {"norm": u.lower(), "value": u, "display": f"@{u}", "meta": {}}

    if platform == "telegram" and ttype == "bot":
        m = re.search(r"(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{2,31})", raw)
        u = (m.group(1) if m else raw).lstrip("@").strip("/ ")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,31}", u) or not u.lower().endswith("bot"):
            raise ValueError("Invalid bot username (it must end with 'bot'). Example: @example_bot")
        return {"norm": u.lower(), "value": u, "display": f"@{u}", "meta": {}}

    if platform in NEW_SERVICES and ttype == "account":
        return _normalize_service(platform, raw)

    raise ValueError("Unsupported")


class Engine:
    def __init__(self, db: DB, proxies: ProxyPool, userbot: Userbot):
        self.db, self.proxies, self.userbot = db, proxies, userbot
        self.on_event: Event | None = None          # async (target, event, outcome, extra)
        self.on_check: Callable[..., Awaitable[None]] | None = None   # async (target, outcome, info) after EVERY check
        self.on_admin_alert: Callable[[str, str], Awaitable[None]] | None = None
        self._health: dict[str, tuple[float, bool]] = {}      # source -> (checked at, answered correctly for a known-live profile)

    # ------------------------------------------------------------ settings
    async def interval_seconds(self, platform: str, ttype: str, owner_id: int | None = None) -> int:
        if owner_id:                                              # a personal interval set by the admin for this user
            try:
                cu = await self.db.one("SELECT interval FROM user_custom WHERE tg_id=? AND interval IS NOT NULL", (owner_id,))
            except Exception:
                cu = None
            if cu:
                return max(60, int(cu["interval"]) * 60)
        mins = await self.db.sget_int(f"iv.{platform}.{ttype}", DEFAULT_IV.get((platform, ttype), 10))
        return max(60, mins * 60)

    async def _flag(self, key: str, default: str = "1") -> bool:
        return (await self.db.sget(key, default)) == "1"

    async def _canary_ok(self, name: str, fn) -> bool:
        """Does this source still give a normal answer for a profile that certainly exists? Cached (10 min ok / 2 min failed).
        This is what stops a broken API or a blocked proxy from being read as 'the account is banned'."""
        now = time.time()
        c = self._health.get(name)
        if c and now - c[0] < (600 if c[1] else 120):
            return c[1]
        try:
            ok = (await fn()).kind == "ok"
        except Exception:
            ok = False
        self._health[name] = (now, ok)
        return ok

    async def _need(self, key: str) -> int:
        return max(1, await self.db.sget_int(key, 2))

    async def alert_admin(self, key: str, text: str) -> None:
        if self.on_admin_alert:
            try:
                await self.on_admin_alert(key, text)
            except Exception:
                pass

    # ------------------------------------------------------------ low level checks
    async def _private_url(self, platform: str) -> str:
        if platform == "instagram":
            return await self.db.sget("private_api_url", cfg.PRIVATE_IG_API) or ""
        return await self.db.sget(f"private_api.{platform}") or ""

    async def _private_ig(self, username: str) -> Outcome:
        return await self._private("instagram", username)

    async def _private_urls(self, platform: str) -> list[str]:
        """Your own APIs of a service in check order: API 1, then API 2."""
        urls = [await self._private_url(platform), await self.db.sget(f"private_api2.{platform}") or ""]
        return [u for u in urls if u]

    async def active_services(self) -> set[str]:
        """New services that have at least one API (they stop being 'coming soon')."""
        return {p for p in NEW_SERVICES if await self._private_urls(p)}

    async def _attempts(self, platform: str) -> int:
        return 1 if len(await self._private_urls(platform)) > 1 else 2      # one API: 2 tries; two APIs: API 1 then API 2

    async def _own_api(self, platform: str, norm: str) -> Outcome:
        n = await self._attempts(platform)
        o = Outcome("error", "private_api", detail="no API answered")
        for i in range(n):
            o = await self._private(platform, norm)
            if o.kind == "ok":
                return o
            if i == 0 and n > 1:
                await asyncio.sleep(1.5)
        return o

    async def _private(self, platform: str, username: str) -> Outcome:
        """API 1, then API 2. First 'ok' wins; otherwise the most informative failure (suspect beats error)."""
        urls = await self._private_urls(platform) or [""]
        best: Outcome | None = None
        for i, url in enumerate(urls):
            o = await self._private_call(url, username)
            if i > 0 and o.source == "private_api":
                o.source = "private_api2"
            canary = CANARY.get(platform)
            if o.kind == "suspect" and canary and username.lower() != canary:
                if not await self._canary_ok("api:" + url, lambda u=url, cn=canary: self._private_call(u, cn)):
                    await self.alert_admin("apidown:" + url[:60], f"⚠️ A private API ({url.split('/')[2] if '//' in url else url}) is not answering correctly, "
                                           f"even for a profile that exists. It is skipped until it recovers.")
                    o = Outcome("error", o.source, detail=f"API looks down (known-live check failed): {o.detail}")
            if o.kind == "ok":
                return o
            if best is None or (o.kind == "suspect" and best.kind != "suspect"):
                best = o
        return best

    async def _private_call(self, url: str, username: str) -> Outcome:
        if await self.db.sget("private_api_use_proxy", "0") != "1":
            return await providers.private_ig(url, username, None)
        tried: list[str] = []
        for _ in range(3):
            px = await self.proxies.pick(exclude=tried)
            if not px:
                break
            tried.append(px)
            o = await providers.private_ig(url, username, px)
            if o.kind == "error" and o.detail.startswith("transport"):
                await self.proxies.mark(px, False, err=o.detail)       # proxy fault, not the account's
                continue
            await self.proxies.mark(px, True)
            return o
        return await providers.private_ig(url, username, None)         # all proxies bad -> direct

    # ------------------------------------------------------------ Instagram account pipeline
    async def _ig_proxy(self, username: str) -> Outcome:
        """Step 1: Instagram's public profile through your proxies (free). Up to 3 different proxies."""
        tried: list[str] = []
        last = Outcome("error", "proxy_check", detail="no working proxy")
        for _ in range(3):
            px = await self.proxies.pick(exclude=tried)
            if not px:
                break
            tried.append(px)
            o = await providers.ig_via_proxy(username, px)
            if o.kind == "error":
                await self.proxies.mark(px, False, err=o.detail)
                last = o
                continue
            await self.proxies.mark(px, True)
            if o.kind == "suspect" and username.lower() != CANARY["instagram"]:
                if not await self._canary_ok("proxy", lambda p=px: providers.ig_via_proxy(CANARY["instagram"], p)):
                    last = Outcome("error", "proxy_check", detail="proxies cannot see Instagram right now (known-live check failed)")
                    continue
            return o
        return last

    async def ig_pipeline_steps(self, username: str, stop_at_ok: bool = True) -> list[tuple[str, Outcome]]:
        """The free steps in order: proxies -> profile bot (Telegram UB) -> your private APIs. Used by the checker and by the admin test."""
        steps: list[tuple[str, Outcome]] = []
        if await self._flag("pipe_proxy") and (await self.proxies.stats())["alive"]:
            o = await self._ig_proxy(username)
            steps.append(("Proxies", o))
            if o.kind == "ok" and stop_at_ok:
                return steps
        if await self._flag("pipe_pbot", "0") and getattr(self.userbot, "client", None):
            from . import profilebot
            o = await profilebot.probe(self.userbot, self.db, username)
            steps.append(("Profile bot", o))
            if o.kind == "ok" and stop_at_ok:
                return steps
        o = await self._private_ig(username)
        steps.append(("Private APIs", o))
        return steps

    async def ig_account_check(self, username: str) -> Outcome:
        """Any step that sees the profile => it exists (this also detects UNBAN, no paid API involved).
        Only when every step failed to see it does the result become 'suspect' (=> consecutive fails => main-API confirmation)."""
        steps = await self.ig_pipeline_steps(username)
        for _, o in steps:
            if o.kind == "ok":
                return o
        negs = [(n, o) for n, o in steps if o.kind == "suspect"]
        if negs:
            return Outcome("suspect", negs[0][1].source, detail=" | ".join(f"{n}: {o.detail}" for n, o in negs)[:300])
        last = steps[-1][1]
        return Outcome("error", last.source, detail=" | ".join(f"{n}: {o.kind} {o.detail}" for n, o in steps)[:300])

    async def run_check(self, t: dict) -> Outcome:
        p, ty = t["platform"], t["ttype"]
        meta = json.loads(t.get("meta") or "{}")
        sc = await self.db.sget("key_socialcrawl")
        no_key = Outcome("error", "socialcrawl", detail="SocialCrawl key not set (Admin Panel → Settings)")

        if (p, ty) == ("instagram", "account"):
            return await self.ig_account_check(t["norm"])
        if (p, ty) == ("instagram", "verify"):
            # blue-tick watch: the Profile Bot (through the userbot) first, then your private API (2 attempts), paid APIs only if both fail
            from . import profilebot
            if await profilebot.enabled(self.db):
                pb = await profilebot.probe(self.userbot, self.db, t["norm"], need_verified=True)
                if pb.kind == "ok" and (pb.data or {}).get("verified") is not None:
                    return pb
            o = await self.fetch_profile(t["norm"])
            if o.kind != "ok":
                return Outcome("error", o.source, detail=f"profile check: {o.kind} {o.detail or ''}".strip()[:150])
            if (o.data or {}).get("verified") is None:
                return Outcome("error", o.source, detail="the source did not report the verification status")
            return o
        if (p, ty) == ("instagram", "reel"):
            # Liveness: userbot -> downloader bot (stable). Details (owner/title) come from SocialCrawl at add time.
            story_bot = (await self.db.sget("story_bot")) or "instagram_load_bot"
            return await self.userbot.probe_story_via_bot(story_bot, t["value"])
        if (p, ty) == ("instagram", "story"):
            if time.time() >= meta.get("expires_at", 0):
                return Outcome("expired", "timer", detail="24h complete")
            # Stories are ALWAYS checked through the userbot + downloader bot (never the paid APIs).
            story_bot = (await self.db.sget("story_bot")) or "instagram_load_bot"
            return await self.userbot.probe_story_via_bot(story_bot, t["value"])
        if (p, ty) in (("tiktok", "account"), ("facebook", "account")):
            if await self._private_urls(p):                       # your own API 1, then API 2 (no paid fallback)
                return await self._own_api(p, t["norm"])
            return await providers.sc_profile(sc, p, t["value"]) if sc else no_key     # no own API set -> SocialCrawl is the source
        if p in NEW_SERVICES and ty == "account":
            if not await self._private_urls(p):
                return Outcome("error", "private_api", detail=f"No API set for {SERVICE_NAME[p]} (Admin Panel → Private APIs)")
            return await self._own_api(p, t["norm"])
        if (p, ty) in (("tiktok", "reel"), ("facebook", "reel")):
            return await providers.sc_content(sc, p, t["value"]) if sc else no_key
        if (p, ty) == ("telegram", "channel"):
            return await self.userbot.check_channel(t["norm"])
        if (p, ty) == ("telegram", "bot"):
            return await self.userbot.check_bot(t["norm"])
        return Outcome("error", "internal", detail=f"unsupported {p}/{ty}")

    async def main_used_today(self) -> int:
        d, _, n = (await self.db.sget("main_calls") or "").partition(":")
        return int(n) if d == time.strftime("%Y-%m-%d") and n.isdigit() else 0

    async def _main_budget(self) -> bool:
        cap = await self.db.sget_int("confirm_daily_cap", 300)
        return cap <= 0 or await self.main_used_today() < cap

    async def _main_bump(self) -> None:
        n = await self.main_used_today() + 1
        await self.db.x("INSERT INTO settings(key,value) VALUES('main_calls',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (f"{time.strftime('%Y-%m-%d')}:{n}",))          # direct write: a counter must not spam the Admin Activity log

    async def _main_order(self) -> list[str]:
        raw = (await self.db.sget("confirm_order")) or ",".join(MAIN_APIS)
        out = [x for x in raw.split(",") if x in MAIN_APIS]
        return out + [x for x in MAIN_APIS if x not in out]

    async def _main_call(self, name: str, key: str, handle: str) -> Outcome:
        await self._main_bump()
        if name == "socialcrawl":
            return await providers.sc_profile(key, "instagram", handle)
        if name == "hasdata":
            return await providers.hasdata_ig(key, handle)
        return await providers.apify_ig(key, handle)

    async def confirm(self, t: dict) -> Outcome | None:
        """Final check of a BAN with the limited APIs, in the order set by the owner (default SocialCrawl, HasData, Apify).
        None => confirmation is off or no key is set (own checks are trusted). Never used to detect an unban."""
        if t.get("platform", "instagram") != "instagram" or not await self._flag("pipe_confirm"):
            return None
        last, asked = Outcome("error", "none", detail="no confirmation provider answered"), False
        for name in await self._main_order():
            key = await self.db.sget(f"key_{name}")
            if not key:
                continue
            if not await self._main_budget():
                return Outcome("error", "none", detail="daily limit for the limited APIs reached (Admin → Check Pipeline)")
            asked = True
            o = await self._main_call(name, key, t["norm"])
            if o.kind in ("ok", "gone") or (o.kind == "private" and name == "socialcrawl"):
                return o
            last = o
        return last if asked else None

    async def fetch_profile(self, username: str) -> Outcome:
        """Profile details. ALWAYS your private API first (2 attempts); paid APIs only if both fail."""
        if await self.db.sget("profile_bot_details") == "1":       # Telegram UB (profile bot) first, if switched on
            from . import profilebot
            pb = await profilebot.probe(self.userbot, self.db, username)
            if pb.kind == "ok":
                return pb
        if await self._flag("px_profile") and await self._flag("pipe_proxy") and (await self.proxies.stats())["alive"]:
            px = await self._ig_proxy(username)                    # free, through your proxies
            if px.kind == "ok":
                return px
        o = Outcome("error", "none", detail="no provider answered")
        n_try = await self._attempts("instagram")                 # one API: 2 tries; two APIs: API 1 then API 2
        for attempt in range(n_try):
            o = await self._private_ig(username)
            log.info("fetch_profile @%s private attempt %d -> %s %s", username, attempt + 1, o.kind, (o.detail or "")[:120])
            if o.kind == "ok":
                return o
            if attempt == 0 and n_try > 1:
                await asyncio.sleep(1.5)
        for name in await self._main_order():                     # the limited APIs only if everything free failed
            key = await self.db.sget(f"key_{name}")
            if key and await self._main_budget():
                c = await self._main_call(name, key, username)
                if c.kind == "ok":
                    return c
        return o

    async def probe(self, platform: str, ttype: str, nt: dict) -> Outcome:
        """Used when adding a target: one check (+confirmation for ambiguous IG results)."""
        if (platform, ttype) == ("instagram", "account") and await self.db.sget("profile_bot_details") == "1":
            from . import profilebot
            pb = await profilebot.probe(self.userbot, self.db, nt["norm"])
            if pb.kind == "ok":
                return pb
        fake = {"platform": platform, "ttype": ttype, "norm": nt["norm"], "value": nt["value"],
                "meta": json.dumps(nt["meta"])}
        o = await self.run_check(fake)
        if (platform, ttype) == ("instagram", "reel"):
            sc = await self.db.sget("key_socialcrawl")
            d = await providers.sc_content(sc, platform, nt["value"]) if sc else None
            if o.kind == "error" and d is not None and d.kind in ("ok", "gone"):
                return d
            if o.kind == "ok" and d is not None and d.kind == "ok":
                return Outcome("ok", "socialcrawl", d.data)
            return o
        if o.kind == "suspect":
            c = await self.confirm(fake)
            if c is not None and c.kind != "error":
                return c
        return o

    # ------------------------------------------------------------ status mapping
    @staticmethod
    def status_for(t: dict, o: Outcome) -> str:
        ty = t["ttype"]
        if ty == "story":
            return "removed_early"
        if ty == "reel":
            return "deleted"
        if o.kind == "private":
            return "private"
        if o.kind in ("inaccessible", "restricted"):
            return o.kind
        return "banned"

    # ------------------------------------------------------------ main state machine
    async def process(self, target_id: int) -> dict | None:
        t = await self.db.one("SELECT * FROM targets WHERE id=?", (target_id,))
        if not t:
            return None
        o = await self.run_check(t)
        now = time.time()
        await self.db.x("INSERT INTO history(target_id,ts,kind,state,source,detail) VALUES(?,?,?,?,?,?)",
                        (t["id"], int(now), o.kind, t["status"], o.source, (o.detail or "")[:300]))

        need = await self._need("consecutive_fails")
        if t["ttype"] == "story" and o.source == "storybot" and o.kind == "gone":
            need = 1                                # the story bot said "not available" -> alert at once, no second check
        prev, fails, errs = t["status"], t["fails"], t["err_count"]
        upd: dict = {"last_check_at": int(now)}
        event: tuple[str, Outcome, dict] | None = None
        new_status = prev

        if o.kind == "error":
            errs += 1
            upd["err_count"] = errs
            if errs in (5, 50):
                await self.alert_admin(f"err:{t['platform']}:{t['ttype']}",
                                       f"⚠️ {t['platform']}/{t['ttype']} checks failing ({errs}× in a row)\n"
                                       f"Source: {o.source}\nReason: {o.detail}")
        elif o.kind == "expired":
            new_status = "expired"
            event = ("down", o, {"new_status": "expired"})
        elif o.kind == "ok":
            fails, errs = 0, 0
            upd.update(fails=0, err_count=0)
            self._snapshot(t, o, upd)
            if (o.data or {}).get("avatar"):
                await avatars.save_if_missing(t["id"], o.data["avatar"])
            if prev in DOWN_STATES:
                new_status = "active"
                event = ("back_online", o, {"downtime": now - (t["status_changed_at"] or now), "was": prev})
            else:
                ch = self._changes(t, o)
                if ch:
                    event = ("changed", o, {"changes": ch})
        elif prev in DOWN_STATES:
            pass                                    # already down: keep silently watching for recovery
        else:
            # gone / suspect / private / inaccessible / restricted
            fails += 1
            upd["fails"] = fails
            upd["err_count"] = 0
            if fails >= need:
                final: Outcome | None = o
                meta = json.loads(t.get("meta") or "{}")
                cool = await self.db.sget_int("confirm_cooldown_min", 15) * 60
                if o.kind == "suspect" and now - meta.get("cf_ok", 0) < cool:
                    final, fails = None, 0                  # a limited API said "alive" a moment ago: do not spend credits again yet
                    upd.update(fails=0)
                elif o.kind in ("suspect", "gone") and t["platform"] == "instagram" and t["ttype"] in ("account", "verify"):
                    c = await self.confirm(t)
                    if c is None:                   # confirmation is off / no key set
                        if (await self.db.sget("allow_unconfirmed", "0")) == "1":
                            final = Outcome("gone", o.source + " (unconfirmed)", detail=o.detail)
                        else:                       # an Instagram ban is NEVER announced without the final API check
                            final = None
                            await self.alert_admin("confirm_missing", f"⚠️ Possible ban for {t['value']} NOT announced: no confirmation API answered "
                                                   "(add a SocialCrawl / HasData / Apify key in API Keys, and keep Check Pipeline → Confirm ON).")
                    elif c.kind == "error":         # confirmation API failed -> retry next cycle, don't alert
                        final = None
                        await self.alert_admin("confirm_fail", f"⚠️ Confirmation API failed for {t['value']}: {c.detail}")
                    elif c.kind == "ok":            # false alarm (our API was blocked, profile exists)
                        final = None
                        fails = 0
                        upd.update(fails=0)
                        meta["cf_ok"] = int(now)
                        upd["meta"] = json.dumps(meta)
                        self._snapshot(t, c, upd)
                    else:
                        final = c
                if final is not None:
                    new_status = self.status_for(t, final)
                    event = ("down", final, {"new_status": new_status, "fails": fails})
                    o = final

        if new_status != prev:
            upd.update(status=new_status, status_changed_at=int(now))
        # --- schedule next check
        if new_status in FINISHED_STATES:
            upd["is_active"] = 0
        else:
            if new_status in DOWN_STATES:
                delay = await self.db.sget_int("recovery_minutes", 30) * 60
            elif fails > 0 and o.kind != "ok":
                delay = await self.db.sget_int("fail_retry_seconds", 60)       # re-check quickly after a fail
            else:
                delay = await self.interval_seconds(t["platform"], t["ttype"], t["owner_id"])
            upd["next_check_at"] = int(now + delay * random.uniform(0.95, 1.15))      # jitter so targets never line up
        await self.db.update("targets", t["id"], **upd)

        t2 = await self.db.one("SELECT * FROM targets WHERE id=?", (t["id"],))
        if event:
            try:                                    # the user's History screen reads this table
                ev, eo, ex = event
                code = "back_online" if ev == "back_online" else (ex.get("new_status") or "down") if ev == "down" else "changed"
                dur = ex.get("downtime") if ev == "back_online" else (now - (t["added_at"] or now) if ev == "down" else None)
                detail = "; ".join(ex.get("changes", [])) if ev == "changed" else (eo.detail or "")
                await self.db.x("INSERT INTO events(ts,target_id,owner_id,platform,ttype,value,display_name,event,duration,source,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                (int(now), t["id"], t["owner_id"], t["platform"], t["ttype"], t["value"], t2.get("display_name") if t2 else None,
                                 code, int(dur) if dur is not None else None, eo.source, detail[:300]))
            except Exception:
                log.exception("event log failed")
        if event and self.on_event:
            try:
                await self.on_event(t2, event[0], event[1], event[2])
            except Exception as e:  # notification failure must never break monitoring
                import logging
                logging.getLogger(__name__).warning("event delivery failed: %s", e)
        if self.on_check:
            try:
                await self.on_check(t2, o, {"prev": prev, "fails": fails, "need": need, "event": event[0] if event else None})
            except Exception as e:
                import logging
                logging.getLogger(__name__).warning("check feed failed: %s", e)
        return {"outcome": o, "target": t2, "event": event[0] if event else None}

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _snapshot(t: dict, o: Outcome, upd: dict) -> None:
        d = o.data or {}
        if not d:
            return
        for col, key in (("followers", "followers"), ("following", "following"), ("posts", "posts")):
            if d.get(key) is not None and not (d.get("approx") and t.get(col) is not None):      # a rounded card number (13.9K) never replaces an exact one
                upd[col] = d[key]
        name = d.get("full_name") or d.get("title")
        if name:
            upd["display_name"] = str(name)[:120]
        snap = json.loads(t.get("snapshot") or "{}")
        snap.update({k: v for k, v in d.items() if v is not None and k != "bio"})
        upd["snapshot"] = json.dumps(snap, ensure_ascii=False)

    @staticmethod
    def _changes(t: dict, o: Outcome) -> list[str]:
        old = json.loads(t.get("snapshot") or "{}")
        d = o.data or {}
        out = []
        if t["ttype"] == "account":
            if old.get("private") is False and d.get("private") is True:
                out.append("🔒 Account is now PRIVATE")
            if old.get("private") is True and d.get("private") is False:
                out.append("🔓 Account is now PUBLIC")
            if old.get("verified") is False and d.get("verified") is True:
                out.append("✔️ Account got VERIFIED")
        if t["ttype"] == "verify":
            if old.get("verified") is False and d.get("verified") is True:
                out.append("🔵 Blue tick GAINED: the account is now VERIFIED")
            if old.get("verified") is True and d.get("verified") is False:
                out.append("⚪ Blue tick REMOVED: the account is no longer verified")
        return out
