import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest

from scripts.ci import changed_paths, select_pr_tests
from tests.test_boundary import (
    _collect_balanced_flow,
    _parse_matrix_block,
    _parse_yaml_flow_mapping,
    _prepare_yaml_lines,
    _split_yaml_key_value,
)


ROOT = Path(__file__).resolve().parents[1]
SELECTOR = ROOT / "scripts/ci/select_pr_tests.py"
WORKFLOW = ROOT / ".github/workflows/ci.yml"
FIXED = (
    "tests/test_boundary.py",
    "tests/test_vendor_legacy_smoke.py::VendorLegacySmokeTests::"
    "test_d_manifest_matches_vendored_files_bijection",
)
CLAUDE_TESTS = {"tests/test_claude_cloud.py", "tests/test_claude_cloud_dispatch_script.py"}
PR_178_CHANGED = sorted(CLAUDE_TESTS) + [
    "src/workro/cursor_cloud.py",
    "scripts/cloud/claude-cloud-dispatch.sh",
]


def run_selector(changed, *, root=ROOT, fixed=(), runner_os="Linux"):
    return subprocess.run(
        [sys.executable, str(SELECTOR), "--runner-os", runner_os, *fixed],
        cwd=root,
        input=b"".join(os.fsencode(path) + b"\0" for path in changed),
        capture_output=True,
    )


def workflow_jobs(workflow):
    body = workflow.split("\njobs:\n", 1)[1]
    parts = re.split(r"(?m)^  ([A-Za-z0-9_-]+):\n", body)
    return dict(zip(parts[1::2], parts[2::2]))


def plan_step_run(workflow):
    step = workflow_jobs(workflow)["plan"].split("      - name: Decide whether macOS tests are needed\n", 1)[1]
    lines = step.split("        run: |\n", 1)[1].splitlines()
    block = []
    for line in lines:
        if line.strip() and not line.startswith("          "):
            break
        block.append(line)
    return textwrap.dedent("\n".join(block)) + "\n"


# Fixture repo: one pure-Python module and one module whose test drives a subprocess.
PLAN_FIXTURE = {
    "README.md": "# fixture\n",
    "docs/guide.md": "guide\n",
    "src/workro/__init__.py": "",
    "src/workro/pure_mod.py": "def add(a, b):\n    return a + b\n",
    "src/workro/proc_mod.py": "def argv():\n    return ['true']\n",
    "tests/__init__.py": "",
    "tests/test_pure.py": "from workro import pure_mod\nassert pure_mod.add(1, 2) == 3\n",
    "tests/test_proc.py": "import subprocess\nfrom workro import proc_mod\nsubprocess.run(proc_mod.argv())\n",
    "vendor/linux/setup.sh": "echo linux\n",
}


def git(root, *args):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(root),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Workro Test",
        "GIT_AUTHOR_EMAIL": "workro-test.invalid",
        "GIT_COMMITTER_NAME": "Workro Test",
        "GIT_COMMITTER_EMAIL": "workro-test.invalid",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    }
    result = subprocess.run(["git", "-C", str(root), *args], env=env, capture_output=True, text=True, check=True)
    return result.stdout.strip()


class TestPlanMacOSNeed(unittest.TestCase):
    """Run the workflow's real plan step against fixture repos for each event type."""

    def make_repo(self, tmp, changes):
        root = Path(tmp) / "repo"
        for name, content in PLAN_FIXTURE.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        git(root, "init", "-q", "-b", "main")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "base")
        base = git(root, "rev-parse", "HEAD")
        git(root, "checkout", "-q", "-b", "feature")
        for name, content in changes.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        git(root, "add", "-A")
        git(root, "commit", "-q", "--allow-empty", "-m", "change")
        return root, base

    def run_plan(self, root, *, event, before="", docs_only="false", force=""):
        output = root.parent / "github-output"
        output.write_text("", encoding="utf-8")
        shim = textwrap.dedent("""
            python3() {
                local script="$1"
                shift
                "$TEST_PYTHON" -B "$TEST_REPO_ROOT/$script" "$@"
            }
        """)
        env = dict(
            os.environ, EVENT=event, BEFORE=before, DOCS_ONLY=docs_only, FORCE_MACOS=force,
            GITHUB_OUTPUT=str(output), TEST_PYTHON=sys.executable, TEST_REPO_ROOT=str(ROOT),
            GIT_CONFIG_NOSYSTEM="1", HOME=str(root.parent),
        )
        result = subprocess.run(
            ["bash", "-c", shim + plan_step_run(WORKFLOW.read_text(encoding="utf-8"))],
            cwd=root, env=env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
        return outputs["need_macos"], result.stdout

    def run_pr(self, changes, **kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            root, _ = self.make_repo(tmp, changes)
            git(root, "checkout", "-q", "main")
            git(root, "merge", "-q", "--no-ff", "-m", "merge", "feature")
            return self.checked(self.run_plan(root, event="pull_request", **kwargs))

    def checked(self, result):
        self.assertNotIn("::warning::", result[1], "selection must not fall back to fail-closed")
        return result

    def run_push(self, changes, *, use_before=True, **kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            root, base = self.make_repo(tmp, changes)
            return self.checked(self.run_plan(root, event="push", before=base if use_before else "", **kwargs))

    def test_pr_docs_only_does_not_need_macos(self):
        need, out = self.run_pr({"docs/guide.md": "changed\n"}, docs_only="true")
        self.assertEqual(need, "false")
        self.assertIn("Documentation-only change", out)

    def test_pr_docs_paths_select_no_macos_tests_even_without_scope_flag(self):
        need, _ = self.run_pr({"README.md": "changed\n", "docs/new.md": "new\n"})
        self.assertEqual(need, "false")

    def test_pr_pure_python_and_linux_changes_do_not_need_macos(self):
        need, _ = self.run_pr({
            "src/workro/pure_mod.py": "def add(a, b):\n    return b + a\n",
            "tests/test_pure.py": "from workro import pure_mod\nassert pure_mod.add(2, 2) == 4\n",
            "vendor/linux/setup.sh": "echo changed\n",
        })
        self.assertEqual(need, "false")

    def test_pr_macos_relevant_change_needs_macos(self):
        need, _ = self.run_pr({"src/workro/proc_mod.py": "def argv():\n    return ['true', '-x']\n"})
        self.assertEqual(need, "true")

    def test_pr_rename_of_macos_relevant_module_needs_macos(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, _ = self.make_repo(tmp, {})
            git(root, "mv", "src/workro/proc_mod.py", "src/workro/proc_mod2.py")
            git(root, "commit", "-q", "-m", "rename")
            git(root, "checkout", "-q", "main")
            git(root, "merge", "-q", "--no-ff", "-m", "merge", "feature")
            need, _ = self.checked(self.run_plan(root, event="pull_request"))
        self.assertEqual(need, "true")

    def test_pr_selection_failure_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, _ = self.make_repo(tmp, {"README.md": "changed\n"})
            # No PR merge commit: the base cannot be determined.
            need, out = self.run_plan(root, event="pull_request")
        self.assertEqual(need, "true")
        self.assertIn("::warning::macOS test selection failed", out)

    def test_push_pure_python_change_does_not_need_macos(self):
        need, _ = self.run_push({"src/workro/pure_mod.py": "def add(a, b):\n    return b + a\n"})
        self.assertEqual(need, "false")

    def test_push_docs_change_does_not_need_macos(self):
        need, _ = self.run_push({"docs/guide.md": "changed\n"})
        self.assertEqual(need, "false")

    def test_push_macos_relevant_change_needs_macos(self):
        need, _ = self.run_push({"src/workro/proc_mod.py": "def argv():\n    return ['true', '-x']\n"})
        self.assertEqual(need, "true")

    def test_push_without_before_falls_back_to_parent_commit(self):
        need, _ = self.run_push({"tests/test_proc.py": "import subprocess\n"}, use_before=False)
        self.assertEqual(need, "true")
        need, _ = self.run_push({"src/workro/pure_mod.py": "X = 1\n"}, use_before=False)
        self.assertEqual(need, "false")

    def make_multi_commit_push(self, tmp):
        """Base A, then B (macOS-relevant proc_mod.py) and C (docs only) on main."""
        root, base = self.make_repo(tmp, {"src/workro/proc_mod.py": "def argv():\n    return ['true', '-x']\n"})
        (root / "docs/guide.md").write_text("changed\n", encoding="utf-8")
        git(root, "commit", "-q", "-am", "docs")
        return root, base

    def test_push_range_includes_earlier_macos_relevant_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, base = self.make_multi_commit_push(tmp)
            need, _ = self.checked(self.run_plan(root, event="push", before=base))
        self.assertEqual(need, "true")

    def test_push_unreachable_before_fails_closed_instead_of_diffing_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin, base = self.make_multi_commit_push(tmp)
            clone = Path(tmp) / "clone"
            git(Path(tmp), "clone", "-q", "--depth=2", "--branch", "feature", f"file://{origin}", str(clone))
            with self.assertRaises(subprocess.CalledProcessError):
                git(clone, "cat-file", "-e", f"{base}^{{commit}}")
            git(clone, "remote", "set-url", "origin", str(Path(tmp) / "missing-origin"))
            # Sanity: the parent-only range is docs-only and would select nothing.
            self.assertEqual(git(clone, "diff", "--name-only", "HEAD^1", "HEAD"), "docs/guide.md")
            need, out = self.run_plan(clone, event="push", before=base)
        self.assertEqual(need, "true")
        self.assertIn("::warning::macOS test selection failed", out)

    def test_push_zero_before_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, _ = self.make_repo(tmp, {"docs/guide.md": "changed\n"})
            need, out = self.run_plan(root, event="push", before="0" * 40)
        self.assertEqual(need, "true")
        self.assertIn("::warning::macOS test selection failed", out)

    def test_force_macos_overrides_docs_only_and_pure_changes(self):
        need, out = self.run_push({"docs/guide.md": "changed\n"}, docs_only="true", force="true")
        self.assertEqual(need, "true")
        self.assertIn("forced", out)
        need, _ = self.run_push({"src/workro/pure_mod.py": "X = 1\n"}, force="false")
        self.assertEqual(need, "false")


class TestPRSelection(unittest.TestCase):
    def test_pr_matrix_keeps_macos_py312(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        lines = _prepare_yaml_lines(workflow)
        for index, (_, line) in enumerate(lines):
            key, value = _split_yaml_key_value(line) or (None, None)
            if key != "matrix":
                continue
            base, _, end = _parse_matrix_block(lines, index, value)
            if "macos-latest" in base.get("os", []):
                break
        else:
            self.fail("CI macOS test matrix is missing")

        self.assertIn("3.12", base.get("python-version", []))
        if value.startswith("{"):
            flow, _ = _collect_balanced_flow(lines, index, value)
            keys = _parse_yaml_flow_mapping(flow)
        else:
            child_indent = lines[index + 1][0]
            keys = {
                entry[0] for indent, line in lines[index + 1:end + 1]
                if indent == child_indent and (entry := _split_yaml_key_value(line))
            }
        self.assertNotIn("exclude", keys, "CI must run the macOS matrix entry on pull requests")

    def test_macos_job_is_gated_on_plan_and_ubuntu_checks_are_not(self):
        jobs = workflow_jobs(WORKFLOW.read_text(encoding="utf-8"))
        name = "    name: test (${{ matrix.label }}, py${{ matrix.python-version }})\n"

        plan = jobs["plan"]
        self.assertIn("    runs-on: ubuntu-latest\n", plan)
        self.assertIn("      docs_only: ${{ steps.scope.outputs.docs_only }}\n", plan)
        self.assertIn("      need_macos: ${{ steps.macos.outputs.need_macos }}\n", plan)
        self.assertIn("python3 scripts/ci/select_pr_tests.py --runner-os macOS", plan)
        self.assertIn("python3 scripts/ci/changed_paths.py --runner-os macOS", plan)
        self.assertNotIn("macos-latest", plan)

        macos = jobs["test-macos"]
        self.assertIn("    needs: plan\n", macos)
        self.assertIn("    if: needs.plan.outputs.need_macos == 'true'\n", macos)
        self.assertIn(name, macos)

        ubuntu = jobs["test"]
        self.assertIn(name, ubuntu)
        self.assertNotIn("needs:", ubuntu)
        self.assertNotIn("macos", ubuntu.split("    steps:", 1)[0])
        self.assertNotIn("need_macos", ubuntu)
        labels = re.findall(r"(?m)^\s+label: (\S+)\n\s+python-version: \"([0-9.]+)\"$", ubuntu)
        self.assertEqual(labels, [("ubuntu-latest", "3.9"), ("ubuntu-latest", "3.12")])

    def test_workflow_dispatch_force_macos_defaults_false(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        trigger = workflow.split("  workflow_dispatch:\n", 1)[1].split("\n\n", 1)[0]
        self.assertIn("      force_macos:\n", trigger)
        self.assertIn("        type: boolean\n", trigger)
        self.assertIn("        default: false", trigger)
        self.assertIn("FORCE_MACOS: ${{ inputs.force_macos }}", workflow_jobs(workflow)["plan"])

    def select(self, changed, **kwargs):
        result = run_selector(changed, **kwargs)
        self.assertEqual(result.returncode, 0, os.fsdecode(result.stderr))
        return set(os.fsdecode(result.stdout).split("\0")) - {""}

    def require_changed_tests(self, changed_tests, selected):
        self.assertFalse(changed_tests - selected, "Changed tests missing from PR selection")

    def test_pr_178_includes_changed_tests_alongside_fixed_selection(self):
        selected = self.select(PR_178_CHANGED, fixed=FIXED)
        self.require_changed_tests(CLAUDE_TESTS, selected)
        self.assertTrue(set(FIXED) <= selected)

    def test_pr_178_includes_claude_dispatch_script_on_macos(self):
        selected = self.select(PR_178_CHANGED, fixed=FIXED, runner_os="macOS")
        self.assertIn("tests/test_claude_cloud_dispatch_script.py", selected)

    def test_macos_includes_repo_tests_using_helpers_or_positional_timeouts(self):
        modules = [
            "tests/test_cli_route_egress.py",
            "tests/test_exec_local_config.py",
            "tests/test_handover_examples.py",
            "tests/test_launch_model.py",
            "tests/test_split_validation_scenarios.py",
            "tests/test_vm_lease_scenarios.py",
        ]
        selected = self.select(modules, runner_os="macOS")
        for module in modules:
            with self.subTest(module=module):
                self.assertIn(module, selected)

    def test_macos_follows_transitive_test_helpers_without_looping_on_cycles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {
                "tests/test_helper_only.py": "from tests import _first\n",
                "tests/_first.py": "from .nested import second\n",
                "tests/nested/second.py": "import subprocess\n",
                "tests/test_bare_import.py": "import _first\n",
                "tests/test_pure_cycle.py": "from tests import _cycle_a\n",
                "tests/_cycle_a.py": "from . import _cycle_b\n",
                "tests/_cycle_b.py": "from . import _cycle_a\n",
            }
            for name, content in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            selected = self.select(list(files), root=root, runner_os="macOS")
            self.assertEqual(selected, {"tests/test_helper_only.py", "tests/test_bare_import.py"})

    def test_macos_treats_a_positional_wait_argument_as_a_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            test = "tests/test_positional_wait.py"
            path = root / test
            path.parent.mkdir()
            path.write_text("from threading import Event\nEvent().wait(5)\n", encoding="utf-8")
            self.assertEqual(self.select([test], root=root, runner_os="macOS"), {test})

    def test_macos_filters_changed_modules_and_fixed_node_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            pure = "tests/test_logic.py"
            shell = "tests/test_shell.py"
            wait = "tests/test_wait.py"
            (root / pure).write_text("import os\nassert os.path.join('a', 'b') == 'a/b'\n", encoding="utf-8")
            (root / shell).write_text("from os import fork as spawn\n", encoding="utf-8")
            (root / wait).write_text("import time as clock\ndeadline = clock.time() + 1\n", encoding="utf-8")
            fixed = [f"{pure}::test_logic", f"{wait}::test_wait"]
            self.assertEqual(self.select([shell], root=root, fixed=fixed, runner_os="macOS"), {shell, fixed[1]})
            self.assertEqual(self.select([pure, shell], root=root, fixed=fixed), {pure, shell, fixed[1]})

    def test_workflow_passes_when_macos_selection_is_empty(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        step = workflow.split("      - name: Run pytest suite (fail on skip)\n", 1)[1]
        run = step.split("        run: |\n", 1)[1].split("\n      - name:", 1)[0]
        fixture_commands = r"""
git() { printf 'tests/test_logic.py\0'; }
python() {
    if [[ "$1" != scripts/ci/select_pr_tests.py ]]; then
        echo 'Unexpected Python invocation for empty selection' >&2
        return 1
    fi
    # Exercise the real selector with the workflow's options and one fixed fixture.
    "$TEST_PYTHON" "$TEST_SELECTOR" "$2" "$3" tests/test_logic.py
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests/test_logic.py").write_text("assert 2 + 2 == 4\n", encoding="utf-8")
            result = subprocess.run(
                ["bash", "-c", fixture_commands + textwrap.dedent(run)],
                cwd=root,
                env=dict(os.environ, GITHUB_EVENT_NAME="pull_request", RUNNER_OS="macOS",
                         PR_BASE_SHA="fixture", TEST_PYTHON=sys.executable, TEST_SELECTOR=str(SELECTOR)),
                capture_output=True,
                text=True,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("No selected PR tests require macOS.", result.stdout)

    def test_macos_selection_is_empty_for_docs_and_pure_linux_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, content in PLAN_FIXTURE.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            docs = ["README.md", "docs/guide.md"]
            pure = ["src/workro/pure_mod.py", "tests/test_pure.py", "vendor/linux/setup.sh"]
            macos = ["src/workro/proc_mod.py"]
            self.assertEqual(self.select(docs, root=root, runner_os="macOS"), set())
            self.assertEqual(self.select(pure, root=root, runner_os="macOS"), set())
            self.assertEqual(self.select(pure, root=root), {"tests/test_pure.py"})
            self.assertEqual(self.select(macos, root=root, runner_os="macOS"), {"tests/test_proc.py"})
            self.assertEqual(self.select(docs + pure + macos, root=root, runner_os="macOS"), {"tests/test_proc.py"})

    def test_changed_test_omission_is_detected(self):
        changed = {"tests/test_claude_cloud.py"}
        selected = self.select(changed, fixed=FIXED)
        with self.assertRaisesRegex(AssertionError, "Changed tests missing from PR selection"):
            self.require_changed_tests(changed, set(FIXED))
        self.require_changed_tests(changed, selected)

    def test_source_module_only_selects_referencing_tests(self):
        selected = self.select(["src/workro/cursor_cloud.py"])
        self.assertTrue({"tests/test_cursor_cloud.py", "tests/test_claude_cloud.py"} <= selected)
        self.assertIn("tests/test_docs_cli.py", selected)
        self.assertNotIn("tests/test_readme_paths.py", selected)

    def test_script_path_and_basename_in_nested_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {
                "scripts/cloud/run-tool.sh": "#!/bin/sh\n",
                "scripts/cloud/helper.py": "VALUE = 1\n",
                "bin/run-other": "#!/bin/sh\n",
                "tests/nested/test_path.py": 'SCRIPT = "scripts/cloud/run-tool.sh"\n',
                "tests/nested/test_basename.py": 'SCRIPT = "run-other"\n',
                "tests/nested/test_import.py": "from scripts.cloud import helper\n",
                "tests/test_unrelated.py": 'SCRIPT = "run-tool.sh.bak"\n',
                "tests/test_deleted_tool.py": 'SCRIPT = "scripts/deleted.sh"\n',
            }
            for name, content in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            selected = self.select(
                [
                    "scripts/cloud/run-tool.sh", "scripts/cloud/helper.py", "bin/run-other",
                    "scripts/deleted.sh", "tests/test_deleted.py",
                ],
                root=root,
            )
            self.assertEqual(selected, {
                "tests/nested/test_path.py", "tests/nested/test_basename.py", "tests/nested/test_import.py",
            })

    def test_vendor_script_selects_referencing_tests_only(self):
        agy_dispatch = "vendor/legacy/scripts/cloud/agy-dispatch.sh"
        unrelated_vendor = "vendor/legacy/scripts/console/instabox-tiers.json"
        expected = {"tests/test_vendor_legacy_smoke.py", "tests/test_vendor_wait_ask.py"}

        selected_pr = self.select([agy_dispatch])
        self.assertTrue(expected <= selected_pr)
        self.assertNotIn("tests/test_readme_paths.py", selected_pr)
        self.assertTrue(expected.isdisjoint(self.select([unrelated_vendor])))

        selected_changed = set(
            changed_paths.select_tests_from_diff(f"M\0{agy_dispatch}\0".encode("utf-8"), ROOT)
        )
        self.assertTrue(expected <= selected_changed)
        self.assertNotIn("tests/test_readme_paths.py", selected_changed)
        self.assertTrue(
            expected.isdisjoint(
                changed_paths.select_tests_from_diff(
                    f"M\0{unrelated_vendor}\0".encode("utf-8"), ROOT
                )
            )
        )

    def test_vendor_path_fixture_selects_matching_basename_and_excludes_unrelated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            self._write_fixture_tree(root, {
                "vendor/legacy/scripts/cloud/agy-dispatch.sh": "#!/bin/sh\n",
                "vendor/legacy/scripts/cloud/unrelated-tool.sh": "#!/bin/sh\n",
                "tests/test_vendor_legacy_smoke.py": 'SCRIPT = "agy-dispatch.sh"\n',
                "tests/test_vendor_wait_ask.py": 'SCRIPT = "agy-dispatch.sh"\n',
                "tests/test_other.py": 'SCRIPT = "other-tool.sh"\n',
            })
            expected = {"tests/test_vendor_legacy_smoke.py", "tests/test_vendor_wait_ask.py"}
            agy = "vendor/legacy/scripts/cloud/agy-dispatch.sh"
            unrelated = "vendor/legacy/scripts/cloud/unrelated-tool.sh"

            self.assertEqual(self.select([agy], root=root), expected)
            self.assertEqual(self.select([unrelated], root=root), set())
            self.assertEqual(
                set(changed_paths.select_tests_from_diff(f"M\0{agy}\0".encode("utf-8"), root)),
                expected,
            )
            self.assertEqual(
                set(changed_paths.select_tests_from_diff(f"D\0{agy}\0".encode("utf-8"), root)),
                expected,
            )
            self.assertEqual(
                changed_paths.select_tests_from_diff(f"M\0{unrelated}\0".encode("utf-8"), root),
                [],
            )

    def test_entire_changed_module_supersedes_fixed_node_id(self):
        changed = ["tests/test_vendor_legacy_smoke.py"]
        self.assertEqual(self.select(changed, fixed=FIXED), {FIXED[0], *changed})

    def test_selection_error_exits_nonzero_without_partial_output(self):
        result = run_selector(["tests/test_claude_cloud.py", "../outside.py"], fixed=FIXED)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"invalid changed path", result.stderr)
        self.assertEqual(result.stdout, b"")

    def _write_fixture_tree(self, root, files):
        for name, content in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    def test_module_dependents_follows_facade_reexport_and_wires_select_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            self._write_fixture_tree(root, {
                "src/workro/__init__.py": "",
                "src/workro/facade.py": (
                    "from .mid_facade import *\n"
                    "raise RuntimeError('must not execute facade')\n"
                ),
                "src/workro/mid_facade.py": (
                    "from .sub_leaf import leaf_fn\n"
                    "raise RuntimeError('must not execute mid_facade')\n"
                ),
                "src/workro/sub_leaf.py": (
                    "def leaf_fn():\n    return 1\n"
                    "raise RuntimeError('must not execute sub_leaf')\n"
                ),
                "src/workro/pkg/__init__.py": "from .impl import pkg_fn\n",
                "src/workro/pkg/impl.py": "def pkg_fn():\n    return 2\n",
                "src/workro/other.py": "VALUE = 2\n",
                "tests/__init__.py": "",
                "tests/test_via_facade.py": (
                    "from workro import facade\n"
                    "raise RuntimeError('must not execute test')\n"
                ),
                "tests/nested/test_facade_attr.py": "from workro.facade import leaf_fn\n",
                "tests/test_pkg_facade.py": "from workro.pkg import pkg_fn\n",
                "tests/test_unrelated.py": "from workro import other\n",
            })
            deps = select_pr_tests.module_dependents(["src/workro/sub_leaf.py"], root)
            self.assertEqual(deps, ["tests/nested/test_facade_attr.py", "tests/test_via_facade.py"])
            selected = self.select(["src/workro/sub_leaf.py"], root=root)
            self.assertEqual(selected, {"tests/nested/test_facade_attr.py", "tests/test_via_facade.py"})

            pkg_deps = select_pr_tests.module_dependents(["src/workro/pkg/impl.py"], root)
            self.assertEqual(pkg_deps, ["tests/test_pkg_facade.py"])
            self.assertEqual(self.select(["src/workro/pkg/impl.py"], root=root), {"tests/test_pkg_facade.py"})

    def test_module_dependents_follows_shared_test_helpers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            self._write_fixture_tree(root, {
                "src/workro/__init__.py": "",
                "src/workro/target.py": "VALUE = 1\n",
                "src/workro/unrelated.py": "VALUE = 2\n",
                "scripts/lib/tool_core.py": "FLAG = True\n",
                "scripts/lib/tool_facade.py": "from .tool_core import FLAG\n",
                "tests/__init__.py": "",
                "tests/_helpers_shared.py": "from workro import target\n",
                "tests/_helpers_script.py": "from scripts.lib import tool_facade\n",
                "tests/test_uses_helper.py": "from tests import _helpers_shared\n",
                "tests/test_uses_bare_helper.py": "import _helpers_shared\n",
                "tests/test_uses_script_helper.py": "from tests._helpers_script import tool_facade\n",
                "tests/test_unrelated.py": "from workro import unrelated\n",
            })
            expected_workro = ["tests/test_uses_bare_helper.py", "tests/test_uses_helper.py"]
            self.assertEqual(select_pr_tests.module_dependents(["src/workro/target.py"], root), expected_workro)
            self.assertEqual(self.select(["src/workro/target.py"], root=root), set(expected_workro))

            # Changing the test helper itself selects all tests depending on it.
            self.assertEqual(select_pr_tests.module_dependents(["tests/_helpers_shared.py"], root), expected_workro)
            self.assertEqual(self.select(["tests/_helpers_shared.py"], root=root), set(expected_workro))

            # Changing a scripts/ submodule imported via facade + helper selects its test.
            self.assertEqual(
                select_pr_tests.module_dependents(["scripts/lib/tool_core.py"], root),
                ["tests/test_uses_script_helper.py"],
            )
            self.assertEqual(
                self.select(["scripts/lib/tool_core.py"], root=root),
                {"tests/test_uses_script_helper.py"},
            )

    def test_module_dependents_handles_import_cycles_without_infinite_recursion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            self._write_fixture_tree(root, {
                "src/workro/__init__.py": "",
                "src/workro/cycle_a.py": "from . import cycle_b\n",
                "src/workro/cycle_b.py": "from . import cycle_a\n",
                "tests/__init__.py": "",
                "tests/_helper_a.py": "from . import _helper_b\nfrom workro import cycle_a\n",
                "tests/_helper_b.py": "from . import _helper_a\n",
                "tests/test_cycle_entry.py": "from tests import _helper_b\n",
                "tests/test_unrelated.py": "import os\n",
            })
            self.assertEqual(
                select_pr_tests.module_dependents(["src/workro/cycle_b.py"], root),
                ["tests/test_cycle_entry.py"],
            )
            self.assertEqual(
                self.select(["src/workro/cycle_b.py"], root=root),
                {"tests/test_cycle_entry.py"},
            )

    def test_module_dependents_excludes_unrelated_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            self._write_fixture_tree(root, {
                "src/workro/__init__.py": "",
                "src/workro/changed_mod.py": "A = 1\n",
                "src/workro/isolated_mod.py": "B = 2\n",
                "tests/__init__.py": "",
                "tests/_helper_isolated.py": "from workro import isolated_mod\n",
                "tests/test_changed.py": "from workro import changed_mod\n",
                "tests/test_isolated.py": "from tests import _helper_isolated\n",
                "tests/test_pure.py": "assert 1 + 1 == 2\n",
            })
            self.assertEqual(
                select_pr_tests.module_dependents(["src/workro/changed_mod.py"], root),
                ["tests/test_changed.py"],
            )
            self.assertEqual(
                self.select(["src/workro/changed_mod.py"], root=root),
                {"tests/test_changed.py"},
            )
            self.assertEqual(
                select_pr_tests.module_dependents(["README.md", "src/workro/missing.py", "tests/test_pure.py"], root),
                [],
            )
            with self.assertRaises(ValueError):
                select_pr_tests.module_dependents(["../outside.py"], root)
