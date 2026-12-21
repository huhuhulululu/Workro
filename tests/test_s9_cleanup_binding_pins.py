"""A failed local cleanup must belong to the current attempt and fence."""

import unittest

from tests import test_s9_cleanup_readers
from workro import dispatch


class CleanupBindingTests(unittest.TestCase):
    def setUp(self):
        fixture = test_s9_cleanup_readers.CleanupReaderTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.events = fixture.cleanup[:-1]  # Before the verified stop.
        self.submit = fixture.submit
        # Vary only current state so the ledger still identifies a valid cleanup.
        self.ctx = {
            "node": {"id": fixture.node, "type": self.submit["node_type"]},
            "task_id": self.submit["graph"],
            "completed_receipt": fixture.receipt,
            "state": {"attempt": self.submit["attempt"], "fence": self.submit["fence"]},
        }

    def test_bound_submit_returns_pending_cleanup(self):
        cleanup = dispatch.completed_local_cleanup(self.events, self.ctx)
        self.assertIsNotNone(cleanup)
        self.assertEqual(self.events[cleanup.submit_index], self.submit)
        self.assertFalse(cleanup.released)

    def test_rejects_submit_from_previous_attempt(self):
        self.ctx["state"]["attempt"] += 1
        self.assertIsNone(dispatch.completed_local_cleanup(self.events, self.ctx))

    def test_rejects_submit_from_previous_fence(self):
        self.ctx["state"]["fence"] += 1
        self.assertIsNone(dispatch.completed_local_cleanup(self.events, self.ctx))
