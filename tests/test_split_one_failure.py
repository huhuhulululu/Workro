"""One failed start, read, git command or lock in the split does not end the run for good."""
from __future__ import annotations

import errno
import json
import subprocess
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock

from tests import test_s1b_go as go_harness, test_s1b_split_worker as harness
from tests._helpers_intake_split import _task
from workro import exec_local, host_reservations, intake_split, scopecheck, split_worker

_REFUSED = (1, json.dumps({"ok": False, "error": {
    "code": "runtime_unavailable", "message": "Could not read Orca runtime metadata"}}), "")
_SPECS = ["alpha.json", "alpha.md", "beta.json", "beta.md"]


def _failing_git(step, failures, returncode=128):
    """Replace the subprocess module of the scope check; ``step`` fails ``failures`` times."""
    calls = []

    def run(argv, **kwargs):
        if step in argv:
            calls.append(argv)
            if len(calls) <= failures:
                return subprocess.CompletedProcess(argv, returncode, b"", b"")
        return subprocess.run(argv, **kwargs)

    return mock.patch.object(scopecheck, "subprocess", SimpleNamespace(run=run)), calls


class SplitOneFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = harness.SplitWorkerTests("test_free_seat_on_first_ask_does_not_sleep")
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.clock = harness._FakeClock()
        self.goal, self.out = self.fx._case("one-failure")
        self.launches = 0
        patcher = mock.patch.object(intake_split, "_sleep", self.clock.sleep)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, *, step=None, answers=(), sleep=None, on_stage=None):
        """Run the split. ``answers`` replaces the first calls of the Orca command ``step``."""
        answers = list(answers)

        def runner(argv, **kwargs):
            self.launches += argv[2] == "worker-start"
            if argv[2] == step and answers:
                answer = answers.pop(0)
                if isinstance(answer, BaseException):
                    raise answer
                return answer
            return exec_local.default_runner(argv, **kwargs)

        source = split_worker.worker_reply_source(self.fx.state, runner=runner if step else None, timeout_s=60.0, poll_s=2.0,
                                                  clock=self.clock, sleep=sleep or self.clock.sleep, on_stage=on_stage)
        code, out, err = self.fx._run(self.goal, self.out, reply_source=source)
        return code, (self.fx._kind(out) if code else None), err

    def _state(self):
        path, = (self.fx.state / "split-workers").glob("*/state.json")
        return json.loads(path.read_text(encoding="utf-8"))

    def _assert_used(self, result, starts=1):
        code, _, err = result
        self.assertEqual((code, len(self.fx._starts()), self.fx._entries()), (0, starts, {}), err)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), _SPECS)

    @contextmanager
    def _busy_lock(self, function, tries):
        """The host lock times out for the first ``tries`` calls of one registry function."""
        real_call, real_lock, calls = getattr(host_reservations, function), host_reservations._host_lock, []

        @contextmanager
        def busy(*_args):
            raise host_reservations.HostReservationError("busy", code="reservation_lock_timeout")
            yield

        def call(*args, **kwargs):
            calls.append(args)
            lock = busy if len(calls) <= tries else real_lock
            with mock.patch.object(host_reservations, "_host_lock", lock):
                return real_call(*args, **kwargs)

        with mock.patch.object(host_reservations, function, call):
            yield calls

    # A
    def test_start_command_that_cannot_be_executed_once_is_tried_again(self) -> None:
        def block(stage, _directory):
            if stage == "intent" and not self.clock.sleeps:
                self.fx.orca.chmod(0o600)

        def pause(seconds):
            self.assertEqual((self._state()["status"], self.fx._entries()), ("closed", {}))
            self.clock.sleep(seconds)
            self.fx.orca.chmod(0o700)

        self._assert_used(self._run(on_stage=block, sleep=pause))
        self.assertEqual((self.clock.sleeps, self._state()["attempt"]), ([2.0], 2))

    def test_failed_fork_is_a_start_that_was_not_made(self) -> None:
        self._assert_used(self._run(step="worker-start", answers=[BlockingIOError(11, "no process")]))
        self.assertEqual(self.launches, 2)

    def test_emfile_enfile_on_worker_start_retries_in_one_run(self) -> None:
        for label, err_no in (("EMFILE", errno.EMFILE), ("ENFILE", errno.ENFILE)):
            with self.subTest(label):
                self.goal, self.out = self.fx._case(label.lower())
                self.launches = 0
                (self.fx.root / "orca-log.jsonl").unlink(missing_ok=True)
                err = OSError(err_no, "too many open files", "/dev/null")
                result = self._run(step="worker-start", answers=[err])
                self._assert_used(result)
                self.assertEqual((self.launches, len(self.fx._starts())), (2, 1))

    # B
    def test_three_readable_refusals_end_the_run_and_a_resume_starts_one_worker(self) -> None:
        code, kind, _ = self._run(step="worker-start", answers=[_REFUSED, (1, "", _REFUSED[1]), _REFUSED])
        self.assertEqual((code, kind, self.launches, self.clock.sleeps), (1, "split_start_failed", 3, [2.0, 2.0]))
        self.assertEqual((self._state()["status"], self.fx._entries(), self.fx._starts()), ("closed", {}, []))
        self._assert_used(self._run())
        self.assertEqual(self._state()["attempt"], 4)

    def test_start_tries_stay_inside_the_seat_limit(self) -> None:
        def slow(seconds):
            self.clock.sleep(seconds + 100)

        code, kind, _ = self._run(step="worker-start", answers=[_REFUSED] * 3, sleep=slow)
        self.assertEqual((code, kind, self.launches, self._state()["status"]), (1, "split_start_failed", 1, "closed"))

    def test_busy_lock_after_a_refused_start_still_frees_its_seat(self) -> None:
        with self._busy_lock("release", 1):
            result = self._run(step="worker-start", answers=[_REFUSED])
        self._assert_used(result)

    # C
    def test_start_without_proof_stays_unknown_also_after_a_resume(self) -> None:
        with_id = json.dumps({"ok": False, "error": {"data": {"details": {"dispatchId": "ctx_1"}}}})
        cases = {
            "time limit": subprocess.TimeoutExpired("orca", 60, output=_REFUSED[1].encode()),
            "other os error": OSError(5, "read failed"),
            "unreadable": (1, "not json", ""),
            "empty": (0, "", ""),
            "signal": (-9, _REFUSED[1], ""),
            "not a refusal": (1, json.dumps({"ok": True}), ""),
            "refusal with dispatch id": (1, with_id, ""),
            "refusal with a result": (1, json.dumps({"ok": False, "result": {"dispatch": {"id": "ctx_1"}}}), ""),
        }
        for name, answer in cases.items():
            with self.subTest(name):
                self.goal, self.out = self.fx._case(name.replace(" ", "-"))
                self.launches = 0
                # One seat per case: an unknown start keeps its seat, as before.
                (self.fx.cfg / host_reservations.REGISTRY_FILENAME).unlink(missing_ok=True)
                for _ in range(2):
                    code, kind, _ = self._run(step="worker-start", answers=[answer])
                    self.assertEqual((code, kind, self.launches), (1, "split_start_unknown", 1))
        self.assertEqual((self.fx._starts(), self.clock.sleeps), ([], []))

    def test_refusal_with_an_empty_dispatch_id_is_proof(self) -> None:
        answer = (1, json.dumps({"ok": False, "dispatchId": None, "error": {"code": "invalid_request"}}), "")
        self._assert_used(self._run(step="worker-start", answers=[answer]))

    def test_orca_error_answers_distinguish_unknown_from_refusal(self) -> None:
        cases = (
            ("sent timeout with request id", {"ok": False, "error": {
                "code": "runtime_timeout", "message": "Timed out waiting for Orca runtime response",
                "data": {"requestSent": True, "orchestrationRequestId": "req_1",
                         "recovery": {"disposition": "outcome_unknown"}}}}, 1, True),
            ("timeout with requestSent false", {"ok": False, "error": {
                "code": "runtime_timeout", "message": "Timed out connecting to Orca runtime",
                "data": {"requestSent": False}}}, 3, False),
            ("closed connection", {"ok": False, "error": {
                "code": "runtime_unavailable",
                "message": "Orca closed the connection before responding. Inspect status."}}, 1, True),
            ("changed runtime", {"ok": False, "error": {
                "code": "runtime_unavailable",
                "message": "The Orca runtime changed while the request was in flight."}}, 1, True),
            ("invalid frame", {"ok": False, "error": {
                "code": "invalid_runtime_response",
                "message": "Invalid frame from Orca runtime"}}, 1, True),
            ("unreadable metadata", {"ok": False, "error": {
                "code": "runtime_unavailable",
                "message": "Could not read Orca runtime metadata"}}, 3, False),
            ("unknown code with ok false", {"ok": False, "error": {
                "code": "unexpected_error",
                "message": "Unhandled error"}}, 1, True),
        )
        for name, payload, starts, seat_held in cases:
            with self.subTest(name):
                self.goal, self.out = self.fx._case(name.replace(" ", "-"))
                self.launches = 0
                self.clock.sleeps.clear()
                (self.fx.cfg / host_reservations.REGISTRY_FILENAME).unlink(missing_ok=True)
                answer = (1, json.dumps(payload), "")
                code, kind, _ = self._run(step="worker-start", answers=[answer] * 3)
                expected_kind = "split_start_unknown" if seat_held else "split_start_failed"
                self.assertEqual((code, kind, self.launches, bool(self.fx._entries())),
                                 (1, expected_kind, starts, seat_held))

    # D
    def test_two_failed_inbox_reads_use_the_same_worker(self) -> None:
        for name, answers in (("exit", [(1, "", ""), (0, "torn", "")]),
                              ("refusal", [_REFUSED, subprocess.TimeoutExpired("orca", 1)])):
            with self.subTest(name):
                self.goal, self.out = self.fx._case(name)
                self.clock.sleeps.clear()
                before = len(self.fx._starts())
                self._assert_used(self._run(step="inbox", answers=answers), before + 1)
                self.assertEqual(self.clock.sleeps, [2.0, 2.0])

    def test_inbox_unread_until_the_limit_keeps_the_attempt_for_a_resume(self) -> None:
        code, kind, _ = self._run(step="inbox", answers=[(1, "", "")] * 100)
        self.assertEqual((code, kind, self.clock.sleeps), (1, "split_inbox_unreadable", [2.0] * 30))
        self.assertEqual((self._state()["status"], len(self.fx._starts())), ("running", 1))
        self.assertFalse(any("worker-stop" in entry["argv"] for entry in self.fx._log()))
        self._assert_used(self._run())

    def test_limit_that_ends_before_the_first_inbox_read_keeps_the_attempt(self) -> None:
        real = exec_local._read_orca_worker_stopped

        def slow_show(*args, **kwargs):
            self.clock.now += 100
            return real(*args, **kwargs)

        with mock.patch.object(exec_local, "_read_orca_worker_stopped", slow_show):
            code, kind, _ = self._run()
        self.assertEqual((code, kind, self._state()["status"]), (1, "split_inbox_unreadable", "running"))
        self._assert_used(self._run())

    def test_good_read_without_the_done_message_is_final_for_the_attempt(self) -> None:
        empty = (0, json.dumps({"ok": True, "result": {"messages": []}}), "")
        code, kind, _ = self._run(step="inbox", answers=[empty])
        self.assertEqual((code, kind, self.clock.sleeps, self._state()["status"]), (1, "split_worker_failed", [], "closed"))

    # E
    def test_one_failed_git_command_does_not_refuse_the_plan(self) -> None:
        self.assertEqual(intake_split._SCOPE_PAUSE_S, split_worker.DEFAULT_POLL_S)
        for step in ("--show-toplevel", "--verify", "ls-tree", "cat-file"):
            with self.subTest(step):
                self.goal, self.out = self.fx._case(step.strip("-"))
                self.fx._set_orca("ok", plan={"tasks": [_task("alpha", ["src/pkg/alpha.py"], prompt="Add `new_name`."),
                                                        _task("beta", ["src/pkg/beta.py"])]})
                self.clock.sleeps.clear()
                before = len(self.fx._starts())
                patcher, _ = _failing_git(step, 1)
                with patcher:
                    self._assert_used(self._run(), before + 1)
                self.assertEqual(self.clock.sleeps, [2.0])

    def test_outside_reference_wins_over_a_failed_git_command(self) -> None:
        answers = {"a": ("git failed", intake_split._GIT_FAILED), "b": ("outside", scopecheck.EXIT_OUTSIDE)}
        plan = {"tasks": [{"id": name, "task_prompt": name, "allowed_files": []} for name in answers]}
        with mock.patch.object(scopecheck, "check_intake_scope", side_effect=lambda text, *_a, **_k: answers[text]):
            with self.assertRaises(intake_split.SplitRefused) as caught:
                intake_split._check_scope(plan, "repo", "0" * 40)
        self.assertEqual((caught.exception.kind, self.clock.sleeps), ("scope", []))
        self.assertNotIn("git failed", caught.exception.message)

    def test_inputs_that_can_never_pass_are_refused_at_once(self) -> None:
        plain = self.fx.root / "plain"
        plain.mkdir()
        plan = {"tasks": [{"id": "a", "task_prompt": "Add `x`.", "allowed_files": ["src/a.py"]}]}
        for name, repo, base in (("no repository", plain, self.fx.base), ("no commit", self.fx.repo, "f" * 40)):
            with self.subTest(name), self.assertRaises(intake_split.SplitRefused) as caught:
                intake_split._check_scope(plan, str(repo), base)
            self.assertEqual((caught.exception.kind, self.clock.sleeps), ("scope", []))

    # F
    def test_busy_host_lock_is_waited_for_like_a_full_pool(self) -> None:
        with self._busy_lock("reserve", 2) as calls:
            result = self._run()
        self._assert_used(result)
        self.assertEqual((len(calls), self.clock.sleeps), (3, [2.0, 2.0]))

    def test_host_lock_busy_up_to_the_deadline_starts_nothing(self) -> None:
        with self._busy_lock("reserve", 1000):
            code, kind, _ = self._run()
        self.assertEqual((code, kind, self.clock.sleeps, self.fx._starts()), (1, "reservation_lock_timeout", [2.0] * 30, []))
        self._assert_used(self._run())

    def test_host_lock_busy_when_the_seat_is_given_back(self) -> None:
        with self._busy_lock("release", 1) as calls:
            result = self._run()
        self._assert_used(result)
        self.assertEqual((len(calls), self.clock.sleeps), (2, [2.0]))

    def test_seat_is_offered_back_five_more_times_then_by_a_resume(self) -> None:
        with self._busy_lock("release", 1000) as calls:
            code, kind, _ = self._run()
        self.assertEqual((code, kind, len(calls), self.clock.sleeps), (1, "reservation_lock_timeout", 6, [2.0] * 5))
        self.assertEqual(self._state()["status"], "released")
        self._assert_used(self._run())


class GoScopeUnverifiedTests(unittest.TestCase):
    """The same run of ``workro go`` keeps its finished plan when git fails in the scope check."""

    def _fixture(self, cls, test):
        cls.setUpClass()
        self.addCleanup(cls.doClassCleanups)
        fx = cls(test)
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        self.sleeps = []
        for patcher in (mock.patch.object(intake_split, "_sleep", self.sleeps.append),
                        mock.patch.object(go_harness.entry, "_drive", self._stop)):
            patcher.start()
            self.addCleanup(patcher.stop)
        return fx

    @staticmethod
    def _stop(_run_dir, _journal, *, deps):
        return dict(phase="drive", status="waiting", reason="stop_before_drive", next_command="", updates={})

    def _refuse_then_resume(self, fx, goal):
        patcher, calls = _failing_git("ls-tree", 1000)
        with patcher:
            rc, doc, _, err = fx._go(goal, "--repo", go_harness.REPO)
        self.assertEqual((rc, doc["phase"], doc["reason"], len(calls), self.sleeps), (1, "split", "scope_unverified", 3, [2.0, 2.0]), err)
        self.assertIn(f"--resume {doc['run']}", doc["next_command"])
        starts = len(fx._orca_starts())
        _, resumed, _, err = fx._run_next(doc)
        self.assertEqual((resumed["run"], resumed["reason"], len(fx._orca_starts())), (doc["run"], "stop_before_drive", starts), err)
        return starts

    def test_resume_checks_the_finished_reply_without_a_new_worker(self) -> None:
        fx = self._fixture(go_harness.GoEndToEndTests, "test_goal_write_failure_returns_go_result")
        self.assertEqual(self._refuse_then_resume(fx, "Update alpha."), 1)
        # Both replies refer to a symbol outside the task. Resume keeps the final refusal.
        self.sleeps.clear()
        fx._set_orca({"tasks": [_task("alpha", ["src/pkg/alpha.py"], prompt="Inline `beta_only` into alpha.")]})
        _, first, _, _ = fx._go("Bad scope.", "--repo", go_harness.REPO)
        _, second, _, _ = fx._go("--resume", first["run"])
        self.assertEqual((first["reason"], second, self.sleeps, len(fx._orca_starts())), ("scope", first, [], 3))
        self.assertNotIn("--resume", first["next_command"])

    def test_second_missing_estimate_ends_the_run_and_asks_for_a_new_go(self) -> None:
        fx = self._fixture(go_harness.GoEndToEndTests, "test_goal_write_failure_returns_go_result")
        task = _task("alpha", ["src/pkg/alpha.py"])
        del task["est_lines"]
        fx._set_orca({"tasks": [task]})
        rc, first, _, err = fx._go("No estimate.", "--repo", go_harness.REPO)
        self.assertEqual((rc, first["phase"], first["reason"], len(fx._orca_starts())), (1, "split", "missing_est_lines", 2), err)
        self.assertNotIn("--resume", first["next_command"])
        _, second, _, _ = fx._go("--resume", first["run"])
        self.assertEqual((second, len(fx._orca_starts())), (first, 2))

    def test_complete_order_is_checked_again_without_asking_a_model(self) -> None:
        fx = self._fixture(go_harness.GoEndToEndTests, "test_goal_write_failure_returns_go_result")
        order = "\n".join(["Update alpha", "This is one task. Do not split it.", f"Tier: normal. Repo: {go_harness.REPO}.",
                           "Allowed files: src/pkg/alpha.py", "Verify: python3 scripts/leak_scan.py",
                           "Size: about 40 lines"])
        self.assertEqual(self._refuse_then_resume(fx, order), 0)


if __name__ == "__main__":
    unittest.main()
