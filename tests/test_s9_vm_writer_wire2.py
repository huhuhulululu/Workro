"""Sprint-9 s9-vm-writer-wire-2: free-VM writer wiring in remote_dispatch (synthetic fakes only).

No network and no real VM: the keyless lease entry subprocess, the VM-plane breaker and the
commit delivery are replaced by in-process fakes. Temp dirs are resolved with os.path.realpath.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import resource
import shutil
import signal
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Tuple
import unittest
from unittest.mock import patch

from scripts.vm import keyless_entry
from tests._helpers_remote_dispatch import write_repo_policy
from workro import dispatch as workro_dispatch
from workro import exec_local, remote_dispatch, vm_adapter, vm_writer_cmd
from workro.ledger import Ledger

REPO = "example/vm-writer-fixture"
HANDLE = "h-synth-0001"
VERIFY = ["python3 -B scripts/check_fixture.py", "python3 scripts/leak_scan.py"]
PUSH_URL = "https://git.example.invalid/example/vm-writer-fixture.git"
HEAD_SHA = "c" * 40
TS = 1700000000.0


def _git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", os.defpath), "HOME": str(cwd),
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Synth", "GIT_AUTHOR_EMAIL": "synth",
        "GIT_COMMITTER_NAME": "Synth", "GIT_COMMITTER_EMAIL": "synth",
        "GIT_AUTHOR_DATE": "2023-11-14T22:13:20Z", "GIT_COMMITTER_DATE": "2023-11-14T22:13:20Z",
    }
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


class FakeLease(vm_adapter.VMLeaseAdapter):
    """Real acquire/run/release mapping; only the entry subprocess is replaced (see _fake_run_capped)."""

    def __init__(self, entry: str) -> None:  # noqa: D107 - deliberately skips operator config loading
        self.entry, self.provider_cmd = entry, None
        self.timeout, self.acquire_timeout, self.max_output_bytes = 30.0, 90.0, 65536
        self._child_env, self._legacy_ssh_key_present, self._env_is_implicit = {}, False, False


class FakeBreaker(vm_adapter.VMPlaneBreaker):
    def __init__(self, *, is_open: bool = False) -> None:  # noqa: D107 - no breaker script needed
        self.is_open, self.checks, self.recorded = is_open, 0, []

    def check(self, plane: str = vm_adapter.VM_PLANE, *, now: Optional[int] = None, dry_run: bool = False) -> vm_adapter.PlaneBreakerStatus:
        self.checks += 1
        return vm_adapter.PlaneBreakerStatus(plane=plane, open=self.is_open, allow_routing=not self.is_open,
                                             reason="vm_plane_breaker_open" if self.is_open else "ok")

    def record_provider_rc(self, rc: int, *, now: Optional[int] = None) -> vm_adapter.PlaneBreakerStatus:
        self.recorded.append(rc)
        return self.check()


class VMFreeWriterWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="s9vmw-")))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        self.state_dir = self.root / "state"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        (self.repo / "app.py").write_text("print('synthetic')\n", encoding="utf-8")
        _git(self.repo, "add", "app.py")
        _git(self.repo, "commit", "-q", "-m", "synthetic base")
        self.base_sha = _git(self.repo, "rev-parse", "HEAD")
        write_repo_policy(self.config_dir, REPO)
        (self.config_dir / "local-exec.json").write_text(json.dumps({
            "repos": {REPO: str(self.repo)}, "repo_push_urls": {REPO: PUSH_URL},
        }), encoding="utf-8")
        self.entry = self.root / "keyless-entry"
        self.entry.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        self.entry.chmod(0o700)
        self.ledger = Ledger(str(self.state_dir))
        self.breaker = FakeBreaker()
        self.calls: List[List[str]] = []
        self.replies: Dict[str, Tuple[Optional[int], Dict[str, Any]]] = {
            "acquire": (0, {"status": "leased", "handle": HANDLE}),
            "run": (0, {"status": "exited", "exit_code": 0, "stdout": json.dumps({"patch": "synthetic patch\n"})}),
            "release": (0, {"status": "released"}),
        }
        self.deliveries: List[Dict[str, Any]] = []
        self.seen_tarball: List[bool] = []
        for target, attr, fake in (
            (remote_dispatch, "_default_vm_writer_parts", lambda **kw: (FakeLease(str(self.entry)), self.breaker)),
            (vm_adapter, "_run_capped_detail", self._fake_run_capped),
            (vm_adapter, "export_and_push_vm_commit", self._fake_delivery),
        ):
            p = patch.object(target, attr, fake)
            p.start()
            self.addCleanup(p.stop)

    def _fake_run_capped(self, argv, timeout, env, max_bytes):
        argv = list(argv)
        self.calls.append(argv)
        if argv[1] == "run":
            self.seen_tarball.append(os.path.isfile(argv[argv.index("--tarball") + 1]))
        rc, doc = self.replies[argv[1]]
        return rc, json.dumps(doc).encode("utf-8"), None

    def write_local_exec(self, **extra: Any) -> None:
        (self.config_dir / "local-exec.json").write_text(json.dumps({
            "repos": {REPO: str(self.repo)}, "repo_push_urls": {REPO: PUSH_URL}, **extra,
        }), encoding="utf-8")

    def _fake_delivery(self, **kw):
        self.deliveries.append(kw)
        return vm_adapter.VMDeliveryResult(ok=True, branch=kw["branch_out"], sha=HEAD_SHA)

    def record(self, **overrides: Any) -> exec_local.DispatchRecord:
        fields: Dict[str, Any] = dict(
            node_id="s9vmw-impl", task_id="s9vmw-impl", attempt_id=1, lane="vm-free-writer",
            agent="codex", model="gpt-6.2-sol", effort="high", account_handle="acct-vm1",
            target_repo_key=REPO, base_sha=self.base_sha, owned_files=("app.py",),
            spec_text="Synthetic bounded fixture", node_type="implement", family="openai", fence=1,
        )
        fields.update(overrides)
        return exec_local.DispatchRecord(**fields)

    def run_writer(self, rec=None, *, handover=None, node=None, **kw):
        handover = {"data_level": "normal", "verify_commands": VERIFY} if handover is None else handover
        return remote_dispatch.execute_remote(rec or self.record(), placement="vm_free", ledger=self.ledger,
                                              handover=handover, node=node, config_dir=self.config_dir, now=TS, **kw)

    def spec_files(self) -> List[Path]:
        return sorted((self.state_dir).rglob("*.spec.txt")) if self.state_dir.exists() else []

    def events(self) -> List[Dict[str, Any]]:
        return self.ledger.read_events()

    def assert_clean_reject(self, result, reason: str) -> None:
        self.assertEqual((result.status, result.reason), ("rejected", reason))
        self.assertFalse(result.submitted)
        self.assertEqual(self.spec_files(), [])
        self.assertEqual(self.events(), [])
        self.assertEqual(self.calls, [])
        tar_dir = self.state_dir / "vm-writer"
        self.assertEqual(sorted(tar_dir.iterdir()) if tar_dir.exists() else [], [])

    def assert_happy(self, result) -> None:
        self.assertEqual(result.status, "completed", result)
        self.assertTrue(result.submitted)
        evs = self.events()
        self.assertEqual([e["type"] for e in evs], ["claim", "submit", "receipt"])
        claim, submit, receipt = evs
        self.assertEqual((claim["state"], claim["placement"], claim["attempt"]), ("write_ahead", "vm_free", 1))
        self.assertTrue(claim["reason"].startswith("write_ahead_entry:"))
        self.assertEqual((submit["state"], submit["sample_ref"], submit["branch"]), ("submitted", "s9vmw-impl-a1-f1", "workro/s9vmw-impl"))
        self.assertEqual((receipt["state"], receipt["status"], receipt["commit"], receipt["exit_code"]), ("completed", "completed", HEAD_SHA, 0))
        self.assertEqual(receipt["sample_ref"], submit["sample_ref"])
        self.assertEqual(len(self.spec_files()), 1)
        # Terminal receipt closes the claim and submit; nothing leaks into the next dispatch check.
        self.assertIsNone(exec_local._check_ledger_dispatch_allowed(self.ledger, self.record(attempt_id=2, fence=2)))
        self.assertEqual(workro_dispatch.count_inflight_dispatches(evs, placement="vm_free"), 0)

    def test_happy_path_ledger_order_and_exact_run_arguments(self) -> None:
        result = self.run_writer()
        self.assert_happy(result)
        self.assertEqual([c[1] for c in self.calls], ["acquire", "run", "release"])
        run_argv = self.calls[1]
        tarball = str(self.state_dir / "vm-writer" / "s9vmw-impl-a1-f1.tar.gz")
        self.assertEqual(run_argv, [
            str(self.entry), "run", HANDLE, "--task-id", "s9vmw-impl-a1-f1", "--max-turns", "40",
            "--tarball", tarball, "--suite-cmd", vm_writer_cmd.build_vm_writer_suite_cmd(VERIFY), "--timeout", "600",
        ])
        parsed = keyless_entry._build_parser().parse_args(run_argv[1:])
        self.assertEqual((parsed.verb, parsed.handle, parsed.tarball, parsed.timeout, parsed.vm_accept), ("run", HANDLE, tarball, "600", False))
        self.assertEqual(parsed.suite_cmd, vm_writer_cmd.build_vm_writer_suite_cmd(VERIFY))
        self.assertIsNone(keyless_entry._compute_operation_budget(parsed)[2])
        # The real tarball builder archived the pinned base before the run and it is removed afterwards.
        self.assertEqual(self.seen_tarball, [True])
        self.assertFalse(os.path.exists(tarball))
        self.assertEqual(len(self.deliveries), 1)
        self.assertEqual((self.deliveries[0]["base_sha"], self.deliveries[0]["push_url"], self.deliveries[0]["branch_out"]),
                         (self.base_sha, PUSH_URL, "workro/s9vmw-impl"))
        self.assertEqual(self.deliveries[0]["base_repo"], str(self.repo))

    def test_restricted_data_level_refuses_before_any_write(self) -> None:
        for handover, node in (
            ({"data_level": "restricted", "verify_commands": VERIFY}, None),
            ({"data_level": "normal", "verify_commands": VERIFY}, {"data_level": "restricted"}),
            ({"data_level": "normal", "verify_commands": VERIFY}, {"data": {"task_local_only": True}}),
        ):
            with self.subTest(handover=handover, node=node):
                self.assert_clean_reject(self.run_writer(handover=handover, node=node), "data_level_local_only")
        self.assertEqual(self.breaker.checks, 0)

    def test_repo_policy_local_only_refuses(self) -> None:
        write_repo_policy(self.config_dir, REPO, local_only=True)
        self.assert_clean_reject(self.run_writer(), "repo_policy_local_only")

    def test_breaker_open_refuses_without_acquire(self) -> None:
        self.breaker.is_open = True
        self.assert_clean_reject(self.run_writer(), "vm_plane_breaker_open")
        self.breaker.is_open = False
        self.assert_happy(self.run_writer())

    def test_issue274_item1_missing_pinned_base_rejects_then_same_attempt_retry_succeeds(self) -> None:
        with patch.object(vm_writer_cmd, "build_vm_writer_tarball", lambda *a, **kw: None):
            self.assert_clean_reject(self.run_writer(), "vm_writer_tarball_failed")
        self.assert_happy(self.run_writer())

    def test_issue274_item1_missing_verify_commands_rejects_then_same_attempt_retry_succeeds(self) -> None:
        self.assert_clean_reject(self.run_writer(handover={"data_level": "normal"}), "missing_verify_commands")
        self.assert_happy(self.run_writer())

    def test_unbuildable_suite_command_rejects_then_retry_succeeds(self) -> None:
        bad = {"data_level": "normal", "verify_commands": ["python3 a.py\npython3 b.py"]}
        self.assert_clean_reject(self.run_writer(handover=bad), "invalid_verify_commands")
        self.assert_happy(self.run_writer())

    def test_gate_after_spec_write_unlinks_spec_then_retry_succeeds(self) -> None:
        calls = []

        def late_reject() -> Optional[str]:
            calls.append(1)
            return "route_changed_at_submit" if len(calls) == 2 else None

        self.assert_clean_reject(self.run_writer(pre_submit_check=late_reject), "route_changed_at_submit")
        self.assertEqual(len(calls), 2)
        self.assert_happy(self.run_writer(pre_submit_check=lambda: None))

    def test_unpinned_base_rejects(self) -> None:
        self.assert_clean_reject(self.run_writer(self.record(base_sha="main")), "missing_base_sha")

    def test_uncertain_acquire_records_unknown_submitted_and_holds_slot(self) -> None:
        self.replies["acquire"] = (1, {})
        result = self.run_writer()
        self.assertEqual((result.status, result.reason, result.slot_kept), ("unknown_submitted", "vm_slot_acquire_uncertain", True))
        evs = self.events()
        self.assertEqual([e["type"] for e in evs], ["claim", "submit", "unknown_submitted"])
        self.assertEqual([c[1] for c in self.calls], ["acquire"])
        self.assertEqual(exec_local._check_ledger_dispatch_allowed(self.ledger, self.record()), "prior_attempt_unknown_submitted")
        self.assertEqual(workro_dispatch.count_inflight_dispatches(evs, placement="vm_free"), 1)

    def test_uncertain_release_records_unknown_submitted_and_holds_slot(self) -> None:
        self.replies["release"] = (1, {})
        result = self.run_writer()
        self.assertEqual((result.status, result.reason), ("unknown_submitted", "vm_slot_release_uncertain"))
        evs = self.events()
        self.assertEqual([e["type"] for e in evs], ["claim", "submit", "unknown_submitted"])
        self.assertEqual(workro_dispatch.count_inflight_dispatches(evs, placement="vm_free"), 1)

    def test_writer_failure_after_submit_records_failed_receipt_and_release(self) -> None:
        self.replies["run"] = (0, {"status": "exited", "exit_code": 3})
        result = self.run_writer()
        self.assertEqual((result.status, result.reason, result.slot_kept), ("failed", "writer_exit_3", False))
        evs = self.events()
        self.assertEqual([(e["type"], e.get("status")) for e in evs],
                         [("claim", "write_ahead"), ("submit", "submitted"), ("receipt", "failed"),
                          ("worker_release", "released"), ("release", "attempt_failed")])
        self.assertEqual(evs[3]["sample_ref"], evs[1]["sample_ref"])
        self.assertEqual([c[1] for c in self.calls], ["acquire", "run", "release"])
        # Confirmed release frees the slot and permits the next attempt.
        self.assertEqual(workro_dispatch.count_inflight_dispatches(evs, placement="vm_free"), 0)
        self.assertIsNone(exec_local._check_ledger_dispatch_allowed(self.ledger, self.record(attempt_id=2, fence=2)))

    def test_ambiguous_create_rc5_at_acquire_holds_slot(self) -> None:
        self.replies["acquire"] = (5, {"ambiguous": True, "reason": "create_unknown"})
        result = self.run_writer()
        self.assertEqual((result.status, result.reason, result.slot_kept), ("unknown_submitted", "vm_slot_acquire_uncertain", True))
        evs = self.events()
        self.assertEqual([(e["type"], e["state"]) for e in evs],
                         [("claim", "write_ahead"), ("submit", "submitted"), ("unknown_submitted", "unknown_submitted")])
        self.assertEqual(self.breaker.recorded, [5])
        self.assertEqual(workro_dispatch.count_inflight_dispatches(evs, placement="vm_free"), 1)
        self.assertIsNotNone(exec_local._check_ledger_dispatch_allowed(self.ledger, self.record(attempt_id=2, fence=2)))

    def test_sigterm_during_acquire_holds_slot(self) -> None:
        real = self._fake_run_capped

        def interrupted(argv, timeout, env, max_bytes):
            if list(argv)[1] == "acquire":
                self.calls.append(list(argv))
                raise vm_adapter._VMSigtermInterrupt("synthetic SIGTERM")
            return real(argv, timeout, env, max_bytes)

        with patch.object(vm_adapter, "_run_capped_detail", interrupted):
            result = self.run_writer()
        self.assertEqual((result.status, result.reason, result.slot_kept), ("unknown_submitted", "vm_slot_acquire_uncertain", True))
        evs = self.events()
        self.assertEqual([e["type"] for e in evs], ["claim", "submit", "unknown_submitted"])
        self.assertEqual(workro_dispatch.count_inflight_dispatches(evs, placement="vm_free"), 1)

    def test_push_credential_is_forwarded_to_delivery(self) -> None:
        self.write_local_exec(push_credential={"host": "git.example.invalid", "helper": "synthetic-helper", "env_passthrough": []})
        self.assert_happy(self.run_writer())
        cred = self.deliveries[0]["push_credential"]
        self.assertIsNotNone(cred)
        self.assertEqual((cred.host, cred.helper), ("git.example.invalid", "synthetic-helper"))
        self.assertEqual(tuple(self.deliveries[0]["credential_repo_roots"]), (str(self.repo),))

    def test_push_credential_host_mismatch_rejects_then_retry_succeeds(self) -> None:
        self.write_local_exec(push_credential={"host": "other.example.invalid", "helper": "synthetic-helper"})
        self.assert_clean_reject(self.run_writer(), "push_credential_host_mismatch")
        self.write_local_exec()
        self.assert_happy(self.run_writer())

    def test_partial_spec_write_is_removed_then_same_attempt_retry_succeeds(self) -> None:
        rec = self.record(spec_text="x" * 16384)
        prev_sig = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        resource.setrlimit(resource.RLIMIT_FSIZE, (4096, hard))
        try:
            result = self.run_writer(rec)
        finally:
            resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
            signal.signal(signal.SIGXFSZ, prev_sig)
        self.assert_clean_reject(result, "spec_setup_failed")
        self.assert_happy(self.run_writer(rec))

    def test_acquire_denied_records_before_submit_point(self) -> None:
        self.replies["acquire"] = (2, {"status": "denied", "reason": "no_capacity"})
        result = self.run_writer()
        self.assertEqual((result.status, result.reason), ("rejected", "no_capacity"))
        self.assertEqual([(e["type"], e["state"]) for e in self.events()], [("claim", "write_ahead"), ("receipt", "before_submit_point")])
        self.assertIsNone(exec_local._check_ledger_dispatch_allowed(self.ledger, self.record(attempt_id=2, fence=2)))

    def test_review_node_on_vm_free_does_not_use_writer_path(self) -> None:
        def boom(*a, **kw):
            raise AssertionError("writer path used for a review node")

        rec = self.record(node_type="review", owned_files=(), tip_sha="d" * 40)
        with patch.object(remote_dispatch, "_execute_vm_free_writer", boom), patch.object(remote_dispatch, "_default_vm_writer_parts", boom):
            result = self.run_writer(rec)
        self.assertNotEqual(result.status, "completed")
        self.assertEqual(self.calls, [])
        self.assertFalse(any(e.get("placement") == "vm_free" and e.get("type") == "submit" for e in self.events()))

    def test_other_placements_do_not_use_writer_path(self) -> None:
        def boom(*a, **kw):
            raise AssertionError("writer path used outside vm_free")

        with patch.object(remote_dispatch, "_execute_vm_free_writer", boom):
            for placement in ("agy_cloud", "remote-a"):
                with self.subTest(placement=placement):
                    remote_dispatch.execute_remote(self.record(agent="agy", model="gemini-2.5-pro", family="google"), placement=placement,
                                                   ledger=self.ledger, handover={"data_level": "normal"}, config_dir=self.config_dir, now=TS)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
