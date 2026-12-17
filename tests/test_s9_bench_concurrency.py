"""Synthetic coverage for bench-report off-machine counts and peak concurrency."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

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


class BenchConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(dir=str(Path(tempfile.gettempdir()).resolve()))
        self.addCleanup(self._tmp.cleanup)
        self.state = self._tmp.name
        home, config = os.path.join(self.state, "home"), os.path.join(self.state, "config")
        os.makedirs(home)
        os.makedirs(config)
        env = patch.dict(os.environ, {"HOME": home, "WORKRO_CONFIG_DIR": config})
        env.start()
        self.addCleanup(env.stop)
        os.makedirs(os.path.join(self.state, "runs", "r"))

    def _row(self, events, raw_lines=()):
        Ledger(self.state).append_many(events)
        if raw_lines:
            with open(os.path.join(self.state, "ledger.jsonl"), "ab") as handle:
                for line in raw_lines:
                    handle.write(line.encode("ascii") + b"\n")
        row = json.loads(render_bench_report(self.state, as_json=True))["runs"][0]
        return tuple(row[key] for key in _KEYS)

    def test_two_overlapping_cloud_writers_peak_two(self):
        self.assertEqual(self._row([
            _submit("r-a-impl", 10, "cursor_cloud"), _submit("r-b-impl", 12, "cursor_cloud"),
            _done("r-a-impl", 20), _done("r-b-impl", 25),
        ]), (2, 0, 2, 0))

    def test_back_to_back_slots_at_equal_timestamp_peak_one(self):
        self.assertEqual(self._row([
            _submit("r-a-impl", 10, "cursor_cloud"), _done("r-a-impl", 20),
            _submit("r-b-impl", 20, "cursor_cloud"), _done("r-b-impl", 30),
            _submit("r-c-impl", 30, "local"),
            {"type": "worker_release", "node": "r-c-impl", "timestamp": 40, "attempt": 1, "fence": 1, "status": "released"},
            _submit("r-d-impl", 40, "local"), _done("r-d-impl", 50),
        ]), (2, 0, 1, 1))

    def test_unclosed_submit_still_counted(self):
        self.assertEqual(self._row([
            _submit("r-a-impl", 10, "cursor_cloud"),
            _submit("r-b-impl", 15, "cursor_cloud"), _done("r-b-impl", 30),
        ]), (2, 0, 2, 0))
        Ledger(self.state).append(_submit("r-rev", 40, "cursor_cloud"))
        row = json.loads(render_bench_report(self.state, as_json=True))["runs"][0]
        self.assertEqual((row["off_machine_reviewers"], row["peak_off_machine_concurrency"]), (1, 2))

    def test_unclosed_submit_at_last_timestamp_counts(self):
        self.assertEqual(self._row([_submit("r-a-impl", 10, "cursor_cloud")]), (1, 0, 1, 0))

    def test_other_attempt_or_fence_does_not_close_slot(self):
        self.assertEqual(self._row([
            _submit("r-a-impl", 10, "cursor_cloud"),
            _done("r-a-impl", 11, attempt=2), _done("r-a-impl", 12, fence=2),
            _submit("r-b-impl", 13, "cursor_cloud"), _done("r-b-impl", 14), _done("r-a-impl", 15),
        ]), (2, 0, 2, 0))

    def test_unknown_placement_is_excluded(self):
        self.assertEqual(self._row([
            _submit("r-a-impl", 10, "not_a_real_place"), _submit("r-rev", 11, None),
            _submit("r-b-impl", 12, "cursor_cloud"),
        ]), (1, 0, 1, 0))
        row = json.loads(render_bench_report(self.state, as_json=True))["runs"][0]
        self.assertEqual((row["local_writers"], row["local_reviewers"]), (0, 0))

    def test_mixed_local_and_cloud_counts_and_peaks(self):
        self.assertEqual(self._row([
            _submit("r-l1-impl", 0.5, "local"), _submit("r-l2-impl", 1.5, "local"),
            _submit("r-c1-impl", 2, "cursor_cloud"), _submit("r-c-rev", 3, "cursor_cloud"),
            _submit("r-c2-impl", 4, "cursor_cloud"), _submit("r-l-rev", 5, "local"),
            _done("r-l1-impl", 6), _done("r-c1-impl", 7), _done("r-c-rev", 8),
            _done("r-c2-impl", 9), _done("r-l2-impl", 10), _done("r-l-rev", 11),
        ]), (2, 1, 3, 3))
        row = json.loads(render_bench_report(self.state, as_json=True))["runs"][0]
        self.assertEqual((row["local_writers"], row["local_reviewers"]), (2, 1))

    def test_missing_or_non_finite_timestamps_are_ignored(self):
        bare = '{"type":"submit","node":"%s","attempt":1,"fence":1,"node_type":"implement","placement":"cursor_cloud"%s}'
        raw = [bare % ("r-n-impl", ""), bare % ("r-i-impl", ',"timestamp":Infinity'), bare % ("r-x-impl", ',"timestamp":NaN'),
               '{"type":"receipt","node":"r-a-impl","attempt":1,"fence":1,"status":"completed","exit_code":0,"timestamp":-Infinity}']
        self.assertEqual(self._row([
            _submit("r-a-impl", 10, "cursor_cloud"), _done("r-a-impl", 20),
            _submit("r-b-impl", 20, "cursor_cloud"), _done("r-b-impl", 30),
            _submit("r-c-impl", 30, "local"),
            {"type": "worker_release", "node": "r-c-impl", "timestamp": 40, "attempt": 1, "fence": 1, "status": "released"},
            _submit("r-d-impl", 40, "local"), _done("r-d-impl", 50),
        ]), (2, 0, 1, 1))

    def test_unclosed_submit_still_counted(self):
        self.assertEqual(self._row([
            _submit("r-a-impl", 10, "cursor_cloud"),
            _submit("r-b-impl", 15, "cursor_cloud"), _done("r-b-impl", 30),
        ]), (2, 0, 2, 0))
        Ledger(self.state).append(_submit("r-rev", 40, "cursor_cloud"))
        row = json.loads(render_bench_report(self.state, as_json=True))["runs"][0]
        self.assertEqual((row["off_machine_reviewers"], row["peak_off_machine_concurrency"]), (1, 2))

    def test_unclosed_submit_at_last_timestamp_counts(self):
        self.assertEqual(self._row([_submit("r-a-impl", 10, "cursor_cloud")]), (1, 0, 1, 0))

    def test_other_attempt_or_fence_does_not_close_slot(self):
        self.assertEqual(self._row([
            _submit("r-a-impl", 10, "cursor_cloud"),
            _done("r-a-impl", 11, attempt=2), _done("r-a-impl", 12, fence=2),
            _submit("r-b-impl", 13, "cursor_cloud"), _done("r-b-impl", 14), _done("r-a-impl", 15),
        ]), (2, 0, 2, 0))

    def test_unknown_placement_is_excluded(self):
        self.assertEqual(self._row([
            _submit("r-a-impl", 10, "not_a_real_place"), _submit("r-rev", 11, None),
            _submit("r-b-impl", 12, "cursor_cloud"),
        ]), (1, 0, 1, 0))
        row = json.loads(render_bench_report(self.state, as_json=True))["runs"][0]
        self.assertEqual((row["local_writers"], row["local_reviewers"]), (0, 0))

    def test_mixed_local_and_cloud_counts_and_peaks(self):
        self.assertEqual(self._row([
            _submit("r-l1-impl", 0.5, "local"), _submit("r-l2-impl", 1.5, "local"),
            _submit("r-c1-impl", 2, "cursor_cloud"), _submit("r-c-rev", 3, "cursor_cloud"),
            _submit("r-c2-impl", 4, "cursor_cloud"), _submit("r-l-rev", 5, "local"),
            _done("r-l1-impl", 6), _done("r-c1-impl", 7), _done("r-c-rev", 8),
            _done("r-c2-impl", 9), _done("r-l2-impl", 10), _done("r-l-rev", 11),
        ]), (2, 1, 3, 3))
        row = json.loads(render_bench_report(self.state, as_json=True))["runs"][0]
        self.assertEqual((row["local_writers"], row["local_reviewers"]), (2, 1))

    def test_missing_or_non_finite_timestamps_are_ignored(self):
        raw = [json.dumps({"type": "submit", "node": node, "attempt": 1, "fence": 1, "node_type": "implement",
                           "placement": "cursor_cloud", "status": "submitted"}) + ts
               for node, ts in (("r-n-impl", ""), ("r-i-impl", ""), ("r-x-impl", ""))]
        raw = [raw[0], raw[1][:-1] + ',"timestamp":Infinity}', raw[2][:-1] + ',"timestamp":NaN}',
               '{"type":"receipt","node":"r-a-impl","attempt":1,"fence":1,"status":"completed","exit_code":0,"timestamp":-Infinity}']
        self.assertEqual(self._row([
            _submit("r-a-impl", 10, "cursor_cloud"), _done("r-a-impl", 20),
            _submit("r-b-impl", 20, "cursor_cloud"), _done("r-b-impl", "not-a-time"), _done("r-b-impl", 30),
        ], raw_lines=raw), (5, 0, 1, 0))

    def test_backpressure_receipt_does_not_close_slot(self):
        self.assertEqual(self._row([
            _submit("r-a-impl", 10, "cursor_cloud"),
            _done("r-a-impl", 11, status="backpressure", exit_code=20, reason="rate_limited"),
            _submit("r-b-impl", 12, "cursor_cloud"), _done("r-a-impl", 13), _done("r-b-impl", 14),
        ]), (2, 0, 2, 0))

    def test_text_render_lines_follow_local_reviewers_in_order(self):
        Ledger(self.state).append_many([
            _submit("r-a-impl", 10, "cursor_cloud"), _submit("r-b-impl", 11, "cursor_cloud"),
            _submit("r-rev", 12, "local"), _done("r-a-impl", 20), _done("r-b-impl", 21), _done("r-rev", 22),
        ])
        lines = render_bench_report(self.state).splitlines()
        at = lines.index("local_reviewers: 1")
        self.assertEqual(lines[at + 1: at + 6], [
            "off_machine_writers: 2",
            "off_machine_reviewers: 0",
            "peak_off_machine_concurrency: 2",
            "peak_local_concurrency: 1",
            "rework_rounds: 0",
        ])


if __name__ == "__main__":
    unittest.main()
