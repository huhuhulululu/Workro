"""Deploy discovery through the real start check, doctor CLI and installed deploy gate."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import unittest
from unittest.mock import patch

from tests import test_deploy_gate, test_engine_pin_start
from tests.test_doctor import _clean_limits
from workro.engine_pin import EngineStartRefused, check_start


class DeployRootStartTests(test_engine_pin_start._TreeBase, unittest.TestCase):
    def setUp(self):
        super().setUp()
        home = self.tmp / "home"
        home.mkdir()
        xdg_state = self.tmp / "xdg-state"
        xdg_state.mkdir()
        self.config = self.tmp / "cfg"
        self.config.mkdir()
        self.marker = home / ".local/state/workro/deploy-root"
        self.environ = {"HOME": str(home), "XDG_STATE_HOME": str(xdg_state)}

    def write_marker(self, root):
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.marker.write_text(f"{root}\n", encoding="utf-8")

    def test_p1_marker_enforces_deployed_commit(self):
        test_engine_pin_start._write_pointer(self.deploy_root, "a" * 40)
        self.write_marker(self.deploy_root)
        with self.assertRaisesRegex(EngineStartRefused, "^engine_commit_not_deployed:"):
            self.start()
        self.assertFalse((self.run_dir / "engine.json").exists())
        self.assertEqual(self.start(pin=self.commit)["source"], "explicit_pin")

    def test_p2_fresh_home_is_unenforced(self):
        self.assertEqual(self.start()["source"], "unenforced")
        self.assertFalse(self.marker.parent.exists())

    def test_p3_doctor_reports_only_enforcement_and_source(self):
        for name, doc in (("routing", {}), ("lanes", {"lanes": []}), ("limits", _clean_limits())):
            (self.config / f"{name}.json").write_text(json.dumps(doc), encoding="utf-8")
        env = dict(self.environ, PATH=os.environ["PATH"], WORKRO_CONFIG_DIR=str(self.config),
                   WORKRO_CAPACITY_SCRIPT=sys.executable, PYTHONPATH=str(test_deploy_gate.ROOT / "src"))

        def doctor(*args):
            return subprocess.run([sys.executable, "-B", "-m", "workro", "doctor", *args],
                                  env=env, capture_output=True, timeout=15)

        def assert_status(source):
            status = doctor("--start-check")
            self.assertEqual(status.returncode, 0, status.stderr)
            self.assertEqual(status.stderr, b"")
            self.assertEqual(len(status.stdout.splitlines()), 1)
            self.assertEqual(json.loads(status.stdout), {"enforced": source != "unset", "source": source})
            self.assertNotIn(b"/", status.stdout)

        plain = doctor()
        self.assertEqual((plain.returncode, plain.stdout, plain.stderr), (0, b'{"ok":true,"findings":[]}\n', b""))
        assert_status("unset")
        test_engine_pin_start._write_pointer(self.deploy_root, self.commit)
        self.write_marker(self.deploy_root)
        assert_status("marker")
        (self.config / "deploy.json").write_text(json.dumps({"deploy_root": str(self.deploy_root)}))
        assert_status("deploy.json")
        env["WORKRO_DEPLOY_ROOT"] = str(self.deploy_root)
        assert_status("env")
        self.assertEqual(doctor().stdout, plain.stdout)

    def test_p4_explicit_root_wins_over_other_marker(self):
        other = self.tmp / "other"
        test_engine_pin_start._write_pointer(other, self.commit)
        self.write_marker(other)
        test_engine_pin_start._write_pointer(self.deploy_root, "b" * 40)
        self.environ["WORKRO_DEPLOY_ROOT"] = str(self.deploy_root)
        self.assertRefused("engine_commit_not_deployed")
        test_engine_pin_start._write_pointer(self.deploy_root, self.commit)
        self.assertEqual(self.start()["source"], "last_deployed")

    def test_p5_marker_without_pointer_refuses_start(self):
        self.write_marker(self.deploy_root)
        with self.assertRaisesRegex(EngineStartRefused, "^engine_deploy_root_unset:") as caught:
            self.start()
        self.assertIn("WORKRO_DEPLOY_ROOT", caught.exception.detail)
        self.assertIn("deploy_root", caught.exception.detail)
        self.assertEqual(len(caught.exception.detail.splitlines()), 1)
        self.assertFalse((self.run_dir / "engine.json").exists())
        self.assertEqual(self.start(pin=self.commit)["source"], "explicit_pin")

    def test_marker_with_unreadable_pointer_refuses_start(self):
        test_engine_pin_start._write_pointer(self.deploy_root, self.commit)
        self.write_marker(self.deploy_root)
        pointer = self.deploy_root / "state/deploy-main/last-deployed"
        pointer.chmod(0)
        self.assertRefused("engine_deploy_root_unset")
        self.assertEqual(self.start(pin=self.commit)["source"], "explicit_pin")

    def test_marker_with_readable_pointer_enforces_root_permissions(self):
        test_engine_pin_start._write_pointer(self.deploy_root, self.commit)
        self.write_marker(self.deploy_root)
        self.addCleanup(self.deploy_root.chmod, 0o700)
        self.deploy_root.chmod(0o111)
        self.assertRefused("engine_deploy_root_unavailable")
        env = dict(self.environ, WORKRO_CONFIG_DIR=str(self.config),
                   PYTHONPATH=str(test_deploy_gate.ROOT / "src"))
        result = subprocess.run([sys.executable, "-B", "-m", "workro", "doctor", "--start-check"],
                                env=env, capture_output=True, timeout=15)
        self.assertEqual((result.returncode, result.stderr), (1, b""))
        self.assertEqual(json.loads(result.stdout), {
            "enforced": True, "source": "marker", "reason": "engine_deploy_root_unavailable",
        })

    def test_marker_with_readable_malformed_pointer_uses_pointer_validation(self):
        test_engine_pin_start._write_pointer(self.deploy_root, "invalid")
        self.write_marker(self.deploy_root)
        self.assertRefused("engine_pointer_invalid")

    def test_missing_home_does_not_consult_process_home(self):
        self.write_marker(self.deploy_root)
        with patch.dict(os.environ, self.environ):
            self.assertEqual(self.start(environ={})["source"], "unenforced")

    def test_xdg_marker_does_not_enforce_without_home_marker(self):
        test_engine_pin_start._write_pointer(self.deploy_root, "a" * 40)
        marker = Path(self.environ["XDG_STATE_HOME"], "workro/deploy-root")
        marker.parent.mkdir()
        marker.write_text(f"{self.deploy_root}\n", encoding="utf-8")
        self.assertEqual(self.start()["source"], "unenforced")

    def test_invalid_markers_fail_closed_unless_config_overrides_them(self):
        test_engine_pin_start._write_pointer(self.deploy_root, self.commit)
        self.write_marker(self.deploy_root)
        (self.config / "deploy.json").write_text("{}")
        for content in (b"", b"relative", b"/bad\0path", b"\xff", b"/one\n/two\n"):
            with self.subTest(content=content):
                self.marker.write_bytes(content)
                self.assertRefused("engine_deploy_root_unset")
        self.write_marker(self.deploy_root)
        self.marker.chmod(0)
        self.assertRefused("engine_deploy_root_unset")
        self.marker.unlink()
        self.marker.mkdir()
        self.assertRefused("engine_deploy_root_unset")
        self.marker.rmdir()
        self.marker.symlink_to(self.config / "deploy.json")
        self.assertRefused("engine_deploy_root_unset")
        (self.config / "deploy.json").write_text(json.dumps({"deploy_root": str(self.deploy_root)}))
        self.assertEqual(self.start()["source"], "last_deployed")

    def test_p8_driver_fixtures_ignore_parent_home_marker(self):
        test_engine_pin_start._write_pointer(self.deploy_root, self.commit)
        self.write_marker(self.deploy_root)
        root = test_deploy_gate.ROOT
        env = dict(self.environ, PATH=os.environ["PATH"], PYTHONPATH=str(root / "src"),
                   GIT_CONFIG_NOSYSTEM="1")
        result = subprocess.run(
            [sys.executable, "-B", "-m", "unittest",
             "tests.test_workro_run_guardrails", "tests.test_lane_caps", "tests.test_m1_cli_sibling_pin"],
            cwd=root, env=env, text=True, capture_output=True, timeout=110,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class DeployRootScriptTests(unittest.TestCase):
    def setUp(self):
        self.gate = test_deploy_gate.DeployGateTest()
        self.addCleanup(self.gate.doCleanups)
        self.gate.setUp()
        self.home = self.gate.root / "home"
        self.home.mkdir()
        self.gate.env["HOME"] = str(self.home)
        xdg_state = self.gate.root / "xdg-state"
        xdg_state.mkdir()
        self.gate.env["XDG_STATE_HOME"] = str(xdg_state)
        self.marker = self.home / ".local/state/workro/deploy-root"
        self.gate.install()

    def test_p6_deploy_output_permissions_and_failures(self):
        gate = self.gate
        self.assertFalse(self.marker.exists())
        gate.env["STATE"] = "failure"
        gate.deploy(expected=3)
        self.assertFalse(self.marker.exists())
        del gate.env["STATE"]
        result = gate.deploy()
        verifier = (
            "deploy-gate: trusted-signers absent: signer-differs rule off (using trusted-actors for 88/*)\n"
            "deploy-gate: high-tier-paths absent: path-based high-tier rule off\n"
            "deploy-gate: PR #7 tier=normal reason=default\n"
        )
        drift = f"drift=0 {gate.env['TARGET']}\n"
        self.assertEqual(result.stdout, f"{verifier}{drift}deploy-main: apply rc=0\n{drift}deploy-main: drift rc=0\n")
        self.assertEqual(result.stderr, "")
        self.assertTrue(self.marker.is_file())
        self.assertEqual(self.marker.read_text(), f"{gate.dest}\n")
        self.assertEqual(stat.S_IMODE(self.marker.lstat().st_mode), 0o600)

        previous = gate.cursor.read_bytes()
        before = self.marker.stat()
        (gate.src / "bin/sample").write_text("dirty")
        self.assertIn("工作树不干净", gate.deploy(expected=3).stderr)
        self.assertEqual(self.marker.read_text(), f"{gate.dest}\n")
        self.assertEqual(self.marker.stat().st_mtime_ns, before.st_mtime_ns)
        gate.commit()
        self.marker.unlink()
        self.marker.mkdir()
        failed = gate.deploy(expected=2)
        self.assertEqual(len(failed.stderr.splitlines()), 1)
        self.assertIn("deploy-root", failed.stderr)
        self.assertEqual(list(self.marker.parent.iterdir()), [self.marker])
        self.assertEqual(gate.cursor.read_bytes(), previous)
        self.assertEqual((gate.dest / "release/bin/sample").read_text(), "one")

    def test_deploy_replaces_pointer_that_became_unreadable_after_gate(self):
        gate = self.gate
        gate.deploy()
        (gate.src / "bin/sample").write_text("two")
        gate.commit()
        checker = gate.dest / "scripts/drift-check.sh"
        checker.write_text(
            'if [ "$#" = 0 ]; then chmod 000 "$DEST_ROOT/state/deploy-main/last-deployed" || exit 2; fi\n'
            + checker.read_text()
        )

        result = gate.deploy()

        verifier = (
            "deploy-gate: trusted-signers absent: signer-differs rule off (using trusted-actors for 88/*)\n"
            "deploy-gate: high-tier-paths absent: path-based high-tier rule off\n"
            "deploy-gate: PR #7 tier=normal reason=default\n"
        )
        drift = f"drift=0 {gate.env['TARGET']}\n"
        self.assertEqual(result.stdout, f"{verifier}{drift}deploy-main: apply rc=0\n{drift}deploy-main: drift rc=0\n")
        self.assertEqual(result.stderr, "")
        self.assertEqual(gate.cursor.read_text(), f"{gate.env['TARGET']}\n")
        self.assertEqual(stat.S_IMODE(gate.cursor.stat().st_mode), 0o600)
        self.assertEqual((gate.dest / "release/bin/sample").read_text(), "two")
        self.assertEqual(self.marker.read_text(), f"{gate.dest}\n")

    def test_unavailable_pointer_backup_preserves_deploy_result(self):
        gate = self.gate
        gate.deploy()
        link = gate.root / "ln"
        link.write_text("#!/bin/sh\nexit 1\n")
        link.chmod(0o700)
        source_sample = gate.src / "bin/sample"
        release_sample = gate.dest / "release/bin/sample"
        source_sample.write_text("two")
        gate.commit()

        self.assertEqual(gate.deploy().stderr, "")
        self.assertEqual(gate.cursor.read_text(), f"{gate.env['TARGET']}\n")
        self.assertEqual(release_sample.read_text(), "two")

        self.marker.unlink()
        self.marker.mkdir()
        source_sample.write_text("three")
        gate.commit()

        result = gate.deploy(expected=2)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertIn("deploy-root", result.stderr)
        self.assertEqual(gate.cursor.read_text(), f"{gate.env['TARGET']}\n")
        self.assertEqual(release_sample.read_text(), "three")

    def test_failed_marker_write_discards_a_stale_root(self):
        old = self.gate.root / "previous"
        test_engine_pin_start._write_pointer(old, "b" * 40)
        self.marker.parent.mkdir(parents=True)
        self.marker.write_text(f"{old}\n")
        self.addCleanup(self.marker.parent.chmod, 0o700)
        self.marker.parent.chmod(0o100)
        result = self.gate.deploy(expected=2)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertIn("deploy-root", result.stderr)
        self.assertEqual(stat.S_IMODE(self.marker.parent.stat().st_mode), 0o100)
        self.marker.parent.chmod(0o700)
        self.assertEqual(list(self.marker.parent.iterdir()), [])
        self.assertFalse(self.gate.cursor.exists())
        self.assertFalse((self.gate.dest / "release").exists())

    def test_failed_marker_write_discards_a_stale_root_in_relocated_state(self):
        old = self.gate.root / "previous"
        test_engine_pin_start._write_pointer(old, "b" * 40)
        relocated = self.gate.root / "relocated-state"
        relocated.mkdir()
        self.marker.parent.parent.mkdir(parents=True)
        self.marker.parent.symlink_to(relocated, target_is_directory=True)
        self.marker.write_text(f"{old}\n")
        self.addCleanup(relocated.chmod, 0o700)
        relocated.chmod(0o500)

        result = self.gate.deploy(expected=2)

        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertIn("deploy-root", result.stderr)
        self.assertFalse(self.marker.exists())
        self.assertEqual(stat.S_IMODE(relocated.stat().st_mode), 0o500)
        self.assertFalse(self.gate.cursor.exists())
        self.assertFalse((self.gate.dest / "release").exists())

    def test_p7_deploy_and_start_share_home_even_with_xdg_set(self):
        gate = self.gate
        other_state = gate.root / "other-state"
        other_state.mkdir()
        gate.env["XDG_STATE_HOME"] = str(other_state)
        gate.deploy()
        self.assertEqual(list(other_state.iterdir()), [])
        self.assertTrue(self.marker.is_file())
        self.assertEqual(self.marker.read_text(), f"{gate.dest}\n")
        record = check_start(gate.src, gate.root / "run", gate.root, environ=gate.env)
        self.assertEqual(record["source"], "last_deployed")
        self.assertEqual(record["commit"], gate.env["TARGET"])
