"""Usage: review_rows.py WORKTREE. One real ten-task replay; then the module's own tests judge edited copies of its ledger."""
import copy, os, shutil, sys, unittest
from pathlib import Path
tree = Path(sys.argv[1]).resolve()
sys.path[:0] = [str(tree / "src"), str(tree)]
sys.dont_write_bytecode = True
os.chdir(tree)
import tests.test_w4_regate as m
C = m.W4RealEntrypointTests
C.setUpClass()
try:
    old = hasattr(C, "ledger_path")
    rows0 = m._events(C.ledger_path) if old else C.rows
    names = ["test_live_replay_scores_six"] if old else [n for n in dir(C) if n.startswith("test_")]
    is_rev = lambda r: r.get("node_type") == "review" or str(r.get("node")).endswith("-rev")
    def no_go(rows):
        for r in rows:
            if r["type"] == "receipt" and r.get("node") == "w4regate-3-rev": r["reason"] = "review_no_go"
        return rows
    def no_accept(rows):
        return [r for r in rows if not (r["type"] == "accept" and r.get("node") == "w4regate-3-impl")]
    cases = {"untouched": lambda r: r, "all review rows removed": lambda r: [x for x in r if not is_rev(x)],
             "review of task 3 removed": lambda r: [x for x in r if x.get("node") != "w4regate-3-rev"],
             "review of task 3 is no-go": no_go, "control: writer accept of task 3 removed": no_accept}
    print("review rows in the real ledger:", sum(map(is_rev, rows0)), "accepted reviews:",
          len({r["node"] for r in rows0 if is_rev(r) and r["type"] == "accept"}), "tests:", len(names))
    for i, (label, edit) in enumerate(cases.items()):
        rows = edit(copy.deepcopy(rows0))
        if old:
            d = C.wall_state.parent / f"edit-{i}"
            shutil.copytree(C.ledger_path.parent, d)
            m._write_events(d / "ledger.jsonl", rows)
            keep, C.ledger_path = C.ledger_path, d / "ledger.jsonl"
        else:
            C.rows = rows
        res = unittest.TestResult()
        for n in names: C(n).run(res)
        if old: C.ledger_path = keep
        bad = res.failures + res.errors
        print(f"{label}: tests {'FAIL' if bad else 'PASS'}", bad[0][1].strip().splitlines()[-1][:200] if bad else "")
finally:
    C.doClassCleanups()
