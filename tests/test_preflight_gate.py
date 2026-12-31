"""Tests for static Gate B preflight_gate, its driver wiring, and Gate C self-check."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests._helpers_cli_run import git_identity_env
from tests.cli_harness import write_synthetic_repo_policy
from tests.synthetic_shapes import macos_home_path, mail_address, private_ipv4, tailnet_host
from tests._helpers_workro_run import REPO_KEY, _WorkroRunDriverBase, workro_remote
from workro import accept, cursor_cloud, exec_local, ledger, preflight_gate, remote_dispatch

_CONFLICT_LEFT = "<" * 7 + " HEAD"
_CONFLICT_MID = "=" * 7
_CONFLICT_RIGHT = ">" * 7 + " branch"
_BANNED_UPPER = ("IMPORTANT", "MUST", "NEVER", "READ-ONLY", "ONLY", "NOT")


def _run_git(cwd: Path, env: dict[str, str], *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(cwd), *args],
        env=env,
        text=True,
        stderr=subprocess.PIPE,
    ).strip()


class PreflightGateStaticChecksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-preflight-gate-")))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.home = self.tmp / "home"
        self.home.mkdir(mode=0o700)
        self.env = git_identity_env(self.home, isolate_config=True)
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir(mode=0o700)

    def _init_repo_and_remote(
        self,
        *,
        with_leak_scan: bool = True,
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
        files: dict[str, str] = {
            "src/app.py": "def value():\n    return 1\n",
            "note.txt": "base\n",
        }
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
        updates: dict[str, str | bytes | None],
        *,
        allow_empty: bool = False,
    ) -> str:
        _run_git(wt, self.env, "checkout", "-q", "-B", branch)
        for rel, content in updates.items():
            path = wt / rel
            if content is None:
                if path.exists():
                    path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                if isinstance(content, bytes):
                    path.write_bytes(content)
                else:
                    path.write_text(content, encoding="utf-8")
        _run_git(wt, self.env, "add", "-A")
        commit_args = ["commit", "-q", "-m", f"update {branch}"]
        if allow_empty:
            commit_args.insert(1, "--allow-empty")
        _run_git(wt, self.env, *commit_args)
        tip = _run_git(wt, self.env, "rev-parse", "HEAD")
        _run_git(wt, self.env, "push", "-q", "-f", bare.as_uri(), f"HEAD:refs/heads/{branch}")
        return tip

    def _policy(self, high_risk_paths: list[str] | object = ()) -> dict:
        entry: dict = {"verify_commands": ["python3 -c 'print(1)'"]}
        if high_risk_paths != ():
            entry["high_risk_paths"] = high_risk_paths
        return {"repos": {REPO_KEY: entry}}

    def _run_both_modes(self, wt: Path, bare: Path, branch: str, **kwargs) -> None:
        preflight_gate.check_writer_revision(
            "run1-impl",
            repo=REPO_KEY,
            remote_writer=False,
            writer_worktree=str(wt),
            **kwargs,
        )
        preflight_gate.check_writer_revision(
            "run1-impl",
            repo=REPO_KEY,
            remote_writer=True,
            branch=branch,
            push_url=bare.as_uri(),
            state_dir=str(self.state_dir),
            **kwargs,
        )

    def test_clean_pass_including_intentional_trailing_whitespace_in_fixture(self) -> None:
        wt, bare, base_sha = self._init_repo_and_remote(with_leak_scan=True)
        tip = self._commit_and_push(
            wt,
            bare,
            "workro/clean",
            {
                "src/app.py": "def value():\n    return 2\n",
                "note.txt": "line with intentional trailing spaces   \n\n",
            },
        )
        self._run_both_modes(
            wt,
            bare,
            "workro/clean",
            base_sha=base_sha,
            tip_sha=tip,
            allowed_files=["src/app.py", "note.txt"],
            risk="small",
            accept_policy=self._policy(),
        )

    def test_all_eight_static_failure_modes_and_hook_clearing(self) -> None:
        wt, bare, base_sha = self._init_repo_and_remote(with_leak_scan=True)

        # 1. tip_mismatch
        tip_ok = self._commit_and_push(wt, bare, "workro/tip", {"note.txt": "ok\n"})
        for remote in (False, True):
            hook_cleared: list[bool] = []
            with self.assertRaises(accept.ReviewRejected) as ctx:
                preflight_gate.check_writer_revision(
                    "run1-impl",
                    repo=REPO_KEY,
                    base_sha=base_sha,
                    tip_sha="a" * 40,
                    allowed_files=["note.txt"],
                    risk="small",
                    accept_policy=self._policy(),
                    remote_writer=remote,
                    writer_worktree=str(wt),
                    branch="workro/tip",
                    push_url=bare.as_uri(),
                    state_dir=str(self.state_dir),
                    on_reject=lambda: hook_cleared.append(True),
                )
            self.assertEqual(hook_cleared, [True])
            self.assertIn("tip_mismatch", str(ctx.exception))
            self.assertIn("start a fresh run", str(ctx.exception))
            self.assertNotEqual(tip_ok, "a" * 40)

        # 2. base_not_ancestor
        _run_git(wt, self.env, "checkout", "-q", "--orphan", "workro/orphan")
        (wt / "note.txt").write_text("orphan\n", encoding="utf-8")
        _run_git(wt, self.env, "add", "note.txt")
        _run_git(wt, self.env, "commit", "-q", "-m", "orphan")
        orphan_tip = _run_git(wt, self.env, "rev-parse", "HEAD")
        _run_git(wt, self.env, "push", "-q", "-f", bare.as_uri(), "HEAD:refs/heads/workro/orphan")
        for remote in (False, True):
            with self.assertRaises(accept.ReviewRejected) as ctx:
                preflight_gate.check_writer_revision(
                    "run1-impl",
                    repo=REPO_KEY,
                    base_sha=base_sha,
                    tip_sha=orphan_tip,
                    allowed_files=["note.txt"],
                    risk="small",
                    accept_policy=self._policy(),
                    remote_writer=remote,
                    writer_worktree=str(wt),
                    branch="workro/orphan",
                    push_url=bare.as_uri(),
                    state_dir=str(self.state_dir),
                )
            self.assertIn("base_not_ancestor", str(ctx.exception))

        # Reset back to main for remaining checks.
        _run_git(wt, self.env, "checkout", "-q", "main")

        # 3. empty_diff
        empty_tip = self._commit_and_push(wt, bare, "workro/empty", {}, allow_empty=True)
        for remote in (False, True):
            with self.assertRaises(accept.ReviewRejected) as ctx:
                preflight_gate.check_writer_revision(
                    "run1-impl",
                    repo=REPO_KEY,
                    base_sha=base_sha,
                    tip_sha=empty_tip,
                    allowed_files=["note.txt"],
                    risk="small",
                    accept_policy=self._policy(),
                    remote_writer=remote,
                    writer_worktree=str(wt),
                    branch="workro/empty",
                    push_url=bare.as_uri(),
                    state_dir=str(self.state_dir),
                )
            self.assertIn("empty_diff", str(ctx.exception))

        # 4. out_of_scope_file
        _run_git(wt, self.env, "checkout", "-q", "main")
        oos_tip = self._commit_and_push(wt, bare, "workro/oos", {"note.txt": "ok\n", "secret_extra.txt": "no\n"})
        for remote in (False, True):
            with self.assertRaises(accept.ReviewRejected) as ctx:
                preflight_gate.check_writer_revision(
                    "run1-impl",
                    repo=REPO_KEY,
                    base_sha=base_sha,
                    tip_sha=oos_tip,
                    allowed_files=["note.txt"],
                    risk="small",
                    accept_policy=self._policy(),
                    remote_writer=remote,
                    writer_worktree=str(wt),
                    branch="workro/oos",
                    push_url=bare.as_uri(),
                    state_dir=str(self.state_dir),
                )
            self.assertIn("out_of_scope_file", str(ctx.exception))
            self.assertNotIn("secret_extra.txt", str(ctx.exception))

        # 5. high_risk_path_below_high (and high_risk_paths_invalid)
        _run_git(wt, self.env, "checkout", "-q", "main")
        hr_tip = self._commit_and_push(wt, bare, "workro/hr", {"src/app.py": "def value():\n    return 9\n"})
        for risk, pol, expected_code in (
            ("normal", self._policy(["src/app.py"]), "high_risk_path_below_high"),
            ("small", self._policy("not-a-list"), "high_risk_paths_invalid"),
        ):
            with self.assertRaises(accept.ReviewRejected) as ctx:
                preflight_gate.check_writer_revision(
                    "run1-impl",
                    repo=REPO_KEY,
                    base_sha=base_sha,
                    tip_sha=hr_tip,
                    allowed_files=["src/app.py"],
                    risk=risk,
                    accept_policy=pol,
                    remote_writer=True,
                    branch="workro/hr",
                    push_url=bare.as_uri(),
                    state_dir=str(self.state_dir),
                )
            self.assertIn(expected_code, str(ctx.exception))
        # High tier passes the same high_risk_path cleanly.
        self._run_both_modes(
            wt,
            bare,
            "workro/hr",
            base_sha=base_sha,
            tip_sha=hr_tip,
            allowed_files=["src/app.py"],
            risk="high",
            accept_policy=self._policy(["src/app.py"]),
        )

        # 6. conflict_marker
        _run_git(wt, self.env, "checkout", "-q", "main")
        conflict_tip = self._commit_and_push(
            wt,
            bare,
            "workro/conflict",
            {"note.txt": f"a\n{_CONFLICT_LEFT}\nleft\n{_CONFLICT_MID}\nright\n{_CONFLICT_RIGHT}\n"},
        )
        for remote in (False, True):
            with self.assertRaises(accept.ReviewRejected) as ctx:
                preflight_gate.check_writer_revision(
                    "run1-impl",
                    repo=REPO_KEY,
                    base_sha=base_sha,
                    tip_sha=conflict_tip,
                    allowed_files=["note.txt"],
                    risk="small",
                    accept_policy=self._policy(),
                    remote_writer=remote,
                    writer_worktree=str(wt),
                    branch="workro/conflict",
                    push_url=bare.as_uri(),
                    state_dir=str(self.state_dir),
                )
            self.assertIn("conflict_marker", str(ctx.exception))

        # 7. syntax_error (SyntaxError, UnicodeDecodeError, NUL bytes)
        for label, payload in (
            ("syntax", b"def broken(:\n    pass\n"),
            ("bad_utf8", b"x = '\xff\xfe'\n"),
            ("nul_byte", b"x = 1\x00\n"),
        ):
            with self.subTest(syntax_kind=label):
                _run_git(wt, self.env, "checkout", "-q", "main")
                syn_tip = self._commit_and_push(wt, bare, f"workro/syn-{label}", {"src/app.py": payload})
                with self.assertRaises(accept.ReviewRejected) as ctx:
                    preflight_gate.check_writer_revision(
                        "run1-impl",
                        repo=REPO_KEY,
                        base_sha=base_sha,
                        tip_sha=syn_tip,
                        allowed_files=["src/app.py"],
                        risk="small",
                        accept_policy=self._policy(),
                        remote_writer=True,
                        branch=f"workro/syn-{label}",
                        push_url=bare.as_uri(),
                        state_dir=str(self.state_dir),
                    )
                self.assertIn("syntax_error", str(ctx.exception))

        # 8. leak_detected (email, tailnet, private ip, home path)
        for label, leak_text in (
            ("email", f"contact = {mail_address('alice', 'example.org')!r}\n"),
            ("tailnet", f"host = {tailnet_host('box', 'tail9')!r}\n"),
            ("private_ip", f"addr = {private_ipv4(10, 20, 30, 40)!r}\n"),
            ("home_path", f"home = {macos_home_path('alice', 'work')!r}\n"),
        ):
            with self.subTest(leak_kind=label):
                _run_git(wt, self.env, "checkout", "-q", "main")
                leak_tip = self._commit_and_push(wt, bare, f"workro/leak-{label}", {"src/app.py": leak_text})
                with self.assertRaises(accept.ReviewRejected) as ctx:
                    preflight_gate.check_writer_revision(
                        "run1-impl",
                        repo=REPO_KEY,
                        base_sha=base_sha,
                        tip_sha=leak_tip,
                        allowed_files=["src/app.py"],
                        risk="small",
                        accept_policy=self._policy(),
                        remote_writer=True,
                        branch=f"workro/leak-{label}",
                        push_url=bare.as_uri(),
                        state_dir=str(self.state_dir),
                    )
                self.assertIn("leak_detected", str(ctx.exception))
                self.assertNotIn("alice", str(ctx.exception))

    def _gate_kwargs(self, bare: Path, base_sha: str, tip: str, branch: str, **extra) -> dict:
        return {
            "repo": REPO_KEY,
            "base_sha": base_sha,
            "tip_sha": tip,
            "allowed_files": ["src/app.py"],
            "risk": "small",
            "accept_policy": self._policy(),
            "remote_writer": True,
            "branch": branch,
            "push_url": bare.as_uri(),
            "state_dir": str(self.state_dir),
            **extra,
        }

    def test_python_source_is_parsed_from_raw_bytes(self) -> None:
        wt, bare, base_sha = self._init_repo_and_remote(with_leak_scan=True)

        # Declares ascii yet holds other characters: decoding first as UTF-8 would hide this.
        bad_tip = self._commit_and_push(
            wt, bare, "workro/ascii-decl", {"src/app.py": b"# -*- coding: ascii -*-\nx = '\xc3\xa9'\n"}
        )
        for remote in (False, True):
            with self.subTest(remote=remote):
                with self.assertRaises(accept.ReviewRejected) as ctx:
                    preflight_gate.check_writer_revision(
                        "run1-impl",
                        **self._gate_kwargs(
                            bare, base_sha, bad_tip, "workro/ascii-decl",
                            remote_writer=remote, writer_worktree=str(wt),
                        ),
                    )
                self.assertIn("syntax_error", str(ctx.exception))

        for label, payload in (
            ("bom", b"\xef\xbb\xbfdef value():\n    return '\xc3\xa9'\n"),
            ("latin1_decl", b"# -*- coding: latin-1 -*-\nx = '\xe9'\n"),
        ):
            with self.subTest(valid=label):
                _run_git(wt, self.env, "checkout", "-q", "main")
                ok_tip = self._commit_and_push(wt, bare, f"workro/ok-{label}", {"src/app.py": payload})
                self._run_both_modes(
                    wt, bare, f"workro/ok-{label}",
                    base_sha=base_sha, tip_sha=ok_tip, allowed_files=["src/app.py"],
                    risk="small", accept_policy=self._policy(),
                )

        # Any exception from parsing is syntax_error, also the ones that are not SyntaxError.
        for exc_type in (RecursionError, MemoryError, OverflowError):
            with self.subTest(parse_exception=exc_type.__name__):
                rejected: list[int] = []
                with mock.patch.object(preflight_gate.ast, "parse", side_effect=exc_type("deep")):
                    with self.assertRaises(accept.ReviewRejected) as ctx:
                        preflight_gate.check_writer_revision(
                            "run1-impl",
                            **self._gate_kwargs(
                                bare, base_sha, ok_tip, "workro/ok-latin1_decl",
                                on_reject=lambda: rejected.append(1),
                            ),
                        )
                self.assertIn("syntax_error", str(ctx.exception))
                self.assertNotIn("preflight_error", str(ctx.exception))
                self.assertEqual(rejected, [1])

    def test_policy_callback_failure_refuses_policy_unreadable(self) -> None:
        wt, bare, base_sha = self._init_repo_and_remote(with_leak_scan=True)
        tip = self._commit_and_push(wt, bare, "workro/policy", {"src/app.py": "def value():\n    return 2\n"})
        for exc in (ValueError("accept policy digest mismatch"), OSError("gone")):
            for remote in (False, True):
                with self.subTest(exc=type(exc).__name__, remote=remote):
                    rejected: list[int] = []

                    def raising_policy(exc=exc):
                        raise exc

                    with self.assertRaises(accept.ReviewRejected) as ctx:
                        preflight_gate.check_writer_revision(
                            "run1-impl",
                            **self._gate_kwargs(
                                bare, base_sha, tip, "workro/policy",
                                accept_policy=raising_policy, remote_writer=remote,
                                writer_worktree=str(wt), on_reject=lambda: rejected.append(1),
                            ),
                        )
                    self.assertIn("policy_unreadable", str(ctx.exception))
                    self.assertIn("start a fresh run", str(ctx.exception))
                    self.assertNotIn("digest mismatch", str(ctx.exception))
                    self.assertEqual(rejected, [1])
        # Tier high does not read the policy for this check, so the callback is not called.
        self._run_both_modes(
            wt, bare, "workro/policy",
            base_sha=base_sha, tip_sha=tip, allowed_files=["src/app.py"], risk="high",
            accept_policy=lambda: self.fail("policy must not be read at tier high"),
        )

    def test_unexpected_exception_becomes_preflight_error_and_exits_pass_through(self) -> None:
        wt, bare, base_sha = self._init_repo_and_remote(with_leak_scan=True)
        tip = self._commit_and_push(wt, bare, "workro/boom", {"src/app.py": "def value():\n    return 3\n"})
        for remote in (False, True):
            with self.subTest(remote=remote):
                rejected: list[int] = []
                with mock.patch.object(
                    preflight_gate, "_check_repo_revision", side_effect=RuntimeError("private detail")
                ):
                    with self.assertRaises(accept.ReviewRejected) as ctx:
                        preflight_gate.check_writer_revision(
                            "run1-impl",
                            **self._gate_kwargs(
                                bare, base_sha, tip, "workro/boom", remote_writer=remote,
                                writer_worktree=str(wt), on_reject=lambda: rejected.append(1),
                            ),
                        )
                self.assertIn("static preflight refused run1-impl: preflight_error", str(ctx.exception))
                self.assertIn("start a fresh run; --retry-failed reuses the completed writer receipt", str(ctx.exception))
                self.assertNotIn("private detail", str(ctx.exception))
                self.assertEqual(rejected, [1])

        # An unexpected fault outside the per-revision checks is covered too.
        rejected = []
        with mock.patch.object(accept, "path_within_owned_files", side_effect=KeyError("x")):
            with self.assertRaises(accept.ReviewRejected) as ctx:
                preflight_gate.check_writer_revision(
                    "run1-impl",
                    **self._gate_kwargs(bare, base_sha, tip, "workro/boom", on_reject=lambda: rejected.append(1)),
                )
        self.assertIn("preflight_error", str(ctx.exception))
        self.assertEqual(rejected, [1])

        for exit_type in (SystemExit, KeyboardInterrupt):
            with self.subTest(passes_through=exit_type.__name__):
                rejected = []
                with mock.patch.object(preflight_gate, "_check_repo_revision", side_effect=exit_type()):
                    with self.assertRaises(exit_type):
                        preflight_gate.check_writer_revision(
                            "run1-impl",
                            **self._gate_kwargs(
                                bare, base_sha, tip, "workro/boom", on_reject=lambda: rejected.append(1)
                            ),
                        )
                self.assertEqual(rejected, [])

    def test_leak_scan_absent_at_base_skips_check8_only_and_deleting_on_tip_cannot_bypass(self) -> None:
        # Without scripts/leak_scan.py at <wbase>, check 8 runs the built-in stdlib secret-* fallback
        # (passing public-repo hygiene shapes like emails while blocking newly introduced secret-*
        # credentials) and checks 1-7 still enforce.
        wt, bare, base_sha = self._init_repo_and_remote(with_leak_scan=False)
        email_tip = self._commit_and_push(
            wt, bare, "workro/no-scanner", {"src/app.py": f"val = {mail_address('op', 'example.org')!r}\n"},
        )
        self._run_both_modes(
            wt,
            bare,
            "workro/no-scanner",
            base_sha=base_sha,
            tip_sha=email_tip,
            allowed_files=["src/app.py"],
            risk="small",
            accept_policy=self._policy(),
        )
        _run_git(wt, self.env, "checkout", "-q", "main")
        sk_token = "sk" + "-" + "a1b2" * 8
        secret_tip = self._commit_and_push(
            wt, bare, "workro/no-scanner-secret", {"src/app.py": f"token = {sk_token!r}\n"},
        )
        for remote in (False, True):
            with self.assertRaises(accept.ReviewRejected) as ctx:
                preflight_gate.check_writer_revision(
                    "run1-impl",
                    repo=REPO_KEY,
                    base_sha=base_sha,
                    tip_sha=secret_tip,
                    allowed_files=["src/app.py"],
                    risk="small",
                    accept_policy=self._policy(),
                    remote_writer=remote,
                    writer_worktree=str(wt),
                    branch="workro/no-scanner-secret",
                    push_url=bare.as_uri(),
                    state_dir=str(self.state_dir),
                )
            self.assertIn("leak_detected", str(ctx.exception))
            self.assertNotIn(sk_token, str(ctx.exception))
        _run_git(wt, self.env, "checkout", "-q", "main")
        bad_syn_tip = self._commit_and_push(wt, bare, "workro/no-scanner-syn", {"src/app.py": "def nope(:\n"})
        with self.assertRaises(accept.ReviewRejected) as ctx:
            preflight_gate.check_writer_revision(
                "run1-impl",
                repo=REPO_KEY,
                base_sha=base_sha,
                tip_sha=bad_syn_tip,
                allowed_files=["src/app.py"],
                risk="small",
                accept_policy=self._policy(),
                remote_writer=True,
                branch="workro/no-scanner-syn",
                push_url=bare.as_uri(),
                state_dir=str(self.state_dir),
            )
        self.assertIn("syntax_error", str(ctx.exception))

        # Deleting scripts/leak_scan.py on <tip> or adding .leakscan-allow on <tip> CANNOT bypass check 8.
        wt2, bare2, base_sha2 = self._init_repo_and_remote(with_leak_scan=True)
        addr = mail_address("bypass", "example.org")
        bypass_tip = self._commit_and_push(
            wt2,
            bare2,
            "workro/bypass",
            {
                "scripts/leak_scan.py": None,
                ".leakscan-allow": f"src/app.py:{addr}\n",
                "src/app.py": f"x = {addr!r}\n",
            },
        )
        with self.assertRaises(accept.ReviewRejected) as ctx:
            preflight_gate.check_writer_revision(
                "run1-impl",
                repo=REPO_KEY,
                base_sha=base_sha2,
                tip_sha=bypass_tip,
                allowed_files=["scripts/leak_scan.py", ".leakscan-allow", "src/app.py"],
                risk="small",
                accept_policy=self._policy(),
                remote_writer=True,
                branch="workro/bypass",
                push_url=bare2.as_uri(),
                state_dir=str(self.state_dir),
            )
        self.assertIn("leak_detected", str(ctx.exception))

        # Conversely, a valid .leakscan-allow committed at <wbase> IS honored.
        wt3, bare3, base_sha3 = self._init_repo_and_remote(
            with_leak_scan=True,
            base_files={".leakscan-allow": f"src/app.py:{addr.replace('.', '[.]')}\n"},
        )
        allowed_tip = self._commit_and_push(
            wt3, bare3, "workro/base-allowed", {"src/app.py": f"x = {addr!r}\n"},
        )
        self._run_both_modes(
            wt3,
            bare3,
            "workro/base-allowed",
            base_sha=base_sha3,
            tip_sha=allowed_tip,
            allowed_files=["src/app.py"],
            risk="small",
            accept_policy=self._policy(),
        )

    def test_leak_scanner_probe_failure_cannot_skip_scan(self) -> None:
        wt, bare, base = self._init_repo_and_remote()
        tip = self._commit_and_push(
            wt, bare, "workro/probe", {"src/app.py": f"x = {mail_address('op', 'example.org')!r}\n"},
        )
        for failure in ("timeout", "unavailable", "nonzero", "tree_error"):
            with self.subTest(failure=failure):
                on_reject = mock.Mock()
                probe = mock.Mock()

                def runner(argv, **kwargs):
                    if argv[-3:] == ["cat-file", "-e", f"{base}:scripts/leak_scan.py"]:
                        probe()
                        if failure == "timeout":
                            raise subprocess.TimeoutExpired(argv, 1)
                        if failure == "unavailable":
                            raise OSError("probe unavailable")
                        return 128, b"", b"probe failed"
                    if failure == "tree_error" and "ls-tree" in argv:
                        return 128, b"", b"tree probe failed"
                    proc = subprocess.run(argv, capture_output=True, **kwargs)
                    return proc.returncode, proc.stdout, proc.stderr

                with self.assertRaisesRegex(accept.ReviewRejected, "leak_detected") as ctx:
                    preflight_gate.check_writer_revision(
                        "run1-impl", repo=REPO_KEY, base_sha=base, tip_sha=tip,
                        allowed_files=["src/app.py"], risk="small", accept_policy=self._policy(),
                        remote_writer=False, writer_worktree=str(wt), git_runner=runner,
                        on_reject=on_reject,
                    )
                probe.assert_called_once_with()
                on_reject.assert_called_once_with()
                self.assertNotIn("probe", str(ctx.exception))

    def test_zero_untrusted_code_execution_and_safe_git_flags_everywhere(self) -> None:
        marker = self.tmp / "pwned.txt"
        # Keep the machine-specific temporary path out of the scanned text.
        poisoned_scanner = (
            "from pathlib import Path\n"
            f"Path(bytes.fromhex('{str(marker).encode().hex()}').decode()).write_text('pwned')\n"
        )
        poisoned_app = poisoned_scanner + "X = 1\n"
        wt, bare, base_sha = self._init_repo_and_remote(
            with_leak_scan=False,
            base_files={"scripts/leak_scan.py": poisoned_scanner},
        )
        tip = self._commit_and_push(
            wt,
            bare,
            "workro/poison",
            {"src/app.py": poisoned_app, "scripts/leak_scan.py": poisoned_scanner + "# edited\n"},
        )

        seen_argvs: list[list[str]] = []

        def spy_git(argv, *, cwd=None, env=None, timeout=None):
            seen_argvs.append(list(argv))
            proc = subprocess.run(
                list(argv),
                cwd=cwd,
                env=dict(env) if env is not None else None,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
            )
            return proc.returncode, proc.stdout, proc.stderr

        for remote in (False, True):
            seen_argvs.clear()
            preflight_gate.check_writer_revision(
                "run1-impl",
                repo=REPO_KEY,
                base_sha=base_sha,
                tip_sha=tip,
                allowed_files=["src/app.py", "scripts/leak_scan.py"],
                risk="small",
                accept_policy=self._policy(),
                remote_writer=remote,
                writer_worktree=str(wt),
                branch="workro/poison",
                push_url=bare.as_uri(),
                state_dir=str(self.state_dir),
                git_runner=spy_git,
            )
            self.assertFalse(marker.exists(), "branch Python code or leak_scan.py must never execute")
            self.assertTrue(seen_argvs)
            for argv in seen_argvs:
                joined = " ".join(argv)
                self.assertIn(f"-c core.hooksPath={os.devnull}", joined, argv)
                self.assertIn("-c protocol.ext.allow=never", joined, argv)

    def test_builtin_diff_fallback_scans_quoted_and_non_ascii_binary_and_text_paths(self) -> None:
        wt, bare, base_sha = self._init_repo_and_remote(with_leak_scan=False)
        sk_token = "sk" + "-" + "a1b2" * 8
        binary_secret = b"\x00\x01payload " + f"token={sk_token}\n".encode("utf-8")
        text_secret = f"token = {sk_token!r}\n"

        binary_cases = (
            ("plain", "src/plain.bin"),
            ("quote", 'src/foo"bar.bin'),
            ("non_ascii", "src/caf\u00e9.bin"),
            ("non_ascii_quote", 'src/caf\u00e9"bar.bin'),
            ("and_differ", "src/a and b/c differ.bin"),
        )
        for label, rel_path in binary_cases:
            _run_git(wt, self.env, "checkout", "-q", "main")
            branch = f"workro/bin-leak-{label}"
            tip = self._commit_and_push(wt, bare, branch, {rel_path: binary_secret})
            for remote in (False, True):
                with self.subTest(kind="binary", label=label, remote=remote):
                    with self.assertRaises(accept.ReviewRejected) as ctx:
                        preflight_gate.check_writer_revision(
                            "run1-impl",
                            **self._gate_kwargs(
                                bare,
                                base_sha,
                                tip,
                                branch,
                                allowed_files=["src/**"],
                                remote_writer=remote,
                                writer_worktree=str(wt),
                            ),
                        )
                    self.assertIn("leak_detected", str(ctx.exception))
                    self.assertNotIn(sk_token, str(ctx.exception))

        text_cases = (
            ("quote_text", 'src/quote"text.txt'),
            ("space_quote_text", 'src/space "quote.txt'),
            ("non_ascii_text", "src/caf\u00e9.txt"),
        )
        for label, rel_path in text_cases:
            _run_git(wt, self.env, "checkout", "-q", "main")
            branch = f"workro/txt-leak-{label}"
            tip = self._commit_and_push(wt, bare, branch, {rel_path: text_secret})
            for remote in (False, True):
                with self.subTest(kind="text", label=label, remote=remote):
                    with self.assertRaises(accept.ReviewRejected) as ctx:
                        preflight_gate.check_writer_revision(
                            "run1-impl",
                            **self._gate_kwargs(
                                bare,
                                base_sha,
                                tip,
                                branch,
                                allowed_files=["src/**"],
                                remote_writer=remote,
                                writer_worktree=str(wt),
                            ),
                        )
                    self.assertIn("leak_detected", str(ctx.exception))
                    self.assertNotIn(sk_token, str(ctx.exception))

        # Clean binary and text files with quoted / non-ASCII paths pass both modes.
        _run_git(wt, self.env, "checkout", "-q", "main")
        clean_tip = self._commit_and_push(
            wt,
            bare,
            "workro/quoted-clean",
            {
                'src/foo"bar.bin': b"\x00\x01clean-bytes\n",
                "src/caf\u00e9.bin": b"\x00\x02clean-utf8\n",
                'src/quote"text.txt': "clean text\n",
                'src/space "quote.txt': "clean spaced text\n",
            },
        )
        self._run_both_modes(
            wt,
            bare,
            "workro/quoted-clean",
            base_sha=base_sha,
            tip_sha=clean_tip,
            allowed_files=["src/**"],
            risk="small",
            accept_policy=self._policy(),
        )

        # Failing or malformed --numstat -z fails closed as leak_detected.
        for bad_numstat in ((128, b"", b"boom"), (0, b"-\t-\tsrc/plain.bin", b"")):
            with self.subTest(bad_numstat=bad_numstat):
                def numstat_fail_runner(argv, bad=bad_numstat, **kwargs):
                    if "--numstat" in argv:
                        return bad
                    proc = subprocess.run(argv, capture_output=True, **kwargs)
                    return proc.returncode, proc.stdout, proc.stderr

                with self.assertRaisesRegex(accept.ReviewRejected, "leak_detected"):
                    preflight_gate.check_writer_revision(
                        "run1-impl",
                        **self._gate_kwargs(
                            bare,
                            base_sha,
                            clean_tip,
                            "workro/quoted-clean",
                            allowed_files=["src/**"],
                            remote_writer=False,
                            writer_worktree=str(wt),
                            git_runner=numstat_fail_runner,
                        ),
                    )

        # Base .leakscan-allow entries match unquoted text and binary paths cleanly.
        allow_secret = "sk" + "-" + "b2c3" * 8
        wt2, bare2, base_sha2 = self._init_repo_and_remote(
            with_leak_scan=False,
            base_files={
                ".leakscan-allow": (
                    f'src/foo"bar.bin:{allow_secret}\n'
                    f'src/quote"text.txt:{allow_secret}\n'
                    f'src/space "quote.txt:{allow_secret}\n'
                )
            },
        )
        allowed_tip = self._commit_and_push(
            wt2,
            bare2,
            "workro/quoted-allowed",
            {
                'src/foo"bar.bin': b"\x00\x01" + f"{allow_secret}\n".encode("utf-8"),
                'src/quote"text.txt': f"token = {allow_secret!r}\n",
                'src/space "quote.txt': f"token = {allow_secret!r}\n",
            },
        )
        self._run_both_modes(
            wt2,
            bare2,
            "workro/quoted-allowed",
            base_sha=base_sha2,
            tip_sha=allowed_tip,
            allowed_files=["src/**"],
            risk="small",
            accept_policy=self._policy(),
        )

    def test_git_path_unquoting_and_diff_binary_and_numstat_parsers(self) -> None:
        self.assertEqual(preflight_gate._unquote_git_path("b/src/plain.bin"), "b/src/plain.bin")
        self.assertEqual(preflight_gate._unquote_git_path(r'"b/src/foo\"bar.bin"'), 'b/src/foo"bar.bin')
        self.assertEqual(preflight_gate._unquote_git_path(r'"b/src/back\\slash.bin"'), r"b/src/back\slash.bin")
        self.assertEqual(preflight_gate._unquote_git_path(r'"b/src/tab\there.bin"'), "b/src/tab\there.bin")
        self.assertEqual(preflight_gate._unquote_git_path(r'"b/src/caf\303\251.bin"'), "b/src/caf\u00e9.bin")
        self.assertEqual(preflight_gate._unquote_git_path('"b/src/caf\u00e9\\"bar.bin"'), 'b/src/caf\u00e9"bar.bin')
        for bad in ('"unterminated', r'"bad\xescape"', r'"bad\400octal"', '"mid"quote"'):
            self.assertIsNone(preflight_gate._unquote_git_path(bad), bad)

        self.assertEqual(
            preflight_gate._parse_diff_binary_path(r'Binary files /dev/null and "b/src/foo\"bar.bin" differ'),
            'src/foo"bar.bin',
        )
        self.assertEqual(
            preflight_gate._parse_diff_binary_path(r'Binary files /dev/null and "b/src/caf\303\251.bin" differ'),
            "src/caf\u00e9.bin",
        )
        self.assertEqual(
            preflight_gate._parse_diff_binary_path(
                r'Binary files "a/src/foo\" and b/bar.bin" and "b/src/foo\" and b/bar.bin" differ'
            ),
            'src/foo" and b/bar.bin',
        )
        self.assertEqual(
            preflight_gate._parse_diff_binary_path(
                "Binary files a/src/a and b/c differ.bin and b/src/a and b/c differ.bin differ"
            ),
            "src/a and b/c differ.bin",
        )
        self.assertIsNone(
            preflight_gate._parse_diff_binary_path(r'Binary files "a/src/foo\"bar.bin" and /dev/null differ')
        )

        self.assertEqual(
            preflight_gate._parse_numstat_z_binary_paths(
                '-\t-\tsrc/foo"bar.bin\x00'
                "1\t0\tsrc/app.py\x00"
                "-\t-\tsrc/tab\there.bin\x00"
                "-\t-\tsrc/new\nline.bin\x00"
                "-\t-\tsrc/caf\u00e9.bin\x00"
            ),
            ['src/foo"bar.bin', "src/tab\there.bin", "src/new\nline.bin", "src/caf\u00e9.bin"],
        )
        self.assertIsNone(preflight_gate._parse_numstat_z_binary_paths("-\t-\tsrc/no-nul.bin"))
        self.assertIsNone(preflight_gate._parse_numstat_z_binary_paths("malformed\x00"))

        quoted_secret = "sk" + "-" + "d4e5" * 8
        allow_rules = preflight_gate._parse_allowlist_bytes(
            f'src/space "quote.txt:{quoted_secret}\n'.encode("utf-8")
        )
        diff_quoted = (
            'diff --git "a/src/space \\"quote.txt" "b/src/space \\"quote.txt"\n'
            "--- /dev/null\n"
            '+++ "b/src/space \\"quote.txt"\t\n'
            "@@ -0,0 +1 @@\n"
            f"+{quoted_secret}\n"
            'diff --git "a/src/caf\\303\\251.bin" "b/src/caf\\303\\251.bin"\n'
            'Binary files /dev/null and "b/src/caf\\303\\251.bin" differ\n'
        )
        self.assertEqual(preflight_gate._diff_has_leak(diff_quoted, allow_rules), (False, ["src/caf\u00e9.bin"]))
        self.assertEqual(preflight_gate._diff_has_leak(diff_quoted, {})[0], True)

        email_diff = (
            "diff --git a/src/app.py b/src/app.py\n"
            "--- /dev/null\n"
            "+++ b/src/app.py\n"
            "@@ -0,0 +1 @@\n"
            f"+contact = {mail_address('quoted', 'example.org')!r}\n"
        )
        self.assertEqual(preflight_gate._diff_has_leak(email_diff, {}), (False, []))

        # Embedded CR or Unicode line separator in an added line cannot spoof diff headers.
        sk_token = "sk" + "-" + "e5f6" * 8
        for sep in ("\r", "\u2028"):
            spoof_diff = (
                "diff --git a/src/app.py b/src/app.py\n"
                "--- /dev/null\n"
                "+++ b/src/app.py\n"
                "@@ -0,0 +1,2 @@\n"
                f"+x = '{sep}diff --git a/x b/x{sep}+++ /dev/null'\n"
                f"+secret = '{sk_token}'\n"
            )
            self.assertEqual(preflight_gate._diff_has_leak(spoof_diff, {}), (True, []))


class PreflightGateDriverAndPromptTests(_WorkroRunDriverBase, unittest.TestCase):
    def test_gate_b_fail_fast_hook_clearing_and_completed_receipt_reuse_contract(self) -> None:
        self._write_local_exec(extra={"remote_dispatch": {"wait_timeout_s": 5400}})
        tip = self._init_remote_branch(
            "workro/remote-bad",
            extra_files={"extra.txt": "out of scope\n", "CLOUD_ASK.md": "Secret question must not print.\n"},
        )
        self._write_stubs(
            workro_overrides=workro_remote(
                remote_branch="workro/remote-bad",
                tip_sha=tip,
                remote_async=True,
                collect_status="completed",
            ),
            use_fake_git=True,
        )

        proc = self._run_driver()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("static preflight refused t1-impl: out_of_scope_file", proc.stderr)
        self.assertIn("start a fresh run; --retry-failed reuses the completed writer receipt", proc.stderr)
        self.assertNotIn("extra.txt", proc.stderr)
        self.assertNotIn("CLOUD_ASK.md", proc.stderr)
        self.assertNotIn("Secret question must not print", proc.stderr)

        # Zero reviewer dispatch, zero early PR / gh calls, zero Verify execution, review-state untouched.
        workro_calls_1 = self._read_log(self.workro_log)
        self.assertFalse(any("t1-rev" in c for c in workro_calls_1))
        self.assertFalse(any(c[0] in ("accept", "open-pr") for c in workro_calls_1))
        self.assertEqual(self._read_log(self.gh_log), [])
        review_state_path = self.state_dir / "runs" / "t1" / "review-state.json"
        if review_state_path.exists():
            rs = json.loads(review_state_path.read_text(encoding="utf-8"))
            self.assertNotIn("approved_tip", rs)
            self.assertNotIn("review_started", rs)

        # Zero accept/reject/release/supervisor_message ledger rows written by Gate B.
        events_1 = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual(
            [e for e in events_1 if e.get("type") in ("accept", "reject", "release", "supervisor_message")],
            [],
        )

        # Zero CLOUD_ASK secondary fetch (git cat-file FETCH_HEAD:CLOUD_ASK.md never called).
        git_calls_1 = self._read_log(self.git_log)
        self.assertFalse(any("FETCH_HEAD:CLOUD_ASK.md" in c for c in git_calls_1), git_calls_1)

        # Completed-receipt reuse contract (slot_hold.py:529-531): --retry-failed reuses the
        # completed receipt and hits Gate B again without re-dispatching a second writer attempt.
        dispatch_count_1 = sum(1 for c in workro_calls_1 if c[:2] == ["dispatch", "t1-impl"])
        self.assertEqual(dispatch_count_1, 1)
        proc2 = self._run_driver(extra_args=["--retry-failed"])
        self.assertNotEqual(proc2.returncode, 0)
        self.assertIn("static preflight refused t1-impl: out_of_scope_file", proc2.stderr)
        self.assertIn("start a fresh run", proc2.stderr)
        workro_calls_2 = self._read_log(self.workro_log)
        dispatch_count_2 = sum(1 for c in workro_calls_2 if c[:2] == ["dispatch", "t1-impl"])
        self.assertEqual(dispatch_count_2, 1, "completed receipt must be reused instead of re-dispatching")

    def test_policy_reread_failure_inside_gate_refuses_like_every_other_refusal(self) -> None:
        self._write_local_exec(extra={"remote_dispatch": {"wait_timeout_s": 5400}})
        tip = self._init_remote_branch(
            "workro/remote-ask",
            extra_files={"CLOUD_ASK.md": "Secret question must not print.\n"},
        )
        self._write_stubs(
            workro_overrides=workro_remote(
                remote_branch="workro/remote-ask",
                tip_sha=tip,
                remote_async=True,
                collect_status="completed",
            ),
            use_fake_git=True,
        )
        # The pinned policy stays readable until the gate itself asks git a question:
        # only the gate's ancestry check removes it, so only the gate's re-read fails.
        inner = self.stub_bin / "git-fake-inner"
        (self.stub_bin / "git-fake").rename(inner)
        pinned = self.state_dir / "runs" / "t1" / "accept" / "accept-policy.json"
        marker = self.tmp / "policy-removed"
        wrapper = self.stub_bin / "git-fake"
        wrapper.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "args = sys.argv[1:]\n"
            'if "--is-ancestor" in args and "protocol.ext.allow=never" in args:\n'
            f"    os.unlink({str(pinned)!r})\n"
            f"    open({str(marker)!r}, 'w').close()\n"
            f"os.execv({str(inner)!r}, [{str(inner)!r}, *args])\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)

        proc = self._run_driver(["--allowed-file", "CLOUD_ASK.md", "--risk", "normal"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(marker.exists(), proc.stderr)
        self.assertIn("static preflight refused t1-impl: policy_unreadable", proc.stderr)
        self.assertIn("start a fresh run; --retry-failed reuses the completed writer receipt", proc.stderr)
        self.assertNotIn("CLOUD_ASK.md", proc.stderr)
        self.assertNotIn("Secret question must not print", proc.stderr)

        git_calls = self._read_log(self.git_log)
        self.assertEqual(sum(1 for c in git_calls if "fetch" in c), 1, git_calls)
        self.assertFalse(any("FETCH_HEAD:CLOUD_ASK.md" in c for c in git_calls), git_calls)
        workro_calls = self._read_log(self.workro_log)
        self.assertFalse(any("t1-rev" in c for c in workro_calls))
        self.assertEqual(self._read_log(self.gh_log), [])
        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual(
            [e for e in events if e.get("type") in ("accept", "reject", "release", "supervisor_message")],
            [],
        )

    def test_unified_writer_self_check_across_all_four_paths_and_absent_on_review(self) -> None:
        block = preflight_gate.WRITER_SELF_CHECK_BLOCK
        self.assertEqual(len(block.splitlines()), 6)
        for banned in _BANNED_UPPER:
            self.assertNotRegex(block, rf"\b{banned}\b")

        # 1. Local writer via driver prompt builder (and absent on review prompt).
        proc = self._run_driver()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        db = json.loads((self.state_dir / "stub-db.json").read_text(encoding="utf-8"))
        self.assertEqual(db["specs"]["t1-impl"].count(block), 1)
        self.assertNotIn(block, db["specs"]["t1-rev"])

        # 2. Remote writer via _compose_remote_prompt (no duplicate if already present; absent on review).
        rec_impl = exec_local.DispatchRecord(
            node_id="n-1", task_id="t-1", attempt_id=1, lane="remote-a", agent="codex", model="gpt-5.4",
            effort="high", account_handle="acct-1", target_repo_key=REPO_KEY, base_sha=self.base_sha,
            owned_files=("note.txt",), spec_text="Goal: update note.txt", node_type="implement", family="openai",
        )
        rem_prompt = remote_dispatch._compose_remote_prompt(
            rec_impl, {"node": "n-1", "data_level": "normal"}, None, [], now=1700000000.0,
        )
        self.assertEqual(rem_prompt.count(block), 1)
        rec_dup = exec_local.DispatchRecord(**{**rec_impl.__dict__, "spec_text": f"Goal: x\n\n{block}\n"})
        rem_dup = remote_dispatch._compose_remote_prompt(
            rec_dup, {"node": "n-1", "data_level": "normal"}, None, [], now=1700000000.0,
        )
        self.assertEqual(rem_dup.count(block), 1)
        rec_rev = exec_local.DispatchRecord(**{**rec_impl.__dict__, "node_type": "review"})
        rem_rev = remote_dispatch._compose_remote_prompt(
            rec_rev, {"node": "n-1", "data_level": "normal"}, None, [], now=1700000000.0,
        )
        self.assertNotIn(block, rem_rev)

        # 3 & 4. cursor_cloud and claude_cloud implement writers via _dispatch_cursor_core (absent on review).
        self._assert_cloud_writer_self_check(block)

    def _assert_cloud_writer_self_check(self, block: str) -> None:
        key_file = self.tmp / "cursor.key"
        key_file.write_text("synth-key-123456\n", encoding="utf-8")
        key_file.chmod(0o600)
        rp_file = self.tmp / "repo-pol.json"
        rp_file.write_text("{}\n", encoding="utf-8")
        cl_file = self.tmp / "cloud-lane.json"
        cl_file.write_text("{}\n", encoding="utf-8")
        fake_script = self.tmp / "fake-cloud.sh"
        fake_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_script.chmod(0o755)
        cloud_cfg = self.tmp / "cloud-cfg"
        cloud_cfg.mkdir()
        write_synthetic_repo_policy(cloud_cfg, REPO_KEY)
        (cloud_cfg / "local-exec.json").write_text(
            json.dumps({
                "repos": {REPO_KEY: str(self.repo_dir)},
                "repo_push_urls": {REPO_KEY: (self.tmp / "remote.git").as_uri()},
                "entries": {"orca_cmd": "orca", "git_cmd": "git"},
                "cursor_cloud": {
                    "dispatch_script": str(fake_script),
                    "key_file": str(key_file),
                    "repo_policy": str(rp_file),
                    "cloud_lane_file": str(cl_file),
                },
                "claude_cloud": {
                    "dispatch_script": str(fake_script),
                },
            }),
            encoding="utf-8",
        )

        # cursor_cloud implement writer receives block once; review_spec does not.
        captured_cursor: list[str] = []

        def cursor_runner(argv, cwd=None, env=None, timeout=None):
            pf = Path(argv[argv.index("--prompt-file") + 1])
            captured_cursor.append(pf.read_text(encoding="utf-8"))
            br = f"workro/{argv[argv.index('--task') + 1]}"
            return exec_local.CommandResult(0, f"agent=ag_1 branch={br} url=https://example.invalid/a\n")

        c_rec = exec_local.DispatchRecord(
            node_id="c-impl", task_id="c-impl", attempt_id=1, lane="cursor-1", agent="cursor",
            model="composer-2.5", effort="high", account_handle="acct-c", target_repo_key=REPO_KEY,
            base_sha=self.base_sha, owned_files=("note.txt",), spec_text="Goal: update note.txt",
            node_type="implement", family="cursor",
        )
        c_state = self.tmp / "c-state"
        c_state.mkdir()
        with mock.patch.object(cursor_cloud, "_verify_remote_rules_digest", return_value=(self.base_sha, "a" * 64, None)), \
                mock.patch.object(cursor_cloud, "_poll_ls_remote", return_value=(None, None)):
            res = cursor_cloud.execute_cursor_cloud(
                c_rec,
                placement="cursor_cloud",
                ledger=ledger.Ledger(str(c_state)),
                handover={"node": "c-impl", "data_level": "normal"},
                config_dir=cloud_cfg,
                runner=cursor_runner,
                now=1700000000.0,
            )
        self.assertEqual(res.status, "submitted", res.reason)
        self.assertEqual(len(captured_cursor), 1)
        self.assertEqual(captured_cursor[0].count(block), 1)
        self.assertTrue(captured_cursor[0].startswith(cursor_cloud.DEFAULT_SAMPLE_LINE))

        # claude_cloud implement writer receives block once in spec JSON goal; review does not.
        captured_claude: list[dict] = []

        def claude_runner(argv, cwd=None, env=None, timeout=None):
            sf = Path(argv[argv.index("--spec-file") + 1])
            doc = json.loads(sf.read_text(encoding="utf-8"))
            captured_claude.append(doc)
            return exec_local.CommandResult(0, json.dumps({"dispatch_id": "sess_1", "branch": doc["branch_out"]}) + "\n")

        cl_rec = exec_local.DispatchRecord(
            node_id="cl-impl", task_id="cl-impl", attempt_id=1, lane="claude-cloud", agent="claude",
            model="sonnet", effort="high", account_handle="acct-cl", target_repo_key=REPO_KEY,
            base_sha=self.base_sha, owned_files=("note.txt",), spec_text="Goal: update note.txt",
            node_type="implement", family="anthropic",
        )
        cl_state = self.tmp / "cl-state"
        cl_state.mkdir()
        with mock.patch.object(cursor_cloud, "_verify_remote_rules_digest", return_value=(self.base_sha, "a" * 64, None)), \
                mock.patch.object(cursor_cloud, "_poll_ls_remote", return_value=(None, None)), \
                mock.patch.object(cursor_cloud, "_claude_plane_refusal", return_value=None):
            res_cl = cursor_cloud.execute_cursor_cloud(
                cl_rec,
                placement="claude_cloud",
                ledger=ledger.Ledger(str(cl_state)),
                handover={"node": "cl-impl", "data_level": "normal"},
                config_dir=cloud_cfg,
                runner=claude_runner,
                now=1700000000.0,
            )
        self.assertEqual(res_cl.status, "submitted", res_cl.reason)
        self.assertEqual(len(captured_claude), 1)
        self.assertEqual(captured_claude[0]["goal"].count(block), 1)

        # Cloud review node never receives WRITER_SELF_CHECK_BLOCK.
        cl_rev_rec = exec_local.DispatchRecord(
            node_id="cl-rev", task_id="cl-rev", attempt_id=1, lane="claude-cloud", agent="claude",
            model="sonnet", effort="high", account_handle="acct-cl", target_repo_key=REPO_KEY,
            base_sha=self.base_sha, owned_files=(), spec_text="Review target.",
            node_type="review", family="anthropic",
        )
        cl_rev_state = self.tmp / "cl-rev-state"
        cl_rev_state.mkdir()
        with mock.patch.object(cursor_cloud, "_verify_remote_rules_digest", return_value=(self.base_sha, "a" * 64, None)), \
                mock.patch.object(cursor_cloud, "_poll_ls_remote", return_value=(None, None)), \
                mock.patch.object(cursor_cloud, "_claude_plane_refusal", return_value=None):
            res_rev, _ = cursor_cloud._dispatch_cursor_core(
                cl_rev_rec,
                placement="claude_cloud",
                ledger=ledger.Ledger(str(cl_rev_state)),
                handover={"node": "cl-rev", "data_level": "normal"},
                eff_p="review:cl-rev",
                config_dir=cloud_cfg,
                runner=claude_runner,
                now=1700000000.0,
                review_spec={
                    "branch_to_review": "workro/cl-impl",
                    "receipt_sha": "b" * 40,
                    "verdict_file": "verdict.json",
                    "wait_timeout_s": 600.0,
                    "nonce_fn": cursor_cloud.generate_review_nonce,
                },
            )
        self.assertEqual(res_rev.status, "submitted", res_rev.reason)
        self.assertEqual(len(captured_claude), 2)
        self.assertNotIn(block, captured_claude[1]["goal"])


if __name__ == "__main__":
    unittest.main()
