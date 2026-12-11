"""Scenario-table unit tests for workro.route and workro.readings (task wk-route-cases).

Exercises routing rules and boundary cases with purely synthetic configs,
snapshots, nodes, and fake command runners without duplicating coverage already
in test_route.py, test_route_bundle.py, test_gates.py, test_readings.py,
test_keyallow.py, or test_replay.py.

Gaps on main are marked with ``@unittest.expectedFailure`` and a one-line gap
reason naming the missing behaviour.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from tests import config_test_dir
from workro import dispatch, readings
from workro.policy import policy_digest
from workro.route import ROUTE_ITEM_KEYS, load_config, route
from workro.types import VALID_FAMILIES

NOW = "2026-12-09T12:00:00Z"
NOW_DT = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)

# Bind canonical family tokens from VALID_FAMILIES so no vendor strings are hardcoded.
FAM_A, FAM_B, FAM_C, FAM_D, FAM_E = sorted(VALID_FAMILIES)


def _repo_policy(repos):
    policy = {
        "version": 1,
        "repos": {name: dict(entry) for name, entry in repos.items()},
        "legacy_policy": {
            "repos": {name: dict(entry) for name, entry in repos.items()},
        },
    }
    policy["sha256"] = policy_digest(policy)
    return policy


def _verified_writer(family):
    return {
        "actual_family": family,
        "verified": True,
        "verified_by": "ledger",
        "status": "verified",
    }


def _make_rating(
    rating_id,
    *,
    task_type="implement",
    agent="agent-a",
    family=FAM_A,
    group="grp-a",
    model="model-m1",
    effort="high",
    priority=0,
    source="benchmark",
):
    return {
        "id": rating_id,
        "source": source,
        "task_type": task_type,
        "agent": agent,
        "family": family,
        "group": group,
        "model": model,
        "effort": effort,
        "priority": priority,
    }


def _make_lane(
    lane_id,
    *,
    agent="agent-a",
    account_lane=None,
    placement="local",
    priority=0,
    key="direct",
    status="live",
    paused=None,
    paused_until=None,
):
    lane = {
        "id": lane_id,
        "agent": agent,
        "account_lane": account_lane if account_lane is not None else agent,
        "placement": placement,
        "priority": priority,
        "key": key,
        "status": status,
        "entry": "synth-entry",
        "submit_point": "synth-submit",
        "reject_codes": [17],
        "probe": "synth-probe",
        "source": "measured",
    }
    if paused is not None:
        lane["paused"] = paused
    if paused_until is not None:
        lane["paused_until"] = paused_until
    return lane


def _make_account(
    account,
    *,
    lane="agent-a",
    family=FAM_A,
    group="grp-a",
    paid=False,
    state="enough",
    windows=None,
    cooldown_until=None,
    reset_at=None,
):
    return {
        "lane": lane,
        "account": account,
        "family": family,
        "group": group,
        "paid": paid,
        "state": state,
        "windows": {"5h": 80, "7d": 80} if windows is None else windows,
        "cooldown_until": cooldown_until,
        "reset_at": reset_at,
    }


def _make_node(
    node_id="node-s1",
    *,
    task_type="implement",
    risk="normal",
    repo="org-a/repo-open",
    stage="work",
    data_level=None,
    writer=None,
    remote_repo=None,
):
    node = {
        "id": node_id,
        "type": task_type,
        "risk": risk,
        "repo": repo,
        "stages": [{"name": stage}],
        "data": {
            "repo_class": "normal",
            "task_local_only": False,
            "no_model_read": [],
        },
    }
    if data_level is not None:
        node["data_level"] = data_level
    if writer is not None:
        node["writer"] = writer
    if remote_repo is not None:
        node["remote_repo"] = remote_repo
    return node


def _build_env(
    ratings,
    lanes,
    accounts,
    *,
    groups=None,
    group_members=None,
    paid_accounts=None,
    account_windows=None,
    agent_placement_bans=None,
    repos=None,
    stages=None,
    key_allow=None,
    local=None,
    taken_at=NOW,
    freshness_s=600,
    readings_map=None,
):
    if groups is None:
        groups = {}
        for r in ratings:
            groups.setdefault(r["group"], [])
            if r["family"] not in groups[r["group"]]:
                groups[r["group"]].append(r["family"])
        for a in accounts:
            grp = a.get("group")
            fam = a.get("family")
            if isinstance(grp, str) and fam in VALID_FAMILIES:
                groups.setdefault(grp, [])
                if fam not in groups[grp]:
                    groups[grp].append(fam)
    if group_members is None:
        group_members = {}
        for a in accounts:
            if a.get("paid") is False and isinstance(a.get("group"), str):
                group_members.setdefault(a["group"], [])
                if a["account"] not in group_members[a["group"]]:
                    group_members[a["group"]].append(a["account"])
    if readings_map is None:
        lane_specs = {}
        for a in accounts:
            lane_name = a.get("lane")
            if isinstance(lane_name, str) and lane_name not in lane_specs:
                lane_specs[lane_name] = {"required_windows": ["5h", "7d"]}
        readings_map = {"lanes": lane_specs, "providers": {}, "valid": True}

    routing = {
        "ratings": ratings,
        "groups": groups,
        "group_members": group_members,
    }
    if paid_accounts is not None:
        routing["paid_accounts"] = paid_accounts
    if account_windows is not None:
        routing["account_windows"] = account_windows
    if agent_placement_bans is not None:
        routing["agent_placement_bans"] = agent_placement_bans

    config = {
        "routing": routing,
        "lanes": {
            "stages": stages if stages is not None else [{"name": "work", "placement_constraint": "any"}],
            "lanes": lanes,
        },
        "repo_policy": _repo_policy(
            repos if repos is not None else {"org-a/repo-open": {"local_only": False}}
        ),
        "limits": {
            "freshness_s": {"value": freshness_s},
            "local_workers": {"value": [2, 3]},
            "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}},
            "external_procs": {"value": 12},
        },
        "readings_map": readings_map,
    }
    snapshot = {
        "taken_at": taken_at,
        "accounts": accounts,
        "key_allow": [] if key_allow is None else key_allow,
        "local": {"state": "enough"} if local is None else local,
    }
    return config, snapshot


class LiveLaneAvailabilityScenarios(unittest.TestCase):
    def test_paused_lane_cannot_win_through_another_account(self):
        self._assert_availability("暂停", 23, "paused")

    def test_bound_lane_with_expired_reset_is_stale(self):
        self._assert_availability("可用", 23, "reading_stale", reset="12-09T17:48Z")

    def test_bound_lane_uses_only_fresh_available_account(self):
        for status, window, reason, options in (
            ("余量低", 23, "low_headroom", {}),
            ("未知", 23, "unknown", {}),
            ("可用", 9, "low_headroom", {}),
            ("可用", 10, "low_quota", {}),
            ("可用", 23, None, {}),
            ("可用", 23, "reading_stale", {"stamp": "2026-12-09T17:30:00Z"}),
            ("可用", 23, "reading_stale", {"stamp": "2026-12-09T17:47:29+99:00"}),
            ("可用", 23, "reading_stale", {"capacity_rc": 1}),
            ("可用", 23, "reading_stale", {"omit_account": True}),
        ):
            with self.subTest(status=status, window=window, options=options):
                self._assert_availability(status, window, reason, **options)

    def test_unbound_lane_keeps_legacy_selection_and_logs_debug_reason(self):
        self._assert_availability("暂停", 23, None, unbound=True)

    def _assert_availability(self, status, window, reason, *, stamp="2026-12-09T17:47:29Z",
                             omit_account=False, capacity_rc=0, unbound=False, reset="12-09T22:47Z"):
        summary = Path("tests/fixtures/readings/capacity_summary_normal.txt").read_text()
        summary = summary.replace("2026-12-09T17:47:29Z", stamp)
        summary = summary.replace("7 days 23%                可用     12-09T22:47Z",
                                  f"7 days {window}%                {status}     {reset}")
        if omit_account:
            summary = summary.replace("codex    acct-c", "unsupported acct-c")
        rating = _make_rating("writer", agent="codex", family="openai", group="group-a")
        primary = dict(_make_lane("primary", agent="codex"), account_ref="acct-c")
        if unbound:
            del primary["account_ref"]
        fallback = dict(_make_lane("fallback", agent="codex", priority=1), account_ref="acct-e")
        config, _ = _build_env([rating], [primary, fallback], [_make_account("acct-c", lane="codex")])
        now = datetime(2026, 12, 9, 17, 48, tzinfo=timezone.utc)
        from tests.test_readings import EXAMPLE_MAP_PATH, _fake_runner
        runner = _fake_runner(capacity_out=summary, capacity_rc=capacity_rc)
        with config_test_dir() as cfg_dir:
            cfg_root = Path(os.path.realpath(cfg_dir))
            cap_script = cfg_root / "capacity.sh"
            cap_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            cap_script.chmod(0o755)
            map_path = cfg_root / "readings-map.json"
            map_path.write_bytes(EXAMPLE_MAP_PATH.read_bytes())
            snapshot = readings.snapshot(now=now, capacity_script=str(cap_script), run_cmd=runner,
                                         readings_map_path=map_path,
                                         parsed_limits=readings.parse_limits(config["limits"]))
        if unbound:
            with self.assertLogs("workro.readings", level="DEBUG") as logs:
                result = route(_make_node(), config, snapshot, now.isoformat())
            self.assertIn("DEBUG:workro.readings:lane primary: no_account_ref", logs.output)
            self.assertEqual(result["lane_id"], "primary")
            return
        result = route(_make_node(), config, snapshot, now.isoformat())
        if reason == "low_quota":
            self.assertEqual((result["lane_id"], result["account"]), ("fallback", "acct-e"))
            self.assertFalse(any(row["reason"].startswith("lane_unavailable:primary") for row in result["excluded"]))
        elif reason:
            expected = "fallback" if snapshot["capacity_fresh"] else None
            self.assertEqual(result["lane_id"], expected)
            self.assertIn(f"lane_unavailable:primary:{reason}", [row["reason"] for row in result["excluded"]])
        else:
            self.assertEqual((result["lane_id"], result["account"]), ("primary", "acct-c"))


class CommittedRoutingScenarios(unittest.TestCase):
    def setUp(self):
        self.docs = {name: json.loads(Path(f"config/{name}.json").read_text())
                     for name in ("routing", "lanes", "limits")}

    def _inputs(self, lane_ids):
        lanes = [dict(lane, status="live", key="direct")
                 for lane in self.docs["lanes"]["lanes"] if lane["id"] in lane_ids]
        accounts = [_make_account("acct-agy", lane="agy", family="google", group="Gemini Models"),
                    _make_account("acct-codex", lane="codex", family="openai", group="openai")]
        config, snapshot = _build_env(self.docs["routing"]["ratings"], lanes, accounts,
                                      stages=self.docs["lanes"]["stages"])
        config["routing"]["agent_placement_bans"] = list(self.docs["routing"]["agent_placement_bans"])
        config["limits"] = self.docs["limits"]
        return config, snapshot

    def _assert_codex_remote_excluded(self, result):
        reasons = [entry["reason"] for entry in result["excluded"] if entry["cand"].startswith("codex-remote/")]
        self.assertIn("remote_a_orca_unconfigured", reasons)

    def test_codex_writer_effort_tracks_risk(self):
        config, snapshot = self._inputs({"codex-remote", "codex-local"})
        for risk, effort in (("small", "medium"), ("normal", "high"), ("high", "xhigh")):
            with self.subTest(risk=risk):
                result = route(_make_node(stage="build", risk=risk), config, snapshot, NOW)
                self.assertEqual(result["lane_id"], "codex-local")
                self._assert_codex_remote_excluded(result)
                self.assertEqual((result["agent"], result["family"], result["effort"]),
                                 ("codex", "openai", effort))
                self.assertTrue(set(ROUTE_ITEM_KEYS) <= result.keys())
        for unknown in ("unexpected", [], {}):
            with self.subTest(unknown=unknown):
                result = route(_make_node(stage="build", risk=unknown), config, snapshot, NOW)
                self.assertEqual(result["reason"], "invalid_risk")

    def test_agy_remote_routes_only_after_probe_and_without_stale_ban(self):
        config, snapshot = self._inputs({"agy-remote"})
        node = _make_node(stage="build")
        lanes = self.docs["lanes"]["lanes"]
        remote = next(lane for lane in lanes if lane["id"] == "agy-remote")
        self.assertEqual(remote["status"], "entry_present_unprobed")
        self.assertEqual(remote["placement"], "remote-a")
        self.assertEqual(route(node, config, snapshot, NOW)["lane_id"], "agy-remote")
        config["lanes"]["lanes"] = [remote]
        self.assertIsNone(route(node, config, snapshot, NOW)["placement"])
        config["lanes"]["lanes"] = [dict(remote, status="live", key="direct")]
        config["routing"]["agent_placement_bans"] += [
            {"agent": "agy", "placement": "remote-a", "source": "fixture"},
        ]
        result = route(node, config, snapshot, NOW)
        self.assertTrue(any(item["reason"] == "agent_placement_banned" for item in result["excluded"]))

    def test_malformed_effort_map_does_not_route_even_when_selected_tier_is_valid(self):
        config, snapshot = self._inputs({"codex-remote", "codex-local"})
        node = _make_node(stage="build", risk="small")
        result = route(node, config, snapshot, NOW)
        self.assertEqual(result["lane_id"], "codex-local")
        self._assert_codex_remote_excluded(result)
        for rating in config["routing"]["ratings"]:
            if rating["agent"] == "codex" and rating["task_type"] == "implement":
                rating["effort"] = {"small": "medium", "normal": "high", "high": "invalid"}
        result = route(node, config, snapshot, NOW)
        self.assertIsNone(result["lane_id"])
        self.assertIn("disabled_model", [entry["reason"] for entry in result["excluded"]])

    def test_writers_prefer_cloud_then_remote_but_restricted_work_stays_local(self):
        config, snapshot = self._inputs({"agy-cloud", "codex-remote", "agy-remote", "agy-local"})
        node = _make_node(stage="build")
        self.assertEqual(route(node, config, snapshot, NOW)["lane_id"], "agy-cloud")
        config["lanes"]["lanes"] = [lane for lane in config["lanes"]["lanes"] if lane["id"] != "agy-cloud"]
        result = route(node, config, snapshot, NOW)
        self.assertEqual(result["lane_id"], "agy-remote")
        self._assert_codex_remote_excluded(result)
        for restricted in (_make_node(stage="verify"), _make_node(stage="build", data_level="phi"),
                           _make_node(stage="build", data_level="local_only")):
            self.assertEqual(route(restricted, config, snapshot, NOW)["lane_id"], "agy-local")

    def test_plane_caps_fail_closed_at_config_load_route_and_dispatch(self):
        limits = self.docs["limits"]
        caps = limits["plane_caps"]["value"]
        config, snapshot = self._inputs({"agy-remote"})
        node = _make_node(stage="build")
        self.assertEqual(route(node, config, snapshot, NOW)["lane_id"], "agy-remote")
        self.assertEqual(set(caps), {"cloud", "remote", "vm", "local"})
        self.assertEqual(caps["local"], limits["local_workers"]["value"][-1])
        with config_test_dir() as cfg_dir:
            root = Path(cfg_dir)
            for name, doc in self.docs.items():
                (root / f"{name}.json").write_text(json.dumps(doc))
            self.assertNotIn("reason", load_config(config_dir=cfg_dir))
            with patch.object(dispatch.policy, "resolve_config_dir", return_value=root):
                self.assertIsNone(dispatch._load_all_inflight_caps()[-1])
            invalid_maps = [(None, "plane_caps.value"), (caps, "plane_caps.value"),
                            ({"value": {key: cap for key, cap in caps.items() if key != "cloud"}}, "missing cloud"),
                            ({"value": dict(caps, extra=1)}, "unexpected keys: extra"),
                            ({"value": dict(caps, local=caps["local"] + 1)}, "plane_caps.value: local")]
            invalid_maps.extend(({"value": dict(caps, remote=bad)}, "plane_caps.value: remote")
                                for bad in (0, -1, True, 1.5, "2"))
            for invalid, detail in invalid_maps:
                with self.subTest(invalid=invalid):
                    bad_limits = dict(limits)
                    if invalid is None:
                        del bad_limits["plane_caps"]
                    else:
                        bad_limits["plane_caps"] = invalid
                    (root / "limits.json").write_text(json.dumps(bad_limits))
                    reason = load_config(config_dir=cfg_dir)["reason"]
                    self.assertTrue(reason.startswith("invalid threshold in limits.json: "), reason)
                    self.assertIn(detail, reason)
                    with patch.object(dispatch.policy, "resolve_config_dir", return_value=root):
                        with self.subTest(entry="dispatch"):
                            self.assertEqual(dispatch._load_all_inflight_caps(),
                                             (None, None, None, reason))
                    with self.subTest(entry="route"):
                        result = route(node, dict(config, limits=bad_limits), snapshot, NOW)
                        self.assertEqual(result.get("reason"), reason)


class CapabilityFitAndOrderingScenarios(unittest.TestCase):
    """Priority 1, Priority 8, and material R4a-R4e capability/headroom ordering."""

    def test_higher_capability_tier_beats_headroom_then_downgrades_on_exhaustion(self):
        """Primary rating (18%) beats usable rating (96%); downgrades to best usable when exhausted."""
        ratings = [
            _make_rating("rate-primary", agent="agent-a", family=FAM_A, group="grp-a", priority=0),
            _make_rating("rate-usable-hi", agent="agent-b", family=FAM_B, group="grp-b", model="model-m2", priority=1),
            _make_rating("rate-usable-lo", agent="agent-c", family=FAM_C, group="grp-c", model="model-m3", priority=1),
        ]
        lanes = [
            _make_lane("lane-a", agent="agent-a", priority=0),
            _make_lane("lane-b", agent="agent-b", priority=0),
            _make_lane("lane-c", agent="agent-c", priority=0),
        ]
        accounts = [
            _make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 18, "7d": 22}),
            _make_account("acct-b1", lane="agent-b", family=FAM_B, group="grp-b", windows={"5h": 96, "7d": 96}),
            _make_account("acct-c1", lane="agent-c", family=FAM_C, group="grp-c", windows={"5h": 60, "7d": 60}),
        ]
        config, snapshot = _build_env(ratings, lanes, accounts)
        node = _make_node(task_type="implement")

        # Knock-out: ranking by headroom ahead of rating priority would pick lane-b (96%).
        first = route(node, config, snapshot, NOW)
        self.assertEqual((first["lane_id"], first["account"]), ("lane-a", "acct-a1"))

        # Primary exhausted -> downgrades to usable tier and picks highest headroom (lane-b, 96% > 60%).
        snapshot["accounts"][0]["state"] = "exhausted"
        snapshot["accounts"][0]["windows"] = {"5h": 0, "7d": 0}
        downgraded = route(node, config, snapshot, NOW)
        self.assertEqual((downgraded["lane_id"], downgraded["account"]), ("lane-b", "acct-b1"))
        self.assertIn(
            {"cand": "lane-a/model-m1/acct-a1", "reason": "capacity_exhausted"},
            downgraded["excluded"],
        )

    def test_multi_window_bottleneck_min_ranking_and_flip(self):
        """Equal-priority candidates rank by min(5h, 7d) bottleneck and flip when min flips."""
        ratings = [
            _make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0),
            _make_rating("rate-b", agent="agent-b", family=FAM_B, group="grp-b", model="model-m2", priority=0),
        ]
        lanes = [
            _make_lane("lane-a", agent="agent-a", priority=0),
            _make_lane("lane-b", agent="agent-b", priority=0),
        ]
        accounts = [
            _make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 95, "7d": 22}),
            _make_account("acct-b1", lane="agent-b", family=FAM_B, group="grp-b", windows={"5h": 58, "7d": 58}),
        ]
        config, snapshot = _build_env(ratings, lanes, accounts)
        node = _make_node()

        # Knock-out: using max or 5h-only instead of min(5h, 7d) would pick acct-a1 (95% > 58%).
        res1 = route(node, config, snapshot, NOW)
        self.assertEqual(res1["account"], "acct-b1")

        # Flip acct-a1 bottleneck above acct-b1 (min(82, 71)=71 > 58).
        snapshot["accounts"][0]["windows"] = {"5h": 82, "7d": 71}
        res2 = route(node, config, snapshot, NOW)
        self.assertEqual(res2["account"], "acct-a1")

    def test_multi_account_lane_selects_best_account_across_equal_lanes(self):
        """Multi-account lane competes via its best available account and yields when that account exhausts."""
        ratings = [
            _make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0),
            _make_rating("rate-b", agent="agent-b", family=FAM_B, group="grp-b", model="model-m2", priority=0),
        ]
        lanes = [
            _make_lane("lane-a", agent="agent-a", priority=0),
            _make_lane("lane-b", agent="agent-b", priority=0),
        ]
        accounts = [
            _make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 64, "7d": 64}),
            _make_account("acct-a2", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 4, "7d": 4}),
            _make_account("acct-a3", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 88, "7d": 88}),
            _make_account("acct-a4", lane="agent-a", family=FAM_A, group="grp-a", state="exhausted", windows={"5h": 0, "7d": 0}),
            _make_account("acct-b1", lane="agent-b", family=FAM_B, group="grp-b", windows={"5h": 72, "7d": 72}),
        ]
        config, snapshot = _build_env(ratings, lanes, accounts)
        node = _make_node()

        # Best account in lane-a (88%) beats lane-b (72%).
        res1 = route(node, config, snapshot, NOW)
        self.assertEqual((res1["lane_id"], res1["account"]), ("lane-a", "acct-a3"))

        # Exhaust acct-a3 -> lane-b (72%) now beats remaining lane-a best (64%).
        snapshot["accounts"][2]["state"] = "exhausted"
        snapshot["accounts"][2]["windows"] = {"5h": 0, "7d": 0}
        res2 = route(node, config, snapshot, NOW)
        self.assertEqual((res2["lane_id"], res2["account"]), ("lane-b", "acct-b1"))

    def test_equal_candidates_ordered_deterministically(self):
        """Identical inputs and reversed input orderings produce the exact same choice."""
        ratings = [
            _make_rating("rate-c", agent="agent-c", family=FAM_C, group="grp-c", model="model-m3", priority=1),
            _make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", model="model-m1", priority=1),
            _make_rating("rate-b", agent="agent-b", family=FAM_B, group="grp-b", model="model-m2", priority=1),
        ]
        lanes = [
            _make_lane("lane-c", agent="agent-c", priority=1),
            _make_lane("lane-a", agent="agent-a", priority=1),
            _make_lane("lane-b", agent="agent-b", priority=1),
        ]
        accounts = [
            _make_account("acct-c1", lane="agent-c", family=FAM_C, group="grp-c", windows={"5h": 50, "7d": 50}),
            _make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 50, "7d": 50}),
            _make_account("acct-b1", lane="agent-b", family=FAM_B, group="grp-b", windows={"5h": 50, "7d": 50}),
        ]
        config, snapshot = _build_env(ratings, lanes, accounts)
        node = _make_node()

        first = route(node, config, snapshot, NOW)
        second = route(node, config, snapshot, NOW)

        rev_config, rev_snapshot = _build_env(
            list(reversed(ratings)),
            list(reversed(lanes)),
            list(reversed(accounts)),
        )
        reversed_pick = route(node, rev_config, rev_snapshot, NOW)

        key_of = lambda res: (res["lane_id"], res["account"], res["decided_by"]["capability_rating"])
        # Knock-out: order-dependent tie-breaking would pick lane-c on forward input and lane-b on reversed.
        self.assertEqual(key_of(first), ("lane-a", "acct-a1", "rate-a"))
        self.assertEqual(key_of(second), key_of(first))
        self.assertEqual(key_of(reversed_pick), key_of(first))


class WriterReviewerFamilyIsolationScenarios(unittest.TestCase):
    """Priority 2, Priority 9, and material R3a-R3c family separation."""

    def test_cross_agent_hosted_same_family_excluded_with_inversion(self):
        """Excluding writer family blocks both direct and cross-agent lanes hosting that family."""
        ratings = [
            _make_rating("rate-direct", task_type="review", agent="agent-direct", family=FAM_A, group="grp-a", model="claude-test", priority=0),
            _make_rating("rate-hosted", task_type="review", agent="agent-host", family=FAM_A, group="grp-host", model="claude-test", priority=1),
            _make_rating("rate-alt", task_type="review", agent="agent-alt", family=FAM_B, group="grp-b", model="composer-test", priority=2),
        ]
        lanes = [
            _make_lane("lane-direct", agent="agent-direct", priority=0),
            _make_lane("lane-host", agent="agent-host", priority=1),
            _make_lane("lane-alt", agent="agent-alt", priority=2),
        ]
        accounts = [
            _make_account("acct-d1", lane="agent-direct", family=FAM_A, group="grp-a", windows={"5h": 95, "7d": 95}),
            _make_account("acct-h1", lane="agent-host", family=FAM_A, group="grp-host", windows={"5h": 95, "7d": 95}),
            _make_account("acct-b1", lane="agent-alt", family=FAM_B, group="grp-b", windows={"5h": 35, "7d": 35}),
        ]
        config, snapshot = _build_env(ratings, lanes, accounts)
        node = _make_node(task_type="review", writer=_verified_writer(FAM_A))

        # Knock-out: filtering only by agent name would let agent-host (FAM_A) slip through.
        chosen = route(node, config, snapshot, NOW)
        self.assertEqual((chosen["lane_id"], chosen["family"]), ("lane-alt", FAM_B))
        excluded_pairs = {(e["cand"], e["reason"]) for e in chosen["excluded"]}
        self.assertIn(("lane-direct/claude-test", "writer_family"), excluded_pairs)
        self.assertIn(("lane-host/claude-test", "writer_family"), excluded_pairs)

        # With alt family removed, only same-family direct + hosted remain -> refusal.
        only_same_cfg, only_same_snap = _build_env(ratings[:2], lanes[:2], accounts[:2])
        refused = route(node, only_same_cfg, only_same_snap, NOW)
        self.assertEqual(refused["reason"], "no_legal_candidate")
        self.assertEqual(
            {(e["cand"], e["reason"]) for e in refused["excluded"]},
            {("lane-direct/claude-test", "writer_family"), ("lane-host/claude-test", "writer_family")},
        )

        # Inversion: writer from FAM_B allows the hosted FAM_A lane to be chosen.
        only_hosted_cfg, only_hosted_snap = _build_env([ratings[1]], [lanes[1]], [accounts[1]])
        inverted = route(
            _make_node(task_type="review", writer=_verified_writer(FAM_B)),
            only_hosted_cfg,
            only_hosted_snap,
            NOW,
        )
        self.assertEqual((inverted["lane_id"], inverted["family"]), ("lane-host", FAM_A))

    def test_multi_family_writer_group_excludes_all_member_families(self):
        # Boundary beyond test_route.test_requested_and_group_family_excluded_when_actual_unknown: a multi-family writer group (>1 family) excludes every member family.
        ratings = [
            _make_rating("rate-a", task_type="review", agent="agent-a", family=FAM_A, group="grp-a", model="claude-test", priority=0),
            _make_rating("rate-d", task_type="review", agent="agent-d", family=FAM_D, group="grp-d", model="gpt-test", priority=1),
            _make_rating("rate-c", task_type="review", agent="agent-c", family=FAM_C, group="grp-c", model="gemini-test", priority=2),
        ]
        lanes = [
            _make_lane("lane-a", agent="agent-a", priority=0),
            _make_lane("lane-d", agent="agent-d", priority=1),
            _make_lane("lane-c", agent="agent-c", priority=2),
        ]
        accounts = [
            _make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 95, "7d": 95}),
            _make_account("acct-d1", lane="agent-d", family=FAM_D, group="grp-d", windows={"5h": 95, "7d": 95}),
            _make_account("acct-c1", lane="agent-c", family=FAM_C, group="grp-c", windows={"5h": 25, "7d": 25}),
        ]
        groups = {
            "grp-a": [FAM_A],
            "grp-c": [FAM_C],
            "grp-d": [FAM_D],
            "grp-multi": [FAM_A, FAM_D],
        }
        config, snapshot = _build_env(ratings, lanes, accounts, groups=groups)
        node = _make_node(task_type="review", writer={"group": "grp-multi"})

        # Knock-out: excluding only the first family in grp-multi would pick lane-d (FAM_D).
        chosen = route(node, config, snapshot, NOW)
        self.assertEqual((chosen["lane_id"], chosen["family"]), ("lane-c", FAM_C))
        excluded_cands = {e["cand"] for e in chosen["excluded"] if e["reason"] == "writer_family"}
        self.assertEqual(excluded_cands, {"lane-a/claude-test", "lane-d/gpt-test"})


class PlacementAndDataLevelScenarios(unittest.TestCase):
    """Priority 3 and material R1b/R1c/R1d/R1h/R2a/R2c/R6e placement isolation."""

    def _remote_and_local_env(self):
        ratings = [
            _make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0),
        ]
        lanes = [
            _make_lane("lane-remote", agent="agent-a", placement="remote-x", priority=0),
            _make_lane("lane-local", agent="agent-a", placement="local", priority=1),
        ]
        accounts = [
            _make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 90, "7d": 90}),
        ]
        return _build_env(ratings, lanes, accounts)

    def test_non_normal_data_level_routes_to_available_local_lane(self):
        # Boundary beyond test_route.test_phi_data_level_blocks_cloud_only_lanes and test_route_bundle.test_f1_phi_local_only: non-normal/unknown data_level filters a higher-priority remote lane and succeeds onto an available live local lane.
        config, snapshot = self._remote_and_local_env()
        self.assertEqual(route(_make_node(data_level="normal"), config, snapshot, NOW)["placement"], "remote-x")
        for level in ("phi", "restricted"):
            with self.subTest(data_level=level):
                res = route(_make_node(data_level=level), config, snapshot, NOW)
                self.assertEqual((res["placement"], res["lane_id"]), ("local", "lane-local"))

    def test_unlisted_and_unnormalized_repo_identifiers_stay_local(self):
        """Unlisted repo, newline-tainted repo, or mismatched remote_repo never egress."""
        config, snapshot = self._remote_and_local_env()
        cases = (
            ("unlisted_repo", _make_node(repo="org-a/repo-unlisted")),
            ("newline_repo", _make_node(repo="org-a/repo-open\n")),
            ("remote_repo_mismatch", _make_node(repo="org-a/repo-open", remote_repo="org-a/other-repo")),
        )
        for label, node in cases:
            with self.subTest(case=label):
                # Knock-out: failing open on unlisted/unnormalized repo would pick remote-x.
                res = route(node, config, snapshot, NOW)
                self.assertEqual((res["placement"], res["lane_id"]), ("local", "lane-local"))
                self.assertIn({"cand": "lane-remote/model-m1", "reason": "local_only"}, res["excluded"])

    def test_corrupt_repo_policy_json_fails_closed_to_local_via_load_config(self):
        """Corrupt repo-policy.json loaded via load_config fails closed to local placement."""
        config, snapshot = self._remote_and_local_env()
        with config_test_dir() as cfg_dir:
            root = Path(cfg_dir)
            for name in ("routing", "lanes", "limits"):
                (root / f"{name}.json").write_text(json.dumps(config[name]), encoding="utf-8")
            (root / "readings-map.json").write_text(
                json.dumps({"lanes": config["readings_map"]["lanes"], "providers": {}}),
                encoding="utf-8",
            )
            (root / "repo-policy.json").write_text("{broken", encoding="utf-8")
            loaded = load_config(config_dir=cfg_dir)

        self.assertIsNone(loaded["repo_policy"])
        # Knock-out: treating corrupt repo-policy.json as egress-allowed would pick remote-x.
        res = route(_make_node(), loaded, snapshot, NOW)
        self.assertEqual((res["placement"], res["lane_id"]), ("local", "lane-local"))
        self.assertIn({"cand": "lane-remote/model-m1", "reason": "local_only"}, res["excluded"])


class WindowValidityAndStalenessScenarios(unittest.TestCase):
    """Priority 4 and material R5b/R5c invalid, negative, unparsable, and stale windows."""

    def test_negative_and_nonfinite_windows_excluded_as_unknown(self):
        # Boundary beyond test_route.test_required_and_optional_windows_per_account_type and test_gates.test_negative_table: negative and non-finite (NaN/Inf) numeric required windows exclude with capacity_unknown.
        ratings = [
            _make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0),
            _make_rating("rate-b", agent="agent-b", family=FAM_B, group="grp-b", model="model-m2", priority=1),
        ]
        lanes = [
            _make_lane("lane-a", agent="agent-a", priority=0),
            _make_lane("lane-b", agent="agent-b", priority=1),
        ]
        bad_windows = (
            ("negative_5h", {"5h": -5, "7d": 80}),
            ("negative_7d", {"5h": 80, "7d": -1}),
            ("nan_5h", {"5h": float("nan"), "7d": 80}),
            ("inf_7d", {"5h": 80, "7d": float("inf")}),
        )
        node = _make_node()
        for label, windows in bad_windows:
            with self.subTest(case=label):
                accounts = [
                    _make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows=windows),
                    _make_account("acct-b1", lane="agent-b", family=FAM_B, group="grp-b", windows={"5h": 30, "7d": 30}),
                ]
                config, snapshot = _build_env(ratings, lanes, accounts)
                res = route(node, config, snapshot, NOW)
                self.assertEqual((res["lane_id"], res["account"]), ("lane-b", "acct-b1"))
                self.assertIn(
                    {"cand": "lane-a/model-m1/acct-a1", "reason": "capacity_unknown"},
                    res["excluded"],
                )

    def test_stale_snapshot_boundary_excludes_with_capacity_unknown(self):
        """Reading at exact freshness_s succeeds; 1 second older is excluded as capacity_unknown."""
        ratings = [_make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0)]
        lanes = [_make_lane("lane-a", agent="agent-a", priority=0)]
        accounts = [_make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 90, "7d": 90})]
        node = _make_node()

        fresh_cfg, fresh_snap = _build_env(
            ratings, lanes, accounts, taken_at="2026-12-09T11:50:00Z", freshness_s=600,
        )
        ok = route(node, fresh_cfg, fresh_snap, NOW)
        self.assertEqual(ok["account"], "acct-a1")

        stale_cfg, stale_snap = _build_env(
            ratings, lanes, accounts, taken_at="2026-12-09T11:49:59Z", freshness_s=600,
        )
        # Knock-out: ignoring staleness would still pick acct-a1; treating stale as 0 would emit capacity_exhausted.
        refused = route(node, stale_cfg, stale_snap, NOW)
        self.assertEqual(refused["reason"], "no_legal_candidate")
        self.assertEqual(
            refused["excluded"],
            [{"cand": "lane-a/model-m1/acct-a1", "reason": "capacity_unknown"}],
        )

    def test_readings_unparsable_or_negative_window_text_excluded_as_capacity_unknown(self):
        """Capacity summary rows with negative, missing, or unparsable percentages map to capacity_unknown in route()."""
        rmap = {
            "lanes": {},
            "providers": {
                "lane-a": {
                    "lane": "lane-a",
                    "family": FAM_A,
                    "group": "grp-a",
                    "paid": False,
                    "required_windows": ("5h", "7d"),
                },
            },
            "valid": True,
        }
        summary = (
            "实时余量（阈值 10%，生成于 2026-12-09T11:59:30Z）\n"
            "通道    账户      关键窗口剩余                状态   重置/恢复  来源\n"
            "lane-a  acct-neg  5 hours -5% · 7 days 80%   可用   -         实测\n"
            "lane-a  acct-bad  5 hours bad% · 7 days 80%  可用   -         实测\n"
            "lane-a  acct-mis  5 hours 80%                可用   -         实测\n"
        )
        parsed = readings.parse_capacity_summary(summary, now=NOW_DT, freshness_s=600, readings_map=rmap)
        ratings = [_make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0)]
        lanes = [_make_lane("lane-a", agent="agent-a", account_lane="lane-a", priority=0)]
        config, snapshot = _build_env(
            ratings, lanes, parsed, taken_at="2026-12-09T11:59:30Z", readings_map=rmap,
        )
        refused = route(_make_node(), config, snapshot, NOW)
        self.assertEqual(refused["reason"], "no_legal_candidate")
        self.assertEqual(
            {(e["cand"], e["reason"]) for e in refused["excluded"]},
            {
                ("lane-a/model-m1/acct-neg", "capacity_unknown"),
                ("lane-a/model-m1/acct-bad", "capacity_unknown"),
                ("lane-a/model-m1/acct-mis", "capacity_unknown"),
            },
        )

    def test_reset_at_passed_after_taken_at_marks_reading_stale(self):
        """Material R5c: taken_at <= reset_at < now must exclude stale pre-reset reading as capacity_unknown."""
        ratings = [_make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0)]
        lanes = [_make_lane("lane-a", agent="agent-a", priority=0)]
        accounts = [
            _make_account(
                "acct-a1",
                lane="agent-a",
                family=FAM_A,
                group="grp-a",
                windows={"5h": 85, "7d": 85},
                reset_at="2026-12-09T11:58:00Z",
            ),
        ]
        # Sampled at 11:55:00Z (300s old <= 600s freshness), but reset_at 11:58:00Z already passed before now 12:00:00Z.
        config, snapshot = _build_env(
            ratings, lanes, accounts, taken_at="2026-12-09T11:55:00Z", freshness_s=600,
        )
        refused = route(_make_node(), config, snapshot, NOW)
        self.assertEqual(refused["reason"], "no_legal_candidate")
        self.assertEqual(
            refused["excluded"],
            [{"cand": "lane-a/model-m1/acct-a1", "reason": "capacity_unknown"}],
        )

    def test_reset_at_boundaries_old_exhausted_old_balance_and_unparsable(self):
        """Passed/exact/unparsable reset_at treats reading as unknown (no old exhausted, no old balance); future reset_at stays valid."""
        ratings = [_make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0)]
        lanes = [
            _make_lane("lane-sub", agent="agent-a", account_lane="lane-sub", priority=0, key="key-a"),
            _make_lane("lane-paid", agent="agent-a", account_lane="lane-paid", priority=1),
        ]
        accounts = [
            _make_account(
                "acct-sub1",
                lane="lane-sub",
                family=FAM_A,
                group="grp-a",
                paid=False,
                state="exhausted",
                windows={"5h": 0, "7d": 0},
                reset_at="2026-12-09T11:58:00Z",
            ),
            _make_account(
                "acct-paid1",
                lane="lane-paid",
                family=FAM_A,
                group="grp-a",
                paid=True,
                state="enough",
                windows={"balance": 25},
                reset_at="2026-12-09T12:02:00Z",
            ),
        ]
        config, snapshot = _build_env(
            ratings,
            lanes,
            accounts,
            paid_accounts={"grp-a": ["acct-paid1"]},
            account_windows={
                "subscription": {"required": ["5h", "7d"], "optional": []},
                "paid": {"required": ["balance"], "optional": []},
            },
            key_allow=[{"key": "key-a", "account": "acct-sub1", "model": "model-m1", "allowed": True}],
            taken_at="2026-12-09T11:55:00Z",
            freshness_s=600,
        )
        node = _make_node()

        # Before reset_at (11:57:59Z): old exhausted holds -> paid lane chosen, key_allows_only_exhausted emitted.
        before = route(node, config, snapshot, "2026-12-09T11:57:59Z")
        self.assertEqual((before["lane_id"], before["account"]), ("lane-paid", "acct-paid1"))
        self.assertIn({"cand": "lane-sub/model-m1/acct-sub1", "reason": "capacity_exhausted"}, before["excluded"])
        self.assertIn({"cand": "lane-sub/model-m1", "reason": "key_allows_only_exhausted"}, before["excluded"])

        # At exact reset_at (11:58:00Z) and after (12:00:00Z): sub is unknown (not exhausted), blocking paid and key_allows_only_exhausted.
        for now_str in ("2026-12-09T11:58:00Z", NOW):
            with self.subTest(now=now_str):
                after_sub = route(node, config, snapshot, now_str)
                self.assertEqual(after_sub["reason"], "no_legal_candidate")
                self.assertIn({"cand": "lane-sub/model-m1/acct-sub1", "reason": "capacity_unknown"}, after_sub["excluded"])
                self.assertNotIn({"cand": "lane-sub/model-m1/acct-sub1", "reason": "capacity_exhausted"}, after_sub["excluded"])
                self.assertNotIn({"cand": "lane-sub/model-m1", "reason": "key_allows_only_exhausted"}, after_sub["excluded"])
                self.assertIn({"cand": "lane-paid/model-m1/acct-paid1", "reason": "subscription_not_exhausted"}, after_sub["excluded"])

        # Paid lane with passed reset_at is not chosen by its old balance even when sub is still exhausted.
        snapshot["accounts"][0]["reset_at"] = "2026-12-09T13:00:00Z"
        after_paid = route(node, config, snapshot, "2026-12-09T12:02:00Z")
        self.assertEqual(after_paid["reason"], "no_legal_candidate")
        self.assertIn({"cand": "lane-paid/model-m1/acct-paid1", "reason": "capacity_unknown"}, after_paid["excluded"])

        # Future reset_at keeps enough reading eligible; unparsable reset_at fails closed as capacity_unknown.
        ok_cfg, ok_snap = _build_env(
            ratings,
            [_make_lane("lane-a", agent="agent-a", priority=0)],
            [_make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 85, "7d": 85}, reset_at="2026-12-09T12:00:01Z")],
            taken_at="2026-12-09T11:55:00Z",
            freshness_s=600,
        )
        self.assertEqual(route(node, ok_cfg, ok_snap, NOW)["account"], "acct-a1")
        for bad_reset in ("not-a-timestamp", "2026-12-09T12:30:00"):
            with self.subTest(bad_reset=bad_reset):
                ok_snap["accounts"][0]["reset_at"] = bad_reset
                bad_res = route(node, ok_cfg, ok_snap, NOW)
                self.assertEqual(bad_res["reason"], "no_legal_candidate")
                self.assertEqual(bad_res["excluded"], [{"cand": "lane-a/model-m1/acct-a1", "reason": "capacity_unknown"}])


class PaidLaneBalanceScenarios(unittest.TestCase):
    """Priority 5 and material R5d-R5f paid lane allow + balance validity."""

    def _paid_balance_env(self, paid_balance):
        ratings = [_make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0)]
        lanes = [
            _make_lane("lane-sub", agent="agent-a", account_lane="lane-sub", priority=0),
            _make_lane("lane-paid", agent="agent-a", account_lane="lane-paid", priority=1),
        ]
        accounts = [
            _make_account("acct-sub1", lane="lane-sub", family=FAM_A, group="grp-a", paid=False, state="exhausted", windows={"5h": 0, "7d": 0}),
            _make_account("acct-paid1", lane="lane-paid", family=FAM_A, group="grp-a", paid=True, state="enough", windows={"balance": paid_balance}),
        ]
        account_windows = {
            "subscription": {"required": ["5h", "7d"], "optional": []},
            "paid": {"required": ["balance"], "optional": []},
        }
        return _build_env(
            ratings,
            lanes,
            accounts,
            paid_accounts={"grp-a": ["acct-paid1"]},
            account_windows=account_windows,
        )

    def test_paid_lane_invalid_required_balance_excluded_as_unknown(self):
        # Boundary beyond test_route.test_key_allows_only_exhausted_boundaries: account_windows.paid.required=['balance'] excludes zero/negative/NaN/inf/bool/None/string balance as capacity_unknown.
        node = _make_node()
        bad_balances = (
            ("zero", 0),
            ("zero_float", 0.0),
            ("negative", -10),
            ("negative_float", -0.5),
            ("nan", float("nan")),
            ("pos_inf", float("inf")),
            ("neg_inf", float("-inf")),
            ("bool_true", True),
            ("bool_false", False),
            ("missing", None),
            ("unparsable", "bad"),
            ("numeric_string", "25.5"),
        )
        for label, bad_bal in bad_balances:
            with self.subTest(balance=label):
                cfg, snap = self._paid_balance_env(bad_bal)
                res = route(node, cfg, snap, NOW)
                self.assertEqual(res["reason"], "no_legal_candidate")
                self.assertIn(
                    {"cand": "lane-paid/model-m1/acct-paid1", "reason": "capacity_unknown"},
                    res["excluded"],
                )

    def test_paid_lane_positive_int_balance_routes_when_subs_exhausted(self):
        """Control case: subscriptions exhausted, paid registered, valid int balance chooses the paid lane."""
        cfg, snap = self._paid_balance_env(25)
        chosen = route(_make_node(), cfg, snap, NOW)
        self.assertEqual((chosen["lane_id"], chosen["account"]), ("lane-paid", "acct-paid1"))

    def test_paid_lane_positive_float_balance_routes_when_subs_exhausted(self):
        """Same legal paid setup with float dollar balance (as returned by readings._parse_balance_value) should route."""
        cfg, snap = self._paid_balance_env(25.5)
        chosen = route(_make_node(), cfg, snap, NOW)
        self.assertEqual((chosen["lane_id"], chosen["account"]), ("lane-paid", "acct-paid1"))

    def test_paid_lane_float_balance_preserves_paid_gate_and_rejects_bad_sibling_balances(self):
        """Float balance keeps paid selection rules intact and fails closed on invalid sibling balances."""
        node = _make_node()

        # Subscription not exhausted -> positive float balance still refused with subscription_not_exhausted.
        cfg, snap = self._paid_balance_env(25.5)
        snap["accounts"][0]["state"] = "unknown"
        res_sub = route(node, cfg, snap, NOW)
        self.assertEqual(res_sub["reason"], "no_legal_candidate")
        self.assertIn(
            {"cand": "lane-paid/model-m1/acct-paid1", "reason": "subscription_not_exhausted"},
            res_sub["excluded"],
        )

        # Unregistered paid account -> positive float balance still refused with subscription_not_exhausted.
        cfg_unreg, snap_unreg = self._paid_balance_env(25.5)
        cfg_unreg["routing"]["paid_accounts"] = {"grp-a": ["acct-other"]}
        res_unreg = route(node, cfg_unreg, snap_unreg, NOW)
        self.assertEqual(res_unreg["reason"], "no_legal_candidate")
        self.assertIn(
            {"cand": "lane-paid/model-m1/acct-paid1", "reason": "subscription_not_exhausted"},
            res_unreg["excluded"],
        )

        # Exhausted sibling paid account with 0.0 float balance stays valid and does not block acct-paid1.
        cfg_zero, snap_zero = self._paid_balance_env(25.5)
        cfg_zero["routing"]["paid_accounts"]["grp-a"].append("acct-paid2")
        snap_zero["accounts"].append(
            _make_account("acct-paid2", lane="lane-paid", family=FAM_A, group="grp-a", paid=True, state="exhausted", windows={"balance": 0.0})
        )
        ok_zero = route(node, cfg_zero, snap_zero, NOW)
        self.assertEqual((ok_zero["lane_id"], ok_zero["account"]), ("lane-paid", "acct-paid1"))

        # Invalid sibling balance fails parse_accounts and refuses paid selection with subscription_not_exhausted.
        for label, bad_bal in (
            ("nan", float("nan")),
            ("pos_inf", float("inf")),
            ("neg_inf", float("-inf")),
            ("negative_int", -1),
            ("negative_float", -0.5),
            ("bool_true", True),
            ("bool_false", False),
            ("numeric_string", "25.5"),
        ):
            with self.subTest(sibling_balance=label):
                cfg_bad, snap_bad = self._paid_balance_env(25.5)
                cfg_bad["routing"]["paid_accounts"]["grp-a"].append("acct-paid2")
                snap_bad["accounts"].append(
                    _make_account("acct-paid2", lane="lane-paid", family=FAM_A, group="grp-a", paid=True, state="exhausted", windows={"balance": bad_bal})
                )
                refused = route(node, cfg_bad, snap_bad, NOW)
                self.assertEqual(refused["reason"], "no_legal_candidate")
                self.assertIn(
                    {"cand": "lane-paid/model-m1/acct-paid1", "reason": "subscription_not_exhausted"},
                    refused["excluded"],
                )

        # Balance comparison across int and float chooses the higher remaining balance.
        for bal1, bal2, winner in ((25.5, 25, "acct-paid1"), (24.5, 25, "acct-paid2")):
            with self.subTest(bal1=bal1, bal2=bal2):
                cfg_cmp, snap_cmp = self._paid_balance_env(bal1)
                cfg_cmp["routing"]["paid_accounts"]["grp-a"].append("acct-paid2")
                snap_cmp["accounts"].append(
                    _make_account("acct-paid2", lane="lane-paid", family=FAM_A, group="grp-a", paid=True, state="enough", windows={"balance": bal2})
                )
                chosen = route(node, cfg_cmp, snap_cmp, NOW)
                self.assertEqual((chosen["lane_id"], chosen["account"]), ("lane-paid", winner))

    def test_paid_lane_fractional_balance_and_same_integer_part_comparison(self):
        """Balances in (0, 1) route to the paid lane, and same-integer-part floats rank by fractional part."""
        node = _make_node()
        # Knock-out: truncating balance with int() before > 0 check would reject sub-unit balances.
        for sub_unit in (0.01, 0.5):
            with self.subTest(balance=sub_unit):
                cfg, snap = self._paid_balance_env(sub_unit)
                chosen = route(node, cfg, snap, NOW)
                self.assertEqual((chosen["lane_id"], chosen["account"]), ("lane-paid", "acct-paid1"))

        # Knock-out: truncating balance with int() before comparison ties same-integer balances and falls back to acct-paid1.
        for bal1, bal2, winner in (
            (25.25, 25.75, "acct-paid2"),
            (25.75, 25.25, "acct-paid1"),
            (25, 25.5, "acct-paid2"),
            (0.25, 0.75, "acct-paid2"),
        ):
            with self.subTest(bal1=bal1, bal2=bal2):
                cfg_cmp, snap_cmp = self._paid_balance_env(bal1)
                cfg_cmp["routing"]["paid_accounts"]["grp-a"].append("acct-paid2")
                snap_cmp["accounts"].append(
                    _make_account("acct-paid2", lane="lane-paid", family=FAM_A, group="grp-a", paid=True, state="enough", windows={"balance": bal2})
                )
                chosen = route(node, cfg_cmp, snap_cmp, NOW)
                self.assertEqual((chosen["lane_id"], chosen["account"]), ("lane-paid", winner))

    def test_readings_negative_balance_paid_lane_rejected_by_route(self):
        """Material R5f: negative balance parsed by readings.py becomes exhausted and is rejected by route()."""
        rmap = {
            "lanes": {},
            "providers": {
                "lane-sub": {
                    "lane": "lane-sub",
                    "family": FAM_A,
                    "group": "grp-a",
                    "paid": False,
                    "required_windows": ("5h", "7d"),
                },
                "lane-paid": {
                    "lane": "lane-paid",
                    "family": FAM_A,
                    "group": "grp-a",
                    "paid": True,
                },
            },
            "valid": True,
        }
        summary = (
            "实时余量（阈值 10%，生成于 2026-12-09T11:59:30Z）\n"
            "通道       账户        关键窗口剩余                状态  重置/恢复  来源\n"
            "lane-sub   acct-sub1   5 hours 0% · 7 days 0%     暂停  -         实测\n"
            "lane-paid  acct-paid1  余额≈-$10.00（网关估）      可用  -         实测\n"
        )
        parsed = readings.parse_capacity_summary(summary, now=NOW_DT, freshness_s=600, readings_map=rmap)
        ratings = [_make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0)]
        lanes = [
            _make_lane("lane-sub", agent="agent-a", account_lane="lane-sub", priority=0),
            _make_lane("lane-paid", agent="agent-a", account_lane="lane-paid", priority=1),
        ]
        config, snapshot = _build_env(
            ratings,
            lanes,
            parsed,
            paid_accounts={"grp-a": ["acct-paid1"]},
            account_windows={
                "subscription": {"required": ["5h", "7d"], "optional": []},
                "paid": {"required": ["balance"], "optional": []},
            },
            taken_at="2026-12-09T11:59:30Z",
            readings_map=rmap,
        )
        # Knock-out: ignoring negative sign on balance would mark acct-paid1 enough.
        refused = route(_make_node(), config, snapshot, NOW)
        self.assertEqual(refused["reason"], "no_legal_candidate")
        self.assertIn(
            {"cand": "lane-paid/model-m1/acct-paid1", "reason": "capacity_exhausted"},
            refused["excluded"],
        )


class PauseCooldownAndFailoverScenarios(unittest.TestCase):
    """Priority 6 and material R6a-R6d paused lane failover and time-gated cooldown/pause."""

    def test_paused_cloud_lane_switches_to_other_cloud_or_placement_allowed_fallback(self):
        """Paused cloud lane switches to live cloud; when all cloud paused, falls back per placement bans."""
        ratings = [
            _make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0),
            _make_rating("rate-b", agent="agent-b", family=FAM_B, group="grp-b", model="model-m2", priority=0),
        ]
        lanes = [
            _make_lane("lane-a-cloud", agent="agent-a", placement="cloud-x", priority=0, paused=True),
            _make_lane("lane-b-cloud", agent="agent-b", placement="cloud-y", priority=0, paused=False),
            _make_lane("lane-a-remote", agent="agent-a", placement="remote-x", priority=1),
            _make_lane("lane-b-remote", agent="agent-b", placement="remote-x", priority=1),
            _make_lane("lane-b-local", agent="agent-b", placement="local", priority=2),
        ]
        accounts = [
            _make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 90, "7d": 90}),
            _make_account("acct-b1", lane="agent-b", family=FAM_B, group="grp-b", windows={"5h": 80, "7d": 80}),
        ]
        bans = [{"agent": "agent-b", "placement": "remote-x", "source": "measured"}]
        config, snapshot = _build_env(ratings, lanes, accounts, agent_placement_bans=bans)
        node = _make_node()

        # 1. lane-a-cloud paused -> switches to live lane-b-cloud.
        res1 = route(node, config, snapshot, NOW)
        self.assertEqual((res1["lane_id"], res1["placement"]), ("lane-b-cloud", "cloud-y"))
        self.assertIn({"cand": "lane-a-cloud/model-m1", "reason": "lane_paused"}, res1["excluded"])

        # 2. Both cloud lanes paused -> agent-a falls back to remote-x.
        config["lanes"]["lanes"][1]["paused"] = True
        res2 = route(node, config, snapshot, NOW)
        self.assertEqual((res2["lane_id"], res2["placement"]), ("lane-a-remote", "remote-x"))

        # 3. With only agent-b available and its cloud paused, agent-b (banned from remote-x) lands directly on local.
        cfg_b, snap_b = _build_env(
            [ratings[1]],
            [copy.deepcopy(l) for l in lanes if l["agent"] == "agent-b"],
            [accounts[1]],
            agent_placement_bans=bans,
        )
        cfg_b["lanes"]["lanes"][0]["paused"] = True
        res3 = route(node, cfg_b, snap_b, NOW)
        self.assertEqual((res3["lane_id"], res3["placement"]), ("lane-b-local", "local"))
        self.assertIn({"cand": "lane-b-remote/model-m2", "reason": "agent_placement_banned"}, res3["excluded"])

    def test_account_cooldown_exact_expiry_recovery_and_unparsable_fail_closed(self):
        # Boundary beyond test_route.test_key_and_cooldown_per_account: exact-expiry recovery (now == cooldown_until, strict >) and unparsable cooldown_until failing closed.
        ratings = [_make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0)]
        lanes = [_make_lane("lane-a", agent="agent-a", priority=0)]
        accounts = [
            _make_account(
                "acct-a1",
                lane="agent-a",
                family=FAM_A,
                group="grp-a",
                windows={"5h": 95, "7d": 95},
                cooldown_until="2026-12-09T12:05:00Z",
            ),
            _make_account("acct-a2", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 40, "7d": 40}),
        ]
        config, snapshot = _build_env(ratings, lanes, accounts, taken_at="2026-12-09T12:04:00Z", freshness_s=600)
        node = _make_node()

        # Exact expiry (now == cooldown_until) recovers and wins by headroom (95 > 40).
        recovered = route(node, config, snapshot, "2026-12-09T12:05:00Z")
        self.assertEqual(recovered["account"], "acct-a1")

        # Unparsable cooldown_until fails closed as cooldown.
        snapshot["accounts"][0]["cooldown_until"] = "not-a-timestamp"
        corrupt = route(node, config, snapshot, "2026-12-09T12:06:00Z")
        self.assertEqual(corrupt["account"], "acct-a2")
        self.assertIn({"cand": "lane-a/model-m1/acct-a1", "reason": "cooldown"}, corrupt["excluded"])

    def test_lane_paused_until_excludes_until_pause_time_passes(self):
        """Priority 6: a lane with paused_until should be excluded until now passes paused_until."""
        ratings = [
            _make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0),
            _make_rating("rate-b", agent="agent-b", family=FAM_B, group="grp-b", model="model-m2", priority=1),
        ]
        lanes = [
            _make_lane("lane-a", agent="agent-a", priority=0, paused_until="2026-12-09T12:05:00Z"),
            _make_lane("lane-b", agent="agent-b", priority=1),
        ]
        accounts = [
            _make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 90, "7d": 90}),
            _make_account("acct-b1", lane="agent-b", family=FAM_B, group="grp-b", windows={"5h": 50, "7d": 50}),
        ]
        config, snapshot = _build_env(ratings, lanes, accounts, taken_at="2026-12-09T12:04:00Z", freshness_s=600)
        node = _make_node()

        before = route(node, config, snapshot, "2026-12-09T12:04:30Z")
        self.assertEqual(before["lane_id"], "lane-b")
        self.assertIn({"cand": "lane-a/model-m1", "reason": "lane_paused"}, before["excluded"])

        after = route(node, config, snapshot, "2026-12-09T12:05:01Z")
        self.assertEqual(after["lane_id"], "lane-a")

    def test_lane_paused_until_exact_expiry_unparsable_bool_and_remote_egress(self):
        """paused_until recovers at exact boundary, fails closed when unparsable, never overrides paused=True, and preserves remote egress."""
        ratings = [
            _make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0),
            _make_rating("rate-b", agent="agent-b", family=FAM_B, group="grp-b", model="model-m2", priority=1),
        ]
        lanes = [
            _make_lane("lane-a", agent="agent-a", placement="remote-x", priority=0, paused_until="2026-12-09T12:05:00Z"),
            _make_lane("lane-b", agent="agent-b", placement="remote-y", priority=1),
        ]
        accounts = [
            _make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 90, "7d": 90}),
            _make_account("acct-b1", lane="agent-b", family=FAM_B, group="grp-b", windows={"5h": 50, "7d": 50}),
        ]
        config, snapshot = _build_env(ratings, lanes, accounts, taken_at="2026-12-09T12:04:00Z", freshness_s=600)
        node = _make_node()

        # Remote lane with paused_until still permits sibling remote egress (not local_only or invalid_lanes_config).
        before = route(node, config, snapshot, "2026-12-09T12:04:30Z")
        self.assertEqual((before["lane_id"], before["placement"]), ("lane-b", "remote-y"))
        self.assertIn({"cand": "lane-a/model-m1", "reason": "lane_paused"}, before["excluded"])

        # Exact expiry (now == paused_until) recovers remote lane-a.
        exact = route(node, config, snapshot, "2026-12-09T12:05:00Z")
        self.assertEqual((exact["lane_id"], exact["placement"]), ("lane-a", "remote-x"))

        # Explicit paused=True still pauses even after paused_until has passed.
        config["lanes"]["lanes"][0]["paused"] = True
        still_paused = route(node, config, snapshot, "2026-12-09T12:06:00Z")
        self.assertEqual(still_paused["lane_id"], "lane-b")
        self.assertIn({"cand": "lane-a/model-m1", "reason": "lane_paused"}, still_paused["excluded"])

        # Unparsable paused_until fails closed as lane_paused; null paused_until is unpaused.
        config["lanes"]["lanes"][0]["paused"] = False
        for bad_ts in ("not-a-timestamp", "2026-12-09T12:00:00"):
            with self.subTest(bad_paused_until=bad_ts):
                config["lanes"]["lanes"][0]["paused_until"] = bad_ts
                corrupt = route(node, config, snapshot, "2026-12-09T12:06:00Z")
                self.assertEqual(corrupt["lane_id"], "lane-b")
                self.assertIn({"cand": "lane-a/model-m1", "reason": "lane_paused"}, corrupt["excluded"])
        config["lanes"]["lanes"][0]["paused_until"] = None
        self.assertEqual(route(node, config, snapshot, "2026-12-09T12:06:00Z")["lane_id"], "lane-a")

        # Non-string/non-null paused_until fails lane schema validation with invalid_lanes_config.
        config["lanes"]["lanes"][0]["paused_until"] = 123
        bad_schema = route(node, config, snapshot, "2026-12-09T12:06:00Z")
        self.assertEqual(bad_schema["reason"], "invalid_lanes_config")
        self.assertIn({"cand": "lane-a", "reason": "invalid_lanes_config"}, bad_schema["excluded"])


class FullRefusalExclusionListScenarios(unittest.TestCase):
    """Priority 7: refusal carries the complete excluded list with one named reason each."""

    def test_all_candidates_excluded_refusal_lists_every_candidate_with_reason(self):
        """When every candidate is ineligible, refusal reports all 7 candidates with exact reasons."""
        ratings = [
            _make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", model="model-m1", priority=0),
        ]
        lanes = [
            _make_lane("lane-paused", agent="agent-a", placement="local", priority=0, paused=True),
            _make_lane("lane-forbid", agent="agent-a", placement="local", priority=1, status="forbidden"),
            _make_lane("lane-remote", agent="agent-a", placement="remote-x", priority=2),
            _make_lane("lane-local", agent="agent-a", placement="local", priority=3, key="key-a"),
        ]
        accounts = [
            _make_account("acct-exh", lane="agent-a", family=FAM_A, group="grp-a", state="exhausted", windows={"5h": 0, "7d": 0}),
            _make_account("acct-unk", lane="agent-a", family=FAM_A, group="grp-a", state="unknown", windows={"5h": None, "7d": 80}),
            _make_account("acct-cd", lane="agent-a", family=FAM_A, group="grp-a", state="enough", windows={"5h": 80, "7d": 80}, cooldown_until="2026-12-09T13:00:00Z"),
            _make_account("acct-nokey", lane="agent-a", family=FAM_A, group="grp-a", state="enough", windows={"5h": 80, "7d": 80}),
        ]
        key_allow = [
            {"key": "key-a", "account": "acct-exh", "model": "model-m1", "allowed": False},
            {"key": "key-a", "account": "acct-unk", "model": "model-m1", "allowed": True},
            {"key": "key-a", "account": "acct-cd", "model": "model-m1", "allowed": True},
            {"key": "key-a", "account": "acct-nokey", "model": "model-m1", "allowed": False},
        ]
        config, snapshot = _build_env(
            ratings,
            lanes,
            accounts,
            repos={"org-a/repo-local": {"local_only": True}},
            key_allow=key_allow,
        )
        node = _make_node(repo="org-a/repo-local")

        refused = route(node, config, snapshot, NOW)
        self.assertEqual(refused["reason"], "no_legal_candidate")
        expected = [
            {"cand": "lane-paused/model-m1", "reason": "lane_paused"},
            {"cand": "lane-forbid/model-m1", "reason": "lane_forbidden"},
            {"cand": "lane-remote/model-m1", "reason": "local_only"},
            {"cand": "lane-local/model-m1/acct-exh", "reason": "capacity_exhausted"},
            {"cand": "lane-local/model-m1/acct-unk", "reason": "capacity_unknown"},
            {"cand": "lane-local/model-m1/acct-cd", "reason": "cooldown"},
            {"cand": "lane-local/model-m1/acct-nokey", "reason": "key_not_allowed"},
        ]
        # Knock-out: truncating or omitting any excluded candidate breaks exact list equality.
        self.assertEqual(refused["excluded"], expected)


class InFlightCapAndTerminalReceiptScenarios(unittest.TestCase):
    """Priority 10: local lane at in-flight cap is excluded and returns after terminal worker receipt."""

    def test_local_inflight_cap_excludes_local_lane_and_recovers_after_terminal_receipt(self):
        """Local lane hits active_workers cap -> local_capacity exclusion; terminal state restores eligibility."""
        rmap_doc = {
            "lanes": {},
            "providers": {
                "lane-a": {
                    "lane": "lane-a",
                    "family": FAM_A,
                    "group": "grp-a",
                    "paid": False,
                    "required_windows": ["5h", "7d"],
                },
            },
        }
        limits_doc = {
            "freshness_s": {"value": 600},
            "local_workers": {"value": [1, 2]},
            "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 2}},
            "external_procs": {"value": 12},
        }
        cap_out = (
            "实时余量（阈值 10%，生成于 2026-12-09T11:59:30Z）\n"
            "通道    账户      关键窗口剩余                状态   重置/恢复  来源\n"
            "lane-a  acct-a1   5 hours 85% · 7 days 80%   可用   -         实测\n"
        )
        at_cap_workers = json.dumps({
            "ok": True,
            "result": {
                "workers": [
                    {
                        "dispatchId": "ctx_w1",
                        "state": "running",
                        "liveness": "live",
                        "agent": "agent-a/model-m1",
                        "terminalState": "active",
                        "host": "local",
                    },
                    {
                        "dispatchId": "ctx_w2",
                        "state": "running",
                        "liveness": "live",
                        "agent": "agent-a/model-m1",
                        "terminalState": "active",
                        "host": "local",
                    },
                ],
            },
        })
        after_terminal_workers = json.dumps({
            "ok": True,
            "result": {
                "workers": [
                    {
                        "dispatchId": "ctx_w1",
                        "state": "succeeded",
                        "liveness": "exited",
                        "agent": "agent-a/model-m1",
                        "terminalState": "terminal",
                        "host": "local",
                    },
                    {
                        "dispatchId": "ctx_w2",
                        "state": "running",
                        "liveness": "live",
                        "agent": "agent-a/model-m1",
                        "terminalState": "active",
                        "host": "local",
                    },
                ],
            },
        })

        def make_runner(workers_json):
            def runner(argv, timeout=None, env=None):
                cmd = " ".join(argv)
                if "capacity.sh" in cmd:
                    return 0, cap_out
                if "worker-list" in argv:
                    return 0, workers_json
                if argv and argv[0] == "ps":
                    if "stat=,comm=" in cmd:
                        return 0, "  101 S sleep\n"
                    return 0, "  101 sleep 60\n"
                raise AssertionError(f"unexpected command: {argv!r}")
            return runner

        ratings = [_make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0)]
        lanes = [_make_lane("lane-local", agent="agent-a", account_lane="lane-a", placement="local", priority=0)]
        rmap_loaded = {
            "lanes": {},
            "providers": {
                "lane-a": {
                    "lane": "lane-a",
                    "family": FAM_A,
                    "group": "grp-a",
                    "paid": False,
                    "required_windows": ("5h", "7d"),
                },
            },
            "valid": True,
        }
        config, _ = _build_env(ratings, lanes, [], readings_map=rmap_loaded)
        config["limits"] = limits_doc
        node = _make_node()

        with config_test_dir() as tmp:
            root = Path(os.path.realpath(tmp))
            cap_script = root / "capacity.sh"
            cap_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            cap_script.chmod(0o755)
            limits_path = root / "limits.json"
            map_path = root / "readings-map.json"
            limits_path.write_text(json.dumps(limits_doc), encoding="utf-8")
            map_path.write_text(json.dumps(rmap_doc), encoding="utf-8")

            snap_full = readings.snapshot(
                now=NOW_DT,
                limits_path=limits_path,
                capacity_script=str(cap_script),
                readings_map_path=map_path,
                run_cmd=make_runner(at_cap_workers),
            )
            self.assertEqual(snap_full["local"]["active_workers"], 2)
            self.assertEqual(snap_full["local"]["state"], "exhausted")
            # Knock-out: ignoring local active_workers cap would route lane-local even when 2/2 slots are full.
            refused = route(node, config, snap_full, NOW)
            self.assertEqual(refused["reason"], "no_legal_candidate")
            self.assertEqual(
                refused["excluded"],
                [{"cand": "lane-local/model-m1/acct-a1", "reason": "local_capacity"}],
            )

            snap_after = readings.snapshot(
                now=NOW_DT,
                limits_path=limits_path,
                capacity_script=str(cap_script),
                readings_map_path=map_path,
                run_cmd=make_runner(after_terminal_workers),
            )
            self.assertEqual(snap_after["local"]["active_workers"], 1)
            self.assertEqual(snap_after["local"]["state"], "enough")
            # Knock-out: counting terminal worker ctx_w1 as still active would keep lane-local blocked.
            recovered = route(node, config, snap_after, NOW)
            self.assertEqual((recovered["lane_id"], recovered["account"]), ("lane-local", "acct-a1"))


if __name__ == "__main__":
    unittest.main()
