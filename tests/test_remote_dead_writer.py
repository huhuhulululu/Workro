"""A dead writer on the paired host is seen after two polls in a row; its branch decides the result."""
from __future__ import annotations

import dataclasses
import json
import subprocess
import unittest

from tests import test_remote_dispatch
from tests._helpers_remote_dispatch import remote_submit_event, submit_ok
from workro import dispatch, exec_local, remote_dispatch
from workro.ledger import Ledger

DID, NODE, TASK = "ctx_dead01", "n-dead", "t-dead"
POLL_S = 5.0  # poll_interval_s of the fixture configuration.
STATES = ("errored", "dead", "stopped", "exited")
Result = exec_local.CommandResult


def state(name, waiting=False):
    return Result(0, json.dumps({"ok": True, "result": {"dispatchId": DID, "state": name, "waitingOnHuman": waiting}}), "")


RUNNING, SUCCEEDED, MISSING = state("running"), state("succeeded"), Result(1, "", "synthetic failure")


class RemoteDeadWriterTests(unittest.TestCase):
    def setUp(self):
        self.fx = test_remote_dispatch.RemoteAOrcaDispatchTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.addCleanup(self.fx.tearDown)
        self.count = 0

    def push(self):
        return self.fx._push_branch_commit(f"workro/{TASK}")

    def submit_writer(self, ledger):
        return submit_ok(self.fx._make_record(node_id=NODE, task_id=TASK), ledger, self.fx.config_dir, DID)

    def collect(self, *steps, submit=None, git=None, before_collect=None):
        """Collect with one worker-show answer per step; the last one repeats. Only the fake clock moves."""
        self.count += 1
        self.ledger = ledger = Ledger(str(self.fx.root / f"state-dead-{self.count}"))
        sub = (submit or self.submit_writer)(ledger)
        self.assertEqual(sub.status, "submitted", sub)
        if before_collect:
            before_collect()
        before = len(ledger.read_events())
        self.now, self.verbs, self.reads = 0.0, [], 0

        def runner(argv, **kwargs):
            self.verbs.append(argv[2])
            if argv[2] == "worker-release":
                return Result(0, "", "")
            self.assertEqual(argv[2], "worker-show")  # No stop and no new dispatch.
            return steps[min(len(self.verbs), len(steps)) - 1]

        def git_runner(argv, **kwargs):
            self.reads += "ls-remote" in argv
            if git is None:
                return exec_local.default_runner(argv, **kwargs)
            return git(argv, **kwargs) if callable(git) else git

        def sleep(seconds):
            self.assertGreater(seconds, 0)
            self.now += seconds

        result = remote_dispatch.collect_remote(
            sub, ledger=ledger, placement="remote-a", config_dir=self.fx.config_dir, runner=runner, git_runner=git_runner,
            now=1700000010.0, timeout_s=300.0, sleep=sleep, monotonic=lambda: self.now)
        keys = ("type", "state", "status", "reason", "exit_code", "commit", "sample_ref", "branch", "attempt", "fence")
        return result, [{key: row.get(key) for key in keys} for row in ledger.read_events()[before:]]

    def assert_failed(self, result, reason):
        self.assertEqual((result.outcome, result.reason, result.exit_code, result.commit), ("failed", reason, 1, None))

    def test_a_dead_twice_without_a_branch_fails_with_the_rows_of_a_failed_worker(self):
        _, failed_rows = self.collect(state("failed"))
        for name in STATES:
            for waiting in (False, "unknown"):
                with self.subTest(state=name, waiting=waiting):
                    reason = f"orca_worker_{name}"
                    result, rows = self.collect(state(name, waiting))
                    self.assert_failed(result, reason)
                    self.assertEqual(self.now, POLL_S)
                    self.assertEqual(self.verbs, ["worker-show"] * 2 + ["worker-release"])
                    self.assertEqual(rows, [dict(row, reason=reason) if row["reason"] == "orca_worker_failed" else row
                                            for row in failed_rows])

    def test_a_different_dead_state_does_not_complete_the_consecutive_observation(self):
        pushed = self.push()
        result, _ = self.collect(state("stopped"), state("exited"), RUNNING, SUCCEEDED)
        self.assertEqual((result.outcome, result.commit), ("pushed", pushed), result)
        self.assertEqual(self.verbs, ["worker-show"] * 4 + ["worker-release"])

    def test_b_dead_twice_with_a_commit_is_collected(self):
        pushed = self.push()
        _, clean_rows = self.collect(SUCCEEDED)
        for name in STATES:
            with self.subTest(state=name):
                result, rows = self.collect(state(name))
                self.assertEqual((result.outcome, result.commit), ("pushed", pushed), result)
                self.assertEqual(rows, clean_rows)
                self.assertEqual((self.now, self.verbs), (POLL_S, ["worker-show"] * 2 + ["worker-release"]))
                self.assertEqual(self.reads, 1)  # The confirmed branch SHA is carried into collection.

    def test_b_the_confirmed_branch_sha_is_not_reread_after_the_branch_moves(self):
        pushed = self.push()
        advanced_work = self.fx.root / "advance-work"
        subprocess.run(["git", "clone", "-q", str(self.fx.bare_remote), str(advanced_work)], check=True)
        subprocess.run(["git", "-C", str(advanced_work), "checkout", "-q", f"workro/{TASK}"], check=True)
        (advanced_work / "src" / "app.py").write_text("print('advanced')\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(advanced_work), "add", "src/app.py"], check=True)
        subprocess.run(["git", "-C", str(advanced_work), "-c", "user.name=fixture", "-c", "user.email=fixture.invalid", "commit", "-q", "-m", "advance branch"], check=True)
        advanced = subprocess.check_output(["git", "-C", str(advanced_work), "rev-parse", "HEAD"], text=True).strip()
        original_git_runner = exec_local.default_runner
        moved = False

        def move_after_first_read(argv, **kwargs):
            nonlocal moved
            result = original_git_runner(argv, **kwargs)
            if not moved and "ls-remote" in argv and result.returncode == 0:
                moved = True
                subprocess.run(["git", "-C", str(advanced_work), "push", "-q", "origin", f"HEAD:refs/heads/workro/{TASK}"], check=True)
            return result

        result, _ = self.collect(state("dead"), git=move_after_first_read)
        self.assertNotEqual(pushed, advanced)
        self.assertEqual((result.outcome, result.commit), ("pushed", pushed), result)
        self.assertEqual(self.reads, 1)

    def test_c_dead_polls_that_are_not_in_a_row_do_not_count(self):
        pushed = self.push()
        for name in STATES:
            for between in (RUNNING, MISSING):
                with self.subTest(state=name, between=between.returncode):
                    result, _ = self.collect(state(name), between, state(name), RUNNING, SUCCEEDED)
                    self.assertEqual((result.outcome, result.commit), ("pushed", pushed), result)
                    self.assertEqual(self.verbs, ["worker-show"] * 5 + ["worker-release"])
                    self.assertEqual(self.reads, 1)  # Only the read of the succeeded worker.

    def test_c_one_dead_answer_then_running_then_succeeded_is_collected(self):
        pushed = self.push()
        result, _ = self.collect(state("dead"), RUNNING, SUCCEEDED)
        self.assertEqual((result.outcome, result.commit), ("pushed", pushed), result)
        self.assertEqual(self.verbs, ["worker-show"] * 3 + ["worker-release"])
        self.assertEqual(self.reads, 1)

    def test_d_an_unreadable_branch_keeps_its_reason(self):
        for git, reads in ((Result(128, "", "temporary"), remote_dispatch.MAX_MISSING_READS), (Result(0, "bad", ""), 1)):
            clean, clean_rows = self.collect(SUCCEEDED, git=git)
            self.assertIn(clean.reason, ("collect_ls_remote_failed", "collect_ls_remote_malformed"))
            for name in STATES:
                with self.subTest(state=name, reason=clean.reason):
                    result, rows = self.collect(state(name), git=git)
                    self.assertEqual((result, rows), (clean, clean_rows))
                    self.assertEqual(self.reads, reads)
                    self.assertEqual(self.verbs, ["worker-show"] * 2)  # Not released.

    def test_d_a_missing_push_url_keeps_its_reason(self):
        def drop_push_url():
            path = self.fx.config_dir / "local-exec.json"
            path.write_text(json.dumps(dict(json.loads(path.read_text(encoding="utf-8")), repo_push_urls={})), encoding="utf-8")

        results = []
        for step in (SUCCEEDED, state("dead")):
            self.fx._write_orca_local_exec()
            results.append(self.collect(step, before_collect=drop_push_url))
        self.assertEqual(results[0][0].reason, "collect_missing_push_url")
        self.assertEqual(results[1], results[0])

    def test_e_a_dead_review_counts_at_its_first_poll_and_can_fail_over(self):
        tip = self.push()

        def submit_review(ledger):
            writer = remote_submit_event(node=NODE, graph=TASK, feature=TASK, branch=f"workro/{TASK}", sample_ref="ctx_writer",
                                         timestamp=1700000000, repo=self.fx.REPO, sha=self.fx.base_sha)
            ledger.append_many([writer, dict(writer, type="receipt", state="completed", status="completed", exit_code=0, commit=tip),
                                dict(type="graph_accepted", node="review", writer_node_id=NODE)])
            record = self.fx._make_record(agent="grok", model="grok-4", family="xai", node_id="review", task_id=TASK)
            return submit_ok(dataclasses.replace(record, node_type="review", owned_files=()), ledger, self.fx.config_dir, DID)

        for name in STATES:
            with self.subTest(state=name):
                result, _ = self.collect(state(name), submit=submit_review)
                # The review failover knows an exited worker by the reason of a stopped one.
                self.assert_failed(result, "orca_worker_stopped" if name == "exited" else f"orca_worker_{name}")
                self.assertIn(result.reason, dispatch._REVIEW_DEAD_REASONS)
                self.assertEqual((self.now, self.verbs), (0.0, ["worker-show", "worker-release"]))


if __name__ == "__main__":
    unittest.main()
