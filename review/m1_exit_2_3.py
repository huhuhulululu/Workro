"""Run from a checkout root: PYTHONPATH=src python3 -B <this file>. Exit 0 = wrong result shown.
The real vendor script stops before any request (low quota, unusable refs directory); what does a review dispatch record?"""
import json, os, sys, unittest
sys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), "src")]
from tests import test_s9_claude_cloud_review_backup as s9, test_cursor_cloud as ct, test_cursor_refusal as rt
from workro import cursor_cloud, dispatch as wd
wrong = []

class A1(s9.ClaudeCloudReviewDispatchAndCollectTests):
    def runTest(self):
        for case in ("low_quota", "bad_refs_dir"):
            self.tearDown(); self.setUp()
            srv = rt._LoopbackServer(lambda raw, i: (200, {}, b'{"id":"bc_1"}')); self.addCleanup(srv.close)
            script = ct.CursorCloudAdapterTests._make_real_cursor_dispatch_copy(self, srv.port, synth_key="synth-key-not-real", tag=case)
            root = script.parents[2]
            if case == "low_quota":
                (root / "scripts" / "fleet").mkdir()
                (root / "scripts" / "fleet" / "capacity.sh").write_text("echo low >&2\nexit 3\n")
            else:
                (root / "refs").rmdir(); (root / "refs").write_text("x")
            p = self.config_dir / "local-exec.json"; d = json.loads(p.read_text())
            d["cursor_cloud"].update(dispatch_script=str(script), environments={}); p.write_text(json.dumps(d))
            led, att, _ = self._setup_claimed_routed_review(
                review_placement="cursor_cloud", review_lane="cursor-cloud", review_agent="cursor",
                review_model=s9._CURSOR_MODEL, review_family="cursor", review_account="acct-c1",
                writer_worktree=self._make_clean_writer_checkout("writer"))
            self.spec_file.write_text("spec\n")
            run = lambda: self.invoke("dispatch", "rev-1", "--spec-file", str(self.spec_file))[1][0]
            first, again = run(), run()
            failed = sorted(wd.failed_lanes(led.read_events(), "rev-1", att))
            bad = first.get("status") == "unknown_submitted" and not srv.bodies and not failed
            wrong.append(bad)
            print(case, "WRONG" if bad else "ok/refused", "requests=%d" % len(srv.bodies), "status=%s" % first.get("status"),
                  "exit=%s" % first.get("exit_code"), "class=%s" % first.get("failure_class"), "failed_lanes=%s" % failed,
                  "reason=%s" % first.get("reason"), "| again: %s" % again.get("reason"))

res = unittest.TextTestRunner(stream=open(os.devnull, "w")).run(A1())
for _, tb in res.errors + res.failures: print(tb[-1500:])
sys.exit(0 if any(wrong) and res.wasSuccessful() else 1)
