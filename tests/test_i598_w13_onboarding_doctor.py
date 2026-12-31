"""W13-1: public onboarding templates and primary-only doctor setup warnings."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from workro import accept_scope
from workro import doctor
from workro import exec_local_config
from tests._helpers_doctor import (
    DoctorTestBase,
    REPO_ROOT,
    _clean_limits,
    _clean_routing,
    _live_local_lanes,
)

EXAMPLES = REPO_ROOT / "config"


class OnboardingExampleTemplatesTest(unittest.TestCase):
    def test_example_templates_are_schema_valid_and_public_safe(self) -> None:
        local_bytes = (EXAMPLES / "local-exec.example.json").read_bytes()
        accept_bytes = (EXAMPLES / "accept-policy.example.json").read_bytes()
        blob = local_bytes + accept_bytes
        lowered = blob.decode("utf-8").lower()
        for forbidden in ("@gmail.", "oracle", "ubuntu", "/home/", "cursor.com"):
            self.assertNotIn(forbidden, lowered, forbidden)
        local_doc = json.loads(local_bytes.decode("utf-8"))
        self.assertEqual(local_doc["git_author_name"], "Workro")
        self.assertEqual(
            local_doc["git_author_email"],
            "noreply" + "\u0040users.noreply.github.com",
        )
        exec_local_config._parse_local_exec_config_doc(local_doc)

        accept_doc = json.loads(accept_bytes.decode("utf-8"))
        plan, err, _detail = accept_scope._parse_trusted_verify_commands(accept_doc, "example/demo-repo")
        self.assertIsNone(err)
        self.assertIsNotNone(plan)
        self.assertEqual(accept_scope.high_risk_path_refusal(accept_doc, "example/demo-repo", ()), (None, None))

    def test_init_installs_example_templates_with_operational_files(self) -> None:
        with tempfile.TemporaryDirectory(prefix="w13-init-") as tmp:
            root = Path(os.path.realpath(tmp))
            dest = root / "operator"
            doctor.install_config_templates(dest)
            names = {p.name for p in EXAMPLES.glob("*.json")}
            installed = {p.name for p in dest.glob("*.json")}
            self.assertEqual(installed, names)
            for name in ("local-exec.example.json", "accept-policy.example.json", "capacity.example.json"):
                self.assertEqual(
                    hashlib.sha256((dest / name).read_bytes()).hexdigest(),
                    hashlib.sha256((EXAMPLES / name).read_bytes()).hexdigest(),
                )
            self.assertFalse((dest / "local-exec.json").exists())
            self.assertFalse((dest / "accept-policy.json").exists())


class OnboardingDoctorFindingsTest(DoctorTestBase):
    def _copy_repo_examples(self) -> None:
        shutil.copy2(EXAMPLES / "routing.json", self.cfg_dir / "routing.json")
        shutil.copy2(EXAMPLES / "lanes.json", self.cfg_dir / "lanes.json")
        shutil.copy2(EXAMPLES / "limits.json", self.cfg_dir / "limits.json")
        shutil.copy2(EXAMPLES / "local-exec.example.json", self.cfg_dir / "local-exec.example.json")
        shutil.copy2(EXAMPLES / "accept-policy.example.json", self.cfg_dir / "accept-policy.example.json")

    def test_primary_warns_when_examples_present_without_operator_files(self) -> None:
        self._copy_repo_examples()
        report = doctor.run_doctor(config_dir=self.cfg_dir)
        checks = {f["check"] for f in report["findings"]}
        self.assertIn("setup_local_exec_missing", checks)
        self.assertIn("setup_accept_policy_missing", checks)
        for finding in report["findings"]:
            if finding["check"] == "setup_local_exec_missing":
                self.assertIn("local-exec.example.json", finding["detail"])
            if finding["check"] == "setup_accept_policy_missing":
                self.assertIn("accept-policy.example.json", finding["detail"])

    def test_synthetic_primary_without_examples_stays_silent(self) -> None:
        self._write_clean_base()
        report = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertEqual(report, {"ok": True, "findings": []})

    def test_secondary_never_emits_setup_warnings(self) -> None:
        deploy_root = self.cap_dir / "deploy-secondary"
        deploy_root.mkdir()
        orca_stub = self.cap_dir / "orca"
        orca_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        orca_stub.chmod(0o755)
        self._write_json("deploy.json", {"role": "secondary", "deploy_root": str(deploy_root)})
        shutil.copy2(EXAMPLES / "local-exec.example.json", self.cfg_dir / "local-exec.example.json")
        shutil.copy2(EXAMPLES / "accept-policy.example.json", self.cfg_dir / "accept-policy.example.json")
        env = {
            "WORKRO_CAPACITY_SCRIPT": str(self.capacity_script),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.cap_dir),
        }
        report = doctor.run_doctor(config_dir=self.cfg_dir, env=env, role="secondary")
        self.assertEqual(report["role"], "secondary")
        self.assertFalse(any(f["check"].startswith("setup_") for f in report["findings"]))

    def test_grok_vm_prerequisites_skipped_when_grok_vm_lane_stopped(self) -> None:
        self._write_json("routing.json", _clean_routing())
        lanes = _live_local_lanes()
        for src_lane in json.loads((EXAMPLES / "lanes.json").read_text(encoding="utf-8"))["lanes"]:
            if src_lane.get("id") == "grok-vm":
                stopped = dict(src_lane)
                stopped["status"] = "stopped"
                lanes["lanes"].append(stopped)
        self._write_json("lanes.json", lanes)
        self._write_json("limits.json", _clean_limits())
        saved = {k: os.environ.pop(k, None) for k in ("PROVIDER_CMD", "WORKRO_CLOUD_LANE_FILE", "LEGION_CLOUD_LANE_FILE", "WORKRO_INSTABOX_KEY_DIR")}
        try:
            report = doctor.run_doctor(config_dir=self.cfg_dir)
        finally:
            for key, value in saved.items():
                if value is not None:
                    os.environ[key] = value
        self.assertTrue(report["ok"])
        self.assertNotIn("grok_vm_prerequisites", [f["check"] for f in report["findings"]])

    def test_operator_files_clear_setup_warnings(self) -> None:
        self._copy_repo_examples()
        shutil.copy2(EXAMPLES / "local-exec.example.json", self.cfg_dir / "local-exec.json")
        shutil.copy2(EXAMPLES / "accept-policy.example.json", self.cfg_dir / "accept-policy.json")
        lanes = json.loads((self.cfg_dir / "lanes.json").read_text(encoding="utf-8"))
        for lane in lanes["lanes"]:
            if lane.get("id") == "grok-vm":
                lane["status"] = "stopped"
        self._write_json("lanes.json", lanes)
        report = doctor.run_doctor(config_dir=self.cfg_dir)
        self.assertFalse(any(f["check"].startswith("setup_") for f in report["findings"]))