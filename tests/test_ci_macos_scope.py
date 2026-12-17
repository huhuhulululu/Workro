"""The macOS job on push/workflow_dispatch runs only the macOS platform-sensitive targets.

Ubuntu jobs keep the full suite, pull requests keep their changed-path selection, and every
job keeps the zero-skip rule.
"""

import ast
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

from scripts.ci import changed_paths, select_pr_tests


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/ci.yml"
CHANGED_PATHS_SCRIPT = ROOT / "scripts/ci/changed_paths.py"
PYTEST_STEP = "Run pytest suite (fail on skip)"
LINUX_ONLY_CLASS = "tests/test_remote_dispatch.py::RunWaitProcessGroupTests"
PLATFORM_SENSITIVE_MODULES = (
    "tests/test_workro_run.py",
    "tests/test_remote_dispatch.py",
    "tests/test_vm_adapter.py",
    "tests/test_ci_changed_paths.py",
    "tests/test_run_full_suite.py",
)


class _InDirectory:
    """chdir for the duration of a block (contextlib.chdir needs Python 3.11)."""

    def __init__(self, path):
        self.path = path
        self.previous = None

    def __enter__(self):
        self.previous = os.getcwd()
        os.chdir(self.path)

    def __exit__(self, *exc):
        os.chdir(self.previous)


def _step_block(workflow_text, step_name):
    marker = f"      - name: {step_name}\n"
    parts = workflow_text.split(marker)
    if len(parts) != 2:
        raise AssertionError(f"expected exactly one workflow step named {step_name!r}")
    return parts[1].split("\n      - name:", 1)[0]


def _step_run(workflow_text, step_name):
    return textwrap.dedent(_step_block(workflow_text, step_name).split("        run: |\n", 1)[1])


def _job_block(workflow_text, job):
    after = workflow_text.split(f"\n  {job}:\n", 1)[1]
    lines = []
    for line in after.splitlines():
        if line and not line.startswith("    ") and not line.startswith("#"):
            break
        lines.append(line)
    return "\n".join(lines)


def _all_test_modules():
    return sorted(
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "tests").rglob("*.py")
        if path.is_file() and select_pr_tests.is_test(path.relative_to(ROOT))
    )


def _off_linux_skips(module):
    """Independently list node IDs in `module` whose skip decorator names a Linux/Darwin platform check."""
    text = (ROOT / module).read_text(encoding="utf-8")
    tree = ast.parse(text)
    found = []

    def skips(node):
        for decorator in node.decorator_list:
            source = ast.get_source_segment(text, decorator) or ""
            if "skipUnless" in source and "platform" in source and "linux" in source.lower():
                return True
            if "skipIf" in source and "platform" in source and "darwin" in source.lower():
                return True
        return False

    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            if skips(node):
                found.append(f"{module}::{node.name}")
            for member in node.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and skips(member):
                    found.append(f"{module}::{node.name}::{member.name}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and skips(node):
            found.append(f"{module}::{node.name}")
    return found


def _covered(node_id, prefixes):
    return any(node_id == prefix or node_id.startswith(prefix + "::") for prefix in prefixes)


class MacOSSuiteSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with _InDirectory(ROOT):
            cls.targets = changed_paths.macos_suite_targets(ROOT)
            cls.deselect = changed_paths.linux_only_node_ids(cls.targets, ROOT)

    def test_macos_suite_contains_platform_sensitive_modules_including_workro_run(self):
        for module in PLATFORM_SENSITIVE_MODULES:
            self.assertIn(module, self.targets)
        with _InDirectory(ROOT):
            self.assertTrue(all(select_pr_tests.platform_sensitive(t) for t in self.targets))
            pure = [t for t in _all_test_modules() if not select_pr_tests.platform_sensitive(t)]
        self.assertTrue(pure, "fixture expects some modules that need no macOS runner")
        self.assertFalse(set(pure) & set(self.targets))
        self.assertEqual(self.targets, sorted(set(self.targets)))

    def test_macos_suite_matches_changed_paths_runner_os_macos_selection(self):
        # Feeding every test module as an added path must select the same macOS set.
        diff = b"".join(b"A\0" + os.fsencode(module) + b"\0" for module in _all_test_modules())
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(CHANGED_PATHS_SCRIPT), "--runner-os", "macOS"],
            cwd=ROOT, input=diff, capture_output=True, check=True,
        )
        self.assertEqual(result.stdout.split(b"\0")[:-1], [os.fsencode(t) for t in self.targets])

    def test_full_suite_cli_emits_the_macos_suite(self):
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(CHANGED_PATHS_SCRIPT), "--runner-os", "macOS", "--full-suite"],
            cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, check=True,
        )
        self.assertEqual(result.stdout.split(b"\0")[:-1], [os.fsencode(t) for t in self.targets])

    def test_linux_only_run_wait_process_group_tests_are_deselected_on_macos(self):
        self.assertIn(LINUX_ONLY_CLASS, self.deselect)
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(CHANGED_PATHS_SCRIPT), "--runner-os", "macOS", "--linux-only"],
            cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, check=True,
        )
        self.assertEqual(result.stdout.split(b"\0")[:-1], [os.fsencode(t) for t in self.deselect])

    def test_no_selected_test_skips_on_macos(self):
        uncovered = [
            node_id
            for module in self.targets
            for node_id in _off_linux_skips(module)
            if not _covered(node_id, self.deselect)
        ]
        self.assertEqual(uncovered, [])
        self.assertTrue(_off_linux_skips("tests/test_remote_dispatch.py"))

    def test_linux_only_detection_on_synthetic_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            (root / "tests").mkdir()
            (root / "tests/test_mixed.py").write_text(textwrap.dedent("""
                import sys
                import unittest

                @unittest.skipUnless(sys.platform.startswith("linux"), "proc")
                class ProcTests(unittest.TestCase):
                    def test_a(self):
                        pass

                class Mixed(unittest.TestCase):
                    @unittest.skipIf(sys.platform == "darwin", "no mac")
                    def test_not_mac(self):
                        pass

                    @unittest.skipUnless(sys.platform.startswith("linux"), "proc")
                    def test_linux(self):
                        pass

                    @unittest.skipUnless(True, "unrelated")
                    def test_portable(self):
                        pass
            """), encoding="utf-8")
            ids = changed_paths.linux_only_node_ids(["tests/test_mixed.py"], root)
        self.assertEqual(ids, [
            "tests/test_mixed.py::Mixed::test_linux",
            "tests/test_mixed.py::Mixed::test_not_mac",
            "tests/test_mixed.py::ProcTests",
        ])

    def test_macos_suite_refuses_a_root_other_than_the_working_directory(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
            changed_paths.macos_suite_targets(tmp)


class WorkflowScopeTests(unittest.TestCase):
    def setUp(self):
        self.workflow = WORKFLOW.read_text(encoding="utf-8")
        self.run_block = _step_run(self.workflow, PYTEST_STEP)

    def test_branch_order_keeps_pr_first_then_macos_then_full_suite(self):
        pr = self.run_block.index('if [[ "$GITHUB_EVENT_NAME" == pull_request ]]; then')
        macos = self.run_block.index('elif [[ "$RUNNER_OS" == macOS ]]; then')
        full = self.run_block.index(
            "python -m pytest -n auto --dist loadfile -q tests --ignore=tests/test_workro_run.py"
        )
        self.assertLess(pr, macos)
        self.assertLess(macos, full)
        macos_branch = self.run_block[macos:full]
        self.assertIn("scripts/ci/changed_paths.py --runner-os macOS --full-suite", macos_branch)
        self.assertIn("scripts/ci/changed_paths.py --runner-os macOS --linux-only", macos_branch)
        self.assertNotIn(" -q tests ", macos_branch)

    def test_ubuntu_matrix_unchanged_and_macos_shares_the_test_steps(self):
        test_job = _job_block(self.workflow, "test")
        self.assertIn('os: ubuntu-24.04\n            label: ubuntu-latest\n            python-version: "3.9"', test_job)
        self.assertIn('os: ubuntu-latest\n            label: ubuntu-latest\n            python-version: "3.12"', test_job)
        self.assertNotIn("macos", test_job.split("steps:", 1)[0])
        macos_job = _job_block(self.workflow, "test-macos")
        self.assertIn("os: [macos-latest]", macos_job)
        self.assertIn('python-version: ["3.12"]', macos_job)
        self.assertIn("steps: *test-steps", macos_job)

    def _run_step(self, *, event, runner_os, skip_case=False):
        recorder = textwrap.dedent("""
            python() {
                if [[ "$1" == scripts/ci/changed_paths.py ]]; then
                    shift
                    "$TEST_PYTHON" -I -B "$TEST_CHANGED_PATHS" "$@"
                elif [[ "$1" == "-m" && "$2" == "pytest" ]]; then
                    shift 2
                    printf '%s\\n' "$*" >> "$TEST_PYTEST_LOG"
                    junit=""
                    for arg in "$@"; do
                        case "$arg" in --junitxml=*) junit="${arg#--junitxml=}" ;; esac
                    done
                    if [[ -n "$TEST_SKIP_CASE" ]]; then
                        printf '%s\\n' '<testsuite><testcase classname="c" name="t"><skipped type="pytest.skip"/></testcase></testsuite>' > "$junit"
                    else
                        printf '%s\\n' '<testsuite><testcase classname="c" name="t"/></testsuite>' > "$junit"
                    fi
                else
                    "$TEST_PYTHON" "$@"
                fi
            }
        """)
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "pytest.log"
            log.write_text("", encoding="utf-8")
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
                "TMPDIR": tmp,
                "GITHUB_EVENT_NAME": event,
                "RUNNER_OS": runner_os,
                "PYTHONPATH": "src",
                "TEST_PYTHON": sys.executable,
                "TEST_CHANGED_PATHS": str(CHANGED_PATHS_SCRIPT),
                "TEST_PYTEST_LOG": str(log),
                "TEST_SKIP_CASE": "1" if skip_case else "",
            }
            result = subprocess.run(
                ["bash", "-c", recorder + self.run_block],
                cwd=ROOT, env=env, capture_output=True, text=True,
            )
            calls = [line.split(" ") for line in log.read_text(encoding="utf-8").splitlines()]
        return result, calls

    def test_macos_push_and_dispatch_run_scoped_targets_without_linux_only_tests(self):
        with _InDirectory(ROOT):
            targets = changed_paths.macos_suite_targets(ROOT)
        for event in ("push", "workflow_dispatch"):
            with self.subTest(event=event):
                result, calls = self._run_step(event=event, runner_os="macOS")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(len(calls), 2, calls)
                parallel, serial = calls
                self.assertEqual(parallel[:5], ["-n", "auto", "--dist", "loadfile", "-q"])
                positional = [a for a in parallel[5:] if not a.startswith("-")]
                self.assertEqual(positional, [t for t in targets if t != "tests/test_workro_run.py"])
                self.assertNotIn("tests", positional)
                self.assertIn(f"--deselect={LINUX_ONLY_CLASS}", parallel)
                self.assertEqual([a for a in serial if not a.startswith("-")], ["tests/test_workro_run.py"])
                self.assertIn(f"--deselect={LINUX_ONLY_CLASS}", serial)

    def test_ubuntu_push_still_runs_the_full_suite(self):
        result, calls = self._run_step(event="push", runner_os="Linux")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(calls), 2, calls)
        self.assertEqual(
            calls[0][:-1],
            ["-n", "auto", "--dist", "loadfile", "-q", "tests", "--ignore=tests/test_workro_run.py"],
        )
        self.assertEqual(calls[1][:-1], ["-q", "tests/test_workro_run.py"])
        self.assertFalse(any(a.startswith("--deselect") for call in calls for a in call))

    def test_fail_on_skip_still_applies_to_every_non_pr_job(self):
        for runner_os in ("Linux", "macOS"):
            with self.subTest(runner_os=runner_os):
                result, _ = self._run_step(event="push", runner_os=runner_os, skip_case=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("CI FAIL: skipped tests are forbidden", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
