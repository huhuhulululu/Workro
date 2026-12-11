"""Tests for parallel-safety checker (workro.plan_check)."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from workro.plan_check import (
    EXIT_CONFLICT,
    EXIT_ERROR,
    EXIT_OK,
    check_parallel,
    find_cycles,
    literal_prefix,
    main,
    paths_conflict,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"


def _spec(
    spec_id: str,
    allowed_files: list[str],
    *,
    depends_on: list[str] | None = None,
    hard_deps: list[str] | None = None,
    data_level: str = "normal",
) -> dict:
    doc: dict = {
        "id": spec_id,
        "task_file": f"{spec_id}.md",
        "allowed_files": list(allowed_files),
        "verify": ["python3 -m unittest"],
        "title": f"task: {spec_id}",
        "data_level": data_level,
    }
    if depends_on is not None:
        doc["depends_on"] = list(depends_on)
    if hard_deps is not None:
        doc["hard_deps"] = list(hard_deps)
    return doc


class PathConflictRuleTests(unittest.TestCase):
    def test_overlap_exact_case_insensitive_and_nested(self) -> None:
        self.assertTrue(paths_conflict("src/a.py", "src/a.py"))
        self.assertTrue(paths_conflict("src/App.py", "SRC/app.py"))
        self.assertTrue(paths_conflict("src/a", "src/a/b.py"))
        self.assertTrue(paths_conflict("src/a/", "src/a/b.py"))
        self.assertTrue(paths_conflict("./src/a.py", "src\\a.py"))
        self.assertTrue(paths_conflict("src/x/../a.py", "src/a.py"))

    def test_non_overlap_segment_boundary(self) -> None:
        self.assertFalse(paths_conflict("src/a", "src/ab"))
        self.assertFalse(paths_conflict("src/a/", "src/ab/c.py"))
        self.assertFalse(paths_conflict("src/a/*.py", "src/ab/c.py"))
        self.assertFalse(paths_conflict("src/a.py", "src/b.py"))
        self.assertFalse(paths_conflict("src/*.py", "tests/test_a.py"))

    def test_glob_vs_literal(self) -> None:
        self.assertTrue(paths_conflict("src/*.py", "src/foo.py"))
        self.assertTrue(paths_conflict("src/foo.py", "src/*.py"))
        self.assertTrue(paths_conflict("src/*.py", "src/sub/foo.py"))
        self.assertTrue(paths_conflict("SRC/*.py", "src/foo.py"))
        self.assertTrue(paths_conflict("src/foo?.py", "src/foo1.py"))
        self.assertTrue(paths_conflict("src/[a-z].py", "src/x.py"))
        self.assertTrue(paths_conflict("src/a*.py", "src/ab.py"))
        self.assertFalse(paths_conflict("src/sub/*.py", "src/other/foo.py"))
        self.assertTrue(paths_conflict("src/*/../bar.py", "docs/guide.md"))

    def test_empty_prefix_conflicts_with_everything(self) -> None:
        empty_patterns = [
            "*.py",
            "*",
            "**",
            "**/*.py",
            "",
            ".",
            "./",
            "?a.py",
            "[a-z]/x.py",
            "../escape.py",
            "/abs/path.py",
        ]
        for pattern in empty_patterns:
            with self.subTest(pattern=pattern):
                self.assertEqual(literal_prefix(pattern), ())
                self.assertTrue(paths_conflict(pattern, "docs/guide.md"))
                self.assertTrue(paths_conflict("docs/guide.md", pattern))


class CheckParallelTests(unittest.TestCase):
    def test_disjoint_specs_have_no_conflicts(self) -> None:
        specs = [
            _spec("t1", ["src/a"]),
            _spec("t2", ["src/ab"]),
            _spec("t3", ["tests/test_a.py"]),
        ]
        self.assertEqual(check_parallel(specs), [])

    def test_overlapping_specs_reported(self) -> None:
        specs = [
            _spec("t1", ["src/a.py"]),
            _spec("t2", ["SRC/A.PY"]),
        ]
        conflicts = check_parallel(specs)
        self.assertEqual(
            conflicts,
            [{"kind": "file_overlap", "tasks": ["t1", "t2"], "paths": ["src/a.py", "SRC/A.PY"]}],
        )

    def test_glob_vs_literal_conflict_in_wave(self) -> None:
        specs = [
            _spec("t1", ["src/workro/*.py"]),
            _spec("t2", ["src/workro/plan_check.py"]),
        ]
        conflicts = check_parallel(specs)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["kind"], "file_overlap")
        self.assertEqual(conflicts[0]["tasks"], ["t1", "t2"])

    def test_empty_prefix_conflicts_with_unrelated_spec(self) -> None:
        specs = [
            _spec("t1", ["*.py"]),
            _spec("t2", ["docs/readme.md"]),
        ]
        conflicts = check_parallel(specs)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["kind"], "file_overlap")
        self.assertEqual(conflicts[0]["paths"], ["*.py", "docs/readme.md"])

    def test_serialized_dependency_allows_shared_file(self) -> None:
        specs = [
            _spec("w1", ["src/workro/cli.py"]),
            _spec("w2", ["src/workro/cli.py"], depends_on=["w1"]),
        ]
        self.assertEqual(check_parallel(specs), [])

    def test_transitive_dependency_allows_shared_file(self) -> None:
        specs = [
            _spec("w1", ["src/workro/cli.py"]),
            _spec("w2", ["src/workro/other.py"], depends_on=["w1"]),
            _spec("w3", ["src/workro/cli.py"], hard_deps=["w2"]),
        ]
        self.assertEqual(check_parallel(specs), [])

    def test_cycle_detection_two_and_three_nodes_and_self_loop(self) -> None:
        two_cycle = [
            _spec("a", ["src/a.py"], depends_on=["b"]),
            _spec("b", ["src/b.py"], depends_on=["a"]),
        ]
        self.assertEqual(find_cycles(two_cycle), [["a", "b", "a"]])
        conflicts = check_parallel(two_cycle)
        self.assertEqual(conflicts, [{"kind": "dependency_cycle", "cycle": ["a", "b", "a"]}])

        three_cycle = [
            _spec("n1", ["src/1.py"], hard_deps=["n2"]),
            _spec("n2", ["src/2.py"], hard_deps=["n3"]),
            _spec("n3", ["src/3.py"], hard_deps=["n1"]),
        ]
        self.assertEqual(find_cycles(three_cycle), [["n1", "n2", "n3", "n1"]])

        self_loop = [_spec("solo", ["src/s.py"], depends_on=["solo"])]
        self.assertEqual(find_cycles(self_loop), [["solo", "solo"]])

    def test_acyclic_diamond_and_external_dep_have_no_cycle(self) -> None:
        diamond = [
            _spec("a", ["src/a.py"], depends_on=["external-w0"]),
            _spec("b", ["src/b.py"], depends_on=["a"]),
            _spec("c", ["src/c.py"], depends_on=["a"]),
            _spec("d", ["src/d.py"], depends_on=["b", "c"]),
        ]
        self.assertEqual(find_cycles(diamond), [])
        self.assertEqual(check_parallel(diamond), [])

    def test_cycle_with_overlapping_files_reports_both(self) -> None:
        specs = [
            _spec("a", ["src/shared.py"], depends_on=["b"]),
            _spec("b", ["src/shared.py"], depends_on=["a"]),
        ]
        conflicts = check_parallel(specs)
        kinds = [c["kind"] for c in conflicts]
        self.assertIn("file_overlap", kinds)
        self.assertIn("dependency_cycle", kinds)

    def test_invalid_inputs_raise_value_error(self) -> None:
        with self.assertRaises(ValueError):
            check_parallel(["not-a-dict"])  # type: ignore[list-item]
        with self.assertRaises(ValueError):
            check_parallel([{"id": "bad", "allowed_files": "src/a.py"}])
        with self.assertRaises(ValueError):
            check_parallel([{"id": "bad", "allowed_files": ["src/a.py"], "depends_on": "other"}])


class PlanCheckCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-plan-check-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _write_json(self, name: str, payload: object) -> Path:
        path = self.root / name
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return path

    def _run_cli(self, *paths: Path) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing}" if existing else str(SRC_DIR)
        return subprocess.run(
            [sys.executable, "-m", "workro.plan_check", *(str(p) for p in paths)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_cli_exits_0_on_clean_specs(self) -> None:
        s1 = self._write_json("s1.json", _spec("t1", ["src/a"]))
        s2 = self._write_json("s2.json", _spec("t2", ["src/ab"]))
        proc = self._run_cli(s1, s2)
        self.assertEqual(proc.returncode, EXIT_OK, proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc, {"conflicts": [], "cycles": [], "ok": True})

    def test_cli_exits_1_on_overlap(self) -> None:
        s1 = self._write_json("s1.json", _spec("t1", ["src/*.py"]))
        s2 = self._write_json("s2.json", _spec("t2", ["src/app.py"]))
        proc = self._run_cli(s1, s2)
        self.assertEqual(proc.returncode, EXIT_CONFLICT, proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertFalse(doc["ok"])
        self.assertEqual(len(doc["conflicts"]), 1)
        self.assertEqual(doc["conflicts"][0]["tasks"], ["t1", "t2"])
        self.assertEqual(doc["cycles"], [])

    def test_cli_exits_1_on_cycle(self) -> None:
        s1 = self._write_json("s1.json", _spec("a", ["src/a.py"], depends_on=["b"]))
        s2 = self._write_json("s2.json", _spec("b", ["src/b.py"], depends_on=["a"]))
        proc = self._run_cli(s1, s2)
        self.assertEqual(proc.returncode, EXIT_CONFLICT, proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertFalse(doc["ok"])
        self.assertEqual(doc["conflicts"], [])
        self.assertEqual(doc["cycles"], [["a", "b", "a"]])

    def test_cli_accepts_json_array_file(self) -> None:
        bundle = self._write_json(
            "wave.json",
            [_spec("t1", ["src/a.py"]), _spec("t2", ["src/b.py"])],
        )
        proc = self._run_cli(bundle)
        self.assertEqual(proc.returncode, EXIT_OK, proc.stderr)
        self.assertTrue(json.loads(proc.stdout)["ok"])

    def test_cli_exits_2_on_missing_or_invalid_json(self) -> None:
        missing = self.root / "does-not-exist.json"
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            self.assertEqual(main([str(missing)]), EXIT_ERROR)
        self.assertIn("plan_check:", err_buf.getvalue())
        bad = self.root / "bad.json"
        bad.write_text("{not-json", encoding="utf-8")
        proc = self._run_cli(bad)
        self.assertEqual(proc.returncode, EXIT_ERROR)
        self.assertIn("plan_check:", proc.stderr)


if __name__ == "__main__":
    unittest.main()
