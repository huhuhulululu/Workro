"""Sprint-9 s9-bob-route-dispatch: a paid gateway lane is a real last-resort fallback (synthetic data only).

Covers the lane-level launch_model on route and dispatch, and that paid reading rows mapped by no
configured lane, group or paid register are ignored while every other malformed row fails closed.
"""

import copy
import unittest
from unittest.mock import patch

from tests._helpers_route import (
    build_env as _build_env,
    make_account as _make_account,
    make_lane as _make_lane,
    make_node as _make_node,
    make_rating as _make_rating,
)
from workro import dispatch
from workro.readings import load_readings_map
from workro.route import parse_accounts, route

NOW = "2026-12-09T12:00:00Z"
AGENT, FAMILY, GROUP, MODEL = "codex", "openai", "grp-sub", "model-m1"
RATING_LAUNCH = "rating-gw/codex/model-m1"
BOB_LAUNCH = "bob-gw/openai/model-m1-high"
SUB_LANE, BOB_LANE = "lane-sub", "lane-bob"
SUB_CAND = f"{SUB_LANE}/{MODEL}/acct-sub1"
BOB_CAND = f"{BOB_LANE}/{MODEL}/acct-bob1"


def _env(*, sub_state="enough", sub_windows=None, rating_launch=RATING_LAUNCH, bob_launch=BOB_LAUNCH):
    rating = _make_rating("rate-codex", agent=AGENT, family=FAMILY, group=GROUP, model=MODEL)
    if rating_launch is not None:
        rating["launch_model"] = rating_launch
    sub_lane = _make_lane(SUB_LANE, agent=AGENT, account_lane="sub", priority=0)
    bob_lane = _make_lane(BOB_LANE, agent=AGENT, account_lane="bob", priority=1)
    if bob_launch is not None:
        bob_lane["launch_model"] = bob_launch
    accounts = [
        _make_account("acct-sub1", lane="sub", family=FAMILY, group=GROUP, paid=False, state=sub_state,
                      windows={"5h": 80, "7d": 80} if sub_windows is None else sub_windows),
        _make_account("acct-bob1", lane="bob", family=FAMILY, group=GROUP, paid=True, state="enough",
                      windows={"balance": 25.0}),
    ]
    return _build_env(
        [rating], [sub_lane, bob_lane], accounts,
        groups={GROUP: [FAMILY]},
        paid_accounts={GROUP: ["acct-bob1"]},
        account_windows={
            "subscription": {"required": ["5h", "7d"], "optional": []},
            "paid": {"required": ["balance"], "optional": []},
        },
    )


def _shared_account_lane_env(*, sub_state="enough", sub_windows=None):
    # Round 2 reproducer: the bob lane and the paid reading share account_lane "sub" with the subscription;
    # the bob lane outranks the subscription lane and binds acct-sub1 through account_ref.
    rating = _make_rating("rate-codex", agent=AGENT, family=FAMILY, group=GROUP, model=MODEL)
    rating["launch_model"] = RATING_LAUNCH
    bob_lane = _make_lane(BOB_LANE, agent=AGENT, account_lane="sub", priority=0)
    bob_lane["launch_model"] = BOB_LAUNCH
    bob_lane["account_ref"] = "acct-sub1"
    sub_lane = _make_lane(SUB_LANE, agent=AGENT, account_lane="sub", priority=1)
    accounts = [
        _make_account("acct-sub1", lane="sub", family=FAMILY, group=GROUP, paid=False, state=sub_state,
                      windows={"5h": 80, "7d": 80} if sub_windows is None else sub_windows),
        _make_account("acct-bob1", lane="sub", family=FAMILY, group=GROUP, paid=True, state="enough",
                      windows={"balance": 25.0}),
    ]
    config, snapshot = _build_env(
        [rating], [bob_lane, sub_lane], accounts,
        groups={GROUP: [FAMILY]},
        paid_accounts={GROUP: ["acct-bob1"]},
        account_windows={
            "subscription": {"required": ["5h", "7d"], "optional": []},
            "paid": {"required": ["balance"], "optional": []},
        },
    )
    snapshot["capacity_fresh"] = True
    return config, snapshot


def _exhausted_env(**kwargs):
    return _env(sub_state="exhausted", sub_windows={"5h": 0, "7d": 0}, **kwargs)


def _unmapped_paid_rows():
    # Gateway balance rows the readings parser emits for providers no lane or register maps.
    return [
        {"lane": "gw-openai", "account": "acct-gw-u1", "family": FAMILY, "group": "unknown",
         "paid": True, "state": "unknown", "windows": {}},
        {"lane": "gw-openai", "account": "acct-gw-u2", "family": FAMILY, "group": "unknown",
         "paid": True, "state": "unknown", "windows": {"5h": None, "7d": None}},
    ]


class BobRouteLaunchModelTests(unittest.TestCase):
    def test_healthy_subscription_beats_bob_and_bob_launch_model_unused(self):
        config, snapshot = _env()
        result = route(_make_node(), config, snapshot, NOW)
        self.assertEqual((result["lane_id"], result["account"]), (SUB_LANE, "acct-sub1"), result)
        self.assertEqual(result["launch_model"], RATING_LAUNCH)
        self.assertNotIn(BOB_LAUNCH, repr({k: v for k, v in result.items() if k != "excluded"}))
        self.assertIn({"cand": BOB_CAND, "reason": "subscription_not_exhausted"}, result["excluded"])

    def test_healthy_subscription_without_rating_launch_model_carries_none(self):
        config, snapshot = _env(rating_launch=None)
        result = route(_make_node(), config, snapshot, NOW)
        self.assertEqual(result["lane_id"], SUB_LANE, result)
        self.assertNotIn("launch_model", result)

    def test_all_subscriptions_exhausted_routes_to_bob_with_lane_launch_model(self):
        config, snapshot = _exhausted_env()
        result = route(_make_node(), config, snapshot, NOW)
        self.assertEqual((result["lane_id"], result["account"]), (BOB_LANE, "acct-bob1"), result)
        self.assertEqual(result["launch_model"], BOB_LAUNCH)
        self.assertEqual(result["model"], MODEL)
        chosen = next(row for row in snapshot["accounts"] if row["account"] == result["account"])
        self.assertIs(chosen["paid"], True)
        parsed = parse_accounts(snapshot["accounts"], config["routing"], config["lanes"], now=NOW)
        self.assertIs({item.account: item for item in parsed}["acct-bob1"].paid, True)
        self.assertIn({"cand": SUB_CAND, "reason": "capacity_exhausted"}, result["excluded"])

    def test_unknown_subscription_keeps_bob_closed(self):
        config, snapshot = _env(sub_state="unknown")
        result = route(_make_node(), config, snapshot, NOW)
        self.assertEqual(result["reason"], "no_legal_candidate")
        self.assertIn({"cand": BOB_CAND, "reason": "subscription_not_exhausted"}, result["excluded"])

    def test_unusable_lane_launch_model_fails_closed_for_that_lane(self):
        for bad in ("bob-gw/openai/other-model", "model-m1-high", "auto/openai/model-m1", "bob-gw/openai/model-m1-fast"):
            with self.subTest(launch=bad):
                config, snapshot = _exhausted_env(bob_launch=bad)
                result = route(_make_node(), config, snapshot, NOW)
                self.assertIsNone(result.get("lane_id"), result)
                self.assertIn(result["reason"], ("no_legal_candidate", "launch_model_unqualified"))
                if result["reason"] == "no_legal_candidate":
                    self.assertIn({"cand": BOB_LANE + "/" + MODEL, "reason": "invalid_launch_model"}, result["excluded"])


class SubscriptionKeepsRatingLaunchModelTests(unittest.TestCase):
    """Round 2 finding 1: the lane launch model applies only when the chosen account is paid."""

    def _allowed(self, config, lane, account, launch_model):
        docs = {"routing.json": config["routing"], "lanes.json": config["lanes"]}
        consumed = {"lane": lane, "placement": "local", "agent": AGENT, "model": MODEL, "effort": "high",
                    "account": account, "family": FAMILY}
        if launch_model is not None:
            consumed["launch_model"] = launch_model
        with patch.object(dispatch, "_policy_doc", side_effect=lambda name: (copy.deepcopy(docs[name]), None)):
            return dispatch._load_allowed_models_by_agent(consumed, "implement", risk="normal")

    def test_subscription_account_on_shared_bob_lane_keeps_rating_launch_model(self):
        config, snapshot = _shared_account_lane_env()
        result = route(_make_node(), config, snapshot, NOW)
        self.assertEqual(result.get("account"), "acct-sub1", result)
        self.assertEqual(result["launch_model"], RATING_LAUNCH, result)
        self.assertNotIn(BOB_LAUNCH, repr({k: v for k, v in result.items() if k != "excluded"}))
        self.assertIsNone(self._allowed(config, result["lane_id"], "acct-sub1", RATING_LAUNCH)[1])
        self.assertEqual(self._allowed(config, result["lane_id"], "acct-sub1", BOB_LAUNCH),
                         (None, "route_launch_model_mismatch"))

    def test_subscription_account_on_bob_lane_without_rating_launch_model_carries_none(self):
        config, snapshot = _shared_account_lane_env()
        del config["routing"]["ratings"][0]["launch_model"]
        result = route(_make_node(), config, snapshot, NOW)
        self.assertEqual((result.get("lane_id"), result.get("account")), (BOB_LANE, "acct-sub1"), result)
        self.assertNotIn("launch_model", result)

    def test_paid_account_on_shared_bob_lane_gets_lane_launch_model(self):
        config, snapshot = _shared_account_lane_env(sub_state="exhausted", sub_windows={"5h": 0, "7d": 0})
        del next(lane for lane in config["lanes"]["lanes"] if lane["id"] == BOB_LANE)["account_ref"]
        result = route(_make_node(), config, snapshot, NOW)
        self.assertEqual((result.get("lane_id"), result.get("account")), (BOB_LANE, "acct-bob1"), result)
        self.assertEqual(result["launch_model"], BOB_LAUNCH)
        self.assertIsNone(self._allowed(config, BOB_LANE, "acct-bob1", BOB_LAUNCH)[1])
        self.assertEqual(self._allowed(config, BOB_LANE, "acct-bob1", RATING_LAUNCH),
                         (None, "route_launch_model_mismatch"))


class BobDispatchLaunchModelTests(unittest.TestCase):
    def _allowed(self, config, consumed):
        docs = {"routing.json": config["routing"], "lanes.json": config["lanes"]}
        with patch.object(dispatch, "_policy_doc", side_effect=lambda name: (copy.deepcopy(docs[name]), None)):
            return dispatch._load_allowed_models_by_agent(consumed, "implement", risk="normal")

    def _consumed(self, lane, launch_model):
        row = {"lane": lane, "placement": "local", "agent": AGENT, "model": MODEL, "effort": "high",
               "account": "acct-bob1", "family": FAMILY}
        if launch_model is not None:
            row["launch_model"] = launch_model
        return row

    def test_route_result_dispatches_on_bob_lane(self):
        config, snapshot = _exhausted_env()
        result = route(_make_node(), config, snapshot, NOW)
        allowed, err = self._allowed(config, self._consumed(result["lane_id"], result["launch_model"]))
        self.assertIsNone(err)
        self.assertIn(MODEL, allowed[AGENT])

    def test_bob_launch_model_accepted_only_for_bob_lane(self):
        config, _ = _exhausted_env()
        self.assertEqual(self._allowed(config, self._consumed(BOB_LANE, BOB_LAUNCH))[1], None)
        for lane in (SUB_LANE, "lane-unconfigured"):
            with self.subTest(lane=lane):
                self.assertEqual(self._allowed(config, self._consumed(lane, BOB_LAUNCH)),
                                 (None, "route_launch_model_mismatch"))

    def test_bob_lane_requires_its_own_launch_model(self):
        config, _ = _exhausted_env()
        for launch in (RATING_LAUNCH, None, "bob-gw/openai/model-m1"):
            with self.subTest(launch=launch):
                self.assertEqual(self._allowed(config, self._consumed(BOB_LANE, launch)),
                                 (None, "route_launch_model_mismatch"))

    def test_subscription_lane_keeps_rating_launch_model_check(self):
        config, _ = _env()
        self.assertEqual(self._allowed(config, self._consumed(SUB_LANE, RATING_LAUNCH))[1], None)
        self.assertEqual(self._allowed(config, self._consumed(SUB_LANE, None)), (None, "route_launch_model_mismatch"))

    def test_unusable_lane_launch_model_refused_at_dispatch(self):
        config, _ = _exhausted_env(bob_launch="bob-gw/openai/other-model")
        self.assertEqual(self._allowed(config, self._consumed(BOB_LANE, "bob-gw/openai/other-model")),
                         (None, "invalid_launch_model"))


class UnmappedPaidRowTests(unittest.TestCase):
    def test_unmapped_paid_rows_are_ignored_and_bob_fallback_still_routes(self):
        config, snapshot = _exhausted_env()
        snapshot["accounts"].extend(_unmapped_paid_rows())
        parsed = parse_accounts(snapshot["accounts"], config["routing"], config["lanes"], now=NOW)
        self.assertIsNotNone(parsed)
        self.assertEqual({item.account for item in parsed}, {"acct-sub1", "acct-bob1"})
        result = route(_make_node(), config, snapshot, NOW)
        self.assertEqual((result["lane_id"], result["account"], result["launch_model"]),
                         (BOB_LANE, "acct-bob1", BOB_LAUNCH), result)

    def test_unmapped_paid_rows_do_not_open_bob_while_subscription_healthy(self):
        config, snapshot = _env()
        snapshot["accounts"].extend(_unmapped_paid_rows())
        result = route(_make_node(), config, snapshot, NOW)
        self.assertEqual(result["lane_id"], SUB_LANE, result)
        self.assertIn({"cand": BOB_CAND, "reason": "subscription_not_exhausted"}, result["excluded"])

    def _assert_fails_closed(self, extra_row):
        config, snapshot = _exhausted_env()
        snapshot["accounts"].append(extra_row)
        self.assertIsNone(parse_accounts(snapshot["accounts"], config["routing"], config["lanes"], now=NOW))
        result = route(_make_node(), config, snapshot, NOW)
        self.assertNotEqual(result.get("lane_id"), BOB_LANE, result)
        self.assertNotEqual(result.get("launch_model"), BOB_LAUNCH)

    def test_malformed_subscription_row_fails_closed(self):
        rows = {
            "unknown_group": {"lane": "sub", "account": "acct-sub2", "family": FAMILY, "group": "unknown",
                              "paid": False, "state": "exhausted", "windows": {"5h": 0, "7d": 0}},
            "empty_windows": {"lane": "sub", "account": "acct-sub2", "family": FAMILY, "group": GROUP,
                              "paid": False, "state": "exhausted", "windows": {}},
            "unmapped_lane": {"lane": "gw-openai", "account": "acct-sub2", "family": FAMILY, "group": "unknown",
                              "paid": False, "state": "exhausted", "windows": {}},
        }
        for label, row in rows.items():
            with self.subTest(row=label):
                self._assert_fails_closed(row)

    def test_malformed_configured_paid_row_fails_closed(self):
        rows = {
            "configured_lane_unknown_group": {"lane": "bob", "account": "acct-bob2", "family": FAMILY,
                                              "group": "unknown", "paid": True, "state": "unknown", "windows": {}},
            "configured_lane_empty_windows": {"lane": "bob", "account": "acct-bob2", "family": FAMILY,
                                              "group": GROUP, "paid": True, "state": "unknown", "windows": {}},
            "configured_group_unknown_lane": {"lane": "gw-openai", "account": "acct-bob2", "family": FAMILY,
                                              "group": GROUP, "paid": True, "state": "unknown", "windows": {}},
        }
        for label, row in rows.items():
            with self.subTest(row=label):
                self._assert_fails_closed(row)

    def test_registered_paid_account_on_unmapped_lane_fails_closed(self):
        config, snapshot = _exhausted_env()
        config["routing"]["paid_accounts"][GROUP].append("acct-bob2")
        snapshot["accounts"].append({"lane": "gw-openai", "account": "acct-bob2", "family": FAMILY,
                                     "group": "unknown", "paid": True, "state": "unknown", "windows": {}})
        self.assertIsNone(parse_accounts(snapshot["accounts"], config["routing"], config["lanes"], now=NOW))
        result = route(_make_node(), config, snapshot, NOW)
        self.assertNotEqual(result.get("lane_id"), BOB_LANE, result)

    def test_unmapped_paid_row_sharing_subscription_account_fails_closed(self):
        config, snapshot = _exhausted_env()
        snapshot["accounts"].append({"lane": "gw-openai", "account": "acct-sub1", "family": FAMILY,
                                     "group": "unknown", "paid": True, "state": "unknown", "windows": {}})
        self.assertIsNone(parse_accounts(snapshot["accounts"], config["routing"], config["lanes"], now=NOW))
        result = route(_make_node(), config, snapshot, NOW)
        self.assertNotEqual(result.get("lane_id"), BOB_LANE, result)
        self.assertNotEqual(result.get("launch_model"), BOB_LAUNCH)

    def test_group_member_on_unmapped_lane_fails_closed(self):
        config, snapshot = _exhausted_env()
        config["routing"]["group_members"][GROUP] = ["acct-sub1", "acct-sub3"]
        snapshot["accounts"].append({"lane": "gw-openai", "account": "acct-sub3", "family": FAMILY,
                                     "group": "unknown", "paid": True, "state": "unknown", "windows": {}})
        self.assertIsNone(parse_accounts(snapshot["accounts"], config["routing"], config["lanes"], now=NOW))
        result = route(_make_node(), config, snapshot, NOW)
        self.assertNotEqual(result.get("lane_id"), BOB_LANE, result)

    def test_unmapped_paid_rows_sharing_an_account_fail_closed(self):
        config, snapshot = _exhausted_env()
        row = {"lane": "gw-openai", "account": "acct-gw-u1", "family": FAMILY, "group": "unknown",
               "paid": True, "state": "unknown", "windows": {}}
        snapshot["accounts"].extend([row, dict(row, lane="gw-other")])
        self.assertIsNone(parse_accounts(snapshot["accounts"], config["routing"], config["lanes"], now=NOW))
        self.assertNotEqual(route(_make_node(), config, snapshot, NOW).get("lane_id"), BOB_LANE)

    def _readings_map(self, providers):
        import json
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            # realpath: load_readings_map rejects symlinked parents (TMPDIR under /var on macOS).
            path = os.path.join(os.path.realpath(tmp), "readings-map.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"lanes": {}, "providers": providers}, handle)
            rmap = load_readings_map(path)
        self.assertTrue(rmap["valid"], rmap)
        return rmap

    def test_malformed_provider_mapped_paid_row_fails_closed(self):
        config, snapshot = _exhausted_env()
        config["readings_map"] = self._readings_map({"extra": {"lane": "gw-extra", "family": FAMILY, "paid": True}})
        snapshot["accounts"].append({"lane": "gw-extra", "account": "acct-u1", "family": FAMILY,
                                     "group": "unknown", "paid": True, "state": "unknown", "windows": {}})
        self.assertIsNone(parse_accounts(snapshot["accounts"], config["routing"], config["lanes"], now=NOW,
                                         readings_map=config["readings_map"]))
        result = route(_make_node(), config, snapshot, NOW)
        self.assertEqual(result.get("reason"), "no_legal_candidate", result)
        self.assertNotEqual(result.get("lane_id"), BOB_LANE)

    def test_unmapped_paid_rows_ignored_with_unrelated_readings_map(self):
        config, snapshot = _exhausted_env()
        config["readings_map"] = self._readings_map({"extra": {"lane": "gw-extra", "family": FAMILY, "paid": True}})
        snapshot["accounts"].extend(_unmapped_paid_rows())
        result = route(_make_node(), config, snapshot, NOW)
        self.assertEqual((result["lane_id"], result["launch_model"]), (BOB_LANE, BOB_LAUNCH), result)

    def test_untrusted_readings_map_never_ignores_rows(self):
        config, snapshot = _exhausted_env()
        snapshot["accounts"].extend(_unmapped_paid_rows())
        for rmap in ({"valid": False}, {"valid": True, "lanes": {}, "providers": {"x": {"family": FAMILY}}}):
            with self.subTest(rmap=rmap):
                self.assertIsNone(parse_accounts(snapshot["accounts"], config["routing"], config["lanes"],
                                                 now=NOW, readings_map=rmap))


class NarrowUnmappedPaidRowFilterTests(unittest.TestCase):
    """Round 2 finding 2: only a well-identified paid row that belongs to nothing configured is ignored."""

    BASE_ROW = {"lane": "gw-openai", "account": "acct-gw-u1", "family": FAMILY, "group": "unknown",
                "paid": True, "state": "unknown", "windows": {}}

    def _assert_fails_closed(self, row, mutate=None):
        config, snapshot = _exhausted_env()
        if mutate is not None:
            mutate(config)
        snapshot["accounts"].append(row)
        rmap = config.get("readings_map")
        self.assertIsNone(parse_accounts(snapshot["accounts"], config["routing"], config["lanes"], now=NOW,
                                         readings_map=rmap))
        result = route(_make_node(), config, snapshot, NOW)
        self.assertNotEqual(result.get("lane_id"), BOB_LANE, result)
        self.assertNotEqual(result.get("launch_model"), BOB_LAUNCH)

    def test_well_identified_unmapped_rows_are_ignored(self):
        for label, row in {"unknown_group": dict(self.BASE_ROW),
                           "other_group": dict(self.BASE_ROW, group="grp-gw"),
                           "with_windows": dict(self.BASE_ROW, windows={"balance": 3.0})}.items():
            with self.subTest(row=label):
                config, snapshot = _exhausted_env()
                snapshot["accounts"].append(row)
                parsed = parse_accounts(snapshot["accounts"], config["routing"], config["lanes"], now=NOW)
                self.assertEqual({item.account for item in parsed}, {"acct-sub1", "acct-bob1"})
                result = route(_make_node(), config, snapshot, NOW)
                self.assertEqual((result["lane_id"], result["launch_model"]), (BOB_LANE, BOB_LAUNCH), result)

    def test_poorly_identified_paid_rows_fail_closed(self):
        rows = {
            "lane_none": dict(self.BASE_ROW, lane=None),
            "lane_empty": dict(self.BASE_ROW, lane=""),
            "lane_padded": dict(self.BASE_ROW, lane=" gw-openai"),
            "account_padded": dict(self.BASE_ROW, account="acct-gw-u1 "),
            "account_none": dict(self.BASE_ROW, account=None),
            "group_padded": dict(self.BASE_ROW, group="unknown "),
            "group_none": dict(self.BASE_ROW, group=None),
            "group_empty": dict(self.BASE_ROW, group=""),
            "windows_list": dict(self.BASE_ROW, windows=[]),
            "windows_none": dict(self.BASE_ROW, windows=None),
            "windows_missing": {k: v for k, v in self.BASE_ROW.items() if k != "windows"},
        }
        for label, row in rows.items():
            with self.subTest(row=label):
                self._assert_fails_closed(row)

    def test_paid_row_bound_by_lane_account_ref_fails_closed(self):
        def bind(config):
            next(lane for lane in config["lanes"]["lanes"] if lane["id"] == BOB_LANE)["account_ref"] = "acct-gw-u1"
        self._assert_fails_closed(dict(self.BASE_ROW), bind)

    def test_paid_row_on_configured_lane_id_fails_closed(self):
        self._assert_fails_closed(dict(self.BASE_ROW, lane=BOB_LANE))

    def test_provider_mapped_paid_row_fails_closed(self):
        helper = UnmappedPaidRowTests()
        for label, providers in {
            "provider_lane": {"extra": {"lane": "gw-openai", "family": FAMILY, "paid": True}},
            "provider_name": {"gw-openai": {"lane": "gw-elsewhere", "family": FAMILY, "paid": True}},
        }.items():
            with self.subTest(mapping=label):
                rmap = helper._readings_map(providers)
                self._assert_fails_closed(dict(self.BASE_ROW),
                                          lambda config, rmap=rmap: config.__setitem__("readings_map", rmap))


if __name__ == "__main__":
    unittest.main()
