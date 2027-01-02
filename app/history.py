"""📜 History: every user sees ALL of their own monitors and what happened to them, per platform, as tables."""
from __future__ import annotations

import json
import logging
import time

from aiogram import F, Router
from aiogram.types import CallbackQuery

from . import keyboards as K
from . import notify as N
from . import plans as PL
from .bot import Access, ctx
from .util import esc, fmt_dt, fmt_hms_long

log = logging.getLogger(__name__)
router = Router()
router.message.middleware(Access())
router.callback_query.middleware(Access())

PER_PAGE = 8
MON_MAX = 12
ORDER = ("instagram", "facebook", "tiktok", "telegram", "snapchat", "x", "youtube", "github", "pinterest")
DOWN = ("banned", "private", "inaccessible", "restricted")
EVENT = {"banned": "🔴 Banned", "private": "🔒 Went private", "inaccessible": "⛔ Not accessible", "restricted": "⚠️ Restricted",
         "deleted": "🗑 Deleted", "removed_early": "🗑 Removed early", "expired": "⌛ Expired", "changed": "🔄 Changed"}


def _label(t: dict) -> str:
    v = str(t.get("value") or "")
    if t.get("ttype") in ("reel", "story"):
        seg = [s for s in v.split("?")[0].rstrip("/").split("/") if s]
        v = ("…" + seg[-1][-10:]) if seg else v
        return f"{N.TYPE_LABEL.get(t['ttype'], '')} {v}"[:22]
    return ("@" if t.get("platform") != "telegram" else "") + v.lstrip("@")[:20]


def _watching(t: dict) -> str:
    st = t["status"]
    if st in ("deleted", "removed_early", "expired"):
        return "Ended"
    if t["ttype"] in ("reel", "story"):
        return "Removal"
    return "Unban" if st in DOWN else "Ban"


def _event(e: dict) -> str:
    if e["event"] == "back_online":
        return "🟢 Unbanned" if e["ttype"] in ("account", "channel", "bot") else "🟢 Back online"
    return EVENT.get(e["event"], "🔔 " + str(e["event"]).replace("_", " ").title())


def _time(e: dict) -> str:
    d = e.get("duration")
    return "–" if d is None else fmt_hms_long(d)


async def counts(uid: int) -> dict:
    mon = {r["platform"]: r["n"] for r in await ctx.db.q("SELECT platform, COUNT(*) n FROM targets WHERE owner_id=? GROUP BY platform", (uid,))}
    ev = {r["platform"]: r["n"] for r in await ctx.db.q("SELECT platform, COUNT(*) n FROM events WHERE owner_id=? GROUP BY platform", (uid,))}
    return {p: (mon.get(p, 0), ev.get(p, 0)) for p in ORDER if mon.get(p) or ev.get(p)}


async def home(uid: int):
    cn = await counts(uid)
    if not cn:
        return "📜 <b>History</b>\n\n<blockquote>You are not monitoring anything yet. Add a target and every ban, unban or removal shows up here.</blockquote>", K.kb([K.BACK()])
    L = ["📜 <b>History</b>", "", "<blockquote>Pick a platform to see all your monitors and everything that happened, as a table.</blockquote>"]
    rows = [[K.B(f"{N.PLATFORM[p][0]} {N.PLATFORM[p][1]} • {m} monitors • {e} events", f"hs:{p}:0", "primary")] for p, (m, e) in cn.items()]
    rows.append([K.BACK()])
    return "\n".join(L), K.kb(*rows)


async def platform_content(uid: int, platform: str, page: int) -> tuple[dict, int]:
    db = ctx.db
    emoji, name = N.PLATFORM.get(platform, ("🔔", platform.title()))
    mons = await db.q("SELECT * FROM targets WHERE owner_id=? AND platform=? ORDER BY id DESC LIMIT ?", (uid, platform, MON_MAX + 1))
    n_mon = await db.scalar("SELECT COUNT(*) FROM targets WHERE owner_id=? AND platform=?", (uid, platform))
    total = await db.scalar("SELECT COUNT(*) FROM events WHERE owner_id=? AND platform=?", (uid, platform))
    pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    page = min(max(page, 0), pages - 1)
    evs = await db.q("SELECT * FROM events WHERE owner_id=? AND platform=? ORDER BY ts DESC LIMIT ? OFFSET ?", (uid, platform, PER_PAGE, page * PER_PAGE))
    t1h = ("Target", "Type", "Status", "Watching", "Since")
    t1 = [(_label(t), N.TYPE_LABEL.get(t["ttype"], t["ttype"]), f"{N.STATUS_EMOJI.get(t['status'], '•')} {t['status'].replace('_', ' ').title()}",
           _watching(t), fmt_dt(t["added_at"]).split(" • ")[0]) for t in mons[:MON_MAX]]
    t2h = ("Time", "Target", "Event", "Time frame")
    t2 = [(fmt_dt(e["ts"]), _label(e), _event(e), _time(e)) for e in evs]
    more = f" · showing {MON_MAX} of {n_mon}" if n_mon > MON_MAX else ""
    cell = lambda r: tuple(esc(str(x)) if k else str(x) for k, x in enumerate(r))            # noqa: E731  (first cell is escaped by the table helper)
    html_ = (f"<h2>{emoji} {esc(name)} · History</h2><h3>🎯 Monitors ({n_mon}{more})</h3>"
             + (PL._html_table(t1h, [cell(r) for r in t1]) if t1 else "<p>No monitors on this platform.</p>")
             + f"<h3>📜 Events ({total}) · page {page + 1}/{pages}</h3>"
             + (PL._html_table(t2h, [cell(r) for r in t2]) if t2 else "<p>Nothing has happened yet.</p>")
             + "<p>Time frame: for a ban or removal = time since you started watching · for an unban = how long it was down.</p>")
    md = (f"# {emoji} {name} · History\n\n### 🎯 Monitors ({n_mon}{more})\n\n" + (PL._md_table(t1h, t1) if t1 else "No monitors on this platform.")
          + f"\n\n### 📜 Events ({total}) · page {page + 1}/{pages}\n\n" + (PL._md_table(t2h, t2) if t2 else "Nothing has happened yet.")
          + "\n\nTime frame: ban/removal = time since you started watching · unban = how long it was down.")
    text = [f"{emoji} <b>{esc(name)} · History</b>", "", f"🎯 <b>Monitors</b> ({n_mon}{more})"]
    text += [f"{r[2].split(' ')[0]} {esc(r[0])} · {esc(r[1])} · watching {r[3].lower()}" for r in t1] or ["No monitors on this platform."]
    text += ["", f"📜 <b>Events</b> ({total}) · page {page + 1}/{pages}"]
    text += [f"{esc(r[2])} · {esc(r[1])} · {esc(r[3])}\n   <i>{esc(r[0])}</i>" for r in t2] or ["Nothing has happened yet."]
    return {"html": html_, "md": md, "text": "\n".join(text)}, pages


def _kb(platform: str, page: int, pages: int):
    nav = []
    if page > 0:
        nav.append(K.B("◀ Newer", f"hs:{platform}:{page - 1}", "primary"))
    if page < pages - 1:
        nav.append(K.B("Older ▶", f"hs:{platform}:{page + 1}", "primary"))
    return K.kb(*([nav] if nav else []), [K.B("🔄 Refresh", f"hs:{platform}:{page}", "success"), K.B("« History", "hs")])


@router.callback_query(F.data == "hs")
async def cb_home(c: CallbackQuery, user: dict):
    text, kb = await home(c.from_user.id)
    await PL._screen(c, text, kb)
    await c.answer()


@router.callback_query(F.data.regexp(r"^hs:[a-z]+:\d+$"))
async def cb_platform(c: CallbackQuery, user: dict):
    _, platform, page = c.data.split(":")
    if platform not in N.PLATFORM:
        return await c.answer()
    content, pages = await platform_content(c.from_user.id, platform, int(page))
    await PL.show_rich(c, content, _kb(platform, min(int(page), pages - 1), pages))
    await c.answer()
