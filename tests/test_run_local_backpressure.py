"""Tests for local host backpressure and seat-lock retry waiting in bin/workro-run."""
from __future__ import annotations

import contextlib
from dataclasses import asdict
import io
import json
from pathlib import Path
import runpy
import subprocess
import threading
import unittest
from unittest.mock import patch

from workro import dispatch, exec_local, host_busy, slot_hold

DRIVER_PATH = Path(__file__).resolve().parents[1] / "bin" / "workro-run"


def _form1_doc(
    reason: str = "local_saturated",
    *,
    receipt_reason: str | None = None,
    dispatch_outcome: object = "dispatch_failed",
    include_outcome: bool = True,
) -> dict:
    doc = {
        "dispatched": False,
        "status": "backpressure",
        "submitted": False,
        "dispatch_id": None,
        "reason": reason,
        "receipt": {
            "kind": "before_submit_point",
            "lane": "local_orca_worker",
            "lane_id": "local_orca_worker",
            "task_id": "t1",
            "node_id": "t1-impl",
            "attempt_id": 1,
            "submit_point": "orca_worker_start",
            "reached_submit_point": False,
            "submitted": False,
            "reason": reason if receipt_reason is None else receipt_reason,
        },
    }
    if include_outcome:
        doc["dispatch_outcome"] = dispatch_outcome
    return doc


def _route_doc(reason: str = "seats_unreadable") -> dict:
    return {"routed": False, "reason": reason, "excluded": []}


def _refusal_doc(reason: str = "reservation_lock_timeout", **extra: object) -> dict:
    return {"dispatched": False, "dispatch_outcome": "refused", "reason": reason, **extra}


class PauseSecondsTableTests(unittest.TestCase):
    def test_form1_allowed_reasons_receipts_and_outcomes(self) -> None:
        self.assertEqual(host_busy.PAUSE_S, 10.0)
        for reason in host_busy.BACKPRESSURE_REASONS:
            allowed_outcomes: list[tuple[bool, object]] = [
                (False, None),
                (True, "refused"),
                (True, "dispatch_failed"),
            ]
            if reason == "reservation_lock_timeout":
                allowed_outcomes.append((True, "timed_out"))
            for receipt_reason in (reason, f"before_submit_point:{reason}"):
                for include_outcome, outcome in allowed_outcomes:
                    for is_route in (False, True):
                        doc = _form1_doc(
                            reason,
                            receipt_reason=receipt_reason,
                            dispatch_outcome=outcome,
                            include_outcome=include_outcome,
                        )
                        with self.subTest(reason=reason, receipt_reason=receipt_reason, outcome=outcome, is_route=is_route):
                            self.assertEqual(host_busy.pause_seconds(is_route, doc), host_busy.PAUSE_S)

            if reason != "reservation_lock_timeout":
                with self.subTest(reason=reason, rejected_outcome="timed_out"):
                    doc = _form1_doc(reason, dispatch_outcome="timed_out")
                    self.assertEqual(host_busy.pause_seconds(False, doc), 0.0)

    def test_form1_matches_real_dispatch_outcome(self) -> None:
        record = exec_local.DispatchRecord(
            lane="local_orca_worker",
            task_id="t1",
            node_id="t1-impl",
            attempt_id=1,
            node_type="implement",
            agent="codex",
            model="gpt-5",
            effort="high",
            account_handle="acct-fixture",
            target_repo_key="owner/repo",
            base_sha="a" * 40,
            owned_files=("src/app.py",),
            spec_text="fixture",
            family="openai",
            fence=1,
        )
        for reason in host_busy.BACKPRESSURE_REASONS:
            result = exec_local._result_from_dispatch(
                record,
                status="backpressure",
                submitted=False,
                retryable=True,
                slot_kept=False,
                submit_point="orca_worker_start",
                reason=reason,
                receipt=exec_local._build_before_submit_receipt(
                    record, submit_point="orca_worker_start", reason=reason
                ),
            )
            doc = {
                "dispatched": False,
                "dispatch_outcome": dispatch._dispatch_outcome(result),
                "route": {"lane": "local_orca_worker", "placement": "local"},
                **asdict(result),
            }
            with self.subTest(reason=reason, outcome=doc["dispatch_outcome"]):
                self.assertEqual(host_busy.pause_seconds(False, doc), host_busy.PAUSE_S)

    def test_form2_route_and_driver_refusal_allowed_and_strict(self) -> None:
        for reason in ("seats_unreadable", "reservation_lock_timeout"):
            with self.subTest(kind="route_no_outcome", reason=reason):
                self.assertEqual(host_busy.pause_seconds(True, _route_doc(reason)), host_busy.PAUSE_S)
            with self.subTest(kind="route_refused", reason=reason):
                self.assertEqual(
                    host_busy.pause_seconds(True, {**_route_doc(reason), "dispatch_outcome": "refused"}),
                    host_busy.PAUSE_S,
                )
            with self.subTest(kind="driver_refusal", reason=reason):
                proc = slot_hold._refusal(["dispatch"], reason)
                self.assertEqual(host_busy.pause_seconds(False, json.loads(proc.stdout)), host_busy.PAUSE_S)
            with self.subTest(kind="driver_refusal_with_slot_reason", reason=reason):
                proc = slot_hold._refusal(["dispatch"], reason, "seat_lock_busy")
                self.assertEqual(host_busy.pause_seconds(False, json.loads(proc.stdout)), host_busy.PAUSE_S)

            # Strict Form 2 bounds: non-refused outcomes, extra keys, or route shape without is_route close.
            for bad_outcome in ("dispatch_failed", "timed_out"):
                with self.subTest(kind="route_bad_outcome", reason=reason, outcome=bad_outcome):
                    self.assertEqual(
                        host_busy.pause_seconds(True, {**_route_doc(reason), "dispatch_outcome": bad_outcome}),
                        0.0,
                    )
                with self.subTest(kind="refusal_bad_outcome", reason=reason, outcome=bad_outcome):
                    self.assertEqual(
                        host_busy.pause_seconds(False, {**_refusal_doc(reason), "dispatch_outcome": bad_outcome}),
                        0.0,
                    )
            with self.subTest(kind="refusal_extra_field", reason=reason):
                self.assertEqual(host_busy.pause_seconds(False, _refusal_doc(reason, extra="nope")), 0.0)
            with self.subTest(kind="route_shape_not_route", reason=reason):
                self.assertEqual(host_busy.pause_seconds(False, _route_doc(reason)), 0.0)

    def test_reads_pause_s_at_call_time(self) -> None:
        with patch.object(host_busy, "PAUSE_S", 0.125):
            self.assertEqual(host_busy.pause_seconds(False, _form1_doc()), 0.125)
            self.assertEqual(host_busy.pause_seconds(True, _route_doc()), 0.125)
            self.assertEqual(host_busy.pause_seconds(False, _refusal_doc()), 0.125)

    def test_closing_fields_always_return_zero_for_all_forms(self) -> None:
        bases = (
            ("form1", False, _form1_doc("local_saturated")),
            ("route", True, _route_doc("seats_unreadable")),
            ("driver_refusal", False, _refusal_doc("reservation_lock_timeout")),
        )
        word_mutations = [
            (f"{field}={word}", {field: word})
            for word in ("submission_unknown", "unknown_submitted", "submitted", "dispatched")
            for field in ("status", "reason", "slot_reason", "terminal_reason", "failure_class", "dispatch_outcome")
        ]
        mutations = [
            ("dispatched_true", {"dispatched": True}),
            ("dispatched_int", {"dispatched": 0}),
            ("submitted_true", {"submitted": True}),
            ("submitted_none", {"submitted": None}),
            ("dispatch_id", {"dispatch_id": "ctx_123"}),
            ("dispatch_id_empty", {"dispatch_id": ""}),
            ("dispatch_outcome_dispatched", {"dispatch_outcome": "dispatched"}),
            (
                "receipt_past_submit_reached",
                {"receipt": {"kind": "before_submit_point", "submitted": False, "reached_submit_point": True, "reason": "local_saturated"}},
            ),
            (
                "receipt_past_submit_submitted",
                {"receipt": {"kind": "before_submit_point", "submitted": True, "reached_submit_point": False, "reason": "local_saturated"}},
            ),
            (
                "receipt_other_kind",
                {"receipt": {"kind": "submitted", "submitted": False, "reached_submit_point": False, "reason": "local_saturated"}},
            ),
            (
                "receipt_state_submitted",
                {"receipt": {"kind": "before_submit_point", "state": "submitted", "submitted": False, "reached_submit_point": False, "reason": "local_saturated"}},
            ),
            (
                "receipt_dispatch_id",
                {"receipt": {"kind": "before_submit_point", "submitted": False, "reached_submit_point": False, "reason": "local_saturated", "dispatch_id": "ctx_1"}},
            ),
            (
                "receipt_terminal_unknown",
                {"receipt": {"kind": "before_submit_point", "submitted": False, "reached_submit_point": False, "reason": "local_saturated", "terminal_reason": "submission_unknown"}},
            ),
            ("wrong_type_reason_list", {"reason": ["local_saturated"]}),
            ("wrong_type_receipt_int", {"receipt": 123}),
            ("wrong_type_receipt_none", {"receipt": None}),
            ("wrong_type_dispatch_id_int", {"dispatch_id": 7}),
            ("wrong_type_outcome_int", {"dispatch_outcome": 1}),
            ("wrong_type_slot_reason_dict", {"slot_reason": {"k": "v"}}),
            *word_mutations,
        ]
        for form_name, is_route, base in bases:
            for mut_name, patch_fields in mutations:
                doc = {**base, **patch_fields}
                with self.subTest(form=form_name, mutation=mut_name):
                    self.assertEqual(host_busy.pause_seconds(is_route, doc), 0.0)

        # Receipt reason mismatch on Form 1 and unexpected top-level types never raise.
        self.assertEqual(
            host_busy.pause_seconds(False, _form1_doc("local_saturated", receipt_reason="active_workers_saturated")),
            0.0,
        )
        for bad_is_route, bad_doc in (
            (False, None),
            (False, []),
            (False, "backpressure"),
            ("yes", _route_doc()),
            (1, _route_doc()),
            (True, {**_route_doc(), "routed": True}),
            (True, {**_route_doc(), "excluded": "not-a-list"}),
            (True, {1: "non-string-key", "reason": "seats_unreadable"}),
        ):
            with self.subTest(bad_is_route=bad_is_route, bad_doc=bad_doc):
                self.assertEqual(host_busy.pause_seconds(bad_is_route, bad_doc), 0.0)

    def test_ledger_unreadable_and_unknown_reason_always_close(self) -> None:
        for reason in ("ledger_unreadable", "unknown_reason", "pool_cap_reached"):
            for is_route, doc in (
                (False, _form1_doc(reason)),
                (True, _route_doc(reason)),
                (False, _refusal_doc(reason)),
            ):
                with self.subTest(reason=reason, is_route=is_route, doc=doc):
                    self.assertEqual(host_busy.pause_seconds(is_route, doc), 0.0)
        self.assertEqual(host_busy.pause_seconds(False, _refusal_doc("seats_unreadable", slot_reason="ledger_unreadable")), 0.0)


class _VirtualClock:
    def __init__(self, on_sleep=None) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []
        self._on_sleep = on_sleep

    def monotonic(self) -> float:
        return self.now

    def sleep(self, dt: float) -> None:
        step = max(0.0, float(dt))
        if self._on_sleep is not None:
            self._on_sleep(step)
        self.sleeps.append(step)
        self.now += step


class RunJsonLocalBackpressureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.driver = runpy.run_path(str(DRIVER_PATH))["run_json"].__globals__

    def _invoke_run_json(self, cmd, replies, *, capacity_wait=30.0, clock=None, review_left=None, **kwargs):
        calls: list[list[str]] = []
        queue = list(replies)

        def fake_sh(argv, _env, cwd=None, timeout=None):
            calls.append(list(argv))
            item = queue.pop(0) if len(queue) > 1 else queue[0]
            rc, payload = item
            return subprocess.CompletedProcess(argv, rc, json.dumps(payload), "")

        vclock = clock or _VirtualClock()
        err = io.StringIO()
        patch_ns = {"sh": fake_sh}
        if review_left is not None:
            patch_ns["review_time_left"] = review_left
        with patch.dict(self.driver, patch_ns), \
                patch.object(self.driver["time"], "monotonic", vclock.monotonic), \
                patch.object(self.driver["time"], "sleep", vclock.sleep), \
                contextlib.redirect_stderr(err):
            try:
                doc = self.driver["run_json"](cmd, {}, "cfg", "step-test", ["status"], capacity_wait, **kwargs)
                return calls, vclock.sleeps, doc, None, err.getvalue()
            except SystemExit as exc:
                return calls, vclock.sleeps, None, exc.code, err.getvalue()

    def test_busy_twice_then_success_releases_wait_lock_and_uses_module_pause(self) -> None:
        lock = threading.Lock()
        lock_free_during_sleep: list[bool] = []

        def check_lock(_dt: float) -> None:
            acquired = lock.acquire(blocking=False)
            if acquired:
                lock.release()
            lock_free_during_sleep.append(acquired)

        busy = _form1_doc("external_procs_saturated")
        ok = {"status": "submitted", "dispatched": True, "dispatch_id": "ctx_ok"}
        lock.acquire()
        try:
            with patch.object(host_busy, "PAUSE_S", 7.5):
                calls, sleeps, doc, code, err = self._invoke_run_json(
                    ["/bin/workro", "--state-dir", "/tmp/s", "dispatch", "n1"],
                    [(1, busy), (1, busy), (0, ok)],
                    capacity_wait=30.0,
                    clock=_VirtualClock(on_sleep=check_lock),
                    wait_lock=lock,
                    allow_reroute=True,
                    reroute_on_cap=True,
                )
            # Lock must be re-acquired before returning.
            self.assertFalse(lock.acquire(blocking=False))
        finally:
            lock.release()

        self.assertIsNone(code, err)
        self.assertEqual(doc, ok)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [7.5, 7.5])
        self.assertEqual(lock_free_during_sleep, [True, True])

    def test_route_seats_unreadable_twice_then_succeeds(self) -> None:
        unreadable = _route_doc("seats_unreadable")
        routed = {"routed": True, "decision": {"placement": "local"}}
        for cmd in (["route", "n1"], ["/bin/workro", "--state-dir", "/tmp/s", "route", "n1"]):
            with self.subTest(cmd=cmd):
                calls, sleeps, doc, code, err = self._invoke_run_json(
                    cmd,
                    [(1, unreadable), (1, unreadable), (0, routed)],
                    capacity_wait=30.0,
                )
                self.assertIsNone(code, err)
                self.assertEqual(doc, routed)
                self.assertEqual(len(calls), 3)
                self.assertEqual(sleeps, [host_busy.PAUSE_S, host_busy.PAUSE_S])

    def test_reason_persists_until_deadline_caps_last_pause_and_keeps_error(self) -> None:
        busy = _form1_doc("reservation_lock_timeout", dispatch_outcome="timed_out")
        vclock = _VirtualClock()
        calls, sleeps, doc, code, err = self._invoke_run_json(
            ["/bin/workro", "--state-dir", "/tmp/s", "dispatch", "n1"],
            [(1, busy)],
            capacity_wait=25.0,
            clock=vclock,
        )
        self.assertEqual(code, 1)
        self.assertIsNone(doc)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [10.0, 10.0, 5.0])
        self.assertEqual(vclock.now, 25.0)
        self.assertIn("reservation_lock_timeout", err)
        self.assertIn("Next command:", err)

    def test_pause_respects_review_time_left(self) -> None:
        busy = _refusal_doc("reservation_lock_timeout")
        ok = {"status": "submitted", "dispatched": True}
        calls, sleeps, doc, code, err = self._invoke_run_json(
            ["dispatch", "n1"],
            [(1, busy), (0, ok)],
            capacity_wait=30.0,
            review_left=lambda: 3.5,
        )
        self.assertIsNone(code, err)
        self.assertEqual(doc, ok)
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [3.5])

    def test_closing_field_stops_on_first_call(self) -> None:
        for name, payload in (
            ("dispatch_id", {**_form1_doc("local_saturated"), "dispatch_id": "ctx_9"}),
            ("submission_unknown", {**_form1_doc("local_saturated"), "terminal_reason": "submission_unknown"}),
            ("dispatch_outcome_dispatched", {**_form1_doc("local_saturated"), "dispatch_outcome": "dispatched"}),
            ("submitted_true", {**_refusal_doc("seats_unreadable"), "submitted": True}),
            ("ledger_unreadable", _route_doc("ledger_unreadable")),
        ):
            with self.subTest(case=name):
                calls, sleeps, doc, code, err = self._invoke_run_json(
                    ["route", "n1"] if name == "ledger_unreadable" else ["dispatch", "n1"],
                    [(1, payload)],
                    capacity_wait=30.0,
                )
                self.assertEqual(code, 1, err)
                self.assertIsNone(doc)
                self.assertEqual(len(calls), 1)
                self.assertEqual(sleeps, [])

    def test_present_workro_inflight_cap_still_pauses_quarter_second(self) -> None:
        cap = {"dispatched": False, "dispatch_outcome": "refused", "reason": "workro_inflight_cap"}
        ok = {"status": "submitted", "dispatched": True}
        calls, sleeps, doc, code, err = self._invoke_run_json(
            ["dispatch", "n1"],
            [(1, cap), (0, ok)],
            capacity_wait=30.0,
        )
        self.assertIsNone(code, err)
        self.assertEqual(doc, ok)
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [0.25])

    def test_zero_exit_code_does_not_call_pause_seconds(self) -> None:
        ok = {"routed": True, "decision": {"placement": "local"}}
        with patch.object(host_busy, "pause_seconds", side_effect=AssertionError("must not be called on rc=0")):
            calls, sleeps, doc, code, err = self._invoke_run_json(
                ["route", "n1"],
                [(0, ok)],
                capacity_wait=30.0,
            )
        self.assertIsNone(code, err)
        self.assertEqual(doc, ok)
        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])


class FailedLanesLocalBackpressureTests(unittest.TestCase):
    def _events_with_before_submit_receipt(self, reason: str | None) -> list[dict]:
        receipt = {
            "type": "receipt",
            "node": "impl-1",
            "node_type": "implement",
            "lane": "local_orca_worker",
            "placement": "local_orca_worker",
            "attempt": 1,
            "state": "before_submit_point",
            "status": "backpressure",
            "timestamp": 20.0,
        }
        if reason is not None:
            receipt["reason"] = reason
        return [
            {"type": "claim", "node": "impl-1", "attempt": 1, "fence": 1},
            {"type": "route", "node": "impl-1", "attempt": 1, "fence": 1, "lane": "local_orca_worker", "placement": "local"},
            receipt,
        ]

    def test_form1_reasons_plain_and_prefixed_do_not_exclude_lane(self) -> None:
        for reason in host_busy.BACKPRESSURE_REASONS:
            for recorded in (reason, f"before_submit_point:{reason}"):
                with self.subTest(recorded=recorded):
                    events = self._events_with_before_submit_receipt(recorded)
                    self.assertNotIn(
                        "local_orca_worker",
                        dispatch.failed_lanes(events, "impl-1", 1, fence=1),
                    )

    def test_other_or_missing_reason_still_excludes_lane(self) -> None:
        for recorded in (
            "worker_start_exec_failed",
            "before_submit_point:worker_start_exec_failed",
            "before_submit_point:reservation_lock_failed",
            "seats_unreadable",
            None,
        ):
            with self.subTest(recorded=recorded):
                events = self._events_with_before_submit_receipt(recorded)
                self.assertIn(
                    "local_orca_worker",
                    dispatch.failed_lanes(events, "impl-1", 1, fence=1),
                )


if __name__ == "__main__":
    unittest.main()
