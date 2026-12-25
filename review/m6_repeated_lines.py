"""Usage, from the root of a checkout: PYTHONPATH=src python3 -B <this file> [cursor_cloud|claude_cloud]"""
import json, os, sys
from functools import partial
from unittest.mock import patch
sys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), "src")]
from tests import test_s9_claude_cloud_review_backup as t
from workro import accept_policy, cursor_cloud, dispatch
place = sys.argv[1] if len(sys.argv) > 1 else "cursor_cloud"
FINDINGS = []
for i in range(1, 4):
    FINDINGS += [f"{i}. src/app.py:{i}0 wrong result for input {i}", "   Invariant: correctness", "   ```",
                 "   if value is None:", "       return None", "   ```", f"   Reproducer: run({i})"]
T = t.ClaudeCloudReviewDispatchAndCollectTests
class C(T):
    def runTest(self):
        kw = {} if place == "claude_cloud" else dict(review_placement="cursor_cloud", review_lane="cursor-cloud", review_agent="cursor", review_model=t._CURSOR_MODEL, review_family="cursor", review_account="acct-c1")
        ledger, _, _ = self._setup_claimed_routed_review(writer_worktree=self._make_clean_writer_checkout("writer"), **kw)
        _, disp, sub = self._dispatch_claude_review_via_cli()
        if not disp.get("dispatched"):
            print("NOT REACHED: dispatch refused:", disp.get("reason")); self.code = 2; return
        self._push_commit(sub["branch"], parent_ref=self.receipt_sha, files={cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE: self._verdict_bytes("REJECT", sub["review_nonce"], self.receipt_sha, FINDINGS)})
        _, mono, slp = self._fake_clock(0.0)
        with patch.object(cursor_cloud, "collect_cursor_cloud_review", partial(cursor_cloud.collect_cursor_cloud_review, now=1700000010.0, monotonic_fn=mono, sleep_fn=slp)):
            row = self.invoke("collect", "rev-1")[1][0]
        rec = [e for e in ledger.read_events() if e.get("node") == "rev-1" and e.get("type") == "receipt"][-1]
        path, doc, err, detail = dispatch._read_verdict(str(self.state), os.path.join(os.path.realpath(self.state), rec["report_path"]))
        assert not err, (row, err, detail)
        text = dispatch.review_feedback(str(self.state), "rev-1", doc["verdict"])
        wsub = [e for e in ledger.read_events() if e.get("node") == "impl-1" and e["type"] == "submit"][-1]
        _, first = accept_policy.rework_revision(ledger, "impl-1", wsub, self.receipt_sha, self.writer_branch, [("rev-1", path, text)], False, state={}, state_path=self.root / "rs.json", family="openai")
        _, resumed = accept_policy.resume_rework_state(ledger, "impl-1", self.root / "none.json", False, state={}, state_path=self.root / "rs.json")
        n = lambda s: (s.count("Invariant: correctness"), s.count("return None"), s.count("Reproducer:"))
        print(f"{place}: (invariant, code, reproducer) report={n(text)} writer={n(first)} after resume={n(resumed)}")
        print("same text after resume:", first == resumed)
        if os.environ.get("SHOW"): print(first)
        self.code = 0 if n(text) == (3, 3, 3) and n(first) != (3, 3, 3) else 1
c = C(); c.code = 3
r = c.run()
for _, tb in r.failures + r.errors: print(tb)
sys.exit(c.code)
