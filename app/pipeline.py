"""Check Pipeline (owner) + proxy switches.

Instagram account check, in this order, stopping at the first step that sees the profile:
  1 Proxies  ->  2 Profile bot (Telegram UB)  ->  3 your private APIs
Unban  = any step sees the profile again (the limited APIs are NOT used).
Ban    = every step fails, twice in a row, then the limited APIs (SocialCrawl / HasData / Apify) make the final call.
"""
from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from . import keyboards as K
from .bot import Access, ctx, safe_edit
from .config import cfg
from .engine import MAIN_APIS
from .util import esc

log = logging.getLogger(__name__)
router = Router()
router.message.middleware(Access())
router.callback_query.middleware(Access())

LABEL = {"socialcrawl": "SocialCrawl", "hasdata": "HasData", "apify": "Apify"}
NUM = {  # key: (label, lo, hi, default)
    "confirm_daily_cap": ("Limited-API calls per day (0 = no limit)", 0, 100000, 300),
    "confirm_cooldown_min": ("Wait after a 'still alive' answer (min)", 1, 1440, 15),
    "checks_per_min": ("Checks started per minute (0 = no limit)", 0, 600, 60),
}
NUM_KEYS = list(NUM)
PERMS_ORDER = [list(MAIN_APIS[i:] + MAIN_APIS[:i]) for i in range(3)] + [list(reversed(MAIN_APIS[i:] + MAIN_APIS[:i])) for i in range(3)]


class PP(StatesGroup):
    num = State()
    test = State()


def _owner(uid) -> bool:
    return uid in cfg.ADMIN_IDS


def _staff(c, user) -> bool:
    return bool(user and user.get("is_admin")) or c.from_user.id in cfg.ADMIN_IDS


def _back(to="ad:pp"):
    return K.kb([K.B("« Back", to)])


def _onoff(on: bool) -> str:
    return "🟢 ON" if on else "🔴 OFF"


async def view():
    db, eng = ctx.db, ctx.engine
    px = await eng.proxies.stats()
    p_on, b_on, c_on = await eng._flag("pipe_proxy"), await eng._flag("pipe_pbot", "0"), await eng._flag("pipe_confirm")
    ub = await eng.userbot.status()
    order = await eng._main_order()
    keys = {n: bool(await db.sget(f"key_{n}")) for n in MAIN_APIS}
    used, cap = await eng.main_used_today(), await db.sget_int("confirm_daily_cap", 300)
    api1, api2 = await eng._private_urls("instagram"), None
    chain = " → ".join(f"{LABEL[n]} {'✅' if keys[n] else '❌'}" for n in order)
    text = ("🧭 <b>Check Pipeline</b> · Instagram accounts\n\n"
            "<blockquote>Every check runs the steps below in order and stops at the first one that sees the profile.\n"
            "<b>Unban</b>: any step sees it again → alert at once, the limited APIs are not used.\n"
            "<b>Ban</b>: all steps fail twice in a row → the limited APIs make the final call.</blockquote>\n"
            f"1️⃣ 🌐 Proxies: {_onoff(p_on)} <i>({px['alive']} alive)</i>\n"
            f"2️⃣ 🤖 Profile bot: {_onoff(b_on)} <i>({'Telegram UB ready' if ub.get('logged_in') else 'Telegram UB not logged in'})</i>\n"
            f"3️⃣ 🔌 Private APIs: <b>always</b> <i>({len(api1)} set)</i>\n"
            f"4️⃣ 🔒 Ban confirmation: {_onoff(c_on)}\n   {chain}\n\n"
            f"📊 Limited-API calls today: <b>{used}</b>{' / ' + str(cap) if cap else ''}\n"
            f"⏳ Wait after a false alarm: <b>{await db.sget_int('confirm_cooldown_min', 15)} min</b>\n"
            f"⚡ Checks started per minute: <b>{await db.sget_int('checks_per_min', 60) or 'no limit'}</b>")
    rows = [[K.B(f"🌐 Proxies: {'ON' if p_on else 'OFF'}", "ad:pp:t:pipe_proxy", "success" if p_on else "danger"),
             K.B(f"🤖 Profile bot: {'ON' if b_on else 'OFF'}", "ad:pp:t:pipe_pbot", "success" if b_on else "danger")],
            [K.B(f"🔒 Ban confirmation: {'ON' if c_on else 'OFF'}", "ad:pp:t:pipe_confirm", "success" if c_on else "danger"),
             K.B("🔀 Change order", "ad:pp:ord", "primary")]]
    nums = [K.B(f"{n.split()[0] if False else ''}{lab.split(' (')[0][:28]}: {await db.sget_int(k, d)}", f"ad:pp:n:{i}") for i, (k, (lab, lo, hi, d)) in enumerate(NUM.items())]
    rows += [[b] for b in nums]
    rows += [[K.B("🧪 Test a username", "ad:pp:test", "primary"), K.B("🔑 API Keys", "ad:keys", "success")], [K.B("« Admin Panel", "ad:home")]]
    return text, K.kb(*rows)


@router.callback_query(F.data == "ad:pp")
async def cb_pp(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.clear()
    text, kb = await view()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data.startswith("ad:pp:t:"))
async def cb_toggle(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    key = c.data.split(":")[3]
    if key not in ("pipe_proxy", "pipe_pbot", "pipe_confirm"):
        return await c.answer()
    cur = await ctx.engine._flag(key, "0" if key == "pipe_pbot" else "1")
    await ctx.db.sset(key, "0" if cur else "1")
    text, kb = await view()
    await safe_edit(c.message, text, kb)
    await c.answer("OFF" if cur else "ON")


@router.callback_query(F.data == "ad:pp:ord")
async def cb_order(c: CallbackQuery):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    cur = await ctx.engine._main_order()
    i = next((k for k, o in enumerate(PERMS_ORDER) if o == cur), -1)
    await ctx.db.sset("confirm_order", ",".join(PERMS_ORDER[(i + 1) % len(PERMS_ORDER)]))
    text, kb = await view()
    await safe_edit(c.message, text, kb)
    await c.answer("Order changed")


@router.callback_query(F.data.startswith("ad:pp:n:"))
async def cb_num(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    i = int(c.data.split(":")[3])
    lab, lo, hi, d = NUM[NUM_KEYS[i]]
    await state.set_state(PP.num)
    await state.update_data(idx=i)
    await safe_edit(c.message, f"⚙️ <b>{esc(lab)}</b>\n\nSend a number ({lo} to {hi}):", _back())
    await c.answer()


@router.message(PP.num, F.text)
async def got_num(m: Message, state: FSMContext):
    if not _owner(m.from_user.id):
        return
    key = NUM_KEYS[(await state.get_data())["idx"]]
    lab, lo, hi, d = NUM[key]
    if not m.text.strip().isdigit() or not lo <= int(m.text) <= hi:
        return await m.answer(f"❌ Enter a number between {lo} and {hi}.", reply_markup=_back())
    await ctx.db.sset(key, str(int(m.text)))
    await state.clear()
    text, kb = await view()
    await m.answer(f"✅ {esc(lab)} = <b>{int(m.text)}</b>\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "ad:pp:test")
async def cb_test(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.set_state(PP.test)
    await safe_edit(c.message, "🧪 Send an Instagram username to run through the free steps (proxies → profile bot → private APIs).\n"
                               "<i>The limited APIs are not used by this test.</i>", _back())
    await c.answer()


@router.message(PP.test, F.text)
async def got_test(m: Message, state: FSMContext):
    if not _owner(m.from_user.id):
        return
    u = m.text.strip().lstrip("@").split("?")[0].rstrip("/").split("/")[-1][:40]
    await state.clear()
    wait = await m.answer(f"⏳ Checking <b>@{esc(u)}</b> step by step…")
    steps = await ctx.engine.ig_pipeline_steps(u, stop_at_ok=False)
    icon = {"ok": "✅ sees the profile", "suspect": "❓ says: not found", "error": "⚠️ no answer", "gone": "❌ not found"}
    L = [f"🧪 <b>@{esc(u)}</b>", ""]
    for name, o in steps:
        extra = ""
        if o.kind == "ok" and o.data:
            extra = f" · {o.data.get('followers', '?')} followers"
        L.append(f"• <b>{esc(name)}</b>: {icon.get(o.kind, o.kind)}{extra}" + (f"\n   <i>{esc((o.detail or '')[:120])}</i>" if o.kind != "ok" else ""))
    if not steps:
        L.append("No step is active (all switched off or nothing configured).")
    seen = any(o.kind == "ok" for _, o in steps)
    L += ["", ("🟢 <b>Result: the profile exists</b> (an unban would be detected)" if seen else
               "🔴 <b>Result: not seen by any step</b> → counts as a failed check (a ban is only announced after the limited APIs confirm it)")]
    text, kb = await view()
    await safe_edit(wait, "\n".join(L) + "\n\n" + text, kb)


# ------------------------------------------------------------------ proxy switches (Proxies screen)
PX = {"ad:pxm": ("pipe_proxy", "Instagram checks through proxies"), "ad:pxa": ("px_autotest", "Auto-test of proxies"),
      "ad:pxf": ("px_profile", "Profile fetch through proxies")}


@router.callback_query(F.data.in_(set(PX)))
async def cb_px_switch(c: CallbackQuery, user: dict):
    if not _staff(c, user):
        return await c.answer()
    key, label = PX[c.data]
    cur = await ctx.engine._flag(key)
    await ctx.db.sset(key, "0" if cur else "1")
    from .bot_admin import view_proxies
    text, kb = await view_proxies()
    await safe_edit(c.message, text, kb)
    await c.answer(f"{label}: {'OFF' if cur else 'ON'}")
