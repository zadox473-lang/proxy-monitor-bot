"""Force Join.  Run: python tests/test_forcejoin.py"""
from __future__ import annotations
import asyncio, os, sys, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
try:
    import aiogram  # noqa
    if not hasattr(aiogram, "F"): raise ImportError
except ImportError:
    sys.path.insert(0, os.path.join(ROOT, "tests", "_stubs"))
os.environ.update(BOT_TOKEN="1:x", ADMIN_IDS="1")
from app.db import DB
import app.bot as bot
import app.forcejoin as FJ
run = asyncio.run

class Obj:
    def __init__(s, **k): s.__dict__.update(k)
class FakeBot:
    def __init__(s, members=None, admin=True, broken=()):
        s.members, s.admin, s.broken, s.sent, s.calls = members or {}, admin, set(broken), [], 0
    async def get_me(s): return Obj(id=777)
    async def get_chat_member(s, chat, uid):
        s.calls += 1
        if chat in s.broken: raise RuntimeError("chat not found")
        if uid == 777: return Obj(status="administrator" if s.admin else "member")
        return Obj(status=s.members.get((chat, uid), "left"))
    async def send_message(s, uid, text, **k): s.sent.append((uid, text))
class Msg:
    def __init__(s, uid, text=""): s.from_user, s.text, s.out = Obj(id=uid), text, []
    async def answer(s, text, **k): s.out.append((text, k))
class Call:
    def __init__(s, uid, data):
        s.from_user, s.data, s.out, s.alerts = Obj(id=uid), data, [], []
        s.message = Msg(uid)
    async def answer(s, text=None, **k): s.alerts.append(text)
FJ.CallbackQuery = Call                      # guard() tells buttons from messages with isinstance
class State:
    def __init__(s): s.cur = None
    async def clear(s): s.cur = None
    async def set_state(s, v): s.cur = v

def newdb(**kw):
    db = DB(os.path.join(tempfile.mkdtemp(), "t.db")); bot.ctx.db = db; bot.ctx.bot = FakeBot(**kw); FJ._ok.clear()
    return db

def test_parse():
    ok = FJ.parse_entry("My Channel | https://t.me/mychannel | -1001234567890")
    assert ok == {"name": "My Channel", "link": "https://t.me/mychannel", "chat_id": -1001234567890}
    assert FJ.parse_entry("A | t.me/+AbCdEf123 | 1234567890")["chat_id"] == -1001234567890
    assert FJ.parse_entry("A | https://t.me/abc_def | @abc_def")["chat_id"] == "@abc_def"
    for bad in ("only one", "a | b", "A | https://example.com/x | -100123456", "A | https://t.me/abc | hello", " | https://t.me/abc | -100123456", "A|B|C|D"):
        try: FJ.parse_entry(bad); assert False, bad
        except ValueError: pass

def test_gate_logic():
    db = newdb(members={(-100500, 10): "member", (-100500, 12): "left"})
    ch = {"name": "Main", "link": "https://t.me/main", "chat_id": -100500}
    # nothing configured -> nobody is blocked
    assert run(FJ.missing(bot.ctx.bot, db, 10)) == [] and run(FJ.guard(Msg(10), 10)) is False
    run(FJ._save(db, [ch]))
    assert run(FJ.missing(bot.ctx.bot, db, 10)) == []                   # member
    assert [c["name"] for c in run(FJ.missing(bot.ctx.bot, db, 12))] == ["Main"]   # left
    assert [c["name"] for c in run(FJ.missing(bot.ctx.bot, db, 13))] == ["Main"]   # never joined
    # cache: verified member is not asked again
    n = bot.ctx.bot.calls; run(FJ.missing(bot.ctx.bot, db, 10)); assert bot.ctx.bot.calls == n
    # blocked message shows join button + I've Joined
    m = Msg(13); assert run(FJ.guard(m, 13)) is True
    txt, k = m.out[0]; assert "Join required" in txt and "Main" in txt
    cds = [b.kw.get("callback_data") for r in k["reply_markup"].inline_keyboard for b in r]
    urls = [b.kw.get("url") for r in k["reply_markup"].inline_keyboard for b in r]
    assert "fj:check" in cds and "https://t.me/main" in urls
    # switched off
    run(db.sset("fj_on", "0")); assert run(FJ.guard(Msg(13), 13)) is False
    run(db.sset("fj_on", "1"))

def test_button_press_blocked_and_recheck():
    db = newdb(members={})
    run(FJ._save(db, [{"name": "Main", "link": "https://t.me/main", "chat_id": -100500}]))
    c = Call(13, "wl:0"); assert run(FJ.guard(c, 13)) is True and c.message.out        # normal button: gate shown, handler not run
    # still not joined -> "I've Joined" says so
    c = Call(13, "fj:check")
    async def fake_edit(msg, text, kb=None): msg.out.append((text, kb))
    FJ.safe_edit = fake_edit
    assert run(FJ.guard(c, 13)) is True and any("not joined" in (a or "") for a in c.alerts)
    # user joins -> fresh check passes, main-menu button offered
    bot.ctx.bot.members[(-100500, 13)] = "member"
    c = Call(13, "fj:check"); assert run(FJ.guard(c, 13)) is True
    assert "verified" in c.message.out[-1][0].lower() and c.alerts == ["✅ Verified"]
    assert run(FJ.guard(Call(13, "wl:0"), 13)) is False                                 # now allowed through

def test_unreadable_channel_never_blocks():
    db = newdb(broken=[-100999])
    run(FJ._save(db, [{"name": "Broken", "link": "https://t.me/b", "chat_id": -100999}]))
    assert run(FJ.missing(bot.ctx.bot, db, 13)) == []
    assert bot.ctx.bot.sent and "admin" in bot.ctx.bot.sent[0][1]                      # owner is told once
    n = len(bot.ctx.bot.sent); FJ._ok.clear(); run(FJ.missing(bot.ctx.bot, db, 14)); assert len(bot.ctx.bot.sent) == n

def test_admin_add_remove_toggle():
    db = newdb(admin=True); FJ.safe_edit = lambda *a, **k: asyncio.sleep(0)
    st = State(); m = Msg(1, "Main | https://t.me/main | -1001234567890")
    run(FJ.msg_add(m, st)); lst = run(FJ.channels(db)); assert len(lst) == 1 and "added" in m.out[0][0]
    m = Msg(1, "Main | https://t.me/main | -1001234567890"); run(FJ.msg_add(m, st)); assert "already" in m.out[0][0] and len(run(FJ.channels(db))) == 1
    m = Msg(2, "X | https://t.me/xchannel | -1001111111111"); run(FJ.msg_add(m, st)); assert not m.out and len(run(FJ.channels(db))) == 1   # not owner: ignored
    bot.ctx.bot.admin = False
    m = Msg(1, "Y | https://t.me/ychannel | -1002222222222"); run(FJ.msg_add(m, st)); assert "not an <b>admin</b>" in m.out[0][0] and len(run(FJ.channels(db))) == 1
    bot.ctx.bot.broken.add(-1003333333333)
    m = Msg(1, "Z | https://t.me/zchannel | -1003333333333"); run(FJ.msg_add(m, st)); assert "cannot open" in m.out[0][0]
    run(FJ.cb_toggle(Call(1, "ad:fj:t"), st)); assert run(FJ.enabled(db)) is False
    run(FJ.cb_rm(Call(1, "ad:fj:rm:0"), st)); assert run(FJ.channels(db)) == []

def test_admin_button():
    import app.bot_admin as A
    flat = lambda kb: [b.kw.get("callback_data") for r in kb.inline_keyboard for b in r]
    assert "ad:fj" in flat(A.home_kb(False, True)) and "ad:fj" not in flat(A.home_kb(False))

if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f(); print("ok", k)
    print("ALL OK")
