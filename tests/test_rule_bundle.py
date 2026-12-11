"""Tests for binding receipts to the native repository instructions."""

import hashlib
import hmac
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from workro.rule_bundle import (
    MAX_RULE_BYTES,
    REMOTE_WORKTREE_STALE_REASON,
    RULES_MISMATCH_REASON,
    RULES_UNREADABLE_REASON,
    is_hex40_sha,
    remote_worktree_rules_shell_check,
    rules_digest,
    verify_checkout_rules,
    verify_rules_digest,
)


class RuleBundleTests(unittest.TestCase):
    def setUp(self):
        workdir = tempfile.TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.root = Path(workdir.name).resolve() / "repo"
        self.root.mkdir()
        self.rules = self.root / "AGENTS.md"
        self.data = b"# Writer rules\r\nKeep the caf\xc3\xa9 open.  \r\n\r\n"
        self.rules.write_bytes(self.data)
        self.digest = hashlib.sha256(self.data).hexdigest()

    def test_digest_binds_exact_native_rule_bytes(self):
        self.assertEqual(rules_digest(self.root), self.digest)
        self.assertTrue(verify_rules_digest(self.root, self.digest))
        self.rules.write_bytes(self.data.replace(b"\r\n", b"\n"))
        self.assertFalse(verify_rules_digest(self.root, self.digest))

    def test_verify_checks_canonical_digest_before_comparing(self):
        with patch("workro.rule_bundle.hmac.compare_digest", wraps=hmac.compare_digest) as compare:
            for invalid in (None, self.digest.encode("ascii"), self.digest.upper(),
                            "a" * 63, "a" * 65, "g" * 64, "é" * 64, "\ud800" * 64):
                with self.subTest(digest=invalid):
                    self.assertFalse(verify_rules_digest(self.root, invalid))
            compare.assert_not_called()
            self.assertTrue(verify_rules_digest(self.root, self.digest))
            compare.assert_called_once_with(self.digest, self.digest)

    def test_missing_agents_file_fails_closed(self):
        self.rules.unlink()
        with self.assertRaises(ValueError):
            rules_digest(self.root)
        self.assertFalse(verify_rules_digest(self.root, self.digest))

    def test_rejects_empty_relative_and_invalid_repository_roots(self):
        for root in ("", ".", "relative", None, os.fsencode(self.root)):
            with self.subTest(root=root), patch("workro.rule_bundle.os.path.realpath") as realpath:
                with self.assertRaises(ValueError):
                    rules_digest(root)
                realpath.assert_not_called()

    def test_rejects_symlinked_repository_root_and_parent(self):
        with tempfile.TemporaryDirectory() as workdir:
            alias = Path(workdir).resolve() / "alias"
            for target, root in ((self.root, alias), (self.root.parent, alias / self.root.name)):
                with self.subTest(root=root):
                    alias.symlink_to(target, target_is_directory=True)
                    with self.assertRaisesRegex(ValueError, "canonical path"):
                        rules_digest(root)
                    alias.unlink()

    def test_rejects_repository_parent_swapped_for_symlink_after_realpath(self):
        parent = self.root.parent / "parent"
        parent.mkdir()
        repo = parent / self.root.name
        self.root.rename(repo)
        moved = parent.with_name("parent-sibling")
        realpath = os.path.realpath

        def swap_parent(path):
            resolved = realpath(path)
            parent.rename(moved)
            parent.symlink_to(moved, target_is_directory=True)
            return resolved

        with patch("workro.rule_bundle.os.path.realpath", side_effect=swap_parent):
            with self.assertRaises(ValueError):
                rules_digest(repo)

    def test_opens_each_directory_relative_to_its_parent_with_directory_flag(self):
        with patch("workro.accept.os.open", wraps=os.open) as open_path:
            self.assertEqual(rules_digest(self.root), self.digest)
        directory_calls = open_path.call_args_list[:-1]
        self.assertEqual([call.args[0] for call in directory_calls], list(self.root.parts))
        for call in directory_calls:
            self.assertTrue(call.args[1] & os.O_DIRECTORY)
        for call in directory_calls[1:]:
            self.assertIsInstance(call.kwargs["dir_fd"], int)

    def test_rejects_symlinked_agents_file(self):
        target = self.root.parent / "outside.md"
        self.rules.rename(target)
        self.rules.symlink_to(target)
        with self.assertRaises(ValueError):
            rules_digest(self.root)

    def test_fifo_is_opened_without_blocking_and_rejected(self):
        self.rules.unlink()
        os.mkfifo(self.rules)
        real_open = os.open

        def check_open_flags(path, flags, **kwargs):
            if path == self.rules.name:
                self.assertTrue(flags & os.O_NONBLOCK, "Opening a FIFO would block")
            return real_open(path, flags, **kwargs)

        with patch("workro.accept.os.open", side_effect=check_open_flags):
            with self.assertRaisesRegex(ValueError, "not_regular"):
                rules_digest(self.root)

    def test_rejects_hardlinked_agents_file(self):
        os.link(self.rules, self.root.parent / "outside.md")
        with self.assertRaisesRegex(ValueError, "hardlink"):
            rules_digest(self.root)

    def test_rejects_agents_file_over_byte_limit(self):
        data = b"x" * MAX_RULE_BYTES
        self.rules.write_bytes(data)
        self.assertEqual(rules_digest(self.root), hashlib.sha256(data).hexdigest())
        self.rules.write_bytes(data + b"x")
        with self.assertRaisesRegex(ValueError, "too_large"):
            rules_digest(self.root)

    def test_read_is_bounded_and_rejects_growth_after_fstat(self):
        with patch("workro.accept.os.fdopen") as fdopen:
            rules = fdopen.return_value.__enter__.return_value
            rules.read.return_value = b"x" * (MAX_RULE_BYTES + 1)

            # fdopen normally takes ownership from the shared reader.
            def take_fd(fd, mode):
                os.close(fd)
                return fdopen.return_value

            fdopen.side_effect = take_fd
            with self.assertRaisesRegex(ValueError, "too_large"):
                rules_digest(self.root)
            rules.read.assert_called_once_with(MAX_RULE_BYTES + 1)

    def test_verify_checkout_rules_reason_codes_fail_closed(self):
        self.assertEqual(verify_checkout_rules(self.root), (self.digest, None))
        self.assertEqual(verify_checkout_rules(self.root, self.digest), (self.digest, None))
        self.assertEqual(verify_checkout_rules(self.root, "0" * 64), (None, RULES_MISMATCH_REASON))
        self.assertEqual(verify_checkout_rules(self.root, "not-a-digest"), (None, RULES_MISMATCH_REASON))
        self.assertEqual(verify_checkout_rules(None, self.digest), (None, RULES_UNREADABLE_REASON))
        self.rules.unlink()
        self.assertEqual(verify_checkout_rules(self.root), (None, RULES_UNREADABLE_REASON))
        self.assertEqual(verify_checkout_rules(self.root, self.digest), (None, RULES_UNREADABLE_REASON))

    def test_verify_git_commit_rules_and_remote_preflight_parser(self):
        import subprocess
        from workro.rule_bundle import parse_remote_preflight_digest, verify_git_commit_rules

        git_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_AUTHOR_NAME": "workro-test",
            "GIT_AUTHOR_EMAIL": "workro-test.invalid",
            "GIT_COMMITTER_NAME": "workro-test",
            "GIT_COMMITTER_EMAIL": "workro-test.invalid",
        }
        subprocess.run(["git", "init", "-q", str(self.root)], check=True, env=git_env)
        (self.root / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "app.py"], check=True, env=git_env)
        subprocess.run(["git", "-C", str(self.root), "commit", "-q", "-m", "no agents"], check=True, env=git_env)
        sha_no_agents = subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True, env=git_env).strip()
        # Uncommitted AGENTS.md on disk must NOT satisfy verify_git_commit_rules.
        self.assertEqual(verify_git_commit_rules(self.root, sha_no_agents), (None, RULES_UNREADABLE_REASON))

        # Commit AGENTS.md and verify exact bytes match.
        subprocess.run(["git", "-C", str(self.root), "add", "AGENTS.md"], check=True, env=git_env)
        subprocess.run(["git", "-C", str(self.root), "commit", "-q", "-m", "add agents"], check=True, env=git_env)
        sha_with_agents = subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True, env=git_env).strip()
        self.assertEqual(verify_git_commit_rules(self.root, sha_with_agents), (self.digest, None))
        self.assertEqual(verify_git_commit_rules(self.root, sha_with_agents, self.digest), (self.digest, None))
        self.assertEqual(verify_git_commit_rules(self.root, sha_with_agents, "0" * 64), (None, RULES_MISMATCH_REASON))
        # Mutable ref names are rejected.
        self.assertEqual(verify_git_commit_rules(self.root, "HEAD"), (None, RULES_UNREADABLE_REASON))

        # Symlinked AGENTS.md in commit (mode 120000) is rejected.
        self.rules.unlink()
        self.rules.symlink_to("app.py")
        subprocess.run(["git", "-C", str(self.root), "add", "AGENTS.md"], check=True, env=git_env)
        subprocess.run(["git", "-C", str(self.root), "commit", "-q", "-m", "symlink agents"], check=True, env=git_env)
        sha_symlink = subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True, env=git_env).strip()
        self.assertEqual(verify_git_commit_rules(self.root, sha_symlink), (None, RULES_UNREADABLE_REASON))

        # Remote preflight digest parser checks.
        self.assertEqual(parse_remote_preflight_digest(f"rules_digest={self.digest}\n"), (self.digest, None))
        self.assertEqual(parse_remote_preflight_digest(f"rules_digest={self.digest}\n", self.digest), (self.digest, None))
        self.assertEqual(parse_remote_preflight_digest(f"rules_digest={self.digest}\n", "0" * 64), (None, RULES_MISMATCH_REASON))
        self.assertEqual(parse_remote_preflight_digest("no digest here\n"), (None, RULES_UNREADABLE_REASON))
        self.assertEqual(
            parse_remote_preflight_digest(f"rules_digest={self.digest}\nrules_digest={self.digest}\n"),
            (None, RULES_UNREADABLE_REASON),
        )

    def test_remote_worktree_rules_shell_check_base_sha_validation_and_execution(self):
        import shutil
        import subprocess
        from workro.rule_bundle import parse_remote_preflight_digest

        self.assertEqual(REMOTE_WORKTREE_STALE_REASON, "remote_worktree_stale")

        # Default (base_sha=None) keeps on-disk check.
        on_disk_cmd = remote_worktree_rules_shell_check()
        self.assertIn("[ -f AGENTS.md ]", on_disk_cmd)
        self.assertNotIn("git cat-file", on_disk_cmd)
        self.assertNotIn("git show", on_disk_cmd)

        # Strict 40-hex validation rejects any non-40-hex or shell-injected input before building a command.
        for bad in (
            "",
            "HEAD",
            "origin/main",
            "a" * 39,
            "a" * 41,
            "g" * 40,
            "A" * 40,
            "a" * 40 + "\n",
            "a" * 40 + "; id",
            "deadbeef; echo injected",
            "$(id)",
            123,
        ):
            with self.subTest(bad_sha=bad):
                self.assertFalse(is_hex40_sha(bad))
                with self.assertRaises(ValueError):
                    remote_worktree_rules_shell_check(bad)

        git_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_AUTHOR_NAME": "workro-test",
            "GIT_AUTHOR_EMAIL": "workro-test.invalid",
            "GIT_COMMITTER_NAME": "workro-test",
            "GIT_COMMITTER_EMAIL": "workro-test.invalid",
        }
        subprocess.run(["git", "init", "-q", str(self.root)], check=True, env=git_env)
        (self.root / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "app.py"], check=True, env=git_env)
        subprocess.run(["git", "-C", str(self.root), "commit", "-q", "-m", "no agents"], check=True, env=git_env)
        sha_no_agents = subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True, env=git_env).strip()
        self.assertTrue(is_hex40_sha(sha_no_agents))

        subprocess.run(["git", "-C", str(self.root), "add", "AGENTS.md"], check=True, env=git_env)
        subprocess.run(["git", "-C", str(self.root), "commit", "-q", "-m", "add agents"], check=True, env=git_env)
        sha_with_agents = subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True, env=git_env).strip()

        # Symlink commit.
        self.rules.unlink()
        self.rules.symlink_to("app.py")
        subprocess.run(["git", "-C", str(self.root), "add", "AGENTS.md"], check=True, env=git_env)
        subprocess.run(["git", "-C", str(self.root), "commit", "-q", "-m", "symlink agents"], check=True, env=git_env)
        sha_symlink = subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True, env=git_env).strip()

        # Oversized commit.
        self.rules.unlink()
        self.rules.write_bytes(b"z" * (MAX_RULE_BYTES + 1))
        subprocess.run(["git", "-C", str(self.root), "add", "AGENTS.md"], check=True, env=git_env)
        subprocess.run(["git", "-C", str(self.root), "commit", "-q", "-m", "oversized agents"], check=True, env=git_env)
        sha_oversized = subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True, env=git_env).strip()

        # On-disk AGENTS.md currently differs from sha_with_agents (it is oversized), yet sha_with_agents passes!
        cmd_ok = remote_worktree_rules_shell_check(sha_with_agents)
        self.assertIn(f"git cat-file -e '{sha_with_agents}^{{commit}}'", cmd_ok)
        self.assertIn(f"git show {sha_with_agents}:AGENTS.md", cmd_ok)
        res_ok = subprocess.run(["sh", "-c", cmd_ok], cwd=str(self.root), capture_output=True, text=True, check=False)
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        self.assertEqual(parse_remote_preflight_digest(res_ok.stdout, self.digest), (self.digest, None))

        # Absent commit -> exit 43 (stale).
        absent_sha = "f" * 40 if sha_with_agents != "f" * 40 else "e" * 40
        res_stale = subprocess.run(
            ["sh", "-c", remote_worktree_rules_shell_check(absent_sha)],
            cwd=str(self.root), capture_output=True, text=True, check=False,
        )
        self.assertEqual(res_stale.returncode, 43)

        # Missing AGENTS.md at commit, symlinked AGENTS.md, and oversized AGENTS.md -> exit 42.
        for sha_bad in (sha_no_agents, sha_symlink, sha_oversized):
            with self.subTest(sha=sha_bad):
                res_bad = subprocess.run(
                    ["sh", "-c", remote_worktree_rules_shell_check(sha_bad)],
                    cwd=str(self.root), capture_output=True, text=True, check=False,
                )
                self.assertEqual(res_bad.returncode, 42)

        # Python3 hash fallback works when sha256sum and shasum are absent from PATH.
        import sys
        with tempfile.TemporaryDirectory() as mini_bin:
            mini_dir = Path(os.path.realpath(mini_bin))
            for tool in ("git", "awk", "tr"):
                found = shutil.which(tool)
                if found:
                    (mini_dir / tool).symlink_to(found)
            (mini_dir / "python3").symlink_to(sys.executable)
            res_py = subprocess.run(
                ["/bin/sh", "-c", cmd_ok],
                cwd=str(self.root),
                env={"PATH": str(mini_dir)},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_py.returncode, 0, res_py.stderr)
            self.assertEqual(parse_remote_preflight_digest(res_py.stdout, self.digest), (self.digest, None))
