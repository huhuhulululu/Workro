"""A failed worker-show during the wait for a local worker is a missing observation, not an answer.

Every test drives collect_local of bin/workro-run with scripted commands and a fake clock and pause.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from workro import accept_policy

DRIVER = Path(__file__).resolve().parents[1] / "bin" / "workro-run"
DID = "d-1"
RUNNING = (0, json.dumps({"ok": True, "result": {"state": "running", "runId": "run-1"}}), "")
DONE = (0, json.dumps({"ok": True, "result": {"state": "succeeded", "runId": "run-1"}}), "")
DOWN = (1, "", "synthetic failure")
HANG = "hang"  # runs until its timeout


def refused(error, rc=1):
    return rc, json.dumps({"ok": False, "error": error}), ""


class LocalPollMissingTests(unittest.TestCase):
    def setUp(self):
        self.driver = runpy.run_path(str(DRIVER))["main"].__globals__
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_dir = os.path.realpath(tmp.name)
        self.rfile = Path(self.state_dir, "report.json")
        self.now, self.calls, self.timeouts = 1000.0, [], []

    def sleep(self, seconds):
        self.now += seconds

    def command(self, cmd, env, cwd, timeout, review_time_left):
        """Stands in for run_review_bounded, the one place where the driver starts a child process."""
        verb = cmd[2]
        self.calls.append(verb)
        if verb == "worker-show":
            self.timeouts.append(timeout)
            answer = self.shows.pop(0) if len(self.shows) > 1 else self.shows[0]
        elif verb == "inbox":
            payload = {"dispatchId": DID, "taskId": "t-1", "outcome": "succeeded"}
            answer = 0, json.dumps({"ok": True, "result": {"messages": [{"type": "worker_done", "payload": payload}]}}), ""
        elif verb == "worker-stop":
            answer = self.stop
        else:
            self.fail(f"unexpected command {verb}")
        if answer is HANG:
            self.now += timeout
            raise subprocess.TimeoutExpired(cmd, timeout)
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            answer = answer(timeout)
        return subprocess.CompletedProcess(cmd, *answer)

    def collect(self, shows, *, timeout_s=10000.0, poll_s=10.0, stop=(0, "{}", ""), leg=None):
        """Return (result, None) or (None, stderr) of a driver that ended."""
        self.shows, self.stop, self.calls, self.timeouts = list(shows), stop, [], []
        self.start = self.now
        ref = (self.state_dir, "rev-1", 1) if leg is not None else None
        err = io.StringIO()
        with patch.object(accept_policy, "run_review_bounded", self.command), \
                patch.object(self.driver["accept"], "run_review_bounded", self.command), contextlib.redirect_stderr(err):
            try:
                return self.driver["collect_local"]("orca", DID, self.rfile, poll_s, timeout_s, {}, ref,
                                                    leg_deadline_s=leg, clock=lambda: self.now, sleep=self.sleep), None
            except SystemExit as exc:
                self.assertNotIn(exc.code, (0, None))
                return None, err.getvalue()

    def assert_delivered(self, outcome):
        self.assertEqual(outcome, (None, None))
        self.assertEqual(json.loads(self.rfile.read_text())["dispatchId"], DID)
        self.assertEqual(set(self.calls), {"worker-show", "inbox"})

    def test_a_single_failures_between_good_answers_go_on(self):
        failures = [DOWN, (1, "", ""), (0, "", ""), (1, "no json", ""), (0, "no json", ""), HANG,
                    (127, "", "cannot be started"), refused({"code": "runtime_unavailable"}),
                    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid byte"),
                    refused({"code": "environment_not_found"}), refused({"code": "not_found"}),
                    refused({"code": "not_found", "message": "Local environment not found"}),
                    refused({"code": "not_found", "message": "Dispatch not found: d-2"}),
                    (1, "", "dispatch: unknown error")]
        shows = [RUNNING]
        for failure in failures:
            shows += [failure, RUNNING]
        self.assert_delivered(self.collect(shows + [DONE]))
        self.assertEqual(self.calls.count("worker-show"), len(shows) + 1)

    def test_a_hanging_call_is_cut_before_the_budget(self):
        self.assert_delivered(self.collect([HANG, DONE], timeout_s=1000.0))
        self.assertEqual(self.timeouts, [60.0, 60.0])
        self.assertEqual(self.now - self.start, 70.0)

    def test_b_failures_beyond_the_limit_end_with_the_last_reason(self):
        _, err = self.collect([RUNNING, (1, "", "first failure"), *[DOWN] * 10, (3, "", "last failure"), DONE])
        self.assertIn(f"worker-show {DID} failed: last failure", err)
        self.assertIn("Next command: orca orchestration worker-show", err)
        # At 130 s the first failure is 120 s old. No further call should start.
        self.assertEqual((self.now - self.start, set(self.calls)), (130.0, {"worker-show"}))
        self.assertFalse(self.rfile.exists())

    def test_b_hanging_calls_beyond_the_limit_end_with_the_timeout_text(self):
        _, err = self.collect([HANG])
        self.assertIn(f"worker-show {DID} call timed out with", err)
        self.assertEqual(self.calls, ["worker-show"] * 3)
        self.assertEqual(self.timeouts, [60, 60, 40])
        self.assertEqual(self.now - self.start, 180)

    def test_b_long_poll_interval_ends_at_the_missing_deadline(self):
        _, err = self.collect([DOWN, DONE], poll_s=200)
        self.assertIn("synthetic failure", err)
        self.assertEqual((self.now - self.start, self.calls), (120, ["worker-show"]))

    def test_b_unreadable_success_exits_count_as_missing(self):
        for output in ("bad status", "", '{"result": [1]}', '{"result": {"state": " "}}',
                       '{"ok": false, "result": {"state": "succeeded"}}'):
            with self.subTest(output=output):
                _, err = self.collect([(0, output, "")], timeout_s=300)
                self.assertIn(f"worker-show {DID} failed: {output or 'rc=0'}", err)
                self.assertEqual((self.now - self.start, self.calls), (120, ["worker-show"] * 12))

    def test_b_an_unreadable_answer_does_not_start_the_count_again(self):
        _, err = self.collect([*[DOWN] * 6, (0, "no json", ""), DOWN])
        self.assertIn("synthetic failure", err)
        self.assertEqual(self.now - self.start, 120.0)

    def test_c_a_good_answer_starts_the_count_again(self):
        failing = [DOWN] * 11  # 100 s from the first to the last
        self.assert_delivered(self.collect([*failing, RUNNING, *failing, DONE]))
        self.assertEqual(self.calls.count("worker-show"), 24)

    def test_d_the_overall_budget_ends_during_failures(self):
        for failure in (DOWN, HANG):
            with self.subTest(failure=failure):
                _, err = self.collect([RUNNING, failure], timeout_s=50.0)
                self.assertIn(f"timed out waiting for {DID} (state=", err)
                self.assertEqual((self.now - self.start, set(self.calls)), (50.0, {"worker-show"}))

    def test_d_the_review_leg_ends_during_failures(self):
        for failure in (DOWN, HANG):
            with self.subTest(failure=failure):
                self.assertEqual(self.collect([RUNNING, failure], leg=50.0), ("review_leg_timeout", None))
                self.assertEqual((self.now - self.start, self.calls[-1]), (50.0, "worker-stop"))
                self.assertEqual(self.calls.count("worker-stop"), 1)

    def test_d_failed_show_spends_remaining_budget_at_the_missing_deadline(self):
        def fail_after_one_second(timeout):
            self.assertEqual(timeout, 1)
            self.now += 1
            return DOWN

        for leg in (None, 120):
            with self.subTest(leg=leg):
                result, err = self.collect([DOWN, DOWN, fail_after_one_second], leg=leg,
                                           timeout_s=120 if leg is None else 1000, poll_s=59.5)
                self.assertEqual(self.now - self.start, 120)
                if leg is None:
                    self.assertIn(f"timed out waiting for {DID}", err)
                    self.assertEqual(self.calls, ["worker-show"] * 3)
                else:
                    self.assertEqual((result, err), ("review_leg_timeout", None))
                    self.assertEqual(self.calls, ["worker-show"] * 3 + ["worker-stop"])

    def test_d_the_review_time_ends_during_failures(self):
        task = self.driver["_task"]
        self.addCleanup(setattr, task, "review_deadline", None)
        task.review_deadline = self.now + 50.0
        with patch.object(accept_policy.time, "monotonic", lambda: self.now), \
                self.assertRaises(accept_policy.ReviewNeedsHuman):
            self.collect([RUNNING, DOWN])
        self.assertEqual((self.now - self.start, set(self.calls)), (50.0, {"worker-show"}))

    def test_e_a_dispatch_that_does_not_exist_ends_at_once(self):
        for answer in (refused({"code": "dispatch_not_found"}), refused("unknown_dispatch"),
                       refused({"code": "not_found", "message": f"Dispatch not found: {DID}"}),
                       refused({"code": "rejected", "message": f"Dispatch {DID} does not exist"}),
                       refused({"code": "dispatch_not_found"}, rc=0), (1, "", f"error: no such dispatch '{DID}'\n"),
                       (1, "", refused({"code": "dispatch_not_found"})[1])):
            with self.subTest(answer=answer):
                _, err = self.collect([answer])
                self.assertIn(f"worker-show {DID} failed: ", err)
                self.assertEqual(self.calls, ["worker-show"])

    def test_e_a_failed_worker_stop_ends_as_before(self):
        _, err = self.collect([RUNNING], leg=5.0, stop=(1, "", "stop refused"))
        self.assertIn(f"worker-stop {DID} failed: stop refused", err)
        self.assertEqual(self.calls, ["worker-show", "worker-stop"])


if __name__ == "__main__":
    unittest.main()
