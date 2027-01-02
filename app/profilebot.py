"""Profile Bots: the Telegram UB asks an Instagram profile bot for the profile, so the paid / limited APIs are needed less.

Two bots are supported, each with its own ON / OFF switch (Admin Panel -> 👤 Profile Bot). Only bots that are ON are asked;
when both are ON the "first" one is asked first and the other is the backup.

  text  @instaprofilesapp  replies with text:  Username / Full Name / Bio / Followers / Following / Posts / Private / Verified
                           -> exact numbers and the blue tick (used for Verification monitoring)
  beem  @beem              replies with a profile CARD (image) with the name, followers, following and posts.
                           The card is read with OCR (tesseract). Numbers like 13.9K are approximate; no blue tick information.
                           "No Instagram account" from beem is a NOT-FOUND signal (still confirmed by the other steps).

If no bot gives an answer the normal APIs are used as before.
"""
from __future__ import annotations

import asyncio
import io
import logging
import re
import shutil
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
BOTS = ("text", "beem")
LABEL = {"text": "Text bot", "beem": "Beem"}
DEFAULTS = {"text": ("profile_bot", DEFAULT_BOT, "profile_bot_cmd", DEFAULT_CMD), "beem": ("pb_beem_user", "beem", "pb_beem_cmd", "/ig {u}")}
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


async def _probe_text(userbot, db, username: str, wait: int = 60) -> Outcome:
    """Text bot. ok (profile data) | error (bot silent / said 'Failed' / userbot down). Never 'gone': its failures are not proof of a ban."""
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




# ------------------------------------------------------------------ beem: profile card (image) -> OCR
def ocr_ready() -> bool:
    try:
        import pytesseract  # noqa: F401
        from PIL import Image  # noqa: F401
    except ImportError:
        return False
    return bool(shutil.which("tesseract"))


def _words(img, psm: int) -> list[dict]:
    import pytesseract
    d = pytesseract.image_to_data(img, config=f"--psm {psm}", output_type=pytesseract.Output.DICT)
    return [{"t": t.strip(), "x": d["left"][i], "w": d["width"][i], "y": d["top"][i] + d["height"][i] / 2, "h": d["height"][i]}
            for i, t in enumerate(d["text"]) if t.strip()]


def _digits(img) -> str:
    import pytesseract
    return pytesseract.image_to_string(img, config="--psm 7 -c tessedit_char_whitelist=0123456789.KMB").strip()


def to_int(s: str | None) -> int | None:
    """'13.9K' -> 13900, '1,234' -> 1234, 'O' -> 0."""
    m = re.fullmatch(r"(\d[\d.,]*)\s?([KMB]?)", (s or "").strip().upper().replace("O", "0"))
    if not m:
        return None
    n = float(m[1].replace(",", ""))
    return int(round(n * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[m[2]]))


def read_card(data: bytes) -> dict:
    """Beem card image -> {name, followers, following, posts} as the text shown on the card (e.g. '13.9K'). {} if it is not a card."""
    from PIL import Image, ImageOps
    img = Image.open(io.BytesIO(data)).convert("L")
    return _read_card_img(ImageOps.invert(img.resize((img.width * 3, img.height * 3), Image.LANCZOS)))


def _read_card_img(img) -> dict:
    from PIL import Image, ImageOps
    words = _words(img, 11)
    user = next((w for w in words if w["t"].startswith("@")), None)
    if not user:
        return {}
    info: dict = {}
    left = user["x"] - user["h"]
    # name = the line right above the @username (the far-away Instagram icon is not part of it)
    above = sorted((w for w in words if w["x"] >= left and user["h"] < user["y"] - w["y"] < user["h"] * 4), key=lambda w: w["x"])
    name, end = [], None
    for w in above:
        if end is not None and w["x"] - end > w["h"] * 3:
            break
        name.append(w["t"])
        end = w["x"] + w["w"]
    info["name"] = " ".join(name).strip(" |[]")
    # stats strip under the username, read on its own
    strip = img.crop((max(0, int(left)), int(user["y"] + user["h"] * 2.5), img.width, int(user["y"] + user["h"] * 9)))
    for psm in (11, 6, 7):
        text = " ".join(w["t"] for w in _words(strip, psm))
        for key in ("Followers", "Following", "Posts"):
            f = re.search(rf"(?<![A-Za-z])(\d[\d.,]*\s?[KMB]?|[Oo])\W*{key}", text, re.I)
            if f:
                info.setdefault(key.lower(), f.group(1).replace(" ", "").replace("O", "0").replace("o", "0"))
    # a lone "0" is sometimes missed: zoom in on the number left of its label
    for w in _words(strip, 11):
        for key in ("Followers", "Following", "Posts"):
            if key.lower() in info or key.lower() not in w["t"].lower():
                continue
            h = w["h"]
            box = strip.crop((max(0, w["x"] - h * 4), int(w["y"] - h), w["x"] - h // 5, int(w["y"] + h)))
            box = box.resize((box.width * 2, box.height * 2), Image.LANCZOS)
            num = _digits(ImageOps.expand(box, 20, fill=box.getpixel((0, 0))))
            if re.fullmatch(r"\d[\d.]*[KMB]?", num):
                info[key.lower()] = num
    return info


def _button_urls(m) -> list[str]:
    return [b.url for row in (getattr(m, "buttons", None) or []) for b in row if getattr(b, "url", None)]


async def _probe_beem(userbot, db, username: str, wait: int = 40) -> Outcome:
    """ok (name + followers/following/posts, approximate) | suspect ('No Instagram account') | error (silent / card unreadable / no OCR)."""
    if not await asyncio.to_thread(ocr_ready):
        return Outcome("error", "profilebot", detail="OCR is not installed on the server (apt install tesseract-ocr; pip install pytesseract)")
    client = getattr(userbot, "client", None)
    if not client:
        return Outcome("error", "profilebot", detail="Telegram UB is not logged in (Admin → Telegram UB)")
    bot, tpl = await _bot_cfg(db, "beem")
    u = username.lstrip("@")
    async with userbot._probe_lock:
        try:
            sent = await client.send_message(bot, tpl.replace("{u}", u))
            card, deadline = None, time.time() + wait
            while time.time() < deadline and card is None:
                await asyncio.sleep(2)
                for m in sorted(await client.get_messages(bot, limit=10, min_id=sent.id), key=lambda x: x.id):
                    if m.out:
                        continue
                    if getattr(m, "photo", None):
                        urls = " ".join(_button_urls(m)).lower()
                        if "instagram.com" in urls and u.lower() not in urls:
                            continue                                  # the reply to an older request
                        card = m
                        break
                    if "no instagram account" in (m.raw_text or "").lower():
                        return Outcome("suspect", "profilebot", detail=f"@{bot}: no Instagram account")
            if card is None:
                return Outcome("error", "profilebot", detail=f"@{bot} did not respond within {wait}s")
            raw = await card.download_media(bytes)
        except Exception as e:
            name = type(e).__name__
            log.warning("beem probe failed: %s: %s", name, e)
            if name == "FloodWaitError":
                userbot._flood_until = time.time() + int(getattr(e, "seconds", 60))
            return Outcome("error", "profilebot", detail=f"{name}: {str(e)[:120]}")
    try:
        info = await asyncio.to_thread(read_card, raw)
    except Exception as e:
        return Outcome("error", "profilebot", detail=f"card could not be read ({type(e).__name__})")
    fol, fing, posts = to_int(info.get("followers")), to_int(info.get("following")), to_int(info.get("posts"))
    if fol is None and fing is None and posts is None:
        return Outcome("error", "profilebot", detail="card could not be read (no numbers found)")
    approx = any(re.search(r"[KMB]", str(info.get(k) or "")) for k in ("followers", "following", "posts"))
    return Outcome("ok", "profilebot", {"username": u, "full_name": info.get("name") or None, "bio": None, "followers": fol, "following": fing,
                                       "posts": posts, "private": None, "verified": None, "approx": approx})


# ------------------------------------------------------------------ choosing the bot(s)
async def _bot_cfg(db, slot: str) -> tuple[str, str]:
    ku, du, kc, dc = DEFAULTS[slot]
    bot = (await db.sget(ku) or du).lstrip("@")
    cmd = await db.sget(kc) or dc
    return bot, cmd if "{u}" in cmd else dc


async def bot_on(db, slot: str) -> bool:
    return (await db.sget(f"pb_on_{slot}") or ("1" if slot == "text" else "0")) == "1"


async def order(db) -> list[str]:
    first = await db.sget("pb_first") or "text"
    first = first if first in BOTS else "text"
    return [first] + [b for b in BOTS if b != first]


async def run_bot(slot: str, userbot, db, username: str, wait: int = 60) -> Outcome:
    return await (_probe_text(userbot, db, username, wait) if slot == "text" else _probe_beem(userbot, db, username, min(wait, 40)))


async def probe(userbot, db, username: str, wait: int = 60, need_verified: bool = False) -> Outcome:
    """Ask the profile bots that are switched ON, in the owner's order, until one gives the profile.
    ok = profile data | suspect = a bot said "no such account" (needs the other steps / confirmation) | error = nothing usable.
    need_verified: only bots that report the blue tick are asked (beem does not)."""
    if not getattr(userbot, "client", None):
        return Outcome("error", "profilebot", detail="Telegram UB is not logged in (Admin → Telegram UB)")
    neg, errs = None, []
    for slot in await order(db):
        if not await bot_on(db, slot) or (need_verified and slot == "beem"):
            continue
        o = await run_bot(slot, userbot, db, username, wait)
        if o.kind == "ok":
            return o
        if o.kind == "suspect":
            neg = neg or o
        else:
            errs.append(f"{LABEL[slot]}: {o.detail}")
    if neg:
        return neg
    return Outcome("error", "profilebot", detail=" | ".join(errs)[:240] if errs else "no profile bot is switched ON (Admin → Profile Bot)")


# ------------------------------------------------------------------ admin screens
def _is_admin(c, user) -> bool:
    return bool(user and user.get("is_admin")) or c.from_user.id in cfg.ADMIN_IDS


def _back(to: str = "ad:pb"):
    return K.kb([K.B("« Back", to)])


async def _screen():
    db = ctx.db
    ub = await ctx.engine.userbot.status()
    on_v, det = await enabled(db), (await db.sget("profile_bot_details")) == "1"
    first = (await order(db))[0]
    ready = await asyncio.to_thread(ocr_ready)
    t_bot, t_cmd = await _bot_cfg(db, "text")
    b_bot, b_cmd = await _bot_cfg(db, "beem")
    t_on, b_on = await bot_on(db, "text"), await bot_on(db, "beem")
    onoff = lambda x: "🟢 ON" if x else "🔴 OFF"       # noqa: E731
    text = ("👤 <b>Profile Bots</b>\n"
            "<blockquote>Telegram UB asks these bots for a profile before any API is used. Only bots that are ON are asked. "
            "If both are ON, the first one is asked first and the other is the backup.</blockquote>\n"
            f"1️⃣ <b>Text bot</b> @{esc(t_bot)} · <code>{esc(t_cmd)}</code> · {onoff(t_on)}\n"
            "   <i>exact numbers + blue tick</i>\n"
            f"2️⃣ <b>Beem</b> @{esc(b_bot)} · <code>{esc(b_cmd)}</code> · {onoff(b_on)}\n"
            f"   <i>card image read with OCR: name, followers, following, posts (approximate, no blue tick)</i> · OCR {'✅ ready' if ready else '❌ not installed'}\n\n"
            f"🥇 First: <b>{LABEL[first]}</b>\n"
            f"📱 Telegram UB: {'✅ ' + esc(ub.get('name', '')) if ub.get('logged_in') else '❌ not logged in (Admin → Telegram UB)'}\n"
            f"⚙️ Verification via bot: {onoff(on_v)} <i>(text bot only)</i>\n"
            f"🔎 Details via bots first: {onoff(det)}")
    sw = lambda on, lab, cb: K.B(f"{'🟢' if on else '🔴'} {lab}: {'ON' if on else 'OFF'}", cb, "success" if on else "danger")   # noqa: E731
    return text, K.kb([sw(t_on, "Text bot", "ad:pb:b:text"), sw(b_on, "Beem", "ad:pb:b:beem")],
                      [K.B(f"🥇 First: {LABEL[first]} (tap to swap)", "ad:pb:f", "primary")],
                      [K.B("✏️ Text bot name", "ad:pb:n:text", "primary"), K.B("⌨️ Text command", "ad:pb:c:text", "primary")],
                      [K.B("✏️ Beem name", "ad:pb:n:beem", "primary"), K.B("⌨️ Beem command", "ad:pb:c:beem", "primary")],
                      [K.B("🧪 Test a username", "ad:pb:test", "success")],
                      [sw(on_v, "Verification", "ad:pb:t"), sw(det, "Details via bots", "ad:pb:d")],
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


@router.callback_query(F.data.startswith("ad:pb:b:"))
async def cb_bot_switch(c: CallbackQuery, state: FSMContext, user: dict):
    if not _is_admin(c, user):
        return await c.answer()
    slot = c.data.split(":")[3]
    if slot in BOTS:
        await ctx.db.sset(f"pb_on_{slot}", "0" if await bot_on(ctx.db, slot) else "1")
    await c.answer("Saved")
    await cb_pb(c, state, user)


@router.callback_query(F.data == "ad:pb:f")
async def cb_first(c: CallbackQuery, state: FSMContext, user: dict):
    if not _is_admin(c, user):
        return await c.answer()
    await ctx.db.sset("pb_first", (await order(ctx.db))[1])
    await c.answer("Saved")
    await cb_pb(c, state, user)


@router.callback_query(F.data.in_({"ad:pb:set", "ad:pb:cmd"}))
@router.callback_query(F.data.startswith(("ad:pb:n:", "ad:pb:c:")))
async def cb_set(c: CallbackQuery, state: FSMContext, user: dict):
    if not _is_admin(c, user):
        return await c.answer()
    parts = c.data.split(":")
    slot = parts[3] if len(parts) > 3 else "text"
    is_name = parts[2] in ("set", "n")
    if slot not in BOTS:
        return await c.answer()
    await state.set_state(PB.bot if is_name else PB.cmd)
    await state.update_data(slot=slot)
    if is_name:
        await safe_edit(c.message, f"👤 Send the username of the {LABEL[slot]}.\nExample: <code>@{DEFAULTS[slot][1]}</code>", _back())
    else:
        await safe_edit(c.message, "⌨️ Send the command the bot understands. Use <code>{u}</code> where the username goes.\n"
                        "Example: <code>/ig {u}</code>", _back())
    await c.answer()


@router.message(PB.bot, F.text)
async def got_bot(m: Message, state: FSMContext, user: dict):
    name = m.text.strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", name):
        return await m.answer("❌ Invalid bot username. Example: <code>@instaprofilesapp</code>", reply_markup=_back())
    slot = (await state.get_data()).get("slot", "text")
    await ctx.db.sset(DEFAULTS[slot][0], name)
    if slot == "text":
        await ctx.db.sset("profile_bot_started", None)
    await state.clear()
    text, kb = await _screen()
    await m.answer(f"✅ {LABEL[slot]} saved.\n\n" + text, reply_markup=kb)


@router.message(PB.cmd, F.text)
async def got_cmd(m: Message, state: FSMContext, user: dict):
    cmd = m.text.strip()
    if "{u}" not in cmd or len(cmd) > 60:
        return await m.answer("❌ The command must contain <code>{u}</code>. Example: <code>/ig {u}</code>", reply_markup=_back())
    slot = (await state.get_data()).get("slot", "text")
    await ctx.db.sset(DEFAULTS[slot][2], cmd)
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
    wait = await m.answer("⏳ Asking the bots one by one (up to 60s each)...")
    L = [f"🧪 <b>@{esc(u)}</b>", ""]
    for slot in await order(ctx.db):
        o = await run_bot(slot, ctx.engine.userbot, ctx.db, u)
        tag = f"<b>{LABEL[slot]}</b> ({'ON' if await bot_on(ctx.db, slot) else 'OFF'})"
        if o.kind == "ok":
            d = o.data
            fv = lambda v: "—" if v is None else f"{v:,}"        # noqa: E731
            extra = "" if d.get("verified") is None else f"\n✔️ Verified: <b>{'Yes' if d['verified'] else 'No'}</b> · 🔒 Private: {'Yes' if d.get('private') else 'No'}"
            L.append(f"✅ {tag}\n<blockquote>📝 {esc(d.get('full_name') or '—')}\n👥 {fv(d['followers'])} followers · {fv(d['following'])} following · "
                     f"{fv(d['posts'])} posts{' (approx.)' if d.get('approx') else ''}{extra}</blockquote>")
        elif o.kind == "suspect":
            L.append(f"❓ {tag}: says the account does not exist\n<i>{esc(o.detail or '')}</i>")
        else:
            L.append(f"⚠️ {tag}: no usable answer\n<i>{esc(o.detail or '')}</i>")
    text, kb = await _screen()
    await safe_edit(wait, "\n".join(L) + "\n\n" + text, kb)
