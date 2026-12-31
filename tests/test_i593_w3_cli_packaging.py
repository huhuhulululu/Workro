"""Tests for W3-3: packaging metadata, CLI --version/--help polish, doctor/probe --config-dir, bin/workro hardening, and dead CLI pruning."""

from __future__ import annotations

import argparse
from io import StringIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional
import unittest
from unittest.mock import patch

import workro
from workro import cli, doctor, lane_probe


REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
BIN_WORKRO = REPO_ROOT / "bin" / "workro"
BIN_ARO = REPO_ROOT / "bin" / "aro"


def _read_pyproject() -> Dict[str, Any]:
    text = PYPROJECT_PATH.read_text(encoding="utf-8")
    if sys.version_info >= (3, 11):
        import tomllib

        return tomllib.loads(text)

    # Python 3.9/3.10 stdlib-only minimal parser for the fields verified below.
    section = ""
    parsed: Dict[str, Any] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        sec_match = re.match(r"^\[([^\]]+)\]$", line)
        if sec_match:
            section = sec_match.group(1).strip()
            continue
        if "=" not in line:
            continue
        key, val = [part.strip() for part in line.split("=", 1)]
        key = key.strip('"')
        target = parsed
        for part in section.split("."):
            if not part:
                continue
            target = target.setdefault(part, {})
        if val.startswith('"') and val.endswith('"'):
            target[key] = val[1:-1]
        elif val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            target[key] = [item.strip().strip('"') for item in inner.split(",") if item.strip()]
        else:
            target[key] = val
    return parsed


def _invoke_cli(
    argv: List[str],
    *,
    runner: Any = None,
    gateway_runner: Any = None,
) -> tuple:
    out, err = StringIO(), StringIO()
    with patch("sys.stdout", out), patch("sys.stderr", err):
        code = cli.main(argv, runner=runner, gateway_runner=gateway_runner)
    return code, out.getvalue(), err.getvalue()


class PackagingAndVersionTests(unittest.TestCase):
    def test_pyproject_metadata_entrypoints_and_version_match(self) -> None:
        data = _read_pyproject()
        build_sys = data["build-system"]
        self.assertEqual(build_sys["requires"], ["setuptools>=61"])
        self.assertEqual(build_sys["build-backend"], "setuptools.build_meta")
        project = data["project"]
        self.assertEqual(project["name"], "workro")
        self.assertEqual(project["version"], "1.0.0")
        self.assertEqual(workro.__version__, project["version"])
        self.assertEqual(project["requires-python"], ">=3.9")
        self.assertEqual(project["dependencies"], [])
        scripts = project["scripts"]
        self.assertEqual(scripts["workro"], "workro.cli:main")
        self.assertEqual(scripts["aro"], "workro.cli:main")
        setuptools_cfg = data["tool"]["setuptools"]
        self.assertEqual(setuptools_cfg["packages"], ["workro", "workro._bundled_config"])
        self.assertEqual(
            setuptools_cfg["package-dir"],
            {"workro": "src/workro", "workro._bundled_config": "config"},
        )
        self.assertEqual(
            setuptools_cfg["package-data"],
            {"workro._bundled_config": ["*.json"]},
        )

    def test_non_editable_bundled_config_layout_runs_init_exit_0(self) -> None:
        import shutil

        with tempfile.TemporaryDirectory(prefix="workro-w3-wheel-sim-") as tmp:
            root = Path(tmp).resolve()
            site_pkg = root / "site-packages"
            pkg_dir = site_pkg / "workro"
            shutil.copytree(REPO_ROOT / "src" / "workro", pkg_dir)
            bundled_cfg = pkg_dir / "_bundled_config"
            bundled_cfg.mkdir()
            for src_file in sorted((REPO_ROOT / "config").glob("*.json")):
                shutil.copy2(src_file, bundled_cfg / src_file.name)

            out_cfg = root / "init-cfg"
            env = {k: v for k, v in os.environ.items() if k != "WORKRO_CAPACITY_SCRIPT"}
            env["PYTHONPATH"] = str(site_pkg)
            env["WORKRO_CONFIG_DIR"] = str(root / "ambient-unused")
            proc = subprocess.run(
                [sys.executable, "-m", "workro", "init", "--config-dir", str(out_cfg)],
                capture_output=True,
                text=True,
                cwd=str(root),
                env=env,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"], payload)
            expected_names = sorted(p.name for p in (REPO_ROOT / "config").glob("*.json"))
            installed_names = sorted(p.name for p in out_cfg.glob("*.json"))
            self.assertEqual(installed_names, expected_names)

    def test_cli_version_flag_in_process(self) -> None:
        out, err = StringIO(), StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            with self.assertRaises(SystemExit) as caught:
                cli.main(["--version"])
        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), f"workro {workro.__version__}")
        self.assertEqual(err.getvalue(), "")

    def test_bin_workro_and_aro_version_flags(self) -> None:
        for script in (BIN_WORKRO, BIN_ARO):
            with self.subTest(script=script.name):
                proc = subprocess.run(
                    [str(script), "--version"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), f"workro {workro.__version__}")


class CliHelpAndCleanupTests(unittest.TestCase):
    def _walk_parsers(self, parser: argparse.ArgumentParser, prefix: str = "workro") -> List[tuple]:
        found = [(prefix, parser)]
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction) and isinstance(action.choices, dict):
                for name, subparser in action.choices.items():
                    found.extend(self._walk_parsers(subparser, f"{prefix} {name}"))
        return found

    def test_all_subcommands_and_visible_options_have_ascii_english_help(self) -> None:
        parser = cli._build_parser()
        self.assertTrue(parser.description)

        # Every subcommand choice registered on every subparsers action has help text.
        for path, current in self._walk_parsers(parser):
            help_text = current.format_help()
            non_ascii = [ch for ch in help_text if ord(ch) > 127]
            self.assertEqual(non_ascii, [], f"{path} --help contains non-ASCII chars: {non_ascii!r}")
            for action in current._actions:
                if isinstance(action, argparse._SubParsersAction):
                    for choice_action in action._choices_actions:
                        self.assertTrue(
                            choice_action.help and choice_action.help.strip(),
                            f"{path} subcommand {choice_action.dest!r} missing help text",
                        )
                    continue
                if action.help is argparse.SUPPRESS:
                    continue
                self.assertTrue(
                    action.help and action.help.strip(),
                    f"{path} option/arg {action.option_strings or [action.dest]} missing help text",
                )

    def test_collect_help_has_english_epilog(self) -> None:
        out = StringIO()
        with patch("sys.stdout", out):
            with self.assertRaises(SystemExit) as caught:
                cli.main(["collect", "--help"])
        self.assertEqual(caught.exception.code, 0)
        text = out.getvalue()
        self.assertIn("24", text)
        self.assertIn("collect", text)
        self.assertTrue(all(ord(ch) < 128 for ch in text))

    def test_dead_reconciliation_ledger_removed(self) -> None:
        self.assertNotIn("_ReconciliationLedger", vars(cli))
        self.assertFalse(hasattr(cli, "_ReconciliationLedger"))


class DoctorAndProbeConfigDirTests(unittest.TestCase):
    def test_doctor_accepts_config_dir_subcommand_and_top_level(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-w3-doc-") as tmp:
            cfg_dir = Path(tmp).resolve() / "cfg"
            code_init, out_init, err_init = _invoke_cli(["init", "--config-dir", str(cfg_dir)])
            self.assertIn(code_init, (0, 1), err_init)
            self.assertTrue(out_init.strip())

            for argv in (
                ["doctor", "--config-dir", str(cfg_dir)],
                ["--config-dir", str(cfg_dir), "doctor"],
            ):
                with self.subTest(argv=argv):
                    seen: Dict[str, Any] = {}

                    def fake_run_doctor(
                        *,
                        config_dir: Optional[str] = None,
                        check_gateway: bool = False,
                        no_gateway_exec: Optional[bool] = None,
                        role: Optional[str] = None,
                        gateway_runner: Any = None,
                        probe: bool = False,
                        probe_runner: Any = None,
                    ) -> Dict[str, Any]:
                        seen.update(
                            config_dir=config_dir,
                            check_gateway=check_gateway,
                            no_gateway_exec=no_gateway_exec,
                            role=role,
                            probe=probe,
                        )
                        return {"ok": True, "findings": []}

                    with patch.object(doctor, "run_doctor", fake_run_doctor):
                        code, out, err = _invoke_cli(argv)
                    self.assertEqual(code, 0, err)
                    self.assertEqual(json.loads(out), {"ok": True, "findings": []})
                    self.assertEqual(seen["config_dir"], str(cfg_dir))
                    self.assertIsNone(seen["no_gateway_exec"])
                    self.assertIsNone(seen["role"])

    def test_doctor_real_run_with_config_dir_does_not_exit_2(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-w3-doc-real-") as tmp:
            cfg_dir = Path(tmp).resolve() / "cfg"
            doctor.install_config_templates(cfg_dir)
            code, out, err = _invoke_cli(
                ["doctor", "--config-dir", str(cfg_dir)],
                gateway_runner=lambda *a, **k: (0, ""),
            )
            self.assertIn(code, (0, 1), err)
            payload = json.loads(out)
            self.assertIn("ok", payload)
            self.assertIn("findings", payload)

    def test_doctor_forwards_no_gateway_exec_and_role_unconditionally(self) -> None:
        seen: Dict[str, Any] = {}

        def fake_run_doctor(
            *,
            config_dir: Optional[str] = None,
            check_gateway: bool = False,
            no_gateway_exec: Optional[bool] = None,
            role: Optional[str] = None,
            gateway_runner: Any = None,
            probe: bool = False,
            probe_runner: Any = None,
        ) -> Dict[str, Any]:
            seen.update(
                config_dir=config_dir,
                check_gateway=check_gateway,
                no_gateway_exec=no_gateway_exec,
                role=role,
                probe=probe,
            )
            return {"ok": True, "findings": [], "role": role or "primary"}

        with patch.object(doctor, "run_doctor", fake_run_doctor):
            code, _out, err = _invoke_cli(
                ["doctor", "--config-dir", "/tmp/example-cfg", "--no-gateway-exec", "--role", "secondary"]
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(seen["config_dir"], "/tmp/example-cfg")
        self.assertIs(seen["no_gateway_exec"], True)
        self.assertEqual(seen["role"], "secondary")

        # Omitting --no-gateway-exec passes None so WORKRO_DOCTOR_NO_GATEWAY_EXEC env fallback remains intact.
        seen.clear()
        with patch.object(doctor, "run_doctor", fake_run_doctor):
            code, _out, err = _invoke_cli(["doctor", "--config-dir", "/tmp/example-cfg"])
        self.assertEqual(code, 0, err)
        self.assertIsNone(seen["no_gateway_exec"])
        self.assertIsNone(seen["role"])

    def test_doctor_e2e_no_gateway_exec_and_secondary_role_skips_gateway_runner(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-w3-doc-e2e-") as tmp:
            root = Path(tmp).resolve()
            cfg = root / "cfg"
            bin_dir = root / "bin"
            cfg.mkdir()
            bin_dir.mkdir()

            gw_stub = bin_dir / "fake-gw"
            gw_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            gw_stub.chmod(0o755)
            orca_stub = bin_dir / "orca"
            orca_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            orca_stub.chmod(0o755)

            (cfg / "config.json").write_text(
                json.dumps({"gateway_cmd": str(gw_stub), "gateway_prefix": "gw"}),
                encoding="utf-8",
            )
            (cfg / "local-exec.json").write_text(
                json.dumps({"entries": {"orca_cmd": str(orca_stub)}}),
                encoding="utf-8",
            )

            calls: List[tuple] = []

            def runner(*args: Any, **kwargs: Any) -> tuple:
                calls.append((args, kwargs))
                return (0, "")

            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("WORKRO_DOCTOR_NO_GATEWAY_EXEC", "WORKRO_DOCTOR_ROLE", "WORKRO_DEPLOY_ROOT")
            }
            clean_env["PATH"] = f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"

            with patch.dict(os.environ, clean_env, clear=True):
                rc, out, err = _invoke_cli(
                    ["doctor", "--config-dir", str(cfg), "--no-gateway-exec", "--role", "secondary"],
                    gateway_runner=runner,
                )
            self.assertEqual(rc, 0, err + out)
            payload = json.loads(out)
            self.assertTrue(payload["ok"], payload)
            self.assertEqual(payload["role"], "secondary")
            self.assertEqual(len(calls), 0, f"expected 0 gateway calls with --no-gateway-exec, got {calls!r}")

            # Control: omitting --no-gateway-exec invokes gateway_runner on the same config.
            with patch.dict(os.environ, clean_env, clear=True):
                _invoke_cli(
                    ["doctor", "--config-dir", str(cfg), "--role", "secondary"],
                    gateway_runner=runner,
                )
            self.assertGreaterEqual(len(calls), 1, "expected gateway_runner to be invoked without --no-gateway-exec")

    def test_doctor_invalid_role_returns_exit_2_json(self) -> None:
        code, out, _err = _invoke_cli(["doctor", "--role", "invalid-role"])
        self.assertEqual(code, 2)
        payload = json.loads(out)
        self.assertEqual(payload["reason"], "invalid_arguments")

    def test_doctor_start_check_passes_config_dir_directly(self) -> None:
        seen: Dict[str, Any] = {}

        def fake_start_check(*, config_dir: Optional[str] = None) -> Dict[str, Any]:
            seen["config_dir"] = config_dir
            return {"enforced": False, "source": None}

        with patch.object(doctor, "start_check_report", fake_start_check):
            code, out, err = _invoke_cli(["doctor", "--start-check", "--config-dir", "/tmp/start-cfg"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"enforced": False, "source": None})
        self.assertEqual(seen["config_dir"], "/tmp/start-cfg")

    def test_probe_accepts_config_dir_subcommand_and_top_level(self) -> None:
        for argv in (
            ["probe", "--config-dir", "/tmp/probe-cfg", "--json"],
            ["--config-dir", "/tmp/probe-cfg", "probe", "--json"],
        ):
            with self.subTest(argv=argv):
                seen: Dict[str, Any] = {}

                def fake_probe_lanes(
                    *,
                    config_dir: Optional[str] = None,
                    apply: bool = False,
                    runner: Any = None,
                ) -> Dict[str, Any]:
                    seen.update(config_dir=config_dir, apply=apply)
                    return {"ok": True, "applied": apply, "lanes": []}

                with patch.object(lane_probe, "probe_lanes", fake_probe_lanes):
                    code, out, err = _invoke_cli(argv)
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out), {"ok": True, "applied": False, "lanes": []})
                self.assertEqual(seen["config_dir"], "/tmp/probe-cfg")


class TopLevelConfigDirFailClosedTests(unittest.TestCase):
    def test_top_level_config_dir_fails_closed_for_status_without_touching_default_config(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-w3-cfg-status-") as tmp:
            root = Path(tmp).resolve()
            default_cfg = root / "default-cfg"
            custom_cfg = root / "custom-cfg"
            clean_env = {
                k: v for k, v in os.environ.items() if k not in ("WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")
            }
            clean_env["WORKRO_CONFIG_DIR"] = str(default_cfg)
            with (
                patch.dict(os.environ, clean_env, clear=True),
                patch.object(cli, "resolve_config_dir", side_effect=AssertionError("must not read default config")),
            ):
                code, out, err = _invoke_cli(["--config-dir", str(custom_cfg), "status"])
            self.assertEqual(code, 2)
            payload = json.loads(out)
            self.assertEqual(payload["reason"], "invalid_arguments")
            self.assertIn("--config-dir", payload["error"])
            self.assertIn("not supported", payload["error"])
            self.assertIn("status", payload["error"])
            self.assertIn("--config-dir", err)
            self.assertFalse(default_cfg.exists())
            self.assertFalse(custom_cfg.exists())

    def test_top_level_config_dir_fails_closed_for_go_without_touching_default_config(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-w3-cfg-go-") as tmp:
            root = Path(tmp).resolve()
            default_cfg = root / "default-cfg"
            custom_cfg = root / "custom-cfg"
            clean_env = {
                k: v for k, v in os.environ.items() if k not in ("WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")
            }
            clean_env["WORKRO_CONFIG_DIR"] = str(default_cfg)
            for argv in (
                ["--config-dir", str(custom_cfg), "go", "Add regression test", "--repo", "example/repo"],
                ["--config-dir", str(custom_cfg), "go", "--resume", "run-123"],
                ["--config-dir", str(custom_cfg), "go", "--sweep", "--check"],
            ):
                with self.subTest(argv=argv):
                    with (
                        patch.dict(os.environ, clean_env, clear=True),
                        patch.object(cli, "_run_go", side_effect=AssertionError("must not enter _run_go")),
                        patch.object(cli, "resolve_config_dir", side_effect=AssertionError("must not read default config")),
                    ):
                        code, out, err = _invoke_cli(argv)
                    self.assertEqual(code, 2)
                    payload = json.loads(out)
                    self.assertEqual(payload["reason"], "invalid_arguments")
                    self.assertIn("--config-dir", payload["error"])
                    self.assertIn("not supported", payload["error"])
                    self.assertIn("go", payload["error"])
                    self.assertIn("--config-dir", err)
                    self.assertFalse(default_cfg.exists())
                    self.assertFalse(custom_cfg.exists())

    def test_top_level_config_dir_fails_closed_for_every_unsupported_subcommand(self) -> None:
        parser = cli._build_parser()
        subparsers_action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        all_commands = set(subparsers_action.choices)
        self.assertEqual(cli._CONFIG_DIR_COMMANDS, frozenset({"init", "doctor", "probe", "stop", "occupancy"}))

        sample_args: Dict[str, List[str]] = {
            "intake-handover": ["intake-handover", "/tmp/handover.json"],
            "split": ["split", "/tmp/goal.md", "--repo", "example/repo", "--base-sha", "a" * 40, "--out", "/tmp/out"],
            "go": ["go", "Do work", "--repo", "example/repo"],
            "plan": ["plan", "handover-1"],
            "next": ["next"],
            "release": ["release", "node-1", "--reason", "done"],
            "route": ["route", "node-1"],
            "dispatch": ["dispatch", "node-1", "--spec-file", "/tmp/spec.json"],
            "report": ["report", "node-1", "--file", "/tmp/report.json"],
            "collect": ["collect", "node-1"],
            "accept": ["accept", "node-1"],
            "open-pr": ["open-pr", "node-1"],
            "status": ["status"],
            "reconcile": ["reconcile"],
        }
        self.assertEqual(set(sample_args), all_commands - cli._CONFIG_DIR_COMMANDS)

        with tempfile.TemporaryDirectory(prefix="workro-w3-cfg-all-") as tmp:
            custom_cfg = str(Path(tmp).resolve() / "custom-cfg")
            for cmd, cmd_argv in sorted(sample_args.items()):
                with self.subTest(command=cmd):
                    with patch.object(cli, "resolve_config_dir", side_effect=AssertionError("must not read default config")):
                        code, out, err = _invoke_cli(["--config-dir", custom_cfg, *cmd_argv])
                    self.assertEqual(code, 2, err)
                    payload = json.loads(out)
                    self.assertEqual(payload["reason"], "invalid_arguments")
                    self.assertIn("--config-dir", payload["error"])
                    self.assertIn(cmd, payload["error"])

    def test_supported_subcommands_honor_config_dir_before_and_after_subcommand(self) -> None:
        from workro import slots as workro_slots

        with tempfile.TemporaryDirectory(prefix="workro-w3-cfg-supported-") as tmp:
            root = Path(tmp).resolve()
            custom_cfg = root / "custom-cfg"

            # 1. init
            for argv in (
                ["--config-dir", str(custom_cfg), "init"],
                ["init", "--config-dir", str(custom_cfg)],
            ):
                with self.subTest(argv=argv):
                    seen_init: Dict[str, Any] = {}

                    def fake_install(config_dir: Optional[str] = None) -> Path:
                        seen_init["install"] = config_dir
                        return Path(config_dir or custom_cfg)

                    def fake_doctor(*, config_dir: Any = None, **kwargs: Any) -> Dict[str, Any]:
                        seen_init["doctor"] = str(config_dir)
                        return {"ok": True, "findings": []}

                    with (
                        patch.object(doctor, "install_config_templates", fake_install),
                        patch.object(doctor, "run_doctor", fake_doctor),
                    ):
                        code, out, err = _invoke_cli(argv)
                    self.assertEqual(code, 0, err)
                    self.assertEqual(json.loads(out), {"ok": True, "findings": []})
                    self.assertEqual(seen_init["install"], str(custom_cfg))
                    self.assertEqual(seen_init["doctor"], str(custom_cfg))

            # 2. doctor
            for argv in (
                ["--config-dir", str(custom_cfg), "doctor"],
                ["doctor", "--config-dir", str(custom_cfg)],
            ):
                with self.subTest(argv=argv):
                    seen_doc: Dict[str, Any] = {}

                    def fake_doc(*, config_dir: Optional[str] = None, **kwargs: Any) -> Dict[str, Any]:
                        seen_doc["config_dir"] = config_dir
                        return {"ok": True, "findings": []}

                    with patch.object(doctor, "run_doctor", fake_doc):
                        code, out, err = _invoke_cli(argv)
                    self.assertEqual(code, 0, err)
                    self.assertEqual(json.loads(out), {"ok": True, "findings": []})
                    self.assertEqual(seen_doc["config_dir"], str(custom_cfg))

            # 3. probe
            for argv in (
                ["--config-dir", str(custom_cfg), "probe", "--json"],
                ["probe", "--config-dir", str(custom_cfg), "--json"],
            ):
                with self.subTest(argv=argv):
                    seen_probe: Dict[str, Any] = {}

                    def fake_probe(*, config_dir: Optional[str] = None, apply: bool = False, runner: Any = None) -> Dict[str, Any]:
                        seen_probe["config_dir"] = config_dir
                        return {"ok": True, "applied": apply, "lanes": []}

                    with patch.object(lane_probe, "probe_lanes", fake_probe):
                        code, out, err = _invoke_cli(argv)
                    self.assertEqual(code, 0, err)
                    self.assertEqual(json.loads(out), {"ok": True, "applied": False, "lanes": []})
                    self.assertEqual(seen_probe["config_dir"], str(custom_cfg))

            # 4. stop
            state_dir = root / "state"
            for argv in (
                ["--config-dir", str(custom_cfg), "--state-dir", str(state_dir), "stop", "node-1", "--reason", "operator_check"],
                ["stop", "node-1", "--reason", "operator_check", "--state-dir", str(state_dir), "--config-dir", str(custom_cfg)],
            ):
                with self.subTest(argv=argv):
                    seen_stop: Dict[str, Any] = {}

                    def fake_stop(ledger: Any, node_id: str, reason: str, *, runner: Any = None, config_dir: Optional[str] = None) -> tuple:
                        seen_stop.update(node_id=node_id, reason=reason, config_dir=config_dir, state_dir=ledger.state_dir)
                        return 0, {"stopped": True, "node": node_id}

                    with patch.object(cli, "_stop_node", fake_stop):
                        code, out, err = _invoke_cli(argv)
                    self.assertEqual(code, 0, err)
                    self.assertEqual(json.loads(out), {"stopped": True, "node": "node-1"})
                    self.assertEqual(seen_stop["config_dir"], str(custom_cfg))
                    self.assertEqual(seen_stop["state_dir"], str(state_dir))

            clean_env = {k: v for k, v in os.environ.items() if k not in ("WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
            with self.subTest(argv=["--config-dir", str(custom_cfg), "stop", "node-1", "--reason", "operator_check"]):
                seen_stop_default_state: Dict[str, Any] = {}

                def fake_stop_default_state(
                    ledger: Any, node_id: str, reason: str, *, runner: Any = None, config_dir: Optional[str] = None
                ) -> tuple:
                    seen_stop_default_state.update(config_dir=config_dir, state_dir=ledger.state_dir)
                    return 0, {"stopped": True, "node": node_id}

                with (
                    patch.dict(os.environ, clean_env, clear=True),
                    patch.object(cli, "_stop_node", fake_stop_default_state),
                ):
                    code, out, err = _invoke_cli(["--config-dir", str(custom_cfg), "stop", "node-1", "--reason", "operator_check"])
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out), {"stopped": True, "node": "node-1"})
                self.assertEqual(seen_stop_default_state["config_dir"], str(custom_cfg))
                self.assertEqual(seen_stop_default_state["state_dir"], str(custom_cfg / "state"))

            # 5. occupancy (before subcommand, between occupancy and action, and after action)
            for argv in (
                ["--config-dir", str(custom_cfg), "occupancy", "show"],
                ["occupancy", "--config-dir", str(custom_cfg), "show"],
                ["occupancy", "show", "--config-dir", str(custom_cfg)],
            ):
                with self.subTest(argv=argv):
                    seen_occ: Dict[str, Any] = {}

                    def fake_occ(*, config_dir: Optional[str] = None) -> Dict[str, Any]:
                        seen_occ["config_dir"] = config_dir
                        return {"hosts": {}}

                    with patch.object(workro_slots, "occupancy", fake_occ):
                        code, out, err = _invoke_cli(argv)
                    self.assertEqual(code, 0, err)
                    self.assertEqual(json.loads(out), {"ok": True, "hosts": {}})
                    self.assertEqual(seen_occ["config_dir"], str(custom_cfg))


class BinWorkroHardeningTests(unittest.TestCase):
    def test_bin_workro_has_cdpath_and_double_dash_guards(self) -> None:
        text = BIN_WORKRO.read_text(encoding="utf-8")
        self.assertIn('dir=$(CDPATH= cd -P -- "$(dirname -- "$self")" && pwd -P)', text)
        self.assertIn('src=$(CDPATH= cd -P -- "$dir/.." && pwd -P)/src', text)
        self.assertNotIn('cd -P "$(dirname', text)
        self.assertNotIn('cd -P "$dir/.."', text)

    def test_bin_workro_and_aro_resist_cdpath_and_dash_prefixed_symlink_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-w3-bin-") as tmp:
            root = Path(tmp).resolve()
            # Create a decoy directory in CDPATH so an unguarded `cd` would jump there.
            cdpath_root = root / "cdpath-decoy"
            (cdpath_root / "bin").mkdir(parents=True)
            dash_dir = root / "-dash-dir"
            dash_dir.mkdir()
            workro_link = dash_dir / "workro"
            aro_link = dash_dir / "aro"
            workro_link.symlink_to(BIN_WORKRO)
            aro_link.symlink_to(BIN_ARO)

            env = {**os.environ, "CDPATH": str(cdpath_root)}
            for target in (BIN_WORKRO, BIN_ARO, workro_link, aro_link):
                with self.subTest(target=str(target)):
                    proc = subprocess.run(
                        [str(target), "--version"],
                        capture_output=True,
                        text=True,
                        env=env,
                        cwd=str(root),
                        timeout=30,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(proc.stdout.strip(), f"workro {workro.__version__}")


if __name__ == "__main__":
    unittest.main()
