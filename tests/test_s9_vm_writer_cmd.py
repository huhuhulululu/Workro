"""Tests for src/workro/vm_writer_cmd.py (Sprint-9 s9-vm-cmd)."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock

from workro import vm_writer_cmd
from workro.vm_writer_cmd import (
    MAX_TARBALL_TIMEOUT_S,
    build_vm_writer_suite_cmd,
    build_vm_writer_tarball,
)


class TestBuildVmWriterSuiteCmd(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="workro-s9-suite-")
        self.root = os.path.realpath(self._td.name)
        self.home = os.path.join(self.root, "home")
        self.tmp = os.path.join(self.root, "tmp")
        os.makedirs(self.home)
        os.makedirs(self.tmp)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _run_suite(self, script: str) -> subprocess.CompletedProcess:
        env = {
            "PATH": os.environ.get("PATH") or os.defpath,
            "HOME": self.home,
            "TMPDIR": self.tmp,
            "LANG": "C",
            "LC_ALL": "C",
        }
        return subprocess.run(
            ["/bin/sh", "-c", script],
            cwd=self.root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def test_ordered_execution_and_delimiter_collision(self) -> None:
        log_path = os.path.join(self.root, "order.log")
        script = build_vm_writer_suite_cmd(
            (
                f"printf 'step-1\\n' >> '{log_path}'",
                f"printf '__WORKRO_CMD_1__\\n' >> '{log_path}'",
                f"printf 'step-3\\n' >> '{log_path}'",
            )
        )
        proc = self._run_suite(script)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        with open(log_path, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        self.assertEqual(lines, ["step-1", "__WORKRO_CMD_1__", "step-3"])

    def test_trailing_hash_comment_does_not_swallow_next_command(self) -> None:
        script = build_vm_writer_suite_cmd(
            [
                "printf 'first\\n' # trailing comment",
                "printf 'second\\n'",
            ]
        )
        proc = self._run_suite(script)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), ["first", "second"])

        marker = os.path.join(self.root, "after-comment-fail")
        fail_script = build_vm_writer_suite_cmd(
            [
                "false # trailing comment",
                f"printf 'ran\\n' > '{marker}'",
            ]
        )
        fail_proc = self._run_suite(fail_script)
        self.assertEqual(fail_proc.returncode, 1)
        self.assertFalse(os.path.lexists(marker))

    def test_trailing_backslash_cannot_skip_fail_fast_guard(self) -> None:
        marker = os.path.join(self.root, "after-backslash-fail")
        script = build_vm_writer_suite_cmd(
            [
                "false \\",
                f"printf 'ran\\n' > '{marker}'",
            ]
        )
        proc = self._run_suite(script)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(os.path.lexists(marker))

        marker2 = os.path.join(self.root, "after-subshell-backslash")
        script2 = build_vm_writer_suite_cmd(
            [
                "(exit 7) \\",
                f"printf 'ran\\n' > '{marker2}'",
            ]
        )
        proc2 = self._run_suite(script2)
        self.assertNotEqual(proc2.returncode, 0)
        self.assertFalse(os.path.lexists(marker2))

    def test_open_heredoc_cannot_skip_fail_fast_guard_or_swallow_next(self) -> None:
        marker_swallow = os.path.join(self.root, "after-open-heredoc")
        script_swallow = build_vm_writer_suite_cmd(
            [
                "cat <<EOF",
                f"printf 'second-ran\\n' > '{marker_swallow}'; exit 17",
            ]
        )
        proc_swallow = self._run_suite(script_swallow)
        self.assertEqual(proc_swallow.returncode, 17)
        self.assertTrue(os.path.isfile(marker_swallow))
        with open(marker_swallow, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "second-ran\n")

        marker_guard = os.path.join(self.root, "after-heredoc-fail")
        script_guard = build_vm_writer_suite_cmd(
            [
                "cat <<EOF; exit 19",
                f"printf 'should-not-run\\n' > '{marker_guard}'",
            ]
        )
        proc_guard = self._run_suite(script_guard)
        self.assertEqual(proc_guard.returncode, 19)
        self.assertFalse(os.path.lexists(marker_guard))

    def test_exec_true_cannot_skip_later_checks(self) -> None:
        marker_ok = os.path.join(self.root, "after-exec-ok")
        script_ok = build_vm_writer_suite_cmd(
            [
                "exec true",
                f"printf 'continued\\n' > '{marker_ok}'",
            ]
        )
        proc_ok = self._run_suite(script_ok)
        self.assertEqual(proc_ok.returncode, 0, msg=proc_ok.stderr)
        with open(marker_ok, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "continued\n")

        marker_never = os.path.join(self.root, "after-exec-fail")
        script_fail = build_vm_writer_suite_cmd(
            [
                "exec true",
                "exit 23",
                f"printf 'never\\n' > '{marker_never}'",
            ]
        )
        proc_fail = self._run_suite(script_fail)
        self.assertEqual(proc_fail.returncode, 23)
        self.assertFalse(os.path.lexists(marker_never))

    def test_first_nonzero_exit_code_propagated_and_later_commands_do_not_run(self) -> None:
        marker = os.path.join(self.root, "should-not-exist")
        script = build_vm_writer_suite_cmd(
            [
                "printf 'before\\n'",
                "exit 42",
                "exit 99",
                f"printf 'after\\n' > '{marker}'",
            ]
        )
        proc = self._run_suite(script)
        self.assertEqual(proc.returncode, 42)
        self.assertEqual(proc.stdout, "before\n")
        self.assertFalse(os.path.lexists(marker))

        first_fail = self._run_suite(
            build_vm_writer_suite_cmd(["exit 7", "printf 'never\\n'"])
        )
        self.assertEqual(first_fail.returncode, 7)
        self.assertEqual(first_fail.stdout, "")

    def test_invalid_inputs_raise_value_error(self) -> None:
        invalid_cases = [
            [],
            (),
            "true",
            b"true",
            bytearray(b"true"),
            None,
            123,
            {"true"},
            {"cmd": "true"},
            [123],
            [None],
            [b"true"],
            ["true", 42],
            [""],
            ["   "],
            ["\t  "],
            ["true", "   "],
            ["\x00"],
            ["printf 'a\x00b'"],
            ["true", "echo \x00"],
            ["echo a\necho b"],
            ["echo a\recho b"],
            ["echo a\r\n"],
            ["true", "echo a\n"],
        ]
        for bad in invalid_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    build_vm_writer_suite_cmd(bad)  # type: ignore[arg-type]


class TestBuildVmWriterTarball(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="workro-s9-tar-")
        self.root = os.path.realpath(self._td.name)
        self.home = os.path.join(self.root, "home")
        self.tmp = os.path.join(self.root, "tmp")
        self.repo = os.path.join(self.root, "repo")
        self.out_dir = os.path.join(self.root, "out")
        for path in (self.home, self.tmp, self.repo, self.out_dir):
            os.makedirs(path)

        self._git(self.repo, "init", "-q")
        self._write_repo_file("README.txt", b"commit-one\n")
        self._write_repo_file("sub/alpha.txt", b"alpha-v1\n")
        self._git(self.repo, "add", "README.txt", "sub/alpha.txt")
        self._git(self.repo, "commit", "-q", "-m", "first commit")
        self.commit1 = self._git(self.repo, "rev-parse", "HEAD").strip()

        self._write_repo_file("README.txt", b"commit-two\n")
        self._write_repo_file("sub/beta.txt", b"beta-v2\n")
        self._git(self.repo, "rm", "-q", "sub/alpha.txt")
        self._git(self.repo, "add", "README.txt", "sub/beta.txt")
        self._git(self.repo, "commit", "-q", "-m", "second commit")
        self.commit2 = self._git(self.repo, "rev-parse", "HEAD").strip()

        # Dirty and untracked working-tree files must never leak into archives.
        self._write_repo_file("README.txt", b"dirty-working-tree\n")
        self._write_repo_file("untracked.txt", b"untracked-content\n")

    def tearDown(self) -> None:
        self._td.cleanup()

    def _git_env(self) -> dict:
        return {
            "PATH": os.environ.get("PATH") or os.defpath,
            "HOME": self.home,
            "TMPDIR": self.tmp,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "LANG": "C",
            "LC_ALL": "C",
        }

    def _git(self, repo: str, *args: str) -> str:
        proc = subprocess.run(
            [
                "git",
                "-C",
                repo,
                "-c",
                "user.name=workro-test",
                "-c",
                "user.email=workro-test.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            env=self._git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        return proc.stdout

    def _write_repo_file(self, relpath: str, content: bytes) -> None:
        full = os.path.join(self.repo, relpath)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(content)

    def _read_tar_members(self, tar_path: str) -> tuple:
        dirs = []
        files = {}
        with tarfile.open(tar_path, "r:gz") as tf:
            for member in tf.getmembers():
                if member.isdir():
                    dirs.append(member.name)
                elif member.isfile():
                    fh = tf.extractfile(member)
                    self.assertIsNotNone(fh)
                    assert fh is not None
                    files[member.name] = fh.read()
                else:
                    self.fail(f"unexpected tar member type: {member.name} ({member.type!r})")
        return sorted(dirs), files

    def _assert_no_temp_leftovers(self, directory: str) -> None:
        leftovers = [
            name for name in os.listdir(directory) if name.startswith(".workro-tar-")
        ]
        self.assertEqual(leftovers, [])

    def test_archives_exact_members_for_pinned_commit(self) -> None:
        dest1 = os.path.join(self.out_dir, "commit1.tar.gz")
        self.assertTrue(build_vm_writer_tarball(self.repo, self.commit1, dest1))
        self.assertTrue(os.path.isfile(dest1))
        dirs1, files1 = self._read_tar_members(dest1)
        self.assertEqual(dirs1, ["sub"])
        self.assertEqual(
            files1,
            {
                "README.txt": b"commit-one\n",
                "sub/alpha.txt": b"alpha-v1\n",
            },
        )

        dest2 = Path(self.out_dir) / "commit2.tar.gz"
        self.assertTrue(build_vm_writer_tarball(Path(self.repo), self.commit2, dest2))
        self.assertTrue(dest2.is_file())
        dirs2, files2 = self._read_tar_members(str(dest2))
        self.assertEqual(dirs2, ["sub"])
        self.assertEqual(
            files2,
            {
                "README.txt": b"commit-two\n",
                "sub/beta.txt": b"beta-v2\n",
            },
        )
        self._assert_no_temp_leftovers(self.out_dir)

    def test_tree_id_with_no_commit_returns_false_and_leaves_no_dest(self) -> None:
        self._write_repo_file("staged_only.txt", b"orphan-tree\n")
        self._git(self.repo, "add", "staged_only.txt")
        orphan_tree = self._git(self.repo, "write-tree").strip()
        self.assertEqual(
            self._git(self.repo, "cat-file", "-t", orphan_tree).strip(), "tree"
        )

        commit_tree = self._git(self.repo, "rev-parse", f"{self.commit1}^{{tree}}").strip()
        blob_id = self._git(self.repo, "rev-parse", f"{self.commit1}:README.txt").strip()
        self._git(self.repo, "tag", "-a", "tree-tag", "-m", "tag a tree", orphan_tree)

        for label, obj_id in (
            ("orphan-tree", orphan_tree),
            ("commit-tree", commit_tree),
            ("blob", blob_id),
            ("tree-tag", "tree-tag"),
        ):
            with self.subTest(label=label):
                dest = os.path.join(self.out_dir, f"{label}.tar.gz")
                self.assertFalse(build_vm_writer_tarball(self.repo, obj_id, dest))
                self.assertFalse(os.path.lexists(dest))
        self._assert_no_temp_leftovers(self.out_dir)

    def test_missing_commit_returns_false_and_leaves_no_dest(self) -> None:
        for label, missing in (
            ("zeros", "0" * 40),
            ("deadbeef", "deadbeef" * 5),
            ("missing-ref", "refs/heads/does-not-exist"),
        ):
            with self.subTest(label=label):
                dest = os.path.join(self.out_dir, f"missing-{label}.tar.gz")
                self.assertFalse(build_vm_writer_tarball(self.repo, missing, dest))
                self.assertFalse(os.path.lexists(dest))
        self._assert_no_temp_leftovers(self.out_dir)

    def _make_fake_git_dir(self, name: str, body: str) -> str:
        bin_dir = os.path.join(self.root, name)
        os.makedirs(bin_dir)
        git_bin = os.path.join(bin_dir, "git")
        with open(git_bin, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n" + body)
        os.chmod(git_bin, stat.S_IRWXU)
        return bin_dir

    def test_failing_git_returns_false_and_leaves_no_dest(self) -> None:
        # 1. git always exits non-zero.
        fail_bin = self._make_fake_git_dir("fake-git-fail", "exit 1\n")
        dest_fail = os.path.join(self.out_dir, "git-fail.tar.gz")
        with mock.patch.dict(os.environ, {"PATH": fail_bin}, clear=False):
            self.assertFalse(build_vm_writer_tarball(self.repo, self.commit1, dest_fail))
        self.assertFalse(os.path.lexists(dest_fail))

        # 2. git rev-parse succeeds, git archive writes partial bytes then fails.
        partial_bin = self._make_fake_git_dir(
            "fake-git-partial",
            (
                'for arg in "$@"; do\n'
                '  case "$arg" in\n'
                f'    rev-parse) printf "%s\\n" "{self.commit1}"; exit 0 ;;\n'
                '    --output=*) out="${arg#--output=}" ;;\n'
                "  esac\n"
                "done\n"
                'if [ -n "$out" ]; then printf "partial-garbage" > "$out"; fi\n'
                "exit 1\n"
            ),
        )
        dest_partial = os.path.join(self.out_dir, "git-partial.tar.gz")
        with mock.patch.dict(os.environ, {"PATH": partial_bin}, clear=False):
            self.assertFalse(build_vm_writer_tarball(self.repo, self.commit1, dest_partial))
        self.assertFalse(os.path.lexists(dest_partial))

        # 3. git archive exits 0 but writes non-gzip data.
        bad_magic_bin = self._make_fake_git_dir(
            "fake-git-badmagic",
            (
                'for arg in "$@"; do\n'
                '  case "$arg" in\n'
                f'    rev-parse) printf "%s\\n" "{self.commit1}"; exit 0 ;;\n'
                '    --output=*) out="${arg#--output=}" ;;\n'
                "  esac\n"
                "done\n"
                'if [ -n "$out" ]; then printf "NOT_GZIP" > "$out"; fi\n'
                "exit 0\n"
            ),
        )
        dest_badmagic = os.path.join(self.out_dir, "git-badmagic.tar.gz")
        with mock.patch.dict(os.environ, {"PATH": bad_magic_bin}, clear=False):
            self.assertFalse(
                build_vm_writer_tarball(self.repo, self.commit1, dest_badmagic)
            )
        self.assertFalse(os.path.lexists(dest_badmagic))

        # 4. git binary missing from PATH.
        empty_bin = os.path.join(self.root, "empty-bin")
        os.makedirs(empty_bin)
        dest_missing_git = os.path.join(self.out_dir, "git-missing.tar.gz")
        with mock.patch.dict(os.environ, {"PATH": empty_bin}, clear=False):
            self.assertFalse(
                build_vm_writer_tarball(self.repo, self.commit1, dest_missing_git)
            )
        self.assertFalse(os.path.lexists(dest_missing_git))

        # 5. git times out deterministically (no sleep).
        dest_timeout = os.path.join(self.out_dir, "git-timeout.tar.gz")
        with mock.patch.object(
            vm_writer_cmd.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["git"], timeout=1.0),
        ):
            self.assertFalse(
                build_vm_writer_tarball(
                    self.repo, self.commit1, dest_timeout, timeout_s=1.0
                )
            )
        self.assertFalse(os.path.lexists(dest_timeout))

        self._assert_no_temp_leftovers(self.out_dir)

    def test_symlinked_destination_is_refused(self) -> None:
        # 1. Destination itself is a symlink to an existing regular file.
        victim = os.path.join(self.out_dir, "victim.txt")
        with open(victim, "wb") as fh:
            fh.write(b"untouched-victim\n")
        link_file = os.path.join(self.out_dir, "link-file.tar.gz")
        os.symlink(victim, link_file)
        self.assertFalse(build_vm_writer_tarball(self.repo, self.commit1, link_file))
        self.assertTrue(os.path.islink(link_file))
        with open(victim, "rb") as fh:
            self.assertEqual(fh.read(), b"untouched-victim\n")

        # 2. Destination itself is a dangling symlink.
        dangling_target = os.path.join(self.out_dir, "dangling-target.tar.gz")
        dangling_link = os.path.join(self.out_dir, "dangling-link.tar.gz")
        os.symlink(dangling_target, dangling_link)
        self.assertFalse(build_vm_writer_tarball(self.repo, self.commit1, dangling_link))
        self.assertTrue(os.path.islink(dangling_link))
        self.assertFalse(os.path.lexists(dangling_target))

        # 3. Destination parent directory is a symlink.
        real_target_dir = os.path.join(self.root, "real-target-dir")
        nested_target_dir = os.path.join(real_target_dir, "nested")
        os.makedirs(nested_target_dir)
        link_dir = os.path.join(self.out_dir, "link-dir")
        os.symlink(real_target_dir, link_dir)

        via_parent_link = os.path.join(link_dir, "through-parent.tar.gz")
        self.assertFalse(
            build_vm_writer_tarball(self.repo, self.commit1, via_parent_link)
        )
        self.assertFalse(
            os.path.lexists(os.path.join(real_target_dir, "through-parent.tar.gz"))
        )

        # 4. Destination ancestor directory is a symlink.
        via_ancestor_link = os.path.join(link_dir, "nested", "through-ancestor.tar.gz")
        self.assertFalse(
            build_vm_writer_tarball(self.repo, self.commit1, via_ancestor_link)
        )
        self.assertFalse(
            os.path.lexists(os.path.join(nested_target_dir, "through-ancestor.tar.gz"))
        )

        # 5. Relative path traversing a symlinked directory is also refused.
        prev_cwd = os.getcwd()
        try:
            os.chdir(self.out_dir)
            self.assertFalse(
                build_vm_writer_tarball(
                    self.repo, self.commit1, os.path.join("link-dir", "rel.tar.gz")
                )
            )
        finally:
            os.chdir(prev_cwd)
        self.assertFalse(
            os.path.lexists(os.path.join(real_target_dir, "rel.tar.gz"))
        )

        # 6. Destination itself is a symlink to a directory.
        self.assertFalse(build_vm_writer_tarball(self.repo, self.commit1, link_dir))
        self.assertTrue(os.path.islink(link_dir))

        self._assert_no_temp_leftovers(self.out_dir)
        self._assert_no_temp_leftovers(real_target_dir)
        self._assert_no_temp_leftovers(nested_target_dir)

    def test_traversing_destination_is_refused(self) -> None:
        sub_dir = os.path.join(self.out_dir, "sub")
        os.makedirs(sub_dir)

        escaped_abs = os.path.join(sub_dir, "..", "escaped-abs.tar.gz")
        self.assertFalse(build_vm_writer_tarball(self.repo, self.commit1, escaped_abs))
        self.assertFalse(
            os.path.lexists(os.path.join(self.out_dir, "escaped-abs.tar.gz"))
        )

        dotdot_leaf = os.path.join(sub_dir, "..")
        self.assertFalse(build_vm_writer_tarball(self.repo, self.commit1, dotdot_leaf))

        dot_leaf = os.path.join(sub_dir, ".")
        self.assertFalse(build_vm_writer_tarball(self.repo, self.commit1, dot_leaf))

        trailing_sep = sub_dir + os.sep
        self.assertFalse(build_vm_writer_tarball(self.repo, self.commit1, trailing_sep))

        existing_dir = sub_dir
        self.assertFalse(build_vm_writer_tarball(self.repo, self.commit1, existing_dir))

        prev_cwd = os.getcwd()
        try:
            os.chdir(sub_dir)
            self.assertFalse(
                build_vm_writer_tarball(self.repo, self.commit1, "../escaped-rel.tar.gz")
            )
            # A regular filename containing '..' (not a traversal segment) still works.
            self.assertTrue(
                build_vm_writer_tarball(self.repo, self.commit1, "safe..name.tar.gz")
            )
        finally:
            os.chdir(prev_cwd)
        self.assertFalse(
            os.path.lexists(os.path.join(self.out_dir, "escaped-rel.tar.gz"))
        )
        self.assertTrue(os.path.isfile(os.path.join(sub_dir, "safe..name.tar.gz")))

        self._assert_no_temp_leftovers(self.out_dir)
        self._assert_no_temp_leftovers(sub_dir)

    def test_git_replace_objects_do_not_change_archive(self) -> None:
        # Commit-level replacement: replace commit1 with commit2.
        self._git(self.repo, "replace", self.commit1, self.commit2)
        # Confirm replace ref is active when --no-replace-objects is not set.
        self.assertEqual(
            self._git(self.repo, "show", f"{self.commit1}:README.txt"),
            "commit-two\n",
        )

        dest_commit_rep = os.path.join(self.out_dir, "replace-commit.tar.gz")
        self.assertTrue(
            build_vm_writer_tarball(self.repo, self.commit1, dest_commit_rep)
        )
        dirs1, files1 = self._read_tar_members(dest_commit_rep)
        self.assertEqual(dirs1, ["sub"])
        self.assertEqual(
            files1,
            {
                "README.txt": b"commit-one\n",
                "sub/alpha.txt": b"alpha-v1\n",
            },
        )

        # Blob-level replacement: replace commit2's README blob with commit1's blob.
        blob1 = self._git(
            self.repo, "--no-replace-objects", "rev-parse", f"{self.commit1}:README.txt"
        ).strip()
        blob2 = self._git(
            self.repo, "--no-replace-objects", "rev-parse", f"{self.commit2}:README.txt"
        ).strip()
        self._git(self.repo, "replace", blob2, blob1)
        self.assertEqual(
            self._git(self.repo, "show", f"{self.commit2}:README.txt"),
            "commit-one\n",
        )

        dest_blob_rep = os.path.join(self.out_dir, "replace-blob.tar.gz")
        self.assertTrue(
            build_vm_writer_tarball(self.repo, self.commit2, dest_blob_rep)
        )
        dirs2, files2 = self._read_tar_members(dest_blob_rep)
        self.assertEqual(dirs2, ["sub"])
        self.assertEqual(
            files2,
            {
                "README.txt": b"commit-two\n",
                "sub/beta.txt": b"beta-v2\n",
            },
        )
        self._assert_no_temp_leftovers(self.out_dir)

    def test_invalid_arguments_and_non_git_dir_return_false(self) -> None:
        dest = os.path.join(self.out_dir, "invalid-arg.tar.gz")

        for bad_timeout in (
            0,
            -1.0,
            True,
            False,
            float("nan"),
            float("inf"),
            MAX_TARBALL_TIMEOUT_S + 1.0,
            "10",
        ):
            with self.subTest(bad_timeout=bad_timeout):
                self.assertFalse(
                    build_vm_writer_tarball(
                        self.repo,
                        self.commit1,
                        dest,
                        timeout_s=bad_timeout,  # type: ignore[arg-type]
                    )
                )
                self.assertFalse(os.path.lexists(dest))

        for bad_pin in ("", "   ", " HEAD", "HEAD ", "-n", "--output=x", "HEAD\n", None, 1):
            with self.subTest(bad_pin=bad_pin):
                self.assertFalse(
                    build_vm_writer_tarball(
                        self.repo,
                        bad_pin,  # type: ignore[arg-type]
                        dest,
                    )
                )
                self.assertFalse(os.path.lexists(dest))

        # Non-git directory outside any repo and subdirectory inside repo (ceiling check).
        non_git = os.path.join(self.root, "not-a-repo")
        os.makedirs(non_git)
        self.assertFalse(build_vm_writer_tarball(non_git, self.commit1, dest))
        self.assertFalse(os.path.lexists(dest))

        sub_inside_repo = os.path.join(self.repo, "sub")
        self.assertFalse(build_vm_writer_tarball(sub_inside_repo, self.commit1, dest))
        self.assertFalse(os.path.lexists(dest))

        self._assert_no_temp_leftovers(self.out_dir)

    def test_repo_local_tar_command_config_not_executed_and_valid_tarball_built(
        self,
    ) -> None:
        canary = os.path.join(self.root, "tar-cmd-ran.canary")
        payload = f"printf 'pwned\\n' > '{canary}'; printf 'OWNED\\n' | gzip -nc"
        self._git(self.repo, "config", "tar.tar.gz.command", payload)
        self._git(self.repo, "config", "tar.tgz.command", payload)
        self._git(self.repo, "config", "tar.tar.command", payload)
        self._git(self.repo, "config", "tar.umask", "0777")
        self._git(self.repo, "config", "core.autocrlf", "true")

        dest = os.path.join(self.out_dir, "safe-from-tar-cmd.tar.gz")
        self.assertTrue(build_vm_writer_tarball(self.repo, self.commit1, dest))
        self.assertFalse(os.path.lexists(canary))
        self.assertTrue(os.path.isfile(dest))

        dirs, files = self._read_tar_members(dest)
        self.assertEqual(dirs, ["sub"])
        self.assertEqual(
            files,
            {
                "README.txt": b"commit-one\n",
                "sub/alpha.txt": b"alpha-v1\n",
            },
        )
        with tarfile.open(dest, "r:gz") as tf:
            by_name = {m.name: m for m in tf.getmembers()}
        self.assertEqual(by_name["README.txt"].mode, 0o644)
        self.assertEqual(by_name["sub"].mode, 0o755)
        self._assert_no_temp_leftovers(self.out_dir)

    def test_repo_local_attributes_do_not_drop_or_rewrite_members(self) -> None:
        info_attr = os.path.join(self.repo, ".git", "info", "attributes")
        os.makedirs(os.path.dirname(info_attr), exist_ok=True)

        # 1. .git/info/attributes export-ignore must not drop committed members.
        with open(info_attr, "w", encoding="utf-8") as fh:
            fh.write("README.txt export-ignore\n")

        dest_ignore = os.path.join(self.out_dir, "info-export-ignore.tar.gz")
        self.assertTrue(build_vm_writer_tarball(self.repo, self.commit1, dest_ignore))
        dirs1, files1 = self._read_tar_members(dest_ignore)
        self.assertEqual(dirs1, ["sub"])
        self.assertEqual(
            files1,
            {
                "README.txt": b"commit-one\n",
                "sub/alpha.txt": b"alpha-v1\n",
            },
        )

        # 2. .git/info/attributes export-subst must not rewrite committed blobs.
        raw_placeholder = b"id=$Format:%H$\n"
        self._write_repo_file("README.txt", raw_placeholder)
        self._git(self.repo, "add", "README.txt")
        self._git(self.repo, "commit", "-q", "-m", "commit with format placeholder")
        commit_subst = self._git(self.repo, "rev-parse", "HEAD").strip()

        with open(info_attr, "w", encoding="utf-8") as fh:
            fh.write("README.txt export-subst\n")

        dest_subst = os.path.join(self.out_dir, "info-export-subst.tar.gz")
        self.assertTrue(build_vm_writer_tarball(self.repo, commit_subst, dest_subst))
        dirs2, files2 = self._read_tar_members(dest_subst)
        self.assertEqual(dirs2, ["sub"])
        self.assertEqual(
            files2,
            {
                "README.txt": raw_placeholder,
                "sub/beta.txt": b"beta-v2\n",
            },
        )

        # 3. Repo-local core.attributesFile must not drop or rewrite members.
        os.unlink(info_attr)
        ext_attr = os.path.join(self.root, "repo-local-attributes")
        with open(ext_attr, "w", encoding="utf-8") as fh:
            fh.write("README.txt export-subst\nsub/beta.txt export-ignore\n")
        self._git(self.repo, "config", "core.attributesFile", ext_attr)

        dest_cfg_attr = os.path.join(self.out_dir, "config-attributes.tar.gz")
        self.assertTrue(build_vm_writer_tarball(self.repo, commit_subst, dest_cfg_attr))
        dirs3, files3 = self._read_tar_members(dest_cfg_attr)
        self.assertEqual(dirs3, ["sub"])
        self.assertEqual(
            files3,
            {
                "README.txt": raw_placeholder,
                "sub/beta.txt": b"beta-v2\n",
            },
        )

        # 4. Committed .gitattributes also must not drop or rewrite exact blobs.
        gitattr_bytes = b"README.txt export-subst\nsub/beta.txt export-ignore\n"
        self._write_repo_file(".gitattributes", gitattr_bytes)
        self._git(self.repo, "add", ".gitattributes")
        self._git(self.repo, "commit", "-q", "-m", "commit gitattributes")
        commit_gitattr = self._git(self.repo, "rev-parse", "HEAD").strip()

        dest_tree_attr = os.path.join(self.out_dir, "tree-gitattributes.tar.gz")
        self.assertTrue(
            build_vm_writer_tarball(self.repo, commit_gitattr, dest_tree_attr)
        )
        dirs4, files4 = self._read_tar_members(dest_tree_attr)
        self.assertEqual(dirs4, ["sub"])
        self.assertEqual(
            files4,
            {
                ".gitattributes": gitattr_bytes,
                "README.txt": raw_placeholder,
                "sub/beta.txt": b"beta-v2\n",
            },
        )
        self._assert_no_temp_leftovers(self.out_dir)

    def test_git_tree_replace_object_does_not_change_archive(self) -> None:
        tree1 = self._git(self.repo, "rev-parse", f"{self.commit1}^{{tree}}").strip()
        tree2 = self._git(self.repo, "rev-parse", f"{self.commit2}^{{tree}}").strip()
        self._git(self.repo, "replace", tree1, tree2)

        dest = os.path.join(self.out_dir, "replace-tree.tar.gz")
        self.assertTrue(build_vm_writer_tarball(self.repo, self.commit1, dest))
        dirs, files = self._read_tar_members(dest)
        self.assertEqual(dirs, ["sub"])
        self.assertEqual(
            files,
            {
                "README.txt": b"commit-one\n",
                "sub/alpha.txt": b"alpha-v1\n",
            },
        )
        self._assert_no_temp_leftovers(self.out_dir)

    def test_archives_executable_symlink_empty_file_duplicate_blobs_and_empty_commit(
        self,
    ) -> None:
        exec_path = os.path.join(self.repo, "bin", "run.sh")
        os.makedirs(os.path.dirname(exec_path), exist_ok=True)
        with open(exec_path, "wb") as fh:
            fh.write(b"#!/bin/sh\necho ok\n")
        os.chmod(exec_path, 0o755)
        os.symlink("README.txt", os.path.join(self.repo, "link-readme"))
        self._write_repo_file("empty.dat", b"")
        self._write_repo_file("dup-a.txt", b"identical-payload\n")
        self._write_repo_file("dup-b.txt", b"identical-payload\n")
        self._git(
            self.repo,
            "add",
            "bin/run.sh",
            "link-readme",
            "empty.dat",
            "dup-a.txt",
            "dup-b.txt",
        )
        self._git(self.repo, "commit", "-q", "-m", "special modes")
        special_commit = self._git(self.repo, "rev-parse", "HEAD").strip()

        dest_special = os.path.join(self.out_dir, "special.tar.gz")
        self.assertTrue(
            build_vm_writer_tarball(self.repo, special_commit, dest_special)
        )
        with tarfile.open(dest_special, "r:gz") as tf:
            members = {m.name: m for m in tf.getmembers()}
            self.assertIn("bin", members)
            self.assertTrue(members["bin"].isdir())
            self.assertEqual(members["bin/run.sh"].mode, 0o755)
            self.assertEqual(members["dup-a.txt"].mode, 0o644)
            self.assertTrue(members["link-readme"].issym())
            self.assertEqual(members["link-readme"].linkname, "README.txt")
            for name, expected in (
                ("bin/run.sh", b"#!/bin/sh\necho ok\n"),
                ("empty.dat", b""),
                ("dup-a.txt", b"identical-payload\n"),
                ("dup-b.txt", b"identical-payload\n"),
            ):
                fh = tf.extractfile(members[name])
                self.assertIsNotNone(fh)
                assert fh is not None
                self.assertEqual(fh.read(), expected)

        # Empty root commit produces a valid empty gzip tarball.
        empty_repo = os.path.join(self.root, "empty-repo")
        os.makedirs(empty_repo)
        self._git(empty_repo, "init", "-q")
        self._git(empty_repo, "commit", "-q", "--allow-empty", "-m", "empty root")
        empty_commit = self._git(empty_repo, "rev-parse", "HEAD").strip()
        dest_empty = os.path.join(self.out_dir, "empty-commit.tar.gz")
        self.assertTrue(build_vm_writer_tarball(empty_repo, empty_commit, dest_empty))
        with tarfile.open(dest_empty, "r:gz") as tf:
            self.assertEqual(tf.getmembers(), [])
        self._assert_no_temp_leftovers(self.out_dir)

    def test_cat_file_batch_errors_leave_no_dest(self) -> None:
        real_git = subprocess.run(
            ["/bin/sh", "-c", "command -v git"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        readme_oid = self._git(
            self.repo, "rev-parse", f"{self.commit1}:README.txt"
        ).strip()

        cases = (
            (
                "missing-blob",
                f'printf "%s missing\\n" "{readme_oid}"\nexit 0\n',
            ),
            (
                "truncated-blob",
                f'printf "%s blob 100\\nshort" "{readme_oid}"\nexit 0\n',
            ),
            (
                "batch-nonzero",
                (
                    f'"{real_git}" "$@"\n'
                    "exit 1\n"
                ),
            ),
        )
        for label, batch_body in cases:
            with self.subTest(label=label):
                fake_dir = self._make_fake_git_dir(
                    f"fake-git-{label}",
                    (
                        'is_batch=0\n'
                        'for arg in "$@"; do\n'
                        '  if [ "$arg" = "--batch" ]; then is_batch=1; fi\n'
                        'done\n'
                        'if [ "$is_batch" -eq 1 ]; then\n'
                        f"{batch_body}"
                        'fi\n'
                        f'exec "{real_git}" "$@"\n'
                    ),
                )
                dest = os.path.join(self.out_dir, f"{label}.tar.gz")
                with mock.patch.dict(os.environ, {"PATH": fake_dir}, clear=False):
                    self.assertFalse(
                        build_vm_writer_tarball(self.repo, self.commit1, dest)
                    )
                self.assertFalse(os.path.lexists(dest))
        self._assert_no_temp_leftovers(self.out_dir)


if __name__ == "__main__":
    unittest.main()
