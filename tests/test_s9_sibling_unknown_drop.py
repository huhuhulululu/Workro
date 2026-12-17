"""Sprint-9 s9-sibling-unknown-drop: drop unknown subscription rows with no parsed windows when a fresh, fully parsed sibling of the same provider exists (synthetic data only)."""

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
from tests._helpers_route import build_env, limits as route_limits, make_lane, make_node, make_rating
from workro import gateway_snapshot, readings
from workro.route import AccountReading, may_choose_paid, parse_accounts, parse_paid_register, parse_windows_spec, route

NOW_DT = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
NOW_ISO = "2026-12-09T17:48:00Z"
FRESH_TS = "2026-12-09T17:47:29Z"
EXACT_600S_TS = "2026-12-09T17:38:00Z"
STALE_601S_TS = "2026-12-09T17:37:59Z"
FUTURE_60S_TS = "2026-12-09T17:49:00Z"
FUTURE_61S_TS = "2026-12-09T17:49:01Z"
RESET_FUTURE = "2026-12-10T12:00:00Z"
RESET_SHORT = "12-10T12:00Z"

READINGS_MAP = {
    "lanes": {
        "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
        "grok": {"group": "xai", "required_windows": ["7d"]},
        "cursor": {"group": "cursor", "required_windows": ["cursor_models"]},
        "claude": {"group": "anthropic", "required_windows": ["7d"]},
        "agy": {"group": "google", "required_windows": ["5h", "7d"]},
        "openai": {"group": "openai", "family": "openai", "paid": True, "required_windows": ["balance"]},
        "anthropic": {"group": "anthropic", "family": "anthropic", "paid": True, "required_windows": ["balance"]},
        "gemini": {"group": "google", "family": "google", "paid": True, "required_windows": ["balance"]},
    },
    "providers": {
        "bob": {
            "lane": "bob",
            "family": "openai",
            "group": "openai",
            "paid": True,
            "required_windows": ["balance"],
        },
        "claude-paid": {
            "lane": "claude-paid",
            "family": "anthropic",
            "group": "anthropic",
            "paid": True,
            "required_windows": ["balance"],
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
    "xai": ["xai"],
    "cursor": ["cursor"],
    "anthropic": ["anthropic"],
    "google": ["google"],
    "Gemini Models": ["google"],
    "Claude and GPT models": ["anthropic"],
}


def _summary_text(rows, *, generated_at=FRESH_TS):
    header = (
        f"实时余量（阈值 10%，生成于 {generated_at}）\n"
        "通道       账户      关键窗口剩余                       状态     重置/恢复      来源\n"
    )
    return header + "".join(rows)


def _sum_codex_ok(account, *, w5=80, w7=60):
    return f"codex    {account:<8s}  5 hours {w5}% · 7 days {w7}%         可用     {RESET_SHORT} 实测/remote\n"


def _sum_codex_exhausted(account, *, w5=100, w7=0, status="暂停"):
    return f"codex    {account:<8s}  5 hours {w5}% · 7 days {w7}%         {status}     {RESET_SHORT} 实测/remote\n"


def _sum_unknown(channel, account, *, detail="-"):
    return f"{channel:<8s} {account:<8s}  {detail:<34s} 未知     -            实测/remote\n"


def _sum_paid(channel, account, *, detail="余额≈$25.00（网关估）", status="可用"):
    return f"{channel:<8s} {account:<8s}  {detail:<34s} {status}     -            实测/remote\n"


def _gw_codex(user, *, w5=80, w7=60, read_at=FRESH_TS, resets_at=RESET_FUTURE, held=False, extra=None):
    entry = {
        "provider": "codex",
        "user": user,
        "readAt": read_at,
        "kind": "subscription",
        "windows": [
            {"name": "5 hours", "remaining": w5, "resetsAt": resets_at},
            {"name": "7 days", "remaining": w7, "resetsAt": resets_at},
        ],
    }
    if held:
        entry["until"] = "2026-12-09T10:00:00Z"
    if extra:
        entry.update(extra)
    return entry


def _gw_unknown_sub(provider, user, *, read_at=FRESH_TS, windows=None, extra=None):
    entry = {
        "provider": provider,
        "user": user,
        "readAt": read_at,
        "kind": "subscription",
        "windows": [] if windows is None else windows,
    }
    if extra:
        entry.update(extra)
    return entry


def _gw_paid(provider, user, balance, *, read_at=FRESH_TS, include_balance=True, extra=None):
    entry = {
        "provider": provider,
        "user": user,
        "readAt": read_at,
        "kind": "balance",
    }
    if include_balance:
        entry["balance"] = balance
    if extra:
        entry.update(extra)
    return entry


def _run_capacity_snapshot(summary_text, *, now=NOW_DT, capacity_rc=0, rmap_doc=None):
    with config_test_dir() as raw_tmp:
        root = Path(os.path.realpath(raw_tmp))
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
        cap_script = cfg_dir / "capacity.sh"
        cap_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        cap_script.chmod(0o755)
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(home_dir),
            "WORKRO_CONFIG_DIR": str(cfg_dir),
            "WORKRO_CAPACITY_SCRIPT": str(cap_script),
        }
        with patch.dict(os.environ, env, clear=True):
            return readings.snapshot(
                limits_path=limits_path,
                now=now,
                run_cmd=ps_runner(capacity_out=summary_text, capacity_rc=capacity_rc),
            )


def _run_gateway_snapshot(raw_quota_entries, *, now=NOW_DT, rmap_doc=None):
    with config_test_dir() as raw_tmp:
        root = Path(os.path.realpath(raw_tmp))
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
                now=now,
                run_cmd=ps_runner(),
                gateway_runner=gw_runner,
            )


def _route_lanes(*, bob_priority=1, codex_priority=0, bob_placement="local"):
    return [
        make_lane("codex-local", agent="codex", account_lane="codex", priority=codex_priority),
        make_lane("bob-local", agent="codex", account_lane="bob", placement=bob_placement, priority=bob_priority),
        make_lane("openai-paid", agent="codex", account_lane="openai", priority=2),
        make_lane("grok-local", agent="grok", account_lane="grok", priority=3),
        make_lane("cursor-local", agent="cursor", account_lane="cursor", priority=4),
        make_lane("claude-local", agent="claude", account_lane="claude", priority=5),
        make_lane("claude-paid", agent="claude", account_lane="claude-paid", priority=6),
        make_lane("agy-local", agent="agy", account_lane="agy", priority=7),
    ]


def _route_env(
    accounts,
    *,
    group_members=None,
    paid_accounts=None,
    taken_at=FRESH_TS,
    bob_priority=1,
    codex_priority=0,
    bob_placement="local",
    extra_limits=None,
    plane_caps=None,
):
    rating = make_rating("rate-codex", agent="codex", family="openai", group="openai")
    config, snapshot = build_env(
        [rating],
        _route_lanes(bob_priority=bob_priority, codex_priority=codex_priority, bob_placement=bob_placement),
        accounts,
        groups=copy.deepcopy(GROUPS),
        group_members=group_members,
        paid_accounts=paid_accounts,
        account_windows=copy.deepcopy(ACCOUNT_WINDOWS),
        taken_at=taken_at,
        readings_map=copy.deepcopy(READINGS_MAP),
    )
    if extra_limits is not None or plane_caps is not None:
        config["limits"] = route_limits(freshness_s=600, plane_caps=plane_caps, extra=extra_limits)
    return config, snapshot


class SiblingUnknownDropAcceptanceTests(unittest.TestCase):
    """Enumerated acceptance cases 1..5 for s9-sibling-unknown-drop."""

    def test_1_four_healthy_codex_plus_one_unknown_no_windows_yields_four_healthy_rows(self):
        # Capacity summary path: 4 healthy codex + 1 unknown codex with no parsed windows.
        for label, unknown_detail in (("dash", "-"), ("explicit-dash-windows", "5 hours - · 7 days -")):
            with self.subTest(path="summary", detail=label):
                text = _summary_text([
                    _sum_codex_ok("acct-c1", w5=95, w7=80),
                    _sum_codex_ok("acct-c2", w5=90, w7=70),
                    _sum_codex_ok("acct-c3", w5=85, w7=60),
                    _sum_codex_ok("acct-c4", w5=80, w7=50),
                    _sum_unknown("codex", "acct-c5", detail=unknown_detail),
                ])
                direct = readings.parse_capacity_summary(text, now=NOW_DT, freshness_s=600, readings_map=READINGS_MAP)
                self.assertEqual([r["account"] for r in direct], ["acct-c1", "acct-c2", "acct-c3", "acct-c4"])

                snap = _run_capacity_snapshot(text)
                self.assertNotIn("reason", snap)
                self.assertTrue(snap["capacity_fresh"])
                self.assertEqual([r["account"] for r in snap["accounts"]], ["acct-c1", "acct-c2", "acct-c3", "acct-c4"])
                self.assertNotIn("acct-c5", {k["account"] for k in snap["key_allow"]})

                config, _ = _route_env(snap["accounts"])
                parsed = parse_accounts(
                    snap["accounts"], config["routing"], config["lanes"],
                    now=NOW_ISO, readings_map=config["readings_map"],
                )
                self.assertIsNotNone(parsed)
                self.assertEqual([item.account for item in parsed], ["acct-c1", "acct-c2", "acct-c3", "acct-c4"])
                self.assertTrue(all(item.state == "enough" and item.paid is False for item in parsed))

                # Negative proof: without dropping acct-c5, route.parse_accounts voids the entire list.
                with_unknown = list(snap["accounts"]) + [{
                    "lane": "codex", "account": "acct-c5", "family": "openai", "group": "openai",
                    "paid": False, "state": "unknown", "windows": {"5h": None, "7d": None},
                    "cooldown_until": None, "reset_at": None,
                }]
                self.assertIsNone(parse_accounts(
                    with_unknown, config["routing"], config["lanes"],
                    now=NOW_ISO, readings_map=config["readings_map"],
                ))

        # Gateway snapshot path: 4 healthy codex + 1 unknown codex with no parsed windows.
        healthy_users = ["user-c1", "user-c2", "user-c3", "user-c4"]
        healthy_ids = [gateway_snapshot.code("codex", u) for u in healthy_users]
        unknown_id = gateway_snapshot.code("codex", "user-c5")
        for label, unknown_entry in (
            ("empty-windows-fresh", _gw_unknown_sub("codex", "user-c5", read_at=FRESH_TS, windows=[])),
            ("empty-windows-untimed", _gw_unknown_sub("codex", "user-c5", read_at=None, windows=[])),
            ("empty-windows-stale-ts", _gw_unknown_sub("codex", "user-c5", read_at=STALE_601S_TS, windows=[])),
            ("unparsed-remaining-none", _gw_unknown_sub(
                "codex", "user-c5", read_at=FRESH_TS,
                windows=[{"name": "5 hours", "remaining": None}],
            )),
            ("revoked-empty-windows", _gw_unknown_sub(
                "codex", "user-c5", read_at=FRESH_TS, windows=[], extra={"revoked": True},
            )),
        ):
            with self.subTest(path="gateway", variant=label):
                entries = [_gw_codex(u, w5=90 - i * 5, w7=75 - i * 5) for i, u in enumerate(healthy_users)]
                entries.append(unknown_entry)
                snap = _run_gateway_snapshot(entries)
                self.assertNotIn("reason", snap)
                self.assertTrue(snap["capacity_fresh"])
                self.assertEqual([r["account"] for r in snap["accounts"]], healthy_ids)
                self.assertNotIn(unknown_id, {k["account"] for k in snap["key_allow"]})

                config, _ = _route_env(snap["accounts"])
                parsed = parse_accounts(
                    snap["accounts"], config["routing"], config["lanes"],
                    now=NOW_ISO, readings_map=config["readings_map"],
                )
                self.assertIsNotNone(parsed)
                self.assertEqual([item.account for item in parsed], healthy_ids)

        # AGY provider sibling drop (provider key must not split on group):
        # Capacity summary: acct-a1 (group='Gemini Models', state='enough') + acct-a2 (detail='-', status='未知', group='unknown').
        for label, agy_ok_line in (
            (
                "report-short",
                "agy      acct-a1   Gemini Models/5h 80% · Gemini Models/weekly 70% · 够用的组：Gemini Models 可用     -            实测/agy\n",
            ),
            (
                "report-with-breakdown",
                "agy      acct-a1   Gemini Models/5h 80% · Gemini Models/weekly 70% · 够用的组：Gemini Models（Gemini Models 确认够用） 可用     -            实测/agy\n",
            ),
        ):
            with self.subTest(path="summary-agy-sibling", variant=label):
                agy_text = _summary_text([
                    agy_ok_line,
                    _sum_unknown("agy", "acct-a2", detail="-"),
                ])
                direct_agy = readings.parse_capacity_summary(
                    agy_text, now=NOW_DT, freshness_s=600, readings_map=READINGS_MAP,
                )
                self.assertEqual(
                    [(r["lane"], r["account"], r["group"], r["state"], r["windows"]) for r in direct_agy],
                    [("agy", "acct-a1", "Gemini Models", "enough", {"5h": 80, "7d": 70})],
                )
                agy_snap = _run_capacity_snapshot(agy_text)
                self.assertTrue(agy_snap["capacity_fresh"])
                self.assertEqual([r["account"] for r in agy_snap["accounts"]], ["acct-a1"])

                agy_cfg, _ = _route_env(agy_snap["accounts"])
                agy_parsed = parse_accounts(
                    agy_snap["accounts"], agy_cfg["routing"], agy_cfg["lanes"],
                    now=NOW_ISO, readings_map=agy_cfg["readings_map"],
                )
                self.assertIsNotNone(agy_parsed)
                self.assertEqual([(item.account, item.group, item.state) for item in agy_parsed],
                                 [("acct-a1", "Gemini Models", "enough")])

                # Negative proof: keeping acct-a2 (group='unknown', state='unknown') voids route.parse_accounts.
                with_agy_unknown = list(agy_snap["accounts"]) + [{
                    "lane": "agy", "account": "acct-a2", "family": "google", "group": "unknown",
                    "paid": False, "state": "unknown", "windows": {"5h": None, "7d": None},
                    "cooldown_until": None, "reset_at": None,
                }]
                self.assertIsNone(parse_accounts(
                    with_agy_unknown, agy_cfg["routing"], agy_cfg["lanes"],
                    now=NOW_ISO, readings_map=agy_cfg["readings_map"],
                ))

        # Gateway path for AGY: acct-a1 measured Gemini Models/5h & weekly + acct-a2 window=None (group='google').
        raw_agy_gw = [
            {
                "channel": "agy", "account": "acct-a1", "window": "Gemini Models/5h", "kind": "subscription",
                "remaining": 0.8, "resets_at": RESET_FUTURE, "held": False,
                "read_at": FRESH_TS, "source": "measured", "origin": "gateway",
            },
            {
                "channel": "agy", "account": "acct-a1", "window": "Gemini Models/weekly", "kind": "subscription",
                "remaining": 0.7, "resets_at": RESET_FUTURE, "held": False,
                "read_at": FRESH_TS, "source": "measured", "origin": "gateway",
            },
            {
                "channel": "agy", "account": "acct-a2", "window": None, "kind": "subscription",
                "remaining": None, "resets_at": None, "held": False,
                "read_at": FRESH_TS, "source": "measured", "origin": "gateway",
            },
        ]
        agy_gw_accounts, _gen, agy_gw_fresh = readings._accounts_from_gateway_snapshot(
            {"sources": {"quota": {"status": "ok"}, "agy": {"status": "ok"}}, "quota": raw_agy_gw},
            READINGS_MAP, NOW_DT, 600,
        )
        self.assertTrue(agy_gw_fresh)
        self.assertEqual(
            [(r["lane"], r["account"], r["group"], r["state"], r["windows"]) for r in agy_gw_accounts],
            [("agy", "acct-a1", "Gemini Models", "enough", {"5h": 80, "7d": 70})],
        )
        agy_gw_cfg, _ = _route_env(agy_gw_accounts)
        agy_gw_parsed = parse_accounts(
            agy_gw_accounts, agy_gw_cfg["routing"], agy_gw_cfg["lanes"],
            now=NOW_ISO, readings_map=agy_gw_cfg["readings_map"],
        )
        self.assertIsNotNone(agy_gw_parsed)
        self.assertEqual([(item.account, item.group, item.state) for item in agy_gw_parsed],
                         [("acct-a1", "Gemini Models", "enough")])
        # Negative proof: keeping acct-a2 under group='google' with empty windows voids route.parse_accounts.
        self.assertIsNone(parse_accounts(
            list(agy_gw_accounts) + [{
                "lane": "agy", "account": "acct-a2", "family": "google", "group": "google",
                "paid": False, "state": "unknown", "windows": {}, "cooldown_until": None, "reset_at": None,
            }],
            agy_gw_cfg["routing"], agy_gw_cfg["lanes"],
            now=NOW_ISO, readings_map=agy_gw_cfg["readings_map"],
        ))

    def test_2_remaining_subscriptions_route_subscription_first_no_paid_while_usable(self):
        # Capacity summary: 3 exhausted + 1 usable codex + 1 unknown codex + registered bob paid (even higher lane priority).
        text = _summary_text([
            _sum_codex_exhausted("acct-c1", w5=100, w7=0),
            _sum_codex_exhausted("acct-c2", w5=0, w7=0),
            _sum_codex_exhausted("acct-c3", w5=100, w7=0),
            _sum_codex_ok("acct-c4", w5=85, w7=55),
            _sum_unknown("codex", "acct-c5"),
            _sum_paid("bob", "acct-b1", detail="余额≈$25.00（网关估）"),
        ])
        snap = _run_capacity_snapshot(text)
        self.assertTrue(snap["capacity_fresh"])
        self.assertEqual(
            [r["account"] for r in snap["accounts"] if r["lane"] == "codex"],
            ["acct-c1", "acct-c2", "acct-c3", "acct-c4"],
        )

        config, snapshot = _route_env(
            snap["accounts"],
            group_members={"openai": ["acct-c1", "acct-c2", "acct-c3", "acct-c4"]},
            paid_accounts={"openai": ["acct-b1"]},
            taken_at=snap["taken_at"],
            bob_priority=0,
            codex_priority=5,
        )
        parsed = parse_accounts(
            snap["accounts"], config["routing"], config["lanes"],
            now=NOW_ISO, readings_map=config["readings_map"],
        )
        self.assertIsNotNone(parsed)
        bob_reading = next(item for item in parsed if item.account == "acct-b1")
        self.assertFalse(may_choose_paid(
            bob_reading,
            parsed,
            ("acct-c1", "acct-c2", "acct-c3", "acct-c4"),
            parse_paid_register(config["routing"]),
            parse_windows_spec(config["routing"]),
            config["routing"]["groups"],
            readings_map=config["readings_map"],
        ))
        res = route(make_node(), config, snapshot, NOW_ISO)
        self.assertEqual((res.get("lane_id"), res.get("account"), res.get("paid")), ("codex-local", "acct-c4", False), res)
        self.assertIn(
            {"cand": "bob-local/model-m1/acct-b1", "reason": "subscription_not_exhausted"},
            res.get("excluded") or [],
        )

        # Gateway snapshot: 4 usable codex + 1 unknown codex + registered bob paid -> routes subscription first.
        healthy_users = ["user-c1", "user-c2", "user-c3", "user-c4"]
        healthy_ids = [gateway_snapshot.code("codex", u) for u in healthy_users]
        bob_id = gateway_snapshot.code("bob", "user-b1")
        gw_snap = _run_gateway_snapshot([
            _gw_codex("user-c1", w5=0, w7=0, held=True),
            _gw_codex("user-c2", w5=0, w7=0, held=True),
            _gw_codex("user-c3", w5=0, w7=0, held=True),
            _gw_codex("user-c4", w5=90, w7=70),
            _gw_unknown_sub("codex", "user-c5"),
            _gw_paid("bob", "user-b1", 25.0),
        ])
        self.assertTrue(gw_snap["capacity_fresh"])
        self.assertEqual([r["account"] for r in gw_snap["accounts"] if r["lane"] == "codex"], healthy_ids)

        gw_config, gw_route_snap = _route_env(
            gw_snap["accounts"],
            group_members={"openai": healthy_ids},
            paid_accounts={"openai": [bob_id]},
            taken_at=gw_snap["taken_at"],
            bob_priority=0,
            codex_priority=5,
        )
        gw_parsed = parse_accounts(
            gw_snap["accounts"], gw_config["routing"], gw_config["lanes"],
            now=NOW_ISO, readings_map=gw_config["readings_map"],
        )
        self.assertIsNotNone(gw_parsed)
        gw_bob = next(item for item in gw_parsed if item.account == bob_id)
        self.assertFalse(may_choose_paid(
            gw_bob,
            gw_parsed,
            tuple(healthy_ids),
            parse_paid_register(gw_config["routing"]),
            parse_windows_spec(gw_config["routing"]),
            gw_config["routing"]["groups"],
            readings_map=gw_config["readings_map"],
        ))
        gw_res = route(make_node(), gw_config, gw_route_snap, NOW_ISO)
        self.assertEqual((gw_res.get("lane_id"), gw_res.get("account"), gw_res.get("paid")),
                         ("codex-local", healthy_ids[3], False), gw_res)

    def test_3_all_healthy_siblings_exhausted_plus_one_unknown_bob_eligible_via_may_choose_paid_and_s9unr3_regression(self):
        # Mandatory s9unr3 money-path regression (issue 274 comment 7804630481, synthetic rows):
        # 4 exhausted codex + 1 unknown codex (no parsed windows) + grok (7d-only) + cursor (cursor_models-only)
        # + bob positive balances + negative/paused paid rows (no healthy claude reading).
        # Post-parse guards append both an unknown empty-window claude reading and a paid reading in
        # unregistered group 'ghost' (with a balance, and again exhausted with empty windows).
        summary_s9unr3_rows = [
            _sum_codex_exhausted("acct-c1", w5=100, w7=0, status="暂停"),
            _sum_codex_exhausted("acct-c2", w5=0, w7=0, status="暂停"),
            _sum_codex_exhausted("acct-c3", w5=100, w7=0, status="余量低"),
            _sum_codex_exhausted("acct-c4", w5=5, w7=0, status="暂停"),
            _sum_unknown("codex", "acct-c5"),
            f"grok     acct-g1   7 days 60%                         可用     {RESET_SHORT} 实测/remote\n",
            f"cursor   acct-u1   Cursor Models 50%                  可用     {RESET_SHORT} 实测/remote\n",
            _sum_paid("bob", "acct-b1", detail="余额≈$25.00（网关估）", status="可用"),
            _sum_paid("bob", "acct-b2", detail="余额≈$12.50（网关估）", status="可用"),
            _sum_paid("openai", "acct-p1", detail="余额≈-$1.00（网关估）", status="暂停"),
            _sum_paid("claude-paid", "acct-p2", detail="余额≈$0.00（网关估）", status="暂停"),
        ]
        snap_sum = _run_capacity_snapshot(_summary_text(summary_s9unr3_rows))
        self.assertTrue(snap_sum["capacity_fresh"])
        self.assertEqual(
            [r["account"] for r in snap_sum["accounts"] if r["lane"] == "codex"],
            ["acct-c1", "acct-c2", "acct-c3", "acct-c4"],
        )
        self._assert_s9unr3_paid_selection_and_guards(
            snap_sum,
            codex_ids=("acct-c1", "acct-c2", "acct-c3", "acct-c4"),
            dropped_id="acct-c5",
            bob_ids=("acct-b1", "acct-b2"),
            extra_members={"xai": ["acct-g1"], "cursor": ["acct-u1"]},
            label="summary",
        )

        # End-to-end summary check with a lone unknown empty-window Claude row present in the snapshot:
        # unknown codex is dropped, lone unknown claude is kept -> parse_accounts is None and bob is blocked.
        snap_sum_with_unk_claude = _run_capacity_snapshot(
            _summary_text(summary_s9unr3_rows + [_sum_unknown("claude", "acct-a-unk", detail="-")])
        )
        self.assertNotIn("acct-c5", {r["account"] for r in snap_sum_with_unk_claude["accounts"]})
        self.assertIn("acct-a-unk", {r["account"] for r in snap_sum_with_unk_claude["accounts"]})
        sum_unk_cfg, sum_unk_route_snap = _route_env(
            snap_sum_with_unk_claude["accounts"],
            group_members={"openai": ["acct-c1", "acct-c2", "acct-c3", "acct-c4"], "xai": ["acct-g1"], "cursor": ["acct-u1"]},
            paid_accounts={"openai": ["acct-b1", "acct-b2"]},
            taken_at=snap_sum_with_unk_claude["taken_at"],
        )
        self.assertIsNone(parse_accounts(
            snap_sum_with_unk_claude["accounts"], sum_unk_cfg["routing"], sum_unk_cfg["lanes"],
            now=NOW_ISO, readings_map=sum_unk_cfg["readings_map"],
        ))
        self.assertEqual(route(make_node(), sum_unk_cfg, sum_unk_route_snap, NOW_ISO).get("reason"), "no_legal_candidate")

        # Same s9unr3 money-path regression driven end-to-end through gateway snapshot (including fresh negative paid balance -> empty windows exhausted).
        codex_users = ["user-c1", "user-c2", "user-c3", "user-c4"]
        codex_ids = tuple(gateway_snapshot.code("codex", u) for u in codex_users)
        dropped_id = gateway_snapshot.code("codex", "user-c5")
        bob_ids = (gateway_snapshot.code("bob", "user-b1"), gateway_snapshot.code("bob", "user-b2"))
        grok_id = gateway_snapshot.code("grok", "user-g1")
        cursor_id = gateway_snapshot.code("cursor", "user-u1")
        claude_unk_id = gateway_snapshot.code("claude", "user-a-unk")

        gw_s9unr3_entries = [
            _gw_codex("user-c1", w5=100, w7=0, held=True),
            _gw_codex("user-c2", w5=0, w7=0, held=True),
            _gw_codex("user-c3", w5=100, w7=0, held=True),
            _gw_codex("user-c4", w5=5, w7=0, held=True),
            _gw_unknown_sub("codex", "user-c5", windows=[]),
            {
                "provider": "grok", "user": "user-g1", "readAt": FRESH_TS, "kind": "subscription",
                "windows": [{"name": "7 days", "remaining": 60, "resetsAt": RESET_FUTURE}],
            },
            {
                "provider": "cursor", "user": "user-u1", "readAt": FRESH_TS, "kind": "subscription",
                "windows": [{"name": "cursor_models", "remaining": 50, "resetsAt": RESET_FUTURE}],
            },
            _gw_paid("bob", "user-b1", 25.0),
            _gw_paid("bob", "user-b2", 12.5),
            _gw_paid("openai", "user-p1", -1.0, extra={"until": "2026-12-09T10:00:00Z"}),
            _gw_paid("claude-paid", "user-p2", -0.5, extra={"until": "2026-12-09T10:00:00Z"}),
        ]
        gw_snap = _run_gateway_snapshot(gw_s9unr3_entries)
        self.assertTrue(gw_snap["capacity_fresh"])
        self.assertEqual([r["account"] for r in gw_snap["accounts"] if r["lane"] == "codex"], list(codex_ids))
        self.assertNotIn(dropped_id, {r["account"] for r in gw_snap["accounts"]})
        self._assert_s9unr3_paid_selection_and_guards(
            gw_snap,
            codex_ids=codex_ids,
            dropped_id=dropped_id,
            bob_ids=bob_ids,
            extra_members={"xai": [grok_id], "cursor": [cursor_id]},
            label="gateway",
        )

        # End-to-end gateway check with a lone unknown empty-window Claude row in the snapshot.
        gw_snap_with_unk_claude = _run_gateway_snapshot(
            gw_s9unr3_entries + [_gw_unknown_sub("claude", "user-a-unk", windows=[])]
        )
        self.assertNotIn(dropped_id, {r["account"] for r in gw_snap_with_unk_claude["accounts"]})
        self.assertIn(claude_unk_id, {r["account"] for r in gw_snap_with_unk_claude["accounts"]})
        gw_unk_cfg, gw_unk_route_snap = _route_env(
            gw_snap_with_unk_claude["accounts"],
            group_members={"openai": list(codex_ids), "xai": [grok_id], "cursor": [cursor_id]},
            paid_accounts={"openai": list(bob_ids)},
            taken_at=gw_snap_with_unk_claude["taken_at"],
        )
        self.assertIsNone(parse_accounts(
            gw_snap_with_unk_claude["accounts"], gw_unk_cfg["routing"], gw_unk_cfg["lanes"],
            now=NOW_ISO, readings_map=gw_unk_cfg["readings_map"],
        ))
        self.assertEqual(route(make_node(), gw_unk_cfg, gw_unk_route_snap, NOW_ISO).get("reason"), "no_legal_candidate")

    def _assert_s9unr3_paid_selection_and_guards(self, snap, *, codex_ids, dropped_id, bob_ids, extra_members, label):
        group_members = {"openai": list(codex_ids), **extra_members}
        config, route_snap = _route_env(
            snap["accounts"],
            group_members=group_members,
            paid_accounts={"openai": list(bob_ids)},
            taken_at=snap["taken_at"],
        )
        parsed = parse_accounts(
            snap["accounts"], config["routing"], config["lanes"],
            now=NOW_ISO, readings_map=config["readings_map"],
        )
        self.assertIsNotNone(parsed, label)
        bob_reading = next(item for item in parsed if item.account == bob_ids[0])
        paid_reg = parse_paid_register(config["routing"])
        win_spec = parse_windows_spec(config["routing"])
        groups_cfg = config["routing"]["groups"]
        rmap_cfg = config["readings_map"]
        self.assertTrue(
            may_choose_paid(
                bob_reading,
                parsed,
                tuple(codex_ids),
                paid_reg,
                win_spec,
                groups_cfg,
                readings_map=rmap_cfg,
            ),
            label,
        )

        # Positive money-path pick: all 4 healthy codex siblings exhausted -> bob chosen.
        res = route(make_node(), config, route_snap, NOW_ISO)
        self.assertEqual((res.get("lane_id"), res.get("paid"), res.get("group")), ("bob-local", True, "openai"), (label, res))
        self.assertIn(res.get("account"), bob_ids, (label, res))

        # s9unr3 issue 274 comment 7804630481 post-parse guards:
        # Append both an unknown empty-window Claude reading and a paid reading in unregistered group 'ghost',
        # testing the ghost row with a balance and again exhausted with empty windows.
        unknown_empty_claude = AccountReading(
            "claude", "acct-claude-unk", "anthropic", "anthropic", False, "unknown", (),
        )
        ghost_cases = (
            (
                "ghost-with-balance",
                AccountReading("bob", "acct-ghost-bal", "openai", "ghost", True, "enough", (("balance", 25.0),)),
                {
                    "lane": "bob", "account": "acct-ghost-bal", "family": "openai", "group": "ghost",
                    "paid": True, "state": "enough", "windows": {"balance": 25.0},
                    "cooldown_until": None, "reset_at": None,
                },
            ),
            (
                "ghost-exhausted-empty",
                AccountReading("bob", "acct-ghost-exh", "openai", "ghost", True, "exhausted", ()),
                {
                    "lane": "bob", "account": "acct-ghost-exh", "family": "openai", "group": "ghost",
                    "paid": True, "state": "exhausted", "windows": {},
                    "cooldown_until": None, "reset_at": None,
                },
            ),
        )
        self.assertFalse(
            may_choose_paid(
                bob_reading, parsed + (unknown_empty_claude,), tuple(codex_ids),
                paid_reg, win_spec, groups_cfg, readings_map=rmap_cfg,
            ),
            (label, "unknown-empty-claude-alone"),
        )
        for ghost_label, ghost_reading, ghost_raw in ghost_cases:
            with self.subTest(path=label, s9unr3_ghost=ghost_label):
                # Combined append (unknown empty-window Claude + ghost paid): paid selection must stay refused.
                combined = parsed + (unknown_empty_claude, ghost_reading)
                self.assertFalse(may_choose_paid(
                    bob_reading, combined, tuple(codex_ids),
                    paid_reg, win_spec, groups_cfg, readings_map=rmap_cfg,
                ))
                self.assertFalse(may_choose_paid(
                    ghost_reading, combined, tuple(codex_ids),
                    paid_reg, win_spec, groups_cfg, readings_map=rmap_cfg,
                ))
                # Ghost alone after parsing: unregistered ghost itself is never selectable, while bob in configured
                # group openai remains eligible under may_choose_paid; pre-parse parse_accounts still fails closed.
                with_ghost = parsed + (ghost_reading,)
                self.assertFalse(may_choose_paid(
                    ghost_reading, with_ghost, tuple(codex_ids),
                    paid_reg, win_spec, groups_cfg, readings_map=rmap_cfg,
                ))
                self.assertTrue(may_choose_paid(
                    bob_reading, with_ghost, tuple(codex_ids),
                    paid_reg, win_spec, groups_cfg, readings_map=rmap_cfg,
                ))
                raw_with_ghost = list(snap["accounts"]) + [ghost_raw]
                self.assertIsNone(parse_accounts(
                    raw_with_ghost, config["routing"], config["lanes"],
                    now=NOW_ISO, readings_map=rmap_cfg,
                ))
                ghost_cfg, ghost_route_snap = _route_env(
                    raw_with_ghost,
                    group_members=group_members,
                    paid_accounts={"openai": list(bob_ids)},
                    taken_at=snap["taken_at"],
                )
                self.assertEqual(
                    route(make_node(), ghost_cfg, ghost_route_snap, NOW_ISO).get("reason"),
                    "no_legal_candidate",
                )

        # Guard 1: lane inflight cap on bob-local blocks paid selection.
        capped_cfg, capped_snap = _route_env(
            snap["accounts"],
            group_members=group_members,
            paid_accounts={"openai": list(bob_ids)},
            taken_at=snap["taken_at"],
            extra_limits={"max_inflight_dispatches_by_lane": {"value": {"bob-local": 1}}},
        )
        capped_res = route(make_node(), capped_cfg, capped_snap, NOW_ISO, inflight_by_lane={"bob-local": 1})
        self.assertEqual(capped_res.get("reason"), "no_legal_candidate", (label, capped_res))
        self.assertIn(
            {"cand": "bob-local/model-m1", "reason": "lane_inflight_cap"},
            capped_res.get("excluded") or [],
        )

        # Guard 2: plane cap on non-local bob lane blocks paid selection.
        plane_cfg, plane_snap = _route_env(
            snap["accounts"],
            group_members=group_members,
            paid_accounts={"openai": list(bob_ids)},
            taken_at=snap["taken_at"],
            bob_placement="remote-a",
            plane_caps={"cloud": 3, "remote": 1, "vm": 3, "local": 3},
        )
        plane_res = route(make_node(), plane_cfg, plane_snap, NOW_ISO, inflight_by_plane={"remote": 1})
        self.assertEqual(plane_res.get("reason"), "no_legal_candidate", (label, plane_res))
        self.assertIn(
            {"cand": "bob-local/model-m1", "reason": "plane_inflight_cap"},
            plane_res.get("excluded") or [],
        )

        # Guard 3: bob not registered in paid_accounts -> may_choose_paid is False, bob refused.
        unreg_cfg, unreg_snap = _route_env(
            snap["accounts"],
            group_members=group_members,
            paid_accounts={"openai": ["acct-unregistered-other"]},
            taken_at=snap["taken_at"],
        )
        self.assertFalse(may_choose_paid(
            bob_reading,
            parsed,
            tuple(codex_ids),
            parse_paid_register(unreg_cfg["routing"]),
            parse_windows_spec(unreg_cfg["routing"]),
            unreg_cfg["routing"]["groups"],
            readings_map=unreg_cfg["readings_map"],
        ))
        unreg_res = route(make_node(), unreg_cfg, unreg_snap, NOW_ISO)
        self.assertEqual(unreg_res.get("reason"), "no_legal_candidate", (label, unreg_res))
        self.assertIn(
            {"cand": f"bob-local/model-m1/{bob_ids[0]}", "reason": "subscription_not_exhausted"},
            unreg_res.get("excluded") or [],
        )

        # Guard 4: if group_members still includes the dropped account, existing may_choose_paid refuses bob.
        five_members_cfg, five_members_snap = _route_env(
            snap["accounts"],
            group_members={"openai": [*codex_ids, dropped_id], **extra_members},
            paid_accounts={"openai": list(bob_ids)},
            taken_at=snap["taken_at"],
        )
        self.assertFalse(may_choose_paid(
            bob_reading,
            parsed,
            (*codex_ids, dropped_id),
            parse_paid_register(five_members_cfg["routing"]),
            parse_windows_spec(five_members_cfg["routing"]),
            five_members_cfg["routing"]["groups"],
            readings_map=five_members_cfg["readings_map"],
        ))
        five_res = route(make_node(), five_members_cfg, five_members_snap, NOW_ISO)
        self.assertEqual(five_res.get("reason"), "no_legal_candidate", (label, five_res))

        # Guard 5: negative proof that keeping the dropped unknown codex row voids parse_accounts and blocks bob.
        raw_with_unknown = list(snap["accounts"]) + [{
            "lane": "codex", "account": dropped_id, "family": "openai", "group": "openai",
            "paid": False, "state": "unknown", "windows": {}, "cooldown_until": None, "reset_at": None,
        }]
        self.assertIsNone(parse_accounts(
            raw_with_unknown, config["routing"], config["lanes"],
            now=NOW_ISO, readings_map=config["readings_map"],
        ))

    def test_4_no_healthy_sibling_behaves_exactly_as_base(self):
        # (a) Five unknown codex rows -> all 5 kept, all unknown, parse_accounts is None.
        five_unknown_text = _summary_text([_sum_unknown("codex", f"acct-c{i}") for i in range(1, 6)])
        snap_five = _run_capacity_snapshot(five_unknown_text)
        self.assertEqual([r["account"] for r in snap_five["accounts"]], [f"acct-c{i}" for i in range(1, 6)])
        self.assertTrue(all(r["state"] == "unknown" for r in snap_five["accounts"]))
        cfg_five, _ = _route_env(snap_five["accounts"])
        self.assertIsNone(parse_accounts(
            snap_five["accounts"], cfg_five["routing"], cfg_five["lanes"],
            now=NOW_ISO, readings_map=cfg_five["readings_map"],
        ))

        gw_five_users = [f"user-c{i}" for i in range(1, 6)]
        gw_five = _run_gateway_snapshot([_gw_unknown_sub("codex", u) for u in gw_five_users])
        self.assertEqual(
            [r["account"] for r in gw_five["accounts"]],
            [gateway_snapshot.code("codex", u) for u in gw_five_users],
        )
        self.assertTrue(all(r["state"] == "unknown" for r in gw_five["accounts"]))
        self.assertIsNone(parse_accounts(
            gw_five["accounts"], cfg_five["routing"], cfg_five["lanes"],
            now=NOW_ISO, readings_map=cfg_five["readings_map"],
        ))

        # (b) Lone unknown grok, claude, and agy rows (both alone and alongside 4 healthy codex rows).
        for provider, acct_name in (("grok", "acct-g1"), ("claude", "acct-a1"), ("agy", "acct-y1")):
            with self.subTest(path="summary", lone_provider=provider):
                lone_only = _run_capacity_snapshot(_summary_text([_sum_unknown(provider, acct_name)]))
                self.assertEqual([(r["lane"], r["account"], r["state"]) for r in lone_only["accounts"]],
                                 [(provider, acct_name, "unknown")])

                with_codex_and_bob = _run_capacity_snapshot(_summary_text([
                    _sum_codex_exhausted("acct-c1"),
                    _sum_codex_exhausted("acct-c2"),
                    _sum_codex_exhausted("acct-c3"),
                    _sum_codex_exhausted("acct-c4"),
                    _sum_unknown(provider, acct_name),
                    _sum_paid("bob", "acct-b1"),
                ]))
                by_acct = {r["account"]: r for r in with_codex_and_bob["accounts"]}
                self.assertIn(acct_name, by_acct)
                self.assertEqual(by_acct[acct_name]["state"], "unknown")
                cfg, route_snap = _route_env(
                    with_codex_and_bob["accounts"],
                    group_members={"openai": ["acct-c1", "acct-c2", "acct-c3", "acct-c4"]},
                    paid_accounts={"openai": ["acct-b1"]},
                    taken_at=with_codex_and_bob["taken_at"],
                )
                self.assertIsNone(parse_accounts(
                    with_codex_and_bob["accounts"], cfg["routing"], cfg["lanes"],
                    now=NOW_ISO, readings_map=cfg["readings_map"],
                ))
                res = route(make_node(), cfg, route_snap, NOW_ISO)
                self.assertEqual(res.get("reason"), "no_legal_candidate", res)

            with self.subTest(path="gateway", lone_provider=provider):
                uid = gateway_snapshot.code(provider, f"user-{provider}-1")
                gw_lone = _run_gateway_snapshot([_gw_unknown_sub(provider, f"user-{provider}-1")])
                self.assertEqual([(r["lane"], r["account"], r["state"]) for r in gw_lone["accounts"]],
                                 [(provider, uid, "unknown")])
                gw_with_codex = _run_gateway_snapshot([
                    _gw_codex("user-c1", w5=0, w7=0, held=True),
                    _gw_codex("user-c2", w5=0, w7=0, held=True),
                    _gw_unknown_sub(provider, f"user-{provider}-1"),
                    _gw_paid("bob", "user-b1", 25.0),
                ])
                gw_by = {r["account"]: r for r in gw_with_codex["accounts"]}
                self.assertIn(uid, gw_by)
                self.assertEqual(gw_by[uid]["state"], "unknown")
                gw_cfg, _ = _route_env(gw_with_codex["accounts"])
                self.assertIsNone(parse_accounts(
                    gw_with_codex["accounts"], gw_cfg["routing"], gw_cfg["lanes"],
                    now=NOW_ISO, readings_map=gw_cfg["readings_map"],
                ))

        # (d) Stale sibling (outside freshness: 601s old, future skew +61s) does not count as healthy;
        # exact freshness boundaries (600s old, +60s future) DO count as healthy.
        for label, gen_ts, expect_drop in (
            ("stale-601s", STALE_601S_TS, False),
            ("future-61s", FUTURE_61S_TS, False),
            ("fresh-600s", EXACT_600S_TS, True),
            ("future-60s", FUTURE_60S_TS, True),
        ):
            with self.subTest(path="summary-freshness", case=label):
                text = _summary_text([
                    _sum_codex_ok("acct-c1"),
                    _sum_unknown("codex", "acct-c2"),
                ], generated_at=gen_ts)
                rows = readings.parse_capacity_summary(text, now=NOW_DT, freshness_s=600, readings_map=READINGS_MAP)
                if expect_drop:
                    self.assertEqual([r["account"] for r in rows], ["acct-c1"])
                    self.assertEqual(rows[0]["state"], "enough")
                else:
                    self.assertEqual([r["account"] for r in rows], ["acct-c1", "acct-c2"])
                    self.assertTrue(all(r["state"] == "unknown" for r in rows))

            with self.subTest(path="gateway-freshness", case=label):
                c1_id = gateway_snapshot.code("codex", "user-c1")
                c2_id = gateway_snapshot.code("codex", "user-c2")
                gw_snap = _run_gateway_snapshot([
                    _gw_codex("user-c1", read_at=gen_ts),
                    _gw_unknown_sub("codex", "user-c2", read_at=FRESH_TS),
                ])
                if expect_drop:
                    self.assertTrue(gw_snap["capacity_fresh"])
                    self.assertEqual([r["account"] for r in gw_snap["accounts"]], [c1_id])
                else:
                    if label == "stale-601s":
                        self.assertFalse(gw_snap["capacity_fresh"])
                    self.assertEqual([r["account"] for r in gw_snap["accounts"]], [c1_id, c2_id])
                    self.assertTrue(all(r["state"] == "unknown" for r in gw_snap["accounts"]))
                    gw_cfg, _ = _route_env(gw_snap["accounts"])
                    self.assertIsNone(parse_accounts(
                        gw_snap["accounts"], gw_cfg["routing"], gw_cfg["lanes"],
                        now=NOW_ISO, readings_map=gw_cfg["readings_map"],
                    ))

        # Non-zero capacity script rc forces unknown and must not drop the unknown sibling.
        rc_snap = _run_capacity_snapshot(
            _summary_text([_sum_codex_ok("acct-c1"), _sum_unknown("codex", "acct-c2")]),
            capacity_rc=1,
        )
        self.assertFalse(rc_snap["capacity_fresh"])
        self.assertEqual([r["account"] for r in rc_snap["accounts"]], ["acct-c1", "acct-c2"])
        self.assertTrue(all(r["state"] == "unknown" for r in rc_snap["accounts"]))

        # (e) Partially parsed sibling does NOT count as healthy (both summary and gateway).
        partial_summary_cases = (
            ("missing-7d-available", f"codex    acct-c1   5 hours 80%                        可用     {RESET_SHORT} 实测/remote\n"),
            ("missing-7d-exhausted-0pct", f"codex    acct-c1   5 hours 0%                         暂停     {RESET_SHORT} 实测/remote\n"),
            ("unparsable-7d", f"codex    acct-c1   5 hours 80% · 7 days bad%          可用     {RESET_SHORT} 实测/remote\n"),
            ("exhausted-with-duplicate-unparsable-7d", f"codex    acct-c1   5 hours 0% · 7 days 0% · 7 days -  暂停     {RESET_SHORT} 实测/remote\n"),
            ("paused-no-windows", f"codex    acct-c1   -                                  暂停     {RESET_SHORT} 实测/remote\n"),
            ("unknown-status-with-zero", f"codex    acct-c1   5 hours 0% · 7 days 50%            未知     {RESET_SHORT} 实测/remote\n"),
        )
        for label, sibling_line in partial_summary_cases:
            with self.subTest(path="summary-partial", case=label):
                rows = readings.parse_capacity_summary(
                    _summary_text([sibling_line, _sum_unknown("codex", "acct-c2")]),
                    now=NOW_DT, freshness_s=600, readings_map=READINGS_MAP,
                )
                self.assertEqual([r["account"] for r in rows], ["acct-c1", "acct-c2"])
                self.assertEqual(rows[1]["state"], "unknown")

        c1_id = gateway_snapshot.code("codex", "user-c1")
        c2_id = gateway_snapshot.code("codex", "user-c2")
        bob_partial_id = gateway_snapshot.code("bob", "user-b-partial")
        partial_gw_cases = (
            ("only-5h-positive", {
                "provider": "codex", "user": "user-c1", "readAt": FRESH_TS, "kind": "subscription",
                "windows": [{"name": "5 hours", "remaining": 80, "resetsAt": RESET_FUTURE}],
            }),
            ("only-5h-zero", {
                "provider": "codex", "user": "user-c1", "readAt": FRESH_TS, "kind": "subscription",
                "windows": [{"name": "5 hours", "remaining": 0, "resetsAt": RESET_FUTURE}],
            }),
            ("exhausted-with-second-null-7d", {
                "provider": "codex", "user": "user-c1", "readAt": FRESH_TS, "kind": "subscription",
                "windows": [
                    {"name": "5 hours", "remaining": 0, "resetsAt": RESET_FUTURE},
                    {"name": "7 days", "remaining": 0, "resetsAt": RESET_FUTURE},
                    {"name": "7 days", "remaining": None, "resetsAt": RESET_FUTURE},
                ],
            }),
            ("exhausted-with-second-out-of-range-7d", {
                "provider": "codex", "user": "user-c1", "readAt": FRESH_TS, "kind": "subscription",
                "windows": [
                    {"name": "5 hours", "remaining": 0, "resetsAt": RESET_FUTURE},
                    {"name": "7 days", "remaining": 0, "resetsAt": RESET_FUTURE},
                    {"name": "7 days", "remaining": 150, "resetsAt": RESET_FUTURE},
                ],
            }),
            ("exhausted-with-unrecognized-window", {
                "provider": "codex", "user": "user-c1", "readAt": FRESH_TS, "kind": "subscription",
                "windows": [
                    {"name": "5 hours", "remaining": 0, "resetsAt": RESET_FUTURE},
                    {"name": "7 days", "remaining": 0, "resetsAt": RESET_FUTURE},
                    {"name": "mystery", "remaining": 50, "resetsAt": RESET_FUTURE},
                ],
            }),
            ("exhausted-with-null-optional-30d", {
                "provider": "codex", "user": "user-c1", "readAt": FRESH_TS, "kind": "subscription",
                "windows": [
                    {"name": "5 hours", "remaining": 0, "resetsAt": RESET_FUTURE},
                    {"name": "7 days", "remaining": 0, "resetsAt": RESET_FUTURE},
                    {"name": "30 days", "remaining": None, "resetsAt": RESET_FUTURE},
                ],
            }),
            ("unhealthy-full-windows", _gw_codex("user-c1", extra={"revoked": True})),
        )
        for label, sibling_entry in partial_gw_cases:
            with self.subTest(path="gateway-partial", case=label):
                gw_snap = _run_gateway_snapshot([
                    sibling_entry,
                    _gw_unknown_sub("codex", "user-c2", windows=[]),
                    _gw_paid("bob", "user-b-partial", 25.0),
                ])
                self.assertEqual([r["account"] for r in gw_snap["accounts"]], [c1_id, c2_id, bob_partial_id])
                self.assertEqual(gw_snap["accounts"][1]["state"], "unknown")
                gw_cfg, gw_route_snap = _route_env(
                    gw_snap["accounts"],
                    group_members={"openai": [c1_id]},
                    paid_accounts={"openai": [bob_partial_id]},
                    taken_at=gw_snap["taken_at"],
                )
                self.assertIsNone(parse_accounts(
                    gw_snap["accounts"], gw_cfg["routing"], gw_cfg["lanes"],
                    now=NOW_ISO, readings_map=gw_cfg["readings_map"],
                ))
                gw_res = route(make_node(), gw_cfg, gw_route_snap, NOW_ISO)
                self.assertEqual(gw_res.get("reason"), "no_legal_candidate", (label, gw_res))

        # AGY sibling with one healthy group and one partially parsed group must NOT drop another unknown AGY row.
        agy_partial_summary = _summary_text([
            "agy      acct-a1   Gemini Models/5h 80% · Gemini Models/weekly 70% · Claude and GPT models/5h bad% · 够用的组：Gemini Models（Gemini Models 确认够用） 可用     -            实测/agy\n",
            _sum_unknown("agy", "acct-a2", detail="-"),
        ])
        agy_partial_rows = readings.parse_capacity_summary(
            agy_partial_summary, now=NOW_DT, freshness_s=600, readings_map=READINGS_MAP,
        )
        self.assertIn("acct-a2", [r["account"] for r in agy_partial_rows])
        agy_partial_gw, _gen, agy_partial_fresh = readings._accounts_from_gateway_snapshot(
            {
                "sources": {"quota": {"status": "ok"}, "agy": {"status": "ok"}},
                "quota": [
                    {
                        "channel": "agy", "account": "acct-a1", "window": "Gemini Models/5h", "kind": "subscription",
                        "remaining": 0.8, "resets_at": RESET_FUTURE, "held": False,
                        "read_at": FRESH_TS, "source": "measured", "origin": "gateway",
                    },
                    {
                        "channel": "agy", "account": "acct-a1", "window": "Gemini Models/weekly", "kind": "subscription",
                        "remaining": 0.7, "resets_at": RESET_FUTURE, "held": False,
                        "read_at": FRESH_TS, "source": "measured", "origin": "gateway",
                    },
                    {
                        "channel": "agy", "account": "acct-a1", "window": "Claude and GPT models/5h", "kind": "subscription",
                        "remaining": None, "resets_at": RESET_FUTURE, "held": False,
                        "read_at": FRESH_TS, "source": "measured", "origin": "gateway",
                    },
                    {
                        "channel": "agy", "account": "acct-a2", "window": None, "kind": "subscription",
                        "remaining": None, "resets_at": None, "held": False,
                        "read_at": FRESH_TS, "source": "measured", "origin": "gateway",
                    },
                ],
            },
            READINGS_MAP, NOW_DT, 600,
        )
        self.assertTrue(agy_partial_fresh)
        self.assertIn("acct-a2", [r["account"] for r in agy_partial_gw])

        # Untimed optional 30d window on an otherwise fresh exhausted codex row must not qualify it as healthy.
        untimed_opt_accounts, _gen, untimed_opt_fresh = readings._accounts_from_gateway_snapshot(
            {
                "sources": {"quota": {"status": "ok"}},
                "quota": [
                    {
                        "channel": "codex", "account": "acct-c1", "window": "5h", "kind": "subscription",
                        "remaining": 0.0, "resets_at": RESET_FUTURE, "held": True,
                        "read_at": FRESH_TS, "source": "measured", "origin": "gateway",
                    },
                    {
                        "channel": "codex", "account": "acct-c1", "window": "7d", "kind": "subscription",
                        "remaining": 0.0, "resets_at": RESET_FUTURE, "held": True,
                        "read_at": FRESH_TS, "source": "measured", "origin": "gateway",
                    },
                    {
                        "channel": "codex", "account": "acct-c1", "window": "30d", "kind": "subscription",
                        "remaining": 0.5, "resets_at": RESET_FUTURE, "held": False,
                        "read_at": None, "source": "measured", "origin": "gateway",
                    },
                    {
                        "channel": "codex", "account": "acct-c2", "window": None, "kind": "subscription",
                        "remaining": None, "resets_at": None, "held": False,
                        "read_at": FRESH_TS, "source": "measured", "origin": "gateway",
                    },
                ],
            },
            READINGS_MAP, NOW_DT, 600,
        )
        self.assertTrue(untimed_opt_fresh)
        self.assertEqual([r["account"] for r in untimed_opt_accounts], ["acct-c1", "acct-c2"])
        self.assertEqual(untimed_opt_accounts[1]["state"], "unknown")

        # Stale-one-window gateway sibling (5h fresh, 7d stale) does not count as healthy.
        raw_split_fresh = [
            {
                "channel": "codex", "account": "acct-c1", "window": "5h", "kind": "subscription",
                "remaining": 0.8, "resets_at": RESET_FUTURE, "held": False,
                "read_at": FRESH_TS, "source": "measured", "origin": "gateway",
            },
            {
                "channel": "codex", "account": "acct-c1", "window": "7d", "kind": "subscription",
                "remaining": 0.6, "resets_at": RESET_FUTURE, "held": False,
                "read_at": STALE_601S_TS, "source": "measured", "origin": "gateway",
            },
            {
                "channel": "codex", "account": "acct-c2", "window": None, "kind": "subscription",
                "remaining": None, "resets_at": None, "held": False,
                "read_at": FRESH_TS, "source": "measured", "origin": "gateway",
            },
        ]
        split_accounts, _gen, split_fresh = readings._accounts_from_gateway_snapshot(
            {"sources": {"quota": {"status": "ok"}}, "quota": raw_split_fresh},
            READINGS_MAP, NOW_DT, 600,
        )
        self.assertFalse(split_fresh)
        self.assertEqual([r["account"] for r in split_accounts], ["acct-c1", "acct-c2"])
        self.assertTrue(all(r["state"] == "unknown" for r in split_accounts))

    def test_5_unknown_with_parsed_windows_and_paid_rows_never_dropped(self):
        # (a) Unknown codex row WITH parsed windows is never dropped (summary path).
        for label, detail, exp_windows, parse_ok in (
            ("only-5h", "5 hours 80%", {"5h": 80, "7d": None}, False),
            ("only-7d", "7 days 40%", {"5h": None, "7d": 40}, False),
            ("both-5h-7d", "5 hours 80% · 7 days 60%", {"5h": 80, "7d": 60}, True),
        ):
            with self.subTest(path="summary-unknown-with-windows", case=label):
                text = _summary_text([
                    _sum_codex_exhausted("acct-c1"),
                    _sum_codex_exhausted("acct-c2"),
                    _sum_codex_exhausted("acct-c3"),
                    _sum_codex_exhausted("acct-c4"),
                    _sum_unknown("codex", "acct-c5", detail=detail),
                    _sum_paid("bob", "acct-b1"),
                ])
                snap = _run_capacity_snapshot(text)
                by_acct = {r["account"]: r for r in snap["accounts"]}
                self.assertIn("acct-c5", by_acct)
                self.assertEqual(by_acct["acct-c5"]["state"], "unknown")
                self.assertEqual(by_acct["acct-c5"]["windows"], exp_windows)

                cfg, route_snap = _route_env(
                    snap["accounts"],
                    group_members={"openai": ["acct-c1", "acct-c2", "acct-c3", "acct-c4", "acct-c5"]},
                    paid_accounts={"openai": ["acct-b1"]},
                    taken_at=snap["taken_at"],
                )
                parsed = parse_accounts(
                    snap["accounts"], cfg["routing"], cfg["lanes"],
                    now=NOW_ISO, readings_map=cfg["readings_map"],
                )
                if parse_ok:
                    self.assertIsNotNone(parsed)
                    bob_r = next(item for item in parsed if item.account == "acct-b1")
                    self.assertFalse(may_choose_paid(
                        bob_r, parsed,
                        ("acct-c1", "acct-c2", "acct-c3", "acct-c4", "acct-c5"),
                        parse_paid_register(cfg["routing"]),
                        parse_windows_spec(cfg["routing"]),
                        cfg["routing"]["groups"],
                        readings_map=cfg["readings_map"],
                    ))
                else:
                    self.assertIsNone(parsed)
                res = route(make_node(), cfg, route_snap, NOW_ISO)
                self.assertEqual(res.get("reason"), "no_legal_candidate", res)

        # (b) Unknown codex row WITH parsed windows is never dropped (gateway path).
        c5_id = gateway_snapshot.code("codex", "user-c5")
        for label, unknown_entry, exp_windows in (
            ("partial-5h-only", _gw_unknown_sub(
                "codex", "user-c5",
                windows=[{"name": "5 hours", "remaining": 80, "resetsAt": RESET_FUTURE}],
            ), {"5h": 80}),
            ("unhealthy-full-windows", _gw_codex("user-c5", w5=80, w7=60, extra={"revoked": True}), {"5h": 80, "7d": 60}),
            ("untimed-full-windows", _gw_codex("user-c5", w5=80, w7=60, read_at=None), {"5h": 80, "7d": 60}),
        ):
            with self.subTest(path="gateway-unknown-with-windows", case=label):
                gw_snap = _run_gateway_snapshot([
                    _gw_codex("user-c1"),
                    _gw_codex("user-c2"),
                    _gw_codex("user-c3"),
                    _gw_codex("user-c4"),
                    unknown_entry,
                ])
                by_acct = {r["account"]: r for r in gw_snap["accounts"]}
                self.assertIn(c5_id, by_acct)
                self.assertEqual(by_acct[c5_id]["state"], "unknown")
                self.assertEqual(by_acct[c5_id]["windows"], exp_windows)

        # (c) Paid rows are never dropped (both summary and gateway, even with healthy paid siblings of same provider).
        for channel in ("bob", "openai"):
            with self.subTest(path="summary-paid", channel=channel):
                text = _summary_text([
                    _sum_codex_exhausted("acct-c1"),
                    _sum_codex_exhausted("acct-c2"),
                    _sum_paid(channel, "acct-p1", detail="余额≈$25.00（网关估）", status="可用"),
                    _sum_unknown(channel, "acct-p2", detail="-"),
                ])
                snap = _run_capacity_snapshot(text)
                by_acct = {r["account"]: r for r in snap["accounts"]}
                self.assertIn("acct-p2", by_acct)
                self.assertTrue(by_acct["acct-p2"]["paid"])
                self.assertEqual(by_acct["acct-p2"]["state"], "unknown")
                self.assertEqual(by_acct["acct-p2"]["windows"], {})
                cfg, route_snap = _route_env(
                    snap["accounts"],
                    group_members={"openai": ["acct-c1", "acct-c2"]},
                    paid_accounts={"openai": ["acct-p1"]},
                    taken_at=snap["taken_at"],
                )
                self.assertIsNone(parse_accounts(
                    snap["accounts"], cfg["routing"], cfg["lanes"],
                    now=NOW_ISO, readings_map=cfg["readings_map"],
                ))
                res = route(make_node(), cfg, route_snap, NOW_ISO)
                self.assertEqual(res.get("reason"), "no_legal_candidate", res)

            with self.subTest(path="gateway-paid", channel=channel):
                p2_id = gateway_snapshot.code(channel, "user-p2")
                for bal_label, bal_val, include_bal in (
                    ("none", None, True),
                    ("unknown-str", "unknown", True),
                    ("missing-key", None, False),
                ):
                    with self.subTest(balance=bal_label):
                        gw_snap = _run_gateway_snapshot([
                            _gw_codex("user-c1", w5=0, w7=0, held=True),
                            _gw_paid(channel, "user-p1", 25.0),
                            _gw_paid(channel, "user-p2", bal_val, include_balance=include_bal),
                        ])
                        by_acct = {r["account"]: r for r in gw_snap["accounts"]}
                        self.assertIn(p2_id, by_acct)
                        self.assertTrue(by_acct[p2_id]["paid"])
                        self.assertEqual(by_acct[p2_id]["state"], "unknown")
                        self.assertEqual(by_acct[p2_id]["windows"], {})
                        gw_cfg, _ = _route_env(gw_snap["accounts"])
                        self.assertIsNone(parse_accounts(
                            gw_snap["accounts"], gw_cfg["routing"], gw_cfg["lanes"],
                            now=NOW_ISO, readings_map=gw_cfg["readings_map"],
                        ))

        # (d) Duplicate account identity in capacity summary (codex and agy) is never hidden by sibling drop.
        dup_text = _summary_text([
            _sum_codex_ok("acct-c1"),
            _sum_codex_ok("acct-c2"),
            _sum_unknown("codex", "acct-c1"),
        ])
        dup_rows = readings.parse_capacity_summary(dup_text, now=NOW_DT, freshness_s=600, readings_map=READINGS_MAP)
        self.assertEqual([r["account"] for r in dup_rows], ["acct-c1", "acct-c2", "acct-c1"])
        dup_cfg, _ = _route_env(dup_rows)
        self.assertIsNone(parse_accounts(
            dup_rows, dup_cfg["routing"], dup_cfg["lanes"],
            now=NOW_ISO, readings_map=dup_cfg["readings_map"],
        ))

        dup_agy_text = _summary_text([
            "agy      acct-a1   Gemini Models/5h 80% · Gemini Models/weekly 70% · 够用的组：Gemini Models 可用     -            实测/agy\n",
            "agy      acct-a2   Gemini Models/5h 80% · Gemini Models/weekly 70% · 够用的组：Gemini Models 可用     -            实测/agy\n",
            _sum_unknown("agy", "acct-a1", detail="-"),
        ])
        dup_agy_rows = readings.parse_capacity_summary(
            dup_agy_text, now=NOW_DT, freshness_s=600, readings_map=READINGS_MAP,
        )
        self.assertEqual(
            [(r["account"], r["group"], r["state"]) for r in dup_agy_rows],
            [
                ("acct-a1", "Gemini Models", "enough"),
                ("acct-a2", "Gemini Models", "enough"),
                ("acct-a1", "unknown", "unknown"),
            ],
        )
        dup_agy_cfg, _ = _route_env(dup_agy_rows)
        self.assertIsNone(parse_accounts(
            dup_agy_rows, dup_agy_cfg["routing"], dup_agy_cfg["lanes"],
            now=NOW_ISO, readings_map=dup_agy_cfg["readings_map"],
        ))


STALE_RESET_SHORT = "12-09T17:00Z"
STALE_RESET_ISO = "2026-12-09T17:00:00Z"


def _keep_all_siblings(entries):
    """Base behaviour: no unknown sibling row is ever dropped."""
    return [entry[0] for entry in entries], [False] * len(entries)


def _parse_for(accounts):
    cfg, _snap = _route_env(copy.deepcopy(accounts))
    return parse_accounts(
        copy.deepcopy(accounts), cfg["routing"], cfg["lanes"], now=NOW_ISO, readings_map=cfg["readings_map"],
    )


class SiblingUnknownDropRound3Tests(unittest.TestCase):
    """Round 3: a sibling qualifies an unknown row for removal only if fresh and every reported window parsed."""

    def _assert_kept_and_base(self, run, payload, unknown_lane, unknown_account, **kwargs):
        snap = run(payload, **kwargs)
        with patch.object(readings, "_drop_unknown_subscription_siblings", _keep_all_siblings):
            base_snap = run(payload, **kwargs)
        rows = [(r["lane"], r["account"], r["state"]) for r in snap["accounts"]]
        self.assertIn((unknown_lane, unknown_account, "unknown"), rows)
        self.assertEqual(snap["accounts"], base_snap["accounts"])
        self.assertEqual(snap["taken_at"], base_snap["taken_at"])
        self.assertEqual(_parse_for(snap["accounts"]), _parse_for(base_snap["accounts"]))
        return snap

    def test_stale_sibling_summary_older_than_freshness_keeps_unknown(self):
        text = _summary_text(
            [_sum_codex_ok("acct-c1"), _sum_unknown("codex", "acct-c2")], generated_at=STALE_601S_TS,
        )
        self._assert_kept_and_base(_run_capacity_snapshot, text, "codex", "acct-c2")

    def test_stale_sibling_summary_reset_in_past_keeps_unknown(self):
        text = _summary_text([
            f"codex    acct-c1   5 hours 80% · 7 days 60%         可用     {STALE_RESET_SHORT} 实测/remote\n",
            _sum_unknown("codex", "acct-c2"),
        ])
        snap = self._assert_kept_and_base(_run_capacity_snapshot, text, "codex", "acct-c2")
        sibling = next(r for r in snap["accounts"] if r["account"] == "acct-c1")
        self.assertEqual(sibling["reset_at"], STALE_RESET_ISO)

    def test_stale_sibling_gateway_older_than_freshness_keeps_unknown(self):
        uid = gateway_snapshot.code("codex", "user-c2")
        self._assert_kept_and_base(
            _run_gateway_snapshot,
            [_gw_codex("user-c1", read_at=STALE_601S_TS), _gw_unknown_sub("codex", "user-c2")],
            "codex", uid,
        )

    def test_stale_sibling_gateway_reset_in_past_keeps_unknown(self):
        uid = gateway_snapshot.code("codex", "user-c2")
        self._assert_kept_and_base(
            _run_gateway_snapshot,
            [_gw_codex("user-c1", resets_at=STALE_RESET_ISO), _gw_unknown_sub("codex", "user-c2")],
            "codex", uid,
        )

    def test_partial_sibling_summary_required_window_missing_keeps_unknown(self):
        text = _summary_text([
            f"codex    acct-c1   7 days 60%         可用     {RESET_SHORT} 实测/remote\n",
            _sum_unknown("codex", "acct-c2"),
        ])
        self._assert_kept_and_base(_run_capacity_snapshot, text, "codex", "acct-c2")

    def test_partial_sibling_gateway_required_window_missing_keeps_unknown(self):
        uid = gateway_snapshot.code("codex", "user-c2")
        sibling = _gw_codex("user-c1")
        sibling["windows"] = [w for w in sibling["windows"] if w["name"] != "5 hours"]
        self._assert_kept_and_base(
            _run_gateway_snapshot, [sibling, _gw_unknown_sub("codex", "user-c2")], "codex", uid,
        )

    def test_partial_sibling_summary_optional_window_unparsed_keeps_unknown(self):
        # Grok requires only 7d; 5h is optional and explicitly unparsed ("-").
        text = _summary_text([
            f"grok     acct-g1   7 days 80% · 5 hours -         可用     {RESET_SHORT} 实测/remote\n",
            _sum_unknown("grok", "acct-g2"),
        ])
        snap = self._assert_kept_and_base(_run_capacity_snapshot, text, "grok", "acct-g2")
        sibling = next(r for r in snap["accounts"] if r["account"] == "acct-g1")
        self.assertEqual(sibling["state"], "enough")

    def test_partial_sibling_gateway_null_remaining_keeps_unknown(self):
        uid = gateway_snapshot.code("codex", "user-c2")
        self._assert_kept_and_base(
            _run_gateway_snapshot,
            [_gw_codex("user-c1", w5=None), _gw_unknown_sub("codex", "user-c2")],
            "codex", uid,
        )


if __name__ == "__main__":
    unittest.main()
