"""The macOS job, started nightly or by hand, runs only the macOS platform-sensitive targets.

Ubuntu jobs keep the full suite, pull requests keep their changed-path selection, and every
job keeps the zero-skip rule.
"""

import ast
from concurrent.futures import ThreadPoolExecutor
import json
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


def _all_test_modules(root=ROOT):
    return sorted(
        path.relative_to(root).as_posix()
        for path in (root / "tests").rglob("*.py")
        if path.is_file() and select_pr_tests.is_test(path.relative_to(root))
    )


def _make_synthetic_repo(root: Path) -> Path:
    """Create a small synthetic repo tree exercising macOS platform-sensitive & Linux-only rules."""
    tests_dir = root / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    (tests_dir / "__init__.py").write_text("", encoding="utf-8")
    (tests_dir / "test_workro_run.py").write_text(textwrap.dedent("""\
        import subprocess
        import unittest

        class WorkroRunTests(unittest.TestCase):
            def test_run_basic(self):
                self.assertTrue(subprocess)
    """), encoding="utf-8")
    (tests_dir / "test_remote_dispatch.py").write_text(textwrap.dedent("""\
        import subprocess
        import sys
        import unittest

        @unittest.skipUnless(sys.platform.startswith("linux"), "proc")
        class RunWaitProcessGroupTests(unittest.TestCase):
            def test_pgroup(self):
                self.assertTrue(subprocess)

        class PortableDispatchTests(unittest.TestCase):
            def test_portable(self):
                self.assertTrue(subprocess)
    """), encoding="utf-8")
    (tests_dir / "test_vm_adapter.py").write_text(textwrap.dedent("""\
        import time
        import unittest

        class VmAdapterTests(unittest.TestCase):
            def test_wait(self):
                time.sleep(0)
    """), encoding="utf-8")
    (tests_dir / "test_ci_changed_paths.py").write_text(textwrap.dedent("""\
        import subprocess
        import unittest

        class ChangedPathsTests(unittest.TestCase):
            def test_cli(self):
                self.assertTrue(subprocess)
    """), encoding="utf-8")
    (tests_dir / "test_mixed_skip.py").write_text(textwrap.dedent("""\
        import signal
        import sys
        import unittest

        class MixedSkipTests(unittest.TestCase):
            @unittest.skipIf(sys.platform == "darwin", "no mac")
            def test_not_mac(self):
                self.assertTrue(signal)

            def test_portable(self):
                self.assertTrue(signal)
    """), encoding="utf-8")
    (tests_dir / "_plat_helper.py").write_text("import pty\nHELPER = pty\n", encoding="utf-8")
    (tests_dir / "test_helper_user.py").write_text(textwrap.dedent("""\
        import unittest
        from tests import _plat_helper

        class HelperUserTests(unittest.TestCase):
            def test_uses_helper(self):
                self.assertIsNotNone(_plat_helper.HELPER)
    """), encoding="utf-8")
    for name in ("test_pure_alpha.py", "test_pure_beta.py"):
        (tests_dir / name).write_text(textwrap.dedent("""\
            import unittest

            class PureTests(unittest.TestCase):
                def test_pure(self):
                    self.assertEqual(1 + 1, 2)
        """), encoding="utf-8")
    return root


def _synthetic_fanout_test_ids():
    """Compact synthetic collection covering file-level modules, per-case s1b_go split, and serial workro_run."""
    by_path = {
        f"tests/test_part_mod_{idx}.py": [
            f"tests/test_part_mod_{idx}.py::PartTests::test_a",
            f"tests/test_part_mod_{idx}.py::PartTests::test_b",
            f"tests/test_part_mod_{idx}.py::PartTests::test_c",
        ]
        for idx in range(15)
    }
    by_path["tests/test_s1b_go.py"] = [
        f"tests/test_s1b_go.py::GoEndToEndTests::test_case_{idx}" for idx in range(5)
    ]
    by_path["tests/test_workro_run.py"] = [
        f"tests/test_workro_run.py::WorkroRunTests::test_serial_{idx}" for idx in range(15)
    ]
    return by_path


def _off_linux_skips(module, root=ROOT):
    """Independently list node IDs in `module` whose skip decorator names a Linux/Darwin platform check."""
    text = (root / module).read_text(encoding="utf-8")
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
        cls._tmp = tempfile.TemporaryDirectory(prefix="workro-macos-scope-")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.fixture_root = _make_synthetic_repo(Path(os.path.realpath(cls._tmp.name)))
        cls._real_ast_cache = {}
        with _InDirectory(cls.fixture_root):
            cls.targets = changed_paths.macos_suite_targets(cls.fixture_root)
            cls.deselect = changed_paths.linux_only_node_ids(cls.targets, cls.fixture_root)

    def test_macos_suite_contains_platform_sensitive_modules_including_workro_run(self):
        for module in PLATFORM_SENSITIVE_MODULES:
            self.assertIn(module, self.targets)
        self.assertIn("tests/test_helper_user.py", self.targets)
        ast_cache = {}
        with _InDirectory(self.fixture_root):
            self.assertTrue(all(select_pr_tests.platform_sensitive(t, _ast_cache=ast_cache) for t in self.targets))
            pure = [t for t in _all_test_modules(self.fixture_root)
                    if not select_pr_tests.platform_sensitive(t, _ast_cache=ast_cache)]
        self.assertTrue(pure, "fixture expects some modules that need no macOS runner")
        self.assertFalse(set(pure) & set(self.targets))
        self.assertEqual(self.targets, sorted(set(self.targets)))

        # Fast real-repo sanity check: key platform-sensitive modules stay selected and pure modules stay excluded.
        with _InDirectory(ROOT):
            for module in PLATFORM_SENSITIVE_MODULES:
                self.assertTrue(select_pr_tests.platform_sensitive(module, _ast_cache=self._real_ast_cache), module)
            first_pure = next(
                (m for m in _all_test_modules(ROOT)
                 if not select_pr_tests.platform_sensitive(m, _ast_cache=self._real_ast_cache)),
                None,
            )
            self.assertIsNotNone(first_pure, "real repo expects some modules that need no macOS runner")
            self.assertEqual(
                changed_paths.macos_targets([*PLATFORM_SENSITIVE_MODULES, first_pure]),
                list(PLATFORM_SENSITIVE_MODULES),
            )

    def test_macos_suite_matches_changed_paths_runner_os_macos_selection(self):
        # Feeding every test module as an added path must select the same macOS set.
        diff = b"".join(b"A\0" + os.fsencode(module) + b"\0" for module in _all_test_modules(self.fixture_root))
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(CHANGED_PATHS_SCRIPT), "--runner-os", "macOS"],
            cwd=self.fixture_root, input=diff, capture_output=True, check=True,
        )
        self.assertEqual(result.stdout.split(b"\0")[:-1], [os.fsencode(t) for t in self.targets])

    def test_full_suite_cli_emits_the_macos_suite(self):
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(CHANGED_PATHS_SCRIPT), "--runner-os", "macOS", "--full-suite"],
            cwd=self.fixture_root, stdin=subprocess.DEVNULL, capture_output=True, check=True,
        )
        self.assertEqual(result.stdout.split(b"\0")[:-1], [os.fsencode(t) for t in self.targets])

    def test_linux_only_run_wait_process_group_tests_are_deselected_on_macos(self):
        self.assertIn(LINUX_ONLY_CLASS, self.deselect)
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(CHANGED_PATHS_SCRIPT), "--runner-os", "macOS", "--linux-only"],
            cwd=self.fixture_root, stdin=subprocess.DEVNULL, capture_output=True, check=True,
        )
        self.assertEqual(result.stdout.split(b"\0")[:-1], [os.fsencode(t) for t in self.deselect])
        # Real-repo sanity check for LINUX_ONLY_CLASS.
        self.assertIn(LINUX_ONLY_CLASS, changed_paths.linux_only_node_ids(["tests/test_remote_dispatch.py"], ROOT))

    def test_no_selected_test_skips_on_macos(self):
        # Scan every real repo test file via fast text pre-filter, then AST-verify all skip-bearing modules.
        skip_candidates = [
            module
            for module in _all_test_modules(ROOT)
            if any(tok in (ROOT / module).read_text(encoding="utf-8") for tok in ("skipUnless", "skipIf"))
        ]
        real_deselect = changed_paths.linux_only_node_ids(skip_candidates, ROOT)
        uncovered = []
        with _InDirectory(ROOT):
            for module in skip_candidates:
                skips = _off_linux_skips(module, ROOT)
                if not skips:
                    continue
                if not select_pr_tests.platform_sensitive(module, _ast_cache=self._real_ast_cache):
                    continue
                for node_id in skips:
                    if not _covered(node_id, real_deselect):
                        uncovered.append(node_id)
        self.assertEqual(uncovered, [])
        self.assertTrue(_off_linux_skips("tests/test_remote_dispatch.py", ROOT))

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
            changed_paths.macos_suite_targets(os.path.realpath(tmp))


class WorkflowScopeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="workro-workflow-scope-")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.fixture_root = _make_synthetic_repo(Path(os.path.realpath(cls._tmp.name)) / "repo")
        cls.test_ids_cache_file = Path(os.path.realpath(cls._tmp.name)) / "test-ids.json"
        cls.test_ids_cache_file.write_text(json.dumps(_synthetic_fanout_test_ids()), encoding="utf-8")

    def setUp(self):
        self.workflow = WORKFLOW.read_text(encoding="utf-8")
        self.run_block = _step_run(self.workflow, PYTEST_STEP)

    def test_ubuntu_matrix_unchanged_and_macos_shares_the_test_steps(self):
        ubuntu_jobs = (
            ("py39", "test (ubuntu-latest, py3.9)", "ubuntu-24.04", "3.9"),
            ("py312", "test (ubuntu-latest, py3.12)", "ubuntu-latest", "3.12"),
        )
        for suffix, expected_name, expected_os, expected_py in ubuntu_jobs:
            summary_job = _job_block(self.workflow, f"test-{suffix}")
            self.assertIn(f"    name: {expected_name}", summary_job.splitlines())
            for prefix in ("plan", "part", "test"):
                job = _job_block(self.workflow, f"{prefix}-{suffix}")
                job_lines = job.splitlines()
                self.assertIn(f"    runs-on: {expected_os}", job_lines)
                self.assertIn(f'      CI_PYTHON_VERSION: "{expected_py}"', job_lines)
                self.assertNotIn("macos", job.split("steps:", 1)[0].lower())
        macos_job = _job_block(self.workflow, "test-macos")
        self.assertIn("os: [macos-latest]", macos_job)
        self.assertIn('python-version: ["3.12"]', macos_job)
        self.assertIn(f"- name: {PYTEST_STEP}", macos_job)
        self.assertIn("        run: python scripts/leak_scan.py", macos_job.splitlines())

    def _run_ubuntu_fanout_schedule(self, *, skip_case=False):
        plan_run = _step_run(self.workflow, "Plan Ubuntu test shares")
        active_py = f"{sys.version_info[0]}.{sys.version_info[1]}"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(os.path.realpath(tmp))
            tools = base / "bin"
            tools.mkdir()
            log = base / "pytest.jsonl"
            log.write_text("", encoding="utf-8")
            stub = tools / "python"
            stub.write_text(
                f"#!{sys.executable}\n"
                + textwrap.dedent("""
                    import json
                    import os
                    from pathlib import Path
                    import sys

                    args = sys.argv[1:]
                    if args == ["-c", "import xdist"]:
                        sys.exit(0)
                    if args[:2] == ["-m", "pytest"] and "PYTEST_ADDOPTS" in os.environ:
                        sys.exit("PYTEST_ADDOPTS would give pytest further arguments")
                    if args[:2] == ["-m", "pytest"] and "--collect-only" in args:
                        with Path(os.environ["TEST_PYTEST_LOG"]).open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps(["collect", *args[2:]]) + "\\n")
                        by_path = json.loads(Path(os.environ["TEST_IDS_CACHE"]).read_text(encoding="utf-8"))
                        if "tests" in args:
                            paths = [p for p in sorted(by_path) if p != "tests/test_workro_run.py"]
                        else:
                            paths = [a for a in args if a.startswith("tests/")]
                        ids = [node_id for path in paths for node_id in by_path.get(path, ())]
                        print("\\n".join(ids))
                        with Path(os.environ["TEST_PYTEST_LOG"]).open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps(["ids", *ids]) + "\\n")
                        sys.exit(0)
                    if args[:2] == ["-m", "pytest"]:
                        with Path(os.environ["TEST_PYTEST_LOG"]).open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps(["run", *args[2:]]) + "\\n")
                        junit = next(a.split("=", 1)[1] for a in args if a.startswith("--junitxml="))
                        targets = [a for a in args if a.startswith("tests/")]
                        by_path = json.loads(Path(os.environ["TEST_IDS_CACHE"]).read_text(encoding="utf-8"))
                        cases = []
                        skip_xml = '<skipped type="pytest.skip"/>' if os.environ.get("TEST_SKIP_CASE") else ""
                        for target in targets:
                            node_ids = [target] if "::" in target else by_path.get(target, ())
                            for node_id in node_ids:
                                pieces = node_id.split("::")
                                cls = ".".join([pieces[0][:-3].replace("/", "."), *pieces[1:-1]])
                                cases.append(f'<testcase classname="{cls}" name="{pieces[-1]}">{skip_xml}</testcase>')
                        Path(junit).write_text("<testsuite>" + "".join(cases) + "</testsuite>", encoding="utf-8")
                        print(f"{len(cases)} passed in 0.01s")
                        sys.exit(0)
                    if args[-1:] == ["scripts/leak_scan.py"]:
                        sys.exit(0)
                    os.execv(os.environ["TEST_PYTHON"], [os.environ["TEST_PYTHON"], *args])
                """),
                encoding="utf-8",
            )
            stub.chmod(0o755)
            (tools / "python3").symlink_to("python")
            plan_path = base / "ci-plan" / "plan.json"
            results_dir = base / "ci-results"
            gh_output = base / "gh-output"
            gh_output.write_text("", encoding="utf-8")
            env = {
                "PATH": f"{tools}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
                "HOME": str(base),
                "TMPDIR": str(base),
                "RUNNER_TEMP": str(base),
                "GITHUB_EVENT_NAME": "schedule",
                "GITHUB_OUTPUT": str(gh_output),
                "DOCS_ONLY": "false",
                "WORKRO_GATE_MODE": "plan",
                "WORKRO_GATE_CHECKOUT": "1",
                "WORKRO_GATE_PYTHON_VERSION": active_py,
                "WORKRO_GATE_PLAN": str(plan_path),
                "WORKRO_GATE_RUN_ID": "77",
                "WORKRO_GATE_RUN_ATTEMPT": "1",
                "WORKRO_GATE_STARTED_AT": "1700000000",
                "TEST_PYTHON": sys.executable,
                "TEST_PYTEST_LOG": str(log),
                "TEST_IDS_CACHE": str(self.test_ids_cache_file),
                "TEST_SKIP_CASE": "1" if skip_case else "",
            }
            plan_res = subprocess.run(["bash", "-c", plan_run], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(plan_res.returncode, 0, plan_res.stdout + plan_res.stderr)
            outputs = dict(line.split("=", 1) for line in gh_output.read_text(encoding="utf-8").splitlines())
            parts = json.loads(outputs["parts"])

            def run_part(idx):
                part_log = base / f"pytest-part-{idx}.jsonl"
                part_log.write_text("", encoding="utf-8")
                part_env = {
                    **env,
                    "WORKRO_GATE_MODE": "part",
                    "WORKRO_GATE_PART_COUNT": outputs["part_count"],
                    "WORKRO_GATE_RESULTS": str(results_dir),
                    "WORKRO_GATE_PART": str(idx),
                    "TEST_PYTEST_LOG": str(part_log),
                }
                res = subprocess.run(
                    ["bash", "scripts/ci/merge_gate.sh"], cwd=ROOT, env=part_env, capture_output=True, text=True,
                )
                return res, part_log

            with ThreadPoolExecutor(max_workers=len(parts)) as pool:
                paired = list(pool.map(run_part, parts))
            part_results = [res for res, _ in paired]
            calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
            for _, part_log in paired:
                calls.extend(
                    json.loads(line) for line in part_log.read_text(encoding="utf-8").splitlines() if line.strip()
                )
            return outputs, part_results, calls

    def _run_step(self, *, targets=None, deselect=None, skip_report="", cwd=None):
        """Run the macOS script; `targets` and `deselect` replace the lists of changed_paths.py."""
        recorder = textwrap.dedent("""
            python() {
                if [[ "$1" == scripts/ci/changed_paths.py ]]; then
                    shift
                    case "$*" in
                        "--runner-os macOS --full-suite") list="$TEST_TARGETS" ;;
                        "--runner-os macOS --linux-only") list="$TEST_DESELECT" ;;
                        *) echo "unexpected changed_paths.py call: $*" >&2; return 1 ;;
                    esac
                    if [[ -n "$list" ]]; then
                        cat "$list"
                    else
                        "$TEST_PYTHON" -I -B "$TEST_CHANGED_PATHS" "$@"
                    fi
                elif [[ "$1" == "-m" && "$2" == "pytest" ]]; then
                    shift 2
                    printf '%s\\n' "$*" >> "$TEST_PYTEST_LOG"
                    junit=""
                    for arg in "$@"; do
                        case "$arg" in --junitxml=*) junit="${arg#--junitxml=}" ;; esac
                    done
                    if [[ "${junit##*/}" == "$TEST_SKIP_REPORT" ]]; then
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
            base = Path(os.path.realpath(tmp))
            log = base / "pytest.log"
            log.write_text("", encoding="utf-8")
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(base),
                "TMPDIR": str(base),
                "PYTHONPATH": "src",
                "TEST_PYTHON": sys.executable,
                "TEST_CHANGED_PATHS": str(CHANGED_PATHS_SCRIPT),
                "TEST_PYTEST_LOG": str(log),
                "TEST_SKIP_REPORT": skip_report,
            }
            for key, records in (("TEST_TARGETS", targets), ("TEST_DESELECT", deselect)):
                env[key] = "" if records is None else str(base / key)
                if records is not None:
                    (base / key).write_bytes(records)
            result = subprocess.run(
                ["bash", "-c", recorder + self.run_block],
                cwd=self.fixture_root if cwd is None else cwd, env=env, capture_output=True, text=True,
            )
            calls = [line.split(" ") for line in log.read_text(encoding="utf-8").splitlines()]
        return result, calls

    def test_macos_script_runs_scoped_targets_without_linux_only_tests(self):
        with _InDirectory(self.fixture_root):
            targets = changed_paths.macos_suite_targets(self.fixture_root)
        result, calls = self._run_step()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(calls), 2, calls)
        parallel, serial = calls
        self.assertEqual(parallel[:5], ["-n", "auto", "--dist", "loadfile", "-q"])
        positional = [a for a in parallel[5:] if not a.startswith("-")]
        self.assertEqual(positional, [t for t in targets if t != "tests/test_workro_run.py"])
        self.assertNotIn("tests", positional)
        self.assertIn(f"--deselect={LINUX_ONLY_CLASS}", parallel)
        self.assertNotIn("-n", serial)
        self.assertEqual([a for a in serial if not a.startswith("-")], ["tests/test_workro_run.py"])
        self.assertIn(f"--deselect={LINUX_ONLY_CLASS}", serial)

    def test_macos_script_accepts_an_empty_deselect_list_and_refuses_bad_lists(self):
        good = b"tests/test_vm_adapter.py\0tests/test_workro_run.py\0"
        result, calls = self._run_step(targets=good, deselect=b"")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(calls), 2, calls)
        self.assertFalse(any(a.startswith("--deselect") for call in calls for a in call), calls)

        for label, targets, deselect, message in (
            ("deselect_without_end", good, LINUX_ONLY_CLASS.encode(), "unterminated record in macOS deselect list"),
            ("deselect_leading_dash", good, b"-k\0", "invalid macOS deselect record: -k"),
            ("target_leading_dash", b"-k\0", b"", "invalid macOS target record: -k"),
            ("targets_without_end", good[:-1], b"", "unterminated target record in macOS test list"),
            ("no_targets", b"", b"", "no macOS platform-sensitive tests selected"),
        ):
            with self.subTest(case=label):
                result, calls = self._run_step(targets=targets, deselect=deselect)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"CI FAIL: {message}\n", result.stderr)
                self.assertEqual(calls, [])

    def test_ubuntu_schedule_still_runs_the_full_suite(self):
        outputs, part_results, calls = self._run_ubuntu_fanout_schedule()
        self.assertEqual(outputs["part_count"], "5")
        self.assertEqual(outputs["parts"], "[0,1,2,3,4]")
        self.assertEqual([r.returncode for r in part_results], [0, 0, 0, 0, 0], [r.stderr for r in part_results])
        collect_calls = [c[1:] for c in calls if c[0] == "collect"]
        run_calls = [c[1:] for c in calls if c[0] == "run"]
        self.assertEqual(len(collect_calls), 2)
        self.assertIn("tests", collect_calls[0])
        self.assertIn("--ignore=tests/test_workro_run.py", collect_calls[0])
        self.assertIn("tests/test_workro_run.py", collect_calls[1])
        # Only output options may stand beside the two selections; a further one could shorten the plan.
        output = ("--collect-only", "-q", "--disable-warnings", "--color=no")
        plugin = ["-p", "no:cacheprovider"]
        self.assertEqual(
            [[a for i, a in enumerate(call) if a not in output and not a.startswith("-r")
              and plugin not in (call[i:i + 2], call[i - 1:i + 1])] for call in collect_calls],
            [["tests", "--ignore=tests/test_workro_run.py"], ["tests/test_workro_run.py"]],
        )
        # Each of the five shares runs its suite with xdist first, then its serial cases alone.
        self.assertEqual(len(run_calls), 10)
        self.assertFalse(any(a.startswith("--deselect") for call in calls for a in call))
        for call in run_calls[::2]:
            self.assertIn("-n", call)
            self.assertIn("loadfile", call)
            targets = [a for a in call if a.startswith("tests/")]
            self.assertTrue(targets)
            self.assertFalse(any(t == "tests/test_workro_run.py" or t.startswith("tests/test_workro_run.py::") for t in targets))
        for call in run_calls[1::2]:
            self.assertNotIn("-n", call)
            self.assertNotIn("--dist", call)
            targets = [a for a in call if a.startswith("tests/")]
            self.assertTrue(targets and all(t.startswith("tests/test_workro_run.py::") for t in targets))
        # Every collected test runs once: by its name in a file that is run by case, else by its file.
        ran = sorted(a for call in run_calls for a in call if a.startswith("tests/"))
        by_case = {t.split("::")[0] for t in ran if "::" in t}
        ids = [i for c in calls if c[0] == "ids" for i in c[1:]]
        self.assertEqual(ran, sorted({i if i.split("::")[0] in by_case else i.split("::")[0] for i in ids}))

    def test_fail_on_skip_still_applies_to_every_non_pr_job(self):
        for report in ("parallel.xml", "serial.xml"):
            with self.subTest(skip_report=report):
                result, calls = self._run_step(skip_report=report)
                self.assertEqual(len(calls), 2, calls)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("CI FAIL: skipped tests are forbidden", result.stdout + result.stderr)

        _, part_results, _ = self._run_ubuntu_fanout_schedule(skip_case=True)
        self.assertTrue(all(r.returncode != 0 for r in part_results))
        self.assertTrue(any("CI FAIL: skipped tests are forbidden" in r.stderr for r in part_results))


if __name__ == "__main__":
    unittest.main()
