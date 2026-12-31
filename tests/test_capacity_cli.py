"""Deterministic synthetic tests for ops_config, capacity.sh/capacity.py, and readings config forwarding."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import fcntl
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tests import config_test_dir
from tests.synthetic_shapes import (
    linux_home_path,
    macos_home_path,
    mail_address,
    private_host,
    tailnet_host,
    tilde_home_path,
)
from workro import gateway_snapshot, ops_config, readings

REPO_ROOT = Path(__file__).resolve().parents[1]
CAPACITY_SH = REPO_ROOT / "scripts" / "fleet" / "capacity.sh"
CAPACITY_PY = REPO_ROOT / "scripts" / "fleet" / "capacity.py"
EXAMPLE_CAPACITY = REPO_ROOT / "config" / "capacity.example.json"
EXAMPLE_LIMITS = REPO_ROOT / "config" / "limits.json"

_SYNTH_SK = "sk" + "-" + "synth0000000000000000"
_SYNTH_GHP = "gh" + "p_" + "synth00000000000000000000"
_HEX6_RE = re.compile(r"^[0-9a-f]{6}$")

QUOTA_ALLOWLIST = frozenset({
    "channel", "account", "window", "remaining", "resets_at", "held", "read_at",
    "source", "origin", "kind", "balance", "held_why", "resets_text", "error", "unhealthy",
})
MODEL_ALLOWLIST = frozenset({"provider", "model"})
USAGE_ROW_ALLOWLIST = frozenset({"id", "t", "p", "m", "rp", "ok", "c", "auto"})


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_exec_stub(path: Path, body: str, mode: int = 0o755) -> Path:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(mode)
    return path


def _write_py_stub(path: Path, py_code: str, mode: int = 0o755) -> Path:
    script_py = path.with_suffix(".stub_impl")
    script_py.write_text(py_code, encoding="utf-8")
    script_py.chmod(0o644)
    return _write_exec_stub(path, f'exec "{sys.executable}" -I -B "{script_py}" "$@"\n', mode=mode)


class _CapacityFixtureBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = config_test_dir()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir(mode=0o700)
        self.cfg_dir.chmod(0o700)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir(mode=0o755)
        self.cache_dir = self.root / "cache"
        self.home_dir = self.root / "home"
        self.home_dir.mkdir(mode=0o700)
        self.fixtures_dir = self.root / "fixtures"
        self.fixtures_dir.mkdir(mode=0o755)

        self.stub_ssh = self.bin_dir / "stub-ssh"
        self.stub_gw = self.bin_dir / "stub-gw"
        self.stub_agy = self.bin_dir / "stub-agy"
        self.stub_claude = self.bin_dir / "stub-claude"

    def _base_config(self, **overrides) -> dict:
        doc = {
            "version": 1,
            "remote": {
                "ssh_bin": str(self.stub_ssh),
                "host": "synth-gw-host",
                "runtime": "/usr/bin/docker",
                "container": "synth-gw-box",
                "cli": "/opt/workro-example/bin/gateway-cli",
            },
            "local_argv": [str(self.stub_gw)],
            "agy_argv": [str(self.stub_agy)],
            "claude_argv": [str(self.stub_claude)],
            "gateways": ["gw-primary", "gw-legacy"],
            "not_providers": ["group", "auto"],
            "subscription_providers": ["codex", "cursor", "grok", "devin"],
            "channel_of": {"google": "gemini"},
            "provider_of": {"gemini": "google", "vm-slot": "partner-provider"},
            "denied_model_fragments": [
                "glm", "zhipu", "kimi", "moonshot", "minimax", "gemma",
                "lyria", "imagen", "veo", "tts", "embed", "audio",
                "image", "search", "realtime",
            ],
            "cache_dir": str(self.cache_dir),
            "timeout_s": 10,
            "max_output_bytes": 1048576,
        }
        doc.update(overrides)
        return doc

    def _install_default_stubs(
        self,
        *,
        remote_quota=None,
        local_quota=None,
        agy_doc=None,
        claude_doc=None,
        models_text: str = "",
        usage_csv: str = "",
        ssh_log: Path | None = None,
    ) -> None:
        now = datetime.now(timezone.utc)
        now_s = _iso(now)
        future_s = _iso(now + timedelta(hours=5))

        if remote_quota is None:
            remote_quota = [
                {
                    "provider": "codex",
                    "user": "acct-codex-1",
                    "readAt": now_s,
                    "kind": "subscription",
                    "windows": [
                        {"name": "5 hours", "remaining": 90, "resetsAt": future_s},
                        {"name": "7 days", "remaining": 70, "resetsAt": future_s},
                    ],
                },
                {
                    "provider": "cursor",
                    "user": "acct-cursor-1",
                    "readAt": now_s,
                    "kind": "subscription",
                    "windows": [
                        {"name": "Cursor Models", "remaining": 60, "resetsAt": future_s},
                        {"name": "Total", "remaining": 80, "resetsAt": future_s},
                    ],
                },
                {
                    "provider": "grok",
                    "user": "acct-grok-1",
                    "readAt": now_s,
                    "kind": "subscription",
                    "windows": [
                        {"name": "7 days", "remaining": 0, "resetsAt": future_s},
                    ],
                },
                {
                    "provider": "google",
                    "user": "acct-gemini-1",
                    "readAt": now_s,
                    "kind": "balance",
                    "balance": "$25.00",
                },
            ]
        if local_quota is None:
            local_quota = []
        if agy_doc is None:
            agy_doc = {
                "status": "SUCCESS",
                "account": "agy-user-1",
                "command": {
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {"window": "5h", "remaining_fraction": 0.8, "reset_time": future_s},
                                    {"window": "weekly", "remaining_fraction": 0.7, "reset_time": future_s},
                                ],
                            },
                            {
                                "name": "Claude and GPT models",
                                "buckets": [
                                    {"window": "5h", "remaining_fraction": 0.6, "reset_time": future_s},
                                    {"window": "weekly", "remaining_fraction": 0.5, "reset_time": future_s},
                                ],
                            },
                        ]
                    }
                },
            }
        if claude_doc is None:
            claude_doc = {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "account": "claude-user-1",
                "result": (
                    "Current session: 20% used · resets 5pm (UTC)\n"
                    "Current week (all models): 30% used · resets Dec 15, 3am (UTC)\n"
                ),
            }
        if not models_text:
            models_text = (
                "  gw-primary/openai/gpt-5.2\n"
                "  gw-legacy/anthropic/claude-4.5\n"
                "  cursor/composer-2\n"
                "  cursor/grok-4\n"
                "  group/ignored-model\n"
                "  auto/ignored-model\n"
                "  gw-primary/gw-legacy/double-prefixed\n"
                "  gw-primary/openrouter/anthropic/claude-4.5\n"
            )
        if not usage_csv:
            usage_csv = (
                "request_id,time,provider,model,requested_model,status,error,cost_usd,swapped,handed_on\n"
                f"req-1,{now_s},openai,gpt-5.2,openai/gpt-5.2,200,false,0.12,false,false\n"
            )

        rq_file = self.fixtures_dir / "remote_quota.json"
        lq_file = self.fixtures_dir / "local_quota.json"
        agy_file = self.fixtures_dir / "agy.json"
        cl_file = self.fixtures_dir / "claude.json"
        mod_file = self.fixtures_dir / "models.txt"
        usg_file = self.fixtures_dir / "usage.csv"

        rq_file.write_text(json.dumps(remote_quota), encoding="utf-8")
        lq_file.write_text(json.dumps(local_quota), encoding="utf-8")
        agy_file.write_text(json.dumps(agy_doc), encoding="utf-8")
        cl_file.write_text(json.dumps(claude_doc), encoding="utf-8")
        mod_file.write_text(models_text, encoding="utf-8")
        usg_file.write_text(usage_csv, encoding="utf-8")

        ssh_log_str = str(ssh_log) if ssh_log is not None else ""
        _write_py_stub(
            self.stub_ssh,
            f"""
import json, shlex, sys
argv = sys.argv[1:]
log_path = {ssh_log_str!r}
if log_path:
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(argv) + "\\n")
remote_cmd = shlex.split(argv[-1])
sub = remote_cmd[4:]
if sub == ["quota", "--json"]:
    sys.stdout.write(open({str(rq_file)!r}, encoding="utf-8").read())
elif sub == ["models"]:
    sys.stdout.write(open({str(mod_file)!r}, encoding="utf-8").read())
elif len(sub) == 4 and sub[:3] == ["usage", "--csv", "--last"]:
    sys.stdout.write(open({str(usg_file)!r}, encoding="utf-8").read())
else:
    sys.exit(9)
""",
        )
        _write_py_stub(
            self.stub_gw,
            f"""
import sys
if sys.argv[1:] == ["quota", "--json"]:
    sys.stdout.write(open({str(lq_file)!r}, encoding="utf-8").read())
else:
    sys.exit(9)
""",
        )
        _write_py_stub(
            self.stub_agy,
            f"""
import sys
if sys.argv[1:] == ["-p", "/usage", "--output-format", "json"]:
    sys.stdout.write(open({str(agy_file)!r}, encoding="utf-8").read())
else:
    sys.exit(9)
""",
        )
        _write_py_stub(
            self.stub_claude,
            f"""
import sys
if sys.argv[1:] == ["-p", "/usage", "--output-format", "json"]:
    sys.stdout.write(open({str(cl_file)!r}, encoding="utf-8").read())
else:
    sys.exit(9)
""",
        )

    def _write_capacity_json(self, doc: dict, *, mode: int = 0o600) -> Path:
        path = self.cfg_dir / "capacity.json"
        if path.is_symlink() or path.exists():
            path.unlink()
        path.write_text(json.dumps(doc), encoding="utf-8")
        path.chmod(mode)
        return path

    def _write_routing_json(self, doc) -> Path:
        path = self.cfg_dir / "routing.json"
        if path.is_symlink() or path.exists():
            path.unlink()
        path.write_text(json.dumps(doc), encoding="utf-8")
        path.chmod(0o600)
        return path

    def _run_capacity(self, *args: str, extra_env: dict | None = None, timeout: float = 20.0) -> subprocess.CompletedProcess:
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.home_dir),
            "WORKRO_CONFIG_DIR": str(self.cfg_dir),
        }
        if extra_env:
            for k, v in extra_env.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
        return subprocess.run(
            ["bash", str(CAPACITY_SH), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            timeout=timeout,
        )


class OpsConfigValidationTests(_CapacityFixtureBase):
    """1. ops_config validation & read-only argv negative tests."""

    def test_valid_config_and_committed_example_pass(self) -> None:
        self._install_default_stubs()
        doc = self._base_config()
        self._write_capacity_json(doc)
        loaded = ops_config.load_capacity_config(config_dir=self.cfg_dir, check_exec=True)
        self.assertEqual(loaded["version"], 1)
        self.assertRegex(loaded["config_digest"], r"^[0-9a-f]{16}$")

        example_doc = json.loads(EXAMPLE_CAPACITY.read_text(encoding="utf-8"))
        validated = ops_config.validate_capacity_config(example_doc, check_exec=False)
        self.assertEqual(validated["version"], 1)
        self.assertRegex(validated["config_digest"], r"^[0-9a-f]{16}$")

    def test_file_permission_symlink_and_json_errors(self) -> None:
        self._install_default_stubs()
        doc = self._base_config()

        # Missing file
        with self.assertRaises(ops_config.OpsConfigError) as ctx:
            ops_config.load_capacity_config(config_dir=self.cfg_dir)
        self.assertEqual(ctx.exception.reason, "file_missing")
        self.assertNotIn(str(self.cfg_dir), str(ctx.exception))

        # Duplicate JSON keys
        cap = self.cfg_dir / "capacity.json"
        cap.write_text('{"version": 1, "version": 1}', encoding="utf-8")
        cap.chmod(0o600)
        with self.assertRaises(ops_config.OpsConfigError) as ctx:
            ops_config.load_capacity_config(config_dir=self.cfg_dir)
        self.assertEqual(ctx.exception.reason, "invalid_json")

        # Wrong file mode (0644)
        self._write_capacity_json(doc, mode=0o644)
        with self.assertRaises(ops_config.OpsConfigError) as ctx:
            ops_config.load_capacity_config(config_dir=self.cfg_dir)
        self.assertEqual(ctx.exception.reason, "file_mode_invalid")

        # Symlinked config file
        target = self.root / "secret-target-path.json"
        target.write_text(json.dumps(doc), encoding="utf-8")
        target.chmod(0o600)
        cap.unlink()
        cap.symlink_to(target)
        with self.assertRaises(ops_config.OpsConfigError) as ctx:
            ops_config.load_capacity_config(config_dir=self.cfg_dir)
        self.assertEqual(ctx.exception.reason, "file_symlink_rejected")
        self.assertNotIn("secret-target-path", str(ctx.exception))
        cap.unlink()

        # Wrong dir mode (0755)
        self._write_capacity_json(doc, mode=0o600)
        self.cfg_dir.chmod(0o755)
        try:
            with self.assertRaises(ops_config.OpsConfigError) as ctx:
                ops_config.load_capacity_config(config_dir=self.cfg_dir)
            self.assertEqual(ctx.exception.reason, "config_dir_mode_invalid")
        finally:
            self.cfg_dir.chmod(0o700)

        # Symlinked config dir
        link_dir = self.root / "linked-cfg"
        link_dir.symlink_to(self.cfg_dir, target_is_directory=True)
        with self.assertRaises(ops_config.OpsConfigError) as ctx:
            ops_config.load_capacity_config(config_dir=link_dir)
        self.assertEqual(ctx.exception.reason, "config_dir_symlink_rejected")
        self.assertNotIn("linked-cfg", str(ctx.exception))

    def test_schema_types_ranges_paths_execs_argv_and_sensitive_shapes_rejected(self) -> None:
        self._install_default_stubs()
        base = self._base_config()

        # Symlink-to-shell executable
        sym_shell = self.bin_dir / "sneaky-gw"
        sym_shell.symlink_to("/bin/sh")
        # Non-executable file
        non_exec = self.bin_dir / "nonexec-gw"
        non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        non_exec.chmod(0o644)
        # Symlinked cache_dir
        real_cache = self.root / "real-cache"
        real_cache.mkdir(mode=0o700)
        sym_cache = self.root / "sym-cache"
        sym_cache.symlink_to(real_cache, target_is_directory=True)

        email_val = mail_address("operator", "example.invalid")
        tailnet_val = tailnet_host("mybox", "tail99")
        local_host_val = private_host("mybox", "local")

        cases = [
            ("unknown_top", {**base, "extra_secret_key": "val"}, "extra_secret_key"),
            ("missing_top", {k: v for k, v in base.items() if k != "timeout_s"}, None),
            ("unknown_remote", {**base, "remote": {**base["remote"], "extra_r": "x"}}, "extra_r"),
            ("missing_remote", {**base, "remote": {k: v for k, v in base["remote"].items() if k != "host"}}, None),
            ("ver_0", {**base, "version": 0}, None),
            ("ver_2", {**base, "version": 2}, None),
            ("ver_bool", {**base, "version": True}, None),
            ("ver_str", {**base, "version": "1"}, None),
            ("ctrl_char", {**base, "cache_dir": f"{self.cache_dir}\n"}, str(self.cache_dir)),
            ("ws_pad", {**base, "gateways": [" gw-primary "]}, "gw-primary"),
            ("timeout_0", {**base, "timeout_s": 0}, None),
            ("timeout_61", {**base, "timeout_s": 61}, None),
            ("timeout_bool", {**base, "timeout_s": True}, None),
            ("timeout_float", {**base, "timeout_s": 1.5}, None),
            ("max_bytes_0", {**base, "max_output_bytes": 0}, None),
            ("max_bytes_over", {**base, "max_output_bytes": gateway_snapshot.MAX_OUTPUT_BYTES_LIMIT + 1}, None),
            ("max_bytes_bool", {**base, "max_output_bytes": True}, None),
            ("empty_denied", {**base, "denied_model_fragments": []}, None),
            ("bad_host_dash", {**base, "remote": {**base["remote"], "host": "-oProxyCommand=id"}}, "ProxyCommand"),
            ("bad_host_at", {**base, "remote": {**base["remote"], "host": "user@hostbox"}}, "hostbox"),
            ("bad_host_colon", {**base, "remote": {**base["remote"], "host": "hostbox:22"}}, "hostbox"),
            ("bad_container", {**base, "remote": {**base["remote"], "container": "../badbox"}}, "badbox"),
            ("rel_cache", {**base, "cache_dir": "relative/cache"}, "relative/cache"),
            ("dotdot_cache", {**base, "cache_dir": f"{self.root}/a/../cache"}, str(self.root)),
            ("sym_cache", {**base, "cache_dir": str(sym_cache)}, "sym-cache"),
            ("shell_sh", {**base, "local_argv": ["/bin/sh"]}, "/bin/sh"),
            ("interp_py", {**base, "agy_argv": ["/usr/bin/python3"]}, "python3"),
            ("interp_env", {**base, "claude_argv": ["/usr/bin/env"]}, "/usr/bin/env"),
            ("sym_to_shell", {**base, "local_argv": [str(sym_shell)]}, "sneaky-gw"),
            ("non_exec", {**base, "local_argv": [str(non_exec)]}, "nonexec-gw"),
            ("shell_meta_semi", {**base, "local_argv": [str(self.stub_gw), "foo;id"]}, "foo;id"),
            ("shell_meta_pipe", {**base, "agy_argv": [str(self.stub_agy), "a|b"]}, "a|b"),
            ("shell_meta_dollar", {**base, "claude_argv": [str(self.stub_claude), "$(id)"]}, "$(id)"),
            ("flag_c", {**base, "local_argv": [str(self.stub_gw), "-c", "id"]}, None),
            ("flag_e", {**base, "local_argv": [str(self.stub_gw), "-e"]}, None),
            ("flag_i", {**base, "local_argv": [str(self.stub_gw), "-i"]}, None),
            ("flag_o", {**base, "local_argv": [str(self.stub_gw), "-o", "out.txt"]}, "out.txt"),
            ("flag_eval", {**base, "agy_argv": [str(self.stub_agy), "--eval"]}, None),
            ("flag_exec", {**base, "agy_argv": [str(self.stub_agy), "--exec"]}, None),
            ("flag_write", {**base, "local_argv": [str(self.stub_gw), "--write"]}, None),
            ("flag_output", {**base, "local_argv": [str(self.stub_gw), "--output=/tmp/x"]}, "/tmp/x"),
            ("flag_danger", {**base, "claude_argv": [str(self.stub_claude), "--dangerously-skip-permissions"]}, "dangerously"),
            ("subcmd_set", {**base, "local_argv": [str(self.stub_gw), "set"]}, None),
            ("subcmd_rm", {**base, "local_argv": [str(self.stub_gw), "rm"]}, None),
            ("subcmd_auth", {**base, "claude_argv": [str(self.stub_claude), "auth"]}, None),
            ("subcmd_login", {**base, "agy_argv": [str(self.stub_agy), "login"]}, None),
            ("cred_sk", {**base, "gateways": [_SYNTH_SK]}, _SYNTH_SK),
            ("cred_ghp", {**base, "denied_model_fragments": [_SYNTH_GHP]}, _SYNTH_GHP),
            ("email_shape", {**base, "denied_model_fragments": [email_val]}, email_val),
            ("tailnet_host", {**base, "remote": {**base["remote"], "host": tailnet_val}}, tailnet_val),
            ("local_host", {**base, "remote": {**base["remote"], "host": local_host_val}}, local_host_val),
        ]
        for label, bad_doc, forbidden_echo in cases:
            with self.subTest(case=label):
                with self.assertRaises(ops_config.OpsConfigError) as ctx:
                    ops_config.validate_capacity_config(bad_doc, check_exec=True)
                msg = str(ctx.exception)
                self.assertIn("capacity.json", msg)
                if forbidden_echo is not None:
                    self.assertNotIn(forbidden_echo, msg)

        # Clean read-only option passes
        ok_doc = {**base, "local_argv": [str(self.stub_gw), "--profile", "readonly"]}
        validated = ops_config.validate_capacity_config(ok_doc, check_exec=True)
        self.assertEqual(validated["local_argv"], [str(self.stub_gw), "--profile", "readonly"])

    def test_readonly_options_consume_only_their_own_values(self) -> None:
        base = self._base_config()
        for field in ("local_argv", "agy_argv", "claude_argv"):
            for tail in (["create"], ["--create"], ["--json", "create"], ["--profile", "readonly", "create"],
                         ["--profile=readonly", "create"], ["--profile"], ["--profile", "--write"]):
                with self.subTest(field=field, tail=tail), self.assertRaises(ops_config.OpsConfigError):
                    ops_config.validate_capacity_config({**base, field: base[field] + tail}, check_exec=False)
            argv = base[field] + ["--profile=readonly", "--no-color"]
            self.assertEqual(ops_config.validate_readonly_argv(argv, check_exec=False), argv)

    def test_cli_exits_2_on_bad_config_without_spawning_stubs(self) -> None:
        marker = self.root / "must-not-spawn.marker"
        for stub in (self.stub_ssh, self.stub_gw, self.stub_agy, self.stub_claude):
            _write_exec_stub(stub, f'touch "{marker}"\nexit 0\n')
        res = self._run_capacity("summary")
        self.assertEqual(res.returncode, 2)
        self.assertIn("capacity.json", res.stderr)
        self.assertFalse(marker.exists())


class GlobalDeadlineAndConcurrencyTests(_CapacityFixtureBase):
    """2. Global deadline & concurrency negative test."""

    def test_deadline_expires_during_argv_validation(self) -> None:
        mod = _load_capacity_module()
        log = self.root / "ssh.log"
        self._install_default_stubs(ssh_log=log)
        cfg = ops_config.validate_capacity_config(self._base_config())
        cache = mod._prepare_cache_root(cfg)
        build = mod._build_and_verify_argv
        with patch.object(mod, "time") as clock:
            clock.monotonic.return_value = 0

            def delayed_validation(*args, **kwargs):
                argv = build(*args, **kwargs)
                clock.monotonic.return_value = 2
                return argv

            with patch.object(mod, "_build_and_verify_argv", delayed_validation):
                result = mod.fetch_route("remote", cfg, cache, deadline=1, now_dt=datetime.now(timezone.utc))
        self.assertFalse(log.exists())
        self.assertEqual(result["error"], "timeout")

    def test_global_deadline_kills_slow_child_and_preserves_fast_routes(self) -> None:
        self._install_default_stubs()
        pid_file = self.root / "slow_ssh.pid"
        _write_py_stub(
            self.stub_ssh,
            f"""
import os, time
with open({str(pid_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(str(os.getpid()) + "\\n")
time.sleep(10)
""",
        )
        cfg = self._base_config(timeout_s=2)
        self._write_capacity_json(cfg)
        loaded = ops_config.load_capacity_config(config_dir=self.cfg_dir, check_exec=True)

        # Hold local.lock across the global deadline to test lock-wait deadline sharing.
        digest_dir = self.cache_dir / f"v{loaded['version']}" / loaded["config_digest"]
        digest_dir.mkdir(parents=True, mode=0o700)
        for d in (self.cache_dir, self.cache_dir / f"v{loaded['version']}", digest_dir):
            d.chmod(0o700)
        lock_file = digest_dir / "local.lock"
        lock_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            t0 = time.monotonic()
            res = self._run_capacity("collect", timeout=15.0)
            elapsed = time.monotonic() - t0
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertLess(elapsed, 6.0, f"expected prompt global-deadline finish, took {elapsed:.2f}s")

        rows = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
        by_origin = {}
        for row in rows:
            by_origin.setdefault(row.get("origin"), []).append(row)

        # Fast routes succeeded
        self.assertTrue(any(r.get("source") == "measured" for r in by_origin.get("agy", [])))
        self.assertTrue(any(r.get("source") == "measured" for r in by_origin.get("claude", [])))
        # Slow SSH and contended local lock failed as unknown timeout
        self.assertTrue(all(r.get("source") == "unknown" and r.get("error") == "timeout" for r in by_origin.get("remote", [])))
        self.assertTrue(all(r.get("source") == "unknown" and r.get("error") == "timeout" for r in by_origin.get("local", [])))

        # Verify slow child processes were killed and reaped (no stragglers).
        self.assertTrue(pid_file.exists())
        pids = [int(p) for p in pid_file.read_text(encoding="utf-8").splitlines() if p.strip()]
        self.assertTrue(pids)
        for pid in pids:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)


class AllowlistAndDeepScrubbingTests(_CapacityFixtureBase):
    """3. Strict field allowlist & deep scrubbing test."""

    def test_cache_stdout_and_stderr_enforce_allowlist_and_deep_scrub(self) -> None:
        now_s = _iso(datetime.now(timezone.utc))
        future_s = _iso(datetime.now(timezone.utc) + timedelta(hours=4))
        secret_email = mail_address("alice", "corp.invalid")
        secret_mac = macos_home_path("alice", "private", "key")
        secret_lin = linux_home_path("alice", "private", "key")
        system_home = "/root/synthetic/notes"
        secret_tilde = tilde_home_path(".ssh", "id_secret")
        secret_tailnet = tailnet_host("node1", "tail42")

        remote_quota = [
            {
                "provider": "codex",
                "user": secret_email,
                "email": secret_email,
                "name": "Alice Secret",
                "org": "SecretOrg",
                "token": _SYNTH_SK,
                "cookie": "session=xyz",
                "headers": {"Authorization": f"Bearer {_SYNTH_GHP}"},
                "raw": f"path={secret_mac}",
                "host": secret_tailnet,
                "url": f"https://{secret_tailnet}/api",
                "request_id": "req-secret-999",
                "readAt": now_s,
                "kind": "subscription",
                "windows": [
                    {"name": "5 hours", "remaining": 85, "resetsAt": future_s},
                    {"name": "7 days", "remaining": 75, "resetsAt": future_s},
                ],
            }
        ]
        claude_doc = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "user": secret_email,
            "token": _SYNTH_GHP,
            "result": (
                f"Current session: 10% used · resets {secret_email} {secret_mac} {secret_lin} "
                f"{secret_tilde} {secret_tailnet} {_SYNTH_SK} --synth-gw-host synth-gw-box gw-primary {system_home}\n"
                "Current week (all models): 20% used · resets 2026-12-31T00:00:00Z\n"
            ),
        }
        self._install_default_stubs(remote_quota=remote_quota, claude_doc=claude_doc)
        cfg = self._base_config()
        self._write_capacity_json(cfg)
        loaded = ops_config.load_capacity_config(config_dir=self.cfg_dir, check_exec=True)

        collect_res = self._run_capacity("collect")
        self.assertEqual(collect_res.returncode, 0, collect_res.stderr)
        summary_res = self._run_capacity("summary")
        self.assertEqual(summary_res.returncode, 0, summary_res.stderr)

        forbidden_keys = {"user", "email", "name", "org", "token", "cookie", "headers", "raw", "host", "url", "request_id"}
        sensitive_needles = (
            secret_email, secret_mac, secret_lin, secret_tilde, secret_tailnet, system_home,
            _SYNTH_SK, _SYNTH_GHP, "synth-gw-host", "synth-gw-box", "gw-primary", "req-secret-999",
        )

        # Verify stdout JSON lines
        out_rows = [json.loads(line) for line in collect_res.stdout.splitlines() if line.strip()]
        self.assertTrue(out_rows)
        for row in out_rows:
            self.assertLessEqual(set(row.keys()), QUOTA_ALLOWLIST)
            self.assertFalse(set(row.keys()) & forbidden_keys)
            if row.get("account") is not None:
                self.assertRegex(row["account"], _HEX6_RE)
        for needle in sensitive_needles:
            self.assertNotIn(needle, collect_res.stdout)
            self.assertNotIn(needle, collect_res.stderr)
            self.assertNotIn(needle, summary_res.stdout)
            self.assertNotIn(needle, summary_res.stderr)
        self.assertIn("[redacted]", collect_res.stdout)

        # Verify on-disk cache JSON files
        digest_dir = self.cache_dir / f"v{loaded['version']}" / loaded["config_digest"]
        cache_files = list(digest_dir.glob("*.json"))
        self.assertTrue(cache_files)
        for cf in cache_files:
            raw_text = cf.read_text(encoding="utf-8")
            self.assertEqual(stat.S_IMODE(cf.lstat().st_mode), 0o600)
            for needle in sensitive_needles:
                self.assertNotIn(needle, raw_text, f"{needle} leaked in {cf.name}")
            doc = json.loads(raw_text)
            if cf.name.endswith(".err.json"):
                self.assertEqual(set(doc.keys()), {"fetched_at", "error"})
            else:
                self.assertEqual(set(doc.keys()), {"fetched_at", "rows"})
                if cf.name == "models.json":
                    for row in doc["rows"]:
                        self.assertLessEqual(set(row.keys()), MODEL_ALLOWLIST)
                elif cf.name == "usage.json":
                    for row in doc["rows"]:
                        self.assertLessEqual(set(row.keys()), USAGE_ROW_ALLOWLIST)
                else:
                    for row in doc["rows"]:
                        self.assertLessEqual(set(row.keys()), QUOTA_ALLOWLIST)
                        self.assertFalse(set(row.keys()) & forbidden_keys)


class FixedDecimalThresholdTests(_CapacityFixtureBase):
    """4. Fixed decimal threshold test & env validation."""

    def test_fixed_decimal_threshold_summary_and_readings_parse(self) -> None:
        self._install_default_stubs()
        self._write_capacity_json(self._base_config())

        res = self._run_capacity("summary", extra_env={"WF_CAPACITY_THRESHOLD": "0.00001"})
        self.assertEqual(res.returncode, 0, res.stderr)
        header = res.stdout.splitlines()[0]
        self.assertIn("阈值 0.00001%", header)
        self.assertNotIn("e-", header.lower())
        match = readings._HEADER_THRESHOLD_RE.search(header)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "0.00001")

        rmap = {
            "lanes": {
                "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
                "claude": {"group": "anthropic", "required_windows": ["5h", "7d"]},
                "cursor": {"group": "cursor", "required_windows": ["cursor_models"]},
                "agy": {"group": "google", "required_windows": ["5h", "7d"]},
                "grok": {"group": "xai", "required_windows": ["7d"]},
                "gemini": {"group": "google", "required_windows": ["balance"]},
            },
            "providers": {},
            "valid": True,
        }
        accounts, gen_at, is_fresh = readings._parse_capacity_summary_with_meta(
            res.stdout,
            now=datetime.now(timezone.utc),
            freshness_s=600,
            readings_map=rmap,
        )
        self.assertIsNotNone(gen_at)
        self.assertTrue(is_fresh)
        by_lane = {a["lane"]: a for a in accounts if a["lane"] != "agy"}
        self.assertEqual(by_lane["codex"]["state"], "enough")
        self.assertEqual(by_lane["claude"]["state"], "enough")
        self.assertEqual(by_lane["cursor"]["state"], "enough")
        self.assertEqual(by_lane["grok"]["state"], "exhausted")
        self.assertEqual(by_lane["gemini"]["state"], "enough")
        agy_rows = [a for a in accounts if a["lane"] == "agy"]
        self.assertEqual(len(agy_rows), 2)
        self.assertTrue(all(a["state"] == "enough" for a in agy_rows))

    def test_invalid_env_settings_exit_2_without_spawning(self) -> None:
        marker = self.root / "env-no-spawn.marker"
        for stub in (self.stub_ssh, self.stub_gw, self.stub_agy, self.stub_claude):
            _write_exec_stub(stub, f'touch "{marker}"\nexit 0\n')
        self._write_capacity_json(self._base_config())
        for env_patch in (
            {"WF_CAPACITY_THRESHOLD": "-1"},
            {"WF_CAPACITY_THRESHOLD": "101"},
            {"WF_CAPACITY_THRESHOLD": "1e-5"},
            {"WF_CAPACITY_THRESHOLD": "abc"},
            {"WF_CAPACITY_THRESHOLD": ""},
            {"WF_CAPACITY_MAX_AGE_SEC": "0"},
            {"WF_CAPACITY_MAX_AGE_SEC": "-10"},
            {"WF_CAPACITY_MAX_AGE_SEC": "1.5"},
            {"WF_CAPACITY_MAX_AGE_SEC": "bad"},
        ):
            with self.subTest(env_patch=env_patch):
                res = self._run_capacity("summary", extra_env=env_patch)
                self.assertEqual(res.returncode, 2)
        self.assertFalse(marker.exists())


class SelectTruthTableAndIdleTests(_CapacityFixtureBase):
    """5. Select truth table, required windows, stale readings, latest-two, and deny-model tests."""

    def test_five_purposes_ranking_and_exit_codes(self) -> None:
        now = datetime.now(timezone.utc)
        now_s = _iso(now)
        fut = _iso(now + timedelta(hours=3))
        # codex=low(5%), cursor=ok(60%), grok=held(0%), gemini=ok($20), agy: gemini=ok, claude=held(0%), claude=ok
        remote_quota = [
            {
                "provider": "codex", "user": "c1", "readAt": now_s, "kind": "subscription",
                "windows": [
                    {"name": "5 hours", "remaining": 90, "resetsAt": fut},
                    {"name": "7 days", "remaining": 5, "resetsAt": fut},
                ],
            },
            {
                "provider": "cursor", "user": "cur1", "readAt": now_s, "kind": "subscription",
                "windows": [
                    {"name": "Cursor Models", "remaining": 60, "resetsAt": fut},
                    {"name": "Total", "remaining": 80, "resetsAt": fut},
                ],
            },
            {
                "provider": "grok", "user": "g1", "readAt": now_s, "kind": "subscription",
                "windows": [{"name": "7 days", "remaining": 0, "resetsAt": fut}],
            },
            {"provider": "google", "user": "gem1", "readAt": now_s, "kind": "balance", "balance": "$20.00"},
        ]
        agy_doc = {
            "status": "SUCCESS",
            "command": {"data": {"groups": [
                {"name": "Gemini Models", "buckets": [
                    {"window": "5h", "remaining_fraction": 0.9, "reset_time": fut},
                    {"window": "weekly", "remaining_fraction": 0.8, "reset_time": fut},
                ]},
                {"name": "Claude and GPT models", "buckets": [
                    {"window": "5h", "remaining_fraction": 0.0, "reset_time": fut},
                    {"window": "weekly", "remaining_fraction": 0.0, "reset_time": fut},
                ]},
            ]}},
        }
        self._install_default_stubs(remote_quota=remote_quota, agy_doc=agy_doc)
        self._write_capacity_json(self._base_config())

        # gate: base (codex=low, agy[default claude]=held, claude=ok) -> ranked: claude, codex, agy
        r_gate = self._run_capacity("select", "gate")
        self.assertEqual(r_gate.returncode, 0, r_gate.stderr)
        gate_ch = [line.strip().split()[0] for line in r_gate.stdout.splitlines()[1:] if line.startswith("  ")]
        self.assertEqual(gate_ch, ["claude", "codex", "agy"])

        # review: base (gemini=ok, agy[default all -> gemini ok]=ok, codex=low, grok=held)
        r_rev = self._run_capacity("select", "review")
        self.assertEqual(r_rev.returncode, 0, r_rev.stderr)
        rev_ch = [line.strip().split()[0] for line in r_rev.stdout.splitlines()[1:] if line.startswith("  ")]
        self.assertEqual(rev_ch, ["gemini", "agy", "codex", "grok"])

        # block: cursor(ok), claude(ok), codex(low), agy(held) -> cursor before claude, reports both composer & grok
        r_blk = self._run_capacity("select", "block")
        self.assertEqual(r_blk.returncode, 0, r_blk.stderr)
        blk_ch = [line.strip().split()[0] for line in r_blk.stdout.splitlines()[1:] if line.startswith("  ")]
        self.assertEqual(blk_ch, ["cursor", "claude", "codex", "agy"])
        self.assertIn("composer:", r_blk.stdout)
        self.assertIn("grok:", r_blk.stdout)

        # small and tiny: claude(ok), codex(low), agy(held)
        for purp in ("small", "tiny"):
            r_p = self._run_capacity("select", purp)
            self.assertEqual(r_p.returncode, 0)
            p_ch = [line.strip().split()[0] for line in r_p.stdout.splitlines()[1:] if line.startswith("  ")]
            self.assertEqual(p_ch, ["claude", "codex", "agy"])

        # Unknown purpose exits 2
        self.assertEqual(self._run_capacity("select", "nonexistent").returncode, 2)

        # --model on agy: gemini-2.5-pro -> ok (0), claude-4@200k:high -> held (3), composer-2 -> all groups -> ok (0), mistral-7b -> unknown (4)
        self.assertEqual(self._run_capacity("select", "--require", "agy", "--model", "gemini-2.5-pro").returncode, 0)
        self.assertEqual(self._run_capacity("select", "--require", "agy", "--model", "claude-4@200k:high").returncode, 3)
        self.assertEqual(self._run_capacity("select", "--require", "agy", "--model", "composer-2").returncode, 0)
        self.assertEqual(self._run_capacity("select", "--require", "agy", "--model", "grok-4").returncode, 0)
        self.assertEqual(self._run_capacity("select", "--require", "agy", "--model", "mistral-7b").returncode, 4)

        # --model on cursor: composer-2@200k:high -> ok (0), grok-4 -> ok (0), other-model -> unknown (4)
        self.assertEqual(self._run_capacity("select", "--require", "cursor", "--model", "composer-2@200k:high").returncode, 0)
        self.assertEqual(self._run_capacity("select", "--require", "cursor", "--model", "grok-4").returncode, 0)
        self.assertEqual(self._run_capacity("select", "--require", "cursor", "--model", "other-model").returncode, 4)

    def test_cursor_total_strict_veto_and_all_unavailable_exit_1(self) -> None:
        now = datetime.now(timezone.utc)
        now_s = _iso(now)
        fut = _iso(now + timedelta(hours=2))
        # Total == 10% (strict <= threshold 10% blocks!), all gate/block channels unavailable
        remote_quota = [
            {
                "provider": "cursor", "user": "cur1", "readAt": now_s, "kind": "subscription",
                "windows": [
                    {"name": "Cursor Models", "remaining": 80, "resetsAt": fut},
                    {"name": "Total", "remaining": 10, "resetsAt": fut},
                ],
            },
            {
                "provider": "codex", "user": "c1", "readAt": now_s, "kind": "subscription",
                "windows": [
                    {"name": "5 hours", "remaining": 0, "resetsAt": fut},
                    {"name": "7 days", "remaining": 0, "resetsAt": fut},
                ],
            },
        ]
        agy_doc = {
            "status": "SUCCESS",
            "command": {"data": {"groups": [
                {"name": "Claude and GPT models", "buckets": [
                    {"window": "5h", "remaining_fraction": 0.0, "reset_time": fut},
                    {"window": "weekly", "remaining_fraction": 0.0, "reset_time": fut},
                ]},
            ]}},
        }
        claude_doc = {
            "type": "result", "is_error": False,
            "result": "Current session: 100% used\nCurrent week (all models): 100% used\n",
        }
        self._install_default_stubs(remote_quota=remote_quota, agy_doc=agy_doc, claude_doc=claude_doc)
        self._write_capacity_json(self._base_config())

        # Cursor Total == threshold -> low (exit 3) even for composer and other-model veto
        self.assertEqual(self._run_capacity("select", "--require", "cursor", "--model", "composer-2").returncode, 3)
        self.assertEqual(self._run_capacity("select", "--require", "cursor", "--model", "other-model").returncode, 3)

        # All unavailable on block -> exit 1 with earliest recovery time on stderr
        r_all = self._run_capacity("select", "block")
        self.assertEqual(r_all.returncode, 1)
        self.assertIn(fut[5:16], r_all.stderr)

    def test_stable_agy_and_claude_account_codes_ignore_volatile_identifiers(self) -> None:
        mod = _load_capacity_module()
        done = datetime.now(timezone.utc)
        fut = _iso(done + timedelta(hours=2))
        expected_claude = gateway_snapshot.code("claude", "default")
        expected_agy = gateway_snapshot.code("agy", "default")
        doc = {"type": "result", "is_error": False, "result": "Current week (all models): 10% used\n"}
        for session_id in (
            "00000000-0000-4000-8000-000000000001",
            "11111111-1111-4111-8111-111111111111",
        ):
            with self.subTest(session_id=session_id):
                payload = json.dumps({**doc, "session_id": session_id})
                rows = mod._parse_claude_output(payload, done)
                self.assertTrue(rows)
                self.assertEqual({r["account"] for r in rows}, {expected_claude})
        doc["account"] = "should-not-affect-hash"
        self.assertEqual(
            {r["account"] for r in mod._parse_claude_output(json.dumps(doc), done)},
            {expected_claude},
        )
        agy_template = {
            "status": "SUCCESS",
            "command": {
                "data": {
                    "groups": [{
                        "name": "Gemini Models",
                        "buckets": [{"window": "5h", "remaining_fraction": 0.8, "reset_time": fut}],
                    }],
                },
            },
        }
        for identifiers in ({}, {"session_id": "volatile", "user": "volatile", "account": "volatile"}):
            with self.subTest(agy_identifiers=identifiers):
                agy_doc = {**agy_template, **identifiers}
                rows = mod._parse_agy_output(json.dumps(agy_doc), done)
                self.assertTrue(rows)
                self.assertEqual(rows[0]["account"], expected_agy)

    def test_claude_common_window_select_exit_codes(self) -> None:
        now = datetime.now(timezone.utc)
        now_s = _iso(now)
        fut = _iso(now + timedelta(hours=4))
        old_s = _iso(now - timedelta(seconds=500))

        cases = [
            ("weekly_only_ok", {"readAt": now_s, "result": "Current week (all models): 52% used\n"},
             {"WF_CAPACITY_THRESHOLD": "48"}, 0),
            ("weekly_only_low", {"readAt": now_s, "result": "Current week (all models): 95% used\n"}, {}, 3),
            ("weekly_only_stale", {"readAt": old_s, "result": "Current week (all models): 10% used\n"},
             {"WF_CAPACITY_MAX_AGE_SEC": "60"}, 4),
            ("both_5h_low", {
                "readAt": now_s,
                "result": "Current session: 95% used\nCurrent week (all models): 10% used\n",
            }, {}, 3),
            ("both_5h_stale", {
                "readAt": old_s,
                "result": "Current session: 10% used resets "
                          f"{_iso(now - timedelta(seconds=60))}\nCurrent week (all models): 10% used\n",
            }, {"WF_CAPACITY_MAX_AGE_SEC": "3600"}, 4),
            ("no_common_window", {"readAt": now_s, "result": "Current week (Fable): 10% used\n"}, {}, 4),
        ]
        ts = 40
        for label, doc_extra, extra_env, expected in cases:
            with self.subTest(case=label):
                claude_doc = {"type": "result", "is_error": False, **doc_extra}
                self._install_default_stubs(claude_doc=claude_doc)
                self._write_capacity_json(self._base_config(timeout_s=ts))
                ts += 1
                self.assertEqual(
                    self._run_capacity("select", "--require", "claude", extra_env=extra_env).returncode,
                    expected,
                )

        self._install_default_stubs(remote_quota=[
            {
                "provider": "codex", "user": "c1", "readAt": now_s, "kind": "subscription",
                "windows": [{"name": "5 hours", "remaining": 95, "resetsAt": fut}],
            },
        ])
        self._write_capacity_json(self._base_config(timeout_s=ts))
        self.assertEqual(self._run_capacity("select", "--require", "codex").returncode, 4)

    def test_claude_requires_a_common_window_even_with_fresh_sub_bucket(self) -> None:
        mod = _load_capacity_module()
        now = datetime.now(timezone.utc)
        no_common = [
            gateway_snapshot.row(
                "claude", gateway_snapshot.code("claude", "default"), "sub-bucket",
                0.9, None, False, _iso(now), "claude", kind="subscription",
            ),
        ]
        self.assertEqual(
            mod.evaluate_account("claude", no_common, Decimal("0.20"), now, 3600)["status"],
            "unknown",
        )

    def test_claude_extra_window_low_or_held_still_fails_closed(self) -> None:
        mod = _load_capacity_module()
        now = datetime.now(timezone.utc)
        now_s = _iso(now)
        fut = _iso(now + timedelta(hours=4))
        acct = gateway_snapshot.code("claude", "default")

        def rows(extra: float, held: bool = False) -> list:
            return [
                gateway_snapshot.row("claude", acct, w, rem, None, h, now_s, "claude", kind="subscription")
                for w, rem, h in (("5 hours", 0.9, False), ("weekly", 0.9, False), ("sub-bucket", extra, held))
            ]

        for extra, held, expected in ((0.0, True, "held"), (0.05, False, "low"), (0.9, False, "ok")):
            with self.subTest(extra=extra):
                got = mod.evaluate_account("claude", rows(extra, held), Decimal("20"), now, 3600)
                self.assertEqual(got["status"], expected)

        # Through the CLI: the only claude account has healthy common windows and one exhausted extra window.
        for extra, ts, expected in ((0, 31, 3), (90, 32, 0)):
            with self.subTest(cli_extra=extra):
                self._install_default_stubs(
                    remote_quota=[{
                        "provider": "claude", "user": "c1", "readAt": now_s, "kind": "subscription",
                        "windows": [
                            {"name": "5 hours", "remaining": 90, "resetsAt": fut},
                            {"name": "weekly", "remaining": 90, "resetsAt": fut},
                            {"name": "sub-bucket", "remaining": extra, "resetsAt": fut},
                        ],
                    }],
                    claude_doc={"type": "result", "is_error": True, "result": ""},
                )
                self._write_capacity_json(self._base_config(timeout_s=ts))
                self.assertEqual(self._run_capacity("select", "--require", "claude").returncode, expected)

    def test_codex_extra_low_window_missing_required_and_claude_missing_and_stale(self) -> None:
        now = datetime.now(timezone.utc)
        now_s = _iso(now)
        fut = _iso(now + timedelta(hours=4))

        # 1. Codex healthy 5h & 7d + skipped 0% -> ok (0); plus extra low non-skipped window -> low (3)
        self._install_default_stubs(remote_quota=[
            {
                "provider": "codex", "user": "c1", "readAt": now_s, "kind": "subscription",
                "windows": [
                    {"name": "5 hours", "remaining": 90, "resetsAt": fut},
                    {"name": "7 days", "remaining": 80, "resetsAt": fut},
                    {"name": "Image generation", "remaining": 0, "resetsAt": fut},
                    {"name": "Free usage", "remaining": 0, "resetsAt": fut},
                ],
            },
        ])
        self._write_capacity_json(self._base_config(timeout_s=11))
        self.assertEqual(self._run_capacity("select", "--require", "codex").returncode, 0)

        self._install_default_stubs(remote_quota=[
            {
                "provider": "codex", "user": "c1", "readAt": now_s, "kind": "subscription",
                "windows": [
                    {"name": "5 hours", "remaining": 90, "resetsAt": fut},
                    {"name": "7 days", "remaining": 80, "resetsAt": fut},
                    {"name": "burst", "remaining": 5, "resetsAt": fut},
                ],
            },
        ])
        self._write_capacity_json(self._base_config(timeout_s=12))
        self.assertEqual(self._run_capacity("select", "--require", "codex").returncode, 3)

        # 2. Codex missing 5 hours or 7 days -> unknown (4)
        for win_name, ts in (("5 hours", 13), ("7 days", 14)):
            self._install_default_stubs(remote_quota=[
                {
                    "provider": "codex", "user": "c1", "readAt": now_s, "kind": "subscription",
                    "windows": [{"name": win_name, "remaining": 95, "resetsAt": fut}],
                },
            ])
            self._write_capacity_json(self._base_config(timeout_s=ts))
            self.assertEqual(self._run_capacity("select", "--require", "codex").returncode, 4)

        # 3. Claude: one fresh common window above threshold is enough (weekly-only and 5h-only)
        claude_ok_cases = [
            ("only_5h", "Current session: 10% used\n", 15),
            ("only_weekly", "Current week (all models): 10% used\n", 16),
            ("subbucket_plus_5h", "Current session: 10% used\nCurrent week (Fable): 10% used\n", 17),
        ]
        for label, body, ts in claude_ok_cases:
            with self.subTest(claude_case=label):
                self._install_default_stubs(claude_doc={
                    "type": "result", "is_error": False, "readAt": now_s, "result": body,
                })
                self._write_capacity_json(self._base_config(timeout_s=ts))
                self.assertEqual(self._run_capacity("select", "--require", "claude").returncode, 0)

        # 4. Stale readings: age > WF_CAPACITY_MAX_AGE_SEC, missing readAt, or resets_at < now while read_at <= resets_at
        old_s = _iso(now - timedelta(seconds=500))
        past_reset = _iso(now - timedelta(seconds=60))
        read_before_reset = _iso(now - timedelta(seconds=120))
        stale_cases = [
            ("too_old", old_s, fut, 18, {"WF_CAPACITY_MAX_AGE_SEC": "60"}),
            ("missing_read_at", None, fut, 19, {}),
            ("past_reset", read_before_reset, past_reset, 20, {"WF_CAPACITY_MAX_AGE_SEC": "3600"}),
        ]
        for label, r_at, rst_at, ts, extra_env in stale_cases:
            with self.subTest(stale_case=label):
                entry = {
                    "provider": "codex", "user": "c1", "kind": "subscription",
                    "windows": [
                        {"name": "5 hours", "remaining": 95, "resetsAt": rst_at},
                        {"name": "7 days", "remaining": 90, "resetsAt": rst_at},
                    ],
                }
                if r_at is not None:
                    entry["readAt"] = r_at
                self._install_default_stubs(remote_quota=[entry])
                self._write_capacity_json(self._base_config(timeout_s=ts))
                self.assertEqual(self._run_capacity("select", "--require", "codex", extra_env=extra_env).returncode, 4)

    def test_balance_cannot_replace_required_windows(self) -> None:
        balances = [{"provider": ch, "user": "sample", "readAt": _iso(datetime.now(timezone.utc)),
                     "kind": "balance", "balance": 25} for ch in ("codex", "claude")]
        self._install_default_stubs(remote_quota=balances, claude_doc={"is_error": True})
        self._write_capacity_json(self._base_config())
        summary = self._run_capacity("summary")
        self.assertEqual(summary.returncode, 0, summary.stderr)
        for ch in ("codex", "claude"):
            with self.subTest(channel=ch):
                self.assertEqual(self._run_capacity("select", "--require", ch).returncode, 4)
                self.assertRegex(summary.stdout, rf"(?m)^{ch}\s+[a-f0-9]{{6}}\s+.*未知")

    def test_duplicate_window_prefers_fresh_then_lowest_at_equal_time(self) -> None:
        now = datetime.now(timezone.utc)
        windows = [{"name": "5 hours", "remaining": 90}, {"name": "7 days", "remaining": 80}]
        entry = {"provider": "codex", "user": "sample", "readAt": _iso(now), "windows": windows}
        for index, values in enumerate(((99, 1), (1, 99), (99, 0))):
            with self.subTest(order=values):
                extras = [{"name": "extra", "remaining": n} for n in values]
                self._install_default_stubs(remote_quota=[{**entry, "windows": windows + extras}])
                self._write_capacity_json(self._base_config(timeout_s=30 + index))
                self.assertEqual(self._run_capacity("select", "--require", "codex").returncode, 3)
                self.assertNotIn("extra 99%", self._run_capacity("summary").stdout)

        future = {**entry, "readAt": _iso(now + timedelta(days=1))}
        for index, (remote, local) in enumerate(((future, entry), (entry, future))):
            with self.subTest(future_route=index):
                self._install_default_stubs(remote_quota=[remote], local_quota=[local])
                self._write_capacity_json(self._base_config(timeout_s=40 + index))
                self.assertEqual(self._run_capacity("select", "--require", "codex").returncode, 0)
                self.assertRegex(self._run_capacity("summary").stdout, r"(?m)^codex\s+.*可用")

    def test_idle_deny_models_latest_two_parse_models_and_fail_closed_routing(self) -> None:
        now_s = _iso(datetime.now(timezone.utc))
        legacy_frags = [
            "glm", "zhipu", "kimi", "moonshot", "minimax", "gemma",
            "lyria", "imagen", "veo", "tts", "embed", "audio",
            "image", "search", "realtime",
        ]
        model_lines = [
            # Gateway prefix stripping, double-prefix filtering, not_providers filtering, subpath preservation
            "  gw-primary/openai/gpt-3.0",
            "  gw-primary/openai/gpt-4.0",
            "  gw-primary/openai/gpt-5.0@200k",
            "  gw-primary/openai/gpt-5.0",
            "  gw-primary/openai/gpt-latest",
            "  gw-legacy/anthropic/claude-4.5",
            "  gw-primary/openrouter/anthropic/claude-4.6",
            "  gw-primary/gw-legacy/openai/gpt-9.9",
            "  group/openai/gpt-8.8",
            "  auto/openai/gpt-7.7",
            # Disabled models and @context/:effort variants
            "  openai/custom-model@200k",
            "  openai/custom-model",
            "  openai/blocked-str-model",
            "  openai/custom-model-2",
            "  openai/blocked-str-model-3:high",
            "  openai/auto@100k",
            "  openai/default:high",
            "  openai/inherit",
            # Cursor allowed vs denied
            "  cursor/composer-1",
            "  cursor/composer-2",
            "  cursor/composer-3",
            "  cursor/composer-2-fast:high",
            "  cursor/grok-4-fast@200k",
            "  cursor/grok-4",
            "  cursor/gpt-5.0",
        ] + [f"  openai/model-{frag}-2.0" for frag in legacy_frags]

        usage_csv = (
            "request_id,time,provider,model,requested_model,status,error,cost_usd,swapped,handed_on\n"
            f"u1,{now_s},openai,gpt-5.0@200k,openai/gpt-5.0,200,false,0.05,false,false\n"
        )
        self._install_default_stubs(models_text="\n".join(model_lines) + "\n", usage_csv=usage_csv)
        self._write_capacity_json(self._base_config())

        # Positive routing.json with object entries (model + source) and string entries
        self._write_routing_json({"disabled_models": []})
        baseline = self._run_capacity("select", "block", "--idle")
        self.assertEqual(baseline.returncode, 0, baseline.stderr)
        self.assertIn("openai/custom-model-2", baseline.stdout)
        self.assertIn("openai/blocked-str-model-3:high", baseline.stdout)
        self._write_routing_json({
            "disabled_models": [
                {"model": "auto", "source": "P-023"},
                {"model": "custom-model@200k", "source": "ops"},
                "blocked-str-model",
                {"model": "custom-model-2@200k", "source": "ops"},
                "blocked-str-model-3",
            ]
        })
        res = self._run_capacity("select", "block", "--idle")
        self.assertEqual(res.returncode, 0, res.stderr)
        idle_block = res.stdout.split("闲置模型推荐", 1)[1]
        # Kept: top-2 unused per family + subpath preserved
        self.assertIn("openai/gpt-4.0", idle_block)  # gpt-5.0 was used in 24h, gpt-3.0 is 3rd version (dropped!)
        self.assertNotIn("openai/gpt-5.0", idle_block)
        self.assertNotIn("openai/gpt-3.0", idle_block)
        self.assertNotIn("gpt-latest", idle_block)
        self.assertIn("anthropic/claude-4.5", idle_block)
        self.assertIn("openrouter/anthropic/claude-4.6", idle_block)
        self.assertNotIn("gpt-9.9", idle_block)
        self.assertNotIn("gpt-8.8", idle_block)
        self.assertNotIn("gpt-7.7", idle_block)
        # Cursor: composer-3 & composer-2 kept (composer-1 dropped), grok-4 kept; fast/non-composer denied
        self.assertIn("cursor/composer-3", idle_block)
        self.assertIn("cursor/composer-2", idle_block)
        self.assertNotIn("cursor/composer-1", idle_block)
        self.assertIn("cursor/grok-4", idle_block)
        self.assertNotIn("grok-4-fast", idle_block)
        self.assertNotIn("composer-2-fast", idle_block)
        self.assertNotIn("cursor/gpt-5.0", idle_block)
        # Disabled & hard-denied & legacy fragments all excluded
        for denied in ("custom-model", "blocked-str-model", "auto", "default", "inherit", *legacy_frags):
            self.assertNotIn(denied, idle_block)

        # Fail-closed routing.json cases -> zero recommendations + Chinese refusal notice
        r_path = self.cfg_dir / "routing.json"
        target_r = self.root / "linked-routing.json"
        target_r.write_text('{"disabled_models": []}', encoding="utf-8")

        bad_routing_cases = [
            ("missing", "delete"),
            ("symlink", "symlink"),
            ("absent_key", {}),
            ("null_list", {"disabled_models": None}),
            ("not_list", {"disabled_models": "auto"}),
            ("unknown_obj_key", {"disabled_models": [{"model": "auto", "extra": "x"}]}),
            ("bad_obj_model_type", {"disabled_models": [{"model": 123}]}),
            ("bad_obj_source_type", {"disabled_models": [{"model": "auto", "source": 123}]}),
            ("empty_str", {"disabled_models": [""]}),
            ("padded_str", {"disabled_models": [" auto "]}),
        ]
        for label, payload in bad_routing_cases:
            with self.subTest(routing_case=label):
                if r_path.is_symlink() or r_path.exists():
                    r_path.unlink()
                if payload == "symlink":
                    r_path.symlink_to(target_r)
                elif payload != "delete":
                    self._write_routing_json(payload)
                r_bad = self._run_capacity("select", "block", "--idle")
                self.assertEqual(r_bad.returncode, 0, r_bad.stderr)
                idle_sec = r_bad.stdout.split("闲置模型推荐", 1)[1]
                self.assertIn("闲置推荐已拒绝", idle_sec)
                self.assertNotIn("openai/gpt-4.0", idle_sec)
                self.assertNotIn("cursor/composer-3", idle_sec)


class ReadingsConfigForwardingTests(_CapacityFixtureBase):
    """6. Explicit WORKRO_CONFIG_DIR conflicting-env negative test."""

    def _local_ps_runner(self):
        def runner(argv, timeout=None, env=None):
            if argv and argv[0] == "bash":
                return readings._default_run_cmd(argv, timeout=timeout, env=env)
            if argv and "worker-list" in argv:
                return 0, json.dumps({"ok": True, "result": {"workers": []}})
            if argv and argv[0] == "ps":
                return 0, ""
            raise AssertionError(f"unexpected command: {argv!r}")
        return runner

    def test_explicit_config_dir_overrides_conflicting_env_in_snapshot_and_collect_accounts(self) -> None:
        self._install_default_stubs()
        self._write_capacity_json(self._base_config())
        (self.cfg_dir / "limits.json").write_bytes(EXAMPLE_LIMITS.read_bytes())
        (self.cfg_dir / "readings-map.json").write_text(
            json.dumps({
                "lanes": {
                    "codex": {"group": "good-openai", "required_windows": ["5h", "7d"]},
                    "claude": {"group": "good-anthropic", "required_windows": ["5h", "7d"]},
                }
            }),
            encoding="utf-8",
        )

        # Conflicting bad_dir with broken limits, wrong readings-map, and missing capacity.json
        bad_dir = self.root / "bad-cfg"
        bad_dir.mkdir(mode=0o700)
        (bad_dir / "limits.json").write_text('{"freshness_s": {"value": "broken"}}', encoding="utf-8")
        (bad_dir / "readings-map.json").write_text('{"lanes": {"codex": {"group": "bad-group"}}}', encoding="utf-8")

        runner = self._local_ps_runner()
        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(bad_dir), "HOME": str(self.home_dir)}):
            snap = readings.snapshot(
                config_dir=self.cfg_dir,
                capacity_script=str(CAPACITY_SH),
                run_cmd=runner,
            )
            self.assertNotIn("reason", snap, snap)
            self.assertTrue(snap["capacity_fresh"])
            codex_rows = [a for a in snap["accounts"] if a["lane"] == "codex"]
            self.assertEqual(len(codex_rows), 1)
            self.assertEqual(codex_rows[0]["group"], "good-openai")
            self.assertEqual(codex_rows[0]["state"], "enough")

            # Direct _collect_accounts also forwards explicit config_dir over conflicting env
            rmap = readings.load_readings_map(self.cfg_dir / "readings-map.json")
            accts, _gen, fresh = readings._collect_accounts(
                runner,
                now_dt=datetime.now(timezone.utc),
                freshness_s=600,
                capacity_script=str(CAPACITY_SH),
                readings_map=rmap,
                config_dir=self.cfg_dir,
            )
            self.assertTrue(fresh)
            self.assertTrue(any(a["lane"] == "codex" and a["state"] == "enough" for a in accts))

    def test_derived_parent_dir_when_config_dir_omitted_and_env_unset(self) -> None:
        self._install_default_stubs()
        self._write_capacity_json(self._base_config())
        lim = self.cfg_dir / "limits.json"
        rmap_path = self.cfg_dir / "readings-map.json"
        lim.write_bytes(EXAMPLE_LIMITS.read_bytes())
        rmap_path.write_text(
            json.dumps({"lanes": {"codex": {"group": "derived-openai", "required_windows": ["5h", "7d"]}}}),
            encoding="utf-8",
        )
        # Plant a remote_dispatch entry to prove remote_load is NOT enabled when config_dir is omitted
        fake_dispatch = _write_exec_stub(self.bin_dir / "fake-remote-dispatch.sh", "exit 0\n")
        (self.cfg_dir / "local-exec.json").write_text(
            json.dumps({"remote_dispatch": {"script": str(fake_dispatch), "host": "no-ssh", "where": "cloud"}}),
            encoding="utf-8",
        )

        runner = self._local_ps_runner()
        for env_val in (None, ""):
            with self.subTest(env_val=env_val):
                env_patch = {"HOME": str(self.home_dir)}
                if env_val is not None:
                    env_patch["WORKRO_CONFIG_DIR"] = env_val
                with patch.dict(os.environ, env_patch, clear=False):
                    if env_val is None:
                        os.environ.pop("WORKRO_CONFIG_DIR", None)
                    snap = readings.snapshot(
                        limits_path=lim,
                        readings_map_path=rmap_path,
                        capacity_script=str(CAPACITY_SH),
                        run_cmd=runner,
                    )
                self.assertNotIn("reason", snap, snap)
                self.assertNotIn("remote_load", snap)
                self.assertTrue(snap["capacity_fresh"])
                self.assertTrue(any(a["lane"] == "codex" and a["group"] == "derived-openai" for a in snap["accounts"]))

        # When WORKRO_CONFIG_DIR IS explicitly set in os.environ and config_dir is omitted, env must NOT be overridden.
        captured_envs = []

        def spy_runner(argv, timeout=None, env=None):
            if argv and argv[0] == "bash":
                captured_envs.append(dict(env or {}))
                return 0, ""
            return runner(argv, timeout=timeout, env=env)

        explicit_env_dir = self.root / "explicit-env-dir"
        explicit_env_dir.mkdir(mode=0o700)
        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(explicit_env_dir), "HOME": str(self.home_dir)}):
            readings.snapshot(
                limits_path=lim,
                readings_map_path=rmap_path,
                capacity_script=str(CAPACITY_SH),
                run_cmd=spy_runner,
            )
        self.assertEqual(len(captured_envs), 1)
        self.assertEqual(captured_envs[0].get("WORKRO_CONFIG_DIR"), str(explicit_env_dir))


class CacheIsolationOversizedAndSshArgvTests(_CapacityFixtureBase):
    """7. Cache isolation, oversized output, and remote SSH argv tests."""

    def test_config_change_switches_cache_digest_dir_and_never_reuses_old_cache(self) -> None:
        ssh_log = self.root / "ssh.log"
        self._install_default_stubs(ssh_log=ssh_log)
        cfg1 = self._base_config(timeout_s=10)
        self._write_capacity_json(cfg1)
        loaded1 = ops_config.load_capacity_config(config_dir=self.cfg_dir, check_exec=True)

        r1 = self._run_capacity("collect")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        calls_after_1 = len(ssh_log.read_text(encoding="utf-8").splitlines())
        self.assertEqual(calls_after_1, 1)

        # Second call with same config hits cache (no new SSH calls)
        r2 = self._run_capacity("collect")
        self.assertEqual(r2.returncode, 0)
        self.assertEqual(len(ssh_log.read_text(encoding="utf-8").splitlines()), calls_after_1)

        # Modify capacity.json -> config_digest changes -> new cache dir -> fresh SSH calls
        cfg2 = self._base_config(timeout_s=15)
        self._write_capacity_json(cfg2)
        loaded2 = ops_config.load_capacity_config(config_dir=self.cfg_dir, check_exec=True)
        self.assertNotEqual(loaded1["config_digest"], loaded2["config_digest"])

        r3 = self._run_capacity("collect")
        self.assertEqual(r3.returncode, 0)
        calls_after_3 = len(ssh_log.read_text(encoding="utf-8").splitlines())
        self.assertGreater(calls_after_3, calls_after_1)
        self.assertTrue((self.cache_dir / "v1" / loaded1["config_digest"]).is_dir())
        self.assertTrue((self.cache_dir / "v1" / loaded2["config_digest"]).is_dir())

    def test_oversized_stdout_fails_closed_to_unknown(self) -> None:
        self._install_default_stubs()
        _write_py_stub(self.stub_gw, 'import sys; sys.stdout.write("[" + " " * 2048 + "]")\n')
        self._write_capacity_json(self._base_config(max_output_bytes=256))

        res = self._run_capacity("collect")
        self.assertEqual(res.returncode, 0, res.stderr)
        rows = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
        local_rows = [r for r in rows if r.get("origin") == "local"]
        self.assertTrue(local_rows)
        self.assertTrue(all(r.get("source") == "unknown" and r.get("error") == "output_too_large" for r in local_rows))

    def test_remote_ssh_argv_batch_mode_connect_timeout_and_shlex_quoting(self) -> None:
        ssh_log = self.root / "ssh_argv.log"
        self._install_default_stubs(ssh_log=ssh_log)
        self._write_capacity_json(self._base_config())

        # collect fetches QUOTA_ROUTES only (1 SSH call, skipping unused models/usage routes).
        res_collect = self._run_capacity("collect")
        self.assertEqual(res_collect.returncode, 0, res_collect.stderr)
        collect_invocations = [json.loads(line) for line in ssh_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(collect_invocations), 1)
        self.assertEqual(collect_invocations[0][:5], ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--"])
        self.assertEqual(collect_invocations[0][5], "synth-gw-host")
        self.assertEqual(len(collect_invocations[0]), 7)
        collect_tokens = collect_invocations[0][6].split(" ")
        self.assertEqual(collect_tokens[:4], ["/usr/bin/docker", "exec", "synth-gw-box", "/opt/workro-example/bin/gateway-cli"])
        self.assertEqual(tuple(collect_tokens[4:]), ("quota", "--json"))

        # summary fetches ALL_ROUTES (reusing cached quota and fetching models + usage).
        res_summary = self._run_capacity("summary")
        self.assertEqual(res_summary.returncode, 0, res_summary.stderr)
        invocations = [json.loads(line) for line in ssh_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(invocations), 3)
        seen_subcmds = set()
        for argv in invocations:
            self.assertEqual(argv[:5], ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--"])
            self.assertEqual(argv[5], "synth-gw-host")
            self.assertEqual(len(argv), 7)
            tokens = argv[6].split(" ")
            self.assertEqual(tokens[:4], ["/usr/bin/docker", "exec", "synth-gw-box", "/opt/workro-example/bin/gateway-cli"])
            seen_subcmds.add(tuple(tokens[4:]))
        self.assertEqual(
            seen_subcmds,
            {("quota", "--json"), ("models",), ("usage", "--csv", "--last", "24h")},
        )

    def test_usage_incremental_window_merge_dedup_and_24h_prune(self) -> None:
        ssh_log = self.root / "ssh_inc.log"
        now = datetime.now(timezone.utc)
        t_old_prune = _iso(now - timedelta(hours=25))
        t_keep_1 = _iso(now - timedelta(hours=2))
        t_keep_2 = _iso(now - timedelta(minutes=1))
        usage_csv_1 = (
            "request_id,time,provider,model,requested_model,status,error,cost_usd,swapped,handed_on\n"
            f"req-keep,{t_keep_1},openai,gpt-5.0,openai/gpt-5.0,200,false,0.10,false,false\n"
        )
        self._install_default_stubs(usage_csv=usage_csv_1, ssh_log=ssh_log)
        cfg = self._base_config()
        self._write_capacity_json(cfg)
        loaded = ops_config.load_capacity_config(config_dir=self.cfg_dir, check_exec=True)

        self.assertEqual(self._run_capacity("summary").returncode, 0)
        usage_cache = self.cache_dir / "v1" / loaded["config_digest"] / "usage.json"
        doc = json.loads(usage_cache.read_text(encoding="utf-8"))
        # Backdate fetched_at by 3 minutes (past 60s TTL) and inject one expired (>24h) row
        doc["fetched_at"] = _iso(now - timedelta(minutes=3))
        doc["rows"].append({
            "id": "dead01", "t": t_old_prune, "p": "openai", "m": "gpt-3.0",
            "rp": "openai", "ok": True, "c": 0.01, "auto": False,
        })
        usage_cache.write_text(json.dumps(doc), encoding="utf-8")

        # Next fetch returns duplicate req-keep plus new req-new
        usage_csv_2 = (
            "request_id,time,provider,model,requested_model,status,error,cost_usd,swapped,handed_on\n"
            f"req-keep,{t_keep_1},openai,gpt-5.0,openai/gpt-5.0,200,false,0.10,false,false\n"
            f"req-new,{t_keep_2},anthropic,claude-4.5,anthropic/claude-4.5,200,false,0.20,false,false\n"
        )
        (self.fixtures_dir / "usage.csv").write_text(usage_csv_2, encoding="utf-8")
        ssh_log.write_text("", encoding="utf-8")

        self.assertEqual(self._run_capacity("summary").returncode, 0)
        inc_invocations = [json.loads(line) for line in ssh_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        usage_calls = [inv[6].split(" ")[4:] for inv in inc_invocations if "usage" in inv[6]]
        self.assertEqual(len(usage_calls), 1)
        self.assertEqual(usage_calls[0][:3], ["usage", "--csv", "--last"])
        self.assertRegex(usage_calls[0][3], r"^[1-9][0-9]*m$")

        merged = json.loads(usage_cache.read_text(encoding="utf-8"))
        self.assertEqual(len(merged["rows"]), 2)
        self.assertEqual({r["m"] for r in merged["rows"]}, {"gpt-5.0", "claude-4.5"})


def _load_capacity_module():
    spec = importlib.util.spec_from_file_location("capacity_cli_under_test", CAPACITY_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ReadAtArgumentErrorAndCacheRaceTests(_CapacityFixtureBase):
    """8. read_at for live routes (incl. cache), scrubbed argument errors, future read_at, cache dir race."""

    def _cache_rows(self, route: str) -> list:
        loaded = ops_config.load_capacity_config(config_dir=self.cfg_dir, check_exec=True)
        path = self.cache_dir / "v1" / loaded["config_digest"] / f"{route}.json"
        return json.loads(path.read_text(encoding="utf-8"))["rows"]

    def test_freshness_is_evaluated_after_all_routes_finish(self) -> None:
        mod = _load_capacity_module()
        self._install_default_stubs()
        self._write_capacity_json(self._base_config())
        collect = mod.collect
        start = datetime.now(timezone.utc)
        env = {"WORKRO_CONFIG_DIR": str(self.cfg_dir), "WF_CAPACITY_MAX_AGE_SEC": "2"}
        with patch.dict(os.environ, env), patch.object(mod, "datetime", wraps=datetime) as clock:
            def delayed_collect(*args, **kwargs):
                result = collect(*args, **kwargs)
                clock.now.return_value = start + timedelta(seconds=3)
                return result

            for args, expected in ((["select", "--require", "claude"], 4), (["summary"], 0)):
                with self.subTest(args=args), patch.object(mod, "collect", delayed_collect), \
                        patch("sys.stdout", new_callable=io.StringIO) as out, patch("sys.stderr", io.StringIO()):
                    clock.now.return_value = start
                    self.assertEqual(mod.main(args), expected)
                    self.assertRegex(out.getvalue(), r"(?m)^\s*claude\s+.*未知")

    def test_agy_claude_read_at_is_command_finish_time_and_cache_keeps_it(self) -> None:
        self._install_default_stubs()
        agy_file = self.fixtures_dir / "agy.json"
        _write_py_stub(
            self.stub_agy,
            f"""
import sys, time
time.sleep(2)
sys.stdout.write(open({str(agy_file)!r}, encoding="utf-8").read())
""",
        )
        self._write_capacity_json(self._base_config(timeout_s=21))
        before = datetime.now(timezone.utc).replace(microsecond=0)
        first = self._run_capacity("collect")
        after = datetime.now(timezone.utc)
        self.assertEqual(first.returncode, 0, first.stderr)

        stamps = {}
        for route in ("agy", "claude"):
            rows = self._cache_rows(route)
            self.assertTrue(rows)
            got = {r["read_at"] for r in rows}
            self.assertEqual(len(got), 1, got)
            stamps[route] = got.pop()
            read_dt = gateway_snapshot.parse_time(stamps[route])
            self.assertIsNotNone(read_dt)
            self.assertLessEqual(before, read_dt)
            self.assertLessEqual(read_dt, after)
        # The slow command is stamped when it finished, not when the collector started.
        self.assertGreaterEqual(gateway_snapshot.parse_time(stamps["agy"]), before + timedelta(seconds=2))
        for channel in ("agy", "claude"):
            self.assertEqual(self._run_capacity("select", "--require", channel).returncode, 0)

        # Rows read from the cache keep the first read_at; once older than the max age they are unknown.
        time.sleep(3.2)
        for channel in ("agy", "claude"):
            with self.subTest(cached=channel):
                aged = self._run_capacity("select", "--require", channel, extra_env={"WF_CAPACITY_MAX_AGE_SEC": "2"})
                self.assertEqual(aged.returncode, 4, aged.stderr)
                self.assertEqual({r["read_at"] for r in self._cache_rows(channel)}, {stamps[channel]})
        again = self._run_capacity("collect")
        self.assertEqual(again.returncode, 0, again.stderr)
        emitted = [json.loads(line) for line in again.stdout.splitlines() if line.strip()]
        for channel in ("agy", "claude"):
            self.assertEqual({r["read_at"] for r in emitted if r["origin"] == channel}, {stamps[channel]})

    def test_malformed_read_at_and_missing_read_at_on_other_routes_are_unknown(self) -> None:
        now = datetime.now(timezone.utc)
        fut = _iso(now + timedelta(hours=4))
        agy_doc = {
            "status": "SUCCESS", "account": "agy-user-1", "readAt": "not-a-time",
            "command": {"data": {"groups": [{
                "name": "Claude and GPT models",
                "buckets": [
                    {"window": "5h", "remaining_fraction": 0.9, "reset_time": fut},
                    {"window": "weekly", "remaining_fraction": 0.9, "reset_time": fut},
                ],
            }]}},
        }
        claude_doc = {
            "type": "result", "is_error": False, "account": "claude-user-1", "readAt": "yesterday",
            "result": "Current session: 20% used\nCurrent week (all models): 30% used\n",
        }
        self._install_default_stubs(agy_doc=agy_doc, claude_doc=claude_doc)
        self._write_capacity_json(self._base_config(timeout_s=22))
        for channel in ("agy", "claude"):
            with self.subTest(malformed=channel):
                self.assertEqual(self._run_capacity("select", "--require", channel).returncode, 4)
                self.assertEqual({r.get("read_at") for r in self._cache_rows(channel)}, {None})

        entry = {
            "provider": "codex", "user": "c1", "kind": "subscription",
            "windows": [
                {"name": "5 hours", "remaining": 95, "resetsAt": fut},
                {"name": "7 days", "remaining": 90, "resetsAt": fut},
            ],
        }
        for route, ts, kwargs in (
            ("remote", 23, {"remote_quota": [entry], "local_quota": []}),
            ("local", 24, {"remote_quota": [], "local_quota": [entry]}),
        ):
            with self.subTest(missing_read_at=route):
                self._install_default_stubs(**kwargs)
                self._write_capacity_json(self._base_config(timeout_s=ts))
                self.assertEqual(self._run_capacity("select", "--require", "codex").returncode, 4)
                self.assertEqual({r.get("read_at") for r in self._cache_rows(route)}, {None})

    def test_argument_errors_are_scrubbed_and_exit_2_without_spawning(self) -> None:
        ssh_log = self.root / "ssh.log"
        self._install_default_stubs(ssh_log=ssh_log)
        self._write_capacity_json(self._base_config())
        home_val = linux_home_path("alice", "private", "notes")
        mail_val = mail_address("alice", "corp.invalid")
        host_val = "synth-gw-host"
        system_home = "/root/synthetic/notes"
        cases = [
            ("summary", system_home),
            ("summary", "--" + host_val),
            ("summary", "--prefix_" + host_val),
            (home_val,),
            ("collect", home_val, mail_val, host_val),
            ("select", f"--bogus={mail_val}"),
            ("select", "gate", "--frobnicate", host_val),
            ("summary", f"{host_val}:{home_val}"),
        ]
        for args in cases:
            with self.subTest(args=len(args)):
                res = self._run_capacity(*args)
                self.assertEqual(res.returncode, 2, res.stderr)
                self.assertEqual(res.stdout, "")
                self.assertTrue(res.stderr.startswith("ERROR: usage: "), res.stderr)
                self.assertIn("[redacted]", res.stderr)
                self.assertEqual(len(res.stderr.splitlines()), 1)
                for secret in (home_val, mail_val, host_val, "alice", system_home):
                    self.assertNotIn(secret, res.stderr)
        missing = self._run_capacity("select", "--require")
        self.assertEqual(missing.returncode, 2)
        self.assertTrue(missing.stderr.startswith("ERROR: usage: "), missing.stderr)
        self.assertFalse(ssh_log.exists())
        self.assertFalse(self.cache_dir.exists())

    def test_future_read_at_beyond_skew_is_unknown_and_small_skew_is_fresh(self) -> None:
        now = datetime.now(timezone.utc)
        fut = _iso(now + timedelta(days=3))
        self.assertLess(20, readings.MAX_FUTURE_SKEW_S)
        for label, delta, ts, want in (
            ("one_day_ahead", timedelta(days=1), 25, 4),
            ("small_skew", timedelta(seconds=20), 26, 0),
        ):
            with self.subTest(future_case=label):
                self._install_default_stubs(remote_quota=[{
                    "provider": "codex", "user": "c1", "readAt": _iso(now + delta), "kind": "subscription",
                    "windows": [
                        {"name": "5 hours", "remaining": 95, "resetsAt": fut},
                        {"name": "7 days", "remaining": 90, "resetsAt": fut},
                    ],
                }])
                self._write_capacity_json(self._base_config(timeout_s=ts))
                res = self._run_capacity("select", "--require", "codex")
                self.assertEqual(res.returncode, want, res.stderr)

    def test_cache_dir_created_concurrently_is_checked_and_used_or_refused(self) -> None:
        mod = _load_capacity_module()
        real_mkdir = os.mkdir
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir(mode=0o700)

        def racing_mkdir(kind: str, target: Path):
            def fake(path, mode=0o777):
                if Path(path) != target:
                    return real_mkdir(path, mode)
                # Another command wins the race between the lstat and the mkdir.
                if kind == "symlink":
                    os.symlink(elsewhere, target)
                else:
                    real_mkdir(target, 0o700)
                    os.chmod(target, 0o755 if kind == "wrong_mode" else 0o700)
                raise FileExistsError(17, "exists")
            return fake

        for kind in ("valid", "symlink", "wrong_mode"):
            for level in ("base", "version", "digest"):
                with self.subTest(kind=kind, level=level):
                    base = self.root / f"race-{kind}-{level}"
                    cfg = {"cache_dir": str(base), "version": 1, "config_digest": "0123456789abcdef"}
                    digest_dir = base / "v1" / cfg["config_digest"]
                    target = {"base": base, "version": base / "v1", "digest": digest_dir}[level]
                    with patch.object(os, "mkdir", side_effect=racing_mkdir(kind, target)):
                        if kind == "valid":
                            self.assertEqual(mod._prepare_cache_root(cfg), digest_dir)
                        else:
                            with self.assertRaises(ops_config.OpsConfigError) as ctx:
                                mod._prepare_cache_root(cfg)
                            self.assertNotIn(str(self.root), str(ctx.exception))
                    if kind == "valid":
                        for d in (base, base / "v1", digest_dir):
                            st = os.lstat(d)
                            self.assertTrue(stat.S_ISDIR(st.st_mode))
                            self.assertEqual(stat.S_IMODE(st.st_mode), 0o700)
                    else:
                        self.assertEqual(list(elsewhere.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
