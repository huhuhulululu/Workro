"""S9 route emit paid: route results carry the chosen rating group and whether the chosen account is paid.

Synthetic fixtures only: neutral lane, account, group and model names; no real readings.
"""

from __future__ import annotations

import os
import tempfile
import unittest

from tests._helpers_route import (
    build_env,
    make_account,
    make_lane,
    make_node,
    make_rating,
)
from workro.ledger import Ledger, LedgerError, validate_event
from workro.route import route
from workro.types import VALID_FAMILIES

NOW = "2026-12-09T12:00:00Z"
FAM = sorted(VALID_FAMILIES)[0]
RATING_LAUNCH = "gw-sub/prov-a/model-m1"
LANE_LAUNCH = "gw-paid/prov-a/model-m1-high"
ACCOUNT_WINDOWS = {
    "subscription": {"required": ["5h", "7d"], "optional": []},
    "paid": {"required": ["balance"], "optional": []},
}


def _rating():
    rating = make_rating("rate-a", agent="agent-a", family=FAM, group="grp-a")
    rating["launch_model"] = RATING_LAUNCH
    return rating


def _lane(lane_id, *, priority, launch_model=None):
    lane = make_lane(lane_id, agent="agent-a", account_lane=lane_id, priority=priority)
    if launch_model is not None:
        lane["launch_model"] = launch_model
    return lane


def _sub(state="enough", *, lane="lane-sub"):
    windows = {"5h": 80, "7d": 80} if state == "enough" else {"5h": 0, "7d": 0}
    return make_account("acct-sub1", lane=lane, family=FAM, group="grp-a", paid=False,
                        state=state, windows=windows)


def _paid(*, lane="lane-paid"):
    return make_account("acct-paid1", lane=lane, family=FAM, group="grp-a", paid=True,
                        state="enough", windows={"balance": 25})


def _route(lanes, accounts, disabled_models=None):
    config, snapshot = build_env([_rating()], lanes, accounts, paid_accounts={"grp-a": ["acct-paid1"]},
                                 account_windows=ACCOUNT_WINDOWS)
    if disabled_models is not None:
        config["routing"]["disabled_models"] = disabled_models
    return route(make_node(), config, snapshot, NOW)


class RouteEmitPaidTests(unittest.TestCase):
    def test_subscription_result_is_unpaid_with_rating_group_and_launch(self):
        res = _route([_lane("lane-sub", priority=0), _lane("lane-paid", priority=1, launch_model=LANE_LAUNCH)],
                     [_sub(), _paid()])
        self.assertEqual((res.get("lane_id"), res.get("account")), ("lane-sub", "acct-sub1"), res)
        self.assertIs(res["paid"], False)
        self.assertEqual(res["group"], "grp-a")
        self.assertEqual(res["launch_model"], RATING_LAUNCH)

    def test_subscription_on_lane_shared_with_paid_keeps_rating_launch(self):
        shared = _lane("lane-shared", priority=0, launch_model=LANE_LAUNCH)
        res = _route([shared], [_sub(lane="lane-shared"), _paid(lane="lane-shared")])
        self.assertEqual((res.get("lane_id"), res.get("account")), ("lane-shared", "acct-sub1"), res)
        self.assertIs(res["paid"], False)
        self.assertEqual(res["launch_model"], RATING_LAUNCH)

    def test_paid_result_is_paid_with_lane_launch(self):
        res = _route([_lane("lane-sub", priority=0), _lane("lane-paid", priority=1, launch_model=LANE_LAUNCH)],
                     [_sub("exhausted"), _paid()])
        self.assertEqual((res.get("lane_id"), res.get("account")), ("lane-paid", "acct-paid1"), res)
        self.assertIs(res["paid"], True)
        self.assertEqual(res["group"], "grp-a")
        self.assertEqual(res["launch_model"], LANE_LAUNCH)

    def test_paid_on_shared_lane_uses_lane_launch(self):
        shared = _lane("lane-shared", priority=0, launch_model=LANE_LAUNCH)
        res = _route([shared], [_sub("exhausted", lane="lane-shared"), _paid(lane="lane-shared")])
        self.assertEqual(res.get("account"), "acct-paid1", res)
        self.assertIs(res["paid"], True)
        self.assertEqual(res["launch_model"], LANE_LAUNCH)

    def test_paid_lane_without_launch_model_keeps_rating_launch(self):
        res = _route([_lane("lane-sub", priority=0), _lane("lane-paid", priority=1)], [_sub("exhausted"), _paid()])
        self.assertEqual(res.get("account"), "acct-paid1", res)
        self.assertIs(res["paid"], True)
        self.assertEqual(res["launch_model"], RATING_LAUNCH)

    def test_paid_lane_launch_failing_validation_keeps_rating_launch(self):
        for bad in ("model-m1", "auto", "gw-paid/prov-a/other-model", "gw-paid//model-m1"):
            with self.subTest(lane_launch=bad):
                res = _route([_lane("lane-sub", priority=0), _lane("lane-paid", priority=1, launch_model=bad)],
                             [_sub("exhausted"), _paid()])
                self.assertEqual(res.get("account"), "acct-paid1", res)
                self.assertEqual(res["launch_model"], RATING_LAUNCH)

    def test_paid_lane_launch_banned_by_disabled_models_keeps_rating_launch(self):
        res = _route([_lane("lane-sub", priority=0), _lane("lane-paid", priority=1, launch_model=LANE_LAUNCH)],
                     [_sub("exhausted"), _paid()], disabled_models=[{"model": "model-m1-high", "source": "synthetic"}])
        self.assertEqual(res.get("account"), "acct-paid1", res)
        self.assertEqual(res["launch_model"], RATING_LAUNCH)


def _route_event(**extra):
    return {"type": "route", "node": "node-s1", "placement": "local", "agent": "agent-a",
            "model": "model-m1", "account": "acct-sub1", "reason": "routed", **extra}


class LedgerRouteGroupPaidTests(unittest.TestCase):
    def test_route_event_without_new_fields_stays_valid(self):
        validate_event(_route_event())

    def test_route_event_with_group_and_paid_is_valid(self):
        for paid in (True, False):
            with self.subTest(paid=paid):
                validate_event(_route_event(group="grp-a", paid=paid))
        validate_event(_route_event(group="grp-a"))
        validate_event(_route_event(paid=True))

    def test_wrong_types_rejected(self):
        for bad in ({"group": ""}, {"group": " grp-a"}, {"group": "grp-a "}, {"group": 1}, {"group": None},
                    {"group": ["grp-a"]}, {"paid": 1}, {"paid": 0}, {"paid": "true"}, {"paid": None}):
            with self.subTest(fields=bad):
                with self.assertRaises(LedgerError):
                    validate_event(_route_event(**bad))

    def test_fields_rejected_on_other_event_types(self):
        for etype in ("claim", "submit", "receipt", "release"):
            for fields in ({"group": "grp-a"}, {"paid": True}, {"paid": False}):
                with self.subTest(type=etype, fields=fields):
                    with self.assertRaises(LedgerError):
                        validate_event({"type": etype, "node": "node-s1", **fields})

    def test_ledger_append_round_trips_route_fields(self):
        with tempfile.TemporaryDirectory() as raw:
            state_dir = os.path.realpath(raw)
            ledger = Ledger(state_dir)
            ledger.append(_route_event(group="grp-a", paid=True))
            ledger.append(_route_event())
            with self.assertRaises(LedgerError):
                ledger.append({"type": "claim", "node": "node-s1", "paid": True})
            events = ledger.read_events()
        self.assertEqual([(ev.get("group"), ev.get("paid")) for ev in events], [("grp-a", True), (None, None)])


if __name__ == "__main__":
    unittest.main()
