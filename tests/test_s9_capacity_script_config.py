"""Sprint-9 s9-capacity-script-config acceptance tests (synthetic paths only, no skips)."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from tests import config_test_dir
from tests._helpers_readings_boundary import LIMITS_PATH, forbid_bash, ps_runner, run_gateway_snapshot
from tests._helpers_doctor import _clean_limits, _clean_routing, _live_local_lanes, _write_commands
from workro import cli, doctor, exec_local_config, gateway_snapshot, readings

NOW = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)


def _write_synthetic_cap_script(
    path: Path,
    *,
    claude_account: str,
    codex_account: str,
    marker: Path | None = None,
    mode: int = 0o755,
) -> Path:
    touch_line = f'touch "{marker}"\n' if marker is not None else ""
    body = (
        "#!/bin/sh\n"
        f"{touch_line}"
        'if [ "$1" != "summary" ]; then exit 2; fi\n'
        "cat <<'EOF'\n"
        "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
        "通道       账户             关键窗口剩余                     状态     重置/恢复      来源\n"
        f"claude   {claude_account} 5 hours 85% · 7 days 60%         可用     12-09T22:47Z 实测/claude\n"
        f"codex    {codex_account}  5 hours 90% · 7 days 70%         可用     12-09T22:47Z 实测/remote\n"
        "EOF\n"
    )
    path.write_text(body, encoding="utf-8")
    path.chmod(mode)
    return path


class CapacityScriptConfigAcceptanceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._root_tmp = config_test_dir()
        self.root = Path(os.path.realpath(self._root_tmp.name))
        self.cfg_dir = self.root / "cfg"
        self.cap_dir = self.root / "cap-scripts-sentinel"
        self.home_dir = self.root / "home"
        self.bin_dir = self.root / "agent-bins"
        self.state_dir = self.root / "state-must-not-exist"
        for directory in (self.cfg_dir, self.cap_dir, self.home_dir, self.bin_dir):
            directory.mkdir(parents=True, exist_ok=True)
        _write_commands(self.bin_dir, "codex", "claude", "orca")
        self.limits_path = self.cfg_dir / "limits.json"
        self._write_clean_base()

    def tearDown(self) -> None:
        self._root_tmp.cleanup()

    def _write_json(self, name: str, payload) -> Path:
        path = self.cfg_dir / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _write_clean_base(self) -> None:
        self._write_json("routing.json", _clean_routing())
        self._write_json("lanes.json", _live_local_lanes())
        self._write_json("limits.json", _clean_limits())
        self._write_json(
            "readings-map.json",
            {
                "lanes": {
                    "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
                    "claude": {"group": "anthropic", "required_windows": ["5h", "7d"]},
                }
            },
        )

    def _base_env(self, *, capacity_script: str | None = None) -> dict:
        base_path = os.environ.get("PATH") or os.defpath
        env = {
            "PATH": os.pathsep.join((str(self.bin_dir), base_path)),
            "HOME": str(self.home_dir),
            "WORKRO_CONFIG_DIR": str(self.cfg_dir),
            "WORKRO_STATE_DIR": str(self.state_dir),
        }
        if capacity_script is not None:
            env["WORKRO_CAPACITY_SCRIPT"] = capacity_script
        return env

    def _real_bash_runner(self):
        local_stub = ps_runner()
        bash_calls = []

        def runner(argv, timeout=None, env=None):
            if argv and argv[0] == "bash":
                bash_calls.append(list(argv))
                return readings._default_run_cmd(argv, timeout=timeout, env=env)
            return local_stub(argv, timeout=timeout, env=env)

        return runner, bash_calls

    def _invoke_cli(self, *args: str, env: dict):
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_1_env_unset_config_script_runs_and_claude_row_appears(self) -> None:
        cfg_script = _write_synthetic_cap_script(
            self.cap_dir / "cfg-cap.sh",
            claude_account="acct-cfg-claude",
            codex_account="acct-cfg-codex",
        )
        self._write_json("local-exec.json", {"entries": {"capacity_script": str(cfg_script)}})
        # Even when gateway config is also present, configured entries.capacity_script takes precedence.
        self._write_json(
            "config.json",
            {"gateway_cmd": "/opt/workro-example/bin/gw", "gateway_prefix": "gw"},
        )

        def forbid_gw(*_args, **_kwargs):
            raise AssertionError("gateway runner must not run when entries.capacity_script is configured")

        for label, env_val in (("unset", None), ("empty", ""), ("whitespace", "   ")):
            with self.subTest(env_case=label):
                runner, bash_calls = self._real_bash_runner()
                with patch.dict(os.environ, self._base_env(capacity_script=env_val), clear=True):
                    snap = readings.snapshot(
                        now=NOW,
                        run_cmd=runner,
                        gateway_runner=forbid_gw,
                    )
                    rmap = readings.load_readings_map()
                    direct_accounts, _gen, direct_fresh = readings._collect_accounts(
                        readings._default_run_cmd,
                        now_dt=NOW,
                        freshness_s=600,
                        readings_map=rmap,
                    )
                self.assertNotIn("reason", snap)
                self.assertTrue(snap["capacity_fresh"])
                self.assertEqual(bash_calls, [["bash", str(cfg_script), "summary"]])
                claude_rows = [row for row in snap["accounts"] if row["lane"] == "claude"]
                self.assertEqual(len(claude_rows), 1)
                self.assertEqual(claude_rows[0]["account"], "acct-cfg-claude")
                self.assertEqual(claude_rows[0]["state"], "enough")
                self.assertEqual(claude_rows[0]["windows"], {"5h": 85, "7d": 60})
                self.assertTrue(direct_fresh)
                self.assertTrue(any(row["lane"] == "claude" and row["account"] == "acct-cfg-claude" for row in direct_accounts))

    def test_2_env_and_config_both_set_variable_wins(self) -> None:
        env_script = _write_synthetic_cap_script(
            self.cap_dir / "env-cap-win.sh",
            claude_account="acct-env-winner",
            codex_account="acct-env-codex",
        )
        cfg_marker = self.cap_dir / "cfg-must-not-run.marker"
        cfg_script = _write_synthetic_cap_script(
            self.cap_dir / "cfg-cap-lose.sh",
            claude_account="acct-cfg-loser",
            codex_account="acct-cfg-codex",
            marker=cfg_marker,
        )
        self._write_json("local-exec.json", {"entries": {"capacity_script": str(cfg_script)}})

        runner, bash_calls = self._real_bash_runner()
        with patch.dict(os.environ, self._base_env(capacity_script=str(env_script)), clear=True):
            snap = readings.snapshot(now=NOW, run_cmd=runner)

        self.assertNotIn("reason", snap)
        self.assertTrue(snap["capacity_fresh"])
        self.assertEqual(bash_calls, [["bash", str(env_script), "summary"]])
        self.assertFalse(cfg_marker.exists(), "config script must not execute when WORKRO_CAPACITY_SCRIPT is set")
        accounts = {row["account"] for row in snap["accounts"]}
        self.assertIn("acct-env-winner", accounts)
        self.assertNotIn("acct-cfg-loser", accounts)

        # Variable still wins even when local-exec.json has an invalid entries.capacity_script.
        self._write_json("local-exec.json", {"entries": {"capacity_script": "relative/ignored.sh"}})
        runner2, bash_calls2 = self._real_bash_runner()
        with patch.dict(os.environ, self._base_env(capacity_script=str(env_script)), clear=True):
            snap2 = readings.snapshot(now=NOW, run_cmd=runner2)
        self.assertNotIn("reason", snap2)
        self.assertEqual(bash_calls2, [["bash", str(env_script), "summary"]])

    def test_3_neither_set_gateway_fallback_doctor_warning_and_init_exits_0(self) -> None:
        # Without gateway config: readings returns capacity_source_missing without running bash.
        def forbidden_runner(argv, timeout=None, env=None):
            raise AssertionError(f"runner must not be called when neither source is set: {argv!r}")

        with patch.dict(os.environ, self._base_env(), clear=True):
            missing_snap = readings.snapshot(now=NOW, run_cmd=forbidden_runner)
        self.assertEqual(missing_snap["reason"], "capacity_source_missing")
        self.assertEqual(missing_snap["accounts"], [])

        # Doctor reports a warning (not an error) naming both sources.
        doc_code, doc_out, doc_err = self._invoke_cli("doctor", env=self._base_env())
        self.assertEqual(doc_code, 0, (doc_out, doc_err))
        self.assertEqual(doc_err, "")
        doc_payload = json.loads(doc_out)
        self.assertTrue(doc_payload["ok"])
        self.assertEqual(len(doc_payload["findings"]), 1)
        finding = doc_payload["findings"][0]
        self.assertEqual(finding["check"], "capacity_source_missing")
        self.assertEqual(finding["severity"], "warn")
        self.assertIn("WORKRO_CAPACITY_SCRIPT", finding["detail"])
        self.assertIn("local-exec.json", finding["detail"])
        self.assertIn("entries.capacity_script", finding["detail"])

        # With gateway config and neither script source set: readings falls back to gateway snapshot.
        self.limits_path.write_bytes(LIMITS_PATH.read_bytes())
        quota = json.dumps([
            {
                "provider": "codex",
                "user": "acct-gw-only",
                "readAt": "2026-12-09T17:47:29Z",
                "kind": "subscription",
                "windows": [
                    {"name": "5 hours", "remaining": 90, "resetsAt": "2026-12-09T22:47:00Z"},
                    {"name": "7 days", "remaining": 70, "resetsAt": "2026-12-16T17:47:00Z"},
                ],
            }
        ])
        no_script_runner = forbid_bash(ps_runner(), "capacity script must not run during gateway fallback")
        with patch.dict(os.environ, self._base_env(), clear=True):
            gw_snap, gw_calls = run_gateway_snapshot(self.limits_path, quota, NOW, no_script_runner)
        self.assertNotIn("reason", gw_snap)
        self.assertTrue(gw_snap["capacity_fresh"])
        self.assertEqual(len(gw_snap["accounts"]), 1)
        self.assertEqual(gw_snap["accounts"][0]["lane"], "codex")
        self.assertEqual(gw_snap["accounts"][0]["account"], gateway_snapshot.code("codex", "acct-gw-only"))
        self.assertTrue(any(argv[1:] == ["quota", "--json"] for argv in gw_calls))

        # Fresh workro init exits 0 with neither source set.
        fresh_dir = self.root / "fresh-init-config"
        init_code, init_out, init_err = self._invoke_cli(
            "init", "--config-dir", str(fresh_dir), env=self._base_env()
        )
        self.assertEqual(init_code, 0, (init_out, init_err))
        self.assertEqual(init_err, "")
        init_payload = json.loads(init_out)
        self.assertTrue(init_payload["ok"])
        cap_findings = [f for f in init_payload["findings"] if f["check"] == "capacity_source_missing"]
        self.assertEqual(len(cap_findings), 1)
        self.assertEqual(cap_findings[0]["severity"], "warn")
        self.assertIn("WORKRO_CAPACITY_SCRIPT", cap_findings[0]["detail"])
        self.assertIn("entries.capacity_script", cap_findings[0]["detail"])

    def test_4_config_broken_or_invalid_errors_without_path_and_env_unchanged(self) -> None:
        missing_path = self.cap_dir / "missing-cfg-sentinel.sh"
        dir_path = self.cap_dir / "dir-cfg-sentinel"
        dir_path.mkdir()
        fifo_path = self.cap_dir / "fifo-cfg-sentinel"
        os.mkfifo(fifo_path)
        nonexec_marker = self.cap_dir / "nonexec-ran.marker"
        nonexec_path = _write_synthetic_cap_script(
            self.cap_dir / "nonexec-cfg-sentinel.sh",
            claude_account="acct-nonexec",
            codex_account="acct-nonexec-c",
            marker=nonexec_marker,
            mode=0o644,
        )
        valid_path = _write_synthetic_cap_script(
            self.cap_dir / "valid-for-padding.sh",
            claude_account="acct-padded",
            codex_account="acct-padded-c",
        )

        # Add gateway config as well to prove broken/invalid config entries fail closed instead of falling back.
        self._write_json(
            "config.json",
            {"gateway_cmd": "/opt/workro-example/bin/gw", "gateway_prefix": "gw"},
        )

        def forbidden_runner(argv, timeout=None, env=None):
            raise AssertionError(f"runner must not execute invalid/broken config path: {argv!r}")

        def forbidden_gw(*_args, **_kwargs):
            raise AssertionError("gateway fallback must not run for invalid/broken config path")

        config_cases = (
            ("missing_file", {"entries": {"capacity_script": str(missing_path)}}, "capacity_source_missing", ("missing-cfg-sentinel.sh",)),
            ("directory", {"entries": {"capacity_script": str(dir_path)}}, "capacity_source_missing", ("dir-cfg-sentinel",)),
            ("fifo", {"entries": {"capacity_script": str(fifo_path)}}, "capacity_source_missing", ("fifo-cfg-sentinel",)),
            ("not_executable", {"entries": {"capacity_script": str(nonexec_path)}}, "capacity_source_not_executable", ("nonexec-cfg-sentinel.sh",)),
            ("relative_path", {"entries": {"capacity_script": "scripts/rel-cap-sentinel.sh"}}, "capacity_source_invalid", ("rel-cap-sentinel.sh",)),
            ("tilde_path", {"entries": {"capacity_script": "~/tilde-cap-sentinel.sh"}}, "capacity_source_invalid", ("tilde-cap-sentinel.sh",)),
            ("empty_str", {"entries": {"capacity_script": ""}}, "capacity_source_invalid", ()),
            ("whitespace_str", {"entries": {"capacity_script": "   "}}, "capacity_source_invalid", ()),
            ("padded_abs", {"entries": {"capacity_script": f" {valid_path} "}}, "capacity_source_invalid", ("valid-for-padding.sh",)),
            ("control_char", {"entries": {"capacity_script": f"{valid_path}\n"}}, "capacity_source_invalid", ("valid-for-padding.sh",)),
            ("non_string_int", {"entries": {"capacity_script": 12345}}, "capacity_source_invalid", ("12345",)),
            ("non_string_bool", {"entries": {"capacity_script": True}}, "capacity_source_invalid", ()),
            ("non_string_list", {"entries": {"capacity_script": ["/bin/sh"]}}, "capacity_source_invalid", ("/bin/sh",)),
            ("entries_not_object", {"entries": ["bad-entries-sentinel"]}, "capacity_source_invalid", ("bad-entries-sentinel",)),
        )

        for label, doc, expected_check, forbidden_needles in config_cases:
            with self.subTest(config_case=label):
                self._write_json("local-exec.json", doc)
                code, stdout, stderr = self._invoke_cli("doctor", env=self._base_env())
                self.assertEqual(code, 1, (label, stdout, stderr))
                self.assertEqual(stderr, "")
                payload = json.loads(stdout)
                self.assertFalse(payload["ok"])
                self.assertEqual(len(payload["findings"]), 1)
                finding = payload["findings"][0]
                self.assertEqual(finding["check"], expected_check)
                self.assertEqual(finding["severity"], "error")
                self.assertIn("config", finding["detail"].lower())
                self.assertIn("entries.capacity_script", finding["detail"])
                for needle in (str(self.cap_dir), *forbidden_needles):
                    self.assertNotIn(needle, stdout)

                with patch.dict(os.environ, self._base_env(), clear=True):
                    snap = readings.snapshot(now=NOW, run_cmd=forbidden_runner, gateway_runner=forbidden_gw)
                self.assertEqual(snap["reason"], expected_check)
                self.assertEqual(snap["accounts"], [])
                self.assertFalse(nonexec_marker.exists())

        # Corrupt JSON and symlinked local-exec.json also fail closed as config errors without leaking paths.
        (self.cfg_dir / "local-exec.json").write_text("{corrupt-json", encoding="utf-8")
        code_c, out_c, err_c = self._invoke_cli("doctor", env=self._base_env())
        self.assertEqual(code_c, 1, (out_c, err_c))
        payload_c = json.loads(out_c)
        self.assertFalse(payload_c["ok"])
        self.assertEqual(payload_c["findings"][0]["check"], "capacity_source_invalid")
        self.assertEqual(payload_c["findings"][0]["severity"], "error")
        self.assertIn("config", payload_c["findings"][0]["detail"].lower())
        with patch.dict(os.environ, self._base_env(), clear=True):
            snap_c = readings.snapshot(now=NOW, run_cmd=forbidden_runner, gateway_runner=forbidden_gw)
        self.assertEqual(snap_c["reason"], "capacity_source_invalid")

        target_json = self.cap_dir / "linked-local-exec-sentinel.json"
        target_json.write_text(json.dumps({"entries": {"capacity_script": str(valid_path)}}), encoding="utf-8")
        (self.cfg_dir / "local-exec.json").unlink()
        (self.cfg_dir / "local-exec.json").symlink_to(target_json)
        code_s, out_s, _ = self._invoke_cli("doctor", env=self._base_env())
        self.assertEqual(code_s, 1)
        payload_s = json.loads(out_s)
        self.assertFalse(payload_s["ok"])
        self.assertEqual(payload_s["findings"][0]["check"], "capacity_source_invalid")
        self.assertEqual(payload_s["findings"][0]["severity"], "error")
        self.assertNotIn("linked-local-exec-sentinel.json", out_s)
        self.assertNotIn(str(self.cap_dir), out_s)
        with patch.dict(os.environ, self._base_env(), clear=True):
            snap_s = readings.snapshot(now=NOW, run_cmd=forbidden_runner, gateway_runner=forbidden_gw)
        self.assertEqual(snap_s["reason"], "capacity_source_invalid")

        # Broken config is still caught by doctor even when WORKRO_CAPACITY_SCRIPT is healthy,
        # without claiming route readings will fail because the environment value is in effect.
        (self.cfg_dir / "local-exec.json").unlink()
        self._write_json("local-exec.json", {"entries": {"capacity_script": str(missing_path)}})
        code_mix, out_mix, _ = self._invoke_cli(
            "doctor", env=self._base_env(capacity_script=str(valid_path))
        )
        self.assertEqual(code_mix, 1)
        payload_mix = json.loads(out_mix)
        self.assertFalse(payload_mix["ok"])
        self.assertEqual(payload_mix["findings"][0]["check"], "capacity_source_missing")
        self.assertEqual(payload_mix["findings"][0]["severity"], "error")
        self.assertIn("config", payload_mix["findings"][0]["detail"].lower())
        self.assertIn("WORKRO_CAPACITY_SCRIPT", payload_mix["findings"][0]["detail"])
        self.assertIn("in effect", payload_mix["findings"][0]["detail"])
        self.assertNotIn("will fail", payload_mix["findings"][0]["detail"].lower())
        self.assertNotIn("missing-cfg-sentinel.sh", out_mix)
        self.assertNotIn(str(self.cap_dir), out_mix)

        # Environment path handling in doctor and readings stays unchanged from base (warn in doctor, fail closed in readings).
        (self.cfg_dir / "local-exec.json").unlink()
        (self.cfg_dir / "config.json").unlink()
        env_cases = (
            ("env_missing", str(missing_path), "capacity_source_missing"),
            ("env_dir", str(dir_path), "capacity_source_missing"),
            ("env_nonexec", str(nonexec_path), "capacity_source_not_executable"),
        )
        for label, env_path, expected_check in env_cases:
            with self.subTest(env_case=label):
                code_e, out_e, err_e = self._invoke_cli(
                    "doctor", env=self._base_env(capacity_script=env_path)
                )
                self.assertEqual(code_e, 0, (label, out_e, err_e))
                self.assertEqual(err_e, "")
                payload_e = json.loads(out_e)
                self.assertTrue(payload_e["ok"])
                self.assertEqual(len(payload_e["findings"]), 1)
                self.assertEqual(payload_e["findings"][0]["check"], expected_check)
                self.assertEqual(payload_e["findings"][0]["severity"], "warn")
                self.assertIn("WORKRO_CAPACITY_SCRIPT", payload_e["findings"][0]["detail"])
                self.assertNotIn(str(self.cap_dir), out_e)

                with patch.dict(os.environ, self._base_env(capacity_script=env_path), clear=True):
                    snap_e = readings.snapshot(now=NOW, run_cmd=forbidden_runner)
                self.assertEqual(snap_e["reason"], expected_check)
                self.assertEqual(snap_e["accounts"], [])

    def test_5_both_healthy_matches_base_and_config_only_emits_no_path(self) -> None:
        env_marker = self.cap_dir / "env-doc-noexec.marker"
        cfg_marker = self.cap_dir / "cfg-doc-noexec.marker"
        env_script = _write_synthetic_cap_script(
            self.cap_dir / "healthy-env-sentinel.sh",
            claude_account="acct-e",
            codex_account="acct-ec",
            marker=env_marker,
        )
        cfg_script = _write_synthetic_cap_script(
            self.cap_dir / "healthy-cfg-sentinel.sh",
            claude_account="acct-c",
            codex_account="acct-cc",
            marker=cfg_marker,
        )

        # Baseline output with only env script set (no local-exec.json).
        base_code, base_out, base_err = self._invoke_cli(
            "doctor", env=self._base_env(capacity_script=str(env_script))
        )
        self.assertEqual(base_code, 0)
        self.assertEqual(base_err, "")
        self.assertEqual(json.loads(base_out), {"ok": True, "findings": []})

        # Both sources healthy: doctor output equals base output byte-for-byte.
        self._write_json("local-exec.json", {"entries": {"capacity_script": str(cfg_script)}})
        both_code, both_out, both_err = self._invoke_cli(
            "doctor", env=self._base_env(capacity_script=str(env_script))
        )
        self.assertEqual((both_code, both_out, both_err), (base_code, base_out, base_err))
        self.assertEqual(
            doctor.run_doctor(config_dir=self.cfg_dir, env=self._base_env(capacity_script=str(env_script))),
            {"ok": True, "findings": []},
        )

        # Variable unset and valid config path: healthy output contains no path and never executes script.
        cfg_code, cfg_out, cfg_err = self._invoke_cli("doctor", env=self._base_env())
        self.assertEqual(cfg_code, 0, (cfg_out, cfg_err))
        self.assertEqual(cfg_err, "")
        self.assertEqual(json.loads(cfg_out), {"ok": True, "findings": []})
        self.assertEqual(cfg_out, base_out)
        for needle in (str(self.cap_dir), str(self.cfg_dir), "healthy-cfg-sentinel.sh", "healthy-env-sentinel.sh"):
            self.assertNotIn(needle, cfg_out)
            self.assertNotIn(needle, cfg_err)
        self.assertFalse(env_marker.exists(), "doctor must never execute env capacity script")
        self.assertFalse(cfg_marker.exists(), "doctor must never execute config capacity script")

    def test_6_config_path_uses_engine_validator_and_accepts_sub_dotdot(self) -> None:
        sub_dir = self.cap_dir / "sub"
        sub_dir.mkdir()
        cap_script = _write_synthetic_cap_script(
            self.cap_dir / "cap.sh",
            claude_account="acct-dotdot-claude",
            codex_account="acct-dotdot-codex",
        )
        dotdot_path = f"{self.cap_dir}/sub/../cap.sh"
        self._write_json("local-exec.json", {"entries": {"capacity_script": dotdot_path}})

        # Confirm the engine validator and loader accept sub/../cap.sh.
        self.assertEqual(
            exec_local_config._validate_abs_config_path(
                dotdot_path, "entries.capacity_script", "invalid_exec_config"
            ),
            dotdot_path,
        )
        loaded_cfg = exec_local_config.load_local_exec_config(config_dir=self.cfg_dir)
        self.assertEqual(loaded_cfg.capacity_script, dotdot_path)

        # readings.snapshot delegates to exec_local_config._validate_abs_config_path and runs sub/../cap.sh.
        runner, bash_calls = self._real_bash_runner()
        with patch.object(
            exec_local_config,
            "_validate_abs_config_path",
            wraps=exec_local_config._validate_abs_config_path,
        ) as validator_spy:
            with patch.dict(os.environ, self._base_env(), clear=True):
                snap = readings.snapshot(now=NOW, run_cmd=runner)
            self.assertGreaterEqual(validator_spy.call_count, 1)
            self.assertEqual(validator_spy.call_args[0][0], dotdot_path)

        self.assertNotIn("reason", snap)
        self.assertTrue(snap["capacity_fresh"])
        self.assertEqual(bash_calls, [["bash", dotdot_path, "summary"]])
        claude_rows = [row for row in snap["accounts"] if row["lane"] == "claude"]
        self.assertEqual(len(claude_rows), 1)
        self.assertEqual(claude_rows[0]["account"], "acct-dotdot-claude")
        self.assertEqual(claude_rows[0]["state"], "enough")
        self.assertEqual(claude_rows[0]["windows"], {"5h": 85, "7d": 60})

        # doctor does not report sub/../cap.sh invalid and delegates to the engine validator.
        with patch.object(
            exec_local_config,
            "_validate_abs_config_path",
            wraps=exec_local_config._validate_abs_config_path,
        ) as doc_validator_spy:
            doc_code, doc_out, doc_err = self._invoke_cli("doctor", env=self._base_env())
            self.assertGreaterEqual(doc_validator_spy.call_count, 1)
            self.assertEqual(doc_validator_spy.call_args[0][0], dotdot_path)
        self.assertEqual(doc_code, 0, (doc_out, doc_err))
        self.assertEqual(doc_err, "")
        self.assertEqual(json.loads(doc_out), {"ok": True, "findings": []})

        # Non-existent intermediate directory is syntactically accepted by engine validator -> missing, not invalid.
        missing_sub_path = f"{self.cap_dir}/no-such-sub/../cap.sh"
        self._write_json("local-exec.json", {"entries": {"capacity_script": missing_sub_path}})
        miss_code, miss_out, _ = self._invoke_cli("doctor", env=self._base_env())
        self.assertEqual(miss_code, 1)
        miss_payload = json.loads(miss_out)
        self.assertFalse(miss_payload["ok"])
        self.assertEqual(miss_payload["findings"][0]["check"], "capacity_source_missing")
        self.assertEqual(miss_payload["findings"][0]["severity"], "error")
        self.assertNotIn("no-such-sub", miss_out)
        self.assertNotIn(str(self.cap_dir), miss_out)

        # A path rejected by the engine validator is rejected the same way by readings and doctor.
        rejected_path = f"{cap_script}\t"
        with self.assertRaises(exec_local_config.ExecLocalError):
            exec_local_config._validate_abs_config_path(
                rejected_path, "entries.capacity_script", "invalid_exec_config"
            )
        self._write_json("local-exec.json", {"entries": {"capacity_script": rejected_path}})
        rej_code, rej_out, _ = self._invoke_cli("doctor", env=self._base_env())
        self.assertEqual(rej_code, 1)
        rej_payload = json.loads(rej_out)
        self.assertEqual(rej_payload["findings"][0]["check"], "capacity_source_invalid")
        self.assertEqual(rej_payload["findings"][0]["severity"], "error")
        with patch.dict(os.environ, self._base_env(), clear=True):
            rej_snap = readings.snapshot(now=NOW, run_cmd=runner)
        self.assertEqual(rej_snap["reason"], "capacity_source_invalid")

    def test_7_healthy_env_config_error_says_env_in_effect_not_will_fail(self) -> None:
        env_script = _write_synthetic_cap_script(
            self.cap_dir / "healthy-env-f2.sh",
            claude_account="acct-env-f2",
            codex_account="acct-env-f2-c",
        )
        missing_cfg = self.cap_dir / "missing-f2-sentinel.sh"
        nonexec_cfg = _write_synthetic_cap_script(
            self.cap_dir / "nonexec-f2-sentinel.sh",
            claude_account="acct-nonexec-f2",
            codex_account="acct-nonexec-f2-c",
            mode=0o644,
        )

        cases = (
            ("missing_file", {"entries": {"capacity_script": str(missing_cfg)}}, "capacity_source_missing", "missing-f2-sentinel.sh"),
            ("not_executable", {"entries": {"capacity_script": str(nonexec_cfg)}}, "capacity_source_not_executable", "nonexec-f2-sentinel.sh"),
            ("invalid_entry", {"entries": {"capacity_script": "relative/bad-f2-sentinel.sh"}}, "capacity_source_invalid", "bad-f2-sentinel.sh"),
        )
        for label, doc, expected_check, sentinel in cases:
            with self.subTest(case=label):
                self._write_json("local-exec.json", doc)
                code, out, err = self._invoke_cli(
                    "doctor", env=self._base_env(capacity_script=str(env_script))
                )
                self.assertEqual(code, 1, (label, out, err))
                self.assertEqual(err, "")
                payload = json.loads(out)
                self.assertFalse(payload["ok"])
                self.assertEqual(len(payload["findings"]), 1)
                finding = payload["findings"][0]
                self.assertEqual(finding["check"], expected_check)
                self.assertEqual(finding["severity"], "error")
                detail = finding["detail"]
                self.assertIn("config", detail.lower())
                self.assertIn("entries.capacity_script", detail)
                self.assertIn("WORKRO_CAPACITY_SCRIPT", detail)
                self.assertIn("environment", detail.lower())
                self.assertIn("in effect", detail.lower())
                self.assertNotIn("will fail", detail.lower())
                self.assertNotIn("fail", detail.lower())
                self.assertNotIn(str(self.cap_dir), out)
                self.assertNotIn(sentinel, out)
                self.assertNotIn("healthy-env-f2.sh", out)

        # Contrast: when WORKRO_CAPACITY_SCRIPT is set but unhealthy, route readings WILL fail.
        self._write_json("local-exec.json", {"entries": {"capacity_script": str(missing_cfg)}})
        bad_env_code, bad_env_out, _ = self._invoke_cli(
            "doctor", env=self._base_env(capacity_script=str(nonexec_cfg))
        )
        self.assertEqual(bad_env_code, 1)
        bad_env_payload = json.loads(bad_env_out)
        self.assertFalse(bad_env_payload["ok"])
        cfg_errors = [f for f in bad_env_payload["findings"] if f["severity"] == "error"]
        env_warns = [f for f in bad_env_payload["findings"] if f["severity"] == "warn"]
        self.assertEqual(len(cfg_errors), 1)
        self.assertEqual(len(env_warns), 1)
        self.assertIn("will fail", cfg_errors[0]["detail"].lower())
        self.assertNotIn("in effect", cfg_errors[0]["detail"].lower())


if __name__ == "__main__":
    unittest.main()
