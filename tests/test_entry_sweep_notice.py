"""Sweep warnings write the marker only after a notify outcome other than failed."""
from __future__ import annotations

from pathlib import Path
from unittest import mock
import unittest

from tests.test_entry_sweep import REPO, SweepTests, age
from workro import entry, host_reservations


class SweepNoticeTests(SweepTests):
    def test_failed_then_sent_one_message_and_marker(self):
        self.send.side_effect = ["failed", "sent"]
        self.save(reason="head_moved", status="refused")
        self.assertEqual(self.sweep(), "head_moved")
        self.assertFalse((self.directory / "sweep-notified").exists())
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.sweep(), "head_moved")
        self.assertTrue((self.directory / "sweep-notified").exists())
        self.assertEqual(self.send.call_count, 2)
        self.sweep()
        self.assertEqual(self.send.call_count, 2)

    def test_unknown_writes_marker_no_second_try(self):
        self.send.return_value = "unknown"
        self.save(reason="head_moved", status="refused")
        self.assertEqual(self.sweep(), "head_moved")
        self.assertTrue((self.directory / "sweep-notified").exists())
        self.send.reset_mock()
        self.assertEqual(self.sweep(), "head_moved")
        self.send.assert_not_called()

    def test_no_origin_gets_marker(self):
        self.save(reason="head_moved", status="refused", origin=None)
        self.assertEqual(self.sweep(), "head_moved")
        self.assertTrue((self.directory / "sweep-notified").exists())
        self.send.assert_not_called()

    def test_kill_between_send_and_marker_no_second_message(self):
        self.save(reason="head_moved", status="refused")
        marker = self.directory / "sweep-notified"
        real_touch = Path.touch

        def guarded_touch(self, *args, **kwargs):
            if self == marker:
                raise KeyboardInterrupt()
            return real_touch(self, *args, **kwargs)

        with mock.patch.object(Path, "touch", guarded_touch):
            with self.assertRaises(KeyboardInterrupt):
                self.sweep()
        self.assertFalse(marker.exists())
        self.send.assert_called_once()
        self.assertEqual(self.sweep(), "head_moved")
        self.assertTrue(marker.exists())
        self.send.assert_called_once()

    def test_two_runs_first_unwarnable_still_sweeps_second(self):
        other = self.state / "entry" / "other"
        engine = other / "engine"
        engine.mkdir(parents=True)
        ledger = engine / "ledger.jsonl"
        ledger.write_text("")
        age(ledger)
        host_reservations.register_state_dir(engine)
        journal = other / "journal.json"
        entry._write_json(journal, dict(self.doc, run="other", reason="head_moved", status="refused", state_dir=str(engine)))
        age(journal)
        self.send.side_effect = ["failed", "sent"]
        self.save(reason="head_moved", status="refused")
        results_rc, results, _ = self.command("go", "--sweep", "--repo", REPO)
        self.assertEqual(results_rc, 0)
        self.assertEqual((results.get(self.directory.name), results.get("other")), ("head_moved", "head_moved"))
        self.assertFalse((self.directory / "sweep-notified").exists())
        self.assertTrue((other / "sweep-notified").exists())
        self.assertEqual(self.send.call_count, 2)
        self.send.reset_mock()
        self.send.side_effect = None
        self.send.return_value = "sent"
        self.sweep()
        self.send.assert_called_once()
        self.assertTrue((self.directory / "sweep-notified").exists())


if __name__ == "__main__":
    unittest.main()