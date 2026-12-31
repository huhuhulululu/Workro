"""Verification tests for Item 593 Wave 4 Card W4-3 (cli_go split, shadow_route removal, atomic write unification)."""
from __future__ import annotations

import ast
import builtins
import contextlib
import dis
import importlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

from workro import cli, cli_go

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
CLI_PATH = SRC / "workro" / "cli.py"
CLI_GO_PATH = SRC / "workro" / "cli_go.py"
SHADOW_ROUTE_PATH = SRC / "workro" / "shadow_route.py"

# Pre-split baseline from main (3,617 LOC); W4-3 requires >= 900 LOC reduction on cli.py.
PRE_SPLIT_CLI_LOC = 3617
MIN_CLI_LOC_REDUCTION = 900

_REEXPORTED_SYMBOLS = (
    "DRIVE_TIMEOUT_SECONDS",
    "SCAN_LOCK_FILENAME",
    "_DefaultPollInterval",
    "_GO_BASE_FETCH_PAUSES_S",
    "_GO_BASE_FETCH_TRIES",
    "_GoBaseShaTryFailed",
    "_GoDeps",
    "_GoRunLock",
    "_PARSED_SPLIT_REFUSALS",
    "_SCAN_LIMIT_S",
    "_SLOT_CLEANUP_SUFFIX",
    "_drive_failure_reason",
    "_end_scan",
    "_format_timeout_limit",
    "_go_deferred",
    "_go_journal",
    "_is_drive_timeout_reason",
    "_run_go",
    "_run_split",
    "_run_sweep",
    "_saved_go_revision",
    "_scan_lock",
    "_scan_soon",
    "_split_route_fn",
    "_split_worker_source",
    "_with_env",
    "_workro_bin",
)

_STDLIB_39_ALLOWLIST = frozenset({
    "__future__",
    "contextlib",
    "datetime",
    "fcntl",
    "hashlib",
    "io",
    "json",
    "os",
    "pathlib",
    "shlex",
    "signal",
    "stat",
    "subprocess",
    "sys",
    "tempfile",
    "time",
})


def _unresolved_globals(code: types.CodeType, known: set[str]) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            name = getattr(const, "co_qualname", const.co_name)
            found |= {
                (name, ins.argval)
                for ins in dis.get_instructions(const)
                if ins.opname == "LOAD_GLOBAL" and ins.argval not in known
            }
            found |= _unresolved_globals(const, known)
    return found


def _run_py(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "PYTHONPATH": str(SRC)},
    )


class CliGoSplitStructureTests(unittest.TestCase):
    def test_cli_go_imports_cleanly_on_py39_stdlib_without_lazy_modules(self) -> None:
        source = CLI_GO_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(CLI_GO_PATH))

        # Top-level imports must be Python 3.9 stdlib or relative workro package imports.
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    self.assertIn(top, _STDLIB_39_ALLOWLIST, f"unexpected top-level import: {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    top = (node.module or "").split(".", 1)[0]
                    self.assertIn(top, _STDLIB_39_ALLOWLIST, f"unexpected top-level from-import: {node.module}")

        # Ensure no Python 3.10+ match/case syntax snuck into cli_go.py.
        match_node = getattr(ast, "Match", None)
        if match_node is not None:
            for node in ast.walk(tree):
                self.assertNotIsInstance(node, match_node)

        # Fresh process import of workro.cli_go succeeds and loads no heavy/command modules.
        heavy = {
            "workro.cli",
            "workro.dispatch",
            "workro.delivery",
            "workro.entry",
            "workro.entry_ship",
            "workro.entry_sweep",
            "workro.intake_split",
            "workro.split_worker",
            "workro.ship",
            "workro.route",
            "workro.readings",
            "workro.keyallow",
        }
        proc = _run_py("import json, sys, workro.cli_go; print(json.dumps(sorted(sys.modules)))")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        loaded = set(json.loads(proc.stdout))
        self.assertIn("workro.cli_go", loaded)
        self.assertEqual(heavy & loaded, set(), f"unexpected eager imports: {sorted(heavy & loaded)}")

    def test_cli_go_every_global_resolves(self) -> None:
        known = set(vars(cli_go)) | set(dir(builtins))
        code = compile(CLI_GO_PATH.read_text(encoding="utf-8"), str(CLI_GO_PATH), "exec")
        self.assertEqual(_unresolved_globals(code, known), set())

    def test_cli_py_shrunk_by_at_least_900_loc(self) -> None:
        cli_loc = len(CLI_PATH.read_text(encoding="utf-8").splitlines())
        reduction = PRE_SPLIT_CLI_LOC - cli_loc
        self.assertGreaterEqual(
            reduction,
            MIN_CLI_LOC_REDUCTION,
            f"expected cli.py to shrink by >= {MIN_CLI_LOC_REDUCTION} LOC (got {cli_loc} LOC, delta -{reduction})",
        )
        self.assertTrue(CLI_GO_PATH.is_file())

    def test_shadow_route_deleted_and_unreferenced_in_cli(self) -> None:
        self.assertFalse(SHADOW_ROUTE_PATH.exists(), "src/workro/shadow_route.py must be deleted")
        with self.assertRaises(ModuleNotFoundError):
            importlib.import_module("workro.shadow_route")
        cli_text = CLI_PATH.read_text(encoding="utf-8")
        self.assertNotIn("shadow_route", cli_text)
        self.assertNotIn("deferred_shadow_after_lock", cli_text)

    def test_atomic_writes_unified_via_sys_io(self) -> None:
        cli_text = CLI_PATH.read_text(encoding="utf-8")
        self.assertNotIn("tempfile.mkstemp", cli_text)
        self.assertGreaterEqual(cli_text.count("sys_io.atomic_write_bytes("), 2)

        with tempfile.TemporaryDirectory(prefix="workro-w4-atomic-") as tmp:
            state_dir = Path(tmp).resolve()
            snap = {"taken_at": "2026-12-30T00:00:00Z", "accounts": []}
            self.assertTrue(cli._persist_readings_snapshot(str(state_dir), snap))
            dest = state_dir / "readings-snapshot.json"
            self.assertTrue(dest.is_file())
            self.assertEqual(os.stat(dest).st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(dest.read_text(encoding="utf-8")), snap)
            # Failed snapshot carrying reason is never written.
            self.assertFalse(cli._persist_readings_snapshot(str(state_dir), {"reason": "unavailable"}))
            # Missing state_dir does not auto-create directory and fails closed cleanly.
            missing = state_dir / "does-not-exist"
            self.assertFalse(cli._persist_readings_snapshot(str(missing), snap))
            self.assertFalse(missing.exists())


class CliGoParityAndPatchTests(unittest.TestCase):
    def test_help_and_reexports_parity(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as caught:
            cli.main(["--help"])
        self.assertEqual(caught.exception.code, 0)
        help_text = buf.getvalue()
        self.assertIn("go", help_text)
        self.assertIn("split", help_text)

        for name in _REEXPORTED_SYMBOLS:
            with self.subTest(symbol=name):
                self.assertIs(getattr(cli, name), getattr(cli_go, name))

    def test_cli_monkeypatches_propagate_into_cli_go(self) -> None:
        with patch.object(cli, "_SCAN_LIMIT_S", 7):
            self.assertEqual(cli_go._cli_attr("_SCAN_LIMIT_S"), 7)
            with self.assertRaises(SystemExit) as caught:
                cli_go._end_scan(0, None)
            self.assertIn("7 seconds", str(caught.exception))

        with patch.object(cli, "_GO_BASE_FETCH_PAUSES_S", (0.0, 0.0)):
            self.assertEqual(cli_go._cli_attr("_GO_BASE_FETCH_PAUSES_S"), (0.0, 0.0))

        fake_scan = Mock()
        with patch.object(cli, "_scan_soon", fake_scan):
            args = Mock(resume=None, repo="example/repo", auto_resume=None)
            deps = cli._GoDeps(args, "/tmp/state", None, None, None, None)
            deps.scan()
            fake_scan.assert_called_once()

        with patch.object(cli, "_run_go", return_value=42) as fake_go:
            rc = cli.main(["go", "Ship change.", "--repo", "example/repo"])
            self.assertEqual(rc, 42)
            fake_go.assert_called_once()

        with patch.object(cli, "_run_split", return_value=17) as fake_split:
            rc = cli.main([
                "split", "/tmp/goal.md", "--repo", "example/repo",
                "--base-sha", "a" * 40, "--out", "/tmp/out",
            ])
            self.assertEqual(rc, 17)
            fake_split.assert_called_once()

    def test_go_deps_and_drive_failure_reason_parity(self) -> None:
        args = Mock(resume="run-xyz", repo="example/repo", auto_resume=None)
        deps_cli = cli._GoDeps(args, "/tmp/state-root", None, None, None, None)
        deps_go = cli_go._GoDeps(args, "/tmp/state-root", None, None, None, None)
        self.assertIs(type(deps_cli), type(deps_go))
        self.assertEqual(deps_cli.resume_command(), deps_go.resume_command())
        self.assertEqual(deps_cli.go_command("example/repo", "normal"), deps_go.go_command("example/repo", "normal"))
        self.assertEqual(
            cli._drive_failure_reason("workro-run: collect_timeout\n", 1, timeout_s=60),
            "collect_timeout (limit 60s)",
        )

    def test_drive_failure_reason_honors_cli_monkeypatches(self) -> None:
        with patch.object(cli, "_is_drive_timeout_reason", return_value=True) as fake_is_timeout, \
                patch.object(cli, "_format_timeout_limit", return_value="custom") as fake_fmt:
            reason = cli._drive_failure_reason("workro-run: plain_failure\n", 1, timeout_s=60)
        self.assertEqual(reason, "plain_failure (limit custom)")
        fake_is_timeout.assert_called_once_with("plain_failure")
        fake_fmt.assert_called_once_with(60)

        with patch.object(cli, "_SLOT_CLEANUP_SUFFIX", " custom cleanup"):
            reason = cli._drive_failure_reason(
                "workro-run: real_error\nworkro-run: ignored custom cleanup\n", 1
            )
        self.assertEqual(reason, "real_error")

    def test_cli_go_functions_dispatch_reexports_via_cli_attr(self) -> None:
        reexported = set(_REEXPORTED_SYMBOLS)
        code = compile(CLI_GO_PATH.read_text(encoding="utf-8"), str(CLI_GO_PATH), "exec")
        direct: set[tuple[str, str]] = set()

        def walk(obj: types.CodeType) -> None:
            for const in obj.co_consts:
                if isinstance(const, types.CodeType):
                    qual = getattr(const, "co_qualname", const.co_name)
                    for ins in dis.get_instructions(const):
                        if ins.opname == "LOAD_GLOBAL" and ins.argval in reexported:
                            direct.add((qual, ins.argval))
                    walk(const)

        walk(code)
        self.assertEqual(direct, set(), f"direct re-export loads bypass _cli_attr: {sorted(direct)}")


if __name__ == "__main__":
    unittest.main()
