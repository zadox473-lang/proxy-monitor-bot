"""Telegram message texts (HTML). Pure functions, no aiogram import."""
from __future__ import annotations

import json
import time

from .providers import Outcome
from .util import esc, fmt_dt, fmt_duration, fmt_hms_long, fmt_num

PLATFORM = {
    "instagram": ("📸", "Instagram"), "facebook": ("📘", "Facebook"),
    "tiktok": ("🎵", "TikTok"), "telegram": ("✈️", "Telegram"),
    "snapchat": ("👻", "Snapchat"), "x": ("🐦", "X (Twitter)"), "youtube": ("📺", "YouTube"),
    "github": ("🐙", "GitHub"), "pinterest": ("📌", "Pinterest"),
}
TYPE_LABEL = {"account": "Account", "reel": "Reel", "story": "Story", "channel": "Channel",
              "verify": "Verification", "bot": "Bot"}
SOURCE_LABEL = {"private_api": "Proxy Api", "private_api2": "Proxy Api 2", "socialcrawl": "SocialCrawl", "hasdata": "HasData",
                "userbot": "Userbot", "timer": "Timer", "storybot": "Story Bot", "test": "Test", "profilebot": "Profile Bot",
                "proxy_check": "Proxy Check", "apify": "Apify"}
STATUS_EMOJI = {"active": "🟢", "banned": "🔴", "private": "🔒", "inaccessible": "⛔", "restricted": "⚠️",
                "deleted": "🗑", "removed_early": "🗑", "expired": "⌛"}


def _q(lines) -> str:
    """Lines -> one block quote (empty -> nothing)."""
    lines = [x for x in lines if x is not None]
    return "<blockquote>" + "\n".join(lines) + "</blockquote>" if lines else ""


def _join(*blocks) -> str:
    return "\n".join(b for b in blocks if b)


_WATCHING = ("banned", "private", "inaccessible", "restricted")     # still watched -> "back online" alert possible


def _src(o: Outcome | None) -> str:
    if not o or not o.source:
        return "API"
    base = o.source.split(" ")[0]
    return SOURCE_LABEL.get(base, o.source) + (" (unconfirmed)" if "unconfirmed" in o.source else "")


def _head(t: dict) -> str:
    e, name = PLATFORM.get(t["platform"], ("🔔", t["platform"].title()))
    return f"{e} {name} {TYPE_LABEL.get(t['ttype'], t['ttype'].title())}"


def _meta(t: dict) -> dict:
    try:
        return json.loads(t.get("meta") or "{}")
    except Exception:
        return {}


def story_left(t: dict) -> str | None:
    if t["ttype"] != "story":
        return None
    left = _meta(t).get("expires_at", 0) - time.time()
    return fmt_duration(left) if left > 0 else "expired"


def _details(t: dict, d: dict | None = None) -> list[str]:
    """Detail lines from fresh data `d` or the last stored snapshot."""
    snap = {}
    try:
        snap = json.loads(t.get("snapshot") or "{}")
    except Exception:
        pass
    d = {**snap, **(d or {})}
    ty, meta = t["ttype"], _meta(t)
    L: list[str] = []
    if ty in ("account", "verify"):
        L.append(f"<b>Username:</b> @{esc(d.get('username') or t['norm'])}" if t["platform"] != "facebook"
                 else f"<b>Page/Profile:</b> {esc(t['value'])}")
        if t.get("display_name") or d.get("full_name"):
            L.append(f"<b>Full Name:</b> {esc(d.get('full_name') or t.get('display_name'))}")
        fol = d.get("followers", t.get("followers"))
        if fol is not None:
            L.append(f"<b>Followers:</b> {fmt_num(fol)}")
        fing = d.get("following", t.get("following"))
        if fing is not None:
            L.append(f"<b>Following:</b> {fmt_num(fing)}")
        posts = d.get("posts", t.get("posts"))
        if posts is not None:
            L.append(f"<b>{'Videos' if t['platform'] == 'tiktok' else 'Posts'}:</b> {fmt_num(posts)}")
        if d.get("likes") is not None:
            L.append(f"<b>Likes:</b> {fmt_num(d['likes'])}")
        if d.get("private") is not None:
            L.append(f"<b>Private:</b> {'Yes' if d['private'] else 'No'}")
        if ty == "verify" and d.get("verified") is not None:
            L.append("<b>Blue tick:</b> " + ("✔️ Verified" if d["verified"] else "✖ Not verified"))
        elif d.get("verified"):
            L.append("<b>Verified:</b> Yes ✔️")
    elif ty in ("channel", "bot"):
        L.append(f"<b>{'Bot' if ty == 'bot' else 'Channel'}:</b> {esc(d.get('title') or t.get('display_name') or t['value'])}")
        if d.get("username") or t["norm"][0] != "+":
            L.append(f"<b>Username:</b> @{esc(d.get('username') or t['norm'])}")
        if d.get("subscribers") is not None:
            L.append(f"<b>Subscribers:</b> {fmt_num(d['subscribers'])}")
    elif ty == "story":
        L.append(f"<b>Story by:</b> @{esc(meta.get('handle'))}")
        L.append(f"<b>Posted:</b> {fmt_dt(meta.get('posted_at'))}" + (" <i>(estimated)</i>" if meta.get("estimated") else ""))
        L.append(f"<b>Expires:</b> {fmt_dt(meta.get('expires_at'))}")
    else:  # reel / video
        L.append(f"<b>Link:</b> {esc(t['value'])}")
        if d.get("owner"):
            L.append(f"<b>Owner:</b> {esc(d['owner'])}")
    return L


_STORY_SRC = {"private_api": "Proxy Private Api", "socialcrawl": "SocialCrawl", "hasdata": "HasData"}


def _story_lines(t: dict) -> list[str]:
    m = _meta(t)
    return ["<b>Social Media :</b> Instagram Story",
            f"<b>Username     :</b> @{esc(m.get('handle'))}",
            f"<b>Story Link   :</b> {esc(t['value'])}",
            f"<b>Story ID     :</b> <code>{esc(m.get('story_id'))}</code>"]


def by_label(event: str, t: dict, extra: dict | None) -> str:
    extra = extra or {}
    if event == "back_online":
        return "Unbanned by"
    if event == "changed":
        return "Watched by"
    st = extra.get("new_status")
    if t["ttype"] in ("story", "reel") and st in ("removed_early", "deleted"):
        return "Removed by"
    return "Banned by" if st == "banned" else "Watched by"


def _by_block(event: str, t: dict, extra: dict | None) -> str:
    by = (extra or {}).get("_by")
    return _q([f"👤 <b>{by_label(event, t, extra)}:</b> {esc(by)}"]) if by else ""


def build_story_added(t: dict, interval_min: int, prof: Outcome | None, hide: bool = False) -> str:
    fetched = _STORY_SRC.get((prof.source if prof else ""), None) if prof and prof.kind == "ok" else None
    top = ["✅ <b>Successfully Added to Watchlist</b>", "", "📖 <b>Story Details</b>"] + _story_lines(t)
    if prof and prof.kind == "ok" and prof.data.get("full_name"):
        top.append(f"<b>Full Name    :</b> {esc(prof.data['full_name'])}")
    left = story_left(t)
    tf = [f"<b>Added At      :</b> {fmt_dt(t['added_at'])}"]
    if not hide:
        tf.append(f"<b>Check Interval:</b> Every {interval_min} minute{'s' if interval_min != 1 else ''}")
    if left:
        tf.append(f"<b>⏳ Time left   :</b> {left}")
    tail = "" if hide else f"<i>Username fetched by: {fetched or 'N/A (profile APIs did not respond)'}</i>"
    return _join(_q(top), _q(tf), tail)


def build_story_removed(t: dict, o: Outcome | None, extra: dict) -> str:
    hide = bool(extra.get("_hide"))
    m, det = _meta(t), (t["status_changed_at"] or time.time())
    src = {"storybot": "Story Bot", "socialcrawl": "SocialCrawl"}.get((o.source if o else ""), _src(o))
    top = ["🗑️ <b>Instagram Story Removed</b>", ""] + _story_lines(t)
    mid = ["<b>Status       :</b> ❌ Story Deleted / Removed Early"]
    if not hide:
        mid.append("<b>Detected After:</b> " + ("1st check (story bot: media not found)" if (extra.get("fails") or 2) <= 1
                                                else f"{extra.get('fails')} consecutive fails"))
    mid += ["", f"⏱ <b>Time Frame :</b> {fmt_duration(det - t['added_at'])}",
            f"<b>Added to Watch:</b> {fmt_dt(t['added_at'])}",
            f"<b>Deleted At    :</b> {fmt_dt(det)}", "",
            f"<b>Remaining was:</b> {fmt_duration(m.get('expires_at', det) - det)} left (out of 24h)"]
    return _join(_q(top), _q(mid), _by_block("down", t, extra), "" if hide else f"<b>Source:</b> By {src} (Confirmed)")


def build_added(t: dict, o: Outcome | None, interval_min: int, prof: Outcome | None = None, hide: bool = False) -> str:
    if t["ttype"] == "story":
        return build_story_added(t, interval_min, prof, hide)
    head = "🚨 <b>Account Details:</b>" if t["ttype"] == "account" else f"🚨 <b>{TYPE_LABEL.get(t['ttype'], '')} Details:</b>"
    det = _details(t, o.data if o else None)
    left = story_left(t)
    if left:
        det.append(f"<b>⏳ Time left:</b> {left}")
    tail = ([f"<i>Added: {fmt_dt(t['added_at'])}</i>"] if hide else
            [f"<i>Details By {_src(o)}</i>", f"<i>Check interval: every {interval_min} min • Added: {fmt_dt(t['added_at'])}</i>"])
    return _join(_q([head, f"<b>SocialMedia:</b> {_head(t)}"]), _q(det), "", "Added to Watchlist ✅", *tail)


_DOWN_TITLE = {
    ("account", "banned"): ("🚫 ACCOUNT BANNED", "Profile not found — banned, deleted or username changed"),
    ("account", "private"): ("🔒 ACCOUNT WENT PRIVATE", "Profile exists but is now private"),
    ("account", "inaccessible"): ("⛔ ACCOUNT NOT ACCESSIBLE", ""),
    ("account", "restricted"): ("⚠️ ACCOUNT RESTRICTED", ""),
    ("reel", "deleted"): ("🗑 CONTENT REMOVED", "Reel/video not available any more"),
    ("story", "removed_early"): ("🗑 STORY REMOVED EARLY", "Story disappeared before its 24h were over"),
    ("story", "expired"): ("⌛ STORY EXPIRED", "24 hours completed — natural expiry (not a ban)"),
    ("channel", "banned"): ("🚫 CHANNEL NOT FOUND", "Channel banned / deleted / username changed"),
    ("channel", "inaccessible"): ("⛔ CHANNEL NOT ACCESSIBLE", "Private or banned for the userbot"),
    ("channel", "restricted"): ("⚠️ CHANNEL RESTRICTED", "Telegram applied a restriction"),
    ("bot", "banned"): ("🚫 BOT NOT FOUND", "Bot banned / deleted / username changed"),
    ("bot", "inaccessible"): ("⛔ BOT NOT ACCESSIBLE", ""),
    ("bot", "restricted"): ("⚠️ BOT RESTRICTED", "Telegram applied a restriction"),
}


def build_down(t: dict, o: Outcome | None, extra: dict) -> str:
    status = extra["new_status"]
    hide = bool(extra.get("_hide"))
    if t["ttype"] == "story" and status == "removed_early":
        return build_story_removed(t, o, extra)
    title, sub = _DOWN_TITLE.get((t["ttype"], status), (f"🚨 {status.upper()}", ""))
    det = t["status_changed_at"] or time.time()
    top = [f"<b>{title}</b>", f"{_head(t)}"] + ([f"<i>{sub}</i>"] if sub else [])
    tf = [f"⏱ <b>Time Frame:</b> {fmt_duration(det - t['added_at'])}",
          f"👁 <b>Added to Watchlist:</b> {fmt_dt(t['added_at'])}",
          f"🚨 <b>Detected At:</b> {fmt_dt(det)}"]
    meta = _meta(t)
    if t["ttype"] == "story":
        live = det - meta.get("posted_at", t["added_at"])
        if status == "removed_early":
            tf.append(f"📖 <b>Story was live for:</b> {fmt_duration(live)}")
            tf.append(f"⏳ <b>Time that was still left:</b> {fmt_duration(meta.get('expires_at', det) - det)}")
    if not hide:
        if extra.get("fails"):
            tf.append(f"🔁 <b>Confirmed after:</b> {extra['fails']} consecutive fails")
        tf.append(f"🔎 <b>Source:</b> {_src(o)}" + (f" — <i>{esc(o.detail)}</i>" if o and o.detail else ""))
    watch = ("<i>👁 Monitoring continues. You will be alerted the moment it is restored.</i>"
             if status in _WATCHING and t["ttype"] not in ("story", "reel") else "")
    return _join(_q(top), _q(_details(t)), _q(tf), _by_block("down", t, extra), watch)


def build_back_online(t: dict, o: Outcome | None, extra: dict) -> str:
    tf = [f"⏱ <b>Time Taken For Unban:</b> {fmt_hms_long(extra.get('downtime'))}",
          f"↩️ <b>Previous state:</b> {esc(extra.get('was'))}"]
    if not extra.get("_hide"):
        tf.append(f"🔎 <b>Source:</b> {_src(o)}")
    return _join(_q(["<b>✅ BACK ONLINE</b>", _head(t)]), _q(_details(t, o.data if o else None)), _q(tf),
                 _by_block("back_online", t, extra))


def build_changed(t: dict, o: Outcome | None, extra: dict) -> str:
    if t["ttype"] == "verify":
        gained = any("GAINED" in c for c in extra["changes"])
        tf = [f"⏱ <b>Watching since:</b> {fmt_duration(time.time() - t['added_at'])}",
              f"🚨 <b>Detected At:</b> {fmt_dt(time.time())}"]
        if not extra.get("_hide"):
            tf.append(f"🔎 <b>Source:</b> {_src(o)}")
        return _join(_q([f"<b>{'🔵 BLUE TICK GAINED' if gained else '⚪ BLUE TICK REMOVED'}</b>", _head(t)]),
                     _q(extra["changes"]), _q(_details(t, o.data if o else None)), _q(tf), _by_block("changed", t, extra))
    return _join(_q(["<b>🔔 PROFILE CHANGE</b>", _head(t)]), _q(extra["changes"]), _q(_details(t, o.data if o else None)),
                 _by_block("changed", t, extra))


def build_event(t: dict, event: str, o: Outcome | None, extra: dict) -> str:
    return {"down": build_down, "back_online": build_back_online, "changed": build_changed}[event](t, o, extra)


def build_target_detail(t: dict) -> str:
    st = t["status"]
    emoji = STATUS_EMOJI.get(st, "🟡")
    if t["paused"]:
        emoji, st = "⏸", "paused"
    elif t["fails"] and st == "active":
        emoji = "🟡"
    L = [f"📋 <b>Target Details</b>", _head(t), ""]
    L += _details(t)
    L += ["", f"<b>Status:</b> {emoji} {esc(st.replace('_', ' ').title())}"
          + (f" <i>(suspect {t['fails']} fail)</i>" if t["fails"] and st == "active" else "")]
    left = story_left(t)
    if left:
        L.append(f"<b>⏳ Story time left:</b> {left}")
    L += [f"<b>Added:</b> {fmt_dt(t['added_at'])}",
          f"<b>Watching since:</b> {fmt_duration(time.time() - t['added_at'])}",
          f"<b>Last check:</b> {fmt_dt(t['last_check_at'])}"]
    if t["status_changed_at"] and st not in ("active", "paused"):
        L.append(f"<b>Status changed:</b> {fmt_dt(t['status_changed_at'])}")
    return "\n".join(L)


def build_list_line(t: dict) -> str:
    st = "paused" if t["paused"] else t["status"]
    e = "⏸" if t["paused"] else ("🟡" if t["fails"] and st == "active" else STATUS_EMOJI.get(st, "🟡"))
    pe = PLATFORM.get(t["platform"], ("🔔", ""))[0]
    left = story_left(t)
    tail = f" ⏳{left}" if left and left != "expired" and not t["paused"] and st == "active" else ""
    name = t["value"] if t["ttype"] in ("account", "channel", "verify", "bot") else _short(t)
    return f"{e} {pe} {TYPE_LABEL.get(t['ttype'])[:1]} • {name[:28]}{tail}"


def _short(t: dict) -> str:
    m = _meta(t)
    if t["ttype"] == "story":
        return f"@{m.get('handle')} story"
    return t["norm"][-24:] if t["platform"] != "instagram" else t["norm"]


def build_history(rows: list[dict], hide: bool = False) -> str:
    if not rows:
        return "📜 History is empty."
    ic = {"ok": "✅", "gone": "❌", "suspect": "❓", "private": "🔒", "error": "⚠️", "expired": "⌛",
          "inaccessible": "⛔", "restricted": "⚠️"}
    L = ["📜 <b>Last checks</b>", ""]
    for r in rows:
        L.append(f"{ic.get(r['kind'], '•')} {fmt_dt(r['ts'])} — {esc(r['kind'])}"
                 + (f" <i>({esc(r['detail'])[:60]})</i>" if r["detail"] and not hide else ""))
    return "\n".join(L)
