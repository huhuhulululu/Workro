"""Tests for suggest_targeted_verify and emit_task_specs auto-verify (Sprint-9 Track 3)."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

from workro import dispatch, plan_check


def _task(
    task_id: str,
    allowed_files: list[str],
    *,
    verify: object = ...,
    risk: str = "small",
    depends_on: list | None = None,
) -> dict:
    doc: dict = {
        "id": task_id,
        "title": f"Task {task_id}",
        "task_prompt": f"Implement {task_id} cleanly.",
        "allowed_files": list(allowed_files),
        "risk": risk,
        "depends_on": list(depends_on) if depends_on is not None else [],
    }
    if verify is not ...:
        doc["verify"] = verify
    return doc


class SuggestTargetedVerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-s9-auto-verify-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()

    def _write(self, rel_path: str, content: str) -> Path:
        target = self.checkout / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def _enable_leak_scan(self) -> Path:
        return self._write("scripts/leak_scan.py", "raise SystemExit(0)\n")

    def test_normpath_and_reject_absolute_dotdot_non_py_direct_and_import_reached(self) -> None:
        self._write("src/example/core.py", "VALUE = 1\n")
        self._write("topmod.py", "VALUE = 2\n")
        self._write("tests/test_core.py", "import example.core\n")
        self._write("tests/test_top.py", "import topmod\n")

        # Direct paths normalized via posixpath.normpath.
        direct_cmds = plan_check.suggest_targeted_verify(
            [
                "./tests/test_beta.py",
                "tests//test_alpha.py",
                "tests/./sub//test_gamma.py",
            ],
            self.checkout,
        )
        self.assertEqual(
            direct_cmds,
            [
                "PYTHONPATH=src python3 -B -m unittest "
                "tests.sub.test_gamma tests.test_alpha tests.test_beta"
            ],
        )

        # Import-reached paths normalized via posixpath.normpath (src and root layouts).
        import_cmds = plan_check.suggest_targeted_verify(
            ["./src/example//core.py", "src/example/./core.py", "./topmod.py"],
            self.checkout,
        )
        self.assertEqual(
            import_cmds,
            ["PYTHONPATH=src python3 -B -m unittest tests.test_core tests.test_top"],
        )

        # Glob .py source pattern resolves existing checkout source modules.
        glob_cmds = plan_check.suggest_targeted_verify(["src/example/*.py"], self.checkout)
        self.assertEqual(
            glob_cmds,
            ["PYTHONPATH=src python3 -B -m unittest tests.test_core"],
        )

        # Negative cases: absolute paths, '..' segments, non-.py files, trailing slash,
        # backslashes, NUL bytes, Windows drive paths must be rejected for both direct
        # and import-reached lookup.
        rejected_direct = [
            "/tests/test_abs.py",
            "//tests/test_abs2.py",
            "../tests/test_up.py",
            "tests/../../tests/test_escape.py",
            "tests/sub/../test_dotdot.py",
            "..",
            ".",
            "",
            "tests/test_notes.txt",
            "tests/test_compiled.pyc",
            "tests/test_upper.PY",
            "tests/test_dir.py/",
            "docs/guide.md",
            "tests\\test_win.py",
            "C:/tests/test_drive.py",
            "tests/test_nul.py\x00",
        ]
        self.assertEqual(plan_check.suggest_targeted_verify(rejected_direct, self.checkout), [])

        rejected_sources = [
            "/src/example/core.py",
            "//src/example/core.py",
            "../src/example/core.py",
            "src/example/../example/core.py",
            "src/example/core.txt",
            "src/example/core.pyc",
            "src/example/core.py/",
            "src\\example\\core.py",
            "C:/src/example/core.py",
            "src/example",
            ".",
        ]
        self.assertEqual(plan_check.suggest_targeted_verify(rejected_sources, self.checkout), [])

    def test_pycache_directory_skipped_but_literal_pycache_file_kept_direct_and_import_reached(self) -> None:
        self._write("src/example/core.py", "VALUE = 1\n")
        self._write("tests/__pycache__.py", "import example.core\n")
        self._write("tests/sub/__pycache__.py", "import example.core\n")
        self._write("tests/__pycache__/test_cached.py", "import example.core\n")
        self._write("tests/sub/__pycache__/test_nested.py", "import example.core\n")
        self._write("tests/__pycache__/inner/test_deep.py", "import example.core\n")

        # Direct paths.
        direct_cmds = plan_check.suggest_targeted_verify(
            [
                "tests/__pycache__.py",
                "tests/sub/__pycache__.py",
                "tests/__pycache__/test_cached.py",
                "tests/sub/__pycache__/test_nested.py",
                "tests/__pycache__/inner/test_deep.py",
            ],
            self.checkout,
        )
        self.assertEqual(
            direct_cmds,
            [
                "PYTHONPATH=src python3 -B -m unittest "
                "tests.__pycache__ tests.sub.__pycache__"
            ],
        )

        # Import-reached paths through the same helper.
        import_cmds = plan_check.suggest_targeted_verify(["src/example/core.py"], self.checkout)
        self.assertEqual(
            import_cmds,
            [
                "PYTHONPATH=src python3 -B -m unittest "
                "tests.__pycache__ tests.sub.__pycache__"
            ],
        )

    def test_isidentifier_unicode_combining_marks_kept_and_hyphens_skipped_direct_and_import_reached(self) -> None:
        # 'x\u0301' has no single NFC precomposed character, so it stays identical
        # across Linux ext4 and macOS HFS+/APFS, passes str.isidentifier(), and fails \w+.
        comb_mod = "test_x\u0301"
        comb_dir = "pkg_y\u0301"
        comb_leaf = "test_z\u0308"
        self.assertTrue(comb_mod.isidentifier())
        self.assertTrue(comb_dir.isidentifier())
        self.assertTrue(comb_leaf.isidentifier())

        self._write("src/example/core.py", "VALUE = 1\n")
        self._write(f"tests/{comb_mod}.py", "import example.core\n")
        self._write(f"tests/{comb_dir}/{comb_leaf}.py", "import example.core\n")
        self._write("tests/test-hyphen.py", "import example.core\n")
        self._write("tests/bad-dir/test_ok.py", "import example.core\n")
        self._write("tests/123_digit.py", "import example.core\n")
        self._write("tests/test.extra.py", "import example.core\n")
        self._write("tests/with space.py", "import example.core\n")

        # Direct paths (also check NFD combining mark 'cafe\u0301').
        direct_cmds = plan_check.suggest_targeted_verify(
            [
                f"tests/{comb_mod}.py",
                f"tests/{comb_dir}/{comb_leaf}.py",
                "tests/cafe\u0301.py",
                "tests/test-hyphen.py",
                "tests/bad-dir/test_ok.py",
                "tests/123_digit.py",
                "tests/test.extra.py",
                "tests/with space.py",
                "tests/.py",
                "tests.py",
                "other/tests/test_other.py",
                "tests_extra/test_other.py",
            ],
            self.checkout,
        )
        expected_direct = sorted(
            [
                f"tests.{comb_mod}",
                f"tests.{comb_dir}.{comb_leaf}",
                "tests.cafe\u0301",
            ]
        )
        self.assertEqual(
            direct_cmds,
            [f"PYTHONPATH=src python3 -B -m unittest {' '.join(expected_direct)}"],
        )

        # Import-reached paths.
        import_cmds = plan_check.suggest_targeted_verify(["src/example/core.py"], self.checkout)
        expected_import = sorted([f"tests.{comb_mod}", f"tests.{comb_dir}.{comb_leaf}"])
        self.assertEqual(
            import_cmds,
            [f"PYTHONPATH=src python3 -B -m unittest {' '.join(expected_import)}"],
        )

    def test_tests_init_maps_to_tests_dunder_init_direct_and_import_reached(self) -> None:
        self._write("src/example/core.py", "VALUE = 1\n")
        self._write("tests/__init__.py", "import example.core\n")
        self._write("tests/sub/__init__.py", "import example.core\n")

        direct_cmds = plan_check.suggest_targeted_verify(
            ["tests/__init__.py", "tests/sub/__init__.py"],
            self.checkout,
        )
        self.assertEqual(
            direct_cmds,
            ["PYTHONPATH=src python3 -B -m unittest tests.__init__ tests.sub.__init__"],
        )

        import_cmds = plan_check.suggest_targeted_verify(["src/example/core.py"], self.checkout)
        self.assertEqual(
            import_cmds,
            ["PYTHONPATH=src python3 -B -m unittest tests.__init__ tests.sub.__init__"],
        )

    def test_sorted_deduplicated_and_empty_target_emits_no_unittest_command(self) -> None:
        self._write("src/example/core.py", "VALUE = 1\n")
        self._write("tests/test_z.py", "import example.core\n")
        self._write("tests/test_a.py", "from example import core\n")
        self._write("tests/test_m.py", "from example.core import VALUE\n")
        self._write("tests/test_unrelated.py", "import example.other\n")

        allowed = [
            "tests/test_z.py",
            "./tests/test_a.py",
            "tests//test_z.py",
            "src/example/core.py",
        ]
        before = list(allowed)
        cmds = plan_check.suggest_targeted_verify(allowed, self.checkout)
        self.assertEqual(allowed, before)
        self.assertEqual(
            cmds,
            [
                "PYTHONPATH=src python3 -B -m unittest "
                "tests.test_a tests.test_m tests.test_z"
            ],
        )

        # Empty target set without leak_scan.py -> empty list (no bare unittest or discover).
        for empty_case in ([], ["docs/readme.md"], ["src/example/untested.py"], ["tests/bad-name.py"]):
            with self.subTest(empty_case=empty_case):
                self.assertEqual(plan_check.suggest_targeted_verify(empty_case, self.checkout), [])

        # Enable scripts/leak_scan.py -> appended both with and without unittest targets.
        self._enable_leak_scan()
        self.assertEqual(
            plan_check.suggest_targeted_verify(["docs/readme.md"], self.checkout),
            ["python3 scripts/leak_scan.py"],
        )
        self.assertEqual(
            plan_check.suggest_targeted_verify(["src/example/core.py"], self.checkout),
            [
                "PYTHONPATH=src python3 -B -m unittest "
                "tests.test_a tests.test_m tests.test_z",
                "python3 scripts/leak_scan.py",
            ],
        )

    def test_checkout_none_symlinked_checkout_and_leak_scan_containment(self) -> None:
        # checkout=None still maps direct test paths without leak_scan.
        self.assertEqual(
            plan_check.suggest_targeted_verify(["tests/test_only.py"], None),
            ["PYTHONPATH=src python3 -B -m unittest tests.test_only"],
        )
        self.assertEqual(plan_check.suggest_targeted_verify(["src/example/core.py"], None), [])

        # Symlinked checkout (macOS /var -> /private/var simulation).
        self._write("src/example/core.py", "VALUE = 1\n")
        self._write("tests/test_core.py", "import example.core\n")
        self._enable_leak_scan()
        link_checkout = self.root / "linked-checkout"
        link_checkout.symlink_to(self.checkout, target_is_directory=True)
        self.assertEqual(
            plan_check.suggest_targeted_verify(["src/example/core.py"], link_checkout),
            [
                "PYTHONPATH=src python3 -B -m unittest tests.test_core",
                "python3 scripts/leak_scan.py",
            ],
        )

        # Escaping symlink for scripts/leak_scan.py and tests/test_escape.py must be ignored.
        outside_checkout = self.root / "outside-repo"
        outside_checkout.mkdir()
        outside_leak = self.root / "outside_leak.py"
        outside_leak.write_text("raise SystemExit(0)\n", encoding="utf-8")
        outside_test = self.root / "outside_test.py"
        outside_test.write_text("import example.core\n", encoding="utf-8")
        (outside_checkout / "scripts").mkdir()
        (outside_checkout / "scripts" / "leak_scan.py").symlink_to(outside_leak)
        (outside_checkout / "tests").mkdir()
        (outside_checkout / "tests" / "test_escape.py").symlink_to(outside_test)
        self.assertEqual(
            plan_check.suggest_targeted_verify(["src/example/core.py"], outside_checkout),
            [],
        )

        # Directory named scripts/leak_scan.py must not be treated as a script file.
        dir_leak_checkout = self.root / "dir-leak-checkout"
        (dir_leak_checkout / "scripts" / "leak_scan.py").mkdir(parents=True)
        self.assertEqual(
            plan_check.suggest_targeted_verify(["tests/test_a.py"], dir_leak_checkout),
            ["PYTHONPATH=src python3 -B -m unittest tests.test_a"],
        )

        # Invalid arguments fail closed.
        with self.assertRaises(ValueError):
            plan_check.suggest_targeted_verify("tests/test_a.py", self.checkout)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            plan_check.suggest_targeted_verify(["tests/test_a.py"], self.root / "missing-checkout")
        reg_file = self.root / "not-a-dir"
        reg_file.write_text("x\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            plan_check.suggest_targeted_verify(["tests/test_a.py"], reg_file)


class EmitTaskSpecsAutoVerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-s9-emit-auto-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()

    def _write(self, rel_path: str, content: str) -> Path:
        target = self.checkout / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def test_emit_task_specs_auto_verify_flag_fills_missing_empty_and_preserves_explicit(self) -> None:
        self._write("src/example/core.py", "VALUE = 1\n")
        self._write("tests/test_core.py", "import example.core\n")
        self._write("tests/__pycache__.py", "import example.core\n")
        self._write("tests/__pycache__/test_skip.py", "import example.core\n")
        self._write("tests/test-skip.py", "import example.core\n")
        self._write("scripts/leak_scan.py", "raise SystemExit(0)\n")

        link_checkout = self.root / "linked-checkout"
        link_checkout.symlink_to(self.checkout, target_is_directory=True)
        real_out = self.root / "real-out"
        real_out.mkdir()
        link_out = self.root / "linked-out"
        link_out.symlink_to(real_out, target_is_directory=True)

        plan_doc = {
            "tasks": [
                _task("t1-missing", ["src/example/core.py"]),
                _task("t2-empty", ["tests/test_direct.py"], verify=[]),
                _task("t3-docs", ["docs/guide.md"]),
                _task("t4-explicit", ["docs/custom.md"], verify=["python3 scripts/custom.py"]),
            ]
        }
        snapshot = copy.deepcopy(plan_doc)

        emitted = plan_check.emit_task_specs(
            plan_doc,
            link_out,
            auto_verify=True,
            checkout=link_checkout,
        )
        self.assertEqual(plan_doc, snapshot)
        self.assertEqual(len(emitted), 4)

        by_id = {
            doc["id"]: doc
            for doc in (json.loads(p.read_text(encoding="utf-8")) for p in emitted)
        }
        self.assertEqual(
            by_id["t1-missing"]["verify"],
            [
                "PYTHONPATH=src python3 -B -m unittest tests.__pycache__ tests.test_core",
                "python3 scripts/leak_scan.py",
            ],
        )
        self.assertEqual(
            by_id["t2-empty"]["verify"],
            [
                "PYTHONPATH=src python3 -B -m unittest tests.test_direct",
                "python3 scripts/leak_scan.py",
            ],
        )
        self.assertEqual(by_id["t3-docs"]["verify"], ["python3 scripts/leak_scan.py"])
        self.assertEqual(by_id["t4-explicit"]["verify"], ["python3 scripts/custom.py"])

        # Emitted specs are accepted by plan_check CLI and dispatch.prepare_batch.
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = plan_check.main(["--plan", *(str(p) for p in emitted)])
        self.assertEqual(rc, plan_check.EXIT_OK, err_buf.getvalue())
        self.assertTrue(json.loads(out_buf.getvalue())["ok"])

        cfg_dir = self.root / "config"
        cfg_dir.mkdir()
        (cfg_dir / "limits.json").write_text(
            json.dumps({"local_workers": {"value": [1, 2]}}),
            encoding="utf-8",
        )
        flat_specs, _ = dispatch.prepare_batch(
            [str(p) for p in emitted],
            "example/fixture",
            ("normal", "local_only", "phi"),
            str(cfg_dir),
        )
        self.assertEqual(len(flat_specs), 4)

    def test_emit_task_specs_verify_auto_sentinel_and_empty_target_without_leak_scan(self) -> None:
        self._write("src/example/core.py", "VALUE = 1\n")
        self._write("tests/__init__.py", "import example.core\n")
        self._write("tests/test_x\u0301.py", "import example.core\n")

        plan_doc = {
            "tasks": [
                _task("t1-auto", ["src/example/core.py"], verify="auto"),
                _task("t2-empty-auto", ["docs/notes.md"], verify="auto"),
                _task("t3-explicit", ["docs/other.md"], verify=["python3 scripts/other.py"]),
            ]
        }
        out_dir = self.root / "out-sentinel"
        emitted = plan_check.emit_task_specs(plan_doc, out_dir, checkout=self.checkout)
        by_id = {
            doc["id"]: doc
            for doc in (json.loads(p.read_text(encoding="utf-8")) for p in emitted)
        }
        self.assertEqual(
            by_id["t1-auto"]["verify"],
            ["PYTHONPATH=src python3 -B -m unittest tests.__init__ tests.test_x\u0301"],
        )
        self.assertEqual(by_id["t2-empty-auto"]["verify"], [])
        self.assertEqual(by_id["t3-explicit"]["verify"], ["python3 scripts/other.py"])

        # Direct test file with verify="auto" works even when checkout is None.
        no_checkout_out = self.root / "out-no-checkout"
        emitted_no_co = plan_check.emit_task_specs(
            {"tasks": [_task("t1-direct", ["tests/test_direct.py"], verify="auto")]},
            no_checkout_out,
        )
        doc = json.loads(emitted_no_co[0].read_text(encoding="utf-8"))
        self.assertEqual(
            doc["verify"],
            ["PYTHONPATH=src python3 -B -m unittest tests.test_direct"],
        )

    def test_emit_task_specs_auto_verify_rejects_invalid_inputs_without_writing_files(self) -> None:
        cases = (
            ("missing_verify_without_flag", {"tasks": [_task("t1", ["tests/test_a.py"])]}, {}),
            ("empty_verify_without_flag", {"tasks": [_task("t1", ["tests/test_a.py"], verify=[])]}, {}),
            ("non_auto_string", {"tasks": [_task("t1", ["tests/test_a.py"], verify="manual")]}, {"auto_verify": True}),
            ("uppercase_AUTO", {"tasks": [_task("t1", ["tests/test_a.py"], verify="AUTO")]}, {"auto_verify": True}),
            ("non_bool_flag", {"tasks": [_task("t1", ["tests/test_a.py"])]}, {"auto_verify": "yes"}),
            (
                "missing_checkout",
                {"tasks": [_task("t1", ["tests/test_a.py"], verify="auto")]},
                {"checkout": self.root / "does-not-exist"},
            ),
        )
        for label, plan_doc, kwargs in cases:
            with self.subTest(case=label):
                out_dir = self.root / f"bad-{label}"
                with self.assertRaises(ValueError):
                    plan_check.emit_task_specs(plan_doc, out_dir, **kwargs)
                self.assertFalse(out_dir.exists())


if __name__ == "__main__":
    unittest.main()
