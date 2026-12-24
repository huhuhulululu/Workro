"""The driver repeats a retryable collect with one held seat, one dispatch and one deadline."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from workro import accept, slot_hold
from workro.ledger import Ledger

LATE = "cursor_cloud_collect_timeout"
RETRY = {"status": "failed", "retryable": True, "reason": LATE}
DONE = {"status": "completed", "retryable": False}


class CollectRetryableTests(unittest.TestCase):
    def setUp(self):
        self.reset()

    def reset(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "config"
        self.config.mkdir()
        self.history = Ledger(str(self.root / "state"))
        self.now, self.sleeps, self.verbs, self.timeouts, self.settled = 1000.0, [], [], [], []

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def fail(self, message, *args):
        raise RuntimeError(" | ".join(str(part) for part in (message, *args)))

    def submit(self, node, kind, placement):
        self.history.append({"type": "submit", "node": node, "node_type": kind, "attempt": 1, "fence": 1, "status": "submitted",
                             "sample_ref": "agent-1", "lane": "lane-1", "placement": placement, "branch": f"workro/{node}", "timestamp": self.now})

    def drive(self, *answers, kind="implement", placement="cursor_cloud", submitted=True, cost=0.0, timeout=60.0, run_deadline=None, review_left=None):
        """Drive one node; the last answer repeats. Each collect takes `cost` seconds of the fake clock."""
        node, script = f"{kind}-node", list(answers)
        ids = {"node": node, "attempt": 1, "fence": 1, "timestamp": self.now}
        self.history.append_many([
            {"type": "handover", "node": node, "repo": "product", "timestamp": self.now},
            {"type": "graph_accepted", "node": node, "timestamp": self.now},
            dict(ids, type="claim"), dict(ids, type="route", lane="lane-1", placement=placement),
        ])
        if submitted:
            self.submit(node, kind, placement)

        def sh(cmd, env, timeout=None, **_kwargs):
            self.verbs.append(cmd[3])
            self.timeouts.append(timeout)
            self.assertEqual(self.settled, [])
            self.now += cost if timeout is None else min(cost, timeout)
            if timeout is not None and cost > timeout:
                return subprocess.CompletedProcess(cmd, 127, "", "timed out")
            row = script.pop(0) if len(script) > 1 else script[0]
            return subprocess.CompletedProcess(cmd, 0 if row.get("status") == "completed" else 1, json.dumps(row), "")

        def run_json(cmd, *_args, **_kwargs):
            self.verbs.append(cmd[3])
            self.assertEqual(cmd[3], "dispatch")
            self.submit(node, kind, placement)
            return {"status": "submitted", "dispatch_id": "agent-1"}

        owner = slot_hold._DriverSlots(self.history, str(self.config))
        settle = owner.settle
        owner.settle = lambda *args, **kw: (self.settled.append(args) if "collect" in self.verbs else None, settle(*args, **kw))
        options = SimpleNamespace(est_lines=None, retry_failed=False, timeout=timeout, poll_interval=5.0, implement_placement=None)
        base = ["workro", "--state-dir", self.history.state_dir]
        virtual = SimpleNamespace(sleep=self.sleep, time=lambda: self.now, monotonic=lambda: self.now)
        with patch.object(slot_hold, "_DriverSlots", return_value=owner), patch.object(slot_hold, "time", virtual):
            drive = slot_hold.node_driver(
                options, self.history, str(self.config), {}, base, base, ["workro-run", "--resume"], self.root, "orca",
                "implement-node", [None], {}, self.root / "review.json", 60, SimpleNamespace(hook=None), None, False,
                batch_route_lock=None, review_time_left=lambda: review_left, fmt_cmd=lambda cmd, cfg: " ".join(cmd), fail=self.fail,
                run_json=run_json, sh=sh, run_ok=self.fail, collect_local=self.fail, pinned_env=dict,
                publish_review=lambda: None, writer_revision=lambda: ("a" * 40, None), clock=lambda: self.now)
            return drive(node, {"item_ref": node, "kind": kind, "repo": "product"}, lambda *_: "task\n", _run_deadline=run_deadline)

    def stops(self, *answers, **kw):
        with self.assertRaises(RuntimeError) as caught:
            self.drive(*answers, **kw)
        self.assertIn("workro-run --resume", str(caught.exception))
        return str(caught.exception)

    def test_retryable_twice_then_completed_with_one_dispatch(self):
        self.assertEqual(self.drive(RETRY, RETRY, DONE, submitted=False), "cursor_cloud")
        self.assertEqual((self.verbs, self.sleeps), (["dispatch", "collect", "collect", "collect"], [5.0, 5.0]))
        self.assertEqual(sum(ev["type"] in ("claim", "route", "submit") for ev in self.history.read_events()), 3)

    def test_review_is_collected_again_unless_its_reason_has_a_branch(self):
        again = dict(RETRY, exit_code=24, reason="collect_review_fetch_failed")
        self.assertEqual(self.drive(again, DONE, kind="review", placement="agy_cloud"), "agy_cloud")
        self.assertEqual((self.verbs, self.sleeps), (["collect"] * 2, [5.0]))
        self.reset()
        with self.assertRaises(accept.MalformedVerdict):
            self.drive(dict(RETRY, reason="missing_verdict_file"), DONE, kind="review", placement="agy_cloud")
        self.assertEqual((self.verbs, self.sleeps), (["collect"], []))

    def test_answers_that_end_the_run_at_once(self):
        for row in (
            {"status": "needs_human", "retryable": True, "exit_code": 20, "reason": "needs_human"},
            {"status": "failed", "reason": LATE}, dict(RETRY, retryable=False), dict(RETRY, retryable="true"), dict(RETRY, retryable=1),
        ):
            with self.subTest(row=row):
                self.reset()
                with patch("workro.remote_dispatch.latest_ask_lines", return_value=["Which name?"]):
                    message = self.stops(row, DONE)
                self.assertIn(row["reason"], message)
                self.assertEqual("Which name?" in message, row["status"] == "needs_human")
                self.assertEqual((self.verbs, self.sleeps), (["collect"], []))

    def test_one_deadline_for_all_tries(self):
        for kw, collects, sleeps in (
            (dict(run_deadline=1012.0), 3, [5.0, 5.0, 2.0]), (dict(timeout=12.0), 3, [5.0, 5.0, 2.0]),
            (dict(timeout=12.0, cost=4.0), 2, [5.0]),  # The second try ends with the limit, at 1012.
            (dict(timeout=12.0, cost=20.0), 1, []),
        ):
            with self.subTest(**kw):
                self.reset()
                self.assertIn(LATE, self.stops(RETRY, **kw))
                self.assertEqual((self.verbs, self.sleeps), (["collect"] * collects, sleeps))
                self.assertEqual(self.now, 1020.0 if kw.get("cost") == 20.0 else 1012.0)
                # The first try is not cut, as before; each repeat gets only the time that is left.
                self.assertEqual(self.timeouts[:2], [None, 7.0 if "cost" not in kw else 3.0][:collects])

    def test_the_limit_of_the_review_leg_stays_in_force(self):
        (self.config / "limits.json").write_text(json.dumps({"review_leg_deadline_s": {"value": {"claude_cloud": 8}, "source": "fixture"}}))
        row = dict(RETRY, reason="collect_review_fetch_failed")
        with patch("workro.accept_policy.time", SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now)):
            self.assertIn(row["reason"], self.stops(row, kind="review", placement="claude_cloud"))
        self.assertEqual((self.verbs, self.sleeps), (["collect"] * 2, [5.0, 3.0]))

    def test_a_worker_that_still_runs_at_the_leg_limit_is_rerouted(self):
        legs = []

        def wait(leg, *_args, **_kwargs):
            legs.append(leg.retry_deadline)
            if len(legs) == 2:
                raise InterruptedError("stopped and rerouted")
            return False

        with patch.object(accept, "review_leg_remaining_s", return_value=8.0), patch("workro.accept_policy.review_leg_remaining_s", return_value=8.0), \
                patch.object(accept.ReviewLegCollection, "wait_remote", wait), self.assertRaises(InterruptedError):
            self.drive(dict(RETRY, reason="waiting_on_human"), kind="review", placement="agy_cloud")
        self.assertEqual((legs, self.sleeps), ([1060.0, 1060.0], [5.0, 3.0]))


if __name__ == "__main__":
    unittest.main()
