"""Structural macOS /var -> /private/var symlink-TMPDIR CI guard (W8-2).

Verifies:
1. Runtime execution under a symlinked TMPDIR: raw un-realpathed TemporaryDirectory()
   paths trigger O_NOFOLLOW rejection in workro.policy.read_config_object, while
   os.path.realpath / Path.resolve() paths pass cleanly with policy.resolve_config_dir.
2. Fast (<0.2s) AST guard across all wave test files (`tests/test_i593_w*.py`,
   `tests/test_i598_w*.py`, and any future `tests/test_i5[0-9][0-9]_w*.py` /
   `tests/test_i6[0-9][0-9]_w*.py`) requiring every TemporaryDirectory() usage to
   resolve via realpath/resolve() (or carry an explicit `# allow-symlink-tmp`
   opt-out comment).
3. .github/workflows/ci.yml wires up the symlink-TMPDIR guard step.

Zero cross-test imports; Python 3.9+ stdlib only.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import tempfile
import textwrap
import unittest
from unittest import mock

from workro import policy

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = REPO_ROOT / "tests"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
ALLOW_COMMENT = "# allow-symlink-tmp"


def _is_tempdir_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    fn = node.func
    if isinstance(fn, ast.Name):
        return fn.id == "TemporaryDirectory"
    if isinstance(fn, ast.Attribute):
        return fn.attr == "TemporaryDirectory"
    return False


def _line_has_allow_comment(lines: list[str], start_lineno: int, end_lineno: int | None) -> bool:
    end = end_lineno if end_lineno is not None else start_lineno
    for lineno in range(max(1, start_lineno), min(len(lines), end) + 1):
        if ALLOW_COMMENT in lines[lineno - 1]:
            return True
    return False


def _expr_matches_target(node: ast.AST, target_name: str, *, attr_mode: bool) -> bool:
    """Match either `var` (context-manager) or `var.name` / `self._var.name` (assigned obj)."""
    if not attr_mode:
        return isinstance(node, ast.Name) and node.id == target_name
    # Allow `td.name`, `self._td.name`, or `td` / `self._td` directly.
    if isinstance(node, ast.Attribute) and node.attr == "name":
        base = node.value
        if "." in target_name:
            obj_name, attr_name = target_name.split(".", 1)
            return (
                isinstance(base, ast.Attribute)
                and isinstance(base.value, ast.Name)
                and base.value.id == obj_name
                and base.attr == attr_name
            )
        return isinstance(base, ast.Name) and base.id == target_name
    if "." in target_name:
        obj_name, attr_name = target_name.split(".", 1)
        return (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == obj_name
            and node.attr == attr_name
        )
    return isinstance(node, ast.Name) and node.id == target_name


def _is_path_ctor_of(node: ast.AST, target_name: str, *, attr_mode: bool) -> bool:
    if not isinstance(node, ast.Call):
        return False
    fn = node.func
    is_path = (isinstance(fn, ast.Name) and fn.id == "Path") or (
        isinstance(fn, ast.Attribute) and fn.attr == "Path"
    )
    if not is_path or not node.args:
        return False
    return _expr_matches_target(node.args[0], target_name, attr_mode=attr_mode)


def _body_resolves_target(body: list[ast.stmt], target_name: str, *, attr_mode: bool) -> bool:
    for stmt in body:
        for node in ast.walk(stmt):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            # Pattern 1: realpath(<target>) or os.path.realpath(<target>)
            if (isinstance(fn, ast.Name) and fn.id == "realpath") or (
                isinstance(fn, ast.Attribute) and fn.attr == "realpath"
            ):
                if any(_expr_matches_target(arg, target_name, attr_mode=attr_mode) for arg in node.args):
                    return True
            # Pattern 2: Path(<target>).resolve() or <target>.resolve()
            if isinstance(fn, ast.Attribute) and fn.attr == "resolve":
                if _expr_matches_target(fn.value, target_name, attr_mode=attr_mode) or _is_path_ctor_of(
                    fn.value, target_name, attr_mode=attr_mode
                ):
                    return True
    return False


def _assign_target_name(target: ast.AST) -> str | None:
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
        return f"{target.value.id}.{target.attr}"
    return None


def scan_tempdir_realpath_violations(source: str, filename: str = "<snippet>") -> list[str]:
    """Return violations for TemporaryDirectory() calls that do not resolve symlinks."""
    tree = ast.parse(source, filename=filename)
    lines = source.splitlines()
    violations: list[str] = []
    handled_calls: set[int] = set()

    def check_block(stmts: list[ast.stmt]) -> None:
        for idx, stmt in enumerate(stmts):
            if isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    if _is_tempdir_call(item.context_expr):
                        call = item.context_expr
                        handled_calls.add(id(call))
                        if _line_has_allow_comment(lines, stmt.lineno, getattr(call, "end_lineno", call.lineno)):
                            continue
                        if not isinstance(item.optional_vars, ast.Name) or not _body_resolves_target(
                            stmt.body, item.optional_vars.id, attr_mode=False
                        ):
                            violations.append(
                                f"{filename}:{call.lineno}: TemporaryDirectory() without realpath/resolve()"
                            )
                check_block(stmt.body)
            elif isinstance(stmt, ast.Assign) and _is_tempdir_call(stmt.value):
                call = stmt.value
                handled_calls.add(id(call))
                if not _line_has_allow_comment(lines, stmt.lineno, getattr(call, "end_lineno", call.lineno)):
                    target_names = [_assign_target_name(t) for t in stmt.targets]
                    resolved = any(
                        name is not None and _body_resolves_target(stmts[idx + 1 :], name, attr_mode=True)
                        for name in target_names
                    )
                    if not resolved:
                        violations.append(
                            f"{filename}:{call.lineno}: assigned TemporaryDirectory() without realpath/resolve()"
                        )
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None and _is_tempdir_call(stmt.value):
                call = stmt.value
                handled_calls.add(id(call))
                if not _line_has_allow_comment(lines, stmt.lineno, getattr(call, "end_lineno", call.lineno)):
                    name = _assign_target_name(stmt.target)
                    if name is None or not _body_resolves_target(stmts[idx + 1 :], name, attr_mode=True):
                        violations.append(
                            f"{filename}:{call.lineno}: assigned TemporaryDirectory() without realpath/resolve()"
                        )
            else:
                for field in ("body", "orelse", "finalbody"):
                    child = getattr(stmt, field, None)
                    if isinstance(child, list):
                        check_block(child)
                handlers = getattr(stmt, "handlers", None)
                if isinstance(handlers, list):
                    for handler in handlers:
                        check_block(handler.body)

    check_block(tree.body)

    for node in ast.walk(tree):
        if _is_tempdir_call(node) and id(node) not in handled_calls:
            if not _line_has_allow_comment(lines, node.lineno, getattr(node, "end_lineno", node.lineno)):
                violations.append(
                    f"{filename}:{node.lineno}: bare TemporaryDirectory() without realpath/resolve()"
                )
    return violations


# Frozen pre-W5 legacy wave tests written before the Wave 5 symlink-TMPDIR rule.
# Never add new entries here; all Wave 5+ and all future i5xx/i6xx wave tests are guarded.
_LEGACY_PRE_W5_ALLOWLIST = frozenset({
    "test_i593_w2_deploy_ops.py",
    "test_i593_w4_accept_swift_split.py",
    "test_i593_w4_live_board_ux.py",
    "test_i593_w4_secret_parity.py",
})

_GUARDED_WAVE_GLOBS = (
    "test_i593_w*.py",
    "test_i598_w*.py",
    "test_i5[0-9][0-9]_w*.py",
    "test_i6[0-9][0-9]_w*.py",
)


def _iter_guarded_wave_test_files(tests_dir: Path = TESTS_DIR) -> list[Path]:
    matched: set[Path] = set()
    for pattern in _GUARDED_WAVE_GLOBS:
        matched.update(tests_dir.glob(pattern))
    return sorted(
        p for p in matched if p.is_file() and p.name not in _LEGACY_PRE_W5_ALLOWLIST
    )


class SymlinkTmpdirRuntimeGuardTests(unittest.TestCase):
    """Prove symlinked TMPDIR behavior matches macOS /var -> /private/var O_NOFOLLOW semantics."""

    def test_symlinked_tmpdir_rejects_raw_path_and_accepts_realpathed_policy_config_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="w8-sym-guard-") as base_raw:
            base = Path(os.path.realpath(base_raw))
            real_tmp = base / "real-tmp"
            real_tmp.mkdir()
            sym_tmp = base / "sym-tmp"
            sym_tmp.symlink_to(real_tmp)

            # Force tempfile.TemporaryDirectory() to allocate under our symlinked TMPDIR
            # (mirroring macOS /var -> /private/var even when invoked on Linux).
            orig_tempdir = tempfile.tempdir
            try:
                tempfile.tempdir = None
                with mock.patch.dict(os.environ, {"TMPDIR": str(sym_tmp)}, clear=False):
                    with tempfile.TemporaryDirectory(prefix="cfg-") as raw_cfg:
                        real_cfg = Path(os.path.realpath(raw_cfg))
                        self.assertNotEqual(raw_cfg, str(real_cfg))
                        self.assertTrue(raw_cfg.startswith(str(sym_tmp)))
                        (real_cfg / "limits.json").write_text(
                            json.dumps({"freshness_s": 600}),
                            encoding="utf-8",
                        )

                        # Un-realpathed path traverses sym-tmp -> O_NOFOLLOW rejects it!
                        raw_resolved = policy.resolve_config_dir(raw_cfg)
                        with self.assertRaises(policy.ConfigFileError) as ctx:
                            policy.read_config_object(raw_resolved / "limits.json")
                        self.assertEqual(ctx.exception.kind, "config_dir_invalid")

                        # Realpathed path via os.path.realpath or Path.resolve() succeeds!
                        for candidate in (real_cfg, Path(raw_cfg).resolve()):
                            cfg_dir = policy.resolve_config_dir(candidate)
                            loaded = policy.read_config_object(cfg_dir / "limits.json")
                            self.assertEqual(loaded, {"freshness_s": 600})
                            via_loader = policy.load_json_config("limits.json", config_dir=candidate)
                            self.assertEqual(via_loader, {"freshness_s": 600})
            finally:
                tempfile.tempdir = orig_tempdir

    def test_ambient_tmpdir_realpath_pattern_works_with_policy_resolve_config_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="w8-ambient-") as raw_tmp:
            real_dir = Path(os.path.realpath(raw_tmp))
            (real_dir / "config.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
            env_dir = policy.resolve_config_dir(env={"WORKRO_CONFIG_DIR": str(real_dir)})
            self.assertEqual(env_dir, real_dir)
            self.assertEqual(policy.read_config_object(env_dir / "config.json"), {"ok": True})


class SymlinkTmpdirAstGuardTests(unittest.TestCase):
    """Fast AST guard across all wave test files (i593, i598, and future i5xx/i6xx waves)."""

    def test_all_wave_tests_resolve_temporary_directory_symlinks(self) -> None:
        files = _iter_guarded_wave_test_files()
        names = {p.name for p in files}
        self.assertGreaterEqual(
            len(files),
            20,
            f"expected >= 20 guarded wave test files, found: {[p.name for p in files]}",
        )
        self.assertTrue(
            any(name.startswith("test_i593_w10_") for name in names),
            f"expected i593 w10 wave tests in guarded set: {sorted(names)}",
        )
        self.assertTrue(
            any(name.startswith("test_i598_w11_") for name in names),
            f"expected i598 w11 wave tests in guarded set: {sorted(names)}",
        )
        all_violations: list[str] = []
        for path in files:
            source = path.read_text(encoding="utf-8")
            all_violations.extend(scan_tempdir_realpath_violations(source, path.relative_to(REPO_ROOT).as_posix()))
        self.assertEqual(all_violations, [], "\n".join(all_violations))

    def test_wave_glob_automatically_guards_future_i5xx_and_i6xx_wave_tests(self) -> None:
        with tempfile.TemporaryDirectory(prefix="w12-wave-glob-") as raw_tmp:
            tmp = Path(os.path.realpath(raw_tmp))
            expected = [
                "test_i593_w12_future.py",
                "test_i598_w12_future.py",
                "test_i599_w1_future.py",
                "test_i601_w3_future.py",
            ]
            ignored = [
                "test_i593_w2_deploy_ops.py",
                "test_other.py",
                "test_i700_w1_other.py",
            ]
            for name in expected + ignored:
                (tmp / name).write_text("pass\n", encoding="utf-8")
            matched = [p.name for p in _iter_guarded_wave_test_files(tmp)]
            self.assertEqual(matched, sorted(expected))

    def test_ast_guard_accepts_realpath_resolve_and_opt_out_and_rejects_raw_usage(self) -> None:
        good_snippets = (
            (
                "with_realpath",
                """
                import os, tempfile
                from pathlib import Path
                def f():
                    with tempfile.TemporaryDirectory() as tmp:
                        root = Path(os.path.realpath(tmp))
                """,
            ),
            (
                "with_path_resolve",
                """
                import tempfile
                from pathlib import Path
                def f():
                    with tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp).resolve()
                """,
            ),
            (
                "attr_assign_realpath",
                """
                import os, tempfile
                from pathlib import Path
                class C:
                    def setUp(self):
                        self._td = tempfile.TemporaryDirectory()
                        self.root = Path(os.path.realpath(self._td.name))
                """,
            ),
            (
                "explicit_opt_out",
                """
                import tempfile
                def f():
                    with tempfile.TemporaryDirectory() as tmp:  # allow-symlink-tmp
                        return tmp
                """,
            ),
        )
        for label, snippet in good_snippets:
            with self.subTest(good=label):
                self.assertEqual(scan_tempdir_realpath_violations(textwrap.dedent(snippet), label), [])

        bad_snippets = (
            (
                "raw_with_path",
                """
                import tempfile
                from pathlib import Path
                def f():
                    with tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp)
                """,
            ),
            (
                "raw_attr_assign",
                """
                import tempfile
                from pathlib import Path
                class C:
                    def setUp(self):
                        self._td = tempfile.TemporaryDirectory()
                        self.root = Path(self._td.name)
                """,
            ),
            (
                "raw_bare_call",
                """
                from tempfile import TemporaryDirectory
                def f():
                    return TemporaryDirectory().name
                """,
            ),
        )
        for label, snippet in bad_snippets:
            with self.subTest(bad=label):
                hits = scan_tempdir_realpath_violations(textwrap.dedent(snippet), label)
                self.assertEqual(len(hits), 1, f"expected 1 violation for {label}, got {hits}")


class CIWorkflowSymlinkGuardWiringTests(unittest.TestCase):
    """Verify .github/workflows/ci.yml wires up the symlinked TMPDIR CI guard step."""

    def test_ci_yml_wires_symlink_tmpdir_guard_step(self) -> None:
        text = CI_WORKFLOW.read_text(encoding="utf-8")
        marker = "      - name: Verify symlinked TMPDIR compatibility (macOS /var guard)\n"
        self.assertIn(marker, text)
        step_block = text.split(marker, 1)[1].split("\n  part-py312:", 1)[0]
        for required in (
            "needs.plan.outputs.docs_only != 'true' && matrix.part == 0",
            "RUNNER_TEMP",
            "real-tmp",
            "sym-tmp",
            'ln -sfn -- "$real_tmp" "$sym_tmp"',
            'TMPDIR="$sym_tmp" PYTHONPATH=src python -m pytest -q',
            "tests/test_i593_w8_ci_symlink_guard.py",
            "tests/test_i593_w5_cursor_cloud_split.py",
            "tests/test_i593_w7_readings_split.py",
        ):
            self.assertIn(required, step_block, f"ci.yml symlink guard step missing: {required}")


if __name__ == "__main__":
    unittest.main()
