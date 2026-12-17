"""s9-collect-deadline: the overall deadline bounds every call and sleep in collect_local_review_aware."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from workro import accept_policy
from workro.exec_local_support import verdict_path_for


class Failed(Exception):
    pass


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _show(state, run_id="run-1"):
    return json.dumps({"ok": True, "result": {"state": state, "runId": run_id}})


def _inbox(did):
    payload = {"dispatchId": did, "taskId": "t-1", "outcome": "succeeded"}
    return json.dumps({"ok": True, "result": {"messages": [{"type": "worker_done", "payload": payload}]}})


class FakeOrca:
    """Scripted worker-show/inbox responses; each call advances the fake clock by `cost`."""

    def __init__(self, clock, states, *, did="d-1", cost=1.0, raise_on=None):
        self.clock, self.states, self.did, self.cost, self.raise_on = clock, list(states), did, cost, raise_on
        self.calls = []

    def run_ok(self, cmd, env, step, next_cmd, cwd=None, timeout=None):
        kind = cmd[2]
        self.calls.append((kind, timeout))
        self.clock.now += self.cost
        if self.raise_on == kind:
            raise subprocess.TimeoutExpired(cmd, timeout)
        if kind == "worker-show":
            return _show(self.states.pop(0) if len(self.states) > 1 else self.states[0])
        return _inbox(self.did)


class CollectDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rfile = Path(self.tmp.name, "report.json")
        self.failures = []
        self.next_cmds = []

    def fail_cb(self, reason, next_cmd=None, rc=1):
        self.failures.append(reason)
        self.next_cmds.append(next_cmd)
        raise Failed(reason)

    def collect(self, clock, orca, *, timeout_s=10.0, poll_s=3.0, verdict_ref=None, review_left=None):
        accept_policy.collect_local_review_aware(
            "orca", orca.did, self.rfile, poll_s, timeout_s, {}, verdict_ref,
            run_ok=orca.run_ok, fail=self.fail_cb,
            review_time_left=review_left or (lambda: None), clock=clock, sleep=clock.sleep)

    def verdict_ref(self):
        state_dir = os.path.realpath(self.tmp.name)
        ref = (state_dir, "rev-1", 1)
        vp = verdict_path_for(state_dir, "rev-1", "rev-1", 1)
        os.makedirs(os.path.dirname(vp), exist_ok=True)
        Path(vp).write_text("{}\n", encoding="utf-8")
        return ref, vp

    def test_timeouts_shrink_with_remaining_budget_without_verdict_ref(self):
        clock = FakeClock()
        orca = FakeOrca(clock, ["running", "running", "succeeded"])
        self.collect(clock, orca)
        self.assertEqual(orca.calls, [("worker-show", 10.0), ("worker-show", 6.0), ("worker-show", 2.0), ("inbox", 1.0)])
        self.assertEqual(clock.sleeps, [3.0, 3.0])
        self.assertEqual(json.loads(self.rfile.read_text())["dispatchId"], "d-1")
        self.assertEqual(self.failures, [])

    def test_timeouts_shrink_with_remaining_budget_with_verdict_ref(self):
        ref, vp = self.verdict_ref()
        clock = FakeClock()
        orca = FakeOrca(clock, ["running", "succeeded"])
        self.collect(clock, orca, verdict_ref=ref)
        self.assertEqual(orca.calls, [("worker-show", 10.0), ("worker-show", 6.0), ("inbox", 5.0)])
        self.assertEqual(json.loads(self.rfile.read_text())["reportPath"], vp)

    def test_sleep_never_exceeds_remaining_budget(self):
        clock = FakeClock()
        orca = FakeOrca(clock, ["running"], cost=0.5)
        with self.assertRaises(Failed):
            self.collect(clock, orca, timeout_s=4.0, poll_s=10.0)
        # Budget 4: call (0.5) then sleep caps at 3.5; budget spent, so no further call.
        self.assertEqual(clock.sleeps, [3.5])
        self.assertEqual(orca.calls, [("worker-show", 4.0)])
        self.assertIn("timed out waiting for d-1", self.failures[0])
        self.assertFalse(self.rfile.exists())

    def test_sleep_capped_by_review_budget(self):
        clock = FakeClock()
        orca = FakeOrca(clock, ["running", "succeeded"], cost=0.0)
        self.collect(clock, orca, timeout_s=10.0, poll_s=5.0, review_left=lambda: 0.25)
        self.assertEqual(clock.sleeps, [0.25])

    def test_sleep_uses_budget_sampled_after_review_callback(self):
        clock = FakeClock(start=0.0)
        orca = FakeOrca(clock, ["running"], cost=0.5)

        def slow_review_left():
            clock.now += 0.25
            return 10.0

        with self.assertRaises(Failed):
            self.collect(clock, orca, timeout_s=1.0, poll_s=5.0, review_left=slow_review_left)
        # Call ends at 0.5, callback ends at 0.75: only 0.25 left, so the sleep is 0.25.
        self.assertEqual(clock.sleeps, [0.25])
        self.assertEqual(clock.now, 1.0)
        self.assertEqual(orca.calls, [("worker-show", 1.0)])

    def test_review_callback_spending_budget_fails_before_sleep(self):
        clock = FakeClock(start=0.0)
        orca = FakeOrca(clock, ["running"], cost=0.5)

        def slow_review_left():
            clock.now += 0.75
            return 10.0

        with self.assertRaises(Failed):
            self.collect(clock, orca, timeout_s=1.0, poll_s=5.0, review_left=slow_review_left)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(orca.calls, [("worker-show", 1.0)])
        self.assertIn("state=running", self.failures[0])

    def test_worker_show_timeout_expired_becomes_fail(self):
        for ref in (None, self.verdict_ref()[0]):
            with self.subTest(verdict_ref=ref is not None):
                self.failures.clear()
                clock = FakeClock()
                orca = FakeOrca(clock, ["running"], raise_on="worker-show")
                with self.assertRaises(Failed):
                    self.collect(clock, orca, verdict_ref=ref)
                self.assertEqual(len(self.failures), 1)
                self.assertIn("worker-show d-1 call timed out with 9s of the poll budget left", self.failures[0])
                self.assertNotIn("timed out waiting", self.failures[0])

    def test_inbox_timeout_expired_becomes_fail(self):
        clock = FakeClock()
        orca = FakeOrca(clock, ["succeeded"], raise_on="inbox")
        with self.assertRaises(Failed):
            self.collect(clock, orca)
        self.assertEqual(orca.calls, [("worker-show", 10.0), ("inbox", 9.0)])
        self.assertIn("inbox d-1 call timed out with 8s of the poll budget left", self.failures[0])
        self.assertNotIn("timed out waiting", self.failures[0])
        self.assertFalse(self.rfile.exists())

    def test_expired_budget_fails_before_inbox_call(self):
        clock = FakeClock()
        orca = FakeOrca(clock, ["succeeded"], cost=10.0)
        with self.assertRaises(Failed):
            self.collect(clock, orca, timeout_s=10.0)
        self.assertEqual(orca.calls, [("worker-show", 10.0)])
        self.assertIn("state=succeeded", self.failures[0])

    def test_zero_budget_fails_before_any_call(self):
        for ref in (None, self.verdict_ref()[0]):
            with self.subTest(verdict_ref=ref is not None):
                self.failures.clear()
                clock = FakeClock()
                orca = FakeOrca(clock, ["running"])
                with self.assertRaises(Failed):
                    self.collect(clock, orca, timeout_s=0.0, verdict_ref=ref)
                self.assertEqual(orca.calls, [])
                self.assertIn("state=unknown", self.failures[0])

    def test_fail_returning_does_not_continue_past_budget(self):
        clock = FakeClock()
        orca = FakeOrca(clock, ["running"], raise_on="worker-show")
        seen = []
        accept_policy.collect_local_review_aware(
            "orca", "d-1", self.rfile, 1.0, 5.0, {}, None, run_ok=orca.run_ok,
            fail=lambda reason, next_cmd=None: seen.append(reason), review_time_left=lambda: None,
            clock=clock, sleep=clock.sleep)
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(orca.calls), 1)
        self.assertFalse(self.rfile.exists())

    def test_real_clock_subsecond_deadline_bounds_polling(self):
        calls = []

        def run_ok(cmd, env, step, next_cmd, cwd=None, timeout=None):
            calls.append(timeout)
            return _show("running")

        with self.assertRaises(Failed):
            accept_policy.collect_local_review_aware(
                "orca", "d-1", self.rfile, 0.05, 0.2, {}, None, run_ok=run_ok, fail=self.fail_cb,
                review_time_left=lambda: None)
        self.assertTrue(calls)
        self.assertTrue(all(t is not None and 0.0 < t <= 0.2 for t in calls))
        self.assertEqual(calls, sorted(calls, reverse=True))

    def test_timeout_expired_at_overall_deadline_reports_timed_out_waiting(self):
        clock = FakeClock()
        calls = []

        def run_ok(cmd, env, step, next_cmd, cwd=None, timeout=None):
            # Each call costs up to 4s; the second (3s budget after a 3s sleep) runs out the deadline.
            calls.append(timeout)
            clock.now += min(timeout, 4.0)
            if len(calls) == 2:
                raise subprocess.TimeoutExpired(cmd, timeout)
            return _show("running")

        with self.assertRaises(Failed):
            accept_policy.collect_local_review_aware(
                "orca", "d-1", self.rfile, 3.0, 10.0, {}, None, run_ok=run_ok, fail=self.fail_cb,
                review_time_left=lambda: None, clock=clock, sleep=clock.sleep)
        self.assertEqual(calls, [10.0, 3.0])
        self.assertEqual(self.failures, ["timed out waiting for d-1 (state=running)"])
        self.assertIn("worker-show", self.next_cmds[0])
        self.assertIn("--dispatch d-1", self.next_cmds[0])
        self.assertFalse(self.rfile.exists())


class CollectDeadlineSubprocessTests(unittest.TestCase):
    """Real child processes through run_review_bounded, wired like the workro-run driver's run_ok."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rfile = Path(self.tmp.name, "report.json")
        self.orca = Path(self.tmp.name, "orca-stub")
        self.orca.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n", encoding="utf-8")
        self.orca.chmod(0o755)
        self.failures = []

    def fail_cb(self, reason, next_cmd=None, rc=1):
        self.failures.append((reason, next_cmd))
        raise Failed(reason)

    def collect(self, timeout_s, review_left):
        def run_ok(cmd, env, step, next_cmd, cwd=None, timeout=None):
            p = accept_policy.run_review_bounded(cmd, env, cwd, timeout, review_left)
            if p.returncode != 0:
                self.fail_cb(f"{step} failed: {p.stderr}", next_cmd, p.returncode)
            return p.stdout

        with self.assertRaises(Failed):
            accept_policy.collect_local_review_aware(
                str(self.orca), "d-1", self.rfile, 0.01, timeout_s, {}, None,
                run_ok=run_ok, fail=self.fail_cb, review_time_left=review_left)
        self.assertEqual(len(self.failures), 1)
        self.assertFalse(self.rfile.exists())
        return self.failures[0]

    def test_overall_deadline_expiring_during_worker_show_reports_timed_out_waiting(self):
        reason, next_cmd = self.collect(0.2, lambda: None)
        self.assertEqual(reason, "timed out waiting for d-1 (state=unknown)")
        self.assertNotIn("failed", reason)
        self.assertIn("worker-show", next_cmd)

    def test_call_timing_out_while_poll_budget_remains_keeps_distinct_failure(self):
        # The review budget (0.2s) binds before the 30s poll budget: not a deadline expiry.
        reason, next_cmd = self.collect(30.0, lambda: 0.2)
        self.assertTrue(reason.startswith("worker-show d-1 failed:"), reason)
        self.assertIn("timed out after", reason)
        self.assertNotIn("timed out waiting", reason)
        self.assertIn("worker-show", next_cmd)

    def test_run_review_bounded_outside_collect_still_returns_result(self):
        p = accept_policy.run_review_bounded([str(self.orca)], {}, None, 0.2, lambda: None)
        self.assertEqual(p.returncode, 127)
        self.assertIn("timed out after", p.stderr)


if __name__ == "__main__":
    unittest.main()
