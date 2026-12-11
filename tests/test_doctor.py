"""Unit tests for read-only `workro doctor` subcommand (stdlib unittest only)."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

from tests import config_test_dir
from workro import cli
from workro import doctor
from workro import keyallow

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


def _clean_lanes() -> dict:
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


class DoctorTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = config_test_dir()
        self.cfg_dir = Path(os.path.realpath(self._tmp.name))
        self._cap_tmp = config_test_dir()
        self.cap_dir = Path(os.path.realpath(self._cap_tmp.name))
        self.capacity_script = self.cap_dir / "capacity.sh"
        self.capacity_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.capacity_script.chmod(0o755)
        self._old_cfg = os.environ.get("WORKRO_CONFIG_DIR")
        self._old_state = os.environ.get("WORKRO_STATE_DIR")
        self._old_cap = os.environ.get("WORKRO_CAPACITY_SCRIPT")
        self.unused_state_dir = self.cfg_dir / "state-must-not-exist"
        os.environ["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        os.environ["WORKRO_STATE_DIR"] = str(self.unused_state_dir)
        os.environ["WORKRO_CAPACITY_SCRIPT"] = str(self.capacity_script)

    def tearDown(self) -> None:
        if self._old_cfg is None:
            os.environ.pop("WORKRO_CONFIG_DIR", None)
        else:
            os.environ["WORKRO_CONFIG_DIR"] = self._old_cfg
        if self._old_state is None:
            os.environ.pop("WORKRO_STATE_DIR", None)
        else:
            os.environ["WORKRO_STATE_DIR"] = self._old_state
        if self._old_cap is None:
            os.environ.pop("WORKRO_CAPACITY_SCRIPT", None)
        else:
            os.environ["WORKRO_CAPACITY_SCRIPT"] = self._old_cap
        self._cap_tmp.cleanup()
        self._tmp.cleanup()

    def _write_json(self, name: str, payload) -> Path:
        path = self.cfg_dir / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _write_clean_base(self, *, with_gateway: bool = False) -> None:
        self._write_json("routing.json", _clean_routing())
        self._write_json("lanes.json", _clean_lanes())
        self._write_json("limits.json", _clean_limits())
        if with_gateway:
            self._write_json("config.json", _clean_gateway_config())
            self._write_json("keyallow-map.json", _clean_keyallow_map())

    def _invoke(self, *args: str, gateway_runner=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["doctor", *args], gateway_runner=gateway_runner)
        return code, out.getvalue(), err.getvalue()

    def test_clean_config_passes_exit_0_and_is_readonly(self) -> None:
        self._write_clean_base(with_gateway=True)
        before_files = {
            p.name: p.read_bytes() for p in sorted(self.cfg_dir.iterdir())
        }
        calls = []

        def fake_gateway(argv, timeout=None, env=None):
            calls.append((list(argv), timeout))
            return (
                0,
                "  Group Alpha   group/alpha   smart   "
                "gw/codex/gpt-5.4:high · gw/anthropic/claude-sonnet-4-6:high\n",
            )

        code, stdout, stderr = self._invoke(gateway_runner=fake_gateway)
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(calls, [], "gateway runner must not run without --gateway")
        self.assertEqual(json.loads(stdout), {"ok": True, "findings": []})

        code_gw, stdout_gw, stderr_gw = self._invoke("--gateway", gateway_runner=fake_gateway)
        self.assertEqual(code_gw, 0)
        self.assertEqual(stderr_gw, "")
        self.assertEqual(json.loads(stdout_gw), {"ok": True, "findings": []})
        self.assertEqual(len(calls), 1, "gateway catalog command must run once")
        self.assertEqual(calls[0][0], ["/opt/workro-example/bin/gw", "groups"])
        self.assertEqual(calls[0][1], keyallow.DEFAULT_GATEWAY_TIMEOUT_S)

        after_files = {
            p.name: p.read_bytes() for p in sorted(self.cfg_dir.iterdir())
        }
        self.assertEqual(before_files, after_files)
        self.assertFalse(self.unused_state_dir.exists())

    def test_placement_without_legal_agent_by_routing_ban_exit_1(self) -> None:
        routing = _clean_routing()
        routing["agent_placement_bans"] = [{"agent": "agy", "placement": "remote-a"}]
        lanes = {
            "lanes": [
                _lane("codex-local", "codex", "local", status="live"),
                _lane("agy-remote", "agy", "remote-a", status="entry_present_unprobed"),
            ]
        }
        self._write_json("routing.json", routing)
        self._write_json("lanes.json", lanes)
        self._write_json("limits.json", _clean_limits())

        code, stdout, stderr = self._invoke()
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(len(payload["findings"]), 1)
        finding = payload["findings"][0]
        self.assertEqual(finding["check"], "placement_without_legal_agent")
        self.assertEqual(finding["severity"], "error")
        self.assertIn("remote-a", finding["detail"])
        self.assertIn("agy", finding["detail"])
        self.assertIn("agent_placement_banned", finding["detail"])

    def test_placement_without_legal_agent_by_remote_exclusion_exit_1(self) -> None:
        routing = _clean_routing()
        routing["agent_placement_bans"] = [{"agent": "agy", "placement": "remote-a"}]
        lanes = {
            "lanes": [
                _lane("codex-local", "codex", "local", status="live"),
                _lane("codex-remote", "codex", "remote-a", status="stopped"),
                _lane("agy-remote", "agy", "remote-a", status="entry_present_unprobed"),
            ]
        }
        self._write_json("routing.json", routing)
        self._write_json("lanes.json", lanes)
        self._write_json("limits.json", _clean_limits())

        code, stdout, _ = self._invoke()
        self.assertEqual(code, 1)
        payload = json.loads(stdout)
        self.assertFalse(payload["ok"])
        matches = [f for f in payload["findings"] if f["check"] == "placement_without_legal_agent"]
        self.assertEqual(len(matches), 1)
        detail = matches[0]["detail"]
        self.assertIn("remote-a", detail)
        self.assertIn("agy: agent_placement_banned", detail)
        self.assertIn("codex: remote_dispatch_exclusion:remote_a_orca_unconfigured", detail)

    def test_valid_orca_config_makes_codex_and_grok_legal_on_remote_a(self) -> None:
        routing = _clean_routing()
        routing["agent_placement_bans"] = [{"agent": "agy", "placement": "remote-a"}]
        lanes = {
            "lanes": [
                _lane("codex-local", "codex", "local", status="live"),
                _lane("codex-remote", "codex", "remote-a", status="live"),
                _lane("grok-remote", "grok", "remote-a", status="live"),
                _lane("agy-remote", "agy", "remote-a", status="entry_present_unprobed"),
            ]
        }
        self._write_json("routing.json", routing)
        self._write_json("lanes.json", lanes)
        self._write_json("limits.json", _clean_limits())
        self._write_json(
            "local-exec.json",
            {
                "orca": {
                    "enabled": False,
                    "command": "orca",
                    "environment": "remote-a-env",
                    "repo_selectors": {"org-x/repo-y": "id:proj-remote-1"},
                    "agents": ["codex", "grok"],
                    "worker_identity": {"name": "Workro", "email": "workro@localhost"},
                    "poll_interval_s": 10,
                    "timeouts": {"submit_s": 60, "poll_s": 15, "collect_s": 1800, "release_s": 15},
                }
            },
        )
        code_dis, stdout_dis, _ = self._invoke()
        self.assertEqual(code_dis, 1)
        payload_dis = json.loads(stdout_dis)
        self.assertFalse(payload_dis["ok"])
        self.assertTrue(any("remote_a_orca_unconfigured" in f["detail"] for f in payload_dis["findings"]))

        self._write_json(
            "local-exec.json",
            {
                "orca": {
                    "enabled": True,
                    "command": "orca",
                    "environment": "remote-a-env",
                    "repo_selectors": {"org-x/repo-y": "id:proj-remote-1"},
                    "agents": ["codex", "grok"],
                    "worker_identity": {"name": "Workro", "email": "workro@localhost"},
                    "poll_interval_s": 10,
                    "timeouts": {"submit_s": 60, "poll_s": 15, "collect_s": 1800, "release_s": 15},
                }
            },
        )
        before_files = {
            p.name: p.read_bytes() for p in sorted(self.cfg_dir.iterdir()) if p.is_file()
        }

        code, stdout, stderr = self._invoke()
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["findings"], [])
        after_files = {
            p.name: p.read_bytes() for p in sorted(self.cfg_dir.iterdir()) if p.is_file()
        }
        self.assertEqual(before_files, after_files)
        self.assertFalse(self.unused_state_dir.exists())

    def test_plane_caps_invalid_local_mismatch_exit_1(self) -> None:
        self._write_clean_base()
        bad_limits = _clean_limits()
        bad_limits["plane_caps"]["value"]["local"] = 4
        self._write_json("limits.json", bad_limits)

        code, stdout, stderr = self._invoke()
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(len(payload["findings"]), 1)
        finding = payload["findings"][0]
        self.assertEqual(finding["check"], "plane_caps_invalid")
        self.assertEqual(finding["severity"], "error")
        self.assertIn("local must match the valid local_workers hard cap", finding["detail"])

    def test_plane_caps_invalid_bad_local_workers_exit_1(self) -> None:
        self._write_clean_base()
        bad_limits = _clean_limits()
        bad_limits["local_workers"]["value"] = [4, 2]
        self._write_json("limits.json", bad_limits)

        code, stdout, _ = self._invoke()
        self.assertEqual(code, 1)
        payload = json.loads(stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["findings"][0]["check"], "plane_caps_invalid")
        self.assertEqual(payload["findings"][0]["severity"], "error")

    def test_live_lane_banned_fires_warn_only_exit_0(self) -> None:
        routing = _clean_routing()
        routing["agent_placement_bans"] = [{"agent": "codex", "placement": "local"}]
        lanes = {
            "lanes": [
                _lane("agy-remote", "agy", "remote-a", status="live"),
                _lane("codex-remote", "codex", "remote-a", status="live"),
                _lane("grok-remote", "grok", "remote-a", status="stopped"),
                _lane("codex-local", "codex", "local", status="live"),
                _lane("claude-local", "claude", "local", status="live"),
            ]
        }
        self._write_json("routing.json", routing)
        self._write_json("lanes.json", lanes)
        self._write_json("limits.json", _clean_limits())

        code, stdout, stderr = self._invoke()
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["findings"]), 2)
        for finding in payload["findings"]:
            self.assertEqual(finding["check"], "live_lane_banned")
            self.assertEqual(finding["severity"], "warn")
        details = [f["detail"] for f in payload["findings"]]
        self.assertTrue(any("codex-remote" in d and "remote_a_orca_unconfigured" in d for d in details))
        self.assertTrue(any("codex-local" in d and "agent_placement_banned" in d for d in details))
        self.assertFalse(any("grok-remote" in d for d in details))

    def test_gateway_rated_model_not_in_catalog_fires_warn_exit_0(self) -> None:
        self._write_clean_base(with_gateway=True)
        calls = []

        def fake_gateway(argv, timeout=None, env=None):
            calls.append((list(argv), timeout))
            # gw/codex/gpt-5.4 is present; anthropic/claude-sonnet-4-6 lacks gw prefix.
            return (
                0,
                "  Group Alpha   group/alpha   smart   "
                "gw/codex/gpt-5.4:xhigh · anthropic/claude-sonnet-4-6\n",
            )

        code, stdout, stderr = self._invoke("--gateway", gateway_runner=fake_gateway)
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(len(calls), 1)
        payload = json.loads(stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["findings"]), 1)
        finding = payload["findings"][0]
        self.assertEqual(finding["check"], "rated_model_not_in_catalog")
        self.assertEqual(finding["severity"], "warn")
        self.assertIn("claude", finding["detail"])
        self.assertIn("claude-sonnet-4-6", finding["detail"])
        self.assertIn("gw/anthropic/claude-sonnet-4-6", finding["detail"])

    def test_gateway_runner_failure_emits_warn_never_exception(self) -> None:
        self._write_clean_base(with_gateway=True)
        seen_timeouts = []

        def timeout_runner(argv, timeout=None, env=None):
            seen_timeouts.append(timeout)
            raise subprocess.TimeoutExpired(argv, timeout or 1.0)

        def os_error_runner(argv, timeout=None, env=None):
            raise OSError("missing binary")

        def runtime_error_runner(argv, timeout=None, env=None):
            raise RuntimeError("unexpected runner crash")

        def nonzero_runner(argv, timeout=None, env=None):
            return 1, ""

        def garbage_runner(argv, timeout=None, env=None):
            return 0, "not a valid gateway catalog line\n"

        for label, bad_runner in (
            ("timeout", timeout_runner),
            ("oserror", os_error_runner),
            ("runtime_error", runtime_error_runner),
            ("nonzero", nonzero_runner),
            ("unparsable", garbage_runner),
        ):
            with self.subTest(case=label):
                code, stdout, stderr = self._invoke("--gateway", gateway_runner=bad_runner)
                self.assertEqual(code, 0)
                self.assertEqual(stderr, "")
                payload = json.loads(stdout)
                self.assertTrue(payload["ok"])
                self.assertEqual(len(payload["findings"]), 1)
                self.assertEqual(payload["findings"][0]["check"], "gateway_catalog_unavailable")
                self.assertEqual(payload["findings"][0]["severity"], "warn")
                self.assertNotIn("/opt/workro-example/bin/gw", stdout)

        # Verify custom gateway_timeout is forwarded to runner.
        custom = doctor.run_doctor(
            config_dir=self.cfg_dir,
            check_gateway=True,
            gateway_runner=timeout_runner,
            gateway_timeout=2.5,
        )
        self.assertEqual(seen_timeouts[-1], 2.5)
        self.assertTrue(custom["ok"])
        self.assertEqual(custom["findings"][0]["check"], "gateway_catalog_unavailable")

    def test_unreadable_required_config_exit_2_without_traceback(self) -> None:
        self._write_clean_base()

        # Missing required file
        (self.cfg_dir / "limits.json").unlink()
        code, stdout, stderr = self._invoke()
        self.assertEqual(code, 2)
        self.assertIn("limits.json", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertNotIn("Traceback", stdout)

        # Invalid JSON in required file
        (self.cfg_dir / "limits.json").write_text("{broken json", encoding="utf-8")
        code, stdout, stderr = self._invoke()
        self.assertEqual(code, 2)
        self.assertIn("limits.json", stderr)
        self.assertNotIn("Traceback", stderr)

        # Non-object JSON in routing.json
        self._write_clean_base()
        (self.cfg_dir / "routing.json").write_text("[]", encoding="utf-8")
        code, stdout, stderr = self._invoke()
        self.assertEqual(code, 2)
        self.assertIn("routing.json", stderr)
        self.assertNotIn("Traceback", stderr)

        # Symlinked lanes.json rejected
        self._write_clean_base()
        real_lanes = self.cfg_dir / "real-lanes.json"
        shutil.move(str(self.cfg_dir / "lanes.json"), str(real_lanes))
        (self.cfg_dir / "lanes.json").symlink_to(real_lanes)
        code, stdout, stderr = self._invoke()
        self.assertEqual(code, 2)
        self.assertIn("lanes.json", stderr)
        self.assertNotIn("Traceback", stderr)

        # Invalid lanes schema
        (self.cfg_dir / "lanes.json").unlink()
        self._write_json("lanes.json", {"lanes": "not-a-list"})
        code, stdout, stderr = self._invoke()
        self.assertEqual(code, 2)
        self.assertIn("lanes.json", stderr)
        self.assertNotIn("Traceback", stderr)

    def test_deterministic_ordering_and_no_secret_values_printed(self) -> None:
        sentinel_secret = "tok-sentinel-not-printed"
        routing = _clean_routing()
        routing["agent_placement_bans"] = [
            {"agent": "agy", "placement": "remote-a", "source": sentinel_secret},
        ]
        bad_limits = _clean_limits()
        bad_limits["plane_caps"]["value"]["local"] = 9
        bad_limits["plane_caps"]["source"] = sentinel_secret

        lanes_a = {
            "lanes": [
                _lane("agy-remote", "agy", "remote-a", status="live"),
                _lane("codex-remote", "codex", "remote-a", status="live"),
            ]
        }
        lanes_b = {"lanes": list(reversed(lanes_a["lanes"]))}

        self._write_json("routing.json", routing)
        self._write_json("limits.json", bad_limits)
        self._write_json("lanes.json", lanes_a)
        code_a, out_a, err_a = self._invoke()

        self._write_json("lanes.json", lanes_b)
        code_b, out_b, err_b = self._invoke()

        self.assertEqual(code_a, 1)
        self.assertEqual(code_b, 1)
        self.assertEqual(err_a, "")
        self.assertEqual(err_b, "")
        self.assertEqual(out_a, out_b)
        self.assertNotIn(sentinel_secret, out_a)

        payload = json.loads(out_a)
        severities = [f["severity"] for f in payload["findings"]]
        self.assertEqual(severities, sorted(severities, key=lambda s: 0 if s == "error" else 1))
        checks = [f["check"] for f in payload["findings"]]
        self.assertEqual(
            checks,
            [
                "placement_without_legal_agent",
                "plane_caps_invalid",
                "live_lane_banned",
                "live_lane_banned",
            ],
        )

    def test_repo_example_config_clean_without_gateway(self) -> None:
        for name in ("routing.json", "lanes.json", "limits.json"):
            shutil.copy2(REPO_ROOT / "config" / name, self.cfg_dir / name)

        code, stdout, stderr = self._invoke()
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(json.loads(stdout), {"ok": True, "findings": []})

    def test_gateway_missing_config_and_corrupt_keyallow_map_warn_only(self) -> None:
        self._write_clean_base(with_gateway=False)
        calls = []

        def fake_gateway(argv, timeout=None, env=None):
            calls.append(list(argv))
            return 0, "  Group Alpha   group/alpha   smart   gw/codex/gpt-5.4\n"

        # Missing config.json => warn without invoking runner.
        code, stdout, stderr = self._invoke("--gateway", gateway_runner=fake_gateway)
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(calls, [])
        payload = json.loads(stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["findings"]), 1)
        self.assertEqual(payload["findings"][0]["check"], "gateway_catalog_unavailable")
        self.assertEqual(payload["findings"][0]["severity"], "warn")

        # Corrupt keyallow-map.json => warn not exception.
        self._write_json("config.json", _clean_gateway_config())
        (self.cfg_dir / "keyallow-map.json").write_text("{corrupt", encoding="utf-8")
        code2, stdout2, stderr2 = self._invoke("--gateway", gateway_runner=fake_gateway)
        self.assertEqual(code2, 0)
        self.assertEqual(stderr2, "")
        payload2 = json.loads(stdout2)
        self.assertTrue(payload2["ok"])
        self.assertEqual(len(payload2["findings"]), 1)
        self.assertEqual(payload2["findings"][0]["check"], "gateway_catalog_unavailable")
        self.assertEqual(payload2["findings"][0]["severity"], "warn")

    def test_cli_subprocess_exit_codes_0_1_2(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        env["WORKRO_STATE_DIR"] = str(self.unused_state_dir)

        # Exit 0: clean config
        self._write_clean_base()
        proc0 = subprocess.run(
            ["python3", "-m", "workro", "doctor"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(proc0.returncode, 0)
        self.assertEqual(proc0.stderr, "")
        self.assertEqual(json.loads(proc0.stdout), {"ok": True, "findings": []})

        # Exit 1: error finding
        bad_limits = _clean_limits()
        bad_limits["plane_caps"]["value"]["local"] = 5
        self._write_json("limits.json", bad_limits)
        proc1 = subprocess.run(
            ["python3", "-m", "workro", "doctor"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(proc1.returncode, 1)
        self.assertEqual(proc1.stderr, "")
        payload1 = json.loads(proc1.stdout)
        self.assertFalse(payload1["ok"])
        self.assertEqual(payload1["findings"][0]["check"], "plane_caps_invalid")

        # Exit 2: unreadable required config
        (self.cfg_dir / "routing.json").unlink()
        proc2 = subprocess.run(
            ["python3", "-m", "workro", "doctor"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(proc2.returncode, 2)
        self.assertIn("routing.json", proc2.stderr)
        self.assertNotIn("Traceback", proc2.stderr)
        self.assertNotIn("Traceback", proc2.stdout)
        self.assertFalse(self.unused_state_dir.exists())

    def test_capacity_source_missing_warns_without_failing_doctor(self) -> None:
        self._write_clean_base()
        missing_path = self.cap_dir / "missing-cap-sentinel.sh"
        cases = (
            ("unset", None),
            ("empty", ""),
            ("whitespace", "   "),
            ("missing_file", str(missing_path)),
            ("directory", str(self.cap_dir)),
        )
        for label, value in cases:
            with self.subTest(case=label):
                if value is None:
                    os.environ.pop("WORKRO_CAPACITY_SCRIPT", None)
                else:
                    os.environ["WORKRO_CAPACITY_SCRIPT"] = value
                code, stdout, stderr = self._invoke()
                self.assertEqual(code, 0)
                self.assertEqual(stderr, "")
                payload = json.loads(stdout)
                self.assertTrue(payload["ok"])
                self.assertEqual(len(payload["findings"]), 1)
                finding = payload["findings"][0]
                self.assertEqual(finding["check"], "capacity_source_missing")
                self.assertEqual(finding["severity"], "warn")
                self.assertIn("WORKRO_CAPACITY_SCRIPT", finding["detail"])
                self.assertNotIn("missing-cap-sentinel.sh", stdout)
                self.assertNotIn(str(self.cap_dir), stdout)
                self.assertFalse(self.unused_state_dir.exists())

    def test_capacity_source_not_executable_warns_without_failing_doctor(self) -> None:
        self._write_clean_base()
        nonexec = self.cap_dir / "nonexec-cap-sentinel.sh"
        nonexec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        nonexec.chmod(0o644)
        os.environ["WORKRO_CAPACITY_SCRIPT"] = str(nonexec)

        code, stdout, stderr = self._invoke()
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["findings"]), 1)
        finding = payload["findings"][0]
        self.assertEqual(finding["check"], "capacity_source_not_executable")
        self.assertEqual(finding["severity"], "warn")
        self.assertIn("WORKRO_CAPACITY_SCRIPT", finding["detail"])
        self.assertNotIn("nonexec-cap-sentinel.sh", stdout)
        self.assertNotIn(str(self.cap_dir), stdout)

        nonexec.chmod(0o755)
        code_ok, stdout_ok, stderr_ok = self._invoke()
        self.assertEqual(code_ok, 0)
        self.assertEqual(stderr_ok, "")
        self.assertEqual(json.loads(stdout_ok), {"ok": True, "findings": []})

    def test_capacity_source_check_honors_explicit_env_and_never_executes_script(self) -> None:
        self._write_clean_base()
        marker = self.cap_dir / "ran.marker"
        sentinel_script = self.cap_dir / "must-not-run.sh"
        sentinel_script.write_text(
            f"#!/bin/sh\ntouch '{marker}'\nexit 99\n",
            encoding="utf-8",
        )
        sentinel_script.chmod(0o755)

        ok_res = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env={"WORKRO_CAPACITY_SCRIPT": str(sentinel_script)},
        )
        self.assertEqual(ok_res, {"ok": True, "findings": []})
        self.assertFalse(marker.exists(), "doctor must stay read-only and never execute capacity script")

        # Explicit empty env must not inherit valid os.environ["WORKRO_CAPACITY_SCRIPT"].
        empty_env_res = doctor.run_doctor(config_dir=self.cfg_dir, env={})
        self.assertTrue(empty_env_res["ok"])
        self.assertEqual(len(empty_env_res["findings"]), 1)
        self.assertEqual(empty_env_res["findings"][0]["check"], "capacity_source_missing")
        self.assertEqual(empty_env_res["findings"][0]["severity"], "warn")

        # Explicit valid/non-executable env works even when process env unsets WORKRO_CAPACITY_SCRIPT.
        os.environ.pop("WORKRO_CAPACITY_SCRIPT", None)
        valid_env_res = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env={"WORKRO_CAPACITY_SCRIPT": str(self.capacity_script)},
        )
        self.assertEqual(valid_env_res, {"ok": True, "findings": []})

        nonexec = self.cap_dir / "nonexec-explicit.sh"
        nonexec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        nonexec.chmod(0o644)
        nonexec_env_res = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env={"WORKRO_CAPACITY_SCRIPT": str(nonexec)},
        )
        self.assertTrue(nonexec_env_res["ok"])
        self.assertEqual(len(nonexec_env_res["findings"]), 1)
        self.assertEqual(nonexec_env_res["findings"][0]["check"], "capacity_source_not_executable")
        self.assertEqual(nonexec_env_res["findings"][0]["severity"], "warn")

    def test_capacity_source_warn_sorts_after_error_and_preserves_exit_1(self) -> None:
        self._write_clean_base()
        bad_limits = _clean_limits()
        bad_limits["plane_caps"]["value"]["local"] = 5
        self._write_json("limits.json", bad_limits)
        os.environ.pop("WORKRO_CAPACITY_SCRIPT", None)

        code, stdout, stderr = self._invoke()
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(
            [(f["check"], f["severity"]) for f in payload["findings"]],
            [
                ("plane_caps_invalid", "error"),
                ("capacity_source_missing", "warn"),
            ],
        )


    def test_gateway_config_is_capacity_source_without_executing(self) -> None:
        self._write_clean_base(with_gateway=True)
        os.environ.pop("WORKRO_CAPACITY_SCRIPT", None)
        with patch("workro.gateway_snapshot.subprocess.Popen", side_effect=AssertionError("no exec")):
            code, stdout, stderr = self._invoke()
        self.assertEqual((code, stderr, json.loads(stdout)), (0, "", {"ok": True, "findings": []}))
        nonexec = self.cap_dir / "nonexec-with-gateway.sh"
        nonexec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        nonexec.chmod(0o644)
        os.environ["WORKRO_CAPACITY_SCRIPT"] = str(nonexec)
        code2, stdout2, stderr2 = self._invoke()
        finding = json.loads(stdout2)["findings"][0]
        self.assertEqual(
            (code2, stderr2, finding["check"], finding["severity"]),
            (0, "", "capacity_source_not_executable", "warn"),
        )


if __name__ == "__main__":
    unittest.main()
