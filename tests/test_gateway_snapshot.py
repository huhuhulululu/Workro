"""Tests for native read-only gateway quota/models/usage snapshot (shadow-only)."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
import unittest
from unittest.mock import patch

from tests import config_test_dir
from tests.synthetic_shapes import mail_address
from workro import gateway_snapshot as gs

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "gateway_snapshot"
LEGACY_CAPACITY_ENV = "WORKRO_LEGACY_CAPACITY_PY"


def _load_legacy_capacity():
    """Optionally import legacy capacity.py read-only from WORKRO_LEGACY_CAPACITY_PY."""
    raw = (os.environ.get(LEGACY_CAPACITY_ENV) or "").strip()
    if not raw:
        return None
    legacy_path = Path(raw)
    if not legacy_path.is_file():
        raise FileNotFoundError(f"{LEGACY_CAPACITY_ENV} does not exist: {legacy_path}")
    spec = importlib.util.spec_from_file_location("_legacy_capacity_ro", legacy_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load module from {legacy_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_fake_gateway(directory: Path, body: str, name: str = "fake-gw") -> Path:
    script = directory / name
    script.write_text("#!" + sys.executable + "\n" + body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


class ParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.quota_in = json.loads(
            (FIXTURES_DIR / "quota.json").read_text(encoding="utf-8")
        )
        cls.models_in = (FIXTURES_DIR / "models.txt").read_text(encoding="utf-8")
        cls.usage_in = (FIXTURES_DIR / "usage.csv").read_text(encoding="utf-8")
        cls.expected = json.loads(
            (FIXTURES_DIR / "expected_outputs.json").read_text(encoding="utf-8")
        )

    def test_parse_time_matches_recorded(self) -> None:
        for case in self.expected["parse_time"]:
            raw = case["input"]
            got = gs.parse_time(raw)
            self.assertEqual(gs.iso(got), case["expected_iso"], f"input={raw!r}")

    def test_parse_balance_matches_recorded(self) -> None:
        for case in self.expected["parse_balance"]:
            raw = case["input"]
            got = gs.parse_balance(raw)
            self.assertEqual(got, case["expected"], f"input={raw!r}")
        for special in (float("nan"), float("inf"), float("-inf")):
            self.assertIsNone(gs.parse_balance(special))

    def test_norm_quota_matches_recorded(self) -> None:
        got = gs.norm_quota(self.quota_in, "remote")
        self.assertEqual(got, self.expected["norm_quota_remote"])

        got_mapped = gs.norm_quota(
            self.quota_in, "remote", channel_of={"sub-alpha": "chan-alpha"}
        )
        self.assertEqual(
            got_mapped, self.expected["norm_quota_mapped_sub_alpha_to_chan_alpha"]
        )

    def test_norm_quota_error_cases(self) -> None:
        for bad in ({}, "not-a-list", 42, None):
            with self.assertRaises(RuntimeError):
                gs.norm_quota(bad, "remote")

    def test_parse_models_matches_recorded(self) -> None:
        got_gw = gs.parse_models(self.models_in, gateways={"gw-alpha", "gw-beta"})
        self.assertEqual(got_gw, self.expected["parse_models_with_gateways"])

        got_bare = gs.parse_models(self.models_in)
        self.assertEqual(got_bare, self.expected["parse_models_bare"])

    def test_parse_models_empty_raises_runtime_error(self) -> None:
        for bad in ("", "header only\n", "  group/only-alias\n  auto/only-auto\n"):
            with self.assertRaises(RuntimeError):
                gs.parse_models(bad)

    def test_parse_usage_and_stats_match_recorded(self) -> None:
        got = gs.parse_usage(self.usage_in)
        self.assertEqual(got, self.expected["parse_usage"])

        stats = gs.usage_stats(got)
        self.assertEqual(stats, self.expected["usage_stats"])

    def test_parse_usage_error_cases(self) -> None:
        for bad in ("", "foo,bar\n1,2\n", "time,model\n2026-11-23T00:00:00Z,m1\n"):
            with self.assertRaises(RuntimeError):
                gs.parse_usage(bad)

    def test_helpers_and_email_scrubbing(self) -> None:
        addr = mail_address("operator-one", "example.invalid")
        payload = {"note": f"contact {addr}", "items": [addr, 7, None]}
        scrubbed = gs.scrub(payload)
        self.assertEqual(
            scrubbed,
            {"note": "contact [redacted]", "items": ["[redacted]", 7, None]},
        )
        with self.assertRaises(RuntimeError):
            gs.load_json("{bad")

    def test_live_parity_with_legacy_module(self) -> None:
        # Always assert parity against recorded expected outputs committed as fixtures;
        # when WORKRO_LEGACY_CAPACITY_PY is set, additionally compare against the live legacy module.
        legacy = _load_legacy_capacity()

        for case in self.expected["parse_time"]:
            raw = case["input"]
            got = gs.parse_time(raw)
            self.assertEqual(gs.iso(got), case["expected_iso"], f"input={raw!r}")
            if legacy is not None:
                self.assertEqual(got, legacy.parse_time(raw), f"input={raw!r}")

        for case in self.expected["parse_balance"]:
            raw = case["input"]
            got = gs.parse_balance(raw)
            self.assertEqual(got, case["expected"], f"input={raw!r}")
            if legacy is not None:
                self.assertEqual(got, legacy.parse_balance(raw), f"input={raw!r}")
        for special in (float("nan"), float("inf"), float("-inf")):
            self.assertIsNone(gs.parse_balance(special))
            if legacy is not None:
                self.assertIsNone(legacy.parse_balance(special))

        got_quota = gs.norm_quota(self.quota_in, "remote")
        self.assertEqual(got_quota, self.expected["norm_quota_remote"])
        if legacy is not None:
            self.assertEqual(got_quota, legacy.norm_quota(self.quota_in, "remote"))

        got_quota_mapped = gs.norm_quota(
            self.quota_in, "remote", channel_of={"sub-alpha": "chan-alpha"}
        )
        self.assertEqual(
            got_quota_mapped,
            self.expected["norm_quota_mapped_sub_alpha_to_chan_alpha"],
        )
        if legacy is not None:
            with patch.object(legacy, "CHANNEL_OF", {"sub-alpha": "chan-alpha"}):
                self.assertEqual(
                    got_quota_mapped, legacy.norm_quota(self.quota_in, "remote")
                )
        for bad in ({}, "not-a-list", 42, None):
            with self.assertRaises(RuntimeError):
                gs.norm_quota(bad, "remote")
            if legacy is not None:
                with self.assertRaises(RuntimeError):
                    legacy.norm_quota(bad, "remote")

        got_models_gw = gs.parse_models(self.models_in, gateways={"gw-alpha", "gw-beta"})
        self.assertEqual(got_models_gw, self.expected["parse_models_with_gateways"])
        if legacy is not None:
            with patch.object(legacy, "GATEWAYS", {"gw-alpha", "gw-beta"}):
                self.assertEqual(got_models_gw, legacy.parse_models(self.models_in))

        got_models_bare = gs.parse_models(self.models_in)
        self.assertEqual(got_models_bare, self.expected["parse_models_bare"])
        if legacy is not None:
            with patch.object(legacy, "GATEWAYS", set()):
                self.assertEqual(got_models_bare, legacy.parse_models(self.models_in))
        for bad in ("", "header only\n", "  group/only-alias\n  auto/only-auto\n"):
            with self.assertRaises(RuntimeError):
                gs.parse_models(bad)
            if legacy is not None:
                with self.assertRaises(RuntimeError):
                    legacy.parse_models(bad)

        got_usage = gs.parse_usage(self.usage_in)
        self.assertEqual(got_usage, self.expected["parse_usage"])
        got_stats = gs.usage_stats(got_usage)
        self.assertEqual(got_stats, self.expected["usage_stats"])
        if legacy is not None:
            self.assertEqual(got_usage, legacy.parse_usage(self.usage_in))
            self.assertEqual(got_stats, legacy.usage_stats(got_usage))
        for bad in ("", "foo,bar\n1,2\n", "time,model\n2026-11-23T00:00:00Z,m1\n"):
            with self.assertRaises(RuntimeError):
                gs.parse_usage(bad)
            if legacy is not None:
                with self.assertRaises(RuntimeError):
                    legacy.parse_usage(bad)

        addr = mail_address("operator-one", "example.invalid")
        payload = {"note": f"contact {addr}", "items": [addr, 7, None]}
        scrubbed = gs.scrub(payload)
        self.assertEqual(
            scrubbed,
            {"note": "contact [redacted]", "items": ["[redacted]", 7, None]},
        )
        with self.assertRaises(RuntimeError):
            gs.load_json("{bad")
        if legacy is not None:
            self.assertEqual(scrubbed, legacy.scrub(payload))
            self.assertEqual(
                gs.code("sub-alpha", "acct-1"),
                legacy.code("sub-alpha", "acct-1"),
            )
            self.assertEqual(
                gs.row("c", "a", "w", 0.5, None, False, "2026-11-23T00:00:00Z", "gw", kind="subscription"),
                legacy.row("c", "a", "w", 0.5, None, False, "2026-11-23T00:00:00Z", "gw", kind="subscription"),
            )
            with self.assertRaises(RuntimeError):
                legacy.load_json("{bad")


class FetchLayerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.quota_text = (FIXTURES_DIR / "quota.json").read_text(encoding="utf-8")
        self.models_text = (FIXTURES_DIR / "models.txt").read_text(encoding="utf-8")
        self.usage_text = (FIXTURES_DIR / "usage.csv").read_text(encoding="utf-8")
        self.now = datetime(2026, 11, 23, 12, 5, 0, tzinfo=timezone.utc)

    def test_fetch_snapshot_happy_path_and_argv(self) -> None:
        seen_argvs = []

        def fake_runner(argv, timeout_s, max_output_bytes, env):
            seen_argvs.append(list(argv))
            sub = argv[-1]
            if argv[-2:] == ["quota", "--json"]:
                return 0, self.quota_text, None
            if sub == "models":
                return 0, self.models_text, None
            if argv[-3:] == ["--csv", "--last", "12h"]:
                return 0, self.usage_text, None
            return 1, "", "unexpected_cmd"

        snap = gs.fetch_snapshot(
            ["/opt/workro-example/bin/gw", "--profile", "readonly"],
            window="12h",
            origin="gw-east",
            gateways=("gw-alpha", "gw-beta"),
            channel_of={"sub-alpha": "chan-alpha"},
            runner=fake_runner,
            now=self.now,
        )
        self.assertEqual(
            seen_argvs,
            [
                ["/opt/workro-example/bin/gw", "--profile", "readonly", "quota", "--json"],
                ["/opt/workro-example/bin/gw", "--profile", "readonly", "models"],
                [
                    "/opt/workro-example/bin/gw",
                    "--profile",
                    "readonly",
                    "usage",
                    "--csv",
                    "--last",
                    "12h",
                ],
            ],
        )
        self.assertEqual(snap["status"], "ok")
        self.assertEqual(snap["read_at"], "2026-11-23T12:05:00Z")
        self.assertEqual(snap["origin"], "gw-east")
        self.assertEqual(snap["window"], "12h")
        self.assertEqual(snap["sources"]["quota"], {"status": "ok", "error": None})
        self.assertEqual(snap["sources"]["models"], {"status": "ok", "error": None})
        self.assertEqual(snap["sources"]["usage"], {"status": "ok", "error": None})
        self.assertTrue(any(r["channel"] == "chan-alpha" for r in snap["quota"]))
        self.assertTrue(len(snap["models"]) > 0)
        self.assertEqual(len(snap["usage"]), 7)

    def test_fetch_snapshot_loads_config_json(self) -> None:
        with config_test_dir() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "gateway_cmd": "/opt/workro-example/bin/gw",
                        "gateway_prefix": "gw-alpha",
                        "gateway_usage_window": "6h",
                        "gateway_origin": "cfg-origin",
                        "gateway_channel_of": {"pay-beta": "chan-beta"},
                        "gateway_subscription_providers": ["sub-alpha"],
                        "gateway_timeout_s": 15,
                        "gateway_max_output_bytes": 65536,
                    }
                ),
                encoding="utf-8",
            )
            loaded, err = gs.load_gateway_snapshot_config(config_dir=tmp)
            self.assertIsNone(err)
            assert loaded is not None
            self.assertEqual(loaded["gateway_argv"], ("/opt/workro-example/bin/gw",))
            self.assertEqual(loaded["gateways"], ("gw-alpha",))
            self.assertEqual(loaded["subscription_providers"], ("sub-alpha",))

            def fake_runner(argv, timeout_s, max_output_bytes, env):
                self.assertEqual(timeout_s, 15.0)
                self.assertEqual(max_output_bytes, 65536)
                if argv[1:] == ["quota", "--json"]:
                    return 0, self.quota_text, None
                if argv[1:] == ["models"]:
                    return 0, self.models_text, None
                if argv[1:] == ["usage", "--csv", "--last", "6h"]:
                    return 0, self.usage_text, None
                return 1, "", "unexpected"

            snap = gs.fetch_snapshot(config_dir=tmp, runner=fake_runner, now=self.now)
            self.assertEqual(snap["status"], "ok")
            self.assertEqual(snap["origin"], "cfg-origin")
            self.assertEqual(snap["window"], "6h")
            self.assertTrue(any(r["channel"] == "chan-beta" for r in snap["quota"]))

    def test_config_validation_fails_closed(self) -> None:
        called = []

        def must_not_run(*args, **kwargs):
            called.append(args)
            return 0, "", None

        # Missing config.json (canonical and non-canonical symlinked parent)
        with config_test_dir() as tmp:
            snap = gs.fetch_snapshot(config_dir=tmp, runner=must_not_run, now=self.now)
            self.assertEqual(snap["status"], "unknown")
            self.assertEqual(snap["sources"]["quota"]["error"], "missing_gateway_config")
            self.assertIsNone(snap["models"])
            self.assertIsNone(snap["usage"])
            self.assertEqual(snap["quota"][0]["source"], "unknown")

            # Missing config.json behind a symlinked parent dir still reports missing_gateway_config
            real_sub = Path(tmp) / "real-sub"
            real_sub.mkdir()
            sym_sub = Path(tmp) / "sym-sub"
            sym_sub.symlink_to(real_sub)
            snap_sym_missing = gs.fetch_snapshot(
                config_dir=sym_sub, runner=must_not_run, now=self.now
            )
            self.assertEqual(snap_sym_missing["status"], "unknown")
            self.assertEqual(
                snap_sym_missing["sources"]["quota"]["error"], "missing_gateway_config"
            )

            # Existing config.json behind a symlinked parent dir is rejected as invalid_gateway_config
            (real_sub / "config.json").write_text(
                json.dumps({"gateway_cmd": "/opt/bin/gw"}), encoding="utf-8"
            )
            snap_sym_present = gs.fetch_snapshot(
                config_dir=sym_sub, runner=must_not_run, now=self.now
            )
            self.assertEqual(snap_sym_present["status"], "unknown")
            self.assertEqual(
                snap_sym_present["sources"]["quota"]["error"], "invalid_gateway_config"
            )

            # A config folder path with a ".." step is rejected even though config.json is there
            (real_sub / "deep").mkdir()
            self.assertEqual(
                gs.load_gateway_snapshot_config(config_dir=f"{real_sub}/deep/.."),
                (None, "invalid_gateway_config"),
            )

            # Bad config.json texts are refused with their own error and run no command
            gw = {"gateway_argv": ["/opt/bin/gw"]}
            table_dir = Path(tmp) / "table-sub"
            table_dir.mkdir()
            for text, error in (
                ("{not json", "invalid_gateway_config"),
                ("[]", "invalid_gateway_config"),
                ("{}", "missing_gateway_cmd"),
                (json.dumps({"gateway_argv": ["/bin/sh"]}), "invalid_gateway_cmd"),
                (json.dumps({"gateway_cmd": "relative/gw"}), "invalid_gateway_cmd"),
                (json.dumps({**gw, "gateway_usage_window": "bogus"}), "invalid_usage_window"),
                (json.dumps({**gw, "gateway_subscription_providers": "sub-alpha"}),
                 "invalid_gateway_subscription_providers"),
            ):
                with self.subTest(text=text):
                    (table_dir / "config.json").write_text(text, encoding="utf-8")
                    self.assertEqual(gs.load_gateway_snapshot_config(config_dir=table_dir), (None, error))
                    snap = gs.fetch_snapshot(config_dir=table_dir, runner=must_not_run, now=self.now)
                    self.assertEqual((snap["status"], snap["sources"]["quota"]["error"]), ("unknown", error))
                    self.assertEqual(called, [])

            # Dangling symlink config.json is rejected as invalid_gateway_config (not missing)
            dangling_dir = Path(tmp) / "dangling-sub"
            dangling_dir.mkdir()
            (dangling_dir / "config.json").symlink_to(Path(tmp) / "does-not-exist.json")
            snap_dangling = gs.fetch_snapshot(
                config_dir=dangling_dir, runner=must_not_run, now=self.now
            )
            self.assertEqual(snap_dangling["status"], "unknown")
            self.assertEqual(
                snap_dangling["sources"]["quota"]["error"], "invalid_gateway_config"
            )

            # Symlinked config.json rejected
            real = Path(tmp) / "real.json"
            real.write_text(json.dumps({"gateway_cmd": "/opt/bin/gw"}), encoding="utf-8")
            (Path(tmp) / "config.json").symlink_to(real)
            snap_sym = gs.fetch_snapshot(config_dir=tmp, runner=must_not_run, now=self.now)
            self.assertEqual(snap_sym["status"], "unknown")
            self.assertEqual(snap_sym["sources"]["quota"]["error"], "invalid_gateway_config")

        # Forbidden launchers, relative paths, bad windows, bad limits
        for bad_cmd in (
            "/bin/sh",
            "/usr/bin/bash",
            "/usr/bin/python3",
            "relative/gw",
            "/opt/../bin/gw",
            ["/opt/bin/gw", "bad\narg"],
            [],
        ):
            snap = gs.fetch_snapshot(bad_cmd, runner=must_not_run, now=self.now)
            self.assertEqual(snap["status"], "unknown", f"cmd={bad_cmd!r}")
            self.assertEqual(snap["sources"]["quota"]["status"], "unknown")
            self.assertIsNone(snap["models"])
            self.assertIsNone(snap["usage"])

        for bad_win in ("", "0h", "-1h", "24h; id", "yesterday"):
            snap = gs.fetch_snapshot(
                "/opt/bin/gw", window=bad_win, runner=must_not_run, now=self.now
            )
            self.assertEqual(snap["status"], "unknown")
            self.assertEqual(snap["sources"]["usage"]["error"], "invalid_usage_window")

        for bad_to in (0, -5, True, float("nan"), float("inf"), 99999):
            snap = gs.fetch_snapshot(
                "/opt/bin/gw", timeout_s=bad_to, runner=must_not_run, now=self.now
            )
            self.assertEqual(snap["status"], "unknown")
            self.assertEqual(snap["sources"]["quota"]["error"], "invalid_timeout")

        for bad_max in (0, -1, True, 1.5, gs.MAX_OUTPUT_BYTES_LIMIT + 1):
            snap = gs.fetch_snapshot(
                "/opt/bin/gw", max_output_bytes=bad_max, runner=must_not_run, now=self.now
            )
            self.assertEqual(snap["status"], "unknown")
            self.assertEqual(snap["sources"]["quota"]["error"], "invalid_max_output_bytes")

        self.assertEqual(called, [])

    def test_partial_failure_and_malformed_csv_report_unknown(self) -> None:
        # Malformed CSV cases: empty, missing required header, NUL byte, unclosed quote, bad time
        for bad_csv in (
            "",
            "col_a,col_b\n1,2\n",
            "time,provider\n2026-11-23T00:00:00Z,\x00bad\n",
            'time,provider\n2026-11-23T00:00:00Z,"unclosed',
            "time,provider\nnot-a-time,sub-alpha\n",
        ):
            def runner(argv, timeout_s, max_output_bytes, env, csv_body=bad_csv):
                if argv[1:] == ["quota", "--json"]:
                    return 0, self.quota_text, None
                if argv[1:] == ["models"]:
                    return 0, self.models_text, None
                return 0, csv_body, None

            snap = gs.fetch_snapshot("/opt/bin/gw", runner=runner, now=self.now)
            self.assertEqual(snap["status"], "partial")
            self.assertEqual(snap["sources"]["quota"]["status"], "ok")
            self.assertEqual(snap["sources"]["models"]["status"], "ok")
            self.assertEqual(snap["sources"]["usage"]["status"], "unknown")
            self.assertIsNotNone(snap["sources"]["usage"]["error"])
            self.assertIsNone(snap["usage"])

            # Unknown usage MUST NOT summarize as zero paid calls
            summary = gs.summarize_usage(snap["usage"], subscription_providers=("sub-alpha",))
            self.assertEqual(summary["status"], "unknown")
            self.assertIsNone(summary["paid"])
            self.assertIsNone(summary["zero_paid_calls"])

    def test_corrupt_quota_and_unrecognized_models_report_unknown(self) -> None:
        addr = mail_address("leak-check", "example.invalid")

        def runner(argv, timeout_s, max_output_bytes, env):
            if argv[1:] == ["quota", "--json"]:
                return 0, "{not valid json", None
            if argv[1:] == ["models"]:
                return 0, "no indented models here\n", None
            return 1, "", f"failed for {addr}"

        snap = gs.fetch_snapshot("/opt/bin/gw", runner=runner, now=self.now)
        self.assertEqual(snap["status"], "unknown")
        self.assertEqual(snap["sources"]["quota"]["status"], "unknown")
        self.assertEqual(snap["quota"][0]["source"], "unknown")
        self.assertIsNone(snap["quota"][0]["remaining"])
        self.assertIsNone(snap["quota"][0]["held"])
        self.assertEqual(snap["sources"]["models"]["status"], "unknown")
        self.assertIsNone(snap["models"])
        self.assertEqual(snap["sources"]["usage"]["status"], "unknown")
        self.assertIsNone(snap["usage"])
        # Scrubbed error string
        self.assertNotIn(addr, snap["sources"]["usage"]["error"])
        self.assertIn("[redacted]", snap["sources"]["usage"]["error"])

    def test_real_subprocess_happy_timeout_oversized_and_failure(self) -> None:
        with config_test_dir() as tmp:
            tmp_path = Path(tmp)

            # 1. Real happy subprocess
            gw_ok = _write_fake_gateway(
                tmp_path,
                (
                    "import sys\n"
                    "from pathlib import Path\n"
                    f"fx = Path({str(FIXTURES_DIR)!r})\n"
                    "cmd = sys.argv[1]\n"
                    "if cmd == 'quota':\n"
                    "    sys.stdout.write((fx / 'quota.json').read_text(encoding='utf-8'))\n"
                    "elif cmd == 'models':\n"
                    "    sys.stdout.write((fx / 'models.txt').read_text(encoding='utf-8'))\n"
                    "elif cmd == 'usage':\n"
                    "    sys.stdout.write((fx / 'usage.csv').read_text(encoding='utf-8'))\n"
                    "else:\n"
                    "    sys.exit(2)\n"
                ),
                name="gw-ok",
            )
            snap_ok = gs.fetch_snapshot(str(gw_ok), gateways=("gw-alpha", "gw-beta"), now=self.now)
            self.assertEqual(snap_ok["status"], "ok")
            self.assertEqual(len(snap_ok["usage"]), 7)

            # 2. Real timeout subprocess
            gw_slow = _write_fake_gateway(
                tmp_path,
                "import time\ntime.sleep(5)\n",
                name="gw-slow",
            )
            snap_to = gs.fetch_snapshot(str(gw_slow), timeout_s=0.15, now=self.now)
            self.assertEqual(snap_to["status"], "unknown")
            for src in ("quota", "models", "usage"):
                self.assertEqual(snap_to["sources"][src]["status"], "unknown")
                self.assertEqual(snap_to["sources"][src]["error"], "timeout")

            # 3. Real oversized output subprocess
            gw_big = _write_fake_gateway(
                tmp_path,
                "import sys\nsys.stdout.write('x' * 50000)\nsys.stdout.flush()\n",
                name="gw-big",
            )
            snap_big = gs.fetch_snapshot(
                str(gw_big), timeout_s=30.0, max_output_bytes=1024, now=self.now
            )
            self.assertEqual(snap_big["status"], "unknown")
            for src in ("quota", "models", "usage"):
                self.assertEqual(snap_big["sources"][src]["status"], "unknown")
                self.assertEqual(snap_big["sources"][src]["error"], "output_too_large")

            # 4. Real non-zero exit subprocess
            gw_fail = _write_fake_gateway(
                tmp_path,
                "import sys\nsys.exit(7)\n",
                name="gw-fail",
            )
            snap_fail = gs.fetch_snapshot(str(gw_fail), timeout_s=30.0, now=self.now)
            self.assertEqual(snap_fail["status"], "unknown")
            for src in ("quota", "models", "usage"):
                self.assertEqual(snap_fail["sources"][src]["error"], "exit_code_7")

            # 5. Real invalid UTF-8 subprocess
            gw_bad_utf8 = _write_fake_gateway(
                tmp_path,
                "import sys\nsys.stdout.buffer.write(b'\\xff\\xfe\\xfd')\n",
                name="gw-utf8",
            )
            snap_utf8 = gs.fetch_snapshot(str(gw_bad_utf8), timeout_s=30.0, now=self.now)
            self.assertEqual(snap_utf8["status"], "unknown")
            for src in ("quota", "models", "usage"):
                self.assertEqual(snap_utf8["sources"][src]["error"], "invalid_utf8")

            # 6. Missing binary
            snap_missing = gs.fetch_snapshot(
                str(tmp_path / "does-not-exist-gw"), timeout_s=30.0, now=self.now
            )
            self.assertEqual(snap_missing["status"], "unknown")
            self.assertEqual(snap_missing["sources"]["quota"]["error"], "command_not_found")

    def test_oversized_output_enforced_for_mock_runner(self) -> None:
        def big_runner(argv, timeout_s, max_output_bytes, env):
            return 0, "a" * (max_output_bytes + 1), None

        snap = gs.fetch_snapshot(
            "/opt/bin/gw", max_output_bytes=64, runner=big_runner, now=self.now
        )
        self.assertEqual(snap["status"], "unknown")
        self.assertEqual(snap["sources"]["usage"]["error"], "output_too_large")
        self.assertIsNone(snap["usage"])


class UsageSummaryTests(unittest.TestCase):
    def setUp(self) -> None:
        usage_text = (FIXTURES_DIR / "usage.csv").read_text(encoding="utf-8")
        self.rows = gs.parse_usage(usage_text)

    def test_paid_vs_subscription_split(self) -> None:
        summary = gs.summarize_usage(self.rows, subscription_providers=("sub-alpha",))
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["subscription_providers"], ["sub-alpha"])
        self.assertFalse(summary["zero_paid_calls"])

        self.assertEqual(
            summary["by_provider"]["sub-alpha"],
            {
                "calls": 3,
                "ok_calls": 2,
                "failed_calls": 1,
                "auto_calls": 0,
                "cost": 0.0,
                "last_ok": "2026-11-23T10:00:00Z",
                "billing": "subscription",
            },
        )
        self.assertEqual(
            summary["by_provider"]["pay-beta"],
            {
                "calls": 3,
                "ok_calls": 2,
                "failed_calls": 1,
                "auto_calls": 2,
                "cost": 0.623457,
                "last_ok": "2026-11-23T16:45:00Z",
                "billing": "paid",
            },
        )
        self.assertEqual(
            summary["by_provider"]["?"],
            {
                "calls": 1,
                "ok_calls": 1,
                "failed_calls": 0,
                "auto_calls": 0,
                "cost": 0.0,
                "last_ok": "2026-11-23T11:55:00Z",
                "billing": "paid",
            },
        )

        self.assertEqual(summary["subscription"]["calls"], 3)
        self.assertEqual(summary["subscription"]["cost"], 0.0)
        self.assertEqual(summary["subscription"]["providers"], ["sub-alpha"])

        self.assertEqual(summary["paid"]["calls"], 4)
        self.assertEqual(summary["paid"]["cost"], 0.623457)
        self.assertEqual(summary["paid"]["providers"], ["?", "pay-beta"])

        self.assertEqual(summary["total"]["calls"], 7)
        self.assertEqual(summary["total"]["cost"], 0.623457)

    def test_subscription_only_workload_reports_zero_paid_calls(self) -> None:
        sub_only = [r for r in self.rows if r["p"] == "sub-alpha"]
        summary = gs.summarize_usage(sub_only, subscription_providers=("sub-alpha",))
        self.assertEqual(summary["status"], "ok")
        self.assertTrue(summary["zero_paid_calls"])
        self.assertEqual(summary["subscription"]["calls"], 3)
        self.assertEqual(summary["paid"]["calls"], 0)
        self.assertEqual(summary["paid"]["cost"], 0.0)
        self.assertEqual(summary["paid"]["providers"], [])

    def test_empty_measured_usage_vs_unknown_usage(self) -> None:
        empty = gs.summarize_usage([], subscription_providers=("sub-alpha",))
        self.assertEqual(empty["status"], "ok")
        self.assertEqual(empty["total"]["calls"], 0)
        self.assertTrue(empty["zero_paid_calls"])

        for bad in (
            None,
            "not-a-list",
            ["not-a-dict"],
            [{"p": "", "c": 0.0}],
            [{"p": "sub-alpha", "c": float("nan")}],
            [{"p": "sub-alpha", "c": True}],
        ):
            unk = gs.summarize_usage(bad, subscription_providers=("sub-alpha",))
            self.assertEqual(unk["status"], "unknown", f"bad={bad!r}")
            self.assertIsNone(unk["subscription"])
            self.assertIsNone(unk["paid"])
            self.assertIsNone(unk["total"])
            self.assertIsNone(unk["zero_paid_calls"])


class ShadowReconciliationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.quota_in = json.loads(
            (FIXTURES_DIR / "quota.json").read_text(encoding="utf-8")
        )
        self.models_in = (FIXTURES_DIR / "models.txt").read_text(encoding="utf-8")
        self.usage_in = (FIXTURES_DIR / "usage.csv").read_text(encoding="utf-8")
        self.now = datetime(2026, 11, 23, 12, 5, 0, tzinfo=timezone.utc)
        self.legacy_quota = gs.norm_quota(self.quota_in, "remote", now=self.now)
        self.snap = {
            "read_at": gs.iso(self.now),
            "origin": "gateway",
            "window": "24h",
            "status": "ok",
            "quota": gs.norm_quota(self.quota_in, "gateway", now=self.now),
            "models": gs.parse_models(self.models_in, gateways=("gw-alpha", "gw-beta")),
            "usage": gs.parse_usage(self.usage_in),
            "sources": {
                "quota": {"status": "ok", "error": None},
                "models": {"status": "ok", "error": None},
                "usage": {"status": "ok", "error": None},
            },
        }

    def test_exact_match_ignores_origin_by_default(self) -> None:
        report = gs.compare_with_legacy(self.snap, self.legacy_quota)
        self.assertEqual(report["status"], "match")
        self.assertEqual(report["matched"], len(self.legacy_quota))
        self.assertEqual(report["only_in_snapshot"], [])
        self.assertEqual(report["only_in_legacy"], [])
        self.assertEqual(report["value_diffs"], [])

        strict = gs.compare_with_legacy(
            self.snap, self.legacy_quota, ignore_fields=()
        )
        self.assertEqual(strict["status"], "diff")
        self.assertEqual(len(strict["value_diffs"]), len(self.legacy_quota))
        self.assertIn("origin", strict["value_diffs"][0]["diffs"])

    def test_detects_value_diffs_missing_extra_and_duplicates(self) -> None:
        modified_legacy = [dict(r) for r in self.legacy_quota]
        # Modify remaining on row 0
        modified_legacy[0]["remaining"] = 0.5
        # Remove last row from legacy -> appears as only_in_snapshot
        removed = modified_legacy.pop()
        # Add an extra legacy row -> appears as only_in_legacy
        extra_leg = gs.row(
            "sub-extra", "deadbe", "5 hours", 0.9, None, False, gs.iso(self.now), "remote", kind="subscription"
        )
        modified_legacy.append(extra_leg)
        # Add duplicate key in legacy
        modified_legacy.append(dict(modified_legacy[1]))

        report = gs.compare_with_legacy(self.snap, modified_legacy)
        self.assertEqual(report["status"], "diff")
        self.assertEqual(len(report["value_diffs"]), 1)
        self.assertEqual(
            report["value_diffs"][0]["diffs"]["remaining"],
            {"snapshot": 0.755, "legacy": 0.5},
        )
        self.assertEqual(len(report["only_in_snapshot"]), 1)
        self.assertEqual(
            report["only_in_snapshot"][0]["key"],
            {
                "channel": removed["channel"],
                "account": removed["account"],
                "window": removed["window"],
            },
        )
        self.assertEqual(len(report["only_in_legacy"]), 1)
        self.assertEqual(report["only_in_legacy"][0]["key"]["channel"], "sub-extra")
        self.assertEqual(len(report["duplicates"]["legacy"]), 1)

    def test_unknown_source_or_legacy_unknown_reports_unknown(self) -> None:
        failed_snap = dict(self.snap)
        failed_snap["quota"] = [gs.unknown_row("gateway", "*", "timeout", read_at=gs.iso(self.now))]
        failed_snap["sources"] = dict(self.snap["sources"])
        failed_snap["sources"]["quota"] = {"status": "unknown", "error": "timeout"}

        rep1 = gs.compare_with_legacy(failed_snap, self.legacy_quota)
        self.assertEqual(rep1["status"], "unknown")
        self.assertTrue(len(rep1["snapshot_unknown"]) >= 1)

        leg_with_unk = list(self.legacy_quota) + [
            gs.unknown_row("remote", "*", "ssh_failed", read_at=gs.iso(self.now))
        ]
        rep2 = gs.compare_with_legacy(self.snap, leg_with_unk)
        self.assertEqual(rep2["status"], "unknown")
        self.assertEqual(len(rep2["legacy_unknown"]), 1)

    def test_channel_filter_and_models_usage_sections(self) -> None:
        rep_ch = gs.compare_with_legacy(
            self.snap, self.legacy_quota, channels=("sub-alpha",)
        )
        self.assertEqual(rep_ch["status"], "match")
        self.assertEqual(rep_ch["snapshot_count"], 6)
        self.assertEqual(rep_ch["legacy_count"], 6)

        rep_m = gs.compare_with_legacy(
            self.snap, list(self.snap["models"]), section="models"
        )
        self.assertEqual(rep_m["status"], "match")

        rep_u = gs.compare_with_legacy(
            self.snap, list(self.snap["usage"]), section="usage"
        )
        self.assertEqual(rep_u["status"], "match")

        with self.assertRaises(ValueError):
            gs.compare_with_legacy(self.snap, [], section="invalid")


if __name__ == "__main__":
    unittest.main()
