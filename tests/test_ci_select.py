import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests.test_boundary import (
    _collect_balanced_flow,
    _parse_matrix_block,
    _parse_yaml_flow_mapping,
    _prepare_yaml_lines,
    _split_yaml_key_value,
)


ROOT = Path(__file__).resolve().parents[1]
SELECTOR = ROOT / "scripts/ci/select_pr_tests.py"
FIXED = (
    "tests/test_boundary.py",
    "tests/test_vendor_legacy_smoke.py::VendorLegacySmokeTests::"
    "test_d_manifest_matches_vendored_files_bijection",
)
CLAUDE_TESTS = {"tests/test_claude_cloud.py", "tests/test_claude_cloud_dispatch_script.py"}


def run_selector(changed, *, root=ROOT, fixed=()):
    return subprocess.run(
        [sys.executable, str(SELECTOR), *fixed],
        cwd=root,
        input=b"".join(os.fsencode(path) + b"\0" for path in changed),
        capture_output=True,
    )


class TestPRSelection(unittest.TestCase):
    def test_pr_matrix_keeps_macos_py312(self):
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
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
        changed = sorted(CLAUDE_TESTS) + [
            "src/workro/cursor_cloud.py",
            "scripts/cloud/claude-cloud-dispatch.sh",
        ]
        selected = self.select(changed, fixed=FIXED)
        self.require_changed_tests(CLAUDE_TESTS, selected)
        self.assertTrue(set(FIXED) <= selected)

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
