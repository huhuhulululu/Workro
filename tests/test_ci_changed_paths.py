import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from scripts.ci import changed_paths, select_pr_tests


ROOT = Path(__file__).resolve().parents[1]
CHANGED_PATHS_SCRIPT = ROOT / "scripts/ci/changed_paths.py"


def _isolated_env(home_dir, extra=None):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home_dir),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Workro Test",
        "GIT_AUTHOR_EMAIL": "workro-test.invalid",
        "GIT_COMMITTER_NAME": "Workro Test",
        "GIT_COMMITTER_EMAIL": "workro-test.invalid",
    }
    if extra:
        env.update(extra)
    return env


def _write_tree(root, files):
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _run_git(root, env, *args):
    return subprocess.run(
        ["git", *args],
        cwd=root,
        env=env,
        capture_output=True,
        check=True,
    )


def _run_changed_paths_cli(data, *, cwd, runner_os=None):
    cmd = [sys.executable, "-I", "-B", str(CHANGED_PATHS_SCRIPT)]
    if runner_os is not None:
        cmd.extend(["--runner-os", runner_os])
    return subprocess.run(
        cmd,
        cwd=cwd,
        input=data,
        capture_output=True,
    )


class TestCIChangedPaths(unittest.TestCase):
    def test_rename_source_module_selects_old_and_new_importers_and_transitive_dependents(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(os.path.realpath(tmp))
            home = base / "home"
            home.mkdir()
            repo = base / "repo"
            repo.mkdir()
            env = _isolated_env(home)

            _write_tree(repo, {
                "src/workro/__init__.py": "",
                "src/workro/old_mod.py": "def compute():\n    return 42\n",
                "src/workro/old_facade.py": "from .old_mod import compute\n",
                "src/workro/other.py": "OTHER = 1\n",
                "tests/__init__.py": "",
                "tests/test_direct_old.py": "from workro import old_mod\n",
                "tests/test_via_facade.py": "from workro import old_facade\n",
                "tests/test_new_mod.py": "from workro import new_mod\n",
                "tests/test_unrelated.py": "from workro import other\n",
            })
            _run_git(repo, env, "init", "-q")
            _run_git(repo, env, "add", ".")
            _run_git(repo, env, "commit", "-q", "-m", "base")
            base_sha = _run_git(repo, env, "rev-parse", "HEAD").stdout.decode("ascii").strip()

            _run_git(repo, env, "mv", "src/workro/old_mod.py", "src/workro/new_mod.py")
            _run_git(repo, env, "commit", "-q", "-m", "rename source module")

            diff_bytes = _run_git(
                repo, env, "diff", "--name-status", "-z", "-M", f"{base_sha}...HEAD", "--"
            ).stdout
            self.assertIn(b"src/workro/old_mod.py\0src/workro/new_mod.py\0", diff_bytes)

            with mock.patch.object(
                select_pr_tests,
                "module_dependents",
                wraps=select_pr_tests.module_dependents,
            ) as spy:
                selected_api = changed_paths.select_tests_from_diff(diff_bytes, repo)
                self.assertGreaterEqual(spy.call_count, 1)

            expected = [
                "tests/test_direct_old.py",
                "tests/test_new_mod.py",
                "tests/test_via_facade.py",
            ]
            self.assertEqual(selected_api, expected)

            res = _run_changed_paths_cli(diff_bytes, cwd=repo)
            self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", errors="replace"))
            self.assertTrue(res.stdout.endswith(b"\0"))
            self.assertEqual(res.stdout.decode("utf-8").split("\0")[:-1], expected)

    def test_delete_source_module_selects_importers_and_helpers_without_emitting_deleted_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(os.path.realpath(tmp))
            home = base / "home"
            home.mkdir()
            repo = base / "repo"
            repo.mkdir()
            env = _isolated_env(home)

            _write_tree(repo, {
                "src/workro/__init__.py": "",
                "src/workro/gone_mod.py": "VALUE = 7\n",
                "src/workro/facade.py": "from . import gone_mod\n",
                "src/workro/keep.py": "KEEP = 1\n",
                "tests/__init__.py": "",
                "tests/_helpers_gone.py": "from workro import gone_mod\n",
                "tests/test_direct_gone.py": "import workro.gone_mod\n",
                "tests/test_via_helper.py": "from tests import _helpers_gone\n",
                "tests/test_via_facade.py": "from workro import facade\n",
                "tests/test_removed.py": "assert True\n",
                "tests/test_unrelated.py": "from workro import keep\n",
            })
            _run_git(repo, env, "init", "-q")
            _run_git(repo, env, "add", ".")
            _run_git(repo, env, "commit", "-q", "-m", "base")
            base_sha = _run_git(repo, env, "rev-parse", "HEAD").stdout.decode("ascii").strip()

            _run_git(repo, env, "rm", "-q", "src/workro/gone_mod.py", "tests/test_removed.py")
            _run_git(repo, env, "commit", "-q", "-m", "delete source module and test")

            diff_bytes = _run_git(
                repo, env, "diff", "--name-status", "-z", "-M", f"{base_sha}...HEAD", "--"
            ).stdout
            self.assertIn(b"D\0src/workro/gone_mod.py\0", diff_bytes)

            with mock.patch.object(
                select_pr_tests,
                "module_dependents",
                wraps=select_pr_tests.module_dependents,
            ) as spy:
                selected_api = changed_paths.select_tests_from_diff(diff_bytes, repo)
                self.assertGreaterEqual(spy.call_count, 1)

            expected = [
                "tests/test_direct_gone.py",
                "tests/test_via_facade.py",
                "tests/test_via_helper.py",
            ]
            self.assertEqual(selected_api, expected)

            res = _run_changed_paths_cli(diff_bytes, cwd=repo)
            self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", errors="replace"))
            self.assertEqual(res.stdout.decode("utf-8").split("\0")[:-1], expected)

    def test_deleted_and_renamed_scripts_and_bin_paths_select_referencing_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp))
            _write_tree(repo, {
                "scripts/lib/new_util.py": "FLAG = True\n",
                "bin/workro-new": "#!/bin/sh\n",
                "tests/__init__.py": "",
                "tests/_helpers_bin.py": 'TOOL = "bin/workro-old"\n',
                "tests/test_script_deleted.py": 'SCRIPT = "scripts/cloud/old-helper.sh"\n',
                "tests/test_script_py_old.py": "from scripts.lib import old_util\n",
                "tests/test_bin_helper_user.py": "from tests import _helpers_bin\n",
                "tests/test_unrelated.py": 'VALUE = "unrelated"\n',
            })
            diff_bytes = (
                b"D\0scripts/cloud/old-helper.sh\0"
                b"R100\0scripts/lib/old_util.py\0scripts/lib/new_util.py\0"
                b"R100\0bin/workro-old\0bin/workro-new\0"
            )
            res = _run_changed_paths_cli(diff_bytes, cwd=repo)
            self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", errors="replace"))
            self.assertEqual(
                res.stdout.decode("utf-8").split("\0")[:-1],
                [
                    "tests/test_bin_helper_user.py",
                    "tests/test_script_deleted.py",
                    "tests/test_script_py_old.py",
                ],
            )

    def test_macos_runner_os_filters_platform_sensitive_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp))
            _write_tree(repo, {
                "tests/__init__.py": "",
                "tests/test_pure_old.py": "from workro import old_mod\n",
                "tests/test_proc_old.py": "import subprocess\nfrom workro import old_mod\n",
            })
            diff_bytes = b"D\0src/workro/old_mod.py\0"
            res_linux = _run_changed_paths_cli(diff_bytes, cwd=repo, runner_os="Linux")
            self.assertEqual(res_linux.returncode, 0, res_linux.stderr.decode("utf-8", errors="replace"))
            self.assertEqual(
                res_linux.stdout.decode("utf-8").split("\0")[:-1],
                ["tests/test_proc_old.py", "tests/test_pure_old.py"],
            )

            res_macos = _run_changed_paths_cli(diff_bytes, cwd=repo, runner_os="macOS")
            self.assertEqual(res_macos.returncode, 0, res_macos.stderr.decode("utf-8", errors="replace"))
            self.assertEqual(
                res_macos.stdout.decode("utf-8").split("\0")[:-1],
                ["tests/test_proc_old.py"],
            )

    def test_malformed_and_truncated_status_entries_fail_closed(self):
        malformed_cases = [
            ("missing_trailing_nul_delete", b"D\0src/workro/a.py"),
            ("missing_trailing_nul_rename", b"R100\0src/workro/old.py\0src/workro/new.py"),
            ("truncated_delete_missing_path", b"D\0"),
            ("truncated_modify_missing_path", b"M\0"),
            ("truncated_rename_missing_both", b"R100\0"),
            ("truncated_rename_missing_new", b"R100\0src/workro/old.py\0"),
            ("truncated_copy_missing_new", b"C100\0src/workro/old.py\0"),
            ("valid_then_truncated_rename", b"D\0src/workro/a.py\0R100\0src/workro/old.py\0"),
            ("empty_status_token", b"\0"),
            ("unknown_status_letter", b"Z\0src/workro/a.py\0"),
            ("unmerged_status_letter", b"U\0src/workro/a.py\0"),
            ("unknown_x_status", b"X\0src/workro/a.py\0"),
            ("rename_without_score", b"R\0src/workro/a.py\0src/workro/b.py\0"),
            ("rename_score_over_100", b"R101\0src/workro/a.py\0src/workro/b.py\0"),
            ("rename_non_numeric_score", b"Rabc\0src/workro/a.py\0src/workro/b.py\0"),
            ("modify_score_over_100", b"M101\0src/workro/a.py\0"),
            ("name_only_format_instead_of_name_status", b"src/workro/a.py\0"),
            ("non_nul_tab_newline_format", b"M\tsrc/workro/a.py\n"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp))
            _write_tree(repo, {
                "tests/test_a.py": "from workro import a\n",
            })
            for label, payload in malformed_cases:
                with self.subTest(case=label):
                    with self.assertRaises(ValueError):
                        changed_paths.parse_name_status_z(payload)
                    res = _run_changed_paths_cli(payload, cwd=repo)
                    self.assertNotEqual(res.returncode, 0, f"expected failure for {label}")
                    self.assertEqual(res.stdout, b"", f"partial stdout emitted for {label}")
                    self.assertTrue(res.stderr.strip(), f"missing error message for {label}")

    def test_unsafe_paths_and_symlink_escapes_fail_closed(self):
        unsafe_cases = [
            ("empty_path", b"D\0\0"),
            ("parent_traversal", b"D\0../outside.py\0"),
            ("nested_parent_traversal", b"D\0src/../../outside.py\0"),
            ("absolute_path", b"D\0/etc/passwd\0"),
            ("dot_prefix", b"D\0./src/workro/a.py\0"),
            ("double_slash", b"D\0src//workro/a.py\0"),
            ("trailing_slash", b"D\0src/workro/\0"),
            ("backslash", b"D\0src\\workro\\a.py\0"),
            ("leading_dash_option", b"D\0-k\0"),
            ("embedded_newline", b"D\0src/workro/a.py\nextra\0"),
            ("rename_unsafe_old", b"R100\0../evil.py\0src/workro/new.py\0"),
            ("rename_unsafe_new", b"R100\0src/workro/old.py\0../evil.py\0"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(os.path.realpath(tmp))
            outside = base / "outside"
            outside.mkdir()
            (outside / "secret.py").write_text("SECRET = 1\n", encoding="utf-8")
            repo = base / "repo"
            repo.mkdir()
            _write_tree(repo, {"tests/test_ok.py": "assert True\n"})

            for label, payload in unsafe_cases:
                with self.subTest(case=label):
                    res = _run_changed_paths_cli(payload, cwd=repo)
                    self.assertNotEqual(res.returncode, 0, f"expected failure for {label}")
                    self.assertEqual(res.stdout, b"", f"partial stdout emitted for {label}")

            link_dir = repo / "src" / "workro"
            link_dir.mkdir(parents=True)
            os.symlink(str(outside), str(link_dir / "escaped"))
            res_escape = _run_changed_paths_cli(b"D\0src/workro/escaped/secret.py\0", cwd=repo)
            self.assertNotEqual(res_escape.returncode, 0)
            self.assertEqual(res_escape.stdout, b"")
            self.assertIn(b"escapes the repository", res_escape.stderr)


if __name__ == "__main__":
    unittest.main()
