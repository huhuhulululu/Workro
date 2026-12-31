"""Tests for Item 593 W7-2: route.py split into route_complexity.py and route_paid.py."""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from workro import route, route_complexity, route_paid

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src" / "workro"
TESTS_DIR = REPO_ROOT / "tests"
_PRE_SPLIT_ROUTE_LOC = 3569
_ROUTE_LOC_GUARD = 2200


def _py39_stdlib_modules() -> frozenset:
    names = getattr(sys, "stdlib_module_names", None)
    if names is not None:
        return frozenset(names)
    return frozenset(sys.builtin_module_names) | frozenset({
        "__future__", "collections", "dataclasses", "datetime", "fnmatch",
        "json", "math", "os", "pathlib", "stat", "sys", "typing",
    })


class RouteSplitHygieneTests(unittest.TestCase):
    def test_import_order_independence(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        modules = ("workro.route_complexity", "workro.route_paid", "workro.route")
        for order in itertools.permutations(modules):
            stmt = "; ".join(f"import {name}" for name in order)
            proc = subprocess.run(
                [sys.executable, "-c", stmt],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"order {order} failed: {proc.stderr}")

        # Standalone submodule calls before importing workro.route must succeed cleanly.
        standalone_checks = (
            "from workro import route_complexity; "
            "assert route_complexity.classify_complexity({'risk': 'small', 'est_lines': 20, 'owned_files': ['src/a.py']}) == 'S'",
            "from workro import route_paid; "
            "assert route_paid.may_egress("
            "route_paid.NodeEgressFacts('r', 's', 'normal', False, ()), "
            "route_paid.RepoPolicy((('r', False),)), "
            "route_paid.StageRegister((('s', 'any'),))) is True",
        )
        for snippet in standalone_checks:
            proc = subprocess.run(
                [sys.executable, "-c", snippet],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"standalone check failed: {proc.stderr}")

    def test_acyclic_top_level_imports_and_stdlib_only(self) -> None:
        stdlib = _py39_stdlib_modules()
        for name in ("route_complexity.py", "route_paid.py"):
            path = SRC_DIR / name
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            has_future = any(
                isinstance(node, ast.ImportFrom)
                and node.module == "__future__"
                and any(alias.name == "annotations" for alias in node.names)
                for node in tree.body
            )
            self.assertTrue(has_future, f"{name} missing from __future__ import annotations")

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertIn(top, stdlib | {"workro"}, f"non-stdlib import {alias.name} in {name}")
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".", 1)[0]
                    self.assertIn(top, stdlib | {"workro"}, f"non-stdlib import {node.module} in {name}")

            # Neither extracted module may import route or the other extracted module at top level.
            for node in tree.body:
                if isinstance(node, ast.ImportFrom) and node.level > 0:
                    imported = {node.module} | {alias.name for alias in node.names}
                    self.assertNotIn("route", imported)
                    self.assertNotIn("route_complexity", imported)
                    self.assertNotIn("route_paid", imported)

    def test_reexport_identity_on_workro_route(self) -> None:
        complexity_exports = (
            "BANNED_MODEL_EFFORT",
            "CATALOG_RATING_SOURCE_PREFIX",
            "COMPLEXITY_CLASSES",
            "COMPLEXITY_ORDER",
            "TRUSTED_VERIFICATION_SOURCES",
            "_CATALOG_TIER_CACHE",
            "_CLASS_BY_ORDER",
            "_EXTENDED_NODE",
            "_EXTENDED_RATING",
            "_EXTENDED_ROUTING",
            "_LANE",
            "_LANES",
            "_NULLABLE_TEXT",
            "_ROUTE_RISK_TO_EFFORT",
            "_SMALL_FIX_HEALTH_WINDOWS",
            "_SMALL_FIX_KIND",
            "_SMALL_FIX_MAX_FILES",
            "_SMALL_FIX_MAX_LINES",
            "_SMALL_FIX_MIN_WINDOW",
            "_SMALL_FIX_RISKS",
            "_STAGE_CONFIG",
            "_STICKINESS_OBJ",
            "_TEST_FILE_PATTERNS",
            "_TIER_ENUM",
            "_UNQUALIFIED_PROVIDER_TOKENS",
            "_auto_launch",
            "_catalog_bounded_fix_fit",
            "_catalog_effort_tier",
            "_deepseek_group_launch_ok",
            "_deepseek_in_paid_accounts",
            "_disabled_model_set",
            "_effective_rating_tier",
            "_evidence_has_1214",
            "_expiring_first_key",
            "_extract_est_lines",
            "_extract_state_machine_paths",
            "_has_duplicate_lane_ids",
            "_has_provider_prefix",
            "_index_stage_register",
            "_invalid_launch_models",
            "_is_test_path",
            "_launch_model_banned",
            "_load_catalog_data",
            "_load_catalog_model_tiers",
            "_norm_rel_path",
            "_normalize_model",
            "_parse_stickiness_obj",
            "_parse_tier",
            "_parse_writer_family_list",
            "_partition_launch_models",
            "_path_matches_pattern",
            "_rating_launch_unqualified",
            "_resolve_catalog_entries",
            "_resolve_forbidden_families",
            "_resolve_model_tiers_map",
            "_resolve_node_writer_stickiness",
            "_resolve_rating_effort",
            "_resolve_run_constraint_lanes",
            "_resolve_stage_constraint",
            "_seen_duplicate",
            "_small_fix_account_healthy",
            "_small_fix_task",
            "_stage_name_from",
            "_tier_from_catalog_entry",
            "_tiers_from_catalog_entries",
            "_unqualified_for_node",
            "_unqualified_launch_models",
            "_valid_constraint_token",
            "_valid_lanes_config",
            "_validate_constraint_value",
            "_validate_work_kinds",
            "_weekly_band",
            "_work_kind_rank",
            "_writer_actual_verified",
            "check_route_satisfies_constraint",
            "classify_complexity",
            "deepseek_1214_version_evidence_ok",
            "escalate_min_tier_for_substantive_failures",
            "model_tier_from_catalog",
            "parse_run_placement_constraint",
            "update_writer_stickiness",
        )
        for name in complexity_exports:
            self.assertIs(getattr(route, name), getattr(route_complexity, name), f"complexity re-export mismatch: {name}")

        paid_exports = (
            "BASE_AGENT_ALLOWED_PLACEMENTS",
            "DEFAULT_ACCOUNT_WINDOWS",
            "DELIVERABLE_REVIEW_PLACEMENTS",
            "AccountReading",
            "NodeEgressFacts",
            "PaidRegister",
            "RepoPolicy",
            "StageRegister",
            "_EXTENDED_SUBSCRIPTION_WINDOWS",
            "_ORCA_OAUTH_ACCOUNT_SOURCE",
            "_PAID_UNKNOWN_FALLBACK_GROUPS",
            "_UNSET",
            "_WINDOW_STORAGE_ALIASES",
            "_account_family_for_model",
            "_account_source_matches_lane",
            "_agy_window_value",
            "_denied_placements_for_repo",
            "_exhausted_empty_paid",
            "_exhausted_empty_reading",
            "_index_raw_reading_rows",
            "_invalid_lanes_excluded",
            "_is_invalid_oauth_lane",
            "_is_oauth_shadow_row",
            "_is_trusted_local_oauth_lane",
            "_key_allow_match",
            "_key_allowed",
            "_key_exclusion_reason",
            "_lane_requires_balance",
            "_lane_subscription_spec",
            "_lane_subscription_windows",
            "_oauth_shadow_lanes",
            "_paid_allow_matches",
            "_paid_gate_blocked",
            "_paid_lane_launch_model",
            "_parse_accounts_by_row",
            "_placement_banned",
            "_remaining_window",
            "_repo_denied_placements",
            "_repo_egress",
            "_resolve_orca_remote_config",
            "_review_placement_deliverable",
            "_routing_window_spec",
            "_schema_view",
            "_subscription_windows_without_nulls",
            "_trusted_group_members",
            "_unknown_subscription_allowed_windows",
            "_unknown_subscription_reading",
            "_window_allowed",
            "_window_spec_for_account",
            "_window_storage_key",
            "_window_value",
            "may_choose_paid",
            "may_egress",
            "parse_accounts",
            "parse_node_egress",
            "parse_paid_register",
            "parse_repo_policy",
            "parse_stage_register",
            "parse_windows_spec",
            "preflight_lanes_config",
            "remote_dispatch_exclusion",
        )
        for name in paid_exports:
            self.assertIs(getattr(route, name), getattr(route_paid, name), f"paid re-export mismatch: {name}")

    def test_weekly_behind_removed_with_zero_references(self) -> None:
        self.assertFalse(hasattr(route, "_weekly_behind"))
        self.assertFalse(hasattr(route_complexity, "_weekly_behind"))
        self.assertFalse(hasattr(route_paid, "_weekly_behind"))

        this_file = Path(__file__).resolve()
        needle = "_weekly_" + "behind"
        hits = []
        for root in (REPO_ROOT / "src", TESTS_DIR):
            for py_path in root.rglob("*.py"):
                if py_path.resolve() == this_file:
                    continue
                if needle in py_path.read_text(encoding="utf-8", errors="ignore"):
                    hits.append(str(py_path.relative_to(REPO_ROOT)))
        self.assertEqual(hits, [], f"unexpected references to dead helper: {hits}")

    def test_route_py_line_count_regression_guard(self) -> None:
        route_loc = len((SRC_DIR / "route.py").read_text(encoding="utf-8").splitlines())
        complexity_loc = len((SRC_DIR / "route_complexity.py").read_text(encoding="utf-8").splitlines())
        paid_loc = len((SRC_DIR / "route_paid.py").read_text(encoding="utf-8").splitlines())

        self.assertLess(route_loc, _ROUTE_LOC_GUARD, f"route.py too large: {route_loc} >= {_ROUTE_LOC_GUARD}")
        self.assertLess(route_loc, _PRE_SPLIT_ROUTE_LOC * 0.65)
        self.assertGreater(complexity_loc, 400)
        self.assertGreater(paid_loc, 400)


class RouteMonkeypatchParityTests(unittest.TestCase):
    def test_route_complexity_honors_patches_on_route(self) -> None:
        # 1. default_catalog_path patch on route is honored in _load_catalog_data / model_tier_from_catalog
        with tempfile.TemporaryDirectory(prefix="workro-w7-2-cat-") as tmp:
            tmp_dir = Path(os.path.realpath(tmp))
            cat_file = tmp_dir / "model-info.json"
            cat_file.write_text(
                json.dumps([
                    {
                        "model": "synth-model",
                        "effort": "medium",
                        "tier": "M",
                        "best_for": ["implement"],
                        "avoid_for": [],
                        "evidence": [],
                    }
                ]),
                encoding="utf-8",
            )
            with mock.patch.object(route, "default_catalog_path", return_value=cat_file):
                route._CATALOG_TIER_CACHE.clear()
                self.assertEqual(route_complexity.model_tier_from_catalog("synth-model", effort="medium"), "M")
                route._CATALOG_TIER_CACHE.clear()

        # 2. is_allowed_rating_source patch on route is honored in deepseek_1214_version_evidence_ok
        ds_entries = [{
            "model": "deepseek-v3.2",
            "family": "deepseek",
            "effort": "medium",
            "status": "current",
            "checkpoint": "1214",
            "evidence": [{
                "checkpoint": "1214",
                "benchmark": "bench",
                "metric": "pass@1",
                "value": 80,
                "url": "https://example.test",
                "checked": "2026-12-14",
            }],
        }]
        self.assertTrue(route_complexity.deepseek_1214_version_evidence_ok(ds_entries, "deepseek-v3.2", "medium"))
        with mock.patch.object(route, "is_allowed_rating_source", return_value=False):
            self.assertFalse(route_complexity.deepseek_1214_version_evidence_ok(ds_entries, "deepseek-v3.2", "medium"))

        # 3. _SMALL_FIX_MAX_LINES patch on route is honored in _small_fix_task
        node = {"est_lines": 30, "owned_files": ["src/workro/sample.py"]}
        self.assertTrue(route_complexity._small_fix_task(node, "small", "S"))
        with mock.patch.object(route, "_SMALL_FIX_MAX_LINES", 20):
            self.assertFalse(route_complexity._small_fix_task(node, "small", "S"))

        # 4. _extract_est_lines patch on route is honored in classify_complexity
        cls_node = {"risk": "small", "est_lines": 20, "owned_files": ["src/workro/sample.py"]}
        self.assertEqual(route_complexity.classify_complexity(cls_node), "S")
        with mock.patch.object(route, "_extract_est_lines", return_value=(200, True)):
            self.assertEqual(route_complexity.classify_complexity(cls_node), "M")

        # 5. _window_value patch on route is honored in _expiring_first_key and _weekly_band
        now_dt = datetime(2026, 12, 31, 0, 0, 0, tzinfo=timezone.utc)
        acct = {"paid": False, "windows": {"7d": 50}, "reset_at": "2026-12-31T01:00:00Z"}
        self.assertEqual(route_complexity._expiring_first_key(acct, now_dt, None, False), (0, 3600.0))
        with mock.patch.object(route, "_window_value", return_value=None):
            self.assertEqual(route_complexity._expiring_first_key(acct, now_dt, None, False), (2, 3600.0))

        # 6. Direct submodule patch still works when route is unpatched
        with mock.patch.object(route_complexity, "_SMALL_FIX_MAX_LINES", 10):
            self.assertFalse(route_complexity._small_fix_task(node, "small", "S"))

    def test_route_paid_honors_patches_on_route(self) -> None:
        # 1. may_choose_paid patch on route is honored inside _paid_gate_blocked
        routing = {
            "groups": {"grp-a": ["openai"]},
            "group_members": {"grp-a": ["sub-1"]},
            "paid_accounts": {"grp-a": ["paid-1"]},
        }
        paid_item = route_paid.AccountReading("codex", "paid-1", "openai", "grp-a", True, "enough", (("5h", 80),))
        sub_item = route_paid.AccountReading("codex", "sub-1", "openai", "grp-a", False, "exhausted", (("5h", 0), ("7d", 0)))
        paid_reg = route_paid.PaidRegister((("grp-a", ("paid-1",)),))
        win_spec = ((("5h", "7d"), ("30d",)), ((), ("5h", "7d", "30d")))
        with mock.patch.object(route, "may_choose_paid", return_value=True) as spy_paid:
            blocked = route_paid._paid_gate_blocked(
                paid_item, (paid_item, sub_item), (), "grp-a",
                routing, paid_reg, win_spec, None, [], set(), {},
            )
        self.assertFalse(blocked)
        spy_paid.assert_called_once()

        # 2. _PAID_UNKNOWN_FALLBACK_GROUPS patch on route is honored inside may_choose_paid
        unk_sub = route_paid.AccountReading("codex", "sub-1", "openai", "grp-a", False, "unknown", ())
        self.assertFalse(
            route_paid.may_choose_paid(paid_item, (paid_item, unk_sub), ("sub-1",), paid_reg, win_spec, routing["groups"])
        )
        with mock.patch.object(route, "_PAID_UNKNOWN_FALLBACK_GROUPS", frozenset({"grp-a"})):
            self.assertTrue(
                route_paid.may_choose_paid(paid_item, (paid_item, unk_sub), ("sub-1",), paid_reg, win_spec, routing["groups"])
            )

        # 3. DELIVERABLE_REVIEW_PLACEMENTS and BASE_AGENT_ALLOWED_PLACEMENTS patches on route
        lane = {"id": "l1", "agent": "claude", "placement": "claude_cloud"}
        self.assertTrue(route_paid._review_placement_deliverable(lane, None))
        with mock.patch.object(route, "DELIVERABLE_REVIEW_PLACEMENTS", frozenset({"local"})):
            self.assertFalse(route_paid._review_placement_deliverable(lane, None))

        self.assertFalse(route_paid._placement_banned("claude", "claude_cloud", {}))
        with mock.patch.object(route, "BASE_AGENT_ALLOWED_PLACEMENTS", {"claude": frozenset({"local"})}):
            self.assertTrue(route_paid._placement_banned("claude", "claude_cloud", {}))

        # 4. load_repo_policy & datetime patches on route are honored in _repo_egress and preflight_lanes_config
        with tempfile.TemporaryDirectory(prefix="workro-w7-2-preflight-") as tmp:
            cfg_dir = Path(os.path.realpath(tmp))
            lanes_doc = {
                "stages": [{"name": "impl", "placement_constraint": "any"}],
                "lanes": [{
                    "id": "cloud-lane",
                    "placement": "claude_cloud",
                    "agent": "claude",
                    "status": "live",
                    "entry": "cli",
                    "submit_point": "submitted",
                    "probe": "ok",
                    "key": "direct",
                    "reject_codes": [1],
                    "paused_until": "2026-12-31T02:00:00Z",
                }],
            }
            (cfg_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")
            fake_policy = {"version": 1, "repos": {"demo/repo": {"egress": "allow"}}}

            class FakeDatetime(datetime):
                @classmethod
                def now(cls, tz=None):
                    return datetime(2026, 12, 31, 1, 0, 0, tzinfo=timezone.utc)

            with mock.patch.object(route, "load_repo_policy", return_value=fake_policy) as spy_pol, \
                    mock.patch.object(route, "datetime", FakeDatetime):
                err = route_paid.preflight_lanes_config(
                    cfg_dir, repo="demo/repo", placement_constraint="lane:cloud-lane"
                )
            self.assertIsNotNone(err)
            self.assertIn("lane_paused", err)
            spy_pol.assert_called()

        # 5. Direct submodule patch still works when route is unpatched
        with mock.patch.object(route_paid, "DELIVERABLE_REVIEW_PLACEMENTS", frozenset({"local"})):
            self.assertFalse(route_paid._review_placement_deliverable(lane, None))


if __name__ == "__main__":
    unittest.main()
