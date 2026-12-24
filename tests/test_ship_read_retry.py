"""A failed read of the ship step is repeated. A wrong value and every write are not."""
from __future__ import annotations

import json
import subprocess
import types
import unittest
from unittest.mock import patch

from tests import test_ship
from tests.test_ship import HEAD, OTHER, REPO, RUN
from workro import ship

SECRET = "synthetic-answer-text"
REASONS = {
    "main": "api_failed", "user": "merger_missing", "pull": "pr_unverified", "statuses": "statuses_unverified",
    "fetch": "git_fetch_failed", "run": "run_binding_mismatch", "pr_checks": "checks_unverified",
    "check_page": "checks_unverified", "merged_pull": "pr_unverified", "squash": "api_failed",
    "landing": "landing_unverified", "open_batches": "pr_unverified",
}


def answer(stdout=b"", stderr="", code=1):
    return lambda real: subprocess.CompletedProcess([], code, stdout, f"{stderr} {SECRET}".encode())


def raises(error):
    def fault(real):
        raise error
    return fault


def errors(message, **extra):
    return answer(json.dumps({"data": None, "errors": [dict(message=message, **extra)]}).encode(), f"gh: {message}")


def changed(**values):
    def fault(real):
        result = real()
        result.stdout = json.dumps({**json.loads(result.stdout), **values}).encode()
        return result
    return fault


ERROR = answer(stderr="gh: Server Error (HTTP 502)")
REFUSED = answer(stderr="gh: Bad credentials (HTTP 401)")
MISSING = answer(stderr="gh: Not Found (HTTP 404)")


class Clock:
    """Replace the clock and the pause of ship."""

    def __init__(self):
        self.now, self.pauses = 0.0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.pauses.append(seconds)
        self.now += seconds


class ShipReadRetry(unittest.TestCase):
    def setUp(self):
        self.start()

    def start(self):
        self.cli = test_ship.ShipTest()
        self.addCleanup(self.cli.doCleanups)
        self.cli.setUp()
        self.fake_run = self.cli.fake_run
        self.cli.fake_run = self.run_process

    def name(self, argv, payload):
        """Name a read. A write and a local command have no name."""
        cmd, *args = map(str, argv)
        if cmd == "git":
            return "fetch" if "fetch" in args else None
        if cmd != "gh" or args[0] != "api":
            return None
        if args[1] == "graphql":
            return "pr_checks" if "pr" in json.loads(payload)["variables"] else "check_page"
        if payload:
            return None
        if args[1].startswith(f"repos/{REPO}/pulls?"):
            return "open_batches"
        if "/pulls?" in args[1]:
            return "landing"
        if "/pulls/" in args[1]:
            return "merged_pull" if self.cli.merged else "pull"
        return next(name for part, name in (
            ("user", "user"), ("git/ref/", "main"), ("/statuses", "statuses"), ("actions/runs/", "run"),
            ("/comments", "comments"), ("git/commits/", "squash")) if part in args[1])

    def run_process(self, argv, **kwargs):
        def real():
            return self.fake_run(argv, **kwargs)

        name = self.name(argv, kwargs.get("input"))
        if name is None:
            return real()
        self.reads.append(name)
        if name == self.target and len(self.reads) > self.first and self.faults:
            return self.faults.pop(0)(real)
        return real()

    def ship(self, target=None, faults=(), *, first=0, timeout=1000, check_only=False):
        """Invoke ship. The faults answer the reads named target from the given position on."""
        self.reads, self.clock = [], Clock()
        self.target, self.first, self.faults = target, first, list(faults)
        parse_args = ship.parse_args

        def parsed(argv):
            args = parse_args(argv)
            args.timeout, args.poll_interval = timeout, 7
            return args

        with patch.object(ship, "parse_args", parsed), patch.object(ship, "time", self.clock):
            result = self.cli.invoke(check_only=check_only)
        self.assertNotIn(SECRET, result.stderr)
        self.assertEqual(self.faults, [], "each fault must be used")
        return result

    def sent(self):
        return len(self.cli.dispatches), len(self.cli.merges), len(self.cli.comments)

    def assert_merged(self, result, pauses=1):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.clock.pauses, [7] * pauses)
        self.assertEqual(self.sent(), (1, 1, 1))

    def assert_stopped(self, result, line, pauses=0):
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stderr.splitlines()[-1], f"workro-ship: {line}")
        self.assertEqual(self.clock.pauses, [7] * pauses)
        if self.cli.statuses:
            self.assertEqual(self.cli.statuses[-1]["description"], line.split()[0])

    def for_each_read(self, check):
        """Call check for every read of a run in turn, each with a new run."""
        self.assert_merged(self.ship(), pauses=0)
        reads = self.reads
        self.assertEqual(set(reads), set(REASONS))
        for index, name in enumerate(reads):
            with self.subTest(index=index, read=name):
                self.start()
                check(index, name)

    def test_a_every_read_survives_one_failure(self):
        self.for_each_read(lambda index, name: self.assert_merged(self.ship(name, [ERROR], first=index)))

    def test_b_five_failures_stop_and_the_next_call_sends_nothing_twice(self):
        def check(index, name):
            self.assert_stopped(self.ship(name, [ERROR] * 5, first=index), f"{REASONS[name]} server_error", pauses=4)
            self.assertLessEqual(max(self.sent()), 1)
            self.assert_merged(self.ship(), pauses=0)

        self.for_each_read(check)

    def test_a_b_comments_after_an_unclear_answer(self):
        for count in (1, 5):
            with self.subTest(count=count):
                self.start()
                self.reads, self.target = [], None
                self.cli.interrupt_at("comment")
                result = self.ship("comments", [ERROR] * count)
                if count == 5:
                    self.assert_stopped(result, "comment_unconfirmed server_error", pauses=4)
                    result = self.ship()
                self.assert_merged(result, pauses=count % 5)

    def test_kinds_that_may_pass_and_kinds_that_stop(self):
        failures = (
            ("run", "timeout", raises(subprocess.TimeoutExpired([SECRET], 90)), True),
            ("run", "no_answer", raises(OSError(SECRET)), True),
            ("run", "no_answer", answer(), True),
            ("run", "network", answer(stderr="error connecting to service"), True),
            ("run", "rate_limit", answer(stderr="gh: API rate limit exceeded (HTTP 403)"), True),
            ("run", "unreadable", answer(b"<html>", code=0), True),
            ("run", "unreadable", answer(b"\xff", code=0), True),
            ("run", "refused_credentials", REFUSED, False),
            ("run", "refused_credentials", answer(stderr="gh auth login", code=4), False),
            ("run", "invalid_request", answer(stderr="gh: Invalid (HTTP 422)"), False),
            ("user", "refused_credentials", REFUSED, False),
            ("statuses", "refused_credentials", REFUSED, False),
            ("fetch", "network", answer(stderr="fatal: the remote end hung up", code=128), True),
            ("fetch", "server_error", answer(stderr="The requested URL returned error: 503", code=128), True),
            ("fetch", "refused_credentials", answer(stderr="fatal: Authentication failed", code=128), False),
            ("fetch", "not_found", answer(stderr="fatal: remote error: upload-pack: not our ref", code=128), False),
            ("check_page", "server_error", errors("Something went wrong"), True),
            ("check_page", "rate_limit", errors("Slow down", type="RATE_LIMITED"), True),
            ("check_page", "not_found", errors("Could not resolve to a node", type="NOT_FOUND"), False),
            ("check_page", "invalid_request", errors("Field does not exist"), False),
        )
        for name, kind, fault, again in failures:
            with self.subTest(read=name, kind=kind):
                self.start()
                self.assert_stopped(self.ship(name, [fault] * (5 if again else 1)), f"{REASONS[name]} {kind}",
                                    pauses=4 if again else 0)
                if again:
                    self.start()
                    self.assert_merged(self.ship(name, [fault]))

    def test_c_run_just_dispatched_is_not_readable_yet(self):
        for kind, fault in (("run_not_found", MISSING), ("empty_head", changed(head_sha="")),
                            ("empty_head", changed(head_sha=None))):
            with self.subTest(kind=kind):
                self.start()
                result = self.ship("run", [fault])
                self.assert_merged(result)
                self.assertIn(f"gate_run={RUN}\n", result.stdout)
                self.start()
                self.assert_stopped(self.ship("run", [fault] * 5), f"run_binding_mismatch {kind}", pauses=4)
                self.assertEqual(self.sent(), (1, 0, 0))

    def test_c_run_of_an_earlier_call_stops_at_once(self):
        for line, fault in (("run_binding_mismatch not_found", MISSING),
                            ("run_binding_mismatch", changed(head_sha=""))):
            with self.subTest(line=line):
                self.start()
                self.reads, self.target = [], None
                self.cli.interrupt_at("gate")
                self.assert_stopped(self.ship("run", [fault]), line)
                self.assertEqual(self.sent(), (1, 0, 0))

    def test_c_not_found_for_another_record_stops_at_once(self):
        def check(index, name):
            if name != "run":
                self.assert_stopped(self.ship(name, [MISSING], first=index), f"{REASONS[name]} not_found")

        self.for_each_read(check)

    def test_d_wrong_value_stops_at_once(self):
        for name, fault, reason in (
                ("main", changed(ref="refs/heads/other"), "invalid_main"),
                ("pull", changed(state="closed"), "pr_not_open"),
                ("pull", changed(state=""), "pr_not_open"),
                ("run", changed(head_sha=OTHER), "run_binding_mismatch"),
                ("run", changed(head_sha=False), "run_binding_mismatch"),
                ("run", changed(head_sha=0), "run_binding_mismatch"),
                ("run", changed(head_sha=[]), "run_binding_mismatch"),
                ("run", changed(event=""), "run_binding_mismatch"),
                ("run", changed(conclusion="failure"), "gate_failed"),
                ("merged_pull", changed(merge_commit_sha=None), "merge_unverified")):
            with self.subTest(read=name, reason=reason):
                self.start()
                self.assert_stopped(self.ship(name, [fault]), reason)

    def test_empty_head_cannot_hide_another_gate_mismatch(self):
        for wrong in (dict(id=RUN + 1), dict(head_branch="other"), dict(event="push"),
                      dict(path="other.yml"), dict(repository={"full_name": "other/repo"}),
                      dict(run_attempt=2), dict(status="unknown"), dict(conclusion="failure")):
            with self.subTest(wrong=wrong):
                self.start()
                result = self.ship("run", [changed(head_sha="", **wrong)])
                self.assert_stopped(result, "run_binding_mismatch")
                self.assertEqual(self.reads.count("run"), 1)
                self.assertEqual(self.sent(), (1, 0, 0))

    def test_invalid_graphql_query_stops_despite_retry_advice(self):
        message = "Your query exceeded the maximum node limit. Please remove some connections and try again."
        for fault in (errors(message, type="MAX_NODE_LIMIT_EXCEEDED"),
                      changed(errors=[{"message": message, "type": "MAX_NODE_LIMIT_EXCEEDED"}]),
                      errors(message), errors(message, extensions={"code": "GRAPHQL_VALIDATION_FAILED"})):
            with self.subTest(fault=fault):
                self.start()
                self.assert_stopped(self.ship("check_page", [fault]), "checks_unverified invalid_request")
                self.assertEqual(self.reads.count("check_page"), 1)
                self.assertEqual(self.sent(), (1, 0, 0))

    def test_e_unclear_merge_answer_and_failed_reads_of_the_pull_request(self):
        for count in (1, 5):
            with self.subTest(count=count):
                self.start()
                fake_run = self.fake_run

                def unclear(argv, **kwargs):
                    result = fake_run(argv, **kwargs)
                    if "--tier" in argv:  # The merge landed although its call reports a failure.
                        result.returncode = 9
                        result.stdout = b"merge-pr: cannot verify resulting squash for PR 7; inspect main and PR merge status\n"
                    return result

                self.fake_run = unclear
                self.cli.merge_window = 120
                result = self.ship("merged_pull", [ERROR] * count)
                self.assert_merged(result, pauses=count)
                self.assert_merged(self.ship(), pauses=0)

    def test_good_reads_set_the_count_back(self):
        waiting = changed(status="in_progress", conclusion=None)
        self.assert_merged(self.ship("run", ([ERROR] * 4 + [waiting]) * 3), pauses=15)

    def test_wait_deadline_ends_the_repeats(self):
        result = self.ship("run", [ERROR] * 2, timeout=10)
        self.assertEqual(result.stderr.splitlines()[-1], "workro-ship: run_binding_mismatch server_error")
        self.assertEqual(self.clock.pauses, [7, 3])
        self.start()
        waiting = changed(status="in_progress", conclusion=None)
        result = self.ship("run", [waiting] * 3, timeout=10)
        self.assertEqual(result.stderr.splitlines()[-1], "workro-ship: gate_timeout")
        self.assertEqual(self.clock.pauses, [7, 3])

    def test_resumed_gate_inspection_uses_the_existing_deadline(self):
        self.cli.stop_at = "gate"
        with self.assertRaises(test_ship.Interrupted):
            self.ship()
        result = self.ship("run", [ERROR], timeout=1)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr.splitlines()[-1], "workro-ship: run_binding_mismatch server_error")
        self.assertEqual(self.cli.statuses[-1]["description"], "run_binding_mismatch")
        self.assertEqual(self.clock.pauses, [1])
        self.assertEqual(self.reads.count("run"), 1)
        self.assertEqual(self.sent(), (1, 0, 0))
        self.assert_merged(self.ship(), pauses=0)

    def test_gate_and_checks_reads_use_the_existing_deadline(self):
        for check_only in (True, False):
            with self.subTest(phase="merging", check_only=check_only):
                self.start()
                self.reads, self.target = [], None
                self.cli.interrupt_at("after_merge")
                result = self.ship("run", [ERROR] * 2, timeout=10, check_only=check_only)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(result.stderr.splitlines()[-1], "workro-ship: run_binding_mismatch server_error")
                self.assertEqual(self.clock.pauses, [7, 3])
                self.assertEqual(self.reads.count("run"), 2)
                self.assertEqual(self.sent(), (1, 1, 1))
                if not check_only:
                    self.assertEqual(self.cli.statuses[-1]["description"], "run_binding_mismatch")
                    self.assert_merged(self.ship(), pauses=0)

        self.start()
        self.assert_merged(self.ship(), pauses=0)
        reads = self.reads
        for name, reason in (("run", "run_binding_mismatch"), ("pr_checks", "checks_unverified"),
                             ("check_page", "checks_unverified")):
            positions = [index for index, seen in enumerate(reads) if seen == name]
            self.assertEqual(len(positions), 2)
            with self.subTest(phase="post_wait", read=name):
                self.start()
                result = self.ship(name, [ERROR] * 2, first=positions[1], timeout=10)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(result.stderr.splitlines()[-1], f"workro-ship: {reason} server_error")
                self.assertEqual(self.cli.statuses[-1]["description"], reason)
                self.assertEqual(self.clock.pauses, [7, 3])
                self.assertEqual(self.reads.count(name), 3)
                self.assertEqual(self.sent(), (1, 0, 1))
                self.assert_merged(self.ship(), pauses=0)

    def test_writes_are_sent_once(self):
        def failed_write(part):
            fake_run, seen = self.fake_run, []

            def run(argv, **kwargs):
                if kwargs.get("input") and part in argv[2]:
                    seen.append(part)
                    return ERROR(None)
                return fake_run(argv, **kwargs)

            self.fake_run = run
            return seen

        for part, line, count in (("/dispatches", "dispatch_unconfirmed", 1), ("/comments", "comment_unconfirmed", 1),
                                  # The pending status, then the failure status for that refusal.
                                  ("/statuses/", "status_write_failed", 2)):
            with self.subTest(write=part):
                self.start()
                seen = failed_write(part)
                self.assert_stopped(self.ship(), line)
                self.assertEqual(len(seen), count)

    def test_other_callers_of_hosted_read_once(self):
        hosted, calls = ship.Hosted(REPO), []

        def run(argv, **kwargs):
            calls.append(argv)
            return ERROR(None)

        with patch.object(subprocess, "run", run), self.assertRaises(ship.Refused) as refused:
            hosted.pull(types.SimpleNamespace(pr=7, head=HEAD))
        self.assertEqual((str(refused.exception), refused.exception.detail, len(calls)), ("pr_unverified", "", 1))


if __name__ == "__main__":
    unittest.main()
