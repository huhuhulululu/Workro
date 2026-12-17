"""Unit tests for `workro.lane_probe`, `workro probe`, and `workro doctor --probe`."""

from __future__ import annotations

import builtins
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from tests import config_test_dir
from workro import cli, doctor, lane_probe, route, schema

FIXED_NOW = datetime(2026, 12, 16, 8, 30, 0, tzinfo=timezone.utc)
FIXED_ISO = "2026-12-16T08:30:00Z"


def _lane(
    lane_id: str,
    agent: str,
    placement: str = "local",
    *,
    status: str = "entry_present_unprobed",
    entry: str | None = "orca orchestration worker-start",
    key: str = "gateway",
    submit_point: str | None = "dispatch accepted",
    reject_codes: list | None = None,
    probe: str | None = "entry connectivity",
    timeout_s: float | None = None,
) -> dict:
    row: dict = {
        "id": lane_id,
        "agent": agent,
        "account_lane": agent,
        "placement": placement,
        "priority": 1,
        "key": key,
        "status": status,
        "entry": entry,
        "submit_point": submit_point,
        "reject_codes": [17, "REJECTED_PREFLIGHT"] if reject_codes is None and status != "forbidden" else reject_codes,
        "probe": probe,
    }
    if timeout_s is not None:
        row["timeout_s"] = timeout_s
    return row


def _lanes_doc(lanes: list[dict]) -> dict:
    return {
        "stages": [
            {"name": "build", "placement_constraint": "any"},
            {"name": "review", "placement_constraint": "any"},
        ],
        "lanes": lanes,
    }


def _routing_doc() -> dict:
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
        ],
    }


def _limits_doc() -> dict:
    return {
        "freshness_s": {"value": 600, "source": "default-unsourced"},
        "local_workers": {"value": [2, 3], "source": "default-unsourced"},
        "plane_caps": {
            "value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3},
            "source": "default-unsourced",
        },
        "external_procs": {"value": 12, "source": "default-unsourced"},
    }


class LaneProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = config_test_dir()
        self.root_dir = Path(os.path.realpath(self._tmp.name))
        self.cfg_dir = self.root_dir / "config"
        self.cfg_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir = self.root_dir / "state"
        self.home_dir = self.root_dir / "home"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.cap_script = self.root_dir / "capacity.sh"
        self.cap_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.cap_script.chmod(0o755)
        self._env_patch = patch.dict(
            os.environ,
            {
                "HOME": str(self.home_dir),
                "WORKRO_CONFIG_DIR": str(self.cfg_dir),
                "WORKRO_STATE_DIR": str(self.state_dir),
                "WORKRO_CAPACITY_SCRIPT": str(self.cap_script),
                "TMPDIR": str(self.root_dir),
            },
        )
        self._env_patch.start()
        os.environ.pop("CODEX_HOME", None)
        # Gateway-keyed codex lanes are preflighted against Codex's default
        # config.toml; give the isolated HOME a synthetic magpie-connected one.
        codex_dir = self.home_dir / ".codex"
        codex_dir.mkdir(parents=True, exist_ok=True)
        (codex_dir / "config.toml").write_text('model_provider = "magpie"\n', encoding="utf-8")

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _write_json(self, name: str, payload: dict) -> Path:
        path = self.cfg_dir / name
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return path

    def _read_lanes(self) -> dict:
        return json.loads((self.cfg_dir / "lanes.json").read_text(encoding="utf-8"))

    def _invoke_cli(self, *args: str, runner=None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args), runner=runner)
        return code, out.getvalue(), err.getvalue()

    def _assert_valid_lanes_schema(self, doc: dict) -> None:
        self.assertTrue(schema.validate(doc, schema.LANES))
        self.assertTrue(route._valid_lanes_config(doc))

    def test_auth_401_and_403_quarantine_to_stopped(self) -> None:
        self._write_json(
            "lanes.json",
            _lanes_doc([
                _lane("codex-local", "codex", status="live", entry="/opt/fake/codex"),
                _lane("claude-local", "claude", status="live", entry="/opt/fake/claude"),
            ]),
        )

        def fake_runner(argv, timeout=None, env=None):
            self.assertLessEqual(timeout, lane_probe.MAX_PROBE_TIMEOUT_S)
            if "codex" in argv[0]:
                return 1, "", "HTTP 401 Unauthorized: token rejected"
            return 1, "", "HTTP 403 Forbidden: access denied"

        code, stdout, stderr = self._invoke_cli("probe", "--apply", "--json", runner=fake_runner)
        self.assertEqual(code, 1, stderr)
        payload = json.loads(stdout)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["applied"])
        self.assertEqual(payload["changed"], 2)
        self.assertIsNotNone(payload["backup_path"])

        by_id = {row["lane_id"]: row for row in payload["results"]}
        self.assertEqual(by_id["codex-local"]["status"], "stopped")
        self.assertEqual(by_id["codex-local"]["probe_reason"], "auth_failed_401")
        self.assertTrue(by_id["codex-local"]["probed_at"].endswith("Z"))
        self.assertEqual(by_id["claude-local"]["status"], "stopped")
        self.assertEqual(by_id["claude-local"]["probe_reason"], "auth_failed_403")
        self.assertTrue(by_id["claude-local"]["probed_at"].endswith("Z"))
        # Raw stderr must never leak into structured probe_reason.
        self.assertNotIn("token rejected", stdout)

        written = self._read_lanes()
        self._assert_valid_lanes_schema(written)
        written_by_id = {row["id"]: row for row in written["lanes"]}
        self.assertEqual(written_by_id["codex-local"]["status"], "stopped")
        self.assertEqual(written_by_id["claude-local"]["status"], "stopped")

    def test_missing_key_quarantines_to_stopped_without_invoking_runner(self) -> None:
        missing_direct = self.root_dir / "keys" / "does-not-exist.key"
        missing_mapped = self.root_dir / "keys" / "missing-mapped.key"
        self._write_json(
            "config.json",
            {"key_paths": {"claude-local": str(missing_mapped)}},
        )
        self._write_json(
            "lanes.json",
            _lanes_doc([
                _lane("codex-local", "codex", status="live", entry="/opt/fake/codex", key=str(missing_direct)),
                _lane("claude-local", "claude", status="live", entry="/opt/fake/claude", key="direct"),
            ]),
        )

        called: list[list[str]] = []

        def fail_if_called(argv, timeout=None, env=None):
            called.append(list(argv))
            return 0, "OK\n", ""

        report = lane_probe.probe_lanes(
            config_dir=self.cfg_dir,
            apply=True,
            runner=fail_if_called,
            now_fn=lambda: FIXED_NOW,
        )
        self.assertEqual(called, [])
        self.assertFalse(report["ok"])
        by_id = {row["lane_id"]: row for row in report["results"]}
        for lid in ("codex-local", "claude-local"):
            self.assertEqual(by_id[lid]["status"], "stopped")
            self.assertEqual(by_id[lid]["probe_reason"], "missing_key")
            self.assertEqual(by_id[lid]["probed_at"], FIXED_ISO)

        written = self._read_lanes()
        self._assert_valid_lanes_schema(written)
        self.assertTrue(all(row["status"] == "stopped" for row in written["lanes"]))

    def test_ok_promotes_unprobed_to_live_and_reuses_existing_probe_commands(self) -> None:
        self._write_json(
            "lanes.json",
            _lanes_doc([
                _lane("grok-local", "grok", placement="local", status="entry_present_unprobed",
                      entry="orca orchestration worker-start"),
                _lane("agy-cloud", "agy", placement="agy_cloud", status="entry_present_unprobed",
                      entry="scripts/cloud/agy-dispatch.sh"),
                _lane("codex-cli", "codex", placement="local", status="entry_present_unprobed",
                      entry="/opt/fake/codex"),
                _lane("claude-cli", "claude", placement="local", status="entry_present_unprobed",
                      entry="/opt/fake/claude"),
                _lane("gemini-app", "agy", placement="local", status="forbidden",
                      entry=None, key="none", submit_point=None, reject_codes=None, probe=None),
            ]),
        )

        seen: list[list[str]] = []

        def fake_runner(argv, timeout=None, env=None):
            seen.append(list(argv))
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, lane_probe.MAX_PROBE_TIMEOUT_S)
            return 0, "OK\n", ""

        code, stdout, stderr = self._invoke_cli("probe", "--apply", "--json", runner=fake_runner)
        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["applied"])
        self.assertEqual(payload["changed"], 4)

        # Verify each probe reused the expected entry command.
        self.assertEqual(len(seen), 4)
        self.assertTrue(seen[0][0].endswith("scripts/probe-local.sh"))
        self.assertEqual(seen[0][1], "--output")
        self.assertNotIn("docs/probes", seen[0][2])
        self.assertTrue(seen[1][0].endswith("agy-dispatch.sh"))
        self.assertEqual(seen[1][1:], ["quota"])
        self.assertEqual(seen[2], ["/opt/fake/codex", "exec", lane_probe.PROBE_PROMPT])
        self.assertEqual(seen[3], ["/opt/fake/claude", "-p", lane_probe.PROBE_PROMPT])

        by_id = {row["lane_id"]: row for row in payload["results"]}
        for lid in ("grok-local", "agy-cloud", "codex-cli", "claude-cli"):
            self.assertEqual(by_id[lid]["status"], "live")
            self.assertEqual(by_id[lid]["probe_reason"], "ok")
            self.assertTrue(by_id[lid]["ok"])
        self.assertEqual(by_id["gemini-app"]["status"], "forbidden")
        self.assertTrue(by_id["gemini-app"]["skipped"])
        self.assertFalse(by_id["gemini-app"]["changed"])

        written = self._read_lanes()
        self._assert_valid_lanes_schema(written)
        written_by_id = {row["id"]: row for row in written["lanes"]}
        for lid in ("grok-local", "agy-cloud", "codex-cli", "claude-cli"):
            self.assertEqual(written_by_id[lid]["status"], "live")
        self.assertEqual(written_by_id["gemini-app"]["status"], "forbidden")

    def test_stopped_lane_recovers_to_live_and_incomplete_stopped_stays_stopped(self) -> None:
        self._write_json(
            "lanes.json",
            _lanes_doc([
                _lane("grok-local", "grok", status="stopped", entry="/opt/fake/grok"),
                _lane(
                    "broken-stopped",
                    "claude",
                    status="stopped",
                    entry="/opt/fake/claude",
                    submit_point=None,
                    reject_codes=None,
                    probe=None,
                ),
            ]),
        )

        def ok_runner(argv, timeout=None, env=None):
            return 0, "OK\n", ""

        report = lane_probe.probe_lanes(
            config_dir=self.cfg_dir,
            apply=True,
            runner=ok_runner,
            now_fn=lambda: FIXED_NOW,
        )
        by_id = {row["lane_id"]: row for row in report["results"]}
        self.assertEqual(by_id["grok-local"]["previous_status"], "stopped")
        self.assertEqual(by_id["grok-local"]["status"], "live")
        self.assertEqual(by_id["grok-local"]["probe_reason"], "ok")
        self.assertTrue(by_id["grok-local"]["changed"])

        # Schema-incomplete stopped lane cannot legally become live -> fails closed to stopped.
        self.assertEqual(by_id["broken-stopped"]["status"], "stopped")
        self.assertEqual(by_id["broken-stopped"]["probe_reason"], "lane_schema_incomplete")
        self.assertFalse(by_id["broken-stopped"]["changed"])

        written = self._read_lanes()
        self._assert_valid_lanes_schema(written)
        written_by_id = {row["id"]: row for row in written["lanes"]}
        self.assertEqual(written_by_id["grok-local"]["status"], "live")
        self.assertEqual(written_by_id["broken-stopped"]["status"], "stopped")

    def test_timeout_fails_closed_to_stopped_and_bounds_timeout_at_30s(self) -> None:
        self._write_json(
            "lanes.json",
            _lanes_doc([
                _lane("codex-local", "codex", status="live", entry="/opt/fake/codex", timeout_s=120),
                _lane("unreachable-lane", "grok", status="live", entry="/opt/fake/missing-grok"),
            ]),
        )

        observed_timeouts: list[float] = []

        def fake_runner(argv, timeout=None, env=None):
            observed_timeouts.append(timeout)
            if "codex" in argv[0]:
                raise subprocess.TimeoutExpired(argv, timeout)
            raise FileNotFoundError(argv[0])

        report = lane_probe.probe_lanes(
            config_dir=self.cfg_dir,
            apply=True,
            runner=fake_runner,
            now_fn=lambda: FIXED_NOW,
        )
        self.assertEqual(observed_timeouts, [30.0, 30.0])
        by_id = {row["lane_id"]: row for row in report["results"]}
        self.assertEqual(by_id["codex-local"]["status"], "stopped")
        self.assertEqual(by_id["codex-local"]["probe_reason"], "probe_timeout")
        self.assertEqual(by_id["unreachable-lane"]["status"], "stopped")
        self.assertEqual(by_id["unreachable-lane"]["probe_reason"], "entry_unreachable")

        written = self._read_lanes()
        self._assert_valid_lanes_schema(written)
        self.assertTrue(all(row["status"] == "stopped" for row in written["lanes"]))

        with self.assertRaises(ValueError):
            lane_probe.probe_lanes(config_dir=self.cfg_dir, timeout_s=31.0, runner=fake_runner)
        with self.assertRaises(ValueError):
            lane_probe.probe_lanes(config_dir=self.cfg_dir, timeout_s=0.0, runner=fake_runner)

    def test_report_only_without_apply_does_not_modify_or_backup(self) -> None:
        lanes_path = self._write_json(
            "lanes.json",
            _lanes_doc([_lane("codex-local", "codex", status="live", entry="/opt/fake/codex")]),
        )
        before_bytes = lanes_path.read_bytes()

        def fail_401(argv, timeout=None, env=None):
            return 1, "", "HTTP 401 Unauthorized"

        code, stdout, stderr = self._invoke_cli("probe", runner=fail_401)
        self.assertEqual(code, 1, stderr)
        self.assertIn("report-only", stdout)
        self.assertIn("codex-local", stdout)
        self.assertIn("auth_failed_401", stdout)
        self.assertEqual(lanes_path.read_bytes(), before_bytes)
        self.assertEqual(list(self.cfg_dir.glob("lanes.json.bak.*")), [])

    def test_backup_is_written_before_any_change_to_lanes_json(self) -> None:
        lanes_path = self._write_json(
            "lanes.json",
            _lanes_doc([_lane("codex-local", "codex", status="live", entry="/opt/fake/codex")]),
        )
        original_bytes = lanes_path.read_bytes()
        observed_order: list[str] = []
        real_replace = os.replace

        def checked_replace(src, dst):
            backups = sorted(self.cfg_dir.glob("lanes.json.bak.*"))
            self.assertEqual(len(backups), 1, "backup must exist before os.replace runs")
            self.assertEqual(backups[0].read_bytes(), original_bytes)
            self.assertEqual(lanes_path.read_bytes(), original_bytes, "lanes.json must be unchanged until replace")
            observed_order.append("backup_verified_before_replace")
            return real_replace(src, dst)

        def fail_401(argv, timeout=None, env=None):
            return 1, "", "HTTP 401 Unauthorized"

        with patch("workro.lane_probe.os.replace", side_effect=checked_replace):
            report = lane_probe.probe_lanes(
                config_dir=self.cfg_dir,
                apply=True,
                runner=fail_401,
                now_fn=lambda: FIXED_NOW,
            )

        self.assertEqual(observed_order, ["backup_verified_before_replace"])
        self.assertIsNotNone(report["backup_path"])
        backup_path = Path(report["backup_path"])
        self.assertTrue(backup_path.is_file())
        self.assertEqual(backup_path.read_bytes(), original_bytes)
        updated = self._read_lanes()
        self._assert_valid_lanes_schema(updated)
        self.assertEqual(updated["lanes"][0]["status"], "stopped")

        # Negative sample: if atomic replace fails, original lanes.json remains intact and backup exists.
        before_retry = lanes_path.read_bytes()
        with patch("workro.lane_probe.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                lane_probe.probe_lanes(
                    config_dir=self.cfg_dir,
                    apply=True,
                    runner=lambda argv, timeout=None, env=None: (0, "OK\n", ""),
                    now_fn=lambda: FIXED_NOW,
                )
        self.assertEqual(lanes_path.read_bytes(), before_retry)
        self.assertEqual(len(list(self.cfg_dir.glob("lanes.json.bak.*"))), 2)
        self.assertEqual(list(self.cfg_dir.glob(".lanes.json.tmp.*")), [])

    def test_no_credential_file_is_ever_opened_or_printed(self) -> None:
        keys_dir = self.root_dir / "keys"
        keys_dir.mkdir(parents=True, exist_ok=True)
        cred_file = keys_dir / "provider.key"
        secret_sentinel = "synth-cred-never-read-value"
        cred_file.write_text(secret_sentinel + "\n", encoding="utf-8")
        cred_file.chmod(0o600)
        cred_real = os.path.realpath(str(cred_file))

        self._write_json("routing.json", _routing_doc())
        self._write_json("limits.json", _limits_doc())
        self._write_json(
            "config.json",
            {"key_paths": {"claude-local": str(cred_file)}},
        )
        self._write_json(
            "lanes.json",
            _lanes_doc([
                _lane("codex-local", "codex", status="entry_present_unprobed",
                      entry="/opt/fake/codex", key=str(cred_file)),
                _lane("claude-local", "claude", status="entry_present_unprobed",
                      entry="/opt/fake/claude", key="direct"),
            ]),
        )

        real_builtin_open = builtins.open
        real_io_open = io.open
        real_os_open = os.open

        def _forbid_cred(path_arg) -> None:
            if isinstance(path_arg, (str, bytes, os.PathLike)):
                candidate = os.fsdecode(path_arg)
                if os.path.realpath(candidate) == cred_real or os.path.basename(candidate) == cred_file.name:
                    raise AssertionError(f"credential file must never be opened: {candidate}")

        def guarded_builtin_open(file, *args, **kwargs):
            _forbid_cred(file)
            return real_builtin_open(file, *args, **kwargs)

        def guarded_io_open(file, *args, **kwargs):
            _forbid_cred(file)
            return real_io_open(file, *args, **kwargs)

        def guarded_os_open(path, *args, **kwargs):
            _forbid_cred(path)
            return real_os_open(path, *args, **kwargs)

        def ok_runner(argv, timeout=None, env=None):
            return 0, "OK\n", ""

        with patch("builtins.open", side_effect=guarded_builtin_open), \
                patch("io.open", side_effect=guarded_io_open), \
                patch("os.open", side_effect=guarded_os_open):
            code_dry, out_dry, err_dry = self._invoke_cli("probe", "--json", runner=ok_runner)
            code_apply, out_apply, err_apply = self._invoke_cli("probe", "--apply", "--json", runner=ok_runner)
            code_doc, out_doc, err_doc = self._invoke_cli("doctor", "--probe", runner=ok_runner)

        self.assertEqual((code_dry, code_apply, code_doc), (0, 0, 0), (err_dry, err_apply, err_doc))
        for blob in (out_dry, err_dry, out_apply, err_apply, out_doc, err_doc, (self.cfg_dir / "lanes.json").read_text(encoding="utf-8")):
            self.assertNotIn(secret_sentinel, blob)
        written = self._read_lanes()
        self._assert_valid_lanes_schema(written)
        self.assertTrue(all(row["status"] == "live" for row in written["lanes"]))

    def test_doctor_probe_flag_is_read_only_and_reports_findings(self) -> None:
        self._write_json("routing.json", _routing_doc())
        self._write_json("limits.json", _limits_doc())
        lanes_path = self._write_json(
            "lanes.json",
            _lanes_doc([
                _lane("codex-local", "codex", status="live", entry="/opt/fake/codex"),
                _lane("grok-local", "grok", status="stopped", entry="/opt/fake/grok"),
            ]),
        )
        before_bytes = lanes_path.read_bytes()

        calls: list[list[str]] = []

        def fake_runner(argv, timeout=None, env=None):
            calls.append(list(argv))
            if "codex" in argv[0]:
                return 1, "", "HTTP 401 Unauthorized"
            return 0, "OK\n", ""

        # Without --probe, doctor must NOT execute lane probes.
        code_no_probe, out_no_probe, err_no_probe = self._invoke_cli("doctor", runner=fake_runner)
        self.assertEqual(code_no_probe, 0, err_no_probe)
        self.assertEqual(calls, [])
        payload_no_probe = json.loads(out_no_probe)
        self.assertNotIn("probe", payload_no_probe)

        # With --probe, doctor runs probes read-only and reports error for dead live lane + warn for recovered stopped lane.
        code_probe, out_probe, err_probe = self._invoke_cli("doctor", "--probe", runner=fake_runner)
        self.assertEqual(code_probe, 1, err_probe)
        self.assertEqual(len(calls), 2)
        payload = json.loads(out_probe)
        self.assertFalse(payload["ok"])
        self.assertIn("probe", payload)
        self.assertFalse(payload["probe"]["applied"])

        findings = payload["findings"]
        failed = [f for f in findings if f["check"] == "lane_probe_failed"]
        recovered = [f for f in findings if f["check"] == "lane_probe_recovered"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["severity"], "error")
        self.assertIn("auth_failed_401", failed[0]["detail"])
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["severity"], "warn")
        self.assertIn("grok-local", recovered[0]["detail"])

        # Doctor --probe must stay strictly read-only.
        self.assertEqual(lanes_path.read_bytes(), before_bytes)
        self.assertEqual(list(self.cfg_dir.glob("lanes.json.bak.*")), [])

    def test_doctor_probe_non_live_failure_warns_only(self) -> None:
        self._write_json("routing.json", _routing_doc())
        self._write_json("limits.json", _limits_doc())
        self._write_json(
            "lanes.json",
            _lanes_doc([
                _lane("codex-local", "codex", status="entry_present_unprobed", entry="/opt/fake/codex"),
            ]),
        )

        code, out, err = self._invoke_cli(
            "doctor", "--probe",
            runner=lambda argv, timeout=None, env=None: (1, "", "HTTP 401 Unauthorized"),
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        failed = [f for f in payload["findings"] if f["check"] == "lane_probe_failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["severity"], "warn")

    def test_edge_cases_noop_apply_symlink_rejection_null_entry_and_tilde_key(self) -> None:
        # 1. ~/ key path expands against isolated HOME, never real home.
        home_key = self.home_dir / "keys" / "tilde.key"
        home_key.parent.mkdir(parents=True, exist_ok=True)
        home_key.write_text("dummy\n", encoding="utf-8")

        self._write_json(
            "lanes.json",
            _lanes_doc([
                _lane("codex-live", "codex", status="live", entry="/opt/fake/codex", key="~/keys/tilde.key"),
                _lane(
                    "stopped-null-entry",
                    "claude",
                    status="stopped",
                    entry=None,
                    submit_point=None,
                    reject_codes=None,
                    probe=None,
                ),
            ]),
        )
        lanes_path = self.cfg_dir / "lanes.json"
        before_bytes = lanes_path.read_bytes()

        def completed_proc_runner(argv, timeout=None, env=None):
            return subprocess.CompletedProcess(argv, 0, stdout="OK\n", stderr="")

        report = lane_probe.probe_lanes(
            config_dir=self.cfg_dir,
            apply=True,
            runner=completed_proc_runner,
            now_fn=lambda: FIXED_NOW,
        )
        by_id = {row["lane_id"]: row for row in report["results"]}
        self.assertEqual(by_id["codex-live"]["status"], "live")
        self.assertEqual(by_id["codex-live"]["probe_reason"], "ok")
        self.assertEqual(by_id["stopped-null-entry"]["status"], "stopped")
        self.assertEqual(by_id["stopped-null-entry"]["probe_reason"], "entry_unreachable")
        # Neither lane changed status, so lanes.json is untouched and no backup is written.
        self.assertEqual(report["changed"], 0)
        self.assertIsNone(report["backup_path"])
        self.assertEqual(lanes_path.read_bytes(), before_bytes)

        # 2. Symlinked lanes.json is rejected with exit code 2.
        target = self.root_dir / "elsewhere.json"
        target.write_bytes(before_bytes)
        lanes_path.unlink()
        lanes_path.symlink_to(target)
        code, _out, _err = self._invoke_cli("probe", "--apply", "--json", runner=completed_proc_runner)
        self.assertEqual(code, 2)
        self.assertEqual(list(self.cfg_dir.glob("lanes.json.bak.*")), [])


if __name__ == "__main__":
    unittest.main()
