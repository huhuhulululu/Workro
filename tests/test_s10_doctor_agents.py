"""Doctor checks that local seat agent commands exist on PATH or as executables."""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from tests._helpers_doctor import (
    DoctorTestBase,
    _clean_limits,
    _clean_routing,
    _lane,
    _live_local_lanes,
)
from workro import doctor


def _finding(agent: str, command: str) -> dict:
    if agent == "orca":
        detail = f"orca missing {command}"
    else:
        detail = f"agent {agent} missing {command}"
    return {"check": "agent_command_missing", "severity": "error", "detail": detail}


class DoctorAgentCommandsTest(DoctorTestBase):
    def _minimal_local_exec(self) -> None:
        self._write_json("local-exec.json", {})

    def _live_grok_local_lane(self, *, status: str = "live", extra_lane: dict | None = None) -> None:
        lanes = {"lanes": [_lane("grok-local", "grok", "local", status=status)]}
        if extra_lane is not None:
            lanes["lanes"].append(extra_lane)
        self._write_json("routing.json", _clean_routing())
        self._write_json("lanes.json", lanes)
        self._write_json("limits.json", _clean_limits())

    def _all_live_local_lanes(self) -> None:
        lanes = _live_local_lanes()
        lanes["lanes"].extend(_lane(f"{agent}-local", agent, "local") for agent in ("grok", "cursor", "agy"))
        self._write_json("routing.json", _clean_routing())
        self._write_json("lanes.json", lanes)
        self._write_json("limits.json", _clean_limits())

    def test_all_seat_commands_present_no_finding(self) -> None:
        self._install_commands("codex", "claude", "grok", "cursor-agent", "agy", "orca")
        self._all_live_local_lanes()
        self._minimal_local_exec()

        with patch("subprocess.Popen", side_effect=AssertionError("doctor started a command")):
            payload = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["findings"], [])

    def test_cli_names_missing_commands_even_when_orca_agent_alias_exists(self) -> None:
        self._install_commands("grok", "cursor-agent", "antigravity", "orca")
        self._all_live_local_lanes()
        self._write_json("local-exec.json", {"agents": {"agy": "antigravity"}})
        code, stdout, stderr = self._invoke()
        self.assertEqual((code, stderr), (1, ""))
        self.assertEqual(json.loads(stdout), {
            "ok": False, "findings": [_finding(agent, agent) for agent in ("agy", "claude", "codex")],
        })

    def test_grok_broken_symlink_directory_not_executable(self) -> None:
        self._live_grok_local_lane()
        self._minimal_local_exec()
        bindir = self._install_commands("orca")
        grok = bindir / "grok"
        grok.symlink_to(bindir / "missing-target")
        payload_link = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(payload_link["ok"])
        self.assertEqual(payload_link["findings"], [_finding("grok", "grok")])

        grok.unlink()
        grok.mkdir()
        os.chmod(grok, 0o755)
        payload_dir = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(payload_dir["ok"])
        self.assertEqual(payload_dir["findings"], [_finding("grok", "grok")])

        grok.rmdir()
        grok.write_text("#!/bin/sh\n", encoding="utf-8")
        grok.chmod(0o644)
        payload_mode = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(payload_mode["ok"])
        self.assertEqual(payload_mode["findings"], [_finding("grok", "grok")])

    def test_duplicate_live_lanes_one_finding(self) -> None:
        self._install_commands("orca")
        self._live_grok_local_lane(extra_lane=_lane("grok-local-b", "grok", "local", status="live"))
        self._minimal_local_exec()

        payload = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["findings"], [_finding("grok", "grok")])

    def test_non_live_and_non_local_skipped(self) -> None:
        self._install_commands()
        lanes = {
            "lanes": [
                _lane("grok-local", "grok", "local", status="stopped"),
                _lane("grok-cloud", "grok", "cursor_cloud", status="live"),
            ],
        }
        self._write_json("routing.json", _clean_routing())
        self._write_json("lanes.json", lanes)
        self._write_json("limits.json", _clean_limits())
        self._minimal_local_exec()
        self.assertEqual(doctor.run_doctor(config_dir=self.cfg_dir)["findings"], [])

    def test_unlisted_agent_is_not_checked_but_its_seat_needs_orca(self) -> None:
        self._install_commands()
        self._live_grok_local_lane(status="stopped", extra_lane=_lane("other-local", "other", "local"))
        self._minimal_local_exec()
        findings = doctor.run_doctor(config_dir=self.cfg_dir)["findings"]
        self.assertEqual([f for f in findings if f["check"] == "agent_command_missing"], [_finding("orca", "orca")])

    def test_cursor_requires_cursor_agent_not_cursor_binary(self) -> None:
        self._install_commands("orca", "cursor")
        lanes = {
            "lanes": [_lane("cursor-local", "cursor", "local", status="live")],
        }
        self._write_json("routing.json", _clean_routing())
        self._write_json("lanes.json", lanes)
        self._write_json("limits.json", _clean_limits())
        self._minimal_local_exec()

        payload = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["findings"], [_finding("cursor", "cursor-agent")])

    def test_orca_cmd_absolute_missing_no_path_leak(self) -> None:
        self._install_commands("codex")
        self._write_json("routing.json", _clean_routing())
        self._write_json(
            "lanes.json",
            {"lanes": [_lane("codex-local", "codex", "local", status="live")]},
        )
        self._write_json("limits.json", _clean_limits())
        missing = self.cap_dir / "vendor" / "bin" / "gone-orca"
        self._write_json(
            "local-exec.json",
            {"entries": {"orca_cmd": str(missing)}},
        )

        payload = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(payload["ok"])
        findings = [f for f in payload["findings"] if f["check"] == "agent_command_missing"]
        self.assertEqual(findings, [_finding("orca", "gone-orca")])
        blob = json.dumps(payload)
        self.assertNotIn(str(missing.parent), blob)
        self.assertNotIn("PATH", blob)

    def _orca_findings(self, local_exec, **env: str) -> list:
        """Findings for one live local grok lane whose own command is good."""
        bindir = self._install_commands("grok")
        self._live_grok_local_lane()
        self._write_json("local-exec.json", local_exec)
        env = {"PATH": str(bindir), "WORKRO_CAPACITY_SCRIPT": str(self.capacity_script), **env}
        return doctor.run_doctor(config_dir=self.cfg_dir, env=env)["findings"]

    def test_orca_cmd_absent_or_null_falls_back_to_environment_then_orca(self) -> None:
        for local_exec in ({}, {"entries": {}}, {"entries": {"orca_cmd": None}}):
            with self.subTest(local_exec=local_exec):
                self.assertEqual(self._orca_findings(local_exec), [_finding("orca", "orca")])
                self.assertEqual(
                    self._orca_findings(local_exec, ORCA_CLI_COMMAND="/gone/env-orca"),
                    [_finding("orca", "env-orca")],
                )
                self.assertEqual(self._orca_findings(local_exec, ORCA_CLI_COMMAND="grok"), [])

    def test_orca_cmd_with_folder_is_named_without_it(self) -> None:
        for command in ("secretdir/orca", "/secretdir/orca", "/secretdir/orca/"):
            with self.subTest(command=command):
                self.assertEqual(
                    self._orca_findings({"entries": {"orca_cmd": command}}), [_finding("orca", "orca")])

    def test_absolute_orca_cmd_follows_link_to_executable(self) -> None:
        bindir = self._install_commands("grok")
        link = self.cap_dir / "linked-orca"
        link.symlink_to(bindir / "grok")
        self.assertEqual(self._orca_findings({"entries": {"orca_cmd": str(link)}}), [])

    def test_env_path_is_used_instead_of_process_path(self) -> None:
        self._install_commands("grok", "orca")
        self._live_grok_local_lane()
        self._minimal_local_exec()
        empty = self.cap_dir / "empty"
        empty.mkdir()
        payload = doctor.run_doctor(config_dir=self.cfg_dir, env=self._plug_env(PATH=str(empty)))
        self.assertEqual(payload["findings"], [_finding("grok", "grok"), _finding("orca", "orca")])

    def test_explicit_env_without_path_cannot_use_process_commands(self) -> None:
        self._install_commands("grok", "custom-orca")
        self._live_grok_local_lane()
        self._minimal_local_exec()
        env = self._plug_env(ORCA_CLI_COMMAND="custom-orca")
        payload = doctor.run_doctor(config_dir=self.cfg_dir, env=env)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["findings"], [_finding("grok", "grok"), _finding("orca", "custom-orca")])

    def test_executable_fifo_does_not_hide_later_regular_command(self) -> None:
        bindir = self._install_commands("grok", "orca")
        self._live_grok_local_lane()
        self._minimal_local_exec()
        first = self.cap_dir / "first"
        first.mkdir()
        os.mkfifo(first / "grok")
        (first / "grok").chmod(0o755)
        env = self._plug_env(PATH=os.pathsep.join((str(first), str(bindir))))
        self.assertEqual(doctor.run_doctor(config_dir=self.cfg_dir, env=env), {"ok": True, "findings": []})
        (bindir / "grok").unlink()
        payload = doctor.run_doctor(config_dir=self.cfg_dir, env=env)
        self.assertEqual(payload, {"ok": False, "findings": [_finding("grok", "grok")]})

    def test_unpaired_surrogates_in_local_exec_preserve_cli_report(self) -> None:
        self._install_commands("grok", "orca")
        bad_repo = {
            "repos": {"example/project": "/projects/\ud800"},
            "push_credential": {"host": "example.invalid", "helper": "/bin/helper"},
        }
        bad_command = {"entries": {"orca_cmd": "or\ud800"}}
        for status, doc in (("stopped", bad_repo), ("live", bad_repo), ("live", bad_command)):
            with self.subTest(status=status, doc=doc):
                self._live_grok_local_lane(status=status)
                self._write_json("local-exec.json", doc)
                code, stdout, stderr = self._invoke()
                self.assertEqual((code, stderr), (0, ""))
                self.assertEqual(json.loads(stdout), {"ok": True, "findings": []})

    def test_unreadable_or_malformed_local_exec_gives_no_finding(self) -> None:
        self._install_commands()
        self._live_grok_local_lane()
        for text in ("{", "[]", '{"repos": []}', '{"entries": []}', '{"entries": {"orca_cmd": 7}}'):
            with self.subTest(text=text):
                (self.cfg_dir / "local-exec.json").write_text(text, encoding="utf-8")
                checks = [f["check"] for f in doctor.run_doctor(config_dir=self.cfg_dir)["findings"]]
                self.assertNotIn("agent_command_missing", checks)

    def test_no_local_exec_skips_command_checks(self) -> None:
        self._install_commands()
        self._write_json("routing.json", _clean_routing())
        self._write_json("lanes.json", _live_local_lanes())
        self._write_json("limits.json", _clean_limits())
        payload = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["findings"], [])


if __name__ == "__main__":
    unittest.main()
