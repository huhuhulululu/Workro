"""Unit tests for Stage 1 standalone cross-run shadow index (workro.run_index)."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from typing import Any, Dict, List

from tests import synthetic_shapes
from workro import exec_local, ledger, run_index

_REPO_ROOT = os.path.realpath(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_SRC_DIR = os.path.join(_REPO_ROOT, "src")

_SHA_A = "1" * 40
_SHA_B = "2" * 40
_SHA_C = "3" * 40
_SHA_D = "4" * 40
_SHA_E = "5" * 40
_SHA_F = "6" * 40


def _write_jsonl(path: str, lines: List[bytes]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        for raw in lines:
            fh.write(raw)


def _event_line(ev: Dict[str, Any]) -> bytes:
    return (json.dumps(ev, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")


def _snapshot_index(index_path: str) -> Dict[str, Any]:
    return {
        "events": run_index.query_events(index_path),
        "skipped": run_index.query_skipped_lines(index_path),
        "verified_commits": run_index.query_verified_commits(index_path),
        "verified_commits_with_remote": run_index.query_verified_commits(
            index_path, include_unattested_remote_receipts=True
        ),
        "merges": run_index.query_merges(index_path),
        "summaries": run_index.query_run_summaries(index_path),
    }


def _dump_db_bytes(index_path: str) -> bytes:
    # Checkpoint WAL first so every committed byte is visible in the main DB file too.
    conn = sqlite3.connect(index_path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    chunks = []
    for suffix in ("", "-wal", "-shm"):
        p = index_path + suffix
        if os.path.exists(p):
            with open(p, "rb") as fh:
                chunks.append(fh.read())
    return b"".join(chunks)


class TestRunIndex(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_ctx = tempfile.TemporaryDirectory()
        self.tmp_root = os.path.realpath(self._tmp_ctx.name)
        self.home_dir = os.path.join(self.tmp_root, "home")
        os.makedirs(self.home_dir, exist_ok=True)
        self.index_path = os.path.join(self.tmp_root, "index", "cross_run.sqlite3")
        self._orig_hook = run_index._TEST_HOOK
        run_index._TEST_HOOK = None

    def tearDown(self) -> None:
        run_index._TEST_HOOK = self._orig_hook
        # Restore writable permissions on any read-only dirs before cleanup.
        for dirpath, dirnames, filenames in os.walk(self.tmp_root):
            try:
                os.chmod(dirpath, 0o700)
            except OSError:
                pass
            for name in filenames:
                try:
                    os.chmod(os.path.join(dirpath, name), 0o600)
                except OSError:
                    pass
        self._tmp_ctx.cleanup()

    def _build_multi_run_fixture(self) -> Dict[str, str]:
        run_local = os.path.join(self.tmp_root, "runs", "run-local-alpha")
        run_remote = os.path.join(self.tmp_root, "runs", "run-remote-beta")
        run_merge = os.path.join(self.tmp_root, "runs", "run-merge-gamma")

        # Run 1: Local run with non-projected events + submit + local receipt + worker_release + failed release
        local_events = [
            {
                "type": "handover",
                "node": "h-1",
                "repo": "acme/widget",
                "graph": '{"item_ref":"h-1"}',
                "acceptance": ["pytest -q"],
                "timestamp": 1700000000.0,
            },
            {
                "type": "claim",
                "node": "n-impl-1",
                "attempt": 1,
                "fence": 1,
                "status": "claimed",
                "timestamp": 1700000010.0,
            },
            {
                "type": "route",
                "node": "n-impl-1",
                "placement": "local",
                "lane": exec_local.LANE_IMPLEMENT,
                "excluded": [{"cand": "other", "reason": "busy"}],
                "timestamp": 1700000015.0,
            },
            {
                "type": "submit",
                "node": "n-impl-1",
                "repo": "acme/widget",
                "node_type": "implement",
                "attempt": 1,
                "fence": 1,
                "timestamp": 1700000020.0,
                "placement": exec_local.LANE_IMPLEMENT,  # exec_local writes lane into placement
                "agent": "codex",
                "model": "gpt-5",
                "launch_model": "gpt-5-codex",
                "effort": "high",
                "family": "openai",
                "risk": "normal",
                "branch": "workro/n-impl-1",
                "sha": _SHA_A,
                "commit": _SHA_B,  # unverified submit commit must NEVER appear in verified commits
                "status": "submitted",
                "state": "submitted",
                # Non-whitelisted fields that must be stripped silently:
                "worktree_path": synthetic_shapes.macos_home_path("synth-op", "wt-secret-1"),
                "report_path": "reports/n-impl-1.md",
                "reason": "free-text-submit-reason-secret",
                "account": "acct-alpha",
                "sample_ref": "disp-101",
                "graph": "graph-secret-1",
                "acceptance": ["echo secret-accept"],
            },
            {
                "type": "receipt",
                "node": "n-impl-1",
                "repo": "acme/widget",
                "node_type": "implement",
                "attempt": 1,
                "fence": 1,
                "timestamp": "2023-11-14T22:15:00Z",
                "placement": exec_local.LANE_IMPLEMENT,
                "agent": "codex",
                "model": "gpt-5",
                "launch_model": "gpt-5-codex",
                "effort": "high",
                "family": "openai",
                "risk": "normal",
                "branch": "workro/n-impl-1",
                "sha": _SHA_A,
                "commit": _SHA_B,
                "status": "completed",
                "state": "completed",
                "exit_code": 0,
                "usage": {
                    "input_tokens": 1200,
                    "output_tokens": 450,
                    "cost_usd": 0.125,
                    "duration_s": 42.5,
                    "source": "worker_report_free_text_must_drop",
                },
                "report_path": "reports/n-impl-1-receipt.md",
                "reason": "completed-free-text",
                "account": "acct-alpha",
            },
            {
                "type": "worker_release",
                "node": "n-impl-1",
                "repo": "acme/widget",
                "node_type": "implement",
                "attempt": 1,
                "fence": 1,
                "timestamp": 1700000110.0,
                "placement": exec_local.LANE_IMPLEMENT,
                "status": "released",
                "state": "released",
                "exit_code": 0,
                "account": "acct-alpha",
            },
            {
                "type": "worker_release",
                "node": "n-impl-2",
                "repo": "acme/widget",
                "node_type": "implement",
                "attempt": 1,
                "fence": 2,
                "timestamp": 1700000120.0,
                "placement": exec_local.LANE_AUDIT,
                "status": "release_failed",
                "state": "release_failed",
                "exit_code": 1,
                "reason": "stop_failed_free_text",
            },
            {
                "type": "unknown_submitted",
                "node": "n-impl-2",
                "repo": "acme/widget",
                "node_type": "implement",
                "attempt": 1,
                "fence": 2,
                "timestamp": 1700000125.0,
                "placement": exec_local.LANE_AUDIT,
                "status": "unknown_submitted",
                "state": "unknown_submitted",
                "exit_code": 1,
                "reason": "worker_release_failed_after_stop",
            },
            {
                "type": "accept",
                "node": "n-impl-1",
                "status": "accepted",
                "timestamp": 1700000130.0,
            },
        ]
        _write_jsonl(
            os.path.join(run_local, "ledger.jsonl"),
            [_event_line(ev) for ev in local_events],
        )

        # Run 2: Remote run with explicit placement & lane + unattested remote receipt + failed receipt
        remote_events = [
            {
                "type": "submit",
                "node": "n-rem-1",
                "repo": "acme/engine",
                "node_type": "implement",
                "attempt": 1,
                "fence": 1,
                "timestamp": 1700000200.0,
                "placement": "remote-a",
                "lane": "remote-a-codex",
                "agent": "codex",
                "model": "gpt-5",
                "family": "openai",
                "branch": "workro/n-rem-1",
                "sha": _SHA_C,
                "status": "submitted",
                "state": "submitted",
                "sample_ref": "rem-disp-99",
            },
            {
                "type": "receipt",
                "node": "n-rem-1",
                "repo": "acme/engine",
                "node_type": "implement",
                "attempt": 1,
                "fence": 1,
                "timestamp": 1700000260.0,
                "placement": "remote-a",
                "lane": "remote-a-codex",
                "agent": "codex",
                "model": "gpt-5",
                "family": "openai",
                "branch": "workro/n-rem-1",
                "sha": _SHA_C,
                "commit": _SHA_D,
                "status": "completed",
                "state": "completed",
                "exit_code": 0,
                "usage": {
                    "input_tokens": 500,
                    "output_tokens": 200,
                    "cost_usd": 0.05,
                    "duration_s": 60.0,
                    "source": "remote_script",
                },
            },
            {
                "type": "receipt",
                "node": "n-rem-2",
                "repo": "acme/engine",
                "node_type": "implement",
                "attempt": 1,
                "fence": 2,
                "timestamp": 1700000270.0,
                "placement": "local",
                "status": "failed",
                "state": "failed",
                "exit_code": 1,
                "commit": _SHA_E,  # failed receipt must NEVER be returned as verified commit
            },
        ]
        _write_jsonl(
            os.path.join(run_remote, "ledger.jsonl"),
            [_event_line(ev) for ev in remote_events],
        )

        # Run 3: PR opened + successful merge + rejected merge
        merge_events = [
            {
                "type": "pr_opened",
                "node": "n-impl-1",
                "repo": "acme/widget",
                "node_type": "implement",
                "timestamp": 1700000300.0,
                "branch": "workro/n-impl-1",
                "sha": _SHA_B,
                "commit": _SHA_A,
                "pr_number": 42,
                "status": "opened",
            },
            {
                "type": "merge",
                "node": "n-impl-1",
                "repo": "acme/widget",
                "node_type": "merge",
                "timestamp": 1700000360.0,
                "branch": "workro/n-impl-1",
                "sha": _SHA_B,
                "commit": _SHA_F,
                "pr_number": 42,
                "risk": "small",
                "status": "merged",
                "exit_code": 0,
            },
            {
                "type": "merge",
                "node": "n-impl-2",
                "repo": "acme/widget",
                "node_type": "merge",
                "timestamp": 1700000380.0,
                "branch": "workro/n-impl-2",
                "sha": _SHA_B,
                "commit": _SHA_E,
                "pr_number": 43,
                "risk": "high",
                "status": "skipped",
                "reason": "auto_merge_not_eligible:extension",
            },
        ]
        _write_jsonl(
            os.path.join(run_merge, "ledger.jsonl"),
            [_event_line(ev) for ev in merge_events],
        )

        return {"local": run_local, "remote": run_remote, "merge": run_merge}

    def test_whitelist_imported_from_ledger_and_multi_run_projection(self) -> None:
        # Whitelists are derived directly from workro.ledger rather than copied.
        self.assertTrue(run_index.PROJECTED_EVENT_TYPES <= ledger.EVENT_TYPES)
        self.assertEqual(
            run_index.PROJECTED_EVENT_TYPES,
            frozenset({"submit", "receipt", "unknown_submitted", "pr_opened", "merge", "worker_release"}),
        )
        self.assertTrue(run_index.PROJECTED_FIELDS <= ledger.ALLOWED_KEYS)
        self.assertNotIn("source", run_index.PROJECTED_USAGE_FIELDS)
        self.assertEqual(
            run_index.PROJECTED_USAGE_FIELDS,
            frozenset(k for k in ledger._USAGE_SCHEMA if k != "source"),
        )

        fixture = self._build_multi_run_fixture()
        dirs = [fixture["local"], fixture["remote"], fixture["merge"]]
        # Make state directories read-only (0o500) to prove update_index NEVER writes into them.
        before_listings = {d: sorted(os.listdir(d)) for d in dirs}
        for d in dirs:
            os.chmod(d, 0o500)

        res = run_index.update_index(self.index_path, dirs)
        self.assertEqual(res["mode"], "update")
        self.assertEqual(res["sources_scanned"], 3)
        self.assertEqual(res["events_inserted"], 11)  # 5 local + 3 remote + 3 merge
        self.assertEqual(res["lines_skipped"], 0)

        # State directories untouched (no lock files or sidecars created).
        for d in dirs:
            self.assertEqual(sorted(os.listdir(d)), before_listings[d])

        # SQLite WAL mode and 0o600 permissions.
        self.assertEqual(stat.S_IMODE(os.lstat(self.index_path).st_mode), 0o600)
        conn = sqlite3.connect(self.index_path)
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")
        finally:
            conn.close()

        # Verify event types projected (handover/claim/route/accept excluded).
        events = run_index.query_events(self.index_path)
        self.assertEqual(len(events), 11)
        self.assertTrue(all(ev["type"] in run_index.PROJECTED_EVENT_TYPES for ev in events))

        # Placement/lane normalization (Round 2 LOW 2):
        local_rid = run_index.derive_run_id(fixture["local"])
        remote_rid = run_index.derive_run_id(fixture["remote"])
        merge_rid = run_index.derive_run_id(fixture["merge"])

        local_sub = run_index.query_events(self.index_path, run_id=local_rid, event_type="submit")[0]
        self.assertEqual(local_sub["placement"], "local")
        self.assertEqual(local_sub["lane"], exec_local.LANE_IMPLEMENT)

        remote_sub = run_index.query_events(self.index_path, run_id=remote_rid, event_type="submit")[0]
        self.assertEqual(remote_sub["placement"], "remote-a")
        self.assertEqual(remote_sub["lane"], "remote-a-codex")

        # Verified commits guard (Round 1 HIGH 3 + Round 2 MEDIUM 5):
        # Default excludes submit.commit, failed receipt, unmerged merge, AND unattested remote receipt.
        verified = run_index.query_verified_commits(self.index_path)
        self.assertEqual(
            [(v["provenance"], v["commit"], v["repo"]) for v in verified],
            [
                ("local_receipt", _SHA_B, "acme/widget"),
                ("merge", _SHA_F, "acme/widget"),
            ],
        )
        # Opt-in includes unattested remote receipt tagged explicitly.
        verified_all = run_index.query_verified_commits(
            self.index_path, include_unattested_remote_receipts=True
        )
        self.assertEqual(
            [(v["provenance"], v["commit"]) for v in verified_all],
            [
                ("local_receipt", _SHA_B),
                ("remote_receipt_unattested", _SHA_D),
                ("merge", _SHA_F),
            ],
        )
        # Filters on verified commits.
        self.assertEqual(
            len(run_index.query_verified_commits(self.index_path, repo="acme/engine")),
            0,
        )
        self.assertEqual(
            len(
                run_index.query_verified_commits(
                    self.index_path, repo="acme/engine", include_unattested_remote_receipts=True
                )
            ),
            1,
        )

        # Merge query helper & merged_only filter.
        all_merges = run_index.query_merges(self.index_path)
        self.assertEqual(len(all_merges), 2)
        only_merged = run_index.query_merges(self.index_path, merged_only=True)
        self.assertEqual(len(only_merged), 1)
        self.assertEqual(only_merged[0]["commit"], _SHA_F)
        self.assertEqual(only_merged[0]["pr_number"], 42)

        # Per-run summaries.
        summaries = {s["run_id"]: s for s in run_index.query_run_summaries(self.index_path)}
        self.assertEqual(set(summaries.keys()), {local_rid, remote_rid, merge_rid})
        self.assertEqual(summaries[local_rid]["total_events"], 5)
        self.assertEqual(summaries[local_rid]["verified_commit_count"], 1)
        self.assertEqual(summaries[local_rid]["worker_releases"]["released"], 1)
        self.assertEqual(summaries[local_rid]["worker_releases"]["release_failed"], 1)
        self.assertEqual(summaries[local_rid]["usage"]["input_tokens"], 1200)
        self.assertEqual(summaries[local_rid]["usage"]["output_tokens"], 450)
        self.assertAlmostEqual(summaries[local_rid]["usage"]["cost_usd"], 0.125)
        self.assertEqual(summaries[merge_rid]["merge_count"], 1)
        self.assertEqual(summaries[merge_rid]["pr_opened_count"], 1)
        self.assertEqual(summaries[remote_rid]["verified_commit_count"], 0)

        # Incremental update: re-running with no changes inserts 0 new events; appending 1 adds 1.
        noop = run_index.update_index(self.index_path, dirs)
        self.assertEqual(noop["events_inserted"], 0)
        os.chmod(fixture["merge"], 0o700)
        with open(os.path.join(fixture["merge"], "ledger.jsonl"), "ab") as fh:
            fh.write(
                _event_line(
                    {
                        "type": "pr_opened",
                        "node": "n-impl-3",
                        "repo": "acme/widget",
                        "pr_number": 99,
                        "status": "opened",
                        "timestamp": 1700000400.0,
                    }
                )
            )
        inc = run_index.update_index(self.index_path, dirs)
        self.assertEqual(inc["events_inserted"], 1)
        self.assertEqual(len(run_index.query_events(self.index_path)), 12)

    def test_non_whitelisted_fields_and_privacy_never_appear_in_index(self) -> None:
        fixture = self._build_multi_run_fixture()
        run_tainted = os.path.join(self.tmp_root, "runs", "run-tainted")

        # Synthetic sensitive shapes from tests/synthetic_shapes.py + short assembled tokens.
        synth_home = synthetic_shapes.macos_home_path("synth-op", "repo", "wt")
        synth_mail = synthetic_shapes.mail_address("synth-op", "example.invalid")
        synth_tailnet = synthetic_shapes.tailnet_host("box", "tail7")
        synth_priv_host = synthetic_shapes.private_host("worker01", "internal")
        synth_priv_ip = synthetic_shapes.private_ipv4(10, 20, 30, 40)
        synth_sk = "sk" + "-test-token-12345"
        synth_gh = "gh" + "p_testtoken12345"

        tainted_events = [
            # Valid event carrying non-whitelisted fields (must be stripped, NOT stored)
            {
                "type": "submit",
                "node": "n-clean-1",
                "repo": "acme/widget",
                "attempt": 1,
                "fence": 1,
                "timestamp": 1700001000.0,
                "worktree_path": synth_home,
                "report_path": "reports/non-whitelisted.txt",
                "reason": "NON_WHITELISTED_REASON_MARKER",
                "account": "NON_WHITELISTED_ACCOUNT_MARKER",
                "sample_ref": "NON_WHITELISTED_SAMPLE_REF_MARKER",
                "review_plan": "NON_WHITELISTED_REVIEW_PLAN",
                "graph": "NON_WHITELISTED_GRAPH",
                "custom_secret_field": "NON_WHITELISTED_CUSTOM_VALUE",
                "usage": {
                    "input_tokens": 10,
                    "source": "NON_WHITELISTED_USAGE_SOURCE",
                },
            },
            # Tainted whitelisted fields (MUST be rejected/skipped, values NEVER stored)
            {"type": "submit", "node": synth_sk, "timestamp": 1700001001.0},
            {"type": "submit", "node": synth_gh, "timestamp": 1700001002.0},
            {"type": "submit", "node": synth_mail, "timestamp": 1700001003.0},
            {"type": "submit", "node": synth_home, "timestamp": 1700001004.0},
            {"type": "submit", "node": synth_tailnet, "timestamp": 1700001005.0},
            {"type": "submit", "node": synth_priv_host, "timestamp": 1700001006.0},
            {"type": "submit", "node": synth_priv_ip, "timestamp": 1700001007.0},
            {"type": "submit", "node": "https://example.invalid/x", "timestamp": 1700001008.0},
            # Round 2 MEDIUM 3: strict format checks for repo, branch, sha, commit, launch_model
            {"type": "submit", "node": "n-bad-repo", "repo": "not-a-valid-repo", "timestamp": 1700001009.0},
            {"type": "submit", "node": "n-bad-branch", "branch": "bad..branch", "timestamp": 1700001010.0},
            {"type": "submit", "node": "n-bad-sha", "sha": "not-hex-sha", "timestamp": 1700001011.0},
            {"type": "submit", "node": "n-zero-commit", "commit": "0" * 40, "timestamp": 1700001012.0},
            {
                "type": "submit",
                "node": "n-bad-launch",
                "model": "gpt-5",
                "launch_model": "auto",
                "timestamp": 1700001013.0,
            },
            {"type": "submit", "node": "n-bad-usage", "usage": {"input_tokens": -1}, "timestamp": 1700001014.0},
        ]
        _write_jsonl(
            os.path.join(run_tainted, "ledger.jsonl"),
            [_event_line(ev) for ev in tainted_events],
        )

        dirs = [fixture["local"], run_tainted]
        res = run_index.update_index(self.index_path, dirs)
        self.assertEqual(res["lines_skipped"], 14)

        # Verify no non-whitelisted keys exist in projected events or SQLite schema.
        forbidden_keys = {
            "worktree_path",
            "report_path",
            "state_dir",
            "reason",
            "account",
            "sample_ref",
            "acceptance",
            "graph",
            "excluded",
            "review_plan",
            "ask_lines",
            "review_findings",
            "custom_secret_field",
        }
        conn = sqlite3.connect(self.index_path)
        try:
            event_cols = {row[1] for row in conn.execute("PRAGMA table_info(events)").fetchall()}
        finally:
            conn.close()
        self.assertTrue(event_cols.isdisjoint(forbidden_keys))
        self.assertNotIn("usage_source", event_cols)

        tainted_rid = run_index.derive_run_id(run_tainted)
        tainted_projected = run_index.query_events(self.index_path, run_id=tainted_rid)
        self.assertEqual(len(tainted_projected), 1)
        self.assertEqual(tainted_projected[0]["node"], "n-clean-1")
        self.assertEqual(tainted_projected[0]["usage"], {"input_tokens": 10})
        self.assertTrue(set(tainted_projected[0].keys()).isdisjoint(forbidden_keys))

        # Raw SQLite file bytes must contain ZERO non-whitelisted values, ZERO sensitive values,
        # and ZERO filesystem paths (including state_dir path).
        raw_bytes = _dump_db_bytes(self.index_path)
        for forbidden_bytes in (
            b"NON_WHITELISTED_REASON_MARKER",
            b"NON_WHITELISTED_ACCOUNT_MARKER",
            b"NON_WHITELISTED_SAMPLE_REF_MARKER",
            b"NON_WHITELISTED_REVIEW_PLAN",
            b"NON_WHITELISTED_GRAPH",
            b"NON_WHITELISTED_CUSTOM_VALUE",
            b"NON_WHITELISTED_USAGE_SOURCE",
            b"free-text-submit-reason-secret",
            b"acct-alpha",
            b"disp-101",
            b"worker_report_free_text_must_drop",
            synth_home.encode("utf-8"),
            synth_mail.encode("utf-8"),
            synth_tailnet.encode("utf-8"),
            synth_priv_host.encode("utf-8"),
            synth_priv_ip.encode("utf-8"),
            synth_sk.encode("utf-8"),
            synth_gh.encode("utf-8"),
            self.tmp_root.encode("utf-8"),
        ):
            self.assertNotIn(forbidden_bytes, raw_bytes)

        # Verify closed-set skip reasons were recorded for all 14 rejected lines.
        skips = run_index.query_skipped_lines(self.index_path, run_id=tainted_rid)
        self.assertEqual(len(skips), 14)
        self.assertTrue(all(s["reason"] in run_index.SKIP_REASONS for s in skips))
        reasons = {s["reason"] for s in skips}
        self.assertIn("sensitive_value_rejected", reasons)
        self.assertIn("invalid_field_format", reasons)
        self.assertIn("invalid_usage", reasons)

    def test_opt_in_git_tree_and_symlink_guards(self) -> None:
        # Strict opt-in: None / empty index_path refused.
        with self.assertRaises(run_index.RunIndexError):
            run_index.update_index(None, [])
        with self.assertRaises(run_index.RunIndexError):
            run_index.update_index("   ", [])
        with self.assertRaises(run_index.RunIndexError):
            run_index.rebuild_index("", [])

        # index_path inside a git work tree refused.
        fake_git_repo = os.path.join(self.tmp_root, "git-wt")
        os.makedirs(os.path.join(fake_git_repo, ".git"), exist_ok=True)
        with self.assertRaises(run_index.RunIndexError):
            run_index.update_index(os.path.join(fake_git_repo, "idx.sqlite3"), [])

        # Symlink index_path refused.
        real_target = os.path.join(self.tmp_root, "real.sqlite3")
        with open(real_target, "wb") as fh:
            fh.write(b"")
        link_idx = os.path.join(self.tmp_root, "link.sqlite3")
        os.symlink(real_target, link_idx)
        with self.assertRaises(run_index.RunIndexError):
            run_index.update_index(link_idx, [])

        # Symlink ledger.jsonl refused.
        run_sym = os.path.join(self.tmp_root, "runs", "run-symlink")
        os.makedirs(run_sym, exist_ok=True)
        real_ledger = os.path.join(self.tmp_root, "external-ledger.jsonl")
        _write_jsonl(real_ledger, [_event_line({"type": "submit", "node": "n1", "timestamp": 1.0})])
        os.symlink(real_ledger, os.path.join(run_sym, "ledger.jsonl"))
        with self.assertRaises(run_index.RunIndexError):
            run_index.update_index(self.index_path, [run_sym])

        # Bare string passed for state_dirs refused.
        with self.assertRaises(run_index.RunIndexError):
            run_index.update_index(self.index_path, run_sym)  # type: ignore[arg-type]

    def test_concurrent_updates_from_two_processes_leave_consistent_index(self) -> None:
        run_a = os.path.join(self.tmp_root, "runs", "proc-run-a")
        run_b = os.path.join(self.tmp_root, "runs", "proc-run-b")
        os.makedirs(run_a, exist_ok=True)
        os.makedirs(run_b, exist_ok=True)

        # Seed initial ledger events in both runs.
        _write_jsonl(
            os.path.join(run_a, "ledger.jsonl"),
            [
                _event_line(
                    {
                        "type": "submit",
                        "node": f"a-{i}",
                        "repo": "acme/widget",
                        "attempt": 1,
                        "fence": i + 1,
                        "timestamp": 1700010000.0 + i,
                        "placement": exec_local.LANE_IMPLEMENT,
                        "status": "submitted",
                    }
                )
                for i in range(10)
            ],
        )
        _write_jsonl(
            os.path.join(run_b, "ledger.jsonl"),
            [
                _event_line(
                    {
                        "type": "submit",
                        "node": f"b-{i}",
                        "repo": "acme/engine",
                        "attempt": 1,
                        "fence": i + 1,
                        "timestamp": 1700020000.0 + i,
                        "placement": "remote-a",
                        "lane": "remote-a-codex",
                        "status": "submitted",
                    }
                )
                for i in range(10)
            ],
        )

        # Child script synchronized via stdin/stdout pipe barrier (no sleep!).
        # Worker 0 appends to run_a while calling update_index; Worker 1 appends to run_b while calling update_index.
        worker_code = (
            "import json, os, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from workro import ledger, run_index\n"
            "index_path = sys.argv[2]\n"
            "run_a, run_b = sys.argv[3], sys.argv[4]\n"
            "worker_id = int(sys.argv[5])\n"
            "own_dir = run_a if worker_id == 0 else run_b\n"
            "own_ledger = ledger.Ledger(own_dir)\n"
            "sys.stdout.write('READY\\n'); sys.stdout.flush()\n"
            "line = sys.stdin.readline()\n"
            "if line.strip() != 'GO':\n"
            "    sys.exit(2)\n"
            "for step in range(15):\n"
            "    own_ledger.append({\n"
            "        'type': 'receipt',\n"
            "        'node': f'w{worker_id}-n{step}',\n"
            "        'repo': 'acme/widget' if worker_id == 0 else 'acme/engine',\n"
            "        'attempt': 1,\n"
            "        'fence': step + 100,\n"
            "        'timestamp': 1700030000.0 + worker_id * 1000 + step,\n"
            "        'placement': 'local',\n"
            "        'status': 'completed',\n"
            "        'state': 'completed',\n"
            "        'exit_code': 0,\n"
            "        'commit': f'{worker_id + 1}' * 38 + f'{step:02d}',\n"
            "    })\n"
            "    run_index.update_index(index_path, [run_a, run_b])\n"
            "print(json.dumps({'ok': True, 'worker': worker_id}))\n"
        )

        child_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": self.home_dir,
            "TMPDIR": self.tmp_root,
        }
        procs = [
            subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", worker_code, _SRC_DIR, self.index_path, run_a, run_b, str(wid)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=child_env,
            )
            for wid in (0, 1)
        ]
        try:
            for p in procs:
                assert p.stdout is not None
                ready = p.stdout.readline().strip()
                self.assertEqual(ready, "READY")
            # Release both processes simultaneously.
            for p in procs:
                assert p.stdin is not None
                p.stdin.write("GO\n")
                p.stdin.flush()
            for p in procs:
                out, err = p.communicate(timeout=60)
                self.assertEqual(p.returncode, 0, f"worker failed: stdout={out!r} stderr={err!r}")
                self.assertTrue(json.loads(out.strip())["ok"])
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait()

        # One final convergence pass guarantees tail events from whichever worker finished last are indexed.
        run_index.update_index(self.index_path, [run_a, run_b])

        conn = sqlite3.connect(self.index_path)
        try:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
        finally:
            conn.close()

        # Concurrent result must exactly match a clean build.
        clean_path = os.path.join(self.tmp_root, "index", "clean_concurrent.sqlite3")
        run_index.rebuild_index(clean_path, [run_a, run_b])
        self.assertEqual(_snapshot_index(self.index_path), _snapshot_index(clean_path))
        self.assertEqual(len(run_index.query_events(self.index_path)), 50)
        self.assertEqual(len(run_index.query_verified_commits(self.index_path)), 30)

    def test_concurrent_rebuild_does_not_clobber_newer_update_r2_high1(self) -> None:
        """Round 2 HIGH 1 guard: rebuild must not overwrite events committed after Phase 1 scan."""
        run_a = os.path.join(self.tmp_root, "runs", "r2-high1-run")
        led = ledger.Ledger(run_a)
        led.append(
            {
                "type": "submit",
                "node": "n-initial",
                "repo": "acme/widget",
                "attempt": 1,
                "fence": 1,
                "timestamp": 1700040000.0,
                "placement": "local",
                "status": "submitted",
            }
        )
        run_index.update_index(self.index_path, [run_a])

        injected = {"done": False, "phase1_calls": 0}

        def hook(stage: str, ctx: Dict[str, Any]) -> None:
            if stage == "after_phase1_scan" and ctx.get("mode") == "rebuild":
                injected["phase1_calls"] += 1
                if not injected["done"]:
                    injected["done"] = True
                    # Simulate a live run appending a new submit AND an updater committing it
                    # in the window between rebuild's Phase 1 scan and Phase 2 write.
                    led.append(
                        {
                            "type": "submit",
                            "node": "n-raced-submit",
                            "repo": "acme/widget",
                            "attempt": 1,
                            "fence": 2,
                            "timestamp": 1700040005.0,
                            "placement": "local",
                            "status": "submitted",
                        }
                    )
                    prev = run_index._TEST_HOOK
                    run_index._TEST_HOOK = None
                    try:
                        run_index.update_index(self.index_path, [run_a])
                    finally:
                        run_index._TEST_HOOK = prev

        run_index._TEST_HOOK = hook
        run_index.rebuild_index(self.index_path, [run_a])
        run_index._TEST_HOOK = None

        # Guard must have detected staleness and re-scanned Phase 1.
        self.assertEqual(injected["phase1_calls"], 2)
        nodes = [ev["node"] for ev in run_index.query_events(self.index_path)]
        self.assertEqual(nodes, ["n-initial", "n-raced-submit"])

    def test_no_abba_deadlock_phase1_holds_no_index_lock(self) -> None:
        """Round 1 MEDIUM 9 guard: holding ledger lock must not block index access by other callers."""
        run_a = os.path.join(self.tmp_root, "runs", "lock-run-a")
        run_b = os.path.join(self.tmp_root, "runs", "lock-run-b")
        led_a = ledger.Ledger(run_a)
        led_b = ledger.Ledger(run_b)
        led_a.append({"type": "submit", "node": "a1", "timestamp": 1700050000.0, "status": "submitted"})
        led_b.append({"type": "submit", "node": "b1", "timestamp": 1700050001.0, "status": "submitted"})
        run_index.update_index(self.index_path, [run_a, run_b])

        rebuild_started = threading.Event()
        rebuild_done = threading.Event()
        rebuild_errors: List[BaseException] = []

        def run_rebuild() -> None:
            rebuild_started.set()
            try:
                run_index.rebuild_index(self.index_path, [run_a, run_b])
            except BaseException as exc:  # pragma: no cover
                rebuild_errors.append(exc)
            finally:
                rebuild_done.set()

        # Hold run_a's exclusive ledger lock while rebuild_index starts Phase 1.
        with led_a.exclusive_lock():
            t = threading.Thread(target=run_rebuild)
            t.start()
            self.assertTrue(rebuild_started.wait(timeout=5.0))
            # While rebuild_index is blocked waiting on led_a's ledger lock, update_index on run_b
            # MUST still be able to acquire the Phase 2 index lock immediately (no AB-BA deadlock).
            led_b.append({"type": "submit", "node": "b2", "timestamp": 1700050002.0, "status": "submitted"})
            run_index.update_index(self.index_path, [run_b])
            self.assertFalse(rebuild_done.is_set())

        t.join(timeout=10.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(rebuild_errors, [])
        nodes = sorted(ev["node"] for ev in run_index.query_events(self.index_path))
        self.assertEqual(nodes, ["a1", "b1", "b2"])

    def test_simulated_crash_mid_update_then_rebuild_matches_clean_build(self) -> None:
        fixture = self._build_multi_run_fixture()
        dirs = [fixture["local"], fixture["remote"], fixture["merge"]]

        # Seed partial progress from first state_dir only.
        run_index.update_index(self.index_path, [fixture["local"]])

        # Simulate a crash mid-update inside BEGIN IMMEDIATE after inserting partial sources.
        def crash_hook(stage: str, ctx: Dict[str, Any]) -> None:
            if stage == "after_partial_insert" and ctx.get("source_index") == 1:
                raise RuntimeError("simulated_crash_mid_update")

        run_index._TEST_HOOK = crash_hook
        with self.assertRaisesRegex(RuntimeError, "simulated_crash_mid_update"):
            run_index.update_index(self.index_path, dirs)
        run_index._TEST_HOOK = None

        # Transaction rollback must leave previously committed state intact (only run_local present).
        self.assertEqual(len(run_index.query_events(self.index_path)), 5)

        # Rebuild after crash must match a fresh clean build identically.
        run_index.rebuild_index(self.index_path, dirs)
        clean_path = os.path.join(self.tmp_root, "index", "clean_build.sqlite3")
        run_index.rebuild_index(clean_path, dirs)
        self.assertEqual(_snapshot_index(self.index_path), _snapshot_index(clean_path))

        # Rebuild is idempotent when invoked repeatedly.
        run_index.rebuild_index(self.index_path, dirs)
        self.assertEqual(_snapshot_index(self.index_path), _snapshot_index(clean_path))

        # Also verify recovery when the SQLite file itself was corrupted mid-crash.
        with open(self.index_path, "wb") as fh:
            fh.write(b"NOT_A_VALID_SQLITE_HEADER_CRASHED_MID_WRITE")
        with self.assertRaises(run_index.RunIndexError):
            run_index.query_events(self.index_path)
        run_index.rebuild_index(self.index_path, dirs)
        self.assertEqual(_snapshot_index(self.index_path), _snapshot_index(clean_path))

    def test_corrupt_and_truncated_ledger_lines_skipped_without_stopping_update(self) -> None:
        run_corrupt = os.path.join(self.tmp_root, "runs", "run-corrupt")
        run_healthy = os.path.join(self.tmp_root, "runs", "run-healthy")
        corrupt_ledger_path = os.path.join(run_corrupt, "ledger.jsonl")

        # Mix valid lines, corrupt JSON, non-object JSON, invalid UTF-8, unknown type,
        # valid non-projected event (claim), and a truncated trailing line without '\n'.
        trailing_prefix = b'{"type":"submit","node":"n-completed-later","timestamp":1700060099.0'
        _write_jsonl(
            corrupt_ledger_path,
            [
                _event_line({"type": "submit", "node": "n-good-1", "timestamp": 1700060001.0}),
                b"{broken json line\n",
                b"[1, 2, 3]\n",
                b"\xff\xfe\xfd\n",
                _event_line({"type": "not_a_real_event_type", "node": "n-unknown"}),
                _event_line({"type": "claim", "node": "n-good-2", "status": "claimed", "timestamp": 1700060002.0}),
                _event_line({"type": "receipt", "node": "n-good-2", "placement": "local", "status": "completed", "exit_code": 0, "commit": _SHA_A, "timestamp": 1700060003.0}),
                trailing_prefix,
            ],
        )
        _write_jsonl(
            os.path.join(run_healthy, "ledger.jsonl"),
            [_event_line({"type": "merge", "node": "n-h1", "repo": "acme/widget", "commit": _SHA_B, "status": "merged", "exit_code": 0, "timestamp": 1700060010.0})],
        )

        res = run_index.update_index(self.index_path, [run_corrupt, run_healthy])
        self.assertEqual(res["sources_scanned"], 2)
        self.assertEqual(res["events_inserted"], 3)  # n-good-1, n-good-2, n-h1
        self.assertEqual(res["lines_skipped"], 5)
        self.assertEqual(
            res["skipped_reasons"],
            {
                "invalid_utf8": 1,
                "malformed_json": 1,
                "non_object_json": 1,
                "truncated_line": 1,
                "unknown_event_type": 1,
            },
        )

        corrupt_rid = run_index.derive_run_id(run_corrupt)
        healthy_rid = run_index.derive_run_id(run_healthy)
        self.assertEqual(
            [ev["node"] for ev in run_index.query_events(self.index_path, run_id=corrupt_rid)],
            ["n-good-1", "n-good-2"],
        )
        self.assertEqual(
            [ev["node"] for ev in run_index.query_events(self.index_path, run_id=healthy_rid)],
            ["n-h1"],
        )

        skips = run_index.query_skipped_lines(self.index_path, run_id=corrupt_rid)
        self.assertEqual(
            [(s["line_no"], s["reason"]) for s in skips],
            [
                (2, "malformed_json"),
                (3, "non_object_json"),
                (4, "invalid_utf8"),
                (5, "unknown_event_type"),
                (8, "truncated_line"),
            ],
        )
        summaries = {s["run_id"]: s for s in run_index.query_run_summaries(self.index_path)}
        self.assertEqual(summaries[corrupt_rid]["skipped_line_count"], 5)
        self.assertEqual(summaries[healthy_rid]["skipped_line_count"], 0)

        # If the truncated trailing line is later completed with valid JSON + '\n',
        # the next incremental update projects it and clears its 'truncated_line' skip record.
        with open(corrupt_ledger_path, "ab") as fh:
            fh.write(b',"status":"submitted"}\n')
        res2 = run_index.update_index(self.index_path, [run_corrupt, run_healthy])
        self.assertEqual(res2["events_inserted"], 1)
        self.assertEqual(res2["lines_skipped"], 0)
        self.assertEqual(
            [ev["node"] for ev in run_index.query_events(self.index_path, run_id=corrupt_rid)],
            ["n-good-1", "n-good-2", "n-completed-later"],
        )
        skips_after = run_index.query_skipped_lines(self.index_path, run_id=corrupt_rid)
        self.assertEqual(len(skips_after), 4)
        self.assertNotIn("truncated_line", {s["reason"] for s in skips_after})

    def test_symlinked_parent_and_colliding_basenames_canonicalized(self) -> None:
        # Simulate macOS symlinked temp parent (e.g. /var -> /private/var) and two
        # distinct state_dirs sharing the same basename ("state") per Round 2 MEDIUM 1.
        real_base = os.path.join(self.tmp_root, "real_parent")
        sym_base = os.path.join(self.tmp_root, "sym_parent")
        os.makedirs(real_base, exist_ok=True)
        os.symlink(real_base, sym_base)

        dir_one = os.path.join(real_base, "batch-1", "state")
        dir_two = os.path.join(real_base, "batch-2", "state")
        sym_dir_one = os.path.join(sym_base, "batch-1", "state")
        sym_index = os.path.join(sym_base, "idx", "cross.sqlite3")
        real_index = os.path.join(real_base, "idx", "cross.sqlite3")

        _write_jsonl(
            os.path.join(dir_one, "ledger.jsonl"),
            [_event_line({"type": "submit", "node": "n-one", "timestamp": 1700070001.0})],
        )
        _write_jsonl(
            os.path.join(dir_two, "ledger.jsonl"),
            [_event_line({"type": "submit", "node": "n-two", "timestamp": 1700070002.0})],
        )

        # Same physical dir through symlink vs real path yields identical run_id.
        self.assertEqual(run_index.derive_run_id(dir_one), run_index.derive_run_id(sym_dir_one))
        # Distinct dirs sharing basename "state" yield distinct run_ids.
        self.assertNotEqual(run_index.derive_run_id(dir_one), run_index.derive_run_id(dir_two))

        run_index.update_index(sym_index, [sym_dir_one, dir_two])
        summaries = run_index.query_run_summaries(real_index)
        self.assertEqual(len(summaries), 2)
        self.assertEqual(
            sorted(ev["node"] for ev in run_index.query_events(real_index)),
            ["n-one", "n-two"],
        )
        # Updating again via real path deduplicates cleanly with zero duplicate rows.
        noop = run_index.update_index(real_index, [dir_one, dir_two])
        self.assertEqual(noop["events_inserted"], 0)
        self.assertEqual(len(run_index.query_events(real_index)), 2)


if __name__ == "__main__":
    unittest.main()
