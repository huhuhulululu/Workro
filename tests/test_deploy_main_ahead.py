"""Deployment of a later main that contains the commit. The clock, the pause and every transport are replaced."""
import contextlib
import io
import json
import shutil
import subprocess
import unittest
from unittest.mock import patch

from workro import deploy_hosts as subject

SHA, M1, M2, M3, M4 = (c * 40 for c in "abcde")
HOSTS = [dict(name=name, transport="ssh", alias="route-" + name) for name in ("A", "B")]
TRIES = 1 + len(subject.RETRY_DELAYS)
UNREAD = (1, "", None)


def good(target, tries=1):
    return dict(ok=True, reason="ok", commit=target, pointer=target, drift=False,
                start_check_enforced=True, release_sha256=target[0] * 64, tries=tries)


def failed(target, reason, tries=1):
    return dict(good(target, tries), ok=False, reason=reason, pointer=None, drift=True,
                start_check_enforced=False, release_sha256=None)


class MainAheadTests(unittest.TestCase):
    def runner(self, mains, compares=(), answers=(), *, seconds=()):
        """Play the listed results; then the last main, a containing compare and a proven host answer."""
        self.now, self.pauses, self.calls, self.argv = 0.0, [], [], []
        mains, compares, answers = list(mains), iter(compares), iter(answers)
        seconds = iter(seconds)

        def run(cmd, timeout, limit):
            self.argv.append((cmd, timeout, limit))
            if cmd[0] != "gh":
                target = cmd[-1]
                self.calls.append((cmd[-3].removeprefix("route-"), target))
                self.now += next(seconds, 0)
                reason = next(answers, None)
                if reason is None:
                    data = good(target)
                elif reason == "dropped":
                    return 255, "", None
                else:
                    data = failed(target, reason)
                del data["tries"]
                return (0 if data["ok"] else 1), json.dumps(data), None
            if "/compare/" in cmd[4]:
                base, main = cmd[4].rsplit("/", 1)[1].split("...")
                self.assertEqual(base, SHA)
                self.calls.append(("compare", main))
                result = next(compares, (0, f"ahead {SHA}\n", None))
                if isinstance(result, (dict, list)):
                    filtered = subprocess.run(["jq", "-r", cmd[-1]], input=json.dumps(result),
                                              capture_output=True, text=True, timeout=5)
                    return filtered.returncode, filtered.stdout, None
            else:
                self.calls.append("main")
                result = mains.pop(0) if len(mains) > 1 else mains[0]
                if isinstance(result, str):
                    result = (0, result + "\n", None)
            if isinstance(result, BaseException):
                raise result
            return result

        return run

    def pause(self, delay):
        self.pauses.append(delay)
        self.now += delay

    def deploy(self, *args, **kwargs):
        records = []
        reason = subject.deploy_hosts("sample/project", SHA, HOSTS, self.runner(*args, **kwargs),
                                      lambda name, data: records.append((name, data)),
                                      clock=lambda: self.now, pause=self.pause)
        return reason, records

    def test_a_main_ahead_is_the_target(self):
        self.assertEqual(self.deploy([M1]), ("ok", [("A", good(M1)), ("B", good(M1))]))
        self.assertEqual(self.calls, ["main", ("compare", M1), ("A", M1), "main", ("B", M1)])
        ref, compare, host = self.argv[:3]
        self.assertEqual((compare[0][:4], compare[0][5], compare[1:]), (ref[0][:4], "--jq", ref[1:]))
        self.assertEqual(compare[0][4], f"repos/sample/project/compare/{SHA}...{M1}")
        self.assertEqual(host, ([*subject.SSH, "--", "route-A", "deploy", M1], 600, subject.LIMIT))

    def test_a_answer_for_the_commit_does_not_prove_the_target(self):
        run = self.runner([M1])

        def stale(cmd, timeout, limit):
            result = run(cmd, timeout, limit)
            return result if cmd[0] == "gh" else (0, json.dumps({k: v for k, v in good(SHA).items() if k != "tries"}), None)

        records = []
        reason = subject.deploy_hosts("sample/project", SHA, HOSTS, stale, lambda *item: records.append(item),
                                      clock=lambda: self.now, pause=self.pause)
        self.assertEqual((reason, records), ("host_unconfirmed", [("A", failed(M1, "host_unconfirmed", TRIES))]))

    def test_b_main_moves_between_the_hosts(self):
        for first in (SHA, M1):
            with self.subTest(first=first[0]):
                result = self.deploy([first, M2])
                self.assertEqual(result, ("ok", [("A", good(first)), ("A", good(M2, 2)), ("B", good(M2))]))
                self.assertEqual(self.calls[-6:], ["main", ("compare", M2), "main", ("A", M2), "main", ("B", M2)])

    def test_b_main_moves_during_the_repeats(self):
        # On the first host the repeats go on with the new target; on a later one the hosts start again.
        result = self.deploy([SHA, M1], answers=["dropped"])
        self.assertEqual(result, ("ok", [("A", good(M1, 2)), ("B", good(M1))]))
        self.assertEqual(self.pauses, [subject.RETRY_DELAYS[0]])
        result = self.deploy([SHA, SHA, M1], answers=[None, "dropped"])
        self.assertEqual(result, ("ok", [("A", good(SHA)), ("B", failed(SHA, "host_unconfirmed")),
                                         ("A", good(M1, 2)), ("B", good(M1, 2))]))

    def test_b_host_clones_after_main_moves(self):
        for first in (SHA, M1):
            with self.subTest(first=first):
                result = self.deploy([first, first, M2], answers=[None, "main_moved"])
                self.assertEqual(result, ("ok", [("A", good(first)), ("B", failed(first, "main_moved")),
                                                 ("A", good(M2, 2)), ("B", good(M2, 2))]))
                self.assertEqual(self.calls[-8:], ["main", ("B", first), "main", ("compare", M2),
                                                   "main", ("A", M2), "main", ("B", M2)])
                self.assertEqual(self.pauses, [])

    def test_b_restart_after_recovered_host_failure_past_window(self):
        # A recovers from host_busy with slow calls (> RETRY_WINDOW), then main moves before B.
        result = self.deploy([SHA, SHA, M1], answers=["host_busy"], seconds=[130, 130, 130, 130])
        self.assertEqual(result, ("ok", [("A", good(SHA, 2)), ("A", good(M1, 3)), ("B", good(M1))]))
        self.assertEqual(self.calls[-6:], ["main", ("compare", M1), "main", ("A", M1), "main", ("B", M1)])
        self.assertEqual(self.pauses, [subject.RETRY_DELAYS[0]])
        # A recovers at t=10 (window opened at t=0); B is busy at t=111, then reads M1 at t=121 (> 120).
        result = self.deploy([SHA, SHA, SHA, M1], answers=["host_busy", None, "host_busy"], seconds=[0, 0, 101])
        self.assertEqual(result, ("ok", [("A", good(SHA, 2)), ("B", failed(SHA, "host_busy")),
                                         ("A", good(M1, 3)), ("B", good(M1, 2))]))
        self.assertEqual(self.calls[-6:], ["main", ("compare", M1), "main", ("A", M1), "main", ("B", M1)])
        self.assertEqual(self.pauses, [subject.RETRY_DELAYS[0], subject.RETRY_DELAYS[0]])

    def test_b_host_main_moved_rechecks_main_after_retry_window(self):
        # A gets host_busy at t=0, pauses 10s, then a 115s retry answers main_moved at t=125 (> 120).
        result = self.deploy([SHA, SHA, M1], answers=["host_busy", "main_moved"], seconds=[0, 115])
        self.assertEqual(result, ("ok", [("A", good(M1, 3)), ("B", good(M1))]))
        self.assertEqual(self.calls, ["main", ("A", SHA), "main", ("A", SHA),
                                      "main", ("compare", M1), ("A", M1), "main", ("B", M1)])
        self.assertEqual(self.pauses, [subject.RETRY_DELAYS[0]])
        # Same timing when main did not actually move: re-reads main once and stops with main_moved.
        result = self.deploy([SHA], answers=["host_busy", "main_moved"], seconds=[0, 115])
        self.assertEqual(result, ("main_moved", [("A", failed(SHA, "main_moved", 2))]))
        self.assertEqual(self.calls, ["main", ("A", SHA), "main", ("A", SHA), "main"])
        self.assertEqual(self.pauses, [subject.RETRY_DELAYS[0]])

    def test_b_target_change_on_first_host_keeps_retry_window(self):
        # A opens the window at t=0 on SHA, pauses 10s, then moves to M1 whose 120s call ends at t=130 (> 120).
        result = self.deploy([SHA, M1], answers=["host_busy", "host_busy"], seconds=[0, subject.RETRY_WINDOW])
        self.assertEqual(result, ("host_busy", [("A", failed(M1, "host_busy", 2))]))
        self.assertEqual(self.calls, ["main", ("A", SHA), "main", ("compare", M1), ("A", M1)])
        self.assertEqual(self.pauses, [subject.RETRY_DELAYS[0]])

    def test_b_report_has_each_host_once(self):
        out = io.StringIO()
        with patch.object(subject, "configured_hosts", return_value=HOSTS), contextlib.redirect_stdout(out):
            rc = subject.main(["--repo", "sample/project", "--commit", SHA], runner=self.runner([SHA, M1]),
                              clock=lambda: self.now, pause=self.pause)
        self.assertEqual((rc, json.loads(out.getvalue())["hosts"]),
                         (0, [dict(good(M1, 2), name="A"), dict(good(M1), name="B")]))

    def test_c_at_most_three_targets(self):
        # The second target is found before host B; main has moved again when host A is reached.
        self.assertEqual(self.deploy([M1, M2, M3, M4]), ("main_moved", [("A", good(M1)), ("A", good(M3, 2))]))
        self.assertEqual(self.calls, ["main", ("compare", M1), ("A", M1), "main", ("compare", M2),
                                      "main", ("compare", M3), ("A", M3), "main"])
        self.assertEqual(self.pauses, [])
        # The commit itself counts as a target; the third one can still succeed.
        self.assertEqual(self.deploy([SHA, M1, M1, M2, M3])[0], "main_moved")
        self.assertEqual(self.deploy([SHA, M1, M1, M2])[0], "ok")
        self.assertEqual(self.calls[-1], ("B", M2))

    def test_c_host_and_preflight_share_the_target_limit(self):
        result = self.deploy([M1, M2, M3, M4], answers=["main_moved"] * 3)
        self.assertEqual(result, ("main_moved", [("A", failed(M3, "main_moved", 3))]))
        self.assertEqual(self.calls, ["main", ("compare", M1), ("A", M1), "main", ("compare", M2),
                                      ("A", M2), "main", ("compare", M3), ("A", M3), "main"])
        self.assertEqual(self.pauses, [])

    def test_d_main_without_the_commit(self):
        for output in (f"diverged {M2}\n", f"behind {M1}\n", f"identical {SHA}\n", f"ahead {M2}\n", "ahead null\n",
                       "ahead\n", "", "{}", f"ahead {SHA}\nahead {SHA}\n", f"ahead {SHA} \n"):
            with self.subTest(output=output):
                self.assertEqual(self.deploy([M1], [(0, output, None)]), ("main_moved", []))
                self.assertEqual((self.calls, self.pauses), (["main", ("compare", M1)], []))

    def test_d_filter_handles_malformed_compare_fields(self):
        if shutil.which("jq") is None:
            self.skipTest("jq is required")
        for payload in ([SHA], {}, {"status": "ahead", "merge_base_commit": "malformed"},
                        {"status": "ahead", "merge_base_commit": {"sha": [SHA]}},
                        {"status": "behind", "merge_base_commit": {"sha": SHA}}):
            with self.subTest(payload=payload):
                self.assertEqual(self.deploy([M1], [payload]), ("main_moved", []))
                self.assertEqual((self.calls, self.pauses), (["main", ("compare", M1)], []))
        self.assertEqual(self.deploy([M1], [{"status": "ahead", "merge_base_commit": {"sha": SHA}}])[0], "ok")

    def test_e_compare_reading_fails(self):
        for unread in (UNREAD, (None, "", "timeout"), OSError("io"), subprocess.TimeoutExpired(["gh"], 30)):
            with self.subTest(unread=unread):
                self.assertEqual(self.deploy([M1], [unread]), ("ok", [("A", good(M1)), ("B", good(M1))]))
                self.assertEqual(self.calls[:5], ["main", ("compare", M1)] * 2 + [("A", M1)])
                self.assertEqual(self.pauses, [subject.RETRY_DELAYS[0]])
                self.assertEqual(self.deploy([M1], [unread] * TRIES), ("main_unconfirmed", []))
                self.assertEqual(self.calls, ["main", ("compare", M1)] * TRIES)
                self.assertEqual(self.pauses, list(subject.RETRY_DELAYS))

    def test_e_compare_after_host_reports_main_moved(self):
        self.assertEqual(self.deploy([SHA, M1], [UNREAD], ["main_moved"]),
                         ("ok", [("A", good(M1, 2)), ("B", good(M1))]))
        self.assertEqual(self.pauses, [subject.RETRY_DELAYS[0]])
        self.assertEqual(self.deploy([SHA, M1], [UNREAD] * TRIES, ["main_moved"]),
                         ("main_unconfirmed", [("A", failed(SHA, "main_moved"))]))
        self.assertEqual(self.calls, ["main", ("A", SHA)] + ["main", ("compare", M1)] * TRIES)

    def test_e_restart_preserves_compare_retry_count(self):
        compares = [UNREAD] * 3 + [(0, f"ahead {SHA}", None), UNREAD]
        result = self.deploy([SHA, M1, M1, M1, M1, M1, M2], compares)
        self.assertEqual(result, ("main_unconfirmed", [("A", good(SHA)), ("A", good(M1, 2))]))
        self.assertEqual(self.calls, ["main", ("A", SHA)] + ["main", ("compare", M1)] * TRIES
                         + ["main", ("A", M1), "main", ("compare", M2)])
        self.assertEqual(self.pauses, list(subject.RETRY_DELAYS))

    def test_e_restart_after_compare_retry_deploys_all_hosts(self):
        result = self.deploy([SHA, M1], [UNREAD], seconds=[0, subject.RETRY_WINDOW + 10])
        self.assertEqual(result, ("ok", [("A", good(SHA)), ("A", good(M1, 2)), ("B", good(M1))]))
        self.assertEqual(self.calls[-4:], ["main", ("A", M1), "main", ("B", M1)])
        self.assertEqual(self.pauses, [subject.RETRY_DELAYS[0]])

    def test_f_pointer_changed_ends_at_once(self):
        result = self.deploy([SHA], answers=["pointer_changed"])
        self.assertEqual(result, ("pointer_changed", [("A", failed(SHA, "pointer_changed"))]))
        self.assertEqual((self.calls, self.pauses), (["main", ("A", SHA)], []))

    def test_g_main_is_the_commit(self):
        self.assertEqual(self.deploy([SHA]), ("ok", [("A", good(SHA)), ("B", good(SHA))]))
        self.assertEqual((self.calls, self.pauses), (["main", ("A", SHA), "main", ("B", SHA)], []))


if __name__ == "__main__":
    unittest.main()
