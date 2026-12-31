"""Regression tests for Item 593 Wave 3 Card W3-4 (Decoupled test helper modules).

Verifies that:
- All 10 extracted `tests/_helpers_*.py` modules import cleanly on Python 3.9+
  without importing any `tests.test_*` module and without exposing discoverable
  unittest test cases.
- None of the 10 decoupled `tests/test_*.py` hubs is imported by any other
  `tests/test_*.py` file, and `scripts/ci/select_pr_tests.py` reports zero
  cross-test dependents for each hub.
- Total `test_*.py -> test_*.py` cross-import edge count stays within the
  post-extraction regression bound (down from 268 to 150).
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path
import unittest

from scripts.ci import select_pr_tests


ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = ROOT / "tests"

EXTRACTED_HELPERS = (
    "_helpers_workro_run",
    "_helpers_accept_remote",
    "_helpers_stop_successor",
    "_helpers_s1b_entry",
    "_helpers_intake_split",
    "_helpers_review_cloud",
    "_helpers_ship",
    "_helpers_remote_dispatch",
    "_helpers_doctor",
    "_helpers_vm_writer",
)

DECOUPLED_HUBS = (
    "test_workro_run",
    "test_accept_remote_guard",
    "test_s9_stop_successor",
    "test_s1b_entry",
    "test_s9_intake_split",
    "test_review_cloud_branch",
    "test_ship",
    "test_remote_dispatch",
    "test_doctor",
    "test_s9_vm_writer_shared",
)

# Baseline before W3-4 was 268 edges across tests/test_*.py; extraction brought it to 150.
MAX_CROSS_TEST_IMPORT_EDGES = 155


def _test_imports_in_file(path: Path, *, self_stem: str = "") -> set[str]:
    """Return all `test_*` module stems imported by `path` (excluding `self_stem`)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                if name.startswith("tests.test_"):
                    hub = name.split(".")[1]
                    if hub != self_stem:
                        found.add(hub)
                elif name.startswith("test_") and (TESTS_DIR / f"{name.split('.')[0]}.py").exists():
                    hub = name.split(".")[0]
                    if hub != self_stem:
                        found.add(hub)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod.startswith("tests.test_"):
                hub = mod.split(".")[1]
                if hub != self_stem:
                    found.add(hub)
            elif mod == "tests":
                for alias in node.names:
                    if alias.name.startswith("test_") and alias.name != self_stem:
                        found.add(alias.name)
            elif node.level >= 1 and mod.startswith("test_"):
                hub = mod.split(".")[0]
                if hub != self_stem:
                    found.add(hub)
            elif mod.startswith("test_") and (TESTS_DIR / f"{mod.split('.')[0]}.py").exists():
                hub = mod.split(".")[0]
                if hub != self_stem:
                    found.add(hub)
    return found


class ExtractedTestHelpersTests(unittest.TestCase):
    def test_all_extracted_helpers_import_cleanly_without_test_imports_or_discovered_cases(self) -> None:
        loader = unittest.TestLoader()
        for helper_stem in EXTRACTED_HELPERS:
            helper_path = TESTS_DIR / f"{helper_stem}.py"
            with self.subTest(helper=helper_stem):
                self.assertTrue(helper_path.is_file(), f"missing {helper_path}")
                bad = _test_imports_in_file(helper_path)
                self.assertEqual(bad, set(), f"{helper_stem} must not import tests.test_*: {sorted(bad)}")
                module = importlib.import_module(f"tests.{helper_stem}")
                suite = loader.loadTestsFromModule(module)
                self.assertEqual(
                    suite.countTestCases(),
                    0,
                    f"tests.{helper_stem} must not expose discoverable tests",
                )

    def test_decoupled_hubs_have_zero_cross_test_importers_and_selector_dependents(self) -> None:
        importers_by_hub: dict[str, list[str]] = {hub: [] for hub in DECOUPLED_HUBS}
        for test_file in sorted(TESTS_DIR.glob("test_*.py")):
            imported = _test_imports_in_file(test_file, self_stem=test_file.stem)
            for hub in DECOUPLED_HUBS:
                if hub in imported:
                    importers_by_hub[hub].append(test_file.name)

        for hub in DECOUPLED_HUBS:
            with self.subTest(hub=hub):
                self.assertEqual(
                    importers_by_hub[hub],
                    [],
                    f"{hub}.py is still imported by: {importers_by_hub[hub]}",
                )
                deps = select_pr_tests.module_dependents([f"tests/{hub}.py"], ROOT)
                self.assertEqual(
                    deps,
                    [],
                    f"select_pr_tests still reports dependents for tests/{hub}.py: {deps}",
                )

    def test_cross_test_import_edge_count_stays_below_regression_bound(self) -> None:
        total_edges = 0
        for test_file in sorted(TESTS_DIR.glob("test_*.py")):
            total_edges += len(_test_imports_in_file(test_file, self_stem=test_file.stem))
        self.assertLessEqual(
            total_edges,
            MAX_CROSS_TEST_IMPORT_EDGES,
            f"cross-test import edge count regressed: {total_edges} > {MAX_CROSS_TEST_IMPORT_EDGES}",
        )

    def test_helper_edits_still_select_dependent_suites_without_coupling_hubs(self) -> None:
        helper_deps = set(select_pr_tests.module_dependents(["tests/_helpers_workro_run.py"], ROOT))
        self.assertIn("tests/test_workro_run.py", helper_deps)
        self.assertIn("tests/test_s1b_go.py", helper_deps)
        self.assertGreaterEqual(len(helper_deps), 25)
        self.assertEqual(select_pr_tests.module_dependents(["tests/test_workro_run.py"], ROOT), [])


if __name__ == "__main__":
    unittest.main()
