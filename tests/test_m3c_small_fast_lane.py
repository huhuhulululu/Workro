"""M3C small-fix fast lane: bounded implement fixes prefer an exact-fit fast lane.

Synthetic fixtures only. The real routing/lanes/limits configs and catalog provide the
models: grok-4.7 (tier S, best_for bounded_fix), composer-2.5 (tier M, best_for
bounded_fix) and gemini-4-neon (tier L, bounded_fix not in best_for at effort high).
"""

from __future__ import annotations

import copy
import unittest

from tests._helpers_route import make_account
from tests.test_route_implement_ranking import (
    NOW,
    _build_real_env,
    _impl_node,
    _live_lane,
    _load_real_configs,
)
from workro.route import _is_test_path, route

PLANE_CAPS = {"cloud": 4, "remote": 3, "vm": 3, "local": 3}
LANE_CAPS = {"agy-cloud": 4, "grok-local": 3, "cursor-local": 3, "agy-local": 3, "grok-vm": 2}


def _accounts(*, grok_windows=None, grok_paid=False):
    rows = [
        make_account("acct-agy", lane="agy", family="google", group="Gemini Models",
                     windows={"5h": 90, "7d": 90}),
        make_account("acct-cursor", lane="cursor", family="cursor", group="cursor",
                     windows={"5h": 90, "7d": 90}),
    ]
    if grok_paid:
        rows.append(make_account("acct-grok-sub", lane="grok", family="xai", group="xai",
                                 state="exhausted", windows={"5h": 0, "7d": 0}))
        rows.append(make_account("acct-grok-paid", lane="grok", family="xai", group="xai",
                                 paid=True, windows={"5h": 95, "7d": 95}))
    else:
        rows.append(make_account("acct-grok", lane="grok", family="xai", group="xai",
                                 windows=grok_windows or {"5h": 90, "7d": 90}))
    return rows


def _excluded(res):
    return {(row["cand"], row["reason"]) for row in res.get("excluded", [])}


class SmallFastLaneTests(unittest.TestCase):
    def setUp(self):
        self.docs = _load_real_configs()

    def _env(self, lane_ids=("agy-cloud", "grok-local"), *, lane_overrides=None, accounts=None,
             paid_accounts=None, ratings=None):
        lane_overrides = lane_overrides or {}
        lanes = [_live_lane(self.docs["lanes"]["lanes"], lid, **lane_overrides.get(lid, {})) for lid in lane_ids]
        _, config, snapshot = _build_real_env(
            self.docs,
            lanes=lanes,
            accounts=accounts if accounts is not None else _accounts(),
            ratings=ratings,
            plane_caps=PLANE_CAPS,
            lane_caps={lid: LANE_CAPS[lid] for lid in lane_ids},
            local_workers=[2, 3],
            paid_accounts=paid_accounts,
        )
        return config, snapshot

    def test_small_bounded_fix_picks_exact_fit_fast_lane_over_l_tier_cloud(self):
        config, snapshot = self._env()
        # Normal risk, 40 lines, 1 file: class S. grok-4.7/high is an exact fit (tier_excess 0)
        # with bounded_fix; gemini-4-neon/high on agy-cloud is L tier (tier_excess 2).
        node = _impl_node("example/repo", risk="normal", est_lines=40, owned_files=["src/app.py"])
        res = route(node, config, snapshot, NOW, inflight_by_lane={"agy-cloud": 0, "grok-local": 0})
        self.assertEqual((res.get("lane_id"), res.get("placement")), ("grok-local", "local"), res)
        self.assertEqual(res["model"], "grok-4.7", res)

        # Small risk with a fixed-effort rating set: the same exact-fit fast lane wins.
        ratings = copy.deepcopy([r for r in self.docs["routing"]["ratings"] if r["task_type"] == "implement"])
        for rating in ratings:
            rating["effort"] = "high"
        config_s, snapshot_s = self._env(ratings=ratings)
        small = _impl_node("example/repo", risk="small", est_lines=40, owned_files=["src/app.py"])
        res_s = route(small, config_s, snapshot_s, NOW, inflight_by_lane={"agy-cloud": 0, "grok-local": 0})
        self.assertEqual((res_s.get("lane_id"), res_s.get("placement")), ("grok-local", "local"), res_s)

    def test_small_fix_line_limit_is_40(self):
        """One file: 40 lines still prefers the fast lane, 41 lines goes to the stronger writer."""
        config, snapshot = self._env()
        for est_lines, lane_id in ((40, "grok-local"), (41, "agy-cloud")):
            with self.subTest(est_lines=est_lines):
                node = _impl_node("example/repo", risk="normal", est_lines=est_lines, owned_files=["src/app.py"])
                res = route(node, config, snapshot, NOW)
                self.assertEqual(res.get("lane_id"), lane_id, res)

    def test_test_files_do_not_count_toward_the_file_limit(self):
        """One or two files that are no tests qualify, whatever the number of test files."""
        config, snapshot = self._env(("agy-cloud", "cursor-local", "grok-local"))
        tests = ["tests/test_app.py", "tests/unit/helpers.py"]
        cases = (
            ("one_source_two_tests", ["src/app.py", *tests], "grok-local"),
            ("two_sources_one_test", ["src/app.py", "src/util.py", tests[0]], "cursor-local"),
            ("three_sources", ["src/a.py", "src/b.py", "src/c.py"], "agy-cloud"),
            ("three_sources_one_test", ["src/a.py", "src/b.py", "src/c.py", tests[0]], "agy-cloud"),
            ("one_test_alone", tests[:1], "agy-cloud"),
            ("tests_alone", tests, "agy-cloud"),
            ("test_beside_sources_alone", ["src/app_test.py"], "agy-cloud"),
        )
        for name, files, lane_id in cases:
            with self.subTest(name):
                node = _impl_node("example/repo", risk="normal", est_lines=40, owned_files=files)
                res = route(node, config, snapshot, NOW)
                self.assertEqual(res.get("lane_id"), lane_id, res)

    def test_which_paths_are_tests(self):
        for path in ("tests/data.json", "pkg/tests/helpers.py", "./tests/x.py", "src/test_app.py",
                     "src/app_test.py", "web/app.test.ts", "web/app.spec.tsx"):
            with self.subTest(path):
                self.assertTrue(_is_test_path(path))
        for path in ("src/app.py", "tests", "src/tests.py", "src/latest_app.py", "src/contests/app.py",
                     "src/test_app.sh", "src/testing/app.py"):
            with self.subTest(path):
                self.assertFalse(_is_test_path(path))

    def test_class_m_bounded_fix_at_limits_picks_exact_fit_fast_lane(self):
        config, snapshot = self._env(("agy-cloud", "cursor-local", "grok-local"))
        # 40 lines, 2 files: class M. composer-2.5/high is the M-tier exact fit; grok-4.7 (S)
        # is below the minimum tier and gemini-4-neon (L) is over-provisioned.
        node = _impl_node("example/repo", risk="normal", est_lines=40,
                          owned_files=["src/app.py", "src/util.py"])
        res = route(node, config, snapshot, NOW)
        self.assertEqual((res.get("lane_id"), res.get("model")), ("cursor-local", "composer-2.5"), res)
        self.assertIn(("grok-local/grok-4.7", "below_min_tier"), _excluded(res))

    def test_spills_off_machine_when_fast_lane_capped_not_live_or_unhealthy(self):
        node = _impl_node("example/repo", risk="normal", est_lines=40, owned_files=["src/app.py"])

        with self.subTest("lane_cap"):
            config, snapshot = self._env()
            res = route(node, config, snapshot, NOW, inflight_by_lane={"agy-cloud": 0, "grok-local": 3})
            self.assertEqual((res.get("lane_id"), res.get("placement")), ("agy-cloud", "agy_cloud"), res)
            self.assertIn(("grok-local/grok-4.7", "lane_inflight_cap"), _excluded(res))

        with self.subTest("plane_cap"):
            config, snapshot = self._env()
            res = route(node, config, snapshot, NOW, inflight_by_lane={"agy-cloud": 0, "grok-local": 0},
                        inflight_by_plane={"local": 3, "cloud": 0})
            self.assertEqual(res.get("lane_id"), "agy-cloud", res)

        with self.subTest("not_live"):
            config, snapshot = self._env(lane_overrides={"grok-local": {"status": "stopped"}})
            res = route(node, config, snapshot, NOW)
            self.assertEqual(res.get("lane_id"), "agy-cloud", res)
            self.assertIn(("grok-local/grok-4.7", "lane_not_live"), _excluded(res))

        with self.subTest("unhealthy_account"):
            config, snapshot = self._env(accounts=_accounts(grok_windows={"5h": 10, "7d": 10}))
            res = route(node, config, snapshot, NOW)
            self.assertEqual(res.get("lane_id"), "agy-cloud", res)

        with self.subTest("cloud_also_capped_stays_capped"):
            config, snapshot = self._env()
            res = route(node, config, snapshot, NOW, inflight_by_lane={"agy-cloud": 4, "grok-local": 3})
            self.assertFalse(res.get("ok", False), res)
            self.assertIn(("agy-cloud/gemini-4-neon", "lane_inflight_cap"), _excluded(res))
            self.assertIn(("grok-local/grok-4.7", "lane_inflight_cap"), _excluded(res))

    def test_high_risk_large_or_wide_tasks_keep_off_machine_l_tier_lane(self):
        config, snapshot = self._env(("agy-cloud", "cursor-local", "grok-local"))
        cases = {
            "risk_high": _impl_node("example/repo", risk="high", est_lines=40, owned_files=["src/app.py"]),
            "over_40_lines": _impl_node("example/repo", risk="normal", est_lines=41,
                                        owned_files=["src/app.py", "src/util.py"]),
            "three_files": _impl_node("example/repo", risk="normal", est_lines=40,
                                      owned_files=["src/a.py", "src/b.py", "src/c.py"]),
        }
        for name, node in cases.items():
            with self.subTest(name):
                res = route(node, config, snapshot, NOW)
                self.assertEqual((res.get("lane_id"), res.get("placement")), ("agy-cloud", "agy_cloud"), res)
                self.assertEqual(res["model"], "gemini-4-neon", res)
        # L-tier tasks never select an S or M fast-lane model, even with the cloud lane capped.
        for name in ("risk_high", "three_files"):
            with self.subTest(name + "_cloud_capped"):
                res = route(cases[name], config, snapshot, NOW, inflight_by_lane={"agy-cloud": 4})
                self.assertFalse(res.get("ok", False), res)
                self.assertIn(("grok-local/grok-4.7", "below_min_tier"), _excluded(res))
                self.assertIn(("cursor-local/composer-2.5", "below_min_tier"), _excluded(res))

    def test_paid_fast_lane_never_beats_subscription(self):
        accounts = [row for row in _accounts(grok_paid=True) if row["lane"] != "cursor"]
        config, snapshot = self._env(accounts=accounts, paid_accounts={"xai": ["acct-grok-paid"]})
        node = _impl_node("example/repo", risk="normal", est_lines=40, owned_files=["src/app.py"])
        res = route(node, config, snapshot, NOW)
        self.assertEqual((res.get("lane_id"), res.get("account")), ("agy-cloud", "acct-agy"), res)
        # The paid fast lane was legal: capping the subscription lane falls back to it.
        res_paid = route(node, config, snapshot, NOW, inflight_by_lane={"agy-cloud": 4})
        self.assertEqual((res_paid.get("lane_id"), res_paid.get("account")),
                         ("grok-local", "acct-grok-paid"), res_paid)

    def test_local_only_and_restricted_repos_unchanged(self):
        config, snapshot = self._env(("agy-cloud", "grok-local", "agy-local"))
        local_only = _impl_node("private/repo", risk="normal", est_lines=40, owned_files=["src/app.py"])
        restricted = _impl_node("example/repo", risk="normal", est_lines=40, owned_files=["src/app.py"])
        restricted["data"] = {**restricted["data"], "repo_class": "restricted"}
        for name, node in (("local_only", local_only), ("restricted", restricted)):
            with self.subTest(name):
                res = route(node, config, snapshot, NOW)
                self.assertEqual(res.get("placement"), "local", res)
                self.assertIn(("agy-cloud/gemini-4-neon", "local_only"), _excluded(res))
                # Fail-closed: with every local lane capped, nothing spills off-machine.
                capped = route(node, config, snapshot, NOW, inflight_by_lane={"grok-local": 3, "agy-local": 3})
                self.assertFalse(capped.get("ok", False), capped)
                self.assertIsNone(capped.get("lane_id"), capped)
                self.assertIn(("agy-cloud/gemini-4-neon", "local_only"), _excluded(capped))

    def test_off_machine_placement_constraint_disables_preference(self):
        config, snapshot = self._env()
        node = _impl_node("example/repo", risk="normal", est_lines=40, owned_files=["src/app.py"])
        res = route(node, config, snapshot, NOW, placement_constraint="agy-cloud")
        self.assertEqual(res.get("lane_id"), "agy-cloud", res)

    def test_medium_or_low_risk_does_not_activate_preference(self):
        """Only the literal small and normal risks qualify; medium and low aliases keep today's order."""
        config, snapshot = self._env(("agy-cloud", "cursor-local"))
        for risk in ("medium", "low"):
            with self.subTest(risk):
                node = _impl_node("example/repo", risk=risk, est_lines=40, owned_files=["src/app.py"])
                res = route(node, config, snapshot, NOW)
                self.assertEqual(res.get("lane_id"), "agy-cloud", res)

    def test_healthy_model_window_counts_despite_low_weekly(self):
        """A healthy model window (cursor_models >= 20) qualifies even when 7d is below 20."""
        accounts = _accounts()
        for row in accounts:
            if row["lane"] == "cursor":
                row["windows"] = {"cursor_models": 90, "7d": 10}
        config, snapshot = self._env(("agy-cloud", "cursor-local"), accounts=accounts)
        config["readings_map"]["lanes"]["cursor"]["required_windows"] = ["cursor_models", "7d"]
        node = _impl_node("example/repo", risk="normal", est_lines=40,
                          owned_files=["src/app.py", "src/util.py"])
        res = route(node, config, snapshot, NOW)
        self.assertEqual(res.get("lane_id"), "cursor-local", res)
        # Both the model window and the weekly window below 20: unhealthy, spills off-machine.
        for row in snapshot["accounts"]:
            if row["lane"] == "cursor":
                row["windows"] = {"cursor_models": 10, "7d": 10}
        res_low = route(node, config, snapshot, NOW)
        self.assertEqual(res_low.get("lane_id"), "agy-cloud", res_low)

    def test_ineligible_exact_fit_is_not_promoted_over_off_machine_lane(self):
        """An unhealthy exact fit in the same tier as an eligible fast lane stays behind the healthy
        off-machine lane and behind the eligible fast lane itself (per-candidate eligibility)."""
        ratings = copy.deepcopy([r for r in self.docs["routing"]["ratings"] if r["task_type"] == "implement"])
        # grok-vm (vm_free) reads a separate account lane whose only account is at 5%.
        accounts = _accounts() + [
            make_account("acct-grok-vm", lane="grokvm", family="xai", group="xai",
                         windows={"5h": 5, "7d": 5}),
        ]
        config, snapshot = self._env(
            ("agy-cloud", "grok-local", "grok-vm"), accounts=accounts,
            lane_overrides={"grok-vm": {"placement": "vm_free", "account_lane": "grokvm"}})
        config["readings_map"]["lanes"]["grokvm"] = copy.deepcopy(config["readings_map"]["lanes"]["grok"])
        node = _impl_node("example/repo", risk="normal", est_lines=40, owned_files=["src/app.py"])
        res = route(node, config, snapshot, NOW)
        self.assertEqual((res.get("lane_id"), res.get("account")), ("grok-local", "acct-grok"), res)
        # With the eligible fast lane capped, the healthy off-machine lane wins, not the unhealthy one.
        res_capped = route(node, config, snapshot, NOW, inflight_by_lane={"grok-local": 3})
        self.assertEqual(res_capped.get("lane_id"), "agy-cloud", res_capped)


if __name__ == "__main__":
    unittest.main()
