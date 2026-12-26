"""Profile Bot: the Userbot asks an Instagram profile bot (e.g. @instaprofilesapp, command `/ig username`) for the profile.

Used first for Verification (blue tick) monitoring, because an API can wrongly say "Not verified". If the bot does not answer
usefully, the normal APIs are used as before. The bot name and the command are set in Admin Panel -> 👤 Profile Bot.

Reply the bot sends (parsed here):
    Profile Details:  Username: @x  Full Name: ..  Bio: ..  Followers: 735440  Following: 170  Posts: 0
                      Private: No  Verified: Yes  Profile Pic: View
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from . import keyboards as K
from .bot import Access, ctx, safe_edit
from .config import cfg
from .providers import Outcome
from .util import esc

log = logging.getLogger(__name__)
router = Router()
router.message.middleware(Access())
router.callback_query.middleware(Access())

DEFAULT_BOT = "instaprofilesapp"
DEFAULT_CMD = "/ig {u}"
_FAIL_WORDS = ("failed", "error", "not found", "no profile", "couldn't", "could not", "invalid", "try again")


class PB(StatesGroup):
    bot = State()
    cmd = State()
    test = State()


# ------------------------------------------------------------------ parsing
def _num(s: str) -> int | None:
    s = re.sub(r"[^\d]", "", s or "")
    return int(s) if s else None


def parse_reply(text: str) -> dict | None:
    """Profile bot reply -> {username, full_name, bio, followers, following, posts, private, verified}; None if it is not a profile."""
    if not text:
        return None
    ver = re.search(r"Verified\s*:\s*(yes|no)\b", text, re.I)
    fol = re.search(r"Followers\s*:\s*([\d,.\s]+)", text, re.I)
    if not ver or not fol:
        return None
    g = lambda label: (re.search(rf"^\W*{label}\s*:\s*(.*)$", text, re.I | re.M) or [None, ""])[1].strip()   # noqa: E731
    priv = re.search(r"Private\s*:\s*(yes|no)\b", text, re.I)
    return {"username": g("Username").lstrip("@") or None, "full_name": g("Full Name") or None, "bio": g("Bio") or None,
            "followers": _num(fol[1]), "following": _num(g("Following")), "posts": _num(g("Posts")),
            "private": (priv[1].lower() == "yes") if priv else None, "verified": ver[1].lower() == "yes"}


# ------------------------------------------------------------------ the probe (used by the engine)
async def enabled(db) -> bool:
    return (await db.sget("profile_bot_on") or "1") == "1"


async def settings(db) -> tuple[str, str]:
    bot = (await db.sget("profile_bot") or DEFAULT_BOT).lstrip("@")
    cmd = await db.sget("profile_bot_cmd") or DEFAULT_CMD
    return bot, cmd if "{u}" in cmd else DEFAULT_CMD


async def probe(userbot, db, username: str, wait: int = 60) -> Outcome:
    """ok (profile data) | error (bot silent / said 'Failed' / userbot down). Never 'gone': the bot's failures are not proof of a ban."""
    client = getattr(userbot, "client", None)
    if not client:
        return Outcome("error", "profilebot", detail="Telegram UB is not logged in (Admin → Telegram UB)")
    bot, tpl = await settings(db)
    async with userbot._probe_lock:
        try:
            if await db.sget("profile_bot_started") != bot:
                await client.send_message(bot, "/start")
                await asyncio.sleep(4)
                await db.sset("profile_bot_started", bot)
            sent = await client.send_message(bot, tpl.replace("{u}", username.lstrip("@")))
            deadline, seen = time.time() + wait, set()
            while time.time() < deadline:
                await asyncio.sleep(2)
                for m in sorted(await client.get_messages(bot, limit=10, min_id=sent.id), key=lambda x: x.id):
                    if m.out or m.id in seen:
                        continue
                    seen.add(m.id)
                    text = m.raw_text or ""
                    d = parse_reply(text)
                    if d:
                        log.info("profilebot %s @%s: verified=%s", bot, username, d["verified"])
                        return Outcome("ok", "profilebot", d)
                    if any(w in text.lower() for w in _FAIL_WORDS):
                        return Outcome("error", "profilebot", detail=text[:100])
            return Outcome("error", "profilebot", detail=f"bot did not respond within {wait}s")
        except Exception as e:
            name = type(e).__name__
            log.warning("profile bot probe failed: %s: %s", name, e)
            if name == "FloodWaitError":
                userbot._flood_until = time.time() + int(getattr(e, "seconds", 60))
            return Outcome("error", "profilebot", detail=f"{name}: {str(e)[:120]}")


# ------------------------------------------------------------------ admin screens
def _is_admin(c, user) -> bool:
    return bool(user and user.get("is_admin")) or c.from_user.id in cfg.ADMIN_IDS


def _back(to: str = "ad:pb"):
    return K.kb([K.B("« Back", to)])


async def _screen():
    bot, cmd = await settings(ctx.db)
    on = await enabled(ctx.db)
    ub = await ctx.engine.userbot.status()
    det = (await ctx.db.sget("profile_bot_details")) == "1"
    text = ("👤 <b>Profile Bot</b>\n"
            "Verification (blue tick) monitoring asks this bot, through Telegram UB, for the profile. "
            "If the bot cannot answer, the normal APIs are used.\n\n"
            f"🤖 Bot: <b>@{esc(bot)}</b>\n⌨️ Command: <code>{esc(cmd)}</code>\n"
            f"📱 Telegram UB: {'✅ ' + esc(ub.get('name', '')) if ub.get('logged_in') else '❌ not logged in (Admin → Telegram UB)'}\n"
            f"⚙️ Verification via bot: {'🟢 ON' if on else '🔴 OFF (APIs only)'}\n"
            f"🔎 Profile details via bot first: {'🟢 ON' if det else '🔴 OFF (APIs only)'}\n\n"
            "<i>Details ON: when an Instagram account is added, and for profile details in alerts, the bot is asked first; "
            "if it gives nothing, Private API 1, API 2 and then the paid APIs are used.</i>")
    return text, K.kb([K.B("✏️ Change bot", "ad:pb:set", "success"), K.B("⌨️ Change command", "ad:pb:cmd", "primary")],
                      [K.B("🧪 Test a username", "ad:pb:test", "primary")],
                      [K.B("🔴 Verification: OFF" if on else "🟢 Verification: ON", "ad:pb:t", "danger" if on else "success")],
                      [K.B("🔴 Details via bot: OFF" if det else "🟢 Details via bot: ON", "ad:pb:d", "danger" if det else "success")],
                      [K.B("« Admin Panel", "ad:home")])


@router.callback_query(F.data == "ad:pb")
async def cb_pb(c: CallbackQuery, state: FSMContext, user: dict):
    if not _is_admin(c, user):
        return await c.answer()
    await state.clear()
    text, kb = await _screen()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data == "ad:pb:t")
async def cb_toggle(c: CallbackQuery, state: FSMContext, user: dict):
    if not _is_admin(c, user):
        return await c.answer()
    await ctx.db.sset("profile_bot_on", "0" if await enabled(ctx.db) else "1")
    await c.answer("Saved")
    await cb_pb(c, state, user)


@router.callback_query(F.data == "ad:pb:d")
async def cb_details(c: CallbackQuery, state: FSMContext, user: dict):
    if not _is_admin(c, user):
        return await c.answer()
    await ctx.db.sset("profile_bot_details", "0" if (await ctx.db.sget("profile_bot_details")) == "1" else "1")
    await c.answer("Saved")
    await cb_pb(c, state, user)


@router.callback_query(F.data == "ad:pb:set")
async def cb_set(c: CallbackQuery, state: FSMContext, user: dict):
    if not _is_admin(c, user):
        return await c.answer()
    await state.set_state(PB.bot)
    await safe_edit(c.message, "👤 Send the profile bot username.\nExample: <code>@instaprofilesapp</code>", _back())
    await c.answer()


@router.message(PB.bot, F.text)
async def got_bot(m: Message, state: FSMContext, user: dict):
    name = m.text.strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", name):
        return await m.answer("❌ Invalid bot username. Example: <code>@instaprofilesapp</code>", reply_markup=_back())
    await ctx.db.sset("profile_bot", name)
    await ctx.db.sset("profile_bot_started", None)
    await state.clear()
    text, kb = await _screen()
    await m.answer("✅ Profile bot saved.\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "ad:pb:cmd")
async def cb_cmd(c: CallbackQuery, state: FSMContext, user: dict):
    if not _is_admin(c, user):
        return await c.answer()
    await state.set_state(PB.cmd)
    await safe_edit(c.message, "⌨️ Send the command the bot understands. Use <code>{u}</code> where the username goes.\n"
                    "Example: <code>/ig {u}</code>", _back())
    await c.answer()


@router.message(PB.cmd, F.text)
async def got_cmd(m: Message, state: FSMContext, user: dict):
    cmd = m.text.strip()
    if "{u}" not in cmd or len(cmd) > 60:
        return await m.answer("❌ The command must contain <code>{u}</code>. Example: <code>/ig {u}</code>", reply_markup=_back())
    await ctx.db.sset("profile_bot_cmd", cmd)
    await state.clear()
    text, kb = await _screen()
    await m.answer("✅ Command saved.\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "ad:pb:test")
async def cb_test(c: CallbackQuery, state: FSMContext, user: dict):
    if not _is_admin(c, user):
        return await c.answer()
    await state.set_state(PB.test)
    await safe_edit(c.message, "🧪 Send an Instagram username to test.\nExample: <code>instagram</code>", _back())
    await c.answer()


@router.message(PB.test, F.text)
async def got_test(m: Message, state: FSMContext, user: dict):
    u = m.text.strip().lstrip("@")
    await state.clear()
    wait = await m.answer("⏳ Asking the bot (up to 60s)...")
    o = await probe(ctx.engine.userbot, ctx.db, u)
    text, kb = await _screen()
    if o.kind == "ok":
        d = o.data
        res = (f"✅ <b>Profile received</b>\n<blockquote>👤 @{esc(d['username'] or u)}\n📝 {esc(d['full_name'] or '—')}\n"
               f"👥 {d['followers']} followers • {d['following']} following • {d['posts']} posts\n"
               f"🔒 Private: {'Yes' if d['private'] else 'No'}\n✔️ Verified: <b>{'Yes' if d['verified'] else 'No'}</b></blockquote>")
    else:
        res = f"⚠️ <b>No usable answer</b>\n<i>{esc(o.detail or '')}</i>"
    await safe_edit(wait, res + "\n\n" + text, kb)
