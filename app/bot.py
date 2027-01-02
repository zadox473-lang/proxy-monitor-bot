"""Telegram bot (aiogram 3): private access, add/watchlist/recheck/pause/remove, notifications."""
from __future__ import annotations

import asyncio
import re
import html
import json
import logging
import time

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BufferedInputFile, CallbackQuery, InputMediaPhoto, Message

from . import avatars, cards
from . import keyboards as K
from . import notify as N
from .config import cfg
from .db import DB
from .engine import NEW_SERVICES, UNSUPPORTED_NOTE, Engine, normalize_target
from .providers import Outcome
from .util import esc

log = logging.getLogger(__name__)
router = Router()


class Ctx:
    db: DB
    engine: Engine
    bot: Bot
    feed = None          # set in main.py (status feed to a channel / group)


ctx = Ctx()
_last_admin_alert: dict[str, float] = {}
_last_access_req: dict[int, float] = {}


class AddFlow(StatesGroup):
    value = State()


PROMPTS = {
    ("instagram", "account"): "Send the Instagram username\nExample: <code>eluvieon</code> or <code>@eluvieon</code>",
    ("instagram", "reel"): "Send the Instagram Reel link\n<code>https://www.instagram.com/reel/XXXXXXXX/</code>",
    ("instagram", "story"): "Send the Instagram Story <b>link</b> (including the story ID)\n"
                            "<code>https://www.instagram.com/stories/username/3123456789012345678/</code>",
    ("facebook", "account"): "Send the Facebook profile/page URL or username",
    ("facebook", "reel"): "Send the Facebook Reel link",
    ("tiktok", "account"): "Send the TikTok username\nExample: <code>@username</code>",
    ("tiktok", "reel"): "Send the TikTok video link",
    ("instagram", "verify"): "Send the Instagram username to watch its <b>blue tick</b>\n"
                             "You get an alert when it becomes verified, or when a verified account loses the tick.\n"
                             "Example: <code>eluvieon</code> or <code>@eluvieon</code>",
    ("snapchat", "account"): "Send the Snapchat username\nExample: <code>username</code>",
    ("x", "account"): "Send the X (Twitter) username or profile link\nExample: <code>@username</code>",
    ("youtube", "account"): "Send the YouTube channel handle or link\nExample: <code>@channelname</code>",
    ("github", "account"): "Send the GitHub username or profile link\nExample: <code>octocat</code>",
    ("pinterest", "account"): "Send the Pinterest username or profile link\nExample: <code>username</code>",
    ("telegram", "bot"): "Send the bot username or link\nExample: <code>@example_bot</code> or <code>t.me/example_bot</code>",
    ("telegram", "channel"): "Send the channel username or link\nExample: <code>@example_channel</code> or <code>t.me/+invite</code>",
}
WELCOME = ("👋 <b>Social Monitor</b>\n\nMonitor Instagram • Facebook • TikTok • Telegram channels.\n"
           "Get a detailed alert, including the time frame, as soon as a ban or removal occurs.\n\nChoose an option below:")
# shown only to a user who has not claimed the free trial yet (paywall ON)
WELCOME_NEW_T = ("🚀 <b>Welcome to Social Monitor</b>\n═══════════════════════\n"
               "<blockquote>Your personal watchdog for social profiles. Sit back while our system watches your accounts round the clock.</blockquote>\n"
               "🔔 <b>Instant Ban Alerts</b>\n🟢 <b>Live Recovery Notifications</b>\n"
               "<blockquote>• Instagram      • Facebook\n• TikTok            • Telegram Channels / Bots\n"
               "• Snapchat         • X (Twitter)\n• YouTube          • GitHub\n• Pinterest\n"
               "{soon}</blockquote>\n"
               "🎁 <b>Start with a 12-Hour Free Trial</b>\nTap below to activate, or open the guide.")


def build_welcome_new(active=()) -> str:
    """'coming soon' only lists the services that still have no API."""
    soon = [n for k, n in (("snapchat", "Snapchat"), ("x", "X"), ("youtube", "YouTube"),
                           ("github", "GitHub"), ("pinterest", "Pinterest")) if k not in active]
    line = ""
    if soon:
        names = ", ".join(soon[:-1]) + (" and " if len(soon) > 1 else "") + soon[-1]
        line = f"<i>{names} {'are' if len(soon) > 1 else 'is'} coming soon.</i>"
    return WELCOME_NEW_T.replace("\n{soon}", ("\n" + line) if line else "")


WELCOME_NEW = build_welcome_new()


async def welcome_new() -> str:
    try:
        return build_welcome_new(await ctx.engine.active_services())
    except Exception:
        return WELCOME_NEW
HELP = ("❓ <b>Help</b>\n\n"
        "• <b>Add Target</b> → choose a platform and type, then send the username or link.\n"
        "• Before confirming a ban, the bot re-checks 2-3 times to avoid false alerts.\n"
        "• <b>Story</b>: the link must include the story ID. \"Expired\" is shown once 24h have elapsed; "
        "\"Removed early\" if it disappears sooner.\n"
        "• Banned accounts stay under watch — you will receive a <b>Back Online</b> alert if they return.\n"
        "• Check intervals are configured in the admin panel.")


# ------------------------------------------------------------------ plumbing
async def send(chat_id: int, text: str, markup=None) -> None:
    try:
        await ctx.bot.send_message(chat_id, text, reply_markup=markup)
    except TelegramForbiddenError:
        log.info("user %s blocked the bot", chat_id)
    except Exception as e:
        log.warning("send to %s failed: %s", chat_id, e)


async def _viewer(uid: int) -> tuple[str, bool]:
    """(name of the user who watches the target, hide technical details?). Only admins see sources / intervals."""
    u = await ctx.db.one("SELECT full_name, username, is_admin FROM users WHERE tg_id=?", (uid,))
    name = (u or {}).get("full_name") or (("@" + u["username"]) if u and u.get("username") else str(uid))
    staff = bool(u and u["is_admin"]) or uid in cfg.ADMIN_IDS
    return str(name), not staff


async def send_card(chat_id: int, t: dict, event: str, o, extra: dict | None, text: str, markup,
                    interval_min: int | None = None) -> bool:
    """Premium image card + caption. Falls back to plain text if rendering fails."""
    try:
        png = await asyncio.to_thread(cards.card_for_event, t, event, o, extra, avatars.load(t["id"]), interval_min)
        short = len(text) <= 1000
        await ctx.bot.send_photo(chat_id, BufferedInputFile(png, "card.png"),
                                 caption=text if short else None, reply_markup=markup if short else None)
        if not short:
            await send(chat_id, text, markup)
        return True
    except Exception as e:
        log.warning("card failed (%s) — text fallback", e)
        await send(chat_id, text, markup)
        return False


async def on_event(t: dict, event: str, o: Outcome | None, extra: dict) -> None:
    try:
        no_unban = bool(json.loads(t.get("meta") or "{}").get("no_unban"))
    except Exception:
        no_unban = False
    if event == "back_online" and no_unban:                 # the user switched the unban alert off for this target
        return
    mk = K.down_actions(t) if event == "down" else K.kb([K.B("📋 Open", f"t:{t['id']}", "primary")])
    by, hide = await _viewer(t["owner_id"])
    extra = {**(extra or {}), "_by": by, "_hide": hide}          # card + text: "Removed by <name>", no source / interval for users
    await send_card(t["owner_id"], t, event, o, extra, N.build_event(t, event, o, extra), mk)


async def on_admin_alert(key: str, text: str) -> None:
    if time.time() - _last_admin_alert.get(key, 0) < 3600:
        return
    _last_admin_alert[key] = time.time()
    for aid in cfg.ADMIN_IDS:
        await send(aid, text)


_TAG = re.compile(r"<[^>]+>")


def _section_of(text: str) -> tuple[str, str, str]:
    """(title, subtitle, accent) for the header card of a screen, taken from its text."""
    lines = [html.unescape(_TAG.sub("", ln)).strip() for ln in text.split("\n")]
    lines = [ln for ln in lines if ln]
    first = lines[0] if lines else "Social Monitor"
    sub = lines[1] if len(lines) > 1 else ""
    accent = "blue"
    if first[:1] in "➕✅":
        accent = "green"
    elif first[:2] in ("🛠", "⚙️", "⏱", "🔑", "🌐", "🤖", "🔌", "🎞", "👥", "🕒", "📤", "📡") or first[:1] in "🛠⚙⏱🔑🌐🤖🔌🎞👥🕒📤📡":
        accent = "purple"
    elif first[:1] in "⚠🗑❌":
        accent = "red"
    return first, sub[:90], accent


_SEC_FID: dict = {}      # screen header card -> Telegram file_id (edit without re-rendering / re-uploading)
_SEC_PNG: dict = {}
_AVATAR: dict = {}       # user id -> (time, profile photo bytes)


async def safe_edit(msg: Message, text: str, markup=None) -> None:
    """Edit the current screen IN PLACE. Card messages stay cards: image + caption are swapped together,
    so a button press never produces a new message below."""
    try:
        if getattr(msg, "photo", None):
            if len(_TAG.sub("", text)) <= 980:
                title, sub, accent = _section_of(text)
                key = (title, sub, accent)
                fid = _SEC_FID.get(key)
                if fid:                                           # seen before: reuse the uploaded image (fast path)
                    try:
                        await msg.edit_media(InputMediaPhoto(media=fid, caption=text, parse_mode="HTML"), reply_markup=markup)
                        return
                    except TelegramBadRequest as e:
                        if "not modified" in str(e).lower():
                            return
                        _SEC_FID.pop(key, None)                   # stale id -> render + upload again
                png = _SEC_PNG.get(key)
                if png is None:
                    png = await asyncio.to_thread(cards.section_card, title, sub, accent)
                    if len(_SEC_PNG) > 150:
                        _SEC_PNG.clear()
                    _SEC_PNG[key] = png
                res = await msg.edit_media(InputMediaPhoto(media=BufferedInputFile(png, "card.png"), caption=text, parse_mode="HTML"),
                                           reply_markup=markup)
                try:
                    if len(_SEC_FID) > 300:
                        _SEC_FID.clear()
                    _SEC_FID[key] = res.photo[-1].file_id
                except Exception:
                    pass
                return
            try:                                                  # too long for a caption -> plain text screen
                await msg.delete()
            except Exception:
                pass
            await msg.answer(text, reply_markup=markup)
            return
        await msg.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            await msg.answer(text, reply_markup=markup)


MAINT_TEXT = ("🛠 <b>Under Maintenance</b>\n"
              "<blockquote>The bot is being updated right now.\nPlease try again a little later.</blockquote>")
_MAINT_PNG: dict = {}


async def _maintenance_notice(event) -> None:
    """Card + block-quoted text for normal users while maintenance mode is ON."""
    if isinstance(event, CallbackQuery):
        return await event.answer("🛠 Under maintenance - please try again later", show_alert=True)
    try:
        if "png" not in _MAINT_PNG:
            _MAINT_PNG["png"] = await asyncio.to_thread(cards.section_card, "Maintenance", "We will be back shortly", "amber")
        await event.answer_photo(BufferedInputFile(_MAINT_PNG["png"], filename="maintenance.png"), caption=MAINT_TEXT)
    except Exception as e:
        log.warning("maintenance card failed (%s) - text fallback", e)
        await event.answer(MAINT_TEXT)


class Access(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = event.from_user
        if not u:
            return
        db = ctx.db
        row = await db.one("SELECT * FROM users WHERE tg_id=?", (u.id,))
        is_env_admin = u.id in cfg.ADMIN_IDS
        if not row:
            await db.x("INSERT INTO users(tg_id,username,full_name,is_admin,is_allowed,created_at) VALUES(?,?,?,?,?,?)",
                       (u.id, u.username, u.full_name, int(is_env_admin), int(is_env_admin or await db.sget("open_mode") == "1" or await db.sget("paywall_on") == "1"), int(time.time())))
            row = await db.one("SELECT * FROM users WHERE tg_id=?", (u.id,))
        elif is_env_admin and not (row["is_admin"] and row["is_allowed"]):
            await db.update("users", u.id, "tg_id", is_admin=1, is_allowed=1)
            row = await db.one("SELECT * FROM users WHERE tg_id=?", (u.id,))
        if row["username"] != u.username or row["full_name"] != u.full_name:
            await db.update("users", u.id, "tg_id", username=u.username, full_name=u.full_name)
        if row["is_allowed"] and not row["is_admin"] and await db.sget("maintenance") == "1":
            await _maintenance_notice(event)
            return
        if row["is_allowed"] or row["is_admin"]:
            data["user"] = row
            if row["is_admin"] or is_env_admin:                # tell the Admin Activity log who is acting
                from .db import ACTOR
                ACTOR.set((u.id, (row["full_name"] or "Admin") + (f" (@{row['username']})" if row["username"] else "") + f" · ID {u.id}"))
            if row["is_admin"] and not is_env_admin:                # features the owner switched off for this admin
                from . import perms
                if await perms.deny(event, u.id):
                    return
            if not (row["is_admin"] or is_env_admin):          # Force Join: owner and admins are never blocked
                from . import forcejoin
                if await forcejoin.guard(event, u.id):
                    return
            return await handler(event, data)

        if isinstance(event, CallbackQuery):
            await event.answer("⛔ Access denied", show_alert=True)
            return
        await event.answer(f"⛔ <b>This is a private bot.</b>\nSend your ID to the admin: <code>{u.id}</code>\n"
                           "An access request has been sent to the admin.", reply_markup=K.kb([K.B("💬 Contact Admin @revulet", url="https://t.me/revulet", style="primary")]))
        if time.time() - _last_access_req.get(u.id, 0) > 6 * 3600:
            _last_access_req[u.id] = time.time()
            for aid in cfg.ADMIN_IDS:
                await send(aid, f"🔐 <b>Access request</b>\n{esc(u.full_name)} (@{esc(u.username)})\nID: <code>{u.id}</code>",
                           K.access_request(u.id))


router.message.middleware(Access())
router.callback_query.middleware(Access())


# ------------------------------------------------------------------ menu
async def welcome_png(user: dict, tg_user) -> bytes:
    if True:
        from . import plans as _pl
        tiles = await _pl.welcome_tiles(ctx.db, user, tg_user.id)
        photo = None
        _hit = _AVATAR.get(tg_user.id)
        if _hit and time.time() - _hit[0] < 1800:                 # profile photo cached for 30 min (saves 2 Telegram calls per click)
            photo = _hit[1]
        else:
            try:
                ph = await ctx.bot.get_user_profile_photos(tg_user.id, limit=1)
                if ph.total_count:
                    import io
                    buf = io.BytesIO()
                    await ctx.bot.download(ph.photos[0][0], destination=buf)
                    photo = buf.getvalue()
                if len(_AVATAR) > 500:
                    _AVATAR.clear()
                _AVATAR[tg_user.id] = (time.time(), photo)
            except Exception:
                pass
        from . import trial as _tr
        _st = await _tr.state(ctx.db, user)
        banner = await _tr.banner(ctx.db, _st) if _st["kind"] == "new" else None             # everybody else keeps the usual card
        return await asyncio.to_thread(cards.profile_card, tg_user.full_name, tg_user.id,
                                       ("OWNER" if tg_user.id in cfg.ADMIN_IDS else "ADMIN") if user["is_admin"] else "USER", tiles, "ONLINE", photo,
                                       username=tg_user.username, banner=banner)


@router.message(CommandStart())
@router.message(Command("menu"))
async def cmd_start(m: Message, state: FSMContext, user: dict):
    await state.clear()
    from . import trial as _tr
    kb = await _tr.welcome_kb(ctx.db, user)
    wtxt = await welcome_new() if (await _tr.state(ctx.db, user))["kind"] == "new" else WELCOME
    try:
        png = await welcome_png(user, m.from_user)
        await m.answer_photo(BufferedInputFile(png, "card.png"), caption=wtxt, reply_markup=kb)
    except Exception as e:
        log.warning("welcome card failed (%s)", e)
        await m.answer(wtxt, reply_markup=kb)


@router.callback_query(F.data == "m:main")
async def cb_main(c: CallbackQuery, state: FSMContext, user: dict):
    await state.clear()
    from . import trial as _tr
    kb = await _tr.welcome_kb(ctx.db, user)
    wtxt = await welcome_new() if (await _tr.state(ctx.db, user))["kind"] == "new" else WELCOME
    try:
        if getattr(c.message, "photo", None):
            png = await welcome_png(user, c.from_user)
            await c.message.edit_media(InputMediaPhoto(media=BufferedInputFile(png, "card.png"), caption=wtxt, parse_mode="HTML"),
                                       reply_markup=kb)
        else:
            png = await welcome_png(user, c.from_user)
            await c.message.answer_photo(BufferedInputFile(png, "card.png"), caption=wtxt, reply_markup=kb)
            try:
                await c.message.delete()
            except Exception:
                pass
    except Exception as e:
        if "not modified" not in str(e).lower():
            await safe_edit(c.message, wtxt, kb)
    await c.answer()


@router.callback_query(F.data == "help")
async def cb_help(c: CallbackQuery):
    await safe_edit(c.message, HELP, K.kb([K.BACK()]))
    await c.answer()


@router.callback_query(F.data.startswith("acc:"))
async def cb_access(c: CallbackQuery, user: dict):
    if not user["is_admin"]:
        return await c.answer("Admin only", show_alert=True)
    _, uid, ok = c.data.split(":")
    await ctx.db.update("users", int(uid), "tg_id", is_allowed=int(ok))
    await safe_edit(c.message, c.message.html_text + ("\n\n✅ <b>Allowed</b>" if ok == "1" else "\n\n⛔ <b>Rejected</b>"))
    if ok == "1":
        await send(int(uid), "✅ Access granted! Press /start to begin.")
    await c.answer("Done")


# ------------------------------------------------------------------ add flow
@router.callback_query(F.data == "add")
async def cb_add(c: CallbackQuery, state: FSMContext, user: dict):
    await state.clear()
    from . import trial as _tr
    _st = await _tr.state(ctx.db, user)
    if _st["kind"] not in _tr.OPEN:
        text, kb = await _tr.locked_screen(ctx.db, _st)
        await safe_edit(c.message, text, kb)
        return await c.answer("🔒 Locked", show_alert=False)
    await safe_edit(c.message, "➕ <b>Add New Target</b>\n\nSelect a platform:", K.platforms(await ctx.engine.active_services()))
    await c.answer()


@router.callback_query(F.data.startswith("pf:"))
async def cb_platform(c: CallbackQuery, state: FSMContext):
    p = c.data.split(":")[1]
    if p in NEW_SERVICES:                                   # new service: live only while an API is set
        if p not in await ctx.engine.active_services():
            return await c.answer(f"🚧 {N.PLATFORM[p][1]} monitoring is coming soon!", show_alert=True)
        await state.set_state(AddFlow.value)
        await state.update_data(platform=p, ttype="account")
        await safe_edit(c.message, f"🎯 <b>{N.PLATFORM[p][1]} Account</b>\n\n{PROMPTS[(p, 'account')]}", K.cancel_row())
        return await c.answer()
    await safe_edit(c.message, f"{N.PLATFORM[p][0]} <b>{N.PLATFORM[p][1]}</b>\n\nWhat would you like to monitor?", K.types(p))
    await c.answer()


@router.callback_query(F.data.startswith("soon:"))
async def cb_soon(c: CallbackQuery):
    p = c.data.split(":", 1)[1]
    name = K.SOON.get(p, ("", "This platform"))[1]
    if p in await ctx.engine.active_services():
        return await c.answer(f"✅ {name} is live now. Tap Add Target again.", show_alert=True)
    await c.answer(f"🚧 {name} monitoring is coming soon!", show_alert=True)


@router.callback_query(F.data.startswith("ty:"))
async def cb_type(c: CallbackQuery, state: FSMContext):
    _, p, ty = c.data.split(":")
    if (p, ty) in UNSUPPORTED_NOTE:
        return await c.answer(UNSUPPORTED_NOTE[(p, ty)], show_alert=True)
    await state.set_state(AddFlow.value)
    await state.update_data(platform=p, ttype=ty)
    await safe_edit(c.message, f"🎯 <b>{N.PLATFORM[p][1]} {N.TYPE_LABEL[ty]}</b>\n\n{PROMPTS[(p, ty)]}", K.cancel_row())
    await c.answer()


async def _create_target(uid: int, d: dict, o: Outcome | None) -> dict:
    """d: platform, ttype, norm, value, meta, status"""
    now = int(time.time())
    iv = await ctx.engine.interval_seconds(d["platform"], d["ttype"], uid)
    upd: dict = {}
    t_stub = {"snapshot": None}
    if o and o.kind == "ok":
        Engine._snapshot(t_stub, o, upd)
    status = d.get("status", "active")
    await ctx.db.x(
        "INSERT INTO targets(owner_id,platform,ttype,value,norm,display_name,status,added_at,next_check_at,"
        "status_changed_at,followers,following,posts,snapshot,meta) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (uid, d["platform"], d["ttype"], d["value"], d["norm"], upd.get("display_name"), status, now,
         now + iv, now if status != "active" else None, upd.get("followers"), upd.get("following"),
         upd.get("posts"), upd.get("snapshot"), json.dumps(d.get("meta") or {})))
    return await ctx.db.one("SELECT * FROM targets WHERE owner_id=? AND platform=? AND ttype=? AND norm=?",
                            (uid, d["platform"], d["ttype"], d["norm"]))


@router.message(AddFlow.value, F.text)
async def got_value(m: Message, state: FSMContext, user: dict):
    d = await state.get_data()
    p, ty = d["platform"], d["ttype"]
    try:
        nt = normalize_target(p, ty, m.text)
    except ValueError as e:
        return await m.answer(f"❌ {esc(e)}\n\nPlease try again:", reply_markup=K.cancel_row())

    cnt = await ctx.db.scalar("SELECT COUNT(*) FROM targets WHERE owner_id=?", (m.from_user.id,))
    from . import trial as _tr
    if not await _tr.can_add(ctx.db, user):
        await state.clear()
        return await m.answer("🔒 Add Target is locked. Buy a plan or ask the admin for access.", reply_markup=K.main_menu())
    from . import plans as _pl
    _lim = await _pl.limit_for(ctx.db, m.from_user.id, bool(user["is_admin"]), user["max_targets"])
    if _lim is not None and cnt >= _lim:
        await state.clear()
        return await m.answer(f"⚠️ You have reached your limit ({_lim} targets).", reply_markup=K.main_menu())
    dup = await ctx.db.one("SELECT id FROM targets WHERE owner_id=? AND platform=? AND ttype=? AND norm=?",
                           (m.from_user.id, p, ty, nt["norm"]))
    if dup:
        await state.clear()
        return await m.answer("ℹ️ This target is already in your watchlist.", reply_markup=K.kb([K.B("📋 Open", f"t:{dup['id']}", "primary")]))

    wait = await m.answer("🔎 Checking...")
    o = await ctx.engine.probe(p, ty, nt)
    base = {"platform": p, "ttype": ty, **nt}
    if o.kind == "ok" and ty == "account" and p in ASK_FIRST:
        await state.set_state(None)                                        # profile found: ask before monitoring
        await state.update_data(pending_ok={"base": base, "source": o.source, "data": o.data})
        return await safe_edit(wait, _found_text(nt, o), K.kb([K.B("✅ Yes, start monitoring", "aok:y", "success")], [K.B("❌ No", "aok:n", "danger")]))
    if o.kind == "ok":
        await state.clear()
        t = await _create_target(m.from_user.id, base, o)
        iv = (await ctx.engine.interval_seconds(p, ty, m.from_user.id)) // 60
        prof = await ctx.engine.fetch_profile(nt["meta"]["handle"]) if ty == "story" else None
        info = prof if (prof is not None and prof.kind == "ok") else o
        if (info.data or {}).get("avatar"):
            await avatars.save(t["id"], info.data["avatar"])
        if ty == "story" and info is prof:                      # keep full name for later cards
            await ctx.db.update("targets", t["id"], display_name=(prof.data.get("full_name") or None),
                                snapshot=json.dumps({k: v for k, v in prof.data.items() if v is not None and k != "bio"}))
            t = await ctx.db.one("SELECT * FROM targets WHERE id=?", (t["id"],))
        try:
            await wait.delete()
        except Exception:
            pass
        _by, hide = await _viewer(m.chat.id)
        return await send_card(m.chat.id, t, "added", info, {"_hide": hide}, N.build_added(t, o, iv, prof, hide=hide),
                               K.target_actions(t), interval_min=None if hide else iv)

    if o.kind == "expired":
        await state.clear()
        return await safe_edit(wait, "⌛ This story has already completed its 24 hours and can no longer be monitored.", K.kb([K.BACK()]))

    _by, hide_src = await _viewer(m.chat.id)
    if o.kind in ("gone", "private", "inaccessible", "restricted"):
        st = ctx.engine.status_for({"ttype": ty}, o)
        base["status"] = st
        why = f"This target is currently <b>unavailable</b> ({esc(o.kind)}"
    else:
        base["status"] = "active"
        why = f"The check could not be completed ({'temporary problem' if hide_src else esc(o.detail)[:100]}"
    await state.set_state(None)
    await state.update_data(pending=base)
    if base["status"] != "active" and ty == "account" and p in ASK_FIRST:           # no details: offer unban monitoring
        return await safe_edit(wait, f"🔍 <b>No details found</b> for <b>{esc(nt['display'])}</b>\n\n"
                               "<blockquote>The profile is not available right now (banned, removed or not found).</blockquote>\n"
                               "Do you want me to <b>monitor it for unban</b>?\nYou will get an alert the moment it is back online.",
                               K.kb([K.B("✅ Yes, monitor unban", "addany", "success")], [K.B("❌ No", "m:main", "danger")]))
    await safe_edit(wait, f"⚠️ {why}{'' if hide_src else ', source: ' + esc(o.source)}).\n\nAdd it to your watchlist anyway? "
                    + ("You will receive a <b>Back Online</b> alert when it returns." if base["status"] != "active" else ""), K.add_anyway())


ASK_FIRST = {"instagram", "facebook"}          # accounts here are confirmed with the user before monitoring starts


def _found_text(nt: dict, o: Outcome) -> str:
    d = o.data or {}
    n = lambda v: f"{v:,}" if isinstance(v, int) else "—"                       # noqa: E731
    L = [f"👤 {esc(nt['display'])}"]
    if d.get("full_name"):
        L.append(f"📝 {esc(d['full_name'])}")
    L.append(f"👥 {n(d.get('followers'))} followers • {n(d.get('following'))} following • {n(d.get('posts'))} posts")
    if d.get("private") is not None:
        L.append("🔒 Private: " + ("Yes" if d["private"] else "No"))
    return ("✅ <b>Profile found</b>\n<blockquote>" + "\n".join(L) + "</blockquote>\n\n"
            "Do you want me to <b>monitor this account for a ban</b>?\nYou will get a detailed alert as soon as it is banned or removed.")


@router.callback_query(F.data == "aok:y")
async def cb_add_ok(c: CallbackQuery, state: FSMContext, user: dict):
    d = (await state.get_data()).get("pending_ok")
    if not d:
        return await c.answer("Session expired — please start again with Add", show_alert=True)
    await state.clear()
    base, o = d["base"], Outcome("ok", d["source"], d["data"])
    t = await _create_target(c.from_user.id, base, o)
    iv = (await ctx.engine.interval_seconds(base["platform"], base["ttype"], c.from_user.id)) // 60
    if (o.data or {}).get("avatar"):
        await avatars.save(t["id"], o.data["avatar"])
    try:
        await c.message.delete()
    except Exception:
        pass
    await c.answer("Monitoring started")
    _by, hide = await _viewer(c.message.chat.id)
    return await send_card(c.message.chat.id, t, "added", o, {"_hide": hide}, N.build_added(t, o, iv, None, hide=hide),
                           K.target_actions(t), interval_min=None if hide else iv)


@router.callback_query(F.data == "aok:n")
async def cb_add_no(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(c.message, "✖ Cancelled. Nothing was added.", K.kb([K.BACK()]))
    await c.answer()


@router.callback_query(F.data == "addany")
async def cb_addany(c: CallbackQuery, state: FSMContext):
    d = (await state.get_data()).get("pending")
    if not d:
        return await c.answer("Session expired — please start again with Add", show_alert=True)
    await state.clear()
    t = await _create_target(c.from_user.id, d, None)
    iv = (await ctx.engine.interval_seconds(d["platform"], d["ttype"], c.from_user.id)) // 60
    _by, hide = await _viewer(c.from_user.id)
    await safe_edit(c.message, N.build_added(t, None, iv, hide=hide), K.target_actions(t))
    await c.answer("Added")


# ------------------------------------------------------------------ watchlist
async def _my_targets(user: dict) -> list[dict]:
    return await ctx.db.q("SELECT * FROM targets WHERE owner_id=? ORDER BY id DESC", (user["tg_id"],))


@router.callback_query(F.data.startswith("wl:"))
async def cb_watchlist(c: CallbackQuery, user: dict):
    page = int(c.data.split(":")[1])
    ts = await _my_targets(user)
    if not ts:
        await safe_edit(c.message, "📋 <b>Your watchlist is empty.</b>\nAdd a target to get started.", K.kb([K.B("➕ Add Target", "add", "success")], [K.BACK()]))
        return await c.answer()
    down = sum(1 for t in ts if t["status"] not in ("active",))
    text = (f"📋 <b>Your Watchlist</b> ({len(ts)})\n🟢 active: {len(ts) - down}   🔴 down/finished: {down}\n\n"
            "Tap a target for details:")
    await safe_edit(c.message, text, K.watchlist(ts, page, 8, N.build_list_line))
    await c.answer()


async def _get_target(c: CallbackQuery, user: dict, tid: int) -> dict | None:
    t = await ctx.db.one("SELECT * FROM targets WHERE id=?", (tid,))
    if t and t["owner_id"] != user["tg_id"]:
        from .perms import sees_all
        if not (user["is_admin"] and await sees_all(ctx.db, user["tg_id"])):
            t = None
    if not t:
        await c.answer("Target not found", show_alert=True)
        return None
    return t


@router.callback_query(F.data.startswith("t:"))
async def cb_target(c: CallbackQuery, user: dict):
    t = await _get_target(c, user, int(c.data.split(":")[1]))
    if t:
        await safe_edit(c.message, N.build_target_detail(t), K.target_actions(t))
        await c.answer()


@router.callback_query(F.data.startswith("rc:"))
async def cb_recheck(c: CallbackQuery, user: dict):
    t = await _get_target(c, user, int(c.data.split(":")[1]))
    if not t:
        return
    await c.answer("🔄 Checking...")
    res = await ctx.engine.process(t["id"])
    t2 = res["target"]
    o = res["outcome"]
    line = {"ok": "✅ Currently available", "gone": "❌ Not found (no alert until confirmed)",
            "suspect": "❓ Ambiguous result (no alert until confirmed)", "error": f"⚠️ Check failed: {esc(o.detail)[:80] if user['is_admin'] else 'temporary problem, will retry'}",
            "expired": "⌛ Story expired"}.get(o.kind, o.kind)
    await safe_edit(c.message, N.build_target_detail(t2) + f"\n\n🔄 <b>Recheck:</b> {line}", K.target_actions(t2))


@router.callback_query(F.data.startswith("hi:"))
async def cb_history(c: CallbackQuery, user: dict):
    t = await _get_target(c, user, int(c.data.split(":")[1]))
    if t:
        rows = await ctx.db.q("SELECT * FROM history WHERE target_id=? ORDER BY id DESC LIMIT 12", (t["id"],))
        await safe_edit(c.message, N.build_history(rows, hide=not user["is_admin"]), K.back_to(t["id"]))
        await c.answer()


@router.callback_query(F.data.startswith("pa:"))
async def cb_pause(c: CallbackQuery, user: dict):
    t = await _get_target(c, user, int(c.data.split(":")[1]))
    if not t:
        return
    new = 0 if t["paused"] else 1
    await ctx.db.update("targets", t["id"], paused=new, next_check_at=int(time.time()))
    t["paused"] = new
    await safe_edit(c.message, N.build_target_detail(t), K.target_actions(t))
    await c.answer("Paused" if new else "Resumed")


@router.callback_query(F.data.startswith("ua:"))
async def cb_unban_alert(c: CallbackQuery, user: dict):
    _, tid, where = c.data.split(":")
    t = await _get_target(c, user, int(tid))
    if not t:
        return
    try:
        meta = json.loads(t.get("meta") or "{}")
    except Exception:
        meta = {}
    meta["no_unban"] = not meta.get("no_unban")
    await ctx.db.update("targets", t["id"], meta=json.dumps(meta))
    t["meta"] = json.dumps(meta)
    try:
        await c.message.edit_reply_markup(reply_markup=K.down_actions(t) if where == "d" else K.target_actions(t))
    except Exception:
        pass
    await c.answer("🔕 Unban alert OFF" if meta["no_unban"] else "🔔 Unban alert ON")


@router.callback_query(F.data.startswith("rm:"))
async def cb_remove(c: CallbackQuery, user: dict):
    t = await _get_target(c, user, int(c.data.split(":")[1]))
    if t:
        await safe_edit(c.message, "⚠️ Remove this target from your watchlist?", K.confirm_remove(t["id"]))
        await c.answer()


@router.callback_query(F.data.startswith("rmy:"))
async def cb_remove_yes(c: CallbackQuery, user: dict):
    t = await _get_target(c, user, int(c.data.split(":")[1]))
    if t:
        await ctx.db.x("DELETE FROM history WHERE target_id=?", (t["id"],))
        await ctx.db.x("DELETE FROM targets WHERE id=?", (t["id"],))
        await safe_edit(c.message, "🗑 Removed from your watchlist.", K.kb([K.B("📋 Watchlist", "wl:0", "primary"), K.BACK()]))
        await c.answer()


# ------------------------------------------------------------------ stats
@router.callback_query(F.data == "st")
async def cb_stats(c: CallbackQuery, user: dict):
    rows = await ctx.db.q("SELECT status, COUNT(*) n FROM targets WHERE owner_id=? GROUP BY status", (user["tg_id"],))
    L = ["📊 <b>Stats</b>", ""]
    L += [f"{N.STATUS_EMOJI.get(r['status'], '•')} {r['status'].replace('_', ' ').title()}: <b>{r['n']}</b>" for r in rows] or ["No targets."]
    if user["is_admin"]:
        px = await ctx.engine.proxies.stats()
        L += ["", "🛠 <b>System</b>",
              f"Proxies: {px['alive']} alive / {px['dead']} dead",
              f"SocialCrawl key: {'✅' if await ctx.db.sget('key_socialcrawl') else '❌'}   HasData key: {'✅' if await ctx.db.sget('key_hasdata') else '❌'}",
              f"Userbot: {'✅ logged in' if ctx.engine.userbot.client else '❌ not logged in'}",
              f"Total targets: {await ctx.db.scalar('SELECT COUNT(*) FROM targets')} • Users: {await ctx.db.scalar('SELECT COUNT(*) FROM users')}"]
    await safe_edit(c.message, "\n".join(L), K.kb([K.BACK()]))
    await c.answer()


@router.message()
async def fallback(m: Message, user: dict):
    await m.answer("Choose an option from the menu 👇", reply_markup=K.main_menu(bool(user["is_admin"])))


# ------------------------------------------------------------------ entry
def build(db: DB, engine: Engine) -> tuple[Bot, Dispatcher]:
    bot = Bot(cfg.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    dp = Dispatcher(storage=MemoryStorage())
    ctx.db, ctx.engine, ctx.bot = db, engine, bot
    from . import bot_admin          # lazy: bot_admin imports this module
    from . import feed as feed_mod
    from . import storybot_cmd
    dp.include_router(feed_mod.cmd_router)
    dp.include_router(storybot_cmd.router)
    from . import premium as premium_mod
    dp.include_router(premium_mod.router)
    from . import plans as plans_mod
    dp.include_router(plans_mod.router)
    from . import backup as backup_mod
    dp.include_router(backup_mod.router)
    from . import trial as trial_mod
    dp.include_router(trial_mod.router)
    from . import broadcast as broadcast_mod
    dp.include_router(broadcast_mod.router)
    from . import testalert as testalert_mod
    dp.include_router(testalert_mod.router)
    from . import forcejoin as forcejoin_mod
    dp.include_router(forcejoin_mod.router)
    from . import perms as perms_mod, usercustom as usercustom_mod
    dp.include_router(perms_mod.router)
    dp.include_router(usercustom_mod.router)
    from . import profilebot as profilebot_mod
    dp.include_router(profilebot_mod.router)
    from . import pipeline as pipeline_mod
    dp.include_router(pipeline_mod.router)
    from . import history as history_mod
    dp.include_router(history_mod.router)
    from . import user360 as user360_mod
    dp.include_router(user360_mod.router)
    from . import audit as audit_mod
    dp.include_router(audit_mod.router)
    dp.include_router(feed_mod.router)
    from . import killswitch as killswitch_mod
    dp.include_router(killswitch_mod.router)
    dp.include_router(bot_admin.router)   # must come first (main router has a catch-all)
    dp.include_router(router)
    engine.on_event = on_event
    engine.on_admin_alert = on_admin_alert
    return bot, dp
