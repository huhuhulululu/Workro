"""Tests for split worker seat release retries (order s2splitseat)."""
from __future__ import annotations

import json
import unittest
from contextlib import contextmanager
from unittest import mock

from tests import test_s1b_split_worker as harness
from workro import host_reservations, split_worker

_LIVE = "reservation_live"
_BUSY = split_worker._LOCK_BUSY
_REPEATS = split_worker._RELEASE_REPEATS


class ReleaseSeatUnitTests(unittest.TestCase):
    def _call(self, answers, poll_s=2.0):
        clock = harness._FakeClock()
        queue = list(answers)
        calls = []

        def release(*_args, **_kwargs):
            calls.append(None)
            return queue.pop(0)

        with mock.patch.object(host_reservations, "release", release):
            ok, reason = split_worker._release_seat("tok", 1, "launch", object(), object(), poll_s, clock.sleep)
        return ok, reason, calls, clock.sleeps

    def test_reservation_live_once_then_free(self) -> None:
        ok, reason, calls, sleeps = self._call([(False, _LIVE), (True, None)])
        self.assertEqual((ok, reason, len(calls), sleeps), (True, None, 2, [2.0]))

    def test_busy_and_live_share_retry_budget(self) -> None:
        mix = [(False, _BUSY), (False, _LIVE)] * (_REPEATS // 2 + 1)
        mix = mix[: _REPEATS]
        mix.append((False, _LIVE))
        ok, reason, calls, sleeps = self._call(mix)
        self.assertEqual((ok, reason, len(calls), sleeps), (False, _LIVE, _REPEATS + 1, [2.0] * _REPEATS))

    def test_immediate_answers_use_one_call(self) -> None:
        for reason in (
            "stale_fence",
            "fence_mismatch",
            "attempt_token_conflict",
            "invalid_reservation_input",
            "terminal_close_failed",
        ):
            with self.subTest(reason=reason):
                ok, got, calls, sleeps = self._call([(False, reason)])
                self.assertEqual((ok, got, len(calls), sleeps), (False, reason, 1, []))

    def test_not_found_returns_without_retry(self) -> None:
        ok, reason, calls, sleeps = self._call([(False, "not_found")])
        self.assertEqual((ok, reason, len(calls), sleeps), (False, "not_found", 1, []))


class ReleaseSeatResumeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = harness.SplitWorkerTests("test_one_goal_starts_once_takes_and_frees_seat_and_writes_specs")
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.clock = harness._FakeClock()
        self.goal, self.out = self.fx._case("seat-live-resume")

    @contextmanager
    def _transient_release(self, tries, *, reason=_LIVE):
        real_release, calls = host_reservations.release, []

        def stub(*args, **kwargs):
            calls.append(args)
            if len(calls) <= tries:
                return False, reason
            return real_release(*args, **kwargs)

        with mock.patch.object(host_reservations, "release", stub):
            yield calls

    def _run(self) -> tuple[int, str | None, str]:
        source = split_worker.worker_reply_source(
            self.fx.state,
            timeout_s=60.0,
            poll_s=2.0,
            clock=self.clock,
            sleep=self.clock.sleep,
        )
        code, out, err = self.fx._run(self.goal, self.out, reply_source=source)
        return code, (self.fx._kind(out) if code else None), err

    def _state(self) -> dict:
        path, = (self.fx.state / "split-workers").glob("*/state.json")
        return json.loads(path.read_text(encoding="utf-8"))

    def test_reservation_live_once_then_run_uses_plan(self) -> None:
        with self._transient_release(1):
            code, kind, err = self._run()
        self.assertEqual((code, kind, len(self.fx._starts()), self.clock.sleeps), (0, None, 1, [2.0]), err)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["alpha.json", "alpha.md", "beta.json", "beta.md"])
        self.assertEqual(self.fx._seats(), {})

    def test_exhausted_live_release_refused_then_resume_without_second_start(self) -> None:
        with self._transient_release(_REPEATS + 1):
            code, kind, err = self._run()
        self.assertEqual(
            (code, kind, len(self.fx._starts()), self.clock.sleeps, self._state()["status"]),
            (1, _LIVE, 1, [2.0] * _REPEATS, "released"),
            err,
        )
        starts_before = len(self.fx._starts())
        self.clock.sleeps.clear()
        code2, _, err2 = self._run()
        self.assertEqual((code2, len(self.fx._starts()), self.fx._seats(), self.clock.sleeps), (0, starts_before, {}, []), err2)
        self.assertEqual(self._state()["status"], "finished")


if __name__ == "__main__":
    unittest.main()