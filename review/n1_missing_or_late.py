"""Run from the root of a checkout: PYTHONPATH=src python3 -B <this file>. Real clock, CLI dispatch + CLI collect."""
import json, os, sys, time, unittest
from unittest.mock import patch
sys.path[:0] = [os.path.join(os.getcwd(), "src"), os.getcwd()]
from tests import test_s9_claude_cloud_review_backup as s9
from workro import cursor_cloud, dispatch

WAIT, seen = 3.0, {}
CUR = dict(review_placement="cursor_cloud", review_lane="cursor-cloud", review_agent="cursor",
           review_model=s9._CURSOR_MODEL, review_family="cursor", review_account="acct-c1")

class T(s9.ClaudeCloudReviewDispatchAndCollectTests):
    def case(self, label, kw, start_commit, equal_clock=False):
        self.tearDown(); self.setUp()
        path = self.config_dir / "local-exec.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        for key in ("cursor_cloud", "claude_cloud"):
            doc[key].update(wait_timeout_s=WAIT, poll_s=1.0)
            if "deadline_s" in doc[key]: doc[key]["deadline_s"] = WAIT
        path.write_text(json.dumps(doc), encoding="utf-8")
        self._setup_claimed_routed_review(writer_worktree=self._make_clean_writer_checkout("writer"), **kw)
        now = time.time()
        try: _, disp, sub = self._dispatch_claude_review_via_cli(now=now)
        except AssertionError:  # The dispatch refused before the cloud call (main).
            seen[label] = "dispatch refused before any start"; return
        if not disp.get("dispatched"):
            seen[label] = "not dispatched: %s" % disp.get("reason"); return
        if start_commit: self.git(self.bare_remote, "update-ref", "refs/heads/" + sub["branch"], self.receipt_sha)
        real = cursor_cloud.collect_cursor_cloud_review
        box, mono, slp = self._fake_clock(0.0)
        fn = (lambda *a, **k: real(*a, now=now, monotonic_fn=mono, sleep_fn=slp, **k)) if equal_clock else real
        t0 = time.time()
        with patch.object(cursor_cloud, "collect_cursor_cloud_review", fn): row = self.invoke("collect", "rev-1")[1][0]
        seen[label] = "%s (waited %.1fs, dead-review reason=%s)" % (row["reason"], time.time() - t0, row["reason"] in dispatch._REVIEW_DEAD_REASONS)

    def runTest(self):
        self.case("cursor start-only, real clock", CUR, True)
        self.case("cursor start-only, collect clock frozen at the submit time", CUR, True, True)
        self.case("claude no branch, real clock", {}, False)

res = unittest.TextTestRunner(stream=sys.stderr).run(T())
for k, v in seen.items(): print(k, "->", v)
sys.exit(0 if res.wasSuccessful() and seen["cursor start-only, real clock"].startswith("review_verdict_late") else 1)
