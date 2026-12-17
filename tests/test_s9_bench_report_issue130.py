"""Regression tests for public issue 130 in bench_report."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from workro.bench_report import render_bench_report
from workro.cli import main as cli_main
from workro.ledger import Ledger


def _event(kind, node, timestamp, **extra):
    row = {
        "type": kind,
        "node": node,
        "timestamp": timestamp,
        "attempt": extra.pop("attempt", 1),
        "fence": extra.pop("fence", 1),
    }
    row.update(extra)
    return row


class BenchReportIssue130Tests(unittest.TestCase):
    def setUp(self):
        real_tmp = os.path.realpath(tempfile.gettempdir())
        self._tmp = tempfile.TemporaryDirectory(dir=real_tmp)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.state = str(self.root / "state")
        self.home = self.root / "home"
        self.home.mkdir()
        self._env = patch.dict(os.environ, {"HOME": str(self.home)})
        self._env.start()
        os.environ.pop("WORKRO_CONFIG_DIR", None)
        self.addCleanup(self._env.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def _invoke(self, args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli_main(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def _seed_paid_run(self, *, cost_usd=9):
        os.makedirs(os.path.join(self.state, "runs", "paid"), exist_ok=True)
        Ledger(self.state).append_many([
            _event(
                "submit",
                "paid-impl",
                "2026-12-09T10:00:00Z",
                node_type="implement",
                placement="cursor_cloud",
                lane="paid-lane",
                status="submitted",
            ),
            _event(
                "receipt",
                "paid-impl",
                "2026-12-09T10:05:00Z",
                node_type="implement",
                status="completed",
                exit_code=0,
                usage={"cost_usd": cost_usd},
            ),
        ])

    def _snapshot(self, *, read_at="2026-12-09T12:00:00Z", window="2h", rows=None):
        if rows is None:
            rows = [
                {"p": "sub-provider", "c": 4.0, "ok": True, "t": "2026-12-09T10:01:00Z"},
                {"p": "api-provider", "c": 1.5, "ok": True, "t": "2026-12-09T10:02:00Z"},
            ]
        return {
            "read_at": read_at,
            "window": window,
            "sources": {"usage": {"status": "ok"}},
            "subscription_providers": ["sub-provider"],
            "usage": rows,
        }

    def test_unconvertible_snapshot_windows_report_unknown_without_crashing(self):
        self._seed_paid_run()
        cfg = self.root / "gw-cfg"
        cfg.mkdir()
        (cfg / "config.json").write_text(
            json.dumps({
                "gateway_argv": ["/opt/workro-example/bin/gw"],
                "gateway_subscription_providers": ["sub-provider"],
            }),
            encoding="utf-8",
        )

        # Positive control: valid covering window computes exact paid_spend.
        valid = self._snapshot(window="2h")
        valid_row = json.loads(render_bench_report(self.state, as_json=True, snapshot=valid))["runs"][0]
        self.assertEqual(valid_row["paid_spend"], 1.5)

        bad_windows = [
            ("million_days_old_read_at", "2000-01-01T00:00:00Z", "1000000d"),
            ("million_days_recent_read_at", "2026-12-09T12:00:00Z", "1000000d"),
            ("timedelta_overflow_days", "2026-12-09T12:00:00Z", "1000000000d"),
            ("five_thousand_digits_seconds", "2026-12-09T12:00:00Z", ("9" * 5000) + "s"),
            ("five_thousand_digits_days", "2026-12-09T12:00:00Z", ("9" * 5000) + "d"),
            ("ten_thousand_digits_hours", "2026-12-09T12:00:00Z", "1" + ("0" * 10000) + "h"),
        ]
        for label, read_at, window in bad_windows:
            snap = self._snapshot(read_at=read_at, window=window)
            with self.subTest(case=label):
                text = render_bench_report(self.state, snapshot=snap)
                row = json.loads(render_bench_report(self.state, as_json=True, snapshot=snap))["runs"][0]
                self.assertEqual(row["paid_spend"], "unknown")
                self.assertIn("paid_spend: unknown\n", text)
                self.assertNotIn("paid_spend: 9", text)

                with patch("workro.bench_report.fetch_snapshot", return_value=dict(snap)):
                    code, stdout, stderr = self._invoke([
                        "bench-report", "--state-dir", self.state, "--config-dir", str(cfg), "--json",
                    ])
                self.assertEqual(code, 0, stderr)
                self.assertEqual(stderr, "")
                self.assertEqual(json.loads(stdout)["runs"][0]["paid_spend"], "unknown")

    def test_overflowing_snapshot_timestamps_report_unknown_without_crashing(self):
        self._seed_paid_run()
        cases = [
            ("read_at_tz_overflow", self._snapshot(read_at="9999-12-31T23:59:59-14:00", window="2h")),
            ("read_at_tz_underflow", self._snapshot(read_at="0001-01-01T00:00:00+14:00", window="2h")),
            (
                "row_timestamp_tz_overflow",
                self._snapshot(
                    read_at="2026-12-09T12:00:00Z",
                    window="2h",
                    rows=[{"p": "api-provider", "c": 1.5, "ok": True, "t": "9999-12-31T23:59:59-14:00"}],
                ),
            ),
        ]
        for label, snap in cases:
            with self.subTest(case=label):
                text = render_bench_report(self.state, snapshot=snap)
                row = json.loads(render_bench_report(self.state, as_json=True, snapshot=snap))["runs"][0]
                self.assertEqual(row["paid_spend"], "unknown")
                self.assertIn("paid_spend: unknown\n", text)

    def _assert_refused_config_source_reports_unknown(self, cfg_path: str):
        with patch("workro.bench_report.fetch_snapshot") as fetch:
            text = render_bench_report(self.state, config_dir=cfg_path)
            api_row = json.loads(render_bench_report(self.state, as_json=True, config_dir=cfg_path))["runs"][0]
            arg_code, arg_out, arg_err = self._invoke([
                "bench-report", "--state-dir", self.state, "--config-dir", cfg_path, "--json",
            ])
            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": cfg_path}):
                env_code, env_out, env_err = self._invoke([
                    "bench-report", "--state-dir", self.state, "--json",
                ])
                env_text_code, env_text_out, env_text_err = self._invoke([
                    "bench-report", "--state-dir", self.state,
                ])

        self.assertEqual(fetch.call_count, 0)
        self.assertEqual(api_row["paid_spend"], "unknown")
        self.assertIn("paid_spend: unknown\n", text)
        self.assertNotIn("paid_spend: 9", text)

        self.assertEqual((arg_code, arg_err), (0, ""))
        self.assertEqual(json.loads(arg_out)["runs"][0]["paid_spend"], "unknown")

        self.assertEqual((env_code, env_err), (0, ""))
        self.assertEqual(json.loads(env_out)["runs"][0]["paid_spend"], "unknown")

        self.assertEqual((env_text_code, env_text_err), (0, ""))
        self.assertIn("paid_spend: unknown\n", env_text_out)
        self.assertNotIn("paid_spend: 9", env_text_out)

    def test_symlinked_ancestor_existing_config_dir_reports_unknown_not_ledger(self):
        self._seed_paid_run()
        # Simulate macOS /var -> /private/var symlinked ancestor under a real temp root.
        private_var = self.root / "private_var"
        private_var.mkdir()
        sym_var = self.root / "var"
        sym_var.symlink_to(private_var)

        # Existing empty config dir behind symlinked ancestor (no config.json).
        (private_var / "empty-cfg").mkdir()
        # Existing config dir with valid gateway config behind symlinked ancestor.
        (private_var / "gw-cfg").mkdir()
        (private_var / "gw-cfg" / "config.json").write_text(
            json.dumps({
                "gateway_argv": ["/opt/workro-example/bin/gw"],
                "gateway_subscription_providers": ["sub-provider"],
            }),
            encoding="utf-8",
        )
        # Existing config dir with empty JSON object behind symlinked ancestor.
        (private_var / "empty-json-cfg").mkdir()
        (private_var / "empty-json-cfg" / "config.json").write_text("{}", encoding="utf-8")

        for label, rel in (
            ("empty_dir_under_symlinked_ancestor", "empty-cfg"),
            ("gw_config_under_symlinked_ancestor", "gw-cfg"),
            ("empty_json_under_symlinked_ancestor", "empty-json-cfg"),
        ):
            with self.subTest(case=label):
                self._assert_refused_config_source_reports_unknown(str(sym_var / rel))

    def test_other_refused_existing_config_dirs_report_unknown_not_ledger(self):
        self._seed_paid_run()
        real_empty = self.root / "real-empty"
        real_empty.mkdir()

        sym_empty = self.root / "sym-empty"
        sym_empty.symlink_to(real_empty)

        dangling_cfg = self.root / "dangling-cfg"
        dangling_cfg.symlink_to(self.root / "does-not-exist")

        dotdot_empty = os.path.join(str(real_empty), "..", "real-empty")
        repo_root = str(Path(__file__).resolve().parents[1])

        for label, cfg_path in (
            ("symlinked_empty_config_dir", str(sym_empty)),
            ("dangling_symlink_config_dir", str(dangling_cfg)),
            ("dotdot_empty_config_dir", dotdot_empty),
            ("git_checkout_config_dir", repo_root),
        ):
            with self.subTest(case=label):
                self._assert_refused_config_source_reports_unknown(cfg_path)

    def test_no_config_source_and_clean_unconfigured_dir_keep_ledger_fallback(self):
        self._seed_paid_run()

        with patch("workro.bench_report.fetch_snapshot") as fetch:
            api_row = json.loads(render_bench_report(self.state, as_json=True))["runs"][0]
            unset_code, unset_out, unset_err = self._invoke([
                "bench-report", "--state-dir", self.state, "--json",
            ])
            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": "   "}):
                blank_code, blank_out, blank_err = self._invoke([
                    "bench-report", "--state-dir", self.state, "--json",
                ])

            clean_empty = self.root / "clean-empty"
            clean_empty.mkdir()
            clean_empty_json = self.root / "clean-empty-json"
            clean_empty_json.mkdir()
            (clean_empty_json / "config.json").write_text("{}", encoding="utf-8")

            clean_cases = []
            for cfg in (clean_empty, clean_empty_json):
                arg_res = self._invoke([
                    "bench-report", "--state-dir", self.state, "--config-dir", str(cfg), "--json",
                ])
                with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(cfg)}):
                    env_res = self._invoke(["bench-report", "--state-dir", self.state, "--json"])
                clean_cases.append((arg_res, env_res))

        self.assertEqual(fetch.call_count, 0)
        self.assertEqual(api_row["paid_spend"], 9)
        self.assertEqual((unset_code, unset_err), (0, ""))
        self.assertEqual(json.loads(unset_out)["runs"][0]["paid_spend"], 9)
        self.assertEqual((blank_code, blank_err), (0, ""))
        self.assertEqual(json.loads(blank_out)["runs"][0]["paid_spend"], 9)
        for (arg_code, arg_out, arg_err), (env_code, env_out, env_err) in clean_cases:
            self.assertEqual((arg_code, arg_err), (0, ""))
            self.assertEqual(json.loads(arg_out)["runs"][0]["paid_spend"], 9)
            self.assertEqual((env_code, env_err), (0, ""))
            self.assertEqual(json.loads(env_out)["runs"][0]["paid_spend"], 9)


if __name__ == "__main__":
    unittest.main()
