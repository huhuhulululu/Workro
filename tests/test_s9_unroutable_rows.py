"""Sprint-9 s9-unroutable-rows: unknown or negative-balance capacity rows no longer void the account list.

Synthetic data only: neutral account handles, synthetic gateway rows and readings; no real readings or hosts.

Invariants:
1. A paid gateway row with a fresh finite negative balance is emitted as exhausted with empty windows; an
   untimed or stale negative row keeps the unknown handling.
2. A schema-valid row with state unknown and windows exactly {} is kept as an unroutable reading, with or
   without a capacity_unavailable marker (paid rows: on a lane the readings map declares paid, or a built-in
   paid lane the map does not set unpaid); malformed rows and ghost groups still void the whole list, and the
   paid gate still rejects any reading whose group is not a routing group.
3. An unknown subscription never counts as exhausted for the paid gate.
4. Earlier bob fixtures (issue 274) still hold.
5. A live-shaped end-to-end snapshot (bob, openai and anthropic paid lanes kept distinct) routes subscription
   first, paid only when every subscription is exhausted.
"""

from __future__ import annotations

import copy
import unittest
from datetime import datetime, timezone

from tests._helpers_route import build_env, make_account, make_lane, make_node, make_rating
from tests.test_s9_bob_dispatch_wire import LANE_LAUNCH, PAID_ACCOUNT, BobDispatchWireTests
from workro import readings
from workro.route import (
    AccountReading,
    may_choose_paid,
    parse_accounts,
    parse_paid_register,
    parse_windows_spec,
    route,
)

NOW = "2026-12-09T12:00:00Z"
NOW_DT = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
READ_AT = "2026-12-09T11:59:00Z"
ACCOUNT_WINDOWS = {
    "subscription": {"required": ["5h", "7d"], "optional": ["30d", "cursor_models"]},
    "paid": {"required": [], "optional": ["5h", "7d", "30d", "balance"]},
}
READINGS_MAP = {
    "lanes": {
        "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
        "cursor": {"group": "cursor", "required_windows": ["cursor_models"]},
        "claude": {"group": "anthropic", "required_windows": ["7d"]},
        "bob": {"group": "openai", "paid": True, "required_windows": ["balance"]},
    },
    "providers": {
        "openai": {"lane": "bob", "family": "openai", "group": "openai", "paid": True,
                   "required_windows": ["balance"]},
    },
    "valid": True,
}
GROUPS = {"openai": ["openai"], "cursor": ["cursor"], "anthropic": ["anthropic"]}
PAID_REGISTER = {"openai": ["acct-b1", "acct-b2", "acct-n1", "acct-n2"]}


def _lanes(extra=()):
    return [
        make_lane("codex-local", agent="codex", account_lane="codex", priority=0),
        make_lane("bob-local", agent="codex", account_lane="bob", priority=1),
        make_lane("cursor-local", agent="cursor", account_lane="cursor", priority=2),
        make_lane("claude-local", agent="claude", account_lane="claude", priority=3),
    ] + [make_lane(f"{name}-local", agent="codex", account_lane=name, priority=4 + index)
         for index, name in enumerate(extra)]


def _sub(name, lane="codex", family="openai", windows=None, state="enough", **extra):
    if windows is None:
        windows = {"5h": 80, "7d": 70} if state == "enough" else {"5h": 0, "7d": 10}
    row = make_account(name, lane=lane, family=family, group=family, paid=False, state=state, windows=windows)
    row.update(extra)
    return row


def _paid(name, lane="bob", family="openai", windows=None, state="enough", **extra):
    row = make_account(name, lane=lane, family=family, group=family, paid=True, state=state,
                       windows={"balance": 25.0} if windows is None else windows)
    row.update(extra)
    return row


def _unknown_sub(name, lane="codex", family="openai"):
    return _sub(name, lane=lane, family=family, windows={}, state="unknown", capacity_unavailable="unknown")


def _unknown_paid(name, lane="bob", family="openai"):
    return _paid(name, lane=lane, family=family, windows={}, state="unknown", capacity_unavailable="unknown")


def _negative_paid(name, lane="bob", family="openai"):
    return _paid(name, lane=lane, family=family, windows={}, state="exhausted", capacity_unavailable="paused")


def _env(accounts, *, groups=GROUPS, paid_accounts=PAID_REGISTER, group_members=None, readings_map=READINGS_MAP,
         extra_lanes=()):
    rating = make_rating("rate-codex", agent="codex", family="openai", group="openai")
    return build_env([rating], _lanes(extra_lanes), accounts, groups=copy.deepcopy(groups),
                     group_members=copy.deepcopy(group_members), account_windows=ACCOUNT_WINDOWS,
                     paid_accounts=copy.deepcopy(paid_accounts), readings_map=copy.deepcopy(readings_map))


def _parse(accounts, **kwargs):
    config, _snapshot = _env(accounts, **kwargs)
    return parse_accounts(accounts, config["routing"], config["lanes"], now=NOW, readings_map=config["readings_map"])


def _route(accounts, **kwargs):
    config, snapshot = _env(accounts, **kwargs)
    return route(make_node(), config, snapshot, NOW)


def _by_account(parsed):
    return {item.account: item for item in parsed}


def _is_paid_pick(res):
    return res.get("paid") is True or res.get("lane_id") == "bob-local"


# --- 1. readings: negative paid balance -------------------------------------------------------------


def _balance_row(account, balance, **extra):
    row = {"source": "measured", "channel": "openai", "account": account, "kind": "balance",
           "balance": balance, "read_at": READ_AT}
    row.update(extra)
    return row


def _window_rows(channel, account, windows):
    return [{"source": "measured", "channel": channel, "account": account, "window": key,
             "remaining": value, "read_at": READ_AT} for key, value in windows.items()]


def _gateway(rows, readings_map=READINGS_MAP):
    snap = {"quota": rows, "sources": {"quota": {"status": "ok"}}}
    accounts, _generated, fresh = readings._accounts_from_gateway_snapshot(
        snap, copy.deepcopy(readings_map), NOW_DT, 600)
    return {row["account"]: row for row in accounts}, fresh


class NegativePaidBalanceReadingTests(unittest.TestCase):
    def test_finite_negative_balance_is_exhausted_with_empty_windows(self):
        for balance in (-0.01, -3.5, -1, -1e300):
            with self.subTest(balance=balance):
                rows, fresh = _gateway([_balance_row("acct-n1", balance)])
                self.assertTrue(fresh)
                row = rows["acct-n1"]
                self.assertEqual((row["paid"], row["state"], row["windows"]), (True, "exhausted", {}))
                self.assertEqual(row["capacity_unavailable"], "low_headroom")

    def test_paused_negative_balance_row_is_exhausted_paused(self):
        rows, _fresh = _gateway([_balance_row("acct-n1", -12.25, held=True, held_why="until")])
        row = rows["acct-n1"]
        self.assertEqual((row["state"], row["windows"], row["capacity_unavailable"]), ("exhausted", {}, "paused"))

    def test_negative_balance_wins_over_a_positive_reading_for_the_same_account(self):
        rows, _fresh = _gateway([_balance_row("acct-n1", 5.0), _balance_row("acct-n1", -1.0)])
        self.assertEqual((rows["acct-n1"]["state"], rows["acct-n1"]["windows"]), ("exhausted", {}))

    def test_non_finite_or_non_numeric_balance_keeps_unknown_handling(self):
        for balance in (float("nan"), float("-inf"), float("inf"), "-3", None, True, False, [-1], {"v": -1}):
            with self.subTest(balance=balance):
                rows, _fresh = _gateway([_balance_row("acct-n1", balance)])
                row = rows["acct-n1"]
                self.assertEqual((row["state"], row["windows"]), ("unknown", {}))
                self.assertEqual(row["capacity_unavailable"], "unknown")

    def test_positive_and_zero_balance_unchanged(self):
        rows, _fresh = _gateway([_balance_row("acct-b1", 25), _balance_row("acct-b2", 0)])
        self.assertEqual((rows["acct-b1"]["state"], rows["acct-b1"]["windows"]), ("enough", {"balance": 25.0}))
        self.assertEqual((rows["acct-b2"]["state"], rows["acct-b2"]["windows"]), ("exhausted", {"balance": 0.0}))

    def test_negative_balance_on_subscription_channel_is_not_a_paid_fact(self):
        rmap = copy.deepcopy(READINGS_MAP)
        rmap["providers"]["openai"] = {"lane": "codex", "family": "openai", "group": "openai", "paid": False,
                                       "required_windows": ["5h", "7d"]}
        rows, _fresh = _gateway([_balance_row("acct-c1", -4.0)], readings_map=rmap)
        self.assertEqual(rows["acct-c1"]["state"], "unknown")

    def test_negative_paid_row_parses_and_is_never_routable(self):
        rows, _fresh = _gateway([_balance_row("acct-n1", -2.0)])
        accounts = [_sub("acct-c1", state="exhausted"), rows["acct-n1"]]
        parsed = _parse(accounts)
        self.assertIsNotNone(parsed)
        self.assertEqual(_by_account(parsed)["acct-n1"].state, "exhausted")
        res = _route(accounts)
        self.assertIsNone(res.get("lane_id"), res)
        self.assertNotEqual(res.get("account"), "acct-n1")


# --- 2. route: unknown rows with empty windows are kept, malformed rows still void ------------------


class UnknownEmptyRowParseTests(unittest.TestCase):
    def test_unknown_subscription_with_empty_windows_is_kept(self):
        parsed = _parse([_sub("acct-c1"), _unknown_sub("acct-c2")])
        self.assertIsNotNone(parsed)
        reading = _by_account(parsed)["acct-c2"]
        self.assertEqual((reading.paid, reading.state, reading.windows), (False, "unknown", ()))

    def test_unknown_paid_with_empty_windows_is_kept(self):
        parsed = _parse([_sub("acct-c1"), _unknown_paid("acct-b1")])
        self.assertIsNotNone(parsed)
        reading = _by_account(parsed)["acct-b1"]
        self.assertEqual((reading.paid, reading.state, reading.windows), (True, "unknown", ()))

    def test_unknown_rows_in_other_lanes_are_kept(self):
        parsed = _parse([_sub("acct-c1"), _unknown_sub("acct-u1", lane="cursor", family="cursor"),
                         _unknown_sub("acct-a1", lane="claude", family="anthropic")])
        self.assertIsNotNone(parsed)
        self.assertEqual(len(parsed), 3)

    def test_route_never_selects_unknown_row(self):
        res = _route([_unknown_sub("acct-c2"), _sub("acct-c1")])
        self.assertEqual((res.get("lane_id"), res.get("account"), res.get("paid")), ("codex-local", "acct-c1", False))
        res = _route([_unknown_sub("acct-c2")])
        self.assertIsNone(res.get("lane_id"), res)
        reasons = {row.get("reason") for row in res.get("excluded") or ()}
        self.assertIn("capacity_unknown", reasons, res)

    def test_unmarked_unknown_empty_rows_are_kept(self):
        # capacity_unavailable is optional in the ACCOUNT schema; the keep rule does not depend on it.
        for paid in (False, True):
            with self.subTest(paid=paid):
                row = (_sub if not paid else _paid)("acct-x1", windows={}, state="unknown")
                self.assertNotIn("capacity_unavailable", row)
                parsed = _parse([_sub("acct-c1"), row])
                self.assertIsNotNone(parsed)
                reading = _by_account(parsed)["acct-x1"]
                self.assertEqual((reading.paid, reading.state, reading.windows), (paid, "unknown", ()))

    def test_paid_unknown_row_kept_when_lane_declared_only_by_provider(self):
        rmap = copy.deepcopy(READINGS_MAP)
        rmap["lanes"]["bob"] = {"group": "openai"}
        self.assertIsNotNone(_parse([_sub("acct-c1"), _paid("acct-x1", windows={}, state="unknown")],
                                    readings_map=rmap))

    def test_paid_unknown_row_on_undeclared_paid_lane_still_voids(self):
        # A paid row with no windows on a lane the readings map never names as a paid source is malformed.
        rmap = copy.deepcopy(READINGS_MAP)
        rmap["lanes"]["bob"] = {"group": "openai"}
        rmap["providers"] = {}
        for marker in (None, "unknown"):
            with self.subTest(marker=marker):
                row = _paid("acct-x1", windows={}, state="unknown")
                if marker is not None:
                    row["capacity_unavailable"] = marker
                self.assertIsNone(_parse([_sub("acct-c1"), row], readings_map=rmap))
        rmap["providers"] = {"openai": dict(READINGS_MAP["providers"]["openai"], paid=False, lane="codex")}
        self.assertIsNone(_parse([_sub("acct-c1"), _paid("acct-x1", windows={}, state="unknown")], readings_map=rmap))

    def test_paid_unknown_row_without_readings_map_still_voids(self):
        config, _snapshot = _env([_sub("acct-c1")])
        rows = [_sub("acct-c1"), _paid("acct-x1", windows={}, state="unknown")]
        self.assertIsNone(parse_accounts(rows, config["routing"], config["lanes"], now=NOW, readings_map=None))

    def test_enough_with_empty_windows_still_voids(self):
        for row in (_sub("acct-x1", windows={}, state="enough", capacity_unavailable="unknown"),
                    _paid("acct-x1", windows={}, state="enough", capacity_unavailable="unknown"),
                    _sub("acct-x1", windows={}, state="exhausted", capacity_unavailable="low_headroom")):
            with self.subTest(row=row):
                self.assertIsNone(_parse([_sub("acct-c1"), row]))

    def test_malformed_rows_still_void_the_whole_list(self):
        def mutate(**changes):
            row = _unknown_sub("acct-x1")
            for key, value in changes.items():
                if value is _DROP:
                    row.pop(key, None)
                else:
                    row[key] = value
            return row

        bad_rows = {
            "non_dict_windows_list": mutate(windows=[]),
            "non_dict_windows_none": mutate(windows=None),
            "non_dict_windows_str": mutate(windows="x"),
            "missing_windows": mutate(windows=_DROP),
            "unknown_window_key": mutate(windows={"9d": 5}),
            "invalid_window_value": mutate(windows={"5h": -1, "7d": 5}),
            "nan_window_value": mutate(windows={"5h": float("nan"), "7d": 5}),
            "unknown_lane": mutate(lane="ghost"),
            "unknown_group": mutate(group="ghost"),
            "family_not_in_group": mutate(family="anthropic"),
            "bad_state": mutate(state="maybe"),
            "bad_paid": mutate(paid="no"),
            "extra_key": mutate(extra=1),
            "bad_capacity_marker": mutate(capacity_unavailable="gone"),
            "empty_account": mutate(account=""),
        }
        for label, row in bad_rows.items():
            with self.subTest(label=label):
                self.assertIsNone(_parse([_sub("acct-c1"), row]))

    def test_non_list_or_empty_still_void(self):
        config, _snapshot = _env([_sub("acct-c1")])
        for raw in (None, [], {}, "x", [_unknown_sub("acct-c2"), "x"]):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_accounts(raw, config["routing"], config["lanes"],
                                                 readings_map=config["readings_map"]))

    def test_duplicate_unknown_row_still_voids(self):
        self.assertIsNone(_parse([_sub("acct-c1"), _unknown_sub("acct-c2"), _unknown_sub("acct-c2")]))


_DROP = object()


# --- 3. money invariant: the paid gate ----------------------------------------------------------------


class PaidGateMoneyInvariantTests(unittest.TestCase):
    def test_all_subscriptions_unknown_gives_no_paid_pick(self):
        res = _route([_unknown_sub("acct-c1"), _unknown_sub("acct-c2"), _paid("acct-b1")])
        self.assertFalse(_is_paid_pick(res), res)
        reasons = {row.get("reason") for row in res.get("excluded") or ()}
        self.assertIn("subscription_not_exhausted", reasons, res)

    def test_one_subscription_unknown_rest_exhausted_gives_no_paid_pick(self):
        res = _route([_sub("acct-c1", state="exhausted"), _unknown_sub("acct-c2"), _paid("acct-b1")])
        self.assertFalse(_is_paid_pick(res), res)
        self.assertIsNone(res.get("lane_id"), res)

    def test_all_subscriptions_exhausted_with_registered_enough_paid_picks_paid(self):
        res = _route([_sub("acct-c1", state="exhausted"), _sub("acct-c2", state="exhausted"), _paid("acct-b1")])
        self.assertEqual((res.get("lane_id"), res.get("account"), res.get("paid"), res.get("group")),
                         ("bob-local", "acct-b1", True, "openai"), res)

    def test_unregistered_paid_still_refused_with_unknown_rows_around(self):
        res = _route([_sub("acct-c1", state="exhausted"), _paid("acct-z9"), _unknown_paid("acct-b2"),
                      _unknown_sub("acct-a1", lane="claude", family="anthropic")])
        self.assertFalse(_is_paid_pick(res), res)

    def test_unknown_paid_row_in_another_group_does_not_block_paid_pick(self):
        groups = dict(GROUPS, other=["openai"])
        for marker in (None, "unknown"):
            with self.subTest(marker=marker):
                other = make_account("acct-o1", lane="bob", family="openai", group="other", paid=True,
                                     state="unknown", windows={})
                if marker is not None:
                    other["capacity_unavailable"] = marker
                accounts = [_sub("acct-c1", state="exhausted"), _paid("acct-b1"), other]
                self.assertIsNotNone(_parse(accounts, groups=groups))
                res = _route(accounts, groups=groups)
                self.assertEqual((res.get("lane_id"), res.get("account"), res.get("paid"), res.get("group")),
                                 ("bob-local", "acct-b1", True, "openai"), res)

    def test_unmarked_unknown_subscription_gives_no_paid_pick(self):
        for others in ((), (_sub("acct-c1", state="exhausted"),)):
            with self.subTest(others=len(others)):
                unknown = _sub("acct-c2", windows={}, state="unknown")
                res = _route(list(others) + [unknown, _paid("acct-b1")])
                self.assertFalse(_is_paid_pick(res), res)

    def test_unknown_subscription_in_another_group_does_not_block_paid_pick(self):
        accounts = [_sub("acct-c1", state="exhausted"), _paid("acct-b1"),
                    _unknown_sub("acct-a1", lane="claude", family="anthropic")]
        res = _route(accounts)
        self.assertEqual((res.get("lane_id"), res.get("account"), res.get("paid")), ("bob-local", "acct-b1", True))

    def test_unknown_paid_row_in_same_group_is_skipped_not_chosen(self):
        res = _route([_sub("acct-c1", state="exhausted"), _unknown_paid("acct-b2"), _paid("acct-b1")])
        self.assertEqual((res.get("account"), res.get("paid")), ("acct-b1", True), res)

    def test_dead_unknown_subscription_is_not_inferred_away(self):
        # Even when the unknown subscription is left out of group_members, it is not treated as stopped.
        accounts = [_sub("acct-c1", state="exhausted"), _unknown_sub("acct-c2"), _paid("acct-b1")]
        members = {"openai": ["acct-c1"], "cursor": ["acct-u1"], "anthropic": ["acct-a1"]}
        res = _route(accounts, group_members=members)
        self.assertFalse(_is_paid_pick(res), res)


def _gate_inputs(accounts):
    config, _snapshot = _env(accounts)
    routing = config["routing"]
    parsed = parse_accounts(accounts, routing, config["lanes"], readings_map=config["readings_map"])
    return parsed, routing, config["readings_map"]


def _gate(account, parsed, routing, readings_map, members):
    return may_choose_paid(account, parsed, members, parse_paid_register(routing), parse_windows_spec(routing),
                           routing["groups"], readings_map=readings_map)


class MayChoosePaidDirectTests(unittest.TestCase):
    def test_unknown_subscription_never_counts_as_exhausted(self):
        parsed, routing, rmap = _gate_inputs([_sub("acct-c1", state="exhausted"), _unknown_sub("acct-c2"),
                                              _paid("acct-b1")])
        paid = _by_account(parsed)["acct-b1"]
        self.assertFalse(_gate(paid, parsed, routing, rmap, ("acct-c1", "acct-c2")))
        self.assertFalse(_gate(paid, parsed, routing, rmap, ("acct-c1",)))

    def test_exhausted_subscriptions_accept_registered_enough_paid(self):
        parsed, routing, rmap = _gate_inputs([_sub("acct-c1", state="exhausted"), _paid("acct-b1"),
                                              _unknown_sub("acct-a1", lane="claude", family="anthropic")])
        paid = _by_account(parsed)["acct-b1"]
        self.assertTrue(_gate(paid, parsed, routing, rmap, ("acct-c1",)))

    def test_unknown_paid_reading_is_never_accepted(self):
        parsed, routing, rmap = _gate_inputs([_sub("acct-c1", state="exhausted"), _unknown_paid("acct-b1")])
        unknown = _by_account(parsed)["acct-b1"]
        self.assertFalse(_gate(unknown, parsed, routing, rmap, ("acct-c1",)))

    def test_kept_unknown_row_does_not_widen_acceptance(self):
        parsed, routing, rmap = _gate_inputs([_sub("acct-c1", state="exhausted"), _paid("acct-b1"),
                                              _unknown_paid("acct-b2")])
        paid = _by_account(parsed)["acct-b1"]
        # Wrong members, unregistered account and an enough subscription are refused exactly as before.
        self.assertFalse(_gate(paid, parsed, routing, rmap, ("acct-c1", "acct-zz")))
        unregistered = AccountReading("bob", "acct-zz", "openai", "openai", True, "enough", (("balance", 5.0),))
        self.assertFalse(_gate(unregistered, parsed + (unregistered,), routing, rmap, ("acct-c1",)))
        parsed2, routing2, rmap2 = _gate_inputs([_sub("acct-c1"), _paid("acct-b1"), _unknown_paid("acct-b2")])
        self.assertFalse(_gate(_by_account(parsed2)["acct-b1"], parsed2, routing2, rmap2, ("acct-c1",)))
        # An unknown reading that still carries windows is refused as a paid pick.
        windowed = AccountReading("bob", "acct-b2", "openai", "openai", True, "unknown", (("balance", 5.0),))
        self.assertFalse(_gate(windowed, parsed + (windowed,), routing, rmap, ("acct-c1",)))
        # A malformed reading in the tuple still fails the whole gate.
        broken = AccountReading("bob", "acct-b9", "openai", "openai", True, "enough", ())
        self.assertFalse(_gate(paid, parsed + (broken,), routing, rmap, ("acct-c1",)))


# --- 4. earlier bob fixtures (issue 274) --------------------------------------------------------------


class EarlierBobFixtureTests(unittest.TestCase):
    def test_paid_row_with_group_only_in_provider_map_is_not_silently_filtered(self):
        rmap = copy.deepcopy(READINGS_MAP)
        rmap["providers"]["extra"] = {"lane": "other-lane", "family": "openai", "group": "grp-extra", "paid": True}
        base = [_sub("acct-c1", state="exhausted"), _paid("acct-b1")]
        for state, marker in (("exhausted", "paused"), ("unknown", "unknown")):
            with self.subTest(state=state):
                extra = make_account("acct-e1", lane="bob", family="openai", group="grp-extra", paid=True,
                                     state=state, windows={})
                extra["capacity_unavailable"] = marker
                accounts = base + [extra]
                self.assertIsNone(_parse(accounts, readings_map=rmap))
                res = _route(accounts, readings_map=rmap)
                self.assertFalse(_is_paid_pick(res), res)


class UnroutableRowsDispatchTests(BobDispatchWireTests):
    """Dispatch round trips with kept unknown rows in the snapshot (dispatch code unchanged)."""

    def _snapshot(self, *, subscription_enough):
        snap = super()._snapshot(subscription_enough=subscription_enough)
        snap["accounts"].append({
            "lane": "claude", "account": "acct-d9", "family": "anthropic", "group": "anthropic", "paid": False,
            "state": "unknown", "windows": {}, "cooldown_until": None, "reset_at": None,
        })
        return snap

    def test_legal_paid_route_dispatch_accepted_with_unknown_row(self):
        decision = self._paid_route()
        self.assertEqual(decision["account"], PAID_ACCOUNT)
        self._assert_accepted(LANE_LAUNCH)

    def test_subscription_route_with_lane_launch_rejected_with_unknown_row(self):
        self.intake_plan_claim()
        decision = self._route(subscription_enough=True)
        self.assertIs(decision["paid"], False)
        self._tamper(launch_model=LANE_LAUNCH, paid=False)
        self._assert_rejected()


# Only the two scenarios above run here; the inherited suite runs from tests.test_s9_bob_dispatch_wire.
for _name in dir(BobDispatchWireTests):
    if _name.startswith("test_") and _name not in vars(UnroutableRowsDispatchTests):
        setattr(UnroutableRowsDispatchTests, _name, None)


# --- review legs: default-paid built-in lanes, ghost groups, negative-balance freshness ---------------------

BUILTIN_PAID_MAP = copy.deepcopy(READINGS_MAP)
BUILTIN_PAID_MAP["lanes"].update({
    "openai": {"group": "openai", "required_windows": ["balance"]},
    "anthropic": {"group": "anthropic", "required_windows": ["balance"]},
    "gemini": {"group": "gemini", "required_windows": ["balance"]},
})
BUILTIN_GROUPS = dict(GROUPS, gemini=["google"])
BUILTIN_LANES = ("openai", "anthropic", "gemini")
BUILTIN_FAMILY = {"openai": "openai", "anthropic": "anthropic", "gemini": "google"}


def _builtin_kwargs(readings_map=BUILTIN_PAID_MAP):
    return {"readings_map": readings_map, "extra_lanes": BUILTIN_LANES, "groups": BUILTIN_GROUPS}


def _builtin_unknown(name, lane, marker=None):
    family = BUILTIN_FAMILY[lane]
    row = make_account(name, lane=lane, family=family, group="gemini" if lane == "gemini" else family, paid=True,
                       state="unknown", windows={})
    if marker is not None:
        row["capacity_unavailable"] = marker
    return row


class DefaultPaidBuiltinLaneTests(unittest.TestCase):
    def test_gateway_unreadable_anthropic_balance_is_unknown_empty_paid(self):
        for balance in (None, "n/a", float("nan")):
            with self.subTest(balance=balance):
                rows, _fresh = _gateway([_balance_row("acct-p1", balance, channel="anthropic")],
                                        readings_map=BUILTIN_PAID_MAP)
                row = rows["acct-p1"]
                self.assertEqual((row["lane"], row["paid"], row["state"], row["windows"]),
                                 ("anthropic", True, "unknown", {}))

    def test_unknown_empty_row_on_builtin_paid_lane_is_kept(self):
        for lane in BUILTIN_LANES:
            for marker in (None, "unknown"):
                with self.subTest(lane=lane, marker=marker):
                    row = _builtin_unknown("acct-p1", lane, marker)
                    parsed = _parse([_sub("acct-c1"), row], **_builtin_kwargs())
                    self.assertIsNotNone(parsed)
                    reading = _by_account(parsed)["acct-p1"]
                    self.assertEqual((reading.lane, reading.paid, reading.state, reading.windows),
                                     (lane, True, "unknown", ()))

    def test_builtin_lane_without_a_lanes_entry_still_defaults_paid(self):
        rmap = copy.deepcopy(BUILTIN_PAID_MAP)
        del rmap["lanes"]["anthropic"]
        self.assertIsNotNone(_parse([_sub("acct-c1"), _builtin_unknown("acct-p1", "anthropic")],
                                    **_builtin_kwargs(rmap)))

    def test_builtin_lane_set_unpaid_by_the_map_still_voids(self):
        rmap = copy.deepcopy(BUILTIN_PAID_MAP)
        rmap["lanes"]["anthropic"]["paid"] = False
        for marker in (None, "unknown"):
            with self.subTest(marker=marker):
                self.assertIsNone(_parse([_sub("acct-c1"), _builtin_unknown("acct-p1", "anthropic", marker)],
                                         **_builtin_kwargs(rmap)))

    def test_non_builtin_undeclared_lane_still_voids(self):
        # codex is a built-in subscription lane: a paid unknown empty row there stays malformed.
        row = make_account("acct-x1", lane="codex", family="openai", group="openai", paid=True,
                           state="unknown", windows={})
        self.assertIsNone(_parse([_sub("acct-c1"), row], **_builtin_kwargs()))

    def test_unknown_builtin_paid_row_does_not_block_paid_pick_in_another_group(self):
        for marker in (None, "unknown"):
            with self.subTest(marker=marker):
                accounts = [_sub("acct-c1", state="exhausted"), _paid("acct-b1"),
                            _builtin_unknown("acct-p1", "anthropic", marker)]
                res = _route(accounts, **_builtin_kwargs())
                self.assertEqual((res.get("lane_id"), res.get("account"), res.get("paid"), res.get("group")),
                                 ("bob-local", "acct-b1", True, "openai"), res)

    def test_unknown_builtin_paid_row_is_never_routed(self):
        res = _route([_sub("acct-c1", state="exhausted"), _builtin_unknown("acct-p1", "openai")],
                     **_builtin_kwargs())
        self.assertFalse(_is_paid_pick(res), res)
        self.assertNotEqual(res.get("account"), "acct-p1")


class GhostGroupGateTests(unittest.TestCase):
    def _inputs(self):
        parsed, routing, rmap = _gate_inputs([_sub("acct-c1", state="exhausted"), _paid("acct-b1")])
        return parsed, routing, rmap, _by_account(parsed)["acct-b1"]

    def test_kept_unknown_empty_row_with_existing_group_is_tolerated(self):
        parsed, routing, rmap, paid = self._inputs()
        for item in (AccountReading("claude", "acct-a9", "anthropic", "anthropic", False, "unknown", ()),
                     AccountReading("bob", "acct-b9", "openai", "openai", True, "unknown", ())):
            with self.subTest(item=item):
                self.assertTrue(_gate(paid, parsed + (item,), routing, rmap, ("acct-c1",)))

    def test_unknown_empty_row_in_ghost_group_is_rejected(self):
        parsed, routing, rmap, paid = self._inputs()
        for paid_flag in (False, True):
            with self.subTest(paid=paid_flag):
                ghost = AccountReading("bob", "acct-g1", "openai", "ghost", paid_flag, "unknown", ())
                self.assertFalse(_gate(paid, parsed + (ghost,), routing, rmap, ("acct-c1",)))

    def test_parse_rejects_ghost_group_unknown_empty_row(self):
        for paid_flag in (False, True):
            with self.subTest(paid=paid_flag):
                ghost = make_account("acct-g1", lane="bob" if paid_flag else "codex", family="openai",
                                     group="ghost", paid=paid_flag, state="unknown", windows={})
                accounts = [_sub("acct-c1", state="exhausted"), _paid("acct-b1"), ghost]
                self.assertIsNone(_parse(accounts))
                self.assertFalse(_is_paid_pick(_route(accounts)))


class NegativeBalanceFreshnessTests(unittest.TestCase):
    def test_stale_or_untimed_negative_balance_keeps_unknown(self):
        cases = {"untimed": None, "unparseable": "not-a-time", "stale": "2026-12-09T11:00:00Z",
                 "far_future": "2026-12-10T12:00:00Z"}
        for label, read_at in cases.items():
            with self.subTest(label=label):
                rows, _fresh = _gateway([_balance_row("acct-n1", -4.0, read_at=read_at)])
                row = rows["acct-n1"]
                self.assertEqual((row["state"], row["windows"], row["capacity_unavailable"]),
                                 ("unknown", {}, "unknown"))

    def test_fresh_negative_balance_is_exhausted(self):
        rows, _fresh = _gateway([_balance_row("acct-n1", -4.0, read_at="2026-12-09T11:55:00Z")])
        self.assertEqual((rows["acct-n1"]["state"], rows["acct-n1"]["windows"]), ("exhausted", {}))

    def test_stale_negative_next_to_fresh_positive_is_not_exhausted_by_the_stale_row(self):
        rows, _fresh = _gateway([_balance_row("acct-n1", -4.0, read_at="2026-12-09T11:00:00Z"),
                                 _balance_row("acct-n1", 5.0)])
        self.assertNotEqual(rows["acct-n1"]["state"], "exhausted")

    def test_stale_negative_row_stays_unroutable(self):
        rows, _fresh = _gateway([_balance_row("acct-n1", -4.0, read_at=None)])
        accounts = [_sub("acct-c1", state="exhausted"), rows["acct-n1"]]
        parsed = _parse(accounts)
        self.assertIsNotNone(parsed)
        self.assertEqual(_by_account(parsed)["acct-n1"].state, "unknown")
        res = _route(accounts)
        self.assertIsNone(res.get("lane_id"), res)
        self.assertNotEqual(res.get("account"), "acct-n1")


# --- 5. live-shaped end-to-end snapshot -----------------------------------------------------------------

# Distinct lanes: positive balances on the bob lane (provider channel "bobpay"), negative balances on the
# built-in openai paid lane, and an anthropic paid lane (built-in default paid) whose balance is unreadable.
LIVE_READINGS_MAP = {
    "lanes": {
        "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
        "cursor": {"group": "cursor", "required_windows": ["cursor_models"]},
        "claude": {"group": "anthropic", "required_windows": ["7d"]},
        "bob": {"group": "openai", "paid": True, "required_windows": ["balance"]},
        "openai": {"group": "openai", "required_windows": ["balance"]},
        "anthropic": {"group": "anthropic", "required_windows": ["balance"]},
    },
    "providers": {
        "bobpay": {"lane": "bob", "family": "openai", "group": "openai", "paid": True,
                   "required_windows": ["balance"]},
    },
    "valid": True,
}
LIVE_EXTRA_LANES = ("openai", "anthropic")
LIVE_PAID_REGISTER = {"openai": ["acct-b1", "acct-b2", "acct-n1", "acct-n2"], "anthropic": ["acct-p1", "acct-p2"]}


def _live_gateway_rows(*, codex_state):
    """codex_state: 'healthy', 'exhausted', or 'one_unknown'."""
    codex = {"healthy": (0.8, 0.7), "exhausted": (0.0, 0.1), "one_unknown": (0.0, 0.1)}[codex_state]
    rows = []
    rows += _window_rows("codex", "acct-c1", {"5h": codex[0], "7d": codex[1]})
    rows += _window_rows("codex", "acct-c2", {"5h": codex[0], "7d": codex[1]})
    if codex_state == "one_unknown":
        rows += _window_rows("codex", "acct-c3", {"5h": None, "7d": None})
    else:
        rows += _window_rows("codex", "acct-c3", {"5h": codex[0], "7d": codex[1]})
    rows += _window_rows("cursor", "acct-u1", {"cursor_models": 0.5})
    rows += _window_rows("claude", "acct-a1", {"7d": 0.4})
    rows += [_balance_row("acct-b1", 25.0, channel="bobpay"), _balance_row("acct-b2", 12.5, channel="bobpay"),
             _balance_row("acct-n1", -3.25, held=True, held_why="until"), _balance_row("acct-n2", -0.5),
             _balance_row("acct-p1", None, channel="anthropic"), _balance_row("acct-p2", "n/a", channel="anthropic")]
    return rows


def _live_kwargs():
    return {"readings_map": LIVE_READINGS_MAP, "extra_lanes": LIVE_EXTRA_LANES, "paid_accounts": LIVE_PAID_REGISTER}


class LiveShapedEndToEndTests(unittest.TestCase):
    def _accounts(self, codex_state):
        rows, fresh = _gateway(_live_gateway_rows(codex_state=codex_state), readings_map=LIVE_READINGS_MAP)
        self.assertTrue(fresh)
        for name in ("acct-b1", "acct-b2"):
            self.assertEqual((rows[name]["lane"], rows[name]["paid"], rows[name]["state"]), ("bob", True, "enough"))
        for name in ("acct-n1", "acct-n2"):
            self.assertEqual((rows[name]["lane"], rows[name]["paid"], rows[name]["state"], rows[name]["windows"]),
                             ("openai", True, "exhausted", {}))
        for name in ("acct-p1", "acct-p2"):
            self.assertEqual((rows[name]["lane"], rows[name]["paid"], rows[name]["state"], rows[name]["windows"]),
                             ("anthropic", True, "unknown", {}))
        return list(rows.values())

    def _route(self, accounts):
        parsed = _parse(accounts, **_live_kwargs())
        self.assertIsNotNone(parsed)
        by_account = _by_account(parsed)
        self.assertEqual((by_account["acct-p1"].state, by_account["acct-p1"].windows), ("unknown", ()))
        self.assertEqual(by_account["acct-n1"].lane, "openai")
        return _route(accounts, **_live_kwargs())

    def test_healthy_subscriptions_pick_codex_subscription(self):
        res = self._route(self._accounts("healthy"))
        self.assertEqual(res.get("lane_id"), "codex-local", res)
        self.assertIn(res.get("account"), ("acct-c1", "acct-c2", "acct-c3"))
        self.assertIs(res.get("paid"), False)

    def test_all_codex_exhausted_picks_bob_paid_in_openai(self):
        accounts = self._accounts("exhausted")
        self.assertFalse(any(row["state"] == "unknown" for row in accounts if row["lane"] == "codex"))
        res = self._route(accounts)
        self.assertEqual(res.get("lane_id"), "bob-local", res)
        self.assertIn(res.get("account"), ("acct-b1", "acct-b2"))
        self.assertIs(res.get("paid"), True)
        self.assertEqual(res.get("group"), "openai")

    def test_one_codex_unknown_never_picks_paid(self):
        accounts = self._accounts("one_unknown")
        unknown = [row for row in accounts if row["lane"] == "codex" and row["state"] == "unknown"]
        self.assertEqual([(row["account"], row["windows"]) for row in unknown], [("acct-c3", {})])
        res = self._route(accounts)
        self.assertFalse(_is_paid_pick(res), res)
        self.assertNotIn(res.get("account"), ("acct-b1", "acct-b2", "acct-n1", "acct-n2", "acct-p1", "acct-p2"))

    def test_negative_openai_lane_alone_never_picked(self):
        accounts = [row for row in self._accounts("exhausted") if row["lane"] != "bob"]
        res = self._route(accounts)
        self.assertFalse(_is_paid_pick(res), res)
        self.assertNotIn(res.get("lane_id"), ("openai-local", "anthropic-local"), res)
        self.assertNotIn(res.get("account"), ("acct-n1", "acct-n2", "acct-p1", "acct-p2"))


if __name__ == "__main__":
    unittest.main()
