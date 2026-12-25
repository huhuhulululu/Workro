"""Retry incomplete sweep warnings and deliver each report once."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time
from unittest import mock
import unittest

from tests import test_entry_sweep as sweep
from workro import entry, entry_sweep, host_reservations, notify

FAILED = subprocess.CompletedProcess([], 1, b"", b"connection refused")
SENT = subprocess.CompletedProcess([], 0, b'{"ok":true}')


class SweepNoticeTests(unittest.TestCase):
    def setUp(self):
        self.case = sweep.SweepTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.patch(mock.patch.object(entry_sweep.time, "sleep"))
        self.case.doc.update(reason="head_moved", status="refused")
        self.case.save()
        self.marker = self.case.directory / "sweep-notified"
        self.sweep = self.case.sweep
        self.send = self.case.send

    def age_failure(self):
        old = time.time() - 300
        os.utime(self.case.directory / "notify.json", (old, old))

    def command(self, *options):
        return self.case.command("go", "--sweep", *options)[:2]

    def test_failed_then_sent_one_message_and_marker(self):
        self.send.side_effect = [FAILED, SENT]
        self.assertEqual(self.sweep(), "head_moved")
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.send.call_args.kwargs["env"], self.case.env)
        self.assertEqual(self.send.call_args.kwargs["timeout"], 5)
        record = json.loads((self.case.directory / "notify.json").read_text())
        self.assertEqual(record["error"], "connection refused")
        self.assertEqual(self.sweep(), "head_moved")
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.send.call_count, 1)
        self.age_failure()
        self.assertEqual(self.sweep(), "head_moved")
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.send.call_count, 2)
        self.sweep()
        self.assertEqual(self.send.call_count, 2)

    def test_interrupted_send_ignores_previous_report(self):
        fields = dict(repo=sweep.REPO, phase="drive", state="waiting", reason="awaiting_files")
        self.assertEqual(notify.notify(self.case.directory, fields, self.case.doc["origin"], "handoff"), "sent")
        self.send.reset_mock()
        with mock.patch.object(notify, "write_report", side_effect=OSError):
            self.assertEqual(self.sweep(), "head_moved")
        self.assertFalse(self.marker.exists())
        self.send.assert_not_called()
        self.assertEqual(self.sweep(), "head_moved")
        self.send.assert_called_once()
        self.assertTrue(self.marker.exists())

    def test_overlapping_sweeps_send_once(self):
        during_send = []

        def overlap(*args, **kwargs):
            self.send.side_effect = None
            during_send.append((self.sweep(), self.marker.exists()))
            return SENT

        self.send.side_effect = overlap
        self.assertEqual(self.sweep(), "head_moved")
        self.assertEqual(during_send, [(None, False)])
        self.send.assert_called_once()
        self.assertTrue(self.marker.exists())

    def test_first_warning_times_out_and_is_sent_again_after_the_pause(self):
        self.send.side_effect = [subprocess.TimeoutExpired("orca", 5), SENT]
        for calls, told in ((1, False), (1, False), (2, True), (2, True)):
            if calls == 2:
                self.age_failure()
            self.assertEqual(self.sweep(), "head_moved")
            self.assertEqual((self.send.call_count, self.marker.exists()), (calls, told))

    def test_unknown_three_times_writes_marker_no_fourth_try(self):
        self.send.return_value = subprocess.CompletedProcess([], 0, b"invalid")
        for count in (1, 2, 3):
            self.assertEqual(self.command("--check"), (0, {"example": "head_moved"}))
            self.assertEqual(self.sweep(), "head_moved")
            self.assertEqual((self.send.call_count, self.marker.exists()), (count, count == 3))
            self.age_failure()
        self.assertEqual(self.command("--check"), (3, {}))
        (self.case.directory / "notify.json").unlink()
        self.send.reset_mock()
        self.assertEqual(self.sweep(), "head_moved")
        self.send.assert_not_called()

    def test_unrecorded_timeout_leaves_warning_due(self):
        write = notify._atomic_write

        def fail_record(path, text):
            if path.name == "notify.json":
                raise OSError
            write(path, text)

        self.send.side_effect = [subprocess.TimeoutExpired("orca", 5), SENT]
        with mock.patch.object(notify, "_atomic_write", fail_record):
            self.assertEqual(self.sweep(), "head_moved")
        self.assertFalse((self.case.directory / "notify.json").exists())
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.command("--check"), (0, {"example": "head_moved"}))
        self.assertEqual(self.sweep(), "head_moved")
        self.assertEqual(self.send.call_count, 2)
        self.assertTrue(self.marker.exists())

    def test_kill_after_third_unknown_leaves_only_the_marker_to_write(self):
        self.send.return_value = subprocess.CompletedProcess([], 0, b"invalid")
        for _ in range(2):
            self.sweep()
            self.age_failure()
        with mock.patch.object(Path, "touch", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.sweep()
        self.assertEqual(self.command("--check"), (3, {}))
        self.assertFalse(self.marker.exists())
        self.case.save(reason="pr_not_open")
        self.assertEqual(self.command("--check"), (0, {"example": "pr_not_open"}))
        self.case.save()
        self.assertEqual(self.sweep(), "head_moved")
        self.assertEqual(self.send.call_count, 3)
        self.assertTrue(self.marker.exists())

    def test_marker_after_recorded_unknown_stops_resend(self):
        self.send.return_value = subprocess.CompletedProcess([], 0, b"invalid")
        self.assertEqual(self.sweep(), "head_moved")
        self.assertEqual(json.loads((self.case.directory / "notify.json").read_text())["unanswered"], 1)
        self.assertFalse(self.marker.exists())
        # A split order marks a stopped part told without rewriting its notify record.
        self.marker.touch(mode=0o600)
        self.age_failure()
        self.assertEqual(self.command("--check"), (3, {}))
        self.send.reset_mock()
        self.assertEqual(self.sweep(), "head_moved")
        self.assertTrue(self.marker.exists())
        self.send.assert_not_called()

    def test_no_origin_gets_marker(self):
        self.case.save(origin=None)
        self.assertEqual(self.sweep(), "head_moved")
        self.assertTrue(self.marker.exists())
        self.send.assert_not_called()

    def test_kill_between_send_and_marker_no_second_message(self):
        with mock.patch.object(Path, "touch", autospec=True, side_effect=KeyboardInterrupt) as touch:
            with self.assertRaises(KeyboardInterrupt):
                self.sweep()
        self.assertEqual(touch.call_args.args[0], self.marker)
        self.assertFalse(self.marker.exists())
        self.send.assert_called_once()
        self.assertEqual(self.sweep(), "head_moved")
        self.assertTrue(self.marker.exists())
        self.send.assert_called_once()

    def test_marker_write_error_preserves_reason(self):
        with mock.patch.object(Path, "touch", side_effect=PermissionError):
            self.assertEqual(self.sweep(), "head_moved")
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.sweep(), "head_moved")
        self.assertTrue(self.marker.exists())
        self.send.assert_called_once()

    def test_two_runs_first_unwarnable_still_sweeps_second(self):
        other = self.case.state / "entry" / "other"
        engine = other / "engine"
        engine.mkdir(parents=True)
        ledger = engine / "ledger.jsonl"
        ledger.write_text("")
        sweep.age(ledger)
        host_reservations.register_state_dir(engine)
        journal = other / "journal.json"
        entry._write_json(journal, dict(self.case.doc, run="other", state_dir=str(engine)))
        sweep.age(journal)
        self.send.side_effect = [FAILED, SENT]
        results_rc, results, _ = self.case.command("go", "--sweep", "--repo", sweep.REPO)
        self.assertEqual(results_rc, 0)
        self.assertEqual((results.get(self.case.directory.name), results.get("other")), ("head_moved", "head_moved"))
        self.assertFalse(self.marker.exists())
        self.assertTrue((other / "sweep-notified").exists())
        self.assertEqual(self.send.call_count, 2)
        self.send.reset_mock()
        self.send.side_effect = None
        self.send.return_value = SENT
        self.sweep()
        self.send.assert_not_called()
        self.age_failure()
        self.sweep()
        self.send.assert_called_once()
        self.assertTrue(self.marker.exists())


if __name__ == "__main__":
    unittest.main()
