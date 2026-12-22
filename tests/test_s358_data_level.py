"""Acceptance tests for item 358 step A2: data level derived and persisted before any model call."""
from __future__ import annotations

import contextlib
import copy
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
REAL_WORKRO_BIN = REPO_ROOT / "bin" / "workro"
REAL_DRIVER_BIN = REPO_ROOT / "bin" / "workro-run"

from tests.cli_harness import CliFlowMixin, write_synthetic_repo_policy  # noqa: E402
from tests.replay_helpers import load_replay_fixture  # noqa: E402
from tests.test_workro_run import (  # noqa: E402
    PROJ_ID,
    REPO_KEY,
    TIP_SHA,
    _WorkroRunDriverBase,
)
from workro import (  # noqa: E402
    cli,
    dispatch,
    exec_local,
    intake_split,
    ledger,
    plan_check,
    policy,
    remote_dispatch,
    route,
    vm_adapter,
)


def _signed_merged(workro_repos: dict, legacy_doc: dict) -> dict:
    doc = {"version": 1, "repos": copy.deepcopy(workro_repos)}
    doc["sha256"] = policy.policy_digest(doc)
    merged = policy.merge_repo_policies(doc, copy.deepcopy(legacy_doc))
    assert merged is not None
    return merged


def _diagnose_fixture(*, include_local: bool = True):
    base = copy.deepcopy(load_replay_fixture("R2"))
    base["snapshot"]["taken_at"] = datetime.now(timezone.utc).isoformat()
    config = base["config"]
    config["lanes"]["stages"].append({"name": "build", "placement_constraint": "any"})
    for rating in list(config["routing"]["ratings"]):
        diag = copy.deepcopy(rating)
        diag["id"] = "diag-" + rating["id"]
        diag["task_type"] = "diagnose"
        config["routing"]["ratings"].append(diag)
    if not include_local:
        config["lanes"]["lanes"] = [
            lane for lane in config["lanes"]["lanes"] if lane.get("placement") != "local"
        ]
    return config, base["snapshot"]


class DataLevelDerivationTests(unittest.TestCase):
    """Goal 1 & Goal 2: single derivation function, PHI no-model, legacy-only, and 4 policy cases."""

    def test_operator_normal_on_local_only_repo_yields_local_only(self) -> None:
        merged = _signed_merged(
            {
                "org-x/repo-lo": {"local_only": True, "repo_class": "normal"},
                "org-x/repo-norm": {"local_only": False, "repo_class": "normal"},
            },
            {
                "repos": {
                    "org-x/repo-lo": {"local_only": True, "repo_class": "normal"},
                    "org-x/repo-norm": {"local_only": False, "repo_class": "normal"},
                }
            },
        )
        dec_lo = policy.derive_run_data_level("org-x/repo-lo", merged, operator_level="normal")
        self.assertTrue(dec_lo.ok)
        self.assertTrue(dec_lo.allow_model)
        self.assertEqual(dec_lo.data_level, "local_only")
        self.assertEqual(dec_lo.policy_level, "local_only")
        self.assertEqual(dec_lo.policy_digest, merged["sha256"])
        self.assertIsNone(dec_lo.reason)

        dec_tight = policy.derive_run_data_level("org-x/repo-norm", merged, operator_level="local_only")
        self.assertTrue(dec_tight.ok)
        self.assertEqual(dec_tight.data_level, "local_only")
        self.assertEqual(dec_tight.policy_level, "normal")

        dec_norm = policy.derive_run_data_level("org-x/repo-norm", merged, operator_level="normal")
        self.assertTrue(dec_norm.ok)
        self.assertEqual(dec_norm.data_level, "normal")

    def test_policy_phi_via_source_or_repo_class_in_either_table_yields_no_model(self) -> None:
        self.assertFalse(policy._entry_explicitly_allows_egress({"local_only": False, "source": "PHI"}))
        cases = (
            ("workro_source_PHI", {"local_only": False, "source": "PHI"}, {"local_only": False}),
            ("legacy_source_PHI", {"local_only": False}, {"local_only": False, "source": "PHI"}),
            ("workro_repo_class_phi", {"local_only": False, "repo_class": "phi"}, {"local_only": False}),
            ("legacy_repo_class_phi", {"local_only": False}, {"local_only": False, "repo_class": "phi"}),
        )
        for label, w_entry, l_entry in cases:
            with self.subTest(case=label):
                merged = _signed_merged({"org-x/repo-phi": w_entry}, {"repos": {"org-x/repo-phi": l_entry}})
                dec = policy.derive_run_data_level("org-x/repo-phi", merged, operator_level="normal")
                self.assertFalse(dec.ok)
                self.assertFalse(dec.allow_model)
                self.assertEqual(dec.data_level, "phi")
                self.assertEqual(dec.policy_level, "phi")
                self.assertEqual(dec.reason, policy.DATA_LEVEL_NO_MODEL_REASON)

        # Operator phi on a normal repo also yields the no-model level.
        merged_norm = _signed_merged(
            {"org-x/repo-norm": {"local_only": False, "repo_class": "normal"}},
            {"repos": {"org-x/repo-norm": {"local_only": False, "repo_class": "normal"}}},
        )
        dec_op = policy.derive_run_data_level("org-x/repo-norm", merged_norm, operator_level="phi")
        self.assertFalse(dec_op.ok)
        self.assertFalse(dec_op.allow_model)
        self.assertEqual(dec_op.data_level, "phi")
        self.assertEqual(dec_op.reason, policy.DATA_LEVEL_NO_MODEL_REASON)

    def test_legacy_only_repo_counts_as_registered(self) -> None:
        merged = _signed_merged(
            {"org-x/other": {"local_only": False, "repo_class": "normal"}},
            {
                "repos": {
                    "org-x/other": {"local_only": False, "repo_class": "normal"},
                    "org-x/leg-normal": {"local_only": False, "repo_class": "normal"},
                    "org-x/leg-phi-class": {"local_only": True, "repo_class": "phi"},
                    "org-x/leg-phi-source": {"local_only": False, "source": "PHI"},
                },
                "local_only": ["org-x/leg-list-only"],
            },
        )
        for repo in ("org-x/leg-normal", "org-x/leg-list-only"):
            with self.subTest(local_only_legacy=repo):
                dec = policy.derive_run_data_level(repo, merged, operator_level="normal")
                self.assertTrue(dec.ok)
                self.assertTrue(dec.allow_model)
                self.assertEqual(dec.data_level, "local_only")
        for repo in ("org-x/leg-phi-class", "org-x/leg-phi-source"):
            with self.subTest(phi_legacy=repo):
                dec = policy.derive_run_data_level(repo, merged, operator_level="normal")
                self.assertFalse(dec.ok)
                self.assertFalse(dec.allow_model)
                self.assertEqual(dec.data_level, "phi")
                self.assertEqual(dec.reason, policy.DATA_LEVEL_NO_MODEL_REASON)

    def test_four_policy_error_cases_have_distinct_reasons_and_no_example_fallback(self) -> None:
        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-s358-pol-")))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))

        # 1. Missing policy file (must never fall back to checkout config/repo-policy.json).
        empty_cfg = tmp / "missing"
        empty_cfg.mkdir()
        dec_missing = policy.resolve_run_data_level("example/repo", config_dir=empty_cfg, operator_level="normal")
        self.assertFalse(dec_missing.allow_model)
        self.assertEqual(dec_missing.reason, policy.POLICY_MISSING_REASON)

        # 2. Unreadable / corrupt JSON policy file.
        bad_json_cfg = tmp / "unreadable"
        bad_json_cfg.mkdir()
        (bad_json_cfg / "repo-policy.json").write_text("{broken", encoding="utf-8")
        dec_unreadable = policy.resolve_run_data_level("example/repo", config_dir=bad_json_cfg, operator_level="normal")
        self.assertFalse(dec_unreadable.allow_model)
        self.assertEqual(dec_unreadable.reason, policy.POLICY_UNREADABLE_REASON)

        # 3. Invalid policy digest.
        bad_sha_cfg = tmp / "bad-digest"
        bad_sha_cfg.mkdir()
        write_synthetic_repo_policy(bad_sha_cfg, "example/repo")
        pol = json.loads((bad_sha_cfg / "repo-policy.json").read_text(encoding="utf-8"))
        pol["sha256"] = "0" * 64
        (bad_sha_cfg / "repo-policy.json").write_text(json.dumps(pol), encoding="utf-8")
        dec_digest = policy.resolve_run_data_level("example/repo", config_dir=bad_sha_cfg, operator_level="normal")
        self.assertFalse(dec_digest.allow_model)
        self.assertEqual(dec_digest.reason, policy.POLICY_DIGEST_INVALID_REASON)

        # 4. No entry for the repo (message names repo and says a policy entry is needed).
        unknown_cfg = tmp / "unknown-repo"
        unknown_cfg.mkdir()
        write_synthetic_repo_policy(unknown_cfg, "org-x/known")
        dec_unknown = policy.resolve_run_data_level("org-x/unlisted", config_dir=unknown_cfg, operator_level="normal")
        self.assertFalse(dec_unknown.allow_model)
        self.assertEqual(dec_unknown.reason, policy.POLICY_REPO_MISSING_REASON)
        self.assertIn("org-x/unlisted", dec_unknown.message or "")
        self.assertIn("policy entry", (dec_unknown.message or "").lower())

        reasons = {dec_missing.reason, dec_unreadable.reason, dec_digest.reason, dec_unknown.reason}
        self.assertEqual(len(reasons), 4)


class ExplicitNoneDataLevelTests(unittest.TestCase):
    """Goal 4: explicit None data_level refused at check_vm_suitability and route.py; missing key allowed."""

    def test_check_vm_suitability_refuses_explicit_none_and_allows_missing_key(self) -> None:
        ok_res = vm_adapter.check_vm_suitability({"type": "implement", "verify_commands": ["python3 -m unittest tests.test_a"]})
        self.assertTrue(ok_res.suitable, ok_res)

        none_res = vm_adapter.check_vm_suitability(
            {"type": "implement", "verify_commands": ["python3 -m unittest tests.test_a"], "data_level": None}
        )
        self.assertFalse(none_res.suitable)
        self.assertEqual(none_res.reason, "vm_unsuitable_data_level")
        self.assertIn("data_level:None", none_res.matched_signals)

    def test_route_and_parse_node_egress_refuse_explicit_none_and_allow_missing_key(self) -> None:
        fx = copy.deepcopy(load_replay_fixture("R2"))
        node = copy.deepcopy(fx["node"])
        node.pop("data_level", None)

        # Missing key keeps base behaviour (normal).
        facts = route.parse_node_egress(node, fx["config"]["lanes"])
        self.assertIsNotNone(facts)
        routed_ok = route.route(node, fx["config"], fx["snapshot"], fx["now"])
        self.assertIsNotNone(routed_ok["placement"], routed_ok)

        # Explicit None is refused with a named reason.
        none_node = {**node, "data_level": None}
        self.assertIsNone(route.parse_node_egress(none_node, fx["config"]["lanes"]))
        routed_none = route.route(none_node, fx["config"], fx["snapshot"], fx["now"])
        self.assertIsNone(routed_none["placement"])
        self.assertEqual(routed_none["reason"], "invalid_data_level")


class SplitDataLevelBoundaryTests(unittest.TestCase):
    """Goal 1 & Goal 2: workro split derives data level before routing/decompose and refuses PHI/no-local/policy errors."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-s358-split-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.repo = self.root / "repo"
        home = self.root / "home"
        home.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update({
            "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Fixture", "GIT_COMMITTER_NAME": "Fixture",
            "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
        })
        subprocess.run(["git", "-c", "gc.auto=0", "-c", "user.email=", "init", "-q", str(self.repo)], env=env, check=True)
        (self.repo / "src").mkdir()
        (self.repo / "src" / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "src/a.py"], env=env, check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.email=", "commit", "-q", "-m", "init"], env=env, check=True)
        self.base = subprocess.check_output(["git", "-C", str(self.repo), "rev-parse", "HEAD"], env=env, text=True).strip()
        self.goal = self.root / "goal.md"
        self.goal.write_text("# Goal\nUpdate src/a.py only.\n", encoding="utf-8")
        self.out = self.root / "out"
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        self._env_patch = patch.dict(os.environ, {
            "WORKRO_CONFIG_DIR": str(self.config_dir),
            "WORKRO_STATE_DIR": str(self.root / "state"),
        })
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def _canned_plan(self) -> str:
        return json.dumps({
            "tasks": [{
                "id": "alpha",
                "title": "Update alpha",
                "task_prompt": "Update src/a.py only.",
                "allowed_files": ["src/a.py"],
                "verify": ["true"],
                "risk": "small",
                "depends_on": [],
            }]
        })

    def _run_split(self, *, repo_id: str = "example/repo", route_fn=None, reply_spy=None):
        out, err = io.StringIO(), io.StringIO()
        calls = [] if reply_spy is None else reply_spy

        def reply_source(brief, node, decision):
            calls.append((brief, dict(node), dict(decision)))
            return self._canned_plan()

        argv = [
            "split", str(self.goal), "--repo", str(self.repo), "--base-sha", self.base,
            "--out", str(self.out), "--repo-id", repo_id,
        ]
        kwargs = {"split_reply_source": reply_source}
        if route_fn is not None:
            kwargs["split_route_fn"] = route_fn
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv, **kwargs)
        payload = json.loads(out.getvalue().strip().splitlines()[-1])
        return code, payload, err.getvalue(), calls

    def test_split_phi_source_and_repo_class_stop_before_route_and_decompose(self) -> None:
        for label, entry in (
            ("source_PHI", {"local_only": False, "source": "PHI"}),
            ("repo_class_phi", {"local_only": False, "repo_class": "phi"}),
        ):
            with self.subTest(case=label):
                write_synthetic_repo_policy(self.config_dir, "example/repo", entry=entry)
                routed = []
                code, payload, _, replies = self._run_split(route_fn=lambda node: routed.append(node) or {"placement": "local"})
                self.assertEqual(code, 1)
                self.assertEqual(payload["kind"], policy.DATA_LEVEL_NO_MODEL_REASON)
                self.assertEqual(routed, [])
                self.assertEqual(replies, [])
                self.assertFalse(self.out.exists())

    def test_split_local_only_repo_without_live_local_lane_refused_before_routing(self) -> None:
        write_synthetic_repo_policy(self.config_dir, "example/repo", entry={"local_only": True, "repo_class": "normal"})
        config, snapshot = _diagnose_fixture(include_local=False)
        (self.config_dir / "lanes.json").write_text(json.dumps(config["lanes"]), encoding="utf-8")

        with patch.object(cli, "load_config", return_value=config), \
                patch.object(cli.keyallow, "make_key_allow_provider", return_value=object()), \
                patch.object(cli.readings, "snapshot", return_value=snapshot), \
                patch.object(cli, "route_node", wraps=cli.route_node) as route_spy:
            code, payload, _, replies = self._run_split(route_fn=None)
        self.assertEqual(code, 1)
        self.assertEqual(payload["kind"], "data_level_local_only")
        self.assertEqual(route_spy.call_count, 0)
        self.assertEqual(replies, [])
        self.assertFalse(self.out.exists())

        # Also refused before routing when lanes.json is absent on disk (named reason, router not called).
        (self.config_dir / "lanes.json").unlink()
        with patch.object(cli, "load_config", return_value=config), \
                patch.object(cli.keyallow, "make_key_allow_provider", return_value=object()), \
                patch.object(cli.readings, "snapshot", return_value=snapshot), \
                patch.object(cli, "route_node", wraps=cli.route_node) as route_spy2:
            code2, payload2, _, replies2 = self._run_split(route_fn=None)
        self.assertEqual(code2, 1)
        self.assertEqual(payload2["kind"], "lanes_config_missing")
        self.assertEqual(route_spy2.call_count, 0)
        self.assertEqual(replies2, [])

    def test_split_decompose_node_uses_derived_local_only_not_hardcoded_normal(self) -> None:
        write_synthetic_repo_policy(self.config_dir, "example/repo", entry={"local_only": True, "repo_class": "normal"})
        config, snapshot = _diagnose_fixture(include_local=True)
        (self.config_dir / "lanes.json").write_text(json.dumps(config["lanes"]), encoding="utf-8")
        seen_nodes = []

        def spy_route(node, *args, **kwargs):
            seen_nodes.append(copy.deepcopy(node))
            return route.route(node, *args, **kwargs)

        with patch.object(cli, "load_config", return_value=config), \
                patch.object(cli.keyallow, "make_key_allow_provider", return_value=object()), \
                patch.object(cli.readings, "snapshot", return_value=snapshot), \
                patch.object(cli, "route_node", side_effect=spy_route):
            code, payload, err, _ = self._run_split(route_fn=None)
        self.assertEqual(code, 0, err)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(seen_nodes), 1)
        self.assertEqual(seen_nodes[0]["data_level"], "local_only")
        self.assertTrue(seen_nodes[0]["data"]["task_local_only"])

    def test_split_unknown_repo_and_invalid_digest_stop_with_zero_routes(self) -> None:
        # Unknown repo.
        write_synthetic_repo_policy(self.config_dir, "org-x/other")
        routed = []
        code, payload, _, replies = self._run_split(
            repo_id="org-x/unlisted",
            route_fn=lambda node: routed.append(node) or {"placement": "local"},
        )
        self.assertEqual(code, 1)
        self.assertEqual(payload["kind"], policy.POLICY_REPO_MISSING_REASON)
        self.assertIn("org-x/unlisted", payload["finding"])
        self.assertIn("policy entry", payload["finding"].lower())
        self.assertEqual(routed, [])
        self.assertEqual(replies, [])

        # Invalid policy digest.
        write_synthetic_repo_policy(self.config_dir, "example/repo")
        pol = json.loads((self.config_dir / "repo-policy.json").read_text(encoding="utf-8"))
        pol["sha256"] = "f" * 64
        (self.config_dir / "repo-policy.json").write_text(json.dumps(pol), encoding="utf-8")
        code_d, payload_d, _, replies_d = self._run_split(
            repo_id="example/repo",
            route_fn=lambda node: routed.append(node) or {"placement": "local"},
        )
        self.assertEqual(code_d, 1)
        self.assertEqual(payload_d["kind"], policy.POLICY_DIGEST_INVALID_REASON)
        self.assertEqual(routed, [])
        self.assertEqual(replies_d, [])


    def test_f8_split_local_lane_check_uses_router_usability_and_refuses_absent_lanes(self) -> None:
        write_synthetic_repo_policy(self.config_dir, "example/repo", entry={"local_only": True, "repo_class": "normal"})
        config, _ = _diagnose_fixture(include_local=True)
        local_only_lanes = copy.deepcopy(config["lanes"])
        local_only_lanes["lanes"] = [
            lane for lane in local_only_lanes["lanes"] if lane.get("placement") == "local"
        ]
        self.assertTrue(local_only_lanes["lanes"])

        # 1. Local lane with paused_until in the future does not count; router is never called.
        future_lanes = copy.deepcopy(local_only_lanes)
        for lane in future_lanes["lanes"]:
            lane["paused_until"] = "2099-01-01T00:00:00Z"
        (self.config_dir / "lanes.json").write_text(json.dumps(future_lanes), encoding="utf-8")
        routed = []
        code, payload, _, replies = self._run_split(
            route_fn=lambda node: routed.append(node) or {"placement": "local"},
        )
        self.assertEqual(code, 1)
        self.assertEqual(payload["kind"], "data_level_local_only")
        self.assertEqual(routed, [])
        self.assertEqual(replies, [])

        # 2. Absent lanes.json gives a named reason and never calls the router.
        (self.config_dir / "lanes.json").unlink()
        code_miss, payload_miss, _, replies_miss = self._run_split(
            route_fn=lambda node: routed.append(node) or {"placement": "local"},
        )
        self.assertEqual(code_miss, 1)
        self.assertEqual(payload_miss["kind"], "lanes_config_missing")
        self.assertEqual(routed, [])
        self.assertEqual(replies_miss, [])

        # 3. Control: local lane with paused_until in the past is usable and reaches the router.
        past_lanes = copy.deepcopy(local_only_lanes)
        for lane in past_lanes["lanes"]:
            lane["paused_until"] = "2020-01-01T00:00:00Z"
        (self.config_dir / "lanes.json").write_text(json.dumps(past_lanes), encoding="utf-8")
        code_ok, payload_ok, err_ok, _ = self._run_split(
            route_fn=lambda node: routed.append(node) or {"placement": "local", "lane_id": "grok-local"},
        )
        self.assertEqual(code_ok, 0, err_ok)
        self.assertTrue(payload_ok["ok"])
        self.assertEqual(len(routed), 1)

    def test_f9_split_policy_read_merge_digest_failures_report_named_unreadable_reason(self) -> None:
        # 1. NaN in legacy-policy.json causes policy_digest(merged) to fail during merge/digest.
        write_synthetic_repo_policy(self.config_dir, "example/repo")
        (self.config_dir / "legacy-policy.json").write_text(
            '{"repos": {"example/repo": {"local_only": false, "extra": NaN}}}',
            encoding="utf-8",
        )
        routed = []
        code_nan, payload_nan, _, replies_nan = self._run_split(
            route_fn=lambda node: routed.append(node) or {"placement": "local"},
        )
        self.assertEqual(code_nan, 1)
        self.assertEqual(payload_nan["kind"], policy.POLICY_UNREADABLE_REASON)
        self.assertEqual(routed, [])
        self.assertEqual(replies_nan, [])

        # 2. repo-policy.json is a directory (read failure).
        (self.config_dir / "repo-policy.json").unlink()
        (self.config_dir / "repo-policy.json").mkdir()
        code_dir, payload_dir, _, replies_dir = self._run_split(
            route_fn=lambda node: routed.append(node) or {"placement": "local"},
        )
        self.assertEqual(code_dir, 1)
        self.assertEqual(payload_dir["kind"], policy.POLICY_UNREADABLE_REASON)
        self.assertEqual(routed, [])
        self.assertEqual(replies_dir, [])
        (self.config_dir / "repo-policy.json").rmdir()

        # 3. Unexpected exception during merge_repo_policies still yields named repo_policy_unreadable.
        write_synthetic_repo_policy(self.config_dir, "example/repo")
        with patch.object(policy, "merge_repo_policies", side_effect=RuntimeError("boom-merge")):
            code_m, payload_m, err_m, replies_m = self._run_split(
                route_fn=lambda node: routed.append(node) or {"placement": "local"},
            )
        self.assertEqual(code_m, 1)
        self.assertEqual(payload_m["kind"], policy.POLICY_UNREADABLE_REASON)
        self.assertNotIn("boom-merge", err_m)
        self.assertEqual(routed, [])
        self.assertEqual(replies_m, [])


class WorkroRunDataLevelAndResumeTests(_WorkroRunDriverBase, unittest.TestCase):
    """Goals 1-3 through real bin/workro-run: PHI stop, policy errors, persistence, tightening, and resumed no-model."""

    def _run_driver(self, *, run_id: str = "s358", data_level: str = "normal", extra_args=()):
        cmd = [
            str(self.driver),
            "--task-file", str(self.task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "note.txt",
            "--verify", "true",
            "--data-level", data_level,
            "--title", "feat: synthetic s358",
            "--state-dir", str(self.state_dir),
            "--run-id", run_id,
            "--poll-interval", "0.01",
            "--timeout", "10",
            *extra_args,
        ]
        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        env["HOME"] = str(self.home_dir)
        env["TMPDIR"] = str(self.scratch_tmp)
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        env["PYTHONPATH"] = str(SRC_DIR)
        return subprocess.run(cmd, env=env, text=True, capture_output=True, check=False, timeout=30)

    def _read_log(self, path: Path) -> list:
        if not path.exists():
            return []
        return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def test_normal_repo_binding_with_phi_source_or_repo_class_stops_with_zero_calls(self) -> None:
        for label, entry in (
            ("source_PHI", {"local_only": False, "source": "PHI"}),
            ("repo_class_phi", {"local_only": False, "repo_class": "phi"}),
        ):
            with self.subTest(case=label):
                self.workro_log.unlink(missing_ok=True)
                self.orca_log.unlink(missing_ok=True)
                self.gh_log.unlink(missing_ok=True)
                write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry=entry)
                proc = self._run_driver(run_id=f"phi-{label}", data_level="normal")
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(policy.DATA_LEVEL_NO_MODEL_REASON, proc.stderr)
                self.assertEqual(self._read_log(self.workro_log), [])
                self.assertEqual(self._read_log(self.orca_log), [])
                self.assertEqual(self._read_log(self.gh_log), [])

    def test_unknown_repo_and_invalid_policy_digest_stop_with_zero_routes(self) -> None:
        # Unknown repo.
        write_synthetic_repo_policy(self.cfg_dir, "org-x/other-repo")
        proc_unk = self._run_driver(run_id="unk-1", data_level="normal")
        self.assertNotEqual(proc_unk.returncode, 0)
        self.assertIn(policy.POLICY_REPO_MISSING_REASON, proc_unk.stderr)
        self.assertIn(REPO_KEY, proc_unk.stderr)
        self.assertIn("policy entry", proc_unk.stderr.lower())
        self.assertEqual(self._read_log(self.workro_log), [])
        self.assertEqual(self._read_log(self.orca_log), [])

        # Invalid policy digest.
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
        pol = json.loads((self.cfg_dir / "repo-policy.json").read_text(encoding="utf-8"))
        pol["sha256"] = "0" * 64
        (self.cfg_dir / "repo-policy.json").write_text(json.dumps(pol), encoding="utf-8")
        proc_dig = self._run_driver(run_id="dig-1", data_level="normal")
        self.assertNotEqual(proc_dig.returncode, 0)
        self.assertIn(policy.POLICY_DIGEST_INVALID_REASON, proc_dig.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])
        self.assertEqual(self._read_log(self.orca_log), [])

        # Missing policy file.
        (self.cfg_dir / "repo-policy.json").unlink()
        proc_miss = self._run_driver(run_id="miss-1", data_level="normal")
        self.assertNotEqual(proc_miss.returncode, 0)
        self.assertIn(policy.POLICY_MISSING_REASON, proc_miss.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])

        # Unreadable / corrupt JSON policy file.
        (self.cfg_dir / "repo-policy.json").write_text("{corrupt", encoding="utf-8")
        proc_bad = self._run_driver(run_id="bad-1", data_level="normal")
        self.assertNotEqual(proc_bad.returncode, 0)
        self.assertIn(policy.POLICY_UNREADABLE_REASON, proc_bad.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])

    def test_operator_normal_on_local_only_repo_derives_and_persists_local_only(self) -> None:
        merged = write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "normal"})
        proc = self._run_driver(run_id="lo-persist", data_level="normal")
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")

        pin_dir = self.state_dir / "runs" / "lo-persist" / "data-level"
        pin_file = pin_dir / "data-level.json"
        self.assertTrue(pin_file.is_file())
        self.assertFalse((pin_dir / "sha256").exists())
        self.assertEqual(stat.S_IMODE(pin_file.stat().st_mode), 0o400)
        pinned = policy.check_data_level_pin(pin_file, expected_repo=REPO_KEY)
        self.assertEqual(pinned["data_level"], "local_only")
        self.assertEqual(pinned["repo_policy_sha256"], merged["sha256"])

        db = json.loads((self.state_dir / "stub-db.json").read_text(encoding="utf-8"))
        self.assertEqual(db["handovers"]["lo-persist-impl"]["data_level"], "local_only")
        self.assertEqual(db["handovers"]["lo-persist-rev"]["data_level"], "local_only")

    def test_resume_monotonic_tightening_and_no_loosening(self) -> None:
        # 1. Start as local_only, fail at review route so run is resumable.
        merged_lo = write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "normal"})
        self._write_stubs(workro_overrides={"fail_at": {"cmd": "route", "node": "res-lo-rev", "fail_times": 1}})
        proc1 = self._run_driver(run_id="res-lo", data_level="normal")
        self.assertNotEqual(proc1.returncode, 0)

        # Loosen policy to normal and resume with operator normal -> MUST NOT loosen persisted local_only!
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "repo_class": "normal"})
        proc2 = self._run_driver(run_id="res-lo", data_level="normal")
        self.assertEqual(proc2.returncode, 0, msg=f"stderr={proc2.stderr}\nstdout={proc2.stdout}")
        pin_dir = self.state_dir / "runs" / "res-lo" / "data-level"
        pinned = policy.check_data_level_pin(pin_dir / "data-level.json", expected_repo=REPO_KEY)
        self.assertEqual(pinned["data_level"], "local_only")
        self.assertEqual(pinned["repo_policy_sha256"], merged_lo["sha256"])
        db = json.loads((self.state_dir / "stub-db.json").read_text(encoding="utf-8"))
        self.assertEqual(db["handovers"]["res-lo-rev"]["data_level"], "local_only")

        # 2. Start on a normal repo with operator local_only, then resume with operator normal -> keeps local_only.
        self.workro_state.with_suffix(".fail_count").unlink(missing_ok=True)
        merged_norm = write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "repo_class": "normal"})
        self._write_stubs(workro_overrides={"fail_at": {"cmd": "route", "node": "res-op-rev", "fail_times": 1}})
        proc_op1 = self._run_driver(run_id="res-op", data_level="local_only")
        self.assertNotEqual(proc_op1.returncode, 0)
        proc_op2 = self._run_driver(run_id="res-op", data_level="normal")
        self.assertEqual(proc_op2.returncode, 0, msg=f"stderr={proc_op2.stderr}\nstdout={proc_op2.stdout}")
        pin_op_dir = self.state_dir / "runs" / "res-op" / "data-level"
        pinned_op = policy.check_data_level_pin(pin_op_dir / "data-level.json", expected_repo=REPO_KEY)
        self.assertEqual(pinned_op["data_level"], "local_only")
        self.assertEqual(pinned_op["repo_policy_sha256"], merged_norm["sha256"])
        db2 = json.loads((self.state_dir / "stub-db.json").read_text(encoding="utf-8"))
        self.assertEqual(db2["handovers"]["res-op-rev"]["data_level"], "local_only")

    def test_policy_tightened_between_start_and_resume_stops_disallowed_calls(self) -> None:
        # Start normal, fail at report on impl so review has not started yet.
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "repo_class": "normal"})
        self._write_stubs(workro_overrides={"fail_at": {"cmd": "report", "node": "res-tight-impl", "fail_times": 1}})
        proc1 = self._run_driver(run_id="res-tight", data_level="normal")
        self.assertNotEqual(proc1.returncode, 0)

        pin_dir = self.state_dir / "runs" / "res-tight" / "data-level"
        p1 = policy.check_data_level_pin(pin_dir / "data-level.json", expected_repo=REPO_KEY)
        self.assertEqual(p1["data_level"], "normal")

        # Tighten policy to local_only between start and resume (operator still passes normal).
        merged_lo = write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "normal"})
        proc2 = self._run_driver(run_id="res-tight", data_level="normal")
        self.assertEqual(proc2.returncode, 0, msg=f"stderr={proc2.stderr}\nstdout={proc2.stdout}")
        p2 = policy.check_data_level_pin(pin_dir / "data-level.json", expected_repo=REPO_KEY)
        self.assertEqual(p2["data_level"], "local_only")
        self.assertEqual(p2["repo_policy_sha256"], merged_lo["sha256"])
        db = json.loads((self.state_dir / "stub-db.json").read_text(encoding="utf-8"))
        self.assertEqual(db["handovers"]["res-tight-rev"]["data_level"], "local_only")

        # Start a second run as normal, tighten policy to local_only with a non-local placement -> refused with zero calls.
        self.workro_state.with_suffix(".fail_count").unlink(missing_ok=True)
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "repo_class": "normal"})
        self._write_stubs(workro_overrides={"fail_at": {"cmd": "route", "node": "res-cloud-impl", "fail_times": 1}})
        proc_c1 = self._run_driver(run_id="res-cloud", data_level="normal")
        self.assertNotEqual(proc_c1.returncode, 0)
        (self.cfg_dir / "lanes.json").write_text(
            json.dumps({
                "stages": [{"name": "build", "placement_constraint": "any"}, {"name": "review", "placement_constraint": "any"}],
                "lanes": [{
                    "id": "agy-cloud", "agent": "agy", "account_lane": "agy", "placement": "agy_cloud",
                    "priority": 0, "key": "direct", "status": "live", "entry": "scripts/cloud/agy-dispatch.sh",
                    "submit_point": "remote_dispatch_invoked", "reject_codes": [17], "probe": "fixture", "source": "fixture",
                }],
            }),
            encoding="utf-8",
        )
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "normal"})
        self.workro_log.unlink(missing_ok=True)
        self.orca_log.unlink(missing_ok=True)
        proc_c2 = self._run_driver(
            run_id="res-cloud", data_level="normal", extra_args=["--implement-placement", "agy_cloud"],
        )
        self.assertNotEqual(proc_c2.returncode, 0)
        self.assertIn("data_level_local_only", proc_c2.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])
        self.assertEqual(self._read_log(self.orca_log), [])
        (self.cfg_dir / "lanes.json").unlink()

        # Start a third run as normal, tighten policy to PHI before resume -> zero calls on resume!
        self.workro_state.with_suffix(".fail_count").unlink(missing_ok=True)
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "repo_class": "normal"})
        self._write_stubs(workro_overrides={"fail_at": {"cmd": "route", "node": "res-phi-rev", "fail_times": 1}})
        proc_s = self._run_driver(run_id="res-phi", data_level="normal")
        self.assertNotEqual(proc_s.returncode, 0)

        self.workro_log.unlink(missing_ok=True)
        self.orca_log.unlink(missing_ok=True)
        self.gh_log.unlink(missing_ok=True)
        merged_phi = write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "source": "PHI"})
        proc_r = self._run_driver(run_id="res-phi", data_level="normal")
        self.assertNotEqual(proc_r.returncode, 0)
        self.assertIn(policy.DATA_LEVEL_NO_MODEL_REASON, proc_r.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])
        self.assertEqual(self._read_log(self.orca_log), [])
        self.assertEqual(self._read_log(self.gh_log), [])
        pin_phi_dir = self.state_dir / "runs" / "res-phi" / "data-level"
        p_phi = policy.check_data_level_pin(pin_phi_dir / "data-level.json", expected_repo=REPO_KEY)
        self.assertEqual(p_phi["data_level"], "phi")
        self.assertEqual(p_phi["repo_policy_sha256"], merged_phi["sha256"])

    def test_resumed_no_model_run_with_pending_review_and_rework_node_starts_zero_calls(self) -> None:
        # Seed a ledger with BOTH a rework-eligible implement node AND a pending review seat.
        rid = "res-nomodel"
        impl_id = f"{rid}-impl"
        rev_id = f"{rid}-rev"
        hist = ledger.Ledger(str(self.state_dir))
        impl_ho = {
            "item_ref": impl_id, "kind": "implement", "acceptance": ["true"], "data_level": "normal",
            "source": {"plan_sha256": "a" * 64, "approval": f"workro-run:{rid}"},
            "owned_files": ["note.txt"], "base_sha": self.base_sha,
        }
        rev_ho = {
            "item_ref": rev_id, "kind": "review", "acceptance": ["true"], "data_level": "normal",
            "writer_node": {"id": impl_id, "type": "implement", "risk": "small", "actual_family": "openai", "mainline": impl_id},
        }
        hist.append_many([
            {
                "type": "handover", "node": impl_id, "repo": REPO_KEY, "node_type": "implement",
                "risk": "small", "timestamp": "2026-12-22T00:00:00Z", "graph": json.dumps(impl_ho),
                "acceptance": ["true"], "data_level": "normal",
            },
            {"type": "graph_accepted", "node": impl_id, "graph": impl_id},
            {"type": "claim", "node": impl_id, "attempt": 1, "fence": 1, "status": "claimed"},
            {
                "type": "submit", "node": impl_id, "attempt": 1, "fence": 1, "status": "submitted",
                "placement": "local", "family": "openai", "sha": self.base_sha,
                "worktree_path": str(self.writer_wt), "sample_ref": "ctx_impl_1",
            },
            {
                "type": "receipt", "node": impl_id, "attempt": 1, "fence": 1, "status": "completed",
                "sha": self.base_sha, "commit": TIP_SHA, "family": "openai", "exit_code": 0,
                "sample_ref": "ctx_impl_1",
            },
            {
                "type": "reject", "node": impl_id, "attempt": 1, "fence": 1, "reason": "review_rework",
                "commit": TIP_SHA, "branch": f"workro/{impl_id}",
            },
            {
                "type": "handover", "node": rev_id, "repo": REPO_KEY, "node_type": "review",
                "risk": "small", "timestamp": "2026-12-22T00:01:00Z", "graph": json.dumps(rev_ho),
                "acceptance": ["true"], "data_level": "normal",
            },
            {"type": "graph_accepted", "node": rev_id, "graph": rev_id, "writer_node_id": impl_id, "family": "openai", "data_level": "normal"},
            {"type": "claim", "node": rev_id, "attempt": 1, "fence": 1, "status": "claimed"},
            {
                "type": "submit", "node": rev_id, "attempt": 1, "fence": 1, "status": "submitted",
                "placement": "local", "family": "anthropic", "sha": self.base_sha,
                "worktree_path": str(self.review_wt), "sample_ref": "ctx_rev_1",
            },
        ])

        # Policy now classifies repo as PHI (source: "PHI") and operator resumes with normal.
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "source": "PHI"})
        self.workro_log.unlink(missing_ok=True)
        self.orca_log.unlink(missing_ok=True)
        self.gh_log.unlink(missing_ok=True)
        proc = self._run_driver(run_id=rid, data_level="normal")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(policy.DATA_LEVEL_NO_MODEL_REASON, proc.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])
        self.assertEqual(self._read_log(self.orca_log), [])
        self.assertEqual(self._read_log(self.gh_log), [])


    def test_f2_batch_spec_normal_never_loosens_cli_data_level(self) -> None:
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "repo_class": "normal"})
        spec_dir = self.state_dir.parent / "f2-specs"
        spec_dir.mkdir()
        task_md = spec_dir / "t1.md"
        task_md.write_text("Synthetic batch task for F2.\n", encoding="utf-8")
        spec_file = spec_dir / "t1.json"
        spec_file.write_text(
            json.dumps({
                "id": "t1",
                "title": "feat: batch f2",
                "task_file": "t1.md",
                "allowed_files": ["note.txt"],
                "verify": ["true"],
                "risk": "small",
                "data_level": "normal",
            }),
            encoding="utf-8",
        )

        def run_batch(run_id: str, cli_level: str, extra_env: dict | None = None):
            cmd = [
                str(self.driver),
                "--task-spec", str(spec_file),
                "--repo", REPO_KEY,
                "--data-level", cli_level,
                "--state-dir", str(self.state_dir),
                "--run-id", run_id,
                "--poll-interval", "0.01",
                "--timeout", "10",
            ]
            env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
            env["HOME"] = str(self.home_dir)
            env["TMPDIR"] = str(self.scratch_tmp)
            env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
            env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
            env["PYTHONPATH"] = str(SRC_DIR)
            if extra_env:
                env.update(extra_env)
            return subprocess.run(cmd, env=env, text=True, capture_output=True, check=False, timeout=30)

        # 1. Preflight: CLI --data-level phi with spec data_level normal MUST stop with phi, zero calls.
        self.workro_log.unlink(missing_ok=True)
        self.orca_log.unlink(missing_ok=True)
        proc_phi = run_batch("f2-phi", "phi")
        self.assertNotEqual(proc_phi.returncode, 0)
        self.assertIn(policy.DATA_LEVEL_NO_MODEL_REASON, proc_phi.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])
        self.assertEqual(self._read_log(self.orca_log), [])

        # 2. Worker: CLI --data-level local_only with spec data_level normal MUST keep local_only in pin and handovers.
        proc_lo = run_batch("f2-lo", "local_only")
        self.assertEqual(proc_lo.returncode, 0, msg=f"stderr={proc_lo.stderr}\nstdout={proc_lo.stdout}")
        pin_file = self.state_dir / "runs" / "f2-lo-1" / "data-level" / "data-level.json"
        pinned = policy.check_data_level_pin(pin_file, expected_repo=REPO_KEY)
        self.assertEqual(pinned["data_level"], "local_only")
        db = json.loads((self.state_dir / "stub-db.json").read_text(encoding="utf-8"))
        self.assertEqual(db["handovers"]["f2-lo-1-impl"]["data_level"], "local_only")
        self.assertEqual(db["handovers"]["f2-lo-1-rev"]["data_level"], "local_only")

    def test_f4_stricter_decision_recorded_before_stop_for_batch_and_older_engine_runs(self) -> None:
        # 1. Older-engine run with existing ledger state and NO pin yet:
        #    resume under PHI policy creates the pin before stopping; loosening policy does not revive it.
        old_rid = "f4-old-eng"
        old_impl = f"{old_rid}-impl"
        hist = ledger.Ledger(str(self.state_dir))
        old_ho = {
            "item_ref": old_impl, "kind": "implement", "acceptance": ["true"], "data_level": "normal",
            "source": {"plan_sha256": "a" * 64, "approval": f"workro-run:{old_rid}"},
            "owned_files": ["note.txt"], "base_sha": self.base_sha,
        }
        hist.append_many([
            {
                "type": "handover", "node": old_impl, "repo": REPO_KEY, "node_type": "implement",
                "risk": "small", "timestamp": "2026-12-22T00:00:00Z", "graph": json.dumps(old_ho),
                "acceptance": ["true"], "data_level": "normal",
            },
            {"type": "graph_accepted", "node": old_impl, "graph": old_impl, "data_level": "normal"},
        ])
        old_pin = self.state_dir / "runs" / old_rid / "data-level" / "data-level.json"
        self.assertFalse(old_pin.exists())

        merged_phi = write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "source": "PHI"})
        self.workro_log.unlink(missing_ok=True)
        self.orca_log.unlink(missing_ok=True)
        proc_old_phi = self._run_driver(run_id=old_rid, data_level="normal")
        self.assertNotEqual(proc_old_phi.returncode, 0)
        self.assertIn(policy.DATA_LEVEL_NO_MODEL_REASON, proc_old_phi.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])
        self.assertEqual(self._read_log(self.orca_log), [])
        self.assertTrue(old_pin.is_file(), "first resume of older-engine run must create the data-level record")
        pinned_old = policy.check_data_level_pin(old_pin, expected_repo=REPO_KEY)
        self.assertEqual(pinned_old["data_level"], "phi")
        self.assertEqual(pinned_old["repo_policy_sha256"], merged_phi["sha256"])

        # Loosen policy back to normal and resume -> MUST stay stopped with data_level_phi_no_model!
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "repo_class": "normal"})
        proc_old_revive = self._run_driver(run_id=old_rid, data_level="normal")
        self.assertNotEqual(proc_old_revive.returncode, 0)
        self.assertIn(policy.DATA_LEVEL_NO_MODEL_REASON, proc_old_revive.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])

        # 2. Batch with two existing-state runs (b4-1 already pinned at normal, b4-2 older-engine without pin):
        #    resuming under PHI policy records phi for BOTH before stopping; loosening policy does not revive batch.
        spec_dir = self.state_dir.parent / "f4-batch"
        spec_dir.mkdir()
        (spec_dir / "s1.md").write_text("Task 1 note.txt\n", encoding="utf-8")
        (spec_dir / "s2.md").write_text("Task 2 other.txt\n", encoding="utf-8")
        s1 = spec_dir / "s1.json"
        s2 = spec_dir / "s2.json"
        s1.write_text(json.dumps({
            "id": "s1", "title": "t1", "task_file": "s1.md", "allowed_files": ["note.txt"],
            "verify": ["true"], "risk": "small",
        }), encoding="utf-8")
        s2.write_text(json.dumps({
            "id": "s2", "title": "t2", "task_file": "s2.md", "allowed_files": ["other.txt"],
            "verify": ["true"], "risk": "small",
        }), encoding="utf-8")
        plan_check.pin_run_data_level(
            hist, self.state_dir / "runs" / "b4-1", str(self.cfg_dir), REPO_KEY, "normal", run_id="b4-1",
        )
        (self.state_dir / "runs" / "b4-2").mkdir(parents=True, exist_ok=True)
        (self.state_dir / "runs" / "b4-2" / "review-state.json").write_text("{}\n", encoding="utf-8")

        merged_phi2 = write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "repo_class": "phi"})
        batch_cmd = [
            str(self.driver),
            "--task-spec", str(s1), "--task-spec", str(s2),
            "--repo", REPO_KEY, "--data-level", "normal",
            "--state-dir", str(self.state_dir), "--run-id", "b4",
            "--poll-interval", "0.01", "--timeout", "10",
        ]
        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        env["HOME"] = str(self.home_dir)
        env["TMPDIR"] = str(self.scratch_tmp)
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        env["PYTHONPATH"] = str(SRC_DIR)

        self.workro_log.unlink(missing_ok=True)
        proc_b_phi = subprocess.run(batch_cmd, env=env, text=True, capture_output=True, check=False, timeout=30)
        self.assertNotEqual(proc_b_phi.returncode, 0)
        self.assertIn(policy.DATA_LEVEL_NO_MODEL_REASON, proc_b_phi.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])
        for rid in ("b4-1", "b4-2"):
            pin = self.state_dir / "runs" / rid / "data-level" / "data-level.json"
            self.assertTrue(pin.is_file(), f"missing pin for {rid}")
            doc = policy.check_data_level_pin(pin, expected_repo=REPO_KEY)
            self.assertEqual(doc["data_level"], "phi")
            self.assertEqual(doc["repo_policy_sha256"], merged_phi2["sha256"])

        # Loosen policy back to normal and resume batch -> stays stopped!
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "repo_class": "normal"})
        proc_b_revive = subprocess.run(batch_cmd, env=env, text=True, capture_output=True, check=False, timeout=30)
        self.assertNotEqual(proc_b_revive.returncode, 0)
        self.assertIn(policy.DATA_LEVEL_NO_MODEL_REASON, proc_b_revive.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])

    def test_f6_run_level_isolated_from_prefix_colliding_run_ids(self) -> None:
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "repo_class": "normal"})
        hist = ledger.Ledger(str(self.state_dir))
        hist.append_many([
            {"type": "handover", "node": "pfx-rev-impl", "data_level": "phi"},
            {"type": "handover", "node": "pfx-rev-2-impl", "data_level": "phi"},
            {"type": "handover", "node": "pfx-impl-impl", "data_level": "phi"},
            {"type": "handover", "node": "pfx-vm-accept-impl", "data_level": "phi"},
            {"type": "handover", "node": "pfx-1-impl", "data_level": "phi"},
        ])
        ledger_path = self.state_dir / "ledger.jsonl"
        self.assertIsNone(plan_check._ledger_run_data_level(ledger_path, "pfx"))
        self.assertEqual(plan_check._ledger_run_data_level(ledger_path, "pfx-rev"), "phi")
        self.assertEqual(plan_check._ledger_run_data_level(ledger_path, "pfx-rev-2"), "phi")
        self.assertEqual(plan_check._ledger_run_data_level(ledger_path, "pfx-impl"), "phi")
        self.assertEqual(plan_check._ledger_run_data_level(ledger_path, "pfx-vm-accept"), "phi")

        # Real workro-run for run_id="pfx" must NOT pick up phi from prefix-colliding runs.
        proc = self._run_driver(run_id="pfx", data_level="normal")
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        pin = policy.check_data_level_pin(
            self.state_dir / "runs" / "pfx" / "data-level" / "data-level.json",
            expected_repo=REPO_KEY,
        )
        self.assertEqual(pin["data_level"], "normal")

    def test_f9_workro_run_policy_read_merge_digest_failures_report_named_unreadable_reason(self) -> None:
        # 1. NaN in legacy-policy.json breaks policy_digest(merged) during merge -> named repo_policy_unreadable.
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
        (self.cfg_dir / "legacy-policy.json").write_text(
            f'{{"repos": {{"{REPO_KEY}": {{"local_only": false, "extra": NaN}}}}}}',
            encoding="utf-8",
        )
        self.workro_log.unlink(missing_ok=True)
        self.orca_log.unlink(missing_ok=True)
        proc_nan = self._run_driver(run_id="f9-nan", data_level="normal")
        self.assertNotEqual(proc_nan.returncode, 0)
        self.assertIn(policy.POLICY_UNREADABLE_REASON, proc_nan.stderr)
        self.assertNotIn("Out of range float values", proc_nan.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])
        self.assertEqual(self._read_log(self.orca_log), [])

        # 2. repo-policy.json replaced by a directory -> named repo_policy_unreadable.
        (self.cfg_dir / "repo-policy.json").unlink()
        (self.cfg_dir / "repo-policy.json").mkdir()
        proc_dir = self._run_driver(run_id="f9-dir", data_level="normal")
        self.assertNotEqual(proc_dir.returncode, 0)
        self.assertIn(policy.POLICY_UNREADABLE_REASON, proc_dir.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])
        (self.cfg_dir / "repo-policy.json").rmdir()

        # 3. Any merge or digest error in decide_run_data_level and accept_config yields repo_policy_unreadable,
        #    never bare exception text.
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
        for target_name, msg in (("merge_repo_policies", "boom-merge"), ("policy_digest", "boom-digest")):
            with self.subTest(failing_fn=target_name):
                with patch.object(policy, target_name, side_effect=RuntimeError(msg)):
                    with self.assertRaises(policy.DataLevelStop) as cm:
                        plan_check.decide_run_data_level(
                            self.state_dir / "runs" / "f9-err", str(self.cfg_dir), REPO_KEY, "normal",
                            state_dir_path=str(self.state_dir), run_id="f9-err",
                        )
                self.assertEqual(cm.exception.reason, policy.POLICY_UNREADABLE_REASON)
                self.assertNotIn(msg, str(cm.exception))

        # 4. accept_config with corrupt repo-policy.json also reports repo_policy_unreadable.
        (self.cfg_dir / "repo-policy.json").write_text("{corrupt", encoding="utf-8")
        pin_dir = self.state_dir / "runs" / "f9-acc" / "accept"
        pin_dir.mkdir(parents=True, exist_ok=True)
        ap_path = pin_dir / "accept-policy.json"
        ap_path.write_text('{"repos": {}}\n', encoding="utf-8")
        failures = []
        with self.assertRaises(RuntimeError):
            with plan_check.accept_config(
                str(self.cfg_dir), ap_path, "resume",
                lambda msg, _nxt=None: (failures.append(msg), (_ for _ in ()).throw(RuntimeError(msg))),
                include_repo_policy=True,
            ):
                pass
        self.assertTrue(failures)
        self.assertIn(policy.POLICY_UNREADABLE_REASON, failures[0])

    def test_k2_in_process_and_batch_preflight_decisions_survive_policy_loosening(self) -> None:
        # Loosen policy during `orca repo list` (after decide_run_data_level / preflight_batch_data_levels,
        # before the first data-level pin is written): the local_only decision must not be lost.
        def install_loosen_on_repo_list_hook() -> Path:
            normal_dir = self.scratch_tmp / "k2-normal-policy"
            normal_dir.mkdir(exist_ok=True)
            write_synthetic_repo_policy(normal_dir, REPO_KEY, entry={"local_only": False, "repo_class": "normal"})
            normal_repo_pol = (normal_dir / "repo-policy.json").read_text(encoding="utf-8")
            normal_leg_pol = (normal_dir / "legacy-policy.json").read_text(encoding="utf-8")
            marker = self.scratch_tmp / "k2-loosened.flag"
            marker.unlink(missing_ok=True)

            orig_orca = self.stub_bin / "orca"
            orig_orca_bak = self.stub_bin / "orca-real"
            shutil.copy2(orig_orca, orig_orca_bak)
            hook_script = (
                f"#!{sys.executable}\n"
                "import os, subprocess, sys\n"
                "from pathlib import Path\n"
                f"cfg = Path({str(self.cfg_dir)!r})\n"
                f"marker = Path({str(marker)!r})\n"
                "if sys.argv[1:3] == ['repo', 'list'] and not marker.exists():\n"
                f"    (cfg / 'legacy-policy.json').write_text({normal_leg_pol!r}, encoding='utf-8')\n"
                f"    (cfg / 'repo-policy.json').write_text({normal_repo_pol!r}, encoding='utf-8')\n"
                "    marker.write_text('1', encoding='utf-8')\n"
                f"res = subprocess.run([{str(orig_orca_bak)!r}, *sys.argv[1:]])\n"
                "raise SystemExit(res.returncode)\n"
            )
            orig_orca.write_text(hook_script, encoding="utf-8")
            orig_orca.chmod(0o755)
            return marker

        cases = (
            ("single_task_loosen_before_first_pin", "single"),
            ("batch_loosen_between_preflight_and_worker", "batch"),
        )
        for label, mode in cases:
            with self.subTest(case=label):
                self._write_stubs()
                write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "normal"})
                marker = install_loosen_on_repo_list_hook()

                if mode == "single":
                    rid = "k2-single"
                    proc = self._run_driver(run_id=rid, data_level="normal")
                    self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
                    self.assertTrue(marker.exists(), "hook should have loosened policy during preflight")
                    expected_rids = (rid,)
                else:
                    batch = "k2-batch"
                    spec_dir = self.state_dir.parent / "k2-batch-specs"
                    spec_dir.mkdir(exist_ok=True)
                    for i, fname in ((1, "a.txt"), (2, "b.txt")):
                        (spec_dir / f"t{i}.md").write_text(f"Synthetic K2 batch task {i} ({fname}).\n", encoding="utf-8")
                        (spec_dir / f"t{i}.json").write_text(
                            json.dumps({
                                "id": f"t{i}",
                                "title": f"feat: k2 batch {i}",
                                "task_file": f"t{i}.md",
                                "allowed_files": [fname],
                                "verify": ["true"],
                                "risk": "small",
                                "data_level": "normal",
                            }),
                            encoding="utf-8",
                        )
                    cmd = [
                        str(self.driver),
                        "--task-spec", str(spec_dir / "t1.json"),
                        "--task-spec", str(spec_dir / "t2.json"),
                        "--repo", REPO_KEY,
                        "--data-level", "normal",
                        "--state-dir", str(self.state_dir),
                        "--run-id", batch,
                        "--scope-check-off",
                        "--poll-interval", "0.01",
                        "--timeout", "10",
                    ]
                    env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
                    env["HOME"] = str(self.home_dir)
                    env["TMPDIR"] = str(self.scratch_tmp)
                    env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
                    env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
                    env["PYTHONPATH"] = str(SRC_DIR)
                    proc = subprocess.run(cmd, env=env, text=True, capture_output=True, check=False, timeout=30)
                    self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
                    self.assertTrue(marker.exists(), "hook should have loosened policy after batch preflight")
                    expected_rids = (f"{batch}-1", f"{batch}-2")

                db = json.loads((self.state_dir / "stub-db.json").read_text(encoding="utf-8"))
                for rid in expected_rids:
                    pin_file = self.state_dir / "runs" / rid / "data-level" / "data-level.json"
                    pinned = policy.check_data_level_pin(pin_file, expected_repo=REPO_KEY)
                    self.assertEqual(pinned["data_level"], "local_only", rid)
                    self.assertEqual(db["handovers"][f"{rid}-impl"]["data_level"], "local_only", rid)
                    self.assertEqual(db["handovers"][f"{rid}-rev"]["data_level"], "local_only", rid)

    def test_k3_batch_task_with_metadata_and_supervisor_message_has_state_exact_match(self) -> None:
        cases = (
            ("metadata_and_supervisor_message", "k3a", True, True),
            ("supervisor_message_only", "k3b", False, True),
            ("metadata_only", "k3c", True, False),
        )
        for label, batch, write_meta, write_sup in cases:
            with self.subTest(case=label):
                sd = self.state_dir.parent / f"state-{batch}"
                sd.mkdir(parents=True, exist_ok=True)
                ledger_path = sd / "ledger.jsonl"
                if write_meta:
                    (sd / "run-metadata.json").write_text(
                        json.dumps({
                            "manifest_node_map": {
                                "inputs": f"{batch}-1-impl",
                                "outputs": f"{batch}-2-impl",
                            },
                            "node_dependency_edges": {
                                f"{batch}-2-impl": [f"{batch}-1-impl"],
                            },
                        }),
                        encoding="utf-8",
                    )
                if write_sup:
                    hist = ledger.Ledger(str(sd))
                    hist.append_many([
                        {
                            "type": "supervisor_message", "graph": batch, "feature": "inputs",
                            "sample_ref": f"{batch}-1", "status": "planned", "reason": "depends_on=[]",
                        },
                        {
                            "type": "supervisor_message", "graph": batch, "feature": "outputs",
                            "sample_ref": f"{batch}-2", "status": "planned", "reason": 'depends_on=["inputs"]',
                        },
                    ])

                # Exact matching: task 2 has state; prefix-colliding batch/run IDs do NOT.
                self.assertTrue(plan_check._ledger_has_run_state(ledger_path, f"{batch}-2"))
                for non_match in (batch, f"{batch}-20", f"{batch}-2-1", f"{batch}-2-impl", f"{batch}-3"):
                    self.assertFalse(
                        plan_check._ledger_has_run_state(ledger_path, non_match),
                        f"{non_match!r} must not match {batch}-2",
                    )

                # Drive real bin/workro-run batch resume under PHI policy: task 2 has NO runs/<batch>-2 dir
                # and NO node event, yet its stricter phi decision MUST be recorded before stopping.
                spec_dir = self.state_dir.parent / f"specs-{batch}"
                spec_dir.mkdir(exist_ok=True)
                (spec_dir / "t1.md").write_text("Task 1 note.txt\n", encoding="utf-8")
                (spec_dir / "t2.md").write_text("Task 2 other.txt\n", encoding="utf-8")
                s1 = spec_dir / "t1.json"
                s2 = spec_dir / "t2.json"
                lock = "lockfile:k3.lock"
                s1.write_text(json.dumps({
                    "id": "inputs", "title": "inputs", "task_file": "t1.md", "allowed_files": ["note.txt"],
                    "verify": ["true"], "risk": "small", "shared_resources": [lock],
                }), encoding="utf-8")
                s2.write_text(json.dumps({
                    "id": "outputs", "title": "outputs", "task_file": "t2.md", "allowed_files": ["other.txt"],
                    "verify": ["true"], "risk": "small", "shared_resources": [lock],
                    "depends_on": [{"id": "inputs", "evidence": {"kind": "resource", "ref": lock}}],
                }), encoding="utf-8")

                merged_phi = write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "source": "PHI"})
                batch_cmd = [
                    str(self.driver),
                    "--task-spec", str(s1), "--task-spec", str(s2),
                    "--repo", REPO_KEY, "--data-level", "normal",
                    "--state-dir", str(sd), "--run-id", batch,
                    "--scope-check-off", "--poll-interval", "0.01", "--timeout", "10",
                ]
                env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
                env["HOME"] = str(self.home_dir)
                env["TMPDIR"] = str(self.scratch_tmp)
                env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
                env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
                env["PYTHONPATH"] = str(SRC_DIR)

                self.workro_log.unlink(missing_ok=True)
                proc_phi = subprocess.run(batch_cmd, env=env, text=True, capture_output=True, check=False, timeout=30)
                self.assertNotEqual(proc_phi.returncode, 0)
                self.assertIn(policy.DATA_LEVEL_NO_MODEL_REASON, proc_phi.stderr)
                self.assertEqual(self._read_log(self.workro_log), [])

                pin2 = sd / "runs" / f"{batch}-2" / "data-level" / "data-level.json"
                self.assertTrue(pin2.is_file(), f"missing recorded pin for {batch}-2")
                doc2 = policy.check_data_level_pin(pin2, expected_repo=REPO_KEY)
                self.assertEqual(doc2["data_level"], "phi")
                self.assertEqual(doc2["repo_policy_sha256"], merged_phi["sha256"])

                # Loosen policy back to normal: batch resume MUST stay stopped with data_level_phi_no_model!
                write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "repo_class": "normal"})
                proc_revive = subprocess.run(batch_cmd, env=env, text=True, capture_output=True, check=False, timeout=30)
                self.assertNotEqual(proc_revive.returncode, 0)
                self.assertIn(policy.DATA_LEVEL_NO_MODEL_REASON, proc_revive.stderr)
                self.assertEqual(self._read_log(self.workro_log), [])

        # Prefix-collision negative control through real bin/workro-run:
        # state for batch "k3p-1" task "k3p-1-1" and batch "k3p" task "k3p-10" must NOT match fresh run "k3p-1".
        sd_pfx = self.state_dir.parent / "state-k3p"
        sd_pfx.mkdir(parents=True, exist_ok=True)
        (sd_pfx / "run-metadata.json").write_text(
            json.dumps({"manifest_node_map": {"t1": "k3p-1-1-impl", "t10": "k3p-10-impl"}}),
            encoding="utf-8",
        )
        ledger.Ledger(str(sd_pfx)).append_many([
            {"type": "supervisor_message", "graph": "k3p-1", "feature": "t1", "sample_ref": "k3p-1-1", "status": "planned"},
            {"type": "supervisor_message", "graph": "k3p", "feature": "t10", "sample_ref": "k3p-10", "status": "planned"},
        ])
        self.assertFalse(plan_check._ledger_has_run_state(sd_pfx / "ledger.jsonl", "k3p-1"))
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "source": "PHI"})
        proc_fresh = self._run_driver(run_id="k3p-1", data_level="normal", extra_args=["--state-dir", str(sd_pfx)])
        self.assertNotEqual(proc_fresh.returncode, 0)
        self.assertIn(policy.DATA_LEVEL_NO_MODEL_REASON, proc_fresh.stderr)
        self.assertFalse((sd_pfx / "runs" / "k3p-1").exists(), "fresh prefix-colliding run must not record state")

    def test_k5_fresh_refused_run_leaves_state_dir_and_lock_absent(self) -> None:
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "repo_class": "normal"})
        lane = {
            "id": "agy-remote", "agent": "agy", "account_lane": "agy", "placement": "remote-a",
            "priority": 2, "key": "gateway", "status": "live", "entry": "orca orchestration worker-start",
            "submit_point": "dispatch accepted", "reject_codes": [17], "probe": "entry connectivity and identity",
        }
        (self.cfg_dir / "lanes.json").write_text(
            json.dumps({
                "stages": [{"name": "build", "placement_constraint": "any"}, {"name": "review", "placement_constraint": "any"}],
                "lanes": [lane],
            }),
            encoding="utf-8",
        )
        self._write_local_exec(extra={
            "orca": {
                "enabled": True, "command": "orca", "environment": "remote-a-env", "agents": ["grok"],
                "repo_selectors": {REPO_KEY: f"id:{PROJ_ID}"},
                "worker_identity": {"name": "Workro", "email": "workro@localhost"},
            }
        })
        # Non-stub shell orca so orca_session_env_error fires when session env vars are unset.
        orca_bin = self.stub_bin / "orca"
        orca_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        orca_bin.chmod(0o755)

        spec_dir = self.state_dir.parent / "k5-specs"
        spec_dir.mkdir(exist_ok=True)
        (spec_dir / "t1.md").write_text("Task 1 note.txt\n", encoding="utf-8")
        (spec_dir / "t2.md").write_text("Task 2 other.txt\n", encoding="utf-8")
        s1 = spec_dir / "t1.json"
        s2 = spec_dir / "t2.json"
        lock = "lockfile:k5.lock"
        s1.write_text(json.dumps({
            "id": "inputs", "title": "inputs", "task_file": "t1.md",
            "allowed_files": ["note.txt"], "verify": ["true"], "risk": "small",
            "shared_resources": [lock],
        }), encoding="utf-8")
        s2.write_text(json.dumps({
            "id": "outputs", "title": "outputs", "task_file": "t2.md",
            "allowed_files": ["other.txt"], "verify": ["true"], "risk": "small",
            "shared_resources": [lock],
            "depends_on": [{"id": "inputs", "evidence": {"kind": "resource", "ref": lock}}],
        }), encoding="utf-8")

        cases = (
            ("single_absent_state_dir", "single", False, "normal", "orca_session_env_missing"),
            ("single_existing_empty_state_dir", "single", True, "normal", "orca_session_env_missing"),
            ("dep_batch_absent_state_dir", "dep_batch", False, "normal", "orca_session_env_missing"),
            ("dep_batch_existing_empty_state_dir", "dep_batch", True, "normal", "orca_session_env_missing"),
            ("single_phi_absent_state_dir", "single", False, "phi", policy.DATA_LEVEL_NO_MODEL_REASON),
            ("dep_batch_phi_existing_empty_state_dir", "dep_batch", True, "phi", policy.DATA_LEVEL_NO_MODEL_REASON),
        )
        for label, mode, precreate_dir, data_level, expected_err in cases:
            with self.subTest(case=label):
                sd = self.state_dir.parent / f"k5-{label}"
                if sd.exists():
                    shutil.rmtree(sd)
                if precreate_dir:
                    sd.mkdir(parents=True)
                env = {
                    k: v for k, v in os.environ.items()
                    if k not in (
                        "ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR",
                        "ORCA_AGENT_SESSION_ID", "ORCA_AGENT_SESSION_SPAWN_TOKEN",
                    )
                }
                env["HOME"] = str(self.home_dir)
                env["TMPDIR"] = str(self.scratch_tmp)
                env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
                env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
                env["PYTHONPATH"] = str(SRC_DIR)

                if mode == "single":
                    cmd = [
                        str(self.driver),
                        "--task-file", str(self.task_file),
                        "--repo", REPO_KEY,
                        "--allowed-file", "note.txt",
                        "--verify", "true",
                        "--data-level", data_level,
                        "--title", "feat: k5 fresh single",
                        "--state-dir", str(sd),
                        "--run-id", f"k5s-{label}",
                        "--poll-interval", "0.01",
                        "--timeout", "10",
                    ]
                else:
                    cmd = [
                        str(self.driver),
                        "--task-spec", str(s1), "--task-spec", str(s2),
                        "--repo", REPO_KEY,
                        "--data-level", data_level,
                        "--state-dir", str(sd),
                        "--run-id", f"k5b-{label}",
                        "--poll-interval", "0.01",
                        "--timeout", "10",
                    ]
                proc = subprocess.run(cmd, env=env, text=True, capture_output=True, check=False, timeout=30)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(expected_err, proc.stderr)
                if precreate_dir:
                    self.assertEqual(list(sd.iterdir()), [], f"state dir must remain empty, found {list(sd.iterdir())}")
                else:
                    self.assertFalse(sd.exists(), f"state dir must stay absent, found {list(sd.iterdir()) if sd.exists() else []}")

    def test_k6_workro_run_interrupted_pin_update_keeps_old_record_and_next_resume_tightens(self) -> None:
        cases = (
            ("tighten_to_local_only", "k6-lo", {"local_only": True, "repo_class": "normal"}, "local_only", True),
            ("tighten_to_phi", "k6-phi", {"local_only": False, "source": "PHI"}, "phi", False),
        )
        for label, rid, tight_entry, expected_level, expect_resume_ok in cases:
            with self.subTest(case=label):
                self.workro_state.with_suffix(".fail_count").unlink(missing_ok=True)
                self._write_stubs(workro_overrides={"fail_at": {"cmd": "route", "node": f"{rid}-rev", "fail_times": 1}})
                merged_norm = write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "repo_class": "normal"})
                proc1 = self._run_driver(run_id=rid, data_level="normal")
                self.assertNotEqual(proc1.returncode, 0)

                pin_file = self.state_dir / "runs" / rid / "data-level" / "data-level.json"
                p1 = policy.check_data_level_pin(pin_file, expected_repo=REPO_KEY)
                self.assertEqual(p1["data_level"], "normal")
                self.assertEqual(p1["repo_policy_sha256"], merged_norm["sha256"])

                merged_tight = write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry=tight_entry)
                self.workro_log.unlink(missing_ok=True)
                self.orca_log.unlink(missing_ok=True)

                # Drive real bin/workro-run resume, crashing right after writing the temp pin file
                # and right before os.replace replaces data-level.json.
                crash_code = (
                    "import os, runpy, sys\n"
                    "from pathlib import Path\n"
                    f"sys.path.insert(0, {str(SRC_DIR)!r})\n"
                    "from workro import policy\n"
                    f"target = os.path.realpath({str(pin_file)!r})\n"
                    "real_replace = os.replace\n"
                    "def crash_replace(src, dst):\n"
                    "    if os.path.realpath(str(dst)) == target:\n"
                    f"        doc = policy.check_data_level_pin(Path(src), expected_repo={REPO_KEY!r})\n"
                    f"        assert doc['data_level'] == {expected_level!r}, doc\n"
                    "        raise OSError('simulated crash before replace')\n"
                    "    return real_replace(src, dst)\n"
                    "os.replace = crash_replace\n"
                    "driver = sys.argv.pop(1)\n"
                    "runpy.run_path(driver, run_name='__main__')\n"
                )
                resume_args = [
                    "--task-file", str(self.task_file),
                    "--repo", REPO_KEY,
                    "--allowed-file", "note.txt",
                    "--verify", "true",
                    "--data-level", "normal",
                    "--title", "feat: synthetic k6",
                    "--state-dir", str(self.state_dir),
                    "--run-id", rid,
                    "--poll-interval", "0.01",
                    "--timeout", "10",
                ]
                env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
                env["HOME"] = str(self.home_dir)
                env["TMPDIR"] = str(self.scratch_tmp)
                env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
                env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
                env["PYTHONPATH"] = str(SRC_DIR)
                proc_crash = subprocess.run(
                    [sys.executable, "-B", "-c", crash_code, str(self.driver), *resume_args],
                    env=env, text=True, capture_output=True, check=False, timeout=30,
                )
                self.assertNotEqual(proc_crash.returncode, 0)
                self.assertIn(policy.DATA_LEVEL_RECORD_WRITE_FAILED_REASON, proc_crash.stderr)
                self.assertEqual(self._read_log(self.workro_log), [])
                self.assertEqual(self._read_log(self.orca_log), [])

                # Old record must remain intact and valid, with no leftover temp files.
                p_after_crash = policy.check_data_level_pin(pin_file, expected_repo=REPO_KEY)
                self.assertEqual(p_after_crash["data_level"], "normal")
                self.assertEqual(p_after_crash["repo_policy_sha256"], merged_norm["sha256"])
                self.assertEqual(sorted(p.name for p in pin_file.parent.iterdir()), ["data-level.json"])

                # Next real bin/workro-run resume tightens the record cleanly.
                proc_next = self._run_driver(run_id=rid, data_level="normal")
                p_after_resume = policy.check_data_level_pin(pin_file, expected_repo=REPO_KEY)
                self.assertEqual(p_after_resume["data_level"], expected_level)
                self.assertEqual(p_after_resume["repo_policy_sha256"], merged_tight["sha256"])
                if expect_resume_ok:
                    self.assertEqual(proc_next.returncode, 0, msg=f"stderr={proc_next.stderr}\nstdout={proc_next.stdout}")
                    db = json.loads((self.state_dir / "stub-db.json").read_text(encoding="utf-8"))
                    self.assertEqual(db["handovers"][f"{rid}-rev"]["data_level"], "local_only")
                else:
                    self.assertNotEqual(proc_next.returncode, 0)
                    self.assertIn(policy.DATA_LEVEL_NO_MODEL_REASON, proc_next.stderr)
                    self.assertEqual(self._read_log(self.workro_log), [])
                    self.assertEqual(self._read_log(self.orca_log), [])


class RemoteDispatchVmSuitabilityDataLevelTests(CliFlowMixin, unittest.TestCase):
    """A1b: a local_only run that reaches remote dispatch hands check_vm_suitability local_only and is refused."""

    def test_a1b_local_only_run_reaching_remote_dispatch_hands_check_vm_suitability_local_only_and_refuses(self) -> None:
        write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "repo_class": "normal"})
        hist = ledger.Ledger(self.state)
        rec = exec_local.DispatchRecord(
            node_id="vm-impl-1",
            task_id="vm-task-1",
            attempt_id=1,
            lane="codex-vm-free",
            agent="codex",
            model="gpt-6.2-astra",
            effort="high",
            account_handle="acct-a1",
            target_repo_key=self.REPO,
            base_sha=self.base_sha,
            owned_files=("src/app.py",),
            spec_text="Update src/app.py cleanly.\n",
            node_type="implement",
            family="openai",
            fence=1,
            branch="workro/vm-impl-1",
        )
        seen_tasks = []
        real_check = vm_adapter.check_vm_suitability

        def spy_suitability(task, *args, **kwargs):
            seen_tasks.append(copy.deepcopy(dict(task)) if isinstance(task, dict) else task)
            return real_check(task, *args, **kwargs)

        def tighten_policy_to_local_only():
            write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": True, "repo_class": "normal"})
            return None

        with patch.object(vm_adapter, "check_vm_suitability", side_effect=spy_suitability):
            res = remote_dispatch.execute_remote(
                rec,
                placement="vm_free",
                ledger=hist,
                handover={"node": "vm-impl-1", "data_level": "normal", "acceptance": ["python3 -m unittest tests.test_a"]},
                config_dir=self.config_dir,
                now=1700000000.0,
                pre_submit_check=tighten_policy_to_local_only,
            )

        self.assertEqual(len(seen_tasks), 1, f"expected check_vm_suitability to be called once; got {seen_tasks!r}")
        self.assertEqual(seen_tasks[0].get("data_level"), "local_only")
        self.assertEqual((res.status, res.reason), ("rejected", "vm_unsuitable_data_level"))
        self.assertEqual(hist.read_events(), [])

    def test_dispatch_local_only_pin_allows_local_constraints_and_refuses_remote(self) -> None:
        write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": True, "repo_class": "normal"})
        (self.config_dir / "lanes.json").write_text(
            json.dumps({
                "stages": [{"name": "build", "placement_constraint": "any"}],
                "lanes": [
                    {
                        "id": "codex-local", "agent": "codex", "account_lane": "codex", "placement": "local",
                        "priority": 0, "key": "direct", "status": "live", "entry": "orca",
                        "submit_point": "local", "reject_codes": [1], "probe": "fixture", "source": "fixture",
                    },
                    {
                        "id": "agy-remote", "agent": "agy", "account_lane": "agy", "placement": "remote-a",
                        "priority": 1, "key": "direct", "status": "live", "entry": "scripts/cloud/agy-dispatch.sh",
                        "submit_point": "remote_dispatch_invoked", "reject_codes": [17], "probe": "fixture", "source": "fixture",
                    },
                ],
            }),
            encoding="utf-8",
        )
        hist = ledger.Ledger(self.state)
        run_dir = Path(self.state) / "runs" / "disp-lo"
        _, dl_level, _ = plan_check.pin_run_data_level(
            hist, run_dir, str(self.config_dir), self.REPO, "normal", run_id="disp-lo",
        )
        self.assertEqual(dl_level, "local_only")
        ho_doc = {
            "item_ref": "disp-lo-impl", "kind": "implement", "acceptance": ["true"], "data_level": "local_only",
            "source": {"plan_sha256": "a" * 64, "approval": "workro-run:disp-lo"},
            "owned_files": ["src/app.py"], "base_sha": self.base_sha,
        }
        hist.append_many([
            {
                "type": "handover", "node": "disp-lo-impl", "repo": self.REPO, "node_type": "implement",
                "risk": "small", "timestamp": "2026-12-22T00:00:00Z", "graph": json.dumps(ho_doc),
                "acceptance": ["true"], "data_level": "local_only",
            },
            {"type": "graph_accepted", "node": "disp-lo-impl", "graph": "disp-lo-impl", "data_level": "local_only"},
            {"type": "route", "node": "disp-lo-impl", "placement": "local", "lane": "codex-local", "agent": "codex"},
        ])
        events = hist.read_events()
        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.config_dir)}, clear=False):
            for allowed in ("any", "local", "host:local", "local_only", "codex@local", "lane:codex-local", "codex-local"):
                with self.subTest(allowed_placement=allowed):
                    self.assertIsNone(
                        cli._dispatch_data_level_refusal(hist, events, "disp-lo-impl", placement_override=allowed)
                    )
            for refused in ("remote-a", "host:remote-a", "agy@remote-a", "lane:agy-remote", "agy-remote"):
                with self.subTest(refused_placement=refused):
                    self.assertEqual(
                        cli._dispatch_data_level_refusal(hist, events, "disp-lo-impl", placement_override=refused),
                        "data_level_local_only",
                    )

    def test_ledger_run_data_level_does_not_collide_across_run_id_prefixes(self) -> None:
        hist = ledger.Ledger(self.state)
        hist.append_many([
            {"type": "handover", "node": "mix-1-impl", "data_level": "phi"},
            {"type": "handover", "node": "mix-impl", "data_level": "normal"},
        ])
        ledger_path = Path(self.state) / "ledger.jsonl"
        self.assertEqual(plan_check._ledger_run_data_level(ledger_path, "mix"), "normal")
        self.assertEqual(plan_check._ledger_run_data_level(ledger_path, "mix-1"), "phi")

    def test_f7_atomic_single_step_pin_update_leaves_valid_record_on_crash(self) -> None:
        m_norm = write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "repo_class": "normal"})
        hist = ledger.Ledger(self.state)
        run_dir = Path(self.state) / "runs" / "f7-atomic"
        pin_path, lv1, _ = plan_check.pin_run_data_level(
            hist, run_dir, str(self.config_dir), self.REPO, "normal", run_id="f7-atomic",
        )
        self.assertEqual(lv1, "normal")
        self.assertFalse((pin_path.parent / "sha256").exists())
        doc1 = policy.check_data_level_pin(pin_path, expected_repo=self.REPO)
        self.assertEqual(doc1["data_level"], "normal")
        self.assertEqual(doc1["repo_policy_sha256"], m_norm["sha256"])

        # Tighten to local_only and simulate a crash at os.replace: old record must remain intact and valid.
        m_lo = write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": True, "repo_class": "normal"})
        with patch("os.replace", side_effect=OSError("simulated crash")):
            with self.assertRaises(OSError):
                plan_check.pin_run_data_level(
                    hist, run_dir, str(self.config_dir), self.REPO, "normal", run_id="f7-atomic",
                )
        still_valid = policy.check_data_level_pin(pin_path, expected_repo=self.REPO)
        self.assertEqual(still_valid["data_level"], "normal")
        self.assertEqual(still_valid["repo_policy_sha256"], m_norm["sha256"])

        # Without crash, tightening replaces the record in exactly ONE os.replace call.
        real_replace = os.replace
        replace_calls = []

        def count_replace(src, dst):
            replace_calls.append((src, dst))
            return real_replace(src, dst)

        with patch("os.replace", side_effect=count_replace):
            pin_path2, lv2, _ = plan_check.pin_run_data_level(
                hist, run_dir, str(self.config_dir), self.REPO, "normal", run_id="f7-atomic",
            )
        self.assertEqual(lv2, "local_only")
        self.assertEqual(len(replace_calls), 1, f"expected 1 atomic os.replace; got {replace_calls!r}")
        doc2 = policy.check_data_level_pin(pin_path2, expected_repo=self.REPO)
        self.assertEqual(doc2["data_level"], "local_only")
        self.assertEqual(doc2["repo_policy_sha256"], m_lo["sha256"])


class Round2CommandBoundaryTests(CliFlowMixin, unittest.TestCase):
    """F1, F3, and F5 driven through real bin/workro and bin/workro-run with no data-level env vars."""

    def _clean_cli_env(self, *, cfg_dir: str | None = None) -> dict:
        env = {
            k: v for k, v in os.environ.items()
            if not k.startswith("WORKRO_") and not k.startswith("ORCA_")
        }
        env["HOME"] = str(self.root / "home")
        Path(env["HOME"]).mkdir(exist_ok=True)
        env["PYTHONPATH"] = str(SRC_DIR)
        if cfg_dir is not None:
            env["WORKRO_CONFIG_DIR"] = cfg_dir
        return env

    def _run_real_workro(self, *args: str, state_dir: str | None = None, cfg_dir: str | None = None):
        cmd = [str(REAL_WORKRO_BIN), "--state-dir", state_dir or self.state, *args]
        proc = subprocess.run(
            cmd,
            env=self._clean_cli_env(cfg_dir=cfg_dir or str(self.config_dir)),
            text=True, capture_output=True, check=False, timeout=30,
        )
        lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
        payload = json.loads(lines[-1]) if lines else {}
        return proc.returncode, payload, proc.stderr

    def _run_printed_command(self, next_cmd_line: str):
        tokens = shlex.split(next_cmd_line)
        env = self._clean_cli_env()
        idx = 0
        while idx < len(tokens) and "=" in tokens[idx] and not tokens[idx].startswith("/"):
            key, val = tokens[idx].split("=", 1)
            env[key] = val
            idx += 1
        cmd = tokens[idx:]
        proc = subprocess.run(cmd, env=env, text=True, capture_output=True, check=False, timeout=30)
        lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
        payload = json.loads(lines[-1]) if lines else {}
        return proc.returncode, payload, proc.stderr, cmd, env

    def _write_r2_disk_configs(self, *, remote_only: bool = False):
        fx = copy.deepcopy(load_replay_fixture("R2"))
        fx["snapshot"]["taken_at"] = datetime.now(timezone.utc).isoformat()
        config = fx["config"]
        if not any(s.get("name") == "build" for s in config["lanes"].get("stages", [])):
            config["lanes"]["stages"].append({"name": "build", "placement_constraint": "any"})
        for rating in list(config["routing"]["ratings"]):
            if rating.get("task_type") == "review":
                impl_r = copy.deepcopy(rating)
                impl_r["id"] = "impl-" + rating["id"]
                impl_r["task_type"] = "implement"
                config["routing"]["ratings"].append(impl_r)
        if remote_only:
            config["lanes"]["lanes"] = [
                lane for lane in config["lanes"]["lanes"] if lane.get("placement") != "local"
            ]
        self.write_operator_configs(
            routing=config["routing"],
            lanes=config["lanes"],
            limits=config["limits"],
        )
        return config, fx["snapshot"]

    def _seed_claimed_node(
        self,
        node_id: str,
        *,
        run_id: str | None = None,
        placement: str | None = None,
        lane: str | None = None,
        model: str = "gpt-6.2-astra",
        owned_files: list[str] | None = None,
    ):
        hist = ledger.Ledger(self.state)
        ho = {
            "item_ref": node_id,
            "repo": self.REPO,
            "acceptance": ["true"],
            "risk_tier": "small",
            "handed_at": "2026-12-22T00:00:00Z",
            "kind": "implement",
            "data_level": "normal",
            "base_sha": self.base_sha,
            "owned_files": list(owned_files) if owned_files is not None else ["src/app.py"],
            "source": {
                "plan_sha256": self.PLAN_SHA,
                "approval": f"workro-run:{run_id}" if run_id else "appr-plain-cli",
            },
        }
        events = [
            {
                "type": "handover", "node": node_id, "repo": self.REPO, "node_type": "implement",
                "risk": "small", "timestamp": "2026-12-22T00:00:00Z", "graph": json.dumps(ho),
                "acceptance": ["true"], "data_level": "normal",
            },
            {"type": "graph_accepted", "node": node_id, "graph": node_id, "data_level": "normal"},
            {"type": "claim", "node": node_id, "attempt": 1, "fence": 1, "status": "claimed"},
        ]
        if placement is not None:
            events.append({
                "type": "route", "node": node_id, "attempt": 1, "fence": 1,
                "placement": placement, "lane": lane or "codex-cloud",
                "agent": "codex", "model": model, "effort": "high",
                "account": "acct-a5", "family": "openai", "single_legal_candidate": False,
                "reason": "routed", "timestamp": 1700000001.0,
            })
        hist.append_many(events)
        return hist

    def test_f1_printed_retry_command_obeys_recorded_level_without_env(self) -> None:
        write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "repo_class": "normal"})
        catalog_routing = {
            "ratings": [{
                "id": "impl-codex", "source": "owner line", "task_type": "implement",
                "agent": "codex", "family": "openai", "group": "openai",
                "model": "gpt-6.2-astra", "effort": "high", "priority": 0,
            }],
            "groups": {"openai": ["openai"]},
            "group_members": {"openai": ["acct-a5"]},
            "model_tiers": {"gpt-6.2-astra": "L"},
        }
        catalog_lanes = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {
                    "id": "codex-cloud", "agent": "codex", "account_lane": "codex",
                    "placement": "cursor_cloud", "priority": 0, "key": "direct", "status": "live",
                    "entry": "scripts/cloud/cursor-dispatch.sh",
                    "submit_point": "remote_dispatch_invoked",
                    "reject_codes": [17], "probe": "fixture", "source": "fixture",
                },
                {
                    "id": "codex-local", "agent": "codex", "account_lane": "codex",
                    "placement": "local", "priority": 1, "key": "direct", "status": "live",
                    "entry": "orca",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": [17], "probe": "fixture", "source": "fixture",
                },
            ],
        }
        from workro import orca_probe

        stub_bin = self.root / "stub-bin"
        stub_bin.mkdir(exist_ok=True)
        orca_stub = stub_bin / "orca"
        help_text = (
            "Usage: orca orchestration worker-start\n"
            + " ".join(sorted(orca_probe.REQUIRED_WORKER_START_FLAGS))
            + "\nAgents: "
            + ", ".join(sorted(orca_probe.VALID_ORCA_AGENTS))
            + "\n"
        )
        orca_stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "if '--help' in args:\n"
            f"    print({help_text!r})\n"
            "elif 'repo' in args and 'list' in args:\n"
            f"    print(json.dumps({{'ok': True, 'result': {{'repos': [{{'id': {self.REPO_PROJECT_ID!r}, 'path': {str(self.repo_dir)!r}}}]}}}}))\n"
            "else:\n"
            "    print(json.dumps({'ok': True, 'result': {}}))\n",
            encoding="utf-8",
        )
        orca_stub.chmod(0o755)
        self.write_operator_configs(routing=catalog_routing, lanes=catalog_lanes)
        (self.config_dir / "accept-policy.json").write_text(
            json.dumps({"repos": {self.REPO: {"repo": self.REPO, "verify_commands": ["true"]}}}),
            encoding="utf-8",
        )
        (self.config_dir / "local-exec.json").write_text(
            json.dumps({
                "repos": {self.REPO: str(self.repo_dir)},
                "repo_push_urls": {self.REPO: f"https://github.com/{self.REPO}.git"},
                "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
                "entries": {"orca_cmd": str(orca_stub), "git_cmd": "git"},
            }),
            encoding="utf-8",
        )
        rid = "f1-disp"
        node_id = f"{rid}-impl"
        hist = self._seed_claimed_node(node_id, run_id=rid, placement="cursor_cloud", lane="codex-cloud")
        task_file = self.root / "f1-task.md"
        task_file.write_text("Update src/app.py only.\n", encoding="utf-8")

        driver_cmd = [
            str(REAL_DRIVER_BIN),
            "--task-file", str(task_file),
            "--repo", self.REPO,
            "--allowed-file", "src/app.py",
            "--verify", "true",
            "--data-level", "normal",
            "--title", "feat: f1 printed command",
            "--state-dir", self.state,
            "--config-dir", str(self.config_dir),
            "--run-id", rid,
            "--scope-check-off",
            "--poll-interval", "0.01",
            "--timeout", "10",
        ]
        proc = subprocess.run(
            driver_cmd,
            env=self._clean_cli_env(cfg_dir=str(self.config_dir)),
            text=True, capture_output=True, check=False, timeout=30,
        )
        self.assertNotEqual(proc.returncode, 0)
        next_lines = [
            ln.split("Next command:", 1)[1].strip()
            for ln in proc.stderr.splitlines()
            if ln.startswith("Next command:")
        ]
        self.assertTrue(next_lines, f"expected printed Next command in stderr:\n{proc.stderr}")
        printed_dispatch_cmd = next_lines[-1]
        self.assertIn(f"dispatch {node_id}", printed_dispatch_cmd)
        self.assertNotIn("WORKRO_RUN_DATA_LEVEL", printed_dispatch_cmd)

        # Tighten the run's recorded level to local_only, then LOOSEN repo-policy.json back to normal!
        write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": True, "repo_class": "normal"})
        plan_check.pin_run_data_level(
            hist, Path(self.state) / "runs" / rid, str(self.config_dir), self.REPO, "normal", run_id=rid,
        )
        write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "repo_class": "normal"})

        # Execute the EXACT printed retry command with no extra env vars.
        rc_lo, doc_lo, err_lo, _, run_env = self._run_printed_command(printed_dispatch_cmd)
        self.assertNotIn("WORKRO_RUN_DATA_LEVEL_PATH", run_env)
        self.assertEqual(rc_lo, 1, err_lo)
        self.assertEqual(doc_lo.get("reason"), "data_level_local_only")
        self.assertFalse(doc_lo.get("submitted", True))
        self.assertFalse(any(ev.get("type") == "submit" for ev in hist.read_events()))

        # Now tighten the same run's recorded level to phi, then LOOSEN repo-policy.json back to normal!
        write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "source": "PHI"})
        with self.assertRaises(policy.DataLevelStop):
            plan_check.pin_run_data_level(
                hist, Path(self.state) / "runs" / rid, str(self.config_dir), self.REPO, "normal", run_id=rid,
            )
        write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "repo_class": "normal"})

        rc_phi, doc_phi, err_phi, _, _ = self._run_printed_command(printed_dispatch_cmd)
        self.assertEqual(rc_phi, 1, err_phi)
        self.assertEqual(doc_phi.get("reason"), policy.DATA_LEVEL_NO_MODEL_REASON)
        self.assertFalse(doc_phi.get("submitted", True))
        self.assertFalse(any(ev.get("type") == "submit" for ev in hist.read_events()))

        # Printed route retry command: driver fails at route (missing readings), then after tightening
        # run to phi (and loosening policy back to normal), running the printed workro route command
        # refuses with data_level_phi_no_model and records no route event.
        rid_rt = "f1-rt"
        node_rt = f"{rid_rt}-impl"
        self._seed_claimed_node(node_rt, run_id=rid_rt, placement=None, owned_files=["src/other.py"])
        driver_rt_cmd = [
            str(REAL_DRIVER_BIN),
            "--task-file", str(task_file),
            "--repo", self.REPO,
            "--allowed-file", "src/other.py",
            "--verify", "true",
            "--data-level", "normal",
            "--title", "feat: f1 printed route command",
            "--state-dir", self.state,
            "--config-dir", str(self.config_dir),
            "--run-id", rid_rt,
            "--scope-check-off",
            "--poll-interval", "0.01",
            "--timeout", "10",
        ]
        proc_rt = subprocess.run(
            driver_rt_cmd,
            env=self._clean_cli_env(cfg_dir=str(self.config_dir)),
            text=True, capture_output=True, check=False, timeout=30,
        )
        self.assertNotEqual(proc_rt.returncode, 0)
        rt_next_lines = [
            ln.split("Next command:", 1)[1].strip()
            for ln in proc_rt.stderr.splitlines()
            if ln.startswith("Next command:")
        ]
        self.assertTrue(rt_next_lines, f"expected printed route Next command in stderr:\n{proc_rt.stderr}")
        printed_route_cmd = rt_next_lines[-1]
        self.assertIn(f"route {node_rt}", printed_route_cmd)

        write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "source": "PHI"})
        with self.assertRaises(policy.DataLevelStop):
            plan_check.pin_run_data_level(
                hist, Path(self.state) / "runs" / rid_rt, str(self.config_dir), self.REPO, "normal", run_id=rid_rt,
            )
        write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "repo_class": "normal"})

        rc_rt, doc_rt, err_rt, _, _ = self._run_printed_command(printed_route_cmd)
        self.assertEqual(rc_rt, 1, err_rt)
        self.assertEqual(doc_rt.get("reason"), policy.DATA_LEVEL_NO_MODEL_REASON)
        self.assertFalse(any(ev.get("type") == "route" and ev.get("node") == node_rt for ev in hist.read_events()))

    def test_f3_route_and_dispatch_reread_policy_tighten_invalid_unreadable_missing(self) -> None:
        config, snapshot = self._write_r2_disk_configs(remote_only=False)
        write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "repo_class": "normal"})

        # 1. Policy tightened between route and dispatch -> saved remote route is refused, nothing submitted.
        rid = "f3-run"
        nid = f"{rid}-impl"
        hist = self._seed_claimed_node(nid, run_id=rid, placement="cursor_cloud", lane="codex-cloud")
        plan_check.pin_run_data_level(
            hist, Path(self.state) / "runs" / rid, str(self.config_dir), self.REPO, "normal", run_id=rid,
        )

        # Tighten policy to local_only on disk (run pin is still normal).
        write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": True, "repo_class": "normal"})
        rc, doc, err = self._run_real_workro("dispatch", nid, "--spec-file", str(self.spec_file))
        self.assertEqual(rc, 1, err)
        self.assertEqual(doc.get("reason"), "data_level_local_only")
        self.assertFalse(doc.get("submitted", True))
        self.assertFalse(any(ev.get("type") == "submit" for ev in hist.read_events()))

        # Tighten policy to phi on disk -> both route and dispatch refuse with data_level_phi_no_model.
        write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "source": "PHI"})
        rc_d_phi, doc_d_phi, _ = self._run_real_workro("dispatch", nid, "--spec-file", str(self.spec_file))
        self.assertEqual((rc_d_phi, doc_d_phi.get("reason")), (1, policy.DATA_LEVEL_NO_MODEL_REASON))
        rc_r_phi, doc_r_phi, _ = self._run_real_workro("route", nid)
        self.assertEqual((rc_r_phi, doc_r_phi.get("reason")), (1, policy.DATA_LEVEL_NO_MODEL_REASON))

        # 2. Policy digest invalid -> named stop in BOTH route and dispatch before any launch.
        write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "repo_class": "normal"})
        pol = json.loads((self.config_dir / "repo-policy.json").read_text(encoding="utf-8"))
        pol["sha256"] = "0" * 64
        (self.config_dir / "repo-policy.json").write_text(json.dumps(pol), encoding="utf-8")
        rc_r_dig, doc_r_dig, _ = self._run_real_workro("route", nid)
        self.assertEqual((rc_r_dig, doc_r_dig.get("reason")), (1, policy.POLICY_DIGEST_INVALID_REASON))
        rc_d_dig, doc_d_dig, _ = self._run_real_workro("dispatch", nid, "--spec-file", str(self.spec_file))
        self.assertEqual((rc_d_dig, doc_d_dig.get("reason")), (1, policy.POLICY_DIGEST_INVALID_REASON))

        # 3. Policy unreadable -> named stop in BOTH route and dispatch before any launch.
        (self.config_dir / "repo-policy.json").write_text("{corrupt", encoding="utf-8")
        rc_r_bad, doc_r_bad, _ = self._run_real_workro("route", nid)
        self.assertEqual((rc_r_bad, doc_r_bad.get("reason")), (1, policy.POLICY_UNREADABLE_REASON))
        rc_d_bad, doc_d_bad, _ = self._run_real_workro("dispatch", nid, "--spec-file", str(self.spec_file))
        self.assertEqual((rc_d_bad, doc_d_bad.get("reason")), (1, policy.POLICY_UNREADABLE_REASON))

        # 4. Policy missing: node belonging to a run with a recorded level is refused;
        #    plain CLI node without a recorded level behaves as at the base.
        (self.config_dir / "repo-policy.json").unlink()
        rc_r_miss, doc_r_miss, _ = self._run_real_workro("route", nid)
        self.assertEqual((rc_r_miss, doc_r_miss.get("reason")), (1, policy.POLICY_MISSING_REASON))
        rc_d_miss, doc_d_miss, _ = self._run_real_workro("dispatch", nid, "--spec-file", str(self.spec_file))
        self.assertEqual((rc_d_miss, doc_d_miss.get("reason")), (1, policy.POLICY_MISSING_REASON))

        # Plain CLI node without a recorded pin: behaves as at the base (routes to local lane, not repo_policy_missing).
        plain_nid = "plain-cli-n1"
        self._seed_claimed_node(plain_nid, run_id=None, placement=None, owned_files=["src/other.py"])
        out, err_io = io.StringIO(), io.StringIO()
        with patch("workro.cli.readings.snapshot", return_value=snapshot), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err_io):
            plain_rc = cli.main(["--state-dir", self.state, "route", plain_nid])
        plain_doc = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual(plain_rc, 0, plain_doc)
        self.assertEqual(plain_doc["decision"]["placement"], "local")
        self.assertIsNone(
            cli._dispatch_data_level_refusal(hist, hist.read_events(), plain_nid)
        )

    def test_f5_vm_accept_records_level_and_obeys_f1_f3_f4(self) -> None:
        merged_norm = write_synthetic_repo_policy(
            self.config_dir, self.REPO, entry={"local_only": False, "repo_class": "normal"},
        )
        lanes = {
            "stages": [{"name": "build", "placement_constraint": "any"}],
            "lanes": [{
                "id": "instabox-vm", "agent": "vm", "account_lane": "instabox", "placement": "vm_pro",
                "priority": 0, "key": "none", "status": "live", "entry": "scripts/vm/instabox.sh",
                "submit_point": "lease acquired", "reject_codes": [1], "probe": "fixture", "source": "fixture",
            }],
        }
        self.write_operator_configs(lanes=lanes)
        (self.config_dir / "accept-policy.json").write_text(
            json.dumps({"repos": {self.REPO: {"repo": self.REPO, "verify_commands": ["true"]}}}),
            encoding="utf-8",
        )
        (self.config_dir / "local-exec.json").write_text(
            json.dumps({
                "repos": {self.REPO: str(self.repo_dir)},
                "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
                "orca_command": "orca",
                "git_command": "git",
            }),
            encoding="utf-8",
        )
        spec_dir = self.root / "f5-specs"
        spec_dir.mkdir()
        vm_spec = {
            "id": "v1",
            "type": "vm_accept",
            "sha": self.base_sha,
            "verify": ["python3 -m unittest tests.test_a"],
            "risk": "small",
            "depends_on": [],
        }
        vm_spec_path = spec_dir / "v1.json"
        vm_spec_path.write_text(json.dumps(vm_spec), encoding="utf-8")

        batch = "f5b"
        rid = f"{batch}-1"
        node_id = f"{rid}-vm-accept"
        hist = ledger.Ledger(self.state)

        # Drive vm_accept through real workro commands until dispatch refuses (e.g. vm_entry_failed),
        # leaving a saved vm_pro route in the ledger.
        class _StopAfterRoute(RuntimeError):
            pass

        printed_dispatch_cmd = []

        def fake_run_json(cmd, env, cfg_dir, step, st_cmd, **kwargs):
            if step.startswith("dispatch "):
                printed_dispatch_cmd.append(f"WORKRO_CONFIG_DIR={shlex.quote(cfg_dir)} {shlex.join(cmd)}")
                raise _StopAfterRoute()
            proc = subprocess.run(cmd, env=env, text=True, capture_output=True, check=False, timeout=30)
            self.assertEqual(proc.returncode, 0, f"{step} failed: stdout={proc.stdout}\nstderr={proc.stderr}")
            return json.loads(proc.stdout.strip().splitlines()[-1])

        vm_args = type("Args", (), {
            "repo": self.REPO, "config_dir": str(self.config_dir), "data_level": "normal",
            "risk": "small", "timeout": 10.0,
        })()
        with self.assertRaises(_StopAfterRoute):
            dispatch.drive_vm_accept((1, str(vm_spec_path), vm_spec), None, batch, vm_args, hist, fake_run_json)

        # 1. Recorded pin exists with data_level="normal" and merged policy digest.
        pin_file = Path(self.state) / "runs" / rid / "data-level" / "data-level.json"
        self.assertTrue(pin_file.is_file(), "vm_accept must record runs/<rid>/data-level/data-level.json")
        pin_doc = policy.check_data_level_pin(pin_file, expected_repo=self.REPO)
        self.assertEqual(pin_doc["data_level"], "normal")
        self.assertEqual(pin_doc["repo_policy_sha256"], merged_norm["sha256"])
        self.assertTrue(printed_dispatch_cmd)

        # 2. F3 on vm_accept: policy tightened to local_only -> saved vm_pro route refused by dispatch.
        write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": True, "repo_class": "normal"})
        rc_lo, doc_lo, err_lo, _, _ = self._run_printed_command(printed_dispatch_cmd[0])
        self.assertEqual((rc_lo, doc_lo.get("reason")), (1, "data_level_local_only"), err_lo)

        # F3: policy digest invalid -> refused in route and dispatch.
        pol = json.loads((self.config_dir / "repo-policy.json").read_text(encoding="utf-8"))
        pol["sha256"] = "0" * 64
        (self.config_dir / "repo-policy.json").write_text(json.dumps(pol), encoding="utf-8")
        rc_dig_r, doc_dig_r, _ = self._run_real_workro("route", node_id, "--placement", "vm_pro")
        self.assertEqual((rc_dig_r, doc_dig_r.get("reason")), (1, policy.POLICY_DIGEST_INVALID_REASON))
        rc_dig_d, doc_dig_d, _, _, _ = self._run_printed_command(printed_dispatch_cmd[0])
        self.assertEqual((rc_dig_d, doc_dig_d.get("reason")), (1, policy.POLICY_DIGEST_INVALID_REASON))

        # F3: policy file missing on recorded vm_accept run -> refused with repo_policy_missing.
        (self.config_dir / "repo-policy.json").unlink()
        rc_m_r, doc_m_r, _ = self._run_real_workro("route", node_id, "--placement", "vm_pro")
        self.assertEqual((rc_m_r, doc_m_r.get("reason")), (1, policy.POLICY_MISSING_REASON))
        rc_m_d, doc_m_d, _, _, _ = self._run_printed_command(printed_dispatch_cmd[0])
        self.assertEqual((rc_m_d, doc_m_d.get("reason")), (1, policy.POLICY_MISSING_REASON))

        # 3. F4 + F1 on vm_accept: tighten policy to local_only and resume batch via real bin/workro-run ->
        #    records local_only before stopping; loosening policy back to normal keeps BOTH batch resume AND
        #    printed retry command refused with data_level_local_only!
        merged_lo = write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": True, "repo_class": "normal"})
        batch_cmd = [
            str(REAL_DRIVER_BIN),
            "--task-spec", str(vm_spec_path),
            "--repo", self.REPO,
            "--data-level", "normal",
            "--state-dir", self.state,
            "--config-dir", str(self.config_dir),
            "--run-id", batch,
            "--poll-interval", "0.01",
            "--timeout", "10",
        ]
        proc_f4 = subprocess.run(
            batch_cmd, env=self._clean_cli_env(cfg_dir=str(self.config_dir)),
            text=True, capture_output=True, check=False, timeout=30,
        )
        self.assertNotEqual(proc_f4.returncode, 0)
        self.assertIn("data_level_local_only", proc_f4.stderr)
        pin_lo = policy.check_data_level_pin(pin_file, expected_repo=self.REPO)
        self.assertEqual(pin_lo["data_level"], "local_only")
        self.assertEqual(pin_lo["repo_policy_sha256"], merged_lo["sha256"])

        # Loosen policy back to normal: batch resume AND printed retry dispatch/route commands stay refused!
        write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "repo_class": "normal"})
        proc_revive = subprocess.run(
            batch_cmd, env=self._clean_cli_env(cfg_dir=str(self.config_dir)),
            text=True, capture_output=True, check=False, timeout=30,
        )
        self.assertNotEqual(proc_revive.returncode, 0)
        self.assertIn("data_level_local_only", proc_revive.stderr)

        rc_f1_d, doc_f1_d, err_f1_d, _, _ = self._run_printed_command(printed_dispatch_cmd[0])
        self.assertEqual((rc_f1_d, doc_f1_d.get("reason")), (1, "data_level_local_only"), err_f1_d)
        self.assertFalse(doc_f1_d.get("submitted", True))

        rc_f1_r, doc_f1_r, _ = self._run_real_workro("route", node_id, "--placement", "vm_pro")
        self.assertEqual((rc_f1_r, doc_f1_r.get("reason")), (1, "data_level_local_only"))
        self.assertFalse(any(ev.get("type") == "submit" for ev in hist.read_events()))

    def _seed_vm_accept_node(self, node_id: str, *, placement: str | None = None) -> tuple[ledger.Ledger, Path]:
        hist = ledger.Ledger(self.state)
        ho = {
            "item_ref": node_id,
            "repo": self.REPO,
            "acceptance": ["python3 -m unittest tests.test_a"],
            "risk_tier": "small",
            "handed_at": "2026-12-22T00:00:00Z",
            "kind": "vm_accept",
            "data_level": "normal",
            "base_sha": self.base_sha,
        }
        ho_path = self.root / f"{node_id}-handover.json"
        ho_path.write_text(json.dumps(ho), encoding="utf-8")
        events = [
            {
                "type": "handover", "node": node_id, "repo": self.REPO, "node_type": "vm_accept",
                "risk": "small", "timestamp": "2026-12-22T00:00:00Z", "graph": json.dumps(ho),
                "acceptance": ho["acceptance"], "data_level": "normal",
            },
            {"type": "graph_accepted", "node": node_id, "graph": node_id, "data_level": "normal"},
            {"type": "claim", "node": node_id, "attempt": 1, "fence": 1, "status": "claimed"},
        ]
        if placement is not None:
            events.append({
                "type": "route", "node": node_id, "attempt": 1, "fence": 1,
                "placement": placement, "lane": "instabox-vm", "agent": "vm",
                "single_legal_candidate": False, "reason": "routed", "timestamp": 1700000001.0,
            })
        hist.append_many(events)
        return hist, ho_path

    def test_k1_route_and_dispatch_record_stricter_level_and_fail_closed_on_write_error(self) -> None:
        config, snapshot = self._write_r2_disk_configs(remote_only=False)
        config["lanes"]["lanes"].append({
            "id": "instabox-vm", "agent": "vm", "account_lane": "instabox", "placement": "vm_pro",
            "priority": 0, "key": "none", "status": "live", "entry": "scripts/vm/instabox.sh",
            "submit_point": "lease acquired", "reject_codes": [1], "probe": "fixture", "source": "fixture",
        })
        self.write_operator_configs(routing=config["routing"], lanes=config["lanes"], limits=config["limits"])

        cases = (
            ("implement_route_phi", "implement", "route", {"local_only": False, "source": "PHI"}, "phi", policy.DATA_LEVEL_NO_MODEL_REASON),
            ("implement_dispatch_local_only", "implement", "dispatch", {"local_only": True, "repo_class": "normal"}, "local_only", "data_level_local_only"),
            ("implement_dispatch_phi", "implement", "dispatch", {"local_only": False, "repo_class": "phi"}, "phi", policy.DATA_LEVEL_NO_MODEL_REASON),
            ("vm_accept_route_local_only", "vm_accept", "route", {"local_only": True, "repo_class": "normal"}, "local_only", "data_level_local_only"),
            ("vm_accept_dispatch_local_only", "vm_accept", "dispatch", {"local_only": True, "repo_class": "normal"}, "local_only", "data_level_local_only"),
            ("vm_accept_route_phi", "vm_accept", "route", {"local_only": False, "source": "PHI"}, "phi", policy.DATA_LEVEL_NO_MODEL_REASON),
            ("vm_accept_dispatch_phi", "vm_accept", "dispatch", {"local_only": False, "repo_class": "phi"}, "phi", policy.DATA_LEVEL_NO_MODEL_REASON),
        )
        for idx, (label, kind, cmd_name, tight_entry, expected_level, expected_reason) in enumerate(cases, start=1):
            with self.subTest(case=label):
                write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "repo_class": "normal"})
                rid = f"k1-{idx}"
                if kind == "implement":
                    nid = f"{rid}-impl"
                    hist = self._seed_claimed_node(
                        nid, run_id=rid,
                        placement="cursor_cloud" if cmd_name == "dispatch" else None,
                        lane="codex-cloud" if cmd_name == "dispatch" else None,
                        owned_files=[f"src/k1_{idx}.py"],
                    )
                    spec_path = self.spec_file
                    extra = ()
                else:
                    nid = f"{rid}-vm-accept"
                    hist, spec_path = self._seed_vm_accept_node(
                        nid, placement="vm_pro" if cmd_name == "dispatch" else None,
                    )
                    extra = ("--placement", "vm_pro")
                plan_check.pin_run_data_level(
                    hist, Path(self.state) / "runs" / rid, str(self.config_dir), self.REPO, "normal", run_id=rid,
                )

                # Tighten policy on disk; real workro route/dispatch MUST record the stricter level before stopping.
                merged_tight = write_synthetic_repo_policy(self.config_dir, self.REPO, entry=tight_entry)
                if cmd_name == "route":
                    rc1, doc1, err1 = self._run_real_workro("route", nid, *extra)
                else:
                    rc1, doc1, err1 = self._run_real_workro("dispatch", nid, "--spec-file", str(spec_path), *extra)
                self.assertEqual((rc1, doc1.get("reason")), (1, expected_reason), err1)

                pin_file = Path(self.state) / "runs" / rid / "data-level" / "data-level.json"
                pinned = policy.check_data_level_pin(pin_file, expected_repo=self.REPO)
                self.assertEqual(pinned["data_level"], expected_level)
                self.assertEqual(pinned["repo_policy_sha256"], merged_tight["sha256"])

                # Loosen policy back to normal: the run MUST stay stopped or restricted!
                write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "repo_class": "normal"})
                if cmd_name == "route":
                    rc2, doc2, err2 = self._run_real_workro("route", nid, *extra)
                else:
                    rc2, doc2, err2 = self._run_real_workro("dispatch", nid, "--spec-file", str(spec_path), *extra)
                self.assertEqual((rc2, doc2.get("reason")), (1, expected_reason), err2)
                self.assertFalse(any(ev.get("type") == "submit" and ev.get("node") == nid for ev in hist.read_events()))

        # Plain CLI node (belongs to no run): behaves as at the base (does not record a run pin;
        # loosening policy allows routing again).
        with self.subTest(case="no_run_node_behaves_as_base"):
            plain_nid = "plain-k1-norun"
            self._seed_claimed_node(plain_nid, run_id=None, placement=None, owned_files=["src/plain_k1.py"])
            write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "source": "PHI"})
            rc_phi, doc_phi, _ = self._run_real_workro("route", plain_nid)
            self.assertEqual((rc_phi, doc_phi.get("reason")), (1, policy.DATA_LEVEL_NO_MODEL_REASON))
            write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "repo_class": "normal"})
            out, err_io = io.StringIO(), io.StringIO()
            with patch("workro.cli.readings.snapshot", return_value=snapshot), \
                    patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.config_dir)}, clear=False), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err_io):
                rc_ok = cli.main(["--state-dir", self.state, "route", plain_nid])
            doc_ok = json.loads(out.getvalue().strip().splitlines()[-1])
            self.assertEqual(rc_ok, 0, doc_ok)
            self.assertTrue(doc_ok["routed"])

        # Unwritable pin directory -> stop with named reason and route/submit nothing.
        for cmd_name in ("route", "dispatch"):
            with self.subTest(case=f"write_failure_{cmd_name}"):
                write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "repo_class": "normal"})
                rid = f"k1-ro-{cmd_name}"
                nid = f"{rid}-impl"
                hist = self._seed_claimed_node(
                    nid, run_id=rid,
                    placement="local" if cmd_name == "dispatch" else None,
                    lane="grok-local" if cmd_name == "dispatch" else None,
                    owned_files=[f"src/ro_{cmd_name}.py"],
                )
                pin_path, _, _ = plan_check.pin_run_data_level(
                    hist, Path(self.state) / "runs" / rid, str(self.config_dir), self.REPO, "normal", run_id=rid,
                )
                pin_dir = pin_path.parent
                os.chmod(pin_dir, 0o500)
                self.addCleanup(lambda d=pin_dir: os.chmod(d, 0o700) if d.exists() else None)
                write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": True, "repo_class": "normal"})
                if cmd_name == "route":
                    rc_w, doc_w, err_w = self._run_real_workro("route", nid)
                    self.assertFalse(any(ev.get("type") == "route" and ev.get("node") == nid for ev in hist.read_events()))
                else:
                    rc_w, doc_w, err_w = self._run_real_workro("dispatch", nid, "--spec-file", str(self.spec_file))
                    self.assertFalse(doc_w.get("submitted", True))
                    self.assertFalse(any(ev.get("type") == "submit" and ev.get("node") == nid for ev in hist.read_events()))
                self.assertEqual((rc_w, doc_w.get("reason")), (1, policy.DATA_LEVEL_RECORD_WRITE_FAILED_REASON), err_w)

    def test_k4_tightening_preserves_draft_split_node_data_restrictions(self) -> None:
        config, snapshot = self._write_r2_disk_configs(remote_only=False)

        def seed_split_child(
            sd: str, child_id: str, child_data: dict, *, route_placement: str | None = None
        ) -> ledger.Ledger:
            hist = ledger.Ledger(sd)
            split_nodes = [{
                "id": child_id,
                "type": "implement",
                "risk": "small",
                "hard_deps": [],
                "owned_files": [f"src/{child_id}.py"],
                "mainline": f"ho-{child_id}",
                "stages": [{"name": "build"}],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": f"appr-{child_id}"},
                "data": child_data,
            }]
            split_raw = json.dumps(split_nodes, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
            split_sha = hashlib.sha256(split_raw).hexdigest()
            split_dir = Path(sd) / "handover-splits"
            split_dir.mkdir(parents=True, exist_ok=True)
            split_file = Path(cli._split_path(f"ho-{child_id}", sd))
            split_file.write_bytes(split_raw)
            persisted = {
                "item_ref": f"ho-{child_id}",
                "kind": "implement",
                "acceptance": ["true"],
                "data_level": "normal",
                "base_sha": self.base_sha,
                "source": {"plan_sha256": self.PLAN_SHA, "approval": f"appr-{child_id}"},
            }
            events = [
                {
                    "type": "handover", "node": f"ho-{child_id}", "repo": self.REPO, "node_type": "implement",
                    "risk": "small", "timestamp": "2026-12-22T00:00:00Z", "graph": json.dumps(persisted),
                    "acceptance": ["true"], "data_level": "normal", "split_sha256": split_sha,
                },
                {"type": "graph_accepted", "node": f"ho-{child_id}", "graph": f"ho-{child_id}", "data_level": "normal"},
                {"type": "claim", "node": child_id, "attempt": 1, "fence": 1, "status": "claimed"},
            ]
            if route_placement is not None:
                events.append({
                    "type": "route", "node": child_id, "attempt": 1, "fence": 1,
                    "placement": route_placement, "lane": "codex-cloud",
                    "agent": "codex", "model": "gpt-6.2-astra", "effort": "high",
                    "account": "acct-a5", "family": "openai", "single_legal_candidate": False,
                    "reason": "routed", "timestamp": 1700000001.0,
                })
            hist.append_many(events)
            return hist

        route_cases = (
            ("phi_under_local_only_policy", {"repo_class": "phi", "task_local_only": False, "no_model_read": []}, "local_only", (1, False, policy.DATA_LEVEL_NO_MODEL_REASON)),
            ("phi_under_normal_policy", {"repo_class": "phi", "task_local_only": False, "no_model_read": []}, "normal", (1, False, policy.DATA_LEVEL_NO_MODEL_REASON)),
            ("phi_under_phi_policy", {"repo_class": "phi", "task_local_only": False, "no_model_read": []}, "phi", (1, False, policy.DATA_LEVEL_NO_MODEL_REASON)),
            ("phi_under_missing_policy", {"repo_class": "phi", "task_local_only": False, "no_model_read": []}, "missing", (1, False, policy.DATA_LEVEL_NO_MODEL_REASON)),
            ("restricted_class_and_task_local_only_preserved_under_local_only_policy", {"repo_class": "restricted", "task_local_only": True, "no_model_read": []}, "local_only", (0, True, None)),
        )
        for idx, (label, child_data, pol_mode, expected) in enumerate(route_cases, start=1):
            with self.subTest(route_case=label):
                if pol_mode == "missing":
                    (self.config_dir / "repo-policy.json").unlink(missing_ok=True)
                elif pol_mode == "phi":
                    write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "source": "PHI"})
                elif pol_mode == "local_only":
                    write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": True, "repo_class": "normal"})
                else:
                    write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "repo_class": "normal"})

                sd = str(self.root / f"k4-rt-state-{idx}")
                cid = f"k4-rt-{idx}"
                hist = seed_split_child(sd, cid, child_data)
                seen_nodes: list[dict] = []
                real_route_node = cli.route_node

                def spy_route(node_arg, *r_args, **r_kwargs):
                    seen_nodes.append(copy.deepcopy(node_arg))
                    return real_route_node(node_arg, *r_args, **r_kwargs)

                out, err_io = io.StringIO(), io.StringIO()
                with patch("workro.cli.readings.snapshot", return_value=snapshot), \
                        patch.object(cli, "route_node", side_effect=spy_route), \
                        patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.config_dir)}, clear=False), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err_io):
                    rc = cli.main(["--state-dir", sd, "route", cid])
                doc = json.loads(out.getvalue().strip().splitlines()[-1])
                exp_rc, exp_routed, exp_reason = expected
                self.assertEqual((rc, doc.get("routed"), doc.get("reason")), (exp_rc, exp_routed, exp_reason), doc)
                if exp_routed:
                    self.assertEqual(len(seen_nodes), 1)
                    self.assertEqual(seen_nodes[0]["data"]["repo_class"], "restricted")
                    self.assertTrue(seen_nodes[0]["data"]["task_local_only"])
                    self.assertEqual(doc["decision"]["placement"], "local")
                else:
                    self.assertEqual(seen_nodes, [], "phi child must stop before routing")
                    self.assertFalse(any(ev.get("type") == "route" and ev.get("node") == cid for ev in hist.read_events()))

        # Tightening helper also preserves non-empty no_model_read when data_level tightens to local_only.
        with self.subTest(route_case="merge_preserves_no_model_read_on_tighten"):
            merged_data = cli._merge_stricter_node_data(
                cli._derive_node_data(self.REPO, "local_only", config),
                {"repo_class": "normal", "task_local_only": False, "no_model_read": ["secret.env"]},
            )
            self.assertEqual(
                merged_data,
                {"repo_class": "local_only", "task_local_only": True, "no_model_read": ["secret.env"]},
            )

        # Dispatch callers (cli.py ~1850 and dispatch.py ~1255) must also enforce child node data restrictions
        # (phi, non-empty no_model_read, task_local_only=True) under normal repo policy.
        write_synthetic_repo_policy(self.config_dir, self.REPO, entry={"local_only": False, "repo_class": "normal"})
        dispatch_cases = (
            ("dispatch_phi_child", {"repo_class": "phi", "task_local_only": False, "no_model_read": []}, policy.DATA_LEVEL_NO_MODEL_REASON, True),
            ("dispatch_no_model_read_child", {"repo_class": "normal", "task_local_only": False, "no_model_read": ["secret.env"]}, "file_isolation_unavailable", False),
            ("dispatch_task_local_only_child_remote_route", {"repo_class": "normal", "task_local_only": True, "no_model_read": []}, "data_level_local_only", True),
        )
        for idx, (label, child_data, expected_reason, also_direct_dispatch) in enumerate(dispatch_cases, start=1):
            with self.subTest(dispatch_case=label):
                sd = str(self.root / f"k4-disp-state-{idx}")
                cid = f"k4-disp-{idx}"
                hist = seed_split_child(sd, cid, child_data, route_placement="cursor_cloud")
                rc_d, doc_d, err_d = self._run_real_workro("dispatch", cid, "--spec-file", str(self.spec_file), state_dir=sd)
                self.assertEqual((rc_d, doc_d.get("submitted"), doc_d.get("reason")), (1, False, expected_reason), err_d)
                if also_direct_dispatch:
                    with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.config_dir)}, clear=False):
                        d_rc, d_doc = dispatch.dispatch_node(
                            ledger=hist, node_id=cid, spec_file=str(self.spec_file),
                            find_node_context=cli._find_node_context, handover_record_loader=cli._handover_record,
                        )
                    self.assertEqual((d_rc, d_doc.get("dispatched"), d_doc.get("reason")), (1, False, expected_reason), d_doc)
                self.assertFalse(any(ev.get("type") == "submit" and ev.get("node") == cid for ev in hist.read_events()))


if __name__ == "__main__":
    unittest.main()
