"""Mock-API tests (no network, no aiogram/httpx needed).   Run:  python -m pytest -q   or   python tests/test_engine.py"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("PRIVATE_IG_API", "http://private.test/api/instagram")

from app import providers  # noqa: E402
from app.db import DB  # noqa: E402
from app.engine import Engine, normalize_target, story_posted_at  # noqa: E402
from app.providers import Resp  # noqa: E402
from app.proxies import ProxyPool, parse_proxy  # noqa: E402
from app.util import fmt_duration  # noqa: E402
from app import notify as N  # noqa: E402

LIVE = {"status": "success", "result": {"Username": "eluvieon", "Full Name": "Asmit", "Bio": "11:11?", "Followers": 13974,
        "Following": 8, "Posts": 0, "Private": "No", "Verified": "No"}, "credit": {"Developer": "x"}}
FETCH_FAILED = {"error": "Fetch Failed", "details": "JSONDecodeError Expecting value: line 1 column 1 (char 0) while opening https://www.instagram.com/graphql/query/"}


class FakeNet:
    """Programmable replacement for providers.http.get"""
    def __init__(self):
        self.private = Resp(200, LIVE)
        self.sc_profile = Resp(404, {"error": {"details": {"reason": "handle_unresolved"}}})
        self.sc_stories = Resp(200, {"data": {"items": []}})
        self.sc_post = Resp(200, {"data": {"post": {"author": {"username": "x"}}}})
        self.hd = Resp(200, {"requestMetadata": {"status": "ok"}, "profile": {"username": "x", "followers": 5}})
        self.calls = []

    async def get(self, url, params=None, headers=None, proxy=None, timeout=20):
        self.calls.append(url)
        if "private.test" in url:
            return self.private
        if "/v1/instagram/profile" in url:
            return self.sc_profile
        if "/v1/instagram/stories" in url:
            return self.sc_stories
        if "/v1/instagram/post" in url or "/v1/tiktok/post" in url:
            return self.sc_post
        if "/v1/tiktok/profile" in url:
            return self.sc_profile
        if "hasdata" in url:
            return self.hd
        if "ipify" in url:
            return Resp(200, {"ip": "1.1.1.1"})
        return Resp(500, None, "unexpected " + url)


def setup():
    d = tempfile.mkdtemp()
    db = DB(os.path.join(d, "t.db"))
    net = FakeNet()
    providers.http.get = net.get
    providers._cache.clear()
    eng = Engine(db, ProxyPool(db), userbot=None)
    events = []

    async def on_event(t, ev, o, extra):
        events.append((ev, t["status"], extra))
    eng.on_event = on_event
    return db, net, eng, events


async def add_target(db, platform, ttype, raw, status="active"):
    nt = normalize_target(platform, ttype, raw)
    now = int(time.time())
    await db.x("INSERT INTO targets(owner_id,platform,ttype,value,norm,status,added_at,next_check_at,meta) VALUES(?,?,?,?,?,?,?,?,?)",
               (1, platform, ttype, nt["value"], nt["norm"], status, now - 3600 * 9, now, json.dumps(nt["meta"])))
    return (await db.one("SELECT id FROM targets ORDER BY id DESC LIMIT 1"))["id"]


def run(c):
    return asyncio.run(c)


# ---------------------------------------------------------------- tests
def test_duration():
    assert fmt_duration(9 * 3600 + 7 * 60 + 21) == "9h 7m 21s"
    assert fmt_duration(59) == "0m 59s"
    assert fmt_duration(2 * 86400 + 3 * 3600 + 7 * 60 + 21) == "2d 3h 7m 21s"


def test_proxy_parse():
    assert parse_proxy("1.2.3.4:8080") == "http://1.2.3.4:8080"
    assert parse_proxy("u:p@1.2.3.4:8080") == "http://u:p@1.2.3.4:8080"
    assert parse_proxy("1.2.3.4:8080:u:p") == "http://u:p@1.2.3.4:8080"
    assert parse_proxy("socks5://u:p@1.2.3.4:1080") == "socks5://u:p@1.2.3.4:1080"
    assert parse_proxy("garbage") is None and parse_proxy("# c") is None


def test_normalize():
    assert normalize_target("instagram", "account", "@EluvieOn")["norm"] == "eluvieon"
    assert normalize_target("instagram", "account", "https://www.instagram.com/eluvieon/?hl=en")["norm"] == "eluvieon"
    assert normalize_target("instagram", "reel", "https://www.instagram.com/reel/AbC123_x-9/?igsh=1")["norm"] == "AbC123_x-9"
    assert normalize_target("tiktok", "account", "@User.Name")["norm"] == "user.name"
    assert normalize_target("telegram", "channel", "https://t.me/Example_Chan")["norm"] == "example_chan"
    assert normalize_target("telegram", "channel", "t.me/+AbCdEf")["norm"] == "+AbCdEf"
    for bad in [("instagram", "story", "https://www.instagram.com/stories/user/"), ("facebook", "story", "x"),
                ("instagram", "account", "a b c")]:
        try:
            normalize_target(*bad)
            assert False, bad
        except ValueError:
            pass


def test_story_timestamp_roundtrip():
    now_ms = int((time.time() - 2 * 3600) * 1000)
    sid = str((now_ms - 1314220021721) << 23)
    got = story_posted_at(sid)
    assert got and abs(got - (now_ms / 1000)) < 1
    assert story_posted_at("123") is None            # garbage id -> falls back to added_at
    nt = normalize_target("instagram", "story", f"https://www.instagram.com/stories/user/{sid}/")
    assert not nt["meta"]["estimated"] and abs(nt["meta"]["expires_at"] - (got + 86400)) < 1


def test_private_api_parsing():
    db, net, eng, _ = setup()
    o = run(providers.private_ig("http://private.test/api/instagram", "eluvieon"))
    assert o.kind == "ok" and o.data["followers"] == 13974 and o.data["posts"] == 0 and o.data["private"] is False
    net.private = Resp(200, FETCH_FAILED)
    assert run(providers.private_ig("http://private.test/api/instagram", "x")).kind == "suspect"
    net.private = Resp(0, None, "", "transport: ConnectTimeout")
    assert run(providers.private_ig("http://private.test/api/instagram", "x")).kind == "error"


def test_ig_ban_flow_consecutive_and_confirmation():
    db, net, eng, events = setup()
    run(db.sset("key_socialcrawl", "sc_test"))
    tid = run(add_target(db, "instagram", "account", "eluvieon"))

    async def flow():
        r = await eng.process(tid)                      # healthy
        assert r["outcome"].kind == "ok" and r["target"]["followers"] == 13974
        net.private = Resp(200, FETCH_FAILED)
        r = await eng.process(tid)                      # fail 1 -> NO alert
        assert r["target"]["fails"] == 1 and r["target"]["status"] == "active" and not events
        assert r["target"]["next_check_at"] - time.time() < 120    # quick retry (60s)
        r = await eng.process(tid)                      # fail 2 -> confirm via SocialCrawl 404 -> BANNED
        assert r["target"]["status"] == "banned", r
        assert events and events[-1][0] == "down" and events[-1][2]["new_status"] == "banned"
        text = N.build_event(r["target"], "down", r["outcome"], events[-1][2])
        assert "ACCOUNT BANNED" in text and "Time Frame" in text and "SocialCrawl" in text and "13,974" in text, text
        print("\n---- BAN ALERT ----\n" + text)
        n = len(events)
        await eng.process(tid)                          # still down -> silent, no duplicate alert
        assert len(events) == n
        net.private = Resp(200, LIVE)
        r = await eng.process(tid)                      # unban
        assert r["target"]["status"] == "active" and events[-1][0] == "back_online"
        print("\n---- BACK ONLINE ----\n" + N.build_event(r["target"], "back_online", r["outcome"], events[-1][2]))
    run(flow())


def test_false_alarm_when_private_api_blocked_but_profile_exists():
    db, net, eng, events = setup()
    run(db.sset("key_socialcrawl", "sc_test"))
    net.sc_profile = Resp(200, {"success": True, "data": {"author": {"username": "eluvieon", "followers": 1000, "following": 5, "posts_count": 3, "private": False}}})
    net.private = Resp(200, FETCH_FAILED)
    tid = run(add_target(db, "instagram", "account", "eluvieon"))

    async def flow():
        await eng.process(tid)
        r = await eng.process(tid)
        assert r["target"]["status"] == "active" and r["target"]["fails"] == 0 and not events
        assert r["target"]["followers"] == 1000
    run(flow())


def test_infra_errors_never_become_ban():
    db, net, eng, events = setup()
    net.private = Resp(0, None, "", "transport: ReadTimeout")
    tid = run(add_target(db, "instagram", "account", "eluvieon"))

    async def flow():
        for _ in range(6):
            r = await eng.process(tid)
        assert r["target"]["status"] == "active" and r["target"]["fails"] == 0 and r["target"]["err_count"] == 6 and not events
    run(flow())


async def _true(): return True


def test_no_confirm_api_declares_after_n_fails_unconfirmed():
    db, net, eng, events = setup()
    net.private = Resp(200, FETCH_FAILED)
    tid = run(add_target(db, "instagram", "account", "eluvieon"))

    async def flow():
        eng._canary_ok = lambda *a, **k: _true()                         # the known-live check passes: the API really says "not found"
        await eng.process(tid)
        r = await eng.process(tid)
        assert r["target"]["status"] == "active" and not events          # no confirmation API -> a ban is NOT announced
        await db.sset("allow_unconfirmed", "1")                          # owner explicitly allows unconfirmed bans
        r = await eng.process(tid)
        assert r["target"]["status"] == "banned" and "unconfirmed" in N.build_event(r["target"], "down", r["outcome"], events[-1][2])
    run(flow())


def test_confirm_api_failure_does_not_alert():
    db, net, eng, events = setup()
    run(db.sset("key_socialcrawl", "sc_test"))
    net.private = Resp(200, FETCH_FAILED)
    net.sc_profile = Resp(402, {"error": "no credits"})
    tid = run(add_target(db, "instagram", "account", "eluvieon"))

    async def flow():
        await eng.process(tid)
        r = await eng.process(tid)
        assert r["target"]["status"] == "active" and not events
    run(flow())


def test_tiktok_gone_and_private():
    db, net, eng, events = setup()
    run(db.sset("key_socialcrawl", "sc_test"))
    net.sc_profile = Resp(404, {"error": {"details": {"reason": "account_gone"}}})
    tid = run(add_target(db, "tiktok", "account", "@someone"))

    async def flow():
        await eng.process(tid)
        r = await eng.process(tid)
        assert r["target"]["status"] == "banned"
    run(flow())
    db2, net2, eng2, ev2 = setup()
    run(db2.sset("key_socialcrawl", "sc_test"))
    net2.sc_profile = Resp(404, {"error": {"details": {"reason": "account_private"}}})
    tid = run(add_target(db2, "tiktok", "account", "@someone"))

    async def flow2():
        await eng2.process(tid)
        r = await eng2.process(tid)
        assert r["target"]["status"] == "private"
    run(flow2())


def test_story_early_removal_and_expiry():
    db, net, eng, events = setup()
    run(db.sset("key_socialcrawl", "sc_test"))
    posted = time.time() - 3 * 3600
    sid = str((int(posted * 1000) - 1314220021721) << 23)
    tid = run(add_target(db, "instagram", "story", f"https://www.instagram.com/stories/user/{sid}/"))
    net.sc_stories = Resp(200, {"data": {"items": [{"id": sid + "_123"}]}})

    async def flow():
        r = await eng.process(tid)
        assert r["outcome"].kind == "ok" and r["target"]["status"] == "active"
        assert N.story_left(r["target"]).startswith(("20h", "21h"))
        net.sc_stories = Resp(200, {"data": {"items": []}})
        providers._cache.clear()   # real checks are minutes apart; cache TTL is only 45s
        await eng.process(tid)
        r = await eng.process(tid)
        assert r["target"]["status"] == "removed_early" and r["target"]["is_active"] == 0
        text = N.build_event(r["target"], "down", r["outcome"], events[-1][2])
        assert "STORY REMOVED EARLY" in text and "still left" in text, text
        print("\n---- STORY REMOVED EARLY ----\n" + text)
    run(flow())

    # natural expiry
    db2, net2, eng2, ev2 = setup()
    posted = time.time() - 24.5 * 3600
    meta = {"handle": "user", "story_id": "1", "posted_at": posted, "expires_at": posted + 86400}
    run(db2.x("INSERT INTO targets(owner_id,platform,ttype,value,norm,added_at,next_check_at,meta) VALUES(1,'instagram','story','u','1',?,0,?)",
              (int(posted), json.dumps(meta))))
    r = run(eng2.process(1))
    assert r["target"]["status"] == "expired" and "not a ban" in N.build_event(r["target"], "down", r["outcome"], ev2[-1][2])


def test_probe_on_add_and_reel():
    db, net, eng, events = setup()
    run(db.sset("key_socialcrawl", "sc_test"))
    nt = normalize_target("instagram", "reel", "https://www.instagram.com/reel/AbCdEfGhIj/")
    assert run(eng.probe("instagram", "reel", nt)).kind == "ok"
    net.sc_post = Resp(404, {"error": {"details": {"reason": "post_not_found"}}})
    assert run(eng.probe("instagram", "reel", nt)).kind == "gone"


def test_key_testing():
    db, net, eng, _ = setup()
    ok, msg = run(providers.test_key("socialcrawl", "k"))
    net.sc_profile = Resp(401, {})
    assert run(providers.test_key("socialcrawl", "bad")) == (False, "Key rejected (HTTP 401)")
    net.sc_profile = Resp(402, {})
    assert "no credits" in run(providers.test_key("socialcrawl", "k"))[1]


def test_proxy_pool_flow():
    db, net, eng, _ = setup()
    pool = ProxyPool(db)
    res = run(pool.add_many("1.1.1.1:80\n1.1.1.1:80\nbad\nu:p@2.2.2.2:8080"))
    assert res == {"added": 2, "duplicates": 1, "invalid": 1}
    t = run(pool.test_all())
    assert t == {"tested": 2, "alive": 2, "dead": 0}
    run(pool.mark("http://1.1.1.1:80", False)); run(pool.mark("http://1.1.1.1:80", False)); run(pool.mark("http://1.1.1.1:80", False))
    st = run(pool.stats())
    assert st == {"total": 2, "alive": 1, "dead": 1}
    assert run(pool.pick()) == "http://u:p@2.2.2.2:8080"


if __name__ == "__main__":
    import inspect
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and inspect.isfunction(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as e:
                import traceback
                traceback.print_exc()
                print(f"FAIL {name}: {e!r}")
                fails += 1
    sys.exit(1 if fails else 0)
