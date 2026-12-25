"""Run from the root of a checkout: PYTHONPATH=src python3 -B <this>
Go review of a cursor_cloud lane through CLI dispatch + collect with the real start script and real git.
Exit 0: the sent prompt ranks the writer preamble first and nothing after it limits it, and a REJECT followed by a
second commit is lost as review_unparseable. claude_cloud is run with the same second commit for comparison."""
import json, sys
from functools import partial
from pathlib import Path
from unittest.mock import patch
sys.path[:0] = ["src", "."]
from tests import test_s9_claude_cloud_review_backup as T, test_cursor_cloud as C, test_cursor_refusal as R
from workro import accept_policy, cursor_cloud, dispatch
class X(T.ClaudeCloudReviewDispatchAndCollectTests):
    def runTest(self): pass
TASK = "Goal: fix app\nAllowed files: src/app.py\nVerify: python3 -m unittest tests.test_app\n"
def run(which, shape):
    x = X(); x.setUp(); srv = None
    try:
        kw = dict(review_placement="cursor_cloud", review_lane="cursor-cloud", review_agent="cursor", review_model=T._CURSOR_MODEL, review_family="cursor", review_account="acct-c1") if which == "cursor" else {}
        if which == "cursor":
            srv = R._LoopbackServer(lambda raw, i: (200, {}, b'{"id":"bc_cur_001"}'))
            script = C.CursorCloudAdapterTests._make_real_cursor_dispatch_copy(x, srv.port, synth_key="synth-key-not-real", tag="c3")
            p = x.config_dir / "local-exec.json"; d = json.loads(p.read_text()); d["cursor_cloud"].update(dispatch_script=str(script), environments={}); p.write_text(json.dumps(d))
        led, att, _ = x._setup_claimed_routed_review(writer_worktree=x._make_clean_writer_checkout("writer"), **kw)
        rd = Path(x.state).parent
        (rd / "journal.json").write_text(json.dumps({"goal_file": "goal.md"})); (rd / "goal.md").write_text("Fix the app.\n")
        spec = "Goal: Review\n" + TASK
        accept_policy.save_review_task_text(x.state, "rev-1", att, spec, TASK)
        x.spec_file.write_text(spec)
        _, rows, _ = x.invoke("dispatch", "rev-1", "--spec-file", str(x.spec_file)); disp = rows[0]
        if disp.get("status") != "submitted": return disp.get("reason"), None, None, None, ""
        sub = [e for e in led.read_events() if e.get("node") == "rev-1" and e.get("type") == "submit"][-1]
        prompt = json.loads(srv.bodies[0])["prompt"]["text"] if srv else ""
        verdict = {sub["review_verdict_file"]: x._verdict_bytes("REJECT", sub["review_nonce"], x.receipt_sha, ["- app is broken"])}
        push = lambda parent, files, tag: x._push_commit(sub["branch"], parent_ref=parent, files=files, tag=tag)
        if shape == "one_commit_both": push(x.receipt_sha, {**verdict, "CLOUD_ASK.md": b"?\n"}, "both")
        elif shape == "ask_only": push(x.receipt_sha, {"CLOUD_ASK.md": b"?\n"}, "ask")
        else:
            sha = push(x.receipt_sha, verdict, "v")
            if shape == "then_ask": push(sha, {"CLOUD_ASK.md": b"red command?\n"}, "a")
            if shape == "then_fix": push(sha, {"src/app.py": "fixed = 1\n"}, "f")
        _, mono, slp = x._fake_clock(0.0)
        with patch.object(cursor_cloud, "collect_cursor_cloud_review", partial(cursor_cloud.collect_cursor_cloud_review, now=sub["timestamp"] + 5, monotonic_fn=mono, sleep_fn=slp)):
            row = x.invoke("collect", "rev-1")[1][0]
        return row.get("reason"), row.get("detail"), bool(row.get("review_findings")), sorted(dispatch.failed_lanes(led.read_events(), "rev-1", att)), prompt
    finally:
        if srv: srv.close()
        x.doCleanups(); x.tearDown()
res = {}
for w, s in [("cursor", s) for s in ("alone", "then_ask", "then_fix", "one_commit_both", "ask_only")] + [("claude", "alone"), ("claude", "then_ask")]:
    res[w, s] = run(w, s); print(w, s, *res[w, s][:4])
t = res["cursor", "alone"][4]
if "-v" in sys.argv: print(t)
first = "优先于下文" in t[:60] and t.find("Requirements:") > 0
later = t[t.find("Requirements:"):]
unlimited = first and "Allowed files: src/app.py" in later and not any(k in later for k in ("CLOUD_ASK", "固定约束", "允许写入的文件"))
lost = res["cursor", "alone"][0] == "review_rejected" and res["cursor", "then_ask"][0] == "review_unparseable"
print(f"RESULT preamble first and never limited for a review: {unlimited}; REJECT lost after a second commit: {lost}")
sys.exit(0 if unlimited and lost else 1)
