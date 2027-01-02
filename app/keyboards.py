"""Inline keyboards with Telegram's coloured buttons.

Bot API 9.4+ `style`: "primary" (blue) | "success" (green) | "danger" (red).
Needs aiogram >= 3.27 (has InlineKeyboardButton.style). Older versions ignore/strip nothing: we fall back to plain buttons.
"""
from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .engine import UNSUPPORTED_NOTE


def B(text: str, data: str | None = None, style: str | None = None, url: str | None = None) -> InlineKeyboardButton:
    kw: dict = {"text": text}
    if data:
        kw["callback_data"] = data
    if url:
        kw["url"] = url
    if style:
        kw["style"] = style
    try:
        return InlineKeyboardButton(**kw)
    except Exception:
        kw.pop("style", None)
        return InlineKeyboardButton(**kw)


def kb(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows])


BACK = lambda: B("« Main Menu", "m:main")  # noqa: E731


def main_menu(is_admin: bool = False) -> InlineKeyboardMarkup:
    rows = [[B("➕ Add Target", "add", "success"), B("📋 My Watchlist", "wl:0", "primary")],
            [B("📊 Stats", "st", "primary"), B("📜 History", "hs", "success"), B("❓ Help", "help")],
            [B("💎 Plans", "pl:plans", "success"), B("🎁 Refer & Earn", "pl:ref", "primary")]]
    if is_admin:
        rows.append([B("🛠 Admin Panel", "ad:home", "primary")])
    return kb(*rows)


SOON = {"snapchat": ("👻", "Snapchat"), "x": ("🐦", "X (Twitter)"), "youtube": ("📺", "YouTube"),
        "github": ("🐙", "GitHub"), "pinterest": ("📌", "Pinterest")}


def platforms(active=()) -> InlineKeyboardMarkup:
    """`active` = new services that already have an API: they get a coloured, working button instead of 'coming soon'."""
    def svc(p):
        ic, name = SOON[p]
        return B(f"{ic} {name}", f"pf:{p}", "primary") if p in active else B(f"{ic} {name}", f"soon:{p}")
    return kb([B("📸 Instagram", "pf:instagram", "primary"), B("📘 Facebook", "pf:facebook", "primary")],
              [B("🎵 TikTok", "pf:tiktok", "primary"), B("✈️ Telegram", "pf:telegram", "primary")],
              [svc("snapchat"), svc("x")],
              [svc("youtube"), svc("github")],
              [svc("pinterest")],
              [BACK()])


def types(platform: str) -> InlineKeyboardMarkup:
    rows = []
    labels = {"account": "👤 Account / ID", "reel": "🎬 Reel / Video", "story": "📖 Story",
              "verify": "✔️ Verification (Blue Tick)", "channel": "📢 Channel", "bot": "🤖 Bot"}
    order = {"instagram": ["account", "reel", "story", "verify"], "telegram": ["channel", "bot"]}
    for ty in order.get(platform, ["account", "reel", "story"]):
        lab = labels[ty]
        if (platform, ty) in UNSUPPORTED_NOTE:
            rows.append([B(f"{lab} (soon)", f"ty:{platform}:{ty}")])
        else:
            rows.append([B(lab, f"ty:{platform}:{ty}", "success" if ty in ("account", "channel") else "primary")])
    rows.append([B("« Back", "add")])
    return kb(*rows)


def cancel_row() -> InlineKeyboardMarkup:
    return kb([B("✖ Cancel", "m:main", "danger")])


def add_anyway() -> InlineKeyboardMarkup:
    return kb([B("➕ Add Anyway", "addany", "primary"), B("✖ Cancel", "m:main", "danger")])


def target_actions(t: dict) -> InlineKeyboardMarkup:
    tid = t["id"]
    pause = B("▶️ Resume", f"pa:{tid}", "success") if t["paused"] else B("⏸ Pause", f"pa:{tid}")
    rows = [[B("🔄 Recheck Now", f"rc:{tid}", "primary"), B("📜 History", f"hi:{tid}")],
            [pause, B("🗑 Remove", f"rm:{tid}", "danger")]]
    ub = unban_btn(t, "t")
    if ub:
        rows.append([ub])
    rows.append([B("« Watchlist", "wl:0"), B("🏠 Menu", "m:main")])
    return kb(*rows)


def unban_btn(t: dict, where: str):
    """Toggle for the 'back online / unbanned' alert. Only for targets that are down but still watched."""
    import json
    if t.get("status") not in ("banned", "private", "inaccessible", "restricted") or t.get("ttype") in ("story", "reel"):
        return None
    try:
        off = bool(json.loads(t.get("meta") or "{}").get("no_unban"))
    except Exception:
        off = False
    return (B("🔕 Unban Alert: OFF", f"ua:{t['id']}:{where}", "danger") if off
            else B("🔔 Unban Alert: ON", f"ua:{t['id']}:{where}", "success"))


def down_actions(t: dict) -> InlineKeyboardMarkup:
    rows = [[B("📋 Open", f"t:{t['id']}", "primary")]]
    ub = unban_btn(t, "d")
    if ub:
        rows.append([ub])
    return kb(*rows)


def confirm_remove(tid: int) -> InlineKeyboardMarkup:
    return kb([B("✅ Yes, Remove", f"rmy:{tid}", "danger"), B("✖ Cancel", f"t:{tid}", "success")])


def watchlist(targets: list[dict], page: int, per: int, line_fn) -> InlineKeyboardMarkup:
    chunk = targets[page * per:(page + 1) * per]
    rows = [[B(line_fn(t), f"t:{t['id']}")] for t in chunk]
    nav = []
    if page > 0:
        nav.append(B("‹ Prev", f"wl:{page - 1}"))
    if (page + 1) * per < len(targets):
        nav.append(B("Next ›", f"wl:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([B("➕ Add", "add", "success"), B("🏠 Menu", "m:main")])
    return kb(*rows)


def access_request(uid: int) -> InlineKeyboardMarkup:
    return kb([B("✅ Allow", f"acc:{uid}:1", "success"), B("⛔ Reject", f"acc:{uid}:0", "danger")])


def back_to(target_id: int) -> InlineKeyboardMarkup:
    return kb([B("« Back", f"t:{target_id}")])
