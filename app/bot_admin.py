"""Admin panel INSIDE the Telegram bot (admin only).

Intervals • General settings • API keys (tested before saving) • Proxies (upload .txt) •
Userbot OTP login • Users/access • All targets • Dashboard
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

from aiogram import BaseMiddleware, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from . import keyboards as K
from . import perms
from . import notify as N
from . import providers
from .bot import Access, ctx, safe_edit
from .config import cfg
from .engine import DEFAULT_IV
from .notify import PLATFORM, TYPE_LABEL
from .util import esc, fmt_dt, is_internal_url, set_tz

log = logging.getLogger(__name__)
router = Router()


class AdminOnly(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("user")
        if not user or not user["is_admin"]:
            if isinstance(event, CallbackQuery):
                await event.answer("Admin only", show_alert=True)
            return
        return await handler(event, data)


for _obs in (router.message, router.callback_query):
    _obs.middleware(Access())
    _obs.middleware(AdminOnly())


class A(StatesGroup):
    interval = State()
    general = State()
    purl = State()
    tz = State()
    key = State()
    proxy = State()
    ub_id = State()
    ub_hash = State()
    ub_phone = State()
    ub_code = State()
    ub_pass = State()
    user_add = State()
    user_search = State()
    papi = State()
    sb_set = State()
    sb_test = State()


IV = list(DEFAULT_IV)                                   # [(platform, ttype), ...]
GEN = [  # key, label, lo, hi, default
    ("consecutive_fails", "Consecutive fails before alert", 1, 10, 2),
    ("fail_retry_seconds", "Re-check delay after a fail (seconds)", 10, 3600, 60),
    ("recovery_minutes", "Banned account re-check (min)", 1, 1440, 30),
    ("concurrency", "Parallel checks", 1, 30, 5),
    ("proxy_autotest_minutes", "Proxy auto-test (min, 0=off)", 0, 1440, 30),
]
KEYS = {"socialcrawl": "SocialCrawl", "hasdata": "HasData", "apify": "Apify"}


# ------------------------------------------------------------------ pure helpers (unit-tested)
def parse_interval(text: str) -> int | None:
    """'5' / '30m' / '2h' / '1.5 hours' -> minutes (1 .. 10080) or None"""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours)?\s*", (text or "").lower())
    if not m:
        return None
    mins = float(m.group(1)) * (60 if (m.group(2) or "m").startswith("h") else 1)
    mins = int(round(mins))
    return mins if 1 <= mins <= 7 * 24 * 60 else None


def fmt_min(m: int) -> str:
    return f"{m // 60}h" if m >= 60 and m % 60 == 0 else f"{m} min"


def parse_phone(text: str) -> str | None:
    d = re.sub(r"[\s\-()]", "", text or "")
    d = d if d.startswith("+") else "+" + d
    return d if re.fullmatch(r"\+\d{8,15}", d) else None


async def _del(m: Message) -> None:
    """Delete the user's message (keys / codes / passwords must not stay in chat)."""
    try:
        await m.delete()
    except Exception:
        pass


def _back(to: str = "ad:home") -> object:
    return K.kb([K.B("« Admin Panel", to)])


# ------------------------------------------------------------------ home / dashboard
def home_kb(maint: bool = False, owner: bool = False):
    extra = [[K.B("🧪 Test Alert", "ta:home", "primary")], [K.B("📣 Force Join", "ad:fj", "success")],
             [K.B("🔔 Admin Activity", "ad:au", "primary"), K.B("🧭 Check Pipeline", "ad:pp", "primary")],
             [K.B("🛡 Admin Permissions", "ad:ap", "primary")],
             [K.B("🛑 Emergency Stop", "ad:ks", "danger")]] if owner else []
    return K.kb([K.B("📊 Dashboard", "ad:dash", "primary"), K.B("📋 All Targets", "ad:wl:0", "primary")],
                [K.B("⏱ Intervals", "ad:iv"), K.B("⚙️ General", "ad:gen")],
                [K.B("🔌 Private APIs", "ad:papi", "success"), K.B("🔑 API Keys", "ad:keys", "success")],
                [K.B("🎞 Story Bot", "ad:sbot", "primary"), K.B("🌐 Proxies", "ad:px")],
                [K.B("👤 Profile Bot", "ad:pb", "primary")],
                [K.B("📱 Telegram UB", "ad:ub"), K.B("👥 Users", "ad:us")],
                [K.B("📡 Status Feed (channel / group)", "ad:fd", "primary")],
                [K.B("💎 Premium Emoji", "ad:pm", "primary")],
                [K.B("💎 Plans & Referral", "ad:pl", "success"), K.B("📦 Backup", "ad:bk", "primary")],
                [K.B("📢 Broadcast", "ad:bc", "danger"), K.B("🔒 Paywall & Trial", "ad:tw", "primary")],
                *extra,
                [K.B("🔴 Maintenance Mode: ON" if maint else "🟢 Maintenance Mode: OFF", "ad:mt", "danger" if maint else "success")],
                [K.BACK()])


@router.message(Command("admin"))
async def cmd_admin(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("🛠 <b>Admin Panel</b>", reply_markup=await perms.filtered(home_kb(await _maint(), m.from_user.id in cfg.ADMIN_IDS), m.from_user.id))


@router.callback_query(F.data == "ad:home")
async def cb_home(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(c.message, "🛠 <b>Admin Panel</b>\n\nWhat would you like to configure?", await perms.filtered(home_kb(await _maint(), c.from_user.id in cfg.ADMIN_IDS), c.from_user.id))
    await c.answer()


@router.callback_query(F.data == "ad:dash")
async def cb_dash(c: CallbackQuery):
    from . import dashboard
    text, kb = await dashboard.render(c.from_user.id in cfg.ADMIN_IDS, c.from_user.id)
    await safe_edit(c.message, text, kb)
    await c.answer()


async def _cb_dash_old(c: CallbackQuery):
    db = ctx.db
    by = await db.q("SELECT status, COUNT(*) n FROM targets GROUP BY status")
    px = await ctx.engine.proxies.stats()
    ub = await ctx.engine.userbot.status()
    err = await db.q("SELECT h.*, t.value FROM history h JOIN targets t ON t.id=h.target_id "
                     "WHERE h.kind='error' ORDER BY h.id DESC LIMIT 3")
    L = ["📊 <b>Dashboard</b>", "",
         f"🎯 Targets: <b>{await db.scalar('SELECT COUNT(*) FROM targets')}</b>   👥 Users: <b>{await db.scalar('SELECT COUNT(*) FROM users WHERE is_allowed=1')}</b>"]
    L += [f"{N.STATUS_EMOJI.get(r['status'], '•')} {r['status'].replace('_', ' ')}: {r['n']}" for r in by]
    L += ["", f"🌐 Proxies: {px['alive']} alive / {px['dead']} dead",
          f"🔑 SocialCrawl: {'✅' if await db.sget('key_socialcrawl') else '❌'}   HasData: {'✅' if await db.sget('key_hasdata') else '❌'}",
          f"🤖 Userbot: {'✅ ' + esc(ub.get('name', '')) if ub.get('logged_in') else '❌ not logged in'}"]
    if err:
        L += ["", "⚠️ <b>Recent errors</b>"] + [f"• {esc(e['value'][:24])}: {esc((e['detail'] or '')[:60])}" for e in err]
    await safe_edit(c.message, "\n".join(L), K.kb([K.B("🔄 Refresh", "ad:dash", "primary")], [K.B("« Admin Panel", "ad:home")]))
    await c.answer()


# ------------------------------------------------------------------ intervals
async def view_intervals():
    rows = []
    for i, (p, ty) in enumerate(IV):
        mins = await ctx.db.sget_int(f"iv.{p}.{ty}", DEFAULT_IV[(p, ty)])
        rows.append([K.B(f"{PLATFORM[p][0]} {PLATFORM[p][1]} {TYPE_LABEL[ty]}  →  {fmt_min(mins)}", f"ad:i:{i}")])
    rows.append([K.B("« Admin Panel", "ad:home")])
    text = ("⏱ <b>Check Intervals</b>\n\nTap an item to change its interval.\n"
            "<i>⚠️ Story check = 5 SocialCrawl credits per call.</i>")
    return text, K.kb(*rows)


@router.callback_query(F.data == "ad:iv")
async def cb_iv(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await view_intervals()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data.startswith("ad:i:"))
async def cb_iv_pick(c: CallbackQuery, state: FSMContext):
    i = int(c.data.split(":")[2])
    p, ty = IV[i]
    await state.set_state(A.interval)
    await state.update_data(idx=i)
    await safe_edit(c.message, f"⏱ <b>{PLATFORM[p][1]} {TYPE_LABEL[ty]}</b>\n\nSend the new interval:\n"
                    "<code>5</code> or <code>5m</code> = 5 minutes\n<code>2h</code> = 2 hours\n<code>1.5h</code> = 90 minutes\n\n<i>Minimum 1 minute.</i>",
                    _back("ad:iv"))
    await c.answer()


@router.message(A.interval, F.text)
async def got_interval(m: Message, state: FSMContext):
    mins = parse_interval(m.text)
    if mins is None:
        return await m.answer("❌ Invalid format. Example: <code>5</code>, <code>30m</code>, <code>2h</code>", reply_markup=_back("ad:iv"))
    p, ty = IV[(await state.get_data())["idx"]]
    await ctx.db.sset(f"iv.{p}.{ty}", str(mins))
    await ctx.db.x("UPDATE targets SET next_check_at=? WHERE platform=? AND ttype=? AND is_active=1", (int(time.time()), p, ty))
    await state.clear()
    text, kb = await view_intervals()
    await m.answer(f"✅ {PLATFORM[p][1]} {TYPE_LABEL[ty]} = <b>{fmt_min(mins)}</b>\n\n" + text, reply_markup=kb)


# ------------------------------------------------------------------ general settings
async def view_general():
    db = ctx.db
    rows, L = [], ["⚙️ <b>General Settings</b>", ""]
    for i, (key, label, lo, hi, d) in enumerate(GEN):
        v = await db.sget_int(key, d)
        L.append(f"• {label}: <b>{v}</b>")
        rows.append([K.B(f"{label}: {v}", f"ad:g:{i}")])
    url = await db.sget("private_api_url", cfg.PRIVATE_IG_API) or "(not set)"
    use_px = await db.sget("private_api_use_proxy", "0") == "1"
    tz = await db.sget("timezone", cfg.TIMEZONE)
    L += [f"• Private API: <code>{esc(url)}</code>", f"• Private API via proxy: <b>{'ON' if use_px else 'OFF'}</b>", f"• Timezone: <b>{esc(tz)}</b>"]
    rows += [[K.B("🔗 Private API URL", "ad:purl"), K.B("🧪 Test API", "ad:ptest", "primary")],
             [K.B(f"Private API proxy: {'ON ✅' if use_px else 'OFF'}", "ad:pprox", "success" if use_px else None)],
             [K.B(f"🕒 Timezone: {tz}", "ad:tz")], [K.B("« Admin Panel", "ad:home")]]
    return "\n".join(L), K.kb(*rows)


@router.callback_query(F.data == "ad:gen")
async def cb_gen(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await view_general()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data.startswith("ad:g:"))
async def cb_gen_pick(c: CallbackQuery, state: FSMContext):
    i = int(c.data.split(":")[2])
    key, label, lo, hi, d = GEN[i]
    await state.set_state(A.general)
    await state.update_data(idx=i)
    await safe_edit(c.message, f"⚙️ <b>{label}</b>\n\nSend a number ({lo} to {hi}):", _back("ad:gen"))
    await c.answer()


@router.message(A.general, F.text)
async def got_general(m: Message, state: FSMContext):
    key, label, lo, hi, d = GEN[(await state.get_data())["idx"]]
    if not m.text.strip().isdigit() or not lo <= int(m.text) <= hi:
        return await m.answer(f"❌ Enter a number between {lo} and {hi}.", reply_markup=_back("ad:gen"))
    await ctx.db.sset(key, str(int(m.text)))
    await state.clear()
    text, kb = await view_general()
    await m.answer(f"✅ {label} = <b>{int(m.text)}</b>\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "ad:pprox")
async def cb_pprox(c: CallbackQuery):
    cur = await ctx.db.sget("private_api_use_proxy", "0") == "1"
    await ctx.db.sset("private_api_use_proxy", "0" if cur else "1")
    text, kb = await view_general()
    await safe_edit(c.message, text, kb)
    await c.answer("OFF" if cur else "ON")


@router.callback_query(F.data == "ad:ptest")
async def cb_ptest(c: CallbackQuery):
    await c.answer("Testing...")
    url = await ctx.db.sget("private_api_url", cfg.PRIVATE_IG_API) or ""
    ok, msg = await providers.test_private_api(url)
    await safe_edit(c.message, f"🧪 <b>Private API test</b>\n\n{'✅' if ok else '❌'} {esc(msg)}", _back("ad:gen"))


@router.callback_query(F.data == "ad:purl")
async def cb_purl(c: CallbackQuery, state: FSMContext):
    await state.set_state(A.purl)
    await safe_edit(c.message, "🔗 Send the Private Instagram API URL (without <code>?username=</code>)\n"
                    "Example: <code>http://YOUR_SERVER_IP:5000/api/instagram</code>", _back("ad:gen"))
    await c.answer()


@router.message(A.purl, F.text)
async def got_purl(m: Message, state: FSMContext):
    url = m.text.strip().split("?")[0]
    if not url.startswith(("http://", "https://")):
        return await m.answer("❌ The URL must start with <code>http://</code> or <code>https://</code>.", reply_markup=_back("ad:gen"))
    if m.from_user.id not in cfg.ADMIN_IDS and await asyncio.to_thread(is_internal_url, url):
        return await m.answer("❌ Only the owner can use an address inside the server's own network.", reply_markup=_back("ad:gen"))
    await ctx.db.sset("private_api_url", url)
    await state.clear()
    ok, msg = await providers.test_private_api(url)
    text, kb = await view_general()
    await m.answer(f"✅ URL saved.\n🧪 Test: {'✅' if ok else '❌'} {esc(msg)}\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "ad:tz")
async def cb_tz(c: CallbackQuery, state: FSMContext):
    await state.set_state(A.tz)
    await safe_edit(c.message, "🕒 Send the timezone. Example: <code>Asia/Kolkata</code>", _back("ad:gen"))
    await c.answer()


@router.message(A.tz, F.text)
async def got_tz(m: Message, state: FSMContext):
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(m.text.strip())
    except Exception:
        return await m.answer("❌ Invalid timezone. Example: <code>Asia/Kolkata</code>", reply_markup=_back("ad:gen"))
    await ctx.db.sset("timezone", m.text.strip())
    set_tz(m.text.strip())
    await state.clear()
    text, kb = await view_general()
    await m.answer("✅ Timezone saved\n\n" + text, reply_markup=kb)


# ------------------------------------------------------------------ Private APIs (your own, always tried first)
PAPI = [("instagram", "📸 Instagram"), ("facebook", "📘 Facebook"), ("tiktok", "🎵 TikTok"),
        ("snapchat", "👻 Snapchat"), ("x", "🐦 X (Twitter)"), ("youtube", "📺 YouTube"),
        ("github", "🐙 GitHub"), ("pinterest", "📌 Pinterest")]
PAPI_SAMPLE = {p: p for p, _ in PAPI}
NEW_SVC = ("snapchat", "x", "youtube", "github", "pinterest")


def _pkey(p: str, n: int) -> str:
    if n == 2:
        return f"private_api2.{p}"
    return "private_api_url" if p == "instagram" else f"private_api.{p}"


async def _papi_url(p: str, n: int = 1) -> str:
    if n == 1:
        return await ctx.engine._private_url(p)
    return await ctx.db.sget(_pkey(p, 2)) or ""


def _shorturl(u: str) -> str:
    return u.replace("https://", "").replace("http://", "")[:52]


async def view_papi():
    L = ["🔌 <b>Private APIs</b>", "",
         "<b>Check order:</b> API 1 → API 2 → confirmation (<b>Instagram only</b>: HasData / SocialCrawl).",
         "Every service can have up to 2 APIs. Tap a service to add or change them.", ""]
    rows, btns = [], []
    for p, label in PAPI:
        u1, u2 = await _papi_url(p, 1), await _papi_url(p, 2)
        n = bool(u1) + bool(u2)
        tag = ""
        if p in NEW_SVC:
            tag = "  🟢 LIVE" if n else "  🔒 coming soon"
        L.append(f"<b>{label}</b>{tag}")
        L.append("   API 1: " + (f"✅ <code>{esc(_shorturl(u1))}</code>" if u1 else "— not set"))
        L.append("   API 2: " + (f"✅ <code>{esc(_shorturl(u2))}</code>" if u2 else "— not set"))
        if p == "instagram":
            hd = "✅" if await ctx.db.sget("key_hasdata") else "❌"
            sc = "✅" if await ctx.db.sget("key_socialcrawl") else "❌"
            L.append(f"   Confirmation: HasData {hd} · SocialCrawl {sc}")
        L.append("")
        btns.append(K.B(f"{label} · {n}/2", f"ad:ps:{p}", "success" if n else None))
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([K.B("« Admin Panel", "ad:home")])
    return "\n".join(L), K.kb(*rows)


async def view_psvc(p: str):
    label = dict(PAPI)[p]
    u1, u2 = await _papi_url(p, 1), await _papi_url(p, 2)
    L = [f"🔌 <b>{label} · APIs</b>", "",
         "API 1: " + (f"✅ <code>{esc(u1[:80])}</code>" if u1 else "— not set"),
         "API 2: " + (f"✅ <code>{esc(u2[:80])}</code>" if u2 else "— not set"), "",
         "Order: API 1 → API 2" + (" → confirmation (HasData / SocialCrawl)" if p == "instagram" else "") + "."]
    if p in NEW_SVC:
        L.append("🟢 Live: users can add this service." if (u1 or u2) else "🔒 Add an API to switch this service on for your users.")
    rows = []
    for n, u in ((1, u1), (2, u2)):
        rows.append([K.B(f"{'🔄 Change' if u else '➕ Add'} API {n}", f"ad:pa:{p}:{n}", "success"),
                     *([K.B("🧪 Test", f"ad:pt:{p}:{n}", "primary"), K.B("🗑", f"ad:pd:{p}:{n}", "danger")] if u else [])])
    rows.append([K.B("« Private APIs", "ad:papi")])
    return "\n".join(L), K.kb(*rows)


@router.callback_query(F.data == "ad:papi")
async def cb_papi(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await view_papi()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data.startswith("ad:ps:"))
async def cb_psvc(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await view_psvc(c.data.split(":")[2])
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data.startswith("ad:pa:"))
async def cb_papi_set(c: CallbackQuery, state: FSMContext):
    parts = c.data.split(":")
    p, n = parts[2], (int(parts[3]) if len(parts) > 3 else 1)
    await state.set_state(A.papi)
    await state.update_data(p=p, n=n)
    await safe_edit(c.message, f"🔌 <b>{dict(PAPI)[p]} · API {n}</b>\nSend the API URL.\n\n"
                    "Without <code>?username=</code>, e.g. <code>http://YOUR_SERVER_IP:5000/api/instagram</code>\n"
                    "or a template with the handle in it: <code>https://host/api/{username}</code>", _back(f"ad:ps:{p}"))
    await c.answer()


@router.message(A.papi, F.text)
async def got_papi(m: Message, state: FSMContext):
    d = await state.get_data()
    p, n = d["p"], d.get("n", 1)
    url = m.text.strip()
    if not url.startswith(("http://", "https://")):
        return await m.answer("❌ The URL must start with <code>http://</code> or <code>https://</code>.", reply_markup=_back(f"ad:ps:{p}"))
    if m.from_user.id not in cfg.ADMIN_IDS and await asyncio.to_thread(is_internal_url, url):
        return await m.answer("❌ Only the owner can use an address inside the server's own network.", reply_markup=_back(f"ad:ps:{p}"))
    if "{username}" not in url:
        url = url.split("?")[0]
    await ctx.db.sset(_pkey(p, n), url)
    await state.clear()
    ok, msg = await providers.test_private_api(url, PAPI_SAMPLE[p])
    text, kb = await view_psvc(p)
    await m.answer(f"✅ API {n} saved.\n🧪 Test: {'✅' if ok else '❌'} {esc(msg)}\n\n" + text, reply_markup=kb)


@router.callback_query(F.data.startswith("ad:pt:"))
async def cb_papi_test(c: CallbackQuery):
    parts = c.data.split(":")
    p, n = parts[2], (int(parts[3]) if len(parts) > 3 else 1)
    await c.answer("Testing...")
    ok, msg = await providers.test_private_api(await _papi_url(p, n), PAPI_SAMPLE[p])
    await safe_edit(c.message, f"🧪 <b>{dict(PAPI)[p]} · API {n} test</b>\n\n{'✅' if ok else '❌'} {esc(msg)}", _back(f"ad:ps:{p}"))


@router.callback_query(F.data.startswith("ad:pd:"))
async def cb_papi_del(c: CallbackQuery):
    parts = c.data.split(":")
    p, n = parts[2], (int(parts[3]) if len(parts) > 3 else 1)
    if n == 1 and await _papi_url(p, 2):                   # API 2 moves up to become API 1
        await ctx.db.sset(_pkey(p, 1), await _papi_url(p, 2))
        await ctx.db.sset(_pkey(p, 2), None)
    else:
        await ctx.db.sset(_pkey(p, n), None)
    text, kb = await view_psvc(p)
    await safe_edit(c.message, text, kb)
    await c.answer("Removed")


# ------------------------------------------------------------------ Story bot (userbot -> downloader bot)
DEFAULT_STORY_BOT = "instagram_load_bot"


async def view_sbot():
    cur = await ctx.db.sget("story_bot") or DEFAULT_STORY_BOT
    ub = await ctx.engine.userbot.status()
    text = ("🎞 <b>Story Bot</b>\n"
            "Instagram stories and reels are checked by your Telegram UB, which sends each link to this downloader bot.\n"
            "Reel details (owner, caption) come from SocialCrawl once, when the reel is added.\n\n"
            f"🤖 Bot: <b>@{esc(cur)}</b>\n"
            f"📱 Telegram UB: {'✅ ' + esc(ub.get('name', '')) if ub.get('logged_in') else '❌ not logged in (Admin → Telegram UB)'}\n\n"
            "Video / photo received = it is live.\n“Media not found or unavailable” = re-checked after 1 min, then alerted.")
    return text, K.kb([K.B("✏️ Change bot", "ad:sb:set", "success"), K.B("🧪 Test a link", "ad:sb:test", "primary")],
                      [K.B("« Admin Panel", "ad:home")])


@router.callback_query(F.data == "ad:sbot")
async def cb_sbot(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await view_sbot()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data == "ad:sb:set")
async def cb_sb_set(c: CallbackQuery, state: FSMContext):
    await state.set_state(A.sb_set)
    await safe_edit(c.message, "🎞 Send the downloader bot username.\nExample: <code>@instagram_load_bot</code>", _back("ad:sbot"))
    await c.answer()


@router.message(A.sb_set, F.text)
async def got_sb_set(m: Message, state: FSMContext):
    name = m.text.strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", name):
        return await m.answer("❌ Invalid bot username. Example: <code>@instagram_load_bot</code>", reply_markup=_back("ad:sbot"))
    await ctx.db.sset("story_bot", name)
    await ctx.db.sset("story_bot_started", None)
    await state.clear()
    text, kb = await view_sbot()
    await m.answer("✅ Story bot saved.\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "ad:sb:test")
async def cb_sb_test(c: CallbackQuery, state: FSMContext):
    await state.set_state(A.sb_test)
    await safe_edit(c.message, "🧪 Send a story link to test.\nExample: <code>https://www.instagram.com/stories/username/1234567890123456789/</code>", _back("ad:sbot"))
    await c.answer()


@router.message(A.sb_test, F.text)
async def got_sb_test(m: Message, state: FSMContext):
    link = m.text.strip()
    await state.clear()
    cur = await ctx.db.sget("story_bot") or DEFAULT_STORY_BOT
    wait = await m.answer("⏳ Sending the link to the bot (up to 90s)...")
    o = await ctx.engine.userbot.probe_story_via_bot(cur, link)
    icon = {"ok": "✅ Story is live (media received)", "gone": "❌ Not found / unavailable",
            "error": "⚠️ The check could not be completed"}.get(o.kind, o.kind)
    text, kb = await view_sbot()
    await safe_edit(wait, f"{icon}\n<i>{esc(o.detail or '')}</i>\n\n" + text, kb)


# ------------------------------------------------------------------ API keys (test first, save only if OK)
async def view_keys():
    rows, L = [], ["🔑 <b>API Keys</b>", "", "Keys are <b>tested</b> first and saved only if the test passes.",
                   "<i>SocialCrawl test = 1 credit • HasData test ≈ 10 credits • Apify test = 1 small run</i>",
                   "<i>These limited APIs only confirm a BAN, last of all. Order and daily limit: Admin → Check Pipeline.</i>", ""]
    for name, label in KEYS.items():
        on = bool(await ctx.db.sget(f"key_{name}"))
        L.append(f"{'✅' if on else '❌'} {label}")
        rows.append([K.B(f"{'🔄 Replace' if on else '➕ Add'} {label} key", f"ad:k:{name}", "success"),
                     *([K.B("🗑", f"ad:kd:{name}", "danger")] if on else [])])
    rows.append([K.B("« Admin Panel", "ad:home")])
    return "\n".join(L), K.kb(*rows)


@router.callback_query(F.data == "ad:keys")
async def cb_keys(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await view_keys()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data.startswith("ad:k:"))
async def cb_key_pick(c: CallbackQuery, state: FSMContext):
    name = c.data.split(":")[2]
    await state.set_state(A.key)
    await state.update_data(name=name)
    await safe_edit(c.message, f"🔑 <b>{KEYS[name]}</b> Send the API key.\n<i>Your message will be deleted from the chat after the test.</i>", _back("ad:keys"))
    await c.answer()


@router.message(A.key, F.text)
async def got_key(m: Message, state: FSMContext):
    name = (await state.get_data())["name"]
    key = m.text.strip()
    await _del(m)
    wait = await m.answer(f"🧪 {KEYS[name]} key is being tested...")
    ok, msg = await providers.test_key(name, key)
    await state.clear()
    if ok:
        await ctx.db.sset(f"key_{name}", key)
    text, kb = await view_keys()
    await safe_edit(wait, (f"✅ {esc(msg)}\nKey saved.\n\n" if ok else f"❌ {esc(msg)}\n<b>Key was NOT saved.</b>\n\n") + text, kb)


@router.callback_query(F.data.startswith("ad:kd:"))
async def cb_key_del(c: CallbackQuery):
    await ctx.db.sset(f"key_{c.data.split(':')[2]}", None)
    text, kb = await view_keys()
    await safe_edit(c.message, text, kb)
    await c.answer("Removed")


# ------------------------------------------------------------------ proxies
async def view_proxies():
    st = await ctx.engine.proxies.stats()
    await_flags = {k: await ctx.db.sget(k, "1") for k in ("pipe_proxy", "px_autotest", "px_profile")}
    rows = await ctx.db.q("SELECT url, alive, latency FROM proxies ORDER BY alive DESC, latency LIMIT 8")
    from .proxies import mask
    L = ["🌐 <b>Proxies</b>", "", f"✅ Alive: <b>{st['alive']}</b>   ❌ Dead: <b>{st['dead']}</b>   Total: {st['total']}", ""]
    L += [f"{'🟢' if r['alive'] else '🔴'} <code>{esc(mask(r['url']))}</code> {int(r['latency'])}ms" if r["latency"] else
          f"{'🟢' if r['alive'] else '🔴'} <code>{esc(mask(r['url']))}</code>" for r in rows]
    if st["total"] > 8:
        L.append(f"<i>... and {st['total'] - 8} more</i>")
    on = lambda k: "🟢 ON" if (await_flags[k] == "1") else "🔴 OFF"           # noqa: E731
    L += ["", f"🧭 Instagram checks via proxies: <b>{on('pipe_proxy')}</b>", f"🧪 Auto-test: <b>{on('px_autotest')}</b>",
          f"🔎 Profile fetch via proxies: <b>{on('px_profile')}</b>"]
    kb = K.kb([K.B("📤 Upload proxy.txt", "ad:pxu", "success")],
              [K.B(f"Monitoring via proxies: {'ON' if await_flags['pipe_proxy'] == '1' else 'OFF'}", "ad:pxm", "success" if await_flags["pipe_proxy"] == "1" else "danger")],
              [K.B(f"Auto-test: {'ON' if await_flags['px_autotest'] == '1' else 'OFF'}", "ad:pxa", "success" if await_flags["px_autotest"] == "1" else "danger"),
               K.B(f"Profile fetch: {'ON' if await_flags['px_profile'] == '1' else 'OFF'}", "ad:pxf", "success" if await_flags["px_profile"] == "1" else "danger")],
              [K.B("🧪 Test all", "ad:pxt", "primary"), K.B("🗑 Delete dead", "ad:pxd", "danger")],
              [K.B("« Admin Panel", "ad:home")])
    return "\n".join(L), kb


@router.callback_query(F.data == "ad:px")
async def cb_px(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await view_proxies()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data == "ad:pxu")
async def cb_pxu(c: CallbackQuery, state: FSMContext):
    await state.set_state(A.proxy)
    await safe_edit(c.message, "📤 Send a <b>proxy.txt</b> file (or paste proxies, one per line)\n\n"
                    "<code>ip:port\nuser:pass@ip:port\nip:port:user:pass\nsocks5://user:pass@ip:port</code>", _back("ad:px"))
    await c.answer()


@router.message(A.proxy)
async def got_proxies(m: Message, state: FSMContext):
    text = m.text or ""
    if m.document:
        if (m.document.file_size or 0) > 2_000_000:
            return await m.answer("❌ File exceeds 2 MB.", reply_markup=_back("ad:px"))
        f = await ctx.bot.get_file(m.document.file_id)
        buf = await ctx.bot.download_file(f.file_path)
        text = buf.read().decode("utf-8", errors="ignore")
    if not text.strip():
        return await m.answer("❌ The file/text is empty.", reply_markup=_back("ad:px"))
    await state.clear()
    res = await ctx.engine.proxies.add_many(text)
    await ctx.db.note("Proxies uploaded", f"{res['added']} added • {res['duplicates']} duplicate • {res['invalid']} invalid")
    wait = await m.answer(f"➕ Added {res['added']} • duplicate {res['duplicates']} • invalid {res['invalid']}\n🧪 Testing...")
    t = await ctx.engine.proxies.test_all() if res["added"] else None
    view, kb = await view_proxies()
    await safe_edit(wait, (f"✅ Added {res['added']} • duplicate {res['duplicates']} • invalid {res['invalid']}\n"
                           + (f"🧪 Tested: {t['alive']} alive / {t['dead']} dead\n\n" if t else "\n")) + view, kb)


@router.callback_query(F.data == "ad:pxt")
async def cb_pxt(c: CallbackQuery):
    await c.answer("Testing...")
    await safe_edit(c.message, "🧪 Testing all proxies...")
    t = await ctx.engine.proxies.test_all()
    text, kb = await view_proxies()
    await safe_edit(c.message, f"🧪 Tested {t['tested']}: {t['alive']} alive / {t['dead']} dead\n\n" + text, kb)


@router.callback_query(F.data == "ad:pxd")
async def cb_pxd(c: CallbackQuery):
    n = await ctx.engine.proxies.purge_dead()
    text, kb = await view_proxies()
    await safe_edit(c.message, f"🗑 {n} dead proxies deleted\n\n" + text, kb)
    await c.answer()


# ------------------------------------------------------------------ userbot login (OTP)
async def view_userbot():
    st = await ctx.engine.userbot.status()
    if st.get("logged_in"):
        text = (f"📱 <b>Telegram UB</b>\n\n✅ Logged in: <b>{esc(st.get('name'))}</b>\n"
                f"📱 {esc(st.get('phone'))}" + (f"  @{esc(st['username'])}" if st.get("username") else ""))
        kb = K.kb([K.B("🚪 Logout", "ad:ubo", "danger")], [K.B("« Admin Panel", "ad:home")])
    else:
        text = "📱 <b>Telegram UB</b>\n\n❌ Not logged in. Login is required for Telegram channel monitoring."
        kb = K.kb([K.B("🔐 Login (OTP)", "ad:ubl", "success")], [K.B("« Admin Panel", "ad:home")])
    return text, kb


@router.callback_query(F.data == "ad:ub")
async def cb_ub(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await view_userbot()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data == "ad:ubo")
async def cb_ub_out(c: CallbackQuery):
    await ctx.engine.userbot.logout()
    text, kb = await view_userbot()
    await safe_edit(c.message, "🚪 Logged out.\n\n" + text, kb)
    await c.answer()


@router.callback_query(F.data == "ad:ubl")
async def cb_ub_login(c: CallbackQuery, state: FSMContext):
    api_id, api_hash = await ctx.db.sget("tg_api_id"), await ctx.db.sget("tg_api_hash")
    if api_id and api_hash:
        await state.set_state(A.ub_phone)
        await state.update_data(api_id=api_id, api_hash=api_hash)
        await safe_edit(c.message, "📱 Send the phone number (with country code)\nExample: <code>+919876543210</code>", _back("ad:ub"))
    else:
        await state.set_state(A.ub_id)
        await safe_edit(c.message, "🔐 <b>Telegram UB login</b>\n\nFirst, get your <b>api_id</b> from <a href=\"https://my.telegram.org\">my.telegram.org</a> → "
                        "API development tools.\n\nSend the <b>api_id</b> (numbers only):", _back("ad:ub"))
    await c.answer()


@router.message(A.ub_id, F.text)
async def got_ub_id(m: Message, state: FSMContext):
    if not m.text.strip().isdigit():
        return await m.answer("❌ The api_id must be numeric.", reply_markup=_back("ad:ub"))
    await state.update_data(api_id=m.text.strip())
    await state.set_state(A.ub_hash)
    await m.answer("Now send the <b>api_hash</b> (long string):", reply_markup=_back("ad:ub"))


@router.message(A.ub_hash, F.text)
async def got_ub_hash(m: Message, state: FSMContext):
    h = m.text.strip()
    await _del(m)
    if not re.fullmatch(r"[0-9a-fA-F]{32}", h):
        return await m.answer("❌ The api_hash must be 32 characters (0-9, a-f). Please send it again.", reply_markup=_back("ad:ub"))
    await state.update_data(api_hash=h)
    await state.set_state(A.ub_phone)
    await m.answer("📱 Send the phone number (with country code)\nExample: <code>+919876543210</code>", reply_markup=_back("ad:ub"))


@router.message(A.ub_phone, F.text)
async def got_ub_phone(m: Message, state: FSMContext):
    phone = parse_phone(m.text)
    if not phone:
        return await m.answer("❌ Invalid number. Example: <code>+919876543210</code>", reply_markup=_back("ad:ub"))
    d = await state.get_data()
    wait = await m.answer("📨 Sending code...")
    try:
        await ctx.engine.userbot.send_code(d["api_id"], d["api_hash"], phone)
    except Exception as e:
        await state.clear()
        return await safe_edit(wait, f"❌ Could not send the code: <code>{esc(type(e).__name__)}: {esc(str(e)[:150])}</code>\n"
                               "Check the api_id, api_hash and phone number.", _back("ad:ub"))
    await state.set_state(A.ub_code)
    await safe_edit(wait, "✅ A <b>login code</b> was sent to your Telegram app.\n\n"
                    "⚠️ Send the code <b>with '-' between the digits</b>, otherwise Telegram will block it:\n"
                    "<code>1-2-3-4-5</code>", _back("ad:ub"))


@router.message(A.ub_code, F.text)
async def got_ub_code(m: Message, state: FSMContext):
    code = re.sub(r"\D", "", m.text)
    await _del(m)
    if not code:
        return await m.answer("❌ Send the digits. Example: <code>1-2-3-4-5</code>", reply_markup=_back("ad:ub"))
    try:
        res = await ctx.engine.userbot.verify(code=code)
    except Exception as e:
        msg = str(e)
        if "expire" in msg.lower() or "code first" in msg.lower():
            await state.clear()
            msg += "\n\nPlease start again with Login."
        return await m.answer(f"❌ {esc(msg)}", reply_markup=_back("ad:ub"))
    if res == "need_password":
        await state.set_state(A.ub_pass)
        return await m.answer("🔒 Send your 2-step verification password (your message will be deleted):", reply_markup=_back("ad:ub"))
    await state.clear()
    text, kb = await view_userbot()
    await m.answer("✅ <b>Telegram UB logged in!</b>\n\n" + text, reply_markup=kb)


@router.message(A.ub_pass, F.text)
async def got_ub_pass(m: Message, state: FSMContext):
    pw = m.text
    await _del(m)
    try:
        await ctx.engine.userbot.verify(password=pw)
    except Exception as e:
        return await m.answer(f"❌ {esc(str(e))}", reply_markup=_back("ad:ub"))
    await state.clear()
    text, kb = await view_userbot()
    await m.answer("✅ <b>Telegram UB logged in!</b>\n\n" + text, reply_markup=kb)


# ------------------------------------------------------------------ users / access
USER_Q: dict = {}          # admin id -> current search text
PER_PAGE = 8


async def view_users(page: int = 0, q: str = "", viewer_id: int | None = None):
    q = (q or "").strip().lstrip("@")
    see = viewer_id is None or await perms.sees_all(ctx.db, viewer_id)
    cnt = (lambda n: f" • {n} targets") if see else (lambda n: "")
    where, args = "", ()
    if q:
        like = "%" + q + "%"
        where = " WHERE (IFNULL(u.full_name,'') LIKE ? OR IFNULL(u.username,'') LIKE ? OR CAST(u.tg_id AS TEXT) LIKE ?)"
        args = (like, like, like)
    total = await ctx.db.scalar("SELECT COUNT(*) FROM users u" + where, args)
    pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    page = min(max(page, 0), pages - 1)
    rows = await ctx.db.q("SELECT u.*, (SELECT COUNT(*) FROM targets t WHERE t.owner_id=u.tg_id) n FROM users u" + where
                          + " ORDER BY is_admin DESC, created_at DESC LIMIT ? OFFSET ?", args + (PER_PAGE, page * PER_PAGE))
    kbrows = []
    for u in rows:
        name = (u["full_name"] or u["username"] or str(u["tg_id"]))[:18]
        if u["tg_id"] in cfg.ADMIN_IDS:
            kbrows.append([K.B(f"👑 {name} • Owner", f"ad:uv:{u['tg_id']}")])
        elif u["is_admin"]:
            kbrows.append([K.B(f"🛡 {name} • Admin{cnt(u['n'])}", f"ad:uv:{u['tg_id']}", "primary")])
        else:
            kbrows.append([K.B(f"{'✅' if u['is_allowed'] else '⛔'} {name}{cnt(u['n'])}", f"ad:uv:{u['tg_id']}",
                               "success" if u["is_allowed"] else "danger")])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(K.B("◀ Prev", f"ad:us:{page - 1}"))
        nav.append(K.B(f"{page + 1}/{pages}", f"ad:us:{page}"))
        if page < pages - 1:
            nav.append(K.B("Next ▶", f"ad:us:{page + 1}"))
        kbrows.append(nav)
    kbrows.append([K.B("🔎 Search", "ad:usq", "primary")] + ([K.B("✖ Clear search", "ad:us")] if q else []))
    kbrows += [[K.B("➕ Add by Telegram ID", "ad:ua", "success")], [K.B("« Admin Panel", "ad:home")]]
    head = f"👥 <b>Users</b> • {total} found for <code>{esc(q)}</code>" if q else f"👥 <b>Users</b> • {total} total"
    body = ("\n\nTap a user to manage: allow / block / admin rights.\n"
            "👑 owner   🛡 admin   ✅ allowed   ⛔ blocked") if rows else "\n\n<i>No users found.</i>"
    if pages > 1:
        body += f"\n📄 Page {page + 1} of {pages}"
    return head + body, K.kb(*kbrows)


async def view_user(uid: int, viewer_id: int):
    u = await ctx.db.one("SELECT u.*, (SELECT COUNT(*) FROM targets t WHERE t.owner_id=u.tg_id) n FROM users u WHERE tg_id=?", (uid,))
    if not u:
        return "❌ User not found.", _back("ad:us")
    owner = uid in cfg.ADMIN_IDS
    role = "👑 Owner" if owner else ("🛡 Admin" if u["is_admin"] else "👤 User")
    text = (f"👤 <b>{esc(u['full_name'] or 'User')}</b>\n\n"
            f"🆔 <code>{uid}</code>\n🔗 {('@' + esc(u['username'])) if u['username'] else '—'}\n"
            f"🎭 Role: <b>{role}</b>\n{'✅ Allowed' if (u['is_allowed'] or u['is_admin']) else '⛔ Blocked'}\n"
            + (f"\n📋 Targets: <b>{u['n']}</b>" if await perms.sees_all(ctx.db, viewer_id) else ""))
    rows = []
    if not owner:
        if not u["is_admin"]:
            rows.append([K.B("⛔ Block" if u["is_allowed"] else "✅ Allow", f"ad:ut:{uid}", "danger" if u["is_allowed"] else "success")])
        if viewer_id in cfg.ADMIN_IDS:
            rows.append([K.B("🛡 Remove admin" if u["is_admin"] else "🛡 Make admin", f"ad:ur:{uid}",
                             "danger" if u["is_admin"] else "primary")])
        else:
            text += "\n\n<i>Only the owner can change admin rights.</i>"
    if not owner:
        rows.append([K.B("🎁 Plan & Limits", f"uc:{uid}", "primary")])
    if await perms.sees_all(ctx.db, viewer_id):
        rows.append([K.B("🔍 Full details", f"ud:{uid}", "primary")])
    rows.append([K.B("« Users", "ad:us:0")])
    return text, K.kb(*rows)


@router.callback_query(F.data == "ad:us")
async def cb_us(c: CallbackQuery, state: FSMContext):
    await state.clear()
    USER_Q.pop(c.from_user.id, None)
    text, kb = await view_users(viewer_id=c.from_user.id)
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data.startswith("ad:us:"))
async def cb_us_page(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await view_users(int(c.data.split(":")[2]), USER_Q.get(c.from_user.id, ""), c.from_user.id)
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data == "ad:usq")
async def cb_usq(c: CallbackQuery, state: FSMContext):
    await state.set_state(A.user_search)
    await safe_edit(c.message, "🔎 <b>Search users</b>\n\nSend a <b>name</b>, <b>@username</b> or <b>Telegram ID</b>. Part of it is enough.",
                    K.kb([K.B("« Users", "ad:us:0")]))
    await c.answer()


@router.message(A.user_search, F.text)
async def got_user_search(m: Message, state: FSMContext):
    USER_Q[m.from_user.id] = m.text.strip()[:40]
    await state.clear()
    text, kb = await view_users(0, USER_Q[m.from_user.id], m.from_user.id)
    await m.answer(text, reply_markup=kb)


async def _maint() -> bool:
    return (await ctx.db.sget("maintenance")) == "1"


@router.callback_query(F.data == "ad:mt")
async def cb_maint(c: CallbackQuery, state: FSMContext):
    await state.clear()
    on = not await _maint()
    await ctx.db.sset("maintenance", "1" if on else "0")
    note = ("🔴 Maintenance mode is <b>ON</b>.\nOnly the owner and admins can use the bot." if on
            else "🟢 Maintenance mode is <b>OFF</b>.\nEveryone with access can use the bot again.")
    await safe_edit(c.message, "🛠 <b>Admin Panel</b>\n\n" + note, await perms.filtered(home_kb(on, c.from_user.id in cfg.ADMIN_IDS), c.from_user.id))
    await c.answer("Maintenance ON" if on else "Maintenance OFF")


@router.callback_query(F.data.startswith("ad:uv:"))
async def cb_uv(c: CallbackQuery):
    text, kb = await view_user(int(c.data.split(":")[2]), c.from_user.id)
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data.startswith("ad:ut:"))
async def cb_ut(c: CallbackQuery):
    uid = int(c.data.split(":")[2])
    u = await ctx.db.one("SELECT is_admin FROM users WHERE tg_id=?", (uid,))
    if uid in cfg.ADMIN_IDS or (u and u["is_admin"]):
        return await c.answer("Remove admin rights first", show_alert=True)
    await ctx.db.x("UPDATE users SET is_allowed=1-is_allowed WHERE tg_id=?", (uid,))
    text, kb = await view_user(uid, c.from_user.id)
    await safe_edit(c.message, text, kb)
    await c.answer("Updated")


@router.callback_query(F.data.startswith("ad:ur:"))
async def cb_ur(c: CallbackQuery):
    uid = int(c.data.split(":")[2])
    if c.from_user.id not in cfg.ADMIN_IDS:
        return await c.answer("Only the owner can change admin rights", show_alert=True)
    if uid in cfg.ADMIN_IDS:
        return await c.answer("The owner cannot be changed", show_alert=True)
    u = await ctx.db.one("SELECT is_admin FROM users WHERE tg_id=?", (uid,))
    if not u:
        return await c.answer("User not found", show_alert=True)
    from .bot import send
    if u["is_admin"]:
        await ctx.db.x("UPDATE users SET is_admin=0 WHERE tg_id=?", (uid,))
        await send(uid, "ℹ️ Your admin rights were removed. You can still use the bot as a normal user.")
        note = "Admin rights removed"
    else:
        await ctx.db.x("UPDATE users SET is_admin=1, is_allowed=1 WHERE tg_id=?", (uid,))
        await send(uid, "🛡 You are now an admin. Send /start to open the Admin Panel.")
        note = "Admin rights granted"
    text, kb = await view_user(uid, c.from_user.id)
    await safe_edit(c.message, text, kb)
    await c.answer(note)


@router.callback_query(F.data == "ad:ua")
async def cb_ua(c: CallbackQuery, state: FSMContext):
    await state.set_state(A.user_add)
    await safe_edit(c.message, "➕ Send the user's <b>Telegram numeric ID</b>\n<i>(available from @userinfobot)</i>", _back("ad:us"))
    await c.answer()


@router.message(A.user_add, F.text)
async def got_user_add(m: Message, state: FSMContext):
    if not m.text.strip().isdigit():
        return await m.answer("❌ Send numbers only.", reply_markup=_back("ad:us"))
    uid = int(m.text.strip())
    await ctx.db.x("INSERT INTO users(tg_id,is_allowed,created_at) VALUES(?,1,?) ON CONFLICT(tg_id) DO UPDATE SET is_allowed=1",
                   (uid, int(time.time())))
    await state.clear()
    from .bot import send
    await send(uid, "✅ Access granted! Send /start to begin.")
    text, kb = await view_users(viewer_id=m.from_user.id)
    await m.answer(f"✅ Access granted to <code>{uid}</code>.\n\n" + text, reply_markup=kb)


# ------------------------------------------------------------------ all targets
@router.callback_query(F.data.startswith("ad:wl:"))
async def cb_all_targets(c: CallbackQuery):
    page = int(c.data.split(":")[2])
    per = 8
    allt = await perms.sees_all(ctx.db, c.from_user.id)
    where, args = ("", ()) if allt else (" WHERE t.owner_id=?", (c.from_user.id,))
    total = await ctx.db.scalar("SELECT COUNT(*) FROM targets t" + where, args)
    rows = await ctx.db.q("SELECT t.*, u.username owner FROM targets t LEFT JOIN users u ON u.tg_id=t.owner_id" + where +
                          " ORDER BY t.id DESC LIMIT ? OFFSET ?", args + (per, page * per))
    kb = [[K.B(f"{N.build_list_line(t)[:44]} • {('@' + t['owner']) if t['owner'] else t['owner_id']}", f"t:{t['id']}")] for t in rows]
    nav = []
    if page > 0:
        nav.append(K.B("‹ Prev", f"ad:wl:{page - 1}"))
    if (page + 1) * per < total:
        nav.append(K.B("Next ›", f"ad:wl:{page + 1}"))
    if nav:
        kb.append(nav)
    kb.append([K.B("« Admin Panel", "ad:home")])
    await safe_edit(c.message, f"📋 <b>{'All Targets' if allt else 'My Targets'}</b> ({total})\nTap a target to view details, re-check or remove it.", K.kb(*kb))
    await c.answer()
