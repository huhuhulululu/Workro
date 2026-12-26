"""A local script review that times out or is interrupted ends together with its child processes."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
import unittest
from unittest.mock import patch

from tests.test_review_entry import _prepare_case
from workro import review_entry

_LIMIT_S = 20.0


def _wait_until(condition) -> bool:
    deadline = time.monotonic() + _LIMIT_S
    while not (ok := condition()) and time.monotonic() < deadline:
        time.sleep(0.02)
    return bool(ok)


def _lives(pid: int) -> bool:
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


class LocalReviewReapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root, self.cfg, self.findings, self.verdict = _prepare_case(self)

    def _review(self, body: str, timeout: float):
        script = self.root / "review.sh"
        script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        script.chmod(0o755)
        (self.cfg / "local-exec.json").write_text(
            json.dumps({"entries": {"review_script": str(script), "review_reviewer": "operator-reviewer"}}), encoding="utf-8")
        return review_entry.run_review(
            base="a" * 40, cwd=str(self.root / "repo"), findings_file=str(self.findings), verdict_file=str(self.verdict),
            repo="owner/repo", tip="b" * 40, diff_sha256="c" * 64, config_dir=str(self.cfg), timeout=timeout)

    def _waiting_body(self, trap: str = "") -> str:
        # The child reports itself only once its signal handling is in place.
        return (f"sh -c '{trap} echo $$ > \"{self.root}/child\"; exec sleep 120' &\n"
                f"echo $$ > \"{self.root}/script\"\nwait\n")

    def _pids(self) -> list[int]:
        files = [self.root / "script", self.root / "child"]
        texts = [f.read_text(encoding="utf-8") if f.exists() else "" for f in files]
        return [int(t) for t in texts] if all(t.endswith("\n") for t in texts) else []

    def _assert_both_end(self) -> None:
        pids = self._pids()
        self.assertEqual(len(pids), 2)
        try:
            self.assertTrue(_wait_until(lambda: not any(map(_lives, pids))), "script or child still lives")
        finally:
            for pid in filter(_lives, pids):
                os.kill(pid, signal.SIGKILL)

    def _time_out(self, trap: str = "") -> list[int]:
        for timeout in (1.0, 5.0, _LIMIT_S):  # a longer wait only if a loaded machine had not started both yet
            with patch.object(review_entry.os, "killpg", wraps=os.killpg) as killpg:
                res = self._review(self._waiting_body(trap), timeout)
            self.assertEqual((res.status, res.exit_code, res.reason, res.go, res.retryable),
                             ("failed", 1, "review_timeout", False, True))
            if self._pids():
                break
        self._assert_both_end()
        return [call.args[1] for call in killpg.call_args_list if call.args[1]]

    def test_timeout_ends_script_and_child(self) -> None:
        self.assertEqual(self._time_out()[0], signal.SIGTERM)

    def test_timeout_kills_child_that_ignores_sigterm(self) -> None:
        self.assertLessEqual(review_entry._TERM_GRACE_S, 5.0)
        self.assertEqual(self._time_out('trap "" TERM;'), [signal.SIGTERM, signal.SIGKILL])

    def test_sigkill_within_five_seconds_even_with_late_wakeups(self) -> None:
        sent = {}
        with patch.object(review_entry, "time") as clock, patch.object(os, "killpg") as killpg, \
                patch.object(subprocess, "Popen") as popen:
            clock.monotonic.return_value = 0.0

            def sleep(delay: float) -> None:
                clock.monotonic.return_value += delay + 0.001  # wake one millisecond late

            def record_signal(pgid: int, sig: int) -> None:
                if sig:
                    sent[sig] = clock.monotonic()

            clock.sleep.side_effect = sleep
            killpg.side_effect = record_signal  # group survives every probe
            popen.return_value.wait.side_effect = [subprocess.TimeoutExpired("review", 1), 0]
            self._review("wait\n", 1)
            popen.return_value.wait.assert_called_with()
        self.assertLessEqual(sent[signal.SIGKILL] - sent[signal.SIGTERM], 5.0)

    def test_keyboard_interrupt_ends_script_and_child_and_is_raised_again(self) -> None:
        sessions = []

        def interrupt() -> None:
            if _wait_until(self._pids):
                sessions.extend(os.getsid(pid) for pid in self._pids())
                os.kill(os.getpid(), signal.SIGINT)

        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.default_int_handler))
        thread = threading.Thread(target=interrupt)
        thread.start()
        try:
            with self.assertRaises(KeyboardInterrupt):
                self._review(self._waiting_body(), 2 * _LIMIT_S)
        finally:
            thread.join()
        self._assert_both_end()
        self.assertEqual(sessions, [self._pids()[0]] * 2)

    def test_normal_end_keeps_result_and_sends_no_signal(self) -> None:
        with patch.object(review_entry.os, "killpg") as killpg, patch.object(review_entry.os, "kill") as kill:
            res = self._review(f"echo '{{\"verdict\":\"approve\"}}' > \"{self.findings}\"\n", _LIMIT_S)
            failed = self._review("exit 4\n", _LIMIT_S)
        self.assertEqual(res, review_entry.ReviewRunResult("completed", 0, "review_go", True, False, str(self.verdict)))
        self.assertEqual((failed.exit_code, failed.reason), (4, "review_no_valid_verdict"))
        killpg.assert_not_called()
        kill.assert_not_called()


if __name__ == "__main__":
    unittest.main()
