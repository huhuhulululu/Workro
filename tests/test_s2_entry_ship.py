import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from tests.test_batch_proof import BATCH, BatchWorld
from workro import cli, entry, entry_ship, entry_wait, notify, ship
from workro.accept_policy import HIGH_RISK_REVIEW_ROLES
from workro.deploy_hosts import checked_answer
from workro.ledger import Ledger

REPO, BASE, HEAD, MERGE, LAST = entry.GO_REPOS[0], "b" * 40, "c" * 40, "d" * 40, "e" * 40
BUSY, BUSY_REASON = "workro-ship: ship_busy\n", "ship_refused: workro-ship: ship_busy"
UNKNOWN = "workro-ship: merge_unknown\n"
MOVED, MOVED_REASON = "workro-ship: main_moved\n", "ship_refused: workro-ship: main_moved"
READ_FAILED = ("changed_files_incomplete", "api_failed", "signature_request_unverified")


def pull(merge=None, *, head=HEAD, closed=False):
    return {"head": {"sha": head}, "state": "closed" if closed or merge else "open",
            "merged": bool(merge), "merge_commit_sha": merge}


class EntryShipTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run_dir = Path(os.path.realpath(temp.name))
        config = patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.run_dir / "config"),
                                           "HOME": str(self.run_dir / "home")})
        config.start()
        self.addCleanup(config.stop)
        self.engine = self.run_dir / "engine"
        self.ledger = Ledger(str(self.engine))
        spec = self.run_dir / "spec.json"
        spec.write_text(json.dumps({"allowed_files": ["src/a", "src/b"]}), encoding="utf-8")
        self.child = dict(task="a", child_run="c1", spec=str(spec), pr=7, base_sha=BASE, head=HEAD, risk="normal")
        self.journal = dict(repo=REPO, state_dir=str(self.engine), children=[self.child], deferred=[],
                            merges={}, hosts=[], origin=None)
        self.deps = Mock()
        self.deps.pull.return_value = pull()
        self.deps.landing.return_value = None
        self.deps.request_signature.return_value = {"state": "signed"}
        self.deps.ship.return_value = (0, "")
        self.deps.deploy.return_value = "ok"
        self.deps.resume_command.return_value = "workro resume --run r1"
        self.deps.deploy_command.side_effect = lambda commit: f"deploy {commit}"
        self.deps.notify.side_effect = lambda directory, fields, *_: notify.write_report(directory, fields)

    def review(self, node="c1-rev", *, repo=REPO, head=HEAD, attempt=1, accepted=True):
        path = f"{node}-{attempt}.json"
        (self.engine / path).write_text("{}", encoding="utf-8")
        row = dict(node=node, node_type="review", repo=repo, attempt=attempt, fence=attempt)
        self.ledger.append_many([dict(row, type="submit", status="submitted"),
                                 dict(row, type="receipt", status="completed", exit_code=0, report_path=path)])
        if accepted:
            self.ledger.append(dict(row, type="accept", status="accepted", commit=BASE, sha=head))
        return path

    def phase(self, status, reason, **kwargs):
        count = self.deps.notify.call_count
        deferred = list(self.journal["deferred"])
        result = entry_ship.run(self.run_dir, self.journal, deps=self.deps, **kwargs)
        self.assertEqual(set(result), {"phase", "status", "reason", "next_command", "updates"})
        self.assertEqual((result["phase"], result["status"], result["reason"]), ("ship", status, reason))
        self.assertEqual(set(result["updates"]), {"merges", "hosts"})
        self.assertEqual(self.deps.notify.call_count, count + 1)
        directory, fields, origin, kind = self.deps.notify.call_args.args
        self.assertEqual((directory, origin, kind, fields["reason"]), (self.run_dir, None, "status", reason))
        self.assertEqual(fields["state"], "succeeded" if status == "done" else status)
        self.assertEqual(self.journal["deferred"], deferred)
        return result

    def test_signature_resume_exact_args_and_merge_recovery(self):
        self.deps.request_signature.side_effect = [{"state": "awaiting_signature"}, {"state": "signed"}]
        self.assertEqual(self.phase("waiting", "awaiting_signature", wait_seconds=0)["next_command"], "workro resume --run r1")
        self.deps.ship.assert_not_called()
        self.review(accepted=False)
        verdict = self.review(attempt=2)
        self.deps.pull.side_effect = [pull(), InterruptedError(), pull(MERGE)]
        with self.assertRaises(InterruptedError):  # Process lost after ship merged, before the phase could return.
            entry_ship.run(self.run_dir, self.journal, deps=self.deps)
        result = self.phase("done", "ok")
        self.assertEqual(result["updates"]["merges"], {"7": MERGE})
        self.deps.ship.assert_called_once_with(["--repo", REPO, "--pr", "7", "--head", HEAD,
            "--base-sha", BASE, "--risk", "normal", "--engine-state-dir", str(self.engine),
            "--allowed-file", "src/a", "--allowed-file", "src/b", "--verdict", verdict])
        self.assertEqual(self.deps.request_signature.call_args_list, [call(REPO, 7, HEAD, "normal")] * 2)
        self.deps.deploy.assert_called_once()

    def test_ship_failure_reconciles_remote_result(self):
        self.review()
        self.deps.ship.return_value = (1, "notice\nworkro-ship: required_check_failed\n")
        self.deps.pull.side_effect = [pull(), pull(), pull(), pull(MERGE)]
        self.phase("refused", "ship_refused: workro-ship: required_check_failed")
        self.assertIn("workro-ship: required_check_failed", (self.run_dir / "report.md").read_text())
        self.deps.deploy.assert_not_called()
        result = self.phase("refused", "ship_refused: workro-ship: required_check_failed")  # Merged, but not confirmed.
        self.assertEqual(result["updates"]["merges"], {})
        self.assertEqual(self.deps.ship.call_count, 3)
        self.deps.deploy.assert_not_called()

    def test_closed_and_moved_pr(self):
        self.journal["merges"] = {"7": MERGE}
        for pr, reason in [(pull(closed=True), "pr_not_open"), (pull(MERGE, head=LAST), "head_moved")]:
            self.deps.pull.return_value = pr
            self.phase("refused", reason)
        self.deps.request_signature.assert_not_called()
        self.deps.ship.assert_not_called()
        self.deps.deploy.assert_not_called()

    def test_signature_refusals(self):
        for state in ("rejected", "invalid_signature", "head_moved", "pr_not_open"):
            self.deps.request_signature.return_value = {"state": state}
            self.phase("refused", state)
        self.deps.ship.assert_not_called()
        self.deps.deploy.assert_not_called()

    def test_review_selection(self):
        self.child["risk"] = "high"
        self.review("c2-rev")
        self.review("c1-rev-verdict-retry", repo="org/other")
        self.review("c1-rev-attempt-3", head=LAST)
        self.review()
        self.review(attempt=2, accepted=False)
        for role in HIGH_RISK_REVIEW_ROLES[:2]:
            self.review(f"c1-rev-{role}")
        self.phase("refused", "missing_verdict_file")
        self.deps.ship.assert_not_called()

    def test_second_child_controls_deployment(self):
        self.journal["children"].append(dict(self.child, child_run="c2", task="b", pr=8))
        self.review("c2-rev")
        self.deps.pull.side_effect = [pull(MERGE), pull(), pull(MERGE), pull(), pull(), pull(MERGE), pull(LAST)]
        self.deps.request_signature.side_effect = [{"state": "awaiting_signature"}, {"state": "signed"}]
        self.assertEqual(self.phase("waiting", "awaiting_signature", wait_seconds=0)["updates"]["merges"], {"7": MERGE})
        self.assertEqual(self.phase("refused", "missing_merge")["updates"]["merges"], {"7": MERGE})
        self.deps.deploy.assert_not_called()
        self.assertEqual(self.phase("done", "ok")["updates"]["merges"], {"7": MERGE, "8": LAST})
        self.assertEqual(self.deps.deploy.call_args.args[:2], (REPO, LAST))

    def test_deploy_results_and_notify_failure(self):
        self.deps.pull.return_value = pull(MERGE)
        self.deps.deploy.return_value = "stops_at_merge"
        self.assertEqual(self.phase("waiting", "deploy_by_hand")["next_command"], f"deploy {MERGE}")
        answer = checked_answer(MERGE, 1, "")

        def refuse(repo, commit, record):
            record("target", answer)
            return answer["reason"]

        self.deps.deploy.side_effect = refuse
        self.assertEqual(self.phase("refused", "host_unconfirmed")["updates"]["hosts"], [dict(name="target", **answer)])
        self.assertIn("release_hash=unknown", (self.run_dir / "report.md").read_text())
        success = dict(answer, ok=True, reason="ok", drift=False, pointer=MERGE,
                       start_check_enforced=True, release_sha256="a" * 64)

        def deploy(repo, commit, record):
            record("target", success)
            return "ok"

        self.deps.deploy.side_effect = deploy
        self.deps.notify.side_effect = RuntimeError("notify down")
        self.phase("done", "ok")
        count = self.deps.deploy.call_count
        self.assertEqual(self.phase("done", "ok")["updates"]["hosts"], [dict(name="target", **success)])
        self.assertEqual(self.deps.deploy.call_count, count)

    def test_interrupted_deployment_runs_again_on_resume(self):
        self.deps.pull.return_value = pull(MERGE)
        receipt = self.run_dir / f"deploy-{MERGE}.json"
        success = dict(checked_answer(MERGE, 1, ""), ok=True, reason="ok", drift=False, pointer=MERGE,
                       start_check_enforced=True, release_sha256="a" * 64)
        both = [dict(name=name, **success) for name in ("first", "second")]

        def deploy(repo, commit, record):
            record("first", success)
            if self.deps.deploy.call_count == 1:
                raise interruption
            record("second", success)
            return "ok"

        for interruption in (KeyboardInterrupt(), OSError("reply lost")):
            with self.subTest(interruption=interruption):
                receipt.unlink(missing_ok=True)
                self.deps.deploy.reset_mock()
                self.deps.deploy.side_effect = deploy
                if isinstance(interruption, OSError):
                    self.phase("refused", "deploy_unconfirmed")
                else:
                    with self.assertRaises(KeyboardInterrupt):
                        entry_ship.run(self.run_dir, self.journal, deps=self.deps)
                self.assertEqual(receipt.read_bytes(), b"")
                for _ in range(2):  # The second resume deploys nothing.
                    self.assertEqual(self.phase("done", "ok")["updates"]["hosts"], both)
                    self.assertEqual([args[:2] for args, _ in self.deps.deploy.call_args_list], [(REPO, MERGE)] * 2)

    def test_repeated_deployment_that_fails_removes_the_reservation(self):
        self.deps.pull.return_value = pull(MERGE)
        receipt = self.run_dir / f"deploy-{MERGE}.json"
        receipt.touch()
        self.deps.deploy.return_value = "host_busy"
        self.phase("refused", "host_busy")
        self.assertFalse(receipt.exists())

    def test_unreadable_reservation_is_not_deployed(self):
        self.deps.pull.return_value = pull(MERGE)
        receipt = self.run_dir / f"deploy-{MERGE}.json"
        for content in (b"{", b"\n", b"\xff", b"[]", b"null"):
            with self.subTest(content=content):
                receipt.write_bytes(content)
                self.phase("refused", "deploy_unconfirmed")
                self.assertEqual(receipt.read_bytes(), content)
        self.deps.deploy.assert_not_called()

    def test_deferred_skips_deploy_and_refused_child_keeps_resume(self):
        self.journal["deferred"] = ["later"]
        self.deps.pull.return_value = pull(MERGE)
        res = self.phase("done", "wave_merged")
        self.assertEqual(res["updates"]["merges"], {"7": MERGE})
        self.deps.deploy.assert_not_called()
        self.deps.deploy_command.assert_not_called()

        self.journal["children"].append(dict(self.child, child_run="c2", task="b", pr=8))
        for side_effect, expected in (
            ([pull(MERGE), pull(closed=True)], "pr_not_open"),
            ([pull(MERGE), pull()], "missing_verdict_file"),
        ):
            self.deps.pull.side_effect = side_effect
            refused = self.phase("refused", expected)
            self.assertEqual(refused["next_command"], "workro resume --run r1")
            self.assertEqual(refused["updates"]["merges"], {"7": MERGE})
        self.deps.deploy.assert_not_called()

    def test_wave_child_engine_state_dir_and_old_journal_fallback(self):
        # Acceptance K: ship reads wave-2 child verdicts from its engine_state_dir; child without it falls back to journal state_dir.
        engine_w2 = self.run_dir / "engine-w2"
        engine_w2.mkdir(mode=0o700)
        ledger_w2 = Ledger(str(engine_w2))
        v1 = self.review("c1-rev")
        v2 = "c2-rev-1.json"
        (engine_w2 / v2).write_text("{}", encoding="utf-8")
        row2 = dict(node="c2-rev", node_type="review", repo=REPO, attempt=1, fence=1)
        ledger_w2.append_many([dict(row2, type="submit", status="submitted"),
                               dict(row2, type="receipt", status="completed", exit_code=0, report_path=v2),
                               dict(row2, type="accept", status="accepted", commit=BASE, sha=HEAD)])
        child2 = dict(self.child, child_run="c2", task="b", pr=8, engine_state_dir=str(engine_w2))
        self.journal["children"] = [self.child, child2]
        self.deps.pull.side_effect = [pull(), pull(), pull(), pull(MERGE), pull(), pull(LAST)]
        result = self.phase("done", "ok")
        self.assertEqual(result["updates"]["merges"], {"7": MERGE, "8": LAST})
        self.assertEqual(self.deps.ship.call_args_list, [
            call(["--repo", REPO, "--pr", "7", "--head", HEAD, "--base-sha", BASE, "--risk", "normal",
                  "--engine-state-dir", str(self.engine), "--allowed-file", "src/a", "--allowed-file", "src/b", "--verdict", v1]),
            call(["--repo", REPO, "--pr", "8", "--head", HEAD, "--base-sha", BASE, "--risk", "normal",
                  "--engine-state-dir", str(engine_w2), "--allowed-file", "src/a", "--allowed-file", "src/b", "--verdict", v2]),
        ])
        # Negative check: child2 pointing to an empty directory does not pick up verdicts from self.engine.
        empty_w3 = self.run_dir / "engine-w3"
        empty_w3.mkdir(mode=0o700)
        self.journal["children"] = [dict(self.child, engine_state_dir=str(empty_w3))]
        self.deps.pull.side_effect = None
        self.deps.pull.return_value = pull()
        self.phase("refused", "missing_verdict_file")

    def test_signature_poll_merges_in_one_call_and_stops_on_refusals(self):
        self.assertEqual(entry_ship.SIGNATURE_WAIT_SECONDS, 12 * 60 * 60)
        self.assertEqual(entry_ship.SIGNATURE_POLL_SECONDS, 60.0)
        self.review()
        self.deps.pull.side_effect = [pull(), pull(), pull(), pull(MERGE)]
        self.deps.request_signature.side_effect = [
            {"state": "awaiting_signature"}, {"state": "awaiting_signature"}, {"state": "signed"},
        ]
        now, sleeps = [0.0], []
        def fake_sleep(dt):
            sleeps.append(dt); now[0] += dt
        res = self.phase("done", "ok", wait_seconds=60, poll_seconds=10, monotonic=lambda: now[0], sleep=fake_sleep)
        self.assertEqual(res["updates"]["merges"], {"7": MERGE})
        self.assertEqual(sleeps, [10.0, 10.0])
        self.assertEqual(self.deps.request_signature.call_count, 3)
        self.deps.ship.assert_called_once()
        self.deps.deploy.assert_called_once()

        for state in ("rejected", "invalid_signature", "head_moved", "pr_not_open"):
            with self.subTest(state=state):
                sub_dir = self.run_dir / f"refuse-{state}"
                sub_dir.mkdir()
                self.deps.pull.side_effect = None
                self.deps.pull.return_value = pull()
                self.deps.ship.reset_mock()
                self.deps.deploy.reset_mock()
                self.deps.request_signature.reset_mock()
                self.deps.request_signature.side_effect = [{"state": "awaiting_signature"}, {"state": state}, {"state": "signed"}]
                sleeps.clear()
                result = entry_ship.run(sub_dir, self.journal, deps=self.deps, wait_seconds=60, poll_seconds=10,
                                        monotonic=lambda: now[0], sleep=fake_sleep)
                self.assertEqual((result["status"], result["reason"]), ("refused", state))
                self.assertEqual((self.deps.request_signature.call_count, sleeps), (2, [10.0]))
                self.deps.ship.assert_not_called()
                self.deps.deploy.assert_not_called()

    def test_signature_wait_outer_limit_due_deadline_and_kill_resume(self):
        now, sleeps = [100.0], []
        def fake_sleep(dt):
            sleeps.append(dt); now[0] += dt
        self.deps.request_signature.return_value = {"state": "awaiting_signature"}
        res = self.phase("waiting", "awaiting_signature", wait_seconds=25, poll_seconds=10,
                         monotonic=lambda: now[0], sleep=fake_sleep)
        self.assertEqual((res["next_command"], res["updates"]["merges"]), ("workro resume --run r1", {}))
        self.assertEqual((sleeps, self.deps.request_signature.call_count), ([10.0, 10.0, 5.0], 3))
        self.deps.ship.assert_not_called()
        # Resume after the outer limit starts a fresh wait.
        sleeps.clear()
        self.deps.request_signature.reset_mock()
        res2 = self.phase("waiting", "awaiting_signature", wait_seconds=25, poll_seconds=10,
                          monotonic=lambda: now[0], sleep=fake_sleep)
        self.assertEqual((res2["next_command"], sleeps, self.deps.request_signature.call_count),
                         ("workro resume --run r1", [10.0, 10.0, 5.0], 3))

        # Deadline already due after an unanswered check returns waiting without sleeping.
        due_dir = self.run_dir / "due"
        due_dir.mkdir()
        clock = [0.0]
        def slow_check(*_):
            clock[0] += 15.0
            return {"state": "awaiting_signature"}
        self.deps.request_signature.reset_mock()
        self.deps.request_signature.side_effect = slow_check
        sleeps.clear()
        res_due = entry_ship.run(due_dir, self.journal, deps=self.deps, wait_seconds=10, poll_seconds=30,
                                 monotonic=lambda: clock[0], sleep=fake_sleep)
        self.assertEqual((res_due["status"], res_due["reason"], sleeps, self.deps.request_signature.call_count),
                         ("waiting", "awaiting_signature", [], 1))

        # Kill mid-poll and resume: an old wait marker does not prevent polling.
        kill_dir = self.run_dir / "killed"
        kill_dir.mkdir()
        class _Kill(BaseException):
            pass
        self.deps.request_signature.reset_mock()
        self.deps.request_signature.side_effect = None
        self.deps.request_signature.return_value = {"state": "awaiting_signature"}
        def kill_on_sleep(_):
            raise _Kill()
        with self.assertRaises(_Kill):
            entry_ship.run(kill_dir, self.journal, deps=self.deps, wait_seconds=12 * 60 * 60, poll_seconds=15,
                           monotonic=lambda: 0.0, sleep=kill_on_sleep)
        self.assertEqual(self.deps.request_signature.call_count, 1)
        (kill_dir / f"signature-wait-7-{HEAD}.json").touch()
        sleeps.clear()
        res_resume = entry_ship.run(kill_dir, self.journal, deps=self.deps, wait_seconds=25, poll_seconds=10,
                                    monotonic=lambda: now[0], sleep=fake_sleep)
        self.assertEqual((res_resume["status"], res_resume["reason"], res_resume["next_command"],
                          self.deps.request_signature.call_count),
                         ("waiting", "awaiting_signature", "workro resume --run r1", 4))
        self.assertEqual(sleeps, [10.0, 10.0, 5.0])
        self.deps.ship.assert_not_called()

    def test_signature_is_not_polled_after_sleep_crosses_deadline(self):
        self.review()
        self.deps.pull.return_value = pull()
        now, sleeps = [0.0], []

        def oversleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds + 0.1

        self.deps.request_signature.side_effect = lambda *_: {
            "state": "signed" if now[0] > 25.0 else "awaiting_signature"
        }
        result = self.phase("waiting", "awaiting_signature", wait_seconds=25, poll_seconds=10,
                            monotonic=lambda: now[0], sleep=oversleep)
        self.assertEqual((result["next_command"], result["updates"]["merges"]), ("workro resume --run r1", {}))
        self.assertEqual((len(sleeps), self.deps.request_signature.call_count), (3, 3))
        self.assertGreater(now[0], 25.0)
        self.deps.ship.assert_not_called()
        self.deps.deploy.assert_not_called()

    def test_resume_polls_first_request_for_next_pr_after_external_merge(self):
        head2 = "f" * 40
        self.journal["children"].append(dict(self.child, child_run="c2", task="b", pr=8, head=head2))
        self.review("c2-rev", head=head2)
        self.deps.pull.side_effect = [pull(), pull(head=head2)]
        self.deps.request_signature.return_value = {"state": "awaiting_signature"}
        first = self.phase("waiting", "awaiting_signature", wait_seconds=0)
        self.journal.update(reason=first["reason"], **first["updates"])
        self.deps.pull.side_effect = [pull(MERGE), pull(head=head2), pull(head=head2), pull(LAST, head=head2)]
        self.deps.request_signature.side_effect = [{"state": "awaiting_signature"}, {"state": "signed"}]
        sleep = Mock()
        result = self.phase("done", "ok", wait_seconds=25, poll_seconds=10, monotonic=lambda: 0.0, sleep=sleep)
        sleep.assert_called_once_with(10.0)
        self.assertEqual(self.deps.request_signature.call_args_list, [call(REPO, 7, HEAD, "normal")]
                         + [call(REPO, 8, head2, "normal")] * 3)
        self.assertEqual(result["updates"]["merges"], {"7": MERGE, "8": LAST})
        self.deps.ship.assert_called_once()
        self.deps.deploy.assert_called_once()

    def wave(self):
        self.journal["children"].append(dict(self.child, child_run="c2", task="b", pr=8))
        self.review()
        self.review("c2-rev")

    def world(self, *, busy=0, on_pause=None, output=BUSY):
        """Pull requests, a clock and a ship that refuses its first ``busy`` calls with ``output``."""
        w = SimpleNamespace(prs={7: pull(), 8: pull()}, signed={7: "signed", 8: "signed"}, now=0.0, busy=busy,
                            shipped=[], merged=[], pauses=[])

        def ship(argv):
            pr = int(argv[argv.index("--pr") + 1])
            w.shipped.append(pr)
            if w.busy:
                w.busy -= 1
                return 1, output
            w.merged.append(pr)
            w.prs[pr] = pull(MERGE if pr == 7 else LAST)
            return 0, ""

        def pause(seconds):
            w.pauses.append(seconds)
            w.now += seconds
            if on_pause:
                on_pause(w)

        self.deps.pull.side_effect = lambda repo, pr: w.prs[pr]
        self.deps.request_signature.side_effect = lambda repo, pr, *_: {"state": w.signed[pr]}
        self.deps.ship.side_effect = ship
        w.clock = dict(wait_seconds=25, poll_seconds=10, monotonic=lambda: w.now, sleep=pause)
        return w

    def check_under_lock(self, w):
        """Let the ship of ``w`` refuse a changed pull request as the real one does once it has the lock."""
        merge = self.deps.ship.side_effect

        def ship(argv):
            pr = int(argv[argv.index("--pr") + 1])
            info, reason = w.prs[pr], None
            if info["state"] != "open":
                reason = "pr_not_open"
            elif info["head"]["sha"] != argv[argv.index("--head") + 1]:
                reason = "pr_head_mismatch"
            elif w.signed[pr] != "signed":
                reason = "review_not_success"
            if w.busy or reason is None:
                return merge(argv)
            w.shipped.append(pr)
            return 1, f"workro-ship: {reason}\n"

        self.deps.ship.side_effect = ship

    def test_resume_polls_first_request_after_signature_disappears(self):
        # A journal refused with ship_busy before the phase waited for the lock has no other trace of it.
        self.review()
        self.journal.update(phase="ship", status="refused", reason=BUSY_REASON, next_command="workro resume --run r1")
        gone = lambda w: w.signed.update({7: "awaiting_signature" if len(w.pauses) == 1 else "signed"})
        w = self.world(busy=1, on_pause=gone)
        self.check_under_lock(w)
        self.phase("refused", "ship_refused: workro-ship: review_not_success", **w.clock)
        self.assertEqual((w.pauses, w.shipped, w.merged), ([10.0], [7, 7], []))
        w = self.world(busy=1, output=MOVED, on_pause=gone)
        result = self.phase("done", "ok", **w.clock)
        self.assertEqual((result["updates"]["merges"], w.pauses, w.shipped, w.merged),
                         ({"7": MERGE}, [10.0, 10.0], [7, 7], [7]))
        self.deps.deploy.assert_called_once()

    def test_busy_lock_waits_then_merges_once(self):
        self.review()
        w = self.world(busy=2)
        result = self.phase("done", "ok", **w.clock)
        self.assertEqual((result["updates"]["merges"], w.pauses, w.shipped, w.merged),
                         ({"7": MERGE}, [10.0, 10.0], [7, 7, 7], [7]))
        self.deps.deploy.assert_called_once()

    def test_unknown_merge_waits_for_the_same_phase_limit(self):
        self.review()
        for output in (UNKNOWN, "workro-ship: failure_status_unconfirmed\n" + UNKNOWN):
            with self.subTest(output=output):
                w = self.world(busy=99, output=output)
                result = self.phase("refused", f"ship_refused: {UNKNOWN.strip()}", **w.clock)
                self.assertEqual((w.pauses, w.shipped, w.merged), ([10.0, 10.0, 5.0], [7] * 3, []))
                self.assertEqual(result["next_command"], "workro resume --run r1")
        self.deps.deploy.assert_not_called()
        w = self.world(busy=2, output=UNKNOWN)
        self.phase("done", "ok", **w.clock)
        self.assertEqual((w.pauses, w.shipped, w.merged), ([10.0, 10.0], [7] * 3, [7]))
        self.deps.deploy.assert_called_once()

    def test_busy_lock_reads_nothing_between_two_tries(self):
        self.wave()
        w = self.world(busy=3)
        merge, reads = self.deps.ship.side_effect, []

        def ship(argv):
            reads.append((self.deps.pull.call_count, self.deps.request_signature.call_count))
            return merge(argv)

        self.deps.ship.side_effect = ship
        self.phase("done", "ok", **dict(w.clock, wait_seconds=35))
        self.assertEqual((w.shipped, w.pauses, w.merged), ([7, 7, 7, 7, 8], [10.0] * 3, [7, 8]))
        # 7, 8 and 7 again are read before the first try, and nothing until ship has the lock.
        self.assertEqual(reads[:4], [(3, 3)] * 4)
        first, *others = [args for args, _ in self.deps.ship.call_args_list[:4]]
        self.assertEqual(others, [first] * 3)

    def test_busy_lock_stops_at_the_limit_shared_with_the_signature(self):
        self.review()
        for unsigned, pauses, calls in ((0, [10.0, 10.0, 5.0], 3), (2, [10.0, 10.0, 5.0], 1)):
            with self.subTest(unsigned=unsigned):
                w = self.world(busy=99, on_pause=lambda w: w.signed.update(
                    {7: "signed" if len(w.pauses) >= unsigned else "awaiting_signature"}))
                w.signed[7] = "awaiting_signature" if unsigned else "signed"
                result = self.phase("refused", BUSY_REASON, **w.clock)
                self.assertEqual((result["next_command"], result["updates"]["merges"], w.pauses, len(w.shipped)),
                                 ("workro resume --run r1", {}, pauses, calls))
        # The other order: the signature is gone after the first pause and stays away.
        for output, status, reason, calls in ((BUSY, "refused", BUSY_REASON, 3),
                                              (MOVED, "waiting", "awaiting_signature", 1)):
            w = self.world(busy=99, output=output, on_pause=lambda w: w.signed.update({7: "awaiting_signature"}))
            self.phase(status, reason, **w.clock)
            self.assertEqual((w.pauses, w.shipped), ([10.0, 10.0, 5.0], [7] * calls))
        self.deps.deploy.assert_not_called()

    def test_busy_retry_expires_while_reading_the_later_signature(self):
        self.wave()
        for output, reason, elapsed in ((BUSY, BUSY_REASON, 15), (MOVED, MOVED_REASON, 15), (MOVED, MOVED_REASON, 16)):
            with self.subTest(reason=reason, elapsed=elapsed):
                w = self.world(busy=99, output=output)

                def signature(repo, pr, head, risk):
                    if pr == 8 and w.pauses:
                        w.now += elapsed
                        w.busy = 0
                    return {"state": "signed"}

                self.deps.request_signature.side_effect = signature
                result = self.phase("refused", reason, **w.clock)
                self.assertEqual(result["next_command"], "workro resume --run r1")
                # The wait for the lock does not read the later signature.
                self.assertEqual((w.now, w.pauses, w.shipped),
                                 (25, [10, 10, 5], [7] * 3) if output == BUSY else (10 + elapsed, [10], [7]))
                self.assertEqual((w.merged, result["updates"]["merges"]), ([], {}))
                self.deps.deploy.assert_not_called()

    def test_first_ship_waits_for_resume_if_the_signature_read_uses_the_deadline(self):
        self.review()
        for elapsed in (15, 16):
            with self.subTest(elapsed=elapsed):
                w = self.world()

                def signature(*_):
                    if not w.pauses:
                        return {"state": "api_failed"}
                    w.now += elapsed
                    return {"state": "signed"}

                self.deps.request_signature.side_effect = signature
                result = self.phase("waiting", "api_failed", **w.clock)
                self.assertEqual(result["next_command"], "workro resume --run r1")
                self.assertEqual((w.now, w.pauses, w.shipped), (10 + elapsed, [10], []))
        self.deps.deploy.assert_not_called()

    def test_slow_wave_read_preserves_the_current_prs_last_failure(self):
        self.wave()
        w = self.world(busy=1, output=MOVED, on_pause=lambda w: w.signed.update({7: "api_failed"}))

        def read(repo, pr):
            if pr == 8 and w.pauses:
                w.now = 25
            return w.prs[pr]

        self.deps.pull.side_effect = read
        self.phase("waiting", "api_failed", **w.clock)
        self.assertEqual([args[1] for args, _ in self.deps.request_signature.call_args_list], [7, 8, 7, 7])
        self.assertEqual((w.pauses, w.shipped, w.merged), ([10], [7], []))
        self.deps.deploy.assert_not_called()

    def test_changes_during_the_lock_wait(self):
        self.wave()
        # Ship finds a change of 7 under the lock. A change of 8 is read after 7 is merged.
        for change, reason, merged in (
                (lambda w: w.prs.update({7: pull(head=LAST)}), "head_moved", []),
                (lambda w: w.prs.update({7: pull(closed=True)}), "pr_not_open", []),
                (lambda w: w.signed.update({7: "rejected"}), "ship_refused: workro-ship: review_not_success", []),
                (lambda w: w.signed.update({8: "rejected"}), "rejected", [7]),
                (lambda w: w.prs.update({8: pull(closed=True)}), "pr_not_open", [7])):
            w = self.world(busy=1, on_pause=change)
            self.check_under_lock(w)
            result = self.phase("refused", reason, **w.clock)
            self.assertEqual((result["updates"]["merges"], w.pauses, w.shipped, w.merged),
                             ({"7": MERGE} if merged else {}, [10.0], [7, 7], merged))
        self.deps.deploy.assert_not_called()
        for pr, commit, shipped, merged in ((7, MERGE, [7, 7, 7, 8], [8]), (8, LAST, [7, 7, 7], [7])):
            self.deps.deploy.reset_mock()
            (self.run_dir / f"deploy-{LAST}.json").unlink(missing_ok=True)
            w = self.world(busy=2, on_pause=lambda w: w.prs.update({pr: pull(commit)}))
            self.check_under_lock(w)
            result = self.phase("done", "ok", **w.clock)
            self.assertEqual((result["updates"]["merges"], w.pauses, w.shipped, w.merged),
                             ({"7": MERGE, "8": LAST}, [10.0, 10.0], shipped, merged))
            self.deps.deploy.assert_called_once()

    def test_recorded_merge_during_the_lock_wait_needs_the_confirmation_of_ship(self):
        self.review()
        w = self.world(busy=1, on_pause=lambda w: w.prs.update({7: pull(MERGE)}))
        self.check_under_lock(w)
        with patch.object(entry_ship, "_ship_record_exists", return_value=True):
            result = self.phase("refused", "ship_refused: workro-ship: pr_not_open", **w.clock)
        self.assertEqual((result["updates"]["merges"], w.shipped, w.merged), ({}, [7, 7, 7], []))
        self.deps.deploy.assert_not_called()

    def test_pr_changes_during_lock_wait_when_ship_cannot_read_main(self):
        self.review()
        self.deps.deploy.return_value = "stops_at_merge"
        for changed, failure, status, reason in (
                (pull(MERGE), "api_failed server_error", "waiting", "deploy_by_hand"),
                (pull(closed=True), "invalid_main", "refused", "pr_not_open"),
                (pull(head=LAST), "invalid_main", "refused", "head_moved")):
            with self.subTest(reason=reason):
                self.deps.reset_mock()
                w = self.world(on_pause=lambda w: w.prs.update({7: changed}))
                self.deps.ship.side_effect = [(1, BUSY), (1, f"workro-ship: {failure}\n")]
                result = self.phase(status, reason, **w.clock)
                self.assertEqual((w.pauses, self.deps.ship.call_count, self.deps.pull.call_count), ([10.0], 2, 2))
                self.assertEqual(result["updates"]["merges"], {"7": MERGE} if changed["merged"] else {})
                self.assertEqual([args[:2] for args, _ in self.deps.deploy.call_args_list],
                                 [(REPO, MERGE)] if changed["merged"] else [])

    def test_unreadable_pull_request_after_busy_is_read_again(self):
        self.review()
        # After a busy answer the first read follows the merge, so its failure adds a pause.
        for output, pauses in ((BUSY, [10.0, 10.0]), (MOVED, [10.0])):
            w = self.world(busy=1, output=output)
            reads = iter([pull(), entry.PhaseRefused("pr_unverified", "resume")])

            def read(repo, pr):
                answer = next(reads, None) or w.prs[pr]
                if isinstance(answer, Exception):
                    raise answer
                return answer

            self.deps.pull.side_effect = read
            self.phase("done", "ok", **w.clock)
            self.assertEqual((w.pauses, w.merged), (pauses, [7]))

    def test_wrong_pr_in_the_post_ship_read_ends_the_retry_immediately(self):
        self.review()
        for output in (MOVED, BUSY):
            for changed, reason in ((pull(head=LAST), "head_moved"), (pull(MERGE, head=LAST), "head_moved"),
                                    (pull(closed=True), "pr_not_open")):
                with self.subTest(output=output, changed=changed):
                    w = self.world(busy=1, output=output, on_pause=lambda w: w.prs.update({7: changed}))
                    self.check_under_lock(w)
                    # The bound head would look open again if the phase slept.
                    self.deps.pull.side_effect = lambda repo, pr: changed if w.shipped and not w.pauses else w.prs[pr]
                    result = self.phase("refused", reason, **w.clock)
                    # After a busy answer the change is found by the try that gets the lock.
                    self.assertEqual((w.pauses, w.shipped, result["updates"]["merges"]),
                                     ([10.0], [7, 7], {}) if output == BUSY else ([], [7], {}))
        self.deps.deploy.assert_not_called()

    def test_other_refusals_do_not_wait(self):
        self.review()
        for output, last in ((MOVED + "workro-ship: required_check_failed\n", "workro-ship: required_check_failed"),
                             ("workro-ship: main_moved \n", "workro-ship: main_moved"),
                             (MOVED + "\n", "workro-ship: main_moved"),
                             ("workro-ship: main_moved docs/a\n", "workro-ship: main_moved docs/a"),
                             ("note workro-ship: main_moved\n", "note workro-ship: main_moved"),
                             (BUSY + "workro-ship: required_check_failed\n", "workro-ship: required_check_failed"),
                             ("workro-ship: denylist_hit docs/ship_busy\n", "workro-ship: denylist_hit docs/ship_busy"),
                             ("workro-ship: ship_busy docs/a\n", "workro-ship: ship_busy docs/a"),
                             ("note workro-ship: ship_busy\n", "note workro-ship: ship_busy")):
            with self.subTest(last=last):
                w = self.world()
                self.deps.ship.reset_mock()
                self.deps.ship.side_effect = lambda argv: (1, output)
                self.phase("refused", f"ship_refused: {last}", **w.clock)
                self.assertEqual((w.pauses, self.deps.ship.call_count), ([], 1))
        self.deps.deploy.assert_not_called()

    def test_retry_line_with_return_code_zero_does_not_wait(self):
        self.review()
        for output in (BUSY, MOVED):
            with self.subTest(output=output):
                w = self.world()
                self.deps.ship.reset_mock()
                self.deps.ship.side_effect = lambda argv: (0, output)
                self.phase("refused", "missing_merge", **w.clock)
                self.assertEqual((w.pauses, self.deps.ship.call_count), ([], 1))
        self.deps.deploy.assert_not_called()

    def test_moved_main_waits_then_reads_again_and_merges_once(self):
        # Before the lock ship says only main_moved. After the gate a notice can come first.
        for output in (MOVED, "workro-ship: failure_status_unconfirmed\n" + MOVED):
            with self.subTest(output=output):
                old = self.review()
                self.deps.reset_mock()
                (self.run_dir / f"deploy-{MERGE}.json").unlink(missing_ok=True)
                w = self.world(busy=1, output=output, on_pause=lambda w: self.review(attempt=2))
                result = self.phase("done", "ok", **w.clock)
                verdicts = [args[0][args[0].index("--verdict") + 1] for args, _ in self.deps.ship.call_args_list]
                self.assertEqual((result["updates"]["merges"], w.pauses, w.merged, verdicts),
                                 ({"7": MERGE}, [10.0], [7], [old, "c1-rev-2.json"]))
                self.assertEqual((self.deps.pull.call_count, self.deps.request_signature.call_count), (4, 2))
                self.deps.deploy.assert_called_once()

    def test_moved_main_when_the_pull_request_is_merged_already(self):
        self.review()
        for merged_during_pause in (False, True):
            with self.subTest(merged_during_pause=merged_during_pause):
                (self.run_dir / f"deploy-{MERGE}.json").unlink(missing_ok=True)
                w = self.world(busy=1, output=MOVED, on_pause=lambda w: w.prs.update({7: pull(MERGE)}))
                refuse = self.deps.ship.side_effect

                def merged(argv):
                    if not merged_during_pause:
                        w.prs[7] = pull(MERGE)
                    return refuse(argv)

                self.deps.ship.side_effect = merged
                result = self.phase("done", "ok", **w.clock)
                self.assertEqual((result["updates"]["merges"], w.pauses, w.shipped),
                                 ({"7": MERGE}, *(([10.0], [7]) if merged_during_pause else ([], [7, 7]))))

    def test_ship_wait_ends_at_exactly_the_limit(self):
        self.review()
        for output, reason, reads in ((BUSY, BUSY_REASON, (1, 1)), (MOVED, MOVED_REASON, (3, 6))):
            with self.subTest(reason=reason):
                w = self.world(busy=99, output=output)
                self.deps.request_signature.reset_mock()
                self.deps.pull.reset_mock()
                result = self.phase("refused", reason, **w.clock)
                self.assertEqual((result["next_command"], result["updates"]["merges"], w.now, w.pauses),
                                 ("workro resume --run r1", {}, 25.0, [10.0, 10.0, 5.0]))
                # The wait that is over starts no further read or call.
                self.assertEqual((w.shipped, self.deps.request_signature.call_count, self.deps.pull.call_count),
                                 ([7] * 3, *reads))
        # The limit is reached exactly while the evidence is read for the next call.
        w = self.world(busy=1, output=MOVED)

        def signature(*_):
            if w.pauses:
                w.now = 25.0
            return {"state": "signed"}

        self.deps.request_signature.side_effect = signature
        self.phase("refused", MOVED_REASON, **w.clock)
        self.assertEqual((w.pauses, w.shipped, w.merged), ([10.0], [7], []))
        self.deps.deploy.assert_not_called()

    def test_signature_wait_that_is_over_reads_nothing_more(self):
        self.wave()
        w = self.world()
        w.signed[7] = "awaiting_signature"
        self.phase("waiting", "awaiting_signature", **w.clock)
        self.assertEqual((w.now, w.pauses), (25.0, [10.0, 10.0, 5.0]))
        self.assertEqual([args[1] for args, _ in self.deps.request_signature.call_args_list], [7, 8, 8, 7, 8, 7])

    def test_failed_reads_are_pending_then_signed(self):
        self.review()
        for state in (*READ_FAILED, None):  # An answer without a state is unverified too.
            for count in (1, 2):
                with self.subTest(state=state, count=count):
                    self.deps.deploy.reset_mock()
                    (self.run_dir / f"deploy-{MERGE}.json").unlink(missing_ok=True)
                    w = self.world(on_pause=lambda w: len(w.pauses) == count and w.signed.update({7: "signed"}))
                    w.signed[7] = state
                    result = self.phase("done", "ok", **w.clock)
                    self.assertEqual((result["updates"]["merges"], w.pauses, w.merged),
                                     ({"7": MERGE}, [10.0] * count, [7]))
                    self.deps.deploy.assert_called_once()

    def test_failed_reads_until_the_limit_can_be_resumed(self):
        self.review()
        for state in READ_FAILED:
            with self.subTest(state=state):
                (self.run_dir / f"deploy-{MERGE}.json").unlink(missing_ok=True)
                w = self.world()
                w.signed[7] = state
                result = self.phase("waiting", state, **w.clock)
                self.assertEqual((result["next_command"], result["updates"]["merges"], w.now, w.shipped),
                                 ("workro resume --run r1", {}, 25.0, []))
                w.signed[7] = "signed"
                self.phase("done", "ok", **w.clock)
                self.assertEqual(w.merged, [7])

    def test_clear_wrong_answer_after_a_failed_read_ends_at_once(self):
        self.wave()
        for change, reason in ((lambda w: w.prs.update({7: pull(head=LAST)}), "head_moved"),
                               (lambda w: w.prs.update({7: pull(closed=True)}), "pr_not_open"),
                               (lambda w: w.signed.update({7: "rejected"}), "rejected"),
                               (lambda w: w.signed.update({7: "invalid_signature"}), "invalid_signature"),
                               (lambda w: w.signed.update({7: "unresolved_threads"}), "unresolved_threads"),
                               (lambda w: w.signed.update({8: "rejected"}), "rejected")):
            for state in READ_FAILED:
                with self.subTest(reason=reason, state=state):
                    w = self.world(on_pause=change)
                    w.signed.update({7: state, 8: state})
                    self.phase("refused", reason, **w.clock)
                    self.assertEqual((w.pauses, w.shipped), ([10.0], []))
        self.deps.deploy.assert_not_called()

    def test_wave_waits_at_the_second_pull_request(self):
        self.wave()
        w = self.world()
        free = self.deps.ship.side_effect

        def ship(argv):
            if w.merged == [7] and not w.pauses:
                w.busy = 1
            return free(argv)

        self.deps.ship.side_effect = ship
        result = self.phase("done", "ok", **w.clock)
        self.assertEqual((result["updates"]["merges"], w.pauses, w.shipped, w.merged),
                         ({"7": MERGE, "8": LAST}, [10.0], [7, 8, 8], [7, 8]))
        self.deps.deploy.assert_called_once()

    def test_expired_limit_of_an_earlier_wait_stops_only_a_new_wait(self):
        self.wave()
        for state, busy, status, reason, shipped, merged in (
                ("signed", 0, "done", "ok", [7, 8], [7, 8]),
                ("merged", 0, "done", "ok", [7], [7]),
                ("awaiting_signature", 0, "waiting", "awaiting_signature", [7], [7]),
                ("api_failed", 0, "waiting", "api_failed", [7], [7]),
                ("rejected", 0, "refused", "rejected", [7], [7]),
                ("signed", 1, "refused", MOVED_REASON, [7, 8], [7])):
            with self.subTest(state=state, busy=busy):
                self.deps.deploy.reset_mock()
                (self.run_dir / f"deploy-{LAST}.json").unlink(missing_ok=True)
                w = self.world(output=MOVED, on_pause=lambda w: w.signed.update({7: "signed"}))
                w.signed[7] = "awaiting_signature"
                merge = self.deps.ship.side_effect

                def ship(argv):
                    answer = merge(argv)
                    if w.shipped == [7]:  # The gate of the first pull request outlasts the limit.
                        w.now += 20
                        w.busy = busy
                        if state == "merged":
                            w.prs[8] = pull(LAST)
                        else:
                            w.signed[8] = state
                    return answer

                self.deps.ship.side_effect = ship
                result = self.phase(status, reason, **w.clock)
                self.assertEqual((w.now, w.pauses, w.shipped, w.merged), (30.0, [10.0], shipped, merged))
                done = status == "done"
                self.assertEqual(result["updates"]["merges"], {"7": MERGE, "8": LAST} if done else {"7": MERGE})
                self.assertEqual([args[:2] for args, _ in self.deps.deploy.call_args_list], [(REPO, LAST)] * done)

    def test_killed_during_the_lock_wait_resumes_and_merges_once(self):
        self.review()

        def kill(_):
            raise KeyboardInterrupt

        w = self.world(busy=1, on_pause=kill)
        with self.assertRaises(KeyboardInterrupt):
            entry_ship.run(self.run_dir, self.journal, deps=self.deps, **w.clock)
        self.assertEqual((w.shipped, w.merged), ([7], []))
        self.phase("done", "ok", **w.clock)
        self.assertEqual((w.shipped, w.merged), ([7, 7], [7]))
        self.deps.deploy.assert_called_once()

    def test_next_try_reads_the_verdicts_again(self):
        # A try after a busy answer has the same arguments. A try after a moved main reads them again.
        for output, second in ((BUSY, "c1-rev-1.json"), (MOVED, "c1-rev-2.json")):
            old = self.review()
            self.deps.ship.reset_mock()
            w = self.world(busy=1, output=output, on_pause=lambda w: self.review(attempt=2))
            self.phase("done", "ok", **w.clock)
            verdicts = [args[0][args[0].index("--verdict") + 1] for args, _ in self.deps.ship.call_args_list]
            self.assertEqual((verdicts, w.merged), ([old, second], [7]))

    def test_killed_lock_holder_frees_the_next_try(self):
        # The holder starts a child that inherits the lock, as ship does for its merge script.
        self.review()
        directory = self.run_dir / "ship"
        script = ("import subprocess, sys\nfrom pathlib import Path\nfrom workro import ship\n"
                  "with ship.ship_lock(Path(sys.argv[1]), sys.argv[2], readonly=False) as fds:\n"
                  "    child = 'import sys; print(1, flush=True); sys.stdin.read()'\n"
                  "    subprocess.run([sys.executable, '-c', child], pass_fds=fds if sys.argv[3] == 'child' else ())\n")
        for kind, pauses in (("alone", 1), ("child", 2)):
            with self.subTest(kind=kind):
                holder = subprocess.Popen([sys.executable, "-B", "-c", script, str(directory), BASE, kind],
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)))
                self.addCleanup(holder.stdout.close)
                self.assertEqual(holder.stdout.readline(), b"1\n")

                def release(w):
                    if len(w.pauses) == 1:
                        holder.kill()
                        holder.wait(timeout=30)
                    if len(w.pauses) == pauses:
                        holder.stdin.close()
                        self.assertEqual(holder.stdout.read(), b"")  # The child has ended too.

                w = self.world(on_pause=release)
                merge = self.deps.ship.side_effect

                def locked(argv):
                    try:
                        with ship.ship_lock(directory, BASE, readonly=False):
                            return merge(argv)
                    except ship.Refused as exc:
                        return 1, f"workro-ship: {exc}\n"

                self.deps.ship.side_effect = locked
                self.phase("done", "ok", **w.clock)
                self.assertEqual((len(w.pauses), w.merged), (pauses, [7]))

    def test_retries_signature_reads_from_first_check_to_deadline(self):
        self.review()
        now, sleeps = [0.0], []

        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        for failures in (("statuses_unverified",), ("awaiting_signature", "comments_unverified"),
                         ("pr_unverified", "merger_missing", "statuses_snapshot_unstable")):
            with self.subTest(failures=failures):
                now[0] = 0
                sleeps.clear()
                self.deps.pull.return_value = pull()
                self.deps.request_signature.side_effect = [{"state": state} for state in (*failures, "signed")]
                self.deps.ship.side_effect = lambda _: setattr(self.deps.pull, "return_value", pull(MERGE)) or (0, "")
                result = self.phase("done", "ok", wait_seconds=300, monotonic=lambda: now[0], sleep=sleep)
                self.assertEqual(result["updates"]["merges"], {"7": MERGE})
                self.assertEqual(sleeps, [60.0] * len(failures))

        self.deps.pull.return_value = pull()
        self.deps.request_signature.side_effect = None
        self.deps.request_signature.return_value = {"state": "statuses_unverified"}
        self.deps.ship.reset_mock()
        self.deps.deploy.reset_mock()
        result = self.phase("waiting", "awaiting_signature", wait_seconds=125, monotonic=lambda: now[0], sleep=sleep)
        self.assertEqual((result["next_command"], result["updates"]["merges"], sleeps[-3:]),
                         ("workro resume --run r1", {}, [60.0, 60.0, 5.0]))
        self.deps.ship.assert_not_called()
        self.deps.deploy.assert_not_called()

    def test_poll_detects_rejection_of_later_pr_before_first_is_signed(self):
        self.journal["children"].append(dict(self.child, child_run="c2", task="b", pr=8))
        self.deps.request_signature.side_effect = [{"state": "awaiting_signature"}] * 2 + [{"state": "rejected"}]
        sleep = Mock()
        result = self.phase("refused", "rejected", monotonic=lambda: 0.0, sleep=sleep)
        sleep.assert_called_once_with(60.0)
        self.assertEqual(result["updates"]["merges"], {})
        self.assertEqual([args[1] for args, _ in self.deps.request_signature.call_args_list], [7, 8, 8])
        self.deps.ship.assert_not_called()

    def test_waits_do_not_repeat_the_look_for_a_landing(self):
        self.wave()
        w = self.world(busy=1, on_pause=lambda w: len(w.pauses) == 2 and w.signed.update({7: "signed"}))
        w.signed[7] = "awaiting_signature"
        looks = []
        self.deps.landing.side_effect = lambda repo, head: looks.append(list(w.shipped))
        self.phase("done", "ok", **dict(w.clock, wait_seconds=60))
        self.assertEqual((w.pauses, w.shipped), ([10.0] * 3, [7, 7, 8]))
        # Both heads at the start, and then one look after each answer other than ship_busy.
        self.assertEqual(looks, [[], [], [7, 7], [7, 7, 8]])


def landing_deps(run_dir, hub):
    deps = cli._GoDeps(SimpleNamespace(resume=None, repo=REPO), run_dir, None, None, None, None)
    deps._checkout, deps._run = str(hub.engine), "r1"
    deps.request_signature = Mock(return_value={"state": "signed"})
    deps.deploy = Mock(return_value="ok")
    deps.notify = Mock()
    deps.base_sha = Mock()
    deps.base_contains = lambda repo, base, commits: commits[0] in hub.git("rev-list", base).split()
    return deps


class LandingTests(unittest.TestCase):
    """The real adapter of go and the real ship against a real chain. Signature and deployment are stubs."""

    def setUp(self):
        EntryShipTests.setUp(self)
        self.hub = BatchWorld(self)
        self.head = self.hub.member("a")
        self.hub.pull(7, self.head)
        self.child.update(head=self.head, base_sha=self.hub.start)
        self.deps = landing_deps(self.run_dir, self.hub)
        self.real_ship, self.deps.ship = self.deps.ship, Mock(side_effect=AssertionError("ship"))
        self.now, self.pauses, self.on_pause = 0.0, [], lambda: None

    def review(self, head, node="c1-rev"):
        EntryShipTests.review(self, node, head=head)
        self.ledger.append(dict(self.ledger.read_events()[-1], commit=self.hub.start))

    def land(self, **options):
        self.merge = self.hub.land(self.hub.chain(self.head), **options)

    def pause(self, seconds):
        self.pauses.append(seconds)
        self.now += seconds
        self.on_pause()

    def run_phase(self):
        self.err = io.StringIO()
        with contextlib.redirect_stderr(self.err):
            return entry_ship.run(self.run_dir, self.journal, deps=self.deps, wait_seconds=25, poll_seconds=10,
                                  monotonic=lambda: self.now, sleep=self.pause)

    def finish(self, *, state="closed", comments=1):
        """The run ends as after a merge of its own, whatever became of its pull request."""
        result = self.run_phase()
        self.assertEqual((result["status"], result["reason"], result["updates"]["merges"]),
                         ("done", "ok", {"7": self.merge}))
        self.assertEqual(self.deps.deploy.call_args.args[:2], (REPO, self.merge))
        self.assertEqual(self.deps.notify.call_args.args[1]["merge_commit"], self.merge)
        self.assertEqual((self.hub.prs[7]["state"], len(self.hub.comments.get(7, []))), (state, comments))
        self.assertFalse(self.hub.prs[7]["merged"])

    def refused(self, reason, status="refused"):
        result = self.run_phase()
        self.assertEqual((result["status"], result["reason"], result["updates"]["merges"]), (status, reason, {}))
        self.deps.deploy.assert_not_called()
        self.assertEqual(self.hub.writes, [])

    def test_from_head_landed_to_the_deployment(self):
        self.review(self.head)
        answers = []

        def ship_after_the_batch(argv):
            self.land()
            answers.append(self.real_ship(argv))
            return answers[-1]

        self.deps.ship = ship_after_the_batch
        self.finish()
        self.assertEqual(answers, [(1, "workro-ship: head_landed\n")])
        self.assertEqual(self.hub.writes, [("POST", "issues/7/comments"), ("PATCH", "pulls/7")])
        self.assertRegex(self.hub.comments[7][0]["body"], rf"^<!-- workro-landed {self.head} -->\n.*#{BATCH}\.$")
        self.assertEqual((self.err.getvalue(), self.pauses), ("", []))

    def test_kill_after_the_merge_of_the_batch(self):
        self.review(self.head)

        def killed(argv):
            self.land()
            raise KeyboardInterrupt

        self.deps.ship = killed
        with self.assertRaises(KeyboardInterrupt):
            self.run_phase()
        self.assertEqual(self.hub.writes, [])
        # Then a kill between the comment and the closing, and one during the deployment.
        api = ship.Hosted.api

        def killed_at_the_close(*args, **options):
            if options.get("method") == "PATCH":
                raise KeyboardInterrupt
            return api(*args, **options)

        with patch.object(ship.Hosted, "api", killed_at_the_close), self.assertRaises(KeyboardInterrupt):
            self.run_phase()
        self.assertEqual((self.hub.prs[7]["state"], len(self.hub.comments[7])), ("open", 1))
        self.deps.deploy.side_effect = [KeyboardInterrupt, "ok"]
        with self.assertRaises(KeyboardInterrupt):
            self.run_phase()
        self.finish()

    def test_failed_or_unclear_comment_and_close(self):
        self.land()
        for pattern, output, problem, comments in (
                ("POST issues/7", None, "comment_unconfirmed", 0), ("POST issues/7", b"{}", "comment_unconfirmed", 0),
                ("GET issues/7", None, "comments_unverified", 0), ("GET pulls/7", b"[]", "TypeError", 0),
                ("PATCH pulls/7", None, "close_unconfirmed", 1), ("PATCH pulls/7", b"{}", "close_unconfirmed", 1)):
            with self.subTest(pattern=pattern, output=output):
                (self.run_dir / f"deploy-{self.merge}.json").unlink(missing_ok=True)
                self.hub.faults = [(pattern, output)]
                self.finish(state="open", comments=comments)
                self.assertRegex(self.err.getvalue(), rf"^workro go: pull request #7 .*#{BATCH}.*: {problem}\n$")
        self.finish()

    def test_head_moves_between_the_landing_and_the_close(self):
        self.land()
        self.hub.pull(7, self.hub.member("more", self.head))
        self.finish(state="open")
        self.assertIn("head_moved", self.err.getvalue())

    def test_pull_request_closed_by_a_person_or_moved(self):
        self.hub.pull(7, self.head, state="closed")
        self.refused("pr_not_open")
        self.hub.pull(7, self.hub.member("more", self.head))
        self.refused("head_moved")
        self.hub.pull(7, self.head, state="closed")
        self.land()
        self.finish(comments=0)

    def test_landing_found_before_a_refusal_after_a_wait(self):
        self.deps.request_signature.return_value = {"state": "awaiting_signature"}

        def land():
            self.land()
            self.hub.pull(7, self.head, state="closed")

        self.on_pause = land
        self.finish(comments=0)
        self.assertEqual(self.pauses, [10.0])

    def test_withdrawn_signature_and_unreadable_evidence(self):
        self.deps.request_signature.return_value = {"state": "rejected"}
        self.refused("rejected")
        self.deps.request_signature.return_value = {"state": "signed"}
        Path(self.child["spec"]).unlink()
        self.refused("invalid_spec")
        self.deps.request_signature.reset_mock()
        self.land()
        self.finish()
        self.deps.request_signature.assert_not_called()

    def test_failed_lookup_is_never_an_answer(self):
        self.land()
        lookup = "GET commits/"
        for output in (None, b"{}", b"<html>", b'[{"number": 90}]'):
            with self.subTest(output=output):
                self.pauses.clear()
                self.now = 0.0
                (self.run_dir / f"deploy-{self.merge}.json").unlink(missing_ok=True)
                self.hub.faults = [(lookup, output)] * 2
                self.finish()
                self.assertEqual(self.pauses, [10.0, 10.0])
        self.deps.request_signature.assert_not_called()

    def test_failed_lookup_until_the_limit(self):
        self.hub.faults = [("GET commits/", None)] * 9
        self.refused("landing_unverified", status="waiting")
        self.assertEqual((self.pauses, len(self.hub.faults)), ([10.0, 10.0, 5.0], 6))
        self.deps.request_signature.assert_not_called()

    def test_failed_lookup_after_ship_is_repeated_without_another_call(self):
        self.review(self.head)

        def ship_once(argv):
            self.hub.faults = [("GET commits/", None)] * 2
            return 1, "workro-ship: required_check_failed\n"

        self.deps.ship = Mock(side_effect=ship_once)
        self.refused("ship_refused: workro-ship: required_check_failed")
        self.assertEqual((self.pauses, self.deps.ship.call_count), ([10.0, 10.0], 1))

    def test_squash_that_does_not_match_is_waited_for(self):
        self.land(tree=f"{self.hub.start}^{{tree}}")
        self.refused("landing_unverified", status="waiting")
        for line in ("head_landed", "landing_unverified squash_mismatch", "landing_unverified server_error"):
            self.assertEqual(entry_ship._repeat_mode(f"workro-ship: {line}\n"), "wait")

    def test_lookup_over_two_pages(self):
        self.land()
        self.hub.filler = 100
        self.hub.faults = [("GET commits/.*&page=2", None)]
        self.finish()
        self.assertEqual(self.pauses, [10.0])
        self.assertEqual([path[-7:] for path in self.hub.reads if path.startswith("commits/")], ["&page=1", "&page=2"] * 2)

    def test_two_children(self):
        other = self.hub.member("b")
        self.hub.pull(8, other)
        self.journal["children"].append(dict(self.child, child_run="c2", pr=8, head=other))
        self.review(other, "c2-rev")
        self.land()

        def merge_second(argv):
            self.assertEqual(argv[3], "8")
            self.second = self.hub.join(self.hub.git("merge-tree", "--write-tree", "main", other), "main")
            self.hub.main(self.second)
            self.hub.pull(8, other, merge=self.second)
            return 0, ""

        self.deps.ship = Mock(side_effect=merge_second)
        result = self.run_phase()
        self.assertEqual((result["status"], result["updates"]["merges"]), ("done", {"7": self.merge, "8": self.second}))
        self.assertEqual(self.deps.deploy.call_args.args[:2], (REPO, self.second))
        self.deps.ship.assert_called_once()
        # In the other order the last child landed first. The deployment still gets the last merge.
        self.journal["children"].reverse()
        self.assertEqual(self.run_phase()["updates"]["merges"], {"7": self.merge, "8": self.second})
        self.assertEqual(self.deps.deploy.call_args.args[:2], (REPO, self.second))

    def test_open_pull_request_after_a_landing_holds_no_files(self):
        self.land()
        self.hub.faults = [("PATCH pulls/7", None)]
        merges = self.run_phase()["updates"]["merges"]
        self.assertEqual(self.hub.prs[7]["state"], "open")
        peer = self.run_dir / "entry" / "r0"
        (peer / "engine").mkdir(parents=True)
        (peer / "engine" / "ledger.jsonl").touch()
        doc = dict(run="r0", repo=REPO, started_at=1, phase="ship", status="done", reason="ok", specs=[], wave_specs=[],
                   children=self.journal["children"], deferred=[], state_dir=str(peer / "engine"), wave=1)
        deps = SimpleNamespace(peer_state_dirs=lambda: [str(peer / "engine")], pull=self.deps.pull,
                               manual_command=lambda *_: "resume")
        for recorded, blocked in (({}, ["r0"]), (merges, [])):
            (peer / "journal.json").write_text(json.dumps(dict(doc, merges=recorded)), encoding="utf-8")
            blockers = entry_wait._find_blockers(peer.parent / "r1", dict(run="r1", repo=REPO), (2, "r1"), None, deps,
                                                 {}, lambda: 0.0)
            self.assertEqual(list(blockers), blocked)
