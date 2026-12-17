"""Sprint-9 paid fallback, task 1: parse_accounts drops invalid rows one by one (synthetic data only).

Capacity summaries B and C are fed through readings.snapshot with a capacity script that prints the file.
A row that fails validation is dropped on its own with a reason; fail-closed stays inside the paid group.
"""

from __future__ import annotations

import copy
import json
import os
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests import config_test_dir
from tests._helpers_readings_boundary import ps_runner
from tests._helpers_route import build_env, make_account, make_lane, make_node, make_rating
from workro import readings
from workro.route import AccountReading, paid_closed_groups, parse_accounts, partition_accounts, route

SRC_ROUTE_DIR = Path(__file__).resolve().parent.parent / "src" / "workro"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
SUMMARY_B = FIXTURES / "s9_paid_summary_b.txt"
SUMMARY_C = FIXTURES / "s9_paid_summary_c.txt"
NOW_DT = datetime(2026, 12, 17, 19, 32, 0, tzinfo=timezone.utc)
NOW = "2026-12-17T19:32:00Z"
LIMITS = {"freshness_s": 600, "local_workers": [2, 3], "external_procs": 12}
READINGS_MAP_DOC = {
    "lanes": {"codex": {"group": "openai", "required_windows": ["5h", "7d"]}},
    "providers": {
        "bob": {"lane": "openai", "family": "openai", "group": "openai", "paid": True,
                "required_windows": ["balance"]},
    },
}
GROUPS = {"openai": ["openai"], "Gemini Models": ["google"], "Claude and GPT models": ["anthropic"]}
MEMBERS = {"openai": ["acct-o1", "acct-o3", "acct-o4", "acct-o5"]}
PAID_ACCOUNTS = {"openai": ["acct-b1"]}
ACCOUNT_WINDOWS = {
    "subscription": {"required": ["5h", "7d"], "optional": []},
    "paid": {"required": ["balance"], "optional": []},
}
BOB_LAUNCH = "bob/prov-a/model-m1"
B_KEPT = ("acct-o1", "acct-o3", "acct-o4", "acct-o5", "acct-b1", "acct-b2", "acct-a1", "acct-a1")
B_DROPPED = {
    "acct-c1": "group_unmapped", "acct-g1": "group_unmapped", "acct-p1": "group_unmapped",
    "acct-p2": "group_unmapped", "acct-p3": "group_unmapped", "acct-p4": "group_unmapped",
    "acct-p5": "group_unmapped", "acct-p6": "group_unmapped", "acct-k1": "group_unmapped",
}
# Wider synthetic config: the grok and claude subscription rows map to their own groups, so on fixture C the
# only failing rows are the six unmapped balance rows, the cursor null-window row and the expired acct-o2.
READINGS_MAP_WIDE = dict(READINGS_MAP_DOC, lanes=dict(
    READINGS_MAP_DOC["lanes"],
    grok={"group": "xai", "family": "xai", "required_windows": ["7d"]},
    claude={"group": "claude-sub", "family": "anthropic", "required_windows": ["7d"]},
))
GROUPS_WIDE = dict(GROUPS, xai=["xai"], **{"claude-sub": ["anthropic"]})
MEMBERS_WIDE = dict(MEMBERS, xai=["acct-g1"])
PAID_ACCOUNTS_WIDE = dict(PAID_ACCOUNTS, xai=["acct-x9"])
C_KEPT_WIDE = ("acct-g1", "acct-o1", "acct-o3", "acct-o4", "acct-o5", "acct-b1", "acct-b2",
               "acct-a1", "acct-a1", "acct-k1")
C_DROPPED_WIDE = {
    "acct-c1": "group_unmapped", "acct-o2": "windows_invalid",
    "acct-p1": "group_unmapped", "acct-p2": "group_unmapped", "acct-p3": "group_unmapped",
    "acct-p4": "group_unmapped", "acct-p5": "group_unmapped", "acct-p6": "group_unmapped",
}
C_KEPT = ("acct-o1", "acct-o3", "acct-o4", "acct-o5", "acct-b1", "acct-b2", "acct-a1", "acct-a1")
O1_LINE = "codex    acct-o1 5 hours 0% · 7 days 0%                   暂停     12-17T22:31Z      实测/remote\n"
O3_LINE = "codex    acct-o3 5 hours 0% · 7 days 0%                   暂停     12-17T22:31Z      实测/remote\n"


def _summary(path, replace=None):
    text = path.read_text(encoding="utf-8")
    if replace is not None:
        old, new = replace
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    return text


def _snapshot(text, *, exit_code=0, wide=False):
    """Run readings.snapshot with a capacity script that prints the summary text."""
    with config_test_dir() as tmp:
        root = Path(os.path.realpath(tmp))
        doc = READINGS_MAP_WIDE if wide else READINGS_MAP_DOC
        (root / "readings-map.json").write_text(json.dumps(doc), encoding="utf-8")
        (root / "limits.json").write_text(json.dumps(LIMITS), encoding="utf-8")
        (root / "summary.txt").write_text(text, encoding="utf-8")
        script = root / "capacity.sh"
        script.write_text('#!/bin/sh\ncat "%s"\nexit %d\n' % (root / "summary.txt", exit_code), encoding="utf-8")
        script.chmod(0o755)
        inner = ps_runner()

        def run(argv, timeout=None, env=None):
            if argv and argv[0] == "bash":
                return readings._default_run_cmd(argv, timeout, env)
            return inner(argv, timeout=timeout, env=env)

        env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(root), "WORKRO_CONFIG_DIR": str(root)}
        with patch.dict(os.environ, env, clear=True):
            return readings.snapshot(now=NOW_DT, limits_path=root / "limits.json",
                                     capacity_script=str(script), run_cmd=run)


def _lanes(wide=False):
    bob = make_lane("bob-paid", agent="codex", account_lane="openai", priority=1)
    bob["launch_model"] = BOB_LAUNCH
    lanes = [
        make_lane("codex-local", agent="codex", account_lane="codex", priority=0),
        bob,
        make_lane("agy-local", agent="agy", account_lane="agy", priority=2),
    ]
    if wide:
        lanes += [
            make_lane("grok-local", agent="grok", account_lane="grok", priority=0),
            make_lane("xai-paid", agent="grok", account_lane="xai-paid", priority=1),
            make_lane("claude-local", agent="claude", account_lane="claude", priority=3),
        ]
    return lanes


def _env(accounts, wide=False):
    ratings = [make_rating("rate-codex", agent="codex", family="openai", group="openai")]
    if wide:
        ratings.append(make_rating("rate-grok", agent="grok", family="xai", group="xai"))
    config, snapshot = build_env(
        ratings, _lanes(wide), accounts, groups=copy.deepcopy(GROUPS_WIDE if wide else GROUPS),
        group_members=copy.deepcopy(MEMBERS_WIDE if wide else MEMBERS),
        paid_accounts=copy.deepcopy(PAID_ACCOUNTS_WIDE if wide else PAID_ACCOUNTS),
        account_windows=copy.deepcopy(ACCOUNT_WINDOWS),
        readings_map=dict(copy.deepcopy(READINGS_MAP_WIDE if wide else READINGS_MAP_DOC), valid=True),
    )
    return config, snapshot


def _run(snap, wide=False):
    config, _unused = _env(snap["accounts"], wide)
    snapshot = {key: snap[key] for key in ("taken_at", "accounts", "key_allow", "local")}
    return config, route(make_node(), config, snapshot, NOW)


def _partition(accounts, wide=False):
    config, _unused = _env(accounts, wide)
    return partition_accounts(accounts, config["routing"], config["lanes"], now=NOW,
                              readings_map=config["readings_map"])


def _parse(accounts):
    config, _unused = _env(accounts)
    return parse_accounts(accounts, config["routing"], config["lanes"], now=NOW,
                          readings_map=config["readings_map"])


def _reasons(result, account):
    return [row["reason"] for row in result.get("excluded", ()) if row["cand"].endswith("/" + account)]


class PaidRowDropTests(unittest.TestCase):
    def test_p1_fixture_b_drops_bad_rows_and_routes_paid_bob(self):
        snap = _snapshot(_summary(SUMMARY_B))
        parsed = _parse(snap["accounts"])
        self.assertIsNotNone(parsed)
        self.assertEqual(tuple(item.account for item in parsed), B_KEPT)
        kept, dropped = _partition(snap["accounts"])
        self.assertEqual(kept, parsed)
        self.assertEqual({item.account: item.reason for item in dropped}, B_DROPPED)
        self.assertEqual(len(dropped), len(B_DROPPED))
        self.assertTrue(all(item.group == "unknown" for item in dropped))
        cursor = next(row for row in snap["accounts"] if row["account"] == "acct-c1")
        self.assertEqual(cursor["windows"], {"5h": None, "7d": None})

        _config, res = _run(snap)
        self.assertEqual((res.get("lane_id"), res.get("account")), ("bob-paid", "acct-b1"), res)
        self.assertEqual(res.get("group"), "openai")
        self.assertIs(res.get("paid"), True)
        self.assertEqual(res.get("launch_model"), BOB_LAUNCH)

    def test_p2_fixture_c_expired_row_keeps_paid_refused(self):
        snap = _snapshot(_summary(SUMMARY_C))
        expired = next(row for row in snap["accounts"] if row["account"] == "acct-o2")
        self.assertEqual((expired["group"], expired["state"]), ("openai", "unknown"))
        self.assertIsNone(_parse(snap["accounts"]))
        kept, dropped = _partition(snap["accounts"])
        self.assertIn(("acct-o2", "openai", "windows_invalid"),
                      {(item.account, item.group, item.reason) for item in dropped})
        self.assertIn("acct-b1", {item.account for item in kept})
        _config, res = _run(snap)
        self.assertNotEqual(res.get("paid"), True, res)
        self.assertNotEqual(res.get("lane_id"), "bob-paid", res)
        self.assertIn("subscription_not_exhausted", _reasons(res, "acct-b1"))

    def test_p3_one_openai_subscription_enough_refuses_paid(self):
        enough = O1_LINE.replace("5 hours 0% · 7 days 0%", "5 hours 80% · 7 days 70%").replace("暂停", "可用")
        snap = _snapshot(_summary(SUMMARY_B, (O1_LINE, enough)))
        _config, res = _run(snap)
        self.assertEqual((res.get("lane_id"), res.get("account")), ("codex-local", "acct-o1"), res)
        self.assertIs(res.get("paid"), False)
        self.assertIn("subscription_not_exhausted", _reasons(res, "acct-b1"))

    def test_p4_bad_rows_of_other_groups_drop_one_by_one(self):
        base = _snapshot(_summary(SUMMARY_B))["accounts"]
        base_kept, base_dropped = _partition(base)
        extra = [
            make_account("acct-x1", lane="agy", family="google", group="Gemini Models", state="enough",
                         windows={"5h": "bad", "7d": 40}),
            make_account("acct-x2", lane="agy", family="anthropic", group="Claude and GPT models",
                         state="enough", windows={}),
            make_account("acct-x3", lane="grok", family="xai", group="unknown", state="enough",
                         windows={"5h": None, "7d": None}),
        ]
        rows = base[:3] + extra[:1] + base[3:9] + extra[1:] + base[9:]
        kept, dropped = _partition(rows)
        self.assertEqual(kept, base_kept)
        self.assertEqual(len(dropped), len(base_dropped) + 3)
        self.assertEqual({(item.account, item.group, item.reason) for item in dropped} - set(
            (item.account, item.group, item.reason) for item in base_dropped),
            {("acct-x1", "Gemini Models", "windows_invalid"),
             ("acct-x2", "Claude and GPT models", "windows_invalid"),
             ("acct-x3", "unknown", "group_unmapped")})
        for group in GROUPS:
            self.assertEqual([item for item in kept if item.group == group],
                             [item for item in base_kept if item.group == group])
        config, _unused = _env(rows)
        res = route(make_node(), config, {"taken_at": NOW, "accounts": rows, "key_allow": [],
                                          "local": {"state": "enough"}}, NOW)
        self.assertEqual((res.get("lane_id"), res.get("account"), res.get("paid")), ("bob-paid", "acct-b1", True), res)

    def test_p5_malformed_openai_row_keeps_paid_refused(self):
        bad = O3_LINE.replace("5 hours 0%", "5 hours ?%")
        snap = _snapshot(_summary(SUMMARY_B, (O3_LINE, bad)))
        malformed = next(row for row in snap["accounts"] if row["account"] == "acct-o3")
        self.assertIsNone(malformed["windows"]["5h"])
        kept, dropped = _partition(snap["accounts"])
        self.assertIn(("acct-o3", "openai", "windows_invalid"),
                      {(item.account, item.group, item.reason) for item in dropped})
        self.assertNotIn("acct-b1", {item.account for item in dropped})
        self.assertIn("acct-b1", {item.account for item in kept if item.paid and item.group == "openai"})
        self.assertIn("openai", paid_closed_groups(kept, dropped)[0])
        self.assertIsNone(_parse(snap["accounts"]))
        _config, res = _run(snap)
        self.assertNotEqual(res.get("paid"), True, res)
        self.assertIn("subscription_not_exhausted", _reasons(res, "acct-b1"))

    def test_p6_capacity_outage_with_every_row_unknown_refuses_paid(self):
        snap = _snapshot(_summary(SUMMARY_B), exit_code=1)
        self.assertTrue(snap["accounts"])
        self.assertTrue(all(row["state"] == "unknown" for row in snap["accounts"]))
        kept, _dropped = _partition(snap["accounts"])
        self.assertTrue(all(item.state == "unknown" for item in kept))
        _config, res = _run(snap)
        self.assertNotEqual(res.get("paid"), True, res)
        self.assertNotEqual(res.get("lane_id"), "bob-paid", res)
        self.assertTrue(_reasons(res, "acct-b1") or any(
            row["cand"].startswith("bob-paid/") for row in res.get("excluded", ())), res)

    def test_p7_all_valid_rows_match_base_output(self):
        rows = [
            make_account("acct-o1", lane="codex", family="openai", group="openai", state="exhausted",
                         windows={"5h": 0, "7d": 0}),
            make_account("acct-o3", lane="codex", family="openai", group="openai", state="enough",
                         windows={"7d": 70, "5h": 80}),
            make_account("acct-b1", lane="openai", family="openai", group="openai", paid=True,
                         windows={"balance": 236.33}),
            make_account("acct-a1", lane="agy", family="google", group="Gemini Models",
                         windows={"5h": 93, "7d": 43}),
            make_account("acct-a1", lane="agy", family="anthropic", group="Claude and GPT models",
                         state="exhausted", windows={"5h": 100, "7d": 8}),
        ]
        expected = (
            AccountReading("codex", "acct-o1", "openai", "openai", False, "exhausted", (("5h", 0), ("7d", 0))),
            AccountReading("codex", "acct-o3", "openai", "openai", False, "enough", (("5h", 80), ("7d", 70))),
            AccountReading("openai", "acct-b1", "openai", "openai", True, "enough", (("balance", 236.33),)),
            AccountReading("agy", "acct-a1", "google", "Gemini Models", False, "enough", (("5h", 93), ("7d", 43))),
            AccountReading("agy", "acct-a1", "anthropic", "Claude and GPT models", False, "exhausted",
                           (("5h", 100), ("7d", 8))),
        )
        self.assertEqual(_parse(rows), expected)
        self.assertEqual(_partition(rows), (expected, ()))

    def test_f1_fixture_c_partition_keeps_ten_and_drops_eight_with_reasons(self):
        snap = _snapshot(_summary(SUMMARY_C), wide=True)
        self.assertEqual(len(snap["accounts"]), 18)
        kept, dropped = _partition(snap["accounts"], wide=True)
        self.assertEqual(tuple(item.account for item in kept), C_KEPT_WIDE)
        self.assertEqual({item.account: item.reason for item in dropped}, C_DROPPED_WIDE)
        self.assertEqual(len(dropped), 8)
        self.assertEqual(sorted(item.index for item in dropped), [item.index for item in dropped])
        cursor = next(item for item in dropped if item.account == "acct-c1")
        self.assertEqual(cursor.lane, "cursor")
        self.assertEqual(next(row for row in snap["accounts"] if row["account"] == "acct-c1")["windows"],
                         {"5h": None, "7d": None})
        self.assertEqual(sum(1 for item in dropped if item.reason == "group_unmapped" and item.account != "acct-c1"), 6)
        self.assertEqual(next(item for item in dropped if item.account == "acct-o2").group, "openai")
        # parse_accounts keeps its round 1 all-or-nothing contract: a failed row of a configured group.
        config, _unused = _env(snap["accounts"], wide=True)
        self.assertIsNone(parse_accounts(snap["accounts"], config["routing"], config["lanes"], now=NOW,
                                         readings_map=config["readings_map"]))

    def test_f1_fixture_c_route_refuses_paid_only_for_openai(self):
        snap = _snapshot(_summary(SUMMARY_C), wide=True)
        _config, res = _run(snap, wide=True)
        self.assertNotEqual(res.get("paid"), True, res)
        self.assertNotEqual(res.get("lane_id"), "bob-paid", res)
        self.assertIn("subscription_not_exhausted", _reasons(res, "acct-b1"))
        # Another group keeps routing: xai subscriptions are exhausted and its paid account is chosen,
        # although the openai group has the unknown acct-o2.
        snap = dict(snap, accounts=snap["accounts"] + [
            make_account("acct-x9", lane="xai-paid", family="xai", group="xai", paid=True,
                         windows={"balance": 50.0})])
        kept, dropped = _partition(snap["accounts"], wide=True)
        self.assertEqual(tuple(item.account for item in kept), C_KEPT_WIDE + ("acct-x9",))
        self.assertEqual({item.account: item.reason for item in dropped}, C_DROPPED_WIDE)
        _config, res = _run(snap, wide=True)
        self.assertEqual((res.get("lane_id"), res.get("account"), res.get("group"), res.get("paid")),
                         ("xai-paid", "acct-x9", "xai", True), res)
        self.assertIn("subscription_not_exhausted", _reasons(res, "acct-b1"))
        self.assertIn("subscription_not_exhausted", _reasons(res, "acct-b2"))

    def test_f1_fixture_b_route_chooses_paid_bob(self):
        snap = _snapshot(_summary(SUMMARY_B), wide=True)
        kept, dropped = _partition(snap["accounts"], wide=True)
        self.assertFalse([item for item in dropped if item.group == "openai"])
        self.assertIn("acct-b1", {item.account for item in kept})
        _config, res = _run(snap, wide=True)
        self.assertEqual((res.get("lane_id"), res.get("account"), res.get("group"), res.get("paid")),
                         ("bob-paid", "acct-b1", "openai", True), res)

    def test_f1_no_paid_caller_uses_parse_accounts(self):
        calls = []
        for path in sorted(SRC_ROUTE_DIR.rglob("*.py")):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if "parse_accounts(" in line and not line.lstrip().startswith("def parse_accounts("):
                    calls.append((path.name, number, line.strip()))
        self.assertEqual(calls, [], calls)
        route_src = (SRC_ROUTE_DIR / "route.py").read_text(encoding="utf-8")
        self.assertEqual(route_src.count("partition_accounts(accounts, routing"), 1)

    def test_f2_failed_row_never_removes_valid_rows(self):
        snap = _snapshot(_summary(SUMMARY_C))
        kept, dropped = _partition(snap["accounts"])
        self.assertEqual(tuple(item.account for item in kept), C_KEPT)
        self.assertEqual([item.account for item in dropped if item.group in GROUPS], ["acct-o2"])
        self.assertTrue(all(item.group == "unknown" for item in dropped if item.account != "acct-o2"))
        _config, res = _run(snap)
        self.assertNotEqual(res.get("paid"), True, res)
        self.assertNotEqual(res.get("lane_id"), "bob-paid", res)
        self.assertIn("subscription_not_exhausted", _reasons(res, "acct-b1"))
        self.assertIn("subscription_not_exhausted", _reasons(res, "acct-b2"))


if __name__ == "__main__":
    unittest.main()
