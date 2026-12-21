"""High-tier acceptance after security revocation or without a recorded writer commit."""

import os
from pathlib import Path
import shutil
import tempfile
import unittest

from tests import test_accept_remote_guard as remote
from tests.test_review_cloud_branch import _CloudReviewHarness
from tests.test_s1a_accept_integrity import _LocalDecisionCase
from tests.test_s1a_review_roles import ROLES
from workro import accept, accept_policy, dispatch, exec_local, plan_check
from workro.ledger import Ledger


class SecurityRevocationTests(_LocalDecisionCase):
    def test_r1_revoked_security_rejects_writer_and_blocks_open_pr(self):
        for role in ROLES:
            self.add_review(role)
        code, row = self.accept_cli(self.runner, self.reviews)
        self.assertEqual((code, row["accepted"]), (0, True))

        ledger = Ledger(self.state)
        accepted = ledger.read_events()[-1]
        self.assertEqual((accepted["type"], accepted["node"], accepted["risk"]), ("accept", "impl-1", "high"))
        binding = dict(repo=self.REPO, commit=self.base_sha, sha=self.tip, diff_sha256=self.diff)
        self.assertEqual({key: accepted[key] for key in binding}, binding)
        security = self.reviews[ROLES.index("security")]
        ledger.append(dict(binding, type="reject", node=security, node_type="review"))
        code, row = self.accept_cli(self.runner, self.reviews)
        self.assertEqual((code, row["accepted"], row["reason"]), (1, False, "verdict_digest_mismatch"))
        decision = ledger.read_events()[-1]
        self.assertEqual((decision["type"], decision["node"], decision["node_type"], decision["reason"]),
                         ("reject", "impl-1", "implement", row["reason"]))
        self.assertEqual({key: decision[key] for key in binding}, binding)

        # Both entry points must see the writer reject as their latest decision.
        public = Ledger(str(shutil.copytree(self.state, self.root / "public")))
        code, pr = self.open_pr_cli(self.runner)
        self.assertEqual((code, pr["opened"], pr["reason"]), (1, False, "missing_accept"))
        result = self.open_pr(public)
        self.assertEqual((result.ok, result.reason), (False, "missing_accept"))
        self.assert_no_publish()


class RemoteWriterTests(unittest.TestCase):
    def test_r2_remote_accept_uses_resolved_task_tip_without_recorded_commit(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(os.path.realpath(temp))
            info = remote._remote_repo(root)
            writer = "run-impl"
            repo = "owner/demo-repo"

            def resolve_tip(branch):
                self.assertEqual(branch, info["branch"])
                return plan_check.resolve_remote_tip(
                    "git", info["bare_url"], None, branch, str(info["reg_repo"]),
                    sh=lambda argv, env, **kw: accept.default_runner(argv, env=env, **kw),
                    fail=lambda message, *_: self.fail(message),
                )

            for case, reviewers, review_diff, reason in (
                ("matching", remote._REVIEWERS, None, "ok"),
                ("wrong_diff", remote._REVIEWERS, "f" * 64, "diff_sha_mismatch"),
                ("missing_security", remote._REVIEWERS[:2], None, "insufficient_high_risk_reviews"),
            ):
                with self.subTest(case=case):
                    harness = _CloudReviewHarness(root / case, push_url=info["bare_url"], reg_repo=info["reg_repo"])
                    ledger = Ledger(str(harness.env.state_dir))
                    overrides = {"submit": {"branch": info["branch"], "risk": "high"}, "receipt": {"commit": None}}
                    remote._high_risk_evidence(ledger, writer, info, reviewers, review_diff=review_diff,
                                               dispatch_overrides={writer: overrides})
                    submit, receipt, bad = dispatch.latest_node(ledger.read_events(), writer)
                    self.assertNotIn("commit", submit)
                    self.assertNotIn("commit", receipt)
                    tip, base, _, branch, _, _ = accept_policy.writer_revision(
                        writer, submit, receipt, bad, True, repo, "main", "high", resolve_tip,
                    )
                    self.assertEqual(tip, info["tip"])
                    result = exec_local.accept_remote_writer(
                        state_dir=ledger.state_dir, config_dir=harness.env.config_dir, repo_key=repo,
                        branch=branch, expected_base=base, tip_sha=tip, allowed_files=["app.txt"],
                        verify_commands=[remote._py("pass")], timeout_s=30, ledger=ledger, node=writer,
                    )
                    self.assertEqual((result.accepted, result.reason), (reason == "ok", reason))
                    self.assertTrue(result.decision["diff_sha256_compared"])
                    decision = ledger.read_events()[-1]
                    self.assertEqual((decision["node"], decision["reason"]), (writer, f"remote_accept_{reason}"))
                    if result.accepted:
                        self.assertEqual((decision["type"], decision["commit"], decision["sha"], decision["diff_sha256"]),
                                         ("accept", info["base"], info["tip"], info["diff_sha"]))
                        self.assertEqual(decision["review_nodes"], remote._REVIEW_NODES)
                        self.assertEqual(decision["review_families"], [family for _, family in reviewers])
                    else:
                        self.assertEqual(decision["type"], "reject")
