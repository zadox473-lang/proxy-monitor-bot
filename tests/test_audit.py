"""Admin Activity (change alerts + log).  Run: python tests/test_audit.py"""
from __future__ import annotations
import asyncio, json, os, sys, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
try:
    import aiogram  # noqa
    if not hasattr(aiogram, "F"): raise ImportError
except ImportError:
    sys.path.insert(0, os.path.join(ROOT, "tests", "_stubs"))
os.environ.update(BOT_TOKEN="1:x", ADMIN_IDS="1")
from app.db import DB, ACTOR
import app.bot as bot
import app.audit as AU
run = asyncio.run
AU.DELAY = 0.05

class FakeBot:
    def __init__(s): s.sent = []
    async def send_message(s, uid, text, **k): s.sent.append((uid, text))

def newdb():
    db = DB(os.path.join(tempfile.mkdtemp(), "t.db")); bot.ctx.db = db; bot.ctx.bot = FakeBot(); AU._pending.clear()
    run(AU.setup(db))
    for uid, adm in ((1, 1), (10, 1), (11, 0)):
        run(db.x("INSERT INTO users(tg_id,username,full_name,is_admin,is_allowed,created_at) VALUES(?,?,?,?,1,1)", (uid, f"u{uid}", f"User{uid}", adm)))
    return db

async def as_admin(db, uid, name, fn):
    ACTOR.set((uid, name)); await fn(); await asyncio.sleep(0.3)

def test_describe():
    d = AU.describe("iv.instagram.account", "30", "10"); assert d["title"] == "Check interval · Instagram account" and (d["before"], d["after"]) == ("30 min", "10 min")
    d = AU.describe("maintenance", "0", "1"); assert (d["title"], d["before"], d["after"]) == ("Maintenance mode", "OFF", "ON")
    d = AU.describe("key_socialcrawl", "sc_live_abcdef123456", "sc_live_zzzzzz999999"); assert "abcdef" not in str(d) and "sc_l…456" in d["before"]
    d = AU.describe("private_api2.snapchat", None, "http://1.2.3.4/x"); assert d["title"] == "Private API 2 · Snapchat" and d["before"].startswith("—")
    d = AU.describe("premium_map", json.dumps({"👋": "1"}), json.dumps({"👋": "2", "🔥": "3"})); assert any("~ 👋" in l for l in d["lines"]) and any("+ 🔥" in l for l in d["lines"])
    d = AU.describe("fj_json", "[]", json.dumps([{"name": "Main", "chat_id": 5}])); assert d["lines"][0].startswith("+ ") and "Main" in d["lines"][0]
    assert AU.describe("feed_last", "1", "2") is None and AU.describe("audit_on", "1", "0") is None and AU.describe("timezone", "UTC", "UTC") is None
    assert "Setting · zzz" == AU.describe("zzz", "a", "b")["title"]
    u = AU.describe_user({"is_admin": 0, "is_allowed": 1, "full_name": "Bob"}, 5, {"is_allowed": 0}); assert u["before"] == "Access: allowed" and u["after"] == "Access: blocked"
    assert AU.describe_user({"is_admin": 0, "is_allowed": 1}, 5, {"is_allowed": 1}) is None

def test_admin_change_is_announced():
    db = newdb(); fb = bot.ctx.bot
    run(db.sset("iv.instagram.account", "30"))                               # no actor (startup / background) -> silent
    run(as_admin(db, 10, "Rahul (@u10) · ID 10", lambda: db.sset("iv.instagram.account", "10")))
    assert len(fb.sent) == 1 and fb.sent[0][0] == 1
    t = fb.sent[0][1]; assert "Admin change" in t and "Rahul" in t and "Before: 30 min" in t and "After: 10 min" in t
    # three quick changes -> ONE message
    async def burst():
        await db.sset("maintenance", "1"); await db.sset("brand_name", "Acme"); await db.sset("iv.facebook.reel", "20")
    run(as_admin(db, 10, "Rahul", burst)); assert len(fb.sent) == 2
    assert all(x in fb.sent[1][1] for x in ("Maintenance mode", "Brand name", "Check interval · Facebook reel"))
    # same value again, internal keys -> nothing
    run(as_admin(db, 10, "Rahul", lambda: db.sset("brand_name", "Acme"))); run(as_admin(db, 10, "Rahul", lambda: db.sset("feed_last", "9")))
    assert len(fb.sent) == 2
    # secrets never appear
    run(as_admin(db, 10, "Rahul", lambda: db.sset("key_hasdata", "SECRETSECRET123456")))
    assert "SECRETSECRET" not in fb.sent[-1][1] and "SECR…456" in fb.sent[-1][1]

def test_owner_logged_not_announced_and_toggle():
    db = newdb(); fb = bot.ctx.bot
    run(as_admin(db, 1, "Owner", lambda: db.sset("brand_name", "Mine")))
    assert fb.sent == [] and run(db.scalar("SELECT COUNT(*) FROM audit_log")) == 1
    run(db.sset("audit_on", "0")); run(as_admin(db, 10, "Rahul", lambda: db.sset("brand_name", "X")))
    assert fb.sent == [] and run(db.scalar("SELECT COUNT(*) FROM audit_log")) == 2          # still logged
    run(db.sset("audit_on", "1")); run(as_admin(db, 10, "Rahul", lambda: db.sset("brand_name", "Y"))); assert len(fb.sent) == 1

def test_user_access_and_note():
    db = newdb(); fb = bot.ctx.bot
    run(as_admin(db, 10, "Rahul", lambda: db.update("users", 11, "tg_id", is_allowed=0)))
    assert len(fb.sent) == 1 and "User13" not in fb.sent[0][1] and "Access: allowed" in fb.sent[0][1] and "Access: blocked" in fb.sent[0][1]
    run(as_admin(db, 10, "Rahul", lambda: db.update("users", 11, "tg_id", username="new", full_name="New")))      # profile refresh: silent
    assert len(fb.sent) == 1
    run(as_admin(db, 10, "Rahul", lambda: db.note("Proxies uploaded", "30 added")))
    assert len(fb.sent) == 2 and "Proxies uploaded" in fb.sent[1][1] and "30 added" in fb.sent[1][1]

def test_screen():
    db = newdb(); run(as_admin(db, 10, "Rahul", lambda: db.sset("brand_name", "Z")))
    text, kb = run(AU._screen()); assert "Rahul" in text and "brand" in text.lower() and "Alerts are <b>ON</b>" in text
    btns = [b.kw.get("callback_data") for r in kb.inline_keyboard for b in r]; assert "ad:au:t" in btns and "ad:au:c" in btns

def test_admin_button():
    import app.bot_admin as A
    flat = lambda kb: [b.kw.get("callback_data") for r in kb.inline_keyboard for b in r]
    assert "ad:au" in flat(A.home_kb(False, True)) and "ad:au" not in flat(A.home_kb(False))

if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f(); print("ok", k)
    print("ALL OK")
