"""OpenAI paid fallback when openai subscription seats read unknown, signed out or exhausted.

Synthetic fixtures only: neutral account, lane, key and model placeholders; no real data.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import unittest

from tests._helpers_route import (
    build_env,
    make_lane,
    make_node,
    make_rating,
    verified_writer,
)
from workro import readings
from workro.route import (
    may_choose_paid,
    parse_accounts,
    parse_paid_register,
    parse_windows_spec,
    route,
)

NOW_STR = "2026-12-09T12:00:00Z"
NOW_DT = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
SUMMARY_GEN_STR = "2026-12-09T11:55:00Z"
STALE_GEN_STR = "2026-12-09T11:40:00Z"
PAST_RESET_SHORT = "12-09T11:50Z"
FUTURE_RESET_SHORT = "12-09T14:00Z"

OPENAI_MODEL = "gpt-5.4"
ANTHROPIC_MODEL = "claude-sonnet-4-6"
GOOGLE_MODEL = "gemini-2.5-pro"
OPENAI_SUB_LAUNCH = "gw-sub/prov-a/gpt-5.4"
OPENAI_PAID_LAUNCH = "gw-paid/prov-a/gpt-5.4-high"
ANTHROPIC_PAID_LAUNCH = "gw-paid/prov-a/claude-sonnet-4-6-high"
GOOGLE_SUB_LAUNCH = "gw-sub/prov-a/gemini-2.5-pro"
GOOGLE_PAID_LAUNCH = "gw-paid/prov-a/gemini-2.5-pro-high"

OPENAI_SUBS = ("acct-s1", "acct-s2", "acct-s3", "acct-s4", "acct-s5")
OPENAI_PAID = "acct-p1"
ANTHROPIC_SUBS = ("acct-c1", "acct-c2")
ANTHROPIC_PAID = "acct-cp1"
GOOGLE_SUBS = ("acct-g1", "acct-g2")
GOOGLE_PAID = "acct-gp1"

ACCOUNT_WINDOWS = {
    "subscription": {"required": ["5h", "7d"], "optional": ["30d"]},
    "paid": {"required": ["balance"], "optional": []},
}

READINGS_MAP = {
    "lanes": {
        "codex": {"group": "openai", "family": "openai", "paid": False, "required_windows": ["5h", "7d"]},
        "openai": {"group": "openai", "family": "openai", "paid": True, "required_windows": ["balance"]},
        "claude": {"group": "anthropic", "family": "anthropic", "paid": False, "required_windows": ["5h", "7d"]},
        "anthropic": {"group": "anthropic", "family": "anthropic", "paid": True, "required_windows": ["balance"]},
    },
    "providers": {},
    "valid": True,
}

GOOGLE_READINGS_MAP = {
    "lanes": {
        **READINGS_MAP["lanes"],
        "google-sub": {"group": "google", "family": "google", "paid": False, "required_windows": ["5h", "7d"]},
        "gemini": {"group": "google", "family": "google", "paid": True, "required_windows": ["balance"]},
    },
    "providers": {
        "google-sub": {"lane": "google-sub", "group": "google", "family": "google", "paid": False},
    },
    "valid": True,
}


def _summary_text(rows, *, generated_at=SUMMARY_GEN_STR):
    header = (
        f"实时余量（阈值 10%，生成于 {generated_at}）\n"
        "通道       账户      关键窗口剩余                                   状态     重置/恢复             来源\n"
    )
    return header + "".join(rows)


def _parse_summary(rows, *, generated_at=SUMMARY_GEN_STR, now=NOW_DT, readings_map=READINGS_MAP):
    return readings.parse_capacity_summary(
        _summary_text(rows, generated_at=generated_at),
        now=now,
        freshness_s=600,
        readings_map=copy.deepcopy(readings_map),
    )


def _openai_env(accounts, *, task_type="implement", taken_at=SUMMARY_GEN_STR,
                paid_accounts=None, key_allow=None, group_members=None):
    rating = make_rating(
        f"{task_type}-codex",
        task_type=task_type,
        agent="codex",
        family="openai",
        group="openai",
        model=OPENAI_MODEL,
        effort="high",
        priority=0,
        source="owner line",
    )
    rating["launch_model"] = OPENAI_SUB_LAUNCH
    lanes = [
        make_lane("codex-local", agent="codex", account_lane="codex", priority=0, key="key-gw"),
        make_lane("openai-paid-local", agent="codex", account_lane="openai", priority=1, key="key-gw"),
    ]
    lanes[1]["launch_model"] = OPENAI_PAID_LAUNCH
    if key_allow is None:
        key_allow = [
            {"key": "key-gw", "account": acct, "model": OPENAI_MODEL, "allowed": True}
            for acct in (*OPENAI_SUBS, OPENAI_PAID)
        ]
    config, snapshot = build_env(
        [rating],
        lanes,
        accounts,
        groups={"openai": ["openai"], "anthropic": ["anthropic"]},
        group_members=(
            group_members
            if group_members is not None
            else {"openai": list(OPENAI_SUBS), "anthropic": list(ANTHROPIC_SUBS)}
        ),
        paid_accounts={"openai": [OPENAI_PAID]} if paid_accounts is None else paid_accounts,
        account_windows=copy.deepcopy(ACCOUNT_WINDOWS),
        key_allow=key_allow,
        taken_at=taken_at,
        readings_map=copy.deepcopy(READINGS_MAP),
    )
    node = make_node(
        f"node-{task_type}",
        task_type=task_type,
        writer=verified_writer("anthropic") if task_type == "review" else None,
    )
    return node, config, snapshot


def _anthropic_env(accounts, *, task_type="review"):
    rating = make_rating(
        f"{task_type}-claude",
        task_type=task_type,
        agent="claude",
        family="anthropic",
        group="anthropic",
        model=ANTHROPIC_MODEL,
        effort="high",
        priority=0,
        source="owner line",
    )
    lanes = [
        make_lane("claude-local", agent="claude", account_lane="claude", priority=0, key="key-gw"),
        make_lane("anthropic-paid-local", agent="claude", account_lane="anthropic", priority=1, key="key-gw"),
    ]
    lanes[1]["launch_model"] = ANTHROPIC_PAID_LAUNCH
    key_allow = [
        {"key": "key-gw", "account": acct, "model": ANTHROPIC_MODEL, "allowed": True}
        for acct in (*ANTHROPIC_SUBS, ANTHROPIC_PAID)
    ]
    config, snapshot = build_env(
        [rating],
        lanes,
        accounts,
        groups={"openai": ["openai"], "anthropic": ["anthropic"]},
        group_members={"openai": list(OPENAI_SUBS), "anthropic": list(ANTHROPIC_SUBS)},
        paid_accounts={"anthropic": [ANTHROPIC_PAID]},
        account_windows=copy.deepcopy(ACCOUNT_WINDOWS),
        key_allow=key_allow,
        taken_at=SUMMARY_GEN_STR,
        readings_map=copy.deepcopy(READINGS_MAP),
    )
    node = make_node(
        f"node-ant-{task_type}",
        task_type=task_type,
        writer=verified_writer("openai") if task_type == "review" else None,
    )
    return node, config, snapshot


def _google_env(accounts, *, task_type="implement"):
    rating = make_rating(
        f"{task_type}-google",
        task_type=task_type,
        agent="agy",
        family="google",
        group="google",
        model=GOOGLE_MODEL,
        effort="high",
        priority=0,
        source="owner line",
    )
    rating["launch_model"] = GOOGLE_SUB_LAUNCH
    lanes = [
        make_lane("google-sub-local", agent="agy", account_lane="google-sub", priority=0, key="key-gw"),
        make_lane("google-paid-local", agent="agy", account_lane="gemini", priority=1, key="key-gw"),
    ]
    lanes[1]["launch_model"] = GOOGLE_PAID_LAUNCH
    key_allow = [
        {"key": "key-gw", "account": acct, "model": GOOGLE_MODEL, "allowed": True}
        for acct in (*GOOGLE_SUBS, GOOGLE_PAID)
    ]
    config, snapshot = build_env(
        [rating],
        lanes,
        accounts,
        groups={"openai": ["openai"], "anthropic": ["anthropic"], "google": ["google"]},
        group_members={
            "openai": list(OPENAI_SUBS),
            "anthropic": list(ANTHROPIC_SUBS),
            "google": list(GOOGLE_SUBS),
        },
        paid_accounts={"google": [GOOGLE_PAID]},
        account_windows=copy.deepcopy(ACCOUNT_WINDOWS),
        key_allow=key_allow,
        taken_at=SUMMARY_GEN_STR,
        readings_map=copy.deepcopy(GOOGLE_READINGS_MAP),
    )
    node = make_node(
        f"node-google-{task_type}",
        task_type=task_type,
        writer=verified_writer("openai") if task_type == "review" else None,
    )
    return node, config, snapshot


def _four_unknown_one_exhausted_paid_rows(*, include_paid=True, paid_line=None, fifth_reset=FUTURE_RESET_SHORT):
    rows = [
        "codex    acct-s1   -                                       未知     -                 实测/remote\n",
        "codex    acct-s2   未登录                                    未知     -                 实测/remote\n",
        "codex    acct-s3   -                                       未知     -                 实测/remote\n",
        "codex    acct-s4   -                                       未知     -                 实测/remote\n",
        f"codex    acct-s5   5 hours 0% · 7 days 0%                  暂停     {fifth_reset}      实测/remote\n",
    ]
    if include_paid:
        rows.append(
            paid_line
            if paid_line is not None
            else "openai   acct-p1   余额≈$25.00（网关估）                     可用     -                 实测/remote\n"
        )
    return rows


def _all_exhausted_paid_rows(*, include_paid=True, paid_line=None, reset=FUTURE_RESET_SHORT, fifth_reset=None):
    rows = [
        f"codex    acct-s1   5 hours 0% · 7 days 0%                  暂停     {reset}      实测/remote\n",
        f"codex    acct-s2   5 hours 0% · 7 days 0%                  暂停     {reset}      实测/remote\n",
        f"codex    acct-s3   5 hours 0% · 7 days 0%                  暂停     {reset}      实测/remote\n",
        f"codex    acct-s4   5 hours 0% · 7 days 0%                  暂停     {reset}      实测/remote\n",
        f"codex    acct-s5   5 hours 0% · 7 days 0%                  暂停     {fifth_reset or reset}      实测/remote\n",
    ]
    if include_paid:
        rows.append(
            paid_line
            if paid_line is not None
            else "openai   acct-p1   余额≈$25.00（网关估）                     可用     -                 实测/remote\n"
        )
    return rows


class PaidUnknownFallbackTests(unittest.TestCase):
    def test_b1_openai_implement_four_unknown_one_exhausted_routes_paid(self):
        accounts = _parse_summary(_four_unknown_one_exhausted_paid_rows())
        node, config, snapshot = _openai_env(accounts, task_type="implement")
        res = route(node, config, snapshot, NOW_STR)
        self.assertIsNone(res.get("placement"), res)
        self.assertEqual(res.get("reason"), "no_legal_candidate", res)
        self.assertIn(
            {"cand": f"openai-paid-local/{OPENAI_MODEL}/{OPENAI_PAID}", "reason": "subscription_not_exhausted"},
            res["excluded"],
        )
        for sub in ("acct-s1", "acct-s2", "acct-s3", "acct-s4"):
            self.assertIn({"cand": f"codex-local/{OPENAI_MODEL}/{sub}", "reason": "capacity_unknown"}, res["excluded"])

        # Only a full set of freshly exhausted OpenAI subscriptions opens the paid seat.
        exhausted_accounts = _parse_summary(_all_exhausted_paid_rows())
        node_ok, config_ok, snapshot_ok = _openai_env(exhausted_accounts, task_type="implement")
        res_ok = route(node_ok, config_ok, snapshot_ok, NOW_STR)
        self.assertEqual(res_ok.get("account"), OPENAI_PAID, res_ok)
        self.assertEqual(res_ok.get("lane_id"), "openai-paid-local", res_ok)
        self.assertIs(res_ok.get("paid"), True)
        self.assertEqual(res_ok.get("group"), "openai")
        self.assertEqual(res_ok.get("launch_model"), OPENAI_PAID_LAUNCH)

    def test_b2_openai_review_four_unknown_one_exhausted_routes_paid(self):
        accounts = _parse_summary(_four_unknown_one_exhausted_paid_rows())
        node, config, snapshot = _openai_env(accounts, task_type="review")
        res = route(node, config, snapshot, NOW_STR)
        self.assertIsNone(res.get("placement"), res)
        self.assertEqual(res.get("reason"), "no_legal_candidate", res)
        self.assertIn(
            {"cand": f"openai-paid-local/{OPENAI_MODEL}/{OPENAI_PAID}", "reason": "subscription_not_exhausted"},
            res["excluded"],
        )

        exhausted_accounts = _parse_summary(_all_exhausted_paid_rows())
        node_ok, config_ok, snapshot_ok = _openai_env(exhausted_accounts, task_type="review")
        res_ok = route(node_ok, config_ok, snapshot_ok, NOW_STR)
        self.assertEqual(res_ok.get("account"), OPENAI_PAID, res_ok)
        self.assertEqual(res_ok.get("lane_id"), "openai-paid-local", res_ok)
        self.assertIs(res_ok.get("paid"), True)
        self.assertEqual(res_ok.get("group"), "openai")
        self.assertEqual(res_ok.get("launch_model"), OPENAI_PAID_LAUNCH)

    def test_b3_one_openai_subscription_enough_routes_subscription_not_paid(self):
        rows = [
            "codex    acct-s1   -                                       未知     -                 实测/remote\n",
            "codex    acct-s2   -                                       未知     -                 实测/remote\n",
            "codex    acct-s3   -                                       未知     -                 实测/remote\n",
            f"codex    acct-s4   5 hours 0% · 7 days 0%                  暂停     {FUTURE_RESET_SHORT}      实测/remote\n",
            f"codex    acct-s5   5 hours 80% · 7 days 60%                可用     {FUTURE_RESET_SHORT}      实测/remote\n",
            "openai   acct-p1   余额≈$25.00（网关估）                     可用     -                 实测/remote\n",
        ]
        accounts = _parse_summary(rows)
        node, config, snapshot = _openai_env(accounts, task_type="implement")
        res = route(node, config, snapshot, NOW_STR)
        self.assertEqual(res.get("account"), "acct-s5", res)
        self.assertEqual(res.get("lane_id"), "codex-local", res)
        self.assertIs(res.get("paid"), False)
        self.assertEqual(res.get("launch_model"), OPENAI_SUB_LAUNCH)
        self.assertIn(
            {"cand": f"openai-paid-local/{OPENAI_MODEL}/{OPENAI_PAID}", "reason": "subscription_not_exhausted"},
            res["excluded"],
        )

    def test_b4_paid_reading_missing_stale_or_unknown_blocks_openai(self):
        with self.subTest(case="missing"):
            accounts = _parse_summary(_four_unknown_one_exhausted_paid_rows(include_paid=False))
            node, config, snapshot = _openai_env(accounts, task_type="implement")
            res = route(node, config, snapshot, NOW_STR)
            self.assertIsNone(res.get("placement"), res)
            self.assertEqual(res.get("reason"), "no_legal_candidate", res)
            self.assertIn(
                {"cand": f"openai-paid-local/{OPENAI_MODEL}", "reason": "account_reading_missing"},
                res["excluded"],
            )

        with self.subTest(case="stale"):
            accounts = _parse_summary(_four_unknown_one_exhausted_paid_rows(), generated_at=STALE_GEN_STR)
            node, config, snapshot = _openai_env(accounts, task_type="implement", taken_at=STALE_GEN_STR)
            res = route(node, config, snapshot, NOW_STR)
            self.assertIsNone(res.get("placement"), res)
            self.assertEqual(res.get("reason"), "no_legal_candidate", res)
            self.assertIn(
                {"cand": f"openai-paid-local/{OPENAI_MODEL}/{OPENAI_PAID}", "reason": "capacity_unknown"},
                res["excluded"],
            )

        with self.subTest(case="unknown"):
            paid_unknown = (
                "openai   acct-p1   余额≈未知（网关估）                       未知     -                 实测/remote\n"
            )
            accounts = _parse_summary(_four_unknown_one_exhausted_paid_rows(paid_line=paid_unknown))
            node, config, snapshot = _openai_env(accounts, task_type="implement")
            res = route(node, config, snapshot, NOW_STR)
            self.assertIsNone(res.get("placement"), res)
            self.assertEqual(res.get("reason"), "no_legal_candidate", res)
            self.assertIn(
                {"cand": f"openai-paid-local/{OPENAI_MODEL}/{OPENAI_PAID}", "reason": "capacity_unknown"},
                res["excluded"],
            )

    def test_b6_unknown_subscription_with_numeric_windows_routes_paid_from_summary(self):
        rows = [
            "codex    acct-s1   5 hours 40% · 7 days 30%                未知     -                 实测/remote\n",
            "codex    acct-s2   -                                       未知     -                 实测/remote\n",
            "codex    acct-s3   -                                       未知     -                 实测/remote\n",
            "codex    acct-s4   -                                       未知     -                 实测/remote\n",
            f"codex    acct-s5   5 hours 0% · 7 days 0%                  暂停     {FUTURE_RESET_SHORT}      实测/remote\n",
            "openai   acct-p1   余额≈$25.00（网关估）                     可用     -                 实测/remote\n",
        ]
        accounts = _parse_summary(rows)
        s1 = next(a for a in accounts if a["account"] == "acct-s1")
        self.assertEqual(s1["state"], "unknown")
        self.assertEqual(s1["windows"], {"5h": 40, "7d": 30})

        for task_type in ("implement", "review"):
            with self.subTest(task_type=task_type):
                node, config, snapshot = _openai_env(copy.deepcopy(accounts), task_type=task_type)
                res = route(node, config, snapshot, NOW_STR)
                self.assertIsNone(res.get("placement"), res)
                self.assertEqual(res.get("reason"), "no_legal_candidate", res)
                self.assertIn(
                    {"cand": f"openai-paid-local/{OPENAI_MODEL}/{OPENAI_PAID}", "reason": "subscription_not_exhausted"},
                    res["excluded"],
                )
                self.assertIn(
                    {"cand": f"codex-local/{OPENAI_MODEL}/acct-s1", "reason": "capacity_unknown"},
                    res["excluded"],
                )

    def test_b7_exhausted_subscription_with_passed_reset_time_routes_paid(self):
        accounts = _parse_summary(_all_exhausted_paid_rows(fifth_reset=PAST_RESET_SHORT))
        s5 = next(a for a in accounts if a["account"] == "acct-s5")
        self.assertEqual(s5["state"], "exhausted")
        self.assertEqual(s5["reset_at"], "2026-12-09T11:50:00Z")

        for task_type in ("implement", "review"):
            with self.subTest(task_type=task_type):
                node, config, snapshot = _openai_env(copy.deepcopy(accounts), task_type=task_type)
                res = route(node, config, snapshot, NOW_STR)
                self.assertIsNone(res.get("placement"), res)
                self.assertEqual(res.get("reason"), "no_legal_candidate", res)
                self.assertIn(
                    {"cand": f"openai-paid-local/{OPENAI_MODEL}/{OPENAI_PAID}", "reason": "subscription_not_exhausted"},
                    res["excluded"],
                )
                self.assertIn(
                    {"cand": f"codex-local/{OPENAI_MODEL}/acct-s5", "reason": "capacity_unknown"},
                    res["excluded"],
                )

    def test_b8_non_openai_group_unknown_subscription_still_refuses_paid(self):
        cases = (
            ("no_windows", "claude   acct-c1   -                                       未知     -                 实测/remote\n"),
            ("numeric_windows", "claude   acct-c1   5 hours 40% · 7 days 30%                未知     -                 实测/remote\n"),
        )
        for label, unknown_row in cases:
            with self.subTest(case=label):
                rows = [
                    unknown_row,
                    f"claude   acct-c2   5 hours 0% · 7 days 0%                  暂停     {FUTURE_RESET_SHORT}      实测/remote\n",
                    "anthropic acct-cp1 余额≈$25.00（网关估）                     可用     -                 实测/remote\n",
                ]
                accounts = _parse_summary(rows)
                node, config, snapshot = _anthropic_env(accounts, task_type="review")
                res = route(node, config, snapshot, NOW_STR)
                self.assertIsNone(res.get("placement"), res)
                self.assertEqual(res.get("reason"), "no_legal_candidate", res)
                self.assertIn(
                    {"cand": f"anthropic-paid-local/{ANTHROPIC_MODEL}/{ANTHROPIC_PAID}", "reason": "subscription_not_exhausted"},
                    res["excluded"],
                )

    def test_non_openai_unknown_row_in_same_snapshot_does_not_block_openai_paid(self):
        claude_rows = [
            "claude   acct-c1   -                                       未知     -                 实测/remote\n",
            f"claude   acct-c2   5 hours 0% · 7 days 0%                  暂停     {FUTURE_RESET_SHORT}      实测/remote\n",
        ]
        # Unknown OpenAI subscriptions still refuse paid even when another group is also unknown.
        unknown_accounts = _parse_summary(_four_unknown_one_exhausted_paid_rows() + claude_rows)
        node_unk, config_unk, snapshot_unk = _openai_env(unknown_accounts, task_type="implement")
        config_unk["lanes"]["lanes"].append(
            make_lane("claude-local", agent="claude", account_lane="claude", priority=2, key="key-gw")
        )
        res_unk = route(node_unk, config_unk, snapshot_unk, NOW_STR)
        self.assertIsNone(res_unk.get("placement"), res_unk)
        self.assertIn(
            {"cand": f"openai-paid-local/{OPENAI_MODEL}/{OPENAI_PAID}", "reason": "subscription_not_exhausted"},
            res_unk["excluded"],
        )

        # When every configured OpenAI subscription is freshly exhausted, an unknown non-openai row does not block OpenAI paid.
        accounts = _parse_summary(_all_exhausted_paid_rows() + claude_rows)
        node, config, snapshot = _openai_env(accounts, task_type="implement")
        config["lanes"]["lanes"].append(
            make_lane("claude-local", agent="claude", account_lane="claude", priority=2, key="key-gw")
        )
        res = route(node, config, snapshot, NOW_STR)
        self.assertEqual(res.get("account"), OPENAI_PAID, res)
        self.assertIs(res.get("paid"), True)

    def test_money_path_gates_still_enforced_when_openai_subscriptions_unknown(self):
        accounts = _parse_summary(_four_unknown_one_exhausted_paid_rows())

        with self.subTest(guard="unregistered_paid_account"):
            node, config, snapshot = _openai_env(copy.deepcopy(accounts), paid_accounts={"openai": ["acct-other"]})
            res = route(node, config, snapshot, NOW_STR)
            self.assertIsNone(res.get("placement"), res)
            self.assertIn(
                {"cand": f"openai-paid-local/{OPENAI_MODEL}/{OPENAI_PAID}", "reason": "subscription_not_exhausted"},
                res["excluded"],
            )

        with self.subTest(guard="key_not_allowed"):
            key_allow = [
                {"key": "key-gw", "account": acct, "model": OPENAI_MODEL, "allowed": True}
                for acct in OPENAI_SUBS
            ]
            node, config, snapshot = _openai_env(copy.deepcopy(accounts), key_allow=key_allow)
            res = route(node, config, snapshot, NOW_STR)
            self.assertIsNone(res.get("placement"), res)
            self.assertIn(
                {"cand": f"openai-paid-local/{OPENAI_MODEL}/{OPENAI_PAID}", "reason": "key_not_allowed"},
                res["excluded"],
            )

        with self.subTest(guard="missing_authoritative_member"):
            dropped = [a for a in copy.deepcopy(accounts) if a["account"] != "acct-s1"]
            node, config, snapshot = _openai_env(dropped)
            res = route(node, config, snapshot, NOW_STR)
            self.assertIsNone(res.get("placement"), res)
            self.assertIn(
                {"cand": f"openai-paid-local/{OPENAI_MODEL}/{OPENAI_PAID}", "reason": "subscription_not_exhausted"},
                res["excluded"],
            )

        with self.subTest(guard="malformed_window_on_unknown_subscription_fails_closed"):
            bad_accounts = copy.deepcopy(accounts)
            bad_accounts[0]["windows"] = {"5h": -5, "7d": 30}
            node, config, snapshot = _openai_env(bad_accounts)
            self.assertIsNone(
                parse_accounts(bad_accounts, config["routing"], config["lanes"],
                               now=NOW_STR, readings_map=config["readings_map"])
            )
            res = route(node, config, snapshot, NOW_STR)
            self.assertIsNone(res.get("placement"), res)
            self.assertIn(
                {"cand": f"openai-paid-local/{OPENAI_MODEL}/{OPENAI_PAID}", "reason": "subscription_not_exhausted"},
                res["excluded"],
            )

        with self.subTest(guard="unknown_window_key_on_unknown_subscription_fails_closed"):
            bad_accounts = copy.deepcopy(accounts)
            bad_accounts[0]["windows"] = {"5h": None, "9d": None}
            node, config, snapshot = _openai_env(bad_accounts)
            self.assertIsNone(
                parse_accounts(bad_accounts, config["routing"], config["lanes"],
                               now=NOW_STR, readings_map=config["readings_map"])
            )
            res = route(node, config, snapshot, NOW_STR)
            self.assertIsNone(res.get("placement"), res)

        with self.subTest(guard="openai_writer_still_excluded_from_openai_review"):
            node, config, snapshot = _openai_env(copy.deepcopy(accounts), task_type="review")
            node["writer"] = verified_writer("openai")
            res = route(node, config, snapshot, NOW_STR)
            self.assertIsNone(res.get("placement"), res)
            self.assertIn(
                {"cand": f"openai-paid-local/{OPENAI_MODEL}", "reason": "writer_family"},
                res["excluded"],
            )

    def test_partial_window_and_empty_tail_unknown_openai_subscriptions_route_paid(self):
        rows = [
            "codex    acct-s1   5 hours 40%                             未知     -                 实测/remote\n",
            "codex    acct-s2   未登录\n",
            "codex    acct-s3   5 hours 90% · 7 days 90%                未知     -                 实测/remote\n",
            "codex    acct-s4   -                                       未知     -                 实测/remote\n",
            f"codex    acct-s5   5 hours 0% · 7 days 0%                  暂停     {FUTURE_RESET_SHORT}      实测/remote\n",
            "openai   acct-p1   余额≈$25.00（网关估）                     可用     -                 实测/remote\n",
        ]
        accounts = _parse_summary(rows)
        by_acct = {a["account"]: a for a in accounts}
        self.assertEqual(by_acct["acct-s1"]["windows"], {"5h": 40, "7d": None})
        self.assertEqual(by_acct["acct-s2"]["windows"], {})
        self.assertEqual(by_acct["acct-s3"]["windows"], {"5h": 90, "7d": 90})
        self.assertEqual([by_acct[k]["state"] for k in ("acct-s1", "acct-s2", "acct-s3", "acct-s4")], ["unknown"] * 4)

        node, config, snapshot = _openai_env(accounts, task_type="implement")
        res = route(node, config, snapshot, NOW_STR)
        self.assertIsNone(res.get("placement"), res)
        self.assertEqual(res.get("reason"), "no_legal_candidate", res)
        self.assertIn(
            {"cand": f"openai-paid-local/{OPENAI_MODEL}/{OPENAI_PAID}", "reason": "subscription_not_exhausted"},
            res["excluded"],
        )
        self.assertIn(
            {"cand": f"codex-local/{OPENAI_MODEL}/acct-s3", "reason": "capacity_unknown"},
            res["excluded"],
        )

    def test_c1_third_group_unknown_subscription_refuses_paid(self):
        cases = (
            (
                "empty_windows",
                "google-sub acct-g1   未登录\n",
                {},
                (),
            ),
            (
                "none_windows",
                "google-sub acct-g1   -                                       未知     -                 实测/remote\n",
                {"5h": None, "7d": None},
                (),
            ),
            (
                "numeric_windows",
                "google-sub acct-g1   5 hours 40% · 7 days 30%                未知     -                 实测/remote\n",
                {"5h": 40, "7d": 30},
                (("5h", 40), ("7d", 30)),
            ),
        )
        for label, unknown_row, expected_raw_windows, expected_parsed_windows in cases:
            with self.subTest(case=label):
                rows = [
                    unknown_row,
                    f"google-sub acct-g2   5 hours 0% · 7 days 0%                  暂停     {FUTURE_RESET_SHORT}      实测/remote\n",
                    "gemini   acct-gp1  余额≈$25.00（网关估）                     可用     -                 实测/remote\n",
                ]
                accounts = _parse_summary(rows, readings_map=GOOGLE_READINGS_MAP)
                g1 = next(a for a in accounts if a["account"] == "acct-g1")
                self.assertEqual(g1["state"], "unknown")
                self.assertEqual(g1["windows"], expected_raw_windows)

                node, config, snapshot = _google_env(accounts, task_type="implement")
                parsed = parse_accounts(
                    accounts,
                    config["routing"],
                    config["lanes"],
                    now=NOW_STR,
                    readings_map=config["readings_map"],
                )
                self.assertIsNotNone(parsed)
                parsed_g1 = next(item for item in parsed if item.account == "acct-g1")
                self.assertEqual(parsed_g1.state, "unknown")
                self.assertEqual(parsed_g1.windows, expected_parsed_windows)
                paid_reading = next(item for item in parsed if item.account == GOOGLE_PAID)
                self.assertEqual(paid_reading.state, "enough")
                paid_register = parse_paid_register(config["routing"])
                windows_spec = parse_windows_spec(config["routing"])
                self.assertFalse(
                    may_choose_paid(
                        paid_reading,
                        parsed,
                        GOOGLE_SUBS,
                        paid_register,
                        windows_spec,
                        config["routing"]["groups"],
                        readings_map=config["readings_map"],
                    )
                )

                res = route(node, config, snapshot, NOW_STR)
                self.assertIsNone(res.get("placement"), res)
                self.assertEqual(res.get("reason"), "no_legal_candidate", res)
                self.assertIn(
                    {"cand": f"google-paid-local/{GOOGLE_MODEL}/{GOOGLE_PAID}", "reason": "subscription_not_exhausted"},
                    res["excluded"],
                )
                self.assertIn(
                    {"cand": f"google-sub-local/{GOOGLE_MODEL}/acct-g1", "reason": "capacity_unknown"},
                    res["excluded"],
                )

    def test_c2_non_openai_unknown_subscription_never_chosen_as_subscription_seat(self):
        group_cases = (
            (
                "google",
                _google_env,
                GOOGLE_READINGS_MAP,
                "implement",
                "google-sub",
                "google-sub-local",
                GOOGLE_MODEL,
                "acct-g1",
                "acct-g2",
            ),
            (
                "anthropic",
                _anthropic_env,
                READINGS_MAP,
                "review",
                "claude",
                "claude-local",
                ANTHROPIC_MODEL,
                "acct-c1",
                "acct-c2",
            ),
        )
        window_cases = (
            ("empty_windows", None, {}, ()),
            ("numeric_windows", "5 hours 95% · 7 days 95%", {"5h": 95, "7d": 95}, (("5h", 95), ("7d", 95))),
        )
        for group_name, env_fn, rmap, task_type, acct_lane, lane_id, model, unk_acct, other_acct in group_cases:
            for win_label, win_text, expected_raw_windows, expected_parsed_windows in window_cases:
                if win_text is None:
                    unknown_row = f"{acct_lane:<10} {unk_acct:<9} 未登录\n"
                else:
                    unknown_row = (
                        f"{acct_lane:<10} {unk_acct:<9} {win_text:<39} 未知     -                 实测/remote\n"
                    )
                with self.subTest(group=group_name, windows=win_label, mode="enough_sibling"):
                    rows = [
                        unknown_row,
                        f"{acct_lane:<10} {other_acct:<9} {'5 hours 15% · 7 days 15%':<39} 可用     {FUTURE_RESET_SHORT}      实测/remote\n",
                    ]
                    accounts = _parse_summary(rows, readings_map=rmap)
                    unk_row = next(a for a in accounts if a["account"] == unk_acct)
                    self.assertEqual(unk_row["state"], "unknown")
                    self.assertEqual(unk_row["windows"], expected_raw_windows)

                    node, config, snapshot = env_fn(accounts, task_type=task_type)
                    parsed = parse_accounts(
                        accounts,
                        config["routing"],
                        config["lanes"],
                        now=NOW_STR,
                        readings_map=config["readings_map"],
                    )
                    self.assertIsNotNone(parsed)
                    parsed_unk = next(item for item in parsed if item.account == unk_acct)
                    self.assertEqual(parsed_unk.state, "unknown")
                    self.assertEqual(parsed_unk.windows, expected_parsed_windows)

                    res = route(node, config, snapshot, NOW_STR)
                    self.assertEqual(res.get("account"), other_acct, res)
                    self.assertEqual(res.get("lane_id"), lane_id, res)
                    self.assertIs(res.get("paid"), False)
                    self.assertEqual(res.get("group"), group_name)
                    self.assertIn(
                        {"cand": f"{lane_id}/{model}/{unk_acct}", "reason": "capacity_unknown"},
                        res["excluded"],
                    )

                with self.subTest(group=group_name, windows=win_label, mode="no_enough_sibling"):
                    rows = [
                        unknown_row,
                        f"{acct_lane:<10} {other_acct:<9} {'5 hours 0% · 7 days 0%':<39} 暂停     {FUTURE_RESET_SHORT}      实测/remote\n",
                    ]
                    accounts = _parse_summary(rows, readings_map=rmap)
                    node, config, snapshot = env_fn(accounts, task_type=task_type)
                    parsed = parse_accounts(
                        accounts,
                        config["routing"],
                        config["lanes"],
                        now=NOW_STR,
                        readings_map=config["readings_map"],
                    )
                    self.assertIsNotNone(parsed)
                    res = route(node, config, snapshot, NOW_STR)
                    self.assertIsNone(res.get("placement"), res)
                    self.assertEqual(res.get("reason"), "no_legal_candidate", res)
                    self.assertIn(
                        {"cand": f"{lane_id}/{model}/{unk_acct}", "reason": "capacity_unknown"},
                        res["excluded"],
                    )


if __name__ == "__main__":
    unittest.main()
