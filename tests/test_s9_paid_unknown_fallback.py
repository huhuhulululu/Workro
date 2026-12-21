"""Sprint-9 paid fallback when openai subscription accounts read unknown or signed out.

Synthetic fixtures only: neutral account, lane, group, gateway and model names.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import unittest

from tests import test_s9_bob_dispatch_wire
from tests._helpers_route import build_env, make_account, make_lane, make_node, make_rating
from workro import gateway_snapshot, readings
from workro.route import route

NOW = "2026-12-21T12:00:00Z"
NOW_DT = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
FRESH_TS = "2026-12-21T11:59:00Z"
STALE_TS = "2026-12-21T11:40:00Z"

SUB_ACCOUNTS = ("acct-c1", "acct-c2", "acct-c3", "acct-c4", "acct-c5")
PAID_ACCOUNT = "acct-p1"
MODEL = "gpt-5.4"
RATING_LAUNCH = "acme-gw/codex/gpt-5.4"
LANE_LAUNCH = "acme-gw/codex/gpt-5.4-high"

ACCOUNT_WINDOWS = {
    "subscription": {"required": ["5h", "7d"], "optional": []},
    "paid": {"required": ["balance"], "optional": []},
}
READINGS_MAP = {
    "lanes": {
        "codex": {"group": "openai", "family": "openai", "paid": False, "required_windows": ["5h", "7d"]},
        "openai": {"group": "openai", "family": "openai", "paid": True, "required_windows": ["balance"]},
    },
    "providers": {},
    "valid": True,
}


def _rating(task_type="implement"):
    rating = make_rating(
        f"{task_type}-codex",
        task_type=task_type,
        agent="codex",
        family="openai",
        group="openai",
        model=MODEL,
        priority=0,
    )
    rating["launch_model"] = RATING_LAUNCH
    return rating


def _lanes():
    sub_lane = make_lane("codex-local", agent="codex", account_lane="codex", priority=0, key="key-a")
    paid_lane = make_lane("openai-paid", agent="codex", account_lane="openai", priority=1, key="key-a")
    paid_lane["launch_model"] = LANE_LAUNCH
    return [sub_lane, paid_lane]


def _unknown_sub(account, *, windows=None, reset_at=None):
    row = make_account(
        account,
        lane="codex",
        family="openai",
        group="openai",
        paid=False,
        state="unknown",
        windows={} if windows is None else windows,
        reset_at=reset_at,
    )
    row["capacity_unavailable"] = "unknown"
    return row


def _exhausted_sub(account):
    row = make_account(
        account,
        lane="codex",
        family="openai",
        group="openai",
        paid=False,
        state="exhausted",
        windows={"5h": 0, "7d": 0},
    )
    row["capacity_unavailable"] = "low_headroom"
    return row


def _enough_sub(account):
    return make_account(
        account,
        lane="codex",
        family="openai",
        group="openai",
        paid=False,
        state="enough",
        windows={"5h": 65, "7d": 55},
    )


def _paid_account(*, state="enough", windows=None, reset_at=None):
    return make_account(
        PAID_ACCOUNT,
        lane="openai",
        family="openai",
        group="openai",
        paid=True,
        state=state,
        windows={"balance": 25.0} if windows is None else windows,
        reset_at=reset_at,
    )


def _four_unknown_one_exhausted(*, unknown_windows=None):
    return [
        *(_unknown_sub(acct, windows=unknown_windows) for acct in SUB_ACCOUNTS[:4]),
        _exhausted_sub(SUB_ACCOUNTS[4]),
    ]


def _key_allow(accounts, *, paid_allowed=True):
    rows = []
    for acct in accounts:
        if acct["account"] == PAID_ACCOUNT and paid_allowed is None:
            continue
        allowed = paid_allowed if acct["account"] == PAID_ACCOUNT else True
        rows.append({"key": "key-a", "account": acct["account"], "model": MODEL, "allowed": allowed})
    return rows


def _build_openai_env(
    accounts,
    *,
    task_type="implement",
    taken_at=FRESH_TS,
    paid_accounts=None,
    paid_allowed=True,
):
    config, snapshot = build_env(
        [_rating(task_type)],
        _lanes(),
        accounts,
        groups={"openai": ["openai"]},
        group_members={"openai": list(SUB_ACCOUNTS)},
        paid_accounts={"openai": [PAID_ACCOUNT]} if paid_accounts is None else paid_accounts,
        account_windows=copy.deepcopy(ACCOUNT_WINDOWS),
        readings_map=copy.deepcopy(READINGS_MAP),
        stages=[
            {"name": "work", "placement_constraint": "any"},
            {"name": "review", "placement_constraint": "any"},
        ],
        key_allow=_key_allow(accounts, paid_allowed=paid_allowed),
        taken_at=taken_at,
    )
    return config, snapshot


def _node(task_type="implement", *, writer_family="google"):
    stage = "review" if task_type == "review" else "work"
    writer = (
        {
            "actual_family": writer_family,
            "verified": True,
            "verified_by": "ledger",
            "status": "verified",
        }
        if task_type == "review"
        else None
    )
    return make_node(task_type=task_type, stage=stage, writer=writer)


def _gateway_accounts(*, signed_out_variant="empty_windows"):
    raw_entries = []
    for idx in range(4):
        entry = {
            "provider": "codex",
            "user": f"sub-user-{idx + 1}",
            "readAt": FRESH_TS,
            "kind": "subscription",
        }
        if signed_out_variant == "empty_windows":
            entry["windows"] = []
        elif signed_out_variant == "needs_sign_in_cached_windows":
            entry["needsSignIn"] = True
            entry["windows"] = [
                {"name": "5 hours", "remaining": 50, "resetsAt": "2026-12-21T10:00:00Z"},
                {"name": "7 days", "remaining": 40, "resetsAt": "2026-12-21T10:00:00Z"},
            ]
        raw_entries.append(entry)
    raw_entries.append({
        "provider": "codex",
        "user": "sub-user-5",
        "readAt": FRESH_TS,
        "kind": "subscription",
        "windows": [
            {"name": "5 hours", "remaining": 0, "resetsAt": "2026-12-21T17:00:00Z"},
            {"name": "7 days", "remaining": 0, "resetsAt": "2026-12-28T12:00:00Z"},
        ],
    })
    raw_entries.append({
        "provider": "openai",
        "user": "paid-user-1",
        "readAt": FRESH_TS,
        "kind": "balance",
        "balance": "$25.00",
    })
    quota_rows = gateway_snapshot.norm_quota(raw_entries, origin="gateway", now=NOW_DT)
    accounts, _generated, fresh = readings._accounts_from_gateway_snapshot(
        {"sources": {"quota": {"status": "ok"}}, "quota": quota_rows},
        READINGS_MAP,
        NOW_DT,
        600,
    )
    sub_ids = [gateway_snapshot.code("codex", f"sub-user-{i}") for i in range(1, 6)]
    paid_id = gateway_snapshot.code("openai", "paid-user-1")
    return accounts, fresh, sub_ids, paid_id


class PaidUnknownFallbackTests(unittest.TestCase):
    def _assert_paid_fallback_selected(self, decision, *, expected_account=PAID_ACCOUNT, expected_subs=SUB_ACCOUNTS):
        self.assertEqual(decision.get("lane_id"), "openai-paid", decision)
        self.assertEqual(decision.get("account"), expected_account, decision)
        self.assertIs(decision.get("paid"), True, decision)
        self.assertEqual(decision.get("group"), "openai", decision)
        self.assertEqual(decision.get("launch_model"), LANE_LAUNCH, decision)
        excluded = decision.get("excluded") or []
        for acct in expected_subs[:4]:
            self.assertIn({"cand": f"codex-local/{MODEL}/{acct}", "reason": "capacity_unknown"}, excluded)
        self.assertIn({"cand": f"codex-local/{MODEL}/{expected_subs[4]}", "reason": "capacity_exhausted"}, excluded)

    def test_b1_implement_routes_paid_when_four_subs_unknown_and_one_exhausted(self):
        for label, unknown_windows in (
            ("empty_windows", {}),
            ("all_none_windows", {"5h": None, "7d": None}),
        ):
            with self.subTest(case=label):
                accounts = [*_four_unknown_one_exhausted(unknown_windows=unknown_windows), _paid_account()]
                config, snapshot = _build_openai_env(accounts, task_type="implement")
                decision = route(_node("implement"), config, snapshot, NOW)
                self._assert_paid_fallback_selected(decision)

        with self.subTest(case="all_five_subs_unknown_empty_windows"):
            accounts = [*(_unknown_sub(acct) for acct in SUB_ACCOUNTS), _paid_account()]
            config, snapshot = _build_openai_env(accounts, task_type="implement")
            decision = route(_node("implement"), config, snapshot, NOW)
            self.assertEqual((decision.get("account"), decision.get("paid"), decision.get("group")),
                             (PAID_ACCOUNT, True, "openai"), decision)
            excluded = decision.get("excluded") or []
            for acct in SUB_ACCOUNTS:
                self.assertIn({"cand": f"codex-local/{MODEL}/{acct}", "reason": "capacity_unknown"}, excluded)

        with self.subTest(case="capacity_summary_end_to_end"):
            summary = (
                "实时余量（阈值 10%，生成于 2026-12-21T11:59:00Z）\n"
                "通道       账户      关键窗口剩余                       状态     重置/恢复      来源\n"
                "codex      acct-c1   -                                  未知     -              实测/remote\n"
                "codex      acct-c2   -                                  未知     -              实测/remote\n"
                "codex      acct-c3   -                                  未知     -              实测/remote\n"
                "codex      acct-c4   -                                  未知     -              实测/remote\n"
                "codex      acct-c5   5 hours 0% · 7 days 0%             余量低   12-21T17:00Z   实测/remote\n"
                "openai     acct-p1   余额≈$25.00（网关估）               可用     -              实测/remote\n"
            )
            accounts = readings.parse_capacity_summary(summary, now=NOW_DT, freshness_s=600, readings_map=READINGS_MAP)
            config, snapshot = _build_openai_env(accounts, task_type="implement")
            decision = route(_node("implement"), config, snapshot, NOW)
            self._assert_paid_fallback_selected(decision)

        for variant in ("empty_windows", "needs_sign_in_cached_windows"):
            with self.subTest(gateway_variant=variant):
                accounts, fresh, sub_ids, paid_id = _gateway_accounts(signed_out_variant=variant)
                self.assertTrue(fresh)
                config, snapshot = build_env(
                    [_rating("implement")],
                    _lanes(),
                    accounts,
                    groups={"openai": ["openai"]},
                    group_members={"openai": sub_ids},
                    paid_accounts={"openai": [paid_id]},
                    account_windows=copy.deepcopy(ACCOUNT_WINDOWS),
                    readings_map=copy.deepcopy(READINGS_MAP),
                    key_allow=[{"key": "key-a", "account": a["account"], "model": MODEL, "allowed": True}
                               for a in accounts],
                    taken_at=FRESH_TS,
                )
                decision = route(_node("implement"), config, snapshot, NOW)
                self._assert_paid_fallback_selected(decision, expected_account=paid_id, expected_subs=tuple(sub_ids))

    def test_b2_review_routes_paid_when_four_subs_unknown_and_one_exhausted(self):
        for label, unknown_windows in (
            ("empty_windows", {}),
            ("all_none_windows", {"5h": None, "7d": None}),
        ):
            with self.subTest(case=label):
                accounts = [*_four_unknown_one_exhausted(unknown_windows=unknown_windows), _paid_account()]
                config, snapshot = _build_openai_env(accounts, task_type="review")
                decision = route(_node("review", writer_family="google"), config, snapshot, NOW)
                self._assert_paid_fallback_selected(decision)

        with self.subTest(case="review_exclusion_still_blocks_openai_writer"):
            accounts = [*_four_unknown_one_exhausted(), _paid_account()]
            config, snapshot = _build_openai_env(accounts, task_type="review")
            decision = route(_node("review", writer_family="openai"), config, snapshot, NOW)
            self.assertEqual(decision.get("reason"), "no_legal_candidate", decision)
            self.assertIn({"cand": f"openai-paid/{MODEL}", "reason": "writer_family"}, decision["excluded"])

    def test_b3_enough_subscription_routes_instead_of_paid(self):
        accounts = [
            *(_unknown_sub(acct) for acct in SUB_ACCOUNTS[:3]),
            _exhausted_sub(SUB_ACCOUNTS[3]),
            _enough_sub(SUB_ACCOUNTS[4]),
            _paid_account(),
        ]
        for task_type in ("implement", "review"):
            with self.subTest(task_type=task_type):
                config, snapshot = _build_openai_env(accounts, task_type=task_type)
                decision = route(_node(task_type), config, snapshot, NOW)
                self.assertEqual(decision.get("lane_id"), "codex-local", decision)
                self.assertEqual(decision.get("account"), SUB_ACCOUNTS[4], decision)
                self.assertIs(decision.get("paid"), False, decision)
                self.assertEqual(decision.get("launch_model"), RATING_LAUNCH, decision)
                self.assertIn(
                    {"cand": f"openai-paid/{MODEL}/{PAID_ACCOUNT}", "reason": "subscription_not_exhausted"},
                    decision["excluded"],
                )

    def test_b4_paid_missing_stale_or_unknown_routes_no_openai_seat(self):
        for task_type in ("implement", "review"):
            with self.subTest(task_type=task_type, case="paid_missing"):
                accounts = _four_unknown_one_exhausted()
                config, snapshot = _build_openai_env(accounts, task_type=task_type)
                decision = route(_node(task_type), config, snapshot, NOW)
                self.assertEqual(decision.get("reason"), "no_legal_candidate", decision)
                self.assertIn({"cand": f"openai-paid/{MODEL}", "reason": "account_reading_missing"},
                              decision["excluded"])

            with self.subTest(task_type=task_type, case="snapshot_stale"):
                accounts = [*_four_unknown_one_exhausted(), _paid_account()]
                config, snapshot = _build_openai_env(accounts, task_type=task_type, taken_at=STALE_TS)
                decision = route(_node(task_type), config, snapshot, NOW)
                self.assertEqual(decision.get("reason"), "no_legal_candidate", decision)
                self.assertIn({"cand": f"openai-paid/{MODEL}/{PAID_ACCOUNT}", "reason": "capacity_unknown"},
                              decision["excluded"])

            with self.subTest(task_type=task_type, case="paid_reset_stale"):
                accounts = [*_four_unknown_one_exhausted(), _paid_account(reset_at="2026-12-21T11:55:00Z")]
                config, snapshot = _build_openai_env(accounts, task_type=task_type)
                decision = route(_node(task_type), config, snapshot, NOW)
                self.assertEqual(decision.get("reason"), "no_legal_candidate", decision)
                self.assertIn({"cand": f"openai-paid/{MODEL}/{PAID_ACCOUNT}", "reason": "capacity_unknown"},
                              decision["excluded"])

            for unk_label, paid_windows in (("empty", {}), ("with_balance", {"balance": 25.0})):
                with self.subTest(task_type=task_type, case=f"paid_unknown_{unk_label}"):
                    accounts = [*_four_unknown_one_exhausted(), _paid_account(state="unknown", windows=paid_windows)]
                    config, snapshot = _build_openai_env(accounts, task_type=task_type)
                    decision = route(_node(task_type), config, snapshot, NOW)
                    self.assertEqual(decision.get("reason"), "no_legal_candidate", decision)
                    self.assertIn({"cand": f"openai-paid/{MODEL}/{PAID_ACCOUNT}", "reason": "capacity_unknown"},
                                  decision["excluded"])

    def test_b5_bob_dispatch_wiring_stays_green(self):
        suite = unittest.defaultTestLoader.loadTestsFromModule(test_s9_bob_dispatch_wire)
        result = unittest.TestResult()
        suite.run(result)
        self.assertGreater(result.testsRun, 0)
        self.assertEqual(result.failures, [], result.failures)
        self.assertEqual(result.errors, [], result.errors)

    def test_money_path_guards_preserved_with_unknown_subscriptions(self):
        with self.subTest(case="unregistered_paid_account"):
            accounts = [*_four_unknown_one_exhausted(), _paid_account()]
            config, snapshot = _build_openai_env(accounts, paid_accounts={"openai": ["acct-other"]})
            decision = route(_node("implement"), config, snapshot, NOW)
            self.assertEqual(decision.get("reason"), "no_legal_candidate", decision)
            self.assertIn({"cand": f"openai-paid/{MODEL}/{PAID_ACCOUNT}", "reason": "subscription_not_exhausted"},
                          decision["excluded"])

        with self.subTest(case="key_not_allowed"):
            accounts = [*_four_unknown_one_exhausted(), _paid_account()]
            config, snapshot = _build_openai_env(accounts, paid_allowed=False)
            decision = route(_node("implement"), config, snapshot, NOW)
            self.assertEqual(decision.get("reason"), "no_legal_candidate", decision)
            self.assertIn({"cand": f"openai-paid/{MODEL}/{PAID_ACCOUNT}", "reason": "key_not_allowed"},
                          decision["excluded"])

        with self.subTest(case="missing_group_member"):
            accounts = [*_four_unknown_one_exhausted()[1:], _paid_account()]
            config, snapshot = _build_openai_env(accounts)
            decision = route(_node("implement"), config, snapshot, NOW)
            self.assertEqual(decision.get("reason"), "no_legal_candidate", decision)
            self.assertIn({"cand": f"openai-paid/{MODEL}/{PAID_ACCOUNT}", "reason": "subscription_not_exhausted"},
                          decision["excluded"])

        with self.subTest(case="unknown_with_numeric_windows_still_blocked"):
            accounts = [*_four_unknown_one_exhausted(unknown_windows={"5h": 0, "7d": 0}), _paid_account()]
            config, snapshot = _build_openai_env(accounts)
            decision = route(_node("implement"), config, snapshot, NOW)
            self.assertEqual(decision.get("reason"), "no_legal_candidate", decision)
            self.assertIn({"cand": f"openai-paid/{MODEL}/{PAID_ACCOUNT}", "reason": "subscription_not_exhausted"},
                          decision["excluded"])

        with self.subTest(case="unknown_empty_with_stale_reset_still_blocked"):
            accounts = [
                _unknown_sub(SUB_ACCOUNTS[0], windows={}, reset_at="2026-12-21T11:55:00Z"),
                *(_unknown_sub(acct) for acct in SUB_ACCOUNTS[1:4]),
                _exhausted_sub(SUB_ACCOUNTS[4]),
                _paid_account(),
            ]
            config, snapshot = _build_openai_env(accounts)
            decision = route(_node("implement"), config, snapshot, NOW)
            self.assertEqual(decision.get("reason"), "no_legal_candidate", decision)
            self.assertIn({"cand": f"openai-paid/{MODEL}/{PAID_ACCOUNT}", "reason": "subscription_not_exhausted"},
                          decision["excluded"])

        with self.subTest(case="unknown_with_disallowed_none_window_still_blocked"):
            accounts = [
                _unknown_sub(SUB_ACCOUNTS[0], windows={"balance": None}),
                *(_unknown_sub(acct) for acct in SUB_ACCOUNTS[1:4]),
                _exhausted_sub(SUB_ACCOUNTS[4]),
                _paid_account(),
            ]
            config, snapshot = _build_openai_env(accounts)
            decision = route(_node("implement"), config, snapshot, NOW)
            self.assertEqual(decision.get("reason"), "no_legal_candidate", decision)
            self.assertIn({"cand": f"openai-paid/{MODEL}/{PAID_ACCOUNT}", "reason": "subscription_not_exhausted"},
                          decision["excluded"])

        with self.subTest(case="subscription_only_direct_lane_stays_excluded"):
            accounts = [*_four_unknown_one_exhausted(), _paid_account()]
            direct_lane = make_lane("codex-direct", agent="codex", account_lane="codex", priority=0, key="direct")
            config, snapshot = build_env(
                [_rating("implement")],
                [direct_lane],
                accounts,
                groups={"openai": ["openai"]},
                group_members={"openai": list(SUB_ACCOUNTS)},
                paid_accounts={"openai": [PAID_ACCOUNT]},
                account_windows=copy.deepcopy(ACCOUNT_WINDOWS),
                readings_map=copy.deepcopy(READINGS_MAP),
                key_allow=[],
                taken_at=FRESH_TS,
            )
            decision = route(_node("implement"), config, snapshot, NOW)
            self.assertEqual(decision.get("reason"), "no_legal_candidate", decision)
            for acct in SUB_ACCOUNTS[:4]:
                self.assertIn({"cand": f"codex-direct/{MODEL}/{acct}", "reason": "capacity_unknown"},
                              decision["excluded"])
            self.assertIn({"cand": f"codex-direct/{MODEL}/{SUB_ACCOUNTS[4]}", "reason": "capacity_exhausted"},
                          decision["excluded"])


if __name__ == "__main__":
    unittest.main()
