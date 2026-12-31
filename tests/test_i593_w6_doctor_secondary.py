"""Regression tests for Item 593 Wave 6 Card W6-3: doctor secondary-host, orca-remote/ssh_bin, multi-plane cloud table & ops_config."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from tests import config_test_dir
from tests.synthetic_shapes import private_host
from workro import doctor, ops_config, policy

REPO_ROOT = Path(__file__).resolve().parents[1]


def _lane(
    lane_id: str,
    agent: str,
    placement: str,
    *,
    status: str = "live",
    account_lane: str | None = None,
    key: str = "gateway",
) -> dict:
    return {
        "id": lane_id,
        "agent": agent,
        "account_lane": account_lane or agent,
        "placement": placement,
        "priority": 1,
        "key": key,
        "status": status,
        "entry": "orca orchestration worker-start",
        "submit_point": "dispatch accepted",
        "reject_codes": [17, "REJECTED_PREFLIGHT"],
        "probe": "entry connectivity",
    }


def _clean_routing() -> dict:
    return {
        "agent_placement_bans": [],
        "groups": {"openai": ["openai"], "anthropic": ["anthropic"]},
        "group_members": {"openai": ["acct-a1"], "anthropic": ["acct-b1"]},
        "ratings": [
            {
                "id": "impl-codex",
                "source": "owner line",
                "task_type": "implement",
                "agent": "codex",
                "family": "openai",
                "group": "openai",
                "model": "gpt-5.4",
                "effort": "high",
                "priority": 0,
            },
            {
                "id": "rev-claude",
                "source": "owner line",
                "task_type": "review",
                "agent": "claude",
                "family": "anthropic",
                "group": "anthropic",
                "model": "claude-sonnet-4-6",
                "effort": "high",
                "priority": 0,
            },
        ],
    }


def _live_local_lanes() -> dict:
    return {
        "stages": [
            {"name": "build", "placement_constraint": "any"},
            {"name": "review", "placement_constraint": "any"},
        ],
        "lanes": [
            _lane("codex-local", "codex", "local", status="live"),
            _lane("claude-local", "claude", "local", status="live"),
        ],
    }


def _write_commands(bindir: Path, *names: str) -> None:
    for name in names:
        path = bindir / name
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o755)


def _clean_limits() -> dict:
    return {
        "freshness_s": {"value": 600, "source": "default-unsourced"},
        "local_workers": {"value": [2, 3], "source": "default-unsourced"},
        "plane_caps": {
            "value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3},
            "source": "default-unsourced",
        },
        "external_procs": {"value": 12, "source": "default-unsourced"},
    }


def _stub(path: Path, body: str, mode: int = 0o755) -> Path:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(mode)
    return path


def _write_private(path: Path, data, mode: int = 0o600) -> None:
    raw = (
        data
        if isinstance(data, bytes)
        else (data if isinstance(data, str) else json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    )
    path.write_bytes(raw)
    path.chmod(mode)


class DoctorTestBase(unittest.TestCase):
    """Minimal self-contained doctor fixture avoiding cross-test imports."""

    def setUp(self) -> None:
        self._tmp = config_test_dir()
        self.cfg_dir = Path(os.path.realpath(self._tmp.name))
        self._cap_tmp = config_test_dir()
        self.cap_dir = Path(os.path.realpath(self._cap_tmp.name))
        self.capacity_script = self.cap_dir / "capacity.sh"
        self.capacity_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.capacity_script.chmod(0o755)
        self._old_path = os.environ.get("PATH")
        self._cmd_bin = self.cap_dir / "agent-bins"
        self._default_bin = self.cap_dir / "default-agent-bins"
        self._default_bin.mkdir(parents=True, exist_ok=True)
        _write_commands(self._default_bin, "codex", "claude", "grok", "cursor-agent", "agy", "orca")
        self.unused_state_dir = self.cfg_dir / "state-must-not-exist"
        default_path = os.pathsep.join(
            [str(self._default_bin)] + ([self._old_path] if self._old_path else [os.defpath])
        )
        self._env_patches: list = []
        base_patch = patch.dict(
            os.environ,
            {
                "WORKRO_CONFIG_DIR": str(self.cfg_dir),
                "WORKRO_STATE_DIR": str(self.unused_state_dir),
                "WORKRO_CAPACITY_SCRIPT": str(self.capacity_script),
                "PATH": default_path,
            },
        )
        base_patch.start()
        self._env_patches.append(base_patch)
        os.environ.pop("ORCA_CLI_COMMAND", None)

    def tearDown(self) -> None:
        while self._env_patches:
            self._env_patches.pop().stop()
        self._cap_tmp.cleanup()
        self._tmp.cleanup()

    def _write_json(self, name: str, payload) -> Path:
        path = self.cfg_dir / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _write_clean_base(self) -> None:
        self._write_json("routing.json", _clean_routing())
        self._write_json("lanes.json", _live_local_lanes())
        self._write_json("limits.json", _clean_limits())

    def _plug_env(self, **extra: str) -> dict:
        env = {"WORKRO_CAPACITY_SCRIPT": str(self.capacity_script)}
        env.update(extra)
        return env

    def _install_commands(self, *names: str) -> Path:
        """Make a folder of fake executables the whole PATH; no command of the machine is reachable."""
        self._cmd_bin.mkdir(parents=True, exist_ok=True)
        _write_commands(self._cmd_bin, *names)
        cmd_patch = patch.dict(os.environ, {"PATH": str(self._cmd_bin)})
        cmd_patch.start()
        self._env_patches.append(cmd_patch)
        return self._cmd_bin


def _sealed_repo_policy(repos: dict, *, legacy_policy_path: str | None = None) -> dict:
    doc: dict = {"version": 1, "repos": repos}
    if legacy_policy_path is not None:
        doc["legacy_policy_path"] = legacy_policy_path
    doc["sha256"] = policy.policy_digest(doc)
    return doc


class OrcaRemoteAndSshBinDoctorTests(DoctorTestBase):
    """Verify doctor surfaces orca-remote.json / local-exec orca errors and checks configured ssh_bin."""

    def test_orca_remote_json_malformed_unreadable_symlink_and_surrogate_fail_closed(self) -> None:
        self._write_clean_base()

        # 1. Corrupt JSON
        (self.cfg_dir / "orca-remote.json").write_text("{broken", encoding="utf-8")
        res_bad = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res_bad["ok"], res_bad)
        self.assertTrue(
            any(f["check"] == "orca_remote_config_invalid" and f["severity"] == "error" for f in res_bad["findings"]),
            res_bad,
        )

        # 2. Non-object JSON
        (self.cfg_dir / "orca-remote.json").write_text("[]", encoding="utf-8")
        res_arr = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res_arr["ok"], res_arr)
        self.assertTrue(
            any(f["check"] == "orca_remote_config_invalid" and f["severity"] == "error" for f in res_arr["findings"]),
            res_arr,
        )

        # 3. Symlinked orca-remote.json fails closed without leaking target path
        secret_target = self.cap_dir / "secret-orca-remote-target.json"
        secret_target.write_text("{}", encoding="utf-8")
        (self.cfg_dir / "orca-remote.json").unlink()
        (self.cfg_dir / "orca-remote.json").symlink_to(secret_target)
        res_link = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res_link["ok"], res_link)
        self.assertTrue(
            any(f["check"] == "orca_remote_config_invalid" and f["severity"] == "error" for f in res_link["findings"]),
            res_link,
        )
        self.assertNotIn("secret-orca-remote-target.json", json.dumps(res_link))
        (self.cfg_dir / "orca-remote.json").unlink()

        # 4. Invalid UTF-8 bytes
        (self.cfg_dir / "orca-remote.json").write_bytes(b'{"ssh_bin": "\xff\xfe"}')
        res_utf8 = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res_utf8["ok"], res_utf8)
        self.assertTrue(
            any(f["check"] == "orca_remote_config_invalid" and f["severity"] == "error" for f in res_utf8["findings"]),
            res_utf8,
        )

        # 5. Unpaired UTF-16 surrogate
        self._write_json("orca-remote.json", {"ssh_bin": "/opt/bin/s\ud800h"})
        res_surr = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res_surr["ok"], res_surr)
        self.assertTrue(
            any(f["check"] == "orca_remote_config_invalid" and f["severity"] == "error" for f in res_surr["findings"]),
            res_surr,
        )

        # 6. Non-object remote block
        self._write_json("orca-remote.json", {"remote": "not-an-object"})
        res_rem = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res_rem["ok"], res_rem)
        self.assertTrue(
            any(f["check"] == "orca_remote_config_invalid" and f["severity"] == "error" for f in res_rem["findings"]),
            res_rem,
        )

        # 7. Valid empty object passes cleanly
        self._write_json("orca-remote.json", {})
        res_ok = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertEqual(res_ok, {"ok": True, "findings": []})

    def test_local_exec_orca_block_validation_errors_are_surfaced(self) -> None:
        self._write_clean_base()
        self._install_commands("codex", "claude", "orca")

        # Malformed orca block in local-exec.json must not be silently discarded.
        self._write_json(
            "local-exec.json",
            {
                "orca": {
                    "enabled": True,
                    "command": "bad command with spaces",
                    "environment": "remote-env",
                    "repo_selectors": {"example/app": "id:proj-1"},
                    "agents": ["codex"],
                    "worker_identity": {"name": "Workro", "email": "workro@localhost"},
                }
            },
        )
        res = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res["ok"], res)
        self.assertTrue(
            any(
                f["check"] == "orca_remote_config_invalid"
                and f["severity"] == "error"
                and "invalid_orca_command" in f["detail"]
                for f in res["findings"]
            ),
            res,
        )

        # Valid disabled orca block remains non-error for orca_remote_config_invalid.
        self._write_json(
            "local-exec.json",
            {
                "orca": {
                    "enabled": False,
                    "command": "orca",
                    "environment": "remote-env",
                    "repo_selectors": {"example/app": "id:proj-1"},
                    "agents": ["codex"],
                    "worker_identity": {"name": "Workro", "email": "workro@localhost"},
                }
            },
        )
        res_disabled = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertEqual(res_disabled, {"ok": True, "findings": []})

    def test_ssh_bin_executability_and_invalid_values(self) -> None:
        self._write_clean_base()
        ssh_exec = _stub(self.cap_dir / "custom-ssh", "exit 0\n", mode=0o755)
        ssh_nonexec = _stub(self.cap_dir / "plain-ssh", "exit 0\n", mode=0o644)
        ssh_shell_link = self.cap_dir / "linked-ssh"
        ssh_shell_link.symlink_to("/bin/sh")

        # Valid executable absolute ssh_bin in orca-remote.json passes.
        self._write_json("orca-remote.json", {"ssh_bin": str(ssh_exec)})
        self.assertEqual(doctor.run_doctor(config_dir=self.cfg_dir), {"ok": True, "findings": []})

        # Non-executable file fails closed with basename only (no directory leak).
        self._write_json("orca-remote.json", {"ssh_bin": str(ssh_nonexec)})
        res_nonexec = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res_nonexec["ok"], res_nonexec)
        self.assertEqual(
            res_nonexec["findings"],
            [
                {
                    "check": "ssh_bin_not_executable",
                    "severity": "error",
                    "detail": "orca-remote.json ssh_bin is not executable (plain-ssh)",
                }
            ],
        )
        self.assertNotIn(str(self.cap_dir), json.dumps(res_nonexec))

        # Missing absolute ssh_bin fails closed without leaking parent dir.
        missing_ssh = self.cap_dir / "secret-folder" / "absent-ssh"
        self._write_json("orca-remote.json", {"remote": {"ssh_bin": str(missing_ssh)}})
        res_missing = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res_missing["ok"], res_missing)
        self.assertEqual(
            res_missing["findings"],
            [
                {
                    "check": "ssh_bin_not_executable",
                    "severity": "error",
                    "detail": "orca-remote.json remote ssh_bin is not executable (absent-ssh)",
                }
            ],
        )
        self.assertNotIn("secret-folder", json.dumps(res_missing))

        # Bare command name honors explicit env PATH.
        empty_dir = self.cap_dir / "empty-bin"
        empty_dir.mkdir()
        self._write_json("orca-remote.json", {"ssh_bin": "ssh"})
        res_path_miss = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env=self._plug_env(PATH=str(empty_dir)),
        )
        self.assertFalse(res_path_miss["ok"], res_path_miss)
        self.assertEqual(res_path_miss["findings"][0]["check"], "ssh_bin_not_executable")

        ssh_dir = self._install_commands("ssh")
        res_path_ok = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env=self._plug_env(PATH=str(ssh_dir)),
        )
        self.assertEqual(res_path_ok, {"ok": True, "findings": []})

        # Invalid/forbidden ssh_bin values fail closed with ssh_bin_invalid.
        for bad_ssh in ("", " relative/ssh", "bin/ssh", "/opt/../bin/ssh", "/bin/sh", str(ssh_shell_link), 42):
            with self.subTest(bad_ssh=bad_ssh):
                self._write_json("orca-remote.json", {"ssh_bin": bad_ssh})
                res_inv = doctor.run_doctor(config_dir=self.cfg_dir)
                self.assertFalse(res_inv["ok"], res_inv)
                self.assertEqual(res_inv["findings"][0]["check"], "ssh_bin_invalid")
                self.assertEqual(res_inv["findings"][0]["severity"], "error")

        # capacity.json remote.ssh_bin is also checked when present.
        (self.cfg_dir / "orca-remote.json").unlink()
        self._write_json("capacity.json", {"version": 1, "remote": {"ssh_bin": str(ssh_nonexec)}})
        res_cap = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(res_cap["ok"], res_cap)
        self.assertEqual(res_cap["findings"][0]["check"], "ssh_bin_not_executable")


class SecondaryRoleDoctorTests(unittest.TestCase):
    """Verify --role secondary checks orca without local-exec.json, reports --probe skip, and skips gateway by default."""

    def setUp(self) -> None:
        self._tmp = config_test_dir()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir(mode=0o700)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.empty_bin = self.root / "empty-bin"
        self.empty_bin.mkdir()
        self.orca_stub = _stub(self.bin_dir / "orca", "exit 0\n")

    def test_secondary_checks_orca_without_local_exec_json_and_does_not_crash(self) -> None:
        # No routing.json, no lanes.json, no limits.json, no local-exec.json.
        env_with_orca = {"PATH": str(self.bin_dir), "HOME": str(self.root)}
        rep_ok = doctor.run_doctor(config_dir=self.cfg_dir, env=env_with_orca, role="secondary")
        self.assertTrue(rep_ok["ok"], rep_ok)
        self.assertEqual(rep_ok["role"], "secondary")
        self.assertEqual(rep_ok["findings"], [])

        # Without orca on PATH and without local-exec.json, doctor flags missing orca cleanly.
        env_no_orca = {"PATH": str(self.empty_bin), "HOME": str(self.root)}
        rep_missing = doctor.run_doctor(config_dir=self.cfg_dir, env=env_no_orca, role="secondary")
        self.assertFalse(rep_missing["ok"], rep_missing)
        self.assertEqual(
            rep_missing["findings"],
            [{"check": "agent_command_missing", "severity": "error", "detail": "orca missing orca"}],
        )

        # ORCA_CLI_COMMAND works even when local-exec.json is absent, and never leaks directory paths.
        env_custom_ok = {**env_no_orca, "ORCA_CLI_COMMAND": str(self.orca_stub)}
        rep_custom_ok = doctor.run_doctor(config_dir=self.cfg_dir, env=env_custom_ok, role="secondary")
        self.assertTrue(rep_custom_ok["ok"], rep_custom_ok)
        self.assertEqual(rep_custom_ok["findings"], [])

        env_custom_bad = {**env_no_orca, "ORCA_CLI_COMMAND": "/secret-dir/missing-orca"}
        rep_custom_bad = doctor.run_doctor(config_dir=self.cfg_dir, env=env_custom_bad, role="secondary")
        self.assertFalse(rep_custom_bad["ok"], rep_custom_bad)
        self.assertEqual(
            rep_custom_bad["findings"],
            [{"check": "agent_command_missing", "severity": "error", "detail": "orca missing missing-orca"}],
        )
        self.assertNotIn("secret-dir", json.dumps(rep_custom_bad))

        # Secondary with lanes.json present but local-exec.json still absent also checks orca.
        _write_private(self.cfg_dir / "lanes.json", {"lanes": [_lane("codex-remote", "codex", "remote-a")]})
        rep_lanes_no_exec = doctor.run_doctor(config_dir=self.cfg_dir, env=env_no_orca, role="secondary")
        self.assertFalse(rep_lanes_no_exec["ok"], rep_lanes_no_exec)
        self.assertEqual(
            rep_lanes_no_exec["findings"],
            [{"check": "agent_command_missing", "severity": "error", "detail": "orca missing orca"}],
        )

    def test_secondary_probe_without_lanes_json_emits_clear_diagnostic(self) -> None:
        env = {"PATH": str(self.bin_dir), "HOME": str(self.root)}
        probe_calls = []

        def forbid_probe(*args, **kwargs):
            probe_calls.append((args, kwargs))
            return 0, "", ""

        rep = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env=env,
            role="secondary",
            probe=True,
            probe_runner=forbid_probe,
        )
        self.assertEqual(probe_calls, [])
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(
            rep["findings"],
            [
                {
                    "check": "lane_probe_skipped",
                    "severity": "warn",
                    "detail": "lane probes skipped: lanes.json is absent",
                }
            ],
        )
        self.assertEqual(
            rep["probe"],
            {
                "ok": True,
                "applied": False,
                "skipped": True,
                "reason": "lanes_config_missing",
                "results": [],
            },
        )

        # CLI invocation also emits the diagnostic cleanly and exits 0.
        proc = subprocess.run(
            [sys.executable, "-m", "workro.doctor", "--config-dir", str(self.cfg_dir), "--role", "secondary", "--probe"],
            capture_output=True,
            text=True,
            timeout=10,
            env={**env, "PYTHONPATH": str(REPO_ROOT / "src")},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        cli_rep = json.loads(proc.stdout)
        self.assertTrue(cli_rep["ok"])
        self.assertIn("lane_probe_skipped", [f["check"] for f in cli_rep["findings"]])
        self.assertTrue(cli_rep["probe"]["skipped"])

    def test_secondary_disables_gateway_exec_by_default_unless_explicitly_requested(self) -> None:
        marker = self.root / "secondary-gw-ran.marker"
        slow_gw = _stub(self.bin_dir / "slow-gw", f'touch "{marker}"\nsleep 60\n')
        _write_private(self.cfg_dir / "config.json", {"gateway_cmd": str(slow_gw), "gateway_prefix": "gw"})
        env = {"PATH": str(self.bin_dir), "HOME": str(self.root)}

        # Default secondary run MUST NOT execute gateway_cmd.
        t0 = time.monotonic()
        rep_default = doctor.run_doctor(config_dir=self.cfg_dir, env=env, role="secondary")
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertTrue(rep_default["ok"], rep_default)
        self.assertEqual(rep_default["findings"], [])
        self.assertFalse(marker.exists(), "secondary mode must disable gateway execution by default")

        # CLI default secondary run also skips gateway_cmd.
        proc = subprocess.run(
            [sys.executable, "-m", "workro.doctor", "--config-dir", str(self.cfg_dir), "--role", "secondary"],
            capture_output=True,
            text=True,
            timeout=10,
            env={**env, "PYTHONPATH": str(REPO_ROOT / "src")},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertFalse(marker.exists())

        # Explicit check_gateway=True runs gateway check on secondary.
        rep_explicit_gw = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env=env,
            role="secondary",
            check_gateway=True,
            gateway_runner=lambda *a, **k: (0, ""),
        )
        self.assertFalse(rep_explicit_gw["ok"], rep_explicit_gw)
        self.assertIn("catalog_parse_failed", [f["check"] for f in rep_explicit_gw["findings"]])

        # Explicit no_gateway_exec=False also enables gateway check on secondary.
        rep_explicit_exec = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env=env,
            role="secondary",
            no_gateway_exec=False,
            gateway_runner=lambda *a, **k: (0, ""),
        )
        self.assertFalse(rep_explicit_exec["ok"], rep_explicit_exec)
        self.assertIn("catalog_parse_failed", [f["check"] for f in rep_explicit_exec["findings"]])

        # Explicit no_gateway_exec=True still overrides check_gateway=True.
        rep_override_skip = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env=env,
            role="secondary",
            check_gateway=True,
            no_gateway_exec=True,
            gateway_runner=lambda *a, **k: (0, ""),
        )
        self.assertTrue(rep_override_skip["ok"], rep_override_skip)
        self.assertEqual(rep_override_skip["findings"], [])

        # Caller-injected gateway_runner is still invoked when no_gateway_exec is omitted,
        # unless WORKRO_DOCTOR_NO_GATEWAY_EXEC=1 or no_gateway_exec=True suppresses it.
        runner_calls = []

        def stub_runner(*args, **kwargs):
            runner_calls.append((args, kwargs))
            return (0, "")

        rep_injected = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env=env,
            role="secondary",
            gateway_runner=stub_runner,
        )
        self.assertEqual(len(runner_calls), 1)
        self.assertIn("catalog_parse_failed", [f["check"] for f in rep_injected["findings"]])

        runner_calls.clear()
        rep_injected_env_skip = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env={**env, "WORKRO_DOCTOR_NO_GATEWAY_EXEC": "1"},
            role="secondary",
            gateway_runner=stub_runner,
        )
        self.assertEqual(runner_calls, [])
        self.assertTrue(rep_injected_env_skip["ok"], rep_injected_env_skip)

        # With gateway_runner=None, explicit check_gateway=True and no_gateway_exec=False
        # still execute a real gateway_cmd on secondary.
        fast_marker = self.root / "secondary-fast-gw.marker"
        fast_gw = _stub(self.bin_dir / "fast-gw", f': > "{fast_marker}"\nprintf ""\n')
        _write_private(self.cfg_dir / "config.json", {"gateway_cmd": str(fast_gw), "gateway_prefix": "gw"})
        rep_real_check_gw = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env=env,
            role="secondary",
            check_gateway=True,
        )
        self.assertTrue(fast_marker.exists())
        self.assertIn("catalog_parse_failed", [f["check"] for f in rep_real_check_gw["findings"]])

        fast_marker.unlink()
        rep_real_no_skip = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env=env,
            role="secondary",
            no_gateway_exec=False,
        )
        self.assertTrue(fast_marker.exists())
        self.assertIn("catalog_parse_failed", [f["check"] for f in rep_real_no_skip["findings"]])


class MultiPlaneCloudTableDoctorTests(DoctorTestBase):
    """Verify _check_cloud_table matches real dispatch adapters (cursor_cloud, agy_cloud, agy_native_cloud)."""

    def _setup_policy_and_table(
        self,
        *,
        repos: dict,
        table_text: str,
        local_exec: dict | None = None,
        table_name: str = "cloud-table.md",
    ) -> Path:
        self._install_commands("codex", "claude", "orca")
        self._write_clean_base()
        self._write_json("repo-policy.json", _sealed_repo_policy(repos, legacy_policy_path="legacy-policy.json"))
        self._write_json("legacy-policy.json", {"repos": repos})
        table = self.cap_dir / table_name
        table.write_text(table_text, encoding="utf-8")
        if local_exec is None:
            self._write_json("local-exec.json", {"cursor_cloud": {"cloud_lane_file": str(table)}})
        else:
            self._write_json("local-exec.json", local_exec)
        return table

    def test_cloud_table_checks_table_enforced_planes_and_skips_policy_only_planes(self) -> None:
        # cursor_cloud (cursor_cloud.py) and agy_cloud/agy_native_cloud (agy-dispatch.sh) enforce a cloud table.
        cases = (
            ("cursor-cloud", "cursor", "cursor_cloud"),
            ("agy-cloud", "agy", "agy_cloud"),
            ("agy-native", "agy", "agy_native_cloud"),
        )
        for lane_id, agent, placement in cases:
            with self.subTest(placement=placement):
                repos = {
                    "example/missing": {"local_only": False, "source": "operator"},
                    "example/listed": {"local_only": False, "source": "operator"},
                    "example/denied": {
                        "local_only": False,
                        "source": "operator",
                        "denied_placements": [placement],
                    },
                    "example/local": {"local_only": True, "source": "operator"},
                }
                is_cursor = placement == "cursor_cloud"
                table = self._setup_policy_and_table(
                    repos=repos,
                    table_text="| example/listed | row |\n",
                    local_exec=None if is_cursor else {},
                )
                lanes = _live_local_lanes()
                lanes["lanes"].append(_lane(lane_id, agent, placement, status="live"))
                self._write_json("lanes.json", lanes)

                bindir = self._install_commands("codex", "claude", "orca")
                env = (
                    self._plug_env(PATH=str(bindir))
                    if is_cursor
                    else self._plug_env(PATH=str(bindir), WORKRO_CLOUD_LANE_FILE=str(table))
                )
                expected_source = (
                    "local-exec.json cursor_cloud.cloud_lane_file"
                    if is_cursor
                    else "WORKRO_CLOUD_LANE_FILE"
                )

                res = doctor.run_doctor(config_dir=self.cfg_dir, env=env)
                self.assertTrue(res["ok"], res)
                self.assertEqual(
                    res["findings"],
                    [
                        {
                            "check": "cloud_table_repo_missing",
                            "severity": "warn",
                            "detail": f"repo example/missing may run on {placement} but has no row in the table that "
                            f"{expected_source} names; the dispatch gate refuses it",
                        }
                    ],
                )
                self.assertNotIn(str(table), json.dumps(res))

                # Adding the missing row clears the warning.
                with table.open("a", encoding="utf-8") as stream:
                    stream.write("| example/missing | row |\n")
                self.assertEqual(doctor.run_doctor(config_dir=self.cfg_dir, env=env), {"ok": True, "findings": []})

        # claude_cloud and codex_cloud enforce repo-policy.json directly and do NOT read a cloud lane table file.
        for lane_id, agent, placement in (
            ("claude-cloud", "claude", "claude_cloud"),
            ("codex-cloud", "codex", "codex_cloud"),
        ):
            with self.subTest(policy_only_placement=placement):
                repos = {"example/not-in-any-table": {"local_only": False, "source": "operator"}}
                table = self._setup_policy_and_table(
                    repos=repos,
                    table_text="| example/other | row |\n",
                    local_exec={},
                )
                lanes = _live_local_lanes()
                lanes["lanes"].append(_lane(lane_id, agent, placement, status="live"))
                self._write_json("lanes.json", lanes)
                bindir = self._install_commands("codex", "claude", "orca")

                # Neither unset env nor a table missing the repo emits any cloud_table finding.
                res_unset = doctor.run_doctor(config_dir=self.cfg_dir, env=self._plug_env(PATH=str(bindir)))
                self.assertEqual(res_unset, {"ok": True, "findings": []})

                res_with_env = doctor.run_doctor(
                    config_dir=self.cfg_dir,
                    env=self._plug_env(PATH=str(bindir), WORKRO_CLOUD_LANE_FILE=str(table)),
                )
                self.assertEqual(res_with_env, {"ok": True, "findings": []})

    def test_cloud_table_multiple_live_planes_and_partial_denials(self) -> None:
        all_planes = ["agy_cloud", "agy_native_cloud", "claude_cloud", "codex_cloud", "cursor_cloud"]
        repos = {
            "example/all-open": {"local_only": False, "source": "operator"},
            "example/no-cursor": {
                "local_only": False,
                "source": "operator",
                "denied_placements": ["cursor_cloud"],
            },
            "example/all-denied": {
                "local_only": False,
                "source": "operator",
                "denied_placements": all_planes,
            },
        }
        cursor_table = self._setup_policy_and_table(repos=repos, table_text="| example/other | row |\n")
        env_table = self.cap_dir / "env-cloud-table.md"
        env_table.write_text("| example/other | row |\n", encoding="utf-8")
        lanes = _live_local_lanes()
        lanes["lanes"].extend([
            _lane("cursor-cloud", "cursor", "cursor_cloud", status="live"),
            _lane("claude-cloud", "claude", "claude_cloud", status="live"),
            _lane("agy-cloud", "agy", "agy_cloud", status="live"),
            _lane("agy-native", "agy", "agy_native_cloud", status="live"),
            _lane("codex-cloud", "codex", "codex_cloud", status="live"),
        ])
        self._write_json("lanes.json", lanes)

        bindir = self._install_commands("codex", "claude", "orca")
        env = self._plug_env(PATH=str(bindir), WORKRO_CLOUD_LANE_FILE=str(env_table))
        res = doctor.run_doctor(config_dir=self.cfg_dir, env=env)
        self.assertTrue(res["ok"], res)
        details = [f["detail"] for f in res["findings"] if f["check"] == "cloud_table_repo_missing"]
        self.assertEqual(len(details), 3, res)
        self.assertIn(
            "repo example/all-open may run on agy_cloud, agy_native_cloud "
            "but has no row in the table that WORKRO_CLOUD_LANE_FILE names; the dispatch gate refuses it",
            details,
        )
        self.assertIn(
            "repo example/all-open may run on cursor_cloud "
            "but has no row in the table that local-exec.json cursor_cloud.cloud_lane_file names; "
            "the dispatch gate refuses it",
            details,
        )
        self.assertIn(
            "repo example/no-cursor may run on agy_cloud, agy_native_cloud "
            "but has no row in the table that WORKRO_CLOUD_LANE_FILE names; the dispatch gate refuses it",
            details,
        )
        self.assertNotIn("claude_cloud", json.dumps(res))
        self.assertNotIn("codex_cloud", json.dumps(res))
        self.assertNotIn(str(cursor_table), json.dumps(res))
        self.assertNotIn(str(env_table), json.dumps(res))

    def test_agy_planes_use_only_workro_env_and_ignore_legion_and_local_exec_overrides(self) -> None:
        repos = {"example/absent": {"local_only": False, "source": "operator"}}
        env_table = self._setup_policy_and_table(
            repos=repos,
            table_text="| example/listed | row |\n",
            local_exec={},
            table_name="real-env-table.md",
        )
        all_listed_table = self.cap_dir / "all-listed-table.md"
        all_listed_table.write_text("| example/absent | row |\n", encoding="utf-8")
        missing_legion_path = self.cap_dir / "missing-legion-table.md"
        bindir = self._install_commands("codex", "claude", "orca")

        for lane_id, agent, placement in (
            ("agy-cloud", "agy", "agy_cloud"),
            ("agy-native", "agy", "agy_native_cloud"),
        ):
            with self.subTest(placement=placement):
                lanes = _live_local_lanes()
                lanes["lanes"].append(_lane(lane_id, agent, placement, status="live"))
                self._write_json("lanes.json", lanes)
                # Populate unused per-plane and cursor_cloud overrides listing example/absent;
                # agy-dispatch.sh:210 reads ONLY WORKRO_CLOUD_LANE_FILE.
                self._write_json(
                    "local-exec.json",
                    {
                        placement: {"cloud_lane_file": str(all_listed_table)},
                        "cursor_cloud": {"cloud_lane_file": str(all_listed_table)},
                    },
                )

                env_workro = self._plug_env(PATH=str(bindir), WORKRO_CLOUD_LANE_FILE=str(env_table))
                res_workro = doctor.run_doctor(config_dir=self.cfg_dir, env=env_workro)
                self.assertTrue(res_workro["ok"], res_workro)
                self.assertEqual(
                    res_workro["findings"],
                    [
                        {
                            "check": "cloud_table_repo_missing",
                            "severity": "warn",
                            "detail": f"repo example/absent may run on {placement} but has no row in the table that "
                            "WORKRO_CLOUD_LANE_FILE names; the dispatch gate refuses it",
                        }
                    ],
                )

                # Setting ONLY LEGION_CLOUD_LANE_FILE is NOT sufficient for agy-dispatch.sh:210.
                env_legion_only = self._plug_env(PATH=str(bindir), LEGION_CLOUD_LANE_FILE=str(all_listed_table))
                res_legion_only = doctor.run_doctor(config_dir=self.cfg_dir, env=env_legion_only)
                self.assertTrue(res_legion_only["ok"], res_legion_only)
                self.assertEqual(
                    res_legion_only["findings"],
                    [
                        {
                            "check": "cloud_table_missing",
                            "severity": "warn",
                            "detail": f"WORKRO_CLOUD_LANE_FILE for {placement} is not configured; "
                            "the dispatch gate refuses cloud repos",
                        }
                    ],
                )

                # Broken LEGION_CLOUD_LANE_FILE is ignored when WORKRO_CLOUD_LANE_FILE is valid and complete.
                env_workro_ok = self._plug_env(
                    PATH=str(bindir),
                    LEGION_CLOUD_LANE_FILE=str(missing_legion_path),
                    WORKRO_CLOUD_LANE_FILE=str(all_listed_table),
                )
                self.assertEqual(
                    doctor.run_doctor(config_dir=self.cfg_dir, env=env_workro_ok),
                    {"ok": True, "findings": []},
                )
                self.assertNotIn(str(env_table), json.dumps(res_workro))

    def test_cloud_table_unconfigured_on_live_cursor_or_agy_plane_fails_closed(self) -> None:
        repos = {"example/app": {"local_only": False, "source": "operator"}}
        valid_table = self._setup_policy_and_table(
            repos=repos,
            table_text="| example/app | row |\n",
            local_exec={},
            table_name="valid-table.md",
        )
        bindir = self._install_commands("codex", "claude", "orca")

        # 1. Live cursor_cloud with absent local-exec.json or unset/empty cloud_lane_file fails closed.
        lanes_cur = _live_local_lanes()
        lanes_cur["lanes"].append(_lane("cursor-cloud", "cursor", "cursor_cloud", status="live"))
        self._write_json("lanes.json", lanes_cur)
        for label, le_payload in (
            ("missing_local_exec", None),
            ("empty_local_exec", {}),
            ("null_cursor_cloud", {"cursor_cloud": None}),
            ("missing_cloud_lane_file", {"cursor_cloud": {}}),
            ("null_cloud_lane_file", {"cursor_cloud": {"cloud_lane_file": None}}),
            ("empty_cloud_lane_file", {"cursor_cloud": {"cloud_lane_file": ""}}),
        ):
            with self.subTest(cursor_case=label):
                le_path = self.cfg_dir / "local-exec.json"
                if le_payload is None:
                    if le_path.exists():
                        le_path.unlink()
                else:
                    self._write_json("local-exec.json", le_payload)
                # Even if WORKRO_CLOUD_LANE_FILE is set in env, cursor_cloud ignores ambient env.
                res = doctor.run_doctor(
                    config_dir=self.cfg_dir,
                    env=self._plug_env(PATH=str(bindir), WORKRO_CLOUD_LANE_FILE=str(valid_table)),
                )
                self.assertTrue(res["ok"], res)
                self.assertEqual(
                    res["findings"],
                    [
                        {
                            "check": "cloud_table_missing",
                            "severity": "warn",
                            "detail": "local-exec.json cursor_cloud.cloud_lane_file for cursor_cloud "
                            "is not configured; the dispatch gate refuses cloud repos",
                        }
                    ],
                )

        # 2. Live cursor_cloud with valid cloud_lane_file + stopped agy_cloud passes with 0 findings.
        lanes_cursor = _live_local_lanes()
        lanes_cursor["lanes"].extend([
            _lane("cursor-cloud", "cursor", "cursor_cloud", status="live"),
            _lane("agy-cloud", "agy", "agy_cloud", status="stopped"),
        ])
        self._write_json("lanes.json", lanes_cursor)
        self._write_json("local-exec.json", {"cursor_cloud": {"cloud_lane_file": str(valid_table)}})
        self.assertEqual(
            doctor.run_doctor(config_dir=self.cfg_dir, env=self._plug_env(PATH=str(bindir))),
            {"ok": True, "findings": []},
        )

        # 3. Live agy_cloud / agy_native_cloud with unset or empty WORKRO_CLOUD_LANE_FILE fails closed.
        self._write_json("local-exec.json", {})
        for lane_id, placement in (("agy-cloud", "agy_cloud"), ("agy-native", "agy_native_cloud")):
            lanes_agy = _live_local_lanes()
            lanes_agy["lanes"].append(_lane(lane_id, "agy", placement, status="live"))
            self._write_json("lanes.json", lanes_agy)
            for label, env_extra in (
                ("unset", {}),
                ("empty", {"WORKRO_CLOUD_LANE_FILE": ""}),
                ("only_legion_set", {"LEGION_CLOUD_LANE_FILE": str(valid_table)}),
            ):
                with self.subTest(agy_placement=placement, case=label):
                    res = doctor.run_doctor(
                        config_dir=self.cfg_dir,
                        env=self._plug_env(PATH=str(bindir), **env_extra),
                    )
                    self.assertTrue(res["ok"], res)
                    self.assertEqual(
                        res["findings"],
                        [
                            {
                                "check": "cloud_table_missing",
                                "severity": "warn",
                                "detail": f"WORKRO_CLOUD_LANE_FILE for {placement} is not configured; "
                                "the dispatch gate refuses cloud repos",
                            }
                        ],
                    )

    def test_cloud_table_nul_byte_path_does_not_crash_and_returns_finding(self) -> None:
        self.assertFalse(doctor._regular_no_symlink_file("/tmp/secret\x00table.md"))
        self.assertFalse(doctor._regular_nonempty("/tmp/secret\x00table.md"))

        repos = {"example/app": {"local_only": False, "source": "operator"}}
        valid_table = self._setup_policy_and_table(repos=repos, table_text="| example/app | row |\n", local_exec={})
        bindir = self._install_commands("codex", "claude", "orca")

        # 1. Embedded NUL byte in WORKRO_CLOUD_LANE_FILE for agy_cloud fails closed without crashing.
        lanes = _live_local_lanes()
        lanes["lanes"].append(_lane("agy-cloud", "agy", "agy_cloud", status="live"))
        self._write_json("lanes.json", lanes)
        env = self._plug_env(PATH=str(bindir), WORKRO_CLOUD_LANE_FILE=f"{self.cap_dir}/secret-nul\x00table.md")
        res = doctor.run_doctor(config_dir=self.cfg_dir, env=env)
        self.assertFalse(res["ok"], res)
        self.assertEqual(
            res["findings"],
            [
                {
                    "check": "cloud_table_unreadable",
                    "severity": "error",
                    "detail": "WORKRO_CLOUD_LANE_FILE for agy_cloud is invalid or unreadable (invalid_path); "
                    "the dispatch gate refuses cloud repos",
                }
            ],
        )
        self.assertNotIn("secret-nul", json.dumps(res))

        # Embedded NUL byte in LEGION_CLOUD_LANE_FILE is ignored by agy_cloud when WORKRO_CLOUD_LANE_FILE is valid.
        env_legion_nul = self._plug_env(
            PATH=str(bindir),
            LEGION_CLOUD_LANE_FILE=f"{self.cap_dir}/secret-legion-nul\x00table.md",
            WORKRO_CLOUD_LANE_FILE=str(valid_table),
        )
        self.assertEqual(doctor.run_doctor(config_dir=self.cfg_dir, env=env_legion_nul), {"ok": True, "findings": []})

        # 2. Embedded NUL byte in local-exec.json cursor_cloud.cloud_lane_file for cursor_cloud.
        lanes = _live_local_lanes()
        lanes["lanes"].append(_lane("cursor-cloud", "cursor", "cursor_cloud", status="live"))
        self._write_json("lanes.json", lanes)
        self._write_json(
            "local-exec.json",
            {"cursor_cloud": {"cloud_lane_file": f"{self.cap_dir}/secret-cursor-nul\x00table.md"}},
        )
        res_cursor = doctor.run_doctor(config_dir=self.cfg_dir, env=self._plug_env(PATH=str(bindir)))
        self.assertFalse(res_cursor["ok"], res_cursor)
        self.assertEqual(
            res_cursor["findings"],
            [
                {
                    "check": "cloud_table_unreadable",
                    "severity": "error",
                    "detail": "local-exec.json cursor_cloud.cloud_lane_file for cursor_cloud is invalid or unreadable "
                    "(invalid_path); the dispatch gate refuses cloud repos",
                }
            ],
        )
        self.assertNotIn("secret-cursor-nul", json.dumps(res_cursor))

    def test_cloud_table_missing_symlink_and_unreadable_paths_surface_findings(self) -> None:
        repos = {"example/app": {"local_only": False, "source": "operator"}}
        real_table = self._setup_policy_and_table(
            repos=repos,
            table_text="| example/app | row |\n",
            local_exec={},
            table_name="real-target-table.md",
        )
        bindir = self._install_commands("codex", "claude", "orca")

        missing_path = self.cap_dir / "secret-missing-dir" / "deleted-table.md"
        link_path = self.cap_dir / "secret-link-table.md"
        link_path.symlink_to(real_table)
        dir_path = self.cap_dir / "secret-table-dir"
        dir_path.mkdir()
        unreadable_path = self.cap_dir / "secret-unreadable-table.md"
        unreadable_path.write_text("| example/app | row |\n", encoding="utf-8")
        unreadable_path.chmod(0o000)
        self.addCleanup(lambda: unreadable_path.chmod(0o600) if unreadable_path.exists() else None)

        # 1. agy_cloud with missing / symlink / dir / unreadable WORKRO_CLOUD_LANE_FILE.
        lanes = _live_local_lanes()
        lanes["lanes"].append(_lane("agy-cloud", "agy", "agy_cloud", status="live"))
        self._write_json("lanes.json", lanes)

        res_missing = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env=self._plug_env(PATH=str(bindir), WORKRO_CLOUD_LANE_FILE=str(missing_path)),
        )
        self.assertTrue(res_missing["ok"], res_missing)
        self.assertEqual(
            res_missing["findings"],
            [
                {
                    "check": "cloud_table_missing",
                    "severity": "warn",
                    "detail": "WORKRO_CLOUD_LANE_FILE for agy_cloud points to a missing file; "
                    "the dispatch gate refuses cloud repos",
                }
            ],
        )
        self.assertNotIn("secret-missing-dir", json.dumps(res_missing))

        # Valid LEGION_CLOUD_LANE_FILE does NOT mask a missing WORKRO_CLOUD_LANE_FILE for agy_cloud.
        res_workro_missing_with_legion = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env=self._plug_env(
                PATH=str(bindir),
                LEGION_CLOUD_LANE_FILE=str(real_table),
                WORKRO_CLOUD_LANE_FILE=str(missing_path),
            ),
        )
        self.assertTrue(res_workro_missing_with_legion["ok"], res_workro_missing_with_legion)
        self.assertEqual(res_workro_missing_with_legion["findings"][0]["check"], "cloud_table_missing")
        self.assertEqual(res_workro_missing_with_legion["findings"][0]["severity"], "warn")
        self.assertIn("WORKRO_CLOUD_LANE_FILE", res_workro_missing_with_legion["findings"][0]["detail"])

        res_symlink = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env=self._plug_env(PATH=str(bindir), WORKRO_CLOUD_LANE_FILE=str(link_path)),
        )
        self.assertFalse(res_symlink["ok"], res_symlink)
        self.assertEqual(
            res_symlink["findings"],
            [
                {
                    "check": "cloud_table_unreadable",
                    "severity": "error",
                    "detail": "WORKRO_CLOUD_LANE_FILE for agy_cloud is invalid or unreadable (symlink); "
                    "the dispatch gate refuses cloud repos",
                }
            ],
        )
        self.assertNotIn("secret-link-table.md", json.dumps(res_symlink))
        self.assertNotIn("real-target-table.md", json.dumps(res_symlink))

        res_dir = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env=self._plug_env(PATH=str(bindir), WORKRO_CLOUD_LANE_FILE=str(dir_path)),
        )
        self.assertFalse(res_dir["ok"], res_dir)
        self.assertEqual(res_dir["findings"][0]["check"], "cloud_table_unreadable")
        self.assertIn("(is_dir)", res_dir["findings"][0]["detail"])

        if os.geteuid() != 0:
            res_unreadable = doctor.run_doctor(
                config_dir=self.cfg_dir,
                env=self._plug_env(PATH=str(bindir), WORKRO_CLOUD_LANE_FILE=str(unreadable_path)),
            )
            self.assertFalse(res_unreadable["ok"], res_unreadable)
            self.assertEqual(res_unreadable["findings"][0]["check"], "cloud_table_unreadable")
            self.assertIn("(unreadable)", res_unreadable["findings"][0]["detail"])
            self.assertNotIn("secret-unreadable-table.md", json.dumps(res_unreadable))

        # 2. cursor_cloud with missing / symlink / unreadable local-exec.json cursor_cloud.cloud_lane_file.
        lanes = _live_local_lanes()
        lanes["lanes"].append(_lane("cursor-cloud", "cursor", "cursor_cloud", status="live"))
        self._write_json("lanes.json", lanes)

        self._write_json("local-exec.json", {"cursor_cloud": {"cloud_lane_file": str(missing_path)}})
        res_cur_missing = doctor.run_doctor(config_dir=self.cfg_dir, env=self._plug_env(PATH=str(bindir)))
        self.assertTrue(res_cur_missing["ok"], res_cur_missing)
        self.assertEqual(
            res_cur_missing["findings"],
            [
                {
                    "check": "cloud_table_missing",
                    "severity": "warn",
                    "detail": "local-exec.json cursor_cloud.cloud_lane_file for cursor_cloud points to a missing file; "
                    "the dispatch gate refuses cloud repos",
                }
            ],
        )
        self.assertNotIn("secret-missing-dir", json.dumps(res_cur_missing))

        self._write_json("local-exec.json", {"cursor_cloud": {"cloud_lane_file": str(link_path)}})
        res_cur_symlink = doctor.run_doctor(config_dir=self.cfg_dir, env=self._plug_env(PATH=str(bindir)))
        self.assertFalse(res_cur_symlink["ok"], res_cur_symlink)
        self.assertEqual(
            res_cur_symlink["findings"],
            [
                {
                    "check": "cloud_table_unreadable",
                    "severity": "error",
                    "detail": "local-exec.json cursor_cloud.cloud_lane_file for cursor_cloud is invalid or unreadable "
                    "(symlink); the dispatch gate refuses cloud repos",
                }
            ],
        )
        self.assertNotIn("secret-link-table.md", json.dumps(res_cur_symlink))
        self.assertNotIn("real-target-table.md", json.dumps(res_cur_symlink))

        if os.geteuid() != 0:
            self._write_json("local-exec.json", {"cursor_cloud": {"cloud_lane_file": str(unreadable_path)}})
            res_cur_unreadable = doctor.run_doctor(config_dir=self.cfg_dir, env=self._plug_env(PATH=str(bindir)))
            self.assertFalse(res_cur_unreadable["ok"], res_cur_unreadable)
            self.assertEqual(res_cur_unreadable["findings"][0]["check"], "cloud_table_unreadable")
            self.assertIn("(unreadable)", res_cur_unreadable["findings"][0]["detail"])
            self.assertNotIn("secret-unreadable-table.md", json.dumps(res_cur_unreadable))

    def test_cloud_table_agy_native_falls_back_to_deploy_vendor_env_file(self) -> None:
        repos = {"example/app": {"local_only": False, "source": "operator"}}
        listed_table = self._setup_policy_and_table(
            repos=repos,
            table_text="| example/app | row |\n",
            local_exec={},
            table_name="vendor-listed-table.md",
        )
        omitted_table = self.cap_dir / "vendor-omitted-table.md"
        omitted_table.write_text("| example/other | row |\n", encoding="utf-8")
        symlink_table = self.cap_dir / "secret-vendor-table-link.md"
        symlink_table.symlink_to(listed_table)

        lanes = _live_local_lanes()
        lanes["lanes"].append(_lane("agy-native", "agy", "agy_native_cloud", status="live"))
        self._write_json("lanes.json", lanes)
        bindir = self._install_commands("codex", "claude", "orca")

        vendor_env = self.cap_dir / "secret-vendor.env"
        _write_private(vendor_env, f'export WORKRO_CLOUD_LANE_FILE="{listed_table}"\n')
        self._write_json("deploy.json", {"vendor_env_file": str(vendor_env)})

        # 1. Plain shell (WORKRO_CLOUD_LANE_FILE absent or empty in env) reads vendor_env_file -> 0 findings.
        for label, extra_env in (("unset", {}), ("empty", {"WORKRO_CLOUD_LANE_FILE": ""})):
            with self.subTest(env_case=label):
                res = doctor.run_doctor(
                    config_dir=self.cfg_dir,
                    env=self._plug_env(PATH=str(bindir), **extra_env),
                )
                self.assertEqual(res, {"ok": True, "findings": []})

        # 2. When the vendor_env_file table omits the repo, doctor still reports cloud_table_repo_missing.
        _write_private(vendor_env, f"WORKRO_CLOUD_LANE_FILE={omitted_table}\n")
        res_omitted = doctor.run_doctor(config_dir=self.cfg_dir, env=self._plug_env(PATH=str(bindir)))
        self.assertTrue(res_omitted["ok"], res_omitted)
        self.assertEqual(
            res_omitted["findings"],
            [
                {
                    "check": "cloud_table_repo_missing",
                    "severity": "warn",
                    "detail": "repo example/app may run on agy_native_cloud but has no row in the table that "
                    "WORKRO_CLOUD_LANE_FILE names; the dispatch gate refuses it",
                }
            ],
        )
        self.assertNotIn("secret-vendor.env", json.dumps(res_omitted))
        self.assertNotIn("vendor-omitted-table.md", json.dumps(res_omitted))

        # 3. Symlink table configured in vendor_env_file still fails closed as cloud_table_unreadable.
        _write_private(vendor_env, f"WORKRO_CLOUD_LANE_FILE={symlink_table}\n")
        res_sym_table = doctor.run_doctor(config_dir=self.cfg_dir, env=self._plug_env(PATH=str(bindir)))
        self.assertFalse(res_sym_table["ok"], res_sym_table)
        self.assertEqual(
            res_sym_table["findings"],
            [
                {
                    "check": "cloud_table_unreadable",
                    "severity": "error",
                    "detail": "WORKRO_CLOUD_LANE_FILE for agy_native_cloud is invalid or unreadable (symlink); "
                    "the dispatch gate refuses cloud repos",
                }
            ],
        )
        self.assertNotIn("secret-vendor-table-link.md", json.dumps(res_sym_table))

        # 4. Symlink vendor_env_file or vendor_env_file lacking WORKRO_CLOUD_LANE_FILE still fails closed.
        _write_private(vendor_env, f"WORKRO_CLOUD_LANE_FILE={listed_table}\n")
        vendor_env_link = self.cap_dir / "secret-vendor-link.env"
        vendor_env_link.symlink_to(vendor_env)
        self._write_json("deploy.json", {"vendor_env_file": str(vendor_env_link)})
        res_sym_vendor = doctor.run_doctor(config_dir=self.cfg_dir, env=self._plug_env(PATH=str(bindir)))
        self.assertTrue(res_sym_vendor["ok"], res_sym_vendor)
        self.assertEqual(
            res_sym_vendor["findings"],
            [
                {
                    "check": "cloud_table_missing",
                    "severity": "warn",
                    "detail": "WORKRO_CLOUD_LANE_FILE for agy_native_cloud is not configured; "
                    "the dispatch gate refuses cloud repos",
                }
            ],
        )
        self.assertNotIn("secret-vendor-link.env", json.dumps(res_sym_vendor))

        _write_private(vendor_env, "OTHER_VENDOR_KEY=ok\n")
        self._write_json("deploy.json", {"vendor_env_file": str(vendor_env)})
        res_absent_key = doctor.run_doctor(config_dir=self.cfg_dir, env=self._plug_env(PATH=str(bindir)))
        self.assertTrue(res_absent_key["ok"], res_absent_key)
        self.assertEqual(
            res_absent_key["findings"],
            [
                {
                    "check": "cloud_table_missing",
                    "severity": "warn",
                    "detail": "WORKRO_CLOUD_LANE_FILE for agy_native_cloud is not configured; "
                    "the dispatch gate refuses cloud repos",
                }
            ],
        )


class OpsConfigLaunchdLinuxSecondaryTests(unittest.TestCase):
    """Verify ops_config allows Linux/secondary hosts without macOS launchd_label while keeping primary/macOS strict."""

    def setUp(self) -> None:
        self._tmp = config_test_dir()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir(mode=0o700)
        self.cfg_dir.chmod(0o700)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir(mode=0o755)
        self.workro_bin = _stub(self.bin_dir / "workro", "exit 0\n")
        self.orca_cmd = _stub(self.bin_dir / "orca", "exit 0\n")

    def _base_doc(self, **changes):
        doc = {
            "version": 1,
            "host_label": "host-secondary",
            "bind_host": "127.0.0.1",
            "port": 18030,
            "state_dir": str(self.root / "state" / "live-board"),
            "launchd_label": "org.example.aro.live-board",
            "workro_bin": str(self.workro_bin),
            "orca_cmd": str(self.orca_cmd),
            "local_bots": ["bot-alpha"],
            "remote_bots": [],
            "bot_repo_map": {"bot-alpha": "org/app-alpha"},
            "plane_labels": {"local": "local"},
            "allowed_hosts": [],
            "allowed_host_suffixes": [],
            "cache_ttl_s": 2.0,
            "collection_budget_s": 4.2,
        }
        doc.update(changes)
        return doc

    def test_linux_and_secondary_allow_missing_or_null_launchd_label(self) -> None:
        doc_no_launchd = self._base_doc()
        del doc_no_launchd["launchd_label"]
        _write_private(self.cfg_dir / "live-board.json", doc_no_launchd)

        # 1. Linux host loads config without launchd_label cleanly.
        loaded_linux = ops_config.load_live_board_config(config_dir=self.cfg_dir, platform="linux")
        self.assertIsNone(loaded_linux["launchd_label"])
        self.assertRegex(loaded_linux["config_digest"], r"^[0-9a-f]{16}$")
        self.assertEqual(set(loaded_linux) - {"config_digest"}, set(ops_config.ALLOWED_LIVE_BOARD_KEYS))

        # 2. Explicit null launchd_label on Linux also loads with identical digest.
        _write_private(self.cfg_dir / "live-board.json", self._base_doc(launchd_label=None))
        loaded_null = ops_config.load_live_board_config(config_dir=self.cfg_dir, platform="linux")
        self.assertEqual(loaded_null, loaded_linux)

        # 3. Secondary host (via deploy.json) on macOS also allows omitted launchd_label.
        _write_private(self.cfg_dir / "live-board.json", doc_no_launchd)
        _write_private(self.cfg_dir / "deploy.json", {"role": "secondary"})
        loaded_sec = ops_config.load_live_board_config(config_dir=self.cfg_dir, platform="darwin")
        self.assertIsNone(loaded_sec["launchd_label"])

        # 4. Secondary host via WORKRO_DOCTOR_ROLE env also allows omitted launchd_label.
        (self.cfg_dir / "deploy.json").unlink()
        loaded_env_sec = ops_config.load_live_board_config(
            config_dir=self.cfg_dir,
            env={"WORKRO_DOCTOR_ROLE": "secondary"},
            platform="darwin",
        )
        self.assertIsNone(loaded_env_sec["launchd_label"])

        # 5. Direct validate_live_board_config helpers work with host_role/platform/require_launchd_label.
        val_sec = ops_config.validate_live_board_config(doc_no_launchd, host_role="secondary")
        val_linux = ops_config.validate_live_board_config(doc_no_launchd, platform="linux")
        val_opt = ops_config.validate_live_board_config(doc_no_launchd, require_launchd_label=False)
        self.assertEqual(val_sec, loaded_linux)
        self.assertEqual(val_linux, loaded_linux)
        self.assertEqual(val_opt, loaded_linux)

    def test_primary_macos_and_invalid_launchd_label_stay_fail_closed(self) -> None:
        doc_no_launchd = self._base_doc()
        del doc_no_launchd["launchd_label"]
        _write_private(self.cfg_dir / "live-board.json", doc_no_launchd)

        # Primary macOS rejects missing launchd_label.
        with self.assertRaises(ops_config.OpsConfigError) as missing_ctx:
            ops_config.load_live_board_config(config_dir=self.cfg_dir, platform="darwin")
        self.assertEqual((missing_ctx.exception.reason, missing_ctx.exception.field), ("missing_key", "launchd_label"))

        # Bogus deploy.json role fails closed to primary on macOS.
        _write_private(self.cfg_dir / "deploy.json", {"role": "bogus"})
        with self.assertRaises(ops_config.OpsConfigError) as bogus_ctx:
            ops_config.load_live_board_config(config_dir=self.cfg_dir, platform="darwin")
        self.assertEqual((bogus_ctx.exception.reason, bogus_ctx.exception.field), ("missing_key", "launchd_label"))
        (self.cfg_dir / "deploy.json").unlink()

        # Primary macOS rejects null launchd_label.
        _write_private(self.cfg_dir / "live-board.json", self._base_doc(launchd_label=None))
        with self.assertRaises(ops_config.OpsConfigError) as null_ctx:
            ops_config.load_live_board_config(config_dir=self.cfg_dir, platform="darwin")
        self.assertEqual((null_ctx.exception.reason, null_ctx.exception.field), ("expected_string", "launchd_label"))

        # Even on Linux / secondary, invalid non-null launchd_label values are still rejected fail-closed.
        for bad, reason in (
            ("", "empty_string"),
            ("org/bad", "invalid_launchd_label"),
            ("org.example;id", "invalid_launchd_label"),
            (private_host("svc"), "private_host_rejected"),
            (123, "expected_string"),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ops_config.OpsConfigError) as caught:
                    ops_config.validate_live_board_config(
                        self._base_doc(launchd_label=bad),
                        host_role="secondary",
                        platform="linux",
                    )
                self.assertEqual((caught.exception.reason, caught.exception.field), (reason, "launchd_label"))

        # Invalid host_role fails closed.
        with self.assertRaises(ops_config.OpsConfigError) as role_ctx:
            ops_config.validate_live_board_config(self._base_doc(), host_role="bogus")
        self.assertEqual((role_ctx.exception.reason, role_ctx.exception.field), ("invalid_host_role", "host_role"))

        # Invalid non-empty WORKRO_DOCTOR_ROLE raises ValueError (fail closed, matching doctor.py).
        _write_private(self.cfg_dir / "live-board.json", doc_no_launchd)
        _write_private(self.cfg_dir / "deploy.json", {"role": "secondary"})
        for bad_env_role in ("bogus", "PRIMARY", "admin", "secondary-host"):
            with self.subTest(bad_env_role=bad_env_role):
                with self.assertRaisesRegex(ValueError, "WORKRO_DOCTOR_ROLE"):
                    ops_config.load_live_board_config(
                        config_dir=self.cfg_dir,
                        env={"WORKRO_DOCTOR_ROLE": bad_env_role},
                        platform="darwin",
                    )
                with self.assertRaisesRegex(ValueError, "WORKRO_DOCTOR_ROLE"):
                    ops_config.load_live_board_config(
                        config_dir=self.cfg_dir,
                        env={"WORKRO_DOCTOR_ROLE": bad_env_role},
                        platform="linux",
                    )

        # Empty or whitespace-only WORKRO_DOCTOR_ROLE falls through cleanly to deploy.json.
        for blank_role in ("", "   "):
            with self.subTest(blank_role=blank_role):
                loaded_blank = ops_config.load_live_board_config(
                    config_dir=self.cfg_dir,
                    env={"WORKRO_DOCTOR_ROLE": blank_role},
                    platform="darwin",
                )
                self.assertIsNone(loaded_blank["launchd_label"])
        (self.cfg_dir / "deploy.json").unlink()

        # Primary macOS with valid launchd_label succeeds with deterministic digest.
        _write_private(self.cfg_dir / "live-board.json", self._base_doc())
        loaded_mac = ops_config.load_live_board_config(config_dir=self.cfg_dir, platform="darwin")
        self.assertEqual(loaded_mac["launchd_label"], "org.example.aro.live-board")
        self.assertRegex(loaded_mac["config_digest"], r"^[0-9a-f]{16}$")


if __name__ == "__main__":
    unittest.main()
