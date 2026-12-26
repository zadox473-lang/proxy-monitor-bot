"""Plans chart (Telegram rich-message table), referral system and their Admin Panel screens.

User side : main menu -> 💎 Plans (table) and 🎁 Refer & Earn (personal link, progress, free days)
Admin side: Admin Panel -> 💎 Plans & Referral: edit every plan, referral rule (default 8 referrals = 2 days),
            grant a plan, open registration.
Plan LIMITS are stored but not enforced yet; this is the foundation for the paid mode.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time

from aiogram import BaseMiddleware, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from . import cards
from . import keyboards as K
from .bot import Access, _section_of, ctx, safe_edit, send
from .config import cfg
from .util import esc, fmt_dt

log = logging.getLogger(__name__)
router = Router()
router.message.middleware(Access())
router.callback_query.middleware(Access())

DEFAULT_PLANS = [
    {"key": "free", "name": "Free", "price": "0", "targets": 3, "min_interval": 60, "reels": 0, "stories": 0, "groups": 0,
     "history": False, "reports": False, "priority": False, "active": False},
    {"key": "basic", "name": "𝗕𝗔𝗦𝗜𝗖", "price": "49", "targets": 5, "min_interval": 30, "reels": 0, "stories": 0, "groups": 0,
     "history": False, "reports": False, "priority": False, "active": True},
    {"key": "standard", "name": "𝗦𝗧𝗔𝗡𝗗𝗔𝗥𝗗", "price": "99", "targets": 10, "min_interval": 15, "reels": 2, "stories": 2, "groups": 0,
     "history": True, "reports": False, "priority": False, "active": True},
    {"key": "pro", "name": "𝗣𝗥𝗢", "price": "199", "targets": 25, "min_interval": 10, "reels": 5, "stories": 5, "groups": 1,
     "history": True, "reports": True, "priority": False, "active": True},
    {"key": "proplus", "name": "𝗣𝗥𝗢 𝗣𝗟𝗨𝗦", "price": "399", "targets": 50, "min_interval": 5, "reels": 15, "stories": 15, "groups": 2,
     "history": True, "reports": True, "priority": False, "active": True},
    {"key": "elite", "name": "𝗘𝗟𝗜𝗧𝗘", "price": "699", "targets": 100, "min_interval": 3, "reels": 30, "stories": 30, "groups": 3,
     "history": True, "reports": True, "priority": True, "active": True},
    {"key": "elitex", "name": "𝗘𝗟𝗜𝗧𝗘 𝗫", "price": "1299", "targets": 250, "min_interval": 1, "reels": 100, "stories": 100, "groups": 10,
     "history": True, "reports": True, "priority": True, "active": True},
]
PLANS_VER = "3"      # bump to push new default plans to every install once

FIELDS = {"name": ("Name", "text"), "price": ("Price", "text"), "targets": ("Targets", "int"),
          "min_interval": ("Fastest check (min)", "int"), "reels": ("Reels", "int"), "stories": ("Stories", "int"),
          "groups": ("Alert groups", "int")}
BOOLS = {"history": "History & CSV", "reports": "Daily report", "priority": "Priority checks", "active": "Shown in chart"}
REF_RX = re.compile(r"^/start(?:@\w+)?\s+ref_(\d+)", re.I)
_BOT = {"username": None}


class PL(StatesGroup):
    edit = State()
    alimit = State()
    ref = State()
    grant = State()


# ------------------------------------------------------------------ data
async def setup(db, dp=None) -> None:
    await db.x("CREATE TABLE IF NOT EXISTS user_plans(tg_id INTEGER PRIMARY KEY, plan TEXT, until INTEGER)")
    await db.x("CREATE TABLE IF NOT EXISTS admin_limits(tg_id INTEGER PRIMARY KEY, max_targets INTEGER)")
    await db.x("CREATE TABLE IF NOT EXISTS referrals(referee INTEGER PRIMARY KEY, referrer INTEGER, created_at INTEGER)")
    if (await db.sget("plans_ver")) != PLANS_VER:                 # one-time switch to the current default plans
        await save_plans(db, copy.deepcopy(DEFAULT_PLANS))
        await db.sset("plans_ver", PLANS_VER)
        await db.sset("ref_plan", "basic")
    if dp is not None:
        dp.update.outer_middleware(RefMW())


async def load_plans(db) -> list:
    try:
        raw = json.loads(await db.sget("plans_json") or "null")
        if isinstance(raw, list) and raw:
            return raw
    except Exception:
        pass
    return copy.deepcopy(DEFAULT_PLANS)


async def save_plans(db, plans: list) -> None:
    await db.sset("plans_json", json.dumps(plans, ensure_ascii=False))


async def cfg_int(db, key: str, default: int) -> int:
    try:
        return int(await db.sget(key) or default)
    except Exception:
        return default


async def user_plan(db, uid: int):
    """(plan key, until) - 'free' when there is no active paid plan."""
    row = await db.one("SELECT * FROM user_plans WHERE tg_id=?", (uid,))
    if row and row["until"] and row["until"] > time.time():
        return row["plan"], row["until"]
    return "free", None


async def grant(db, uid: int, plan: str, days: int) -> int:
    now = int(time.time())
    row = await db.one("SELECT * FROM user_plans WHERE tg_id=?", (uid,))
    base = row["until"] if row and row["plan"] == plan and row["until"] and row["until"] > now else now
    until = base + days * 86400
    await db.x("INSERT INTO user_plans(tg_id,plan,until) VALUES(?,?,?) ON CONFLICT(tg_id) DO UPDATE SET plan=excluded.plan, until=excluded.until",
               (uid, plan, until))
    return until


def _pname(plans: list, key: str) -> str:
    return next((p["name"] for p in plans if p["key"] == key), key)


# ------------------------------------------------------------------ limits / usage
async def limit_for(db, uid: int, is_admin: bool, user_max: int | None = None):
    """Target limit of an account. None = unlimited (owner, or an admin the owner never limited)."""
    if uid in cfg.ADMIN_IDS:
        return None
    try:                                                          # a personal limit set by the admin for this user
        cu = await db.one("SELECT targets FROM user_custom WHERE tg_id=? AND targets IS NOT NULL", (uid,))
    except Exception:
        cu = None
    if cu:
        return cu["targets"]
    if is_admin:
        row = await db.one("SELECT max_targets FROM admin_limits WHERE tg_id=?", (uid,))
        return row["max_targets"] if row else None
    if user_max is None:
        row = await db.one("SELECT max_targets FROM users WHERE tg_id=?", (uid,))
        user_max = row["max_targets"] if row else 50
    return user_max


async def usage(db, uid: int, is_admin: bool, user_max: int | None = None) -> dict:
    used = await db.scalar("SELECT COUNT(*) FROM targets WHERE owner_id=?", (uid,))
    lim = await limit_for(db, uid, is_admin, user_max)
    refs = await db.scalar("SELECT COUNT(*) FROM referrals WHERE referrer=?", (uid,))
    return {"used": used, "limit": lim, "left": None if lim is None else max(0, lim - used), "refs": refs}


async def welcome_tiles(db, user: dict, uid: int) -> list:
    """Tiles for the welcome card: usage and referrals, so everybody sees what is left."""
    u = await usage(db, uid, bool(user["is_admin"]), user["max_targets"])
    rows = await db.q("SELECT status, paused, COUNT(*) n FROM targets WHERE owner_id=? GROUP BY status, paused", (uid,))
    watching = sum(r["n"] for r in rows if r["status"] == "active" and not r["paused"])
    lim = "∞" if u["limit"] is None else str(u["limit"])
    left = "∞" if u["left"] is None else str(u["left"])
    tiles = [("Targets", f"{u['used']}/{lim}"), ("Left", left), ("Watching", str(watching))]
    if user["is_admin"]:
        tiles.append(("Referrals", str(u["refs"])))
    else:
        key, _ = await user_plan(db, uid)
        tiles.append(("Plan", _pname(await load_plans(db), key)))
    return tiles


# ------------------------------------------------------------------ plans chart (rich tables)
def _cell(v) -> str:
    if v is True:
        return "✓"
    if v in (False, 0, None, ""):
        return "–"
    return str(v)


def _price(p: dict, cur: str) -> str:
    return "Free" if str(p["price"]).strip() in ("0", "") else f"{cur}{p['price']}"


def _html_table(head: tuple, rows: list) -> str:
    th = "".join(f"<th>{esc(h)}</th>" for h in head)
    body = "".join("<tr>" + "".join(f"<td>{('<b>' + esc(v) + '</b>') if k == 0 else v}</td>" for k, v in enumerate(r)) + "</tr>" for r in rows)
    return f"<table bordered><tr>{th}</tr>{body}</table>"


def _md_table(head: tuple, rows: list) -> str:
    cell = lambda v: re.sub(r"<[^>]+>", "", str(v)).replace("|", "/")            # noqa: E731
    return "\n".join(["| " + " | ".join(head) + " |", "|:--|" + "|".join(":-:" for _ in head[1:]) + "|"]
                      + ["| " + " | ".join(("**" + cell(v) + "**") if k == 0 else cell(v) for k, v in enumerate(r)) + " |" for r in rows])


async def plans_content(uid: int) -> dict:
    db = ctx.db
    allp = await load_plans(db)
    plans = [p for p in allp if p.get("active", True)]
    cur = await db.sget("plans_currency") or "₹"
    key, until = await user_plan(db, uid)
    mine = f"Your plan: {_pname(allp, key)}" + (f" · active until {fmt_dt(until)}" if until else "")
    n, d = await cfg_int(db, "ref_n", 8), await cfg_int(db, "ref_days", 2)
    ref = f"Invite {n} friends and get {d} days free." if (await db.sget("ref_on")) != "0" else ""
    t1 = (("📦 Plan", "💰 Price", "🎯 Targets", "⏱ Check"),
          [(p["name"], _price(p, cur), _cell(p["targets"]), f"{p['min_interval']} min") for p in plans])
    t2 = (("📦 Plan", "🎬 Reels", "📖 Stories", "📡 Groups", "✨ Extras"),
          [(p["name"], _cell(p["reels"]), _cell(p["stories"]), _cell(p["groups"]),
            " ".join(e for e, on in (("📜", p.get("history")), ("📊", p.get("reports")), ("⚡", p.get("priority"))) if on) or "–") for p in plans])
    legend = "✨ Extras: 📜 History & CSV · 📊 Daily report · ⚡ Priority checks"
    html_ = ("<h2>💎 Plans</h2>" + _html_table(*t1) + _html_table(*t2) + f"<p>{esc(legend)}</p><p><b>{esc(mine)}</b></p>"
             + (f"<p>{esc(ref)}</p>" if ref else ""))
    md = "# 💎 Plans\n\n" + _md_table(*t1) + "\n\n" + _md_table(*t2) + f"\n\n{legend}\n\n**{mine}**" + (f"\n\n{ref}" if ref else "")
    return {"html": html_, "md": md, "text": await plans_text(uid)}


async def detail_content(uid: int, key: str) -> dict:
    db = ctx.db
    allp = await load_plans(db)
    p = next((x for x in allp if x["key"] == key), None)
    if not p:
        return {"html": "<p>Plan not found.</p>", "md": "Plan not found.", "text": "❌ Plan not found."}
    cur = await db.sget("plans_currency") or "₹"
    mykey, until = await user_plan(db, uid)
    rows = [("💰 Price", _price(p, cur) + ("" if _price(p, cur) == "Free" else " / month")), ("🎯 Targets", _cell(p["targets"])),
            ("⏱ Fastest check", f"{p['min_interval']} min"), ("🎬 Reels", _cell(p["reels"])), ("📖 Stories", _cell(p["stories"])),
            ("📡 Alert groups", _cell(p["groups"])), ("📜 History & CSV", _cell(p.get("history"))),
            ("📊 Daily report", _cell(p.get("reports"))), ("⚡ Priority checks", _cell(p.get("priority")))]
    head = ("📋 Field", "📈 Value")
    mine = f"Your plan: {_pname(allp, mykey)}" + (f" · until {fmt_dt(until)}" if until else "")
    text = f"📦 <b>{esc(p['name'])}</b>\n\n" + "\n".join(f"{a}: <b>{esc(b)}</b>" for a, b in rows) + f"\n\n{esc(mine)}"
    return {"html": f"<h2>📦 {esc(p['name'])}</h2>" + _html_table(head, rows) + f"<p><b>{esc(mine)}</b></p>",
            "md": f"# 📦 {p['name']}\n\n" + _md_table(head, rows) + f"\n\n**{mine}**", "text": text}


async def plans_text(uid: int) -> str:
    """Plain HTML fallback when rich messages are not available."""
    db = ctx.db
    allp = await load_plans(db)
    cur = await db.sget("plans_currency") or "₹"
    key, until = await user_plan(db, uid)
    out = ["💎 <b>Plans</b>", ""]
    for p in (x for x in allp if x.get("active", True)):
        extra = [f"{p['targets']} targets", f"every {p['min_interval']} min"]
        for f, label in (("reels", "reels"), ("stories", "stories"), ("groups", "alert group")):
            if p[f]:
                extra.append(f"{p[f]} {label}")
        out.append(f"<b>{esc(p['name'])}</b> • {esc(_price(p, cur))}\n{' • '.join(extra)}")
    out += ["", f"Your plan: <b>{esc(_pname(allp, key))}</b>" + (f" · until {fmt_dt(until)}" if until else "")]
    return "\n".join(out)


async def _contact() -> str:
    return ((await ctx.db.sget("contact_username")) or "revulet").lstrip("@")


async def _plans_kb():
    plans = [p for p in await load_plans(ctx.db) if p.get("active", True)]
    rows = [[K.B(f"📦 {p['name']}", f"pl:d:{p['key']}", "primary") for p in plans[i:i + 2]] for i in range(0, len(plans), 2)]
    rows += [[K.B("💬 Buy / Upgrade", url=f"https://t.me/{await _contact()}", style="success")],
             [K.B("🎁 Refer & Earn", "pl:ref", "primary"), K.BACK()]]
    return K.kb(*rows)


def _premium_kb(kb):
    """Button icons from the Premium Emoji map (this path bypasses the aiogram request middleware)."""
    try:
        from . import premium as pm
        if pm.STATE["on"] and pm.STATE["rx"]:
            return kb.model_copy(update={"inline_keyboard": [[pm._button(b) for b in row] for row in kb.inline_keyboard]})
    except Exception as e:
        log.warning("premium buttons skipped: %s", e)
    return kb


def _premium_html(html_: str) -> str:
    try:
        from . import premium as pm
        return pm.apply(html_)
    except Exception:
        return html_


async def send_rich(chat_id: int, body: dict, kb=None, premium_on: bool = False) -> None:
    """sendRichMessage (Bot API 10.1) through a plain HTTP call, so it does not depend on the aiogram version.
    body is {"html": ...} or {"markdown": ...}."""
    data = {"chat_id": chat_id, "rich_message": body}
    if kb is not None:
        if premium_on:
            kb = _premium_kb(kb)
        data["reply_markup"] = kb.model_dump(exclude_none=True)
    try:
        import httpx
        async with httpx.AsyncClient(timeout=20) as cl:
            r = await cl.post(f"https://api.telegram.org/bot{cfg.BOT_TOKEN}/sendRichMessage", json=data)
        j = r.json()
    except Exception:
        raise RuntimeError("rich message request failed") from None
    if not j.get("ok"):
        raise RuntimeError(str(j.get("description"))[:150])


async def _screen(c: CallbackQuery, text: str, kb) -> None:
    """Show a card screen: in place when the current message is a photo card, otherwise replace the message."""
    if getattr(c.message, "photo", None):
        return await safe_edit(c.message, text, kb)
    title, sub, accent = _section_of(text)
    try:
        png = await asyncio.to_thread(cards.section_card, title, sub, accent)
        await c.message.answer_photo(BufferedInputFile(png, filename="card.png"), caption=text, reply_markup=kb)
    except Exception:
        await c.message.answer(text, reply_markup=kb)
    try:
        await c.message.delete()
    except Exception:
        pass


async def show_rich(c: CallbackQuery, content: dict, kb) -> None:
    """Replace the current message with a rich table message (HTML, then Markdown); last resort: a card with plain text."""
    ph = _premium_html(content["html"])
    tries = [({"html": ph}, True)] if ph != content["html"] else []
    tries += [({"html": content["html"]}, False), ({"markdown": content["md"]}, False)]
    for body, prem in tries:
        try:
            await send_rich(c.message.chat.id, body, kb, premium_on=prem)
        except Exception as e:
            log.warning("rich message (%s) failed: %s", next(iter(body)), e)
            continue
        try:
            await c.message.delete()
        except Exception:
            pass
        return
    await _screen(c, content["text"], kb)


@router.callback_query(F.data == "pl:plans")
async def cb_plans(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_rich(c, await plans_content(c.from_user.id), await _plans_kb())
    await c.answer()


@router.callback_query(F.data.startswith("pl:d:"))
async def cb_detail(c: CallbackQuery, state: FSMContext):
    await state.clear()
    kb = K.kb([K.B("💬 Buy this plan", url=f"https://t.me/{await _contact()}", style="success")], [K.B("« Plans", "pl:plans", "primary")])
    await show_rich(c, await detail_content(c.from_user.id, c.data.split(":")[2]), kb)
    await c.answer()


# ------------------------------------------------------------------ referral
async def bot_username() -> str:
    if not _BOT["username"]:
        _BOT["username"] = (await ctx.bot.get_me()).username
    return _BOT["username"]


async def referral_content(uid: int) -> dict:
    db = ctx.db
    n, d = await cfg_int(db, "ref_n", 8), await cfg_int(db, "ref_days", 2)
    total = await db.scalar("SELECT COUNT(*) FROM referrals WHERE referrer=?", (uid,))
    key, until = await user_plan(db, uid)
    plans = await load_plans(db)
    link = f"https://t.me/{await bot_username()}?start=ref_{uid}"
    done = total % n
    bar = ("🟩" * done + "⬜" * (n - done)) if n <= 12 else ""
    rows = [("🔗 Your link", f"<code>{esc(link)}</code>"), ("📊 Progress", f"{bar} {done}/{n}".strip()), ("👥 Total invited", str(total)),
            ("🎉 Rewards earned", str(total // n)), ("📅 Free days earned", str((total // n) * d)),
            ("💎 Your plan", _pname(plans, key)), ("⏳ Expires", fmt_dt(until) if until else "–")]
    head = ("📋 Field", "📈 Value")
    sub = f"Invite {n} friends, get {d} days free."
    text = (f"🎁 <b>Refer &amp; Earn</b>\n{sub}\n\n<blockquote>🔗 Your link:\n<code>{esc(link)}</code></blockquote>\n"
            + "\n".join(f"{a}: <b>{esc(re.sub(r'<[^>]+>', '', b))}</b>" for a, b in rows[1:]))
    return {"html": f"<h2>🎁 Refer &amp; Earn</h2><p>{esc(sub)}</p>" + _html_table(head, rows),
            "md": f"# 🎁 Refer & Earn\n\n{sub}\n\n" + _md_table(head, [(a, ("`" + link + "`") if k == 0 else b) for k, (a, b) in enumerate(rows)]),
            "text": text}


@router.callback_query(F.data == "pl:ref")
async def cb_ref(c: CallbackQuery, state: FSMContext):
    await state.clear()
    if (await ctx.db.sget("ref_on")) == "0":
        return await c.answer("Referral is off right now", show_alert=True)
    link = f"https://t.me/{await bot_username()}?start=ref_{c.from_user.id}"
    kb = K.kb([K.B("📤 Share link", url="https://t.me/share/url?url=" + link + "&text=Track%20ban%20and%20removal%20of%20social%20accounts", style="success")],
              [K.B("💎 Plans", "pl:plans", "primary"), K.BACK()])
    await show_rich(c, await referral_content(c.from_user.id), kb)
    await c.answer()


class RefMW(BaseMiddleware):
    """Counts a referral when a NEW user opens the bot through someone's link."""
    async def __call__(self, handler, event, data):
        try:
            await _maybe_ref(event)
        except Exception:
            log.exception("referral tracking failed")
        return await handler(event, data)


async def _maybe_ref(update) -> None:
    msg = getattr(update, "message", None)
    mo = REF_RX.match(getattr(msg, "text", None) or "") if msg is not None else None
    if not mo:
        return
    db, referee, referrer = ctx.db, msg.from_user.id, int(mo.group(1))
    if referee == referrer or (await db.sget("ref_on")) == "0":
        return
    if await db.one("SELECT 1 x FROM users WHERE tg_id=?", (referee,)):            # already known = not a new user
        return
    if not await db.one("SELECT 1 x FROM users WHERE tg_id=?", (referrer,)) or await db.one("SELECT 1 x FROM referrals WHERE referee=?", (referee,)):
        return
    await db.x("INSERT INTO referrals(referee,referrer,created_at) VALUES(?,?,?)", (referee, referrer, int(time.time())))
    n, d = await cfg_int(db, "ref_n", 8), await cfg_int(db, "ref_days", 2)
    total = await db.scalar("SELECT COUNT(*) FROM referrals WHERE referrer=?", (referrer,))
    if total % n:
        return await send(referrer, f"👥 <b>New referral!</b> {total % n}/{n} for your next reward.")
    key, until = await user_plan(db, referrer)
    plan = key if until else (await db.sget("ref_plan") or "basic")
    until = await grant(db, referrer, plan, d)
    await send(referrer, f"🎉 <b>Reward unlocked!</b>\n{n} referrals reached: <b>+{d} days</b> of "
                         f"<b>{esc(_pname(await load_plans(db), plan))}</b>.\nActive until {fmt_dt(until)}.")


# ------------------------------------------------------------------ admin screens
def _owner(uid) -> bool:
    return uid in cfg.ADMIN_IDS


async def view_home():
    db = ctx.db
    plans = await load_plans(db)
    cur = await db.sget("plans_currency") or "₹"
    n, d = await cfg_int(db, "ref_n", 8), await cfg_int(db, "ref_days", 2)
    open_on = (await db.sget("open_mode")) == "1"
    ref_on = (await db.sget("ref_on")) != "0"
    lines = [f"• <b>{esc(p['name'])}</b>  {cur}{esc(p['price'])}  •  {p['targets']} targets  •  {p['min_interval']} min"
             + ("" if p.get("active", True) else "  <i>(hidden)</i>") for p in plans]
    text = ("💎 <b>Plans &amp; Referral</b>\nEdit plans, referral rule and access\n\n" + "\n".join(lines)
            + f"\n\n🎁 Referral: <b>{'ON' if ref_on else 'OFF'}</b> — {n} referrals = {d} days\n"
            f"🌍 Open registration: <b>{'ON' if open_on else 'OFF'}</b>\n"
            "<i>Plan limits are saved but not enforced yet. Target limits of users and admins are enforced.</i>")
    rows = [[K.B(f"✏️ {p['name']}", f"ad:pl:p:{p['key']}", "primary") for p in plans[i:i + 2]] for i in range(0, len(plans), 2)]
    rows += [[K.B("🎁 Referral settings", "ad:pl:ref", "success"), K.B("💱 Currency", "ad:pl:cur")],
             [K.B("🌍 Open registration: ON" if open_on else "🌍 Open registration: OFF", "ad:pl:open", "danger" if open_on else "success")],
             [K.B("🛡 Team & limits", "ad:pl:team", "primary"), K.B("🏆 Referrals", "ad:pl:lb", "success")],
             [K.B("🎟 Grant plan to a user", "ad:pl:grant", "primary"), K.B("♻️ Reset plans", "ad:pl:reset", "danger")],
             [K.B("« Admin Panel", "ad:home")]]
    return text, K.kb(*rows)


async def view_plan(key: str):
    plans = await load_plans(ctx.db)
    p = next((x for x in plans if x["key"] == key), None)
    if not p:
        return "❌ Plan not found.", K.kb([K.B("« Plans", "ad:pl")])
    cur = await ctx.db.sget("plans_currency") or "₹"
    text = (f"✏️ <b>{esc(p['name'])}</b>\nEdit this plan\n\n💰 Price: <b>{cur}{esc(p['price'])}</b> / month\n"
            f"🎯 Targets: <b>{p['targets']}</b>\n⏱ Fastest check: <b>{p['min_interval']} min</b>\n"
            f"🎬 Reels: <b>{p['reels']}</b>   📖 Stories: <b>{p['stories']}</b>\n📡 Alert groups: <b>{p['groups']}</b>")
    k = lambda f, label: K.B(f"{label}: {p[f]}", f"ad:pl:e:{key}:{f}")        # noqa: E731
    rows = [[K.B("✏️ Name", f"ad:pl:e:{key}:name"), k("price", "💰 Price")],
            [k("targets", "🎯 Targets"), k("min_interval", "⏱ Min interval")],
            [k("reels", "🎬 Reels"), k("stories", "📖 Stories")], [k("groups", "📡 Alert groups")]]
    rows += [[K.B(("✅ " if p.get(f) else "⬜ ") + label, f"ad:pl:t:{key}:{f}", "success" if p.get(f) else None)] for f, label in BOOLS.items()]
    rows.append([K.B("« Plans", "ad:pl")])
    return text, K.kb(*rows)


async def view_ref():
    db = ctx.db
    n, d = await cfg_int(db, "ref_n", 8), await cfg_int(db, "ref_days", 2)
    on = (await db.sget("ref_on")) != "0"
    plan = await db.sget("ref_plan") or "basic"
    text = (f"🎁 <b>Referral settings</b>\nHow friends earn free days\n\nStatus: <b>{'ON' if on else 'OFF'}</b>\n"
            f"Referrals needed: <b>{n}</b>\nReward: <b>{d} days</b> of <b>{esc(_pname(await load_plans(db), plan))}</b>\n\n"
            "<i>A referral counts when a brand-new user opens the bot from the link. The reward repeats every time the count "
            "reaches another multiple.</i>")
    return text, K.kb([K.B("🔴 Turn OFF" if on else "🟢 Turn ON", "ad:pl:rt", "danger" if on else "success")],
                      [K.B(f"👥 Needed: {n}", "ad:pl:r:ref_n"), K.B(f"📅 Days: {d}", "ad:pl:r:ref_days")],
                      [K.B("🔁 Reward plan: " + _pname(await load_plans(db), plan), "ad:pl:rp", "primary")],
                      [K.B("« Plans", "ad:pl")])


async def team_content() -> dict:
    """Owner + admins: targets used / limit / left, referrals."""
    db = ctx.db
    rows = []
    ids = list(cfg.ADMIN_IDS) + [r["tg_id"] for r in await db.q("SELECT tg_id FROM users WHERE is_admin=1") if r["tg_id"] not in cfg.ADMIN_IDS]
    for uid in ids:
        u = await usage(db, uid, True)
        row = await db.one("SELECT full_name, username FROM users WHERE tg_id=?", (uid,))
        name = ((row["full_name"] if row else None) or (("@" + row["username"]) if row and row["username"] else str(uid)))[:16]
        rows.append((("👑 " if uid in cfg.ADMIN_IDS else "🛡 ") + name, f"{u['used']}/" + ("∞" if u["limit"] is None else str(u["limit"])),
                     "∞" if u["left"] is None else str(u["left"]), str(u["refs"])))
    head = ("👤 Admin", "🎯 Used", "✅ Left", "🎁 Refs")
    note = "Owner is always unlimited. An admin without a limit is unlimited too."
    text = "🛡 <b>Team</b>\n\n" + "\n".join(f"{esc(a)}: {b} • left {c} • refs {d}" for a, b, c, d in rows) + f"\n\n{note}"
    return {"html": "<h2>🛡 Team</h2>" + _html_table(head, rows) + f"<p>{esc(note)}</p>",
            "md": "# 🛡 Team\n\n" + _md_table(head, rows) + f"\n\n{note}", "text": text, "ids": ids}


async def leaderboard_content() -> dict:
    db = ctx.db
    top = await db.q("SELECT referrer, COUNT(*) n FROM referrals GROUP BY referrer ORDER BY n DESC LIMIT 10")
    n_need = await cfg_int(db, "ref_n", 8)
    rows = []
    for i, r in enumerate(top, 1):
        u = await db.one("SELECT full_name, username FROM users WHERE tg_id=?", (r["referrer"],))
        name = ((u["full_name"] if u else None) or (("@" + u["username"]) if u and u["username"] else str(r["referrer"])))[:16]
        rows.append((f"{i}. {name}", str(r["n"]), str(r["n"] // n_need), str(r["referrer"])))
    head = ("🏆 Top referrers", "👥 Invited", "🎉 Rewards", "🆔 ID")
    if not rows:
        return {"html": "<h2>🏆 Referrals</h2><p>No referrals yet.</p>", "md": "# 🏆 Referrals\n\nNo referrals yet.", "text": "🏆 No referrals yet."}
    total = await db.scalar("SELECT COUNT(*) FROM referrals")
    return {"html": "<h2>🏆 Referrals</h2>" + _html_table(head, rows) + f"<p>Total referred users: {total}</p>",
            "md": "# 🏆 Referrals\n\n" + _md_table(head, rows) + f"\n\nTotal referred users: {total}",
            "text": "🏆 <b>Referrals</b>\n\n" + "\n".join(f"{esc(a)}: {b} invited • {c} rewards" for a, b, c, _ in rows)}


async def _deny(c: CallbackQuery) -> bool:
    if _owner(c.from_user.id):
        return False
    await c.answer("Owner only", show_alert=True)
    return True


@router.callback_query(F.data == "ad:pl")
async def cb_home(c: CallbackQuery, state: FSMContext):
    if await _deny(c):
        return
    await state.clear()
    text, kb = await view_home()
    await _screen(c, text, kb)
    await c.answer()


@router.callback_query(F.data == "ad:pl:team")
async def cb_team(c: CallbackQuery, state: FSMContext):
    if await _deny(c):
        return
    await state.clear()
    t = await team_content()
    admins = [i for i in t["ids"] if i not in cfg.ADMIN_IDS]
    rows = [[K.B(f"🎯 Set limit · {i}", f"ad:pl:al:{i}", "primary") for i in admins[k:k + 2]] for k in range(0, len(admins), 2)]
    await show_rich(c, t, K.kb(*rows, [K.B("🏆 Referral leaderboard", "ad:pl:lb", "success")], [K.B("« Plans", "ad:pl")]))
    await c.answer()


@router.callback_query(F.data == "ad:pl:lb")
async def cb_lb(c: CallbackQuery, state: FSMContext):
    if await _deny(c):
        return
    await state.clear()
    await show_rich(c, await leaderboard_content(), K.kb([K.B("🛡 Team", "ad:pl:team", "primary")], [K.B("« Plans", "ad:pl")]))
    await c.answer()


@router.callback_query(F.data.startswith("ad:pl:al:"))
async def cb_alimit(c: CallbackQuery, state: FSMContext):
    if await _deny(c):
        return
    uid = int(c.data.split(":")[3])
    row = await ctx.db.one("SELECT is_admin FROM users WHERE tg_id=?", (uid,))
    if not row or not row["is_admin"]:
        return await c.answer("That user is not an admin", show_alert=True)
    await state.set_state(PL.alimit)
    await state.update_data(uid=uid)
    await _screen(c, f"🎯 <b>Target limit for admin <code>{uid}</code></b>\n\nSend a number (example <code>20</code>).\n"
                     "Send <code>0</code> to remove the limit (unlimited).", K.kb([K.B("« Team", "ad:pl:team")]))
    await c.answer()


@router.message(PL.alimit, F.text)
async def got_alimit(m: Message, state: FSMContext):
    if not _owner(m.from_user.id):
        return
    try:
        n = int(m.text.strip())
        assert 0 <= n <= 100000
    except Exception:
        return await m.answer("❌ Send a whole number (0 = unlimited).")
    uid = (await state.get_data())["uid"]
    await state.clear()
    if n == 0:
        await ctx.db.x("DELETE FROM admin_limits WHERE tg_id=?", (uid,))
    else:
        await ctx.db.x("INSERT INTO admin_limits(tg_id,max_targets) VALUES(?,?) ON CONFLICT(tg_id) DO UPDATE SET max_targets=excluded.max_targets", (uid, n))
    await send(uid, "ℹ️ Your target limit was set to <b>" + ("unlimited" if n == 0 else str(n)) + "</b>.")
    await m.answer("✅ Saved: " + ("unlimited" if n == 0 else f"{n} targets") + f" for <code>{uid}</code>.",
                   reply_markup=K.kb([K.B("🛡 Team", "ad:pl:team", "primary")], [K.B("« Plans", "ad:pl")]))


@router.callback_query(F.data.startswith("ad:pl:p:"))
async def cb_plan(c: CallbackQuery, state: FSMContext):
    if await _deny(c):
        return
    await state.clear()
    text, kb = await view_plan(c.data.split(":")[3])
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data.startswith("ad:pl:t:"))
async def cb_toggle(c: CallbackQuery):
    if await _deny(c):
        return
    _, _, _, key, field = c.data.split(":")
    plans = await load_plans(ctx.db)
    for p in plans:
        if p["key"] == key and field in BOOLS:
            p[field] = not p.get(field, False)
    await save_plans(ctx.db, plans)
    text, kb = await view_plan(key)
    await safe_edit(c.message, text, kb)
    await c.answer("Saved")


@router.callback_query(F.data.startswith("ad:pl:e:"))
async def cb_edit(c: CallbackQuery, state: FSMContext):
    if await _deny(c):
        return
    _, _, _, key, field = c.data.split(":")
    label, kind = FIELDS.get(field, (field, "text"))
    await state.set_state(PL.edit)
    await state.update_data(key=key, field=field)
    await safe_edit(c.message, f"✏️ <b>{label}</b>\n\nSend the new value" + (" (a number)." if kind == "int" else ".")
                    , K.kb([K.B("« Cancel", f"ad:pl:p:{key}")]))
    await c.answer()


@router.message(PL.edit, F.text)
async def got_edit(m: Message, state: FSMContext):
    if not _owner(m.from_user.id):
        return
    d = await state.get_data()
    key, field = d.get("key"), d.get("field")
    label, kind = FIELDS.get(field, (field, "text"))
    val = m.text.strip()
    if kind == "int":
        if not val.isdigit() or int(val) > 100000:
            return await m.answer("❌ Send a whole number.")
        val = int(val)
    elif not val or len(val) > (12 if field == "name" else 10):
        return await m.answer("❌ That is too long or empty.")
    plans = await load_plans(ctx.db)
    for p in plans:
        if p["key"] == key:
            p[field] = val
    await save_plans(ctx.db, plans)
    await state.clear()
    text, kb = await view_plan(key)
    await m.answer(f"✅ {label} saved.\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "ad:pl:ref")
async def cb_refset(c: CallbackQuery, state: FSMContext):
    if await _deny(c):
        return
    await state.clear()
    text, kb = await view_ref()
    await safe_edit(c.message, text, kb)
    await c.answer()


@router.callback_query(F.data == "ad:pl:rt")
async def cb_ref_toggle(c: CallbackQuery):
    if await _deny(c):
        return
    await ctx.db.sset("ref_on", "0" if (await ctx.db.sget("ref_on")) != "0" else "1")
    text, kb = await view_ref()
    await safe_edit(c.message, text, kb)
    await c.answer("Saved")


@router.callback_query(F.data == "ad:pl:rp")
async def cb_ref_plan(c: CallbackQuery):
    if await _deny(c):
        return
    keys = [p["key"] for p in await load_plans(ctx.db) if p["key"] != "free"] or ["basic"]
    cur = await ctx.db.sget("ref_plan") or "basic"
    await ctx.db.sset("ref_plan", keys[(keys.index(cur) + 1) % len(keys)] if cur in keys else keys[0])
    text, kb = await view_ref()
    await safe_edit(c.message, text, kb)
    await c.answer("Saved")


@router.callback_query(F.data.startswith("ad:pl:r:"))
async def cb_ref_num(c: CallbackQuery, state: FSMContext):
    if await _deny(c):
        return
    field = c.data.split(":")[3]
    await state.set_state(PL.ref)
    await state.update_data(field=field)
    await safe_edit(c.message, "👥 <b>Referrals needed</b>\n\nSend a number (1 to 100)." if field == "ref_n"
                    else "📅 <b>Reward days</b>\n\nSend a number of days (1 to 365).", K.kb([K.B("« Cancel", "ad:pl:ref")]))
    await c.answer()


@router.message(PL.ref, F.text)
async def got_ref_num(m: Message, state: FSMContext):
    if not _owner(m.from_user.id):
        return
    field = (await state.get_data()).get("field")
    hi = 100 if field == "ref_n" else 365
    if not m.text.strip().isdigit() or not 1 <= int(m.text.strip()) <= hi:
        return await m.answer(f"❌ Send a number from 1 to {hi}.")
    await ctx.db.sset(field, str(int(m.text.strip())))
    await state.clear()
    text, kb = await view_ref()
    await m.answer("✅ Saved.\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "ad:pl:open")
async def cb_open(c: CallbackQuery):
    if await _deny(c):
        return
    await ctx.db.sset("open_mode", "0" if (await ctx.db.sget("open_mode")) == "1" else "1")
    text, kb = await view_home()
    await _screen(c, text, kb)
    await c.answer("Saved")


@router.callback_query(F.data == "ad:pl:cur")
async def cb_cur(c: CallbackQuery, state: FSMContext):
    if await _deny(c):
        return
    cur = await ctx.db.sget("plans_currency") or "₹"
    await ctx.db.sset("plans_currency", {"₹": "$", "$": "€", "€": "₹"}.get(cur, "₹"))
    text, kb = await view_home()
    await _screen(c, text, kb)
    await c.answer("Currency changed")


@router.callback_query(F.data == "ad:pl:grant")
async def cb_grant(c: CallbackQuery, state: FSMContext):
    if await _deny(c):
        return
    await state.set_state(PL.grant)
    keys = ", ".join(p["key"] for p in await load_plans(ctx.db))
    await safe_edit(c.message, f"🎟 <b>Grant plan</b>\n\nSend: <code>user_id plan days</code>\nExample: <code>123456789 pro 30</code>\nPlans: {keys}",
                    K.kb([K.B("« Cancel", "ad:pl")]))
    await c.answer()


@router.message(PL.grant, F.text)
async def got_grant(m: Message, state: FSMContext):
    if not _owner(m.from_user.id):
        return
    parts = m.text.split()
    plans = await load_plans(ctx.db)
    if len(parts) != 3 or not parts[0].isdigit() or not parts[2].isdigit() or parts[1].lower() not in [p["key"] for p in plans] or not 1 <= int(parts[2]) <= 3650:
        return await m.answer("❌ Use: <code>user_id plan days</code>, for example <code>123456789 pro 30</code>.")
    uid, plan, days = int(parts[0]), parts[1].lower(), int(parts[2])
    if not await ctx.db.one("SELECT 1 x FROM users WHERE tg_id=?", (uid,)):
        return await m.answer("❌ That user has never opened the bot.")
    until = await grant(ctx.db, uid, plan, days)
    await state.clear()
    await send(uid, f"🎁 You received <b>{esc(_pname(plans, plan))}</b> for {days} days. Active until {fmt_dt(until)}.")
    text, kb = await view_home()
    await m.answer(f"✅ Granted <b>{esc(_pname(plans, plan))}</b> to <code>{uid}</code> until {fmt_dt(until)}.\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "ad:pl:reset")
async def cb_reset(c: CallbackQuery):
    if await _deny(c):
        return
    await safe_edit(c.message, "⚠️ Reset all plans to the defaults?", K.kb([K.B("♻️ Yes, reset", "ad:pl:reset2", "danger"), K.B("Cancel", "ad:pl")]))
    await c.answer()


@router.callback_query(F.data == "ad:pl:reset2")
async def cb_reset2(c: CallbackQuery):
    if await _deny(c):
        return
    await save_plans(ctx.db, copy.deepcopy(DEFAULT_PLANS))
    text, kb = await view_home()
    await safe_edit(c.message, text, kb)
    await c.answer("Plans reset")
