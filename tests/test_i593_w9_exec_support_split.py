"""Tests for Item 593 W9-1: exec_local_support.py split into orca_stop_confirm.py."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from workro import exec_local, exec_local_support, orca_stop_confirm

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src" / "workro"

# Baseline monolith size before W9-1 split (1,825 lines in exec_local_support.py).
_PRE_SPLIT_EXEC_LOCAL_SUPPORT_LOC = 1825

MOVED_SYMBOLS = (
    "_LOCAL_DEAD_TERMINAL_STATES",
    "_STOPPED_WORKER_STATES",
    "_SETTLED_TERMINAL_WORKER_STATES",
    "_DEAD_WORKER_LIVENESS",
    "_RECLAIMABLE_TERMINAL_STATES",
    "_has_released_terminal_state",
    "is_dead_released_worker_show",
    "_resolve_orca_worker_show_argv",
    "_is_settled_terminal_worker",
    "verify_orca_worker_stopped",
    "_read_orca_worker_stopped",
    "_TERMINAL_TASK_STATUSES",
    "_RELEASED_TERMINAL_STATE",
    "_WORKER_LIST_READS",
    "_IDENTITY_LOOKUP_LIMIT",
    "_IDENTITY_LOOKUP_SECONDS",
    "_IDENTITY_BUDGET_EXCEEDED",
    "_IDENTITY_MISSING",
    "STOP_CONFIRMED",
    "STOP_WORKER_LIVE",
    "STOP_UNCONFIRMED",
    "_orca_stop_target",
    "_orca_json_call",
    "_canon",
    "_terminal_handle",
    "_row_worktree_id",
    "_row_handles",
    "_task_rows",
    "_STOP_ORCA_ID_RE",
    "_is_valid_orca_id",
    "_require_orca_ids",
    "_stop_check_origin_worker_show_argv",
    "_stop_check_task_update_argv",
    "_stop_check_task_list_argv",
    "_stop_check_environment",
    "_stop_check_destination_worker_show_argv",
    "_stop_check_worker_list_argv",
    "_BAD_PAGE",
    "_worker_list_next_cursor",
    "_read_worker_list",
    "_UNCONFIRMED_SHOW_REASONS",
    "_shown_dispatch_id",
    "_shown_field",
    "_shown_worktree_ids",
    "_shown_resource_states",
    "_identity_marker",
    "_identity_result",
    "_server_record",
    "_dispatch_field",
    "_consistent_with_unmaterialized",
    "_unmaterialized_row",
    "_unmaterialized_task",
    "_StopIdentity",
    "_ResolvedStopIdentity",
    "_StopCacheEntry",
    "_StopIdentityCache",
    "_shown_identity",
    "_origin_entry",
    "_load_stop_identities",
    "_StopIdentityLookups",
    "confirm_orca_operator_stop",
)


def _py39_stdlib_modules() -> frozenset:
    names = getattr(sys, "stdlib_module_names", None)
    if names is not None:
        return frozenset(names)
    return frozenset(sys.builtin_module_names) | frozenset({
        "__future__", "dataclasses", "json", "os", "pathlib", "re", "stat", "sys", "time", "typing",
    })


class ExecSupportSplitHygieneTests(unittest.TestCase):
    def test_import_order_independence_zero_circular_imports(self) -> None:
        env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "src"))
        orders = (
            "import workro.orca_stop_confirm; import workro.exec_local_support",
            "import workro.exec_local_support; import workro.orca_stop_confirm",
            "import workro.orca_stop_confirm; import workro.exec_local",
            "import workro.exec_local; import workro.orca_stop_confirm",
            "import workro.orca_remote; import workro.orca_stop_confirm; import workro.exec_local_support",
            "import workro.orca_stop_confirm; import workro.orca_remote",
        )
        for stmt in orders:
            with self.subTest(stmt=stmt):
                res = subprocess.run(
                    [sys.executable, "-c", stmt],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_py39_stdlib_only_imports_and_acyclic_top_level(self) -> None:
        stdlib = _py39_stdlib_modules()
        for rel in ("exec_local_support.py", "orca_stop_confirm.py"):
            path = SRC_DIR / rel
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
            has_future = any(
                isinstance(node, ast.ImportFrom)
                and node.module == "__future__"
                and any(alias.name == "annotations" for alias in node.names)
                for node in tree.body
            )
            self.assertTrue(has_future, f"{rel} missing from __future__ import annotations")
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertIn(top, stdlib | {"workro"}, f"non-stdlib import {alias.name} in {rel}")
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".", 1)[0]
                    self.assertIn(top, stdlib | {"workro"}, f"non-stdlib import {node.module} in {rel}")

        # Top-level layering: orca_stop_confirm must not import exec_local_support, exec_local, or orca_remote at top level.
        osc_tree = ast.parse((SRC_DIR / "orca_stop_confirm.py").read_text(encoding="utf-8"))
        forbidden_top = {"workro.exec_local_support", "workro.exec_local", "workro.orca_remote"}
        forbidden_names = {"exec_local_support", "exec_local", "orca_remote"}
        for node in osc_tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name, forbidden_top)
            elif isinstance(node, ast.ImportFrom):
                self.assertNotIn(node.module or "", forbidden_top)
                if node.module == "workro" or node.level > 0:
                    for alias in node.names:
                        self.assertNotIn(alias.name, forbidden_names)

    def test_reexport_identity_on_exec_local_support(self) -> None:
        # Verify in a clean subprocess (before exec_local installs _live wrappers) that every
        # moved symbol on exec_local_support IS the canonical object in orca_stop_confirm.
        env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "src"))
        script = (
            "from workro import exec_local_support, orca_stop_confirm\n"
            f"names = {MOVED_SYMBOLS!r}\n"
            "for name in names:\n"
            "    assert hasattr(exec_local_support, name), f'missing on els: {name}'\n"
            "    assert hasattr(orca_stop_confirm, name), f'missing on osc: {name}'\n"
            "    assert getattr(exec_local_support, name) is getattr(orca_stop_confirm, name), f'identity mismatch: {name}'\n"
            "    assert name in exec_local_support.__all__, f'missing in __all__: {name}'\n"
            "for private in ('_els_attr', '_ORIG_ATTRS', '_MISSING', '_get_orca_remote'):\n"
            "    assert not hasattr(exec_local_support, private), f'leaked internal helper: {private}'\n"
        )
        res = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr)

        # Also verify in-process (after exec_local has been imported) that all moved symbols exist on both
        # exec_local_support and exec_local, and canonical objects match.
        for name in MOVED_SYMBOLS:
            self.assertTrue(hasattr(exec_local_support, name), f"missing on exec_local_support: {name}")
            self.assertTrue(hasattr(orca_stop_confirm, name), f"missing on orca_stop_confirm: {name}")
            self.assertTrue(hasattr(exec_local, name), f"missing on exec_local: {name}")
            canonical = getattr(orca_stop_confirm, name)
            self.assertIs(getattr(exec_local, name), canonical, f"exec_local identity mismatch: {name}")
            if not isinstance(canonical, (types.FunctionType, types.BuiltinFunctionType)):
                self.assertIs(getattr(exec_local_support, name), canonical, f"non-func identity mismatch: {name}")

    def test_exec_local_support_loc_regression_guard(self) -> None:
        support_loc = len((SRC_DIR / "exec_local_support.py").read_text(encoding="utf-8").splitlines())
        confirm_loc = len((SRC_DIR / "orca_stop_confirm.py").read_text(encoding="utf-8").splitlines())

        self.assertLess(
            support_loc,
            950,
            f"exec_local_support.py must remain < 950 LOC (got {support_loc})",
        )
        reduction = 1.0 - (support_loc / float(_PRE_SPLIT_EXEC_LOCAL_SUPPORT_LOC))
        self.assertGreaterEqual(
            reduction,
            0.45,
            f"exec_local_support.py LOC reduction {reduction:.1%} is below 45% ({support_loc} lines)",
        )
        self.assertGreater(confirm_loc, 800, f"orca_stop_confirm.py unexpectedly small ({confirm_loc} lines)")


class OrcaStopConfirmMonkeypatchParityTests(unittest.TestCase):
    def test_constant_patches_on_exec_local_support_honored_in_orca_stop_confirm(self) -> None:
        show_res = {
            "dispatchId": "ctx_parity_1",
            "state": "custom_dead",
            "liveness": "exited",
            "terminalState": "released",
        }
        self.assertEqual(orca_stop_confirm.is_dead_released_worker_show(show_res), (False, None))
        with mock.patch.object(exec_local_support, "_LOCAL_DEAD_TERMINAL_STATES", frozenset({"custom_dead"})):
            self.assertEqual(orca_stop_confirm.is_dead_released_worker_show(show_res), (True, "custom_dead"))

        show_custom_term = {
            "dispatchId": "ctx_parity_2",
            "state": "failed",
            "liveness": "exited",
            "terminalState": "custom_released",
        }
        self.assertEqual(orca_stop_confirm.is_dead_released_worker_show(show_custom_term), (False, None))
        with mock.patch.object(exec_local_support, "_RELEASED_TERMINAL_STATE", "custom_released"):
            self.assertEqual(orca_stop_confirm.is_dead_released_worker_show(show_custom_term), (True, "failed"))

        lookups = orca_stop_confirm._StopIdentityLookups(
            runner=lambda *a, **k: exec_local_support.CommandResult(0, '{"ok":true,"result":{}}', ""),
            command="orca",
            environment="local",
            run_id="run_1",
            timeout_s=5.0,
            state_dir=None,
        )
        lookups.count = 2
        with mock.patch.object(exec_local_support, "_IDENTITY_LOOKUP_LIMIT", 2):
            res, reason = lookups._call(["orca", "orchestration", "worker-show", "--dispatch", "ctx_1", "--json"])
        self.assertIsNone(res)
        self.assertEqual(reason, orca_stop_confirm._IDENTITY_BUDGET_EXCEEDED)

    def test_time_and_os_module_patches_on_exec_local_support_honored(self) -> None:
        ticks = iter([100.0, 105.0, 195.0])
        fake_time = types.SimpleNamespace(monotonic=lambda: next(ticks))
        lookups = orca_stop_confirm._StopIdentityLookups(
            runner=lambda *a, **k: exec_local_support.CommandResult(0, '{"ok":true,"result":{"dispatchId":"ctx_1"}}', ""),
            command="orca",
            environment="local",
            run_id="run_1",
            timeout_s=5.0,
            state_dir=None,
        )
        with mock.patch.object(exec_local_support, "time", fake_time), \
                mock.patch.object(exec_local_support, "_IDENTITY_LOOKUP_SECONDS", 10.0):
            res1, reason1 = lookups._call(["orca", "orchestration", "worker-show", "--dispatch", "ctx_1", "--json"])
            self.assertIsNotNone(res1)
            self.assertEqual(reason1, "")
            self.assertTrue(lookups.expired())

        fake_os = types.SimpleNamespace(environ={"ORCA_CLI_COMMAND": "/custom/bin/orca-synth"})
        with mock.patch.object(
            exec_local_support,
            "load_local_exec_config",
            side_effect=exec_local_support.ExecLocalError("missing", code="missing_exec_config"),
        ), mock.patch.object(exec_local_support, "os", fake_os):
            argv = orca_stop_confirm._resolve_orca_worker_show_argv(
                {"sample_ref": "ctx_env_1", "placement": "local"},
            )
        self.assertIsNotNone(argv)
        assert argv is not None
        self.assertEqual(argv[0], "/custom/bin/orca-synth")

    def test_runner_and_helper_patches_on_exec_local_support_and_exec_local(self) -> None:
        submit = {"sample_ref": "ctx_runner_1", "placement": "local"}
        seen_argvs = []

        def fake_default_runner(argv, *, cwd=None, env=None, timeout=None):
            seen_argvs.append(list(argv))
            payload = {"ok": True, "result": {"dispatchId": "ctx_runner_1", "state": "stopped", "liveness": "exited"}}
            return exec_local_support.CommandResult(0, json.dumps(payload), "")

        with mock.patch.object(exec_local_support, "default_runner", fake_default_runner), \
                mock.patch.object(
                    exec_local_support,
                    "load_local_exec_config",
                    side_effect=exec_local_support.ExecLocalError("missing", code="missing_exec_config"),
                ):
            stopped, detail = orca_stop_confirm.verify_orca_worker_stopped(submit)
        self.assertEqual((stopped, detail), (True, "stopped"))
        self.assertEqual(len(seen_argvs), 1)
        self.assertIn("ctx_runner_1", seen_argvs[0])

        # Patching _read_orca_worker_stopped on exec_local_support is observed by verify_orca_worker_stopped.
        with mock.patch.object(
            exec_local_support,
            "_read_orca_worker_stopped",
            return_value=(True, "patched_via_els", {"dispatchId": "ctx_runner_1"}),
        ):
            self.assertEqual(orca_stop_confirm.verify_orca_worker_stopped(submit), (True, "patched_via_els"))

        # Patching _read_orca_worker_stopped on exec_local is ALSO observed through the facade.
        with mock.patch.object(
            exec_local,
            "_read_orca_worker_stopped",
            return_value=(True, "patched_via_el", {"dispatchId": "ctx_runner_1"}),
        ):
            self.assertEqual(orca_stop_confirm.verify_orca_worker_stopped(submit), (True, "patched_via_el"))

    def test_atomic_write_bytes_and_json_patches_in_stop_identity_lookups(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-w9-1-") as tmp:
            state_dir = Path(os.path.realpath(tmp))
            writes = []

            def spy_atomic_write(dest: str, payload: bytes) -> None:
                writes.append((dest, payload))

            lookups = orca_stop_confirm._StopIdentityLookups(
                runner=lambda *a, **k: exec_local_support.CommandResult(0, '{"ok":true}', ""),
                command="orca",
                environment="local",
                run_id="run_1",
                timeout_s=5.0,
                state_dir=state_dir,
            )
            lookups.identities = {}
            with mock.patch.object(exec_local_support, "_atomic_write_bytes", side_effect=spy_atomic_write):
                lookups._remember("ctx_cache_1", ("task_1", "term_1", "wt_1"))
                self.assertEqual(len(writes), 0)
                lookups.flush()

            self.assertEqual(len(writes), 1)
            self.assertEqual(writes[0][0], str(state_dir / "orca-stop-identities.json"))
            self.assertEqual(json.loads(writes[0][1].decode("utf-8")), {"local": {"ctx_cache_1": ["task_1", "term_1", "wt_1"]}})

    def test_standalone_orca_stop_confirm_call_without_preimporting_exec_local_support(self) -> None:
        env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "src"))
        script = (
            "import json, sys\n"
            "from workro import orca_stop_confirm\n"
            "assert 'workro.exec_local_support' not in sys.modules\n"
            "ok, state = orca_stop_confirm.is_dead_released_worker_show({\n"
            "    'dispatchId': 'ctx_standalone_1', 'state': 'failed', 'liveness': 'exited', 'terminalState': 'released'\n"
            "})\n"
            "assert (ok, state) == (True, 'failed')\n"
            "assert 'workro.exec_local_support' not in sys.modules\n"
            "def fake_runner(argv, *, cwd=None, env=None, timeout=None):\n"
            "    return (0, json.dumps({'ok': True, 'result': {'dispatchId': 'ctx_standalone_1', 'state': 'stopped', 'liveness': 'exited'}}), '')\n"
            "stopped, detail = orca_stop_confirm.verify_orca_worker_stopped(\n"
            "    {'sample_ref': 'ctx_standalone_1', 'placement': 'local'}, runner=fake_runner\n"
            ")\n"
            "assert (stopped, detail) == (True, 'stopped')\n"
        )
        res = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
