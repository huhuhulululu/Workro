import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from workro import entry, entry_ship, notify
from workro.accept_policy import HIGH_RISK_REVIEW_ROLES
from workro.deploy_hosts import checked_answer
from workro.ledger import Ledger

REPO, BASE, HEAD, MERGE, LAST = entry.GO_REPOS[0], "b" * 40, "c" * 40, "d" * 40, "e" * 40
BUSY, BUSY_REASON = (1, "workro-ship: ship_busy\n"), "ship_refused: workro-ship: ship_busy"


def pull(merge=None, *, head=HEAD, closed=False):
    return {"head": {"sha": head}, "state": "closed" if closed or merge else "open",
            "merged": bool(merge), "merge_commit_sha": merge}


class EntryShipTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run_dir = Path(os.path.realpath(temp.name))
        config = patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.run_dir / "config")})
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
        self.deps.ship.return_value = (1, "notice\nworkro-ship: gate_failed\n")
        self.deps.pull.side_effect = [pull(), pull(), pull(), pull(MERGE)]
        self.phase("refused", "ship_refused: workro-ship: gate_failed")
        self.assertIn("workro-ship: gate_failed", (self.run_dir / "report.md").read_text())
        self.deps.deploy.assert_not_called()
        self.assertEqual(self.phase("done", "ok")["updates"]["merges"], {"7": MERGE})
        self.assertEqual(self.deps.ship.call_count, 2)

    def test_closed_and_moved_pr(self):
        self.journal["merges"] = {"7": MERGE}
        for pr, reason in [(pull(closed=True), "pr_not_open"), (pull(MERGE, head=LAST), "head_moved")]:
            self.deps.pull.return_value = pr
            self.phase("refused", reason)
        self.deps.request_signature.assert_not_called()
        self.deps.ship.assert_not_called()
        self.deps.deploy.assert_not_called()

    def test_signature_refusals(self):
        for state in ("rejected", "signature_request_unverified"):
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

    def test_interrupted_deployment_requires_reconciliation(self):
        self.deps.pull.return_value = pull(MERGE)
        self.deps.deploy.side_effect = OSError("reply lost")
        self.phase("refused", "deploy_unconfirmed")
        self.phase("refused", "deploy_unconfirmed")
        self.deps.deploy.assert_called_once()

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

        for state in ("rejected", "signature_request_unverified", "invalid_signature", None):
            with self.subTest(state=state):
                sub_dir = self.run_dir / f"refuse-{state}"
                sub_dir.mkdir()
                self.deps.pull.side_effect = None
                self.deps.pull.return_value = pull()
                self.deps.ship.reset_mock()
                self.deps.deploy.reset_mock()
                self.deps.request_signature.reset_mock()
                payload = {"state": state} if state is not None else {}
                self.deps.request_signature.side_effect = [{"state": "awaiting_signature"}, payload, {"state": "signed"}]
                sleeps.clear()
                result = entry_ship.run(sub_dir, self.journal, deps=self.deps, wait_seconds=60, poll_seconds=10,
                                        monotonic=lambda: now[0], sleep=fake_sleep)
                self.assertEqual((result["status"], result["reason"]), ("refused", state or "signature_request_unverified"))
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

    def test_resume_polls_first_request_after_signature_disappears(self):
        # An exact ship_busy answer no longer ends the phase. The signature then disappears during that wait.
        self.review()
        self.deps.ship.side_effect = [BUSY, (0, "")]
        self.deps.pull.side_effect = [pull(), pull(), pull(), pull(), pull(MERGE)]
        self.deps.request_signature.side_effect = [{"state": state} for state in ("signed", "awaiting_signature", "signed")]
        sleep = Mock()
        result = self.phase("done", "ok", wait_seconds=25, poll_seconds=10, monotonic=lambda: 0.0, sleep=sleep)
        self.assertEqual(sleep.call_args_list, [call(10.0)] * 2)
        self.assertEqual(self.deps.request_signature.call_args_list, [call(REPO, 7, HEAD, "normal")] * 3)
        self.assertEqual(result["updates"]["merges"], {"7": MERGE})
        self.assertEqual(self.deps.ship.call_count, 2)
        self.deps.deploy.assert_called_once()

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

    def world(self, *prs):
        """Serve pulls, signatures and ship answers from state that a pause can change. Record every call in order."""
        self.pulls = {pr: pull() for pr in prs or (7,)}
        self.signatures = dict.fromkeys(self.pulls, "signed")
        self.answers, self.on_pause = {}, {}
        self.now, self.sleeps, self.events, self.merged = 0.0, [], [], []

        def read(_, pr):
            self.events.append(("pull", pr))
            return dict(self.pulls[pr])

        def sign(_, pr, *__):
            self.events.append(("signature", pr))
            return {"state": self.signatures[pr]}

        def ship(argv):
            pr = int(argv[argv.index("--pr") + 1])
            self.events.append(("ship", pr))
            if answers := self.answers.get(pr):
                return answers.pop(0)
            self.merged.append(pr)
            self.pulls[pr] = pull(MERGE if pr == 7 else LAST)
            return 0, ""

        self.deps.pull.side_effect, self.deps.request_signature.side_effect = read, sign
        self.deps.ship.side_effect = ship

    def pause(self, seconds):
        self.sleeps.append(seconds)
        self.events.append(("pause", seconds))
        self.now += seconds
        if change := self.on_pause.get(len(self.sleeps)):
            change()

    def waiting_phase(self, status, reason, *, wait_seconds=60, sleep=None):
        return self.phase(status, reason, wait_seconds=wait_seconds, poll_seconds=10,
                          monotonic=lambda: self.now, sleep=sleep or self.pause)

    def add_second_child(self):
        self.journal["children"].append(dict(self.child, child_run="c2", task="b", pr=8))
        self.review()
        self.review("c2-rev")

    def test_ship_busy_twice_then_merges(self):
        self.review()
        self.world()
        self.answers[7] = [BUSY, (1, "notice\nworkro-ship: ship_busy\n")]
        result = self.waiting_phase("done", "ok")
        attempt = [("pull", 7), ("signature", 7), ("ship", 7), ("pull", 7)]
        self.assertEqual(self.events, [*attempt, ("pause", 10.0), *attempt, ("pause", 10.0), *attempt])
        self.assertEqual((self.merged, result["updates"]["merges"]), ([7], {"7": MERGE}))
        self.deps.deploy.assert_called_once()

    def test_ship_busy_uses_the_module_interval_and_limit(self):
        self.review()
        self.world()
        self.answers[7] = [BUSY] * 9
        with (patch.object(entry_ship, "SIGNATURE_WAIT_SECONDS", 7.0), patch.object(entry_ship, "SIGNATURE_POLL_SECONDS", 3.0),
              patch.object(entry_ship, "_monotonic", lambda: self.now), patch.object(entry_ship, "_sleep", self.pause)):
            self.phase("refused", BUSY_REASON)
        self.assertEqual((self.sleeps, self.deps.ship.call_count), ([3.0, 3.0, 1.0], 3))

    def test_ship_busy_until_the_shared_deadline(self):
        def oversleep(seconds):
            self.pause(seconds + 0.1)

        def slow_ship(seconds):
            def ship(_):
                self.now += seconds
                return BUSY
            return ship

        self.review()
        cases = (  # name, limit, first signature, sleep, ship seconds, pauses, ship calls
            ("whole limit", 25, "signed", None, 0, [10.0, 10.0, 5.0], 3),
            ("signature wait counts", 25, "awaiting_signature", None, 0, [10.0, 10.0, 5.0], 2),
            ("pause crosses", 10, "signed", oversleep, 0, [10.1], 1),
            ("ship time counts", 25, "signed", None, 8, [10.0], 2),
            ("no time left", 25, "signed", None, 25, [], 1),
            ("zero limit", 0, "signed", None, 0, [], 1),
        )
        for name, limit, signature, sleep, seconds, pauses, calls in cases:
            with self.subTest(name=name):
                self.world()
                self.signatures[7] = signature
                self.on_pause[1] = lambda: self.signatures.update({7: "signed"})
                self.deps.ship.reset_mock()
                self.deps.ship.side_effect = slow_ship(seconds)
                result = self.waiting_phase("refused", BUSY_REASON, wait_seconds=limit, sleep=sleep)
                self.assertEqual((result["next_command"], result["updates"]["merges"]), ("workro resume --run r1", {}))
                self.assertEqual((self.sleeps, self.deps.ship.call_count), (pauses, calls))
                if pauses and not seconds:  # The last pause reached the deadline, so nothing was read after it.
                    self.assertEqual(self.events[-1], ("pause", pauses[-1]))
                self.deps.deploy.assert_not_called()

    def test_ship_busy_counts_signature_wait_of_an_earlier_pr(self):
        self.add_second_child()
        self.world(7, 8)
        self.signatures[7] = "awaiting_signature"
        self.on_pause[2] = lambda: self.signatures.update({7: "signed"})
        self.answers[8] = [BUSY] * 9
        result = self.waiting_phase("refused", BUSY_REASON, wait_seconds=35)
        self.assertEqual((self.sleeps, self.merged), ([10.0, 10.0, 10.0, 5.0], [7]))
        self.assertEqual(self.events.count(("ship", 8)), 2)
        self.assertEqual((result["next_command"], result["updates"]["merges"]), ("workro resume --run r1", {"7": MERGE}))
        self.deps.deploy.assert_not_called()

    def test_signature_disappears_during_ship_busy_wait(self):
        self.review()
        for returns in (True, False):
            with self.subTest(returns=returns):
                self.world()
                self.deps.deploy.reset_mock()
                self.answers[7] = [BUSY]
                self.on_pause[1] = lambda: self.signatures.update({7: "awaiting_signature"})
                if returns:
                    self.on_pause[2] = lambda: self.signatures.update({7: "signed"})
                    self.waiting_phase("done", "ok", wait_seconds=25)
                    self.assertEqual((self.sleeps, self.merged), ([10.0, 10.0], [7]))
                    self.deps.deploy.assert_called_once()
                else:
                    self.waiting_phase("waiting", "awaiting_signature", wait_seconds=25)
                    self.assertEqual((self.sleeps, self.events.count(("ship", 7))), ([10.0, 10.0, 5.0], 1))
                    self.deps.deploy.assert_not_called()

    def test_pull_request_changes_during_ship_busy_wait(self):
        self.review()
        for info, status, reason, merges in (
            (pull(head=LAST), "refused", "head_moved", {}),
            (pull(closed=True), "refused", "pr_not_open", {}),
            (pull(MERGE), "done", "ok", {"7": MERGE}),
        ):
            with self.subTest(reason=reason):
                self.world()
                self.deps.deploy.reset_mock()
                self.answers[7] = [BUSY]
                self.on_pause[1] = lambda: self.pulls.update({7: info})
                result = self.waiting_phase(status, reason)
                self.assertEqual(result["updates"]["merges"], merges)
                self.assertEqual((self.sleeps, self.events.count(("ship", 7)), self.merged), ([10.0], 1, []))
                self.assertEqual(self.deps.deploy.call_count, len(merges))

    def test_later_pull_request_turns_bad_during_ship_busy_wait(self):
        self.add_second_child()
        for reason, change in (
            ("pr_not_open", lambda: self.pulls.update({8: pull(closed=True)})),
            ("head_moved", lambda: self.pulls.update({8: pull(head=LAST)})),
            ("rejected", lambda: self.signatures.update({8: "rejected"})),
        ):
            with self.subTest(reason=reason):
                self.world(7, 8)
                self.answers[7] = [BUSY]
                self.on_pause[1] = change
                result = self.waiting_phase("refused", reason)
                self.assertEqual(result["updates"]["merges"], {})
                self.assertEqual((self.sleeps, self.events.count(("ship", 7)), self.merged), ([10.0], 1, []))
                self.assertEqual(self.deps.notify.call_args.args[1]["pr"], 8)
        self.deps.deploy.assert_not_called()

    def test_other_ship_results_do_not_wait(self):
        self.review()
        for answer, reason in (
            ((1, "workro-ship: gate_failed\n"), "ship_refused: workro-ship: gate_failed"),
            ((1, "workro-ship: denylist_hit ship_busy\n"), "ship_refused: workro-ship: denylist_hit ship_busy"),
            ((1, "workro-ship: ship_busy later\n"), "ship_refused: workro-ship: ship_busy later"),
            ((1, "workro-ship: ship_busy\nworkro-ship: main_moved\n"), "ship_refused: workro-ship: main_moved"),
            ((1, ""), "ship_refused"),
            ((0, "workro-ship: ship_busy\n"), "missing_merge"),
        ):
            with self.subTest(answer=answer):
                self.world()
                self.answers[7] = [answer]
                self.waiting_phase("refused", reason)
                self.assertEqual((self.sleeps, self.events.count(("ship", 7))), ([], 1))
        self.deps.deploy.assert_not_called()

    def test_ship_busy_with_pull_request_already_merged_does_not_wait(self):
        self.review()
        self.world()
        self.deps.ship.side_effect = lambda _: self.pulls.update({7: pull(MERGE)}) or BUSY
        self.assertEqual(self.waiting_phase("done", "ok")["updates"]["merges"], {"7": MERGE})
        self.assertEqual((self.sleeps, self.deps.ship.call_count), ([], 1))
        self.deps.deploy.assert_called_once()

    def test_ship_busy_at_second_pull_request(self):
        self.add_second_child()
        self.world(7, 8)
        self.answers[8] = [BUSY]
        result = self.waiting_phase("done", "ok")
        self.assertEqual((self.sleeps, self.merged), ([10.0], [7, 8]))
        self.assertEqual([event for event in self.events if event[0] == "ship"], [("ship", 7), ("ship", 8), ("ship", 8)])
        self.assertEqual(result["updates"]["merges"], {"7": MERGE, "8": LAST})
        self.deps.deploy.assert_called_once()

    def test_stop_during_ship_busy_wait_and_old_refusal_resume(self):
        class _Kill(BaseException):
            pass

        def kill():
            raise _Kill()

        self.review()
        self.world()
        self.answers[7] = [BUSY]
        self.on_pause[1] = kill
        with self.assertRaises(_Kill):
            entry_ship.run(self.run_dir, self.journal, deps=self.deps, wait_seconds=60, poll_seconds=10,
                           monotonic=lambda: self.now, sleep=self.pause)
        self.assertEqual(self.merged, [])
        self.deps.deploy.assert_not_called()
        self.assertEqual(self.waiting_phase("done", "ok")["updates"]["merges"], {"7": MERGE})
        self.assertEqual((self.sleeps, self.merged), ([10.0], [7]))
        self.deps.deploy.assert_called_once()

        old_dir = self.run_dir / "old"
        old_dir.mkdir()
        self.world()
        self.deps.deploy.reset_mock()
        self.journal.update(phase="ship", status="refused", reason=BUSY_REASON, next_command="workro resume --run r1")
        result = entry_ship.run(old_dir, self.journal, deps=self.deps, wait_seconds=60, poll_seconds=10,
                                monotonic=lambda: self.now, sleep=self.pause)
        self.assertEqual((result["status"], result["reason"], result["updates"]["merges"]), ("done", "ok", {"7": MERGE}))
        self.assertEqual((self.sleeps, self.merged), ([], [7]))
        self.deps.deploy.assert_called_once()

    def test_ship_busy_retry_uses_only_reads_after_the_pause(self):
        self.add_second_child()
        self.world(7, 8)
        self.answers[7] = [BUSY]
        main, seen = [BASE], []
        serve = self.deps.ship.side_effect

        def ship(argv):
            seen.append((main[0], list(argv)))
            return serve(argv)

        def move_main():
            main[0] = LAST
            Path(self.child["spec"]).write_text(json.dumps({"allowed_files": ["src/c"]}), encoding="utf-8")
            self.review(attempt=2)

        self.deps.ship.side_effect = ship
        self.on_pause[1] = move_main
        self.waiting_phase("done", "ok")
        args = lambda files, verdict: ["--repo", REPO, "--pr", "7", "--head", HEAD, "--base-sha", BASE, "--risk", "normal",
                                       "--engine-state-dir", str(self.engine),
                                       *(part for name in files for part in ("--allowed-file", name)), "--verdict", verdict]
        self.assertEqual(seen[:2], [(BASE, args(["src/a", "src/b"], "c1-rev-1.json")), (LAST, args(["src/c"], "c1-rev-2.json"))])
        start = self.events.index(("pause", 10.0)) + 1
        self.assertEqual(self.events[start:self.events.index(("ship", 7), start) + 1],
                         [("pull", 7), ("signature", 7), ("pull", 8), ("signature", 8), ("pull", 7), ("signature", 7), ("ship", 7)])
        self.assertEqual((self.sleeps, self.merged), ([10.0], [7, 8]))
