"""Tests for parallel-safety checker (workro.plan_check)."""

from __future__ import annotations

import contextlib
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

from workro import plan_check
from workro.dispatch import validate_batch_specs
from workro.ledger import Ledger
from workro.plan_check import (
    EXIT_CONFLICT,
    EXIT_ERROR,
    EXIT_OK,
    check_parallel,
    dependency_graph,
    drive_dependency_batch,
    find_cycles,
    group_waves,
    literal_prefix,
    main,
    paths_conflict,
    prepare_dependency_batch,
)
from workro.route import parse_run_placement_constraint
from workro.scheduler_graph import GraphError

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"


def _edge(producer: str, kind: str, ref: str) -> dict:
    return {"id": producer, "evidence": {"kind": kind, "ref": ref}}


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
    doc["owned_interfaces"] = [f"api.{spec_id}"]
    doc["imports"] = []
    for key, producers in (("depends_on", depends_on), ("hard_deps", hard_deps)):
        if producers is not None:
            doc[key] = [_edge(producer, "interface", f"api.{producer}") for producer in producers]
            doc["imports"].extend(f"api.{producer}" for producer in producers)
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

    def test_acyclic_diamond_has_no_cycle(self) -> None:
        diamond = [
            _spec("a", ["src/a.py"]),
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


class DependencyBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="workro-dependency-batch-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(os.path.realpath(temporary.name))
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.validate_wave = Mock(wraps=validate_batch_specs)

    def prepare(self, *specs: dict, **options):
        paths = []
        for index, spec in enumerate(specs):
            path = self.root / f"spec-{index}.json"
            path.write_text(json.dumps(spec), encoding="utf-8")
            paths.append(str(path))
        return prepare_dependency_batch(
            paths, "example/fixture", self.validate_wave, parse_run_placement_constraint, **options,
        )

    def write_companion(self, source: str) -> str:
        test = self.checkout / "tests" / "test_fixture.py"
        test.parent.mkdir(exist_ok=True)
        test.write_text(source, encoding="utf-8")
        return test.relative_to(self.checkout).as_posix()

    def test_incomparable_root_and_child_cannot_overlap(self) -> None:
        slow = _spec("slow-root", ["src/shared.py"])
        fast = _spec("fast-root", ["src/fast.py"])
        child = _spec("fast-child", ["src/shared.py"], depends_on=["fast-root"])

        with self.assertRaisesRegex(ValueError, "file_overlap.*slow-root.*fast-child.*src/shared.py"):
            self.prepare(slow, fast, child)
        self.validate_wave.assert_not_called()

        child = _spec("fast-child", ["src/shared.py"], depends_on=["fast-root", "slow-root"])
        with self.assertRaises(GraphError) as error:
            self.prepare(slow, fast, child)
        self.assertEqual(error.exception.code, "unmergeable_dependency_base")
        self.validate_wave.assert_not_called()

        fast["shared_resources"] = ["deploy:fixture"]
        child = _spec("fast-child", ["src/shared.py"], depends_on=["slow-root"])
        child["shared_resources"] = ["deploy:fixture"]
        child["depends_on"].append(_edge("fast-root", "resource", "deploy:fixture"))
        self.assertIsNotNone(self.prepare(slow, fast, child))

    def assert_rejected(self, reason: str, *specs: dict) -> None:
        for check in (dependency_graph, check_parallel):
            with self.subTest(check=check.__name__):
                with self.assertRaises(GraphError) as error:
                    check(specs)
                self.assertEqual(error.exception.code, reason)
        with self.assertRaises(GraphError) as error:
            self.prepare(*specs)
        self.assertEqual(error.exception.code, reason)
        self.validate_wave.assert_not_called()

    def test_duplicate_evidence_key_cannot_fall_back_to_flat_batch(self) -> None:
        path = self.root / "duplicate.json"
        path.write_text('{"depends_on":[{"id":"root","evidence":null,"evidence":{}}]}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate JSON key.*evidence"):
            prepare_dependency_batch([str(path)], "example/fixture", self.validate_wave, parse_run_placement_constraint)
        self.validate_wave.assert_not_called()

    def test_missing_dependency_evidence(self) -> None:
        producer = _spec("root", ["src/root.py"])
        child = _spec("child", ["src/child.py"], depends_on=["root"])
        for item in ("root", {"id": "root"}, {"id": "root", "evidence": {}}):
            with self.subTest(item=item):
                self.assert_rejected("missing_dependency_evidence", producer, {**child, "depends_on": [item]})

    def test_unknown_evidence_kind(self) -> None:
        producer = _spec("root", ["src/root.py"])
        child = _spec("child", ["src/child.py"], depends_on=["root"])
        child["depends_on"].append(_edge("root", "wave", "api.root"))
        self.assert_rejected("unknown_evidence_kind", producer, child)

    def test_invalid_evidence_ref(self) -> None:
        producer = _spec("root", ["src/root.py"])
        child = _spec("child", ["src/child.py"], depends_on=["root"])
        for ref in (None, 5, "  "):
            with self.subTest(ref=ref):
                child["depends_on"][0]["evidence"]["ref"] = ref
                self.assert_rejected("invalid_evidence_ref", producer, child)

    def test_missing_producer(self) -> None:
        self.assert_rejected("missing_dependency", _spec("child", ["child.py"], depends_on=["external"]))

    def test_decorative_file_and_interface_edges(self) -> None:
        producer = _spec("root", ["src/*.py"])
        child = _spec("child", ["tests/child.py"])
        for kind, ref in (("interface", "api.root"), ("file", "src/root.py")):
            with self.subTest(kind=kind):
                child["depends_on"] = [_edge("root", kind, ref)]
                self.assert_rejected("decorative_dependency", producer, child)
                wrong = "src/root.json" if kind == "file" else "api.other"
                self.assert_rejected("decorative_dependency", producer, {
                    **child, "reads": [wrong], "depends_on": [_edge("root", kind, wrong)],
                })

    def test_resource_must_name_the_conflict(self) -> None:
        producer = _spec("root", ["src/root.py"])
        child = _spec("child", ["src/child.py"])
        producer["shared_resources"] = ["deploy:fixture", "lockfile:one.lock"]
        child["shared_resources"] = ["deploy:fixture", "lockfile:two.lock"]
        child["depends_on"] = [_edge("root", "resource", "lockfile:one.lock")]
        self.assert_rejected("decorative_dependency", producer, child)
        child["shared_resources"] = []
        self.assert_rejected("decorative_dependency", producer, child)

    def test_evidenced_cycle_rejected_before_launch(self) -> None:
        specs = [_spec("a", ["a.py"], depends_on=["b"]), _spec("b", ["b.py"], depends_on=["a"])]
        with self.assertRaises(GraphError) as error:
            self.prepare(*specs)
        self.assertEqual(error.exception.code, "dependency_cycle")
        self.validate_wave.assert_not_called()

    def test_valid_mixed_evidence_dag(self) -> None:
        producer = _spec("root", ["src/*.py"])
        reader = _spec("reader", ["tests/reader.py"])
        reader["reads"] = ["src/root.py"]
        reader["depends_on"] = [_edge("root", "file", "src/root.py")]
        child = _spec("child", ["docs/child.md"], depends_on=["root"])
        reader["shared_resources"] = {"deploy_targets": ["fixture"]}
        child["shared_resources"] = ["deploy:fixture"]
        child["depends_on"].append(_edge("reader", "resource", "deploy_target:fixture"))
        specs = [child, reader, producer]
        _, deps = self.prepare(*specs)
        self.assertEqual(deps, {"child": ("root", "reader"), "reader": ("root",), "root": ()})
        self.assertEqual(check_parallel(specs, plan=True), [])

    def test_plan_checks_incomparable_pairs_across_display_waves(self) -> None:
        slow = _spec("slow", ["shared.py"])
        fast = _spec("fast", ["fast.py"])
        child = _spec("child", ["shared.py"], depends_on=["fast"])
        slow["shared_resources"] = child["shared_resources"] = ["deploy:fixture"]
        issues = check_parallel([slow, fast, child], plan=True)
        self.assertEqual([issue["kind"] for issue in issues], ["file_overlap", "overlapping_shared_resources"])
        self.assertTrue(all(issue["tasks"] == ["slow", "child"] for issue in issues))

    def test_generated_artifact_forms_overlap_allowed_files_across_waves(self) -> None:
        for declaration in (
            ["generated_artifact:build/output.json"],
            [{"kind": "generated_artifact", "name": "build/output.json"}],
            [{"type": "generated_artifact", "target": "build/output.json"}],
            [{"kind": "", "type": "generated_artifact", "id": "build/output.json"}],
            {"generated_artifacts": ["build/output.json"]},
        ):
            with self.subTest(declaration=declaration):
                writer = _spec("writer", ["src/writer.py"], depends_on=[])
                writer["shared_resources"] = declaration
                root = _spec("root", ["src/root.py"])
                child = _spec("child", ["build/*.json"], depends_on=["root"])
                with self.assertRaisesRegex(ValueError, "file_overlap.*writer.*child.*build/output.json"):
                    self.prepare(writer, root, child)
                self.validate_wave.assert_not_called()

    def test_companion_test_overlaps_an_incomparable_task_with_explicit_checkout(self) -> None:
        companion = self.write_companion("from example import primary\nimport example.secondary\n")
        first = _spec("first", ["src/example/primary.py"], depends_on=[])
        second = _spec("second", ["src/example/secondary.py"])

        self.assertIsNotNone(self.prepare(first, second))
        self.validate_wave.reset_mock()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertIsNotNone(self.prepare(first, second, checkout=self.checkout))
        self.validate_wave.assert_called_once()
        self.assertIn(f"companion-test first: {companion}", err.getvalue())

    def test_only_listed_tests_count_for_overlap_with_checkout(self) -> None:
        shared = self.write_companion("import example.primary\n")
        first = _spec("first", ["src/example/primary.py", shared], depends_on=[])
        second = _spec("second", ["src/example/secondary.py", shared])
        root = _spec("root", ["src/example/root.py"])
        behind = [_spec(s["id"], s["allowed_files"], depends_on=["root"]) for s in (first, second)]
        for specs in ((first, second), (root, *behind)):
            with self.subTest(specs=len(specs)):
                with self.assertRaisesRegex(ValueError, f"file_overlap.*first.*second.*{shared}"):
                    self.prepare(*specs, checkout=self.checkout)
                self.validate_wave.assert_not_called()

        ordered = _spec("second", second["allowed_files"], depends_on=["first"])
        self.assertEqual(self.prepare(first, ordered, checkout=self.checkout)[1], {"first": (), "second": ("first",)})

        # The first task only reaches the test through an import; the second one lists it.
        self.validate_wave.reset_mock()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertIsNotNone(self.prepare(
                _spec("first", ["src/example/primary.py"], depends_on=[]), _spec("second", [shared]),
                checkout=self.checkout,
            ))
        self.validate_wave.assert_called_once()
        self.assertIn(f"companion-test first: {shared}", err.getvalue())

    def test_companion_test_must_be_listed_with_explicit_checkout(self) -> None:
        companion = self.write_companion("import example.module\n")
        spec = _spec("missing-test", ["src/example/module.py"], depends_on=[])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = self.prepare(spec, checkout=self.checkout)
        self.assertIsNotNone(result)
        self.validate_wave.assert_called_once()
        self.assertIn("advisory", err.getvalue())
        self.assertIn(f"companion-test missing-test: {companion}", err.getvalue())

        self.validate_wave.reset_mock()
        err = io.StringIO()
        spec["allowed_files"].append("tests/test_*.py")
        with contextlib.redirect_stderr(err):
            self.assertIsNotNone(self.prepare(spec, checkout=self.checkout))
        self.assertEqual(err.getvalue(), "")

    def test_verify_command_is_required_with_explicit_checkout(self) -> None:
        spec = _spec("no-verify", ["docs/fixture.md"], depends_on=[])
        del spec["verify"]
        with self.assertRaisesRegex(ValueError, "verify must be a non-empty list"):
            self.prepare(spec, checkout=self.checkout)
        self.validate_wave.assert_not_called()
        self.assertIsNotNone(self.prepare(spec))

    def test_empty_allowed_files_is_rejected_without_checkout(self) -> None:
        with self.assertRaisesRegex(ValueError, "empty-files.*allowed_files must be a non-empty list"):
            self.prepare(_spec("empty-files", [], depends_on=[]))
        self.validate_wave.assert_not_called()

    def test_allowed_files_must_stay_inside_repo(self) -> None:
        for outside in ("../outside.py", str(self.root / "outside.py")):
            with self.subTest(outside=outside):
                spec = _spec("outside", [outside], depends_on=[])
                with self.assertRaisesRegex(ValueError, "invalid allowed_files path.*outside.py"):
                    self.prepare(spec)
        self.validate_wave.assert_not_called()

        outside_dir = self.root / "outside"
        outside_dir.mkdir()
        (self.checkout / "link").symlink_to(outside_dir, target_is_directory=True)
        spec = _spec("outside-link", ["link/*.py"], depends_on=[])
        with self.assertRaisesRegex(ValueError, "allowed_files path.*link/.*outside the repo checkout"):
            self.prepare(spec, checkout=self.checkout)
        self.validate_wave.assert_not_called()

    def test_backfill_submits_all_ready_children_while_slow_root_runs(self) -> None:
        entries, deps = self.prepare(
            _spec("slow", ["slow.py"]), _spec("fast", ["fast.py"]),
            _spec("child-a", ["a.py"], depends_on=["fast"]),
            _spec("child-b", ["b.py"], depends_on=["fast"]),
        )
        submitted = {}
        worker, history = Mock(), Mock()

        def submit(callback, entry, *bases):
            self.assertIs(callback, worker)
            node = entry[2]["id"]
            self.assertEqual(bases, ("b" * 40,) if node.startswith("child-") else ())
            future = Future()
            submitted[node] = future
            return future

        def finish_one(futures, *, return_when):
            self.assertEqual(return_when, FIRST_COMPLETED)
            if not submitted["fast"].done():
                self.assertEqual(list(submitted), ["slow", "fast"])
                finished = submitted["fast"]
            else:
                self.assertEqual(list(submitted), ["slow", "fast", "child-a", "child-b"])
                finished = next(iter(futures))
            finished.set_result("b" * 40)
            return {finished}, set(futures) - {finished}

        with patch("workro.plan_check.wait", side_effect=finish_one):
            pool = Mock()
            pool.submit.side_effect = submit
            self.assertTrue(drive_dependency_batch(pool, worker, entries, deps, 3, history, "fixture"))


class ManifestCiTests(unittest.TestCase):
    def test_concurrent_tasks_preserve_both_ci_bindings(self):
        with tempfile.TemporaryDirectory() as state:
            history = Ledger(state)
            plan_check.record_manifest_nodes(history, "batch", {
                "first": (1, "first.json", {}), "second": (2, "second.json", {}),
            })
            barrier = Barrier(2, timeout=5)

            def finish_task(task_id, index):
                record = {"run_id": f"run-{index}", "pr_number": index, "repo": "owner/repo",
                          "head_sha": str(index) * 40, "tree_sha": str(index + 2) * 40,
                          "status": "passed", "started_at": 20, "completed_at": 22}
                worker_history = Ledger(state)
                barrier.wait()
                plan_check.record_ci_run(worker_history, task_id, f"batch-{index}-impl", record)
                return {**record, "task_id": task_id}

            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(finish_task, "first", 1)
                second = pool.submit(finish_task, "second", 2)
                expected = [first.result(), second.result()]
            metadata = json.loads(Path(state, "run-metadata.json").read_text())
            self.assertEqual(metadata["ci_run_map"], {"first": "run-1", "second": "run-2"})
            self.assertCountEqual(metadata["runs"], expected)
            self.assertEqual(metadata["manifest_node_map"], {"first": "batch-1-impl", "second": "batch-2-impl"})

    def test_manifest_records_runtime_dependency_edges_and_rejects_drift(self):
        with tempfile.TemporaryDirectory() as state:
            history = Ledger(state)
            entries = {"t02": (2, "t02.json", {}), "t08": (8, "t08.json", {})}
            plan_check.record_manifest_nodes(history, "w4live", entries, {"t02": (), "t08": ("t02",)})
            metadata = json.loads(Path(state, "run-metadata.json").read_text())
            self.assertEqual(metadata["node_dependency_edges"], {"w4live-8-impl": ["w4live-2-impl"]})
            edges, terminal = plan_check.declared_node_order(state, [])
            self.assertEqual((edges, terminal), ({"w4live-8-impl": ("w4live-2-impl",)}, frozenset()))
            plan_check.record_manifest_nodes(history, "w4live", entries, {"t02": (), "t08": ("t02",)})
            with self.assertRaisesRegex(ValueError, "node_dependency_edges disagrees"):
                plan_check.record_manifest_nodes(history, "w4live", entries, {"t02": (), "t08": ()})
            failed = {"type": "supervisor_message", "graph": "w4live", "feature": "t08", "sample_ref": "w4live-8"}
            self.assertEqual(plan_check.declared_node_order(state, [{**failed, "status": "failed"}])[1],
                             frozenset({"w4live-8-impl"}))
            self.assertEqual(plan_check.declared_node_order(
                state, [{**failed, "status": "failed"}, {**failed, "status": "planned"}])[1], frozenset())
            Path(state, "run-metadata.json").write_text("{not json")
            with self.assertRaises(ValueError):
                plan_check.declared_node_order(state, [{**failed, "status": "failed"}])

    def test_declared_node_order_reads_edges_through_symlinked_state_dir(self):
        # macOS tempdirs live under /var -> /private/var; reproduce that shape on any OS.
        with tempfile.TemporaryDirectory() as root:
            real = Path(root, "real-state")
            real.mkdir()
            link = Path(root, "linked-state")
            link.symlink_to(real, target_is_directory=True)
            entries = {"t02": (2, "t02.json", {}), "t08": (8, "t08.json", {})}
            plan_check.record_manifest_nodes(Ledger(str(link)), "w4live", entries, {"t02": (), "t08": ("t02",)})
            expected = ({"w4live-8-impl": ("w4live-2-impl",)}, frozenset())
            self.assertEqual(plan_check.declared_node_order(str(link), []), expected)
            self.assertEqual(plan_check.declared_node_order(link, []), expected)
            self.assertEqual(plan_check.declared_node_order(str(real), []), expected)
            # A refused metadata file (symlink inside the resolved state dir) is an error, never "no edges".
            moved = Path(root, "elsewhere.json")
            Path(real, "run-metadata.json").rename(moved)
            Path(real, "run-metadata.json").symlink_to(moved)
            with self.assertRaisesRegex(ValueError, "symlink"):
                plan_check.declared_node_order(str(link), [])


class PlanCheckCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-plan-check-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))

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

    def test_cli_reports_typed_missing_evidence(self) -> None:
        specs = [_spec("a", ["a.py"]), {**_spec("b", ["b.py"]), "depends_on": ["a"]}]
        proc = self._run_cli("--plan", self._write_json("missing.json", specs))
        self.assertEqual(proc.returncode, EXIT_ERROR)
        self.assertEqual(json.loads(proc.stdout)["kind"], "missing_dependency_evidence")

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


class PrCiObservationTests(unittest.TestCase):
    def _write_fake_gh(self, bin_dir: Path, script_body: str) -> Path:
        gh_path = bin_dir / "gh"
        gh_path.write_text(f"#!{sys.executable}\n{script_body}\n", encoding="utf-8")
        gh_path.chmod(0o755)
        return gh_path

    def test_observe_pr_ci_run_polls_fake_gh_and_records_its_shape(self) -> None:
        from functools import partial

        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(os.path.realpath(raw_tmp))
            state = tmp / "state"
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            calls_file = tmp / "calls.txt"
            head_sha = "a" * 40
            self._write_fake_gh(
                bin_dir,
                f"""
import json, sys
from pathlib import Path
calls = Path({str(calls_file)!r})
n = len(calls.read_text().splitlines()) if calls.exists() else 0
with calls.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
if n == 0:
    rows = [{{
        "databaseId": 55101,
        "headSha": {head_sha!r},
        "status": "in_progress",
        "conclusion": None,
        "startedAt": "2026-12-14T10:00:00Z",
        "createdAt": "2026-12-14T09:59:58Z",
        "updatedAt": "2026-12-14T10:00:10Z",
    }}]
else:
    rows = [{{
        "databaseId": 55101,
        "headSha": {head_sha!r},
        "status": "completed",
        "conclusion": "success",
        "startedAt": "2026-12-14T10:00:00Z",
        "createdAt": "2026-12-14T09:59:58Z",
        "updatedAt": "2026-12-14T10:01:30Z",
    }}]
print(json.dumps(rows))
""",
            )
            history = Ledger(str(state))
            plan_check.record_manifest_nodes(history, "batch", {"t01": (1, "t01.json", {})})
            now = [100.0]
            sleeps = []

            def fake_sleep(dt: float) -> None:
                sleeps.append(dt)
                now[0] += max(dt, 0.1)

            err_buf = io.StringIO()
            env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
            record = plan_check.observe_pr_ci_run(
                repo="owner/repo",
                head_sha=head_sha,
                pr_url="https://github.com/owner/repo/pull/42",
                on_ci_complete=partial(plan_check.record_ci_run, history, "t01", "batch-1-impl"),
                env=env,
                timeout_s=30.0,
                poll_interval_s=2.0,
                sleep_fn=fake_sleep,
                monotonic_fn=lambda: now[0],
                err_stream=err_buf,
            )
            self.assertIsNotNone(record, err_buf.getvalue())
            self.assertEqual(len(sleeps), 1)
            metadata = json.loads((state / "run-metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["manifest_node_map"], {"t01": "batch-1-impl"})
            self.assertEqual(metadata["ci_run_map"], {"t01": 55101})
            self.assertEqual(len(metadata["runs"]), 1)
            row = metadata["runs"][0]
            self.assertEqual(row["task_id"], "t01")
            self.assertEqual(row["run_id"], 55101)
            self.assertEqual(row["head_sha"], head_sha)
            self.assertEqual(row["pr_number"], 42)
            self.assertEqual(row["conclusion"], "success")
            self.assertEqual(row["started_at"], "2026-12-14T10:00:00Z")
            self.assertEqual(row["completed_at"], "2026-12-14T10:01:30Z")
            self.assertEqual(row["repo"], "owner/repo")

    def test_observe_pr_ci_run_records_nothing_when_gh_unavailable_or_timed_out(self) -> None:
        from functools import partial

        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(os.path.realpath(raw_tmp))
            state = tmp / "state"
            empty_bin = tmp / "empty-bin"
            empty_bin.mkdir()
            history = Ledger(str(state))
            plan_check.record_manifest_nodes(history, "batch", {"t01": (1, "t01.json", {})})

            # 1. gh binary unavailable on PATH -> records nothing, prints why.
            err_unavail = io.StringIO()
            res_unavail = plan_check.observe_pr_ci_run(
                repo="owner/repo",
                head_sha="b" * 40,
                pr_number=7,
                on_ci_complete=partial(plan_check.record_ci_run, history, "t01", "batch-1-impl"),
                env={"PATH": str(empty_bin)},
                timeout_s=5.0,
                poll_interval_s=1.0,
                err_stream=err_unavail,
            )
            self.assertIsNone(res_unavail)
            self.assertTrue(err_unavail.getvalue().strip())
            meta = json.loads((state / "run-metadata.json").read_text(encoding="utf-8"))
            self.assertNotIn("ci_run_map", meta)
            self.assertNotIn("runs", meta)

            # 2. gh reports only in_progress until timeout budget expires -> records nothing, prints why.
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            self._write_fake_gh(
                bin_dir,
                f"""
import json
print(json.dumps([{{
    "databaseId": 77001,
    "headSha": {"b" * 40!r},
    "status": "in_progress",
    "conclusion": None,
    "startedAt": "2026-12-14T10:00:00Z",
    "updatedAt": "2026-12-14T10:00:05Z",
}}]))
""",
            )
            now = [0.0]

            def advance(dt: float) -> None:
                now[0] += max(dt, 1.0)

            err_timeout = io.StringIO()
            res_timeout = plan_check.observe_pr_ci_run(
                repo="owner/repo",
                head_sha="b" * 40,
                pr_number=7,
                on_ci_complete=partial(plan_check.record_ci_run, history, "t01", "batch-1-impl"),
                env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"},
                timeout_s=3.0,
                poll_interval_s=1.0,
                sleep_fn=advance,
                monotonic_fn=lambda: now[0],
                err_stream=err_timeout,
            )
            self.assertIsNone(res_timeout)
            self.assertIn("timed out", err_timeout.getvalue().lower())
            meta = json.loads((state / "run-metadata.json").read_text(encoding="utf-8"))
            self.assertNotIn("ci_run_map", meta)
            self.assertNotIn("runs", meta)

            # 3. gh fails with non-zero exit code -> records nothing, prints why.
            self._write_fake_gh(
                bin_dir,
                """
import sys
print("gh auth required", file=sys.stderr)
raise SystemExit(1)
""",
            )
            err_fail = io.StringIO()
            res_fail = plan_check.observe_pr_ci_run(
                repo="owner/repo",
                head_sha="b" * 40,
                pr_number=7,
                on_ci_complete=partial(plan_check.record_ci_run, history, "t01", "batch-1-impl"),
                env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"},
                timeout_s=5.0,
                poll_interval_s=1.0,
                err_stream=err_fail,
            )
            self.assertIsNone(res_fail)
            self.assertIn("gh", err_fail.getvalue().lower())
            meta = json.loads((state / "run-metadata.json").read_text(encoding="utf-8"))
            self.assertNotIn("ci_run_map", meta)
            self.assertNotIn("runs", meta)

    def test_observe_pr_ci_run_timeout_zero_single_read_and_defaults(self) -> None:
        from functools import partial
        from workro import cli

        self.assertEqual(plan_check.DEFAULT_PR_CI_WAIT_S, 300)
        self.assertEqual(plan_check.DEFAULT_PR_CI_POLL_S, 5)
        self.assertEqual(cli.DRIVE_TIMEOUT_SECONDS, 5400)

        head_sha = "c" * 40
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(os.path.realpath(raw_tmp))
            state = tmp / "state"
            history = Ledger(str(state))
            plan_check.record_manifest_nodes(history, "batch", {"t01": (1, "t01.json", {})})
            on_complete = partial(plan_check.record_ci_run, history, "t01", "batch-1-impl")

            # 1. timeout_s=0 with in_progress: one read, zero sleeps, no record, same message.
            calls, sleeps, timeouts = [], [], []
            def run_in_progress(cmd, *, env, timeout):
                calls.append(cmd); timeouts.append(timeout)
                return (0, json.dumps([{"databaseId": 99001, "headSha": head_sha, "status": "in_progress",
                                        "conclusion": None, "startedAt": "2026-12-14T10:00:00Z", "updatedAt": "2026-12-14T10:00:05Z"}]), "")
            err_buf = io.StringIO()
            res = plan_check.observe_pr_ci_run(
                repo="owner/repo", head_sha=head_sha, pr_number=42, on_ci_complete=on_complete,
                timeout_s=0, poll_interval_s=5.0, runner=run_in_progress, sleep_fn=sleeps.append,
                monotonic_fn=lambda: 10.0, err_stream=err_buf,
            )
            self.assertIsNone(res)
            self.assertEqual((len(calls), sleeps, timeouts), (1, [], [plan_check.DEFAULT_GH_CMD_TIMEOUT_S]))
            self.assertIn("workro: ci_run_map not recorded for owner/repo PR #42:", err_buf.getvalue())
            meta = json.loads((state / "run-metadata.json").read_text(encoding="utf-8"))
            self.assertNotIn("ci_run_map", meta)
            self.assertNotIn("runs", meta)

            # 2. timeout_s=0 when gh exits non-zero: one read, zero sleeps, no record, does not fail caller.
            calls.clear(); sleeps.clear(); err_buf = io.StringIO()
            res_err = plan_check.observe_pr_ci_run(
                repo="owner/repo", head_sha=head_sha, pr_number=42, on_ci_complete=on_complete,
                timeout_s=0, poll_interval_s=5.0,
                runner=lambda cmd, *, env, timeout: (calls.append(cmd), (1, "", "gh api error"))[1],
                sleep_fn=sleeps.append, monotonic_fn=lambda: 10.0, err_stream=err_buf,
            )
            self.assertIsNone(res_err)
            self.assertEqual((len(calls), sleeps), (1, []))
            self.assertIn("workro: ci_run_map not recorded for owner/repo PR #42:", err_buf.getvalue())
            meta = json.loads((state / "run-metadata.json").read_text(encoding="utf-8"))
            self.assertNotIn("ci_run_map", meta)

            # 3. observe_pr_ci_run does not read WORKRO_CI_OBSERVE from env (positive timeout still sleeps).
            now, env_sleeps, env_calls = [0.0], [], []
            def advance(dt: float) -> None:
                env_sleeps.append(dt); now[0] += dt
            res_env = plan_check.observe_pr_ci_run(
                repo="owner/repo", head_sha=head_sha, pr_number=42, on_ci_complete=on_complete,
                env={"WORKRO_CI_OBSERVE": "once"}, timeout_s=2.0, poll_interval_s=1.0,
                runner=lambda cmd, *, env, timeout: (env_calls.append(cmd), run_in_progress(cmd, env=env, timeout=timeout))[1],
                sleep_fn=advance, monotonic_fn=lambda: now[0], err_stream=io.StringIO(),
            )
            self.assertIsNone(res_env)
            self.assertGreaterEqual(len(env_sleeps), 1)
            self.assertGreaterEqual(len(env_calls), 2)

            # 4. timeout_s=0 when that one read is already completed: writes ci_run_map, zero sleeps.
            calls.clear(); sleeps.clear(); err_buf = io.StringIO()
            def run_completed(cmd, *, env, timeout):
                calls.append(cmd)
                return (0, json.dumps([{"databaseId": 99002, "headSha": head_sha, "status": "completed",
                                        "conclusion": "success", "startedAt": "2026-12-14T10:00:00Z", "updatedAt": "2026-12-14T10:01:00Z"}]), "")
            rec = plan_check.observe_pr_ci_run(
                repo="owner/repo", head_sha=head_sha, pr_number=42, on_ci_complete=on_complete,
                timeout_s=0, poll_interval_s=5.0, runner=run_completed, sleep_fn=sleeps.append,
                monotonic_fn=lambda: 10.0, err_stream=err_buf,
            )
            self.assertIsNotNone(rec)
            self.assertEqual((len(calls), sleeps, err_buf.getvalue()), (1, [], ""))
            meta = json.loads((state / "run-metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["ci_run_map"], {"t01": 99002})
            self.assertEqual(len(meta["runs"]), 1)



class PinTaskBaseTests(unittest.TestCase):
    def test_full_sha_is_recorded_and_short_ref_is_resolved(self) -> None:
        recorded, resolved = [], "c" * 40
        fail = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
        plan_check.pin_task_base(recorded.append, "a" * 40, lambda: self.fail("resolved a full SHA"), fail)
        plan_check.pin_task_base(recorded.append, "main", lambda: resolved, fail)
        self.assertEqual(recorded, ["a" * 40, resolved])
        with self.assertRaisesRegex(SystemExit, "invalid base_sha"):
            plan_check.pin_task_base(recorded.append, "--upload-pack=x", lambda: resolved, fail)

        def refuse(_sha):
            raise ValueError("task base requires a full commit SHA")
        with self.assertRaisesRegex(SystemExit, "record task base"):
            plan_check.pin_task_base(refuse, "b" * 40, lambda: resolved, fail)

    def test_record_task_base_refuses_a_different_base_on_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history = Ledger(os.path.join(os.path.realpath(tmp), "state"))
            path = Path(history.path)
            plan_check.record_task_base(history, "run-a", "w4-t01", "a" * 40)
            before = path.read_bytes()
            plan_check.record_task_base(history, "run-a", "w4-t01", "a" * 40)
            self.assertEqual(path.read_bytes(), before)
            plan_check.record_task_base(history, "run-b", "w4-t01", "b" * 40)
            plan_check.record_task_base(history, "run-a", "w4-t02", "c" * 40)
            before = path.read_bytes()
            with self.assertRaisesRegex(ValueError, "already pinned to base " + "a" * 40):
                plan_check.record_task_base(history, "run-a", "w4-t01", "c" * 40)
            self.assertEqual(path.read_bytes(), before)
            pins = [(ev["graph"], ev["feature"], ev["sha"]) for ev in history.read_events()
                    if ev.get("status") == "base_pinned"]
            self.assertEqual(pins, [("run-a", "w4-t01", "a" * 40), ("run-b", "w4-t01", "b" * 40),
                                    ("run-a", "w4-t02", "c" * 40)])
            # Through pin_task_base, the refusal reaches fail() before any dispatch.
            fail = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
            record = lambda sha: plan_check.record_task_base(history, "run-a", "w4-t01", sha)
            with self.assertRaisesRegex(SystemExit, "record task base: .*already pinned"):
                plan_check.pin_task_base(record, "main", lambda: "c" * 40, fail)
            self.assertEqual(path.read_bytes(), before)

    def test_resume_of_single_batch_must_match_recorded_map(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history = Ledger(os.path.join(os.path.realpath(tmp), "state"))
            entries = {"w4-t01": (1, "t01.json", {}), "w4-t02": (2, "t02.json", {})}
            deps = {"w4-t01": (), "w4-t02": ("w4-t01",)}
            plan_check.record_manifest_nodes(history, "run-a", entries, deps)
            path = Path(history.state_dir, "run-metadata.json")
            before = path.read_bytes()
            with self.assertRaisesRegex(ValueError, "manifest_node_map disagrees"):
                plan_check.record_manifest_nodes(history, "run-a", {"w4-t01": entries["w4-t01"]}, {"w4-t01": ()})
            self.assertEqual(path.read_bytes(), before)
            with self.assertRaisesRegex(ValueError, "manifest_node_map disagrees"):
                plan_check.record_manifest_nodes(history, "run-c", {}, {})
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(plan_check.record_manifest_nodes(history, "run-a", entries, deps),
                             {"w4-t01": "run-a-1-impl", "w4-t02": "run-a-2-impl"})
            self.assertEqual(path.read_bytes(), before)
            plan_check.record_manifest_nodes(history, "run-b", {"w4-t03": (1, "t03.json", {})}, {})
            metadata = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(metadata["node_dependency_edges"], {"run-a-2-impl": ["run-a-1-impl"]})

    def test_second_batch_appends_to_the_recorded_map_and_refuses_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history = Ledger(os.path.join(os.path.realpath(tmp), "state"))
            path = Path(history.state_dir, "run-metadata.json")

            def record(batch, *numbers, deps=None):
                entries = {f"t{n}": (i, f"t{n}.json", {"ci_run_id": n}) for i, n in enumerate(numbers, 1)}
                return plan_check.record_manifest_nodes(history, batch, entries, deps or {})

            def refused(reason, *args, **kwargs):
                before = path.read_bytes()
                with self.assertRaisesRegex(ValueError, reason):
                    record(*args, **kwargs)
                self.assertEqual(path.read_bytes(), before)

            map_a = {"t1": "run-a-1-impl", "t2": "run-a-2-impl"}
            map_b = {"t3": "run-b-1-impl", "t4": "run-b-2-impl"}
            deps_b = {"t3": ("t2", "t1"), "t4": ("t3",)}
            self.assertEqual(record("run-a", 1, 2), map_a)
            refused("repeats task", "run-b", 2, 3)
            refused("manifest_node_map disagrees", "run-a", 3)
            refused("manifest_node_map disagrees", "run-a", 2, 1)
            refused("manifest_node_map disagrees", "run-a", 1, 2, 3)
            refused("outside the recorded batches", "run-b", 3, deps={"t3": ("t9",)})
            refused("node_dependency_edges disagrees", "run-a", 1, 2, deps={"t2": ("t1",)})
            self.assertEqual(record("run-b", 3, 4, deps=deps_b), map_b)
            metadata = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(metadata, {
                "manifest_node_map": {**map_a, **map_b},
                "manifest_batches": [{"run_id": "run-a", "manifest_node_map": map_a},
                                     {"run_id": "run-b", "manifest_node_map": map_b}],
                "node_dependency_edges": {
                    "run-b-1-impl": ["run-a-1-impl", "run-a-2-impl"],
                    "run-b-2-impl": ["run-b-1-impl"],
                },
            })
            runs = []
            for task_id, node in metadata["manifest_node_map"].items():
                run = {"run_id": f"ci-{task_id}", "status": "passed"}
                plan_check.record_ci_run(history, task_id, node, run)
                runs.append({**run, "task_id": task_id})
            metadata["runs"] = runs
            metadata["ci_run_map"] = {row["task_id"]: row["run_id"] for row in runs}
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), metadata)
            before = path.read_bytes()
            with self.assertRaisesRegex(ValueError, "CI task does not match"):
                plan_check.record_ci_run(history, "t3", map_a["t1"], {"run_id": "ci-new"})
            self.assertEqual(path.read_bytes(), before)
            with self.assertRaisesRegex(ValueError, "CI run ID was already recorded"):
                plan_check.record_ci_run(history, "t3", map_b["t3"], {"run_id": "ci-t1"})
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(record("run-a", 1, 2), map_a)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(record("run-b", 3, 4, deps=deps_b), map_b)
            self.assertEqual(path.read_bytes(), before)
            refused("manifest_node_map disagrees", "run-a", 1)
            refused("manifest_node_map disagrees", "run-b", 3, 4, 5)
            refused("node_dependency_edges disagrees", "run-b", 3, 4, deps={"t3": ("t1",), "t4": ("t3",)})
            refused("manifest_node_map disagrees", "run-c")
            metadata["manifest_batches"][1]["manifest_node_map"]["t1"] = "run-a-1-impl"
            path.write_text(json.dumps(metadata), encoding="utf-8")
            refused("manifest_batches disagrees", "run-c", 5)


class RunTaskSpecsLockTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-plan-lock-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir()
        self.state_dir = self.root / "state"
        self.repo_dir = self.root / "repo"
        self.repo_dir.mkdir()
        self.driver = self.root / "bin" / "workro-run"
        self.driver.parent.mkdir(parents=True)
        self.driver.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        (self.root / "config").mkdir()
        (self.root / "config" / "limits.json").write_text(json.dumps({"local_workers": [1, 2]}), encoding="utf-8")
        (self.cfg_dir / "limits.json").write_text(json.dumps({"local_workers": [1, 2]}), encoding="utf-8")
        (self.cfg_dir / "local-exec.json").write_text(
            json.dumps({"repos": {"org-x/repo-y": str(self.repo_dir)}}),
            encoding="utf-8",
        )
        from tests.cli_harness import write_synthetic_repo_policy

        write_synthetic_repo_policy(self.cfg_dir, "org-x/repo-y")
        (self.root / "task.txt").write_text("Synthetic task.\n", encoding="utf-8")

    def _write_spec(self, name: str, payload: dict) -> str:
        path = self.root / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def _args(self, spec_paths: list[str], *, run_id: str | None = "batch-ok"):
        import argparse

        return argparse.Namespace(
            task_spec=spec_paths,
            repo="org-x/repo-y",
            data_level="normal",
            config_dir=str(self.cfg_dir),
            state_dir=str(self.state_dir),
            risk="small",
            run_id=run_id,
            base_branch="main",
            base_sha=None,
            plan_file=None,
            poll_interval=0.01,
            timeout=10.0,
            implement_placement=None,
            no_rework=False,
            scope_check_off=True,
            retry_failed=False,
        )

    def test_invalid_batch_id_raises_exec_local_error_and_creates_nothing(self) -> None:
        from workro import exec_local

        s1 = self._write_spec("s1.json", {
            "id": "t1", "task_file": "task.txt", "allowed_files": ["a.txt"],
            "verify": ["true"], "title": "t1",
        })
        for bad_id in ("../escape", "bad/id", "has space", "a..b"):
            with self.subTest(run_id=bad_id):
                spy = Mock()
                with self.assertRaises(exec_local.ExecLocalError):
                    plan_check.run_task_specs(
                        self._args([s1], run_id=bad_id),
                        ["--repo", "org-x/repo-y", "--data-level", "normal"],
                        ("normal", "local_only", "phi"),
                        self.driver, spy, ThreadPoolExecutor, Mock(),
                    )
                spy.assert_not_called()
                self.assertFalse(self.state_dir.exists())

    def test_spec_validation_failure_does_not_take_batch_lock(self) -> None:
        from workro import engine_pin

        s_bad_est = self._write_spec("bad-est.json", {
            "id": "t1", "task_file": "task.txt", "allowed_files": ["a.txt"],
            "verify": ["true"], "title": "t1", "est_lines": -1,
        })
        s_bad_risk = self._write_spec("bad-risk.json", {
            "id": "t1", "task_file": "task.txt", "allowed_files": ["a.txt"],
            "verify": ["true"], "title": "t1", "risk": "urgent",
        })
        s_phi = self._write_spec("phi.json", {
            "id": "t1", "task_file": "task.txt", "allowed_files": ["a.txt"],
            "verify": ["true"], "title": "t1", "data_level": "phi",
        })
        for label, spec_path in (("est_lines", s_bad_est), ("risk", s_bad_risk), ("data_level", s_phi)):
            with self.subTest(label=label):
                with patch.object(engine_pin, "hold_run_lock", side_effect=AssertionError("must not lock")):
                    with self.assertRaises(ValueError):
                        plan_check.run_task_specs(
                            self._args([spec_path], run_id="valfail"),
                            ["--repo", "org-x/repo-y", "--data-level", "normal"],
                            ("normal", "local_only", "phi"),
                            self.driver, Mock(), ThreadPoolExecutor, Mock(),
                        )
                self.assertFalse((self.state_dir / "batch-locks").exists())

    def test_locks_batch_and_existing_tasks_only_and_translates_refusal(self) -> None:
        from workro import engine_pin

        s1 = self._write_spec("p1.json", {
            "id": "p1", "task_file": "task.txt", "allowed_files": ["a.txt"],
            "verify": ["true"], "title": "p1", "depends_on": [],
        })
        s2 = self._write_spec("p2.json", {
            "id": "p2", "task_file": "task.txt", "allowed_files": ["b.txt"],
            "verify": ["true"], "title": "p2", "depends_on": [],
        })
        existing_task_dir = self.state_dir / "runs" / "b1-1"
        existing_task_dir.mkdir(parents=True)
        missing_task_dir = self.state_dir / "runs" / "b1-2"

        locked: list[Path] = []
        seen_missing_absent: list[bool] = []

        def fake_hold(path):
            locked.append(Path(path))

        def fake_run_task(args, _argv, batch=False):
            if args.run_id == "b1-2":
                seen_missing_absent.append(not missing_task_dir.exists())
            return "a" * 40

        with patch.object(engine_pin, "hold_run_lock", side_effect=fake_hold), \
                contextlib.redirect_stdout(io.StringIO()):
            ok = plan_check.run_task_specs(
                self._args([s1, s2], run_id="b1"),
                ["--repo", "org-x/repo-y", "--data-level", "normal"],
                ("normal", "local_only", "phi"),
                self.driver, fake_run_task, ThreadPoolExecutor, Mock(),
            )
        self.assertTrue(ok)
        self.assertEqual(locked, [self.state_dir / "batch-locks" / "b1", existing_task_dir])
        self.assertEqual(seen_missing_absent, [True])
        self.assertFalse(missing_task_dir.exists())

        # EngineStartRefused from hold_run_lock raises the exact ValueError without ledger/metadata writes.
        state2 = self.root / "state-refused"
        args2 = self._args([s1, s2], run_id="b2")
        args2.state_dir = str(state2)
        spy = Mock()
        with patch.object(
            engine_pin,
            "hold_run_lock",
            side_effect=engine_pin.EngineStartRefused("run_busy", "another driver holds run.lock"),
        ):
            with self.assertRaises(ValueError) as ctx:
                plan_check.run_task_specs(
                    args2,
                    ["--repo", "org-x/repo-y", "--data-level", "normal"],
                    ("normal", "local_only", "phi"),
                    self.driver, spy, ThreadPoolExecutor, Mock(),
                )
        self.assertEqual(str(ctx.exception), "engine start check refused: run_busy: another driver holds run.lock")
        spy.assert_not_called()
        self.assertFalse((state2 / "ledger.jsonl").exists())
        self.assertFalse((state2 / "run-metadata.json").exists())


if __name__ == "__main__":
    unittest.main()
