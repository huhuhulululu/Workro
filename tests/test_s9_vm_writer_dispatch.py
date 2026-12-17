"""Sprint-9 part B: vm_free implement dispatch wired to the free-VM writer (fakes only, no network, no VM)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts.vm.keyless_entry import _build_parser as keyless_parser
from tests._helpers_remote_dispatch import write_repo_policy
from tests.cli_harness import CliFlowMixin
from workro import dispatch as dispatch_mod, exec_local, remote_dispatch, vm_adapter, vm_writer_cmd
from workro.ledger import Ledger

VERIFY = ["python3 -c 'print(1)'", "python3 -c 'print(2)'"]
SYNTH_SHA = "c" * 40


class FakeLease(vm_adapter.VMLeaseAdapter):
    def __init__(self, *, acquire="leased", release="released", reason="", on_acquire=None, run_error=None, acquire_rc=None, release_error=None):  # no config read, no real entry
        self.entry, self.acquire_timeout, self.calls = "/fake/vm-entry", 90.0, []
        self._acquire, self._release, self._reason, self._on_acquire, self._run_error = acquire, release, reason, on_acquire, run_error
        self._acquire_rc, self._release_error = acquire_rc, release_error

    def _has_legacy_ssh_key(self):
        return False

    def _validated_entry(self):
        return self.entry

    def acquire(self, args=(), *, timeout=None):
        self.calls.append(["acquire", *args])
        if self._on_acquire:
            self._on_acquire()
        res = vm_adapter.LeaseResult(self._acquire, handle="vmh-1" if self._acquire == "leased" else None, reason=self._reason)
        if self._acquire_rc is not None:
            object.__setattr__(res, "_raw_rc", self._acquire_rc)
        return res

    def run(self, lease, args=(), *, suite_timeout, run_overhead_s=0.0, max_output_bytes=1):
        self.calls.append(["run", lease.handle, *vm_adapter._prepare_run_args(args, suite_timeout)])
        if self._run_error:
            return vm_adapter.RunResult(status="error", exit_code=1, error=self._run_error)
        return vm_adapter.RunResult(status="exited", exit_code=0, stdout=json.dumps({"patch": "synthetic"}))

    def release(self, lease, args=(), *, timeout=None):
        object.__setattr__(lease, "_consumed", True)
        self.calls.append(["release", lease.handle])
        if self._release_error is not None:
            raise self._release_error
        return vm_adapter.LeaseResult(self._release, handle=lease.handle)


class FakeBreaker(vm_adapter.VMPlaneBreaker):
    def __init__(self, *, open_=False):  # no state dir, no legacy script
        self.open_ = open_

    def check(self, plane=vm_adapter.VM_PLANE, *, now=None, dry_run=False):
        return vm_adapter.PlaneBreakerStatus(plane=plane, open=self.open_, allow_routing=not self.open_,
                                             reason="vm_plane_breaker_open" if self.open_ else "ok")

    def record_provider_rc(self, rc, *, now=None):
        return self.check()


def fake_delivery(**kw):
    return vm_adapter.VMDeliveryResult(ok=True, branch=kw["branch_out"], sha=SYNTH_SHA)


class VMWriterDispatchTests(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = Path(os.path.realpath(self.root))
        self.state = os.path.realpath(self.state)
        write_repo_policy(self.config_dir, self.REPO)
        self.ledger = Ledger(self.state)
        self.node = {"verify_commands": list(VERIFY)}
        delivery = patch.object(vm_adapter, "export_and_push_vm_commit", side_effect=fake_delivery)
        delivery.start()
        self.addCleanup(delivery.stop)

    def record(self, node_type="implement", **kw):
        fields = dict(node_id="impl-1", task_id="impl-1", attempt_id=1, lane="vm-writer", agent="codex",
                      model="gpt-5.4", effort="high", account_handle="acct-a1", target_repo_key=self.REPO,
                      base_sha=self.base_sha, owned_files=("src/app.py",), spec_text="Synthetic goal",
                      node_type=node_type, family="openai", fence=1)
        fields.update(kw)
        return exec_local.DispatchRecord(**fields)

    def writer(self, lease=None, breaker=None):
        return vm_adapter.VMWriterAdapter(lease_adapter=lease or FakeLease(), breaker=breaker or FakeBreaker())

    def run_vm(self, writer, *, node=None, handover=None, rec=None):
        return remote_dispatch.execute_remote(rec or self.record(), placement="vm_free", ledger=self.ledger,
                                              node=self.node if node is None else node, handover=handover,
                                              config_dir=self.config_dir, now=1700000000.0, vm_writer=writer)

    def events(self):
        return self.ledger.read_events()

    def spec_files(self):
        return sorted(p for p in Path(self.state).rglob("*.spec.txt"))

    def assert_clean_preclaim(self, res, reason):
        self.assertEqual((res.status, res.reason, res.submitted), ("rejected", reason, False))
        self.assertEqual(self.spec_files(), [])
        self.assertEqual(list(Path(self.state).rglob("*.tar.gz")), [])
        self.assertFalse([e for e in self.events() if e.get("type") in ("claim", "dispatch_failed", "submit")])

    def test_happy_path_ledger_order_and_exact_run_args(self) -> None:
        lease = FakeLease()
        res = self.run_vm(self.writer(lease))
        self.assertEqual((res.status, res.submitted, res.dispatch_id), ("completed", True, "impl-1-a1-f1"))
        evs = self.events()
        self.assertEqual([(e["type"], e.get("state")) for e in evs],
                         [("claim", "write_ahead"), ("submit", "submitted"), ("receipt", "completed")])
        self.assertEqual(evs[2]["commit"], SYNTH_SHA)
        self.assertEqual([c[0] for c in lease.calls], ["acquire", "run", "release"])
        run_argv = lease.calls[1][1:]
        parsed = keyless_parser().parse_args(["run", *run_argv])
        tarball = os.path.join(self.state, "vm_writer", "impl-1-a1-f1.tar.gz")
        self.assertEqual(parsed.handle, "vmh-1")
        self.assertEqual(parsed.tarball, tarball)
        self.assertEqual(parsed.suite_cmd, vm_writer_cmd.build_vm_writer_suite_cmd(VERIFY))
        self.assertFalse(parsed.vm_accept)
        self.assertTrue(1 <= int(parsed.timeout) <= vm_adapter.MAX_SUITE_TIMEOUT_S)
        self.assertEqual(run_argv.count("--tarball") + run_argv.count("--suite-cmd") + run_argv.count("--timeout"), 3)
        self.assertTrue(os.path.isfile(tarball))
        self.assertEqual(len(self.spec_files()), 1)

    def test_restricted_and_local_only_refuse_without_submit(self) -> None:
        lease = FakeLease()
        res = self.run_vm(self.writer(lease), handover={"node": "impl-1", "data_level": "restricted"})
        self.assert_clean_preclaim(res, "data_level_local_only")
        res = self.run_vm(self.writer(lease), node=dict(self.node, data_level="restricted"))
        self.assert_clean_preclaim(res, "data_level_local_only")
        write_repo_policy(self.config_dir, self.REPO, local_only=True)
        res = self.run_vm(self.writer(lease))
        self.assert_clean_preclaim(res, "repo_policy_local_only")
        self.assertEqual(lease.calls, [])

    def test_breaker_open_refuses_before_claim(self) -> None:
        lease = FakeLease()
        res = self.run_vm(self.writer(lease, FakeBreaker(open_=True)))
        self.assert_clean_preclaim(res, "vm_plane_breaker_open")
        self.assertEqual(lease.calls, [])
        self.assertEqual(self.run_vm(self.writer(lease)).status, "completed")

    def test_each_preclaim_failure_leaves_no_spec_and_retry_succeeds(self) -> None:
        cases = (
            ("missing_verify_commands", {"node": {}}),
            ("invalid_verify_commands", {"node": {"verify_commands": ["echo a # x\necho b"]}}),
            ("vm_tarball_failed", {"rec": self.record(base_sha="d" * 40)}),
        )
        for reason, kw in cases:
            with self.subTest(reason=reason):
                lease = FakeLease()
                self.assert_clean_preclaim(self.run_vm(self.writer(lease), **kw), reason)
                self.assertEqual(lease.calls, [])
        with patch.object(vm_writer_cmd, "build_vm_writer_tarball", side_effect=lambda r, b, dest, **k: Path(dest).write_bytes(b"x") and False):
            self.assert_clean_preclaim(self.run_vm(self.writer()), "vm_tarball_failed")
        res = self.run_vm(self.writer())
        self.assertEqual(res.status, "completed")
        self.assertEqual([e["type"] for e in self.events()], ["claim", "submit", "receipt"])

    def test_spec_collision_unlinks_tarball_and_writes_no_claim(self) -> None:
        spec = Path(exec_local._attempt_subpath(self.state, "specs", self.record(), exec_local._spec_leaf(self.record())))
        spec.parent.mkdir(parents=True, exist_ok=True)
        spec.write_text("stale", encoding="utf-8")
        res = self.run_vm(self.writer())
        self.assertEqual((res.status, res.reason), ("rejected", "spec_file_already_exists"))
        self.assertEqual(list(Path(self.state).rglob("*.tar.gz")), [])
        self.assertEqual(self.events(), [])
        spec.unlink()
        self.assertEqual(self.run_vm(self.writer()).status, "completed")

    def test_uncertain_acquire_and_release_keep_slot_held(self) -> None:
        for lease, reason in ((FakeLease(acquire="unknown"), "vm_writer_acquire_unconfirmed"),
                              (FakeLease(release="unknown"), "vm_writer_release_unconfirmed")):
            with self.subTest(reason=reason):
                ledger_path = Path(self.state) / "ledger.jsonl"
                if ledger_path.exists():
                    ledger_path.unlink()
                for spec in self.spec_files():
                    spec.unlink()
                res = self.run_vm(self.writer(lease))
                self.assertEqual((res.status, res.reason, res.slot_kept, res.submitted), ("unknown_submitted", reason, True, None))
                self.assertEqual([e["type"] for e in self.events()], ["claim", "submit", "unknown_submitted"])
                self.assertEqual(exec_local._check_ledger_dispatch_allowed(self.ledger, self.record()), "prior_attempt_unknown_submitted")

    def assert_retry_succeeds(self, **kw) -> None:
        res = self.run_vm(self.writer(), **kw)
        self.assertEqual(res.status, "completed", res.reason)
        self.assertEqual([e["type"] for e in self.events()], ["claim", "submit", "receipt"])

    def test_default_writer_uses_keyless_env_and_shared_breaker_state(self) -> None:
        seen, built = {}, self.writer()
        def lease_factory(**kw):
            seen["lease"] = kw
            return FakeLease()
        def breaker_factory(**kw):
            seen["breaker"] = kw
            return FakeBreaker()
        with patch.object(vm_adapter, "VMLeaseAdapter", side_effect=lease_factory), \
                patch.object(vm_adapter, "VMPlaneBreaker", side_effect=breaker_factory), \
                patch.object(vm_adapter, "VMWriterAdapter", side_effect=lambda **kw: seen.setdefault("writer", kw) and built):
            res = self.run_vm(None)
        self.assertEqual(res.status, "completed", res.reason)
        self.assertEqual(seen["lease"]["env_allowlist"], vm_adapter.KEYLESS_ENV_ALLOWLIST)
        self.assertEqual(seen["lease"]["env"]["PROVIDER_REPO"], os.path.realpath(str(self.repo_dir)))
        self.assertEqual(os.path.realpath(seen["breaker"]["state_base"]), os.path.realpath(self.ledger.state_dir))
        self.assertEqual(sorted(seen["writer"]), ["breaker", "lease_adapter"])

    def test_real_breaker_open_respects_caller_clock_and_is_not_mutated(self) -> None:
        breaker = vm_adapter.VMPlaneBreaker(state_base=self.ledger.state_dir, threshold=1, cooldown_s=300)
        breaker.record_provider_rc(5, now=1700000000)
        lease = FakeLease()
        res = remote_dispatch.execute_remote(self.record(), placement="vm_free", ledger=self.ledger, node=self.node,
                                             config_dir=self.config_dir, now=1700000050.0, vm_writer=self.writer(lease, breaker))
        self.assert_clean_preclaim(res, "vm_plane_breaker_open")
        self.assertEqual(lease.calls, [])
        self.assertFalse(breaker.check(vm_adapter.VM_PLANE, now=1700000050, dry_run=True).allow_routing)

    def test_adapter_rejections_run_before_claim_and_retry_succeeds(self) -> None:
        cases = (
            ("vm_unsuitable_task_kind", {"node": dict(self.node, kind="full_suite")}),
            ("vm_unsuitable_verify_env", {"node": {"verify_commands": ["python3 -m pytest"]}}),
            ("invalid_branch_out", {"rec": self.record(task_id="impl:1")}),
        )
        for reason, kw in cases:
            with self.subTest(reason=reason):
                lease = FakeLease()
                self.assert_clean_preclaim(self.run_vm(self.writer(lease), **kw), reason)
                self.assertEqual(lease.calls, [])
        self.assert_retry_succeeds()

    def test_spec_write_failure_unlinks_new_spec_and_retry_succeeds(self) -> None:
        real_fdopen = os.fdopen
        def failing_fdopen(fd, *a, **k):
            raise OSError("synthetic fdopen failure")
        with patch.object(os, "fdopen", side_effect=failing_fdopen):
            res = self.run_vm(self.writer())
        self.assertIs(os.fdopen, real_fdopen)
        self.assert_clean_preclaim(res, "spec_setup_failed")
        self.assert_retry_succeeds()

    def test_preexisting_tarball_is_preserved_on_preclaim_failure(self) -> None:
        tarball = Path(self.state) / "vm_writer" / "impl-1-a1-f1.tar.gz"
        tarball.parent.mkdir(parents=True, exist_ok=True)
        tarball.write_bytes(b"prior")
        res = self.run_vm(self.writer(), rec=self.record(base_sha="d" * 40))
        self.assertEqual((res.status, res.reason), ("rejected", "vm_tarball_failed"))
        self.assertEqual(tarball.read_bytes(), b"prior")
        self.assertEqual(self.spec_files(), [])
        self.assertEqual(self.events(), [])

    def test_local_only_flip_is_rechecked_before_claim_and_at_submit(self) -> None:
        real_build = vm_writer_cmd.build_vm_writer_tarball
        def build_then_flip(*a, **k):
            ok = real_build(*a, **k)
            write_repo_policy(self.config_dir, self.REPO, local_only=True)
            return ok
        with patch.object(vm_writer_cmd, "build_vm_writer_tarball", side_effect=build_then_flip):
            self.assert_clean_preclaim(self.run_vm(self.writer()), "repo_policy_local_only")
        write_repo_policy(self.config_dir, self.REPO)
        lease = FakeLease(on_acquire=lambda: write_repo_policy(self.config_dir, self.REPO, local_only=True))
        res = self.run_vm(self.writer(lease))
        self.assertEqual((res.status, res.reason, res.submitted), ("before_submit_point", "repo_policy_local_only", False))
        self.assertEqual([c[0] for c in lease.calls], ["acquire", "release"])
        self.assertNotIn("submit", [e["type"] for e in self.events()])

    def test_untrusted_lease_and_run_reasons_are_sanitized(self) -> None:
        res = self.run_vm(self.writer(FakeLease(acquire="denied", reason="failed at /tmp/foo\nbar")))
        self.assertEqual((res.status, res.reason), ("before_submit_point", "vm_writer_error"))
        self.assertEqual([(e["type"], e.get("reason")) for e in self.events()][1:],
                         [("receipt", "before_submit_point:vm_writer_error")])
        self.assertEqual(exec_local._check_ledger_dispatch_allowed(self.ledger, self.record(attempt_id=2)), None)
        rec = self.record(attempt_id=2)
        res = self.run_vm(self.writer(FakeLease(run_error="boom \x07 at /var/synth/x")), rec=rec)
        self.assertEqual((res.status, res.reason), ("failed", "vm_writer_error"))
        self.assertEqual([e["type"] for e in self.events()][-3:], ["receipt", "worker_release", "release"])

    def test_review_node_on_vm_free_does_not_use_writer(self) -> None:
        lease = FakeLease()
        rec = self.record(node_type="review", node_id="rev-1", task_id="rev-1", owned_files=())
        with patch.object(remote_dispatch, "_execute_vm_writer", side_effect=AssertionError("writer path")):
            remote_dispatch.execute_remote(rec, placement="vm_free", ledger=self.ledger, node=self.node,
                                           config_dir=self.config_dir, now=1700000000.0, vm_writer=self.writer(lease))
        self.assertEqual(lease.calls, [])
        self.assertFalse(list(Path(self.state).rglob("*.tar.gz")))

    def reset_state(self) -> None:
        ledger_path = Path(self.state) / "ledger.jsonl"
        if ledger_path.exists():
            ledger_path.unlink()
        for spec in self.spec_files():
            spec.unlink()

    def assert_slot_held(self, res, reason) -> None:
        self.assertEqual((res.status, res.reason, res.slot_kept), ("unknown_submitted", reason, True))
        types = [e["type"] for e in self.events()]
        self.assertEqual(types[-1], "unknown_submitted")
        self.assertNotIn("before_submit_point", [e.get("state") for e in self.events()])
        self.assertEqual(exec_local._check_ledger_dispatch_allowed(self.ledger, self.record()), "prior_attempt_unknown_submitted")
        self.assertEqual(dispatch_mod.count_inflight_dispatches(self.events()), 1)

    def test_r3_ambiguous_acquire_breaker_trip_and_sigterm_hold_slot(self) -> None:
        def sigterm():
            raise vm_adapter._VMSigtermInterrupt("synthetic SIGTERM")
        cases = (("rc5_unknown_create", FakeLease(acquire="unknown", acquire_rc=5)),
                 ("sigterm_during_acquire", FakeLease(on_acquire=sigterm)))
        for name, lease in cases:
            with self.subTest(case=name):
                self.reset_state()
                res = self.run_vm(self.writer(lease))
                self.assert_slot_held(res, "vm_writer_acquire_unconfirmed")
                self.assertEqual([c[0] for c in lease.calls], ["acquire"])

    def test_r3_release_exception_is_recorded_unknown_not_raised(self) -> None:
        for release_error in (ValueError("synthetic entry revalidation"), OSError("synthetic release io")):
            with self.subTest(error=type(release_error).__name__):
                self.reset_state()
                lease = FakeLease(release_error=release_error)
                res = self.run_vm(self.writer(lease))
                self.assert_slot_held(res, "vm_writer_lease_unconfirmed")
                self.assertIn("release", [c[0] for c in lease.calls])

    def test_r3_failed_writer_with_confirmed_release_frees_slot_for_attempt_2(self) -> None:
        res = self.run_vm(self.writer(FakeLease(run_error="writer_exit_1")))
        self.assertEqual((res.status, res.submitted, res.slot_kept), ("failed", True, False))
        evs = self.events()
        self.assertEqual([e["type"] for e in evs], ["claim", "submit", "receipt", "worker_release", "release"])
        rel = evs[3]
        self.assertEqual((rel["status"], rel["attempt"], rel["fence"], rel["sample_ref"]), ("released", 1, 1, "impl-1-a1-f1"))
        self.assertEqual(dispatch_mod.count_inflight_dispatches(evs), 0)
        self.assertIsNone(exec_local._check_ledger_dispatch_allowed(self.ledger, self.record(attempt_id=2)))
        res2 = self.run_vm(self.writer(), rec=self.record(attempt_id=2))
        self.assertEqual(res2.status, "completed", res2.reason)

    def test_r3_local_only_flip_inside_pre_submit_check_blocks_submit(self) -> None:
        calls = []
        def pre_submit_check():
            calls.append(1)
            if len(calls) >= 2:  # first call is the pre-claim gate; second is at the submit point
                write_repo_policy(self.config_dir, self.REPO, local_only=True)
            return None
        lease = FakeLease()
        res = remote_dispatch.execute_remote(self.record(), placement="vm_free", ledger=self.ledger, node=self.node,
                                             config_dir=self.config_dir, now=1700000000.0, vm_writer=self.writer(lease),
                                             pre_submit_check=pre_submit_check)
        self.assertEqual(len(calls), 2)
        self.assertEqual((res.status, res.reason, res.submitted), ("before_submit_point", "repo_policy_local_only", False))
        self.assertNotIn("submit", [e["type"] for e in self.events()])
        self.assertEqual([c[0] for c in lease.calls], ["acquire", "release"])

    def test_r3_claim_append_oserror_unlinks_spec_and_retry_succeeds(self) -> None:
        real_append = Ledger.append
        def failing_append(ledger_self, event, *a, **k):
            if event.get("type") == "claim":
                raise OSError("synthetic ledger append failure")
            return real_append(ledger_self, event, *a, **k)
        lease = FakeLease()
        with patch.object(Ledger, "append", failing_append):
            with self.assertRaises(OSError):
                self.run_vm(self.writer(lease))
        self.assertEqual(self.spec_files(), [])
        self.assertEqual(list(Path(self.state).rglob("*.tar.gz")), [])
        self.assertEqual(self.events(), [])
        self.assertEqual(lease.calls, [])
        self.assert_retry_succeeds()

    def test_r3_invalid_timestamps_are_structured_rejections(self) -> None:
        for kw in ({"now": -1.0}, {"now": float("nan")}, {"now": None, "clock": lambda: None}, {"now": None, "clock": lambda: "x"}):
            with self.subTest(kw=repr(kw)):
                lease = FakeLease()
                res = remote_dispatch.execute_remote(self.record(), placement="vm_free", ledger=self.ledger, node=self.node,
                                                     config_dir=self.config_dir, vm_writer=self.writer(lease), **kw)
                self.assert_clean_preclaim(res, "invalid_timestamp")
                self.assertEqual(lease.calls, [])
        self.assert_retry_succeeds()


if __name__ == "__main__":
    unittest.main()
