"""usage: order.py WORKTREE. Runs the real replay once, then moves a child's submit row before the parent's receipt
(or drops the VM task's completed receipt) and asks the replay checks of that version whether they notice."""
import copy, json, shutil, sys, tempfile, unittest
from pathlib import Path
wt = Path(sys.argv[1]).resolve()
sys.path[:0] = [str(wt / "src"), str(wt)]
import tests.test_w4_regate as m
C = m.W4RealEntrypointTests
OLD = hasattr(m, "w4_verify")
def score_new(rows, meta):
    D = type("D", (C,), {"setUpClass": classmethod(lambda c: None), "rows": rows, "metadata": meta})
    bad = []
    for n in unittest.TestLoader().getTestCaseNames(D):
        r = unittest.TestResult(); D(n).run(r)
        if not r.wasSuccessful(): bad.append(n)
    return bad
def score_old(rows, meta):
    d = Path(tempfile.mkdtemp())
    try:
        shutil.copytree(C.wall_state, d / "w")
        m._write_events(d / "w/ledger.jsonl", rows); m._write_json(str(d / "w/run-metadata.json"), meta)
        r = m._retime(d / "w", d / "r", m._schedule_clock)
        rep = m.w4_verify.verify(m._manifest(), r / "ledger.jsonl", r / "run-metadata.json", m._deploy_evidence(r / "ledger.jsonl", meta, C.repo, C.env), repo_root=C.repo)
        return [f"{k}:{v['reason']}" for k, v in rep["invariants"].items() if not v["passed"]]
    finally: shutil.rmtree(d)
try:
    C.setUpClass()
    rows0 = m._events(C.wall_state / "ledger.jsonl") if OLD else C.rows
    score = score_old if OLD else score_new
    meta0 = json.loads((C.wall_state / "run-metadata.json").read_text()) if OLD else C.metadata  # not the retimed copy
    nm = C.metadata["manifest_node_map"]
    def show(name, rows): 
        bad = score(rows, copy.deepcopy(meta0)); print(f"{name}: {'NOTICED ' + ', '.join(bad) if bad else 'passes'}", flush=True)
    show("untouched", copy.deepcopy(rows0))
    for t in ("t06", "t08", "t10"):
        rows = copy.deepcopy(rows0)
        i = next(i for i, x in enumerate(rows) if x["type"] == "submit" and x.get("node") == nm[t])
        x = rows.pop(i)
        j = next(i for i, x_ in enumerate(rows) if x_["type"] == "receipt" and x_.get("node") == nm["t01"])
        assert i > j, "real order must be right"
        x["timestamp"] = rows[j]["timestamp"] - 0.001; rows.insert(j, x)
        show(f"{t} submitted before parent t01 finished", rows)
    show("t10 (VM) has no receipt", [x for x in copy.deepcopy(rows0) if not (x["type"] == "receipt" and x.get("node") == nm["t10"])])
finally:
    C.doClassCleanups()
