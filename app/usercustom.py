"""Plan & limits for ONE user: give a plan, add / remove plan days, and set a personal targets limit and check interval.

Admin Panel -> Users -> user -> 🎁 Plan & Limits.  Admins can do this too (if the owner allows 🎁 in Admin Permissions);
every change made by an admin is announced to the owner (Admin Activity) and the user is told about it.
A personal interval / limit overrides the standard one for that user only, and can be reset any time.
"""
from __future__ import annotations

import time

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from . import keyboards as K
from . import plans as PL
from .bot import Access, ctx, safe_edit, send
from .config import cfg
from .util import esc, fmt_dt, fmt_duration

router = Router()
router.message.middleware(Access())
router.callback_query.middleware(Access())


class UC(StatesGroup):
    targets = State()
    interval = State()


async def setup(db) -> None:
    await db.x("CREATE TABLE IF NOT EXISTS user_custom(tg_id INTEGER PRIMARY KEY, targets INTEGER, interval INTEGER)")


async def get_custom(db, uid: int) -> dict:
    try:
        return await db.one("SELECT targets, interval FROM user_custom WHERE tg_id=?", (uid,)) or {"targets": None, "interval": None}
    except Exception:
        return {"targets": None, "interval": None}


async def _set(db, uid: int, col: str, val) -> None:
    await db.x(f"INSERT INTO user_custom(tg_id,{col}) VALUES(?,?) ON CONFLICT(tg_id) DO UPDATE SET {col}=excluded.{col}", (uid, val))


async def adjust_days(db, uid: int, days: int):
    """Add / remove plan days. Returns the new 'until' or None when the user has no active plan."""
    row = await db.one("SELECT * FROM user_plans WHERE tg_id=?", (uid,))
    now = int(time.time())
    if not row or not row["until"] or row["until"] <= now:
        return None
    until = max(now, row["until"] + days * 86400)
    await db.x("UPDATE user_plans SET until=? WHERE tg_id=?", (until, uid))
    return until


async def _staff(c) -> bool:
    if c.from_user.id in cfg.ADMIN_IDS:
        return True
    return bool(await ctx.db.scalar("SELECT is_admin FROM users WHERE tg_id=?", (c.from_user.id,), 0))


async def _name(uid: int) -> str:
    u = await ctx.db.one("SELECT full_name, username FROM users WHERE tg_id=?", (uid,)) or {}
    return u.get("full_name") or (("@" + u["username"]) if u.get("username") else "User")


async def _screen(uid: int):
    db = ctx.db
    plans = await PL.load_plans(db)
    key, until = await PL.user_plan(db, uid)
    cu = await get_custom(db, uid)
    left = f"  ({fmt_duration(until - time.time())} left)" if until else ""
    text = (f"🎁 <b>Plan &amp; Limits</b> • {esc(await _name(uid))} <code>{uid}</code>\n\n<blockquote>"
            f"💎 Plan: <b>{esc(PL._pname(plans, key))}</b>\n"
            f"⏳ Active until: <b>{fmt_dt(until) if until else '—'}</b>{left}\n"
            f"🎯 Targets limit: <b>{cu['targets'] if cu['targets'] else 'standard'}</b>{' (personal)' if cu['targets'] else ''}\n"
            f"⏱ Check interval: <b>{'every ' + str(cu['interval']) + ' min' if cu['interval'] else 'standard'}</b>{' (personal)' if cu['interval'] else ''}"
            "</blockquote>\n<i>Personal values apply to this user only. A new interval is used from the next check.</i>")
    rows = [[K.B("➖7d", f"uc:d:{uid}:-7", "danger"), K.B("➖1d", f"uc:d:{uid}:-1", "danger"), K.B("➕1d", f"uc:d:{uid}:1", "success"),
             K.B("➕7d", f"uc:d:{uid}:7", "success"), K.B("➕30d", f"uc:d:{uid}:30", "success")],
            [K.B("🎟 Give / change plan", f"uc:gp:{uid}", "primary")],
            [K.B("🎯 Targets limit", f"uc:t:{uid}", "primary"), K.B("⏱ Check interval", f"uc:i:{uid}", "primary")]]
    if cu["targets"] or cu["interval"]:
        rows.append([K.B("♻️ Reset personal limits", f"uc:r:{uid}", "danger")])
    rows.append([K.B("« User", f"ad:uv:{uid}")])
    return text, K.kb(*rows)


async def _show(c: CallbackQuery, uid: int, note: str = ""):
    text, kb = await _screen(uid)
    await safe_edit(c.message, (note + "\n\n" if note else "") + text, kb)


@router.callback_query(F.data.regexp(r"^uc:\d+$"))
async def cb_home(c: CallbackQuery, state: FSMContext):
    if not await _staff(c):
        return await c.answer()
    await state.clear()
    await _show(c, int(c.data.split(":")[1]))
    await c.answer()


@router.callback_query(F.data.regexp(r"^uc:d:\d+:-?\d+$"))
async def cb_days(c: CallbackQuery):
    if not await _staff(c):
        return await c.answer()
    _, _, uid, d = c.data.split(":")
    uid, d = int(uid), int(d)
    until = await adjust_days(ctx.db, uid, d)
    if until is None:
        return await c.answer("This user has no active plan. Use “Give / change plan” first.", show_alert=True)
    await ctx.db.note("Plan time changed", f"{await _name(uid)} ({uid}): {d:+d} day(s) → until {fmt_dt(until)}")
    await send(uid, f"⏳ Your plan time was updated. It is now active until <b>{fmt_dt(until)}</b>.")
    await _show(c, uid, f"✅ {d:+d} day(s) applied.")
    await c.answer("Saved")


@router.callback_query(F.data.regexp(r"^uc:gp:\d+$"))
async def cb_pick_plan(c: CallbackQuery):
    if not await _staff(c):
        return await c.answer()
    uid = int(c.data.split(":")[2])
    plans = [p for p in await PL.load_plans(ctx.db) if p["key"] != "free"]
    btns = [K.B(p["name"], f"uc:gk:{uid}:{p['key']}", "primary") for p in plans]
    await safe_edit(c.message, "🎟 <b>Choose a plan</b>", K.kb(*[btns[i:i + 2] for i in range(0, len(btns), 2)], [K.B("« Back", f"uc:{uid}")]))
    await c.answer()


@router.callback_query(F.data.regexp(r"^uc:gk:\d+:\w+$"))
async def cb_pick_days(c: CallbackQuery):
    if not await _staff(c):
        return await c.answer()
    _, _, uid, key = c.data.split(":")
    await safe_edit(c.message, "🎟 <b>For how many days?</b>",
                    K.kb([K.B(f"{d} days", f"uc:gd:{uid}:{key}:{d}", "success") for d in (7, 15, 30)],
                         [K.B(f"{d} days", f"uc:gd:{uid}:{key}:{d}", "success") for d in (60, 90, 365)], [K.B("« Back", f"uc:gp:{uid}")]))
    await c.answer()


@router.callback_query(F.data.regexp(r"^uc:gd:\d+:\w+:\d+$"))
async def cb_give(c: CallbackQuery):
    if not await _staff(c):
        return await c.answer()
    _, _, uid, key, days = c.data.split(":")
    uid, days = int(uid), int(days)
    plans = await PL.load_plans(ctx.db)
    if key not in [p["key"] for p in plans] or not 1 <= days <= 3650:
        return await c.answer("Invalid plan", show_alert=True)
    until = await PL.grant(ctx.db, uid, key, days)
    name = PL._pname(plans, key)
    await ctx.db.note("Plan granted", f"{await _name(uid)} ({uid}): {name} for {days} days → until {fmt_dt(until)}")
    await send(uid, f"🎁 You received <b>{esc(name)}</b> for {days} days. Active until {fmt_dt(until)}.")
    await _show(c, uid, f"✅ <b>{esc(name)}</b> granted for {days} days.")
    await c.answer("Granted")


async def _ask(c: CallbackQuery, state: FSMContext, st, what: str, hint: str, uid: int):
    await state.set_state(st)
    await state.update_data(uc_uid=uid)
    await safe_edit(c.message, f"{what}\n\n{hint}", K.kb([K.B("♻️ Back to standard", f"uc:{what_key(st)}:{uid}", "danger")], [K.B("« Cancel", f"uc:{uid}")]))
    await c.answer()


def what_key(st) -> str:
    return "tr" if st is UC.targets else "ir"


@router.callback_query(F.data.regexp(r"^uc:t:\d+$"))
async def cb_targets(c: CallbackQuery, state: FSMContext):
    if not await _staff(c):
        return await c.answer()
    await _ask(c, state, UC.targets, "🎯 <b>Targets limit for this user</b>", "Send a number (1 – 10000).", int(c.data.split(":")[2]))


@router.callback_query(F.data.regexp(r"^uc:i:\d+$"))
async def cb_interval(c: CallbackQuery, state: FSMContext):
    if not await _staff(c):
        return await c.answer()
    await _ask(c, state, UC.interval, "⏱ <b>Check interval for this user</b>", "Send the minutes between checks (1 – 1440).\nExample: <code>5</code>", int(c.data.split(":")[2]))


async def _reset(c: CallbackQuery, state: FSMContext, uid: int, col: str, label: str):
    await state.clear()
    await _set(ctx.db, uid, col, None)
    await ctx.db.note("Personal limit reset", f"{await _name(uid)} ({uid}): {label} back to standard")
    await _show(c, uid, f"♻️ {label} is back to standard.")
    await c.answer("Reset")


@router.callback_query(F.data.regexp(r"^uc:tr:\d+$"))
async def cb_tr(c: CallbackQuery, state: FSMContext):
    if await _staff(c):
        await _reset(c, state, int(c.data.split(":")[2]), "targets", "Targets limit")


@router.callback_query(F.data.regexp(r"^uc:ir:\d+$"))
async def cb_ir(c: CallbackQuery, state: FSMContext):
    if await _staff(c):
        await _reset(c, state, int(c.data.split(":")[2]), "interval", "Check interval")


@router.callback_query(F.data.regexp(r"^uc:r:\d+$"))
async def cb_reset_all(c: CallbackQuery, state: FSMContext):
    if not await _staff(c):
        return await c.answer()
    uid = int(c.data.split(":")[2])
    await ctx.db.x("DELETE FROM user_custom WHERE tg_id=?", (uid,))
    await ctx.db.note("Personal limits reset", f"{await _name(uid)} ({uid}): all personal limits removed")
    await _show(c, uid, "♻️ Personal limits removed.")
    await c.answer("Reset")


async def _got(m: Message, state: FSMContext, col: str, lo: int, hi: int, label: str, unit: str):
    d = await state.get_data()
    uid = d.get("uc_uid")
    if not uid or not (m.text or "").strip().isdigit() or not lo <= int(m.text) <= hi:
        return await m.answer(f"❌ Send a whole number between {lo} and {hi}.")
    v = int(m.text)
    await state.clear()
    await _set(ctx.db, uid, col, v)
    await ctx.db.note("Personal limit set", f"{await _name(uid)} ({uid}): {label} = {v}{unit}")
    await send(uid, f"⚙️ Your account settings were updated: <b>{label}</b> is now <b>{v}{unit}</b>.")
    text, kb = await _screen(uid)
    await m.answer(f"✅ {label} set to {v}{unit}.\n\n" + text, reply_markup=kb)


async def _is_staff_msg(m: Message) -> bool:
    return m.from_user.id in cfg.ADMIN_IDS or bool(await ctx.db.scalar("SELECT is_admin FROM users WHERE tg_id=?", (m.from_user.id,), 0))


@router.message(UC.targets, F.text)
async def got_targets(m: Message, state: FSMContext):
    if await _is_staff_msg(m):
        await _got(m, state, "targets", 1, 10000, "Targets limit", " targets")


@router.message(UC.interval, F.text)
async def got_interval(m: Message, state: FSMContext):
    if await _is_staff_msg(m):
        await _got(m, state, "interval", 1, 1440, "Check interval", " min")
