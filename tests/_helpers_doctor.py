"""Shared helpers and base fixture class for `workro doctor` tests.

No test_* methods and no runTest method, so unittest discovery ignores this
module.
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from tests import config_test_dir
from workro import cli

REPO_ROOT = Path(__file__).resolve().parent.parent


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


def _clean_gateway_config() -> dict:
    return {
        "gateway_cmd": "/opt/workro-example/bin/gw",
        "gateway_prefix": "gw",
    }


def _clean_keyallow_map() -> dict:
    return {
        "lanes": {
            "codex": "codex",
            "claude": "anthropic",
        }
    }


class DoctorTestBase(unittest.TestCase):
    """Shared fixture without tests, so other modules can reuse it."""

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

    def _write_clean_base(self, *, with_gateway: bool = False) -> None:
        self._write_json("routing.json", _clean_routing())
        self._write_json("lanes.json", _live_local_lanes())
        self._write_json("limits.json", _clean_limits())
        if with_gateway:
            self._write_json("config.json", _clean_gateway_config())
            self._write_json("keyallow-map.json", _clean_keyallow_map())

    def _invoke(self, *args: str, gateway_runner=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["doctor", *args], gateway_runner=gateway_runner)
        return code, out.getvalue(), err.getvalue()

    def _write_grok_vm_lane(self, *, status: str = "entry_present_unprobed") -> None:
        lanes = _live_local_lanes()
        lanes["lanes"].append(
            _lane("grok-vm", "grok", "vm_pro", status=status, account_lane="grok", key="gateway")
        )
        self._write_json("lanes.json", lanes)

    def _provider_script(self, root: Path | None = None) -> Path:
        base = self.cap_dir if root is None else root
        path = base / "vendor" / "legacy" / "scripts" / "vm" / "provider.sh"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def _cloud_list(self, name: str = "cloud-lane.md") -> Path:
        path = self.cap_dir / name
        path.write_text("| owner/name | placeholder |\n", encoding="utf-8")
        return path

    def _key_dir(
        self,
        label: str = "instabox-keys",
        *,
        dir_mode: int = 0o700,
        file_mode: int = 0o600,
        link: bool = False,
        file_name: str = "vmacct1",
    ) -> Path:
        directory = self.cap_dir / label
        directory.mkdir()
        os.chmod(directory, dir_mode)
        sentinel = "vm-key-sentinel"
        if link:
            target = self.cap_dir / f"{label}-target"
            target.write_text(sentinel, encoding="utf-8")
            os.chmod(target, file_mode)
            (directory / file_name).symlink_to(target)
        else:
            key = directory / file_name
            key.write_text(sentinel, encoding="utf-8")
            os.chmod(key, file_mode)
        return directory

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

    def _assert_no_secret_leak(self, payload: dict, *needles: str) -> None:
        blob = json.dumps(payload)
        for needle in ("vm-key-sentinel", "vmacct1", str(self.cap_dir), *needles):
            self.assertNotIn(needle, blob)

