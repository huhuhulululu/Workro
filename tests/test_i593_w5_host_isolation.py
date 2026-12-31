"""Proof tests that host-sensitive test modules remain 100% hermetic against live host config."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from workro.policy import policy_digest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
TARGET_MODULES = (
    "tests.test_lane_caps",
    "tests.test_readings_one_bad_account",
    "tests.test_i577_gateway_quota_only",
)
_RAN_RE = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)


def _write_executable(path: Path, body: str) -> Path:
    path.write_text("#!" + sys.executable + "\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _populate_synthetic_host_home(root: Path) -> tuple[Path, Path, Path]:
    """Create a synthetic live-like HOME/.config/workro with hostile non-default settings."""
    home = root / "host-home"
    xdg_config = home / ".config"
    cfg = xdg_config / "workro"
    cfg.mkdir(parents=True)
    (cfg / "capacity").mkdir()
    (cfg / "capacity.lock").write_text("", encoding="utf-8")

    # Live-like Orca OAuth probe script that emits a valid codex subscription account.
    oauth_payload = {
        "ok": True,
        "result": {
            "codex": {
                "activeAccountId": "synth-host-acct-1",
                "accounts": [{"id": "synth-host-acct-1"}],
            },
            "rateLimits": {
                "codex": {
                    "status": "ok",
                    "session": {"usedPercent": 12, "resetsAt": 4000000000000},
                    "weekly": {"usedPercent": 18, "resetsAt": 4000000000000},
                },
            },
        },
    }
    oauth_probe = _write_executable(
        root / "synth-orca-oauth-probe",
        f"import json\nprint(json.dumps({oauth_payload!r}))\n",
    )
    failing_cap = _write_executable(
        root / "synth-host-cap-script",
        "import sys\nsys.stderr.write('host capacity script must not run\\n')\nsys.exit(9)\n",
    )

    lanes_doc = {
        "stages": [
            {"name": "build", "placement_constraint": "local"},
            {"name": "review", "placement_constraint": "local"},
        ],
        "lanes": [
            {
                "id": "host-only-lane",
                "agent": "codex",
                "account_lane": "codex",
                "placement": "local",
                "priority": 0,
                "key": "direct",
                "status": "live",
                "entry": "orca orchestration worker-start",
                "submit_point": "orca_worker_start_invoked",
                "reject_codes": [17],
                "probe": "synthetic host probe",
                "source": "synthetic host fixture",
            },
        ],
    }
    limits_doc = {
        "freshness_s": {"value": 10, "source": "synthetic-host"},
        "local_workers": {"value": [1, 1], "source": "synthetic-host"},
        "plane_caps": {"value": {"local": 1, "cloud": 1, "remote": 1, "vm": 1}},
        "external_procs": {"value": 1, "source": "synthetic-host"},
        "max_inflight_dispatches": 1,
        "max_inflight_dispatches_by_lane": {"agy-cloud": 0, "lane-a": 0, "lane-b": 0},
        "hosts": {
            "local": {"heavy": 1, "light": 1, "placements": ["local", "agy_cloud"]},
        },
    }
    routing_doc = {
        "ratings": [],
        "groups": {},
        "group_members": {},
        "disabled_models": ["gpt-5.4", "model-m1", "grok-4"],
    }
    legacy_policy = {
        "repos": {
            "example/repo": {"local_only": True, "repo_class": "phi"},
            "example/synth-repo": {"local_only": True, "repo_class": "phi"},
        },
    }
    repo_policy = {
        "version": 1,
        "repos": dict(legacy_policy["repos"]),
        "legacy_policy_path": "legacy-policy.json",
    }
    repo_policy["sha256"] = policy_digest(repo_policy)
    accept_policy = {
        "repo": "example/synth-repo",
        "verify_commands": [[sys.executable, "-c", "raise SystemExit(1)"]],
    }
    local_exec = {
        "repos": {"example/synth-repo": str(root / "missing-host-repo")},
        "entries": {
            "orca_cmd": str(root / "missing-host-orca"),
            "git_cmd": "git",
            "capacity_script": str(failing_cap),
        },
    }
    config_doc = {
        "gateway_cmd": str(root / "missing-host-gw"),
        "gateway_usage_window": "1h",
        "agy_quota_argv": [str(root / "missing-host-agy"), "-p", "/usage"],
        "agy_quota_account": "host-agy-acct",
        "claude_usage_argv": [str(root / "missing-host-claude")],
        "orca_oauth_accounts_argv": [str(oauth_probe)],
    }
    readings_map = {"lanes": {}, "providers": {}}
    quota_holds = {
        "agy-cloud": 4000000000,
        "lane-a": 4000000000,
        "lane-b": 4000000000,
    }

    for filename, doc in (
        ("lanes.json", lanes_doc),
        ("limits.json", limits_doc),
        ("routing.json", routing_doc),
        ("legacy-policy.json", legacy_policy),
        ("repo-policy.json", repo_policy),
        ("accept-policy.json", accept_policy),
        ("local-exec.json", local_exec),
        ("config.json", config_doc),
        ("readings-map.json", readings_map),
        ("quota-holds.json", quota_holds),
    ):
        (cfg / filename).write_text(json.dumps(doc), encoding="utf-8")

    # Host git config with mandatory GPG signing should also not affect hermetic tests.
    (home / ".gitconfig").write_text("[commit]\n\tgpgsign = true\n", encoding="utf-8")
    return home, cfg, failing_cap


class HostIsolationProofTests(unittest.TestCase):
    """Prove the 3 host-sensitive test modules stay hermetic under a populated live-like HOME."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-i593-w5-3-host-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.host_home, self.host_cfg, self.host_cap = _populate_synthetic_host_home(self.root)

    def _base_subprocess_env(self, *, include_hostile_workro_vars: bool) -> dict[str, str]:
        env = dict(os.environ)
        for key in list(env):
            if key.startswith(("WORKRO_", "ORCA_", "LEGION_")):
                env.pop(key, None)
        env["HOME"] = str(self.host_home)
        env["XDG_CONFIG_HOME"] = str(self.host_home / ".config")
        env["XDG_CACHE_HOME"] = str(self.host_home / ".cache")
        env["XDG_STATE_HOME"] = str(self.host_home / ".local" / "state")
        existing_py = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = os.pathsep.join(p for p in (str(SRC_ROOT), existing_py) if p)
        if include_hostile_workro_vars:
            env["WORKRO_CONFIG_DIR"] = str(self.host_cfg)
            env["WORKRO_STATE_DIR"] = str(self.root / "nonexistent-host-state")
            env["WORKRO_CAPACITY_SCRIPT"] = str(self.host_cap)
            env["ORCA_CLI_COMMAND"] = str(self.root / "missing-host-orca")
            env["LEGION_CLOUD_LANE_FILE"] = str(self.root / "missing-cloud-lanes")
        return env

    def _assert_modules_pass(self, env: dict[str, str]) -> None:
        for module in TARGET_MODULES:
            with self.subTest(module=module):
                proc = subprocess.run(
                    [sys.executable, "-m", "unittest", module],
                    cwd=str(REPO_ROOT),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=90,
                )
                combined = proc.stdout + "\n" + proc.stderr
                self.assertEqual(proc.returncode, 0, f"{module} failed under synthetic host config:\n{combined}")
                match = _RAN_RE.search(proc.stderr)
                self.assertIsNotNone(match, f"missing test count summary for {module}:\n{combined}")
                self.assertGreater(int(match.group(1)), 0, f"no tests ran for {module}")
                self.assertNotIn("skipped=", proc.stderr, f"unexpected skip in {module}:\n{combined}")

    def test_synthetic_host_fixture_has_all_required_live_config_files(self) -> None:
        required = (
            "lanes.json",
            "limits.json",
            "routing.json",
            "repo-policy.json",
            "accept-policy.json",
            "local-exec.json",
            "config.json",
            "readings-map.json",
            "quota-holds.json",
        )
        for name in required:
            doc = json.loads((self.host_cfg / name).read_text(encoding="utf-8"))
            self.assertIsInstance(doc, dict, name)
        limits = json.loads((self.host_cfg / "limits.json").read_text(encoding="utf-8"))
        self.assertEqual(limits["max_inflight_dispatches_by_lane"]["agy-cloud"], 0)

    def test_target_modules_pass_with_populated_host_home_config(self) -> None:
        env = self._base_subprocess_env(include_hostile_workro_vars=False)
        self._assert_modules_pass(env)

    def test_target_modules_pass_with_hostile_workro_env_vars(self) -> None:
        env = self._base_subprocess_env(include_hostile_workro_vars=True)
        self._assert_modules_pass(env)

    def test_target_modules_restore_environment_cleanly(self) -> None:
        hostile_env = self._base_subprocess_env(include_hostile_workro_vars=True)
        representative_tests = (
            "tests.test_lane_caps.LaneCapUnitTests.test_submitted_agy_cloud_slot_spills_the_next_node",
            "tests.test_lane_caps.LaneCapCliFlowTests.test_cli_malformed_lane_cap_map_refused_with_zero_writes",
            "tests.test_readings_one_bad_account.AccountTimeTests.test_only_the_stale_account_is_unknown",
            "tests.test_readings_one_bad_account.PaidGateTests.test_unreadable_row_of_another_group_does_not_matter",
            "tests.test_i577_gateway_quota_only.GatewayQuotaOnlyTests.test_readings_snapshot_invokes_only_quota_and_matches_full_snapshot",
        )
        with patch.dict(os.environ, hostile_env, clear=True):
            before = dict(os.environ)
            suite = unittest.defaultTestLoader.loadTestsFromNames(list(representative_tests))
            result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
            after = dict(os.environ)
        self.assertTrue(result.wasSuccessful(), f"failures={result.failures} errors={result.errors}")
        self.assertEqual(result.testsRun, len(representative_tests))
        self.assertEqual(len(result.skipped), 0)
        self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main()
