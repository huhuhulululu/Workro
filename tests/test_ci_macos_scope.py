"""The macOS job, started nightly or by hand, runs only the macOS platform-sensitive targets.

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
            changed_paths.macos_suite_targets(os.path.realpath(tmp))


class WorkflowScopeTests(unittest.TestCase):
    def setUp(self):
        self.workflow = WORKFLOW.read_text(encoding="utf-8")
        self.run_block = _step_run(self.workflow, PYTEST_STEP)

    def test_ubuntu_matrix_unchanged_and_macos_shares_the_test_steps(self):
        test_job = _job_block(self.workflow, "test")
        self.assertIn('os: ubuntu-24.04\n            label: ubuntu-latest\n            python-version: "3.9"', test_job)
        self.assertIn('os: ubuntu-latest\n            label: ubuntu-latest\n            python-version: "3.12"', test_job)
        self.assertNotIn("macos", test_job.split("steps:", 1)[0])
        macos_job = _job_block(self.workflow, "test-macos")
        self.assertIn("os: [macos-latest]", macos_job)
        self.assertIn('python-version: ["3.12"]', macos_job)
        self.assertIn(f"- name: {PYTEST_STEP}", macos_job)
        self.assertIn("        run: python scripts/leak_scan.py", macos_job.splitlines())

    def _run_ubuntu_fanout_schedule(self, *, skip_case=False):
        import json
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
                    import ast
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
                        if "tests" in args:
                            paths = sorted(p.as_posix() for p in Path("tests").rglob("test_*.py")
                                           if p.as_posix() != "tests/test_workro_run.py")
                        else:
                            paths = [a for a in args if a.startswith("tests/")]
                        ids = []
                        for path in paths:
                            tree = ast.parse(Path(path).read_text(encoding="utf-8"))
                            for node in tree.body:
                                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                                    ids.append(f"{path}::{node.name}")
                                elif isinstance(node, ast.ClassDef):
                                    for m in node.body:
                                        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name.startswith("test"):
                                            ids.append(f"{path}::{node.name}::{m.name}")
                        print("\\n".join(ids))
                        with Path(os.environ["TEST_PYTEST_LOG"]).open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps(["ids", *ids]) + "\\n")
                        sys.exit(0)
                    if args[:2] == ["-m", "pytest"]:
                        with Path(os.environ["TEST_PYTEST_LOG"]).open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps(["run", *args[2:]]) + "\\n")
                        junit = next(a.split("=", 1)[1] for a in args if a.startswith("--junitxml="))
                        targets = [a for a in args if a.startswith("tests/")]
                        cases = []
                        skip_xml = '<skipped type="pytest.skip"/>' if os.environ.get("TEST_SKIP_CASE") else ""
                        for target in targets:
                            if "::" in target:
                                pieces = target.split("::")
                                cls = ".".join([pieces[0][:-3].replace("/", "."), *pieces[1:-1]])
                                cases.append(f'<testcase classname="{cls}" name="{pieces[-1]}">{skip_xml}</testcase>')
                            else:
                                tree = ast.parse(Path(target).read_text(encoding="utf-8"))
                                mod = target[:-3].replace("/", ".")
                                for node in tree.body:
                                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                                        cases.append(f'<testcase classname="{mod}" name="{node.name}">{skip_xml}</testcase>')
                                    elif isinstance(node, ast.ClassDef):
                                        for m in node.body:
                                            if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name.startswith("test"):
                                                cases.append(f'<testcase classname="{mod}.{node.name}" name="{m.name}">{skip_xml}</testcase>')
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
                "TEST_SKIP_CASE": "1" if skip_case else "",
            }
            plan_res = subprocess.run(["bash", "-c", plan_run], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(plan_res.returncode, 0, plan_res.stdout + plan_res.stderr)
            outputs = dict(line.split("=", 1) for line in gh_output.read_text(encoding="utf-8").splitlines())
            parts = json.loads(outputs["parts"])
            part_results = []
            for idx in parts:
                part_env = {
                    **env,
                    "WORKRO_GATE_MODE": "part",
                    "WORKRO_GATE_PART_COUNT": outputs["part_count"],
                    "WORKRO_GATE_RESULTS": str(results_dir),
                    "WORKRO_GATE_PART": str(idx),
                }
                part_results.append(
                    subprocess.run(["bash", "scripts/ci/merge_gate.sh"], cwd=ROOT, env=part_env, capture_output=True, text=True)
                )
            calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
            return outputs, part_results, calls

    def _run_step(self, *, targets=None, deselect=None, skip_report=""):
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
                cwd=ROOT, env=env, capture_output=True, text=True,
            )
            calls = [line.split(" ") for line in log.read_text(encoding="utf-8").splitlines()]
        return result, calls

    def test_macos_script_runs_scoped_targets_without_linux_only_tests(self):
        with _InDirectory(ROOT):
            targets = changed_paths.macos_suite_targets(ROOT)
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
