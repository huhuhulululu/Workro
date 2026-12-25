"""Run from a checkout root: PYTHONPATH=src python3 -B b3.py [claude_cloud]. Exit 0 = findings lost without a mark."""
import os, sys
from functools import partial
from unittest.mock import patch
sys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), "src")]
from tests import test_s9_claude_cloud_review_backup as s9
from workro import accept, cursor_cloud as cc, dispatch
from workro.ledger import Ledger
PL = sys.argv[1] if len(sys.argv) > 1 else "cursor_cloud"
A = [l for i in range(1, 16) for l in (f"BLOCK {i}: src/app.py:{i} returns a stale value", "  Rule: a retry must not lose the row.",
     "  ```", f"  run(attempt={i})", "  ```", f"  Fix {i}: read the row again under the lock.")]
B = ["BLOCK: src/app.py:2 run() returns 42 before the row is written. " + "When the process stops between the two calls the row is lost and the next start does the work twice. " * 4
     + "Reproducer: kill it after the first call. Fix: write the row first. END"]
C = ["BLOCK: src/app.py:2 run() returns 42 before the row is written. Fix: write the row first. END"]   # control
lost = []
class T(s9.ClaudeCloudReviewDispatchAndCollectTests):
    def runTest(self):
        for case, body, marks in (("control", C, ["END"]), ("A 90 lines", A, [f"Fix {i}:" for i in range(1, 16)]), ("B one long line", B, ["Reproducer:", "Fix:", "END"])):
            self.tearDown(); self.setUp()
            kw = dict(review_placement="cursor_cloud", review_lane="cursor-cloud", review_agent="cursor", review_model=s9._CURSOR_MODEL,
                      review_family="cursor", review_account="acct-c1") if PL == "cursor_cloud" else {}
            self._setup_claimed_routed_review(writer_worktree=self._make_clean_writer_checkout("writer"), **kw)
            try: _, disp, sub = self._dispatch_claude_review_via_cli()
            except AssertionError: print(PL, case, 'review never reaches this lane'); continue
            if not disp.get("dispatched"): print(PL, case, "not dispatched:", disp.get("reason")); continue
            raw = self._verdict_bytes("REJECT", sub["review_nonce"], self.receipt_sha, body)
            self._push_commit(sub["branch"], parent_ref=self.receipt_sha, files={sub.get("review_verdict_file") or cc.DEFAULT_REVIEW_VERDICT_FILE: raw})
            with patch.object(cc, "collect_cursor_cloud_review", partial(cc.collect_cursor_cloud_review, now=1700000001.0)):
                row = self.invoke("collect", "rev-1")[1][0]
            h = Ledger(self.state); passing, rejected = [], []
            dispatch.collect_driver_review(h, "rev-1", dispatch.latest_node, self.REPO, self.base_sha, self.receipt_sha, passing, rejected)
            _, path, feedback = rejected[0]          # what bin/workro-run hands to rework_revision
            impl, _, _ = dispatch.latest_node(h.read_events(), "impl-1")
            dispatch.reject_for_rework(h, "impl-1", impl, self.receipt_sha, path, "rev-1")
            rej = dispatch.last_rework(h.read_events(), "impl-1")
            _, text = dispatch.resume_rework(h.state_dir, rej)      # the writer's rework text
            gone = [m for m in marks if m not in text or m not in feedback]
            print(f"{PL} {case}: collect={row['reason']} pushed={len(raw)}B writer_text={len(text.encode())}B missing {len(gone)}/{len(marks)} {gone} tail={text[-32:]!r}")
            if case != "control": lost.append(bool(gone))
t = T(); t.setUp()
try: t.runTest()
finally: t.tearDown(); t.doCleanups()
print("WRONG: writer gets a cut REJECT with no mark" if any(lost) else "OK: whole REJECT reaches the writer"); sys.exit(0 if any(lost) else 1)
