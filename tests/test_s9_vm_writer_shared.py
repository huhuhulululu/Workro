"""s9-vm-writer-shared: the vm_free implement writer runs the orca-remote lane's own steps.

Synthetic data only: a throwaway git repo and bare remote, a fake keyless VM entry script that
answers acquire/run/release from a scenario file, and a fake Orca worker-start runner.
"""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from tests._helpers_remote_dispatch import git_stdio_tuple, ok_runner, write_repo_policy
from tests.synthetic_shapes import mail_address
from workro import cursor_cloud, exec_local, exec_local_support, remote_dispatch, rule_bundle, vm_adapter, vm_writer_cmd
from workro.dispatch import count_inflight_dispatches
from workro.ledger import Ledger, LedgerError, validate_event

ORCA, VM = "remote-a", "vm_free"
LANES = (ORCA, VM)
HANDLE = "vm-h1"
VERIFY = ["python3 tools/check_answer.py"]
NOW = 1700000000.0
PATCH = (
    "diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n"
    "@@ -1,2 +1,2 @@\n def answer():\n-    return 41\n+    return 42\n"
)

_ENTRY = """#!{python}
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
row = {{"argv": argv}}
if argv and argv[0] == "run" and "--tarball" in argv:
    tar = argv[argv.index("--tarball") + 1]
    row["tarball_gzip"] = os.path.isfile(tar) and open(tar, "rb").read(2) == b"\\x1f\\x8b"
with open(os.path.join(here, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps(row) + "\\n")
with open(os.path.join(here, "scenario.json")) as fh:
    scen = json.load(fh)
resp = scen.get(argv[0], {{}})
sys.stdout.write(json.dumps(resp.get("out", {{}})))
sys.exit(resp.get("rc", 0))
"""


def _default_scenario() -> Dict[str, Any]:
    return {
        "acquire": {"rc": 0, "out": {"status": "leased", "handle": HANDLE}},
        "run": {"rc": 0, "out": {"status": "exited", "exit_code": 0, "stdout": json.dumps({"patch": PATCH})}},
        "release": {"rc": 0, "out": {"status": "released"}},
    }


class _OsWithFailingFdopen:
    """Module proxy: os for exec_local_support whose fdopen fails once, after the exclusive create."""

    def __init__(self) -> None:
        self.failed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(os, name)

    def fdopen(self, fd, *args, **kwargs):
        if not self.failed:
            self.failed = True
            raise OSError("synthetic write failure")
        return os.fdopen(fd, *args, **kwargs)


class VMWriterSharedTestBase(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.bare = self.root / "origin.git"
        subprocess.run(["git", "clone", "--bare", "-q", str(self.repo_dir), str(self.bare)], check=True)
        self.entry_dir = self.root / "vmentry"
        self.entry_dir.mkdir()
        self.entry = self.entry_dir / "vm-entry"
        self.entry.write_text(_ENTRY.format(python=sys.executable), encoding="utf-8")
        self.entry.chmod(0o700)
        self.set_scenario(_default_scenario())
        self.write_local_exec()
        self._n = 0

    # -- fixtures ---------------------------------------------------------------------------
    def write_local_exec(self, *, push_url: Optional[str] = None, push_credential: Optional[Dict[str, Any]] = None) -> None:
        local_exec: Dict[str, Any] = {
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: push_url or self.bare.as_uri()},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "orca": {
                "enabled": True, "command": "orca", "environment": "remote-a-env",
                "repo_selectors": {self.REPO: "id:proj-remote-a"}, "agents": ["codex", "grok"],
                "worker_identity": {"name": "Workro Bot", "email": mail_address("workro-bot", "example.invalid")},
                "poll_interval_s": 5, "timeouts": {"submit_s": 60, "poll_s": 15, "collect_s": 300, "release_s": 15},
            },
        }
        if push_credential is not None:
            local_exec["push_credential"] = push_credential
        self.write_operator_configs(local_exec=local_exec)
        self.set_policy(local_only=False)

    def set_policy(self, *, local_only: bool) -> None:
        write_repo_policy(self.config_dir, self.REPO, local_only=local_only)
        # write_repo_policy owns config.json; keep the VM lease entry next to the policy pointer.
        (self.config_dir / "config.json").write_text(json.dumps({
            "legacy_repo_policy_path": "legacy-policy.json", "vm_lease_entry": str(self.entry),
        }), encoding="utf-8")

    def set_scenario(self, scenario: Dict[str, Any]) -> None:
        (self.entry_dir / "scenario.json").write_text(json.dumps(scenario), encoding="utf-8")

    def scenario(self, **overrides: Any) -> None:
        doc = _default_scenario()
        doc.update(overrides)
        self.set_scenario(doc)

    def vm_calls(self) -> List[Dict[str, Any]]:
        path = self.entry_dir / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def verbs(self) -> List[str]:
        return [c["argv"][0] for c in self.vm_calls()]

    def new_ledger(self) -> Ledger:
        self._n += 1
        (self.entry_dir / "calls.jsonl").unlink(missing_ok=True)
        return Ledger(str(self.root / f"state-{self._n}"))

    def record(self, lane: str, *, node_id: str = "impl-1", task_id: str = "task-1", attempt_id: int = 1,
               base_sha: Optional[str] = None, node_type: str = "implement") -> exec_local.DispatchRecord:
        orca = lane == ORCA
        return exec_local.DispatchRecord(
            node_id=node_id, task_id=task_id, attempt_id=attempt_id,
            lane="codex-remote" if orca else "instabox-vm", agent="codex" if orca else "vm",
            model="gpt-5.4" if orca else "instabox", effort="high", account_handle="acct-a1" if orca else "instabox",
            target_repo_key=self.REPO, base_sha=base_sha or self.base_sha, owned_files=("src/app.py",),
            spec_text="Bounded synthetic spec: make answer() return 42.", node_type=node_type,
            family="openai" if orca else "instabox", fence=1, rules_digest=rule_bundle.rules_digest(self.repo_dir),
        )

    def handover(self, node_id: str = "impl-1", *, acceptance: Optional[List[str]] = VERIFY) -> Dict[str, Any]:
        doc: Dict[str, Any] = {"node": node_id, "data_level": "normal"}
        if acceptance is not None:
            doc["acceptance"] = list(acceptance)
        return doc

    def run_lane(self, lane: str, rec: exec_local.DispatchRecord, ledger: Ledger, **kwargs: Any) -> exec_local.ExecutionResult:
        kwargs.setdefault("handover", self.handover(rec.node_id))
        kwargs.setdefault("runner", ok_runner("ctx_shared01"))
        return remote_dispatch.execute_remote(rec, placement=lane, ledger=ledger, config_dir=self.config_dir, now=NOW, **kwargs)

    def assert_ok(self, lane: str, res: exec_local.ExecutionResult) -> None:
        self.assertEqual((res.status, res.submitted), ("submitted" if lane == ORCA else "completed", True), res)

    def files_under(self, ledger: Ledger, category: str) -> List[Path]:
        base = Path(ledger.state_dir) / category
        return [p for p in base.rglob("*") if p.is_file()] if base.exists() else []

    def assert_clean_reject(self, ledger: Ledger, res: exec_local.ExecutionResult, reason: str, *, seeded: int = 0) -> None:
        self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, reason))
        self.assertEqual(self.files_under(ledger, "specs"), [])
        self.assertEqual(self.files_under(ledger, "vm_tarballs"), [])
        self.assertEqual(len(ledger.read_events()), seeded)
        self.assertEqual(self.vm_calls(), [])

    def git(self, repo: Path, *args: str) -> str:  # type: ignore[override]
        return super().git(repo, *args)

    def push_commit(self, *, keep_rules: bool) -> str:
        """Commit on the local repo (so the VM tarball can pin it) and push it to the bare remote."""
        branch = f"rework-{'rules' if keep_rules else 'norules'}"
        self.git(self.repo_dir, "checkout", "-q", "-b", branch, self.base_sha)
        (self.repo_dir / "src" / "other.py").write_text("VALUE = 2\n", encoding="utf-8")
        if not keep_rules:
            self.git(self.repo_dir, "rm", "-q", "AGENTS.md")
        self.git(self.repo_dir, "add", "-A")
        self.git(self.repo_dir, "commit", "-q", "-m", "synthetic rework base")
        sha = self.git(self.repo_dir, "rev-parse", "HEAD")
        self.git(self.repo_dir, "push", "-q", self.bare.as_uri(), f"HEAD:refs/heads/{branch}")
        self.git(self.repo_dir, "checkout", "-q", "-")
        return sha

    def seed_rework(self, ledger: Ledger, node_id: str, commit: str) -> None:
        ledger.append({"type": "reject", "node": node_id, "graph": "task-1", "attempt": 1, "reason": "review_rework",
                       "commit": commit, "timestamp": NOW - 10})


class SharedStructureTests(VMWriterSharedTestBase):
    def test_success_rows_delivery_and_cleanup(self) -> None:
        ledger = self.new_ledger()
        res = self.run_lane(VM, self.record(VM), ledger)
        self.assert_ok(VM, res)
        events = ledger.read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        self.assertEqual([(e["type"], e.get("status")) for e in events],
                         [("claim", "write_ahead"), ("submit", "submitted"), ("receipt", "completed"), ("worker_release", "released")])
        pushed = subprocess.check_output(["git", "-C", str(self.bare), "rev-parse", "refs/heads/workro/task-1"], text=True).strip()
        self.assertEqual(events[2]["commit"], pushed)
        self.assertEqual(count_inflight_dispatches(events), 0)
        self.assertEqual(self.verbs(), ["acquire", "run", "release"])
        self.assertEqual(self.files_under(ledger, "vm_tarballs"), [])
        self.assertEqual(len(self.files_under(ledger, "specs")), 1)

    def test_vm_lane_calls_the_shared_orca_lane_functions(self) -> None:
        shared = ("_remote_pre_gate", "_resolve_remote_base_and_rules", "_resolve_remote_rework_base", "_verify_orca_base_rules_digest",
                  "_write_remote_spec", "_reject_unlinking", "_append_write_ahead_claim", "_append_submit",
                  "_gate_and_deadline", "_recheck_remote_egress_policy")
        for lane in LANES:
            seen: List[str] = []
            patches = []
            for name in shared:
                real = getattr(remote_dispatch, name)
                patches.append(patch.object(remote_dispatch, name, side_effect=(lambda *a, _n=name, _r=real, **k: (seen.append(_n), _r(*a, **k))[1])))
            with self.subTest(lane=lane):
                for p in patches:
                    p.start()
                try:
                    res = self.run_lane(lane, self.record(lane), self.new_ledger())
                finally:
                    for p in patches:
                        p.stop()
                self.assert_ok(lane, res)
                self.assertEqual(set(seen), set(shared) - {"_reject_unlinking"})


    def test_terminal_failure_rows_use_the_shared_writer_on_both_lanes(self) -> None:
        shared = ("_append_terminal_rows", "_failed_terminal_rows")
        failing = {
            ORCA: {"runner": lambda argv, **kw: exec_local.CommandResult(0, "not json", "")},
            VM: {},
        }
        self.scenario(run={"rc": 0, "out": {"status": "exited", "exit_code": 3, "stdout": ""}})
        for lane in LANES:
            with self.subTest(lane=lane):
                seen: List[str] = []
                patches = [patch.object(remote_dispatch, name, side_effect=(lambda *a, _n=name, _r=getattr(remote_dispatch, name), **k: (seen.append(_n), _r(*a, **k))[1]))
                           for name in shared]
                for p in patches:
                    p.start()
                try:
                    ledger = self.new_ledger()
                    res = self.run_lane(lane, self.record(lane), ledger, **failing[lane])
                finally:
                    for p in patches:
                        p.stop()
                self.assertEqual((res.status, res.slot_kept), ("failed", False))
                self.assertEqual(set(seen), set(shared))
                self.assertEqual(count_inflight_dispatches(ledger.read_events()), 0)


class Item1ProviderTextTests(VMWriterSharedTestBase):
    def _check_rows(self, ledger: Ledger) -> List[Dict[str, Any]]:
        events = ledger.read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
            for value in ev.values():
                if isinstance(value, str):
                    self.assertNotIn("\n", value)
        return events

    def test_item1_provider_text_is_sanitized_before_any_ledger_write(self) -> None:
        cases = (
            ("run_killed_newline", {"run": {"rc": 0, "out": {"status": "killed", "error": "worker killed\nsecond line"}}},
             "failed", "vm_writer_failed: worker killed; second line"),
            ("run_error_whitespace", {"run": {"rc": 0, "out": {"status": "error", "error": "   "}}},
             "failed", "vm_writer_failed"),
            ("acquire_denied_newline", {"acquire": {"rc": 2, "out": {"status": "denied", "reason": "quota\nexhausted"}}},
             "before_submit_point", "before_submit_point:vm_acquire_denied: quota; exhausted"),
        )
        for label, overrides, status, ledger_reason in cases:
            with self.subTest(case=label):
                self.scenario(**overrides)
                ledger = self.new_ledger()
                res = self.run_lane(VM, self.record(VM), ledger)
                self.assertEqual(res.status, status)
                events = self._check_rows(ledger)
                receipt = next(e for e in events if e["type"] == "receipt")
                self.assertEqual(receipt["reason"], ledger_reason)
                if status == "failed":
                    self.assertEqual(self.verbs(), ["acquire", "run", "release"])
                else:
                    self.assertEqual(self.verbs(), ["acquire"])
                    self.assertFalse(any(e["type"] == "submit" for e in events))

    def test_item1_ledger_failure_after_claim_or_submit_releases_the_slot(self) -> None:
        for label, method, fail_type in (("submit_row", "append", "submit"), ("receipt_rows", "append_many", "receipt")):
            with self.subTest(case=label):
                ledger = self.new_ledger()
                real = getattr(ledger, method)

                def failing(arg, *a, _real=real, _fail=fail_type, **k):
                    rows = arg if isinstance(arg, list) else [arg]
                    if any(r.get("type") == _fail for r in rows):
                        raise LedgerError("synthetic ledger failure")
                    return _real(arg, *a, **k)

                with patch.object(ledger, method, side_effect=failing):
                    res = self.run_lane(VM, self.record(VM), ledger)
                self.assertEqual(res.reason, "ledger_write_failed")
                self.assertIn("release", self.verbs())
                self.assertEqual(self.files_under(ledger, "vm_tarballs"), [])
                if fail_type == "submit":
                    self.assertEqual(res.status, "rejected")
                    self.assertNotIn("run", self.verbs())
                    self.assertEqual([e["type"] for e in ledger.read_events()], ["claim", "receipt"])
                    self.assertEqual(count_inflight_dispatches(ledger.read_events()), 0)

    def _fail_once(self, ledger: Ledger, fail_type: str) -> Any:
        real = ledger.append_many
        state = {"failed": False}

        def failing(rows, *a, **k):
            if not state["failed"] and any(r.get("type") == fail_type for r in rows):
                state["failed"] = True
                raise LedgerError("synthetic ledger failure")
            return real(rows, *a, **k)
        return patch.object(ledger, "append_many", side_effect=failing), state

    def test_item1_transient_ledger_failure_after_submit_releases_the_slot(self) -> None:
        self.scenario(run={"rc": 0, "out": {"status": "exited", "exit_code": 3, "stdout": ""}})
        ledger = self.new_ledger()
        patcher, state = self._fail_once(ledger, "receipt")
        with patcher:
            res = self.run_lane(VM, self.record(VM), ledger)
        self.assertTrue(state["failed"])
        self.assertEqual((res.status, res.slot_kept), ("failed", False))
        self.assertEqual(self.verbs(), ["acquire", "run", "release"])
        events = ledger.read_events()
        self.assertEqual([(e["type"], e.get("status")) for e in events],
                         [("claim", "write_ahead"), ("submit", "submitted"), ("receipt", "failed"),
                          ("worker_release", "released"), ("release", "attempt_failed")])
        self.assertEqual(count_inflight_dispatches(events), 0)
        self.scenario()
        (self.entry_dir / "calls.jsonl").unlink(missing_ok=True)
        self.assert_ok(VM, self.run_lane(VM, self.record(VM, attempt_id=2), ledger))

    def test_item1_transient_ledger_failure_after_claim_releases_the_slot(self) -> None:
        self.scenario(acquire={"rc": 2, "out": {"status": "denied", "reason": "quota"}})
        ledger = self.new_ledger()
        patcher, state = self._fail_once(ledger, "receipt")
        with patcher:
            res = self.run_lane(VM, self.record(VM), ledger)
        self.assertTrue(state["failed"])
        self.assertEqual((res.status, res.slot_kept), ("before_submit_point", False))
        events = ledger.read_events()
        self.assertEqual([(e["type"], e.get("status")) for e in events], [("claim", "write_ahead"), ("receipt", "submit_not_started")])
        self.assertEqual(count_inflight_dispatches(events), 0)
        self.scenario()
        (self.entry_dir / "calls.jsonl").unlink(missing_ok=True)
        self.assert_ok(VM, self.run_lane(VM, self.record(VM, attempt_id=2), ledger))


class Item2ReworkParityTests(VMWriterSharedTestBase):
    def test_item2_moved_rework_base_rejects_before_submit(self) -> None:
        for lane in LANES:
            with self.subTest(lane=lane):
                ledger = self.new_ledger()
                self.seed_rework(ledger, "impl-1", "e" * 40)
                res = self.run_lane(lane, self.record(lane, attempt_id=2), ledger)
                self.assert_clean_reject(ledger, res, "rework_base_moved", seeded=1)

    def test_item2_rework_commit_without_rules_file_rejects(self) -> None:
        sha = self.push_commit(keep_rules=False)
        reasons = {}
        for lane in LANES:
            with self.subTest(lane=lane):
                ledger = self.new_ledger()
                self.seed_rework(ledger, "impl-1", sha)
                res = self.run_lane(lane, self.record(lane, attempt_id=2, base_sha=sha), ledger)
                self.assert_clean_reject(ledger, res, rule_bundle.RULES_UNREADABLE_REASON, seeded=1)
                reasons[lane] = res.reason
        self.assertEqual(reasons[ORCA], reasons[VM])

    def test_item2_rework_with_committed_rules_dispatches_on_both_lanes(self) -> None:
        sha = self.push_commit(keep_rules=True)
        for lane in LANES:
            with self.subTest(lane=lane):
                ledger = self.new_ledger()
                self.seed_rework(ledger, "impl-1", sha)
                res = self.run_lane(lane, self.record(lane, attempt_id=2, base_sha=sha), ledger)
                self.assert_ok(lane, res)
                submit = next(e for e in ledger.read_events() if e["type"] == "submit")
                self.assertEqual(submit["sha"], sha)


class Item3PreClaimParityTests(VMWriterSharedTestBase):
    def _retry_ok(self, lane: str, ledger: Ledger, **kwargs: Any) -> None:
        (self.entry_dir / "calls.jsonl").unlink(missing_ok=True)
        self.assert_ok(lane, self.run_lane(lane, self.record(lane), ledger, **kwargs))

    def test_item3_missing_pinned_base_both_lanes(self) -> None:
        for lane in LANES:
            with self.subTest(lane=lane):
                ledger = self.new_ledger()
                res = self.run_lane(lane, self.record(lane, base_sha="0" * 40), ledger)
                self.assert_clean_reject(ledger, res, "missing_base_sha")
                self._retry_ok(lane, ledger)

    def test_item3_tarball_builder_without_pinned_base(self) -> None:
        ledger = self.new_ledger()
        with patch.object(vm_writer_cmd, "build_vm_writer_tarball", return_value=False):
            res = self.run_lane(VM, self.record(VM), ledger)
        self.assert_clean_reject(ledger, res, "vm_missing_pinned_base")
        self._retry_ok(VM, ledger)

    def test_item3_missing_verify_commands(self) -> None:
        ledger = self.new_ledger()
        res = self.run_lane(VM, self.record(VM), ledger, handover=self.handover(acceptance=None))
        self.assert_clean_reject(ledger, res, "missing_verify_commands")
        self._retry_ok(VM, ledger)

    def test_item3_spec_write_failure_after_exclusive_create(self) -> None:
        for lane in LANES:
            with self.subTest(lane=lane):
                ledger = self.new_ledger()
                proxy = _OsWithFailingFdopen()
                with patch.object(exec_local_support, "os", proxy):
                    res = self.run_lane(lane, self.record(lane), ledger)
                self.assertTrue(proxy.failed)
                self.assert_clean_reject(ledger, res, "spec_setup_failed")
                self._retry_ok(lane, ledger)

    def test_item3_io_exception_in_final_gate(self) -> None:
        real = remote_dispatch._repo_policy_snapshot
        for lane in LANES:
            with self.subTest(lane=lane):
                ledger = self.new_ledger()

                def flaky(*a, _ledger=ledger, **k):
                    # The pre-claim gate runs once the spec (and VM tarball) exist.
                    if self.files_under(_ledger, "specs"):
                        raise OSError("synthetic policy read failure")
                    return real(*a, **k)

                with patch.object(remote_dispatch, "_repo_policy_snapshot", side_effect=flaky):
                    res = self.run_lane(lane, self.record(lane), ledger)
                self.assert_clean_reject(ledger, res, "final_gate_unreadable")
                self._retry_ok(lane, ledger)

    def test_item3_already_expired_deadline(self) -> None:
        expected = {ORCA: "orca_submit_timeout", VM: "vm_submit_timeout"}
        for lane in LANES:
            with self.subTest(lane=lane):
                ledger = self.new_ledger()
                ticks = iter([0.0])
                res = self.run_lane(lane, self.record(lane), ledger, monotonic=lambda: next(ticks, 1e9))
                self.assert_clean_reject(ledger, res, expected[lane])
                self._retry_ok(lane, ledger, monotonic=time.monotonic)


class Item4ValidationBeforeWriteTests(VMWriterSharedTestBase):
    def test_item4_push_url_userinfo_and_invalid_branch_out(self) -> None:
        self.write_local_exec(push_url="ssh://" + mail_address("git", "git.example.invalid") + "/example/synth-repo.git")
        ledger = self.new_ledger()
        with patch.object(remote_dispatch, "_verify_orca_base_rules_digest", side_effect=AssertionError("fetched")):
            res = self.run_lane(VM, self.record(VM), ledger)
        self.assert_clean_reject(ledger, res, "push_url_embedded_credentials")

        self.write_local_exec()
        ledger = self.new_ledger()
        with patch.object(remote_dispatch, "_verify_orca_base_rules_digest", side_effect=AssertionError("fetched")):
            res = self.run_lane(VM, self.record(VM, task_id="task-1.lock"), ledger)
        self.assert_clean_reject(ledger, res, "invalid_branch_out")


class Item5FinalPolicyGateTests(VMWriterSharedTestBase):
    def test_item5_policy_change_during_last_pre_submit_check_prevents_submit(self) -> None:
        def to_local_only(handover: Dict[str, Any]) -> None:
            self.set_policy(local_only=True)

        def to_restricted(handover: Dict[str, Any]) -> None:
            handover["data_level"] = "local_only"

        for label, mutate, reason in (("local_only", to_local_only, "repo_policy_local_only"),
                                      ("restricted", to_restricted, "data_level_local_only")):
            with self.subTest(case=label):
                self.set_policy(local_only=False)
                ledger = self.new_ledger()
                handover = self.handover()
                calls = [0]

                def pre_submit_check(_h=handover, _m=mutate) -> Optional[str]:
                    calls[0] += 1
                    if calls[0] == 2:  # the last check, inside the VM writer's submit hook
                        _m(_h)
                    return None

                res = self.run_lane(VM, self.record(VM), ledger, handover=handover, pre_submit_check=pre_submit_check)
                self.assertEqual(calls[0], 2)
                self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, reason))
                events = ledger.read_events()
                self.assertFalse(any(e["type"] == "submit" for e in events))
                self.assertEqual(events[-1]["reason"], f"before_submit_point:{reason}")
                self.assertEqual(self.verbs(), ["acquire", "release"])
                self.assertEqual(count_inflight_dispatches(events), 0)


class Item6SlotAccountingTests(VMWriterSharedTestBase):
    def test_item6_failed_run_with_confirmed_release_frees_slot_for_attempt_2(self) -> None:
        self.scenario(run={"rc": 0, "out": {"status": "exited", "exit_code": 3, "stdout": ""}})
        ledger = self.new_ledger()
        res = self.run_lane(VM, self.record(VM), ledger)
        self.assertEqual((res.status, res.slot_kept), ("failed", False))
        events = ledger.read_events()
        self.assertIn(("worker_release", "released"), [(e["type"], e.get("status")) for e in events])
        self.assertEqual(count_inflight_dispatches(events), 0)
        self.scenario()
        (self.entry_dir / "calls.jsonl").unlink(missing_ok=True)
        res2 = self.run_lane(VM, self.record(VM, attempt_id=2), ledger)
        self.assert_ok(VM, res2)

    def test_item6_uncertain_acquire_or_release_keeps_slot(self) -> None:
        for label, overrides, reason, verbs in (
            ("acquire", {"acquire": {"rc": 1, "out": {}}}, "vm_acquire_unconfirmed", ["acquire"]),
            ("release", {"release": {"rc": 1, "out": {}}}, "vm_release_unconfirmed", ["acquire", "run", "release"]),
            # The ambiguous-create answer a keyless entry gives after retaining the slot: rc 5 trips the
            # plane breaker and VMWriterAdapter reports breaker_tripped without a lease.
            ("acquire_rc5_ambiguous", {"acquire": {"rc": 5, "out": {"ambiguous": True, "reason": "create_unknown", "http_status": 503}}},
             "vm_acquire_unconfirmed", ["acquire"]),
        ):
            with self.subTest(case=label):
                self.scenario(**overrides)
                ledger = self.new_ledger()
                res = self.run_lane(VM, self.record(VM), ledger)
                self.assertEqual((res.status, res.slot_kept, res.reason), ("unknown_submitted", True, reason))
                events = ledger.read_events()
                self.assertEqual(events[-1]["type"], "unknown_submitted")
                self.assertTrue(events[-1]["reason"].startswith(reason))
                self.assertEqual(count_inflight_dispatches(events), 1)
                self.assertEqual(self.verbs(), verbs)
                self.scenario()
                res2 = self.run_lane(VM, self.record(VM, attempt_id=2), ledger)
                self.assertEqual((res2.status, res2.reason), ("rejected", "prior_attempt_unknown_submitted"))


class Item7DeliveryCredentialTests(VMWriterSharedTestBase):
    HTTPS_URL = "https://git.example.invalid/example/synth-repo.git"

    def _git_runner(self) -> Callable[..., Any]:
        bare_uri = self.bare.as_uri()

        def run(argv, **kwargs):
            return git_stdio_tuple([bare_uri if a == self.HTTPS_URL else a for a in argv], **kwargs)
        return run

    def _credential(self, host: str) -> Dict[str, Any]:
        helper = self.root / "fake-cred-helper"
        helper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        helper.chmod(0o700)
        return {"host": host, "helper": str(helper)}

    def test_item7_credentials_forwarded_and_host_mismatch_refused(self) -> None:
        self.write_local_exec(push_url=self.HTTPS_URL, push_credential=self._credential("git.example.invalid"))
        seen: List[Dict[str, Any]] = []

        def fake_delivery(**kwargs):
            seen.append(kwargs)
            return vm_adapter.VMDeliveryResult(True, kwargs["branch_out"], sha="c" * 40)

        ledger = self.new_ledger()
        with patch.object(vm_adapter, "export_and_push_vm_commit", side_effect=fake_delivery):
            res = self.run_lane(VM, self.record(VM), ledger, git_runner=self._git_runner())
        self.assert_ok(VM, res)
        cfg = exec_local.load_local_exec_config(config_dir=self.config_dir)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["push_credential"], cfg.push_credential)
        self.assertEqual(seen[0]["push_credential"].host, "git.example.invalid")
        self.assertEqual(tuple(seen[0]["credential_repo_roots"]), (str(self.repo_dir),))
        self.assertEqual(seen[0]["push_url"], self.HTTPS_URL)

        self.write_local_exec(push_url=self.HTTPS_URL, push_credential=self._credential("other.example.invalid"))
        ledger = self.new_ledger()
        with patch.object(vm_adapter, "export_and_push_vm_commit", side_effect=AssertionError("delivered")):
            res = self.run_lane(VM, self.record(VM), ledger, git_runner=self._git_runner())
        self.assert_clean_reject(ledger, res, "push_credential_host_mismatch")


class Item8RunArgumentsAndUnchangedPathsTests(VMWriterSharedTestBase):
    def test_item8_run_arguments_are_exactly_handle_tarball_suite_cmd_timeout(self) -> None:
        ledger = self.new_ledger()
        self.assert_ok(VM, self.run_lane(VM, self.record(VM), ledger))
        run = next(c for c in self.vm_calls() if c["argv"][0] == "run")
        argv = run["argv"]
        self.assertEqual(argv[:2], ["run", HANDLE])
        self.assertEqual([a for a in argv[2:] if a.startswith("--")], ["--tarball", "--suite-cmd", "--timeout"])
        self.assertEqual(len(argv), 8)
        self.assertEqual(argv[argv.index("--suite-cmd") + 1], vm_writer_cmd.build_vm_writer_suite_cmd(VERIFY))
        self.assertTrue(argv[argv.index("--timeout") + 1].isdigit())
        self.assertTrue(run["tarball_gzip"])
        acquire = next(c for c in self.vm_calls() if c["argv"][0] == "acquire")["argv"]
        self.assertIn("--task-id", acquire)

    def test_item8_review_and_other_lanes_never_reach_the_vm_writer(self) -> None:
        self.assertFalse(remote_dispatch._uses_vm_free_writer(self.record(VM, node_type="review"), VM))
        for placement in ("agy_cloud", "claude_cloud", "remote-a", "cursor_cloud", "vm_pro", "local"):
            self.assertFalse(remote_dispatch._uses_vm_free_writer(self.record(VM), placement), placement)
        self.assertIn("claude_cloud", cursor_cloud._CLOUD_ROWS)
        self.assertIn("cursor_cloud", cursor_cloud._CLOUD_ROWS)
        cases = (
            (dataclasses.replace(self.record(VM, node_type="review"), tip_sha=self.base_sha), VM),
            (self.record(VM), "agy_cloud"),
            (dataclasses.replace(self.record(VM), agent="agy"), "remote-a"),
        )
        with patch.object(remote_dispatch, "_execute_vm_free_writer", side_effect=AssertionError("vm writer")):
            for rec, placement in cases:
                with self.subTest(placement=placement, node_type=rec.node_type):
                    res = self.run_lane(placement, rec, self.new_ledger())
                    self.assertEqual(res.submitted, False)
                    self.assertEqual(self.vm_calls(), [])
            self.assert_ok(ORCA, self.run_lane(ORCA, self.record(ORCA), self.new_ledger()))


if __name__ == "__main__":
    unittest.main()
