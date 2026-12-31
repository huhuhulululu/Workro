"""Regression tests for Item 593 Card W2-2 (CI Speedup):
- Targeted PR test selection without lazy-import SCC explosion (scripts/ci/select_pr_tests.py);
- Cross-test import seeding so editing shared test bases selects dependent tests;
- Balanced Merge Gate 8-shard packing with calibrated fallback weight and heavy-file weights;
- Pip wheel caching (actions/cache) and blobless partial clone in workflows.
"""
from __future__ import annotations

import ast
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from scripts.ci import select_pr_tests
from tests.test_boundary import (
    _parse_yaml_mapping_sequence,
    _prepare_yaml_lines,
    check_ci_workflow,
)
from tests.test_merge_gate import (
    MergeGateFixture,
    job_lines,
    yaml_children,
    yaml_mapping,
)


ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts/ci/merge_gate.sh"
CI_WORKFLOW = ROOT / ".github/workflows/ci.yml"
MERGE_GATE_WORKFLOW = ROOT / ".github/workflows/merge-gate.yml"
SERIAL_FILE = "tests/test_workro_run.py"
SPLIT_FILE = "tests/test_s1b_go.py"
REGATE_FILE = "tests/test_w4_regate.py"


def _write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _read_gate_weights() -> dict[str, int]:
    text = GATE.read_text(encoding="utf-8")
    table = text.split("# gate-weights: start\n", 1)[1].split("# gate-weights: end\n", 1)[0]
    weights: dict[str, int] = {}
    for line in table.splitlines():
        match = re.fullmatch(r"# weight (tests/\S+\.py(?:::\S+)?) ([1-9][0-9]*)", line)
        assert match is not None, line
        weights[match[1]] = int(match[2])
    return weights


class PrTestSelectionBlastRadiusTests(unittest.TestCase):
    def test_lazy_in_function_imports_do_not_transitively_explode_pr_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            files = {
                "src/workro/__init__.py": "",
                "src/workro/leaf.py": "def compute():\n    return 1\n",
                "src/workro/facade.py": "from .leaf import *\n",
                "src/workro/hub.py": (
                    "def dispatch():\n"
                    "    from . import leaf\n"
                    "    return leaf.compute()\n"
                ),
                "src/workro/consumer.py": (
                    "from . import leaf\n"
                    "def use_leaf():\n"
                    "    return leaf.compute() + 1\n"
                ),
                "tests/__init__.py": "",
                "tests/test_leaf.py": "from workro import leaf\nassert leaf.compute() == 1\n",
                "tests/test_leaf_lazy.py": (
                    "def test_lazy():\n"
                    "    from workro import leaf\n"
                    "    assert leaf.compute() == 1\n"
                ),
                "tests/test_via_facade.py": "from workro import facade\nassert facade.compute() == 1\n",
                "tests/test_consumer.py": "from workro import consumer\nassert consumer.use_leaf() == 2\n",
            }
            for idx in range(20):
                files[f"tests/test_hub_{idx:02d}.py"] = "from workro import hub\nassert hub.dispatch() == 1\n"
            _write_tree(root, files)

            deps = select_pr_tests.module_dependents(["src/workro/leaf.py"], root)
            self.assertEqual(
                deps,
                ["tests/test_leaf.py", "tests/test_leaf_lazy.py", "tests/test_via_facade.py"],
            )

            orig = os.getcwd()
            os.chdir(root)
            try:
                selected = select_pr_tests.select_tests(["src/workro/leaf.py"])
            finally:
                os.chdir(orig)
            self.assertEqual(
                selected,
                {"tests/test_leaf.py", "tests/test_leaf_lazy.py", "tests/test_via_facade.py"},
            )

    def test_cross_test_imports_select_dependent_tests_when_base_test_edited(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            _write_tree(root, {
                "src/workro/__init__.py": "",
                "tests/__init__.py": "",
                "tests/test_base.py": "SHARED = 1\n",
                "tests/test_child_top.py": "from tests.test_base import SHARED\n",
                "tests/test_child_lazy.py": (
                    "def test_it():\n"
                    "    from tests import test_base\n"
                    "    assert test_base.SHARED == 1\n"
                ),
                "tests/test_grandchild.py": "from tests import test_child_top\n",
                "tests/test_unrelated.py": "VALUE = 2\n",
            })

            self.assertTrue(select_pr_tests._is_dependency_seed(Path("tests/test_base.py")))
            deps = select_pr_tests.module_dependents(["tests/test_base.py"], root)
            self.assertEqual(
                deps,
                [
                    "tests/test_child_lazy.py",
                    "tests/test_child_top.py",
                    "tests/test_grandchild.py",
                ],
            )
            self.assertEqual(select_pr_tests.module_dependents(["tests/test_unrelated.py"], root), [])

            orig = os.getcwd()
            os.chdir(root)
            try:
                selected = select_pr_tests.select_tests(["tests/test_base.py"])
            finally:
                os.chdir(orig)
            self.assertEqual(
                selected,
                {
                    "tests/test_base.py",
                    "tests/test_child_lazy.py",
                    "tests/test_child_top.py",
                    "tests/test_grandchild.py",
                },
            )

    def test_real_repo_blast_radius_and_workro_run_cross_test_dependents(self):
        orig = os.getcwd()
        os.chdir(ROOT)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cache_path = Path(os.path.realpath(tmp)) / "graph.json"
                with mock.patch.dict(os.environ, {"WORKRO_SELECT_GRAPH": str(cache_path)}, clear=False):
                    # 1) cursor_cloud.py no longer explodes into ~266 tests / test_s1b_go.py.
                    cursor_sel = select_pr_tests.select_tests(["src/workro/cursor_cloud.py"])
                    self.assertTrue({"tests/test_cursor_cloud.py", "tests/test_claude_cloud.py"} <= cursor_sel)
                    self.assertLessEqual(len(cursor_sel), 45, f"cursor_cloud blast radius too large: {len(cursor_sel)}")
                    self.assertNotIn(SPLIT_FILE, cursor_sel)

                    # 2) Facade re-exports (accept_core -> accept, exec_local_worker -> exec_local,
                    #    scheduler_graph -> scheduler) still pull in their facade tests.
                    accept_deps = set(select_pr_tests.module_dependents(["src/workro/accept_core.py"], ROOT))
                    self.assertIn("tests/test_accept.py", accept_deps)
                    exec_deps = set(select_pr_tests.module_dependents(["src/workro/exec_local_worker.py"], ROOT))
                    self.assertIn("tests/test_exec_local.py", exec_deps)
                    sched_deps = set(select_pr_tests.module_dependents(["src/workro/scheduler_graph.py"], ROOT))
                    self.assertIn("tests/test_scheduler.py", sched_deps)

                    # 3) Median blast radius across all src/workro/*.py is sharply reduced.
                    src_files = sorted(
                        p.relative_to(ROOT).as_posix()
                        for p in (ROOT / "src/workro").rglob("*.py")
                        if p.is_file() and p.name != "__init__.py"
                    )
                    counts = [len(select_pr_tests.module_dependents([f], ROOT)) for f in src_files]
                    counts.sort()
                    median = counts[len(counts) // 2]
                    over_200 = sum(1 for c in counts if c >= 200)
                    self.assertLessEqual(median, 30, f"median module_dependents too high: {median}")
                    self.assertEqual(over_200, 0, f"unexpected modules with >=200 dependents: {over_200}")

                    # 4) Editing shared test helper _helpers_workro_run.py selects its dependent tests,
                    #    while editing test_workro_run.py itself no longer drags in 25+ suites.
                    wr_helper = "tests/_helpers_workro_run.py"
                    wr_helper_deps = set(select_pr_tests.module_dependents([wr_helper], ROOT))
                    self.assertGreaterEqual(
                        len(wr_helper_deps), 25,
                        f"expected >=25 _helpers_workro_run dependents, got {len(wr_helper_deps)}",
                    )
                    self.assertIn(SERIAL_FILE, wr_helper_deps)
                    self.assertIn(SPLIT_FILE, wr_helper_deps)
                    self.assertIn("tests/test_early_ci.py", wr_helper_deps)
                    self.assertIn("tests/test_automerge.py", wr_helper_deps)
                    self.assertEqual(select_pr_tests.module_dependents([SERIAL_FILE], ROOT), [])
        finally:
            os.chdir(orig)

    def test_graph_cache_rejects_stale_v1_format_and_rebuilds_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp)) / "repo"
            root.mkdir()
            _write_tree(root, {
                "src/workro/__init__.py": "",
                "src/workro/leaf.py": "X = 1\n",
                "tests/__init__.py": "",
                "tests/test_leaf.py": "from workro import leaf\n",
            })
            cache_file = Path(os.path.realpath(tmp)) / "graph.json"
            # Write a legacy v1 payload that lacks split facade/test graphs.
            cache_file.write_text(
                json.dumps({"version": 1, "root": str(root), "files": {}, "reverse_deps": {}}),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"WORKRO_SELECT_GRAPH": str(cache_file)}, clear=False):
                deps = select_pr_tests.module_dependents(["src/workro/leaf.py"], root)
            self.assertEqual(deps, ["tests/test_leaf.py"])
            rebuilt = json.loads(cache_file.read_text(encoding="utf-8"))
            self.assertGreaterEqual(rebuilt["version"], 2)


class MergeGateShardSkewTests(MergeGateFixture):
    def _plan_checkout(self, *, part_count=8):
        plan_path = self.repo.parent / f"plan-{part_count}.json"
        env = {
            **self.env,
            "WORKRO_GATE_MODE": "plan",
            "WORKRO_GATE_CHECKOUT": "1",
            "WORKRO_GATE_PART_COUNT": str(part_count),
            "WORKRO_GATE_PLAN": str(plan_path),
            "WORKRO_GATE_RUN_ID": "593",
            "WORKRO_GATE_RUN_ATTEMPT": "1",
            "WORKRO_GATE_STARTED_AT": "1700000000",
        }
        del env["WORKRO_GATE_RECORD"]
        res = subprocess.run(
            ["bash", str(GATE)],
            cwd=self.repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        return json.loads(plan_path.read_text(encoding="utf-8"))

    def test_heavy_files_including_test_cli_have_explicit_weights(self):
        weights = _read_gate_weights()
        self.assertIn("tests/test_cli.py", weights)
        self.assertGreaterEqual(weights["tests/test_cli.py"], 30)
        self.assertIn("tests/test_boundary.py", weights)
        self.assertGreaterEqual(weights["tests/test_boundary.py"], 5)

    def test_unweighted_fast_file_with_many_cases_does_not_outweigh_heavy_files(self):
        self.git("checkout", "-q", "--detach", self.base)
        (self.repo / "tests").mkdir(exist_ok=True)
        # 150 fast tests in an unweighted file must NOT weigh 150s and outweigh 50-116s heavy files.
        (self.repo / "tests/test_many_fast.py").write_text(
            "".join(f"def test_fast_{i}():\n    pass\n" for i in range(150)),
            encoding="utf-8",
        )
        for rel in (
            "tests/test_s9_slot_hold.py",
            "tests/test_s9_peer_writer.py",
            "tests/test_rework_claude_first.py",
            "tests/test_cloud_review_delivery.py",
            "tests/test_rework_seat_wait.py",
            "tests/test_workro_run_datalevel.py",
            "tests/test_cli.py",
        ):
            (self.repo / rel).write_text("def test_one():\n    pass\n", encoding="utf-8")
        (self.repo / SERIAL_FILE).write_text("def test_serial_one():\n    pass\n", encoding="utf-8")
        self.git("add", "--", "tests")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture", "commit", "-qm", "fast vs heavy")

        plan = self._plan_checkout(part_count=8)
        # test_many_fast.py should share a shard with the lighter serial case (or lightest heavy file),
        # never take part 0/2 ahead of test_s9_slot_hold.py (116s).
        slot_part = next(p["index"] for p in plan["parts"] if "tests/test_s9_slot_hold.py" in p["files"])
        fast_part = next(p["index"] for p in plan["parts"] if "tests/test_many_fast.py" in p["files"])
        # Because test_many_fast.py weighs ~23-38s (not 150s), it lands alongside the 5s serial case
        # rather than displacing heavy files from empty shards.
        self.assertNotEqual(slot_part, fast_part)
        self.assertTrue(
            plan["parts"][fast_part]["cases"],
            f"expected unweighted fast file to pack with serial case, got parts={plan['parts']}",
        )

    def test_full_repo_eight_shard_packing_is_balanced(self):
        weights = _read_gate_weights()
        self.git("checkout", "-q", "--detach", self.base)
        (self.repo / "tests").mkdir(exist_ok=True)
        # Mirror exact real test case counts across the entire repository.
        for path in sorted((ROOT / "tests").rglob("test_*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if rel in (SPLIT_FILE, SERIAL_FILE):
                (self.repo / rel).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            count = 0

            def walk(body):
                nonlocal count
                for node in body:
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                        count += 1
                    elif isinstance(node, ast.ClassDef):
                        bases = {
                            b.id if isinstance(b, ast.Name) else getattr(b, "attr", None)
                            for b in node.bases
                        }
                        if node.name.startswith("Test") or bases.intersection({"TestCase", "IsolatedAsyncioTestCase"}):
                            walk(node.body)

            walk(tree.body)
            if count > 0:
                target = self.repo / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(
                    "".join(f"def test_c_{i}():\n    pass\n" for i in range(count)),
                    encoding="utf-8",
                )

        self.git("add", "--", "tests")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture", "commit", "-qm", "full repo mirror")

        plan = self._plan_checkout(part_count=8)
        self.assertEqual(plan["part_count"], 8)
        # Evaluate shard weights with realistic seconds (measured table + 0.15s/case fallback).
        defaults = {SPLIT_FILE: 30, SERIAL_FILE: 5}
        shard_secs = []
        for part in plan["parts"]:
            total = 0.0
            for nid in part["cases"]:
                fpath = nid.split("::", 1)[0]
                total += weights.get(nid, defaults.get(fpath, 0.15))
            for fpath in part["files"]:
                total += weights.get(fpath, max(1, math.ceil(plan["files"][fpath] * 0.15)))
            shard_secs.append(total)

        ratio = max(shard_secs) / min(shard_secs)
        self.assertLessEqual(ratio, 1.15, f"8-shard estimated seconds skew too high ({ratio:.3f}): {shard_secs}")


class WorkflowSpeedupTests(unittest.TestCase):
    def test_ci_workflow_caches_pip_wheels_and_passes_boundary_checks(self):
        self.assertEqual([], check_ci_workflow(ROOT))
        text = CI_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("uses: actions/cache@v4", text)
        self.assertIn("~/.cache/pip", text)
        self.assertIn("hashFiles('.github/workflows/ci.yml')", text)
        # Required branch protection check names remain exact.
        self.assertIn("name: test (${{ matrix.label }}, py${{ matrix.python-version }})", text)

    def test_merge_gate_workflow_caches_pip_and_uses_blobless_partial_clone(self):
        text = MERGE_GATE_WORKFLOW.read_text(encoding="utf-8")
        lines = _prepare_yaml_lines(text)
        jobs = yaml_children(lines, "jobs")

        for name in ("plan", "part", "join"):
            with self.subTest(job=name):
                jlines = job_lines(MERGE_GATE_WORKFLOW, name)
                self.assertIn("fetch-depth: 0", jlines)
                self.assertIn("filter: blob:none", jlines)
                steps = _parse_yaml_mapping_sequence(yaml_children(yaml_children(jobs, name), "steps"))
                uses = [use for step in steps for use in step.get("uses", [])]
                if name == "join":
                    self.assertNotIn("actions/cache@v4", uses)
                else:
                    self.assertIn("actions/cache@v4", uses)

        self.assertEqual(text.count('git fetch --no-tags --filter=blob:none origin "$BASE_SHA" "${heads[@]}"'), 3)

    def test_merge_gate_runs_cleanly_on_blobless_partial_clone(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(os.path.realpath(tmp))
            origin = base_dir / "origin.git"
            seed = base_dir / "seed"
            clone = base_dir / "clone"
            tools = base_dir / "bin"
            tools.mkdir()
            # Minimal python stub that handles pytest collect/run and leak_scan cleanly.
            from tests.test_merge_gate import STUB
            stub = tools / "python"
            stub.write_text(f"#!{sys.executable}\n{STUB}", encoding="utf-8")
            stub.chmod(0o755)
            (tools / "python3").symlink_to(stub.name)

            env = {
                "PATH": f"{tools}{os.pathsep}{os.defpath}",
                "HOME": str(base_dir),
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
                "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
                "REAL_PYTHON": sys.executable,
                "PHASE_LOG": str(base_dir / "phases"),
            }
            ident = ("-c", "user.name=Fixture", "-c", "user.email=fixture")

            subprocess.run(["git", "init", "-q", "--bare", str(origin)], env=env, check=True)
            subprocess.run(["git", "-C", str(origin), "config", "uploadpack.allowFilter", "true"], env=env, check=True)
            subprocess.run(["git", "-C", str(origin), "config", "uploadpack.allowAnySHA1InWant", "true"], env=env, check=True)

            subprocess.run(["git", "clone", "-q", str(origin), str(seed)], env=env, check=True)
            (seed / "tests").mkdir()
            (seed / "tests/test_alpha.py").write_text("def test_alpha():\n    pass\n", encoding="utf-8")
            (seed / SERIAL_FILE).write_text("# two synthetic cases\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(seed), "add", "-A"], env=env, check=True)
            subprocess.run(["git", "-C", str(seed), *ident, "commit", "-qm", "base"], env=env, check=True)
            base_sha = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], env=env, text=True).strip()
            subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "HEAD:refs/heads/main"], env=env, check=True)

            subprocess.run(["git", "-C", str(seed), "checkout", "-q", "-b", "feature", base_sha], env=env, check=True)
            (seed / "tests/test_beta.py").write_text("def test_beta():\n    pass\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(seed), "add", "-A"], env=env, check=True)
            subprocess.run(["git", "-C", str(seed), *ident, "commit", "-qm", "feature"], env=env, check=True)
            head_sha = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], env=env, text=True).strip()
            subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "HEAD:refs/heads/feature"], env=env, check=True)

            # Clone with --filter=blob:none + fetch with --filter=blob:none just like merge-gate.yml.
            subprocess.run(
                ["git", "clone", "-q", "--filter=blob:none", f"file://{origin}", str(clone)],
                env=env,
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(clone), "fetch", "-q", "--no-tags", "--filter=blob:none", "origin", base_sha, head_sha],
                env=env,
                check=True,
            )

            plan_path = base_dir / "plan.json"
            results_dir = base_dir / "results"
            record_path = base_dir / "record"
            common = {
                **env,
                "WORKRO_GATE_PLAN": str(plan_path),
                "WORKRO_GATE_RUN_ID": "593",
                "WORKRO_GATE_RUN_ATTEMPT": "1",
                "WORKRO_GATE_STARTED_AT": "1700000000",
                "WORKRO_GATE_RESULTS": str(results_dir),
            }
            p_res = subprocess.run(
                ["bash", str(GATE), base_sha, head_sha],
                cwd=clone,
                env={**common, "WORKRO_GATE_MODE": "plan"},
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(p_res.returncode, 0, p_res.stderr + p_res.stdout)
            for idx in range(8):
                r = subprocess.run(
                    ["bash", str(GATE), base_sha, head_sha],
                    cwd=clone,
                    env={**common, "WORKRO_GATE_MODE": "part", "WORKRO_GATE_PART": str(idx)},
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            j_res = subprocess.run(
                ["bash", str(GATE), base_sha, head_sha],
                cwd=clone,
                env={**common, "WORKRO_GATE_MODE": "join", "WORKRO_GATE_RECORD": str(record_path)},
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(j_res.returncode, 0, j_res.stderr + j_res.stdout)
            self.assertIn("leak=0", record_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
