"""Profile Bot (verification via userbot) + 'monitor for ban / unban?' add flow.   Run: python tests/test_profilebot.py"""
from __future__ import annotations
import asyncio, json, os, sys, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.join(ROOT, "tests", "_stubs")); sys.path.insert(0, os.path.join(ROOT, "tests"))
os.environ.setdefault("PRIVATE_IG_API", "http://private.test/api/instagram")
import test_engine as TE
from app import bot as B, profilebot as PB
from app.providers import Outcome
run = TE.run

REPLY_YES = ("👍 Profile Details:\n\n👤 Username: @fbpm\n📝 Full Name: Param jyoti\n📖 Bio: जय सिया राम\n👥 Followers: 735440\n➡️ Following: 170\n"
             "📸 Posts: 0\n🔒 Private: No\n✅ Verified: Yes\n🖼 Profile Pic: View\n\nDeveloper: PROXY || @revulet")
REPLY_NO = REPLY_YES.replace("Verified: Yes", "Verified: No").replace("735440", "192")
FAILED = "👍 Failed: 400 Client Error: Bad Request for url: https://www.instagram.com/graphql/query/\n\nDeveloper: PROXY || @revulet"


class Obj:
    def __init__(s, **k): s.__dict__.update(k)

class FakeClient:
    """Userbot client: records what is sent; the bot's replies are queued per poll."""
    def __init__(s, replies): s.sent, s.replies, s.n = [], list(replies), 100
    async def send_message(s, bot, text): s.sent.append((bot, text)); return Obj(id=s.n)
    async def get_messages(s, bot, limit=10, min_id=0):
        if not s.replies: return []
        s.n += 1; r = s.replies.pop(0)
        return [Obj(id=s.n, out=False, raw_text=r)]

class FakeUB:
    def __init__(s, client): s.client, s._probe_lock, s._flood_until = client, asyncio.Lock(), 0

def probe(db, replies, wait=30):
    async def go():
        real = asyncio.sleep
        async def fast(_): await real(0)
        asyncio.sleep = fast
        try:
            c = FakeClient(replies); o = await PB.probe(FakeUB(c), db, "fbpm", wait)
            return o, c
        finally:
            asyncio.sleep = real
    return asyncio.run(go())

def test_parse():
    d = PB.parse_reply(REPLY_YES)
    assert d["verified"] is True and d["followers"] == 735440 and d["following"] == 170 and d["posts"] == 0
    assert d["private"] is False and d["username"] == "fbpm" and d["full_name"] == "Param jyoti" and d["bio"] == "जय सिया राम"
    assert PB.parse_reply(REPLY_NO)["verified"] is False and PB.parse_reply(REPLY_NO)["followers"] == 192
    assert PB.parse_reply(FAILED) is None and PB.parse_reply("") is None and PB.parse_reply("Verified: Yes") is None

def test_probe():
    db, net, eng, ev = TE.setup()
    o, c = probe(db, ["⏳ Fetching...", REPLY_YES])
    assert o.kind == "ok" and o.source == "profilebot" and o.data["verified"] is True
    assert c.sent == [("instaprofilesapp", "/start"), ("instaprofilesapp", "/ig fbpm")], c.sent       # /start only the first time
    o, c = probe(db, [REPLY_NO]); assert c.sent == [("instaprofilesapp", "/ig fbpm")] and o.data["verified"] is False
    o, _ = probe(db, [FAILED]); assert o.kind == "error" and "Failed" in o.detail                     # a bot failure is never a ban
    o, _ = probe(db, [], wait=0); assert o.kind == "error" and "did not respond" in o.detail
    run(db.sset("profile_bot", "@otherbot")); run(db.sset("profile_bot_cmd", "/profile {u}"))
    o, c = probe(db, [REPLY_YES]); assert c.sent[-1] == ("otherbot", "/profile fbpm")
    o = run(PB.probe(FakeUB(None), db, "x")); assert o.kind == "error" and "not logged in" in o.detail

def test_engine_verify_prefers_bot_then_api():
    db, net, eng, ev = TE.setup()
    tid = run(TE.add_target(db, "instagram", "verify", "fbpm"))
    t = run(db.one("SELECT * FROM targets WHERE id=?", (tid,)))
    async def api(u): return Outcome("ok", "private_api", {"verified": False, "followers": 735621})
    eng.fetch_profile = api                                                                    # the API wrongly says "not verified"
    async def good(ub, d, u, wait=60, **kw): return Outcome("ok", "profilebot", {"verified": True, "followers": 735440})
    PB_real = PB.probe; PB.probe = good
    try:
        o = run(eng.run_check(t)); assert o.source == "profilebot" and o.data["verified"] is True
        async def bad(ub, d, u, wait=60, **kw): return Outcome("error", "profilebot", detail="Failed: 400")
        PB.probe = bad
        o = run(eng.run_check(t)); assert o.source == "private_api" and o.data["verified"] is False       # bot failed -> API as before
        run(db.sset("profile_bot_on", "0")); PB.probe = good
        o = run(eng.run_check(t)); assert o.source == "private_api"                                   # switched OFF -> bot not asked
    finally:
        PB.probe = PB_real

# ---- add flow ---------------------------------------------------------------------------------------
class State:
    def __init__(s, **d): s.d, s.cur = dict(d), "add"
    async def get_data(s): return dict(s.d)
    async def update_data(s, **k): s.d.update(k)
    async def set_state(s, v): s.cur = v
    async def clear(s): s.d, s.cur = {}, None
class Msg:
    def __init__(s, text="", uid=5): s.text, s.from_user, s.chat, s.out = text, Obj(id=uid), Obj(id=uid), []
    async def answer(s, text, **k): s.out.append(text); return Obj(delete=_noop)
    async def delete(s): pass
async def _noop(): pass
class Call:
    def __init__(s, data, uid=5): s.data, s.from_user, s.message, s.alerts = data, Obj(id=uid), Msg(uid=uid), []
    async def answer(s, text=None, **k): s.alerts.append(text)

USER = {"tg_id": 5, "is_admin": 1, "is_allowed": 1, "max_targets": 50, "username": "u", "full_name": "U", "created_at": 1}

def flow(platform, ttype, raw, outcome):
    db, net, eng, ev = TE.setup(); B.ctx.db, B.ctx.engine = db, eng
    from app import plans, trial
    run(plans.setup(db)); run(trial.setup(db))
    run(db.x("INSERT INTO users(tg_id,username,full_name,is_admin,is_allowed,created_at) VALUES(5,'u','U',1,1,1)"))
    async def fake_probe(p, ty, nt): return outcome
    eng.probe = fake_probe
    edits, cards = [], []
    async def edit(msg, text, kb=None): edits.append((text, kb))
    async def card(chat, t, kind, info, extra, text, markup, **k): cards.append((t, kind))
    B.safe_edit, B.send_card = edit, card
    async def noav(*a, **k): pass
    B.avatars.save = noav
    st = State(platform=platform, ttype=ttype)
    run(B.got_value(Msg(raw), st, USER))
    return db, st, edits, cards

def cbs(kb): return [b.kw.get("callback_data") for r in kb.inline_keyboard for b in r]
def count(db): return run(db.scalar("SELECT COUNT(*) FROM targets"))
FOUND = Outcome("ok", "private_api", {"followers": 735440, "following": 170, "posts": 0, "full_name": "Param jyoti", "private": False, "verified": True})

def test_found_asks_ban_monitoring():
    for p in ("instagram", "facebook"):
        db, st, edits, cards = flow(p, "account", "fbpm", FOUND)
        assert count(db) == 0 and not cards                                    # nothing added until the user says yes
        text, kb = edits[-1]; assert "Profile found" in text and "monitor this account for a ban" in text and "735,440" in text
        assert cbs(kb) == ["aok:y", "aok:n"]
        c = Call("aok:y"); run(B.cb_add_ok(c, st, USER))
        assert count(db) == 1 and cards and cards[0][1] == "added" and run(db.one("SELECT status FROM targets"))["status"] == "active"
        db, st, edits, cards = flow(p, "account", "fbpm", FOUND)
        c = Call("aok:n"); run(B.cb_add_no(c, st)); assert count(db) == 0 and "Nothing was added" in edits[-1][0]

def test_not_found_asks_unban_monitoring():
    for p in ("instagram", "facebook"):
        db, st, edits, cards = flow(p, "account", "proxyfxc", Outcome("gone", "private_api"))
        text, kb = edits[-1]; assert "No details found" in text and "monitor it for unban" in text and cbs(kb) == ["addany", "m:main"]
        assert count(db) == 0
        run(B.cb_addany(Call("addany"), st)); t = run(db.one("SELECT * FROM targets")); assert t["status"] == "banned"       # unban watch

def test_other_cases_unchanged():
    db, st, edits, cards = flow("tiktok", "account", "bob", FOUND); assert count(db) == 1 and cards                       # tiktok: added at once
    db, st, edits, cards = flow("instagram", "verify", "fbpm", FOUND); assert count(db) == 1 and cards                      # verification: at once
    db, st, edits, cards = flow("instagram", "account", "fbpm", Outcome("error", "private_api", detail="timeout"))
    assert "could not be completed" in edits[-1][0] and cbs(edits[-1][1])[0] == "addany"                                  # inconclusive: old wording

def test_admin_screen_and_button():
    import app.bot_admin as A
    flat = lambda kb: [b.kw.get("callback_data") for r in kb.inline_keyboard for b in r]
    assert "ad:pb" in flat(A.home_kb(False))
    db, net, eng, ev = TE.setup(); B.ctx.db = db
    class UB: 
        async def status(s): return {"logged_in": True, "name": "Me"}
    eng.userbot = UB(); B.ctx.engine = eng
    text, kb = run(PB._screen()); assert "@instaprofilesapp" in text and "/ig {u}" in text and "ad:pb:test" in flat(kb)

if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f(); print("ok", k)
    print("ALL OK")
