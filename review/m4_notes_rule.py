"""Usage, from the root of a checkout: PYTHONPATH=src python3 -B <this file> [cursor_cloud|claude_cloud]
Real review_revision -> real cli dispatch/collect. What the cloud reviewer of a go run is told, and what a preference-only REJECT does.
Exit 0: allowed files and the notes rule are missing. 1: present. 2: this lane takes no review."""
import json, os, sys, threading
from functools import partial
from pathlib import Path
from unittest.mock import patch
sys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), "src")]
from tests import test_s9_claude_cloud_review_backup as t, test_cursor_cloud as ct, test_cursor_refusal as rt
from workro import accept_policy, cursor_cloud, exec_local
place = sys.argv[1] if len(sys.argv) > 1 else "cursor_cloud"
NOTE = "Prefer a shorter name for run() in src/app.py"
class C(t.ClaudeCloudReviewDispatchAndCollectTests):
    def runTest(self):
        cursor = place == "cursor_cloud"
        if cursor:
            srv = rt._LoopbackServer(lambda raw, i: (200, {}, b'{"id":"bc_cur_001"}')); self.addCleanup(srv.close)
            script = ct.CursorCloudAdapterTests._make_real_cursor_dispatch_copy(self, srv.port, synth_key="synth-key-not-real", tag="c2")
            p = self.config_dir / "local-exec.json"; d = json.loads(p.read_text())
            d["cursor_cloud"].update(dispatch_script=str(script), environments={}); p.write_text(json.dumps(d))
        kw = dict(review_placement="cursor_cloud", review_lane="cursor-cloud", review_agent="cursor", review_model=t._CURSOR_MODEL, review_family="cursor", review_account="acct-c1") if cursor else {}
        ledger, _, _ = self._setup_claimed_routed_review(writer_worktree=self._make_clean_writer_checkout("writer"), **kw)
        run = Path(self.state).parent
        (run / "journal.json").write_text('{"goal_file": "goal.md"}'); (run / "goal.md").write_text("run() returns a number.\n")
        seen = {}
        def drive(review, handover, spec, routed):
            seen["local"], seen["cloud_spec"] = spec(1, "local"), spec(1, place)
            _, disp, sub = self._dispatch_claude_review_with_spec(seen["cloud_spec"], now=cursor_cloud.time.time())
            if not disp.get("dispatched"): print("NOT REACHED:", disp.get("reason")); self.code = 2; raise SystemExit
            seen["prompt"] = json.loads(srv.bodies[0])["prompt"]["text"] if cursor else json.loads(self.captured_spec.read_text())["goal"]
            self._push_commit(sub["branch"], parent_ref=self.receipt_sha, files={sub["review_verdict_file"]: self._verdict_bytes("REJECT", sub["review_nonce"], self.receipt_sha, ["1. " + NOTE])})
            seen["collect"] = self.invoke("collect", "rev-1")[1][0].get("reason")
        binding = (self.REPO, self.base_sha, self.receipt_sha)
        try:
            passed, rejected = accept_policy.review_revision(ledger, self.root / "rs.json", {}, "rev-1", binding, "target", writer=("impl-1", "small", "openai"), writer_worktree=None,
                handed_at="2026-12-25T00:00:00Z", data_level="normal", goal="Make run() return a number.", allowed_files=["src/app.py"], verify_commands=["true"], drive=drive, budget=lambda _: "x")
        except SystemExit: return
        out = "REWORK" if rejected else "PASSED"
        if rejected:  # The same finding in the local reviewer's form.
            f = Path(rejected[0][1]); doc = json.loads(f.read_text()); doc["verdict"] = json.dumps({"findings": [{"summary": NOTE}]}); f.write_text(json.dumps(doc))
            v, _, err, det = accept_policy.read_bound_review(ledger.state_dir, os.path.relpath(os.path.realpath(f), os.path.realpath(ledger.state_dir)), binding); local = v["verdict"] if v else f"{err}: {det}"
        has = lambda s: {"allowed file": "src/app.py" in s, "only shown violations block": "demonstrates a violation" in s, "preferences are notes": "Preferences, speculation" in s, "word BLOCK": "BLOCK" in s, "task": "Make run()" in s}
        if os.environ.get("SHOW"): print(seen["prompt"])
        print(place, "prompt:", has(seen["prompt"])); print("local prompt:", has(seen["local"]))
        print(f"preference-only finding: cloud REJECT -> {seen['collect']}, {out}; local notes-only -> {local if rejected else '-'}")
        h = has(seen["prompt"]); self.code = 0 if not h["preferences are notes"] and not h["allowed file"] else 1
c = C(); c.code = 3
r = c.run()
for _, tb in r.failures + r.errors: print(tb)
sys.exit(c.code)
