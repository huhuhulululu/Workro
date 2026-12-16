"""Every Orca call made while collecting a local result is bounded by the remaining deadline."""
from __future__ import annotations

import json
import os
from pathlib import Path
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


class Failed(SystemExit):
    """Mirrors the driver: fail() ends the run by raising SystemExit."""


def fail(reason, next_cmd=None, rc=1):
    raise Failed(reason)


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def module(self):
        return types.SimpleNamespace(monotonic=self.monotonic, sleep=self.sleep, time=time.time)


class StuckRunner:
    """Fake run_ok: the named call never returns on its own; it only ends when its timeout fires."""

    def __init__(self, clock, stuck, *, show_state="succeeded"):
        self.clock, self.stuck, self.show_state, self.calls = clock, stuck, show_state, []

    def __call__(self, cmd, env, step, next_cmd, cwd=None, timeout=None):
        verb = cmd[2]
        self.calls.append((verb, timeout))
        if verb == self.stuck:
            if timeout is None:
                raise AssertionError(f"{verb} started without a timeout would hang forever")
            self.clock.now += timeout
            raise subprocess.TimeoutExpired(cmd, timeout)
        if verb == "worker-show":
            return json.dumps({"result": {"state": self.show_state}})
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

    def collect(self, runner, *, timeout_s=0.3, review_left=lambda: None, verdict_ref=None, orca="orca"):
        accept_policy.collect_local_review_aware(orca, DID, self.rfile, 0.05, timeout_s, {}, verdict_ref,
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
        self.assertIsNotNone(runner.calls[1][1])
        self.assertLessEqual(self.clock.now - start, 0.3 + 1e-9)
        self.assertFalse(self.rfile.exists())

    def test_review_time_left_caps_each_call(self):
        runner = StuckRunner(self.clock, "worker-show")
        with self.assertRaises(Failed):
            self.collect(runner, timeout_s=0.3, review_left=lambda: 0.1)
        self.assertEqual(runner.calls, [("worker-show", 0.1)])

    def test_no_time_left_fails_closed_without_starting_call(self):
        runner = StuckRunner(self.clock, "worker-show")
        with self.assertRaisesRegex(Failed, "no time left to start worker-show"):
            self.collect(runner, timeout_s=0.0)
        self.assertEqual(runner.calls, [])

    def test_inbox_not_started_when_budget_spent_polling(self):
        runner = StuckRunner(self.clock, None)
        original = runner.__call__

        def spend(cmd, *args, **kwargs):
            out = original(cmd, *args, **kwargs)
            self.clock.now += 0.3
            return out

        with self.assertRaisesRegex(Failed, "timed out waiting for .*inbox"):
            self.collect(spend, timeout_s=0.3)
        self.assertEqual([verb for verb, _ in runner.calls], ["worker-show"])


STUB = """#!{python}
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3)"])
with open(os.environ["FIXTURE_PIDS"], "w") as fh:
    fh.write(f"{{os.getpid()}} {{child.pid}}")
time.sleep(3)
"""


def _alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError, IndexError):
        return False


@unittest.skipUnless(sys.platform.startswith("linux"), "uses /proc to check for orphans")
class CollectorKillTests(unittest.TestCase):
    def test_killed_collection_leaves_no_orphan_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp, "orca-stub")
            stub.write_text(STUB.format(python=sys.executable))
            stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
            pids_file = Path(tmp, "pids")
            env = {**os.environ, "FIXTURE_PIDS": str(pids_file)}
            review_left = lambda: None

            def run_ok(cmd, env, step, next_cmd, cwd=None, timeout=None):
                proc = accept_policy.run_review_bounded(cmd, env, cwd, timeout, review_left)
                if proc.returncode:
                    fail(f"{step} failed: {proc.stderr.strip()}")
                return proc.stdout

            start = time.monotonic()
            with self.assertRaisesRegex(Failed, "timed out waiting for .*worker-show"):
                accept_policy.collect_local_review_aware(str(stub), DID, Path(tmp, "result.json"), 0.05, 0.5, env, None,
                                                         run_ok=run_ok, fail=fail, review_time_left=review_left)
            self.assertLess(time.monotonic() - start, 1.5)
            pids = [int(p) for p in pids_file.read_text().split()]
            self.assertEqual(len(pids), 2)
            end = time.monotonic() + 1.0
            while any(_alive(pid) for pid in pids) and time.monotonic() < end:
                time.sleep(0.02)
            self.assertEqual([pid for pid in pids if _alive(pid)], [])


if __name__ == "__main__":
    unittest.main()
