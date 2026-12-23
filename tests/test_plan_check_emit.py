"""Tests for advisory companion-test warnings and emit_task_specs in workro.plan_check."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from workro import dispatch, plan_check, route
from workro.scheduler_graph import GraphError


REPO_ROOT = Path(__file__).resolve().parent.parent
# Unordered (module, own test) pairs. Tests that import both modules of a pair stay unlisted.
REAL_PAIRS = (
    (("src/workro/split_worker.py", "tests/test_s1b_split_worker.py"), ("src/workro/entry.py", "tests/test_s1b_entry.py")),
    (("src/workro/split_worker.py", "tests/test_s1b_split_worker.py"), ("src/workro/slots.py", "tests/test_s9_slots.py")),
    (("src/workro/dispatch.py", "tests/test_dispatch.py"), ("src/workro/cli.py", "tests/test_cli.py")),
)


def _edge(producer: str, kind: str, ref: str) -> dict:
    return {"id": producer, "evidence": {"kind": kind, "ref": ref}}


def _plan_task(
    task_id: str,
    allowed_files: list[str],
    *,
    title: str | None = None,
    task_prompt: str | None = None,
    verify: list[str] | None = None,
    risk: str = "small",
    depends_on: list | None = None,
    data_level: str | None = None,
    reads: list[str] | None = None,
    imports: list[str] | None = None,
    owned_interfaces: list[str] | None = None,
    shared_resources: list[str] | None = None,
) -> dict:
    task: dict = {
        "id": task_id,
        "title": title if title is not None else f"Implement {task_id}",
        "task_prompt": task_prompt if task_prompt is not None else f"Deliver {task_id} cleanly.",
        "allowed_files": list(allowed_files),
        "verify": list(verify) if verify is not None else ["PYTHONPATH=src python3 -B -m unittest"],
        "risk": risk,
        "depends_on": list(depends_on) if depends_on is not None else [],
    }
    if data_level is not None:
        task["data_level"] = data_level
    if reads is not None:
        task["reads"] = list(reads)
    if imports is not None:
        task["imports"] = list(imports)
    if owned_interfaces is not None:
        task["owned_interfaces"] = list(owned_interfaces)
    if shared_resources is not None:
        task["shared_resources"] = list(shared_resources)
    return task


class PlanCheckEmitTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-plan-emit-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.validate_wave = Mock(wraps=dispatch.validate_batch_specs)

    def _write_companion_test(self, filename: str, source: str) -> str:
        path = self.checkout / "tests" / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path.relative_to(self.checkout).as_posix()

    def test_advisory_companion_test_does_not_block_batch(self) -> None:
        companion = self._write_companion_test("test_alpha.py", "import example.alpha\n")
        spec_path = self.root / "alpha.json"
        spec = {
            "id": "alpha",
            "title": "Update alpha",
            "task_file": "alpha.md",
            "allowed_files": ["src/example/alpha.py"],
            "verify": ["PYTHONPATH=src python3 -B -m unittest tests.test_alpha"],
            "depends_on": [],
            "data_level": "normal",
        }
        (self.root / "alpha.md").write_text("Update alpha.\n", encoding="utf-8")
        spec_path.write_text(json.dumps(spec), encoding="utf-8")

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = plan_check.prepare_dependency_batch(
                [str(spec_path)],
                "example/fixture",
                self.validate_wave,
                route.parse_run_placement_constraint,
                checkout=self.checkout,
            )
        self.assertIsNotNone(result)
        entries, deps = result
        self.assertEqual(list(entries), ["alpha"])
        self.assertEqual(deps, {"alpha": ()})
        self.validate_wave.assert_called_once()
        advisory = err.getvalue()
        self.assertIn("advisory", advisory)
        self.assertIn("not refused", advisory)
        self.assertIn(f"companion-test alpha: {companion}", advisory)

        # A companion test that both unordered tasks only reach by import does not count.
        shared_test = self._write_companion_test(
            "test_shared_pair.py",
            "from example import left\nimport example.right\n",
        )
        left_path = self.root / "left.json"
        right_path = self.root / "right.json"
        left_path.write_text(
            json.dumps({**spec, "id": "left", "allowed_files": ["src/example/left.py"]}),
            encoding="utf-8",
        )
        right_path.write_text(
            json.dumps({**spec, "id": "right", "allowed_files": ["src/example/right.py"]}),
            encoding="utf-8",
        )
        self.validate_wave.reset_mock()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertIsNotNone(plan_check.prepare_dependency_batch(
                [str(left_path), str(right_path)],
                "example/fixture",
                self.validate_wave,
                route.parse_run_placement_constraint,
                checkout=self.checkout,
            ))
        self.validate_wave.assert_called_once()
        for node in ("left", "right"):
            self.assertIn(f"companion-test {node}: {shared_test}", err.getvalue())

    def test_real_module_pairs_pass_emit_and_batch_start(self) -> None:
        for index, pair in enumerate(REAL_PAIRS):
            with self.subTest(pair=pair):
                self.validate_wave.reset_mock()
                plan = {"tasks": [_plan_task(f"t{n}", list(files)) for n, files in enumerate(pair)]}
                specs = plan_check.emit_task_specs(plan, self.root / f"pair-{index}", checkout=REPO_ROOT)
                self.assertEqual([path.name for path in specs if path.is_file()], ["t0.json", "t1.json"])
                with contextlib.redirect_stderr(io.StringIO()):
                    batch = plan_check.prepare_dependency_batch(
                        [str(path) for path in specs], "example/fixture", self.validate_wave,
                        route.parse_run_placement_constraint, checkout=REPO_ROOT,
                    )
                self.assertIsNotNone(batch)
                self.assertEqual(batch[1], {"t0": (), "t1": ()})
                self.validate_wave.assert_called_once()

    def test_emit_task_specs_rejects_file_overlap_hard_without_writing_files(self) -> None:
        overlap_plans = (
            (
                "exact_and_glob",
                {
                    "tasks": [
                        _plan_task("t1", ["src/pkg/*.py"]),
                        _plan_task("t2", ["src/pkg/worker.py"]),
                    ]
                },
            ),
            (
                "case_insensitive",
                {
                    "tasks": [
                        _plan_task("t1", ["src/App.py"]),
                        _plan_task("t2", ["SRC/app.py"]),
                    ]
                },
            ),
            (
                "incomparable_cross_wave",
                {
                    "tasks": [
                        _plan_task("slow", ["src/shared.py"]),
                        _plan_task("fast", ["src/fast.py"], owned_interfaces=["api.fast"]),
                        _plan_task(
                            "child",
                            ["src/shared.py"],
                            depends_on=[_edge("fast", "interface", "api.fast")],
                            imports=["api.fast"],
                        ),
                    ]
                },
            ),
        )
        for label, plan_doc in overlap_plans:
            with self.subTest(case=label):
                out_dir = self.root / f"overlap-{label}"
                with self.assertRaisesRegex(ValueError, "file_overlap"):
                    plan_check.emit_task_specs(plan_doc, out_dir)
                self.assertFalse(out_dir.exists())

    def test_emit_task_specs_rejects_dependency_cycles_hard_without_writing_files(self) -> None:
        cycle_plans = (
            (
                "two_node_evidenced",
                {
                    "tasks": [
                        _plan_task(
                            "a",
                            ["src/a.py"],
                            owned_interfaces=["api.a"],
                            imports=["api.b"],
                            depends_on=[_edge("b", "interface", "api.b")],
                        ),
                        _plan_task(
                            "b",
                            ["src/b.py"],
                            owned_interfaces=["api.b"],
                            imports=["api.a"],
                            depends_on=[_edge("a", "interface", "api.a")],
                        ),
                    ]
                },
            ),
            (
                "three_node_evidenced",
                {
                    "tasks": [
                        _plan_task(
                            "n1",
                            ["src/n1.py"],
                            owned_interfaces=["api.n1"],
                            imports=["api.n2"],
                            depends_on=[_edge("n2", "interface", "api.n2")],
                        ),
                        _plan_task(
                            "n2",
                            ["src/n2.py"],
                            owned_interfaces=["api.n2"],
                            imports=["api.n3"],
                            depends_on=[_edge("n3", "interface", "api.n3")],
                        ),
                        _plan_task(
                            "n3",
                            ["src/n3.py"],
                            owned_interfaces=["api.n3"],
                            imports=["api.n1"],
                            depends_on=[_edge("n1", "interface", "api.n1")],
                        ),
                    ]
                },
            ),
            (
                "self_loop_bare",
                {
                    "tasks": [
                        _plan_task("solo", ["src/solo.py"], depends_on=["solo"]),
                    ]
                },
            ),
        )
        for label, plan_doc in cycle_plans:
            with self.subTest(case=label):
                out_dir = self.root / f"cycle-{label}"
                with self.assertRaises(GraphError) as ctx:
                    plan_check.emit_task_specs(plan_doc, out_dir)
                self.assertEqual(ctx.exception.code, "dependency_cycle")
                self.assertFalse(out_dir.exists())

    def test_emit_task_specs_output_accepted_by_plan_check_and_workro_run_loaders(self) -> None:
        companion = self._write_companion_test("test_core.py", "import example.core\n")
        # Deliberately put consumer before producer in plan_doc to verify topological emit order.
        plan_doc = {
            "tasks": [
                _plan_task(
                    "t2-consumer",
                    ["src/example/consumer.py", "src/example/core.py"],
                    title="Wire consumer to core",
                    task_prompt="Consume src/example/core.py from src/example/consumer.py.",
                    verify=["PYTHONPATH=src python3 -B -m unittest tests.test_core"],
                    risk="normal",
                    depends_on=[_edge("t1-core", "file", "src/example/core.py")],
                    reads=["src/example/core.py"],
                    data_level="local_only",
                ),
                _plan_task(
                    "t1-core",
                    ["src/example/core.py"],
                    title="Add core module",
                    task_prompt="Implement example.core helper functions.",
                    verify=["PYTHONPATH=src python3 -B -m unittest tests.test_core"],
                    risk="small",
                    depends_on=[],
                    owned_interfaces=["example.core"],
                ),
                _plan_task(
                    "t3-docs",
                    ["docs/example.md"],
                    title="Document example core",
                    task_prompt="Document example.core API.",
                    verify=["PYTHONPATH=src python3 -B -m unittest tests.test_core"],
                    risk="small",
                    depends_on=[_edge("t1-core", "interface", "example.core")],
                    imports=["example.core"],
                    data_level="normal",
                ),
            ]
        }

        # Emit through a symlinked directory to exercise macOS /var -> /private/var path handling.
        real_out = self.root / "real-emitted"
        real_out.mkdir()
        link_out = self.root / "linked-emitted"
        link_out.symlink_to(real_out, target_is_directory=True)

        spec_paths = plan_check.emit_task_specs(plan_doc, link_out)
        self.assertEqual(len(spec_paths), 3)
        emitted_ids = [p.stem for p in spec_paths]
        self.assertEqual(emitted_ids[0], "t1-core")
        self.assertCountEqual(emitted_ids[1:], ["t2-consumer", "t3-docs"])

        loaded_specs = []
        for path in spec_paths:
            self.assertEqual(path.parent, real_out)
            doc = json.loads(path.read_text(encoding="utf-8"))
            self.assertNotIn("task_prompt", doc)
            prompt_path = path.parent / doc["task_file"]
            self.assertTrue(prompt_path.is_file())
            self.assertTrue(prompt_path.read_text(encoding="utf-8").strip())
            loaded_specs.append(doc)

        spec_by_id = {doc["id"]: doc for doc in loaded_specs}
        self.assertNotIn("data_level", spec_by_id["t1-core"])
        self.assertEqual(spec_by_id["t2-consumer"]["data_level"], "local_only")
        self.assertEqual(spec_by_id["t2-consumer"]["risk"], "normal")
        self.assertEqual(spec_by_id["t3-docs"]["data_level"], "normal")
        self.assertEqual(
            (real_out / spec_by_id["t1-core"]["task_file"]).read_text(encoding="utf-8"),
            "Implement example.core helper functions.\n",
        )

        # 1. Accepted by plan_check library and CLI (--plan).
        self.assertEqual(plan_check.check_parallel(loaded_specs, plan=True), [])
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = plan_check.main(["--plan", *(str(p) for p in spec_paths)])
        self.assertEqual(rc, plan_check.EXIT_OK, err_buf.getvalue())
        cli_doc = json.loads(out_buf.getvalue())
        self.assertTrue(cli_doc["ok"])
        self.assertEqual(cli_doc["conflicts"], [])
        self.assertEqual(cli_doc["cycles"], [])
        self.assertEqual(cli_doc["waves"], [["t1-core"], ["t2-consumer", "t3-docs"]])

        # 2. Accepted by bin/workro-run's dependency batch loader (with advisory companion test).
        err_dep = io.StringIO()
        with contextlib.redirect_stderr(err_dep):
            dag = plan_check.prepare_dependency_batch(
                [str(p) for p in spec_paths],
                "example/fixture",
                self.validate_wave,
                route.parse_run_placement_constraint,
                checkout=self.checkout,
            )
        self.assertIsNotNone(dag)
        entries, deps = dag
        self.assertCountEqual(entries.keys(), ["t1-core", "t2-consumer", "t3-docs"])
        self.assertEqual(deps, {"t1-core": (), "t2-consumer": ("t1-core",), "t3-docs": ("t1-core",)})
        self.assertIn("advisory", err_dep.getvalue())
        self.assertIn(companion, err_dep.getvalue())

        # 3. Disjoint emitted specs are also accepted directly by dispatch.prepare_batch.
        flat_plan = {
            "tasks": [
                _plan_task("flat-a", ["src/flat_a.py"], data_level="normal"),
                _plan_task("flat-b", ["src/flat_b.py"], risk="high"),
            ]
        }
        flat_out = self.root / "flat-emitted"
        flat_paths = plan_check.emit_task_specs(flat_plan, flat_out)
        cfg_dir = self.root / "config"
        cfg_dir.mkdir()
        (cfg_dir / "limits.json").write_text(
            json.dumps({"local_workers": {"value": [1, 2]}}),
            encoding="utf-8",
        )
        flat_specs, worker_cap = dispatch.prepare_batch(
            [str(p) for p in flat_paths],
            "example/fixture",
            ("normal", "local_only", "phi"),
            str(cfg_dir),
        )
        self.assertEqual([spec["id"] for _, _, spec in flat_specs], ["flat-a", "flat-b"])
        self.assertEqual(worker_cap, 2)

    def test_emit_task_specs_validates_schema_and_safe_paths(self) -> None:
        bad_plans = (
            ("not_a_mapping", ["bad"]),
            ("empty_tasks", {"tasks": []}),
            ("missing_prompt", {"tasks": [{k: v for k, v in _plan_task("t1", ["src/a.py"]).items() if k != "task_prompt"}]}),
            ("empty_verify", {"tasks": [_plan_task("t1", ["src/a.py"], verify=[])]}),
            ("invalid_risk", {"tasks": [_plan_task("t1", ["src/a.py"], risk="urgent")]}),
            ("invalid_data_level", {"tasks": [_plan_task("t1", ["src/a.py"], data_level="public")]}),
            ("path_traversal_id", {"tasks": [_plan_task("../escape", ["src/a.py"])]}),
            ("slash_in_id", {"tasks": [_plan_task("sub/task", ["src/a.py"])]}),
            ("case_dup_id", {"tasks": [_plan_task("TaskA", ["src/a.py"]), _plan_task("taska", ["src/b.py"])]}),
            ("escaping_allowed_file", {"tasks": [_plan_task("t1", ["../outside.py"])]}),
            ("missing_dep", {"tasks": [_plan_task("t1", ["src/a.py"], depends_on=["ghost"])]}),
            ("bare_dep_no_evidence", {"tasks": [_plan_task("t1", ["src/a.py"]), _plan_task("t2", ["src/b.py"], depends_on=["t1"])]}),
        )
        for label, bad_plan in bad_plans:
            with self.subTest(case=label):
                out_dir = self.root / f"bad-{label}"
                with self.assertRaises(ValueError):
                    plan_check.emit_task_specs(bad_plan, out_dir)  # type: ignore[arg-type]
                self.assertFalse(out_dir.exists())

        file_not_dir = self.root / "regular-file"
        file_not_dir.write_text("occupied\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            plan_check.emit_task_specs({"tasks": [_plan_task("t1", ["src/a.py"])]}, file_not_dir)

        symlink_out = self.root / "symlink-target-dir"
        symlink_out.mkdir()
        outside_file = self.root / "outside.json"
        outside_file.write_text("keep\n", encoding="utf-8")
        (symlink_out / "t1.json").symlink_to(outside_file)
        with self.assertRaisesRegex(ValueError, "symlink"):
            plan_check.emit_task_specs({"tasks": [_plan_task("t1", ["src/a.py"])]}, symlink_out)
        self.assertEqual(outside_file.read_text(encoding="utf-8"), "keep\n")


if __name__ == "__main__":
    unittest.main()
