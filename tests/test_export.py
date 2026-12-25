"""Tests for the timestamp and read-only ledger helpers in src/workro/export.py."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from workro.export import _ReadOnlyLedger, _open_regular_readonly, _parse_timestamp
from workro.ledger import Ledger, LedgerError


class ParseTimestampTests(unittest.TestCase):
    def test_same_moment_in_every_form_gives_same_utc_time(self) -> None:
        want = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
        for value in ("2026-12-09T10:00:00Z", "2026-12-09T12:30:00+02:30", "2026-12-09T05:00:00-0500", want.timestamp()):
            with self.subTest(value=value):
                got = _parse_timestamp(value)
                self.assertEqual((got, got.tzinfo), (want, timezone.utc))
        self.assertEqual(_parse_timestamp("2026-12-09T10:00:00.25Z"), want.replace(microsecond=250000))

    def test_invalid_values_give_none(self) -> None:
        for value in (None, True, -1, float("nan"), "", "2026-12-09T10:00:00", "2026-13-09T10:00:00Z",
                      "1969-12-31T23:59:59Z", "2026-12-09T10:00:00+24:00"):
            with self.subTest(value=value):
                self.assertIsNone(_parse_timestamp(value))


class ReadOnlyAccessTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_reads_without_lock_file_and_never_writes(self) -> None:
        Ledger(str(self.root)).append({"type": "handover", "node": "h-1", "repo": "owner/repo"})
        lock = self.root / "ledger.jsonl.lock"
        lock.unlink()
        os.utime(self.root, (1700000000, 1700000000))

        def snapshot():
            return self.root.stat().st_mtime_ns, {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.iterdir()}

        before = snapshot()
        ledger = _ReadOnlyLedger(str(self.root))
        self.assertEqual([event["node"] for event in ledger.read_events()], ["h-1"])
        for write, arg in ((ledger.append, {"type": "handover", "node": "h-2"}), (ledger.append_many, [{"type": "handover", "node": "h-2"}])):
            with self.assertRaises(LedgerError):
                write(arg)
        self.assertEqual(snapshot(), before)
        lock.symlink_to(self.root / "ledger.jsonl")
        with self.assertRaises(LedgerError):
            ledger.read_events()

    def test_folder_in_git_work_tree_is_refused_and_not_made(self) -> None:
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        with self.assertRaises(LedgerError):
            _ReadOnlyLedger(str(self.root / "state"))
        self.assertFalse((self.root / "state").exists())

    def test_open_regular_readonly_missing_link_and_pipe(self) -> None:
        self.assertIsNone(_open_regular_readonly(str(self.root / "missing")))
        (self.root / "file").write_text("x", encoding="utf-8")
        (self.root / "link").symlink_to(self.root / "file")
        os.mkfifo(self.root / "pipe")
        for name in ("link", "pipe"):
            with self.subTest(name=name), self.assertRaises(LedgerError):
                _open_regular_readonly(str(self.root / name))


if __name__ == "__main__":
    unittest.main()
