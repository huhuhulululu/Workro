"""Resume of a review whose first attempt is dead and whose second start was refused.
Run from the root of a checkout: PYTHONPATH=src python3 -B a8.py [cursor|claude]
cursor: attempt 2 is refused by Cursor (HTTP 429, real start script). claude: attempt 2 is refused by the claude_cloud script (exit 16).
Real next/route/dispatch/collect commands, real driver and run_json; stand-ins: vendor, quota snapshot, clock of the driver.
Exit 0 when the resume stops although a lane is free."""
import json, os, runpy, subprocess, sys
from types import SimpleNamespace as N
from unittest.mock import patch
sys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), "src")]
from tests import test_cursor_cloud, test_cursor_refusal, test_s9_claude_cloud_review_backup as T
from workro import route, slot_hold
from workro.ledger import Ledger
mode = (sys.argv[1:] or ["cursor"])[0]
class Case(T.ClaudeCloudReviewDispatchAndCollectTests):
    def runTest(self): pass
t = Case(); t.setUp()
server = test_cursor_refusal._LoopbackServer(lambda raw, i: (429, {}, b'{"error":{"code":"rate_limited"}}'))
try:
    t._configure_operator_files(wait_timeout_s=1.0, poll_s=0.2)
    cfg = t.config_dir
    def edit(name, fn):
        doc = json.loads((cfg / name).read_text()); fn(doc); (cfg / name).write_text(json.dumps(doc))
    script = test_cursor_cloud.CursorCloudAdapterTests._make_real_cursor_dispatch_copy(t, server.port, synth_key="synth-key-not-real", tag="busy")
    edit("local-exec.json", lambda d: d["cursor_cloud"].update(dispatch_script=str(script), environments={}))
    def lanes(d):
        rows = d["lanes"]; claude = next(r for r in rows if r["id"] == "claude-cloud")
        rows.append(dict(claude, id="claude-b", priority=5))
        if mode == "claude": rows[:] = [r for r in rows if r["id"] != "cursor-cloud"] + [dict(claude, id="claude-c", priority=9)]
    edit("lanes.json", lanes)
    edit("routing.json", lambda d: next(r for r in d["ratings"] if r["agent"] == "cursor").update(effort="medium"))  # as in the ordered test
    edit("readings-map.json", lambda d: d["lanes"].update(cursor={"group": "cursor", "required_windows": ["5h", "7d"]}))
    edit("limits.json", lambda d: d.update(**{route.LANE_INFLIGHT_CAP_KEY: {"value": {"claude-b" if mode == "cursor" else "claude-c": 1}, "source": "fixture"}}))
    def snapshot(**_):
        s = T.ClaudeCloudReviewDispatchAndCollectTests.fresh_snapshot(t); row = s["accounts"][1]
        s["accounts"] = [dict(row, account="acct-a1"), dict(row, lane="cursor", account="acct-c1", family="cursor", group="cursor")]
        return s
    h, _, _ = t._setup_claimed_routed_review(writer_worktree=t._make_clean_writer_checkout("writer"))
    last = "claude-b" if mode == "cursor" else "claude-c"
    busy = dict(node="other", graph="other", feature="other", node_type="implement", attempt=1, fence=1, placement="claude_cloud", lane=last,
                agent="claude", model=T._MODEL, family="anthropic", account="acct-a1", sample_ref="s_other", branch="workro/other")
    import time
    h.append(dict(busy, type="submit", state="submitted", status="submitted", timestamp=time.time()))
    clock = [1000.0]
    virtual = N(sleep=lambda s: clock.__setitem__(0, clock[0] + s), monotonic=lambda: clock[0], time=time.time)
    drv = runpy.run_path("bin/workro-run")["main"].__globals__
    class Stop(Exception): pass
    def fail(r, nxt=None, rc=1): raise Stop(f"{r} | next: {' '.join(str(nxt).split()[-1:])}")
    def sh(cmd, env, timeout=None):
        if cmd[3] in ("intake-handover", "plan"): return subprocess.CompletedProcess(cmd, 0, '{"ok": true}', "")
        if cmd[3] == "dispatch" and mode == "claude":  # refuse only claude-b
            lane = [e for e in h.read_events() if e.get("node") == "rev-1" and e["type"] == "route"][-1]["lane"]
            p = t.fake_claude_script
            if lane == "claude-b": good = p.read_text(); p.write_text("#!/bin/sh\nexit 16\n")
        with patch.dict(os.environ, {"WORKRO_NEXT_NODE": env.get("WORKRO_NEXT_NODE", "")}), patch("workro.cli.readings.snapshot", snapshot):
            code, rows, err = t.invoke(*cmd[3:])
        if cmd[3] == "dispatch" and mode == "claude" and lane == "claude-b": p.write_text(good)
        if os.environ.get("V"): print("   ", cmd[3], code, json.dumps(rows)[:600], err[:300])
        return subprocess.CompletedProcess(cmd, code, json.dumps(rows[-1]) if rows else "", err)
    drv.update(sh=sh, time=virtual, fail=fail)
    def drive():
        base = ["workro", "--state-dir", t.state]
        o = N(est_lines=None, retry_failed=False, timeout=30.0, poll_interval=5.0, implement_placement=None)
        d = slot_hold.node_driver(o, h, str(cfg), {}, base, [*base, "status"], ["resume"], t.root, "orca", "impl-1", [None], {}, t.root / "r.json", 600,
            N(review_deadline=None), None, False, batch_route_lock=None, review_time_left=lambda: None, fmt_cmd=lambda c, _: " ".join(map(str, c)), fail=fail,
            run_json=drv["run_json"], sh=sh, run_ok=None, collect_local=None, pinned_env=dict, publish_review=lambda: None,
            writer_revision=lambda: ("a" * 40, ""), clock=virtual.monotonic, sleep=virtual.sleep)
        try: return "finished on " + d("rev-1", {"item_ref": "rev-1", "kind": "review", "repo": t.REPO}, lambda a, p: "review\n", _run_deadline=None)
        except Stop as e: return f"stopped: {e}"
    submits = lambda: [(e["attempt"], e["lane"]) for e in h.read_events() if e.get("node") == "rev-1" and e["type"] == "submit"]
    first = drive()
    refused = [(e["attempt"], e["lane"], e["reason"]) for e in h.read_events() if e.get("node") == "rev-1" and e["type"] == "dispatch_failed"]
    print(f"HTTP starts {len(server.bodies)}; run 1:", first[:230], "| submits", submits(), "| refused", refused)
    h.append(dict(busy, type="receipt", state="completed", status="completed", exit_code=0, commit=t.receipt_sha, timestamp=time.time()))
    before = after = submits()
    second = drive(); after = submits()
    print(f"resume, lane {last} free again:", second[:230], "| new submits", submits()[len(before):])
    bad = "failed before submit" in second and submits() == before
finally:
    server.close(); t.tearDown()
print("WRONG: a free lane exists, but the resume needs --retry-failed" if bad else ("ok: the resume started the free lane" if after != before else "ok: not shown"))
sys.exit(0 if bad else 1)
