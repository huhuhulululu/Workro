"""Implement writer still running at collect limit keeps the attempt open for resume."""
from __future__ import annotations

import dataclasses
import json
import subprocess
import unittest

from tests import test_remote_dispatch
from tests._helpers_remote_dispatch import remote_submit_event, submit_ok

from tests import test_writer_next_attempt as writer_next_attempt
from workro import exec_local, remote_dispatch
from workro.ledger import Ledger

DID, NODE_ID, TASK = "ctx_still1", "n-still", "t-still"
POLL_S = 5.0
Result = exec_local.CommandResult


def state(name, waiting=False, **fields):
    return Result(0, json.dumps({"ok": True, "result": {"dispatchId": DID, "state": name, "waitingOnHuman": waiting, **fields}}), "")


RUNNING, SUCCEEDED = state("running"), state("succeeded")
MISSING = Result(1, "", "synthetic failure")


class CollectStillRunningTests(unittest.TestCase):
    def setUp(self):
        self.fx = test_remote_dispatch.RemoteAOrcaDispatchTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.addCleanup(self.fx.tearDown)
        self.count = 0

    def push(self):
        return self.fx._push_branch_commit(f"workro/{TASK}")

    def submit_writer(self, ledger):
        return submit_ok(self.fx._make_record(node_id=NODE_ID, task_id=TASK), ledger, self.fx.config_dir, DID)

    def collect(self, *steps, submit=None, timeout_s=300.0, ledger=None, execution=None):
        if ledger is None:
            self.count += 1
            ledger = Ledger(str(self.fx.root / f"state-still-{self.count}"))
        if execution is None:
            sub = (submit or self.submit_writer)(ledger)
            self.assertEqual(sub.status, "submitted", sub)
            execution = sub
        before = len(ledger.read_events())
        self.now, self.verbs = 0.0, []

        def runner(argv, **kwargs):
            self.verbs.append(argv[2])
            if argv[2] == "worker-release":
                return Result(0, "", "")
            self.assertEqual(argv[2], "worker-show")
            return steps[min(len(self.verbs), len(steps)) - 1]

        def sleep(seconds):
            self.assertGreater(seconds, 0)
            self.now += seconds

        result = remote_dispatch.collect_remote(
            execution, ledger=ledger, placement="remote-a", config_dir=self.fx.config_dir, runner=runner, git_runner=exec_local.default_runner,
            now=1700000010.0, timeout_s=timeout_s, sleep=sleep, monotonic=lambda: self.now)
        keys = ("type", "state", "status", "reason", "exit_code", "commit", "sample_ref", "attempt", "fence")
        rows = [{key: row.get(key) for key in keys} for row in ledger.read_events()[before:]]
        return result, rows, ledger, execution

    def test_running_at_limit_writes_backpressure_then_resume_collects(self):
        pushed = self.push()
        timeout = 2.5 * POLL_S
        result, rows, ledger, execution = self.collect(state("running"), timeout_s=timeout)
        self.assertEqual((result.outcome, result.reason, result.commit), ("needs_human", "collect_timeout", None))
        self.assertEqual([(row["type"], row["state"], row["status"], row["reason"]) for row in rows],
                         [("receipt", "retryable_failed", "backpressure", "collect_timeout")])
        execution, _, err = remote_dispatch.load_submitted_remote_execution(ledger.read_events(), NODE_ID)
        self.assertIsNone(err)
        result2, rows2, _, _ = self.collect(SUCCEEDED, ledger=ledger, execution=execution)
        self.assertEqual((result2.outcome, result2.commit), ("pushed", pushed))
        completed = [row for row in rows2 if row.get("state") == "completed"]
        self.assertEqual(len(completed), 1)
        result3, rows3, _, _ = self.collect(SUCCEEDED, ledger=ledger, execution=execution)
        self.assertEqual(result3.outcome, "refused")
        self.assertEqual(rows3, [])

    def test_two_collect_limits_then_delivery(self):
        pushed = self.push()
        timeout = 2.5 * POLL_S
        _, rows1, ledger, execution = self.collect(RUNNING, timeout_s=timeout)
        self.assertEqual(rows1[0]["reason"], "collect_timeout")
        execution, _, err = remote_dispatch.load_submitted_remote_execution(ledger.read_events(), NODE_ID)
        self.assertIsNone(err)
        _, rows2, _, _ = self.collect(RUNNING, ledger=ledger, execution=execution, timeout_s=timeout)
        self.assertEqual(len([r for r in rows2 if r.get("reason") == "collect_timeout"]), 1)
        execution, _, err = remote_dispatch.load_submitted_remote_execution(ledger.read_events(), NODE_ID)
        self.assertIsNone(err)
        result3, rows3, _, _ = self.collect(SUCCEEDED, ledger=ledger, execution=execution)
        self.assertEqual((result3.outcome, result3.commit), ("pushed", pushed))
        backpressure = [r for r in rows1 + rows2 if r.get("status") == "backpressure"]
        self.assertEqual(len(backpressure), 2)

    def test_unanswered_last_poll_after_running_stays_unknown_submitted(self):
        timeout = 2.5 * POLL_S
        result, rows, _, _ = self.collect(RUNNING, RUNNING, MISSING, timeout_s=timeout)
        self.assertEqual((result.outcome, result.reason), ("needs_human", "collect_timeout"))
        self.assertEqual([(row["type"], row["status"], row["reason"]) for row in rows],
                         [("unknown_submitted", "needs_you", "collect_timeout")])

    def test_resume_after_timeout_sees_dead_writer(self):
        timeout = 2.5 * POLL_S
        _, rows1, ledger, execution = self.collect(RUNNING, timeout_s=timeout)
        self.assertEqual(rows1[0]["status"], "backpressure")
        execution, _, err = remote_dispatch.load_submitted_remote_execution(ledger.read_events(), NODE_ID)
        self.assertIsNone(err)
        result2, rows2, _, _ = self.collect(state("dead"), state("dead"), ledger=ledger, execution=execution)
        self.assertEqual((result2.outcome, result2.reason), ("failed", "orca_worker_dead"))
        self.assertFalse(any(row.get("status") == "backpressure" for row in rows2))

    def test_review_at_limit_still_unknown_submitted(self):
        tip = self.push()

        def submit_review(ledger):
            writer = remote_submit_event(node=NODE_ID, graph=TASK, feature=TASK, branch=f"workro/{TASK}", sample_ref="ctx_writer",
                                         timestamp=1700000000, repo=self.fx.REPO, sha=self.fx.base_sha)
            ledger.append_many([writer, dict(writer, type="receipt", state="completed", status="completed", exit_code=0, commit=tip),
                                dict(type="graph_accepted", node="review", writer_node_id=NODE_ID)])
            record = self.fx._make_record(agent="grok", model="grok-4", family="xai", node_id="review", task_id=TASK)
            sub = submit_ok(dataclasses.replace(record, node_type="review", owned_files=()), ledger, self.fx.config_dir, DID)
            self.assertEqual(sub.branch, "workro/rev-review")
            return sub

        timeout = 2.5 * POLL_S
        result, rows, _, _ = self.collect(RUNNING, submit=submit_review, timeout_s=timeout)
        self.assertEqual((result.outcome, result.reason), ("needs_human", "collect_timeout"))
        self.assertEqual([(row["type"], row["status"]) for row in rows], [("unknown_submitted", "needs_you")])
        self.assertFalse(any(row.get("type") == "receipt" for row in rows))


class CollectStillRunningDriverTests(unittest.TestCase):
    def test_driver_resume_reuses_single_dispatch(self):
        case = writer_next_attempt.WriterNextAttemptTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        self.assertIsNone(case.drive(writer_next_attempt.PAIRED))
        case.assert_stopped(1, "collect_timeout")
        timeout_rows = [ev for ev in case.events("receipt") if ev.get("reason") == "collect_timeout"]
        self.assertEqual((len(timeout_rows), timeout_rows[0]["status"]), (1, "backpressure"))
        submits = case.events("submit")
        self.assertEqual((len(submits), len(case.events("claim")), len(case.events("route"))), (1, 1, 1))
        first_ref = submits[0]["sample_ref"]
        self.assertIsNone(case.drive())
        case.assert_stopped(1, "collect_timeout")
        timeout_receipts = [ev for ev in case.events("receipt") if ev.get("reason") == "collect_timeout"]
        self.assertEqual(len(timeout_receipts), 2)
        self.assertEqual(case.attempts(), [1])
        self.assertEqual(len(case.events("submit")), 1)
        self.assertEqual(case.events("submit")[0]["sample_ref"], first_ref)


if __name__ == "__main__":
    unittest.main()