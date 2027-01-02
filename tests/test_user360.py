"""User 360 screen.   Run: python tests/test_user360.py"""
from __future__ import annotations
import json, os, sys, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.join(ROOT, "tests"))
import test_controls as TC
from app import bot as B, perms, user360 as U, bot_admin as A
run, flat, Call, State = TC.run, TC.flat, TC.Call, TC.State

def env():
    db, eng, edits = TC.env()
    from app import trial as TR; run(TR.setup(db))
    async def edit(msg, text, kb=None): edits.append((text, kb))
    U.safe_edit = edit
    now = int(time.time())
    run(db.x("INSERT INTO targets(owner_id,platform,ttype,value,norm,status,added_at,last_check_at,next_check_at) VALUES(11,'instagram','account','abc','abc','active',?,?,?)", (now, now - 60, now + 300)))
    return db, eng, edits

def test_owner_sees_everything():
    db, eng, edits = env()
    run(TC.UC._set(db, 11, "interval", 1))
    c = Call("ud:11", 1); run(U.cb_main(c, State())); text, kb = edits[-1]
    assert "User11" in text and "1 min (personal)" in text and "@abc" not in text and "abc" in text
    f = flat(kb); assert "uc:11" in f and "ud:t:11:0" in f and "ad:ut:11" in f
    c = Call("ud:t:11:0", 1); run(U.cb_targets(c, State())); assert "every 1 min" in edits[-1][0]

def test_admin_view_and_log():
    db, eng, edits = env()
    run(db.sset("admin_perms", json.dumps({"10": ["keys"]})))
    run(db.x("INSERT INTO audit_log(ts,actor_id,actor_name,title,before,after) VALUES(?,?,?,?,?,?)", (int(time.time()), 10, "User10", "Personal limit set", "", "Interval = 1 min")))
    c = Call("ud:10", 1); run(U.cb_main(c, State())); text, kb = edits[-1]
    assert "Blocked features: keys" in text and "Changes made: 1" in text and "ad:ap:v:10" in flat(kb) and "ud:l:10" in flat(kb)
    c = Call("ud:l:10", 1); run(U.cb_log(c, State())); assert "Interval = 1 min" in edits[-1][0]

def test_gate():
    db, eng, edits = env(); n = len(edits)
    c = Call("ud:11", 10); run(U.cb_main(c, State()))              # admin without 'all targets' access
    assert c.alerts == ["Not available"] and len(edits) == n
    run(db.sset("admin_alltargets", json.dumps([10]))); c = Call("ud:11", 10); run(U.cb_main(c, State())); assert len(edits) == n + 1
    text, kb = run(A.view_user(11, 10)); assert "ud:11" in flat(kb)
    text, kb = run(A.view_user(11, 99)); assert "ud:11" not in flat(kb)

if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"): v(); print("ok", k)
    print("ALL OK")
