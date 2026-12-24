"""Receipt classification for safely resuming a refused local dispatch."""
from unittest import TestCase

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
        }

    def test_receipt_without_submit_evidence_is_retryable(self):
        self.assertTrue(is_unsubmitted_backpressure(
            [self.receipt], self.receipt, node="fixture-node", attempt=1, fence=1,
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
