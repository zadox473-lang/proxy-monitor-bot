"""Admin permissions, per-user plan & limits, dashboards, unban time format, details via Telegram UB.   Run: python tests/test_controls.py"""
from __future__ import annotations
import asyncio, json, os, sys, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.join(ROOT, "tests", "_stubs")); sys.path.insert(0, os.path.join(ROOT, "tests"))
os.environ.setdefault("PRIVATE_IG_API", "http://private.test/api/instagram")
os.environ["ADMIN_IDS"] = "1"
import test_engine as TE
from app import bot as B, perms, dashboard, usercustom as UC, plans as PL, audit as AU, notify as N, cards, profilebot as PB
from app import bot_admin as A
from app.db import ACTOR
from app.providers import Outcome
from app.util import fmt_hms_long
run = TE.run
flat = lambda kb: [b.kw.get("callback_data") for r in kb.inline_keyboard for b in r]

class Obj:
    def __init__(s, **k): s.__dict__.update(k)
class FakeBot:
    def __init__(s): s.sent = []
    async def send_message(s, uid, text, **k): s.sent.append((uid, text))
class Call:
    def __init__(s, data, uid=10): s.data, s.from_user, s.alerts, s.edits = data, Obj(id=uid), [], []; s.message = Obj()
    async def answer(s, text=None, **k): s.alerts.append(text)
class Msg:
    def __init__(s, text, uid=10): s.text, s.from_user, s.out = text, Obj(id=uid), []
    async def answer(s, text, **k): s.out.append(text)
class State:
    def __init__(s): s.d, s.cur = {}, None
    async def get_data(s): return dict(s.d)
    async def update_data(s, **k): s.d.update(k)
    async def set_state(s, v): s.cur = v
    async def clear(s): s.d, s.cur = {}, None

def env():
    db, net, eng, ev = TE.setup(); B.ctx.db, B.ctx.engine, B.ctx.bot = db, eng, FakeBot()
    run(PL.setup(db)); run(UC.setup(db)); run(AU.setup(db)); AU._pending.clear(); AU.DELAY = 0.05
    for uid, adm in ((1, 1), (10, 1), (11, 0)):
        run(db.x("INSERT INTO users(tg_id,username,full_name,is_admin,is_allowed,created_at) VALUES(?,?,?,?,1,?)", (uid, f"u{uid}", f"User{uid}", adm, int(time.time()))))
    edits = []
    async def edit(msg, text, kb=None): edits.append((text, kb))
    for m in (perms, UC): m.safe_edit = edit
    async def send(uid, text, **k): B.ctx.bot.sent.append((uid, text))
    UC.send = send
    return db, eng, edits

def test_perm_mapping():
    assert perms.perm_for("ad:keys") == "keys" and perms.perm_for("ad:k:socialcrawl") == "keys" and perms.perm_for("ad:i:3") == "intervals"
    assert perms.perm_for("ad:iv") == "intervals" and perms.perm_for("ad:pxt") == "proxies" and perms.perm_for("ad:ubl") == "ub"
    assert perms.perm_for("ad:pa:tiktok:1") == "papi" and perms.perm_for("ad:papi") == "papi" and perms.perm_for("uc:5:7") == "grant"
    assert perms.perm_for("ad:usq") == "users" and perms.perm_for("ad:pb:t") == "profilebot" and perms.perm_for("ad:home") is None
    assert perms.perm_for("ad:pl") is None and perms.perm_for("ad:wl:2") is None

def test_deny_and_filter():
    db, eng, edits = env()
    run(db.sset("admin_perms", json.dumps({"10": ["keys", "papi"]})))
    c = Call("ad:keys"); assert run(perms.deny(c, 10)) is True and "do not have access" in c.alerts[0]
    c = Call("ad:k:hasdata"); assert run(perms.deny(c, 10)) is True                       # old / inner buttons are refused too
    assert run(perms.deny(Call("ad:iv"), 10)) is False and run(perms.deny(Call("ad:pl"), 10)) is False
    assert run(perms.deny(Call("ad:keys"), 11)) is False                                    # other admin unaffected
    m = Msg("/storybot x"); assert run(perms.deny(m, 10)) is False
    run(db.sset("admin_perms", json.dumps({"10": ["storybot"]}))); assert run(perms.deny(Msg("/storybot x"), 10)) is True
    run(db.sset("admin_perms", json.dumps({"10": ["keys", "papi"]})))
    kb = A.home_kb(False, False); f = flat(run(perms.filtered(kb, 10)))
    assert "ad:keys" not in f and "ad:papi" not in f and "ad:iv" in f and "m:main" in f
    assert not any(x.startswith(("ad:pl", "ad:pm", "ad:bk", "ad:bc", "ad:tw")) for x in f)        # owner-only buttons never shown to admins
    assert "ad:keys" in flat(run(perms.filtered(kb, 1)))                                          # owner sees everything
    assert "ad:ap" in flat(A.home_kb(False, True)) and "ad:ap" not in flat(A.home_kb(False, False))

def test_permission_screens():
    db, eng, edits = env(); B.ctx.db = db
    c = Call("ad:ap", 10); run(perms.cb_list(c, State())); assert c.alerts == ["Owner only"]
    c = Call("ad:ap", 1); run(perms.cb_list(c, State())); text, kb = edits[-1]; assert "ad:ap:v:10" in flat(kb) and "ad:ap:v:1" not in flat(kb)
    c = Call("ad:ap:t:10:keys", 1); run(perms.cb_toggle(c)); assert run(perms.blocked(db, 10)) == {"keys"} and c.alerts == ["⛔ Blocked"]
    run(perms.cb_toggle(Call("ad:ap:t:10:keys", 1))); assert run(perms.blocked(db, 10)) == set()
    run(perms.cb_all(Call("ad:ap:b:10", 1))); assert run(perms.blocked(db, 10)) == set(perms.PERMS)
    run(perms.cb_all(Call("ad:ap:a:10", 1))); assert run(perms.blocked(db, 10)) == set()
    c = Call("ad:ap:t:10:keys", 10); run(perms.cb_toggle(c)); assert run(perms.blocked(db, 10)) == set()          # admins cannot edit permissions

def test_dashboards():
    db, eng, edits = env()
    class UB:
        async def status(s): return {"logged_in": True, "name": "MONITOR"}
    eng.userbot = UB()
    run(db.x("INSERT INTO targets(owner_id,platform,ttype,value,norm,status,added_at,next_check_at) VALUES(11,'instagram','account','a','a','banned',?,?)", (int(time.time()), 0)))
    o, _ = run(dashboard.render(True)); a, _ = run(dashboard.render(False))
    assert "SocialCrawl" in o and "HasData" in o and "Telegram UB" in o and "Proxies" in o
    for bad in ("SocialCrawl", "HasData", "Proxies", "Userbot", "Telegram UB", "error", "Admin Panel →"):
        assert bad not in a, bad
    assert "Targets: <b>1</b>" in a and "Instagram" in a and "operational" in a and "Banned" in a

def test_unban_time_format():
    assert fmt_hms_long(12 * 3600 + 14 * 60 + 14) == "12hr 14min 14sec" and fmt_hms_long(59) == "0hr 0min 59sec"
    assert fmt_hms_long(2 * 86400 + 3 * 3600 + 7 * 60 + 21) == "2d 3hr 7min 21sec" and fmt_hms_long(None) == "N/A"
    t = {"id": 1, "platform": "instagram", "ttype": "account", "value": "x", "norm": "x", "status": "active", "added_at": time.time() - 50000,
         "status_changed_at": time.time(), "meta": "{}", "snapshot": "{}", "followers": 5, "following": 1, "posts": 2, "display_name": None, "fails": 0, "owner_id": 1}
    extra = {"downtime": 12 * 3600 + 14 * 60 + 14, "was": "banned"}
    txt = N.build_back_online(t, Outcome("ok", "private_api", {}), extra)
    assert "Time Taken For Unban:</b> 12hr 14min 14sec" in txt and "Was down" not in txt
    png = cards.card_for_event(t, "back_online", Outcome("ok", "private_api", {}), extra, None, None); assert png[:4] == b"\x89PNG"

def test_user_plan_and_limits():
    db, eng, edits = env(); fb = B.ctx.bot
    assert run(UC.adjust_days(db, 11, 7)) is None                                           # no plan yet
    run(PL.grant(db, 11, "pro", 10))
    until = run(UC.adjust_days(db, 11, 5)); assert 14.9 * 86400 < until - time.time() < 15.1 * 86400
    until = run(UC.adjust_days(db, 11, -100)); assert until <= time.time() + 2                  # cannot go below "now"
    # personal interval / limit
    assert run(eng.interval_seconds("instagram", "account", 11)) == run(eng.interval_seconds("instagram", "account"))
    run(UC._set(db, 11, "interval", 7)); assert run(eng.interval_seconds("instagram", "account", 11)) == 420
    assert run(eng.interval_seconds("instagram", "account", 12)) != 420 and run(eng.interval_seconds("instagram", "account")) != 420
    run(UC._set(db, 11, "targets", 77)); assert run(PL.limit_for(db, 11, False, 50)) == 77 and run(PL.limit_for(db, 12, False, 50)) == 50
    run(UC._set(db, 11, "interval", None)); assert run(eng.interval_seconds("instagram", "account", 11)) != 420

def test_admin_actions_announced_to_owner():
    db, eng, edits = env(); fb = B.ctx.bot; run(PL.grant(db, 11, "basic", 5))
    async def go():
        ACTOR.set((10, "Rahul · ID 10"))
        await UC.cb_days(Call("uc:d:11:7", 10))
        await UC.cb_give(Call("uc:gd:11:pro:30", 10))
        st = State(); st.d["uc_uid"] = 11; m = Msg("5", 10); await UC.got_interval(m, st); assert "5 min" in m.out[0]
        await asyncio.sleep(0.4)
    run(go())
    owner = [t for u, t in fb.sent if u == 1]; assert len(owner) == 1
    assert "Plan time changed" in owner[0] and "Plan granted" in owner[0] and "Personal limit set" in owner[0] and "Rahul" in owner[0]
    assert any(u == 11 and "plan time was updated" in t for u, t in fb.sent) and any(u == 11 and "You received" in t for u, t in fb.sent)
    assert run(UC.get_custom(db, 11))["interval"] == 5
    st = State(); st.d["uc_uid"] = 11; m = Msg("0", 10); run(UC.got_interval(m, st)); assert "between 1 and 1440" in m.out[0]      # bad input
    n = len(edits); c = Call("uc:11", 12); run(UC.cb_home(c, State())); assert c.alerts == [None] and len(edits) == n                               # a normal user is ignored
    ADMIN = run(db.one("SELECT 1 FROM users WHERE tg_id=10")); assert ADMIN

def test_user_view_button_and_ub_label():
    db, eng, edits = env()
    text, kb = run(A.view_user(11, 1)); assert "uc:11" in flat(kb)
    text, kb = run(A.view_user(1, 1)); assert "uc:1" not in flat(kb)
    f = flat(A.home_kb(False, False)); lab = [b.kw["text"] for r in A.home_kb(False, False).inline_keyboard for b in r if b.kw.get("callback_data") == "ad:ub"]
    assert lab == ["📱 Telegram UB"], lab

def test_details_via_telegram_ub_toggle():
    db, net, eng, ev = TE.setup()
    seen = []
    async def bot(ub, d, u, wait=60): seen.append(u); return Outcome("ok", "profilebot", {"verified": True, "followers": 9})
    async def api(u): return Outcome("ok", "private_api", {"verified": False, "followers": 1})
    real = PB.probe; PB.probe = bot; eng._private_ig = api
    try:
        assert run(eng.fetch_profile("bob")).source == "private_api" and seen == []                                     # OFF -> APIs only
        run(db.sset("profile_bot_details", "1"))
        assert run(eng.fetch_profile("bob")).source == "profilebot" and seen == ["bob"]                                 # ON -> bot first
        o = run(eng.probe("instagram", "account", {"norm": "bob", "value": "bob", "meta": {}})); assert o.source == "profilebot"
        async def bad(ub, d, u, wait=60): return Outcome("error", "profilebot", detail="Failed")
        PB.probe = bad; assert run(eng.fetch_profile("bob")).source == "private_api"                                     # bot gave nothing -> APIs
    finally:
        PB.probe = real

def _seed_targets(db):
    now = int(time.time())
    for owner, val in ((1, "own_owner"), (10, "own_admin"), (11, "user_a"), (11, "user_b")):
        run(db.x("INSERT INTO targets(owner_id,platform,ttype,value,norm,status,added_at,next_check_at) VALUES(?,'instagram','account',?,?,'active',?,0)", (owner, val, val, now)))

def test_admin_sees_only_own_targets_until_granted():
    db, eng, edits = env(); _seed_targets(db)
    import app.bot_admin as BA; BA.safe_edit = (lambda msg, text, kb=None: _rec(edits, text, kb))
    run(db.x("INSERT INTO users(tg_id,username,full_name,is_admin,is_allowed,created_at) VALUES(12,'u12','Admin2',1,1,?)", (int(time.time()),)))
    assert run(perms.sees_all(db, 1)) is True and run(perms.sees_all(db, 10)) is False
    # target list
    c = Call("ad:wl:0", 10); run(BA.cb_all_targets(c)); text, kb = edits[-1]
    assert "My Targets" in text and "(1)" in text and len(flat(kb)) == 2
    c = Call("ad:wl:0", 1); run(BA.cb_all_targets(c)); text, kb = edits[-1]; assert "All Targets" in text and "(4)" in text
    # opening someone else's target by id is refused for a plain admin, allowed for the owner and for their own
    tid = lambda v: run(db.scalar("SELECT id FROM targets WHERE value=?", (v,)))
    rowu = lambda uid: run(db.one("SELECT * FROM users WHERE tg_id=?", (uid,)))
    c = Call("t:x", 10); assert run(B._get_target(c, rowu(10), tid("user_a"))) is None and c.alerts == ["Target not found"]
    assert run(B._get_target(Call("t:x", 10), rowu(10), tid("own_admin"))) is not None
    assert run(B._get_target(Call("t:x", 1), rowu(1), tid("user_a"))) is not None
    # users list / user card hide other people's counts from a plain admin
    text, kb = run(BA.view_users(viewer_id=10)); assert "targets" not in " ".join(str(b.kw.get("text")) for r in kb.inline_keyboard for b in r)
    text, kb = run(BA.view_users(viewer_id=1)); assert "2 targets" in " ".join(str(b.kw.get("text")) for r in kb.inline_keyboard for b in r)
    text, kb = run(BA.view_user(11, 10)); assert "Targets" not in text
    text, kb = run(BA.view_user(11, 1)); assert "Targets: <b>2</b>" in text
    # dashboard scoped
    a, _ = run(dashboard.render(False, 10)); assert "My targets: <b>1</b>" in a
    class UB:
        async def status(s): return {"logged_in": False}
    eng.userbot = UB()
    o, _ = run(dashboard.render(True, 1)); assert "Targets: <b>4</b>" in o
    # home button label
    f = run(perms.filtered(A.home_kb(False, False), 10)); labs = [b.kw["text"] for r in f.inline_keyboard for b in r if b.kw.get("callback_data") == "ad:wl:0"]
    assert labs == ["📋 My Targets"], labs
    # owner grants -> admin sees everything, owner toggles it back
    c = Call("ad:ap:s:10", 10); run(perms.cb_alltargets(c)); assert c.alerts == ["Owner only"] and run(perms.sees_all(db, 10)) is False
    c = Call("ad:ap:s:10", 1); run(perms.cb_alltargets(c)); assert run(perms.sees_all(db, 10)) is True and "all targets" in c.alerts[0].lower()
    assert "ad:ap:s:10" in flat(edits[-1][1])
    c = Call("ad:wl:0", 10); run(BA.cb_all_targets(c)); text, kb = edits[-1]; assert "All Targets" in text and "(4)" in text
    assert run(B._get_target(Call("t:x", 10), rowu(10), tid("user_a"))) is not None
    text, kb = run(BA.view_users(viewer_id=10)); assert "2 targets" in " ".join(str(b.kw.get("text")) for r in kb.inline_keyboard for b in r)
    assert [b.kw["text"] for r in run(perms.filtered(A.home_kb(False, False), 10)).inline_keyboard for b in r if b.kw.get("callback_data") == "ad:wl:0"] == ["📋 All Targets"]
    run(perms.cb_alltargets(Call("ad:ap:s:10", 1))); assert run(perms.sees_all(db, 10)) is False

def _rec(edits, text, kb):
    async def f(): edits.append((text, kb))
    return f()

if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f(); print("ok", k)
    print("ALL OK")
