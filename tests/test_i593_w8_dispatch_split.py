"""Regression tests for Item 593 Wave 8 Card W8-1: dispatch.py split into dispatch_inflight.py and dispatch_batch.py."""

from __future__ import annotations

import ast
import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from workro import dispatch, dispatch_batch, dispatch_inflight

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src" / "workro"

# Pre-split monolith size of src/workro/dispatch.py before W8-1.
_PRE_SPLIT_DISPATCH_LOC = 3053
_MAX_POST_SPLIT_DISPATCH_LOC = 1950

_INFLIGHT_CALLABLES = (
    "_load_inflight_cap_bundle",
    "_load_all_inflight_caps",
    "_load_inflight_caps",
    "_load_max_inflight_dispatches",
    "_releases_unknown_attempt",
    "replay_ledger_nodes",
    "failed_lanes",
    "unresolved_write_ahead",
    "_normalize_event_placement",
    "completed_local_cleanup",
    "_resolve_inflight_entries",
    "_inflight_totals",
    "count_inflight_dispatches_by_placement",
    "count_inflight_dispatches_by_lane",
    "count_inflight_dispatches_by_plane",
    "count_inflight_dispatches",
    "_inflight_cap_exceeded",
    "_load_dispatch_native_cloud_local_ban",
    "_local_launch_configs",
    "_resolve_local_launch_identity",
    "_check_local_native_cloud_policy",
)

_INFLIGHT_CONSTANTS = (
    "PLACEMENT_INFLIGHT_CAP_KEY",
    "LANE_INFLIGHT_CAP_KEY",
    "_NON_REPO_NODE_TYPES",
    "_DONE_BLANK",
    "_ROUTE_BLANK",
    "_SUBMIT_PROJECTION",
    "_NOT_LANE_FAILURE_REASONS",
)

_BATCH_CALLABLES = (
    "_held_ledger_dir",
    "_record_cap_wait",
    "_live_lanes",
    "_full_lane_reasons",
    "_load_arguments",
    "_present_full_lanes",
    "_name_full_lanes",
    "_writer_cap_is_zero",
    "_claim_blocked_before_submit",
    "_mark_legal_with_free_seat",
    "route_after_dispatch_failures",
    "_spec_is_cloud_eligible",
    "count_cloud_eligible_specs",
    "batch_worker_cap",
    "_find_cycle_nodes",
    "validate_batch_specs",
    "prepare_batch",
    "_verification_results",
    "_vm_accept_error",
    "_is_vm_accept_lane",
    "_vm_accept_reason",
    "_vm_receipt_reason",
    "_vm_handover_binding",
    "_vm_accept_egress",
    "_execute_vm_accept",
    "drive_vm_accept",
)

_BATCH_CONSTANTS = (
    "_LANE_EXCLUSION_REASONS",
    "_SEAT_CAP_REASONS",
    "_CAP_WAIT_REASONS",
    "_VM_ACCEPT_ERROR_LIMIT",
    "_VM_UNCONFIRMED_REASONS",
    "_VM_ACCEPT_PLACEMENTS",
    "_VM_BREAKER_OPEN",
)


def _py39_stdlib_modules() -> frozenset:
    names = getattr(sys, "stdlib_module_names", None)
    if names is not None:
        return frozenset(names)
    return frozenset(sys.builtin_module_names) | frozenset({
        "__future__", "contextlib", "dataclasses", "datetime", "hashlib", "json",
        "os", "pathlib", "re", "shutil", "stat", "sys", "tempfile", "time", "typing",
    })


class DispatchSplitHygieneTests(unittest.TestCase):
    def test_import_order_independence_and_isolation(self) -> None:
        env = dict(os.environ)
        src_root = str(REPO_ROOT / "src")
        env["PYTHONPATH"] = src_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

        modules = ("workro.dispatch_inflight", "workro.dispatch_batch", "workro.dispatch")
        for order in itertools.permutations(modules):
            with self.subTest(order=order):
                stmt = "; ".join(f"import {m}" for m in order)
                proc = subprocess.run(
                    [sys.executable, "-c", stmt],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"Import order {order} failed: {proc.stderr}")

        # Isolated import of dispatch_inflight must not pull in dispatch or dispatch_batch.
        iso_inflight = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys, workro.dispatch_inflight as di; "
                    "assert 'workro.dispatch' not in sys.modules; "
                    "assert 'workro.dispatch_batch' not in sys.modules; "
                    "assert callable(di.replay_ledger_nodes)"
                ),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(iso_inflight.returncode, 0, f"Isolated dispatch_inflight import failed: {iso_inflight.stderr}")

        # Isolated import of dispatch_batch must not pull in dispatch.
        iso_batch = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys, workro.dispatch_batch as db; "
                    "assert 'workro.dispatch' not in sys.modules; "
                    "assert callable(db.prepare_batch); "
                    "assert callable(db.route_after_dispatch_failures)"
                ),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(iso_batch.returncode, 0, f"Isolated dispatch_batch import failed: {iso_batch.stderr}")

    def test_py39_stdlib_only_imports_and_acyclic_layering(self) -> None:
        stdlib = _py39_stdlib_modules()
        targets = (
            SRC_DIR / "dispatch.py",
            SRC_DIR / "dispatch_inflight.py",
            SRC_DIR / "dispatch_batch.py",
        )
        for path in targets:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
            has_future_annotations = any(
                isinstance(node, ast.ImportFrom)
                and node.module == "__future__"
                and any(alias.name == "annotations" for alias in node.names)
                for node in tree.body
            )
            self.assertTrue(has_future_annotations, f"{path.name} missing from __future__ import annotations")

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertIn(top, stdlib | {"workro"}, f"non-stdlib import {alias.name} in {path.name}")
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".", 1)[0]
                    self.assertIn(top, stdlib | {"workro"}, f"non-stdlib import {node.module} in {path.name}")

        # Top-level acyclic layering:
        # dispatch_inflight does not import dispatch or dispatch_batch;
        # dispatch_batch does not import dispatch.
        inflight_tree = ast.parse((SRC_DIR / "dispatch_inflight.py").read_text(encoding="utf-8"))
        for node in inflight_tree.body:
            if isinstance(node, ast.ImportFrom) and node.level > 0:
                imported = {node.module} | {a.name for a in node.names}
                self.assertNotIn("dispatch", imported)
                self.assertNotIn("dispatch_batch", imported)

        batch_tree = ast.parse((SRC_DIR / "dispatch_batch.py").read_text(encoding="utf-8"))
        for node in batch_tree.body:
            if isinstance(node, ast.ImportFrom) and node.level > 0:
                imported = {node.module} | {a.name for a in node.names}
                self.assertNotIn("dispatch", imported)

    def test_reexport_identity_on_workro_dispatch(self) -> None:
        for name in _INFLIGHT_CALLABLES:
            with self.subTest(inflight_callable=name):
                obj = getattr(dispatch_inflight, name)
                self.assertIs(getattr(dispatch, name), obj)
                self.assertEqual(obj.__module__, "workro.dispatch_inflight")

        for name in _INFLIGHT_CONSTANTS:
            with self.subTest(inflight_constant=name):
                self.assertIs(getattr(dispatch, name), getattr(dispatch_inflight, name))

        for name in _BATCH_CALLABLES:
            with self.subTest(batch_callable=name):
                obj = getattr(dispatch_batch, name)
                self.assertIs(getattr(dispatch, name), obj)
                self.assertEqual(obj.__module__, "workro.dispatch_batch")

        for name in _BATCH_CONSTANTS:
            with self.subTest(batch_constant=name):
                self.assertIs(getattr(dispatch, name), getattr(dispatch_batch, name))

    def test_dispatch_py_line_count_regression_guard(self) -> None:
        dispatch_loc = len((SRC_DIR / "dispatch.py").read_text(encoding="utf-8").splitlines())
        inflight_loc = len((SRC_DIR / "dispatch_inflight.py").read_text(encoding="utf-8").splitlines())
        batch_loc = len((SRC_DIR / "dispatch_batch.py").read_text(encoding="utf-8").splitlines())

        self.assertLess(
            dispatch_loc,
            _MAX_POST_SPLIT_DISPATCH_LOC,
            f"dispatch.py must be < {_MAX_POST_SPLIT_DISPATCH_LOC} lines (got {dispatch_loc}, baseline {_PRE_SPLIT_DISPATCH_LOC})",
        )
        self.assertGreater(inflight_loc, 400)
        self.assertGreater(batch_loc, 600)


class DispatchMonkeypatchParityTests(unittest.TestCase):
    def test_inflight_honors_patches_on_dispatch(self) -> None:
        fake_limits = {
            "custom_placement_caps": {"value": {"local": 3}},
            "local_workers": {"value": [1, 2]},
            "plane_caps": {"value": {"local": 2, "remote": 2, "vm": 1}},
            "max_inflight_dispatches_by_lane": {"value": {"local-a": 1}},
            "max_inflight_dispatches": {"value": 5},
        }
        with mock.patch.object(dispatch, "_policy_doc", return_value=(fake_limits, None)), \
                mock.patch.object(dispatch, "PLACEMENT_INFLIGHT_CAP_KEY", "custom_placement_caps"):
            total, plane_caps, placement_caps, lane_caps, host_mapped, err = (
                dispatch_inflight._load_inflight_cap_bundle()
            )
        self.assertIsNone(err)
        self.assertEqual(total, 5)
        self.assertEqual(plane_caps, {"local": 2, "remote": 2, "vm": 1})
        self.assertEqual(placement_caps, {"local": 3})
        self.assertEqual(lane_caps, {"local-a": 1})
        self.assertIsInstance(host_mapped, frozenset)

        fake_entries = (
            [{"resolved_placement": "vm_pro", "resolved_lane": "vm-lane"}],
            {"n2": ("local", "local-a")},
        )
        with mock.patch.object(dispatch, "_resolve_inflight_entries", return_value=fake_entries):
            self.assertEqual(dispatch_inflight.count_inflight_dispatches([]), 2)
            self.assertEqual(dispatch_inflight.count_inflight_dispatches_by_placement([]), {"vm_pro": 1, "local": 1})
            self.assertEqual(dispatch_inflight.count_inflight_dispatches_by_lane([]), {"vm-lane": 1, "local-a": 1})
            self.assertTrue(
                dispatch_inflight._inflight_cap_exceeded([], "local", 2, {"local": 2}, lane="local-a", lane_caps={"local-a": 1})
            )

        events = [
            {"type": "receipt", "node": "n1", "attempt": 1, "fence": 1, "state": "before_submit_point", "lane": "lane-x", "reason": "custom_transient"},
        ]
        self.assertEqual(dispatch_inflight.failed_lanes(events, "n1", 1, fence=1), {"lane-x"})
        with mock.patch.object(dispatch, "_NOT_LANE_FAILURE_REASONS", frozenset({"custom_transient"})):
            self.assertEqual(dispatch_inflight.failed_lanes(events, "n1", 1, fence=1), set())

        fake_exec_local = SimpleNamespace(
            ExecLocalError=RuntimeError,
            load_lanes_config=lambda: {"lane-z": "cfg-z"},
            load_local_exec_config=lambda: "local-cfg",
        )
        with mock.patch.object(dispatch, "exec_local", fake_exec_local):
            self.assertEqual(dispatch_inflight._local_launch_configs("lane-z"), ("cfg-z", "local-cfg", None))

        # Direct patch on dispatch_inflight continues to work as well.
        with mock.patch.object(dispatch_inflight, "_resolve_inflight_entries", return_value=([], {})):
            self.assertEqual(dispatch.count_inflight_dispatches([{"type": "submit"}]), 0)

    def test_batch_honors_patches_on_dispatch(self) -> None:
        fake_slots = SimpleNamespace(
            SlotError=RuntimeError,
            inflight_loads=lambda: ({"lane-1": 2}, {"local": 2}),
        )
        with mock.patch.object(dispatch, "slots", fake_slots):
            self.assertEqual(
                dispatch_batch._load_arguments(),
                {"load_by_lane": {"lane-1": 2}, "load_by_plane": {"local": 2}},
            )

        seen_excluded = []

        def fake_router(node, cfg, snapshot, now, **kwargs):
            seen_excluded.append(set(kwargs["excluded_lanes"]))
            return {"lane_id": "lane-ok", "placement": "local", "excluded": []}

        with mock.patch.object(dispatch, "failed_lanes", return_value={"lane-bad"}), \
                mock.patch.object(dispatch.slots, "load_caps", return_value=None), \
                mock.patch.object(dispatch, "_load_arguments", return_value={}), \
                mock.patch.object(dispatch, "_held_ledger_dir", return_value=None), \
                mock.patch.object(dispatch.remote_dispatch, "parse_quota_time", return_value=None):
            res = dispatch_batch.route_after_dispatch_failures(
                fake_router,
                {"id": "n1", "type": "implement"},
                {},
                {},
                "2026-12-31T00:00:00Z",
                events=[],
                fence=1,
                attempt=1,
            )
        self.assertEqual(res["lane_id"], "lane-ok")
        self.assertEqual(seen_excluded, [{"lane-bad"}])

        with tempfile.TemporaryDirectory(prefix="workro-w8-1-") as tmp:
            root = Path(os.path.realpath(tmp))
            spec_path = root / "task1.json"
            spec_path.write_text(
                json.dumps({
                    "id": "t1",
                    "title": "Test task",
                    "task_file": "spec.md",
                    "allowed_files": ["src/a.py"],
                    "verify": ["pytest"],
                }),
                encoding="utf-8",
            )
            with mock.patch.object(dispatch, "validate_batch_specs") as spy_validate, \
                    mock.patch.object(dispatch, "count_cloud_eligible_specs", return_value=3) as spy_cloud, \
                    mock.patch.object(dispatch, "batch_worker_cap", return_value=7) as spy_cap:
                specs, cap = dispatch_batch.prepare_batch(
                    [str(spec_path)],
                    "owner/repo",
                    ("normal", "local_only"),
                    str(root),
                )
            self.assertEqual(len(specs), 1)
            self.assertEqual(cap, 7)
            spy_validate.assert_called_once()
            spy_cloud.assert_called_once()
            spy_cap.assert_called_once_with(str(root), example_dir=None, cloud_eligible_specs=3)

        # VM accept helper patches on dispatch are honored in dispatch_batch.
        with mock.patch.object(dispatch, "_VM_BREAKER_OPEN", "custom_breaker"):
            self.assertEqual(
                dispatch_batch._vm_receipt_reason("custom_breaker", "ignored"),
                "lane_paused:custom_breaker",
            )
        with mock.patch.object(dispatch, "_vm_accept_reason", return_value="patched-reason"):
            self.assertEqual(dispatch_batch._vm_receipt_reason("other", "err"), "patched-reason")

        with mock.patch.object(dispatch, "_VM_ACCEPT_ERROR_LIMIT", 8):
            err_txt = dispatch_batch._vm_accept_error({"reason": "0123456789abcdef"})
            self.assertLessEqual(len(err_txt.encode("utf-8")), 8)

        with mock.patch.object(dispatch, "read_regular_text", side_effect=OSError("boom")) as spy_read:
            rec, dig = dispatch_batch._vm_handover_binding(
                {"handover": {"repo": "owner/repo", "timestamp": "2026-12-31T00:00:00Z", "acceptance": []}},
                "/tmp/unused",
                "/tmp/unused-spec.json",
                lambda h, s: {},
            )
        self.assertEqual((rec, dig), (None, None))
        spy_read.assert_called_once_with("/tmp/unused-spec.json")

        with mock.patch.object(dispatch.remote_dispatch, "_is_restricted", return_value=True):
            code, payload = dispatch_batch._execute_vm_accept(
                ledger=SimpleNamespace(state_dir="/tmp/unused"),
                ctx={"node": {"id": "n1"}, "handover": {}, "events": []},
                consumed={},
                route_ev={},
                spec_file="/tmp/unused",
                load_record=lambda h, s: {},
                timeout_s=None,
                now=None,
                unlock=lambda: None,
                seats=None,
                driver_slot=None,
            )
        self.assertEqual(code, 1)
        self.assertEqual(payload["reason"], "data_level_local_only")

        # Direct patch on dispatch_batch continues to work as well.
        with mock.patch.object(dispatch_batch, "_vm_accept_reason", return_value="direct-batch"):
            self.assertEqual(dispatch._vm_receipt_reason("other", "err"), "direct-batch")


if __name__ == "__main__":
    unittest.main()
