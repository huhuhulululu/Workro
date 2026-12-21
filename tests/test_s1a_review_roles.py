"""High-tier decisions against synthetic writer and review evidence."""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

from tests._helpers_accept_exec import _seed_writer_accept
from tests.test_accept_remote_guard import _ANTHROPIC, _GOOGLE, _high_risk_evidence, _py
from tests.test_high_risk_gates import _HighRiskCliCase, _XAI
from tests.test_review_cloud_branch import _CloudReviewHarness
from workro import accept, exec_local, ship
from workro.ledger import Ledger


ROLES = ("blind_primary", "blind_secondary", "security")
REVIEWERS = (_ANTHROPIC, _GOOGLE, _XAI, ("cursor-synthetic", "cursor"))


class ReviewRoleTests(_HighRiskCliCase):
    REPO = "owner/demo-repo"

    def setUp(self):
        super().setUp()
        self.intake_high_risk()
        self.runner, self.calls = self.make_runner()
        self.writer = self.dispatch_writer(self.runner)
        self.tip = self.commit_writer(self.writer, "def answer():\n    return 42\n")
        self.report_writer()
        self.diff, _, error = accept.compute_diff_sha256(self.writer, self.base_sha, self.tip)
        self.assertIsNone(error)
        self.reviews = []

    def add_review(self, role, *, writer="impl-1", reviewer=None, verdict_value="approve"):
        index = len(self.reviews)
        node = f"review-{index}"
        model, family = reviewer or REVIEWERS[index]
        graph = dict(item_ref=node, kind="review")
        if role is not None:
            graph["review_role"] = role
        report = f"{node}.json"
        verdict = dict(repo=self.REPO, base=self.base_sha, tip=self.tip, diff_sha256=self.diff, verdict=verdict_value)
        (Path(self.state) / report).write_text(json.dumps(verdict), encoding="utf-8")
        common = dict(node=node, node_type="review", repo=self.REPO, family=family, model=model,
                      attempt=1, fence=1, sample_ref=f"sess-{node}")
        Ledger(self.state).append_many([
            dict(type="handover", node=node, node_type="review", repo=self.REPO, risk="high", graph=json.dumps(graph)),
            dict(type="graph_accepted", node=node, writer_node_id=writer),
            dict(common, type="submit", status="submitted", sha=self.base_sha),
            dict(common, type="receipt", status="completed", exit_code=0, report_path=report),
        ])
        self.assertEqual(self.seed_review(self.writer, self.tip, node, (model, family), verdict_value=verdict_value), self.diff)
        self.reviews.append(node)

    def remote_accept(self, root, risk, recorded_tip):
        bare = root / "remote.git"
        self.git(self.writer, "init", "--bare", str(bare))
        branch = "workro/impl-1"
        self.git(self.writer, "push", str(bare), f"{self.base_sha}:refs/heads/main", f"HEAD:refs/heads/{branch}")
        harness = _CloudReviewHarness(root / "env", push_url=bare.as_uri(), reg_repo=self.repo_dir)
        ledger = Ledger(str(harness.env.state_dir))
        _high_risk_evidence(ledger, "impl-1", dict(base=self.base_sha, tip=recorded_tip), [], risk=risk,
                            dispatch_overrides={"impl-1": {"submit": {"risk": "high"}}})
        ledger.append_many([e for e in Ledger(self.state).read_events()
                            if e.get("node") in self.reviews and e["type"] != "accept"])
        for node in self.reviews:
            shutil.copy(Path(self.state) / f"{node}.json", ledger.state_dir)
        return exec_local.accept_remote_writer(
            state_dir=ledger.state_dir, config_dir=harness.env.config_dir, repo_key=self.REPO, branch=branch,
            expected_base=self.base_sha, tip_sha=self.tip, allowed_files=["src/app.py"], verify_commands=[_py("pass")],
            timeout_s=30, ledger=ledger, node="impl-1")

    def check_gates(self, *, allowed, reason="insufficient_high_risk_reviews", risk="high"):
        # Give each gate independent writer state, including a recorded accept for ship.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(os.path.realpath(temp))
            supplied = self.reviews[:3]
            with self.subTest(gate="local", allowed=allowed):
                local = Ledger(str(shutil.copytree(self.state, root / "local")))
                result = accept.accept_worker_result(
                    ledger=local, worker_path=self.writer, repo=self.REPO, base_sha=self.base_sha,
                    node="impl-1", risk=risk, owned_files=["src/app.py"], review_nodes=supplied,
                    repo_policy=dict(repo=self.REPO, verify_commands=[_py("pass")]))
                self.assertEqual((result.ok, result.reason), (allowed, None if allowed else reason))
            with self.subTest(gate="remote", allowed=allowed):
                result = self.remote_accept(root, risk, self.tip)
                self.assertEqual((result.accepted, result.reason), (allowed, "ok" if allowed else reason))
            with self.subTest(gate="ship", allowed=allowed):
                ledger = Ledger(str(shutil.copytree(self.state, root / "ship")))
                _seed_writer_accept(ledger, node="impl-1", repo=self.REPO, base_sha=self.base_sha,
                                    tip_sha=self.tip, diff_sha256=self.diff, family="openai")
                task = ship.Task(7, self.tip, self.base_sha, risk, ["src/app.py"], ledger.state_dir,
                                 [f"{node}.json" for node in supplied])
                if allowed:
                    self.assertEqual(len(ship.coverage(self.REPO, task, self.diff)), 3)
                else:
                    refusal = "insufficient_families" if risk == "high" else "risk_mismatch"
                    with self.assertRaisesRegex(ship.Refused, f"^{refusal}$"):
                        ship.coverage(self.REPO, task, self.diff)

    def test_f1_unlabelled_fourth_review(self):
        for role in (*ROLES, None):
            self.add_review(role)
        self.check_gates(allowed=False)

    def test_f2_unlabelled_review_during_verify_blocks_open_pr(self):
        for role in ROLES:
            self.add_review(role)

        def runner(argv, **kwargs):
            if list(argv[:2]) == [sys.executable, "-c"]:
                self.add_review(None)
            return self.runner(argv, **kwargs)

        code, row = self.accept_cli(runner, list(self.reviews))
        self.assertEqual(len(self.reviews), 4)
        pr_code, pr = self.open_pr_cli(self.runner)
        with self.subTest(gate="accept"):
            self.assertEqual((code, row["accepted"], row["reason"]), (1, False, "insufficient_high_risk_reviews"))
        with self.subTest(gate="open-pr"):
            self.assertFalse(any(cmd[:3] == ["gh", "pr", "create"] for cmd, _ in self.calls))
            self.assertEqual((pr_code, pr["opened"], pr["reason"]), (1, False, "missing_accept"))

    def test_f3_two_blind_reviews_need_security(self):
        self.add_review("blind_primary")
        self.add_review("blind_secondary")
        self.check_gates(allowed=False)
        self.add_review("security")
        self.check_gates(allowed=True)

    def test_security_cannot_replace_secondary(self):
        for role in ("blind_primary", "security", "security"):
            self.add_review(role)
        self.check_gates(allowed=False)

    def test_fourth_passing_blind_role_is_not_optional(self):
        for role in (*ROLES, "blind_primary"):
            self.add_review(role)
        self.check_gates(allowed=False)

    def test_security_cannot_reuse_a_blind_family(self):
        self.add_review("blind_primary")
        self.add_review("blind_secondary")
        self.add_review("security", reviewer=_ANTHROPIC)
        self.check_gates(allowed=False, reason="duplicate_reviewer_family")

    def test_security_must_review_this_writer(self):
        self.add_review("blind_primary")
        self.add_review("blind_secondary")
        self.add_review("security", writer="other-writer")
        self.check_gates(allowed=False)

    def test_unrelated_unlabelled_review_does_not_veto(self):
        for role in ROLES:
            self.add_review(role)
        self.add_review(None, writer="other-writer")
        self.check_gates(allowed=True)

    def test_lower_risk_cannot_bypass_recorded_high_tier(self):
        self.add_review("blind_primary")
        self.check_gates(allowed=False, risk="normal")

    def test_passing_security_verdict_alias_counts_at_all_gates(self):
        self.add_review("blind_primary")
        self.add_review("blind_secondary")
        self.add_review("security", verdict_value="pass")
        self.check_gates(allowed=True)

    def test_remote_review_head_must_match_recorded_writer_head(self):
        for role in ROLES:
            self.add_review(role)
        with tempfile.TemporaryDirectory() as temp:
            result = self.remote_accept(Path(os.path.realpath(temp)), "high", self.base_sha)
        self.assertEqual((result.accepted, result.reason), (False, "tip_mismatch"))
