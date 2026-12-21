"""High-tier three-role review enforcement (blind_primary, blind_secondary, security) and base retry guards."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests import (
    _helpers_accept_exec,
    test_accept_remote_guard,
    test_cli,
    test_high_risk_gates,
    test_scheduler,
    test_ship,
)
from workro import accept, accept_policy, accept_remote, cli, exec_local
from workro.ledger import Ledger
from workro.scheduler import (
    DEFAULT_CANDIDATE_FAMILIES,
    GraphError,
    Scheduler,
    generate_review_nodes,
    resolve_review_exclusion,
    validate_graph,
)

_ANTHROPIC = test_accept_remote_guard._ANTHROPIC
_GOOGLE = test_accept_remote_guard._GOOGLE
_OPENAI = test_accept_remote_guard._OPENAI
_XAI = test_accept_remote_guard._XAI
_THREE_REVIEWERS = test_accept_remote_guard._THREE_REVIEWERS


def _seed_split(ledger: Ledger, *, item_ref: str, repo: str, writer_node: dict, review_nodes: list[dict],
                base_sha: str | None = None) -> None:
    split_dir = Path(ledger.state_dir) / "handover-splits"
    split_dir.mkdir(parents=True, exist_ok=True)
    split = [writer_node, *review_nodes]
    raw = json.dumps(split, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    safe = hashlib.sha256(item_ref.encode("utf-8")).hexdigest()
    (split_dir / f"{safe}.json").write_bytes(raw)
    persisted = {"item_ref": item_ref, "kind": "implement", "acceptance": ["checks pass"], "data_level": "normal"}
    if base_sha is not None:
        persisted["base_sha"] = base_sha
    ledger.append_many([
        {
            "type": "handover",
            "node": item_ref,
            "repo": repo,
            "node_type": "implement",
            "risk": "high",
            "timestamp": "2026-12-09T10:00:00Z",
            "graph": json.dumps(persisted, ensure_ascii=True, separators=(",", ":")),
            "acceptance": ["checks pass"],
            "data_level": "normal",
            "split_sha256": digest,
        },
        {"type": "graph_accepted", "node": item_ref, "graph": item_ref},
    ])


class Goal1ThreeRoleRoutingTests(unittest.TestCase):
    """Goal 1: three pairwise-distinct non-writer roles; two non-writer families stop at routing without dispatch."""

    def test_goal1_three_roles_exclude_writer_and_each_other_pairwise(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-s1b-g1-") as raw_tmp:
            ledger = Ledger(os.path.realpath(raw_tmp))
            nodes = generate_review_nodes([test_scheduler.make_node("writer", risk="high")])
            scheduler = Scheduler(nodes, ledger, candidate_families={"openai", "anthropic", "google", "xai"})
            cw = scheduler.claim("writer", now=1)
            test_scheduler.record_bound_completion(
                ledger, scheduler, "writer", cw, now=2,
                actual={"family": "openai", "model": "gpt-5.4"},
            )
            excluded = {"openai"}
            assignments = (
                ("blind_primary", "anthropic", "claude-sonnet-4-6"),
                ("blind_secondary", "google", "gemini-3"),
                ("security", "xai", "grok-4"),
            )
            for now, (role, family, model) in enumerate(assignments, 3):
                ready = scheduler.ready(now=now)
                node = next(n for n in ready if n["review_role"] == role)
                self.assertEqual(set(node["exclude_families"]), excluded)
                self.assertIn(family, node["eligible_families"])
                self.assertNotIn("openai", node["eligible_families"])
                claim = scheduler.claim(node["id"], now=now)
                test_scheduler.record_bound_completion(
                    ledger, scheduler, node["id"], claim, now=now + 0.5,
                    actual={"family": family, "model": model},
                )
                excluded.add(family)

    def test_two_non_writer_families_security_leg_stops_at_routing_no_worker_dispatched(self) -> None:
        # 1. Scheduler-level routing with only two non-writer families blocks all roles (including security)
        #    with three_reviewer_families_unavailable and makes zero review nodes claimable.
        with tempfile.TemporaryDirectory(prefix="workro-s1b-2fam-") as raw_tmp:
            ledger = Ledger(os.path.realpath(raw_tmp))
            nodes = generate_review_nodes([test_scheduler.make_node("writer", risk="high")])
            scheduler = Scheduler(nodes, ledger, candidate_families={"openai", "anthropic", "google"})
            cw = scheduler.claim("writer", now=1)
            test_scheduler.record_bound_completion(
                ledger, scheduler, "writer", cw, now=2,
                actual={"family": "openai", "model": "gpt-5.4"},
            )
            sec_excl = scheduler.review_exclusion("rev-writer-security", now=3)
            self.assertTrue(sec_excl["blocked"], sec_excl)
            self.assertEqual(sec_excl["reason"], "three_reviewer_families_unavailable", sec_excl)
            self.assertEqual(scheduler.ready(now=3), [])
            self.assertEqual(
                scheduler.blocked_reviews(now=3),
                {
                    "rev-writer-blind-1": "three_reviewer_families_unavailable",
                    "rev-writer-blind-2": "three_reviewer_families_unavailable",
                    "rev-writer-security": "three_reviewer_families_unavailable",
                },
            )
            for review_id in ("rev-writer-blind-1", "rev-writer-blind-2", "rev-writer-security"):
                with self.assertRaises(GraphError):
                    scheduler.claim(review_id, now=3)
            self.assertFalse(any(e.get("type") == "submit" and e.get("node") != "writer" for e in ledger.read_events()))

        # 2. CLI routing with only two non-writer families left in DEFAULT_CANDIDATE_FAMILIES:
        #    `workro next` claims nothing, `workro route` on the security leg stops with
        #    three_reviewer_families_unavailable, and no review worker is dispatched for any role.
        cli_case = test_cli.CliTests()
        self.addCleanup(cli_case.doCleanups)
        cli_case.setUp()
        self.addCleanup(cli_case.tearDown)
        writers = [
            {"id": nid, "type": "implement", "risk": risk, "owned_files": [f"src/{nid}.py"],
             "source": {"plan_sha256": "a" * 64, "approval": "approval-1"}}
            for nid, risk in (("impl-high", "high"), ("impl-b", "normal"), ("impl-c", "normal"))
        ]
        reviews = [
            {"id": role, "type": "review", "risk": "high", "review_role": role, "review_of": "impl-high",
             "hard_deps": ["impl-high", "impl-b", "impl-c"]}
            for role in ("blind_primary", "blind_secondary", "security")
        ]
        cli_case.write_handover(kind="implement", risk_tier="high", draft_split=writers + reviews)
        self.assertEqual(cli_case.invoke("intake-handover", cli_case.handover)[0], 0)
        self.assertEqual(cli_case.invoke("plan", "item-1")[0], 0)
        cli_case._complete_split_node("impl-high", "openai", "gpt-5.4")
        cli_case._complete_split_node("impl-b", "google", "gemini-2.5-pro")
        cli_case._complete_split_node("impl-c", "cursor", "composer-synthetic")

        code, rows, err = cli_case.invoke("next")
        self.assertEqual((code, rows[0].get("claimable")), (0, False), (rows, err))

        # Even if a security node had a claim row, routing stops at review_exclusion before calling route_node.
        ledger = Ledger(cli_case.state)
        ledger.append({"type": "claim", "node": "security", "attempt": 1, "fence": 10, "timestamp": 10.0})
        before = ledger.read_events()
        with patch("workro.cli.route_node", side_effect=AssertionError("must not route when <3 families")):
            code, rows, _ = cli_case.invoke("route", "security")
        self.assertEqual((code, rows[0].get("reason")), (1, "three_reviewer_families_unavailable"), rows)
        self.assertEqual(ledger.read_events(), before)
        self.assertFalse(
            any(e.get("type") in ("route", "submit") and e.get("node") in {"blind_primary", "blind_secondary", "security"}
                for e in ledger.read_events())
        )


class Goal2FourPlacesRoleChecksTests(unittest.TestCase):
    """Goal 2: roles checked at new-graph topology (not replay), local accept, remote accept, and ship."""

    def test_goal2_topology_check_new_graph_only_not_replay(self) -> None:
        w = test_scheduler.make_node("w", ["src/a.py"], risk="high")
        bp = test_scheduler.make_node("bp", [], deps=["w"], typ="review", risk="high", review_role="blind_primary")
        bs = test_scheduler.make_node("bs", [], deps=["w"], typ="review", risk="high", review_role="blind_secondary")
        sec = test_scheduler.make_node("sec", [], deps=["w"], typ="review", risk="high", review_role="security")

        invalid_graphs = (
            ("missing_security", [w, bp, bs]),
            ("security_for_blind", [w, bp, sec]),
            ("duplicate_role", [w, bp, {**bs, "review_role": "blind_primary"}, sec]),
            ("unlabelled", [w, bp, bs, {k: v for k, v in sec.items() if k != "review_role"}]),
        )
        for label, graph in invalid_graphs:
            with self.subTest(case=label):
                # Replaying an existing ledger (default options) does NOT run the high-risk topology check.
                self.assertTrue(validate_graph(graph))
                # Accepting a new graph rejects all incomplete/duplicate/unlabelled role sets.
                for opts in ({"enforce_high_risk_topology": True}, {"require_reviews": True}):
                    with self.assertRaises(GraphError) as ctx:
                        validate_graph(graph, **opts)
                    self.assertEqual(ctx.exception.code, "incomplete_review_topology")

        self.assertTrue(validate_graph([w, bp, bs, sec], enforce_high_risk_topology=True))
        self.assertTrue(validate_graph([w, bp, bs, sec], require_reviews=True))

    def test_goal2_roles_enforced_at_local_accept_and_missing_security_records_writer_reject(self) -> None:
        # Missing security review -> refused with missing_security_review AND records writer reject (rewrite, not top-up).
        case = test_high_risk_gates.LocalCliHighRiskGateTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        wt, tip, runner, calls = case._ready_writer()
        case.seed_review(wt, tip, "rev-primary", _ANTHROPIC, role="blind_primary")
        case.seed_review(wt, tip, "rev-secondary", _XAI, role="blind_secondary")
        case.assert_gate_closed(
            runner, calls, accept_reason="missing_security_review", pr_reason="missing_accept",
            review_nodes=["rev-primary", "rev-secondary"],
        )
        writer_rejects = [
            e for e in Ledger(case.state).read_events()
            if e.get("type") == "reject" and e.get("node") == "impl-1" and e.get("node_type") != "review"
        ]
        self.assertTrue(any(e.get("reason") == "missing_security_review" for e in writer_rejects), writer_rejects)

        # Security standing in for blind_secondary -> refused with insufficient_high_risk_reviews.
        case2 = test_high_risk_gates.LocalCliHighRiskGateTests()
        self.addCleanup(case2.doCleanups)
        case2.setUp()
        self.addCleanup(case2.tearDown)
        wt2, tip2, runner2, calls2 = case2._ready_writer()
        case2.seed_review(wt2, tip2, "rev-primary", _ANTHROPIC, role="blind_primary")
        case2.seed_review(wt2, tip2, "rev-security", _GOOGLE, role="security")
        case2.assert_gate_closed(
            runner2, calls2, accept_reason="insufficient_high_risk_reviews", pr_reason="missing_accept",
            review_nodes=["rev-primary", "rev-security"],
        )

        # Duplicate role -> refused with duplicate_high_risk_review_role.
        case3 = test_high_risk_gates.LocalCliHighRiskGateTests()
        self.addCleanup(case3.doCleanups)
        case3.setUp()
        self.addCleanup(case3.tearDown)
        wt3, tip3, runner3, calls3 = case3._ready_writer()
        case3.seed_review(wt3, tip3, "rev-p1", _ANTHROPIC, role="blind_primary")
        case3.seed_review(wt3, tip3, "rev-p2", _XAI, role="blind_primary")
        case3.seed_review(wt3, tip3, "rev-sec", _GOOGLE, role="security")
        case3.assert_gate_closed(
            runner3, calls3, accept_reason="duplicate_high_risk_review_role", pr_reason="missing_accept",
            review_nodes=["rev-p1", "rev-p2", "rev-sec"],
        )

        # Unlabelled review at high tier -> refused with unlabelled_high_risk_review.
        case4 = test_high_risk_gates.LocalCliHighRiskGateTests()
        self.addCleanup(case4.doCleanups)
        case4.setUp()
        self.addCleanup(case4.tearDown)
        wt4, tip4, runner4, calls4 = case4._ready_writer()
        case4.seed_review(wt4, tip4, "rev-p", _ANTHROPIC, role="blind_primary")
        case4.seed_review(wt4, tip4, "rev-s", _XAI, role="blind_secondary")
        case4.seed_review(wt4, tip4, "rev-u", _GOOGLE, role=None)
        case4.assert_gate_closed(
            runner4, calls4, accept_reason="unlabelled_high_risk_review", pr_reason="missing_accept",
            review_nodes=["rev-p", "rev-s", "rev-u"],
        )

    def test_goal2_roles_enforced_at_remote_accept_and_ship(self) -> None:
        # Remote accept checks: missing security (records reject), security for blind, duplicate role, unlabelled.
        remote_cases = (
            ("missing_security", [_ANTHROPIC, _GOOGLE], {}, "missing_security_review"),
            ("security_for_blind", [_ANTHROPIC, _GOOGLE], {"secondary_role": "security"}, "insufficient_high_risk_reviews"),
            ("duplicate_role", _THREE_REVIEWERS, {"review_roles": ("blind_primary", "blind_primary", "security")},
             "insufficient_high_risk_reviews"),
            ("unlabelled", _THREE_REVIEWERS, {"review_roles": ("blind_primary", "blind_secondary", None)},
             "missing_security_review"),
        )
        for label, models, opts, expected_reason in remote_cases:
            with self.subTest(remote=label):
                case = test_high_risk_gates.RemoteHighRiskGateTests()
                self.addCleanup(case.doCleanups)
                case.setUp()
                self.addCleanup(case.tearDown)
                case._assert_refused(models, expected_reason, **opts)

        # Ship checks: missing security, security for blind, duplicate role, unlabelled.
        ship_cases = (
            ("missing_security", test_ship.REVIEWERS[:2], "missing_security_review"),
            ("security_for_blind", (test_ship.REVIEWERS[0], test_ship.REVIEWERS[2]), "insufficient_high_risk_reviews"),
            ("duplicate_role", (
                ("blind_primary", "anthropic", "claude-synthetic"),
                ("blind_primary", "google", "gemini-synthetic"),
                ("security", "xai", "grok-synthetic"),
            ), "review_proof_mismatch"),
        )
        for label, reviewers, expected_reason in ship_cases:
            with self.subTest(ship=label):
                cmd = test_ship.ShipTest()
                self.addCleanup(cmd.doCleanups)
                cmd.setUp()
                cmd.task = cmd.evidence(8, test_ship.HEAD, "high", reviewers=reviewers)
                cmd.task["pr"] = 7
                cmd.refuse(expected_reason, preflight=True)


class Goal3RemoteSecurityReceiptTests(unittest.TestCase):
    """Goal 3: remote accept counts a security review as received only when it is a passing receipt bound to current head."""

    def test_goal3_remote_accept_security_receipt_must_be_passing_on_current_head(self) -> None:
        cases = (
            ("reject_verdict", {"verdict_override": {"verdict": "reject"}}, "missing_security_review"),
            ("stale_tip", {"verdict_override": {"tip": "f" * 40}}, "missing_security_review"),
            ("stale_base", {"verdict_override": {"base": "f" * 40}}, "missing_security_review"),
            ("wrong_repo", {"verdict_override": {"repo": "other/repo"}}, "missing_security_review"),
            ("failed_receipt", {"dispatch_overrides": {"review-2": {"receipt": {"status": "failed", "exit_code": 1}}}},
             "missing_security_review"),
            ("diff_mismatch_passing", {"verdict_override": {"diff_sha256": "f" * 64}}, "insufficient_high_risk_reviews"),
        )
        for label, opts, expected_reason in cases:
            with self.subTest(case=label):
                case = test_high_risk_gates.RemoteHighRiskGateTests()
                self.addCleanup(case.doCleanups)
                case.setUp()
                self.addCleanup(case.tearDown)
                case._assert_refused(_THREE_REVIEWERS, expected_reason, **opts)

        # Control: passing security receipt bound to current head and diff is accepted.
        ok_case = test_high_risk_gates.RemoteHighRiskGateTests()
        self.addCleanup(ok_case.doCleanups)
        ok_case.setUp()
        self.addCleanup(ok_case.tearDown)
        test_accept_remote_guard._high_risk_evidence(ok_case.ledger, ok_case.NODE, ok_case.info, _THREE_REVIEWERS)
        res = ok_case._accept()
        self.assertTrue(res.accepted, res.decision)
        pr = ok_case._open_pr()
        self.assertTrue(pr.ok, pr)


class Goal4RevokedSecurityReviewTests(unittest.TestCase):
    """Goal 4: revoking a passing security review under the same binding records a writer reject and blocks open-pr."""

    def test_goal4_revoked_security_review_records_writer_reject_and_blocks_open_pr(self) -> None:
        for accept_nodes in (["rev-primary", "rev-secondary", "rev-security"], ["rev-primary", "rev-secondary"]):
            with self.subTest(accept_nodes=accept_nodes):
                case = test_high_risk_gates.LocalCliHighRiskGateTests()
                self.addCleanup(case.doCleanups)
                case.setUp()
                self.addCleanup(case.tearDown)
                wt, tip, runner, calls = case._ready_writer()
                diff = case.seed_review(wt, tip, "rev-primary", _ANTHROPIC, role="blind_primary")
                case.seed_review(wt, tip, "rev-secondary", _XAI, role="blind_secondary")
                case.seed_review(wt, tip, "rev-security", _GOOGLE, role="security")

                code, row = case.accept_cli(runner, ["rev-primary", "rev-secondary", "rev-security"])
                self.assertEqual((code, row["accepted"]), (0, True), row)

                # Revoke the passing security review under the exact same (repo, base, tip) binding.
                ledger = Ledger(case.state)
                ledger.append({
                    "type": "reject",
                    "node": "rev-security",
                    "node_type": "review",
                    "repo": case.REPO,
                    "commit": case.base_sha,
                    "sha": tip,
                    "diff_sha256": diff,
                    "reason": "security_review_revoked",
                    "status": "rejected",
                    "attempt": 1,
                    "fence": 1,
                    "timestamp": 999.0,
                })

                code, row = case.accept_cli(runner, accept_nodes)
                self.assertEqual((code, row["accepted"]), (1, False), row)
                writer_decisions = [
                    e for e in ledger.read_events()
                    if e.get("node") == "impl-1" and e.get("type") in ("accept", "reject") and e.get("node_type") != "review"
                ]
                self.assertEqual(writer_decisions[-1]["type"], "reject", writer_decisions)

                code, pr_row = case.open_pr_cli(runner)
                self.assertEqual((code, pr_row["opened"], pr_row["reason"]), (1, False, "missing_accept"), pr_row)
                self.assertFalse(any(c[:3] == ["gh", "pr", "create"] for c, _ in calls))


class Goal5BranchTipWithoutWriterCommitTests(unittest.TestCase):
    """Goal 5: when neither writer submit nor receipt records commit, remote accept uses resolved branch tip."""

    def test_goal5_remote_accept_uses_writer_revision_branch_tip_without_writer_commit(self) -> None:
        # 1. With only two blinds, still refused with missing_security_review.
        case_missing = test_high_risk_gates.RemoteHighRiskGateTests()
        self.addCleanup(case_missing.doCleanups)
        case_missing.setUp()
        self.addCleanup(case_missing.tearDown)
        case_missing._assert_refused([_ANTHROPIC, _GOOGLE], "missing_security_review", writer_commit=None)

        # 2. With three independent passing roles and no commit on writer submit/receipt,
        #    writer_revision resolves the tip from the task branch and remote accept + open_remote_pr succeed.
        case = test_high_risk_gates.RemoteHighRiskGateTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        test_accept_remote_guard._high_risk_evidence(
            case.ledger, case.NODE, case.info, _THREE_REVIEWERS, writer_commit=None,
            dispatch_overrides={case.NODE: {"submit": {"branch": case.info["branch"]}}},
        )
        events = case.ledger.read_events()
        writer_sub = next(e for e in reversed(events) if e.get("node") == case.NODE and e.get("type") == "submit")
        writer_rec = next(e for e in reversed(events) if e.get("node") == case.NODE and e.get("type") == "receipt")
        self.assertNotIn("commit", writer_sub)
        self.assertNotIn("commit", writer_rec)

        resolved_tip, resolved_base, _wt, resolved_branch, resolved_fam, resolved_risk = accept_policy.writer_revision(
            case.NODE, writer_sub, writer_rec, False, True, case.REPO, "main", "high",
            lambda branch: case.info["tip"] if branch == case.info["branch"] else "",
        )
        self.assertEqual((resolved_tip, resolved_base, resolved_branch, resolved_fam, resolved_risk),
                         (case.info["tip"], case.info["base"], case.info["branch"], "openai", "high"))

        res = case._accept()
        self.assertTrue(res.accepted, res.decision)
        acc = test_high_risk_gates._gate_events(case.ledger, case.NODE)["accept"]
        self.assertEqual(len(acc), 1)
        self.assertEqual(acc[0]["review_families"], ["anthropic", "google", "xai"])
        pr = case._open_pr()
        self.assertTrue(pr.ok, pr)

        # 3. When writer receipt DOES record a different commit, remote accept refuses.
        case_mismatch = test_high_risk_gates.RemoteHighRiskGateTests()
        self.addCleanup(case_mismatch.doCleanups)
        case_mismatch.setUp()
        self.addCleanup(case_mismatch.tearDown)
        case_mismatch._assert_refused(_THREE_REVIEWERS, "insufficient_high_risk_reviews", writer_commit="e" * 40)


class LegacyHighRiskReplayGateTests(unittest.TestCase):
    """A3: replayed legacy two-review high-tier graphs are refused at local accept, remote accept, and ship."""

    def _setup_local_legacy_two_review(self, *, labelled: bool):
        case = test_high_risk_gates.LocalCliHighRiskGateTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        ledger = Ledger(case.state)
        writer = {
            "id": "impl-1", "type": "implement", "risk": "high", "owned_files": ["src/app.py"],
            "source": {"plan_sha256": case.PLAN_SHA, "approval": "legacy-ok"},
        }
        reviews = []
        for idx, role in enumerate(("blind_primary", "blind_secondary"), 1):
            row = {"id": f"legacy-rev-{idx}", "type": "review", "hard_deps": ["impl-1"]}
            if labelled:
                row["review_role"] = role
            reviews.append(row)
        _seed_split(ledger, item_ref="legacy-split", repo=case.REPO,
                    writer_node=writer, review_nodes=reviews, base_sha=case.base_sha)
        code, rows, err = case.invoke("next")
        self.assertEqual((code, rows[0].get("node")), (0, "impl-1"), (rows, err))
        code, rows, err = case.route_node("impl-1")
        self.assertEqual(code, 0, (rows, err))
        runner, calls = case.make_runner(pr_number=92)
        wt = case.dispatch_writer(runner)
        tip = case.commit_writer(wt, "def answer():\n    return 42\n")
        case.report_writer()
        diff_1 = case.seed_review(wt, tip, "legacy-rev-1", _ANTHROPIC, labelled=False)
        diff_2 = case.seed_review(wt, tip, "legacy-rev-2", _XAI, labelled=False)
        self.assertEqual(diff_1, diff_2)
        return case, runner, calls

    def _setup_remote_legacy_two_review(self, *, labelled: bool):
        case = test_high_risk_gates.RemoteHighRiskGateTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        Path(case.ledger.path).write_text("", encoding="utf-8")
        writer = {
            "id": case.NODE, "type": "implement", "risk": "high", "owned_files": ["app.txt"],
            "source": {"plan_sha256": "a" * 64, "approval": "legacy-ok"},
        }
        reviews = []
        for idx, role in enumerate(("blind_primary", "blind_secondary")):
            row = {"id": f"review-{idx}", "type": "review", "hard_deps": [case.NODE]}
            if labelled:
                row["review_role"] = role
            reviews.append(row)
        _seed_split(case.ledger, item_ref="legacy-remote", repo=case.REPO,
                    writer_node=writer, review_nodes=reviews, base_sha=case.info["base"])
        common = dict(node=case.NODE, node_type="implement", attempt=1, fence=1, repo=case.REPO,
                      sample_ref="ctx_legacy_writer", family="openai", model="gpt-5.4")
        case.ledger.append_many([
            dict(type="claim", node=case.NODE, node_type="implement", attempt=1, fence=1, status="claimed", timestamp=1.0),
            dict(type="route", **common, timestamp=1.1),
            dict(type="submit", status="submitted", state="submitted", sha=case.info["base"],
                 branch=case.info["branch"], placement="agy_cloud", **common, timestamp=1.2),
            dict(type="receipt", status="completed", exit_code=0, commit=case.info["tip"], **common, timestamp=1.3),
        ])
        reports = Path(case.ledger.state_dir) / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        for idx, (model, family) in enumerate((_ANTHROPIC, _GOOGLE)):
            rnode = f"review-{idx}"
            rel = f"reports/{rnode}.json"
            (Path(case.ledger.state_dir) / rel).write_text(json.dumps({
                "repo": case.REPO, "base": case.info["base"], "tip": case.info["tip"],
                "diff_sha256": case.info["diff_sha"], "verdict": "approve",
            }), encoding="utf-8")
            rf = dict(node=rnode, node_type="review", attempt=1, fence=idx + 2, repo=case.REPO,
                      sample_ref=f"ctx_{rnode}", family=family, model=model)
            case.ledger.append_many([
                dict(type="claim", node=rnode, node_type="review", attempt=1, fence=idx + 2, status="claimed", timestamp=2.0 + idx),
                dict(type="route", **rf, timestamp=2.1 + idx),
                dict(type="submit", status="submitted", state="submitted", sha=case.info["base"],
                     placement="local", **rf, timestamp=2.2 + idx),
                dict(type="receipt", status="completed", exit_code=0, report_path=rel, **rf, timestamp=2.3 + idx),
            ])
        return case

    def test_legacy_two_review_graph_refused_at_local_accept(self) -> None:
        for labelled in (False, True):
            with self.subTest(labelled=labelled):
                case, runner, calls = self._setup_local_legacy_two_review(labelled=labelled)
                expected = "missing_security_review" if labelled else "unlabelled_high_risk_review"
                case.assert_gate_closed(runner, calls, accept_reason=expected, pr_reason="missing_accept",
                                        review_nodes=["legacy-rev-1", "legacy-rev-2"])

    def test_legacy_two_review_graph_refused_at_remote_accept(self) -> None:
        for labelled in (False, True):
            with self.subTest(labelled=labelled):
                case = self._setup_remote_legacy_two_review(labelled=labelled)
                expected = "missing_security_review" if labelled else "insufficient_high_risk_reviews"
                res = case._accept()
                self.assertEqual((res.accepted, res.reason), (False, expected), res.decision)
                self.assertEqual(test_high_risk_gates._gate_events(case.ledger, case.NODE)["accept"], [])

    def test_legacy_two_review_graph_refused_at_ship_despite_older_writer_accept(self) -> None:
        for labelled in (False, True):
            with self.subTest(labelled=labelled):
                cmd = test_ship.ShipTest()
                self.addCleanup(cmd.doCleanups)
                cmd.setUp()
                cmd.task = cmd.evidence(8, test_ship.HEAD, "high", reviewers=test_ship.REVIEWERS[:2])
                cmd.task["pr"] = 7
                history = Ledger(cmd.task["engine_state_dir"])
                orig = history.read_events()
                kept = [e for e in orig if e.get("type") not in ("handover", "graph_accepted")]
                Path(history.path).write_text("", encoding="utf-8")
                writer = {
                    "id": "writer", "type": "implement", "risk": "high", "owned_files": ["a.txt"],
                    "source": {"plan_sha256": "a" * 64, "approval": "legacy-ok"},
                }
                reviews = []
                for role, family, _ in test_ship.REVIEWERS[:2]:
                    row = {"id": f"review-{family}", "type": "review", "hard_deps": ["writer"]}
                    if labelled:
                        row["review_role"] = role
                    reviews.append(row)
                _seed_split(history, item_ref="legacy-ship-split", repo=test_ship.REPO,
                            writer_node=writer, review_nodes=reviews, base_sha=test_ship.BASE)
                history.append_many(kept)
                expected = "missing_security_review" if labelled else "review_proof_mismatch"
                cmd.refuse(expected, preflight=True)


class WriterActualHighRiskOpenPRTests(unittest.TestCase):
    """A3: writer_actual accepting a head with three passing roles then open_pr succeeds."""

    def test_writer_actual_high_risk_accept_then_open_pr_succeeds(self) -> None:
        tmp_dir = tempfile.TemporaryDirectory(prefix="workro-s1b-open-pr-")
        self.addCleanup(tmp_dir.cleanup)
        tmp = Path(os.path.realpath(tmp_dir.name))
        ledger = Ledger(str(tmp / "state"))
        worker = _helpers_accept_exec._create_stub_worktree(tmp, "worker")
        (worker / "src" / "workro").mkdir(parents=True, exist_ok=True)
        (worker / "src" / "workro" / "accept.py").write_text(
            "def compute_answer():\n    return 42\n", encoding="utf-8"
        )
        policy = json.loads(
            (_helpers_accept_exec.ACCEPT_FIXTURES_DIR / "policy_sample.json").read_text(encoding="utf-8")
        )
        writer_actual = {"family": "anthropic", "served_model": "claude-opus-5-5"}

        writer = "n-hi-3"
        bindings = (
            (5, "blind_primary", "gpt-5.4", "openai"),
            (6, "blind_secondary", "grok-4", "xai"),
            (4, "security", "gemini-3", "google"),
        )
        ledger.append_many([
            dict(
                type="handover", node=writer, node_type="implement",
                repo=_helpers_accept_exec.REPO_NAME, risk="high",
                graph=json.dumps(dict(
                    item_ref=writer, kind="implement",
                    source=dict(plan_sha256="a" * 64, approval="synthetic"),
                )),
            ),
            dict(type="graph_accepted", node=writer),
        ])
        for i, role, model, family in bindings:
            review, session = f"n-rev-{i}", f"s{i}"
            fields = dict(
                node=review, node_type="review", repo=_helpers_accept_exec.REPO_NAME,
                attempt=1, fence=1, family=family, model=model, sample_ref=session,
            )
            ledger.append_many([
                dict(
                    type="handover", node=review, node_type="review",
                    repo=_helpers_accept_exec.REPO_NAME, risk="high",
                    graph=json.dumps(dict(item_ref=review, kind="review", review_role=role)),
                ),
                dict(type="graph_accepted", node=review, writer_node_id=writer),
                dict(fields, type="submit", status="submitted"),
                dict(fields, type="receipt", status="completed", exit_code=0),
            ])
            _helpers_accept_exec._capture_and_accept_review(
                ledger, tmp, review_node=review, session=session,
                requested=model, served=model, ts=80.0 + i, attempt=1, fence=1,
            )

        accept_runner = _helpers_accept_exec.FakeRunner(worker_dir=worker)
        res_pass = accept.accept_worker_result(
            ledger=ledger,
            worker_path=worker,
            repo=_helpers_accept_exec.REPO_NAME,
            base_sha=_helpers_accept_exec.BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node=writer,
            risk="high",
            repo_policy=policy,
            review_nodes=["n-rev-5", "n-rev-6", "n-rev-4"],
            writer_actual=writer_actual,
            runner=accept_runner,
            now=202.0,
        )
        self.assertTrue(res_pass.ok, res_pass.detail)
        self.assertEqual(res_pass.event_type, "accept")

        pr_runner = _helpers_accept_exec.FakeRunner(worker_dir=worker, tip_sha=_helpers_accept_exec.TIP_SHA)
        pr = accept.open_pr(
            worker,
            _helpers_accept_exec.REPO_NAME,
            "feat/high-risk-writer-actual",
            "main",
            _helpers_accept_exec.TIP_SHA,
            "High-risk writer actual PR",
            "Synthetic verification body",
            push_url=_helpers_accept_exec.PUSH_URL,
            ledger=ledger,
            node=writer,
            risk="high",
            diff_sha256=_helpers_accept_exec.SAMPLE_DIFF_SHA256,
            runner=pr_runner,
            now=203.0,
        )
        self.assertTrue(pr.ok, pr)
        self.assertEqual(pr.pr_number, 99)
        self.assertEqual(pr.tip_sha, _helpers_accept_exec.TIP_SHA)
        self.assertEqual(sum(argv[:3] == ["gh", "pr", "create"] for argv, _, _ in pr_runner.calls), 1)
        pr_events = [e for e in ledger.read_events() if e.get("type") == "pr_opened" and e.get("node") == writer]
        self.assertEqual(len(pr_events), 1)


class BaseRetryGuardTests(unittest.TestCase):
    """A4 (G1 and G2): guard tests that base retry behaviour is preserved on both base and head."""

    def test_g1_normal_risk_diff_sha_mismatch_refused_twice_no_pr(self) -> None:
        case = test_high_risk_gates.RemoteHighRiskGateTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        test_accept_remote_guard._high_risk_evidence(
            case.ledger, case.NODE, case.info, [_ANTHROPIC], risk="normal", review_diff="f" * 64,
        )
        for attempt_call in (1, 2):
            with self.subTest(call=attempt_call):
                res = case._accept()
                self.assertEqual((res.accepted, res.reason), (False, "diff_sha_mismatch"), res.decision)
        pr = case._open_pr()
        self.assertEqual((pr.ok, pr.reason), (False, "missing_accept_record"))
        self.assertEqual(case.gh, [])
        self.assertEqual(test_high_risk_gates._gate_events(case.ledger, case.NODE)["accept"], [])
        self.assertEqual(test_high_risk_gates._gate_events(case.ledger, case.NODE)["pr_opened"], [])

    def test_g2_high_tier_draft_split_verify_fail_then_reclaim_same_tip_accepted(self) -> None:
        case = test_high_risk_gates.RemoteHighRiskGateTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        Path(case.ledger.path).write_text("", encoding="utf-8")

        writer = {
            "id": case.NODE, "type": "implement", "risk": "high", "owned_files": ["app.txt"],
            "source": {"plan_sha256": "a" * 64, "approval": "approval-1"},
        }
        role_bindings = (
            ("rev-primary", "blind_primary", _ANTHROPIC),
            ("rev-secondary", "blind_secondary", _GOOGLE),
            ("rev-security", "security", _XAI),
        )
        reviews = [
            {"id": nid, "type": "review", "risk": "high", "review_role": role, "hard_deps": [case.NODE]}
            for nid, role, _ in role_bindings
        ]
        _seed_split(case.ledger, item_ref="g2-split", repo=case.REPO,
                    writer_node=writer, review_nodes=reviews, base_sha=case.info["base"])

        def complete_writer(attempt: int, fence: int, ts: float) -> None:
            common = dict(node=case.NODE, node_type="implement", attempt=attempt, fence=fence, repo=case.REPO,
                          sample_ref=f"ctx_writer_{attempt}", family="openai", model="gpt-5.4")
            case.ledger.append_many([
                dict(type="claim", node=case.NODE, node_type="implement", attempt=attempt, fence=fence,
                     status="claimed", timestamp=ts),
                dict(type="route", **common, timestamp=ts + 0.1),
                dict(type="submit", status="submitted", state="submitted", sha=case.info["base"],
                     branch=case.info["branch"], placement="agy_cloud", **common, timestamp=ts + 0.2),
                dict(type="receipt", status="completed", exit_code=0, commit=case.info["tip"], **common, timestamp=ts + 0.3),
            ])

        complete_writer(1, 1, 1.0)
        reports = Path(case.ledger.state_dir) / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        for idx, (nid, _role, (model, family)) in enumerate(role_bindings, 2):
            rel = f"reports/{nid}.json"
            (Path(case.ledger.state_dir) / rel).write_text(json.dumps({
                "repo": case.REPO, "base": case.info["base"], "tip": case.info["tip"],
                "diff_sha256": case.info["diff_sha"], "verdict": "approve",
            }), encoding="utf-8")
            rf = dict(node=nid, node_type="review", attempt=1, fence=idx, repo=case.REPO,
                      sample_ref=f"ctx_{nid}", family=family, model=model)
            case.ledger.append_many([
                dict(type="claim", node=nid, node_type="review", attempt=1, fence=idx, status="claimed", timestamp=2.0 + idx),
                dict(type="route", **rf, timestamp=2.1 + idx),
                dict(type="submit", status="submitted", state="submitted", sha=case.info["base"],
                     placement="local", **rf, timestamp=2.2 + idx),
                dict(type="receipt", status="completed", exit_code=0, report_path=rel, **rf, timestamp=2.3 + idx),
            ])

        # First remote accept fails verification -> writer rejected.
        fail_res = exec_local.accept_remote_writer(
            state_dir=str(case.harness.env.state_dir), config_dir=str(case.harness.env.config_dir),
            repo_key=case.REPO, branch=case.info["branch"], expected_base=case.info["base"], tip_sha=case.info["tip"],
            allowed_files=["app.txt"], verify_commands=[test_accept_remote_guard._py("import sys; sys.exit(1)")],
            timeout_s=30.0, ledger=case.ledger, node=case.NODE, decision_path=case.root / "decision-fail.json",
        )
        self.assertEqual((fail_res.accepted, fail_res.reason), (False, "verify_failed"), fail_res.decision)

        # Writer is reclaimed and completed at the same tip; verification now passes -> accepted.
        complete_writer(2, 2, 10.0)
        ok_res = case._accept()
        self.assertTrue(ok_res.accepted, ok_res.decision)
        self.assertEqual(ok_res.reason, "ok")
        pr = case._open_pr()
        self.assertTrue(pr.ok, pr)
        self.assertEqual(sum(c[:3] == ["gh", "pr", "create"] for c in case.gh), 1)


if __name__ == "__main__":
    unittest.main()
