"""Logic tests for the in-bot admin panel using fake Telegram objects (real aiogram NOT required).
Run: python tests/test_botadmin.py"""
from __future__ import annotations
import asyncio, os, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
try:
    import aiogram  # noqa
    if not hasattr(aiogram, "F"): raise ImportError
except ImportError:
    sys.path.insert(0, os.path.join(ROOT, "tests", "_stubs"))
os.environ.update(BOT_TOKEN="1:x", ADMIN_IDS="1")

from app import providers
from app.db import DB
from app.engine import Engine
from app.providers import Resp
from app.proxies import ProxyPool
import app.bot as bot
import app.bot_admin as ba


class FakeMsg:
    def __init__(self, text=None):
        self.text, self.document, self.out, self.deleted = text, None, [], False
    async def answer(self, text, reply_markup=None):
        m = FakeMsg(); m.out = self.out; self.out.append(text); return m
    async def edit_text(self, text, reply_markup=None): self.out.append(text)
    async def delete(self): self.deleted = True

class FakeState:
    def __init__(self): self.d, self.s = {}, None
    async def get_data(self): return dict(self.d)
    async def update_data(self, **k): self.d.update(k)
    async def set_state(self, s): self.s = s
    async def clear(self): self.d, self.s = {}, None

class FakeCB:
    def __init__(self, data):
        self.data, self.message, self.answers = data, FakeMsg(), []
    async def answer(self, text=None, show_alert=False): self.answers.append(text)

class FakeUB:
    client = None; _pending = None
    async def status(self): return {"logged_in": False}

def setup():
    db = DB(os.path.join(tempfile.mkdtemp(), "t.db"))
    async def fake(url, params=None, headers=None, proxy=None, timeout=20):
        if "socialcrawl" in url: return Resp(200 if headers["x-api-key"] == "good" else 401, {})
        if "ipify" in url: return Resp(200, {}) if "good" in (proxy or "") else Resp(0, None, "", "transport: x")
        return Resp(500)
    providers.http.get = fake
    bot.ctx.db = db
    bot.ctx.engine = Engine(db, ProxyPool(db), FakeUB())
    return db

def run(c): return asyncio.run(c)


def test_helpers():
    assert ba.parse_interval("5") == 5 and ba.parse_interval("30m") == 30 and ba.parse_interval("2h") == 120
    assert ba.parse_interval("1.5 hours") == 90 and ba.parse_interval("0") is None and ba.parse_interval("abc") is None
    assert ba.parse_interval("99999") is None
    assert ba.fmt_min(120) == "2h" and ba.fmt_min(90) == "90 min" and ba.fmt_min(5) == "5 min"
    assert ba.parse_phone("+91 98765-43210") == "+919876543210" and ba.parse_phone("919876543210") == "+919876543210"
    assert ba.parse_phone("12") is None


def test_interval_flow():
    db = setup(); st = FakeState()
    run(ba.cb_iv_pick(FakeCB("ad:i:0"), st))                    # (instagram, account)
    assert st.d["idx"] == 0
    m = FakeMsg("2h"); run(ba.got_interval(m, st))
    assert run(db.sget("iv.instagram.account")) == "120" and st.s is None
    m = FakeMsg("zzz"); st.d["idx"] = 0; run(ba.got_interval(m, st))
    assert "Samajh nahi" in m.out[0] and run(db.sget("iv.instagram.account")) == "120"


def test_key_test_before_save():
    db = setup(); st = FakeState(); st.d["name"] = "socialcrawl"
    m = FakeMsg("bad"); run(ba.got_key(m, st))
    assert m.deleted and run(db.sget("key_socialcrawl")) is None, "bad key must NOT be saved"
    st.d["name"] = "socialcrawl"
    m = FakeMsg("good"); run(ba.got_key(m, st))
    assert m.deleted and run(db.sget("key_socialcrawl")) == "good"
    run(ba.cb_key_del(FakeCB("ad:kd:socialcrawl")))
    assert run(db.sget("key_socialcrawl")) is None


def test_general_and_toggle():
    db = setup(); st = FakeState()
    run(ba.cb_gen_pick(FakeCB("ad:g:0"), st))
    m = FakeMsg("3"); run(ba.got_general(m, st)); assert run(db.sget("consecutive_fails")) == "3"
    st.d["idx"] = 0; m = FakeMsg("50"); run(ba.got_general(m, st)); assert run(db.sget("consecutive_fails")) == "3"
    run(ba.cb_pprox(FakeCB("ad:pprox"))); assert run(db.sget("private_api_use_proxy")) == "1"


def test_proxies_and_users():
    db = setup(); st = FakeState()
    m = FakeMsg("good1.com:80\nbad.com:80\njunk"); run(ba.got_proxies(m, st))
    assert run(bot.ctx.engine.proxies.stats()) == {"total": 2, "alive": 1, "dead": 1}, m.out
    run(ba.cb_pxd(FakeCB("ad:pxd"))); assert run(bot.ctx.engine.proxies.stats())["total"] == 1
    # users
    m = FakeMsg("555"); bot.send = lambda *a, **k: asyncio.sleep(0)
    run(ba.got_user_add(m, st)); assert run(db.scalar("SELECT is_allowed FROM users WHERE tg_id=555")) == 1
    run(ba.cb_ut(FakeCB("ad:ut:555"))); assert run(db.scalar("SELECT is_allowed FROM users WHERE tg_id=555")) == 0


def test_views_render():
    db = setup()
    run(db.x("INSERT INTO users(tg_id,username,is_admin,is_allowed,created_at) VALUES(1,'adm',1,1,1)"))
    run(db.x("INSERT INTO targets(owner_id,platform,ttype,value,norm,added_at,meta) VALUES(1,'instagram','account','eluvieon','eluvieon',1,'{}')"))
    for fn in (ba.view_intervals, ba.view_general, ba.view_keys, ba.view_proxies, ba.view_users):
        text, kb = run(fn()); assert text and kb
    cb = FakeCB("ad:dash"); run(ba.cb_dash(cb)); assert "Dashboard" in cb.message.out[0]
    cb = FakeCB("ad:wl:0"); run(ba.cb_all_targets(cb)); assert "All Targets</b> (1)" in cb.message.out[0]


if __name__ == "__main__":
    import inspect, traceback
    bad = 0
    for n, f in list(globals().items()):
        if n.startswith("test_") and inspect.isfunction(f):
            try: f(); print("PASS", n)
            except Exception: traceback.print_exc(); print("FAIL", n); bad += 1
    sys.exit(bad)
