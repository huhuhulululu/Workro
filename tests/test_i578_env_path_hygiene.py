"""Item 578 Card T4 regression tests: process PATH and os.environ hygiene across tests."""

from __future__ import annotations

import ast
import os
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = REPO_ROOT / "tests"

# test_doctor.py owns the legacy _clean_lanes() helper and DoctorTestBase tearDown PATH save/restore.
_STATIC_PATH_ALLOWLIST = frozenset({"test_doctor.py"})


def _is_os_environ(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "environ"
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


def _const_str(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_inside_patch_dict_environ(ancestors: list[ast.AST]) -> bool:
    for anc in ancestors:
        if isinstance(anc, ast.With):
            for item in anc.items:
                ctx = item.context_expr
                if (
                    isinstance(ctx, ast.Call)
                    and isinstance(ctx.func, ast.Attribute)
                    and ctx.func.attr == "dict"
                    and ctx.args
                    and _is_os_environ(ctx.args[0])
                ):
                    return True
        if isinstance(anc, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in anc.decorator_list:
                if (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and dec.func.attr == "dict"
                    and dec.args
                    and _is_os_environ(dec.args[0])
                ):
                    return True
    return False


def _run_testcase_without_module_cleanups(case: unittest.TestCase) -> unittest.TestResult:
    """Execute one TestCase method directly without invoking unittest.doModuleCleanups().

    This mirrors pytest's unittest runner, which runs setUp/tearDown/doCleanups per test
    but does not flush unittest.case._module_cleanups between test modules.
    """
    result = unittest.TestResult()
    case.run(result)
    return result


class EnvPathHygieneRuntimeTests(unittest.TestCase):
    """Empirical guards proving culprit tests leave os.environ['PATH'] and node lookup intact."""

    def _assert_case_preserves_env(self, case: unittest.TestCase) -> None:
        env_before = dict(os.environ)
        path_before = os.environ.get("PATH")
        node_before = shutil.which("node")
        mod_cleanups_before = len(getattr(unittest.case, "_module_cleanups", ()))

        res = _run_testcase_without_module_cleanups(case)

        self.assertEqual(res.failures, [], f"unexpected failure in {case.id()}: {res.failures}")
        self.assertEqual(res.errors, [], f"unexpected error in {case.id()}: {res.errors}")
        self.assertEqual(os.environ.get("PATH"), path_before, f"{case.id()} mutated os.environ['PATH']")
        self.assertEqual(shutil.which("node"), node_before, f"{case.id()} broke shutil.which('node')")
        self.assertEqual(dict(os.environ), env_before, f"{case.id()} leaked os.environ keys")
        self.assertEqual(
            len(getattr(unittest.case, "_module_cleanups", ())),
            mod_cleanups_before,
            f"{case.id()} registered unittest.addModuleCleanup (leaks under pytest)",
        )

    def test_deepseek_doctor_validation_preserves_path_and_env(self) -> None:
        from tests.test_deepseek_stage2_vm_free import DeepSeekDoctorAndLaneValidationTests

        case = DeepSeekDoctorAndLaneValidationTests(
            "test_doctor_paid_config_allows_deepseek_gateway_group_and_rejects_others"
        )
        self._assert_case_preserves_env(case)

    def test_capacity_script_config_suite_preserves_path_and_env(self) -> None:
        from tests.test_s9_capacity_script_config import CapacityScriptConfigAcceptanceTest

        names = unittest.defaultTestLoader.getTestCaseNames(CapacityScriptConfigAcceptanceTest)
        self.assertGreater(len(names), 0)
        for name in names:
            with self.subTest(test=name):
                self._assert_case_preserves_env(CapacityScriptConfigAcceptanceTest(name))

    def test_doctor_paid_config_suite_preserves_path_and_env(self) -> None:
        from tests.test_s9_doctor_paid_config import DoctorPaidConfigTest

        names = unittest.defaultTestLoader.getTestCaseNames(DoctorPaidConfigTest)
        self.assertGreater(len(names), 0)
        for name in names:
            with self.subTest(test=name):
                self._assert_case_preserves_env(DoctorPaidConfigTest(name))

    def test_cli_flow_mixin_with_subclass_patch_dict_cleanup_preserves_env(self) -> None:
        class _ProbeSubTest(CliFlowMixin, unittest.TestCase):
            def setUp(self) -> None:
                super().setUp()
                fake_bin = self.root / "fake_bin"
                fake_bin.mkdir(exist_ok=True)
                path_patch = patch.dict(
                    os.environ,
                    {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
                )
                path_patch.start()
                self.addCleanup(path_patch.stop)

            def test_probe(self) -> None:
                self.assertEqual(os.environ.get("WORKRO_CONFIG_DIR"), str(self.config_dir))

        self._assert_case_preserves_env(_ProbeSubTest("test_probe"))


class EnvPathHygieneStaticTests(unittest.TestCase):
    """Static AST guards preventing unguarded PATH mutations and addModuleCleanup leaks."""

    def test_no_test_module_uses_clean_lanes_or_add_module_cleanup_or_unguarded_path_mutation(self) -> None:
        violations: list[str] = []
        for path in sorted(TESTS_DIR.rglob("*.py")):
            if path.name in _STATIC_PATH_ALLOWLIST or path.name == Path(__file__).name:
                continue
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, str(path))
            parents: dict[ast.AST, ast.AST] = {}
            for parent in ast.walk(tree):
                for child in ast.iter_child_nodes(parent):
                    parents[child] = parent

            def _ancestors(node: ast.AST) -> list[ast.AST]:
                out: list[ast.AST] = []
                cur = node
                while cur in parents:
                    cur = parents[cur]
                    out.append(cur)
                return out

            rel = path.relative_to(REPO_ROOT).as_posix()
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "tests.test_doctor":
                    for alias in node.names:
                        if alias.name == "_clean_lanes":
                            violations.append(f"{rel}:{node.lineno}: imports leaky _clean_lanes from tests.test_doctor")
                elif isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name) and node.func.id == "_clean_lanes":
                        violations.append(f"{rel}:{node.lineno}: calls _clean_lanes()")
                    elif isinstance(node.func, ast.Attribute) and node.func.attr == "addModuleCleanup":
                        violations.append(f"{rel}:{node.lineno}: calls addModuleCleanup() (not flushed by pytest)")
                    elif (
                        isinstance(node.func, ast.Attribute)
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "os"
                        and node.func.attr in ("putenv", "unsetenv")
                    ):
                        violations.append(f"{rel}:{node.lineno}: calls os.{node.func.attr}()")
                    elif isinstance(node.func, ast.Attribute) and _is_os_environ(node.func.value):
                        if node.func.attr == "clear":
                            violations.append(f"{rel}:{node.lineno}: calls os.environ.clear()")
                        elif (
                            node.func.attr == "pop"
                            and node.args
                            and _const_str(node.args[0]) == "PATH"
                            and not _is_inside_patch_dict_environ(_ancestors(node))
                        ):
                            violations.append(f"{rel}:{node.lineno}: unguarded os.environ.pop('PATH')")
                elif isinstance(node, (ast.Assign, ast.AugAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        if (
                            isinstance(target, ast.Subscript)
                            and _is_os_environ(target.value)
                            and _const_str(target.slice) == "PATH"
                            and not _is_inside_patch_dict_environ(_ancestors(node))
                        ):
                            violations.append(f"{rel}:{node.lineno}: unguarded os.environ['PATH'] assignment")
                elif isinstance(node, ast.Delete):
                    for target in node.targets:
                        if (
                            isinstance(target, ast.Subscript)
                            and _is_os_environ(target.value)
                            and _const_str(target.slice) == "PATH"
                            and not _is_inside_patch_dict_environ(_ancestors(node))
                        ):
                            violations.append(f"{rel}:{node.lineno}: unguarded del os.environ['PATH']")

        self.assertEqual(violations, [], "Found PATH/env hygiene violations:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
