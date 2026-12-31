"""A failed worker-show during a collection is a missing observation; a clear wrong answer still ends it at once."""
from __future__ import annotations

import dataclasses
import json
import subprocess
import unittest
from unittest.mock import patch

from tests import _helpers_remote_dispatch as test_remote_dispatch
from tests._helpers_remote_dispatch import codex_remote_lanes, git_stdio_tuple
from tests._helpers_remote_dispatch import remote_submit_event, submit_ok
from workro import accept, exec_local, orca_remote, remote_dispatch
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
    "exit_1_with_state": (Result(1, SUCCEEDED.stdout, ""), "collect_orca_poll_exit_1", 1),
    "empty": (Result(0, "", ""), "collect_empty_orca_output", 0),
    "no_json": (Result(0, "synthetic banner", ""), "collect_invalid_orca_json", 0),
    "no_result": (answer({"ok": True}), "collect_invalid_worker_show_json", 0),
    "empty_result": (answer({"ok": True, "result": {}}), "collect_dispatch_id_mismatch", 0),
    "invalid_id": (state("succeeded", "invalid"), "collect_invalid_dispatch_id", 0),
    "no_state": (answer({"ok": True, "result": {"dispatchId": DID}}), "collect_missing_worker_state", 0),
    "unknown_state_error": (error("runtime_error", "Unknown dispatch state"), "collect_orca_poll_exit_1", 1),
    "cache_missing": (error("not_found", "Status cache file not found"), "collect_orca_poll_exit_1", 1),
    "generic_not_found": (error("not_found"), "collect_orca_poll_exit_1", 1),
    "other_error": (error("runtime_unavailable", rc=0), "collect_orca_worker_show_error:runtime_unavailable", 0),
}
CLEAR_WRONG = {
    "other_dispatch": (state("succeeded", "ctx_other1"), "collect_dispatch_id_mismatch", 0),
    "other_dispatch_exit_1": (Result(1, state("succeeded", "ctx_other1").stdout, ""), "collect_orca_poll_exit_1", 1),
    "no_dispatch": (error("dispatch_not_found", rc=0), "collect_orca_worker_show_error:dispatch_not_found", 0),
    "no_dispatch_exit_1": (error("not_found", f"Unknown dispatch: {DID}"), "collect_orca_poll_exit_1", 1),
    "no_dispatch_message": (error("runtime_error", f"Dispatch not found: {DID}"), "collect_orca_poll_exit_1", 1),
    "no_dispatch_named": (error("runtime_error", f"dispatch {DID} does not exist"), "collect_orca_poll_exit_1", 1),
}


class RemotePollMissingTests(unittest.TestCase):
    def setUp(self):
        self.fx = test_remote_dispatch.RemoteAOrcaDispatchBase()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.addCleanup(self.fx.tearDown)
        self.pushed = self.fx._push_branch_commit(f"workro/{TASK}")
        self.count = 0

    def collect(self, reply, *, timeout=300.0, prepare=None):
        """Collect with `reply(now, n)` as the n-th worker-show; only the fake clock moves."""
        self.count += 1
        ledger = Ledger(str(self.fx.root / f"state-poll-{self.count}"))
        if prepare is None:
            sub = submit_ok(self.fx._make_record(node_id=NODE, task_id=TASK), ledger, self.fx.config_dir, DID)
        else:
            sub = prepare(ledger)
        self.assertEqual(sub.status, "submitted", sub)
        before = len(ledger.read_events())
        self.now, self.verbs, self.sleeps = 0.0, [], []

        def runner(argv, **kwargs):
            self.verbs.append(argv[2])
            if argv[2] == "worker-release":
                return Result(0, "", "")
            self.assertEqual(argv[2], "worker-show")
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

    def assert_missing_window_end(self, result, rows, reason):
        """After 120 seconds of missing worker-show observations the attempt stays open for another collect."""
        self.assertEqual((result.outcome, result.reason, result.exit_code, result.commit), ("failed", reason, 24, None))
        self.assertEqual([(row["type"], row["state"], row["status"], row["reason"], row["exit_code"]) for row in rows],
                         [("receipt", "retryable_failed", "backpressure", reason, 24)])
        self.assertEqual(set(self.verbs), {"worker-show"})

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
                self.assert_missing_window_end(result, rows, reason)
                # The first failure is seen when its call ends; a timed-out call costs poll_s more each time.
                cost = CALL_S if kind == "timeout" else 0.0
                self.assertEqual(self.now, cost + 120.0)
                self.assertEqual(len(self.verbs), 7 if kind == "timeout" else 24)

    def test_b_the_reason_is_that_of_the_last_failure(self):
        for last in ("exit_1", "empty"):
            with self.subTest(last=last):
                other = "empty" if last == "exit_1" else "exit_1"
                result, rows = self.collect(lambda now, n: RUNNING if n == 1 else MISSING[last if now >= 120 else other][0])
                self.assert_missing_window_end(result, rows, MISSING[last][1])

    def test_b_poll_interval_cannot_extend_the_missing_window(self):
        step, reason, rc = MISSING["exit_1"]
        for interval, timeout, calls in ((7, 122, 18), (180, 300, 1)):
            with self.subTest(interval=interval):
                self.fx._write_orca_local_exec(orca_overrides={"poll_interval_s": interval})
                result, rows = self.collect(lambda now, n: step if now < 120 else SUCCEEDED, timeout=timeout)
                self.assert_missing_window_end(result, rows, reason)
                self.assertEqual((self.now, len(self.verbs)), (120, calls))

    def test_b_poll_in_flight_at_expiry(self):
        self.fx._write_orca_local_exec(orca_overrides={"poll_interval_s": 119})
        failure, reason, rc = MISSING["exit_1"]
        result, rows = self.script(failure, MISSING["timeout"][0])
        self.assert_missing_window_end(result, rows, MISSING["timeout"][1])
        self.assertEqual(self.now, 120)  # The second call had only one second left.

        def late_success(now, n):
            if n == 1:
                return failure
            self.now += 2
            return SUCCEEDED

        result, rows = self.collect(late_success)
        self.assert_missing_window_end(result, rows, reason)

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

    def test_review_recovers_then_collects_a_stopped_workers_verdict(self):
        # A stopped review can still have a verdict on its branch.
        branch = f"workro/{TASK}"
        work = self.fx.root / f"push-work-{branch.replace('/', '_')}"
        digest, _, err = accept.compute_diff_sha256(work, self.fx.base_sha, self.pushed)
        self.assertIsNone(err)
        doc = dict(repo=self.fx.REPO, base=self.fx.base_sha, tip=self.pushed, diff_sha256=digest, verdict="approve")
        self.fx.git(work, "checkout", "--detach", self.pushed)
        (work / orca_remote.REVIEW_VERDICT_FILE).write_text(json.dumps(doc), encoding="utf-8")
        self.fx.git(work, "add", orca_remote.REVIEW_VERDICT_FILE)
        self.fx.git(work, "commit", "-m", "Review verdict")
        verdict = self.fx.git(work, "rev-parse", "HEAD")

        def prepare(ledger):
            node = f"review-{self.count}"
            writer = remote_submit_event(node=NODE, graph=TASK, feature=TASK, branch=branch, sample_ref="ctx_writer",
                                         timestamp=1700000000, repo=self.fx.REPO, sha=self.fx.base_sha)
            ledger.append_many([writer, dict(writer, type="receipt", state="completed", status="completed",
                                             exit_code=0, commit=self.pushed),
                                dict(type="graph_accepted", node=node, writer_node_id=NODE)])
            record = self.fx._make_record(agent="grok", model="grok-4", family="xai", node_id=node, task_id=TASK)
            sub = submit_ok(dataclasses.replace(record, node_type="review", owned_files=()),
                            ledger, self.fx.config_dir, DID)
            self.assertEqual(sub.status, "submitted", sub)
            self.fx.git(work, "push", "origin", f"HEAD:refs/heads/{sub.branch}")
            return sub

        stopped = state("stopped")
        clean, clean_rows = self.script(stopped, prepare=prepare)
        self.assertEqual((clean.outcome, clean.commit), ("pushed", verdict), clean)
        recovered, rows = self.script(MISSING["empty_result"][0], RUNNING, stopped, prepare=prepare)
        self.assertEqual((recovered.outcome, recovered.commit), ("pushed", verdict), recovered)
        self.assertEqual(rows, clean_rows)
        self.assertEqual(self.verbs, ["worker-show"] * 3 + ["worker-release"])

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

    def test_e_clear_wrong_after_some_missing_observations_still_final(self):
        failure = MISSING["exit_1"][0]
        wrong, reason, rc = CLEAR_WRONG["other_dispatch"]
        result, rows = self.script(failure, failure, wrong)
        self.assert_unknown(result, rows, "failed", reason, rc)
        self.assertEqual(self.verbs, ["worker-show"] * 3)

    def test_f_second_collect_after_missing_window_takes_pushed_branch(self):
        ledger = Ledger(str(self.fx.root / "state-poll-retry-collect"))
        sub = submit_ok(self.fx._make_record(node_id=NODE, task_id=TASK), ledger, self.fx.config_dir, DID)
        before = len(ledger.read_events())
        step = MISSING["exit_1"][0]
        now, verbs, sleeps = 0.0, [], []

        def exhaust_runner(argv, **kwargs):
            verbs.append(argv[2])
            self.assertEqual(argv[2], "worker-show")
            return step

        def sleep(seconds):
            sleeps.append(seconds)
            nonlocal now
            now += seconds

        first = remote_dispatch.collect_remote(
            sub, ledger=ledger, placement="remote-a", config_dir=self.fx.config_dir, runner=exhaust_runner,
            now=1700000010.0, sleep=sleep, monotonic=lambda: now)
        reason = MISSING["exit_1"][1]
        first_rows = [{k: row.get(k) for k in ("type", "state", "status", "reason", "exit_code")} for row in ledger.read_events()[before:]]
        self.assertEqual((first.outcome, first.reason, first.exit_code), ("failed", reason, 24))
        self.assertEqual(first_rows, [{"type": "receipt", "state": "retryable_failed", "status": "backpressure", "reason": reason, "exit_code": 24}])

        verbs.clear()
        sleeps.clear()
        now = 0.0
        poll_n = 0

        def recover_runner(argv, **kwargs):
            nonlocal poll_n
            verbs.append(argv[2])
            if argv[2] == "worker-release":
                return Result(0, "", "")
            poll_n += 1
            return RUNNING if poll_n == 1 else SUCCEEDED

        second = remote_dispatch.collect_remote(
            sub, ledger=ledger, placement="remote-a", config_dir=self.fx.config_dir, runner=recover_runner,
            now=1700000020.0, sleep=sleep, monotonic=lambda: now)
        self.assert_collected(second)
        self.assertEqual(verbs, ["worker-show", "worker-show", "worker-release"])

    def test_g_cli_collect_reports_retryable_after_missing_window(self):
        fx = self.fx
        fx._write_orca_local_exec(lanes=codex_remote_lanes())
        node, did = "n-cli-miss", "ctx_climiss1"
        fx.intake_plan_claim(item_ref=node, owned_files=["src/app.py"])
        self.assertEqual(fx.route_node(node)[0], 0)

        def orch_runner(argv, **kwargs):
            if argv and argv[0] == "git":
                return git_stdio_tuple(argv, **kwargs)
            if "worker-start" in argv:
                return Result(0, json.dumps({"ok": True, "result": {"dispatchId": did}}), "")
            if "worker-show" in argv:
                return Result(0, "", "")
            if "worker-release" in argv:
                return Result(0, "", "")
            raise AssertionError(f"unexpected argv: {argv}")

        self.assertEqual(fx.invoke("dispatch", node, "--spec-file", str(fx.spec_file), runner=orch_runner)[0], 0)
        with patch.object(remote_dispatch, "MAX_MISSING_POLL_S", 0.0):
            code, rows, _ = fx.invoke("collect", node, runner=orch_runner)
        self.assertEqual((code, rows[0]["exit_code"], rows[0]["reason"]), (1, 24, "collect_empty_orca_output"))
        self.assertTrue(rows[0]["retryable"])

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
