"""Tests for read-only minimal ledger export (src/workro/export.py)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.synthetic_shapes import (
    linux_home_path,
    linux_home_prefix,
    macos_home_path,
    macos_home_prefix,
    mail_address,
    tailnet_host,
    windows_home_path,
)
from workro.export import _ReadOnlyLedger, _read_ledger_events, export, export_json
from workro.ledger import EVENT_TYPES, Ledger, LedgerError


def _allow_list_placeholder(value: str) -> str:
    return "redacted:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _snapshot_dir(path: str):
    """Capture directory mtime_ns, entry names, and every file's bytes and mtime_ns."""
    dir_mtime_ns = os.stat(path).st_mtime_ns
    entries = sorted(os.listdir(path))
    files = {}
    for name in entries:
        full = os.path.join(path, name)
        st = os.lstat(full)
        if os.path.isdir(full) and not os.path.islink(full):
            files[name] = ("dir", st.st_mtime_ns, _snapshot_dir(full))
        else:
            with open(full, "rb") as fh:
                data = fh.read()
            files[name] = ("file", st.st_mtime_ns, data)
    return (dir_mtime_ns, entries, files)


class ExportPositiveTests(unittest.TestCase):
    def test_merged_handover_times_elapsed_and_zero_rework(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            ledger = Ledger(state_dir)
            ledger.append_many(
                [
                    {
                        "type": "handover",
                        "node": "h-1",
                        "repo": "owner/repo-a",
                        "timestamp": "2026-12-09T10:00:00Z",
                    },
                    {"type": "claim", "node": "h-1", "attempt": 1, "fence": 1, "timestamp": "2026-12-09T10:01:00Z"},
                    {
                        "type": "receipt",
                        "node": "h-1",
                        "attempt": 1,
                        "fence": 1,
                        "status": "completed",
                        "exit_code": 0,
                        "timestamp": "2026-12-09T10:05:00Z",
                    },
                    {
                        "type": "accept",
                        "node": "h-1",
                        "attempt": 1,
                        "fence": 1,
                        "status": "accepted",
                        "exit_code": 0,
                        "timestamp": "2026-12-09T10:06:00Z",
                    },
                    {
                        "type": "pr_opened",
                        "node": "h-1",
                        "repo": "owner/repo-a",
                        "pr_number": 101,
                        "status": "opened",
                        "timestamp": "2026-12-09T10:07:00Z",
                    },
                    {
                        "type": "merge",
                        "node": "h-1",
                        "repo": "owner/repo-a",
                        "pr_number": 101,
                        "status": "merged",
                        "exit_code": 0,
                        "timestamp": "2026-12-09T10:30:00Z",
                    },
                ]
            )
            result = export(state_dir)
            self.assertEqual(result["summary"], {"merged": 1, "total": 1, "unverified": 0})
            self.assertEqual(
                result["handovers"],
                [
                    {
                        "elapsed_handover_to_merge_s": 1800.0,
                        "handover_id": "h-1",
                        "handover_time": "2026-12-09T10:00:00Z",
                        "merge_time": "2026-12-09T10:30:00Z",
                        "pr_open_time": "2026-12-09T10:07:00Z",
                        "rework_rounds": 0,
                        "status": "merged",
                    }
                ],
            )

    def test_external_merged_receipt_via_receipt_event_and_pr_keyed_merge(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            ledger = Ledger(state_dir)
            ledger.append_many(
                [
                    {"type": "handover", "node": "h-a", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
                    {
                        "type": "pr_opened",
                        "node": "h-a",
                        "repo": "owner/repo-a",
                        "pr_number": 42,
                        "timestamp": "2026-12-09T10:10:00Z",
                    },
                    # External merge receipt matched only via (repo, pr_number).
                    {
                        "type": "merge",
                        "repo": "owner/repo-a",
                        "pr_number": 42,
                        "status": "merged",
                        "exit_code": 0,
                        "timestamp": "2026-12-09T10:20:00Z",
                    },
                    {"type": "handover", "node": "h-b", "repo": "owner/repo-b", "timestamp": "2026-12-09T11:00:00Z"},
                    {
                        "type": "pr_opened",
                        "node": "h-b",
                        "repo": "owner/repo-b",
                        "pr_number": 8,
                        "timestamp": "2026-12-09T11:02:00Z",
                    },
                    # External merged receipt encoded as type="receipt", status="merged", exit_code=0.
                    {
                        "type": "receipt",
                        "node": "h-b",
                        "repo": "owner/repo-b",
                        "pr_number": 8,
                        "status": "merged",
                        "exit_code": 0,
                        "timestamp": "2026-12-09T11:05:00Z",
                    },
                ]
            )
            result = export(state_dir)
            self.assertEqual(result["summary"], {"merged": 2, "total": 2, "unverified": 0})
            by_id = {row["handover_id"]: row for row in result["handovers"]}
            self.assertEqual(by_id["h-a"]["status"], "merged")
            self.assertEqual(by_id["h-a"]["elapsed_handover_to_merge_s"], 1200.0)
            self.assertEqual(by_id["h-b"]["status"], "merged")
            self.assertEqual(by_id["h-b"]["pr_open_time"], "2026-12-09T11:02:00Z")
            self.assertEqual(by_id["h-b"]["elapsed_handover_to_merge_s"], 300.0)

    def test_mixed_iso_offset_and_numeric_epoch_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            ledger = Ledger(state_dir)
            # 2026-12-09T05:00:00-05:00 == 2026-12-09T10:00:00Z == epoch 1796810400
            ledger.append_many(
                [
                    {"type": "handover", "node": "h-tz", "repo": "owner/repo-tz", "timestamp": "2026-12-09T05:00:00-05:00"},
                    {"type": "pr_opened", "node": "h-tz", "repo": "owner/repo-tz", "pr": 7, "timestamp": 1796811000},
                    {
                        "type": "merge",
                        "node": "h-tz",
                        "repo": "owner/repo-tz",
                        "pr": 7,
                        "status": "merged",
                        "exit_code": 0,
                        "timestamp": 1796812200.5,
                    },
                ]
            )
            row = export(state_dir)["handovers"][0]
            self.assertEqual(row["handover_time"], "2026-12-09T10:00:00Z")
            self.assertEqual(row["pr_open_time"], "2026-12-09T10:10:00Z")
            self.assertEqual(row["merge_time"], "2026-12-09T10:30:00.5Z")
            self.assertEqual(row["elapsed_handover_to_merge_s"], 1800.5)
            self.assertEqual(row["status"], "merged")

    def test_rework_rounds_after_failed_receipt_and_accept_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            ledger = Ledger(state_dir)
            ledger.append_many(
                [
                    {"type": "handover", "node": "h-rw", "graph": "g-rw", "repo": "owner/repo-rw", "timestamp": 1000},
                    {"type": "claim", "node": "n-1", "graph": "g-rw", "attempt": 1, "fence": 1},
                    {"type": "receipt", "node": "n-1", "graph": "g-rw", "attempt": 1, "fence": 1, "status": "failed", "exit_code": 1},
                    # Re-claim #1 after failed receipt.
                    {"type": "claim", "node": "n-1", "graph": "g-rw", "attempt": 2, "fence": 2},
                    {"type": "receipt", "node": "n-1", "graph": "g-rw", "attempt": 2, "fence": 2, "status": "completed", "exit_code": 0},
                    {"type": "reject", "node": "n-1", "graph": "g-rw", "attempt": 2, "fence": 2, "reason": "accept_rejected"},
                    # Re-claim #2 after accept_rejected.
                    {"type": "claim", "node": "n-1", "graph": "g-rw", "attempt": 3, "fence": 3},
                    {"type": "receipt", "node": "n-1", "graph": "g-rw", "attempt": 3, "fence": 3, "status": "completed", "exit_code": 0},
                    {"type": "accept", "node": "n-1", "graph": "g-rw", "attempt": 3, "fence": 3, "status": "accepted", "exit_code": 0},
                    {"type": "pr_opened", "node": "n-1", "graph": "g-rw", "repo": "owner/repo-rw", "pr_number": 12, "timestamp": 1200},
                    {
                        "type": "merge",
                        "node": "n-1",
                        "graph": "g-rw",
                        "repo": "owner/repo-rw",
                        "pr_number": 12,
                        "status": "merged",
                        "exit_code": 0,
                        "timestamp": 1500,
                    },
                ]
            )
            row = export(state_dir)["handovers"][0]
            self.assertEqual(row["rework_rounds"], 2)
            self.assertEqual(row["elapsed_handover_to_merge_s"], 500.0)
            self.assertEqual(row["status"], "merged")

    def test_rework_rounds_attempt_progression_without_claims(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            ledger = Ledger(state_dir)
            ledger.append_many(
                [
                    {"type": "handover", "node": "h-att", "timestamp": 100},
                    {"type": "receipt", "node": "h-att", "attempt": 1, "status": "failed", "exit_code": 2},
                    {"type": "receipt", "node": "h-att", "attempt": 2, "status": "completed", "exit_code": 0},
                ]
            )
            row = export(state_dir)["handovers"][0]
            self.assertEqual(row["rework_rounds"], 1)
            self.assertEqual(row["status"], "unverified")

    def test_multi_node_cli_split_handover_isolates_nodes(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            split_payload = json.dumps(
                [
                    {"id": "n-alpha", "type": "implement"},
                    {"id": "n-beta", "type": "review"},
                ],
                separators=(",", ":"),
            ).encode("utf-8")
            split_sha = hashlib.sha256(split_payload).hexdigest()
            split_dir = os.path.join(state_dir, "handover-splits")
            os.makedirs(split_dir, exist_ok=True)
            safe_name = hashlib.sha256(b"item-split").hexdigest() + ".json"
            with open(os.path.join(split_dir, safe_name), "wb") as fh:
                fh.write(split_payload)

            ledger = Ledger(state_dir)
            ledger.append_many(
                [
                    {
                        "type": "handover",
                        "node": "item-split",
                        "repo": "owner/repo-s",
                        "graph": json.dumps({"item_ref": "item-split", "kind": "implement"}, separators=(",", ":")),
                        "split_sha256": split_sha,
                        "timestamp": "2026-12-09T10:00:00Z",
                    },
                    {"type": "claim", "node": "n-alpha", "attempt": 1, "fence": 1},
                    {"type": "receipt", "node": "n-alpha", "attempt": 1, "fence": 1, "status": "failed", "exit_code": 1},
                    # Unrelated node's first claim must not consume n-alpha's pending rework.
                    {"type": "claim", "node": "n-beta", "attempt": 1, "fence": 2},
                    {"type": "receipt", "node": "n-beta", "attempt": 1, "fence": 2, "status": "completed", "exit_code": 0},
                    # n-alpha re-claims -> exactly 1 rework round.
                    {"type": "claim", "node": "n-alpha", "attempt": 2, "fence": 3},
                    {"type": "receipt", "node": "n-alpha", "attempt": 2, "fence": 3, "status": "completed", "exit_code": 0},
                    {"type": "pr_opened", "node": "n-alpha", "repo": "owner/repo-s", "pr_number": 9, "timestamp": "2026-12-09T10:15:00Z"},
                    {
                        "type": "merge",
                        "node": "n-alpha",
                        "repo": "owner/repo-s",
                        "pr_number": 9,
                        "status": "merged",
                        "exit_code": 0,
                        "timestamp": "2026-12-09T10:45:00Z",
                    },
                ]
            )
            result = export(state_dir)
            self.assertEqual(result["summary"], {"merged": 1, "total": 1, "unverified": 0})
            row = result["handovers"][0]
            self.assertEqual(row["handover_id"], "item-split")
            self.assertEqual(row["rework_rounds"], 1)
            self.assertEqual(row["elapsed_handover_to_merge_s"], 2700.0)

    def test_feature_level_test_red_reject_counts_rework_on_reclaim(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            ledger = Ledger(state_dir)
            ledger.append_many(
                [
                    {"type": "handover", "node": "h-feat", "feature": "feat-1", "timestamp": 100},
                    {"type": "claim", "node": "h-feat", "feature": "feat-1", "attempt": 1, "fence": 1},
                    {"type": "release", "node": "h-feat", "attempt": 1, "fence": 1, "reason": "lease_expired_stopped"},
                    {"type": "claim", "node": "h-feat", "feature": "feat-1", "attempt": 2, "fence": 2},
                    # Scheduler record_red writes feature-only reject with red-round count in attempt=1.
                    {"type": "reject", "feature": "feat-1", "reason": "test_red", "status": "rework", "attempt": 1},
                    {"type": "claim", "node": "h-feat", "feature": "feat-1", "attempt": 3, "fence": 3},
                ]
            )
            row = export(state_dir)["handovers"][0]
            self.assertEqual(row["rework_rounds"], 1)

    def test_sorted_deterministic_json_output(self) -> None:
        events_a = [
            {"type": "handover", "node": "h-zeta", "repo": "owner/repo-z", "timestamp": "2026-12-09T12:00:00Z"},
            {"type": "pr_opened", "node": "h-zeta", "repo": "owner/repo-z", "pr_number": 3, "timestamp": "2026-12-09T12:05:00Z"},
            {"type": "merge", "node": "h-zeta", "repo": "owner/repo-z", "pr_number": 3, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T12:10:00Z"},
            {"type": "handover", "node": "h-alpha", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
            {"type": "pr_opened", "node": "h-alpha", "repo": "owner/repo-a", "pr_number": 1, "timestamp": "2026-12-09T10:05:00Z"},
            {"type": "handover", "node": "h-mid", "repo": "owner/repo-m", "timestamp": "2026-12-09T11:00:00Z"},
            {"type": "pr_opened", "node": "h-mid", "repo": "owner/repo-m", "pr_number": 2, "timestamp": "2026-12-09T11:01:00Z"},
            {"type": "merge", "node": "h-mid", "repo": "owner/repo-m", "pr_number": 2, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T11:02:00Z"},
        ]
        events_b = [
            {"type": "handover", "node": "h-alpha", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
            {"type": "handover", "node": "h-mid", "repo": "owner/repo-m", "timestamp": "2026-12-09T11:00:00Z"},
            {"type": "handover", "node": "h-zeta", "repo": "owner/repo-z", "timestamp": "2026-12-09T12:00:00Z"},
            {"type": "pr_opened", "node": "h-mid", "repo": "owner/repo-m", "pr_number": 2, "timestamp": "2026-12-09T11:01:00Z"},
            {"type": "merge", "node": "h-mid", "repo": "owner/repo-m", "pr_number": 2, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T11:02:00Z"},
            {"type": "pr_opened", "node": "h-alpha", "repo": "owner/repo-a", "pr_number": 1, "timestamp": "2026-12-09T10:05:00Z"},
            {"type": "pr_opened", "node": "h-zeta", "repo": "owner/repo-z", "pr_number": 3, "timestamp": "2026-12-09T12:05:00Z"},
            {"type": "merge", "node": "h-zeta", "repo": "owner/repo-z", "pr_number": 3, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T12:10:00Z"},
        ]
        with tempfile.TemporaryDirectory() as dir_a, tempfile.TemporaryDirectory() as dir_b:
            Ledger(dir_a).append_many(events_a)
            Ledger(dir_b).append_many(events_b)

            out_a1 = export_json(dir_a)
            out_a2 = export_json(dir_a)
            out_b = export_json(dir_b)
            self.assertEqual(out_a1, out_a2)
            self.assertEqual(out_a1, out_b)

            parsed = export(dir_a)
            self.assertEqual([r["handover_id"] for r in parsed["handovers"]], ["h-alpha", "h-mid", "h-zeta"])
            self.assertEqual(parsed["summary"], {"merged": 2, "total": 3, "unverified": 1})
            # Even json.dumps without sort_keys matches canonical sorted output.
            self.assertEqual(
                json.dumps(parsed, ensure_ascii=True, separators=(",", ":")),
                out_a1,
            )

    def test_empty_nonexistent_and_pathlike_state_dir(self) -> None:
        with tempfile.TemporaryDirectory() as parent:
            empty_dir = os.path.join(parent, "empty")
            os.makedirs(empty_dir)
            missing_dir = os.path.join(parent, "does-not-exist")

            self.assertEqual(export(Path(empty_dir)), {"handovers": [], "summary": {"merged": 0, "total": 0, "unverified": 0}})
            self.assertEqual(export(missing_dir), {"handovers": [], "summary": {"merged": 0, "total": 0, "unverified": 0}})
            self.assertFalse(os.path.exists(missing_dir))
            self.assertEqual(os.listdir(empty_dir), [])

    def test_reuses_ledger_read_events(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            Ledger(state_dir).append({"type": "handover", "node": "h-reuse", "timestamp": 10})
            orig = Ledger.read_events
            calls = []

            def wrapped_read(ledger_self):
                calls.append(ledger_self)
                return orig(ledger_self)

            with patch.object(Ledger, "read_events", wrapped_read):
                result = export(state_dir)
            self.assertEqual(len(calls), 1)
            self.assertIsInstance(calls[0], Ledger)
            self.assertEqual(result["summary"]["total"], 1)


class ExportNegativeAndReadOnlyTests(unittest.TestCase):
    def test_p1_1_bare_merge_missing_exit_code_or_unbound_pr_is_unverified(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            Ledger(state_dir).append_many(
                [
                    # Bare merge event (no status=merged, no exit_code=0).
                    {"type": "handover", "node": "h-bare", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
                    {"type": "pr_opened", "node": "h-bare", "repo": "owner/repo-a", "pr_number": 10, "timestamp": "2026-12-09T10:05:00Z"},
                    {"type": "merge", "node": "h-bare", "repo": "owner/repo-a", "pr_number": 10, "timestamp": "2026-12-09T10:20:00Z"},
                    # status=merged without exit_code=0.
                    {"type": "handover", "node": "h-no-exit", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
                    {"type": "pr_opened", "node": "h-no-exit", "repo": "owner/repo-a", "pr_number": 11, "timestamp": "2026-12-09T10:05:00Z"},
                    {"type": "merge", "node": "h-no-exit", "repo": "owner/repo-a", "pr_number": 11, "status": "merged", "timestamp": "2026-12-09T10:20:00Z"},
                    # exit_code=0 without status=merged.
                    {"type": "handover", "node": "h-no-status", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
                    {"type": "pr_opened", "node": "h-no-status", "repo": "owner/repo-a", "pr_number": 12, "timestamp": "2026-12-09T10:05:00Z"},
                    {"type": "merge", "node": "h-no-status", "repo": "owner/repo-a", "pr_number": 12, "exit_code": 0, "timestamp": "2026-12-09T10:20:00Z"},
                    # Explicit merged receipt but handover has NO opened PR.
                    {"type": "handover", "node": "h-no-pr", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
                    {"type": "merge", "node": "h-no-pr", "repo": "owner/repo-a", "pr_number": 13, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:20:00Z"},
                ]
            )
            result = export(state_dir)
            self.assertEqual(result["summary"], {"merged": 0, "total": 4, "unverified": 4})
            for row in result["handovers"]:
                self.assertEqual(row["status"], "unverified", msg=row)
                self.assertIsNone(row["merge_time"])
                self.assertIsNone(row["elapsed_handover_to_merge_s"])

    def test_p1_2_merged_receipt_must_match_repo_and_pr_number_opened_for_handover(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            Ledger(state_dir).append_many(
                [
                    # Handover 1 opens PR #10 in owner/repo-a.
                    {"type": "handover", "node": "h-1", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
                    {"type": "pr_opened", "node": "h-1", "repo": "owner/repo-a", "pr_number": 10, "timestamp": "2026-12-09T10:05:00Z"},
                    # Same node & repo, WRONG PR number (#99 != #10) -> must be ignored.
                    {"type": "merge", "node": "h-1", "repo": "owner/repo-a", "pr_number": 99, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:20:00Z"},
                    # Same node & PR #10, WRONG repo -> must be ignored.
                    {"type": "merge", "node": "h-1", "repo": "owner/repo-other", "pr_number": 10, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:21:00Z"},
                    # Missing repo or missing pr_number -> must be ignored.
                    {"type": "merge", "node": "h-1", "pr_number": 10, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:22:00Z"},
                    {"type": "merge", "node": "h-1", "repo": "owner/repo-a", "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:23:00Z"},
                    # Handover 2 in the SAME repo opens PR #20; receipt for #20 with node=h-1 ignored,
                    # while external receipt for (owner/repo-a, 20) merges only h-2.
                    {"type": "handover", "node": "h-2", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
                    {"type": "pr_opened", "node": "h-2", "repo": "owner/repo-a", "pr_number": 20, "timestamp": "2026-12-09T10:06:00Z"},
                    {"type": "merge", "node": "h-1", "repo": "owner/repo-a", "pr_number": 20, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:24:00Z"},
                    {"type": "merge", "repo": "owner/repo-a", "pr_number": 20, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:30:00Z"},
                ]
            )
            result = export(state_dir)
            self.assertEqual(result["summary"], {"merged": 1, "total": 2, "unverified": 1})
            by_id = {row["handover_id"]: row for row in result["handovers"]}
            self.assertEqual(by_id["h-1"]["status"], "unverified")
            self.assertIsNone(by_id["h-1"]["merge_time"])
            self.assertEqual(by_id["h-2"]["status"], "merged")
            self.assertEqual(by_id["h-2"]["merge_time"], "2026-12-09T10:30:00Z")

    def test_p1_3_merge_earlier_than_pr_open_for_same_pr_is_unverified(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            Ledger(state_dir).append_many(
                [
                    # Merge time (10:10) is after handover (10:00) but BEFORE PR #10 open (10:20).
                    {"type": "handover", "node": "h-early", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
                    {"type": "pr_opened", "node": "h-early", "repo": "owner/repo-a", "pr_number": 10, "timestamp": "2026-12-09T10:20:00Z"},
                    {"type": "merge", "node": "h-early", "repo": "owner/repo-a", "pr_number": 10, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:10:00Z"},
                    # Multi-PR handover: PR #1 opened at 10:10, PR #2 opened at 10:30;
                    # merge for PR #2 at 10:20 is earlier than PR #2's open time -> unverified.
                    {"type": "handover", "node": "h-multi-pr", "repo": "owner/repo-b", "timestamp": "2026-12-09T10:00:00Z"},
                    {"type": "pr_opened", "node": "h-multi-pr", "repo": "owner/repo-b", "pr_number": 1, "timestamp": "2026-12-09T10:10:00Z"},
                    {"type": "pr_opened", "node": "h-multi-pr", "repo": "owner/repo-b", "pr_number": 2, "timestamp": "2026-12-09T10:30:00Z"},
                    {"type": "merge", "node": "h-multi-pr", "repo": "owner/repo-b", "pr_number": 2, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:20:00Z"},
                ]
            )
            result = export(state_dir)
            self.assertEqual(result["summary"], {"merged": 0, "total": 2, "unverified": 2})
            for row in result["handovers"]:
                self.assertEqual(row["status"], "unverified", msg=row)
                self.assertIsNone(row["merge_time"])
                self.assertIsNone(row["elapsed_handover_to_merge_s"])

    def test_p1_4_open_pr_input_errors_not_rework_while_scope_and_test_rejects_count(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            Ledger(state_dir).append_many(
                [
                    # open_pr input/remote errors followed by a later claim must NOT count as rework.
                    {"type": "handover", "node": "h-openpr-err", "repo": "owner/repo-a", "timestamp": 100},
                    {"type": "claim", "node": "h-openpr-err", "attempt": 1, "fence": 1},
                    {"type": "receipt", "node": "h-openpr-err", "attempt": 1, "fence": 1, "status": "completed", "exit_code": 0},
                    {"type": "accept", "node": "h-openpr-err", "attempt": 1, "fence": 1, "status": "accepted", "exit_code": 0},
                    {"type": "reject", "node": "h-openpr-err", "reason": "invalid_branch"},
                    {"type": "reject", "node": "h-openpr-err", "reason": "protected_branch_forbidden"},
                    {"type": "reject", "node": "h-openpr-err", "reason": "invalid_pr_metadata"},
                    {"type": "reject", "node": "h-openpr-err", "reason": "git_push_failed", "exit_code": 1},
                    {"type": "reject", "node": "h-openpr-err", "reason": "gh_pr_create_failed", "exit_code": 1},
                    {"type": "reject", "node": "h-openpr-err", "reason": "pr_view_failed", "exit_code": 1},
                    {"type": "reject", "node": "h-openpr-err", "reason": "missing_accept_record"},
                    # Failed merge receipt must also not count as a failed worker receipt.
                    {"type": "receipt", "node": "h-openpr-err", "repo": "owner/repo-a", "pr_number": 5, "status": "merged", "exit_code": 1},
                    {"type": "claim", "node": "h-openpr-err", "attempt": 2, "fence": 2},
                    # Scope rejection from accept_worker_result -> re-claim counts as 1 rework round.
                    {"type": "handover", "node": "h-scope-rej", "repo": "owner/repo-a", "timestamp": 100},
                    {"type": "claim", "node": "h-scope-rej", "attempt": 1, "fence": 1},
                    {"type": "receipt", "node": "h-scope-rej", "attempt": 1, "fence": 1, "status": "completed", "exit_code": 0},
                    {"type": "reject", "node": "h-scope-rej", "attempt": 1, "fence": 1, "reason": "out_of_scope_change", "status": "rejected"},
                    {"type": "claim", "node": "h-scope-rej", "attempt": 2, "fence": 2},
                    # Test/verify rejection from accept_worker_result -> re-claim counts as 1 rework round.
                    {"type": "handover", "node": "h-test-rej", "repo": "owner/repo-a", "timestamp": 100},
                    {"type": "claim", "node": "h-test-rej", "attempt": 1, "fence": 1},
                    {"type": "receipt", "node": "h-test-rej", "attempt": 1, "fence": 1, "status": "completed", "exit_code": 0},
                    {"type": "reject", "node": "h-test-rej", "attempt": 1, "fence": 1, "reason": "verify_failed", "status": "rejected"},
                    {"type": "claim", "node": "h-test-rej", "attempt": 2, "fence": 2},
                ]
            )
            by_id = {row["handover_id"]: row for row in export(state_dir)["handovers"]}
            self.assertEqual(by_id["h-openpr-err"]["rework_rounds"], 0)
            self.assertEqual(by_id["h-scope-rej"]["rework_rounds"], 1)
            self.assertEqual(by_id["h-test-rej"]["rework_rounds"], 1)

    def test_negative_missing_merged_receipt_is_unverified_and_not_counted_merged(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            Ledger(state_dir).append_many(
                [
                    {"type": "handover", "node": "h-unv", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
                    {"type": "claim", "node": "h-unv", "attempt": 1, "fence": 1},
                    {"type": "receipt", "node": "h-unv", "attempt": 1, "fence": 1, "status": "completed", "exit_code": 0},
                    {"type": "accept", "node": "h-unv", "attempt": 1, "fence": 1, "status": "accepted", "exit_code": 0},
                    {"type": "product_check", "node": "h-unv", "status": "passed", "exit_code": 0},
                    {"type": "pr_opened", "node": "h-unv", "repo": "owner/repo-a", "pr_number": 55, "timestamp": "2026-12-09T10:12:00Z"},
                ]
            )
            result = export(state_dir)
            self.assertEqual(result["summary"], {"merged": 0, "total": 1, "unverified": 1})
            row = result["handovers"][0]
            self.assertEqual(row["status"], "unverified")
            self.assertIsNone(row["merge_time"])
            self.assertIsNone(row["elapsed_handover_to_merge_s"])
            self.assertEqual(row["pr_open_time"], "2026-12-09T10:12:00Z")

    def test_negative_invalid_or_non_merged_merge_events_stay_unverified(self) -> None:
        bad_merges = [
            {"type": "merge", "node": "h-1", "repo": "owner/repo-a", "pr_number": 1, "status": "failed", "exit_code": 1, "timestamp": "2026-12-09T10:20:00Z"},
            {"type": "merge", "node": "h-2", "repo": "owner/repo-a", "pr_number": 2, "status": "pending", "exit_code": 0, "timestamp": "2026-12-09T10:20:00Z"},
            {"type": "merge", "node": "h-3", "repo": "owner/repo-a", "pr_number": 3, "status": "unverified", "exit_code": 0, "timestamp": "2026-12-09T10:20:00Z"},
            {"type": "merge", "node": "h-4", "repo": "owner/repo-a", "pr_number": 4, "status": "merged", "exit_code": 1, "timestamp": "2026-12-09T10:20:00Z"},
            {"type": "merge", "node": "h-5", "repo": "owner/repo-a", "pr_number": 5, "status": "merged", "state": "closed", "exit_code": 0, "timestamp": "2026-12-09T10:20:00Z"},
            {"type": "merge", "node": "h-6", "repo": "owner/repo-a", "pr_number": 6, "status": "merged", "exit_code": 0},  # Missing timestamp.
            {"type": "merge", "node": "h-7", "repo": "owner/repo-a", "pr_number": 7, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:20:00"},  # Naive TZ.
            {"type": "merge", "node": "h-8", "repo": "owner/repo-a", "pr_number": 8, "status": "merged", "exit_code": 0, "timestamp": "not-a-timestamp"},
        ]
        with tempfile.TemporaryDirectory() as state_dir:
            events = []
            for idx, bad in enumerate(bad_merges, start=1):
                events.append({"type": "handover", "node": f"h-{idx}", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"})
                events.append({"type": "pr_opened", "node": f"h-{idx}", "repo": "owner/repo-a", "pr_number": idx, "timestamp": "2026-12-09T10:05:00Z"})
                events.append(bad)
            Ledger(state_dir).append_many(events)
            result = export(state_dir)
            self.assertEqual(result["summary"], {"merged": 0, "total": len(bad_merges), "unverified": len(bad_merges)})
            for row in result["handovers"]:
                self.assertEqual(row["status"], "unverified", msg=row)
                self.assertIsNone(row["merge_time"])
                self.assertIsNone(row["elapsed_handover_to_merge_s"])

    def test_negative_pre_handover_and_ambiguous_pr_merge_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            Ledger(state_dir).append_many(
                [
                    # Pre-handover pr_opened and merge timestamp.
                    {"type": "handover", "node": "h-skew", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
                    {"type": "pr_opened", "node": "h-skew", "repo": "owner/repo-a", "pr_number": 5, "timestamp": "2026-12-09T09:50:00Z"},
                    {"type": "merge", "node": "h-skew", "repo": "owner/repo-a", "pr_number": 5, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T09:59:59Z"},
                    # Ambiguous PR number across two handovers (no node/graph on merge).
                    {"type": "handover", "node": "h-amb1", "repo": "owner/repo-x", "timestamp": "2026-12-09T10:00:00Z"},
                    {"type": "pr_opened", "node": "h-amb1", "repo": "owner/repo-x", "pr_number": 99, "timestamp": "2026-12-09T10:05:00Z"},
                    {"type": "handover", "node": "h-amb2", "repo": "owner/repo-x", "timestamp": "2026-12-09T10:00:00Z"},
                    {"type": "pr_opened", "node": "h-amb2", "repo": "owner/repo-x", "pr_number": 99, "timestamp": "2026-12-09T10:06:00Z"},
                    {"type": "merge", "repo": "owner/repo-x", "pr_number": 99, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:20:00Z"},
                ]
            )
            result = export(state_dir)
            self.assertEqual(result["summary"], {"merged": 0, "total": 3, "unverified": 3})
            self.assertTrue(all(row["status"] == "unverified" for row in result["handovers"]))

    def test_negative_duplicate_merged_receipts_and_handover_counted_once(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            Ledger(state_dir).append_many(
                [
                    {"type": "handover", "node": "h-dup", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
                    {"type": "handover", "node": "h-dup", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:01:00Z"},
                    {"type": "pr_opened", "node": "h-dup", "repo": "owner/repo-a", "pr_number": 21, "timestamp": "2026-12-09T10:15:00Z"},
                    {"type": "pr_opened", "node": "h-dup", "repo": "owner/repo-a", "pr_number": 21, "timestamp": "2026-12-09T10:10:00Z"},
                    {"type": "merge", "node": "h-dup", "repo": "owner/repo-a", "pr_number": 21, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:35:00Z"},
                    {"type": "merge", "node": "h-dup", "repo": "owner/repo-a", "pr_number": 21, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:30:00Z"},
                    {"type": "merge", "node": "h-dup", "repo": "owner/repo-a", "pr_number": 21, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:30:00Z"},
                    {"type": "receipt", "node": "h-dup", "repo": "owner/repo-a", "pr_number": 21, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:40:00Z"},
                ]
            )
            result = export(state_dir)
            self.assertEqual(result["summary"], {"merged": 1, "total": 1, "unverified": 0})
            self.assertEqual(len(result["handovers"]), 1)
            row = result["handovers"][0]
            self.assertEqual(row["handover_time"], "2026-12-09T10:00:00Z")
            self.assertEqual(row["pr_open_time"], "2026-12-09T10:10:00Z")
            self.assertEqual(row["merge_time"], "2026-12-09T10:30:00Z")
            self.assertEqual(row["elapsed_handover_to_merge_s"], 1800.0)

    def test_negative_duplicate_failures_and_claims_do_not_double_count_rework(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            Ledger(state_dir).append_many(
                [
                    {"type": "handover", "node": "h-rd", "timestamp": 100},
                    {"type": "claim", "node": "h-rd", "attempt": 1, "fence": 1},
                    {"type": "receipt", "node": "h-rd", "attempt": 1, "fence": 1, "status": "failed", "exit_code": 1},
                    # Duplicate failed receipt + reject on same attempt 1.
                    {"type": "receipt", "node": "h-rd", "attempt": 1, "fence": 1, "status": "failed", "exit_code": 1},
                    {"type": "reject", "node": "h-rd", "attempt": 1, "fence": 1, "reason": "accept_rejected"},
                    # Duplicate stale claims (attempt-only and fence-only) must not consume rework.
                    {"type": "claim", "node": "h-rd", "attempt": 1},
                    {"type": "claim", "node": "h-rd", "fence": 1},
                    # Single real re-claim for attempt 2.
                    {"type": "claim", "node": "h-rd", "attempt": 2, "fence": 2},
                    # Duplicate claim for attempt 2.
                    {"type": "claim", "node": "h-rd", "attempt": 2, "fence": 2},
                    # Late stale failed receipts (attempt-only and fence-only) must not arm rework for attempt 2.
                    {"type": "receipt", "node": "h-rd", "attempt": 1, "status": "failed", "exit_code": 1},
                    {"type": "receipt", "node": "h-rd", "fence": 1, "status": "failed", "exit_code": 1},
                    {"type": "receipt", "node": "h-rd", "attempt": 2, "fence": 2, "status": "completed", "exit_code": 0},
                    # Lease release + re-claim after stale receipts must not count as rework.
                    {"type": "release", "node": "h-rd", "attempt": 2, "fence": 2, "reason": "lease_expired_stopped"},
                    {"type": "claim", "node": "h-rd", "attempt": 3, "fence": 3},
                    # Duplicate claim with no real re-claim afterward must remain 0 rework rounds.
                    {"type": "handover", "node": "h-dup-att", "timestamp": 100},
                    {"type": "claim", "node": "h-dup-att", "attempt": 1},
                    {"type": "receipt", "node": "h-dup-att", "attempt": 1, "status": "failed", "exit_code": 1},
                    {"type": "claim", "node": "h-dup-att", "attempt": 1},
                    {"type": "handover", "node": "h-dup-fence", "timestamp": 100},
                    {"type": "claim", "node": "h-dup-fence", "fence": 1},
                    {"type": "receipt", "node": "h-dup-fence", "fence": 1, "status": "failed", "exit_code": 1},
                    {"type": "claim", "node": "h-dup-fence", "fence": 1},
                ]
            )
            by_id = {row["handover_id"]: row for row in export(state_dir)["handovers"]}
            self.assertEqual(by_id["h-rd"]["rework_rounds"], 1)
            self.assertEqual(by_id["h-dup-att"]["rework_rounds"], 0)
            self.assertEqual(by_id["h-dup-fence"]["rework_rounds"], 0)

    def test_negative_non_rework_events_never_increment_rework(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            Ledger(state_dir).append_many(
                [
                    {"type": "handover", "node": "h-nr", "timestamp": 100},
                    {"type": "claim", "node": "h-nr", "attempt": 1, "fence": 1},
                    {"type": "receipt", "node": "h-nr", "attempt": 1, "state": "before_submit_point", "status": "backpressure", "exit_code": 1},
                    {"type": "reject", "node": "h-nr", "reason": "infra_red", "status": "infra_retry"},
                    {"type": "release", "node": "h-nr", "attempt": 1, "fence": 1, "reason": "lease_expired_stopped"},
                    {"type": "claim", "node": "h-nr", "attempt": 2, "fence": 2},
                    # Terminal failure followed ONLY by heartbeat / write_ahead / before_submit_point (no real re-claim).
                    {"type": "receipt", "node": "h-nr", "attempt": 2, "fence": 2, "status": "failed", "exit_code": 1},
                    {"type": "claim", "node": "h-nr", "status": "heartbeat"},
                    {"type": "claim", "node": "h-nr", "status": "write_ahead"},
                    {"type": "receipt", "node": "h-nr", "attempt": 3, "state": "before_submit_point", "status": "backpressure"},
                ]
            )
            row = export(state_dir)["handovers"][0]
            self.assertEqual(row["rework_rounds"], 0)

    def test_negative_orphan_events_without_handover_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            Ledger(state_dir).append_many(
                [
                    {"type": "claim", "node": "orphan-1", "attempt": 1, "fence": 1},
                    {"type": "pr_opened", "node": "orphan-1", "repo": "owner/repo-a", "pr_number": 5, "timestamp": 200},
                    {"type": "merge", "node": "orphan-1", "repo": "owner/repo-a", "pr_number": 5, "status": "merged", "exit_code": 0, "timestamp": 300},
                ]
            )
            self.assertEqual(export(state_dir), {"handovers": [], "summary": {"merged": 0, "total": 0, "unverified": 0}})

    def test_negative_export_never_writes_to_state_dir_bytes_and_mtime_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            ledger = Ledger(state_dir)
            ledger.append_many(
                [
                    {"type": "handover", "node": "h-ro", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
                    {"type": "pr_opened", "node": "h-ro", "repo": "owner/repo-a", "pr_number": 7, "timestamp": "2026-12-09T10:02:00Z"},
                    {"type": "merge", "node": "h-ro", "repo": "owner/repo-a", "pr_number": 7, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:05:00Z"},
                ]
            )
            # Backdate mtimes explicitly so any write/touch would produce a clear mtime delta.
            past = 1700000000
            for name in os.listdir(state_dir):
                os.utime(os.path.join(state_dir, name), (past, past))
            os.utime(state_dir, (past, past))

            before = _snapshot_dir(state_dir)
            res = export(state_dir)
            js = export_json(state_dir)
            after = _snapshot_dir(state_dir)

            self.assertEqual(res["summary"]["merged"], 1)
            self.assertTrue(js.startswith("{"))
            self.assertEqual(before, after)

            # Remove lockfile and verify export neither recreates it nor modifies state_dir mtime.
            os.unlink(os.path.join(state_dir, "ledger.jsonl.lock"))
            os.utime(state_dir, (past, past))
            before_nolock = _snapshot_dir(state_dir)
            self.assertEqual(export(state_dir)["summary"]["merged"], 1)
            after_nolock = _snapshot_dir(state_dir)
            self.assertEqual(before_nolock, after_nolock)
            self.assertFalse(os.path.exists(os.path.join(state_dir, "ledger.jsonl.lock")))

            # Read-only directory and file permissions must succeed without error.
            ledger_path = os.path.join(state_dir, "ledger.jsonl")
            os.chmod(ledger_path, 0o444)
            os.chmod(state_dir, 0o555)
            try:
                self.assertEqual(export(state_dir)["summary"]["merged"], 1)
            finally:
                os.chmod(state_dir, 0o755)
                os.chmod(ledger_path, 0o644)

            # Read-only adapter structurally refuses writes.
            ro = _ReadOnlyLedger(state_dir)
            with self.assertRaises(LedgerError):
                ro.append({"type": "handover", "node": "h-bad"})
            with self.assertRaises(LedgerError):
                ro.append_many([{"type": "handover", "node": "h-bad"}])

    def test_negative_rejects_git_worktree_corrupt_jsonl_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = os.path.join(tmp, "repo")
            os.makedirs(repo_dir)
            subprocess.run(
                ["git", "init", "-q", repo_dir],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            nested = os.path.join(repo_dir, "state")
            with self.assertRaises(LedgerError):
                export(nested)
            self.assertFalse(os.path.exists(nested))

            corrupt_dir = os.path.join(tmp, "corrupt")
            os.makedirs(corrupt_dir)
            with open(os.path.join(corrupt_dir, "ledger.jsonl"), "w", encoding="utf-8") as fh:
                fh.write("{not valid json\n")
            with self.assertRaises(LedgerError):
                export(corrupt_dir)

            sym_dir = os.path.join(tmp, "sym")
            os.makedirs(sym_dir)
            target = os.path.join(tmp, "target.jsonl")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write('{"type":"handover","node":"h-sym"}\n')
            os.symlink(target, os.path.join(sym_dir, "ledger.jsonl"))
            with self.assertRaises(LedgerError):
                export(sym_dir)

            sym_lock_dir = os.path.join(tmp, "sym_lock")
            os.makedirs(sym_lock_dir)
            with open(os.path.join(sym_lock_dir, "ledger.jsonl"), "w", encoding="utf-8") as fh:
                fh.write('{"type":"handover","node":"h-1"}\n')
            os.symlink(target, os.path.join(sym_lock_dir, "ledger.jsonl.lock"))
            with self.assertRaises(LedgerError):
                export(sym_lock_dir)

    def test_export_never_emits_worktree_path_or_absolute_home_paths_and_tolerates_usage(self) -> None:
        home_wt = macos_home_path("synth-op", "orca", "workspaces", "demo", "wt-1")
        with tempfile.TemporaryDirectory() as state_dir:
            Ledger(state_dir).append_many(
                [
                    {"type": "handover", "node": "h-nopath", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
                    {"type": "claim", "node": "h-nopath", "attempt": 1, "fence": 1, "timestamp": "2026-12-09T10:01:00Z"},
                    {"type": "submit", "node": "h-nopath", "node_type": "implement", "attempt": 1, "fence": 1,
                     "worktree_path": home_wt, "timestamp": "2026-12-09T10:02:00Z"},
                    {"type": "receipt", "node": "h-nopath", "attempt": 1, "fence": 1, "status": "completed", "exit_code": 0,
                     "usage": {"input_tokens": 1200, "output_tokens": 300, "cost_usd": 0.015, "duration_s": 180.0, "source": "worker_report"},
                     "timestamp": "2026-12-09T10:05:00Z"},
                    {"type": "submit", "node": "h-nopath", "node_type": "review", "attempt": 1, "fence": 2,
                     "worktree_handle": "wt_0123456789abcdef", "timestamp": "2026-12-09T10:06:00Z"},
                    {"type": "receipt", "node": "h-nopath", "attempt": 1, "fence": 2, "status": "completed", "exit_code": 0,
                     "usage": {"duration_s": 60.0, "source": "unavailable"}, "timestamp": "2026-12-09T10:07:00Z"},
                    {"type": "pr_opened", "node": "h-nopath", "repo": "owner/repo-a", "pr_number": 55, "timestamp": "2026-12-09T10:08:00Z"},
                    {"type": "merge", "node": "h-nopath", "repo": "owner/repo-a", "pr_number": 55, "status": "merged", "exit_code": 0,
                     "timestamp": "2026-12-09T10:10:00Z"},
                ]
            )
            exported_text = export_json(state_dir)
            exported_doc = export(state_dir)
            self.assertEqual(exported_doc["summary"], {"merged": 1, "total": 1, "unverified": 0})
            self.assertNotIn("worktree_path", exported_text)
            for forbidden in (macos_home_prefix(), linux_home_prefix(), "/" + "pri" + "vate/", "/" + "va" + "r/", "~/"):
                self.assertNotIn(forbidden, exported_text)

    def test_sanitize_drops_worktree_path_and_abs_paths_for_every_event_type_and_old_ledgers(self) -> None:
        users_root = macos_home_path("synth-op")
        home_root = linux_home_path("synth-op")
        var_root = "/" + "va" + "r/folders/ab/cd"
        win_path = windows_home_path("synth-op", "wt")
        unc_path = "\\\\fileserver\\share\\wt"
        all_types = sorted(EVENT_TYPES) + ["legacy_step"]
        with tempfile.TemporaryDirectory() as raw_dir:
            state_dir = os.path.realpath(raw_dir)
            raw_events = []
            for idx, etype in enumerate(all_types):
                raw_events.append(
                    {
                        "type": etype,
                        "node": f"n-{idx}",
                        "repo": "owner/repo-a",
                        "worktree_path": f"{users_root}/wt-{idx}" if idx % 2 == 0 else "relative/wt",
                        "worktree_handle": "wt_0123456789abcdef",
                        "report_path": f"{users_root}/report-{idx}.md",
                        "rel_report": f"reports/n-{idx}.md",
                        "local_dir": "/opt/workro/ws",
                        "win_path": win_path,
                        "unc_path": unc_path,
                        "tilde_path": "~/work/repo",
                        "file_uri": f"file://{home_root}/repo",
                        "embedded": f"workspace=demo::{users_root}/wt-{idx}",
                        "url": "https://example.com/users/1",
                        "usage": {
                            "duration_s": 12.5,
                            "source": "worker_report",
                            "worktree_path": f"{home_root}/wt",
                            "log_path": f"{var_root}/worker.log",
                        },
                        "acceptance": ["unit tests", "/tmp/local-script.sh"],
                        "excluded": [{"cand": "lane-a", "reason": "quota", "worktree_path": "/tmp/ex"}],
                    }
                )
            with open(os.path.join(state_dir, "ledger.jsonl"), "w", encoding="utf-8") as fh:
                for ev in raw_events:
                    fh.write(json.dumps(ev, separators=(",", ":")) + "\n")

            # Internal ledger read must remain untouched and still see worktree_path.
            internal_events = Ledger(state_dir).read_events()
            self.assertEqual(len(internal_events), len(all_types))
            self.assertTrue(all("worktree_path" in ev for ev in internal_events))

            # Export reader drops worktree_path and every absolute filesystem path field across all event types.
            _, sanitized = _read_ledger_events(state_dir)
            self.assertEqual(len(sanitized), len(all_types))
            serialized = json.dumps(sanitized, sort_keys=True)
            self.assertNotIn("worktree_path", serialized)
            for forbidden in (
                users_root,
                home_root,
                var_root,
                "/opt/workro",
                "/tmp/local-script.sh",
                "/tmp/ex",
                "C:\\\\",
                "\\\\\\\\fileserver",
                "~/work",
                "file://",
            ):
                self.assertNotIn(forbidden, serialized)
            for idx, ev in enumerate(sanitized):
                self.assertEqual(ev["type"], all_types[idx])
                self.assertEqual(ev["repo"], "owner/repo-a")
                self.assertEqual(ev["worktree_handle"], "wt_0123456789abcdef")
                self.assertEqual(ev["rel_report"], f"reports/n-{idx}.md")
                self.assertEqual(ev["url"], _allow_list_placeholder("https://example.com/users/1"))
                self.assertEqual(ev["usage"], {"duration_s": 12.5, "source": "worker_report"})
                self.assertEqual(ev["acceptance"], [_allow_list_placeholder("unit tests")])
                self.assertEqual(ev["excluded"], [{"cand": "lane-a", "reason": "quota"}])

    def test_old_ledger_abs_path_handover_identifiers_and_split_nodes_never_leak(self) -> None:
        users_wt = macos_home_path("synth-op", "work")
        home_wt = linux_home_path("synth-op", "work")
        priv_wt = "/" + "pri" + "vate/" + "va" + "r/folders/xx"
        win_wt = windows_home_path("synth-op", "win-task")
        with tempfile.TemporaryDirectory() as raw_dir:
            state_dir = os.path.realpath(raw_dir)
            split_payload = json.dumps(
                [{"id": f"{users_wt}/bad-split-node", "graph": f"{home_wt}/bad-split-graph"}, {"id": "n-good"}],
                separators=(",", ":"),
            ).encode("utf-8")
            split_sha = hashlib.sha256(split_payload).hexdigest()
            split_dir = os.path.join(state_dir, "handover-splits")
            os.makedirs(split_dir, exist_ok=True)
            with open(os.path.join(split_dir, hashlib.sha256(b"h-json-safe").hexdigest() + ".json"), "wb") as fh:
                fh.write(split_payload)

            old_events = [
                # Absolute path as sole node id -> dropped, never emitted as handover_id.
                {"type": "handover", "node": f"{users_wt}/abs-only", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
                # Absolute path in node, safe fallback in graph -> falls back to safe graph id.
                {
                    "type": "handover",
                    "node": f"{home_wt}/old-node",
                    "graph": "h-safe-fallback",
                    "repo": "owner/repo-a",
                    "worktree_path": f"{users_wt}/wt-ho",
                    "timestamp": "2026-12-09T10:00:00Z",
                },
                {
                    "type": "pr_opened",
                    "graph": "h-safe-fallback",
                    "repo": "owner/repo-a",
                    "pr_number": 19,
                    "worktree_path": f"{users_wt}/wt-pr",
                    "timestamp": "2026-12-09T10:05:00Z",
                },
                {
                    "type": "merge",
                    "graph": "h-safe-fallback",
                    "repo": "owner/repo-a",
                    "pr_number": 19,
                    "status": "merged",
                    "exit_code": 0,
                    "timestamp": "2026-12-09T10:15:00Z",
                },
                # Absolute path in plain graph, JSON graph item_ref, Windows path, tilde path, file URI, embedded path.
                {"type": "handover", "graph": f"{priv_wt}/g-abs", "timestamp": "2026-12-09T10:00:00Z"},
                {"type": "handover", "graph": json.dumps({"item_ref": f"{users_wt}/item-abs", "kind": "implement"}), "timestamp": "2026-12-09T10:00:00Z"},
                {"type": "handover", "node": win_wt, "timestamp": "2026-12-09T10:00:00Z"},
                {"type": "handover", "node": "~/local/tilde-task", "timestamp": "2026-12-09T10:00:00Z"},
                {"type": "handover", "node": "file:///tmp/uri-task", "timestamp": "2026-12-09T10:00:00Z"},
                {"type": "handover", "node": f"ws=demo::{users_wt}/embed", "timestamp": "2026-12-09T10:00:00Z"},
                # JSON graph carrying both safe item_ref and worktree_path -> worktree_path stripped, item_ref preserved.
                {
                    "type": "handover",
                    "graph": json.dumps({"item_ref": "h-json-safe", "worktree_path": f"{users_wt}/wt-json", "kind": "implement"}),
                    "split_sha256": split_sha,
                    "timestamp": "2026-12-09T10:00:00Z",
                },
                {"type": "claim", "node": "n-good", "attempt": 1, "fence": 1},
                {"type": "receipt", "node": "n-good", "attempt": 1, "fence": 1, "status": "failed", "exit_code": 1},
                {"type": "claim", "node": "n-good", "attempt": 2, "fence": 2},
            ]
            with open(os.path.join(state_dir, "ledger.jsonl"), "w", encoding="utf-8") as fh:
                for ev in old_events:
                    fh.write(json.dumps(ev, separators=(",", ":")) + "\n")

            doc = export(state_dir)
            text = export_json(state_dir)
            by_id = {row["handover_id"]: row for row in doc["handovers"]}
            self.assertEqual(sorted(by_id), ["h-json-safe", "h-safe-fallback"])
            self.assertEqual(by_id["h-safe-fallback"]["status"], "merged")
            self.assertEqual(by_id["h-safe-fallback"]["elapsed_handover_to_merge_s"], 900.0)
            self.assertEqual(by_id["h-json-safe"]["rework_rounds"], 1)
            self.assertNotIn("worktree_path", text)
            for forbidden in (macos_home_prefix(), linux_home_prefix(), "/" + "pri" + "vate/", "/" + "va" + "r/", "C:\\\\", "~/", "file://"):
                self.assertNotIn(forbidden, text)

    def test_internal_ledger_still_records_and_reads_worktree_path_while_export_drops_it(self) -> None:
        wt_path = macos_home_path("synth-op", "orca", "workspaces", "demo", "wt-internal")
        with tempfile.TemporaryDirectory() as raw_dir:
            state_dir = os.path.realpath(raw_dir)
            ledger = Ledger(state_dir)
            ledger.append_many(
                [
                    {"type": "handover", "node": "h-int", "repo": "owner/repo-a", "timestamp": "2026-12-09T10:00:00Z"},
                    {
                        "type": "submit",
                        "node": "h-int",
                        "node_type": "implement",
                        "attempt": 1,
                        "fence": 1,
                        "worktree_path": wt_path,
                        "timestamp": "2026-12-09T10:01:00Z",
                    },
                ]
            )
            internal_submit = [ev for ev in ledger.read_events() if ev.get("type") == "submit"][0]
            self.assertEqual(internal_submit["worktree_path"], wt_path)
            _, export_events = _read_ledger_events(state_dir)
            export_submit = [ev for ev in export_events if ev.get("type") == "submit"][0]
            self.assertNotIn("worktree_path", export_submit)
            self.assertNotIn(wt_path, export_json(state_dir))

    def test_export_never_emits_ask_lines_text_paths_hosts_or_emails(self) -> None:
        ask_path = macos_home_path("synth-op", "repo", "src", "workro", "cli.py")
        ask_host = tailnet_host("ask-box", "tail7")
        ask_email = mail_address("ask-op", "example.invalid")
        ask_sentinel = "ASK-SENTINEL-BLOCKED-OUTSIDE-ALLOWED-FILES"
        ask_lines = [
            f"{ask_sentinel}: need edit to src/workro/cli.py ({ask_path})",
            f"Contact {ask_email} on {ask_host}",
        ]
        with tempfile.TemporaryDirectory() as raw_dir:
            state_dir = os.path.realpath(raw_dir)
            ledger = Ledger(state_dir)
            ledger.append_many(
                [
                    {"type": "handover", "node": "h-ask", "repo": "owner/repo-a", "timestamp": "2026-12-10T10:00:00Z"},
                    {"type": "claim", "node": "h-ask", "attempt": 1, "fence": 1, "timestamp": "2026-12-10T10:01:00Z"},
                    {"type": "submit", "node": "h-ask", "attempt": 1, "fence": 1, "status": "submitted", "timestamp": "2026-12-10T10:02:00Z"},
                    {
                        "type": "receipt",
                        "node": "h-ask",
                        "attempt": 1,
                        "fence": 1,
                        "status": "backpressure",
                        "state": "retryable_failed",
                        "exit_code": 20,
                        "reason": "needs_human",
                        "ask_lines": ask_lines,
                        "timestamp": "2026-12-10T10:05:00Z",
                    },
                ]
            )
            internal_rcpt = [ev for ev in ledger.read_events() if ev.get("type") == "receipt"][0]
            self.assertEqual(internal_rcpt["ask_lines"], ask_lines)

            _, export_events = _read_ledger_events(state_dir)
            export_rcpt = [ev for ev in export_events if ev.get("type") == "receipt"][0]
            self.assertNotIn("ask_lines", export_rcpt)

            exported_doc = export(state_dir)
            exported_text = export_json(state_dir)
            self.assertEqual(exported_doc["summary"], {"merged": 0, "total": 1, "unverified": 1})
            self.assertEqual(exported_doc["handovers"][0]["rework_rounds"], 0)
            for forbidden in ("ask_lines", ask_sentinel, ask_path, ask_host, ask_email, "src/workro/cli.py"):
                self.assertNotIn(forbidden, exported_text)
                self.assertNotIn(forbidden, json.dumps(export_events, sort_keys=True))

            repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            env = dict(os.environ, PYTHONPATH=os.path.join(repo_root, "src"), HOME=state_dir, TMPDIR=state_dir)
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "workro", "--state-dir", state_dir, "export"],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            for forbidden in ("ask_lines", ask_sentinel, ask_path, ask_host, ask_email):
                self.assertNotIn(forbidden, proc.stdout)
                self.assertNotIn(forbidden, proc.stderr)

    def test_export_never_emits_review_findings(self) -> None:
        finding_path = macos_home_path("synth-op", "repo", "src", "workro", "cursor_cloud.py")
        finding_host = tailnet_host("rev-box", "tail7")
        finding_email = mail_address("rev-op", "example.invalid")
        finding_sentinel = "FINDING-SENTINEL-LOCAL-LEDGER-ONLY"
        findings = [
            f"{finding_sentinel}: race in cursor_cloud.py ({finding_path})",
            f"Notify {finding_email} at {finding_host}",
        ]
        with tempfile.TemporaryDirectory() as raw_dir:
            state_dir = os.path.realpath(raw_dir)
            ledger = Ledger(state_dir)
            ledger.append_many(
                [
                    {"type": "handover", "node": "h-rev", "repo": "owner/repo-a", "timestamp": "2026-12-10T10:00:00Z"},
                    {"type": "claim", "node": "h-rev", "attempt": 1, "fence": 1, "timestamp": "2026-12-10T10:01:00Z"},
                    {
                        "type": "submit",
                        "node": "h-rev",
                        "node_type": "review",
                        "attempt": 1,
                        "fence": 1,
                        "status": "submitted",
                        "branch": "cursor/rv-h-rev-0123456789abcdef01234567",
                        "review_nonce": "0123456789abcdef01234567",
                        "receipt_sha": "a" * 40,
                        "dispatched_agent_id": "bc_rev_1",
                        "review_verdict_file": "REVIEW_VERDICT.txt",
                        "expires_at": 1700001800.0,
                        "timestamp": "2026-12-10T10:02:00Z",
                    },
                    {
                        "type": "receipt",
                        "node": "h-rev",
                        "node_type": "review",
                        "attempt": 1,
                        "fence": 1,
                        "status": "completed",
                        "state": "completed",
                        "exit_code": 0,
                        "reason": "review_rejected",
                        "review_verdict": "reject",
                        "review_findings": findings,
                        "timestamp": "2026-12-10T10:05:00Z",
                    },
                ]
            )
            internal_rcpt = [ev for ev in ledger.read_events() if ev.get("type") == "receipt"][0]
            self.assertEqual(internal_rcpt["review_findings"], findings)

            _, export_events = _read_ledger_events(state_dir)
            export_sub = [ev for ev in export_events if ev.get("type") == "submit"][0]
            export_rcpt = [ev for ev in export_events if ev.get("type") == "receipt"][0]
            for dropped_key in ("review_nonce", "receipt_sha", "dispatched_agent_id", "review_verdict_file", "review_verdict", "review_findings"):
                self.assertNotIn(dropped_key, export_sub)
                self.assertNotIn(dropped_key, export_rcpt)

            exported_text = export_json(state_dir)
            self.assertNotIn("0123456789abcdef01234567", exported_text)
            for forbidden in (
                "review_nonce",
                "receipt_sha",
                "dispatched_agent_id",
                "review_verdict_file",
                "review_verdict",
                "review_findings",
                "REVIEW_VERDICT.txt",
                "bc_rev_1",
                "a" * 40,
                finding_sentinel,
                finding_path,
                finding_host,
                finding_email,
            ):
                self.assertNotIn(forbidden, exported_text)
                self.assertNotIn(forbidden, json.dumps(export_events, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
