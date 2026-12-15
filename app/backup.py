"""Export / import of the bot's settings (owner only).

Moves everything you configured in the Admin Panel to another server in one file: premium emoji map, /set texts,
plans, referral rules, intervals, status feed, story bot, private API URLs ...
NOT included on purpose: API keys, Telegram api_id / api_hash, the userbot login session, users and targets.
The file still holds your private API URL, so keep it private.
"""
from __future__ import annotations

import io
import json
import logging
import time

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from . import keyboards as K
from .bot import Access, ctx, safe_edit
from .config import cfg

log = logging.getLogger(__name__)
router = Router()
router.message.middleware(Access())
router.callback_query.middleware(Access())

FORMAT = "social-monitor-settings"
SKIP_PREFIX = ("key_",)
SKIP = {"tg_api_id", "tg_api_hash", "tg_session", "feed_last", "feed_msg", "feed_log", "feed_wait", "story_bot_started", "maintenance"}


class BK(StatesGroup):
    imp = State()


def _ok_key(k: str) -> bool:
    return bool(k) and k not in SKIP and not k.startswith(SKIP_PREFIX)


async def export_settings(db) -> bytes:
    rows = await db.q("SELECT key, value FROM settings")
    data = {r["key"]: r["value"] for r in rows if _ok_key(r["key"]) and r["value"] is not None}
    return json.dumps({"format": FORMAT, "version": 1, "exported_at": int(time.time()), "settings": data},
                      ensure_ascii=False, indent=1).encode("utf8")


async def import_settings(db, raw: bytes) -> tuple[int, int]:
    """Returns (applied, skipped). Raises ValueError on a wrong file."""
    try:
        doc = json.loads(raw.decode("utf8"))
    except Exception:
        raise ValueError("This is not a valid JSON file.") from None
    if not isinstance(doc, dict) or doc.get("format") != FORMAT or not isinstance(doc.get("settings"), dict):
        raise ValueError("This is not a Social Monitor settings file.")
    applied = skipped = 0
    for k, v in doc["settings"].items():
        if isinstance(k, str) and isinstance(v, str) and _ok_key(k):
            await db.sset(k, v)
            applied += 1
        else:
            skipped += 1
    await reload_runtime(db)
    return applied, skipped


async def reload_runtime(db) -> None:
    """Make imported premium emoji / texts live without a restart."""
    from . import premium as pm
    pm.set_map(json.loads(await db.sget("premium_map") or "{}"))
    pm.STATE["on"] = (await db.sget("premium_on")) == "1"
    pm.OVERRIDES.clear()
    pm.OVERRIDES.update(json.loads(await db.sget("text_overrides") or "{}"))


def _owner(uid) -> bool:
    return uid in cfg.ADMIN_IDS


def _kb():
    return K.kb([K.B("📤 Export settings", "ad:bk:exp", "success"), K.B("📥 Import settings", "ad:bk:imp", "primary")],
                [K.B("« Admin Panel", "ad:home")])


SCREEN = ("📦 <b>Backup &amp; Restore</b>\n\n"
          "<blockquote>Export saves your premium emoji, /set texts, plans, referral rules, intervals, feed and private API URLs "
          "in one file. Import it on a new server and everything comes back as you set it.</blockquote>\n"
          "Not included: API keys, Telegram api_id/hash, userbot login, users and targets.\n"
          "<i>The file contains your private API URL. Keep it private.</i>")


@router.message(Command("backup"))
async def cmd_backup(m: Message, state: FSMContext):
    if not _owner(m.from_user.id):
        return
    await state.clear()
    await m.answer(SCREEN, reply_markup=_kb())


@router.callback_query(F.data == "ad:bk")
async def cb_bk(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.clear()
    await safe_edit(c.message, SCREEN, _kb())
    await c.answer()


@router.callback_query(F.data == "ad:bk:exp")
async def cb_exp(c: CallbackQuery):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    raw = await export_settings(ctx.db)
    n = len(json.loads(raw)["settings"])
    name = time.strftime("social_monitor_settings_%Y-%m-%d.json")
    await c.message.answer_document(BufferedInputFile(raw, filename=name), caption=f"✅ {n} settings exported. Keep this file safe.")
    await c.answer("Exported")


@router.callback_query(F.data == "ad:bk:imp")
async def cb_imp(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.set_state(BK.imp)
    await safe_edit(c.message, "📥 <b>Import settings</b>\n\nSend the exported <code>.json</code> file now.\n"
                               "<i>It overwrites the current settings listed above.</i>", K.kb([K.B("« Back", "ad:bk")]))
    await c.answer()


@router.message(BK.imp, F.document)
async def got_file(m: Message, state: FSMContext):
    if not _owner(m.from_user.id):
        return
    if (m.document.file_size or 0) > 1_000_000:
        return await m.answer("❌ File is too big for a settings file.")
    buf = io.BytesIO()
    await ctx.bot.download(m.document, destination=buf)
    try:
        applied, skipped = await import_settings(ctx.db, buf.getvalue())
    except ValueError as e:
        return await m.answer(f"❌ {e}\n\nSend the correct file or press Back.", reply_markup=K.kb([K.B("« Back", "ad:bk")]))
    await state.clear()
    await m.answer(f"✅ <b>Imported</b>: {applied} settings" + (f", {skipped} skipped" if skipped else "") + ".\n"
                   "Premium emoji and texts are live now. Open the Plans screen to check.", reply_markup=_kb())
