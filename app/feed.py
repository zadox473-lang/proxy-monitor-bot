"""Status feed: the bot posts a live monitor report to a channel / group (public or private).

Admin Panel -> 📡 Status Feed: set the chat, interval, ON/OFF, "new message" or "edit one message", send now.
The report shows, per platform: every watched target, its status (live / down / removed ...), when it was last
checked and WHICH SOURCE did the check (Proxy Api / Story Bot / SocialCrawl / HasData / Userbot).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest

try:
    from aiogram.exceptions import TelegramRetryAfter
except ImportError:                                  # test stubs
    class TelegramRetryAfter(Exception):
        retry_after = 5
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from . import keyboards as K
from .bot import Access, ctx, safe_edit
from .bot_admin import AdminOnly, fmt_min, parse_interval
from .config import cfg
from .db import DB
from .engine import DEFAULT_IV, DOWN_STATES, Engine
from .notify import PLATFORM, SOURCE_LABEL, TYPE_LABEL, story_left
from .util import esc, fmt_dt, fmt_duration

log = logging.getLogger(__name__)
router = Router()          # admin screens (callbacks)
cmd_router = Router()      # /setfeed inside a group / channel (no Access middleware: sender is checked here)

for _obs in (router.message, router.callback_query):
    _obs.middleware(Access())
    _obs.middleware(AdminOnly())

TYPE_ICON = {"account": "👤", "reel": "🎬", "story": "📖", "channel": "📢", "verify": "✔️", "bot": "🤖"}
STATUS_TEXT = {"banned": "🔴 BANNED", "private": "🔒 PRIVATE", "inaccessible": "⛔ NOT ACCESSIBLE",
               "restricted": "⚠️ RESTRICTED", "deleted": "🗑 REMOVED", "removed_early": "🗑 REMOVED EARLY",
               "expired": "⌛ EXPIRED"}
MAX_CHARS = 3800
PACE = 3.2                  # seconds between messages (Telegram allows ~20 / minute in a group)
KINDS = {"checks": "📨 Message after every check", "report": "📋 Periodic report", "both": "📨+📋 Both"}


class F_(StatesGroup):
    chat = State()
    custom = State()


def _ago(sec: float) -> str:
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec}s ago"
    if sec < 3600:
        return f"{sec // 60}m ago"
    return f"{sec // 3600}h {sec % 3600 // 60}m ago"


def _in(sec: float) -> str:
    sec = int(sec)
    if sec <= 0:
        return "due"
    return f"{sec}s" if sec < 60 else (f"{sec // 60}m" if sec < 3600 else f"{sec // 3600}h {sec % 3600 // 60}m")


def _name(t: dict) -> str:
    try:
        meta = json.loads(t.get("meta") or "{}")
    except Exception:
        meta = {}
    ty, p = t["ttype"], t["platform"]
    if ty == "story":
        return "@" + str(meta.get("handle", t["norm"]))
    if ty == "reel":
        return str(t.get("display_name") or t["norm"])[:22]
    if p == "facebook":
        return (t["value"].split("facebook.com/")[-1].strip("/") or t["norm"])[:26]
    n = str(t["norm"])
    return n if n.startswith("+") else "@" + n


def _line(t: dict, now: float) -> str:
    st = t["status"]
    if t["paused"]:
        stat = "⏸ Paused"
    elif st == "active":
        if t["fails"]:
            stat = f"🟡 Re-checking ({t['fails']} fail)"
        else:
            stat = "🟢 Live" if t["ttype"] not in ("channel", "bot") else "🟢 Exists"
        left = story_left(t)
        if left and left != "expired":
            stat += f" · ⏳ {left} left"
    else:
        stat = STATUS_TEXT.get(st, st.upper())
        if t.get("status_changed_at"):
            stat += f" · {fmt_duration(now - t['status_changed_at'])}"
    last = _ago(now - t["last_check_at"]) if t.get("last_check_at") else "not yet"
    src = t.get("src") or ""
    src = SOURCE_LABEL.get(src.split(" ")[0], src) if src else "—"
    nxt = ""
    if t["is_active"] and not t["paused"] and t.get("next_check_at"):
        nxt = f" · ⏭ {_in(t['next_check_at'] - now)}"
    return (f"{TYPE_ICON.get(t['ttype'], '•')} <b>{esc(_name(t))}</b> · {TYPE_LABEL.get(t['ttype'], '')}\n"
            f"   {stat}\n   🔁 {last}{nxt} · 📡 {esc(src)}")


class Feed:
    def __init__(self, db: DB, engine: Engine, bot: Bot):
        self.db, self.engine, self.bot = db, engine, bot
        self.q: asyncio.Queue = asyncio.Queue(maxsize=500)

    # ---------------------------------------------------------------- one message per check
    async def format_check(self, t: dict, o, info: dict) -> str:
        p, ty = t["platform"], t["ttype"]
        now = time.time()
        src = SOURCE_LABEL.get((o.source or "").split(" ")[0], o.source or "—")
        if "unconfirmed" in (o.source or ""):
            src += " (unconfirmed)"
        fails, need = info["fails"], info["need"]
        ev = info.get("event")
        if o.kind == "error":
            stat = f"⚠️ <b>Check failed</b> — {esc((o.detail or 'source error')[:110])}\n<i>(not counted as a ban)</i>"
        elif o.kind == "expired" or t["status"] == "expired":
            stat = "⌛ <b>EXPIRED</b> — 24 hours completed (natural expiry, not a ban)"
        elif o.kind == "ok":
            stat = {"story": "✅ <b>Story is ALIVE</b>", "reel": "✅ <b>Reel is LIVE</b>",
                    "channel": "✅ <b>Channel exists</b>", "bot": "✅ <b>Bot exists</b>",
                    "verify": "✅ <b>Profile checked</b>"}.get(ty, "✅ <b>Account is LIVE</b>")
            if ev == "back_online":
                stat = "🟢 <b>BACK ONLINE</b>"
            d = o.data or {}
            extra = []
            if ty == "account" and d.get("followers") is not None:
                extra.append(f"👥 {int(d['followers']):,} followers")
            if ty == "verify" and d.get("verified") is not None:
                extra.append("✔️ Blue tick: Verified" if d["verified"] else "✖ Blue tick: Not verified")
            left = story_left(t)
            if left and left != "expired":
                extra.append(f"⏳ {left} left of 24h")
            if extra:
                stat += "\n" + " · ".join(extra)
        elif ev == "down":
            stat = f"🔴 <b>{STATUS_TEXT.get(t['status'], t['status'].upper())}</b> — confirmed"
        elif info["prev"] in DOWN_STATES:
            stat = f"🔴 Still {STATUS_TEXT.get(t['status'], t['status'])} — watching for recovery"
        else:
            stat = f"🟡 <b>Not found / unavailable</b> — fail {fails}/{need}, re-checking shortly"
        iv = await self.engine.interval_seconds(p, ty)
        nxt = max(0, (t.get("next_check_at") or now) - now)
        return (f"{PLATFORM[p][0]} <b>{PLATFORM[p][1]} {TYPE_LABEL.get(ty, '')}</b> · <b>{esc(_name(t))}</b>\n"
                f"{stat}\n"
                f"📡 Checked via: <b>{esc(src)}</b>\n"
                f"🔁 Every {fmt_min(max(1, iv // 60))} · next in {_in(nxt)}\n"
                f"🕒 {fmt_dt(now)}")

    async def on_check(self, t: dict, o, info: dict) -> None:
        """Called by the engine after EVERY check (must stay fast: it only queues)."""
        if await self.db.sget("feed_on") != "1" or not await self.db.sget("feed_chat"):
            return
        if await self.db.sget("feed_kind", "checks") == "report":
            return
        if await self.db.sget("feed_log", "all") == "changes":
            quiet = o.kind == "ok" and not info.get("event") and info["fails"] == 0 and info["prev"] == t["status"]
            if quiet:
                return
        try:
            self.q.put_nowait(await self.format_check(t, o, info))
        except asyncio.QueueFull:
            log.warning("status feed queue full - dropping a check message")

    # ---------------------------------------------------------------- report
    async def pages(self) -> list[str]:
        now = time.time()
        rows = await self.db.q(
            "SELECT t.*, (SELECT h.source FROM history h WHERE h.target_id=t.id ORDER BY h.ts DESC LIMIT 1) AS src "
            "FROM targets t WHERE t.is_active=1 OR t.status_changed_at>? ORDER BY t.platform, t.ttype, t.id",
            (int(now - 86400),))
        live = sum(1 for t in rows if t["is_active"] and not t["paused"] and t["status"] == "active")
        down = sum(1 for t in rows if t["status"] in DOWN_STATES or (not t["is_active"] and t["status"] != "active"))
        paused = sum(1 for t in rows if t["paused"])
        pr = await self.db.one("SELECT COUNT(*) n, COALESCE(SUM(alive),0) a FROM proxies")
        ub = await self.engine.userbot.status() if self.engine.userbot else {"logged_in": False}
        mins = await self.db.sget_int("feed_min", 10)
        head = (f"📡 <b>MONITOR REPORT</b>\n🕒 {fmt_dt(now)}\n\n"
                f"🟢 Live: <b>{live}</b>   🔴 Down: <b>{down}</b>   ⏸ Paused: <b>{paused}</b>   📋 Total: <b>{len(rows)}</b>\n"
                f"🌐 Proxies alive: <b>{pr['a']}/{pr['n']}</b>   🤖 Userbot: {'✅' if ub.get('logged_in') else '❌'}")
        foot = f"🔄 Next report in {fmt_min(mins)}"
        if not rows:
            return [head + "\n\n<i>No targets are being watched yet.</i>\n\n" + foot]

        blocks: list[tuple[str, list[str]]] = []
        for p in PLATFORM:
            ts = [t for t in rows if t["platform"] == p]
            if not ts:
                continue
            types = sorted({t["ttype"] for t in ts})
            parts = []
            for ty in types:
                m = await self.db.sget_int(f"iv.{p}.{ty}", DEFAULT_IV.get((p, ty), 10))
                parts.append(f"{TYPE_LABEL[ty]} {fmt_min(m)}")
            ivs = " · ".join(parts)
            blocks.append((f"{PLATFORM[p][0]} <b>{PLATFORM[p][1].upper()}</b>  —  every {ivs}", [_line(t, now) for t in ts]))

        pages: list[str] = []
        cur = head
        for title, lines in blocks:
            hdr = "\n\n━━━━━━━━━━━━━━\n" + title + "\n"
            if len(cur) + len(hdr) > MAX_CHARS:
                pages.append(cur)
                cur = title + "\n"
            else:
                cur += hdr
            for ln in lines:
                if len(cur) + len(ln) + 2 > MAX_CHARS:
                    pages.append(cur)
                    cur = f"{title} <i>(cont.)</i>\n"
                cur += "\n" + ln + "\n"
        pages.append(cur)
        pages[-1] += "\n" + foot
        return pages

    # ---------------------------------------------------------------- sending
    async def post(self) -> tuple[bool, str]:
        raw = await self.db.sget("feed_chat")
        if not raw:
            return False, "No chat is set."
        chat = int(raw) if re.fullmatch(r"-?\d+", raw) else raw
        try:
            pages = await self.pages()
            mode = await self.db.sget("feed_mode", "new")
            mid = await self.db.sget("feed_msg")
            if mode == "edit" and len(pages) == 1 and mid:
                try:
                    await self.bot.edit_message_text(pages[0], chat_id=chat, message_id=int(mid))
                    await self.db.sset("feed_last", str(int(time.time())))
                    return True, "Report updated."
                except TelegramBadRequest as e:
                    if "not modified" in str(e).lower():
                        return True, "Report unchanged."
                    log.info("feed edit failed (%s) - sending a new message", e)
            first = None
            for p in pages:
                m = await self.bot.send_message(chat, p)
                first = first or m
            await self.db.sset("feed_msg", str(first.message_id) if first else None)
            await self.db.sset("feed_last", str(int(time.time())))
            return True, f"Report sent ({len(pages)} message{'s' if len(pages) > 1 else ''})."
        except Exception as e:
            return False, str(e)[:200]

    async def _chat(self):
        raw = await self.db.sget("feed_chat")
        return (int(raw) if re.fullmatch(r"-?\d+", raw) else raw) if raw else None

    async def hello(self) -> tuple[bool, str]:
        chat = await self._chat()
        if chat is None:
            return False, "No chat is set."
        try:
            await self.bot.send_message(chat, "✅ <b>Status Feed connected.</b>\nYou will receive a message here after every check "
                                              "(source + status).")
            return True, "Connected."
        except Exception as e:
            return False, str(e)[:200]

    async def run(self) -> None:
        log.info("Status feed loop started")
        failed_alert = 0.0
        while True:
            try:
                on = await self.db.sget("feed_on") == "1" and await self.db.sget("feed_chat")
                # 1) periodic full report (only in "report" / "both" mode)
                if on and await self.db.sget("feed_kind", "checks") in ("report", "both"):
                    mins = await self.db.sget_int("feed_min", 10)
                    if time.time() - await self.db.sget_int("feed_last", 0) >= mins * 60:
                        ok, msg = await self.post()
                        if not ok:
                            await self.db.sset("feed_last", str(int(time.time())))   # retry after one interval
                            log.warning("status feed failed: %s", msg)
                            if time.time() - failed_alert > 6 * 3600:
                                failed_alert = time.time()
                                await self.engine.alert_admin("feed_fail", f"⚠️ Status feed could not post: {esc(msg)}\n"
                                                              "Check that the bot is an admin of the channel / member of the group.")
                # 2) one message per check, paced
                try:
                    text = await asyncio.wait_for(self.q.get(), timeout=3)
                except asyncio.TimeoutError:
                    continue
                if not on:
                    continue                                   # feed was switched off meanwhile
                try:
                    await self.bot.send_message(await self._chat(), text)
                except TelegramRetryAfter as e:
                    await self.q.put(text)
                    await asyncio.sleep(getattr(e, "retry_after", 5) + 1)
                    continue
                except Exception as e:
                    log.warning("status feed message failed: %s", e)
                    if time.time() - failed_alert > 6 * 3600:
                        failed_alert = time.time()
                        await self.engine.alert_admin("feed_fail", f"⚠️ Status feed could not post: {esc(str(e)[:150])}\n"
                                                      "Check that the bot is an admin of the channel / member of the group.")
                await asyncio.sleep(PACE)
            except Exception:
                log.exception("feed loop error")
                await asyncio.sleep(5)


def feed() -> Feed:
    return ctx.feed


# ------------------------------------------------------------------ admin screens
async def view_feed():
    db = ctx.db
    chat = await db.sget("feed_chat")
    on = await db.sget("feed_on") == "1"
    mins = await db.sget_int("feed_min", 10)
    mode = await db.sget("feed_mode", "new")
    kind = await db.sget("feed_kind", "checks")
    flt = await db.sget("feed_log", "all")
    last = await db.sget_int("feed_last", 0)
    text = ("📡 <b>Status Feed</b>\n"
            "The bot posts to your channel / group: after EVERY check, which source checked and what the status is.\n\n"
            f"💬 Chat: {('<code>' + esc(chat) + '</code>') if chat else '❌ not set'}\n"
            f"⚡ Status: {'🟢 ON' if on else '🔴 OFF'}\n"
            f"📨 Content: <b>{KINDS[kind]}</b>\n"
            f"🔔 Check messages: {'every check' if flt == 'all' else 'only changes & problems'}\n")
    if kind != "checks":
        text += (f"⏱ Report every: <b>{fmt_min(mins)}</b> · {'✏️ edit one message' if mode == 'edit' else '🆕 new message each time'}\n"
                 f"🕒 Last report: {fmt_dt(last) if last else '—'}\n")
    rows = [[K.B("💬 Set channel / group", "ad:fd:set", "success"),
             K.B("🔴 Turn OFF" if on else "🟢 Turn ON", "ad:fd:tog", "danger" if on else "success")],
            [K.B(f"📨 Content: {KINDS[kind]}", "ad:fd:kind", "primary")],
            [K.B("🔕 Only changes & problems" if flt == "all" else "🔔 Every check", "ad:fd:flt")]]
    if kind != "checks":
        rows += [[K.B(("✅ " if m == mins else "") + fmt_min(m), f"ad:fd:iv:{m}", "primary" if m == mins else None) for m in [5, 10, 15, 30, 60]],
                 [K.B("⌨️ Custom interval", "ad:fd:ivc"), K.B("✏️ Edit mode" if mode != "edit" else "🆕 New-message mode", "ad:fd:mode")]]
    rows += [[K.B("📤 Send full report now", "ad:fd:now", "primary")], [K.B("« Admin Panel", "ad:home")]]
    return text, K.kb(*rows)


@router.callback_query(F.data == "ad:fd")
async def cb_fd(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await view_feed()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data == "ad:fd:set")
async def cb_fd_set(c: CallbackQuery, state: FSMContext):
    await state.set_state(F_.chat)
    await ctx.db.sset("feed_wait", str(int(time.time()) + 600))
    await safe_edit(c.message,
                    "💬 <b>Set the report chat</b>\n"
                    "1) Add this bot to the channel / group (channel: as ADMIN with permission to post).\n"
                    "2) Then do ONE of these:\n"
                    "• Send the <code>@channelusername</code> here (public chats)\n"
                    "• Send the numeric id, e.g. <code>-1001234567890</code>\n"
                    "• <b>Private group / channel:</b> send <code>/setfeed</code> inside that group / channel "
                    "(within 10 minutes)", K.kb([K.B("✖ Cancel", "ad:fd", "danger")]))
    await c.answer()


async def _save_chat(raw: str) -> tuple[bool, str]:
    raw = raw.strip()
    if not (re.fullmatch(r"-?\d{5,}", raw) or re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{3,}", raw)):
        return False, "Send <code>@channelusername</code> or a numeric id like <code>-1001234567890</code>."
    try:
        chat = await ctx.bot.get_chat(int(raw) if re.fullmatch(r"-?\d+", raw) else raw)
    except Exception as e:
        return False, f"Cannot access that chat: {esc(str(e)[:120])}\nAdd the bot to it first (channel: as admin)."
    await ctx.db.sset("feed_chat", str(chat.id))
    await ctx.db.sset("feed_msg", None)
    await ctx.db.sset("feed_wait", None)
    return True, f"{esc(chat.title or chat.username or chat.id)}"


@router.message(F_.chat, F.text)
async def got_fd_chat(m: Message, state: FSMContext):
    ok, info = await _save_chat(m.text)
    if not ok:
        return await m.answer("❌ " + info, reply_markup=K.kb([K.B("✖ Cancel", "ad:fd", "danger")]))
    await state.clear()
    sent, msg = await feed().hello()
    if sent:
        await ctx.db.sset("feed_on", "1")
        await ctx.db.sset("feed_last", "0")
    text, kb = await view_feed()
    await m.answer(f"✅ Chat saved: <b>{info}</b>\n{'📤 Test message sent.' if sent else '⚠️ Test post failed: ' + esc(msg)}\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "ad:fd:tog")
async def cb_fd_tog(c: CallbackQuery):
    if await ctx.db.sget("feed_on") == "1":
        await ctx.db.sset("feed_on", "0")
    else:
        if not await ctx.db.sget("feed_chat"):
            return await c.answer("Set the chat first", show_alert=True)
        await ctx.db.sset("feed_on", "1")
        await ctx.db.sset("feed_last", "0")                 # post right away
    text, kb = await view_feed()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data.startswith("ad:fd:iv:"))
async def cb_fd_iv(c: CallbackQuery):
    await ctx.db.sset("feed_min", c.data.split(":")[3])
    text, kb = await view_feed()
    await safe_edit(c.message, text, kb)
    await c.answer("Saved")


@router.callback_query(F.data == "ad:fd:ivc")
async def cb_fd_ivc(c: CallbackQuery, state: FSMContext):
    await state.set_state(F_.custom)
    await safe_edit(c.message, "⌨️ Send the report interval: <code>7</code>, <code>20m</code> or <code>2h</code>",
                    K.kb([K.B("✖ Cancel", "ad:fd", "danger")]))
    await c.answer()


@router.message(F_.custom, F.text)
async def got_fd_custom(m: Message, state: FSMContext):
    mins = parse_interval(m.text)
    if mins is None:
        return await m.answer("❌ Invalid format. Example: <code>7</code>, <code>20m</code>, <code>2h</code>")
    await ctx.db.sset("feed_min", str(mins))
    await state.clear()
    text, kb = await view_feed()
    await m.answer("✅ Saved.\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "ad:fd:kind")
async def cb_fd_kind(c: CallbackQuery):
    order = ["checks", "report", "both"]
    cur = await ctx.db.sget("feed_kind", "checks")
    await ctx.db.sset("feed_kind", order[(order.index(cur) + 1) % 3])
    await ctx.db.sset("feed_last", "0")
    text, kb = await view_feed()
    await safe_edit(c.message, text, kb)
    await c.answer("Saved")


@router.callback_query(F.data == "ad:fd:flt")
async def cb_fd_flt(c: CallbackQuery):
    await ctx.db.sset("feed_log", "changes" if await ctx.db.sget("feed_log", "all") == "all" else "all")
    text, kb = await view_feed()
    await safe_edit(c.message, text, kb)
    await c.answer("Saved")


@router.callback_query(F.data == "ad:fd:mode")
async def cb_fd_mode(c: CallbackQuery):
    cur = await ctx.db.sget("feed_mode", "new")
    await ctx.db.sset("feed_mode", "new" if cur == "edit" else "edit")
    await ctx.db.sset("feed_msg", None)
    text, kb = await view_feed()
    await safe_edit(c.message, text, kb)
    await c.answer("Saved")


@router.callback_query(F.data == "ad:fd:now")
async def cb_fd_now(c: CallbackQuery):
    if not await ctx.db.sget("feed_chat"):
        return await c.answer("Set the chat first", show_alert=True)
    await c.answer("Sending...")
    ok, msg = await feed().post()
    text, kb = await view_feed()
    await safe_edit(c.message, f"{'✅' if ok else '❌'} {esc(msg)}\n\n" + text, kb)


# ------------------------------------------------------------------ /setfeed inside a group / channel
async def _is_admin_id(uid: int) -> bool:
    if uid in cfg.ADMIN_IDS:
        return True
    row = await ctx.db.one("SELECT is_admin FROM users WHERE tg_id=?", (uid,))
    return bool(row and row["is_admin"])


async def _bind_here(chat_id: int, title: str) -> str:
    await ctx.db.sset("feed_chat", str(chat_id))
    await ctx.db.sset("feed_msg", None)
    await ctx.db.sset("feed_wait", None)
    await ctx.db.sset("feed_on", "1")
    await ctx.db.sset("feed_last", "0")                    # first report goes out within seconds
    return f"✅ This chat is now the Status Feed target ({esc(title)}). You will get a message here after every check."


@cmd_router.message(Command("setfeed"), F.chat.type.in_({"group", "supergroup"}))
async def setfeed_group(m: Message):
    if not m.from_user or not await _is_admin_id(m.from_user.id):
        return
    await m.answer(await _bind_here(m.chat.id, m.chat.title or str(m.chat.id)))


@cmd_router.channel_post(Command("setfeed"))
async def setfeed_channel(m: Message):
    wait = await ctx.db.sget_int("feed_wait", 0)       # only while the admin has "Set channel / group" open
    if time.time() > wait:
        return
    await m.answer(await _bind_here(m.chat.id, m.chat.title or str(m.chat.id)))
