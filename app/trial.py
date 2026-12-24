"""Free trial + paywall.

Paywall OFF (default): nothing changes for anybody.
Paywall ON: a user can add targets only with an active plan, an active free trial, or as owner / admin.
  - new user      -> "Claim Free Trial" (once per user, default 12 hours)
  - 1 hour before the trial ends -> one alert. After it ends nothing is sent: the menu stays exactly the same and
    pressing Add Target tells the user to buy a plan (Plans section).
  - optional: monitoring of users without access is paused (nothing is deleted).
"""
from __future__ import annotations

import asyncio
import logging
import time

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.filters import Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from . import cards
from . import keyboards as K
from .bot import Access, ctx, safe_edit, send
from .config import cfg
from .util import esc, fmt_dt

log = logging.getLogger(__name__)
router = Router()
router.message.middleware(Access())
router.callback_query.middleware(Access())

OPEN = ("staff", "plan", "trial", "open")          # states that may add targets


class TR(StatesGroup):
    hours = State()
    warn = State()


async def setup(db) -> None:
    await db.x("CREATE TABLE IF NOT EXISTS trials(tg_id INTEGER PRIMARY KEY, started_at INTEGER, ends_at INTEGER, warned INTEGER DEFAULT 0, ended INTEGER DEFAULT 0)")
    await db.x("CREATE TABLE IF NOT EXISTS user_plans(tg_id INTEGER PRIMARY KEY, plan TEXT, until INTEGER)")


async def _hours(db) -> int:
    return await db.sget_int("trial_hours", 12)


async def paywall_on(db) -> bool:
    return (await db.sget("paywall_on")) == "1"


def left_text(sec: float) -> str:
    sec = max(0, int(sec))
    d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m:02d}m"
    return f"{max(1, m)}m" if sec else "0m"


async def access_state(db, user: dict) -> dict:
    uid, now = user["tg_id"], time.time()
    if user["is_admin"] or uid in cfg.ADMIN_IDS:
        return {"kind": "staff"}
    from . import plans as pl
    key, until = await pl.user_plan(db, uid)
    if key != "free" and until:
        return {"kind": "plan", "key": key, "left": until - now, "until": until}
    tr = await db.one("SELECT * FROM trials WHERE tg_id=?", (uid,))
    if tr and tr["ends_at"] > now:
        return {"kind": "trial", "left": tr["ends_at"] - now, "total": max(1, tr["ends_at"] - tr["started_at"])}
    if not await paywall_on(db):
        return {"kind": "open"}
    return {"kind": "expired"} if tr else {"kind": "new"}


state = access_state          # kept for the rest of the bot (bot.py calls _tr.state)


async def can_add(db, user: dict) -> bool:
    return (await access_state(db, user))["kind"] in OPEN


async def banner(db, st: dict):
    """(headline, sub line, progress 0..1 or None, colour) for the welcome card."""
    k = st["kind"]
    if k == "staff":
        return ("FULL ACCESS", "Owner / admin tools and every feature are unlocked", None, "green", "STAFF")
    if k == "plan":
        from . import plans as pl
        name = cards.clean(pl._pname(await pl.load_plans(db), st["key"])) or "PLAN"
        return (f"{name.upper()} ACTIVE", f"{left_text(st['left'])} left  ·  valid until {fmt_dt(st['until'])}", None, "purple", name.upper()[:12])
    if k == "trial":
        frac = st["left"] / st["total"]
        return ("FREE TRIAL ACTIVE", f"{left_text(st['left'])} left of {left_text(st['total'])}  ·  full access", frac, "amber" if st["left"] < 3600 else "blue", "TRIAL")
    if k == "expired":
        return ("TRIAL ENDED", "Add Target is locked. Buy a plan or ask the admin for access.", 0.0, "red", "EXPIRED")
    if k == "new":
        return ("FREE TRIAL AVAILABLE", f"{await _hours(db)} hours of full access  ·  tap Claim Free Trial", None, "amber", "NEW")
    return ("FREE ACCESS", "All features are open right now", None, "blue", "USER")


async def contact_url(db) -> str:
    return "https://t.me/" + ((await db.sget("contact_username")) or "revulet").lstrip("@")


async def welcome_kb(db, user: dict):
    """Everybody keeps the normal menu. Only a user who has not claimed a trial yet sees the trial welcome."""
    k = (await access_state(db, user))["kind"]
    if k == "new":
        return K.kb([K.B("🎁 Claim Free Trial", "tr:claim", "success")],
                    [K.B("💎 Buy Access", "pl:plans", "success")],
                    [K.B("❓ How the bot works", "help", "primary"), K.B("💬 Contact Admin", url=await contact_url(db), style="success")])
    return K.main_menu(bool(user["is_admin"]))


async def locked_screen(db, st: dict):
    url = await contact_url(db)
    if st["kind"] == "new":
        return ("🔒 <b>Add Target is locked</b>\n<blockquote>Start your free trial to add targets, or buy a plan.</blockquote>",
                K.kb([K.B("🎁 Claim Free Trial", "tr:claim", "success")], [K.B("💎 Buy Access", "pl:plans", "success")], [K.BACK()]))
    return ("🔒 <b>Your free trial has ended</b>\n<blockquote>To add new targets, buy a plan. Open the <b>Plans</b> section to see what each plan gives, or ask the admin for access.</blockquote>",
            K.kb([K.B("💎 View Plans", "pl:plans", "success"), K.B("💬 Contact Admin", url=url, style="primary")], [K.BACK()]))


# ------------------------------------------------------------------ claim
@router.callback_query(F.data == "tr:claim")
async def cb_claim(c: CallbackQuery, state: FSMContext, user: dict):
    db = ctx.db
    st = await access_state(db, user)
    if st["kind"] in ("staff", "plan"):
        return await c.answer("You already have full access", show_alert=True)
    if await db.one("SELECT 1 FROM trials WHERE tg_id=?", (user["tg_id"],)):
        return await c.answer("Your free trial was already used", show_alert=True)
    now = int(time.time())
    hrs = await _hours(db)
    await db.x("INSERT INTO trials(tg_id,started_at,ends_at) VALUES(?,?,?)", (user["tg_id"], now, now + hrs * 3600))
    await c.answer(f"🎁 {hrs}-hour free trial started", show_alert=True)
    from . import bot as botmod
    await botmod.cb_main(c, state, user)


# ------------------------------------------------------------------ reminders
async def _notice(bot, uid: int, text: str, db) -> None:
    kb = K.kb([K.B("💎 Buy Access", "pl:plans", "success"), K.B("💬 Contact Admin", url=await contact_url(db), style="primary")])
    try:
        await bot.send_message(uid, text, reply_markup=kb)
    except Exception as e:
        log.info("trial notice to %s failed: %s", uid, e)


async def tick(bot, db) -> None:
    """One pass: warn ~1h before the end (once). Safe to call any time."""
    now = int(time.time())
    warn_min = await db.sget_int("trial_warn_min", 60)
    for r in await db.q("SELECT * FROM trials WHERE warned=0 AND ends_at>? AND ends_at-?<=?", (now, now, warn_min * 60)):
        await db.x("UPDATE trials SET warned=1 WHERE tg_id=?", (r["tg_id"],))
        await _notice(bot, r["tg_id"], f"<blockquote>⏰ <b>Your free trial ends in {left_text(r['ends_at'] - now)}</b>\n"
                                       "Buy a plan now to keep adding and watching targets without a break.</blockquote>", db)


async def run(bot, db) -> None:
    """Background loop (never ends, never raises)."""
    while True:
        try:
            await tick(bot, db)
        except Exception:
            log.exception("trial tick failed")
        await asyncio.sleep(60)


async def due_filter(db, now: int) -> tuple[str, tuple]:
    """Extra SQL for the scheduler: skip targets of users without access (only if paywall + pause are ON)."""
    if not await paywall_on(db) or (await db.sget("pause_expired", "1")) != "1":
        return "", ()
    return (" AND (owner_id IN (SELECT tg_id FROM users WHERE is_admin=1) OR owner_id IN (SELECT tg_id FROM user_plans WHERE until>?)"
            " OR owner_id IN (SELECT tg_id FROM trials WHERE ends_at>?))"), (now, now)


# ------------------------------------------------------------------ admin screen
def _owner(uid) -> bool:
    return uid in cfg.ADMIN_IDS


async def _view(db):
    on = await paywall_on(db)
    hrs, warn = await _hours(db), await db.sget_int("trial_warn_min", 60)
    pause = (await db.sget("pause_expired", "1")) == "1"
    now = int(time.time())
    active = await db.scalar("SELECT COUNT(*) FROM trials WHERE ends_at>?", (now,))
    ended = await db.scalar("SELECT COUNT(*) FROM trials WHERE ends_at<=?", (now,))
    text = ("🔒 <b>Paywall &amp; Free Trial</b>\n\n"
            f"Paywall: <b>{'ON' if on else 'OFF'}</b>\nFree trial: <b>{hrs} hours</b>, reminder <b>{warn} min</b> before the end\n"
            f"Pause monitoring when access ends: <b>{'yes' if pause else 'no'}</b>\n"
            f"Trials: <b>{active}</b> active · <b>{ended}</b> ended\n\n"
            "<blockquote>Paywall OFF: everything works as before, new users need your approval.\n"
            "Paywall ON: the approval system is paused, new users can start a free trial, and they need a plan or a trial to add targets. "
            "Turn it OFF and approval is back. When a trial ends there is no message: the user just gets the buy-a-plan screen when pressing Add Target.</blockquote>")
    kb = K.kb([K.B("🔴 Paywall: ON" if on else "🟢 Paywall: OFF", "ad:tw:on", "danger" if on else "success")],
              [K.B(f"⏱ Trial hours: {hrs}", "ad:tw:h", "primary"), K.B(f"⏰ Reminder: {warn} min", "ad:tw:w", "primary")],
              [K.B("⏸ Pause on expiry: YES" if pause else "▶️ Pause on expiry: NO", "ad:tw:p", "primary")], [K.B("« Admin Panel", "ad:home")])
    return text, kb


@router.callback_query(F.data == "ad:tw")
async def cb_tw(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.clear()
    text, kb = await _view(ctx.db)
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data.in_({"ad:tw:on", "ad:tw:p"}))
async def cb_tw_toggle(c: CallbackQuery):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    db = ctx.db
    if c.data == "ad:tw:on":
        on = not await paywall_on(db)
        await db.sset("paywall_on", "1" if on else "0")
    else:
        await db.sset("pause_expired", "0" if (await db.sget("pause_expired", "1")) == "1" else "1")
    text, kb = await _view(db)
    await safe_edit(c.message, text, kb)
    await c.answer("Saved")


@router.callback_query(F.data.in_({"ad:tw:h", "ad:tw:w"}))
async def cb_tw_num(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    hours = c.data == "ad:tw:h"
    await state.set_state(TR.hours if hours else TR.warn)
    await safe_edit(c.message, "⏱ <b>Free trial length</b>\n\nSend the number of hours (1 to 720)." if hours
                    else "⏰ <b>Reminder</b>\n\nSend how many minutes before the end to warn the user (5 to 1440).",
                    K.kb([K.B("« Back", "ad:tw")]))
    await c.answer()


async def _got_num(m: Message, state: FSMContext, key: str, lo: int, hi: int) -> None:
    if not _owner(m.from_user.id):
        return
    try:
        n = int(m.text.strip())
        assert lo <= n <= hi
    except Exception:
        return await m.answer(f"❌ Send a whole number from {lo} to {hi}.")
    await state.clear()
    await ctx.db.sset(key, str(n))
    text, kb = await _view(ctx.db)
    await m.answer("✅ Saved.\n\n" + text, reply_markup=kb)


@router.message(TR.hours, F.text)
async def got_hours(m: Message, state: FSMContext):
    await _got_num(m, state, "trial_hours", 1, 720)


@router.message(TR.warn, F.text)
async def got_warn(m: Message, state: FSMContext):
    await _got_num(m, state, "trial_warn_min", 5, 1440)


@router.message(Command("newuser"))
async def cmd_newuser(m: Message, state: FSMContext):
    """Owner: show exactly what a brand-new user sees after /start (welcome text, card and buttons)."""
    if not _owner(m.from_user.id):
        return
    await state.clear()
    from . import bot as botmod
    from . import plans as pl
    db = ctx.db
    fake = {"tg_id": m.from_user.id, "is_admin": 0, "max_targets": 50}
    kb = K.kb([K.B("🎁 Claim Free Trial", "tr:claim", "success")], [K.B("💎 Buy Access", "pl:plans", "success")],
              [K.B("❓ How the bot works", "help", "primary"), K.B("💬 Contact Admin", url=await contact_url(db), style="success")])
    try:
        from io import BytesIO
        tiles = [("Targets", "0/5"), ("Left", "5"), ("Watching", "0"), ("Plan", "Free")]
        png = await asyncio.to_thread(cards.profile_card, m.from_user.full_name, m.from_user.id, "USER", tiles, "ONLINE", None,
                                      username=m.from_user.username, banner=await banner(db, {"kind": "new"}))
        from aiogram.types import BufferedInputFile
        await m.answer_photo(BufferedInputFile(png, "card.png"), caption=await botmod.welcome_new(), reply_markup=kb)
    except Exception as e:
        log.warning("preview card failed (%s)", e)
        await m.answer(await botmod.welcome_new(), reply_markup=kb)
    await m.answer("👆 This is what a new user sees. (Preview only: nothing was claimed.)")
