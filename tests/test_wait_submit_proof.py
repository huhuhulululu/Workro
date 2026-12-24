"""bin/workro-run repeats a local_capacity answer only when nothing was submitted."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import runpy
import subprocess
from threading import Event
import unittest
from unittest.mock import patch

from workro import host_busy

DRIVER_PATH = Path(__file__).resolve().parents[1] / "bin" / "workro-run"
ROUTE, DISPATCH = ["route", "n1"], ["dispatch", "n1"]
EXCLUDED = [{"cand": "lane-a", "reason": "other_reason"}, {"cand": "lane-b", "reason": "local_capacity"}]
BUSY_ROUTE = {"routed": False, "reason": "backpressure", "excluded": EXCLUDED}
BUSY_DISPATCH = {"dispatched": False, "submitted": False, "dispatch_id": None, "dispatch_outcome": "refused",
                 "reason": "backpressure", "excluded": EXCLUDED}
RECEIPT = {"kind": "before_submit_point", "submitted": False, "reached_submit_point": False}
STARTED = {"dispatched": True, "status": "submitted", "dispatch_id": "ctx_ok"}


class WaitSubmitProofTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.driver = runpy.run_path(str(DRIVER_PATH))["run_json"].__globals__

    def drive(self, cmd, *replies, wait=30.0, after_sleep=None):
        """Run run_json on a virtual clock; return (calls, pauses, answer or None, stderr)."""
        now, calls, pauses, err = [0.0], [], [], io.StringIO()

        def fake_sh(argv, _env, cwd=None, timeout=None):
            reply = replies[min(len(calls), len(replies) - 1)]
            rc, doc = reply(now[0], len(calls)) if callable(reply) else reply
            calls.append(argv)
            return subprocess.CompletedProcess(argv, rc, json.dumps(doc), "")

        def fake_sleep(seconds):
            pauses.append(seconds)
            now[0] += seconds
            if after_sleep is not None:
                after_sleep(now[0])

        with patch.dict(self.driver, {"sh": fake_sh}), \
                patch.object(self.driver["time"], "monotonic", lambda: now[0]), \
                patch.object(self.driver["time"], "sleep", fake_sleep), contextlib.redirect_stderr(err):
            try:
                answer = self.driver["run_json"](cmd, {}, "cfg", "step", ["status"], wait)
            except SystemExit as exc:
                self.assertEqual(exc.code, 1)
                answer = None
        return len(calls), pauses, answer, err.getvalue()

    def test_a_busy_route_is_repeated_until_routed(self) -> None:
        routed = {"routed": True, "decision": {"placement": "local"}}
        calls, pauses, answer, err = self.drive(ROUTE, (1, BUSY_ROUTE), (0, routed))
        self.assertEqual((calls, pauses, answer), (2, [5.0], routed), err)

    def test_a_busy_route_stops_at_the_deadline(self) -> None:
        calls, pauses, answer, err = self.drive(ROUTE, (1, BUSY_ROUTE), wait=10.6)
        self.assertEqual((calls, answer), (3, None))
        self.assertEqual(pauses[:2], [5.0, 5.0])
        self.assertAlmostEqual(pauses[2], 0.6)
        self.assertAlmostEqual(sum(pauses), 10.6)
        self.assertIn("backpressure", err)

    def test_b_sign_of_a_submit_stops_after_one_call(self) -> None:
        for sign in (
            {"dispatch_id": "ctx_1"},
            {"dispatchId": "ctx_1"},
            {"submitted": True},
            {"dispatched": True},
            {"status": "unknown_submitted"},
            {"terminal_reason": "submission_unknown"},
            {"dispatch_outcome": "dispatched"},
            {"dispatch_outcome": "timed_out"},
            {"receipt": None},
            {"receipt": {**RECEIPT, "submitted": True}},
            {"receipt": {**RECEIPT, "reached_submit_point": True}},
        ):
            with self.subTest(sign=sign):
                calls, pauses, answer, err = self.drive(DISPATCH, (1, {**BUSY_DISPATCH, **sign}), (0, STARTED))
                self.assertEqual((calls, pauses, answer), (1, [], None))
                self.assertIn("step failed", err)

    def test_b_dispatch_answer_without_a_sign_is_repeated(self) -> None:
        for extra in ({}, {"receipt": RECEIPT}):
            with self.subTest(extra=extra):
                calls, pauses, answer, err = self.drive(DISPATCH, (1, {**BUSY_DISPATCH, **extra}), (0, STARTED))
                self.assertEqual((calls, pauses, answer), (2, [5.0], STARTED), err)

    def test_c_other_waits_keep_their_pause_with_or_without_the_list(self) -> None:
        def held(reason):
            return {"dispatched": False, "submitted": False, "status": "backpressure", "reason": reason,
                    "dispatch_outcome": "dispatch_failed", "receipt": {**RECEIPT, "reason": reason}}

        for doc, pause in (
            (held("local_saturated"), host_busy.PAUSE_S),
            (held("pool_cap_reached"), 5.0),
            ({"dispatched": False, "dispatch_outcome": "refused", "reason": "workro_inflight_cap"}, 5.0),
        ):
            for extra in ({}, {"excluded": EXCLUDED}):
                with self.subTest(reason=doc["reason"], extra=extra):
                    calls, pauses, answer, err = self.drive(DISPATCH, (1, {**doc, **extra}), (0, STARTED))
                    self.assertEqual((calls, pauses, answer), (2, [pause], STARTED), err)

    def test_waitable_sixty_second_cap_asks_thirteen_times_then_waits_for_a_free_seat(self) -> None:
        routed = {"routed": True, "decision": {"placement": "local"}}
        questions, seat_available = [], Event()

        def reply_for_seat(now, _call_number):
            questions.append(now)
            return (0, routed) if seat_available.is_set() else (1, BUSY_ROUTE)

        def free_seat_after_fifty_six_seconds(now):
            if now >= 56.0:
                seat_available.set()

        calls, pauses, answer, err = self.drive(ROUTE, reply_for_seat, wait=60.1, after_sleep=free_seat_after_fifty_six_seconds)
        self.assertLessEqual(calls, 13, err)
        self.assertEqual((calls, answer), (13, routed), err)
        self.assertEqual(questions, [float(seconds) for seconds in range(0, 61, 5)])
        self.assertEqual(pauses, [5.0] * 12)
        self.assertTrue(seat_available.is_set())


if __name__ == "__main__":
    unittest.main()
