"""One bad or slow account reading does not decide about the other accounts (synthetic data only)."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import unittest

from tests._helpers_route import build_env, make_account, make_lane, make_node, make_rating
from workro import readings
from workro.route import _weekly_band, parse_accounts, route

NOW = "2026-12-09T12:00:00Z"
NOW_DT = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
READINGS_MAP = {
    "lanes": {
        "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
        "grok": {"group": "xai", "required_windows": ["7d"]},
        "cursor": {"group": "cursor", "required_windows": ["cursor_models"]},
    },
    "providers": {},
    "valid": True,
}
ACCOUNT_WINDOWS = {
    "subscription": {"required": ["5h", "7d"], "optional": ["30d", "cursor_models"]},
    "paid": {"required": [], "optional": ["balance"]},
}


def _ago(seconds):
    return (NOW_DT - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _quota(account, age_s, *, window="7 days", remaining=0.5, channel="grok"):
    return {"channel": channel, "account": account, "window": window, "kind": "subscription",
            "remaining": remaining, "resets_at": None, "held": False,
            "read_at": None if age_s is None else _ago(age_s), "source": "measured"}


def _read(rows, **kwargs):
    accounts, generated, fresh = readings._accounts_from_gateway_snapshot(
        {"sources": {"quota": {"status": "ok"}}, "quota": rows}, READINGS_MAP, NOW_DT, 600, **kwargs)
    return {row["account"]: row for row in accounts}, generated, fresh


class OwnReadingTimeTests(unittest.TestCase):
    def test_only_the_stale_account_is_unknown(self):
        rows, generated, fresh = _read([_quota("acct-a", 60), _quota("acct-b", 601), _quota("acct-c", 300)])
        self.assertTrue(fresh)
        self.assertEqual(generated, NOW_DT - timedelta(seconds=300))
        self.assertEqual({name: row["state"] for name, row in rows.items()},
                         {"acct-a": "enough", "acct-b": "unknown", "acct-c": "enough"})
        self.assertEqual(rows["acct-b"]["capacity_unavailable"], "unknown")
        self.assertNotIn("capacity_unavailable", rows["acct-a"])

    def test_stale_optional_window_ages_only_its_own_account(self):
        rows, generated, fresh = _read([
            _quota("acct-a", 60), _quota("acct-b", 60), _quota("acct-b", 900, window="5 hours", remaining=0)])
        self.assertEqual((fresh, generated), (True, NOW_DT - timedelta(seconds=60)))
        self.assertEqual((rows["acct-a"]["state"], rows["acct-b"]["state"]), ("enough", "unknown"))
        self.assertEqual(rows["acct-b"]["capacity_unavailable"], "unknown")

    def test_all_stale_is_as_before(self):
        rows, generated, fresh = _read([_quota("acct-a", 700), _quota("acct-b", 900)])
        self.assertEqual((fresh, generated), (False, NOW_DT - timedelta(seconds=900)))
        self.assertEqual({row["state"] for row in rows.values()}, {"unknown"})

    def test_no_reading_time_is_as_before(self):
        rows, generated, fresh = _read([_quota("acct-a", None)])
        self.assertEqual((fresh, generated, rows["acct-a"]["state"]), (False, None, "unknown"))
        self.assertEqual(_read([]), ({}, None, False))

    def test_all_fresh_takes_the_oldest_time(self):
        rows, generated, fresh = _read([_quota("acct-a", 60), _quota("acct-b", 600, remaining=0)])
        self.assertEqual((fresh, generated), (True, NOW_DT - timedelta(seconds=600)))
        self.assertEqual((rows["acct-a"]["state"], rows["acct-b"]["state"]), ("enough", "exhausted"))


def _sub(name, state="exhausted", **extra):
    windows = {"5h": 0, "7d": 0} if state == "exhausted" else {"5h": 50, "7d": 50}
    return dict(make_account(name, lane="codex", family="openai", group="openai", state=state, windows=windows), **extra)


def _paid(name, windows, group="openai", lane="paid-a"):
    return make_account(name, lane=lane, family=group, group=group, paid=True, windows=windows)


def _other(**extra):
    return dict(make_account("acct-g1", lane="grok", family="xai", group="xai", windows={"7d": 50}), **extra)


def _route(accounts, members=("acct-s1", "acct-s2")):
    config, snapshot = build_env(
        [make_rating("rate-a", agent="codex", family="openai", group="openai")],
        [make_lane("sub-lane", agent="codex", account_lane="codex", priority=0),
         make_lane("paid-lane", agent="codex", account_lane="paid-a", priority=1),
         make_lane("grok-lane", agent="grok", account_lane="grok", priority=2)],
        [row for row in accounts if isinstance(row, dict)], groups={"openai": ["openai"], "xai": ["xai"]},
        group_members={"openai": list(members), "xai": ["acct-g1"]},
        paid_accounts={"openai": ["acct-p1", "acct-p2"], "xai": ["acct-p3"]},
        account_windows=copy.deepcopy(ACCOUNT_WINDOWS), readings_map=copy.deepcopy(READINGS_MAP))
    snapshot["accounts"] = accounts
    parsed = parse_accounts(accounts, config["routing"], config["lanes"], now=NOW, readings_map=READINGS_MAP)
    return route(make_node(), config, snapshot, NOW), [item.account for item in parsed or ()]


class UnreadableRowTests(unittest.TestCase):
    BASE = staticmethod(lambda: [_sub("acct-s1"), _sub("acct-s2"), _paid("acct-p1", {"balance": 25})])

    def _assert_refused(self, result):
        self.assertIsNone(result.get("placement"), result)
        self.assertIn("subscription_not_exhausted",
                      [row["reason"] for row in result["excluded"] if row["cand"].endswith("/acct-p1")], result)

    def test_unreadable_row_elsewhere_does_not_refuse_paid(self):
        missing_paid = _other()
        del missing_paid["paid"]
        for label, bad in (
            ("other_group_missing_paid_flag", missing_paid),
            ("other_group_bad_window", _other(windows={"7d": -1})),
            ("other_group_no_window", _other(windows={})),
            ("other_group_bad_state", _other(state="later")),
            ("other_group_unlisted_lane", _other(lane="lane-x")),
            ("other_paid_same_group", _paid("acct-p2", {"balance": -1})),
            ("other_paid_other_group", _paid("acct-p3", {}, group="xai")),
        ):
            for rows in (self.BASE() + [bad], [bad] + self.BASE()):
                with self.subTest(case=label, first=rows[0] is bad):
                    result, names = _route(rows)
                    self.assertEqual((result.get("lane_id"), result.get("account")), ("paid-lane", "acct-p1"), result)
                    self.assertNotIn(bad["account"], names)

    def test_other_paid_account_with_a_window_outside_the_spec_does_not_refuse_paid(self):
        result, _names = _route(self.BASE() + [_paid("acct-p2", {"balance": 5, "5h": 5})])
        self.assertEqual((result.get("lane_id"), result.get("account")), ("paid-lane", "acct-p1"), result)

    def test_unreadable_subscription_of_the_same_group_refuses_paid(self):
        for bad in ({"windows": {"5h": 0}}, {"windows": {}}, {"family": "xai"}, {"state": "later"}, {"lane": "lane-x"}):
            with self.subTest(bad=bad):
                rows = self.BASE()
                rows[1].update(bad)
                self._assert_refused(_route(rows)[0])
                # Also when the unreadable row is not a registered member.
                self._assert_refused(_route(self.BASE() + [_sub("acct-s3", **bad)])[0])

    def test_unreadable_subscription_cannot_be_selected(self):
        rows = self.BASE()
        rows[1] = _sub("acct-s2", state="enough", windows={"5h": 50, "7d": 50, "balance": -1})
        result, names = _route(rows)
        self.assertEqual(names, ["acct-s1"])
        self._assert_refused(result)
        rows[0] = _sub("acct-s1", state="enough", windows={"5h": 40, "7d": 40})
        self.assertEqual(_route(rows)[0]["account"], "acct-s1")

    def test_incomplete_paid_registration_does_not_bypass_subscription_validation(self):
        rows = [_sub("acct-s1", state="enough"), _sub("acct-s2", state="enough", windows={"5h": 90, "7d": 90, "balance": -1})]
        config, snapshot = build_env([make_rating("rate-a", agent="codex", family="openai", group="openai")],
                                     [make_lane("sub-lane", agent="codex")], rows, readings_map=READINGS_MAP)
        del config["routing"]["group_members"]
        result = route(make_node(), config, snapshot, NOW)
        self.assertEqual(result["account"], "acct-s1", result)

    def test_row_without_a_readable_group_refuses_paid(self):
        for group in ("", " openai", "unknown"):
            with self.subTest(group=group):
                self._assert_refused(_route(self.BASE() + [_other(group=group)])[0])
        for bad in (_other(group=None), {k: v for k, v in _other().items() if k != "group"}, None):
            with self.subTest(bad=bad):
                result, names = _route(self.BASE() + [bad])
                self._assert_refused(result)
                self.assertEqual(names, ["acct-s1", "acct-s2"])
                rows = self.BASE() + [bad]
                rows[0] = _sub("acct-s1", state="enough")
                self.assertEqual(_route(rows)[0]["account"], "acct-s1")

    def test_unreadable_paid_flag_counts_as_a_subscription(self):
        result, names = _route(self.BASE() + [_sub("acct-s3", paid=None)])
        self.assertIsNone(result.get("placement"), result)
        self.assertEqual(names, ["acct-s1", "acct-s2"])

    def test_quota_left_or_missing_member_refuses_paid(self):
        rows = self.BASE()
        rows[1] = _sub("acct-s2", state="enough", cooldown_until="2026-12-09T13:00:00Z")
        self._assert_refused(_route(rows + [_other(windows={})])[0])
        self._assert_refused(_route(self.BASE(), members=("acct-s1", "acct-s2", "acct-s3"))[0])

    def test_contradicting_rows_of_one_account_still_refuse_paid(self):
        result, names = _route(self.BASE() + [_other(), _other(windows={"7d": 5})])
        self._assert_refused(result)
        self.assertEqual(names, [])

    def test_readable_rows_route_as_before(self):
        result, names = _route(self.BASE() + [_other()])
        self.assertEqual((result["lane_id"], result["account"], names),
                         ("paid-lane", "acct-p1", ["acct-s1", "acct-s2", "acct-p1", "acct-g1"]))
        rows = self.BASE()
        rows[0] = _sub("acct-s1", state="enough")
        result, _names = _route(rows + [_other()])
        self.assertEqual((result["lane_id"], result["account"]), ("sub-lane", "acct-s1"))


class LaneWindowRankTests(unittest.TestCase):
    def _band(self, windows, lane="cursor", paid=False, readings_map=READINGS_MAP):
        return _weekly_band({"lane": lane, "paid": paid, "group": "g", "windows": windows}, readings_map)

    def test_own_window_ranks_like_seven_days(self):
        for value, expected in ((60, (False, False)), (20, (False, False)), (19, (True, False)), (10, (True, False))):
            with self.subTest(value=value):
                self.assertEqual(self._band({"cursor_models": value}), expected)
                self.assertEqual(self._band({"7d": value}), expected)
        self.assertEqual(self._band({"7d": 10, "cursor_models": 60}), (True, False))

    def test_lowest_of_several_required_windows(self):
        rmap = copy.deepcopy(READINGS_MAP)
        rmap["lanes"]["cursor"]["required_windows"] = ["cursor_models", "5h"]
        self.assertEqual(self._band({"cursor_models": 60, "5h": 10}, readings_map=rmap), (True, False))
        self.assertEqual(self._band({"cursor_models": 60, "5h": 30}, readings_map=rmap), (False, False))
        self.assertEqual(self._band({"cursor_models": 60}, readings_map=rmap), (True, True))

    def test_without_any_window_or_map_or_when_paid_as_before(self):
        self.assertEqual(self._band({}), (True, True))
        self.assertEqual(self._band({"5h": 90}), (True, True))
        self.assertEqual(self._band({"cursor_models": 60}, readings_map=None), (True, True))
        self.assertEqual(self._band({"cursor_models": 60}, paid=True), (True, True))

    def test_route_prefers_the_healthy_own_window(self):
        for value, lane_id in ((60, "cursor-lane"), (10, "grok-lane")):
            with self.subTest(value=value):
                config, snapshot = build_env(
                    [make_rating("rate-u", agent="cursor", family="cursor", group="cursor", priority=1),
                     make_rating("rate-g", agent="grok", family="xai", group="xai", priority=0)],
                    [make_lane("cursor-lane", agent="cursor"), make_lane("grok-lane", agent="grok")],
                    [make_account("acct-u1", lane="cursor", family="cursor", group="cursor",
                                  windows={"cursor_models": value}),
                     make_account("acct-g1", lane="grok", family="xai", group="xai", windows={"7d": 15})],
                    account_windows=copy.deepcopy(ACCOUNT_WINDOWS), readings_map=copy.deepcopy(READINGS_MAP))
                result = route(make_node(), config, snapshot, NOW)
                self.assertEqual(result.get("lane_id"), lane_id, result)


if __name__ == "__main__":
    unittest.main()
