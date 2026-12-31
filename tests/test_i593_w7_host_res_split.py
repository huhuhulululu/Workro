"""Regression tests for Item 593 Wave 7 Card W7-5 (host_res_ledger split & sys_io atomic writes)."""

from __future__ import annotations

import ast
import errno
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from workro import host_res_ledger, host_reservations, sys_io  # noqa: E402

MAX_HOST_RESERVATIONS_LOC = 1650
MIN_HOST_RES_LEDGER_LOC = 1000

MOVED_CALLABLE_AND_TYPE_SYMBOLS = (
    "CompletedCleanup",
    "_LedgerSummary",
    "_WorkerAnswers",
    "_activity_state",
    "_entry_matches_event",
    "_entry_peer_needs_preservation",
    "_evaluate_entry_against_events",
    "_event_candidate_tokens",
    "_event_task_id",
    "_extract_unsettled_ledger_attempts",
    "_has_active_claims",
    "_is_explicit_terminal_receipt",
    "_is_local_placement",
    "_is_non_submitted_unknown_marker",
    "_is_pre_submit_terminal",
    "_is_unknown_receipt",
    "_ledger_event_host_pool",
    "_ledger_lstat",
    "_peer_has_unsent_report",
    "_probe_entry_run_lock",
    "_read_ledger_events_readonly",
    "_read_ledger_events_with_meta",
    "_read_ledger_summary_cached",
    "_reconcile_registry",
    "_record_activity",
    "_registry_with_answers",
    "_replay_entry_state",
    "_same_attempt",
    "_settles",
    "_stat_sig",
    "_state_dir_settled_mtime",
    "_summarize_ledger_events",
    "completed_worker_cleanups",
    "count_local_attempts",
    "is_settled_cleanup",
    "replay_activity",
    "unknown_submitted_nodes",
    "unsettled_submissions_locked",
)

MOVED_DATA_SYMBOLS = (
    "_CONFIRMED_RELEASES",
    "_DEFAULT_READ_LEDGER_EVENTS_READONLY",
    "_EMPTY_LEDGER_SUMMARY",
    "_ENTRY_ENGINE_RE",
    "_LEDGER_CACHE_LOCK",
    "_LEDGER_EVENTS_CACHE",
    "_LEDGER_SUMMARY_CACHE",
    "_LOCAL_LANE_NAMES",
    "_MAX_LEDGER_EVENTS_CACHE",
    "_MAX_LEDGER_SUMMARY_CACHE",
    "_RegistryLedgers",
)


def _python_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    return env


class TestHostReservationsSplit(unittest.TestCase):
    def test_import_order_independence_and_no_eager_cycle(self) -> None:
        scripts = (
            (
                "host_res_ledger_first",
                (
                    "import sys, workro.host_res_ledger as hrl; "
                    "assert 'workro.host_reservations' not in sys.modules; "
                    "assert hrl.completed_worker_cleanups([]) == {}; "
                    "assert hrl._extract_unsettled_ledger_attempts([]) == []; "
                    "import workro.host_reservations as hr; "
                    "assert hr._reconcile_registry is hrl._reconcile_registry"
                ),
            ),
            (
                "host_reservations_first",
                (
                    "import workro.host_reservations as hr; "
                    "import workro.host_res_ledger as hrl; "
                    "assert hr._reconcile_registry is hrl._reconcile_registry; "
                    "assert hr._read_ledger_events_with_meta is hrl._read_ledger_events_with_meta; "
                    "assert hr.completed_worker_cleanups([]) == {}"
                ),
            ),
        )
        for label, code in scripts:
            with self.subTest(order=label):
                proc = subprocess.run(
                    [sys.executable, "-c", code],
                    env=_python_env(),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"{label} failed: {proc.stderr}")

    def test_all_moved_symbols_reexported_from_canonical_host_res_ledger(self) -> None:
        all_expected = set(MOVED_CALLABLE_AND_TYPE_SYMBOLS) | set(MOVED_DATA_SYMBOLS)
        self.assertEqual(set(host_res_ledger.__all__), all_expected)

        for name in MOVED_CALLABLE_AND_TYPE_SYMBOLS:
            with self.subTest(symbol=name):
                self.assertTrue(hasattr(host_reservations, name), f"host_reservations missing {name}")
                hr_obj = getattr(host_reservations, name)
                hrl_obj = getattr(host_res_ledger, name)
                self.assertIs(hr_obj, hrl_obj)
                self.assertEqual(hrl_obj.__module__, "workro.host_res_ledger")

        for name in MOVED_DATA_SYMBOLS:
            with self.subTest(data_symbol=name):
                self.assertTrue(hasattr(host_reservations, name), f"host_reservations missing {name}")
                self.assertIs(getattr(host_reservations, name), getattr(host_res_ledger, name))

    def test_monkeypatch_facade_parity_on_host_reservations(self) -> None:
        events = [
            {"type": "submit", "node": "n1", "attempt": 1, "fence": 1, "status": "submitted", "placement": "local"},
            {"type": "receipt", "node": "n1", "attempt": 1, "fence": 1, "status": "completed", "exit_code": 0},
        ]
        # 1. Patching _same_attempt on host_reservations must be observed inside host_res_ledger.
        with patch.object(host_reservations, "_same_attempt", wraps=host_res_ledger._same_attempt) as spy_same:
            res = host_res_ledger._extract_unsettled_ledger_attempts(events)
            self.assertEqual(res, [])
            self.assertGreaterEqual(spy_same.call_count, 1)

        # 2. Patching _same_attempt directly on host_res_ledger must also apply.
        with patch.object(host_res_ledger, "_same_attempt", wraps=host_res_ledger._same_attempt) as spy_direct:
            res = host_res_ledger._extract_unsettled_ledger_attempts(events)
            self.assertEqual(res, [])
            self.assertGreaterEqual(spy_direct.call_count, 1)

        # 3. Patching _read_ledger_events_readonly on host_reservations bypasses the stat cache.
        stub_events = [
            {"type": "submit", "node": "n-stub", "attempt": 1, "fence": 1, "status": "submitted", "placement": "local"},
        ]
        with patch.object(host_reservations, "_read_ledger_events_readonly", return_value=stub_events) as spy_read:
            summary = host_res_ledger._read_ledger_summary_cached("/nonexistent/state/dir")
            spy_read.assert_called_once()
            self.assertEqual(summary.event_count, 1)
            self.assertEqual(len(summary.unsettled_reconcile), 1)

        # 4. Patching _is_pid_dead on host_reservations is honored by _evaluate_entry_against_events.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            cfg_dir = root / "cfg"
            state_dir = root / "state"
            cfg_dir.mkdir()
            state_dir.mkdir()
            entry = {
                "host": "local",
                "pool": "local",
                "attempt_token": "tok-1",
                "fence": 1,
                "state_dir": str(state_dir),
                "state": "reserved",
                "reserved_at": 1000.0,
                "heartbeat_at": 1000.0,
                "owner_pid": os.getpid(),
                "expires_at": 2000.0,
                "ledger_start": 0,
            }
            answers = host_reservations._WorkerAnswers(entries={"tok-1": entry}, exited={})
            with patch.object(host_reservations, "_is_pid_dead", return_value=True) as spy_dead:
                surviving, needs_marker = host_res_ledger._evaluate_entry_against_events(
                    entry, [], now=1001.0, cfg_dir=cfg_dir, answers=answers,
                )
                spy_dead.assert_called_once_with(os.getpid())
                self.assertIsNone(surviving)
                self.assertFalse(needs_marker)

    def test_atomic_writes_use_sys_io_preserve_0600_and_refuse_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            cfg_dir = root / "cfg"
            cfg_dir.mkdir(mode=0o700)
            decoy = root / "decoy.json"
            decoy.write_text('{"decoy":true}\n', encoding="utf-8")

            # Verify delegation to sys_io.atomic_write_bytes with exact flags + 0600 permissions.
            doc = {"version": host_reservations.REGISTRY_VERSION, "entries": {}, "state_dirs": []}
            with patch.object(sys_io, "atomic_write_bytes", wraps=sys_io.atomic_write_bytes) as spy_write:
                host_reservations._atomic_write_registry_locked(cfg_dir, doc)
                host_reservations._atomic_write_entry_peers_locked(cfg_dir, [str(root / "sd1")])
                self.assertEqual(spy_write.call_count, 2)
                for call in spy_write.call_args_list:
                    self.assertEqual(call.kwargs.get("mode"), 0o600)
                    self.assertIs(call.kwargs.get("mkdir"), False)
                    self.assertIs(call.kwargs.get("dir_fsync"), False)

            rpath = cfg_dir / host_reservations.REGISTRY_FILENAME
            ppath = cfg_dir / host_reservations.ENTRY_PEERS_FILENAME
            self.assertEqual(stat.S_IMODE(rpath.lstat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(ppath.lstat().st_mode), 0o600)
            self.assertEqual(json.loads(rpath.read_text(encoding="utf-8")), doc)
            self.assertEqual(
                json.loads(ppath.read_text(encoding="utf-8")),
                {"version": host_reservations.ENTRY_PEERS_VERSION, "state_dirs": [str(root / "sd1")]},
            )
            leftover_tmps = [p.name for p in cfg_dir.iterdir() if ".tmp." in p.name]
            self.assertEqual(leftover_tmps, [])

            # Verify OSError maps to registry_write_failed.
            with patch.object(sys_io, "atomic_write_bytes", side_effect=OSError("simulated io error")):
                with self.assertRaises(host_reservations.HostReservationError) as reg_err:
                    host_reservations._atomic_write_registry_locked(cfg_dir, doc)
                self.assertEqual(reg_err.exception.code, "registry_write_failed")

                with self.assertRaises(host_reservations.HostReservationError) as peer_err:
                    host_reservations._atomic_write_entry_peers_locked(cfg_dir, [str(root / "sd1")])
                self.assertEqual(peer_err.exception.code, "registry_write_failed")

            # Verify symlink refusal on both registry and entry-peers files.
            rpath.unlink()
            os.symlink(str(decoy), str(rpath))
            with self.assertRaises(host_reservations.HostReservationError) as reg_sym:
                host_reservations._atomic_write_registry_locked(cfg_dir, doc)
            self.assertEqual(reg_sym.exception.code, "registry_unreadable")
            self.assertEqual(decoy.read_text(encoding="utf-8"), '{"decoy":true}\n')

            ppath.unlink()
            os.symlink(str(decoy), str(ppath))
            with self.assertRaises(host_reservations.HostReservationError) as peer_sym:
                host_reservations._atomic_write_entry_peers_locked(cfg_dir, [str(root / "sd1")])
            self.assertEqual(peer_sym.exception.code, "registry_unreadable")
            self.assertEqual(decoy.read_text(encoding="utf-8"), '{"decoy":true}\n')

    def test_post_replace_dir_fsync_is_best_effort_while_file_fsync_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            cfg_dir = root / "cfg"
            cfg_dir.mkdir(mode=0o700)
            doc = {"version": host_reservations.REGISTRY_VERSION, "entries": {}, "state_dirs": []}
            peers = [str(root / "sd1")]
            rpath = cfg_dir / host_reservations.REGISTRY_FILENAME
            ppath = cfg_dir / host_reservations.ENTRY_PEERS_FILENAME

            real_fsync = os.fsync
            dir_fsync_calls: list[int] = []
            file_fsync_calls: list[int] = []

            def _fail_dir_fsync(fd: int) -> None:
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    dir_fsync_calls.append(fd)
                    raise OSError(errno.EIO, "dir fsync io err")
                file_fsync_calls.append(fd)
                real_fsync(fd)

            with patch.object(os, "fsync", side_effect=_fail_dir_fsync):
                host_reservations._atomic_write_registry_locked(cfg_dir, doc)
                host_reservations._atomic_write_entry_peers_locked(cfg_dir, peers)

            self.assertEqual(len(dir_fsync_calls), 2)
            self.assertEqual(len(file_fsync_calls), 2)
            self.assertEqual(stat.S_IMODE(rpath.lstat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(ppath.lstat().st_mode), 0o600)
            self.assertEqual(json.loads(rpath.read_text(encoding="utf-8")), doc)
            self.assertEqual(
                json.loads(ppath.read_text(encoding="utf-8")),
                {"version": host_reservations.ENTRY_PEERS_VERSION, "state_dirs": peers},
            )

            # File fsync failure must still fail closed with registry_write_failed and leave existing files intact.
            updated_doc = {"version": host_reservations.REGISTRY_VERSION, "entries": {}, "state_dirs": [str(root / "sd2")]}
            updated_peers = [str(root / "sd1"), str(root / "sd2")]

            def _fail_file_fsync(fd: int) -> None:
                if not stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise OSError(errno.EIO, "file fsync io err")
                real_fsync(fd)

            with patch.object(os, "fsync", side_effect=_fail_file_fsync):
                with self.assertRaises(host_reservations.HostReservationError) as reg_err:
                    host_reservations._atomic_write_registry_locked(cfg_dir, updated_doc)
                self.assertEqual(reg_err.exception.code, "registry_write_failed")

                with self.assertRaises(host_reservations.HostReservationError) as peer_err:
                    host_reservations._atomic_write_entry_peers_locked(cfg_dir, updated_peers)
                self.assertEqual(peer_err.exception.code, "registry_write_failed")

            self.assertEqual(json.loads(rpath.read_text(encoding="utf-8")), doc)
            self.assertEqual(
                json.loads(ppath.read_text(encoding="utf-8")),
                {"version": host_reservations.ENTRY_PEERS_VERSION, "state_dirs": peers},
            )
            self.assertEqual([p.name for p in cfg_dir.iterdir() if ".tmp." in p.name], [])

    def test_line_count_regression_guard_and_no_cross_test_imports(self) -> None:
        hr_lines = (SRC_DIR / "workro" / "host_reservations.py").read_text(encoding="utf-8").splitlines()
        hrl_lines = (SRC_DIR / "workro" / "host_res_ledger.py").read_text(encoding="utf-8").splitlines()
        self.assertLess(
            len(hr_lines),
            MAX_HOST_RESERVATIONS_LOC,
            f"host_reservations.py must stay < {MAX_HOST_RESERVATIONS_LOC} LOC (got {len(hr_lines)})",
        )
        self.assertGreaterEqual(
            len(hrl_lines),
            MIN_HOST_RES_LEDGER_LOC,
            f"host_res_ledger.py must contain extracted ledger subsystem (>= {MIN_HOST_RES_LEDGER_LOC} LOC, got {len(hrl_lines)})",
        )
        # Ensure host_reservations.py uses sys_io.atomic_write_bytes with zero hand-rolled os.replace calls.
        hr_tree = ast.parse("\n".join(hr_lines), filename="host_reservations.py")
        os_replaces = [
            node.lineno
            for node in ast.walk(hr_tree)
            if isinstance(node, ast.Attribute)
            and node.attr == "replace"
            and isinstance(node.value, ast.Name)
            and node.value.id == "os"
        ]
        self.assertEqual(os_replaces, [], f"Unexpected hand-rolled os.replace in host_reservations.py: {os_replaces}")


if __name__ == "__main__":
    unittest.main()
