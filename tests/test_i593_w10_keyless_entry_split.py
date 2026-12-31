"""Focused regression tests for the W10-1 keyless_entry / keyless_entry_writer split.

Verifies:
- Direct CLI invocation (`python3 scripts/vm/keyless_entry.py --help`) succeeds cleanly
  from outside the repo without mutating PYTHONPATH.
- Loading `scripts/vm/keyless_entry.py` via `importlib.util.spec_from_file_location`
  under arbitrary module names loads the sibling writer module cleanly without adding
  `scripts/vm` to `sys.path`, and re-exports every moved symbol.
- Monkeypatch facade parity: `mock.patch.object(ke, ...)` on helpers, constants, and
  module references is honored inside `keyless_entry_writer`, and concurrent loads under
  distinct module names stay isolated.
- Standalone `keyless_entry_writer._ke_attr` fallback to `sys.modules["keyless_entry"]`
  and `sys.modules["__main__"]`, plus explicit `_bind_facade(mod)` rebinding.
- Line-count regression guard confirming `scripts/vm/keyless_entry.py` stays < 2,750 LOC.

Zero cross-test imports; Python 3.9+ stdlib only.
"""

from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_VM_DIR = REPO_ROOT / "scripts" / "vm"
SHIM_PATH = SCRIPTS_VM_DIR / "keyless_entry.py"
WRITER_PATH = SCRIPTS_VM_DIR / "keyless_entry_writer.py"

MOVED_SYMBOLS = (
    "_parse_job_id",
    "_valid_remote_root",
    "_emit_run_result",
    "_decode_job_wait",
    "_classify_job_wait",
    "_successful_exec",
    "_verified_cli",
    "_read_writer_key",
    "_write_writer_key",
    "_claude_job",
    "_scan_git_tree_blobs",
    "_WRITER_FAIL_FLAGS",
    "_format_writer_failure_reason",
    "_REQUIRED_WRITER_REPORT_KEYS",
    "_OPTIONAL_WRITER_REPORT_KEYS",
    "_scan_writer_return",
    "_resolve_report_identity",
    "_run_writer_mode",
    "_writer_inputs_valid",
    "_REMOTE_CLAUDE_PROBE_PY",
    "_REMOTE_WRITE_KEY_PY",
    "_REMOTE_REMOVE_KEY_PY",
    "_REMOTE_CLAUDE_START",
    "_REMOTE_WRITER_CLEANUP_PY",
)


def _load_module(path: Path, name: str) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class KeylessEntrySplitRegressionTests(unittest.TestCase):
    """Verify dual invocation, facade re-exports, monkeypatch parity, and LOC budget."""

    def test_direct_cli_invocation_help_runs_cleanly_without_import_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="w10-1-cli-") as raw_tmp:
            cwd = Path(os.path.realpath(raw_tmp))
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            proc = subprocess.run(
                [sys.executable, str(SHIM_PATH), "--help"],
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 2, f"stderr={proc.stderr!r}")
            self.assertEqual(proc.stderr, "")
            self.assertEqual(json.loads(proc.stdout.strip()), {"status": "denied", "reason": "invalid_args"})

    def test_spec_from_file_location_reexports_all_moved_symbols_without_sys_path_mutation(self) -> None:
        vm_dir_str = str(SCRIPTS_VM_DIR.resolve())
        before_has_vm_dir = vm_dir_str in sys.path
        custom_name = "workro_w10_1_custom_ke_mod"
        ke = _load_module(SHIM_PATH, custom_name)
        try:
            if not before_has_vm_dir:
                self.assertNotIn(vm_dir_str, sys.path)
            writer = ke._WRITER_MOD
            self.assertEqual(Path(writer.__file__).resolve(), WRITER_PATH.resolve())
            for name in MOVED_SYMBOLS:
                self.assertTrue(hasattr(ke, name), f"missing re-export {name!r} on keyless_entry")
                self.assertTrue(hasattr(writer, name), f"missing definition {name!r} on keyless_entry_writer")
                self.assertIs(getattr(ke, name), getattr(writer, name), f"identity mismatch for {name!r}")
        finally:
            sys.modules.pop(f"{custom_name}._writer", None)

    def test_monkeypatch_facade_parity_helpers_and_constants(self) -> None:
        custom_name = "workro_w10_1_patch_parity"
        ke = _load_module(SHIM_PATH, custom_name)
        try:
            # 1. Constant override on facade (`_WRITER_FAIL_FLAGS`) is honored by `_format_writer_failure_reason`.
            with mock.patch.object(ke, "_WRITER_FAIL_FLAGS", ("custom_flag",)):
                reason = ke._format_writer_failure_reason({"exit_code": 7, "custom_flag": True, "timed_out": True})
                self.assertEqual(reason, "vm_writer_failed:exit=7,custom_flag")

            # 2. Constant override on facade (`_JOB_ID_RE`) is honored by `_parse_job_id`.
            with mock.patch.object(ke, "_JOB_ID_RE", re.compile(r"^ONLY_[0-9]+$")):
                self.assertEqual(ke._parse_job_id(b"ONLY_42\n"), "ONLY_42")
                self.assertIsNone(ke._parse_job_id(b"job-normal\n"))

            # 3. Helper override on facade (`_emit`) is honored by `_emit_run_result`.
            captured = []
            with mock.patch.object(ke, "_emit", side_effect=lambda payload, code: (captured.append((payload, code)) or 99)):
                rc = ke._emit_run_result(status="exited", exit_code=0, stdout="ok")
                self.assertEqual(rc, 99)
                self.assertEqual(len(captured), 1)
                self.assertEqual(captured[0][0]["status"], "exited")
                self.assertEqual(captured[0][0]["stdout"], "ok")

            # 4. Helper override on facade (`resolve_vm_writer_observed_identity`) is honored by `_resolve_report_identity`.
            with mock.patch.object(
                ke, "resolve_vm_writer_observed_identity", return_value=("patched-model", "patched-family", None)
            ):
                m, fam, err = ke._resolve_report_identity({"assistant_model_seen": True, "actual_model": "any"})
                self.assertEqual((m, fam, err), ("patched-model", "patched-family", None))

            # 5. Helper override on facade (`_format_writer_failure_reason`) is honored by `_scan_writer_return`.
            with tempfile.TemporaryDirectory(prefix="w10-1-scan-") as raw_tmp:
                stage = Path(os.path.realpath(raw_tmp)) / "stage"
                stage.mkdir()
                key = bytearray(b"k" * 48)
                report = {
                    "writer_status_read": True,
                    "key_hit": False,
                    "output_b64": [base64.b64encode(b"").decode("ascii"), base64.b64encode(b"").decode("ascii")],
                    "patch_b64": "",
                }
                failed_result = {"status": "exited", "exit_code": 9}
                with mock.patch.object(ke, "_format_writer_failure_reason", return_value="patched_reason"):
                    tree, err = ke._scan_writer_return(str(stage), failed_result, report, key, time.monotonic() + 10.0)
                    self.assertIsNone(tree)
                    self.assertEqual(err, "patched_reason")

            # 6. Helper & constant overrides (`_run_provider`, `_emit_run_err`, `JOB_WAIT_CHUNK_S`) honored in `_run_writer_mode`.
            seen_argv = []
            emitted_errs = []
            cleared = []

            def fake_run_provider(argv, **kwargs):
                seen_argv.append(list(argv))
                action = argv[2]
                if action == "exec-json" and len(seen_argv) == 1:
                    payload = {"status": "exited", "exit_code": 0, "stdout": json.dumps({"root": "/tmp/workro-run-w10"})}
                    return 0, json.dumps(payload).encode("utf-8"), None
                if action == "job-start":
                    return 0, b"job-w10-1\n", None
                if action == "job-wait":
                    return 0, json.dumps({"job_id": "job-w10-1", "status": "exited", "exit_code": 0}).encode("utf-8"), None
                if action == "exec-json":
                    # Return malformed patch output to trigger _emit_run_err cleanly.
                    payload = {"status": "exited", "exit_code": 0, "stdout": "not-json"}
                    return 0, json.dumps(payload).encode("utf-8"), None
                return 1, b"{}", "unexpected"

            args = argparse.Namespace(writer_config=None, suite_cmd="true")
            with mock.patch.object(ke, "_run_provider", side_effect=fake_run_provider), \
                    mock.patch.object(ke, "JOB_WAIT_CHUNK_S", 7), \
                    mock.patch.object(
                        ke, "_emit_run_err", side_effect=lambda code, rc, **kw: (emitted_errs.append((code, rc, kw)) or rc)
                    ):
                rc = ke._run_writer_mode(
                    args=args,
                    writer_cmd="true",
                    provider_cmd="/bin/true",
                    pid="fake",
                    vm_id="vm-w10",
                    remote_tar="/tmp/workro-w10.tar",
                    deadline=time.monotonic() + 30.0,
                    suite_timeout=30,
                    clear_run_claim=lambda: cleared.append(True),
                    record_cooldown_and_clear_claim=lambda *a, **kw: 3,
                )
            self.assertEqual(rc, 4)
            wait_calls = [argv for argv in seen_argv if len(argv) >= 6 and argv[2] == "job-wait"]
            self.assertEqual(len(wait_calls), 1)
            self.assertEqual(wait_calls[0][5], "7")
            self.assertEqual(emitted_errs[0][0], "malformed_patch_output")
        finally:
            sys.modules.pop(f"{custom_name}._writer", None)

    def test_independent_loads_stay_isolated_for_monkeypatching(self) -> None:
        name_a = "workro_w10_1_iso_a"
        name_b = "workro_w10_1_iso_b"
        ke_a = _load_module(SHIM_PATH, name_a)
        ke_b = _load_module(SHIM_PATH, name_b)
        try:
            with mock.patch.object(ke_a, "_WRITER_FAIL_FLAGS", ("alpha_only",)):
                self.assertEqual(
                    ke_a._format_writer_failure_reason({"exit_code": 1, "alpha_only": True, "timed_out": True}),
                    "vm_writer_failed:exit=1,alpha_only",
                )
                self.assertEqual(
                    ke_b._format_writer_failure_reason({"exit_code": 1, "alpha_only": True, "timed_out": True}),
                    "vm_writer_failed:exit=1,timed_out",
                )
        finally:
            sys.modules.pop(f"{name_a}._writer", None)
            sys.modules.pop(f"{name_b}._writer", None)

    def test_standalone_writer_bind_facade_and_sys_modules_fallback(self) -> None:
        writer = _load_module(WRITER_PATH, "workro_w10_1_standalone_writer")
        # 1. Explicit `_bind_facade(mod)` resolves against the bound module.
        fake_facade = types.SimpleNamespace(_WRITER_FAIL_FLAGS=("bound_flag",))
        writer._bind_facade(fake_facade)
        self.assertEqual(
            writer._format_writer_failure_reason({"exit_code": 3, "bound_flag": True}),
            "vm_writer_failed:exit=3,bound_flag",
        )
        # 2. Clearing `_bind_facade(None)` falls back to `sys.modules["keyless_entry"]`.
        writer._bind_facade(None)
        fake_ke_mod = types.ModuleType("keyless_entry")
        fake_ke_mod._WRITER_FAIL_FLAGS = ("sysmod_flag",)
        with mock.patch.dict(sys.modules, {"keyless_entry": fake_ke_mod}):
            self.assertEqual(
                writer._format_writer_failure_reason({"exit_code": 5, "sysmod_flag": True}),
                "vm_writer_failed:exit=5,sysmod_flag",
            )

    def test_keyless_entry_line_count_regression_guard(self) -> None:
        ke_lines = len(SHIM_PATH.read_text(encoding="utf-8").splitlines())
        writer_lines = len(WRITER_PATH.read_text(encoding="utf-8").splitlines())
        self.assertLess(ke_lines, 2750, f"scripts/vm/keyless_entry.py must stay < 2,750 LOC (got {ke_lines})")
        self.assertGreater(writer_lines, 900, f"scripts/vm/keyless_entry_writer.py unexpectedly small ({writer_lines})")


if __name__ == "__main__":
    unittest.main()
