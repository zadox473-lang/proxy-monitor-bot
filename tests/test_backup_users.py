"""Users & data export / import.   Run: python tests/test_backup_users.py"""
from __future__ import annotations
import asyncio, gzip, io, json, os, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
try:
    import aiogram  # noqa
    if not hasattr(aiogram, "F"): raise ImportError
except ImportError:
    sys.path.insert(0, os.path.join(ROOT, "tests", "_stubs"))
os.environ.update(BOT_TOKEN="1:x", ADMIN_IDS="1")
from app.db import DB
from app import backup as BKP, plans as PL, trial as TR, usercustom as UC
import app.bot as bot
run = asyncio.run

def mkdb():
    db = DB(os.path.join(tempfile.mkdtemp(), "t.db"))
    async def s():
        await PL.setup(db); await TR.setup(db); await UC.setup(db)
    run(s()); return db

def seed(db):
    now = int(time.time())
    async def s():
        for uid, adm, alw in ((1, 1, 1), (10, 1, 1), (11, 0, 1), (12, 0, 0)):
            await db.x("INSERT INTO users(tg_id,username,full_name,is_admin,is_allowed,max_targets,created_at) VALUES(?,?,?,?,?,?,?)", (uid, f"u{uid}", f"User {uid}", adm, alw, 50, now - 99999))
        for i, (o, p, t, v, stt) in enumerate(((11, "instagram", "account", "alpha", "banned"), (11, "instagram", "story", "https://i/s/1", "active"), (10, "tiktok", "account", "beta", "active"))):
            tid, _ = await db.x("INSERT INTO targets(owner_id,platform,ttype,value,norm,status,fails,added_at,status_changed_at,next_check_at,followers,snapshot,meta) VALUES(?,?,?,?,?,?,2,?,?,?,?,?,?)",
                                (o, p, t, v, v.lower(), stt, now - 50000, now - 3000, now - 10, 1234 + i, '{"a":1}', '{"m":2}'))
            for k in range(3):
                await db.x("INSERT INTO history(target_id,ts,kind,state,source,detail) VALUES(?,?,?,?,?,?)", (tid, now - 100 * k, "check", "active", "private_api", f"d{k}"))
        await db.x("INSERT INTO events(ts,target_id,owner_id,platform,ttype,value,event,duration) VALUES(?,1,11,'instagram','account','alpha','banned',3600)", (now,))
        await db.x("INSERT OR REPLACE INTO user_plans(tg_id,plan,until) VALUES(11,'pro',?)", (now + 86400 * 20,))
        await db.x("INSERT OR REPLACE INTO trials(tg_id,started_at,ends_at,warned,ended) VALUES(11,?,?,1,1)", (now - 9999, now - 5000))
        await db.x("INSERT OR REPLACE INTO referrals(referee,referrer,created_at) VALUES(11,10,?)", (now,))
        await db.x("INSERT OR REPLACE INTO user_custom(tg_id,targets,interval) VALUES(11,77,7)")
        await db.x("INSERT OR REPLACE INTO admin_limits(tg_id,max_targets) VALUES(10,500)")
    run(s())

def test_roundtrip():
    a = mkdb(); seed(a)
    raw, counts = run(BKP.export_users(a))
    assert raw[:2] == b"\x1f\x8b" and counts["users"] == 4 and counts["targets"] == 3 and counts["history"] == 9 and counts["events"] == 1
    assert b"tg_session" not in gzip.decompress(raw) and b"key_" not in gzip.decompress(raw)
    b = mkdb()
    st = run(BKP.import_users(b, raw))
    assert st["users_new"] == 4 and st["targets_new"] == 3 and st["history"] == 9 and st["events"] == 1 and st["other"] == 5, st
    assert run(b.scalar("SELECT COUNT(*) FROM events WHERE owner_id=11 AND event='banned'")) == 1
    q = lambda s, a_=(): run(b.q(s, a_))
    t = q("SELECT * FROM targets WHERE norm='alpha'")[0]
    old = run(a.q("SELECT * FROM targets WHERE norm='alpha'"))[0]
    assert t["added_at"] == old["added_at"] and t["status_changed_at"] == old["status_changed_at"] and t["status"] == "banned"
    assert t["snapshot"] == '{"a":1}' and t["followers"] == old["followers"] and t["fails"] == 0
    assert t["next_check_at"] > time.time() and t["next_check_at"] < time.time() + 700
    assert {r["owner_id"] for r in q("SELECT owner_id FROM targets")} == {10, 11}
    h = q("SELECT h.* FROM history h JOIN targets t ON t.id=h.target_id WHERE t.norm='beta'"); assert len(h) == 3 and h[0]["source"] == "private_api"
    assert q("SELECT plan FROM user_plans WHERE tg_id=11")[0]["plan"] == "pro" and q("SELECT ended FROM trials WHERE tg_id=11")[0]["ended"] == 1
    assert q("SELECT referrer FROM referrals WHERE referee=11")[0]["referrer"] == 10 and q("SELECT targets,interval FROM user_custom")[0]["interval"] == 7
    assert q("SELECT max_targets FROM admin_limits")[0]["max_targets"] == 500

def test_merge_is_safe_and_idempotent():
    a = mkdb(); seed(a); raw, _ = run(BKP.export_users(a))
    b = mkdb()
    run(b.x("INSERT INTO users(tg_id,username,is_admin,is_allowed,created_at) VALUES(1,'owner',0,0,1)"))       # owner row exists but without rights
    run(b.x("INSERT INTO users(tg_id,username,is_admin,is_allowed,created_at) VALUES(50,'local',0,1,1)"))
    run(b.x("INSERT INTO targets(owner_id,platform,ttype,value,norm,added_at,next_check_at) VALUES(11,'instagram','account','alpha','alpha',5,5)"))
    st = run(BKP.import_users(b, raw))
    assert st["targets_new"] == 2 and st["targets_dup"] == 1 and st["history"] == 6                     # history only for the targets that were new
    assert run(b.one("SELECT is_admin,is_allowed FROM users WHERE tg_id=1")) == {"is_admin": 1, "is_allowed": 1}   # owner cannot be locked out
    assert run(b.one("SELECT username FROM users WHERE tg_id=50")) is not None                          # local users untouched
    assert run(b.scalar("SELECT added_at FROM targets WHERE norm='alpha'")) == 5                         # existing target not overwritten
    st2 = run(BKP.import_users(b, raw))
    assert st2["targets_new"] == 0 and st2["history"] == 0 and st2["users_new"] == 0
    assert run(b.scalar("SELECT COUNT(*) FROM targets")) == 3 and run(b.scalar("SELECT COUNT(*) FROM history")) == 6

def test_bad_files_change_nothing():
    b = mkdb(); seed(b); n = run(b.scalar("SELECT COUNT(*) FROM targets"))
    for raw in (b"hello", gzip.compress(b"{not json"), json.dumps({"format": "social-monitor-settings", "settings": {}}).encode(), b"\x1f\x8bgarbage"):
        try: run(BKP.import_users(b, raw)); assert False, raw
        except ValueError: pass
    plain = json.dumps({"format": BKP.UFORMAT, "version": 1, "tables": {"users": [{"tg_id": 77, "username": "p"}, {"tg_id": "x"}, "junk"], "targets": "oops"}}).encode()
    st = run(BKP.import_users(b, plain)); assert st["users_new"] == 1                                    # plain (non-gz) JSON accepted, junk rows skipped
    assert run(b.scalar("SELECT COUNT(*) FROM targets")) == n
    bomb = gzip.compress(b"0" * 5_000_000)                                                               # small bomb is fine, size guard is for >400MB
    try: run(BKP.import_users(b, bomb)); assert False
    except ValueError: pass

def test_unknown_columns_ignored():
    b = mkdb()
    doc = {"format": BKP.UFORMAT, "version": 9, "tables": {"users": [{"tg_id": 5, "username": "z", "future_col": "x", "is_admin": 0, "is_allowed": 1}],
                                                            "targets": [{"id": 9, "owner_id": 5, "platform": "instagram", "ttype": "account", "value": "v", "norm": "v", "added_at": 1, "new_field": 1}]}}
    st = run(BKP.import_users(b, json.dumps(doc).encode())); assert st["users_new"] == 1 and st["targets_new"] == 1

class Obj:
    def __init__(s, **k): s.__dict__.update(k)
class Msg:
    def __init__(s): s.out, s.docs = [], []
    async def answer(s, text, **k): s.out.append(text)
    async def answer_document(s, doc, caption=None, **k): s.docs.append((doc, caption))
class Call:
    def __init__(s, data, uid=1): s.data, s.from_user, s.message, s.alerts = data, Obj(id=uid), Msg(), []
    async def answer(s, text=None, **k): s.alerts.append(text)
class State:
    def __init__(s): s.cur = None
    async def set_state(s, v): s.cur = v
    async def clear(s): s.cur = None
class FakeBot:
    def __init__(s, raw): s.raw = raw
    async def download(s, doc, destination): destination.write(s.raw)

def test_handlers():
    db = mkdb(); seed(db); bot.ctx.db = db
    async def edit(msg, text, kb=None): msg.out.append(text)
    BKP.safe_edit = edit
    flat = [b.kw.get("callback_data") for r in BKP._kb().inline_keyboard for b in r]; assert "ad:bk:uexp" in flat and "ad:bk:uimp" in flat
    c = Call("ad:bk:uexp", 11); run(BKP.cb_uexp(c)); assert c.alerts == ["Owner only"] and not c.message.docs
    c = Call("ad:bk:uexp", 1); run(BKP.cb_uexp(c)); doc, cap = c.message.docs[0]; assert "Users: 4" in cap and "Targets: 3" in cap
    raw = doc.a[0] if doc.a else doc.k["file"]
    st = State(); c = Call("ad:bk:uimp", 1); run(BKP.cb_uimp(c, st)); assert st.cur == BKP.BK.uimp
    other = mkdb(); bot.ctx.db = other; bot.ctx.bot = FakeBot(raw)
    m = Msg(); m.from_user = Obj(id=1); m.document = Obj(file_size=len(raw)); run(BKP.got_users_file(m, st))
    assert "Users &amp; data restored" in m.out[0] and "<b>3</b> added" in m.out[0] and st.cur is None
    assert run(other.scalar("SELECT COUNT(*) FROM targets")) == 3
    m = Msg(); m.from_user = Obj(id=1); m.document = Obj(file_size=21 * 1024 * 1024); run(BKP.got_users_file(m, st)); assert "20 MB" in m.out[0]
    m = Msg(); m.from_user = Obj(id=11); m.document = Obj(file_size=10); assert run(BKP.got_users_file(m, st)) is None and not m.out      # only the owner

if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f(); print("ok", k)
    print("ALL OK")
