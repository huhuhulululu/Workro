"""s9-collect-deadline: the overall deadline bounds every call and sleep in collect_local_review_aware."""
import json
import os
from pathlib import Path
import subprocess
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

    def fail_cb(self, reason, next_cmd=None, rc=1):
        self.failures.append(reason)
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
                self.assertIn("worker-show exceeded the remaining budget", self.failures[0])

    def test_inbox_timeout_expired_becomes_fail(self):
        clock = FakeClock()
        orca = FakeOrca(clock, ["succeeded"], raise_on="inbox")
        with self.assertRaises(Failed):
            self.collect(clock, orca)
        self.assertEqual(orca.calls, [("worker-show", 10.0), ("inbox", 9.0)])
        self.assertIn("inbox exceeded the remaining budget", self.failures[0])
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


if __name__ == "__main__":
    unittest.main()
