"""Sprint-9 s9-vm-writer-wire: vm_free implement dispatch through vm_adapter.VMWriterAdapter.

Synthetic fixtures only: fake lease adapter and fake plane breaker, no network and no real VM.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import tarfile
from pathlib import Path
import tempfile
from typing import Any, Dict, List, Optional
import unittest
from unittest.mock import patch

from tests import test_keyless_entry
from tests._helpers_remote_dispatch import write_repo_policy
from workro import dispatch, exec_local, remote_dispatch, vm_adapter
from workro.ledger import Ledger

_REAL_BUILD_TARBALL = remote_dispatch._build_vm_writer_tarball

REPO = "example/vm-writer"
BASE_SHA = "0123456789abcdef0123456789abcdef01234567"
HEAD_SHA = "89abcdef0123456789abcdef0123456789abcdef"
NOW = 1_700_000_000.0


class FakeLease(vm_adapter.VMLeaseAdapter):
    """Synthetic lease entry: records calls, never spawns a process."""

    def __init__(self, log: List[str], *, acquire: str = "leased", release: str = "released",
                 run: Optional[vm_adapter.RunResult] = None, on_run=None):
        self.log = log
        self.acquire_timeout = vm_adapter.DEFAULT_ACQUIRE_TIMEOUT_S
        self._acquire_status = acquire
        self._release_status = release
        self._run = run or vm_adapter.RunResult(status="exited", exit_code=0, stdout=json.dumps({"patch": "synthetic"}))
        self._on_run = on_run

    def acquire(self, args=(), *, timeout=None):
        self.log.append("acquire")
        handle = "vm-handle-1" if self._acquire_status == "leased" else None
        return vm_adapter._with_raw_rc(vm_adapter.LeaseResult(self._acquire_status, handle=handle, reason=self._acquire_status), None if self._acquire_status == "unknown" else 0)

    def run(self, lease, args=(), *, suite_timeout, run_overhead_s=0.0, max_output_bytes=0):
        self.log.append("run")
        self.run_args = list(args)
        if self._on_run:
            self._on_run()
        return self._run

    def release(self, lease, args=(), *, timeout=None):
        self.log.append("release")
        object.__setattr__(lease, "_consumed", True)
        return vm_adapter.LeaseResult(self._release_status, handle=lease.handle, reason=self._release_status)


class FakeBreaker(vm_adapter.VMPlaneBreaker):
    def __init__(self, log: List[str], *, open_: bool = False):
        self.log, self.open_ = log, open_

    def _status(self):
        if self.open_:
            return vm_adapter.PlaneBreakerStatus(plane="vm", open=True, allow_routing=False, reason="vm_plane_breaker_open")
        return vm_adapter.PlaneBreakerStatus(plane="vm", open=False, allow_routing=True)

    def check(self, plane=vm_adapter.VM_PLANE, *, now=None, dry_run=False):
        self.log.append("breaker_check")
        return self._status()

    def record_provider_rc(self, rc, *, now=None):
        self.log.append(f"breaker_rc:{rc}")
        return self._status()


class VMWriterDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        write_repo_policy(self.config_dir, REPO, local_only=False)
        self.ledger = Ledger(str(self.root / "state"))
        self.log: List[str] = []
        self.built = 0
        self.lease = FakeLease(self.log)
        self.breaker = FakeBreaker(self.log)
        self.ledger_types_at_run: List[str] = []
        self.lease._on_run = lambda: self.ledger_types_at_run.extend(self._types())
        self._patch(remote_dispatch, "_build_vm_writer_context", self._fake_context)
        self._patch(vm_adapter, "export_and_push_vm_commit", self._fake_push)
        self.tarballs: List[tuple] = []
        self._patch(remote_dispatch, "_build_vm_writer_tarball", self._fake_tarball)

    def _fake_tarball(self, base_repo, base_sha, out_dir):
        path = Path(out_dir) / f"synthetic-{len(self.tarballs)}.tar"
        path.write_bytes(b"synthetic")
        self.tarballs.append((base_repo, base_sha, str(path)))
        return str(path)

    def _patch(self, target, name, value) -> None:
        p = patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)

    def _fake_context(self, dispatch, ledger, config_dir):
        self.built += 1
        writer = vm_adapter.VMWriterAdapter(lease_adapter=self.lease, breaker=self.breaker)
        return remote_dispatch._VMWriterContext(writer, self.breaker, str(self.root / "repo"), "https://example.invalid/vm-writer.git"), None

    def _fake_push(self, **kw):
        self.log.append("push")
        return vm_adapter.VMDeliveryResult(True, kw["branch_out"], sha=HEAD_SHA)

    def _record(self, *, node_type: str = "implement", attempt: int = 1) -> exec_local.DispatchRecord:
        return exec_local.DispatchRecord(
            node_id="vm-impl", task_id="vm-impl", attempt_id=attempt, lane="instabox-vm-writer",
            agent="codex", model="gpt-5-codex", effort="high", account_handle="acct-vm1",
            target_repo_key=REPO, base_sha=BASE_SHA, owned_files=("src/app.py",),
            spec_text="Bounded synthetic fixture", node_type=node_type, family="openai", fence=attempt,
        )

    def _node(self, **extra: Any) -> Dict[str, Any]:
        return {"id": "vm-impl", "goal": "Edit src/app.py", "verify_commands": ["python3 scripts/leak_scan.py"], **extra}

    def _run(self, record=None, *, node=None, placement: str = "vm_free", handover=None):
        return remote_dispatch.execute_remote(
            record or self._record(), placement=placement, ledger=self.ledger, handover=handover,
            node=self._node() if node is None else node, config_dir=self.config_dir, now=NOW, timeout_s=600,
        )

    def _types(self) -> List[str]:
        return [ev["type"] for ev in self.ledger.read_events() if ev.get("node") == "vm-impl"]

    def _assert_refused_without_side_effects(self, result, reason: str) -> None:
        self.assertEqual((result.status, result.reason, result.submitted), ("rejected", reason, False))
        self.assertEqual(self._types(), [])
        self.assertNotIn("acquire", self.log)
        self.assertNotIn("push", self.log)

    def test_happy_path_ledger_order_write_ahead_submit_receipt(self) -> None:
        result = self._run()
        self.assertEqual((result.status, result.submitted, result.slot_kept), ("completed", True, False), result)
        self.assertEqual(self._types(), ["claim", "submit", "receipt"])
        claim, submit, receipt = [ev for ev in self.ledger.read_events() if ev.get("node") == "vm-impl"]
        self.assertEqual(claim["state"], "write_ahead")
        self.assertEqual((submit["state"], submit["placement"], submit["branch"]), ("submitted", "vm_free", "workro/vm-impl"))
        self.assertEqual((receipt["state"], receipt["commit"]), ("completed", HEAD_SHA))
        # The submit row is durable before the VM writer runs.
        self.assertEqual(self.ledger_types_at_run, ["claim", "submit"])
        self.assertEqual([x for x in self.log if x in ("acquire", "run", "push", "release")], ["acquire", "run", "push", "release"])
        self.assertEqual(result.branch, "workro/vm-impl")
        # Run arguments follow the keyless_entry `run` parser; the tarball is archived from the pinned base.
        (repo, sha, tar), = self.tarballs
        self.assertEqual((repo, sha), (str(self.root / "repo"), BASE_SHA))
        self.assertEqual(self.lease.run_args[:4], ["--task-id", "vm-impl-a1-f1", "--max-turns", self.lease.run_args[3]])
        self.assertEqual(self.lease.run_args[4:], ["--tarball", tar, "--suite-cmd", "( python3 scripts/leak_scan.py )"])
        for flag in ("--repo", "--base", "--branch", "--prompt-file"):
            self.assertNotIn(flag, self.lease.run_args)
        self.assertFalse(os.path.exists(tar), "tarball is removed after the run")

    def test_missing_verify_commands_refuses_before_claim(self) -> None:
        result = self._run(node={"id": "vm-impl", "goal": "Edit src/app.py"})
        self._assert_refused_without_side_effects(result, "missing_verify_commands")
        self.assertEqual(self.tarballs, [])

    def test_tarball_failure_refuses_before_claim(self) -> None:
        self._patch(remote_dispatch, "_build_vm_writer_tarball", lambda *a: None)
        result = self._run()
        self._assert_refused_without_side_effects(result, "vm_tarball_failed")

    def test_build_tarball_archives_pinned_base_and_fails_closed(self) -> None:
        from tests.test_vm_adapter import _git, _init_test_git_repos
        _, base, base_sha = _init_test_git_repos(self.root)
        (base / "src" / "app.py").write_text("def greet():\n    return 'later'\n", encoding="utf-8")
        _git(base, "commit", "-q", "-am", "later")
        out = self.root / "tars"
        out.mkdir()
        path = _REAL_BUILD_TARBALL(str(base), base_sha, str(out))
        self.assertIsNotNone(path)
        with tarfile.open(path) as tf:
            names = [m.name for m in tf.getmembers()]
            self.assertIn("src/app.py", names)
            self.assertEqual(tf.extractfile("src/app.py").read(), b"def greet():\n    return 'hi'\n")
        self.assertIsNone(_REAL_BUILD_TARBALL(str(base), "f" * 40, str(out)))
        self.assertIsNone(_REAL_BUILD_TARBALL(str(self.root / "missing"), base_sha, str(out)))
        self.assertEqual(sorted(p.name for p in out.iterdir()), [Path(path).name])

    def test_restricted_data_level_refuses_before_submit(self) -> None:
        result = self._run(node=self._node(data_level="restricted"))
        self._assert_refused_without_side_effects(result, "data_level_local_only")
        self.assertEqual(self.built, 0)

    def test_restricted_handover_refuses_before_submit(self) -> None:
        result = self._run(handover={"node": "vm-impl", "data_level": "restricted"})
        self._assert_refused_without_side_effects(result, "data_level_local_only")

    def test_local_only_repo_policy_refuses_before_submit(self) -> None:
        write_repo_policy(self.config_dir, REPO, local_only=True)
        result = self._run()
        self._assert_refused_without_side_effects(result, "repo_policy_local_only")
        self.assertEqual(self.built, 0)

    def test_local_only_flip_before_submit_refuses_submit(self) -> None:
        def flip():
            write_repo_policy(self.config_dir, REPO, local_only=True)
            return None
        orig_acquire = self.lease.acquire

        def acquire(args=(), *, timeout=None):
            flip()
            return orig_acquire(args, timeout=timeout)
        self.lease.acquire = acquire
        result = self._run()
        self.assertEqual((result.status, result.reason), ("before_submit_point", "repo_policy_local_only"), result)
        self.assertEqual(self._types(), ["claim", "receipt"])
        self.assertNotIn("run", self.log)
        self.assertIn("release", self.log)

    def test_breaker_open_refuses_without_claim(self) -> None:
        self.breaker.open_ = True
        result = self._run()
        self._assert_refused_without_side_effects(result, "vm_plane_breaker_open")

    def test_uncertain_acquire_records_unknown_submitted_and_holds_slot(self) -> None:
        self.lease._acquire_status = "unknown"
        result = self._run()
        self.assertEqual((result.status, result.reason, result.slot_kept), ("unknown_submitted", "vm_acquire_unconfirmed", True), result)
        self.assertEqual(self._types(), ["claim", "unknown_submitted"])
        self.assertNotIn("run", self.log)
        # The slot stays held: a retry of the same task is refused.
        self.assertEqual(exec_local._check_ledger_dispatch_allowed(self.ledger, self._record(attempt=2)), "prior_attempt_unknown_submitted")
        retry = self._run(self._record(attempt=2))
        self.assertEqual((retry.status, retry.reason), ("rejected", "prior_attempt_unknown_submitted"))
        self.assertEqual(self.log.count("acquire"), 1)

    def test_uncertain_release_records_unknown_submitted_and_holds_slot(self) -> None:
        self.lease._release_status = "unknown"
        result = self._run()
        self.assertEqual((result.status, result.reason, result.slot_kept, result.submitted), ("unknown_submitted", "vm_release_unconfirmed", True, True), result)
        self.assertEqual(self._types(), ["claim", "submit", "unknown_submitted"])

    def test_writer_failure_after_submit_records_failed_receipt(self) -> None:
        self.lease._run = vm_adapter.RunResult(status="exited", exit_code=3)
        result = self._run()
        self.assertEqual((result.status, result.reason, result.submitted), ("failed", "writer_exit_3", True), result)
        self.assertFalse(result.slot_kept)
        self.assertEqual(self._types(), ["claim", "submit", "receipt", "worker_release", "release"])
        receipt, worker_release, release = self.ledger.read_events()[-3:]
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual((worker_release["status"], worker_release["sample_ref"]), ("released", receipt["sample_ref"]))
        self.assertEqual(release["status"], "attempt_failed")
        # Confirmed release frees the vm_free slot and lets a retry proceed.
        events = self.ledger.read_events()
        self.assertEqual(dispatch.count_inflight_dispatches(events, placement="vm_free"), 0)
        self.assertIsNone(exec_local._check_ledger_dispatch_allowed(self.ledger, self._record(attempt=2)))
        self.lease._run = vm_adapter.RunResult(status="exited", exit_code=0, stdout=json.dumps({"patch": "synthetic"}))
        retry = self._run(self._record(attempt=2))
        self.assertEqual(retry.status, "completed", retry)

    def test_write_ahead_claim_blocks_retry_when_acquire_aborts(self) -> None:
        def boom(args=(), *, timeout=None):
            self.log.append("acquire")
            raise KeyboardInterrupt("synthetic abort")
        self.lease.acquire = boom
        with self.assertRaises(KeyboardInterrupt):
            self._run()
        self.assertEqual(self._types(), ["claim"])
        claim = self.ledger.read_events()[-1]
        self.assertTrue(exec_local._is_write_ahead_claim(claim), claim)
        self.assertEqual(exec_local._check_ledger_dispatch_allowed(self.ledger, self._record(attempt=2)), "prior_attempt_pending_claim")
        retry = self._run(self._record(attempt=2))
        self.assertEqual((retry.status, retry.reason), ("rejected", "prior_attempt_pending_claim"))
        self.assertEqual(self.log.count("acquire"), 1)

    def test_rework_with_moved_base_refuses_before_launch(self) -> None:
        self.assertEqual(self._run().status, "completed")
        self.ledger.append({"type": "reject", "graph": "vm-impl", "node": "vm-impl", "attempt": 1, "fence": 1,
                            "reason": "review_rework", "commit": HEAD_SHA, "timestamp": NOW + 1})
        acquired = self.log.count("acquire")
        before = self._types()
        result = self._run(self._record(attempt=2))
        self.assertEqual((result.status, result.reason, result.submitted), ("rejected", "rework_base_moved", False), result)
        self.assertEqual(self.log.count("acquire"), acquired)
        self.assertEqual(self._types(), before)

    def test_rework_from_rejected_commit_runs_on_that_base(self) -> None:
        self.assertEqual(self._run().status, "completed")
        self.ledger.append({"type": "reject", "graph": "vm-impl", "node": "vm-impl", "attempt": 1, "fence": 1,
                            "reason": "review_rework", "commit": HEAD_SHA, "timestamp": NOW + 1})
        record = exec_local.DispatchRecord(**{**self._record(attempt=2).__dict__, "base_sha": HEAD_SHA})
        result = self._run(record)
        self.assertEqual(result.status, "completed", result)
        self.assertEqual(self.ledger.read_events()[-1]["status"], "completed")

    def test_handover_verify_commands_checked_for_vm_suitability(self) -> None:
        result = self._run(node={"id": "vm-impl", "goal": "Edit src/app.py"},
                           handover={"node": "vm-impl", "data_level": "normal", "verify_commands": ["pytest"]})
        self._assert_refused_without_side_effects(result, "vm_unsuitable_verify_env")

    def test_untrusted_provider_reason_is_not_copied_into_ledger(self) -> None:
        self.lease._run = vm_adapter.RunResult(status="error", error="leak " + "/".join(("", "ho" + "me", "someone", ".ssh", "id_rsa")))
        result = self._run()
        self.assertEqual(result.reason, "vm_writer_failed")
        self.assertNotIn(".ssh", json.dumps(self.ledger.read_events()))

    def test_review_node_on_vm_free_is_not_routed_through_writer(self) -> None:
        with patch.object(remote_dispatch, "_execute_vm_free_writer", side_effect=AssertionError("writer")), \
                patch.object(vm_adapter.VMWriterAdapter, "execute", side_effect=AssertionError("writer")):
            result = self._run(self._record(node_type="review"))
        self.assertEqual(result.status, "rejected")
        self.assertEqual(self.built, 0)
        self.assertEqual(self.log, [])

    def test_other_placements_do_not_use_writer(self) -> None:
        for placement, agent in (("agy_cloud", "agy"), ("claude_cloud", "claude"), ("remote-a", "agy"), ("remote-a", "codex"), ("cursor_cloud", "cursor")):
            with self.subTest(placement=placement, agent=agent), \
                    patch.object(remote_dispatch, "_execute_vm_free_writer", side_effect=AssertionError("writer")), \
                    patch.object(vm_adapter.VMWriterAdapter, "execute", side_effect=AssertionError("writer")):
                record = exec_local.DispatchRecord(**{**self._record().__dict__, "agent": agent})
                result = self._run(record, placement=placement)
                self.assertEqual(result.status, "rejected")
        self.assertEqual(self.built, 0)
        self.assertEqual(self.log, [])


_SYNTHETIC_EXEC_LINE = """    print('{"v":1,"status":"exited","exit_code":0,"error":null,"oom_killed":null}')"""
_PATCHED_EXEC_LINE = """    print((root / 'exec').read_text())"""
_PATCHED_PUSH_LINE = """elif args[1] == 'push':
    import shutil
    shutil.copyfile(args[3], root / 'pushed.tar')
elif args[1] not in ('push', 'delete'):"""


class VMWriterRealEntryDispatchTests(unittest.TestCase):
    """vm_free implement dispatch through the bundled keyless_entry `run` parser and its synthetic provider."""

    def setUp(self) -> None:
        # Same synthetic instabox provider, state and env as test_writer_args_free_selection_and_plain_provider_lifecycle.
        test_keyless_entry.InstaboxEntryTests.setUp(self)
        text = self.provider.read_text()
        self.assertIn(_SYNTHETIC_EXEC_LINE, text)
        self.assertIn("elif args[1] not in ('push', 'delete'):", text)
        text = text.replace(_SYNTHETIC_EXEC_LINE, _PATCHED_EXEC_LINE).replace(
            "elif args[1] not in ('push', 'delete'):", _PATCHED_PUSH_LINE)
        self.provider.write_text(text)
        patch_text = ("diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n"
                      "@@ -1,2 +1,2 @@\n def greet():\n-    return 'hi'\n+    return 'hello'\n")
        (self.root / "exec").write_text(json.dumps({"v": 1, "status": "exited", "exit_code": 0, "error": None,
                                                    "oom_killed": None, "stdout": json.dumps({"patch": patch_text})}))
        from tests.test_vm_adapter import _init_test_git_repos
        self.bare, self.base, self.base_sha = _init_test_git_repos(self.root)
        self.adapter_cfg = test_keyless_entry._write_adapter_config(self.root, provider_cmd=self.provider)
        self.config_dir = self.root / "dispatch-config"
        self.config_dir.mkdir()
        write_repo_policy(self.config_dir, REPO, local_only=False)
        self.ledger = Ledger(str(self.root / "ledger-state"))
        self.breaker_log: List[str] = []
        p = patch.object(remote_dispatch, "_build_vm_writer_context", self._context)
        p.start()
        self.addCleanup(p.stop)

    def _context(self, dispatch_rec, ledger, config_dir):
        lease = vm_adapter.VMLeaseAdapter(config_dir=self.adapter_cfg, env=self.env,
                                          env_allowlist=vm_adapter.KEYLESS_ENV_ALLOWLIST)
        breaker = FakeBreaker(self.breaker_log)
        writer = vm_adapter.VMWriterAdapter(lease_adapter=lease, breaker=breaker)
        return remote_dispatch._VMWriterContext(writer, breaker, str(self.base), str(self.bare)), None

    def test_vm_free_implement_reaches_completed_receipt_through_real_entry_parser(self) -> None:
        record = exec_local.DispatchRecord(
            node_id="vm-impl", task_id="vm-impl", attempt_id=1, lane="instabox-vm-writer",
            agent="codex", model="gpt-5-codex", effort="high", account_handle="acct-vm1",
            target_repo_key=REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Bounded synthetic fixture", node_type="implement", family="openai", fence=1,
        )
        node = {"id": "vm-impl", "goal": "Edit src/app.py", "verify_commands": ["python3 scripts/leak_scan.py"]}
        result = remote_dispatch.execute_remote(record, placement="vm_free", ledger=self.ledger, node=node,
                                                config_dir=self.config_dir, now=NOW, timeout_s=600)
        events = [ev for ev in self.ledger.read_events() if ev.get("node") == "vm-impl"]
        self.assertNotIn("invalid_run_args", json.dumps(events))
        self.assertEqual((result.status, result.submitted), ("completed", True), (result, events))
        self.assertEqual([ev["type"] for ev in events], ["claim", "submit", "receipt"])
        receipt = events[-1]
        self.assertEqual((receipt["state"], receipt["status"]), ("completed", "completed"))
        pushed = subprocess.run(["git", "--git-dir", str(self.bare), "rev-parse", "refs/heads/workro/vm-impl"],
                                capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(receipt["commit"], pushed)
        calls = [json.loads(line)[0] for line in (self.root / "calls").read_text().splitlines()]
        self.assertEqual([argv[1] for argv in calls[1:]], ["accounts", "caps", "slots", "create", "push", "exec-json", "delete"])
        exec_argv = calls[6]
        self.assertEqual(exec_argv[3], "600")
        self.assertIn(shlex.quote("( python3 scripts/leak_scan.py )"), exec_argv[4])
        # The pushed tarball is the pinned base tree, and the dispatch-side copy is cleaned up.
        with tarfile.open(self.root / "pushed.tar") as tf:
            self.assertEqual(tf.extractfile("src/app.py").read(), b"def greet():\n    return 'hi'\n")
        self.assertEqual(list((self.root / "ledger-state").rglob("vm-writer-*.tar")), [])


if __name__ == "__main__":
    unittest.main()
