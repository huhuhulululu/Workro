"""Targeted regression tests for Wave 12 W12-1 subprocess process-group bounds & review git timeouts.

Covers:
1. cursor_cloud._run_script and cursor_cloud dispatch: POSIX start_new_session=True +
   process-group reaping for BOTH Claude and Cursor cloud (grandchildren reaped on timeout).
2. orca_remote.write_and_push_review_verdict: finite positive timeout on all _git calls
   and fail-closed handling of subprocess.TimeoutExpired.
3. codex_cloud: finite positive timeout enforcement and POSIX process-group reaping on
   phase-2 subprocess runner and git helper wrappers.
4. vm_writer_cmd._write_tarball_from_tree: start_new_session=True on POSIX for
   `git cat-file --batch`, sys_io.reap_process_group on timeout/cleanup, and bounded wait().

Zero cross-test imports; every TemporaryDirectory path is resolved via realpath/resolve().
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tests.synthetic_shapes import mail_address
from workro import (
    accept,
    codex_cloud,
    cursor_cloud,
    exec_local,
    orca_remote,
    policy,
    sys_io,
    vm_writer_cmd,
)
from workro.ledger import Ledger


def _git_env() -> dict[str, str]:
    email = mail_address("workro-bot", "example.invalid")
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "Workro Bot",
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": "Workro Bot",
        "GIT_COMMITTER_EMAIL": email,
    }


def _wait_for_pid_file(pid_file: Path, timeout_s: float = 2.0) -> int:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pid_file.is_file():
            raw = pid_file.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                return int(raw)
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for pid file {pid_file}")


def _assert_pid_gone(tc: unittest.TestCase, pid: int, timeout_s: float = 1.5) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.01)
    tc.fail(f"grandchild pid {pid} survived process-group reaping")


class TestCursorCloudProcessGroupReap(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "POSIX process groups required")
    def test_run_script_reaps_grandchild_for_both_sigterm_modes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            for idx, sigterm_cleanup in enumerate((False, True)):
                pid_file = root / f"gc_{idx}.pid"
                script = root / f"cursor_hang_{idx}.sh"
                # Ignore SIGTERM in the shell so reaping must escalate to SIGKILL on the process group.
                script.write_text(
                    "#!/bin/sh\n"
                    "trap '' TERM\n"
                    f"PIDF={shlex.quote(str(pid_file))}\n"
                    "sleep 60 &\n"
                    "GC=$!\n"
                    'printf "%s\\n" "$GC" > "${PIDF}.tmp"\n'
                    'mv "${PIDF}.tmp" "$PIDF"\n'
                    "wait \"$GC\"\n",
                    encoding="utf-8",
                )
                script.chmod(0o700)
                st = os.lstat(script)
                with mock.patch.object(cursor_cloud, "_SIGTERM_GRACE_S", 0.1):
                    rc, out, err, run_err = cursor_cloud._run_script(
                        [str(script)],
                        timeout=0.35,
                        runner=None,
                        script_id=(st.st_dev, st.st_ino),
                        env=cursor_cloud._clean_env(),
                        sigterm_cleanup=sigterm_cleanup,
                    )
                self.assertEqual((rc, out, err, run_err), (None, "", "", "timeout"))
                gc_pid = _wait_for_pid_file(pid_file, timeout_s=0.5)
                _assert_pid_gone(self, gc_pid)

    @unittest.skipUnless(os.name == "posix", "POSIX process groups required")
    def test_cursor_cloud_dispatch_enables_sigterm_cleanup_and_reaps_grandchild(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            repo = root / "repo"
            bare = root / "origin.git"
            cfg_dir = root / "cfg"
            state_dir = root / "state"
            cfg_dir.mkdir()
            env = _git_env()

            subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)

            def git(*args: str) -> str:
                return subprocess.check_output(
                    ["git", "-C", str(repo), *args], env=env, text=True
                ).strip()

            git("remote", "add", "origin", str(bare))
            (repo / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
            (repo / "README.md").write_text("hello\n", encoding="utf-8")
            git("add", "AGENTS.md", "README.md")
            git("commit", "-qm", "init")
            base_sha = git("rev-parse", "HEAD")
            git("push", "-q", "origin", "HEAD:refs/heads/main")

            pid_file = root / "cursor_dispatch_gc.pid"
            hang_script = root / "fake_cursor_dispatch.sh"
            hang_script.write_text(
                "#!/bin/sh\n"
                "trap '' TERM\n"
                f"PIDF={shlex.quote(str(pid_file))}\n"
                "sleep 60 &\n"
                "GC=$!\n"
                'printf "%s\\n" "$GC" > "${PIDF}.tmp"\n'
                'mv "${PIDF}.tmp" "$PIDF"\n'
                "wait \"$GC\"\n",
                encoding="utf-8",
            )
            hang_script.chmod(0o700)

            key_file = root / "cursor-fixture.key"
            key_file.write_bytes(b"dummy012")
            key_file.chmod(0o600)
            cursor_policy = root / "cursor-policy.json"
            cursor_policy.write_text("{}\n", encoding="utf-8")
            cloud_lane = root / "cursor-lanes.md"
            cloud_lane.write_text("fixture\n", encoding="utf-8")

            (cfg_dir / "local-exec.json").write_text(
                json.dumps(
                    {
                        "repos": {"org/repo": str(repo)},
                        "repo_push_urls": {"org/repo": bare.as_uri()},
                        "repo_selectors": {"org/repo": "id:proj-1"},
                        "entries": {"orca_cmd": "orca", "git_cmd": "git"},
                        "cursor_cloud": {
                            "key_file": str(key_file),
                            "repo_policy": str(cursor_policy),
                            "cloud_lane_file": str(cloud_lane),
                            "dispatch_script": str(hang_script),
                            "base": "main",
                            "wait_timeout_s": 5.0,
                            "poll_s": 5.0,
                        },
                    }
                ),
                encoding="utf-8",
            )
            legacy_doc = {"repos": {"org/repo": {"local_only": False, "repo_class": "normal"}}}
            (cfg_dir / "legacy-policy.json").write_text(json.dumps(legacy_doc), encoding="utf-8")
            policy_doc = {
                "version": 1,
                "repos": {"org/repo": {"local_only": False, "repo_class": "normal"}},
                "legacy_policy": legacy_doc,
            }
            policy_doc["sha256"] = policy.policy_digest(policy_doc)
            (cfg_dir / "repo-policy.json").write_text(json.dumps(policy_doc), encoding="utf-8")
            (cfg_dir / "config.json").write_text(
                json.dumps({"legacy_repo_policy_path": "legacy-policy.json"}),
                encoding="utf-8",
            )

            dispatch = exec_local.DispatchRecord(
                node_id="n-cursor-pg",
                node_type="implement",
                task_id="t-cursor-pg",
                attempt_id=1,
                fence=1,
                lane="cursor",
                agent="cursor",
                model="composer-2",
                effort="medium",
                account_handle="acct-1",
                family="cursor",
                target_repo_key="org/repo",
                base_sha=base_sha,
                owned_files=("README.md",),
                spec_text="真实样本：不涉及，代码任务，无真机数据\nImplement feature\n",
            )

            seen_kwargs: list[dict[str, object]] = []
            real_run_script = cursor_cloud._run_script

            def spy_run_script(argv, timeout, runner, script_id=None, env=None, **kw):
                seen_kwargs.append(dict(kw))
                return real_run_script(argv, timeout, runner, script_id, env, **kw)

            with mock.patch.object(cursor_cloud, "_SIGTERM_GRACE_S", 0.1), mock.patch.object(
                cursor_cloud, "_run_script", side_effect=spy_run_script
            ):
                res = cursor_cloud.execute_cursor_cloud(
                    dispatch,
                    placement="cursor_cloud",
                    ledger=Ledger(str(state_dir)),
                    config_dir=cfg_dir,
                    now=1700000000.0,
                    timeout_s=0.35,
                )

            self.assertEqual((res.status, res.reason), ("unknown_submitted", "cursor_cloud_timeout"))
            self.assertEqual(len(seen_kwargs), 1)
            self.assertTrue(seen_kwargs[0].get("sigterm_cleanup"))
            gc_pid = _wait_for_pid_file(pid_file, timeout_s=0.5)
            _assert_pid_gone(self, gc_pid)


class TestOrcaRemoteReviewGitTimeout(unittest.TestCase):
    def _make_review_repo(self, root: Path) -> tuple[Path, Path, str, str, str]:
        remote = root / "origin.git"
        work = root / "work"
        env = _git_env()
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        subprocess.run(["git", "init", "-q", str(work)], check=True)

        def git(*args: str) -> str:
            return subprocess.check_output(
                ["git", "-C", str(work), *args], env=env, text=True
            ).strip()

        git("remote", "add", "origin", str(remote))
        (work / "app.py").write_text("x = 1\n", encoding="utf-8")
        git("add", "app.py")
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD")
        (work / "app.py").write_text("x = 2\n", encoding="utf-8")
        git("add", "app.py")
        git("commit", "-qm", "writer")
        tip = git("rev-parse", "HEAD")
        git("push", "-q", "origin", "HEAD:refs/heads/workro/writer")
        digest, _, err = accept.compute_diff_sha256(str(work), base, tip)
        self.assertIsNone(err)
        assert digest is not None
        return work, remote, base, tip, digest

    def test_write_and_push_review_verdict_passes_finite_git_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            work, _remote, base, tip, digest = self._make_review_repo(root)
            env = _git_env()
            seen_calls: list[tuple[list[str], object]] = []

            def recording_runner(argv, **kw):
                seen_calls.append((list(argv), kw.get("timeout")))
                merged = {**(kw.get("env") or os.environ), **env}
                p = subprocess.run(
                    argv,
                    cwd=kw.get("cwd"),
                    env=merged,
                    capture_output=True,
                    text=True,
                    timeout=kw.get("timeout"),
                )
                return p.returncode, p.stdout, p.stderr

            child_sha, err = orca_remote.write_and_push_review_verdict(
                work,
                repo="org-x/repo-y",
                expected_repo="org-x/repo-y",
                base_ref=base,
                tip=tip,
                diff_sha256=digest,
                verdict_branch="workro/rev-timeout-1",
                verdict="approve",
                runner=recording_runner,
            )
            self.assertIsNone(err)
            self.assertIsNotNone(child_sha)
            self.assertGreaterEqual(len(seen_calls), 7)
            for argv, timeout in seen_calls:
                self.assertIsNotNone(timeout, f"missing timeout for {argv!r}")
                self.assertIsInstance(timeout, (int, float))
                self.assertTrue(math.isfinite(float(timeout)) and float(timeout) > 0, f"non-finite timeout for {argv!r}: {timeout!r}")

            # All _git() calls occur after compute_diff_sha256 (starting at "checkout").
            checkout_idx = next(i for i, (argv, _t) in enumerate(seen_calls) if "checkout" in argv)
            git_subcmds = seen_calls[checkout_idx:]
            self.assertEqual(len(git_subcmds), 7)
            for argv, timeout in git_subcmds:
                self.assertEqual(timeout, orca_remote.DEFAULT_REVIEW_GIT_TIMEOUT_S, f"unexpected timeout for {argv!r}")

            # Explicit custom git_timeout_s propagates to every _git call.
            seen_calls.clear()
            child_sha2, err2 = orca_remote.write_and_push_review_verdict(
                work,
                repo="org-x/repo-y",
                expected_repo="org-x/repo-y",
                base_ref=base,
                tip=tip,
                diff_sha256=digest,
                verdict_branch="workro/rev-timeout-2",
                verdict="approve",
                runner=recording_runner,
                git_timeout_s=45.0,
            )
            self.assertIsNone(err2)
            self.assertIsNotNone(child_sha2)
            checkout_idx2 = next(i for i, (argv, _t) in enumerate(seen_calls) if "checkout" in argv)
            custom_git_calls = [timeout for _argv, timeout in seen_calls[checkout_idx2:]]
            self.assertEqual(custom_git_calls, [45.0] * 7)

    def test_write_and_push_review_verdict_rejects_bad_timeout_and_fails_closed_on_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            work, _remote, base, tip, digest = self._make_review_repo(root)
            env = _git_env()

            for bad_timeout in (0, -5, float("nan"), float("inf"), True):
                sha, err = orca_remote.write_and_push_review_verdict(
                    work,
                    repo="org-x/repo-y",
                    expected_repo="org-x/repo-y",
                    base_ref=base,
                    tip=tip,
                    diff_sha256=digest,
                    verdict_branch="workro/rev-bad-t",
                    verdict="approve",
                    git_timeout_s=bad_timeout,  # type: ignore[arg-type]
                )
                self.assertEqual((sha, err), (None, "invalid_timeout"))

            def push_timeout_runner(argv, **kw):
                if "push" in argv:
                    raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
                merged = {**(kw.get("env") or os.environ), **env}
                p = subprocess.run(
                    argv,
                    cwd=kw.get("cwd"),
                    env=merged,
                    capture_output=True,
                    text=True,
                    timeout=kw.get("timeout"),
                )
                return p.returncode, p.stdout, p.stderr

            sha_to, err_to = orca_remote.write_and_push_review_verdict(
                work,
                repo="org-x/repo-y",
                expected_repo="org-x/repo-y",
                base_ref=base,
                tip=tip,
                diff_sha256=digest,
                verdict_branch="workro/rev-push-to",
                verdict="approve",
                runner=push_timeout_runner,
                git_timeout_s=12.0,
            )
            self.assertEqual((sha_to, err_to), (None, "verdict_push_failed"))


class TestCodexCloudSubprocessBounds(unittest.TestCase):
    def test_run_codex_cloud_subprocess_rejects_unbounded_timeout(self) -> None:
        for bad in (None, 0, -1, float("nan"), float("inf"), True):
            with self.assertRaises(ValueError):
                codex_cloud._run_codex_cloud_subprocess(
                    [sys.executable, "-c", "pass"], timeout=bad  # type: ignore[arg-type]
                )

    @unittest.skipUnless(os.name == "posix", "POSIX process groups required")
    def test_run_codex_cloud_subprocess_reaps_process_group_on_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            pid_file = root / "codex_gc.pid"
            script = root / "fake_codex_hang.sh"
            script.write_text(
                "#!/bin/sh\n"
                "trap '' TERM\n"
                f"PIDF={shlex.quote(str(pid_file))}\n"
                "sleep 60 &\n"
                "GC=$!\n"
                'printf "%s\\n" "$GC" > "${PIDF}.tmp"\n'
                'mv "${PIDF}.tmp" "$PIDF"\n'
                "wait \"$GC\"\n",
                encoding="utf-8",
            )
            script.chmod(0o700)
            with mock.patch.object(
                codex_cloud.sys_io, "reap_process_group", wraps=sys_io.reap_process_group
            ) as reap_spy:
                with self.assertRaises(subprocess.TimeoutExpired):
                    codex_cloud._run_codex_cloud_subprocess([str(script)], timeout=0.3)
            self.assertGreaterEqual(reap_spy.call_count, 1)
            gc_pid = _wait_for_pid_file(pid_file, timeout_s=0.5)
            _assert_pid_gone(self, gc_pid)

    def test_verify_worktree_origin_rejects_non_finite_and_bounds_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "local-exec.json").write_text(
                json.dumps({"repos": {"org/repo": str(root)}, "repo_push_urls": {"org/repo": "https://github.com/org/repo.git"}}),
                encoding="utf-8",
            )
            for bad in (0, -1, float("nan"), float("inf"), True):
                err = codex_cloud._verify_codex_cloud_worktree_origin(
                    str(root),
                    "org/repo",
                    config_dir=cfg_dir,
                    git_runner=lambda *a, **kw: (0, "https://github.com/org/repo.git\n", ""),
                    timeout_s=bad,  # type: ignore[arg-type]
                )
                self.assertEqual(err, "codex_cloud_origin_mismatch")

            seen_timeouts: list[object] = []

            def spy_git(argv, **kw):
                seen_timeouts.append(kw.get("timeout"))
                return exec_local.CommandResult(0, "https://github.com/org/repo.git\n", "")

            err_ok = codex_cloud._verify_codex_cloud_worktree_origin(
                str(root),
                "org/repo",
                config_dir=cfg_dir,
                git_runner=spy_git,
                timeout_s=60.0,
            )
            self.assertIsNone(err_ok)
            self.assertEqual(seen_timeouts, [15.0])


class TestVmWriterCatFileBounds(unittest.TestCase):
    def _init_repo(self, root: Path) -> tuple[Path, str]:
        repo = root / "repo"
        env = _git_env()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)

        def git(*args: str) -> str:
            return subprocess.check_output(
                ["git", "-C", str(repo), *args], env=env, text=True
            ).strip()

        (repo / "hello.txt").write_text("hello world\n", encoding="utf-8")
        git("add", "hello.txt")
        git("commit", "-qm", "init")
        return repo, git("rev-parse", "HEAD")

    @unittest.skipUnless(os.name == "posix", "POSIX process groups required")
    def test_cat_file_batch_uses_start_new_session(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            repo, commit = self._init_repo(root)
            dest = root / "out" / "base.tar.gz"
            dest.parent.mkdir()
            popen_calls: list[tuple[list[str], dict[str, object]]] = []
            real_popen = subprocess.Popen

            def spy_popen(*args, **kw):
                argv = list(args[0]) if args else list(kw.get("args", ()))
                popen_calls.append((argv, dict(kw)))
                return real_popen(*args, **kw)

            with mock.patch.object(vm_writer_cmd.subprocess, "Popen", side_effect=spy_popen):
                ok = vm_writer_cmd.build_vm_writer_tarball(repo, commit, dest, timeout_s=15.0)
            self.assertTrue(ok)
            self.assertTrue(dest.is_file())
            cat_file_calls = [kw for argv, kw in popen_calls if "cat-file" in argv and "--batch" in argv]
            self.assertEqual(len(cat_file_calls), 1)
            self.assertTrue(cat_file_calls[0].get("start_new_session"))

    @unittest.skipUnless(os.name == "posix", "POSIX process groups required")
    def test_cat_file_batch_timeout_reaps_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            repo, commit = self._init_repo(root)
            dest = root / "out" / "timeout.tar.gz"
            dest.parent.mkdir()
            real_git = shutil.which("git")
            self.assertIsNotNone(real_git)
            assert real_git is not None

            pid_file = root / "cat_file_gc.pid"
            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            fake_git = fake_bin / "git"
            fake_git.write_text(
                "#!/bin/sh\n"
                "case \" $* \" in\n"
                "  *' cat-file --batch '*)\n"
                "    trap '' TERM\n"
                f"    PIDF={shlex.quote(str(pid_file))}\n"
                "    sleep 60 &\n"
                "    GC=$!\n"
                '    printf "%s\\n" "$GC" > "${PIDF}.tmp"\n'
                '    mv "${PIDF}.tmp" "$PIDF"\n'
                "    wait \"$GC\"\n"
                "    exit 1\n"
                "    ;;\n"
                "  *)\n"
                f"    exec {shlex.quote(real_git)} \"$@\"\n"
                "    ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            fake_git.chmod(0o700)

            patched_path = f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
            with mock.patch.dict(os.environ, {"PATH": patched_path}, clear=False), mock.patch.object(
                vm_writer_cmd.sys_io, "reap_process_group", wraps=sys_io.reap_process_group
            ) as reap_spy:
                ok = vm_writer_cmd.build_vm_writer_tarball(repo, commit, dest, timeout_s=0.4)

            self.assertFalse(ok)
            self.assertFalse(os.path.lexists(dest))
            self.assertGreaterEqual(reap_spy.call_count, 1)
            gc_pid = _wait_for_pid_file(pid_file, timeout_s=0.5)
            _assert_pid_gone(self, gc_pid)

    def test_reap_tarball_proc_bounds_wait_timeout(self) -> None:
        wait_timeouts: list[object] = []

        class _StubbornFakeProc:
            pid = 999999

            def poll(self):
                return None

            def kill(self):
                return None

            def wait(self, timeout=None):
                wait_timeouts.append(timeout)
                raise subprocess.TimeoutExpired(["git", "cat-file", "--batch"], timeout or 0)

        fake_proc = _StubbornFakeProc()
        with mock.patch.object(vm_writer_cmd.sys_io, "reap_process_group", side_effect=TypeError("fake proc")):
            vm_writer_cmd._reap_tarball_proc(fake_proc, wait_timeout_s=0.25)  # type: ignore[arg-type]

        self.assertEqual(wait_timeouts, [0.25])


if __name__ == "__main__":
    unittest.main()
