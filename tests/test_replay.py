import unittest
from workro.route import route
from tests.replay_helpers import load_replay_fixture as fixture


def metric_a(result, snapshot, config):
    """Plan §10.3 Metric A: paid account served while a subscription in the same group is enough & key-allowed."""
    if not result.get("account"):
        return 0
    accounts = snapshot["accounts"]
    chosen = next(a for a in accounts if a["account"] == result["account"])
    if chosen.get("paid") is not True:
        return 0
    lane = next(l for l in config["lanes"]["lanes"] if l["id"] == result["lane_id"])
    key_allow = snapshot["key_allow"]
    has_sub = any(
        a.get("group") == chosen.get("group")
        and a.get("paid") is False
        and a.get("state") == "enough"
        and any(
            k.get("key") == lane.get("key")
            and k.get("account") == a.get("account")
            and k.get("model") == result["model"]
            and k.get("allowed") is True
            for k in key_allow
        )
        for a in accounts
    )
    return 1 if has_sub else 0


class ReplayTest(unittest.TestCase):
    def _assert_r1(self, x, result):
        self.assertEqual(result["agent"], "codex")
        self.assertEqual(result["account"], "acct-a5")
        self.assertEqual(metric_a(result, x["snapshot"], x["config"]), 0)

    def _assert_r2(self, result, lanes, routing):
        # Review nodes reject non-local vm_pro as review_placement_not_deliverable before key checks.
        self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "review_placement_not_deliverable"}, result["excluded"])
        self.assertEqual(result["agent"], "grok")
        self.assertEqual(result["lane_id"], "grok-local")
        self.assertEqual(result["placement"], "local")

    def _assert_s1(self, result):
        self.assertEqual(result["agent"], "grok")
        self.assertEqual(result["second_reviewer"]["agent"], "agy")

    def _assert_s2(self, phi_result, review_result):
        # Review nodes no longer overflow to non-local remote-a; local exhaustion returns backpressure.
        self.assertEqual(phi_result["reason"], "no_legal_candidate")
        self.assertIsNone(review_result["placement"])
        self.assertEqual(review_result["reason"], "backpressure")
        self.assertIn({"cand": "codex-remote/gpt-5.4", "reason": "review_placement_not_deliverable"}, review_result["excluded"])
        self.assertIn({"cand": "codex-local/gpt-5.4/acct-a5", "reason": "local_capacity"}, review_result["excluded"])

    def test_r1_subscription_maximum(self):
        x = fixture("R1")
        self._assert_r1(x, route(x["node"], x["config"], x["snapshot"], x["now"]))

    def test_r2_exhausted_key(self):
        x = fixture("R2")
        self._assert_r2(route(x["node"], x["config"], x["snapshot"], x["now"]), x["config"]["lanes"], x["config"]["routing"])

    def test_s1_distinct_families(self):
        x = fixture("S1")
        self._assert_s1(route(x["node"], x["config"], x["snapshot"], x["now"]))

    def test_s2_two_nodes_local_queue_and_overflow(self):
        x = fixture("S2")
        self._assert_s2(
            route(x["nodes"]["phi_implement"], x["config"], x["snapshot"], x["now"]),
            route(x["nodes"]["non_phi_review"], x["config"], x["snapshot"], x["now"]),
        )
