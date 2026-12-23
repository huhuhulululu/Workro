import json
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
    UBUNTU_PR_ALWAYS_ON_TARGETS,
    _collect_balanced_flow,
    _parse_matrix_block,
    _parse_yaml_flow_mapping,
    _prepare_yaml_lines,
    _split_yaml_key_value,
)


ROOT = Path(__file__).resolve().parents[1]
SELECTOR = ROOT / "scripts/ci/select_pr_tests.py"
CHANGED_PATHS_SCRIPT = ROOT / "scripts/ci/changed_paths.py"
WORKFLOW = ROOT / ".github/workflows/ci.yml"
LINUX_ONLY_CLASS = "tests/test_remote_dispatch.py::RunWaitProcessGroupTests"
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
        root = Path(os.path.realpath(tmp)) / "repo"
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
            clone = origin.parent / "clone"
            git(origin.parent, "clone", "-q", "--depth=2", "--branch", "feature", f"file://{origin}", str(clone))
            with self.assertRaises(subprocess.CalledProcessError):
                git(clone, "cat-file", "-e", f"{base}^{{commit}}")
            git(clone, "remote", "set-url", "origin", str(origin.parent / "missing-origin"))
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
        self.assertIn("    needs: [plan, plan-py39, plan-py312, part-py39, part-py312]\n", ubuntu)
        self.assertIn(
            "    if: always() && (github.event_name != 'pull_request' || github.event.pull_request.draft == false)\n",
            ubuntu,
        )
        self.assertNotIn("macos", ubuntu.split("    steps:", 1)[0])
        self.assertNotIn("need_macos", ubuntu)
        labels = re.findall(r"(?m)^\s+label: (\S+)\n\s+python-version: \"([0-9.]+)\"$", ubuntu)
        self.assertEqual(labels, [("ubuntu-latest", "3.9"), ("ubuntu-latest", "3.12")])
        self.assertIn("    needs: plan\n", jobs["plan-py39"])
        self.assertIn("    needs: plan\n", jobs["plan-py312"])
        self.assertIn("    needs: [plan, plan-py39]\n", jobs["part-py39"])
        self.assertIn("    needs: [plan, plan-py312]\n", jobs["part-py312"])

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
            root = Path(os.path.realpath(tmp))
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
            root = Path(os.path.realpath(tmp))
            test = "tests/test_positional_wait.py"
            path = root / test
            path.parent.mkdir()
            path.write_text("from threading import Event\nEvent().wait(5)\n", encoding="utf-8")
            self.assertEqual(self.select([test], root=root, runner_os="macOS"), {test})

    def test_macos_filters_changed_modules_and_fixed_node_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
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
            root = Path(os.path.realpath(tmp))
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
            root = Path(os.path.realpath(tmp))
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
            root = Path(os.path.realpath(tmp))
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


def _pytest_step_run(workflow_text):
    marker = "      - name: Run pytest suite (fail on skip)\n"
    parts = workflow_text.split(marker)
    if len(parts) != 2:
        raise AssertionError("expected exactly one Run pytest suite (fail on skip) step")
    run_block = parts[1].split("        run: |\n", 1)[1].split("\n      - name:", 1)[0]
    return textwrap.dedent(run_block)


class TestWorkflowPRRunnerScope(unittest.TestCase):
    """Execute the real ci.yml pull_request pytest step on macOS and Ubuntu runner modes."""

    def setUp(self):
        self.run_block = _pytest_step_run(WORKFLOW.read_text(encoding="utf-8"))

    def _run_pr_step(
        self,
        *,
        runner_os,
        diff_paths=(),
        changed_path_bytes=b"",
        deselect_override=None,
        skip_xml="",
        xdist_available=True,
        parallel_rc=0,
        serial_rc=0,
        junit_capture_dir=None,
        serial_marker_path=None,
        cwd=ROOT,
    ):
        shim = textwrap.dedent("""
            _record_call() {
                "$TEST_PYTHON" -I -B -c 'import json, sys; open(sys.argv[1], "a", encoding="utf-8").write(json.dumps(sys.argv[2:]) + "\\n")' "$TEST_CALL_LOG" "$@"
            }
            git() {
                cat "$TEST_GIT_DIFF_FILE"
            }
            python() {
                if [[ "$1" == "scripts/ci/select_pr_tests.py" ]]; then
                    shift
                    _record_call select_pr_tests "$@"
                    "$TEST_PYTHON" -I -B "$TEST_SELECTOR" "$@"
                elif [[ "$1" == "scripts/ci/changed_paths.py" ]]; then
                    shift
                    _record_call changed_paths "$@"
                    if [[ -n "${TEST_DESELECT_FILE:-}" ]]; then
                        cat "$TEST_DESELECT_FILE"
                    else
                        "$TEST_PYTHON" -I -B "$TEST_CHANGED_PATHS" "$@"
                    fi
                elif [[ "$1" == "-c" && "${2:-}" == "import xdist" ]]; then
                    _record_call xdist_check "$@"
                    [[ "${TEST_XDIST_AVAILABLE:-1}" == "1" ]]
                elif [[ "$1" == "-m" && "$2" == "pytest" ]]; then
                    shift 2
                    _record_call pytest "$@"
                    junit=""
                    has_workro_run=0
                    for arg in "$@"; do
                        case "$arg" in
                            --junitxml=*) junit="${arg#--junitxml=}" ;;
                            tests/test_workro_run.py|tests/test_workro_run.py::*) has_workro_run=1 ;;
                        esac
                    done
                    junit_name="$(basename "$junit")"
                    rc=0
                    if [[ "$junit_name" == "parallel.xml" ]]; then
                        rc="${TEST_PARALLEL_RC:-0}"
                    elif [[ "$junit_name" == "serial.xml" ]]; then
                        rc="${TEST_SERIAL_RC:-0}"
                    fi
                    if [[ "$has_workro_run" -eq 1 && -n "${TEST_SERIAL_MARKER:-}" ]]; then
                        printf 'ran\\n' > "$TEST_SERIAL_MARKER"
                    fi
                    if [[ "$TEST_SKIP_XML" == "any" || ( -n "$TEST_SKIP_XML" && "$junit_name" == "$TEST_SKIP_XML" ) ]]; then
                        printf '%s\\n' '<testsuite><testcase classname="c" name="t"><skipped type="pytest.skip"/></testcase></testsuite>' > "$junit"
                    elif [[ "$rc" -ne 0 ]]; then
                        printf '%s\\n' '<testsuite><testcase classname="c" name="t"><failure message="boom"/></testcase></testsuite>' > "$junit"
                    else
                        printf '%s\\n' '<testsuite><testcase classname="c" name="t"/></testsuite>' > "$junit"
                    fi
                    if [[ -n "${TEST_JUNIT_CAPTURE_DIR:-}" ]]; then
                        cp "$junit" "$TEST_JUNIT_CAPTURE_DIR/$junit_name"
                    fi
                    return "$rc"
                else
                    "$TEST_PYTHON" -I -B "$@"
                fi
            }
        """)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(os.path.realpath(tmp))
            home = base / "home"
            home.mkdir()
            diff_file = base / "git-diff.bin"
            diff_file.write_bytes(b"".join(os.fsencode(p) + b"\0" for p in diff_paths))
            changed_file = base / "changed-path-tests"
            changed_file.write_bytes(changed_path_bytes)
            call_log = base / "calls.jsonl"
            call_log.write_text("", encoding="utf-8")
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(home),
                "TMPDIR": str(base),
                "GITHUB_EVENT_NAME": "pull_request",
                "RUNNER_OS": runner_os,
                "PR_BASE_SHA": "fixture-base",
                "CI_CHANGED_PATH_TESTS_LIST": str(changed_file),
                "TEST_PYTHON": sys.executable,
                "TEST_SELECTOR": str(SELECTOR),
                "TEST_CHANGED_PATHS": str(CHANGED_PATHS_SCRIPT),
                "TEST_GIT_DIFF_FILE": str(diff_file),
                "TEST_CALL_LOG": str(call_log),
                "TEST_SKIP_XML": skip_xml,
                "TEST_XDIST_AVAILABLE": "1" if xdist_available else "0",
                "TEST_PARALLEL_RC": str(parallel_rc),
                "TEST_SERIAL_RC": str(serial_rc),
            }
            if junit_capture_dir is not None:
                env["TEST_JUNIT_CAPTURE_DIR"] = str(junit_capture_dir)
            if serial_marker_path is not None:
                env["TEST_SERIAL_MARKER"] = str(serial_marker_path)
            if deselect_override is not None:
                deselect_file = base / "deselect.bin"
                deselect_file.write_bytes(deselect_override)
                env["TEST_DESELECT_FILE"] = str(deselect_file)

            result = subprocess.run(
                ["bash", "-c", shim + "\n" + self.run_block],
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
            )
            calls = [
                json.loads(line)
                for line in call_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        return result, calls

    def test_macos_pr_skips_always_on_runs_parallel_with_deselect_and_serial_workro_run(self):
        result, calls = self._run_pr_step(
            runner_os="macOS",
            diff_paths=[
                "tests/test_remote_dispatch.py",
                "tests/test_vm_adapter.py",
                "tests/test_workro_run.py",
            ],
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        select_calls = [c[1:] for c in calls if c[0] == "select_pr_tests"]
        self.assertEqual(select_calls, [["--runner-os", "macOS"]])

        changed_calls = [c[1:] for c in calls if c[0] == "changed_paths"]
        self.assertEqual(changed_calls, [["--runner-os", "macOS", "--linux-only"]])

        pytest_calls = [c[1:] for c in calls if c[0] == "pytest"]
        self.assertEqual(len(pytest_calls), 2, pytest_calls)
        parallel, serial = pytest_calls

        self.assertEqual(parallel[:5], ["-n", "auto", "--dist", "loadfile", "-q"])
        parallel_targets = [a for a in parallel[5:] if not a.startswith("-")]
        self.assertEqual(parallel_targets, ["tests/test_remote_dispatch.py", "tests/test_vm_adapter.py"])
        for fixed_target in UBUNTU_PR_ALWAYS_ON_TARGETS:
            self.assertNotIn(fixed_target, parallel_targets)
        self.assertIn(f"--deselect={LINUX_ONLY_CLASS}", parallel)
        self.assertTrue(any(a.startswith("--junitxml=") and a.endswith("/parallel.xml") for a in parallel))

        self.assertEqual(serial[0], "-q")
        self.assertNotIn("-n", serial)
        serial_targets = [a for a in serial[1:] if not a.startswith("-")]
        self.assertEqual(serial_targets, ["tests/test_workro_run.py"])
        self.assertIn(f"--deselect={LINUX_ONLY_CLASS}", serial)
        self.assertTrue(any(a.startswith("--junitxml=") and a.endswith("/serial.xml") for a in serial))

    def test_macos_pr_parallel_only_serial_only_and_empty_selection(self):
        # 1) Parallel-only selection (no tests/test_workro_run.py)
        result, calls = self._run_pr_step(
            runner_os="macOS",
            diff_paths=["tests/test_remote_dispatch.py"],
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        pytest_calls = [c[1:] for c in calls if c[0] == "pytest"]
        self.assertEqual(len(pytest_calls), 1, pytest_calls)
        self.assertEqual(pytest_calls[0][:5], ["-n", "auto", "--dist", "loadfile", "-q"])
        self.assertEqual(
            [a for a in pytest_calls[0][5:] if not a.startswith("-")],
            ["tests/test_remote_dispatch.py"],
        )
        self.assertIn(f"--deselect={LINUX_ONLY_CLASS}", pytest_calls[0])

        # 2) Serial-only selection (only tests/test_workro_run.py)
        result, calls = self._run_pr_step(
            runner_os="macOS",
            diff_paths=["tests/test_workro_run.py"],
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        pytest_calls = [c[1:] for c in calls if c[0] == "pytest"]
        self.assertEqual(len(pytest_calls), 1, pytest_calls)
        self.assertEqual(pytest_calls[0][0], "-q")
        self.assertNotIn("-n", pytest_calls[0])
        self.assertEqual(
            [a for a in pytest_calls[0][1:] if not a.startswith("-")],
            ["tests/test_workro_run.py"],
        )
        self.assertIn(f"--deselect={LINUX_ONLY_CLASS}", pytest_calls[0])

        # 3) Empty macOS selection (no platform-sensitive paths changed) exits 0 cleanly
        result, calls = self._run_pr_step(
            runner_os="macOS",
            diff_paths=["README.md"],
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("No selected PR tests require macOS.", result.stdout)
        self.assertEqual([c[0] for c in calls], ["select_pr_tests"])
        self.assertEqual(calls[0][1:], ["--runner-os", "macOS"])

        # Negative contrast: passing the Ubuntu always-on list on macOS would NOT be empty.
        with_fixed = run_selector(["README.md"], fixed=UBUNTU_PR_ALWAYS_ON_TARGETS, runner_os="macOS")
        self.assertEqual(with_fixed.returncode, 0, os.fsdecode(with_fixed.stderr))
        leaked = set(os.fsdecode(with_fixed.stdout).split("\0")) - {""}
        self.assertTrue(
            {"tests/test_boundary.py", "tests/test_cli.py"} <= leaked,
            f"expected platform-sensitive always-on targets when fixed list is passed: {leaked}",
        )

    def _ubuntu_plan_run(self):
        workflow_text = WORKFLOW.read_text(encoding="utf-8")
        marker = "      - name: Plan Ubuntu test shares\n"
        parts = workflow_text.split(marker)
        self.assertEqual(len(parts), 2)
        run_block = parts[1].split("        run: |\n", 1)[1].split("\n      - name:", 1)[0]
        return textwrap.dedent(run_block)

    def _run_ubuntu_fanout(
        self,
        *,
        event="pull_request",
        docs_only=False,
        diff_paths=(),
        changed_status_bytes=b"",
        changed_path_override=None,
        xdist_available=True,
        skip_phase="",
        suite_rc=0,
        serial_rc=0,
    ):
        plan_run = self._ubuntu_plan_run()
        active_py = f"{sys.version_info[0]}.{sys.version_info[1]}"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(os.path.realpath(tmp))
            home = base / "home"
            home.mkdir()
            tools = base / "bin"
            tools.mkdir()
            diff_name_only = base / "diff-name-only.bin"
            diff_name_only.write_bytes(b"".join(os.fsencode(p) + b"\0" for p in diff_paths))
            diff_name_status = base / "diff-name-status.bin"
            diff_name_status.write_bytes(changed_status_bytes)
            call_log = base / "calls.jsonl"
            call_log.write_text("", encoding="utf-8")
            gh_output = base / "gh-output"
            gh_output.write_text("", encoding="utf-8")
            plan_path = base / "ci-plan" / "plan.json"
            results_dir = base / "ci-results"
            record_path = base / "ci-record"

            git_stub = tools / "git"
            git_stub.write_text(
                "#!/usr/bin/env bash\n"
                "if [[ \"$1\" == diff && \"$2\" == --name-only ]]; then\n"
                "  cat \"$TEST_DIFF_NAME_ONLY\"\n"
                "elif [[ \"$1\" == diff && \"$2\" == --name-status ]]; then\n"
                "  cat \"$TEST_DIFF_NAME_STATUS\"\n"
                "else\n"
                "  exec \"$REAL_GIT\" \"$@\"\n"
                "fi\n",
                encoding="utf-8",
            )
            git_stub.chmod(0o755)

            py_stub = tools / "python"
            py_stub.write_text(
                f"#!{sys.executable}\n"
                + textwrap.dedent("""
                    import json
                    import os
                    from pathlib import Path
                    import subprocess
                    import sys

                    args = sys.argv[1:]
                    def rec(*items):
                        with Path(os.environ["TEST_CALL_LOG"]).open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps(list(items)) + "\\n")

                    def synth_nodes(target):
                        if "::" in target:
                            return [target]
                        if target == "tests/test_workro_run.py":
                            return ["tests/test_workro_run.py::Serial::test_one", "tests/test_workro_run.py::Serial::test_two"]
                        if target == "tests/test_s1b_go.py":
                            return [f"tests/test_s1b_go.py::Go::test_{i:02d}" for i in range(6)]
                        if target == "tests/test_w4_regate.py":
                            return [f"tests/test_w4_regate.py::Regate::test_{i:02d}" for i in range(3)]
                        return [f"{target}::Suite::test_ok"]

                    if args and args[0] == "scripts/ci/select_pr_tests.py":
                        rec("select_pr_tests", *args[1:])
                        os.execv(os.environ["TEST_PYTHON"], [os.environ["TEST_PYTHON"], "-I", "-B", os.environ["TEST_SELECTOR"], *args[1:]])
                    if args and args[0] == "scripts/ci/changed_paths.py":
                        rec("changed_paths", *args[1:])
                        override = os.environ.get("TEST_CHANGED_OVERRIDE")
                        if override:
                            sys.stdout.buffer.write(Path(override).read_bytes())
                            sys.exit(0)
                        os.execv(os.environ["TEST_PYTHON"], [os.environ["TEST_PYTHON"], "-I", "-B", os.environ["TEST_CHANGED_PATHS"], *args[1:]])
                    if args == ["-c", "import xdist"]:
                        rec("xdist_check", *args)
                        sys.exit(0 if os.environ["TEST_XDIST_AVAILABLE"] == "1" else 1)
                    if args[:2] == ["-m", "pytest"] and "--collect-only" in args:
                        rec("collect", *args[2:])
                        if "tests" in args:
                            for t in ("tests/test_readings.py", "tests/test_s1b_go.py", "tests/test_w4_regate.py"):
                                print("\\n".join(synth_nodes(t)))
                        else:
                            for t in [a for a in args if a.startswith("tests/")]:
                                print("\\n".join(synth_nodes(t)))
                        sys.exit(0)
                    if args[:2] == ["-m", "pytest"]:
                        rec("pytest", *args[2:])
                        junit = next(a.split("=", 1)[1] for a in args if a.startswith("--junitxml="))
                        targets = [a for a in args if a.startswith("tests/")]
                        phase = "serial" if targets and targets[0].startswith("tests/test_workro_run.py") else "suite"
                        rc = int(os.environ.get("TEST_SERIAL_RC" if phase == "serial" else "TEST_SUITE_RC", "0"))
                        skip_phase = os.environ.get("TEST_SKIP_PHASE", "")
                        skipped = skip_phase == "any" or skip_phase == phase
                        cases = []
                        for target in targets:
                            for nid in synth_nodes(target):
                                pieces = nid.split("::")
                                cls = ".".join([pieces[0][:-3].replace("/", "."), *pieces[1:-1]])
                                inner = '<skipped type="pytest.skip"/>' if skipped else ('<failure message="boom"/>' if rc != 0 else "")
                                cases.append(f'<testcase classname="{cls}" name="{pieces[-1]}">{inner}</testcase>')
                        Path(junit).write_text("<testsuite>" + "".join(cases) + "</testsuite>", encoding="utf-8")
                        rec("junit", Path(junit).name, "<failure" in Path(junit).read_text(encoding="utf-8"))
                        if rc != 0:
                            print("1 failed in 0.01s")
                        elif skipped:
                            print("1 skipped in 0.01s")
                        else:
                            print(f"{len(cases)} passed in 0.01s")
                        sys.exit(rc)
                    if args[-1:] == ["scripts/leak_scan.py"]:
                        rec("leak")
                        sys.exit(0)
                    os.execv(os.environ["TEST_PYTHON"], [os.environ["TEST_PYTHON"], *args])
                """),
                encoding="utf-8",
            )
            py_stub.chmod(0o755)
            (tools / "python3").symlink_to("python")

            import shutil
            real_git = shutil.which("git")
            env = {
                "PATH": f"{tools}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
                "HOME": str(home),
                "TMPDIR": str(base),
                "RUNNER_TEMP": str(base),
                "GITHUB_EVENT_NAME": event,
                "GITHUB_OUTPUT": str(gh_output),
                "DOCS_ONLY": "true" if docs_only else "false",
                "PR_BASE_SHA": "fixture-base",
                "WORKRO_GATE_MODE": "plan",
                "WORKRO_GATE_CHECKOUT": "1",
                "WORKRO_GATE_PYTHON_VERSION": active_py,
                "WORKRO_GATE_PLAN": str(plan_path),
                "WORKRO_GATE_RUN_ID": "88",
                "WORKRO_GATE_RUN_ATTEMPT": "1",
                "WORKRO_GATE_STARTED_AT": "1700000000",
                "REAL_GIT": real_git,
                "TEST_PYTHON": sys.executable,
                "TEST_SELECTOR": str(SELECTOR),
                "TEST_CHANGED_PATHS": str(CHANGED_PATHS_SCRIPT),
                "TEST_DIFF_NAME_ONLY": str(diff_name_only),
                "TEST_DIFF_NAME_STATUS": str(diff_name_status),
                "TEST_CALL_LOG": str(call_log),
                "TEST_SKIP_PHASE": skip_phase,
                "TEST_XDIST_AVAILABLE": "1" if xdist_available else "0",
                "TEST_SUITE_RC": str(suite_rc),
                "TEST_SERIAL_RC": str(serial_rc),
            }
            if changed_path_override is not None:
                ov = base / "changed-override.bin"
                ov.write_bytes(changed_path_override)
                env["TEST_CHANGED_OVERRIDE"] = str(ov)

            plan_res = subprocess.run(["bash", "-c", plan_run], cwd=ROOT, env=env, capture_output=True, text=True)
            if plan_res.returncode != 0:
                calls = [json.loads(l) for l in call_log.read_text(encoding="utf-8").splitlines() if l.strip()]
                return plan_res, None, [], None, calls

            outputs = dict(line.split("=", 1) for line in gh_output.read_text(encoding="utf-8").splitlines())
            plan_doc = json.loads(plan_path.read_text(encoding="utf-8"))
            # Every collected case is planned exactly once, whatever the event and part count.
            planned = [case for part in plan_doc["parts"] for case in part["cases"]]
            planned += [case for part in plan_doc["parts"] for path in part["files"]
                        for case in plan_doc["collected"] if case.split("::")[0] == path]
            self.assertEqual(sorted(planned), plan_doc["collected"])
            parts = json.loads(outputs["parts"])
            part_results = []
            for idx in parts:
                part_env = {
                    **env,
                    "WORKRO_GATE_MODE": "part",
                    "WORKRO_GATE_DOCS_ONLY": "1" if docs_only else "0",
                    "WORKRO_GATE_PART_COUNT": outputs["part_count"],
                    "WORKRO_GATE_RESULTS": str(results_dir),
                    "WORKRO_GATE_PART": str(idx),
                }
                part_results.append(
                    subprocess.run(["bash", "scripts/ci/merge_gate.sh"], cwd=ROOT, env=part_env, capture_output=True, text=True)
                )
            join_env = {
                **env,
                "WORKRO_GATE_MODE": "join",
                "WORKRO_GATE_DOCS_ONLY": "1" if docs_only else "0",
                "WORKRO_GATE_PART_COUNT": outputs["part_count"],
                "WORKRO_GATE_RESULTS": str(results_dir),
                "WORKRO_GATE_RECORD": str(record_path),
            }
            join_res = subprocess.run(["bash", "scripts/ci/merge_gate.sh"], cwd=ROOT, env=join_env, capture_output=True, text=True)
            calls = [json.loads(l) for l in call_log.read_text(encoding="utf-8").splitlines() if l.strip()]
            return plan_res, plan_doc, part_results, join_res, calls

    def test_ubuntu_pr_keeps_always_on_list_and_splits_xdist_and_serial_workro_run(self):
        # Sample 1: small selection WITHOUT tests/test_workro_run.py (1 part)
        expected_without = sorted([
            *UBUNTU_PR_ALWAYS_ON_TARGETS,
            "tests/test_readings.py",
            "tests/test_route_scenarios.py",
        ])
        plan_res, plan_doc, part_results, join_res, calls = self._run_ubuntu_fanout(
            diff_paths=["tests/test_readings.py"],
            changed_path_override=b"tests/test_route_scenarios.py\0",
        )
        self.assertEqual(plan_res.returncode, 0, plan_res.stderr)
        self.assertEqual(plan_doc["part_count"], 1)
        self.assertEqual([r.returncode for r in part_results], [0], [r.stderr for r in part_results])
        self.assertEqual(join_res.returncode, 0, join_res.stderr)

        select_calls = [c[1:] for c in calls if c[0] == "select_pr_tests"]
        self.assertEqual(select_calls, [["--runner-os", "Linux", *UBUNTU_PR_ALWAYS_ON_TARGETS]])
        changed_calls = [c[1:] for c in calls if c[0] == "changed_paths"]
        self.assertEqual(changed_calls, [["--runner-os", "Linux"]])

        pytest_calls = [c[1:] for c in calls if c[0] == "pytest"]
        self.assertEqual(len(pytest_calls), 1, pytest_calls)
        parallel_only = pytest_calls[0]
        self.assertIn("-n auto --dist loadfile", " ".join(parallel_only))
        self.assertIn("--durations=10", parallel_only)
        self.assertNotIn("falling back to serial", part_results[0].stdout)
        self.assertEqual(sorted(a for a in parallel_only if a.startswith("tests/")), expected_without)
        self.assertFalse(any(a.startswith("--deselect") for a in parallel_only), parallel_only)

        # Sample 2: small selection WITH tests/test_workro_run.py (1 part, separate serial pytest process)
        plan_res2, plan_doc2, part_results2, join_res2, calls2 = self._run_ubuntu_fanout(
            diff_paths=["tests/test_readings.py", "tests/test_workro_run.py"],
            changed_path_override=b"tests/test_route_scenarios.py\0",
        )
        self.assertEqual(plan_res2.returncode, 0, plan_res2.stderr)
        self.assertEqual(plan_doc2["part_count"], 1)
        self.assertEqual([r.returncode for r in part_results2], [0], [r.stderr for r in part_results2])
        self.assertEqual(join_res2.returncode, 0, join_res2.stderr)

        pytest_calls2 = [c[1:] for c in calls2 if c[0] == "pytest"]
        self.assertEqual(len(pytest_calls2), 2, pytest_calls2)
        parallel, serial = pytest_calls2
        self.assertIn("-n auto --dist loadfile", " ".join(parallel))
        self.assertIn("--durations=10", parallel)
        self.assertIn("--durations=10", serial)
        parallel_targets = [a for a in parallel if a.startswith("tests/")]
        self.assertEqual(sorted(parallel_targets), expected_without)
        self.assertFalse(any(a.startswith("--deselect") for a in parallel), parallel)

        self.assertNotIn("-n", serial)
        self.assertNotIn("--dist", serial)
        serial_targets = [a for a in serial if a.startswith("tests/")]
        self.assertEqual(
            serial_targets,
            ["tests/test_workro_run.py::Serial::test_one", "tests/test_workro_run.py::Serial::test_two"],
        )
        self.assertFalse(any(a.startswith("--deselect") for a in serial), serial)

    def test_ubuntu_pr_falls_back_to_serial_when_xdist_import_fails(self):
        for with_serial in (False, True):
            with self.subTest(with_serial=with_serial):
                diff = ["tests/test_readings.py"]
                if with_serial:
                    diff.append("tests/test_workro_run.py")
                plan, _, parts, join, calls = self._run_ubuntu_fanout(
                    diff_paths=diff, changed_path_override=b"tests/test_route_scenarios.py\0", xdist_available=False,
                )
                self.assertEqual(plan.returncode, 0, plan.stderr)
                self.assertEqual([part.returncode for part in parts], [0])
                self.assertEqual(join.returncode, 0, join.stderr)
                kinds = [call[0] for call in calls]
                self.assertLess(kinds.index("xdist_check"), kinds.index("pytest"))
                self.assertEqual(parts[0].stdout.splitlines().count(
                    "pytest-xdist unavailable; falling back to serial pytest."), 1)
                runs = [call[1:] for call in calls if call[0] == "pytest"]
                self.assertEqual(len(runs), 2 if with_serial else 1)
                for run in runs:
                    self.assertIn("--durations=10", run)
                    self.assertFalse(any(a.startswith("--deselect") or a in ("-n", "--dist") for a in run))
                self.assertCountEqual([a for a in runs[0] if a.startswith("tests/")], [
                    *UBUNTU_PR_ALWAYS_ON_TARGETS, "tests/test_readings.py", "tests/test_route_scenarios.py",
                ])
                if with_serial:
                    self.assertEqual([a for a in runs[1] if a.startswith("tests/")], [
                        "tests/test_workro_run.py::Serial::test_one", "tests/test_workro_run.py::Serial::test_two",
                    ])

    def test_ubuntu_pr_runs_serial_workro_run_and_records_junit_even_when_parallel_fails(self):
        cases = (
            ("parallel_fails_serial_passes", 1, 0),
            ("parallel_passes_serial_fails", 0, 1),
            ("both_fail", 2, 1),
        )
        for label, suite_rc, serial_rc in cases:
            with self.subTest(case=label):
                plan_res, _, part_results, join_res, calls = self._run_ubuntu_fanout(
                    diff_paths=["tests/test_readings.py", "tests/test_workro_run.py"],
                    changed_path_override=b"tests/test_route_scenarios.py\0",
                    suite_rc=suite_rc,
                    serial_rc=serial_rc,
                )
                self.assertEqual(plan_res.returncode, 0, plan_res.stderr)
                self.assertNotEqual(part_results[0].returncode, 0)
                self.assertNotEqual(join_res.returncode, 0)
                pytest_calls = [c[1:] for c in calls if c[0] == "pytest"]
                self.assertEqual(len(pytest_calls), 2, pytest_calls)
                self.assertIn("-n", pytest_calls[0])
                self.assertNotIn("-n", pytest_calls[1])
                self.assertTrue(all(a.startswith("tests/test_workro_run.py::") for a in pytest_calls[1] if a.startswith("tests/")))
                self.assertEqual([c[1:] for c in calls if c[0] == "junit"], [
                    ["suite.xml", suite_rc != 0], ["serial.xml", serial_rc != 0],
                ])
                self.assertIn(["leak"], calls)

    def test_ubuntu_pr_fanout_five_parts_for_s1b_go_push_and_docs_only(self):
        # 1) PR selection containing tests/test_s1b_go.py uses 5 parts and spreads s1b_go across >1 file part
        plan_res, plan_doc, part_results, join_res, _ = self._run_ubuntu_fanout(
            diff_paths=["tests/test_s1b_go.py", "tests/test_w4_regate.py", "tests/test_workro_run.py"],
        )
        self.assertEqual(plan_res.returncode, 0, plan_res.stderr)
        self.assertEqual(plan_doc["part_count"], 5)
        self.assertEqual([r.returncode for r in part_results], [0] * 5, [r.stderr for r in part_results])
        self.assertEqual(join_res.returncode, 0, join_res.stderr)
        self.assertEqual(
            {case.split("::")[0] for case in plan_doc["collected"]},
            {*(target.split("::")[0] for target in UBUNTU_PR_ALWAYS_ON_TARGETS),
             "tests/test_s1b_go.py", "tests/test_w4_regate.py", "tests/test_workro_run.py"},
        )
        s1b_holders = [
            p["index"] for p in plan_doc["parts"][2:]
            if any(c.startswith("tests/test_s1b_go.py::") for c in p["cases"])
        ]
        self.assertGreater(len(s1b_holders), 1)
        self.assertEqual(
            [p["index"] for p in plan_doc["parts"] if "tests/test_w4_regate.py" in p["files"]],
            [2],
        )

        # With only the heavy module changed, there are no serial tests to reserve runners for.
        heavy = "tests/test_s1b_go.py"
        plan, doc, parts, join, calls = self._run_ubuntu_fanout(
            diff_paths=[heavy], changed_status_bytes=f"M\0{heavy}\0".encode(),
        )
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertEqual(doc["part_count"], 5)
        self.assertFalse(any(case.startswith("tests/test_workro_run.py::") for case in doc["collected"]))
        self.assertTrue(all(p["files"] or p["cases"] for p in doc["parts"]))
        self.assertEqual([p.returncode for p in parts], [0] * 5, [p.stderr for p in parts])
        self.assertEqual(sum(call[0] == "pytest" for call in calls), 5)
        self.assertEqual(join.returncode, 0, join.stderr)

        # 2) Push to main uses 5 parts and collects the full suite
        plan_push, push_doc, push_parts, push_join, _ = self._run_ubuntu_fanout(event="push")
        self.assertEqual(plan_push.returncode, 0, plan_push.stderr)
        self.assertEqual(push_doc["part_count"], 5)
        self.assertEqual(
            {case.split("::")[0] for case in push_doc["collected"]},
            {"tests/test_readings.py", "tests/test_s1b_go.py", "tests/test_w4_regate.py", "tests/test_workro_run.py"},
        )
        self.assertEqual([r.returncode for r in push_parts], [0] * 5)
        self.assertEqual(push_join.returncode, 0, push_join.stderr)

        # 3) Documentation-only uses 1 part, runs no pytest, runs leak scan once, and join passes
        plan_docs, docs_doc, docs_parts, docs_join, docs_calls = self._run_ubuntu_fanout(docs_only=True)
        self.assertEqual(plan_docs.returncode, 0, plan_docs.stderr)
        self.assertEqual(docs_doc["part_count"], 1)
        self.assertEqual(docs_doc["collected"], [])
        self.assertEqual([r.returncode for r in docs_parts], [0])
        self.assertEqual(docs_join.returncode, 0, docs_join.stderr)
        self.assertEqual([c[0] for c in docs_calls], ["leak"])

        # 4) Invalid/unterminated PR selection fails in plan
        for label, bad_bytes in (
            ("unterminated", b"tests/test_route_scenarios.py"),
            ("empty_record", b"\0"),
            ("leading_dash", b"-k\0"),
        ):
            with self.subTest(bad_selection=label):
                bad_plan, _, _, _, _ = self._run_ubuntu_fanout(
                    diff_paths=["tests/test_readings.py"],
                    changed_path_override=bad_bytes,
                )
                self.assertNotEqual(bad_plan.returncode, 0)

    def test_pr_zero_skip_guard_applies_to_macos_and_ubuntu(self):
        for diff_paths, skip_phase in (
            (["tests/test_readings.py"], "any"),
            (["tests/test_readings.py", "tests/test_workro_run.py"], "serial"),
        ):
            with self.subTest(runner_os="Linux", skip_phase=skip_phase):
                plan_res, _, part_results, join_res, _ = self._run_ubuntu_fanout(
                    diff_paths=diff_paths,
                    skip_phase=skip_phase,
                )
                self.assertEqual(plan_res.returncode, 0, plan_res.stderr)
                self.assertNotEqual(part_results[0].returncode, 0)
                self.assertIn("CI FAIL: skipped tests are forbidden", part_results[0].stderr)
                self.assertNotEqual(join_res.returncode, 0)

        for diff_paths, skip_xml in (
            (["tests/test_remote_dispatch.py"], "any"),
            (["tests/test_remote_dispatch.py", "tests/test_workro_run.py"], "serial.xml"),
        ):
            with self.subTest(runner_os="macOS", skip_xml=skip_xml):
                result, _ = self._run_pr_step(
                    runner_os="macOS",
                    diff_paths=diff_paths,
                    skip_xml=skip_xml,
                    xdist_available=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("CI FAIL: skipped tests are forbidden", result.stdout + result.stderr)

    def test_macos_pr_empty_and_malformed_deselect_and_bad_target(self):
        # Empty deselect list must succeed cleanly under set -euo pipefail (bash 3.2 safe).
        ok_res, ok_calls = self._run_pr_step(
            runner_os="macOS",
            diff_paths=["tests/test_vm_adapter.py"],
            deselect_override=b"",
        )
        self.assertEqual(ok_res.returncode, 0, ok_res.stdout + ok_res.stderr)
        pytest_calls = [c[1:] for c in ok_calls if c[0] == "pytest"]
        self.assertEqual(len(pytest_calls), 1, pytest_calls)
        self.assertFalse(any(a.startswith("--deselect") for a in pytest_calls[0]), pytest_calls[0])

        # Unterminated deselect record fails closed.
        unterm_res, _ = self._run_pr_step(
            runner_os="macOS",
            diff_paths=["tests/test_vm_adapter.py"],
            deselect_override=b"tests/test_remote_dispatch.py::RunWaitProcessGroupTests",
        )
        self.assertNotEqual(unterm_res.returncode, 0)
        self.assertIn("unterminated record in macOS deselect list", unterm_res.stderr)

        # Leading-dash deselect record fails closed.
        dash_deselect_res, _ = self._run_pr_step(
            runner_os="macOS",
            diff_paths=["tests/test_vm_adapter.py"],
            deselect_override=b"-k\0",
        )
        self.assertNotEqual(dash_deselect_res.returncode, 0)
        self.assertIn("invalid macOS deselect record", dash_deselect_res.stderr)

        # Leading-dash target record in PR list fails closed on macOS.
        bad_target_res, _ = self._run_pr_step(
            runner_os="macOS",
            diff_paths=[],
            changed_path_bytes=b"-k\0",
        )
        self.assertNotEqual(bad_target_res.returncode, 0)
        self.assertIn("invalid macOS target record", bad_target_res.stderr)
