"""S9 lane launch model: a paid account on a lane that declares its own launch_model launches with it.

Synthetic fixtures only. Subscription accounts keep the rating launch_model; dispatch accepts the
lane launch_model only when that lane still declares the same valid, qualified value.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import tempfile
import unittest

from tests.test_route import _SPREAD_NOW, _spread_account, _spread_env, _spread_lane
from workro import dispatch, route

RATING_LAUNCH = "group/sub-a"
LANE_LAUNCH = "acme-gw/codex/gpt-5.4-high"


def _lane(lane_id="shared-lane", launch=LANE_LAUNCH):
    lane = _spread_lane(lane_id, "codex", "local", 0)
    if launch is not None:
        lane["launch_model"] = launch
    return lane


def _env(*, sub_state="exhausted", lanes=None, extra_rating=False):
    sub = _spread_account("codex", 40, "acct-sub")
    sub["state"] = sub_state
    paid = _spread_account("codex", 40, "acct-paid")
    paid["paid"] = True
    paid["windows"] = {"5h": 40}
    node, config, snapshot = _spread_env(lanes or [_lane()], [sub, paid])
    routing = config["routing"]
    routing["ratings"][0]["launch_model"] = RATING_LAUNCH
    routing["group_members"]["openai"] = ["acct-sub"]
    routing["paid_accounts"] = {"openai": ["acct-paid"]}
    if extra_rating:
        routing["groups"]["other"] = ["openai"]
        routing["group_members"]["other"] = ["acct-other"]
        routing["ratings"].append(dict(routing["ratings"][0], id="impl-codex-other", group="other",
                                       launch_model="group/other-b"))
    return node, config, snapshot


def _consumed(result):
    keys = ("placement", "agent", "model", "effort", "account", "family", "launch_model")
    consumed = {key: result[key] for key in keys if key in result}
    consumed["lane"] = result["lane_id"]
    return consumed


class LaneLaunchModelTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.config_dir = Path(os.path.realpath(self._tmp.name)) / "config"
        self.config_dir.mkdir()
        self._old = os.environ.get("WORKRO_CONFIG_DIR")
        os.environ["WORKRO_CONFIG_DIR"] = str(self.config_dir)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("WORKRO_CONFIG_DIR", None)
        else:
            os.environ["WORKRO_CONFIG_DIR"] = self._old
        self._tmp.cleanup()

    def _write(self, config, *, lanes=None, routing=None):
        (self.config_dir / "routing.json").write_text(json.dumps(routing or config["routing"]), encoding="utf-8")
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes or config["lanes"]), encoding="utf-8")

    def _dispatch(self, consumed, node):
        return dispatch._load_allowed_models_by_agent(consumed, node["type"], risk=node["risk"])

    def _paid_route(self, **kwargs):
        node, config, snapshot = _env(**kwargs)
        result = route.route(node, config, snapshot, _SPREAD_NOW)
        self.assertEqual((result.get("account"), result.get("lane_id")), ("acct-paid", "shared-lane"), result)
        return node, config, result

    def test_paid_account_on_lane_gets_lane_launch_model(self):
        _, _, result = self._paid_route()
        self.assertEqual(result["launch_model"], LANE_LAUNCH)
        self.assertEqual(result["model"], "gpt-5.4")

    def test_subscription_account_on_shared_lane_keeps_rating_launch_model(self):
        node, config, snapshot = _env(sub_state="enough")
        result = route.route(node, config, snapshot, _SPREAD_NOW)
        self.assertEqual((result.get("account"), result.get("lane_id")), ("acct-sub", "shared-lane"), result)
        self.assertEqual(result["launch_model"], RATING_LAUNCH)
        self._write(config)
        self.assertIsNone(self._dispatch(_consumed(result), node)[1])
        rating, lane = config["routing"]["ratings"][0], config["lanes"]["lanes"][0]
        for paid, expected in ((False, RATING_LAUNCH), (True, LANE_LAUNCH)):
            item = route._build_item((rating, lane, {"account": "acct", "paid": paid}, None, "gpt-5.4", "high"),
                                     frozenset())
            self.assertEqual(item["launch_model"], expected)

    def test_paid_lane_launch_ignored_when_invalid_or_unqualified(self):
        rating = {"id": "impl-codex", "source": "owner line", "agent": "codex", "family": "openai",
                  "launch_model": RATING_LAUNCH}
        account = {"account": "acct-paid", "paid": True}
        for launch, disabled in ((None, frozenset()), ("gpt-5.4-high", frozenset()), ("auto/gpt-5.4", frozenset()),
                                 ("acme-gw/codex/gpt-9", frozenset()), (LANE_LAUNCH, frozenset({"gpt-5.4-high"})),
                                 (LANE_LAUNCH, None)):
            with self.subTest(launch=launch, disabled=disabled):
                item = route._build_item((rating, _lane(launch=launch), account, None, "gpt-5.4", "high"), disabled)
                self.assertEqual(item["launch_model"], RATING_LAUNCH)

    def test_route_then_dispatch_round_trip_accepted(self):
        node, config, result = self._paid_route()
        self._write(config)
        allowed, err = self._dispatch(_consumed(result), node)
        self.assertIsNone(err)
        self.assertIn("gpt-5.4", allowed["codex"])

    def test_unrelated_group_rating_does_not_cause_mismatch(self):
        node, config, result = self._paid_route(extra_rating=True)
        self.assertEqual(result["launch_model"], LANE_LAUNCH)
        self._write(config)
        allowed, err = self._dispatch(_consumed(result), node)
        self.assertIsNone(err)
        self.assertIsNotNone(allowed)

    def test_dispatch_rejects_missing_unqualified_or_different_lane_launch_model(self):
        node, config, result = self._paid_route()
        consumed = _consumed(result)
        cases = {
            "missing": (None, None),
            "unqualified": ("gpt-5.4-high", None),
            "different": ("acme-gw/codex/gpt-5.4-xhigh", None),
            "banned": (LANE_LAUNCH, [{"model": "gpt-5.4-high", "source": "test"}]),
        }
        for name, (launch, disabled_models) in cases.items():
            with self.subTest(case=name):
                lanes = copy.deepcopy(config["lanes"])
                lanes["lanes"][0].pop("launch_model")
                if launch is not None:
                    lanes["lanes"][0]["launch_model"] = launch
                routing = copy.deepcopy(config["routing"])
                if disabled_models is not None:
                    routing["disabled_models"] = disabled_models
                self._write(config, lanes=lanes, routing=routing)
                self.assertEqual(self._dispatch(consumed, node), (None, "route_launch_model_mismatch"))

    def test_dispatch_rejects_lane_launch_model_for_different_lane(self):
        node, config, result = self._paid_route()
        lanes = copy.deepcopy(config["lanes"])
        lanes["lanes"].append(_lane("other-lane", launch=None))
        self._write(config, lanes=lanes)
        for lane_id in ("other-lane", "absent-lane"):
            with self.subTest(lane=lane_id):
                consumed = dict(_consumed(result), lane=lane_id)
                self.assertEqual(self._dispatch(consumed, node), (None, "route_launch_model_mismatch"))

    def test_dispatch_rejects_lane_launch_model_for_subscription_account(self):
        node, config, result = self._paid_route()
        self._write(config)
        consumed = dict(_consumed(result), account="acct-sub")
        self.assertEqual(self._dispatch(consumed, node), (None, "route_launch_model_mismatch"))

    def test_unrelated_paid_registration_does_not_authorize_subscription_item(self):
        node, config, snapshot = _env(sub_state="enough")
        routing = config["routing"]
        routing["groups"]["other"] = ["openai"]
        routing["group_members"]["other"] = ["acct-other"]
        routing["paid_accounts"]["other"] = ["acct-sub"]
        result = route.route(node, config, snapshot, _SPREAD_NOW)
        self.assertEqual((result.get("account"), result.get("launch_model")), ("acct-sub", RATING_LAUNCH), result)
        self._write(config)
        consumed = dict(_consumed(result), launch_model=LANE_LAUNCH)
        self.assertEqual(self._dispatch(consumed, node), (None, "route_launch_model_mismatch"))
        self.assertIsNone(self._dispatch(_consumed(result), node)[1])

    def test_paid_registration_in_other_rating_group_does_not_authorize_subscription_item(self):
        node, config, snapshot = _env(sub_state="enough", extra_rating=True)
        routing = config["routing"]
        routing["paid_accounts"]["other"] = ["acct-sub"]
        routing["ratings"][-1]["launch_model"] = RATING_LAUNCH
        result = route.route(node, config, snapshot, _SPREAD_NOW)
        self.assertEqual((result.get("account"), result.get("launch_model")), ("acct-sub", RATING_LAUNCH), result)
        self._write(config)
        consumed = dict(_consumed(result), launch_model=LANE_LAUNCH)
        self.assertEqual(self._dispatch(consumed, node), (None, "route_launch_model_mismatch"))
        self.assertIsNone(self._dispatch(_consumed(result), node)[1])


if __name__ == "__main__":
    unittest.main()
