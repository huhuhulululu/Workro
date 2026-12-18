import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from scripts.ci import changed_paths, select_pr_tests


ROOT = Path(__file__).resolve().parents[1]
CHANGED_PATHS_SCRIPT = ROOT / "scripts/ci/changed_paths.py"
SELECT_PR_TESTS_SCRIPT = ROOT / "scripts/ci/select_pr_tests.py"
WORKFLOW = ROOT / ".github/workflows/ci.yml"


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


def _extract_step_run(workflow_text, step_name):
    marker = f"      - name: {step_name}\n"
    self_split = workflow_text.split(marker, 1)
    if len(self_split) != 2:
        raise AssertionError(f"workflow step not found: {step_name}")
    step = self_split[1]
    run_block = step.split("        run: |\n", 1)[1].split("\n      - name:", 1)[0]
    return textwrap.dedent(run_block)


def _extract_step_env(workflow_text, step_name):
    marker = f"      - name: {step_name}\n"
    step = workflow_text.split(marker, 1)[1].split("\n      - name:", 1)[0]
    env_block = step.split("        env:\n", 1)[1].split("        run: |\n", 1)[0]
    env = {}
    for line in env_block.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, value = stripped.split(":", 1)
        env[key.strip()] = value.strip().strip('"')
    return env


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

    def test_workflow_pr_job_wires_changed_paths_for_rename_and_delete_and_fails_closed(self):
        workflow_text = WORKFLOW.read_text(encoding="utf-8")
        select_step_run = _extract_step_run(
            workflow_text,
            "Select PR tests for changed, deleted, and renamed paths",
        )
        pytest_step_run = _extract_step_run(
            workflow_text,
            "Run pytest suite (fail on skip)",
        )
        self.assertIn("git diff --name-status -z -M", select_step_run)
        self.assertIn("scripts/ci/changed_paths.py", select_step_run)
        self.assertIn("while IFS= read -r -d '' target", pytest_step_run)

        def run_pr_workflow(repo, env, base_sha, runner_temp):
            pytest_args_file = runner_temp / "pytest-args.txt"
            wrapper = textwrap.dedent("""
                python() {
                    if [[ "$1" == "scripts/ci/changed_paths.py" ]]; then
                        shift
                        "$TEST_PYTHON" -I -B "$TEST_CHANGED_PATHS" "$@"
                    elif [[ "$1" == "scripts/ci/select_pr_tests.py" ]]; then
                        "$TEST_PYTHON" -B "$TEST_SELECTOR" "$2" "$3" tests/test_fixed.py
                    elif [[ "$1" == "-m" && "$2" == "pytest" ]]; then
                        shift 2
                        junit=""
                        : > "$TEST_PYTEST_ARGS"
                        skip_next=0
                        for arg in "$@"; do
                            if [[ "$skip_next" -eq 1 ]]; then
                                skip_next=0
                                continue
                            fi
                            case "$arg" in
                                --junitxml=*) junit="${arg#--junitxml=}" ;;
                                -n|--dist) skip_next=1 ;;
                                -*) ;;
                                *) printf '%s\\n' "$arg" >> "$TEST_PYTEST_ARGS" ;;
                            esac
                        done
                        cat > "$junit" <<'XML'
<testsuite><testcase classname="stub" name="test_ok"/></testsuite>
XML
                    else
                        "$TEST_PYTHON" "$@"
                    fi
                }
            """)
            step_env = dict(
                env,
                GITHUB_EVENT_NAME="pull_request",
                RUNNER_OS="Linux",
                RUNNER_TEMP=str(runner_temp),
                CI_CHANGED_PATH_TESTS_LIST=str(runner_temp / "changed-path-tests"),
                PR_BASE_SHA=base_sha,
                TEST_PYTHON=sys.executable,
                TEST_CHANGED_PATHS=str(CHANGED_PATHS_SCRIPT),
                TEST_SELECTOR=str(SELECT_PR_TESTS_SCRIPT),
                TEST_PYTEST_ARGS=str(pytest_args_file),
            )
            step1 = subprocess.run(
                ["bash", "-c", wrapper + "\n" + select_step_run],
                cwd=repo,
                env=step_env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(step1.returncode, 0, step1.stdout + step1.stderr)
            step2 = subprocess.run(
                ["bash", "-c", wrapper + "\n" + pytest_step_run],
                cwd=repo,
                env=step_env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(step2.returncode, 0, step2.stdout + step2.stderr)
            return pytest_args_file.read_text(encoding="utf-8").splitlines()

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(os.path.realpath(tmp))
            home = base / "home"
            home.mkdir()
            runner_temp = base / "runner_temp"
            runner_temp.mkdir()
            repo = base / "repo"
            repo.mkdir()
            env = _isolated_env(home)

            _write_tree(repo, {
                "src/workro/__init__.py": "",
                "src/workro/alpha.py": "ALPHA = 1\n",
                "src/workro/beta.py": "BETA = 2\n",
                "tests/__init__.py": "",
                "tests/test_fixed.py": "assert True\n",
                "tests/test_alpha_user.py": "from workro import alpha\n",
                "tests/test_beta_user.py": "from workro import beta\n",
            })
            _run_git(repo, env, "init", "-q")
            _run_git(repo, env, "add", ".")
            _run_git(repo, env, "commit", "-q", "-m", "base")
            base_sha = _run_git(repo, env, "rev-parse", "HEAD").stdout.decode("ascii").strip()

            # 1) Rename alpha -> alpha_renamed
            _run_git(repo, env, "mv", "src/workro/alpha.py", "src/workro/alpha_renamed.py")
            _run_git(repo, env, "commit", "-q", "-m", "rename alpha")
            targets_after_rename = run_pr_workflow(repo, env, base_sha, runner_temp)
            self.assertIn("tests/test_alpha_user.py", targets_after_rename)
            self.assertEqual(len(targets_after_rename), len(set(targets_after_rename)))

            # 2) Delete beta
            _run_git(repo, env, "rm", "-q", "src/workro/beta.py")
            _run_git(repo, env, "commit", "-q", "-m", "delete beta")
            targets_after_delete = run_pr_workflow(repo, env, base_sha, runner_temp)
            self.assertIn("tests/test_beta_user.py", targets_after_delete)
            self.assertIn("tests/test_alpha_user.py", targets_after_delete)

            # 3) Fail closed when the changed-path list is missing
            missing_env = dict(
                env,
                GITHUB_EVENT_NAME="pull_request",
                RUNNER_OS="Linux",
                CI_CHANGED_PATH_TESTS_LIST=str(runner_temp / "does-not-exist"),
                PR_BASE_SHA=base_sha,
                TEST_PYTHON=sys.executable,
                TEST_SELECTOR=str(SELECT_PR_TESTS_SCRIPT),
            )
            stub_python = textwrap.dedent("""
                python() {
                    if [[ "$1" == "scripts/ci/select_pr_tests.py" ]]; then
                        "$TEST_PYTHON" -B "$TEST_SELECTOR" "$2" "$3" tests/test_fixed.py
                    else
                        return 1
                    fi
                }
            """)
            missing_res = subprocess.run(
                ["bash", "-c", stub_python + "\n" + pytest_step_run],
                cwd=repo,
                env=missing_env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(missing_res.returncode, 0)
            self.assertIn("missing changed-path test list", missing_res.stderr)

            # 4) Fail closed when the changed-path list has an unterminated record
            corrupt_file = runner_temp / "corrupt-tests"
            corrupt_file.write_bytes(b"tests/test_alpha_user.py")
            corrupt_env = dict(missing_env, CI_CHANGED_PATH_TESTS_LIST=str(corrupt_file))
            corrupt_res = subprocess.run(
                ["bash", "-c", stub_python + "\n" + pytest_step_run],
                cwd=repo,
                env=corrupt_env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(corrupt_res.returncode, 0)
            self.assertIn("unterminated target record", corrupt_res.stderr)

            # 5) Fail closed when git diff outputs malformed status record
            bad_git_wrapper = textwrap.dedent("""
                git() { printf 'R100\\0src/workro/only_one.py\\0'; }
                python() {
                    shift
                    "$TEST_PYTHON" -I -B "$TEST_CHANGED_PATHS" "$@"
                }
            """)
            bad_step1 = subprocess.run(
                ["bash", "-c", bad_git_wrapper + "\n" + select_step_run],
                cwd=repo,
                env=dict(
                    env,
                    RUNNER_OS="Linux",
                    RUNNER_TEMP=str(runner_temp),
                    PR_BASE_SHA=base_sha,
                    TEST_PYTHON=sys.executable,
                    TEST_CHANGED_PATHS=str(CHANGED_PATHS_SCRIPT),
                ),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad_step1.returncode, 0)
            self.assertIn("truncated", bad_step1.stderr)


    def test_workflow_pytest_step_does_not_leak_changed_path_list_env(self):
        workflow_text = WORKFLOW.read_text(encoding="utf-8")
        step_name = "Run pytest suite (fail on skip)"
        pytest_step_run = _extract_step_run(workflow_text, step_name)
        declared_env = _extract_step_env(workflow_text, step_name)
        recorder = textwrap.dedent("""
            git() { printf 'tests/test_fixed.py\\0'; }
            python() {
                {
                    printf 'CALL %s\\n' "$*"
                    env
                } >> "$TEST_PYTHON_ENV_LOG"
                if [[ "$1" == "scripts/ci/select_pr_tests.py" ]]; then
                    printf 'tests/test_fixed.py\\0'
                elif [[ "$1" == "-m" && "$2" == "pytest" ]]; then
                    shift 2
                    skip_next=0
                    for arg in "$@"; do
                        if [[ "$skip_next" -eq 1 ]]; then
                            skip_next=0
                            continue
                        fi
                        case "$arg" in
                            --junitxml=*) junit="${arg#--junitxml=}" ;;
                            -n|--dist) skip_next=1 ;;
                            -*) ;;
                            *) printf '%s\\n' "$arg" >> "$TEST_PYTEST_ARGS" ;;
                        esac
                    done
                    cat > "$junit" <<'XML'
<testsuite><testcase classname="stub" name="test_ok"/></testsuite>
XML
                else
                    "$TEST_PYTHON" "$@"
                fi
            }
        """)

        for event in ("pull_request", "push"):
            with self.subTest(event=event), tempfile.TemporaryDirectory() as tmp:
                base = Path(os.path.realpath(tmp))
                runner_temp = base / "runner_temp"
                runner_temp.mkdir()
                repo = base / "repo"
                repo.mkdir()
                list_path = runner_temp / "changed-path-tests"
                list_path.write_bytes(b"tests/test_changed.py\0")
                env_log = base / "python-env.log"
                pytest_args = base / "pytest-args.txt"

                # Mirror the step's declared `env:` as GitHub Actions would set it.
                step_env = {}
                for key, value in declared_env.items():
                    value = value.replace("${{ runner.temp }}", str(runner_temp))
                    if "${{" not in value:
                        step_env[key] = value
                list_vars = [k for k, v in step_env.items() if v == str(list_path)]
                self.assertTrue(list_vars, "pytest step must receive the changed-path list path")
                # Simulate a leak from an outer environment as well.
                step_env.setdefault("CHANGED_PATH_TESTS_FILE", str(list_path))

                env = dict(
                    _isolated_env(base),
                    **step_env,
                    GITHUB_EVENT_NAME=event,
                    RUNNER_OS="Linux",
                    PR_BASE_SHA="fixture",
                    TEST_PYTHON=sys.executable,
                    TEST_PYTHON_ENV_LOG=str(env_log),
                    TEST_PYTEST_ARGS=str(pytest_args),
                )
                res = subprocess.run(
                    ["bash", "-c", recorder + "\n" + pytest_step_run],
                    cwd=repo,
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

                calls = env_log.read_text(encoding="utf-8").split("CALL ")[1:]
                pytest_calls = [c for c in calls if c.startswith("-m pytest")]
                self.assertTrue(pytest_calls, "pytest was never invoked")
                for call in calls:
                    header, _, env_dump = call.partition("\n")
                    exported = dict(
                        line.split("=", 1) for line in env_dump.splitlines() if "=" in line
                    )
                    for name in ["CHANGED_PATH_TESTS_FILE", *list_vars]:
                        self.assertFalse(name in exported, f"{name} leaked into: python {header}")
                    self.assertFalse(
                        str(list_path) in exported.values(),
                        f"changed-path list path leaked into: python {header}",
                    )

                if event == "pull_request":
                    # The list is still consumed even though it is no longer exported.
                    self.assertEqual(
                        pytest_args.read_text(encoding="utf-8").splitlines(),
                        ["tests/test_fixed.py", "tests/test_changed.py"],
                    )

if __name__ == "__main__":
    unittest.main()
