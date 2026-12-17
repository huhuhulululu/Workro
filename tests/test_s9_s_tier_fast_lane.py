"""S9 S-tier fast lane: an S-class bounded fix promotes an M-tier bounded-fix lane before L-tier cloud.

Synthetic fixtures only. The real routing/lanes/limits configs and catalog provide the models:
grok-4.7 (tier S, best_for bounded_fix), composer-2.5 (tier M, best_for bounded_fix) and
gemini-4-neon (tier L, bounded_fix not in best_for at effort high).
"""

from __future__ import annotations

import copy
import json
import unittest

from tests._helpers_route import make_account
from tests.test_route_implement_ranking import (
    NOW,
    _build_real_env,
    _impl_node,
    _live_lane,
    _load_real_configs,
)
from workro.policy import default_catalog_path
from workro.route import route

PLANE_CAPS = {"cloud": 4, "remote": 3, "vm": 3, "local": 3}
LANE_CAPS = {"agy-cloud": 4, "grok-local": 3, "cursor-local": 3, "agy-local": 3}
ALL_LANES = ("agy-cloud", "cursor-local", "grok-local")


def _accounts(*, grok_exhausted=True, extra=()):
    grok = (make_account("acct-grok", lane="grok", family="xai", group="xai",
                         state="exhausted", windows={"5h": 0, "7d": 0})
            if grok_exhausted else
            make_account("acct-grok", lane="grok", family="xai", group="xai",
                         windows={"5h": 90, "7d": 90}))
    return [
        make_account("acct-agy", lane="agy", family="google", group="Gemini Models",
                     windows={"5h": 90, "7d": 90}),
        make_account("acct-cursor", lane="cursor", family="cursor", group="cursor",
                     windows={"5h": 90, "7d": 90}),
        grok,
        *extra,
    ]


def _s_node(risk="normal"):
    # 80 lines, 1 file, normal risk: class S, bounded-fix shaped.
    return _impl_node("example/repo", risk=risk, est_lines=80, owned_files=["src/app.py"])


def _excluded(res):
    return {(row["cand"], row["reason"]) for row in res.get("excluded", [])}


class STierFastLaneTests(unittest.TestCase):
    def setUp(self):
        self.docs = _load_real_configs()

    def _env(self, lane_ids=ALL_LANES, *, accounts=None, lane_overrides=None):
        lane_overrides = lane_overrides or {}
        lanes = [_live_lane(self.docs["lanes"]["lanes"], lid, **lane_overrides.get(lid, {})) for lid in lane_ids]
        _, config, snapshot = _build_real_env(
            self.docs,
            lanes=lanes,
            accounts=accounts if accounts is not None else _accounts(),
            plane_caps=PLANE_CAPS,
            lane_caps={lid: LANE_CAPS[lid] for lid in lane_ids},
            local_workers=[2, 3],
        )
        return config, snapshot

    def test_grok_exhausted_promotes_cursor_composer_over_l_tier_cloud(self):
        config, snapshot = self._env()
        res = route(_s_node(), config, snapshot, NOW)
        self.assertEqual((res.get("lane_id"), res.get("model")), ("cursor-local", "composer-2.5"), res)
        self.assertEqual(res.get("placement"), "local", res)
        self.assertIn(("grok-local/grok-4.7/acct-grok", "capacity_exhausted"), _excluded(res))

    def test_grok_healthy_exact_fit_stays_ahead_of_composer(self):
        config, snapshot = self._env(accounts=_accounts(grok_exhausted=False))
        res = route(_s_node(), config, snapshot, NOW)
        self.assertEqual((res.get("lane_id"), res.get("model")), ("grok-local", "grok-4.7"), res)

    def test_high_risk_s_sized_task_routes_off_machine_cloud(self):
        config, snapshot = self._env()
        res = route(_s_node(risk="high"), config, snapshot, NOW)
        self.assertEqual((res.get("lane_id"), res.get("placement")), ("agy-cloud", "agy_cloud"), res)
        self.assertEqual(res.get("model"), "gemini-4-neon", res)

    def test_m_tier_lane_cap_full_spills_to_cloud(self):
        config, snapshot = self._env()
        res = route(_s_node(), config, snapshot, NOW, inflight_by_lane={"cursor-local": 3, "agy-cloud": 0})
        self.assertEqual((res.get("lane_id"), res.get("placement")), ("agy-cloud", "agy_cloud"), res)
        self.assertIn(("cursor-local/composer-2.5", "lane_inflight_cap"), _excluded(res))
        # Plane cap full on local also spills the promoted M-tier lane to cloud.
        res_plane = route(_s_node(), config, snapshot, NOW,
                          inflight_by_lane={"agy-cloud": 0, "cursor-local": 0},
                          inflight_by_plane={"local": 3, "cloud": 0})
        self.assertEqual(res_plane.get("lane_id"), "agy-cloud", res_plane)

    def test_unhealthy_m_tier_is_not_promoted(self):
        accounts = _accounts()
        for row in accounts:
            if row["lane"] == "cursor":
                row["windows"] = {"5h": 90, "7d": 10}
        config, snapshot = self._env(accounts=accounts)
        res = route(_s_node(), config, snapshot, NOW)
        self.assertEqual(res.get("lane_id"), "agy-cloud", res)

    def test_m_tier_below_20_percent_remaining_is_not_promoted(self):
        # Weekly window healthy, but the routed remaining window is 19%: below the 20% floor.
        accounts = _accounts()
        accounts[1]["windows"] = {"5h": 19, "7d": 90}
        config, snapshot = self._env(accounts=accounts)
        res = route(_s_node(), config, snapshot, NOW)
        self.assertEqual(res.get("lane_id"), "agy-cloud", res)

    def test_m_tier_at_20_percent_remaining_is_promoted(self):
        accounts = _accounts()
        accounts[1]["windows"] = {"5h": 20, "7d": 90}
        config, snapshot = self._env(accounts=accounts)
        res = route(_s_node(), config, snapshot, NOW)
        self.assertEqual((res.get("lane_id"), res.get("model")), ("cursor-local", "composer-2.5"), res)

    def test_l_tier_model_with_bounded_fix_is_never_promoted(self):
        # Synthetic catalog: gemini-4-neon/high (tier L) also lists bounded_fix. agy-local is a healthy
        # local L-tier lane; agy-cloud reads a weekly-low account so only agy-local could ever be
        # promoted. If L were promoted, agy-local would win; it must spill to agy-cloud instead.
        with open(default_catalog_path(), encoding="utf-8") as fh:
            catalog = json.load(fh)
        for entry in catalog:
            if entry.get("model") == "gemini-4-neon" and entry.get("effort") == "high":
                entry["best_for"] = sorted(set(entry.get("best_for") or ()) | {"bounded_fix"})
        accounts = _accounts(extra=[
            make_account("acct-agy-cloud", lane="agycloud", family="google", group="Gemini Models",
                         windows={"5h": 90, "7d": 10}),
        ])
        config, snapshot = self._env(
            ("agy-cloud", "agy-local", "grok-local"), accounts=accounts,
            lane_overrides={"agy-cloud": {"account_lane": "agycloud"}})
        config["readings_map"]["lanes"]["agycloud"] = copy.deepcopy(config["readings_map"]["lanes"]["agy"])
        config["catalog"] = catalog
        res = route(_s_node(), config, snapshot, NOW)
        self.assertEqual((res.get("lane_id"), res.get("account")), ("agy-cloud", "acct-agy-cloud"), res)
        self.assertEqual(res.get("model"), "gemini-4-neon", res)

    def test_local_only_repo_still_fails_closed(self):
        config, snapshot = self._env()
        node = _impl_node("private/repo", risk="normal", est_lines=80, owned_files=["src/app.py"])
        res = route(node, config, snapshot, NOW, inflight_by_lane={"cursor-local": 3})
        self.assertFalse(res.get("ok", False), res)
        self.assertIn(("agy-cloud/gemini-4-neon", "local_only"), _excluded(res))


if __name__ == "__main__":
    unittest.main()
