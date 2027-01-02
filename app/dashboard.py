"""Admin Panel dashboard. The owner sees the full system view; admins get a clean business overview with no sources,
keys, proxies or error details."""
from __future__ import annotations

import time

from . import keyboards as K
from . import notify as N
from . import perms
from .bot import ctx
from .util import esc, fmt_dt

STATUS_ORDER = ["active", "banned", "private", "restricted", "inaccessible", "deleted", "removed_early", "expired"]


async def _overview(db, uid: int | None = None) -> list:
    now = int(time.time())
    mine = uid is not None and not await perms.sees_all(db, uid)
    w, a = (" WHERE owner_id=?", (uid,)) if mine else ("", ())
    total = await db.scalar("SELECT COUNT(*) FROM targets" + w, a)
    users = await db.scalar("SELECT COUNT(*) FROM users WHERE is_allowed=1 OR is_admin=1")
    admins = await db.scalar("SELECT COUNT(*) FROM users WHERE is_admin=1")
    new_t = await db.scalar("SELECT COUNT(*) FROM targets WHERE added_at>?" + (" AND owner_id=?" if mine else ""), (now - 86400,) + a)
    new_u = await db.scalar("SELECT COUNT(*) FROM users WHERE created_at>?", (now - 86400,))
    by = {r["status"]: r["n"] for r in await db.q("SELECT status, COUNT(*) n FROM targets" + w + " GROUP BY status", a)}
    stat = [f"{N.STATUS_EMOJI.get(s, '•')} {s.replace('_', ' ').title()}: <b>{by[s]}</b>" for s in STATUS_ORDER if by.get(s)]
    stat += [f"{N.STATUS_EMOJI.get(s, '•')} {s.replace('_', ' ').title()}: <b>{n}</b>" for s, n in by.items() if s not in STATUS_ORDER]
    plat = await db.q("SELECT platform, COUNT(*) n FROM targets" + w + " GROUP BY platform ORDER BY n DESC", a)
    svc = [f"{N.PLATFORM.get(r['platform'], ('•', r['platform'].title()))[0]} {N.PLATFORM.get(r['platform'], ('', r['platform'].title()))[1]}: <b>{r['n']}</b>" for r in plat]
    return [f"<blockquote>🎯 {'My targets' if mine else 'Targets'}: <b>{total}</b>   👥 Users: <b>{users}</b>   🛡 Admins: <b>{admins}</b>\n"
            f"🆕 Last 24h: <b>{new_t}</b> targets" + ("" if mine else f" • <b>{new_u}</b> users") + "</blockquote>",
            "<blockquote><b>Status</b>\n" + ("\n".join(stat) if stat else "No targets yet.") + "</blockquote>",
            "<blockquote><b>By service</b>\n" + ("\n".join(svc) if svc else "—") + "</blockquote>"]


async def render(owner: bool, uid: int | None = None):
    db = ctx.db
    maint = (await db.sget("maintenance") or "0") == "1"
    head = f"📊 <b>Dashboard</b>\n<i>{fmt_dt(time.time())}</i>\n"
    parts = await _overview(db, None if owner else uid)
    if owner:
        px = await ctx.engine.proxies.stats()
        ub = await ctx.engine.userbot.status()
        err = await db.q("SELECT h.*, t.value FROM history h JOIN targets t ON t.id=h.target_id WHERE h.kind='error' ORDER BY h.id DESC LIMIT 3")
        sysl = [f"🌐 Proxies: <b>{px['alive']}</b> alive / {px['dead']} dead",
                f"🔑 SocialCrawl: {'✅' if await db.sget('key_socialcrawl') else '❌'}   HasData: {'✅' if await db.sget('key_hasdata') else '❌'}   Apify: {'✅' if await db.sget('key_apify') else '❌'}",
                f"📊 Limited-API calls today: <b>{await ctx.engine.main_used_today()}</b>",
                f"📱 Telegram UB: {'✅ ' + esc(ub.get('name', '')) if ub.get('logged_in') else '❌ not logged in'}",
                f"🛠 Maintenance: {'🔴 ON' if maint else '🟢 OFF'}"]
        parts.append("<blockquote><b>System (owner view)</b>\n" + "\n".join(sysl) + "</blockquote>")
        if err:
            parts.append("<blockquote>⚠️ <b>Recent errors</b>\n" + "\n".join(f"• {esc(e['value'][:24])}: {esc((e['detail'] or '')[:60])}" for e in err) + "</blockquote>")
    else:
        parts.append("<blockquote><b>System</b>\n" + ("🛠 Maintenance mode is ON" if maint else "🟢 All systems operational") + "</blockquote>")
    return head + "\n".join(parts), K.kb([K.B("🔄 Refresh", "ad:dash", "primary")], [K.B("« Admin Panel", "ad:home")])
