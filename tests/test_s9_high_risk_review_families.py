"""Issue 319: high-risk review nodes need two independent reviewer families.

Synthetic config and readings only. Covers the excluded rows for lanes dropped before
candidacy, the last_resort rating flag, family independence, and the composer ban on
high-risk review seats. Other node types and risks keep the base result.
"""

from __future__ import annotations

import unittest

from tests._helpers_route import (
    ROUTE_NOW,
    build_env,
    make_account,
    make_lane,
    make_node,
    make_rating,
    review_delivery_env,
    verified_writer,
)
from workro.route import route

WRITER = "google"


def _rating(rid, agent, family, model, *, task_type="review", priority=0, **extra):
    row = make_rating(rid, task_type=task_type, agent=agent, family=family, group=family,
                      model=model, priority=priority)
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


def _node(risk="high", task_type="review"):
    return make_node("node-319", task_type=task_type, risk=risk, data_level="local_only",
                     writer=verified_writer(WRITER))


def _route(ratings, lanes=None, accounts=None, node=None, **kwargs):
    config, snapshot = build_env(ratings, _lanes() if lanes is None else lanes,
                                 _accounts() if accounts is None else accounts)
    return route(_node() if node is None else node, config, snapshot, ROUTE_NOW, **kwargs)


def _pair(result):
    return result.get("lane_id"), (result.get("second_reviewer") or {}).get("lane_id")


BASE_DROPPED = [
    {"cand": "codex-local", "reason": "data_level_local_only"},
    {"cand": "codex-remote", "reason": "data_level_local_only"},
]
WRITER_ROW = {"cand": "agy-local/gemini-2.5-pro", "reason": "writer_family"}


class HighRiskReviewFamilyTest(unittest.TestCase):
    def test_t1_replay_routes_with_last_resort_and_explains_dropped_lanes(self):
        result = _route(_ratings())
        self.assertNotIn("reason", result, result)
        self.assertEqual(_pair(result), ("cursor-local", "claude-local"))
        self.assertEqual({result["family"], result["second_reviewer"]["family"]}, {"xai", "anthropic"})
        self.assertEqual(result["excluded"], BASE_DROPPED + [
            WRITER_ROW,
            {"cand": "grok-local", "reason": "no_rating_for_task_type"},
        ])
        self.assertNotIn("acct-g2", {result["account"], result["second_reviewer"]["account"]})

    def test_t2_live_openai_lane_takes_the_seat_before_last_resort(self):
        lanes = _lanes() + [make_lane("codex-local-live", agent="codex-live", account_lane="codex")]
        ratings = _ratings() + [_rating("rv-codex-live", "codex-live", "openai", "gpt-5.4", priority=3)]
        result = _route(ratings, lanes=lanes)
        self.assertNotIn("reason", result, result)
        self.assertEqual(_pair(result), ("cursor-local", "codex-local-live"))
        self.assertIn({"cand": "claude-local/claude-opus-4/acct-a1", "reason": "last_resort_not_needed"},
                      result["excluded"])
        self.assertIn({"cand": "grok-local", "reason": "no_rating_for_task_type"}, result["excluded"])

    def test_t3_without_last_resort_lists_sole_family(self):
        result = _route(_ratings(claude=False))
        self.assertEqual(result["reason"], "two_reviewer_families_unavailable")
        self.assertIn({"cand": "cursor-local/grok-4.7/acct-x1", "reason": "sole_reviewer_family:xai"},
                      result["excluded"])
        for row in BASE_DROPPED + [WRITER_ROW, {"cand": "grok-local", "reason": "no_rating_for_task_type"}]:
            self.assertIn(row, result["excluded"])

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

    def test_last_resort_never_used_for_single_high_risk_review(self):
        result = _route(_ratings(), required_reviewer_families=1)
        self.assertEqual(result["lane_id"], "cursor-local")
        self.assertIn({"cand": "claude-local/claude-opus-4/acct-a1", "reason": "last_resort_high_risk_only"},
                      result["excluded"])

    def test_t6_normal_risk_review_keeps_base_and_skips_last_resort(self):
        node = _node(risk="normal")
        result = _route(_ratings(), node=node)
        self.assertEqual(result["lane_id"], "cursor-local")
        self.assertEqual(result["excluded"], [
            WRITER_ROW,
            {"cand": "claude-local/claude-opus-4/acct-a1", "reason": "last_resort_high_risk_only"},
        ])
        # Apart from the last_resort row, the excluded list equals the result without that rating.
        base = _route(_ratings(claude=False), node=node)
        self.assertEqual(base["lane_id"], "cursor-local")
        self.assertEqual([row for row in result["excluded"] if row["reason"] != "last_resort_high_risk_only"],
                         base["excluded"])


# Results captured from the base commit for configs with no last_resort key and nodes that are
# not high-risk reviews: (lane_id, second reviewer lane_id, reason, excluded).
_CODEX_WRITER = [{"cand": "codex-local/gpt-5.4", "reason": "writer_family"}]
_BASE_DELIVERY = {
    ("implement", "small"): ("agy-cloud", None, None, []),
    ("implement", "normal"): ("agy-cloud", None, None, []),
    ("implement", "high"): ("agy-cloud", None, None, []),
    ("review", "small"): ("agy-cloud", None, None, _CODEX_WRITER),
    ("review", "normal"): ("agy-cloud", None, None, _CODEX_WRITER),
}
_BELOW_MIN = [{"cand": "grok-local/grok-4.7", "reason": "below_min_tier"}]
_BASE_LOCAL_ONLY = {
    ("implement", "small", None): (None, None, "no_legal_candidate", _BELOW_MIN),
    ("implement", "normal", None): (None, None, "no_legal_candidate", _BELOW_MIN),
    ("implement", "high", None): (None, None, "no_legal_candidate", _BELOW_MIN),
    ("review", "small", None): ("cursor-local", None, None, [WRITER_ROW]),
    ("review", "normal", None): ("cursor-local", None, None, [WRITER_ROW]),
    ("review", "small", 2): (None, None, "two_reviewer_families_unavailable", [WRITER_ROW]),
    ("review", "normal", 2): (None, None, "two_reviewer_families_unavailable", [WRITER_ROW]),
}


def _shape(result):
    return (*_pair(result), result.get("reason"), result.get("excluded"))


class BaseUnchangedTest(unittest.TestCase):
    def test_t7_delivery_fixtures_match_base(self):
        for (node_type, risk), expected in _BASE_DELIVERY.items():
            for second_family in (False, True):
                with self.subTest(node_type=node_type, risk=risk, second_family=second_family):
                    node, config, snapshot = review_delivery_env(
                        now=ROUTE_NOW, node_type=node_type, risk=risk, local_state="enough",
                        include_second_local_family=second_family)
                    self.assertEqual(_shape(route(node, config, snapshot, ROUTE_NOW)), expected)

    def test_t7_local_only_fixture_without_last_resort_matches_base(self):
        for (node_type, risk, required), expected in _BASE_LOCAL_ONLY.items():
            with self.subTest(node_type=node_type, risk=risk, required=required):
                result = _route(_ratings(claude=False), node=_node(risk=risk, task_type=node_type),
                                required_reviewer_families=required)
                self.assertEqual(_shape(result), expected)


if __name__ == "__main__":
    unittest.main()


