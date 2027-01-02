"""Emergency stop.   Run: python tests/test_killswitch.py"""
from __future__ import annotations
import os, sys, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.join(ROOT, "tests"))
import test_controls as TC
from app import killswitch as KS, bot_admin as A, perms
run, flat, Call, State = TC.run, TC.flat, TC.Call, TC.State

def test_stop_and_resume():
    db, eng, edits = TC.env(); KS.safe_edit = lambda m, t, kb=None: _e(edits, t, kb)
    now = int(time.time())
    for o in (1, 11):
        run(db.x("INSERT INTO targets(owner_id,platform,ttype,value,norm,status,next_check_at) VALUES(?,?,?,?,?,'active',?)", (o, "instagram", "account", f"a{o}", f"a{o}", now - 5)))
    sql, args = run(KS.owner_filter(db)); assert sql == ""
    c = Call("ad:ks:on", 10); run(KS.cb_toggle(c, State())); assert c.alerts == ["Owner only"] and run(KS.is_on(db)) is False
    c = Call("ad:ks:on", 1); run(KS.cb_toggle(c, State())); assert run(KS.is_on(db)) is True
    sql, args = run(KS.owner_filter(db))
    rows = run(db.q("SELECT owner_id FROM targets WHERE is_active=1" + sql, args)); assert [r["owner_id"] for r in rows] == [1]
    assert "Paused: <b>1</b>" in edits[-1][0] and "ad:ks:off" in flat(edits[-1][1])
    run(KS.cb_toggle(Call("ad:ks:off", 1), State())); assert run(KS.owner_filter(db)) == ("", ())

def test_button_owner_only():
    assert "ad:ks" in flat(A.home_kb(False, True)) and "ad:ks" not in flat(A.home_kb(False, False))
    db, eng, edits = TC.env(); c = Call("ad:ks", 10); assert run(perms.deny(c, 10)) is False; run(KS.cb_ks(c, State())); assert c.alerts == ["Owner only"]

async def _ed(edits, t, kb): edits.append((t, kb))
def _e(edits, t, kb): return _ed(edits, t, kb)

if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"): v(); print("ok", k)
    print("ALL OK")
