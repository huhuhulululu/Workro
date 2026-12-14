import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

from scripts.ci import select_pr_tests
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


class TestPRSelection(unittest.TestCase):
    def test_pr_matrix_keeps_macos_py312(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        lines = _prepare_yaml_lines(workflow)
        for index, (_, line) in enumerate(lines):
            key, value = _split_yaml_key_value(line) or (None, None)
            if key == "matrix":
                break
        else:
            self.fail("CI test matrix is missing")

        base, _, end = _parse_matrix_block(lines, index, value)
        self.assertIn("macos-latest", base.get("os", []))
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
            "tests/test_harness_guard.py",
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

    def test_entire_changed_module_supersedes_fixed_node_id(self):
        changed = ["tests/test_vendor_legacy_smoke.py"]
        self.assertEqual(self.select(changed, fixed=FIXED), {FIXED[0], *changed})

    def test_selection_error_exits_nonzero_without_partial_output(self):
        result = run_selector(["tests/test_claude_cloud.py", "../outside.py"], fixed=FIXED)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"invalid changed path", result.stderr)
        self.assertEqual(result.stdout, b"")

    @staticmethod
    def _write_tree(root, files):
        for name, content in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    def test_module_dependents_facade_reexport(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            self._write_tree(root, {
                "src/workro/__init__.py": "",
                "src/workro/sub_leaf.py": "VALUE = 1\n",
                "src/workro/sub_mid.py": "from .sub_leaf import VALUE\n",
                "src/workro/facade.py": "from .sub_mid import VALUE\n",
                "src/workro/pkg/__init__.py": "from .inner import FLAG\n",
                "src/workro/pkg/inner.py": "FLAG = True\n",
                "scripts/lib/util.py": "def helper(): return 1\n",
                "scripts/entry.py": "from scripts.lib import util\n",
                "tests/__init__.py": "",
                "tests/test_via_facade.py": "from workro import facade\n",
                "tests/test_via_pkg_facade.py": "from workro.pkg import FLAG\n",
                "tests/test_via_script.py": "from scripts import entry\n",
                "tests/test_unrelated.py": "assert True\n",
            })
            self.assertEqual(
                select_pr_tests.module_dependents(["src/workro/sub_leaf.py"], root),
                ["tests/test_via_facade.py"],
            )
            self.assertEqual(
                self.select(["src/workro/sub_leaf.py"], root=root),
                {"tests/test_via_facade.py"},
            )
            self.assertEqual(
                select_pr_tests.module_dependents(["src/workro/pkg/inner.py"], root),
                ["tests/test_via_pkg_facade.py"],
            )
            self.assertEqual(
                self.select(["src/workro/pkg/inner.py"], root=root),
                {"tests/test_via_pkg_facade.py"},
            )
            self.assertEqual(
                select_pr_tests.module_dependents(["scripts/lib/util.py"], root),
                ["tests/test_via_script.py"],
            )
            self.assertEqual(
                self.select(["scripts/lib/util.py"], root=root),
                {"tests/test_via_script.py"},
            )

    def test_module_dependents_helper_only_use(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            self._write_tree(root, {
                "src/workro/__init__.py": "",
                "src/workro/internal_mod.py": "TOKEN = 'ok'\n",
                "tests/__init__.py": "",
                "tests/_base_helper.py": "from workro import internal_mod\n",
                "tests/cli_harness.py": "from tests._base_helper import internal_mod\n",
                "tests/test_uses_harness.py": "from tests.cli_harness import internal_mod\n",
                "tests/test_uses_bare_helper.py": "import _base_helper\n",
                "tests/test_unrelated.py": "assert True\n",
            })
            expected = ["tests/test_uses_bare_helper.py", "tests/test_uses_harness.py"]
            self.assertEqual(
                select_pr_tests.module_dependents(["src/workro/internal_mod.py"], root),
                expected,
            )
            self.assertEqual(
                self.select(["src/workro/internal_mod.py"], root=root),
                set(expected),
            )
            self.assertEqual(
                select_pr_tests.module_dependents(["tests/_base_helper.py"], root),
                expected,
            )
            self.assertEqual(
                self.select(["tests/_base_helper.py"], root=root),
                set(expected),
            )

    def test_module_dependents_import_cycle_terminates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            self._write_tree(root, {
                "src/workro/__init__.py": "",
                "src/workro/cycle_a.py": "from . import cycle_b\n",
                "src/workro/cycle_b.py": "from . import cycle_a\n",
                "tests/__init__.py": "",
                "tests/_cycle_h1.py": "from . import _cycle_h2\nfrom workro import cycle_a\n",
                "tests/_cycle_h2.py": "from . import _cycle_h1\n",
                "tests/test_cycle_consumer.py": "from tests import _cycle_h2\n",
                "tests/test_unrelated.py": "assert True\n",
            })
            self.assertEqual(
                select_pr_tests.module_dependents(["src/workro/cycle_b.py"], root),
                ["tests/test_cycle_consumer.py"],
            )
            self.assertEqual(
                self.select(["src/workro/cycle_b.py"], root=root),
                {"tests/test_cycle_consumer.py"},
            )
            self.assertEqual(
                select_pr_tests.module_dependents(["tests/_cycle_h1.py"], root),
                ["tests/test_cycle_consumer.py"],
            )
            self.assertEqual(
                self.select(["tests/_cycle_h1.py"], root=root),
                {"tests/test_cycle_consumer.py"},
            )

    def test_module_dependents_excludes_unrelated_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            self._write_tree(root, {
                "src/workro/__init__.py": "",
                "src/workro/alpha.py": "X = 1\n",
                "src/workro/beta.py": "Y = 2\n",
                "src/workro/orphan.py": "Z = 3\n",
                "tests/__init__.py": "",
                "tests/_alpha_helper.py": "from workro import alpha\n",
                "tests/test_alpha.py": "from tests import _alpha_helper\n",
                "tests/test_beta.py": "from workro import beta\n",
                "tests/test_standalone.py": "import os\nassert os.sep\n",
            })
            self.assertEqual(
                select_pr_tests.module_dependents(["src/workro/alpha.py"], root),
                ["tests/test_alpha.py"],
            )
            self.assertEqual(
                self.select(["src/workro/alpha.py"], root=root),
                {"tests/test_alpha.py"},
            )
            self.assertEqual(
                select_pr_tests.module_dependents(["src/workro/orphan.py"], root),
                [],
            )
            self.assertEqual(
                self.select(["src/workro/orphan.py"], root=root),
                set(),
            )

    def test_module_dependents_uses_ast_only_and_handles_symlinked_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(os.path.realpath(tmp))
            root = base / "repo"
            link_root = base / "repo_link"
            root.mkdir()
            link_root.symlink_to(root)
            self._write_tree(root, {
                "src/workro/__init__.py": "raise RuntimeError('must not execute')\n",
                "src/workro/boom_sub.py": "raise RuntimeError('must not execute')\n",
                "src/workro/boom_facade.py": "from .boom_sub import X\nraise RuntimeError('must not execute')\n",
                "tests/_boom_helper.py": "from workro import boom_facade\nraise RuntimeError('must not execute')\n",
                "tests/test_boom.py": "from tests import _boom_helper\nraise RuntimeError('must not execute')\n",
            })
            self.assertEqual(
                select_pr_tests.module_dependents(["src/workro/boom_sub.py"], root),
                ["tests/test_boom.py"],
            )
            self.assertEqual(
                select_pr_tests.module_dependents(["src/workro/boom_sub.py"], link_root),
                ["tests/test_boom.py"],
            )
            with self.assertRaises(ValueError):
                select_pr_tests.module_dependents(["../outside.py"], root)

    def test_repo_facade_submodule_selects_dependent_test(self):
        self.assertIn(
            "tests/test_run_index.py",
            select_pr_tests.module_dependents(["src/workro/run_index_write.py"], ROOT),
        )
        self.assertIn(
            "tests/test_run_index.py",
            self.select(["src/workro/run_index_write.py"]),
        )
