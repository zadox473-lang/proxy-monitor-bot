"""All outside calls: your private IG API, SocialCrawl, HasData.

Every function returns an `Outcome`. kinds:
  ok          profile/content is there (data filled)
  gone        definitive "does not exist" answer
  suspect     ambiguous failure (e.g. private API "Fetch Failed") -> needs confirmation
  private     exists but private
  inaccessible / restricted   (telegram)
  error       OUR problem (timeout, bad key, no credits, proxy, 5xx). Never counted as a ban.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

SC_BASE = "https://www.socialcrawl.dev"
HD_IG_PROFILE = "https://api.hasdata.com/scrape/instagram/profile"
APIFY_RUN = "https://api.apify.com/v2/actors/instagram-data-api~instagram-profile-scraper/run-sync-get-dataset-items"
IG_WEB_PROFILE = "https://i.instagram.com/api/v1/users/web_profile_info/"
IG_APP_ID = "936619743392459"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


@dataclass
class Resp:
    status: int
    data: Any = None
    text: str = ""
    error: str | None = None


@dataclass
class Outcome:
    kind: str
    source: str = ""
    data: dict = field(default_factory=dict)
    detail: str = ""


class Http:
    async def get(self, url, params=None, headers=None, proxy=None, timeout=20) -> Resp:
        import httpx  # lazy: keeps modules importable without httpx installed
        try:
            async with httpx.AsyncClient(proxy=proxy, timeout=timeout, follow_redirects=True) as c:
                r = await c.get(url, params=params, headers=headers)
            try:
                data = r.json()
            except Exception:
                data = None
            return Resp(r.status_code, data, r.text[:1500], None)
        except Exception as e:  # transport-level: timeout, DNS, proxy, TLS ...
            return Resp(0, None, "", f"transport: {type(e).__name__}: {str(e)[:150]}")


    async def post_json(self, url, body, headers=None, proxy=None, timeout=60) -> Resp:
        import httpx
        try:
            async with httpx.AsyncClient(proxy=proxy, timeout=timeout, follow_redirects=False) as c:
                r = await c.post(url, json=body, headers=headers)
            try:
                data = r.json()
            except Exception:
                data = None
            return Resp(r.status_code, data, r.text[:1500], None)
        except Exception as e:
            return Resp(0, None, "", f"transport: {type(e).__name__}: {str(e)[:150]}")

    async def get_bytes(self, url: str, timeout: int = 10, max_bytes: int = 3_000_000) -> bytes | None:
        import httpx
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as c:
                r = await c.get(url, headers={"User-Agent": "Mozilla/5.0"})
            return r.content if r.status_code == 200 and len(r.content) <= max_bytes else None
        except Exception:
            return None


http = Http()  # tests replace http.get


# ---------------------------------------------------------------- helpers
def _norm_key(k: str) -> str:
    return "".join(ch for ch in str(k).lower() if ch.isalnum())


def deep_find(obj: Any, *names: str) -> Any:
    """First non-None value whose key matches any name (case/space/underscore-insensitive)."""
    wanted = {_norm_key(n) for n in names}
    stack = [obj]
    while stack:
        cur = stack.pop(0)
        if isinstance(cur, dict):
            for k, v in cur.items():
                if _norm_key(k) in wanted and v is not None and not isinstance(v, (dict, list)):
                    return v
            stack.extend(v for v in cur.values() if isinstance(v, (dict, list)))
        elif isinstance(cur, list):
            stack.extend(cur[:20])
    return None


def _num(v: Any) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v).strip().replace(",", "").replace(" ", "").upper()
    try:
        if s.endswith("K"):
            return int(float(s[:-1]) * 1_000)
        if s.endswith("M"):
            return int(float(s[:-1]) * 1_000_000)
        return int(float(s))
    except ValueError:
        return None


def _bool(v: Any) -> bool | None:
    if isinstance(v, bool):
        return v
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in ("yes", "true", "1"):
        return True
    if s in ("no", "false", "0"):
        return False
    return None


def normalize_profile(d: Any) -> dict:
    """Any provider's profile dict -> {username, full_name, followers, following, posts, private, verified, bio}"""
    if not isinstance(d, (dict, list)):
        return {}
    return {
        "username": deep_find(d, "username", "handle", "user_name"),
        "full_name": deep_find(d, "full_name", "fullname", "display_name", "nickname", "name"),
        "followers": _num(deep_find(d, "followers", "follower_count", "followers_count")),
        "following": _num(deep_find(d, "following", "following_count", "followings", "follows_count")),
        "posts": _num(deep_find(d, "posts", "posts_count", "media_count", "videos", "video_count")),
        "likes": _num(deep_find(d, "likes_count", "heart_count")),
        "private": _bool(deep_find(d, "private", "is_private")),
        "verified": _bool(deep_find(d, "verified", "is_verified")),
        "bio": deep_find(d, "bio", "biography"),
        "avatar": deep_find(d, "profile_picture", "profile_pic_url", "profile_pic", "avatar_url", "avatar", "profile_image"),
    }


def find_reason(d: Any) -> str:
    r = deep_find(d, "reason")
    return str(r).lower() if r else ""


# ---------------------------------------------------------------- private IG API (yours)
async def private_ig(api_url: str, username: str, proxy: str | None = None) -> Outcome:
    if not api_url:
        return Outcome("error", "private_api", detail="PRIVATE_IG_API not set")
    if "{username}" in api_url:                       # custom URL template, e.g. https://x/api/{username}
        r = await http.get(api_url.replace("{username}", username), params=None, proxy=proxy, timeout=25)
    else:
        r = await http.get(api_url, params={"username": username}, proxy=proxy, timeout=25)
    if r.error:
        return Outcome("error", "private_api", detail=r.error)
    d = r.data
    if isinstance(d, dict) and str(d.get("status", "")).lower() == "success" and isinstance(d.get("result"), dict):
        prof = normalize_profile(d["result"])
        prof["username"] = prof.get("username") or username
        return Outcome("ok", "private_api", prof)
    if isinstance(d, dict) and not d.get("error"):     # flat / differently shaped JSON from other private APIs
        src = d.get("result") if isinstance(d.get("result"), dict) else (d.get("data") if isinstance(d.get("data"), dict) else d)
        prof = normalize_profile(src)
        if prof.get("followers") is not None or prof.get("username") or prof.get("full_name"):
            prof["username"] = prof.get("username") or username
            return Outcome("ok", "private_api", prof)
    if isinstance(d, dict) and d.get("error"):
        # "Fetch Failed ... JSONDecodeError" = what your API returns when it gets no profile data.
        # Could be ban OR Instagram blocking the API -> ambiguous -> must be confirmed.
        return Outcome("suspect", "private_api", detail=f"{d.get('error')}: {str(d.get('details', ''))[:140]}")
    if r.status == 404:
        return Outcome("suspect", "private_api", detail="HTTP 404")
    if r.status >= 500 or r.status == 429 or r.status == 0:
        return Outcome("error", "private_api", detail=f"HTTP {r.status}")
    return Outcome("error", "private_api", detail=f"unexpected response HTTP {r.status}: {r.text[:100]}")


# ---------------------------------------------------------------- SocialCrawl
_cache: dict[str, tuple[float, Resp]] = {}


async def sc_get(key: str, path: str, params: dict, ttl: int = 0) -> Resp:
    ck = path + json.dumps(params, sort_keys=True)
    if ttl:
        hit = _cache.get(ck)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    r = await http.get(SC_BASE + path, params=params, headers={"x-api-key": key}, timeout=30)
    if ttl and r.status == 200:
        _cache[ck] = (time.time(), r)
        if len(_cache) > 500:
            _cache.clear()
    return r


def sc_classify(r: Resp, source: str = "socialcrawl") -> Outcome:
    """Shared HTTP-status interpretation for SocialCrawl."""
    if r.error:
        return Outcome("error", source, detail=r.error)
    if r.status == 200:
        if isinstance(r.data, dict) and r.data.get("success") is False:
            return Outcome("error", source, detail=f"success=false {r.text[:100]}")
        return Outcome("ok", source, detail="")
    reason = find_reason(r.data)
    if r.status == 404:
        if "private" in reason:
            return Outcome("private", source, detail=reason)
        return Outcome("gone", source, detail=reason or "HTTP 404")
    if r.status in (401, 403):
        return Outcome("error", source, detail=f"API key rejected (HTTP {r.status})")
    if r.status == 402:
        return Outcome("error", source, detail="out of credits (HTTP 402)")
    if r.status == 429:
        return Outcome("error", source, detail="rate limited (HTTP 429)")
    return Outcome("error", source, detail=f"HTTP {r.status} {reason or r.text[:100]}")


def _author(d: Any) -> dict:
    a = deep_find_obj(d, "author")
    return normalize_profile(a if a is not None else d)


def deep_find_obj(obj: Any, name: str) -> Any:
    """Like deep_find but returns dict/list values (used for 'author')."""
    stack = [obj]
    while stack:
        cur = stack.pop(0)
        if isinstance(cur, dict):
            if name in cur and isinstance(cur[name], dict):
                return cur[name]
            stack.extend(v for v in cur.values() if isinstance(v, (dict, list)))
        elif isinstance(cur, list):
            stack.extend(cur[:20])
    return None


async def sc_profile(key: str, platform: str, value: str) -> Outcome:
    if platform == "instagram":
        r = await sc_get(key, "/v1/instagram/profile", {"handle": value})
    elif platform == "tiktok":
        r = await sc_get(key, "/v1/tiktok/profile", {"handle": value})
    elif platform == "facebook":
        r = await sc_get(key, "/v1/facebook/profile", {"url": value})
    else:
        return Outcome("error", "socialcrawl", detail=f"no profile endpoint for {platform}")
    o = sc_classify(r)
    if o.kind == "ok":
        o.data = _author(r.data)
    return o


async def sc_content(key: str, platform: str, url: str) -> Outcome:
    path = {"instagram": "/v1/instagram/post", "tiktok": "/v1/tiktok/post", "facebook": "/v1/facebook/post"}.get(platform)
    if not path:
        return Outcome("error", "socialcrawl", detail=f"no post endpoint for {platform}")
    r = await sc_get(key, path, {"url": url})
    o = sc_classify(r)
    if o.kind == "private":      # private owner -> content not viewable
        o.kind = "gone"
    if o.kind == "ok":
        o.data = {"owner": deep_find(r.data, "username", "handle", "name"),
                  "title": str(deep_find(r.data, "caption", "description", "text", "title") or "")[:80]}
    return o


async def sc_ig_story_alive(key: str, handle: str, story_id: str, fresh: bool = False) -> Outcome:
    """Live story tray of the handle; story is alive if its id is in the tray."""
    r = await sc_get(key, "/v1/instagram/stories", {"handle": handle}, ttl=0 if fresh else 45)
    o = sc_classify(r)
    if o.kind != "ok":
        if o.kind in ("gone", "private"):
            o.kind = "gone"
            o.detail = f"account/tray unavailable ({o.detail})"
        return o
    blob = json.dumps(r.data, ensure_ascii=False)
    if str(story_id) in blob:
        return Outcome("ok", "socialcrawl", {"live": True})
    return Outcome("gone", "socialcrawl", detail="story id not in live story tray")


# ---------------------------------------------------------------- HasData (Instagram profile confirm)
async def hasdata_ig(key: str, handle: str) -> Outcome:
    r = await http.get(HD_IG_PROFILE, params={"handle": handle},
                       headers={"x-api-key": key, "Content-Type": "application/json"}, timeout=40)
    if r.error:
        return Outcome("error", "hasdata", detail=r.error)
    if r.status == 200 and isinstance(r.data, dict):
        meta = r.data.get("requestMetadata") or {}
        if str(meta.get("status", "")).lower() == "ok":
            prof = normalize_profile(r.data)
            if prof.get("username") or prof.get("followers") is not None:
                return Outcome("ok", "hasdata", prof)
            return Outcome("gone", "hasdata", detail="HasData: request ok but the profile is empty (account not found)")
        return Outcome("error", "hasdata", detail=f"requestMetadata status={meta.get('status')}")
    if r.status == 404:
        return Outcome("gone", "hasdata", detail="HTTP 404")
    if r.status in (401, 403):
        return Outcome("error", "hasdata", detail=f"API key rejected (HTTP {r.status})")
    if r.status in (402, 429):
        return Outcome("error", "hasdata", detail=f"HTTP {r.status} (credits/rate limit)")
    return Outcome("error", "hasdata", detail=f"HTTP {r.status}")


# ---------------------------------------------------------------- Apify (last-resort confirmation)
async def apify_ig(key: str, handle: str) -> Outcome:
    """Apify instagram-profile-scraper (sync run). The token goes in a header, never in the URL, so it cannot show up in logs."""
    r = await http.post_json(APIFY_RUN, {"usernames": [handle]}, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, timeout=150)
    if r.error:
        return Outcome("error", "apify", detail=r.error)
    if r.status in (401, 403):
        return Outcome("error", "apify", detail=f"token rejected (HTTP {r.status})")
    if r.status == 402:
        return Outcome("error", "apify", detail="no Apify credits left (HTTP 402)")
    if r.status == 429:
        return Outcome("error", "apify", detail="rate limited (HTTP 429)")
    if r.status in (200, 201) and isinstance(r.data, list):
        items = [x for x in r.data if isinstance(x, dict)]
        good = [x for x in items if not x.get("error") and (x.get("username") or x.get("userName") or x.get("fullName") or x.get("full_name"))]
        if good:
            prof = normalize_profile(good[0])
            prof["username"] = prof.get("username") or handle
            return Outcome("ok", "apify", prof)
        if not items:
            return Outcome("gone", "apify", detail="Apify returned no profile for this username")
        txt = " ".join(str(x.get("error") or x.get("errorDescription") or "") for x in items).lower()
        if any(w in txt for w in ("not found", "does not exist", "doesn't exist", "unavailable", "no profile")):
            return Outcome("gone", "apify", detail="Apify: " + txt[:120])
        return Outcome("error", "apify", detail="Apify answered without a profile: " + txt[:120])
    return Outcome("error", "apify", detail=f"HTTP {r.status}: {r.text[:100]}")


# ---------------------------------------------------------------- Instagram through your proxies (first, free step)
def _ig_web_user(d: dict) -> dict:
    return {"username": d.get("username"), "full_name": d.get("full_name"),
            "followers": _num((d.get("edge_followed_by") or {}).get("count")), "following": _num((d.get("edge_follow") or {}).get("count")),
            "posts": _num((d.get("edge_owner_to_timeline_media") or {}).get("count")), "private": _bool(d.get("is_private")),
            "verified": _bool(d.get("is_verified")), "bio": d.get("biography"), "avatar": d.get("profile_pic_url_hd") or d.get("profile_pic_url")}


async def ig_via_proxy(username: str, proxy: str) -> Outcome:
    """One look at Instagram's public web profile endpoint through ONE proxy.
    ok = profile returned.  suspect = Instagram answered 'no such user' (still needs the other steps).
    error = the proxy / Instagram blocked us (never counted against the account)."""
    r = await http.get(IG_WEB_PROFILE, params={"username": username}, proxy=proxy, timeout=15,
                       headers={"x-ig-app-id": IG_APP_ID, "User-Agent": UA, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"})
    if r.error:
        return Outcome("error", "proxy_check", detail=r.error)
    if r.status == 200 and isinstance(r.data, dict):
        user = (r.data.get("data") or {}).get("user") if isinstance(r.data.get("data"), dict) else None
        if isinstance(user, dict) and user.get("username"):
            return Outcome("ok", "proxy_check", _ig_web_user(user))
        if str(r.data.get("status", "")).lower() == "ok" and isinstance(r.data.get("data"), dict) and user is None:
            return Outcome("suspect", "proxy_check", detail="Instagram returned no user")
        return Outcome("error", "proxy_check", detail="unexpected answer (HTTP 200)")
    if r.status == 404:
        return Outcome("suspect", "proxy_check", detail="HTTP 404")
    if r.status in (301, 302, 303, 307, 308, 401, 403, 429):
        return Outcome("error", "proxy_check", detail=f"blocked by Instagram (HTTP {r.status})")
    return Outcome("error", "proxy_check", detail=f"HTTP {r.status}")


# ---------------------------------------------------------------- key tests (used by admin panel BEFORE saving)
async def test_key(name: str, key: str) -> tuple[bool, str]:
    key = key.strip()
    if not key:
        return False, "Empty key"
    if name == "socialcrawl":
        r = await http.get(SC_BASE + "/v1/instagram/profile", params={"handle": "instagram"},
                           headers={"x-api-key": key}, timeout=25)
        if r.error:
            return False, r.error
        if r.status == 200:
            return True, "Key works ✅ (used 1 credit)"
        if r.status in (401, 403):
            return False, f"Key rejected (HTTP {r.status})"
        if r.status == 402:
            return False, "Key is valid but has no credits left (HTTP 402)"
        return False, f"HTTP {r.status}: {r.text[:120]}"
    if name == "hasdata":
        o = await hasdata_ig(key, "instagram")
        return (True, "Key works ✅ (used ~10 credits)") if o.kind == "ok" else (False, o.detail or "failed")
    if name == "apify":
        o = await apify_ig(key, "instagram")
        return (True, f"Token works ✅ (one small Apify run, {o.data.get('followers')} followers)") if o.kind == "ok" else (False, o.detail or "failed")
    return False, "Unknown provider"


async def test_private_api(url: str, handle: str = "instagram") -> tuple[bool, str]:
    o = await private_ig(url, handle)
    if o.kind == "ok":
        return True, f"API works ✅ ({handle} → {o.data.get('followers')} followers)"
    return False, f"{o.kind}: {o.detail}"
