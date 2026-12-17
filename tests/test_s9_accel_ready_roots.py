"""Sprint-9 tests for raising dependency-batch concurrency when ready roots exceed active cloud cap."""

from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import copy
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
from types import MappingProxyType
from typing import Any, Dict, List, Optional, Tuple
import unittest
from unittest.mock import Mock, patch

from workro import accel_probe, cli, dispatch, ledger, plan_check


REPO_KEY = "org-x/synth-repo"
TIP_PREFIX = "a" * 39


def _cloud_reading(
    *,
    name: str = "claude_cloud",
    plane: str = "cloud",
    healthy: bool = True,
    zero_host_cpu: Optional[bool] = True,
    quota_remaining_pct: Any = 80,
) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "name": name,
        "plane": plane,
        "healthy": healthy,
    }
    if zero_host_cpu is not None:
        entry["zero_host_cpu"] = zero_host_cpu
    if quota_remaining_pct is not ...:
        entry["quota_remaining_pct"] = quota_remaining_pct
    return entry


class AccelReadyRootsTests(unittest.TestCase):
    """Acceptance tests 1-5 for s9-accel-ready-roots (synthetic fixtures only)."""

    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-s9-accel-roots-")))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.home_dir = self.tmp / "home"
        self.home_dir.mkdir()
        self.repo_dir = self.tmp / "repo"
        self.repo_dir.mkdir()
        self.cfg_dir = self.tmp / "cfg"
        self.cfg_dir.mkdir()
        self.state_dir = self.tmp / "state"
        self.driver = self.tmp / "workro-checkout" / "bin" / "workro-run"
        self.driver.parent.mkdir(parents=True)
        self.driver.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        (self.tmp / "workro-checkout" / "config").mkdir()
        (self.tmp / "task.txt").write_text("Synthetic task body.\n", encoding="utf-8")

        local_exec = {
            "repos": {REPO_KEY: str(self.repo_dir)},
            "repo_selectors": {REPO_KEY: "id:proj_synth_roots"},
            "repo_push_urls": {REPO_KEY: f"file://{self.tmp}/remote.git"},
            "worktree_selectors": {REPO_KEY: "new-top-level"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
        }
        (self.cfg_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")

        self._env_patch = patch.dict(
            os.environ,
            {
                "HOME": str(self.home_dir),
                "WORKRO_CONFIG_DIR": str(self.cfg_dir),
                "WORKRO_STATE_DIR": str(self.state_dir),
            },
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def _write_cloud_env(
        self,
        *,
        safe_cloud_cap: int = 6,
        active_cloud_lane_cap: Optional[int] = None,
        lane_status: str = "live",
        quota_pct: Optional[float] = 80.0,
        write_readings: bool = True,
    ) -> None:
        lanes = {
            "lanes": [
                {
                    "id": "agy-local",
                    "agent": "agy",
                    "account_lane": "agy",
                    "placement": "local",
                    "status": "live",
                },
                {
                    "id": "claude-cloud",
                    "agent": "claude",
                    "account_lane": "claude",
                    "placement": "claude_cloud",
                    "status": lane_status,
                },
            ]
        }
        limits: Dict[str, Any] = {
            "freshness_s": {"value": 600, "source": "synthetic"},
            "local_workers": {"value": [1, 1], "source": "synthetic"},
            "plane_caps": {
                "value": {
                    "cloud": safe_cloud_cap,
                    "remote": 1,
                    "vm": 1,
                    "local": 1,
                },
                "source": "synthetic",
            },
        }
        if active_cloud_lane_cap is not None:
            limits["max_inflight_dispatches_by_lane"] = {"claude-cloud": active_cloud_lane_cap}
        (self.cfg_dir / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
        (self.cfg_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        snap_path = self.state_dir / "readings-snapshot.json"
        if write_readings and quota_pct is not None:
            snap = {
                "capacity_fresh": True,
                "accounts": [
                    {
                        "lane": "claude",
                        "account": "acct-synth-1",
                        "state": "ok",
                        "windows": {"5h": quota_pct, "7d": quota_pct},
                    }
                ],
            }
            snap_path.write_text(json.dumps(snap), encoding="utf-8")
        elif snap_path.exists():
            snap_path.unlink()

    def _write_two_cloud_lane_env(
        self,
        *,
        first_account: Dict[str, Any],
        second_account: Dict[str, Any],
        lane_cap_each: int = 2,
        safe_cloud_cap: int = 6,
    ) -> None:
        lanes = {
            "lanes": [
                {
                    "id": "agy-local",
                    "agent": "agy",
                    "account_lane": "agy",
                    "placement": "local",
                    "status": "live",
                },
                {
                    "id": "claude-cloud-1",
                    "agent": "claude",
                    "account_lane": "claude",
                    "account_ref": "acct-synth-1",
                    "placement": "claude_cloud",
                    "status": "live",
                },
                {
                    "id": "claude-cloud-2",
                    "agent": "claude",
                    "account_lane": "claude",
                    "account_ref": "acct-synth-2",
                    "placement": "claude_cloud",
                    "status": "live",
                },
            ]
        }
        limits: Dict[str, Any] = {
            "freshness_s": {"value": 600, "source": "synthetic"},
            "local_workers": {"value": [1, 1], "source": "synthetic"},
            "plane_caps": {
                "value": {
                    "cloud": safe_cloud_cap,
                    "remote": 1,
                    "vm": 1,
                    "local": 1,
                },
                "source": "synthetic",
            },
            "max_inflight_dispatches_by_lane": {
                "claude-cloud-1": lane_cap_each,
                "claude-cloud-2": lane_cap_each,
            },
        }
        (self.cfg_dir / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
        (self.cfg_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        snap = {
            "capacity_fresh": True,
            "accounts": [first_account, second_account],
        }
        (self.state_dir / "readings-snapshot.json").write_text(json.dumps(snap), encoding="utf-8")

    def _reset_state(self) -> None:
        shutil.rmtree(self.state_dir, ignore_errors=True)

    def _write_spec(
        self,
        task_id: str,
        allowed_file: str,
        *,
        depends_on: Optional[List[Dict[str, Any]]] = None,
        reads: Optional[List[str]] = None,
        owned_interfaces: Optional[List[str]] = None,
        imports: Optional[List[str]] = None,
    ) -> Path:
        spec: Dict[str, Any] = {
            "id": task_id,
            "task_file": "task.txt",
            "allowed_files": [allowed_file],
            "verify": ["true"],
            "title": f"Task {task_id}",
            "risk": "small",
            "depends_on": list(depends_on) if depends_on is not None else [],
        }
        if reads is not None:
            spec["reads"] = reads
        if owned_interfaces is not None:
            spec["owned_interfaces"] = owned_interfaces
        if imports is not None:
            spec["imports"] = imports
        path = self.tmp / f"{task_id}.json"
        path.write_text(json.dumps(spec), encoding="utf-8")
        return path

    def _namespace(self, spec_paths: List[Path], *, run_id: str) -> argparse.Namespace:
        return argparse.Namespace(
            task_spec=[str(p) for p in spec_paths],
            repo=REPO_KEY,
            data_level="normal",
            config_dir=str(self.cfg_dir),
            state_dir=str(self.state_dir),
            risk="small",
            run_id=run_id,
            base_branch="main",
            base_sha="0" * 39 + "1",
            plan_file=None,
            poll_interval=0.01,
            timeout=10.0,
            implement_placement=None,
            no_rework=False,
            scope_check_off=True,
            retry_failed=False,
        )

    def _run_with_controlled_pool(
        self,
        spec_paths: List[Path],
        *,
        active_cap: Optional[int] = None,
        run_id: str,
    ) -> Tuple[bool, List[int], List[int], List[int]]:
        """Run run_task_specs with a deterministic Future pool (no sleeps) and record caps/wave sizes."""
        pool_max_workers: List[int] = []
        drive_caps: List[int] = []
        first_wait_counts: List[int] = []
        pending_futures: List[Future] = []

        class ControlledPool:
            def __init__(self, *, max_workers: int) -> None:
                pool_max_workers.append(max_workers)

            def __enter__(self) -> "ControlledPool":
                return self

            def __exit__(self, *_exc: Any) -> None:
                return None

            def submit(self, fn: Any, *args: Any, **kwargs: Any) -> Future:
                fut: Future = Future()
                fut._work = (fn, args, kwargs)  # type: ignore[attr-defined]
                pending_futures.append(fut)
                return fut

        def controlled_wait(futures: Any, *, return_when: Any) -> Tuple[set, set]:
            self.assertEqual(return_when, FIRST_COMPLETED)
            fut_list = list(futures)
            if not first_wait_counts:
                first_wait_counts.append(len(fut_list))
            chosen = fut_list[0]
            fn, args, kwargs = chosen._work  # type: ignore[attr-defined]
            chosen.set_result(fn(*args, **kwargs))
            return {chosen}, set(fut_list[1:])

        real_drive = plan_check.drive_dependency_batch

        def spy_drive(pool: Any, worker: Any, entries: Any, deps: Any, cap: int, history: Any, batch: str) -> bool:
            drive_caps.append(cap)
            return real_drive(pool, worker, entries, deps, cap, history, batch)

        def fake_run_task(args: Any, _argv: Any, batch: bool = False) -> str:
            self.assertTrue(batch)
            return TIP_PREFIX + "1"

        ns = self._namespace(spec_paths, run_id=run_id)
        batch_cap_patch = (
            patch.object(dispatch, "batch_worker_cap", return_value=active_cap)
            if active_cap is not None
            else patch.object(dispatch, "batch_worker_cap", wraps=dispatch.batch_worker_cap)
        )
        with batch_cap_patch, \
                patch.object(plan_check, "drive_dependency_batch", side_effect=spy_drive), \
                patch.object(plan_check, "wait", side_effect=controlled_wait), \
                redirect_stdout(io.StringIO()):
            ok = plan_check.run_task_specs(
                ns,
                ["--repo", REPO_KEY, "--data-level", "normal"],
                ("normal", "local_only", "phi"),
                self.driver,
                fake_run_task,
                ControlledPool,
                Mock(),
            )
        return ok, pool_max_workers, drive_caps, first_wait_counts

    # --- Acceptance 1 ---

    def test_1_six_ready_roots_healthy_claude_cloud_80pct_raises_cap_to_six_and_starts_six_workers(self) -> None:
        readings = [_cloud_reading(name="claude_cloud", quota_remaining_pct=80)]
        before = copy.deepcopy(readings)

        # Pure function reuses accel_probe by import and does not mutate inputs.
        with patch.object(accel_probe, "probe", wraps=accel_probe.probe) as probe_spy:
            self.assertEqual(plan_check.effective_batch_cap(6, 4, 6, readings), 6)
            self.assertGreaterEqual(probe_spy.call_count, 1)
        self.assertEqual(readings, before)

        # Immutable tuple of MappingProxyType and min(ready_roots, safe_cloud_cap) clamping.
        frozen_readings = (MappingProxyType(readings[0]),)
        self.assertEqual(plan_check.effective_batch_cap(6, 4, 6, frozen_readings), 6)
        self.assertEqual(plan_check.effective_batch_cap(5, 4, 6, frozen_readings), 5)
        self.assertEqual(plan_check.effective_batch_cap(8, 4, 6, frozen_readings), 6)
        # Exact 50% boundary qualifies.
        self.assertEqual(
            plan_check.effective_batch_cap(6, 4, 6, [_cloud_reading(quota_remaining_pct=50)]),
            6,
        )

        # Direct drive_dependency_batch with effective cap starts all 6 workers before the first finishes.
        entries = {
            f"root-{i}": (i, f"root-{i}.json", {"id": f"root-{i}", "depends_on": []})
            for i in range(1, 7)
        }
        deps = {f"root-{i}": () for i in range(1, 7)}
        submitted: Dict[str, Future] = {}
        first_wave_size: List[int] = []
        worker, history = Mock(), Mock()

        def fake_submit(callback: Any, entry: Any, *bases: Any) -> Future:
            self.assertIs(callback, worker)
            self.assertEqual(bases, ())
            fut: Future = Future()
            submitted[entry[2]["id"]] = fut
            return fut

        def finish_one(futures: Any, *, return_when: Any) -> Tuple[set, set]:
            self.assertEqual(return_when, FIRST_COMPLETED)
            if not first_wave_size:
                first_wave_size.append(len(submitted))
                self.assertEqual(len(futures), 6)
            chosen = next(iter(futures))
            chosen.set_result(TIP_PREFIX + "2")
            return {chosen}, set(futures) - {chosen}

        effective = plan_check.effective_batch_cap(len(deps), 4, 6, readings)
        self.assertEqual(effective, 6)
        with patch.object(plan_check, "wait", side_effect=finish_one):
            pool = Mock()
            pool.submit.side_effect = fake_submit
            self.assertTrue(
                plan_check.drive_dependency_batch(pool, worker, entries, deps, effective, history, "direct-six")
            )
        self.assertEqual(first_wave_size, [6])

        # End-to-end through run_task_specs with REAL dispatch.batch_worker_cap,
        # ThreadPoolExecutor + Barrier(6): plane_caps sum is 9 (cloud 6 + local/remote/vm 1),
        # while claude-cloud lane cap sets active_cloud_cap=4 and safe_cloud_cap=6.
        # All 6 workers MUST start concurrently before the first finishes, and
        # drive_dependency_batch MUST receive 6 (not 9 and not 4).
        self._write_cloud_env(
            safe_cloud_cap=6,
            active_cloud_lane_cap=4,
            lane_status="live",
            quota_pct=80.0,
        )
        self.assertEqual(dispatch.batch_worker_cap(str(self.cfg_dir)), 9)
        snap, _, _ = cli._build_accel_snapshot(str(self.state_dir), config_dir=str(self.cfg_dir))
        self.assertEqual(snap["tasks"]["active_cloud_cap"], 4)
        self.assertEqual(snap["tasks"]["safe_cloud_cap"], 6)

        spec_paths = [self._write_spec(f"r{i}", f"file_{i}.py") for i in range(1, 7)]
        barrier = threading.Barrier(6, timeout=5)
        lock = threading.Lock()
        started_before_first_finish = [0]
        finished_count = [0]
        pool_sizes: List[int] = []
        observed_caps: List[int] = []

        def tracked_pool_factory(*, max_workers: int) -> ThreadPoolExecutor:
            pool_sizes.append(max_workers)
            return ThreadPoolExecutor(max_workers=max_workers)

        real_drive = plan_check.drive_dependency_batch

        def tracked_drive(pool: Any, worker_fn: Any, ents: Any, dp: Any, cap: int, hist: Any, b: str) -> bool:
            observed_caps.append(cap)
            return real_drive(pool, worker_fn, ents, dp, cap, hist, b)

        def concurrent_run_task(args: Any, _argv: Any, batch: bool = False) -> str:
            self.assertTrue(batch)
            with lock:
                if finished_count[0] == 0:
                    started_before_first_finish[0] += 1
            # Blocks until all 6 workers have started concurrently before any worker returns.
            barrier.wait()
            with lock:
                finished_count[0] += 1
            return TIP_PREFIX + "3"

        ns = self._namespace(spec_paths, run_id="cap6")
        with patch.object(plan_check, "drive_dependency_batch", side_effect=tracked_drive), \
                redirect_stdout(io.StringIO()):
            ok = plan_check.run_task_specs(
                ns,
                ["--repo", REPO_KEY, "--data-level", "normal"],
                ("normal", "local_only", "phi"),
                self.driver,
                concurrent_run_task,
                tracked_pool_factory,
                Mock(),
            )
        self.assertTrue(ok)
        self.assertEqual(pool_sizes, [6])
        self.assertEqual(observed_caps, [6])
        self.assertEqual(started_before_first_finish[0], 6)
        self.assertEqual(finished_count[0], 6)

        # Regression for real limits with 8 independent roots (active_cloud_cap=4, safe_cloud_cap=6,
        # real batch_worker_cap=9): drive_dependency_batch must receive min(8, 6) == 6 (not 9)
        # and launch exactly 6 workers in the first wave (not 8).
        self._reset_state()
        self._write_cloud_env(
            safe_cloud_cap=6,
            active_cloud_lane_cap=4,
            lane_status="live",
            quota_pct=80.0,
        )
        eight_specs = [self._write_spec(f"e{i}", f"efile_{i}.py") for i in range(1, 9)]
        ok8, pool8, caps8, wave8 = self._run_with_controlled_pool(eight_specs, run_id="cap6-of-8")
        self.assertTrue(ok8)
        self.assertEqual(pool8, [6])
        self.assertEqual(caps8, [6])
        self.assertEqual(wave8, [6])

        # Same 8-root real-limits reproducer with real ThreadPoolExecutor + Barrier(6):
        # peak concurrency must be 6 (not 8) and drive_dependency_batch must receive 6 (not 9).
        self._reset_state()
        self._write_cloud_env(
            safe_cloud_cap=6,
            active_cloud_lane_cap=4,
            lane_status="live",
            quota_pct=80.0,
        )
        barrier8 = threading.Barrier(6, timeout=5)
        lock8 = threading.Lock()
        entered8 = [0]
        active8 = [0]
        peak8 = [0]
        pool8_real: List[int] = []
        caps8_real: List[int] = []

        def tracked_pool8(*, max_workers: int) -> ThreadPoolExecutor:
            pool8_real.append(max_workers)
            return ThreadPoolExecutor(max_workers=max_workers)

        def tracked_drive8(pool: Any, worker_fn: Any, ents: Any, dp: Any, cap: int, hist: Any, b: str) -> bool:
            caps8_real.append(cap)
            return real_drive(pool, worker_fn, ents, dp, cap, hist, b)

        def concurrent_run8(args: Any, _argv: Any, batch: bool = False) -> str:
            self.assertTrue(batch)
            with lock8:
                entered8[0] += 1
                join_barrier = entered8[0] <= 6
                active8[0] += 1
                if active8[0] > peak8[0]:
                    peak8[0] = active8[0]
            if join_barrier:
                barrier8.wait()
            with lock8:
                active8[0] -= 1
            return TIP_PREFIX + "4"

        ns8 = self._namespace(eight_specs, run_id="cap6-of-8-real")
        with patch.object(plan_check, "drive_dependency_batch", side_effect=tracked_drive8), \
                redirect_stdout(io.StringIO()):
            ok8_real = plan_check.run_task_specs(
                ns8,
                ["--repo", REPO_KEY, "--data-level", "normal"],
                ("normal", "local_only", "phi"),
                self.driver,
                concurrent_run8,
                tracked_pool8,
                Mock(),
            )
        self.assertTrue(ok8_real)
        self.assertEqual(pool8_real, [6])
        self.assertEqual(caps8_real, [6])
        self.assertEqual(peak8[0], 6)
        self.assertEqual(entered8[0], 8)

        # Also verify min(ready_roots=5, safe_cloud_cap=6) == 5 with real batch_worker_cap=9.
        self._reset_state()
        self._write_cloud_env(
            safe_cloud_cap=6,
            active_cloud_lane_cap=4,
            lane_status="live",
            quota_pct=80.0,
        )
        five_specs = [self._write_spec(f"f{i}", f"ffile_{i}.py") for i in range(1, 6)]
        ok5, pool5, caps5, wave5 = self._run_with_controlled_pool(five_specs, run_id="cap5-of-5")
        self.assertTrue(ok5)
        self.assertEqual(pool5, [5])
        self.assertEqual(caps5, [5])
        self.assertEqual(wave5, [5])

    # --- Acceptance 2 ---

    def test_2_low_quota_unhealthy_plane_or_no_readings_keeps_cap_at_four(self) -> None:
        # Pure function cases that must all keep cap at 4.
        non_qualifying = (
            ("quota_40", [_cloud_reading(quota_remaining_pct=40)]),
            ("quota_49_9", [_cloud_reading(quota_remaining_pct=49.9)]),
            ("unhealthy_80", [_cloud_reading(healthy=False, quota_remaining_pct=80)]),
            ("unhealthy_none_quota", [_cloud_reading(healthy=False, quota_remaining_pct=None)]),
            ("host_cpu_cloud", [_cloud_reading(zero_host_cpu=False, quota_remaining_pct=80)]),
            ("non_cloud_plane", [_cloud_reading(name="remote-a", plane="remote", zero_host_cpu=False, quota_remaining_pct=None)]),
            ("no_readings_none", None),
            ("no_readings_empty", []),
            ("missing_quota", [_cloud_reading(quota_remaining_pct=...)]),
            ("nan_quota", [_cloud_reading(quota_remaining_pct=float("nan"))]),
            ("malformed_readings", "not-a-list"),
        )
        for label, readings in non_qualifying:
            with self.subTest(case=label):
                self.assertEqual(plan_check.effective_batch_cap(6, 4, 6, readings), 4)

        self.assertEqual(
            plan_check.effective_batch_cap(6, 4, None, [_cloud_reading(quota_remaining_pct=80)]),
            4,
        )

        # End-to-end through run_task_specs for quota 40%, unhealthy plane, and no readings.
        spec_paths = [self._write_spec(f"q{i}", f"qfile_{i}.py") for i in range(1, 7)]
        e2e_cases = (
            ("quota_40", "live", 40.0, True),
            ("unhealthy_plane", "stopped", 80.0, True),
            ("no_readings", "live", None, False),
        )
        for idx, (label, lane_status, quota_pct, write_readings) in enumerate(e2e_cases, 1):
            with self.subTest(e2e=label, mode="cap4"):
                self._reset_state()
                self._write_cloud_env(
                    safe_cloud_cap=6,
                    active_cloud_lane_cap=4,
                    lane_status=lane_status,
                    quota_pct=quota_pct,
                    write_readings=write_readings,
                )
                ok, pool_sizes, drive_caps, first_wave = self._run_with_controlled_pool(
                    spec_paths, active_cap=4, run_id=f"stay4-{idx}"
                )
                self.assertTrue(ok)
                self.assertEqual(pool_sizes, [4])
                self.assertEqual(drive_caps, [4])
                self.assertEqual(first_wave, [4])

            with self.subTest(e2e=label, mode="real_limits_unchanged"):
                self._reset_state()
                self._write_cloud_env(
                    safe_cloud_cap=6,
                    active_cloud_lane_cap=4,
                    lane_status=lane_status,
                    quota_pct=quota_pct,
                    write_readings=write_readings,
                )
                ok, pool_sizes, drive_caps, first_wave = self._run_with_controlled_pool(
                    spec_paths, run_id=f"real-unchanged-{idx}"
                )
                self.assertTrue(ok)
                self.assertEqual(drive_caps, [9])
                self.assertEqual(pool_sizes, [6])
                self.assertEqual(first_wave, [6])

    # --- Acceptance 3 ---

    def test_3_ready_roots_below_active_cap_leaves_cap_unchanged(self) -> None:
        readings = [_cloud_reading(name="claude_cloud", quota_remaining_pct=80)]
        for ready_roots in (0, 1, 2, 3, 4):
            with self.subTest(ready_roots=ready_roots):
                self.assertEqual(plan_check.effective_batch_cap(ready_roots, 4, 6, readings), 4)

        # End-to-end: 3 ready roots + 1 dependent child with active cloud cap 4, safe cap 6, healthy 80%.
        self._write_cloud_env(
            safe_cloud_cap=6,
            active_cloud_lane_cap=4,
            lane_status="live",
            quota_pct=80.0,
        )
        r1 = self._write_spec("sub-r1", "sub_1.py", owned_interfaces=["api.sub1"])
        r2 = self._write_spec("sub-r2", "sub_2.py")
        r3 = self._write_spec("sub-r3", "sub_3.py")
        c1 = self._write_spec(
            "sub-c1",
            "sub_c1.py",
            imports=["api.sub1"],
            depends_on=[{"id": "sub-r1", "evidence": {"kind": "interface", "ref": "api.sub1"}}],
        )
        ok, pool_sizes, drive_caps, first_wave = self._run_with_controlled_pool(
            [r1, r2, r3, c1], active_cap=4, run_id="belowcap"
        )
        self.assertTrue(ok)
        self.assertEqual(drive_caps, [4])
        self.assertEqual(pool_sizes, [4])
        self.assertEqual(first_wave, [3])

        self._reset_state()
        self._write_cloud_env(
            safe_cloud_cap=6,
            active_cloud_lane_cap=4,
            lane_status="live",
            quota_pct=80.0,
        )
        ok_real, pool_real, caps_real, wave_real = self._run_with_controlled_pool(
            [r1, r2, r3, c1], run_id="belowcap-real"
        )
        self.assertTrue(ok_real)
        self.assertEqual(caps_real, [9])
        self.assertEqual(pool_real, [4])
        self.assertEqual(wave_real, [3])

    # --- Acceptance 4 ---

    def test_4_safe_cap_below_active_cap_never_lowers_cap(self) -> None:
        readings = [_cloud_reading(name="claude_cloud", quota_remaining_pct=80)]
        for safe_cap in (0, 1, 2, 3, 4):
            with self.subTest(safe_cap=safe_cap):
                self.assertEqual(plan_check.effective_batch_cap(6, 4, safe_cap, readings), 4)

        # End-to-end: 6 ready roots, safe cap 2, healthy claude_cloud at 80% -> cap is never lowered.
        self._write_cloud_env(safe_cloud_cap=2, lane_status="live", quota_pct=80.0)
        spec_paths = [self._write_spec(f"lowsafe-{i}", f"lowsafe_{i}.py") for i in range(1, 7)]
        ok, pool_sizes, drive_caps, first_wave = self._run_with_controlled_pool(
            spec_paths, active_cap=4, run_id="lowsafe"
        )
        self.assertTrue(ok)
        self.assertEqual(pool_sizes, [4])
        self.assertEqual(drive_caps, [4])
        self.assertEqual(first_wave, [4])

        self._reset_state()
        self._write_cloud_env(safe_cloud_cap=2, lane_status="live", quota_pct=80.0)
        ok_real, pool_real, caps_real, wave_real = self._run_with_controlled_pool(
            spec_paths, run_id="lowsafe-real"
        )
        self.assertTrue(ok_real)
        self.assertEqual(caps_real, [5])
        self.assertEqual(pool_real, [5])
        self.assertEqual(wave_real, [5])

    # --- Acceptance 5 ---

    def test_5_existing_batch_behaviour_and_outputs_unchanged_when_cap_returns_active_cap(self) -> None:
        # DAG with 2 roots (one succeeds, one fails) and 2 children (one runs on parent tip, one skipped).
        root_ok = self._write_spec("dag-ok", "dag_ok.py", owned_interfaces=["api.ok"])
        root_fail = self._write_spec("dag-fail", "dag_fail.py", owned_interfaces=["api.fail"])
        child_ok = self._write_spec(
            "dag-child-ok",
            "dag_child_ok.py",
            imports=["api.ok"],
            depends_on=[{"id": "dag-ok", "evidence": {"kind": "interface", "ref": "api.ok"}}],
        )
        child_skip = self._write_spec(
            "dag-child-skip",
            "dag_child_skip.py",
            imports=["api.fail"],
            depends_on=[{"id": "dag-fail", "evidence": {"kind": "interface", "ref": "api.fail"}}],
        )
        spec_paths = [root_ok, root_fail, child_ok, child_skip]

        def execute_scenario(
            *,
            setup_readings: Optional[float],
            bypass_cap_fn: bool,
            use_real_batch_cap: bool = False,
        ) -> Dict[str, Any]:
            self._reset_state()
            if setup_readings is None:
                # No lanes/limits/readings files at all (classic baseline state).
                for cfg_name in ("lanes.json", "limits.json"):
                    p = self.cfg_dir / cfg_name
                    if p.exists():
                        p.unlink()
            else:
                self._write_cloud_env(
                    safe_cloud_cap=6,
                    active_cloud_lane_cap=4,
                    lane_status="live",
                    quota_pct=setup_readings,
                )

            recorded_calls: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
            pool_sizes: List[int] = []
            drive_caps: List[int] = []

            class DeterministicPool:
                def __init__(self, *, max_workers: int) -> None:
                    pool_sizes.append(max_workers)

                def __enter__(self) -> "DeterministicPool":
                    return self

                def __exit__(self, *_exc: Any) -> None:
                    return None

                def submit(self, fn: Any, *args: Any, **kwargs: Any) -> Future:
                    fut: Future = Future()
                    fut._work = (fn, args, kwargs)  # type: ignore[attr-defined]
                    return fut

            def deterministic_wait(futures: Any, *, return_when: Any) -> Tuple[set, set]:
                self.assertEqual(return_when, FIRST_COMPLETED)
                fut_list = list(futures)
                chosen = fut_list[0]
                fn, args, kwargs = chosen._work  # type: ignore[attr-defined]
                chosen.set_result(fn(*args, **kwargs))
                return {chosen}, set(fut_list[1:])

            def fake_run_task(args: Any, raw_argv: List[str], batch: bool = False) -> Any:
                self.assertTrue(batch)
                cmd_base = raw_argv[raw_argv.index("--base-sha") + 1] if "--base-sha" in raw_argv else None
                recorded_calls[args.title] = (args.base_sha, cmd_base)
                if args.title == "Task dag-fail":
                    return False
                return TIP_PREFIX + "9"

            real_drive = plan_check.drive_dependency_batch

            def spy_drive(pool: Any, worker_fn: Any, ents: Any, dp: Any, cap: int, hist: Any, b: str) -> bool:
                drive_caps.append(cap)
                return real_drive(pool, worker_fn, ents, dp, cap, hist, b)

            stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
            ns = self._namespace(spec_paths, run_id="unchanged")
            cap_patch = (
                patch.object(plan_check, "effective_batch_cap", side_effect=lambda _r, active, _s, _p=None: active)
                if bypass_cap_fn
                else patch.object(plan_check, "effective_batch_cap", wraps=plan_check.effective_batch_cap)
            )
            batch_cap_patch = (
                patch.object(dispatch, "batch_worker_cap", wraps=dispatch.batch_worker_cap)
                if use_real_batch_cap
                else patch.object(dispatch, "batch_worker_cap", return_value=4)
            )
            with batch_cap_patch, \
                    patch.object(plan_check, "drive_dependency_batch", side_effect=spy_drive), \
                    patch.object(plan_check, "wait", side_effect=deterministic_wait), \
                    cap_patch, \
                    redirect_stdout(stdout_buf), \
                    redirect_stderr(stderr_buf):
                ok = plan_check.run_task_specs(
                    ns,
                    ["--repo", REPO_KEY, "--data-level", "normal"],
                    ("normal", "local_only", "phi"),
                    self.driver,
                    fake_run_task,
                    DeterministicPool,
                    Mock(),
                )
            events = ledger.Ledger(str(self.state_dir)).read_events()
            metadata = json.loads((self.state_dir / "run-metadata.json").read_text(encoding="utf-8"))
            state_files = sorted(p.name for p in self.state_dir.iterdir())
            return {
                "ok": ok,
                "pool_sizes": pool_sizes,
                "drive_caps": drive_caps,
                "recorded_calls": recorded_calls,
                "stdout": stdout_buf.getvalue(),
                "stderr": stderr_buf.getvalue(),
                "events": events,
                "metadata": metadata,
                "state_files": state_files,
            }

        baseline = execute_scenario(setup_readings=None, bypass_cap_fn=True)
        no_readings = execute_scenario(setup_readings=None, bypass_cap_fn=False)
        low_quota = execute_scenario(setup_readings=40.0, bypass_cap_fn=False)
        real_baseline = execute_scenario(setup_readings=40.0, bypass_cap_fn=True, use_real_batch_cap=True)
        real_low_quota = execute_scenario(setup_readings=40.0, bypass_cap_fn=False, use_real_batch_cap=True)

        # Behaviour and outputs with no readings match baseline identically (including state files).
        self.assertEqual(no_readings, baseline)
        # Behaviour and outputs with non-qualifying readings (40%) match baseline on every runtime output.
        for key in ("ok", "pool_sizes", "drive_caps", "recorded_calls", "stdout", "stderr", "events", "metadata"):
            self.assertEqual(low_quota[key], baseline[key], key)
        # With real limits.json and dispatch.batch_worker_cap, returning active_cap keeps everything identical.
        self.assertEqual(real_low_quota, real_baseline)
        self.assertEqual(real_baseline["drive_caps"], [9])

        # Sanity-check the actual batch behaviour recorded.
        self.assertFalse(baseline["ok"])
        self.assertEqual(baseline["pool_sizes"], [4])
        self.assertEqual(baseline["drive_caps"], [4])
        self.assertEqual(
            baseline["recorded_calls"]["Task dag-child-ok"],
            (TIP_PREFIX + "9", TIP_PREFIX + "9"),
        )
        self.assertNotIn("Task dag-child-skip", baseline["recorded_calls"])
        self.assertIn("skipped 'dag-child-skip'", baseline["stderr"])
        self.assertEqual(
            baseline["metadata"]["node_dependency_edges"],
            {
                "unchanged-3-impl": ["unchanged-1-impl"],
                "unchanged-4-impl": ["unchanged-2-impl"],
            },
        )

    # --- F1: Mixed cloud readings (per-reading qualification) ---

    def test_6_mixed_cloud_readings_unknown_or_empty_windows_never_block_or_qualify(self) -> None:
        qualifying = _cloud_reading(name="claude-cloud-1", quota_remaining_pct=80)
        unknown_quota = _cloud_reading(name="claude-cloud-2", quota_remaining_pct=None)
        unknown_state = {
            **_cloud_reading(name="claude-cloud-unknown", quota_remaining_pct=80),
            "state": "unknown",
        }
        empty_windows = {
            **_cloud_reading(name="claude-cloud-empty-win", quota_remaining_pct=80),
            "windows": {},
        }
        unknown_and_empty = {
            "name": "claude-cloud-unknown-empty",
            "plane": "cloud",
            "healthy": True,
            "zero_host_cpu": True,
            "state": "unknown",
            "windows": {},
        }
        unhealthy = _cloud_reading(name="claude-cloud-down", healthy=False, quota_remaining_pct=90)
        low_quota = _cloud_reading(name="claude-cloud-low", quota_remaining_pct=40)
        missing_zero_cpu = _cloud_reading(name="claude-cloud-nocpu", zero_host_cpu=None, quota_remaining_pct=80)

        # Pure function: unknown, empty-window, unhealthy, below-50%, or incomplete readings
        # never block a qualifying reading regardless of order.
        qualifying_mixes = (
            ("qualifying_then_unknown", [qualifying, unknown_quota]),
            ("unknown_then_qualifying", [unknown_quota, qualifying]),
            ("unknown_state_and_qualifying", [unknown_state, qualifying]),
            ("empty_windows_and_qualifying", [empty_windows, qualifying]),
            ("unknown_empty_and_qualifying", [unknown_and_empty, qualifying]),
            ("unhealthy_low_unknown_and_qualifying", [unhealthy, low_quota, unknown_quota, missing_zero_cpu, qualifying]),
            ("malformed_entry_and_qualifying", [None, {"name": ""}, qualifying]),
        )
        for label, readings in qualifying_mixes:
            with self.subTest(qualifying_mix=label):
                self.assertEqual(plan_check.effective_batch_cap(6, 4, 6, readings), 6)

        # Pure function: unknown or empty-window readings never qualify by themselves.
        non_qualifying_mixes = (
            ("unknown_quota_only", [unknown_quota]),
            ("unknown_state_only", [unknown_state]),
            ("empty_windows_only", [empty_windows]),
            ("unknown_and_empty_only", [unknown_and_empty]),
            ("low_quota_and_unknown", [low_quota, unknown_quota]),
            ("unhealthy_and_unknown", [unhealthy, unknown_quota]),
            ("low_quota_and_empty_windows", [low_quota, empty_windows]),
        )
        for label, readings in non_qualifying_mixes:
            with self.subTest(non_qualifying_mix=label):
                self.assertEqual(plan_check.effective_batch_cap(6, 4, 6, readings), 4)

        # End-to-end with real run_task_specs and real dispatch.batch_worker_cap:
        # two live claude_cloud lanes with distinct account_ref, lane caps 2 each (active_cloud_cap=4),
        # cloud capacity 6 (safe_cloud_cap=6), local/remote/vm 1 each (batch_worker_cap=9).
        # First account at 80%, second unknown with empty windows.
        self._reset_state()
        self._write_two_cloud_lane_env(
            first_account={
                "lane": "claude",
                "account": "acct-synth-1",
                "state": "ok",
                "windows": {"5h": 80.0, "7d": 80.0},
            },
            second_account={
                "lane": "claude",
                "account": "acct-synth-2",
                "state": "unknown",
                "windows": {},
            },
        )
        self.assertEqual(dispatch.batch_worker_cap(str(self.cfg_dir)), 9)
        snap80, _, _ = cli._build_accel_snapshot(str(self.state_dir), config_dir=str(self.cfg_dir))
        self.assertEqual(snap80["tasks"]["active_cloud_cap"], 4)
        self.assertEqual(snap80["tasks"]["safe_cloud_cap"], 6)
        # Confirm accel_probe's combined result is unknown while effective_batch_cap raises to 6 per reading.
        combined_probe = accel_probe.probe(
            {
                "tasks": {
                    "ready_roots": 6,
                    "active_cloud_cap": 4,
                    "safe_cloud_cap": 6,
                },
                "planes": snap80["planes"],
            }
        )
        cloud_findings = [
            f for f in combined_probe if f.get("signal") == accel_probe.SIGNAL_CLOUD_CAP_UNDERUTILIZED
        ]
        self.assertEqual(len(cloud_findings), 1)
        self.assertEqual(cloud_findings[0]["severity"], accel_probe.SEVERITY_UNKNOWN)
        self.assertEqual(plan_check.effective_batch_cap(6, 4, 6, snap80["planes"]), 6)
        self.assertEqual(plan_check.effective_batch_cap(6, 4, 6, list(reversed(snap80["planes"]))), 6)

        # Six roots give effective cap 6 through real run_task_specs and real dispatch.batch_worker_cap.
        six_specs = [self._write_spec(f"m6-{i}", f"m6_file_{i}.py") for i in range(1, 7)]
        ok6, pool6, caps6, wave6 = self._run_with_controlled_pool(six_specs, run_id="mixed-6")
        self.assertTrue(ok6)
        self.assertEqual(pool6, [6])
        self.assertEqual(caps6, [6])
        self.assertEqual(wave6, [6])

        # Eight independent roots start exactly six workers before the first wait.
        self._reset_state()
        self._write_two_cloud_lane_env(
            first_account={
                "lane": "claude",
                "account": "acct-synth-1",
                "state": "ok",
                "windows": {"5h": 80.0, "7d": 80.0},
            },
            second_account={
                "lane": "claude",
                "account": "acct-synth-2",
                "state": "unknown",
                "windows": {},
            },
        )
        eight_specs = [self._write_spec(f"m8-{i}", f"m8_file_{i}.py") for i in range(1, 9)]
        ok8, pool8, caps8, wave8 = self._run_with_controlled_pool(eight_specs, run_id="mixed-8")
        self.assertTrue(ok8)
        self.assertEqual(pool8, [6])
        self.assertEqual(caps8, [6])
        self.assertEqual(wave8, [6])

        # Second account with state "ok" and empty windows also never blocks the 80% account.
        self._reset_state()
        self._write_two_cloud_lane_env(
            first_account={
                "lane": "claude",
                "account": "acct-synth-1",
                "state": "ok",
                "windows": {"5h": 80.0},
            },
            second_account={
                "lane": "claude",
                "account": "acct-synth-2",
                "state": "ok",
                "windows": {},
            },
        )
        ok8_empty, pool8_empty, caps8_empty, wave8_empty = self._run_with_controlled_pool(
            eight_specs, run_id="mixed-8-empty-win"
        )
        self.assertTrue(ok8_empty)
        self.assertEqual(pool8_empty, [6])
        self.assertEqual(caps8_empty, [6])
        self.assertEqual(wave8_empty, [6])

        # Same setup with the first account at 40% keeps the effective cap at 4.
        self._reset_state()
        self._write_two_cloud_lane_env(
            first_account={
                "lane": "claude",
                "account": "acct-synth-1",
                "state": "ok",
                "windows": {"5h": 40.0, "7d": 40.0},
            },
            second_account={
                "lane": "claude",
                "account": "acct-synth-2",
                "state": "unknown",
                "windows": {},
            },
        )
        snap40, _, _ = cli._build_accel_snapshot(str(self.state_dir), config_dir=str(self.cfg_dir))
        self.assertEqual(snap40["tasks"]["active_cloud_cap"], 4)
        self.assertEqual(snap40["tasks"]["safe_cloud_cap"], 6)
        self.assertEqual(plan_check.effective_batch_cap(6, 4, 6, snap40["planes"]), 4)
        self.assertEqual(plan_check.effective_batch_cap(8, 4, 6, snap40["planes"]), 4)

        observed_effective: List[int] = []
        real_effective = plan_check.effective_batch_cap

        def spy_effective(ready: int, active: int, safe: Optional[int], readings: Any = None) -> int:
            res = real_effective(ready, active, safe, readings)
            observed_effective.append(res)
            return res

        with patch.object(plan_check, "effective_batch_cap", side_effect=spy_effective):
            ok40_real, pool40_real, caps40_real, wave40_real = self._run_with_controlled_pool(
                six_specs, run_id="mixed-40-real"
            )
        self.assertTrue(ok40_real)
        self.assertEqual(observed_effective, [4])
        # Returning active_cap leaves today's real batch_worker_cap (9) unchanged per Acceptance 5.
        self.assertEqual(caps40_real, [9])
        self.assertEqual(pool40_real, [6])
        self.assertEqual(wave40_real, [6])

        # When today's batch_worker_cap equals the active cloud cap (4), drive_dependency_batch stays at 4.
        self._reset_state()
        self._write_two_cloud_lane_env(
            first_account={
                "lane": "claude",
                "account": "acct-synth-1",
                "state": "ok",
                "windows": {"5h": 40.0, "7d": 40.0},
            },
            second_account={
                "lane": "claude",
                "account": "acct-synth-2",
                "state": "unknown",
                "windows": {},
            },
        )
        ok40_cap4, pool40_cap4, caps40_cap4, wave40_cap4 = self._run_with_controlled_pool(
            six_specs, active_cap=4, run_id="mixed-40-cap4"
        )
        self.assertTrue(ok40_cap4)
        self.assertEqual(pool40_cap4, [4])
        self.assertEqual(caps40_cap4, [4])
        self.assertEqual(wave40_cap4, [4])

        # Two accounts with empty windows / unknown state never qualify by themselves.
        self._reset_state()
        self._write_two_cloud_lane_env(
            first_account={
                "lane": "claude",
                "account": "acct-synth-1",
                "state": "ok",
                "windows": {},
            },
            second_account={
                "lane": "claude",
                "account": "acct-synth-2",
                "state": "unknown",
                "windows": {},
            },
        )
        snap_empty, _, _ = cli._build_accel_snapshot(str(self.state_dir), config_dir=str(self.cfg_dir))
        self.assertEqual(plan_check.effective_batch_cap(6, 4, 6, snap_empty["planes"]), 4)


if __name__ == "__main__":
    unittest.main()
