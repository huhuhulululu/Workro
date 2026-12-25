"""Run from a checkout root: PYTHONPATH=src python3 -B c1.py [cursor|claude].
The real accept_policy.review_revision (as bin/workro-run calls it, no go journal) drives a cloud review through the
real CLI dispatch + collect. Only the vendor is a stand-in. Exit 0 when the reviewer's prompt lacks the task text and
its APPROVE still passes review_revision and accept."""
import json, sys
from pathlib import Path
from unittest.mock import patch
sys.path[:0] = ["src", "."]
from tests import test_s9_claude_cloud_review_backup as T, test_cursor_cloud as C, test_cursor_refusal as R
from workro import accept_policy, cursor_cloud
from workro.ledger import Ledger
KIND = sys.argv[1] if len(sys.argv) > 1 else "cursor"
TASK = "TASKTEXT: run() must return 3."  # The writer branch of the fixture returns 42.
class X(T.ClaudeCloudReviewDispatchAndCollectTests):
    def runTest(self): pass
def case(go_run):
    x = X(); x.setUp()
    srv = R._LoopbackServer(lambda raw, i: (200, {}, b'{"id":"bc_cur_001"}'))
    try:
        cur = KIND == "cursor"
        if cur:
            script = C.CursorCloudAdapterTests._make_real_cursor_dispatch_copy(x, srv.port, synth_key="synth-key-not-real", tag="c")
            p = x.config_dir / "local-exec.json"; d = json.loads(p.read_text())
            d["cursor_cloud"].update(dispatch_script=str(script), environments={}); p.write_text(json.dumps(d))
        kw = dict(review_placement="cursor_cloud", review_lane="cursor-cloud", review_agent="cursor", review_model=T._CURSOR_MODEL, review_family="cursor", review_account="acct-c1") if cur else {}
        x._setup_claimed_routed_review(writer_worktree=x._make_clean_writer_checkout("writer"), **kw)
        if go_run:
            sd = Path(x.state).parent
            (sd / "goal.md").write_text("GOAL\n"); (sd / "journal.json").write_text(json.dumps({"goal_file": "goal.md"}))
        seen = {}
        def drive(review, handover, spec, routed):
            text = spec(1, KIND + "_cloud"); seen["local"] = TASK in spec(1, "local"); spec(1, KIND + "_cloud")
            x.spec_file.write_text(text, encoding="utf-8")
            code, rows, _ = x.invoke("dispatch", review, "--spec-file", str(x.spec_file)); seen["dispatch"] = rows[0]
            if rows[0].get("status") != "submitted": raise accept_policy.ReviewRejected("not started")
            seen["prompt"] = json.loads(srv.bodies[0])["prompt"]["text"] if cur else json.loads(x.captured_spec.read_text())["goal"]
            sub = [e for e in Ledger(x.state).read_events() if e.get("node") == review and e.get("type") == "submit"][-1]
            x._push_commit(sub["branch"], parent_ref=x.receipt_sha, files={sub["review_verdict_file"]: x._verdict_bytes("APPROVE", sub["review_nonce"], x.receipt_sha)})
            seen["collect"] = x.invoke("collect", review)[1][0]
        state = {}
        try:
            reviews, rejected = accept_policy.review_revision(
                Ledger(x.state), x.root / "review-state.json", state, "rev-1", (x.REPO, x.base_sha, x.receipt_sha), "the change",
                writer=("impl-1", "small", "openai"), writer_worktree=None, handed_at="2026-12-25T00:00:00Z", data_level="normal",
                goal=TASK, allowed_files=["src/app.py"], verify_commands=["true"], drive=drive, budget=lambda pl: "30 min")
        except accept_policy.ReviewRejected as exc:
            print(f"{KIND} go_run={go_run}: stopped: {exc}; dispatch={seen['dispatch'].get('reason')}"); return False
        acc = x.invoke("accept", "rev-1")[1][0].get("accepted")
        has = TASK in seen["prompt"]
        print(f"{KIND} go_run={go_run}: task in local spec={seen['local']}, task in vendor prompt={has}, collect={seen['collect'].get('outcome')}, "
              f"review_revision passed={bool(reviews) and not rejected}, accepted={acc}")
        return not has and seen["local"] and bool(reviews) and not rejected and acc is True
    finally: srv.close(); x.doCleanups(); x.tearDown()
plain, go = case(False), case(True)
sys.exit(0 if plain and not go else 1)
