"""Synthetic coverage for run-index off-machine counts and peak concurrency."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from workro import run_index
from workro.bench_report import render_bench_report
from workro.ledger import Ledger

_KEYS = ("off_machine_writers", "off_machine_reviewers", "peak_off_machine_concurrency", "peak_local_concurrency")


def _submit(node, ts, placement, attempt=1, fence=1, **extra):
    kind = "implement" if node.endswith("-impl") else "review"
    row = {"type": "submit", "node": node, "timestamp": ts, "attempt": attempt, "fence": fence,
           "node_type": kind, "lane": "lane-x", "status": "submitted", **extra}
    if placement is not None:
        row["placement"] = placement
    return row


def _done(node, ts, attempt=1, fence=1, **extra):
    row = {"type": "receipt", "node": node, "timestamp": ts, "attempt": attempt, "fence": fence,
           "status": "completed", "exit_code": 0}
    row.update(extra)
    return row


def _release(node, ts, status="released"):
    return {"type": "worker_release", "node": node, "timestamp": ts, "attempt": 1, "fence": 1, "status": status}


class RunIndexConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(dir=str(Path(tempfile.gettempdir()).resolve()))
        self.addCleanup(self._tmp.cleanup)
        root = self._tmp.name
        home, config = os.path.join(root, "home"), os.path.join(root, "config")
        os.makedirs(home)
        os.makedirs(config)
        env = patch.dict(os.environ, {"HOME": home, "WORKRO_CONFIG_DIR": config})
        env.start()
        self.addCleanup(env.stop)
        self.state = os.path.join(root, "state")
        os.makedirs(os.path.join(self.state, "runs", "r"))
        self.index_path = os.path.join(root, "index", "cross_run.sqlite3")

    def _summary(self, events):
        Ledger(self.state).append_many(events)
        run_index.update_index(self.index_path, [self.state])
        summaries = run_index.query_run_summaries(self.index_path)
        self.assertEqual(len(summaries), 1)
        return summaries[0]

    def _row(self, events):
        summary = self._summary(events)
        return tuple(summary[key] for key in _KEYS)

    def _bench_row(self):
        row = json.loads(render_bench_report(self.state, as_json=True))["runs"][0]
        return tuple(row[key] for key in _KEYS)

    def test_overlapping_cloud_writers_peak_two(self):
        self.assertEqual(self._row([
            _submit("r-a-impl", 10, "cursor_cloud"), _submit("r-b-impl", 12, "cursor_cloud"),
            _done("r-a-impl", 20), _done("r-b-impl", 25),
        ]), (2, 0, 2, 0))

    def test_back_to_back_slots_at_equal_timestamp_peak_one(self):
        self.assertEqual(self._row([
            _submit("r-a-impl", 10, "cursor_cloud"), _done("r-a-impl", 20),
            _submit("r-b-impl", 20, "cursor_cloud"), _done("r-b-impl", 30),
            _submit("r-c-impl", 30, "local"), _release("r-c-impl", 40),
            _submit("r-d-impl", 40, "local"), _done("r-d-impl", 50),
        ]), (2, 0, 1, 1))

    def test_iso_and_epoch_timestamps_at_equal_instant_peak_one(self):
        self.assertEqual(self._row([
            _submit("r-a-impl", 1700000000, "cursor_cloud"), _done("r-a-impl", "2023-11-14T22:15:00Z"),
            _submit("r-b-impl", 1700000100.0, "cursor_cloud"), _done("r-b-impl", 1700000200),
        ]), (2, 0, 1, 0))

    def test_unclosed_submit_counted(self):
        self.assertEqual(self._row([
            _submit("r-a-impl", 10, "cursor_cloud"),
            _submit("r-b-impl", 15, "cursor_cloud"), _done("r-b-impl", 30),
            _submit("r-c-rev", 40, "cursor_cloud"),
        ]), (2, 1, 2, 0))

    def test_failed_release_and_other_attempt_do_not_close_slot(self):
        self.assertEqual(self._row([
            _submit("r-a-impl", 10, "cursor_cloud"), _release("r-a-impl", 11, status="release_failed"),
            _done("r-a-impl", 12, attempt=2), _done("r-a-impl", 13, fence=2),
            _submit("r-b-impl", 14, "cursor_cloud"), _done("r-b-impl", 15), _done("r-a-impl", 16),
        ]), (2, 0, 2, 0))

    def test_missing_timestamp_submit_counted_without_slot(self):
        bare = _submit("r-n-impl", 0, "cursor_cloud")
        del bare["timestamp"]
        self.assertEqual(self._row([
            bare, _submit("r-a-impl", 10, "cursor_cloud"), _done("r-a-impl", 20),
        ]), (2, 0, 1, 0))

    def test_unknown_placement_excluded(self):
        summary = self._summary([
            _submit("r-a-impl", 10, "not_a_real_place"), _submit("r-rev", 11, None),
            _submit("r-b-impl", 12, "cursor_cloud"),
        ])
        self.assertEqual(tuple(summary[key] for key in _KEYS), (1, 0, 1, 0))

    def test_mixed_local_and_cloud(self):
        self.assertEqual(self._row([
            _submit("r-l1-impl", 0.5, "local"), _submit("r-l2-impl", 1.5, "local"),
            _submit("r-c1-impl", 2, "cursor_cloud"), _submit("r-c-rev", 3, "cursor_cloud"),
            _submit("r-c2-impl", 4, "cursor_cloud"), _submit("r-l-rev", 5, "local"),
            _done("r-l1-impl", 6), _done("r-c1-impl", 7), _done("r-c-rev", 8),
            _done("r-c2-impl", 9), _done("r-l2-impl", 10), _done("r-l-rev", 11),
        ]), (2, 1, 3, 3))

    def test_matches_bench_report_on_same_ledger(self):
        events = [
            _submit("r-l1-impl", 0.5, "local"), _submit("r-c1-impl", 2, "cursor_cloud"),
            _submit("r-c-rev", 3, "claude_cloud"), _submit("r-u-impl", 3.5, "not_a_real_place"),
            _submit("r-c2-impl", 4, "agy_cloud"), _submit("r-l-rev", 5, "local"),
            _done("r-c1-impl", 6, status="backpressure", exit_code=20),
            _done("r-l1-impl", 6), _release("r-c1-impl", 7), _done("r-c-rev", 8, status="failed", exit_code=1),
            _submit("r-c3-impl", 8, "cursor_cloud"), _done("r-c2-impl", 9, status="needs_human"),
            _done("r-l-rev", 11, attempt=2), _submit("r-l3-impl", 12, "local"), _done("r-l3-impl", 13),
        ]
        indexed = self._row(events)
        self.assertEqual(indexed, self._bench_row())
        self.assertEqual(indexed, (3, 1, 3, 2))

    def test_new_fields_appended_after_existing_keys(self):
        summary = self._summary([_submit("r-a-impl", 10, "cursor_cloud"), _done("r-a-impl", 20)])
        keys = list(summary)
        self.assertEqual(keys[-5:], ["last_timestamp_iso", *_KEYS])
        self.assertEqual(keys[0], "run_id")
        for key in _KEYS:
            self.assertIs(type(summary[key]), int)

    def test_empty_run_reports_zero(self):
        summary = self._summary([{"type": "pr_opened", "node": "r-a-impl", "pr_number": 7, "timestamp": 5}])
        self.assertEqual(tuple(summary[key] for key in _KEYS), (0, 0, 0, 0))


if __name__ == "__main__":
    unittest.main()
