"""The driver collects a node that is not local again while the answer says retryable, inside one fixed deadline."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from workro import accept, slot_hold
from workro.ledger import Ledger

WRITER = "fixture-implement"
DONE = {"status": "completed", "outcome": "pushed", "collected": True, "retryable": False}


def again(reason="collect_timeout", **fields):
    return {"status": "failed", "outcome": "timeout", "retryable": True, "reason": reason, **fields}


class Stopped(Exception):
    pass


class CollectRetryableTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(os.path.realpath(folder.name))
        self.count = 0

    def drive(self, *answers, kind="implement", timeout=60.0, poll=5.0, run_deadline=None, takes=(), limits=None, budget=None, rework=False,
              placement="remote-a", local_times=None):
        """Drive one fresh node. The last answer repeats; `takes` holds the seconds that each collect needs.

        With `local_times`, a dead review is recorded and the next route is local; the list gets the time of its collect."""
        self.count += 1
        cfg = self.root / f"cfg-{self.count}"
        cfg.mkdir()
        if limits:
            (cfg / "limits.json").write_text(json.dumps(limits))
        history = Ledger(str(self.root / f"state-{self.count}"))
        node = WRITER if kind == "implement" else "fixture-review"
        self.now, self.sleeps, self.commands, self.collects, self.settled = 1000.0, [], [], [], []
        task = SimpleNamespace(review_deadline=None)
        bound = {"node": node, "attempt": 2 if rework else 1, "fence": 1}

        def review_time_left():
            return accept.review_time_remaining(task.review_deadline) if rework else budget

        def sleep(seconds):
            self.sleeps.append(seconds)
            self.now += seconds

        def here():
            return "local" if local_times is not None and self.collects else placement

        def collect_local(_orca_cmd, _did, _report, _poll, seconds, *_args, **_kwargs):
            local_times.append(seconds)

        def run_json(cmd, *_args, **_kwargs):
            self.commands.append(cmd[3])
            if cmd[3] == "next":
                history.append(dict(bound, type="claim", timestamp=self.now))
                return dict(bound, claimable=True)
            if cmd[3] == "route":
                return {"decision": {"placement": here(), "lane": f"lane-{here()}"}}
            if cmd[3] == "dispatch":
                history.append(dict(bound, type="submit", state="submitted", status="submitted", placement=here(),
                                    sample_ref="ctx_1", branch=f"workro/{node}", timestamp=self.now))
                return {"status": "submitted", "dispatch_id": "ctx_1"}
            return {}

        def sh(cmd, env, timeout=None):
            self.assertEqual(cmd[3], "collect")
            index = len(self.collects)
            self.collects.append((self.now, timeout))
            needed = takes[index] if index < len(takes) else 0.0
            if timeout is not None and needed > timeout:
                self.now += timeout
                review_time_left()  # run_review_bounded checks the writer expiry after killing the command.
                return subprocess.CompletedProcess(cmd, 127, "", "timed out")
            self.now += needed
            row = answers[min(index, len(answers) - 1)]
            if rework and row.get("retryable") is True:
                history.append(dict(bound, type="receipt", state="retryable_failed", status="backpressure", reason=row["reason"]))
            if local_times is not None:
                history.append(dict(bound, type="receipt", state="failed", status="failed", placement=placement,
                                    sample_ref="ctx_1", reason=row["reason"], exit_code=1, timestamp=self.now))
                bound.update(attempt=2, fence=2)
            return subprocess.CompletedProcess(cmd, 0 if row["status"] == "completed" else 1, json.dumps(row), "")

        def fail(reason, next_cmd=None, rc=1):
            raise Stopped(f"{reason} | {next_cmd}")

        settle = slot_hold._DriverSlots.settle

        def noted_settle(owner, *args, **kwargs):
            if not kwargs.get("before_submit"):
                self.settled.append(len(self.collects))
            return settle(owner, *args, **kwargs)

        base = ["workro", "--state-dir", history.state_dir]
        options = SimpleNamespace(est_lines=None, retry_failed=False, timeout=timeout, poll_interval=poll, implement_placement=None)
        clock = SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now)
        with patch.object(slot_hold._DriverSlots, "settle", noted_settle), patch("workro.accept_policy.time", clock):
            drive = slot_hold.node_driver(
                options, history, str(cfg), {}, base, [*base, "status"], ["resume-command"], self.root, "orca",
                WRITER, [None], {}, self.root / "review.json", 60, task, None, False,
                batch_route_lock=None, review_time_left=review_time_left, fmt_cmd=lambda cmd, _cfg: " ".join(cmd), fail=fail,
                run_json=run_json, sh=sh, run_ok=self.fail, collect_local=self.fail if local_times is None else collect_local, pinned_env=dict,
                publish_review=lambda: None, writer_revision=lambda: ("a" * 40, "fix" if rework else ""), clock=clock.monotonic, sleep=sleep)
            handover = {"item_ref": node, "kind": kind, "repo": "org/product", "data_level": "normal"}
            return drive(node, handover, lambda attempt, placement: "Fixture task.\n", _run_deadline=run_deadline)

    def stopped(self, *answers, **kwargs):
        with self.assertRaises(Stopped) as caught:
            self.drive(*answers, **kwargs)
        return str(caught.exception)

    def starts(self):
        return [at - 1000.0 for at, _ in self.collects]

    def test_retryable_twice_then_completed_is_one_dispatch(self):
        for kind, reason in (("implement", "collect_timeout"), ("review", "collect_review_fetch_failed")):
            with self.subTest(kind=kind):
                self.assertEqual(self.drive(again(reason), again(reason), DONE, kind=kind), "remote-a")
                self.assertEqual([self.commands.count(name) for name in ("next", "route", "dispatch")], [1, 1, 1])
                self.assertEqual((self.starts(), self.sleeps), ([0.0, 5.0, 10.0], [5.0, 5.0]))
                self.assertEqual(self.settled, [3], "the seat is settled once after the last try")

    def test_one_deadline_covers_all_tries(self):
        for deadline in ({"timeout": 12.0}, {"run_deadline": 1012.0}):
            with self.subTest(deadline=deadline):
                message = self.stopped(again("first"), again("second"), again("last"), **deadline)
                self.assertIn("last", message)
                self.assertIn("resume-command", message)
                self.assertEqual((self.collects, self.sleeps), ([(1000.0, None), (1005.0, 7.0), (1010.0, 2.0)], [5.0, 5.0, 2.0]))

    def test_a_repeat_is_stopped_at_the_deadline_and_the_last_reason_stays(self):
        message = self.stopped(again("first"), DONE, timeout=6.0, takes=(0.0, 15.0))
        self.assertIn("first", message)
        self.assertIn("resume-command", message)
        self.assertEqual((self.collects, self.now), ([(1000.0, None), (1005.0, 1.0)], 1006.0))

    def test_rework_writer_expiry_during_a_repeat_keeps_the_last_answer(self):
        message = self.stopped(again("collect_ls_remote_failed"), DONE, timeout=6.0, takes=(0.0, 15.0), rework=True)
        self.assertIn("collect_ls_remote_failed", message)
        self.assertIn("resume-command", message)
        self.assertEqual(self.settled, [2])
        state = json.loads((self.root / "review.json").read_text())
        self.assertEqual(state["writer_expiry_attempt"], 2)
        self.assertIn("writer_expires", state)
        self.assertEqual(state["writer_expires"], 1000.0 + 3 * 6.0)  # submitted at 1000.0

    def test_the_first_try_is_not_cut_and_is_not_repeated_after_the_deadline(self):
        self.assertEqual(self.drive(DONE, timeout=6.0, takes=(15.0,)), "remote-a")
        self.assertIn("first", self.stopped(again("first"), DONE, timeout=6.0, takes=(15.0,)))
        self.assertEqual((self.collects, self.sleeps), ([(1000.0, None)], []))

    def test_review_repeats_stay_inside_the_leg_limit(self):
        limits = {"review_leg_deadline_s": {"value": {"remote-a": 9}, "source": "fixture"}}
        message = self.stopped(again("collect_review_fetch_failed"), kind="review", limits=limits)
        self.assertIn("collect_review_fetch_failed", message)
        self.assertEqual(self.starts(), [0.0, 5.0])
        self.assertLessEqual(self.now, 1009.0)
        # The limit is one of review legs only.
        self.assertEqual(self.drive(again(), again(), DONE, limits=limits), "remote-a")

    def test_the_pause_is_cut_to_the_review_budget(self):
        self.assertEqual(self.drive(again(), DONE, budget=2.0), "remote-a")
        self.assertEqual(self.sleeps, [2.0])

    def test_the_local_reviewer_after_a_dead_cloud_review_gets_its_own_time(self):
        for placement, reason, expected in (
            ("cursor_cloud", "review_unparseable", 60.0), ("cursor_cloud", "review_verdict_missing", 60.0),
            ("claude_cloud", "review_verdict_missing", 60.0), ("remote-a", "review_verdict_missing", 0.0),
        ):
            with self.subTest(placement=placement, reason=reason):
                times = []
                dead = {"status": "failed", "outcome": "failed", "reason": reason, "retryable": False}
                self.assertEqual(self.drive(dead, kind="review", takes=(5400.0,), placement=placement, local_times=times), "local")
                self.assertEqual((len(self.collects), times), (1, [expected]))

    def test_needs_human_ends_and_shows_the_question(self):
        asked = again("needs_human", status="needs_human", exit_code=20)
        with patch("workro.remote_dispatch.latest_ask_lines", return_value=["Which file?"]):
            self.assertIn("Which file?", self.stopped(asked, DONE))
        self.assertEqual(len(self.collects), 1)

    def test_question_answered_exactly_at_the_deadline_is_shown(self):
        asked = again("needs_human", status="needs_human", exit_code=20)
        with patch("workro.remote_dispatch.latest_ask_lines", return_value=["Which file?"]):
            message = self.stopped(again("collect_ls_remote_failed"), asked, DONE, timeout=6.0, takes=(0.0, 1.0))
        self.assertIn("Which file?", message)
        self.assertEqual((len(self.collects), self.now), (2, 1006.0))

    def test_only_a_true_boolean_repeats(self):
        plain = {"status": "failed", "outcome": "failed", "reason": "stale"}
        for row in (plain, *(dict(plain, retryable=value) for value in (False, None, 1, "true"))):
            with self.subTest(row=row):
                self.assertIn("stale", self.stopped(row, DONE))
                self.assertEqual((len(self.collects), self.sleeps), (1, []))

    def test_present_review_ends_come_before_retryable(self):
        from workro.accept_policy import MalformedVerdict

        with self.assertRaises(MalformedVerdict):
            self.drive(again("missing_verdict_file"), DONE, kind="review")
        self.assertEqual(len(self.collects), 1)


if __name__ == "__main__":
    unittest.main()
