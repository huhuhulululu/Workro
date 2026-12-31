"""Implement writer still running at collect limit keeps the attempt open for resume."""
from __future__ import annotations

import dataclasses
import json
import unittest
from unittest.mock import patch

from tests import _helpers_remote_dispatch as test_remote_dispatch
from tests._helpers_remote_dispatch import remote_submit_event, submit_ok
from tests import test_writer_next_attempt as writer_next_attempt
from workro import cli, exec_local, remote_dispatch
from workro.ledger import Ledger

DID, NODE_ID, TASK = "ctx_still1", "n-still", "t-still"
POLL_S = 5.0
Result = exec_local.CommandResult


def state(name, waiting=False, **fields):
    return Result(0, json.dumps({"ok": True, "result": {"dispatchId": DID, "state": name, "waitingOnHuman": waiting, **fields}}), "")


RUNNING, SUCCEEDED = state("running", liveness="live"), state("succeeded", stage="settled", liveness="exited", waiting="unknown")
AT_WORK = state("ready", stage="input_accepted", liveness="live", waiting="unknown")
MISSING = Result(1, "", "synthetic failure")


class CollectStillRunningTests(unittest.TestCase):
    def setUp(self):
        self.fx = test_remote_dispatch.RemoteAOrcaDispatchBase()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.addCleanup(self.fx.tearDown)
        self.count = 0

    def push(self):
        return self.fx._push_branch_commit(f"workro/{TASK}")

    def submit_writer(self, ledger):
        return submit_ok(self.fx._make_record(node_id=NODE_ID, task_id=TASK), ledger, self.fx.config_dir, DID)

    def collect(self, *steps, submit=None, timeout_s=300.0, ledger=None, execution=None, monotonic=None, arrive=None):
        """One worker-show answer per step, the last one repeats; `arrive` sets the clock when an answer comes in."""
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
            if arrive:
                self.now = arrive.get(len(self.verbs), self.now)
            return steps[min(len(self.verbs), len(steps)) - 1]

        def sleep(seconds):
            self.assertGreater(seconds, 0)
            self.now += seconds

        result = remote_dispatch.collect_remote(
            execution, ledger=ledger, placement="remote-a", config_dir=self.fx.config_dir, runner=runner, git_runner=exec_local.default_runner,
            now=1700000010.0, timeout_s=timeout_s, sleep=sleep, monotonic=monotonic or (lambda: self.now))
        keys = ("type", "state", "status", "reason", "exit_code", "commit", "sample_ref", "attempt", "fence")
        rows = [{key: row.get(key) for key in keys} for row in ledger.read_events()[before:]]
        return result, rows, ledger, execution

    def test_running_at_limit_writes_backpressure_then_resume_collects(self):
        pushed = self.push()
        timeout = 2.5 * POLL_S
        result, rows, ledger, execution = self.collect(AT_WORK, timeout_s=timeout)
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

    def assert_open(self, result, rows, still_open):
        self.assertEqual((result.outcome, result.reason), ("needs_human", "collect_timeout"))
        self.assertEqual([(row["type"], row["status"], row["reason"]) for row in rows],
                         [("receipt", "backpressure", "collect_timeout") if still_open else ("unknown_submitted", "needs_you", "collect_timeout")])

    def test_limit_before_the_next_poll_is_started_uses_the_poll_before_it(self):
        started = set()
        for last, still_open in ((RUNNING, True), (MISSING, False), (state("dead"), False)):
            for below in range(1, 5):
                with self.subTest(last=last.stdout, below=below):
                    ticks = []

                    def monotonic():
                        # From the second answer on, the clock is read `below` times just below the limit and then at it.
                        if len(self.verbs) < 2:
                            return self.now
                        ticks.append(None)
                        return 9.999 if len(ticks) <= below else 10.0

                    result, rows, ledger, _ = self.collect(RUNNING, last, timeout_s=10.0, monotonic=monotonic)
                    started.add(len(self.verbs))
                    self.assert_open(result, rows, still_open)
                    _, _, err = remote_dispatch.load_submitted_remote_execution(ledger.read_events(), NODE_ID)
                    self.assertEqual(err, None if still_open else "unknown_submitted")
        self.assertLessEqual({2, 3}, started)  # The limit fell both before and after the start of a third poll.

    def test_an_answer_that_arrives_at_or_after_the_limit_counts_with_what_it_says(self):
        cases = ((RUNNING, True), (MISSING, False), (Result(0, "not json", ""), False), (SUCCEEDED, False),
                 (state("dead"), False), (state("running"), False), (state("running", "unknown"), False))
        for late, still_open in cases:
            for seen_at in (10.0, 11.0):
                with self.subTest(late=late.stdout, seen_at=seen_at):
                    result, rows, _, _ = self.collect(RUNNING, late, timeout_s=10.0, arrive={2: seen_at})
                    self.assertEqual(self.verbs, ["worker-show"] * 2)
                    self.assert_open(result, rows, still_open)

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
        self.assertIsNone(case.drive(dict(writer_next_attempt.PAIRED, worker_liveness="live")))
        case.assert_stopped(1, "collect_timeout")
        timeout_rows = [ev for ev in case.events("receipt") if ev.get("reason") == "collect_timeout"]
        self.assertEqual((len(timeout_rows), timeout_rows[0]["status"]), (1, "backpressure"))
        submits = case.events("submit")
        self.assertEqual((len(submits), len(case.events("claim")), len(case.events("route"))), (1, 1, 1))
        self.assertIsNone(case.drive())
        case.assert_stopped(1, "collect_timeout")
        self.assertEqual(len([ev for ev in case.events("receipt") if ev.get("reason") == "collect_timeout"]), 2)
        case.push(commit=True)
        tip = case.git("-C", str(case.repo_dir), "rev-parse", "HEAD")
        main = cli.main

        def main_with_git(argv, runner=None):
            """The runner of the driver fixture answers for the worker only; the branch is read with the real git."""
            def with_git(cmd, **kwargs):
                return exec_local.default_runner(cmd, **kwargs) if "ls-remote" in cmd else runner(cmd, **kwargs)
            return main(argv, runner=runner and with_git)

        with patch.object(cli, "main", main_with_git):
            self.assertEqual(case.drive(dict(writer_next_attempt.PAIRED, worker_state="succeeded")), "remote-a", case.stderr)
        self.assertEqual([ev["commit"] for ev in case.events("receipt") if ev["status"] == "completed"], [tip])
        self.assertEqual(case.events("submit"), submits)
        self.assertEqual((case.attempts(), len(case.events("route"))), ([1], 1))
        self.assertEqual([call[0] for call in case.calls].count("dispatch"), 1)
        self.assertNotIn("stop", [call[0] for call in case.calls])


if __name__ == "__main__":
    unittest.main()
