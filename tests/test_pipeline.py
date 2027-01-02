"""Check pipeline, limited-API confirmation, events + History, scheduler pacing, admin screens.   Run: python tests/test_pipeline.py"""
from __future__ import annotations
import asyncio, json, os, sys, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.join(ROOT, "tests", "_stubs")); sys.path.insert(0, os.path.join(ROOT, "tests"))
os.environ["ADMIN_IDS"] = "1"
import test_engine as TE
from app import providers, history as HS, pipeline as PP, plans as PL, notify as N
from app import bot as B, bot_admin as BA
from app.providers import Outcome, Resp
from app.scheduler import Scheduler
run = TE.run
flat = lambda kb: [b.kw.get("callback_data") for r in kb.inline_keyboard for b in r]

class Obj:
    def __init__(s, **k): s.__dict__.update(k)

def env(proxies=2, pbot=None):
    db, net, eng, ev = TE.setup()
    for i in range(proxies):
        run(db.x("INSERT INTO proxies(url,alive) VALUES(?,1)", (f"http://p{i}:1",)))
    calls = {"proxy": [], "main": [], "pbot": []}
    state = {"proxy": Outcome("ok", "proxy_check", {"username": "x", "followers": 5}), "canary": True, "api": "ok", "apis": {}}
    async def ig_via_proxy(u, px):
        calls["proxy"].append(u)
        return Outcome("ok", "proxy_check", {"username": u}) if (u == "instagram" and state["canary"]) else (Outcome("error", "proxy_check", detail="blocked") if u == "instagram" else state["proxy"])
    providers.ig_via_proxy = ig_via_proxy
    async def sc(key, p, h): calls["main"].append("socialcrawl"); return state["apis"].get("socialcrawl", Outcome("gone", "socialcrawl", detail="handle_unresolved"))
    async def hd(key, h): calls["main"].append("hasdata"); return state["apis"].get("hasdata", Outcome("gone", "hasdata"))
    async def ap(key, h): calls["main"].append("apify"); return state["apis"].get("apify", Outcome("gone", "apify"))
    providers.sc_profile, providers.hasdata_ig, providers.apify_ig = sc, hd, ap
    for k in ("socialcrawl", "hasdata", "apify"):
        run(db.sset(f"key_{k}", "k"))
    return db, net, eng, ev, calls, state

def target(db, status="active", value="alpha"):
    return TE.run(TE.add_target(db, "instagram", "account", value, status))

# ---------------------------------------------------------------- providers
def test_providers_classification():
    async def go():
        seq = {}
        async def get(url, params=None, headers=None, proxy=None, timeout=20): return seq["r"]
        providers.http.get = get
        seq["r"] = Resp(200, {"data": {"user": {"username": "a", "full_name": "A", "edge_followed_by": {"count": 9}, "is_private": False, "is_verified": True}}, "status": "ok"})
        o = await providers.ig_via_proxy("a", "p"); assert o.kind == "ok" and o.data["followers"] == 9 and o.data["verified"] is True
        seq["r"] = Resp(200, {"data": {"user": None}, "status": "ok"}); assert (await providers.ig_via_proxy("a", "p")).kind == "suspect"
        seq["r"] = Resp(404, None); assert (await providers.ig_via_proxy("a", "p")).kind == "suspect"
        for st in (401, 403, 429, 302): seq["r"] = Resp(st, None); assert (await providers.ig_via_proxy("a", "p")).kind == "error"
        seq["r"] = Resp(0, None, "", "transport: x"); assert (await providers.ig_via_proxy("a", "p")).kind == "error"
        seq["r"] = Resp(200, "<html>login</html>", "<html>"); assert (await providers.ig_via_proxy("a", "p")).kind == "error"
        sent = {}
        async def post(url, body, headers=None, proxy=None, timeout=60): sent.update(url=url, body=body, headers=headers); return seq["r"]
        providers.http.post_json = post
        seq["r"] = Resp(201, [{"username": "a", "fullName": "A", "followersCount": 5, "followsCount": 2, "postsCount": 1, "isPrivate": False, "isVerified": True}])
        o = await providers.apify_ig("TOKEN", "a"); assert o.kind == "ok" and o.data["followers"] == 5 and o.data["following"] == 2 and o.data["verified"] is True
        assert "TOKEN" not in sent["url"] and sent["headers"]["Authorization"] == "Bearer TOKEN" and sent["body"] == {"usernames": ["a"]}
        seq["r"] = Resp(201, []); assert (await providers.apify_ig("t", "a")).kind == "gone"
        seq["r"] = Resp(201, [{"error": "User not found"}]); assert (await providers.apify_ig("t", "a")).kind == "gone"
        seq["r"] = Resp(201, [{"error": "Rate limit exceeded"}]); assert (await providers.apify_ig("t", "a")).kind == "error"
        seq["r"] = Resp(401, None); o = await providers.apify_ig("t", "a"); assert o.kind == "error" and "rejected" in o.detail
        seq["r"] = Resp(402, None); assert "credits" in (await providers.apify_ig("t", "a")).detail
        seq["r"] = Resp(201, [{"username": "instagram", "followersCount": 1}]); ok, msg = await providers.test_key("apify", "t"); assert ok
    run(go())

# ---------------------------------------------------------------- pipeline
def test_proxy_first_and_nothing_else_called():
    db, net, eng, ev, calls, st = env(); tid = target(db)
    r = run(eng.process(tid)); assert r["outcome"].source == "proxy_check" and not any("private.test" in u for u in net.calls) and not calls["main"]
    assert run(db.one("SELECT fails FROM targets WHERE id=?", (tid,)))["fails"] == 0

def test_unban_detected_free_and_no_main_api():
    db, net, eng, ev, calls, st = env(); tid = target(db, "banned")
    run(db.x("UPDATE targets SET status_changed_at=? WHERE id=?", (int(time.time()) - 7200, tid)))
    st["proxy"] = Outcome("suspect", "proxy_check", detail="HTTP 404")                       # proxies still say "not found" ...
    net.private = Resp(200, TE.LIVE)                                                           # ... but your private API sees it
    r = run(eng.process(tid)); assert r["event"] == "back_online" and r["target"]["status"] == "active" and not calls["main"]
    e = run(db.one("SELECT * FROM events WHERE target_id=?", (tid,))); assert e["event"] == "back_online" and e["duration"] >= 7190 and e["owner_id"] == 1 and e["platform"] == "instagram"
    # while it stays banned nothing paid is asked either
    tid2 = target(db, "banned", "beta"); net.private = Resp(200, TE.FETCH_FAILED); st["proxy"] = Outcome("suspect", "proxy_check", detail="HTTP 404")
    for _ in range(3): run(eng.process(tid2))
    assert not calls["main"] and run(db.one("SELECT status FROM targets WHERE id=?", (tid2,)))["status"] == "banned"

def test_ban_needs_every_step_and_only_then_main_api_in_order():
    db, net, eng, ev, calls, st = env(); tid = target(db)
    st["proxy"] = Outcome("suspect", "proxy_check", detail="HTTP 404"); net.private = Resp(200, TE.FETCH_FAILED)
    run(eng.process(tid)); assert ev == [] and not calls["main"]                              # 1st failed check: no alert, no paid call
    r = run(eng.process(tid)); assert r["event"] == "down" and r["target"]["status"] == "banned"
    assert calls["main"] == ["socialcrawl"]                                                    # first limited API answered, the others were not touched
    e = run(db.one("SELECT * FROM events WHERE target_id=?", (tid,))); assert e["event"] == "banned" and e["duration"] >= 9 * 3600 - 5      # time frame since watch start
    # any step that still sees the profile cancels the whole thing
    tid2 = target(db, "active", "gamma"); st["proxy"] = Outcome("ok", "proxy_check", {"username": "g"}); calls["main"].clear()
    for _ in range(3): run(eng.process(tid2))
    assert not calls["main"]

def test_order_fallback_and_cap_and_cooldown():
    db, net, eng, ev, calls, st = env(); st["proxy"] = Outcome("suspect", "proxy_check", detail="404"); net.private = Resp(200, TE.FETCH_FAILED)
    run(db.sset("confirm_order", "apify,hasdata,socialcrawl"))
    st["apis"] = {"apify": Outcome("error", "apify", detail="HTTP 500"), "hasdata": Outcome("gone", "hasdata")}
    tid = target(db); run(eng.process(tid)); r = run(eng.process(tid))
    assert calls["main"] == ["apify", "hasdata"] and r["event"] == "down"                      # apify failed -> next in the owner's order
    # false alarm: a limited API says alive -> no alert, and no new paid call during the cool-down
    calls["main"].clear(); st["apis"] = {"apify": Outcome("ok", "apify", {"username": "d"})}
    tid2 = target(db, "active", "delta"); run(eng.process(tid2)); r = run(eng.process(tid2)); assert r["event"] is None and calls["main"] == ["apify"]
    for _ in range(4): run(eng.process(tid2))
    assert calls["main"] == ["apify"] and run(db.one("SELECT status FROM targets WHERE id=?", (tid2,)))["status"] == "active"
    # daily cap
    run(db.sset("confirm_daily_cap", "1")); tid3 = target(db, "active", "eps")
    run(eng.process(tid3)); r = run(eng.process(tid3)); assert r["event"] is None and run(db.one("SELECT status FROM targets WHERE id=?", (tid3,)))["status"] == "active"
    assert run(eng.main_used_today()) >= 1
    # confirmation switched off -> own checks trusted, marked unconfirmed
    run(db.sset("confirm_daily_cap", "0")); run(db.sset("pipe_confirm", "0")); calls["main"].clear(); tid4 = target(db, "active", "zeta")
    run(eng.process(tid4)); r = run(eng.process(tid4)); assert r["event"] == "down" and "unconfirmed" in r["outcome"].source and not calls["main"]

def test_broken_source_is_not_a_ban():
    db, net, eng, ev, calls, st = env(proxies=0)                                                # no proxies: private APIs only
    net.private = Resp(404, None)                                                              # API answers 404 for EVERYONE (like numinfo in your log)
    tid = target(db)
    for _ in range(4): r = run(eng.process(tid))
    assert ev == [] and not calls["main"] and r["outcome"].kind == "error" and "looks down" in r["outcome"].detail
    assert run(db.one("SELECT fails FROM targets WHERE id=?", (tid,)))["fails"] == 0
    # proxies blocked by Instagram (canary fails) are ignored too
    db, net, eng, ev, calls, st = env(); st["canary"] = False; st["proxy"] = Outcome("suspect", "proxy_check", detail="404")
    net.private = Resp(500, None); tid = target(db)
    for _ in range(3): r = run(eng.process(tid))
    assert ev == [] and not calls["main"]

def test_steps_report_and_toggles():
    db, net, eng, ev, calls, st = env()
    steps = run(eng.ig_pipeline_steps("alpha", stop_at_ok=False)); assert [n for n, _ in steps] == ["Proxies", "Private APIs"]
    run(db.sset("pipe_proxy", "0")); assert [n for n, _ in run(eng.ig_pipeline_steps("alpha"))] == ["Private APIs"]
    class UB:
        client = object()
        _probe_lock = asyncio.Lock()
    eng.userbot = UB(); import app.profilebot as PBm
    async def pb(ub, db_, u, wait=60): calls["pbot"].append(u); return Outcome("ok", "profilebot", {"username": u})
    PBm.probe = pb
    assert [n for n, _ in run(eng.ig_pipeline_steps("alpha"))] == ["Private APIs"]            # profile bot is OFF by default
    run(db.sset("pipe_pbot", "1")); s = run(eng.ig_pipeline_steps("alpha")); assert [n for n, _ in s] == ["Profile bot"] and calls["pbot"] == ["alpha"]

def test_profile_fetch_uses_proxy_first_main_last():
    db, net, eng, ev, calls, st = env()
    o = run(eng.fetch_profile("alpha")); assert o.source == "proxy_check" and not calls["main"]
    run(db.sset("px_profile", "0")); o = run(eng.fetch_profile("alpha")); assert o.source == "private_api"
    net.private = Resp(500, None); st["apis"] = {"socialcrawl": Outcome("error", "socialcrawl"), "hasdata": Outcome("ok", "hasdata", {"username": "a"})}
    o = run(eng.fetch_profile("alpha")); assert o.source == "hasdata" and calls["main"] == ["socialcrawl", "hasdata"]

# ---------------------------------------------------------------- scheduler pacing
def test_scheduler_paces_starts():
    db, net, eng, ev, calls, st = env(); now = int(time.time())
    for i in range(40):
        run(db.x("INSERT INTO targets(owner_id,platform,ttype,value,norm,status,added_at,next_check_at) VALUES(1,'instagram','account',?,?,'active',?,?)", (f"u{i}", f"u{i}", now, now - 5)))
    sch = Scheduler(db, eng, eng.proxies); started = []
    async def fake(tid, sem): started.append(tid)
    sch._run_one = fake
    import app.scheduler as S
    real = S.asyncio.sleep
    async def stop(_): raise asyncio.CancelledError()
    S.asyncio.sleep = stop
    try:
        run(db.sset("checks_per_min", "60")); 
        try: run(sch.run())
        except asyncio.CancelledError: pass
    finally: S.asyncio.sleep = real
    assert len(started) == 5, started                                                          # 60/min = 5 per 5-second tick, not 40 at once
    assert run(db.scalar("SELECT COUNT(*) FROM targets WHERE next_check_at>?", (now + 200,))) == 5

# ---------------------------------------------------------------- History
def seed_events(db):
    now = int(time.time())
    a = target(db, "banned", "alpha"); b = TE.run(TE.add_target(db, "tiktok", "account", "tikuser"))
    for i, (tid, pf, ty, ev_, dur) in enumerate(((a, "instagram", "account", "banned", 3600), (a, "instagram", "account", "back_online", 7330), (b, "tiktok", "account", "banned", 99))):
        run(db.x("INSERT INTO events(ts,target_id,owner_id,platform,ttype,value,event,duration,source) VALUES(?,?,?,?,?,?,?,?,?)", (now - 1000 * (3 - i), tid, 1, pf, ty, "alpha" if pf == "instagram" else "tikuser", ev_, dur, "private_api")))
    return a, b

def test_history_tables():
    db, net, eng, ev, calls, st = env(); B.ctx.db = db; seed_events(db)
    assert run(HS.counts(1)) == {"instagram": (1, 2), "tiktok": (1, 1)} and run(HS.counts(77)) == {}
    text, kb = run(HS.home(1)); assert "hs:instagram:0" in flat(kb) and "hs:tiktok:0" in flat(kb) and "hs:facebook:0" not in flat(kb)
    assert "not monitoring" in run(HS.home(77))[0]
    c, pages = run(HS.platform_content(1, "instagram", 0)); assert pages == 1
    assert "<table" in c["html"] and "Unbanned" in c["html"] and "2hr 2min 10sec" in c["html"] and "1hr 0min 0sec" in c["html"] and "@alpha" in c["html"]
    assert "|" in c["md"] and "Unbanned" in c["text"] and "tikuser" not in c["html"] and "Banned" in c["text"]          # only this platform, only this user
    other, _ = run(HS.platform_content(2, "instagram", 0)); assert "Nothing has happened" in other["html"] and "No monitors" in other["html"]
    run(db.x("UPDATE targets SET value=? WHERE id=1", ("<b>x&y",)))
    c, _ = run(HS.platform_content(1, "instagram", 0)); assert "&lt;b&gt;x&amp;y" in c["html"] and "<b>x&y" not in c["html"]    # user text is escaped
    for i in range(20): run(db.x("INSERT INTO events(ts,target_id,owner_id,platform,ttype,value,event) VALUES(?,1,1,'instagram','account','a','changed')", (int(time.time()) + i,)))
    c, pages = run(HS.platform_content(1, "instagram", 1)); assert pages == 3 and "page 2/3" in c["html"]
    kbn = HS._kb("instagram", 1, 3); assert "hs:instagram:0" in flat(kbn) and "hs:instagram:2" in flat(kbn) and "hs" in flat(kbn)
    assert any(x == "hs" for r in B.K.main_menu(False).inline_keyboard for b in r for x in [b.kw.get("callback_data")])

# ---------------------------------------------------------------- admin screens
class Msg:
    def __init__(s, uid=1, text=None): s.out, s.from_user, s.text = [], Obj(id=uid), text
    async def answer(s, text, **k): s.out.append(text); return s
class Call:
    def __init__(s, data, uid=1): s.data, s.from_user, s.alerts, s.message = data, Obj(id=uid), [], Msg(uid)
    async def answer(s, text=None, **k): s.alerts.append(text)
class State:
    def __init__(s): s.d, s.cur = {}, None
    async def get_data(s): return dict(s.d)
    async def update_data(s, **k): s.d.update(k)
    async def set_state(s, v): s.cur = v
    async def clear(s): s.d, s.cur = {}, None

def test_admin_screens():
    db, net, eng, ev, calls, st = env(); B.ctx.db, B.ctx.engine = db, eng
    class UB:
        client = None
        async def status(s): return {"logged_in": False}
    eng.userbot = UB(); edits = []
    async def edit(msg, text, kb=None): edits.append((text, kb))
    PP.safe_edit = edit; BA.safe_edit = edit
    c = Call("ad:pp", 11); run(PP.cb_pp(c, State())); assert c.alerts == ["Owner only"] and not edits
    c = Call("ad:pp"); run(PP.cb_pp(c, State())); text, kb = edits[-1]
    assert "Proxies" in text and "SocialCrawl ✅ → HasData ✅ → Apify ✅" in text and "ad:pp:ord" in flat(kb) and "ad:pp:n:0" in flat(kb) and "ad:keys" in flat(kb)
    run(PP.cb_toggle(Call("ad:pp:t:pipe_confirm"), State())); assert run(db.sget("pipe_confirm")) == "0"
    run(PP.cb_toggle(Call("ad:pp:t:pipe_pbot"), State())); assert run(db.sget("pipe_pbot")) == "1"
    run(PP.cb_toggle(Call("ad:pp:t:evil_key"), State())); assert run(db.sget("evil_key")) is None
    seen = []
    for _ in range(6): run(PP.cb_order(Call("ad:pp:ord"))); seen.append(run(db.sget("confirm_order")))
    assert len(set(seen)) == 6 and all(set(s.split(",")) == {"socialcrawl", "hasdata", "apify"} for s in seen)
    s = State(); run(PP.cb_num(Call("ad:pp:n:0"), s)); m = Msg(text="abc"); run(PP.got_num(m, s)); assert "between" in m.out[0] and run(db.sget("confirm_daily_cap")) is None
    m = Msg(text="42"); run(PP.got_num(m, s)); assert run(db.sget("confirm_daily_cap")) == "42" and s.cur is None
    s = State(); run(PP.cb_test(Call("ad:pp:test"), s)); st["proxy"] = Outcome("suspect", "proxy_check", detail="HTTP 404"); net.private = Resp(200, TE.FETCH_FAILED)
    m = Msg(text="https://instagram.com/Some.User/?x=1"); run(PP.got_test(m, s)); t = edits[-1][0]
    assert "@Some.User" in t and "Proxies" in t and "Private APIs" in t and "not seen by any step" in t
    net.private = Resp(200, TE.LIVE); run(PP.got_test(Msg(text="x"), State())); assert "the profile exists" in edits[-1][0]
    # proxy switches
    c = Call("ad:pxa"); run(PP.cb_px_switch(c, {"is_admin": 1})); assert run(db.sget("px_autotest")) == "0"
    run(PP.cb_px_switch(Call("ad:pxm"), {"is_admin": 1})); assert run(db.sget("pipe_proxy")) == "0"
    c = Call("ad:pxf", 5); run(PP.cb_px_switch(c, {"is_admin": 0})); assert run(db.sget("px_profile")) is None            # non-admin: nothing changes
    text, kb = run(BA.view_proxies()); assert "ad:pxm" in flat(kb) and "ad:pxa" in flat(kb) and "ad:pxf" in flat(kb) and "OFF" in text
    # keys screen offers Apify; wiring
    text, kb = run(BA.view_keys()); assert "Apify" in text and "ad:k:apify" in flat(kb)
    from app import perms; assert perms.perm_for("ad:pxm") == "proxies" and "ad:pp" in perms.OWNER_ONLY
    assert "ad:pp" in flat(BA.home_kb(False, True)) and "ad:pp" not in flat(run(perms.filtered(BA.home_kb(False, True), 10)))
    assert N.SOURCE_LABEL["apify"] == "Apify" and N.SOURCE_LABEL["proxy_check"]
    # settings that are only counters never go to the settings backup
    from app import backup; assert not backup._ok_key("main_calls") and backup._ok_key("pipe_proxy")

def test_internal_api_urls_owner_only():
    db, net, eng, ev, calls, st = env(); B.ctx.db, B.ctx.engine = db, eng
    async def edit(msg, text, kb=None): pass
    BA.safe_edit = edit
    for uid, url, saved in ((5, "http://169.254.169.254/latest", False), (5, "http://127.0.0.1:5000/api", False), (5, "http://54.66.254.41:5000/api/instagram", True), (1, "http://127.0.0.1:5000/api", True)):
        run(db.sset("private_api_url", "")); m = Msg(uid, url); run(BA.got_purl(m, State()))
        assert (run(db.sget("private_api_url")) == url) is saved, (uid, url, m.out)
    m = Msg(5, "http://10.0.0.7/api"); s = State(); s.d = {"p": "tiktok", "n": 1}; run(BA.got_papi(m, s)); assert "Only the owner" in m.out[0]
    assert run(db.sget("private_api.tiktok")) is None

if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f(); print("ok", k)
    print("ALL OK")
