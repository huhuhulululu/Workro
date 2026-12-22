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
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"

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

        # Also refused inside _split_route_fn before route_node when lanes.json is absent on disk and load_config is mocked.
        (self.config_dir / "lanes.json").unlink()
        with patch.object(cli, "load_config", return_value=config), \
                patch.object(cli.keyallow, "make_key_allow_provider", return_value=object()), \
                patch.object(cli.readings, "snapshot", return_value=snapshot), \
                patch.object(cli, "route_node", wraps=cli.route_node) as route_spy2:
            code2, payload2, _, replies2 = self._run_split(route_fn=None)
        self.assertEqual(code2, 1)
        self.assertIn("data_level_local_only", payload2["finding"])
        self.assertEqual(route_spy2.call_count, 0)
        self.assertEqual(replies2, [])

    def test_split_decompose_node_uses_derived_local_only_not_hardcoded_normal(self) -> None:
        write_synthetic_repo_policy(self.config_dir, "example/repo", entry={"local_only": True, "repo_class": "normal"})
        config, snapshot = _diagnose_fixture(include_local=True)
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
        sha_file = pin_dir / "sha256"
        self.assertTrue(pin_file.is_file())
        self.assertTrue(sha_file.is_file())
        self.assertEqual(stat.S_IMODE(pin_file.stat().st_mode), 0o400)
        self.assertEqual(stat.S_IMODE(sha_file.stat().st_mode), 0o400)
        digest = sha_file.read_text(encoding="ascii").strip()
        pinned = policy.check_data_level_pin(pin_file, digest, expected_repo=REPO_KEY)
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
        pinned = policy.check_data_level_pin(
            pin_dir / "data-level.json",
            (pin_dir / "sha256").read_text(encoding="ascii").strip(),
            expected_repo=REPO_KEY,
        )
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
        pinned_op = policy.check_data_level_pin(
            pin_op_dir / "data-level.json",
            (pin_op_dir / "sha256").read_text(encoding="ascii").strip(),
            expected_repo=REPO_KEY,
        )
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
        p1 = policy.check_data_level_pin(
            pin_dir / "data-level.json",
            (pin_dir / "sha256").read_text(encoding="ascii").strip(),
            expected_repo=REPO_KEY,
        )
        self.assertEqual(p1["data_level"], "normal")

        # Tighten policy to local_only between start and resume (operator still passes normal).
        merged_lo = write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "normal"})
        proc2 = self._run_driver(run_id="res-tight", data_level="normal")
        self.assertEqual(proc2.returncode, 0, msg=f"stderr={proc2.stderr}\nstdout={proc2.stdout}")
        p2 = policy.check_data_level_pin(
            pin_dir / "data-level.json",
            (pin_dir / "sha256").read_text(encoding="ascii").strip(),
            expected_repo=REPO_KEY,
        )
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
        p_phi = policy.check_data_level_pin(
            pin_phi_dir / "data-level.json",
            (pin_phi_dir / "sha256").read_text(encoding="ascii").strip(),
            expected_repo=REPO_KEY,
        )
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
        dl_path, dl_digest, dl_level, _ = plan_check.pin_run_data_level(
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
        pin_env = {
            "WORKRO_CONFIG_DIR": str(self.config_dir),
            policy.RUN_DATA_LEVEL_PATH_ENV: str(dl_path),
            policy.RUN_DATA_LEVEL_SHA256_ENV: dl_digest,
        }
        with patch.dict(os.environ, pin_env, clear=False):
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


if __name__ == "__main__":
    unittest.main()
