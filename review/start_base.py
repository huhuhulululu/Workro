"""usage: start_base.py WORKTREE  -- does the regate module notice a writer submit row with a wrong start commit?"""
import io, json, os, sys, unittest
os.chdir(sys.argv[1]); sys.path[:0] = ["src", "."]; sys.dont_write_bytecode = True
os.environ["PYTHONPATH"] = "src"
from tests import test_w4_regate as m
C = m.W4RealEntrypointTests
C.setUpClass()
old = hasattr(C, "ledger_path")
files = [C.ledger_path, C.wall_state / "ledger.jsonl"] if old else []
rows = m._events(C.ledger_path) if old else C.rows
nodes = {n: t for t, n in C.metadata["manifest_node_map"].items() if not n.endswith("-vm-accept")}
pins = {r["feature"]: r["sha"] for r in rows if r.get("status") == "base_pinned"}
is_w = lambda r: r["type"] == "submit" and r.get("node") in nodes
starts = {nodes[r["node"]]: r["sha"] for r in rows if is_w(r)}
print("recorded run: pins", len(pins), "pin == writer submit sha for all:", pins == starts)
clean = C.doClassCleanups  # keep the recorded state until the last round
C.tearDown_exceptions = []
C.setUpClass = C.doClassCleanups = classmethod(lambda c: None)
def go(label):
    r = unittest.TextTestRunner(stream=io.StringIO()).run(unittest.defaultTestLoader.loadTestsFromTestCase(C))
    print(label, "- ran", r.testsRun, "failed", [t[0].id().split(".")[-1] for t in r.failures + r.errors])
go("unchanged rows")
def tamper(rs, pick):
    for r in rs:
        if pick(r): r["sha"] = "0" * 40
    return rs
def apply(pick):
    if old:
        for f in files: f.write_text("".join(json.dumps(r) + "\n" for r in tamper(m._events(f), pick)))
    else: C.rows = tamper(json.loads(json.dumps(rows)), pick)
apply(is_w); go("writer submit sha = 000..0")
apply(lambda r: r.get("status") == "base_pinned"); go("control: pin sha = 000..0")
clean()
