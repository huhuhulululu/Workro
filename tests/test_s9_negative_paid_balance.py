"""Sprint-9 s9-negative-paid-balance: fresh negative gateway balance on paid rows reads as exhausted with empty windows (synthetic data only)."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from tests import config_test_dir
from tests._helpers_readings_boundary import LIMITS_PATH, ps_runner
from tests._helpers_route import build_env, make_lane, make_rating
from workro import gateway_snapshot, readings
from workro.route import parse_accounts

NOW_DT = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
NOW_ISO = "2026-12-09T17:48:00Z"
FRESH_TS = "2026-12-09T17:47:29Z"
EXACT_600S_TS = "2026-12-09T17:38:00Z"
STALE_601S_TS = "2026-12-09T17:37:59Z"
FUTURE_60S_TS = "2026-12-09T17:49:00Z"
FUTURE_61S_TS = "2026-12-09T17:49:01Z"

READINGS_MAP = {
    "lanes": {
        "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
        "grok": {"group": "xai", "required_windows": ["7d"]},
        "openai": {"group": "openai", "family": "openai", "paid": True, "required_windows": ["balance"]},
        "anthropic": {"group": "anthropic", "family": "anthropic", "paid": True, "required_windows": ["balance"]},
        "gemini": {"group": "google", "family": "google", "paid": True, "required_windows": ["balance"]},
    },
    "providers": {
        "paid-prov": {
            "lane": "paid-prov",
            "family": "openai",
            "group": "openai",
            "paid": True,
            "required_windows": ["balance"],
        },
        "custom-sub": {
            "lane": "custom-sub",
            "family": "openai",
            "group": "openai",
            "paid": False,
            "required_windows": ["5h", "7d"],
        },
    },
    "valid": True,
}

ACCOUNT_WINDOWS = {
    "subscription": {"required": ["5h", "7d"], "optional": ["30d", "cursor_models"]},
    "paid": {"required": [], "optional": ["5h", "7d", "30d", "balance"]},
}

GROUPS = {
    "openai": ["openai"],
    "anthropic": ["anthropic"],
    "google": ["google"],
    "xai": ["xai"],
}


def _gw_snapshot(quota_rows):
    return {
        "sources": {"quota": {"status": "ok"}},
        "quota": list(quota_rows),
    }


def _balance_row(
    channel,
    account,
    balance,
    *,
    read_at=FRESH_TS,
    held=False,
    held_why=None,
    unhealthy=False,
    include_balance=True,
):
    row = {
        "channel": channel,
        "account": account,
        "window": "balance",
        "kind": "balance",
        "remaining": None,
        "resets_at": None,
        "held": held,
        "read_at": read_at,
        "source": "measured",
        "origin": "gateway",
    }
    if include_balance:
        row["balance"] = balance
    if held_why is not None:
        row["held_why"] = held_why
    if unhealthy:
        row["unhealthy"] = True
    return row


def _sub_window_row(channel, account, window, remaining, *, read_at=FRESH_TS, resets_at=None, held=False):
    return {
        "channel": channel,
        "account": account,
        "window": window,
        "kind": "subscription",
        "remaining": remaining,
        "resets_at": resets_at,
        "held": held,
        "read_at": read_at,
        "source": "measured",
        "origin": "gateway",
    }


def _extract_accounts(quota_rows, *, now_dt=NOW_DT, freshness_s=600, rmap=READINGS_MAP):
    accounts, generated, fresh = readings._accounts_from_gateway_snapshot(
        _gw_snapshot(quota_rows), rmap, now_dt, freshness_s,
    )
    return {row["account"]: row for row in accounts}, accounts, generated, fresh


def _parse_via_route(accounts, *, now_iso=NOW_ISO):
    lanes = [
        make_lane("codex-local", agent="codex", account_lane="codex", priority=0),
        make_lane("openai-paid", agent="codex", account_lane="openai", priority=1),
        make_lane("anthropic-paid", agent="claude", account_lane="anthropic", priority=2),
        make_lane("gemini-paid", agent="agy", account_lane="gemini", priority=3),
        make_lane("paid-prov-lane", agent="codex", account_lane="paid-prov", priority=4),
        make_lane("grok-local", agent="grok", account_lane="grok", priority=5),
    ]
    rating = make_rating("rate-codex", agent="codex", family="openai", group="openai")
    config, _snapshot = build_env(
        [rating],
        lanes,
        accounts,
        groups=copy.deepcopy(GROUPS),
        account_windows=copy.deepcopy(ACCOUNT_WINDOWS),
        paid_accounts={"openai": ["acct-neg", "acct-pos", "acct-zero", "acct-prov"]},
        readings_map=copy.deepcopy(READINGS_MAP),
    )
    return parse_accounts(
        accounts,
        config["routing"],
        config["lanes"],
        now=now_iso,
        readings_map=config["readings_map"],
    )


def _run_end_to_end_gateway_snapshot(raw_quota_entries, *, rmap_doc=None):
    with config_test_dir() as tmp:
        root = Path(os.path.realpath(tmp))
        cfg_dir = root / "cfg"
        home_dir = root / "home"
        cfg_dir.mkdir()
        home_dir.mkdir()
        limits_path = cfg_dir / "limits.json"
        limits_path.write_bytes(LIMITS_PATH.read_bytes())
        map_payload = rmap_doc if rmap_doc is not None else {
            "lanes": READINGS_MAP["lanes"],
            "providers": READINGS_MAP["providers"],
        }
        (cfg_dir / "readings-map.json").write_text(json.dumps(map_payload), encoding="utf-8")
        gw_bin = cfg_dir / "gw-stub"
        gw_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        gw_bin.chmod(0o755)
        (cfg_dir / "config.json").write_text(json.dumps({"gateway_cmd": str(gw_bin)}), encoding="utf-8")

        quota_json = json.dumps(raw_quota_entries)

        def gw_runner(argv, timeout_s, max_output_bytes, env):
            return (0, quota_json, None) if "quota" in argv else (1, "", "unused")

        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(home_dir),
            "WORKRO_CONFIG_DIR": str(cfg_dir),
        }
        with patch.dict(os.environ, env, clear=True):
            return readings.snapshot(
                limits_path=limits_path,
                now=NOW_DT,
                run_cmd=ps_runner(),
                gateway_runner=gw_runner,
            )


class NegativePaidBalanceAcceptanceTests(unittest.TestCase):
    """Enumerated acceptance cases 1..5 for s9-negative-paid-balance."""

    def test_1_fresh_negative_balance_paid_row_exhausted_empty_windows_and_parse_accounts_accepts(self):
        for label, channel, bal, read_at, held_why, expected_unavail in (
            ("float-neg", "openai", -12.5, FRESH_TS, None, "low_headroom"),
            ("int-neg", "anthropic", -1, FRESH_TS, None, "low_headroom"),
            ("small-neg", "gemini", -0.01, FRESH_TS, None, "low_headroom"),
            ("custom-provider", "paid-prov", -3.75, FRESH_TS, "until", "paused"),
            ("exact-freshness-boundary", "openai", -5.0, EXACT_600S_TS, None, "low_headroom"),
            ("within-future-skew", "openai", -2.0, FUTURE_60S_TS, None, "low_headroom"),
        ):
            with self.subTest(case=label):
                by_acct, accounts, _gen, fresh = _extract_accounts([
                    _balance_row(channel, "acct-neg", bal, read_at=read_at, held=True, held_why=held_why),
                ])
                self.assertTrue(fresh)
                row = by_acct["acct-neg"]
                self.assertTrue(row["paid"])
                self.assertEqual(row["state"], "exhausted")
                self.assertEqual(row["windows"], {})
                self.assertEqual(row.get("capacity_unavailable"), expected_unavail)

                parsed = _parse_via_route(accounts)
                self.assertIsNotNone(parsed)
                parsed_by_acct = {item.account: item for item in parsed}
                reading = parsed_by_acct["acct-neg"]
                self.assertEqual((reading.paid, reading.state, reading.windows), (True, "exhausted", ()))

        # End-to-end through readings.snapshot + gateway_snapshot.norm_quota + route.parse_accounts.
        snap = _run_end_to_end_gateway_snapshot([
            {
                "provider": "codex",
                "user": "sub-ok",
                "readAt": FRESH_TS,
                "kind": "subscription",
                "windows": [
                    {"name": "5 hours", "remaining": 80, "resetsAt": "2026-12-09T22:47:00Z"},
                    {"name": "7 days", "remaining": 60, "resetsAt": "2026-12-16T17:47:00Z"},
                ],
            },
            {
                "provider": "openai",
                "user": "paid-neg-num",
                "readAt": FRESH_TS,
                "kind": "balance",
                "balance": -12.5,
            },
            {
                "provider": "anthropic",
                "user": "paid-neg-str",
                "readAt": FRESH_TS,
                "kind": "balance",
                "balance": "-$4.25",
            },
            {
                "provider": "openai",
                "user": "paid-pos",
                "readAt": FRESH_TS,
                "kind": "balance",
                "balance": 19.5,
            },
        ])
        self.assertNotIn("reason", snap)
        self.assertTrue(snap["capacity_fresh"])
        by_acct = {row["account"]: row for row in snap["accounts"]}
        neg_num_id = gateway_snapshot.code("openai", "paid-neg-num")
        neg_str_id = gateway_snapshot.code("anthropic", "paid-neg-str")
        for handle in (neg_num_id, neg_str_id):
            row = by_acct[handle]
            self.assertTrue(row["paid"])
            self.assertEqual(row["state"], "exhausted")
            self.assertEqual(row["windows"], {})
            self.assertEqual(row.get("capacity_unavailable"), "low_headroom")

        parsed = _parse_via_route(snap["accounts"])
        self.assertIsNotNone(parsed)
        parsed_by_acct = {item.account: item for item in parsed}
        self.assertEqual(
            (parsed_by_acct[neg_num_id].paid, parsed_by_acct[neg_num_id].state, parsed_by_acct[neg_num_id].windows),
            (True, "exhausted", ()),
        )
        self.assertEqual(
            (parsed_by_acct[neg_str_id].paid, parsed_by_acct[neg_str_id].state, parsed_by_acct[neg_str_id].windows),
            (True, "exhausted", ()),
        )

    def test_2_stale_or_untimed_negative_balance_stays_unknown(self):
        # Stale, excessive future skew, untimed (None), unparsable read_at.
        for label, read_at, freshness_s in (
            ("stale-601s", STALE_601S_TS, 600),
            ("future-61s", FUTURE_61S_TS, 600),
            ("untimed-none", None, 600),
            ("untimed-bad-str", "not-a-timestamp", 600),
            ("nonpositive-freshness", FRESH_TS, 0),
        ):
            with self.subTest(case=label):
                by_acct, accounts, _gen, _fresh = _extract_accounts(
                    [_balance_row("openai", "acct-neg", -12.5, read_at=read_at, held=True)],
                    freshness_s=freshness_s,
                )
                row = by_acct["acct-neg"]
                self.assertEqual(row["state"], "unknown")
                self.assertEqual(row["windows"], {})
                self.assertEqual(row.get("capacity_unavailable"), "unknown")
                self.assertIsNone(_parse_via_route(accounts))

        # Untimed negative paid row paired with a fresh subscription row must not borrow the fresh clock.
        by_acct, _accounts, _gen, fresh = _extract_accounts([
            _sub_window_row("codex", "acct-sub", "5h", 0.8, read_at=FRESH_TS),
            _sub_window_row("codex", "acct-sub", "7d", 0.7, read_at=FRESH_TS),
            _balance_row("openai", "acct-untimed-neg", -8.0, read_at=None, held=True),
        ])
        self.assertTrue(fresh)
        self.assertEqual(by_acct["acct-sub"]["state"], "enough")
        self.assertEqual(by_acct["acct-untimed-neg"]["state"], "unknown")
        self.assertEqual(by_acct["acct-untimed-neg"]["windows"], {})
        self.assertEqual(by_acct["acct-untimed-neg"].get("capacity_unavailable"), "unknown")

        # Fresh negative paid row alongside a stale row in the same snapshot fails snapshot freshness -> unknown.
        by_acct, _accounts, _gen, fresh = _extract_accounts([
            _balance_row("openai", "acct-fresh-neg", -4.0, read_at=FRESH_TS, held=True),
            _balance_row("anthropic", "acct-stale-pos", 10.0, read_at=STALE_601S_TS),
        ])
        self.assertFalse(fresh)
        self.assertEqual(by_acct["acct-fresh-neg"]["state"], "unknown")
        self.assertEqual(by_acct["acct-stale-pos"]["state"], "unknown")

    def test_3_zero_and_positive_balances_unchanged(self):
        # Fresh zero (int and float) and positive (int and float) balances.
        by_acct, accounts, _gen, fresh = _extract_accounts([
            _balance_row("openai", "acct-zero-int", 0, read_at=FRESH_TS, held=True),
            _balance_row("anthropic", "acct-zero-flt", 0.0, read_at=FRESH_TS, held=True),
            _balance_row("openai", "acct-pos-int", 25, read_at=FRESH_TS),
            _balance_row("gemini", "acct-pos-flt", 12.5, read_at=FRESH_TS),
            _balance_row("paid-prov", "acct-pos-held", 15.0, read_at=FRESH_TS, held=True),
        ])
        self.assertTrue(fresh)
        for handle in ("acct-zero-int", "acct-zero-flt"):
            row = by_acct[handle]
            self.assertEqual(row["state"], "exhausted")
            self.assertEqual(row["windows"], {"balance": 0.0})
            self.assertEqual(row.get("capacity_unavailable"), "low_headroom")
        self.assertEqual(by_acct["acct-pos-int"]["state"], "enough")
        self.assertEqual(by_acct["acct-pos-int"]["windows"], {"balance": 25.0})
        self.assertNotIn("capacity_unavailable", by_acct["acct-pos-int"])
        self.assertEqual(by_acct["acct-pos-flt"]["state"], "enough")
        self.assertEqual(by_acct["acct-pos-flt"]["windows"], {"balance": 12.5})
        self.assertNotIn("capacity_unavailable", by_acct["acct-pos-flt"])
        self.assertEqual(by_acct["acct-pos-held"]["state"], "exhausted")
        self.assertEqual(by_acct["acct-pos-held"]["windows"], {"balance": 15.0})

        parsed = _parse_via_route(accounts)
        self.assertIsNotNone(parsed)
        parsed_by_acct = {item.account: item for item in parsed}
        self.assertEqual(parsed_by_acct["acct-zero-int"].windows, (("balance", 0.0),))
        self.assertEqual(parsed_by_acct["acct-pos-flt"].windows, (("balance", 12.5),))

        # Stale and untimed zero/positive balances stay unknown (unchanged from base).
        for label, bal, read_at in (
            ("stale-zero", 0.0, STALE_601S_TS),
            ("untimed-zero", 0.0, None),
            ("stale-pos", 10.0, STALE_601S_TS),
            ("untimed-pos", 10.0, None),
        ):
            with self.subTest(case=label):
                by_stale, _rows, _gen, _fresh = _extract_accounts([
                    _balance_row("openai", "acct-b", bal, read_at=read_at),
                ])
                self.assertEqual(by_stale["acct-b"]["state"], "unknown")
                self.assertEqual(by_stale["acct-b"]["windows"], {"balance": float(bal)})

    def test_4_non_numeric_nan_or_missing_balances_unchanged(self):
        cases = (
            ("missing-key", None, False),
            ("none-value", None, True),
            ("string-word", "unknown", True),
            ("string-neg-number", "-5.0", True),
            ("bool-true", True, True),
            ("bool-false", False, True),
            ("nan", float("nan"), True),
            ("neg-inf", float("-inf"), True),
            ("pos-inf", float("inf"), True),
        )
        for label, value, include_balance in cases:
            with self.subTest(case=label):
                by_acct, accounts, _gen, fresh = _extract_accounts([
                    _balance_row(
                        "openai", "acct-bad", value, read_at=FRESH_TS, include_balance=include_balance,
                    ),
                ])
                self.assertTrue(fresh)
                row = by_acct["acct-bad"]
                self.assertEqual(row["state"], "unknown")
                self.assertEqual(row["windows"], {})
                self.assertEqual(row.get("capacity_unavailable"), "unknown")
                self.assertIsNone(_parse_via_route(accounts))

        # End-to-end gateway snapshot with unreadable/null/missing balance stays unknown with empty windows.
        snap = _run_end_to_end_gateway_snapshot([
            {"provider": "openai", "user": "bad-str", "readAt": FRESH_TS, "kind": "balance", "balance": "unknown"},
            {"provider": "openai", "user": "bad-null", "readAt": FRESH_TS, "kind": "balance", "balance": None},
            {"provider": "openai", "user": "bad-missing", "readAt": FRESH_TS, "kind": "balance"},
        ])
        self.assertNotIn("reason", snap)
        by_acct = {row["account"]: row for row in snap["accounts"]}
        for user in ("bad-str", "bad-null", "bad-missing"):
            handle = gateway_snapshot.code("openai", user)
            self.assertEqual(by_acct[handle]["state"], "unknown", user)
            self.assertEqual(by_acct[handle]["windows"], {}, user)
            self.assertEqual(by_acct[handle].get("capacity_unavailable"), "unknown", user)

    def test_5_subscription_rows_unchanged(self):
        # Standard fresh subscription rows (enough, exhausted on 0, grok 7d-only).
        by_acct, _accounts, _gen, fresh = _extract_accounts([
            _sub_window_row("codex", "acct-c-ok", "5h", 0.9, read_at=FRESH_TS),
            _sub_window_row("codex", "acct-c-ok", "7d", 0.65, read_at=FRESH_TS),
            _sub_window_row("codex", "acct-c-zero", "5h", 0.8, read_at=FRESH_TS),
            _sub_window_row("codex", "acct-c-zero", "7d", 0.0, read_at=FRESH_TS, held=True),
            _sub_window_row("grok", "acct-g-ok", "7d", 0.5, read_at=FRESH_TS),
        ])
        self.assertTrue(fresh)
        self.assertEqual(
            (by_acct["acct-c-ok"]["paid"], by_acct["acct-c-ok"]["state"], by_acct["acct-c-ok"]["windows"]),
            (False, "enough", {"5h": 90, "7d": 65}),
        )
        self.assertEqual(
            (by_acct["acct-c-zero"]["paid"], by_acct["acct-c-zero"]["state"], by_acct["acct-c-zero"]["windows"]),
            (False, "exhausted", {"5h": 80, "7d": 0}),
        )
        self.assertEqual(
            (by_acct["acct-g-ok"]["paid"], by_acct["acct-g-ok"]["state"], by_acct["acct-g-ok"]["windows"]),
            (False, "enough", {"7d": 50}),
        )

        # Subscription row with negative remaining stays unknown (not turned into empty-window exhausted).
        by_neg_rem, _accounts, _gen, fresh = _extract_accounts([
            _sub_window_row("codex", "acct-c-neg", "5h", 0.8, read_at=FRESH_TS),
            _sub_window_row("codex", "acct-c-neg", "7d", -0.2, read_at=FRESH_TS),
        ])
        self.assertTrue(fresh)
        self.assertFalse(by_neg_rem["acct-c-neg"]["paid"])
        self.assertEqual(by_neg_rem["acct-c-neg"]["state"], "unknown")
        self.assertEqual(by_neg_rem["acct-c-neg"]["windows"], {"5h": 80})

        # Subscription lane receiving a fresh balance row with a negative balance stays unknown (paid is False).
        for lane_name in ("codex", "grok", "custom-sub"):
            with self.subTest(lane=lane_name):
                by_sub_bal, _accounts, _gen, fresh = _extract_accounts([
                    _balance_row(lane_name, "acct-sub-negbal", -10.0, read_at=FRESH_TS, held=True),
                ])
                self.assertTrue(fresh)
                row = by_sub_bal["acct-sub-negbal"]
                self.assertFalse(row["paid"])
                self.assertEqual(row["state"], "unknown")
                self.assertEqual(row["windows"], {})
                self.assertEqual(row.get("capacity_unavailable"), "unknown")


if __name__ == "__main__":
    unittest.main()
