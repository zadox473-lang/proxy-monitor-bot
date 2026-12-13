"""Admin panel (Starlette + Jinja2). Login, intervals, API keys (tested before saving), proxies, userbot, users, watchlist."""
from __future__ import annotations

import hmac
import secrets
import time
from pathlib import Path
from urllib.parse import quote

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.routing import Route
from starlette.templating import Jinja2Templates

from . import providers, util
from .config import cfg
from .engine import DEFAULT_IV, Engine
from .notify import PLATFORM, STATUS_EMOJI, TYPE_LABEL, story_left
from .proxies import ProxyPool, mask
from .userbot import Userbot

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals.update(fmt_dt=util.fmt_dt, fmt_duration=util.fmt_duration, fmt_num=util.fmt_num,
                             mask=mask, TYPE_LABEL=TYPE_LABEL, STATUS_EMOJI=STATUS_EMOJI,
                             PLATFORM=PLATFORM, story_left=story_left, now=time.time)

_login_attempts: dict[str, list[float]] = {}


def _db(r: Request):
    return r.app.state.db


def _redirect(url: str, msg: str = "", ok: bool = True) -> RedirectResponse:
    if msg:
        url += ("&" if "?" in url else "?") + f"{'ok' if ok else 'err'}={quote(msg)}"
    return RedirectResponse(url, status_code=303)


def _authed(r: Request) -> bool:
    return bool(r.session.get("auth"))


async def _render(r: Request, name: str, **ctx):
    if "csrf" not in r.session:
        r.session["csrf"] = secrets.token_hex(16)
    ctx.update(csrf=r.session["csrf"], ok=r.query_params.get("ok"), err=r.query_params.get("err"), page=name)
    return templates.TemplateResponse(r, name + ".html", ctx)


async def _form(r: Request):
    """Parse form + verify CSRF. Returns form or None."""
    form = await r.form()
    if not hmac.compare_digest(str(form.get("csrf", "")), str(r.session.get("csrf", "x"))):
        return None
    return form


def protected(fn):
    async def wrapper(r: Request):
        if not _authed(r):
            return RedirectResponse("/login", status_code=303)
        return await fn(r)
    return wrapper


def protected_post(fn):
    async def wrapper(r: Request):
        if not _authed(r):
            return RedirectResponse("/login", status_code=303)
        form = await _form(r)
        if form is None:
            return _redirect("/", "CSRF check failed — please reload the page", False)
        return await fn(r, form)
    return wrapper


# ------------------------------------------------------------------ auth
async def login_page(r: Request):
    return await _render(r, "login")


async def login_post(r: Request):
    ip = r.client.host if r.client else "?"
    attempts = [t for t in _login_attempts.get(ip, []) if time.time() - t < 600]
    if len(attempts) >= 5:
        return _redirect("/login", "Too many attempts — try again in 10 minutes", False)
    form = await r.form()
    u_ok = hmac.compare_digest(str(form.get("username", "")), cfg.ADMIN_USERNAME)
    p_ok = hmac.compare_digest(str(form.get("password", "")), cfg.ADMIN_PASSWORD)
    if u_ok and p_ok:
        r.session.clear()
        r.session["auth"] = True
        r.session["csrf"] = secrets.token_hex(16)
        return RedirectResponse("/", status_code=303)
    attempts.append(time.time())
    _login_attempts[ip] = attempts
    return _redirect("/login", "Incorrect username or password", False)


@protected_post
async def logout(r: Request, form):
    r.session.clear()
    return RedirectResponse("/login", status_code=303)


# ------------------------------------------------------------------ dashboard
@protected
async def dashboard(r: Request):
    db: object = _db(r)
    ub: Userbot = r.app.state.userbot
    pool: ProxyPool = r.app.state.proxies
    by_status = await db.q("SELECT status, COUNT(*) n FROM targets GROUP BY status")
    recent = await db.q(
        "SELECT h.*, t.platform, t.ttype, t.value FROM history h JOIN targets t ON t.id=h.target_id "
        "WHERE h.kind!='ok' ORDER BY h.id DESC LIMIT 15")
    return await _render(
        r, "dashboard", by_status=by_status, recent=recent,
        total=await db.scalar("SELECT COUNT(*) FROM targets"),
        users=await db.scalar("SELECT COUNT(*) FROM users WHERE is_allowed=1"),
        px=await pool.stats(), ub=await ub.status(),
        sc=bool(await db.sget("key_socialcrawl")), hd=bool(await db.sget("key_hasdata")))


# ------------------------------------------------------------------ settings
@protected
async def settings_page(r: Request):
    db = _db(r)
    ivs = []
    for (p, ty), default in DEFAULT_IV.items():
        mins = await db.sget_int(f"iv.{p}.{ty}", default)
        ivs.append({"key": f"iv.{p}.{ty}", "label": f"{PLATFORM[p][0]} {PLATFORM[p][1]} — {TYPE_LABEL[ty]}", "mins": mins})
    return await _render(
        r, "settings", ivs=ivs,
        consecutive=await db.sget_int("consecutive_fails", 2),
        retry=await db.sget_int("fail_retry_seconds", 60),
        recovery=await db.sget_int("recovery_minutes", 30),
        conc=await db.sget_int("concurrency", 5),
        autotest=await db.sget_int("proxy_autotest_minutes", 30),
        tz=await db.sget("timezone", cfg.TIMEZONE),
        priv_url=await db.sget("private_api_url", cfg.PRIVATE_IG_API),
        priv_proxy=await db.sget("private_api_use_proxy", "0") == "1",
        sc=bool(await db.sget("key_socialcrawl")), hd=bool(await db.sget("key_hasdata")))


@protected_post
async def save_intervals(r: Request, form):
    db = _db(r)
    for (p, ty) in DEFAULT_IV:
        key = f"iv.{p}.{ty}"
        if key not in form:
            continue
        try:
            val = float(form.get(key, "0"))
        except ValueError:
            continue
        unit = form.get(key + ".unit", "min")
        mins = int(val * 60) if unit == "hr" else int(val)
        if mins < 1:
            return _redirect("/settings", f"{key}: minimum 1 minute", False)
        await db.sset(key, str(mins))
    # make new intervals effective right away
    await db.x("UPDATE targets SET next_check_at=? WHERE is_active=1", (int(time.time()),))
    return _redirect("/settings", "Intervals saved ✅")


@protected_post
async def save_general(r: Request, form):
    db = _db(r)
    try:
        for key, lo, hi in (("consecutive_fails", 1, 10), ("fail_retry_seconds", 10, 3600),
                            ("recovery_minutes", 1, 1440), ("concurrency", 1, 30), ("proxy_autotest_minutes", 0, 1440)):
            v = int(form.get(key, ""))
            if not lo <= v <= hi:
                return _redirect("/settings", f"{key} must be {lo}-{hi}", False)
            await db.sset(key, str(v))
    except ValueError:
        return _redirect("/settings", "Enter numbers only", False)
    tz = str(form.get("timezone", "")).strip()
    if tz:
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(tz)
        except Exception:
            return _redirect("/settings", "Timezone invalid (e.g. Asia/Kolkata)", False)
        await db.sset("timezone", tz)
        util.set_tz(tz)
    url = str(form.get("private_api_url", "")).strip()
    if url:
        await db.sset("private_api_url", url)
    await db.sset("private_api_use_proxy", "1" if form.get("private_api_use_proxy") else "0")
    return _redirect("/settings", "Settings saved ✅")


@protected_post
async def test_private(r: Request, form):
    url = str(form.get("private_api_url", "")).strip() or await _db(r).sget("private_api_url", cfg.PRIVATE_IG_API)
    ok, msg = await providers.test_private_api(url)
    return _redirect("/settings", f"Private API: {msg}", ok)


@protected_post
async def save_key(r: Request, form):
    name = r.path_params["name"]
    if name not in ("socialcrawl", "hasdata"):
        return _redirect("/settings", "Unknown provider", False)
    key = str(form.get("key", "")).strip()
    ok, msg = await providers.test_key(name, key)       # TEST FIRST, save only when it works
    if not ok:
        return _redirect("/settings", f"{name}: {msg} — key was NOT saved", False)
    await _db(r).sset(f"key_{name}", key)
    return _redirect("/settings", f"{name}: {msg} — key saved")


@protected_post
async def remove_key(r: Request, form):
    name = r.path_params["name"]
    if name in ("socialcrawl", "hasdata"):
        await _db(r).sset(f"key_{name}", None)
    return _redirect("/settings", f"{name} key removed")


# ------------------------------------------------------------------ userbot
@protected
async def userbot_page(r: Request):
    db = _db(r)
    ub: Userbot = r.app.state.userbot
    return await _render(r, "userbot", st=await ub.status(), pending=bool(ub._pending),
                         need_pw=r.query_params.get("pw") == "1",
                         api_id=await db.sget("tg_api_id", ""), api_hash=await db.sget("tg_api_hash", ""))


@protected_post
async def userbot_code(r: Request, form):
    ub: Userbot = r.app.state.userbot
    try:
        msg = await ub.send_code(str(form.get("api_id", "")).strip(), str(form.get("api_hash", "")).strip(),
                                 str(form.get("phone", "")).strip())
    except Exception as e:
        return _redirect("/userbot", f"Error sending code: {type(e).__name__}: {e}", False)
    return _redirect("/userbot", msg)


@protected_post
async def userbot_verify(r: Request, form):
    ub: Userbot = r.app.state.userbot
    try:
        res = await ub.verify(str(form.get("code", "")), str(form.get("password", "")))
    except Exception as e:
        return _redirect("/userbot" + ("?pw=1" if form.get("password") else ""), str(e), False)
    if res == "need_password":
        return _redirect("/userbot?pw=1", "2FA password required — enter it below")
    return _redirect("/userbot", "Userbot logged in ✅")


@protected_post
async def userbot_logout(r: Request, form):
    await r.app.state.userbot.logout()
    return _redirect("/userbot", "Userbot logged out")


# ------------------------------------------------------------------ proxies
@protected
async def proxies_page(r: Request):
    pool: ProxyPool = r.app.state.proxies
    rows = await _db(r).q("SELECT * FROM proxies ORDER BY alive DESC, latency")
    return await _render(r, "proxies", rows=rows, st=await pool.stats())


@protected_post
async def proxies_upload(r: Request, form):
    pool: ProxyPool = r.app.state.proxies
    text = str(form.get("text", ""))
    f = form.get("file")
    if f is not None and hasattr(f, "read"):
        text += "\n" + (await f.read()).decode("utf-8", errors="ignore")
    res = await pool.add_many(text)
    test = await pool.test_all() if res["added"] else None
    msg = f"Added {res['added']}, duplicates {res['duplicates']}, invalid {res['invalid']}"
    if test:
        msg += f" • Tested: {test['alive']} alive / {test['dead']} dead"
    return _redirect("/proxies", msg)


@protected_post
async def proxies_test(r: Request, form):
    res = await r.app.state.proxies.test_all()
    return _redirect("/proxies", f"Tested {res['tested']}: {res['alive']} alive, {res['dead']} dead")


@protected_post
async def proxies_purge(r: Request, form):
    n = await r.app.state.proxies.purge_dead()
    return _redirect("/proxies", f"{n} dead proxies deleted")


@protected_post
async def proxy_delete(r: Request, form):
    await _db(r).x("DELETE FROM proxies WHERE id=?", (int(r.path_params["pid"]),))
    return _redirect("/proxies", "Deleted")


# ------------------------------------------------------------------ users
@protected
async def users_page(r: Request):
    rows = await _db(r).q("SELECT u.*, (SELECT COUNT(*) FROM targets t WHERE t.owner_id=u.tg_id) AS n FROM users u ORDER BY created_at DESC")
    return await _render(r, "users", rows=rows)


@protected_post
async def users_add(r: Request, form):
    try:
        uid = int(str(form.get("tg_id", "")).strip())
    except ValueError:
        return _redirect("/users", "Enter a Telegram numeric ID", False)
    await _db(r).x("INSERT INTO users(tg_id,is_allowed,created_at) VALUES(?,1,?) "
                   "ON CONFLICT(tg_id) DO UPDATE SET is_allowed=1", (uid, int(time.time())))
    return _redirect("/users", f"Access granted to {uid} ✅")


@protected_post
async def users_toggle(r: Request, form):
    uid = int(r.path_params["uid"])
    if uid in cfg.ADMIN_IDS:
        return _redirect("/users", "Admin access cannot be removed", False)
    await _db(r).x("UPDATE users SET is_allowed=1-is_allowed WHERE tg_id=?", (uid,))
    return _redirect("/users", "Updated")


@protected_post
async def users_limit(r: Request, form):
    try:
        n = max(1, int(str(form.get("max_targets", "50"))))
    except ValueError:
        return _redirect("/users", "Enter a number", False)
    await _db(r).x("UPDATE users SET max_targets=? WHERE tg_id=?", (n, int(r.path_params["uid"])))
    return _redirect("/users", "Limit updated")


# ------------------------------------------------------------------ watchlist
@protected
async def watchlist_page(r: Request):
    plat = r.query_params.get("platform", "")
    status = r.query_params.get("status", "")
    sql, args = "SELECT t.*, u.username AS owner FROM targets t LEFT JOIN users u ON u.tg_id=t.owner_id WHERE 1=1", []
    if plat:
        sql += " AND t.platform=?"
        args.append(plat)
    if status:
        sql += " AND t.status=?"
        args.append(status)
    rows = await _db(r).q(sql + " ORDER BY t.id DESC LIMIT 300", tuple(args))
    return await _render(r, "watchlist", rows=rows, f_platform=plat, f_status=status)


@protected_post
async def wl_remove(r: Request, form):
    tid = int(r.path_params["tid"])
    await _db(r).x("DELETE FROM history WHERE target_id=?", (tid,))
    await _db(r).x("DELETE FROM targets WHERE id=?", (tid,))
    return _redirect("/watchlist", "Removed")


@protected_post
async def wl_toggle(r: Request, form):
    await _db(r).x("UPDATE targets SET paused=1-paused, next_check_at=? WHERE id=?", (int(time.time()), int(r.path_params["tid"])))
    return _redirect("/watchlist", "Updated")


@protected_post
async def wl_recheck(r: Request, form):
    res = await r.app.state.engine.process(int(r.path_params["tid"]))
    if not res:
        return _redirect("/watchlist", "Target not found", False)
    o = res["outcome"]
    return _redirect("/watchlist", f"Recheck: {o.kind} ({o.source}) {o.detail[:80]}")


def create_app(db, engine: Engine, proxies: ProxyPool, userbot: Userbot) -> Starlette:
    P = lambda path, fn, m: Route(path, fn, methods=[m])  # noqa: E731
    routes = [
        P("/login", login_page, "GET"), P("/login", login_post, "POST"), P("/logout", logout, "POST"),
        P("/", dashboard, "GET"),
        P("/settings", settings_page, "GET"), P("/settings/intervals", save_intervals, "POST"),
        P("/settings/general", save_general, "POST"), P("/settings/private/test", test_private, "POST"),
        P("/settings/key/{name}", save_key, "POST"), P("/settings/key/{name}/remove", remove_key, "POST"),
        P("/userbot", userbot_page, "GET"), P("/userbot/code", userbot_code, "POST"),
        P("/userbot/verify", userbot_verify, "POST"), P("/userbot/logout", userbot_logout, "POST"),
        P("/proxies", proxies_page, "GET"), P("/proxies/upload", proxies_upload, "POST"),
        P("/proxies/test", proxies_test, "POST"), P("/proxies/purge", proxies_purge, "POST"),
        P("/proxies/{pid:int}/delete", proxy_delete, "POST"),
        P("/users", users_page, "GET"), P("/users/add", users_add, "POST"),
        P("/users/{uid:int}/toggle", users_toggle, "POST"), P("/users/{uid:int}/limit", users_limit, "POST"),
        P("/watchlist", watchlist_page, "GET"), P("/watchlist/{tid:int}/remove", wl_remove, "POST"),
        P("/watchlist/{tid:int}/toggle", wl_toggle, "POST"), P("/watchlist/{tid:int}/recheck", wl_recheck, "POST"),
    ]
    app = Starlette(routes=routes, middleware=[
        Middleware(SessionMiddleware, secret_key=cfg.SECRET_KEY, same_site="strict", max_age=12 * 3600,
                   session_cookie="sm_admin")])
    app.state.db, app.state.engine, app.state.proxies, app.state.userbot = db, engine, proxies, userbot
    return app

