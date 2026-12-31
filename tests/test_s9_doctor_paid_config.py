"""Sprint-9 doctor paid-config consistency checks (synthetic configs only)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import unittest

from tests import config_test_dir
from tests._helpers_doctor import _clean_limits, _clean_routing, _live_local_lanes, _write_commands
from workro import doctor, readings

_SECRET_ACCOUNT = "acct-synthetic-paid-zz9"


class DoctorPaidConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = config_test_dir()
        self.cfg_dir = Path(os.path.realpath(self._tmp.name))
        self._cap_tmp = config_test_dir()
        cap_root = Path(os.path.realpath(self._cap_tmp.name))
        cap = cap_root / "capacity.sh"
        cap.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        cap.chmod(0o755)
        self.bin_dir = cap_root / "agent-bins"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        _write_commands(self.bin_dir, "codex", "claude", "orca")
        base_path = os.environ.get("PATH") or os.defpath
        self.env = {
            "PATH": os.pathsep.join((str(self.bin_dir), base_path)),
            "WORKRO_CONFIG_DIR": str(self.cfg_dir),
            "WORKRO_STATE_DIR": str(self.cfg_dir / "state-must-not-exist"),
            "WORKRO_CAPACITY_SCRIPT": str(cap),
        }
        self.routing, self.lanes = _clean_routing(), _live_local_lanes()
        self.readings_map = None

    def tearDown(self) -> None:
        self._cap_tmp.cleanup()
        self._tmp.cleanup()

    def _run(self) -> dict:
        files = {"routing.json": self.routing, "lanes.json": self.lanes, "limits.json": _clean_limits()}
        if self.readings_map is not None:
            files["readings-map.json"] = self.readings_map
        for name, payload in files.items():
            (self.cfg_dir / name).write_text(json.dumps(payload), encoding="utf-8")
        return doctor.run_doctor(config_dir=self.cfg_dir, env=self.env)

    def _checks(self, result: dict) -> set:
        return {item["check"] for item in result["findings"] if item["severity"] == "error"}

    def test_all_sections_absent_stays_ok(self) -> None:
        result = self._run()
        self.assertTrue(result["ok"], result)
        self.assertEqual(self._checks(result), set())

    def test_lane_launch_model_valid_qualified_passes(self) -> None:
        self.lanes["lanes"][0]["launch_model"] = "acme-gw/codex/gpt-5.4"
        self.lanes["lanes"][1]["launch_model"] = "acme-gw/anthropic/claude-sonnet-4-6"
        self.assertTrue(self._run()["ok"])

    def test_lane_launch_model_unqualified_or_invalid_fails(self) -> None:
        for bad in ("gpt-5.4", "auto/gpt-5.4", "acme-gw/codex/auto", "acme-gw/auto/gpt-5.4",
                    "a/b/c/d", "acme-gw//gpt-5.4", "acme-gw/codex/gpt-5.4-fast", 17, None):
            with self.subTest(value=bad):
                self.lanes["lanes"][0]["launch_model"] = bad
                result = self._run()
                self.assertFalse(result["ok"])
                self.assertEqual(self._checks(result), {"lane_launch_model_invalid"})
                detail = next(f["detail"] for f in result["findings"] if f["check"] == "lane_launch_model_invalid")
                self.assertIn("codex-local", detail)
                if isinstance(bad, str):
                    self.assertNotIn(bad, detail)

    def test_paid_accounts_groups_declared_passes(self) -> None:
        self.routing["paid_accounts"] = {"openai": [_SECRET_ACCOUNT]}
        result = self._run()
        self.assertTrue(result["ok"], result)
        self.assertNotIn(_SECRET_ACCOUNT, json.dumps(result))

    def test_paid_accounts_unknown_group_fails_without_leaking_accounts(self) -> None:
        self.routing["paid_accounts"] = {"openai": ["acct-a1"], "ghost-group": [_SECRET_ACCOUNT]}
        result = self._run()
        self.assertFalse(result["ok"])
        self.assertEqual(self._checks(result), {"paid_accounts_unknown_group"})
        self.assertIn("ghost-group", json.dumps(result))
        self.assertNotIn(_SECRET_ACCOUNT, json.dumps(result))

    def test_paid_accounts_not_object_fails(self) -> None:
        self.routing["paid_accounts"] = [_SECRET_ACCOUNT]
        result = self._run()
        self.assertFalse(result["ok"])
        self.assertEqual(self._checks(result), {"paid_accounts_invalid"})
        self.assertNotIn(_SECRET_ACCOUNT, json.dumps(result))

    def test_readings_providers_matching_account_lane_passes(self) -> None:
        self.readings_map = {"providers": {
            "codex": {"family": "openai"},
            "anthropic-api": {"lane": "claude", "family": "anthropic"},
        }}
        self.assertTrue(self._run()["ok"])

    def test_readings_provider_lane_trimmed_like_readings_loader_passes(self) -> None:
        self.readings_map = {"providers": {
            "synthetic": {"lane": " codex ", "family": "openai", "paid": False},
        }}
        result = self._run()
        loaded = readings.load_readings_map(self.cfg_dir / "readings-map.json")
        self.assertTrue(loaded["valid"], loaded)
        self.assertEqual(loaded["providers"]["synthetic"]["lane"], "codex")
        self.assertTrue(result["ok"], result)
        self.assertEqual(self._checks(result), set())

    def test_padded_account_lane_declaration_does_not_count_as_declared(self) -> None:
        padded = 0
        for lane in self.lanes["lanes"]:
            if lane.get("account_lane") == "codex":
                lane["account_lane"] = " codex "
                padded += 1
        self.assertGreater(padded, 0)
        self.readings_map = {"providers": {"codex": {"family": "openai"}}}
        result = self._run()
        self.assertFalse(result["ok"], result)
        self.assertIn("readings_provider_unknown_lane", self._checks(result))
        detail = next(f["detail"] for f in result["findings"] if f["check"] == "readings_provider_unknown_lane")
        self.assertIn("codex", detail)

    def test_readings_provider_blank_lane_fails(self) -> None:
        self.readings_map = {"providers": {"stray": {"lane": "   ", "family": "openai"}}}
        result = self._run()
        self.assertFalse(result["ok"])
        self.assertEqual(self._checks(result), {"readings_provider_unknown_lane"})

    def test_readings_map_without_providers_stays_ok(self) -> None:
        self.readings_map = {"lanes": {}}
        self.assertTrue(self._run()["ok"])

    def test_readings_provider_unknown_lane_fails(self) -> None:
        self.readings_map = {"providers": {
            "codex": {"family": "openai"},
            "stray": {"lane": "nowhere-lane", "family": "openai"},
        }}
        result = self._run()
        self.assertFalse(result["ok"])
        self.assertEqual(self._checks(result), {"readings_provider_unknown_lane"})
        detail = next(f["detail"] for f in result["findings"] if f["check"] == "readings_provider_unknown_lane")
        self.assertIn("stray", detail)

    def test_readings_providers_not_object_fails(self) -> None:
        self.readings_map = {"providers": ["codex"]}
        result = self._run()
        self.assertFalse(result["ok"])
        self.assertEqual(self._checks(result), {"readings_map_invalid"})


if __name__ == "__main__":
    unittest.main()
