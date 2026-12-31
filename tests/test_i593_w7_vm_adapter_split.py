"""Regression tests for Item 593 Wave 7 Card W7-4 (vm_breaker & vm_git split from vm_adapter)."""
from __future__ import annotations

import ast
import fcntl
import inspect
import itertools
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from workro import sys_io, vm_adapter, vm_breaker, vm_git  # noqa: E402

MAX_POST_SPLIT_VM_ADAPTER_LOC = 1700


def _stdlib_module_names() -> set[str]:
    names = set(getattr(sys, "stdlib_module_names", ()))
    if not names:
        names = {
            "__future__", "base64", "binascii", "collections", "contextlib",
            "dataclasses", "errno", "fcntl", "fnmatch", "io", "json", "math",
            "os", "pathlib", "re", "signal", "stat", "subprocess", "sys",
            "tarfile", "tempfile", "threading", "time", "typing",
        }
    return names


class TestVMAdapterSplitStructure(unittest.TestCase):
    def test_import_order_independence_and_standalone_imports(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC_DIR) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        modules = ("workro.vm_breaker", "workro.vm_git", "workro.vm_adapter")
        for order in itertools.permutations(modules):
            with self.subTest(order=order):
                code = "; ".join(f"import {mod}" for mod in order)
                proc = subprocess.run(
                    [sys.executable, "-c", code],
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"Order {order} failed: {proc.stderr}")

        for mod_name in ("workro.vm_breaker", "workro.vm_git"):
            with self.subTest(standalone=mod_name):
                code = (
                    f"import sys, {mod_name}; "
                    "assert 'workro.vm_adapter' not in sys.modules, "
                    "'standalone import should not eagerly load workro.vm_adapter'"
                )
                proc = subprocess.run(
                    [sys.executable, "-c", code],
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"Standalone {mod_name} failed: {proc.stderr}")

    def test_new_modules_are_py39_stdlib_only(self) -> None:
        stdlib_names = _stdlib_module_names()
        for rel_path in ("src/workro/vm_breaker.py", "src/workro/vm_git.py"):
            with self.subTest(path=rel_path):
                path = REPO_ROOT / rel_path
                self.assertTrue(path.is_file(), f"missing {rel_path}")
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                third_party = []
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            top = alias.name.split(".", 1)[0]
                            if top != "workro" and top not in stdlib_names:
                                third_party.append(alias.name)
                    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        top = node.module.split(".", 1)[0]
                        if top != "workro" and top not in stdlib_names:
                            third_party.append(node.module)
                self.assertEqual(third_party, [], f"Non-stdlib imports in {rel_path}: {third_party}")

    def test_reexported_symbols_point_to_canonical_modules(self) -> None:
        breaker_callables_and_types = (
            "PlaneBreakerStatus",
            "VMPlaneBreaker",
            "_plane_of_placement",
            "_validate_state_base",
        )
        for name in breaker_callables_and_types:
            with self.subTest(breaker_symbol=name):
                canonical = getattr(vm_breaker, name)
                facade = getattr(vm_adapter, name)
                self.assertIs(facade, canonical)
                self.assertEqual(canonical.__module__, "workro.vm_breaker")

        for name in vm_breaker.__all__:
            with self.subTest(breaker_all=name):
                self.assertTrue(hasattr(vm_adapter, name), f"vm_adapter missing {name}")
                self.assertIs(getattr(vm_adapter, name), getattr(vm_breaker, name))

        git_callables_and_types = (
            "VMPrecheckResult",
            "VMDeliveryResult",
            "_VMSigtermInterrupt",
            "_validate_branch_out",
            "_validate_push_url",
            "_isolated_git_env",
            "_run_git",
            "_path_matches_owned",
            "_check_shell_portability_lines",
            "_precheck_commit_in_repo",
            "_stage_base_repo",
            "decode_patch_b64",
            "_apply_patch_to_stage",
            "precheck_vm_patch",
            "_prepare_writer_stage",
            "export_and_push_vm_commit",
            "_extract_vm_artifact_from_stdout",
            "_extract_vm_patch_b64_from_stdout",
            "vm_accept_sha",
            "valid_vm_verify_commands",
            "prepare_vm_accept",
            "_vm_accept_detail_text",
            "run_vm_accept",
        )
        for name in git_callables_and_types:
            with self.subTest(git_symbol=name):
                canonical = getattr(vm_git, name)
                facade = getattr(vm_adapter, name)
                self.assertIs(facade, canonical)
                self.assertEqual(canonical.__module__, "workro.vm_git")

        for name in vm_git.__all__:
            with self.subTest(git_all=name):
                self.assertTrue(hasattr(vm_adapter, name), f"vm_adapter missing {name}")
                self.assertIs(getattr(vm_adapter, name), getattr(vm_git, name))

        # run_vm_accept preserves exact signature default for now_fn.
        sig = inspect.signature(vm_adapter.run_vm_accept)
        self.assertIs(sig.parameters["now_fn"].default, time.time)

    def test_vm_adapter_line_count_regression_guard(self) -> None:
        adapter_path = SRC_DIR / "workro" / "vm_adapter.py"
        adapter_lines = adapter_path.read_text(encoding="utf-8").splitlines()
        self.assertLess(
            len(adapter_lines),
            MAX_POST_SPLIT_VM_ADAPTER_LOC,
            f"Expected vm_adapter.py < {MAX_POST_SPLIT_VM_ADAPTER_LOC} LOC, got {len(adapter_lines)}",
        )
        tree = ast.parse("\n".join(adapter_lines), filename=str(adapter_path))
        top_defs = {
            node.name
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        for moved in (
            "VMPlaneBreaker",
            "PlaneBreakerStatus",
            "_precheck_commit_in_repo",
            "_apply_patch_to_stage",
            "precheck_vm_patch",
            "export_and_push_vm_commit",
            "run_vm_accept",
        ):
            self.assertNotIn(moved, top_defs, f"{moved} should no longer be defined in vm_adapter.py")


class TestVMPlaneBreakerParityAndSysIO(unittest.TestCase):
    def test_breaker_write_state_adopts_sys_io_with_0600_mode_and_dir_fsync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            breaker = vm_breaker.VMPlaneBreaker(state_base=root, cooldown_s=120)

            calls: list[tuple[Path, bytes, dict[str, object]]] = []
            real_write = sys_io.atomic_write_bytes

            def spy_write(dest, payload, **kwargs):
                calls.append((Path(dest), bytes(payload), dict(kwargs)))
                return real_write(dest, payload, **kwargs)

            with patch.object(vm_adapter.sys_io, "atomic_write_bytes", side_effect=spy_write):
                st = breaker.record_provider_rc(5, now=1000)

            self.assertTrue(st.open)
            self.assertFalse(st.allow_routing)
            self.assertEqual(len(calls), 1)
            dest, payload, kwargs = calls[0]
            self.assertEqual(dest, breaker.state_file)
            self.assertEqual(payload, b"1120\n1000\n")
            self.assertEqual(kwargs.get("mode"), 0o600)
            self.assertIs(kwargs.get("mkdir"), False)
            self.assertIs(kwargs.get("dir_fsync"), True)
            self.assertEqual(stat.S_IMODE(breaker.state_file.stat().st_mode), 0o600)

    def test_breaker_honors_vm_adapter_time_fcntl_and_helper_patches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            breaker = vm_adapter.VMPlaneBreaker(state_base=root, cooldown_s=60)

            # Patching vm_adapter.time.time governs record_provider_rc and check when now=None.
            with patch.object(vm_adapter.time, "time", return_value=5000.0):
                tripped = breaker.record_provider_rc(5)
            self.assertTrue(tripped.open)
            self.assertEqual(breaker.state_file.read_text(encoding="ascii"), "5060\n5000\n")

            with patch.object(vm_adapter.time, "time", return_value=5059.0):
                still_open = breaker.check()
            self.assertTrue(still_open.open)

            with patch.object(vm_adapter.time, "time", return_value=5061.0):
                reopened = breaker.check()
            self.assertFalse(reopened.open)
            self.assertTrue(reopened.allow_routing)

            # Patching vm_adapter.fcntl.flock is honored inside VMPlaneBreaker._locked.
            seen_ops: list[int] = []
            real_flock = fcntl.flock

            def spy_flock(fd, op):
                seen_ops.append(op)
                return real_flock(fd, op)

            with patch.object(vm_adapter.fcntl, "flock", side_effect=spy_flock):
                with breaker._locked():
                    pass
            self.assertEqual(seen_ops, [fcntl.LOCK_EX | fcntl.LOCK_NB, fcntl.LOCK_UN])

            # Patching vm_adapter._plane_of_placement is honored inside filter_routable_lanes.
            breaker.record_provider_rc(5, now=6000)
            lanes = [{"id": "lane-x", "placement": "custom"}]
            with patch.object(vm_adapter, "_plane_of_placement", return_value=vm_breaker.VM_PLANE):
                routable, skipped = breaker.filter_routable_lanes(lanes, now=6001)
            self.assertEqual(routable, [])
            self.assertEqual(len(skipped), 1)
            self.assertEqual(skipped[0]["lane_id"], "lane-x")

            # Direct patching on vm_breaker is also honored.
            with patch.object(vm_breaker, "_plane_of_placement", return_value="local"):
                routable2, skipped2 = breaker.filter_routable_lanes(lanes, now=6001)
            self.assertEqual(len(routable2), 1)
            self.assertEqual(skipped2, [])


class TestVMGitMonkeypatchFacadeParity(unittest.TestCase):
    def test_vm_git_honors_vm_adapter_run_git_and_stage_patches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            base_sha = "a" * 40
            head_sha = "b" * 40

            # Patching vm_adapter._run_git is honored inside vm_git._precheck_commit_in_repo.
            with patch.object(vm_adapter, "_run_git", return_value=(0, b"A\0nested/.git\0", b"", None)):
                res = vm_git._precheck_commit_in_repo(
                    str(root),
                    base_sha=base_sha,
                    head_sha=head_sha,
                    owned_files=None,
                    env={},
                    timeout=5.0,
                    git_cmd="git",
                )
            self.assertFalse(res.ok)
            self.assertEqual(res.reason, "forbidden_git_path")

            # Patching vm_adapter._stage_base_repo is honored inside vm_git.precheck_vm_patch.
            with patch.object(vm_adapter, "_stage_base_repo", return_value="synthetic_stage_err") as stage_spy:
                res2 = vm_git.precheck_vm_patch(
                    root,
                    base_sha=base_sha,
                    patch_text="diff --git a/x b/x\n",
                )
            self.assertFalse(res2.ok)
            self.assertEqual(res2.reason, "staging_failed")
            self.assertEqual(res2.details, ("synthetic_stage_err",))
            stage_spy.assert_called_once()

            # Direct patch on vm_git._run_git is also honored.
            with patch.object(vm_git, "_run_git", return_value=(1, b"", b"direct apply err", None)):
                head, err_reason, detail = vm_adapter._apply_patch_to_stage(
                    str(root), str(root), "diff --git a/x b/x\n", "msg", str(root), {}, lambda: 5.0, "git",
                )
            self.assertIsNone(head)
            self.assertEqual(err_reason, "patch_apply_failed")
            self.assertIn("direct apply err", detail)

    def test_vm_git_honors_vm_adapter_subprocess_and_run_proc_capped_patches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))

            # Patching vm_adapter._run_proc_capped is honored by vm_git._run_git.
            with patch.object(vm_adapter, "_run_proc_capped", return_value=(0, b"ok\n", b"", None)) as capped_spy:
                rc, out, err_b, fail = vm_git._run_git(["git", "status"], cwd=str(root), env={}, timeout=5.0)
            self.assertEqual((rc, out, err_b, fail), (0, b"ok\n", b"", None))
            capped_spy.assert_called_once()

            # Patching vm_adapter.subprocess.Popen is honored through vm_git._run_git -> vm_adapter._run_proc_capped.
            with patch.object(vm_adapter.subprocess, "Popen", side_effect=OSError("spawn blocked")) as popen_spy:
                rc2, out2, _, fail2 = vm_git._run_git(["git", "status"], cwd=str(root), env={}, timeout=5.0)
            self.assertIsNone(rc2)
            self.assertIsNone(out2)
            self.assertEqual(fail2, "spawn_failed")
            popen_spy.assert_called_once()

    def test_run_vm_accept_honors_vm_adapter_time_and_runtime_helper_patches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            breaker = vm_adapter.VMPlaneBreaker(state_base=root, cooldown_s=100)
            breaker.record_provider_rc(5, now=2000)

            class _StubAdapter:
                acquire_timeout = 30.0

                def acquire(self, _args, **_kw):
                    raise AssertionError("acquire should not run when breaker is open")

            # Patching vm_adapter.time.time is honored by run_vm_accept default now_fn.
            with patch.object(vm_adapter.time, "time", return_value=2050.0):
                run, reason, released, detail = vm_git.run_vm_accept(
                    _StubAdapter(), "task-1", str(root / "task.tar"), 60.0, lambda: None, breaker=breaker,
                )
            self.assertIsNone(run)
            self.assertEqual(reason, "vm_plane_breaker_open")
            self.assertFalse(released)
            self.assertEqual(detail, {})

            # Patching vm_adapter._resolve_acquire_max_runtime_s is honored by vm_git.run_vm_accept.
            with patch.object(
                vm_adapter,
                "_resolve_acquire_max_runtime_s",
                return_value=(None, "synthetic_runtime_refusal"),
            ) as rt_spy:
                run2, reason2, released2, detail2 = vm_git.run_vm_accept(
                    _StubAdapter(), "task-2", str(root / "task.tar"), 60.0, lambda: None,
                )
            self.assertIsNone(run2)
            self.assertEqual(reason2, "synthetic_runtime_refusal")
            self.assertFalse(released2)
            self.assertEqual(detail2, {})
            rt_spy.assert_called_once()

            # Patching whole vm_adapter.time module object is also honored.
            fake_time = SimpleNamespace(time=lambda: 2055.0, monotonic=time.monotonic, sleep=time.sleep)
            with patch.object(vm_adapter, "time", fake_time):
                run3, reason3, released3, _ = vm_git.run_vm_accept(
                    _StubAdapter(), "task-3", str(root / "task.tar"), 60.0, lambda: None, breaker=breaker,
                )
            self.assertIsNone(run3)
            self.assertEqual(reason3, "vm_plane_breaker_open")
            self.assertFalse(released3)


if __name__ == "__main__":
    unittest.main()
