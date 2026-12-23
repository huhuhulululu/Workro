"""Unit, concurrency, and negative tests for workro.host_reservations and local-only saturation."""

from __future__ import annotations

import fcntl
import json
import multiprocessing
import os
from pathlib import Path
import stat
import subprocess
import threading
import unittest
from unittest.mock import patch
from typing import Any, Dict, List, Optional, Tuple

from tests import config_test_dir
from tests._helpers_accept_exec import (
    _FakeEnv,
    _make_fake_runner,
    _make_valid_dispatch,
    run_exec,
    write_limits,
)
from workro import host_reservations
from workro.exec_local import (
    LANE_IMPLEMENT,
    check_local_saturation,
    execute_local,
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


def _mp_reserve_then_crash_worker(args: Tuple[str, str, str, str, int, int, str, bool | str]) -> None:
    cfg_dir, host, pool, token, fence, cap, state_dir, append_submit = args
    ok, reason = reserve(
        host,
        pool,
        token,
        fence,
        state_dir,
        cap=cap,
        config_dir=cfg_dir,
        node_id="n-crash",
        task_id="task-crash",
        attempt_id=1,
        dispatch_id="ctx_crash1" if append_submit is True else None,
    )
    if not ok:
        os._exit(2)
    if append_submit == "claim":
        Ledger(state_dir).append({
            "type": "claim", "state": "write_ahead", "status": "write_ahead",
            "node": "n-crash", "graph": "task-crash", "attempt": 1, "fence": fence,
        })
    elif append_submit:
        Ledger(state_dir).append(
            _submit_event(
                node="n-crash",
                task_id="task-crash",
                attempt=1,
                fence=fence,
                dispatch_id="ctx_crash1",
            )
        )
    os._exit(1)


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
            self.assertEqual(counts(config_dir=cfg, now=1001.0), {"local": {"local": 2}})
            self.assertEqual(counts("local", config_dir=cfg, now=1001.0), {"local": {"local": 2}})
            self.assertEqual(counts("host-other", config_dir=cfg, now=1001.0), {})

            # Third attempt from either ledger hits the shared host pool cap of 2.
            ok3, r3 = reserve("local", "local", "tok-a2", 1, state_a, config_dir=cfg, now=1002.0)
            self.assertEqual((ok3, r3), (False, "pool_cap_reached"))
            ok4, r4 = reserve("local", "local", "tok-b2", 1, state_b, config_dir=cfg, now=1003.0)
            self.assertEqual((ok4, r4), (False, "pool_cap_reached"))

            # Idempotent re-reserve for an already-held token with same fence does not double count.
            ok_idem, r_idem = reserve("local", "local", "tok-a1", 1, state_a, config_dir=cfg, now=1004.0)
            self.assertEqual((ok_idem, r_idem), (True, None))
            self.assertEqual(counts("local", config_dir=cfg, now=1004.0), {"local": {"local": 2}})

            # Another pool on the same host has its own independent cap.
            ok_vm, r_vm = reserve("local", "vm", "tok-vm1", 1, state_a, config_dir=cfg, now=1005.0)
            self.assertEqual((ok_vm, r_vm), (True, None))
            self.assertEqual(counts("local", config_dir=cfg, now=1005.0), {"local": {"local": 2, "vm": 1}})

            # Releasing tok-a1 with matching fence frees one local slot for ledger B.
            rel_ok, rel_r = release("tok-a1", 1, config_dir=cfg, now=1005.5)
            self.assertEqual((rel_ok, rel_r), (True, None))
            self.assertEqual(counts("local", config_dir=cfg, now=1005.5), {"local": {"local": 1, "vm": 1}})

            ok5, r5 = reserve("local", "local", "tok-b2", 1, state_b, config_dir=cfg, now=1006.0)
            self.assertEqual((ok5, r5), (True, None))
            self.assertEqual(counts("local", config_dir=cfg, now=1006.0), {"local": {"local": 2, "vm": 1}})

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
            self.assertEqual(counts("local", config_dir=cfg, now=1020.0), {"local": {"local": 2}})

            # Explicit matching-fence release frees even an unknown_submitted attempt; stale fence does not.
            self.assertEqual(release("n-a1:1", 2, config_dir=cfg, now=1021.0), (False, "fence_mismatch"))
            self.assertEqual(counts("local", config_dir=cfg, now=1021.0), {"local": {"local": 2}})
            self.assertEqual(release("n-a1:1", 1, config_dir=cfg, now=1022.0), (True, None))
            self.assertEqual(counts("local", config_dir=cfg, now=1022.0), {"local": {"local": 1}})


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
                self.assertEqual(counts("host-mp", config_dir=cfg), {"host-mp": {"local": cap}})

            succeeded = [r for r in results if r[0]]
            refused = [r for r in results if not r[0]]
            self.assertEqual(len(succeeded), cap, results)
            self.assertEqual(len(refused), n_procs - cap, results)
            self.assertTrue(all(reason == "pool_cap_reached" for _, reason in refused), refused)
            # Once pool workers terminate without submitting, orphaned reserved slots reclaim.
            self.assertEqual(counts("host-mp", config_dir=cfg), {})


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
            self.assertEqual(release("n-1:1", 1, config_dir=cfg, now=1000.5), (False, "stale_fence"))
            self.assertEqual(counts("host-a", config_dir=cfg, now=1000.5), {"host-a": {"local": 1}})

            # Higher mismatched fence (3 != 2) release is also ignored.
            self.assertEqual(release("n-1:1", 3, config_dir=cfg, now=1000.8), (False, "fence_mismatch"))
            self.assertEqual(counts("host-a", config_dir=cfg, now=1000.8), {"host-a": {"local": 1}})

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
            self.assertEqual(counts("host-a", config_dir=cfg, now=1002.5), {"host-a": {"local": 1}})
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
            self.assertEqual(counts("host-a", config_dir=cfg, now=1004.5), {})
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

            # Submitted live worker + expired claim lease + ancient heartbeat in ledger.
            ledger_a.append_many([
                _submit_event(node="n-hb", task_id="task-hb", attempt=1, fence=1, dispatch_id="ctx_hb1", ts=1001.0),
                {
                    "type": "claim",
                    "node": "n-hb",
                    "graph": "task-hb",
                    "attempt": 1,
                    "fence": 1,
                    "status": "heartbeat",
                    "lease_until": 1060.0,
                    "timestamp": 1005.0,
                },
            ])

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


class TestReviewRound1Regressions(unittest.TestCase):
    """Regression tests for PR #151 review round-1 findings 1-5."""

    def test_execute_local_acquires_host_reservation_across_state_dirs_and_releases_on_failure(self) -> None:
        # Finding 1: two dispatches from separate state dirs must share host cap 1,
        # and pre-submit launch failure must release the reservation.
        with config_test_dir() as td:
            root = Path(td)
            h_a = _FakeEnv(root / "env-a")
            state_b = root / "state-b"
            state_b.mkdir()
            ledger_b = Ledger(str(state_b))
            write_limits(h_a.config_dir, local_workers=[1, 1], external_procs=12)

            runner_a = _make_fake_runner(h_a, local_active_workers=0, external_procs=0)
            res_a = run_exec(
                h_a,
                runner_a,
                node_id="n-a1",
                task_id="task-a",
                fence=1,
                now=1700000000.0,
            )
            self.assertEqual(res_a.status, "submitted", res_a)
            self.assertTrue(res_a.slot_kept)

            # Second dispatch uses a separate state_dir and ledger, but the same config_dir (host cap=1).
            runner_b = _make_fake_runner(h_a, local_active_workers=0, external_procs=0)
            res_b = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, node_id="n-b1", task_id="task-b", fence=1),
                ledger=ledger_b,
                runner=runner_b,
                config_dir=h_a.config_dir,
                state_dir=str(state_b),
                now=1700000001.0,
            )
            self.assertEqual(res_b.status, "backpressure", res_b)
            self.assertIs(res_b.submitted, False)
            self.assertFalse(res_b.slot_kept)
            self.assertEqual(res_b.reason, "pool_cap_reached")
            self.assertFalse(any("worker-start" in c["argv"] for c in runner_b.calls))

        # Pre-submit failure after acquiring reservation must release the slot immediately.
        with config_test_dir() as td:
            root = Path(td)
            h_fail = _FakeEnv(root / "env-fail")
            state_next = root / "state-next"
            state_next.mkdir()
            ledger_next = Ledger(str(state_next))
            write_limits(h_fail.config_dir, local_workers=[1, 1], external_procs=12)

            runner_fail = _make_fake_runner(h_fail, local_active_workers=0, external_procs=0, probe_help_rc=1)
            res_fail = run_exec(
                h_fail,
                runner_fail,
                node_id="n-fail",
                task_id="task-fail",
                fence=1,
                now=1700000010.0,
            )
            self.assertEqual(res_fail.status, "before_submit_point", res_fail)
            self.assertFalse(res_fail.slot_kept)
            self.assertEqual(counts("local", config_dir=h_fail.config_dir, now=1700000010.0), {})

            runner_ok = _make_fake_runner(h_fail, local_active_workers=0, external_procs=0)
            res_ok = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, node_id="n-next", task_id="task-next", fence=1),
                ledger=ledger_next,
                runner=runner_ok,
                config_dir=h_fail.config_dir,
                state_dir=str(state_next),
                now=1700000011.0,
            )
            self.assertEqual(res_ok.status, "submitted", res_ok)

    def test_orphaned_reserved_entry_reclaims_on_dead_pid_or_lease_expiry(self) -> None:
        # Finding 2: caller dying after reserve persisted (before launch/ledger event)
        # must not block a cap-1 pool forever; dead PID or lease deadline reclaims orphans,
        # while a submitted live entry stays occupied after caller exits.
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            state_a = root / "state-a"
            state_b = root / "state-b"
            state_a.mkdir()
            state_b.mkdir()

            ctx = multiprocessing.get_context("spawn")
            crash_proc = ctx.Process(
                target=_mp_reserve_then_crash_worker,
                args=((str(cfg), "local", "local", "tok-orphan-pid", 1, 1, str(state_a), False),),
            )
            crash_proc.start()
            crash_proc.join(timeout=10.0)
            self.assertFalse(crash_proc.is_alive())
            self.assertEqual(crash_proc.exitcode, 1)

            # Dead caller with no ledger event must be reclaimed immediately.
            self.assertEqual(counts("local", config_dir=cfg), {})
            self.assertEqual(
                reserve("local", "local", "tok-after-crash", 1, state_b, cap=1, config_dir=cfg, now=1000.0, reserve_ttl_s=30.0),
                (True, None),
            )
            self.assertEqual(counts("local", config_dir=cfg, now=1010.0), {"local": {"local": 1}})
            self.assertEqual(
                reserve("local", "local", "tok-blocked", 1, state_a, cap=1, config_dir=cfg, now=1010.0),
                (False, "pool_cap_reached"),
            )

            # Once pre-submit lease expires with no ledger submit, orphan reclaims even if caller PID is alive.
            self.assertEqual(counts("local", config_dir=cfg, now=1031.0), {})
            self.assertEqual(
                reserve("local", "local", "tok-after-expiry", 1, state_a, cap=1, config_dir=cfg, now=1031.0),
                (True, None),
            )
            self.assertEqual(release("tok-after-expiry", 1, config_dir=cfg, now=1031.0), (True, None))

            # Contrast: if caller submitted to ledger before exiting, slot stays occupied (never reclaimed by PID/TTL).
            live_proc = ctx.Process(
                target=_mp_reserve_then_crash_worker,
                args=((str(cfg), "local", "local", "tok-live-after-exit", 1, 1, str(state_a), True),),
            )
            live_proc.start()
            live_proc.join(timeout=10.0)
            self.assertFalse(live_proc.is_alive())
            self.assertEqual(live_proc.exitcode, 1)
            far_future = 1700000000.0 + 30 * 86400.0
            self.assertEqual(counts("local", config_dir=cfg, now=far_future), {"local": {"local": 1}})

    def test_rereserve_same_token_higher_fence_does_not_free_live_older_submit(self) -> None:
        # Finding 3: re-reserving the same token at fence 2 while fence 1 is still live
        # must not subtract fence-1's slot or overwrite it and push count above cap.
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            state_a = root / "state-a"
            ledger_a = Ledger(str(state_a))

            self.assertEqual(
                reserve(
                    "local", "local", "n-f:1", 1, state_a,
                    cap=1, config_dir=cfg, now=1000.0,
                    node_id="n-f", task_id="task-f", attempt_id=1, dispatch_id="ctx_f1",
                ),
                (True, None),
            )
            ledger_a.append(
                _submit_event(node="n-f", task_id="task-f", attempt=1, fence=1, dispatch_id="ctx_f1", ts=1001.0)
            )
            self.assertEqual(counts("local", config_dir=cfg, now=1002.0), {"local": {"local": 1}})

            # Re-reserving same token at fence=2 while fence=1 submit is still live MUST fail at cap=1.
            ok2, reason2 = reserve(
                "local", "local", "n-f:1", 2, state_a,
                cap=1, config_dir=cfg, now=1005.0,
                node_id="n-f", task_id="task-f", attempt_id=1,
            )
            self.assertEqual((ok2, reason2), (False, "pool_cap_reached"))
            self.assertEqual(counts("local", config_dir=cfg, now=1005.0), {"local": {"local": 1}})

            # Even at cap=2, fence change must not overwrite the live fence-1 entry.
            ok2_cap2, reason2_cap2 = reserve(
                "local", "local", "n-f:1", 2, state_a,
                cap=2, config_dir=cfg, now=1006.0,
                node_id="n-f", task_id="task-f", attempt_id=1,
            )
            self.assertEqual((ok2_cap2, reason2_cap2), (False, "attempt_token_conflict"))
            self.assertEqual(counts("local", config_dir=cfg, now=1006.0), {"local": {"local": 1}})

            # Once fence-1 settles with a matching terminal receipt, fence-2 reservation succeeds.
            ledger_a.append(
                _terminal_receipt(node="n-f", task_id="task-f", attempt=1, fence=1, dispatch_id="ctx_f1", ts=1007.0)
            )
            self.assertEqual(
                reserve(
                    "local", "local", "n-f:1", 2, state_a,
                    cap=1, config_dir=cfg, now=1008.0,
                    node_id="n-f", task_id="task-f", attempt_id=1,
                ),
                (True, None),
            )
            self.assertEqual(counts("local", config_dir=cfg, now=1008.0), {"local": {"local": 1}})

    def test_terminal_receipt_settles_unknown_submitted_slot(self) -> None:
        # Finding 4: after submit timeout recorded unknown_submitted, a later completed
        # receipt for the same attempt/dispatch/fence must settle the slot.
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            state_a = root / "state-a"
            state_b = root / "state-b"
            ledger_a = Ledger(str(state_a))
            state_b.mkdir()

            self.assertEqual(
                reserve(
                    "local", "local", "n-unk:1", 1, state_a,
                    cap=1, config_dir=cfg, now=1000.0,
                    node_id="n-unk", task_id="task-unk", attempt_id=1, dispatch_id="ctx_unk1",
                ),
                (True, None),
            )
            ledger_a.append_many([
                _submit_event(node="n-unk", task_id="task-unk", attempt=1, fence=1, dispatch_id="ctx_unk1", ts=1001.0),
                {
                    "type": "unknown_submitted",
                    "node": "n-unk",
                    "graph": "task-unk",
                    "feature": "task-unk",
                    "node_type": "implement",
                    "placement": LANE_IMPLEMENT,
                    "agent": "codex",
                    "model": "gpt-5.4",
                    "effort": "high",
                    "account": "acct-a1",
                    "family": "openai",
                    "attempt": 1,
                    "fence": 1,
                    "sample_ref": "ctx_unk1",
                    "state": "unknown_submitted",
                    "status": "needs_you",
                    "reason": "worker_start_timeout",
                    "timestamp": 1002.0,
                },
            ])
            self.assertEqual(counts("local", config_dir=cfg, now=1005.0), {"local": {"local": 1}})

            # Mismatched fence or dispatch_id receipt must NOT settle the unknown slot.
            ledger_a.append(
                _terminal_receipt(node="n-unk", task_id="task-unk", attempt=1, fence=2, dispatch_id="ctx_unk1", ts=1006.0)
            )
            ledger_a.append(
                _terminal_receipt(node="n-unk", task_id="task-unk", attempt=1, fence=1, dispatch_id="ctx_other", ts=1007.0)
            )
            self.assertEqual(counts("local", config_dir=cfg, now=1008.0), {"local": {"local": 1}})

            # Matching attempt/dispatch/fence completed receipt MUST settle the unknown slot.
            ledger_a.append(
                _terminal_receipt(node="n-unk", task_id="task-unk", attempt=1, fence=1, dispatch_id="ctx_unk1", ts=1009.0)
            )
            self.assertEqual(counts("local", config_dir=cfg, now=1010.0), {})
            self.assertEqual(_count_local_submitted_unsettled(ledger_a), 0)
            self.assertEqual(
                reserve("local", "local", "n-next:1", 1, state_b, cap=1, config_dir=cfg, now=1010.0),
                (True, None),
            )
            self.assertEqual(release("n-next:1", 1, config_dir=cfg, now=1011.0), (True, None))

            # Submit timeout without dispatch_id recorded yet -> unknown_submitted -> later completed receipt settles.
            self.assertEqual(
                reserve(
                    "local", "local", "n-unk2:1", 1, state_a,
                    cap=1, config_dir=cfg, now=1012.0,
                    node_id="n-unk2", task_id="task-unk2", attempt_id=1,
                ),
                (True, None),
            )
            ledger_a.append_many([
                _submit_event(node="n-unk2", task_id="task-unk2", attempt=1, fence=1, dispatch_id=None, ts=1013.0),
                {
                    "type": "unknown_submitted",
                    "node": "n-unk2",
                    "graph": "task-unk2",
                    "feature": "task-unk2",
                    "node_type": "implement",
                    "placement": LANE_IMPLEMENT,
                    "agent": "codex",
                    "model": "gpt-5.4",
                    "effort": "high",
                    "account": "acct-a1",
                    "family": "openai",
                    "attempt": 1,
                    "fence": 1,
                    "state": "unknown_submitted",
                    "status": "needs_you",
                    "reason": "worker_start_timeout",
                    "timestamp": 1014.0,
                },
            ])
            self.assertEqual(counts("local", config_dir=cfg, now=1015.0), {"local": {"local": 1}})
            ledger_a.append(
                _terminal_receipt(node="n-unk2", task_id="task-unk2", attempt=1, fence=1, dispatch_id="ctx_late2", ts=1016.0)
            )
            self.assertEqual(counts("local", config_dir=cfg, now=1017.0), {})
            self.assertEqual(_count_local_submitted_unsettled(ledger_a), 0)

    def test_routing_no_eligible_review_lane_marker_not_counted_as_active_local(self) -> None:
        # Finding 5: routing marker unknown_submitted with reason
        # "needs_human: no_eligible_review_lane" has no submitted worker and must not count.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            lim = h.config_dir / "limits.json"
            lim.write_text(
                json.dumps({
                    "freshness_s": 600,
                    "local_workers": {"value": [1, 1]},
                    "external_procs": 12,
                }),
                encoding="utf-8",
            )
            h.ledger.append({
                "type": "unknown_submitted",
                "node": "rev-1",
                "node_type": "review",
                "state": "unknown_submitted",
                "status": "needs_you",
                "reason": "needs_human: no_eligible_review_lane",
                "attempt": 2,
                "fence": 2,
                "timestamp": 1700000010.0,
            })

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

            # Host reservation reconciliation must also not count the routing marker as an occupied slot.
            self.assertEqual(
                reserve("local", "local", "tok-after-marker", 1, h.state_dir, cap=1, config_dir=h.config_dir, now=1700000020.0),
                (True, None),
            )
            self.assertEqual(counts("local", config_dir=h.config_dir, now=1700000020.0), {"local": {"local": 1}})


if __name__ == "__main__":
    unittest.main()


class TestReviewRound2Regressions(unittest.TestCase):
    def test_same_fence_fallback_ignores_historical_lane_failure(self) -> None:
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            ledger = Ledger(str(root / "state"))
            ledger.append({
                "type": "dispatch_failed", "status": "pre_submit_failure", "node": "review",
                "attempt": 1, "fence": 1, "lane": "local_audit", "reason": "worker_start_preflight_rejected", "timestamp": 1000.0,
            })
            self.assertEqual(reserve(
                "local", "local", "fallback", 1, ledger.state_dir, cap=1, config_dir=cfg,
                node_id="review", attempt_id=1, now=1000.0,
            ), (True, None))
            other = Ledger(str(root / "other"))
            self.assertEqual(reserve(
                "local", "local", "other", 1, other.state_dir, cap=1, config_dir=cfg,
                now=1001.0,
            ), (False, "pool_cap_reached"))

    def test_crash_after_write_ahead_claim_reclaims_slot(self) -> None:
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            ledger = Ledger(str(root / "state"))
            proc = multiprocessing.get_context("spawn").Process(
                target=_mp_reserve_then_crash_worker,
                args=((str(cfg), "local", "local", "claim-only", 1, 1, ledger.state_dir, "claim"),),
            )
            proc.start()
            proc.join(timeout=10.0)
            if proc.is_alive():
                proc.kill()
                proc.join()
            self.assertEqual(proc.exitcode, 1)
            self.assertEqual([ev["type"] for ev in ledger.read_events()], ["claim"])
            other = Ledger(str(root / "other"))
            self.assertEqual(reserve(
                "local", "local", "other", 1, other.state_dir, cap=1, config_dir=cfg,
            ), (True, None))

    def test_terminal_metadata_persisted_and_closed_before_releasing_fence(self) -> None:
        import subprocess
        from workro import exec_local_support

        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            state = root / "state"
            state.mkdir()

            # 1. Persist terminal_handle, host, deadline_utc, and pgid in host-reservations.json.
            my_pgid = os.getpgrp()
            ok, err = exec_local_support.reserve_slot(
                "remote-box", "cloud", "tok-term-1", 1, state, cap=1, config_dir=cfg,
                node_id="n-term-1", task_id="t-term-1", attempt_id=1, dispatch_id="term_abc123",
                terminal_handle="term_abc123", deadline_utc="2026-12-13T12:00:00Z", pgid=my_pgid,
                now=1700000000.0,
            )
            self.assertEqual((ok, err), (True, None))
            reg_doc = json.loads(registry_path(cfg).read_text(encoding="utf-8"))
            ent = reg_doc["entries"]["tok-term-1"]
            self.assertEqual(ent["terminal_handle"], "term_abc123")
            self.assertEqual(ent["host"], "remote-box")
            self.assertEqual(ent["deadline_utc"], "2026-12-13T12:00:00Z")
            self.assertEqual(ent["pgid"], my_pgid)

            # 2. Past deadline_utc: if orca terminal close fails, fence is NOT released.
            past_deadline = 1797163205.0  # 2026-12-13T12:00:05Z
            seen_argvs: List[List[str]] = []

            def fail_close_runner(argv, **kw):
                seen_argvs.append(list(argv))
                # Entry must STILL exist in registry when close is attempted.
                cur = json.loads(registry_path(cfg).read_text(encoding="utf-8"))
                self.assertIn("tok-term-1", cur["entries"])
                return 1, "", "close failed"

            rep_fail = exec_local_support.reap_expired_reservations(
                config_dir=cfg, now=past_deadline, runner=fail_close_runner,
            )
            self.assertEqual(len(rep_fail["close_failed"]), 1)
            self.assertEqual(rep_fail["closed"], [])
            self.assertTrue(any("orca terminal close" in " ".join(a) and "term_abc123" in " ".join(a) for a in seen_argvs))
            self.assertEqual(
                reserve("remote-box", "cloud", "tok-other", 1, state, cap=1, config_dir=cfg, now=past_deadline, runner=fail_close_runner),
                (False, "pool_cap_reached"),
            )
            self.assertEqual(
                release("tok-term-1", 1, config_dir=cfg, now=past_deadline, runner=fail_close_runner),
                (False, "terminal_close_failed"),
            )

            # 3. Past deadline_utc: once orca terminal close confirms ptyKilled=True, fence IS released.
            close_order: List[str] = []

            def ok_close_runner(argv, **kw):
                self.assertIn("remote-box", argv)
                self.assertIn("orca terminal close", argv[-1])
                self.assertIn("term_abc123", argv[-1])
                cur = json.loads(registry_path(cfg).read_text(encoding="utf-8"))
                self.assertIn("tok-term-1", cur["entries"])
                close_order.append("closed_while_fenced")
                return 0, json.dumps({"ok": True, "result": {"close": {"handle": "term_abc123", "ptyKilled": True}}}), ""

            rep_ok = exec_local_support.reap_expired_reservations(
                config_dir=cfg, now=past_deadline, runner=ok_close_runner,
            )
            self.assertEqual(close_order, ["closed_while_fenced"])
            self.assertEqual(len(rep_ok["closed"]), 1)
            self.assertEqual(rep_ok["close_failed"], [])
            self.assertEqual(json.loads(registry_path(cfg).read_text(encoding="utf-8"))["entries"], {})
            self.assertEqual(counts("remote-box", config_dir=cfg, now=past_deadline), {})

            # 4. Dead process group (pgid) before deadline_utc with a live ledger submit closes terminal before releasing fence.
            dead_proc = subprocess.Popen(["/bin/sh", "-c", "exit 0"], start_new_session=True)
            dead_pgid = dead_proc.pid
            dead_proc.wait(timeout=5.0)
            state_live = root / "state-live"
            state_live.mkdir()
            ledger = Ledger(str(state_live))
            ok_live, err_live = reserve(
                "local", "local", "tok-dead-pgid", 1, state_live, cap=1, config_dir=cfg,
                node_id="n-dead-1", task_id="t-dead-1", attempt_id=1, dispatch_id="term_dead99",
                terminal_handle="term_dead99", deadline_utc="2099-01-01T00:00:00Z", pgid=dead_pgid,
                now=1700000000.0,
            )
            self.assertEqual((ok_live, err_live), (True, None))
            ledger.append(_submit_event(node="n-dead-1", task_id="t-dead-1", attempt=1, fence=1, dispatch_id="term_dead99"))

            local_argvs: List[List[str]] = []

            def local_close_runner(argv, **kw):
                local_argvs.append(list(argv))
                cur = json.loads(registry_path(cfg).read_text(encoding="utf-8"))
                self.assertIn("tok-dead-pgid", cur["entries"])
                return 0, json.dumps({"ok": True, "result": {"close": {"handle": "term_dead99", "ptyKilled": True}}}), ""

            self.assertEqual(counts("local", config_dir=cfg, now=1700000010.0, runner=local_close_runner), {})
            self.assertEqual(local_argvs, [["orca", "terminal", "close", "--terminal", "term_dead99", "--tab", "--json", "--environment", "local"]])
            self.assertEqual(
                reserve("local", "local", "tok-next-slot", 1, state_live, cap=1, config_dir=cfg, now=1700000011.0),
                (True, None),
            )

    def test_execute_local_persists_terminal_reservation_and_closes_before_releasing_fence(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            write_limits(h.config_dir, local_workers=[1, 1], external_procs=12)
            base_runner = _make_fake_runner(h, local_active_workers=0, external_procs=0)

            t0 = 1700000000.0
            res1 = run_exec(
                h, base_runner, LANE_IMPLEMENT,
                node_id="n-term-1", task_id="task-term-1", attempt_id=1, fence=1,
                now=t0, timeout_s=60.0,
            )
            self.assertEqual(res1.status, "submitted", res1)
            self.assertIsNotNone(res1.dispatch_id)
            did1 = res1.dispatch_id
            assert did1 is not None

            reg_doc = json.loads(registry_path(h.config_dir).read_text(encoding="utf-8"))
            self.assertEqual(len(reg_doc["entries"]), 1)
            tok1, ent1 = next(iter(reg_doc["entries"].items()))
            self.assertEqual(ent1["host"], "local")
            terminal = "term_synth_0001"
            self.assertNotEqual(terminal, did1)
            self.assertEqual(ent1["terminal_handle"], terminal)
            self.assertNotIn("deadline_utc", ent1)
            self.assertNotIn("pgid", ent1)

            # While bound worker is alive, even far past the start limit, execute_local keeps the seat and closes nothing.
            t_later = t0 + 75.0
            alive_close_calls: List[List[str]] = []

            def alive_runner(argv, **kw):
                if list(argv[:3]) == ["orca", "orchestration", "worker-show"]:
                    return 0, json.dumps({"ok": True, "result": {
                        "dispatchId": did1, "terminal": terminal, "liveness": "live",
                    }}), ""
                if list(argv[:3]) == ["orca", "terminal", "close"]:
                    alive_close_calls.append(list(argv))
                return base_runner(argv, **kw)

            other_ledger = Ledger(str(Path(td) / "state-2"))
            h2_dispatch = _make_valid_dispatch(LANE_IMPLEMENT, node_id="n-term-2", task_id="task-term-2", attempt_id=1, fence=1)
            res_alive = execute_local(
                h2_dispatch, ledger=other_ledger, runner=alive_runner,
                config_dir=h.config_dir, now=t_later, timeout_s=60.0,
            )
            self.assertEqual((res_alive.status, res_alive.reason), ("backpressure", "pool_cap_reached"))
            self.assertEqual(alive_close_calls, [])
            self.assertIn(tok1, json.loads(registry_path(h.config_dir).read_text(encoding="utf-8"))["entries"])

            # Once worker-show reports exited: if orca terminal close fails, execute_local keeps the fence occupied.
            close_calls: List[List[str]] = []

            def failing_close_runner(argv, **kw):
                if list(argv[:3]) == ["orca", "orchestration", "worker-show"]:
                    return 0, json.dumps({"ok": True, "result": {
                        "dispatchId": did1, "terminal": terminal, "liveness": "exited",
                    }}), ""
                if list(argv[:3]) == ["orca", "terminal", "close"]:
                    close_calls.append(list(argv))
                    cur = json.loads(registry_path(h.config_dir).read_text(encoding="utf-8"))
                    self.assertIn(tok1, cur["entries"])
                    return 1, "", "close failed"
                return base_runner(argv, **kw)

            res_blocked = execute_local(
                h2_dispatch, ledger=other_ledger, runner=failing_close_runner,
                config_dir=h.config_dir, now=t_later, timeout_s=60.0,
            )
            self.assertEqual((res_blocked.status, res_blocked.reason), ("backpressure", "pool_cap_reached"))
            self.assertEqual(close_calls, [["orca", "terminal", "close", "--terminal", terminal, "--tab", "--json", "--environment", "local"]])
            self.assertIn(tok1, json.loads(registry_path(h.config_dir).read_text(encoding="utf-8"))["entries"])

            # Once orca terminal close succeeds for the exited worker, the terminal is closed BEFORE the fence releases and the new dispatch succeeds.
            runner2 = _make_fake_runner(h, local_active_workers=0, external_procs=0)
            close_verified: List[str] = []

            def ok_close_runner(argv, **kw):
                if list(argv[:3]) == ["orca", "orchestration", "worker-show"]:
                    return 0, json.dumps({"ok": True, "result": {
                        "dispatchId": did1, "terminal": terminal, "liveness": "exited",
                    }}), ""
                if list(argv[:3]) == ["orca", "terminal", "close"]:
                    cur = json.loads(registry_path(h.config_dir).read_text(encoding="utf-8"))
                    self.assertIn(tok1, cur["entries"])
                    close_verified.append(argv[argv.index("--terminal") + 1])
                    return 0, json.dumps({"ok": True, "result": {"close": {"handle": terminal, "ptyKilled": True}}}), ""
                return runner2(argv, **kw)

            res2 = execute_local(
                h2_dispatch, ledger=other_ledger, runner=ok_close_runner,
                config_dir=h.config_dir, now=t_later, timeout_s=60.0,
            )
            self.assertEqual(close_verified, [terminal])
            self.assertEqual(res2.status, "submitted", res2)
            self.assertIsNotNone(res2.dispatch_id)
            reg_after = json.loads(registry_path(h.config_dir).read_text(encoding="utf-8"))
            self.assertNotIn(tok1, reg_after["entries"])
            self.assertEqual(len(reg_after["entries"]), 1)
            ent2 = next(iter(reg_after["entries"].values()))
            self.assertEqual(ent2["terminal_handle"], terminal)
            self.assertEqual(ent2["host"], "local")
            self.assertNotIn("deadline_utc", ent2)
            self.assertNotIn("pgid", ent2)

    def test_local_worker_liveness_not_dispatcher_liveness_controls_reaping(self) -> None:
        with config_test_dir() as td:
            harness = _FakeEnv(Path(td))
            write_limits(harness.config_dir, local_workers=[1, 1], external_procs=12)
            base_runner = _make_fake_runner(harness, local_active_workers=0, external_procs=0)
            now = 1700000000.0
            result = run_exec(harness, base_runner, LANE_IMPLEMENT, fence=1, now=now, timeout_s=60.0)
            self.assertEqual(result.status, "submitted")
            registry = registry_path(harness.config_dir)
            token = next(iter(json.loads(registry.read_text())["entries"]))
            terminal = "term_synth_0001"
            close_calls = []
            show_calls = []
            liveness = "live"
            observed_terminal = terminal

            def runner(argv, **kwargs):
                if argv[1:3] == ["orchestration", "worker-show"]:
                    show_calls.append(argv)
                    return 0, json.dumps({"ok": True, "result": {
                        "dispatchId": result.dispatch_id, "terminal": observed_terminal, "liveness": liveness,
                    }})
                if argv[1:3] == ["terminal", "close"]:
                    self.assertIn(token, json.loads(registry.read_text())["entries"])
                    close_calls.append(argv[argv.index("--terminal") + 1])
                    return 0, json.dumps({"ok": True, "result": {"close": {
                        "handle": terminal, "closeMode": "tab", "ptyKilled": False,
                    }}})
                return base_runner(argv, **kwargs)

            with patch.object(host_reservations, "_is_pid_dead", return_value=True):
                self.assertEqual(counts("local", config_dir=harness.config_dir, now=now + 1, runner=runner), {"local": {"local": 1}})
                self.assertEqual(show_calls, [["orca", "orchestration", "worker-show", "--dispatch", result.dispatch_id, "--environment", "local", "--json"]])
                self.assertEqual(close_calls, [])

            liveness = "exited"
            observed_terminal = "term_unrelated"
            self.assertEqual(counts("local", config_dir=harness.config_dir, now=now + 2, runner=runner), {"local": {"local": 1}})
            self.assertEqual(close_calls, [])

            observed_terminal = terminal
            self.assertEqual(counts("local", config_dir=harness.config_dir, now=now + 3, runner=runner), {})
            self.assertEqual(close_calls, [terminal])
            self.assertNotIn(token, json.loads(registry.read_text())["entries"])

    def test_local_timeout_keeps_worker_identity_from_partial_receipt(self) -> None:
        with config_test_dir() as td:
            harness = _FakeEnv(Path(td))
            runner = _make_fake_runner(harness, worker_start_exc=subprocess.TimeoutExpired(
                cmd=["orca"], timeout=60, output=b"dispatchId=ctx_timed_out terminal=term_timed_out\n",
            ))
            result = run_exec(harness, runner, LANE_IMPLEMENT, fence=1, now=1700000000.0, timeout_s=60)
            self.assertEqual((result.status, result.dispatch_id), ("unknown_submitted", "ctx_timed_out"))
            entries = json.loads(registry_path(harness.config_dir).read_text())["entries"]
            entry, = entries.values()
            self.assertEqual(entry["terminal_handle"], "term_timed_out")
            self.assertNotIn("owner_pid", entry)
