"""User 360: everything about ONE user or admin on a single screen, with every control one tap away.

Admin Panel -> Users -> user -> 🔍 Full details (owner, or an admin the owner gave 'All targets access').
Shows: identity and role, access (plan / trial / referrals), effective limit and check interval (and where they come from),
targets with their own interval and next check, recent events and - for admins - what they may open and what they changed
(this is the answer to "who set that interval?"). Buttons lead to the existing controls (Plan & Limits, block, admin rights).
"""
from __future__ import annotations

import json
import time

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from . import keyboards as K
from . import perms
from . import plans as PL
from . import trial as TR
from .bot import Access, ctx, safe_edit
from .config import cfg
from .util import esc, fmt_dt

router = Router()
router.message.middleware(Access())
router.callback_query.middleware(Access())

PAGE = 8
ICON = {"instagram": "📸", "facebook": "📘", "tiktok": "🎵", "telegram": "✈️", "telegram_bot": "🤖", "snapchat": "👻",
        "x": "𝕏", "youtube": "▶️", "github": "🐙", "pinterest": "📌"}


def _ago(ts) -> str:
    if not ts:
        return "—"
    d = int(time.time() - ts)
    if d < 0:
        return "in " + _span(-d)
    return _span(d) + " ago"


def _span(s: int) -> str:
    if s < 90:
        return f"{s}s"
    if s < 5400:
        return f"{s // 60}m"
    if s < 172800:
        return f"{s // 3600}h {(s % 3600) // 60:02d}m"
    return f"{s // 86400}d"


async def _allowed(uid: int) -> bool:
    return await perms.sees_all(ctx.db, uid)


async def _iv_text(uid: int) -> str:
    cu = await ctx.db.one("SELECT targets, interval FROM user_custom WHERE tg_id=?", (uid,)) if await _has_custom() else None
    if cu and cu["interval"]:
        return f"{cu['interval']} min (personal)"
    return "standard (per service)"


async def _has_custom() -> bool:
    try:
        await ctx.db.scalar("SELECT COUNT(*) FROM user_custom")
        return True
    except Exception:
        return False


async def render(uid: int, viewer: int, page: int = 0, mode: str = "main"):
    db = ctx.db
    u = await db.one("SELECT * FROM users WHERE tg_id=?", (uid,))
    if not u:
        return "❌ User not found.", K.kb([K.B("« Users", "ad:us:0")])
    owner = uid in cfg.ADMIN_IDS
    role = "👑 Owner" if owner else ("🛡 Admin" if u["is_admin"] else "👤 User")
    name = esc(u["full_name"] or "User")
    ntar = await db.scalar("SELECT COUNT(*) FROM targets WHERE owner_id=?", (uid,))
    head = (f"🔍 <b>{name}</b>\n\n🆔 <code>{uid}</code>  •  {('@' + esc(u['username'])) if u['username'] else 'no username'}\n"
            f"🎭 {role}  •  {'✅ Allowed' if (u['is_allowed'] or u['is_admin']) else '⛔ Blocked'}\n"
            f"📅 Joined: {fmt_dt(u['created_at']) if u['created_at'] else '—'}\n")
    rows: list = []

    if mode == "targets":
        total = ntar
        pages = max(1, (total + PAGE - 1) // PAGE)
        page = max(0, min(page, pages - 1))
        ts = await db.q("SELECT * FROM targets WHERE owner_id=? ORDER BY id DESC LIMIT ? OFFSET ?", (uid, PAGE, page * PAGE))
        lines = []
        for t in ts:
            iv = (await ctx.engine.interval_seconds(t["platform"], t["ttype"], uid)) // 60
            state = "⏸ paused" if t["paused"] else ("🟢" if t["status"] in ("active", "live", "ok") else "🔴 " + esc(str(t["status"])))
            lines.append(f"{ICON.get(t['platform'], '•')} <b>{esc(t['value'])}</b> · {esc(t['ttype'])}\n"
                         f"   {state} · every {iv} min · last {_ago(t['last_check_at'])} · next {_ago(t['next_check_at'])}")
        text = head + f"\n📋 <b>Targets</b> ({total})\n\n" + ("\n".join(lines) if lines else "<i>No targets.</i>")
        if pages > 1:
            nav = []
            if page > 0:
                nav.append(K.B("◀ Prev", f"ud:t:{uid}:{page - 1}"))
            nav.append(K.B(f"{page + 1}/{pages}", f"ud:t:{uid}:{page}"))
            if page < pages - 1:
                nav.append(K.B("Next ▶", f"ud:t:{uid}:{page + 1}"))
            rows.append(nav)
        rows.append([K.B("« Full details", f"ud:{uid}")])
        return text, K.kb(*rows)

    if mode == "log":
        a = await db.q("SELECT * FROM audit_log WHERE actor_id=? ORDER BY id DESC LIMIT 12", (uid,)) if await _has_audit() else []
        lines = [f"• {esc(r['title'])}\n   <i>{esc((r['before'] or '')[:60])}{' → ' if r['after'] else ''}{esc((r['after'] or '')[:60])}</i>\n   {fmt_dt(r['ts'])}" for r in a]
        text = head + "\n🧾 <b>Changes made in the Admin Panel</b>\n\n" + ("\n".join(lines) if lines else "<i>Nothing changed yet.</i>")
        return text, K.kb([K.B("« Full details", f"ud:{uid}")])

    # ---- main screen
    st = await TR.access_state(db, dict(u))
    kind = st["kind"]
    if kind == "staff":
        acc = "FULL ACCESS (staff)"
    elif kind == "plan":
        acc = f"{esc(PL._pname(await PL.load_plans(db), st['key']))} • until {fmt_dt(st['until'])}"
    elif kind == "trial":
        acc = f"Free trial • {TR.left_text(st['left'])} left"
    else:
        acc = {"expired": "Trial ended – no plan", "new": "No plan yet", "open": "Open access"}.get(kind, kind)
    lim = await PL.limit_for(db, uid, bool(u["is_admin"]), u["max_targets"])
    cu = await db.one("SELECT targets, interval FROM user_custom WHERE tg_id=?", (uid,)) if await _has_custom() else None
    refs = await db.scalar("SELECT COUNT(*) FROM referrals WHERE referrer=?", (uid,))
    by = await db.scalar("SELECT referrer FROM referrals WHERE referee=?", (uid,))
    live = await db.scalar("SELECT COUNT(*) FROM targets WHERE owner_id=? AND is_active=1 AND paused=0", (uid,))
    bad = await db.scalar("SELECT COUNT(*) FROM targets WHERE owner_id=? AND status NOT IN ('active','live','ok')", (uid,))
    body = (f"\n💎 <b>Access</b>: {acc}\n"
            f"🎯 Target limit: <b>{'unlimited' if lim is None else lim}</b>{' (personal)' if cu and cu['targets'] else ''}\n"
            f"⏱ Check interval: <b>{(str(cu['interval']) + ' min (personal)') if cu and cu['interval'] else 'standard'}</b>\n"
            f"🤝 Referrals: <b>{refs}</b>" + (f"  •  joined via <code>{by}</code>" if by else "") + "\n"
            f"\n📋 Targets: <b>{ntar}</b>  (🟢 {live} watching · 🔴 {bad} alerted)\n")
    ts = await db.q("SELECT * FROM targets WHERE owner_id=? ORDER BY id DESC LIMIT 5", (uid,))
    for t in ts:
        body += f"   {ICON.get(t['platform'], '•')} {esc(t['value'])} · {esc(t['ttype'])} · {esc(str(t['status']))}\n"
    ev = await db.q("SELECT * FROM events WHERE owner_id=? ORDER BY id DESC LIMIT 4", (uid,)) if await _has_events() else []
    if ev:
        body += "\n🕘 <b>Latest events</b>\n" + "\n".join(f"   {esc(str(e['event']))} · {esc(str(e['value']))} · {_ago(e['ts'])}" for e in ev) + "\n"
    if u["is_admin"] and not owner:
        bl = sorted(await perms.blocked(db, uid))
        allt = await perms.sees_all(db, uid)
        n = await db.scalar("SELECT COUNT(*) FROM audit_log WHERE actor_id=?", (uid,)) if await _has_audit() else 0
        body += (f"\n🛡 <b>Admin</b>\n   Blocked features: {', '.join(bl) if bl else 'none'}\n"
                 f"   Sees all targets: {'yes' if allt else 'no (own only)'}\n   Changes made: {n}\n")

    if not owner:
        rows.append([K.B("🎁 Plan & Limits", f"uc:{uid}", "primary")])
        if not u["is_admin"]:
            rows.append([K.B("⛔ Block" if u["is_allowed"] else "✅ Allow", f"ad:ut:{uid}", "danger" if u["is_allowed"] else "success")])
        if viewer in cfg.ADMIN_IDS:
            rows.append([K.B("🛡 Remove admin" if u["is_admin"] else "🛡 Make admin", f"ad:ur:{uid}", "danger" if u["is_admin"] else "primary")])
            if u["is_admin"]:
                rows.append([K.B("🔐 Permissions", f"ad:ap:v:{uid}", "primary"), K.B("👁 All targets", f"ad:ap:s:{uid}")])
    if ntar:
        rows.append([K.B(f"📋 All targets ({ntar})", f"ud:t:{uid}:0")])
    if u["is_admin"] and not owner:
        rows.append([K.B("🧾 Changes made", f"ud:l:{uid}")])
    rows.append([K.B("🔄 Refresh", f"ud:{uid}"), K.B("« Users", "ad:us:0")])
    return head + body, K.kb(*rows)


async def _has_audit() -> bool:
    try:
        await ctx.db.scalar("SELECT COUNT(*) FROM audit_log")
        return True
    except Exception:
        return False


async def _has_events() -> bool:
    try:
        await ctx.db.scalar("SELECT COUNT(*) FROM events")
        return True
    except Exception:
        return False


async def _go(c: CallbackQuery, uid: int, page: int = 0, mode: str = "main"):
    if not await _allowed(c.from_user.id):
        await c.answer("Not available", show_alert=True)
        return
    text, kb = await render(uid, c.from_user.id, page, mode)
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data.startswith("ud:t:"))
async def cb_targets(c: CallbackQuery, state: FSMContext):
    _, _, uid, page = c.data.split(":")
    await _go(c, int(uid), int(page), "targets")


@router.callback_query(F.data.startswith("ud:l:"))
async def cb_log(c: CallbackQuery, state: FSMContext):
    await _go(c, int(c.data.split(":")[2]), 0, "log")


@router.callback_query(F.data.startswith("ud:"))
async def cb_main(c: CallbackQuery, state: FSMContext):
    parts = c.data.split(":")
    if len(parts) != 2 or not parts[1].lstrip("-").isdigit():
        return
    await _go(c, int(parts[1]))
