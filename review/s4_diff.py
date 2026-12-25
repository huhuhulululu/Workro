"""One failed local git diff after a pushed Cursor REJECT was read. Exit 0 = wrong result shown, 1 = not shown."""
import json, os, sys, unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
sys.path[:0] = [os.path.join(os.getcwd(), "src"), os.getcwd()]
from tests import test_s9_claude_cloud_review_backup as s9
from workro import accept_policy, cursor_cloud, exec_local, slot_hold
from workro.accept_policy import MALFORMED_VERDICT
from workro.ledger import Ledger
PLACEMENT = sys.argv.pop(1) if len(sys.argv) > 1 else "cursor_cloud"
RES = {}

class Stopped(Exception): pass

class A5(s9.ClaudeCloudReviewDispatchAndCollectTests):
    def one(self, which):
        kw = dict(review_placement="cursor_cloud", review_lane="cursor-cloud", review_agent="cursor", review_model=s9._CURSOR_MODEL,
                  review_family="cursor", review_account="acct-c1") if PLACEMENT == "cursor_cloud" else {}
        led, _, _ = self._setup_claimed_routed_review(writer_worktree=self._make_clean_writer_checkout("writer"), **kw)
        _, disp, sub = self._dispatch_claude_review_via_cli()
        if not sub:
            print(which, "review does not start:", disp.get("reason")); return
        self._push_commit(sub["branch"], parent_ref=self.receipt_sha, files={sub["review_verdict_file"]:
                          self._verdict_bytes("REJECT", sub["review_nonce"], self.receipt_sha, ["- broken"])})
        real, hits = cursor_cloud.accept._invoke_runner, []
        def run(fn, argv, **k):
            hit = ("diff" in argv) if which == "patch" else ("diff-tree" in argv and "--no-abbrev" in argv)  # the two reads of compute_diff_sha256
            if which != "none" and hit and not hits:
                hits.append(1); return None, "timeout"
            return real(fn, argv, **k)
        _, mono, slp = self._fake_clock(0.0)
        collect = partial(cursor_cloud.collect_cursor_cloud_review, now=1700000000.0, monotonic_fn=mono, sleep_fn=slp)
        # accept_fs calls the runner itself, so stand in where the module looks it up.
        from workro import accept_fs
        with patch.object(cursor_cloud, "collect_cursor_cloud_review", collect), patch.object(accept_fs, "_invoke_runner", side_effect=run), \
             patch.object(cursor_cloud.accept, "_invoke_runner", side_effect=run):
            before = self.ledger_bytes()
            a = self.invoke("collect", "rev-1")[1][0]; same = before == self.ledger_bytes()
            b = self.invoke("collect", "rev-1")[1][0]
        print(f"{PLACEMENT}/{which}: hits={len(hits)} collect1={a['reason']} ledger_unchanged={same} collect2={b['reason']}")
        RES[which] = (a["reason"], b["reason"])
        if a["reason"] not in MALFORMED_VERDICT: return
        self.follow(led, sub)

    def follow(self, led, sub):
        """The run's own review loop and driver on this ledger; the second reviewer approves."""
        started = []
        base = ["workro", "--state-dir", self.state]
        def fail(reason, *_): raise Stopped(reason)
        opts = SimpleNamespace(est_lines=None, retry_failed=False, timeout=60.0, poll_interval=1.0, implement_placement=None)
        rd = self.root / "run"; rd.mkdir()
        real_drive = slot_hold.node_driver(opts, led, str(self.config_dir), {}, base, base, base, rd, "orca", "impl-1", [None], {}, rd / "r.json",
            60, SimpleNamespace(review_deadline=None, hook=None), None, False, batch_route_lock=None, review_time_left=lambda: None,
            fmt_cmd=lambda *_: "", fail=fail, run_json=None, sh=None, run_ok=None, collect_local=None, pinned_env=dict,
            publish_review=lambda: None, writer_revision=lambda: (self.receipt_sha, ""), clock=lambda: 0.0)
        def drive(review, ho, spec, on_routed=None):
            if review == "rev-1": return real_drive(review, ho, spec, on_routed)
            started.append(review)
            p = Path(exec_local.verdict_path_for(self.state, review, review, 1)); p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"repo": self.REPO, "base": self.base_sha, "tip": self.receipt_sha, "diff_sha256": "d" * 64, "verdict": "approve"}))
            for ev in ({"type": "submit", "status": "submitted", "state": "submitted"},
                       {"type": "receipt", "status": "completed", "state": "completed", "exit_code": 0, "report_path": os.path.relpath(p, self.state)}):
                led.append({**ev, "node": review, "node_type": "review", "attempt": 1, "fence": 1, "timestamp": 1700000010.0})
        state = {"reviewing": True}
        go = lambda: accept_policy.review_revision(led, rd / "r.json", state, "rev-1", (self.REPO, self.base_sha, self.receipt_sha), "target",
            writer=("impl-1", "small", "openai"), writer_worktree=None, handed_at="2026-12-14T10:00:00Z", data_level="normal", goal="goal",
            allowed_files=["src/app.py"], verify_commands=["true"], drive=drive, budget=lambda _p: "300s", now=1700000020.0)
        go(); slot = state.get("retry_slot"); passed, rejected = go()
        RES["loop"] = ([r for r, _ in passed], rejected)
        print(f"  review loop: retry_slot={slot} second reviewer started={started} passed={RES['loop'][0]} rejected={rejected}")

    def runTest(self):
        for which in ("none", "listing", "patch"):
            self.tearDown(); self.setUp(); self.one(which)

r = unittest.TextTestRunner(verbosity=0).run(A5())
bad = r.wasSuccessful() and RES.get("none", ("",))[0] == "review_rejected" and any(RES.get(w) == ("invalid_review_verdict", "already_collected") for w in ("listing", "patch"))
print("WRONG RESULT SHOWN: a pushed REJECT was lost" if bad else "not shown")
sys.exit(0 if bad else 1)
