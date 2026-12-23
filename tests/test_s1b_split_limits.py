"""Seat and worker limits for the split reply worker. Imports the fake clock and fixture only."""
from __future__ import annotations

import unittest

from tests import test_s1b_split_worker as harness


class SplitLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = harness.SplitWorkerTests("test_free_seat_on_first_ask_does_not_sleep")
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()

    def _source(self, clock, poll_s, sleep=None):
        return harness.split_worker.worker_reply_source(
            self.fx.state, poll_s=poll_s, clock=clock, sleep=sleep or clock.sleep)

    def _run(self, tag, source):
        return self.fx._run(*self.fx._case(tag), reply_source=source)

    def test_default_limits_are_seat_1800_and_worker_900(self) -> None:
        clock = harness._FakeClock()
        self.fx._set_orca("timeout")
        code, out, _ = self._run("limit-worker", self._source(clock, 900))
        self.assertEqual((code, self.fx._kind(out), clock.sleeps), (1, "split_worker_timeout", [900.0]))
        self.fx._occupy_seat()
        seat_clock = harness._FakeClock()
        before = len(self.fx._starts())
        code, out, _ = self._run("limit-seat", self._source(seat_clock, 1800))
        self.assertEqual((code, self.fx._kind(out), seat_clock.sleeps, len(self.fx._starts())),
                         (1, "pool_cap_reached", [1800.0], before))

    def test_seat_wait_does_not_shorten_worker_limit(self) -> None:
        self.fx._occupy_seat()
        self.fx._set_orca("timeout")
        clock = harness._FakeClock()
        origin = clock.now

        def free_at_1000(seconds: float) -> None:
            clock.sleep(seconds)
            if clock.now - origin == 1000:
                self.assertEqual(harness.host_reservations.release("occupied", 1, config_dir=self.fx.cfg), (True, None))

        code, out, _ = self._run("seat-then-worker", self._source(clock, 1000, free_at_1000))
        self.assertEqual((code, self.fx._kind(out), clock.sleeps, len(self.fx._starts()), clock.now - origin),
                         (1, "split_worker_timeout", [1000.0, 900.0], 1, 1900.0))

    def test_full_seat_wait_refuses_without_starting(self) -> None:
        self.fx._occupy_seat()
        clock = harness._FakeClock()
        code, out, _ = self._run("seat-full", self._source(clock, 1800))
        self.assertEqual((code, self.fx._kind(out), clock.sleeps, self.fx._starts()),
                         (1, "pool_cap_reached", [1800.0], []))

    def test_worker_timeout_frees_seat_and_resume_starts_again(self) -> None:
        self.fx._set_orca("timeout")
        clock = harness._FakeClock()
        goal, out_d = self.fx._case("worker-stop")
        code, out, _ = self.fx._run(goal, out_d, reply_source=self._source(clock, 900))
        stops = [entry for entry in self.fx._log() if entry["argv"][:2] == ["orchestration", "worker-stop"]]
        self.assertEqual((code, self.fx._kind(out), clock.sleeps, len(stops), self.fx._seats()),
                         (1, "split_worker_timeout", [900.0], 1, {}))
        self.fx._set_orca("ok")
        code2, _, err = self.fx._run(goal, out_d)
        self.assertEqual((code2, len(self.fx._starts())), (0, 2), err)
