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
MERGE_GATE_WORKFLOW = ROOT / ".github/workflows/merge-gate.yml"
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


class TestPRSelection(unittest.TestCase):
    def test_macos_matrix_keeps_py312(self):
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
        self.assertNotIn("exclude", keys, "CI must not exclude the macOS matrix entry")

    def test_macos_job_runs_only_nightly_or_by_hand_and_ubuntu_checks_always(self):
        jobs = workflow_jobs(WORKFLOW.read_text(encoding="utf-8"))
        name = "    name: test (${{ matrix.label }}, py${{ matrix.python-version }})\n"

        plan = jobs["plan"]
        self.assertIn("    runs-on: ubuntu-latest\n", plan)
        self.assertIn("      docs_only: ${{ steps.scope.outputs.docs_only }}\n", plan)
        self.assertIn("      main_changed_24h: ${{ steps.main_activity.outputs.main_changed_24h }}\n", plan)
        self.assertNotIn("macos", plan.lower())

        macos = jobs["test-macos"]
        self.assertIn("    needs: plan\n", macos)
        # The job condition is the only one: no step is conditional.
        self.assertEqual(
            [(indent, line) for indent, line in _prepare_yaml_lines(macos) if line.startswith("if:")],
            [(
                4,
                "if: always() && (github.event_name == 'workflow_dispatch' || "
                "(github.event_name == 'schedule' && "
                "(needs.plan.result != 'success' || needs.plan.outputs.main_changed_24h == 'true')))",
            )],
        )
        for text in ("pull_request", "RUNNER_OS", "docs_only"):
            self.assertNotIn(text, macos)
        self.assertIn(name, macos)

        ubuntu_py39 = jobs["test-py39"]
        ubuntu_py312 = jobs["test-py312"]
        self.assertIn("    name: test (ubuntu-latest, py3.9)\n", ubuntu_py39)
        self.assertIn("    needs: [plan, plan-py39, part-py39]\n", ubuntu_py39)
        self.assertIn("    runs-on: ubuntu-24.04\n", ubuntu_py39)
        self.assertIn("    name: test (ubuntu-latest, py3.12)\n", ubuntu_py312)
        self.assertIn("    needs: [plan, plan-py312, part-py312]\n", ubuntu_py312)
        self.assertIn("    runs-on: ubuntu-latest\n", ubuntu_py312)
        for ubuntu in (ubuntu_py39, ubuntu_py312):
            self.assertIn(
                "    if: always() && (github.event_name != 'pull_request' || github.event.pull_request.draft == false)\n",
                ubuntu,
            )
            self.assertNotIn("macos", ubuntu.split("    steps:", 1)[0])
        self.assertIn("    needs: plan\n", jobs["plan-py39"])
        self.assertIn("    needs: plan\n", jobs["plan-py312"])
        self.assertIn("    needs: [plan, plan-py39]\n", jobs["part-py39"])
        self.assertIn("    needs: [plan, plan-py312]\n", jobs["part-py312"])

    def test_triggers_are_pull_request_daily_schedule_and_manual_run_only(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertEqual(workflow.split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0], (
            "  pull_request:\n"
            "    types: [opened, synchronize, reopened, ready_for_review]\n"
            "  schedule:\n"
            "    - cron: '23 7 * * *'\n"
            "  workflow_dispatch:\n"
        ))

    def test_plan_main_changed_24h_step_on_synthetic_commits(self):
        import time as _time

        plan_job = workflow_jobs(WORKFLOW.read_text(encoding="utf-8"))["plan"]
        marker = "      - name: Check recent main activity\n"
        self.assertIn(marker, plan_job)
        run_block = textwrap.dedent(plan_job.split(marker, 1)[1].split("        run: |\n", 1)[1])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            home = root / "home"
            home.mkdir()
            git_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(home),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "Workro Test",
                "GIT_AUTHOR_EMAIL": "workro-test.invalid",
                "GIT_COMMITTER_NAME": "Workro Test",
                "GIT_COMMITTER_EMAIL": "workro-test.invalid",
            }
            now = int(_time.time())

            def make_repo(name: str, commit_epoch: int) -> Path:
                repo = root / name
                repo.mkdir()
                subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], env=git_env, check=True)
                (repo / "note.txt").write_text(f"{name}\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(repo), "add", "note.txt"], env=git_env, check=True)
                dated_env = {
                    **git_env,
                    "GIT_AUTHOR_DATE": f"{commit_epoch} +0000",
                    "GIT_COMMITTER_DATE": f"{commit_epoch} +0000",
                }
                subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "synthetic"], env=dated_env, check=True)
                return repo

            recent_repo = make_repo("recent", now - 600)
            stale_repo = make_repo("stale", now - 90000)
            empty_dir = root / "not-a-repo"
            empty_dir.mkdir()

            cases = (
                ("recent_schedule_main", recent_repo, "schedule", "refs/heads/main", "true"),
                ("stale_schedule_main", stale_repo, "schedule", "refs/heads/main", "false"),
                ("stale_manual_dispatch", stale_repo, "workflow_dispatch", "refs/heads/main", "true"),
                ("stale_pull_request", stale_repo, "pull_request", "refs/pull/1/merge", "true"),
                ("stale_schedule_non_main", stale_repo, "schedule", "refs/heads/feature", "true"),
                ("unreadable_fails_safe_true", empty_dir, "schedule", "refs/heads/main", "true"),
            )
            for label, cwd, event, ref, expected in cases:
                with self.subTest(case=label):
                    gh_out = root / f"out-{label}"
                    gh_out.write_text("", encoding="utf-8")
                    step_env = {
                        **git_env,
                        "GITHUB_EVENT_NAME": event,
                        "GITHUB_REF": ref,
                        "GITHUB_OUTPUT": str(gh_out),
                    }
                    proc = subprocess.run(
                        ["bash", "-c", run_block],
                        cwd=cwd,
                        env=step_env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(gh_out.read_text(encoding="utf-8").strip(), f"main_changed_24h={expected}")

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
        self.assertNotIn("tests/test_docs_cli.py", selected)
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


class TestWorkflowPRRunnerScope(unittest.TestCase):
    """Execute the real ci.yml Ubuntu plan step and the merge_gate.sh parts it plans."""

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
        ci_python_version="3.9",
    ):
        plan_run = self._ubuntu_plan_run()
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
                "elif [[ $# -eq 6 && $1 == diff && $2 == --name-status && $3 == -z &&\n"
                "        $4 == -M && $5 == fixture-base...HEAD && $6 == -- ]]; then\n"
                "  cat \"$TEST_DIFF_NAME_STATUS\"\n"
                "elif [[ $1 == diff ]]; then\n"
                "  echo 'Unexpected git diff arguments' >&2\n"
                "  exit 1\n"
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
                    if args == [
                        "-I", "-B", "-c",
                        'import sys; print("%d.%d" % sys.version_info[:2])',
                    ]:
                        print(os.environ["CI_PYTHON_VERSION"])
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
                "CI_PYTHON_VERSION": ci_python_version,
                "WORKRO_GATE_PYTHON_VERSION": ci_python_version,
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
        readings_dependents = select_pr_tests.module_dependents(["tests/test_readings.py"], ROOT)
        expected_without = sorted({
            *UBUNTU_PR_ALWAYS_ON_TARGETS,
            "tests/test_readings.py",
            "tests/test_route_scenarios.py",
            *readings_dependents,
        })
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
        # Pass test_workro_run.py via changed_path_override so it enters selection without expanding
        # its 30+ cross-test dependents (including test_s1b_go.py, which triggers 8-part split).
        plan_res2, plan_doc2, part_results2, join_res2, calls2 = self._run_ubuntu_fanout(
            diff_paths=["tests/test_readings.py"],
            changed_path_override=b"tests/test_route_scenarios.py\0tests/test_workro_run.py\0",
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
        readings_dependents = select_pr_tests.module_dependents(["tests/test_readings.py"], ROOT)
        expected_parallel = sorted({
            *UBUNTU_PR_ALWAYS_ON_TARGETS,
            "tests/test_readings.py",
            "tests/test_route_scenarios.py",
            *readings_dependents,
        })
        for with_serial in (False, True):
            with self.subTest(with_serial=with_serial):
                override = b"tests/test_route_scenarios.py\0"
                if with_serial:
                    override += b"tests/test_workro_run.py\0"
                plan, _, parts, join, calls = self._run_ubuntu_fanout(
                    diff_paths=["tests/test_readings.py"], changed_path_override=override, xdist_available=False,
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
                self.assertCountEqual([a for a in runs[0] if a.startswith("tests/")], expected_parallel)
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
                    diff_paths=["tests/test_readings.py"],
                    changed_path_override=b"tests/test_route_scenarios.py\0tests/test_workro_run.py\0",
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

    def test_python_312_leaves_a_near_full_selection_to_the_merge_gate(self):
        merge_gate_text = MERGE_GATE_WORKFLOW.read_text(encoding="utf-8")
        py_versions = re.findall(r'python-version:\s*"([^"]+)"', merge_gate_text)
        self.assertEqual(py_versions, ["3.12", "3.12", "3.12"])
        self.assertNotIn("WORKRO_GATE_SELECTION", merge_gate_text)

        always_files = {target.split("::")[0] for target in UBUNTU_PR_ALWAYS_ON_TARGETS}

        plan_res, plan_doc, part_results, join_res, calls = self._run_ubuntu_fanout(
            ci_python_version="3.12",
            diff_paths=["tests/test_s1b_go.py", "tests/test_workro_run.py"],
        )
        self.assertEqual(plan_res.returncode, 0, plan_res.stderr)
        self.assertEqual(plan_doc["part_count"], 1)
        self.assertEqual([r.returncode for r in part_results], [0], [r.stderr for r in part_results])
        self.assertEqual(join_res.returncode, 0, join_res.stderr)
        self.assertEqual({case.split("::")[0] for case in plan_doc["collected"]}, always_files)
        select_calls = [c[1:] for c in calls if c[0] == "select_pr_tests"]
        self.assertEqual(select_calls[-1], ["--runner-os", "Linux", *UBUNTU_PR_ALWAYS_ON_TARGETS])

        readings_dependents = set(select_pr_tests.module_dependents(["tests/test_readings.py"], ROOT))
        plan_res2, plan_doc2, part_results2, join_res2, calls2 = self._run_ubuntu_fanout(
            ci_python_version="3.12",
            diff_paths=["tests/test_readings.py"],
            changed_path_override=b"tests/test_readings.py\0",
        )
        self.assertEqual(plan_res2.returncode, 0, plan_res2.stderr)
        self.assertEqual(plan_doc2["part_count"], 1)
        self.assertEqual([r.returncode for r in part_results2], [0], [r.stderr for r in part_results2])
        self.assertEqual(join_res2.returncode, 0, join_res2.stderr)
        self.assertEqual(
            {case.split("::")[0] for case in plan_doc2["collected"]},
            always_files | {"tests/test_readings.py"} | readings_dependents,
        )
        select_calls2 = [c[1:] for c in calls2 if c[0] == "select_pr_tests"]
        self.assertEqual(select_calls2, [["--runner-os", "Linux", *UBUNTU_PR_ALWAYS_ON_TARGETS]])

    def test_ubuntu_fanout_for_s1b_go_schedule_docs_only_and_changed_path_records(self):
        # 1) PR selection containing tests/test_s1b_go.py uses 8 parts on py3.9 and spreads s1b_go across >1 file part
        diff_heavy = ["tests/test_s1b_go.py", "tests/test_w4_regate.py", "tests/test_workro_run.py"]
        plan_res, plan_doc, part_results, join_res, _ = self._run_ubuntu_fanout(
            diff_paths=diff_heavy,
        )
        self.assertEqual(plan_res.returncode, 0, plan_res.stderr)
        self.assertEqual(plan_doc["part_count"], 8)
        self.assertEqual([r.returncode for r in part_results], [0] * 8, [r.stderr for r in part_results])
        self.assertEqual(join_res.returncode, 0, join_res.stderr)
        expected_files = {
            *(target.split("::")[0] for target in UBUNTU_PR_ALWAYS_ON_TARGETS),
            *diff_heavy,
            *select_pr_tests.module_dependents(diff_heavy, ROOT),
        }
        self.assertEqual({case.split("::")[0] for case in plan_doc["collected"]}, expected_files)
        collected_in_parts = set()
        for part in plan_doc["parts"]:
            for case in part["cases"]:
                collected_in_parts.add(case.split("::")[0])
            for path in part["files"]:
                collected_in_parts.add(path)
        self.assertEqual(collected_in_parts, expected_files)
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
        self.assertEqual(doc["part_count"], 8)
        self.assertFalse(any(case.startswith("tests/test_workro_run.py::") for case in doc["collected"]))
        self.assertTrue(all(p["files"] or p["cases"] for p in doc["parts"]))
        self.assertEqual([p.returncode for p in parts], [0] * 8, [p.stderr for p in parts])
        self.assertEqual(sum(call[0] == "pytest" for call in calls), 8)
        self.assertEqual(join.returncode, 0, join.stderr)

        # 2) The nightly run uses 5 parts and collects the full suite
        plan_nightly, nightly_doc, nightly_parts, nightly_join, _ = self._run_ubuntu_fanout(event="schedule")
        self.assertEqual(plan_nightly.returncode, 0, plan_nightly.stderr)
        self.assertEqual(nightly_doc["part_count"], 5)
        self.assertEqual(
            {case.split("::")[0] for case in nightly_doc["collected"]},
            {"tests/test_readings.py", "tests/test_s1b_go.py", "tests/test_w4_regate.py", "tests/test_workro_run.py"},
        )
        self.assertEqual([r.returncode for r in nightly_parts], [0] * 5)
        self.assertEqual(nightly_join.returncode, 0, nightly_join.stderr)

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

        # 5) The record of a deleted module selects a test that imports it
        importer = "tests/test_early_ci.py"
        gone_plan, gone_doc, _, _, _ = self._run_ubuntu_fanout(
            changed_status_bytes=b"D\0src/workro/early_ci.py\0",
        )
        self.assertEqual(gone_plan.returncode, 0, gone_plan.stderr)
        self.assertNotIn(importer, UBUNTU_PR_ALWAYS_ON_TARGETS)
        self.assertIn(importer, {case.split("::")[0] for case in gone_doc["collected"]})

        # 6) A rename record without its second path fails in plan
        cut_plan, _, _, _, _ = self._run_ubuntu_fanout(
            changed_status_bytes=b"R100\0src/workro/only_one.py\0",
        )
        self.assertNotEqual(cut_plan.returncode, 0)
        self.assertIn("truncated", cut_plan.stderr)

    def test_pr_zero_skip_guard_applies_to_ubuntu(self):
        for override, skip_phase in (
            (b"tests/test_route_scenarios.py\0", "any"),
            (b"tests/test_route_scenarios.py\0tests/test_workro_run.py\0", "serial"),
        ):
            with self.subTest(runner_os="Linux", skip_phase=skip_phase):
                plan_res, _, part_results, join_res, _ = self._run_ubuntu_fanout(
                    diff_paths=["tests/test_readings.py"],
                    changed_path_override=override,
                    skip_phase=skip_phase,
                )
                self.assertEqual(plan_res.returncode, 0, plan_res.stderr)
                self.assertNotEqual(part_results[0].returncode, 0)
                self.assertIn("CI FAIL: skipped tests are forbidden", part_results[0].stderr)
                self.assertNotEqual(join_res.returncode, 0)
