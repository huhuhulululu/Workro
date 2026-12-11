"""Tests for per-lane in-flight caps and equal-priority load sharing."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import tempfile
from typing import Optional
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from tests.replay_helpers import REPLAY_READINGS_MAP
from workro import dispatch as workro_dispatch
from workro import route as workro_route
from workro.ledger import Ledger
from workro.policy import policy_digest

_NOW = "2026-12-10T12:00:00Z"
_LANE_CAP_KEY = "max_inflight_dispatches_by_lane"


def _make_lane(lane_id: str, *, priority: int = 1, placement: str = "local", agent: str = "codex") -> dict:
    return {
        "id": lane_id,
        "agent": agent,
        "account_lane": agent,
        "placement": placement,
        "priority": priority,
        "key": "direct",
        "status": "live",
        "entry": "orca orchestration worker-start",
        "submit_point": "orca_worker_start_invoked",
        "reject_codes": [17, "REJECTED_PREFLIGHT"],
        "probe": "fixture probe",
        "source": "plan §7",
    }


def _make_route_inputs(lanes: list, *, limits: Optional[dict] = None, accounts: Optional[list] = None):
    node = {"id": "task-1", "type": "implement", "risk": "small", "stage": "build", "data": {}}
    routing = {
        "ratings": [
            {
                "id": "impl-codex",
                "source": "owner line",
                "task_type": "implement",
                "agent": "codex",
                "family": "openai",
                "group": "openai",
                "model": "gpt-5.4",
                "effort": "high",
                "priority": 0,
            }
        ],
        "groups": {"openai": ["openai"]},
        "group_members": {"openai": ["acct-a1"]},
    }
    eff_limits = {
        "freshness_s": {"value": 600, "source": "default-unsourced"},
        "local_workers": {"value": [4, 6], "source": "default-unsourced"},
        "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 6}},
        "external_procs": {"value": 12, "source": "default-unsourced"},
    }
    if limits is not None:
        eff_limits.update(limits)
    config = {
        "routing": routing,
        "lanes": {
            "stages": [{"name": "build", "placement_constraint": "any"}],
            "lanes": lanes,
        },
        "limits": eff_limits,
        "readings_map": dict(REPLAY_READINGS_MAP),
    }
    eff_accounts = accounts if accounts is not None else [
        {
            "lane": "codex",
            "account": "acct-a1",
            "family": "openai",
            "group": "openai",
            "paid": False,
            "state": "enough",
            "windows": {"5h": 80, "7d": 80},
            "cooldown_until": None,
            "reset_at": None,
        }
    ]
    snapshot = {
        "taken_at": _NOW,
        "accounts": eff_accounts,
        "key_allow": [],
        "local": {"active_workers": 0, "external_procs": 2, "state": "enough"},
    }
    return node, config, snapshot


class LaneCapUnitTests(unittest.TestCase):
    """Unit tests for lane in-flight counting, cap parsing, skip, and load sharing."""

    def test_count_inflight_dispatches_by_lane_tracks_lifecycle(self) -> None:
        events = [
            # Local custom lane via route + submit.
            {"type": "route", "node": "n-1", "attempt": 1, "fence": 1, "placement": "local", "lane": "lane-a"},
            {"type": "submit", "node": "n-1", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "sample_ref": "ctx_1", "placement": "lane-a"},
            # Two remote lanes sharing one placement (agy_cloud).
            {"type": "route", "node": "n-2", "attempt": 1, "fence": 1, "placement": "agy_cloud", "lane": "agy-lane-1"},
            {"type": "submit", "node": "n-2", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "sample_ref": "term_1", "placement": "agy_cloud", "lane": "agy-lane-1"},
            {"type": "route", "node": "n-3", "attempt": 1, "fence": 1, "placement": "agy_cloud", "lane": "agy-lane-2"},
            {"type": "submit", "node": "n-3", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "sample_ref": "term_2", "placement": "agy_cloud", "lane": "agy-lane-2"},
            # Completed dispatch frees its lane slot.
            {"type": "route", "node": "n-done", "attempt": 1, "fence": 1, "placement": "local", "lane": "lane-b"},
            {"type": "submit", "node": "n-done", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "sample_ref": "ctx_done", "placement": "lane-b"},
            {"type": "receipt", "node": "n-done", "attempt": 1, "fence": 1, "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": "ctx_done", "placement": "lane-b"},
            # Backpressure receipt + lease release + re-claim keep lane slot occupied.
            {"type": "receipt", "node": "n-2", "attempt": 1, "fence": 1, "state": "retryable_failed", "status": "backpressure", "exit_code": 20, "sample_ref": "term_1", "placement": "agy_cloud"},
            {"type": "release", "node": "n-2", "fence": 1, "reason": "lease_expired"},
            {"type": "claim", "node": "n-2", "attempt": 2, "fence": 2, "status": "claimed"},
            # unknown_submitted keeps original lane occupied even after rogue route.
            {"type": "route", "node": "n-unk", "attempt": 1, "fence": 1, "placement": "agy_cloud", "lane": "agy-lane-1"},
            {"type": "submit", "node": "n-unk", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "sample_ref": "term_u", "placement": "agy_cloud", "lane": "agy-lane-1"},
            {"type": "route", "node": "n-unk", "attempt": 1, "fence": 1, "placement": "local", "lane": "lane-b"},
            {"type": "unknown_submitted", "node": "n-unk", "attempt": 1, "fence": 1, "reason": "collect_timeout"},
            # Legacy submit without lane/placement counts in total only.
            {"type": "submit", "node": "n-legacy", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "sample_ref": "ctx_old"},
        ]
        self.assertEqual(
            workro_dispatch.count_inflight_dispatches_by_lane(events),
            {"lane-a": 1, "agy-lane-1": 2, "agy-lane-2": 1},
        )
        self.assertEqual(
            workro_dispatch.count_inflight_dispatches_by_placement(events),
            {"local": 1, "agy_cloud": 3},
        )
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events), 5)

    def test_equal_priority_lanes_alternate_as_inflight_grows(self) -> None:
        node, config, snapshot = _make_route_inputs(
            [_make_lane("lane-a", priority=1), _make_lane("lane-b", priority=1)]
        )
        inflight: dict[str, int] = {}
        chosen = []
        for _ in range(6):
            res = workro_route.route(node, config, snapshot, _NOW, inflight_by_lane=dict(inflight))
            lid = res["lane_id"]
            chosen.append(lid)
            inflight[lid] = inflight.get(lid, 0) + 1
        self.assertEqual(chosen, ["lane-a", "lane-b", "lane-a", "lane-b", "lane-a", "lane-b"])

    def test_keys_before_lane_id_still_dominate_inflight_count(self) -> None:
        # lane-a has strictly better priority (0 < 1) -> stays preferred even with more inflight.
        node, config, snapshot = _make_route_inputs(
            [_make_lane("lane-a", priority=0), _make_lane("lane-b", priority=1)]
        )
        res = workro_route.route(node, config, snapshot, _NOW, inflight_by_lane={"lane-a": 5, "lane-b": 0})
        self.assertEqual(res["lane_id"], "lane-a")

    def test_lane_cap_skip_falls_through_to_next_lane_and_records_reason(self) -> None:
        # Flat map + wrapper map + zero cap (int >= 0).
        for label, cap_doc, inflight, expected_lane in (
            ("flat_at_cap", {"lane-a": 1}, {"lane-a": 1}, "lane-b"),
            ("wrapped_at_cap", {"value": {"lane-a": 2}, "source": "ops", "trial_until": "2026-12-31"}, {"lane-a": 2}, "lane-b"),
            ("zero_cap_skips_at_zero", {"lane-a": 0}, {}, "lane-b"),
            ("below_cap_uses_first", {"lane-a": 2}, {"lane-a": 1}, "lane-a"),
        ):
            with self.subTest(case=label):
                node, config, snapshot = _make_route_inputs(
                    [_make_lane("lane-a", priority=0), _make_lane("lane-b", priority=1)],
                    limits={_LANE_CAP_KEY: cap_doc},
                )
                res = workro_route.route(node, config, snapshot, _NOW, inflight_by_lane=inflight)
                self.assertEqual(res["lane_id"], expected_lane)
                if expected_lane == "lane-b":
                    self.assertIn({"cand": "lane-a/gpt-5.4", "reason": "lane_inflight_cap"}, res["excluded"])
                else:
                    self.assertFalse(any(e["reason"] == "lane_inflight_cap" for e in res["excluded"]))

    def test_all_lanes_at_cap_blocks_with_lane_inflight_cap_exclusions(self) -> None:
        node, config, snapshot = _make_route_inputs(
            [_make_lane("lane-a", priority=0), _make_lane("lane-b", priority=1)],
            limits={_LANE_CAP_KEY: {"lane-a": 1, "lane-b": 0}},
        )
        res = workro_route.route(node, config, snapshot, _NOW, inflight_by_lane={"lane-a": 1})
        self.assertEqual(res["reason"], "no_legal_candidate")
        self.assertIn({"cand": "lane-a/gpt-5.4", "reason": "lane_inflight_cap"}, res["excluded"])
        self.assertIn({"cand": "lane-b/gpt-5.4", "reason": "lane_inflight_cap"}, res["excluded"])

    def test_absent_map_unchanged_ordering_and_empty_map_valid(self) -> None:
        # Absent map with default route() call preserves alphabetical ordering (lane-a before lane-b)
        # and does not cap higher-priority lanes regardless of inflight count.
        node, config, snapshot = _make_route_inputs(
            [_make_lane("lane-b", priority=1), _make_lane("lane-a", priority=1)]
        )
        self.assertNotIn(_LANE_CAP_KEY, config["limits"])
        res = workro_route.route(node, config, snapshot, _NOW)
        self.assertEqual(res["lane_id"], "lane-a")
        self.assertEqual(res["excluded"], [])

        # Empty map is also valid and preserves the exact same ordering.
        cfg_empty = copy.deepcopy(config)
        cfg_empty["limits"][_LANE_CAP_KEY] = {}
        res_empty = workro_route.route(node, cfg_empty, snapshot, _NOW)
        self.assertEqual(res_empty["lane_id"], "lane-a")
        self.assertEqual(res_empty["excluded"], [])

    def test_malformed_map_refused_at_load_and_route_with_named_reason(self) -> None:
        self.assertEqual(workro_route.LANE_INFLIGHT_CAP_KEY, _LANE_CAP_KEY)
        self.assertEqual(workro_dispatch.LANE_INFLIGHT_CAP_KEY, _LANE_CAP_KEY)
        bad_maps = (
            ("null", None),
            ("int", 2),
            ("bool", True),
            ("str", "lane-a"),
            ("list", ["lane-a"]),
            ("negative_cap", {"lane-a": -1}),
            ("bool_true_cap", {"lane-a": True}),
            ("bool_false_cap", {"lane-a": False}),
            ("float_cap", {"lane-a": 1.0}),
            ("str_cap", {"lane-a": "1"}),
            ("null_cap", {"lane-a": None}),
            ("list_cap", {"lane-a": [1]}),
            ("nested_entry_dict", {"lane-a": {"value": 1}}),
            ("empty_key", {"": 1}),
            ("whitespace_key", {"   ": 1}),
            ("padded_key", {" lane-a": 1}),
            ("space_in_key", {"lane a": 1}),
            ("newline_in_key", {"lane-a\n": 1}),
            ("ctrl_char_key", {"lane\x00": 1}),
            ("wrapper_scalar_value", {"value": 1}),
            ("wrapper_null_value", {"value": None}),
            ("wrapper_list_value", {"value": [1]}),
            ("wrapper_mixed_sibling", {"value": {"lane-a": 1}, "lane-b": 2}),
            ("wrapper_bad_source", {"value": {"lane-a": 1}, "source": 123}),
            ("wrapper_empty_source", {"value": {"lane-a": 1}, "source": ""}),
            ("wrapper_missing_value", {"source": "ops"}),
            ("one_bad_among_valid", {"lane-a": 0, "lane-b": -2}),
        )
        node, base_cfg, snapshot = _make_route_inputs([_make_lane("lane-a", priority=1)])
        with tempfile.TemporaryDirectory() as raw_tmp:
            cfg_dir = Path(os.path.realpath(raw_tmp))
            (cfg_dir / "routing.json").write_text(json.dumps(base_cfg["routing"]), encoding="utf-8")
            (cfg_dir / "lanes.json").write_text(json.dumps(base_cfg["lanes"]), encoding="utf-8")
            rmap = {k: v for k, v in REPLAY_READINGS_MAP.items() if k != "valid"}
            (cfg_dir / "readings-map.json").write_text(json.dumps(rmap), encoding="utf-8")

            # Valid zero cap loads cleanly via both route.load_config and dispatch._load_inflight_caps.
            valid_limits = {**base_cfg["limits"], _LANE_CAP_KEY: {"value": {"lane-a": 0}, "source": "ops"}}
            (cfg_dir / "limits.json").write_text(json.dumps(valid_limits), encoding="utf-8")
            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(cfg_dir)}):
                loaded_ok = workro_route.load_config(config_dir=cfg_dir)
                self.assertNotIn("reason", loaded_ok)
                self.assertEqual(workro_dispatch._load_all_inflight_caps(),
                                 (15, valid_limits["plane_caps"]["value"], {"lane-a": 0}, None))

                for label, bad_val in bad_maps:
                    with self.subTest(bad_map=label):
                        bad_limits = {**base_cfg["limits"], _LANE_CAP_KEY: bad_val}
                        (cfg_dir / "limits.json").write_text(json.dumps(bad_limits), encoding="utf-8")
                        loaded = workro_route.load_config(config_dir=cfg_dir)
                        self.assertEqual(loaded.get("reason"), "invalid threshold in limits.json")
                        cfg_bad = copy.deepcopy(base_cfg)
                        cfg_bad["limits"][_LANE_CAP_KEY] = bad_val
                        routed = workro_route.route(node, cfg_bad, snapshot, _NOW)
                        self.assertEqual(routed.get("reason"), "invalid threshold in limits.json")
                        self.assertEqual(
                            workro_dispatch._load_inflight_caps(),
                            (None, None, "invalid threshold in limits.json"),
                        )

    def _cloud_lane_env(self):
        node, config, snapshot = _make_route_inputs(
            [
                _make_lane("agy-cloud", priority=0, placement="agy_cloud"),
                _make_lane("lane-b", priority=1, placement="local"),
            ],
            limits={_LANE_CAP_KEY: {"agy-cloud": 1}},
        )
        legacy = {"repos": {"example/repo": {"local_only": False, "repo_class": "normal"}}}
        repo_policy = {
            "version": 1,
            "repos": {"example/repo": {"local_only": False, "repo_class": "normal"}},
            "legacy_policy": legacy,
        }
        repo_policy["sha256"] = policy_digest(repo_policy)
        node = dict(node, repo="example/repo", data={"repo_class": "normal", "task_local_only": False, "no_model_read": []})
        config = dict(config, repo_policy=repo_policy, legacy_repo_policy=legacy)
        return node, config, snapshot

    def _route_with_ledger(self, node, config, snapshot, events, node_id, *, attempt=1):
        return workro_dispatch.route_after_dispatch_failures(
            workro_route.route, dict(node, id=node_id), config, snapshot, _NOW,
            events=events, fence=1, attempt=attempt, node_id=node_id,
        )

    def test_open_route_reserves_agy_cloud_so_next_node_spills(self) -> None:
        node, config, snapshot = self._cloud_lane_env()
        events: list = []
        first = self._route_with_ledger(node, config, snapshot, events, "n-1")
        self.assertEqual(first.get("lane_id"), "agy-cloud", first)
        events.append({
            "type": "route", "node": "n-1", "attempt": 1, "fence": 1,
            "placement": first["placement"], "lane": first["lane_id"], "reason": "routed",
        })
        second = self._route_with_ledger(node, config, snapshot, events, "n-2")
        self.assertEqual(second.get("lane_id"), "lane-b", second)
        self.assertIn({"cand": "agy-cloud/gpt-5.4", "reason": "lane_inflight_cap"}, second["excluded"])
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_lane(events), {"agy-cloud": 1})
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_placement(events), {"agy_cloud": 1})
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_plane(events).get("cloud"), 1)
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events), 1)
        submitted = events + [{
            "type": "submit", "node": "n-1", "attempt": 1, "fence": 1,
            "state": "submitted", "status": "submitted", "sample_ref": "term-1",
            "placement": "agy_cloud", "lane": "agy-cloud",
        }]
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_lane(submitted), {"agy-cloud": 1})
        replaced = events + [{
            "type": "route", "node": "n-1", "attempt": 1, "fence": 1,
            "placement": "local", "lane": "lane-b", "reason": "routed",
        }]
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_lane(replaced), {"lane-b": 1})

    def test_dispatch_failure_frees_route_reservation_for_retry(self) -> None:
        node, config, snapshot = self._cloud_lane_env()
        events = [{
            "type": "route", "node": "n-1", "attempt": 1, "fence": 1,
            "placement": "agy_cloud", "lane": "agy-cloud", "reason": "routed",
        }]
        blocked = self._route_with_ledger(node, config, snapshot, events, "n-2")
        self.assertEqual(blocked.get("lane_id"), "lane-b", blocked)
        events.append({
            "type": "dispatch_failed", "node": "n-1", "attempt": 1, "fence": 1,
            "status": "pre_submit_failure", "lane": "agy-cloud",
        })
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events), 0)
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_lane(events), {})
        retry = self._route_with_ledger(node, config, snapshot, events, "n-2")
        self.assertEqual(retry.get("lane_id"), "agy-cloud", retry)
        for freeing in (
            {"type": "release", "node": "n-1", "attempt": 1, "fence": 1, "status": "released"},
            {"type": "reject", "node": "n-1", "attempt": 1, "fence": 1, "reason": "review_rework"},
            {"type": "receipt", "node": "n-1", "attempt": 1, "fence": 1, "state": "completed", "status": "completed", "exit_code": 0},
        ):
            held = [events[0], freeing]
            self.assertEqual(workro_dispatch.count_inflight_dispatches(held), 0, freeing["type"])


class LaneCapCliFlowTests(CliFlowMixin, unittest.TestCase):
    """End-to-end CLI tests for lane load sharing, cap fallthrough, and malformed map refusal."""

    def setUp(self) -> None:
        super().setUp()
        self.spec_file.write_text("# Task\nSynthetic lane cap task.\n", encoding="utf-8")
        self._configure_two_lanes(prio_a=1, prio_b=1)
        limits = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        limits["local_workers"] = {"value": [6, 8], "source": "default-unsourced"}
        limits["plane_caps"]["value"]["local"] = 8
        limits["max_inflight_dispatches"] = 6
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")

    def _configure_two_lanes(self, *, prio_a: int, prio_b: int) -> None:
        lanes = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                _make_lane("lane-a", priority=prio_a),
                _make_lane("lane-b", priority=prio_b),
            ],
        }
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")

    def _set_lane_caps(self, lane_caps) -> None:
        limits = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        if lane_caps is None:
            limits.pop(_LANE_CAP_KEY, None)
        else:
            limits[_LANE_CAP_KEY] = lane_caps
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")

    def _make_split(self, node_ids) -> list:
        return [
            {
                "id": nid,
                "type": "implement",
                "risk": "small",
                "hard_deps": [],
                "owned_files": [f"src/{nid}.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                "data": {},
            }
            for nid in node_ids
        ]

    def test_cli_equal_priority_lanes_alternate_and_release_on_report(self) -> None:
        self.intake_plan_claim(item_ref="item-alt", draft_split=self._make_split(["n-1", "n-2", "n-3", "n-4", "n-5"]))
        picked = []
        for idx, nid in enumerate(("n-1", "n-2", "n-3", "n-4"), 1):
            if idx > 1:
                ncode, nrows, _ = self.invoke("next")
                self.assertEqual((ncode, nrows[0]["node"]), (0, nid))
            rcode, rrows, _ = self.route_node(nid)
            self.assertEqual(rcode, 0, rrows)
            picked.append(rrows[0]["decision"]["lane_id"])
            runner, _ = self.make_runner(dispatch_id=f"ctx_alt_{idx}")
            dcode, drows, _ = self.invoke("dispatch", nid, "--spec-file", str(self.spec_file), runner=runner)
            self.assertEqual(dcode, 0, drows)
        self.assertEqual(picked, ["lane-a", "lane-b", "lane-a", "lane-b"])

        # Complete n-2 (on lane-b) so lane-b drops from 2 to 1 while lane-a stays at 2 -> n-5 picks lane-b.
        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_alt_2", "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "n-2", "--file", str(self.report_file))[0], 0)
        ncode, nrows, _ = self.invoke("next")
        self.assertEqual((ncode, nrows[0]["node"]), (0, "n-5"))
        rcode5, rrows5, _ = self.route_node("n-5")
        self.assertEqual(rcode5, 0, rrows5)
        self.assertEqual(rrows5[0]["decision"]["lane_id"], "lane-b")

    def test_cli_lane_cap_skips_to_next_lane_and_recovers_after_report(self) -> None:
        self._configure_two_lanes(prio_a=0, prio_b=1)
        self._set_lane_caps({"value": {"lane-a": 1}, "source": "ops"})
        self.intake_plan_claim(item_ref="item-cap", draft_split=self._make_split(["n-1", "n-2", "n-3"]))

        # n-1 routes to higher-priority lane-a and dispatches (lane-a now 1/1).
        r1, rows1, _ = self.route_node("n-1")
        self.assertEqual((r1, rows1[0]["decision"]["lane_id"]), (0, "lane-a"))
        runner1, _ = self.make_runner(dispatch_id="ctx_cap_1")
        self.assertEqual(self.invoke("dispatch", "n-1", "--spec-file", str(self.spec_file), runner=runner1)[0], 0)

        # n-2 skips lane-a (lane_inflight_cap) and falls through to lane-b.
        self.assertEqual(self.invoke("next")[0], 0)
        r2, rows2, _ = self.route_node("n-2")
        self.assertEqual(r2, 0, rows2)
        self.assertEqual(rows2[0]["decision"]["lane_id"], "lane-b")
        self.assertIn({"cand": "lane-a/gpt-5.4", "reason": "lane_inflight_cap"}, rows2[0]["decision"]["excluded"])

        # Complete n-1 -> frees lane-a slot -> n-3 routes back to lane-a.
        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_cap_1", "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "n-1", "--file", str(self.report_file))[0], 0)
        self.assertEqual(self.invoke("next")[0], 0)
        r3, rows3, _ = self.route_node("n-3")
        self.assertEqual((r3, rows3[0]["decision"]["lane_id"]), (0, "lane-a"))

    def test_cli_malformed_lane_cap_map_refused_with_zero_writes(self) -> None:
        self._set_lane_caps({"lane-a": -1})
        self.intake_plan_claim(item_ref="impl-bad-cap", owned_files=["src/app.py"])
        before = self.ledger_bytes()
        code, rows, _ = self.route_node("impl-bad-cap")
        self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, "invalid threshold in limits.json"))
        self.assertEqual(self.ledger_bytes(), before)


if __name__ == "__main__":
    unittest.main()
