"""Local writer decisions after a recorded high-risk review shortfall."""

import shutil
from pathlib import Path
from unittest import mock

from tests.test_accept_remote_guard import _py
from tests.test_s1a_accept_integrity import _FailOneRead, _LocalDecisionCase
from tests.test_s1a_review_roles import ROLES
from workro import accept, dispatch
from workro.ledger import Ledger
from workro.scheduler import GraphError


SHORTFALL = "insufficient_high_risk_reviews"


class RejectPermanenceTests(_LocalDecisionCase):
    def accept_writer(self, ledger, *, attempt=1, fence=1):
        return accept.accept_worker_result(
            ledger=ledger, worker_path=self.writer, repo=self.REPO, base_sha=self.base_sha,
            node="impl-1", attempt=attempt, fence=fence, risk=self.TIER, owned_files=["src/app.py"],
            review_nodes=self.reviews, repo_policy=dict(repo=self.REPO, verify_commands=[_py("pass")]),
            runner=dispatch.adapt_command_runner(self.runner),
        )

    def assert_recorded_reject(self, reason=SHORTFALL):
        event = Ledger(self.state).read_events()[-1]
        self.assertEqual((event["type"], event["node"], event["node_type"], event["attempt"],
                          event["fence"], event["reason"], event["sha"]),
                         ("reject", "impl-1", "implement", 1, 1, reason, self.tip))

    def reject_then_add_security(self):
        self.add_review("blind_primary")
        self.add_review("blind_secondary")
        code, row = self.accept_cli(self.runner, self.reviews)
        self.assertEqual((code, row["accepted"], row["reason"]), (1, False, SHORTFALL))
        self.assert_recorded_reject()
        self.add_review("security")

    def assert_refused_without_write(self, ledger, reason=SHORTFALL, **ids):
        before = Path(ledger.path).read_bytes()
        result = self.accept_writer(ledger, **ids)
        self.assertEqual((result.ok, result.reason), (False, reason))
        self.assertIsNone(result.ledger_event)
        self.assertIsNone(result.event_type)
        self.assertEqual(Path(ledger.path).read_bytes(), before)

    def start_second_attempt(self):
        ledger = Ledger(self.state)
        records = [event for event in ledger.read_events() if event.get("node") == "impl-1"
                   and event["type"] in ("claim", "route", "submit", "receipt")]
        ledger.append_many([dict(event, attempt=2, fence=2) for event in records])

    def assert_second_attempt_accepted(self):
        self.start_second_attempt()
        code, row = self.accept_cli(self.runner, self.reviews)
        self.assertEqual((code, row["accepted"], row["reason"]), (0, True, None))
        event = row["ledger_event"]
        self.assertEqual((event["type"], event["attempt"], event["fence"]), ("accept", 2, 2))

    def test_p1_late_security_cannot_reopen_attempt(self):
        self.reject_then_add_security()
        before = self.ledger_bytes()
        code, row = self.accept_cli(self.runner, self.reviews)
        with self.subTest(entry="accept"):
            self.assertEqual((code, row["accepted"], row["reason"]), (1, False, SHORTFALL))
            self.assertEqual(self.ledger_bytes(), before)
        with self.subTest(entry="open-pr"):
            code, row = self.open_pr_cli(self.runner)
            self.assertEqual((code, row["opened"], row["reason"]), (1, False, "missing_accept"))
            self.assert_no_publish()

    def test_k1_later_accept_cannot_override_reject(self):
        self.reject_then_add_security()
        ledger = Ledger(self.state)
        revision = dict(repo=self.REPO, commit=self.base_sha, sha=self.tip, diff_sha256=self.diff)
        ledger.append_many([
            dict(revision, type="accept", node="impl-1", node_type="implement", attempt=1, fence=1,
                 risk=self.TIER, status="accepted", exit_code=0, family="openai"),
            dict(revision, type="reject", node=self.reviews[2], node_type="review"),
        ])
        # Each entry point sees the same history, even if another appends a refusal.
        retry = Ledger(str(shutil.copytree(self.state, self.root / "retry")))
        public = Ledger(str(shutil.copytree(self.state, self.root / "public")))
        with self.subTest(entry="accept"):
            self.assert_refused_without_write(retry)
        with self.subTest(entry="open_pr"):
            result = self.open_pr(public)
            self.assertEqual((result.ok, result.reason), (False, "missing_accept"))
        with self.subTest(entry="open-pr"):
            code, row = self.open_pr_cli(self.runner)
            self.assertEqual((code, row["opened"], row["reason"]), (1, False, "missing_accept"))
        self.assert_no_publish()

    def test_p4_corrupt_ledger_allows_retry(self):
        for role in ROLES:
            self.add_review(role)
        ledger = _FailOneRead(self.state, 5)
        self.assert_refused_without_write(ledger, "corrupt_ledger")
        result = self.accept_writer(ledger)
        self.assertTrue(result.ok, result.reason)
        self.assertEqual((result.ledger_event["attempt"], result.ledger_event["fence"]), (1, 1))

    def test_x1_shortfall_read_error_preserves_both_outcomes(self):
        self.reject_then_add_security()
        ledger = _FailOneRead(self.state, 1, OSError)
        self.assert_refused_without_write(ledger, "corrupt_ledger")
        self.assertEqual(ledger.reads, 1)
        self.assert_refused_without_write(ledger)

        self.start_second_attempt()
        ledger = _FailOneRead(self.state, 1, OSError)
        self.assert_refused_without_write(ledger, "corrupt_ledger", attempt=2, fence=2)
        self.assertEqual(ledger.reads, 1)
        result = self.accept_writer(ledger, attempt=2, fence=2)
        self.assertTrue(result.ok, result.reason)

    def test_c1_new_writer_attempt_can_pass(self):
        self.reject_then_add_security()
        self.assert_second_attempt_accepted()
        code, row = self.open_pr_cli(self.runner)
        self.assertEqual((code, row["opened"], row["reason"]), (0, True, None))

    def test_c2_plan_failure_reject_is_permanent(self):
        for role in ROLES:
            self.add_review(role)
        ledger = Ledger(self.state)
        with mock.patch("workro.cli._scheduler_for", side_effect=GraphError("synthetic plan failure")) as build:
            result = self.accept_writer(ledger)
        self.assertTrue(build.called)
        self.assertEqual((result.ok, result.reason), (False, SHORTFALL))
        self.assert_recorded_reject()
        self.assert_refused_without_write(ledger)
        self.assert_second_attempt_accepted()

    def test_duplicate_reviewer_family_keeps_original_reason(self):
        for role in ROLES:
            self.add_review(role)
        code, row = self.accept_cli(self.runner, [self.reviews[0], self.reviews[0], self.reviews[2]])
        self.assertEqual((code, row["reason"]), (1, "duplicate_reviewer_family"))
        self.assert_recorded_reject("duplicate_reviewer_family")
        self.assert_refused_without_write(Ledger(self.state), "duplicate_reviewer_family")

    def test_omitted_or_partial_ids_keep_existing_accept_behavior(self):
        self.reject_then_add_security()
        ledger = Ledger(self.state)
        for attempt, fence in ((None, None), (1, None), (None, 1)):
            with self.subTest(attempt=attempt, fence=fence):
                result = self.accept_writer(ledger, attempt=attempt, fence=fence)
                self.assertTrue(result.ok, result.reason)
                self.assertEqual((result.ledger_event.get("attempt"), result.ledger_event.get("fence")),
                                 (attempt, fence))

    def test_only_matching_writer_attempt_and_fence_count(self):
        for role in ROLES:
            self.add_review(role)
        ledger = Ledger(self.state)
        reject = dict(type="reject", node="impl-1", node_type="implement", repo=self.REPO,
                      reason=SHORTFALL, attempt=1, fence=1)
        ledger.append_many([dict(reject, node="other"), dict(reject, node_type="review"),
                            dict(reject, attempt=2), dict(reject, fence=2)])
        result = self.accept_writer(ledger)
        self.assertTrue(result.ok, result.reason)
        self.assertTrue(self.open_pr(ledger).ok)
