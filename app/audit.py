"""Admin Activity: the owner is told what an admin changed in the Admin Panel — what it was before and what it is now.

How it works: db.sset() / db.update("users") call a hook (db.on_change). The Access middleware tells the DB who is acting
(db.ACTOR). Changes made by an admin (anyone who is not the owner) are sent to the owner; everything is also kept in a log.
API keys and secrets are always masked. Several changes made within a few seconds arrive as ONE message.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from . import keyboards as K
from .bot import Access, ctx, safe_edit
from .config import cfg
from .db import ACTOR
from .util import esc, fmt_dt

log = logging.getLogger(__name__)
router = Router()
router.message.middleware(Access())
router.callback_query.middleware(Access())

DELAY = 4.0                       # changes made within this many seconds are sent together
_pending: dict[int, dict] = {}    # actor id -> {"name": str, "items": [entry, ...], "task": Task}

IGNORE = {"feed_last", "feed_wait", "feed_log", "feed_msg", "story_bot_started", "tg_session", "premium_seed_v1", "plans_ver"}
BOOL = {"maintenance": "Maintenance mode", "open_mode": "Open access mode", "paywall_on": "Paywall", "ref_on": "Referral system",
        "fj_on": "Force Join", "feed_on": "Status feed", "premium_on": "Premium emoji", "pause_expired": "Pause expired users' targets",
        "private_api_use_proxy": "Private API through proxy"}
PLAIN = {"brand_name": "Brand name", "contact_username": "Contact username", "timezone": "Timezone", "ref_n": "Referrals needed",
         "ref_days": "Referral reward (days)", "ref_plan": "Referral reward plan", "trial_hours": "Free trial (hours)",
         "trial_warn_min": "Trial warning (minutes before end)", "plans_currency": "Plans currency", "consecutive_fails": "Consecutive fails before alert",
         "feed_chat": "Status feed chat", "feed_min": "Status feed interval (min)", "feed_mode": "Status feed mode", "feed_kind": "Status feed kind",
         "story_bot": "Story bot", "tg_api_id": "Userbot API ID"}
JSON = {"plans_json": "Plans", "premium_map": "Premium emoji map", "text_overrides": "Custom bot texts",
        "fj_json": "Force Join channels", "testalert_users": "Test Alert access"}
SECRET = {"tg_api_hash"}


# ------------------------------------------------------------------ formatting
def mask(v) -> str:
    v = str(v)
    return v[:4] + "…" + v[-3:] if len(v) > 10 else "•••"


def _short(v, n: int = 70) -> str:
    v = "" if v is None else str(v)
    return v if len(v) <= n else v[:n - 1] + "…"


def _svc(p: str) -> str:
    from .notify import PLATFORM
    return PLATFORM.get(p, ("", p.title()))[1]


def _diff_json(old, new) -> list:
    """Readable difference between two JSON values (lines are plain text, escaped later)."""
    def load(x):
        try:
            return json.loads(x) if x else None
        except Exception:
            return x
    a, b = load(old), load(new)
    L: list[str] = []
    if isinstance(a, dict) or isinstance(b, dict):
        a, b = a if isinstance(a, dict) else {}, b if isinstance(b, dict) else {}
        for k in b:
            if k not in a:
                L.append(f"+ {_short(k, 30)}: {_short(b[k], 40)}")
            elif a[k] != b[k]:
                L.append(f"~ {_short(k, 30)}: {_short(a[k], 30)} → {_short(b[k], 30)}")
        L += [f"- {_short(k, 30)}" for k in a if k not in b]
    elif isinstance(a, list) or isinstance(b, list):
        a, b = a if isinstance(a, list) else [], b if isinstance(b, list) else []
        sa, sb = [json.dumps(x, sort_keys=True) for x in a], [json.dumps(x, sort_keys=True) for x in b]
        L += [f"+ {_short(x, 80)}" for x in sb if x not in sa] + [f"- {_short(x, 80)}" for x in sa if x not in sb]
    else:
        L.append(f"{_short(a)} → {_short(b)}")
    if len(L) > 8:
        L = L[:8] + [f"… and {len(L) - 8} more"]
    return L or ["(no visible difference)"]


def describe(key: str, old, new) -> dict | None:
    """Setting change -> {"title", "before", "after", "lines"} or None when it is internal noise."""
    if key in IGNORE or key.startswith("audit_") or old == new:
        return None
    nil = "— (not set)"
    if key in BOOL:
        on = lambda v: "ON" if v == "1" else "OFF"                                    # noqa: E731
        return {"title": BOOL[key], "before": on(old), "after": on(new), "lines": []}
    if key in PLAIN:
        return {"title": PLAIN[key], "before": _short(old) if old is not None else nil, "after": _short(new) if new is not None else nil, "lines": []}
    if key in JSON:
        return {"title": JSON[key], "before": "", "after": "", "lines": _diff_json(old, new)}
    if key.startswith("key_") or key in SECRET:
        name = key[4:].title() if key.startswith("key_") else key
        return {"title": f"API key · {name}", "before": mask(old) if old else nil, "after": mask(new) if new else "— (removed)", "lines": []}
    if key == "private_api_url":
        return {"title": "Private API 1 · Instagram", "before": _short(old) if old else nil, "after": _short(new) if new else "— (removed)", "lines": []}
    if key.startswith(("private_api.", "private_api2.")):
        base, p = key.split(".", 1)
        n = "2" if base.endswith("2") else "1"
        return {"title": f"Private API {n} · {_svc(p)}", "before": _short(old) if old else nil, "after": _short(new) if new else "— (removed)", "lines": []}
    if key.startswith("iv."):
        _, p, ty = (key.split(".") + ["", ""])[:3]
        mins = lambda v: f"{v} min" if v is not None else "default"                  # noqa: E731
        return {"title": f"Check interval · {_svc(p)} {ty}", "before": mins(old), "after": mins(new), "lines": []}
    return {"title": f"Setting · {key}", "before": _short(old) if old is not None else nil, "after": _short(new) if new is not None else nil, "lines": []}


def _user_label(row: dict, uid) -> str:
    nm = (row or {}).get("full_name") or (("@" + row["username"]) if (row or {}).get("username") else "User")
    return f"{nm} ({uid})"


def describe_user(row: dict, uid, fields: dict) -> dict | None:
    parts_b, parts_a = [], []
    if "is_admin" in fields and int(row.get("is_admin") or 0) != int(fields["is_admin"]):
        parts_b.append(f"Admin: {'yes' if row.get('is_admin') else 'no'}"), parts_a.append(f"Admin: {'yes' if fields['is_admin'] else 'no'}")
    if "is_allowed" in fields and int(row.get("is_allowed") or 0) != int(fields["is_allowed"]):
        parts_b.append(f"Access: {'allowed' if row.get('is_allowed') else 'blocked'}"), parts_a.append(f"Access: {'allowed' if fields['is_allowed'] else 'blocked'}")
    if not parts_b:
        return None
    return {"title": f"User · {_user_label(row, uid)}", "before": " · ".join(parts_b), "after": " · ".join(parts_a), "lines": []}


def render_entry(e: dict) -> str:
    L = [f"⚙️ <b>{esc(e['title'])}</b>"]
    if e.get("before") or e.get("after"):
        L += [f"Before: {esc(e['before'])}", f"After: {esc(e['after'])}"]
    L += [esc(x) for x in e.get("lines", [])]
    return "<blockquote>" + "\n".join(L) + "</blockquote>"


def render_message(actor: str, items: list) -> str:
    head = f"🔔 <b>Admin change</b>\n<blockquote>👤 {esc(actor)}\n🕒 {fmt_dt(time.time())}</blockquote>"
    shown = items[:10]
    more = f"\n<i>… and {len(items) - 10} more change(s) (see Admin Activity log)</i>" if len(items) > 10 else ""
    return head + "\n" + "\n".join(render_entry(e) for e in shown) + more


# ------------------------------------------------------------------ hook (called by DB)
async def setup(db) -> None:
    await db.x("CREATE TABLE IF NOT EXISTS audit_log(id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, actor_id INTEGER, actor_name TEXT, title TEXT, before TEXT, after TEXT)")
    db.on_change = lambda kind, key, old, new: on_change(db, kind, key, old, new)


async def alerts_on(db) -> bool:
    return (await db.sget("audit_on") or "1") == "1"


async def on_change(db, kind: str, key, old, new) -> None:
    """kind: 'setting' (key, old, new values) | 'user' (key=user id, old=row dict, new=changed fields) | 'note' (key=title, new=detail)."""
    actor = ACTOR.get()
    if not actor:
        return                                                    # background jobs, startup seeding: not a person using the panel
    if kind == "setting":
        e = describe(key, old, new)
    elif kind == "user":
        e = describe_user(old or {}, key, new)
    else:
        e = {"title": str(key), "before": "", "after": "", "lines": [str(new)]}
    if not e:
        return
    uid, name = actor
    await db.x("INSERT INTO audit_log(ts,actor_id,actor_name,title,before,after) VALUES(?,?,?,?,?,?)",
               (int(time.time()), uid, name, e["title"], (e["before"] or " ".join(e["lines"]))[:300], e["after"][:300]))
    if uid in cfg.ADMIN_IDS or not await alerts_on(db):
        return                                                    # the owner's own changes are logged but not announced
    slot = _pending.setdefault(uid, {"name": name, "items": [], "task": None})
    slot["items"].append(e)
    if slot["task"] is None:
        slot["task"] = asyncio.create_task(_flush(uid))


async def _flush(uid: int) -> None:
    await asyncio.sleep(DELAY)
    slot = _pending.pop(uid, None)
    if not slot or not slot["items"]:
        return
    text = render_message(slot["name"], slot["items"])
    for aid in cfg.ADMIN_IDS:
        try:
            await ctx.bot.send_message(aid, text)
        except Exception as e:
            log.warning("admin change alert to %s failed: %s", aid, e)


# ------------------------------------------------------------------ owner screen
def _owner(uid) -> bool:
    return uid in cfg.ADMIN_IDS


async def _screen():
    db = ctx.db
    on = await alerts_on(db)
    rows = await db.q("SELECT * FROM audit_log ORDER BY id DESC LIMIT 15")
    L = [f"{fmt_dt(r['ts'])} • {esc(r['actor_name'])}\n   {esc(r['title'])}: {esc(r['before'] or '—')} → {esc(r['after'] or '—')}" for r in rows]
    body = "\n\n".join(L) if L else "No changes recorded yet."
    state = "🟢 Alerts are <b>ON</b> — you are told when an admin changes something." if on else "🔴 Alerts are <b>OFF</b> — changes are only logged."
    text = f"🔔 <b>Admin Activity</b>\n\n{state}\n<i>Your own changes are logged but never announced.</i>\n\n<blockquote>{body}</blockquote>"
    return text[:3900], K.kb([K.B("🔴 Turn alerts OFF" if on else "🟢 Turn alerts ON", "ad:au:t", "danger" if on else "success")],
                             [K.B("🗑 Clear log", "ad:au:c", "danger")], [K.B("« Admin Panel", "ad:home")])


@router.callback_query(F.data == "ad:au")
async def cb_au(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.clear()
    text, kb = await _screen()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data == "ad:au:t")
async def cb_toggle(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await ctx.db.sset("audit_on", "0" if await alerts_on(ctx.db) else "1")
    await c.answer("Saved")
    await cb_au(c, state)


@router.callback_query(F.data == "ad:au:c")
async def cb_clear(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await ctx.db.x("DELETE FROM audit_log")
    await c.answer("Log cleared")
    await cb_au(c, state)
