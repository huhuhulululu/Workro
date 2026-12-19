"""An unknown_submitted row with a dispatch id clears its host seat after a confirmed stop."""
from __future__ import annotations

import unittest
from datetime import datetime, timezone

from tests.test_s9_seat_hold import SeatHoldTests

_IDENTITY = (
    "node", "graph", "feature", "node_type", "placement", "lane", "agent", "model", "launch_model",
    "effort", "account", "family", "attempt", "fence", "sample_ref", "branch", "repo", "sha", "rules_digest",
)


class UnknownSeatTests(SeatHoldTests):
    """Reuses the seat-hold harness: local dispatch, fake Orca runner and a live writer process."""

    def _unknown_row(self, reason, *, with_dispatch_id=True):
        self._dispatch({}, self._start_writer)
        row = {key: self.submit[key] for key in _IDENTITY if key in self.submit}
        if not with_dispatch_id:
            row.pop("sample_ref")
        row.update(type="unknown_submitted", state="unknown_submitted", status="needs_you", reason=reason,
                   exit_code=0, timestamp=datetime.now(timezone.utc).timestamp())
        self.history.append(row)
        self.assertEqual(self._usage()["total"], 1)

    def _stop_writer(self):
        self.writer.communicate(timeout=10)

    def _released_rows(self, start):
        return [ev for ev in self.history.read_events()[start:] if ev.get("node") == self.node]

    def _assert_origin_released(self, reason):
        self._unknown_row(reason)
        self._stop_writer()
        start = len(self.history.read_events())
        code, rows, _ = self._verify_stopped()
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"))
        self.assertEqual(rows[0]["dispatch_id"], self.DISPATCH_ID)
        written = self._released_rows(start)
        self.assertEqual([ev["type"] for ev in written], ["receipt", "worker_release", "release"])
        for ev in written:
            self.assertEqual((ev["attempt"], ev["fence"], ev["sample_ref"]),
                             (self.submit["attempt"], self.submit["fence"], self.DISPATCH_ID))
        self.assertEqual(written[1]["status"], "stopped_and_released")
        self.assertEqual(self._usage()["total"], 0)
        # A repeated release is idempotent and writes nothing more.
        before = self.ledger_bytes()
        code, rows, _ = self._verify_stopped()
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"))
        self.assertEqual(self.ledger_bytes(), before)

    def test_u1_collect_timeout_releases_after_confirmed_stop(self):
        self._assert_origin_released("collect_timeout")

    def test_u2_unclear_orca_poll_releases_after_confirmed_stop(self):
        self._assert_origin_released("collect_orca_poll_unknown")

    def test_u3_remote_commit_not_found_releases_after_confirmed_stop(self):
        self._assert_origin_released("collect_remote_commit_not_found")

    def test_u4_agy_collect_error_releases_after_confirmed_stop(self):
        self._assert_origin_released("collect_error")

    def test_u5_running_dispatch_keeps_seat_and_writes_nothing(self):
        self._unknown_row("collect_timeout")
        self.assertIsNone(self.writer.poll())
        before = self.ledger_bytes()
        code, rows, _ = self._verify_stopped()
        self.assertNotEqual(code, 0)
        self.assertFalse(rows[0]["released"])
        self.assertEqual((rows[0]["reason"], rows[0]["proof"]), ("orca_worker_show_live", "orca_worker_show"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(self._usage()["total"], 1)
        self._stop_writer()

    def test_u6_unknown_without_dispatch_id_stays_refused(self):
        self._unknown_row("collect_timeout", with_dispatch_id=False)
        self._stop_writer()
        before = self.ledger_bytes()
        code, rows, _ = self._verify_stopped()
        self.assertEqual((code, rows[0]["reason"]), (1, "unknown_submitted"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(self._usage()["total"], 1)

    def test_u7_plain_release_and_stop_stay_refused(self):
        self._unknown_row("collect_timeout")
        self._stop_writer()
        before = self.ledger_bytes()
        code, rows, _ = self.invoke("release", self.node, "--reason", "fixture release")
        self.assertEqual((code, rows[0]["reason"]), (1, "unknown_submitted"))
        code, rows, _ = self.invoke("stop", self.node, "--reason", "fixture stop")
        self.assertEqual((code, rows[0]["reason"]), (1, "unknown_submitted"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(self._usage()["total"], 1)


def load_tests(loader, tests, pattern):
    """Run only this module's cases; the inherited seat-hold cases run in their own module."""
    names = sorted(name for name in vars(UnknownSeatTests) if name.startswith("test_"))
    return unittest.TestSuite(UnknownSeatTests(name) for name in names)


if __name__ == "__main__":
    unittest.main()
