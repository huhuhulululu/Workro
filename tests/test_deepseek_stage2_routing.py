"""Stage 2A regression tests for DeepSeek V4.1 Flash (1214) free-pool readings, catalog, and routing."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest

from tests._helpers_route import (
    account,
    build_env,
    capacity_ps_worker_runner,
    lane,
    limits,
    node_data,
    orca_remote,
    plant_executable,
    plant_json,
    rating,
    verified_writer,
    workers_payload,
)
from workro import readings, route, types


REPO_ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO_ROOT / "catalog" / "model-info.json"
ROUTING_PATH = REPO_ROOT / "config" / "routing.json"

DS_MODEL = "deepseek-v4.1-flash-sg"
DS_GROUP_LM = "group/pool-deepseek-free"
DS_SOURCE = f"catalog/model-info.json#{DS_MODEL}/high"
NOW_DT = datetime(2026, 12, 29, 7, 0, 0, tzinfo=timezone.utc)
NOW_ISO = "2026-12-29T07:00:00Z"


def _load_catalog():
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def _load_public_routing():
    return json.loads(ROUTING_PATH.read_text(encoding="utf-8"))


def _dual_provider_readings_map():
    return {
        "lanes": {},
        "providers": {
            "provider-alpha": {
                "lane": "deepseek",
                "family": "deepseek",
                "group": "deepseek",
                "paid": False,
                "required_windows": ["5h", "7d"],
            },
            "provider-beta": {
                "lane": "deepseek",
                "family": "deepseek",
                "group": "deepseek",
                "paid": False,
                "required_windows": ["total_credits", "credits"],
            },
        },
        "valid": True,
    }


def _deepseek_env(
    *,
    task_type="implement",
    agent="vm",
    placement="vm_free",
    lane_id="deepseek-vm",
    lane_key="gateway",
    lane_lm=DS_GROUP_LM,
    rating_lm=DS_GROUP_LM,
    account_lane="deepseek",
    acct_lane="deepseek",
    acct_name="acct-ds-1",
    acct_paid=False,
    acct_windows=None,
    key_allow=None,
    group_members=None,
    paid_accounts=None,
    paid_allow=None,
    readings_map=None,
    catalog=None,
    model=DS_MODEL,
    effort=None,
    source=None,
    extra_lane=None,
    extra_rating=None,
    extra_lanes=None,
    extra_ratings=None,
    extra_accounts=None,
    extra_key_allow=None,
    native_cloud_local_ban=None,
    repo_local_only=False,
):
    eff = effort if effort is not None else {"small": "medium", "normal": "high", "high": "xhigh"}
    src = source if source is not None else DS_SOURCE
    r_extra = dict(extra_rating or {})
    if rating_lm is not None:
        r_extra["launch_model"] = rating_lm
    l_extra = dict(extra_lane or {})
    if lane_lm is not None:
        l_extra["launch_model"] = lane_lm

    ratings_list = [
        rating(
            f"{task_type}-deepseek",
            task_type=task_type,
            agent=agent,
            family="deepseek",
            group="deepseek",
            model=model,
            effort=eff,
            priority=0,
            source=src,
            **r_extra,
        )
    ]
    if extra_ratings:
        ratings_list.extend(extra_ratings)

    lanes_list = [
        lane(
            lane_id,
            agent=agent,
            account_lane=account_lane,
            placement=placement,
            priority=0,
            key=lane_key,
            **l_extra,
        )
    ]
    if extra_lanes:
        lanes_list.extend(extra_lanes)

    accts_list = [
        account(
            acct_name,
            lane=acct_lane,
            family="deepseek",
            group="deepseek",
            paid=acct_paid,
            windows={"5h": 80, "7d": 75, "30d": 90} if acct_windows is None else acct_windows,
        )
    ]
    if extra_accounts:
        accts_list.extend(extra_accounts)

    ka = (
        [{"key": "gateway", "account": acct_name, "model": model, "allowed": True}]
        if key_allow is None
        else list(key_allow)
    )
    if extra_key_allow:
        ka.extend(extra_key_allow)

    rmap = (
        readings_map
        if readings_map is not None
        else {
            "lanes": {"deepseek": {"group": "deepseek", "required_windows": ["5h", "7d"]}},
            "providers": {},
            "valid": True,
        }
    )
    gm = {"deepseek": [acct_name]} if group_members is None else group_members
    repos = {"org-a/repo-open": {"local_only": repo_local_only}}
    cfg, snap = build_env(
        ratings_list,
        lanes_list,
        accts_list,
        group_members=gm,
        paid_accounts=paid_accounts,
        key_allow=ka,
        repos=repos,
        readings_map=rmap,
        taken_at=NOW_ISO,
    )
    if paid_allow is not None:
        cfg["routing"]["paid_allow"] = paid_allow
    if native_cloud_local_ban is not None:
        cfg["routing"]["native_cloud_local_ban"] = native_cloud_local_ban
    if catalog is not None:
        cfg["catalog"] = catalog
    return cfg, snap


def _impl_node(est_lines=30, owned_files=None, risk="normal", **extra):
    node = {
        "id": "node-ds-impl",
        "type": "implement",
        "risk": risk,
        "stage": "work",
        "repo": "org-a/repo-open",
        "data": node_data(),
        "owned_files": ["src/app.py"] if owned_files is None else list(owned_files),
        "est_lines": est_lines,
    }
    node.update(extra)
    return node


def _diag_node(risk="normal", **extra):
    node = {
        "id": "node-ds-diag",
        "type": "diagnose",
        "risk": risk,
        "stage": "work",
        "repo": "org-a/repo-open",
        "data": node_data(),
    }
    node.update(extra)
    return node


class DeepSeekDualProviderReadingsTests(unittest.TestCase):
    """Dual providers sharing lane='deepseek' across capacity summary and gateway snapshot."""

    def test_dual_provider_nine_accounts_summary_and_gateway_both_enough_and_free(self) -> None:
        rmap = _dual_provider_readings_map()
        self.assertEqual(
            readings.subscription_provider_window_sets("deepseek", rmap),
            (("5h", "7d"), ("total_credits", "credits")),
        )
        # Without windows, multiple distinct provider window sets return None (fail-closed).
        self.assertIsNone(readings.subscription_required_windows("deepseek", rmap))
        self.assertEqual(
            readings.subscription_required_windows("deepseek", rmap, windows={"5h": 80, "7d": 70, "30d": 90}),
            ("5h", "7d"),
        )
        self.assertEqual(
            readings.subscription_required_windows(
                "deepseek", rmap, windows={"total_credits": 85, "credits": 80, "extra_credits": 0}
            ),
            ("total_credits", "credits"),
        )

        # Capacity summary path: 5 accounts on provider-alpha (5h/7d/30d) + 4 on provider-beta (WorkBuddy credits).
        lines = [
            f"实时余量（阈值 10%，生成于 {NOW_ISO}）",
            "通道             账户       余量详情                                                    状态   重置时间        来源",
        ]
        for idx in range(1, 6):
            lines.append(
                f"provider-alpha   acct-ds-{idx}  5h {90 - idx}% · 7d {80 - idx}% · 30d {95 - idx}%  可用   12-30T00:00Z  实测/alpha"
            )
        for idx in range(6, 10):
            lines.append(
                f"provider-beta    acct-ds-{idx}  Total credits {92 - idx}% · Credits {88 - idx}% · Extra credits 0%  可用   12-31T00:00Z  实测/beta"
            )
        lines.append(
            "codex            acct-oa-1  5 hours 90% · 7 days 85%  可用   12-30T00:00Z  实测/codex"
        )
        rmap_with_codex = copy.deepcopy(rmap)
        rmap_with_codex["lanes"]["codex"] = {"group": "openai", "required_windows": ["5h", "7d"]}

        summary_rows = readings.parse_capacity_summary(
            "\n".join(lines), now=NOW_DT, freshness_s=600, readings_map=rmap_with_codex,
        )
        by_acct = {row["account"]: row for row in summary_rows}
        self.assertEqual(len(by_acct), 10)
        for idx in range(1, 10):
            row = by_acct[f"acct-ds-{idx}"]
            self.assertEqual((row["lane"], row["family"], row["group"], row["paid"], row["state"]),
                             ("deepseek", "deepseek", "deepseek", False, "enough"), row)
            if idx <= 5:
                self.assertEqual(row["windows"]["5h"], 90 - idx)
                self.assertEqual(row["windows"]["7d"], 80 - idx)
                self.assertEqual(row["windows"]["30d"], 95 - idx)
                self.assertNotIn("credits", row["windows"])
            else:
                self.assertEqual(row["windows"]["total_credits"], 92 - idx)
                self.assertEqual(row["windows"]["credits"], 88 - idx)
                self.assertEqual(row["windows"]["extra_credits"], 0)
        # Ordinary 5h/7d row must not carry extraneous None keys.
        oa_win = by_acct["acct-oa-1"]["windows"]
        for extra_k in ("30d", "total_credits", "credits", "extra_credits"):
            self.assertNotIn(extra_k, oa_win)

        # Gateway snapshot path for the exact same 9 accounts across both providers.
        quota = []
        for idx in range(1, 6):
            for win, frac in (("5h", (90 - idx) / 100.0), ("7d", (80 - idx) / 100.0), ("30 days", (95 - idx) / 100.0)):
                quota.append({
                    "source": "measured", "channel": "provider-alpha", "account": f"acct-ds-{idx}",
                    "window": win, "remaining": frac, "read_at": NOW_ISO, "resets_at": "2026-12-30T00:00:00Z",
                })
        for idx in range(6, 10):
            for win, frac in (
                ("Total Credits", (92 - idx) / 100.0),
                ("Credits", (88 - idx) / 100.0),
                ("Extra Credits", 0.0),
            ):
                quota.append({
                    "source": "measured", "channel": "provider-beta", "account": f"acct-ds-{idx}",
                    "window": win, "remaining": frac, "read_at": NOW_ISO, "resets_at": "2026-12-31T00:00:00Z",
                })
        gw_rows, _gen, fresh = readings._accounts_from_gateway_snapshot(
            {"sources": {"quota": {"status": "ok"}}, "quota": quota}, rmap, NOW_DT, 600,
        )
        self.assertTrue(fresh)
        gw_by_acct = {row["account"]: row for row in gw_rows}
        self.assertEqual(len(gw_by_acct), 9)
        for idx in range(1, 10):
            row = gw_by_acct[f"acct-ds-{idx}"]
            self.assertEqual((row["lane"], row["paid"], row["state"]), ("deepseek", False, "enough"), row)
            if idx >= 6:
                self.assertEqual(row["windows"]["total_credits"], 92 - idx)
                self.assertEqual(row["windows"]["credits"], 88 - idx)
                self.assertEqual(row["windows"]["extra_credits"], 0)

    def _gateway_account(self, rmap, windows, **entry):
        quota = [{
            "provider": "provider-beta", "user": "acct-ds-6", "readAt": NOW_ISO,
            "windows": [{"name": name, "remaining": value} for name, value in windows],
            **entry,
        }]

        def gateway(argv, timeout_s, max_output_bytes, env):
            return (0, json.dumps(quota), None) if "quota" in argv else (1, "", "unused")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plant_json(root, "limits.json", limits())
            plant_json(root, "config.json", {"gateway_cmd": str(plant_executable(root, "quota-bin"))})
            plant_json(root, "readings-map.json", {"providers": rmap["providers"]})
            snap = readings.snapshot(
                now=NOW_DT, config_dir=root, gateway_runner=gateway, include_remote_load=False,
                run_cmd=capacity_ps_worker_runner(capacity_out="", workers_json=workers_payload([])),
                key_allow_provider=lambda accounts: [],
            )
        self.assertTrue(snap.get("capacity_fresh"), snap)
        row, = snap["accounts"]
        return row

    def _credit_rows(self, rmap, windows):
        detail = " · ".join(f"{name} {value}%" for name, value in windows)
        summary = (
            f"实时余量（阈值 10%，生成于 {NOW_ISO}）\n"
            "通道           账户       余量详情                         状态   重置时间        来源\n"
            f"provider-beta  acct-ds-6  {detail}  可用   12-31T00:00Z  实测/beta\n"
        )
        row, = readings.parse_capacity_summary(summary, now=NOW_DT, freshness_s=600, readings_map=rmap)
        self.assertEqual(row["account"], "acct-ds-6")
        return row, self._gateway_account(rmap, windows)

    def test_extra_credits_zero_end_to_end_summary_gateway_and_route(self) -> None:
        rmap = _dual_provider_readings_map()
        rmap["providers"]["provider-beta"]["required_windows"] = ["credits"]
        for row in self._credit_rows(rmap, [("Credits", 80), ("Extra credits", 0)]):
            with self.subTest(account=row["account"]):
                self.assertEqual(row["state"], "enough", row)
                self.assertEqual(row["windows"]["credits"], 80)
                self.assertEqual(row["windows"]["extra_credits"], 0)
                cfg, snap = _deepseek_env(acct_name=row["account"], readings_map=rmap)
                self.assertEqual(route._remaining_window(row, cfg["routing"], rmap), 80)
                snap["accounts"] = [row]
                res = route.route(_impl_node(est_lines=20), cfg, snap, NOW_ISO)
                self.assertEqual((res["model"], res["account"], res["launch_model"], res["paid"]),
                                 (DS_MODEL, row["account"], DS_GROUP_LM, False), res)
        expired = self._gateway_account(rmap, [("Credits", 80), ("Extra credits", 0)], until="2026-12-28T00:00:00Z")
        self.assertEqual(expired["state"], "exhausted")

    def test_credits_only_subscription_routes_without_time_window_placeholders(self):
        rmap = _dual_provider_readings_map()
        del rmap["providers"]["provider-alpha"]
        rmap["providers"]["provider-beta"]["required_windows"] = ["credits"]
        for row in self._credit_rows(rmap, [("Credits", 80), ("Extra credits", 0)]):
            with self.subTest(account=row["account"]):
                cfg, snap = _deepseek_env(acct_name=row["account"], readings_map=rmap)
                snap["accounts"] = [row]
                routing = cfg["routing"]
                routing["account_windows"] = _load_public_routing()["account_windows"]
                routing["account_windows"]["subscription"] = {
                    "required": ["credits"], "optional": ["extra_credits"],
                }
                self.assertEqual(route._remaining_window(row, routing, rmap), 80, row)
                self.assertEqual(route.route(_impl_node(), cfg, snap, NOW_ISO)["account"], row["account"])
                self.assertEqual(row["windows"], {"credits": 80, "extra_credits": 0})

    def test_null_duplicate_row_of_required_window_by_lane_and_window(self) -> None:
        cases = (
            ("grok", ["5h", "7d"], [("5h", 80), ("5h", None), ("7d", 70)], "enough"),
            ("deepseek", ["5h", "7d"], [("5h", 80), ("5h", None), ("7d", 70)], "unknown"),
            ("grok", ["credits"], [("Credits", 80), ("Credits", None)], "unknown"),
        )
        for lane, required, windows, expected in cases:
            with self.subTest(lane=lane, required=required):
                rmap = {"providers": {"provider-gamma": {
                    "lane": lane, "family": readings.LANE_META[lane][0], "group": lane, "paid": False,
                    "required_windows": required,
                }}}
                row = self._gateway_account(rmap, windows, provider="provider-gamma")
                self.assertEqual((row["lane"], row["state"]), (lane, expected), row)
                if expected == "enough":
                    self.assertEqual(row["windows"], {"5h": 80, "7d": 70})

    def test_invalid_and_negative_credit_observations_before_aggregation(self):
        rmap = _dual_provider_readings_map()
        for key, required in (("Credits", "credits"), ("Total credits", "total_credits"),
                              ("Extra credits", "extra_credits"), ("30 days", "30d"),
                              ("5h", "5h"), ("7d", "7d"), ("Cursor Models", "cursor_models")):
            rmap["providers"]["provider-beta"]["required_windows"] = [required]
            for bad in (None, "NaN", "bad"):
                pair = [(key, 80), (key, bad)]
                for windows in (pair, pair[::-1]):
                    for row in self._credit_rows(rmap, windows):
                        with self.subTest(windows=windows, account=row["account"]):
                            self.assertEqual(row["state"], "unknown", row)
                            self.assertIsNone(route._remaining_window(row, {}, rmap))
            for row in self._credit_rows(rmap, [(key, -1)]):
                with self.subTest(key=key, account=row["account"]):
                    self.assertEqual(row["state"], "exhausted", row)
        rmap["providers"]["provider-beta"]["required_windows"] = ["credits"]
        for bad in (-1, -0.004, "NaN", "bad"):
            for row in self._credit_rows(rmap, [("Credits", 80), ("Extra credits", bad)]):
                with self.subTest(bad=bad, account=row["account"]):
                    cfg, snap = _deepseek_env(acct_name=row["account"], readings_map=rmap)
                    snap["accounts"] = [row]
                    self.assertEqual(row["state"], "unknown", row)
                    self.assertIsNone(route._remaining_window(row, cfg["routing"], rmap))
                    result = route.route(_impl_node(), cfg, snap, NOW_ISO)
                    self.assertEqual(result["reason"], "no_legal_candidate", result)
                    self.assertIn("capacity_unknown", [item["reason"] for item in result["excluded"]])

    def test_provider_windows_cannot_extend_explicit_subscription_keys(self):
        rmap = _dual_provider_readings_map()
        rmap["providers"]["provider-beta"]["required_windows"] = ["credits"]
        row = self._gateway_account(rmap, [("Credits", 80)])
        cfg, snap = _deepseek_env(acct_name=row["account"], readings_map=rmap)
        snap["accounts"] = [row]
        routing = cfg["routing"]
        routing["account_windows"] = _load_public_routing()["account_windows"]
        spec = routing["account_windows"]["subscription"]
        spec["optional"] = ["30d"]
        self.assertIsNone(route.parse_accounts([row], routing, cfg["lanes"], readings_map=rmap))
        self.assertIsNone(route._remaining_window(row, routing, rmap))
        self.assertEqual(route.route(_impl_node(), cfg, snap, NOW_ISO)["reason"], "no_legal_candidate")
        spec["optional"].append("credits")
        self.assertIsNotNone(route.parse_accounts([row], routing, cfg["lanes"], readings_map=rmap))
        self.assertEqual(route._remaining_window(row, routing, rmap), 80)
        self.assertEqual(route.route(_impl_node(), cfg, snap, NOW_ISO)["account"], row["account"])
        row["windows"]["30d"] = 90
        spec["optional"].remove("30d")
        self.assertIsNone(route.parse_accounts([row], routing, cfg["lanes"], readings_map=rmap))
        self.assertIsNone(route._remaining_window(row, routing, rmap))

    def test_negative_readings_and_extra_credits_both_paths(self) -> None:
        rmap_credits = {
            "lanes": {},
            "providers": {
                "provider-wb": {
                    "lane": "deepseek", "family": "deepseek", "group": "deepseek",
                    "paid": False, "required_windows": ["credits"],
                },
                "provider-wb-req-extra": {
                    "lane": "deepseek", "family": "deepseek", "group": "deepseek",
                    "paid": False, "required_windows": ["credits", "extra_credits"],
                },
            },
            "valid": True,
        }
        # Summary: null / "-" / "?" / missing required -> unknown
        for bad_detail in ("Credits null", "Credits -", "Credits ?", "Extra credits 50%"):
            with self.subTest(bad_summary=bad_detail):
                text = (
                    f"实时余量（阈值 10%，生成于 {NOW_ISO}）\n"
                    "通道         账户       余量详情        状态   重置时间        来源\n"
                    f"provider-wb  acct-ds-1  {bad_detail}   可用   12-31T00:00Z  实测/wb\n"
                )
                rows = readings.parse_capacity_summary(text, now=NOW_DT, freshness_s=600, readings_map=rmap_credits)
                self.assertEqual(rows[0]["state"], "unknown", bad_detail)

        # Summary: required extra_credits == 0 -> exhausted; credits == 0 -> exhausted; extra_credits == 0 without primary credits -> exhausted
        for channel, detail in (
            ("provider-wb-req-extra", "Credits 80% · Extra credits 0%"),
            ("provider-wb", "Credits 0% · Extra credits 50%"),
            ("provider-wb-req-extra", "Extra credits 0%"),
        ):
            with self.subTest(exhausted_summary=(channel, detail)):
                text = (
                    f"实时余量（阈值 10%，生成于 {NOW_ISO}）\n"
                    "通道                  账户       余量详情                         状态   重置时间        来源\n"
                    f"{channel}  acct-ds-1  {detail}  可用   12-31T00:00Z  实测/wb\n"
                )
                rows = readings.parse_capacity_summary(text, now=NOW_DT, freshness_s=600, readings_map=rmap_credits)
                self.assertEqual(rows[0]["state"], "exhausted", (channel, detail))

        # Gateway: missing/null required -> unknown; required extra_credits=0 -> exhausted; held -> exhausted; unhealthy/stale -> unknown
        stale_iso = (NOW_DT - timedelta(seconds=900)).strftime("%Y-%m-%dT%H:%M:%SZ")
        gw_cases = (
            ("null_remaining", "provider-wb", [
                {"source": "measured", "channel": "provider-wb", "account": "acct-ds-1", "window": "credits", "remaining": None, "read_at": NOW_ISO},
            ], "unknown"),
            ("req_extra_zero", "provider-wb-req-extra", [
                {"source": "measured", "channel": "provider-wb-req-extra", "account": "acct-ds-1", "window": "credits", "remaining": 0.8, "read_at": NOW_ISO},
                {"source": "measured", "channel": "provider-wb-req-extra", "account": "acct-ds-1", "window": "extra_credits", "remaining": 0.0, "read_at": NOW_ISO},
            ], "exhausted"),
            ("held_true", "provider-wb", [
                {"source": "measured", "channel": "provider-wb", "account": "acct-ds-1", "window": "credits", "remaining": 0.8, "held": True, "read_at": NOW_ISO},
            ], "exhausted"),
            ("unhealthy_true", "provider-wb", [
                {"source": "measured", "channel": "provider-wb", "account": "acct-ds-1", "window": "credits", "remaining": 0.8, "unhealthy": True, "read_at": NOW_ISO},
            ], "unknown"),
            ("stale_read", "provider-wb", [
                {"source": "measured", "channel": "provider-wb", "account": "acct-ds-1", "window": "credits", "remaining": 0.8, "read_at": stale_iso},
            ], "unknown"),
        )
        for case_name, _ch, qrows, expected in gw_cases:
            with self.subTest(gw_case=case_name):
                rows, _gen, _fresh = readings._accounts_from_gateway_snapshot(
                    {"sources": {"quota": {"status": "ok"}}, "quota": qrows}, rmap_credits, NOW_DT, 600,
                )
                self.assertEqual(rows[0]["state"], expected, case_name)

        # Optional extra_credits with negative / NaN / non-number -> _remaining_window returns None -> capacity_unknown
        rmap_single = {
            "lanes": {"deepseek": {"group": "deepseek", "required_windows": ["credits"]}},
            "providers": {},
            "valid": True,
        }
        for bad_val in (-1, float("nan"), float("inf"), "bad", True):
            with self.subTest(bad_extra=bad_val):
                cfg, snap = _deepseek_env(
                    acct_windows={"credits": 80, "extra_credits": bad_val},
                    readings_map=rmap_single,
                )
                self.assertIsNone(route._remaining_window(snap["accounts"][0], cfg["routing"], readings_map=rmap_single))
                res = route.route(_impl_node(est_lines=20), cfg, snap, NOW_ISO)
                self.assertEqual(res["reason"], "no_legal_candidate", res)
                self.assertIn({"cand": f"deepseek-vm/{DS_MODEL}/acct-ds-1", "reason": "capacity_unknown"}, res["excluded"])

        # Dual provider with distinct window sets: no windows arg -> None; ambiguous overlapping hybrid -> None.
        dual_rmap = _dual_provider_readings_map()
        self.assertIsNone(readings.subscription_required_windows("deepseek", dual_rmap))
        self.assertIsNone(
            readings.subscription_required_windows(
                "deepseek", dual_rmap, windows={"5h": 80, "7d": 70, "total_credits": 80, "credits": 80},
            )
        )


class DeepSeekFourFoldSecurityBindingTests(unittest.TestCase):
    """Four independent fail-closed security bindings for DeepSeek free-pool routing."""

    def test_binding1_strict_gateway_and_key_allow(self) -> None:
        for bad_key in ("direct", "oauth", "none"):
            with self.subTest(lane_key=bad_key):
                cfg, snap = _deepseek_env(lane_key=bad_key)
                res = route.route(_impl_node(est_lines=20), cfg, snap, NOW_ISO)
                self.assertEqual(res["reason"], "no_legal_candidate", res)
        for bad_ka in (
            [],
            [{"key": "gateway", "account": "acct-ds-1", "model": DS_MODEL, "allowed": False}],
            [{"key": "gateway", "account": "acct-ds-1", "model": DS_MODEL, "allowed": None}],
        ):
            with self.subTest(key_allow=bad_ka):
                cfg, snap = _deepseek_env(key_allow=bad_ka)
                res = route.route(_impl_node(est_lines=20), cfg, snap, NOW_ISO)
                self.assertEqual(res["reason"], "no_legal_candidate", res)

    def test_binding2_trusted_free_group_launch_model(self) -> None:
        self.assertTrue(types.is_group_launch_model(DS_GROUP_LM))
        self.assertFalse(types.is_group_launch_model("group/fast-pool"))
        self.assertFalse(types.is_group_launch_model("acme-gw/deepseek/deepseek-v4.1-flash-sg"))
        self.assertTrue(types.group_launch_model_matches(DS_GROUP_LM, DS_GROUP_LM))
        self.assertFalse(types.group_launch_model_matches("group/pool-other", DS_GROUP_LM))
        self.assertTrue(types.valid_launch_model(DS_GROUP_LM, DS_MODEL, allowed_groups=frozenset({DS_GROUP_LM})))
        self.assertFalse(types.valid_launch_model("group/pool-other", DS_MODEL, allowed_groups=frozenset({DS_GROUP_LM})))

        bad_cases = (
            ("other_group", DS_GROUP_LM, "group/pool-other"),
            ("missing_rating_lm", DS_GROUP_LM, None),
            ("missing_lane_lm", None, DS_GROUP_LM),
            ("bare_model", DS_GROUP_LM, DS_MODEL),
            ("auto_prefix", DS_GROUP_LM, f"auto/{DS_MODEL}"),
            ("three_segment_paid", DS_GROUP_LM, f"acme-gw/deepseek/{DS_MODEL}"),
            ("lane_three_segment", f"acme-gw/deepseek/{DS_MODEL}", f"acme-gw/deepseek/{DS_MODEL}"),
        )
        for name, l_lm, r_lm in bad_cases:
            with self.subTest(case=name):
                cfg, snap = _deepseek_env(lane_lm=l_lm, rating_lm=r_lm)
                res = route.route(_impl_node(est_lines=20), cfg, snap, NOW_ISO)
                self.assertIn(res["reason"], ("no_legal_candidate", "invalid_launch_model"), res)

    def test_binding3_free_only_paid_rejection_and_group_members_whitelist(self) -> None:
        # readings-map.json rejecting paid=True on lane="deepseek" in both lanes and providers
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(os.path.realpath(tmpdir))
            for name, payload in (
                ("lane_paid", {"lanes": {"deepseek": {"group": "deepseek", "paid": True}}, "providers": {}}),
                ("provider_paid", {"lanes": {}, "providers": {
                    "prov-bad": {"lane": "deepseek", "family": "deepseek", "group": "deepseek", "paid": True}
                }}),
            ):
                with self.subTest(readings_map=name):
                    path = root / f"{name}.json"
                    path.write_text(json.dumps(payload), encoding="utf-8")
                    loaded = readings.load_readings_map(path)
                    self.assertFalse(loaded["valid"], payload)

        # paid_allow must never allow deepseek
        self.assertFalse(
            route._paid_allow_matches(
                "deepseek", DS_MODEL, "deepseek",
                [{"family": "deepseek", "quota_group": "deepseek", "model_prefix": "deepseek-"}],
            )
        )

        # account.paid=True, in paid_accounts (by group or account), missing from group_members, paid_allow, cross-lane
        bad_envs = (
            ("paid_account_flag", dict(acct_paid=True)),
            ("paid_accounts_group", dict(paid_accounts={"deepseek": ["acct-ds-other"]})),
            ("paid_accounts_member", dict(paid_accounts={"openai": ["acct-ds-1"]})),
            ("untrusted_member", dict(group_members={"deepseek": ["acct-ds-other"]})),
            ("empty_group_members", dict(group_members={})),
            ("paid_with_paid_allow", dict(
                acct_paid=True,
                paid_accounts={"deepseek": ["acct-ds-1"]},
                paid_allow=[{"family": "deepseek", "quota_group": "deepseek", "model_prefix": "deepseek-"}],
            )),
            ("cross_lane_account_lane", dict(account_lane="grok", acct_lane="grok")),
            ("cross_lane_account_only", dict(acct_lane="grok")),
        )
        for name, kwargs in bad_envs:
            with self.subTest(case=name):
                cfg, snap = _deepseek_env(**kwargs)
                if name == "paid_accounts_member":
                    cfg["routing"]["groups"]["openai"] = ["openai"]
                res = route.route(_impl_node(est_lines=20), cfg, snap, NOW_ISO)
                self.assertEqual(res["reason"], "no_legal_candidate", (name, res))

    def test_binding4_1214_version_evidence_rejects_1017_and_unverified_entries(self) -> None:
        base_catalog = _load_catalog()
        self.assertTrue(route.deepseek_1214_version_evidence_ok(base_catalog, DS_MODEL, "high"))
        self.assertTrue(route.deepseek_1214_version_evidence_ok(base_catalog, DS_MODEL, "medium"))
        self.assertTrue(route.deepseek_1214_version_evidence_ok(base_catalog, DS_MODEL))
        self.assertFalse(route.deepseek_1214_version_evidence_ok(base_catalog, f"{DS_MODEL}-1017", "high"))

        def mutated_catalog(fn):
            cat = copy.deepcopy(base_catalog)
            for entry in cat:
                if entry["model"] == DS_MODEL:
                    fn(entry)
            return cat

        bad_catalogs = (
            ("checkpoint_1017", mutated_catalog(lambda e: e.__setitem__("checkpoint", "1017"))),
            ("missing_checkpoint", mutated_catalog(lambda e: e.pop("checkpoint", None))),
            ("status_unlisted", mutated_catalog(lambda e: e.__setitem__("status", "unlisted"))),
            ("status_deprecated", mutated_catalog(lambda e: e.__setitem__("status", "deprecated"))),
            ("missing_1214_evidence", mutated_catalog(lambda e: e.__setitem__("evidence", []))),
        )
        for name, cat in bad_catalogs:
            with self.subTest(catalog_case=name):
                self.assertFalse(route.deepseek_1214_version_evidence_ok(cat, DS_MODEL, "high"))
                cfg, snap = _deepseek_env(catalog=cat)
                res = route.route(_impl_node(est_lines=20), cfg, snap, NOW_ISO)
                self.assertEqual(res["reason"], "no_legal_candidate", (name, res))

        # Model name containing 1017 rejected directly in route()
        cat_1017 = copy.deepcopy(base_catalog)
        for entry in cat_1017:
            if entry["model"] == DS_MODEL:
                entry = copy.deepcopy(entry)
                entry["model"] = f"{DS_MODEL}-1017"
                cat_1017.append(entry)
        cfg1017, snap1017 = _deepseek_env(
            model=f"{DS_MODEL}-1017",
            source=f"catalog/model-info.json#{DS_MODEL}-1017/high",
            catalog=cat_1017,
        )
        res1017 = route.route(_impl_node(est_lines=20), cfg1017, snap1017, NOW_ISO)
        self.assertEqual(res1017["reason"], "no_legal_candidate", res1017)


class DeepSeekRankingEscalationAndGuardTests(unittest.TestCase):
    """Ranking, high-risk diagnose fallback, host:local fallback, escalation, cross-family, and guardrails."""

    def _public_env_with_deepseek_and_grok(self, *, include_codex_local=False, include_codex_remote=False):
        pub = _load_public_routing()
        lanes_list = [
            lane(
                "deepseek-vm", agent="vm", account_lane="deepseek", placement="vm_free",
                priority=0, key="gateway", launch_model=DS_GROUP_LM,
            ),
            lane(
                "deepseek-local", agent="grok", account_lane="deepseek", placement="local",
                priority=2, key="gateway", launch_model=DS_GROUP_LM,
            ),
            lane(
                "grok-local", agent="grok", account_lane="grok", placement="local",
                priority=3, key="direct",
            ),
        ]
        accts_list = [
            account("acct-ds-1", lane="deepseek", family="deepseek", group="deepseek", paid=False,
                    windows={"5h": 80, "7d": 75, "30d": 90}),
            account("acct-gx-1", lane="grok", family="xai", group="xai", paid=False,
                    windows={"5h": 80, "7d": 75}),
        ]
        rmap_lanes = {
            "deepseek": {"group": "deepseek", "required_windows": ["5h", "7d"]},
            "grok": {"group": "xai", "required_windows": ["7d"]},
        }
        ka = [
            {"key": "gateway", "account": "acct-ds-1", "model": DS_MODEL, "allowed": True},
        ]
        gm = {"deepseek": ["acct-ds-1"], "xai": ["acct-gx-1"]}
        if include_codex_local or include_codex_remote:
            accts_list.append(
                account("acct-oa-1", lane="codex", family="openai", group="openai", paid=False,
                        windows={"5h": 85, "7d": 80})
            )
            rmap_lanes["codex"] = {"group": "openai", "required_windows": ["5h", "7d"]}
            gm["openai"] = ["acct-oa-1"]
        if include_codex_local:
            lanes_list.append(
                lane("codex-local", agent="codex", account_lane="codex", placement="local", priority=2, key="direct")
            )
        if include_codex_remote:
            lanes_list.append(
                lane("codex-remote", agent="codex", account_lane="codex", placement="remote-a", priority=1, key="direct")
            )

        cfg, snap = build_env(
            pub["ratings"],
            lanes_list,
            accts_list,
            groups=copy.deepcopy(pub["groups"]),
            group_members=gm,
            account_windows=copy.deepcopy(pub["account_windows"]),
            key_allow=ka,
            readings_map={"lanes": rmap_lanes, "providers": {}, "valid": True},
            taken_at=NOW_ISO,
        )
        cfg["routing"]["native_cloud_local_ban"] = copy.deepcopy(pub["native_cloud_local_ban"])
        cfg["routing"]["model_family"] = copy.deepcopy(pub["model_family"])
        if include_codex_remote:
            cfg["orca_remote"] = orca_remote(agents=("codex",), repo="org-a/repo-open")
        return cfg, snap

    def test_ranking_small_normal_implement_and_diagnose_prefer_deepseek_over_grok(self) -> None:
        cfg, snap = self._public_env_with_deepseek_and_grok()
        for risk, expected_effort in (("small", "medium"), ("normal", "high")):
            with self.subTest(mode="implement", risk=risk):
                res = route.route(_impl_node(est_lines=30, risk=risk), cfg, snap, NOW_ISO)
                self.assertEqual((res["lane_id"], res["model"], res["effort"], res["launch_model"]),
                                 ("deepseek-vm", DS_MODEL, expected_effort, DS_GROUP_LM), res)
            with self.subTest(mode="diagnose", risk=risk):
                res = route.route(_diag_node(risk=risk), cfg, snap, NOW_ISO)
                self.assertEqual((res["lane_id"], res["model"], res["effort"], res["launch_model"]),
                                 ("deepseek-local", DS_MODEL, expected_effort, DS_GROUP_LM), res)

    def test_high_risk_diagnose_excludes_s_tier_and_host_local_fallback_scenarios(self) -> None:
        # Normal placement: risk="high" diagnose excludes S-tier (deepseek & grok) and falls back to M/L (gpt-6.3-astra).
        cfg, snap = self._public_env_with_deepseek_and_grok(include_codex_local=True, include_codex_remote=True)
        res = route.route(_diag_node(risk="high"), cfg, snap, NOW_ISO)
        self.assertEqual((res["model"], res["effort"]), ("gpt-6.3-astra", "xhigh"), res)
        self.assertIn({"cand": f"deepseek-local/{DS_MODEL}", "reason": "below_min_tier"}, res["excluded"])
        self.assertIn({"cand": "grok-local/grok-4.7", "reason": "below_min_tier"}, res["excluded"])

        # Scenario A: host:local with local M/L lane -> excludes S-tier and remote codex-remote, selects local M/L.
        res_a = route.route(_diag_node(risk="high"), cfg, snap, NOW_ISO, placement_constraint="host:local")
        self.assertEqual((res_a["lane_id"], res_a["placement"], res_a["model"]),
                         ("codex-local", "local", "gpt-6.3-astra"), res_a)
        self.assertIn({"cand": "codex-remote/gpt-6.3-astra", "reason": "placement_constraint"}, res_a["excluded"])
        self.assertIn({"cand": f"deepseek-local/{DS_MODEL}", "reason": "below_min_tier"}, res_a["excluded"])

        # Scenario B: host:local with ONLY local S-tier lanes and remote codex-remote -> no_legal_candidate.
        cfg_b, snap_b = self._public_env_with_deepseek_and_grok(include_codex_local=False, include_codex_remote=True)
        res_b = route.route(_diag_node(risk="high"), cfg_b, snap_b, NOW_ISO, placement_constraint="host:local")
        self.assertEqual(res_b["reason"], "no_legal_candidate", res_b)
        self.assertIn({"cand": f"deepseek-local/{DS_MODEL}", "reason": "below_min_tier"}, res_b["excluded"])
        self.assertIn({"cand": "codex-remote/gpt-6.3-astra", "reason": "placement_constraint"}, res_b["excluded"])

    def test_class_m_l_high_and_substantive_failure_escalation_exclude_deepseek(self) -> None:
        cfg, snap = self._public_env_with_deepseek_and_grok(include_codex_local=True)
        # Class M (est_lines=150), Class L (est_lines=400), high risk -> all exclude deepseek with below_min_tier
        for name, node in (
            ("class_m", _impl_node(est_lines=150, risk="normal")),
            ("class_l", _impl_node(est_lines=400, risk="normal")),
            ("high_risk", _impl_node(est_lines=20, risk="high")),
        ):
            with self.subTest(case=name):
                res = route.route(node, cfg, snap, NOW_ISO)
                self.assertNotEqual(res.get("family"), "deepseek", res)
                self.assertIn({"cand": f"deepseek-vm/{DS_MODEL}", "reason": "below_min_tier"}, res["excluded"])

        # Substantive failure escalation from S -> M excludes deepseek
        stickiness = route.escalate_min_tier_for_substantive_failures("S", 1)
        res_esc = route.route(_impl_node(est_lines=20, risk="normal"), cfg, snap, NOW_ISO, writer_stickiness=stickiness)
        self.assertNotEqual(res_esc.get("family"), "deepseek", res_esc)
        self.assertIn({"cand": f"deepseek-vm/{DS_MODEL}", "reason": "below_min_tier"}, res_esc["excluded"])

    def test_writer_family_and_never_reviewer(self) -> None:
        # Even if a review rating is configured for deepseek, avoid_for=['block_impl', 'review'] + writer_family block it.
        cfg, snap = _deepseek_env(task_type="review", agent="grok", placement="local", lane_id="deepseek-local")
        node_other_writer = {
            "id": "rev-1", "type": "review", "risk": "normal", "stage": "work",
            "repo": "org-a/repo-open", "writer": verified_writer("openai"), "data": node_data(),
        }
        res_avoid = route.route(node_other_writer, cfg, snap, NOW_ISO, required_reviewer_families=1)
        self.assertEqual(res_avoid["reason"], "no_legal_candidate", res_avoid)
        self.assertIn({"cand": f"deepseek-local/{DS_MODEL}", "reason": "below_min_tier"}, res_avoid["excluded"])

        node_ds_writer = dict(node_other_writer, writer=verified_writer("deepseek"))
        res_writer = route.route(node_ds_writer, cfg, snap, NOW_ISO, required_reviewer_families=1)
        self.assertEqual(res_writer["reason"], "no_legal_candidate", res_writer)
        self.assertIn({"cand": f"deepseek-local/{DS_MODEL}", "reason": "writer_family"}, res_writer["excluded"])

    def test_bundle_dual_role_cannot_make_deepseek_a_reviewer(self):
        cfg, snap = self._public_env_with_deepseek_and_grok(include_codex_local=True)
        routing = cfg["routing"]
        routing["tier_table"] = _load_public_routing()["tier_table"]
        ratings = {r["id"]: r for r in routing["ratings"]}
        ds, codex = ratings["implement-deepseek"], ratings["implement-codex"]
        routing["ratings"] = [ds, codex]
        ds.update(roles=["writer", "reviewer"], tiers=["bounded_fix"])
        codex.update(roles=["writer"], tiers=["bounded_fix"])
        node = _impl_node(bundle_assign=True, size={"estimate_lines": 30})
        refused = route.route(node, cfg, snap, NOW_ISO)
        self.assertEqual(refused.get("reason"), "insufficient_reviewers", refused)
        codex["roles"].append("reviewer")
        picked = route.route(node, cfg, snap, NOW_ISO)
        self.assertEqual(picked["writer"]["family"], "deepseek", picked)
        self.assertEqual([r["family"] for r in picked["reviewers"]], ["openai"])

    def test_preflight_distinguishes_unconfigured_pool_from_inactive_lane(self):
        cfg, _ = _deepseek_env()
        routing, lanes = cfg["routing"], cfg["lanes"]
        routing["group_members"] = {}
        other = lane("spare-vm", agent="vm", account_lane="other", placement="vm_free")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plant_json(root, "routing.json", routing)
            pool = lanes["lanes"].pop()
            lanes["lanes"].append(other)
            plant_json(root, "lanes.json", lanes)
            self.assertIsNone(route.preflight_lanes_config(root))
            routing["group_members"] = {"deepseek": ["acct-ds-1"]}
            plant_json(root, "routing.json", routing)
            self.assertEqual(route.preflight_lanes_config(root), "rated_lane_not_live (implement-deepseek)")
            lanes["lanes"].append(dict(pool, status="stopped"))
            plant_json(root, "lanes.json", lanes)
            self.assertEqual(route.preflight_lanes_config(root), "rated_lane_not_live (deepseek-vm:stopped)")

    def test_guardrail_deepseek_local_with_orca_agent_claude_blocked_by_native_cloud_local_ban(self) -> None:
        cfg, snap = _deepseek_env(
            task_type="diagnose",
            agent="grok",
            placement="local",
            lane_id="deepseek-local",
            extra_lane={"orca_agent": "claude"},
            native_cloud_local_ban={"claude": ["implement", "review", "diagnose"]},
            repo_local_only=False,
        )
        res = route.route(_diag_node(risk="normal"), cfg, snap, NOW_ISO)
        self.assertEqual(res["reason"], "no_legal_candidate", res)
        self.assertIn(
            {"cand": f"deepseek-local/{DS_MODEL}", "reason": route.NATIVE_CLOUD_LOCAL_BAN_REASON},
            res["excluded"],
        )

    def test_pr796_snapshot_config_dir_passthrough_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_dir = Path(os.path.realpath(tmpdir)) / "cfg"
            cfg_dir.mkdir(parents=True)
            cap_script = plant_executable(cfg_dir, "capacity.sh")
            plant_json(cfg_dir, "limits.json", limits())
            plant_json(cfg_dir, "readings-map.json", {
                "lanes": {},
                "providers": {
                    "provider-wb": {
                        "lane": "deepseek",
                        "family": "deepseek",
                        "group": "deepseek",
                        "paid": False,
                        "required_windows": ["credits"],
                    },
                },
            })
            plant_json(cfg_dir, "local-exec.json", {"entries": {"capacity_script": str(cap_script)}})
            cap_out = (
                f"实时余量（阈值 10%，生成于 {NOW_ISO}）\n"
                "通道         账户       余量详情                           状态   重置时间        来源\n"
                "provider-wb  acct-ds-6  Credits 80% · Extra credits 0%    可用   12-31T00:00Z  实测/wb\n"
            )
            seen_env = []
            base_runner = capacity_ps_worker_runner(capacity_out=cap_out, workers_json=workers_payload([]))

            def spy_runner(argv, timeout=None, env=None):
                if argv and any("capacity.sh" in str(a) for a in argv):
                    seen_env.append(dict(env or {}))
                return base_runner(argv, timeout=timeout, env=env)

            snap = readings.snapshot(now=NOW_DT, config_dir=cfg_dir, run_cmd=spy_runner)
            self.assertNotIn("reason", snap, snap)
            self.assertTrue(snap["capacity_fresh"])
            self.assertEqual(len(seen_env), 1)
            self.assertEqual(seen_env[0].get("WORKRO_CONFIG_DIR"), str(cfg_dir))
            self.assertEqual(snap["accounts"][0]["lane"], "deepseek")
            self.assertEqual(snap["accounts"][0]["state"], "enough")
            self.assertIs(snap["accounts"][0]["paid"], False)

    def test_provider_required_windows_on_other_lanes_still_route(self) -> None:
        cases = (
            ("cursor", "cursor", "composer-2.5", ["cursor_models"], {"cursor_models": 50}, 50),
            ("codex", "openai", "gpt-6.2-sol", ["5h", "weekly"], {"5h": 50, "7d": 40}, 40),
            ("codex", "openai", "gpt-6.2-sol", ["5h", "7d"], {"5h": 50, "7d": 40}, 40),
        )
        account_windows = {
            "subscription": {"required": ["5h", "7d"], "optional": ["30d"]},
            "paid": {"required": [], "optional": ["5h", "7d", "30d"]},
        }
        for lane_name, family, model, required, windows, expected in cases:
            with self.subTest(lane=lane_name, required=required):
                rmap = {
                    "valid": True,
                    "lanes": {},
                    "providers": {
                        "prov-x": {
                            "lane": lane_name,
                            "family": family,
                            "group": family,
                            "paid": False,
                            "required_windows": required,
                        },
                    },
                }
                cfg, snap = build_env(
                    [rating("impl-x", task_type="implement", agent=lane_name, family=family, group=family,
                            model=model)],
                    [lane("local-a", agent=lane_name, account_lane=lane_name, placement="local")],
                    [account("acct-a1", lane=lane_name, family=family, group=family, windows=windows)],
                    account_windows=account_windows,
                    readings_map=rmap,
                    taken_at=NOW_ISO,
                )
                res = route.route(_impl_node(est_lines=30, risk="small"), cfg, snap, NOW_ISO)
                self.assertEqual(res.get("account"), "acct-a1", res)
                raw = {"account": "acct-a1", "lane": lane_name, "family": family, "group": family,
                       "paid": False, "state": "enough", "windows": windows}
                self.assertEqual(route._remaining_window(raw, _load_public_routing(), rmap), expected)

    def test_extended_required_windows_on_other_lanes_enforce_account_windows(self) -> None:
        refused_cases = (
            (["credits"], {"credits": 80}, ["30d"]),
            (["total_credits"], {"total_credits": 80}, ["30d"]),
            (["30d"], {"30d": 80}, ["credits"]),
            (["30d"], {"5h": 80, "7d": 70, "30d": 80}, ["credits"]),
            (["extra_credits"], {"extra_credits": 80}, ["30d"]),
        )

        def make_rmap(where: str, required: list) -> dict:
            if where == "lanes":
                return {"valid": True, "lanes": {"grok": {"group": "xai", "required_windows": required}}, "providers": {}}
            return {
                "valid": True,
                "lanes": {},
                "providers": {
                    "prov-x": {
                        "lane": "grok",
                        "family": "xai",
                        "group": "xai",
                        "paid": False,
                        "required_windows": required,
                    },
                },
            }

        for where in ("lanes", "providers"):
            for required, windows, optional in refused_cases:
                with self.subTest(where=where, required=required, optional=optional, windows=windows):
                    account_windows = {
                        "subscription": {"required": ["5h", "7d"], "optional": optional},
                        "paid": {"required": [], "optional": ["5h", "7d", "30d"]},
                    }
                    cfg, snap = build_env(
                        [rating("impl-x", task_type="implement", agent="grok", family="xai", group="xai",
                                model="grok-4.7")],
                        [lane("local-a", agent="grok", account_lane="grok", placement="local")],
                        [account("acct-a1", lane="grok", family="xai", group="xai", windows=windows)],
                        account_windows=account_windows,
                        readings_map=make_rmap(where, required),
                        taken_at=NOW_ISO,
                    )
                    res = route.route(_impl_node(est_lines=30, risk="small"), cfg, snap, NOW_ISO)
                    self.assertEqual(res["reason"], "no_legal_candidate", res)
                    self.assertIn({"cand": "local-a/grok-4.7/acct-a1", "reason": "capacity_unknown"}, res["excluded"])

            with self.subTest(where=where, allowed_credits=True):
                account_windows = {
                    "subscription": {"required": ["5h", "7d"], "optional": ["credits"]},
                    "paid": {"required": [], "optional": ["5h", "7d", "30d"]},
                }
                cfg, snap = build_env(
                    [rating("impl-x", task_type="implement", agent="grok", family="xai", group="xai",
                            model="grok-4.7")],
                    [lane("local-a", agent="grok", account_lane="grok", placement="local")],
                    [account("acct-a1", lane="grok", family="xai", group="xai", windows={"credits": 80})],
                    account_windows=account_windows,
                    readings_map=make_rmap(where, ["credits"]),
                    taken_at=NOW_ISO,
                )
                res = route.route(_impl_node(est_lines=30, risk="small"), cfg, snap, NOW_ISO)
                self.assertEqual(res.get("account"), "acct-a1", res)


if __name__ == "__main__":
    unittest.main()
