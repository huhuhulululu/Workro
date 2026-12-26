"""The review tier follows the strictest record and the files that really changed; a failed blind seat is named at once."""

from __future__ import annotations

from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from tests import test_accept_remote_guard as guard
from tests.test_review_cloud_branch import _CloudReviewHarness
from workro import accept, accept_policy, exec_local
from workro.ledger import Ledger

REPO = "owner/demo-repo"
WORKFLOW = ".github/workflows/check.yml"
ONE, THREE = [guard._ANTHROPIC], list(guard._REVIEWERS)
MALFORMED = (None, "src/", {"src/": True}, ["src/", 1], [""], [" src/"], ["/src"], ["../src"])


class _TempCase(unittest.TestCase):
    def temp_root(self) -> Path:
        temp = tempfile.TemporaryDirectory(prefix="workro-s10-tier-")
        self.addCleanup(temp.cleanup)
        return Path(os.path.realpath(temp.name))


class WriterTierTests(_TempCase):
    def test_strictest_row_decides_in_both_orders(self):
        handover, submit = {"type": "handover", "node": "writer"}, {"type": "submit", "node": "writer", "status": "submitted"}
        reasons = {"small": None, "normal": "missing_passing_review", "high": "insufficient_high_risk_reviews"}
        for first, second, tier in (
            ("small", "small", "small"), ("small", "normal", "normal"), ("small", "high", "high"),
            ("normal", "normal", "normal"), ("normal", "high", "high"), ("high", "high", "high"),
            (None, "small", "small"), (None, "normal", "normal"), (None, "high", "high"), (None, None, "normal"),
        ):
            for handover_risk, submit_risk in ((first, second), (second, first)):
                # The last order is an earlier submit of the same writer that a later one must not lower.
                rows = [{**handover, "risk": handover_risk}, {**submit, "risk": submit_risk}]
                for order in (rows, rows[::-1], [{**submit, "risk": handover_risk}, {**submit, "risk": submit_risk}]):
                    with self.subTest(order=[(row["type"], row["risk"]) for row in order]):
                        ledger = Ledger(str(self.temp_root()))
                        ledger.append_many([{key: value for key, value in row.items() if value} for row in order])
                        self.assertEqual(accept.remote_high_risk_review_proof(
                            ledger, ledger.read_events(), node="writer", repo=REPO,
                            base="a" * 40, tip="b" * 40, diff="c" * 64), ({}, reasons[tier]))


class HighRiskPathTests(unittest.TestCase):
    def test_entry_matches_itself_and_everything_below(self):
        doc = {"repos": {REPO: {"high_risk_paths": ["src/core.py", "./infra/", "Docs/caf\u00e9", "conf/*.toml"]}}}
        listed = accept_policy.read_high_risk_paths(doc, REPO)
        for path, expected in (
            (WORKFLOW, True), (".github/workflows/sub/x.yml", True), (".github/dependabot.yml", False),
            ("scripts/deploy.sh", True), ("scripts/deploy-all/run.sh", True), ("scripts/leak_scan.py", False),
            ("src/core.py", True), ("SRC/Core.py", True), ("src/core.pyi", False), ("infra/a/b.tf", True),
            ("infrastructure/a.tf", False), ("docs/cafe\u0301/menu.md", True), ("conf/app.toml", True),
            ("conf/app.toml/part", True), ("conf/app.ini", False),
        ):
            with self.subTest(path=path):
                self.assertIs(accept_policy.is_high_risk_path(path, listed), expected)


class ChangedPathAcceptTests(_TempCase):
    def attempt(self, changed, models, *, risk="normal", policy=None):
        """Accept a writer that changed app.txt and ``changed``; return the result and a function that opens its PR."""
        root = self.temp_root()
        info = guard._remote_repo(root, extra_tip_files={changed: "changed\n"})
        harness = _CloudReviewHarness(root / "env", push_url=info["bare_url"], reg_repo=info["reg_repo"])
        policy_path = Path(harness.env.config_dir) / "accept-policy.json"
        if policy is not None:
            policy_path.write_text(json.dumps(policy), encoding="utf-8")
        self.ledger = Ledger(str(harness.env.state_dir))
        guard._high_risk_evidence(self.ledger, "run-impl", info, models, risk=risk)
        result = exec_local.accept_remote_writer(
            state_dir=self.ledger.state_dir, config_dir=str(harness.env.config_dir), repo_key=REPO, branch=info["branch"],
            expected_base=info["base"], tip_sha=info["tip"], allowed_files=["app.txt", changed],
            verify_commands=[guard._py("pass")], timeout_s=30.0, ledger=self.ledger, node="run-impl")
        body = root / "body.md"
        body.write_text("body\n", encoding="utf-8")
        self.gh = []

        def runner(argv, *, cwd=None, env=None, timeout=None):
            if argv[0] != "gh":
                return accept.default_runner(argv, cwd=cwd, env=env, timeout=timeout)
            self.gh.append(list(argv[:3]))
            url = f"https://github.com/{REPO}/pull/7"
            if argv[:3] == ["gh", "pr", "create"]:
                return accept.CommandResult(0, url + "\n", "")
            return accept.CommandResult(0, json.dumps(dict(
                number=7, url=url, state="OPEN", headRefName=info["branch"], headRefOid=info["tip"], baseRefName="main",
                isCrossRepository=False, headRepository=dict(name="demo-repo"), headRepositoryOwner=dict(login="owner"))), "")

        return result, lambda: accept.open_remote_pr(
            ledger=self.ledger, node="run-impl", repo=REPO, branch=info["branch"], base_branch="main", base_sha=info["base"],
            tip_sha=info["tip"], title="t", body_file=body, push_url=info["bare_url"], runner=runner)

    def assert_refused(self, result, reason):
        self.assertEqual((result.accepted, result.reason), (False, reason), result.decision)
        self.assertEqual(self.ledger.read_events()[-1]["reason"], f"remote_accept_{reason}")

    def test_changed_high_risk_path_needs_three_reviews_below_tier_high(self):
        listed = {"repos": {REPO: {"high_risk_paths": ["infra/"]}}}
        for risk, changed, models, policy in (
            ("normal", WORKFLOW, ONE, None), ("small", WORKFLOW, [], None), ("normal", "scripts/deploy_all.sh", ONE, {}),
            ("normal", WORKFLOW, ONE, {"repos": {"owner/other": {}}}), ("normal", "infra/main.tf", ONE, listed),
        ):
            with self.subTest(risk=risk, changed=changed, policy=policy):
                result, open_pr = self.attempt(changed, models, risk=risk, policy=policy)
                self.assert_refused(result, "insufficient_high_risk_reviews")
                self.assertEqual((open_pr().reason, self.gh), ("missing_accept_record", []))

    def test_three_seats_accept_a_changed_workflow_and_open_its_pull_request(self):
        result, open_pr = self.attempt(WORKFLOW, THREE)
        self.assertTrue(result.accepted, result.decision)
        self.assertEqual(self.ledger.read_events()[-1]["review_nodes"], guard._REVIEW_NODES)
        self.assertNotIn(WORKFLOW, json.dumps(result.decision) + json.dumps(self.ledger.read_events()))
        opened = open_pr()
        self.assertTrue(opened.ok, opened)
        self.assertEqual(self.gh.count(["gh", "pr", "create"]), 1)

    def test_pull_request_checks_the_three_reviews_again(self):
        result, open_pr = self.attempt(WORKFLOW, THREE)
        self.assertTrue(result.accepted, result.decision)
        report = next(event["report_path"] for event in self.ledger.read_events()
                      if event["type"] == "receipt" and event["node"] == "review-2")
        Path(self.ledger.state_dir, report).unlink()
        self.assertEqual((open_pr().reason, self.gh), ("insufficient_high_risk_reviews", []))

    def test_a_file_beside_the_high_risk_paths_needs_no_more_than_before(self):
        policy = {"repos": {REPO: {"high_risk_paths": ["infra/"]}}}
        for risk, changed, models in (("normal", ".github/labels.yml", ONE), ("normal", "scripts/release.sh", ONE),
                                      ("small", "infrastructure.md", [])):
            with self.subTest(changed=changed):
                result, open_pr = self.attempt(changed, models, risk=risk, policy=policy)
                self.assertTrue(result.accepted, result.decision)
                self.assertTrue(open_pr().ok)

    def test_malformed_list_refuses(self):
        for value in MALFORMED:
            with self.subTest(value=value):
                result, _ = self.attempt("notes.txt", THREE, policy={"repos": {REPO: {"high_risk_paths": value}}})
                self.assert_refused(result, "high_risk_paths_invalid")


class ReviewSeatTests(_TempCase):
    BINDING = (REPO, "a" * 40, "b" * 40)

    def review(self, allowed, drive=None, *, risk="normal", pinned=None):
        root = self.temp_root()
        history = Ledger(str(root / "state"))
        run_dir = root / "run"
        run_dir.mkdir()
        if pinned is not None:
            (run_dir / "accept").mkdir()
            (run_dir / "accept" / "accept-policy.json").write_text(json.dumps(pinned), encoding="utf-8")
        self.handovers = {}

        def approve(review, handover, _spec, on_routed):
            if on_routed:
                on_routed()
            self.handovers[review] = handover
            path = Path(exec_local.verdict_path_for(history.state_dir, review, review, 1))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(dict(zip(("repo", "base", "tip"), self.BINDING), diff_sha256="c" * 64,
                                            verdict="approve")), encoding="utf-8")
            common = dict(node=review, node_type="review", attempt=1, fence=1)
            history.append_many([
                dict(common, type="submit", status="submitted", state="submitted"),
                dict(common, type="receipt", status="completed", state="completed", exit_code=0,
                     report_path=os.path.relpath(path, history.state_dir))])

        def run(review, handover, spec, on_routed):
            if drive is not None:
                drive(review)
            approve(review, handover, spec, on_routed)

        # Without a pinned policy the configured directory counts; here it holds no file.
        with mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(root / "config")}):
            return accept.review_revision(
                history, run_dir / "review-state.json", {}, "rev", self.BINDING, "target", writer=("impl", risk, "openai"),
                writer_worktree=None, handed_at="2026-12-14T10:00:00Z", data_level="normal", goal="goal",
                allowed_files=allowed, verify_commands=["true"], drive=run, budget=lambda _placement: "300s")

    def test_allowed_high_risk_path_sends_the_three_seats(self):
        pinned = {"repos": {REPO: {"high_risk_paths": ["infra/"]}}}
        for allowed, policy, seats in (
            (["src/app.py", WORKFLOW], None, 3), ([".github/**"], None, 3), (["scripts/deploy.sh"], {}, 3),
            (["infra/main.tf"], pinned, 3), (["infra/main.tf"], None, 1), (["src/app.py", "docs/a.md"], pinned, 1),
        ):
            with self.subTest(allowed=allowed, policy=policy):
                passed, rejected = self.review(allowed, pinned=policy)
                roles = ("blind_primary", "blind_secondary", "security")
                self.assertEqual([review for review, _ in passed], [f"rev-{role}" for role in roles] if seats == 3 else ["rev"])
                self.assertEqual(rejected, [])
                self.assertEqual({row["risk_tier"] for row in self.handovers.values()}, {"high" if seats == 3 else "normal"})
                if seats == 3:
                    self.assertEqual({row["review_role"] for row in self.handovers.values()}, set(roles))
                    self.assertEqual(list(self.handovers)[-1], "rev-security")

    def test_malformed_list_stops_before_a_seat_is_sent(self):
        for pinned in (*({"repos": {REPO: {"high_risk_paths": value}}} for value in MALFORMED), {"repos": []}, {"repos": {REPO: []}}):
            with self.subTest(pinned=pinned), self.assertRaisesRegex(accept.ReviewRejected, "^high_risk_paths_invalid: "):
                self.review(["src/app.py"], lambda review: self.fail(review), pinned=pinned)

    def test_failed_blind_seat_is_named_before_the_slow_seat_returns(self):
        secret = "ghp_" + "a" * 36
        for failing, slow in (("rev-blind_primary", "rev-blind_secondary"), ("rev-blind_secondary", "rev-blind_primary")):
            for error, shown in ((RuntimeError(f"lane\nlost {secret}"), "lane lost [REDACTED]"), (SystemExit(7), "exit code 7"),
                                 (accept.MalformedVerdict("bad shape"), "malformed_verdict: bad shape")):
                with self.subTest(failing=failing, error=type(error).__name__):
                    stderr, seen = io.StringIO(), {}

                    def drive(review):
                        if review == failing:
                            raise error
                        deadline = time.monotonic() + 10
                        while "\n" not in stderr.getvalue() and time.monotonic() < deadline:
                            time.sleep(0.01)
                        seen[review] = stderr.getvalue()

                    # The primary seat reports its route first, so a slow primary must not hold back the secondary.
                    with redirect_stderr(stderr), mock.patch.object(accept_policy, "Event", _OpenEvent):
                        if isinstance(error, accept.MalformedVerdict):
                            self.assertEqual(self.review(["app.py"], drive, risk="high"), (None, []))
                        else:
                            with self.assertRaises(type(error)) as caught:
                                self.review(["app.py"], drive, risk="high")
                            self.assertIs(caught.exception, error)
                    self.assertEqual(len(seen[slow].splitlines()), 1)
                    self.assertIn(f"{failing} failed: {shown};", seen[slow])
                    self.assertEqual(stderr.getvalue(), seen[slow])
                    self.assertEqual(list(self.handovers), [slow])


class _OpenEvent:
    """The routing gate between the blind seats, already open."""

    def set(self):
        pass

    def wait(self):
        return True


if __name__ == "__main__":
    unittest.main()
