"""Sprint-9 paid fallback fix-forward: a dropped row's own group text never narrows the paid closure.

Synthetic data only. Rows in the capacity summary are not trusted to name their own group: a dropped row
whose group text is not a configured group closes the group its lane maps to in the readings map, or every
paid group when the lane cannot be shown to sit outside every paid group's subscription set.
"""

from __future__ import annotations

import copy
import unittest

from tests._helpers_route import make_account, make_node
from tests.test_s9_paid_row_drop import (
    BOB_LAUNCH, NOW, SUMMARY_B, SUMMARY_C, _env, _partition, _reasons, _snapshot, _summary,
)
from workro.route import DroppedReading, paid_closed_groups, partition_accounts, route

PAID_REFUSED = "subscription_not_exhausted"
WINDOW_VARIANTS = ({"5h": 90, "7d": 90}, {"5h": None, "7d": None})


def _stray_codex(windows, group="unknown", family="openai", account="acct-o9"):
    """An openai subscription row for an account outside group_members, naming a group of its own."""
    return make_account(account, lane="codex", family=family, group=group, state="enough", windows=dict(windows))


def _route(accounts, wide=True, readings_map=None):
    config, _unused = _env(accounts, wide)
    if readings_map is not None:
        config["readings_map"] = readings_map
    snapshot = {"taken_at": NOW, "accounts": accounts, "key_allow": [], "local": {"state": "enough"}}
    return config, route(make_node(), config, snapshot, NOW)


def _closure(config, accounts):
    result = partition_accounts(accounts, config["routing"], config["lanes"], now=NOW,
                                readings_map=config["readings_map"])
    return result, paid_closed_groups(*result)


def _fixture_c_with_x9():
    """Wide fixture C plus a positive-balance xai paid row: on the unedited config route() picks xai-paid."""
    return _snapshot(_summary(SUMMARY_C), wide=True)["accounts"] + [
        make_account("acct-x9", lane="xai-paid", family="xai", group="xai", paid=True, windows={"balance": 50.0})]


def _map_without(config, lane, key=None):
    readings_map = copy.deepcopy(config["readings_map"])
    if key is None:
        del readings_map["lanes"][lane]
    else:
        del readings_map["lanes"][lane][key]
    return readings_map


def _assert_no_paid(case, res, account="acct-b1"):
    case.assertNotEqual(res.get("paid"), True, res)
    case.assertNotEqual(res.get("lane_id"), "bob-paid", res)
    case.assertNotEqual(res.get("lane_id"), "xai-paid", res)
    case.assertIn(PAID_REFUSED, _reasons(res, account), res)


class PaidClosureTests(unittest.TestCase):
    def setUp(self):
        self.base_b = _snapshot(_summary(SUMMARY_B), wide=True)["accounts"]

    def test_c1_unknown_group_codex_row_refuses_paid(self):
        # Without the stray row the wide fixture B routes paid bob (tests/test_s9_paid_row_drop.py f1).
        _config, res = _route(copy.deepcopy(self.base_b))
        self.assertEqual((res.get("lane_id"), res.get("paid")), ("bob-paid", True), res)
        for windows in WINDOW_VARIANTS:
            with self.subTest(windows=windows):
                accounts = copy.deepcopy(self.base_b) + [_stray_codex(windows)]
                config, res = _route(accounts)
                self.assertNotEqual((res.get("lane_id"), res.get("paid")), ("bob-paid", True), res)
                _assert_no_paid(self, res)
                (_kept, dropped), (groups, close_all) = _closure(config, accounts)
                stray = [item for item in dropped if item.account == "acct-o9"]
                self.assertEqual([(item.lane, item.reason) for item in stray], [("codex", "group_unmapped")])
                self.assertTrue(close_all or "openai" in groups, (groups, close_all))

    def test_c2_configured_wrong_group_text_closes_lane_group(self):
        for windows in WINDOW_VARIANTS:
            with self.subTest(windows=windows):
                accounts = copy.deepcopy(self.base_b) + [_stray_codex(windows, group="Gemini Models")]
                config, res = _route(accounts)
                (_kept, dropped), (groups, close_all) = _closure(config, accounts)
                stray = next(item for item in dropped if item.account == "acct-o9")
                self.assertEqual(stray.group, "Gemini Models")
                self.assertIn("openai", groups)
                self.assertIn("Gemini Models", groups)
                self.assertFalse(close_all)
                _assert_no_paid(self, res)

    def test_c3_missing_or_invalid_lane_entry_closes_every_paid_group(self):
        config, _unused = _env(self.base_b, True)
        missing = copy.deepcopy(config["readings_map"])
        del missing["lanes"]["codex"]
        invalid_type = copy.deepcopy(config["readings_map"])
        invalid_type["lanes"]["codex"] = dict(invalid_type["lanes"]["codex"], group=["openai"])
        unconfigured = copy.deepcopy(config["readings_map"])
        unconfigured["lanes"]["codex"] = dict(unconfigured["lanes"]["codex"], group="unknown")
        not_object = copy.deepcopy(config["readings_map"])
        not_object["lanes"]["codex"] = "openai"
        cases = {"missing": missing, "invalid_type": invalid_type, "unconfigured": unconfigured,
                 "not_object": not_object}
        for name, readings_map in cases.items():
            # Sanity: without the stray row the edited map still routes paid bob, so the closure is the row's.
            _config, res = _route(copy.deepcopy(self.base_b), readings_map=readings_map)
            if name in ("missing", "invalid_type", "unconfigured"):
                self.assertEqual((res.get("lane_id"), res.get("paid")), ("bob-paid", True), (name, res))
            for windows in WINDOW_VARIANTS:
                with self.subTest(entry=name, windows=windows):
                    accounts = copy.deepcopy(self.base_b) + [_stray_codex(windows)]
                    config, res = _route(accounts, readings_map=readings_map)
                    _parts, (_groups, close_all) = _closure(config, accounts)
                    self.assertTrue(close_all)
                    _assert_no_paid(self, res)

    def test_c3_configured_wrong_text_never_places_a_lane_without_valid_entry(self):
        config, _unused = _env(self.base_b, True)
        invalid_list = copy.deepcopy(config["readings_map"])
        invalid_list["lanes"]["codex"] = dict(invalid_list["lanes"]["codex"], group=["openai"])
        not_object = copy.deepcopy(config["readings_map"])
        not_object["lanes"]["codex"] = "openai"
        cases = {"missing": _map_without(config, "codex"), "no_group_key": _map_without(config, "codex", "group"),
                 "invalid_list": invalid_list, "not_object": not_object}
        for name, readings_map in cases.items():
            for windows in WINDOW_VARIANTS:
                with self.subTest(entry=name, windows=windows):
                    accounts = copy.deepcopy(self.base_b) + [_stray_codex(windows, group="Gemini Models")]
                    config, res = _route(accounts, readings_map=readings_map)
                    (_kept, dropped), (_groups, close_all) = _closure(config, accounts)
                    self.assertIn("acct-o9", {item.account for item in dropped})
                    self.assertTrue(close_all, name)
                    _assert_no_paid(self, res)

    def test_c3_missing_entry_closes_every_paid_group_on_fixture_c(self):
        accounts = _fixture_c_with_x9()
        config, _unused = _env(accounts, True)
        # Dropped acct-o2 names openai; with no codex entry its lane cannot be placed, so xai closes too.
        _config, res = _route(copy.deepcopy(accounts), readings_map=_map_without(config, "codex"))
        _assert_no_paid(self, res, account="acct-x9")
        # A grok row naming a configured non-xai group, with the grok entry's group key removed.
        rows = copy.deepcopy(accounts) + [make_account("acct-g9", lane="grok", family="xai", group="Gemini Models",
                                                       state="enough", windows={"7d": 90})]
        readings_map = _map_without(config, "grok", "group")
        config, res = _route(rows, readings_map=readings_map)
        config["readings_map"] = readings_map
        _parts, (_groups, close_all) = _closure(config, rows)
        self.assertTrue(close_all)
        _assert_no_paid(self, res, account="acct-x9")

    def test_c4_codex_row_with_unknown_text_closes_other_paid_groups(self):
        accounts = _fixture_c_with_x9()
        for windows in WINDOW_VARIANTS:
            with self.subTest(windows=windows):
                rows = copy.deepcopy(accounts) + [_stray_codex(windows)]
                config, res = _route(rows)
                _parts, (_groups, close_all) = _closure(config, rows)
                self.assertTrue(close_all)
                _assert_no_paid(self, res, account="acct-x9")

    def test_c4_other_paid_group_closes_for_its_subscription_lane(self):
        accounts = _snapshot(_summary(SUMMARY_C), wide=True)["accounts"] + [
            make_account("acct-x9", lane="xai-paid", family="xai", group="xai", paid=True,
                         windows={"balance": 50.0})]
        _config, res = _route(copy.deepcopy(accounts))
        self.assertEqual((res.get("lane_id"), res.get("account"), res.get("paid")), ("xai-paid", "acct-x9", True), res)
        for windows in ({"7d": 90}, {"7d": None}):
            with self.subTest(windows=windows):
                stray = make_account("acct-g9", lane="grok", family="xai", group="unknown", state="enough",
                                     windows=dict(windows))
                rows = copy.deepcopy(accounts) + [stray]
                config, res = _route(rows)
                (_kept, dropped), (groups, close_all) = _closure(config, rows)
                self.assertIn(("acct-g9", "group_unmapped"), {(item.account, item.reason) for item in dropped})
                self.assertTrue(close_all or "xai" in groups, (groups, close_all))
                _assert_no_paid(self, res, account="acct-x9")

    def test_c5_dropped_agy_rows_close_by_their_agy_group_only(self):
        for windows in WINDOW_VARIANTS:
            with self.subTest(windows=windows):
                bad = make_account("acct-a9", lane="agy", family="google", group="Gemini Models", state="enough",
                                   windows={"5h": "bad", "7d": 40})
                accounts = copy.deepcopy(self.base_b) + [bad]
                config, res = _route(accounts)
                _parts, (groups, close_all) = _closure(config, accounts)
                self.assertIn("Gemini Models", groups)
                self.assertFalse(close_all)
                self.assertFalse({"openai", "xai"} & groups, groups)
                self.assertEqual((res.get("lane_id"), res.get("paid")), ("bob-paid", True), res)
                stray = make_account("acct-a9", lane="agy", family="google", group="unknown", state="enough",
                                     windows=dict(windows))
                accounts = copy.deepcopy(self.base_b) + [stray]
                config, res = _route(accounts)
                _parts, (_groups, close_all) = _closure(config, accounts)
                self.assertTrue(close_all)
                _assert_no_paid(self, res)

    def test_c5_agy_two_group_account_is_not_a_dropped_duplicate(self):
        for wide in (False, True):
            with self.subTest(wide=wide):
                accounts = _snapshot(_summary(SUMMARY_B), wide=wide)["accounts"]
                agy = [row for row in accounts if row["account"] == "acct-a1"]
                self.assertEqual(sorted(row["group"] for row in agy), ["Claude and GPT models", "Gemini Models"])
                kept, dropped = _partition(accounts, wide=wide)
                self.assertEqual([item.group for item in kept if item.account == "acct-a1"],
                                 [row["group"] for row in agy])
                self.assertNotIn("acct-a1", {item.account for item in dropped})
                self.assertNotIn("account_duplicate", {item.reason for item in dropped})
                _config, res = _route(accounts, wide=wide)
                self.assertEqual((res.get("lane_id"), res.get("account"), res.get("paid")),
                                 ("bob-paid", "acct-b1", True), res)
                self.assertEqual(res.get("launch_model"), BOB_LAUNCH)

    def test_c6_cursor_rows_dropped_for_any_reason_keep_paid_open(self):
        # cursor is read by no routing lane, so its rows can only be dropped (group_unmapped or lane_unmapped).
        # Rows with an empty identity or a non-string group stop route() as readings_invalid before this point.
        variants = {
            "group_unmapped": make_account("acct-c8", lane="cursor", family="cursor", group="unknown",
                                           windows={"5h": 90, "7d": 90}),
            "group_unmapped_null_windows": make_account("acct-c8", lane="cursor", family="cursor", group="unknown",
                                                        windows={"5h": None, "7d": None}),
            "lane_unmapped": make_account("acct-c8", lane="cursor", family="google", group="Gemini Models",
                                          windows={"5h": 90, "7d": 90}),
            "lane_unmapped_null_windows": make_account("acct-c8", lane="cursor", family="anthropic",
                                                       group="Claude and GPT models",
                                                       windows={"5h": None, "7d": None}),
            "lane_unmapped_openai_text": make_account("acct-c8", lane="cursor", family="openai", group="openai",
                                                      windows={"5h": 90, "7d": 90}),
        }
        for wide in (False, True):
            base = _snapshot(_summary(SUMMARY_B), wide=wide)["accounts"]
            for reason, row in variants.items():
                with self.subTest(wide=wide, reason=reason):
                    accounts = copy.deepcopy(base) + [copy.deepcopy(row)]
                    config, res = _route(accounts, wide=wide)
                    (_kept, dropped), (groups, close_all) = _closure(config, accounts)
                    self.assertEqual(dropped[-1].lane, "cursor")
                    self.assertEqual(dropped[-1].reason, reason.replace("_null_windows", "").replace("_openai_text", ""))
                    self.assertFalse(close_all)
                    self.assertNotIn("openai", groups)
                    self.assertEqual((res.get("lane_id"), res.get("account"), res.get("paid")),
                                     ("bob-paid", "acct-b1", True), res)


    def test_hand_built_dropped_reading_fails_closed_as_before(self):
        self.assertEqual(paid_closed_groups((), (DroppedReading(0, "codex", "acct-o9", "openai", "windows_invalid"),)),
                         (frozenset({"openai"}), False))
        self.assertEqual(paid_closed_groups((), (DroppedReading(0, None, None, None, "not_object"),)),
                         (frozenset(), True))

    def test_dropped_reading_stays_out_of_the_route_result(self):
        accounts = copy.deepcopy(self.base_b) + [_stray_codex(WINDOW_VARIANTS[0])]
        _config, res = _route(accounts)
        self.assertNotIn("acct-o9", repr(res))


    def test_c7_dropped_paid_row_on_a_fed_lane_without_entry_closes_every_paid_group(self):
        accounts = _fixture_c_with_x9()
        for row in accounts:
            if row["account"] == "acct-o1":
                row["lane"] = "openai"
            elif row["account"] == "acct-p2":
                row["group"] = ""
        config, res = _route(copy.deepcopy(accounts))
        (kept, dropped), (_groups, close_all) = _closure(config, accounts)
        self.assertIn(("openai", "acct-o1", "openai", False, "exhausted"),
                      {(item.lane, item.account, item.group, item.paid, item.state) for item in kept})
        self.assertIn(("openai", "acct-p2", "group_unmapped"), {(item.lane, item.account, item.reason) for item in dropped})
        self.assertNotIn("openai", config["readings_map"]["lanes"])
        self.assertTrue(close_all)
        self.assertNotEqual((res.get("lane_id"), res.get("paid")), ("xai-paid", True), res)
        _assert_no_paid(self, res, account="acct-x9")

    def test_c8_identity_invalid_row_with_empty_or_padded_lane_fails_closed(self):
        config, _unused = _env(self.base_b, True)
        for lane in ("", "   ", " codex", "codex ", " cursor "):
            with self.subTest(lane=lane):
                row = make_account("acct-o9", lane=lane, family="openai", group="openai", state="enough",
                                   windows={"5h": 90, "7d": 90})
                accounts = copy.deepcopy(self.base_b) + [row]
                (_kept, dropped), (_groups, close_all) = _closure(config, accounts)
                self.assertEqual((dropped[-1].lane, dropped[-1].reason), (lane, "identity_invalid"))
                self.assertIsNot(dropped[-1].close_all, False)
                self.assertTrue(close_all)

    def test_c9_agy_exception_needs_a_valid_or_omitted_agy_entry(self):
        config, _unused = _env(self.base_b, True)
        self.assertNotIn("agy", config["readings_map"]["lanes"])
        bad = make_account("acct-a9", lane="agy", family="google", group="Gemini Models", state="enough",
                           windows={"5h": "bad", "7d": 40})
        accounts = copy.deepcopy(self.base_b) + [bad]
        valid = copy.deepcopy(config["readings_map"])
        valid["lanes"]["agy"] = {"family": "google", "required_windows": ["5h", "7d"]}
        # Omitted or valid (no group of its own): the agy row closes only its agy group.
        for name, readings_map in (("omitted", config["readings_map"]), ("valid", valid)):
            with self.subTest(entry=name):
                cfg = dict(config, readings_map=readings_map)
                _parts, (groups, close_all) = _closure(cfg, accounts)
                self.assertEqual((groups & {"Gemini Models", "openai", "xai"}, close_all),
                                 ({"Gemini Models"}, False))
                _cfg, res = _route(copy.deepcopy(accounts), readings_map=readings_map)
                self.assertEqual((res.get("lane_id"), res.get("paid")), ("bob-paid", True), res)
        invalid = {"not_object": "Gemini Models", "list": ["Gemini Models"], "none": None,
                   "group_unconfigured": {"group": "unknown"}, "group_not_str": {"group": ["Gemini Models"]},
                   "group_empty": {"group": ""}, "family_bad": {"family": "nope"}}
        for name, entry in invalid.items():
            with self.subTest(entry=name):
                readings_map = copy.deepcopy(config["readings_map"])
                readings_map["lanes"]["agy"] = entry
                cfg = dict(config, readings_map=readings_map)
                _parts, (_groups, close_all) = _closure(cfg, accounts)
                self.assertTrue(close_all)


if __name__ == "__main__":
    unittest.main()
