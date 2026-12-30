"""Regression tests for Item 577 Card c9c (D6-05/06):
- 8-shard CI weight balance and unified long_load + load packing in scripts/ci/merge_gate.sh;
- Single-pass AST selection and validated graph reuse in scripts/ci/select_pr_tests.py & ci.yml;
- Narrowed py3.12 green + py3.9 failure log reading in src/workro/red_ci.py without spurious rerun.
"""
from __future__ import annotations

import ast
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from scripts.ci import select_pr_tests
from tests.test_merge_gate import MergeGateFixture
from tests.test_red_ci import (
    FLAG,
    GREEN,
    PR,
    RED,
    TIP,
    FakeHosted,
    accepted_result,
    check_run,
    pytest_log,
    required_run,
)
from workro import red_ci, ship


ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts/ci/merge_gate.sh"
CI_WORKFLOW = ROOT / ".github/workflows/ci.yml"
SERIAL_FILE = "tests/test_workro_run.py"
SPLIT_FILE = "tests/test_s1b_go.py"
REGATE_FILE = "tests/test_w4_regate.py"


def _read_gate_weights():
    text = GATE.read_text(encoding="utf-8")
    table = text.split("# gate-weights: start\n", 1)[1].split("# gate-weights: end\n", 1)[0]
    weights = {}
    for line in table.splitlines():
        match = re.fullmatch(r"# weight (tests/\S+\.py(?:::\S+)?) ([1-9][0-9]*)", line)
        assert match is not None, line
        weights[match[1]] = int(match[2])
    return weights


def _collect_ast_nodes(root: Path, rel_paths=None):
    nodes = []
    files = (
        [root / rel for rel in sorted(set(rel_paths))]
        if rel_paths is not None
        else sorted((root / "tests").rglob("test_*.py"))
    )
    for path in files:
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))

        def walk(body, parent):
            for node in body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                    nodes.append(f"{parent}::{node.name}")
                elif isinstance(node, ast.ClassDef):
                    bases = {
                        base.id if isinstance(base, ast.Name) else getattr(base, "attr", None)
                        for base in node.bases
                    }
                    if node.name.startswith("Test") or bases.intersection({"TestCase", "IsolatedAsyncioTestCase"}):
                        walk(node.body, f"{parent}::{node.name}")

        walk(tree.body, rel)
    return sorted(set(nodes))


def _shard_weight(part, plan_files, weights):
    defaults = {SPLIT_FILE: 30, SERIAL_FILE: 5}
    total = 0
    for node_id in part["cases"]:
        path = node_id.split("::", 1)[0]
        if path in defaults:
            total += weights.get(node_id, defaults[path])
        else:
            total += 1
    for path in part["files"]:
        total += weights.get(path, plan_files[path])
    return total


class ShardBalanceTests(MergeGateFixture):
    def _plan_with_real_gate(self, *, part_count=8):
        plan_path = self.repo.parent / f"plan-{part_count}.json"
        env = {
            **self.env,
            "WORKRO_GATE_MODE": "plan",
            "WORKRO_GATE_CHECKOUT": "1",
            "WORKRO_GATE_PART_COUNT": str(part_count),
            "WORKRO_GATE_PLAN": str(plan_path),
            "WORKRO_GATE_RUN_ID": "577",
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

    def test_heavy_slow_files_have_explicit_weights_in_gate_table(self):
        weights = _read_gate_weights()
        required_heavy = (
            "tests/test_cloud_review_delivery.py",
            "tests/test_workro_run_datalevel.py",
            "tests/test_rework_claude_first.py",
            "tests/test_rework_seat_wait.py",
            "tests/test_s9_intake_split.py",
            "tests/test_w4_regate.py",
            "tests/test_s9_rework_family.py",
            "tests/test_s9_peer_writer.py",
            "tests/test_s9_slot_hold.py",
        )
        for rel in required_heavy:
            with self.subTest(file=rel):
                self.assertTrue((ROOT / rel).is_file(), f"missing test file {rel}")
                self.assertIn(rel, weights)
                self.assertGreaterEqual(weights[rel], 50)

    def test_eight_shard_plan_balances_heavy_files_and_unifies_long_and_file_load(self):
        weights = _read_gate_weights()
        self.git("checkout", "-q", "--detach", self.base)
        (self.repo / "tests").mkdir(exist_ok=True)
        # Copy real split/serial test modules so real case weights apply.
        for rel in (SPLIT_FILE, SERIAL_FILE):
            (self.repo / rel).write_text((ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8")

        heavy_files = (
            "tests/test_s9_vm_writer_e2e.py",
            "tests/test_red_verify_rework.py",
            "tests/test_s9_rework_family.py",
            "tests/test_early_ci.py",
            "tests/test_keyless_entry.py",
            "tests/test_w4_regate.py",
            "tests/test_s9_review_leg_deadline.py",
            "tests/test_s9_g1_push.py",
            "tests/test_s9_slot_hold.py",
            "tests/test_workro_run_intake.py",
            "tests/test_s9_peer_writer.py",
            "tests/test_entry_sweep.py",
            "tests/test_rework_claude_first.py",
            "tests/test_cloud_review_delivery.py",
            "tests/test_rework_seat_wait.py",
            "tests/test_s9_intake_split.py",
            "tests/test_workro_run_datalevel.py",
        )
        for rel in heavy_files:
            (self.repo / rel).write_text("def test_case():\n    pass\n", encoding="utf-8")
        for idx in range(24):
            (self.repo / f"tests/test_small_{idx:02d}.py").write_text(
                "".join(f"def test_case_{n}():\n    pass\n" for n in range(10)),
                encoding="utf-8",
            )
        self.git("add", "--", "tests")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture", "commit", "-qm", "heavy 8-shard")

        plan = self._plan_with_real_gate(part_count=8)
        self.assertEqual(plan["part_count"], 8)

        shard_weights = [_shard_weight(part, plan["files"], weights) for part in plan["parts"]]
        ratio = max(shard_weights) / min(shard_weights)
        self.assertLessEqual(
            ratio,
            1.15,
            f"8-shard weight skew too high ({ratio:.3f}): {shard_weights}",
        )

        # Known heavy whole files must be spread across all 8 shards, never concentrated.
        heavy_set = set(heavy_files)
        heavy_per_shard = [len(heavy_set.intersection(part["files"])) for part in plan["parts"]]
        self.assertGreaterEqual(min(heavy_per_shard), 1, heavy_per_shard)
        self.assertLessEqual(max(heavy_per_shard), 4, heavy_per_shard)
        # w4_regate stays pinned on the leak shard (index 2).
        self.assertIn(REGATE_FILE, plan["parts"][2]["files"])

    def test_pack_unifies_long_load_and_file_load_when_long_cases_are_skewed(self):
        weights = _read_gate_weights()
        self.git("checkout", "-q", "--detach", self.base)
        (self.repo / "tests").mkdir(exist_ok=True)
        # Create one heavy split case (lands on part 0) + 1 serial case (lands on part 1),
        # leaving parts 2..7 with zero long_load; heavy whole files must go to the lighter
        # shards first instead of piling onto part 0.
        (self.repo / SPLIT_FILE).write_text(
            "import unittest\nclass GoEndToEndTests(unittest.TestCase):\n"
            "    def test_engine_pin_kill_resume_refusals_and_old_journals(self): pass\n"
            "    def test_gowave_fanout_fanin(self): pass\n",
            encoding="utf-8",
        )
        (self.repo / SERIAL_FILE).write_text(
            "import unittest\nclass ChinesePrBodyTests(unittest.TestCase):\n"
            "    def test_exact_body_bytes_and_leading_dash_on_remote_and_local_paths(self): pass\n",
            encoding="utf-8",
        )
        for rel in (
            "tests/test_cloud_review_delivery.py",
            "tests/test_workro_run_datalevel.py",
            "tests/test_rework_claude_first.py",
            "tests/test_s9_peer_writer.py",
            "tests/test_s9_slot_hold.py",
            "tests/test_rework_seat_wait.py",
        ):
            (self.repo / rel).write_text("def test_case():\n    pass\n", encoding="utf-8")
        self.git("add", "--", "tests")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture", "commit", "-qm", "skew check")

        plan = self._plan_with_real_gate(part_count=8)
        shard_weights = [_shard_weight(part, plan["files"], weights) for part in plan["parts"]]
        # Every shard gets a single heavy unit (76s/74s split cases on parts 0..1, 24s serial +
        # 50s datalevel on part 2 = 74s, and 55s..116s whole files on parts 3..7): optimal max=116.
        self.assertEqual(plan["parts"][0]["files"], [], plan["parts"][0])
        self.assertEqual(plan["parts"][1]["files"], [], plan["parts"][1])
        self.assertEqual(plan["parts"][2]["files"], ["tests/test_workro_run_datalevel.py"], plan["parts"][2])
        self.assertEqual(max(shard_weights), 116, shard_weights)
        self.assertEqual(min(shard_weights), 55, shard_weights)


class SinglePassAstSelectionTests(unittest.TestCase):
    def _build_fixture_repo(self, root: Path):
        files = {
            "src/workro/__init__.py": "",
            "src/workro/core.py": "VALUE = 1\n",
            "src/workro/facade.py": "from .core import VALUE\n",
            "src/workro/other.py": "OTHER = 2\n",
            "scripts/ci/helper_tool.py": "TOOL = 3\n",
            "tests/__init__.py": "",
            "tests/_shared_helper.py": "from workro import facade\n",
            "tests/test_direct.py": "from workro import core\n",
            "tests/test_via_helper.py": "from tests import _shared_helper\n",
            "tests/test_string_ref.py": 'REF = "src/workro/core.py"\n',
            "tests/test_unrelated_other.py": "from workro import other\n",
        }
        for idx in range(16):
            files[f"tests/test_extra_{idx:02d}.py"] = f"VALUE = {idx}\n"
        for rel, content in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        return files

    def test_single_pass_select_tests_matches_reference_with_half_the_ast_parses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            files = self._build_fixture_repo(root)
            total_py = len(files)
            expected = {
                "tests/test_direct.py",
                "tests/test_via_helper.py",
                "tests/test_string_ref.py",
            }
            orig_cwd = os.getcwd()
            os.chdir(root)
            try:
                with mock.patch.dict(os.environ, {"WORKRO_SELECT_GRAPH": ""}, clear=False):
                    parsed_files = []
                    real_parse = ast.parse

                    def counting_parse(source, filename="<unknown>", *args, **kwargs):
                        parsed_files.append(Path(os.path.realpath(filename)))
                        return real_parse(source, filename=filename, *args, **kwargs)

                    with mock.patch.object(select_pr_tests.ast, "parse", side_effect=counting_parse):
                        selected = select_pr_tests.select_tests(["src/workro/core.py"])

                    self.assertEqual(selected, expected)
                    # Every Python file is parsed at most once (no second scan of tests/ in references()).
                    self.assertEqual(len(parsed_files), len(set(parsed_files)))
                    self.assertEqual(len(parsed_files), total_py)

                    # Compare against uncached two-pass parse count (module_dependents + references per test).
                    uncached_parses = []

                    def uncached_parse(source, filename="<unknown>", *args, **kwargs):
                        uncached_parses.append(filename)
                        return real_parse(source, filename=filename, *args, **kwargs)

                    with mock.patch.object(select_pr_tests.ast, "parse", side_effect=uncached_parse):
                        deps = set(select_pr_tests.module_dependents(["src/workro/core.py"], root))
                        mod_re = re.compile(r"(?<![\w.])(?:workro\.core)(?![\w-])")
                        file_re = re.compile(r"(?<![\w.-])(?:core\.py|src/workro/core\.py)(?![\w.-])")
                        ref_hits = set(deps)
                        for test in Path("tests").rglob("*.py"):
                            if select_pr_tests.is_test(test) and test.as_posix() not in ref_hits:
                                if select_pr_tests.references(test, mod_re, file_re):
                                    ref_hits.add(test.as_posix())

                    self.assertEqual(selected, ref_hits)
                    self.assertLessEqual(len(parsed_files), len(uncached_parses) * 0.65)
            finally:
                os.chdir(orig_cwd)

    def test_graph_cache_avoids_second_ast_scan_and_invalidates_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp)) / "repo"
            root.mkdir()
            self._build_fixture_repo(root)
            cache_file = Path(os.path.realpath(tmp)) / "pr-select-graph.json"
            orig_cwd = os.getcwd()
            os.chdir(root)
            try:
                with mock.patch.dict(os.environ, {"WORKRO_SELECT_GRAPH": str(cache_file)}, clear=False):
                    real_parse = ast.parse
                    with mock.patch.object(select_pr_tests.ast, "parse", wraps=real_parse) as first_spy:
                        first_sel = select_pr_tests.select_tests(["src/workro/core.py"])
                    self.assertGreater(first_spy.call_count, 0)
                    self.assertTrue(cache_file.is_file())

                    # Second call (matching changed_paths.py -> select_pr_tests.module_dependents)
                    # reuses the validated graph cache with zero AST parses.
                    with mock.patch.object(select_pr_tests.ast, "parse", wraps=real_parse) as second_spy:
                        deps = select_pr_tests.module_dependents(["src/workro/core.py"], root)
                    self.assertEqual(second_spy.call_count, 0)
                    self.assertEqual(deps, ["tests/test_direct.py", "tests/test_via_helper.py"])
                    self.assertEqual(
                        first_sel,
                        {"tests/test_direct.py", "tests/test_via_helper.py", "tests/test_string_ref.py"},
                    )

                    # Mutating a test file invalidates the cache (fail-closed fingerprint check).
                    target = root / "tests/test_extra_00.py"
                    target.write_text("from workro import core\nVALUE = 999\n", encoding="utf-8")
                    with mock.patch.object(select_pr_tests.ast, "parse", wraps=real_parse) as third_spy:
                        updated_deps = select_pr_tests.module_dependents(["src/workro/core.py"], root)
                    self.assertGreater(third_spy.call_count, 0)
                    self.assertIn("tests/test_extra_00.py", updated_deps)

                    # Corrupt JSON cache is ignored safely and rebuilt cleanly.
                    cache_file.write_text("{corrupt", encoding="utf-8")
                    with mock.patch.object(select_pr_tests.ast, "parse", wraps=real_parse) as fourth_spy:
                        rebuilt = select_pr_tests.module_dependents(["src/workro/core.py"], root)
                    self.assertGreater(fourth_spy.call_count, 0)
                    self.assertEqual(rebuilt, updated_deps)

                    # Symlink at cache path is never followed or overwritten.
                    outside = Path(os.path.realpath(tmp)) / "outside.txt"
                    outside.write_text("keep-me", encoding="utf-8")
                    cache_file.unlink()
                    os.symlink(str(outside), str(cache_file))
                    rebuilt2 = select_pr_tests.module_dependents(["src/workro/core.py"], root)
                    self.assertEqual(rebuilt2, updated_deps)
                    self.assertEqual(outside.read_text(encoding="utf-8"), "keep-me")
            finally:
                os.chdir(orig_cwd)

    def test_ci_workflow_exports_select_graph_cache_in_pr_plan(self):
        workflow = CI_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn('export WORKRO_SELECT_GRAPH="$RUNNER_TEMP/pr-select-graph.json"', workflow)
        self.assertLess(
            workflow.index('export WORKRO_SELECT_GRAPH="$RUNNER_TEMP/pr-select-graph.json"'),
            workflow.index("python scripts/ci/select_pr_tests.py --runner-os Linux"),
        )


class RedCiNarrowedPy312Tests(unittest.TestCase):
    def setUp(self):
        self.hosted = FakeHosted()
        self.result = accepted_result()
        self.now = 0.0
        self.sleeps = []
        self.logs = {}
        self.reads = []
        self.stderr = io.StringIO()
        for patcher in (
            mock.patch.object(red_ci, "time", mock.Mock(monotonic=lambda: self.now, sleep=self._sleep)),
            mock.patch.object(ship, "read_command", self._read_command),
            mock.patch("sys.stderr", self.stderr),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def _read_command(self, argv, reason, *, env):
        job_id = int(argv[2].split("/")[-2])
        flags = tuple(argv[5:])
        self.reads.append((job_id, flags))
        log = self.logs[job_id]
        if isinstance(log, BaseException):
            raise log
        return log

    def _narrowed_contexts(self, *, failed_part=3, py312_status="COMPLETED", py312_conclusion="SUCCESS"):
        contexts = [
            required_run(101, "FAILURE"),
            {
                "__typename": "CheckRun",
                "name": "test (ubuntu-latest, py3.12)",
                "status": py312_status,
                "conclusion": py312_conclusion,
                "isRequired": True,
                "databaseId": 102,
            },
            {
                "__typename": "CheckRun",
                "name": "part (py3.12, 0)",
                "status": py312_status,
                "conclusion": py312_conclusion,
                "isRequired": False,
                "databaseId": 300,
            },
        ]
        for idx in range(8):
            contexts.append(
                check_run(
                    200 + idx,
                    "FAILURE" if idx == failed_part else "SUCCESS",
                    name=f"part (py3.9, {idx})",
                )
            )
        return contexts

    def test_narrowed_py312_green_reads_py39_failure_log_without_rerun(self):
        self.hosted.contexts = self._narrowed_contexts(failed_part=3)
        self.logs = {
            101: "CI FAIL: part job did not succeed (part=failure)\n",
            203: pytest_log("test_untouched_regression"),
        }
        decision = red_ci.settle(self.hosted, PR, self.result)
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason, "verify_failed")
        self.assertEqual(self.hosted.reruns, 0)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(self.hosted.asked, 1)
        self.assertEqual(self.reads, [(101, FLAG), (203, FLAG)])
        self.assertEqual(
            decision.decision["verify_failure_summary"]["lines"],
            ["FAILED tests/test_mod.py::test_untouched_regression - AssertionError"],
        )

    def test_narrowed_py312_with_unnamed_py39_failure_still_requests_one_rerun(self):
        self.hosted.contexts = self._narrowed_contexts(failed_part=3)
        self.hosted.answers = [RED, RED, GREEN]
        self.logs = {
            101: "CI FAIL: part job did not succeed (part=failure)\n",
            203: "runner lost connection before pytest summary\n",
        }
        res = red_ci.settle(self.hosted, PR, self.result)
        self.assertIs(res, self.result)
        self.assertEqual(self.hosted.reruns, 1)
        self.assertEqual(self.reads, [(101, FLAG), (203, FLAG)])

    def test_non_narrowed_equal_part_counts_still_require_rerun(self):
        for part_count in (1, 8):
            with self.subTest(part_count=part_count):
                self.hosted = FakeHosted()
                self.hosted.answers = [RED, GREEN]
                self.sleeps, self.reads, self.now = [], [], 0.0
                contexts = [
                    required_run(101, "FAILURE"),
                    check_run(102, "SUCCESS", required=True, name="test (ubuntu-latest, py3.12)"),
                ]
                for idx in range(part_count):
                    contexts.append(
                        check_run(200 + idx, "FAILURE" if idx == 0 else "SUCCESS", name=f"part (py3.9, {idx})")
                    )
                    contexts.append(check_run(300 + idx, "SUCCESS", name=f"part (py3.12, {idx})"))
                self.hosted.contexts = contexts
                self.logs = {101: "join failed\n", 200: pytest_log("test_flake")}
                res = red_ci.settle(self.hosted, PR, self.result)
                self.assertIs(res, self.result)
                self.assertEqual(self.hosted.reruns, 1)
                self.assertEqual(self.reads, [])

    def test_narrowed_py312_not_completed_or_not_success_stays_fail_closed(self):
        for status, conclusion in (("IN_PROGRESS", None), ("COMPLETED", "CANCELLED")):
            with self.subTest(status=status, conclusion=conclusion):
                self.hosted = FakeHosted()
                self.hosted.answers = [RED, GREEN]
                self.sleeps, self.reads, self.now = [], [], 0.0
                self.hosted.contexts = self._narrowed_contexts(
                    failed_part=3,
                    py312_status=status,
                    py312_conclusion=conclusion,
                )
                self.logs = {101: "join failed\n", 203: pytest_log("test_untouched")}
                res = red_ci.settle(self.hosted, PR, self.result)
                self.assertIs(res, self.result)
                self.assertEqual(self.hosted.reruns, 1)
                self.assertEqual(self.reads, [])

    def test_narrowed_py312_log_arriving_at_deadline_changes_nothing(self):
        def slow_log(*args, **kwargs):
            self.now += 30
            return self._read_command(*args, **kwargs)

        self.hosted.contexts = self._narrowed_contexts(failed_part=3)
        self.hosted.answers = [None] * 89 + [RED]
        self.logs = {101: "join failed\n", 203: pytest_log("test_late")}
        with mock.patch.object(ship, "read_command", slow_log):
            res = red_ci.settle(self.hosted, PR, self.result)
        self.assertIs(res, self.result)
        self.assertEqual(self.hosted.reruns, 0)
        self.assertEqual(self.now, 2700)


if __name__ == "__main__":
    unittest.main()
