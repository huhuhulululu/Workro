"""A review-shortfall reject is final for the writer attempt and fence it names.

Every case runs against real on-disk ledgers and real git repositories with synthetic data. Only the
Orca worker start, the reviewer audit entry, the GitHub CLI and one failing snapshot clone are faked.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from tests.test_accept_remote_guard import _ANTHROPIC, _GOOGLE, _OPENAI, _high_risk_evidence, _py, _remote_repo
from tests.test_high_risk_gates import _XAI
from tests.test_review_cloud_branch import _CloudReviewHarness
from tests.test_s1a_accept_integrity import _FailOneRead
from tests.test_s1a_review_roles import ROLES, _ReviewedWriterCase
from workro import accept, dispatch, exec_local
from workro.accept_decide import open_remote_pr
from workro.ledger import Ledger
from workro.scheduler import GraphError

SHORTFALL = "insufficient_high_risk_reviews"
SECOND_DISPATCH = "ctx_synth_0002"
# Ledger reads the base makes for the first remote decision of the two-review fixture.
BASE_FIRST_REMOTE_DECISION_READS = 6
# Untracked entries the worktree scan refuses, with the refusal intake reports without a tip.
SCAN_FAILURES = (("unreadable directory", "worktree_unreadable"), ("symlink", "symlink_rejected"))


def _failing_snapshot_clone(argv, *, cwd=None, env=None, timeout=None):
    """Run every command for real, except that the clone of the pinned snapshot fails."""
    if "--no-checkout" in argv:
        return accept.CommandResult(128, "", "synthetic clone failure")
    return accept.default_runner(argv, cwd=cwd, env=env, timeout=timeout)


class _ReadBudget(Ledger):
    """Count every read; reads past the budget raise OSError."""

    def __init__(self, state, budget):
        super().__init__(state)
        self.budget = budget
        self.reads = 0

    def read_events(self):
        self.reads += 1
        if self.reads > self.budget:
            raise OSError("synthetic read failure")
        return super().read_events()


class _WriterAttemptCase(_ReviewedWriterCase):
    """A reported high-tier writer attempt 1 at fence 1; each test adds its own reviews."""

    def decisions(self):
        """The writer's own accept and reject rows as (type, reason, attempt, fence, tip)."""
        return [(e["type"], e.get("reason"), e.get("attempt"), e.get("fence"), e.get("sha"))
                for e in Ledger(self.state).read_events()
                if e.get("node") == "impl-1" and e["type"] in ("accept", "reject") and e.get("node_type") != "review"]

    def api_accept(self, *, ledger=None, worker=None, reviews=None, **extra):
        """The public entry; attempt and fence are omitted unless a test passes them."""
        return accept.accept_worker_result(
            ledger=ledger or Ledger(self.state), worker_path=worker or self.writer, repo=self.REPO,
            base_sha=self.base_sha, node="impl-1", risk="high", owned_files=["src/app.py"],
            review_nodes=self.reviews if reviews is None else reviews,
            repo_policy=dict(repo=self.REPO, verify_commands=[_py("pass")]), **extra)

    @contextlib.contextmanager
    def unscannable(self, kind):
        """An untracked entry of one SCAN_FAILURES kind in the writer worktree, removed on exit."""
        entry = self.writer / "untracked"
        if kind == "symlink":
            entry.symlink_to("missing")
        else:
            entry.mkdir()
            entry.chmod(0)
        try:
            yield
        finally:
            if kind == "symlink":
                entry.unlink()
            else:
                entry.chmod(0o700)
                entry.rmdir()

    def burn_first_attempt(self):
        """Both blind reviews pass and security is missing: the CLI accept records the shortfall reject."""
        self.add_review("blind_primary")
        self.add_review("blind_secondary")
        code, row = self.accept_cli(self.runner, self.reviews)
        self.assertEqual((code, row["accepted"], row["reason"]), (1, False, SHORTFALL))
        self.assertEqual(self.decisions(), [("reject", SHORTFALL, 1, 1, self.tip)])

    def start_second_attempt(self):
        """Claim, route and dispatch attempt 2 into its own worktree, without a receipt yet."""
        code, rows, _ = self.invoke("next")
        self.assertEqual((code, rows[0]["node"], rows[0]["attempt"], rows[0]["fence"]), (0, "impl-1", 2, 2))
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, calls = self.make_runner(dispatch_id=SECOND_DISPATCH)
        code, rows, err = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 0, (rows, err))
        worktree = Path(rows[0]["worktree_path"])
        self.assertNotEqual(worktree, self.writer)
        return worktree, runner, calls

    def finish_second_attempt(self, worktree):
        """Commit and report attempt 2, then review its head in all three roles."""
        self.writer = worktree
        self.tip = self.commit_writer(worktree, "def answer():\n    return 42  # second attempt\n")
        self.report_file.write_text(json.dumps({"dispatch_id": SECOND_DISPATCH, "exit_code": 0}), encoding="utf-8")
        code, rows, err = self.invoke("report", "impl-1", "--file", str(self.report_file))
        self.assertEqual(code, 0, (rows, err))
        self.diff, _, error = accept.compute_diff_sha256(worktree, self.base_sha, self.tip)
        self.assertIsNone(error)
        first = len(self.reviews)
        for role, reviewer in zip(ROLES, (_ANTHROPIC, _GOOGLE, _XAI)):
            self.add_review(role, reviewer=reviewer)
        return self.reviews[first:]

    def assert_no_pr(self, *call_logs):
        for calls in (self.calls, *call_logs):
            self.assertFalse(any(cmd[0] == "gh" or (cmd[0] == "git" and "push" in cmd) for cmd, _ in calls))
        self.assertFalse(any(e["type"] == "pr_opened" for e in Ledger(self.state).read_events()))


class LocalPermanenceTests(_WriterAttemptCase):
    def test_p1_cli_accept_stays_refused_after_the_security_review_arrives(self):
        self.burn_first_attempt()
        self.add_review("security")
        before = self.ledger_bytes()
        code, row = self.accept_cli(self.runner, self.reviews)
        self.assertEqual((code, row["accepted"], row["reason"]), (1, False, SHORTFALL))
        self.assertEqual((row["event_type"], row["ledger_event"]), (None, None))
        self.assertEqual(self.ledger_bytes(), before)
        code, pr = self.open_pr_cli(self.runner)
        self.assertEqual((code, pr["opened"], pr["reason"]), (1, False, "missing_accept"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assert_no_pr()

    def test_p2_default_ids_resolve_to_the_burned_attempt(self):
        self.add_review("blind_primary")
        self.add_review("blind_secondary")
        first = self.api_accept()
        self.assertEqual((first.ok, first.reason), (False, SHORTFALL))
        # The reject names the attempt and fence of the receipt that recorded this tip.
        self.assertEqual(self.decisions(), [("reject", SHORTFALL, 1, 1, self.tip)])
        self.add_review("security")
        before = self.ledger_bytes()
        again = self.api_accept()
        self.assertEqual((again.ok, again.reason, again.event_type, again.ledger_event), (False, SHORTFALL, None, None))
        self.assertEqual(self.ledger_bytes(), before)
        pr = accept.open_pr(
            self.writer, self.REPO, "feat/change", "main", self.tip, "change", "body", ledger=Ledger(self.state),
            node="impl-1", diff_sha256=self.diff, push_url="https://example.invalid/owner/demo-repo.git",
            runner=dispatch.adapt_command_runner(self.runner))
        self.assertEqual((pr.ok, pr.reason), (False, "missing_accept"))
        self.assertEqual([row[0] for row in self.decisions()], ["reject", "reject"])
        self.assert_no_pr()

    def test_p4_corrupt_ledger_result_does_not_burn_the_attempt(self):
        self.add_review("blind_primary")
        self.add_review("blind_secondary")
        for roles_ready, failing_reads in ((False, (1, 2)), (True, (1, 2, 3, 4, 5))):
            if roles_ready:
                self.add_review("security")
            before = self.ledger_bytes()
            for read in failing_reads:
                with self.subTest(roles_ready=roles_ready, read=read):
                    ledger = _FailOneRead(self.state, read)
                    result = self.api_accept(ledger=ledger, attempt=1, fence=1)
                    self.assertEqual((result.ok, result.reason, result.ledger_event), (False, "corrupt_ledger", None))
                    self.assertEqual(ledger.reads, read)
                    self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(self.decisions(), [])
        code, row = self.accept_cli(self.runner, self.reviews)
        self.assertEqual((code, row["accepted"], row["reason"]), (0, True, None), row)
        self.assertEqual(self.decisions(), [("accept", None, 1, 1, self.tip)])

    def test_c1_new_attempt_with_all_roles_is_accepted(self):
        self.burn_first_attempt()
        first_tip = self.tip
        worktree, runner, _ = self.start_second_attempt()
        reviews = self.finish_second_attempt(worktree)
        self.assertNotEqual(self.tip, first_tip)
        code, row = self.accept_cli(runner, reviews)
        self.assertEqual((code, row["accepted"], row["reason"]), (0, True, None), row)
        self.assertEqual(self.decisions(), [("reject", SHORTFALL, 1, 1, first_tip), ("accept", None, 2, 2, self.tip)])
        code, pr = self.open_pr_cli(runner)
        self.assertEqual((code, pr["opened"], pr["tip_sha"]), (0, True, self.tip), pr)

    def test_c2_plan_build_failure_reject_is_permanent(self):
        for role in ROLES:
            self.add_review(role)
        with mock.patch("workro.cli._scheduler_for", side_effect=GraphError("synthetic plan failure")) as build:
            failed = self.api_accept(attempt=1, fence=1)
        self.assertTrue(build.called)
        self.assertEqual((failed.ok, failed.reason), (False, SHORTFALL))
        first_tip = self.tip
        self.assertEqual(self.decisions(), [("reject", SHORTFALL, 1, 1, first_tip)])
        # The plan builds again and all three roles pass, yet this attempt and fence stay refused.
        before = self.ledger_bytes()
        code, row = self.accept_cli(self.runner, self.reviews)
        self.assertEqual((code, row["accepted"], row["reason"], row["ledger_event"]), (1, False, SHORTFALL, None))
        self.assertEqual(self.ledger_bytes(), before)
        worktree, runner, _ = self.start_second_attempt()
        reviews = self.finish_second_attempt(worktree)
        code, row = self.accept_cli(runner, reviews)
        self.assertEqual((code, row["accepted"], row["reason"]), (0, True, None), row)
        self.assertEqual(self.decisions(), [("reject", SHORTFALL, 1, 1, first_tip), ("accept", None, 2, 2, self.tip)])

    def test_t1_default_ids_bind_to_the_accepted_tip(self):
        self.burn_first_attempt()
        self.add_review("security")
        first_worktree, first_tip = self.writer, self.tip
        _, runner, calls = self.start_second_attempt()
        before = self.ledger_bytes()
        result = self.api_accept(worker=first_worktree)
        self.assertEqual((result.ok, result.reason, result.ledger_event), (False, SHORTFALL, None))
        self.assertEqual(self.ledger_bytes(), before)
        events = Ledger(self.state).read_events()
        # No accept for tip 1 at all, and nothing about tip 1 carries the ids of attempt 2.
        self.assertEqual(self.decisions(), [("reject", SHORTFALL, 1, 1, first_tip)])
        self.assertFalse(any(first_tip in (e.get("sha"), e.get("commit")) and 2 in (e.get("attempt"), e.get("fence"))
                             for e in events))
        code, rows, _ = self.invoke("open-pr", "impl-1", "--worktree", str(first_worktree), "--branch", "feat/high-risk",
                                    "--title", "t", "--body", "b", runner=runner)
        self.assertEqual((code, rows[0]["opened"], rows[0]["reason"]), (1, False, "missing_accept"))
        self.assert_no_pr(calls)

    def test_t2_permanence_is_checked_before_the_worktree(self):
        self.burn_first_attempt()
        (self.writer / "untracked.txt").write_text("scratch\n", encoding="utf-8")
        before = self.ledger_bytes()
        with self.subTest(entry="cli"):
            code, row = self.accept_cli(self.runner, self.reviews)
            self.assertEqual((code, row["accepted"], row["reason"], row["ledger_event"]), (1, False, SHORTFALL, None))
        with self.subTest(entry="default ids"):
            result = self.api_accept()
            self.assertEqual((result.ok, result.reason, result.ledger_event), (False, SHORTFALL, None))
        self.assertEqual(self.ledger_bytes(), before)

    def test_unburned_attempt_keeps_its_worktree_refusal(self):
        self.add_review("blind_primary")
        self.add_review("blind_secondary")
        scratch = self.writer / "untracked.txt"
        scratch.write_text("scratch\n", encoding="utf-8")
        result = self.api_accept(attempt=1, fence=1)
        self.assertEqual((result.ok, result.reason, result.event_type), (False, "dirty_worktree", "reject"))
        self.assertEqual(self.decisions(), [("reject", "dirty_worktree", 1, 1, self.tip)])
        scratch.unlink()
        for kind, reason in SCAN_FAILURES:
            with self.subTest(entry=kind), self.unscannable(kind):
                before = self.decisions()
                result = self.api_accept()
                self.assertEqual((result.ok, result.reason, result.event_type), (False, reason, "reject"))
                # As on the base, the row for a failed scan carries neither ids nor a tip.
                self.assertEqual(self.decisions(), [*before, ("reject", reason, None, None, None)])

    def test_x1_failed_permanence_read_is_corrupt_ledger_and_burns_nothing(self):
        # Attempt 1 holds a recorded shortfall reject; attempt 2 holds all three roles and no reject.
        self.burn_first_attempt()
        self.add_review("security")
        burned = dict(worker=self.writer, reviews=list(self.reviews), attempt=1, fence=1)
        worktree, runner, _ = self.start_second_attempt()
        fresh = dict(worker=worktree, reviews=self.finish_second_attempt(worktree), attempt=2, fence=2)
        decided = self.decisions()
        before = self.ledger_bytes()
        for name, call in (("burned", burned), ("fresh", fresh)):
            scratch = call["worker"] / "untracked.txt"
            # With the untracked file a check that records a decision comes before every other ledger read.
            for untracked in (False, True):
                with self.subTest(attempt=name, untracked=untracked):
                    if untracked:
                        scratch.write_text("scratch\n", encoding="utf-8")
                    ledger = _FailOneRead(self.state, 1)
                    result = self.api_accept(ledger=ledger, **call)
                    self.assertEqual((result.ok, result.reason, result.event_type, result.ledger_event),
                                     (False, "corrupt_ledger", None, None))
                    self.assertEqual(ledger.reads, 1)
                    self.assertEqual(self.ledger_bytes(), before)
            scratch.unlink()
        # With the error gone only a recorded reject refuses.
        again = self.api_accept(**burned)
        self.assertEqual((again.ok, again.reason, again.event_type, again.ledger_event), (False, SHORTFALL, None, None))
        self.assertEqual(self.ledger_bytes(), before)
        code, row = self.accept_cli(runner, fresh["reviews"])
        self.assertEqual((code, row["accepted"], row["reason"]), (0, True, None), row)
        self.assertEqual(self.decisions(), [*decided, ("accept", None, 2, 2, self.tip)])

    def test_g1_default_ids_find_the_burned_attempt_when_the_worktree_scan_fails(self):
        self.burn_first_attempt()
        self.add_review("security")
        before = self.ledger_bytes()
        for kind, reason in SCAN_FAILURES:
            with self.subTest(entry=kind), self.unscannable(kind):
                intake = accept.inspect_worktree(self.writer, self.base_sha, ["src/app.py"], state_dir=self.state)
                self.assertEqual((intake.ok, intake.reason, intake.tip_sha), (False, reason, None))
                result = self.api_accept()
                self.assertEqual((result.ok, result.reason, result.event_type, result.ledger_event),
                                 (False, SHORTFALL, None, None))
                self.assertEqual(self.ledger_bytes(), before)


class LinkedWorktreePermanenceTests(_WriterAttemptCase):
    """The writer works in a linked worktree of the registered repo; its snapshot clone fails."""

    def make_runner(self, **kwargs):
        return super().make_runner(use_git_worktree=True, **kwargs)

    def linked_args(self):
        """What a linked worktree needs at the public entry, with the failing snapshot clone."""
        return dict(main_repo_path=self.repo_dir, expected_worktree_path=self.writer, expected_tip=self.tip,
                    runner=_failing_snapshot_clone)

    def assert_snapshot_fails_without_a_tip(self):
        self.assertTrue((self.writer / ".git").is_file())
        intake = accept.inspect_worktree(self.writer, self.base_sha, ["src/app.py"], state_dir=self.state,
                                         **self.linked_args())
        self.assertEqual((intake.ok, intake.reason, intake.tip_sha), (False, "checkout_failed", None))

    def test_g1_default_ids_find_the_burned_attempt_when_the_linked_snapshot_fails(self):
        self.burn_first_attempt()
        self.add_review("security")
        before = self.ledger_bytes()
        for head_moved in (False, True):
            with self.subTest(head_moved=head_moved):
                if head_moved:
                    # Intake pins the recorded tip of a linked worktree, whatever its head is by now.
                    self.assertNotEqual(self.commit_writer(self.writer, "def answer():\n    return 43\n"), self.tip)
                self.assert_snapshot_fails_without_a_tip()
                result = self.api_accept(**self.linked_args())
                self.assertEqual((result.ok, result.reason, result.event_type, result.ledger_event),
                                 (False, SHORTFALL, None, None))
                self.assertEqual(self.ledger_bytes(), before)

    def test_unburned_linked_attempt_keeps_its_snapshot_refusal(self):
        self.add_review("blind_primary")
        self.add_review("blind_secondary")
        self.assert_snapshot_fails_without_a_tip()
        result = self.api_accept(**self.linked_args())
        self.assertEqual((result.ok, result.reason, result.event_type), (False, "checkout_failed", "reject"))
        self.assertEqual(self.decisions(), [("reject", "checkout_failed", None, None, None)])


class _RemoteAttempt:
    """A remote high-tier writer at attempt 1 and fence 1 whose two blind reviews pass."""

    NODE = "run-impl"
    REPO = "owner/demo-repo"

    def __init__(self, root: Path):
        root.mkdir(parents=True)
        self.root = root
        self.info = _remote_repo(root)
        self.harness = _CloudReviewHarness(root / "env", push_url=self.info["bare_url"], reg_repo=self.info["reg_repo"])
        self.state = str(self.harness.env.state_dir)
        self.ledger = Ledger(self.state)
        self.dispatch(self.NODE, 1)
        _high_risk_evidence(self.ledger, self.NODE, self.info, [_ANTHROPIC, _GOOGLE])
        self.body = root / "body.md"
        self.body.write_text("body\n", encoding="utf-8")
        self.gh = []

    def dispatch(self, node, attempt):
        self.ledger.append({"type": "submit", "node": node, "node_type": "implement", "attempt": attempt, "fence": attempt,
                            "status": "submitted", "state": "submitted", "sha": self.info["base"],
                            "branch": self.info["branch"], "repo": self.REPO, "placement": "agy_cloud"})

    def add_security_review(self):
        """A third family passes the security review of the same head."""
        node, (model, family) = "review-2", _XAI
        path = Path(exec_local.verdict_path_for(self.state, node, node, 1))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(repo=self.REPO, base=self.info["base"], tip=self.info["tip"],
                                        diff_sha256=self.info["diff_sha"], verdict="approve")), encoding="utf-8")
        common = dict(node=node, sample_ref=f"ctx_{node}", attempt=1, fence=1, repo=self.REPO, model=model, family=family)
        self.ledger.append_many([
            dict(type="handover", node=node, node_type="review", repo=self.REPO, risk="high",
                 graph=json.dumps(dict(item_ref=node, kind="review", review_role="security"))),
            dict(type="graph_accepted", node=node, writer_node_id=self.NODE),
            dict(common, type="route"),
            dict(common, type="submit", status="submitted", sha=self.info["base"]),
            dict(common, type="receipt", status="completed", exit_code=0, node_type="review",
                 report_path=os.path.relpath(path, self.state)),
        ])

    def record_writer(self, attempt):
        """The driver records this attempt's route, submit and receipt for the pushed head."""
        common = dict(node=self.NODE, sample_ref=f"ctx_{self.NODE}", attempt=attempt, fence=attempt, repo=self.REPO,
                      model=_OPENAI[0], family=_OPENAI[1])
        self.ledger.append_many([
            dict(common, type="route"),
            dict(common, type="submit", status="submitted", sha=self.info["base"], branch=self.info["branch"]),
            dict(common, type="receipt", status="completed", exit_code=0, node_type="implement", commit=self.info["tip"]),
        ])

    def accept(self, ledger=None, node=None):
        return exec_local.accept_remote_writer(
            state_dir=self.state, config_dir=str(self.harness.env.config_dir), repo_key=self.REPO,
            branch=self.info["branch"], expected_base=self.info["base"], tip_sha=self.info["tip"],
            allowed_files=["app.txt"], verify_commands=[_py("print('ok')")], timeout_s=30.0,
            ledger=ledger or self.ledger, node=node or self.NODE, decision_path=self.root / "decision.json")

    def _gh_runner(self, argv, *, cwd=None, env=None, timeout=None):
        if argv[0] != "gh":
            return accept.default_runner(argv, cwd=cwd, env=env, timeout=timeout)
        self.gh.append(list(argv))
        return accept.CommandResult(1, "", "synthetic gh refusal")

    def open_pr(self):
        return open_remote_pr(
            ledger=self.ledger, node=self.NODE, repo=self.REPO, branch=self.info["branch"], base_branch="main",
            base_sha=self.info["base"], tip_sha=self.info["tip"], title="t", body_file=self.body,
            push_url=self.info["bare_url"], runner=self._gh_runner)

    def ledger_bytes(self):
        return (Path(self.state) / "ledger.jsonl").read_bytes()

    def decisions(self, node=None):
        """The writer's own accept and reject rows as (type, reason, attempt, fence, base, tip)."""
        return [(e["type"], e.get("reason"), e.get("attempt"), e.get("fence"), e.get("commit"), e.get("sha"))
                for e in self.ledger.read_events()
                if e.get("node") == (node or self.NODE) and e["type"] in ("accept", "reject")]


class RemotePermanenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="workro-s3-remote-")
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.writer = _RemoteAttempt(self.root / "writer")
        info = self.writer.info
        self.shortfall_reject = ("reject", f"remote_accept_{SHORTFALL}", 1, 1, info["base"], info["tip"])

    def burn(self, ledger=None):
        first = self.writer.accept(ledger)
        self.assertEqual((first.accepted, first.reason), (False, SHORTFALL), first.decision)
        self.assertEqual(self.writer.decisions(), [self.shortfall_reject])

    def assert_no_remote_pr(self):
        pr = self.writer.open_pr()
        self.assertEqual((pr.ok, pr.reason), (False, "missing_accept_record"))
        self.assertEqual(self.writer.gh, [])
        self.assertFalse(any(e["type"] == "pr_opened" for e in self.writer.ledger.read_events()))

    def test_third_family_before_the_first_decision_is_accepted(self):
        self.writer.add_security_review()
        result = self.writer.accept()
        self.assertEqual((result.accepted, result.reason), (True, "ok"), result.decision)

    def test_p3_remote_accept_stays_refused_after_a_third_family_arrives(self):
        self.burn()
        self.writer.add_security_review()
        for call in ("accept", "resume"):
            with self.subTest(call=call):
                if call == "resume":
                    # A resumed driver records the same attempt and fence again before it asks.
                    self.writer.record_writer(1)
                before = self.writer.ledger_bytes()
                again = self.writer.accept()
                self.assertEqual((again.accepted, again.reason), (False, SHORTFALL), again.decision)
                self.assertEqual(json.loads((self.writer.root / "decision.json").read_text(encoding="utf-8")),
                                 again.decision)
                self.assertEqual(self.writer.ledger_bytes(), before)
        self.assert_no_remote_pr()
        self.assertEqual(self.writer.ledger_bytes(), before)

    def test_t3_remote_permanence_is_checked_before_the_scratch_fetch(self):
        self.burn()
        self.writer.dispatch("run-other", 1)
        shutil.rmtree(self.root / "writer" / "remote.git")
        before = self.writer.ledger_bytes()
        again = self.writer.accept()
        self.assertEqual((again.accepted, again.reason), (False, SHORTFALL), again.decision)
        self.assertEqual(self.writer.ledger_bytes(), before)
        # An attempt without that reject still gets the refusal the missing remote causes.
        other = self.writer.accept(node="run-other")
        self.assertEqual((other.accepted, other.reason), (False, "scratch_unavailable"), other.decision)
        self.assertEqual([row[:4] for row in self.writer.decisions("run-other")],
                         [("reject", "remote_accept_scratch_unavailable", 1, 1)])

    def test_t4_first_remote_reject_is_recorded_as_on_the_base(self):
        # The remote check adds no ledger read; any read past the base's own raises OSError.
        ledger = _ReadBudget(self.writer.state, BASE_FIRST_REMOTE_DECISION_READS)
        self.burn(ledger)
        self.assertEqual(ledger.reads, BASE_FIRST_REMOTE_DECISION_READS)
        self.writer.add_security_review()
        again = self.writer.accept()
        self.assertEqual((again.accepted, again.reason), (False, SHORTFALL), again.decision)
        self.assertFalse(any(row[0] == "accept" for row in self.writer.decisions()))
        self.assert_no_remote_pr()

    def test_burned_remote_attempt_keeps_the_base_refusal_when_the_entry_read_fails(self):
        # The remote check reuses the entry's own first read; when that read fails the base refusal stands.
        self.burn()
        result = self.writer.accept(_ReadBudget(self.writer.state, 0))
        self.assertEqual((result.accepted, result.reason), (False, "base_mismatch"), result.decision)
        self.assertEqual(self.writer.decisions()[1:], [
            ("reject", "remote_accept_base_mismatch", None, None, None, self.writer.info["tip"])])

    def test_new_remote_attempt_is_not_refused(self):
        self.burn()
        self.writer.add_security_review()
        info = self.writer.info
        self.writer.ledger.append(dict(type="claim", node=self.writer.NODE, attempt=2, fence=2))
        self.writer.record_writer(2)
        result = self.writer.accept()
        self.assertEqual((result.accepted, result.reason), (True, "ok"), result.decision)
        self.assertEqual(self.writer.decisions(), [
            self.shortfall_reject, ("accept", "remote_accept_ok", 2, 2, info["base"], info["tip"])])


if __name__ == "__main__":
    unittest.main()
