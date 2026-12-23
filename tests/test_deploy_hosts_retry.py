"""Bounded repeats of a deployment. The clock, the pause and every transport are replaced."""
import json
import subprocess
import unittest

from workro.deploy_hosts import RETRY_DELAYS, RETRY_WINDOW, deploy_hosts

SHA, OTHER, DIGEST = "a" * 40, "b" * 40, "c" * 64
HOSTS = [dict(name=name, transport="ssh", alias="route-" + name) for name in ("A", "B")]
GOOD = dict(ok=True, reason="ok", commit=SHA, pointer=SHA, drift=False,
            start_check_enforced=True, release_sha256=DIGEST)
MAIN, MOVED, UNREAD = (0, SHA + "\n", None), (0, OTHER + "\n", None), (1, "", None)
OK = (0, json.dumps(GOOD), None)
DROPPED = (255, "", None)
TRIES = 1 + len(RETRY_DELAYS)


def failed(reason):
    return dict(GOOD, ok=False, reason=reason, pointer=None, drift=True,
                start_check_enforced=False, release_sha256=None)


def answer(reason):
    return DROPPED if reason == "host_unconfirmed" else (1, json.dumps(failed(reason)), None)


HOST_REASONS = ("host_unconfirmed", "host_busy", "host_error")


class RetryTests(unittest.TestCase):
    def deploy(self, mains=(), answers=(), *, main=MAIN, host=OK, seconds=()):
        """Play the listed answers, then the default ones. seconds are the durations of the host calls."""
        self.now, self.pauses, self.calls, self.commands = 0.0, [], [], []
        mains, answers, seconds = iter(mains), iter(answers), iter(seconds)

        def runner(cmd, timeout, limit):
            if cmd[0] == "gh" and "/compare/" in cmd[4]:
                self.calls.append("compare")
                result = (0, "diverged " + "e" * 40 + "\n", None)
            elif cmd[0] == "gh":
                self.calls.append("main")
                result = next(mains, main)
            else:
                self.calls.append(cmd[-3].removeprefix("route-"))
                self.commands.append(cmd)
                self.now += next(seconds, 0)
                result = next(answers, host)
            if isinstance(result, BaseException):
                raise result
            return result

        def pause(delay):
            self.pauses.append(delay)
            self.now += delay

        records = []
        reason = deploy_hosts("sample/project", SHA, HOSTS, runner, lambda name, data: records.append((name, data)),
                              clock=lambda: self.now, pause=pause)
        return reason, records

    def test_a_each_reason_once_then_ok(self):
        for reason in HOST_REASONS:
            with self.subTest(reason=reason):
                result = self.deploy(answers=[answer(reason)])
                self.assertEqual(result, ("ok", [("A", dict(GOOD, tries=2)), ("B", dict(GOOD, tries=1))]))
                self.assertEqual(self.calls, ["main", "A", "main", "A", "main", "B"])
                self.assertEqual(self.commands[0], self.commands[1])
                self.assertEqual(self.pauses, [RETRY_DELAYS[0]])
        for unread in (UNREAD, (None, "", "timeout"), OSError("io"), subprocess.TimeoutExpired(["gh"], 30)):
            with self.subTest(reason="main_unconfirmed", unread=unread):
                result = self.deploy(mains=[unread])
                self.assertEqual(result, ("ok", [("A", dict(GOOD, tries=1)), ("B", dict(GOOD, tries=1))]))
                self.assertEqual(self.calls, ["main", "main", "A", "main", "B"])

    def test_a_finished_host_is_not_called_again(self):
        for reason in HOST_REASONS:
            with self.subTest(reason=reason):
                result = self.deploy(answers=[OK, answer(reason), answer(reason)])
                self.assertEqual(result, ("ok", [("A", dict(GOOD, tries=1)), ("B", dict(GOOD, tries=3))]))
                self.assertEqual(self.calls, ["main", "A"] + ["main", "B"] * 3)
        self.assertEqual(self.deploy(mains=[MAIN, UNREAD])[0], "ok")
        self.assertEqual(self.calls, ["main", "A", "main", "main", "B"])

    def test_a_dropped_connection_then_busy_is_waited_for(self):
        result = self.deploy(answers=[DROPPED, answer("host_busy"), answer("host_busy")])
        self.assertEqual(result, ("ok", [("A", dict(GOOD, tries=4)), ("B", dict(GOOD, tries=1))]))

    def test_b_time_of_the_first_call_is_not_counted(self):
        result = self.deploy(answers=[DROPPED], seconds=[300])
        self.assertEqual(result, ("ok", [("A", dict(GOOD, tries=2)), ("B", dict(GOOD, tries=1))]))
        self.assertEqual(self.calls, ["main", "A", "main", "A", "main", "B"])

    def test_b_unconfirmed_main_starts_window_before_first_host_call(self):
        result = self.deploy(mains=[UNREAD], answers=[DROPPED], seconds=[300])
        self.assertEqual(result, ("host_unconfirmed", [("A", dict(failed("host_unconfirmed"), tries=1))]))
        self.assertEqual(self.calls, ["main", "main", "A"])
        self.assertEqual(self.pauses, [RETRY_DELAYS[0]])

    def test_b_time_of_a_repeated_call_is_counted(self):
        reason, records = self.deploy(host=DROPPED, seconds=[300, RETRY_WINDOW])
        self.assertEqual((reason, self.calls), ("host_unconfirmed", ["main", "A"] * 2))
        self.assertEqual([(n, d["reason"], d["tries"]) for n, d in records], [("A", "host_unconfirmed", 2)])

    def test_c_each_reason_for_ever(self):
        for reason in HOST_REASONS:
            with self.subTest(reason=reason):
                result = self.deploy(host=answer(reason))
                self.assertEqual(result, (reason, [("A", dict(failed(reason), tries=TRIES))]))
                self.assertEqual(self.calls, ["main", "A"] * TRIES)
                self.assertEqual(self.pauses, list(RETRY_DELAYS))
        self.assertEqual(self.deploy(main=UNREAD), ("main_unconfirmed", []))
        self.assertEqual((self.calls, self.pauses), (["main"] * TRIES, list(RETRY_DELAYS)))

    def test_c_the_last_answer_is_reported(self):
        result = self.deploy(answers=[DROPPED, answer("host_busy"), answer("host_error")], host=answer("host_unconfirmed"))
        self.assertEqual(result, ("host_unconfirmed", [("A", dict(failed("host_unconfirmed"), tries=4))]))
        # Reads of main and calls of the host share one count; the record keeps the last answer of the host.
        result = self.deploy(mains=[UNREAD, MAIN], main=UNREAD, host=answer("host_busy"))
        self.assertEqual(result, ("main_unconfirmed", [("A", dict(failed("host_busy"), tries=1))]))
        self.assertEqual(self.calls, ["main", "main", "A", "main", "main"])

    def test_d_clear_answers_end_at_once(self):
        self.assertEqual(self.deploy(mains=[MAIN], main=MOVED), ("main_moved", [("A", dict(GOOD, tries=1))]))
        self.assertEqual((self.calls, self.pauses), (["main", "A", "main", "compare"], []))
        # After a repeat as well: a moved main without the commit is never deployed.
        result = self.deploy(mains=[MAIN], main=MOVED, host=DROPPED)
        self.assertEqual(result, ("main_moved", [("A", dict(failed("host_unconfirmed"), tries=1))]))
        self.assertEqual(self.calls, ["main", "A", "main", "compare"])
        for reason in ("main_moved", "invalid_request", "invalid_environment", "gate_reinstall_needed",
                       "drift", "start_check_failed", "pointer_changed"):
            with self.subTest(reason=reason):
                self.assertEqual(self.deploy(host=answer(reason)), (reason, [("A", dict(failed(reason), tries=1))]))
                expected = ["main", "A", "main"] if reason == "main_moved" else ["main", "A"]
                self.assertEqual((self.calls, self.pauses), (expected, []))
        other = (0, json.dumps(dict(GOOD, release_sha256="d" * 64)), None)
        self.assertEqual(self.deploy(answers=[OK, other])[0], "release_mismatch")
        self.assertEqual((self.calls, self.pauses), (["main", "A", "main", "B"], []))

    def test_e_no_host_before_main_was_read(self):
        self.assertEqual(self.deploy(mains=[UNREAD, UNREAD])[0], "ok")
        self.assertEqual(self.calls, ["main", "main", "main", "A", "main", "B"])
        self.assertEqual(self.pauses, list(RETRY_DELAYS[:2]))
        self.assertEqual(self.deploy(mains=[UNREAD, UNREAD], main=MOVED), ("main_moved", []))
        self.assertEqual(self.calls, ["main"] * 3 + ["compare"])

    def test_f_deploy_refused_as_before(self):
        result = self.deploy(answers=[answer("deploy_refused")] * 2)
        self.assertEqual(result, ("ok", [("A", dict(GOOD, tries=3)), ("B", dict(GOOD, tries=1))]))
        result = self.deploy(host=answer("deploy_refused"))
        self.assertEqual(result, ("deploy_refused", [("A", dict(failed("deploy_refused"), tries=TRIES))]))
        self.assertEqual((self.calls, self.pauses), (["main", "A"] * TRIES, list(RETRY_DELAYS)))


if __name__ == "__main__":
    unittest.main()
