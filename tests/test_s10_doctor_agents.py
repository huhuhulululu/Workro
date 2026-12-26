"""Doctor checks that local seat agent commands exist on PATH or as executables."""

from __future__ import annotations

import json
import os
import unittest

from tests.test_doctor import (
    DoctorTest,
    _clean_limits,
    _clean_lanes,
    _clean_routing,
    _lane,
)
from workro import doctor


def _finding(agent: str, command: str) -> dict:
    if agent == "orca":
        detail = f"orca missing {command}"
    else:
        detail = f"agent {agent} missing {command}"
    return {"check": "agent_command_missing", "severity": "error", "detail": detail}


class DoctorAgentCommandsTest(DoctorTest):
    def _minimal_local_exec(self) -> None:
        self._write_json("local-exec.json", {"repos": {}})

    def _live_grok_local_lane(self, *, status: str = "live", extra_lane: dict | None = None) -> None:
        lanes = {"lanes": [_lane("grok-local", "grok", "local", status=status)]}
        if extra_lane is not None:
            lanes["lanes"].append(extra_lane)
        self._write_json("routing.json", _clean_routing())
        self._write_json("lanes.json", lanes)
        self._write_json("limits.json", _clean_limits())

    def test_all_seat_commands_present_no_finding(self) -> None:
        self._install_commands("codex", "claude", "grok", "cursor-agent", "agy", "orca")
        self._write_json("routing.json", _clean_routing())
        self._write_json("lanes.json", _clean_lanes())
        self._write_json("limits.json", _clean_limits())
        self._minimal_local_exec()

        payload = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["findings"], [])

    def test_grok_broken_symlink_directory_not_executable(self) -> None:
        self._live_grok_local_lane()
        self._minimal_local_exec()
        bindir = self._install_commands("orca")
        grok = bindir / "grok"
        grok.symlink_to(bindir / "missing-target")
        self.assertFalse(doctor.run_doctor(config_dir=self.cfg_dir)["ok"])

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
        self._install_commands("orca")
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
            {"repos": {}, "entries": {"orca_cmd": str(missing)}},
        )

        payload = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(payload["ok"])
        findings = [f for f in payload["findings"] if f["check"] == "agent_command_missing"]
        self.assertEqual(findings, [_finding("orca", "gone-orca")])
        blob = json.dumps(payload)
        self.assertNotIn(str(missing.parent), blob)
        self.assertNotIn("PATH", blob)

    def test_no_local_exec_skips_command_checks(self) -> None:
        self._write_json("routing.json", _clean_routing())
        self._write_json("lanes.json", _clean_lanes())
        self._write_json("limits.json", _clean_limits())
        payload = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["findings"], [])


if __name__ == "__main__":
    unittest.main()