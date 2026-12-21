"""Ledger integrity at local writer acceptance and PR creation."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests import test_accept_remote_guard as remote
from tests._helpers_accept_exec import _seed_writer_accept
from tests.test_s1a_review_roles import ROLES, _ReviewedWriterCase
from workro import accept, cli, dispatch, gateway_usage, orca_remote, ship
from workro.ledger import Ledger, LedgerError


class _FailOneRead(Ledger):
    def __init__(self, state, fail_at, error=OSError):
        super().__init__(state)
        self.fail_at = fail_at
        self.error = error
        self.reads = 0

    def read_events(self):
        self.reads += 1
        if self.reads == self.fail_at:
            raise self.error()
        return super().read_events()


class _LocalDecisionCase(_ReviewedWriterCase):
    def open_pr(self, ledger, pre_push_check=None):
        return accept.open_pr(
            self.writer, self.REPO, "feat/change", "main", self.tip, "change", "body",
            ledger=ledger, node="impl-1", diff_sha256=self.diff, runner=dispatch.adapt_command_runner(self.runner),
            push_url="https://example.invalid/owner/demo-repo.git", pre_push_check=pre_push_check,
        )

    def assert_no_publish(self):
        self.assertFalse(any(cmd[0] == "gh" or (cmd[0] == "git" and "push" in cmd) for cmd, _ in self.calls))

    def check_failed_accept_read(self, fail_at, error=OSError):
        ledger = _FailOneRead(self.state, fail_at, error)
        before = self.ledger_bytes()
        result = accept.accept_worker_result(
            ledger=ledger, worker_path=self.writer, repo=self.REPO, base_sha=self.base_sha,
            node="impl-1", risk=self.TIER, owned_files=["src/app.py"], review_nodes=self.reviews,
            repo_policy=dict(repo=self.REPO, verify_commands=[remote._py("pass")]),
            runner=dispatch.adapt_command_runner(self.runner),
        )
        code, pr = self.open_pr_cli(self.runner)
        self.assertEqual(ledger.reads, fail_at)
        self.assertEqual((result.ok, result.reason), (False, "corrupt_ledger"))
        self.assertIsNone(result.ledger_event)
        self.assertIsNone(result.event_type)
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual((code, pr["opened"], pr["reason"]), (1, False, "missing_accept"))
        self.assert_no_publish()


class HighTierTests(_LocalDecisionCase):
    def test_g4_open_pr_first_read_failure_preserves_decisions(self):
        ledger = _FailOneRead(self.state, 1)
        _seed_writer_accept(ledger, node="impl-1", repo=self.REPO, base_sha=self.base_sha,
                            tip_sha=self.tip, diff_sha256=self.diff, family="openai")
        ledger.append(dict(type="reject", node="impl-1", node_type="implement", repo=self.REPO,
                           commit=self.base_sha, sha=self.tip, diff_sha256=self.diff))
        before = self.ledger_bytes()
        result = self.open_pr(ledger)
        self.assertEqual((result.ok, result.reason), (False, "corrupt_ledger"))
        self.assert_no_publish()
        self.assertIsNone(result.ledger_event)
        self.assertEqual(self.ledger_bytes(), before)

    def test_g5_security_revocation_blocks_cli_and_api(self):
        for role in ROLES:
            self.add_review(role)
        code, row = self.accept_cli(self.runner, self.reviews)
        self.assertEqual((code, row["accepted"]), (0, True))
        ledger = Ledger(self.state)
        ledger.append(dict(type="reject", node=self.reviews[ROLES.index("security")], node_type="review",
                           repo=self.REPO, commit=self.base_sha, sha=self.tip, diff_sha256=self.diff))
        code, row = self.accept_cli(self.runner, self.reviews)
        self.assertEqual((code, row["accepted"], row["reason"]), (1, False, "verdict_digest_mismatch"))
        decision = ledger.read_events()[-1]
        self.assertEqual((decision["type"], decision["node"], decision["sha"]), ("reject", "impl-1", self.tip))

        code, pr = self.open_pr_cli(self.runner)
        self.assertEqual((code, pr["opened"], pr["reason"]), (1, False, "missing_accept"))
        result = self.open_pr(ledger)
        self.assertEqual((result.ok, result.reason), (False, "missing_accept"))
        self.assert_no_publish()

    def test_public_pre_push_check_distinguishes_ledger_and_other_io(self):
        ledger = _FailOneRead(self.state, 1)
        _seed_writer_accept(ledger, node="impl-1", repo=self.REPO, base_sha=self.base_sha,
                            tip_sha=self.tip, diff_sha256=self.diff, family="openai")
        before = self.ledger_bytes()

        def check_history():
            ledger.read_events()

        result = self.open_pr(ledger, check_history)
        self.assertEqual((result.ok, result.reason), (False, "corrupt_ledger"))
        with self.assertRaises(OSError):
            self.open_pr(ledger, mock.Mock(side_effect=OSError()))
        self.assertEqual(self.ledger_bytes(), before)
        self.assert_no_publish()

    def test_g6_high_fifth_read_fails_closed(self):
        for role in ROLES:
            self.add_review(role)
        self.check_failed_accept_read(5)

    def test_identity_evidence_and_locked_reads_fail_without_reject(self):
        for role in ROLES:
            self.add_review(role)
        for read, error in ((1, LedgerError), (2, OSError), (3, ValueError), (4, RuntimeError)):
            with self.subTest(read=read):
                self.check_failed_accept_read(read, error)

    def test_cli_read_failures_include_initial_replay_and_pre_push_recheck(self):
        for role in ROLES:
            self.add_review(role)
        self.assertEqual(self.accept_cli(self.runner, self.reviews)[0], 0)
        before = self.ledger_bytes()
        for command in ("accept", "open-pr"):
            # Six reads through initial state replay, then five through writer proof or PR recheck.
            for read in range(1, 12):
                ledger = _FailOneRead(self.state, read)
                with self.subTest(command=command, read=read), mock.patch.object(cli, "Ledger", return_value=ledger):
                    if command == "accept":
                        code, row = self.accept_cli(self.runner, self.reviews)
                    else:
                        code, row = self.open_pr_cli(self.runner)
                    self.assertEqual(ledger.reads, read)
                    self.assertEqual((code, row.get("reason")), (1, "corrupt_ledger"))
                    self.assertEqual(self.ledger_bytes(), before)
                    self.assert_no_publish()

    def test_cli_worktree_error_keeps_error_row(self):
        for role in ROLES:
            self.add_review(role)
        self.assertEqual(self.accept_cli(self.runner, self.reviews)[0], 0)
        with mock.patch.object(accept, "resolve_worktree_git_source", side_effect=OSError("worktree")):
            for command in ("accept", "open-pr"):
                with self.subTest(command=command):
                    code, rows, _ = self.invoke(command, "impl-1", runner=self.runner)
                    self.assertEqual((code, rows), (2, [{"error": "worktree"}]))
        self.assert_no_publish()


class NormalTierTests(_LocalDecisionCase):
    TIER = "normal"

    def test_g6_normal_fourth_read_fails_closed(self):
        self.add_review(None)
        self.check_failed_accept_read(4)

    def test_reconciliation_usage_read_failure_stops_open_pr(self):
        self.add_review(None)
        self.assertEqual(self.accept_cli(self.runner, self.reviews)[0], 0)
        ledger = Ledger(self.state)
        attempt = dict(node="other", attempt=1, fence=1, sample_ref="ctx_other")
        ledger.append_many([
            dict(attempt, type="submit", status="submitted", placement=orca_remote.PLACEMENT, agent="codex"),
            dict(attempt, type="worker_release", status="released"),
        ])
        before = len(ledger.read_events())
        failing = _FailOneRead(self.state, 3)
        with mock.patch.object(cli, "Ledger", return_value=failing), mock.patch.object(
            gateway_usage, "_load_usage_config", return_value=("invalid", None, None, "invalid_config")
        ):
            code, row = self.open_pr_cli(self.runner)
        self.assertEqual((code, row["reason"]), (1, "corrupt_ledger"))
        self.assertEqual([event["type"] for event in ledger.read_events()[before:]], ["receipt", "release"])
        self.assert_no_publish()

    def test_ship_keeps_normal_coverage_on_scheduler_read_error(self):
        self.add_review(None)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(os.path.realpath(temp))
            expected = self.ship_coverage(root, self.TIER, self.reviews)
            self.assertIsInstance(expected, list)
            with mock.patch.object(ship, "Ledger", side_effect=lambda state: _FailOneRead(state, 2)):
                self.assertEqual(self.ship_coverage(root / "retry", self.TIER, self.reviews), expected)

    def test_g7_unrelated_missing_split_preserves_normal_decisions(self):
        self.add_review(None)
        handover = json.loads(self.handover_file.read_text(encoding="utf-8"))
        handover.pop("owned_files")
        handover.update(item_ref="other", draft_split=[
            dict(id="part-a", type="diagnose", hard_deps=[], owned_files=[], data={}),
            dict(id="part-b", type="diagnose", hard_deps=["part-a"], owned_files=[], data={}),
        ])
        self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", "other")[0], 0)
        split = Path(cli._split_path("other", self.state))
        split.unlink()

        with tempfile.TemporaryDirectory() as temp:
            root = Path(os.path.realpath(temp))
            result = self.local_accept(root, self.TIER, self.reviews)
            self.assertEqual((result.ok, result.reason, result.event_type), (True, None, "accept"))
            self.assertEqual(result.ledger_event["risk"], "normal")
            self.assertEqual(self.ship_coverage(root, self.TIER, self.reviews), [
                f"family=anthropic range={self.base_sha}..{self.tip} diff={self.diff} "
                f"verdict=review-0.json model={remote._ANTHROPIC[0]}"
            ])
        for command in ("accept", "open-pr"):
            with self.subTest(command=command):
                code, rows, _ = self.invoke(command, "impl-1", runner=self.runner)
                self.assertEqual((code, set(rows[0])), (2, {"error"}))
                self.assertIn(split.name, rows[0]["error"])
        self.assert_no_publish()


class RemoteGuardTests(unittest.TestCase):
    def remote_result(self, read, error):
        guard = remote.RemoteAcceptGuardTests()
        self.addCleanup(guard.doCleanups)
        root, info, harness, ledger = guard._setup()
        remote._high_risk_evidence(ledger, "run-impl", info, remote._REVIEWERS)
        failing = _FailOneRead(ledger.state_dir, read, error)
        result = guard._call(root, info, harness, failing)
        self.assertGreaterEqual(failing.reads, read)
        return result.accepted, result.reason

    def test_g8_remote_second_read_oserror(self):
        self.assertEqual(self.remote_result(2, OSError), (True, "ok"))

    def test_g8_remote_sixth_read_ledger_error(self):
        self.assertEqual(self.remote_result(6, LedgerError), (False, "insufficient_high_risk_reviews"))
