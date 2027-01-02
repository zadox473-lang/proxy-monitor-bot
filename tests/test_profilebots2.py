"""Two profile bots (text bot + Beem card/OCR), their switches and order.   Run: python tests/test_profilebots2.py"""
from __future__ import annotations
import asyncio, glob, io, os, sys, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.join(ROOT, "tests", "_stubs")); sys.path.insert(0, os.path.join(ROOT, "tests"))
os.environ["ADMIN_IDS"] = "1"
import test_engine as TE
from app import profilebot as P, bot as B
from app.providers import Outcome
run = TE.run
flat = lambda kb: [b.kw.get("callback_data") for r in kb.inline_keyboard for b in r]

class Obj:
    def __init__(s, **k): s.__dict__.update(k)

TEXT = "Profile Details:\nUsername: @fbpm\nFull Name: Param jyoti\nFollowers: 735,621\nFollowing: 170\nPosts: 12\nPrivate: No\nVerified: Yes\n"

class FakeMsg:
    _id = 100
    def __init__(s, text="", photo=False, urls=(), out=False):
        FakeMsg._id += 1; s.id, s.raw_text, s.photo, s.out = FakeMsg._id, text, photo, out
        s.buttons = [[Obj(url=u) for u in urls]] if urls else None
    async def download_media(s, kind): return b"IMG"

class FakeClient:
    """answers[bot] = list of messages the bot will send back after a command"""
    def __init__(s): s.answers, s.sent, s.box = {}, [], {}
    async def send_message(s, bot, text):
        s.sent.append((bot, text)); m = FakeMsg(text, out=True); s.box[bot] = list(s.answers.get(bot, [])); return m
    async def get_messages(s, bot, limit=10, min_id=0): return list(s.box.get(bot, []))

class UB:
    def __init__(s, client): s.client, s._probe_lock, s._flood_until = client, asyncio.Lock(), 0
    async def status(s): return {"logged_in": True, "name": "MON"}

def env(text_on="1", beem_on="1", first=None):
    db, net, eng, ev = TE.setup(); B.ctx.db, B.ctx.engine = db, eng
    run(db.sset("pb_on_text", text_on)); run(db.sset("pb_on_beem", beem_on))
    if first: run(db.sset("pb_first", first))
    cl = FakeClient(); ub = UB(cl); eng.userbot = ub
    async def noop(_): pass
    P.asyncio.sleep, real = noop, P.asyncio.sleep
    P.ocr_ready = lambda: True
    P.read_card = lambda raw: {"name": "Param Jyoti", "followers": "735.6K", "following": "170", "posts": "12"}
    return db, cl, ub, eng

def test_numbers():
    assert [P.to_int(x) for x in ("13.9K", "1,234", "O", "0", "2.5M", "1B", "12 K", "abc", None, "")] == [13900, 1234, 0, 0, 2500000, 10**9, 12000, None, None, None]

def test_read_card_real_ocr():
    if not P.__dict__.get("ocr_ready") or not shutil_ok(): return
    import app.profilebot as RP
    from importlib import reload
    reload(RP)
    if not RP.ocr_ready(): return
    from PIL import Image, ImageDraw, ImageFont
    fonts = glob.glob("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    if not fonts: return
    im = Image.new("RGB", (700, 380), (24, 24, 28)); d = ImageDraw.Draw(im)
    d.text((40, 40), "Param Jyoti", font=ImageFont.truetype(fonts[0], 40), fill="white"); d.text((40, 100), "@fbpm", font=ImageFont.truetype(fonts[0], 30), fill=(200, 200, 200))
    ft = ImageFont.truetype(fonts[0], 28)
    for x, t in ((40, "735.6K Followers"), (300, "170 Following"), (520, "12 Posts")): d.text((x, 200), t, font=ft, fill="white")
    b = io.BytesIO(); im.save(b, "PNG"); info = RP.read_card(b.getvalue())
    assert info == {"name": "Param Jyoti", "followers": "735.6K", "following": "170", "posts": "12"}, info
    assert RP.read_card(b"\x89PNG not a card"[:0] or _blank()) == {}

def shutil_ok():
    import shutil; return bool(shutil.which("tesseract"))

def _blank():
    from PIL import Image
    b = io.BytesIO(); Image.new("RGB", (300, 200), (0, 0, 0)).save(b, "PNG"); return b.getvalue()

def test_beem_probe_outcomes():
    db, cl, ub, eng = env()
    cl.answers["beem"] = [FakeMsg(photo=True, urls=["https://instagram.com/fbpm"])]
    o = run(P._probe_beem(ub, db, "@FbPm")); assert o.kind == "ok" and o.data["followers"] == 735600 and o.data["approx"] is True and o.data["following"] == 170 and o.data["verified"] is None
    assert o.data["full_name"] == "Param Jyoti" and cl.sent[-1] == ("beem", "/ig FbPm")
    cl.answers["beem"] = [FakeMsg(photo=True, urls=["https://instagram.com/someoneelse"])]        # the reply to an older request is ignored -> times out
    assert run(P._probe_beem(ub, db, "fbpm", wait=0)).kind == "error"
    cl.answers["beem"] = [FakeMsg("❌ No Instagram account found with that username")]
    o = run(P._probe_beem(ub, db, "ghost")); assert o.kind == "suspect" and "no Instagram account" in o.detail
    cl.answers["beem"] = [FakeMsg("Something else")]; assert run(P._probe_beem(ub, db, "x", wait=0)).kind == "error"
    P.read_card = lambda raw: {}
    cl.answers["beem"] = [FakeMsg(photo=True)]; o = run(P._probe_beem(ub, db, "fbpm")); assert o.kind == "error" and "could not be read" in o.detail
    P.read_card = lambda raw: (_ for _ in ()).throw(ValueError("x")); o = run(P._probe_beem(ub, db, "fbpm")); assert o.kind == "error"
    P.ocr_ready = lambda: False; o = run(P._probe_beem(ub, db, "fbpm")); assert o.kind == "error" and "tesseract" in o.detail
    P.ocr_ready = lambda: True; ub.client = None; assert run(P._probe_beem(ub, db, "fbpm")).kind == "error"
    ub.client = cl; run(db.sset("pb_beem_user", "@mybeem")); run(db.sset("pb_beem_cmd", "/profile {u}")); cl.answers["mybeem"] = [FakeMsg(photo=True)]
    run(P._probe_beem(ub, db, "zed")); assert cl.sent[-1] == ("mybeem", "/profile zed")

def test_dispatcher_order_switches_and_verified():
    db, cl, ub, eng = env(first="text")
    cl.answers["instaprofilesapp"] = [FakeMsg(TEXT)]; cl.answers["beem"] = [FakeMsg(photo=True, urls=["instagram.com/fbpm"])]
    o = run(P.probe(ub, db, "fbpm")); assert o.data["verified"] is True and [b for b, _ in cl.sent if b != "instaprofilesapp"] == []        # first bot answered: the second is never asked
    run(db.sset("pb_first", "beem")); cl.sent.clear(); o = run(P.probe(ub, db, "fbpm")); assert o.data["approx"] is True and [b for b, _ in cl.sent] == ["beem"]
    cl.sent.clear(); o = run(P.probe(ub, db, "fbpm", need_verified=True)); assert o.data["verified"] is True and [b for b, _ in cl.sent] == ["instaprofilesapp"]   # blue tick: beem skipped
    run(db.sset("pb_on_text", "0")); cl.sent.clear()
    o = run(P.probe(ub, db, "fbpm")); assert o.kind == "ok" and [b for b, _ in cl.sent] == ["beem"]                                              # only the ON bot is used
    assert run(P.probe(ub, db, "fbpm", need_verified=True)).kind == "error"
    run(db.sset("pb_on_beem", "0")); o = run(P.probe(ub, db, "fbpm")); assert o.kind == "error" and "switched ON" in o.detail
    # fallback to the second bot, and a not-found signal when nobody can see the profile
    run(db.sset("pb_on_text", "1")); run(db.sset("pb_on_beem", "1")); run(db.sset("pb_first", "text")); cl.sent.clear()
    cl.answers["instaprofilesapp"] = [FakeMsg("Failed: 400 Client Error")]
    o = run(P.probe(ub, db, "fbpm")); assert o.kind == "ok" and o.data["approx"] and [b for b, _ in cl.sent] == ["instaprofilesapp", "beem"]
    cl.answers["beem"] = [FakeMsg("No Instagram account found")]; o = run(P.probe(ub, db, "ghost")); assert o.kind == "suspect"
    cl.answers["beem"] = []; o = run(P.probe(ub, db, "ghost", wait=0)); assert o.kind == "error" and "Text bot" in o.detail and "Beem" in o.detail
    ub.client = None; assert run(P.probe(ub, db, "x")).kind == "error"

def test_pipeline_uses_profile_bots_and_beem_not_found_is_a_negative():
    db, cl, ub, eng = env(text_on="0", beem_on="1")
    run(db.sset("pipe_pbot", "1")); run(db.sset("pipe_proxy", "0"))
    cl.answers["beem"] = [FakeMsg("No Instagram account found")]
    import app.engine as EN
    from app.providers import Resp
    async def get(url, params=None, headers=None, proxy=None, timeout=20): return Resp(200, TE.FETCH_FAILED)       # private API: fetch failed
    TE.providers.http.get = get
    steps = run(eng.ig_pipeline_steps("ghost", stop_at_ok=False)); assert steps[0][0] == "Profile bot" and steps[0][1].kind == "suspect"
    # approximate card numbers never overwrite exact ones
    upd = {}; t = {"followers": 735621, "following": 170, "posts": 12, "snapshot": "{}"}
    EN.Engine._snapshot(t, Outcome("ok", "profilebot", {"followers": 735600, "following": 170, "posts": 12, "approx": True, "full_name": "P"}), upd)
    assert "followers" not in upd and upd["display_name"] == "P"
    upd = {}; EN.Engine._snapshot({"followers": None, "snapshot": "{}"}, Outcome("ok", "profilebot", {"followers": 735600, "approx": True}), upd); assert upd["followers"] == 735600

# ---------------------------------------------------------------- admin screen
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

def test_admin_screen_two_bots():
    db, cl, ub, eng = env(text_on="1", beem_on="0"); edits = []
    async def edit(msg, text, kb=None): edits.append((text, kb))
    P.safe_edit = edit; adm = {"is_admin": 1}; st = State()
    text, kb = run(P._screen()); f = flat(kb)
    assert "Text bot" in text and "Beem" in text and "OCR ✅ ready" in text and "First: <b>Text bot</b>" in text
    for cb in ("ad:pb:b:text", "ad:pb:b:beem", "ad:pb:f", "ad:pb:n:beem", "ad:pb:c:beem", "ad:pb:test", "ad:pb:t", "ad:pb:d"): assert cb in f, cb
    run(P.cb_bot_switch(Call("ad:pb:b:beem"), st, adm)); assert run(db.sget("pb_on_beem")) == "1"
    run(P.cb_bot_switch(Call("ad:pb:b:text"), st, adm)); assert run(db.sget("pb_on_text")) == "0"
    run(P.cb_bot_switch(Call("ad:pb:b:evil"), st, adm)); assert run(db.sget("pb_on_evil")) is None
    run(P.cb_bot_switch(Call("ad:pb:b:beem", 5), st, {"is_admin": 0})); assert run(db.sget("pb_on_beem")) == "1"      # not an admin
    run(P.cb_first(Call("ad:pb:f"), st, adm)); assert run(db.sget("pb_first")) == "beem"; run(P.cb_first(Call("ad:pb:f"), st, adm)); assert run(db.sget("pb_first")) == "text"
    run(P.cb_set(Call("ad:pb:n:beem"), st, adm)); m = Msg(text="@beem_two"); run(P.got_bot(m, st, adm)); assert run(db.sget("pb_beem_user")) == "beem_two" and run(db.sget("profile_bot")) is None
    run(P.cb_set(Call("ad:pb:c:beem"), st, adm)); run(P.got_cmd(Msg(text="/x {u}"), st, adm)); assert run(db.sget("pb_beem_cmd")) == "/x {u}" and run(db.sget("profile_bot_cmd")) is None
    run(P.cb_set(Call("ad:pb:set"), st, adm)); run(P.got_bot(Msg(text="newtextbot"), st, adm)); assert run(db.sget("profile_bot")) == "newtextbot"       # old callback = text bot
    run(P.cb_set(Call("ad:pb:cmd"), st, adm)); m = Msg(text="no placeholder"); run(P.got_cmd(m, st, adm)); assert "must contain" in m.out[0]
    # test button: every bot reported separately
    cl.answers["newtextbot"] = [FakeMsg(TEXT)]; cl.answers["beem_two"] = [FakeMsg("No Instagram account found")]
    run(P.cb_test(Call("ad:pb:test"), st, adm)); run(P.got_test(Msg(text="@fbpm"), st, adm)); t = edits[-1][0]
    assert "Text bot" in t and "Verified: <b>Yes</b>" in t and "Beem" in t and "does not exist" in t

if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f(); print("ok", k)
    print("ALL OK")
