"""High-tier decisions against synthetic writer and review evidence."""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from tests import test_high_risk_gates
from tests._helpers_accept_exec import _seed_writer_accept
from tests.test_accept_remote_guard import _ANTHROPIC, _GOOGLE, _high_risk_evidence, _py
from tests.test_high_risk_gates import _HighRiskCliCase, _XAI
from tests.test_review_cloud_branch import _CloudReviewHarness
from tests.test_workro_run import _WorkroRunRealEndToEndBase
from workro import accept, exec_local, ship
from workro.ledger import Ledger
from workro.scheduler import GraphError


ROLES = ("blind_primary", "blind_secondary", "security")
REVIEWERS = (_ANTHROPIC, _GOOGLE, _XAI, ("cursor-synthetic", "cursor"))


class _ReviewedWriterCase(_HighRiskCliCase):
    REPO = "owner/demo-repo"
    TIER = "high"

    def setUp(self):
        super().setUp()
        with mock.patch.object(test_high_risk_gates, "RISK", self.TIER):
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
            dict(type="handover", node=node, node_type="review", repo=self.REPO, risk=self.TIER, graph=json.dumps(graph)),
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

    def local_accept(self, root, risk, supplied):
        local = Ledger(str(shutil.copytree(self.state, root / "local")))
        return accept.accept_worker_result(
            ledger=local, worker_path=self.writer, repo=self.REPO, base_sha=self.base_sha,
            node="impl-1", risk=risk, owned_files=["src/app.py"], review_nodes=supplied,
            repo_policy=dict(repo=self.REPO, verify_commands=[_py("pass")]))

    def ship_coverage(self, root, risk, supplied):
        """The ship decision for a recorded writer accept: its coverage lines, or the refusal code."""
        ledger = Ledger(str(shutil.copytree(self.state, root / "ship")))
        _seed_writer_accept(ledger, node="impl-1", repo=self.REPO, base_sha=self.base_sha,
                            tip_sha=self.tip, diff_sha256=self.diff, family="openai")
        task = ship.Task(7, self.tip, self.base_sha, risk, ["src/app.py"], ledger.state_dir,
                         [f"{node}.json" for node in supplied])
        try:
            return ship.coverage(self.REPO, task, self.diff)
        except ship.Refused as refused:
            return str(refused)

    def check_gates(self, *, allowed, reason="insufficient_high_risk_reviews", risk="high", ship_refusal=None):
        # Give each gate independent writer state, including a recorded accept for ship.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(os.path.realpath(temp))
            supplied = self.reviews[:3]
            with self.subTest(gate="local", allowed=allowed):
                result = self.local_accept(root, risk, supplied)
                self.assertEqual((result.ok, result.reason), (allowed, None if allowed else reason))
            with self.subTest(gate="remote", allowed=allowed):
                result = self.remote_accept(root, risk, self.tip)
                self.assertEqual((result.accepted, result.reason), (allowed, "ok" if allowed else reason))
            with self.subTest(gate="ship", allowed=allowed):
                covered = self.ship_coverage(root, risk, supplied)
                if allowed and ship_refusal is None:
                    self.assertEqual(len(covered), 3)
                else:
                    self.assertEqual(covered, ship_refusal or ("insufficient_families" if risk == "high" else "risk_mismatch"))


class ReviewRoleTests(_ReviewedWriterCase):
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

    def test_security_can_reuse_a_blind_family(self):
        self.add_review("blind_primary")
        self.add_review("blind_secondary")
        self.add_review("security", reviewer=_ANTHROPIC)
        self.check_gates(allowed=True)

    def test_security_can_share_with_secondary_regardless_of_review_order(self):
        self.add_review("security", reviewer=_GOOGLE)
        self.add_review("blind_primary", reviewer=_ANTHROPIC)
        self.add_review("blind_secondary", reviewer=_GOOGLE)
        self.check_gates(allowed=True)

    def test_blind_reviews_must_still_differ(self):
        self.add_review("blind_primary")
        self.add_review("blind_secondary", reviewer=_ANTHROPIC)
        self.add_review("security")
        self.check_gates(allowed=False, reason="duplicate_reviewer_family")

    def test_missing_security_role_cannot_authorize_sharing(self):
        self.add_review("blind_primary")
        self.add_review("blind_secondary")
        self.add_review(None, reviewer=_ANTHROPIC)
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

    def test_passing_alias_counts_at_accept_but_not_at_ship(self):
        self.add_review("blind_primary")
        self.add_review("blind_secondary")
        self.add_review("security", verdict_value="pass")
        self.check_gates(allowed=True, ship_refusal="verdict_not_approve")

    def restart_reviews(self, writer_only):
        shutil.rmtree(self.state)
        shutil.copytree(writer_only, self.state)
        for node in self.reviews:
            shutil.rmtree(self.root / f"review-wt-{node}")
        self.reviews = []

    def test_f7_ship_accepts_only_approve_from_every_role(self):
        writer_only = shutil.copytree(self.state, self.root / "writer-only")
        for role in ("security", "blind_secondary"):
            for alias in ("pass", "ok", "go", "approved"):
                with self.subTest(role=role, alias=alias), tempfile.TemporaryDirectory() as temp:
                    self.restart_reviews(writer_only)
                    for name in ROLES:
                        self.add_review(name, verdict_value=alias if name == role else "approve")
                    refusal = self.ship_coverage(Path(os.path.realpath(temp)), "high", self.reviews)
                    self.assertEqual(refusal, "verdict_not_approve")
        self.restart_reviews(writer_only)
        for name in ROLES:
            self.add_review(name)
        self.check_gates(allowed=True)

    def test_remote_review_head_must_match_recorded_writer_head(self):
        for role in ROLES:
            self.add_review(role)
        with tempfile.TemporaryDirectory() as temp:
            result = self.remote_accept(Path(os.path.realpath(temp)), "high", self.base_sha)
        self.assertEqual((result.accepted, result.reason), (False, "tip_mismatch"))


class NormalTierTests(_ReviewedWriterCase):
    TIER = "normal"

    def decisions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(os.path.realpath(temp))
            accepted = self.local_accept(root, self.TIER, self.reviews)
            event = accepted.ledger_event or {}
            return ((accepted.ok, accepted.reason, accepted.detail, event.get("type"), event.get("risk")),
                    self.ship_coverage(root, self.TIER, self.reviews))

    def test_f8_plan_build_error_leaves_normal_tier_decisions_unchanged(self):
        self.add_review(None)
        line = (f"family=anthropic range={self.base_sha}..{self.tip} diff={self.diff} "
                f"verdict=review-0.json model={_ANTHROPIC[0]}")
        expected = ((True, None, None, "accept", "normal"), [line])
        self.assertEqual(self.decisions(), expected)
        for failure in (GraphError("synthetic plan failure"), RuntimeError("synthetic plan failure")):
            with self.subTest(failure=type(failure).__name__), \
                    mock.patch("workro.cli._scheduler_for", side_effect=failure) as build:
                self.assertEqual(self.decisions(), expected)
                self.assertTrue(build.called)

    def test_normal_tier_without_reviews_keeps_its_refusal(self):
        with tempfile.TemporaryDirectory() as temp:
            refused = self.local_accept(Path(os.path.realpath(temp)), self.TIER, [])
        self.assertEqual((refused.ok, refused.reason, refused.detail),
                         (False, "missing_review_evidence", "risk=normal requires at least 1 accepted review node(s)"))


class SecurityLegRoutingTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    def test_f5_security_leg_opens_pr_without_a_third_family(self):
        branch = "workro/high-impl"
        tip = self._setup_high_risk_stack(branch, third_reviewer=False)
        orca = json.loads(self.orca_state.read_text())
        self.orca_state.write_text(json.dumps(dict(orca, decisions=["approve"] * 3)))
        args = ("high", {"FAKE_WAIT_COMMIT": tip, "FAKE_BRANCH": branch}, ["--risk", "high"])
        for attempt in ("first run", "resume"):
            with self.subTest(attempt=attempt):
                process = self._run_real_driver(*args)
                if attempt == "first run":
                    self.assertEqual(process.returncode, 0, process.stderr)
                else:
                    self.assertEqual(process.returncode, 1, process.stderr)
                    self.assertIn("remote accept guard refused high-impl: already_accepted", process.stderr)
                events = Ledger(str(self.state_dir)).read_events()
                reviews = [e for e in events if e.get("node", "").startswith("high-rev")]
                submitted = {e["node"]: e["family"] for e in reviews if e["type"] == "submit"}
                self.assertEqual(submitted, {"high-rev-blind_primary": "anthropic", "high-rev-blind_secondary": "xai",
                                             "high-rev-security": "anthropic"})
                self.assertEqual(sum(e["type"] == "submit" for e in reviews), 3)
                self.assertEqual(sum(e["type"] == "receipt" and e.get("status") == "completed" for e in reviews), 3)
                starts = [json.loads(line) for line in self.orca_log.read_text().splitlines()]
                starts = [call for call in starts if call[:2] == ["orchestration", "worker-start"] and "--help" not in call]
                self.assertEqual(len(starts), 3)
                writer = [e for e in events if e.get("node") == "high-impl" and e["type"] in ("accept", "reject", "pr_opened")]
                self.assertEqual([e["type"] for e in writer], ["accept", "pr_opened"])
                self.assertEqual(dict(zip(writer[0]["review_nodes"], writer[0]["review_families"])), submitted)
                created = [call for call in map(json.loads, self.gh_log.read_text().splitlines()) if call["argv"][:2] == ["pr", "create"]]
                self.assertEqual(len(created), 1)
                self.assertIn("因无其他可用家族，安全审查与一位盲审共用 anthropic 家族，两位盲审来自不同家族。", created[0]["body"].splitlines())
