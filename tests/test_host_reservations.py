"""Unit, concurrency, and negative tests for workro.host_reservations and local-only saturation."""

from __future__ import annotations

import fcntl
import json
import multiprocessing
import os
from pathlib import Path
import stat
import threading
import unittest
from unittest.mock import patch
from typing import Any, Dict, List, Optional, Tuple

from tests import config_test_dir
from tests._helpers_accept_exec import _FakeEnv, _make_fake_runner
from workro import host_reservations
from workro.exec_local import (
    LANE_IMPLEMENT,
    check_local_saturation,
)
from workro.exec_local_support import _count_local_submitted_unsettled
from workro.host_reservations import (
    HostReservationError,
    counts,
    heartbeat,
    lock_path,
    registry_path,
    release,
    reserve,
)
from workro.ledger import Ledger


def _mp_reserve_worker(args: Tuple[str, str, str, str, int, int, str]) -> Tuple[bool, Optional[str]]:
    cfg_dir, host, pool, token, fence, cap, state_dir = args
    return reserve(
        host,
        pool,
        token,
        fence,
        state_dir,
        cap=cap,
        config_dir=cfg_dir,
        lock_timeout_s=5.0,
    )


def _mp_hold_lock_worker(lpath_str: str, ready_q: Any, release_q: Any) -> None:
    fd = os.open(lpath_str, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        ready_q.put("locked")
        release_q.get(timeout=10.0)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _submit_event(
    *,
    node: str,
    task_id: str,
    attempt: int = 1,
    fence: int = 1,
    placement: str = LANE_IMPLEMENT,
    lane: Optional[str] = None,
    dispatch_id: Optional[str] = "ctx_w_001",
    node_type: str = "implement",
    ts: float = 1700000000.0,
) -> Dict[str, Any]:
    ev: Dict[str, Any] = {
        "type": "submit",
        "node": node,
        "graph": task_id,
        "feature": task_id,
        "node_type": node_type,
        "placement": placement,
        "agent": "codex",
        "model": "gpt-5.4",
        "effort": "high",
        "account": "acct-a1",
        "family": "openai",
        "attempt": attempt,
        "fence": fence,
        "state": "submitted",
        "status": "submitted",
        "timestamp": ts,
    }
    if lane is not None:
        ev["lane"] = lane
    if dispatch_id is not None:
        ev["sample_ref"] = dispatch_id
    return ev


def _terminal_receipt(
    *,
    node: str,
    task_id: str,
    attempt: int = 1,
    fence: int = 1,
    placement: str = LANE_IMPLEMENT,
    dispatch_id: Optional[str] = "ctx_w_001",
    status: str = "completed",
    exit_code: int = 0,
    node_type: str = "implement",
    ts: float = 1700000010.0,
) -> Dict[str, Any]:
    ev: Dict[str, Any] = {
        "type": "receipt",
        "node": node,
        "graph": task_id,
        "feature": task_id,
        "node_type": node_type,
        "placement": placement,
        "agent": "codex",
        "model": "gpt-5.4",
        "effort": "high",
        "account": "acct-a1",
        "family": "openai",
        "attempt": attempt,
        "fence": fence,
        "state": status,
        "status": status,
        "exit_code": exit_code,
        "timestamp": ts,
    }
    if dispatch_id is not None:
        ev["sample_ref"] = dispatch_id
    return ev


class TestHostReservationsCrossLedger(unittest.TestCase):
    """Host-wide durable registry across multiple ledgers sharing one pool cap."""

    def test_two_ledgers_share_one_pool_cap_from_limits_json(self) -> None:
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            (cfg / "limits.json").write_text(
                json.dumps({
                    "freshness_s": 600,
                    "local_workers": {"value": [2, 2]},
                    "external_procs": 12,
                    "plane_caps": {"value": {"cloud": 2, "remote": 2, "vm": 1, "local": 2}},
                }),
                encoding="utf-8",
            )
            state_a = root / "state-a"
            state_b = root / "state-b"
            state_a.mkdir()
            state_b.mkdir()

            ok1, r1 = reserve("local", "local", "tok-a1", 1, state_a, config_dir=cfg, now=1000.0)
            self.assertEqual((ok1, r1), (True, None))

            ok2, r2 = reserve("local", "local", "tok-b1", 1, state_b, config_dir=cfg, now=1001.0)
            self.assertEqual((ok2, r2), (True, None))
            self.assertEqual(counts(config_dir=cfg), {"local": {"local": 2}})
            self.assertEqual(counts("local", config_dir=cfg), {"local": {"local": 2}})
            self.assertEqual(counts("host-other", config_dir=cfg), {})

            # Third attempt from either ledger hits the shared host pool cap of 2.
            ok3, r3 = reserve("local", "local", "tok-a2", 1, state_a, config_dir=cfg, now=1002.0)
            self.assertEqual((ok3, r3), (False, "pool_cap_reached"))
            ok4, r4 = reserve("local", "local", "tok-b2", 1, state_b, config_dir=cfg, now=1003.0)
            self.assertEqual((ok4, r4), (False, "pool_cap_reached"))

            # Idempotent re-reserve for an already-held token with same fence does not double count.
            ok_idem, r_idem = reserve("local", "local", "tok-a1", 1, state_a, config_dir=cfg, now=1004.0)
            self.assertEqual((ok_idem, r_idem), (True, None))
            self.assertEqual(counts("local", config_dir=cfg), {"local": {"local": 2}})

            # Another pool on the same host has its own independent cap.
            ok_vm, r_vm = reserve("local", "vm", "tok-vm1", 1, state_a, config_dir=cfg, now=1005.0)
            self.assertEqual((ok_vm, r_vm), (True, None))
            self.assertEqual(counts("local", config_dir=cfg), {"local": {"local": 2, "vm": 1}})

            # Releasing tok-a1 with matching fence frees one local slot for ledger B.
            rel_ok, rel_r = release("tok-a1", 1, config_dir=cfg)
            self.assertEqual((rel_ok, rel_r), (True, None))
            self.assertEqual(counts("local", config_dir=cfg), {"local": {"local": 1, "vm": 1}})

            ok5, r5 = reserve("local", "local", "tok-b2", 1, state_b, config_dir=cfg, now=1006.0)
            self.assertEqual((ok5, r5), (True, None))
            self.assertEqual(counts("local", config_dir=cfg), {"local": {"local": 2, "vm": 1}})

    def test_positional_api_via_workro_config_dir_env(self) -> None:
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            (cfg / "limits.json").write_text(
                json.dumps({
                    "freshness_s": 600,
                    "local_workers": {"value": [1, 1]},
                    "external_procs": 12,
                    "plane_caps": {"value": {"cloud": 1, "remote": 1, "vm": 1, "local": 1}},
                }),
                encoding="utf-8",
            )
            state_a = root / "state-a"
            state_b = root / "state-b"
            state_a.mkdir()
            state_b.mkdir()
            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(cfg)}):
                self.assertEqual(counts(), {})
                self.assertEqual(reserve("local", "local", "env-a1", 1, str(state_a)), (True, None))
                self.assertEqual(reserve("local", "local", "env-b1", 1, str(state_b)), (False, "pool_cap_reached"))
                self.assertEqual(counts(), {"local": {"local": 1}})
                self.assertEqual(counts("local"), {"local": {"local": 1}})
                self.assertEqual(release("env-a1", 2), (False, "fence_mismatch"))
                self.assertEqual(release("env-a1", 1), (True, None))
                self.assertEqual(counts(), {})
                self.assertEqual(reserve("local", "local", "env-b1", 1, str(state_b)), (True, None))

    def test_reconcile_counts_unreserved_ledger_attempts_and_deduplicates_with_reservations(self) -> None:
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            state_a = root / "state-a"
            state_b = root / "state-b"
            ledger_a = Ledger(str(state_a))
            state_b.mkdir()

            # Reserve tok for n-a1:1 on ledger A, then ledger A appends BOTH submit AND unknown_submitted.
            ok1, r1 = reserve(
                "local",
                "local",
                "n-a1:1",
                1,
                state_a,
                cap=2,
                config_dir=cfg,
                now=1000.0,
                node_id="n-a1",
                task_id="task-a",
                attempt_id=1,
            )
            self.assertEqual((ok1, r1), (True, None))
            ledger_a.append_many([
                _submit_event(node="n-a1", task_id="task-a", attempt=1, fence=1, dispatch_id="ctx_a1"),
                {
                    "type": "unknown_submitted",
                    "node": "n-a1",
                    "graph": "task-a",
                    "feature": "task-a",
                    "node_type": "implement",
                    "placement": LANE_IMPLEMENT,
                    "agent": "codex",
                    "model": "gpt-5.4",
                    "effort": "high",
                    "account": "acct-a1",
                    "family": "openai",
                    "attempt": 1,
                    "fence": 1,
                    "sample_ref": "ctx_a1",
                    "state": "unknown_submitted",
                    "status": "needs_you",
                    "reason": "timeout",
                    "timestamp": 1005.0,
                },
                {
                    "type": "dispatch_unknown",
                    "node": "n-a1",
                    "lane": LANE_IMPLEMENT,
                    "reason": "timeout",
                    "attempt": 1,
                    "fence": 1,
                    "status": "submission_unknown",
                    "timestamp": 1006.0,
                },
            ])
            # Reservation + submit + unknown_submitted for the same attempt MUST count as 1, not 2 or 3.
            self.assertEqual(counts("local", config_dir=cfg), {"local": {"local": 1}})

            # An unreserved live submit in ledger A ALSO counts toward the shared cap.
            ledger_a.append(
                _submit_event(node="n-a2", task_id="task-a2", attempt=1, fence=1, dispatch_id="ctx_a2")
            )
            self.assertEqual(counts("local", config_dir=cfg), {"local": {"local": 2}})

            # Ledger B is now blocked at cap=2.
            ok_b, r_b = reserve("local", "local", "n-b1:1", 1, state_b, cap=2, config_dir=cfg, now=1010.0)
            self.assertEqual((ok_b, r_b), (False, "pool_cap_reached"))

            # Terminal receipt for n-a2 with matching fence frees that slot.
            ledger_a.append(
                _terminal_receipt(node="n-a2", task_id="task-a2", attempt=1, fence=1, dispatch_id="ctx_a2")
            )
            self.assertEqual(counts("local", config_dir=cfg), {"local": {"local": 1}})

            # Ledger B can now reserve.
            ok_b2, r_b2 = reserve("local", "local", "n-b1:1", 1, state_b, cap=2, config_dir=cfg, now=1020.0)
            self.assertEqual((ok_b2, r_b2), (True, None))
            self.assertEqual(counts("local", config_dir=cfg), {"local": {"local": 2}})

            # Explicit matching-fence release frees even an unknown_submitted attempt; stale fence does not.
            self.assertEqual(release("n-a1:1", 2, config_dir=cfg), (False, "fence_mismatch"))
            self.assertEqual(counts("local", config_dir=cfg), {"local": {"local": 2}})
            self.assertEqual(release("n-a1:1", 1, config_dir=cfg), (True, None))
            self.assertEqual(counts("local", config_dir=cfg), {"local": {"local": 1}})


class TestHostReservationsConcurrency(unittest.TestCase):
    """Concurrent reserve under the single host-wide fcntl.flock across threads and processes."""

    def test_concurrent_reserve_threads_never_exceed_pool_cap(self) -> None:
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            state_a = root / "state-a"
            state_b = root / "state-b"
            state_a.mkdir()
            state_b.mkdir()

            cap = 3
            total_threads = 16
            barrier = threading.Barrier(total_threads)
            results: List[Tuple[bool, Optional[str]]] = [None] * total_threads  # type: ignore[list-item]

            def worker(idx: int) -> None:
                sd = state_a if idx % 2 == 0 else state_b
                barrier.wait()
                results[idx] = reserve(
                    "host-a",
                    "local",
                    f"thr-tok-{idx}",
                    1,
                    sd,
                    cap=cap,
                    config_dir=cfg,
                    lock_timeout_s=5.0,
                )

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(total_threads)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15.0)
                self.assertFalse(t.is_alive())

            succeeded = [r for r in results if r[0]]
            refused = [r for r in results if not r[0]]
            self.assertEqual(len(succeeded), cap, results)
            self.assertEqual(len(refused), total_threads - cap, results)
            self.assertTrue(all(reason == "pool_cap_reached" for _, reason in refused), refused)
            self.assertEqual(counts("host-a", config_dir=cfg), {"host-a": {"local": cap}})

    def test_concurrent_reserve_processes_never_exceed_pool_cap(self) -> None:
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            state_a = root / "state-a"
            state_b = root / "state-b"
            state_a.mkdir()
            state_b.mkdir()

            cap = 2
            n_procs = 8
            ctx = multiprocessing.get_context("spawn")
            work = [
                (str(cfg), "host-mp", "local", f"mp-tok-{i}", 1, cap, str(state_a if i % 2 == 0 else state_b))
                for i in range(n_procs)
            ]
            with ctx.Pool(processes=n_procs) as pool:
                results = pool.map(_mp_reserve_worker, work)

            succeeded = [r for r in results if r[0]]
            refused = [r for r in results if not r[0]]
            self.assertEqual(len(succeeded), cap, results)
            self.assertEqual(len(refused), n_procs - cap, results)
            self.assertTrue(all(reason == "pool_cap_reached" for _, reason in refused), refused)
            self.assertEqual(counts("host-mp", config_dir=cfg), {"host-mp": {"local": cap}})


class TestHostReservationsFencingAndHeartbeats(unittest.TestCase):
    """Stale-fence release ignored; stale heartbeats never free slots."""

    def test_stale_fence_release_and_terminal_record_ignored(self) -> None:
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            state_a = root / "state-a"
            ledger_a = Ledger(str(state_a))

            ok, reason = reserve(
                "host-a",
                "local",
                "n-1:1",
                2,
                state_a,
                cap=1,
                config_dir=cfg,
                now=1000.0,
                node_id="n-1",
                task_id="task-1",
                attempt_id=1,
                dispatch_id="ctx_f2",
            )
            self.assertEqual((ok, reason), (True, None))

            # Stale fence (1 < 2) release is ignored.
            self.assertEqual(release("n-1:1", 1, config_dir=cfg), (False, "stale_fence"))
            self.assertEqual(counts("host-a", config_dir=cfg), {"host-a": {"local": 1}})

            # Higher mismatched fence (3 != 2) release is also ignored.
            self.assertEqual(release("n-1:1", 3, config_dir=cfg), (False, "fence_mismatch"))
            self.assertEqual(counts("host-a", config_dir=cfg), {"host-a": {"local": 1}})

            # Stale-fence reserve attempt is rejected.
            self.assertEqual(
                reserve("host-a", "local", "n-1:1", 1, state_a, cap=1, config_dir=cfg, now=1001.0),
                (False, "stale_fence"),
            )

            # Terminal receipt in ledger with STALE fence=1 must NOT free the fence=2 slot.
            ledger_a.append(
                _terminal_receipt(
                    node="n-1",
                    task_id="task-1",
                    attempt=1,
                    fence=1,
                    dispatch_id="ctx_f2",
                    ts=1002.0,
                )
            )
            self.assertEqual(counts("host-a", config_dir=cfg), {"host-a": {"local": 1}})
            self.assertEqual(
                reserve("host-a", "local", "n-2:1", 1, state_a, cap=1, config_dir=cfg, now=1003.0),
                (False, "pool_cap_reached"),
            )

            # Terminal receipt with MATCHING fence=2 DOES free the slot.
            ledger_a.append(
                _terminal_receipt(
                    node="n-1",
                    task_id="task-1",
                    attempt=1,
                    fence=2,
                    dispatch_id="ctx_f2",
                    ts=1004.0,
                )
            )
            self.assertEqual(counts("host-a", config_dir=cfg), {})
            self.assertEqual(
                reserve("host-a", "local", "n-2:1", 1, state_a, cap=1, config_dir=cfg, now=1005.0),
                (True, None),
            )

    def test_stale_heartbeat_never_frees_slot(self) -> None:
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            state_a = root / "state-a"
            ledger_a = Ledger(str(state_a))

            ok, reason = reserve(
                "host-a",
                "local",
                "tok-hb",
                1,
                state_a,
                cap=1,
                config_dir=cfg,
                now=1000.0,
                heartbeat_at=1000.0,
                node_id="n-hb",
                attempt_id=1,
            )
            self.assertEqual((ok, reason), (True, None))

            # Expired claim lease + ancient heartbeat in ledger.
            ledger_a.append({
                "type": "claim",
                "node": "n-hb",
                "graph": "task-hb",
                "attempt": 1,
                "fence": 1,
                "status": "heartbeat",
                "lease_until": 1060.0,
                "timestamp": 1005.0,
            })

            # Heartbeat with stale/mismatched fence is ignored; matching fence updates timestamp.
            self.assertEqual(heartbeat("tok-hb", 2, config_dir=cfg, now=1010.0), (False, "fence_mismatch"))
            self.assertEqual(heartbeat("tok-hb", 1, config_dir=cfg, now=1010.0), (True, None))

            # Advance time by 30 days: slot MUST remain held.
            far_future = 1000.0 + 30 * 86400.0
            self.assertEqual(counts("host-a", config_dir=cfg, now=far_future), {"host-a": {"local": 1}})
            self.assertEqual(
                reserve("host-a", "local", "tok-next", 1, state_a, cap=1, config_dir=cfg, now=far_future),
                (False, "pool_cap_reached"),
            )

            # Only explicit matching-fence release frees it.
            self.assertEqual(release("tok-hb", 1, config_dir=cfg, now=far_future), (True, None))
            self.assertEqual(counts("host-a", config_dir=cfg, now=far_future), {})


class TestHostReservationsFailClosed(unittest.TestCase):
    """Fail closed on unreadable/corrupt registry, symlink, corrupt ledger, missing cap, and lock timeout."""

    def test_fail_closed_on_corrupt_empty_and_symlink_registry(self) -> None:
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            state_a = root / "state-a"
            state_a.mkdir()
            rpath = registry_path(cfg)

            for label, content in (
                ("corrupt_json", "{not-valid-json"),
                ("empty_file", ""),
                ("wrong_version", json.dumps({"version": 99, "entries": {}, "state_dirs": []})),
                ("non_object", json.dumps([1, 2, 3])),
                ("bad_entry_fence", json.dumps({
                    "version": 1,
                    "entries": {
                        "tok-1": {
                            "host": "local",
                            "pool": "local",
                            "attempt_token": "tok-1",
                            "fence": True,
                            "state_dir": str(state_a),
                            "state": "reserved",
                            "reserved_at": 1000.0,
                            "heartbeat_at": 1000.0,
                        }
                    },
                    "state_dirs": [],
                })),
            ):
                with self.subTest(label=label):
                    rpath.write_text(content, encoding="utf-8")
                    self.assertEqual(
                        reserve("local", "local", "tok-new", 1, state_a, cap=2, config_dir=cfg),
                        (False, "registry_unreadable"),
                    )
                    self.assertEqual(release("tok-new", 1, config_dir=cfg), (False, "registry_unreadable"))
                    with self.assertRaises(HostReservationError) as ctx:
                        counts(config_dir=cfg)
                    self.assertEqual(ctx.exception.code, "registry_unreadable")

            # Symlink registry file must fail closed.
            rpath.unlink()
            decoy = root / "decoy.json"
            decoy.write_text(json.dumps({"version": 1, "entries": {}, "state_dirs": []}), encoding="utf-8")
            os.symlink(str(decoy), str(rpath))
            self.assertEqual(
                reserve("local", "local", "tok-sym", 1, state_a, cap=2, config_dir=cfg),
                (False, "registry_unreadable"),
            )
            with self.assertRaises(HostReservationError) as ctx_sym:
                counts(config_dir=cfg)
            self.assertEqual(ctx_sym.exception.code, "registry_unreadable")

            # Unreadable directory in place of registry file fails closed even when running as root.
            rpath.unlink()
            rpath.mkdir()
            self.assertEqual(
                reserve("local", "local", "tok-dir", 1, state_a, cap=2, config_dir=cfg),
                (False, "registry_unreadable"),
            )
            with self.assertRaises(HostReservationError) as ctx_dir:
                counts(config_dir=cfg)
            self.assertEqual(ctx_dir.exception.code, "registry_unreadable")

    def test_fail_closed_on_lock_timeout(self) -> None:
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            state_a = root / "state-a"
            state_a.mkdir()
            lpath = lock_path(cfg)

            ctx = multiprocessing.get_context("spawn")
            ready_q: Any = ctx.Queue()
            release_q: Any = ctx.Queue()
            holder = ctx.Process(target=_mp_hold_lock_worker, args=(str(lpath), ready_q, release_q))
            holder.start()
            try:
                self.assertEqual(ready_q.get(timeout=5.0), "locked")
                self.assertEqual(
                    reserve("local", "local", "tok-timeout", 1, state_a, cap=2, config_dir=cfg, lock_timeout_s=0.05),
                    (False, "reservation_lock_timeout"),
                )
                self.assertEqual(
                    release("tok-timeout", 1, config_dir=cfg, lock_timeout_s=0.05),
                    (False, "reservation_lock_timeout"),
                )
                with self.assertRaises(HostReservationError) as err_ctx:
                    counts(config_dir=cfg, lock_timeout_s=0.05)
                self.assertEqual(err_ctx.exception.code, "reservation_lock_timeout")
            finally:
                release_q.put("go")
                holder.join(timeout=5.0)
                if holder.is_alive():
                    holder.terminate()

            # Once lock is released, reserve succeeds normally.
            self.assertEqual(
                reserve("local", "local", "tok-after", 1, state_a, cap=2, config_dir=cfg, lock_timeout_s=1.0),
                (True, None),
            )

    def test_fail_closed_on_corrupt_ledger_and_unknown_pool_cap(self) -> None:
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            state_a = root / "state-a"
            state_a.mkdir()
            (state_a / "ledger.jsonl").write_text("{corrupt-line\n", encoding="utf-8")

            # Corrupt ledger fails closed.
            self.assertEqual(
                reserve("local", "local", "tok-bad-ledger", 1, state_a, cap=2, config_dir=cfg),
                (False, "ledger_unreadable"),
            )

            # Clean ledger but missing limits.json (when cap is omitted) fails closed.
            (state_a / "ledger.jsonl").unlink()
            self.assertEqual(
                reserve("local", "local", "tok-no-limits", 1, state_a, config_dir=cfg),
                (False, "limits_unreadable"),
            )

            # Valid limits.json without cap for custom pool fails closed.
            (cfg / "limits.json").write_text(
                json.dumps({"freshness_s": 600, "local_workers": [1, 2]}),
                encoding="utf-8",
            )
            self.assertEqual(
                reserve("host-a", "unconfigured-pool", "tok-no-cap", 1, state_a, config_dir=cfg),
                (False, "pool_cap_unknown"),
            )

            # Verify registry file permissions are 0o600 when created.
            self.assertEqual(
                reserve("local", "local", "tok-ok", 1, state_a, config_dir=cfg),
                (True, None),
            )
            mode = stat.S_IMODE(os.stat(registry_path(cfg)).st_mode)
            self.assertEqual(mode, 0o600)


class TestLocalOnlySaturationCount(unittest.TestCase):
    """exec_local_support.check_local_saturation counts only local attempts, once per attempt."""

    def test_remote_unsettled_submits_do_not_saturate_local(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            lim = h.config_dir / "limits.json"
            lim.write_text(
                json.dumps({
                    "freshness_s": 600,
                    "local_workers": {"value": [1, 2]},
                    "external_procs": 12,
                }),
                encoding="utf-8",
            )
            # Append multiple unsettled remote submits across cloud, vm, and remote placements
            # (with and without explicit lane / route events), plus a remote unknown_submitted.
            h.ledger.append_many([
                {"type": "route", "node": "n-rem-1", "placement": "remote-a", "lane": "codex-remote", "fence": 1, "timestamp": 1700000000.0},
                _submit_event(node="n-rem-1", task_id="task-r1", placement="remote-a", lane="codex-remote", dispatch_id="ctx_r1"),
                _submit_event(node="n-cld-1", task_id="task-r2", placement="agy_cloud", lane="agy-cloud", dispatch_id="ctx_r2"),
                _submit_event(node="n-vm-1", task_id="task-r3", placement="vm_pro", lane="grok-vm", dispatch_id="ctx_r3"),
                _submit_event(node="n-rem-2", task_id="task-r4", placement="remote-b", lane=None, dispatch_id="ctx_r4"),
                {
                    "type": "unknown_submitted",
                    "node": "n-rem-1",
                    "graph": "task-r1",
                    "feature": "task-r1",
                    "placement": "remote-a",
                    "lane": "codex-remote",
                    "attempt": 1,
                    "fence": 1,
                    "state": "unknown_submitted",
                    "status": "needs_you",
                    "reason": "timeout",
                    "timestamp": 1700000005.0,
                },
            ])
            self.assertEqual(_count_local_submitted_unsettled(h.ledger), 0)
            runner = _make_fake_runner(h, local_active_workers=0, external_procs=0)
            sat = check_local_saturation(
                runner,
                limits_path=lim,
                readings_map_path=h.config_dir / "readings-map.json",
                ledger=h.ledger,
            )
            self.assertTrue(sat["ok"], sat)
            self.assertFalse(sat["saturated"])
            self.assertIsNone(sat["reason"])

            # Adding ONE unsettled local submit reaches local_workers_soft=1 and saturates local.
            h.ledger.append(
                _submit_event(node="n-loc-1", task_id="task-l1", placement=LANE_IMPLEMENT, dispatch_id="ctx_l1")
            )
            self.assertEqual(_count_local_submitted_unsettled(h.ledger), 1)
            sat_hit = check_local_saturation(
                runner,
                limits_path=lim,
                readings_map_path=h.config_dir / "readings-map.json",
                ledger=h.ledger,
            )
            self.assertFalse(sat_hit["ok"])
            self.assertEqual(sat_hit["reason"], "ledger_submitted_saturated")

    def test_submit_plus_unknown_counted_once(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            lim = h.config_dir / "limits.json"
            lim.write_text(
                json.dumps({
                    "freshness_s": 600,
                    "local_workers": {"value": [2, 3]},
                    "external_procs": 12,
                }),
                encoding="utf-8",
            )
            # Single local attempt that has submit + unknown_submitted + unknown receipt + dispatch_unknown.
            h.ledger.append_many([
                _submit_event(node="n-u1", task_id="task-u1", attempt=1, fence=1, placement=LANE_IMPLEMENT, dispatch_id="ctx_u1"),
                {
                    "type": "unknown_submitted",
                    "node": "n-u1",
                    "graph": "task-u1",
                    "feature": "task-u1",
                    "node_type": "implement",
                    "placement": LANE_IMPLEMENT,
                    "agent": "codex",
                    "model": "gpt-5.4",
                    "effort": "high",
                    "account": "acct-a1",
                    "family": "openai",
                    "attempt": 1,
                    "fence": 1,
                    "sample_ref": "ctx_u1",
                    "state": "unknown_submitted",
                    "status": "needs_you",
                    "reason": "timeout",
                    "timestamp": 1700000001.0,
                },
                {
                    "type": "receipt",
                    "node": "n-u1",
                    "graph": "task-u1",
                    "feature": "task-u1",
                    "node_type": "implement",
                    "placement": LANE_IMPLEMENT,
                    "agent": "codex",
                    "model": "gpt-5.4",
                    "effort": "high",
                    "account": "acct-a1",
                    "family": "openai",
                    "attempt": 1,
                    "fence": 1,
                    "sample_ref": "ctx_u1",
                    "state": "unknown",
                    "status": "unknown",
                    "timestamp": 1700000002.0,
                },
                {
                    "type": "dispatch_unknown",
                    "node": "n-u1",
                    "lane": LANE_IMPLEMENT,
                    "reason": "timeout",
                    "attempt": 1,
                    "fence": 1,
                    "status": "submission_unknown",
                    "timestamp": 1700000003.0,
                },
            ])
            self.assertEqual(_count_local_submitted_unsettled(h.ledger), 1)

            runner = _make_fake_runner(h, local_active_workers=0, external_procs=0)
            sat_one = check_local_saturation(
                runner,
                limits_path=lim,
                readings_map_path=h.config_dir / "readings-map.json",
                ledger=h.ledger,
            )
            # With soft cap 2, 1 attempt (submit + unknown) must NOT saturate local.
            self.assertTrue(sat_one["ok"], sat_one)

            # A second local attempt with submit + unknown receipt brings distinct count to 2 -> saturated.
            h.ledger.append_many([
                _submit_event(node="n-u2", task_id="task-u2", attempt=1, fence=1, placement=LANE_IMPLEMENT, dispatch_id="ctx_u2"),
                {
                    "type": "receipt",
                    "node": "n-u2",
                    "graph": "task-u2",
                    "feature": "task-u2",
                    "node_type": "implement",
                    "placement": LANE_IMPLEMENT,
                    "agent": "codex",
                    "model": "gpt-5.4",
                    "effort": "high",
                    "account": "acct-a1",
                    "family": "openai",
                    "attempt": 1,
                    "fence": 1,
                    "sample_ref": "ctx_u2",
                    "state": "unknown_submitted",
                    "status": "unknown",
                    "timestamp": 1700000004.0,
                },
            ])
            self.assertEqual(_count_local_submitted_unsettled(h.ledger), 2)
            sat_two = check_local_saturation(
                runner,
                limits_path=lim,
                readings_map_path=h.config_dir / "readings-map.json",
                ledger=h.ledger,
            )
            self.assertFalse(sat_two["ok"])
            self.assertEqual(sat_two["reason"], "ledger_submitted_saturated")


if __name__ == "__main__":
    unittest.main()
