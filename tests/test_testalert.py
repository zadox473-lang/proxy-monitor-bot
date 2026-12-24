"""Test Alert feature.  Run: python tests/test_testalert.py"""
from __future__ import annotations
import asyncio, io, json, os, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
try:
    import aiogram  # noqa
    if not hasattr(aiogram, "F"): raise ImportError
except ImportError:
    sys.path.insert(0, os.path.join(ROOT, "tests", "_stubs"))
os.environ.update(BOT_TOKEN="1:x", ADMIN_IDS="1")
from PIL import Image
from app.db import DB
import app.bot as bot
import app.testalert as TA
import app.cards as cards
run = asyncio.run


class Obj:
    def __init__(s, **k): s.__dict__.update(k)
class FakeBot:
    def __init__(s): s.photos, s.texts = [], []
    async def send_photo(s, uid, photo, caption=None, reply_markup=None, **k): s.photos.append((uid, caption, reply_markup))
    async def send_message(s, uid, text, **k): s.texts.append((uid, text))
class FakeState:
    def __init__(s, **d): s.d, s.cur = dict(d), None
    async def get_data(s): return dict(s.d)
    async def update_data(s, **k): s.d.update(k)
    async def set_state(s, v): s.cur = v
    async def get_state(s): return s.cur
    async def clear(s): s.d, s.cur = {}, None
class Msg:
    def __init__(s): s.out = []
    async def answer(s, text, **k): s.out.append(text)

def newdb():
    db = DB(os.path.join(tempfile.mkdtemp(), "t.db")); bot.ctx.db = db; bot.ctx.bot = FakeBot()
    run(TA.setup(db))
    for uid, adm in ((1, 1), (10, 0), (11, 0)):
        run(db.x("INSERT INTO users(tg_id,username,full_name,is_admin,is_allowed,created_at) VALUES(?,?,?,?,1,1)", (uid, f"u{uid}", f"User{uid}", adm)))
    return db

def test_parse():
    assert TA.parse_duration("9h 7m 21s") == 9 * 3600 + 7 * 60 + 21
    assert TA.parse_duration("2d") == 172800 and TA.parse_duration("09:07:21") == 32841 and TA.parse_duration("07:21") == 441
    assert TA.parse_duration("abc") is None and TA.parse_duration("5") is None and TA.parse_duration("0s") is None and TA.parse_duration("9h xyz") is None
    now = time.time()
    assert abs(TA.parse_when("45m", now) - (now + 2700)) < 1 and TA.parse_when("now", now) == now
    for s in ("14:30", "9:15 pm", "12:05 am"):
        at = TA.parse_when(s, now); assert at and now < at <= now + 86400 + 5, s
    assert TA.parse_when("25:00", now) is None and TA.parse_when("13 pm", now) is None and TA.parse_when("30d", now) is None and TA.parse_when("soon", now) is None
    assert TA.parse_stats("48,230 312 187", "account") == {"followers": 48230, "following": 312, "posts": 187}
    assert TA.parse_stats("12 4", "account") is None and TA.parse_stats("12400", "channel") == {"subscribers": 12400}

def test_prepare():
    assert TA.prepare_target("instagram", "story", "@someone")["meta"]["handle"] == "someone"
    assert "/reel/Df7Ewguh3C5/" in TA.prepare_target("instagram", "reel", "Df7Ewguh3C5")["value"]
    for bad in (("tiktok", "reel", "hello"), ("instagram", "account", "bad name!")):
        try: TA.prepare_target(*bad); assert False
        except ValueError: pass
    assert TA.prepare_target("github", "account", "octocat")["norm"] == "octocat"

CASES = [(p, ty, ev) for p in TA.SERVICES for ty in TA.types_for(p) for ev, _ in TA.EVENTS[ty]]
RAW = {"account": "someuser", "channel": "@somechan", "bot": "@somebot", "verify": "someuser",
       "reel": "https://www.instagram.com/reel/Df7Ewguh3C5/", "story": "someuser"}

def payload(p, ty, ev, dur=4 * 3600 + 17 * 60 + 9):
    raw = RAW[ty]
    if ty == "reel" and p == "tiktok": raw = "https://www.tiktok.com/@a/video/1234567890"
    if ty == "reel" and p == "facebook": raw = "https://www.facebook.com/reel/1234567890"
    return {"platform": p, "ttype": ty, "event": ev, "norm": TA.prepare_target(p, ty, raw), "dur": dur, "stats": None, "owner": 1}

def test_matrix_and_marking():
    newdb(); fb = bot.ctx.bot
    assert len(CASES) > 30
    for p, ty, ev in CASES:
        run(TA.send_alert(fb, 1, payload(p, ty, ev)))
    assert len(fb.photos) + len(fb.texts) >= len(CASES)
    for uid, cap, mk in fb.photos:
        assert uid == 1 and cap.startswith(TA.BANNER) and "not</b> a real detection" in cap
    # time frame really is the one asked for
    t, ev, o, ex = TA.build(payload("instagram", "account", "banned"), 1_000_000)
    assert t["status_changed_at"] - t["added_at"] == 4 * 3600 + 17 * 60 + 9 and ev == "down"
    txt = TA.N.build_event(t, ev, o, {**ex, "_by": "Me"})
    assert "4h 17m 9s" in txt and "ACCOUNT BANNED" in txt and "Source:</b> Test" in txt
    t, ev, o, ex = TA.build(payload("instagram", "account", "back", 3600), time.time())
    assert ev == "back_online" and "1h 0m 0s" in TA.N.build_event(t, ev, o, ex)
    t, ev, o, ex = TA.build(payload("instagram", "story", "removed_early", 3600), time.time())
    assert "Removed Early" in TA.N.build_event(t, ev, o, ex) or "Story Removed" in TA.N.build_event(t, ev, o, ex)

def test_stamp():
    base = cards.render(accent="red", platform="instagram", tag="X", pill="BANNED", headline="ACCOUNT BANNED", sub="s", name="n", handle="@h")
    out = cards.stamp_test(base)
    a, b = Image.open(io.BytesIO(base)).convert("RGB"), Image.open(io.BytesIO(out)).convert("RGB")
    assert a.size == b.size == (1080, 660)
    assert b.getpixel((5, 5))[0] > 240 and b.getpixel((5, 5))[2] < 80          # amber band on top
    from PIL import ImageChops
    d = ImageChops.difference(a, b).convert("L").point(lambda v: 255 if v > 8 else 0)
    for gx in range(4):                                                        # every part of the picture carries the watermark
        for gy in range(3):
            box = (gx * 270, 40 + gy * 190, (gx + 1) * 270, 40 + (gy + 1) * 190)
            assert d.crop(box).getbbox(), box

def test_access_and_schedule():
    db = newdb(); fb = bot.ctx.bot
    assert run(TA.can_use(1)) and not run(TA.can_use(10))
    run(TA._set_granted([10])); assert run(TA.can_use(10)) and not run(TA.can_use(11))
    assert not TA.is_owner(10)
    # schedule via the handler, then the loop sends it only once and only to its owner
    st = FakeState(p="instagram", ty="account", ev="banned", norm=payload("instagram", "account", "banned")["norm"], dur=600, run_at=time.time() - 1)
    seen = []
    async def fake_edit(msg, text, kb=None): seen.append(text)
    TA.safe_edit = fake_edit
    class C:
        data = "ta:go"; from_user = Obj(id=10); message = Obj()
        async def answer(self, *a, **k): pass
    run(TA.cb_go(C(), st))
    assert seen and "Scheduled" in seen[0] and len(run(TA.pending(db, 10))) == 1 and run(TA.pending(db, 1)) == []
    async def once():
        t = asyncio.create_task(TA.run(fb, db))
        for _ in range(100):                                   # wait until the loop has handled everything that was due
            await asyncio.sleep(0.1)
            if not await db.q("SELECT 1 FROM test_alerts WHERE done=0 AND run_at<=?", (int(time.time()),)) and (fb.photos or fb.texts): break
        await asyncio.sleep(0.3); t.cancel()
        try: await t
        except asyncio.CancelledError: pass
    run(once()); run(once())
    assert [u for u, *_ in fb.photos] == [10] and run(TA.pending(db, 10)) == []
    # a user without access cannot schedule
    st = FakeState(**st.d); c = C(); c.from_user = Obj(id=11); n0 = len(fb.photos)
    run(TA.cb_go(c, st)); assert run(db.scalar("SELECT COUNT(*) FROM test_alerts")) == 1
    # limit per user
    for _ in range(TA.MAX_PENDING):
        run(db.x("INSERT INTO test_alerts(owner_id,run_at,payload,done) VALUES(10,9999999999,'{}',0)"))
    st = FakeState(p="instagram", ty="account", ev="banned", norm=payload("instagram", "account", "banned")["norm"], dur=600, run_at=time.time() + 5)
    cnt = run(db.scalar("SELECT COUNT(*) FROM test_alerts")); run(TA.cb_go(C(), st))
    assert run(db.scalar("SELECT COUNT(*) FROM test_alerts")) == cnt

def test_story_limit():
    newdb(); m = Msg()
    st = FakeState(p="instagram", ty="story", ev="removed_early", norm=payload("instagram", "story", "removed_early")["norm"])
    run(TA._set_dur(m, st, 1, 90000)); assert "under 24h" in m.out[0] and "dur" not in st.d
    run(TA._set_dur(m, st, 1, 3600)); assert st.d["dur"] == 3600 and st.cur is TA.TA.when

def test_admin_home_button():
    import app.bot_admin as A
    flat = lambda kb: [b.kw.get("callback_data") for r in kb.inline_keyboard for b in r]
    assert "ta:home" in flat(A.home_kb(False, True)) and "ta:home" not in flat(A.home_kb(False))

if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f(); print("ok", k)
    print("ALL OK")
