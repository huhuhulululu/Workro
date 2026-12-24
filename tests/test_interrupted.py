"""Tests for read-only ``workro interrupted``."""

from __future__ import annotations

import fcntl
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from workro import cli, interrupted
from workro import entry_wait


def _snapshot_dir(path: str):
    dir_mtime_ns = os.stat(path).st_mtime_ns
    entries = sorted(os.listdir(path))
    files = {}
    for name in entries:
        full = os.path.join(path, name)
        st = os.lstat(full)
        if os.path.isdir(full) and not os.path.islink(full):
            files[name] = ("dir", st.st_mtime_ns, _snapshot_dir(full))
        else:
            with open(full, "rb") as fh:
                data = fh.read()
            files[name] = ("file", st.st_mtime_ns, data)
    return (dir_mtime_ns, entries, files)


def _base_journal(*, run: str, status: str, phase: str = "drive", reason: str = "") -> dict:
    return {
        "run": run,
        "repo": "owner/repo",
        "checkout": "/tmp/checkout",
        "base_sha": "a" * 40,
        "risk": "normal",
        "goal_file": "goal.md",
        "phase": phase,
        "status": status,
        "reason": reason,
        "next_command": "",
        "state_dir": "",
        "plan_dir": "",
        "specs": [],
        "wave": 1,
        "wave_specs": [],
        "deferred": [],
        "children": [],
        "merges": {},
        "hosts": [],
        "engine_commit": "",
        "engine_prepared": False,
        "split_via": "",
        "started_at": 1_700_000_000.0,
    }


class _FakeClock:
    def __init__(self, now: float) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


class InterruptedScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        self.entry = self.state / "entry"
        self.entry.mkdir(parents=True)
        self.clock = _FakeClock(1_700_001_000.0)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_dir(self, run_id: str) -> Path:
        path = self.entry / run_id
        path.mkdir(mode=0o700)
        return path

    def _write_journal(self, run_dir: Path, doc: dict, *, mtime: float = 1_700_000_500.0) -> None:
        jpath = run_dir / "journal.json"
        jpath.write_text(json.dumps(doc), encoding="utf-8")
        os.utime(jpath, (mtime, mtime))

    def _hold_lock(self, run_dir: Path):
        fd = os.open(run_dir / "run.lock", os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        class _Holder:
            def __enter__(self):
                return fd

            def __exit__(self, *exc):
                os.close(fd)

        return _Holder()

    def test_held_lock_omitted(self) -> None:
        run_dir = self._run_dir("runheld01")
        self._write_journal(run_dir, _base_journal(run="runheld01", status="running"))
        with self._hold_lock(run_dir):
            self.assertEqual(interrupted.scan(str(self.state), clock=self.clock), [])

    def test_unknown_lock_omitted(self) -> None:
        run_dir = self._run_dir("rununk01")
        self._write_journal(run_dir, _base_journal(run="rununk01", status="waiting", phase="ship"))
        (run_dir / "run.lock").symlink_to(os.devnull)
        with mock.patch.object(entry_wait, "_probe_run_lock", return_value="unknown"):
            self.assertEqual(interrupted.scan(str(self.state), clock=self.clock), [])

    def test_ship_done_omitted(self) -> None:
        run_dir = self._run_dir("rundone01")
        self._write_journal(run_dir, _base_journal(run="rundone01", status="done", phase="ship"))
        self.assertEqual(interrupted.scan(str(self.state), clock=self.clock), [])

    def test_split_done_listed_with_free_lock(self) -> None:
        run_dir = self._run_dir("runsplit01")
        self._write_journal(run_dir, _base_journal(run="runsplit01", status="done", phase="split"))
        expected = [
            {
                "run": "runsplit01",
                "phase": "split",
                "stopped_for_s": 500,
                "resume_command": interrupted.resume_command(str(self.state.resolve()), "runsplit01"),
                "reason": "",
            }
        ]
        self.assertEqual(interrupted.scan(str(self.state), clock=self.clock), expected)

    def test_drive_done_listed_with_free_lock(self) -> None:
        run_dir = self._run_dir("rundrive01")
        self._write_journal(
            run_dir,
            _base_journal(run="rundrive01", status="done", phase="drive"),
            mtime=1_700_000_000.0,
        )
        ledger_dir = run_dir / "engine"
        ledger_dir.mkdir()
        ledger_path = ledger_dir / "ledger.jsonl"
        ledger_path.write_text('{"type":"noop"}\n', encoding="utf-8")
        os.utime(ledger_path, (1_700_000_900.0, 1_700_000_900.0))
        expected = [
            {
                "run": "rundrive01",
                "phase": "drive",
                "stopped_for_s": 100,
                "resume_command": interrupted.resume_command(str(self.state.resolve()), "rundrive01"),
                "reason": "",
            }
        ]
        self.assertEqual(interrupted.scan(str(self.state), clock=self.clock), expected)

    def test_listed_statuses_with_free_lock(self) -> None:
        cases = (
            ("runrun01", "running", "drive", "still going"),
            ("runwait01", "waiting", "ship", "awaiting_merge"),
            ("runref01", "refused", "split", "split_refused"),
        )
        expected = []
        for run_id, status, phase, reason in cases:
            run_dir = self._run_dir(run_id)
            self._write_journal(run_dir, _base_journal(run=run_id, status=status, phase=phase, reason=reason))
            expected.append(
                {
                    "run": run_id,
                    "phase": phase,
                    "stopped_for_s": 500,
                    "resume_command": interrupted.resume_command(str(self.state.resolve()), run_id),
                    "reason": reason,
                }
            )
        self.assertEqual(interrupted.scan(str(self.state), clock=self.clock), sorted(expected, key=lambda r: r["run"]))

    def test_unreadable_journal_skipped(self) -> None:
        run_dir = self._run_dir("runbad01")
        (run_dir / "journal.json").write_text("{not-json", encoding="utf-8")
        sym_dir = self._run_dir("runsym01")
        os.symlink(os.devnull, sym_dir / "journal.json")
        self.assertEqual(interrupted.scan(str(self.state), clock=self.clock), [])

    def test_deep_nested_journal_skipped_without_aborting_scan(self) -> None:
        good_dir = self._run_dir("rungood01")
        self._write_journal(good_dir, _base_journal(run="rungood01", status="running"))
        bad_dir = self._run_dir("runrecur01")
        depth = 10_000
        (bad_dir / "journal.json").write_text("[" + "[" * depth + "]" * depth + "]", encoding="utf-8")
        rows = interrupted.scan(str(self.state), clock=self.clock)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["run"], "rungood01")

    def test_resume_command_uses_entry_directory_name(self) -> None:
        run_dir = self._run_dir("dirname01")
        self._write_journal(run_dir, _base_journal(run="otherid01", status="running"))
        rows = interrupted.scan(str(self.state), clock=self.clock)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["run"], "otherid01")
        self.assertIn("--resume dirname01", rows[0]["resume_command"])

    def test_finished_run_not_listed_when_lock_freed_after_completion(self) -> None:
        """Lock probe runs before the journal read so a just-finished run is not listed."""
        run_dir = self._run_dir("runfinish01")
        self._write_journal(run_dir, _base_journal(run="runfinish01", status="done", phase="ship"))
        self.assertEqual(interrupted.scan(str(self.state), clock=self.clock), [])

    def test_command_writes_nothing_under_state_root(self) -> None:
        run_dir = self._run_dir("runro01")
        self._write_journal(run_dir, _base_journal(run="runro01", status="running"))
        past = 1_600_000_000
        for root, dirs, files in os.walk(self.state):
            os.utime(root, (past, past))
            for name in files:
                os.utime(os.path.join(root, name), (past, past))
        before = _snapshot_dir(str(self.state))
        buf = io.StringIO()
        with mock.patch("sys.stdout", new=buf):
            code = cli.main(["--state-dir", str(self.state), "interrupted"])
        after = _snapshot_dir(str(self.state))
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(len(payload["runs"]), 1)
        self.assertEqual(before, after)

    def test_state_root_list_failure_is_nonzero(self) -> None:
        missing = self.state / "does-not-exist"
        code, payload = interrupted.run_command(str(missing))
        self.assertEqual(code, 1)
        self.assertEqual(payload, {"runs": []})

    def test_empty_entry_returns_empty_runs(self) -> None:
        code, payload = interrupted.run_command(str(self.state), clock=self.clock)
        self.assertEqual(code, 0)
        self.assertEqual(payload, {"runs": []})


if __name__ == "__main__":
    unittest.main()