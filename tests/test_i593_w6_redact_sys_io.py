"""Tests for Item 593 Wave 6 Card W6-4: unified redaction and sys_io atomic-write adoption."""

from __future__ import annotations

import ast
import errno
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests import config_test_dir
from tests.synthetic_shapes import linux_home_path, mail_address, tailnet_host
from workro import lane_probe, notify, policy, redact, secret_patterns, slots, sys_io

REPO_ROOT = Path(__file__).resolve().parents[1]
CAPACITY_PY = REPO_ROOT / "scripts" / "fleet" / "capacity.py"

# Assemble synthetic secret shapes from neutral fragments so repository scanners stay clean.
_SYNTH_SK = "sk" + "-" + "synth9a8b7c6d5e4f"
_SYNTH_GHP = "gh" + "p_" + "synth0000111122223333"
_SYNTH_GHPAT = "github_" + "pat_" + "11a2b3c4d5e6_k2l3m4n5o6p7"
_SYNTH_AKIA = "AK" + "IA" + "Z9X8C7V6B5N4M3K2"
_SYNTH_ASIA = "AS" + "IA" + "Q7W2E9R4T6Y1U3I5"
_SYNTH_XOXB = "xo" + "xb-" + "9z8y7x6w5v4u"
_SYNTH_XOXA = "xo" + "xa-" + "1a2b_3c4d"
_SYNTH_IBK = "ib" + "k_" + "a1b2_c3d4"
_SYNTH_PEM = "-" * 5 + "BE" + "GIN RSA " + "PRI" + "VATE " + "KE" + "Y" + "-" * 5
_SYNTH_JWT = "eyJ" + "hbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "a1b2c3d4e5f6g7h8i9j0"
_SYNTH_HEX40 = "a1b2c3d4e5" * 4
_SYNTH_HIGH_ENTROPY = "aB3dE6gH9jK2mN5p" + "Q8sT1vW4yZ7cF0iL"


def _load_capacity_module():
    spec = importlib.util.spec_from_file_location("_w6_4_capacity_mod", CAPACITY_PY)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ModuleHygieneTests(unittest.TestCase):
    def test_sys_io_has_zero_workro_imports(self) -> None:
        tree = ast.parse((REPO_ROOT / "src" / "workro" / "sys_io.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name.startswith("workro"), f"unexpected import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "sys_io must not use relative imports")
                if node.module:
                    self.assertFalse(node.module.startswith("workro"), f"unexpected from-import {node.module}")

    def test_redact_only_imports_stdlib_and_secret_patterns(self) -> None:
        tree = ast.parse((REPO_ROOT / "src" / "workro" / "redact.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level > 0:
                self.assertEqual(node.module, "secret_patterns")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name.startswith("workro"))


class RedactKeyValueAndParityTests(unittest.TestCase):
    def test_expanded_key_value_redaction_preserves_key_and_context(self) -> None:
        cases = [
            ("API_KEY=val123", "API_KEY=[REDACTED]"),
            ("foo_api_key=value", "foo_api_key=[REDACTED]"),
            ("OPENAI_API_KEY=secret_value_99", "OPENAI_API_KEY=[REDACTED]"),
            ("ACCESS_TOKEN=tok_value_42", "ACCESS_TOKEN=[REDACTED]"),
            ("my_access_token=abc123", "my_access_token=[REDACTED]"),
            ("AUTH_TOKEN=auth_val_77", "AUTH_TOKEN=[REDACTED]"),
            ("service-auth-token=xyz", "service-auth-token=[REDACTED]"),
            ("SECRET_KEY=sec_val_88", "SECRET_KEY=[REDACTED]"),
            ("aws_secret_key=mysecret", "aws_secret_key=[REDACTED]"),
            ("PRIVATE_KEY=priv_val_55", "PRIVATE_KEY=[REDACTED]"),
            ("rsa_private_key=pem_body_val", "rsa_private_key=[REDACTED]"),
            ("error: foo_api_key=value, retry=true", "error: foo_api_key=[REDACTED], retry=true"),
            ("env(ACCESS_TOKEN=val99); done", "env(ACCESS_TOKEN=[REDACTED]); done"),
            ('{"' + "api_" + 'key": "quoted secret", "ok": true}', '{"' + "api_" + 'key": "[REDACTED]", "ok": true}'),
            ("AUTH_" + "TOKEN" + "='single quoted value' ok", "AUTH_" + "TOKEN" + "='[REDACTED]' ok"),
            ("SECRET_KEY: colon_val", "SECRET_KEY: [REDACTED]"),
            ("PRIVATE_KEY:=walrus_val", "PRIVATE_KEY:=[REDACTED]"),
            ("API_" + "KEY" + '="unterminated_secret', "API_" + "KEY" + '="[REDACTED]'),
            (
                '{"' + "API_" + 'KEY": "part\\"tail", "ok": true}',
                '{"' + "API_" + 'KEY": "[REDACTED]", "ok": true}',
            ),
            ("AUTH_" + "TOKEN" + "='part\\'tail' ok", "AUTH_" + "TOKEN" + "='[REDACTED]' ok"),
            ("API_" + "KEY=abc&status=ok", "API_" + "KEY=[REDACTED]&status=ok"),
            ("[" + "API_" + "KEY=abc]", "[" + "API_" + "KEY=[REDACTED]]"),
            ('pass' + 'word = "sample123"', 'pass' + 'word = "[REDACTED]"'),
            ("API_" + 'KEY = "demo456"', "API_" + 'KEY = "[REDACTED]"'),
            ("ACCESS_" + "TOKEN = abc", "ACCESS_" + "TOKEN = [REDACTED]"),
            ("API_" + r'KEY=\"secret\"', "API_" + r'KEY=\"[REDACTED]\"'),
            (r'{\"' + "API_" + r'KEY\": \"secret\"}', r'{\"' + "API_" + r'KEY\": \"[REDACTED]\"}'),
            (
                r'{\"' + "API_" + r'KEY\": \"part\\\"tail\", \"ok\": true}',
                r'{\"' + "API_" + r'KEY\": \"[REDACTED]\", \"ok\": true}',
            ),
            (
                "API_" + "KEY= " + "AUTH_" + "KEY = secret99",
                "API_" + "KEY= " + "AUTH_" + "KEY = [REDACTED]",
            ),
            ("pass" + "word=alpha,beta", "pass" + "word=[REDACTED]"),
            ("pass" + "word=alpha;beta", "pass" + "word=[REDACTED]"),
            ("pass" + "word=a;b", "pass" + "word=[REDACTED]"),
            ("pass" + "word=a}b", "pass" + "word=[REDACTED]"),
            ("pass" + "word=a)b", "pass" + "word=[REDACTED]"),
            ("pass" + "word=a]b", "pass" + "word=[REDACTED]"),
            ("sec" + "ret=a;b)c", "sec" + "ret=[REDACTED]"),
            ("{pass" + "word: secret}", "{pass" + "word: [REDACTED]}"),
            ("{pass" + "word: alpha,beta}", "{pass" + "word: [REDACTED]}"),
            ("(tok" + "en=abc)", "(tok" + "en=[REDACTED])"),
            ("(tok" + "en=a)b)", "(tok" + "en=[REDACTED])"),
            ("tok" + "en=abc, status=ok", "tok" + "en=[REDACTED], status=ok"),
            ("pass" + "word=alpha,beta, status=ok", "pass" + "word=[REDACTED], status=ok"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                out = redact.redact_error_text(raw)
                self.assertEqual(out, expected)
                # Idempotent on repeated calls.
                self.assertEqual(redact.redact_error_text(out), expected)

        escaped_json = '{"' + "API_" + 'KEY": "part\\"tail", "ok": true}'
        escaped_out = redact.redact_error_text(escaped_json)
        self.assertNotIn("tail", escaped_out)
        self.assertEqual(escaped_out, '{"' + "API_" + 'KEY": "[REDACTED]", "ok": true}')

    def test_non_secret_text_is_not_corrupted(self) -> None:
        safe_samples = [
            "example/demo is waiting (checks_failed); next: sign off PR #7.",
            "input_tokens=42 output_tokens=17 public_key=ssh-ed25519 key=dispatch-1",
            "API_" + 'KEY="" ' + "ACCESS_" + "TOKEN=''",
            "API_" + r'KEY=\"\"',
            "API_" + "KEY=\nnext_line_is_safe",
            "API_" + "KEY= status=ok",
            "API_" + "KEY = status=ok",
            "{pass" + "word: }",
            "(tok" + "en=)",
            "tok" + "en=, status=ok",
            "parser nextToken=IDENTIFIER",
            "auth_failed_401",
            "commit=1111111 drift=0 release_hash=hash-a",
        ]
        for sample in safe_samples:
            with self.subTest(sample=sample):
                self.assertEqual(redact.redact_error_text(sample), sample)

    def test_canonical_secret_patterns_and_url_auth_parity(self) -> None:
        synth_url = "https://" + "user:pass" + "@" + "example.invalid/repo"
        raw = (
            f"sk={_SYNTH_SK} gh={_SYNTH_GHP} pat={_SYNTH_GHPAT} "
            f"akia={_SYNTH_AKIA} asia={_SYNTH_ASIA} xoxb={_SYNTH_XOXB} "
            f"xoxa={_SYNTH_XOXA} ibk={_SYNTH_IBK} pem={_SYNTH_PEM} "
            f"jwt={_SYNTH_JWT} hex_pat: --token {_SYNTH_HEX40} "
            f"url={synth_url} "
            f"Authorization: Bearer tok_bearer_123 password=pw123 secret=sec123"
        )
        out = redact.redact_error_text(raw, extra_literals=["custom-literal-secret"])
        for needle in (
            _SYNTH_SK,
            _SYNTH_GHP,
            _SYNTH_GHPAT,
            _SYNTH_AKIA,
            _SYNTH_ASIA,
            _SYNTH_XOXB,
            _SYNTH_XOXA,
            _SYNTH_IBK,
            _SYNTH_PEM,
            _SYNTH_JWT,
            _SYNTH_HEX40,
            "user:pass",
            "tok_bearer_123",
            "pw123",
            "sec123",
        ):
            self.assertNotIn(needle, out)
        self.assertIn("https://[REDACTED]" + "@" + "example.invalid/repo", out)
        self.assertIn("Authorization: Bearer [REDACTED]", out)
        self.assertIn("password=[REDACTED]", out)
        self.assertIn("secret=[REDACTED]", out)
        self.assertIn("--token [REDACTED]", out)
        self.assertEqual(
            redact.redact_error_text("prefix custom-literal-secret suffix", extra_literals=["custom-literal-secret"]),
            "prefix [REDACTED] suffix",
        )

    def test_scrub_text_and_deep_scrub_unify_secret_patterns_and_kv(self) -> None:
        email = mail_address("bob", "corp.invalid")
        home = linux_home_path("bob", "secret")
        host = tailnet_host("box1", "tail99")
        cfg_re = redact.build_literal_pattern(["synth-gw-host", "gw-primary"])
        raw = {
            "msg": (
                f"{email} {home} {host} synth-gw-host foo_api_key=val1 "
                f"ACCESS_TOKEN=val2 {_SYNTH_ASIA} {_SYNTH_HIGH_ENTROPY}"
            ),
            "items": ("PRIVATE_KEY=val3", 42),
        }
        scrubbed = redact.deep_scrub(raw, cfg_re=cfg_re)
        self.assertIsInstance(scrubbed["items"], list)
        text = json.dumps(scrubbed)
        for needle in (email, home, host, "synth-gw-host", "val1", "val2", "val3", _SYNTH_ASIA, _SYNTH_HIGH_ENTROPY):
            self.assertNotIn(needle, text)
        self.assertIn("foo_api_key=[redacted]", scrubbed["msg"])
        self.assertIn("ACCESS_TOKEN=[redacted]", scrubbed["msg"])
        self.assertEqual(scrubbed["items"], ["PRIVATE_KEY=[redacted]", 42])
        self.assertTrue(secret_patterns.is_high_entropy_token(_SYNTH_HIGH_ENTROPY))


class SysIoSymlinkAndDirFdTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))

    def test_atomic_write_rejects_symlink_destination(self) -> None:
        victim = self.root / "victim.txt"
        victim.write_text("original\n", encoding="utf-8")
        link = self.root / "target.txt"
        link.symlink_to(victim)

        with self.assertRaises(OSError) as ctx:
            sys_io.atomic_write_text(link, "overwritten\n")
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(victim.read_text(encoding="utf-8"), "original\n")
        self.assertTrue(link.is_symlink())
        self.assertEqual(list(self.root.glob(".target.txt.tmp.*")), [])

    def test_atomic_write_bytes_with_dir_fd_mode_fsync_and_symlink_rejection(self) -> None:
        subdir = self.root / "sub"
        subdir.mkdir(mode=0o700)
        victim = self.root / "outside.json"
        victim.write_text("keep\n", encoding="utf-8")
        dir_fd = os.open(subdir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        self.addCleanup(os.close, dir_fd)

        fsynced: list[int] = []
        real_fsync = os.fsync

        def spy_fsync(fd: int) -> None:
            fsynced.append(fd)
            real_fsync(fd)

        with mock.patch("workro.sys_io.os.fsync", side_effect=spy_fsync):
            sys_io.atomic_write_bytes(
                "data.json",
                b'{"ok":true}\n',
                mode=0o600,
                mkdir=False,
                dir_fsync=True,
                dir_fd=dir_fd,
                tmp_prefix=".data-",
                tmp_suffix=".tmp",
            )
        dest = subdir / "data.json"
        self.assertEqual(dest.read_bytes(), b'{"ok":true}\n')
        self.assertEqual(stat.S_IMODE(dest.lstat().st_mode), 0o600)
        self.assertGreaterEqual(len(fsynced), 2)
        self.assertIn(dir_fd, fsynced)

        # Reject path traversal / slashes when dir_fd is used.
        for bad_name in ("../escape.json", "a/b.json", "", "."):
            with self.assertRaises(ValueError):
                sys_io.atomic_write_bytes(bad_name, b"{}", mkdir=False, dir_fd=dir_fd)

        # Reject symlink destination inside dir_fd.
        link = subdir / "linked.json"
        link.symlink_to(victim)
        with self.assertRaises(OSError) as ctx:
            sys_io.atomic_write_bytes("linked.json", b"bad", mkdir=False, dir_fd=dir_fd)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep\n")
        self.assertEqual(list(subdir.glob(".linked.json*")), [])


class AdoptedModulesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = config_test_dir()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))

    def test_capacity_atomic_write_symlink_safe_and_kv_scrub(self) -> None:
        cap = _load_capacity_module()
        out_dir = self.root / "cap"
        out_dir.mkdir(mode=0o700)
        dest = out_dir / "remote.json"
        cap._atomic_write_json(dest, {"ok": True})
        self.assertEqual(stat.S_IMODE(dest.lstat().st_mode), 0o600)
        self.assertEqual(json.loads(dest.read_text(encoding="utf-8")), {"ok": True})

        victim = self.root / "cap-victim.json"
        victim.write_text("preserve\n", encoding="utf-8")
        sym = out_dir / "sym.json"
        sym.symlink_to(victim)
        with self.assertRaises(OSError) as ctx:
            cap._atomic_write_json(sym, {"overwrite": True})
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(victim.read_text(encoding="utf-8"), "preserve\n")
        self.assertEqual(list(out_dir.glob(".sym.json.tmp.*")), [])

        scrubbed = cap.scrub_text("err foo_api_key=abc123 ACCESS_TOKEN=tok456 PRIVATE_KEY=priv789")
        self.assertEqual(scrubbed, "err foo_api_key=[redacted] ACCESS_TOKEN=[redacted] PRIVATE_KEY=[redacted]")

    def test_capacity_standalone_import_and_cli_without_pythonpath(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        script = (
            "import importlib.util, sys\n"
            f"spec = importlib.util.spec_from_file_location('cap_standalone', {str(CAPACITY_PY)!r})\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(mod)\n"
            "out = mod.scrub_text('foo_api_key=s3cr3t ACCESS_TOKEN=tok9')\n"
            "assert out == 'foo_api_key=[redacted] ACCESS_TOKEN=[redacted]', out\n"
            "assert hasattr(mod.sys_io, 'atomic_write_bytes')\n"
            "print('OK')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "OK")

        cli_proc = subprocess.run(
            [sys.executable, "-I", "-B", str(CAPACITY_PY), "--help"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(cli_proc.returncode, 0, cli_proc.stderr)
        self.assertIn("capacity.py", cli_proc.stdout)

    def test_lane_probe_atomic_write_symlink_rejection_and_report_redaction(self) -> None:
        probe_dir = self.root / "probe"
        probe_dir.mkdir(mode=0o700)
        target = probe_dir / "lanes.json"
        lane_probe._atomic_write_json(target, b'{"lanes":[]}\n', 0o600)
        self.assertEqual(stat.S_IMODE(target.lstat().st_mode), 0o600)
        self.assertEqual(target.read_bytes(), b'{"lanes":[]}\n')

        victim = self.root / "probe-victim.json"
        victim.write_bytes(b"original\n")
        sym = probe_dir / "sym-lanes.json"
        sym.symlink_to(victim)
        with self.assertRaises(policy.ConfigFileError):
            lane_probe._atomic_write_json(sym, b'{"lanes":[]}\n', 0o600)
        self.assertEqual(victim.read_bytes(), b"original\n")
        self.assertEqual(list(probe_dir.glob(".sym-lanes.json.tmp.*")), [])

        rendered = lane_probe.format_probe_report(
            {
                "applied": False,
                "ok": False,
                "probed_at": "2026-12-30T00:00:00Z",
                "results": [
                    {
                        "lane_id": "codex-local",
                        "previous_status": "live",
                        "status": "stopped",
                        "probe_reason": "err API_KEY=secret123 ACCESS_TOKEN=tok456",
                        "probed_at": "2026-12-30T00:00:00Z",
                    }
                ],
            }
        )
        self.assertNotIn("secret123", rendered)
        self.assertNotIn("tok456", rendered)
        self.assertIn("API_KEY=[REDACTED]", rendered)
        self.assertIn("ACCESS_TOKEN=[REDACTED]", rendered)

    def test_lane_probe_atomic_write_best_effort_dir_fsync_and_strict_file_fsync(self) -> None:
        probe_dir = self.root / "probe-dir-fsync"
        probe_dir.mkdir(mode=0o700)
        target = probe_dir / "lanes.json"
        real_fsync = os.fsync
        dir_fsync_calls: list[int] = []
        file_fsync_calls: list[int] = []

        def fail_dir_fsync(fd: int) -> None:
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                dir_fsync_calls.append(fd)
                raise OSError(errno.EIO, "simulated dir fsync EIO")
            file_fsync_calls.append(fd)
            real_fsync(fd)

        with mock.patch("os.fsync", side_effect=fail_dir_fsync):
            lane_probe._atomic_write_json(target, b'{"lanes":["ok"]}\n', 0o600)

        self.assertEqual(len(file_fsync_calls), 1)
        self.assertEqual(len(dir_fsync_calls), 1)
        self.assertEqual(target.read_bytes(), b'{"lanes":["ok"]}\n')
        self.assertEqual(stat.S_IMODE(target.lstat().st_mode), 0o600)
        self.assertEqual(list(probe_dir.glob(".lanes.json.tmp.*")), [])

        def fail_file_fsync(fd: int) -> None:
            if not stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, "simulated file fsync EIO")
            real_fsync(fd)

        with mock.patch("os.fsync", side_effect=fail_file_fsync):
            with self.assertRaises(OSError) as ctx:
                lane_probe._atomic_write_json(target, b'{"lanes":["new"]}\n', 0o600)
        self.assertEqual(ctx.exception.errno, errno.EIO)
        self.assertEqual(target.read_bytes(), b'{"lanes":["ok"]}\n')
        self.assertEqual(list(probe_dir.glob(".lanes.json.tmp.*")), [])

    def test_notify_redacts_kv_secrets_and_rejects_symlink_destination(self) -> None:
        run_dir = self.root / "notify-run"
        fields = {
            "phase": "ship",
            "state": "failed",
            "reason": "failed foo_api_key=val1 ACCESS_TOKEN=val2",
            "repo": "example/demo",
            "outcome": "blocked AUTH_TOKEN=val3",
            "next_step": "rotate SECRET_KEY=val4 and PRIVATE_KEY=val5",
        }
        report_path = notify.write_report(run_dir, fields)
        text = report_path.read_text(encoding="utf-8")
        self.assertEqual(stat.S_IMODE(report_path.lstat().st_mode), 0o600)
        for secret in ("val1", "val2", "val3", "val4", "val5"):
            self.assertNotIn(secret, text)
        for expected in (
            "foo_api_key=[REDACTED]",
            "ACCESS_TOKEN=[REDACTED]",
            "AUTH_TOKEN=[REDACTED]",
            "SECRET_KEY=[REDACTED]",
            "PRIVATE_KEY=[REDACTED]",
        ):
            self.assertIn(expected, text)

        spaced_run = self.root / "notify-spaced-escaped"
        spaced_report = notify.write_report(
            spaced_run,
            {
                "phase": "ship",
                "state": "failed",
                "reason": (
                    'pass' + 'word = "sample123" '
                    + "API_" + 'KEY = "demo456" '
                    + "ACCESS_" + "TOKEN = abc"
                ),
                "repo": "example/demo",
                "outcome": "API_" + r'KEY=\"secret\" ' + r'{\"' + "API_" + r'KEY\": \"secret\"}',
            },
        )
        spaced_text = spaced_report.read_text(encoding="utf-8")
        for leaked in ("sample123", "demo456", "abc", "secret"):
            self.assertNotIn(leaked, spaced_text)
        for expected in (
            'pass' + 'word = "[REDACTED]"',
            "API_" + 'KEY = "[REDACTED]"',
            "ACCESS_" + "TOKEN = [REDACTED]",
            "API_" + r'KEY=\"[REDACTED]\"',
            r'{\"' + "API_" + r'KEY\": \"[REDACTED]\"}',
        ):
            self.assertIn(expected, spaced_text)

        punct_run = self.root / "notify-unquoted-punct"
        punct_report = notify.write_report(
            punct_run,
            {
                "phase": "ship",
                "state": "failed",
                "reason": (
                    "pass" + "word=alpha,beta "
                    + "pass" + "word=a;b "
                    + "pass" + "word=a}b "
                    + "pass" + "word=a)b"
                ),
                "repo": "example/demo",
                "outcome": "{pass" + "word: secret} (tok" + "en=abc) tok" + "en=abc, status=ok",
            },
        )
        punct_text = punct_report.read_text(encoding="utf-8")
        for leaked in ("alpha", "beta", "a;b", "a}b", "a)b", "secret", "abc"):
            self.assertNotIn(leaked, punct_text)
        for expected in (
            "pass" + "word=[REDACTED] "
            + "pass" + "word=[REDACTED] "
            + "pass" + "word=[REDACTED] "
            + "pass" + "word=[REDACTED]",
            "{pass" + "word: [REDACTED]} (tok" + "en=[REDACTED]) tok" + "en=[REDACTED], status=ok",
        ):
            self.assertIn(expected, punct_text)

        # Failed send diagnostic also redacts API_KEY=/ACCESS_TOKEN= in notify.json.
        fail_run = self.root / "notify-fail"
        fake_fail = subprocess.CompletedProcess([], 1, b"", b"http error API_KEY=errsec1 ACCESS_TOKEN=errsec2")
        with mock.patch.object(notify.subprocess, "run", return_value=fake_fail):
            outcome = notify.notify(
                fail_run,
                {"phase": "ship", "state": "failed", "reason": "ok", "repo": "example/demo"},
                "origin-1",
                "handoff",
                env={"ORCA_AGENT_SESSION_ID": "caller-1"},
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
        self.assertEqual(outcome, "failed")
        rec = json.loads((fail_run / "notify.json").read_text(encoding="utf-8"))
        self.assertNotIn("errsec1", rec["error"])
        self.assertNotIn("errsec2", rec["error"])
        self.assertIn("API_KEY=[REDACTED]", rec["error"])
        self.assertIn("ACCESS_TOKEN=[REDACTED]", rec["error"])

        # Symlink report.md is rejected without touching target; symlink notify.json is ignored by _read_record.
        sym_run = self.root / "notify-sym"
        sym_run.mkdir(mode=0o700)
        victim = self.root / "notify-victim.md"
        victim.write_text("untouched\n", encoding="utf-8")
        (sym_run / "report.md").symlink_to(victim)
        with self.assertRaises(OSError) as ctx:
            notify.write_report(sym_run, {"phase": "ship", "state": "ok", "reason": "ok", "repo": "example/demo"})
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(victim.read_text(encoding="utf-8"), "untouched\n")

        (sym_run / "notify.json").symlink_to(victim)
        self.assertIsNone(notify._read_record(sym_run / "notify.json"))

    def test_slots_holds_atomic_write_and_symlink_safety(self) -> None:
        cfg_dir = self.root / "slots-cfg"
        cfg_dir.mkdir(mode=0o700)
        cfg_dir.chmod(0o700)
        limits = {
            "local_workers": {"value": [1, 2], "source": "test"},
            "plane_caps": {"value": {"cloud": 2, "remote": 2, "vm": 2, "local": 2}, "source": "test"},
            "hosts": {"node-a": {"placements": ["local"], "max_total": 2, "max_heavy": 1}},
        }
        (cfg_dir / "limits.json").write_text(json.dumps(limits) + "\n", encoding="utf-8")

        hold = slots.add_hold("node-a", kind="heavy", ref="manual-w6", ttl_s=60, config_dir=cfg_dir, now=1000)
        holds_path = cfg_dir / slots.CAPACITY_DIRNAME / slots.HOLDS_FILENAME
        self.assertEqual(stat.S_IMODE(holds_path.lstat().st_mode), 0o600)
        self.assertEqual(len(json.loads(holds_path.read_text(encoding="utf-8"))["holds"]), 1)

        released = slots.release_hold(hold["id"], config_dir=cfg_dir, now=1001)
        self.assertEqual(released["id"], hold["id"])
        self.assertEqual(json.loads(holds_path.read_text(encoding="utf-8"))["holds"], [])

        # Symlink host-holds.json is refused by _write_holds_locked via sys_io without touching victim.
        victim = self.root / "holds-victim.json"
        victim.write_text("victim\n", encoding="utf-8")
        holds_path.unlink()
        holds_path.symlink_to(victim)
        cap_fd = os.open(cfg_dir / slots.CAPACITY_DIRNAME, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        self.addCleanup(os.close, cap_fd)
        with self.assertRaises(slots.SlotError) as ctx:
            slots._write_holds_locked(cap_fd, [])
        self.assertEqual(ctx.exception.code, "holds_write_failed")
        self.assertEqual(victim.read_text(encoding="utf-8"), "victim\n")
        self.assertEqual(list((cfg_dir / slots.CAPACITY_DIRNAME).glob(".host-holds-*.json.tmp")), [])


if __name__ == "__main__":
    unittest.main()
