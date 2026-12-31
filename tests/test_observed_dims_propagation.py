"""Comprehensive tests for observation-only task dimensions propagation and zero live routing drift.

Covers:
- Schema validation in ``workro.schema`` (``OBSERVED_WORK_KINDS``, ``OBSERVED_WORK_KINDS_SCHEMA``,
  ``SHADOW_ROUTING``, ``ROUTING``, ``NODE``) and ``workro.cli.HANDOVER``
- Propagation and sanitization in ``workro.intake_split``
- Validation, spec emission, and batch flag forwarding in ``workro.plan_check``
- CLI flag parsing/validation in ``bin/workro-run``, handover enrichment in ``workro.slot_hold``,
  and persistence/projection in ``workro.cli``
- End-to-end propagation across the full pipeline
- Legacy, single-task order, direct order, resume, and rework compatibility
- Explicit proof of zero live routing drift (``classify_complexity`` and ``route.route``)
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import runpy
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests.cli_harness import CliFlowMixin, write_synthetic_repo_policy
from tests.replay_helpers import REPLAY_READINGS_MAP
from tests.test_route_implement_ranking import (
    NOW,
    _build_real_env,
    _impl_node,
    _live_lane,
    _load_real_configs,
)
from tests.test_s9_s_tier_fast_lane import ALL_LANES, LANE_CAPS, PLANE_CAPS, _accounts
from tests._helpers_workro_run import _isolated_checkout
from tests.test_workro_run_intake import STUB_ORCA_TEMPLATE, STUB_WORKRO_TEMPLATE, _init_git_repo, _write_exec
from workro import cli, dispatch, intake_split, ledger, orca_probe, plan_check, policy, route, schema, slot_hold

REPO_ROOT = Path(os.path.realpath(str(Path(__file__).resolve().parent.parent)))
SRC_DIR = REPO_ROOT / "src"
DRIVER = REPO_ROOT / "bin" / "workro-run"

EXPECTED_OBSERVED_WORK_KINDS = frozenset({
    "frontend",
    "plugin",
    "multi_file",
    "host_verify",
    "backend",
    "docs_config",
    "tests",
    "infra_ops",
})
EXPECTED_LIVE_WORK_KINDS = frozenset({"frontend", "plugin", "multi_file", "host_verify"})


def _base_node(**extra):
    node = {
        "repo": "acme/app",
        "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
        "type": "implement",
        "risk": "small",
    }
    node.update(extra)
    return node


def _base_handover(**extra):
    ho = {
        "item_ref": "acme-impl-1",
        "repo": "acme/app",
        "acceptance": ["PYTHONPATH=src python3 -B -m unittest"],
        "handed_at": "2026-06-01T00:00:00Z",
        "kind": "implement",
        "data_level": "normal",
        "risk_tier": "small",
        "source": {"plan_sha256": "a" * 64, "approval": "workro-run:acme-1"},
        "owned_files": ["src/app.py"],
        "base_sha": "b" * 40,
    }
    ho.update(extra)
    return ho


def _base_rating(**extra):
    rating = {
        "id": "impl-codex",
        "source": "owner line",
        "task_type": "implement",
        "agent": "codex",
        "family": "openai",
        "group": "openai",
        "model": "gpt-5.4",
        "effort": "high",
        "priority": 0,
    }
    rating.update(extra)
    return rating


def _base_routing(**extra):
    doc = {
        "ratings": [_base_rating()],
        "groups": {"openai": ["openai"]},
        "group_members": {"openai": ["acct-a1"]},
    }
    doc.update(extra)
    return doc


def _plan_task(task_id: str, allowed_files: list[str], **extra) -> dict:
    task = {
        "id": task_id,
        "title": f"Update {task_id}",
        "task_prompt": f"Change only the files owned by {task_id}.",
        "allowed_files": list(allowed_files),
        "verify": ["python3 -c 'assert True'"],
        "risk": "small",
        "depends_on": [],
    }
    task.update(extra)
    return task


def _git_env(home: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "HOME": home,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    })
    return env


class SchemaAndHandoverValidationTests(unittest.TestCase):
    def test_observed_work_kinds_exact_allowlist_and_live_unchanged(self) -> None:
        self.assertEqual(schema.OBSERVED_WORK_KINDS, EXPECTED_OBSERVED_WORK_KINDS)
        self.assertEqual(len(schema.OBSERVED_WORK_KINDS), 8)
        self.assertEqual(schema.ALLOWED_WORK_KINDS, EXPECTED_LIVE_WORK_KINDS)

        for kind in sorted(EXPECTED_OBSERVED_WORK_KINDS):
            with self.subTest(single_kind=kind):
                self.assertTrue(schema.validate([kind], schema.OBSERVED_WORK_KINDS_SCHEMA))
                self.assertTrue(schema.validate(_base_node(observed_work_kinds=[kind]), schema.NODE))
                self.assertTrue(schema.validate(_base_handover(observed_work_kinds=[kind]), cli.HANDOVER))

        all_eight = sorted(EXPECTED_OBSERVED_WORK_KINDS)
        self.assertTrue(schema.validate(all_eight, schema.OBSERVED_WORK_KINDS_SCHEMA))
        self.assertTrue(schema.validate(_base_node(observed_work_kinds=all_eight), schema.NODE))
        self.assertTrue(schema.validate(_base_handover(observed_work_kinds=all_eight), cli.HANDOVER))

        # Live WORK_KINDS still rejects observed-only values like backend/tests/docs_config/infra_ops.
        for obs_only in ("backend", "docs_config", "tests", "infra_ops"):
            with self.subTest(obs_only_in_live=obs_only):
                self.assertFalse(schema.validate([obs_only], schema.WORK_KINDS))
                self.assertFalse(schema.validate(_base_node(work_kinds=[obs_only]), schema.NODE))

    def test_observed_work_kinds_rejects_invalid_shapes_and_values(self) -> None:
        invalid_cases = [
            ["unknown"],
            ["security"],
            ["BACKEND"],
            ["backend", "unknown"],
            ["backend", "backend"],
            ["frontend", "tests", "frontend"],
            [],
            "backend",
            ("backend",),
            {"backend"},
            {"kind": "backend"},
            None,
            123,
            True,
            [" backend"],
            ["backend "],
            [" backend "],
            ["\tbackend"],
            ["backend\n"],
            [""],
            ["   "],
            [None],
            [1],
        ]
        for bad in invalid_cases:
            with self.subTest(bad=bad):
                self.assertFalse(schema.validate(bad, schema.OBSERVED_WORK_KINDS_SCHEMA))
                self.assertFalse(schema.validate(_base_handover(observed_work_kinds=bad), cli.HANDOVER))
                # Live schema.NODE keeps observed_work_kinds permissive so route._EXTENDED_NODE
                # never rejects a live node or changes cloud egress due to malformed metadata.
                self.assertTrue(schema.validate(_base_node(observed_work_kinds=bad), schema.NODE))

    def test_observed_est_lines_accepts_nonneg_ints_and_rejects_invalid(self) -> None:
        for valid in (0, 12, 500, schema.MAX_OBSERVED_EST_LINES):
            with self.subTest(valid=valid):
                self.assertTrue(schema.validate(valid, schema.OBSERVED_EST_LINES_SCHEMA))
                self.assertTrue(schema.validate(_base_node(observed_est_lines=valid), schema.NODE))
                self.assertTrue(schema.validate(_base_handover(observed_est_lines=valid), cli.HANDOVER))

        for bad in (-1, -50, schema.MAX_OBSERVED_EST_LINES + 1, True, False, 0.0, 1.5, "10", "0", "", None, [10], {"lines": 10}):
            with self.subTest(bad=bad):
                self.assertFalse(schema.validate(bad, schema.OBSERVED_EST_LINES_SCHEMA))
                self.assertFalse(schema.validate(_base_handover(observed_est_lines=bad), cli.HANDOVER))
                # Live schema.NODE keeps observed_est_lines permissive so route._EXTENDED_NODE
                # never rejects a live node due to malformed observation metadata.
                self.assertTrue(schema.validate(_base_node(observed_est_lines=bad), schema.NODE))

    def test_routing_shadow_routing_schema_valid_and_invalid(self) -> None:
        valid_blocks = [
            {"enabled": True, "until": "2026-12-31"},
            {"enabled": False, "until": "2026-06-30T00:00:00Z"},
            {"enabled": True, "until": "2026-12-31", "timeout_ms": 0},
            {"enabled": True, "until": "2026-12-31", "timeout_ms": 250},
            {"enabled": False, "until": "2026-12-31", "timeout_ms": 5000},
        ]
        for block in valid_blocks:
            with self.subTest(valid_shadow=block):
                self.assertTrue(schema.validate(block, schema.SHADOW_ROUTING))
                routing = _base_routing(shadow_routing=block)
                self.assertTrue(schema.validate(routing, schema.ROUTING))
                self.assertTrue(schema.validate(routing, route._EXTENDED_ROUTING))

        invalid_blocks = [
            {},
            {"enabled": True},
            {"until": "2026-12-31"},
            {"enabled": "true", "until": "2026-12-31"},
            {"enabled": 1, "until": "2026-12-31"},
            {"enabled": None, "until": "2026-12-31"},
            {"enabled": True, "until": ""},
            {"enabled": True, "until": "   "},
            {"enabled": True, "until": " 2026-12-31 "},
            {"enabled": True, "until": 20261231},
            {"enabled": True, "until": None},
            {"enabled": True, "until": "2026-12-31", "timeout_ms": -1},
            {"enabled": True, "until": "2026-12-31", "timeout_ms": True},
            {"enabled": True, "until": "2026-12-31", "timeout_ms": False},
            {"enabled": True, "until": "2026-12-31", "timeout_ms": 1.5},
            {"enabled": True, "until": "2026-12-31", "timeout_ms": "100"},
            {"enabled": True, "until": "2026-12-31", "timeout_ms": None},
            {"enabled": True, "until": "2026-12-31", "unknown_key": 1},
            {"enabled": True, "until": "2026-12-31", "timeout_ms": 100, "extra": True},
            None,
            True,
            "enabled",
            ["enabled"],
        ]
        for bad in invalid_blocks:
            with self.subTest(invalid_shadow=bad):
                self.assertFalse(schema.validate(bad, schema.SHADOW_ROUTING))
                # Live schema.ROUTING / _EXTENDED_ROUTING stay permissive for shadow_routing
                # so malformed shadow config never causes live routing drift; shadow_route.py
                # validates shadow_routing strictly and fails closed.
                routing = _base_routing(shadow_routing=bad)
                self.assertTrue(schema.validate(routing, schema.ROUTING))
                self.assertTrue(schema.validate(routing, route._EXTENDED_ROUTING))

    def test_backward_compatibility_without_new_fields(self) -> None:
        self.assertTrue(schema.validate(_base_routing(), schema.ROUTING))
        self.assertTrue(schema.validate(_base_rating(), schema.RATING))
        self.assertTrue(schema.validate(_base_node(), schema.NODE))
        self.assertTrue(schema.validate(_base_handover(), cli.HANDOVER))

        # Live fields alongside observed fields both remain valid.
        both_node = _base_node(
            work_kinds=["frontend"],
            size={"estimate_lines": 50},
            observed_work_kinds=["backend", "tests"],
            observed_est_lines=120,
        )
        self.assertTrue(schema.validate(both_node, schema.NODE))
        both_ho = _base_handover(
            est_lines=50,
            observed_work_kinds=["backend", "tests"],
            observed_est_lines=120,
        )
        self.assertTrue(schema.validate(both_ho, cli.HANDOVER))


class IntakeSplitPropagationTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-obs-split-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.repo = self.root / "repo"
        home = self.root / "home"
        home.mkdir()
        env = _git_env(str(home))

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-c", "gc.auto=0", "-c", "user.useConfigOnly=false", "-c", "user.email=", *args],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout

        git("init", "-q", str(self.repo))
        files = {
            "src/app.py": "def run():\n    return 1\n",
            "src/helper.py": "def help_fn():\n    return 2\n",
            "tests/test_app.py": "import unittest\n",
        }
        for rel, content in files.items():
            p = self.repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        git("-C", str(self.repo), "add", "--", *sorted(files))
        git("-C", str(self.repo), "commit", "-q", "-m", "fixture")
        self.base = git("-C", str(self.repo), "rev-parse", "HEAD").strip()

        self.goal = self.root / "goal.md"
        self.goal.write_text(
            "# Goal\n\nUpdate app and helper independently.\nKeep interfaces unchanged.\n",
            encoding="utf-8",
        )
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        write_synthetic_repo_policy(
            self.config_dir,
            "acme/app",
            entry={"local_only": False, "repo_class": "normal"},
        )
        patcher = mock.patch.dict(
            os.environ,
            {"WORKRO_CONFIG_DIR": str(self.config_dir), "WORKRO_STATE_DIR": str(self.root / "state")},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run_split(self, plan: dict, out_dir: Path, *, goal_path: Path | None = None, risk: str = "small") -> list[Path]:
        decision = {"placement": "local", "lane_id": "fixture-lane", "agent": "fixture-agent", "model": "fixture-model", "effort": "high"}
        return intake_split.split_goal(
            goal_path or self.goal,
            self.repo,
            self.base,
            out_dir,
            route_fn=lambda _node: dict(decision),
            reply_source=lambda _brief, _node, _dec: json.dumps(plan),
            risk=risk,
            repo_id="acme/app",
        )

    def test_parse_plan_reply_preserves_valid_and_omits_absent(self) -> None:
        plan_with = {
            "tasks": [
                _plan_task(
                    "t1",
                    ["src/app.py"],
                    observed_work_kinds=["backend", "tests"],
                    observed_est_lines=42,
                ),
                _plan_task("t2", ["src/helper.py"]),
            ]
        }
        parsed = intake_split.parse_plan_reply(json.dumps(plan_with))
        t1, t2 = parsed["tasks"]
        self.assertEqual(t1["observed_work_kinds"], ["backend", "tests"])
        self.assertEqual(t1["observed_est_lines"], 42)
        self.assertNotIn("est_lines", t1)
        self.assertNotIn("work_kinds", t1)
        self.assertNotIn("observed_work_kinds", t2)
        self.assertNotIn("observed_est_lines", t2)

        # Boundary: observed_est_lines=0 is valid.
        parsed_zero = intake_split.parse_plan_reply(
            json.dumps({"tasks": [_plan_task("t0", ["src/app.py"], observed_est_lines=0)]})
        )
        self.assertEqual(parsed_zero["tasks"][0]["observed_est_lines"], 0)

    def test_parse_plan_reply_and_check_candidate_drop_invalid_safely_per_field(self) -> None:
        bad_kinds = [["unknown"], ["backend", "backend"], [], "backend", [" backend "], None]
        for bad in bad_kinds:
            with self.subTest(bad_observed_work_kinds=bad):
                plan = {
                    "tasks": [
                        _plan_task(
                            "t1",
                            ["src/app.py"],
                            observed_work_kinds=bad,
                            observed_est_lines=30,
                        )
                    ]
                }
                parsed = intake_split.parse_plan_reply(json.dumps(plan))
                self.assertNotIn("observed_work_kinds", parsed["tasks"][0])
                self.assertEqual(parsed["tasks"][0]["observed_est_lines"], 30)

        bad_lines = [-1, True, False, 1.5, "10", None]
        for bad in bad_lines:
            with self.subTest(bad_observed_est_lines=bad):
                plan = {
                    "tasks": [
                        _plan_task(
                            "t1",
                            ["src/app.py"],
                            est_lines=25,
                            observed_work_kinds=["backend"],
                            observed_est_lines=bad,
                        )
                    ]
                }
                original = copy.deepcopy(plan)
                cand, _ = intake_split._check_candidate(plan, "acme/app", "normal", str(self.repo), self.base)
                self.assertEqual(cand["tasks"][0]["observed_work_kinds"], ["backend"])
                self.assertNotIn("observed_est_lines", cand["tasks"][0])
                self.assertEqual(cand["tasks"][0]["est_lines"], 25)
                # Never mutates caller input.
                self.assertEqual(plan, original)

    def test_split_goal_preserves_observed_fields_and_keeps_legacy_unchanged(self) -> None:
        plan = {
            "tasks": [
                _plan_task(
                    "t1",
                    ["src/app.py"],
                    est_lines=25,
                    observed_work_kinds=["backend", "docs_config"],
                    observed_est_lines=88,
                ),
                _plan_task("t2", ["src/helper.py"], est_lines=12),
            ]
        }
        out = self.root / "out-split"
        paths = self._run_split(plan, out)
        self.assertEqual([p.name for p in paths], ["t1.json", "t2.json"])
        spec1 = json.loads((out / "t1.json").read_text(encoding="utf-8"))
        spec2 = json.loads((out / "t2.json").read_text(encoding="utf-8"))
        self.assertEqual(spec1["observed_work_kinds"], ["backend", "docs_config"])
        self.assertEqual(spec1["observed_est_lines"], 88)
        self.assertEqual((spec1["est_lines"], spec2["est_lines"]), (25, 12))
        for live_key in ("work_kinds", "size", "min_tier"):
            self.assertNotIn(live_key, spec1)
        self.assertEqual(spec1["risk"], "small")
        self.assertNotIn("observed_work_kinds", spec2)
        self.assertNotIn("observed_est_lines", spec2)

    def test_split_goal_single_task_order_and_direct_order_compatibility(self) -> None:
        # Single-task complete order going through _keep_order_text preserves model's observed fields
        # and its live est_lines when the Size line is absent.
        order_goal = self.root / "order.md"
        order_goal.write_text(
            "Tier: small. Repo: acme/app.\n"
            "Allowed files: src/app.py\n"
            "Verify: python3 -c 'assert True'\n"
            "Title: Small synthetic fix\n\n"
            "Adjust the return value in app.\n",
            encoding="utf-8",
        )
        model_plan = {
            "tasks": [
                _plan_task(
                    "order-1",
                    ["src/app.py"],
                    est_lines=25,
                    observed_work_kinds=["backend"],
                    observed_est_lines=15,
                )
            ]
        }
        out_kept = self.root / "out-kept"
        paths = self._run_split(model_plan, out_kept, goal_path=order_goal, risk="small")
        self.assertEqual([p.name for p in paths], ["order-1.json"])
        spec = json.loads(paths[0].read_text(encoding="utf-8"))
        self.assertEqual(spec["observed_work_kinds"], ["backend"])
        self.assertEqual(spec["observed_est_lines"], 15)
        self.assertEqual(spec["est_lines"], 25)
        self.assertNotIn("work_kinds", spec)

        # Without a Size line the order goes to the model. With one it passes through with live est_lines
        # and still does not invent observed fields.
        self.assertIsNone(intake_split.parse_order(order_goal.read_bytes(), repo_id="acme/app", risk="small"))
        sized_goal = order_goal.read_text(encoding="utf-8") + "Size: about 25 lines\n"
        parsed_order = intake_split.parse_order(sized_goal.encode("utf-8"), repo_id="acme/app", risk="small")
        self.assertIsNotNone(parsed_order)
        self.assertEqual(parsed_order["tasks"][0]["est_lines"], 25)
        self.assertNotIn("observed_work_kinds", parsed_order["tasks"][0])
        self.assertNotIn("observed_est_lines", parsed_order["tasks"][0])
        out_direct = self.root / "out-direct"
        published = intake_split.publish_order(parsed_order, self.repo, self.base, out_direct, repo_id="acme/app")
        self.assertIsNotNone(published)
        direct_spec = json.loads(published[0].read_text(encoding="utf-8"))
        self.assertEqual(direct_spec["est_lines"], 25)
        self.assertNotIn("observed_work_kinds", direct_spec)
        self.assertNotIn("observed_est_lines", direct_spec)


class PlanCheckPropagationTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-obs-plan-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))

    def test_emit_task_specs_validates_copies_and_omits(self) -> None:
        out_valid = self.root / "valid"
        plan = {
            "tasks": [
                _plan_task(
                    "with-obs",
                    ["src/a.py"],
                    observed_work_kinds=["infra_ops", "backend", "tests"],
                    observed_est_lines=0,
                ),
                _plan_task("without-obs", ["src/b.py"]),
                _plan_task(
                    "with-both",
                    ["src/c.py"],
                    est_lines=40,
                    observed_work_kinds=["multi_file"],
                    observed_est_lines=320,
                ),
            ]
        }
        paths = plan_check.emit_task_specs(plan, out_valid)
        by_id = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in paths}

        self.assertEqual(by_id["with-obs"]["observed_work_kinds"], ["infra_ops", "backend", "tests"])
        self.assertEqual(by_id["with-obs"]["observed_est_lines"], 0)
        self.assertNotIn("est_lines", by_id["with-obs"])
        self.assertNotIn("work_kinds", by_id["with-obs"])

        self.assertNotIn("observed_work_kinds", by_id["without-obs"])
        self.assertNotIn("observed_est_lines", by_id["without-obs"])

        self.assertEqual(by_id["with-both"]["est_lines"], 40)
        self.assertEqual(by_id["with-both"]["observed_work_kinds"], ["multi_file"])
        self.assertEqual(by_id["with-both"]["observed_est_lines"], 320)

    def test_plan_check_rejects_invalid_observed_fields_in_emit_and_check_parallel(self) -> None:
        invalid_kinds = [["unknown"], ["backend", "backend"], [], "backend", [" backend"], ["backend "], None]
        for bad in invalid_kinds:
            with self.subTest(emit_bad_kinds=bad):
                with self.assertRaisesRegex(ValueError, "observed_work_kinds"):
                    plan_check.emit_task_specs(
                        {"tasks": [_plan_task("t1", ["src/a.py"], observed_work_kinds=bad)]},
                        self.root / "bad-out",
                    )
                with self.assertRaisesRegex(ValueError, "observed_work_kinds"):
                    plan_check.check_parallel([
                        {"id": "t1", "allowed_files": ["src/a.py"], "observed_work_kinds": bad}
                    ])

        invalid_lines = [-1, True, False, 1.5, "10", None]
        for bad in invalid_lines:
            with self.subTest(emit_bad_lines=bad):
                with self.assertRaisesRegex(ValueError, "observed_est_lines"):
                    plan_check.emit_task_specs(
                        {"tasks": [_plan_task("t1", ["src/a.py"], observed_est_lines=bad)]},
                        self.root / "bad-out",
                    )
                with self.assertRaisesRegex(ValueError, "observed_est_lines"):
                    plan_check.check_parallel([
                        {"id": "t1", "allowed_files": ["src/a.py"], "observed_est_lines": bad}
                    ])

        self.assertFalse((self.root / "bad-out").exists())

    def test_run_task_specs_forwards_and_omits_cli_flags_and_rejects_invalid(self) -> None:
        cfg_dir = self.root / "config"
        state_dir = self.root / "state"
        repo_dir = self.root / "repo"
        spec_dir = self.root / "specs"
        for d in (cfg_dir, repo_dir, spec_dir):
            d.mkdir(parents=True, exist_ok=True)
        write_synthetic_repo_policy(cfg_dir, "acme/app", entry={"local_only": False, "repo_class": "normal"})
        (cfg_dir / "local-exec.json").write_text(
            json.dumps({
                "repos": {"acme/app": str(repo_dir)},
                "repo_push_urls": {"acme/app": "https://github.com/acme/app.git"},
                "repo_selectors": {"acme/app": "id:proj_obs_1"},
                "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            }),
            encoding="utf-8",
        )
        (spec_dir / "t1.md").write_text("Task 1\n", encoding="utf-8")
        (spec_dir / "t2.md").write_text("Task 2\n", encoding="utf-8")

        s1 = spec_dir / "t1.json"
        s1.write_text(
            json.dumps({
                "id": "t1",
                "task_file": "t1.md",
                "title": "Task one",
                "allowed_files": ["src/a.py"],
                "verify": ["true"],
                "risk": "small",
                "observed_work_kinds": ["backend", "tests"],
                "observed_est_lines": 55,
            }),
            encoding="utf-8",
        )
        s2 = spec_dir / "t2.json"
        s2.write_text(
            json.dumps({
                "id": "t2",
                "task_file": "t2.md",
                "title": "Task two",
                "allowed_files": ["src/b.py"],
                "verify": ["true"],
                "risk": "small",
            }),
            encoding="utf-8",
        )

        class _InlinePool:
            def __init__(self, max_workers=1):
                self.max_workers = max_workers

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def map(self, fn, items):
                return [fn(item) for item in items]

        captured: list[tuple[argparse.Namespace, list[str]]] = []

        def fake_run_task(args, raw_argv, batch=False):
            captured.append((args, list(raw_argv)))
            return "c" * 40

        def make_args(spec_paths: list[str], run_id: str) -> argparse.Namespace:
            return argparse.Namespace(
                task_spec=spec_paths,
                repo="acme/app",
                data_level="normal",
                config_dir=str(cfg_dir),
                state_dir=str(state_dir),
                risk="small",
                run_id=run_id,
                base_branch="main",
                base_sha=None,
                plan_file=None,
                poll_interval=1.0,
                timeout=60.0,
                implement_placement=None,
                est_lines=None,
                observed_work_kind=None,
                observed_est_lines=None,
                no_rework=False,
                no_auto_merge=True,
                scope_check_off=False,
            )

        with contextlib.redirect_stdout(io.StringIO()):
            ok = plan_check.run_task_specs(
                make_args([str(s1), str(s2)], "obsbatch"),
                ["--repo", "acme/app", "--data-level", "normal", "--task-spec", str(s1), "--task-spec", str(s2)],
                ("normal", "local_only", "phi"),
                DRIVER,
                fake_run_task,
                _InlinePool,
                lambda *_a, **_kw: {},
            )
        self.assertTrue(ok)
        self.assertEqual(len(captured), 2)

        args1, argv1 = captured[0]
        self.assertEqual(args1.observed_work_kind, ["backend", "tests"])
        self.assertEqual(args1.observed_est_lines, 55)
        self.assertIsNone(args1.est_lines)
        self.assertNotIn("--est-lines", argv1)
        kind_flags = [argv1[i + 1] for i in range(len(argv1) - 1) if argv1[i] == "--observed-work-kind"]
        self.assertEqual(kind_flags, ["backend", "tests"])
        est_idx = argv1.index("--observed-est-lines")
        self.assertEqual(argv1[est_idx + 1], "55")

        args2, argv2 = captured[1]
        self.assertIsNone(args2.observed_work_kind)
        self.assertIsNone(args2.observed_est_lines)
        self.assertNotIn("--observed-work-kind", argv2)
        self.assertNotIn("--observed-est-lines", argv2)
        self.assertNotIn("--est-lines", argv2)

        # Invalid observed fields in batch specs fail before launching any worker.
        s_bad_kind = spec_dir / "bad-kind.json"
        s_bad_kind.write_text(
            json.dumps({
                "id": "bad1",
                "task_file": "t1.md",
                "title": "Bad kind",
                "allowed_files": ["src/a.py"],
                "verify": ["true"],
                "observed_work_kinds": ["not_allowed"],
            }),
            encoding="utf-8",
        )
        s_bad_lines = spec_dir / "bad-lines.json"
        s_bad_lines.write_text(
            json.dumps({
                "id": "bad2",
                "task_file": "t1.md",
                "title": "Bad lines",
                "allowed_files": ["src/a.py"],
                "verify": ["true"],
                "observed_est_lines": True,
            }),
            encoding="utf-8",
        )
        captured.clear()
        with self.assertRaisesRegex(ValueError, "observed_work_kinds"):
            plan_check.run_task_specs(
                make_args([str(s_bad_kind)], "badk"),
                [],
                ("normal", "local_only", "phi"),
                DRIVER,
                fake_run_task,
                _InlinePool,
                lambda *_a, **_kw: {},
            )
        with self.assertRaisesRegex(ValueError, "observed_est_lines"):
            plan_check.run_task_specs(
                make_args([str(s_bad_lines)], "badl"),
                [],
                ("normal", "local_only", "phi"),
                DRIVER,
                fake_run_task,
                _InlinePool,
                lambda *_a, **_kw: {},
            )
        self.assertEqual(captured, [])


class WorkroRunAndSlotHoldPropagationTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-obs-driver-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))
        self.repo_key = "acme/app"
        self.proj_id = "proj_obs_run_1"
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.repo_dir = self.tmp / "repo"
        self.base_sha = _init_git_repo(
            self.repo_dir,
            self.home,
            {"src/app.py": "def val():\n    return 1\n", "src/other.py": "X = 1\n"},
        )
        self.writer_wt = self.tmp / "writer-wt"
        self.review_wt = self.tmp / "review-wt"
        self.writer_wt.mkdir()
        self.review_wt.mkdir()
        self.tip_sha = "d" * 40

        self.cfg_dir = self.tmp / "config"
        self.cfg_dir.mkdir()
        self.state_dir = self.tmp / "state"
        self.inbox_dir = self.tmp / "inbox"
        self.inbox_dir.mkdir()
        self.stub_bin = self.tmp / "stub-bin"
        self.stub_bin.mkdir()
        self.orca_log = self.tmp / "orca.log"
        self.workro_log = self.tmp / "workro.log"
        self.orca_state = self.tmp / "orca-state.json"
        self.workro_state = self.tmp / "workro-state.json"

        self.orca_stub = self.stub_bin / "orca"
        _write_exec(
            self.orca_stub,
            STUB_ORCA_TEMPLATE.format(
                python=sys.executable,
                state_file=str(self.orca_state),
                log_file=str(self.orca_log),
            ),
        )
        self.orca_state.write_text(
            json.dumps({
                "proj_id": self.proj_id,
                "repo_path": str(self.repo_dir),
                "inbox_dir": str(self.inbox_dir),
                "help_text": orca_probe.build_fake_worker_start_help(),
            }),
            encoding="utf-8",
        )
        self.workro_state.write_text(
            json.dumps({
                "inbox_dir": str(self.inbox_dir),
                "writer_wt": str(self.writer_wt),
                "review_wt": str(self.review_wt),
                "tip_sha": self.tip_sha,
            }),
            encoding="utf-8",
        )

        self.checkout = self.tmp / "checkout"
        self.checkout.mkdir()
        self.driver = _isolated_checkout(self.checkout)
        _write_exec(
            self.checkout / "bin" / "workro",
            STUB_WORKRO_TEMPLATE.format(
                python=sys.executable,
                src_dir=str(SRC_DIR),
                state_file=str(self.workro_state),
                log_file=str(self.workro_log),
            ),
        )

        write_synthetic_repo_policy(self.cfg_dir, self.repo_key, entry={"local_only": False, "repo_class": "normal"})
        (self.cfg_dir / "local-exec.json").write_text(
            json.dumps({
                "repos": {self.repo_key: str(self.repo_dir)},
                "repo_push_urls": {self.repo_key: f"https://github.com/{self.repo_key}.git"},
                "repo_selectors": {self.repo_key: f"id:{self.proj_id}"},
                "entries": {"orca_cmd": str(self.orca_stub), "git_cmd": "git"},
            }),
            encoding="utf-8",
        )
        (self.cfg_dir / "lanes.json").write_text(
            json.dumps({
                "stages": [
                    {"name": "build", "placement_constraint": "any"},
                    {"name": "review", "placement_constraint": "any"},
                ],
                "lanes": [
                    {
                        "id": "local_orca_worker",
                        "agent": "codex",
                        "account_lane": "codex",
                        "placement": "local",
                        "priority": 1,
                        "key": "direct",
                        "status": "live",
                        "entry": "orca orchestration worker-start",
                        "submit_point": "orca_worker_start_invoked",
                        "reject_codes": [17],
                        "probe": "fixture probe",
                        "source": "plan",
                    }
                ],
            }),
            encoding="utf-8",
        )
        (self.cfg_dir / "routing.json").write_text(
            json.dumps(_base_routing(ratings=[_base_rating(model="gpt-6.2-sol")])),
            encoding="utf-8",
        )
        (self.cfg_dir / "limits.json").write_text(
            json.dumps({
                "freshness_s": {"value": 600, "source": "fixture"},
                "local_workers": {"value": [2, 3], "source": "fixture"},
                "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}},
                "external_procs": {"value": 12, "source": "fixture"},
            }),
            encoding="utf-8",
        )
        readings_map = {k: v for k, v in REPLAY_READINGS_MAP.items() if k != "valid"}
        (self.cfg_dir / "readings-map.json").write_text(json.dumps(readings_map), encoding="utf-8")
        (self.cfg_dir / "accept-policy.json").write_text(
            json.dumps({"repos": {self.repo_key: {"repo": self.repo_key, "verify_commands": ["true"]}}}),
            encoding="utf-8",
        )
        self.task_file = self.tmp / "task.md"
        self.task_file.write_text("Update app safely.\n", encoding="utf-8")

    def _env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        env["HOME"] = str(self.home)
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        env["PYTHONPATH"] = str(SRC_DIR)
        env["ORCA_AGENT_SESSION_ID"] = "sess_obs_1"
        env["ORCA_AGENT_SESSION_SPAWN_TOKEN"] = "tok_obs_1"
        return env

    def _run_driver(self, extra_args: list[str]) -> subprocess.CompletedProcess[str]:
        cmd = [
            str(self.driver),
            "--repo", self.repo_key,
            "--data-level", "normal",
            "--state-dir", str(self.state_dir),
            "--poll-interval", "0.01",
            "--timeout", "10",
            "--no-auto-merge",
            "--scope-check-off",
            *extra_args,
        ]
        return subprocess.run(cmd, env=self._env(), text=True, capture_output=True, check=False, timeout=30)

    def _read_handover(self, nid: str) -> dict:
        return json.loads((self.state_dir / "stub-ho" / f"{nid}.json").read_text(encoding="utf-8"))

    def test_single_task_cli_flags_forward_to_implement_handover_only(self) -> None:
        proc = self._run_driver([
            "--task-file", str(self.task_file),
            "--allowed-file", "src/app.py",
            "--title", "Observed single task",
            "--verify", "true",
            "--run-id", "obs1",
            "--observed-work-kind", "backend",
            "--observed-work-kind", "tests",
            "--observed-est-lines", "42",
        ])
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
        impl_ho = self._read_handover("obs1-impl")
        rev_ho = self._read_handover("obs1-rev")

        self.assertEqual(impl_ho["observed_work_kinds"], ["backend", "tests"])
        self.assertEqual(impl_ho["observed_est_lines"], 42)
        self.assertNotIn("est_lines", impl_ho)
        self.assertNotIn("work_kinds", impl_ho)

        self.assertNotIn("observed_work_kinds", rev_ho)
        self.assertNotIn("observed_est_lines", rev_ho)
        self.assertNotIn("est_lines", rev_ho)

    def test_single_task_cli_without_observed_flags_omits_fields(self) -> None:
        proc = self._run_driver([
            "--task-file", str(self.task_file),
            "--allowed-file", "src/app.py",
            "--title", "Legacy single task",
            "--verify", "true",
            "--run-id", "legacy1",
        ])
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
        impl_ho = self._read_handover("legacy1-impl")
        self.assertNotIn("observed_work_kinds", impl_ho)
        self.assertNotIn("observed_est_lines", impl_ho)
        self.assertNotIn("est_lines", impl_ho)

    def test_single_task_cli_rejects_invalid_observed_flags(self) -> None:
        base = [
            "--task-file", str(self.task_file),
            "--allowed-file", "src/app.py",
            "--title", "Bad flags",
            "--verify", "true",
        ]
        bad_arg_sets = [
            [*base, "--observed-work-kind", "unknown"],
            [*base, "--observed-work-kind", " backend "],
            [*base, "--observed-work-kind", "backend", "--observed-work-kind", "backend"],
            [*base, "--observed-est-lines", "-1"],
            [*base, "--observed-est-lines", "1.5"],
            [*base, "--observed-est-lines", "True"],
            [*base, "--observed-est-lines", "abc"],
        ]
        for args in bad_arg_sets:
            with self.subTest(args=args[-2:]):
                proc = self._run_driver(args)
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse(self.workro_log.exists())

        # Combining observed flags with --task-spec is rejected cleanly.
        spec_path = self.tmp / "spec.json"
        spec_path.write_text(
            json.dumps({"task_file": "task.md", "allowed_files": ["src/app.py"], "title": "Spec", "verify": ["true"]}),
            encoding="utf-8",
        )
        for flag_args in (["--observed-work-kind", "backend"], ["--observed-est-lines", "10"]):
            with self.subTest(batch_with=flag_args):
                proc = self._run_driver(["--task-spec", str(spec_path), *flag_args])
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse(self.workro_log.exists())

    def test_batch_spec_end_to_end_propagates_observed_dims_and_leaves_live_absent(self) -> None:
        s1 = self.tmp / "s1.json"
        s1.write_text(
            json.dumps({
                "id": "s1",
                "task_file": "task.md",
                "title": "Batch observed",
                "allowed_files": ["src/app.py"],
                "verify": ["true"],
                "risk": "small",
                "observed_work_kinds": ["frontend", "tests"],
                "observed_est_lines": 0,
            }),
            encoding="utf-8",
        )
        s2 = self.tmp / "s2.json"
        s2.write_text(
            json.dumps({
                "id": "s2",
                "task_file": "task.md",
                "title": "Batch legacy",
                "allowed_files": ["src/other.py"],
                "verify": ["true"],
                "risk": "small",
            }),
            encoding="utf-8",
        )
        proc = self._run_driver(["--run-id", "obsb", "--task-spec", str(s1), "--task-spec", str(s2)])
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")

        ho1 = self._read_handover("obsb-1-impl")
        rev1 = self._read_handover("obsb-1-rev")
        ho2 = self._read_handover("obsb-2-impl")
        self.assertEqual(ho1["observed_work_kinds"], ["frontend", "tests"])
        self.assertEqual(ho1["observed_est_lines"], 0)
        self.assertNotIn("est_lines", ho1)
        self.assertNotIn("observed_work_kinds", rev1)
        self.assertNotIn("observed_est_lines", rev1)
        self.assertNotIn("observed_work_kinds", ho2)
        self.assertNotIn("observed_est_lines", ho2)

    def test_workro_run_resume_cmd_preserves_observed_flags_and_preflight_ignores_observed_est_lines(self) -> None:
        ns = runpy.run_path(str(DRIVER))
        raw = [
            "--repo", "acme/app",
            "--data-level", "normal",
            "--task-file", "task.md",
            "--allowed-file", "src/app.py",
            "--title", "Synthetic",
            "--observed-work-kind", "backend",
            "--observed-work-kind", "tests",
            "--observed-est-lines", "33",
        ]
        resume = ns["build_resume_cmd"](raw, "obs-resume", str(self.state_dir))
        kind_vals = [resume[i + 1] for i in range(len(resume) - 1) if resume[i] == "--observed-work-kind"]
        self.assertEqual(kind_vals, ["backend", "tests"])
        self.assertEqual(resume[resume.index("--observed-est-lines") + 1], "33")
        self.assertNotIn("--est-lines", resume)

    def test_single_task_cli_keeps_live_est_lines_independent_of_observed(self) -> None:
        proc = self._run_driver([
            "--task-file", str(self.task_file),
            "--allowed-file", "src/app.py",
            "--title", "Live and observed together",
            "--verify", "true",
            "--run-id", "both1",
            "--est-lines", "40",
            "--observed-work-kind", "multi_file",
            "--observed-work-kind", "backend",
            "--observed-est-lines", "900",
        ])
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
        impl_ho = self._read_handover("both1-impl")
        rev_ho = self._read_handover("both1-rev")
        self.assertEqual(impl_ho["est_lines"], 40)
        self.assertEqual(impl_ho["observed_work_kinds"], ["multi_file", "backend"])
        self.assertEqual(impl_ho["observed_est_lines"], 900)
        self.assertNotIn("est_lines", rev_ho)
        self.assertNotIn("observed_work_kinds", rev_ho)
        self.assertNotIn("observed_est_lines", rev_ho)

    def test_prepare_dependency_batch_and_preflighted_validate_observed_fields(self) -> None:
        good_dag = self.tmp / "dag-good.json"
        good_dag.write_text(
            json.dumps({
                "id": "g1",
                "task_file": "task.md",
                "title": "DAG good",
                "allowed_files": ["src/app.py"],
                "verify": ["true"],
                "depends_on": [],
                "observed_work_kinds": ["backend", "tests"],
                "observed_est_lines": 12,
            }),
            encoding="utf-8",
        )
        res = plan_check.prepare_dependency_batch(
            [str(good_dag)],
            self.repo_key,
            dispatch.validate_batch_specs,
            route.parse_run_placement_constraint,
            checkout=self.repo_dir,
        )
        self.assertIsNotNone(res)
        self.assertEqual(res[0]["g1"][2]["observed_work_kinds"], ["backend", "tests"])
        self.assertEqual(res[0]["g1"][2]["observed_est_lines"], 12)

        bad_dag_kind = self.tmp / "dag-bad-kind.json"
        bad_dag_kind.write_text(
            json.dumps({
                "id": "b1",
                "task_file": "task.md",
                "title": "DAG bad kind",
                "allowed_files": ["src/app.py"],
                "verify": ["true"],
                "depends_on": [],
                "observed_work_kinds": ["invalid_kind"],
            }),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "observed_work_kinds"):
            plan_check.prepare_dependency_batch(
                [str(bad_dag_kind)],
                self.repo_key,
                dispatch.validate_batch_specs,
                route.parse_run_placement_constraint,
                checkout=self.repo_dir,
            )

        bad_flat_lines = self.tmp / "flat-bad-lines.json"
        bad_flat_lines.write_text(
            json.dumps({
                "task_file": "task.md",
                "title": "Flat bad lines",
                "allowed_files": ["src/app.py"],
                "verify": ["true"],
                "observed_est_lines": -3,
            }),
            encoding="utf-8",
        )
        batch_args = argparse.Namespace(
            task_spec=[str(bad_flat_lines)],
            repo=self.repo_key,
            data_level="normal",
            config_dir=str(self.cfg_dir),
            state_dir=str(self.state_dir),
            run_id=None,
        )
        with mock.patch.object(cli, "orca_session_env_error", return_value="orca_session_env_missing (synthetic)"):
            with self.assertRaisesRegex(ValueError, "observed_est_lines"):
                cli.run_task_specs_preflighted(
                    batch_args,
                    [],
                    ("normal", "local_only", "phi"),
                    self.driver,
                    lambda *_a, **_kw: None,
                    None,
                    lambda *_a, **_kw: {},
                    self._env(),
                )

    def test_slot_hold_node_driver_copies_observed_fields_for_implement_only(self) -> None:
        # Exercise slot_hold.node_driver directly with both observed_work_kind and fallback observed_work_kinds.
        for attr_name in ("observed_work_kind", "observed_work_kinds"):
            with self.subTest(attr=attr_name):
                sd = self.tmp / f"slot-state-{attr_name}"
                run_dir = sd / "runs" / "r1"
                run_dir.mkdir(parents=True, exist_ok=True)
                history = ledger.Ledger(str(sd))
                recorded_handovers: list[dict] = []

                def fake_run_json(cmd, *_args, **_kwargs):
                    if "intake-handover" in cmd:
                        ho_path = Path(cmd[cmd.index("intake-handover") + 1])
                        recorded_handovers.append(json.loads(ho_path.read_text(encoding="utf-8")))
                        return {"accepted": True}
                    if "plan" in cmd:
                        return {"accepted": True}
                    if "next" in cmd:
                        nid = cmd[0]  # unused
                        return {"claimable": True, "node": recorded_handovers[-1]["item_ref"], "attempt": 1, "fence": 1}
                    if "route" in cmd:
                        return {"routed": True, "placement": "local", "lane_id": "local_orca_worker", "agent": "codex", "model": "gpt-5.4"}
                    if "dispatch" in cmd:
                        return {"status": "completed", "placement": "local"}
                    return {}

                ns_kwargs = {
                    "est_lines": None,
                    "observed_est_lines": 77,
                    "retry_failed": False,
                    "timeout": 10.0,
                    "poll_interval": 0.01,
                    "implement_placement": None,
                    attr_name: ["backend", "infra_ops"],
                }
                a = SimpleNamespace(**ns_kwargs)
                drive = slot_hold.node_driver(
                    a, history, str(self.cfg_dir), {}, ["workro", "--state-dir", str(sd)],
                    ["workro", "status"], ["workro-run"], run_dir, "orca",
                    "r1-impl", [None], {}, run_dir / "review-state.json", 3600.0,
                    SimpleNamespace(review_deadline=None, hook=None), None, False,
                    batch_route_lock=None, review_time_left=lambda: None,
                    fmt_cmd=lambda cmd, _c: " ".join(cmd),
                    fail=lambda msg, *_a: (_ for _ in ()).throw(AssertionError(msg)),
                    run_json=fake_run_json, sh=lambda *_a, **_kw: None,
                    run_ok=lambda *_a, **_kw: "", collect_local=lambda *_a, **_kw: None,
                    pinned_env=lambda: {}, publish_review=lambda: None,
                    writer_revision=lambda: ("b" * 40, ""), clock=lambda: 0.0, sleep=lambda _s: None,
                )
                impl_ho = _base_handover(item_ref="r1-impl")
                rev_ho = _base_handover(item_ref="r1-rev", kind="review", review_role="blind_accept")
                rev_ho.pop("source", None)

                with mock.patch("workro.rework_writer.writer_decision", return_value={"placement": "local", "lane_id": "local_orca_worker", "agent": "codex", "model": "gpt-5.4"}):
                    drive("r1-impl", impl_ho, lambda _att, _pl: "impl spec")
                    drive("r1-rev", rev_ho, lambda _att, _pl: "review spec")

                self.assertEqual(len(recorded_handovers), 2)
                self.assertEqual(recorded_handovers[0]["observed_work_kinds"], ["backend", "infra_ops"])
                self.assertEqual(recorded_handovers[0]["observed_est_lines"], 77)
                self.assertNotIn("est_lines", recorded_handovers[0])
                self.assertNotIn("observed_work_kinds", recorded_handovers[1])
                self.assertNotIn("observed_est_lines", recorded_handovers[1])


class CliProjectionResumeReworkAndZeroDriftTests(CliFlowMixin, unittest.TestCase):
    REPO = "acme/app"

    def setUp(self) -> None:
        super().setUp()
        write_synthetic_repo_policy(
            self.config_dir,
            self.REPO,
            entry={"local_only": False, "repo_class": "normal"},
        )

    def _intake_handover(self, handover: dict) -> tuple[int, list[dict], str]:
        self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
        return self.invoke("intake-handover", str(self.handover_file))

    def test_cli_intake_persists_and_projects_observed_fields_for_implement_only(self) -> None:
        ho = _base_handover(
            item_ref="impl-obs",
            repo=self.REPO,
            base_sha=self.base_sha,
            observed_work_kinds=["backend", "tests"],
            observed_est_lines=64,
        )
        code, rows, err = self._intake_handover(ho)
        self.assertEqual(code, 0, (rows, err))
        code, rows, err = self.invoke("plan", "impl-obs")
        self.assertEqual(code, 0, (rows, err))
        code, rows, err = self.invoke("next")
        self.assertEqual(code, 0, (rows, err))

        # Check persisted ledger handover record preserved both fields via _copy_present.
        events = ledger.Ledger(self.state).read_events()
        ho_event = next(e for e in events if e["type"] == "handover" and e["node"] == "impl-obs")
        persisted = cli._handover_record(ho_event, self.state)
        self.assertEqual(persisted["observed_work_kinds"], ["backend", "tests"])
        self.assertEqual(persisted["observed_est_lines"], 64)
        self.assertNotIn("est_lines", persisted)

        # Route captures the exact projected node passed to route_node.
        with mock.patch.object(cli, "route_node", wraps=cli.route_node) as router:
            code, rows, err = self.route_node("impl-obs")
        self.assertEqual(code, 0, (rows, err))
        projected_node, config = router.call_args.args[:2]
        self.assertEqual(projected_node["observed_work_kinds"], ["backend", "tests"])
        self.assertEqual(projected_node["observed_est_lines"], 64)
        self.assertNotIn("est_lines", projected_node)
        self.assertNotIn("work_kinds", projected_node)
        self.assertNotIn("size", projected_node)
        self.assertNotIn("min_tier", projected_node)
        self.assertEqual(projected_node["risk"], "small")
        # Missing live est_lines MUST stay class L despite observed_est_lines=64!
        self.assertEqual(route.classify_complexity(projected_node, config), "L")

        # Projected observed_work_kinds is a fresh list copy (not aliased to handover_record).
        projected_node["observed_work_kinds"].append("frontend")
        self.assertEqual(persisted["observed_work_kinds"], ["backend", "tests"])

        # Review node projection never pulls observed fields from handover_record.
        rev_node = {"id": "rev-1", "type": "review", "repo": self.REPO, "risk": "small", "stages": [{"name": "review"}]}
        rev_projected = cli._project_node_for_route(
            rev_node,
            {"acceptance": ["ok"], "data_level": "normal", "observed_work_kinds": ["backend"], "observed_est_lines": 10},
            {"repo": self.REPO, "data_level": "normal"},
            config,
        )
        self.assertIsNotNone(rev_projected)
        self.assertNotIn("observed_work_kinds", rev_projected)
        self.assertNotIn("observed_est_lines", rev_projected)

    def test_cli_intake_rejects_invalid_observed_fields_in_handover(self) -> None:
        for bad_extra in (
            {"observed_work_kinds": ["not_valid"]},
            {"observed_work_kinds": ["backend", "backend"]},
            {"observed_work_kinds": []},
            {"observed_est_lines": -5},
            {"observed_est_lines": True},
            {"observed_est_lines": "42"},
        ):
            with self.subTest(bad_extra=bad_extra):
                ho = _base_handover(item_ref="impl-bad", repo=self.REPO, base_sha=self.base_sha, **bad_extra)
                code, rows, _ = self._intake_handover(ho)
                self.assertNotEqual(code, 0, rows)

    def test_resume_and_rework_preserve_observed_fields_without_live_drift(self) -> None:
        ho = _base_handover(
            item_ref="impl-rework",
            repo=self.REPO,
            base_sha=self.base_sha,
            observed_work_kinds=["backend", "host_verify"],
            observed_est_lines=35,
        )
        self.assertEqual(self._intake_handover(ho)[0], 0)
        self.assertEqual(self.invoke("plan", "impl-rework")[0], 0)
        self.assertEqual(self.invoke("next")[0], 0)

        with mock.patch.object(cli, "route_node", wraps=cli.route_node) as router1:
            code1, rows1, _ = self.route_node("impl-rework")
        self.assertEqual(code1, 0, rows1)
        node1 = router1.call_args.args[0]
        self.assertEqual(node1["observed_work_kinds"], ["backend", "host_verify"])
        self.assertEqual(node1["observed_est_lines"], 35)
        self.assertNotIn("est_lines", node1)

        # Simulate attempt 1 failure + rework rejection, then claim attempt 2 and re-route.
        hist = ledger.Ledger(self.state)
        hist.append_many([
            {"type": "submit", "node": "impl-rework", "attempt": 1, "fence": 1, "status": "submitted", "placement": "local", "lane": "local_orca_worker", "family": "openai", "sha": self.base_sha},
            {"type": "receipt", "node": "impl-rework", "attempt": 1, "fence": 1, "status": "completed", "state": "completed", "commit": "c" * 40, "sha": self.base_sha, "family": "openai"},
            {"type": "reject", "node": "impl-rework", "attempt": 1, "fence": 1, "reason": "review_rework", "commit": "c" * 40},
        ])
        code_next, rows_next, err_next = self.invoke("next")
        self.assertEqual(code_next, 0, (rows_next, err_next))
        self.assertEqual(rows_next[0]["attempt"], 2)

        with mock.patch.object(cli, "route_node", wraps=cli.route_node) as router2:
            code2, rows2, err2 = self.route_node("impl-rework")
        self.assertEqual(code2, 0, (rows2, err2))
        node2 = router2.call_args.args[0]
        self.assertEqual(node2["observed_work_kinds"], ["backend", "host_verify"])
        self.assertEqual(node2["observed_est_lines"], 35)
        self.assertNotIn("est_lines", node2)
        self.assertNotIn("work_kinds", node2)

    def test_end_to_end_pipeline_plan_to_projected_route_node(self) -> None:
        # 1. Decompose plan JSON -> intake_split.split_goal -> plan_check.emit_task_specs
        goal = self.root / "e2e-goal.md"
        goal.write_text("# Goal\n\nUpdate src/app.py safely.\n", encoding="utf-8")
        plan_doc = {
            "tasks": [
                _plan_task(
                    "e2e-task",
                    ["src/app.py"],
                    verify=["python3 -c 'assert True'"],
                    observed_work_kinds=["backend", "tests"],
                    est_lines=25,
                    observed_est_lines=45,
                )
            ]
        }
        plan_out = self.root / "e2e-plan"
        decision = {"placement": "local", "lane_id": "local_orca_worker", "agent": "codex", "model": "gpt-5.4", "effort": "high"}
        spec_paths = intake_split.split_goal(
            goal,
            self.repo_dir,
            self.base_sha,
            plan_out,
            route_fn=lambda _node: dict(decision),
            reply_source=lambda _b, _n, _d: json.dumps(plan_doc),
            risk="small",
            repo_id=self.REPO,
        )
        self.assertEqual([p.name for p in spec_paths], ["e2e-task.json"])

        # 2. plan_check.run_task_specs -> forwards CLI flags and Namespace args to workro-run
        from concurrent.futures import ThreadPoolExecutor

        forwarded: list[tuple[argparse.Namespace, list[str]]] = []

        def capture_run_task(args, raw_argv, batch=False):
            forwarded.append((args, list(raw_argv)))
            return "f" * 40

        batch_args = argparse.Namespace(
            task_spec=[str(spec_paths[0])],
            repo=self.REPO,
            data_level="normal",
            config_dir=str(self.config_dir),
            state_dir=self.state,
            risk="small",
            run_id="e2ebatch",
            base_branch="main",
            base_sha=self.base_sha,
            plan_file=None,
            poll_interval=0.1,
            timeout=30.0,
            implement_placement=None,
            est_lines=None,
            observed_work_kind=None,
            observed_est_lines=None,
            no_rework=False,
            no_auto_merge=True,
            scope_check_off=True,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(
                plan_check.run_task_specs(
                    batch_args,
                    ["--repo", self.REPO, "--data-level", "normal", "--task-spec", str(spec_paths[0])],
                    ("normal", "local_only", "phi"),
                    DRIVER,
                    capture_run_task,
                    ThreadPoolExecutor,
                    lambda *_a, **_kw: {},
                )
            )
        task_args, task_argv = forwarded[0]
        self.assertEqual(task_args.observed_work_kind, ["backend", "tests"])
        self.assertEqual(task_args.observed_est_lines, 45)
        self.assertEqual(task_args.est_lines, 25)

        # 3. slot_hold.node_driver enriches handover -> real cli intake-handover -> plan -> next -> route
        run_dir = Path(self.state) / "runs" / "e2ebatch-1"
        run_dir.mkdir(parents=True, exist_ok=True)
        hist = ledger.Ledger(self.state)
        impl_id = "e2ebatch-1-impl"

        def real_cli_run_json(cmd, *_a, **_kw):
            # cmd starts with ["workro", "--state-dir", self.state, subcmd, ...]
            sub_args = cmd[3:]
            if sub_args[0] == "dispatch":
                return {"status": "completed", "placement": "local"}
            if sub_args[0] == "route":
                with mock.patch("workro.cli.readings.snapshot", return_value=self.fresh_snapshot()):
                    code, rows, err = self.invoke(*sub_args)
            else:
                code, rows, err = self.invoke(*sub_args)
            self.assertEqual(code, 0, f"cmd={sub_args} rows={rows} err={err}")
            return rows[0]

        drive = slot_hold.node_driver(
            task_args, hist, str(self.config_dir), {}, ["workro", "--state-dir", self.state],
            ["workro", "status"], ["workro-run"], run_dir, "orca",
            impl_id, [None], {}, run_dir / "review-state.json", 3600.0,
            SimpleNamespace(review_deadline=None, hook=None), None, True,
            batch_route_lock=None, review_time_left=lambda: None,
            fmt_cmd=lambda cmd, _c: " ".join(cmd),
            fail=lambda msg, *_a: (_ for _ in ()).throw(AssertionError(msg)),
            run_json=real_cli_run_json, sh=lambda *_a, **_kw: None,
            run_ok=lambda *_a, **_kw: "", collect_local=lambda *_a, **_kw: None,
            pinned_env=lambda: {}, publish_review=lambda: None,
            writer_revision=lambda: (self.base_sha, ""), clock=lambda: 0.0, sleep=lambda _s: None,
        )
        base_ho = _base_handover(
            item_ref=impl_id,
            repo=self.REPO,
            base_sha=self.base_sha,
            owned_files=list(task_args.allowed_file),
            acceptance=list(task_args.verify),
        )
        with mock.patch.object(cli, "route_node", wraps=cli.route_node) as router:
            placement = drive(impl_id, base_ho, lambda _att, _pl: "e2e spec")
        self.assertEqual(placement, "local")
        projected, config = router.call_args.args[:2]
        self.assertEqual(projected["observed_work_kinds"], ["backend", "tests"])
        self.assertEqual(projected["observed_est_lines"], 45)
        self.assertEqual(projected["est_lines"], 25)
        self.assertNotIn("work_kinds", projected)
        self.assertNotIn("size", projected)
        self.assertNotIn("min_tier", projected)
        self.assertEqual(projected["risk"], "small")
        # The live estimate alone sets the class. Without it the observed one changes nothing.
        self.assertEqual(route.classify_complexity(projected, config), "S")
        del projected["est_lines"]
        self.assertEqual(route.classify_complexity(projected, config), "L")


class ZeroLiveRoutingDriftProofTests(unittest.TestCase):
    def setUp(self) -> None:
        self.docs = _load_real_configs()

    def _route_env(self, *, shadow_routing=None):
        lanes = [_live_lane(self.docs["lanes"]["lanes"], lid) for lid in ALL_LANES]
        _, config, snapshot = _build_real_env(
            self.docs,
            lanes=lanes,
            accounts=_accounts(grok_exhausted=False),
            plane_caps=PLANE_CAPS,
            lane_caps={lid: LANE_CAPS[lid] for lid in ALL_LANES},
            local_workers=[2, 3],
        )
        if shadow_routing is not None:
            config["routing"]["shadow_routing"] = shadow_routing
        return config, snapshot

    def test_observed_fields_never_create_or_alter_live_routing_when_live_fields_absent(self) -> None:
        config, snapshot = self._route_env()
        # Baseline node with NO live work_kinds / est_lines / size / min_tier.
        baseline = _impl_node("acme/app", risk="small", owned_files=["src/app.py"])
        baseline.pop("est_lines", None)
        baseline.pop("work_kinds", None)
        baseline.pop("size", None)
        baseline.pop("min_tier", None)

        # Observed fields look tiny ("S"-shaped) or large ("multi_file", 999); neither may drift live routing!
        variants = [
            {"observed_work_kinds": ["backend"], "observed_est_lines": 10},
            {"observed_work_kinds": ["frontend", "tests"], "observed_est_lines": 0},
            {"observed_work_kinds": ["multi_file", "infra_ops"], "observed_est_lines": 999},
        ]
        base_class = route.classify_complexity(baseline, config)
        base_decision = route.route(copy.deepcopy(baseline), config, snapshot, NOW)
        self.assertEqual(base_class, "L")

        for extra in variants:
            with self.subTest(observed=extra):
                node = {**copy.deepcopy(baseline), **extra}
                self.assertEqual(route.classify_complexity(node, config), base_class)
                decision = route.route(node, config, snapshot, NOW)
                self.assertEqual(decision, base_decision)
                # Confirm live fields were NOT added or mutated on node.
                for live_key in ("work_kinds", "est_lines", "size", "min_tier"):
                    self.assertNotIn(live_key, node)
                self.assertEqual(node["risk"], "small")

    def test_observed_fields_never_overwrite_or_drift_present_live_fields(self) -> None:
        config, snapshot = self._route_env()
        # Live S-class node: est_lines=40, risk="small", 1 file, live work_kinds=["frontend"].
        # Observed fields disagree sharply: observed_work_kinds=["multi_file", "backend"], observed_est_lines=950.
        live_baseline = {
            **_impl_node(
                "acme/app",
                risk="small",
                est_lines=40,
                owned_files=["src/app.py"],
                work_kinds=["frontend"],
            ),
            "size": {"estimate_lines": 40},
            "min_tier": "S",
        }
        live_with_conflicting_obs = {
            **copy.deepcopy(live_baseline),
            "observed_work_kinds": ["multi_file", "backend", "infra_ops"],
            "observed_est_lines": 950,
        }

        base_class = route.classify_complexity(live_baseline, config)
        obs_class = route.classify_complexity(live_with_conflicting_obs, config)
        self.assertEqual(base_class, "S")
        self.assertEqual(obs_class, "S")

        base_decision = route.route(copy.deepcopy(live_baseline), config, snapshot, NOW)
        obs_decision = route.route(copy.deepcopy(live_with_conflicting_obs), config, snapshot, NOW)
        self.assertEqual(obs_decision, base_decision)

        # Projection via cli._project_node_for_route preserves live fields untouched alongside conflicting observed fields.
        handover_record = _base_handover(
            est_lines=40,
            observed_work_kinds=["multi_file", "backend"],
            observed_est_lines=950,
        )
        handover_event = {"repo": "acme/app", "data_level": "normal"}
        projected = cli._project_node_for_route(
            {
                "id": "impl-live",
                "type": "implement",
                "repo": "acme/app",
                "risk": "small",
                "work_kinds": ["frontend"],
                "size": {"estimate_lines": 40},
                "stages": [{"name": "build"}],
            },
            handover_record,
            handover_event,
            config,
        )
        self.assertIsNotNone(projected)
        self.assertEqual(projected["work_kinds"], ["frontend"])
        self.assertEqual(projected["est_lines"], 40)
        self.assertEqual(projected["size"], {"estimate_lines": 40})
        self.assertEqual(projected["risk"], "small")
        self.assertNotIn("min_tier", projected)
        self.assertEqual(projected["observed_work_kinds"], ["multi_file", "backend"])
        self.assertEqual(projected["observed_est_lines"], 950)

    def test_shadow_routing_config_causes_zero_live_routing_drift(self) -> None:
        base_config, base_snapshot = self._route_env()
        shadow_config, shadow_snapshot = self._route_env(
            shadow_routing={"enabled": True, "until": "2026-12-31", "timeout_ms": 200}
        )
        node = {
            **_impl_node(
                "acme/app",
                risk="small",
                est_lines=40,
                owned_files=["src/app.py"],
            ),
            "observed_work_kinds": ["backend", "tests"],
            "observed_est_lines": 300,
        }
        self.assertEqual(
            route.route(copy.deepcopy(node), shadow_config, shadow_snapshot, NOW),
            route.route(copy.deepcopy(node), base_config, base_snapshot, NOW),
        )


if __name__ == "__main__":
    unittest.main()
