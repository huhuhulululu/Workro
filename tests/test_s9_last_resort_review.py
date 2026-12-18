"""Issue 319 (smaller cut): review ratings marked last_resort.

A last_resort rating may fill only the second seat of a high-risk review, and only when the
result without any last_resort rating (R0) is two_reviewer_families_unavailable. Every other
result is exactly R0. All fixtures are synthetic.
"""

from __future__ import annotations

import copy
import unittest
from unittest.mock import patch

import tests.test_route_scenarios as scenarios
from tests._helpers_route import (
    ROUTE_NOW,
    account,
    build_env,
    lane,
    make_node,
    rating,
    verified_writer,
)
from workro.route import _ROUTE_RISK_TO_EFFORT, route

REVIEW_STAGES = [{"name": "review", "placement_constraint": "any"}]


def strip_last_resort(config):
    """Same config with every last_resort true rating removed (input untouched)."""
    cfg = copy.deepcopy(config)
    routing = cfg.get("routing") if isinstance(cfg, dict) else None
    if isinstance(routing, dict) and isinstance(routing.get("ratings"), list):
        routing["ratings"] = [r for r in routing["ratings"]
                              if not (isinstance(r, dict) and r.get("last_resort") is True)]
    return cfg


def r0(node, config, snapshot, now=ROUTE_NOW, *args, **kwargs):
    return route(copy.deepcopy(node), strip_last_resort(config), copy.deepcopy(snapshot), now, *args, **kwargs)


def is_high_risk_review(node):
    return isinstance(node, dict) and node.get("type") == "review" and node.get("risk") == "high"


def t1_env(*, claude_rating=True, claude_last_resort=True, extra_openai=False):
    ratings = [
        rating("review-agy", task_type="review", agent="agy", family="google", group="google",
               model="gemini-2.5-pro", priority=0),
        rating("review-cursor", task_type="review", agent="cursor", family="xai", group="xai",
               model="grok-4.7", priority=1),
        rating("review-codex", task_type="review", agent="codex", family="openai", group="openai",
               model="gpt-5.4", priority=3),
    ]
    if claude_rating:
        extra = {"last_resort": True} if claude_last_resort else {}
        ratings.append(rating("review-claude", task_type="review", agent="claude", family="anthropic",
                              group="anthropic", model="claude-sonnet-4-6", priority=2, **extra))
    lanes = [
        lane("agy-local", agent="agy"),
        lane("cursor-local", agent="cursor"),
        lane("claude-local", agent="claude"),
        lane("codex-local", agent="codex", status="stopped"),
    ]
    accounts = [
        account("acct-g1", lane="agy", family="google", group="google"),
        account("acct-x1", lane="cursor", family="xai", group="xai"),
        account("acct-n1", lane="claude", family="anthropic", group="anthropic"),
        account("acct-o1", lane="codex", family="openai", group="openai"),
    ]
    if extra_openai:
        ratings.append(rating("review-openai-live", task_type="review", agent="oai", family="openai",
                              group="openai-live", model="gpt-5.4", priority=4))
        lanes.append(lane("openai-local", agent="oai"))
        accounts.append(account("acct-o2", lane="oai", family="openai", group="openai-live"))
    return build_env(ratings, lanes, accounts, stages=REVIEW_STAGES)


def t1_node(*, task_type="review", risk="high"):
    node = {
        "id": "node-lr",
        "type": task_type,
        "risk": risk,
        "repo": "org-a/repo-open",
        "data_level": "local_only",
        "stages": [{"name": "review"}],
        "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
    }
    if task_type == "review":
        node["writer"] = verified_writer("google")
    return node


def seats(result):
    second = result.get("second_reviewer") or {}
    return result.get("lane_id"), second.get("lane_id")


class LastResortReviewTests(unittest.TestCase):
    def test_t1_failing_shape_routes_with_last_resort_second_seat(self):
        cfg, snap = t1_env()
        node = t1_node()
        base = r0(node, cfg, snap)
        self.assertEqual(base["reason"], "two_reviewer_families_unavailable")
        res = route(node, cfg, snap, ROUTE_NOW)
        self.assertIsNone(res.get("reason"))
        self.assertEqual(seats(res), ("cursor-local", "claude-local"))
        self.assertEqual((res["family"], res["second_reviewer"]["family"]), ("xai", "anthropic"))
        self.assertNotEqual(res["account"], res["second_reviewer"]["account"])
        self.assertEqual(res["excluded"], base["excluded"])

    def test_t2_live_normal_openai_lane_wins_and_equals_r0(self):
        cfg, snap = t1_env(extra_openai=True)
        node = t1_node()
        base = r0(node, cfg, snap)
        res = route(node, cfg, snap, ROUTE_NOW)
        self.assertEqual(seats(res), ("cursor-local", "openai-local"))
        self.assertEqual(res, base)

    def test_t3_without_claude_rating_stays_unavailable(self):
        cfg, snap = t1_env(claude_rating=False)
        node = t1_node()
        res = route(node, cfg, snap, ROUTE_NOW)
        self.assertEqual(res["reason"], "two_reviewer_families_unavailable")
        self.assertEqual(res, r0(node, cfg, snap))

    def test_t4_implement_node_never_uses_last_resort_writer(self):
        cfg, snap = t1_env()
        lr_writer = rating("implement-claude", task_type="implement", agent="claude", family="anthropic",
                           group="anthropic", model="claude-sonnet-4-6", priority=0, last_resort=True)
        cfg_only = copy.deepcopy(cfg)
        cfg_only["routing"]["ratings"].append(lr_writer)
        cfg_only["routing"].setdefault("model_tiers", {})["claude-sonnet-4-6"] = "L"
        for risk in sorted(_ROUTE_RISK_TO_EFFORT):
            with self.subTest(risk=risk):
                node = t1_node(task_type="implement", risk=risk)
                self.assertEqual(route(node, cfg, snap, ROUTE_NOW), r0(node, cfg, snap))
                res = route(node, cfg_only, snap, ROUTE_NOW)
                self.assertEqual(res, r0(node, cfg_only, snap))
                self.assertEqual(res["reason"], "no_legal_candidate")
                self.assertIsNone(res["agent"])

    def test_t5_paid_scenario_with_inapplicable_last_resort_rating(self):
        helper = scenarios.PaidLaneBalanceScenarios("test_paid_lane_positive_balance_routes_when_subs_exhausted")
        node = make_node()
        cfg_base, snap = helper._paid_balance_env(25)
        cfg, _ = helper._paid_balance_env(25)
        cfg["routing"]["ratings"].append(rating(
            "review-lr-nolane", task_type="review", agent="agent-nolane", family=scenarios.FAM_B,
            group="grp-a", model="model-m1", last_resort=True))
        res = route(node, cfg, snap, scenarios.NOW)
        self.assertEqual(res, r0(node, cfg, snap, scenarios.NOW))
        self.assertEqual(res["lane_id"], "lane-paid")
        self.assertEqual(res, route(node, cfg_base, snap, scenarios.NOW))

    def test_t6_scenario_sweep_matches_r0(self):
        calls = []
        real_route = scenarios.route

        def recorder(node, config, snapshot, now, *args, **kwargs):
            calls.append(copy.deepcopy((node, config, snapshot, now, args, kwargs)))
            return real_route(node, config, snapshot, now, *args, **kwargs)

        with patch.object(scenarios, "route", recorder):
            suite = unittest.defaultTestLoader.loadTestsFromModule(scenarios)
            outcome = unittest.TestResult()
            suite.run(outcome)
        self.assertEqual((outcome.errors, outcome.failures), ([], []))
        self.assertTrue(calls)

        compared = 0
        lr_rating = rating("review-lr-sweep", task_type="review", agent="agent-lr-sweep", family="anthropic",
                           group="grp-lr-sweep", model="claude-sonnet-4-6", last_resort=True)
        for idx, (node, config, snapshot, now, args, kwargs) in enumerate(calls):
            for with_lr in (False, True):
                cfg = copy.deepcopy(config)
                routing = cfg.get("routing") if isinstance(cfg, dict) else None
                if with_lr:
                    if not (isinstance(routing, dict) and isinstance(routing.get("ratings"), list)):
                        continue
                    routing["ratings"].append(copy.deepcopy(lr_rating))
                base = r0(node, cfg, snapshot, now, *args, **copy.deepcopy(kwargs))
                if is_high_risk_review(node) and base.get("reason") is not None:
                    continue
                with self.subTest(call=idx, with_last_resort=with_lr):
                    res = route(copy.deepcopy(node), cfg, copy.deepcopy(snapshot), now, *args,
                                **copy.deepcopy(kwargs))
                    self.assertEqual(res, base)
                    compared += 1
        self.assertGreater(compared, len(calls), (compared, len(calls), outcome.testsRun))

    def test_t7_last_resort_must_be_exact_bool(self):
        for node in (t1_node(), t1_node(task_type="implement", risk="normal")):
            for bad in ("true", 1, None):
                with self.subTest(node=node["type"], value=bad):
                    cfg, snap = t1_env()
                    claude = next(r for r in cfg["routing"]["ratings"] if r["id"] == "review-claude")
                    claude["last_resort"] = bad
                    res = route(node, cfg, snap, ROUTE_NOW)
                    self.assertEqual(res["reason"], "invalid_routing_config")
            with self.subTest(node=node["type"], value=False):
                cfg_false, snap = t1_env(claude_last_resort=False)
                cfg_absent = copy.deepcopy(cfg_false)
                claude = next(r for r in cfg_false["routing"]["ratings"] if r["id"] == "review-claude")
                claude["last_resort"] = False
                self.assertEqual(route(node, cfg_false, snap, ROUTE_NOW),
                                 route(node, cfg_absent, snap, ROUTE_NOW))
        cfg_false, snap = t1_env(claude_last_resort=False)
        next(r for r in cfg_false["routing"]["ratings"] if r["id"] == "review-claude")["last_resort"] = False
        self.assertEqual(seats(route(t1_node(), cfg_false, snap, ROUTE_NOW)), ("cursor-local", "claude-local"))

    def test_t8_primary_flag_counts_only_seat_one_legal_candidates(self):
        cfg, snap = t1_env()
        next(r for r in cfg["routing"]["ratings"] if r["id"] == "review-codex")["last_resort"] = True
        next(ln for ln in cfg["lanes"]["lanes"] if ln["id"] == "codex-local")["status"] = "live"
        node = t1_node()
        self.assertEqual(r0(node, cfg, snap)["reason"], "two_reviewer_families_unavailable")
        res = route(node, cfg, snap, ROUTE_NOW)
        self.assertIsNone(res.get("reason"))
        self.assertEqual(seats(res), ("cursor-local", "claude-local"))
        self.assertIs(res["single_legal_candidate"], True)
        self.assertIs(res["second_reviewer"]["single_legal_candidate"], False)

    def test_t8_existing_per_chain_flag_test_still_passes(self):
        from tests.test_route import RouteBoundaryTest
        outcome = unittest.TestResult()
        RouteBoundaryTest("test_high_risk_s1_per_chain_single_legal_candidate").run(outcome)
        self.assertEqual((outcome.errors, outcome.failures, outcome.testsRun), ([], [], 1))

    def test_t9_writer_in_last_resort_family_returns_r0(self):
        cfg, snap = t1_env()
        next(ln for ln in cfg["lanes"]["lanes"] if ln["id"] == "agy-local")["status"] = "stopped"
        node = t1_node()
        node["writer"] = verified_writer("anthropic")
        base = r0(node, cfg, snap)
        self.assertEqual(base["reason"], "two_reviewer_families_unavailable")
        res = route(node, cfg, snap, ROUTE_NOW)
        self.assertEqual(res["reason"], "two_reviewer_families_unavailable")
        self.assertIsNone(res.get("placement"))
        self.assertEqual(seats(res), (None, None))
        self.assertIsNone(res.get("second_reviewer"))
        self.assertEqual(res, base)


if __name__ == "__main__":
    unittest.main()
