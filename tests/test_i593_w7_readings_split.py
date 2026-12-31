"""Tests for Item 593 W7-3: readings.py split into readings_parse.py and readings_proc.py."""

from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from workro import readings, readings_parse, readings_proc

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src" / "workro"
NOW = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)

# Baseline monolith size before W7-3 split (2,699 lines in readings.py).
_PRE_SPLIT_READINGS_LOC = 2699


def _py39_stdlib_modules() -> frozenset:
    names = getattr(sys, "stdlib_module_names", None)
    if names is not None:
        return frozenset(names)
    return frozenset(sys.builtin_module_names) | frozenset({
        "__future__", "datetime", "hashlib", "json", "logging", "math",
        "os", "pathlib", "re", "stat", "subprocess", "sys", "typing",
    })


class ReadingsSplitHygieneTests(unittest.TestCase):
    def test_py39_stdlib_only_imports_and_acyclic_layering(self) -> None:
        stdlib = _py39_stdlib_modules()
        targets = (
            SRC_DIR / "readings.py",
            SRC_DIR / "readings_parse.py",
            SRC_DIR / "readings_proc.py",
        )
        for path in targets:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
            has_future_annotations = any(
                isinstance(node, ast.ImportFrom)
                and node.module == "__future__"
                and any(alias.name == "annotations" for alias in node.names)
                for node in tree.body
            )
            self.assertTrue(has_future_annotations, f"{path.name} missing from __future__ import annotations")

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertIn(top, stdlib | {"workro"}, f"non-stdlib import {alias.name} in {path.name}")
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0 and node.module:
                        top = node.module.split(".", 1)[0]
                        self.assertIn(top, stdlib | {"workro"}, f"non-stdlib import {node.module} in {path.name}")

        # Top-level layering: readings_parse must not import readings_proc or readings;
        # readings_proc must not import readings.
        parse_tree = ast.parse((SRC_DIR / "readings_parse.py").read_text(encoding="utf-8"))
        for node in parse_tree.body:
            if isinstance(node, ast.ImportFrom) and node.level > 0:
                imported = {node.module} | {a.name for a in node.names}
                self.assertNotIn("readings", imported)
                self.assertNotIn("readings_proc", imported)

        proc_tree = ast.parse((SRC_DIR / "readings_proc.py").read_text(encoding="utf-8"))
        for node in proc_tree.body:
            if isinstance(node, ast.ImportFrom) and node.level > 0:
                imported = {node.module} | {a.name for a in node.names}
                self.assertNotIn("readings", imported)

    def test_readings_py_loc_reduction_at_least_40_percent(self) -> None:
        readings_loc = len((SRC_DIR / "readings.py").read_text(encoding="utf-8").splitlines())
        parse_loc = len((SRC_DIR / "readings_parse.py").read_text(encoding="utf-8").splitlines())
        proc_loc = len((SRC_DIR / "readings_proc.py").read_text(encoding="utf-8").splitlines())

        reduction_vs_baseline = 1.0 - (readings_loc / float(_PRE_SPLIT_READINGS_LOC))
        reduction_vs_combined = 1.0 - (readings_loc / float(readings_loc + parse_loc + proc_loc))

        self.assertGreaterEqual(
            reduction_vs_baseline,
            0.40,
            f"readings.py LOC reduction {reduction_vs_baseline:.1%} is below 40% ({readings_loc} lines)",
        )
        self.assertGreaterEqual(
            reduction_vs_combined,
            0.40,
            f"readings.py share is too large ({readings_loc} / {readings_loc + parse_loc + proc_loc})",
        )
        self.assertGreater(parse_loc, 200)
        self.assertGreater(proc_loc, 200)

    def test_reexport_identity_on_workro_readings(self) -> None:
        parse_exports = (
            "SUPPORTED_LANES",
            "SUPPORTED_LANE_SET",
            "SUBSCRIPTION_LANES",
            "KNOWN_AGY_GROUP_WINDOWS",
            "VALID_REQUIRED_WINDOWS",
            "LANE_META",
            "DEFAULT_FRESHNESS_S",
            "DEFAULT_MAX_EXTERNAL_PROCS",
            "DEFAULT_MAX_ACTIVE_WORKERS",
            "ORCA_OAUTH_ACCOUNT_SOURCE",
            "MAX_FUTURE_SKEW_S",
            "REMOTE_LOAD_HOST",
            "DEFAULT_PLACEMENT_EXEC_HOST",
            "load_limits",
            "load_readings_map",
            "parse_limits",
            "parse_loadavg",
            "parse_local_load_limits",
            "parse_placement_exec_hosts",
            "parse_remote_load_limits",
            "parse_capacity_summary",
            "restrict_lane_accounts",
            "subscription_provider_window_sets",
            "subscription_required_windows",
            "_parse_capacity_summary_with_meta",
            "_accounts_from_gateway_snapshot",
            "_sanitize_handle",
            "_sensitive_string_reason",
            "_normalize_account_handle",
            "_build_key_allow",
            "_parse_standard_windows",
            "_required_windows_satisfied",
            "_parse_claude_usage_probe",
            "_parse_orca_oauth_accounts",
        )
        for name in parse_exports:
            self.assertIs(getattr(readings, name), getattr(readings_parse, name), f"parse export mismatch: {name}")

        proc_exports = (
            "DEFAULT_CAPACITY_TIMEOUT_S",
            "DEFAULT_CLAUDE_USAGE_TIMEOUT_S",
            "MAX_CLAUDE_USAGE_TIMEOUT_S",
            "DEFAULT_CLAUDE_USAGE_MAX_OUTPUT_BYTES",
            "DEFAULT_ORCA_TIMEOUT_S",
            "DEFAULT_PS_TIMEOUT_S",
            "MAX_ORCA_PAGES",
            "REMOTE_LOAD_CACHE_S",
            "REMOTE_LOAD_TIMEOUT_S",
            "REMOTE_LOAD_CACHE_FILE",
            "RunCmdFn",
            "_default_run_cmd",
            "_default_capacity_script",
            "_validate_capacity_script",
            "_validate_script_file",
            "_resolve_capacity_source",
            "_collect_accounts",
            "_collect_active_workers",
            "_collect_external_procs",
            "_collect_local",
            "_probe_claude_usage_7d",
            "_probe_orca_oauth_accounts",
            "_read_remote_load_cache",
            "_write_remote_load_cache",
            "count_external_procs_from_ps",
            "remote_load_reading",
        )
        for name in proc_exports:
            self.assertIs(getattr(readings, name), getattr(readings_proc, name), f"proc export mismatch: {name}")


class ReadingsMonkeypatchParityTests(unittest.TestCase):
    def test_constant_patches_on_readings_take_effect_in_submodules(self) -> None:
        future_moment = NOW + timedelta(seconds=10)
        self.assertTrue(readings_parse._is_fresh_at(future_moment, NOW, 600))
        with mock.patch.object(readings, "MAX_FUTURE_SKEW_S", 5):
            self.assertFalse(readings_parse._is_fresh_at(future_moment, NOW, 600))

        seen_timeouts = []

        def fake_run(argv, timeout, env):
            seen_timeouts.append((argv[0], timeout))
            if argv[0] == "orca":
                return 0, json.dumps({"ok": True, "result": {"workers": []}})
            return 0, "101 S bash\n"

        with mock.patch.object(readings, "DEFAULT_ORCA_TIMEOUT_S", 7), \
                mock.patch.object(readings, "DEFAULT_PS_TIMEOUT_S", 4):
            workers, orphans = readings_proc._collect_active_workers(fake_run, orca_cmd="orca")
            procs = readings_proc._collect_external_procs(fake_run)
        self.assertEqual((workers, orphans, procs), (0, 0, 0))
        self.assertEqual(seen_timeouts, [("orca", 7), ("ps", 4), ("ps", 4)])

        with mock.patch.object(readings, "REMOTE_LOAD_HOST", "synth-remote"):
            missing = readings_proc._remote_load_missing(NOW, "remote_load_timeout")
        self.assertEqual(missing["host"], "synth-remote")

    def test_subprocess_runner_patches_on_readings(self) -> None:
        fake_proc = subprocess.CompletedProcess(args=["echo", "hi"], returncode=0, stdout=b"hello\n", stderr=b"")
        with mock.patch("workro.readings.subprocess.run", return_value=fake_proc) as patched_run:
            rc, out = readings._default_run_cmd(["echo", "hi"], timeout=3.5)
        self.assertEqual((rc, out), (0, "hello\n"))
        patched_run.assert_called_once()

        class FakeSubprocess:
            DEVNULL = subprocess.DEVNULL
            PIPE = subprocess.PIPE
            calls = []

            @classmethod
            def run(cls, argv, **kwargs):
                cls.calls.append((argv, kwargs["timeout"]))
                return subprocess.CompletedProcess(args=argv, returncode=0, stdout=b"via-fake", stderr=b"")

        with mock.patch.object(readings, "subprocess", FakeSubprocess):
            rc2, out2 = readings_proc._default_run_cmd(["true"], timeout=2.0)
        self.assertEqual((rc2, out2), (0, "via-fake"))
        self.assertEqual(FakeSubprocess.calls, [(["true"], 2.0)])

        with tempfile.TemporaryDirectory(prefix="workro-w7-3-") as tmp:
            cfg = Path(os.path.realpath(tmp))
            script = cfg / "remote-dispatch.sh"
            script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            script.chmod(0o700)
            (cfg / "local-exec.json").write_text(
                json.dumps({"remote_dispatch": {"script": str(script), "host": "synth-host", "where": "cloud"}}),
                encoding="utf-8",
            )
            seen = []

            def fake_default_runner(argv, timeout, env):
                seen.append((argv, timeout))
                return 0, "0.42 0.30 0.25 1/100 1234\n"

            with mock.patch.object(readings, "_default_run_cmd", side_effect=fake_default_runner), \
                    mock.patch.object(readings, "REMOTE_LOAD_TIMEOUT_S", 9):
                reading = readings.remote_load_reading(NOW, config_dir=cfg)
        self.assertEqual(reading["state"], "ok")
        self.assertEqual(reading["load_1m"], 0.42)
        self.assertEqual(seen[0][1], 9)

    def test_clock_and_parser_patches_on_readings(self) -> None:
        fixed = datetime(2026, 12, 9, 18, 0, 0, tzinfo=timezone.utc)

        class FakeDatetime:
            @classmethod
            def now(cls, tz=None):
                return fixed

        with mock.patch.object(readings, "datetime", FakeDatetime):
            self.assertEqual(readings_parse._now_utc(), fixed)

        cap_text = "\n".join((
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）",
            "通道       账户      关键窗口剩余                                   状态     重置/恢复             来源",
            "codex    acct-raw    5 hours 80% · 7 days 60%                      可用     12-09T22:47Z      实测/remote",
        ))
        rmap = {
            "lanes": {"codex": {"group": "grp-a", "family": "openai", "required_windows": ("5h", "7d")}},
            "providers": {},
            "valid": True,
        }
        with mock.patch.object(readings, "_normalize_account_handle", return_value="acct-patched"):
            rows = readings.parse_capacity_summary(cap_text, now=NOW, readings_map=rmap)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["account"], "acct-patched")
        self.assertEqual(rows[0]["state"], "enough")

        sentinel_accounts = [{"lane": "codex", "account": "acct-override", "state": "enough"}]
        with mock.patch.object(
            readings,
            "_parse_capacity_summary_with_meta",
            return_value=(sentinel_accounts, NOW, True),
        ):
            self.assertEqual(readings.parse_capacity_summary("ignored", now=NOW), sentinel_accounts)

        with mock.patch.object(readings, "parse_loadavg", return_value=2.75):
            r = readings.remote_load_reading(NOW, reader=lambda: (0, "synthetic-payload"))
        self.assertEqual(r["state"], "ok")
        self.assertEqual(r["load_1m"], 2.75)

        # Direct submodule patch also works when readings.py is not patched.
        with mock.patch.object(readings_parse, "_sanitize_handle", return_value="acct-direct"):
            self.assertEqual(readings_parse._normalize_account_handle("raw-acct"), "acct-direct")

    def test_terminal_worker_states_patch_on_readings(self) -> None:
        custom_worker = {"host": "local", "terminalState": "active", "state": "custom_done", "liveness": "live"}
        failed_worker = {"host": "local", "terminalState": "active", "state": "failed", "liveness": "live"}
        self.assertEqual(readings_proc._local_worker_kind(custom_worker), "active")
        self.assertIsNone(readings_proc._local_worker_kind(failed_worker))

        with mock.patch.object(readings, "_TERMINAL_WORKER_STATES", frozenset({"custom_done"})):
            self.assertIsNone(readings._local_worker_kind(custom_worker))
            self.assertIsNone(readings_proc._local_worker_kind(custom_worker))
            self.assertEqual(readings._local_worker_kind(failed_worker), "active")

    def test_parse_pct_number_patch_on_readings(self) -> None:
        seen = []

        def fake_parse_pct(raw: str, *, clamp_negative: bool = False):
            seen.append((raw, clamp_negative))
            return 42

        with mock.patch.object(readings, "_parse_pct_number", side_effect=fake_parse_pct):
            self.assertEqual(readings_parse._pct_token("75%"), 42)
            self.assertEqual(readings._pct_token("-5%", clamp_negative=True), 42)
            self.assertEqual(
                readings._parse_standard_windows("5 hours 90% · 7 days 80%"),
                {"5h": 42, "7d": 42},
            )
            self.assertEqual(
                readings._parse_agy_named_window_pct("Gemini Models/5h 90%", "Gemini Models/5h"),
                42,
            )
            probe_payload = json.dumps({"result": "Current week (all models): 10% used"})
            self.assertEqual(readings._parse_claude_usage_probe(probe_payload), 58)

        self.assertIn(("75%", False), seen)
        self.assertIn(("-5%", True), seen)
        self.assertIn(("90%", False), seen)
        self.assertIn(("10", False), seen)

    def test_datetime_fromtimestamp_patch_on_readings(self) -> None:
        sentinel = datetime(2027, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        seen = []

        class FakeDatetime(datetime):
            @classmethod
            def fromtimestamp(cls, timestamp, tz=None):
                seen.append((timestamp, tz))
                return sentinel

        with mock.patch.object(readings, "datetime", FakeDatetime):
            parsed = readings._parse_epoch_ms(1765300000000)
            parsed_sub = readings_parse._parse_epoch_ms(1765300000000)
            self.assertEqual(parsed, sentinel)
            self.assertEqual(parsed_sub, sentinel)

            # _parse_iso and _try_utc also route through readings.datetime.
            iso_dt = readings._parse_iso("2026-12-09T17:48:00Z")
            self.assertIsInstance(iso_dt, FakeDatetime)
            utc_dt = readings._try_utc(2026, 12, 9, 17, 48, 0)
            self.assertIsInstance(utc_dt, FakeDatetime)

        self.assertEqual(
            seen,
            [
                (1765300000.0, timezone.utc),
                (1765300000.0, timezone.utc),
            ],
        )


class ReadingsSecurityAndSnapshotParityTests(unittest.TestCase):
    def test_secret_redaction_and_capacity_key_allow_parity(self) -> None:
        sk_under = "sk_" + "0123456789abcdef" * 2
        sk_dash = "sk-" + "abcdef123456"
        ghp_tok = "ghp_" + "1234567890abcd"
        ibk_tok = "ibk_" + "abcdef123456"
        akia_tok = "AK" + "IA" + "1234567890AB"
        xoxb_tok = "xoxb-" + "1234567890ab"
        jwt_tok = "eyJ" + "abcdefghij"

        for secret in (sk_under, sk_dash, ghp_tok, ibk_tok, akia_tok, xoxb_tok, jwt_tok):
            with self.subTest(secret=secret):
                self.assertEqual(readings._sensitive_string_reason(secret), "credential_shape_rejected")
                sanitized = readings._sanitize_handle(secret)
                self.assertTrue(sanitized.startswith("acct-"), sanitized)
                self.assertNotIn(secret, sanitized)

        cap_text = "\n".join((
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）",
            "通道       账户      关键窗口剩余                                   状态     重置/恢复             来源",
            f"codex    {sk_under}    5 hours 90% · 7 days 50%                    可用     12-09T22:47Z      实测/remote",
        ))
        rmap = {
            "lanes": {"codex": {"group": "grp-a", "family": "openai", "required_windows": ("5h", "7d")}},
            "providers": {},
            "valid": True,
        }
        rows = readings.parse_capacity_summary(cap_text, now=NOW, readings_map=rmap)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["account"].startswith("acct-"))
        self.assertNotIn(sk_under, rows[0]["account"])
        self.assertEqual(rows[0]["windows"], {"5h": 90, "7d": 50})
        self.assertEqual(rows[0]["state"], "enough")

        ka_rows = readings._build_key_allow(
            rows,
            is_fresh=True,
            key_allow_provider=lambda _a: [
                {"key": sk_under, "account": ghp_tok, "model": sk_dash, "allowed": True, "why": "served"},
            ],
        )
        self.assertEqual(len(ka_rows), 1)
        self.assertTrue(ka_rows[0]["key"].startswith("acct-"))
        self.assertTrue(ka_rows[0]["account"].startswith("acct-"))
        self.assertEqual(ka_rows[0]["model"], "*")
        self.assertEqual(ka_rows[0]["why"], "served")

    def test_remote_load_cache_atomic_fsync_and_nofollow_symlink_guard(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-w7-3-cache-") as tmp:
            root = Path(os.path.realpath(tmp))
            cache_file = root / "remote-load.json"
            reading = {
                "host": readings.REMOTE_LOAD_HOST,
                "state": "ok",
                "load_1m": 1.5,
                "taken_at": "2026-12-09T17:47:50Z",
                "reason": None,
            }
            fsync_calls = []
            real_fsync = os.fsync

            def spy_fsync(fd: int) -> None:
                fsync_calls.append(fd)
                real_fsync(fd)

            with mock.patch("workro.sys_io.os.fsync", side_effect=spy_fsync):
                readings._write_remote_load_cache(cache_file, "host-key", reading)

            self.assertTrue(fsync_calls)
            self.assertEqual(stat.S_IMODE(cache_file.stat().st_mode), 0o600)
            self.assertEqual(readings._read_remote_load_cache(cache_file, "host-key", NOW, 60.0), reading)

            symlink_path = root / "remote-load-link.json"
            symlink_path.symlink_to(cache_file)
            self.assertIsNone(readings._read_remote_load_cache(symlink_path, "host-key", NOW, 60.0))

    def test_capacity_source_fallback_order_and_snapshot_parity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-w7-3-snap-") as tmp:
            cfg = Path(os.path.realpath(tmp))
            (cfg / "limits.json").write_text(
                json.dumps({"freshness_s": 600, "local_workers": [2, 3], "local_external_procs_max": 12}),
                encoding="utf-8",
            )
            (cfg / "readings-map.json").write_text(
                json.dumps({
                    "lanes": {
                        "codex": {"group": "grp-a", "family": "openai", "required_windows": ["5h", "7d"]},
                    },
                    "providers": {},
                }),
                encoding="utf-8",
            )
            gw_tool = cfg / "gw-tool.sh"
            gw_tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            gw_tool.chmod(0o700)
            (cfg / "config.json").write_text(
                json.dumps({"gateway_argv": [str(gw_tool)]}),
                encoding="utf-8",
            )

            cleaned_env = dict(os.environ)
            cleaned_env.pop("WORKRO_CAPACITY_SCRIPT", None)

            # With no capacity script configured, falls back to gateway source.
            with mock.patch.dict(os.environ, cleaned_env, clear=True):
                script, err, kind = readings._resolve_capacity_source(config_dir=cfg)
            self.assertEqual((script, err, kind), (None, None, "gateway"))

            # With capacity script configured in local-exec.json, prefers script over gateway.
            cap_script = cfg / "cap.sh"
            cap_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            cap_script.chmod(0o700)
            (cfg / "local-exec.json").write_text(
                json.dumps({"entries": {"capacity_script": str(cap_script)}}),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, cleaned_env, clear=True):
                script2, err2, kind2 = readings._resolve_capacity_source(config_dir=cfg)
            self.assertEqual((script2, err2, kind2), (str(cap_script), None, "script"))

            # Full snapshot via capacity script + local collectors + fail-closed timeout check.
            cap_stdout = "\n".join((
                "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）",
                "通道       账户      关键窗口剩余                                   状态     重置/恢复             来源",
                "codex    acct-a1     5 hours 95% · 7 days 70%                      可用     12-09T22:47Z      实测/remote",
            ))

            def fake_run_cmd(argv, timeout, env):
                if argv[0] == "bash":
                    return 0, cap_stdout
                if argv[0] == "orca":
                    return 0, json.dumps({"ok": True, "result": {"workers": []}})
                return 0, "101 S bash\n"

            with mock.patch.dict(os.environ, cleaned_env, clear=True):
                snap = readings.snapshot(now=NOW, config_dir=cfg, orca_cmd="orca", run_cmd=fake_run_cmd)
            self.assertTrue(snap["capacity_fresh"])
            self.assertEqual(len(snap["accounts"]), 1)
            self.assertEqual(snap["accounts"][0]["account"], "acct-a1")
            self.assertEqual(snap["accounts"][0]["state"], "enough")
            self.assertEqual(snap["local"]["state"], "enough")

            # Timeout on subprocess runner fails closed without crashing.
            def timeout_runner(argv, timeout, env):
                raise subprocess.TimeoutExpired(cmd=list(argv), timeout=timeout or 1)

            with mock.patch.dict(os.environ, cleaned_env, clear=True):
                snap_timeout = readings.snapshot(now=NOW, config_dir=cfg, orca_cmd="orca", run_cmd=timeout_runner)
            self.assertFalse(snap_timeout["capacity_fresh"])
            self.assertEqual(snap_timeout["accounts"], [])
            self.assertEqual(snap_timeout["local"]["state"], "unknown")


if __name__ == "__main__":
    unittest.main()
