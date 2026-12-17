"""Unit tests for workro.mobile_autosana using synthetic fixtures and runner stubs."""

from __future__ import annotations

import builtins
from dataclasses import FrozenInstanceError
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from typing import Optional, Tuple
import unittest
from unittest import mock

from workro.mobile_autosana import (
    EXIT_CODE_REASONS,
    MAX_OUTPUT_BYTES,
    MAX_TIMEOUT_S,
    MobileAcceptResult,
    RUNNER_ENV_VAR,
    URL_REDACTED_PLACEHOLDER,
    contains_http_url,
    persist_result,
    run_mobile_acceptance,
    serialize_result,
)

SYNTHETIC_KEY_SENTINEL = "synthetic-placeholder-key-do-not-read"


class TestMobileAutosana(unittest.TestCase):
    def setUp(self) -> None:
        self._raw_tmp = tempfile.TemporaryDirectory()
        # Resolve symlinks on the temp root (macOS temp dirs sit under a symlink).
        self.tmp_dir = Path(os.path.realpath(self._raw_tmp.name))
        self.home_dir = self.tmp_dir / "home"
        self.sub_tmp = self.tmp_dir / "tmp"
        self.home_dir.mkdir(mode=0o700)
        self.sub_tmp.mkdir(mode=0o700)

        self.base_env = {
            "HOME": str(self.home_dir),
            "TMPDIR": str(self.sub_tmp),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        }

        self.key_file = self.tmp_dir / "synthetic.key"
        self.key_file.write_text(SYNTHETIC_KEY_SENTINEL + "\n", encoding="utf-8")
        os.chmod(self.key_file, 0o600)

        self.valid_policy = {
            "local_only": False,
            "data_level": "normal",
            "allow_mobile_autosana": True,
        }

    def tearDown(self) -> None:
        # Ensure temp files remain removable even if a test changed permissions.
        for entry in self.tmp_dir.rglob("*"):
            if not entry.is_symlink():
                try:
                    os.chmod(entry, 0o700 if entry.is_dir() else 0o600)
                except OSError:
                    pass
        self._raw_tmp.cleanup()

    def _write_stub(
        self,
        name: str,
        *,
        exit_code: int = 0,
        stdout_lines: Tuple[str, ...] = (),
        stderr_lines: Tuple[str, ...] = (),
        mode: int = 0o700,
        block_forever: bool = False,
        spawn_blocking_child: bool = False,
        touch_marker: Optional[Path] = None,
        record_argv_path: Optional[Path] = None,
    ) -> Path:
        py_script = self.tmp_dir / f"{name}.py"
        config_path = self.tmp_dir / f"{name}.cfg.json"
        config_path.write_text(
            json.dumps({
                "exit_code": exit_code,
                "stdout_lines": list(stdout_lines),
                "stderr_lines": list(stderr_lines),
                "block_forever": block_forever,
                "spawn_blocking_child": spawn_blocking_child,
                "touch_marker": str(touch_marker) if touch_marker is not None else None,
                "record_argv_path": str(record_argv_path) if record_argv_path is not None else None,
            }),
            encoding="utf-8",
        )
        py_script.write_text(
            "\n".join([
                "import json, select, subprocess, sys",
                "from pathlib import Path",
                f"cfg = json.loads(Path({str(config_path)!r}).read_text(encoding='utf-8'))",
                "if cfg['touch_marker']:",
                "    Path(cfg['touch_marker']).write_text('ran\\n', encoding='utf-8')",
                "if cfg['record_argv_path']:",
                "    Path(cfg['record_argv_path']).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')",
                "for line in cfg['stderr_lines']:",
                "    sys.stderr.write(line + '\\n')",
                "sys.stderr.flush()",
                "for line in cfg['stdout_lines']:",
                "    sys.stdout.write(line + '\\n')",
                "sys.stdout.flush()",
                "if cfg['spawn_blocking_child']:",
                "    subprocess.Popen([sys.executable, '-I', '-B', '-c', 'import select; select.select([], [], [])'])",
                "if cfg['block_forever']:",
                "    select.select([], [], [])",
                "sys.exit(int(cfg['exit_code']))",
            ]) + "\n",
            encoding="utf-8",
        )
        wrapper = self.tmp_dir / name
        wrapper.write_text(
            "#!/bin/sh\n"
            f"exec {shlex.quote(sys.executable)} -I -B {shlex.quote(str(py_script))} \"$@\"\n",
            encoding="utf-8",
        )
        os.chmod(wrapper, mode)
        return wrapper

    def _assert_refused_without_subprocess(
        self,
        *,
        expected_reason: str,
        repo_policy=None,
        api_key_path=None,
        runner_path=None,
        runner_args=(),
        timeout_s: float = 5.0,
        env=None,
        marker: Optional[Path] = None,
    ) -> MobileAcceptResult:
        with mock.patch(
            "workro.mobile_autosana.subprocess.Popen",
            side_effect=AssertionError("Popen must not be called"),
        ) as popen_mock:
            with mock.patch(
                "workro.mobile_autosana.subprocess.run",
                side_effect=AssertionError("run must not be called"),
            ) as run_mock:
                result = run_mobile_acceptance(
                    self.valid_policy if repo_policy is None else repo_policy,
                    self.key_file if api_key_path is None else api_key_path,
                    runner_path=runner_path,
                    runner_args=runner_args,
                    timeout_s=timeout_s,
                    env=self.base_env if env is None else env,
                )
        popen_mock.assert_not_called()
        run_mock.assert_not_called()
        if marker is not None:
            self.assertFalse(marker.exists(), "stub must never have executed")
        self.assertFalse(result.passed)
        self.assertTrue(result.refused)
        self.assertIsNone(result.exit_code)
        self.assertEqual(result.reason, expected_reason)
        return result

    def test_pass_path_explicit_runner_and_frozen_result(self) -> None:
        argv_record = self.tmp_dir / "recorded_argv.json"
        summary = {
            "verdict": "pass",
            "passed": 3,
            "failed": 0,
            "error": 0,
            "actions": 14,
            "run_status": "completed",
        }
        stub = self._write_stub(
            "autosana-pass.sh",
            exit_code=0,
            stdout_lines=(
                "preflight log line",
                json.dumps(summary),
                "   ",
            ),
            record_argv_path=argv_record,
        )
        # Verify shell=False and argv list are passed to subprocess.Popen, and shell
        # metacharacters remain literal argv tokens.
        tricky_arg = "--note=; echo should-not-run && touch nope"
        observed_calls = []
        real_popen = subprocess.Popen

        def spy_popen(args, *pargs, **kwargs):
            observed_calls.append((args, kwargs))
            return real_popen(args, *pargs, **kwargs)

        with mock.patch("workro.mobile_autosana.subprocess.Popen", side_effect=spy_popen):
            result = run_mobile_acceptance(
                self.valid_policy,
                self.key_file,
                runner_path=stub,
                runner_args=("--flow", "smoke", tricky_arg),
                timeout_s=10.0,
                env=self.base_env,
            )
        self.assertEqual(len(observed_calls), 1)
        called_argv, called_kwargs = observed_calls[0]
        self.assertIsInstance(called_argv, list)
        self.assertEqual(called_argv, [str(stub), "--flow", "smoke", tricky_arg])
        self.assertIs(called_kwargs.get("shell"), False)
        self.assertTrue(result.passed)
        self.assertFalse(result.refused)
        self.assertFalse(result.timed_out)
        self.assertEqual(result.reason, "pass")
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.verdict, "pass")
        self.assertEqual(result.passed_count, 3)
        self.assertEqual(result.failed_count, 0)
        self.assertEqual(result.error_count, 0)
        self.assertEqual(result.actions, 14)
        self.assertEqual(result.run_status, "completed")
        self.assertEqual(result.urls_stripped, 0)
        self.assertEqual(json.loads(argv_record.read_text(encoding="utf-8")), ["--flow", "smoke", tricky_arg])

        with self.assertRaises(FrozenInstanceError):
            result.passed = False  # type: ignore[misc]
        with self.assertRaises(TypeError):
            result.summary["verdict"] = "tampered"  # type: ignore[index]

    def test_pass_path_via_env_var(self) -> None:
        stub = self._write_stub(
            "autosana-env.sh",
            exit_code=0,
            stdout_lines=(json.dumps({"verdict": "pass", "passed": 1, "failed": 0, "error": 0}),),
        )
        env = dict(self.base_env)
        env[RUNNER_ENV_VAR] = str(stub)
        result = run_mobile_acceptance(
            self.valid_policy,
            self.key_file,
            timeout_s=10.0,
            env=env,
        )
        self.assertTrue(result.passed)
        self.assertEqual(result.reason, "pass")
        self.assertEqual(result.exit_code, 0)

    def test_api_key_file_is_never_opened_or_read(self) -> None:
        stub = self._write_stub(
            "autosana-no-key-read.sh",
            exit_code=0,
            stdout_lines=(json.dumps({"verdict": "pass", "passed": 1, "failed": 0, "error": 0}),),
        )
        key_resolved = os.path.realpath(str(self.key_file))
        real_open = builtins.open
        real_os_open = os.open

        def guarded_open(file, *args, **kwargs):
            if isinstance(file, (str, bytes, os.PathLike)) and os.path.realpath(os.fsdecode(file)) == key_resolved:
                raise AssertionError("adapter must never open the API key file")
            return real_open(file, *args, **kwargs)

        def guarded_os_open(path, *args, **kwargs):
            if isinstance(path, (str, bytes, os.PathLike)) and os.path.realpath(os.fsdecode(path)) == key_resolved:
                raise AssertionError("adapter must never os.open the API key file")
            return real_os_open(path, *args, **kwargs)

        with mock.patch.object(builtins, "open", side_effect=guarded_open):
            with mock.patch.object(os, "open", side_effect=guarded_os_open):
                result = run_mobile_acceptance(
                    self.valid_policy,
                    self.key_file,
                    runner_path=stub,
                    timeout_s=10.0,
                    env=self.base_env,
                )
        self.assertTrue(result.passed)
        self.assertNotIn(SYNTHETIC_KEY_SENTINEL, serialize_result(result))

    def test_exit_codes_1_through_7_are_never_pass(self) -> None:
        for code in range(1, 8):
            with self.subTest(exit_code=code):
                # Even if stdout claims pass/0/0, any non-zero exit must never pass.
                stub = self._write_stub(
                    f"autosana-rc-{code}.sh",
                    exit_code=code,
                    stdout_lines=(json.dumps({
                        "verdict": "pass",
                        "passed": 2,
                        "failed": 0,
                        "error": 0,
                        "run_status": f"code_{code}",
                    }),),
                )
                result = run_mobile_acceptance(
                    self.valid_policy,
                    self.key_file,
                    runner_path=stub,
                    timeout_s=10.0,
                    env=self.base_env,
                )
                self.assertFalse(result.passed)
                self.assertFalse(result.refused)
                self.assertFalse(result.timed_out)
                self.assertEqual(result.exit_code, code)
                self.assertEqual(result.reason, EXIT_CODE_REASONS[code])

    def test_unknown_exit_code(self) -> None:
        for code in (8, 42):
            with self.subTest(exit_code=code):
                stub = self._write_stub(
                    f"autosana-unknown-{code}.sh",
                    exit_code=code,
                    stdout_lines=("unexpected exit",),
                )
                result = run_mobile_acceptance(
                    self.valid_policy,
                    self.key_file,
                    runner_path=stub,
                    timeout_s=10.0,
                    env=self.base_env,
                )
                self.assertFalse(result.passed)
                self.assertEqual(result.exit_code, code)
                self.assertEqual(result.reason, "unknown_exit_code")
                self.assertIsNone(result.summary)

    def test_bad_json_on_exit_zero(self) -> None:
        cases = [
            ("empty", ()),
            ("whitespace", ("   ", "\t")),
            ("truncated", ('{"verdict": "pass"',)),
            ("list_not_object", ('["pass", 0, 0]',)),
            ("scalar", ("42",)),
            ("duplicate_keys", ('{"verdict": "fail", "verdict": "pass", "failed": 0, "error": 0}',)),
            ("nan_value", ('{"verdict": "pass", "failed": 0, "error": 0, "score": NaN}',)),
        ]
        for label, lines in cases:
            with self.subTest(case=label):
                stub = self._write_stub(
                    f"autosana-badjson-{label}.sh",
                    exit_code=0,
                    stdout_lines=lines,
                )
                result = run_mobile_acceptance(
                    self.valid_policy,
                    self.key_file,
                    runner_path=stub,
                    timeout_s=10.0,
                    env=self.base_env,
                )
                self.assertFalse(result.passed)
                self.assertEqual(result.exit_code, 0)
                self.assertEqual(result.reason, "invalid_summary_json")
                self.assertIsNone(result.summary)

    def test_verdict_mismatch_on_exit_zero(self) -> None:
        cases = [
            ("verdict_fail", {"verdict": "fail", "passed": 1, "failed": 0, "error": 0}),
            ("failed_nonzero", {"verdict": "pass", "passed": 1, "failed": 1, "error": 0}),
            ("error_nonzero", {"verdict": "pass", "passed": 1, "failed": 0, "error": 1}),
            ("bool_failed", {"verdict": "pass", "passed": 1, "failed": False, "error": 0}),
            ("bool_error", {"verdict": "pass", "passed": 1, "failed": 0, "error": False}),
            ("missing_failed", {"verdict": "pass", "passed": 1, "error": 0}),
            ("missing_error", {"verdict": "pass", "passed": 1, "failed": 0}),
            ("missing_verdict", {"passed": 1, "failed": 0, "error": 0}),
        ]
        for label, payload in cases:
            with self.subTest(case=label):
                stub = self._write_stub(
                    f"autosana-mismatch-{label}.sh",
                    exit_code=0,
                    stdout_lines=(json.dumps(payload),),
                )
                result = run_mobile_acceptance(
                    self.valid_policy,
                    self.key_file,
                    runner_path=stub,
                    timeout_s=10.0,
                    env=self.base_env,
                )
                self.assertFalse(result.passed)
                self.assertEqual(result.exit_code, 0)
                self.assertEqual(result.reason, "verdict_mismatch")

    def test_timeout_returns_structured_failure_and_cleans_process_group(self) -> None:
        stub = self._write_stub(
            "autosana-hang.sh",
            exit_code=0,
            block_forever=True,
            spawn_blocking_child=True,
        )
        result = run_mobile_acceptance(
            self.valid_policy,
            self.key_file,
            runner_path=stub,
            timeout_s=0.15,
            env=self.base_env,
        )
        self.assertFalse(result.passed)
        self.assertTrue(result.timed_out)
        self.assertFalse(result.refused)
        self.assertIsNone(result.exit_code)
        self.assertEqual(result.reason, "runner_timeout")

    def test_url_stripping_in_result_and_persistence(self) -> None:
        summary_with_urls = {
            "verdict": "pass",
            "passed": 2,
            "failed": 0,
            "error": 0,
            "actions": 5,
            "run_status": "done see https://example.invalid/runs/99?k=v",
            "report_url": "https://example.invalid/report/1",
            "notes": [
                "plain note",
                "shot at http://example.invalid/shot.png (ok)",
                "upper HTTPS://EXAMPLE.INVALID/DEEP/PATH",
            ],
            "nested": {
                "https://example.invalid/key": "value with http://example.invalid/inline",
            },
        }
        stub = self._write_stub(
            "autosana-urls.sh",
            exit_code=0,
            stdout_lines=(json.dumps(summary_with_urls),),
        )
        result = run_mobile_acceptance(
            self.valid_policy,
            self.key_file,
            runner_path=stub,
            timeout_s=10.0,
            env=self.base_env,
        )
        self.assertTrue(result.passed)
        self.assertEqual(result.reason, "pass")
        self.assertEqual(result.urls_stripped, 6)
        self.assertIn(URL_REDACTED_PLACEHOLDER, result.run_status or "")
        self.assertFalse(contains_http_url(result.summary))
        self.assertFalse(contains_http_url(result.to_dict()))

        serialized = serialize_result(result)
        self.assertNotIn("http://", serialized.lower())
        self.assertNotIn("https://", serialized.lower())
        self.assertNotIn("example.invalid", serialized.lower())

        out_file = self.tmp_dir / "persisted.json"
        persist_result(out_file, result)
        disk_text = out_file.read_text(encoding="utf-8")
        self.assertNotIn("http://", disk_text.lower())
        self.assertNotIn("https://", disk_text.lower())
        self.assertNotIn("example.invalid", disk_text.lower())

        # Direct construction containing an http/https URL is rejected fail-closed.
        with self.assertRaises(ValueError):
            MobileAcceptResult(
                passed=True,
                reason="pass",
                summary={"link": "https://example.invalid/forbidden"},
            )

        # Persisting through a symlink target is rejected.
        sym_dest = self.tmp_dir / "persisted-link.json"
        os.symlink(out_file, sym_dest)
        with self.assertRaises(ValueError):
            persist_result(sym_dest, result)

        # JSON-escaped URLs and URLs on non-zero exit codes are also stripped.
        escaped_line = (
            '{"verdict": "fail", "passed": 0, "failed": 1, "error": 0, '
            '"report_url": "https:\\/\\/example.invalid\\/escaped\\/1"}'
        )
        fail_stub = self._write_stub(
            "autosana-fail-url.sh",
            exit_code=1,
            stdout_lines=(escaped_line,),
        )
        fail_result = run_mobile_acceptance(
            self.valid_policy,
            self.key_file,
            runner_path=fail_stub,
            timeout_s=10.0,
            env=self.base_env,
        )
        self.assertFalse(fail_result.passed)
        self.assertEqual(fail_result.reason, "flow_failed")
        self.assertEqual(fail_result.urls_stripped, 1)
        self.assertFalse(contains_http_url(fail_result.to_dict()))
        self.assertNotIn("example.invalid", serialize_result(fail_result))

    def test_refuse_local_only(self) -> None:
        marker = self.tmp_dir / "marker-local-only"
        stub = self._write_stub("autosana-local-only.sh", touch_marker=marker)
        for bad_policy in (
            {"local_only": True, "data_level": "normal", "allow_mobile_autosana": True},
            {"data_level": "normal", "allow_mobile_autosana": True},
            {"local_only": 0, "data_level": "normal", "allow_mobile_autosana": True},
            {"local_only": "false", "data_level": "normal", "allow_mobile_autosana": True},
        ):
            with self.subTest(policy=bad_policy):
                self._assert_refused_without_subprocess(
                    expected_reason="policy_local_only",
                    repo_policy=bad_policy,
                    runner_path=stub,
                    marker=marker,
                )

    def test_refuse_restricted_data_level(self) -> None:
        marker = self.tmp_dir / "marker-restricted"
        stub = self._write_stub("autosana-restricted.sh", touch_marker=marker)
        for bad_policy in (
            {"local_only": False, "data_level": "restricted", "allow_mobile_autosana": True},
            {"local_only": False, "data_level": "phi", "allow_mobile_autosana": True},
            {"local_only": False, "data_level": "local_only", "allow_mobile_autosana": True},
            {"local_only": False, "allow_mobile_autosana": True},
            {"local_only": False, "data_level": None, "allow_mobile_autosana": True},
            {"local_only": False, "data_level": "normal", "repo_class": "phi", "allow_mobile_autosana": True},
        ):
            with self.subTest(policy=bad_policy):
                self._assert_refused_without_subprocess(
                    expected_reason="policy_restricted_data",
                    repo_policy=bad_policy,
                    runner_path=stub,
                    marker=marker,
                )

    def test_refuse_opt_in_missing(self) -> None:
        marker = self.tmp_dir / "marker-optin"
        stub = self._write_stub("autosana-optin.sh", touch_marker=marker)
        for bad_policy in (
            {"local_only": False, "data_level": "normal"},
            {"local_only": False, "data_level": "normal", "allow_mobile_autosana": False},
            {"local_only": False, "data_level": "normal", "allow_mobile_autosana": 1},
            {"local_only": False, "data_level": "normal", "allow_mobile_autosana": "true"},
        ):
            with self.subTest(policy=bad_policy):
                self._assert_refused_without_subprocess(
                    expected_reason="policy_opt_in_missing",
                    repo_policy=bad_policy,
                    runner_path=stub,
                    marker=marker,
                )

    def test_refuse_invalid_policy_type(self) -> None:
        stub = self._write_stub("autosana-badpol.sh")
        self._assert_refused_without_subprocess(
            expected_reason="policy_invalid",
            repo_policy="not-a-mapping",
            runner_path=stub,
        )

    def test_refuse_runner_missing(self) -> None:
        # Unset argument and unset env var.
        self._assert_refused_without_subprocess(
            expected_reason="runner_missing",
            runner_path=None,
            env=self.base_env,
        )
        # Nonexistent explicit path.
        self._assert_refused_without_subprocess(
            expected_reason="runner_missing",
            runner_path=self.tmp_dir / "does-not-exist.sh",
        )
        # Explicit empty runner_path must not silently fall back to env var.
        stub = self._write_stub("autosana-env-fallback-block.sh")
        env = dict(self.base_env)
        env[RUNNER_ENV_VAR] = str(stub)
        self._assert_refused_without_subprocess(
            expected_reason="runner_missing",
            runner_path="",
            env=env,
        )

    def test_refuse_runner_symlink(self) -> None:
        marker = self.tmp_dir / "marker-symlink"
        target = self._write_stub("autosana-real.sh", touch_marker=marker)
        sym = self.tmp_dir / "autosana-link.sh"
        os.symlink(target, sym)
        self._assert_refused_without_subprocess(
            expected_reason="runner_symlink",
            runner_path=sym,
            marker=marker,
        )

        # Dangling symlink must also be refused as symlink.
        dangling = self.tmp_dir / "autosana-dangling.sh"
        os.symlink(self.tmp_dir / "nonexistent-target.sh", dangling)
        self._assert_refused_without_subprocess(
            expected_reason="runner_symlink",
            runner_path=dangling,
        )

    def test_refuse_runner_not_regular_file(self) -> None:
        dir_runner = self.tmp_dir / "runner-dir"
        dir_runner.mkdir(mode=0o755)
        self._assert_refused_without_subprocess(
            expected_reason="runner_not_regular_file",
            runner_path=dir_runner,
        )

    def test_refuse_runner_world_writable(self) -> None:
        marker = self.tmp_dir / "marker-world-writable"
        for mode in (0o777, 0o757):
            with self.subTest(mode=oct(mode)):
                stub = self._write_stub(
                    f"autosana-ww-{mode:o}.sh",
                    mode=mode,
                    touch_marker=marker,
                )
                self._assert_refused_without_subprocess(
                    expected_reason="runner_world_writable",
                    runner_path=stub,
                    marker=marker,
                )

    def test_refuse_runner_non_executable(self) -> None:
        marker = self.tmp_dir / "marker-noexec"
        for mode in (0o600, 0o644):
            with self.subTest(mode=oct(mode)):
                stub = self._write_stub(
                    f"autosana-noexec-{mode:o}.sh",
                    mode=mode,
                    touch_marker=marker,
                )
                self._assert_refused_without_subprocess(
                    expected_reason="runner_not_executable",
                    runner_path=stub,
                    marker=marker,
                )

    def test_refuse_api_key_missing(self) -> None:
        marker = self.tmp_dir / "marker-key-missing"
        stub = self._write_stub("autosana-key-missing.sh", touch_marker=marker)
        for bad_key in ("", self.tmp_dir / "missing.key"):
            with self.subTest(key=bad_key):
                self._assert_refused_without_subprocess(
                    expected_reason="api_key_missing",
                    api_key_path=bad_key,
                    runner_path=stub,
                    marker=marker,
                )
        with mock.patch("workro.mobile_autosana.subprocess.Popen", side_effect=AssertionError("Popen must not be called")):
            result = run_mobile_acceptance(
                self.valid_policy,
                None,
                runner_path=stub,
                env=self.base_env,
            )
        self.assertFalse(result.passed)
        self.assertTrue(result.refused)
        self.assertEqual(result.reason, "api_key_missing")

    def test_refuse_api_key_bad_mode_including_0644(self) -> None:
        marker = self.tmp_dir / "marker-key-mode"
        stub = self._write_stub("autosana-key-mode.sh", touch_marker=marker)
        for bad_mode in (0o644, 0o640, 0o660, 0o400, 0o700):
            with self.subTest(mode=oct(bad_mode)):
                bad_key = self.tmp_dir / f"key-{bad_mode:o}.key"
                bad_key.write_text(SYNTHETIC_KEY_SENTINEL + "\n", encoding="utf-8")
                os.chmod(bad_key, bad_mode)
                self._assert_refused_without_subprocess(
                    expected_reason="api_key_bad_mode",
                    api_key_path=bad_key,
                    runner_path=stub,
                    marker=marker,
                )

    def test_refuse_api_key_symlink(self) -> None:
        marker = self.tmp_dir / "marker-key-symlink"
        stub = self._write_stub("autosana-key-symlink.sh", touch_marker=marker)
        sym_key = self.tmp_dir / "key-link.key"
        os.symlink(self.key_file, sym_key)
        self._assert_refused_without_subprocess(
            expected_reason="api_key_symlink",
            api_key_path=sym_key,
            runner_path=stub,
            marker=marker,
        )

    def test_refuse_api_key_not_regular_file(self) -> None:
        marker = self.tmp_dir / "marker-key-dir"
        stub = self._write_stub("autosana-key-dir.sh", touch_marker=marker)
        key_dir = self.tmp_dir / "key-dir"
        key_dir.mkdir(mode=0o600)
        os.chmod(key_dir, 0o600)
        self._assert_refused_without_subprocess(
            expected_reason="api_key_not_regular_file",
            api_key_path=key_dir,
            runner_path=stub,
            marker=marker,
        )

    def test_refuse_invalid_timeout_and_args(self) -> None:
        stub = self._write_stub("autosana-bad-params.sh")
        for bad_timeout in (0, -1, float("nan"), float("inf"), True, MAX_TIMEOUT_S + 1):
            with self.subTest(timeout=bad_timeout):
                self._assert_refused_without_subprocess(
                    expected_reason="invalid_timeout",
                    runner_path=stub,
                    timeout_s=bad_timeout,  # type: ignore[arg-type]
                )
        for bad_args in ("--single-string", ("ok", "bad\x00arg")):
            with self.subTest(args=bad_args):
                self._assert_refused_without_subprocess(
                    expected_reason="invalid_args",
                    runner_path=stub,
                    runner_args=bad_args,  # type: ignore[arg-type]
                )

    def _write_raw_stdout_stub(
        self,
        dest: Path,
        *,
        stdout_bytes: bytes,
        exit_code: int = 0,
        mode: int = 0o700,
        touch_marker: Optional[Path] = None,
    ) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload_file = dest.parent / f".{dest.name}.stdout.bin"
        payload_file.write_bytes(stdout_bytes)
        py_script = dest.parent / f".{dest.name}.py"
        marker_code = (
            f"Path({str(touch_marker)!r}).write_text('ran\\n', encoding='utf-8')\n"
            if touch_marker is not None
            else ""
        )
        py_script.write_text(
            "import sys\n"
            "from pathlib import Path\n"
            f"{marker_code}"
            f"sys.stdout.buffer.write(Path({str(payload_file)!r}).read_bytes())\n"
            "sys.stdout.buffer.flush()\n"
            f"sys.exit({int(exit_code)})\n",
            encoding="utf-8",
        )
        dest.write_text(
            "#!/bin/sh\n"
            f"exec {shlex.quote(sys.executable)} -I -B {shlex.quote(str(py_script))} \"$@\"\n",
            encoding="utf-8",
        )
        os.chmod(dest, mode)
        return dest

    def test_relative_runner_executes_validated_file_not_cwd_or_path_shadow(self) -> None:
        pass_bytes = json.dumps({"verdict": "pass", "failed": 0, "error": 0}).encode("utf-8") + b"\n"

        # Case 1: ./runner with cwd=child must run caller's 0700 runner (exit 1),
        # not child/runner (mode 0777, exit 4).
        dir_caller = self.tmp_dir / "caller_cwd"
        dir_child = dir_caller / "child"
        dir_caller.mkdir()
        dir_child.mkdir()
        child_marker = self.tmp_dir / "child-ww-ran"
        self._write_raw_stdout_stub(dir_caller / "runner", stdout_bytes=b"", exit_code=1, mode=0o700)
        self._write_raw_stdout_stub(
            dir_child / "runner",
            stdout_bytes=b"",
            exit_code=4,
            mode=0o777,
            touch_marker=child_marker,
        )

        # Case 2: sub/run.sh with cwd=dir_d must run dir_c/sub/run.sh (exit 9),
        # not dir_d/sub/run.sh (symlink to a passing runner).
        dir_c = self.tmp_dir / "dir_c"
        dir_d = self.tmp_dir / "dir_d"
        (dir_c / "sub").mkdir(parents=True)
        (dir_d / "sub").mkdir(parents=True)
        symlink_marker = self.tmp_dir / "symlink-target-ran"
        symlink_target = self._write_raw_stdout_stub(
            self.tmp_dir / "symlink-pass-target.sh",
            stdout_bytes=pass_bytes,
            exit_code=0,
            mode=0o700,
            touch_marker=symlink_marker,
        )
        self._write_raw_stdout_stub(dir_c / "sub" / "run.sh", stdout_bytes=b"SAFE\n", exit_code=9, mode=0o700)
        os.symlink(symlink_target, dir_d / "sub" / "run.sh")

        # Case 3: bare runner_path with PATH listing dir_b first must run dir_a/autosana-run.sh (exit 9),
        # not dir_b/autosana-run.sh (mode 0777 passing runner).
        dir_a = self.tmp_dir / "dir_a"
        dir_b = self.tmp_dir / "dir_b"
        dir_a.mkdir()
        dir_b.mkdir()
        path_shadow_marker = self.tmp_dir / "path-shadow-ran"
        self._write_raw_stdout_stub(dir_a / "autosana-run.sh", stdout_bytes=b"", exit_code=9, mode=0o700)
        self._write_raw_stdout_stub(
            dir_b / "autosana-run.sh",
            stdout_bytes=pass_bytes,
            exit_code=0,
            mode=0o777,
            touch_marker=path_shadow_marker,
        )
        shadow_env = dict(self.base_env)
        shadow_env["PATH"] = f"{dir_b}{os.pathsep}{self.base_env['PATH']}"

        orig_cwd = os.getcwd()
        try:
            os.chdir(dir_caller)
            res_cwd = run_mobile_acceptance(
                self.valid_policy,
                self.key_file,
                runner_path="./runner",
                cwd="child",
                timeout_s=10.0,
                env=self.base_env,
            )
            self.assertFalse(res_cwd.passed)
            self.assertEqual(res_cwd.exit_code, 1)
            self.assertEqual(res_cwd.reason, "flow_failed")
            self.assertFalse(child_marker.exists())

            path_child_env = dict(self.base_env)
            path_child_env["PATH"] = f"{dir_child}{os.pathsep}{self.base_env['PATH']}"
            res_bare_child = run_mobile_acceptance(
                self.valid_policy,
                self.key_file,
                runner_path="runner",
                timeout_s=10.0,
                env=path_child_env,
            )
            self.assertFalse(res_bare_child.passed)
            self.assertEqual(res_bare_child.exit_code, 1)
            self.assertEqual(res_bare_child.reason, "flow_failed")
            self.assertFalse(child_marker.exists())

            os.chdir(dir_c)
            res_symlink_cwd = run_mobile_acceptance(
                self.valid_policy,
                self.key_file,
                runner_path="sub/run.sh",
                cwd=dir_d,
                timeout_s=10.0,
                env=self.base_env,
            )
            self.assertFalse(res_symlink_cwd.passed)
            self.assertEqual(res_symlink_cwd.exit_code, 9)
            self.assertEqual(res_symlink_cwd.reason, "unknown_exit_code")
            self.assertFalse(symlink_marker.exists())

            os.chdir(dir_a)
            res_path_shadow = run_mobile_acceptance(
                self.valid_policy,
                self.key_file,
                runner_path="autosana-run.sh",
                timeout_s=10.0,
                env=shadow_env,
            )
            self.assertFalse(res_path_shadow.passed)
            self.assertEqual(res_path_shadow.exit_code, 9)
            self.assertEqual(res_path_shadow.reason, "unknown_exit_code")
            self.assertFalse(path_shadow_marker.exists())

            env_runner_shadow = dict(shadow_env)
            env_runner_shadow[RUNNER_ENV_VAR] = "autosana-run.sh"
            res_env_shadow = run_mobile_acceptance(
                self.valid_policy,
                self.key_file,
                timeout_s=10.0,
                env=env_runner_shadow,
            )
            self.assertFalse(res_env_shadow.passed)
            self.assertEqual(res_env_shadow.exit_code, 9)
            self.assertEqual(res_env_shadow.reason, "unknown_exit_code")
            self.assertFalse(path_shadow_marker.exists())
        finally:
            os.chdir(orig_cwd)

    def test_oversized_invalid_last_line_never_passes(self) -> None:
        # Case 1: 'junk' followed by passing JSON right-padded with spaces so JSON+spaces == MAX_OUTPUT_BYTES.
        short_json = b'{"verdict":"pass","failed":0,"error":0}'
        padded_invalid = b"junk" + short_json + b" " * (MAX_OUTPUT_BYTES - len(short_json))
        stub_padded = self._write_raw_stdout_stub(
            self.tmp_dir / "autosana-junk-padded.sh",
            stdout_bytes=padded_invalid,
            exit_code=0,
        )
        res_padded = run_mobile_acceptance(
            self.valid_policy,
            self.key_file,
            runner_path=stub_padded,
            timeout_s=10.0,
            env=self.base_env,
        )
        self.assertFalse(res_padded.passed)
        self.assertEqual(res_padded.exit_code, 0)
        self.assertEqual(res_padded.reason, "invalid_summary_json")
        self.assertIsNone(res_padded.summary)

        # Case 2: 'NOTJSON' followed by a JSON object of exact length MAX_OUTPUT_BYTES.
        prefix = b'{"verdict":"pass","failed":0,"error":0,"pad":"'
        suffix = b'"}'
        pad_len = MAX_OUTPUT_BYTES - len(prefix) - len(suffix)
        exact_max_json = prefix + (b"x" * pad_len) + suffix
        self.assertEqual(len(exact_max_json), MAX_OUTPUT_BYTES)
        stub_notjson = self._write_raw_stdout_stub(
            self.tmp_dir / "autosana-notjson-max.sh",
            stdout_bytes=b"NOTJSON" + exact_max_json,
            exit_code=0,
        )
        res_notjson = run_mobile_acceptance(
            self.valid_policy,
            self.key_file,
            runner_path=stub_notjson,
            timeout_s=10.0,
            env=self.base_env,
        )
        self.assertFalse(res_notjson.passed)
        self.assertEqual(res_notjson.exit_code, 0)
        self.assertEqual(res_notjson.reason, "invalid_summary_json")
        self.assertIsNone(res_notjson.summary)

        # Positive control: large log prefix (> MAX_OUTPUT_BYTES) followed by a valid last line still passes.
        huge_logs = (b"preflight log output line\n" * ((MAX_OUTPUT_BYTES // 20) + 10)) + short_json + b"\n"
        stub_huge_logs = self._write_raw_stdout_stub(
            self.tmp_dir / "autosana-huge-logs.sh",
            stdout_bytes=huge_logs,
            exit_code=0,
        )
        res_huge_logs = run_mobile_acceptance(
            self.valid_policy,
            self.key_file,
            runner_path=stub_huge_logs,
            timeout_s=10.0,
            env=self.base_env,
        )
        self.assertTrue(res_huge_logs.passed)
        self.assertEqual(res_huge_logs.exit_code, 0)
        self.assertEqual(res_huge_logs.reason, "pass")

    def test_unicode_line_separators_in_json_string_pass(self) -> None:
        payload = {
            "verdict": "pass",
            "failed": 0,
            "error": 0,
            "message": "a\u2028b",
            "paragraph": "c\u2029d",
            "next_line": "e\u0085f",
        }
        raw_json = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.assertIn("\u2028".encode("utf-8"), raw_json)
        stub = self._write_raw_stdout_stub(
            self.tmp_dir / "autosana-u2028.sh",
            stdout_bytes=raw_json,
            exit_code=0,
        )
        result = run_mobile_acceptance(
            self.valid_policy,
            self.key_file,
            runner_path=stub,
            timeout_s=10.0,
            env=self.base_env,
        )
        self.assertTrue(result.passed)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.reason, "pass")
        self.assertIsNotNone(result.summary)
        assert result.summary is not None
        self.assertEqual(result.summary["message"], "a\u2028b")
        self.assertEqual(result.summary["paragraph"], "c\u2029d")
        self.assertEqual(result.summary["next_line"], "e\u0085f")

        # CRLF line endings also pass.
        stub_crlf = self._write_raw_stdout_stub(
            self.tmp_dir / "autosana-crlf.sh",
            stdout_bytes=b"log\r\n" + raw_json + b"\r\n   \r\n",
            exit_code=0,
        )
        res_crlf = run_mobile_acceptance(
            self.valid_policy,
            self.key_file,
            runner_path=stub_crlf,
            timeout_s=10.0,
            env=self.base_env,
        )
        self.assertTrue(res_crlf.passed)
        self.assertEqual(res_crlf.reason, "pass")

        # Bare carriage return inside an unparsed prefix on the same line must not pass.
        stub_bare_cr = self._write_raw_stdout_stub(
            self.tmp_dir / "autosana-bare-cr.sh",
            stdout_bytes=b'junk\r{"verdict":"pass","failed":0,"error":0}\n',
            exit_code=0,
        )
        res_bare_cr = run_mobile_acceptance(
            self.valid_policy,
            self.key_file,
            runner_path=stub_bare_cr,
            timeout_s=10.0,
            env=self.base_env,
        )
        self.assertFalse(res_bare_cr.passed)
        self.assertEqual(res_bare_cr.reason, "invalid_summary_json")

    def test_deeply_nested_json_returns_structured_result_without_recursion_error(self) -> None:
        depth = 550
        nested_arrays_json = (
            '{"verdict":"pass","failed":0,"error":0,"deep":'
            + ("[" * depth)
            + "0"
            + ("]" * depth)
            + "}"
        ).encode("utf-8")
        stub = self._write_raw_stdout_stub(
            self.tmp_dir / "autosana-deep-550.sh",
            stdout_bytes=nested_arrays_json,
            exit_code=0,
        )
        result = run_mobile_acceptance(
            self.valid_policy,
            self.key_file,
            runner_path=stub,
            timeout_s=10.0,
            env=self.base_env,
        )
        self.assertTrue(result.passed)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.reason, "pass")
        self.assertIsNotNone(result.summary)
        thawed = result.to_dict()
        self.assertTrue(thawed["passed"])
        serialized = serialize_result(result)
        self.assertIn('"verdict": "pass"', serialized)

        # Deeply nested arrays containing a URL at the innermost leaf are still stripped cleanly.
        nested_url_json = (
            '{"verdict":"pass","failed":0,"error":0,"deep":'
            + ("[" * depth)
            + '"https://example.invalid/leaf"'
            + ("]" * depth)
            + "}"
        ).encode("utf-8")
        stub_url = self._write_raw_stdout_stub(
            self.tmp_dir / "autosana-deep-url.sh",
            stdout_bytes=nested_url_json,
            exit_code=0,
        )
        res_url = run_mobile_acceptance(
            self.valid_policy,
            self.key_file,
            runner_path=stub_url,
            timeout_s=10.0,
            env=self.base_env,
        )
        self.assertTrue(res_url.passed)
        self.assertEqual(res_url.urls_stripped, 1)
        self.assertFalse(contains_http_url(res_url.summary))
        self.assertNotIn("example.invalid", serialize_result(res_url))

        # Direct construction with deeply nested URL raises ValueError rather than RecursionError.
        nested_bad = "https://example.invalid/deep"
        for _ in range(depth):
            nested_bad = [nested_bad]  # type: ignore[assignment]
        with self.assertRaises(ValueError):
            MobileAcceptResult(passed=True, reason="pass", summary={"deep": nested_bad})

    # --- Round 3 regressions -------------------------------------------------

    def _run_raw(self, name: str, stdout_bytes: bytes, exit_code: int = 0) -> MobileAcceptResult:
        stub = self._write_raw_stdout_stub(
            self.tmp_dir / name,
            stdout_bytes=stdout_bytes,
            exit_code=exit_code,
        )
        return run_mobile_acceptance(
            self.valid_policy,
            self.key_file,
            runner_path=stub,
            timeout_s=10.0,
            env=self.base_env,
        )

    def _assert_serializable_and_persistable(self, result: MobileAcceptResult, name: str) -> str:
        serialized = serialize_result(result)
        json.loads(serialized)
        out_file = self.tmp_dir / f"{name}.json"
        persist_result(out_file, result)
        disk_text = out_file.read_text(encoding="utf-8")
        self.assertEqual(disk_text, serialized + "\n")
        return disk_text

    def test_invalid_utf8_last_line_is_structured_failure(self) -> None:
        cases = {
            "ff-in-string": b'{"verdict":"pass","failed":0,"error":0,"note":"a\xffb"}\n',
            "truncated-multibyte": b'{"verdict":"pass","failed":0,"error":0,"note":"\xe2\x80"}\n',
            "encoded-surrogate": b'{"verdict":"pass","failed":0,"error":0,"note":"\xed\xa0\x80"}\n',
            "overlong-slash": b'{"verdict":"pass","failed":0,"error":0,"note":"\xc0\xaf"}\n',
        }
        for idx, (label, payload) in enumerate(sorted(cases.items())):
            with self.subTest(case=label):
                res = self._run_raw(f"autosana-badutf8-{idx}.sh", b"log line\n" + payload)
                self.assertFalse(res.passed)
                self.assertFalse(res.refused)
                self.assertEqual(res.exit_code, 0)
                self.assertEqual(res.reason, "invalid_summary_json")
                self.assertIsNone(res.summary)
                self.assertNotIn("\ufffd", serialize_result(res))
                self._assert_serializable_and_persistable(res, f"badutf8-{idx}")

                res_fail = self._run_raw(f"autosana-badutf8-fail-{idx}.sh", payload, exit_code=1)
                self.assertFalse(res_fail.passed)
                self.assertEqual(res_fail.reason, "flow_failed")
                self.assertIsNone(res_fail.summary)
                self.assertIsNone(res_fail.verdict)

        # Invalid bytes in earlier log lines do not matter; only the last line is decoded.
        res_ok = self._run_raw(
            "autosana-badutf8-earlier.sh",
            b"noise \xff\xfe\n" + b'{"verdict":"pass","failed":0,"error":0}\n',
        )
        self.assertTrue(res_ok.passed)
        self.assertEqual(res_ok.reason, "pass")

    def test_url_whole_value_redaction_covers_url_standard_forms(self) -> None:
        url_values = [
            "http://[2001:db8::1]:8080/a",
            "see https://example.invalid/a_(b)/c tail",
            "http:/example.invalid/a",
            "http:\\\\example.invalid\\a",
            "HtTpS:example.invalid",
            "ht\ttp\n://example.invalid/split",
            "h\u0000ttp://example.invalid/control",
            "htt\u200bp://example.invalid/zero-width",
            "  HTTP :  //example.invalid/spaced",
            "prefix(http://example.invalid/x)suffix",
        ]
        summary = {
            "verdict": "pass",
            "failed": 0,
            "error": 0,
            "items": list(url_values),
            "nested": {
                "http:/example.invalid/key-one": "plain",
                "https://[2001:db8::2]/key-two": {"deep": ["ok", "http:\\\\example.invalid\\deep"]},
            },
            "plain": "httpx is not a scheme",
            "colon_only": "http status: fine",
        }
        raw = json.dumps(summary, ensure_ascii=True).encode("utf-8")
        res = self._run_raw("autosana-url-forms.sh", raw)
        self.assertTrue(res.passed)
        self.assertEqual(res.reason, "pass")
        self.assertEqual(res.urls_stripped, len(url_values) + 3)
        assert res.summary is not None
        self.assertEqual(list(res.summary["items"]), [URL_REDACTED_PLACEHOLDER] * len(url_values))
        nested_keys = sorted(res.summary["nested"].keys())
        self.assertEqual(nested_keys, [URL_REDACTED_PLACEHOLDER, URL_REDACTED_PLACEHOLDER + "#2"])
        self.assertEqual(res.summary["plain"], "httpx is not a scheme")
        self.assertEqual(res.summary["colon_only"], "http status: fine")
        self.assertFalse(contains_http_url(res.summary))
        self.assertFalse(contains_http_url(res.to_dict()))

        disk_text = self._assert_serializable_and_persistable(res, "url-forms")
        for text in (serialize_result(res), disk_text):
            lowered = text.lower()
            for forbidden in ("example.invalid", "2001:db8", "(b)", "http:", "https:"):
                self.assertNotIn(forbidden, lowered)

        # Same forms on a non-zero exit are redacted too.
        fail_raw = json.dumps({"verdict": "fail", "failed": 1, "error": 0, "u": url_values}).encode("utf-8")
        res_fail = self._run_raw("autosana-url-forms-fail.sh", fail_raw, exit_code=1)
        self.assertEqual(res_fail.reason, "flow_failed")
        self.assertEqual(res_fail.urls_stripped, len(url_values))
        self.assertNotIn("example.invalid", serialize_result(res_fail))

        # Direct construction with any of these forms is rejected.
        for value in url_values:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    MobileAcceptResult(passed=False, reason="x", summary={"v": value})
                with self.assertRaises(ValueError):
                    MobileAcceptResult(passed=False, reason="x", summary={value: 1})

    def test_non_finite_numbers_make_summary_unparsable(self) -> None:
        tokens = ["NaN", "Infinity", "-Infinity", "1e309", "1e400", "-1e400", "1.5E+999"]
        for idx, token in enumerate(tokens):
            with self.subTest(token=token):
                for placement in ("value", "nested"):
                    if placement == "value":
                        line = '{"verdict":"pass","failed":0,"error":0,"score":' + token + "}"
                    else:
                        line = '{"verdict":"pass","failed":0,"error":0,"m":{"x":[1,' + token + "]}}"
                    res = self._run_raw(f"autosana-nonfinite-{idx}-{placement}.sh", line.encode("ascii") + b"\n")
                    self.assertFalse(res.passed)
                    self.assertEqual(res.exit_code, 0)
                    self.assertEqual(res.reason, "invalid_summary_json")
                    self.assertIsNone(res.summary)
                    self._assert_serializable_and_persistable(res, f"nonfinite-{idx}-{placement}")

                fail_line = '{"verdict":"fail","failed":1,"error":0,"score":' + token + "}"
                res_fail = self._run_raw(f"autosana-nonfinite-fail-{idx}.sh", fail_line.encode("ascii"), exit_code=1)
                self.assertFalse(res_fail.passed)
                self.assertEqual(res_fail.reason, "flow_failed")
                self.assertIsNone(res_fail.summary)
                self._assert_serializable_and_persistable(res_fail, f"nonfinite-fail-{idx}")

        # Large finite numbers, huge integers, and underflow stay parseable and serializable.
        ok_line = (
            '{"verdict":"pass","failed":0,"error":0,"big":1e308,"tiny":1e-400,"int":'
            + ("9" * 400)
            + ',"lone":"\\ud800"}'
        )
        res_ok = self._run_raw("autosana-finite-ok.sh", ok_line.encode("ascii"))
        self.assertTrue(res_ok.passed)
        assert res_ok.summary is not None
        self.assertEqual(res_ok.summary["big"], 1e308)
        self.assertEqual(res_ok.summary["tiny"], 0.0)
        self._assert_serializable_and_persistable(res_ok, "finite-ok")

        # Directly constructed results with non-finite numbers are rejected up front.
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                MobileAcceptResult(passed=False, reason="x", summary={"v": [bad]})


if __name__ == "__main__":
    unittest.main()
