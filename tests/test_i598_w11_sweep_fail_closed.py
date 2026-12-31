"""Regression tests for Wave 11 Card W11-1: sweep fail-closed & seat release hardening.

Covers:
1. P0 (`cli_go._run_sweep`): symlink / dangling-symlink / non-regular host registry
   rejected fail-closed; genuinely missing registry still scans `default_entry_dir()`
   for interrupted runs, `unknown_submitted` notices, and stopped-run seat release
   while preserving `--check` exit-3 semantics when nothing is due.
2. P0 (`entry_sweep._entry_peer_state_dirs`): never swallows `HostReservationError` /
   `OSError` into `[]` on corrupt JSON, symlink, non-regular file, or lock timeout;
   returns `[]` only when `entry-peers.json` genuinely does not exist.
3. P1 (`entry_sweep.sweep`): stopped-run `_release_seats` failure surfaces error on
   stderr and marks sweep failure while STILL calling `_record_stop` so the journal
   is not left stuck in `running`/`waiting`.
4. P2 (`entry_sweep.spawn`): opens `resume.log` with `O_NOFOLLOW` + regular-file check
   so symlinks (live or dangling) and non-regular files are refused instead of followed.

Zero cross-test imports; every TemporaryDirectory path is resolved via os.path.realpath.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from workro import cli, entry, entry_sweep, host_reservations, notify

REPO = entry.GO_REPOS[0]


def _age(path: Path, ts: float = 1.0) -> None:
    os.utime(path, (ts, ts))


class SweepFailClosedBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-w11-1-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.cfg = self.root / "config"
        self.cfg.mkdir(mode=0o700)
        self.default_state = self.root / "default-state"
        self.other_state = self.root / "other-state"
        self.env = {
            "HOME": str(self.root),
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.defpath,
            "WORKRO_CONFIG_DIR": str(self.cfg),
            "WORKRO_STATE_DIR": str(self.default_state),
            "ORCA_AGENT_SESSION_ID": "caller",
            "ORCA_AGENT_SESSION_SPAWN_TOKEN": "synthetic-token",
        }
        self._patch(mock.patch.dict(os.environ, self.env, clear=True))
        self.send = mock.Mock(return_value=subprocess.CompletedProcess([], 0, b'{"ok":true}'))
        orca = SimpleNamespace(run=self.send, TimeoutExpired=subprocess.TimeoutExpired)
        self._patch(mock.patch.object(notify, "subprocess", orca))
        self.launch = self._patch(mock.patch.object(subprocess, "Popen"))
        self._patch(mock.patch.object(cli._GoDeps, "landing", return_value=None))
        self._patch(mock.patch.object(cli, "_scan_soon"))
        self._patch(mock.patch.object(entry_sweep.time, "sleep"))

    def _patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _make_run(
        self,
        name: str,
        *,
        state_root: Path | None = None,
        status: str = "running",
        phase: str = "drive",
        reason: str = "",
        stopped: bool = False,
        extra: dict | None = None,
    ) -> tuple[Path, Path]:
        base = state_root or self.default_state
        run_dir = base / "entry" / name
        engine = run_dir / "engine"
        engine.mkdir(parents=True, exist_ok=True)
        doc = {
            "run": name,
            "auto_resume": True,
            "repo": REPO,
            "phase": phase,
            "status": status,
            "state_dir": str(engine),
            "checkout": str(self.root),
            "reason": reason,
            "next_command": "",
            "children": [],
            "merges": {},
            "hosts": [],
            "deferred": [],
            "origin": "starter",
        }
        if extra:
            doc.update(extra)
        journal = run_dir / "journal.json"
        entry._write_json(journal, doc)
        _age(journal)
        if stopped:
            (run_dir / "stop").touch(mode=0o600)
        return run_dir, engine

    def _run_cli(self, *args: str) -> tuple[int, dict, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(args))
        lines = out.getvalue().splitlines()
        payload = json.loads(lines[-1]) if lines else {}
        return rc, payload, err.getvalue()


class RegistryHardeningTests(SweepFailClosedBase):
    """P0: cli_go._run_sweep symlink/non-regular refusal and missing-registry default_entry_dir scan."""

    def test_dangling_and_live_symlink_and_non_regular_registry_refused_fail_closed(self) -> None:
        reg = host_reservations.registry_path(self.cfg)
        outside = self.root / "outside-registry.json"
        outside.write_text(json.dumps({"version": 1, "entries": {}, "state_dirs": [], "released": []}), encoding="utf-8")
        missing_target = self.root / "does-not-exist.json"

        cases = (
            ("dangling_symlink", lambda: reg.symlink_to(missing_target), lambda: reg.unlink()),
            ("live_symlink", lambda: reg.symlink_to(outside), lambda: reg.unlink()),
            ("directory", lambda: reg.mkdir(), lambda: reg.rmdir()),
            ("fifo", lambda: os.mkfifo(reg), lambda: reg.unlink()),
        )
        for label, create_bad, cleanup_bad in cases:
            with self.subTest(case=label):
                create_bad()
                try:
                    for flags in (("--sweep",), ("--sweep", "--check")):
                        rc, doc, err = self._run_cli("go", *flags)
                        self.assertEqual(rc, 1, (label, flags, doc, err))
                        self.assertEqual(doc, {"reason": "sweep_failed"})
                        self.assertIn("registry_unreadable", err)
                finally:
                    cleanup_bad()
        self.launch.assert_not_called()

    def test_missing_registry_still_sweeps_interrupted_run_in_default_entry_dir(self) -> None:
        reg = host_reservations.registry_path(self.cfg)
        self.assertFalse(os.path.lexists(reg))
        self._make_run("interrupted-1", state_root=self.default_state, status="running", phase="drive")

        rc_check, due, err_check = self._run_cli("go", "--sweep", "--check")
        self.assertEqual((rc_check, due), (0, {"interrupted-1": "resume"}), err_check)
        self.launch.assert_not_called()

        rc_sweep, results, err_sweep = self._run_cli("go", "--sweep")
        self.assertEqual((rc_sweep, results), (0, {"interrupted-1": "resume"}), err_sweep)
        self.launch.assert_called_once()
        cmd = self.launch.call_args.args[0]
        self.assertEqual(cmd[1:6], ["--state-dir", str(self.default_state), "go", "--resume", "interrupted-1"])

    def test_missing_registry_still_notifies_unknown_submitted_in_default_entry_dir(self) -> None:
        reg = host_reservations.registry_path(self.cfg)
        self.assertFalse(os.path.lexists(reg))
        run_dir, engine = self._make_run("unknown-1", state_root=self.default_state, status="running")
        ledger = engine / "ledger.jsonl"
        ledger.write_text(
            json.dumps({
                "type": "unknown_submitted",
                "state": "unknown_submitted",
                "status": "needs_you",
                "node": "task-1-impl",
                "node_type": "implement",
                "attempt": 1,
                "fence": 1,
                "sample_ref": "ctx_unknown_1",
            }) + "\n",
            encoding="utf-8",
        )
        _age(ledger)

        rc_check, due, err_check = self._run_cli("go", "--sweep", "--check")
        self.assertEqual((rc_check, due), (0, {"unknown-1": "unknown_submitted"}), err_check)

        rc_sweep, results, err_sweep = self._run_cli("go", "--sweep")
        self.assertEqual((rc_sweep, results), (0, {"unknown-1": "unknown_submitted"}), err_sweep)
        self.send.assert_called_once()
        self.assertTrue((run_dir / "sweep-notified").exists())

    def test_missing_registry_still_releases_seat_and_records_stop_in_default_entry_dir(self) -> None:
        reg = host_reservations.registry_path(self.cfg)
        self.assertFalse(os.path.lexists(reg))
        run_dir, engine = self._make_run(
            "stopped-default", state_root=self.default_state, status="running", stopped=True,
        )
        ledger = engine / "ledger.jsonl"
        ledger.write_text(
            json.dumps({
                "type": "submit",
                "state": "submitted",
                "status": "submitted",
                "node": "review-1",
                "node_type": "review",
                "placement": "local",
                "lane": "local_audit",
                "attempt": 1,
                "fence": 1,
                "sample_ref": "ctx_rev_default",
            }) + "\n",
            encoding="utf-8",
        )
        _age(ledger)

        rc, results, err = self._run_cli("go", "--sweep")
        self.assertEqual((rc, results), (0, {}), err)
        self.launch.assert_called_once()
        cmd = self.launch.call_args.args[0]
        self.assertIn("release", cmd)
        self.assertIn("review-1", cmd)
        doc = json.loads((run_dir / "journal.json").read_text(encoding="utf-8"))
        self.assertEqual((doc["status"], doc["reason"]), ("refused", "stop_requested"))

    def test_missing_registry_with_no_due_runs_preserves_check_exit_3(self) -> None:
        reg = host_reservations.registry_path(self.cfg)
        self.assertFalse(os.path.lexists(reg))
        # Case 1: default_entry_dir does not exist at all -> exit 3 on --check, exit 0 on --sweep.
        self.assertEqual(self._run_cli("go", "--sweep", "--check")[:2], (3, {}))
        self.assertEqual(self._run_cli("go", "--sweep")[:2], (0, {}))
        self.assertFalse((self.cfg / cli.SCAN_LOCK_FILENAME).exists())

        # Case 2: default_entry_dir has only a settled done run -> exit 3 on --check.
        self._make_run("settled-1", state_root=self.default_state, status="done", phase="ship", reason="ok")
        self.assertEqual(self._run_cli("go", "--sweep", "--check")[:2], (3, {}))


class EntryPeersFailClosedTests(SweepFailClosedBase):
    """P0: entry_sweep._entry_peer_state_dirs must fail closed rather than returning []."""

    def test_missing_entry_peers_returns_empty_list(self) -> None:
        self.assertFalse(os.path.lexists(host_reservations.entry_peers_path(self.cfg)))
        self.assertEqual(entry_sweep._entry_peer_state_dirs(self.env), [])

    def test_corrupt_symlink_and_non_regular_entry_peers_fail_closed(self) -> None:
        peers = host_reservations.entry_peers_path(self.cfg)
        valid_outside = self.root / "outside-peers.json"
        valid_outside.write_text(json.dumps({"version": 1, "state_dirs": []}), encoding="utf-8")
        missing_target = self.root / "missing-peers.json"

        cases = (
            ("corrupt_json", lambda: peers.write_text("{not-json", encoding="utf-8"), lambda: peers.unlink()),
            ("dangling_symlink", lambda: peers.symlink_to(missing_target), lambda: peers.unlink()),
            ("live_symlink", lambda: peers.symlink_to(valid_outside), lambda: peers.unlink()),
            ("directory", lambda: peers.mkdir(), lambda: peers.rmdir()),
        )
        for label, create_bad, cleanup_bad in cases:
            with self.subTest(case=label):
                create_bad()
                try:
                    with self.assertRaises(host_reservations.HostReservationError) as ctx:
                        entry_sweep._entry_peer_state_dirs(self.env)
                    self.assertEqual(ctx.exception.code, "registry_unreadable")

                    for flags in (("--sweep",), ("--sweep", "--check")):
                        rc, doc, err = self._run_cli("go", *flags)
                        self.assertEqual(rc, 1, (label, flags, doc, err))
                        self.assertEqual(doc, {"reason": "sweep_failed"})
                        self.assertIn("registry_unreadable", err)
                finally:
                    cleanup_bad()

    def test_locked_entry_peers_raises_lock_timeout_instead_of_empty(self) -> None:
        _, engine = self._make_run("peer-locked", state_root=self.other_state, status="running")
        host_reservations.record_entry_peers([engine], config_dir=self.cfg)
        lock_file = host_reservations.entry_peers_lock_path(self.cfg)
        fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(host_reservations.HostReservationError) as ctx:
                entry_sweep._entry_peer_state_dirs(self.env)
            self.assertEqual(ctx.exception.code, "reservation_lock_timeout")

            rc, doc, err = self._run_cli("go", "--sweep")
            self.assertEqual(rc, 1, (doc, err))
            self.assertEqual(doc, {"reason": "sweep_failed"})
            self.assertIn("reservation_lock_timeout", err)
        finally:
            os.close(fd)

    def test_valid_entry_peers_swept_even_without_host_registry(self) -> None:
        self.assertFalse(os.path.lexists(host_reservations.registry_path(self.cfg)))
        _, engine = self._make_run("peer-only", state_root=self.other_state, status="running")
        host_reservations.record_entry_peers([engine], config_dir=self.cfg)

        rc, results, err = self._run_cli("go", "--sweep")
        self.assertEqual((rc, results), (0, {"peer-only": "resume"}), err)
        self.launch.assert_called_once()


class StoppedRunReleaseFailureTests(SweepFailClosedBase):
    """P1: _release_seats raising on a stopped run must still call _record_stop and surface error."""

    def test_stopped_running_run_still_records_stop_when_release_seats_raises(self) -> None:
        run_dir, engine = self._make_run("stopped-err", state_root=self.default_state, status="running", stopped=True)
        host_reservations.register_state_dir(engine, config_dir=self.cfg)

        with mock.patch.object(
            entry_sweep,
            "_release_seats",
            side_effect=host_reservations.HostReservationError("ledger corrupt", code="ledger_unreadable"),
        ) as release_mock:
            rc, results, err = self._run_cli("go", "--sweep")

        self.assertEqual(rc, 0, err)
        release_mock.assert_called_once()
        self.assertIn("release_seats failed (ledger_unreadable)", err)
        self.assertEqual(results.get("stopped-err"), "sweep failed (HostReservationError)")

        doc = json.loads((run_dir / "journal.json").read_text(encoding="utf-8"))
        self.assertEqual((doc["status"], doc["reason"]), ("refused", "stop_requested"))
        self.assertIn("--resume stopped-err", doc["next_command"])
        self.assertTrue((run_dir / "report.md").is_file())

    def test_stopped_waiting_run_clears_pins_and_sibling_run_still_sweeps_when_release_raises(self) -> None:
        stopped_dir, stopped_eng = self._make_run(
            "stopped-wait",
            state_root=self.default_state,
            status="waiting",
            reason="awaiting_files",
            stopped=True,
            extra={"base_sha": "a" * 40, "engine_commit": "b" * 40, "engine_prepared": True},
        )
        _, sibling_eng = self._make_run("sibling-ok", state_root=self.default_state, status="running")
        host_reservations.register_state_dir(stopped_eng, config_dir=self.cfg)
        host_reservations.register_state_dir(sibling_eng, config_dir=self.cfg)

        with mock.patch.object(entry_sweep, "_release_seats", side_effect=OSError("spawn refused")):
            rc, results, err = self._run_cli("go", "--sweep")

        self.assertEqual(rc, 0, err)
        self.assertIn("release_seats failed (OSError)", err)
        self.assertEqual(results.get("stopped-wait"), "sweep failed (OSError)")
        self.assertEqual(results.get("sibling-ok"), "resume")
        self.launch.assert_called_once()

        doc = json.loads((stopped_dir / "journal.json").read_text(encoding="utf-8"))
        self.assertEqual((doc["status"], doc["reason"]), ("refused", "stop_requested"))
        self.assertEqual((doc["base_sha"], doc["engine_commit"], doc["engine_prepared"]), ("", "", False))


class ResumeLogSymlinkHardeningTests(SweepFailClosedBase):
    """P2: entry_sweep.spawn refuses symlink / non-regular resume.log via O_NOFOLLOW."""

    def test_spawn_refuses_live_and_dangling_symlink_and_non_regular_resume_log(self) -> None:
        run_dir, _ = self._make_run("symlink-log", state_root=self.default_state, status="running")
        log_path = run_dir / "resume.log"
        sentinel = self.root / "sentinel.txt"
        sentinel.write_text("untouched", encoding="utf-8")
        dangling_target = self.root / "never-created.log"

        cases = (
            ("live_symlink", lambda: log_path.symlink_to(sentinel), lambda: log_path.unlink(), errno.ELOOP),
            ("dangling_symlink", lambda: log_path.symlink_to(dangling_target), lambda: log_path.unlink(), errno.ELOOP),
            ("directory", lambda: log_path.mkdir(), lambda: log_path.rmdir(), None),
            ("fifo", lambda: os.mkfifo(log_path), lambda: log_path.unlink(), None),
        )
        for label, create_bad, cleanup_bad, expected_errno in cases:
            with self.subTest(case=label):
                create_bad()
                try:
                    with self.assertRaises(OSError) as ctx:
                        entry_sweep.spawn(run_dir, "workro", self.env, "--auto-resume", REPO)
                    if expected_errno is not None:
                        self.assertEqual(ctx.exception.errno, expected_errno)
                finally:
                    cleanup_bad()
        self.launch.assert_not_called()
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "untouched")
        self.assertFalse(os.path.lexists(dangling_target))

    def test_spawn_creates_regular_0600_resume_log_with_path_name(self) -> None:
        run_dir, _ = self._make_run("regular-log", state_root=self.default_state, status="running")
        log_path = run_dir / "resume.log"
        entry_sweep.spawn(run_dir, "workro", self.env, "--auto-resume", REPO)
        self.launch.assert_called_once()
        stdout = self.launch.call_args.kwargs["stdout"]
        self.assertEqual(Path(stdout.name), log_path)
        st = os.lstat(log_path)
        self.assertTrue(stat.S_ISREG(st.st_mode))
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
