"""Admin permissions: the owner decides which Admin Panel features each admin may open.

Owner: Admin Panel -> 🛡 Admin Permissions -> pick an admin -> tap a feature to allow (✅) or block (⛔).
Blocked features are hidden from that admin's panel and refuse to open (also through old buttons / commands).
Default = everything an admin could always use stays allowed. Owner-only features are never shown to admins.
"""
from __future__ import annotations

import json

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from . import keyboards as K
from .bot import Access, ctx, safe_edit
from .config import cfg
from .util import esc

router = Router()
router.message.middleware(Access())
router.callback_query.middleware(Access())

# key -> (label, callback prefixes). The longest matching prefix wins.
PERMS = {
    "dash": ("📊 Dashboard", ("ad:dash",)),
    "intervals": ("⏱ Intervals", ("ad:iv", "ad:i:")),
    "general": ("⚙️ General", ("ad:gen", "ad:g:", "ad:tz")),
    "papi": ("🔌 Private APIs", ("ad:papi", "ad:purl", "ad:ptest", "ad:pprox", "ad:ps:", "ad:pa:", "ad:pt:", "ad:pd:")),
    "keys": ("🔑 API Keys", ("ad:keys", "ad:k:", "ad:kd:")),
    "storybot": ("🎞 Story Bot", ("ad:sbot", "ad:sb:")),
    "profilebot": ("👤 Profile Bot", ("ad:pb",)),
    "proxies": ("🌐 Proxies", ("ad:px",)),
    "ub": ("📱 Telegram UB", ("ad:ub",)),
    "users": ("👥 Users", ("ad:us", "ad:ua", "ad:ut:", "ad:uv:")),
    "grant": ("🎁 Plans & limits for users", ("uc:",)),
    "feed": ("📡 Status Feed", ("ad:fd",)),
    "maint": ("🛠 Maintenance mode", ("ad:mt",)),
}
ALLT_KEY = "admin_alltargets"          # JSON list of admin ids the owner allowed to see / manage ALL targets
OWNER_ONLY = ("ad:pl", "ad:pm", "ad:bk", "ad:bc", "ad:tw", "ad:fj", "ad:au", "ad:ap", "ad:pp", "ad:ks", "ta:")      # never shown to admins
CMD = {"storybot": "storybot", "setfeed": "feed"}
_PFX = sorted(((p, k) for k, (_, ps) in PERMS.items() for p in ps), key=lambda x: -len(x[0]))


async def sees_all(db, uid: int) -> bool:
    """Owner always; an admin only when the owner switched 'All targets access' on for them."""
    if uid in cfg.ADMIN_IDS:
        return True
    try:
        return int(uid) in {int(x) for x in json.loads(await db.sget(ALLT_KEY) or "[]")}
    except Exception:
        return False


def perm_for(data: str) -> str | None:
    for p, k in _PFX:
        if data.startswith(p):
            return k
    return None


def _owner(uid) -> bool:
    return uid in cfg.ADMIN_IDS


async def _all(db) -> dict:
    try:
        return {str(k): list(v) for k, v in json.loads(await db.sget("admin_perms") or "{}").items()}
    except Exception:
        return {}


async def blocked(db, uid: int) -> set:
    return set((await _all(db)).get(str(uid), []))


async def deny(event, uid: int) -> bool:
    """Access middleware hook for a non-owner admin. True = refused (the admin has been told)."""
    data = getattr(event, "data", None)
    if data is not None:                                           # button
        if data.startswith(OWNER_ONLY) and data.startswith(("ad:", "ta:")):
            return False                                           # those handlers already say "Owner only"
        k = perm_for(data)
        if k and k in await blocked(ctx.db, uid):
            await event.answer("🔒 You do not have access to this. Please ask the owner.", show_alert=True)
            return True
        return False
    text = (getattr(event, "text", "") or "")
    if text.startswith("/"):
        k = CMD.get(text[1:].split()[0].split("@")[0].lower())
        if k and k in await blocked(ctx.db, uid):
            await event.answer("🔒 You do not have access to this. Please ask the owner.")
            return True
    return False


def _cd(b):
    return getattr(b, "callback_data", None) or getattr(b, "kw", {}).get("callback_data")


async def filtered(kb, uid: int):
    """The admin home keyboard without the buttons this admin may not use (owner sees everything)."""
    if _owner(uid):
        return kb
    bl = await blocked(ctx.db, uid)
    allt = await sees_all(ctx.db, uid)
    rows = []
    for row in kb.inline_keyboard:
        keep = []
        for b in row:
            d = _cd(b)
            if d and d.startswith(OWNER_ONLY):
                continue
            if d and perm_for(d) in bl:
                continue
            if d == "ad:wl:0" and not allt:
                b = K.B("📋 My Targets", "ad:wl:0", "primary")
            keep.append(b)
        if keep:
            rows.append(keep)
    return K.kb(*rows)


# ------------------------------------------------------------------ owner screens
async def _admins(db) -> list:
    return await db.q("SELECT tg_id, full_name, username FROM users WHERE is_admin=1 ORDER BY created_at")


async def _list_screen():
    allp = await _all(ctx.db)
    rows = []
    for u in await _admins(ctx.db):
        if u["tg_id"] in cfg.ADMIN_IDS:
            continue
        nm = (u["full_name"] or u["username"] or str(u["tg_id"]))[:20]
        n = len(allp.get(str(u["tg_id"]), []))
        rows.append([K.B(f"🛡 {nm} • {'all allowed' if not n else str(n) + ' blocked'}", f"ad:ap:v:{u['tg_id']}", "primary" if not n else "danger")])
    body = ("Pick an admin to choose which features they may use." if rows else
            "You have no admins yet. Make someone an admin from <b>Users</b>.")
    return f"🛡 <b>Admin Permissions</b>\n\n<blockquote>{body}</blockquote>", K.kb(*rows, [K.B("« Admin Panel", "ad:home")])


async def _admin_screen(uid: int):
    u = await ctx.db.one("SELECT full_name, username FROM users WHERE tg_id=?", (uid,)) or {}
    bl = await blocked(ctx.db, uid)
    nm = u.get("full_name") or (("@" + u["username"]) if u.get("username") else str(uid))
    btns = [K.B(("⛔ " if k in bl else "✅ ") + lab, f"ad:ap:t:{uid}:{k}", "danger" if k in bl else "success") for k, (lab, _) in PERMS.items()]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    on = await sees_all(ctx.db, uid)
    rows.append([K.B(("✅ " if on else "⛔ ") + "All targets: view & manage", f"ad:ap:s:{uid}", "success" if on else "danger")])
    rows.append([K.B("✅ Allow all", f"ad:ap:a:{uid}", "success"), K.B("⛔ Block all", f"ad:ap:b:{uid}", "danger")])
    rows.append([K.B("« Admins", "ad:ap")])
    text = (f"🛡 <b>{esc(nm)}</b> • <code>{uid}</code>\n\n<blockquote>Tap a feature to switch it.\n✅ allowed   ⛔ blocked "
            "(hidden from the admin's panel)</blockquote>\n<b>All targets</b>: off = the admin sees and manages only their own targets; on = every user's targets.\n<i>Plans, Premium Emoji, Backup, Broadcast and Paywall are always owner-only.</i>")
    return text, K.kb(*rows)


async def _save(uid: int, keys: set) -> None:
    allp = await _all(ctx.db)
    if keys:
        allp[str(uid)] = sorted(keys)
    else:
        allp.pop(str(uid), None)
    await ctx.db.sset("admin_perms", json.dumps(allp))


@router.callback_query(F.data == "ad:ap")
async def cb_list(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.clear()
    text, kb = await _list_screen()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data.startswith("ad:ap:v:"))
async def cb_view(c: CallbackQuery):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    text, kb = await _admin_screen(int(c.data.split(":")[3]))
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data.startswith("ad:ap:t:"))
async def cb_toggle(c: CallbackQuery):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    _, _, _, uid, key = c.data.split(":", 4)
    if key not in PERMS:
        return await c.answer()
    bl = await blocked(ctx.db, int(uid))
    bl ^= {key}
    await _save(int(uid), bl)
    text, kb = await _admin_screen(int(uid))
    await safe_edit(c.message, text, kb)
    await c.answer("⛔ Blocked" if key in bl else "✅ Allowed")


@router.callback_query(F.data.startswith("ad:ap:s:"))
async def cb_alltargets(c: CallbackQuery):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    uid = int(c.data.split(":")[3])
    try:
        ids = {int(x) for x in json.loads(await ctx.db.sget(ALLT_KEY) or "[]")}
    except Exception:
        ids = set()
    ids ^= {uid}
    await ctx.db.sset(ALLT_KEY, json.dumps(sorted(ids)))
    text, kb = await _admin_screen(uid)
    await safe_edit(c.message, text, kb)
    await c.answer("✅ Can see & manage all targets" if uid in ids else "⛔ Own targets only")


@router.callback_query(F.data.startswith(("ad:ap:a:", "ad:ap:b:")))
async def cb_all(c: CallbackQuery):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    _, _, mode, uid = c.data.split(":")
    await _save(int(uid), set(PERMS) if mode == "b" else set())
    text, kb = await _admin_screen(int(uid))
    await safe_edit(c.message, text, kb)
    await c.answer("⛔ All blocked" if mode == "b" else "✅ All allowed")
