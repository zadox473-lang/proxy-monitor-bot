"""Force Join: users must be members of the owner's channel(s) before they can use the bot.

Admin Panel -> 📣 Force Join: add a channel as  NAME | LINK | CHANNEL ID , remove it, or switch the gate on/off.
The check runs in the Access middleware, so it covers EVERY user (new and existing) on every message and button.
Owner and admins are never blocked. The bot must be an admin of each channel to see its members.
"""
from __future__ import annotations

import json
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
from .util import esc

log = logging.getLogger(__name__)
router = Router()
router.message.middleware(Access())
router.callback_query.middleware(Access())

JOINED = {"creator", "administrator", "member", "owner"}
OK_TTL = 120                      # a verified member is not re-checked for 2 minutes (saves API calls on every button)
_ok: dict[int, float] = {}
_warned: dict[str, float] = {}


class FJ(StatesGroup):
    add = State()


# ------------------------------------------------------------------ storage
async def channels(db) -> list:
    try:
        return list(json.loads(await db.sget("fj_json") or "[]"))
    except Exception:
        return []


async def enabled(db) -> bool:
    return (await db.sget("fj_on") or "1") == "1"


async def _save(db, lst: list) -> None:
    await db.sset("fj_json", json.dumps(lst))
    _ok.clear()


def parse_entry(text: str) -> dict:
    """'NAME | LINK | CHANNEL ID' -> dict. Raises ValueError with a user-facing message."""
    parts = [p.strip() for p in (text or "").split("|")]
    if len(parts) != 3 or not all(parts):
        raise ValueError("Send exactly three parts separated by |\nNAME | LINK | CHANNEL ID")
    name, link, cid = parts
    if len(name) > 40:
        raise ValueError("The name is too long (max 40 characters).")
    link = link if link.startswith("http") else "https://" + link
    if not re.fullmatch(r"https://(t|telegram)\.me/[A-Za-z0-9_+/-]{3,64}", link):
        raise ValueError("The link must look like https://t.me/yourchannel or https://t.me/+InviteCode")
    if re.fullmatch(r"-?\d{6,}", cid):
        cid = cid if cid.startswith("-") else "-100" + cid
        chat: int | str = int(cid)
    elif re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{3,31}", cid):
        chat = cid
    else:
        raise ValueError("The channel ID must look like -1001234567890 (or @channelusername for a public channel).")
    return {"name": name, "link": link, "chat_id": chat}


# ------------------------------------------------------------------ the gate
async def missing(bot, db, uid: int, fresh: bool = False) -> list:
    """Channels (from the list) the user has NOT joined. A channel we cannot check (bot not admin there) is skipped, never blocks."""
    if not fresh and time.time() - _ok.get(uid, 0) < OK_TTL:
        return []
    out = []
    for ch in await channels(db):
        try:
            m = await bot.get_chat_member(ch["chat_id"], uid)
            st = getattr(m, "status", None)
            st = getattr(st, "value", st)
            if st in JOINED or (st == "restricted" and getattr(m, "is_member", False)):
                continue
            out.append(ch)
        except Exception as e:
            key = str(ch["chat_id"])
            if time.time() - _warned.get(key, 0) > 3600:                  # tell the owner once an hour at most
                _warned[key] = time.time()
                log.warning("force join: cannot check %s (is the bot an admin there?): %s", ch["name"], e)
                for aid in cfg.ADMIN_IDS:
                    try:
                        await bot.send_message(aid, f"⚠️ <b>Force Join</b>: I cannot check <b>{esc(ch['name'])}</b>. Make sure the bot is an <b>admin</b> of that channel. Users are not blocked by it until this is fixed.")
                    except Exception:
                        pass
    if not out:
        _ok[uid] = time.time()
    return out


def gate_text(miss: list) -> str:
    names = "\n".join(f"• {esc(c['name'])}" for c in miss)
    return ("🔒 <b>Join required</b>\n\n<blockquote>To use this bot, please join the channel"
            + ("s" if len(miss) > 1 else "") + f" below, then tap <b>I've Joined</b>.\n\n{names}</blockquote>")


def gate_kb(miss: list):
    return K.kb(*[[K.B(f"📣 Join {c['name']}", url=c["link"], style="primary")] for c in miss],
                [K.B("✅ I've Joined", "fj:check", "success")])


async def guard(event, uid: int) -> bool:
    """Called by the Access middleware for a normal user. True = blocked (the join screen has been shown)."""
    db = ctx.db
    if not await enabled(db) or not await channels(db):
        return False
    bot = ctx.bot
    is_check = isinstance(event, CallbackQuery) and event.data == "fj:check"
    miss = await missing(bot, db, uid, fresh=is_check)
    if is_check:
        if miss:
            await event.answer("You have not joined yet. Join the channel(s), then tap again.", show_alert=True)
            await safe_edit(event.message, gate_text(miss), gate_kb(miss))
            return True
        await event.answer("✅ Verified")
        await safe_edit(event.message, "✅ <b>Thank you!</b>\n\n<blockquote>You are verified. You can use the bot now.</blockquote>",
                        K.kb([K.B("🏠 Open Main Menu", "m:main", "success")]))
        return True
    if not miss:
        return False
    if isinstance(event, CallbackQuery):
        await event.answer("🔒 Please join the channel first", show_alert=False)
        await event.message.answer(gate_text(miss), reply_markup=gate_kb(miss))
    else:
        await event.answer(gate_text(miss), reply_markup=gate_kb(miss))
    return True


@router.callback_query(F.data == "fj:check")
async def cb_check(c: CallbackQuery):
    """The Access middleware answers this for normal users; only owner/admins (never gated) reach this line."""
    await c.answer("You are not restricted.")


# ------------------------------------------------------------------ admin screens
def _owner(uid) -> bool:
    return uid in cfg.ADMIN_IDS


async def _screen():
    db = ctx.db
    lst, on = await channels(db), await enabled(db)
    L = [f"{i + 1}. <b>{esc(c['name'])}</b>\n    {esc(c['link'])}\n    <code>{esc(c['chat_id'])}</code>" for i, c in enumerate(lst)]
    body = "\n".join(L) if L else "No channel added yet. Nobody is forced to join."
    state = ("🟢 <b>ON</b> — every user must join all channels above (owner and admins are exempt)." if on and lst
             else "🔴 <b>OFF</b>" if lst else "⚪ Not active (no channel).")
    text = f"📣 <b>Force Join</b>\n\n<blockquote>{body}</blockquote>\n{state}"
    rows = [[K.B("➕ Add channel", "ad:fj:add", "success")]]
    for i, c in enumerate(lst):
        rows.append([K.B(f"✖ Remove {c['name'][:24]}", f"ad:fj:rm:{i}", "danger")])
    if lst:
        rows.append([K.B("🔴 Turn OFF" if on else "🟢 Turn ON", "ad:fj:t", "danger" if on else "success")])
    rows.append([K.B("« Admin Panel", "ad:home")])
    return text, K.kb(*rows)


@router.callback_query(F.data == "ad:fj")
async def cb_fj(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.clear()
    text, kb = await _screen()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data == "ad:fj:add")
async def cb_add(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.set_state(FJ.add)
    await safe_edit(c.message, "➕ <b>Add a channel</b>\n\nSend one message in this format:\n<code>NAME | LINK | CHANNEL ID</code>\n\n"
                    "Example:\n<code>My Channel | https://t.me/mychannel | -1001234567890</code>\n\n"
                    "<blockquote>The bot must be an <b>admin</b> of that channel, otherwise it cannot see who joined.</blockquote>",
                    K.kb([K.B("« Cancel", "ad:fj", "danger")]))
    await c.answer()


@router.message(FJ.add)
async def msg_add(m: Message, state: FSMContext):
    if not _owner(m.from_user.id):
        return
    try:
        ch = parse_entry(m.text or "")
    except ValueError as e:
        return await m.answer(f"⚠️ {esc(str(e))}\n\nTry again:")
    bot = ctx.bot
    try:
        me = await bot.get_me()
        mem = await bot.get_chat_member(ch["chat_id"], me.id)
        st = getattr(getattr(mem, "status", None), "value", getattr(mem, "status", None))
    except Exception as e:
        return await m.answer("⚠️ I cannot open that channel. Check the channel ID and add this bot to the channel as an <b>admin</b>, then send the message again.\n"
                              f"<i>{esc(str(e)[:120])}</i>")
    if st not in ("administrator", "creator"):
        return await m.answer("⚠️ The bot is in that channel but is not an <b>admin</b>. Make it admin, then send the message again.")
    lst = await channels(ctx.db)
    if any(str(x["chat_id"]) == str(ch["chat_id"]) for x in lst):
        return await m.answer("ℹ️ This channel is already in the list.")
    if len(lst) >= 6:
        return await m.answer("⚠️ Maximum 6 channels.")
    await _save(ctx.db, lst + [ch])
    await state.clear()
    text, kb = await _screen()
    await m.answer(f"✅ <b>{esc(ch['name'])}</b> added. Users must join it now.\n\n" + text, reply_markup=kb)


@router.callback_query(F.data.startswith("ad:fj:rm:"))
async def cb_rm(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    lst = await channels(ctx.db)
    i = int(c.data.split(":")[3])
    if 0 <= i < len(lst):
        lst.pop(i)
        await _save(ctx.db, lst)
    await c.answer("Removed")
    await cb_fj(c, state)


@router.callback_query(F.data == "ad:fj:t")
async def cb_toggle(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await ctx.db.sset("fj_on", "0" if await enabled(ctx.db) else "1")
    _ok.clear()
    await c.answer("Saved")
    await cb_fj(c, state)
