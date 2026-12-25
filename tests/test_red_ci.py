"""Unit tests for waiting on the full GitHub CI and for reading the logs of its failed jobs."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from workro import accept_policy, accept_remote, red_ci, ship

TIP = "a" * 40
PR = 7
NODE = "PR_node_7"
RUN = 500
FLAG = ("--allow-escape-sequences",)
RED = ship.Refused("required_check_failed")
GREEN = ["test (ubuntu-latest, py3.12) 10s", "test (ubuntu-latest, py3.9) 10s"]
UNREAD = ship.ReadFailed("ci_log_unread", "no_answer")


def accepted_result():
    return accept_remote._remote_decision(
        "ok", base_sha="b" * 40, tip_sha=TIP, diff_sha256="c" * 64, verify_commands_run=2, verify_exit_code=0)


def check_run(job_id, conclusion="FAILURE", *, required=False, name="part (py3.9, 1)"):
    return {"__typename": "CheckRun", "name": name, "status": "COMPLETED", "conclusion": conclusion,
            "isRequired": required, "databaseId": job_id}


def required_run(job_id=101, conclusion="FAILURE"):
    return check_run(job_id, conclusion, required=True, name="test (ubuntu-latest, py3.9)")


def pytest_log(test, *, failures=True, bulk=0):
    """A job log as GitHub stores it: byte order mark, time stamps, and lines around the pytest report."""
    lines = ["setup"]
    if failures:
        lines.append("=================== FAILURES ===================")
        lines += [f"\x1b[31mE   trace {number}\x1b[0m of {test}" for number in range(bulk)]
        lines.append("=========== short test summary info ============")
    lines += [f"FAILED tests/test_mod.py::{test} - AssertionError", "1 failed in 0.10s", "cleanup"]
    return "\ufeff" + "".join(f"2026-01-01T00:00:01.1234567Z {line}\n" for line in lines)


class FakeHosted:
    repo = "org/product"
    host = "example.invalid"
    env = {"GH_TOKEN": "stub"}

    def __init__(self):
        self.answers = [RED]  # The last answer repeats.
        self.contexts = [required_run()]
        self.job = {"head_sha": TIP, "run_id": RUN, "run_attempt": 1}
        self.run = {"status": "completed", "run_attempt": 1}
        self.on_rerun = lambda: None
        self.asked = 0
        self.reruns = 0

    def checks(self, task):
        assert (task.pr, task.head) == (PR, TIP)
        self.asked += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def pull_info(self, number):
        assert number == PR
        return {"node_id": NODE}

    def check_contexts(self, head, node_id):
        assert (head, node_id) == (TIP, NODE)
        yield {"__typename": "StatusContext", "context": "other", "state": "FAILURE", "isRequired": False}
        yield from self.contexts

    def api(self, endpoint, body=None, *, reason):
        if endpoint == f"actions/runs/{RUN}/rerun":
            assert body == {}
            self.reruns += 1
            self.on_rerun()
            return {}
        assert body is None
        if endpoint == f"actions/runs/{RUN}":
            return dict(self.run)
        assert endpoint.startswith("actions/jobs/"), endpoint
        return dict(self.job)


class RedCiTests(unittest.TestCase):
    def setUp(self):
        self.hosted = FakeHosted()
        self.result = accepted_result()
        self.now = 0.0
        self.sleeps = []
        self.logs = {}  # job id -> the log, or an answer for each kind of call
        self.reads = []
        self.stderr = io.StringIO()
        for patcher in (
            mock.patch.object(red_ci, "time", mock.Mock(monotonic=lambda: self.now, sleep=self._sleep)),
            mock.patch.object(ship, "read_command", self._read_command),
            mock.patch("sys.stderr", self.stderr),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def _read_command(self, argv, reason, *, env):
        job_id = int(argv[2].split("/")[-2])
        self.assertEqual(argv[:5], ["gh", "api", f"repos/org/product/actions/jobs/{job_id}/logs",
                                    "--hostname", "example.invalid"])
        self.assertIs(env, self.hosted.env)
        flags = tuple(argv[5:])
        self.reads.append((job_id, flags))
        log = self.logs[job_id]
        answer = log[flags] if isinstance(log, dict) else log
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def _settle(self):
        return red_ci.settle(self.hosted, PR, self.result)

    def _second_red(self, logs, *contexts):
        """Settle a required job that is red in attempt 2, next to the given other jobs."""
        self.hosted.job["run_attempt"] = 2
        self.hosted.contexts = [required_run(), *contexts]
        self.logs = {101: "a part job failed\n", **logs}
        return self._settle()

    def _assert_ended_at_once(self):
        self.assertEqual((self.sleeps, self.hosted.asked, self.hosted.reruns), ([], 1, 0))

    def test_green_at_once_returns_same_result(self):
        self.hosted.answers = [GREEN]
        self.assertIs(self._settle(), self.result)
        self._assert_ended_at_once()

    def test_no_rerun_while_run_not_completed(self):
        self.hosted.run["status"] = "in_progress"
        self.hosted.answers = [RED, RED, RED, GREEN]
        self.assertIs(self._settle(), self.result)
        self.assertEqual((self.hosted.reruns, self.sleeps), (0, [30, 30, 30]))

    def test_first_red_reruns_once_and_ignores_old_jobs(self):
        self.hosted.answers = [RED, RED, RED, None, GREEN]
        self.assertIs(self._settle(), self.result)
        # The look right after the request comes without a pause.
        self.assertEqual((self.hosted.reruns, self.sleeps, self.reads), (1, [30, 30, 30], []))
        self.assertEqual(self.stderr.getvalue().count("requesting one rerun"), 1)

    def _first_red(self, logs, *contexts):
        """Set up a first red: both required jobs, whose logs name no test, next to the given part jobs."""
        self.hosted = FakeHosted()
        self.hosted.contexts = [required_run(), check_run(102, required=True, name="test (ubuntu-latest, py3.12)"),
                                *contexts]
        self.logs = {101: "a part job failed\n", 102: "a part job failed\n", **logs}
        self.sleeps, self.reads, self.now = [], [], 0.0

    def test_first_red_with_one_test_in_two_versions_ends_at_once(self):
        lines = ["FAILED tests/test_mod.py::test_both - AssertionError: old",
                 "FAILED tests/test_mod.py::test_both - AssertionError: new",
                 "FAILED tests/test_mod.py::test_other - KeyError"]
        self._first_red({201: lines[0] + "\n", 202: "\n".join(lines[1:]) + "\n"},
                        check_run(201), check_run(202, name="part (py3.12, 1)"))
        self.hosted.run["status"] = "in_progress"
        res = self._settle()
        self.assertEqual((res.reason, res.accepted), ("verify_failed", False))
        self.assertEqual(res.decision["verify_failure_summary"]["lines"], lines)
        self.assertEqual(self.reads, [(job_id, FLAG) for job_id in (101, 102, 201, 202)])
        self._assert_ended_at_once()
        self.hosted.job["run_attempt"] = 2
        self.assertEqual(self._settle().decision, res.decision)

    def test_first_red_matches_suite_error_before_serial_failures(self):
        common = "ERROR tests/test_mod.py::test_common - RuntimeError: setup"
        serial = "FAILED tests/test_workro_run.py::test_serial - AssertionError"
        self._first_red({201: f"{common}\n=== FAILURES ===\n{serial}\n", 202: common + "\n"},
                        check_run(201), check_run(202, name="part (py3.12, 1)"))
        self.hosted.answers = [RED, GREEN]
        res = self._settle()
        self.assertEqual((res.reason, res.accepted), ("verify_failed", False))
        self._assert_ended_at_once()
        self.assertEqual(self.reads, [(job_id, FLAG) for job_id in (101, 102, 201, 202)])
        self.assertEqual(res.decision["verify_failure_summary"]["lines"], [serial, common])

    def test_file_that_cannot_be_loaded_goes_back_with_its_import_error(self):
        log = "\ufeff" + "".join(f"2026-01-01T00:00:01.1234567Z {line}\n" for line in (
            "tests/test_good.py::test_ok",
            "",
            "==================================== ERRORS ====================================",
            "______________________ ERROR collecting tests/test_bad.py ______________________",
            "ImportError while importing test module 'tests/test_bad.py'.",
            "tests/test_bad.py:1: in <module>",
            "    from workro import gone",
            "E   ImportError: cannot import name 'gone' from 'workro'",
            "=========================== short test summary info ============================",
            "SKIPPED [1] tests/test_skipped.py:2: synthetic",
            "ERROR tests/test_bad.py",
            "!!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!",
            "1 test collected, 1 error in 0.07s",
            "merge-gate: test collection failed, collected no tests or skipped a module (exit=2)"))
        self._first_red({201: log, 202: log}, check_run(201, name="plan (py3.9)"),
                        check_run(202, name="plan (py3.12)"))
        res = self._settle()
        self.assertEqual((res.reason, res.accepted), ("verify_failed", False))
        self._assert_ended_at_once()
        self.assertEqual(res.decision["verify_failure_summary"]["lines"], ["ERROR tests/test_bad.py"])
        text, _ = accept_policy.format_verify_failure_feedback(res.decision, failed_command=res.failed_command)
        self.assertIn("ImportError: cannot import name 'gone' from 'workro'", text)
        self.assertIn("SKIPPED [1] tests/test_skipped.py:2", text)
        self.assertNotIn("tests/test_good.py", text)

    def test_excerpt_starts_at_the_errors_before_the_failures(self):
        self.logs = {101: "setup\n=== ERRORS ===\nE   RuntimeError: broken fixture\n"
                          "=== FAILURES ===\nE   AssertionError: wrong value\n=== short test summary info ===\n"
                          "FAILED tests/test_mod.py::test_a - AssertionError\nERROR tests/test_mod.py::test_b\n"}
        text = red_ci.failed_tests_text(self.hosted, PR, TIP)
        self.assertIn("RuntimeError: broken fixture", text)
        self.assertIn("AssertionError: wrong value", text)

    def test_first_red_without_agreement_reads_once_and_reruns_when_completed(self):
        same, new = pytest_log("test_same"), "part (py3.12, 1)"
        once = [(201, FLAG), (202, FLAG)]
        for case, log, name, reads in (
            ("different tests", pytest_log("test_different"), new, once),
            ("one version", same, "part (py3.9, 2)", once),
            ("unreadable log", UNREAD, new, [*once, (202, ()), (202, FLAG)]),
            ("macOS job", same, "test (macos-latest, py3.12)", once[:1]),
            ("no version", same, "part (1)", once),
        ):
            for status, reruns, sleeps in (("in_progress", 0, [30, 30]), ("completed", 1, [30])):
                with self.subTest(case=case, status=status):
                    self._first_red({201: same, 202: log}, check_run(201), check_run(202, name=name))
                    self.hosted.run["status"] = status
                    self.hosted.answers = [RED, RED, GREEN]
                    self.assertIs(self._settle(), self.result)
                    self.assertEqual((self.hosted.reruns, self.sleeps, self.hosted.asked), (reruns, sleeps, 3))
                    self.assertEqual(self.reads, [(101, FLAG), (102, FLAG), *reads])

    def test_first_red_log_arriving_at_limit_requests_no_rerun(self):
        def slow_log(*args, **kwargs):
            self.now += 30
            return self._read_command(*args, **kwargs)

        self._first_red({})
        self.hosted.answers = [None] * 89 + [RED]
        with mock.patch.object(ship, "read_command", slow_log):
            self.assertIs(self._settle(), self.result)
        self.assertEqual((self.now, self.hosted.reruns, self.reads), (2700, 0, [(101, FLAG)]))

    def test_request_gets_a_new_limit(self):
        self.hosted.answers = [None] * 80 + [RED] + [None] * 80 + [GREEN]
        self.assertIs(self._settle(), self.result)
        self.assertEqual((self.hosted.reruns, self.now), (1, 160 * 30))
        self.assertNotIn("limit", self.stderr.getvalue())

    def test_rerun_limit_includes_time_waiting_for_the_reply(self):
        def slow_reply():
            self.now += 35

        self.hosted.answers = [None, RED, None]
        self.hosted.on_rerun = slow_reply
        self.assertIs(self._settle(), self.result)
        self.assertEqual((self.hosted.reruns, self.now), (1, 30 + 2700))

    def test_job_or_run_read_past_limit_cannot_start_rerun(self):
        for slow_endpoint in ("actions/jobs/101", f"actions/runs/{RUN}"):
            with self.subTest(slow_endpoint=slow_endpoint):
                self.hosted = FakeHosted()
                self.hosted.answers = [None] * 89 + [RED]
                self.now = 0
                api = self.hosted.api

                def slow_read(endpoint, body=None, *, reason):
                    if endpoint == slow_endpoint:
                        self.now += 35
                    return api(endpoint, body, reason=reason)

                self.hosted.api = slow_read
                self.assertIs(self._settle(), self.result)
                self.assertEqual((self.hosted.reruns, self.hosted.asked, self.now), (0, 90, 2705))

    def test_last_sleep_uses_only_remaining_time(self):
        def pending(task):
            self.now += 1

        self.hosted.checks = pending
        self.assertIs(self._settle(), self.result)
        self.assertEqual((self.now, self.sleeps[-1]), (2700, 2))

    def test_log_arriving_at_limit_cannot_change_the_decision(self):
        def slow_log(*args, **kwargs):
            self.now += 30
            return self._read_command(*args, **kwargs)

        self.hosted.answers = [None] * 89 + [RED]
        with mock.patch.object(ship, "read_command", slow_log):
            res = self._second_red({101: pytest_log("test_late"), 201: UNREAD}, check_run(201))
        self.assertIs(res, self.result)
        self.assertEqual((self.now, self.reads), (2700, [(101, FLAG)]))
        self.assertEqual(self.stderr.getvalue().count("limit"), 1)

    def test_unexpected_check_answers_are_polled_again(self):
        self.hosted.answers = [{}, False, [None], GREEN]
        self.assertIs(self._settle(), self.result)
        self.assertEqual((self.sleeps, self.hosted.reruns), ([30, 30, 30], 0))

    def test_rerun_requires_integer_attempt_one_on_both_job_and_run(self):
        for job, run in ((0, 1), (-1, 1), (True, 1), (1, True), (1, 1.0), (1, 2)):
            with self.subTest(job=job, run=run):
                self.hosted = FakeHosted()
                self.hosted.answers = [RED, GREEN]
                self.hosted.job["run_attempt"] = job
                self.hosted.run["run_attempt"] = run
                self.assertIs(self._settle(), self.result)
                self.assertEqual((self.hosted.reruns, self.hosted.asked), (0, 2))

    def test_lost_rerun_answer_with_attempt_two_still_names_test(self):
        def lost():
            self.hosted.job["run_attempt"] = 2
            raise ship.Refused("ci_rerun_unconfirmed")

        self.hosted.on_rerun = lost
        self.logs = {101: pytest_log("test_after_lost")}
        res = self._settle()
        self.assertEqual((res.reason, self.hosted.reruns, self.sleeps), ("verify_failed", 1, []))
        self.assertIn("test_after_lost", json.dumps(res.decision))

    def test_rerun_that_starts_nothing_ends_at_limit(self):
        def refused():
            raise ship.Refused("ci_rerun_unconfirmed")

        self.hosted.on_rerun = refused
        self.assertIs(self._settle(), self.result)
        self.assertEqual((self.hosted.reruns, self.now, self.reads), (1, 2700, []))
        self.assertEqual(self.stderr.getvalue().count("limit"), 1)

    def test_job_of_other_commit_starts_nothing(self):
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                self.now = 0.0
                self.hosted.job = {"head_sha": "d" * 40, "run_id": RUN, "run_attempt": attempt}
                self.assertIs(self._settle(), self.result)
                self.assertEqual((self.hosted.reruns, self.now, self.reads), (0, 2700, []))

    def test_attempt_two_red_names_test_without_rerun(self):
        res = self._second_red({201: pytest_log("test_marker")}, check_run(201))
        self.assertFalse(res.accepted)
        self.assertEqual((res.reason, res.failed_command), ("verify_failed", "full CI on GitHub"))
        changed = {"accepted", "reason", "verify_commands_run", "verify_exit_code",
                   "verify_failure_summary", "verify_output_tail"}
        self.assertEqual({key: value for key, value in res.decision.items() if key not in changed},
                         {key: value for key, value in self.result.decision.items() if key not in changed})
        self.assertEqual((res.decision["verify_commands_run"], res.decision["verify_exit_code"]), (3, 1))
        self.assertEqual(res.decision["verify_failure_summary"],
                         {"command_index": 3, "lines": ["FAILED tests/test_mod.py::test_marker - AssertionError"]})
        self.assertTrue(res.decision["verify_output_tail"].startswith("=================== FAILURES"))
        self.assertNotIn("1 failed in", res.decision["verify_output_tail"])
        self._assert_ended_at_once()

    def test_failed_reads_before_green_are_no_answer(self):
        self.hosted.answers = [ship.ReadFailed("checks_unverified", "timeout"), ship.Refused("pr_head_mismatch"),
                               KeyError("shape"), GREEN]
        self.assertIs(self._settle(), self.result)
        self.assertEqual((self.sleeps, self.hosted.reruns), ([30, 30, 30], 0))

    def test_unread_check_list_on_red_is_no_answer(self):
        self.hosted.answers = [RED, GREEN]
        self.hosted.pull_info = mock.Mock(side_effect=ship.ReadFailed("pr_unverified", "timeout"))
        self.assertIs(self._settle(), self.result)
        self.assertEqual((self.sleeps, self.hosted.reruns), ([30], 0))

    def test_no_answer_ends_at_limit(self):
        self.hosted.answers = [None]
        self.assertIs(self._settle(), self.result)
        self.assertEqual((self.now, self.hosted.asked), (2700, 90))
        self.assertEqual(self.stderr.getvalue().count("\n"), 1)

    def test_red_macos_job_only_unchanged(self):
        res = self._second_red({301: pytest_log("test_mac")}, check_run(301, name="test (macOS-latest, py3.12)"))
        self.assertIs(res, self.result)
        self.assertEqual(self.reads, [(101, FLAG)])
        self._assert_ended_at_once()

    def test_cancelled_job_unchanged(self):
        res = self._second_red({401: pytest_log("test_cut")}, check_run(401, "CANCELLED"))
        self.assertIs(res, self.result)
        self.assertEqual(self.reads, [(101, FLAG)])
        self._assert_ended_at_once()

    def test_second_red_without_named_test_unchanged(self):
        logs = {
            201: "ERROR: file or directory not found: tests/test_gone.py\n",
            202: "=== FAILURES ===\nFAILED (failures=1): tests/test_mod.py\n  FAILED tests/test_mod.py::test_quoted\n",
        }
        self.assertIs(self._second_red(logs, check_run(201), check_run(202)), self.result)
        self.assertEqual(self.reads, [(101, FLAG), (201, FLAG), (202, FLAG)])
        self._assert_ended_at_once()

    def test_python_extension_must_end_the_path(self):
        log = "ERROR tests/test_client.pyc - Permission denied\nFAILED tests/test_client.py.bak\n"
        self.assertIs(self._second_red({101: log}), self.result)
        self.assertEqual(red_ci.failed_tests_text(self.hosted, PR, TIP), "")
        self.logs = {101: "ERROR tests/test_client.py\n"}
        self.assertIn("ERROR tests/test_client.py", red_ci.failed_tests_text(self.hosted, PR, TIP))

    def test_unreadable_log_unchanged_after_three_tries(self):
        self.assertIs(self._second_red({101: UNREAD}), self.result)
        self.assertEqual(self.reads, [(101, FLAG), (101, ()), (101, FLAG)])
        self.assertEqual(self.stderr.getvalue().count("\n"), 1)
        self._assert_ended_at_once()

    def test_two_red_jobs_name_both_tests(self):
        res = self._second_red({601: pytest_log("test_alpha"), 602: pytest_log("test_beta", failures=False)},
                               check_run(601), check_run(602, name="part (py3.12, 1)"))
        self.assertEqual(res.decision["verify_failure_summary"]["lines"],
                         [f"FAILED tests/test_mod.py::{name} - AssertionError" for name in ("test_alpha", "test_beta")])

    def test_later_error_messages_do_not_displace_an_earlier_test(self):
        noise = "".join(f"ERROR    client:client.py:123 network timeout, retrying {i}\n" for i in range(350))
        logs = {601: pytest_log("test_alpha"),
                602: "= FAILURES =\n" + noise + "FAILED tests/test_mod.py::test_beta - AssertionError\n"}
        res = self._second_red(logs, check_run(601), check_run(602))
        self.assertEqual(res.decision["verify_failure_summary"]["lines"],
                         [f"FAILED tests/test_mod.py::{name} - AssertionError" for name in ("test_alpha", "test_beta")])
        feedback, _ = accept_policy.format_verify_failure_feedback(res.decision, failed_command=res.failed_command)
        current = red_ci.failed_tests_text(self.hosted, PR, TIP)
        for text in (feedback, current):
            self.assertLessEqual(len(text.encode("utf-8")), 4096)
            self.assertIn("tests/test_mod.py::test_alpha", text)
            self.assertIn("tests/test_mod.py::test_beta", text)
            self.assertIn("retrying 349", text)

    def test_long_assertion_keeps_both_test_names_and_the_end_of_the_message(self):
        log = "FAILED tests/test_mod.py::test_beta - " + "长" * 7000 + " end of assertion\n"
        res = self._second_red({601: pytest_log("test_alpha"), 602: log}, check_run(601), check_run(602))
        feedback, _ = accept_policy.format_verify_failure_feedback(res.decision, failed_command=res.failed_command)
        for text in (feedback, red_ci.failed_tests_text(self.hosted, PR, TIP)):
            self.assertLessEqual(len(text.encode("utf-8")), 4096)
            self.assertIn("tests/test_mod.py::test_alpha", text)
            self.assertIn("tests/test_mod.py::test_beta", text)
            self.assertIn("end of assertion", text)

    def test_log_read_without_flag_when_flag_refused(self):
        res = self._second_red({101: {FLAG: UNREAD, (): pytest_log("test_old_gh")}})
        self.assertIn("test_old_gh", json.dumps(res.decision))
        self.assertEqual(self.reads, [(101, FLAG), (101, ())])
        self.assertEqual(self.stderr.getvalue(), "")

    def test_decision_passes_guard_and_long_feedback_is_bounded(self):
        res = self._second_red({801: pytest_log("test_long_one", bulk=300), 802: pytest_log("test_long_two", bulk=300)},
                               check_run(801), check_run(802))
        # The log itself is far longer than the feedback may be.
        self.assertGreater(len(res.decision["verify_output_tail"].encode("utf-8")), 8192)
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(os.path.realpath(tmp))
            path = state_dir / "guard.json"
            path.write_text(json.dumps(res.decision), encoding="utf-8")
            decision = accept_policy.read_verify_guard_decision(str(state_dir), path, TIP)
        self.assertIsNotNone(decision)
        text, _ = accept_policy.format_verify_failure_feedback(decision, failed_command=res.failed_command)
        self.assertLessEqual(len(text.encode("utf-8")), 4096)
        for part in ("full CI on GitHub", "test_long_one", "test_long_two", "trace 299"):
            self.assertIn(part, text)
        for part in ("\x1b", "\ufeff", "2026-01-01T"):
            self.assertNotIn(part, text)

    def test_failed_tests_text_names_first_red_without_wait_or_rerun(self):
        self.logs = {101: pytest_log("test_quick")}
        text = red_ci.failed_tests_text(self.hosted, PR, TIP)
        self.assertIn("tests/test_mod.py::test_quick", text)
        self.assertIn("full CI on GitHub", text)
        self.assertEqual((self.hosted.reruns, self.sleeps, self.reads), (0, [], [(101, FLAG)]))

    def test_failed_tests_text_empty_without_named_test(self):
        for log in ("no tests here\n", UNREAD):
            with self.subTest(log=log):
                self.logs = {101: log}
                self.assertEqual(red_ci.failed_tests_text(self.hosted, PR, TIP), "")
        self.hosted.pull_info = mock.Mock(side_effect=ship.Refused("pr_mismatch"))
        self.assertEqual(red_ci.failed_tests_text(self.hosted, PR, TIP), "")


if __name__ == "__main__":
    unittest.main()
