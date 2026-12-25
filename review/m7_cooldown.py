"""Run from the root of a checkout: PYTHONPATH=src python3 -B <this> [cursor|claude] [trial|notrial] [stagger seconds]
Two review drivers of one batch run in parallel (real node_driver, real run_json, each workro command a real process).
The first review lane refuses each start. Exit 0: a driver stopped with lane_cooldown though another lane was free."""
import importlib.machinery, importlib.util, json, os, subprocess, sys, threading, time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
sys.path[:0] = ["src", "."]
from tests import test_s9_claude_cloud_review_backup as T
from workro import cli, slot_hold

def snap(**_):
    acc = lambda h, l, f: T.account(h, lane=l, family=f, group=f)
    return {"taken_at": datetime.now(timezone.utc).isoformat(), "key_allow": [], "local": {"state": "enough", "external_procs": 0},
            "accounts": [acc("acct-o1", "codex", "openai"), acc("acct-a1", "claude", "anthropic"), acc("acct-c1", "cursor", "cursor")]}

if sys.argv[1:2] == ["--cli"]:
    with patch("workro.cli.readings.snapshot", side_effect=snap): sys.exit(cli.main(sys.argv[2:]))

which, trial = (sys.argv[1:] + ["cursor"])[0], "notrial" not in sys.argv
stagger = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0
loader = importlib.machinery.SourceFileLoader("wrun", "bin/workro-run")
W = importlib.util.module_from_spec(importlib.util.spec_from_loader("wrun", loader)); loader.exec_module(W)
class X(T.ClaudeCloudReviewDispatchAndCollectTests):
    def runTest(self): pass
def stop(m, n=None, rc=1): raise RuntimeError("STOP " + str(m))
def edit(p, f):
    d = json.loads(p.read_text()); f(d); p.write_text(json.dumps(d))

x, srv, T0 = X(), None, time.time(); x.setUp()
try:
    led, _, _ = x._setup_claimed_routed_review(writer_worktree=x._make_clean_writer_checkout("writer"))
    first = "cursor-cloud" if which == "cursor" else "claude-cloud"
    if which == "cursor":
        from tests import test_cursor_cloud as C, test_cursor_refusal as R
        def answer(raw, i): time.sleep(1); return 400, {}, b'{"error":{"code":"invalid_argument"}}'
        srv = R._LoopbackServer(answer)
        script = C.CursorCloudAdapterTests._make_real_cursor_dispatch_copy(x, srv.port, synth_key="synth-key-not-real", tag="b")
        edit(x.config_dir/"local-exec.json", lambda d: d["cursor_cloud"].update(dispatch_script=str(script), environments={}))
    else:
        x.fake_claude_script.write_text("#!/bin/sh\nsleep 1\ncase \"$*\" in *claude-cloud-b*) echo '{}';; esac\nexit 16\n")
    def lanes(d):
        for q in d["lanes"]:
            if q["id"] == first and trial: q["paused_until"] = datetime.fromtimestamp(T0 - 7200, timezone.utc).isoformat()
            if which == "claude" and q["id"] == "cursor-cloud": q["paused"] = True
        if which == "claude": d["lanes"].append(dict(next(q for q in d["lanes"] if q["id"] == first), id="claude-cloud-b", priority=1, paused_until=None))
    edit(x.config_dir/"lanes.json", lanes)
    def routing(d):
        for q in d["ratings"]:
            if q["task_type"] == "review": q["effort"] = "medium"
        d["ratings"].append(dict(d["ratings"][-1], id="impl-cur", task_type="implement", effort="high", priority=2))
        d["model_tiers"], d["tier_table"] = {T._CURSOR_MODEL: "L"}, []
    edit(x.config_dir/"routing.json", routing)
    edit(x.config_dir/"readings-map.json", lambda d: d["lanes"].update(cursor={"group": "cursor", "required_windows": ["5h", "7d"]}))
    run = x.root/"run"; run.mkdir(); log = []; W.fail = stop; W.review_time_left = lambda: None
    def sh(cmd, env, timeout=None, cwd=None):
        a = cmd[1:]
        if "collect" in a: raise RuntimeError("SUBMITTED, collect reached")
        t = time.time()
        p = subprocess.run([sys.executable, "-B", os.path.abspath(__file__), "--cli", *a], env={**os.environ, **(env or {}), "PYTHONPATH": "src"}, capture_output=True, text=True)
        d = W.parse_json(p.stdout); name = next(i for i, v in enumerate(a) if v in ("route", "dispatch", "next", "plan", "intake-handover"))
        log.append((round(t-T0, 1), round(time.time()-T0, 1), a[name], a[name+1] if len(a) > name+1 else "", p.returncode, (d.get("decision") or {}).get("lane_id"), d.get("reason"), d.get("failure_class")))
        return p
    W.sh = sh
    def drive(nid, out):
        base = ["workro", "--state-dir", str(led.state_dir)]
        o = SimpleNamespace(est_lines=None, retry_failed=False, timeout=30, poll_interval=1, implement_placement=None)
        g = slot_hold.node_driver(o, led, str(x.config_dir), {}, base, [*base, "status"], ["resume"], run, "orca", "impl-1", [None], {}, run/(nid+".json"), 30, SimpleNamespace(review_deadline=None), None, True,
            batch_route_lock=threading.Lock(), review_time_left=lambda: None, fmt_cmd=lambda c, _: "", fail=stop, run_json=W.run_json, sh=sh, run_ok=stop, collect_local=stop, pinned_env=dict, publish_review=lambda: None, writer_revision=lambda: ("a"*40, ""), clock=time.monotonic)
        ho = {"item_ref": nid, "repo": x.REPO, "acceptance": ["Review"], "risk_tier": "small", "handed_at": "2026-12-25T00:00:00Z", "kind": "review", "data_level": "normal", "base_sha": x.base_sha,
              "writer_node": {"id": "impl-1", "type": "implement", "risk": "small", "actual_family": "openai", "mainline": "impl-1"}}
        try: out[nid] = str(g(nid, ho, lambda a, p: "review\n"))
        except BaseException as e: out[nid] = f"{type(e).__name__}: {e}"[:200]
    out = {}; ts = []
    for n in ("rev-2", "rev-3"):
        ts.append(threading.Thread(target=drive, args=(n, out))); ts[-1].start(); time.sleep(stagger)
    for t in ts: t.join()
    again = {}
    for n, v in out.items():
        if "lane_cooldown" in v: drive(n, again)
    for r in log:
        if r[2] in ("route", "dispatch"): print("  ", *r)
    print("RESULT", out); print("RESUME", again)
    bad = any("lane_cooldown" in v for v in out.values())
finally:
    if srv: srv.close()
    x.doCleanups(); x.tearDown()
print("WRONG: a routed review stopped with lane_cooldown" if bad else "ok: no stop with lane_cooldown"); sys.exit(0 if bad else 1)
