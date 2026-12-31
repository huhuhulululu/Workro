"""Tests for per-lane in-flight caps and equal-priority load sharing."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import threading
import time
from typing import Optional
import unittest
from unittest.mock import Mock, patch

from tests.cli_harness import CliFlowMixin, write_synthetic_repo_policy
from tests.replay_helpers import REPLAY_READINGS_MAP
from workro import dispatch as workro_dispatch
from workro import route as workro_route
from workro.ledger import Ledger
from workro.policy import policy_digest

_DRIVER = Path(__file__).resolve().parents[1] / "bin" / "workro-run"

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
        "model_tiers": {"gpt-5.4": "L"},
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
        "remote_load": {"host": "remote-a", "state": "ok", "load_1m": 0.5, "taken_at": _NOW, "reason": None},
        "accounts": eff_accounts,
        "key_allow": [],
        "local": {"active_workers": 0, "external_procs": 2, "state": "enough"},
    }
    return node, config, snapshot


def _cloud_lane_env(*, lanes: Optional[list] = None, caps: Optional[dict] = None):
    """agy-cloud (cap 1) plus a legal local fallback, with egress allowed."""
    node, config, snapshot = _make_route_inputs(
        lanes or [
            _make_lane("agy-cloud", priority=0, placement="agy_cloud"),
            _make_lane("lane-b", priority=1, placement="local"),
        ],
        limits={_LANE_CAP_KEY: {"agy-cloud": 1} if caps is None else caps},
    )
    legacy = {"repos": {"example/repo": {"local_only": False, "repo_class": "normal"}}}
    repo_policy = {
        "version": 1,
        "repos": {"example/repo": {"local_only": False, "repo_class": "normal"}},
        "legacy_policy": legacy,
    }
    repo_policy["sha256"] = policy_digest(repo_policy)
    node = dict(node, repo="example/repo", data={"repo_class": "normal", "task_local_only": False, "no_model_read": []})
    return dict(node), dict(config, repo_policy=repo_policy, legacy_repo_policy=legacy), snapshot


def _route_node(node, config, snapshot, events, node_id, *, attempt=1, fence=1):
    return workro_dispatch.route_after_dispatch_failures(
        workro_route.route, dict(node, id=node_id), config, snapshot, _NOW,
        events=events, fence=fence, attempt=attempt, node_id=node_id,
    )


def _route_event(node_id, *, attempt=1, fence=1, lane="agy-cloud", placement="agy_cloud"):
    return {
        "type": "route", "node": node_id, "attempt": attempt, "fence": fence,
        "placement": placement, "lane": lane, "reason": "routed",
    }


def _submit_event(node_id, *, attempt=1, fence=1, lane="agy-cloud", placement="agy_cloud", sample="term-1"):
    return {
        "type": "submit", "node": node_id, "attempt": attempt, "fence": fence,
        "state": "submitted", "status": "submitted", "sample_ref": sample,
        "placement": placement, "lane": lane,
    }


def _reasons(result):
    return [item.get("reason") for item in result.get("excluded") or []]


_PRESERVED_ENV_KEYS = (
    "PATH",
    "PYTHONPATH",
    "PYTHONHOME",
    "TMPDIR",
    "TMP",
    "TEMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "SYSTEMROOT",
    "PATHEXT",
    "COMSPEC",
)


def _isolated_env(
    home_dir: Path,
    *,
    config_dir: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    base_env: Optional[dict] = None,
) -> dict[str, str]:
    src = os.environ if base_env is None else base_env
    env: dict[str, str] = {}
    for key in _PRESERVED_ENV_KEYS:
        val = src.get(key)
        if val is not None:
            env[key] = val
    env.setdefault("PATH", os.defpath)
    xdg_config = home_dir / ".config"
    env["HOME"] = str(home_dir)
    env["XDG_CONFIG_HOME"] = str(xdg_config)
    env["XDG_CACHE_HOME"] = str(home_dir / ".cache")
    env["XDG_STATE_HOME"] = str(home_dir / ".local" / "state")
    env["WORKRO_CONFIG_DIR"] = str(config_dir if config_dir is not None else (xdg_config / "workro"))
    if state_dir is not None:
        env["WORKRO_STATE_DIR"] = str(state_dir)
    return env


class LaneCapUnitTests(unittest.TestCase):
    """Unit tests for lane in-flight counting, cap parsing, skip, and load sharing."""

    def setUp(self) -> None:
        self._iso_tmp = tempfile.TemporaryDirectory(prefix="workro-lane-caps-unit-")
        self.addCleanup(self._iso_tmp.cleanup)
        iso_root = Path(os.path.realpath(self._iso_tmp.name))
        iso_home = iso_root / "home"
        iso_home.mkdir()
        iso_state = iso_root / "state"
        iso_state.mkdir()
        env_patch = patch.dict(
            os.environ,
            _isolated_env(iso_home, config_dir=iso_home / ".config" / "workro", state_dir=iso_state),
            clear=True,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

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
        # Under writer sort key (weekly<20|unk, paid, tier_excess, inflight/cap, -remaining_pct, lane_id):
        # inflight/cap beats static lane priority, while earlier keys (e.g. weekly band) still dominate inflight/cap.
        node, config, snapshot = _make_route_inputs(
            [_make_lane("lane-a", priority=0), _make_lane("lane-b", priority=1)]
        )
        res = workro_route.route(node, config, snapshot, _NOW, inflight_by_lane={"lane-a": 5, "lane-b": 0})
        self.assertEqual(res["lane_id"], "lane-b")

        # Healthy weekly (>=20%) lane still dominates an idle low-weekly (<20%) lane even with higher inflight.
        node2, config2, snapshot2 = _make_route_inputs(
            [_make_lane("lane-a", priority=1, agent="codex"), _make_lane("lane-b", priority=0, agent="grok")],
            accounts=[
                {"lane": "codex", "account": "acct-a1", "family": "openai", "group": "openai",
                 "paid": False, "state": "enough", "windows": {"5h": 80, "7d": 80},
                 "cooldown_until": None, "reset_at": None},
                {"lane": "grok", "account": "acct-b1", "family": "xai", "group": "xai",
                 "paid": False, "state": "enough", "windows": {"5h": 80, "7d": 15},
                 "cooldown_until": None, "reset_at": None},
            ],
        )
        config2["routing"]["ratings"].append({
            "id": "impl-grok", "source": "owner line", "task_type": "implement",
            "agent": "grok", "family": "xai", "group": "xai", "model": "grok-4", "effort": "high", "priority": 0,
        })
        config2["routing"]["groups"]["xai"] = ["xai"]
        config2["routing"]["group_members"]["xai"] = ["acct-b1"]
        res2 = workro_route.route(node2, config2, snapshot2, _NOW, inflight_by_lane={"lane-a": 5, "lane-b": 0})
        self.assertEqual(res2["lane_id"], "lane-a")

    def test_lane_cap_skip_falls_through_to_next_lane_and_records_reason(self) -> None:
        # Flat map + wrapper map + zero cap (int >= 0).
        for label, cap_doc, inflight, expected_lane in (
            ("flat_at_cap", {"lane-a": 1}, {"lane-a": 1}, "lane-b"),
            ("wrapped_at_cap", {"value": {"lane-a": 2}, "source": "ops", "trial_until": "2026-12-31"}, {"lane-a": 2}, "lane-b"),
            ("zero_cap_skips_at_zero", {"lane-a": 0}, {}, "lane-b"),
            ("below_cap_uses_first", {"lane-a": 2, "lane-b": 2}, {"lane-a": 1, "lane-b": 1}, "lane-a"),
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

    def test_submitted_agy_cloud_slot_spills_the_next_node(self) -> None:
        node, config, snapshot = _cloud_lane_env()
        events = [_route_event("n-1"), _submit_event("n-1")]
        second = _route_node(node, config, snapshot, events, "n-2")
        self.assertEqual(second.get("lane_id"), "lane-b", second)
        self.assertIn("lane_inflight_cap", _reasons(second))
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_lane(events), {"agy-cloud": 1})
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events), 1)

    def test_pre_submit_rejection_leaves_agy_cloud_free_for_the_next_node(self) -> None:
        node, config, snapshot = _cloud_lane_env()
        opened = [_route_event("n-1")]
        receipts = (
            {"type": "receipt", "node": "n-1", "attempt": 1, "fence": 1, "state": "before_submit_point", "status": "submit_not_started", "reason": "before_submit_point:orca_submit_timeout", "lane": "agy-cloud"},
            {"type": "receipt", "node": "n-1", "attempt": 1, "fence": 1, "state": "before_submit_point", "status": "backpressure", "reason": "before_submit_point:cursor_cloud_exec_failed", "lane": "agy-cloud"},
            {"type": "dispatch_failed", "node": "n-1", "attempt": 1, "fence": 1, "status": "pre_submit_failure", "lane": "agy-cloud", "reason": "fixture"},
        )
        for extra in receipts:
            events = [*opened, extra]
            with self.subTest(kind=extra["type"] if extra["type"] != "receipt" else extra["status"]):
                self.assertEqual(workro_dispatch.count_inflight_dispatches(events), 0)
                self.assertEqual(workro_dispatch.count_inflight_dispatches_by_lane(events), {})
                peer = _route_node(node, config, snapshot, events, "n-2")
                self.assertEqual(peer.get("lane_id"), "agy-cloud", peer)
                self.assertNotIn("lane_inflight_cap", _reasons(peer))

    def test_retry_of_a_failed_node_is_not_blocked_by_its_own_slot(self) -> None:
        node, config, snapshot = _cloud_lane_env()
        only, only_cfg, only_snap = _cloud_lane_env(lanes=[_make_lane("agy-cloud", priority=0, placement="agy_cloud")])
        # A route with no submit is not a slot, so the same node can take agy-cloud again.
        open_route = [_route_event("n-1")]
        self.assertEqual(workro_dispatch.count_inflight_dispatches(open_route), 0)
        again = _route_node(only, only_cfg, only_snap, open_route, "n-1")
        self.assertEqual(again.get("lane_id"), "agy-cloud", again)
        self.assertNotIn("lane_inflight_cap", _reasons(again))
        # A newer release does not have to match the route attempt; the route never occupied the lane.
        released = [*open_route, {"type": "release", "node": "n-1", "attempt": 2, "fence": 2, "status": "released"}]
        self.assertEqual(workro_dispatch.count_inflight_dispatches(released), 0)
        self.assertEqual(_route_node(node, config, snapshot, released, "n-2").get("lane_id"), "agy-cloud")
        # A finished submit frees the lane for this node's next attempt.
        finished = [*open_route, _submit_event("n-1"), {"type": "receipt", "node": "n-1", "attempt": 1, "fence": 1, "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": "term-1"}]
        self.assertEqual(workro_dispatch.count_inflight_dispatches(finished), 0)
        retry = _route_node(node, config, snapshot, finished, "n-1", attempt=2, fence=2)
        self.assertEqual(retry.get("lane_id"), "agy-cloud", retry)
        self.assertNotIn("lane_inflight_cap", _reasons(retry))
        # A pre-submit failure excludes that lane for this node, but not via the inflight cap.
        failed = [*open_route, {"type": "dispatch_failed", "node": "n-1", "attempt": 1, "fence": 1, "status": "pre_submit_failure", "lane": "agy-cloud", "reason": "fixture"}]
        self.assertEqual(workro_dispatch.count_inflight_dispatches(failed), 0)
        blocked = _route_node(node, config, snapshot, failed, "n-1", attempt=2, fence=2)
        self.assertEqual(blocked.get("lane_id"), "lane-b", blocked)
        self.assertNotIn("lane_inflight_cap", _reasons(blocked))
        self.assertTrue(any(str(reason).startswith("lane_excluded:") for reason in _reasons(blocked)))
        # Another node's live submit still consumes the only legal lane.
        live = [_route_event("n-2"), _submit_event("n-2", sample="term-2")]
        denied = _route_node(only, only_cfg, only_snap, live, "n-1", attempt=2, fence=2)
        self.assertIsNone(denied.get("lane_id"))
        self.assertIn("lane_inflight_cap", _reasons(denied))

    def test_batch_wave_preserves_lane_cap(self) -> None:
        for mode, interleave in (("submit", False), ("reject", False), ("submit", True), ("reject", True)):
            with self.subTest(mode=mode, interleave=interleave):
                lanes, trace, events, err, code, returned, overlaps = _run_cap_wave(mode, interleave=interleave)
                self.assertEqual(code, 1, err)
                dispatches = [(idx, nid) for idx, (kind, nid, _) in enumerate(trace) if kind == "dispatch"]
                self.assertGreaterEqual(len(dispatches), 2, trace)
                (first_dispatch, first), (_, second) = dispatches[:2]
                self.assertNotEqual(first, second)
                self.assertEqual(lanes[first], "agy-cloud", err)
                for end in range(1, len(events) + 1):
                    live = workro_dispatch.count_inflight_dispatches_by_lane(events[:end])
                    self.assertLessEqual(live.get("agy-cloud", 0), 1, events[:end])
                # The batch lock in bin/workro-run holds a writer from route through dispatch, so no
                # route ever runs while another writer sits between its route and its dispatch return.
                self.assertEqual(overlaps, [], trace)
                if interleave:
                    # Both writers race for the lock; the old check expected both routes before the first
                    # dispatch (stacking on agy-cloud). Now only the lock holder routes before it dispatches.
                    self.assertEqual(trace[:first_dispatch], [("route", first, "agy-cloud")], trace)
                    first_return = next(at for at, nid in returned if nid == first)
                    second_route = next(i for i, (kind, nid, _) in enumerate(trace) if kind == "route" and nid == second)
                    self.assertGreater(first_return, first_dispatch, trace)
                    self.assertGreaterEqual(second_route, first_return, (trace, returned))
                    if mode == "submit":
                        # The second writer sees the first submit and is rerouted off the capped lane at route time.
                        self.assertEqual(trace[second_route], ("route", second, "lane-b"), trace)
                    else:
                        self.assertEqual(trace[second_route], ("route", second, "agy-cloud"), trace)
                if mode == "submit":
                    self.assertEqual(lanes[second], "lane-b", err)
                    self.assertEqual(workro_dispatch.count_inflight_dispatches_by_lane(events), {"agy-cloud": 1})
                    cloud_submits = [ev["node"] for ev in events if ev["type"] == "submit" and ev["lane"] == "agy-cloud"]
                    self.assertEqual(cloud_submits, [first], events)
                    peer = [(kind, detail) for kind, nid, detail in trace if nid == second]
                    if peer[0] == ("route", "agy-cloud"):
                        self.assertEqual(peer, [
                            ("route", "agy-cloud"), ("dispatch", "agy-cloud"),
                            ("refused", "workro_inflight_cap"), ("route", "lane-b"), ("dispatch", "lane-b"),
                        ])
                else:
                    self.assertEqual(lanes[second], "agy-cloud", err)
                    self.assertEqual(workro_dispatch.count_inflight_dispatches(events), 0)
                    self.assertFalse(any(event.get("type") == "submit" for event in events))
                    self.assertFalse(any(kind == "refused" for kind, _, _ in trace), trace)


def _run_cap_wave(mode: str, *, interleave: bool):
    """Drive two independent batch nodes through bin/workro-run with a shared lane cap."""
    # run_path's returned dict is not the function globals; patch the real ones.
    driver = runpy.run_path(str(_DRIVER))["main"].__globals__
    tmp = tempfile.TemporaryDirectory(prefix="workro-cap-wave-")
    root = Path(os.path.realpath(tmp.name))
    home = root / "home"
    home.mkdir()
    state = root / "state"
    state.mkdir()
    (root / "limits.json").write_text(json.dumps({"local_workers": {"value": [1, 2]}}), encoding="utf-8")
    write_synthetic_repo_policy(root, "fixture")
    task = root / "task.txt"
    task.write_text("Synthetic lane cap task.\n", encoding="utf-8")
    args = ["--repo", "fixture", "--data-level", "normal", "--config-dir", str(root), "--state-dir", str(state), "--run-id", "capwave", "--base-sha", "a" * 40, "--poll-interval", "0.01", "--timeout", "2", "--scope-check-off"]
    for index, name in enumerate(("src/a.py", "src/b.py"), 1):
        spec = root / f"spec-{index}.json"
        spec.write_text(json.dumps({"task_file": "task.txt", "title": f"task {index}", "allowed_files": [name], "verify": ["true"]}), encoding="utf-8")
        args.extend(("--task-spec", str(spec)))
    node, config, snapshot = _cloud_lane_env()
    plane_caps = config["limits"]["plane_caps"]["value"]
    lane_caps = config["limits"][_LANE_CAP_KEY]
    total_cap = sum(plane_caps.values())
    events: list = []
    trace: list = []
    lanes: dict = {}
    lock = threading.Lock()
    both_ready = threading.Barrier(2, timeout=5)
    first_dispatched = threading.Event()
    open_writers: set = set()
    overlaps: list = []
    returned: list = []

    def fake_sh(cmd, env, cwd=None, timeout=None):
        sub = cmd[3] if len(cmd) > 3 and cmd[1] == "--state-dir" else ""
        nid = cmd[4] if len(cmd) > 4 and cmd[1] == "--state-dir" else ""
        if sub == "next":
            both_ready.wait()
            target = env.get("WORKRO_NEXT_NODE") or nid
            if not interleave and target == "capwave-2-impl" and not first_dispatched.wait(5):
                raise AssertionError("first writer did not reach dispatch")
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"claimable": True, "node": target, "attempt": 1}), "")
        if sub in ("intake-handover", "plan", "accept"):
            return subprocess.CompletedProcess(cmd, 0, '{"ok":true}', "")
        if sub == "route" and nid.endswith("-impl"):
            with lock:
                first_route = nid not in lanes
                if open_writers - {nid}:
                    overlaps.append((nid, sorted(open_writers - {nid})))
                open_writers.add(nid)
                snap = list(events)
            res = _route_node(node, config, snapshot, snap, nid)
            lane = res.get("lane_id")
            with lock:
                events.append(_route_event(nid, lane=lane or "", placement=res.get("placement") or ""))
                trace.append(("route", nid, lane))
                lanes[nid] = lane
                if not res.get("placement"):
                    open_writers.discard(nid)
            if interleave and first_route:
                # Give the peer writer time to contend for the batch lock; the assertions do not depend on it.
                time.sleep(0.2)
            decision = {"placement": res.get("placement"), "lane_id": lane, "excluded": res.get("excluded") or []}
            return subprocess.CompletedProcess(cmd, 0 if res.get("placement") else 1, json.dumps({"routed": bool(res.get("placement")), "decision": decision, "reason": res.get("reason")}), "")
        if sub == "dispatch" and nid.endswith("-impl"):
            try:
                return fake_dispatch(cmd, nid)
            finally:
                with lock:
                    open_writers.discard(nid)
                    returned.append((len(trace), nid))
        if sub == "collect":
            return subprocess.CompletedProcess(cmd, 0, '{"status":"completed"}', "")
        return subprocess.CompletedProcess(cmd, 0, "{}", "")

    def fake_dispatch(cmd, nid):
        with lock:
            lane = lanes.get(nid)
            trace.append(("dispatch", nid, lane))
            placement = "agy_cloud" if lane == "agy-cloud" else "local"
            if workro_dispatch._inflight_cap_exceeded(events, placement, total_cap, plane_caps, lane, lane_caps):
                rc, payload = workro_dispatch._refuse_dispatch("workro_inflight_cap")
                trace.append(("refused", nid, payload["reason"]))
                return subprocess.CompletedProcess(cmd, rc, json.dumps(payload), "")
            if mode == "submit" and lane == "agy-cloud":
                events.append(_submit_event(nid, sample=f"term-{nid}"))
            elif mode == "reject":
                events.append({"type": "receipt", "node": nid, "attempt": 1, "fence": 1, "state": "before_submit_point", "status": "backpressure", "reason": "before_submit_point:cursor_cloud_exec_failed", "lane": lane})
            first_dispatched.set()
        if mode == "reject":
            return subprocess.CompletedProcess(cmd, 1, json.dumps({"dispatched": False, "status": "backpressure", "submitted": False, "reason": "cursor_cloud_exec_failed"}), "")
        if lane == "agy-cloud":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"dispatched": True, "status": "submitted", "dispatch_id": f"term-{nid}"}), "")
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"dispatched": True, "status": "completed", "dispatch_id": f"ctx-{nid}"}), "")

    preflight = Mock(return_value=("orca", "git", str(root), "https://example.invalid/repo.git", ["true"], None, None))
    err = io.StringIO()
    try:
        wave_env = _isolated_env(home, config_dir=home / ".config" / "workro", state_dir=state)
        with patch.dict(driver, {"sh": fake_sh, "preflight": preflight}), patch.dict(os.environ, wave_env, clear=True):
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                try:
                    driver["main"](args)
                    code = 0
                except SystemExit as exc:
                    code = exc.code
        return lanes, trace, events, err.getvalue(), code, returned, overlaps
    finally:
        tmp.cleanup()


class LaneCapCliFlowTests(CliFlowMixin, unittest.TestCase):
    """End-to-end CLI tests for lane load sharing, cap fallthrough, and malformed map refusal."""

    def setUp(self) -> None:
        self._iso_tmp = tempfile.TemporaryDirectory(prefix="workro-lane-caps-cli-")
        self.addCleanup(self._iso_tmp.cleanup)
        iso_root = Path(os.path.realpath(self._iso_tmp.name))
        iso_home = iso_root / "home"
        iso_home.mkdir()
        iso_state = iso_root / "state"
        iso_state.mkdir()
        env_patch = patch.dict(
            os.environ,
            _isolated_env(iso_home, config_dir=iso_home / ".config" / "workro", state_dir=iso_state),
            clear=True,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        super().setUp()
        os.environ["WORKRO_STATE_DIR"] = str(self.state)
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

    def _commit_worktree_change(self, worktree_path: str, rel_path: str, content: str) -> str:
        wt = Path(worktree_path).resolve()
        target = wt / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self.git(wt, "add", rel_path)
        self.git(wt, "commit", "--no-gpg-sign", "-m", f"synthetic change for {rel_path}")
        return self.git(wt, "rev-parse", "HEAD")

    def test_cli_equal_priority_lanes_alternate_and_release_on_report(self) -> None:
        self.intake_plan_claim(item_ref="item-alt", draft_split=self._make_split(["n-1", "n-2", "n-3", "n-4", "n-5"]))
        picked = []
        worktrees = {}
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
            worktrees[nid] = drows[0]["worktree_path"]
        self.assertEqual(picked, ["lane-a", "lane-b", "lane-a", "lane-b"])

        # Complete n-2 (on lane-b) so lane-b drops from 2 to 1 while lane-a stays at 2 -> n-5 picks lane-b.
        self._commit_worktree_change(worktrees["n-2"], "src/n-2.py", "VALUE = 'n-2'\n")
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
        d1, drows1, _ = self.invoke("dispatch", "n-1", "--spec-file", str(self.spec_file), runner=runner1)
        self.assertEqual(d1, 0, drows1)

        # n-2 skips lane-a (lane_inflight_cap) and falls through to lane-b.
        self.assertEqual(self.invoke("next")[0], 0)
        r2, rows2, _ = self.route_node("n-2")
        self.assertEqual(r2, 0, rows2)
        self.assertEqual(rows2[0]["decision"]["lane_id"], "lane-b")
        self.assertIn({"cand": "lane-a/gpt-5.4", "reason": "lane_inflight_cap"}, rows2[0]["decision"]["excluded"])

        # Complete n-1 -> frees lane-a slot -> n-3 routes back to lane-a.
        self._commit_worktree_change(drows1[0]["worktree_path"], "src/n-1.py", "VALUE = 'n-1'\n")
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
