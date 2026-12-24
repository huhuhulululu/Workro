"""Driver retries cloud collect when the CLI answers retryable, within one held seat and one dispatch."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from workro import slot_hold
from workro.ledger import Ledger


class CollectRetryableDriverTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = self._td.name
        self.cfg = f"{self.root}/cfg"
        self.state = f"{self.root}/state"
        os.makedirs(self.cfg, exist_ok=True)
        self.history = Ledger(self.state)
        self.node = "impl-retry"
        self.collect_calls: list[dict] = []
        self.dispatch_calls = 0
        self.now = 1000.0
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def clock(self) -> float:
        return self.now

    def fail(self, message, *args):
        raise RuntimeError(message)

    def run_json(self, cmd, env, cfg_dir, step, st_cmd, **kwargs):
        del env, cfg_dir, step, st_cmd, kwargs
        if cmd[3] == "dispatch":
            self.dispatch_calls += 1
            return {"status": "submitted", "dispatch_id": "term-1"}
        self.fail(f"unexpected run_json {cmd}")

    def sh(self, cmd, env, **kwargs):
        del env, kwargs
        if cmd[3] != "collect":
            return __import__("subprocess").CompletedProcess(cmd, 0, "{}", "")
        return self._collect_proc(cmd)

    def _collect_proc(self, cmd):
        raise NotImplementedError

    def _seed_submitted(self):
        self.history.append_many([
            {"type": "handover", "node": self.node, "repo": "product", "timestamp": self.now},
            {"type": "graph_accepted", "node": self.node, "timestamp": self.now},
            {"type": "claim", "node": self.node, "attempt": 1, "fence": 1, "timestamp": self.now},
            {"type": "route", "node": self.node, "attempt": 1, "fence": 1, "lane": "cursor", "placement": "cursor_cloud", "timestamp": self.now},
            {"type": "submit", "node": self.node, "attempt": 1, "fence": 1, "status": "submitted", "sample_ref": "term-1",
             "placement": "cursor_cloud", "branch": f"workro/{self.node}", "timestamp": self.now},
        ])

    def drive(self, *, timeout: float = 60.0, poll: float = 5.0, run_deadline: float | None = None):
        handover = {"item_ref": self.node, "kind": "implement", "repo": "product", "data_level": "normal"}
        options = SimpleNamespace(est_lines=None, retry_failed=False, timeout=timeout, poll_interval=poll, implement_placement=None)
        base = ["workro", "--state-dir", self.state]
        drive = slot_hold.node_driver(
            options, self.history, self.cfg, {}, base, base, base, __import__("pathlib").Path(self.root), "orca",
            "fixture-implement", [None], {}, f"{self.root}/review.json", 60, SimpleNamespace(), None, False,
            batch_route_lock=None, review_time_left=lambda: None, fmt_cmd=lambda cmd, cfg: " ".join(cmd), fail=self.fail,
            run_json=self.run_json, sh=self.sh, run_ok=lambda *a, **k: None, collect_local=self.fail,
            pinned_env=lambda: {}, publish_review=self.fail, writer_revision=lambda: ("abc" * 13 + "a", None), clock=self.clock,
        )
        return drive(self.node, handover, lambda a, p: "task\n", _run_deadline=run_deadline)


class RetryTwiceThenDone(CollectRetryableDriverTests):
    answers = [
        {"status": "failed", "outcome": "timeout", "retryable": True, "reason": "cursor_cloud_collect_timeout"},
        {"status": "failed", "outcome": "timeout", "retryable": True, "reason": "cursor_cloud_collect_timeout"},
        {"status": "completed", "outcome": "pushed", "collected": True, "retryable": False},
    ]
    idx = 0

    def _collect_proc(self, cmd):
        row = self.answers[self.idx]
        self.idx += 1
        self.collect_calls.append(row)
        body = json.dumps(row)
        return __import__("subprocess").CompletedProcess(cmd, 0 if row.get("status") == "completed" else 1, body, "")

    def test_retryable_twice_then_completed_one_dispatch(self):
        self._seed_submitted()
        with patch.object(slot_hold.time, "sleep", self.sleep):
            placement = self.drive()
        self.assertEqual(placement, "cursor_cloud")
        self.assertEqual(self.dispatch_calls, 0)
        self.assertEqual(len(self.collect_calls), 3)
        self.assertEqual(self.sleeps, [5.0, 5.0])


class NeedsHumanWithRetryable(CollectRetryableDriverTests):
    def _collect_proc(self, cmd):
        row = {"status": "needs_human", "outcome": "needs_human", "retryable": True, "exit_code": 20, "reason": "needs_human"}
        self.collect_calls.append(row)
        return __import__("subprocess").CompletedProcess(cmd, 1, json.dumps(row), "")

    def test_needs_human_ends_even_when_retryable(self):
        self._seed_submitted()
        with patch.object(slot_hold.time, "sleep", self.sleep), self.assertRaises(RuntimeError) as ctx:
            self.drive()
        self.assertIn("needs_human", str(ctx.exception))
        self.assertEqual(len(self.collect_calls), 1)
        self.assertEqual(self.sleeps, [])


class MissingRetryableField(CollectRetryableDriverTests):
    def _collect_proc(self, cmd):
        row = {"status": "failed", "outcome": "timeout", "reason": "cursor_cloud_collect_timeout"}
        self.collect_calls.append(row)
        return __import__("subprocess").CompletedProcess(cmd, 1, json.dumps(row), "")

    def test_without_retryable_field_does_not_loop(self):
        self._seed_submitted()
        with patch.object(slot_hold.time, "sleep", self.sleep), self.assertRaises(RuntimeError):
            self.drive()
        self.assertEqual(len(self.collect_calls), 1)


class CollectDeadline(CollectRetryableDriverTests):
    answers = [{"status": "failed", "outcome": "timeout", "retryable": True, "reason": "cursor_cloud_collect_timeout"}]

    def _collect_proc(self, cmd):
        row = self.answers[0]
        self.collect_calls.append(row)
        return __import__("subprocess").CompletedProcess(cmd, 1, json.dumps(row), "")

    def test_deadline_stops_retries(self):
        self._seed_submitted()
        self.now = 0.0
        deadline = 12.0
        with patch.object(slot_hold.time, "sleep", self.sleep), self.assertRaises(RuntimeError) as ctx:
            self.drive(timeout=60.0, poll=5.0, run_deadline=deadline)
        self.assertIn("cursor_cloud_collect_timeout", str(ctx.exception))
        self.assertEqual(len(self.collect_calls), 3)
        self.assertEqual(self.sleeps, [5.0, 5.0, 2.0])


class RetryableFalse(CollectRetryableDriverTests):
    def _collect_proc(self, cmd):
        row = {"status": "failed", "outcome": "failed", "retryable": False, "reason": "cursor_stale_head"}
        self.collect_calls.append(row)
        return __import__("subprocess").CompletedProcess(cmd, 1, json.dumps(row), "")

    def test_retryable_false_stops_at_once(self):
        self._seed_submitted()
        with patch.object(slot_hold.time, "sleep", self.sleep), self.assertRaises(RuntimeError):
            self.drive()
        self.assertEqual(len(self.collect_calls), 1)


class ReviewFetchRetryable(CollectRetryableDriverTests):
    answers = [
        {"status": "failed", "outcome": "failed", "retryable": True, "reason": "collect_review_fetch_failed"},
        {"status": "failed", "outcome": "failed", "retryable": True, "reason": "collect_review_fetch_failed"},
        {"status": "completed", "outcome": "pushed", "collected": True, "retryable": False},
    ]
    idx = 0

    def setUp(self):
        super().setUp()
        self.node = "rev-retry"

    def _seed_submitted(self):
        self.history.append_many([
            {"type": "handover", "node": self.node, "repo": "product", "timestamp": self.now},
            {"type": "graph_accepted", "node": self.node, "writer_node_id": "fixture-implement", "timestamp": self.now},
            {"type": "claim", "node": self.node, "attempt": 1, "fence": 1, "timestamp": self.now},
            {"type": "route", "node": self.node, "attempt": 1, "fence": 1, "lane": "remote-a", "placement": "remote-a", "timestamp": self.now},
            {"type": "submit", "node": self.node, "attempt": 1, "fence": 1, "status": "submitted", "sample_ref": "ctx-1",
             "placement": "remote-a", "branch": "workro/review-branch", "repo": "org/product",
             "sha": "a" * 40, "commit": "b" * 40, "timestamp": self.now},
        ])

    def _collect_proc(self, cmd):
        row = self.answers[self.idx]
        self.idx += 1
        self.collect_calls.append(row)
        body = json.dumps(row)
        return __import__("subprocess").CompletedProcess(cmd, 0 if row.get("status") == "completed" else 1, body, "")

    def drive(self, **kwargs):
        handover = {"item_ref": self.node, "kind": "review", "repo": "product", "data_level": "normal", "review_role": "primary"}
        options = SimpleNamespace(est_lines=None, retry_failed=False, timeout=kwargs.get("timeout", 60.0),
                                   poll_interval=kwargs.get("poll", 5.0), implement_placement=None)
        base = ["workro", "--state-dir", self.state]
        drive_fn = slot_hold.node_driver(
            options, self.history, self.cfg, {}, base, base, base, __import__("pathlib").Path(self.root), "orca",
            "fixture-implement", [None], {}, f"{self.root}/review.json", 60, SimpleNamespace(), None, False,
            batch_route_lock=None, review_time_left=lambda: None, fmt_cmd=lambda cmd, cfg: " ".join(cmd), fail=self.fail,
            run_json=self.run_json, sh=self.sh, run_ok=lambda *a, **k: None, collect_local=self.fail,
            pinned_env=lambda: {}, publish_review=self.fail, writer_revision=lambda: ("abc" * 13 + "a", None), clock=self.clock,
        )
        return drive_fn(self.node, handover, lambda a, p: "review task\n", _run_deadline=kwargs.get("run_deadline"))

    def test_review_fetch_failed_retryable_then_completed(self):
        self._seed_submitted()
        with patch.object(slot_hold.time, "sleep", self.sleep):
            placement = self.drive()
        self.assertEqual(placement, "remote-a")
        self.assertEqual(self.dispatch_calls, 0)
        self.assertEqual(len(self.collect_calls), 3)


if __name__ == "__main__":
    unittest.main()