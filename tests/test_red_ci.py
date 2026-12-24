"""Unit tests for GitHub CI settle and failure log reading."""
from __future__ import annotations

import io
import json
import unittest
from unittest import mock

from workro import accept, accept_remote, red_ci, ship


REPO = "org/product"
TIP = "a" * 40
PR = 7
NODE = "PR_node_7"


def _ok_result(**extra):
    decision = {
        "accepted": True,
        "reason": "ok",
        "base_sha": "b" * 40,
        "tip_sha": TIP,
        "diff_sha256": "c" * 64,
        "verify_commands_run": 2,
        "verify_exit_code": 0,
    }
    decision.update(extra)
    return accept_remote._remote_decision("ok", **{k: v for k, v in decision.items() if k not in ("accepted", "reason")})


def ubuntu_check(*, job_id, conclusion="SUCCESS", required=True, name="test (ubuntu-latest, py3.9)"):
    return {
        "__typename": "CheckRun",
        "name": name,
        "status": "COMPLETED",
        "conclusion": conclusion,
        "isRequired": required,
        "databaseId": job_id,
        "startedAt": "2026-01-01T00:00:00Z",
        "completedAt": "2026-01-01T00:00:10Z",
    }


def second_ubuntu():
    return ubuntu_check(job_id=102, name="test (ubuntu-latest, py3.12)")


def log_body(*, failures=True, test="test_one", with_bom=False, with_ts=True, escape=False):
    fail_line = f"FAIL: {test} (tests.test_mod.Case)"
    err = f"FAILED (failures=1): tests/test_mod.py::{test}"
    lines = []
    if with_ts:
        lines.append(f"2026-01-01T00:00:01.1234567Z setup\n")
    if failures:
        lines.append("========== FAILURES ==========\n")
        lines.append(fail_line + "\n")
        if escape:
            lines.append("\x1b[31mcolor\x1b[0m\n")
    else:
        lines.append("no useful output\n")
    lines.append(err + "\n")
    raw = "".join(lines)
    if with_bom:
        raw = "\ufeff" + raw
    return raw


class FakeHosted:
    def __init__(self):
        self.repo = REPO
        self.host = "example.invalid"
        self.env = {"GH_TOKEN": "stub"}
        self.checks_results = []
        self.contexts = []
        self.api_map = {}
        self.reruns = []
        self.pull = {"node_id": NODE, "number": PR, "head": {"sha": TIP}}

    def checks(self, task):
        if not self.checks_results:
            raise ship.Refused("required_check_failed")
        item = self.checks_results.pop(0)
        if callable(item):
            item = item()
        if isinstance(item, BaseException):
            raise item
        return item

    def check_contexts(self, head, node_id):
        if head != TIP or node_id != NODE:
            return
        for row in self.contexts:
            yield dict(row)

    def pull_info(self, number):
        if number != PR:
            raise ship.Refused("pr_mismatch")
        return dict(self.pull)

    def api(self, endpoint, body=None, **kwargs):
        if endpoint.startswith("actions/runs/") and endpoint.endswith("/rerun"):
            run_id = int(endpoint.split("/")[2])
            self.reruns.append(run_id)
            handler = self.api_map.get(("rerun", run_id))
            if handler:
                return handler(body)
            return {}
        if body is not None and body != {}:
            raise ship.Refused("unexpected_body")
        handler = self.api_map.get(endpoint)
        if handler is None:
            raise ship.Refused("missing")
        return handler() if callable(handler) else handler


class RedCiTests(unittest.TestCase):
    def setUp(self):
        self.hosted = FakeHosted()
        self.now = 0.0
        self.sleeps = []
        self.log_reads = {}
        self.stderr = io.StringIO()
        self.read_command = mock.Mock(side_effect=self._read_command)
        patchers = (
            mock.patch.object(red_ci, "time", mock.Mock(monotonic=lambda: self.now, sleep=self._sleep)),
            mock.patch.object(ship, "read_command", self.read_command),
            mock.patch("sys.stderr", self.stderr),
        )
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def _read_command(self, argv, reason, *, env, data=None, timeout=None):
        if reason != "ci_log_unread":
            raise ship.ReadFailed(reason, "bad")
        job_part = argv[2].split("/jobs/", 1)[1]
        job_id = int(job_part.split("/", 1)[0])
        mode = tuple(argv[5:]) if len(argv) > 5 else ()
        key = (job_id, mode)
        seq = self.log_reads.setdefault(key, [])
        if not seq:
            raise ship.ReadFailed(reason, "no_answer")
        action = seq.pop(0)
        if isinstance(action, BaseException):
            raise action
        return action

    def _green_pair(self):
        return ["test (ubuntu-latest, py3.9) 10s", "test (ubuntu-latest, py3.12) 10s"]

    def _settle(self, result=None):
        return red_ci.settle(self.hosted, PR, result or _ok_result())

    def test_green_at_once_returns_same_result(self):
        self.hosted.checks_results = [self._green_pair()]
        res = self._settle()
        self.assertTrue(res.accepted)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(self.hosted.reruns, [])

    def test_first_red_reruns_once_when_run_completed(self):
        self.hosted.contexts = [
            ubuntu_check(job_id=101, conclusion="FAILURE"),
            second_ubuntu(),
        ]
        self.hosted.api_map = {
            "actions/jobs/101": {"id": 101, "head_sha": TIP, "run_id": 500, "run_attempt": 1, "name": "test (ubuntu-latest, py3.9)"},
            "actions/runs/500": {"status": "completed", "run_attempt": 1},
        }
        responses = [
            ship.Refused("required_check_failed"),
            ship.Refused("required_check_failed"),
            self._green_pair(),
        ]
        self.hosted.checks_results = responses
        res = self._settle()
        self.assertTrue(res.accepted)
        self.assertEqual(self.hosted.reruns, [500])
        self.assertIn("ci rerun requested", self.stderr.getvalue())
        self.assertGreaterEqual(len(self.sleeps), 1)

    def test_no_rerun_while_run_not_completed(self):
        self.hosted.contexts = [ubuntu_check(job_id=101, conclusion="FAILURE"), second_ubuntu()]
        self.hosted.api_map = {
            "actions/jobs/101": {"id": 101, "head_sha": TIP, "run_id": 500, "run_attempt": 1},
            "actions/runs/500": {"status": "in_progress", "run_attempt": 1},
        }
        self.hosted.checks_results = [ship.Refused("required_check_failed")] * 3 + [self._green_pair()]
        self._settle()
        self.assertEqual(self.hosted.reruns, [])

    def test_old_red_jobs_after_rerun_do_not_rerun_again(self):
        self.hosted.contexts = [
            ubuntu_check(job_id=101, conclusion="FAILURE"),
            second_ubuntu(),
        ]
        self.hosted.api_map = {
            "actions/jobs/101": {"id": 101, "head_sha": TIP, "run_id": 500, "run_attempt": 1},
            "actions/runs/500": {"status": "completed", "run_attempt": 1},
        }
        fail = ship.Refused("required_check_failed")
        self.hosted.checks_results = [fail, fail, self._green_pair()]
        self._settle()
        self.assertEqual(self.hosted.reruns, [500])

    def test_attempt_two_red_names_test_without_rerun(self):
        body = log_body(test="test_marker")
        self.log_reads = {
            (201, ("--allow-escape-sequences",)): [body],
        }
        self.hosted.contexts = [
            ubuntu_check(job_id=201, conclusion="FAILURE"),
            second_ubuntu(),
        ]
        self.hosted.api_map = {
            "actions/jobs/201": {"id": 201, "head_sha": TIP, "run_id": 600, "run_attempt": 2},
        }
        self.hosted.checks_results = [ship.Refused("required_check_failed")]
        res = self._settle()
        self.assertFalse(res.accepted)
        self.assertEqual(res.reason, "verify_failed")
        self.assertEqual(res.decision["verify_commands_run"], 3)
        self.assertEqual(res.failed_command, "full CI on GitHub")
        self.assertEqual(self.hosted.reruns, [])
        self.assertIn("test_marker", json.dumps(res.decision))

    def test_rerun_error_with_attempt_two_still_fails_with_test(self):
        attempts = {"run_attempt": 1}

        def job_api():
            return {"id": 301, "head_sha": TIP, "run_id": 700, "run_attempt": attempts["run_attempt"]}

        self.hosted.contexts = [ubuntu_check(job_id=301, conclusion="FAILURE"), second_ubuntu()]

        def rerun(_body):
            attempts["run_attempt"] = 2
            raise ship.Refused("ci_rerun_unconfirmed")

        self.hosted.api_map = {
            "actions/jobs/301": job_api,
            "actions/runs/700": {"status": "completed", "run_attempt": 1},
            ("rerun", 700): rerun,
        }
        self.log_reads = {(301, ("--allow-escape-sequences",)): [log_body(test="after_lost")]}
        self.hosted.checks_results = [
            ship.Refused("required_check_failed"),
            ship.Refused("required_check_failed"),
        ]
        res = self._settle()
        self.assertEqual(res.reason, "verify_failed")
        self.assertIn("after_lost", json.dumps(res.decision))

    def test_rerun_starts_nothing_ends_at_limit(self):
        red_ci._LIMIT_S = 60
        self.addCleanup(lambda: setattr(red_ci, "_LIMIT_S", 45 * 60))
        self.hosted.contexts = [ubuntu_check(job_id=101, conclusion="FAILURE"), second_ubuntu()]
        self.hosted.api_map = {
            "actions/jobs/101": {"id": 101, "head_sha": TIP, "run_id": 500, "run_attempt": 1},
            "actions/runs/500": {"status": "completed", "run_attempt": 1},
        }
        self.hosted.checks_results = [ship.Refused("required_check_failed")] * 50
        res = self._settle()
        self.assertTrue(res.accepted)
        self.assertIn("limit reached", self.stderr.getvalue())

    def test_wrong_commit_job_starts_no_rerun(self):
        self.hosted.contexts = [ubuntu_check(job_id=101, conclusion="FAILURE"), second_ubuntu()]
        self.hosted.api_map = {
            "actions/jobs/101": {"id": 101, "head_sha": "d" * 40, "run_id": 500, "run_attempt": 1},
            "actions/runs/500": {"status": "completed", "run_attempt": 1},
        }
        red_ci._LIMIT_S = 0
        self.addCleanup(lambda: setattr(red_ci, "_LIMIT_S", 45 * 60))
        self.hosted.checks_results = [ship.Refused("required_check_failed")]
        res = self._settle()
        self.assertTrue(res.accepted)
        self.assertEqual(self.hosted.reruns, [])

    def test_miss_read_and_pr_head_mismatch_unchanged_until_limit(self):
        red_ci._LIMIT_S = 30
        self.addCleanup(lambda: setattr(red_ci, "_LIMIT_S", 45 * 60))
        self.hosted.checks_results = [
            ship.ReadFailed("checks_unverified", "timeout"),
            ship.Refused("pr_head_mismatch"),
            KeyError("shape"),
            self._green_pair(),
        ]
        res = self._settle()
        self.assertTrue(res.accepted)

    def test_red_macos_only_unchanged(self):
        red_ci._LIMIT_S = 30
        self.addCleanup(lambda: setattr(red_ci, "_LIMIT_S", 45 * 60))
        self.hosted.contexts = [
            ubuntu_check(job_id=101, conclusion="FAILURE", name="build (macos-latest)"),
        ]
        self.hosted.checks_results = [ship.Refused("required_check_failed")] * 5 + [self._green_pair()]
        res = self._settle()
        self.assertTrue(res.accepted)

    def test_cancelled_job_without_named_test_unchanged(self):
        body = "cancelled early\n"
        self.log_reads = {(401, ("--allow-escape-sequences",)): [body]}
        self.hosted.contexts = [
            ubuntu_check(job_id=401, conclusion="FAILURE"),
            second_ubuntu(),
        ]
        self.hosted.api_map = {"actions/jobs/401": {"id": 401, "head_sha": TIP, "run_id": 800, "run_attempt": 2}}
        self.hosted.checks_results = [ship.Refused("required_check_failed")]
        res = self._settle()
        self.assertTrue(res.accepted)

    def test_unreadable_log_unchanged_on_second_red(self):
        self.log_reads = {
            (501, ("--allow-escape-sequences",)): [ship.ReadFailed("ci_log_unread", "no_answer")] * 3,
            (501, ()): [ship.ReadFailed("ci_log_unread", "no_answer")] * 3,
        }
        self.hosted.contexts = [ubuntu_check(job_id=501, conclusion="FAILURE"), second_ubuntu()]
        self.hosted.api_map = {"actions/jobs/501": {"id": 501, "head_sha": TIP, "run_id": 900, "run_attempt": 2}}
        self.hosted.checks_results = [ship.Refused("required_check_failed")]
        res = self._settle()
        self.assertTrue(res.accepted)
        self.assertIn("log unread", self.stderr.getvalue())

    def test_two_red_jobs_name_both_tests(self):
        body1 = log_body(test="alpha_test")
        body2 = log_body(test="beta_test")
        self.log_reads = {
            (601, ("--allow-escape-sequences",)): [body1],
            (602, ("--allow-escape-sequences",)): [body2],
        }
        self.hosted.contexts = [
            ubuntu_check(job_id=601, conclusion="FAILURE", name="test (ubuntu-latest, py3.9)"),
            ubuntu_check(job_id=602, conclusion="FAILURE", name="test (ubuntu-latest, py3.12)"),
        ]
        self.hosted.api_map = {
            "actions/jobs/601": {"id": 601, "head_sha": TIP, "run_id": 910, "run_attempt": 2},
            "actions/jobs/602": {"id": 602, "head_sha": TIP, "run_id": 910, "run_attempt": 2},
        }
        self.hosted.checks_results = [ship.Refused("required_check_failed")]
        res = self._settle()
        blob = json.dumps(res.decision)
        self.assertIn("alpha_test", blob)
        self.assertIn("beta_test", blob)

    def test_log_read_without_flag_when_flag_refused(self):
        body = log_body(test="no_flag_ok")
        self.log_reads = {
            (701, ("--allow-escape-sequences",)): [ship.ReadFailed("ci_log_unread", "invalid_request")],
            (701, ()): [body],
        }
        self.hosted.contexts = [ubuntu_check(job_id=701, conclusion="FAILURE"), second_ubuntu()]
        self.hosted.api_map = {"actions/jobs/701": {"id": 701, "head_sha": TIP, "run_id": 920, "run_attempt": 2}}
        self.hosted.checks_results = [ship.Refused("required_check_failed")]
        res = self._settle()
        self.assertEqual(res.reason, "verify_failed")
        self.assertIn("no_flag_ok", json.dumps(res.decision))

    def test_verify_decision_json_accepted_by_guard_and_feedback_bounded(self):
        fail_line = "FAIL: bounded_name (tests.test_mod.Case)"
        err = "FAILED (failures=1): tests/test_mod.py::bounded_name"
        long_tail = (
            "\ufeff2026-01-01T00:00:00.0000000Z noise\n"
            + fail_line
            + "\n\x1b[31mescaped\x1b[0m\n"
            + err
            + "\n"
            + ("trace\n" * 800)
        )
        self.log_reads = {(801, ("--allow-escape-sequences",)): [long_tail]}
        self.hosted.contexts = [ubuntu_check(job_id=801, conclusion="FAILURE")]
        self.hosted.api_map = {"actions/jobs/801": {"id": 801, "head_sha": TIP, "run_id": 930, "run_attempt": 2}}
        self.hosted.checks_results = [ship.Refused("required_check_failed")]
        res = self._settle()
        self.assertEqual(res.reason, "verify_failed")
        doc = dict(res.decision)
        doc["accepted"] = res.accepted
        doc["reason"] = res.reason
        text, _ = accept.format_verify_failure_feedback(doc, failed_command=res.failed_command)
        self.assertLessEqual(len(text.encode("utf-8")), 4096)
        self.assertIn("bounded_name", text)
        with self.subTest("guard"):
            import os
            import tempfile
            from pathlib import Path

            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            sd = Path(os.path.realpath(tmp.name))
            guard = sd / "guard.json"
            guard.write_text(json.dumps(doc), encoding="utf-8")
            self.assertIsNotNone(accept.read_verify_guard_decision(str(sd), guard, TIP))

    def test_failed_tests_text_without_wait_or_rerun(self):
        body = log_body(test="quick_name")
        self.log_reads = {(901, ("--allow-escape-sequences",)): [body]}
        self.hosted.contexts = [ubuntu_check(job_id=901, conclusion="FAILURE")]
        text = red_ci.failed_tests_text(self.hosted, PR, TIP)
        self.assertIn("quick_name", text)
        self.assertEqual(self.hosted.reruns, [])
        self.assertEqual(self.sleeps, [])

    def test_failed_tests_text_empty_without_named_test(self):
        self.log_reads = {(902, ("--allow-escape-sequences",)): ["no tests here\n"]}
        self.hosted.contexts = [ubuntu_check(job_id=902, conclusion="FAILURE")]
        self.assertEqual(red_ci.failed_tests_text(self.hosted, PR, TIP), "")


if __name__ == "__main__":
    unittest.main()