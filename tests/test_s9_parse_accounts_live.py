"""Sprint-9 s9-parse-accounts-live: parse_accounts accepts live-shaped capacity rows (synthetic data only).

Per-lane subscription windows come from the readings map; exhausted paid rows may carry empty windows.
Every other malformed row is left out; the readable rows stay.
"""

from __future__ import annotations

import copy
import unittest

from tests._helpers_route import build_env, make_account, make_lane, make_node, make_rating
from workro.route import parse_accounts, route

NOW = "2026-12-09T12:00:00Z"
ACCOUNT_WINDOWS = {
    "subscription": {"required": ["5h", "7d"], "optional": ["30d", "cursor_models"]},
    "paid": {"required": [], "optional": ["5h", "7d", "30d", "balance"]},
}
READINGS_MAP = {
    "lanes": {
        "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
        "grok": {"group": "xai", "required_windows": ["7d"]},
        "cursor": {"group": "cursor", "required_windows": ["cursor_models"]},
        "claude": {"group": "anthropic", "required_windows": ["7d"]},
        "bob": {"group": "openai"},
    },
    "providers": {},
    "valid": True,
}
GROUPS = {"openai": ["openai"], "xai": ["xai"], "cursor": ["cursor"], "anthropic": ["anthropic"]}


def _lanes():
    return [
        make_lane("codex-local", agent="codex", account_lane="codex", priority=0),
        make_lane("bob-local", agent="codex", account_lane="bob", priority=1),
        make_lane("grok-local", agent="grok", account_lane="grok", priority=2),
        make_lane("cursor-local", agent="cursor", account_lane="cursor", priority=3),
        make_lane("claude-local", agent="claude", account_lane="claude", priority=4),
    ]


def _sub(name, lane, family, windows, state="enough"):
    return make_account(name, lane=lane, family=family, group=family, paid=False, state=state, windows=windows)


def _paid(name, lane, family, windows, state="enough", **extra):
    row = make_account(name, lane=lane, family=family, group=family, paid=True, state=state, windows=windows)
    row.update(extra)
    return row


def _grok():
    return _sub("acct-g1", "grok", "xai", {"5h": None, "7d": 60})


def _cursor():
    return _sub("acct-u1", "cursor", "cursor", {"5h": None, "7d": None, "cursor_models": 50})


def _claude():
    return _sub("acct-a1", "claude", "anthropic", {"5h": None, "7d": 40})


def _codex(name="acct-c1", exhausted=False):
    if exhausted:
        return _sub(name, "codex", "openai", {"5h": 0, "7d": 10}, state="exhausted")
    return _sub(name, "codex", "openai", {"5h": 80, "7d": 70})


def _paused(name, lane, family):
    return _paid(name, lane, family, {}, state="exhausted", capacity_unavailable="paused")


def _env(accounts, *, account_windows=ACCOUNT_WINDOWS, readings_map=READINGS_MAP, paid_accounts=None):
    rating = make_rating("rate-codex", agent="codex", family="openai", group="openai")
    config, snapshot = build_env(
        [rating], _lanes(), accounts, groups=copy.deepcopy(GROUPS), account_windows=account_windows,
        paid_accounts=paid_accounts if paid_accounts is not None else {"openai": ["acct-b1", "acct-b2", "acct-p1"]},
        readings_map=copy.deepcopy(readings_map),
    )
    return config, snapshot


def _parse(accounts, **kwargs):
    use_map = kwargs.pop("use_map", True)
    config, _snapshot = _env(accounts, **kwargs)
    return parse_accounts(accounts, config["routing"], config["lanes"],
                          readings_map=config["readings_map"] if use_map else None)


def _names(parsed):
    return [item.account for item in parsed or ()]


def _by_account(parsed):
    return {item.account: item for item in parsed}


class LaneSubscriptionWindowTests(unittest.TestCase):
    def test_grok_seven_day_only_with_five_hour_none(self):
        parsed = _parse([_codex(), _grok()])
        self.assertIsNotNone(parsed)
        self.assertEqual(_by_account(parsed)["acct-g1"].windows, (("7d", 60),))

    def test_cursor_models_only_with_five_hour_and_seven_day_none(self):
        parsed = _parse([_codex(), _cursor()])
        self.assertIsNotNone(parsed)
        self.assertEqual(_by_account(parsed)["acct-u1"].windows, (("cursor_models", 50),))

    def test_claude_seven_day_only_with_five_hour_none(self):
        parsed = _parse([_codex(), _claude()])
        self.assertIsNotNone(parsed)
        self.assertEqual(_by_account(parsed)["acct-a1"].windows, (("7d", 40),))

    def test_grok_missing_required_seven_day_fails_closed(self):
        for windows in ({"5h": 50}, {"5h": 50, "7d": None}, {"7d": None}):
            with self.subTest(windows=windows):
                self.assertEqual(_names(_parse([_codex(), _sub("acct-g1", "grok", "xai", windows)])), ["acct-c1"])

    def test_non_none_optional_value_must_be_valid(self):
        for bad in ("x", -1, float("nan"), float("inf"), True):
            with self.subTest(value=bad):
                self.assertEqual(_names(_parse([_codex(), _sub("acct-g1", "grok", "xai", {"5h": bad, "7d": 60})])), ["acct-c1"])

    def test_unknown_window_key_fails_closed(self):
        for windows in ({"7d": 60, "9d": 10}, {"7d": 60, "9d": None}):
            with self.subTest(windows=windows):
                self.assertEqual(_names(_parse([_codex(), _sub("acct-g1", "grok", "xai", windows)])), ["acct-c1"])

    def test_empty_subscription_windows_fail_closed(self):
        self.assertEqual(_names(_parse([_codex(), _sub("acct-g1", "grok", "xai", {})])), ["acct-c1"])
        self.assertEqual(_names(_parse([_codex(), _sub("acct-g1", "grok", "xai", {}, state="exhausted")])), ["acct-c1"])

    def test_readings_map_absent_falls_back_to_global_spec(self):
        self.assertEqual(_names(_parse([_codex(), _grok()], use_map=False)), ["acct-c1"])
        self.assertEqual(_names(_parse([_codex(), _cursor()], use_map=False)), ["acct-c1"])
        parsed = _parse([_codex(), _sub("acct-g1", "grok", "xai", {"5h": 50, "7d": 60})], use_map=False)
        self.assertIsNotNone(parsed)

    def test_invalid_readings_map_or_missing_lane_falls_back_to_global_spec(self):
        invalid = dict(copy.deepcopy(READINGS_MAP), valid=False)
        self.assertEqual(_names(_parse([_codex(), _grok()], readings_map=invalid)), ["acct-c1"])
        no_grok = copy.deepcopy(READINGS_MAP)
        del no_grok["lanes"]["grok"]
        self.assertEqual(_names(_parse([_codex(), _grok()], readings_map=no_grok)), ["acct-c1"])

    def test_lane_tuple_outside_global_allowed_keys_falls_back(self):
        odd = copy.deepcopy(READINGS_MAP)
        odd["lanes"]["grok"]["required_windows"] = ["9d"]
        self.assertEqual(_names(_parse([_codex(), _sub("acct-g1", "grok", "xai", {"5h": None, "9d": 5})], readings_map=odd)), ["acct-c1"])

    def test_lane_tuple_with_standard_key_outside_global_spec_falls_back(self):
        odd = copy.deepcopy(READINGS_MAP)
        odd["lanes"]["codex"]["required_windows"] = ["balance"]
        rows = [_sub("acct-c1", "codex", "openai", {"balance": 0}, state="exhausted"),
                _paid("acct-b1", "bob", "openai", {"balance": 25})]
        self.assertIsNone(_parse(rows, readings_map=odd))
        config, snapshot = _env(rows, readings_map=odd)
        res = route(make_node(), config, snapshot, NOW)
        self.assertNotEqual((res.get("lane_id"), res.get("paid")), ("bob-local", True), res)

    def test_lane_tuple_alias_outside_global_keys_checked_before_normalization(self):
        odd = copy.deepcopy(READINGS_MAP)
        odd["lanes"]["codex"]["required_windows"] = ["weekly"]
        rows = [_sub("acct-c1", "codex", "openai", {"7d": 0}, state="exhausted"),
                _paid("acct-b1", "bob", "openai", {"balance": 25})]
        self.assertIsNone(_parse(rows, readings_map=odd))
        self.assertIsNone(_parse(rows, use_map=False))
        config, snapshot = _env(rows, readings_map=odd)
        res = route(make_node(), config, snapshot, NOW)
        self.assertNotEqual((res.get("lane_id"), res.get("paid")), ("bob-local", True), res)

    def test_lane_tuple_with_duplicate_keys_is_deduplicated(self):
        dup = copy.deepcopy(READINGS_MAP)
        dup["lanes"]["grok"]["required_windows"] = ["7d", "7d"]
        parsed = _parse([_codex(), _grok()], readings_map=dup)
        self.assertIsNotNone(parsed)
        self.assertEqual(_by_account(parsed)["acct-g1"].windows, (("7d", 60),))
        self.assertEqual(_names(_parse([_codex(), _sub("acct-g1", "grok", "xai", {"5h": 50, "7d": None})],
                                 readings_map=dup)), ["acct-c1"])

    def test_cursor_models_outside_global_spec_falls_back(self):
        narrow = copy.deepcopy(ACCOUNT_WINDOWS)
        narrow["subscription"]["optional"] = ["30d"]
        self.assertEqual(_names(_parse([_codex(), _cursor()], account_windows=narrow)), ["acct-c1"])

    def test_disallowed_none_window_fails_closed(self):
        for windows in ({"7d": 60, "balance": None}, {"7d": 60, "cursor_models": None, "balance": None}):
            with self.subTest(windows=windows):
                self.assertEqual(_names(_parse([_codex(), _sub("acct-g1", "grok", "xai", windows)])), ["acct-c1"])
        narrow = copy.deepcopy(ACCOUNT_WINDOWS)
        narrow["subscription"]["optional"] = ["30d"]
        self.assertEqual(_names(_parse([_codex(), _sub("acct-g1", "grok", "xai", {"7d": 60, "cursor_models": None})],
                                 account_windows=narrow)), ["acct-c1"])


class ExhaustedEmptyPaidTests(unittest.TestCase):
    def test_paused_exhausted_paid_row_with_empty_windows_is_accepted(self):
        parsed = _parse([_codex(), _paused("acct-p1", "bob", "openai")])
        self.assertIsNotNone(parsed)
        reading = _by_account(parsed)["acct-p1"]
        self.assertEqual((reading.paid, reading.state, reading.windows), (True, "exhausted", ()))

    def test_enough_or_unknown_paid_row_with_empty_windows_fails_closed(self):
        for state in ("enough", "unknown"):
            with self.subTest(state=state):
                self.assertEqual(_names(_parse([_codex(), _paid("acct-p1", "bob", "openai", {}, state=state)])), ["acct-c1"])

    def test_stale_reset_downgrading_empty_paid_row_fails_closed(self):
        for reset_at in ("2026-12-09T11:00:00Z", NOW, "bad-ts"):
            with self.subTest(reset_at=reset_at):
                rows = [_codex(), _paid("acct-p1", "bob", "openai", {}, state="exhausted", reset_at=reset_at)]
                config, _snapshot = _env(rows)
                self.assertEqual(_names(parse_accounts(rows, config["routing"], config["lanes"], now=NOW,
                                                 readings_map=config["readings_map"])), ["acct-c1"])
        rows = [_codex(), _paid("acct-p1", "bob", "openai", {}, state="exhausted", reset_at="2026-12-10T00:00:00Z")]
        config, _snapshot = _env(rows)
        parsed = parse_accounts(rows, config["routing"], config["lanes"], now=NOW, readings_map=config["readings_map"])
        self.assertIsNotNone(parsed)
        self.assertEqual(_by_account(parsed)["acct-p1"].state, "exhausted")

    def test_paid_row_with_required_windows_and_empty_windows_fails_closed(self):
        required = copy.deepcopy(ACCOUNT_WINDOWS)
        required["paid"] = {"required": ["balance"], "optional": []}
        self.assertEqual(_names(_parse([_codex(), _paused("acct-p1", "bob", "openai")], account_windows=required)), ["acct-c1"])

    def test_non_dict_windows_fail_closed(self):
        for windows in ([], None, "x"):
            with self.subTest(windows=windows):
                row = _paused("acct-p1", "bob", "openai")
                row["windows"] = windows
                self.assertEqual(_names(_parse([_codex(), row])), ["acct-c1"])


def _live_snapshot(*, openai_exhausted):
    return [
        _codex("acct-c1", exhausted=openai_exhausted),
        _codex("acct-c2", exhausted=openai_exhausted),
        _grok(),
        _cursor(),
        _claude(),
        _paid("acct-b1", "bob", "openai", {"balance": 25.0}),
        _paid("acct-b2", "bob", "openai", {"balance": 12.5}),
        _paused("acct-p1", "bob", "openai"),
        _paused("acct-p2", "claude", "anthropic"),
    ]


class LiveSnapshotRouteTests(unittest.TestCase):
    def _route(self, accounts):
        config, snapshot = _env(accounts)
        self.assertIsNotNone(parse_accounts(accounts, config["routing"], config["lanes"],
                                            readings_map=config["readings_map"]))
        return route(make_node(), config, snapshot, NOW)

    def test_exhausted_openai_subscriptions_route_to_bob_paid(self):
        res = self._route(_live_snapshot(openai_exhausted=True))
        self.assertEqual(res.get("lane_id"), "bob-local", res)
        self.assertIn(res.get("account"), ("acct-b1", "acct-b2"))
        self.assertIs(res.get("paid"), True)

    def test_healthy_subscriptions_route_to_codex_subscription(self):
        res = self._route(_live_snapshot(openai_exhausted=False))
        self.assertEqual(res.get("lane_id"), "codex-local", res)
        self.assertIn(res.get("account"), ("acct-c1", "acct-c2"))
        self.assertIs(res.get("paid"), False)


if __name__ == "__main__":
    unittest.main()
