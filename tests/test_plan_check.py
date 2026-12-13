"""Tests for parallel-safety checker (workro.plan_check)."""

from __future__ import annotations

import contextlib
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread
import unittest
from unittest.mock import patch

from workro.plan_check import (
    EXIT_CONFLICT,
    EXIT_ERROR,
    EXIT_OK,
    check_parallel,
    drive_dependency_batch,
    find_cycles,
    group_waves,
    literal_prefix,
    main,
    paths_conflict,
    prepare_dependency_batch,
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

    def test_default_single_wave_rejects_overlap_despite_depends_on(self) -> None:
        for dep_kwargs in ({"depends_on": ["w1"]}, {"hard_deps": ["w1"]}):
            with self.subTest(dep_kwargs=dep_kwargs):
                specs = [
                    _spec("w1", ["src/workro/cli.py"]),
                    _spec("w2", ["src/workro/cli.py"], **dep_kwargs),
                ]
                conflicts = check_parallel(specs)
                self.assertEqual(
                    conflicts,
                    [
                        {
                            "kind": "file_overlap",
                            "tasks": ["w1", "w2"],
                            "paths": ["src/workro/cli.py", "src/workro/cli.py"],
                        }
                    ],
                )

    def test_plan_mode_groups_waves_allows_cross_wave_and_rejects_intra_wave(self) -> None:
        clean_plan = [
            _spec("w1-a", ["src/workro/cli.py"]),
            _spec("w1-b", ["docs/note.md"]),
            _spec("w2-cli", ["src/workro/cli.py"], depends_on=["w1-a"]),
            _spec("w3-final", ["src/workro/cli.py"], hard_deps=["w2-cli"]),
        ]
        self.assertEqual(group_waves(clean_plan), [["w1-a", "w1-b"], ["w2-cli"], ["w3-final"]])
        self.assertEqual(check_parallel(clean_plan, plan=True), [])
        # Same specs in default single-wave mode must report the shared-file overlaps.
        self.assertGreaterEqual(len(check_parallel(clean_plan)), 3)

        intra_wave_conflict = [
            _spec("w1", ["src/base.py"]),
            _spec("w2-a", ["src/workro/cli.py"], depends_on=["w1"]),
            _spec("w2-b", ["src/workro/cli.py"], depends_on=["w1"]),
        ]
        self.assertEqual(group_waves(intra_wave_conflict), [["w1"], ["w2-a", "w2-b"]])
        conflicts = check_parallel(intra_wave_conflict, plan=True)
        self.assertEqual(
            conflicts,
            [
                {
                    "kind": "file_overlap",
                    "tasks": ["w2-a", "w2-b"],
                    "paths": ["src/workro/cli.py", "src/workro/cli.py"],
                    "wave": 1,
                }
            ],
        )

    def test_cycle_detection_two_and_three_nodes_and_self_loop(self) -> None:
        two_cycle = [
            _spec("a", ["src/a.py"], depends_on=["b"]),
            _spec("b", ["src/b.py"], depends_on=["a"]),
        ]
        self.assertEqual(find_cycles(two_cycle), [["a", "b", "a"]])
        self.assertEqual(check_parallel(two_cycle), [{"kind": "dependency_cycle", "cycle": ["a", "b", "a"]}])
        self.assertEqual(
            check_parallel(two_cycle, plan=True),
            [{"kind": "dependency_cycle", "cycle": ["a", "b", "a"]}],
        )
        with self.assertRaises(ValueError):
            group_waves(two_cycle)

        three_cycle = [
            _spec("n1", ["src/1.py"], hard_deps=["n2"]),
            _spec("n2", ["src/2.py"], hard_deps=["n3"]),
            _spec("n3", ["src/3.py"], hard_deps=["n1"]),
        ]
        self.assertEqual(find_cycles(three_cycle), [["n1", "n2", "n3", "n1"]])

        self_loop = [_spec("solo", ["src/s.py"], depends_on=["solo"])]
        self.assertEqual(find_cycles(self_loop), [["solo", "solo"]])

        disjoint_cycles = [
            _spec("a", ["src/a.py"], depends_on=["b"]),
            _spec("b", ["src/b.py"], depends_on=["a"]),
            _spec("c", ["src/c.py"], depends_on=["d"]),
            _spec("d", ["src/d.py"], depends_on=["c"]),
        ]
        self.assertEqual(find_cycles(disjoint_cycles), [["a", "b", "a"], ["c", "d", "c"]])

    def test_acyclic_diamond_and_external_dep_have_no_cycle(self) -> None:
        diamond = [
            _spec("a", ["src/a.py"], depends_on=["external-w0"]),
            _spec("b", ["src/b.py"], depends_on=["a"]),
            _spec("c", ["src/c.py"], depends_on=["a"]),
            _spec("d", ["src/d.py"], depends_on=["b", "c"]),
        ]
        self.assertEqual(find_cycles(diamond), [])
        self.assertEqual(group_waves(diamond), [["a"], ["b", "c"], ["d"]])
        self.assertEqual(check_parallel(diamond), [])
        self.assertEqual(check_parallel(diamond, plan=True), [])

    def test_cycle_with_overlapping_files_reports_both(self) -> None:
        specs = [
            _spec("a", ["src/shared.py"], depends_on=["b"]),
            _spec("b", ["src/shared.py"], depends_on=["a"]),
        ]
        for plan_flag in (False, True):
            with self.subTest(plan=plan_flag):
                conflicts = check_parallel(specs, plan=plan_flag)
                kinds = [c["kind"] for c in conflicts]
                self.assertIn("file_overlap", kinds)
                self.assertIn("dependency_cycle", kinds)

    def test_strict_validation_rejects_empty_null_and_wrong_types(self) -> None:
        bad_cases = [
            ("non_dict_spec", ["not-a-dict"]),
            ("empty_object", [{}]),
            ("missing_allowed_files", [{"id": "t1", "title": "no files"}]),
            ("allowed_files_null", [{"id": "t1", "allowed_files": None}]),
            ("allowed_files_empty_list", [{"id": "t1", "allowed_files": []}]),
            ("allowed_files_blank_entry", [{"id": "t1", "allowed_files": ["  "]}]),
            ("allowed_files_string", [{"id": "t1", "allowed_files": "src/a.py"}]),
            ("allowed_files_int_item", [{"id": "t1", "allowed_files": [123]}]),
            ("depends_on_null", [{"id": "t1", "allowed_files": ["src/a.py"], "depends_on": None}]),
            ("depends_on_string", [{"id": "t1", "allowed_files": ["src/a.py"], "depends_on": "other"}]),
            ("depends_on_blank_item", [{"id": "t1", "allowed_files": ["src/a.py"], "depends_on": [""]}]),
            ("hard_deps_int", [{"id": "t1", "allowed_files": ["src/a.py"], "hard_deps": 1}]),
            ("verify_null", [{"id": "t1", "allowed_files": ["src/a.py"], "verify": None}]),
            ("verify_string", [{"id": "t1", "allowed_files": ["src/a.py"], "verify": "pytest"}]),
            ("verify_blank_item", [{"id": "t1", "allowed_files": ["src/a.py"], "verify": [""]}]),
            ("data_level_null", [{"id": "t1", "allowed_files": ["src/a.py"], "data_level": None}]),
            ("data_level_invalid", [{"id": "t1", "allowed_files": ["src/a.py"], "data_level": "cloud"}]),
            ("data_level_upper", [{"id": "t1", "allowed_files": ["src/a.py"], "data_level": "NORMAL"}]),
            ("id_int", [{"id": 123, "allowed_files": ["src/a.py"]}]),
            ("id_empty", [{"id": "", "allowed_files": ["src/a.py"]}]),
            ("title_null", [{"id": "t1", "title": None, "allowed_files": ["src/a.py"]}]),
            ("task_file_list", [{"id": "t1", "task_file": ["a.md"], "allowed_files": ["src/a.py"]}]),
            (
                "conflicting_allowed_and_owned",
                [{"id": "t1", "allowed_files": ["src/a.py"], "owned_files": ["src/b.py"]}],
            ),
        ]
        for label, bad_specs in bad_cases:
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    check_parallel(bad_specs)  # type: ignore[arg-type]

    def test_duplicate_task_ids_rejected(self) -> None:
        dup_explicit = [
            _spec("dup", ["src/shared.py"]),
            _spec("dup", ["src/other.py"]),
            _spec("downstream", ["src/shared.py"], depends_on=["dup"]),
        ]
        with self.assertRaisesRegex(ValueError, "duplicate task id"):
            check_parallel(dup_explicit)
        with self.assertRaisesRegex(ValueError, "duplicate task id"):
            check_parallel(dup_explicit, plan=True)

        dup_fallback_title = [
            {"title": "same title", "allowed_files": ["src/a.py"]},
            {"title": "same title", "allowed_files": ["src/b.py"]},
        ]
        with self.assertRaisesRegex(ValueError, "duplicate task id"):
            check_parallel(dup_fallback_title)

        dup_id_vs_title = [
            {"id": "shared-name", "allowed_files": ["src/a.py"]},
            {"title": "shared-name", "allowed_files": ["src/b.py"]},
        ]
        with self.assertRaisesRegex(ValueError, "duplicate task id"):
            check_parallel(dup_id_vs_title)

    def test_deep_1100_node_acyclic_chain_and_cycle_no_recursion_error(self) -> None:
        depth = 1100
        chain = [
            _spec(
                f"n{i:04d}",
                [f"src/mod_{i:04d}.py"],
                depends_on=[f"n{i - 1:04d}"] if i > 0 else [],
            )
            for i in range(depth)
        ]
        self.assertEqual(find_cycles(chain), [])
        waves = group_waves(chain)
        self.assertEqual(len(waves), depth)
        self.assertEqual(waves[0], ["n0000"])
        self.assertEqual(waves[-1], [f"n{depth - 1:04d}"])
        self.assertEqual(check_parallel(chain, plan=True), [])
        self.assertEqual(check_parallel(chain), [])

        # Close the 1100-node chain into a cycle and verify iterative detection catches it.
        cyclic = list(chain)
        cyclic[0] = _spec("n0000", ["src/mod_0000.py"], depends_on=[f"n{depth - 1:04d}"])
        cycles = find_cycles(cyclic)
        self.assertEqual(len(cycles), 1)
        self.assertEqual(len(cycles[0]), depth + 1)
        self.assertEqual(cycles[0][0], "n0000")
        self.assertEqual(cycles[0][-1], "n0000")

    def test_deps_alias_not_interpreted_as_dependency(self) -> None:
        # 'deps' is not a supported alias: it neither creates a cycle nor splits waves.
        specs = [
            {"id": "a", "allowed_files": ["src/shared.py"], "deps": ["b"]},
            {"id": "b", "allowed_files": ["src/shared.py"], "deps": ["a"]},
        ]
        self.assertEqual(find_cycles(specs), [])
        self.assertEqual(group_waves(specs), [["a", "b"]])
        conflicts = check_parallel(specs, plan=True)
        self.assertEqual([c["kind"] for c in conflicts], ["file_overlap"])


class PlanCheckCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-plan-check-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _write_json(self, name: str, payload: object) -> Path:
        path = self.root / name
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return path

    def _run_cli(self, *args: object) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing}" if existing else str(SRC_DIR)
        return subprocess.run(
            [sys.executable, "-m", "workro.plan_check", *(str(a) for a in args)],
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

    def test_cli_default_single_wave_exits_1_despite_depends_on(self) -> None:
        s1 = self._write_json("w1.json", _spec("w1", ["src/workro/cli.py"]))
        s2 = self._write_json("w2.json", _spec("w2", ["src/workro/cli.py"], depends_on=["w1"]))
        proc = self._run_cli(s1, s2)
        self.assertEqual(proc.returncode, EXIT_CONFLICT, proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertFalse(doc["ok"])
        self.assertEqual(len(doc["conflicts"]), 1)
        self.assertEqual(doc["conflicts"][0]["tasks"], ["w1", "w2"])

    def test_cli_plan_mode_exits_0_cross_wave_and_1_intra_wave(self) -> None:
        s1 = self._write_json("w1.json", _spec("w1", ["src/workro/cli.py"]))
        s2 = self._write_json("w2.json", _spec("w2", ["src/workro/cli.py"], depends_on=["w1"]))
        proc_ok = self._run_cli("--plan", s1, s2)
        self.assertEqual(proc_ok.returncode, EXIT_OK, proc_ok.stderr)
        doc_ok = json.loads(proc_ok.stdout)
        self.assertEqual(
            doc_ok,
            {"conflicts": [], "cycles": [], "ok": True, "waves": [["w1"], ["w2"]]},
        )

        s3 = self._write_json("w2b.json", _spec("w2b", ["src/workro/cli.py"], depends_on=["w1"]))
        proc_bad = self._run_cli("--plan", s1, s2, s3)
        self.assertEqual(proc_bad.returncode, EXIT_CONFLICT, proc_bad.stderr)
        doc_bad = json.loads(proc_bad.stdout)
        self.assertFalse(doc_bad["ok"])
        self.assertEqual(doc_bad["waves"], [["w1"], ["w2", "w2b"]])
        self.assertEqual(len(doc_bad["conflicts"]), 1)
        self.assertEqual(doc_bad["conflicts"][0]["tasks"], ["w2", "w2b"])
        self.assertEqual(doc_bad["conflicts"][0]["wave"], 1)

    def test_cli_accepts_json_array_file(self) -> None:
        bundle = self._write_json(
            "wave.json",
            [_spec("t1", ["src/a.py"]), _spec("t2", ["src/b.py"])],
        )
        proc = self._run_cli(bundle)
        self.assertEqual(proc.returncode, EXIT_OK, proc.stderr)
        self.assertTrue(json.loads(proc.stdout)["ok"])

    def test_cli_strict_validation_exits_2_with_json_diagnostic(self) -> None:
        invalid_payloads = [
            ("empty_obj.json", {}),
            ("null_allowed.json", {"id": "t1", "allowed_files": None}),
            ("empty_allowed.json", {"id": "t1", "allowed_files": []}),
            ("str_allowed.json", {"id": "t1", "allowed_files": "src/a.py"}),
            ("bad_verify.json", {"id": "t1", "allowed_files": ["src/a.py"], "verify": "pytest"}),
            ("bad_data_level.json", {"id": "t1", "allowed_files": ["src/a.py"], "data_level": "cloud"}),
            ("null_depends.json", {"id": "t1", "allowed_files": ["src/a.py"], "depends_on": None}),
            ("empty_array.json", []),
        ]
        for filename, payload in invalid_payloads:
            with self.subTest(file=filename):
                path = self._write_json(filename, payload)
                proc = self._run_cli(path)
                self.assertEqual(proc.returncode, EXIT_ERROR, f"stdout={proc.stdout} stderr={proc.stderr}")
                diag = json.loads(proc.stdout)
                self.assertFalse(diag["ok"])
                self.assertIsInstance(diag.get("error"), str)
                self.assertTrue(diag["error"].strip())

        dup_key = self.root / "dup_key.json"
        dup_key.write_text('{"id": "t1", "allowed_files": ["a.py"], "allowed_files": ["b.py"]}\n', encoding="utf-8")
        proc_dup = self._run_cli(dup_key)
        self.assertEqual(proc_dup.returncode, EXIT_ERROR)
        diag_dup = json.loads(proc_dup.stdout)
        self.assertFalse(diag_dup["ok"])
        self.assertIn("duplicate JSON key", diag_dup["error"])

    def test_cli_duplicate_task_ids_exits_2_with_json_diagnostic(self) -> None:
        s1 = self._write_json("d1.json", _spec("dup", ["src/a.py"]))
        s2 = self._write_json("d2.json", _spec("dup", ["src/b.py"]))
        for extra in ((), ("--plan",)):
            with self.subTest(extra=extra):
                proc = self._run_cli(*extra, s1, s2)
                self.assertEqual(proc.returncode, EXIT_ERROR, f"stdout={proc.stdout} stderr={proc.stderr}")
                diag = json.loads(proc.stdout)
                self.assertFalse(diag["ok"])
                self.assertIn("duplicate task id", diag["error"])

    def test_cli_deep_1100_node_chain_plan_and_cycle(self) -> None:
        depth = 1100
        chain = [
            _spec(
                f"n{i:04d}",
                ["src/shared.py"],
                depends_on=[f"n{i - 1:04d}"] if i > 0 else [],
            )
            for i in range(depth)
        ]
        chain_file = self._write_json("chain1100.json", chain)
        proc = self._run_cli("--plan", chain_file)
        self.assertEqual(proc.returncode, EXIT_OK, proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertTrue(doc["ok"])
        self.assertEqual(len(doc["waves"]), depth)

        chain[0] = _spec("n0000", ["src/shared.py"], depends_on=[f"n{depth - 1:04d}"])
        cyc_file = self._write_json("cycle1100.json", chain)
        proc_cyc = self._run_cli("--plan", cyc_file)
        self.assertEqual(proc_cyc.returncode, EXIT_CONFLICT, proc_cyc.stderr)
        doc_cyc = json.loads(proc_cyc.stdout)
        self.assertFalse(doc_cyc["ok"])
        self.assertEqual(len(doc_cyc["cycles"]), 1)

    def test_cli_exits_2_on_missing_or_invalid_json_with_json_diagnostic(self) -> None:
        missing = self.root / "does-not-exist.json"
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            self.assertEqual(main([str(missing)]), EXIT_ERROR)
        diag_missing = json.loads(out_buf.getvalue())
        self.assertFalse(diag_missing["ok"])
        self.assertTrue(diag_missing["error"])
        self.assertIn("plan_check:", err_buf.getvalue())

        bad = self.root / "bad.json"
        bad.write_text("{not-json", encoding="utf-8")
        proc = self._run_cli(bad)
        self.assertEqual(proc.returncode, EXIT_ERROR)
        diag_bad = json.loads(proc.stdout)
        self.assertFalse(diag_bad["ok"])
        self.assertTrue(diag_bad["error"])
        self.assertIn("plan_check:", proc.stderr)

        proc_flag = self._run_cli("--unknown-flag", bad)
        self.assertEqual(proc_flag.returncode, EXIT_ERROR)
        diag_flag = json.loads(proc_flag.stdout)
        self.assertFalse(diag_flag["ok"])
        self.assertIn("unrecognized", diag_flag["error"])


class _BatchHistory:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def append_many(self, rows: list[dict]) -> None:
        self.rows.extend(rows)

    def append(self, row: dict) -> None:
        self.rows.append(row)


class DependencyBatchSafetyTests(unittest.TestCase):
    def _temp_root(self) -> Path:
        root = Path(os.path.realpath(tempfile.mkdtemp(prefix="plan-batch-")))
        self.addCleanup(shutil.rmtree, root, True)
        return root

    def _git(self, repo: Path, *args: str) -> None:
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=workro-test", "-c", "user.email=workro-test.invalid", *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def _init_repo(self, files: dict[str, str]) -> Path:
        root = self._temp_root()
        self._git(root, "init", "-q", "-b", "main")
        for rel, text in files.items():
            path = root.joinpath(*rel.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self._git(root, "add", ".")
        self._git(root, "commit", "-qm", "init")
        return root

    def _write_spec(
        self,
        directory: Path,
        name: str,
        allowed: list[str],
        *,
        depends_on: list[str] | None = None,
        verify: list[str] | None = None,
        include_verify: bool = True,
        **extra: object,
    ) -> Path:
        doc: dict[str, object] = {
            "id": name,
            "task_file": f"{name}.md",
            "title": name,
            "allowed_files": list(allowed),
            "depends_on": [] if depends_on is None else list(depends_on),
        }
        if include_verify:
            doc["verify"] = ["python3 -m unittest"] if verify is None else list(verify)
        doc.update(extra)
        path = directory / f"{name}.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return path

    def _reject(self, paths: list[Path], repo: str) -> str:
        calls: list[str] = []

        def validate(_specs: object, repo_arg: str) -> None:
            calls.append(repo_arg)

        with self.assertRaises(ValueError) as caught:
            prepare_dependency_batch([str(path) for path in paths], repo, validate, lambda _value: (None,))
        self.assertEqual(calls, [])
        return str(caught.exception)

    def test_incomparable_slow_root_overlaps_fast_roots_child(self) -> None:
        root = self._temp_root()
        slow = self._write_spec(root, "slow", ["src/slow.py"], include_verify=False)
        fast = self._write_spec(root, "fast", ["src/fast.py"], include_verify=False)
        child = self._write_spec(root, "child", ["src/slow.py"], depends_on=["fast"], include_verify=False)
        message = self._reject([slow, fast, child], "org/example")
        self.assertIn("src/slow.py", message)
        self.assertIn("'slow'", message)
        self.assertIn("'child'", message)
        self.assertIn("overlapping owned_files", message)

    def test_companion_tests_count_toward_incomparable_overlap(self) -> None:
        repo = self._init_repo({
            "src/workro/slow.py": "def slow():\n    return 1\n",
            "src/workro/fast.py": "def fast():\n    return 2\n",
            "src/workro/child.py": "def child():\n    return 3\n",
            "tests/test_pair.py": "import workro.slow\nimport workro.child\n",
        })
        slow_allowed = ["src/workro/slow.py"]
        child_allowed = ["src/workro/child.py"]
        slow = self._write_spec(repo, "slow", slow_allowed)
        fast = self._write_spec(repo, "fast", ["src/workro/fast.py"])
        child = self._write_spec(repo, "child", child_allowed, depends_on=["fast"])
        message = self._reject([slow, fast, child], str(repo))
        self.assertNotIn("tests/test_pair.py", slow_allowed)
        self.assertNotIn("tests/test_pair.py", child_allowed)
        self.assertIn("tests/test_pair.py", message)
        self.assertIn("overlapping owned_files", message)
        self.assertIn("'slow'", message)
        self.assertIn("'child'", message)

    def test_generated_files_count_toward_incomparable_overlap(self) -> None:
        root = self._temp_root()
        slow = self._write_spec(
            root, "slow", ["docs/slow.md"], include_verify=False, generated_files=["build/out.txt"],
        )
        fast = self._write_spec(root, "fast", ["docs/fast.md"], include_verify=False)
        child = self._write_spec(
            root, "child", ["docs/child.md"], depends_on=["fast"], include_verify=False,
            generated_files=["build/out.txt"],
        )
        message = self._reject([slow, fast, child], "org/example")
        self.assertIn("build/out.txt", message)
        self.assertIn("overlapping owned_files", message)
        self.assertIn("'slow'", message)
        self.assertIn("'child'", message)

    def test_backfill_starts_ready_children_while_slow_root_runs(self) -> None:
        names = ("slow", "fast", "left", "right")
        started = {name: Event() for name in names}
        release = {name: Event() for name in names}
        order: list[tuple[str, str]] = []
        lock = Lock()

        def worker(entry: tuple) -> bool:
            node = entry[2]["id"]
            with lock:
                order.append(("start", node))
            started[node].set()
            self.assertTrue(release[node].wait(5), node)
            with lock:
                order.append(("finish", node))
            return True

        entries = {name: (index, f"{name}.json", {"id": name}) for index, name in enumerate(names, 1)}
        deps = {"slow": (), "fast": (), "left": ("fast",), "right": ("fast",)}
        holder: dict[str, bool] = {}

        def run() -> None:
            with ThreadPoolExecutor(max_workers=4) as pool:
                holder["ok"] = drive_dependency_batch(pool, worker, entries, deps, 4, _BatchHistory(), "batch")

        thread = Thread(target=run)
        thread.start()
        try:
            self.assertTrue(started["slow"].wait(5))
            self.assertTrue(started["fast"].wait(5))
            release["fast"].set()
            self.assertTrue(started["left"].wait(5))
            self.assertTrue(started["right"].wait(5))
            with lock:
                snapshot = list(order)
            self.assertIn(("start", "slow"), snapshot)
            self.assertIn(("start", "left"), snapshot)
            self.assertIn(("start", "right"), snapshot)
            self.assertNotIn(("finish", "slow"), snapshot)
            self.assertFalse(release["slow"].is_set())
        finally:
            for event in release.values():
                event.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertTrue(holder["ok"])

    def test_checklist_rejects_missing_verify_command(self) -> None:
        repo = self._init_repo({"docs/solo.md": "note\n"})
        cases = (
            ("absent", None, False),
            ("empty", [], True),
            ("blank", ["  "], True),
        )
        for label, verify, include in cases:
            with self.subTest(label=label):
                path = self._write_spec(
                    repo, "solo", ["docs/solo.md"], verify=verify, include_verify=include,
                )
                message = self._reject([path], str(repo))
                self.assertIn("missing verify command", message)
                self.assertIn("solo", message)

    def test_checklist_rejects_empty_allowed_files(self) -> None:
        root = self._temp_root()
        path = self._write_spec(root, "solo", [], include_verify=False)
        message = self._reject([path], "org/example")
        self.assertIn("empty allowed_files", message)
        self.assertIn("solo", message)

    def test_checklist_rejects_allowed_file_outside_repo(self) -> None:
        repo = self._init_repo({"docs/solo.md": "note\n"})
        outside = self._temp_root() / "outside.md"
        outside.write_text("nope\n", encoding="utf-8")
        link = repo / "escape.md"
        link.symlink_to(outside)
        cases = {
            "parent": ["../outside.md"],
            "absolute": [str(outside)],
            "symlink": ["escape.md"],
        }
        for label, allowed in cases.items():
            with self.subTest(label=label):
                path = self._write_spec(repo, "solo", allowed)
                message = self._reject([path], str(repo))
                self.assertIn("outside the repo", message)
                self.assertIn(allowed[0], message)

    def test_symlink_checkout_accepts_files_inside_the_repo(self) -> None:
        repo = self._init_repo({"docs/inside.md": "note\n"})
        link_dir = self._temp_root()
        link = link_dir / "checkout"
        link.symlink_to(repo)
        path = self._write_spec(link, "solo", ["docs/inside.md"])
        calls: list[str] = []

        def validate(_specs: object, repo_arg: str) -> None:
            calls.append(repo_arg)

        result = prepare_dependency_batch([str(path)], str(link), validate, lambda _value: (None,))
        self.assertIsNotNone(result)
        self.assertEqual(calls, [str(link)])

    def test_checklist_rejects_unlisted_companion_test(self) -> None:
        repo = self._init_repo({
            "src/workro/solo.py": "def solo():\n    return 1\n",
            "tests/test_solo.py": "import workro.solo\n",
        })
        path = self._write_spec(repo, "solo", ["src/workro/solo.py"])
        message = self._reject([path], str(repo))
        self.assertIn("companion test", message)
        self.assertIn("not listed", message)
        self.assertIn("tests/test_solo.py", message)
        self.assertNotIn("overlapping owned_files", message)

    def _write_exec(self, config_dir: Path, repo_key: str, checkout: Path) -> None:
        config_dir.mkdir(parents=True, exist_ok=True)
        doc = {"repos": {repo_key: os.path.realpath(checkout)}}
        (config_dir / "local-exec.json").write_text(json.dumps(doc), encoding="utf-8")

    def test_configured_checkout_not_spec_location(self) -> None:
        repo_key = "org-x/repo-y"
        checkout = self._init_repo({
            "src/workro/a.py": "def a():\n    return 1\n",
            "tests/test_a.py": "import workro.a\n",
        })
        decoy = self._init_repo({"README.md": "specs live here\n"})
        config_dir = self._temp_root() / "cfg"
        self._write_exec(config_dir, repo_key, checkout)
        spec = self._write_spec(decoy, "a", ["src/workro/a.py"], include_verify=False)
        other = self._write_spec(decoy, "b", ["docs/b.md"])
        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(config_dir)}):
            with patch.object(sys, "argv", ["pytest", "tests/test_plan_check.py"]):
                message = self._reject([spec, other], repo_key)
        self.assertIn("missing verify command", message)
        self.assertIn("companion test", message)
        self.assertIn("tests/test_a.py", message)
        self.assertIn("a", message)

    def test_config_dir_flag_beats_spec_git_and_env_checkout(self) -> None:
        repo_key = "org-x/repo-y"
        flagged = self._init_repo({
            "src/workro/a.py": "def a():\n    return 1\n",
            "tests/test_a.py": "import workro.a\n",
        })
        env_checkout = self._init_repo({"src/workro/a.py": "def a():\n    return 1\n"})
        flag_cfg = self._temp_root() / "flag-cfg"
        env_cfg = self._temp_root() / "env-cfg"
        self._write_exec(flag_cfg, repo_key, flagged)
        self._write_exec(env_cfg, repo_key, env_checkout)
        spec_dir = self._temp_root()
        spec = self._write_spec(spec_dir, "a", ["src/workro/a.py"])
        other = self._write_spec(spec_dir, "b", ["docs/b.md"])
        argv = [
            "workro-run", "--repo", repo_key, "--config-dir", str(flag_cfg),
            "--data-level", "normal", "--task-spec", str(spec), "--task-spec", str(other),
        ]
        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(env_cfg)}):
            with patch.object(sys, "argv", argv):
                message = self._reject([spec, other], repo_key)
        self.assertIn("tests/test_a.py", message)
        self.assertIn("companion test", message)
        self.assertNotIn("missing verify command", message)

    def test_object_generated_artifact_overlaps_incomparable_owner(self) -> None:
        cases = (
            ("object", [{"kind": "generated_artifact", "name": "build/out.txt"}]),
            ("dotted", [{"kind": "generated_artifact", "name": "./build/out.txt"}]),
            ("string", ["generated_artifact:build/out.txt"]),
            ("blank-kind", [{"kind": "", "type": "generated_artifact", "target": "build/out.txt"}]),
        )
        for label, shared in cases:
            with self.subTest(label=label):
                root = self._temp_root()
                slow = self._write_spec(root, "slow", ["build/out.txt"], include_verify=False)
                fast = self._write_spec(root, "fast", ["docs/fast.md"], include_verify=False)
                child = self._write_spec(
                    root, "child", ["docs/child.md"], depends_on=["fast"], include_verify=False,
                    shared_resources=shared,
                )
                message = self._reject([slow, fast, child], "org/example")
                self.assertIn("build/out.txt", message)
                self.assertIn("overlapping owned_files", message)
                self.assertIn("'slow'", message)
                self.assertIn("'child'", message)

    def test_last_config_dir_is_the_checkout_workro_run_uses(self) -> None:
        repo_key = "org-x/repo-y"
        quiet = self._init_repo({"src/workro/a.py": "def a():\n    return 1\n"})
        companion = self._init_repo({
            "src/workro/a.py": "def a():\n    return 1\n",
            "tests/test_a.py": "import workro.a\n",
        })
        first_cfg = self._temp_root() / "first-cfg"
        last_cfg = self._temp_root() / "last-cfg"
        self._write_exec(first_cfg, repo_key, quiet)
        self._write_exec(last_cfg, repo_key, companion)
        spec_dir = self._temp_root()
        spec = self._write_spec(spec_dir, "a", ["src/workro/a.py"])
        other = self._write_spec(spec_dir, "b", ["docs/b.md"])
        argv = [
            "workro-run", "--repo", repo_key,
            "--config-dir", str(first_cfg),
            "--data-level", "normal",
            "--config-dir=" + str(last_cfg),
            "--task-spec", str(spec), "--task-spec", str(other),
        ]
        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(first_cfg)}):
            with patch.object(sys, "argv", argv):
                message = self._reject([spec, other], repo_key)
        self.assertIn("tests/test_a.py", message)
        self.assertIn("companion test", message)
        self.assertIn("a", message)

    def test_earlier_config_dir_companion_does_not_reject_the_selected_checkout(self) -> None:
        repo_key = "org-x/repo-y"
        companion = self._init_repo({
            "src/workro/a.py": "def a():\n    return 1\n",
            "tests/test_a.py": "import workro.a\n",
        })
        quiet = self._init_repo({"src/workro/a.py": "def a():\n    return 1\n"})
        first_cfg = self._temp_root() / "first-cfg"
        last_cfg = self._temp_root() / "last-cfg"
        self._write_exec(first_cfg, repo_key, companion)
        self._write_exec(last_cfg, repo_key, quiet)
        spec_dir = self._temp_root()
        spec = self._write_spec(spec_dir, "a", ["src/workro/a.py"])
        other = self._write_spec(spec_dir, "b", ["docs/b.md"])
        argv = [
            "workro-run", "--repo", repo_key,
            "--config-dir", str(first_cfg),
            "--config-dir", str(last_cfg),
        ]
        calls: list[str] = []

        def validate(_specs: object, repo_arg: str) -> None:
            calls.append(repo_arg)

        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(first_cfg)}):
            with patch.object(sys, "argv", argv):
                result = prepare_dependency_batch(
                    [str(spec), str(other)], repo_key, validate, lambda _value: (None,),
                )
        self.assertIsNotNone(result)
        self.assertEqual(calls, [repo_key])

    def test_cwd_path_matching_repo_key_does_not_override_configured_checkout(self) -> None:
        repo_key = "org-x/repo-y"
        checkout = self._init_repo({
            "src/workro/a.py": "def a():\n    return 1\n",
            "tests/test_a.py": "import workro.a\n",
        })
        base = self._temp_root()
        decoy = base / "org-x" / "repo-y"
        decoy.mkdir(parents=True)
        self._git(decoy, "init", "-q", "-b", "main")
        (decoy / "README.md").write_text("decoy\n", encoding="utf-8")
        self._git(decoy, "add", ".")
        self._git(decoy, "commit", "-qm", "init")
        config_dir = base / "cfg"
        self._write_exec(config_dir, repo_key, checkout)
        spec_dir = base / "specs"
        spec_dir.mkdir()
        spec = self._write_spec(spec_dir, "a", ["src/workro/a.py"])
        other = self._write_spec(spec_dir, "b", ["docs/b.md"])
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(base)
        self.assertTrue(os.path.isdir(repo_key))
        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(config_dir)}):
            with patch.object(sys, "argv", ["pytest", "tests/test_plan_check.py"]):
                message = self._reject([spec, other], repo_key)
        self.assertIn("tests/test_a.py", message)
        self.assertIn("companion test", message)
        self.assertIn("a", message)


if __name__ == "__main__":
    unittest.main()
