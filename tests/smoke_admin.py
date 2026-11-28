"""Live smoke test of the admin panel (real uvicorn + requests). Run: python tests/smoke_admin.py"""
import os, sys, tempfile, threading, time, re, asyncio
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.update(BOT_TOKEN="1:x", ADMIN_IDS="1", ADMIN_PASSWORD="Str0ngPass!", SECRET_KEY="x" * 40)
import requests, uvicorn
from app import providers
from app.admin import create_app
from app.db import DB
from app.engine import Engine
from app.proxies import ProxyPool
from app.providers import Resp
from app.userbot import Userbot

d = tempfile.mkdtemp()
db = DB(os.path.join(d, "t.db")); pool = ProxyPool(db); ub = Userbot(db); eng = Engine(db, pool, ub)
async def fake(url, params=None, headers=None, proxy=None, timeout=20):
    if "socialcrawl" in url: return Resp(200 if headers.get("x-api-key") == "goodkey" else 401, {})
    if "ipify" in url: return Resp(200, {}) if "good" in (proxy or "") else Resp(0, None, "", "transport: refused")
    return Resp(500)
providers.http.get = fake
app = create_app(db, eng, pool, ub)
srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8765, log_level="error"))
threading.Thread(target=srv.run, daemon=True).start(); time.sleep(1.5)
B = "http://127.0.0.1:8765"; s = requests.Session()
def csrf(html): return re.search(r'name="csrf" value="([^"]+)"', html).group(1)
def ok(c, m):
    print(("PASS " if c else "FAIL ") + m); 
    if not c: sys.exit(1)

r = s.get(B + "/", allow_redirects=False); ok(r.status_code == 303, "dashboard needs login")
r = s.post(B + "/login", data={"username": "admin", "password": "wrong"}, allow_redirects=True); ok("Galat" in r.text, "bad password rejected")
r = s.post(B + "/login", data={"username": "admin", "password": "Str0ngPass!"}); ok("Dashboard" in r.text, "login ok")
for p in ["/", "/watchlist", "/settings", "/proxies", "/userbot", "/users"]:
    r = s.get(B + p); ok(r.status_code == 200 and "Traceback" not in r.text, f"GET {p}")
tok = csrf(s.get(B + "/settings").text)
r = s.post(B + "/settings/key/socialcrawl", data={"csrf": "bad", "key": "goodkey"}); ok("CSRF" in r.text, "csrf enforced")
r = s.post(B + "/settings/key/socialcrawl", data={"csrf": tok, "key": "badkey"}); ok("SAVE nahi" in r.text and not asyncio.run(db.sget("key_socialcrawl")), "bad key NOT saved")
r = s.post(B + "/settings/key/socialcrawl", data={"csrf": tok, "key": "goodkey"}); ok(asyncio.run(db.sget("key_socialcrawl")) == "goodkey", "good key saved after test")
r = s.post(B + "/settings/intervals", data={"csrf": tok, "iv.instagram.account": "2", "iv.instagram.account.unit": "hr", "iv.tiktok.account": "7", "iv.tiktok.account.unit": "min"})
ok(asyncio.run(db.sget("iv.instagram.account")) == "120" and asyncio.run(db.sget("iv.tiktok.account")) == "7", "intervals hr/min saved")
r = s.post(B + "/settings/general", data={"csrf": tok, "consecutive_fails": "3", "fail_retry_seconds": "60", "recovery_minutes": "30", "concurrency": "5", "proxy_autotest_minutes": "30", "timezone": "Asia/Kolkata", "private_api_url": "http://x/api"})
ok(asyncio.run(db.sget_int("consecutive_fails", 0)) == 3, "general saved")
tok = csrf(s.get(B + "/proxies").text)
r = s.post(B + "/proxies/upload", data={"csrf": tok, "text": "good1.com:80\nbad.com:80\nu:p@good2.com:81\njunk"}, files={"file": ("p.txt", b"good3.com:82\n")})
ok("Added 4" in r.text and "invalid 1" in r.text and "3 alive / 1 dead" in r.text, "proxy upload+test")
st = asyncio.run(pool.stats()); ok(st == {"total": 4, "alive": 3, "dead": 1}, f"proxy stats {st}")
r = s.post(B + "/proxies/purge", data={"csrf": tok}); ok(asyncio.run(pool.stats())["dead"] == 0, "purge dead")
tok = csrf(s.get(B + "/users").text)
s.post(B + "/users/add", data={"csrf": tok, "tg_id": "555"}); ok(asyncio.run(db.scalar("SELECT is_allowed FROM users WHERE tg_id=555")) == 1, "user added")
s.post(B + "/users/555/toggle", data={"csrf": tok}); ok(asyncio.run(db.scalar("SELECT is_allowed FROM users WHERE tg_id=555")) == 0, "user blocked")
r = s.get(B + "/userbot"); ok("Send code" in r.text, "userbot page")
print("ALL ADMIN SMOKE TESTS PASSED")
