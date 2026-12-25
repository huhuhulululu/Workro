"""Run from a checkout root: PYTHONPATH=src python3 -B a7.py [claude_cloud]. Exit 0 = REJECT lost."""
import os, sys
from functools import partial
from unittest.mock import patch
sys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), "src")]
from tests import test_s9_claude_cloud_review_backup as s9
from workro import cursor_cloud as cc, dispatch
from workro.accept_policy import MALFORMED_VERDICT
PL = sys.argv[1] if len(sys.argv) > 1 else "cursor_cloud"
lost = []
class T(s9.ClaudeCloudReviewDispatchAndCollectTests):
    def runTest(self):
        for case in ("first_fetch", "second_fetch_of_read", "materialize_fetch"):
            self.tearDown(); self.setUp()
            kw = dict(review_placement="cursor_cloud", review_lane="cursor-cloud", review_agent="cursor", review_model=s9._CURSOR_MODEL,
                      review_family="cursor", review_account="acct-c1") if PL == "cursor_cloud" else {}
            self._setup_claimed_routed_review(writer_worktree=self._make_clean_writer_checkout("writer"), **kw)
            _, disp, sub = self._dispatch_claude_review_via_cli()
            if not disp.get("dispatched"):
                print(PL, case, "not dispatched:", disp.get("reason")); continue
            br, vf = sub["branch"], sub.get("review_verdict_file") or cc.DEFAULT_REVIEW_VERDICT_FILE
            files = lambda t: {vf: self._verdict_bytes("REJECT", sub["review_nonce"], self.receipt_sha, ["- broken " + t])}
            self._push_commit(br, parent_ref=self.receipt_sha, files=files("one"), tag="one")
            amended = self._push_commit("tmp-amended", parent_ref=self.receipt_sha, files=files("one, amended"), tag="two")
            real, moved = cc.accept._invoke_runner, []
            def hit(argv):
                if "fetch" not in argv: return False
                d2, d1 = "--depth=2" in argv, "--depth=1" in argv
                return {"first_fetch": d2, "second_fetch_of_read": d1, "materialize_fetch": not d1 and not d2}[case]
            def run(fn, argv, **k):
                if case == "second_fetch_of_read" and argv[-3:-1] == ["cat-file", "-e"] and not moved:
                    return None, "timeout"   # stand-in for a remote that honours blob:none
                if hit(argv) and not moved:   # the reviewer force-pushes its amended verdict now
                    self.git(self.bare_remote, "update-ref", "refs/heads/" + br, amended); moved.append(1)
                return real(fn, argv, **k)
            _, mono, slp = self._fake_clock(0.0)
            coll = partial(cc.collect_cursor_cloud_review, now=1700000000.0, monotonic_fn=mono, sleep_fn=slp)
            with patch.object(cc, "collect_cursor_cloud_review", coll), patch.object(cc.accept, "_invoke_runner", side_effect=run):
                before = self.ledger_bytes()
                a = self.invoke("collect", "rev-1")[1][0]; wrote = self.ledger_bytes() != before
                b = self.invoke("collect", "rev-1")[1][0]
            r = a["reason"]
            print(f"{PL} {case}: moved={len(moved)} 1st={r}/{a['status']} row={wrote} dead={r in dispatch._REVIEW_DEAD_REASONS} malformed={r in MALFORMED_VERDICT}; 2nd={b['reason']}")
            lost.append(bool(moved) and wrote and b["reason"] != "review_rejected" and r != "review_rejected")
t = T(); t.setUp()
try: t.runTest()
finally: t.tearDown(); t.doCleanups()
print("WRONG: a readable REJECT was lost" if any(lost) else "OK: not lost"); sys.exit(0 if any(lost) else 1)
