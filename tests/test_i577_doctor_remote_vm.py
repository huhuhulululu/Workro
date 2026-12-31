"""Regression tests for Item 577 Card c8a: D7-04 doctor checks, D7-06 multi-stack remote_suite/vm_adapter, and keyallow P2."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import unittest
from unittest.mock import patch

from tests import config_test_dir
from tests._helpers_route import (
    build_env,
    make_account,
    make_lane,
    make_node,
    make_rating,
)
from tests._helpers_doctor import (
    DoctorTestBase,
    _clean_limits,
    _clean_routing,
    _lane,
    _live_local_lanes,
)
from tests.test_keyallow import SAMPLE_LANES_CFG, _make_fake_runner, _write_config_dir
from tests.test_remote_suite import FAKE_ENTRY, _git, _write_cfg
from workro import automerge, doctor, keyallow, policy, remote_suite as rs, route, vm_adapter


def _sealed_repo_policy(
    repos: dict,
    *,
    legacy_policy_path: str | None = None,
) -> dict:
    doc: dict = {"version": 1, "repos": repos}
    if legacy_policy_path is not None:
        doc["legacy_policy_path"] = legacy_policy_path
    doc["sha256"] = policy.policy_digest(doc)
    return doc


def _make_custom_stack_repo(root: Path, name: str, files: dict[str, str]) -> tuple[Path, str]:
    repo = root / name
    repo.mkdir(parents=True, exist_ok=True)
    for rel_path, content in files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", f"initial commit for {name}")
    tree_sha = _git(repo, "rev-parse", "HEAD^{tree}")
    return repo, tree_sha


class TestD704DoctorConfigValidation(DoctorTestBase):
    """D7-04: doctor validates repo-policy.json, config.json, routing.json, and local-exec.json fail-closed."""

    def test_valid_optional_configs_pass_cleanly(self) -> None:
        self._write_clean_base(with_gateway=True)
        repos = {"example/app": {"local_only": True, "source": "operator"}}
        self._write_json("repo-policy.json", _sealed_repo_policy(repos, legacy_policy_path="legacy-policy.json"))
        self._write_json("legacy-policy.json", {"repos": repos})
        self._write_json(
            "local-exec.json",
            {
                "repos": {"example/app": str(self.cap_dir / "app")},
                "remote_suite": {
                    "script": str(FAKE_ENTRY),
                    "timeout_s": 30,
                    "log_limit_bytes": 4096,
                    "suite_cmd": "pytest -q",
                    "suite_cmd_by_repo": {"example/web": "npm test"},
                },
                "vm_verify_commands": {
                    "example/app": ["pytest -q"],
                    "example/web": ["npm test"],
                },
            },
        )
        code, stdout, stderr = self._invoke()
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(json.loads(stdout), {"ok": True, "findings": []})

    def test_repo_policy_corrupt_unsealed_or_broken_legacy_fails_closed(self) -> None:
        self._write_clean_base()

        # 1. Corrupt JSON
        (self.cfg_dir / "repo-policy.json").write_text("{broken", encoding="utf-8")
        res = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res["ok"])
        self.assertTrue(any(f["check"] == "repo_policy_invalid" and f["severity"] == "error" for f in res["findings"]))

        # 2. Non-object JSON
        (self.cfg_dir / "repo-policy.json").write_text("[]", encoding="utf-8")
        res = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res["ok"])
        self.assertTrue(any(f["check"] == "repo_policy_invalid" and f["severity"] == "error" for f in res["findings"]))

        # 3. Symlinked repo-policy.json
        real_pol = self.cap_dir / "secret-policy-target.json"
        real_pol.write_text(json.dumps(_sealed_repo_policy({"example/app": {"local_only": True}})), encoding="utf-8")
        (self.cfg_dir / "repo-policy.json").unlink()
        (self.cfg_dir / "repo-policy.json").symlink_to(real_pol)
        res = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res["ok"])
        self.assertTrue(any(f["check"] == "repo_policy_invalid" and f["severity"] == "error" for f in res["findings"]))
        self.assertNotIn("secret-policy-target.json", json.dumps(res))

        # 4. Unsealed / tampered sha256 digest
        (self.cfg_dir / "repo-policy.json").unlink()
        tampered = _sealed_repo_policy({"example/app": {"local_only": True}})
        tampered["repos"]["example/app"]["local_only"] = False
        self._write_json("repo-policy.json", tampered)
        res = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res["ok"])
        self.assertTrue(
            any(f["check"] == "repo_policy_digest_invalid" and f["severity"] == "error" for f in res["findings"])
        )

        # 5. Missing sha256 field (unsealed)
        self._write_json("repo-policy.json", {"version": 1, "repos": {"example/app": {"local_only": True}}})
        res = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res["ok"])
        self.assertTrue(
            any(f["check"] == "repo_policy_digest_invalid" and f["severity"] == "error" for f in res["findings"])
        )

        # 6. Forbidden reserved provenance key on disk
        with_prov = _sealed_repo_policy({"example/app": {"local_only": True}})
        with_prov[policy.REPO_PROVENANCE_KEY] = {"example/app": "trusted_normal"}
        self._write_json("repo-policy.json", with_prov)
        res = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res["ok"])
        self.assertTrue(any(f["check"] == "repo_policy_invalid" and f["severity"] == "error" for f in res["findings"]))

        # 7. Configured legacy_policy_path points to missing file
        self._write_json(
            "repo-policy.json",
            _sealed_repo_policy({"example/app": {"local_only": True}}, legacy_policy_path="missing-legacy.json"),
        )
        res = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res["ok"])
        self.assertTrue(any(f["check"] == "repo_policy_invalid" and f["severity"] == "error" for f in res["findings"]))

    def test_config_json_malformed_or_invalid_fields_fail_closed(self) -> None:
        self._write_clean_base()

        # Corrupt JSON
        (self.cfg_dir / "config.json").write_text("{bad-json", encoding="utf-8")
        res = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res["ok"])
        self.assertTrue(any(f["check"] == "config_json_invalid" and f["severity"] == "error" for f in res["findings"]))

        # Non-object JSON
        (self.cfg_dir / "config.json").write_text('["bad"]', encoding="utf-8")
        res = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res["ok"])
        self.assertTrue(any(f["check"] == "config_json_invalid" and f["severity"] == "error" for f in res["findings"]))

        # Symlink rejected
        target_cfg = self.cap_dir / "linked-config-sentinel.json"
        target_cfg.write_text("{}", encoding="utf-8")
        (self.cfg_dir / "config.json").unlink()
        (self.cfg_dir / "config.json").symlink_to(target_cfg)
        res = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res["ok"])
        self.assertTrue(any(f["check"] == "config_json_invalid" and f["severity"] == "error" for f in res["findings"]))
        self.assertNotIn("linked-config-sentinel.json", json.dumps(res))
        (self.cfg_dir / "config.json").unlink()

        bad_docs = (
            ("shell_gateway_cmd", {"gateway_cmd": "/bin/sh", "gateway_prefix": "gw"}),
            ("relative_gateway_cmd", {"gateway_cmd": "bin/gw", "gateway_prefix": "gw"}),
            ("padded_gateway_prefix", {"gateway_cmd": "/opt/workro-example/bin/gw", "gateway_prefix": " gw "}),
            ("traversal_legacy_path", {"legacy_repo_policy_path": "../escape.json"}),
            ("non_str_vm_provider", {"vm_provider_cmd": 123}),
            ("invalid_key_paths", {"key_paths": ["not-a-dict"]}),
        )
        for label, bad_doc in bad_docs:
            with self.subTest(case=label):
                self._write_json("config.json", bad_doc)
                res = doctor.run_doctor(config_dir=self.cfg_dir)
                self.assertFalse(res["ok"], res)
                self.assertTrue(
                    any(f["check"] == "config_json_invalid" and f["severity"] == "error" for f in res["findings"]),
                    res,
                )

    def test_routing_json_schema_violations_fail_closed(self) -> None:
        self._write_clean_base()
        bad_routings = (
            ("empty_object", {}),
            ("ratings_not_list", {**_clean_routing(), "ratings": "not-a-list"}),
            ("malformed_rating_entry", {**_clean_routing(), "ratings": [{"id": "incomplete"}]}),
            ("unknown_top_level_key", {**_clean_routing(), "unexpected_field": True}),
            ("bad_disabled_models", {**_clean_routing(), "disabled_models": ["auto"]}),
        )
        for label, bad_routing in bad_routings:
            with self.subTest(case=label):
                self._write_json("routing.json", bad_routing)
                res = doctor.run_doctor(config_dir=self.cfg_dir)
                self.assertFalse(res["ok"], res)
                self.assertTrue(
                    any(f["check"] == "routing_config_invalid" and f["severity"] == "error" for f in res["findings"]),
                    res,
                )

        # Minimal empty routing.json passes only when lanes.json declares no lanes.
        self._write_json("routing.json", {})
        self._write_json("lanes.json", {"lanes": []})
        self.assertEqual(doctor.run_doctor(config_dir=self.cfg_dir), {"ok": True, "findings": []})
        # Even with no lanes, malformed or unknown-key routing.json still fails closed.
        self._write_json("routing.json", {"unexpected_field": True})
        res_bad_empty_lanes = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res_bad_empty_lanes["ok"], res_bad_empty_lanes)
        self.assertTrue(
            any(
                f["check"] == "routing_config_invalid" and f["severity"] == "error"
                for f in res_bad_empty_lanes["findings"]
            ),
            res_bad_empty_lanes,
        )

    def test_local_exec_json_malformed_or_bad_schema_fails_closed(self) -> None:
        self._write_clean_base()
        bad_local_execs = (
            ("repos_not_dict", {"repos": []}),
            ("orca_cmd_int", {"entries": {"orca_cmd": 7}}),
            ("invalid_agent_key", {"agents": {"unknown_agent": "codex"}}),
            ("invalid_remote_suite_shell", {"remote_suite": {"script": "/bin/sh"}}),
            ("invalid_remote_suite_cmd", {"remote_suite": {"script": str(FAKE_ENTRY), "suite_cmd": ""}}),
            ("invalid_vm_verify_commands_type", {"vm_verify_commands": "pytest -q"}),
            ("invalid_vm_verify_commands_empty", {"vm_verify_commands": {"example/app": []}}),
            ("invalid_vm_verify_commands_repo", {"vm_verify_commands": {"../escape": ["pytest -q"]}}),
        )
        for label, doc in bad_local_execs:
            with self.subTest(case=label):
                self._write_json("local-exec.json", doc)
                res = doctor.run_doctor(config_dir=self.cfg_dir)
                self.assertFalse(res["ok"], res)
                self.assertTrue(
                    any(f["check"] == "local_exec_invalid" and f["severity"] == "error" for f in res["findings"]),
                    res,
                )


class TestD704DoctorAgentCommandsAndProbe(DoctorTestBase):
    """D7-04: CLI checks respect local-exec.json contract, and --probe fails ok only on live lane failures."""

    def test_agent_commands_skipped_without_local_exec_and_checked_when_present(self) -> None:
        self._write_clean_base()
        self.assertFalse((self.cfg_dir / "local-exec.json").exists())

        empty_dir = self.cap_dir / "empty-path"
        empty_dir.mkdir()
        env = self._plug_env(PATH=str(empty_dir))

        # Absent local-exec.json skips agent command checks cleanly.
        res_absent = doctor.run_doctor(config_dir=self.cfg_dir, env=env)
        self.assertEqual(res_absent, {"ok": True, "findings": []})

        # Once local-exec.json is present, missing live local agent CLIs and orca fail closed.
        self._write_json("local-exec.json", {})
        res = doctor.run_doctor(config_dir=self.cfg_dir, env=env)
        self.assertFalse(res["ok"], res)
        missing = [f for f in res["findings"] if f["check"] == "agent_command_missing"]
        self.assertEqual(len(missing), 3, res)
        self.assertEqual(
            sorted(f["detail"] for f in missing),
            [
                "agent claude missing claude",
                "agent codex missing codex",
                "orca missing orca",
            ],
        )
        self.assertTrue(all(f["severity"] == "error" for f in missing))

        # Custom ORCA_CLI_COMMAND is checked without leaking directory paths.
        env_custom = self._plug_env(PATH=str(empty_dir), ORCA_CLI_COMMAND="/secret-dir/missing-orca")
        res_custom = doctor.run_doctor(config_dir=self.cfg_dir, env=env_custom)
        self.assertFalse(res_custom["ok"], res_custom)
        self.assertNotIn("secret-dir", json.dumps(res_custom))
        self.assertTrue(
            any(f["check"] == "agent_command_missing" and f["detail"] == "orca missing missing-orca" for f in res_custom["findings"])
        )

        # Once all required commands exist on PATH, findings are clean.
        bindir = self._install_commands("codex", "claude", "orca")
        res_ok = doctor.run_doctor(config_dir=self.cfg_dir, env=self._plug_env(PATH=str(bindir)))
        self.assertEqual(res_ok, {"ok": True, "findings": []})

    def test_probe_non_live_only_failure_warns_only(self) -> None:
        self._write_json("routing.json", _clean_routing())
        self._write_json("limits.json", _clean_limits())
        lanes_doc = {
            "stages": [{"name": "build", "placement_constraint": "any"}],
            "lanes": [
                _lane("codex-local", "codex", "local", status="entry_present_unprobed"),
                _lane("claude-local", "claude", "local", status="stopped"),
            ],
        }
        lanes_path = self._write_json("lanes.json", lanes_doc)
        before_bytes = lanes_path.read_bytes()

        res = doctor.run_doctor(
            config_dir=self.cfg_dir,
            probe=True,
            probe_runner=lambda argv, timeout=None, env=None: (1, "", "HTTP 401 Unauthorized"),
        )
        self.assertTrue(res["ok"], res)
        self.assertFalse(res["probe"]["applied"])
        self.assertEqual(lanes_path.read_bytes(), before_bytes)
        self.assertFalse(any(f["check"] == "all_lane_probes_failed" for f in res["findings"]), res)
        failed = [f for f in res["findings"] if f["check"] == "lane_probe_failed"]
        self.assertEqual(len(failed), 2, res)
        self.assertTrue(all(f["severity"] == "warn" for f in failed))

    def test_probe_all_failed_with_live_lane_reports_error(self) -> None:
        self._write_json("routing.json", _clean_routing())
        self._write_json("limits.json", _clean_limits())
        lanes_doc = {
            "stages": [{"name": "build", "placement_constraint": "any"}],
            "lanes": [
                {**_lane("codex-local", "codex", "local", status="live"), "entry": "/opt/fake/codex"},
                {**_lane("claude-local", "claude", "local", status="entry_present_unprobed"), "entry": "/opt/fake/claude"},
            ],
        }
        lanes_path = self._write_json("lanes.json", lanes_doc)
        before_bytes = lanes_path.read_bytes()

        res = doctor.run_doctor(
            config_dir=self.cfg_dir,
            probe=True,
            probe_runner=lambda argv, timeout=None, env=None: (1, "", "HTTP 401 Unauthorized"),
        )
        self.assertFalse(res["ok"], res)
        self.assertFalse(res["probe"]["ok"])
        self.assertFalse(res["probe"]["applied"])
        self.assertEqual(lanes_path.read_bytes(), before_bytes)
        all_failed = [f for f in res["findings"] if f["check"] == "all_lane_probes_failed"]
        self.assertEqual(len(all_failed), 1, res)
        self.assertEqual(all_failed[0]["severity"], "error")

    def test_probe_partial_pass_keeps_non_live_failure_as_warn_and_ok_true(self) -> None:
        self._write_json("routing.json", _clean_routing())
        self._write_json("limits.json", _clean_limits())
        lanes_doc = {
            "stages": [{"name": "build", "placement_constraint": "any"}],
            "lanes": [
                {**_lane("codex-local", "codex", "local", status="live"), "entry": "/opt/fake/codex"},
                {**_lane("claude-local", "claude", "local", status="entry_present_unprobed"), "entry": "/opt/fake/claude"},
            ],
        }
        self._write_json("lanes.json", lanes_doc)

        def partial_runner(argv, timeout=None, env=None):
            if "codex" in argv[0]:
                return 0, "OK\n", ""
            return 1, "", "HTTP 401 Unauthorized"

        res = doctor.run_doctor(
            config_dir=self.cfg_dir,
            probe=True,
            probe_runner=partial_runner,
        )
        self.assertTrue(res["ok"], res)
        self.assertFalse(any(f["check"] == "all_lane_probes_failed" for f in res["findings"]))
        failed = [f for f in res["findings"] if f["check"] == "lane_probe_failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["severity"], "warn")


class TestD706RemoteSuiteMultiStack(unittest.TestCase):
    """D7-06: remote_suite supports per-repo and operator-configured suite commands while keeping Workro default."""

    def setUp(self) -> None:
        self._td = config_test_dir()
        self.root = Path(os.path.realpath(self._td.name))
        self.cfg_dir = self.root / "config"
        self.cfg_dir.mkdir(mode=0o700)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_default_workro_suite_cmd_remains_unittest(self) -> None:
        repo, tree_sha = _make_custom_stack_repo(
            self.root,
            "workro-default",
            {"tests/test_ok.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n"},
        )
        _write_cfg(self.cfg_dir, {"remote_suite": {"script": str(FAKE_ENTRY), "timeout_s": 15, "log_limit_bytes": 4096}})

        seen: list[list[str]] = []

        def fake_runner(argv, *, cwd=None, env=None, timeout=None):
            seen.append(list(argv))
            return (0, "OK\n", "")

        status, rc, _log, reason = rs.run_remote_suite(
            tree_sha, repo_path=repo, config_dir=self.cfg_dir, runner=fake_runner,
        )
        self.assertEqual((status, rc, reason), ("passed", 0, "suite_passed"))
        self.assertEqual(seen[1][3:], ["--suite-cmd", rs.SUITE_CMD])

    def test_per_repo_suite_cmd_runs_non_unittest_repos_end_to_end(self) -> None:
        py_repo, py_sha = _make_custom_stack_repo(
            self.root,
            "py-app",
            {"check_suite.py": "print('PYTEST_STACK_OK')\n"},
        )
        node_repo, node_sha = _make_custom_stack_repo(
            self.root,
            "node-app",
            {"package.json": '{"name": "demo"}\n', "check.py": "print('NODE_STACK_OK')\n"},
        )
        _write_cfg(
            self.cfg_dir,
            {
                "repos": {
                    "example/py-app": str(py_repo),
                    "example/node-app": str(node_repo),
                },
                "remote_suite": {
                    "script": str(FAKE_ENTRY),
                    "timeout_s": 15,
                    "log_limit_bytes": 4096,
                    "suite_cmd": "python3 check_suite.py",
                    "suite_cmd_by_repo": {
                        "example/py-app": "python3 check_suite.py",
                        "example/node-app": "python3 check.py",
                        "example/swift-app": "swift test",
                    },
                },
            },
        )

        # 1. Auto-inferred repo via local-exec.json repos mapping (node-app runs check.py, not unittest!)
        status, rc, log, reason = rs.run_remote_suite(node_sha, repo_path=node_repo, config_dir=self.cfg_dir)
        self.assertEqual((status, rc, reason), ("passed", 0, "suite_passed"))
        self.assertIn("NODE_STACK_OK", log)

        # 2. Explicit repo override picks swift test command
        calls: list[list[str]] = []

        def capture_runner(argv, *, cwd=None, env=None, timeout=None):
            calls.append(list(argv))
            return (0, "SWIFT_OK\n", "")

        status2, rc2, _log2, reason2 = rs.run_remote_suite(
            py_sha, repo_path=py_repo, config_dir=self.cfg_dir, repo="example/swift-app", runner=capture_runner,
        )
        self.assertEqual((status2, rc2, reason2), ("passed", 0, "suite_passed"))
        self.assertEqual(calls[1][3:], ["--suite-cmd", "swift test"])

        # 3. Explicit suite_cmd kwarg overrides config per call
        calls.clear()
        status3, rc3, _log3, reason3 = rs.run_remote_suite(
            py_sha,
            repo_path=py_repo,
            config_dir=self.cfg_dir,
            repo="example/swift-app",
            suite_cmd="npm test",
            runner=capture_runner,
        )
        self.assertEqual((status3, rc3, reason3), ("passed", 0, "suite_passed"))
        self.assertEqual(calls[1][3:], ["--suite-cmd", "npm test"])

    def test_invalid_suite_cmd_and_ambiguous_repo_refused_fail_closed(self) -> None:
        repo, tree_sha = _make_custom_stack_repo(self.root, "bad-app", {"README.md": "demo\n"})
        ran: list[list[str]] = []

        def forbid_runner(argv, *, cwd=None, env=None, timeout=None):
            ran.append(list(argv))
            return (0, "", "")

        bad_configs = (
            {"script": str(FAKE_ENTRY), "suite_cmd": ""},
            {"script": str(FAKE_ENTRY), "suite_cmd": " pytest -q "},
            {"script": str(FAKE_ENTRY), "suite_cmd": "pytest -q\nrm -rf /"},
            {"script": str(FAKE_ENTRY), "suite_cmd": 123},
            {"script": str(FAKE_ENTRY), "suite_cmd": "x" * (rs.MAX_SUITE_CMD_LEN + 1)},
            {"script": str(FAKE_ENTRY), "suite_cmd": "TOKEN=ghp_" + "A" * 36 + " pytest"},
            {"script": str(FAKE_ENTRY), "suite_cmd_by_repo": ["not-a-dict"]},
            {"script": str(FAKE_ENTRY), "suite_cmd_by_repo": {"../escape": "pytest -q"}},
            {"script": str(FAKE_ENTRY), "suite_cmd_by_repo": {"example/app": ""}},
        )
        for bad_rs in bad_configs:
            with self.subTest(bad_rs=bad_rs):
                _write_cfg(self.cfg_dir, {"remote_suite": bad_rs})
                res = rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir, runner=forbid_runner)
                self.assertEqual(res, ("refused", None, "", "suite_entry_invalid"))
        self.assertEqual(ran, [])

        # Ambiguous repos pointing to the same realpath with different suite commands fails closed.
        _write_cfg(
            self.cfg_dir,
            {
                "repos": {"example/a": str(repo), "example/b": str(repo)},
                "remote_suite": {
                    "script": str(FAKE_ENTRY),
                    "suite_cmd_by_repo": {"example/a": "pytest -q", "example/b": "npm test"},
                },
            },
        )
        self.assertEqual(
            rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir, runner=forbid_runner),
            ("refused", None, "", "suite_entry_invalid"),
        )
        self.assertEqual(ran, [])

        # Invalid explicit suite_cmd or repo kwarg fails closed.
        _write_cfg(self.cfg_dir, {"remote_suite": {"script": str(FAKE_ENTRY)}})
        self.assertEqual(
            rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir, suite_cmd="pytest\nid", runner=forbid_runner),
            ("refused", None, "", "suite_entry_invalid"),
        )
        self.assertEqual(
            rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir, repo="../bad", runner=forbid_runner),
            ("refused", None, "", "suite_entry_invalid"),
        )
        self.assertEqual(ran, [])

    def test_automerge_passes_repo_to_remote_suite_for_suite_cmd_by_repo(self) -> None:
        remote = self.root / "remote.git"
        work = self.root / "work"
        _git(self.root, "init", "--bare", "-q", "-b", "main", str(remote))
        _git(self.root, "init", "-q", "-b", "main", str(work))
        _git(work, "remote", "add", "origin", str(remote))
        (work / "check_web.py").write_text("print('WEB_REPO_SUITE_OK')\n", encoding="utf-8")
        (work / "docs").mkdir()
        (work / "docs" / "guide.md").write_text("v1\n", encoding="utf-8")
        _git(work, "add", ".")
        _git(work, "commit", "-q", "-m", "base")
        base_sha = _git(work, "rev-parse", "HEAD")
        _git(work, "push", "-q", "origin", "main")

        _git(work, "checkout", "-q", "-b", "docs-pr")
        (work / "docs" / "guide.md").write_text("v2\n", encoding="utf-8")
        _git(work, "add", "docs/guide.md")
        _git(work, "commit", "-q", "-m", "update docs")
        tip_sha = _git(work, "rev-parse", "HEAD")
        _git(work, "push", "-q", "origin", "docs-pr")

        # local-exec.json intentionally omits `repos` so path matching on prep_dir cannot help;
        # the default suite_cmd fails while suite_cmd_by_repo["example/web-app"] passes.
        _write_cfg(
            self.cfg_dir,
            {
                "remote_suite": {
                    "script": str(FAKE_ENTRY),
                    "timeout_s": 30,
                    "log_limit_bytes": 4096,
                    "suite_cmd": "python3 -c 'import sys; sys.exit(1)'",
                    "suite_cmd_by_repo": {
                        "example/web-app": "python3 check_web.py",
                    },
                }
            },
        )
        policy_path = self.cfg_dir / "accept-policy.json"
        policy_path.write_text(
            json.dumps(
                {
                    "repos": {
                        "example/web-app": {"auto_merge": True},
                        "example/unlisted-app": {"auto_merge": True},
                    }
                }
            ),
            encoding="utf-8",
        )

        tools_dir = self.root / "tools"
        tools_dir.mkdir(mode=0o700)
        fake_gh = tools_dir / "gh"
        fake_gh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, subprocess, sys\n"
            "args = sys.argv[1:]\n"
            "remote = os.environ['TEST_REMOTE']\n"
            "if args[:2] == ['pr', 'view'] and 'baseRefName,state' in args:\n"
            "    print(json.dumps({'baseRefName': 'main', 'state': 'OPEN'}))\n"
            "    sys.exit(0)\n"
            "if args[:2] == ['pr', 'merge']:\n"
            "    cur = subprocess.check_output(['git', '--git-dir', remote, 'rev-parse', 'refs/heads/main'], text=True).strip()\n"
            "    tip = args[args.index('--match-head-commit') + 1]\n"
            "    tree = subprocess.check_output(['git', '--git-dir', remote, 'rev-parse', f'{tip}^{{tree}}'], text=True).strip()\n"
            "    oid = subprocess.check_output(\n"
            "        ['git', '--git-dir', remote, '-c', 'user.name=Test', '-c', 'user.email=workro-test.invalid',\n"
            "         'commit-tree', tree, '-p', cur],\n"
            "        input='squash\\n', text=True,\n"
            "    ).strip()\n"
            "    subprocess.check_call(['git', '--git-dir', remote, 'update-ref', 'refs/heads/main', oid])\n"
            "    sys.exit(0)\n"
            "if args[:2] == ['pr', 'view'] and 'mergeCommit' in args:\n"
            "    oid = subprocess.check_output(['git', '--git-dir', remote, 'rev-parse', 'refs/heads/main'], text=True).strip()\n"
            "    print(json.dumps({'mergeCommit': {'oid': oid}}))\n"
            "    sys.exit(0)\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        fake_gh.chmod(0o755)
        gh_env = {
            **os.environ,
            "PATH": f"{tools_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "TEST_REMOTE": str(remote),
        }
        remote_opts = lambda _tmp: ([], gh_env, None)

        # 1. Unlisted repo uses failing default suite_cmd and stops before merge.
        ci_unlisted: list[dict] = []
        reason_unlisted = automerge.merge_if_enabled(
            str(policy_path),
            "example/unlisted-app",
            "main",
            "docs-pr",
            base_sha,
            tip_sha,
            41,
            "small",
            "git",
            str(remote),
            gh_env,
            remote_opts,
            on_ci_complete=ci_unlisted.append,
        )
        self.assertEqual(reason_unlisted, "full suite failed")
        self.assertEqual(len(ci_unlisted), 1)
        self.assertEqual(ci_unlisted[0]["status"], "failed")

        # 2. Listed repo receives repo='example/web-app' from automerge._merge -> runs check_web.py -> merges cleanly.
        ci_listed: list[dict] = []
        reason_listed = automerge.merge_if_enabled(
            str(policy_path),
            "example/web-app",
            "main",
            "docs-pr",
            base_sha,
            tip_sha,
            42,
            "small",
            "git",
            str(remote),
            gh_env,
            remote_opts,
            on_ci_complete=ci_listed.append,
        )
        self.assertIsNone(reason_listed)
        self.assertEqual(len(ci_listed), 1)
        self.assertEqual(ci_listed[0]["status"], "passed")
        self.assertEqual(ci_listed[0]["repo"], "example/web-app")


class VMAdapterVerifySuitabilityTests(unittest.TestCase):
    """D7-06: vm_adapter supports repo-configured non-Workro verify commands while preserving all VM safety checks."""

    def setUp(self) -> None:
        self._td = config_test_dir()
        self.cfg_dir = Path(os.path.realpath(self._td.name))

    def tearDown(self) -> None:
        self._td.cleanup()

    def _write_local_exec(self, payload: dict) -> None:
        (self.cfg_dir / "local-exec.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_repo_configured_pytest_npm_swift_verify_commands_are_suitable(self) -> None:
        self._write_local_exec(
            {
                "vm_verify_commands": {
                    "example/py-app": ["pytest -q", "python3 -m pytest tests/test_core.py"],
                    "example/web-app": ["npm test"],
                    "example/ios-app": ["swift test"],
                }
            }
        )
        cases = (
            ("example/py-app", ["pytest -q"]),
            ("example/py-app", ["python3 -m pytest tests/test_core.py", "python3 scripts/leak_scan.py"]),
            ("example/web-app", ["npm test"]),
            ("example/ios-app", ["swift test"]),
        )
        for repo, cmds in cases:
            with self.subTest(repo=repo, cmds=cmds):
                res = vm_adapter.check_vm_suitability(
                    {"type": "implement", "repo": repo, "verify_commands": cmds, "data_level": "normal"},
                    config_dir=self.cfg_dir,
                )
                self.assertTrue(res.suitable, res)
                self.assertIsNone(res.reason)
                self.assertFalse(res.fallthrough)

        # Also works when discovered via WORKRO_CONFIG_DIR env.
        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.cfg_dir)}):
            res_env = vm_adapter.check_vm_suitability(
                {"type": "implement", "repo": "example/web-app", "verify_commands": ["npm test"], "data_level": "normal"}
            )
        self.assertTrue(res_env.suitable, res_env)

    def test_parameterized_allowed_verify_patterns_and_commands(self) -> None:
        pattern = re.compile(r"^pytest tests/test_[A-Za-z0-9_]+\.py$")
        res_ok = vm_adapter.check_vm_suitability(
            {"type": "implement", "verify_commands": ["pytest tests/test_auth.py"]},
            allowed_verify_patterns=[pattern],
        )
        self.assertTrue(res_ok.suitable, res_ok)

        res_exact = vm_adapter.check_vm_suitability(
            {"type": "implement", "verify_commands": ["npm test"]},
            allowed_verify_commands=["npm test"],
        )
        self.assertTrue(res_exact.suitable, res_exact)

        # Unmatched command still refused even with custom pattern.
        res_unmatched = vm_adapter.check_vm_suitability(
            {"type": "implement", "verify_commands": ["pytest"]},
            allowed_verify_patterns=[pattern],
        )
        self.assertFalse(res_unmatched.suitable)
        self.assertEqual(res_unmatched.reason, "vm_unsuitable_verify_env")

    def test_vm_safety_checks_never_weakened_by_repo_verify_config(self) -> None:
        self._write_local_exec(
            {
                "vm_verify_commands": {
                    "example/py-app": [
                        "pytest -q",
                        "npm test",
                        "npm test && echo chained",
                        "bash scripts/test.sh",
                        "docker compose run pytest",
                    ]
                }
            }
        )
        # 1. Shell chain, shell runner, shell script, and heavy runtime remain strictly refused.
        unsafe_cases = (
            ("shell_chain", ["npm test && echo chained"], "shell_chain"),
            ("shell_runner_and_script", ["bash scripts/test.sh"], "shell_runner"),
            ("heavy_runtime", ["docker compose run pytest"], "heavy_runtime"),
        )
        for label, cmds, expected_sig in unsafe_cases:
            with self.subTest(case=label):
                res = vm_adapter.check_vm_suitability(
                    {"type": "implement", "repo": "example/py-app", "verify_commands": cmds, "data_level": "normal"},
                    config_dir=self.cfg_dir,
                )
                self.assertFalse(res.suitable, res)
                self.assertEqual(res.reason, "vm_unsuitable_verify_env")
                self.assertIn(expected_sig, res.matched_signals)

        # 2. Two relaxed test-runner commands in one task still refused.
        res_two = vm_adapter.check_vm_suitability(
            {"type": "implement", "repo": "example/py-app", "verify_commands": ["pytest -q", "npm test"]},
            config_dir=self.cfg_dir,
        )
        self.assertFalse(res_two.suitable)
        self.assertEqual(res_two.reason, "vm_unsuitable_verify_env")

        # 3. Unlisted repo does not inherit another repo's verify allowlist.
        res_other = vm_adapter.check_vm_suitability(
            {"type": "implement", "repo": "example/unlisted", "verify_commands": ["pytest -q"]},
            config_dir=self.cfg_dir,
        )
        self.assertFalse(res_other.suitable)
        self.assertEqual(res_other.reason, "vm_unsuitable_verify_env")

        # 4. Data level / task_local_only / unsuitable kind / heavy text remain refused.
        res_local_only = vm_adapter.check_vm_suitability(
            {"type": "implement", "repo": "example/py-app", "verify_commands": ["pytest -q"], "data_level": "local_only"},
            config_dir=self.cfg_dir,
        )
        self.assertEqual((res_local_only.suitable, res_local_only.reason), (False, "vm_unsuitable_data_level"))

        res_kind = vm_adapter.check_vm_suitability(
            {"type": "implement", "repo": "example/py-app", "verify_commands": ["pytest -q"], "kind": "full_suite"},
            config_dir=self.cfg_dir,
        )
        self.assertEqual((res_kind.suitable, res_kind.reason), (False, "vm_unsuitable_task_kind"))

        # 5. Task dict cannot self-grant allowed_verify_commands.
        res_self_grant = vm_adapter.check_vm_suitability(
            {"type": "implement", "verify_commands": ["npm test"], "allowed_verify_commands": ["npm test"]},
        )
        self.assertEqual((res_self_grant.suitable, res_self_grant.reason), (False, "vm_unsuitable_verify_env"))

        # 6. Malformed vm_verify_commands in local-exec.json fails closed (grants zero exemptions).
        self._write_local_exec({"vm_verify_commands": {"example/py-app": ["pytest -q"], "../bad": ["npm test"]}})
        res_bad_cfg = vm_adapter.check_vm_suitability(
            {"type": "implement", "repo": "example/py-app", "verify_commands": ["pytest -q"]},
            config_dir=self.cfg_dir,
        )
        self.assertEqual((res_bad_cfg.suitable, res_bad_cfg.reason), (False, "vm_unsuitable_verify_env"))

        # 7. Invalid explicit kwargs return invalid_task_spec.
        res_bad_kw = vm_adapter.check_vm_suitability(
            {"type": "implement", "verify_commands": ["pytest -q"]},
            allowed_verify_commands="not-a-sequence",  # type: ignore[arg-type]
        )
        self.assertEqual((res_bad_kw.suitable, res_bad_kw.reason), (False, "invalid_task_spec"))
        res_bad_pat = vm_adapter.check_vm_suitability(
            {"type": "implement", "verify_commands": ["pytest -q"]},
            allowed_verify_patterns=["[unclosed"],
        )
        self.assertEqual((res_bad_pat.suitable, res_bad_pat.reason), (False, "invalid_task_spec"))

    def test_route_and_vm_verify_exclusion_apply_repo_verify_overrides_for_vm_free(self) -> None:
        self._write_local_exec(
            {
                "vm_verify_commands": {
                    "example/web-app": ["npm test"],
                }
            }
        )
        vm_lane = make_lane("codex-vm-free", agent="codex", placement="vm_free", priority=0)
        local_lane = make_lane("codex-local", agent="codex", placement="local", priority=1)

        # 1. Direct _vm_verify_exclusion carries repo and config_dir into check_vm_suitability.
        node_allowed = make_node(task_type="implement", risk="normal", repo="example/web-app", stage="build")
        node_allowed["acceptance"] = ["npm test"]
        self.assertIsNone(route._vm_verify_exclusion(vm_lane, node_allowed, "implement", config_dir=self.cfg_dir))

        node_unlisted = make_node(task_type="implement", risk="normal", repo="example/other-app", stage="build")
        node_unlisted["acceptance"] = ["npm test"]
        self.assertEqual(
            route._vm_verify_exclusion(vm_lane, node_unlisted, "implement", config_dir=self.cfg_dir),
            "vm_unsuitable_verify_env",
        )

        node_unsafe = make_node(task_type="implement", risk="normal", repo="example/web-app", stage="build")
        node_unsafe["acceptance"] = ["npm test && echo chained"]
        self.assertEqual(
            route._vm_verify_exclusion(vm_lane, node_unsafe, "implement", config_dir=self.cfg_dir),
            "vm_unsuitable_verify_env",
        )

        # 2. Full route.load_config + route.route selects vm_free for configured repo even without WORKRO_CONFIG_DIR env.
        base_cfg, snapshot = build_env(
            [make_rating("impl-codex", task_type="implement", agent="codex", family="openai", group="openai", model="gpt-5.4")],
            [vm_lane, local_lane],
            [make_account("acct-a1", lane="codex", family="openai", group="openai")],
            stages=[{"name": "build", "placement_constraint": "any"}],
        )
        base_cfg["limits"]["local_workers"]["value"] = [1, 2]
        base_cfg["limits"]["plane_caps"]["value"] = {"cloud": 4, "remote": 4, "vm": 2, "local": 2}
        repos_cfg = {
            "example/web-app": {"local_only": False, "repo_class": "normal"},
            "example/other-app": {"local_only": False, "repo_class": "normal"},
        }
        (self.cfg_dir / "routing.json").write_text(json.dumps(base_cfg["routing"]), encoding="utf-8")
        (self.cfg_dir / "lanes.json").write_text(json.dumps(base_cfg["lanes"]), encoding="utf-8")
        (self.cfg_dir / "limits.json").write_text(json.dumps(base_cfg["limits"]), encoding="utf-8")
        (self.cfg_dir / "readings-map.json").write_text(
            json.dumps({"lanes": {"codex": {"required_windows": ["5h", "7d"]}}, "providers": {}}),
            encoding="utf-8",
        )
        (self.cfg_dir / "legacy-policy.json").write_text(json.dumps({"repos": repos_cfg}), encoding="utf-8")
        (self.cfg_dir / "repo-policy.json").write_text(
            json.dumps(_sealed_repo_policy(repos_cfg, legacy_policy_path="legacy-policy.json")),
            encoding="utf-8",
        )

        clean_env = {k: v for k, v in os.environ.items() if k != "WORKRO_CONFIG_DIR"}
        with patch.dict(os.environ, clean_env, clear=True):
            loaded = route.load_config(config_dir=self.cfg_dir, enforce_launch_qualification=False)
            self.assertNotIn("reason", loaded, loaded)
            self.assertEqual(loaded.get("config_dir"), str(self.cfg_dir))

            now = "2026-12-09T12:00:00Z"
            res_web = route.route(node_allowed, loaded, snapshot, now)
            self.assertEqual((res_web["lane_id"], res_web["placement"]), ("codex-vm-free", "vm_free"), res_web)

            res_other = route.route(node_unlisted, loaded, snapshot, now)
            self.assertEqual((res_other["lane_id"], res_other["placement"]), ("codex-local", "local"), res_other)
            self.assertTrue(
                any(
                    row["cand"].startswith("codex-vm-free/") and row["reason"] == "vm_unsuitable_verify_env"
                    for row in res_other["excluded"]
                ),
                res_other,
            )


class TestKeyallowMalformedEffortEndToEnd(DoctorTestBase):
    """keyallow.py:374 P2 follow-up: malformed :effort suffix degrades route and flags doctor --gateway."""

    def test_malformed_effort_suffix_fails_closed_in_collect_and_doctor_gateway(self) -> None:
        stdout = (
            "  Group A   group/a   smart   gw/codex/gpt-5.4 · gw/anthropic/claude-sonnet-4-6\n"
            "  Group B   group/b   smart   gw/codex/gpt-5.4: (not served: Provider is off)\n"
        )
        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc={"gateway_cmd": "/opt/workro-example/bin/gw", "gateway_prefix": "gw"},
                map_doc={"lanes": {"codex": "codex", "claude": "anthropic"}},
            )
            rows = keyallow.collect_key_allow(
                [
                    {"lane": "codex", "account": "acct-a1"},
                    {"lane": "claude", "account": "acct-b1"},
                ],
                lanes_cfg=SAMPLE_LANES_CFG,
                rated_models={"codex": ["gpt-5.4"], "claude": ["claude-sonnet-4-6"]},
                config_dir=cfg_dir,
                runner=_make_fake_runner(rc=0, stdout=stdout),
            )
        by_model = {r["model"]: (r["allowed"], r["why"]) for r in rows}
        self.assertEqual(by_model["gpt-5.4"], (None, "unknown"))
        self.assertEqual(by_model["claude-sonnet-4-6"], (True, "served"))

        # doctor --gateway also reports catalog_parse_failed error (exit 1).
        self._write_clean_base(with_gateway=True)
        code, out, err = self._invoke("--gateway", gateway_runner=lambda argv, timeout=None, env=None: (0, stdout))
        self.assertEqual((code, err), (1, ""))
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertTrue(
            any(f["check"] == "catalog_parse_failed" and f["severity"] == "error" for f in payload["findings"]),
            payload,
        )


if __name__ == "__main__":
    unittest.main()
