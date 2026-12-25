"""Usage, from the root of a checkout: PYTHONPATH=src python3 -B a2.py [cursor_cloud|claude_cloud]. Exit 0: the wrong result is shown.
A REJECT committed and pushed inside the wait limit; the collect that reads it runs after the limit."""
import os, sys, io, contextlib, json, subprocess, time
from types import SimpleNamespace
sys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), "src")]
from functools import partial
from unittest.mock import patch
from tests import test_s9_claude_cloud_review_backup as t
from workro import cursor_cloud as cc, dispatch, slot_hold
PL = sys.argv[1] if len(sys.argv) > 1 else "cursor_cloud"
T0, EXP = 1700000000.0, 1700000030.0
real = cc.accept._invoke_runner

class Case(t.ClaudeCloudReviewDispatchAndCollectTests):
    def runTest(self): pass

def run(form):
    c = Case(); c.setUp()
    try:
        kw = dict(review_placement="cursor_cloud", review_lane="cursor-cloud", review_agent="cursor",
                  review_model=t._CURSOR_MODEL, review_family="cursor", review_account="acct-c1") if PL == "cursor_cloud" else {}
        led, _, _ = c._setup_claimed_routed_review(writer_worktree=c._make_clean_writer_checkout("writer"), **kw)
        try: _, disp, sub = c._dispatch_claude_review_via_cli(now=T0)
        except AssertionError: return "review never starts on this lane", None, None
        assert sub["expires_at"] == EXP
        with patch.dict(os.environ, {"GIT_COMMITTER_DATE": "1700000003 +0000", "GIT_AUTHOR_DATE": "1700000003 +0000"}):
            c._push_commit(sub["branch"], parent_ref=c.receipt_sha, files={sub["review_verdict_file"]:
                c._verdict_bytes("REJECT", sub["review_nonce"], c.receipt_sha, ["- broken"])})
        if form == "driver": return drive(c, led)
        def collect(now, lose=None):
            _, mono, slp = c._fake_clock(0.0)
            def git(fn, argv, **k):
                if lose and lose in argv: return None, "timeout"
                return real(fn, argv, **k)
            with patch.object(cc, "collect_cursor_cloud_review", partial(cc.collect_cursor_cloud_review, now=now, monotonic_fn=mono, sleep_fn=slp)), \
                 patch.object(cc.accept, "_invoke_runner", side_effect=git):
                return c.invoke("collect", "rev-1")[1][0].get("reason")
        got = []
        if form == "fetch fails once in time, resume after the limit": got.append(collect(T0 + 5, "--depth=2"))
        if form == "ls-remote unanswered until the limit": got.append(collect(T0, "ls-remote"))
        else: got.append(collect(EXP + 60))
        got.append(collect(EXP + 120))
        rows = [e.get("reason") for e in led.read_events() if e.get("node") == "rev-1" and e.get("type") == "receipt"]
        return got, rows, bool(rows) and rows[-1] in dispatch._REVIEW_DEAD_REASONS
    finally:
        c.tearDown()

def drive(c, led):
    """A resumed driver (real node_driver, real cli, real clock): the wait limit is over, the REJECT of T0+3 s is on its branch."""
    cmds = []
    def sh(cmd, env=None, timeout=None):
        cmds.append(cmd[3])
        if cmd[3] == "route":  # Stand-in for the capacity readings only: the next reviewer lane, recorded like route does.
            last = [e for e in led.read_events() if e.get("node") == "rev-1" and e.get("type") == "claim"][-1]
            d = {"lane": "claude-cloud", "placement": "claude_cloud", "agent": "claude", "model": t._MODEL, "effort": "high", "account": "acct-a1", "family": "anthropic"}
            led.append({"type": "route", "node": "rev-1", "attempt": last["attempt"], "fence": last["fence"], **d})
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"decision": d}), "")
        code, rows, err = c.invoke(*cmd[3:])
        if cmd[3] == "dispatch" and rows[0].get("dispatched"):
            sub = [e for e in led.read_events() if e.get("node") == "rev-1" and e.get("type") == "submit"][-1]
            c._push_commit(sub["branch"], parent_ref=c.receipt_sha, files={sub["review_verdict_file"]:
                c._verdict_bytes("APPROVE", sub["review_nonce"], c.receipt_sha)}, tag="second")
        return subprocess.CompletedProcess(cmd, code, json.dumps(rows[0]) if rows else "", err if isinstance(err, str) else "")
    def fail(reason, next_cmd=None, rc=1): raise RuntimeError(reason)
    def run_json(cmd, env, *a, **k):
        with patch.dict(os.environ, {x: v for x, v in (env or {}).items() if x == "WORKRO_NEXT_NODE"}): p = sh(cmd)
        return json.loads(p.stdout or "{}")
    base = ["workro", "--state-dir", c.state]
    a = SimpleNamespace(est_lines=None, retry_failed=False, timeout=60.0, poll_interval=1.0, implement_placement=None)
    run_dir = c.root / "run"; run_dir.mkdir()
    go = slot_hold.node_driver(a, led, str(c.config_dir), {}, base, [*base, "status"], ["resume"], run_dir, "orca", "impl-1", [None], {},
        run_dir / "review.json", 60, SimpleNamespace(review_deadline=None), None, False, batch_route_lock=None, review_time_left=lambda: None,
        fmt_cmd=lambda cmd, _c: " ".join(cmd), fail=fail, run_json=run_json, sh=sh, run_ok=fail, collect_local=fail, pinned_env=dict,
        publish_review=lambda: None, writer_revision=lambda: (c.base_sha, ""), clock=time.monotonic)
    try: end = "driver ends on " + str(go("rev-1", {"item_ref": "rev-1", "kind": "review", "repo": c.REPO, "data_level": "normal"}, lambda *_: "Review.\n"))
    except Exception as e: end = "driver stops: %r" % (e,)
    acc = c.invoke("accept", "rev-1")[1][0]
    rows = [e.get("reason") for e in led.read_events() if e.get("node") == "rev-1" and e.get("type") == "receipt"]
    return [end, "accepted=%s" % acc.get("accepted"), " ".join(cmds)], rows, rows[:1] == ["review_verdict_late"] and "next" in cmds

bad = 0
for form in ("first collect after the limit", "fetch fails once in time, resume after the limit", "ls-remote unanswered until the limit") + (("driver",) if PL == "cursor_cloud" else ()):
    with contextlib.redirect_stdout(io.StringIO()): got, rows, nxt = run(form)
    bad += bool(rows) and rows[0] in ("review_verdict_late", "review_verdict_missing")
    print(f"{PL} | {form}: collects={got} rows={rows} driver_takes_next_reviewer={nxt}")
sys.exit(0 if bad else 1)
