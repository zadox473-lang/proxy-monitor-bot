"""Export / import of the bot's settings (owner only).

Moves everything you configured in the Admin Panel to another server in one file: premium emoji map, /set texts,
plans, referral rules, intervals, status feed, story bot, private API URLs ...
NOT included on purpose: API keys, Telegram api_id / api_hash, the userbot login session.
The file still holds your private API URL, so keep it private.

Second file type: "Users & data" - every user, their targets with the original "added" / status times, alert history,
plans, trials, referrals and personal limits. Gzip-compressed JSON; import merges into the current database
(nothing is wiped, existing targets are not duplicated), so it can be restored on a brand-new server.
"""
from __future__ import annotations

import asyncio
import gzip
import io
import json
import logging
import time
import zlib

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
SKIP = {"tg_api_id", "tg_api_hash", "tg_session", "feed_last", "feed_msg", "feed_log", "feed_wait", "story_bot_started", "maintenance", "main_calls"}


class BK(StatesGroup):
    imp = State()
    uimp = State()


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


# ------------------------------------------------------------------ users & data
UFORMAT = "social-monitor-users"
USER_TABLES = ("users", "targets", "history", "events", "user_plans", "trials", "referrals", "user_custom", "admin_limits")
PK = {"users": "tg_id", "user_plans": "tg_id", "trials": "tg_id", "referrals": "referee", "user_custom": "tg_id", "admin_limits": "tg_id"}
MAX_UNPACKED = 400_000_000
TG_DOWNLOAD_LIMIT = 20 * 1024 * 1024


def _export_sync(db) -> dict:
    out = {}
    with db._lock:
        have = {r[0] for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for t in USER_TABLES:
            if t in have:
                out[t] = [dict(r) for r in db.conn.execute(f"SELECT * FROM {t}")]
    return out


async def export_users(db) -> tuple[bytes, dict]:
    tables = await asyncio.to_thread(_export_sync, db)
    counts = {t: len(v) for t, v in tables.items()}
    doc = {"format": UFORMAT, "version": 1, "exported_at": int(time.time()), "counts": counts, "tables": tables}
    return gzip.compress(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf8"), 6), counts


def _unpack(raw: bytes) -> dict:
    if raw[:2] == b"\x1f\x8b":
        d = zlib.decompressobj(31)
        try:
            raw = d.decompress(raw, MAX_UNPACKED)
        except zlib.error:
            raise ValueError("This file is damaged (cannot be unpacked).") from None
        if d.unconsumed_tail:
            raise ValueError("This file is too large to import.")
    try:
        doc = json.loads(raw.decode("utf8"))
    except Exception:
        raise ValueError("This is not a valid backup file.") from None
    if not isinstance(doc, dict) or doc.get("format") != UFORMAT or not isinstance(doc.get("tables"), dict):
        raise ValueError("This is not a Social Monitor users & data file.")
    return doc


def _clean(v):
    return v if v is None or isinstance(v, (int, float, str)) else None


def _import_sync(db, doc: dict, now: int) -> dict:
    st = {k: 0 for k in ("users_new", "users_upd", "targets_new", "targets_dup", "history", "events", "other")}
    tabs = doc["tables"]
    with db._lock:
        c = db.conn
        try:
            cols = {t: [r[1] for r in c.execute(f"PRAGMA table_info({t})")] for t in USER_TABLES}

            def pick(t, row):
                ks = [k for k in row if k in cols[t] and k != "id"]
                return ks, [_clean(row[k]) for k in ks]

            # users
            if cols["users"]:
                known = {r[0] for r in c.execute("SELECT tg_id FROM users")}
                for row in tabs.get("users") or []:
                    if not isinstance(row, dict) or not isinstance(row.get("tg_id"), int):
                        continue
                    ks, vs = pick("users", row)
                    upd = ", ".join(f"{k}=excluded.{k}" for k in ks if k != "tg_id")
                    c.execute(f"INSERT INTO users({','.join(ks)}) VALUES({','.join('?' * len(ks))}) ON CONFLICT(tg_id) DO UPDATE SET {upd}", vs)
                    st["users_upd" if row["tg_id"] in known else "users_new"] += 1
                from .config import cfg
                for uid in cfg.ADMIN_IDS:                                   # the owner can never be locked out by an import
                    c.execute("UPDATE users SET is_admin=1, is_allowed=1 WHERE tg_id=?", (uid,))
            # targets (+ history of the newly added ones only)
            idmap, fresh = {}, set()
            if cols["targets"]:
                for i, row in enumerate(tabs.get("targets") or []):
                    if not isinstance(row, dict) or not isinstance(row.get("id"), int):
                        continue
                    ex = c.execute("SELECT id FROM targets WHERE owner_id=? AND platform=? AND ttype=? AND norm=?",
                                   (row.get("owner_id"), row.get("platform"), row.get("ttype"), row.get("norm"))).fetchone()
                    if ex:
                        idmap[row["id"]] = ex[0]
                        st["targets_dup"] += 1
                        continue
                    row = dict(row, fails=0, err_count=0, next_check_at=now + 20 + (i % 600))      # spread the first re-checks
                    ks, vs = pick("targets", row)
                    cur = c.execute(f"INSERT INTO targets({','.join(ks)}) VALUES({','.join('?' * len(ks))})", vs)
                    idmap[row["id"]] = cur.lastrowid
                    fresh.add(cur.lastrowid)
                    st["targets_new"] += 1
            if cols["history"]:
                batch = []
                for row in tabs.get("history") or []:
                    nid = idmap.get(row.get("target_id")) if isinstance(row, dict) else None
                    if nid in fresh:
                        batch.append((nid, *(_clean(row.get(k)) for k in ("ts", "kind", "state", "source", "detail"))))
                c.executemany("INSERT INTO history(target_id,ts,kind,state,source,detail) VALUES(?,?,?,?,?,?)", batch)
                st["history"] = len(batch)
            if cols["events"]:                                          # the user-facing History table, same rule: only for targets that were new
                eb = []
                for row in tabs.get("events") or []:
                    nid = idmap.get(row.get("target_id")) if isinstance(row, dict) else None
                    if nid in fresh:
                        eb.append((nid, *(_clean(row.get(k)) for k in ("ts", "owner_id", "platform", "ttype", "value", "display_name", "event", "duration", "source", "detail"))))
                c.executemany("INSERT INTO events(target_id,ts,owner_id,platform,ttype,value,display_name,event,duration,source,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?)", eb)
                st["events"] = len(eb)
            # plans, trials, referrals, personal limits
            for t in ("user_plans", "trials", "referrals", "user_custom", "admin_limits"):
                if not cols[t]:
                    continue
                for row in tabs.get(t) or []:
                    if not isinstance(row, dict) or not isinstance(row.get(PK[t]), int):
                        continue
                    ks, vs = pick(t, row)
                    c.execute(f"INSERT OR REPLACE INTO {t}({','.join(ks)}) VALUES({','.join('?' * len(ks))})", vs)
                    st["other"] += 1
            c.commit()
        except Exception:
            c.rollback()
            raise
    return st


async def import_users(db, raw: bytes) -> dict:
    """Merge a users & data file into the current database. Raises ValueError on a wrong / damaged file."""
    doc = _unpack(raw)
    try:
        st = await asyncio.to_thread(_import_sync, db, doc, int(time.time()))
    except Exception as e:
        log.exception("users import failed")
        raise ValueError(f"Import failed and nothing was changed ({type(e).__name__}).") from None
    await db.note("Users & data imported", f"{st['users_new']} new users, {st['targets_new']} targets")
    return st


def _owner(uid) -> bool:
    return uid in cfg.ADMIN_IDS


def _kb():
    return K.kb([K.B("📤 Export settings", "ad:bk:exp", "success"), K.B("📥 Import settings", "ad:bk:imp", "primary")],
                [K.B("👥 Export users & data", "ad:bk:uexp", "success"), K.B("👥 Import users & data", "ad:bk:uimp", "primary")],
                [K.B("« Admin Panel", "ad:home")])


SCREEN = ("📦 <b>Backup &amp; Restore</b>\n\n"
          "<blockquote>Export saves your premium emoji, /set texts, plans, referral rules, intervals, feed and private API URLs "
          "in one file. Import it on a new server and everything comes back as you set it.</blockquote>\n"
          "<blockquote><b>Users &amp; data</b> saves every user, their targets with the original added / status times, history, "
          "plans, trials, referrals and personal limits. Import it on a new server to get everyone back. "
          "Nothing is deleted and nothing is duplicated.</blockquote>\n"
          "Not included: API keys, Telegram api_id/hash, userbot login, proxies.\n"
          "<i>Both files are private. Keep them safe.</i>")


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


@router.callback_query(F.data == "ad:bk:uexp")
async def cb_uexp(c: CallbackQuery):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await c.answer("Preparing the file…")
    raw, n = await export_users(ctx.db)
    name = time.strftime("social_monitor_users_%Y-%m-%d.json.gz")
    cap = (f"✅ <b>Users &amp; data exported</b>\n👥 Users: {n.get('users', 0)}   🎯 Targets: {n.get('targets', 0)}\n"
           f"📜 History: {n.get('history', 0)}   🎁 Plans: {n.get('user_plans', 0)}\nKeep this file safe.")
    if len(raw) > 49 * 1024 * 1024:
        return await c.message.answer("❌ The file is above Telegram's 50 MB upload limit. Copy the <code>data/</code> folder from the server instead.")
    await c.message.answer_document(BufferedInputFile(raw, filename=name), caption=cap)
    if len(raw) > TG_DOWNLOAD_LIMIT:
        await c.message.answer("⚠️ This file is above 20 MB. A bot cannot download files that large, so for the restore also copy "
                               "<code>data/</code> from the server, or ask me for a split export.")


@router.callback_query(F.data == "ad:bk:uimp")
async def cb_uimp(c: CallbackQuery, state: FSMContext):
    if not _owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.set_state(BK.uimp)
    await safe_edit(c.message, "👥 <b>Import users &amp; data</b>\n\nSend the exported <code>.json.gz</code> file now.\n"
                               "<blockquote>It is merged into the current data: new users and targets are added, existing ones are "
                               "kept, plans and trials are restored. Nothing is deleted. Restored targets are re-checked within a few minutes.</blockquote>",
                    K.kb([K.B("« Back", "ad:bk")]))
    await c.answer()


@router.message(BK.uimp, F.document)
async def got_users_file(m: Message, state: FSMContext):
    if not _owner(m.from_user.id):
        return
    if (m.document.file_size or 0) > TG_DOWNLOAD_LIMIT:
        return await m.answer("❌ Telegram bots can only download files up to 20 MB. Copy the <code>data/</code> folder instead.")
    buf = io.BytesIO()
    await ctx.bot.download(m.document, destination=buf)
    try:
        st = await import_users(ctx.db, buf.getvalue())
    except ValueError as e:
        return await m.answer(f"❌ {e}\n\nSend the correct file or press Back.", reply_markup=K.kb([K.B("« Back", "ad:bk")]))
    await state.clear()
    await m.answer("✅ <b>Users &amp; data restored</b>\n\n<blockquote>"
                   f"👥 Users: <b>{st['users_new']}</b> added, {st['users_upd']} updated\n"
                   f"🎯 Targets: <b>{st['targets_new']}</b> added, {st['targets_dup']} already existed\n"
                   f"📜 History rows: <b>{st['history'] + st['events']}</b>\n🎁 Plans / trials / limits: <b>{st['other']}</b></blockquote>\n"
                   "Monitoring of the restored targets resumes automatically.", reply_markup=_kb())
