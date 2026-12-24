"""Sweep resumes a drive stopped at collect limit when the writer attempt stayed open."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from tests.test_entry_sweep import REPO, SweepTests, age
from workro import entry, entry_sweep

NODE = "example-1-impl"
COLLECT_REASON = (
    f"collect {NODE} did not complete (status='needs_human', rc=1): collect_timeout (limit 5400s)"
)
WRITER = dict(node=NODE, node_type="implement", attempt=1, fence=1, sample_ref="ctx-open", placement="remote-a")
OPEN_TIMEOUT = dict(WRITER, type="receipt", state="retryable_failed", status="backpressure", reason="collect_timeout", exit_code=20)


class CollectLimitSweepTests(SweepTests):
    def _settled_ledger(self, *rows):
        base = [dict(WRITER, type="claim"), dict(WRITER, type="route", reason="routed"),
                dict(WRITER, type="submit", status="submitted", state="submitted", branch=f"workro/{NODE}")]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in (*base, *rows)))
        age(self.ledger)

    def test_open_collect_timeout_row_is_resumed(self):
        self._settled_ledger(OPEN_TIMEOUT)
        self.save(status="refused", reason=COLLECT_REASON)
        self.assertEqual(self.sweep(), "resume")

    def test_unknown_submitted_last_row_is_not_resumed(self):
        self._settled_ledger(dict(WRITER, type="unknown_submitted", status="needs_you", reason="collect_timeout"))
        self.save(status="refused", reason=COLLECT_REASON)
        age(self.ledger)
        before = self.journal.read_bytes()
        self.assertEqual(self.sweep(), "unknown_submitted")
        self.assertEqual(self.journal.read_bytes(), before)
        self.launch.assert_not_called()

    def test_resume_without_progress_pauses_then_sticks(self):
        self._settled_ledger(OPEN_TIMEOUT)
        self.save(status="refused", reason=COLLECT_REASON)
        delays = entry_sweep._DELAYS
        with mock.patch.object(entry_sweep.time, "time", return_value=1000) as clock:
            self.assertEqual(self.crash(), 1)
            clock.return_value += delays[0] - 1
            self.assertIsNone(self.sweep())
            clock.return_value += 1
            self._settled_ledger(OPEN_TIMEOUT,
                                 dict(type="supervisor_message", node=NODE, attempt=1, status="waiting"),
                                 OPEN_TIMEOUT)
            self.save(status="refused", reason=COLLECT_REASON)
            self.assertEqual(self.crash(), 2)
            clock.return_value += delays[1] - 1
            self.assertIsNone(self.sweep())
            clock.return_value += 1
            self._settled_ledger(OPEN_TIMEOUT,
                                 dict(type="supervisor_message", node=NODE, attempt=1, status="waiting"),
                                 OPEN_TIMEOUT,
                                 dict(type="supervisor_message", node=NODE, attempt=1, status="waiting"),
                                 OPEN_TIMEOUT)
            self.save(status="refused", reason=COLLECT_REASON)
            self.assertEqual(self.crash(), 3)
            clock.return_value += delays[2]
            self.assertEqual(self.sweep(), "stuck")
            self.send.assert_called_once()
            self.assertTrue((self.directory / "stuck").exists())


if __name__ == "__main__":
    unittest.main()