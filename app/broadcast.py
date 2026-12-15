"""Owner tools: startup notice ("Bot Online" block) and Broadcast (Admin Panel -> 📢 Broadcast).

Broadcast uses copy_message, so the message goes out exactly as the owner wrote it:
formatting, block quotes, premium emoji, photos and files are all kept.
"""
from __future__ import annotations

import asyncio
import logging
import time

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

try:
    from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
except ImportError:                                   # test stubs
    class TelegramForbiddenError(Exception): pass     # noqa: E701
    class TelegramRetryAfter(Exception):              # noqa: E301
        retry_after = 1

try:
    from aiogram.dispatcher.event.bases import SkipHandler
except ImportError:                                   # test stubs
    class SkipHandler(Exception): pass                # noqa: E701

from . import keyboards as K
from .bot import Access, ctx, safe_edit
from .config import cfg
from .util import esc

log = logging.getLogger(__name__)
router = Router()
router.message.middleware(Access())
router.callback_query.middleware(Access())

DELAY = 0.06                      # ~16 messages / second, well under Telegram's limit
RUNNING = {"on": False}


class BC(StatesGroup):
    msg = State()


# ------------------------------------------------------------------ startup notice
async def startup_text(db) -> str:
    brand = await db.sget("brand_name") or "SOCIAL MONITOR"
    users = await db.scalar("SELECT COUNT(*) FROM users WHERE is_allowed=1")
    watching = await db.scalar("SELECT COUNT(*) FROM targets WHERE status='active' AND paused=0")
    owner = next(iter(cfg.ADMIN_IDS), "-")
    return ("<blockquote>✓ <b>Monitor Bot Online</b>\n"
            f"•  Brand: <b>{esc(brand)}</b>\n"
            f"•  Owner: <code>{owner}</code>\n"
            f"•  Users: <b>{users}</b>\n"
            f"•  Monitoring: <b>{watching}</b></blockquote>")


async def startup_notice(bot, db) -> None:
    """Tell every owner that the bot is up. Never raises: a failed notice must not stop the bot."""
    try:
        text = await startup_text(db)
    except Exception as e:
        return log.warning("startup notice skipped: %s", e)
    for uid in cfg.ADMIN_IDS:
        try:
            await bot.send_message(uid, text)
        except Exception as e:
            log.warning("startup notice to %s failed: %s", uid, e)


# ------------------------------------------------------------------ broadcast
async def audience(db, kind: str) -> list:
    if kind == "adm":
        rows = await db.q("SELECT tg_id FROM users WHERE is_allowed=1 AND is_admin=1")
    else:
        rows = await db.q("SELECT tg_id FROM users WHERE is_allowed=1")
    return [r["tg_id"] for r in rows]


def quoted(html_text: str | None) -> str | None:
    return f"<blockquote>{html_text}</blockquote>" if html_text else None


async def send_one(bot, uid: int, src_chat: int, src_msg: int, html: str | None = None, media: bool = False, quote: bool = False) -> None:
    """Send one copy. With quote=True the text / caption goes out inside a block quote (formatting and premium emoji kept)."""
    q = quoted(html) if quote else None
    if q:
        try:
            if media:
                if len(q) <= 1024:
                    return await bot.copy_message(uid, src_chat, src_msg, caption=q, parse_mode="HTML")
            elif len(q) <= 4096:
                return await bot.send_message(uid, q, parse_mode="HTML")
        except (TelegramForbiddenError, TelegramRetryAfter):
            raise
        except Exception as e:                                    # e.g. a quote already inside the text: send it as written
            log.info("quoted copy refused (%s), sending plain", str(e)[:80])
    await bot.copy_message(uid, src_chat, src_msg)


async def deliver(bot, ids: list, src_chat: int, src_msg: int, delay: float = DELAY, html: str | None = None,
                  media: bool = False, quote: bool = False) -> dict:
    res = {"sent": 0, "blocked": 0, "failed": 0}
    for uid in ids:
        for attempt in range(3):
            try:
                await send_one(bot, uid, src_chat, src_msg, html, media, quote)
                res["sent"] += 1
            except TelegramForbiddenError:
                res["blocked"] += 1
            except TelegramRetryAfter as e:
                await asyncio.sleep(min(float(getattr(e, "retry_after", 1)), 30) + 0.5)
                continue                                              # try this user again
            except Exception as e:
                log.warning("broadcast to %s failed: %s", uid, e)
                res["failed"] += 1
            break
        else:
            res["failed"] += 1
        await asyncio.sleep(delay)
    return res


async def _run(bot, owner: int, ids: list, src_chat: int, src_msg: int, html=None, media=False, quote=False) -> None:
    t0 = time.time()
    RUNNING["on"] = True
    try:
        res = await deliver(bot, ids, src_chat, src_msg, html=html, media=media, quote=quote)
        text = (f"📢 <b>Broadcast finished</b>\n\n✅ Delivered: <b>{res['sent']}</b>\n🚫 Blocked the bot: <b>{res['blocked']}</b>\n"
                f"⚠️ Failed: <b>{res['failed']}</b>\n⏱ Time: {int(time.time() - t0)}s")
    except Exception as e:
        log.exception("broadcast crashed")
        text = f"❌ Broadcast stopped: {esc(str(e)[:150])}"
    finally:
        RUNNING["on"] = False
    try:
        await bot.send_message(owner, text)
    except Exception:
        pass


def _owner(uid) -> bool:
    return uid in cfg.ADMIN_IDS


async def _home():
    db = ctx.db
    n_all, n_adm = len(await audience(db, "all")), len(await audience(db, "adm"))
    text = ("📢 <b>Broadcast</b>\n\n<blockquote>Send one message to your users. Formatting, block quotes, premium emoji, "
            "photos and files are kept exactly as you write them.</blockquote>\nChoose who gets it:")
    return text, K.kb([K.B(f"👥 All users ({n_all})", "ad:bc:a:all", "success")],
                      [K.B(f"🛡 Admins only ({n_adm})", "ad:bc:a:adm", "primary")], [K.B("« Admin Panel", "ad:home")])


@router.message(Command("broadcast"))
async def cmd_bc(m: Message, state: FSMContext):
    if not _owner(m.from_user.id):
        return
    await state.clear()
    text, kb = await _home()
    await m.answer(text, reply_markup=kb)


@router.callback_query(F.data == "ad:bc")
async def cb_bc(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.clear()
    text, kb = await _home()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data.startswith("ad:bc:a:"))
async def cb_aud(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    kind = c.data.split(":")[3]
    await state.set_state(BC.msg)
    await state.update_data(kind=kind)
    n = len(await audience(ctx.db, kind))
    await safe_edit(c.message, f"📢 <b>Write your message</b>\n\nIt will go to <b>{n}</b> " + ("admins" if kind == "adm" else "users")
                    + ".\nSend it now (text, photo, file; formatting and premium emoji are kept).\n<i>You will see a preview before anything is sent.</i>",
                    K.kb([K.B("« Cancel", "ad:bc")]))
    await c.answer()


def _confirm_kb(kind: str, n: int, quote: bool):
    return K.kb([K.B(f"✅ Send to {n}", "ad:bc:go", "success")],
                [K.B("💬 Quote: ON" if quote else "💬 Quote: OFF", "ad:bc:q", "primary" if quote else None)],
                [K.B("✏️ Change message", f"ad:bc:a:{kind}", "primary"), K.B("✖ Cancel", "ad:bc", "danger")])


async def _preview(chat_id: int, d: dict) -> None:
    await send_one(ctx.bot, chat_id, d["chat"], d["mid"], d.get("html"), d.get("media", False), d.get("quote", True))


@router.message(BC.msg)
async def got_msg(m: Message, state: FSMContext):
    if not _owner(m.from_user.id):
        return
    if (m.text or "").startswith("/"):                       # a command leaves broadcast mode and runs normally
        await state.clear()
        raise SkipHandler
    d = await state.get_data()
    kind = d.get("kind", "all")
    n = len(await audience(ctx.db, kind))
    html = getattr(m, "html_text", None) or (esc(m.text) if m.text else None)       # text or caption, with its formatting
    await state.update_data(chat=m.chat.id, mid=m.message_id, html=html, media=m.text is None, quote=True)
    try:
        await _preview(m.chat.id, (await state.get_data()))
    except Exception as e:
        return await m.answer(f"❌ This message cannot be broadcast: {esc(str(e)[:120])}\nSend a different one.")
    await m.answer(f"👆 This is how users will see it.\n\nSend to <b>{n}</b> " + ("admins" if kind == "adm" else "users") + "?",
                   reply_markup=_confirm_kb(kind, n, True))


@router.callback_query(F.data == "ad:bc:q")
async def cb_quote(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    d = await state.get_data()
    if "mid" not in d:
        return await c.answer("Write the message first", show_alert=True)
    on = not d.get("quote", True)
    await state.update_data(quote=on)
    d["quote"] = on
    n = len(await audience(ctx.db, d.get("kind", "all")))
    try:
        await _preview(c.message.chat.id, d)
    except Exception as e:
        return await c.answer("Preview failed: " + str(e)[:80], show_alert=True)
    await safe_edit(c.message, f"👆 Preview updated. Quote is <b>{'ON' if on else 'OFF'}</b>.\n\nSend to <b>{n}</b>?", _confirm_kb(d.get("kind", "all"), n, on))
    await c.answer()


@router.callback_query(F.data == "ad:bc:go")
async def cb_go(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    d = await state.get_data()
    if "mid" not in d:
        return await c.answer("Write the message first", show_alert=True)
    if RUNNING["on"]:
        return await c.answer("A broadcast is already running", show_alert=True)
    ids = [i for i in await audience(ctx.db, d.get("kind", "all")) if i != c.from_user.id]
    await state.clear()
    asyncio.create_task(_run(ctx.bot, c.from_user.id, ids, d["chat"], d["mid"], d.get("html"), d.get("media", False), d.get("quote", True)))
    await safe_edit(c.message, f"📢 <b>Sending to {len(ids)} users…</b>\nYou will get a report when it is done. The bot keeps working meanwhile.",
                    K.kb([K.B("« Admin Panel", "ad:home")]))
    await c.answer("Started")
