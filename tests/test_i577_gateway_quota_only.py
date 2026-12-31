"""Regression tests for Item 577 Card c9b (D6-04): quota_only=True gateway snapshot."""

from __future__ import annotations

from datetime import datetime, timezone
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
from workro import readings

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "gateway_snapshot"
LIMITS_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "readings" / "limits.example.json"
GW_CMD = "/opt/workro-example/bin/gw"
AGY_CMD = ["/opt/workro-example/bin/agy", "-p", "/usage", "--output-format", "json"]


def _local_cmd(argv, timeout=None, env=None):
    if "worker-list" in argv:
        return 0, '{"ok": true, "result": {"workers": []}}'
    if argv[:1] == ["ps"]:
        return 0, ""
    raise AssertionError(f"unexpected local command: {argv!r}")


def _write_fake_gateway(directory: Path, body: str, name: str = "fake-gw") -> Path:
    script = directory / name
    script.write_text("#!" + sys.executable + "\n" + body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


class GatewayQuotaOnlyTests(unittest.TestCase):
    _PRESERVED_ENV_KEYS = (
        "PATH",
        "PYTHONPATH",
        "PYTHONHOME",
        "TMPDIR",
        "TMP",
        "TEMP",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "SYSTEMROOT",
        "PATHEXT",
        "COMSPEC",
    )

    def setUp(self) -> None:
        self._base_env = {k: os.environ[k] for k in self._PRESERVED_ENV_KEYS if k in os.environ}
        self._iso_tmp = config_test_dir()
        self.addCleanup(self._iso_tmp.cleanup)
        iso_root = Path(os.path.realpath(self._iso_tmp.name))
        self.iso_home = iso_root / "home"
        self.iso_home.mkdir()
        self.iso_xdg_config = self.iso_home / ".config"
        self.iso_cfg = self.iso_xdg_config / "workro"
        self.iso_state = iso_root / "state"
        self.iso_state.mkdir()
        env_patch = patch.dict(os.environ, self._clean_env(self.iso_cfg), clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.quota_text = (FIXTURES_DIR / "quota.json").read_text(encoding="utf-8")
        self.models_text = (FIXTURES_DIR / "models.txt").read_text(encoding="utf-8")
        self.usage_text = (FIXTURES_DIR / "usage.csv").read_text(encoding="utf-8")
        self.now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        self.fixture_now = datetime(2026, 11, 23, 12, 5, 0, tzinfo=timezone.utc)

    def _clean_env(self, cfg: Path) -> dict[str, str]:
        env = dict(self._base_env)
        env.setdefault("PATH", os.defpath)
        env["HOME"] = str(self.iso_home)
        env["XDG_CONFIG_HOME"] = str(self.iso_xdg_config)
        env["XDG_CACHE_HOME"] = str(self.iso_home / ".cache")
        env["XDG_STATE_HOME"] = str(self.iso_home / ".local" / "state")
        env["WORKRO_CONFIG_DIR"] = str(cfg)
        env["WORKRO_STATE_DIR"] = str(self.iso_state)
        return env

    def _write_readings_config(
        self,
        cfg: Path,
        *,
        extra_config: dict | None = None,
        readings_map: dict | None = None,
    ) -> None:
        doc: dict = {"gateway_cmd": GW_CMD, "gateway_usage_window": "24h"}
        if extra_config:
            doc.update(extra_config)
        (cfg / "config.json").write_text(json.dumps(doc), encoding="utf-8")
        (cfg / "limits.json").write_bytes(LIMITS_FIXTURE.read_bytes())
        rmap = readings_map or {
            "lanes": {
                "codex": {"group": "group-a", "family": "openai", "required_windows": ["5h", "7d"]},
                "agy": {"group": "google", "family": "google", "required_windows": ["5h", "7d"]},
            },
            "providers": {},
        }
        (cfg / "readings-map.json").write_text(json.dumps(rmap), encoding="utf-8")

    def test_readings_snapshot_invokes_only_quota_and_matches_full_snapshot(self) -> None:
        quota_payload = json.dumps([
            {
                "provider": "codex",
                "user": "acct-c9b",
                "readAt": "2026-12-09T17:47:29Z",
                "kind": "subscription",
                "windows": [
                    {"name": "5 hours", "remaining": 88, "resetsAt": "2026-12-09T22:47:00Z"},
                    {"name": "7 days", "remaining": 64, "resetsAt": "2026-12-16T17:47:00Z"},
                ],
            },
        ])
        seen_readings_argvs: list[list[str]] = []

        def strict_quota_only_runner(argv, timeout_s, max_output_bytes, env):
            seen_readings_argvs.append(list(argv))
            if list(argv) == [GW_CMD, "quota", "--json"]:
                return 0, quota_payload, None
            raise AssertionError(f"readings.snapshot() must not invoke non-quota cmd: {argv!r}")

        def full_runner(argv, timeout_s, max_output_bytes, env):
            if argv[1:] == ["quota", "--json"]:
                return 0, quota_payload, None
            if argv[1:] == ["models"]:
                return 0, self.models_text, None
            if argv[1:] == ["usage", "--csv", "--last", "24h"]:
                return 0, self.usage_text, None
            raise AssertionError(f"unexpected cmd: {argv!r}")

        with config_test_dir() as raw:
            cfg = Path(os.path.realpath(raw))
            self._write_readings_config(cfg)
            with patch.dict(os.environ, self._clean_env(cfg), clear=True):
                snap = readings.snapshot(
                    config_dir=cfg,
                    now=self.now,
                    run_cmd=_local_cmd,
                    gateway_runner=strict_quota_only_runner,
                )
                self.assertEqual(seen_readings_argvs, [[GW_CMD, "quota", "--json"]])
                self.assertNotIn("reason", snap)
                self.assertTrue(snap["capacity_fresh"])
                self.assertEqual(snap["taken_at"], "2026-12-09T17:47:29Z")

                full_gw = gs.fetch_snapshot(config_dir=cfg, now=self.now, runner=full_runner, quota_only=False)
                rmap = readings.load_readings_map(cfg / "readings-map.json")
                full_accounts, full_gen, full_fresh = readings._accounts_from_gateway_snapshot(
                    full_gw, rmap, self.now, 600, config_dir=cfg,
                )
                self.assertEqual(snap["accounts"], full_accounts)
                self.assertEqual(snap["capacity_fresh"], full_fresh)
                self.assertEqual(snap["taken_at"], full_gen.strftime("%Y-%m-%dT%H:%M:%SZ"))

    def test_readings_snapshot_quota_only_still_runs_configured_agy_quota(self) -> None:
        agy_doc = {
            "status": "SUCCESS",
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"window": "5h", "remaining_fraction": 0.85, "reset_time": "2099-01-01T00:00:00Z"},
                                {"window": "weekly", "remaining_fraction": 0.72, "reset_time": "2099-01-01T00:00:00Z"},
                            ],
                        },
                    ],
                },
            },
        }
        seen_argvs: list[list[str]] = []

        def runner(argv, timeout_s, max_output_bytes, env):
            seen_argvs.append(list(argv))
            if list(argv) == [GW_CMD, "quota", "--json"]:
                return 0, "[]", None
            if list(argv) == AGY_CMD:
                return 0, json.dumps(agy_doc), None
            raise AssertionError(f"unexpected non-quota invocation: {argv!r}")

        with config_test_dir() as raw:
            cfg = Path(os.path.realpath(raw))
            self._write_readings_config(
                cfg,
                extra_config={"agy_quota_argv": AGY_CMD, "agy_quota_account": "a1"},
            )
            with patch.dict(os.environ, self._clean_env(cfg), clear=True):
                snap = readings.snapshot(
                    config_dir=cfg,
                    now=self.now,
                    run_cmd=_local_cmd,
                    gateway_runner=runner,
                )
        self.assertEqual(seen_argvs, [[GW_CMD, "quota", "--json"], AGY_CMD])
        self.assertTrue(snap["capacity_fresh"])
        self.assertEqual(len(snap["accounts"]), 1)
        self.assertEqual(snap["accounts"][0]["lane"], "agy")
        self.assertEqual(snap["accounts"][0]["state"], "enough")
        self.assertEqual(snap["accounts"][0]["windows"], {"5h": 85, "7d": 72})

    def test_fetch_snapshot_default_and_quota_only_false_fetch_all_three_sources(self) -> None:
        expected_argvs = [
            [GW_CMD, "quota", "--json"],
            [GW_CMD, "models"],
            [GW_CMD, "usage", "--csv", "--last", "12h"],
        ]

        def make_runner(bucket: list[list[str]]):
            def runner(argv, timeout_s, max_output_bytes, env):
                bucket.append(list(argv))
                if argv[1:] == ["quota", "--json"]:
                    return 0, self.quota_text, None
                if argv[1:] == ["models"]:
                    return 0, self.models_text, None
                if argv[1:] == ["usage", "--csv", "--last", "12h"]:
                    return 0, self.usage_text, None
                return 1, "", "unexpected_cmd"
            return runner

        default_calls: list[list[str]] = []
        default_snap = gs.fetch_snapshot(
            GW_CMD,
            window="12h",
            gateways=("gw-alpha", "gw-beta"),
            runner=make_runner(default_calls),
            now=self.fixture_now,
        )

        explicit_calls: list[list[str]] = []
        explicit_snap = gs.fetch_snapshot(
            GW_CMD,
            window="12h",
            gateways=("gw-alpha", "gw-beta"),
            runner=make_runner(explicit_calls),
            now=self.fixture_now,
            quota_only=False,
        )

        self.assertEqual(default_calls, expected_argvs)
        self.assertEqual(explicit_calls, expected_argvs)
        self.assertEqual(default_snap, explicit_snap)
        self.assertEqual(explicit_snap["status"], "ok")
        self.assertEqual(set(explicit_snap["sources"].keys()), {"quota", "models", "usage"})
        self.assertTrue(len(explicit_snap["quota"]) > 0)
        self.assertTrue(len(explicit_snap["models"]) > 0)
        self.assertEqual(len(explicit_snap["usage"]), 7)

    def test_fetch_snapshot_quota_only_true_skips_models_and_usage_and_matches_quota_rows(self) -> None:
        full_snap = gs.fetch_snapshot(
            GW_CMD,
            window="12h",
            gateways=("gw-alpha", "gw-beta"),
            runner=lambda argv, *_: (
                (0, self.quota_text, None) if argv[1:] == ["quota", "--json"]
                else (0, self.models_text, None) if argv[1:] == ["models"]
                else (0, self.usage_text, None)
            ),
            now=self.fixture_now,
            quota_only=False,
        )

        calls: list[list[str]] = []

        def quota_only_runner(argv, timeout_s, max_output_bytes, env):
            calls.append(list(argv))
            if argv[1:] == ["quota", "--json"]:
                return 0, self.quota_text, None
            raise AssertionError(f"models/usage must not be invoked: {argv!r}")

        q_snap = gs.fetch_snapshot(
            GW_CMD,
            window="12h",
            gateways=("gw-alpha", "gw-beta"),
            runner=quota_only_runner,
            now=self.fixture_now,
            quota_only=True,
        )
        self.assertEqual(calls, [[GW_CMD, "quota", "--json"]])
        self.assertEqual(q_snap["status"], "ok")
        self.assertEqual(q_snap["read_at"], full_snap["read_at"])
        self.assertEqual(q_snap["origin"], full_snap["origin"])
        self.assertEqual(q_snap["window"], full_snap["window"])
        self.assertEqual(q_snap["quota"], full_snap["quota"])
        self.assertIsNone(q_snap["models"])
        self.assertIsNone(q_snap["usage"])
        self.assertEqual(q_snap["sources"], {"quota": {"status": "ok", "error": None}})

    def test_quota_only_true_fails_closed_on_errors_timeouts_and_bad_inputs(self) -> None:
        leaked_email = mail_address("quota-err", "example.invalid")
        cases = (
            ("timeout", lambda *_: (None, "", "timeout"), "timeout"),
            ("exit_nonzero", lambda *_: (7, "", None), "exit_code_7"),
            ("corrupt_json", lambda *_: (0, "{bad json", None), "corrupt JSON"),
            ("non_list_json", lambda *_: (0, "{}", None), "JSON payload is not a list"),
            ("oversized", lambda _a, _t, m, _e: (0, "x" * (m + 1), None), "output_too_large"),
            ("invalid_utf8", lambda *_: (0, "", "invalid_utf8"), "invalid_utf8"),
            ("email_redacted", lambda *_: (None, "", f"failed for {leaked_email}"), "failed for [redacted]"),
        )
        for label, runner, expected_err in cases:
            with self.subTest(case=label):
                seen: list[list[str]] = []

                def tracked(argv, timeout_s, max_output_bytes, env, fn=runner):
                    seen.append(list(argv))
                    return fn(argv, timeout_s, max_output_bytes, env)

                snap = gs.fetch_snapshot(
                    GW_CMD,
                    max_output_bytes=128,
                    runner=tracked,
                    now=self.fixture_now,
                    quota_only=True,
                )
                self.assertEqual(seen, [[GW_CMD, "quota", "--json"]])
                self.assertEqual(snap["status"], "unknown")
                self.assertEqual(snap["sources"], {"quota": {"status": "unknown", "error": expected_err}})
                self.assertEqual(len(snap["quota"]), 1)
                self.assertEqual(snap["quota"][0]["source"], "unknown")
                self.assertEqual(snap["quota"][0]["error"], expected_err)
                self.assertIsNone(snap["quota"][0]["remaining"])
                self.assertIsNone(snap["models"])
                self.assertIsNone(snap["usage"])
                self.assertNotIn(leaked_email, json.dumps(snap))

        # Config and parameter validation fail closed without running anything
        never_ran: list[list[str]] = []

        def must_not_run(argv, *args):
            never_ran.append(list(argv))
            return 0, "[]", None

        bad_cmd_snap = gs.fetch_snapshot("/bin/sh", runner=must_not_run, now=self.fixture_now, quota_only=True)
        self.assertEqual(bad_cmd_snap["status"], "unknown")
        self.assertEqual(bad_cmd_snap["sources"], {"quota": {"status": "unknown", "error": "invalid_gateway_cmd"}})

        bad_to_snap = gs.fetch_snapshot(GW_CMD, timeout_s=0, runner=must_not_run, now=self.fixture_now, quota_only=True)
        self.assertEqual(bad_to_snap["status"], "unknown")
        self.assertEqual(bad_to_snap["sources"], {"quota": {"status": "unknown", "error": "invalid_timeout"}})

        for bad_flag in ("false", 1, None):
            bad_flag_snap = gs.fetch_snapshot(
                GW_CMD, runner=must_not_run, now=self.fixture_now, quota_only=bad_flag,  # type: ignore[arg-type]
            )
            self.assertEqual(bad_flag_snap["status"], "unknown")
            self.assertEqual(bad_flag_snap["sources"]["quota"]["error"], "invalid_quota_only")

        self.assertEqual(never_ran, [])

    def test_quota_only_true_real_subprocess_timeout_and_readings_fail_closed(self) -> None:
        with config_test_dir() as raw:
            tmp_path = Path(os.path.realpath(raw))
            gw_slow = _write_fake_gateway(
                tmp_path,
                "import time\ntime.sleep(5)\n",
                name="gw-slow",
            )
            snap_to = gs.fetch_snapshot(str(gw_slow), timeout_s=0.15, now=self.fixture_now, quota_only=True)
            self.assertEqual(snap_to["status"], "unknown")
            self.assertEqual(snap_to["sources"], {"quota": {"status": "unknown", "error": "timeout"}})
            self.assertEqual(snap_to["quota"][0]["source"], "unknown")
            self.assertIsNone(snap_to["models"])
            self.assertIsNone(snap_to["usage"])

            # Readings with timeout / corrupt quota stays strictly fail-closed and never calls models/usage
            self._write_readings_config(tmp_path)
            for label, result in (
                ("timeout", (None, "", "timeout")),
                ("exit_code", (2, "", None)),
                ("corrupt_json", (0, "{not-json", None)),
            ):
                with self.subTest(readings_failure=label):
                    calls: list[list[str]] = []

                    def failing_runner(argv, timeout_s, max_output_bytes, env, res=result):
                        calls.append(list(argv))
                        if argv[1:] == ["quota", "--json"]:
                            return res
                        raise AssertionError(f"unexpected call on failure path: {argv!r}")

                    with patch.dict(os.environ, self._clean_env(tmp_path), clear=True):
                        rsnap = readings.snapshot(
                            config_dir=tmp_path,
                            now=self.now,
                            run_cmd=_local_cmd,
                            gateway_runner=failing_runner,
                        )
                    self.assertEqual(calls, [[GW_CMD, "quota", "--json"]])
                    self.assertFalse(rsnap["capacity_fresh"])
                    self.assertEqual(rsnap["accounts"], [])
                    self.assertEqual(rsnap["key_allow"], [])

            # Stale quota timestamp still forces unknown / capacity_fresh=False
            stale_quota = json.dumps([
                {
                    "provider": "codex",
                    "user": "acct-stale",
                    "readAt": "2026-12-09T12:00:00Z",
                    "kind": "subscription",
                    "windows": [
                        {"name": "5 hours", "remaining": 90, "resetsAt": "2026-12-09T22:47:00Z"},
                        {"name": "7 days", "remaining": 80, "resetsAt": "2026-12-16T17:47:00Z"},
                    ],
                },
            ])
            stale_calls: list[list[str]] = []

            def stale_runner(argv, timeout_s, max_output_bytes, env):
                stale_calls.append(list(argv))
                if argv[1:] == ["quota", "--json"]:
                    return 0, stale_quota, None
                raise AssertionError(f"unexpected call: {argv!r}")

            with patch.dict(os.environ, self._clean_env(tmp_path), clear=True):
                stale_snap = readings.snapshot(
                    config_dir=tmp_path,
                    now=self.now,
                    run_cmd=_local_cmd,
                    gateway_runner=stale_runner,
                )
            self.assertEqual(stale_calls, [[GW_CMD, "quota", "--json"]])
            self.assertFalse(stale_snap["capacity_fresh"])
            self.assertEqual(len(stale_snap["accounts"]), 1)
            self.assertEqual(stale_snap["accounts"][0]["state"], "unknown")


if __name__ == "__main__":
    unittest.main()
