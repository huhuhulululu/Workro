"""Run from the root of a checkout: PYTHONPATH=src python3 -B <this>. Exit 0 = wrong result shown.
MODE=claude runs the same reads for claude_cloud (works on main as well)."""
import io, os, subprocess, sys, unittest
from functools import partial
from unittest.mock import patch
sys.path.insert(0, os.getcwd()); sys.path.insert(0, os.path.join(os.getcwd(), "src"))
from tests import test_s9_claude_cloud_review_backup as s9, test_collect_retryable as cr
from workro import cursor_cloud as cc, dispatch as wd
from workro.ledger import Ledger
CLAUDE = os.environ.get("MODE") == "claude"
WRONG, OUT = [], []
class P(s9.ClaudeCloudReviewDispatchAndCollectTests):
    def case(self, name, op, nth, filtered, size=0, fault=(None, "timeout")):
        self.tearDown(); self.setUp()
        if filtered: self.git(self.bare_remote, "config", "uploadpack.allowFilter", "true")  # as real hosts do
        kw = {} if CLAUDE else dict(review_placement="cursor_cloud", review_lane="cursor-cloud", review_agent="cursor", review_model=s9._CURSOR_MODEL, review_family="cursor", review_account="acct-c1", writer_worktree=self._make_clean_writer_checkout("writer"))
        self._setup_claimed_routed_review(**kw)
        _, disp, sub = self._dispatch_claude_review_via_cli()
        assert disp["dispatched"], disp
        body = self._verdict_bytes("REJECT", sub["review_nonce"], self.receipt_sha, ["- broken"]) + b"x" * size
        self._push_commit(sub["branch"], parent_ref=self.receipt_sha, files={sub["review_verdict_file"]: body})
        _, mono, slp = self._fake_clock(0.0); real = cc.accept._invoke_runner; seen, hits, rcs = [], [], []
        def run(fn, argv, **k):
            if list(argv[-3:-1]) == ["cat-file", op]:
                seen.append(1)
                if len(seen) == nth: hits.append(1); return fault
            res = real(fn, argv, **k)
            if list(argv[-3:-1]) == ["cat-file", "-e"]: rcs.append(res[0].returncode if res[0] else None)
            return res
        before = self.ledger_bytes()
        with patch.object(cc, "collect_cursor_cloud_review", partial(cc.collect_cursor_cloud_review, now=1700000000.0, monotonic_fn=mono, sleep_fn=slp)), patch.object(cc.accept, "_invoke_runner", side_effect=run):
            r1 = self.invoke("collect", "rev-1")[1][0]; same = self.ledger_bytes() == before
            r2 = self.invoke("collect", "rev-1")[1][0]
        evs = Ledger(self.state).read_events(); lanes = wd.failed_lanes(evs, "rev-1", sub["attempt"], fence=sub.get("fence"))
        import inspect  # main has no placement argument in this fixture
        PL = {"placement": "claude_cloud" if CLAUDE else "cursor_cloud"} if "placement" in inspect.signature(cr.CollectRetryableTests.drive).parameters else {}
        d = cr.CollectRetryableTests(); d.setUp()
        d.fail = lambda *_a, **_k: (_ for _ in ()).throw(cr.Stopped("local reviewer is being collected"))
        try: d.drive(r1, cr.DONE, kind="review", **PL); end = "accepts verdict"
        except (cr.Stopped, Exception) as e: end = f"{type(e).__name__}: {str(e)[:60]}"
        drv = f"driver given that row: driver rounds={getattr(d, 'commands', []).count('next')}, {end}"
        d.doCleanups()
        lost = "review_rejected" not in (r1.get("reason"), r2.get("reason")) and not size
        OUT.append(f"{name}: faults={len(hits)} -e rcs={rcs} | 1st collect={r1['reason']}/{r1.get('detail')} ledger unchanged={same} | 2nd collect={r2['reason']} | failed_lanes={sorted(lanes)} | {drv} | REJECT lost={lost}")
        if lost and hits: WRONG.append(name)
    def runTest(self):
        self.case("one failed cat-file -t", "-t", 1, False)
        self.case("one failed cat-file -t, filtering host", "-t", 1, True)
        self.case("one failed cat-file -e after 2nd fetch, filtering host", "-e", 2, True)
        self.case("CONTROL one failed cat-file -s", "-s", 1, True)
        self.case("CONTROL no fault", "-t", 0, True)
        if os.environ.get("MORE"):
            self.case("CONTROL real oversize", "-t", 0, True, size=cc.REVIEW_VERDICT_MAX_BYTES + 5)
            self.case("first -e failed, no filter", "-e", 1, False)
            self.case("killed -t (rc -9)", "-t", 1, True, fault=(cc.accept.CommandResult(-9, "", ""), None))
            self.case("killed 2nd -e (rc -9)", "-e", 2, True, fault=(cc.accept.CommandResult(-9, "", ""), None))
res = unittest.TextTestRunner(stream=(s := io.StringIO())).run(P())
print("\n".join(OUT))
if not res.wasSuccessful(): print(s.getvalue()[-3000:]); sys.exit(2)
print("WRONG RESULT SHOWN: " + "; ".join(WRONG) if WRONG else "no wrong result")
sys.exit(0 if WRONG else 1)
