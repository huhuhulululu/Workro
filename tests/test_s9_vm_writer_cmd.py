"""Tests for src/workro/vm_writer_cmd.py (Sprint-9 VM writer suite & tarball helpers)."""

from __future__ import annotations

import ast
import importlib.util
import io
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest import mock

from workro.vm_writer_cmd import (
    DEFAULT_TARBALL_TIMEOUT_S,
    MAX_TARBALL_TIMEOUT_S,
    build_vm_writer_suite_cmd,
    build_vm_writer_tarball,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIM_PATH = REPO_ROOT / "scripts" / "vm" / "keyless_entry.py"
HELPER_PATH = REPO_ROOT / "src" / "workro" / "vm_writer_cmd.py"


def _has_tarfile_data_filter(exe: str | None) -> bool:
    if not exe:
        return False
    try:
        proc = subprocess.run(
            [
                exe,
                "-I",
                "-B",
                "-c",
                "import sys, tarfile; sys.exit(0 if hasattr(tarfile, 'data_filter') else 1)",
            ],
            capture_output=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def _find_vm_python() -> str:
    candidates = [
        sys.executable,
        *(shutil.which(name) for name in ("python3.14", "python3.13", "python3.12", "python3.11", "python3.10", "python3")),
    ]
    for cand in candidates:
        if cand and _has_tarfile_data_filter(cand):
            return cand
    return sys.executable


VM_PYTHON = _find_vm_python()


def _load_keyless_entry_module():
    spec = importlib.util.spec_from_file_location("workro_s9_keyless_entry_mod", str(SHIM_PATH))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_synthetic_tar(path: Path, files: dict[str, bytes] | None = None) -> Path:
    items = files if files is not None else {"hello.txt": b"hello-from-tar\n"}
    with tarfile.open(path, "w") as tf:
        for name, data in items.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    return path


class BuildVmWriterSuiteCmdTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-s9-vm-suite-cmd-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.home_dir = self.root / "home"
        self.tmp_dir = self.root / "tmp"
        self.work_dir = self.root / "work"
        for d in (self.home_dir, self.tmp_dir, self.work_dir):
            d.mkdir(mode=0o700)
        self.base_env = {
            "PATH": os.environ.get("PATH") or os.defpath,
            "HOME": str(self.home_dir),
            "TMPDIR": str(self.tmp_dir),
            "LANG": "C",
            "LC_ALL": "C",
        }

    def _run_bash(self, script: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", "-c", script],
            cwd=str(self.work_dir),
            env=self.base_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def _run_sh(self, script: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["sh", "-c", script],
            cwd=str(self.work_dir),
            env=self.base_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def _run_remote_extract(
        self,
        tar_path: Path,
        suite_cmd: str,
        remote_py: str,
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [VM_PYTHON, "-I", "-B", "-c", remote_py, str(tar_path), suite_cmd],
            cwd=str(self.work_dir),
            env=self.base_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def test_rejects_empty_non_str_blank_nul_and_newline(self) -> None:
        bad_cases = (
            ("empty_list", []),
            ("empty_tuple", ()),
            ("raw_str", "true"),
            ("raw_bytes", b"true"),
            ("none_container", None),
            ("int_container", 42),
            ("set_container", {"true"}),
            ("dict_container", {"cmd": "true"}),
            ("none_item", [None]),
            ("int_item", [123]),
            ("bool_item", [True]),
            ("bytes_item", [b"true"]),
            ("list_item", [["true"]]),
            ("second_non_str", ["true", 7]),
            ("empty_str_item", [""]),
            ("spaces_only", ["   "]),
            ("tab_only", ["\t"]),
            ("mixed_whitespace", [" \t\v\f "]),
            ("second_blank", ["true", "   "]),
            ("nul_at_end", ["true\x00"]),
            ("nul_at_start", ["\x00true"]),
            ("nul_in_middle", ["echo a\x00b"]),
            ("second_nul", ["true", "echo a\x00b"]),
            ("lf_middle", ["true\nfalse"]),
            ("lf_trailing", ["true\n"]),
            ("lf_leading", ["\ntrue"]),
            ("cr_trailing", ["true\r"]),
            ("crlf_middle", ["true\r\nfalse"]),
            ("second_newline", ["true", "echo hi\n"]),
        )
        for label, bad_input in bad_cases:
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    build_vm_writer_suite_cmd(bad_input)  # type: ignore[arg-type]

    def test_script_keeps_each_command_on_own_line_without_paren_and_and(self) -> None:
        cmds = ['python3 -c "print(42)" # smoke check', "true"]
        snapshot = list(cmds)
        script = build_vm_writer_suite_cmd(cmds)
        self.assertEqual(cmds, snapshot)
        self.assertIsInstance(script, str)
        self.assertNotIn(") && (", script)
        lines = script.splitlines()
        for cmd in cmds:
            self.assertIn(cmd, lines)
            self.assertNotIn(f"({cmd})", script)

    def test_bash_ordered_execution_and_trailing_comment(self) -> None:
        # Exact example from the specification.
        script_spec = build_vm_writer_suite_cmd(
            ['python3 -c "print(42)" # smoke check', "true"]
        )
        res_spec = self._run_bash(script_spec)
        self.assertEqual(res_spec.returncode, 0, res_spec.stderr)
        self.assertEqual(res_spec.stdout, "42\n")

        # Verify the command following a trailing comment actually runs in order.
        script_after = build_vm_writer_suite_cmd(
            [
                'python3 -c "print(42)" # smoke check',
                "printf 'second-ran\\n'",
                "printf 'third-ran\\n' # final comment",
            ]
        )
        res_after = self._run_bash(script_after)
        self.assertEqual(res_after.returncode, 0, res_after.stderr)
        self.assertEqual(res_after.stdout.splitlines(), ["42", "second-ran", "third-ran"])

    def test_bash_fail_fast_stops_and_preserves_real_exit_code(self) -> None:
        for code in (1, 7, 42):
            with self.subTest(exit_code=code):
                marker = self.work_dir / f"ran-after-{code}.marker"
                script = build_vm_writer_suite_cmd(
                    [
                        f'python3 -I -B -c "import sys; sys.exit({code})" # fail with {code}',
                        f"printf 'nope\\n' > {shlex.quote(str(marker))}",
                    ]
                )
                res = self._run_bash(script)
                self.assertEqual(res.returncode, code, res.stderr)
                self.assertFalse(marker.exists())

        # Middle command failure runs command 1, stops at command 2, skips command 3.
        mid_marker = self.work_dir / "mid-third.marker"
        mid_script = build_vm_writer_suite_cmd(
            [
                "printf 'step-1\\n'",
                "sh -c 'exit 19'",
                f"printf 'step-3\\n' > {shlex.quote(str(mid_marker))}",
            ]
        )
        res_mid = self._run_bash(mid_script)
        self.assertEqual(res_mid.returncode, 19, res_mid.stderr)
        self.assertEqual(res_mid.stdout, "step-1\n")
        self.assertFalse(mid_marker.exists())

        # Negative cases that break naive `set -e` alone: AND-OR list, negated pipeline, and `set +e`.
        for label, failing_cmd in (
            ("and_or_list", "false && true"),
            ("negated_pipeline", "! true"),
            ("set_plus_e", "set +e; false"),
        ):
            with self.subTest(case=label):
                script = build_vm_writer_suite_cmd([failing_cmd, "printf 'MUST_NOT_RUN\\n'"])
                res = self._run_bash(script)
                self.assertEqual(res.returncode, 1, res.stderr)
                self.assertNotIn("MUST_NOT_RUN", res.stdout)

    def test_remote_extract_and_run_py_ordered_comment_and_exit_codes(self) -> None:
        keyless = _load_keyless_entry_module()
        remote_py = keyless._REMOTE_EXTRACT_AND_RUN_PY

        # 1. Trailing comment + reading extracted synthetic tar + `true`.
        tar_ok = _make_synthetic_tar(
            self.root / "synthetic-ok.tar",
            {"fixture.txt": b"from-synthetic-tar\n"},
        )
        suite_ok = build_vm_writer_suite_cmd(
            [
                'python3 -c "print(42)" # smoke check',
                "cat fixture.txt",
                "true",
            ]
        )
        res_ok = self._run_remote_extract(tar_ok, suite_ok, remote_py)
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        self.assertEqual(res_ok.stdout.splitlines(), ["42", "from-synthetic-tar"])

        # 2. First command fails with custom exit code + trailing comment: stops before second.
        tar_fail_first = _make_synthetic_tar(self.root / "synthetic-fail1.tar")
        suite_fail_first = build_vm_writer_suite_cmd(
            [
                'python3 -I -B -c "import sys; sys.exit(29)" # first fails',
                "printf 'SECOND_RAN\\n'",
            ]
        )
        res_fail1 = self._run_remote_extract(tar_fail_first, suite_fail_first, remote_py)
        self.assertEqual(res_fail1.returncode, 29, res_fail1.stderr)
        self.assertNotIn("SECOND_RAN", res_fail1.stdout)

        # 3. Second command fails: first runs, third is skipped, exact exit code returned.
        tar_fail_mid = _make_synthetic_tar(
            self.root / "synthetic-fail2.tar",
            {"step.txt": b"step-one-ok\n"},
        )
        suite_fail_mid = build_vm_writer_suite_cmd(
            [
                "cat step.txt # read tar file",
                "sh -c 'exit 13'",
                "printf 'THIRD_RAN\\n'",
            ]
        )
        res_fail2 = self._run_remote_extract(tar_fail_mid, suite_fail_mid, remote_py)
        self.assertEqual(res_fail2.returncode, 13, res_fail2.stderr)
        self.assertEqual(res_fail2.stdout, "step-one-ok\n")
        self.assertNotIn("THIRD_RAN", res_fail2.stdout)

    def test_command_isolation_prevents_exec_exit_and_shell_state_hijack(self) -> None:
        keyless = _load_keyless_entry_module()
        remote_py = keyless._REMOTE_EXTRACT_AND_RUN_PY

        # `exec true` must not replace the suite shell; subsequent commands still run.
        exec_ok_script = build_vm_writer_suite_cmd(["exec true", "echo second"])
        for label, runner in (("bash", self._run_bash), ("sh", self._run_sh)):
            with self.subTest(case="exec_true", shell=label):
                res = runner(exec_ok_script)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout, "second\n")
        tar_exec = _make_synthetic_tar(self.root / "synthetic-exec.tar")
        res_remote = self._run_remote_extract(tar_exec, exec_ok_script, remote_py)
        self.assertEqual(res_remote.returncode, 0, res_remote.stderr)
        self.assertEqual(res_remote.stdout, "second\n")

        # `exec false`, `exit 0`, `exit 17`, and `readonly __workro_rc` stay isolated.
        for label, cmds, expected_rc, expected_out in (
            ("exec_false", ["exec false", "echo second"], 1, ""),
            ("exit_zero", ["exit 0", "echo second"], 0, "second\n"),
            ("exit_nonzero", ["exit 17", "echo second"], 17, ""),
            ("readonly_guard_var", ["readonly __workro_rc=0; false", "echo second"], 1, ""),
        ):
            script = build_vm_writer_suite_cmd(cmds)
            for shell_name, runner in (("bash", self._run_bash), ("sh", self._run_sh)):
                with self.subTest(case=label, shell=shell_name):
                    res = runner(script)
                    self.assertEqual(res.returncode, expected_rc, res.stderr)
                    self.assertEqual(res.stdout, expected_out)

    def test_lexical_isolation_for_trailing_backslash_open_heredoc_and_delimiter_collision(self) -> None:
        keyless = _load_keyless_entry_module()
        remote_py = keyless._REMOTE_EXTRACT_AND_RUN_PY

        # Trailing backslash must not join the command onto the fail-fast guard.
        bs_fail_script = build_vm_writer_suite_cmd(["false \\", "printf 'SECOND\\n'"])
        for shell_name, runner in (("sh", self._run_sh), ("bash", self._run_bash)):
            with self.subTest(case="trailing_backslash_fail", shell=shell_name):
                res = runner(bs_fail_script)
                self.assertEqual(res.returncode, 1, res.stderr)
                self.assertEqual(res.stdout, "")
        tar_bs = _make_synthetic_tar(self.root / "synthetic-bs.tar")
        res_bs_remote = self._run_remote_extract(tar_bs, bs_fail_script, remote_py)
        self.assertEqual(res_bs_remote.returncode, 1, res_bs_remote.stderr)
        self.assertEqual(res_bs_remote.stdout, "")

        bs_ok_script = build_vm_writer_suite_cmd(["true \\", "printf 'AFTER_BS\\n'"])
        for shell_name, runner in (("sh", self._run_sh), ("bash", self._run_bash)):
            with self.subTest(case="trailing_backslash_ok", shell=shell_name):
                res = runner(bs_ok_script)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout, "AFTER_BS\n")

        # Open heredoc in an earlier command must not swallow later commands or guards.
        heredoc_script = build_vm_writer_suite_cmd(
            ["cat <<EOF", "false", "EOF", "printf 'AFTER\\n'"]
        )
        for shell_name, runner in (("sh", self._run_sh), ("bash", self._run_bash)):
            with self.subTest(case="open_heredoc", shell=shell_name):
                res = runner(heredoc_script)
                self.assertEqual(res.returncode, 1)
                self.assertEqual(res.stdout, "")
        tar_hd = _make_synthetic_tar(self.root / "synthetic-hd.tar")
        res_hd_remote = self._run_remote_extract(tar_hd, heredoc_script, remote_py)
        self.assertEqual(res_hd_remote.returncode, 1)
        self.assertEqual(res_hd_remote.stdout, "")

        # Unclosed quote fails fast and does not eat later commands.
        quote_script = build_vm_writer_suite_cmd(["echo 'unclosed", "printf 'AFTER\\n'"])
        for shell_name, runner in (("sh", self._run_sh), ("bash", self._run_bash)):
            with self.subTest(case="unclosed_quote", shell=shell_name):
                res = runner(quote_script)
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(res.stdout, "")

        # Command containing default heredoc delimiter text executes verbatim.
        delim_script = build_vm_writer_suite_cmd(
            ["printf '%s\\n' '__WORKRO_CMD_0__'", "true"]
        )
        for shell_name, runner in (("sh", self._run_sh), ("bash", self._run_bash)):
            with self.subTest(case="delim_collision", shell=shell_name):
                res = runner(delim_script)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout, "__WORKRO_CMD_0__\n")


class BuildVmWriterTarballTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-s9-vm-tarball-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.home_dir = self.root / "home"
        self.tmp_dir = self.root / "tmp"
        self.out_dir = self.root / "out"
        for d in (self.home_dir, self.tmp_dir, self.out_dir):
            d.mkdir(mode=0o700)
        self.git_env = {
            "PATH": os.environ.get("PATH") or os.defpath,
            "HOME": str(self.home_dir),
            "TMPDIR": str(self.tmp_dir),
            "GIT_AUTHOR_NAME": "Workro Test",
            "GIT_AUTHOR_EMAIL": "workro-test.invalid",
            "GIT_COMMITTER_NAME": "Workro Test",
            "GIT_COMMITTER_EMAIL": "workro-test.invalid",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "LANG": "C",
            "LC_ALL": "C",
        }

    def _git(self, repo: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            env=self.git_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
        return proc.stdout.strip()

    def _create_repo(self, name: str = "repo") -> tuple[Path, str, str]:
        repo = self.root / name
        repo.mkdir()
        self._git(repo, "init", "-q")
        (repo / "base.txt").write_text("v1\n", encoding="utf-8")
        (repo / "sub").mkdir()
        (repo / "sub" / "nested.txt").write_text("nested-v1\n", encoding="utf-8")
        self._git(repo, "add", "base.txt", "sub/nested.txt")
        self._git(repo, "commit", "-q", "-m", "base commit")
        sha1 = self._git(repo, "rev-parse", "HEAD")

        (repo / "base.txt").write_text("v2\n", encoding="utf-8")
        (repo / "later.txt").write_text("later\n", encoding="utf-8")
        self._git(repo, "add", "base.txt", "later.txt")
        self._git(repo, "commit", "-q", "-m", "second commit")
        sha2 = self._git(repo, "rev-parse", "HEAD")

        # Leave uncommitted and untracked edits in the working tree.
        (repo / "base.txt").write_text("dirty\n", encoding="utf-8")
        (repo / "untracked.txt").write_text("untracked\n", encoding="utf-8")
        return repo, sha1, sha2

    def test_tarball_success_archives_exact_pinned_base_and_integrates_with_keyless_entry(self) -> None:
        repo, sha1, _ = self._create_repo()

        # Exercise symlinked repo and destination parents (macOS /var -> /private/var shape).
        repo_link = self.root / "repo-link"
        out_link = self.root / "out-link"
        repo_link.symlink_to(repo, target_is_directory=True)
        out_link.symlink_to(self.out_dir, target_is_directory=True)

        dest = out_link / "pinned-base.tar.gz"
        ok = build_vm_writer_tarball(repo_link, sha1, dest)
        self.assertTrue(ok)
        self.assertTrue(dest.is_file())
        self.assertEqual(dest.read_bytes()[:2], b"\x1f\x8b")
        # Only the final destination file should exist in out_dir (no temp leftovers).
        self.assertEqual(sorted(p.name for p in self.out_dir.iterdir()), ["pinned-base.tar.gz"])

        with tarfile.open(dest, "r:gz") as tf:
            members = {
                m.name: tf.extractfile(m).read()
                for m in tf.getmembers()
                if m.isfile()
            }
        self.assertEqual(
            members,
            {
                "base.txt": b"v1\n",
                "sub/nested.txt": b"nested-v1\n",
            },
        )
        self.assertNotIn("later.txt", members)
        self.assertNotIn("untracked.txt", members)

        # Validate compatibility with keyless_entry._validate_tar_stream and _REMOTE_EXTRACT_AND_RUN_PY.
        keyless = _load_keyless_entry_module()
        with open(dest, "rb") as fh:
            self.assertTrue(keyless._validate_tar_stream(fh, time.monotonic() + 30.0))

        suite_cmd = build_vm_writer_suite_cmd(
            [
                "cat base.txt # check pinned v1",
                "cat sub/nested.txt",
                "test ! -e later.txt && test ! -e untracked.txt",
            ]
        )
        proc = subprocess.run(
            [VM_PYTHON, "-I", "-B", "-c", keyless._REMOTE_EXTRACT_AND_RUN_PY, str(dest), suite_cmd],
            cwd=str(self.root),
            env={
                "PATH": os.environ.get("PATH") or os.defpath,
                "HOME": str(self.home_dir),
                "TMPDIR": str(self.tmp_dir),
                "LANG": "C",
                "LC_ALL": "C",
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), ["v1", "nested-v1"])

    def test_missing_commit_returns_false_and_leaves_no_partial_file(self) -> None:
        repo, _, _ = self._create_repo()
        for label, missing_ref in (
            ("all_zeros", "0" * 40),
            ("absent_hex", "deadbeef" * 5),
            ("absent_ref", "refs/heads/does-not-exist"),
        ):
            with self.subTest(case=label):
                dest = self.out_dir / f"missing-{label}.tar.gz"
                ok = build_vm_writer_tarball(repo, missing_ref, dest)
                self.assertFalse(ok)
                self.assertFalse(dest.exists())
                self.assertEqual(list(self.out_dir.iterdir()), [])

    def test_tree_id_without_commit_returns_false_and_leaves_no_destination(self) -> None:
        repo = self.root / "tree-only-repo"
        repo.mkdir()
        self._git(repo, "init", "-q")
        (repo / "staged.txt").write_text("staged-only\n", encoding="utf-8")
        self._git(repo, "add", "staged.txt")
        tree_id = self._git(repo, "write-tree")
        self.assertEqual(self._git(repo, "cat-file", "-t", tree_id), "tree")

        dest = self.out_dir / "tree-only.tar.gz"
        self.assertFalse(build_vm_writer_tarball(repo, tree_id, dest))
        self.assertFalse(dest.exists())
        self.assertEqual(list(self.out_dir.iterdir()), [])

    def test_resolved_full_commit_id_is_archived(self) -> None:
        repo, sha1, _ = self._create_repo(name="resolve-repo")
        self._git(repo, "tag", "pinned", sha1)
        archive_argvs: list[list] = []
        real_run = subprocess.run

        def spy(argv, **kwargs):
            if "archive" in argv:
                archive_argvs.append(list(argv))
            return real_run(argv, **kwargs)

        dest = self.out_dir / "short.tar.gz"
        with mock.patch("workro.vm_writer_cmd.subprocess.run", side_effect=spy):
            self.assertTrue(build_vm_writer_tarball(repo, "pinned", dest))
        self.assertEqual(len(archive_argvs), 1)
        self.assertEqual(archive_argvs[0][-1], sha1)

    def test_git_failure_partial_output_timeout_and_invalid_args_leave_no_partial_file(self) -> None:
        repo, sha1, _ = self._create_repo()

        # Non-git directory nested inside a git repo must fail (ceiling isolation).
        nested_non_git = repo / "plain-subdir"
        nested_non_git.mkdir()
        dest_nested = self.out_dir / "nested.tar.gz"
        self.assertFalse(build_vm_writer_tarball(nested_non_git, sha1, dest_nested))
        self.assertFalse(dest_nested.exists())
        self.assertEqual(list(self.out_dir.iterdir()), [])

        # Missing repo directory and invalid arguments return False without raising.
        invalid_cases = (
            ("missing_repo", self.root / "no-such-repo", sha1, self.out_dir / "a.tar.gz", DEFAULT_TARBALL_TIMEOUT_S),
            ("missing_dest_parent", repo, sha1, self.root / "no-such-dir" / "a.tar.gz", DEFAULT_TARBALL_TIMEOUT_S),
            ("dest_is_dir", repo, sha1, self.out_dir, DEFAULT_TARBALL_TIMEOUT_S),
            ("dest_trailing_slash", repo, sha1, str(self.out_dir / "a.tar.gz") + os.sep, DEFAULT_TARBALL_TIMEOUT_S),
            ("empty_pinned", repo, "", self.out_dir / "a.tar.gz", DEFAULT_TARBALL_TIMEOUT_S),
            ("whitespace_pinned", repo, "HEAD ", self.out_dir / "a.tar.gz", DEFAULT_TARBALL_TIMEOUT_S),
            ("nul_pinned", repo, sha1 + "\x00", self.out_dir / "a.tar.gz", DEFAULT_TARBALL_TIMEOUT_S),
            ("newline_pinned", repo, sha1 + "\n", self.out_dir / "a.tar.gz", DEFAULT_TARBALL_TIMEOUT_S),
            ("non_str_pinned", repo, None, self.out_dir / "a.tar.gz", DEFAULT_TARBALL_TIMEOUT_S),
            ("zero_timeout", repo, sha1, self.out_dir / "a.tar.gz", 0),
            ("negative_timeout", repo, sha1, self.out_dir / "a.tar.gz", -5.0),
            ("bool_timeout", repo, sha1, self.out_dir / "a.tar.gz", True),
            ("inf_timeout", repo, sha1, self.out_dir / "a.tar.gz", float("inf")),
            ("too_large_timeout", repo, sha1, self.out_dir / "a.tar.gz", MAX_TARBALL_TIMEOUT_S + 1.0),
        )
        for label, b_repo, p_base, d_tar, tout in invalid_cases:
            with self.subTest(case=label):
                self.assertFalse(build_vm_writer_tarball(b_repo, p_base, d_tar, timeout_s=tout))  # type: ignore[arg-type]
        self.assertEqual(list(self.out_dir.iterdir()), [])

        # Option-injection pinned_base must be rejected before invoking git.
        with mock.patch("workro.vm_writer_cmd.subprocess.run") as mock_run:
            dest_opt = self.out_dir / "opt.tar.gz"
            self.assertFalse(build_vm_writer_tarball(repo, f"--output={dest_opt}", dest_opt))
            mock_run.assert_not_called()
        self.assertEqual(list(self.out_dir.iterdir()), [])

        # Simulated git failure that writes partial bytes to --output before exiting non-zero.
        dest_partial = self.out_dir / "partial.tar.gz"
        observed_calls: list[dict] = []
        real_run = subprocess.run

        def fake_partial_fail(argv, **kwargs):
            if "rev-parse" in argv:
                return real_run(argv, **kwargs)
            observed_calls.append({"argv": argv, "kwargs": kwargs})
            for arg in argv:
                if isinstance(arg, str) and arg.startswith("--output="):
                    Path(arg.split("=", 1)[1]).write_bytes(b"\x1f\x8bpartial-corrupt")
            return subprocess.CompletedProcess(argv, 128, b"", b"simulated failure")

        with mock.patch("workro.vm_writer_cmd.subprocess.run", side_effect=fake_partial_fail):
            self.assertFalse(build_vm_writer_tarball(repo, sha1, dest_partial))
        self.assertFalse(dest_partial.exists())
        self.assertEqual(list(self.out_dir.iterdir()), [])
        self.assertEqual(len(observed_calls), 1)
        call = observed_calls[0]
        self.assertIsInstance(call["argv"], list)
        self.assertEqual(call["argv"][0], "git")
        self.assertIn("archive", call["argv"])
        self.assertIn("--format=tar.gz", call["argv"])
        self.assertEqual(call["argv"][-1], sha1)
        self.assertIs(call["kwargs"]["shell"], False)
        self.assertGreater(call["kwargs"]["timeout"], 0)
        self.assertLessEqual(call["kwargs"]["timeout"], MAX_TARBALL_TIMEOUT_S)

        # Simulated TimeoutExpired returns False without raising and leaves no partial file.
        dest_to = self.out_dir / "timeout.tar.gz"

        def fake_timeout(argv, **kwargs):
            if "rev-parse" in argv:
                return real_run(argv, **kwargs)
            for arg in argv:
                if isinstance(arg, str) and arg.startswith("--output="):
                    Path(arg.split("=", 1)[1]).write_bytes(b"half-written")
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        with mock.patch("workro.vm_writer_cmd.subprocess.run", side_effect=fake_timeout):
            self.assertFalse(build_vm_writer_tarball(repo, sha1, dest_to, timeout_s=5.0))
        self.assertFalse(dest_to.exists())
        self.assertEqual(list(self.out_dir.iterdir()), [])

    def test_dest_symlink_parent_traversal_writes_resolved_target_and_preserves_sentinel(self) -> None:
        repo, sha1, _ = self._create_repo(name="symlink-dest-repo")
        target_out = self.root / "sym_out"
        target_sub = target_out / "sub"
        target_sub.mkdir(parents=True)
        link = self.root / "link"
        link.symlink_to(target_sub, target_is_directory=True)

        sentinel = self.root / "archive.gz"
        sentinel_bytes = b"sentinel-untouched\n"
        sentinel.write_bytes(sentinel_bytes)

        # POSIX path resolution resolves `link` -> `sym_out/sub`, then `..` -> `sym_out`.
        requested = self.root / "link" / ".." / "archive.gz"
        ok = build_vm_writer_tarball(repo, sha1, requested)
        self.assertTrue(ok)

        expected_archive = target_out / "archive.gz"
        self.assertTrue(expected_archive.is_file())
        self.assertEqual(sentinel.read_bytes(), sentinel_bytes)
        with tarfile.open(expected_archive, "r:gz") as tf:
            members = {
                m.name: tf.extractfile(m).read()
                for m in tf.getmembers()
                if m.isfile()
            }
        self.assertEqual(members["base.txt"], b"v1\n")
        self.assertNotIn("later.txt", members)

        # Non-existent or non-directory intermediate segments before `..` must fail without touching sentinel.
        plain_file = self.root / "not-a-dir"
        plain_file.write_text("file\n", encoding="utf-8")
        for bad_dest in (
            self.root / "missing-dir" / ".." / "archive.gz",
            plain_file / ".." / "archive.gz",
        ):
            with self.subTest(dest=str(bad_dest)):
                self.assertFalse(build_vm_writer_tarball(repo, sha1, bad_dest))
                self.assertEqual(sentinel.read_bytes(), sentinel_bytes)

        # Replacing an existing symlink destination must not overwrite its target file.
        dest_sym = self.out_dir / "dest-link.tar.gz"
        dest_sym.symlink_to(sentinel)
        self.assertTrue(build_vm_writer_tarball(repo, sha1, dest_sym))
        self.assertEqual(sentinel.read_bytes(), sentinel_bytes)
        self.assertFalse(dest_sym.is_symlink())
        self.assertTrue(dest_sym.is_file())

    def test_tarball_ignores_local_git_replace_refs(self) -> None:
        repo, sha_a, sha_b = self._create_repo(name="replace-ref-repo")
        self._git(repo, "replace", sha_a, sha_b)
        # Confirm local replace ref is active for plain git.
        self.assertEqual(self._git(repo, "show", f"{sha_a}:base.txt"), "v2")

        dest = self.out_dir / "no-replace-commit.tar.gz"
        self.assertTrue(build_vm_writer_tarball(repo, sha_a, dest))
        with tarfile.open(dest, "r:gz") as tf:
            members = {
                m.name: tf.extractfile(m).read()
                for m in tf.getmembers()
                if m.isfile()
            }
        self.assertEqual(members["base.txt"], b"v1\n")
        self.assertEqual(members["sub/nested.txt"], b"nested-v1\n")
        self.assertNotIn("later.txt", members)

        # Also verify blob-level replacement refs are ignored.
        blob_a = self._git(repo, "--no-replace-objects", "rev-parse", f"{sha_a}:base.txt")
        blob_b = self._git(repo, "--no-replace-objects", "rev-parse", f"{sha_b}:base.txt")
        self._git(repo, "replace", blob_a, blob_b)
        dest_blob = self.out_dir / "no-replace-blob.tar.gz"
        self.assertTrue(build_vm_writer_tarball(repo, sha_a, dest_blob))
        with tarfile.open(dest_blob, "r:gz") as tf:
            self.assertEqual(tf.extractfile("base.txt").read(), b"v1\n")

    def test_module_is_standalone_without_ledger_spec_or_breaker_imports(self) -> None:
        tree = ast.parse(HELPER_PATH.read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        for forbidden in ("workro", "ledger", "remote_dispatch", "vm_adapter", "plan_check", "dispatch"):
            self.assertFalse(
                any(name == forbidden or name.startswith(forbidden + ".") for name in imported),
                f"unexpected import matching {forbidden!r}: {sorted(imported)}",
            )


if __name__ == "__main__":
    unittest.main()
