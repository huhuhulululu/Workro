"""Issue 319: high-risk review nodes need two independent reviewer families.

Synthetic config and readings only. Covers the excluded rows for lanes dropped before
candidacy, the last_resort rating flag, and family independence. Nodes that are not
high-risk reviews keep the base result.
"""

from __future__ import annotations

import copy
import unittest
from unittest import mock

from tests._helpers_route import (
    ROUTE_NOW,
    build_env,
    make_account,
    make_lane,
    make_node,
    make_rating,
    verified_writer,
)
from workro.route import route

WRITER = "google"


def _rating(rid, agent, family, model, *, task_type="review", priority=0, group=None, source="benchmark",
            **extra):
    row = make_rating(rid, task_type=task_type, agent=agent, family=family, group=group or family,
                      model=model, priority=priority, source=source)
    row.update(extra)
    return row


def _accounts():
    return [
        make_account("acct-g1", lane="agy", family="google", group="google"),
        make_account("acct-g2", lane="agy", family="google", group="google", state="exhausted"),
        make_account("acct-x1", lane="cursor", family="xai", group="xai"),
        make_account("acct-x2", lane="grok", family="xai", group="xai"),
        make_account("acct-a1", lane="claude", family="anthropic", group="anthropic"),
        make_account("acct-o1", lane="codex", family="openai", group="openai"),
    ]


def _lanes():
    return [
        make_lane("agy-local", agent="agy"),
        make_lane("cursor-local", agent="cursor"),
        make_lane("grok-local", agent="grok"),
        make_lane("claude-local", agent="claude"),
        make_lane("codex-local", agent="codex", status="stopped"),
        make_lane("codex-remote", agent="codex", placement="remote"),
    ]


def _ratings(*, claude=True):
    rows = [
        _rating("rv-agy", "agy", "google", "gemini-2.5-pro"),
        _rating("rv-cursor", "cursor", "xai", "grok-4.7", priority=1),
        _rating("im-grok", "grok", "xai", "grok-4.7", task_type="implement"),
        _rating("rv-codex", "codex", "openai", "gpt-5.4", priority=2),
    ]
    if claude:
        rows.append(_rating("rv-claude", "claude", "anthropic", "claude-opus-4", priority=0, last_resort=True))
    return rows


def _node(risk="high", task_type="review", data_level="local_only"):
    return make_node("node-319", task_type=task_type, risk=risk, data_level=data_level,
                     writer=verified_writer(WRITER))


def _route(ratings, lanes=None, accounts=None, node=None, local=None, **kwargs):
    config, snapshot = build_env(ratings, _lanes() if lanes is None else lanes,
                                 _accounts() if accounts is None else accounts, local=local)
    return route(_node() if node is None else node, config, snapshot, ROUTE_NOW, **kwargs)


def _pair(result):
    return result.get("lane_id"), (result.get("second_reviewer") or {}).get("lane_id")


BASE_DROPPED = [
    {"cand": "codex-local", "reason": "data_level_local_only"},
    {"cand": "codex-remote", "reason": "data_level_local_only"},
]
WRITER_ROW = {"cand": "agy-local/gemini-2.5-pro", "reason": "writer_family"}
NO_RATING_GROK = {"cand": "grok-local", "reason": "no_rating_for_task_type"}
CLAUDE_HIGH_RISK_ONLY = {"cand": "claude-local/claude-opus-4", "reason": "last_resort_high_risk_only"}


class HighRiskReviewFamilyTest(unittest.TestCase):
    def test_t1_replay_routes_with_last_resort_and_explains_dropped_lanes(self):
        result = _route(_ratings())
        self.assertNotIn("reason", result, result)
        self.assertEqual(_pair(result), ("cursor-local", "claude-local"))
        self.assertEqual({result["family"], result["second_reviewer"]["family"]}, {"xai", "anthropic"})
        self.assertEqual(result["excluded"], BASE_DROPPED + [WRITER_ROW, NO_RATING_GROK])
        self.assertNotIn("acct-g2", {result["account"], result["second_reviewer"]["account"]})

    def test_t2_live_openai_lane_takes_the_seat_before_last_resort(self):
        lanes = _lanes() + [make_lane("codex-local-live", agent="codex-live", account_lane="codex")]
        ratings = _ratings() + [_rating("rv-codex-live", "codex-live", "openai", "gpt-5.4", priority=3)]
        result = _route(ratings, lanes=lanes)
        self.assertNotIn("reason", result, result)
        self.assertEqual(_pair(result), ("cursor-local", "codex-local-live"))
        self.assertIn({"cand": "claude-local/claude-opus-4/acct-a1", "reason": "last_resort_not_needed"},
                      result["excluded"])
        self.assertIn(NO_RATING_GROK, result["excluded"])

    def test_t3_without_last_resort_lists_sole_family(self):
        result = _route(_ratings(claude=False))
        self.assertEqual(result["reason"], "two_reviewer_families_unavailable")
        self.assertEqual(result["excluded"], BASE_DROPPED + [
            WRITER_ROW,
            NO_RATING_GROK,
            {"cand": "claude-local", "reason": "no_rating_for_task_type"},
            {"cand": "cursor-local/grok-4.7/acct-x1", "reason": "sole_reviewer_family:xai"},
        ])

    def test_t4_two_xai_lanes_never_count_as_two_families(self):
        ratings = [_rating("rv-cursor", "cursor", "xai", "grok-4.7", priority=0),
                   _rating("rv-grok", "grok", "xai", "grok-4.7", priority=1)]
        lanes = [make_lane("cursor-local", agent="cursor"), make_lane("grok-local", agent="grok")]
        accounts = [make_account("acct-x1", lane="cursor", family="xai", group="xai"),
                    make_account("acct-x2", lane="grok", family="xai", group="xai")]
        result = _route(ratings, lanes=lanes, accounts=accounts)
        self.assertEqual(result["reason"], "two_reviewer_families_unavailable")
        self.assertNotIn("second_reviewer", result)
        self.assertEqual(result["excluded"], [
            {"cand": "cursor-local/grok-4.7/acct-x1", "reason": "sole_reviewer_family:xai"},
            {"cand": "grok-local/grok-4.7/acct-x2", "reason": "sole_reviewer_family:xai"},
        ])

    @staticmethod
    def _shared_account_case():
        from tests.test_replay import fixture

        s1 = fixture("S1")
        agy_lane = next(dict(item) for item in s1["config"]["lanes"]["lanes"] if item["id"] == "agy-local")
        s1["config"]["lanes"]["lanes"] = [
            agy_lane, dict(agy_lane, id="agy-claude", agent="claude", account_lane="agy", priority=1)]
        routing = s1["config"]["routing"]
        routing["groups"].update({"Gemini Models": ["google"], "Claude and GPT models": ["anthropic"]})
        routing["group_members"] = {"Gemini Models": ["acct-shared"], "Claude and GPT models": ["acct-shared"]}
        routing["ratings"] = [
            _rating("rv-agy", "agy", "google", "gemini-2.5-pro", priority=1, group="Gemini Models", source="owner line"),
            _rating("rv-claude", "claude", "anthropic", "claude-sonnet-4-6", priority=2, group="Claude and GPT models",
                    source="owner line"),
        ]
        reading = {"lane": "agy", "account": "acct-shared", "paid": False, "state": "enough",
                   "windows": {"5h": 80, "7d": 80}, "cooldown_until": None, "reset_at": None}
        s1["snapshot"]["accounts"] = [dict(reading, family="google", group="Gemini Models"),
                                      dict(reading, family="anthropic", group="Claude and GPT models")]
        s1["snapshot"]["key_allow"] = [
            {"key": "key-a", "account": "acct-shared", "model": model, "allowed": True}
            for model in ("gemini-2.5-pro", "claude-sonnet-4-6")]
        return s1, agy_lane

    def test_two_families_on_one_shared_account_keep_base_rows(self):
        # Spec B: two surviving families with no legal pair (one shared agy account, as in
        # tests/test_route.py) add no sole_reviewer_family rows; the excluded list stays empty.
        s1, _agy_lane = self._shared_account_case()
        self.assertEqual((s1["node"]["type"], s1["node"]["risk"]), ("review", "high"))
        result = route(s1["node"], s1["config"], s1["snapshot"], s1["now"])
        self.assertEqual(result.get("reason"), "two_reviewer_families_unavailable", result)
        self.assertEqual(result["excluded"], [])

    def test_two_families_without_pair_add_no_new_rows_with_unrated_lane(self):
        # Spec D: with two or more surviving families and no legal pair, no row this issue adds
        # (no_rating_for_task_type included) is written; the list equals the base result (empty).
        s1, agy_lane = self._shared_account_case()
        s1["config"]["lanes"]["lanes"].append(dict(agy_lane, id="grok-local", agent="grok", priority=3))
        self.assertFalse(any(r["agent"] == "grok" for r in s1["config"]["routing"]["ratings"]))
        result = route(s1["node"], s1["config"], s1["snapshot"], s1["now"])
        self.assertEqual(result.get("reason"), "two_reviewer_families_unavailable", result)
        self.assertEqual(result["excluded"], [])

    def test_two_families_without_pair_add_no_local_only_or_last_resort_rows(self):
        # Spec D: a local_only drop, an unrated lane and an unpaired last_resort candidate of a
        # surviving family add no rows either when no pair exists across two families.
        s1, agy_lane = self._shared_account_case()
        s1["node"]["data_level"] = "local_only"
        s1["config"]["lanes"]["lanes"] += [
            dict(agy_lane, id="grok-local", agent="grok", priority=3),
            dict(agy_lane, id="agy-remote", placement="remote", priority=4),
        ]
        s1["config"]["routing"]["ratings"].append(
            _rating("rv-agy-spare", "agy", "google", "gemini-2.5-flash", priority=5, group="Gemini Models",
                    source="owner line", last_resort=True))
        s1["snapshot"]["key_allow"].append(
            {"key": "key-a", "account": "acct-shared", "model": "gemini-2.5-flash", "allowed": True})
        result = route(s1["node"], s1["config"], s1["snapshot"], s1["now"])
        self.assertEqual(result.get("reason"), "two_reviewer_families_unavailable", result)
        self.assertEqual(result["excluded"], [])

    def test_last_resort_never_used_for_single_high_risk_review(self):
        result = _route(_ratings(), required_reviewer_families=1)
        self.assertEqual(result["lane_id"], "cursor-local")
        self.assertIn(CLAUDE_HIGH_RISK_ONLY, result["excluded"])

    def test_t6_normal_risk_review_keeps_base_and_skips_last_resort(self):
        node = _node(risk="normal")
        result = _route(_ratings(), node=node)
        self.assertEqual(result["lane_id"], "cursor-local")
        self.assertEqual(result["excluded"], [WRITER_ROW, CLAUDE_HIGH_RISK_ONLY])
        base = _route(_ratings(claude=False), node=node)
        self.assertEqual({k: v for k, v in result.items() if k != "excluded"},
                         {k: v for k, v in base.items() if k != "excluded"})
        self.assertEqual([row for row in result["excluded"] if row != CLAUDE_HIGH_RISK_ONLY], base["excluded"])


class LocalOnlyDroppedRowsTest(unittest.TestCase):
    """Finding 1: every lane the local_only filter removes is explained on every return path."""

    def test_early_return_with_no_local_lane_lists_every_dropped_lane(self):
        lanes = [make_lane("codex-local", agent="codex", status="stopped"),
                 make_lane("codex-remote", agent="codex", placement="remote"),
                 make_lane("claude-cloud", agent="claude", placement="claude_cloud")]
        result = _route(_ratings(), lanes=lanes)
        self.assertEqual(result["reason"], "data_level_local_only")
        self.assertEqual(result["excluded"], BASE_DROPPED + [
            {"cand": "claude-cloud", "reason": "data_level_local_only"}])

    def test_early_return_on_other_nodes_keeps_base_rows(self):
        lanes = [make_lane("codex-remote", agent="codex", placement="remote")]
        for node in (_node(risk="normal"), _node(task_type="implement")):
            with self.subTest(node_type=node["type"], risk=node["risk"]):
                result = _route(_ratings(claude=False), lanes=lanes, node=node)
                self.assertEqual(result["reason"], "data_level_local_only")
                self.assertEqual(result["excluded"], [])

    def test_config_error_returns_after_the_filter_keep_the_rows(self):
        bad = _ratings()
        bad[-1]["last_resort"] = "yes"
        cases = (
            ("invalid_required_reviewer_families", _ratings(), {"required_reviewer_families": 3}),
            ("invalid_routing_config", bad, {}),
        )
        for reason, ratings, kwargs in cases:
            with self.subTest(reason=reason):
                result = _route(ratings, **kwargs)
                self.assertEqual(result["reason"], reason)
                self.assertEqual(result["excluded"], BASE_DROPPED)

    def test_run_constraint_return_keeps_the_rows_once(self):
        result = _route(_ratings(), placement_constraint="lane:codex-remote")
        self.assertEqual(result["reason"], "data_level_local_only")
        self.assertEqual(result["excluded"], BASE_DROPPED)

    def test_capacity_refusal_keeps_the_rows(self):
        result = _route(_ratings(), local={"state": "exhausted"})
        self.assertEqual(result["reason"], "backpressure")
        self.assertEqual(result["excluded"][:2], BASE_DROPPED)


class LastResortPerCandidateTest(unittest.TestCase):
    """Finding 2: last_resort_not_needed is decided per (rating, lane, account, model)."""

    def test_unused_last_resort_on_a_chosen_lane_and_account_gets_its_row(self):
        ratings = [
            _rating("rv-cursor", "cursor", "xai", "grok-4.7", priority=0),
            _rating("rv-cursor-spare", "cursor", "xai", "grok-4", priority=1, last_resort=True),
            _rating("rv-claude", "claude", "anthropic", "claude-opus-4", priority=2),
        ]
        lanes = [make_lane("cursor-local", agent="cursor"), make_lane("claude-local", agent="claude")]
        accounts = [make_account("acct-x1", lane="cursor", family="xai", group="xai"),
                    make_account("acct-a1", lane="claude", family="anthropic", group="anthropic")]
        result = _route(ratings, lanes=lanes, accounts=accounts)
        self.assertNotIn("reason", result, result)
        self.assertEqual(_pair(result), ("cursor-local", "claude-local"))
        self.assertEqual((result["model"], result["account"]), ("grok-4.7", "acct-x1"))
        self.assertEqual(result["excluded"], [
            {"cand": "cursor-local/grok-4/acct-x1", "reason": "last_resort_not_needed"}])

    def test_last_resort_in_a_seat_gets_no_row(self):
        result = _route(_ratings())
        self.assertEqual(result["second_reviewer"]["account"], "acct-a1")
        self.assertNotIn("last_resort_not_needed", {row["reason"] for row in result["excluded"]})


class LastResortOutsideHighRiskTest(unittest.TestCase):
    """Finding 3: off high-risk reviews a last_resort candidate never reaches capacity handling."""

    def _env(self, last_resort):
        ratings = [_rating("rv-claude", "claude", "anthropic", "claude-opus-4", last_resort=last_resort),
                   _rating("im-claude", "claude", "anthropic", "claude-opus-4", task_type="implement",
                           last_resort=last_resort)]
        lanes = [make_lane("claude-local", agent="claude")]
        accounts = [make_account("acct-a1", lane="claude", family="anthropic", group="anthropic")]
        return ratings, lanes, accounts

    def test_local_capacity_never_turns_into_backpressure(self):
        node = _node(risk="normal", data_level=None)
        ratings, lanes, accounts = self._env(False)
        control = _route(ratings, lanes=lanes, accounts=accounts, node=node, local={"state": "exhausted"})
        self.assertEqual(control["reason"], "backpressure")
        ratings, lanes, accounts = self._env(True)
        result = _route(ratings, lanes=lanes, accounts=accounts, node=node, local={"state": "exhausted"})
        self.assertEqual(result["reason"], "no_legal_candidate")
        self.assertEqual(result["excluded"], [CLAUDE_HIGH_RISK_ONLY])

    def test_only_last_resort_candidate_is_no_legal_candidate_on_other_nodes(self):
        ratings, lanes, accounts = self._env(True)
        nodes = (
            ("review-normal", _node(risk="normal", data_level=None), {}),
            ("review-small", _node(risk="small", data_level=None), {}),
            ("review-high-single", _node(data_level=None), {"required_reviewer_families": 1}),
            ("implement-high", _node(risk="high", task_type="implement", data_level=None), {}),
        )
        for name, node, kwargs in nodes:
            with self.subTest(node=name):
                result = _route(ratings, lanes=lanes, accounts=accounts, node=node,
                                inflight_by_lane={"claude-local": 99}, **kwargs)
                self.assertEqual(result["reason"], "no_legal_candidate")
                self.assertEqual(result["excluded"], [CLAUDE_HIGH_RISK_ONLY])


class LastResortRankingTest(unittest.TestCase):
    """Finding 4: an unused last_resort candidate never changes the chosen reviewers."""

    def _three_cloud_lanes(self, *, spare):
        ratings = [
            _rating("rv-claude", "claude", "anthropic", "claude-opus-4", priority=1),
            _rating("rv-codex", "codex", "openai", "gpt-5.4", priority=2),
            _rating("rv-grok", "grok", "xai", "grok-4.7", priority=3),
        ]
        lanes = [make_lane("claude-cloud", agent="claude", placement="claude_cloud"),
                 make_lane("codex-cloud", agent="codex", placement="agy_cloud"),
                 make_lane("grok-cloud", agent="grok", placement="agy_cloud")]
        accounts = [make_account("acct-a1", lane="claude", family="anthropic", group="anthropic"),
                    make_account("acct-o1", lane="codex", family="openai", group="openai"),
                    make_account("acct-x1", lane="grok", family="xai", group="xai")]
        if spare:
            ratings.append(_rating("rv-spare", "spare", "xai", "grok-4", priority=0, last_resort=True))
            lanes.append(make_lane("spare-cloud", agent="spare", placement="agy_cloud"))
            accounts.append(make_account("acct-x9", lane="spare", family="xai", group="xai"))
        return _route(ratings, lanes=lanes, accounts=accounts, node=_node(data_level=None))

    def test_three_cloud_lane_case_picks_the_same_pair(self):
        base = self._three_cloud_lanes(spare=False)
        result = self._three_cloud_lanes(spare=True)
        self.assertNotIn("reason", base, base)
        self.assertEqual(_pair(base), ("claude-cloud", "codex-cloud"))
        self.assertEqual({k: v for k, v in result.items() if k != "excluded"},
                         {k: v for k, v in base.items() if k != "excluded"})
        self.assertEqual(result["excluded"], base["excluded"] + [
            {"cand": "spare-cloud/grok-4/acct-x9", "reason": "last_resort_not_needed"}])


class LastResortValidationTest(unittest.TestCase):
    """Finding 5: a non-boolean last_resort fails the routing config like tier and model_tier."""

    def test_non_boolean_last_resort_is_invalid_routing_config(self):
        for value in ("true", 1, 0, None, [], {}):
            for node in (_node(), _node(risk="normal", data_level=None), _node(task_type="implement")):
                with self.subTest(value=value, node_type=node["type"], risk=node["risk"]):
                    ratings = _ratings(claude=False)
                    ratings[1]["last_resort"] = value
                    self.assertEqual(_route(ratings, node=node)["reason"], "invalid_routing_config")

    def test_boolean_last_resort_is_accepted(self):
        for value in (True, False):
            ratings = _ratings(claude=False)
            ratings[0]["last_resort"] = value
            self.assertNotEqual(_route(ratings)["reason"], "invalid_routing_config")


def _high_risk_review(node):
    return (isinstance(node, dict) and isinstance(node.get("type"), str) and node["type"].strip() == "review"
            and node.get("risk") == "high")


def _record_scenario_calls(testcase):
    from tests import test_route_scenarios as scenarios

    real_route, calls = scenarios.route, []

    def recorder(*args, **kwargs):
        calls.append(copy.deepcopy((args, kwargs)))
        return real_route(*args, **kwargs)

    outcome = unittest.TestResult()
    with mock.patch.object(scenarios, "route", recorder):
        unittest.defaultTestLoader.loadTestsFromModule(scenarios).run(outcome)
    testcase.assertEqual((outcome.errors, outcome.failures, outcome.unexpectedSuccesses), ([], [], []))
    return calls


def _call(args, kwargs):
    try:
        return route(*copy.deepcopy(args), **copy.deepcopy(kwargs))
    except Exception as exc:  # noqa: BLE001 - compared, never swallowed
        return ("raised", type(exc).__name__, str(exc))


def _with_ratings(args, kwargs, change):
    args, kwargs = copy.deepcopy(args), copy.deepcopy(kwargs)
    config = args[1] if len(args) > 1 else kwargs.get("config")
    ratings = (config.get("routing") or {}).get("ratings") if isinstance(config, dict) else None
    if not isinstance(ratings, list):
        return None
    change(ratings, args[0] if args else kwargs.get("node"))
    return args, kwargs


def _all_false(ratings, _node):
    for row in ratings:
        if isinstance(row, dict):
            row["last_resort"] = False


def _other_task_type(ratings, node):
    node_type = node.get("type") if isinstance(node, dict) else None
    ratings.append(_rating("lr-other-type", "claude", "anthropic", "claude-opus-4",
                           task_type="review" if node_type != "review" else "implement", last_resort=True))


def _no_lane_agent(ratings, node):
    node_type = node.get("type") if isinstance(node, dict) else "implement"
    ratings.append(_rating("lr-no-lane", "lr-agent-without-lane", "anthropic", "claude-opus-4",
                           task_type=node_type, last_resort=True))


class ScenarioNodesUnchangedTest(unittest.TestCase):
    """T7: every scenario-test node that is not a high-risk review routes exactly as without last_resort."""

    def test_t7_scenario_nodes_match_base_with_inapplicable_last_resort(self):
        calls = [call for call in _record_scenario_calls(self) if not _high_risk_review(
            call[0][0] if call[0] else call[1].get("node"))]
        self.assertGreater(len(calls), 50)
        compared = 0
        for idx, (args, kwargs) in enumerate(calls):
            base = _call(args, kwargs)
            for name, change in (("all_false", _all_false), ("other_task_type", _other_task_type),
                                 ("no_lane_agent", _no_lane_agent)):
                variant = _with_ratings(args, kwargs, change)
                if variant is None:
                    continue
                with self.subTest(call=idx, variant=name):
                    self.assertEqual(_call(*variant), base)
                    compared += 1
        self.assertGreater(compared, 100)


if __name__ == "__main__":
    unittest.main()
