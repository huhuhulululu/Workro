"""Tests for uncapped pure vendor cloud concurrency across route, slots, dispatch, plan_check, doctor, and host_reservations."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from workro import dispatch, doctor, host_reservations, ledger as _ledger, plan_check, route, slots
from workro.route import (
    PLANES,
    PURE_VENDOR_CLOUD_PLACEMENTS,
    REQUIRED_PLANES,
    _is_uncapped_pure_vendor_cloud,
    _parse_host_mapped_placements,
    _parse_plane_caps,
)

from tests import config_test_dir
from tests._helpers_route import (
    build_env,
    make_account,
    make_lane,
    make_node,
    make_rating,
    orca_remote,
    verified_writer,
)
from tests.cli_harness import write_synthetic_repo_policy
from tests.test_dispatch import VMAcceptFixtureMixin

NOW = "2026-12-09T12:00:00Z"
REPO_KEY = "org-a/repo-open"


def _base_limits(*, cloud="OMIT", hosts=None, extra=None) -> dict:
    plane_val = {"local": 2, "remote": 3, "vm": 2}
    if cloud != "OMIT":
        plane_val["cloud"] = cloud
    doc = {
        "freshness_s": {"value": 600},
        "remote_host_load_max": {"value": {"writer": 3, "review": 4}},
        "local_workers": {"value": [1, 2]},
        "external_procs": {"value": 12},
        "plane_caps": {"value": plane_val},
    }
    if hosts is not None:
        doc["hosts"] = hosts
    if extra:
        doc.update(extra)
    return doc


def _submit_event(node: str, placement: str | None, lane: str | None = None) -> dict:
    ev = {
        "type": "submit",
        "node": node,
        "attempt": 1,
        "fence": 1,
        "state": "submitted",
        "status": "submitted",
        "sample_ref": f"ref-{node}",
    }
    if placement is not None:
        ev["placement"] = placement
    if lane is not None:
        ev["lane"] = lane
    return ev


class PlaneCapsAndDoctorTests(unittest.TestCase):
    def test_plane_constants_and_omitted_or_null_cloud_normalize_cleanly(self) -> None:
        self.assertEqual(PLANES, frozenset({"cloud", "remote", "vm", "local"}))
        self.assertEqual(REQUIRED_PLANES, frozenset({"local", "remote", "vm"}))
        self.assertEqual(PURE_VENDOR_CLOUD_PLACEMENTS, frozenset({"cursor_cloud", "claude_cloud", "agy_native_cloud", "codex_cloud"}))

        for label, limits in (
            ("omitted", _base_limits(cloud="OMIT")),
            ("null", _base_limits(cloud=None)),
        ):
            with self.subTest(label=label):
                parsed, err = _parse_plane_caps(limits)
                self.assertIsNone(err)
                self.assertEqual(parsed, {"local": 2, "remote": 3, "vm": 2})
                self.assertNotIn("cloud", parsed)
                self.assertEqual(doctor._check_plane_caps(limits), [])

        legacy = _base_limits(cloud=4)
        parsed, err = _parse_plane_caps(legacy)
        self.assertIsNone(err)
        self.assertEqual(parsed, {"cloud": 4, "local": 2, "remote": 3, "vm": 2})
        self.assertEqual(doctor._check_plane_caps(legacy), [])

    def test_invalid_cloud_and_missing_or_invalid_required_planes_fail_closed(self) -> None:
        for bad_cloud in (0, -1, True, False, 1.5, "2", {}, []):
            with self.subTest(bad_cloud=bad_cloud):
                limits = _base_limits(cloud=bad_cloud)
                parsed, err = _parse_plane_caps(limits)
                self.assertIsNone(parsed)
                self.assertIn("plane_caps.value: cloud", err or "")
                findings = doctor._check_plane_caps(limits)
                self.assertEqual(len(findings), 1)
                self.assertEqual(findings[0]["check"], "plane_caps_invalid")

        for req in ("local", "remote", "vm"):
            with self.subTest(missing=req):
                limits = _base_limits(cloud=None)
                del limits["plane_caps"]["value"][req]
                parsed, err = _parse_plane_caps(limits)
                self.assertIsNone(parsed)
                self.assertIn(f"missing {req}", err or "")
                findings = doctor._check_plane_caps(limits)
                self.assertEqual(len(findings), 1)
                self.assertEqual(findings[0]["check"], "plane_caps_invalid")

            with self.subTest(null_required=req):
                limits = _base_limits(cloud=None)
                limits["plane_caps"]["value"][req] = None
                parsed, err = _parse_plane_caps(limits)
                self.assertIsNone(parsed)
                self.assertIn(f"plane_caps.value: {req}", err or "")
                self.assertEqual(doctor._check_plane_caps(limits)[0]["check"], "plane_caps_invalid")

        unexpected = _base_limits(cloud=None)
        unexpected["plane_caps"]["value"]["bogus"] = 1
        parsed, err = _parse_plane_caps(unexpected)
        self.assertIsNone(parsed)
        self.assertIn("unexpected keys: bogus", err or "")
        self.assertEqual(doctor._check_plane_caps(unexpected)[0]["check"], "plane_caps_invalid")

    def test_shared_predicate_host_mapping_and_caps(self) -> None:
        limits_default = _base_limits(cloud=None)
        mapped_default, err = _parse_host_mapped_placements(limits_default)
        self.assertIsNone(err)
        self.assertEqual(mapped_default, frozenset({"remote-a", "agy_cloud"}))

        plane_uncapped = {"local": 2, "remote": 3, "vm": 2}
        plane_capped = {"cloud": 4, "local": 2, "remote": 3, "vm": 2}

        for pl in ("cursor_cloud", "claude_cloud"):
            self.assertTrue(_is_uncapped_pure_vendor_cloud(pl, plane_uncapped, host_mapped_placements=mapped_default))
            self.assertFalse(_is_uncapped_pure_vendor_cloud(pl, plane_capped, host_mapped_placements=mapped_default))
            self.assertFalse(_is_uncapped_pure_vendor_cloud(
                pl, plane_uncapped, host_mapped_placements=mapped_default, placement_caps={pl: 3},
            ))
            self.assertFalse(_is_uncapped_pure_vendor_cloud(
                pl, plane_uncapped, host_mapped_placements=mapped_default, lane="lane-x", lane_caps={"lane-x": 2},
            ))

        # agy_cloud is NEVER pure vendor cloud even when hosts is absent and placement_exec_host is empty.
        limits_empty_exec = _base_limits(cloud=None, extra={"placement_exec_host": {"value": {}}})
        mapped_empty, err = _parse_host_mapped_placements(limits_empty_exec)
        self.assertIsNone(err)
        self.assertEqual(mapped_empty, frozenset())
        self.assertFalse(_is_uncapped_pure_vendor_cloud("agy_cloud", plane_uncapped, host_mapped_placements=mapped_empty))

        # Host mapping via limits["hosts"] disqualifies cursor_cloud from uncapped pure vendor cloud.
        limits_hosts = _base_limits(
            cloud=None,
            hosts={"host-a": {"placements": ["cursor_cloud"], "max_total": 2, "max_heavy": 1}},
        )
        mapped_hosts, err = _parse_host_mapped_placements(limits_hosts)
        self.assertIsNone(err)
        self.assertIn("cursor_cloud", mapped_hosts)
        self.assertFalse(_is_uncapped_pure_vendor_cloud("cursor_cloud", plane_uncapped, host_mapped_placements=mapped_hosts))
        self.assertTrue(_is_uncapped_pure_vendor_cloud("claude_cloud", plane_uncapped, host_mapped_placements=mapped_hosts))

        # Malformed hosts or placement_exec_host fails closed.
        for bad_limits in (
            _base_limits(cloud=None, hosts={"host-a": {"placements": []}}),
            _base_limits(cloud=None, hosts="not-a-dict"),
            _base_limits(cloud=None, extra={"placement_exec_host": {"value": "bad"}}),
        ):
            mapped, err = _parse_host_mapped_placements(bad_limits)
            self.assertIsNone(mapped)
            self.assertIsNotNone(err)


class RouteUncappedCloudRatioTests(unittest.TestCase):
    def _env(
        self,
        lanes_spec: list[tuple[str, str, str, str, str, int]],
        *,
        task_type: str = "implement",
        cloud="OMIT",
        hosts=None,
        extra_limits=None,
        cursor_envs=None,
    ):
        ratings = []
        lanes = []
        accounts = []
        seen_accounts = set()
        for idx, (lid, placement, agent, family, model, priority) in enumerate(lanes_spec):
            group = f"grp-{family}"
            ratings.append({**make_rating(
                f"rate-{idx}",
                task_type=task_type,
                agent=agent,
                family=family,
                group=group,
                model=model,
                priority=priority,
            ), "tier": "S"})
            lanes.append(make_lane(
                lid,
                agent=agent,
                placement=placement,
                priority=0,
                account_lane=agent,
            ))
            acct_key = (agent, family, group)
            if acct_key not in seen_accounts:
                seen_accounts.add(acct_key)
                accounts.append(make_account(f"acct-{agent}", lane=agent, family=family, group=group))
        config, snapshot = build_env(ratings, lanes, accounts)
        config["limits"] = _base_limits(cloud=cloud, hosts=hosts, extra=extra_limits)
        config["orca_remote"] = orca_remote(agents=("codex",), repo=REPO_KEY)
        if cursor_envs is not None:
            config["cursor_environments"] = cursor_envs
        writer = {"writer": verified_writer("xai")} if task_type == "review" else {}
        node = {**make_node(task_type=task_type, risk="small", **writer), "est_lines": 45, "owned_files": ["src/a.py"]}
        return node, config, snapshot

    def test_uncapped_pure_vendor_cloud_scores_zero_even_with_fifteen_inflight(self) -> None:
        for cloud_val in ("OMIT", None):
            for pl, agent, fam, model in (
                ("cursor_cloud", "cursor", "openai", "composer-2"),
                ("claude_cloud", "claude", "anthropic", "claude-sonnet-4-6"),
            ):
                with self.subTest(cloud=cloud_val, placement=pl, mode="implement"):
                    node, config, snapshot = self._env(
                        [
                            ("vendor-cloud", pl, agent, fam, model, 0),
                            ("codex-remote", "remote-a", "codex", "openai", "gpt-6.2-sol", 0),
                        ],
                        task_type="implement",
                        cloud=cloud_val,
                    )
                    res = route.route(
                        node, config, snapshot, NOW,
                        inflight_by_lane={"vendor-cloud": 15, "codex-remote": 1},
                        inflight_by_plane={"cloud": 15, "remote": 1},
                    )
                    self.assertEqual(res.get("lane_id"), "vendor-cloud", res)
                    self.assertFalse([r for r in res["excluded"] if r["reason"] == "plane_inflight_cap"], res)

            # Review path uses _plane_ratio; cursor_cloud (not backup placement) at 15 in flight beats remote-a at 1/3.
            with self.subTest(cloud=cloud_val, mode="review"):
                node, config, snapshot = self._env(
                    [
                        ("cursor-cloud", "cursor_cloud", "cursor", "openai", "gpt-6.2-sol", 0),
                        ("codex-remote", "remote-a", "codex", "openai", "gpt-6.2-sol", 0),
                    ],
                    task_type="review",
                    cloud=cloud_val,
                    cursor_envs={},
                )
                res = route.route(
                    node, config, snapshot, NOW,
                    inflight_by_plane={"cloud": 15, "remote": 1},
                )
                self.assertEqual(res.get("lane_id"), "cursor-cloud", res)

            # Negative control: review backup rank stays ahead of _plane_ratio for claude_cloud.
            with self.subTest(cloud=cloud_val, mode="review_backup_rank_preserved"):
                node, config, snapshot = self._env(
                    [
                        ("claude-cloud", "claude_cloud", "claude", "anthropic", "claude-sonnet-4-6", 2),
                        ("codex-remote", "remote-a", "codex", "openai", "gpt-6.2-sol", 0),
                    ],
                    task_type="review",
                    cloud=cloud_val,
                )
                res = route.route(
                    node, config, snapshot, NOW,
                    inflight_by_plane={"cloud": 15, "remote": 1},
                )
                self.assertEqual(res.get("lane_id"), "codex-remote", res)

    def test_agy_cloud_without_hosts_is_never_uncapped_zero_ratio(self) -> None:
        # With hosts absent from limits.json, agy_cloud is STILL NOT uncapped pure vendor cloud and never gets 0.0.
        for task_type in ("implement", "review"):
            with self.subTest(task_type=task_type):
                node, config, snapshot = self._env(
                    [
                        ("agy-cloud", "agy_cloud", "agy", "google", "gemini-4-neon", 0),
                        ("codex-remote", "remote-a", "codex", "openai", "gpt-6.2-sol", 0),
                    ],
                    task_type=task_type,
                    cloud=None,
                    hosts=None,
                )
                res = route.route(
                    node, config, snapshot, NOW,
                    inflight_by_lane={"agy-cloud": 1, "codex-remote": 1},
                    inflight_by_plane={"cloud": 1, "remote": 1},
                )
                # agy-cloud ratio is 1/1 = 1.0, codex-remote ratio is 1/3 = 0.333 -> codex-remote wins!
                self.assertEqual(res.get("lane_id"), "codex-remote", res)

    def test_explicit_lane_cap_and_placement_cap_and_host_map_keep_real_ratio_and_enforcement(self) -> None:
        # Explicit lane cap: at cap -> excluded with lane_inflight_cap; below cap -> real ratio, not 0.0.
        node, config, snapshot = self._env(
            [
                ("cursor-cloud", "cursor_cloud", "cursor", "openai", "composer-2", 0),
                ("codex-remote", "remote-a", "codex", "openai", "gpt-6.2-sol", 0),
            ],
            task_type="implement",
            cloud=None,
            extra_limits={"max_inflight_dispatches_by_lane": {"value": {"cursor-cloud": 2}}},
        )
        # Below cap (1/2 = 0.5 > remote 1/3 = 0.333) -> remote wins!
        res_below = route.route(
            node, config, snapshot, NOW,
            inflight_by_lane={"cursor-cloud": 1, "codex-remote": 1},
            inflight_by_plane={"cloud": 1, "remote": 1},
        )
        self.assertEqual(res_below.get("lane_id"), "codex-remote", res_below)

        # At cap (2/2) -> cursor-cloud excluded with lane_inflight_cap!
        res_at = route.route(
            node, config, snapshot, NOW,
            inflight_by_lane={"cursor-cloud": 2, "codex-remote": 0},
            inflight_by_plane={"cloud": 2, "remote": 0},
        )
        self.assertEqual(res_at.get("lane_id"), "codex-remote", res_at)
        self.assertIn({"cand": "cursor-cloud/composer-2", "reason": "lane_inflight_cap"}, res_at["excluded"])

        # Explicit placement cap disqualifies 0.0 ratio: 1/2 = 0.5 > remote 1/3 = 0.333.
        node2, config2, snapshot2 = self._env(
            [
                ("cursor-cloud", "cursor_cloud", "cursor", "openai", "composer-2", 0),
                ("codex-remote", "remote-a", "codex", "openai", "gpt-6.2-sol", 0),
            ],
            task_type="implement",
            cloud=None,
            extra_limits={"max_inflight_dispatches_by_placement": {"value": {"cursor_cloud": 2}}},
        )
        res_pl = route.route(
            node2, config2, snapshot2, NOW,
            inflight_by_lane={"cursor-cloud": 1, "codex-remote": 1},
            inflight_by_plane={"cloud": 1, "remote": 1},
        )
        self.assertEqual(res_pl.get("lane_id"), "codex-remote", res_pl)

        # Host-mapped cursor_cloud disqualifies 0.0 ratio: 1/1 = 1.0 > remote 1/3 = 0.333.
        node3, config3, snapshot3 = self._env(
            [
                ("cursor-cloud", "cursor_cloud", "cursor", "openai", "composer-2", 0),
                ("codex-remote", "remote-a", "codex", "openai", "gpt-6.2-sol", 0),
            ],
            task_type="implement",
            cloud=None,
            hosts={"host-a": {"placements": ["cursor_cloud"], "max_total": 4, "max_heavy": 2}},
        )
        res_hm = route.route(
            node3, config3, snapshot3, NOW,
            inflight_by_lane={"cursor-cloud": 1, "codex-remote": 1},
            inflight_by_plane={"cloud": 1, "remote": 1},
        )
        self.assertEqual(res_hm.get("lane_id"), "codex-remote", res_hm)

        # Malformed hosts with uncapped cloud fails closed in route().
        bad_cfg = copy.deepcopy(config3)
        bad_cfg["limits"]["hosts"] = {"host-a": {"placements": []}}
        res_bad = route.route(node3, bad_cfg, snapshot3, NOW)
        self.assertIsNone(res_bad.get("placement"))
        self.assertIn("hosts", res_bad.get("reason", ""))

    def test_review_ranks_capped_cloud_lanes_by_their_own_load(self) -> None:
        composer = ("cursor_cloud", "cursor", "openai", "gpt-6.2-sol", 0)
        lane_caps = lambda **caps: {"max_inflight_dispatches_by_lane": {
            "value": {lane.replace("_", "-"): cap for lane, cap in caps.items()}}}
        placement_cap = lambda cap: {"max_inflight_dispatches_by_placement": {"value": {"cursor_cloud": cap}}}
        remote = ("codex-remote", "remote-a", "codex", "openai", "gpt-6.2-sol", 0)
        agy = ("agy-cloud", "agy_cloud", "agy", "google", "gemini-4-neon", 0)
        two_lanes = [("cloud-a", *composer), ("cloud-b", *composer)]
        cases = (
            # 1/3 beats 4/5, whichever lane sorts first.
            ("two_lanes", two_lanes, lane_caps(cloud_a=3, cloud_b=5), {"cloud-a": 1, "cloud-b": 4}, "cloud-a"),
            ("two_lanes_swapped", two_lanes, lane_caps(cloud_a=5, cloud_b=3), {"cloud-a": 4, "cloud-b": 1}, "cloud-b"),
            # Uncapped vendor dispatches on another placement do not load a capped or a mapped lane.
            ("idle_lane_cap", [("cloud-a", *composer), remote], lane_caps(cloud_a=5),
             {"claude-cloud": 12, "codex-remote": 1}, "cloud-a"),
            # A mapped agy_cloud lane keeps its real cloud load and loses to 1/3 remote headroom.
            ("idle_agy", [agy, remote], None, {"claude-cloud": 12, "codex-remote": 1}, "codex-remote"),
            # A placement cap counts every lane of the placement: 2/4 loses to 1/3.
            ("placement_cap", [*two_lanes, remote], placement_cap(4), {"cloud-b": 2, "codex-remote": 1}, "codex-remote"),
            # With both caps the tighter one decides: 1/5 of the lane, but 3/4 of the placement.
            ("both_caps", [*two_lanes, remote], {**lane_caps(cloud_a=5, cloud_b=2), **placement_cap(4)},
             {"cloud-a": 1, "cloud-b": 2, "codex-remote": 1}, "codex-remote"),
        )
        for cloud_val in ("OMIT", None):
            for label, lanes, extra, by_lane, winner in cases:
                planes = {"remote": by_lane.get("codex-remote", 0)}
                planes["cloud"] = sum(by_lane.values()) - planes["remote"]
                for source in ("inflight", "load"):
                    with self.subTest(cloud=cloud_val, case=label, source=source):
                        node, config, snapshot = self._env(
                            lanes, task_type="review", cloud=cloud_val, extra_limits=extra, cursor_envs={})
                        res = route.route(node, config, snapshot, NOW,
                                          **{f"{source}_by_lane": by_lane, f"{source}_by_plane": planes})
                        self.assertEqual(res.get("lane_id"), winner, res)

    def test_writer_ranks_cloud_by_load_across_all_lanes_of_a_capped_placement(self) -> None:
        vendor = ("cursor_cloud", "cursor", "openai", "composer-2", 0)
        lanes = [
            ("cloud-a", *vendor), ("cloud-b", *vendor),
            ("peer", "remote-a", "codex", "openai", "gpt-6.2-sol", 0),
        ]
        # Against a remote load of 1/3, 1/4 wins and 2/4 loses regardless of how the jobs are split.
        cases = (
            (("cloud-b",), 4, {}, "cloud-a"),
            (("cloud-b", "cloud-b"), 4, {}, "peer"),
            (("cloud-a", "cloud-b"), 4, {}, "peer"),
            (("cloud-a", "cloud-b"), 4, {"cloud-a": 5, "cloud-b": 5}, "peer"),
            (("cloud-a", "cloud-b"), 8, {"cloud-a": 2, "cloud-b": 2}, "peer"),
        )
        with config_test_dir() as td, patch.dict(os.environ, {"WORKRO_CONFIG_DIR": os.path.realpath(td)}):
            limits_path = Path(os.path.realpath(td)) / "limits.json"
            for active, cap, lane_caps, expected in cases:
                with self.subTest(active=active, cap=cap, lane_caps=lane_caps):
                    node, config, snapshot = self._env(lanes, cloud=None, extra_limits={
                        dispatch.PLACEMENT_INFLIGHT_CAP_KEY: {"cursor_cloud": cap},
                        dispatch.LANE_INFLIGHT_CAP_KEY: lane_caps,
                    })
                    limits_path.write_text(json.dumps(config["limits"]), encoding="utf-8")
                    events = [_submit_event("remote", "remote-a", "peer")]
                    events.extend(_submit_event(f"c{i}", "cursor_cloud", lane) for i, lane in enumerate(active))
                    result = dispatch.route_after_dispatch_failures(
                        route.route, node, config, snapshot, NOW, events=events, fence=1, attempt=1,
                    )
                    self.assertEqual(result.get("lane_id"), expected, result)
                    other_runs = route.route(
                        node, config, snapshot, NOW,
                        load_by_lane=dispatch.count_inflight_dispatches_by_lane(events),
                        load_by_plane=dispatch.count_inflight_dispatches_by_plane(events),
                    )
                    self.assertEqual(other_runs.get("lane_id"), expected, other_runs)

    def test_integer_cloud_cap_preserves_legacy_plane_cap_and_ratio(self) -> None:
        node, config, snapshot = self._env(
            [
                ("cursor-cloud", "cursor_cloud", "cursor", "openai", "composer-2", 0),
                ("codex-remote", "remote-a", "codex", "openai", "gpt-6.2-sol", 0),
            ],
            task_type="implement",
            cloud=2,
        )
        res_cap = route.route(
            node, config, snapshot, NOW,
            inflight_by_lane={"cursor-cloud": 2, "codex-remote": 0},
            inflight_by_plane={"cloud": 2, "remote": 0},
        )
        self.assertEqual(res_cap.get("lane_id"), "codex-remote", res_cap)
        self.assertIn({"cand": "cursor-cloud/composer-2", "reason": "plane_inflight_cap"}, res_cap["excluded"])

        # Below cap: cursor-cloud 1/2 = 0.5 > remote 1/3 = 0.333 -> remote wins (legacy behavior).
        res_ratio = route.route(
            node, config, snapshot, NOW,
            inflight_by_lane={"cursor-cloud": 1, "codex-remote": 1},
            inflight_by_plane={"cloud": 1, "remote": 1},
        )
        self.assertEqual(res_ratio.get("lane_id"), "codex-remote", res_ratio)


class SlotsUncappedCloudTests(unittest.TestCase):
    def test_agy_cloud_mapped_to_shared_host_takes_seat_and_enforces_host_caps(self) -> None:
        for cloud_val in ("OMIT", None):
            with self.subTest(cloud=cloud_val), config_test_dir() as td:
                cfg = Path(os.path.realpath(td)) / "cfg"
                cfg.mkdir(mode=0o700)
                limits = _base_limits(
                    cloud=cloud_val,
                    hosts={"host-peer": {"placements": ["remote-a", "agy_cloud"], "max_total": 2, "max_heavy": 1}},
                )
                (cfg / "limits.json").write_text(json.dumps(limits), encoding="utf-8")

                # agy_cloud takes a heavy seat from limits.json without plane_cap_unknown!
                with slots.take("k:agy:1", placement="agy_cloud", lane="agy-cloud", kind="heavy", config_dir=cfg) as s1:
                    self.assertEqual(s1.plane, "cloud")
                    # Second heavy seat on same host (remote-a) is refused at max_heavy=1!
                    with self.assertRaises(slots.SlotRefused) as heavy_ref:
                        slots.take("k:rem:2", placement="remote-a", lane="codex-remote", kind="heavy", config_dir=cfg)
                    self.assertEqual(heavy_ref.exception.code, "host_heavy_full")

                    # Light seat on remote-a succeeds (total=2/2, heavy=1/1).
                    with slots.take("k:rem:3", placement="remote-a", lane="codex-remote", kind="light", config_dir=cfg):
                        # Third seat (even light agy_cloud) is refused at max_total=2!
                        with self.assertRaises(slots.SlotRefused) as total_ref:
                            slots.take("k:agy:4", placement="agy_cloud", lane="agy-cloud", kind="light", config_dir=cfg)
                        self.assertEqual(total_ref.exception.code, "host_full")

                # Unknown plane still fails closed with plane_cap_unknown!
                with self.assertRaises(slots.SlotError) as unk:
                    slots.take("k:unk:1", placement="custom-zone", lane="lane-c", plane="custom", config_dir=cfg)
                self.assertEqual(unk.exception.code, "plane_cap_unknown")

    def test_uncapped_pure_vendor_cloud_takes_no_seat_and_ten_placement_only_seats_do_not_block_local(self) -> None:
        with config_test_dir() as td:
            cfg = Path(os.path.realpath(td)) / "cfg"
            cfg.mkdir(mode=0o700)
            limits = _base_limits(
                cloud=None,
                hosts={"host-peer": {"placements": ["remote-a", "agy_cloud"], "max_total": 2, "max_heavy": 1}},
                extra={
                    "max_inflight_dispatches": {"value": 3},
                    "max_inflight_dispatches_by_placement": {"value": {"cursor_cloud": 10}},
                },
            )
            (cfg / "limits.json").write_text(json.dumps(limits), encoding="utf-8")
            caps = slots.load_caps(config_dir=cfg)

            # claude_cloud has no host and no placement cap -> takes no seat at all.
            self.assertFalse(slots.placement_has_host("claude_cloud", config_dir=cfg))
            self.assertFalse(slots.placement_takes_cap_seat("claude_cloud", caps=caps))
            # cursor_cloud has placement cap but no host -> takes placement-only seat, excluded from snap.total.
            self.assertFalse(slots.placement_has_host("cursor_cloud", config_dir=cfg))
            self.assertTrue(slots.placement_takes_cap_seat("cursor_cloud", caps=caps))

            held = []
            try:
                for i in range(10):
                    held.append(slots.take(
                        f"k:cc:{i}", placement="cursor_cloud", lane="cursor-cloud",
                        config_dir=cfg, placement_only=True,
                    ))
                snap = slots.snapshot(config_dir=cfg)
                self.assertEqual(snap.placement.get("cursor_cloud"), 10)

                # 11th capped cursor_cloud is refused by its placement cap.
                with self.assertRaises(slots.SlotRefused) as pl_ref:
                    slots.take("k:cc:10", placement="cursor_cloud", lane="cursor-cloud", config_dir=cfg, placement_only=True)
                self.assertEqual(pl_ref.exception.code, "placement_cap_reached")

                # Ten placement-only cloud seats do NOT count against shared total (3) and do NOT block a local seat!
                with slots.take("k:loc:1", placement="local", lane="codex-local", config_dir=cfg) as loc:
                    self.assertEqual(loc.plane, "local")
                    self.assertEqual(slots.snapshot(config_dir=cfg).placement.get("local"), 1)
            finally:
                for s in held:
                    s.close()


class DispatchUncappedCloudTests(unittest.TestCase):
    def test_separate_plane_caps_vs_placement_caps_prevents_legacy_cloud_forgery(self) -> None:
        with config_test_dir() as td:
            cfg = Path(os.path.realpath(td))
            limits = _base_limits(
                cloud=None,
                extra={
                    "max_inflight_dispatches": {"value": 4},
                    # Legacy "cloud" key in placement caps must NEVER forge plane_caps["cloud"]!
                    dispatch.PLACEMENT_INFLIGHT_CAP_KEY: {"value": {"cloud": 2}},
                },
            )
            (cfg / "limits.json").write_text(json.dumps(limits), encoding="utf-8")
            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(cfg)}):
                total_cap, plane_caps, placement_caps, lane_caps, host_mapped, err = dispatch._load_inflight_cap_bundle()
                self.assertIsNone(err)
                self.assertEqual(total_cap, 4)
                self.assertEqual(plane_caps, {"local": 2, "remote": 3, "vm": 2})
                self.assertNotIn("cloud", plane_caps)
                self.assertEqual(placement_caps, {"cloud": 2})
                self.assertEqual(lane_caps, {})
                self.assertEqual(host_mapped, frozenset({"remote-a", "agy_cloud"}))

                # Legacy 4-tuple and 3-tuple signatures remain intact.
                all_caps = dispatch._load_all_inflight_caps()
                self.assertEqual(len(all_caps), 4)
                self.assertIsNone(all_caps[3])
                three_caps = dispatch._load_inflight_caps()
                self.assertEqual(len(three_caps), 3)
                self.assertIsNone(three_caps[2])

            twelve_cloud = [_submit_event(f"c{i}", "cursor_cloud", "cursor-cloud") for i in range(12)]
            # 12 pure cloud tasks neither trigger forged cloud plane cap nor block a 13th pure cloud task.
            self.assertFalse(dispatch._inflight_cap_exceeded(
                twelve_cloud, "cursor_cloud", total_cap, placement_caps, "cursor-cloud", lane_caps,
                plane_caps=plane_caps, host_mapped_placements=host_mapped,
            ))
            # 12 pure cloud tasks do NOT starve local!
            self.assertFalse(dispatch._inflight_cap_exceeded(
                twelve_cloud, "local", total_cap, placement_caps, "codex-local", lane_caps,
                plane_caps=plane_caps, host_mapped_placements=host_mapped,
            ))
            # 4 capped local/remote/vm tasks block local and agy_cloud, but NOT uncapped cursor_cloud.
            four_capped = [
                _submit_event("r1", "remote-a", "codex-remote"),
                _submit_event("r2", "remote-a", "codex-remote"),
                _submit_event("v1", "vm_pro", "instabox-vm"),
                _submit_event("l1", "local", "codex-local"),
            ]
            self.assertTrue(dispatch._inflight_cap_exceeded(
                four_capped, "local", total_cap, placement_caps, "codex-local", lane_caps,
                plane_caps=plane_caps, host_mapped_placements=host_mapped,
            ))
            self.assertTrue(dispatch._inflight_cap_exceeded(
                four_capped, "agy_cloud", total_cap, placement_caps, "agy-cloud", lane_caps,
                plane_caps=plane_caps, host_mapped_placements=host_mapped,
            ))
            self.assertFalse(dispatch._inflight_cap_exceeded(
                four_capped, "cursor_cloud", total_cap, placement_caps, "cursor-cloud", lane_caps,
                plane_caps=plane_caps, host_mapped_placements=host_mapped,
            ))

            # placement is None stays conservatively in capped_total!
            four_unknown_pl = [_submit_event(f"u{i}", None, None) for i in range(4)]
            self.assertTrue(dispatch._inflight_cap_exceeded(
                four_unknown_pl, "local", total_cap, placement_caps, "codex-local", lane_caps,
                plane_caps=plane_caps, host_mapped_placements=host_mapped,
            ))

            # Explicit placement cap on cursor_cloud IS still enforced.
            self.assertTrue(dispatch._inflight_cap_exceeded(
                twelve_cloud[:2], "cursor_cloud", total_cap, {"cursor_cloud": 2}, "cursor-cloud", {},
                plane_caps=plane_caps, host_mapped_placements=host_mapped,
            ))
            # Explicit lane cap on cursor-cloud IS still enforced.
            self.assertTrue(dispatch._inflight_cap_exceeded(
                twelve_cloud[:2], "cursor_cloud", total_cap, {}, "cursor-cloud", {"cursor-cloud": 2},
                plane_caps=plane_caps, host_mapped_placements=host_mapped,
            ))

    def test_placement_cap_named_like_a_plane_tightens_a_configured_plane(self) -> None:
        cases = (("cloud", "cursor_cloud"), ("cloud", "agy_cloud"), ("remote", "remote-a"), ("vm", "vm_pro"))
        for key, placement in cases:
            for cloud_val, plane_named_cap in ((3, 1), (3, 9), (None, 1)):
                with self.subTest(key=key, placement=placement, cloud=cloud_val, cap=plane_named_cap), \
                        config_test_dir() as td:
                    limits = _base_limits(cloud=cloud_val, extra={
                        "max_inflight_dispatches": {"value": 50},
                        dispatch.PLACEMENT_INFLIGHT_CAP_KEY: {"value": {key: plane_named_cap}},
                    })
                    limits["plane_caps"]["value"]["vm"] = 3
                    (Path(os.path.realpath(td)) / "limits.json").write_text(json.dumps(limits), encoding="utf-8")
                    with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": os.path.realpath(td)}):
                        total, planes, placements, lanes, mapped, err = dispatch._load_inflight_cap_bundle()
                    self.assertIsNone(err)

                    def refused(count):
                        events = [_submit_event(f"n{i}", placement, "lane-x") for i in range(count)]
                        return dispatch._inflight_cap_exceeded(
                            events, placement, total, placements, "lane-x", lanes,
                            plane_caps=planes, host_mapped_placements=mapped)

                    if key == "cloud" and cloud_val is None:
                        # The key must not create a plane cap when the cloud plane has none.
                        self.assertFalse(refused(12))
                        continue
                    limit = min(3, plane_named_cap)
                    self.assertFalse(refused(limit - 1))
                    self.assertTrue(refused(limit))

    def test_present_full_lanes_does_not_keyerror_when_cloud_plane_uncapped(self) -> None:
        for cloud_val in ("OMIT", None):
            with self.subTest(cloud=cloud_val):
                config = {"limits": _base_limits(cloud=cloud_val)}
                lanes = {"cursor-cloud": "cursor_cloud"}
                full = {"cursor-cloud": "plane_inflight_cap"}
                new_cfg, by_lane, by_plane = dispatch._present_full_lanes(config, lanes, full, {}, {})
                self.assertNotIn("cloud", by_plane)
                self.assertEqual(by_lane.get("cursor-cloud"), 1)
                self.assertEqual(new_cfg["limits"][dispatch.LANE_INFLIGHT_CAP_KEY]["value"]["cursor-cloud"], 1)

    def test_in_lock_cap_refresh_honors_limits_changed_before_exclusive_lock(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg_dir = root / "cfg"
            cfg_dir.mkdir(mode=0o700)
            state_dir = root / "state"
            state_dir.mkdir(mode=0o700)
            repo_dir = root / "repo"
            repo_dir.mkdir()
            (repo_dir / "AGENTS.md").write_text("rules\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
            subprocess.run(["git", "config", "user.email", "workro-test.invalid"], cwd=repo_dir, check=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
            subprocess.run(["git", "add", "AGENTS.md"], cwd=repo_dir, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()

            write_synthetic_repo_policy(cfg_dir, REPO_KEY)
            limits_path = cfg_dir / "limits.json"
            limits_path.write_text(json.dumps(_base_limits(cloud=None)), encoding="utf-8")
            lanes_doc = {
                "lanes": [
                    {
                        "id": "cursor-cloud",
                        "agent": "cursor",
                        "placement": "cursor_cloud",
                        "status": "live",
                        "priority": 0,
                        "key": "direct",
                        "submit_point": "cursor_cloud_dispatch_invoked",
                        "reject_codes": [10],
                        "probe": "fixture",
                        "source": "fixture",
                    }
                ]
            }
            (cfg_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")
            routing_doc = {
                "ratings": [
                    {
                        "id": "r-cursor",
                        "task_type": "implement",
                        "agent": "cursor",
                        "model": "composer-2",
                        "family": "openai",
                        "group": "grp-openai",
                        "effort": "normal",
                        "priority": 0,
                        "source": "fixture",
                    }
                ]
            }
            (cfg_dir / "routing.json").write_text(json.dumps(routing_doc), encoding="utf-8")
            (cfg_dir / "local-exec.json").write_text(
                json.dumps({"repos": {REPO_KEY: str(repo_dir)}, "repo_selectors": {REPO_KEY: "id:proj_0001"}}),
                encoding="utf-8",
            )

            spec_file = root / "spec.txt"
            spec_file.write_text("Synthetic dispatch spec\n", encoding="utf-8")

            hist = _ledger.Ledger(str(state_dir))
            node_id = "node-refresh-1"
            hist.append_many([
                {
                    "type": "handover",
                    "node": node_id,
                    "repo": REPO_KEY,
                    "data_level": "normal",
                    "risk": "normal",
                    "timestamp": 1700000001.0,
                },
                {
                    "type": "claim",
                    "node": node_id,
                    "attempt": 1,
                    "fence": 1,
                    "status": "claimed",
                    "lease_until": 1900000000.0,
                    "timestamp": 1700000002.0,
                },
                {
                    "type": "route",
                    "node": node_id,
                    "attempt": 1,
                    "fence": 1,
                    "lane": "cursor-cloud",
                    "placement": "cursor_cloud",
                    "agent": "cursor",
                    "model": "composer-2",
                    "effort": "normal",
                    "account": "acct-cursor",
                    "family": "openai",
                    "timestamp": 1700000003.0,
                },
                # One cursor_cloud dispatch already in flight (allowed while uncapped!).
                _submit_event("other-cloud-node", "cursor_cloud", "cursor-cloud"),
            ])

            # Mutate limits.json on the SECOND exclusive_lock() call (after pre-lock cap check succeeded!)
            # to add cursor_cloud cap=1 right before _recheck_under_lock() runs inside the lock.
            orig_lock = hist.exclusive_lock
            lock_calls = [0]

            @contextmanager
            def lock_with_config_drift():
                lock_calls[0] += 1
                if lock_calls[0] == 2:
                    tightened = _base_limits(
                        cloud=None,
                        extra={dispatch.PLACEMENT_INFLIGHT_CAP_KEY: {"value": {"cursor_cloud": 1}}},
                    )
                    limits_path.write_text(json.dumps(tightened), encoding="utf-8")
                with orig_lock():
                    yield

            node_obj = {
                "id": node_id,
                "type": "implement",
                "repo": REPO_KEY,
                "base_sha": base_sha,
                "data_level": "normal",
                "risk": "normal",
                "owned_files": ["src/a.py"],
            }

            class FakeScheduler:
                nodes = {node_id: node_obj}

                @staticmethod
                def _replay_locked():
                    return {
                        "states": {
                            node_id: {
                                "active": True,
                                "done": False,
                                "unknown_submitted": False,
                                "fence": 1,
                                "attempt": 1,
                            }
                        },
                        "completed_receipts": {node_id: None},
                    }

            def fake_context(events, _ledger_obj, _target_node_id):
                return events[0], node_obj, FakeScheduler()

            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(cfg_dir)}), \
                 patch.object(hist, "exclusive_lock", side_effect=lock_with_config_drift), \
                 patch.object(dispatch.cursor_cloud, "execute_cursor_cloud", side_effect=AssertionError("must not launch")):
                rc, out = dispatch.dispatch_node(
                    ledger=hist,
                    node_id=node_id,
                    spec_file=str(spec_file),
                    find_node_context=fake_context,
                    handover_record_loader=lambda h, _sd: h,
                )
            self.assertEqual(lock_calls[0], 2)
            self.assertEqual((rc, out["dispatched"], out["reason"]), (1, False, "workro_inflight_cap"), out)


class VMPlaneNamedCapTests(VMAcceptFixtureMixin, unittest.TestCase):
    def test_disabling_a_vendor_lane_keeps_its_pending_submissions_out_of_the_vm_total(self) -> None:
        self._claim_accept()
        self.ledger.append_many([_submit_event(f"c{i}", "cursor_cloud", "vendor") for i in range(12)])
        self._update("limits.json", **_base_limits(cloud=None, extra={
            "max_inflight_dispatches": {"value": 4},
            dispatch.LANE_INFLIGHT_CAP_KEY: {"vendor": 15},
        }))
        self.assertEqual(self._dispatch_accept()[1]["reason"], "workro_inflight_cap")
        self.assertFalse(self.calls.exists())

        self._update("limits.json", max_inflight_dispatches_by_lane={"vendor": 0})
        total, planes, placements, lanes, mapped, err = dispatch._load_inflight_cap_bundle()
        self.assertIsNone(err)
        self.assertTrue(dispatch._inflight_cap_exceeded(
            [], "cursor_cloud", total, placements, "vendor", lanes, plane_caps=planes, host_mapped_placements=mapped,
        ))
        code, result = self._dispatch_accept()
        self.assertEqual(code, 0, result)
        self.assertEqual(self.calls.read_text().splitlines(), ["acquire", "run", "release"])

    def test_vm_named_placement_cap_refuses_before_acquire(self) -> None:
        self._claim_accept()
        self._update("limits.json", max_inflight_dispatches_by_placement={"vm": 1})
        self.ledger.append(_submit_event("other", "vm_pro", "instabox-vm"))
        self.assertEqual(self._dispatch_accept()[1]["reason"], "workro_inflight_cap")
        self.assertFalse(self.calls.exists())


class BatchWorkerCapAndPlanCheckTests(unittest.TestCase):
    def _setup_batch_dir(self, root: Path, *, cloud="OMIT", repo_entry=None, lanes=None):
        cfg = root / "cfg"
        cfg.mkdir(parents=True, mode=0o700, exist_ok=True)
        (cfg / "limits.json").write_text(json.dumps(_base_limits(cloud=cloud)), encoding="utf-8")
        write_synthetic_repo_policy(cfg, REPO_KEY, entry=repo_entry)
        if lanes is not None:
            (cfg / "lanes.json").write_text(json.dumps({"lanes": lanes}), encoding="utf-8")
        task_txt = root / "task.txt"
        task_txt.write_text("Synthetic task\n", encoding="utf-8")
        return cfg

    def _write_specs(self, root: Path, count: int, **extra_spec) -> list[str]:
        paths = []
        for i in range(count):
            spec = {
                "id": f"task-{i}",
                "title": f"Task {i}",
                "task_file": "task.txt",
                "allowed_files": [f"src/file_{i}.py"],
                "verify": ["true"],
                **extra_spec,
            }
            p = root / f"spec-{i}.json"
            p.write_text(json.dumps(spec), encoding="utf-8")
            paths.append(str(p))
        return paths

    def test_batch_worker_cap_expansion_and_negative_controls(self) -> None:
        levels = ("normal", "local_only", "phi")
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg = self._setup_batch_dir(root, cloud=None)
            # base = local(2) + remote(3) + vm(2) = 7
            self.assertEqual(dispatch.batch_worker_cap(str(cfg)), 7)
            self.assertEqual(dispatch.batch_worker_cap(str(cfg), cloud_eligible_specs=0), 7)
            self.assertEqual(dispatch.batch_worker_cap(str(cfg), cloud_eligible_specs=15), 22)
            self.assertEqual(dispatch.batch_worker_cap(str(cfg), cloud_eligible_specs=100), 64)

            # 100 pure local specs stay capped at base (7), never spawn 100 threads.
            local_dir = root / "local100"
            local_dir.mkdir()
            (local_dir / "task.txt").write_text("t\n", encoding="utf-8")
            local_specs = self._write_specs(local_dir, 100, placement_constraint="local")
            _, cap_local = dispatch.prepare_batch(local_specs, REPO_KEY, levels, str(cfg), data_level="normal")
            self.assertEqual(cap_local, 7)

            # 100 phi specs stay capped at base (7).
            phi_dir = root / "phi100"
            phi_dir.mkdir()
            (phi_dir / "task.txt").write_text("t\n", encoding="utf-8")
            phi_specs = self._write_specs(phi_dir, 100, data_level="phi")
            _, cap_phi = dispatch.prepare_batch(phi_specs, REPO_KEY, levels, str(cfg), data_level="normal")
            self.assertEqual(cap_phi, 7)

            # 15 unconstrained specs with CLI data_level="local_only" stay capped at base (7).
            cloud15_dir = root / "cloud15"
            cloud15_dir.mkdir()
            (cloud15_dir / "task.txt").write_text("t\n", encoding="utf-8")
            cloud15_specs = self._write_specs(cloud15_dir, 15)
            _, cap_cli_local = dispatch.prepare_batch(cloud15_specs, REPO_KEY, levels, str(cfg), data_level="local_only")
            self.assertEqual(cap_cli_local, 7)

            # 15 unconstrained specs with CLI data_level="normal" expand to 7 + 15 = 22.
            _, cap_cloud15 = dispatch.prepare_batch(cloud15_specs, REPO_KEY, levels, str(cfg), data_level="normal")
            self.assertEqual(cap_cloud15, 22)

            # Mixed batch: 10 local + 5 cloud-eligible -> 7 + 5 = 12.
            mix_dir = root / "mix"
            mix_dir.mkdir()
            (mix_dir / "task.txt").write_text("t\n", encoding="utf-8")
            mix_specs = []
            for i in range(15):
                extra = {"placement_constraint": "local"} if i < 10 else {}
                p = mix_dir / f"mix-{i}.json"
                p.write_text(json.dumps({
                    "id": f"mix-{i}", "title": f"Mix {i}", "task_file": "task.txt",
                    "allowed_files": [f"src/m_{i}.py"], "verify": ["true"], **extra,
                }), encoding="utf-8")
                mix_specs.append(str(p))
            _, cap_mix = dispatch.prepare_batch(mix_specs, REPO_KEY, levels, str(cfg), data_level="normal")
            self.assertEqual(cap_mix, 12)

            # Local-only repository stays capped at base (7) even for 15 unconstrained normal specs.
            cfg_local_repo = self._setup_batch_dir(root / "lo", cloud=None, repo_entry={"local_only": True, "repo_class": "normal"})
            _, cap_lo_repo = dispatch.prepare_batch(cloud15_specs, REPO_KEY, levels, str(cfg_local_repo), data_level="normal")
            self.assertEqual(cap_lo_repo, 7)

            # Integer cloud plane cap never expands beyond sum(caps.values()).
            cfg_legacy = self._setup_batch_dir(root / "legacy", cloud=3)
            _, cap_legacy = dispatch.prepare_batch(cloud15_specs, REPO_KEY, levels, str(cfg_legacy), data_level="normal")
            self.assertEqual(cap_legacy, 10)  # 2 + 3 + 2 + 3

    def test_bare_vendor_name_resolving_to_a_vm_lane_does_not_expand_the_batch(self) -> None:
        levels = ("normal", "local_only", "phi")
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg = self._setup_batch_dir(root, cloud=None)
            lanes = [
                make_lane("cursor_cloud", agent="codex", placement="vm_free"),
                make_lane("vendor", agent="claude", placement="claude_cloud"),
            ]
            stages = [{"name": "build", "placement_constraint": "any"}]
            (cfg / "lanes.json").write_text(json.dumps({"lanes": lanes, "stages": stages}), encoding="utf-8")
            self.assertIsNone(route.preflight_lanes_config(
                cfg, repo=REPO_KEY, data_level="normal", placement_constraint="cursor_cloud"))
            specs = self._write_specs(root, 100, placement_constraint="cursor_cloud")
            _, cap = dispatch.prepare_batch(specs, REPO_KEY, levels, str(cfg), data_level="normal")
            pool_factory = MagicMock()
            pool_factory.return_value.__enter__.return_value.map.return_value = [True] * len(specs)
            args = argparse.Namespace(
                run_id="batch", config_dir=str(cfg), state_dir=str(root / "state"), repo=REPO_KEY,
                task_spec=specs, data_level="normal", risk="normal", implement_placement=None,
            )
            self.assertTrue(plan_check.run_task_specs(
                args, ["--task-spec"], levels, root / "bin" / "workro-run",
                None, pool_factory, None,
            ))
            self.assertEqual(cap, 7)
            pool_factory.assert_called_once_with(max_workers=7)

            specs = self._write_specs(root, 15)
            for constraint, expected in (("lane:cursor_cloud", 7), ("vendor", 22), ("claude_cloud", 22)):
                with self.subTest(constraint=constraint):
                    _, cap = dispatch.prepare_batch(specs, REPO_KEY, levels, str(cfg), default_placement=constraint)
                    self.assertEqual(cap, expected)

    def test_stage_constraint_limits_cloud_eligible_specs(self) -> None:
        stage = lambda value, name="build": [{"name": name, "placement_constraint": value}]
        cases = (
            ("any", stage("any"), 22),
            ("local_only", stage("local_only"), 7),
            ("host_local", stage("host:local"), 7),
            ("host_remote", stage("host:remote-a"), 7),
            ("host_cloud", stage("host:cursor_cloud"), 22),
            ("build_unregistered", stage("any", "review"), 7),
            ("malformed", stage("bad value"), 7),
            ("not_a_list", {}, 7),
        )
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg = self._setup_batch_dir(root, cloud=None)
            specs = self._write_specs(root, 15)
            worker_cap = lambda: dispatch.prepare_batch(
                specs, REPO_KEY, ("normal", "local_only", "phi"), str(cfg), data_level="normal")[1]
            for label, stages, expected in cases:
                with self.subTest(stages=label):
                    (cfg / "lanes.json").write_text(json.dumps({"lanes": [], "stages": stages}), encoding="utf-8")
                    self.assertEqual(worker_cap(), expected)
            with self.subTest(stages="unreadable"):
                (cfg / "lanes.json").write_text("{", encoding="utf-8")
                self.assertEqual(worker_cap(), 7)

    def test_malformed_host_mapping_never_expands_worker_cap(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg = self._setup_batch_dir(root, cloud=None)
            specs = self._write_specs(root, 15)
            for extra in ({"hosts": []}, {"placement_exec_host": []}):
                with self.subTest(extra=extra):
                    (cfg / "limits.json").write_text(
                        json.dumps(_base_limits(cloud=None, extra=extra)), encoding="utf-8")
                    _, cap = dispatch.prepare_batch(
                        specs, REPO_KEY, ("normal", "local_only", "phi"), str(cfg), data_level="normal")
                    self.assertEqual(cap, 7)

    def test_resumed_local_only_handovers_do_not_expand_worker_cap(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg = self._setup_batch_dir(root, cloud=None)
            specs = self._write_specs(root, 15)
            for bound, expected in ((0, 15), (12, 10), (15, 7)):
                with self.subTest(local_only_handovers=bound):
                    state_dir = root / f"state-{bound}"
                    state_dir.mkdir(mode=0o700)
                    hist = _ledger.Ledger(str(state_dir))
                    for i in range(1, bound + 1):
                        hist.append({
                            "type": "handover", "node": f"batch-{i}-impl", "repo": REPO_KEY,
                            "data_level": "local_only", "risk": "normal", "timestamp": 1700000000.0 + i,
                        })
                    seen_workers = []

                    class DummyPool:
                        def __init__(self, max_workers):
                            seen_workers.append(max_workers)

                        def __enter__(self):
                            return self

                        def __exit__(self, *exc):
                            return False

                        def map(self, _worker, entries):
                            return [True for _ in entries]

                    ns = argparse.Namespace(
                        run_id="batch", config_dir=str(cfg), state_dir=str(state_dir), repo=REPO_KEY,
                        task_spec=specs, data_level="normal", risk="normal", implement_placement=None,
                    )
                    self.assertTrue(plan_check.run_task_specs(
                        ns, ["--task-spec"], ("normal", "local_only", "phi"), root / "bin" / "workro-run",
                        lambda *a, **k: "a" * 40, DummyPool, lambda *a, **k: {},
                    ))
                    # The pool gets min(worker cap, 15 specs): 7 + the specs that may still leave the machine.
                    self.assertEqual(seen_workers, [expected])

    def test_plan_check_run_task_specs_dag_expands_for_cloud_and_caps_local(self) -> None:
        levels = ("normal", "local_only", "phi")
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg = self._setup_batch_dir(root, cloud=None)
            state_dir = root / "state"
            state_dir.mkdir(mode=0o700)
            repo_dir = root / "repo"
            repo_dir.mkdir()
            (cfg / "local-exec.json").write_text(
                json.dumps({"repos": {REPO_KEY: str(repo_dir)}, "repo_selectors": {REPO_KEY: "id:proj_0001"}}),
                encoding="utf-8",
            )
            dag_dir = root / "dag"
            dag_dir.mkdir()
            (dag_dir / "task.txt").write_text("DAG task\n", encoding="utf-8")
            # Build a 12-node DAG (1 root + 11 parallel children) so pool_factory receives min(worker_cap, 12).
            dag_paths = []
            for i in range(12):
                spec = {
                    "id": f"dag-{i}",
                    "title": f"DAG {i}",
                    "task_file": "task.txt",
                    "allowed_files": [f"src/dag_{i}.py"],
                    "verify": ["true"],
                    "reads": ["src/dag_0.py"] if i > 0 else [],
                    "hard_deps": [{"id": "dag-0", "evidence": {"kind": "file", "ref": "src/dag_0.py"}}] if i > 0 else [],
                }
                p = dag_dir / f"dag-{i}.json"
                p.write_text(json.dumps(spec), encoding="utf-8")
                dag_paths.append(str(p))

            seen_workers = []

            class DummyPool:
                def __init__(self, max_workers):
                    seen_workers.append(max_workers)

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            def run_with(data_level: str, implement_placement: str | None = None):
                seen_workers.clear()
                run_state_dir = root / f"state-{data_level}-{implement_placement or 'any'}"
                run_state_dir.mkdir(mode=0o700, exist_ok=True)
                ns = argparse.Namespace(
                    run_id=f"batch-{data_level}-{implement_placement or 'any'}",
                    config_dir=str(cfg),
                    state_dir=str(run_state_dir),
                    repo=REPO_KEY,
                    task_spec=dag_paths,
                    data_level=data_level,
                    risk="normal",
                    implement_placement=implement_placement,
                    base_sha="a" * 40,
                    base_branch=None,
                    plan_file=None,
                    poll_interval=0.1,
                    timeout=10,
                    no_rework=False,
                    no_auto_merge=False,
                    scope_check_off=True,
                )
                with patch.object(plan_check, "drive_dependency_batch", return_value=True) as spy_dag:
                    ok = plan_check.run_task_specs(
                        ns, ["--task-spec"], levels, root / "bin" / "workro-run",
                        lambda *a, **k: "a" * 40, DummyPool, lambda *a, **k: {},
                    )
                self.assertTrue(ok)
                # Return (pool max_workers, worker_cap passed to drive_dependency_batch).
                return seen_workers[0], spy_dag.call_args.args[4]

            # 12 cloud-eligible DAG tasks: worker_cap = 7 + 12 = 19, pool gets min(19, 12) = 12.
            self.assertEqual(run_with("normal"), (12, 19))
            # CLI --data-level local_only: 0 cloud-eligible -> worker_cap = 7, pool gets 7.
            self.assertEqual(run_with("local_only"), (7, 7))
            # CLI --implement-placement local: 0 cloud-eligible -> worker_cap = 7, pool gets 7.
            self.assertEqual(run_with("normal", "local"), (7, 7))


class HostReservationsUncappedCloudTests(unittest.TestCase):
    def test_reserving_cloud_without_explicit_cap_fails_closed_with_pool_cap_unknown(self) -> None:
        for cloud_val in ("OMIT", None):
            with self.subTest(cloud=cloud_val), config_test_dir() as td:
                root = Path(os.path.realpath(td))
                cfg = root / "cfg"
                cfg.mkdir(mode=0o700)
                state_dir = root / "state"
                state_dir.mkdir(mode=0o700)
                (cfg / "limits.json").write_text(json.dumps(_base_limits(cloud=cloud_val)), encoding="utf-8")
                with self.assertRaises(host_reservations.HostReservationError) as exc_ctx:
                    host_reservations._resolve_pool_cap(
                        "host-a", "cloud", cap=None, cfg_dir=cfg, limits_path=None,
                    )
                self.assertEqual(exc_ctx.exception.code, "pool_cap_unknown")

                self.assertEqual(
                    host_reservations.reserve("host-a", "cloud", "tok-cloud", 1, state_dir, config_dir=cfg),
                    (False, "pool_cap_unknown"),
                )
                # Local and remote caps still resolve cleanly.
                self.assertEqual(
                    host_reservations._resolve_pool_cap("host-a", "local", cap=None, cfg_dir=cfg, limits_path=None),
                    2,
                )
                self.assertEqual(
                    host_reservations._resolve_pool_cap("host-a", "remote", cap=None, cfg_dir=cfg, limits_path=None),
                    3,
                )
                self.assertEqual(
                    host_reservations.reserve("local", "local", "tok-local", 1, state_dir, config_dir=cfg),
                    (True, None),
                )


if __name__ == "__main__":
    unittest.main()
