"""One bad or slow account reading closes only its own account (synthetic data only)."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests._helpers_route import ROUTE_NOW, account, build_env, lane, make_node, rating
from workro import readings
from workro.route import _weekly_band, parse_accounts, route

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
SUB = {"5h": 0, "7d": 0}
GATEWAY_MAP = {
    "lanes": {"codex": {"group": "openai", "required_windows": ["7d"]},
              "openai": {"group": "openai", "family": "openai", "paid": True, "required_windows": ["balance"]}},
    "providers": {}, "valid": True,
}
_PRESERVED_ENV_KEYS = (
    "PATH",
    "PYTHONPATH",
    "PYTHONHOME",
    "TMPDIR",
    "TMP",
    "TEMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "SYSTEMROOT",
    "PATHEXT",
    "COMSPEC",
)


def _isolated_env(home_dir: Path, state_dir: Path) -> dict:
    env = {}
    for key in _PRESERVED_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env.setdefault("PATH", os.defpath)
    xdg_config = home_dir / ".config"
    env["HOME"] = str(home_dir)
    env["XDG_CONFIG_HOME"] = str(xdg_config)
    env["XDG_CACHE_HOME"] = str(home_dir / ".cache")
    env["XDG_STATE_HOME"] = str(home_dir / ".local" / "state")
    env["WORKRO_CONFIG_DIR"] = str(xdg_config / "workro")
    env["WORKRO_STATE_DIR"] = str(state_dir)
    return env


class _IsolatedEnvMixin:
    def setUp(self) -> None:
        super().setUp()
        self._iso_tmp = tempfile.TemporaryDirectory(prefix="workro-readings-iso-")
        self.addCleanup(self._iso_tmp.cleanup)
        iso_root = Path(os.path.realpath(self._iso_tmp.name))
        iso_home = iso_root / "home"
        iso_home.mkdir()
        iso_state = iso_root / "state"
        iso_state.mkdir()
        env_patch = patch.dict(os.environ, _isolated_env(iso_home, iso_state), clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)


def ago(seconds):
    return NOW - timedelta(seconds=seconds)


def quota(name, age, window="7 days", remaining=0.6):
    return {"channel": "codex", "account": name, "window": window, "kind": "subscription", "remaining": remaining,
            "resets_at": None, "held": False, "read_at": None if age is None else ago(age).isoformat(),
            "source": "measured", "origin": "gateway"}


def collect(*rows, **kwargs):
    rows, taken, fresh = readings._accounts_from_gateway_snapshot(
        {"sources": {"quota": {"status": "ok"}}, "quota": list(rows)}, GATEWAY_MAP, NOW, 600, **kwargs)
    return {row["account"]: row for row in rows}, taken, fresh


class AccountTimeTests(_IsolatedEnvMixin, unittest.TestCase):
    def test_only_the_stale_account_is_unknown(self):
        rows, taken, fresh = collect(quota("a1", 30), quota("a2", 601), quota("a3", 90, remaining=0.0))
        self.assertEqual({name: row["state"] for name, row in rows.items()},
                         {"a1": "enough", "a2": "unknown", "a3": "exhausted"})
        self.assertEqual(rows["a2"]["capacity_unavailable"], "unknown")
        self.assertEqual((taken, fresh), (ago(90), True))

    def test_old_optional_window_closes_only_its_own_account(self):
        rows, taken, fresh = collect(quota("a1", 30), quota("a2", 30), quota("a2", 900, window="5 hours"))
        self.assertEqual((rows["a1"]["state"], rows["a2"]["state"]), ("enough", "unknown"))
        self.assertEqual(rows["a2"]["capacity_unavailable"], "unknown")
        self.assertEqual((taken, fresh), (ago(30), True))

    def test_untimed_account_is_unknown_and_does_not_move_the_snapshot_time(self):
        rows, taken, fresh = collect(quota("a1", 30), quota("a2", None))
        self.assertEqual((rows["a1"]["state"], rows["a2"]["state"]), ("enough", "unknown"))
        self.assertEqual((taken, fresh), (ago(30), True))

    def test_all_stale_is_as_before(self):
        rows, taken, fresh = collect(quota("a1", 700), quota("a2", 900))
        self.assertEqual([row["state"] for row in rows.values()], ["unknown", "unknown"])
        self.assertEqual((taken, fresh), (ago(900), False))
        self.assertEqual(collect(), ({}, None, False))


def paid_env(*extra, sub_state="exhausted", group="grp-a", members=("acct-s1", "acct-s2")):
    """Two subscriptions and a paid account with a balance in one group; extra rows come last."""
    rows = [account(name, lane="lane-sub", family="openai", group=group, state="exhausted", windows=dict(SUB))
            for name in ("acct-s1", "acct-s2")]
    if sub_state != "exhausted":
        rows[1].update(state=sub_state, windows={"5h": 50, "7d": 50})
    rows.append(account("acct-p1", lane="lane-paid", family="openai", group=group, paid=True,
                        windows={"balance": 25}))
    ratings = [rating("rate-a", task_type="implement", agent="agent-a", family="openai", group=group,
                      model="model-m1")]
    lanes = [lane("lane-sub", agent="agent-a", account_lane="lane-sub"),
             lane("lane-paid", agent="agent-a", account_lane="lane-paid", priority=1),
             lane("lane-other", agent="agent-b", account_lane="lane-other", priority=2)]
    return build_env(
        ratings, lanes, rows + list(extra), groups={group: ["openai"], "grp-b": ["google"]},
        group_members={group: list(members)}, paid_accounts={group: ["acct-p1", "acct-p2"]},
        account_windows={"subscription": {"required": ["5h", "7d"], "optional": []},
                         "paid": {"required": ["balance"], "optional": []}})


def other(name="acct-o1", **changes):
    row = account(name, lane="lane-other", family="google", group="grp-b")
    row.update(changes)
    return row


def third_sub(**changes):
    row = account("acct-s3", lane="lane-sub", family="openai", group="grp-a", state="exhausted", windows=dict(SUB))
    row.update(changes)
    return row


class PaidGateTests(_IsolatedEnvMixin, unittest.TestCase):
    def pick(self, env):
        config, snapshot = env
        return route(make_node(), config, snapshot, ROUTE_NOW)

    def assert_paid(self, env):
        result = self.pick(env)
        self.assertEqual((result["account"], result["paid"]), ("acct-p1", True), result)

    def assert_refused(self, env, reason="subscription_not_exhausted"):
        result = self.pick(env)
        self.assertIsNone(result["placement"], result)
        self.assertIn({"cand": "lane-paid/model-m1/acct-p1", "reason": reason}, result["excluded"])

    def test_unreadable_row_of_another_group_does_not_matter(self):
        self.assert_paid(paid_env())
        for changes in ({"windows": {"5h": -5, "7d": 30}}, {"windows": None}, {"state": "bad"}, {"family": "xai"},
                        {"lane": "lane-gone"}, {"account": "  padded  "}, {"account": "unknown"},
                        {"account": None}, {"lane": "BAD LANE"}, {"paid": None}):
            with self.subTest(changes=changes):
                env = paid_env(other(**changes))
                env[0]["routing"]["paid_accounts"]["grp-b"] = ["acct-bp1"]
                self.assertIsNone(parse_accounts(env[1]["accounts"], env[0]["routing"], env[0]["lanes"]))
                self.assert_paid(env)
        self.assert_paid(paid_env(other(), other(state="exhausted", windows=dict(SUB))))

    def test_unreadable_row_of_another_paid_account_does_not_matter(self):
        for changes in ({"windows": {}}, {"windows": {"balance": None}}, {"windows": {"balance": -1}},
                        {"account": "BAD"}):
            with self.subTest(changes=changes):
                row = account("acct-p2", lane="lane-paid", family="openai", group="grp-a", paid=True)
                self.assert_paid(paid_env(dict(row, **changes)))

    def test_two_registered_paid_groups_with_one_unreadable_subscription(self):
        sub = other(state="exhausted", windows=dict(SUB))
        paid = other("acct-bp1", paid=True, windows={"balance": 30})
        config, snapshot = paid_env(sub, paid)
        routing = config["routing"]
        routing["paid_accounts"]["grp-b"] = [paid["account"]]
        routing["group_members"]["grp-b"] = [sub["account"]]
        rating_b = rating("rate-b", task_type="implement", agent="agent-b", family="google", group="grp-b", model="model-m1")
        routing["ratings"].append(rating_b)
        sub["account"] = "BAD"
        result = self.pick((config, snapshot))
        self.assertEqual(result["account"], "acct-p1", result)
        self.assertIn({"cand": "lane-other/model-m1/acct-bp1", "reason": "subscription_not_exhausted"}, result["excluded"])
        sub.update(account="acct-o1", state="enough", windows={"5h": 50, "7d": 60})
        snapshot["accounts"].append(other("BAD"))
        self.assertEqual(self.pick((config, snapshot))["account"], "acct-o1")

    def test_paid_account_without_readable_balance_stays_shut(self):
        for windows in ({}, {"balance": None}, {"balance": -1}, {"balance": "25"}, {"balance": True}):
            with self.subTest(windows=windows):
                env = paid_env()
                env[1]["accounts"][2]["windows"] = windows
                self.assert_refused(env, "capacity_unknown")

    def test_out_of_spec_paid_windows_close_only_their_own_account(self):
        sibling = account("acct-p2", lane="lane-paid", family="openai", group="grp-a", paid=True,
                          windows={"balance": 25, "7d": 10})
        config, snapshot = paid_env(sibling)
        self.assert_paid((config, snapshot))
        snapshot["accounts"][2]["state"] = "exhausted"
        self.assertIsNone(self.pick((config, snapshot))["placement"])

    def test_paid_lane_requiring_balance_cannot_use_another_window_in_its_place(self):
        for entry in ("lanes", "providers"):
            with self.subTest(entry=entry):
                config, snapshot = paid_env(other(windows=None))
                config["routing"]["account_windows"]["paid"] = {
                    "required": [], "optional": ["5h", "7d", "30d", "balance"],
                }
                rmap = config["readings_map"]
                del rmap["lanes"]["lane-paid"]
                spec = {"paid": True, "group": "grp-a", "required_windows": ["balance"]}
                if entry == "providers":
                    spec.update(lane="lane-paid", family="openai")
                rmap[entry]["lane-paid"] = spec
                self.assert_paid((config, snapshot))
                snapshot["accounts"][2]["windows"] = {"7d": 75}
                self.assert_refused((config, snapshot), "capacity_unknown")

    def test_unreadable_subscription_of_the_group_refuses(self):
        for name, env in (("registered", paid_env(members=("acct-s1", "acct-s2", "acct-s3"))), ("extra", paid_env())):
            for changes in ({"windows": {"5h": 0}}, {"windows": None}, {"family": "xai"}, {"lane": "lane-gone"}):
                with self.subTest(member=name, changes=changes):
                    config, snapshot = env
                    self.assert_refused((config, dict(snapshot, accounts=snapshot["accounts"] + [third_sub(**changes)])))
        # The same member read twice with different groups is not a valid reading of either.
        self.assert_refused(paid_env(other("acct-s1")))

    def test_present_unknown_rule_does_not_cover_an_unreadable_row(self):
        self.assert_refused(paid_env(sub_state="unknown", group="openai"))
        env = paid_env(group="openai")
        env[1]["accounts"][1].update(state="unknown", windows={"5h": -1})
        self.assert_refused(env)

    def test_subscription_with_quota_left_or_unregistered_refuses(self):
        config, snapshot = paid_env(other(windows=None), sub_state="enough")
        result = self.pick((config, snapshot))
        self.assertEqual(result["account"], "acct-s2")
        self.assertIn({"cand": "lane-paid/model-m1/acct-p1", "reason": "subscription_not_exhausted"},
                      result["excluded"])
        self.assert_refused(paid_env(other(windows=None), members=("acct-s1", "acct-s2", "acct-s3")))
        self.assert_refused(paid_env(other(windows=None), third_sub()))

    def test_row_without_readable_group_refuses(self):
        for group in (None, [], "", " grp-b ", "unknown"):
            for paid in (False, True):
                with self.subTest(group=group, paid=paid):
                    self.assert_refused(paid_env(other(group=group, paid=paid)))

    def test_garbled_subscription_blocks_only_its_groups_paid_fallback(self):
        self.assert_refused(paid_env(third_sub(account="BAD")))
        for bad in (third_sub(account="BAD"), other(account="BAD"), None):
            with self.subTest(row=bad):
                config, snapshot = paid_env(sub_state="enough")
                config["routing"]["paid_accounts"]["grp-b"] = ["acct-bp1"]
                snapshot["accounts"].append(bad)
                self.assertEqual(self.pick((config, snapshot))["account"], "acct-s2")

    def test_unreadable_subscription_cannot_route_using_its_other_windows(self):
        config, snapshot = paid_env(other("BAD"), sub_state="enough")
        sub = snapshot["accounts"][1]
        sub["windows"]["30d"] = -1
        self.assertIsNone(parse_accounts([sub], config["routing"], config["lanes"], readings_map=config["readings_map"]))
        self.assert_refused((config, snapshot))

    def test_group_missing_from_map_keeps_its_subscription_and_paid_rules(self):
        config, snapshot = paid_env(other("BAD"), sub_state="enough")
        del config["routing"]["groups"]["grp-a"]
        self.assertEqual(self.pick((config, snapshot))["account"], "acct-s2")
        snapshot["accounts"][1].update(state="exhausted", windows=dict(SUB))
        self.assert_refused((config, snapshot))

    def test_garbled_twin_closes_the_account_it_spells(self):
        config, snapshot = paid_env(other(" acct-o1 "), other())
        config["routing"]["ratings"] = [rating("rate-b", task_type="implement", agent="agent-b", family="google",
                                               group="grp-b", model="model-m1")]
        result = self.pick((config, snapshot))
        self.assertIsNone(result["placement"], result)
        self.assertIn({"cand": "lane-other/model-m1/acct-o1", "reason": "invalid_account"}, result["excluded"])


class WeeklyBandTests(_IsolatedEnvMixin, unittest.TestCase):
    MAP = {"lanes": {"lane-x": {"required_windows": ["cursor_models"]},
                     "lane-y": {"required_windows": ["5h", "30d"]}}, "providers": {}, "valid": True}

    def band(self, windows, name="lane-x", **extra):
        return _weekly_band(dict({"lane": name, "paid": False, "windows": windows}, **extra), self.MAP)

    def test_own_window_ranks_like_7d(self):
        for value in (60, 20, 19, 10, 0):
            with self.subTest(value=value):
                self.assertEqual(self.band({"cursor_models": value}), self.band({"7d": value}))
        self.assertEqual(self.band({"cursor_models": 60}), (False, False))
        self.assertEqual(self.band({"cursor_models": 10}), (True, False))

    def test_lowest_of_several_and_all_must_be_readable(self):
        self.assertEqual(self.band({"5h": 90, "30d": 10}, "lane-y"), (True, False))
        self.assertEqual(self.band({"5h": 90, "30d": 60}, "lane-y"), (False, False))
        self.assertEqual(self.band({"5h": 90}, "lane-y"), (True, True))

    def test_as_before_without_any_window_with_7d_or_paid(self):
        for windows in ({}, None, {"5h": 60}, {"cursor_models": -1}):
            self.assertEqual(self.band(windows), (True, True))
        self.assertEqual(self.band({"cursor_models": 60}, "lane-z"), (True, True))
        self.assertEqual(self.band({"cursor_models": 60}, paid=True), (True, True))
        self.assertEqual(self.band({"7d": 10, "cursor_models": 60}), (True, False))
        self.assertEqual(self.band({"7d": 60, "cursor_models": 10}), (False, False))
        self.assertEqual(_weekly_band({"lane": "lane-x", "paid": False, "windows": {"cursor_models": 60}}), (True, True))

    def test_route_ranks_by_the_lane_window(self):
        for value, winner in ((60, "acct-x"), (10, "acct-w")):
            with self.subTest(value=value):
                rows = [account("acct-x", lane="agent-x", family="xai", group="grp-x", windows={"cursor_models": value}),
                        account("acct-w", lane="agent-w", family="google", group="grp-w", windows={"5h": 30, "7d": 30})]
                ratings = [rating("r-x", task_type="implement", agent="agent-x", family="xai", group="grp-x",
                                  model="model-m1"),
                           rating("r-w", task_type="implement", agent="agent-w", family="google", group="grp-w",
                                  model="model-m1", priority=1)]
                config, snapshot = build_env(
                    ratings, [lane("lane-x", agent="agent-x"), lane("lane-w", agent="agent-w")], rows,
                    readings_map={"lanes": {"agent-x": {"required_windows": ["cursor_models"]},
                                            "agent-w": {"required_windows": ["5h", "7d"]}},
                                  "providers": {}, "valid": True})
                self.assertEqual(route(make_node(), config, snapshot, ROUTE_NOW)["account"], winner)


if __name__ == "__main__":
    unittest.main()
