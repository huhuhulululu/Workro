"""Regression tests for Wave 7 Card W7-1 (orca_remote_exec and vm_remote_exec split)."""
from __future__ import annotations

import ast
import itertools
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

try:
    from tests.synthetic_shapes import mail_address
except ModuleNotFoundError:
    from synthetic_shapes import mail_address  # type: ignore[no-redef]
from workro import exec_local, orca_remote, orca_remote_exec, remote_dispatch, vm_remote_exec  # noqa: E402

MAX_REMOTE_DISPATCH_LOC = 3200

ORCA_CALLABLE_SYMBOLS = (
    "_orca_review_branch",
    "_confirmed_orca_release",
    "_pending_orca_failed_release_receipt",
    "has_pending_orca_release",
    "record_orca_cleanup_refusal",
    "_unsettled_released_orca_failure",
    "_collect_unsettled_released_orca_events",
    "reconcile_released_orca_failures",
    "_uses_orca_remote",
    "_OrcaSubmitGateSnapshot",
    "_recheck_orca_egress_policy",
    "_spawn_orca_subprocess",
    "_verify_orca_rules_digest_bounded",
    "_verify_orca_base_rules_digest",
    "_RemoteOAuthLockTimeout",
    "_remote_orca_oauth_lock_path",
    "_remote_orca_oauth_select_lock",
    "_remote_orca_oauth_pending_path",
    "_read_remote_orca_oauth_pending",
    "_write_remote_orca_oauth_pending",
    "_clear_remote_orca_oauth_pending",
    "_remote_worker_start_is_bound",
    "_classify_remote_orca_worker_show",
    "_query_remote_orca_worker_show",
    "_wait_for_remote_orca_worker_bound",
    "_check_remote_orca_oauth_pending_before_select",
    "_finalize_remote_orca_oauth_codex_launch",
    "_resolve_remote_codex_oauth_account",
    "_execute_orca_remote",
    "_release_orca_worker",
    "_read_orca_review_verdict",
    "_record_remote_gateway_usage",
    "_is_missing_poll",
    "_collect_orca_remote",
)

ORCA_CONSTANT_SYMBOLS = (
    "_CONFIRMED_RELEASE_STATUSES",
    "_REMOTE_ORCA_WORKER_BOUND_STATES",
    "MAX_MISSING_POLL_S",
    "_NO_DISPATCH_CODES",
    "_MESSAGE_DISPATCH_ID",
    "_NO_DISPATCH_TEXT_RE",
    "_DEAD_REVIEW_STATES",
    "_DEAD_WRITER_STATES",
    "_WRITER_DEAD_POLLS",
)

VM_CALLABLE_SYMBOLS = (
    "_uses_vm_free_writer",
    "_VMWriterRunLease",
    "_vm_writer_components",
    "_vm_provider_text",
    "_vm_ledger_reason",
    "_ensure_vm_pinned_base",
    "_derived_vm_writer_data_level",
    "_execute_vm_free_writer",
    "_record_vm_writer_outcome",
)

VM_CONSTANT_SYMBOLS = (
    "VM_FREE_PLACEMENT",
    "VM_WRITER_SUBMIT_POINT",
    "_VM_WRITER_TIMEOUT_REASON",
    "_VM_WRITER_STATUS_REASONS",
    "_VM_WRITER_UNCERTAIN_STATUSES",
    "_VM_COLLECT_PLACEMENTS",
    "_VM_WRITER_BINDING_PREFIX",
)


def _py_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    return env


class TestRemoteDispatchSplitW7(unittest.TestCase):
    def test_import_order_independence_and_no_eager_circular_import(self) -> None:
        env = _py_env()
        modules = (
            "workro.orca_remote_exec",
            "workro.vm_remote_exec",
            "workro.remote_dispatch",
        )
        for order in itertools.permutations(modules):
            with self.subTest(order=order):
                script = "; ".join(f"import {name}" for name in order)
                proc = subprocess.run(
                    [sys.executable, "-c", script],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"Import order {order} failed: {proc.stderr}")

        for isolated in ("workro.orca_remote_exec", "workro.vm_remote_exec"):
            with self.subTest(isolated=isolated):
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        f"import sys, {isolated}; assert 'workro.remote_dispatch' not in sys.modules",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"Isolated import {isolated} failed: {proc.stderr}")

    def test_all_moved_symbols_reexported_from_canonical_modules(self) -> None:
        for name in ORCA_CALLABLE_SYMBOLS:
            with self.subTest(module="orca_remote_exec", symbol=name):
                canon = getattr(orca_remote_exec, name)
                reexp = getattr(remote_dispatch, name)
                self.assertIs(reexp, canon)
                self.assertEqual(canon.__module__, "workro.orca_remote_exec")

        for name in ORCA_CONSTANT_SYMBOLS:
            with self.subTest(module="orca_remote_exec", constant=name):
                self.assertIs(getattr(remote_dispatch, name), getattr(orca_remote_exec, name))

        for name in VM_CALLABLE_SYMBOLS:
            with self.subTest(module="vm_remote_exec", symbol=name):
                canon = getattr(vm_remote_exec, name)
                reexp = getattr(remote_dispatch, name)
                self.assertIs(reexp, canon)
                self.assertEqual(canon.__module__, "workro.vm_remote_exec")

        for name in VM_CONSTANT_SYMBOLS:
            with self.subTest(module="vm_remote_exec", constant=name):
                self.assertIs(getattr(remote_dispatch, name), getattr(vm_remote_exec, name))

    def test_orca_monkeypatch_facade_parity(self) -> None:
        cfg = orca_remote.OrcaRemoteConfig(
            enabled=True,
            environment="remote-a",
            command="/usr/bin/orca",
            agents=frozenset({"codex"}),
            repo_selector="repo",
            repo_selectors={"repo": "repo"},
            base=None,
            poll_interval_s=1.0,
            timeouts=orca_remote.OrcaTimeouts(),
            worker_identity=orca_remote.WorkerIdentity(
                name="Workro",
                email=mail_address("workro-bot", "example.invalid"),
            ),
        )

        # 1. Patching _query_remote_orca_worker_show and time.sleep on remote_dispatch is honored.
        sleeps: list[float] = []
        calls = {"n": 0}
        now_box = [100.0]

        def fake_mono() -> float:
            return now_box[0]

        def fake_sleep(sec: float) -> None:
            sleeps.append(sec)
            now_box[0] += sec

        def fake_show(*_args, **_kwargs) -> str:
            calls["n"] += 1
            return "pending" if calls["n"] == 1 else "bound"

        with (
            patch.object(remote_dispatch, "_query_remote_orca_worker_show", side_effect=fake_show),
            patch.object(remote_dispatch.time, "sleep", side_effect=fake_sleep),
            patch.object(remote_dispatch.time, "monotonic", side_effect=fake_mono),
        ):
            bound = orca_remote_exec._wait_for_remote_orca_worker_bound(
                runner=None,
                orca_cfg=cfg,
                dispatch_id="ctx_abc123",
                timeout_s=5.0,
            )
        self.assertTrue(bound)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(len(sleeps), 1)

        # 2. Patching _spawn_orca_subprocess on remote_dispatch is honored inside _query_remote_orca_worker_show.
        bound_json = '{"ok": true, "result": {"dispatchId": "ctx_abc123", "state": "running"}}'
        with patch.object(
            remote_dispatch,
            "_spawn_orca_subprocess",
            return_value=(0, bound_json, "", None),
        ) as spawn_mock:
            status = orca_remote_exec._query_remote_orca_worker_show(
                runner=None,
                orca_cfg=cfg,
                dispatch_id="ctx_abc123",
                timeout_s=5.0,
            )
        self.assertEqual(status, "bound")
        spawn_mock.assert_called_once()

        # 3. Patching subprocess.run on remote_dispatch is honored in _verify_orca_rules_digest_bounded
        # via _rd_attr("subprocess").
        sentinel_run = MagicMock()
        with patch.object(remote_dispatch.subprocess, "run", sentinel_run):
            self.assertIs(orca_remote_exec._rd_attr("subprocess").run, sentinel_run)

        # 4. Patching MAX_MISSING_POLL_S on remote_dispatch vs orca_remote_exec both resolve cleanly.
        with patch.object(remote_dispatch, "MAX_MISSING_POLL_S", 7.5):
            self.assertEqual(orca_remote_exec._rd_attr("MAX_MISSING_POLL_S"), 7.5)
        with patch.object(orca_remote_exec, "MAX_MISSING_POLL_S", 3.5):
            self.assertEqual(orca_remote_exec._rd_attr("MAX_MISSING_POLL_S"), 3.5)

        # 5. Patching pending path helper on remote_dispatch is honored by _read_remote_orca_oauth_pending.
        with tempfile.TemporaryDirectory() as tmp:
            real_tmp = Path(os.path.realpath(tmp))
            os.chmod(real_tmp, 0o700)
            target = real_tmp / "custom-pending.json"
            with patch.object(remote_dispatch, "_remote_orca_oauth_pending_path", return_value=target) as path_mock:
                state, doc = orca_remote_exec._read_remote_orca_oauth_pending(real_tmp, "remote-a")
            self.assertEqual((state, doc), ("absent", None))
            path_mock.assert_called_once_with(real_tmp, "remote-a")

    def test_vm_monkeypatch_facade_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real_tmp = Path(os.path.realpath(tmp))
            cfg_dir = real_tmp / "cfg"
            repo_dir = real_tmp / "repo"
            state_dir = real_tmp / "state"
            cfg_dir.mkdir()
            repo_dir.mkdir()
            state_dir.mkdir()

            # 1. Patching _VMWriterRunLease and vm_adapter on remote_dispatch is honored inside _vm_writer_components.
            fake_lease_instance = MagicMock()
            fake_lease_cls = MagicMock(return_value=fake_lease_instance)
            fake_breaker = MagicMock()
            fake_writer = MagicMock()
            fake_vm_adapter = types.SimpleNamespace(
                KEYLESS_ENV_ALLOWLIST=("PROVIDER_REPO",),
                VMPlaneBreaker=MagicMock(return_value=fake_breaker),
                VMWriterAdapter=MagicMock(return_value=fake_writer),
            )
            with (
                patch.object(remote_dispatch, "_VMWriterRunLease", fake_lease_cls),
                patch.object(remote_dispatch, "vm_adapter", fake_vm_adapter),
            ):
                lease, breaker, writer = vm_remote_exec._vm_writer_components(
                    cfg_dir, str(repo_dir), str(state_dir)
                )
            self.assertIs(lease, fake_lease_instance)
            self.assertIs(breaker, fake_breaker)
            self.assertIs(writer, fake_writer)
            fake_lease_instance._validated_entry.assert_called_once()

            # 2. Patching _vm_writer_components on remote_dispatch is honored via _rd_attr.
            sentinel_components = (object(), object(), object())
            with patch.object(remote_dispatch, "_vm_writer_components", return_value=sentinel_components) as comp_mock:
                got = vm_remote_exec._rd_attr("_vm_writer_components")(cfg_dir, str(repo_dir), str(state_dir))
            self.assertIs(got, sentinel_components)
            comp_mock.assert_called_once()

            # 3. Patching VM_FREE_PLACEMENT on remote_dispatch is honored inside _uses_vm_free_writer.
            rec = exec_local.DispatchRecord(
                task_id="t1",
                node_id="n1",
                node_type="implement",
                agent="codex",
                model="gpt-5",
                effort="medium",
                account_handle="acct",
                family="openai",
                attempt_id=1,
                target_repo_key="repo",
                base_sha="a" * 40,
                owned_files=("a.py",),
                spec_text="spec",
                lane="vm-free",
            )
            with patch.object(remote_dispatch, "VM_FREE_PLACEMENT", "custom_vm_placement"):
                self.assertTrue(vm_remote_exec._uses_vm_free_writer(rec, "custom_vm_placement"))
                self.assertFalse(vm_remote_exec._uses_vm_free_writer(rec, "vm_free"))

    def test_remote_dispatch_line_count_regression_guard(self) -> None:
        rd_path = SRC_DIR / "workro" / "remote_dispatch.py"
        rd_loc = len(rd_path.read_text(encoding="utf-8").splitlines())
        self.assertLess(
            rd_loc,
            MAX_REMOTE_DISPATCH_LOC,
            f"Expected src/workro/remote_dispatch.py < {MAX_REMOTE_DISPATCH_LOC} LOC, got {rd_loc}",
        )
        for new_mod in ("orca_remote_exec.py", "vm_remote_exec.py"):
            mod_path = SRC_DIR / "workro" / new_mod
            self.assertTrue(mod_path.is_file(), f"Missing extracted module {mod_path}")
            # Confirm valid Python AST with zero syntax errors.
            ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))


if __name__ == "__main__":
    unittest.main()
