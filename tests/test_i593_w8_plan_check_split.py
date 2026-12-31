"""Regression tests for Item 593 Wave 8 Card W8-3: plan_check split into plan_batch and plan_ci.

Verifies:
1. All 6 import-order permutations across plan_batch, plan_ci, and plan_check succeed with zero circular imports.
2. Python 3.9 stdlib-only top-level imports and acyclic layering for plan_batch and plan_ci.
3. 100% symbol re-export identity on workro.plan_check pointing to canonical implementations in plan_batch / plan_ci.
4. Monkeypatch facade parity: patching workro.plan_check attributes takes effect inside plan_batch and plan_ci.
5. Line-count regression guard confirming src/workro/plan_check.py shrunk substantially (< 1,250 lines).
"""

from __future__ import annotations

import ast
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor
import io
import itertools
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

from workro import plan_batch, plan_check, plan_ci
from workro.ledger import Ledger

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
WORKRO_DIR = SRC_DIR / "workro"
PLAN_CHECK_PATH = WORKRO_DIR / "plan_check.py"
PLAN_BATCH_PATH = WORKRO_DIR / "plan_batch.py"
PLAN_CI_PATH = WORKRO_DIR / "plan_ci.py"

_PRE_SPLIT_PLAN_CHECK_LOC = 2145
_MAX_POST_SPLIT_PLAN_CHECK_LOC = 1250

_PLAN_BATCH_SYMBOLS = (
    "_MANIFEST_NODE_RE",
    "_decide_entry_data_level",
    "_effective_spec_cli_level",
    "_existing_run_handover_level",
    "_manifest_batches",
    "_manifest_metadata",
    "_read_run_metadata",
    "decide_run_data_level",
    "declared_node_order",
    "drive_dependency_batch",
    "git_remote_opts",
    "import_dependency_base",
    "manifest_node_batch",
    "pin_task_base",
    "preflight_batch_data_levels",
    "preflight_checkout",
    "prepare_dependency_batch",
    "record_manifest_nodes",
    "record_task_base",
    "resolve_remote_tip",
    "run_task_specs",
    "state_dir",
)

_PLAN_CI_SYMBOLS = (
    "DEFAULT_GH_CMD_TIMEOUT_S",
    "DEFAULT_PR_CI_POLL_S",
    "DEFAULT_PR_CI_WAIT_S",
    "_GH_RUN_JSON_FIELDS",
    "_PASSING_CI_CONCLUSIONS",
    "_PR_CI_SHA_RE",
    "_PR_POS_INT_RE",
    "_is_valid_ci_run_id",
    "_parse_ci_pr_number",
    "_parse_ci_ts",
    "_select_completed_gh_ci_run",
    "_valid_ci_sha",
    "merge_and_record_ci",
    "observe_pr_ci_run",
    "record_ci_run",
)


def _py39_stdlib_modules() -> frozenset:
    names = getattr(sys, "stdlib_module_names", None)
    if names is not None:
        return frozenset(names)
    return frozenset(sys.builtin_module_names) | frozenset({
        "__future__", "argparse", "collections", "concurrent", "contextlib",
        "datetime", "functools", "graphlib", "hashlib", "itertools", "json",
        "math", "os", "pathlib", "re", "shlex", "shutil", "stat", "subprocess",
        "sys", "tempfile", "time", "typing",
    })


class PlanCheckSplitStructureTests(unittest.TestCase):
    def test_all_six_import_order_permutations(self) -> None:
        modules = ("workro.plan_batch", "workro.plan_ci", "workro.plan_check")
        env = {**os.environ, "PYTHONPATH": str(SRC_DIR)}
        for order in itertools.permutations(modules):
            with self.subTest(order=order):
                script = (
                    "import importlib\n"
                    f"mods = [importlib.import_module(m) for m in {order!r}]\n"
                    "import workro.plan_check as pc, workro.plan_batch as pb, workro.plan_ci as pci\n"
                    "assert pc.prepare_dependency_batch is pb.prepare_dependency_batch\n"
                    "assert pc.observe_pr_ci_run is pci.observe_pr_ci_run\n"
                    "assert pc.merge_and_record_ci is pci.merge_and_record_ci\n"
                    "print('OK')\n"
                )
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", script],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    env=env,
                )
                self.assertEqual(proc.returncode, 0, f"order={order}\nstderr={proc.stderr}")
                self.assertEqual(proc.stdout.strip(), "OK")

    def test_standalone_submodule_lazy_facade_resolution(self) -> None:
        env = {**os.environ, "PYTHONPATH": str(SRC_DIR)}
        # Importing only plan_batch and calling a helper that crosses into plan_ci/plan_check must work.
        script_batch = (
            "import workro.plan_batch as pb\n"
            "recorded = []\n"
            "pb.pin_task_base(recorded.append, 'a' * 40, lambda: 'b' * 40, lambda m: (_ for _ in ()).throw(RuntimeError(m)))\n"
            "assert recorded == ['a' * 40]\n"
            "print('OK')\n"
        )
        proc_batch = subprocess.run(
            [sys.executable, "-B", "-c", script_batch],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        self.assertEqual(proc_batch.returncode, 0, proc_batch.stderr)
        self.assertEqual(proc_batch.stdout.strip(), "OK")

        # Importing only plan_ci and calling a CI helper must work cleanly.
        script_ci = (
            "import workro.plan_ci as pci\n"
            "state, rec, detail = pci._select_completed_gh_ci_run([], head_sha='a' * 40, pr_number=1, repo='org/repo')\n"
            "assert state == 'pending' and rec is None\n"
            "print('OK')\n"
        )
        proc_ci = subprocess.run(
            [sys.executable, "-B", "-c", script_ci],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        self.assertEqual(proc_ci.returncode, 0, proc_ci.stderr)
        self.assertEqual(proc_ci.stdout.strip(), "OK")

    def test_reexported_symbols_identity_on_plan_check(self) -> None:
        for name in _PLAN_BATCH_SYMBOLS:
            with self.subTest(module="plan_batch", symbol=name):
                self.assertTrue(hasattr(plan_check, name), f"plan_check missing {name}")
                self.assertTrue(hasattr(plan_batch, name), f"plan_batch missing {name}")
                self.assertIs(getattr(plan_check, name), getattr(plan_batch, name), f"identity mismatch: {name}")

        for name in _PLAN_CI_SYMBOLS:
            with self.subTest(module="plan_ci", symbol=name):
                self.assertTrue(hasattr(plan_check, name), f"plan_check missing {name}")
                self.assertTrue(hasattr(plan_ci, name), f"plan_ci missing {name}")
                self.assertIs(getattr(plan_check, name), getattr(plan_ci, name), f"identity mismatch: {name}")

    def test_py39_stdlib_only_and_acyclic_top_level_imports(self) -> None:
        stdlib = _py39_stdlib_modules()
        for path in (PLAN_CHECK_PATH, PLAN_BATCH_PATH, PLAN_CI_PATH):
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
            has_future_annotations = any(
                isinstance(node, ast.ImportFrom)
                and node.module == "__future__"
                and any(alias.name == "annotations" for alias in node.names)
                for node in tree.body
            )
            self.assertTrue(has_future_annotations, f"{path.name} missing from __future__ import annotations")

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertIn(top, stdlib | {"workro"}, f"non-stdlib import {alias.name} in {path.name}")
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0 and node.module:
                        top = node.module.split(".", 1)[0]
                        self.assertIn(top, stdlib | {"workro"}, f"non-stdlib import {node.module} in {path.name}")

        # Neither extracted submodule may import plan_check or the other submodule at top level.
        for path in (PLAN_BATCH_PATH, PLAN_CI_PATH):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in tree.body:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith("workro"), f"top-level workro import in {path.name}: {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    self.assertEqual(node.level, 0, f"top-level relative import in {path.name}")
                    mod = node.module or ""
                    self.assertFalse(mod == "workro" or mod.startswith("workro."), f"top-level workro import in {path.name}: {mod}")

    def test_plan_check_line_count_regression_guard(self) -> None:
        pc_loc = len(PLAN_CHECK_PATH.read_text(encoding="utf-8").splitlines())
        pb_loc = len(PLAN_BATCH_PATH.read_text(encoding="utf-8").splitlines())
        pci_loc = len(PLAN_CI_PATH.read_text(encoding="utf-8").splitlines())

        self.assertLess(
            pc_loc,
            _MAX_POST_SPLIT_PLAN_CHECK_LOC,
            f"plan_check.py has {pc_loc} lines; expected < {_MAX_POST_SPLIT_PLAN_CHECK_LOC}",
        )
        self.assertGreater(_PRE_SPLIT_PLAN_CHECK_LOC - pc_loc, 850)
        self.assertGreater(pb_loc, 300)
        self.assertGreater(pci_loc, 200)


class PlanBatchMonkeypatchParityTests(unittest.TestCase):
    def test_drive_dependency_batch_honors_plan_check_wait_patch(self) -> None:
        calls: list[int] = []

        def fake_wait(futures, return_when=FIRST_COMPLETED):
            calls.append(len(futures))
            first = next(iter(futures))
            return {first}, set(futures) - {first}

        class FakeHistory:
            def __init__(self) -> None:
                self.events: list[dict] = []

            def append_many(self, rows) -> None:
                self.events.extend(rows)

            def append(self, row) -> None:
                self.events.append(row)

        class ImmediatePool:
            def submit(self, fn, *args):
                fut: Future = Future()
                fut.set_result(fn(*args))
                return fut

        entries = {"t1": (1, "t1.json", {"id": "t1", "depends_on": []})}
        deps = {"t1": ()}
        history = FakeHistory()

        with mock.patch.object(plan_check, "wait", side_effect=fake_wait):
            ok = plan_batch.drive_dependency_batch(
                ImmediatePool(),
                lambda entry: "a" * 40,
                entries,
                deps,
                2,
                history,
                "b1",
            )
        self.assertTrue(ok)
        self.assertEqual(calls, [1])

    def test_plan_batch_helpers_honor_plan_check_patches(self) -> None:
        # Patch _MANIFEST_NODE_RE on plan_check -> honored by plan_batch.manifest_node_batch
        custom_re = re.compile(r"custom-(.+)-node")
        with mock.patch.object(plan_check, "_MANIFEST_NODE_RE", custom_re):
            self.assertEqual(plan_batch.manifest_node_batch("custom-run9-node"), "run9")
            self.assertIsNone(plan_batch.manifest_node_batch("run9-1-impl"))

        # Patch _valid_ci_sha on plan_check -> honored by plan_batch.pin_task_base
        recorded: list[str] = []
        with mock.patch.object(plan_check, "_valid_ci_sha", return_value="override-sha"):
            plan_batch.pin_task_base(
                recorded.append,
                "override-sha",
                lambda: "fallback-sha",
                lambda msg: self.fail(msg),
            )
        self.assertEqual(recorded, ["override-sha"])

        # Patch _manifest_metadata on plan_check -> honored by plan_batch.declared_node_order
        fake_meta = {
            "node_dependency_edges": {"b-2-impl": ["b-1-impl"]},
            "manifest_node_map": {"t1": "b-1-impl", "t2": "b-2-impl"},
        }
        with mock.patch.object(plan_check, "_manifest_metadata", return_value=fake_meta):
            edges, terminal = plan_batch.declared_node_order("/nonexistent-state", [])
        self.assertEqual(edges, {"b-2-impl": ("b-1-impl",)})
        self.assertEqual(terminal, frozenset())

        # Direct submodule patch works when plan_check is not patched.
        with mock.patch.object(plan_batch, "manifest_node_batch", return_value="direct-batch"):
            grouped = plan_batch._manifest_batches({"t1": "anything"})
        self.assertEqual(grouped, [{"run_id": "direct-batch", "manifest_node_map": {"t1": "anything"}}])

    def test_resolve_remote_tip_honors_plan_check_git_remote_opts_patch(self) -> None:
        sha = "a" * 40
        seen_cmds: list[list[str]] = []

        def fake_sh(argv, env, cwd=None, timeout=None):
            seen_cmds.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout=f"{sha}\trefs/heads/main\n", stderr="")

        with tempfile.TemporaryDirectory(prefix="workro-w8-3-tip-") as tmp:
            repo_dir = Path(os.path.realpath(tmp))
            with mock.patch.object(
                plan_check,
                "git_remote_opts",
                return_value=(["-c", "http.extraHeader=X-Patched:1"], {"PATH": "/usr/bin"}, None),
            ) as mock_opts:
                got = plan_batch.resolve_remote_tip(
                    "git",
                    "https://github.com/org/repo.git",
                    None,
                    "main",
                    str(repo_dir),
                    sh=fake_sh,
                    fail=lambda msg, *_args: (_ for _ in ()).throw(AssertionError(msg)),
                )
        self.assertEqual(got, sha)
        mock_opts.assert_called_once()
        self.assertIn("http.extraHeader=X-Patched:1", seen_cmds[0])


class PlanCiMonkeypatchParityTests(unittest.TestCase):
    def test_select_completed_gh_ci_run_honors_plan_check_patches(self) -> None:
        sha = "b" * 40
        rows = [
            {
                "databaseId": 101,
                "headSha": sha,
                "status": "completed",
                "conclusion": "custom_pass",
                "startedAt": "2026-12-01T00:00:00Z",
                "updatedAt": "2026-12-01T00:01:00Z",
            },
            {
                "databaseId": 102,
                "headSha": sha,
                "status": "completed",
                "conclusion": "success",
                "startedAt": "2026-12-01T00:00:00Z",
                "updatedAt": "2026-12-01T00:02:00Z",
            },
        ]
        # Default: custom_pass is treated as failing (is_failed=True), which sorts after passing run 102.
        state_default, rec_default, _ = plan_ci._select_completed_gh_ci_run(
            rows, head_sha=sha, pr_number=7, repo="org/repo",
        )
        self.assertEqual(state_default, "ready")
        assert rec_default is not None
        self.assertEqual(rec_default["run_id"], 101)

        # Patch _PASSING_CI_CONCLUSIONS on plan_check to include custom_pass -> latest timestamp (102) wins.
        with mock.patch.object(plan_check, "_PASSING_CI_CONCLUSIONS", frozenset({"custom_pass", "success"})):
            state_patched, rec_patched, _ = plan_ci._select_completed_gh_ci_run(
                rows, head_sha=sha, pr_number=7, repo="org/repo",
            )
        self.assertEqual(state_patched, "ready")
        assert rec_patched is not None
        self.assertEqual(rec_patched["run_id"], 102)

    def test_observe_pr_ci_run_honors_plan_check_subprocess_shutil_and_constants(self) -> None:
        sha = "c" * 40
        recorded: list[dict] = []
        seen_calls: list[tuple[list[str], float]] = []

        class FakeSubprocess:
            DEVNULL = subprocess.DEVNULL
            TimeoutExpired = subprocess.TimeoutExpired

            @staticmethod
            def run(cmd, **kwargs):
                seen_calls.append((list(cmd), kwargs["timeout"]))
                payload = [
                    {
                        "databaseId": 555,
                        "headSha": sha,
                        "status": "completed",
                        "conclusion": "success",
                        "startedAt": "2026-12-01T01:00:00Z",
                        "updatedAt": "2026-12-01T01:02:00Z",
                    }
                ]
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

        fake_shutil = types.SimpleNamespace(which=lambda cmd, path=None: f"/fake/bin/{cmd}")
        err_buf = io.StringIO()

        with mock.patch.object(plan_check, "subprocess", FakeSubprocess), \
                mock.patch.object(plan_check, "shutil", fake_shutil), \
                mock.patch.object(plan_check, "DEFAULT_GH_CMD_TIMEOUT_S", 12.5), \
                mock.patch.object(plan_check, "_GH_RUN_JSON_FIELDS", "databaseId,headSha"):
            rec = plan_ci.observe_pr_ci_run(
                repo="org/repo",
                head_sha=sha,
                pr_number=42,
                on_ci_complete=recorded.append,
                timeout_s=0,
                err_stream=err_buf,
            )

        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec["run_id"], 555)
        self.assertEqual(len(recorded), 1)
        self.assertEqual(len(seen_calls), 1)
        cmd, timeout = seen_calls[0]
        self.assertEqual(timeout, 12.5)
        self.assertIn("databaseId,headSha", cmd)
        self.assertEqual(err_buf.getvalue(), "")

    def test_merge_and_record_ci_honors_plan_check_observe_and_defaults(self) -> None:
        observed_kwargs: list[dict] = []

        def fake_observe(**kwargs):
            observed_kwargs.append(kwargs)
            return {"run_id": 777}

        fake_automerge = types.SimpleNamespace(merge_if_enabled=lambda *args, **kwargs: None)
        with mock.patch.object(plan_check, "observe_pr_ci_run", side_effect=fake_observe), \
                mock.patch.object(plan_check, "DEFAULT_PR_CI_WAIT_S", 45.0), \
                mock.patch.object(plan_check, "DEFAULT_PR_CI_POLL_S", 2.0):
            reason = plan_ci.merge_and_record_ci(
                fake_automerge,
                "/tmp/cfg",
                "org/repo",
                "main",
                "feat",
                "a" * 40,
                "b" * 40,
                "https://github.com/org/repo/pull/9",
                9,
                "normal",
                "git",
                "https://github.com/org/repo.git",
                {},
                lambda _tmp: ([], {}, None),
                lambda: False,
                ledger=None,
                node="n1",
                on_ci_complete=lambda _rec: None,
                timeout_s=999.0,
                poll_interval_s=99.0,
            )
        self.assertIsNone(reason)
        self.assertEqual(len(observed_kwargs), 1)
        self.assertEqual(observed_kwargs[0]["timeout_s"], 45.0)
        self.assertEqual(observed_kwargs[0]["poll_interval_s"], 2.0)

    def test_record_ci_run_persists_and_honors_plan_check_read_metadata_patch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-w8-3-ci-") as tmp:
            state = Path(os.path.realpath(tmp))
            history = Ledger(str(state))
            plan_check.record_manifest_nodes(history, "b1", {"t1": (1, "t1.json", {})})
            plan_ci.record_ci_run(history, "t1", "b1-1-impl", {"run_id": 901, "conclusion": "success"})
            doc = json.loads((state / "run-metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(doc["ci_run_map"], {"t1": 901})

            # Patch _read_run_metadata on plan_check -> honored inside plan_ci.record_ci_run
            with mock.patch.object(plan_check, "_read_run_metadata", return_value={"manifest_node_map": {}}):
                with self.assertRaisesRegex(ValueError, "does not match"):
                    plan_ci.record_ci_run(history, "t1", "b1-1-impl", {"run_id": 902})


if __name__ == "__main__":
    unittest.main()
