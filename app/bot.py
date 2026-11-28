"""Telegram bot (aiogram 3): private access, add/watchlist/recheck/pause/remove, notifications."""
from __future__ import annotations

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
from aiogram.types import CallbackQuery, Message

from . import keyboards as K
from . import notify as N
from .config import cfg
from .db import DB
from .engine import UNSUPPORTED_NOTE, Engine, normalize_target
from .providers import Outcome
from .util import esc

log = logging.getLogger(__name__)
router = Router()


class Ctx:
    db: DB
    engine: Engine
    bot: Bot


ctx = Ctx()
_last_admin_alert: dict[str, float] = {}
_last_access_req: dict[int, float] = {}


class AddFlow(StatesGroup):
    value = State()


PROMPTS = {
    ("instagram", "account"): "Send the Instagram username\nExample: <code>eluvieon</code> or <code>@eluvieon</code>",
    ("instagram", "reel"): "Send the Instagram Reel link\n<code>https://www.instagram.com/reel/XXXXXXXX/</code>",
    ("instagram", "story"): "Send the Instagram Story <b>link</b> (must include the story ID)\n"
                            "<code>https://www.instagram.com/stories/username/3123456789012345678/</code>",
    ("facebook", "account"): "Send the Facebook profile/page URL or username",
    ("facebook", "reel"): "Send the Facebook Reel link",
    ("tiktok", "account"): "Send the TikTok username\nExample: <code>@username</code>",
    ("tiktok", "reel"): "Send the TikTok video link",
    ("telegram", "channel"): "Send the channel username or invite link\nExample: <code>@example_channel</code> or <code>t.me/+invite</code>",
}

WELCOME = (
    "👋 <b>Social Monitor</b>\n\n"
    "Monitor Instagram • Facebook • TikTok • Telegram channels.\n"
    "Receive detailed alerts with time frame as soon as a ban or removal is detected.\n\n"
    "Choose an option below:"
)

HELP = (
    "❓ <b>Help</b>\n\n"
    "• <b>Add Target</b> → Select platform + type, then send the username or link.\n"
    "• The bot re-checks 2–3 times before confirming a ban (to avoid false alerts).\n"
    "• <b>Story</b>: The link must contain the story ID. After 24 hours it becomes "
    "'Expired'. If removed earlier, you get 'Removed early'.\n"
    "• Banned accounts stay under watch — you receive a <b>Back Online</b> alert if they recover.\n"
    "• Check intervals are configured from the Admin Panel."
)


# ------------------------------------------------------------------ plumbing
async def send(chat_id: int, text: str, markup=None) -> None:
    try:
        await ctx.bot.send_message(chat_id, text, reply_markup=markup)
    except TelegramForbiddenError:
        log.info("user %s blocked the bot", chat_id)
    except Exception as e:
        log.warning("send to %s failed: %s", chat_id, e)


async def on_event(t: dict, event: str, o: Outcome | None, extra: dict) -> None:
    await send(t["owner_id"], N.build_event(t, event, o, extra),
               K.kb([K.B("📋 Open", f"t:{t['id']}", "primary")]))


async def on_admin_alert(key: str, text: str) -> None:
    if time.time() - _last_admin_alert.get(key, 0) < 3600:
        return
    _last_admin_alert[key] = time.time()
    for aid in cfg.ADMIN_IDS:
        await send(aid, text)


async def safe_edit(msg: Message, text: str, markup=None) -> None:
    try:
        await msg.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            await msg.answer(text, reply_markup=markup)


class Access(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = event.from_user
        if not u:
            return
        db = ctx.db
        row = await db.one("SELECT * FROM users WHERE tg_id=?", (u.id,))
        is_env_admin = u.id in cfg.ADMIN_IDS
        if not row:
            await db.x(
                "INSERT INTO users(tg_id,username,full_name,is_admin,is_allowed,created_at) VALUES(?,?,?,?,?,?)",
                (u.id, u.username, u.full_name, int(is_env_admin), int(is_env_admin), int(time.time()))
            )
            row = await db.one("SELECT * FROM users WHERE tg_id=?", (u.id,))
        elif is_env_admin and not (row["is_admin"] and row["is_allowed"]):
            await db.update("users", u.id, "tg_id", is_admin=1, is_allowed=1)
            row = await db.one("SELECT * FROM users WHERE tg_id=?", (u.id,))
        if row["username"] != u.username or row["full_name"] != u.full_name:
            await db.update("users", u.id, "tg_id", username=u.username, full_name=u.full_name)
        if row["is_allowed"] or row["is_admin"]:
            data["user"] = row
            return await handler(event, data)

        if isinstance(event, CallbackQuery):
            await event.answer("⛔ Access denied", show_alert=True)
            return
        await event.answer(
            f"⛔ <b>This is a private bot.</b>\n"
            f"Please send your ID to the admin: <code>{u.id}</code>\n"
            "An access request has been sent to the admin."
        )
        if time.time() - _last_access_req.get(u.id, 0) > 6 * 3600:
            _last_access_req[u.id] = time.time()
            for aid in cfg.ADMIN_IDS:
                await send(
                    aid,
                    f"🔐 <b>Access Request</b>\n{esc(u.full_name)} (@{esc(u.username)})\nID: <code>{u.id}</code>",
                    K.access_request(u.id)
                )


router.message.middleware(Access())
router.callback_query.middleware(Access())


# ------------------------------------------------------------------ menu
@router.message(CommandStart())
@router.message(Command("menu"))
async def cmd_start(m: Message, state: FSMContext, user: dict):
    await state.clear()
    await m.answer(WELCOME, reply_markup=K.main_menu(bool(user["is_admin"])))


@router.callback_query(F.data == "m:main")
async def cb_main(c: CallbackQuery, state: FSMContext, user: dict):
    await state.clear()
    await safe_edit(c.message, WELCOME, K.main_menu(bool(user["is_admin"])))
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
    await safe_edit(
        c.message,
        c.message.html_text + ("\n\n✅ <b>Allowed</b>" if ok == "1" else "\n\n⛔ <b>Rejected</b>")
    )
    if ok == "1":
        await send(int(uid), "✅ Access granted! Please press /start.")
    await c.answer("Done")


# ------------------------------------------------------------------ add flow
@router.callback_query(F.data == "add")
async def cb_add(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(c.message, "➕ <b>Add New Target</b>\n\nSelect a platform:", K.platforms())
    await c.answer()


@router.callback_query(F.data.startswith("pf:"))
async def cb_platform(c: CallbackQuery):
    p = c.data.split(":")[1]
    await safe_edit(
        c.message,
        f"{N.PLATFORM[p][0]} <b>{N.PLATFORM[p][1]}</b>\n\nWhat would you like to monitor?",
        K.types(p)
    )
    await c.answer()


@router.callback_query(F.data.startswith("ty:"))
async def cb_type(c: CallbackQuery, state: FSMContext):
    _, p, ty = c.data.split(":")
    if (p, ty) in UNSUPPORTED_NOTE:
        return await c.answer(UNSUPPORTED_NOTE[(p, ty)], show_alert=True)
    await state.set_state(AddFlow.value)
    await state.update_data(platform=p, ttype=ty)
    await safe_edit(
        c.message,
        f"🎯 <b>{N.PLATFORM[p][1]} {N.TYPE_LABEL[ty]}</b>\n\n{PROMPTS[(p, ty)]}",
        K.cancel_row()
    )
    await c.answer()


async def _create_target(uid: int, d: dict, o: Outcome | None) -> dict:
    """d: platform, ttype, norm, value, meta, status"""
    now = int(time.time())
    iv = await ctx.engine.interval_seconds(d["platform"], d["ttype"])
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
         upd.get("posts"), upd.get("snapshot"), json.dumps(d.get("meta") or {}))
    )
    return await ctx.db.one(
        "SELECT * FROM targets WHERE owner_id=? AND platform=? AND ttype=? AND norm=?",
        (uid, d["platform"], d["ttype"], d["norm"])
    )


@router.message(AddFlow.value, F.text)
async def got_value(m: Message, state: FSMContext, user: dict):
    d = await state.get_data()
    p, ty = d["platform"], d["ttype"]
    try:
        nt = normalize_target(p, ty, m.text)
    except ValueError as e:
        return await m.answer(f"❌ {esc(e)}\n\nPlease try again:", reply_markup=K.cancel_row())

    cnt = await ctx.db.scalar("SELECT COUNT(*) FROM targets WHERE owner_id=?", (m.from_user.id,))
    if not user["is_admin"] and cnt >= user["max_targets"]:
        await state.clear()
        return await m.answer(
            f"⚠️ You have reached your limit of {user['max_targets']} targets.",
            reply_markup=K.main_menu()
        )
    dup = await ctx.db.one(
        "SELECT id FROM targets WHERE owner_id=? AND platform=? AND ttype=? AND norm=?",
        (m.from_user.id, p, ty, nt["norm"])
    )
    if dup:
        await state.clear()
        return await m.answer(
            "ℹ️ This target is already in your watchlist.",
            reply_markup=K.kb([K.B("📋 Open", f"t:{dup['id']}", "primary")])
        )

    wait = await m.answer("🔎 Checking...")
    o = await ctx.engine.probe(p, ty, nt)
    base = {"platform": p, "ttype": ty, **nt}
    if o.kind == "ok":
        await state.clear()
        t = await _create_target(m.from_user.id, base, o)
        iv = (await ctx.engine.interval_seconds(p, ty)) // 60
        return await safe_edit(wait, N.build_added(t, o, iv), K.target_actions(t))

    if o.kind == "expired":
        await state.clear()
        return await safe_edit(
            wait,
            "⌛ This story has already completed its 24-hour lifetime. There is no need to monitor it.",
            K.kb([K.BACK()])
        )

    if o.kind in ("gone", "private", "inaccessible", "restricted"):
        st = ctx.engine.status_for({"ttype": ty}, o)
        base["status"] = st
        why = f"This target is currently <b>unavailable</b> ({esc(o.kind)}"
    else:
        base["status"] = "active"
        why = f"The check could not be completed ({esc(o.detail)[:100]}"
    await state.set_state(None)
    await state.update_data(pending=base)
    await safe_edit(
        wait,
        f"⚠️ {why}, source: {esc(o.source)}).\n\n"
        "Would you still like to add it to the watchlist? "
        + ("You will receive a <b>Back Online</b> alert if it becomes available again."
           if base["status"] != "active" else ""),
        K.add_anyway()
    )


@router.callback_query(F.data == "addany")
async def cb_addany(c: CallbackQuery, state: FSMContext):
    d = (await state.get_data()).get("pending")
    if not d:
        return await c.answer("Session expired — please add the target again", show_alert=True)
    await state.clear()
    t = await _create_target(c.from_user.id, d, None)
    iv = (await ctx.engine.interval_seconds(d["platform"], d["ttype"])) // 60
    await safe_edit(c.message, N.build_added(t, None, iv), K.target_actions(t))
    await c.answer("Added")


# ------------------------------------------------------------------ watchlist
async def _my_targets(user: dict) -> list[dict]:
    return await ctx.db.q("SELECT * FROM targets WHERE owner_id=? ORDER BY id DESC", (user["tg_id"],))


@router.callback_query(F.data.startswith("wl:"))
async def cb_watchlist(c: CallbackQuery, user: dict):
    page = int(c.data.split(":")[1])
    ts = await _my_targets(user)
    if not ts:
        await safe_edit(
            c.message,
            "📋 <b>Your watchlist is empty.</b>\nAdd a target to get started.",
            K.kb([K.B("➕ Add Target", "add", "success")], [K.BACK()])
        )
        return await c.answer()
    down = sum(1 for t in ts if t["status"] not in ("active",))
    text = (
        f"📋 <b>Your Watchlist</b> ({len(ts)})\n"
        f"🟢 Active: {len(ts) - down}   🔴 Down / Finished: {down}\n\n"
        "Tap a target for details:"
    )
    await safe_edit(c.message, text, K.watchlist(ts, page, 8, N.build_list_line))
    await c.answer()


async def _get_target(c: CallbackQuery, user: dict, tid: int) -> dict | None:
    t = await ctx.db.one("SELECT * FROM targets WHERE id=?", (tid,))
    if not t or (t["owner_id"] != user["tg_id"] and not user["is_admin"]):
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
    line = {
        "ok": "✅ Currently available",
        "gone": "❌ Not found (no alert until confirmed)",
        "suspect": "❓ Ambiguous result (no alert until confirmed)",
        "error": f"⚠️ Check failed: {esc(o.detail)[:80]}",
        "expired": "⌛ Story has expired"
    }.get(o.kind, o.kind)
    await safe_edit(
        c.message,
        N.build_target_detail(t2) + f"\n\n🔄 <b>Recheck:</b> {line}",
        K.target_actions(t2)
    )


@router.callback_query(F.data.startswith("hi:"))
async def cb_history(c: CallbackQuery, user: dict):
    t = await _get_target(c, user, int(c.data.split(":")[1]))
    if t:
        rows = await ctx.db.q("SELECT * FROM history WHERE target_id=? ORDER BY id DESC LIMIT 12", (t["id"],))
        await safe_edit(c.message, N.build_history(rows), K.back_to(t["id"]))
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


@router.callback_query(F.data.startswith("rm:"))
async def cb_remove(c: CallbackQuery, user: dict):
    t = await _get_target(c, user, int(c.data.split(":")[1]))
    if t:
        await safe_edit(c.message, "⚠️ Are you sure you want to remove this target from the watchlist?", K.confirm_remove(t["id"]))
        await c.answer()


@router.callback_query(F.data.startswith("rmy:"))
async def cb_remove_yes(c: CallbackQuery, user: dict):
    t = await _get_target(c, user, int(c.data.split(":")[1]))
    if t:
        await ctx.db.x("DELETE FROM history WHERE target_id=?", (t["id"],))
        await ctx.db.x("DELETE FROM targets WHERE id=?", (t["id"],))
        await safe_edit(
            c.message,
            "🗑 Target has been removed from the watchlist.",
            K.kb([K.B("📋 Watchlist", "wl:0", "primary"), K.BACK()])
        )
        await c.answer()


# ------------------------------------------------------------------ stats
@router.callback_query(F.data == "st")
async def cb_stats(c: CallbackQuery, user: dict):
    rows = await ctx.db.q("SELECT status, COUNT(*) n FROM targets WHERE owner_id=? GROUP BY status", (user["tg_id"],))
    L = ["📊 <b>Stats</b>", ""]
    L += [f"{N.STATUS_EMOJI.get(r['status'], '•')} {r['status'].replace('_', ' ').title()}: <b>{r['n']}</b>" for r in rows] or ["No targets yet."]
    if user["is_admin"]:
        px = await ctx.engine.proxies.stats()
        L += [
            "",
            "🛠 <b>System</b>",
            f"Proxies: {px['alive']} alive / {px['dead']} dead",
            f"SocialCrawl key: {'✅' if await ctx.db.sget('key_socialcrawl') else '❌'}   "
            f"HasData key: {'✅' if await ctx.db.sget('key_hasdata') else '❌'}",
            f"Userbot: {'✅ logged in' if ctx.engine.userbot.client else '❌ not logged in'}",
            f"Total targets: {await ctx.db.scalar('SELECT COUNT(*) FROM targets')} • "
            f"Users: {await ctx.db.scalar('SELECT COUNT(*) FROM users')}"
        ]
    await safe_edit(c.message, "\n".join(L), K.kb([K.BACK()]))
    await c.answer()


@router.message()
async def fallback(m: Message, user: dict):
    await m.answer("Please select an option from the menu 👇", reply_markup=K.main_menu(bool(user["is_admin"])))


# ------------------------------------------------------------------ entry
def build(db: DB, engine: Engine) -> tuple[Bot, Dispatcher]:
    bot = Bot(cfg.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    dp = Dispatcher(storage=MemoryStorage())
    ctx.db, ctx.engine, ctx.bot = db, engine, bot
    from . import bot_admin
    from . import storybot_cmd
    dp.include_router(storybot_cmd.router)
    dp.include_router(bot_admin.router)
    dp.include_router(router)
    engine.on_event = on_event
    engine.on_admin_alert = on_admin_alert
    return bot, dp
