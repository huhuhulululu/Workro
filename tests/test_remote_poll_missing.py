"""A failed worker-show during a collection is a missing observation; a clear wrong answer still ends it at once."""
from __future__ import annotations

import dataclasses
import json
import subprocess
import unittest

from tests import test_remote_dispatch, test_remote_review
from tests._helpers_remote_dispatch import submit_ok
from workro import accept, exec_local, remote_dispatch
from workro.ledger import Ledger

DID, NODE, TASK = "ctx_poll01", "n-poll", "t-poll"
POLL_S, CALL_S = 5.0, 15.0  # poll_interval_s and timeouts.poll_s of the fixture configuration.
Result = exec_local.CommandResult


def answer(doc, rc=0):
    return Result(rc, json.dumps(doc), "")


def state(name, did=DID):
    return answer({"ok": True, "result": {"dispatchId": did, "state": name, "waitingOnHuman": False}})


def error(code, message="synthetic failure", rc=1):
    return answer({"ok": False, "error": {"code": code, "message": message}}, rc)


RUNNING, SUCCEEDED = state("running"), state("succeeded")
# One failure of each kind, with the reason that ended the collection at its first one.
MISSING = {
    "timeout": (subprocess.TimeoutExpired("orca", CALL_S), "collect_orca_poll_timeout", None),
    "no_start": (FileNotFoundError(2, "synthetic"), "collect_orca_poll_entry_exec_failed", None),
    "exit_1": (Result(1, "", "synthetic failure"), "collect_orca_poll_exit_1", 1),
    "exit_1_other_error": (error("runtime_unavailable"), "collect_orca_poll_exit_1", 1),
    "unknown_state_error": (error("runtime_error", "Unknown dispatch state"), "collect_orca_poll_exit_1", 1),
    "missing_cache": (error("not_found", "Status cache file not found"), "collect_orca_poll_exit_1", 1),
    "generic_not_found": (error("not_found"), "collect_orca_poll_exit_1", 1),
    "exit_1_with_state": (Result(1, SUCCEEDED.stdout, ""), "collect_orca_poll_exit_1", 1),
    "empty": (Result(0, "", ""), "collect_empty_orca_output", 0),
    "no_json": (Result(0, "synthetic banner", ""), "collect_invalid_orca_json", 0),
    "no_result": (answer({"ok": True}), "collect_invalid_worker_show_json", 0),
    "empty_result": (answer({"ok": True, "result": {}}), "collect_dispatch_id_mismatch", 0),
    "missing_state": (answer({"ok": True, "result": {"dispatchId": DID}}), "collect_missing_worker_state", 0),
    "invalid_id": (state("succeeded", 123), "collect_invalid_dispatch_id", 0),
    "other_error": (error("runtime_unavailable", rc=0), "collect_orca_worker_show_error:runtime_unavailable", 0),
}
CLEAR_WRONG = {
    "other_dispatch": (state("succeeded", "ctx_other1"), "collect_dispatch_id_mismatch", 0),
    "other_dispatch_exit_1": (Result(1, state("succeeded", "ctx_other1").stdout, ""), "collect_orca_poll_exit_1", 1),
    "no_dispatch": (error("dispatch_not_found", rc=0), "collect_orca_worker_show_error:dispatch_not_found", 0),
    "no_dispatch_exit_1": (error("not_found", "No such dispatch"), "collect_orca_poll_exit_1", 1),
    "unknown_dispatch_named": (error("runtime_error", f"Unknown dispatch: {DID}"), "collect_orca_poll_exit_1", 1),
    "no_dispatch_message": (error("runtime_error", f"Dispatch not found: {DID}"), "collect_orca_poll_exit_1", 1),
    "no_dispatch_named": (error("runtime_error", f"dispatch {DID} does not exist"), "collect_orca_poll_exit_1", 1),
}


class RemotePollMissingTests(unittest.TestCase):
    def setUp(self):
        self.fx = test_remote_dispatch.RemoteAOrcaDispatchTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.addCleanup(self.fx.tearDown)
        self.pushed = self.fx._push_branch_commit(f"workro/{TASK}")
        self.count = 0

    def collect(self, reply, *, timeout=300.0):
        """Collect with `reply(now, n)` as the n-th worker-show; only the fake clock moves."""
        self.count += 1
        ledger = Ledger(str(self.fx.root / f"state-poll-{self.count}"))
        sub = submit_ok(self.fx._make_record(node_id=NODE, task_id=TASK), ledger, self.fx.config_dir, DID)
        return self.collect_submitted(ledger, sub, reply, timeout=timeout)

    def collect_submitted(self, ledger, sub, reply, *, timeout=300.0):
        self.assertEqual(sub.status, "submitted", sub)
        before = len(ledger.read_events())
        self.now, self.verbs, self.sleeps, self.call_timeouts = 0.0, [], [], []

        def runner(argv, **kwargs):
            self.verbs.append(argv[2])
            if argv[2] == "worker-release":
                return Result(0, "", "")
            self.assertEqual(argv[2], "worker-show")
            self.call_timeouts.append(kwargs["timeout"])
            self.assertEqual(len(ledger.read_events()), before)  # Nothing is written while polling.
            step = reply(self.now, len(self.verbs))
            if isinstance(step, subprocess.TimeoutExpired):
                self.now += kwargs["timeout"]
            if isinstance(step, Exception):
                raise step
            return step

        def sleep(seconds):
            self.assertGreater(seconds, 0)
            self.sleeps.append(seconds)
            self.now += seconds

        result = remote_dispatch.collect_remote(
            sub, ledger=ledger, placement="remote-a", config_dir=self.fx.config_dir, runner=runner,
            now=1700000010.0, timeout_s=timeout, sleep=sleep, monotonic=lambda: self.now)
        keys = ("type", "state", "status", "reason", "exit_code", "commit", "sample_ref", "attempt", "fence")
        return result, [{key: row.get(key) for key in keys} for row in ledger.read_events()[before:]]

    def script(self, *steps, **kwargs):
        return self.collect(lambda now, n: steps[n - 1], **kwargs)

    def assert_collected(self, result):
        self.assertEqual((result.outcome, result.reason, result.commit), ("pushed", "pushed", self.pushed), result)

    def assert_unknown(self, result, rows, outcome, reason, rc):
        """The result and the single row that such an end has always produced."""
        self.assertEqual((result.outcome, result.reason, result.exit_code, result.commit), (outcome, reason, rc, None))
        self.assertEqual([(row["type"], row["status"], row["reason"], row["exit_code"]) for row in rows],
                         [("unknown_submitted", "needs_you", reason, rc)])
        self.assertEqual(set(self.verbs), {"worker-show"})

    def test_a_one_failure_of_each_kind_then_collected(self):
        clean, clean_rows = self.script(RUNNING, SUCCEEDED)
        self.assert_collected(clean)
        for kind, (step, _, _) in MISSING.items():
            with self.subTest(kind=kind):
                result, rows = self.script(step, RUNNING, SUCCEEDED)
                self.assert_collected(result)
                self.assertEqual(rows, clean_rows)
                self.assertEqual(self.sleeps, [POLL_S, POLL_S])
                self.assertEqual(self.verbs, ["worker-show"] * 3 + ["worker-release"])

    def test_b_failures_in_a_row_end_it_after_120_seconds(self):
        for kind, (step, reason, rc) in MISSING.items():
            with self.subTest(kind=kind):
                result, rows = self.collect(lambda now, n: step)
                self.assert_unknown(result, rows, "failed", reason, rc)
                # The first failure is seen when its call ends; a timed-out call costs poll_s more each time.
                cost = CALL_S if kind == "timeout" else 0.0
                self.assertEqual(self.now, cost + 120.0)
                self.assertEqual(len(self.verbs), 7 if kind == "timeout" else 24)

    def test_b_the_reason_is_that_of_the_last_failure(self):
        for last in ("exit_1", "empty"):
            with self.subTest(last=last):
                other = "empty" if last == "exit_1" else "exit_1"
                result, rows = self.collect(lambda now, n: RUNNING if n == 1 else MISSING[last if now >= 120 else other][0])
                self.assert_unknown(result, rows, "failed", *MISSING[last][1:])

    def test_missing_limit_bounds_sleep_and_prevents_another_call(self):
        step, reason, rc = MISSING["exit_1"]
        for interval, timeout, calls, final_pause in ((7, 122, 18, 1), (180, 300, 1, 120)):
            with self.subTest(interval=interval):
                self.fx._write_orca_local_exec(orca_overrides={"poll_interval_s": interval})
                result, rows = self.collect(lambda now, n: step if now < 120 else SUCCEEDED, timeout=timeout)
                self.assert_unknown(result, rows, "failed", reason, rc)
                self.assertEqual((self.now, len(self.verbs), self.sleeps[-1]), (120, calls, final_pause))

    def test_missing_limit_bounds_the_in_flight_call(self):
        self.fx._write_orca_local_exec(orca_overrides={"poll_interval_s": 117})
        exit_one, reason, rc = MISSING["exit_1"]
        for late_success in (False, True):
            with self.subTest(late_success=late_success):
                def reply(now, n):
                    if n == 1:
                        return exit_one
                    if late_success:
                        self.now += 4
                        return SUCCEEDED
                    return MISSING["timeout"][0]

                result, rows = self.collect(reply)
                expected = (reason, rc) if late_success else MISSING["timeout"][1:]
                self.assert_unknown(result, rows, "failed", *expected)
                self.assertEqual(self.call_timeouts, [CALL_S, 3])

    def test_c_a_good_answer_starts_the_count_again(self):
        good = {
            "running": RUNNING,
            "server_record": answer({"ok": True, "result": {"dispatchId": DID, "state": "running", "stage": "server_record"}}),
        }
        for label, step in good.items():
            with self.subTest(good=label):
                failed = MISSING["exit_1"][0]
                result, _ = self.collect(lambda now, n: step if now == 105 else SUCCEEDED if now > 210 else failed)
                self.assert_collected(result)
                self.assertEqual(self.now, 215.0)

    def test_review_collects_pushed_verdict_after_a_missing_poll(self):
        ledger = Ledger(str(self.fx.root / "state-review"))
        writer = self.fx._make_record(node_id=NODE, task_id=TASK)
        sub = submit_ok(writer, ledger, self.fx.config_dir, DID)
        result, _ = self.collect_submitted(ledger, sub, lambda now, n: SUCCEEDED)
        self.assert_collected(result)

        ledger.append({"type": "graph_accepted", "node": "review", "writer_node_id": NODE})
        record = self.fx._make_record(node_id="review", task_id="review-task", agent="grok", model="grok-4", family="xai")
        reviewer_id = "ctx_review1"
        review = submit_ok(dataclasses.replace(record, node_type="review", owned_files=()), ledger,
                           self.fx.config_dir, reviewer_id)
        self.assertEqual(review.status, "submitted", review)
        worker = self.fx.root / f"push-work-workro_{TASK}"
        digest, _, err = accept.compute_diff_sha256(worker, self.fx.base_sha, self.pushed)
        self.assertIsNone(err)
        test_remote_review.RemoteReviewTest._push_review_verdict(self.fx, worker, self.pushed, review, digest=digest)
        verdict_commit = self.fx.git(worker, "rev-parse", "HEAD")

        # A dead review worker with a published verdict is collected immediately.
        replies = [MISSING["empty_result"][0], state("dead", reviewer_id)]
        result, rows = self.collect_submitted(ledger, review, lambda now, n: replies[n - 1])
        self.assertEqual((result.outcome, result.commit), ("pushed", verdict_commit))
        self.assertEqual([row["type"] for row in rows], ["receipt", "worker_release"])
        self.assertEqual(self.verbs, ["worker-show", "worker-show", "worker-release"])
        self.assertEqual(self.sleeps, [POLL_S])

    def test_d_the_deadline_comes_first(self):
        for kind, (step, _, rc) in MISSING.items():
            for timeout in (52.0, 120.0):  # At 120 seconds both limits meet: the deadline names the result.
                with self.subTest(kind=kind, timeout=timeout):
                    result, rows = self.collect(lambda now, n: step, timeout=timeout)
                    self.assert_unknown(result, rows, "needs_human", "collect_timeout", rc)
                    self.assertEqual(self.now, timeout)

    def test_e_a_clear_wrong_answer_ends_it_at_once(self):
        for kind, (step, reason, rc) in CLEAR_WRONG.items():
            with self.subTest(kind=kind):
                result, rows = self.script(step)
                self.assert_unknown(result, rows, "failed", reason, rc)
                self.assertEqual((self.verbs, self.sleeps), (["worker-show"], []))

    def test_e_a_changed_configuration_ends_it_before_the_next_call(self):
        for overrides, reason in (({"enabled": False}, "remote_a_orca_unconfigured"),
                                  ({"environment": "remote-b-env"}, "orca_environment_changed")):
            with self.subTest(reason=reason):
                self.fx._write_orca_local_exec()

                def reply(now, n):
                    self.fx._write_orca_local_exec(orca_overrides=overrides)
                    return MISSING["exit_1"][0]

                result, rows = self.collect(reply)
                self.assertEqual((result.outcome, result.reason, rows), ("refused", reason, []))
                self.assertEqual(self.verbs, ["worker-show"])


if __name__ == "__main__":
    unittest.main()
