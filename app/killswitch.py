"""Emergency stop (owner only): pauses ALL monitoring except the owner's own targets, with one tap. Tap again to resume.

Admin Panel -> 🛑 Emergency Stop.  While it is ON the scheduler checks only targets that belong to an owner id,
so no user or admin alert can be sent.  Nothing is deleted or changed: targets keep their status and settings, and
when you resume, the checks restart (paced, not all in the same second).
"""
from __future__ import annotations

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from . import keyboards as K
from .bot import Access, ctx, safe_edit
from .config import cfg

router = Router()
router.message.middleware(Access())
router.callback_query.middleware(Access())
KEY = "stop_all"


async def is_on(db) -> bool:
    return (await db.sget(KEY) or "0") == "1"


async def owner_filter(db) -> tuple[str, tuple]:
    """SQL fragment for the scheduler: when the stop is ON only the owner's targets are due."""
    if not await is_on(db):
        return "", ()
    ids = [int(i) for i in cfg.ADMIN_IDS] or [0]
    return f" AND owner_id IN ({','.join('?' * len(ids))})", tuple(ids)


async def _screen():
    on = await is_on(ctx.db)
    mine = await ctx.db.scalar(f"SELECT COUNT(*) FROM targets WHERE owner_id IN ({','.join(str(int(i)) for i in cfg.ADMIN_IDS) or '0'})")
    total = await ctx.db.scalar("SELECT COUNT(*) FROM targets")
    if on:
        text = (f"🛑 <b>Emergency Stop is ON</b>\n\nMonitoring is paused for everyone except you.\n"
                f"▶ Running: <b>{mine}</b> of your targets\n⏸ Paused: <b>{total - mine}</b> targets of other users\n\n"
                f"No alerts go to users or admins. Nothing was deleted.")
        kb = K.kb([K.B("▶ Resume everyone", "ad:ks:off", "success")], [K.B("« Admin Panel", "ad:home")])
    else:
        text = (f"🛑 <b>Emergency Stop</b>\n\nPauses monitoring for <b>every user and admin</b>; only your own targets keep running.\n"
                f"Use it when alerts look wrong (false ban / back-online alerts).\n\nTargets now: <b>{total}</b> (yours: {mine})")
        kb = K.kb([K.B("🛑 Stop everyone except me", "ad:ks:on", "danger")], [K.B("« Admin Panel", "ad:home")])
    return text, kb


@router.callback_query(F.data == "ad:ks")
async def cb_ks(c: CallbackQuery, state: FSMContext):
    if c.from_user.id not in cfg.ADMIN_IDS:
        await c.answer("Owner only", show_alert=True)
        return
    text, kb = await _screen()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data.in_({"ad:ks:on", "ad:ks:off"}))
async def cb_toggle(c: CallbackQuery, state: FSMContext):
    if c.from_user.id not in cfg.ADMIN_IDS:
        await c.answer("Owner only", show_alert=True)
        return
    on = c.data.endswith(":on")
    await ctx.db.sset(KEY, "1" if on else "0")
    text, kb = await _screen()
    await safe_edit(c.message, text, kb)
    await c.answer("🛑 Stopped for everyone except you" if on else "▶ Monitoring resumed")
