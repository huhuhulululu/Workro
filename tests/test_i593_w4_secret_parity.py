"""Tests for Item 593 Wave 4 Card W4-1: single-source secret patterns & security parity."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

from tests._helpers_cli_run import git_identity_env
from tests.synthetic_shapes import (
    linux_home_path,
    macos_home_path,
    mail_address,
    private_host,
    private_ipv4,
    tailnet_host,
)
from workro import accept, accept_core, ledger as ledger_mod, ops_config, preflight_gate, readings, secret_patterns

REPO_ROOT = Path(__file__).resolve().parents[1]
SCANNER_SCRIPT = REPO_ROOT / "scripts" / "leak_scan.py"
REPO_KEY = "example/synth-repo"

# Construct synthetic test credentials from neutral fragments so repo scanners stay clean.
_ASIA_TOKEN = "AS" + "IA" + "Q7W2E9R4T6Y1U3I5"
_IBK_TOKEN = "ib" + "k_" + "a1b2_c3d4"
_XOXB_UNDERSCORE_8 = "xo" + "xb-" + "ab12_34c"
_XOXA_TOKEN = "xo" + "xa-" + "9z8y_7x6w"
_XOXR_TOKEN = "xo" + "xr-" + "1a2b3c4d"
_SK_UNDERSCORE_TOKEN = "sk" + "_" + "live_9a8b7c6d5e"
_GENERIC_HIGH_ENTROPY = "aB3dE6gH9jK2mN5p" + "Q8sT1vW4yZ7cF0iL"


def _run_git(cwd: Path, env: dict[str, str], *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(cwd), *args],
        env=env,
        text=True,
        stderr=subprocess.PIPE,
    ).strip()


class PreflightGateSecretParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-w4-1-parity-")))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.home = self.tmp / "home"
        self.home.mkdir(mode=0o700)
        self.env = git_identity_env(self.home, isolate_config=True)
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir(mode=0o700)

    def _init_repo(
        self,
        *,
        with_leak_scan: bool = False,
        base_files: dict[str, str] | None = None,
    ) -> tuple[Path, Path, str]:
        bare = self.tmp / "remote.git"
        if bare.exists():
            shutil.rmtree(bare)
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], env=self.env, check=True)
        wt = self.tmp / "wt"
        if wt.exists():
            shutil.rmtree(wt)
        wt.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(wt)], env=self.env, check=True)
        files: dict[str, str] = {"src/app.py": "def value():\n    return 1\n"}
        if with_leak_scan:
            files["scripts/leak_scan.py"] = "#!/usr/bin/env python3\nprint('sentinel')\n"
        if base_files:
            files.update(base_files)
        for rel, content in files.items():
            target = wt / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        _run_git(wt, self.env, "add", ".")
        _run_git(wt, self.env, "commit", "-q", "-m", "base")
        base_sha = _run_git(wt, self.env, "rev-parse", "HEAD")
        _run_git(wt, self.env, "push", "-q", bare.as_uri(), "HEAD:refs/heads/main")
        return wt, bare, base_sha

    def _commit_and_push(
        self,
        wt: Path,
        bare: Path,
        branch: str,
        updates: dict[str, str | bytes],
    ) -> str:
        _run_git(wt, self.env, "checkout", "-q", "-B", branch)
        for rel, content in updates.items():
            target = wt / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                target.write_bytes(content)
            else:
                target.write_text(content, encoding="utf-8")
        _run_git(wt, self.env, "add", "-A")
        _run_git(wt, self.env, "commit", "-q", "-m", f"update {branch}")
        tip = _run_git(wt, self.env, "rev-parse", "HEAD")
        _run_git(wt, self.env, "push", "-q", "-f", bare.as_uri(), f"HEAD:refs/heads/{branch}")
        return tip

    def _policy(self) -> dict:
        return {"repos": {REPO_KEY: {"verify_commands": ["python3 -c 'print(1)'"]}}}

    def _check_both_modes(self, wt: Path, bare: Path, branch: str, base_sha: str, tip: str) -> None:
        for remote in (False, True):
            preflight_gate.check_writer_revision(
                "run1-impl",
                repo=REPO_KEY,
                base_sha=base_sha,
                tip_sha=tip,
                allowed_files=["src/**"],
                risk="small",
                accept_policy=self._policy(),
                remote_writer=remote,
                writer_worktree=str(wt),
                branch=branch,
                push_url=bare.as_uri(),
                state_dir=str(self.state_dir),
            )

    def test_preflight_catches_asia_ibk_and_xoxb_in_text_and_quoted_binary_paths(self) -> None:
        wt, bare, base_sha = self._init_repo(with_leak_scan=False)
        secret_cases = (
            ("asia", _ASIA_TOKEN),
            ("ibk", _IBK_TOKEN),
            ("xoxb_underscore_8", _XOXB_UNDERSCORE_8),
        )
        for label, token in secret_cases:
            # 1. Text file path (including quoted/non-ASCII path)
            _run_git(wt, self.env, "checkout", "-q", "main")
            txt_branch = f"workro/txt-{label}"
            txt_tip = self._commit_and_push(
                wt,
                bare,
                txt_branch,
                {'src/caf\u00e9 "note.txt': f"token = {token!r}\n"},
            )
            for remote in (False, True):
                with self.subTest(kind="text", label=label, remote=remote):
                    with self.assertRaises(accept.ReviewRejected) as ctx:
                        preflight_gate.check_writer_revision(
                            "run1-impl",
                            repo=REPO_KEY,
                            base_sha=base_sha,
                            tip_sha=txt_tip,
                            allowed_files=["src/**"],
                            risk="small",
                            accept_policy=self._policy(),
                            remote_writer=remote,
                            writer_worktree=str(wt),
                            branch=txt_branch,
                            push_url=bare.as_uri(),
                            state_dir=str(self.state_dir),
                        )
                    self.assertIn("leak_detected", str(ctx.exception))
                    self.assertNotIn(token, str(ctx.exception))

            # 2. Quoted binary file path
            _run_git(wt, self.env, "checkout", "-q", "main")
            bin_branch = f"workro/bin-{label}"
            bin_tip = self._commit_and_push(
                wt,
                bare,
                bin_branch,
                {'src/foo"bar.bin': b"\x00\x01payload " + f"val={token}\n".encode("utf-8")},
            )
            for remote in (False, True):
                with self.subTest(kind="binary", label=label, remote=remote):
                    with self.assertRaises(accept.ReviewRejected) as ctx:
                        preflight_gate.check_writer_revision(
                            "run1-impl",
                            repo=REPO_KEY,
                            base_sha=base_sha,
                            tip_sha=bin_tip,
                            allowed_files=["src/**"],
                            risk="small",
                            accept_policy=self._policy(),
                            remote_writer=remote,
                            writer_worktree=str(wt),
                            branch=bin_branch,
                            push_url=bare.as_uri(),
                            state_dir=str(self.state_dir),
                        )
                    self.assertIn("leak_detected", str(ctx.exception))
                    self.assertNotIn(token, str(ctx.exception))

    def test_preflight_without_leak_scan_still_allows_non_secret_hygiene_and_generic_entropy(self) -> None:
        wt, bare, base_sha = self._init_repo(with_leak_scan=False)
        sample_body = "\n".join(
            [
                f"email = {mail_address('dev', 'example.org')!r}",
                f"mac_home = {macos_home_path('dev', 'work')!r}",
                f"linux_home = {linux_home_path('dev', 'work')!r}",
                f"priv_ip = {private_ipv4(10, 20, 30, 40, port=8080)!r}",
                f"lan_host = {private_host('worker', 'local')!r}",
                f"tailnet = {tailnet_host('box', 'tail9')!r}",
                f"generic_entropy = {_GENERIC_HIGH_ENTROPY!r}",
            ]
        ) + "\n"
        tip = self._commit_and_push(
            wt,
            bare,
            "workro/private-repo-ok",
            {
                "src/app.py": sample_body,
                'src/foo"bar.bin': b"\x00\x01" + sample_body.encode("utf-8"),
            },
        )
        # PR #861 Option A: repos without scripts/leak_scan.py only enforce secret-* rules.
        self._check_both_modes(wt, bare, "workro/private-repo-ok", base_sha, tip)

    def test_preflight_rejects_broad_allowlist_regexes_matching_leak_scan(self) -> None:
        broad_expressions = (
            "sk" + "-.*",
            ".*@.*",
            "AS" + "IA[0-9A-Z]{16}",
            "ib" + "k_.*",
            "xo" + "xb-.*",
            "/" + "Us" + "ers/.*",
            r"10\..*",
            r".*\.local",
            "[A-Za-z0-9_-]+",
        )
        for expr in broad_expressions:
            with self.subTest(expr=expr):
                with self.assertRaisesRegex(ValueError, "too broad"):
                    preflight_gate._parse_allowlist_bytes(f"src/app.py:{expr}\n".encode("utf-8"))

        # End-to-end: a broad allowlist committed at base fails closed with leak_detected.
        wt, bare, base_sha = self._init_repo(
            with_leak_scan=False,
            base_files={".leakscan-allow": "src/app.py:" + "sk" + "-.*\n"},
        )
        tip = self._commit_and_push(wt, bare, "workro/broad-allow", {"src/app.py": "x = 2\n"})
        for remote in (False, True):
            with self.subTest(remote=remote):
                with self.assertRaisesRegex(accept.ReviewRejected, "leak_detected"):
                    preflight_gate.check_writer_revision(
                        "run1-impl",
                        repo=REPO_KEY,
                        base_sha=base_sha,
                        tip_sha=tip,
                        allowed_files=["src/**"],
                        risk="small",
                        accept_policy=self._policy(),
                        remote_writer=remote,
                        writer_worktree=str(wt),
                        branch="workro/broad-allow",
                        push_url=bare.as_uri(),
                        state_dir=str(self.state_dir),
                    )


class LedgerAndRedactionParityTests(unittest.TestCase):
    def test_ledger_refuses_asia_ibk_and_xox_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            led = ledger_mod.Ledger(os.path.join(tmp, "state"))
            cases = (
                ("secret_asia", _ASIA_TOKEN),
                ("secret_instabox", _IBK_TOKEN),
                ("secret_slack", _XOXB_UNDERSCORE_8),
                ("secret_slack", _XOXA_TOKEN),
                ("secret_slack", _XOXR_TOKEN),
            )
            for expected_kind, token in cases:
                with self.subTest(kind=expected_kind, token=token[:5]):
                    with self.assertRaisesRegex(ledger_mod.LedgerError, rf"sensitive value \({expected_kind}\)"):
                        led.append({"type": "claim", "node": "n-1", "reason": f"leaked {token}"})
                    with self.assertRaisesRegex(ledger_mod.LedgerError, rf"sensitive value \({expected_kind}\)"):
                        led.append(
                            {
                                "type": "receipt",
                                "node": "n-1",
                                "exit_code": 20,
                                "ask_lines": [f"question with {token}"],
                            }
                        )
            self.assertEqual(led.read_events(), [])

    def test_ledger_hardened_permissions_and_rejects_symlinks_and_non_regular_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(os.path.realpath(tmp)) / "fresh-state"
            led = ledger_mod.Ledger(str(state_dir))
            self.assertEqual(stat.S_IMODE(state_dir.stat().st_mode), 0o700)

            led.append({"type": "claim", "node": "n-1", "attempt": 1, "fence": 1})
            self.assertEqual(stat.S_IMODE(Path(led.path).stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(Path(led.lock_path).stat().st_mode), 0o600)

            # Symlinked ledger.jsonl (pointing to existing file and dangling) must be rejected on read & append.
            target = Path(os.path.realpath(tmp)) / "outside.jsonl"
            target.write_text('{"type":"claim","node":"n-ext"}\n', encoding="utf-8")
            Path(led.path).unlink()
            Path(led.path).symlink_to(target)
            with self.assertRaises(ledger_mod.LedgerError):
                led.read_events()
            with self.assertRaises(ledger_mod.LedgerError):
                led.append({"type": "claim", "node": "n-2", "attempt": 1, "fence": 2})

            # Dangling symlink for ledger.jsonl must also be rejected (not treated as missing/empty).
            Path(led.path).unlink()
            Path(led.path).symlink_to(Path(os.path.realpath(tmp)) / "missing.jsonl")
            with self.assertRaises(ledger_mod.LedgerError):
                led.read_events()
            with self.assertRaises(ledger_mod.LedgerError):
                led.append({"type": "claim", "node": "n-2", "attempt": 1, "fence": 2})

            # Restore regular ledger file; symlinked lock file must be rejected on lock/read/append.
            Path(led.path).unlink()
            Path(led.lock_path).unlink()
            lock_target = Path(os.path.realpath(tmp)) / "outside.lock"
            lock_target.write_text("", encoding="utf-8")
            Path(led.lock_path).symlink_to(lock_target)
            with self.assertRaises(ledger_mod.LedgerError):
                led.read_events()
            with self.assertRaises(ledger_mod.LedgerError):
                led.append({"type": "claim", "node": "n-3", "attempt": 1, "fence": 3})

            # FIFO at ledger or lock path must not block and must be rejected.
            if hasattr(os, "mkfifo"):
                Path(led.lock_path).unlink()
                os.mkfifo(led.lock_path)
                with self.assertRaises(ledger_mod.LedgerError):
                    led.read_events()
                Path(led.lock_path).unlink()
                os.mkfifo(led.path)
                with self.assertRaises(ledger_mod.LedgerError):
                    led.read_events()

    def test_accept_core_redact_error_text_scrubs_asia_ibk_and_xox(self) -> None:
        raw = f"err asia={_ASIA_TOKEN} ibk={_IBK_TOKEN} slack={_XOXB_UNDERSCORE_8} alt={_XOXA_TOKEN}"
        scrubbed_public = accept_core.redact_error_text(raw)
        scrubbed_internal = accept_core._redact_error_text(raw)
        self.assertEqual(scrubbed_public, scrubbed_internal)
        for secret in (_ASIA_TOKEN, _IBK_TOKEN, _XOXB_UNDERSCORE_8, _XOXA_TOKEN):
            self.assertNotIn(secret, scrubbed_public)
        self.assertIn("[REDACTED]", scrubbed_public)


class SharedEntropyAndStandaloneLeakScanTests(unittest.TestCase):
    def test_shared_shannon_entropy_and_readings_sk_underscore_redaction(self) -> None:
        self.assertIs(ops_config._is_high_entropy_token, secret_patterns.is_high_entropy_token)
        self.assertIs(preflight_gate._high_entropy, secret_patterns.is_high_entropy_token)
        self.assertTrue(secret_patterns.is_high_entropy_token(_GENERIC_HIGH_ENTROPY))
        self.assertFalse(secret_patterns.is_high_entropy_token("abcdef0123456789" * 3))
        self.assertFalse(secret_patterns.is_high_entropy_token("TestMigrationV2HandlerForWorkflow"))
        self.assertEqual(ops_config.sensitive_string_reason(_GENERIC_HIGH_ENTROPY), "credential_shape_rejected")
        self.assertEqual(ops_config.sensitive_string_reason(_ASIA_TOKEN), "credential_shape_rejected")
        self.assertEqual(ops_config.sensitive_string_reason(_XOXA_TOKEN), "credential_shape_rejected")
        self.assertEqual(ops_config.sensitive_string_reason(_IBK_TOKEN), "credential_shape_rejected")

        # readings.py keeps sk_ redaction intact and scrubs canonical secrets too.
        for secret in (_SK_UNDERSCORE_TOKEN, _ASIA_TOKEN, _IBK_TOKEN, _XOXB_UNDERSCORE_8):
            with self.subTest(prefix=secret[:4]):
                self.assertEqual(readings._sensitive_string_reason(secret), "credential_shape_rejected")
                sanitized = readings._sanitize_handle(secret)
                self.assertTrue(sanitized.startswith("acct-"))
                self.assertNotIn(secret, sanitized)

    def test_standalone_leak_scan_runs_without_pythonpath_and_matches_canonical_rules(self) -> None:
        self.assertEqual(
            set(secret_patterns.CANONICAL_SECRET_PATTERNS.keys()),
            {
                "secret-sk",
                "secret-akia",
                "secret-asia",
                "secret-github",
                "secret-slack",
                "secret-instabox",
                "secret-private-key",
                "secret-hex-pat",
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp)) / "repo"
            repo.mkdir()
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "WORKRO_LEAK_WORDS_FILE")}
            subprocess.run(["git", "init", "-q", str(repo)], env=env, check=True)
            probe = repo / "probe.txt"
            probe.write_text(f"{_ASIA_TOKEN}\n{_IBK_TOKEN}\n{_XOXB_UNDERSCORE_8}\n", encoding="utf-8")
            subprocess.run(["git", "add", "probe.txt"], cwd=repo, env=env, check=True)
            res = subprocess.run(
                [sys.executable, str(SCANNER_SCRIPT)],
                cwd=repo,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res.returncode, 1, res.stderr)
            self.assertIn("probe.txt:1:secret-asia:", res.stdout)
            self.assertIn("probe.txt:2:secret-instabox:", res.stdout)
            self.assertIn("probe.txt:3:secret-slack:", res.stdout)


if __name__ == "__main__":
    unittest.main()
