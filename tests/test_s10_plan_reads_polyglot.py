"""Skill example plan, shared reads-only overlap, and polyglot verify at emit time."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from workro import plan_check
from workro.scheduler_graph import GraphError

REPO_ROOT = Path(__file__).resolve().parent.parent
_SKILL_MD = REPO_ROOT / "skills/workro-decompose/SKILL.md"


def _edge(producer: str, kind: str, ref: str) -> dict:
    return {"id": producer, "evidence": {"kind": kind, "ref": ref}}


def _plan_task(
    task_id: str,
    allowed_files: list[str],
    *,
    verify: list[str] | None = None,
    depends_on: list | None = None,
    reads: list[str] | None = None,
    imports: list[str] | None = None,
    owned_interfaces: list[str] | None = None,
    est_lines: int | None = None,
) -> dict:
    task: dict = {
        "id": task_id,
        "title": f"实现 {task_id}",
        "task_prompt": f"Deliver {task_id}.",
        "allowed_files": list(allowed_files),
        "verify": list(verify) if verify is not None else ["python3 --version"],
        "risk": "small",
        "depends_on": list(depends_on) if depends_on is not None else [],
    }
    if reads is not None:
        task["reads"] = list(reads)
    if imports is not None:
        task["imports"] = list(imports)
    if owned_interfaces is not None:
        task["owned_interfaces"] = list(owned_interfaces)
    if est_lines is not None:
        task["est_lines"] = est_lines
    return task


def _skill_direct_plan_example() -> dict:
    text = _SKILL_MD.read_text(encoding="utf-8")
    marker = "## Direct plan-to-task-spec workflow"
    start = text.index(marker)
    block = re.search(r"```json\s*\n(.*?)```", text[start:], re.DOTALL)
    if block is None:
        raise AssertionError("skill example plan JSON not found")
    return json.loads(block.group(1))


def _write_stub_executable(path: Path) -> None:
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class PlanReadsPolyglotTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-s10-plan-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.out = self.root / "out"

    def test_skill_example_plan_emits_with_est_lines(self) -> None:
        plan = _skill_direct_plan_example()
        paths = plan_check.emit_task_specs(plan, self.out, checkout=self.root)
        self.assertEqual(len(paths), 2)
        for path in paths:
            spec = json.loads(path.read_text(encoding="utf-8"))
            self.assertIn("est_lines", spec)
            self.assertIsInstance(spec["est_lines"], int)
            self.assertGreaterEqual(spec["est_lines"], 0)

    def test_two_tasks_share_file_only_in_reads(self) -> None:
        shared = "src/shared/read_only.py"
        plan = {
            "tasks": [
                _plan_task("owner", ["src/a.py"], est_lines=30),
                _plan_task("reader", ["src/b.py"], reads=[shared], est_lines=20),
            ]
        }
        paths = plan_check.emit_task_specs(plan, self.root / "reads-overlap")
        self.assertEqual(len(paths), 2)

    def test_decorative_dependency_refused_at_emit(self) -> None:
        producer = _plan_task("root", ["src/root.py"], owned_interfaces=["api.root"], est_lines=10)
        for kind, ref, field in (
            ("file", "src/other.py", "reads"),
            ("interface", "api.missing", "imports"),
        ):
            with self.subTest(kind=kind):
                consumer = _plan_task("child", ["src/child.py"], est_lines=10)
                consumer[field] = [ref]
                consumer["depends_on"] = [_edge("root", kind, ref)]
                with self.assertRaises(GraphError) as ctx:
                    plan_check.emit_task_specs(
                        {"tasks": [producer, consumer]},
                        self.root / f"decorative-{kind}",
                    )
                self.assertEqual(ctx.exception.code, "decorative_dependency")

    def test_polyglot_verify_runners_on_path(self) -> None:
        stub_bin = self.root / "bin"
        stub_bin.mkdir()
        for name in ("npx", "go", "cargo", "swift"):
            _write_stub_executable(stub_bin / name)
        verify_cmds = (
            "npx vitest run src/pkg/widget.test.ts",
            "go test ./internal/pkg/...",
            "cargo test -p crate_name",
            "swift test --filter PackageTests",
        )
        env_path = f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}"
        tasks = [
            _plan_task(f"runner-{index}", [f"src/runner_{index}.py"], verify=[cmd], est_lines=15)
            for index, cmd in enumerate(verify_cmds)
        ]
        with mock.patch.dict(os.environ, {"PATH": env_path}):
            paths = plan_check.emit_task_specs({"tasks": tasks}, self.root / "polyglot")
        self.assertEqual(len(paths), len(verify_cmds))