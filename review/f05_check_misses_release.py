"""`workro go --sweep --check` promises exit 0 when a scan has something to do, exit 3 when not.
Compare its answer with what the scan then does for a stopped run whose finished reviewer still holds its seat.
Usage: python f05_check_misses_release.py [checkout]. Exit 1 = wrong answer shown, 0 = right."""
import os, sys, time
from pathlib import Path
from unittest import mock

root = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]).resolve()
sys.dont_write_bytecode = True
sys.path[:0] = [str(root / "src"), str(root)]
os.environ["PYTHONPATH"] = str(root / "src")
from tests import test_go_scan as g

case = g.StoppedReviewTests("setUp")
wrong = False
try:
    case.setUp()
    (case.directory / "stop").unlink()          # The run is not stopped by a person.
    # A real claim of a local review, where the test helpers of the checkout have it.
    fence = case.claim_review() if hasattr(case, "claim_review") else 1
    if fence == 1 and not case.case.ledger.exists():
        case.row()
    case.row("receipt", fence=fence, status="completed", state="completed", exit_code=0)
    case.row("worker_release", fence=fence, status="release_failed", state="release_failed")
    case.row("unknown_submitted", fence=fence)

    def refuse():
        case.case.save(status="refused", reason=f"review {case.NODE} did not complete cleanly in ledger")
        for path in (case.case.journal, case.case.ledger):
            os.utime(path, (time.time() - 400,) * 2)

    def check():
        return case.command("go", "--sweep", "--check")[:2]

    refuse()
    # First scan: no release can start (the older version never starts one), so the person gets the notice.
    case.launch.side_effect = FileNotFoundError("workro")
    case.scan()
    case.launch.side_effect = None
    print("first scan: notices sent", case.send.call_count, "- marker", (case.directory / "sweep-notified").exists())
    case.launch.reset_mock(); case.send.reset_mock()
    code, due = check()
    case.scan()
    started = [call.args[0][3:6] for call in case.launch.call_args_list]
    print(f"check: exit {code} {due}; the scan right after it started: {started or 'nothing'}")
    wrong = code == 3 and bool(started)
    if started:
        cmd, env = case.launch.call_args.args[0][1:], case.launch.call_args.kwargs["env"]
        replies = [case.show(state="stopped", liveness="exited"), *g.clean_stop_responses(case.WORKER)]

        def orca(argv, **kwargs):
            rc, doc = replies.pop(0)
            return g.exec_local.CommandResult(rc, g.json.dumps(doc), "")

        with mock.patch.dict(os.environ, env, clear=True), g.contextlib.redirect_stdout(g.io.StringIO()):
            rc = g.cli.main(cmd, runner=orca)
        refuse()
        print(f"that release ended with {rc}; now check: {check()}")
finally:
    case.doCleanups()
print("WRONG: check said nothing to do, but the scan had work" if wrong else "RIGHT: check and scan agree")
sys.exit(wrong)
