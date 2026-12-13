"""Premium (custom) emoji, managed from the Admin Panel.

Admin Panel -> 💎 Premium Emoji -> Add:   send lines like     👋 = 5918147325351436496
Every normal emoji you map is replaced by its premium emoji in all bot texts, captions AND inline buttons.
Telegram needs Premium on the bot OWNER's account (Bot API 9.4). If Telegram refuses a message,
it is re-sent unchanged, so nothing is ever lost.
"""
from __future__ import annotations

import json
import logging
import re

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from . import keyboards as K
from .bot import ctx, safe_edit
from .config import cfg
from .util import esc

log = logging.getLogger(__name__)
router = Router()
STATE = {"on": False, "map": {}, "rx": None}
LINE = re.compile(r"^\s*(.+?)\s*[=:]\s*\[?\s*(\d{5,25})\s*\]?\s*$")


class PM(StatesGroup):
    add = State()
    find = State()
    rm = State()


def norm(e: str) -> str:
    return e.replace("️", "").strip()


def set_map(m: dict) -> None:
    keys = [k for k in m if k and ord(k[0]) > 127]          # skip digits / # / * keycaps
    STATE["map"] = {k: m[k] for k in keys}
    STATE["rx"] = (re.compile("(" + "|".join(re.escape(k) + "️?" for k in sorted(keys, key=len, reverse=True)) + ")")
                   if keys else None)


def parse_lines(text: str):
    """'👋 = 123456' lines -> ({emoji: id}, [bad lines])"""
    good, bad = {}, []
    for ln in (text or "").splitlines():
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        mo = LINE.match(ln)
        key = norm(mo.group(1)) if mo else ""
        if mo and key and ord(key[0]) > 127 and len(key) <= 12:
            good[key] = mo.group(2)
        else:
            bad.append(ln.strip()[:40])
    return good, bad


def apply(text):
    if not (STATE["on"] and STATE["rx"]) or not isinstance(text, str) or "<tg-emoji" in text:
        return text
    mp = STATE["map"]
    return STATE["rx"].sub(lambda mo: '<tg-emoji emoji-id="%s">%s</tg-emoji>' % (mp[norm(mo.group(0))], mo.group(0)), text)


def _button(btn):
    """Leading mapped emoji of a button -> button icon (premium emoji shown before the text)."""
    txt = getattr(btn, "text", None)
    if not isinstance(txt, str) or getattr(btn, "icon_custom_emoji_id", None):
        return btn
    mo = STATE["rx"].match(txt)
    if not mo:
        return btn
    rest = txt[mo.end():].strip()
    if not rest:
        return btn
    return btn.model_copy(update={"text": rest, "icon_custom_emoji_id": STATE["map"][norm(mo.group(0))]})


def patch_method(method) -> list:
    """Swap emoji in text / caption / media caption / inline buttons. Returns [(obj, attr, old)] to undo."""
    if not (STATE["on"] and STATE["rx"]):
        return []
    pm = getattr(method, "parse_mode", None)
    undo = []
    if not (isinstance(pm, str) and pm.upper() != "HTML"):
        for attr in ("text", "caption"):
            old = getattr(method, attr, None)
            new = apply(old)
            if isinstance(old, str) and new != old:
                try:
                    setattr(method, attr, new)
                    undo.append((method, attr, old))
                except Exception:
                    pass
        media = getattr(method, "media", None)
        cap = getattr(media, "caption", None)
        if isinstance(cap, str) and apply(cap) != cap:
            try:
                method.media = media.model_copy(update={"caption": apply(cap)})
                undo.append((method, "media", media))
            except Exception:
                pass
    rm = getattr(method, "reply_markup", None)
    rows = getattr(rm, "inline_keyboard", None)
    if rows:
        try:
            new_rows = [[_button(b) for b in row] for row in rows]
            if any(n is not o for nr, orow in zip(new_rows, rows) for n, o in zip(nr, orow)):
                method.reply_markup = rm.model_copy(update={"inline_keyboard": new_rows})
                undo.append((method, "reply_markup", rm))
        except Exception:
            pass
    return undo


def make_middleware():
    from aiogram.client.session.middlewares.base import BaseRequestMiddleware
    from aiogram.exceptions import TelegramBadRequest

    class PremiumEmoji(BaseRequestMiddleware):
        async def __call__(self, make_request, bot, method):
            undo = patch_method(method)
            if not undo:
                return await make_request(bot, method)
            try:
                return await make_request(bot, method)
            except TelegramBadRequest as e:
                log.warning("premium emoji refused by Telegram (%s) - resending plain", e)
                for obj, attr, old in undo:
                    setattr(obj, attr, old)
                return await make_request(bot, method)

    return PremiumEmoji()


async def setup(bot, db) -> None:
    """Call once at startup (after the bot is built)."""
    try:
        set_map(json.loads(await db.sget("premium_map") or "{}"))
        STATE["on"] = (await db.sget("premium_on")) == "1"
        bot.session.middleware(make_middleware())
        log.info("premium emoji: %s, %d mapped", "ON" if STATE["on"] else "off", len(STATE["map"]))
    except Exception:
        log.exception("premium emoji setup failed (continuing without it)")


async def _save(mp: dict) -> None:
    set_map(mp)
    await ctx.db.sset("premium_map", json.dumps(STATE["map"], ensure_ascii=False))


# ------------------------------------------------------------------ admin screen
def view():
    mp = STATE["map"]
    lines = [f"{e} → <code>{esc(i)}</code>" for e, i in list(mp.items())[:60]]
    more = f"\n… and {len(mp) - 60} more" if len(mp) > 60 else ""
    text = (f"💎 <b>Premium Emoji</b>\nStatus: <b>{'ON' if STATE['on'] else 'OFF'}</b> • mapped: <b>{len(mp)}</b>\n\n"
            + ("\n".join(lines) + more if lines else "<i>Nothing mapped yet. Tap ➕ Add / change.</i>")
            + "\n\n<i>Works in texts, captions and inline buttons. Needs Telegram Premium on the bot owner's account.</i>")
    kb = K.kb([K.B("➕ Add / change", "ad:pm:add", "success"), K.B("🔎 Find IDs", "ad:pm:find", "primary")],
              [K.B("🗑 Remove", "ad:pm:rm"), K.B("🧹 Clear all", "ad:pm:clr", "danger")],
              [K.B("🔴 Turn OFF" if STATE["on"] else "🟢 Turn ON", "ad:pm:tog", "danger" if STATE["on"] else "success")],
              [K.B("« Admin Panel", "ad:home")])
    return text, kb


def _back():
    return K.kb([K.B("« Premium Emoji", "ad:pm")])


def _owner(uid) -> bool:
    return uid in cfg.ADMIN_IDS


@router.message(Command("premium"))
async def cmd_premium(m: Message, state: FSMContext):
    if not _owner(m.from_user.id):
        return
    await state.clear()
    text, kb = view()
    await m.answer(text, reply_markup=kb)


@router.callback_query(F.data == "ad:pm")
async def cb_pm(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.clear()
    text, kb = view()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data == "ad:pm:add")
async def cb_add(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.set_state(PM.add)
    await safe_edit(c.message, "➕ <b>Add / change</b>\n\nSend one or more lines, <b>emoji = premium emoji ID</b>:\n\n"
                    "<code>👋 = 5918147325351436496\n✅ = 5368324170671202286</code>\n\n"
                    "The same emoji again replaces its old ID. Not sure of the IDs? Use 🔎 Find IDs.", _back())
    await c.answer()


@router.message(PM.add, F.text)
async def got_add(m: Message, state: FSMContext):
    if not _owner(m.from_user.id):
        return
    good, bad = parse_lines(m.text)
    if not good:
        return await m.answer("❌ I could not read that. Use lines like <code>👋 = 5918147325351436496</code>.", reply_markup=_back())
    await _save({**STATE["map"], **good})
    await state.clear()
    text, kb = view()
    note = f"✅ Saved <b>{len(good)}</b> emoji." + (f"\n⚠️ Skipped {len(bad)} line(s): <code>{esc(' | '.join(bad))}</code>" if bad else "")
    if not STATE["on"]:
        note += "\nTurn the feature ON to use them."
    await m.answer(note + "\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "ad:pm:find")
async def cb_find(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.set_state(PM.find)
    await safe_edit(c.message, "🔎 <b>Find IDs</b>\n\nSend me a message that contains <b>premium emoji</b> "
                    "(add them from your emoji keyboard). I will reply with their IDs, ready to paste into ➕ Add.", _back())
    await c.answer()


@router.message(PM.find)
async def got_find(m: Message, state: FSMContext):
    if not _owner(m.from_user.id):
        return
    out = []
    for e in (m.entities or []):
        if getattr(e, "type", "") == "custom_emoji" and getattr(e, "custom_emoji_id", None):
            out.append(f"{e.extract_from(m.text or '')} = {e.custom_emoji_id}")
    if not out:
        return await m.answer("❌ No premium emoji found in that message. Send premium (animated / custom) emoji.", reply_markup=_back())
    await m.answer("🔎 <b>IDs found</b> (copy, then use ➕ Add):\n\n<code>" + esc("\n".join(out)) + "</code>", reply_markup=_back())


@router.callback_query(F.data == "ad:pm:rm")
async def cb_rm(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.set_state(PM.rm)
    await safe_edit(c.message, "🗑 <b>Remove</b>\n\nSend the emoji you want to un-map, for example <code>👋 ✅</code>.", _back())
    await c.answer()


@router.message(PM.rm, F.text)
async def got_rm(m: Message, state: FSMContext):
    if not _owner(m.from_user.id):
        return
    mp, gone = dict(STATE["map"]), 0
    for k in list(mp):
        if k in norm(m.text):
            del mp[k]
            gone += 1
    if not gone:
        return await m.answer("❌ None of those emoji are mapped.", reply_markup=_back())
    await _save(mp)
    await state.clear()
    text, kb = view()
    await m.answer(f"✅ Removed <b>{gone}</b>.\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "ad:pm:clr")
async def cb_clr(c: CallbackQuery):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await safe_edit(c.message, "⚠️ Remove <b>all</b> mapped emoji?",
                    K.kb([K.B("🧹 Yes, clear all", "ad:pm:clr2", "danger"), K.B("Cancel", "ad:pm")]))
    await c.answer()


@router.callback_query(F.data == "ad:pm:clr2")
async def cb_clr2(c: CallbackQuery):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await _save({})
    text, kb = view()
    await safe_edit(c.message, text, kb)
    await c.answer("Cleared")


@router.callback_query(F.data == "ad:pm:tog")
async def cb_tog(c: CallbackQuery):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    if not STATE["on"] and not STATE["map"]:
        return await c.answer("Add some emoji first", show_alert=True)
    STATE["on"] = not STATE["on"]
    await ctx.db.sset("premium_on", "1" if STATE["on"] else "0")
    text, kb = view()
    await safe_edit(c.message, text, kb)
    await c.answer("ON" if STATE["on"] else "OFF")
