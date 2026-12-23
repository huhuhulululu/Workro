"""Every Orca call made while collecting a local result is bounded by the remaining deadline."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

from workro import accept_policy

DID = "dispatch-fixture-1"
SRC = str(Path(accept_policy.__file__).resolve().parents[1])


class Failed(SystemExit):
    """Mirrors the driver: fail() ends the run by raising SystemExit."""


def fail(reason, next_cmd=None, rc=1):
    raise Failed(reason)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def module(self):
        return types.SimpleNamespace(monotonic=self.monotonic, sleep=self.sleep, time=time.time)


def _verb(cmd):
    return next((v for v in ("worker-show", "inbox") if v in cmd), None)


class StuckRunner:
    """Fake run_ok: the named call never returns on its own; it only ends when its timeout fires."""

    def __init__(self, clock, stuck):
        self.clock, self.stuck, self.calls = clock, stuck, []

    def __call__(self, cmd, env, step, next_cmd, cwd=None, timeout=None):
        verb = _verb(cmd)
        self.calls.append((verb, timeout))
        if verb == self.stuck:
            if timeout is None:
                raise AssertionError(f"{verb} started without a timeout would hang forever")
            self.clock.now += timeout
            raise subprocess.TimeoutExpired(cmd, timeout)
        if verb == "worker-show":
            return json.dumps({"result": {"state": "succeeded"}})
        return json.dumps({"result": {"messages": []}})


class CollectBudgetTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        patcher = mock.patch.object(accept_policy, "time", self.clock.module())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rfile = Path(self.tmp.name, "result.json")

    def collect(self, runner, *, timeout_s=0.3, review_left=lambda: None, verdict_ref=None):
        accept_policy.collect_local_review_aware("orca", DID, self.rfile, 0.05, timeout_s, {}, verdict_ref,
                                                 run_ok=runner, fail=fail, review_time_left=review_left)

    def test_stuck_poll_ends_within_deadline_without_retry(self):
        runner = StuckRunner(self.clock, "worker-show")
        start = self.clock.now
        with self.assertRaisesRegex(Failed, "timed out waiting for .*worker-show"):
            self.collect(runner, timeout_s=0.3)
        self.assertEqual([verb for verb, _ in runner.calls], ["worker-show"])
        self.assertAlmostEqual(runner.calls[0][1], 0.3)
        self.assertLessEqual(self.clock.now - start, 0.3 + 1e-9)
        self.assertFalse(self.rfile.exists())

    def test_stuck_inbox_ends_within_deadline_without_retry(self):
        runner = StuckRunner(self.clock, "inbox")
        start = self.clock.now
        with self.assertRaisesRegex(Failed, "timed out waiting for .*inbox"):
            self.collect(runner, timeout_s=0.3)
        self.assertEqual([verb for verb, _ in runner.calls], ["worker-show", "inbox"])
        self.assertAlmostEqual(runner.calls[1][1], 0.3)
        self.assertLessEqual(self.clock.now - start, 0.3 + 1e-9)
        self.assertFalse(self.rfile.exists())

    def test_review_time_left_caps_each_call_and_timeout_always_fails_closed(self):
        # Elapsed fake time can round just below the budget; the timeout must still go through fail.
        for left in (0.05, 0.1, 0.15, 0.3):
            with self.subTest(review_left=left):
                runner = StuckRunner(self.clock, "worker-show")
                with self.assertRaisesRegex(Failed, "timed out waiting for .*worker-show"):
                    self.collect(runner, timeout_s=1.0, review_left=lambda: left)
                self.assertEqual(runner.calls, [("worker-show", left)])

    def test_no_time_left_fails_closed_without_starting_call(self):
        for timeout_s, review_left in ((0.0, lambda: None), (1.0, lambda: 0.0)):
            with self.subTest(timeout_s=timeout_s):
                runner = StuckRunner(self.clock, "worker-show")
                with self.assertRaisesRegex(Failed, "no time left to start worker-show"):
                    self.collect(runner, timeout_s=timeout_s, review_left=review_left)
                self.assertEqual(runner.calls, [])

    def test_inbox_not_started_when_budget_spent_polling(self):
        runner = StuckRunner(self.clock, None)

        def spend(cmd, *args, **kwargs):
            out = runner(cmd, *args, **kwargs)
            self.clock.now += 0.3
            return out

        with self.assertRaisesRegex(Failed, "no time left to start inbox"):
            self.collect(spend, timeout_s=0.3)
        self.assertEqual([verb for verb, _ in runner.calls], ["worker-show"])

    def test_runner_failure_is_reported_once_with_its_own_reason(self):
        reports = []

        def failing(cmd, env, step, next_cmd, cwd=None, timeout=None):
            self.clock.now += timeout
            reports.append(step)
            raise Failed(f"{step} failed: orca auth error")

        with self.assertRaisesRegex(Failed, "^worker-show .* failed: orca auth error$"):
            self.collect(failing, timeout_s=0.3)
        self.assertEqual(len(reports), 1)


# A fake Orca that records its pid and its child's pid, ignores SIGTERM, and never answers in time.
STUB = """#!{python}
import os, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(4)"])
with open(os.environ["FIXTURE_PIDS"], "w") as fh:
    fh.write(f"{{os.getpid()}} {{child.pid}}")
time.sleep(4)
"""

# A collector process wired like the driver: run_ok runs each call through run_review_bounded and fails on nonzero.
COLLECTOR = """import os, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from workro import accept_policy as ap
stub, tmp, mode, timeout_s = sys.argv[2], sys.argv[3], sys.argv[4], float(sys.argv[5])
left = (lambda: 30.0) if mode == "review" else (lambda: None)
def fail(reason, next_cmd=None, rc=1):
    print(f"collector: {reason}", file=sys.stderr)
    raise SystemExit(rc or 1)
def run_ok(cmd, env, step, next_cmd, cwd=None, timeout=None):
    p = ap.run_review_bounded(cmd, env, cwd, timeout, left)
    if p.returncode:
        fail(f"{step} failed: {p.stderr.strip()}", next_cmd, p.returncode)
    return p.stdout
ap.collect_local_review_aware(stub, "dispatch-fixture-1", Path(tmp, "result.json"), 0.05, timeout_s, dict(os.environ),
                              ("owner/repo", "review-1", 1) if mode == "verdict" else None,
                              run_ok=run_ok, fail=fail, review_time_left=left)
"""


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    proc = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], text=True, capture_output=True, check=False)
    state = proc.stdout.strip()
    return proc.returncode == 0 and bool(state) and not state.startswith("Z")


class RealProcessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.stub = Path(self.tmp, "orca-stub")
        self.stub.write_text(STUB.format(python=sys.executable))
        self.stub.chmod(self.stub.stat().st_mode | stat.S_IXUSR)
        self.pids_file = Path(self.tmp, "pids")
        self.addCleanup(self._reap)

    def _pids(self):
        try:
            return [int(p) for p in self.pids_file.read_text().split()]
        except (OSError, ValueError):
            return []

    def _reap(self):
        for pid in self._pids():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def _start(self, mode, timeout_s):
        env = {**os.environ, "FIXTURE_PIDS": str(self.pids_file)}
        argv = [sys.executable, "-I", "-c", COLLECTOR, SRC, str(self.stub), self.tmp, mode, str(timeout_s)]
        return subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                start_new_session=True)

    def _assert_no_orphans(self):
        pids = self._pids()
        self.assertEqual(len(pids), 2)
        end = time.monotonic() + 0.6
        while any(_alive(pid) for pid in pids) and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual([pid for pid in pids if _alive(pid)], [])

    def _wait_for_pids(self, collector):
        end = time.monotonic() + 2.0
        while len(self._pids()) < 2 and time.monotonic() < end and collector.poll() is None:
            time.sleep(0.01)
        self.assertEqual(len(self._pids()), 2, "fake Orca never started")

    def test_stuck_sigterm_deaf_poll_ends_within_deadline(self):
        collector = self._start("plain", 0.3)
        self.addCleanup(lambda: collector.poll() is None and os.killpg(collector.pid, signal.SIGKILL))
        start = time.monotonic()
        try:
            _, err = collector.communicate(timeout=2.0)
        except subprocess.TimeoutExpired:
            self.fail("collection outlived its deadline")
        self.assertLess(time.monotonic() - start, 1.2)
        self.assertNotEqual(collector.returncode, 0)
        self.assertRegex(err, "worker-show .*failed: timed out waiting for .*budget")
        self._assert_no_orphans()

    def test_killed_collection_leaves_no_orphan_process(self):
        for mode, sig in (("plain", signal.SIGTERM), ("verdict", signal.SIGTERM), ("review", signal.SIGKILL)):
            with self.subTest(mode=mode, signal=sig.name):
                self._reap()
                self.pids_file.unlink(missing_ok=True)
                collector = self._start(mode, 3.0)
                try:
                    self._wait_for_pids(collector)
                    os.killpg(collector.pid, sig)
                    collector.wait(timeout=2.0)
                finally:
                    if collector.poll() is None:
                        os.killpg(collector.pid, signal.SIGKILL)
                        collector.wait()
                    collector.stderr.close()
                self._assert_no_orphans()


if __name__ == "__main__":
    unittest.main()
