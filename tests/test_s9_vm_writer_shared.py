"""s9-vm-writer-shared: the vm_free implement writer runs the orca-remote lane's own steps.

Synthetic data only: a throwaway git repo and bare remote, a fake keyless VM entry script that
answers acquire/run/release from a scenario file, and a fake Orca worker-start runner.
"""

from __future__ import annotations

import dataclasses
import fcntl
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
from tests._helpers_route import make_lane
from tests.synthetic_shapes import mail_address
from tests.test_scheduler import make_node
from tests.test_vm_adapter import _write_writer_config
from workro import cursor_cloud, exec_local, exec_local_support, remote_dispatch, rule_bundle, vm_adapter, vm_writer_cmd
from workro.dispatch import count_inflight_dispatches
from workro.ledger import Ledger, LedgerError, validate_event
from workro.scheduler import Scheduler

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
import json, os, subprocess, sys
here = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
row = {{"argv": argv}}
if argv and argv[0] == "run" and "--tarball" in argv:
    tar = argv[argv.index("--tarball") + 1]
    row["tarball_gzip"] = os.path.isfile(tar) and open(tar, "rb").read(2) == b"\\x1f\\x8b"
    with open(argv[argv.index("--writer-spec") + 1], encoding="utf-8") as spec:
        row["prompt"] = spec.read()
with open(os.path.join(here, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps(row) + "\\n")
with open(os.path.join(here, "scenario.json")) as fh:
    scen = json.load(fh)
resp = scen.get(argv[0], {{}})
if argv[0] == "run" and "stage_patch" in resp:
    stage = argv[argv.index("--writer-stage") + 1]
    subprocess.run(["git", "-C", stage, "apply", "--index", "-"],
                   input=resp["stage_patch"].encode(), check=True)
    tree = subprocess.check_output(["git", "-C", stage, "write-tree"], text=True).strip()
    resp["out"]["stdout"] = json.dumps({{"scanned_tree": tree}})
sys.stdout.write(json.dumps(resp.get("out", {{}})))
sys.exit(resp.get("rc", 0))
"""


def _default_scenario() -> Dict[str, Any]:
    return {
        "acquire": {"rc": 0, "out": {"status": "leased", "handle": HANDLE}},
        "run": {"rc": 0, "stage_patch": PATCH, "out": {"status": "exited", "exit_code": 0}},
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
        _write_writer_config(self.config_dir)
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
        # Both lanes carry a real writer agent and family; only the lane id and placement differ.
        orca = lane == ORCA
        return exec_local.DispatchRecord(
            node_id=node_id, task_id=task_id, attempt_id=attempt_id,
            lane="codex-remote" if orca else "instabox-vm", agent="codex",
            model="gpt-5.4", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=base_sha or self.base_sha, owned_files=("src/app.py",),
            spec_text="Bounded synthetic spec: make answer() return 42.", node_type=node_type,
            family="openai", fence=1, rules_digest=rule_bundle.rules_digest(self.repo_dir),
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

    def writer_prompt(self, ledger: Ledger, lane: str) -> str:
        if lane == VM:
            return next(c["prompt"] for c in self.vm_calls() if c["argv"][0] == "run")
        return self.files_under(ledger, "specs")[0].read_text(encoding="utf-8")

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
        self.assertIn(self.record(VM).spec_text, self.writer_prompt(ledger, VM))
        self.assertEqual(self.files_under(ledger, "specs"), [])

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
                    # The confirmed VM release after the ledger fault is recorded as well.
                    self.assertEqual([e["type"] for e in ledger.read_events()], ["claim", "receipt", "worker_release"])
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
        def no_orca(argv, **kwargs):
            raise AssertionError(f"orca submit attempted: {argv}")

        for lane in LANES:
            with self.subTest(lane=lane):
                ledger = self.new_ledger()
                res = self.run_lane(lane, self.record(lane), ledger, handover=self.handover(acceptance=None), runner=no_orca)
                self.assert_clean_reject(ledger, res, "missing_verify_commands")
                self._retry_ok(lane, ledger)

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
        rec = self.record(VM)
        spec = exec_local._attempt_subpath(ledger.state_dir, "specs", rec, exec_local._spec_leaf(rec))
        self.assert_ok(VM, self.run_lane(VM, rec, ledger))
        run = next(c for c in self.vm_calls() if c["argv"][0] == "run")
        argv = run["argv"]
        stage = argv[argv.index("--writer-stage") + 1]
        self.assertEqual(Path(stage).name, "stage")
        self.assertFalse(Path(stage).parent.exists())
        tarball = argv[argv.index("--tarball") + 1]
        self.assertEqual(Path(tarball).name, "attempt-1.tar.gz")
        self.assertEqual(argv, ["run", HANDLE, "--task-id", "task-1-a1-f1", "--max-turns", "40", "--tarball", tarball,
                                "--suite-cmd", vm_writer_cmd.build_vm_writer_suite_cmd(VERIFY),
                                "--vm-writer", "--writer-spec", spec,
                                "--writer-stage", stage, "--timeout", "600"])
        self.assertTrue(run["tarball_gzip"])
        acquire = next(c for c in self.vm_calls() if c["argv"][0] == "acquire")["argv"]
        self.assertIn("--task-id", acquire)
        self.assertIn("--vm-writer", acquire)

    def test_old_entry_without_scan_proof_cannot_deliver(self) -> None:
        for response in ({"patch": PATCH}, {"scanned_tree": "1" * 40}):
            with self.subTest(response=tuple(response)):
                self.scenario(run={"rc": 0, "out": {"status": "exited", "exit_code": 0,
                                                     "stdout": json.dumps(response)}})
                result = self.run_lane(VM, self.record(VM), self.new_ledger())
                self.assertEqual((result.status, result.reason), ("failed", "vm_writer_scan_unconfirmed"))
                self.assertEqual(self.verbs(), ["acquire", "run", "release"])
                self.assertEqual(self.git(self.bare, "for-each-ref", "refs/heads/workro"), "")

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


# ---------------------------------------------------------------------------------------------
# Round 3: one regression test per review item.
# ---------------------------------------------------------------------------------------------

_TERMINAL_TYPES = ("worker_release", "release", "unknown_submitted")


def _is_terminal_row(ev: Dict[str, Any]) -> bool:
    return ev.get("type") in _TERMINAL_TYPES or (ev.get("type") == "receipt" and ev.get("status") in ("completed", "failed"))


def _roundtrip(ev: Dict[str, Any]) -> Dict[str, Any]:
    return json.loads(json.dumps(ev, ensure_ascii=True, allow_nan=False))


class Round3Base(VMWriterSharedTestBase):
    def new_ledger(self) -> Ledger:
        # Every run starts from a remote without writer branches, so each delivery pushes fresh.
        refs = subprocess.check_output(["git", "-C", str(self.bare), "for-each-ref", "--format=%(refname)", "refs/heads/workro"], text=True).split()
        for ref in refs:
            subprocess.run(["git", "-C", str(self.bare), "update-ref", "-d", ref], check=True)
        return super().new_ledger()

    def fail_append(self, ledger: Ledger, *, when: Callable[[List[Dict[str, Any]]], bool], exc: BaseException,
                    write_first: bool = False, times: int = 1) -> Any:
        """Patch ledger.append_many: the first `times` matching batches raise (optionally after writing)."""
        real = ledger.append_many
        state = {"hits": 0}

        def failing(rows, *a, **k):
            if state["hits"] < times and when(list(rows)):
                state["hits"] += 1
                if write_first:
                    real(rows, *a, **k)
                raise exc
            return real(rows, *a, **k)
        return patch.object(ledger, "append_many", side_effect=failing), state

    def retry_attempt2_ok(self, ledger: Ledger) -> None:
        self.scenario()
        (self.entry_dir / "calls.jsonl").unlink(missing_ok=True)
        self.assertIsNone(exec_local._check_ledger_dispatch_allowed(ledger, self.record(VM, attempt_id=2)))
        self.assert_ok(VM, self.run_lane(VM, self.record(VM, attempt_id=2), ledger))

    def types(self, ledger: Ledger) -> List[Any]:
        return [(e["type"], e.get("status")) for e in ledger.read_events()]


class Round3Item1LeakScanTests(Round3Base):
    def test_r3_item1_leak_scan_clean_and_no_email_literals(self) -> None:
        import contextlib
        import importlib.util
        import io
        repo_root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location("_leak_scan_r3", repo_root / "scripts" / "leak_scan.py")
        scanner = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(scanner)
        names = ["tests/test_s9_vm_writer_shared.py", "src/workro/remote_dispatch.py"]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = scanner.scan(repo_root, names, scanner.load_allowlist(repo_root), [])
        self.assertEqual((rc, out.getvalue()), (0, ""))
        source = Path(__file__).read_text(encoding="utf-8")
        self.assertEqual(scanner.PATTERNS["email"].findall(source), [])
        # The worker identity and the ssh userinfo push URL are assembled at runtime, never literal.
        self.assertNotIn(mail_address("workro-bot", "example.invalid"), source)
        self.assertNotIn(mail_address("git", "git.example.invalid"), source)


class Round3Item2UncertainAcquireTests(Round3Base):
    def _assert_held(self, ledger: Ledger, res: exec_local.ExecutionResult) -> None:
        self.assertEqual((res.status, res.slot_kept, res.reason), ("unknown_submitted", True, "vm_acquire_unconfirmed"))
        events = ledger.read_events()
        self.assertEqual(events[-1]["type"], "unknown_submitted")
        self.assertFalse(any(e["type"] == "submit" for e in events))
        self.assertEqual(count_inflight_dispatches(events), 1)

    def test_r3_item2_rc5_ambiguous_create_and_unleased_trip_or_term_keep_the_slot(self) -> None:
        # Acquire exit 5 with an ambiguous create answer whose body also says denied: no lease, no release.
        self.scenario(acquire={"rc": 5, "out": {"status": "denied", "ambiguous": True, "reason": "create_unknown", "http_status": 503}})
        ledger = self.new_ledger()
        self._assert_held(ledger, self.run_lane(VM, self.record(VM), ledger))
        self.assertEqual(self.verbs(), ["acquire"])

        for status in ("breaker_tripped", "terminated"):
            with self.subTest(status=status):
                self.scenario()
                ledger = self.new_ledger()
                res_obj = vm_adapter.VMWriterResult(status=status, reason="synthetic", vm_task_id="t", released=False)
                with patch.object(vm_adapter.VMWriterAdapter, "execute", return_value=res_obj):
                    self._assert_held(ledger, self.run_lane(VM, self.record(VM), ledger))

        # Contrast: a pre-acquire breaker_open frees the claim.
        ledger = self.new_ledger()
        res_obj = vm_adapter.VMWriterResult(status="breaker_open", reason="vm_plane_breaker_open", vm_task_id="t")
        with patch.object(vm_adapter.VMWriterAdapter, "execute", return_value=res_obj):
            res = self.run_lane(VM, self.record(VM), ledger)
        self.assertEqual(res.status, "before_submit_point")
        self.assertEqual(count_inflight_dispatches(ledger.read_events()), 0)


class Round3Item3LedgerFailureTests(Round3Base):
    @staticmethod
    def _terminal_batch(rows: List[Dict[str, Any]]) -> bool:
        return not any(r.get("type") in ("claim", "submit") for r in rows)

    @staticmethod
    def _submit_batch(rows: List[Dict[str, Any]]) -> bool:
        return any(r.get("type") == "submit" for r in rows)

    def test_r3_item3_ledger_error_on_first_receipt_append(self) -> None:
        for label, write_first in (("not_written", False), ("written_then_raised", True)):
            with self.subTest(case=label, release="confirmed"):
                self.scenario()
                ledger = self.new_ledger()
                patcher, state = self.fail_append(ledger, when=self._terminal_batch, exc=LedgerError("synthetic"), write_first=write_first)
                with patcher:
                    res = self.run_lane(VM, self.record(VM), ledger)
                self.assertEqual(state["hits"], 1)
                self.assert_ok(VM, res)
                # No duplicate rows, a confirmed worker_release, the slot is free and attempt 2 runs.
                self.assertEqual(self.types(ledger), [("claim", "write_ahead"), ("submit", "submitted"),
                                                      ("receipt", "completed"), ("worker_release", "released")])
                self.assertEqual(count_inflight_dispatches(ledger.read_events()), 0)
                self.retry_attempt2_ok(ledger)

        with self.subTest(release="unconfirmed"):
            self.scenario(release={"rc": 1, "out": {}})
            ledger = self.new_ledger()
            patcher, state = self.fail_append(ledger, when=self._terminal_batch, exc=LedgerError("synthetic"))
            with patcher:
                res = self.run_lane(VM, self.record(VM), ledger)
            self.assertEqual(state["hits"], 1)
            self.assertEqual((res.status, res.slot_kept, res.reason), ("unknown_submitted", True, "vm_release_unconfirmed"))
            self.assertEqual(self.types(ledger)[-1], ("unknown_submitted", "needs_you"))
            self.assertEqual(count_inflight_dispatches(ledger.read_events()), 1)

    def test_r3_item3_oserror_after_submit_row_was_appended(self) -> None:
        with self.subTest(release="confirmed"):
            ledger = self.new_ledger()
            patcher, state = self.fail_append(ledger, when=self._submit_batch, exc=OSError("synthetic fsync failure"), write_first=True)
            with patcher:
                res = self.run_lane(VM, self.record(VM), ledger)
            self.assertEqual(state["hits"], 1)
            self.assertEqual((res.status, res.slot_kept, res.reason), ("failed", False, "ledger_write_failed"))
            self.assertEqual(self.verbs(), ["acquire", "release"])
            self.assertEqual(self.types(ledger), [("claim", "write_ahead"), ("submit", "submitted"), ("receipt", "failed"),
                                                  ("worker_release", "released"), ("release", "attempt_failed")])
            self.assertEqual(count_inflight_dispatches(ledger.read_events()), 0)
            self.assertEqual(self.files_under(ledger, "vm_tarballs"), [])
            self.retry_attempt2_ok(ledger)

        with self.subTest(release="unconfirmed"):
            self.scenario(release={"rc": 1, "out": {}})
            ledger = self.new_ledger()
            patcher, state = self.fail_append(ledger, when=self._submit_batch, exc=OSError("synthetic fsync failure"), write_first=True)
            with patcher:
                res = self.run_lane(VM, self.record(VM), ledger)
            self.assertEqual((res.status, res.slot_kept), ("unknown_submitted", True))
            self.assertEqual(self.verbs(), ["acquire", "release"])
            self.assertEqual(self.types(ledger), [("claim", "write_ahead"), ("submit", "submitted"), ("unknown_submitted", "needs_you")])
            self.assertEqual(count_inflight_dispatches(ledger.read_events()), 1)
            self.scenario()
            res2 = self.run_lane(VM, self.record(VM, attempt_id=2), ledger)
            self.assertEqual((res2.status, res2.reason), ("rejected", "prior_attempt_unknown_submitted"))


class Round3Item4SharedTerminalWriterTests(Round3Base):
    def _orca_collect(self, ledger: Ledger, sub: exec_local.ExecutionResult, state: str) -> Any:
        did = sub.dispatch_id

        def runner(argv, **kwargs):
            if "worker-show" in argv:
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": did, "state": state, "waitingOnHuman": False}}), "")
            if "worker-release" in argv:
                return exec_local.CommandResult(0, "", "")
            raise AssertionError(f"unexpected argv: {argv}")
        clock = [100.0]
        return remote_dispatch.collect_remote(sub, ledger=ledger, placement=ORCA, config_dir=self.config_dir, runner=runner, now=NOW + 50,
                                              sleep=lambda s: clock.__setitem__(0, clock[0] + s), monotonic=lambda: clock[0])

    def _push_writer_branch(self) -> None:
        work = self.root / "orca-writer"
        subprocess.run(["git", "clone", "-q", str(self.bare), str(work)], check=True)
        self.git(work, "checkout", "-q", "-B", "writer", self.base_sha)
        (work / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(work, "-c", "user.name=Synthetic", "-c", "user.email=" + mail_address("synthetic", "example.invalid"),
                 "commit", "-q", "-am", "synthetic orca writer")
        self.git(work, "push", "-q", "--force", "origin", "HEAD:refs/heads/workro/task-1")

    def test_r3_item4_both_lanes_write_terminal_rows_through_one_helper(self) -> None:
        written: List[Dict[str, Any]] = []
        real = remote_dispatch._append_terminal_rows

        def spy(ledger, rows):
            rows = list(rows)
            written.extend(_roundtrip(r) for r in rows)
            return real(ledger, rows)

        ledgers: List[Ledger] = []
        with patch.object(remote_dispatch, "_append_terminal_rows", side_effect=spy):
            # vm_free success and failure.
            for scen in ({}, {"run": {"rc": 0, "out": {"status": "exited", "exit_code": 3, "stdout": ""}}}):
                self.scenario(**scen)
                ledgers.append(self.new_ledger())
                self.run_lane(VM, self.record(VM), ledgers[-1])
            # orca-remote submit-time failure.
            ledgers.append(self.new_ledger())
            res = self.run_lane(ORCA, self.record(ORCA), ledgers[-1], runner=lambda argv, **kw: exec_local.CommandResult(0, "not json", ""))
            self.assertEqual(res.status, "failed")
            # orca-remote collect: failed worker, then a pushed writer.
            ledgers.append(self.new_ledger())
            sub = self.run_lane(ORCA, self.record(ORCA), ledgers[-1])
            self.assertEqual(self._orca_collect(ledgers[-1], sub, "failed").outcome, "failed")
            ledgers.append(self.new_ledger())
            self._push_writer_branch()
            sub =self.run_lane(ORCA, self.record(ORCA), ledgers[-1])
            self.assertEqual(self._orca_collect(ledgers[-1], sub, "succeeded").outcome, "pushed")

        terminal = [ev for ld in ledgers for ev in ld.read_events() if _is_terminal_row(ev)]
        kinds = {(ev["placement"], ev["type"], ev.get("status")) for ev in terminal}
        for kind in ((VM, "receipt", "completed"), (VM, "receipt", "failed"), (VM, "worker_release", "released"), (VM, "release", "attempt_failed"),
                     (ORCA, "receipt", "completed"), (ORCA, "receipt", "failed"), (ORCA, "worker_release", "released"), (ORCA, "release", "attempt_failed")):
            self.assertIn(kind, kinds)
        for ev in terminal:
            self.assertIn(ev, written)

    def test_r3_item4_no_vm_only_append_code(self) -> None:
        import inspect
        for fn in (remote_dispatch._execute_vm_free_writer, remote_dispatch._record_vm_writer_outcome):
            src = inspect.getsource(fn)
            self.assertNotIn("ledger.append", src, fn.__name__)
            self.assertNotIn("_event(", src, fn.__name__)


class Round3Item5RemoteOnlyBaseTests(Round3Base):
    def push_remote_only(self) -> str:
        """A commit with the committed AGENTS.md that exists only on the bare remote."""
        work = self.root / "remote-only"
        subprocess.run(["git", "clone", "-q", str(self.bare), str(work)], check=True)
        self.git(work, "checkout", "-q", "-B", "rework-remote", self.base_sha)
        (work / "src" / "other.py").write_text("VALUE = 3\n", encoding="utf-8")
        self.git(work, "add", "-A")
        self.git(work, "-c", "user.name=Synthetic", "-c", "user.email=" + mail_address("synthetic", "example.invalid"),
                 "commit", "-q", "-m", "synthetic remote-only rework base")
        sha = self.git(work, "rev-parse", "HEAD")
        self.git(work, "push", "-q", "origin", "HEAD:refs/heads/rework-remote")
        return sha

    def has_local_commit(self, sha: str) -> bool:
        return subprocess.run(["git", "-C", str(self.repo_dir), "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True).returncode == 0

    def test_r3_item5_remote_only_rework_base_submits_on_both_lanes(self) -> None:
        sha = self.push_remote_only()
        self.assertFalse(self.has_local_commit(sha))
        for lane in LANES:
            with self.subTest(lane=lane):
                ledger = self.new_ledger()
                self.seed_rework(ledger, "impl-1", sha)
                res = self.run_lane(lane, self.record(lane, attempt_id=2, base_sha=sha), ledger)
                self.assert_ok(lane, res)
                self.assertNotEqual(res.reason, "vm_missing_pinned_base")
                submit = next(e for e in ledger.read_events() if e["type"] == "submit")
                self.assertEqual(submit["sha"], sha)
        self.assertTrue(self.has_local_commit(sha))
        run = next(c for c in self.vm_calls() if c["argv"][0] == "run")
        self.assertTrue(run["tarball_gzip"])


class Round3Item6SettlementTests(Round3Base):
    def test_r3_item6_success_receipt_settles_its_submit_and_rework_attempt2_proceeds(self) -> None:
        from workro import exec_local_config
        rec = self.record(VM)
        self.assertIn(rec.agent, exec_local_config.VALID_AGENTS)
        self.assertIn(rec.family, exec_local_config.VALID_FAMILIES)
        ledger = self.new_ledger()
        self.assert_ok(VM, self.run_lane(VM, rec, ledger))
        events = ledger.read_events()
        submit = next(e for e in events if e["type"] == "submit")
        receipt = next(e for e in events if e["type"] == "receipt")
        self.assertEqual((receipt["agent"], receipt["family"]), ("codex", "openai"))
        pending = {"node": submit["node"], "attempt": submit["attempt"], "lane": submit["placement"], "dispatch_id": submit["sample_ref"],
                   "node_type": submit["node_type"], "fence": submit.get("fence"), "repo": submit.get("repo"), "sha": submit.get("sha")}
        self.assertTrue(exec_local_config._is_bound_terminal_receipt(receipt, pending, "task-1"))
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger), 0)

        # A review asks for rework on the pushed writer commit (remote only): attempt 2 proceeds.
        pushed = subprocess.check_output(["git", "-C", str(self.bare), "rev-parse", "refs/heads/workro/task-1"], text=True).strip()
        self.seed_rework(ledger, "impl-1", pushed)
        attempt2 = self.record(VM, attempt_id=2, base_sha=pushed)
        self.assertIsNone(exec_local._check_ledger_dispatch_allowed(ledger, attempt2))
        (self.entry_dir / "calls.jsonl").unlink(missing_ok=True)
        rework_patch = PATCH.replace("-    return 41\n+    return 42\n", "-    return 42\n+    return 43\n")
        self.scenario(run={"rc": 0, "stage_patch": rework_patch, "out": {"status": "exited", "exit_code": 0}})
        res2 = self.run_lane(VM, attempt2, ledger)
        self.assertNotEqual(res2.reason, "prior_attempt_pending_submit")
        self.assert_ok(VM, res2)
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger), 0)


class Round3Item7VerifySourceTests(Round3Base):
    def test_r3_item7_suite_cmd_and_prompt_header_read_the_same_commands(self) -> None:
        node_cmd, hand_verify, hand_accept = ["python3 tools/node_check.py"], ["python3 tools/hand_verify.py"], ["python3 tools/hand_accept.py"]
        cases = (
            ("node_before_handover", {"verify_commands": node_cmd}, {"acceptance": hand_accept}, node_cmd),
            ("verify_before_acceptance", None, {"verify_commands": hand_verify, "acceptance": hand_accept}, hand_verify),
            ("node_acceptance_after_handover_verify", {"acceptance": node_cmd}, {"verify_commands": hand_verify}, hand_verify),
        )
        for label, node, extra, expected in cases:
            with self.subTest(case=label):
                ledger = self.new_ledger()
                handover = self.handover(acceptance=None)
                handover.update(extra)
                self.assertEqual(remote_dispatch._remote_verify_commands(handover, node), expected)
                self.assert_ok(VM, self.run_lane(VM, self.record(VM), ledger, handover=handover, node=node))
                run = next(c for c in self.vm_calls() if c["argv"][0] == "run")["argv"]
                self.assertEqual(run[run.index("--suite-cmd") + 1], vm_writer_cmd.build_vm_writer_suite_cmd(expected))
                spec = self.writer_prompt(ledger, VM)
                self.assertIn(f"验收命令：{'; '.join(expected)}\n", spec)


# ---------------------------------------------------------------------------------------------
# Round 4 (findings close): one regression test per item.
# ---------------------------------------------------------------------------------------------

def _submit_batch(rows: List[Dict[str, Any]]) -> bool:
    return any(r.get("type") == "submit" for r in rows)


def _claim_batch(rows: List[Dict[str, Any]]) -> bool:
    return any(r.get("type") == "claim" for r in rows)


def _terminal_batch(rows: List[Dict[str, Any]]) -> bool:
    return not any(r.get("type") in ("claim", "submit") for r in rows)


class Round4Item1NoSubmitLedgerFaultTests(Round3Base):
    def test_r4_item1_confirmed_release_after_ledger_fault_before_submit(self) -> None:
        with self.subTest(release="confirmed"):
            ledger = self.new_ledger()
            patcher, state = self.fail_append(ledger, when=_submit_batch, exc=OSError("synthetic write failure"))
            with patcher:
                res = self.run_lane(VM, self.record(VM), ledger)
            self.assertEqual(state["hits"], 1)
            self.assertEqual((res.status, res.submitted, res.slot_kept, res.reason), ("rejected", False, False, "ledger_write_failed"))
            self.assertEqual(self.verbs(), ["acquire", "release"])
            events = ledger.read_events()
            self.assertEqual(self.types(ledger), [("claim", "write_ahead"), ("receipt", "submit_not_started"), ("worker_release", "released")])
            self.assertEqual((events[-1]["sample_ref"], events[-1]["attempt"]), (vm_adapter.build_vm_task_id("task-1", attempt=1, fence=1), 1))
            for ev in events:
                self.assertEqual(validate_event(ev), ev)
            self.assertEqual(count_inflight_dispatches(events), 0)
            self.retry_attempt2_ok(ledger)

        with self.subTest(release="unconfirmed"):
            self.scenario(release={"rc": 1, "out": {}})
            ledger = self.new_ledger()
            patcher, state = self.fail_append(ledger, when=_submit_batch, exc=OSError("synthetic write failure"))
            with patcher:
                res = self.run_lane(VM, self.record(VM), ledger)
            self.assertEqual((res.status, res.slot_kept), ("unknown_submitted", True))
            self.assertEqual(self.types(ledger), [("claim", "write_ahead"), ("unknown_submitted", "needs_you")])
            self.assertEqual(count_inflight_dispatches(ledger.read_events()), 1)
            self.scenario()
            res2 = self.run_lane(VM, self.record(VM, attempt_id=2), ledger)
            self.assertEqual((res2.status, res2.reason), ("rejected", "prior_attempt_unknown_submitted"))


class Round4Item2VmAgentSettlementTests(Round3Base):
    def vm_record(self, attempt_id: int = 1) -> exec_local.DispatchRecord:
        return dataclasses.replace(self.record(VM, attempt_id=attempt_id), agent="vm", model="gpt-5.4", family="openai")

    def test_r4_item2_vm_agent_implement_record_settles_its_submit(self) -> None:
        from workro import exec_local_config
        rec = self.vm_record()
        self.assertEqual((rec.lane, rec.agent, rec.node_type, rec.family), ("instabox-vm", "vm", "implement", "openai"))
        self.assertNotIn(rec.model.lower(), exec_local_config.FORBIDDEN_MODELS)
        ledger = self.new_ledger()
        self.assert_ok(VM, self.run_lane(VM, rec, ledger))
        events = ledger.read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        submit = next(e for e in events if e["type"] == "submit")
        receipt = next(e for e in events if e["type"] == "receipt")
        self.assertEqual((submit["agent"], submit["placement"], submit["lane"]), ("vm", VM, "instabox-vm"))
        self.assertEqual((receipt["agent"], receipt["family"], receipt["model"], receipt["lane"]), ("codex", "openai", "gpt-5.4", "instabox-vm"))
        pending = {"node": submit["node"], "attempt": submit["attempt"], "lane": submit["placement"], "dispatch_id": submit["sample_ref"],
                   "node_type": submit["node_type"], "fence": submit.get("fence"), "repo": submit.get("repo"), "sha": submit.get("sha")}
        self.assertTrue(exec_local_config._is_bound_terminal_receipt(receipt, pending, "task-1"))
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger), 0)
        self.assertEqual(count_inflight_dispatches(events), 0)

        attempt2 = self.vm_record(attempt_id=2)
        self.assertIsNone(exec_local._check_ledger_dispatch_allowed(ledger, attempt2))
        self.scenario()
        (self.entry_dir / "calls.jsonl").unlink(missing_ok=True)
        res2 = self.run_lane(VM, attempt2, ledger)
        self.assertNotEqual(res2.reason, "prior_attempt_pending_submit")
        self.assert_ok(VM, res2)
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger), 0)


class Round4Item3ClaimWriteErrorTests(Round3Base):
    def test_r4_item3_claim_written_then_oserror_is_closed_and_retry_proceeds(self) -> None:
        ledger = self.new_ledger()
        patcher, state = self.fail_append(ledger, when=_claim_batch, exc=OSError("synthetic fsync failure"), write_first=True)
        with patcher:
            res = self.run_lane(VM, self.record(VM), ledger)
        self.assertEqual(state["hits"], 1)
        self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "ledger_write_failed"))
        self.assertEqual(self.vm_calls(), [])
        self.assertEqual(self.files_under(ledger, "specs"), [])
        self.assertEqual(self.files_under(ledger, "vm_tarballs"), [])
        self.assertEqual(self.types(ledger), [("claim", "write_ahead"), ("receipt", "submit_not_started")])
        self.assertEqual(count_inflight_dispatches(ledger.read_events()), 0)
        # The same attempt is retried and is not blocked by its own claim.
        self.assertIsNone(exec_local._check_ledger_dispatch_allowed(ledger, self.record(VM)))
        res2 = self.run_lane(VM, self.record(VM), ledger)
        self.assertNotEqual(res2.reason, "prior_attempt_pending_claim")
        self.assert_ok(VM, res2)


class Round4Item4LedgerErrorBeforeSubmitTests(Round3Base):
    def _assert_released(self, ledger: Ledger, res: exec_local.ExecutionResult) -> None:
        self.assertEqual((res.status, res.submitted, res.slot_kept), ("rejected", False, False))
        self.assertEqual(self.verbs(), ["acquire", "release"])
        types = self.types(ledger)
        self.assertNotIn(("submit", "submitted"), types)
        self.assertEqual(types[-1], ("worker_release", "released"))
        self.assertEqual(count_inflight_dispatches(ledger.read_events()), 0)
        self.retry_attempt2_ok(ledger)

    def test_r4_item4_ledger_error_before_submit_row_records_confirmed_release(self) -> None:
        with self.subTest(source="submit_append"):
            ledger = self.new_ledger()
            patcher, state = self.fail_append(ledger, when=_submit_batch, exc=LedgerError("synthetic ledger failure"))
            with patcher:
                res = self.run_lane(VM, self.record(VM), ledger)
            self.assertEqual(state["hits"], 1)
            self.assertEqual(res.reason, "ledger_write_failed")
            self._assert_released(ledger, res)

        with self.subTest(source="pre_submit_check"):
            ledger = self.new_ledger()
            calls = [0]

            def pre_submit_check() -> Optional[str]:
                calls[0] += 1
                if calls[0] == 2:  # inside the submit hook, after acquire
                    raise LedgerError("synthetic ledger read failure")
                return None

            res = self.run_lane(VM, self.record(VM), ledger, pre_submit_check=pre_submit_check)
            self.assertEqual(calls[0], 2)
            self.assertEqual(res.reason, "final_gate_unreadable")
            self._assert_released(ledger, res)


class Round4Item5DurableSubmitTests(Round3Base):
    def test_r4_item5_durable_submit_with_unreadable_ledger_once_is_reported_submitted(self) -> None:
        ledger = self.new_ledger()
        real_append, real_read = ledger.append_many, ledger.read_events
        state = {"append_hits": 0, "read_armed": False, "read_hits": 0}

        def failing_append(rows, *a, **k):
            if state["append_hits"] == 0 and _submit_batch(list(rows)):
                state["append_hits"] += 1
                real_append(rows, *a, **k)
                state["read_armed"] = True
                raise OSError("synthetic fsync failure")
            return real_append(rows, *a, **k)

        def failing_read(*a, **k):
            if state["read_armed"]:
                state["read_armed"] = False
                state["read_hits"] += 1
                raise OSError("synthetic read failure")
            return real_read(*a, **k)

        with patch.object(ledger, "append_many", side_effect=failing_append), patch.object(ledger, "read_events", side_effect=failing_read):
            res = self.run_lane(VM, self.record(VM), ledger)
        self.assertEqual((state["append_hits"], state["read_hits"]), (1, 1))
        self.assertEqual((res.status, res.submitted, res.slot_kept, res.reason), ("failed", True, False, "ledger_write_failed"))
        self.assertEqual(self.verbs(), ["acquire", "release"])
        types = self.types(ledger)
        self.assertNotIn(("receipt", "submit_not_started"), types)
        self.assertEqual(types, [("claim", "write_ahead"), ("submit", "submitted"), ("receipt", "failed"),
                                 ("worker_release", "released"), ("release", "attempt_failed")])
        self.assertEqual(count_inflight_dispatches(ledger.read_events()), 0)
        self.retry_attempt2_ok(ledger)


class Round4Item6RepeatedTerminalWriteFailureTests(Round3Base):
    def test_r4_item6_two_failed_terminal_writes_then_success(self) -> None:
        with self.subTest(case="confirmed_run"):
            ledger = self.new_ledger()
            patcher, state = self.fail_append(ledger, when=_terminal_batch, exc=LedgerError("synthetic"), times=2)
            with patcher:
                res = self.run_lane(VM, self.record(VM), ledger)
            self.assertEqual(state["hits"], 2)
            self.assert_ok(VM, res)
            self.assertEqual(self.types(ledger), [("claim", "write_ahead"), ("submit", "submitted"),
                                                  ("receipt", "completed"), ("worker_release", "released")])
            self.assertEqual(count_inflight_dispatches(ledger.read_events()), 0)

        with self.subTest(case="ambiguous_acquire_rc5"):
            self.scenario(acquire={"rc": 5, "out": {"ambiguous": True, "reason": "create_unknown", "http_status": 503}})
            ledger = self.new_ledger()
            patcher, state = self.fail_append(ledger, when=_terminal_batch, exc=OSError("synthetic"), times=2)
            with patcher:
                res = self.run_lane(VM, self.record(VM), ledger)
            self.assertEqual(state["hits"], 2)
            self.assertEqual((res.status, res.slot_kept, res.reason), ("unknown_submitted", True, "vm_acquire_unconfirmed"))
            self.assertEqual(self.types(ledger), [("claim", "write_ahead"), ("unknown_submitted", "needs_you")])
            self.assertEqual(count_inflight_dispatches(ledger.read_events()), 1)


class Round4Item7OneVerifySourceTests(Round3Base):
    def test_r4_item7_prompt_and_suite_cmd_share_one_read_even_if_handover_changes(self) -> None:
        changed = ["python3 tools/changed_later.py"]
        real = remote_dispatch._resolve_remote_base_and_rules
        for lane in LANES:
            with self.subTest(lane=lane):
                ledger = self.new_ledger()
                handover = self.handover()

                def mutate_then_resolve(*a, _h=handover, **k):
                    # Between the verify read and the prompt: the handover changes.
                    _h["acceptance"] = list(changed)
                    return real(*a, **k)

                with patch.object(remote_dispatch, "_resolve_remote_base_and_rules", side_effect=mutate_then_resolve):
                    self.assert_ok(lane, self.run_lane(lane, self.record(lane), ledger, handover=handover))
                self.assertEqual(handover["acceptance"], changed)
                spec = self.writer_prompt(ledger, lane)
                self.assertIn(f"验收命令：{'; '.join(VERIFY)}\n", spec)
                self.assertNotIn(changed[0], spec)
                if lane == VM:
                    run = next(c for c in self.vm_calls() if c["argv"][0] == "run")["argv"]
                    self.assertEqual(run[run.index("--suite-cmd") + 1], vm_writer_cmd.build_vm_writer_suite_cmd(VERIFY))


class Round4Item8MissingCommandsParityTests(Round3Base):
    def test_r4_item8_missing_commands_reject_before_spec_claim_and_submit_on_both_lanes(self) -> None:
        def no_orca(argv, **kwargs):
            raise AssertionError(f"orca submit attempted: {argv}")

        reasons = {}
        for lane in LANES:
            with self.subTest(lane=lane):
                ledger = self.new_ledger()
                with patch.object(remote_dispatch, "_write_remote_spec", side_effect=AssertionError("spec written")):
                    res = self.run_lane(lane, self.record(lane), ledger, handover=self.handover(acceptance=None), runner=no_orca)
                self.assert_clean_reject(ledger, res, "missing_verify_commands")
                self.assertIsNone(exec_local._check_ledger_dispatch_allowed(ledger, self.record(lane)))
                reasons[lane] = res.reason
        self.assertEqual(reasons[ORCA], reasons[VM])


# ---------------------------------------------------------------------------------------------
# Round 5: the remote verify command source reads each handover or node field at most once.
# ---------------------------------------------------------------------------------------------

FIRST, SECOND = ["python3 first.py"], ["python3 second.py"]


class _FlipOnGet(dict):
    """dict whose get returns the saved value, then replaces a watched field with a second list."""

    def __init__(self, *args: Any, watch: tuple = (), **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.watch = tuple(watch)
        self.reads: Dict[str, int] = {}

    def get(self, key: Any, default: Any = None) -> Any:
        self.reads[key] = self.reads.get(key, 0) + 1
        value = super().get(key, default)
        if key in self.watch:
            self[key] = list(SECOND)
        return value


class Round5SingleReadVerifySourceTests(Round3Base):
    def test_r5_case1_handover_acceptance_read_once(self) -> None:
        handover = _FlipOnGet({"node": "impl-1", "data_level": "normal", "acceptance": list(FIRST)}, watch=("acceptance",))
        self.assertEqual(remote_dispatch._remote_verify_commands(handover, None), FIRST)
        self.assertEqual(handover.reads.get("acceptance"), 1)

    def test_r5_case2_handover_verify_commands_read_once(self) -> None:
        handover = _FlipOnGet({"node": "impl-1", "data_level": "normal", "verify_commands": list(FIRST)}, watch=("verify_commands",))
        self.assertEqual(remote_dispatch._remote_verify_commands(handover, None), FIRST)
        self.assertEqual(handover.reads.get("verify_commands"), 1)

    def test_r5_case3_node_acceptance_read_once_and_handover_acceptance_not_read(self) -> None:
        node = _FlipOnGet({"acceptance": list(FIRST)}, watch=("acceptance",))
        handover = _FlipOnGet({"node": "impl-1", "data_level": "normal", "acceptance": ["python3 handover.py"]}, watch=("acceptance",))
        self.assertEqual(remote_dispatch._remote_verify_commands(handover, node), FIRST)
        self.assertEqual(node.reads.get("acceptance"), 1)
        self.assertEqual(handover.reads.get("acceptance", 0), 0)

    def test_r5_case4_end_to_end_prompt_and_suite_cmd_use_first_list(self) -> None:
        for lane in LANES:
            with self.subTest(lane=lane):
                ledger = self.new_ledger()
                handover = _FlipOnGet({"node": "impl-1", "data_level": "normal", "acceptance": list(FIRST)}, watch=("acceptance",))
                self.assert_ok(lane, self.run_lane(lane, self.record(lane), ledger, handover=handover))
                spec = self.writer_prompt(ledger, lane)
                self.assertIn(FIRST[0], spec)
                self.assertNotIn(SECOND[0], spec)
                if lane == VM:
                    run = next(c for c in self.vm_calls() if c["argv"][0] == "run")["argv"]
                    self.assertEqual(run[run.index("--suite-cmd") + 1], vm_writer_cmd.build_vm_writer_suite_cmd(FIRST))

    def test_r5_case5_precedence_unchanged_empty_values_fall_through(self) -> None:
        hand_accept, hand_verify = ["python3 tools/hand_accept.py"], ["python3 tools/hand_verify.py"]
        cases = (
            ("empty_node_list_falls_through", {"verify_commands": [], "acceptance": []}, {"verify_commands": hand_verify}, hand_verify),
            ("empty_verify_falls_through_to_acceptance", None, {"verify_commands": [], "acceptance": hand_accept}, hand_accept),
            ("empty_node_and_verify_fall_to_handover_acceptance", {"verify_commands": []}, {"verify_commands": [], "acceptance": hand_accept}, hand_accept),
            ("node_verify_before_handover", {"verify_commands": FIRST}, {"verify_commands": hand_verify, "acceptance": hand_accept}, FIRST),
        )
        for label, node, handover, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(remote_dispatch._remote_verify_commands(handover, node), expected)
        self.assertIsNone(remote_dispatch._pick_node_then_handover({"acceptance": []}, {"acceptance": ""}, "acceptance"))


class LockFreeWhileVmWorksTests(Round3Base):
    OTHER = {"type": "claim", "node": "impl-9", "graph": "task-9", "attempt": 1, "fence": 9, "timestamp": NOW}

    def setUp(self) -> None:
        super().setUp()
        sample = {"loadavg": [0.25, 0.5, 0.75], "writer_processes": 0}
        load = patch.object(remote_dispatch.load_telemetry, "sample_local_load", return_value=sample)
        load.start()
        self.addCleanup(load.stop)

    def lock_is_free(self, ledger: Ledger) -> bool:
        with open(ledger.lock_path, "a+", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    def during(self, verb: str, hook: Callable[[], None]) -> Any:
        """Call hook just before the lease adapter's real verb: acquire is before the submit row, run after it."""
        real = getattr(remote_dispatch._VMWriterRunLease, verb)

        def wrapped(lease, *a, **k):
            hook()
            return real(lease, *a, **k)
        return patch.object(remote_dispatch._VMWriterRunLease, verb, wrapped)

    def test_other_ledger_gets_the_lock_while_the_writer_runs(self) -> None:
        for verb, at in (("acquire", 1), ("run", 2)):
            with self.subTest(verb=verb):
                ledger = self.new_ledger()
                other, free = Ledger(ledger.state_dir), []

                def hook() -> None:
                    free.append(self.lock_is_free(ledger))
                    if free[-1]:
                        with other.exclusive_lock():
                            other.append(self.OTHER)

                # dispatch_node holds the lock around the lane: it is freed too, and held again on return.
                with self.during(verb, hook), ledger.exclusive_lock():
                    res = self.run_lane(VM, self.record(VM), ledger)
                    self.assertFalse(self.lock_is_free(ledger))
                self.assertEqual(free, [True])
                self.assertTrue(self.lock_is_free(ledger))
                self.assert_ok(VM, res)
                rows = self.types(ledger)
                self.assertEqual(rows.pop(at), ("claim", None))
                self.assertEqual(rows, [("claim", "write_ahead"), ("submit", "submitted"), ("receipt", "completed"), ("worker_release", "released")])
                self.assertEqual(self.files_under(ledger, "vm_tarballs"), [])

    def test_outer_lock_is_restored_when_lock_file_becomes_read_only(self) -> None:
        ledger = self.new_ledger()
        with ledger.exclusive_lock():
            try:
                with self.during("release", lambda: os.chmod(ledger.lock_path, 0o400)):
                    res = self.run_lane(VM, self.record(VM), ledger)
            finally:
                os.chmod(ledger.lock_path, 0o600)
            self.assertFalse(self.lock_is_free(ledger))
            self.assert_ok(VM, res)
            self.assertEqual(self.types(ledger)[-2:], [("receipt", "completed"), ("worker_release", "released")])
        self.assertTrue(self.lock_is_free(ledger))

    def test_lock_that_does_not_come_back_refuses_every_later_append(self) -> None:
        def replace_lock_file(ledger: Ledger) -> None:
            path = Path(ledger.lock_path)
            path.unlink()
            path.touch()

        cases = (("failed_call", OSError("synthetic lock failure"), OSError),
                 ("interrupt", KeyboardInterrupt(), KeyboardInterrupt),
                 ("replaced_file", None, LedgerError))
        for label, exc, raised in cases:
            with self.subTest(case=label):
                ledger = self.new_ledger()
                other, held, real_flock = Ledger(ledger.state_dir), [], fcntl.flock

                def flock(fd: int, op: int) -> None:
                    # held is the descriptor of the outer level: only its lock call after the VM fails.
                    if exc is not None and held == [fd] and op == fcntl.LOCK_EX:
                        raise exc
                    real_flock(fd, op)

                def on_release() -> None:
                    if exc is None:
                        replace_lock_file(ledger)

                # Three levels: two here, as in dispatch_node and a caller of it, and the lane's own.
                with ledger.exclusive_lock():
                    held.append(ledger._lock_file.fileno())
                    write_batch = ledger.append_many
                    with ledger.exclusive_lock():
                        with self.during("release", on_release), patch.object(fcntl, "flock", side_effect=flock), \
                                self.assertRaises(raised):
                            self.run_lane(VM, self.record(VM), ledger)
                        self.assertTrue(self.lock_is_free(ledger))
                        with self.assertRaises(LedgerError):
                            ledger.append(self.OTHER)
                        self.assertEqual(ledger._lock_depth, 2)
                        with other.exclusive_lock():
                            with self.assertRaises(LedgerError):
                                write_batch([self.OTHER])
                            with self.assertRaises(LedgerError):
                                ledger.append_many(events=[self.OTHER])
                    with self.assertRaises(LedgerError):
                        ledger.append_many([self.OTHER])
                # Every level ended without an error of its own; the refusal outlives them for this object only.
                self.assertEqual(ledger._lock_depth, 0)
                with self.assertRaises(LedgerError):
                    ledger.append(self.OTHER)
                with self.assertRaises(LedgerError):
                    write_batch([self.OTHER])
                self.assertTrue(self.lock_is_free(ledger))
                self.assertEqual(self.types(other), [("claim", "write_ahead"), ("submit", "submitted")])
                self.assertEqual(self.files_under(ledger, "vm_tarballs"), [])
                self.assertEqual(self.files_under(ledger, "specs"), [])
                other.append(self.OTHER)
                self.assertEqual(other.read_events()[-1], self.OTHER)

    def test_interrupt_on_first_line_of_lock_restore_blocks_outer_append(self) -> None:
        ledger = self.new_ledger()
        other = Ledger(ledger.state_dir)
        releasing = False

        def on_release() -> None:
            nonlocal releasing
            releasing = True

        def interrupt(frame, event, arg):
            if frame.f_code is remote_dispatch._without_ledger_lock.__code__:
                if releasing and event == "line":
                    raise KeyboardInterrupt
                return interrupt

        with ledger.exclusive_lock():
            previous = sys.gettrace()
            try:
                sys.settrace(interrupt)
                with self.during("release", on_release), self.assertRaises(KeyboardInterrupt):
                    self.run_lane(VM, self.record(VM), ledger)
            finally:
                sys.settrace(previous)
            self.assertEqual(ledger._lock_depth, 1)
            self.assertTrue(self.lock_is_free(ledger))
            with other.exclusive_lock(), self.assertRaises(LedgerError):
                ledger.append(self.OTHER)
        self.assertEqual(ledger._lock_depth, 0)
        self.assertEqual(self.types(other), [("claim", "write_ahead"), ("submit", "submitted")])
        self.assertEqual(self.files_under(ledger, "specs"), [])
        self.assertEqual(self.files_under(ledger, "vm_tarballs"), [])

    def test_interrupted_writer_gives_the_lock_back_and_outer_levels_can_append(self) -> None:
        ledger = self.new_ledger()
        with ledger.exclusive_lock():
            with patch.object(remote_dispatch._VMWriterRunLease, "run", side_effect=KeyboardInterrupt), \
                    self.assertRaises(KeyboardInterrupt):
                self.run_lane(VM, self.record(VM), ledger)
            self.assertFalse(self.lock_is_free(ledger))
            ledger.append(self.OTHER)
        self.assertTrue(self.lock_is_free(ledger))
        self.assertEqual(self.types(ledger), [("claim", "write_ahead"), ("submit", "submitted"), ("claim", None)])
        self.assertEqual(self.files_under(ledger, "vm_tarballs"), [])
        self.assertEqual(self.files_under(ledger, "specs"), [])

    def test_undecodable_ledger_at_the_last_check_keeps_the_final_gate_result(self) -> None:
        def write_bad_bytes() -> None:
            with open(ledger.path, "ab") as fh:
                fh.write(b"\xff\xfe\n")

        def engine_recheck() -> None:
            ledger.read_events()

        for check in (None, engine_recheck):
            with self.subTest(engine_recheck=check is not None):
                ledger = self.new_ledger()
                with self.during("acquire", write_bad_bytes):
                    res = self.run_lane(VM, self.record(VM), ledger, pre_submit_check=check)
                self.assertEqual((res.status, res.submitted, res.reason, res.slot_kept), ("rejected", False, "final_gate_unreadable", False))
                self.assertEqual(self.verbs(), ["acquire", "release"])
                rows = [json.loads(line) for line in Path(ledger.path).read_bytes().splitlines() if line != b"\xff\xfe"]
                self.assertEqual([(e["type"], e["status"], e["reason"]) for e in rows[1:]],
                                 [("receipt", "submit_not_started", "before_submit_point:final_gate_unreadable"),
                                  ("worker_release", "released", "vm_released")])

    def test_pre_submit_heartbeats_do_not_replace_the_writer_claim(self) -> None:
        ledger, rec = self.new_ledger(), self.record(VM)
        scheduler = Scheduler([make_node(rec.node_id, rec.owned_files, graph=rec.task_id)], ledger)
        claim = scheduler.claim(rec.node_id, now=NOW)

        def heartbeat() -> None:
            self.assertTrue(scheduler.heartbeat(rec.node_id, now=NOW, fence=claim["fence"]))

        res = self.run_lane(VM, rec, ledger, pre_submit_check=heartbeat)
        self.assert_ok(VM, res)
        self.assertEqual(self.types(ledger), [
            ("claim", "claimed"), ("claim", "heartbeat"), ("claim", "write_ahead"), ("claim", "heartbeat"),
            ("submit", "submitted"), ("receipt", "completed"), ("worker_release", "released"),
        ])

    def test_ownership_release_keeps_the_scheduler_claim_live(self) -> None:
        ledger, rec = self.new_ledger(), self.record(VM)
        scheduler = Scheduler([make_node(rec.node_id, rec.owned_files, graph=rec.task_id)], ledger)
        claim = scheduler.claim(rec.node_id, now=NOW)
        checks = []

        def mark_ownership_release() -> None:
            self.assertTrue(self.lock_is_free(ledger))
            Ledger(ledger.state_dir).append({
                "type": "release", "status": "ownership_released", "node": rec.node_id,
                "graph": rec.task_id, "attempt": rec.attempt_id, "fence": claim["fence"], "timestamp": NOW,
            })

        def recheck() -> None:
            checks.append(scheduler.accept_receipt(rec.node_id, claim["fence"]))

        with self.during("acquire", mark_ownership_release):
            res = self.run_lane(VM, rec, ledger, pre_submit_check=recheck)
        self.assertEqual(checks, [True, True])
        self.assert_ok(VM, res)
        self.assertEqual(self.types(ledger), [
            ("claim", "claimed"), ("claim", "write_ahead"), ("release", "ownership_released"),
            ("submit", "submitted"), ("receipt", "completed"), ("worker_release", "released"),
        ])

    def test_dispatch_retries_same_route_when_capacity_returns(self) -> None:
        lanes_file = self.config_dir / "lanes.json"
        lanes = json.loads(lanes_file.read_text())
        lanes["lanes"].insert(0, make_lane("vm-writer", agent="codex", placement=VM))
        lanes_file.write_text(json.dumps(lanes))
        limits_file = self.config_dir / "limits.json"
        limits = json.loads(limits_file.read_text())
        limits["max_inflight_dispatches"] = {"value": 1}
        limits_file.write_text(json.dumps(limits))
        other = Ledger(os.path.realpath(self.state))
        job = {**self.OTHER, "placement": "local", "sample_ref": "other-job"}

        def occupy_slot() -> None:
            self.assertTrue(self.lock_is_free(other))
            other.append({**job, "type": "submit", "status": "submitted"})

        args = ("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        with patch.dict(os.environ, {"WORKRO_STATE_DIR": other.state_dir}):
            self.intake_plan_claim()
            code, route, _ = self.route_node()
            self.assertEqual(code, 0, route)
            self.assertEqual(route[0]["decision"]["placement"], VM)
            with self.during("acquire", occupy_slot):
                code, rows, _ = self.invoke(*args)
            self.assertEqual((code, rows[0]["reason"], rows[0]["submitted"]), (1, "workro_inflight_cap", False))
            self.assertEqual(self.verbs(), ["acquire", "release"])
            self.assertEqual(other.read_events()[-1]["reason"], "before_submit_point:workro_inflight_cap")
            self.assertEqual(self.files_under(other, "specs"), [])
            self.assertEqual(self.files_under(other, "vm_tarballs"), [])
            other.append({**job, "type": "receipt", "status": "completed", "exit_code": 0})
            self.assertEqual(count_inflight_dispatches(other.read_events()), 0)
            code, rows, _ = self.invoke(*args)
        self.assertEqual(code, 0, rows)
        self.assertEqual((rows[0]["status"], rows[0]["attempt_id"]), ("completed", 1))
        self.assertEqual(self.verbs(), ["acquire", "release", "acquire", "run", "release"])

    def test_policy_tightened_during_last_submit_ledger_read_prevents_run(self) -> None:
        ledger = self.new_ledger()
        read = ledger.read_events
        post_claim_reads = 0

        def tighten_policy():
            nonlocal post_claim_reads
            rows = read()
            if rows and rows[-1].get("status") == "write_ahead":
                post_claim_reads += 1
                if post_claim_reads == 2:
                    self.set_policy(local_only=True)
            return rows

        with patch.object(ledger, "read_events", side_effect=tighten_policy):
            res = self.run_lane(VM, self.record(VM), ledger)
        self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "repo_policy_local_only"))
        self.assertEqual(self.types(ledger), [("claim", "write_ahead"), ("receipt", "submit_not_started")])
        self.assertEqual(self.verbs(), ["acquire", "release"])

    def test_second_start_of_the_same_attempt_is_refused(self) -> None:
        for verb, reason in (("acquire", "prior_attempt_pending_claim"), ("run", "prior_attempt_pending_submit")):
            with self.subTest(verb=verb):
                ledger, second = self.new_ledger(), []

                def hook() -> None:
                    if not second and self.lock_is_free(ledger):
                        second.append(None)
                        second[0] = self.run_lane(VM, self.record(VM), Ledger(ledger.state_dir))

                with self.during(verb, hook):
                    self.assert_ok(VM, self.run_lane(VM, self.record(VM), ledger))
                self.assertEqual([(r.status, r.reason) for r in second], [("rejected", reason)])
                self.assertEqual(self.verbs(), ["acquire", "run", "release"])
                self.assertEqual(len(ledger.read_events()), 4)

    def test_spec_cleanup_keeps_completed_attempt_from_running_again(self) -> None:
        ledger, rec = self.new_ledger(), self.record(VM)
        self.assert_ok(VM, self.run_lane(VM, rec, ledger))
        events = ledger.read_events()
        again = self.run_lane(VM, rec, ledger)
        self.assertEqual((again.status, again.submitted, again.reason), ("rejected", False, "spec_file_already_exists"))
        self.assertEqual(self.verbs(), ["acquire", "run", "release"])
        self.assertEqual(ledger.read_events(), events)

    def test_interrupted_spec_write_cleans_up_before_retry(self) -> None:
        ledger, rec = self.new_ledger(), self.record(VM)
        write_spec = exec_local._write_spec_file

        def interrupted_write(*args, **kwargs):
            write_spec(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(exec_local, "_write_spec_file", side_effect=interrupted_write), self.assertRaises(KeyboardInterrupt):
            self.run_lane(VM, rec, ledger)
        self.assertEqual(ledger.read_events(), [])
        self.assertEqual(self.files_under(ledger, "specs"), [])
        self.assert_ok(VM, self.run_lane(VM, rec, ledger))

    def test_vm_cleanup_preserves_existing_files(self) -> None:
        rec = self.record(VM)
        for category, leaf, reason in (
            ("specs", exec_local._spec_leaf(rec), "spec_file_already_exists"),
            ("vm_tarballs", "attempt-1.tar.gz", "vm_missing_pinned_base"),
        ):
            with self.subTest(category=category):
                ledger = self.new_ledger()
                existing = Path(exec_local._attempt_subpath(ledger.state_dir, category, rec, leaf))
                existing.parent.mkdir(parents=True)
                existing.write_bytes(b"existing")
                result = self.run_lane(VM, rec, ledger)
                self.assertEqual(result.reason, reason)
                self.assertEqual(existing.read_bytes(), b"existing")
                self.assertEqual(self.files_under(ledger, "specs") + self.files_under(ledger, "vm_tarballs"), [existing])
                self.assertEqual(ledger.read_events(), [])
                self.assertEqual(self.verbs(), [])

    def test_on_submit_holds_the_ledger_lock_across_checks_and_submit_row(self) -> None:
        ledger = self.new_ledger()
        seen: List[Any] = []
        in_vm = False

        def on_acquire() -> None:
            nonlocal in_vm
            in_vm = True
            seen.append(("acquire", self.lock_is_free(ledger)))

        def pre_submit() -> None:
            if in_vm:
                seen.append(("pre_submit_check", self.lock_is_free(ledger)))

        real_recheck = remote_dispatch._recheck_remote_egress_policy
        real_append_submit = remote_dispatch._append_submit

        def checked_recheck(*a: Any, **k: Any) -> Any:
            if in_vm:
                seen.append(("final_gate", self.lock_is_free(ledger)))
            return real_recheck(*a, **k)

        def checked_append_submit(*a: Any, **k: Any) -> Any:
            if in_vm:
                seen.append(("append_submit", self.lock_is_free(ledger)))
            return real_append_submit(*a, **k)

        with self.during("acquire", on_acquire), \
                self.during("run", lambda: seen.append(("run", self.lock_is_free(ledger)))), \
                patch.object(remote_dispatch, "_recheck_remote_egress_policy", side_effect=checked_recheck), \
                patch.object(remote_dispatch, "_append_submit", side_effect=checked_append_submit), \
                ledger.exclusive_lock():
            res = self.run_lane(VM, self.record(VM), ledger, pre_submit_check=pre_submit)
        self.assert_ok(VM, res)
        self.assertEqual(seen, [
            ("acquire", True), ("pre_submit_check", False), ("final_gate", False),
            ("append_submit", False), ("run", True),
        ])

    def test_attempt_closed_before_submit_gets_no_submit_row(self) -> None:
        mine = {"node": "impl-1", "graph": "task-1", "attempt": 1, "fence": 1, "timestamp": NOW}
        unfenced = {**mine, "type": "release", "status": "attempt_failed"}
        cases = (
            ("closed", {**mine, "type": "receipt", "placement": VM, "state": "before_submit_point", "status": "submit_not_started"}, False),
            ("released", {**mine, "type": "release", "status": "attempt_failed"}, False),
            ("replaced", {**mine, "type": "claim", "attempt": 2, "fence": 2}, False),
            ("heartbeat", {**mine, "type": "claim", "status": "heartbeat", "lease_until": NOW + 60}, True),
            ("other_node", {**self.OTHER, "type": "release", "status": "attempt_failed"}, True),
            ("released_without_fence", unfenced, False),
        )
        for label, row, submits in cases:
            with self.subTest(case=label):
                ledger = self.new_ledger()
                hook = lambda: self.lock_is_free(ledger) and Ledger(ledger.state_dir).append(row)
                rec = self.record(VM)
                if row is unfenced:
                    rec = dataclasses.replace(rec, fence=None)
                with self.during("acquire", hook):
                    res = self.run_lane(VM, rec, ledger)
                self.assertEqual(ledger.read_events()[1], row)
                self.assertEqual(("submit", "submitted") in self.types(ledger), submits)
                if submits:
                    self.assert_ok(VM, res)
                    continue
                self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "stale_fence_at_submit"))
                self.assertEqual(self.verbs(), ["acquire", "release"])
                self.assertEqual(ledger.read_events()[-1]["reason"], "before_submit_point:stale_fence_at_submit")
                self.assertEqual(self.files_under(ledger, "vm_tarballs"), [])
                self.assertEqual(self.files_under(ledger, "specs"), [])

    def test_exception_after_submit_records_the_failed_rows(self) -> None:
        ledger = self.new_ledger()
        with patch.object(remote_dispatch._VMWriterRunLease, "run", side_effect=OSError("synthetic run failure")):
            res = self.run_lane(VM, self.record(VM), ledger)
        self.assertEqual((res.status, res.reason, res.slot_kept), ("failed", "vm_writer_failed", False))
        self.assertEqual([(e["type"], e.get("status"), e.get("reason")) for e in ledger.read_events()][2:],
                         [("receipt", "failed", "vm_writer_failed: vm_entry_failed"), ("worker_release", "released", "vm_released"),
                          ("release", "attempt_failed", "vm_writer_failed: vm_entry_failed")])
        self.assertEqual(self.verbs(), ["acquire", "release"])
        self.assertEqual(self.files_under(ledger, "vm_tarballs"), [])

    def test_unknown_submit_row_is_found_behind_rows_of_other_nodes(self) -> None:
        ledger = self.new_ledger()
        patcher, state = self.fail_append(ledger, when=_submit_batch, exc=OSError("synthetic fsync failure"), write_first=True)
        real_read, reads = ledger.read_events, []

        def failing_read():
            if state["hits"] and len(reads) < remote_dispatch._LEDGER_READ_TRIES:
                reads.append(1)
                raise OSError("synthetic read failure")
            return real_read()

        other = lambda: self.lock_is_free(ledger) and Ledger(ledger.state_dir).append(self.OTHER)
        with patcher, patch.object(ledger, "read_events", side_effect=failing_read), self.during("release", other):
            res = self.run_lane(VM, self.record(VM), ledger)
        self.assertEqual((res.status, res.submitted, res.reason), ("failed", True, "ledger_write_failed"))
        self.assertEqual(self.types(ledger), [("claim", "write_ahead"), ("submit", "submitted"), ("claim", None), ("receipt", "failed"),
                                              ("worker_release", "released"), ("release", "attempt_failed")])


if __name__ == "__main__":
    unittest.main()
