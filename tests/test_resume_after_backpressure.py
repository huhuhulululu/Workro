"""Receipt classification for safely resuming a refused local dispatch."""
from unittest import TestCase

from workro import dispatch, host_busy
from workro.accept_policy import is_unsubmitted_backpressure


class UnsubmittedBackpressureTests(TestCase):
    def setUp(self):
        self.receipt = {
            "type": "receipt",
            "node": "fixture-node",
            "attempt": 1,
            "fence": 1,
            "state": "before_submit_point",
            "status": "backpressure",
            "reason": "external_procs_saturated",
        }

    def test_receipt_without_submit_evidence_is_retryable(self):
        self.assertTrue(is_unsubmitted_backpressure(
            [self.receipt], self.receipt, node="fixture-node", attempt=1, fence=1,
        ))

    def test_every_before_submit_receipt_in_attempt_must_prove_capacity(self):
        earlier = {**self.receipt, "reason": "before_submit_point:attempt_token_conflict"}
        self.assertFalse(is_unsubmitted_backpressure(
            [earlier, self.receipt], self.receipt, node="fixture-node", attempt=1, fence=1,
        ))

    def test_receipt_with_submit_or_ambiguous_evidence_is_not_retryable(self):
        evidence = (
            {"type": "submit"},
            {"type": "unknown_submitted"},
            {"type": "dispatch_unknown"},
            {"type": "receipt", "sample_ref": "fixture-dispatch"},
            {"type": "claim", "state": "write_ahead", "status": "write_ahead"},
        )
        for row in evidence:
            with self.subTest(row=row):
                bound_row = {**row, "node": "fixture-node", "attempt": 1, "fence": 1}
                self.assertFalse(is_unsubmitted_backpressure(
                    [self.receipt, bound_row], self.receipt, node="fixture-node", attempt=1, fence=1,
                ))

    def test_other_before_submit_status_is_not_retryable(self):
        invalid = {**self.receipt, "status": "submit_not_started"}
        self.assertFalse(is_unsubmitted_backpressure(
            [invalid], invalid, node="fixture-node", attempt=1, fence=1,
        ))

    def test_only_capacity_reasons_are_retryable(self):
        for reason in (
            "ledger_submitted_saturated",
            "attempt_token_conflict",
            "stale_fence_at_submit",
            "reservation_lock_invalid",
            "invalid_reservation_input",
            "ledger_unreadable",
            "unknown_reason",
        ):
            receipt = {**self.receipt, "reason": reason}
            with self.subTest(reason=reason):
                self.assertEqual(
                    is_unsubmitted_backpressure(
                        [receipt], receipt, node="fixture-node", attempt=1, fence=1,
                    ),
                    reason == "ledger_submitted_saturated",
                )

    def test_ledger_saturation_is_not_a_generic_pause_reason(self):
        self.assertNotIn("ledger_submitted_saturated", host_busy.BACKPRESSURE_REASONS)
        self.assertEqual(
            host_busy.unsubmitted_capacity_reason("before_submit_point:ledger_submitted_saturated"),
            "ledger_submitted_saturated",
        )
        self.assertEqual(
            host_busy.pause_seconds(False, {
                "dispatched": False,
                "status": "backpressure",
                "submitted": False,
                "reason": "ledger_submitted_saturated",
                "receipt": {"kind": "before_submit_point", "submitted": False,
                            "reached_submit_point": False, "reason": "ledger_submitted_saturated"},
            }),
            0.0,
        )

    def test_submit_evidence_from_another_attempt_or_fence_does_not_block_retry(self):
        older = {"type": "submit", "node": "fixture-node", "attempt": 0, "fence": 1}
        other_fence = {"type": "submit", "node": "fixture-node", "attempt": 1, "fence": 2}
        self.assertTrue(is_unsubmitted_backpressure(
            [self.receipt, older, other_fence], self.receipt,
            node="fixture-node", attempt=1, fence=1,
        ))

    def test_submit_evidence_in_present_attempt_blocks_retry(self):
        submit = {"type": "submit", "node": "fixture-node", "attempt": 1, "fence": 1}
        self.assertFalse(is_unsubmitted_backpressure(
            [self.receipt, submit], self.receipt,
            node="fixture-node", attempt=1, fence=1,
        ))

    def test_ledger_saturation_receipt_does_not_burn_its_lane(self):
        for reason in ("ledger_submitted_saturated", "before_submit_point:ledger_submitted_saturated"):
            receipt = {
                **self.receipt,
                "node_type": "implement",
                "lane": "local_orca_worker",
                "placement": "local_orca_worker",
                "reason": reason,
            }
            events = [
                {"type": "claim", "node": "fixture-node", "attempt": 1, "fence": 1},
                {"type": "route", "node": "fixture-node", "attempt": 1, "fence": 1,
                 "lane": "local_orca_worker", "placement": "local"},
                receipt,
            ]
            with self.subTest(reason=reason):
                self.assertNotIn(
                    "local_orca_worker",
                    dispatch.failed_lanes(events, "fixture-node", 1, fence=1),
                )

    def test_stale_fence_receipt_burns_no_lane_but_is_not_retryable(self):
        receipt = {**self.receipt, "reason": "stale_fence_at_submit", "status": "submit_not_started",
                   "node_type": "vm_accept", "lane": "fixture-vm-lane", "placement": "vm_pro"}
        events = [
            {"type": "claim", "node": "fixture-node", "attempt": 1, "fence": 1},
            {"type": "route", "node": "fixture-node", "attempt": 1, "fence": 1, "lane": "fixture-vm-lane"},
            receipt,
        ]
        self.assertNotIn("fixture-vm-lane", dispatch.failed_lanes(events, "fixture-node", 1, fence=2))
        self.assertFalse(is_unsubmitted_backpressure(events, receipt, node="fixture-node", attempt=1, fence=2))
        capacity_shaped = {**receipt, "status": "backpressure"}
        self.assertFalse(is_unsubmitted_backpressure(
            [capacity_shaped], capacity_shaped, node="fixture-node", attempt=1, fence=1,
        ))

    def test_stale_fence_prefixed_receipt_and_other_lane_exclusions(self):
        events = [{"type": "claim", "node": "fixture-node", "attempt": 1, "fence": 1},
                  {"type": "route", "node": "fixture-node", "attempt": 1, "fence": 1,
                   "lane": "fixture-lane"},
                  {"type": "receipt", "node": "fixture-node", "attempt": 1, "fence": 1,
                   "state": "before_submit_point", "status": "submit_not_started",
                   "reason": "before_submit_point:stale_fence_at_submit", "lane": "fixture-lane"}]
        self.assertNotIn("fixture-lane", dispatch.failed_lanes(events, "fixture-node", 1, fence=1))
        for reason in ("workro_inflight_cap", "lane_paused:vm_plane_breaker_open"):
            with self.subTest(reason=reason):
                row = {**events[-1], "reason": reason}
                self.assertNotIn("fixture-lane", dispatch.failed_lanes([*events[:-1], row], "fixture-node", 1, fence=1))
