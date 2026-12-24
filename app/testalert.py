"""Test alerts: preview any alert (service / type / event / time frame) and have the bot send it to YOU at a chosen time.

Who can use it: the owner (ADMIN_IDS) and users the owner grants access to (Admin Panel -> 🧪 Test Alert -> Access).
Every test alert is clearly marked (caption banner + stamp on the image) and is delivered ONLY to the person who created it,
so it can be used to preview how alerts look but cannot pass as a real detection.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from . import cards, util
from . import keyboards as K
from . import notify as N
from .bot import Access, _viewer, ctx, safe_edit
from .config import cfg
from .engine import normalize_target
from .providers import Outcome
from .util import esc, fmt_dt, fmt_duration

log = logging.getLogger(__name__)
router = Router()
router.message.middleware(Access())
router.callback_query.middleware(Access())

MAX_PENDING = 20                    # per user
MAX_AHEAD = 7 * 86400               # schedule at most 7 days ahead
BANNER = ""  # no banner — test card looks like a real alert


class TA(StatesGroup):
    who = State()
    dur = State()
    stats = State()
    when = State()
    grant = State()


# ------------------------------------------------------------------ catalogue
SERVICES = ["instagram", "facebook", "tiktok", "telegram", "snapchat", "x", "youtube", "github", "pinterest"]
TYPES = {"instagram": ["account", "reel", "story", "verify"], "facebook": ["account", "reel"], "tiktok": ["account", "reel"],
         "telegram": ["channel", "bot"]}
_DOWN = [("banned", "🚫 Banned"), ("private", "🔒 Went private"), ("restricted", "⚠️ Restricted"),
         ("inaccessible", "⛔ Not accessible"), ("back", "✅ Back online / unbanned")]
_CH = [("banned", "🚫 Banned / not found"), ("inaccessible", "⛔ Not accessible"), ("restricted", "⚠️ Restricted"),
       ("back", "✅ Back online")]
EVENTS = {"account": _DOWN, "channel": _CH, "bot": _CH,
          "reel": [("deleted", "🗑 Removed")],
          "story": [("removed_early", "🗑 Removed early"), ("expired", "⌛ Expired (24h)")],
          "verify": [("gained", "🔵 Blue tick gained"), ("lost", "⚪ Blue tick removed")]}
TYPE_BTN = {"account": "👤 Account", "reel": "🎬 Reel / video", "story": "📖 Story", "verify": "🔵 Verification",
            "channel": "📢 Channel", "bot": "🤖 Bot"}
ASK = {"account": "Send the <b>username</b> (or profile link).", "channel": "Send the channel <b>@username</b> or link.",
       "bot": "Send the bot <b>@username</b>.", "verify": "Send the Instagram <b>username</b>.",
       "reel": "Send the <b>reel / video link</b> (Instagram: a link or just the code).",
       "story": "Send the <b>story link</b> (or just the username)."}
DUR_ASK = {"down": "How long was it on the watchlist before this happened? <i>(this is the Time Frame)</i>",
           "back": "How long was it down?",
           "verify": "How long had it been watched before the change?",
           "story": "How long after posting was it removed? <i>(under 24h)</i>"}
QUICK_DUR = [("30m", 1800), ("1h", 3600), ("3h", 10800), ("6h", 21600), ("12h", 43200), ("1d", 86400), ("3d", 259200)]
QUICK_WHEN = [("⚡ Now", 0), ("1 min", 60), ("5 min", 300), ("15 min", 900), ("1 hour", 3600), ("3 hours", 10800)]
DEFAULT_STATS = {"followers": 48230, "following": 312, "posts": 187, "subscribers": 12400}


def _grid(btns: list, n: int) -> list:
    return [btns[i:i + n] for i in range(0, len(btns), n)]


def svc_name(p: str) -> str:
    return N.PLATFORM.get(p, ("", p.title()))[1]


def svc_label(p: str) -> str:
    e, n = N.PLATFORM.get(p, ("🔔", p.title()))
    return f"{e} {n}"


def types_for(p: str) -> list:
    return TYPES.get(p, ["account"])


# ------------------------------------------------------------------ parsing
_TOK = re.compile(r"(\d+)\s*(d|h|m|s)", re.I)


def parse_duration(s: str) -> int | None:
    """'9h 7m 21s' | '2d' | '09:07:21' | '07:21' (mm:ss) -> seconds (1s .. 365d) or None."""
    s = (s or "").strip().lower()
    if not s:
        return None
    m = re.fullmatch(r"(\d{1,3}):(\d{2}):(\d{2})", s)
    if m:
        v = int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3])
    else:
        m = re.fullmatch(r"(\d{1,3}):(\d{2})", s)
        if m:
            v = int(m[1]) * 60 + int(m[2])
        else:
            if re.sub(r"(\d+)\s*(d|h|m|s)|\s|,", "", s):          # anything left over -> not a duration
                return None
            toks = _TOK.findall(s)
            if not toks:
                return None
            v = sum(int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[u] for n, u in toks)
    return v if 1 <= v <= 365 * 86400 else None


def parse_when(s: str, now: float | None = None) -> float | None:
    """'now' | '45m' | '1h 30m' | '14:30' | '9:15 pm' -> unix time (bot timezone), or None. Max 7 days ahead."""
    now = now or time.time()
    s = (s or "").strip().lower()
    if s in ("now", "abhi"):
        return now
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", s)
    if m and (m[2] or m[3]):
        h, mi = int(m[1]), int(m[2] or 0)
        if m[3]:
            if not 1 <= h <= 12:
                return None
            h = h % 12 + (12 if m[3] == "pm" else 0)
        if h > 23 or mi > 59:
            return None
        try:
            tz = ZoneInfo(util._tz_name)
        except Exception:
            tz = None
        cur = datetime.fromtimestamp(now, tz)
        at = cur.replace(hour=h, minute=mi, second=0, microsecond=0)
        if at.timestamp() <= now:
            at += timedelta(days=1)
        return at.timestamp()
    if re.search(r"\d\s*[dhms]", s):
        d = parse_duration(s)
        if d and d <= MAX_AHEAD:
            return now + d
    return None


def parse_stats(raw: str, ttype: str) -> dict | None:
    nums = [int(x.replace(",", "")) for x in re.findall(r"\d[\d,]*", raw or "")]
    if ttype == "channel":
        return {"subscribers": nums[0]} if nums else None
    if len(nums) != 3:
        return None
    return {"followers": nums[0], "following": nums[1], "posts": nums[2]}


# ------------------------------------------------------------------ storage / access
async def setup(db) -> None:
    await db.x("CREATE TABLE IF NOT EXISTS test_alerts(id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER, run_at INTEGER, payload TEXT, done INTEGER DEFAULT 0)")


def is_owner(uid) -> bool:
    return uid in cfg.ADMIN_IDS


async def granted(db) -> list:
    try:
        return [int(x) for x in json.loads(await db.sget("testalert_users") or "[]")]
    except Exception:
        return []


async def can_use(uid: int) -> bool:
    return is_owner(uid) or uid in await granted(ctx.db)


async def _set_granted(ids: list) -> None:
    await ctx.db.sset("testalert_users", json.dumps(sorted(set(ids))))


async def pending(db, uid: int) -> list:
    return await db.q("SELECT * FROM test_alerts WHERE owner_id=? AND done=0 ORDER BY run_at", (uid,))


# ------------------------------------------------------------------ building the alert
def _fake_id() -> str:
    return "3" + "".join(random.choice("0123456789") for _ in range(18))


def prepare_target(p: str, ty: str, raw: str) -> dict:
    """User text -> normalized target. Raises ValueError with a user-facing message."""
    raw = raw.strip()
    if ty == "story" and re.fullmatch(r"@?[A-Za-z0-9._]{1,30}", raw):
        raw = f"https://www.instagram.com/stories/{raw.lstrip('@')}/{_fake_id()}/"
    if p == "instagram" and ty == "reel" and re.fullmatch(r"[A-Za-z0-9_-]{6,20}", raw):
        raw = f"https://www.instagram.com/reel/{raw}/"
    if ty == "verify":
        return normalize_target("instagram", "verify", raw)
    return normalize_target(p, ty, raw)


def build(p: dict, now: float) -> tuple[dict, str, Outcome, dict]:
    """payload -> (target dict, event, outcome, extra) exactly as the engine would hand them to the alert builders."""
    pl, ty, ev, dur = p["platform"], p["ttype"], p["event"], int(p["dur"])
    n = p["norm"]
    stats = {**DEFAULT_STATS, **(p.get("stats") or {})}
    meta = dict(n.get("meta") or {})
    snap: dict = {}
    if ty in ("account", "verify"):
        snap = {"username": n["norm"], "followers": stats["followers"], "following": stats["following"], "posts": stats["posts"]}
        if ty == "verify":
            snap["verified"] = ev == "gained"
    elif ty in ("channel", "bot"):
        snap = {"username": n["norm"], "subscribers": stats["subscribers"]} if ty == "channel" else {"username": n["norm"]}
    added = now - dur
    if ty == "story":
        meta.update(posted_at=added, expires_at=added + 86400, estimated=False)
    st_after = {"back": "active", "gained": "active", "lost": "active"}.get(ev, ev)
    t = {"id": 0, "owner_id": p["owner"], "platform": pl, "ttype": ty, "value": n["value"], "norm": n["norm"],
         "status": st_after, "paused": 0, "fails": 2, "added_at": added, "status_changed_at": now, "last_check_at": now,
         "meta": json.dumps(meta), "snapshot": json.dumps(snap), "display_name": None,
         "followers": snap.get("followers"), "following": snap.get("following"), "posts": snap.get("posts")}
    o = Outcome("gone", "test", snap, "")
    if ev == "back":
        return t, "back_online", Outcome("ok", "test", snap, ""), {"downtime": dur, "was": "banned"}
    if ev in ("gained", "lost"):
        ch = ["🔵 Blue tick: ✖ → ✔️ (GAINED)"] if ev == "gained" else ["⚪ Blue tick: ✔️ → ✖ (REMOVED)"]
        return t, "changed", Outcome("ok", "test", snap, ""), {"changes": ch}
    return t, "down", o, {"new_status": ev, "fails": 2}


async def send_alert(bot, uid: int, p: dict) -> None:
    now = time.time()
    t, event, o, extra = build(p, now)
    name, hide = await _viewer(uid)
    extra["_by"], extra["_hide"] = name, hide
    text = N.build_event(t, event, o, extra)
    png = await asyncio.to_thread(lambda: cards.stamp_test(cards.card_for_event(t, event, o, extra, None, None)))
    mk = K.kb([K.B("🧪 Test alert — not real", "ta:info")])
    full = BANNER + "\n" + text
    if len(full) <= 1000:
        await bot.send_photo(uid, BufferedInputFile(png, "test_alert.png"), caption=full, reply_markup=mk)
    else:
        await bot.send_photo(uid, BufferedInputFile(png, "test_alert.png"), caption=BANNER)
        await bot.send_message(uid, full, reply_markup=mk)


async def run(bot, db) -> None:
    """Background loop: send every scheduled test alert whose time has come (survives restarts)."""
    while True:
        try:
            rows = await db.q("SELECT * FROM test_alerts WHERE done=0 AND run_at<=? ORDER BY run_at LIMIT 20", (int(time.time()),))
            for r in rows:
                await db.x("UPDATE test_alerts SET done=1 WHERE id=?", (r["id"],))      # mark first: never send twice
                try:
                    await send_alert(bot, r["owner_id"], json.loads(r["payload"]))
                except Exception as e:
                    log.warning("test alert %s failed: %s", r["id"], e)
                    try:
                        await bot.send_message(r["owner_id"], f"⚠️ Test alert #{r['id']} could not be sent: {esc(str(e)[:120])}")
                    except Exception:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("test alert loop: %s", e)
        await asyncio.sleep(3)


# ------------------------------------------------------------------ screens
def _back_home():
    return K.B("« Back", "ta:home")


async def _home(uid: int):
    n = len(await pending(ctx.db, uid))
    text = ("🧪 <b>Test Alert</b>\n\n<blockquote>Preview any alert — service, type, event, time frame — and let the bot "
            "send it to <b>you</b> at the time you choose.\nEvery test alert is clearly marked as a test.</blockquote>")
    rows = [[K.B("➕ New test alert", "ta:new", "success")], [K.B(f"🕒 Scheduled ({n})", "ta:ls", "primary")]]
    if is_owner(uid):
        rows.append([K.B("👥 Access", "ta:ac", "primary")])
    rows.append([K.B("« Admin Panel", "ad:home")] if is_owner(uid) else [K.B("✖ Close", "ta:close")])
    return text, K.kb(*rows)


async def _send_home(m: Message, state: FSMContext):
    await state.clear()
    text, kb = await _home(m.from_user.id)
    await m.answer(text, reply_markup=kb)


@router.message(Command("testalert"))
async def cmd_ta(m: Message, state: FSMContext):
    if not await can_use(m.from_user.id):
        return
    await _send_home(m, state)


@router.callback_query(F.data == "ta:home")
async def cb_home(c: CallbackQuery, state: FSMContext):
    if not await can_use(c.from_user.id):
        return await c.answer()
    await state.clear()
    text, kb = await _home(c.from_user.id)
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data == "ta:close")
async def cb_close(c: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await c.message.delete()
    except Exception:
        pass
    await c.answer()


@router.callback_query(F.data == "ta:info")
async def cb_info(c: CallbackQuery):
    await c.answer("Test alert", show_alert=False)


@router.callback_query(F.data == "ta:new")
async def cb_new(c: CallbackQuery, state: FSMContext):
    if not await can_use(c.from_user.id):
        return await c.answer()
    if len(await pending(ctx.db, c.from_user.id)) >= MAX_PENDING:
        return await c.answer(f"Limit reached: {MAX_PENDING} scheduled test alerts. Cancel one first.", show_alert=True)
    await state.clear()
    rows = _grid([K.B(svc_label(p), f"ta:s:{p}", "primary") for p in SERVICES], 2)
    rows.append([_back_home()])
    await safe_edit(c.message, "🧪 <b>New test alert</b>\n\n<b>Step 1:</b> choose the service.", K.kb(*rows))
    await c.answer()


@router.callback_query(F.data.startswith("ta:s:"))
async def cb_service(c: CallbackQuery, state: FSMContext):
    if not await can_use(c.from_user.id):
        return await c.answer()
    p = c.data.split(":")[2]
    if p not in SERVICES:
        return await c.answer()
    await state.update_data(p=p)
    tys = types_for(p)
    if len(tys) == 1:
        return await _pick_event(c, state, p, tys[0])
    rows = [[K.B(TYPE_BTN[t], f"ta:t:{t}", "primary")] for t in tys] + [[K.B("« Back", "ta:new")]]
    await safe_edit(c.message, f"🧪 <b>{svc_label(p)}</b>\n\n<b>Step 2:</b> what is being monitored?", K.kb(*rows))
    await c.answer()


@router.callback_query(F.data.startswith("ta:t:"))
async def cb_type(c: CallbackQuery, state: FSMContext):
    if not await can_use(c.from_user.id):
        return await c.answer()
    d = await state.get_data()
    ty = c.data.split(":")[2]
    if not d.get("p") or ty not in types_for(d["p"]):
        return await c.answer("Start again", show_alert=True)
    await _pick_event(c, state, d["p"], ty)


async def _pick_event(c: CallbackQuery, state: FSMContext, p: str, ty: str):
    await state.update_data(ty=ty)
    rows = [[K.B(lab, f"ta:e:{k}", "danger" if k in ("banned", "deleted", "removed_early") else "success" if k in ("back", "gained") else "primary")]
            for k, lab in EVENTS[ty]] + [[K.B("« Back", f"ta:s:{p}")]]
    await safe_edit(c.message, f"🧪 <b>{svc_label(p)} · {TYPE_BTN[ty].split(' ', 1)[1]}</b>\n\n<b>Step 3:</b> which alert should be generated?", K.kb(*rows))
    await c.answer()


@router.callback_query(F.data.startswith("ta:e:"))
async def cb_event(c: CallbackQuery, state: FSMContext):
    if not await can_use(c.from_user.id):
        return await c.answer()
    d = await state.get_data()
    ev = c.data.split(":")[2]
    if not d.get("ty") or ev not in [k for k, _ in EVENTS[d["ty"]]]:
        return await c.answer("Start again", show_alert=True)
    await state.update_data(ev=ev)
    await state.set_state(TA.who)
    await safe_edit(c.message, f"🧪 <b>Step 4:</b> {ASK[d['ty']]}", K.kb([K.B("« Cancel", "ta:home", "danger")]))
    await c.answer()


@router.message(TA.who)
async def msg_who(m: Message, state: FSMContext):
    if not await can_use(m.from_user.id):
        return
    d = await state.get_data()
    try:
        n = prepare_target(d["p"], d["ty"], m.text or "")
    except ValueError as e:
        return await m.answer(f"⚠️ {esc(str(e))}\n\nTry again:")
    await state.update_data(norm=n)
    await _ask_dur(m, state, d)


def _dur_kind(d: dict) -> str:
    return "back" if d["ev"] == "back" else "verify" if d["ty"] == "verify" else "story" if d["ev"] == "removed_early" else "down"


async def _ask_dur(m: Message, state: FSMContext, d: dict):
    await state.set_state(TA.dur)
    rows = _grid([K.B(lab, f"ta:d:{sec}") for lab, sec in QUICK_DUR if not (_dur_kind(d) == "story" and sec >= 86400)], 4)
    rows.append([K.B("« Cancel", "ta:home", "danger")])
    await m.answer(f"🧪 <b>Step 5:</b> {DUR_ASK[_dur_kind(d)]}\n\nTap a value or type your own, e.g. <code>9h 7m 21s</code>, <code>2d 4h</code> or <code>09:07:21</code>.",
                   reply_markup=K.kb(*rows))


async def _set_dur(m: Message, state: FSMContext, uid: int, sec: int):
    d = await state.get_data()
    if _dur_kind(d) == "story" and sec >= 86400:
        return await m.answer("⚠️ A story that was removed early must be under 24h. Try again:")
    await state.update_data(dur=sec)
    if d["ty"] in ("account", "verify", "channel"):
        await state.set_state(TA.stats)
        what = "subscribers (e.g. <code>12400</code>)" if d["ty"] == "channel" else "followers, following, posts (e.g. <code>48230 312 187</code>)"
        return await m.answer(f"🧪 <b>Step 6:</b> send {what}, or skip to use sample numbers.",
                              reply_markup=K.kb([K.B("⏭ Skip (sample numbers)", "ta:st:skip", "primary")], [K.B("« Cancel", "ta:home", "danger")]))
    await _ask_when(m, state)


@router.callback_query(F.data.startswith("ta:d:"))
async def cb_dur(c: CallbackQuery, state: FSMContext):
    if not await can_use(c.from_user.id) or await state.get_state() != TA.dur:
        return await c.answer()
    await c.answer()
    await _set_dur(c.message, state, c.from_user.id, int(c.data.split(":")[2]))


@router.message(TA.dur)
async def msg_dur(m: Message, state: FSMContext):
    if not await can_use(m.from_user.id):
        return
    sec = parse_duration(m.text or "")
    if not sec:
        return await m.answer("⚠️ I could not read that. Examples: <code>9h 7m 21s</code>, <code>45m</code>, <code>2d</code>, <code>09:07:21</code>")
    await _set_dur(m, state, m.from_user.id, sec)


@router.callback_query(F.data == "ta:st:skip")
async def cb_skip(c: CallbackQuery, state: FSMContext):
    if not await can_use(c.from_user.id) or await state.get_state() != TA.stats:
        return await c.answer()
    await c.answer()
    await _ask_when(c.message, state)


@router.message(TA.stats)
async def msg_stats(m: Message, state: FSMContext):
    if not await can_use(m.from_user.id):
        return
    d = await state.get_data()
    st = parse_stats(m.text or "", d["ty"])
    if st is None:
        return await m.answer("⚠️ Send " + ("one number." if d["ty"] == "channel" else "three numbers: followers following posts.") + " Or tap Skip.")
    await state.update_data(stats=st)
    await _ask_when(m, state)


async def _ask_when(m: Message, state: FSMContext):
    await state.set_state(TA.when)
    rows = _grid([K.B(lab, f"ta:w:{sec}", "success" if sec == 0 else "primary") for lab, sec in QUICK_WHEN], 3)
    rows.append([K.B("« Cancel", "ta:home", "danger")])
    await m.answer(f"🧪 <b>Last step:</b> when should the bot send it to you?\n\nTap a delay or type a time: <code>14:30</code>, <code>9:15 pm</code>, "
                   f"<code>45m</code> or <code>1h 30m</code>.\n<i>Timezone: {esc(util._tz_name)} • now {fmt_dt(time.time())}</i>", reply_markup=K.kb(*rows))


async def _confirm(m: Message, state: FSMContext, run_at: float):
    d = await state.get_data()
    await state.update_data(run_at=run_at)
    lab = dict(EVENTS[d["ty"]])[d["ev"]]
    L = [f"<b>Service:</b> {svc_label(d['p'])}", f"<b>Type:</b> {TYPE_BTN[d['ty']]}", f"<b>Alert:</b> {lab}",
         f"<b>Target:</b> {esc(d['norm']['display'])}", f"<b>{'Down for' if d['ev'] == 'back' else 'Time frame'}:</b> {fmt_duration(d['dur'])}",
         f"<b>Send at:</b> {fmt_dt(run_at)}"]
    await m.answer("🧪 <b>Confirm test alert</b>\n\n<blockquote>" + "\n".join(L) + "</blockquote>\n"
                   "<i>It will be sent only to you and marked as a test.</i>",
                   reply_markup=K.kb([K.B("✅ Schedule", "ta:go", "success")], [K.B("« Cancel", "ta:home", "danger")]))


@router.callback_query(F.data.startswith("ta:w:"))
async def cb_when(c: CallbackQuery, state: FSMContext):
    if not await can_use(c.from_user.id) or await state.get_state() != TA.when:
        return await c.answer()
    await c.answer()
    await _confirm(c.message, state, time.time() + int(c.data.split(":")[2]))


@router.message(TA.when)
async def msg_when(m: Message, state: FSMContext):
    if not await can_use(m.from_user.id):
        return
    at = parse_when(m.text or "")
    if at is None or at - time.time() > MAX_AHEAD:
        return await m.answer("⚠️ I could not read that time (max 7 days ahead). Examples: <code>14:30</code>, <code>9:15 pm</code>, <code>45m</code>, <code>1h 30m</code>")
    await _confirm(m, state, at)


@router.callback_query(F.data == "ta:go")
async def cb_go(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    if not await can_use(uid):
        return await c.answer()
    d = await state.get_data()
    need = ("p", "ty", "ev", "norm", "dur", "run_at")
    if any(k not in d for k in need):
        await state.clear()
        return await c.answer("Session expired. Start again.", show_alert=True)
    if len(await pending(ctx.db, uid)) >= MAX_PENDING:
        return await c.answer(f"Limit reached: {MAX_PENDING} scheduled test alerts.", show_alert=True)
    payload = {"platform": d["p"], "ttype": d["ty"], "event": d["ev"], "norm": d["norm"], "dur": d["dur"],
               "stats": d.get("stats"), "owner": uid}
    await ctx.db.x("INSERT INTO test_alerts(owner_id,run_at,payload,done) VALUES(?,?,?,0)", (uid, int(d["run_at"]), json.dumps(payload)))
    await state.clear()
    when = "right now" if d["run_at"] - time.time() < 5 else fmt_dt(d["run_at"])
    await safe_edit(c.message, f"✅ <b>Scheduled</b>\n\n<blockquote>Your test alert will arrive {when}.</blockquote>",
                    K.kb([K.B("➕ Another", "ta:new", "success"), K.B("🕒 Scheduled", "ta:ls", "primary")], [_back_home()]))
    await c.answer("Scheduled")


# ------------------------------------------------------------------ scheduled list
@router.callback_query(F.data == "ta:ls")
async def cb_ls(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    if not await can_use(uid):
        return await c.answer()
    await state.clear()
    rows = await pending(ctx.db, uid)
    if not rows:
        await safe_edit(c.message, "🕒 <b>Scheduled test alerts</b>\n\nNothing scheduled.", K.kb([K.B("➕ New test alert", "ta:new", "success")], [_back_home()]))
        return await c.answer()
    lines, btns = [], []
    for r in rows[:10]:
        p = json.loads(r["payload"])
        lines.append(f"#{r['id']} • {fmt_dt(r['run_at'])} • {svc_name(p['platform'])} {p['ttype']} • {esc(p['norm']['display'])} • {p['event']}")
        btns.append([K.B(f"✖ Cancel #{r['id']}", f"ta:x:{r['id']}", "danger")])
    await safe_edit(c.message, "🕒 <b>Scheduled test alerts</b>\n\n<blockquote>" + "\n".join(lines) + "</blockquote>", K.kb(*btns, [_back_home()]))
    await c.answer()


@router.callback_query(F.data.startswith("ta:x:"))
async def cb_cancel(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    if not await can_use(uid):
        return await c.answer()
    await ctx.db.x("DELETE FROM test_alerts WHERE id=? AND owner_id=? AND done=0", (int(c.data.split(":")[2]), uid))
    await c.answer("Cancelled")
    await cb_ls(c, state)


# ------------------------------------------------------------------ access (owner only)
async def _access_screen():
    ids = await granted(ctx.db)
    lines, btns = [], []
    for i in ids:
        u = await ctx.db.one("SELECT full_name, username FROM users WHERE tg_id=?", (i,)) or {}
        nm = u.get("full_name") or (("@" + u["username"]) if u.get("username") else "User")
        lines.append(f"• {esc(nm)} — <code>{i}</code>")
        btns.append([K.B(f"✖ Remove {str(nm)[:18]}", f"ta:ac:rm:{i}", "danger")])
    body = "\n".join(lines) if lines else "No one yet. Only you (the owner) can use Test Alert."
    return ("👥 <b>Test Alert access</b>\n\n<blockquote>" + body + "</blockquote>\n<i>Granted users can use /testalert. They can only send test alerts to themselves.</i>",
            K.kb([K.B("➕ Grant access", "ta:ac:add", "success")], *btns, [_back_home()]))


@router.callback_query(F.data == "ta:ac")
async def cb_ac(c: CallbackQuery, state: FSMContext):
    if not is_owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.clear()
    text, kb = await _access_screen()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data == "ta:ac:add")
async def cb_ac_add(c: CallbackQuery, state: FSMContext):
    if not is_owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    await state.set_state(TA.grant)
    await safe_edit(c.message, "👥 Send the user's <b>Telegram ID</b> or <b>@username</b>.\n<i>The user must already have started the bot.</i>",
                    K.kb([K.B("« Cancel", "ta:ac", "danger")]))
    await c.answer()


@router.message(TA.grant)
async def msg_grant(m: Message, state: FSMContext):
    if not is_owner(m.from_user.id):
        return
    raw = (m.text or "").strip().lstrip("@")
    u = (await ctx.db.one("SELECT tg_id, full_name FROM users WHERE tg_id=?", (int(raw),)) if raw.isdigit()
         else await ctx.db.one("SELECT tg_id, full_name FROM users WHERE lower(username)=?", (raw.lower(),)))
    if not u:
        return await m.answer("⚠️ User not found. They must start the bot first. Send another ID / @username:")
    await _set_granted(await granted(ctx.db) + [u["tg_id"]])
    await state.clear()
    try:
        await ctx.bot.send_message(u["tg_id"], "🧪 You can now use <b>Test Alert</b>. Send /testalert to start.")
    except Exception:
        pass
    text, kb = await _access_screen()
    await m.answer(f"✅ Access granted to <b>{esc(u['full_name'] or u['tg_id'])}</b>.\n\n" + text, reply_markup=kb)


@router.callback_query(F.data.startswith("ta:ac:rm:"))
async def cb_ac_rm(c: CallbackQuery, state: FSMContext):
    if not is_owner(c.from_user.id):
        return await c.answer("Owner only", show_alert=True)
    uid = int(c.data.split(":")[3])
    await _set_granted([i for i in await granted(ctx.db) if i != uid])
    await ctx.db.x("DELETE FROM test_alerts WHERE owner_id=? AND done=0", (uid,))
    await c.answer("Removed")
    await cb_ac(c, state)
