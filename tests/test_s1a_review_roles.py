"""Review independence across writer rounds, replay, acceptance, and shipping."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from workro import accept, accept_policy, accept_remote, accept_store, cli, exec_local
from workro.ledger import Ledger
from workro.scheduler import (
    DEFAULT_CANDIDATE_FAMILIES, GraphError, Scheduler, generate_review_nodes,
    replay_lineage, resolve_review_exclusion, validate_graph,
)
from tests import (
    _helpers_accept_exec,
    test_accept_remote_guard,
    test_cli,
    test_high_risk_gates,
    test_scheduler,
    test_ship,
    test_workro_run,
)


class ReviewRoutingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = os.path.realpath(temporary.name)
        self.history = Ledger(self.state)

    def after_rework(self, risk):
        nodes = generate_review_nodes([test_scheduler.make_node("writer", risk=risk)])
        scheduler = Scheduler(nodes, self.history)
        first = scheduler.claim("writer", now=1)
        test_scheduler.record_bound_completion(self.history, scheduler, "writer", first, now=2,
                                               actual={"family": "google", "model": "gemini-synthetic"})
        self.history.append(dict(type="reject", node="writer", reason="review_rework", status="rework",
                                 attempt=first["attempt"], fence=first["fence"], timestamp=3))
        second = scheduler.claim("writer", now=4)
        self.assertEqual(second["attempt"], 2)
        test_scheduler.record_bound_completion(self.history, scheduler, "writer", second, now=5,
                                               actual={"family": "openai", "model": "gpt-synthetic"})
        return Scheduler(nodes, Ledger(self.state))

    def test_high_excludes_both_writers_and_all_routed_siblings_after_restart(self):
        scheduler = self.after_rework("high")
        reviewers = [("blind_primary", "anthropic", "claude-synthetic"),
                     ("blind_secondary", "xai", "grok-synthetic"), ("security", "cursor", "composer-synthetic")]
        excluded = {"google", "openai"}
        for now, (role, family, model) in enumerate(reviewers, 6):
            node = next(n for n in scheduler.ready(now=now) if n["review_role"] == role)
            self.assertEqual(set(node["exclude_families"]), excluded)
            self.assertIn(family, node["eligible_families"])
            claim = scheduler.claim(node["id"], now=now)
            test_scheduler.record_bound_completion(self.history, scheduler, node["id"], claim, now=now + 0.5,
                                                   actual={"family": family, "model": model})
            excluded.add(family)

    def test_normal_single_review_excludes_every_writer_round(self):
        scheduler = self.after_rework("normal")
        review, = scheduler.ready(now=6)
        self.assertEqual(review["exclude_families"], ["google", "openai"])
        self.assertEqual(set(review["eligible_families"]), {"anthropic", "cursor", "xai"})

    def test_high_graph_with_only_blind_roles_is_incomplete(self):
        nodes = generate_review_nodes([test_scheduler.make_node("writer", risk="high")])
        only_blinds = [n for n in nodes if n.get("review_role") != "security"]
        self.assertTrue(validate_graph(only_blinds))
        for options in ({"enforce_high_risk_topology": True}, {"require_reviews": True}):
            with self.subTest(options=options):
                with self.assertRaises(GraphError) as raised:
                    validate_graph(only_blinds, **options)
                self.assertEqual(raised.exception.code, "incomplete_review_topology")

    def test_high_risk_direct_writer_requires_three_eligible_families(self):
        writer = {"actual_family": "google", "verified": True, "verified_by": "ledger", "status": "verified"}
        for role in (None, "blind_primary", "blind_secondary", "security"):
            with self.subTest(role=role, pool="enough"):
                node = test_scheduler.make_node(
                    "review", typ="review", risk="high", writer=writer,
                    stages=[{"name": "review"}], hard_deps=[],
                )
                if role is not None:
                    node["review_role"] = role
                result = resolve_review_exclusion(
                    node, {"review": node}, candidate_families=DEFAULT_CANDIDATE_FAMILIES,
                )
                self.assertFalse(result["blocked"], result)
                self.assertEqual(result["excluded"], frozenset({"google"}), result)
                self.assertEqual(result["required_reviewer_families"], 1 if role == "security" else 2, result)
            with self.subTest(role=role, pool="short"):
                node = test_scheduler.make_node(
                    "review", typ="review", risk="high", writer=writer,
                    stages=[{"name": "review"}], hard_deps=[],
                )
                if role is not None:
                    node["review_role"] = role
                result = resolve_review_exclusion(
                    node, {"review": node}, candidate_families={"google", "anthropic", "xai"},
                )
                self.assertTrue(result["blocked"], result)
                self.assertEqual(result["reason"], "insufficient_distinct_reviewer_families", result)

    def _cli_config_with_cursor(self):
        config, readings = test_cli.load_cli_config_snapshot(stamp=True)
        routing = config["routing"]
        routing["ratings"].append(dict(routing["ratings"][-1], id="independent", agent="cursor", family="cursor",
                                       group="cursor", model="composer-synthetic", priority=4))
        routing["group_members"]["cursor"] = ["synthetic"]
        config["catalog"] = [dict(model=r["model"], effort=r["effort"], tier="L") for r in routing["ratings"]]
        lanes = config["lanes"]["lanes"]
        lanes.append(dict(lanes[-1], id="independent", agent="cursor", account_lane="cursor"))
        for lane in lanes:
            lane["key"] = "direct"
        readings["accounts"].append(dict(readings["accounts"][-1], account="synthetic", lane="cursor",
                                         group="cursor", family="cursor", windows={"cursor_models": 90}))
        return config, readings

    def test_cli_routes_all_three_legs_away_from_both_writer_rounds(self):
        harness = test_cli.CliTests()
        self.addCleanup(harness.doCleanups)
        harness.setUp()
        self.addCleanup(harness.tearDown)
        roles = ("blind_primary", "blind_secondary", "security")
        harness._plan_review_split(["writer"], [dict(id=role, type="review", review_role=role,
                                                   hard_deps=["writer"]) for role in roles], "high")
        harness._complete_split_node("writer", "google", "gemini-synthetic")
        history = Ledger(os.path.realpath(harness.state))
        history.append(dict(type="reject", node="writer", reason="review_rework", status="rework",
                            attempt=1, fence=harness._claim_fence("writer")))
        harness._claim_split_node("writer")
        common = dict(node="writer", attempt=2, fence=harness._claim_fence("writer"), sample_ref="ctx_second",
                      family="openai", model="gpt-synthetic")
        history.append_many([dict(common, type="submit", status="submitted"),
                             dict(common, type="receipt", status="completed", exit_code=0)])

        config, readings = self._cli_config_with_cursor()
        routed = set()
        with patch("workro.cli.load_config", return_value=config), patch("workro.cli.readings.snapshot", return_value=readings):
            for role in roles:
                harness._claim_split_node(role)
                code, rows, error = harness.invoke("route", role)
                self.assertEqual(code, 0, (rows, error))
                family = rows[0]["decision"]["family"]
                self.assertNotIn(family, routed | {"google", "openai"})
                routed.add(family)
        self.assertEqual(routed, {"anthropic", "cursor", "xai"})

    def test_failed_released_or_reclaimed_round_one_writer_excluded_at_route(self):
        roles = ("blind_primary", "blind_secondary", "security")
        for ending in ("failed_receipt", "released_receipt", "submitted_commit_released", "reclaimed_without_reject"):
            with self.subTest(ending=ending):
                harness = test_cli.CliTests()
                self.addCleanup(harness.doCleanups)
                harness.setUp()
                self.addCleanup(harness.tearDown)
                harness._plan_review_split(["writer"], [dict(id=role, type="review", review_role=role,
                                                           hard_deps=["writer"]) for role in roles], "high")
                history = Ledger(os.path.realpath(harness.state))
                harness._claim_split_node("writer")
                fence1 = harness._claim_fence("writer")
                first = dict(node="writer", attempt=1, fence=fence1, sample_ref="ctx_first",
                             family="google", model="gemini-synthetic")
                if ending == "failed_receipt":
                    history.append_many([
                        dict(first, type="submit", status="submitted"),
                        dict(first, type="receipt", status="failed", exit_code=1, reason="worker_failed"),
                    ])
                elif ending == "released_receipt":
                    history.append_many([
                        dict(first, type="submit", status="submitted"),
                        dict(first, type="receipt", status="completed", exit_code=0, commit="d" * 40),
                        dict(type="release", node="writer", attempt=1, fence=fence1, reason="lease_expired_stopped"),
                    ])
                elif ending == "submitted_commit_released":
                    history.append_many([
                        dict(first, type="submit", status="submitted", commit="d" * 40),
                        dict(type="release", node="writer", attempt=1, fence=fence1, reason="lease_expired_stopped"),
                    ])
                else:
                    history.append_many([
                        dict(first, type="submit", status="submitted"),
                        dict(first, type="receipt", status="completed", exit_code=0, commit="d" * 40),
                    ])
                # Round 2 written by openai (re-claim directly when round 1 completed without reject).
                if ending in ("reclaimed_without_reject", "released_receipt"):
                    fence2 = fence1 + 1
                    history.append(dict(type="claim", node="writer", node_type="implement", attempt=2,
                                        fence=fence2, status="claimed", timestamp=20.0))
                else:
                    harness._claim_split_node("writer")
                    fence2 = harness._claim_fence("writer")
                second = dict(node="writer", attempt=2, fence=fence2, sample_ref="ctx_second",
                              family="openai", model="gpt-synthetic")
                history.append_many([
                    dict(second, type="submit", status="submitted"),
                    dict(second, type="receipt", status="completed", exit_code=0, commit="e" * 40),
                ])

                config, readings = self._cli_config_with_cursor()
                routed = set()
                with patch("workro.cli.load_config", return_value=config), patch("workro.cli.readings.snapshot", return_value=readings):
                    for role in roles:
                        harness._claim_split_node(role)
                        code, rows, error = harness.invoke("route", role)
                        self.assertEqual(code, 0, (ending, role, rows, error))
                        decision = rows[0]["decision"]
                        self.assertNotIn(decision["family"], routed | {"google", "openai"})
                        self.assertTrue(any(item["reason"] == "writer_family" and "gemini" in item["cand"]
                                            for item in decision["excluded"]), decision)
                        routed.add(decision["family"])
                self.assertEqual(routed, {"anthropic", "cursor", "xai"})


class CrossRoundEnforcementTests(unittest.TestCase):
    """R2: round-1 google ending in failed receipt or release is refused at local accept, remote accept, and ship."""

    ROLES = ("blind_primary", "blind_secondary", "security")

    def _seed_prior_round(self, history, writer, ending, *, repo, base, commit="d" * 40, placement="local"):
        first = dict(node=writer, node_type="implement", attempt=1, fence=1, repo=repo,
                     sample_ref=f"ctx_{writer}_r1", family="google", model="gemini-3")
        history.append(dict(type="claim", node=writer, node_type="implement", attempt=1, fence=1,
                            status="claimed", timestamp=1.0))
        history.append(dict(type="route", **first, timestamp=1.1))
        if ending == "failed_receipt":
            history.append_many([
                dict(type="submit", status="submitted", state="submitted", sha=base, placement=placement, **first, timestamp=1.2),
                dict(type="receipt", status="failed", exit_code=1, reason="worker_failed", **first, timestamp=1.3),
                dict(type="worker_release", status="released", reason="worker_failed", **first, timestamp=1.35),
            ])
            if placement != "local":
                history.append(dict(type="release", node=writer, attempt=1, fence=1, status="attempt_failed",
                                    reason="worker_failed", timestamp=1.4))
        elif ending == "released_receipt":
            history.append_many([
                dict(type="submit", status="submitted", state="submitted", sha=base, placement=placement, **first, timestamp=1.2),
                dict(type="receipt", status="completed", exit_code=0, commit=commit, **first, timestamp=1.3),
                dict(type="worker_release", status="released", reason="lease_expired_stopped", **first, timestamp=1.35),
                dict(type="release", node=writer, attempt=1, fence=1, reason="lease_expired_stopped", timestamp=1.4),
            ])
        elif ending == "reclaimed_without_reject":
            history.append_many([
                dict(type="submit", status="submitted", state="submitted", sha=base, placement=placement, **first, timestamp=1.2),
                dict(type="receipt", status="completed", exit_code=0, commit=commit, **first, timestamp=1.3),
            ])
        else:
            raise AssertionError(f"unknown ending {ending}")

    def test_failed_or_released_round1_google_refused_at_local_accept(self):
        for ending in ("failed_receipt", "released_receipt", "submitted_commit_released", "reclaimed_without_reject"):
            for google_role in self.ROLES:
                with self.subTest(ending=ending, google_role=google_role):
                    case = test_high_risk_gates.LocalCliHighRiskGateTests()
                    self.addCleanup(case.doCleanups)
                    case.setUp()
                    self.addCleanup(case.tearDown)
                    wt, tip, runner, calls = case._ready_writer()
                    history = Ledger(case.state)
                    orig = history.read_events()
                    # Shift the live openai round to attempt=2, fence=2 and prepend round-1 google before it.
                    claim_idx = next(i for i, e in enumerate(orig) if e.get("node") == "impl-1" and e.get("type") == "claim")
                    shifted = []
                    for ev in orig[claim_idx:]:
                        row = dict(ev)
                        if row.get("node") == "impl-1":
                            if "attempt" in row:
                                row["attempt"] = 2
                            if "fence" in row:
                                row["fence"] = 2
                        shifted.append(row)
                    tmp_dir = tempfile.TemporaryDirectory()
                    self.addCleanup(tmp_dir.cleanup)
                    tmp_ledger = Ledger(os.path.realpath(tmp_dir.name))
                    if ending == "submitted_commit_released":
                        first = dict(node="impl-1", node_type="implement", attempt=1, fence=1, repo=case.REPO,
                                     sample_ref="ctx_impl_1_r1", family="google", model="gemini-3")
                        tmp_ledger.append_many([
                            dict(type="claim", node="impl-1", node_type="implement", attempt=1, fence=1,
                                 status="claimed", timestamp=1.0),
                            dict(type="route", **first, timestamp=1.1),
                            dict(type="submit", status="submitted", state="submitted", sha=case.base_sha,
                                 commit="d" * 40, placement="local", **first, timestamp=1.2),
                            dict(type="release", node="impl-1", attempt=1, fence=1,
                                 reason="lease_expired_stopped", timestamp=1.3),
                        ])
                    else:
                        self._seed_prior_round(tmp_ledger, "impl-1", ending, repo=case.REPO, base=case.base_sha)
                    rebuilt = orig[:claim_idx] + tmp_ledger.read_events() + shifted
                    Path(history.path).write_text("".join(json.dumps(e) + "\n" for e in rebuilt), encoding="utf-8")
                    others = iter([test_high_risk_gates._ANTHROPIC, test_high_risk_gates._XAI])
                    rev_nodes = []
                    for role in self.ROLES:
                        nid = f"rev-{role}"
                        pair = test_high_risk_gates._GOOGLE if role == google_role else next(others)
                        case.seed_review(wt, tip, nid, pair, role=role)
                        rev_nodes.append(nid)
                    if ending in ("failed_receipt", "submitted_commit_released"):
                        case.assert_gate_closed(runner, calls, accept_reason="same_family_reviewer",
                                                pr_reason="missing_accept", review_nodes=rev_nodes)
                    else:
                        pol = json.loads((case.config_dir / "accept-policy.json").read_text(encoding="utf-8"))
                        res = accept.accept_worker_result(
                            ledger=history, worker_path=wt, main_repo_path=case.repo_dir, repo=case.REPO,
                            base_sha=case.base_sha, owned_files=["src/app.py"], node="impl-1", risk="high",
                            repo_policy=pol, review_nodes=rev_nodes, attempt=2, fence=2,
                            writer_actual={"family": "openai", "served_model": "gpt-5.4"},
                        )
                        self.assertEqual((res.ok, res.reason), (False, "same_family_reviewer"), res)

    def test_failed_or_released_round1_google_refused_at_remote_accept(self):
        for ending in ("failed_receipt", "released_receipt", "reclaimed_without_reject"):
            for google_role in self.ROLES:
                with self.subTest(ending=ending, google_role=google_role):
                    case = test_high_risk_gates.RemoteHighRiskGateTests()
                    self.addCleanup(case.doCleanups)
                    case.setUp()
                    self.addCleanup(case.tearDown)
                    # Clear the bare submit seeded by RemoteHighRiskGateTests.setUp so we seed handover + rounds cleanly.
                    Path(case.ledger.path).write_text("", encoding="utf-8")
                    case.ledger.append_many([
                        {"type": "handover", "node": case.NODE, "node_type": "implement", "repo": case.REPO, "risk": "high",
                         "graph": json.dumps({"item_ref": case.NODE, "kind": "implement",
                                              "source": {"plan_sha256": "a" * 64, "approval": "approval-1"}})},
                        {"type": "graph_accepted", "node": case.NODE},
                    ])
                    self._seed_prior_round(case.ledger, case.NODE, ending, repo=case.REPO,
                                           base=case.info["base"], placement="agy_cloud")
                    common = dict(node=case.NODE, node_type="implement", attempt=2, fence=2, repo=case.REPO,
                                  sample_ref=f"ctx_{case.NODE}_r2", family="openai", model="gpt-5.4")
                    case.ledger.append_many([
                        dict(type="claim", node=case.NODE, node_type="implement", attempt=2, fence=2,
                             status="claimed", timestamp=2.0),
                        dict(type="route", **common, timestamp=2.1),
                        dict(type="submit", status="submitted", state="submitted", sha=case.info["base"],
                             branch=case.info["branch"], placement="agy_cloud", **common, timestamp=2.2),
                        dict(type="receipt", status="completed", exit_code=0, commit=case.info["tip"], **common, timestamp=2.3),
                    ])
                    others = iter([test_accept_remote_guard._ANTHROPIC, test_accept_remote_guard._XAI])
                    models = [test_accept_remote_guard._GOOGLE if role == google_role else next(others) for role in self.ROLES]
                    # Seed only the 3 review nodes (start_index=1 skips writer handover/completion).
                    test_accept_remote_guard._high_risk_evidence(
                        case.ledger, case.NODE, case.info, models, start_index=1,
                        review_roles=("unused", *self.ROLES),
                    )
                    res = case._accept()
                    self.assertEqual((res.accepted, res.reason), (False, "duplicate_reviewer_family"), res.decision)

    def test_failed_or_released_round1_google_refused_at_ship(self):
        for ending in ("failed_receipt", "released_receipt", "reclaimed_without_reject"):
            for google_role in self.ROLES:
                with self.subTest(ending=ending, google_role=google_role):
                    cmd = test_ship.ShipTest()
                    self.addCleanup(cmd.doCleanups)
                    cmd.setUp()
                    others = iter([("anthropic", "claude-synthetic"), ("xai", "grok-synthetic")])
                    reviewers = tuple(
                        (role, *("google", "gemini-synthetic")) if role == google_role else (role, *next(others))
                        for role in self.ROLES
                    )
                    cmd.task = cmd.evidence(9, test_ship.HEAD, "high", reviewers=reviewers)
                    cmd.task["pr"] = 7
                    history = Ledger(cmd.task["engine_state_dir"])
                    orig = history.read_events()
                    # Prepend round-1 google writer attempt (failed/released/reclaimed) and round-2 openai writer receipt.
                    prefix = []
                    tmp_dir = tempfile.TemporaryDirectory()
                    self.addCleanup(tmp_dir.cleanup)
                    tmp_ledger = Ledger(os.path.realpath(tmp_dir.name))
                    self._seed_prior_round(tmp_ledger, "writer", ending, repo=test_ship.REPO, base=test_ship.BASE)
                    common2 = dict(node="writer", node_type="implement", attempt=2, fence=2, repo=test_ship.REPO,
                                   sample_ref="ctx_writer_r2", family="openai", model="gpt-synthetic")
                    tmp_ledger.append_many([
                        dict(type="claim", node="writer", node_type="implement", attempt=2, fence=2,
                             status="claimed", timestamp=2.0),
                        dict(type="route", **common2, timestamp=2.1),
                        dict(type="submit", status="submitted", state="submitted", sha=test_ship.BASE, **common2, timestamp=2.2),
                        dict(type="receipt", status="completed", exit_code=0, commit=test_ship.HEAD, **common2, timestamp=2.3),
                    ])
                    prefix = tmp_ledger.read_events()
                    Path(history.path).write_text("".join(json.dumps(e) + "\n" for e in (orig[:2] + prefix + orig[2:])),
                                                  encoding="utf-8")
                    cmd.refuse("duplicate_reviewer_family", preflight=True)


class InfraRetryResumeTests(unittest.TestCase):
    """Any writer infra_retry reject clears downstream review lineage and returns work to the writer."""

    def _seed_claimed_review_with_report(self, case, wt, tip, node, pair, *, role, fence, labelled=True):
        history = Ledger(case.state)
        diff_sha = accept.compute_diff_sha256(wt, case.base_sha, tip)[0]
        rel_report = f"reports/{node}/attempt-1.json"
        report_path = Path(case.state) / rel_report
        report_path.parent.mkdir(parents=True, exist_ok=True)
        verdict = {"repo": case.REPO, "base": case.base_sha, "tip": tip, "diff_sha256": diff_sha, "verdict": "approve"}
        report_path.write_text(json.dumps(verdict), encoding="utf-8")
        # Claim before seed_review so Scheduler sees the review node as done=True.
        history.append(dict(type="claim", node=node, node_type="review", attempt=1, fence=fence,
                            status="claimed", timestamp=float(fence)))
        case.seed_review(wt, tip, node, pair, role=role, labelled=labelled)
        # Update the seeded review submit/receipt/accept fence & report_path to match the claim fence.
        events = history.read_events()
        for ev in events:
            if ev.get("node") == node and ev.get("type") in ("submit", "receipt", "accept"):
                ev["fence"] = fence
                if ev.get("type") == "receipt":
                    ev["report_path"] = rel_report
        Path(history.path).write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        return diff_sha

    def _assert_infra_retry_clears_lineage(self, mode):
        case = test_high_risk_gates.LocalCliHighRiskGateTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        wt, tip1, runner, _calls = case._ready_writer()
        self._seed_claimed_review_with_report(
            case, wt, tip1, "rev-primary", test_high_risk_gates._ANTHROPIC, role="blind_primary", fence=2)
        self._seed_claimed_review_with_report(
            case, wt, tip1, "rev-secondary", test_high_risk_gates._GOOGLE, role="blind_secondary", fence=3)
        self._seed_claimed_review_with_report(
            case, wt, tip1, "rev-security", test_high_risk_gates._XAI, role="security", fence=4)
        history = Ledger(case.state)
        if mode == "missing_receipt_commit":
            events = history.read_events()
            for ev in events:
                if ev.get("node") == "impl-1" and ev.get("type") == "receipt":
                    ev.pop("commit", None)
            Path(history.path).write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        reject_ev = dict(
            type="reject", node="impl-1", node_type="implement", repo=case.REPO, risk="high",
            reason="infra_red", status="infra_retry", attempt=1, fence=1,
            commit=case.base_sha, timestamp=100.0,
        )
        if mode == "same_sha":
            reject_ev["sha"] = tip1
        elif mode == "different_sha":
            other_sha = ("a" if tip1[0] != "a" else "b") * 40
            reject_ev["sha"] = other_sha
        elif mode == "missing_receipt_commit":
            reject_ev["sha"] = tip1
        history.append(reject_ev)

        events = history.read_events()
        scheduler = cli._scheduler_for(events, history)
        prior = {}
        lineage = replay_lineage(events, scheduler.review_upstreams, prior_writer_families=prior)
        self.assertEqual(lineage, {}, mode)
        self.assertEqual(prior.get("impl-1"), {"openai"}, mode)
        self.assertEqual([n["id"] for n in scheduler.ready(now=101)], ["impl-1"], mode)
        st = scheduler._replay_locked()["states"]["impl-1"]
        self.assertFalse(st["done"], st)
        self.assertEqual(st["status"], "rejected", st)
        # Worktree HEAD is still tip1, so refusal proves cleared review lineage (not stale_tip).
        if mode in ("same_sha", "different_sha", "missing_reject_sha"):
            code, row = case.accept_cli(runner, ["rev-primary", "rev-secondary", "rev-security"])
            self.assertEqual((code, row["accepted"], row["reason"]), (1, False, "missing_reviewer_intake_proof"), row)

    def test_infra_retry_after_three_reviews_refuses_when_head_changed(self):
        case = test_high_risk_gates.LocalCliHighRiskGateTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        wt, tip1, runner, calls = case._ready_writer()
        self._seed_claimed_review_with_report(
            case, wt, tip1, "rev-primary", test_high_risk_gates._ANTHROPIC, role="blind_primary", fence=2)
        self._seed_claimed_review_with_report(
            case, wt, tip1, "rev-secondary", test_high_risk_gates._GOOGLE, role="blind_secondary", fence=3)
        self._seed_claimed_review_with_report(
            case, wt, tip1, "rev-security", test_high_risk_gates._XAI, role="security", fence=4)
        history = Ledger(case.state)
        history.append(dict(
            type="reject", node="impl-1", node_type="implement", repo=case.REPO, risk="high",
            reason="infra_red", status="infra_retry", attempt=1, fence=1,
            commit=case.base_sha, sha=tip1, timestamp=100.0,
        ))
        # Advance the worktree HEAD after the infra_retry reject: must refuse with a named reason.
        tip2 = case.commit_writer(wt, "def answer():\n    return 99\n")
        self.assertNotEqual(tip1, tip2)
        case.assert_gate_closed(runner, calls, accept_reason="stale_tip", pr_reason="missing_accept",
                                review_nodes=["rev-primary", "rev-secondary", "rev-security"])

    def test_infra_retry_same_sha_clears_lineage_back_to_writer(self):
        self._assert_infra_retry_clears_lineage("same_sha")

    def test_infra_retry_different_or_missing_sha_clears_lineage_back_to_writer(self):
        for mode in ("different_sha", "missing_reject_sha", "missing_receipt_commit"):
            with self.subTest(mode=mode):
                self._assert_infra_retry_clears_lineage(mode)


class RealWriterCrossRoundExclusionTests(unittest.TestCase):
    """F1: real writer submits (no commit) + unknown_submitted + late superseded receipts exclude round-1 google."""

    ROLES = ("blind_primary", "blind_secondary", "security")
    CASES = (
        "submit_lease_expiry_release",
        "unknown_submitted_confirmed_stop_release",
        "reclaim_then_late_receipt",
    )

    def _seed_round1_and_round2(self, history, writer, case_name, *, repo, base, tip, placement="local",
                                model1="gemini-3", model2="gpt-5.4", start_fence=1):
        fence1 = start_fence
        fence2 = start_fence + 1
        did1 = f"ctx_{writer}_r1"
        did2 = f"ctx_{writer}_r2"
        first = dict(node=writer, node_type="implement", attempt=1, fence=fence1,
                     sample_ref=did1, family="google", model=model1)
        if repo is not None:
            first["repo"] = repo
        # Real writer submit shape: never carries a commit field.
        submit1 = dict(type="submit", status="submitted", state="submitted", placement=placement, **first, timestamp=1.2)
        if base is not None:
            submit1["sha"] = base
        self.assertNotIn("commit", submit1)

        history.append(dict(type="claim", node=writer, node_type="implement", attempt=1, fence=fence1,
                            status="claimed", timestamp=1.0))
        history.append(dict(type="route", **first, timestamp=1.1))
        history.append(submit1)

        if case_name == "submit_lease_expiry_release":
            history.append(dict(type="release", node=writer, node_type="implement", attempt=1, fence=fence1,
                                reason="lease_expired_stopped", timestamp=1.3))
        elif case_name == "unknown_submitted_confirmed_stop_release":
            history.append_many([
                dict(type="unknown_submitted", node=writer, node_type="implement", attempt=1, fence=fence1,
                     sample_ref=did1, status="needs_you", state="unknown_submitted",
                     reason="lease_expired_unknown", timestamp=1.3),
                dict(type="receipt", node=writer, node_type="implement", attempt=1, fence=fence1,
                     sample_ref=did1, status="failed", state="failed", reason="operator_stopped",
                     exit_code=1, timestamp=1.4),
                dict(type="worker_release", node=writer, node_type="implement", attempt=1, fence=fence1,
                     sample_ref=did1, status="stopped_and_released", state="stopped_and_released",
                     reason="checked stopped", command="proof:orca_worker_show", timestamp=1.45),
                dict(type="release", node=writer, node_type="implement", attempt=1, fence=fence1,
                     sample_ref=did1, status="attempt_failed", reason="checked stopped", timestamp=1.5),
            ])
        elif case_name == "reclaim_then_late_receipt":
            pass
        else:
            raise AssertionError(f"unknown case {case_name}")

        # Round 2 claim (re-claim directly for reclaim_then_late_receipt, then late receipt of attempt 1 arrives).
        history.append(dict(type="claim", node=writer, node_type="implement", attempt=2, fence=fence2,
                            status="claimed", timestamp=2.0))
        if case_name == "reclaim_then_late_receipt":
            history.append(dict(type="receipt", status="completed", exit_code=0, commit="d" * 40, **first, timestamp=2.05))
        second = dict(node=writer, node_type="implement", attempt=2, fence=fence2,
                      sample_ref=did2, family="openai", model=model2)
        if repo is not None:
            second["repo"] = repo
        submit2 = dict(type="submit", status="submitted", state="submitted", placement=placement, **second, timestamp=2.2)
        if base is not None:
            submit2["sha"] = base
        self.assertNotIn("commit", submit2)
        history.append_many([
            dict(type="route", **second, timestamp=2.1),
            submit2,
            dict(type="receipt", status="completed", exit_code=0, commit=tip, **second, timestamp=2.3),
        ])
        return fence2

    def test_real_writer_round1_google_refused_at_route(self):
        helper = ReviewRoutingTests()
        for case_name in self.CASES:
            with self.subTest(case=case_name):
                harness = test_cli.CliTests()
                self.addCleanup(harness.doCleanups)
                harness.setUp()
                self.addCleanup(harness.tearDown)
                harness._plan_review_split(
                    ["writer"],
                    [dict(id=role, type="review", review_role=role, hard_deps=["writer"]) for role in self.ROLES],
                    "high",
                )
                history = Ledger(os.path.realpath(harness.state))
                self._seed_round1_and_round2(
                    history, "writer", case_name, repo=None, base=None, tip="e" * 40,
                    model1="gemini-synthetic", model2="gpt-synthetic", start_fence=1,
                )
                config, readings = helper._cli_config_with_cursor()
                routed = set()
                with patch("workro.cli.load_config", return_value=config), \
                        patch("workro.cli.readings.snapshot", return_value=readings):
                    for role in self.ROLES:
                        harness._claim_split_node(role)
                        code, rows, error = harness.invoke("route", role)
                        self.assertEqual(code, 0, (case_name, role, rows, error))
                        decision = rows[0]["decision"]
                        self.assertNotIn(decision["family"], routed | {"google", "openai"})
                        self.assertTrue(
                            any(item["reason"] == "writer_family" and "gemini" in item["cand"]
                                for item in decision["excluded"]),
                            decision,
                        )
                        routed.add(decision["family"])
                self.assertEqual(routed, {"anthropic", "cursor", "xai"})

    def test_real_writer_round1_google_refused_at_local_accept(self):
        for case_name in self.CASES:
            for google_role in self.ROLES:
                with self.subTest(case=case_name, google_role=google_role):
                    case = test_high_risk_gates.LocalCliHighRiskGateTests()
                    self.addCleanup(case.doCleanups)
                    case.setUp()
                    self.addCleanup(case.tearDown)
                    wt, tip, _runner, _calls = case._ready_writer()
                    history = Ledger(case.state)
                    orig = history.read_events()
                    claim_idx = next(i for i, e in enumerate(orig) if e.get("node") == "impl-1" and e.get("type") == "claim")
                    tmp_dir = tempfile.TemporaryDirectory()
                    self.addCleanup(tmp_dir.cleanup)
                    tmp_ledger = Ledger(os.path.realpath(tmp_dir.name))
                    self._seed_round1_and_round2(
                        tmp_ledger, "impl-1", case_name, repo=case.REPO, base=case.base_sha, tip=tip, placement="local",
                    )
                    rebuilt = orig[:claim_idx] + tmp_ledger.read_events()
                    Path(history.path).write_text("".join(json.dumps(e) + "\n" for e in rebuilt), encoding="utf-8")
                    others = iter([test_high_risk_gates._ANTHROPIC, test_high_risk_gates._XAI])
                    rev_nodes = []
                    for role in self.ROLES:
                        nid = f"rev-{role}"
                        pair = test_high_risk_gates._GOOGLE if role == google_role else next(others)
                        case.seed_review(wt, tip, nid, pair, role=role)
                        rev_nodes.append(nid)
                    pol = json.loads((case.config_dir / "accept-policy.json").read_text(encoding="utf-8"))
                    res = accept.accept_worker_result(
                        ledger=history, worker_path=wt, main_repo_path=case.repo_dir, repo=case.REPO,
                        base_sha=case.base_sha, owned_files=["src/app.py"], node="impl-1", risk="high",
                        repo_policy=pol, review_nodes=rev_nodes, attempt=2, fence=2,
                        writer_actual={"family": "openai", "served_model": "gpt-5.4"},
                    )
                    self.assertEqual((res.ok, res.reason), (False, "same_family_reviewer"), res)

    def test_real_writer_round1_google_refused_at_remote_accept(self):
        for case_name in self.CASES:
            for google_role in self.ROLES:
                with self.subTest(case=case_name, google_role=google_role):
                    case = test_high_risk_gates.RemoteHighRiskGateTests()
                    self.addCleanup(case.doCleanups)
                    case.setUp()
                    self.addCleanup(case.tearDown)
                    Path(case.ledger.path).write_text("", encoding="utf-8")
                    case.ledger.append_many([
                        {"type": "handover", "node": case.NODE, "node_type": "implement", "repo": case.REPO, "risk": "high",
                         "graph": json.dumps({"item_ref": case.NODE, "kind": "implement",
                                              "source": {"plan_sha256": "a" * 64, "approval": "approval-1"}})},
                        {"type": "graph_accepted", "node": case.NODE},
                    ])
                    self._seed_round1_and_round2(
                        case.ledger, case.NODE, case_name, repo=case.REPO,
                        base=case.info["base"], tip=case.info["tip"], placement="agy_cloud",
                    )
                    # Add branch on round-2 submit to match remote accept binding.
                    events = case.ledger.read_events()
                    for ev in events:
                        if ev.get("node") == case.NODE and ev.get("type") == "submit" and ev.get("attempt") == 2:
                            ev["branch"] = case.info["branch"]
                    Path(case.ledger.path).write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
                    others = iter([test_accept_remote_guard._ANTHROPIC, test_accept_remote_guard._XAI])
                    models = [test_accept_remote_guard._GOOGLE if role == google_role else next(others) for role in self.ROLES]
                    test_accept_remote_guard._high_risk_evidence(
                        case.ledger, case.NODE, case.info, models, start_index=1,
                        review_roles=("unused", *self.ROLES),
                    )
                    res = case._accept()
                    self.assertEqual((res.accepted, res.reason), (False, "duplicate_reviewer_family"), res.decision)

    def test_real_writer_round1_google_refused_at_ship(self):
        for case_name in self.CASES:
            for google_role in self.ROLES:
                with self.subTest(case=case_name, google_role=google_role):
                    cmd = test_ship.ShipTest()
                    self.addCleanup(cmd.doCleanups)
                    cmd.setUp()
                    others = iter([("anthropic", "claude-synthetic"), ("xai", "grok-synthetic")])
                    reviewers = tuple(
                        (role, *("google", "gemini-synthetic")) if role == google_role else (role, *next(others))
                        for role in self.ROLES
                    )
                    cmd.task = cmd.evidence(9, test_ship.HEAD, "high", reviewers=reviewers)
                    cmd.task["pr"] = 7
                    history = Ledger(cmd.task["engine_state_dir"])
                    orig = history.read_events()
                    tmp_dir = tempfile.TemporaryDirectory()
                    self.addCleanup(tmp_dir.cleanup)
                    tmp_ledger = Ledger(os.path.realpath(tmp_dir.name))
                    self._seed_round1_and_round2(
                        tmp_ledger, "writer", case_name, repo=test_ship.REPO,
                        base=test_ship.BASE, tip=test_ship.HEAD,
                        model1="gemini-synthetic", model2="gpt-synthetic",
                    )
                    prefix = tmp_ledger.read_events()
                    Path(history.path).write_text(
                        "".join(json.dumps(e) + "\n" for e in (orig[:2] + prefix + orig[2:])),
                        encoding="utf-8",
                    )
                    cmd.refuse("duplicate_reviewer_family", preflight=True)

    def test_late_receipt_of_superseded_attempt_without_submit_records_family(self):
        nodes = generate_review_nodes([test_scheduler.make_node("writer", risk="high")])
        by_id = {n["id"]: n for n in nodes}
        events = [
            dict(type="claim", node="writer", node_type="implement", attempt=1, fence=1, status="claimed", timestamp=1.0),
            dict(type="claim", node="writer", node_type="implement", attempt=2, fence=2, status="claimed", timestamp=2.0),
            dict(type="route", node="writer", node_type="implement", attempt=2, fence=2,
                 family="openai", model="gpt-synthetic", timestamp=2.1),
            dict(type="submit", node="writer", node_type="implement", attempt=2, fence=2,
                 status="submitted", state="submitted", sample_ref="ctx_r2",
                 family="openai", model="gpt-synthetic", timestamp=2.2),
            dict(type="receipt", node="writer", node_type="implement", attempt=2, fence=2,
                 status="completed", exit_code=0, sample_ref="ctx_r2", commit="e" * 40,
                 family="openai", model="gpt-synthetic", timestamp=2.3),
            # Late receipt for superseded attempt 1 arrives even after attempt 2 completed.
            dict(type="receipt", node="writer", node_type="implement", attempt=1, fence=1,
                 status="completed", exit_code=0, sample_ref="ctx_r1", commit="d" * 40,
                 family="google", model="gemini-synthetic", timestamp=2.4),
        ]
        prior = {}
        lineage = replay_lineage(events, prior_writer_families=prior)
        self.assertEqual(prior.get("writer"), {"google"})
        self.assertEqual(lineage["writer"]["family"], "openai")
        for node in nodes:
            if node["type"] == "review":
                excl = resolve_review_exclusion(node, by_id, lineage=lineage, prior_writer_families=prior)
                self.assertFalse(excl["blocked"], (node["id"], excl))
                self.assertEqual(excl["excluded"], {"google", "openai"}, node["id"])


class ReviewResumeTests(test_workro_run._WorkroRunRealEndToEndBase, unittest.TestCase):
    def test_two_live_families_stop_then_only_security_runs_on_resume(self):
        branch = "workro/high-impl"
        tip = self._setup_high_risk_stack(branch, security=False)
        config = json.loads(self.orca_state.read_text())
        self.orca_state.write_text(json.dumps(dict(config, decisions=["approve"] * 3)))
        args = ("high", {"FAKE_WAIT_COMMIT": tip, "FAKE_BRANCH": branch}, ["--risk", "high"])
        stopped = self._run_real_driver(*args)
        self.assertNotEqual(stopped.returncode, 0, stopped.stdout)
        self.assertIn("missing_security_review", stopped.stderr)
        history = Ledger(str(self.state_dir))
        before = history.read_events()
        self.assertCountEqual([e["node"] for e in before if e["type"] == "submit"],
                              ["high-impl", "high-rev-blind_primary", "high-rev-blind_secondary"])
        self.assertFalse(any(e["type"] in ("accept", "pr_opened") or e.get("reason") == "review_rework" for e in before))
        reports = [self.state_dir / e["report_path"] for e in before
                   if e["type"] == "receipt" and e["node"].startswith("high-rev-blind_")]
        self.assertEqual(len(reports), 2)
        contents = [path.read_bytes() for path in reports]
        self._add_security_lane()
        resumed = self._run_real_driver(*args)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        tail = history.read_events()[len(before):]
        self.assertEqual([e["node"] for e in tail if e["type"] == "submit"], ["high-rev-security"])
        self.assertFalse(any(e["node"] == "high-impl" for e in tail if e["type"] in ("route", "claim")))
        self.assertEqual([path.read_bytes() for path in reports], contents)
        accepted, = [e for e in tail if e["type"] == "accept" and e["node"] == "high-impl"]
        self.assertEqual(accepted["sha"], tip)
        self.assertEqual(set(accepted["review_families"]), {"anthropic", "xai", "cursor"})
        self.assertCountEqual(accepted["review_nodes"], ["high-rev-blind_primary", "high-rev-blind_secondary", "high-rev-security"])


class ShipReviewTests(unittest.TestCase):
    def setUp(self):
        self.command = test_ship.ShipTest()
        self.addCleanup(self.command.doCleanups)
        self.command.setUp()
        self.task = self.command.task

    def test_missing_security_blocks_ship_with_two_passing_blind_reviews(self):
        self.command.task = self.command.evidence(8, test_ship.HEAD, "high", reviewers=test_ship.REVIEWERS[:2])
        self.command.task["pr"] = self.task["pr"]
        self.command.refuse("missing_security_review", preflight=True)

    def test_failed_security_cannot_be_omitted_from_ship(self):
        security = self.task["verdicts"].pop()
        history = Ledger(self.task["engine_state_dir"])
        receipt = next(e for e in history.read_events() if e.get("report_path") == security)
        history.append(dict(receipt, status="failed", exit_code=1))
        self.command.refuse("missing_security_review", preflight=True)

    def test_stale_security_receipt_is_not_counted_as_receipted(self):
        security = self.task["verdicts"].pop()
        path = Path(self.task["engine_state_dir"]) / security
        verdict = json.loads(path.read_text(encoding="utf-8"))
        verdict["tip"] = "f" * 40
        path.write_text(json.dumps(verdict), encoding="utf-8")
        self.command.refuse("missing_security_review", preflight=True)

    def test_rejected_security_on_current_head_counts_as_receipted(self):
        security = self.task["verdicts"].pop()
        path = Path(self.task["engine_state_dir"]) / security
        verdict = json.loads(path.read_text(encoding="utf-8"))
        verdict["verdict"] = "reject"
        path.write_text(json.dumps(verdict), encoding="utf-8")
        self.command.refuse("insufficient_high_risk_reviews", preflight=True)


class LegacyHighRiskReplayGateTests(unittest.TestCase):
    """B3: replayed legacy two-review high-tier ledgers stay refused at local accept, remote accept, and ship."""

    @staticmethod
    def _seed_legacy_split(ledger, *, item_ref, repo, writer_node, review_nodes, base_sha=None):
        split_dir = Path(ledger.state_dir) / "handover-splits"
        split_dir.mkdir(parents=True, exist_ok=True)
        split = [writer_node, *review_nodes]
        raw = json.dumps(split, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        import hashlib
        digest = hashlib.sha256(raw).hexdigest()
        safe = hashlib.sha256(item_ref.encode("utf-8")).hexdigest()
        (split_dir / f"{safe}.json").write_bytes(raw)
        persisted = {"item_ref": item_ref, "kind": "implement", "acceptance": ["checks pass"], "data_level": "normal"}
        if base_sha is not None:
            persisted["base_sha"] = base_sha
        ledger.append_many([
            {
                "type": "handover", "node": item_ref, "repo": repo, "node_type": "implement",
                "risk": "high", "timestamp": "2026-12-09T10:00:00Z",
                "graph": json.dumps(persisted, ensure_ascii=True, separators=(",", ":")),
                "acceptance": ["checks pass"], "data_level": "normal", "split_sha256": digest,
            },
            {"type": "graph_accepted", "node": item_ref, "graph": item_ref},
        ])

    def _setup_local_legacy_two_review(self, *, labelled):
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
        self._seed_legacy_split(ledger, item_ref="legacy-split", repo=case.REPO,
                                writer_node=writer, review_nodes=reviews, base_sha=case.base_sha)
        code, rows, err = case.invoke("next")
        self.assertEqual((code, rows[0].get("node")), (0, "impl-1"), (rows, err))
        code, rows, err = case.route_node("impl-1")
        self.assertEqual(code, 0, (rows, err))
        runner, calls = case.make_runner(pr_number=92)
        wt = case.dispatch_writer(runner)
        tip = case.commit_writer(wt, "def answer():\n    return 42\n")
        case.report_writer()
        diff_1 = case.seed_review(wt, tip, "legacy-rev-1", test_high_risk_gates._ANTHROPIC, labelled=False)
        diff_2 = case.seed_review(wt, tip, "legacy-rev-2", test_high_risk_gates._XAI, labelled=False)
        self.assertEqual(diff_1, diff_2)
        return case, wt, tip, diff_1, runner, calls

    def _setup_remote_legacy_two_review(self, *, labelled):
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
        self._seed_legacy_split(case.ledger, item_ref="legacy-remote", repo=case.REPO,
                                writer_node=writer, review_nodes=reviews, base_sha=case.info["base"])
        common = dict(node=case.NODE, node_type="implement", attempt=1, fence=1, repo=case.REPO,
                      sample_ref="ctx_legacy_writer", family="openai", model="gpt-5.4")
        case.ledger.append_many([
            dict(type="claim", node=case.NODE, node_type="implement", attempt=1, fence=1,
                 status="claimed", timestamp=1.0),
            dict(type="route", **common, timestamp=1.1),
            dict(type="submit", status="submitted", state="submitted", sha=case.info["base"],
                 branch=case.info["branch"], placement="agy_cloud", **common, timestamp=1.2),
            dict(type="receipt", status="completed", exit_code=0, commit=case.info["tip"], **common, timestamp=1.3),
        ])
        reports = Path(case.ledger.state_dir) / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        for idx, (model, family) in enumerate((test_accept_remote_guard._ANTHROPIC, test_accept_remote_guard._GOOGLE)):
            rnode = f"review-{idx}"
            rel = f"reports/{rnode}.json"
            (Path(case.ledger.state_dir) / rel).write_text(json.dumps({
                "repo": case.REPO, "base": case.info["base"], "tip": case.info["tip"],
                "diff_sha256": case.info["diff_sha"], "verdict": "approve",
            }), encoding="utf-8")
            rf = dict(node=rnode, node_type="review", attempt=1, fence=idx + 2, repo=case.REPO,
                      sample_ref=f"ctx_{rnode}", family=family, model=model)
            case.ledger.append_many([
                dict(type="claim", node=rnode, node_type="review", attempt=1, fence=idx + 2,
                     status="claimed", timestamp=2.0 + idx),
                dict(type="route", **rf, timestamp=2.1 + idx),
                dict(type="submit", status="submitted", state="submitted", sha=case.info["base"],
                     placement="local", **rf, timestamp=2.2 + idx),
                dict(type="receipt", status="completed", exit_code=0, report_path=rel, **rf, timestamp=2.3 + idx),
            ])
        return case

    def test_legacy_two_review_graph_refused_at_local_accept(self):
        for labelled in (False, True):
            with self.subTest(labelled=labelled):
                case, _wt, _tip, _diff, runner, calls = self._setup_local_legacy_two_review(labelled=labelled)
                expected = "missing_security_review" if labelled else "unlabelled_high_risk_review"
                case.assert_gate_closed(runner, calls, accept_reason=expected, pr_reason="missing_accept",
                                        review_nodes=["legacy-rev-1", "legacy-rev-2"])

    def test_legacy_two_review_graph_refused_at_remote_accept(self):
        for labelled in (False, True):
            with self.subTest(labelled=labelled):
                case = self._setup_remote_legacy_two_review(labelled=labelled)
                expected = "missing_security_review" if labelled else "insufficient_high_risk_reviews"
                res = case._accept()
                self.assertEqual((res.accepted, res.reason), (False, expected), res.decision)
                self.assertEqual(test_high_risk_gates._gate_events(case.ledger, case.NODE)["accept"], [])

    def test_legacy_two_review_graph_refused_at_ship_despite_older_writer_accept(self):
        for labelled in (False, True):
            with self.subTest(labelled=labelled):
                cmd = test_ship.ShipTest()
                self.addCleanup(cmd.doCleanups)
                cmd.setUp()
                cmd.task = cmd.evidence(8, test_ship.HEAD, "high", reviewers=test_ship.REVIEWERS[:2])
                cmd.task["pr"] = 7
                history = Ledger(cmd.task["engine_state_dir"])
                orig = history.read_events()
                # Replace individual handovers with a single replayed legacy two-review high-tier split.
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
                self._seed_legacy_split(history, item_ref="legacy-ship-split", repo=test_ship.REPO,
                                        writer_node=writer, review_nodes=reviews, base_sha=test_ship.BASE)
                history.append_many(kept)
                expected = "missing_security_review" if labelled else "review_proof_mismatch"
                cmd.refuse(expected, preflight=True)

    def test_separately_planned_two_review_high_tier_graph_refused_at_accept(self):
        case = test_high_risk_gates.LocalCliHighRiskGateTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        wt, tip, runner, calls = case._ready_writer()
        for rev_id, role, reviewer in (
            ("rev-primary", "blind_primary", test_high_risk_gates._ANTHROPIC),
            ("rev-secondary", "blind_secondary", test_high_risk_gates._XAI),
        ):
            ho_path = case.root / f"handover-{rev_id}.json"
            ho_path.write_text(json.dumps({
                "item_ref": rev_id, "repo": case.REPO, "acceptance": ["review passes"], "data_level": "normal",
                "handed_at": "2026-12-09T10:01:00Z", "kind": "review", "review_role": role,
                "writer_node": {
                    "id": "impl-1", "type": "implement", "risk": "high",
                    "actual_family": "openai", "mainline": "impl-1",
                },
            }), encoding="utf-8")
            code, rows, err = case.invoke("intake-handover", str(ho_path))
            self.assertEqual(code, 0, (rev_id, rows, err))
            code, rows, err = case.invoke("plan", rev_id)
            self.assertEqual(code, 0, (rev_id, rows, err))
            case.seed_review(wt, tip, rev_id, reviewer, role=role, labelled=False)

        case.assert_gate_closed(runner, calls, accept_reason="missing_security_review", pr_reason="missing_accept",
                                review_nodes=["rev-primary", "rev-secondary"])
        case.assert_gate_closed(runner, calls, accept_reason="missing_security_review", pr_reason="missing_accept")


class WriterActualHighRiskOpenPRTests(unittest.TestCase):
    """High-tier accept_worker_result with writer_actual allows open_pr for the exact accepted tip and diff."""

    def test_writer_actual_high_risk_accept_then_open_pr_succeeds(self):
        tmp_dir = tempfile.TemporaryDirectory(prefix="workro-s1a-open-pr-")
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
