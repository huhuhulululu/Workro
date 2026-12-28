"""Tests for cloud-first implement ranking and vm_free placement routing."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import unittest

from tests._helpers_route import (
    build_env,
    make_account,
    make_lane,
    make_node,
    make_rating,
    orca_remote,
    repo_policy,
    verified_writer,
)
from workro.route import (
    DELIVERABLE_REVIEW_PLACEMENTS,
    route,
    vm_placement_refusal,
)

NOW = "2026-12-09T12:00:00Z"
CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


def _load_real_configs():
    return {
        name: json.loads((CONFIG_DIR / f"{name}.json").read_text(encoding="utf-8"))
        for name in ("routing", "lanes", "limits")
    }


def _live_lane(doc_lanes, lane_id, **overrides):
    base = next(lane for lane in doc_lanes if lane["id"] == lane_id)
    row = copy.deepcopy(base)
    row["status"] = "live"
    row["key"] = "direct"
    row.update(overrides)
    return row


def _build_real_env(docs, *, lanes, accounts, ratings=None, repo_local_only=False,
                    plane_caps=None, lane_caps=None, local_workers=None, paid_accounts=None):
    eff_ratings = copy.deepcopy(docs["routing"]["ratings"] if ratings is None else ratings)
    config, snapshot = build_env(
        eff_ratings,
        copy.deepcopy(lanes),
        copy.deepcopy(accounts),
        stages=copy.deepcopy(docs["lanes"]["stages"]),
    )
    config["routing"]["agent_placement_bans"] = copy.deepcopy(docs["routing"]["agent_placement_bans"])
    config["routing"]["model_family"] = copy.deepcopy(docs["routing"]["model_family"])
    config["routing"]["groups"].update(copy.deepcopy(docs["routing"]["groups"]))
    for acct in snapshot["accounts"]:
        if acct.get("paid") is True:
            continue
        config["routing"]["group_members"].setdefault(acct["group"], [])
        if acct["account"] not in config["routing"]["group_members"][acct["group"]]:
            config["routing"]["group_members"][acct["group"]].append(acct["account"])
    if paid_accounts is not None:
        config["routing"]["paid_accounts"] = copy.deepcopy(paid_accounts)
    config["limits"] = copy.deepcopy(docs["limits"])
    if plane_caps is not None:
        config["limits"]["plane_caps"]["value"] = dict(plane_caps)
    if local_workers is not None:
        config["limits"]["local_workers"]["value"] = list(local_workers)
    elif plane_caps is not None and "local" in plane_caps:
        config["limits"]["local_workers"]["value"] = [min(2, plane_caps["local"]), plane_caps["local"]]
    if lane_caps is not None:
        config["limits"]["max_inflight_dispatches_by_lane"] = dict(lane_caps)
    repo_name = "private/repo" if repo_local_only else "example/repo"
    policy = repo_policy({
        "example/repo": {"local_only": False, "repo_class": "normal"},
        "private/repo": {"local_only": True, "repo_class": "normal"},
    })
    config["repo_policy"] = policy
    config["legacy_repo_policy"] = policy["legacy_policy"]
    return repo_name, config, snapshot


def _impl_node(repo="example/repo", *, risk="normal", est_lines=120, owned_files=None, work_kinds=None):
    node = make_node(task_type="implement", risk=risk, repo=repo, stage="build")
    node["est_lines"] = est_lines
    node["owned_files"] = list(owned_files) if owned_files is not None else ["src/app.py"]
    if work_kinds is not None:
        node["work_kinds"] = list(work_kinds)
    return node


class LoadOfAllRunsTests(unittest.TestCase):
    """The loads of all runs order candidates and exclude none."""

    def _env(self, lanes, *, task_type="implement", lane_caps=None):
        agent = {"agent": "codex", "family": "openai", "group": "openai"}
        lanes = [make_lane(lane_id, agent="codex", placement=placement, priority=priority)
                 for lane_id, placement, priority in lanes]
        config, snapshot = build_env(
            [make_rating("rating-a", task_type=task_type, model="gpt-6.2-sol", **agent)],
            lanes, [make_account("acct-a", lane="codex", family="openai", group="openai")])
        config["limits"]["local_workers"]["value"] = [1, 2]
        config["limits"]["plane_caps"]["value"] = {"cloud": 4, "remote": 4, "vm": 2, "local": 2}
        config["limits"]["max_inflight_dispatches_by_lane"] = lane_caps or {}
        config["orca_remote"] = orca_remote(agents=("codex",), repo="org-a/repo-open")
        writer = {"writer": verified_writer("xai")} if task_type == "review" else {}
        node = {**make_node(task_type=task_type, **writer), "est_lines": 40, "owned_files": ["src/app.py"]}
        return node, config, snapshot

    def _lane(self, env, **counts):
        result = route(*env, NOW, **counts)
        self.assertFalse([row for row in result["excluded"] if row["reason"].endswith("_inflight_cap")], result)
        return result["lane_id"]

    def test_the_larger_of_run_count_and_load_orders_writer_lanes(self):
        env = self._env([("lane-a", "agy_cloud", 0), ("lane-b", "agy_cloud", 1)],
                        lane_caps={"lane-a": 4, "lane-b": 4})
        for run, load, expected in (
            ({}, {}, "lane-a"),
            ({}, {"lane-a": 1}, "lane-b"),
            ({"lane-b": 2}, {"lane-a": 1}, "lane-a"),
            ({"lane-a": 1}, {"lane-b": 2}, "lane-a"),
            # The two counts are not added: 2 against 2 leaves the priority to decide.
            ({"lane-a": 1}, {"lane-a": 2, "lane-b": 2}, "lane-a"),
        ):
            with self.subTest(run=run, load=load):
                self.assertEqual(self._lane(env, inflight_by_lane=run, load_by_lane=load), expected)
        # Without lane counts of the run, its plane count still stands in for them.
        self.assertEqual(self._lane(env, inflight_by_plane={"cloud": 1}, load_by_lane={"lane-a": 2}), "lane-b")

    def test_loads_above_the_caps_leave_the_only_candidate(self):
        for task_type in ("implement", "review"):
            with self.subTest(task_type=task_type):
                env = self._env([("lane-a", "agy_cloud", 0)], task_type=task_type, lane_caps={"lane-a": 1})
                without = route(*env, NOW)
                self.assertEqual(without["lane_id"], "lane-a", without)
                self.assertEqual(route(*env, NOW, load_by_lane={"lane-a": 9}, load_by_plane={"cloud": 9}), without)

    def test_reviewer_follows_the_load_of_the_planes_then_of_the_lanes(self):
        planes = self._env([("lane-a", "remote-a", 0), ("lane-b", "agy_cloud", 0)],
                           task_type="review")
        for run, load, expected in (
            ({}, {}, "lane-a"),
            ({}, {"remote": 1}, "lane-b"),
            ({}, {"cloud": 1}, "lane-a"),
            ({"cloud": 1}, {"remote": 2}, "lane-b"),
            ({"remote": 1}, {"cloud": 2}, "lane-a"),
        ):
            with self.subTest(run=run, load=load):
                self.assertEqual(self._lane(planes, inflight_by_plane=run, load_by_plane=load), expected)
        lanes = self._env([("lane-a", "remote-a", 0), ("lane-b", "remote-a", 0)],
                          task_type="review")
        self.assertEqual(self._lane(lanes), "lane-a")
        self.assertEqual(self._lane(lanes, load_by_lane={"lane-a": 1}, load_by_plane={"remote": 1}), "lane-b")


class ImplementRankingAndVmFreeTests(unittest.TestCase):
    def setUp(self):
        self.docs = _load_real_configs()

    def test_agy_cloud_loaded_1_of_4_beats_idle_agy_local_0_of_3_for_normal_repo(self):
        """agy-cloud at load 1/4 beats idle local lanes for a normal repo.

        Updated for M3C small-fix fast lane: the small Class S node (risk small, 40 lines, 1 file)
        now intentionally picks grok-local, an eligible exact-fit bounded_fix fast lane, ahead of
        every ineligible candidate in its payment tier (gemini-4-neon has no bounded_fix). With
        grok-local at its lane cap the fast lane is ineligible and the node spills to agy-cloud
        as before.
        """
        lanes = [
            _live_lane(self.docs["lanes"]["lanes"], "agy-cloud"),
            _live_lane(self.docs["lanes"]["lanes"], "agy-local"),
            _live_lane(self.docs["lanes"]["lanes"], "grok-local"),
        ]
        accounts = [
            make_account("acct-agy", lane="agy", family="google", group="Gemini Models",
                         windows={"5h": 60, "7d": 60}),
            make_account("acct-grok", lane="grok", family="xai", group="xai",
                         windows={"5h": 95, "7d": 95}),
        ]
        _, config, snapshot = _build_real_env(
            self.docs,
            lanes=lanes,
            accounts=accounts,
            plane_caps={"cloud": 4, "remote": 3, "vm": 3, "local": 3},
            lane_caps={"agy-cloud": 4, "agy-local": 3, "grok-local": 3},
            local_workers=[2, 3],
        )

        # Normal repo, Class M/L node: agy-cloud at load 1/4 must beat idle agy-local at load 0/3.
        node = _impl_node("example/repo", risk="high", est_lines=400)
        res = route(node, config, snapshot, NOW, inflight_by_lane={"agy-cloud": 1, "agy-local": 0})
        self.assertEqual(res["lane_id"], "agy-cloud", res)
        self.assertEqual(res["placement"], "agy_cloud", res)

        # M3C: on a small Class S bounded fix, grok-local is the eligible exact-fit fast lane.
        small_node = _impl_node("example/repo", risk="small", est_lines=40)
        res_fast = route(small_node, config, snapshot, NOW, inflight_by_lane={"agy-cloud": 1, "agy-local": 0})
        self.assertEqual((res_fast["lane_id"], res_fast["placement"]), ("grok-local", "local"), res_fast)
        # With the fast lane at its lane cap, off-machine agy-cloud (load 1/4) still beats local lanes.
        res_small = route(small_node, config, snapshot, NOW,
                          inflight_by_lane={"agy-cloud": 1, "agy-local": 0, "grok-local": 3})
        self.assertEqual(res_small["lane_id"], "agy-cloud", res_small)
        self.assertEqual(res_small["placement"], "agy_cloud", res_small)

        # Local-only repo must stay local and exclude agy-cloud with local_only.
        local_only_node = _impl_node("private/repo", risk="high", est_lines=400)
        res_local = route(local_only_node, config, snapshot, NOW, inflight_by_lane={"agy-cloud": 1, "agy-local": 0})
        self.assertEqual(res_local["lane_id"], "agy-local", res_local)
        self.assertEqual(res_local["placement"], "local", res_local)
        self.assertIn({"cand": "agy-cloud/gemini-4-neon", "reason": "local_only"}, res_local["excluded"])

    def test_off_machine_capped_or_stopped_spills_implement_to_local(self):
        lanes = [
            _live_lane(self.docs["lanes"]["lanes"], "agy-cloud"),
            _live_lane(self.docs["lanes"]["lanes"], "agy-remote"),
            _live_lane(self.docs["lanes"]["lanes"], "grok-vm", id="grok-vm-free", placement="vm_free", status="stopped"),
            _live_lane(self.docs["lanes"]["lanes"], "agy-local"),
        ]
        accounts = [
            make_account("acct-agy", lane="agy", family="google", group="Gemini Models",
                         windows={"5h": 80, "7d": 80}),
            make_account("acct-grok", lane="grok", family="xai", group="xai",
                         windows={"5h": 80, "7d": 80}),
        ]
        _, config, snapshot = _build_real_env(
            self.docs,
            lanes=lanes,
            accounts=accounts,
            plane_caps={"cloud": 4, "remote": 2, "vm": 2, "local": 3},
            lane_caps={"agy-cloud": 4, "agy-remote": 2, "grok-vm-free": 2, "agy-local": 3},
            local_workers=[2, 3],
        )
        node = _impl_node("example/repo", risk="high", est_lines=400)

        # While agy-cloud still has headroom (load 1/4), it must beat idle agy-local (0/3).
        before_cap = route(node, config, snapshot, NOW, inflight_by_lane={"agy-cloud": 1, "agy-remote": 2, "agy-local": 0})
        self.assertEqual(before_cap["lane_id"], "agy-cloud", before_cap)
        self.assertEqual(before_cap["placement"], "agy_cloud", before_cap)

        # Once every off-machine lane is capped or stopped, implement spills cleanly to local.
        spilled = route(node, config, snapshot, NOW, inflight_by_lane={"agy-cloud": 4, "agy-remote": 2, "agy-local": 0})
        self.assertEqual(spilled["lane_id"], "agy-local", spilled)
        self.assertEqual(spilled["placement"], "local", spilled)
        excluded = {(row["cand"], row["reason"]) for row in spilled["excluded"]}
        self.assertIn(("agy-cloud/gemini-4-neon", "lane_inflight_cap"), excluded)
        self.assertIn(("agy-remote/gemini-4-neon", "lane_inflight_cap"), excluded)
        self.assertIn(("grok-vm-free/grok-4.7", "lane_not_live"), excluded)

        # When every off-machine lane is stopped, implement also spills to local.
        cfg_stopped = copy.deepcopy(config)
        for lane in cfg_stopped["lanes"]["lanes"]:
            if lane["placement"] != "local":
                lane["status"] = "stopped"
        spilled_stopped = route(node, cfg_stopped, snapshot, NOW)
        self.assertEqual(spilled_stopped["lane_id"], "agy-local", spilled_stopped)
        self.assertEqual(spilled_stopped["placement"], "local", spilled_stopped)
        stopped_reasons = {row["cand"].split("/")[0]: row["reason"] for row in spilled_stopped["excluded"]}
        self.assertEqual(stopped_reasons.get("agy-cloud"), "lane_not_live")
        self.assertEqual(stopped_reasons.get("agy-remote"), "lane_not_live")
        self.assertEqual(stopped_reasons.get("grok-vm-free"), "lane_not_live")

    def test_work_kind_and_rating_priority_order_implement_deterministically(self):
        # All three candidates are off-machine, equal tier (S), equal load (0/4), equal quota (80%).
        # Lane IDs sort alphabetically as agy-cloud < codex-vm-free < grok-vm-free so alphabetical
        # tie-breaking alone would pick agy-cloud or codex-vm-free rather than higher-priority grok-vm-free.
        ratings = [
            {
                "id": "implement-agy",
                "source": "owner line",
                "task_type": "implement",
                "agent": "agy",
                "family": "google",
                "group": "Gemini Models",
                "model": "gemini-4-neon",
                "effort": "high",
                "tier": "S",
                "priority": 0,
            },
            {
                "id": "implement-codex",
                "source": "owner line",
                "task_type": "implement",
                "agent": "codex",
                "family": "openai",
                "group": "openai",
                "model": "gpt-6.2-sol",
                "effort": "high",
                "tier": "S",
                "priority": 3,
                "work_kinds": ["frontend", "multi_file"],
            },
            {
                "id": "implement-grok",
                "source": "owner line",
                "task_type": "implement",
                "agent": "grok",
                "family": "xai",
                "group": "xai",
                "model": "grok-4.7",
                "effort": "high",
                "tier": "S",
                "priority": 1,
                "work_kinds": ["frontend"],
            },
        ]
        lanes = [
            _live_lane(self.docs["lanes"]["lanes"], "agy-cloud"),
            make_lane("codex-vm-free", agent="codex", placement="vm_free", priority=0),
            make_lane("grok-vm-free", agent="grok", placement="vm_free", priority=5),
        ]
        accounts = [
            make_account("acct-agy", lane="agy", family="google", group="Gemini Models",
                         windows={"5h": 80, "7d": 80}),
            make_account("acct-codex", lane="codex", family="openai", group="openai",
                         windows={"5h": 80, "7d": 80}),
            make_account("acct-grok", lane="grok", family="xai", group="xai",
                         windows={"5h": 80, "7d": 80}),
        ]
        _, config, snapshot = _build_real_env(
            self.docs,
            lanes=lanes,
            accounts=accounts,
            ratings=ratings,
            plane_caps={"cloud": 4, "remote": 4, "vm": 4, "local": 3},
            lane_caps={"agy-cloud": 4, "codex-vm-free": 4, "grok-vm-free": 4},
        )
        # 1. With work_kinds=["frontend"], matching specialists beat generalist agy-cloud (priority 0),
        #    and between matching specialists grok (priority 1) beats codex (priority 3) despite
        #    "codex-vm-free" < "grok-vm-free" alphabetically.
        wk_node = _impl_node("example/repo", risk="small", est_lines=40, work_kinds=["frontend"])
        first = route(wk_node, config, snapshot, NOW)
        self.assertEqual(first["lane_id"], "grok-vm-free", first)
        self.assertEqual(first["decided_by"]["capability_rating"], "implement-grok")

        # Input order independence (determinism).
        cfg_rev = copy.deepcopy(config)
        cfg_rev["routing"]["ratings"].reverse()
        cfg_rev["lanes"]["lanes"].reverse()
        snap_rev = copy.deepcopy(snapshot)
        snap_rev["accounts"].reverse()
        self.assertEqual(route(wk_node, cfg_rev, snap_rev, NOW)["lane_id"], "grok-vm-free")

        # Exhausting grok falls back to the second matching specialist (codex) before generalist agy.
        snap_no_grok = copy.deepcopy(snapshot)
        snap_no_grok["accounts"][2]["state"] = "exhausted"
        snap_no_grok["accounts"][2]["windows"] = {"5h": 0, "7d": 0}
        second = route(wk_node, config, snap_no_grok, NOW)
        self.assertEqual(second["lane_id"], "codex-vm-free", second)

        # Exhausting both specialists falls back to generalist agy-cloud.
        snap_no_spec = copy.deepcopy(snap_no_grok)
        snap_no_spec["accounts"][1]["state"] = "exhausted"
        snap_no_spec["accounts"][1]["windows"] = {"5h": 0, "7d": 0}
        third = route(wk_node, config, snap_no_spec, NOW)
        self.assertEqual(third["lane_id"], "agy-cloud", third)

        # 2. Without work_kinds, rating priority still orders tied candidates ahead of lane_id:
        #    give grok priority 0 and agy priority 2 -> grok-vm-free must beat agy-cloud.
        cfg_prio = copy.deepcopy(config)
        for rating in cfg_prio["routing"]["ratings"]:
            rating.pop("work_kinds", None)
            if rating["id"] == "implement-agy":
                rating["priority"] = 2
            elif rating["id"] == "implement-grok":
                rating["priority"] = 0
            elif rating["id"] == "implement-codex":
                rating["priority"] = 1
        plain_node = _impl_node("example/repo", risk="small", est_lines=40)
        res_prio = route(plain_node, cfg_prio, snapshot, NOW)
        self.assertEqual(res_prio["lane_id"], "grok-vm-free", res_prio)
        self.assertEqual(res_prio["decided_by"]["capability_rating"], "implement-grok")

        cfg_prio_rev = copy.deepcopy(cfg_prio)
        cfg_prio_rev["routing"]["ratings"].reverse()
        cfg_prio_rev["lanes"]["lanes"].reverse()
        self.assertEqual(route(plain_node, cfg_prio_rev, snap_rev, NOW)["lane_id"], "grok-vm-free")

    def test_vm_free_legal_for_grok_and_codex_implement_not_review_while_vm_pro_stays_vm_accept_only(self):
        # Constant & direct helper contracts.
        self.assertNotIn("vm_free", DELIVERABLE_REVIEW_PLACEMENTS)
        self.assertNotIn("vm_pro", DELIVERABLE_REVIEW_PLACEMENTS)
        self.assertIsNone(vm_placement_refusal("vm_free", "implement"))
        self.assertIsNone(vm_placement_refusal("vm_free", "review"))
        # vm_accept is now permitted on vm_free as well as vm_pro VM lanes.
        self.assertIsNone(vm_placement_refusal("vm_free", "vm_accept"))
        self.assertEqual(vm_placement_refusal("vm_pro", "implement"), "vm_implement_not_supported")
        self.assertEqual(vm_placement_refusal("vm_pro", "review"), "vm_review_not_routed")
        self.assertIsNone(vm_placement_refusal("vm_pro", "vm_accept"))

        accounts = [
            make_account("acct-grok", lane="grok", family="xai", group="xai", windows={"5h": 80, "7d": 80}),
            make_account("acct-codex", lane="codex", family="openai", group="openai", windows={"5h": 80, "7d": 80}),
        ]

        # 1. grok on vm_free: legal for implement (beats idle local even at load 1/3), never for review (goes to local).
        grok_lanes = [
            _live_lane(self.docs["lanes"]["lanes"], "grok-vm", id="grok-vm-free", placement="vm_free"),
            _live_lane(self.docs["lanes"]["lanes"], "grok-local"),
        ]
        _, grok_cfg, grok_snap = _build_real_env(
            self.docs,
            lanes=grok_lanes,
            accounts=accounts,
            plane_caps={"cloud": 3, "remote": 3, "vm": 3, "local": 3},
            lane_caps={"grok-vm-free": 3, "grok-local": 3},
        )
        grok_impl = route(
            _impl_node("example/repo", risk="small", est_lines=40),
            grok_cfg, grok_snap, NOW,
            inflight_by_lane={"grok-vm-free": 1, "grok-local": 0},
        )
        self.assertEqual((grok_impl["placement"], grok_impl["agent"], grok_impl["lane_id"]),
                         ("vm_free", "grok", "grok-vm-free"), grok_impl)

        grok_rev_node = make_node(task_type="review", risk="normal", repo="example/repo", stage="review")
        grok_rev_node["writer"] = verified_writer("openai")
        grok_rev = route(grok_rev_node, grok_cfg, grok_snap, NOW)
        self.assertEqual((grok_rev["placement"], grok_rev["agent"], grok_rev["lane_id"]),
                         ("local", "grok", "grok-local"), grok_rev)
        self.assertIn({"cand": "grok-vm-free/grok-4.7", "reason": "review_placement_not_deliverable"},
                      grok_rev["excluded"])

        # 2. codex on vm_free: legal for implement (beats idle local even at load 1/3), never for review (goes to local).
        codex_lanes = [
            make_lane("codex-vm-free", agent="codex", placement="vm_free", priority=0),
            make_lane("codex-local", agent="codex", placement="local", priority=3),
        ]
        _, codex_cfg, codex_snap = _build_real_env(
            self.docs,
            lanes=codex_lanes,
            accounts=accounts,
            plane_caps={"cloud": 3, "remote": 3, "vm": 3, "local": 3},
            lane_caps={"codex-vm-free": 3, "codex-local": 3},
        )
        codex_impl = route(
            _impl_node("example/repo", risk="medium", est_lines=150),
            codex_cfg, codex_snap, NOW,
            inflight_by_lane={"codex-vm-free": 1, "codex-local": 0},
        )
        self.assertEqual((codex_impl["placement"], codex_impl["agent"], codex_impl["lane_id"]),
                         ("vm_free", "codex", "codex-vm-free"), codex_impl)

        codex_rev_node = make_node(task_type="review", risk="normal", repo="example/repo", stage="review")
        codex_rev_node["writer"] = verified_writer("xai")
        codex_rev = route(codex_rev_node, codex_cfg, codex_snap, NOW)
        self.assertEqual((codex_rev["placement"], codex_rev["agent"], codex_rev["lane_id"]),
                         ("local", "codex", "codex-local"), codex_rev)
        self.assertIn({"cand": "codex-vm-free/gpt-6.2-sol", "reason": "review_placement_not_deliverable"},
                      codex_rev["excluded"])

        # 3. Local-only repo never routes to vm_free (implement or review).
        local_rev = make_node(task_type="review", risk="normal", repo="private/repo", stage="review")
        local_rev["writer"] = verified_writer("xai")
        res_local_rev = route(local_rev, codex_cfg, codex_snap, NOW)
        self.assertEqual((res_local_rev["placement"], res_local_rev["lane_id"]), ("local", "codex-local"))
        self.assertIn({"cand": "codex-vm-free/gpt-6.2-sol", "reason": "local_only"}, res_local_rev["excluded"])

        # 4. vm_pro remains vm_accept-only: refused for grok/codex implement and review, allowed for instabox-vm vm_accept.
        vm_pro_lanes = [
            _live_lane(self.docs["lanes"]["lanes"], "grok-vm"),
            make_lane("codex-vm-pro", agent="codex", placement="vm_pro", priority=0),
            _live_lane(self.docs["lanes"]["lanes"], "instabox-vm", key="none"),
            make_lane("grok-vm-free", agent="grok", placement="vm_free", priority=0),
        ]
        _, vm_pro_cfg, vm_pro_snap = _build_real_env(
            self.docs,
            lanes=vm_pro_lanes,
            accounts=accounts,
            plane_caps={"cloud": 3, "remote": 3, "vm": 3, "local": 3},
        )
        vm_pro_impl_grok = route(
            _impl_node("example/repo", risk="small", est_lines=40),
            vm_pro_cfg, vm_pro_snap, NOW,
            placement_constraint="lane:grok-vm",
        )
        self.assertEqual(vm_pro_impl_grok["reason"], "no_legal_candidate")
        self.assertIn({"cand": "grok-vm/grok-4.7", "reason": "vm_implement_not_supported"},
                      vm_pro_impl_grok["excluded"])

        vm_pro_impl_codex = route(
            _impl_node("example/repo", risk="medium", est_lines=150),
            vm_pro_cfg, vm_pro_snap, NOW,
            placement_constraint="lane:codex-vm-pro",
        )
        self.assertEqual(vm_pro_impl_codex["reason"], "no_legal_candidate")
        self.assertIn({"cand": "codex-vm-pro/gpt-6.2-sol", "reason": "vm_implement_not_supported"},
                      vm_pro_impl_codex["excluded"])

        vm_pro_rev_grok = route(
            grok_rev_node, vm_pro_cfg, vm_pro_snap, NOW,
            placement_constraint="lane:grok-vm",
        )
        self.assertEqual(vm_pro_rev_grok["reason"], "no_legal_candidate")
        self.assertIn({"cand": "grok-vm/grok-4.7", "reason": "review_placement_not_deliverable"},
                      vm_pro_rev_grok["excluded"])

        vm_pro_rev_codex = route(
            codex_rev_node, vm_pro_cfg, vm_pro_snap, NOW,
            placement_constraint="lane:codex-vm-pro",
        )
        self.assertEqual(vm_pro_rev_codex["reason"], "no_legal_candidate")
        self.assertIn({"cand": "codex-vm-pro/gpt-6.2-sol", "reason": "review_placement_not_deliverable"},
                      vm_pro_rev_codex["excluded"])

        accept_node = make_node(task_type="vm_accept", risk="normal", repo="example/repo", stage="build")
        accept_res = route(accept_node, vm_pro_cfg, {}, NOW)
        self.assertEqual((accept_res["placement"], accept_res["agent"], accept_res["lane_id"]),
                         ("vm_pro", "vm", "instabox-vm"), accept_res)
        accept_on_free = route(accept_node, vm_pro_cfg, {}, NOW, placement_constraint="lane:grok-vm-free")
        self.assertEqual(accept_on_free["reason"], "no_legal_candidate")
        # grok-vm-free is a grok agent lane rather than a VM lane, so vm_accept rejects it on lane identity.
        self.assertEqual(accept_on_free["excluded"],
                         [{"cand": "grok-vm-free", "reason": "invalid_vm_accept_lane"}])

    def test_implement_rank_key_hierarchy_levels(self):
        """Assert every level of the implement rank-key hierarchy independently.

        Rank order:
        1. payment tier (free beats paid)
        1b. small-fix preference (M3C): while an eligible exact-fit bounded_fix fast lane exists,
            candidates with tier_excess > 0 rank after it
        2. plane == "local" (off-machine beats local within the same payment tier)
        3. weekly_low_or_unk (healthy 7d beats low/unknown 7d)
        4. cand_tier_excess (closer tier fit beats over-provisioned tier)
        5. work-kind rank (matching work_kinds beats generalist)
        6. lane load ratio (less loaded beats more loaded)
        7. rating priority (lower numeric priority beats higher)
        8. rating priority of the lane (lower lane priority beats higher, ahead of remaining/tiebreakers)

        Updated for M3C small-fix fast lane: subtests 2a and 4 use a small bounded node whose
        local lane is an exact-fit bounded_fix model (grok-4.7, tier_excess 0) and whose
        off-machine lane is over-provisioned (tier_excess 1). That node now intentionally picks
        the local fast lane, so those subtests assert that first and then re-check the original
        plane ordering with the fast lane at its local plane cap (ineligible), where today's
        order still sends the task off-machine.

        Subtest 6_load's second check (work-kind above load) pits an eligible exact-fit fast lane
        (grok-4.7) against an ineligible exact fit (gemini-4-neon, no bounded_fix). The fast lane
        now intentionally ranks first for a small/normal bounded fix, so that check uses a risk
        "low" node: same effort and class as "small", but outside the small-fix preference, so
        levels 5 and 6 are compared exactly as before.
        """
        def _rating(rid, agent, family, group, model, *, tier="S", priority=0, work_kinds=None):
            row = {
                "id": rid,
                "source": "owner line",
                "task_type": "implement",
                "agent": agent,
                "family": family,
                "group": group,
                "model": model,
                "effort": "high",
                "tier": tier,
                "priority": priority,
            }
            if work_kinds is not None:
                row["work_kinds"] = list(work_kinds)
            return row

        node = _impl_node("example/repo", risk="small", est_lines=40, work_kinds=["frontend"])
        caps = {"cloud": 4, "remote": 4, "vm": 4, "local": 3}

        with self.subTest("1_paid_vs_free"):
            # Free local loses on plane, weekly band, tier_excess, work_kind, load, priority,
            # remaining quota, and lane_id, yet must still beat legal paid remote.
            ratings = [
                _rating("r-paid", "agy", "google", "Gemini Models", "gemini-4-neon",
                        tier="S", priority=0, work_kinds=["frontend"]),
                _rating("r-free", "grok", "xai", "xai", "grok-4.7",
                        tier="M", priority=5),
            ]
            lanes = [
                make_lane("a-paid-remote", agent="agy", placement="remote-a", priority=0),
                make_lane("z-free-local", agent="grok", placement="local", priority=9),
            ]
            accounts = [
                make_account("acct-agy-sub", lane="agy", family="google", group="Gemini Models",
                             state="exhausted", windows={"5h": 0, "7d": 0}),
                make_account("acct-agy-paid", lane="agy", family="google", group="Gemini Models",
                             paid=True, windows={"5h": 95, "7d": 95}),
                make_account("acct-grok-free", lane="grok", family="xai", group="xai",
                             windows={"5h": 10, "7d": 10}),
            ]
            _, cfg, snap = _build_real_env(
                self.docs, lanes=lanes, accounts=accounts, ratings=ratings,
                plane_caps=caps, lane_caps={"a-paid-remote": 4, "z-free-local": 3},
                local_workers=[2, 3],
                paid_accounts={"Gemini Models": ["acct-agy-paid"]},
            )
            res = route(node, cfg, snap, NOW, inflight_by_lane={"a-paid-remote": 0, "z-free-local": 2})
            self.assertEqual((res["lane_id"], res["placement"]), ("z-free-local", "local"), res)
            self.assertFalse(any(row["cand"].endswith("/acct-agy-paid") for row in res["excluded"]))
            # Confirm paid remote really was legal by capping free local and seeing fallback to paid.
            spilled = route(node, cfg, snap, NOW, inflight_by_lane={"a-paid-remote": 0, "z-free-local": 3})
            self.assertEqual((spilled["lane_id"], spilled["account"]), ("a-paid-remote", "acct-agy-paid"), spilled)

        with self.subTest("2a_off_machine_vs_local_within_free_tier"):
            # Free off-machine loses on weekly band, tier_excess, work_kind, load, priority,
            # remaining quota, and lane_id, yet must beat free local.
            ratings = [
                _rating("r-local", "grok", "xai", "xai", "grok-4.7",
                        tier="S", priority=0, work_kinds=["frontend"]),
                _rating("r-cloud", "agy", "google", "Gemini Models", "gemini-4-neon",
                        tier="M", priority=5),
            ]
            lanes = [
                make_lane("a-free-local", agent="grok", placement="local", priority=0),
                make_lane("z-free-cloud", agent="agy", placement="agy_cloud", priority=9),
            ]
            accounts = [
                make_account("acct-grok", lane="grok", family="xai", group="xai",
                             windows={"5h": 95, "7d": 95}),
                make_account("acct-agy", lane="agy", family="google", group="Gemini Models",
                             windows={"5h": 10, "7d": 10}),
            ]
            _, cfg, snap = _build_real_env(
                self.docs, lanes=lanes, accounts=accounts, ratings=ratings,
                plane_caps=caps, lane_caps={"a-free-local": 3, "z-free-cloud": 4},
                local_workers=[2, 3],
            )
            # M3C: the local lane is an eligible exact-fit fast lane, so it now beats the
            # over-provisioned (tier_excess 1) cloud lane.
            res_fast = route(node, cfg, snap, NOW, inflight_by_lane={"a-free-local": 0, "z-free-cloud": 3})
            self.assertEqual((res_fast["lane_id"], res_fast["placement"]), ("a-free-local", "local"), res_fast)
            self.assertEqual(res_fast["excluded"], [])
            # Fast lane at its local plane cap is ineligible: plane level 2 applies as before.
            res = route(node, cfg, snap, NOW, inflight_by_lane={"a-free-local": 0, "z-free-cloud": 3},
                        inflight_by_plane={"local": 3, "cloud": 3})
            self.assertEqual((res["lane_id"], res["placement"]), ("z-free-cloud", "agy_cloud"), res)
            self.assertEqual(res["excluded"], [])

        with self.subTest("2b_off_machine_vs_local_within_paid_tier"):
            # Within the paid tier, off-machine (vm_free) still beats paid local even when
            # paid local wins on every lower level.
            ratings = [
                _rating("r-local", "agy", "google", "Gemini Models", "gemini-4-neon",
                        tier="S", priority=0, work_kinds=["frontend"]),
                _rating("r-vm", "grok", "xai", "xai", "grok-4.7",
                        tier="M", priority=5),
            ]
            lanes = [
                make_lane("a-paid-local", agent="agy", placement="local", priority=0),
                make_lane("z-paid-vm", agent="grok", placement="vm_free", priority=9),
            ]
            accounts = [
                make_account("acct-agy-sub", lane="agy", family="google", group="Gemini Models",
                             state="exhausted", windows={"5h": 0, "7d": 0}),
                make_account("acct-agy-paid", lane="agy", family="google", group="Gemini Models",
                             paid=True, windows={"5h": 95, "7d": 95}),
                make_account("acct-grok-sub", lane="grok", family="xai", group="xai",
                             state="exhausted", windows={"5h": 0, "7d": 0}),
                make_account("acct-grok-paid", lane="grok", family="xai", group="xai",
                             paid=True, windows={"5h": 10, "7d": 10}),
            ]
            _, cfg, snap = _build_real_env(
                self.docs, lanes=lanes, accounts=accounts, ratings=ratings,
                plane_caps=caps, lane_caps={"a-paid-local": 3, "z-paid-vm": 4},
                local_workers=[2, 3],
                paid_accounts={"Gemini Models": ["acct-agy-paid"], "xai": ["acct-grok-paid"]},
            )
            res = route(node, cfg, snap, NOW, inflight_by_lane={"a-paid-local": 0, "z-paid-vm": 3})
            self.assertEqual((res["lane_id"], res["placement"]), ("z-paid-vm", "vm_free"), res)
            self.assertFalse(any(row["cand"].endswith("/acct-agy-paid") for row in res["excluded"]))

        with self.subTest("3a_weekly_band_healthy_vs_low"):
            # Same payment tier (free) and off-machine plane: healthy 7d (>=20%) beats low 7d (<20%)
            # even while losing on tier_excess, work_kind, load, priority, 5h remaining, and lane_id.
            ratings = [
                _rating("r-low", "grok", "xai", "xai", "grok-4.7",
                        tier="S", priority=0, work_kinds=["frontend"]),
                _rating("r-healthy", "agy", "google", "Gemini Models", "gemini-4-neon",
                        tier="M", priority=5),
            ]
            lanes = [
                make_lane("a-low-weekly", agent="grok", placement="vm_free", priority=0),
                make_lane("z-healthy-weekly", agent="agy", placement="agy_cloud", priority=9),
            ]
            accounts = [
                make_account("acct-grok", lane="grok", family="xai", group="xai",
                             windows={"5h": 95, "7d": 15}),
                make_account("acct-agy", lane="agy", family="google", group="Gemini Models",
                             windows={"5h": 25, "7d": 25}),
            ]
            _, cfg, snap = _build_real_env(
                self.docs, lanes=lanes, accounts=accounts, ratings=ratings,
                plane_caps=caps, lane_caps={"a-low-weekly": 4, "z-healthy-weekly": 4},
            )
            res = route(node, cfg, snap, NOW, inflight_by_lane={"a-low-weekly": 0, "z-healthy-weekly": 3})
            self.assertEqual(res["lane_id"], "z-healthy-weekly", res)
            self.assertEqual(res["excluded"], [])
            # Level 3 sits below level 2: once the healthy-weekly lane is local, the low-weekly
            # off-machine lane wins.
            local_lanes = [lanes[0], make_lane("z-healthy-weekly", agent="agy", placement="local", priority=9)]
            _, cfg_l, snap_l = _build_real_env(
                self.docs, lanes=local_lanes, accounts=accounts, ratings=ratings,
                plane_caps=caps, lane_caps={"a-low-weekly": 4, "z-healthy-weekly": 3}, local_workers=[2, 3],
            )
            res_l = route(node, cfg_l, snap_l, NOW, inflight_by_lane={"a-low-weekly": 0, "z-healthy-weekly": 0})
            self.assertEqual((res_l["lane_id"], res_l["placement"]), ("a-low-weekly", "vm_free"), res_l)

        with self.subTest("3b_weekly_band_healthy_vs_unknown"):
            # Within the paid tier (where 7d is optional), healthy 7d beats unknown 7d even while
            # losing on tier_excess, work_kind, load, priority, 5h remaining, and lane_id.
            ratings = [
                _rating("r-unk", "agy", "google", "Gemini Models", "gemini-4-neon",
                        tier="S", priority=0, work_kinds=["frontend"]),
                _rating("r-healthy", "grok", "xai", "xai", "grok-4.7",
                        tier="M", priority=5),
            ]
            lanes = [
                make_lane("a-paid-unknown", agent="agy", placement="agy_cloud", priority=0),
                make_lane("z-paid-healthy", agent="grok", placement="vm_free", priority=9),
            ]
            accounts = [
                make_account("acct-agy-sub", lane="agy", family="google", group="Gemini Models",
                             state="exhausted", windows={"5h": 0, "7d": 0}),
                make_account("acct-agy-paid", lane="agy", family="google", group="Gemini Models",
                             paid=True, windows={"5h": 95}),
                make_account("acct-grok-sub", lane="grok", family="xai", group="xai",
                             state="exhausted", windows={"5h": 0, "7d": 0}),
                make_account("acct-grok-paid", lane="grok", family="xai", group="xai",
                             paid=True, windows={"5h": 25, "7d": 25}),
            ]
            _, cfg, snap = _build_real_env(
                self.docs, lanes=lanes, accounts=accounts, ratings=ratings,
                plane_caps=caps, lane_caps={"a-paid-unknown": 4, "z-paid-healthy": 4},
                paid_accounts={"Gemini Models": ["acct-agy-paid"], "xai": ["acct-grok-paid"]},
            )
            res = route(node, cfg, snap, NOW, inflight_by_lane={"a-paid-unknown": 0, "z-paid-healthy": 3})
            self.assertEqual(res["lane_id"], "z-paid-healthy", res)
            self.assertFalse(any(row["cand"].endswith("/acct-agy-paid") for row in res["excluded"]))

        with self.subTest("4_tier_excess"):
            # Same payment tier, off-machine plane, healthy weekly: exact tier fit (tier_excess=0)
            # beats over-provisioned tier (tier_excess=1) even while losing on work_kind, load,
            # priority, remaining quota, and lane_id.
            ratings = [
                _rating("r-over", "agy", "google", "Gemini Models", "gemini-4-neon",
                        tier="M", priority=0, work_kinds=["frontend"]),
                _rating("r-exact", "grok", "xai", "xai", "grok-4.7",
                        tier="S", priority=5),
            ]
            lanes = [
                make_lane("a-over-tier", agent="agy", placement="agy_cloud", priority=0),
                make_lane("z-exact-tier", agent="grok", placement="vm_free", priority=9),
            ]
            accounts = [
                make_account("acct-agy", lane="agy", family="google", group="Gemini Models",
                             windows={"5h": 95, "7d": 95}),
                make_account("acct-grok", lane="grok", family="xai", group="xai",
                             windows={"5h": 30, "7d": 80}),
            ]
            _, cfg, snap = _build_real_env(
                self.docs, lanes=lanes, accounts=accounts, ratings=ratings,
                plane_caps=caps, lane_caps={"a-over-tier": 4, "z-exact-tier": 4},
            )
            res = route(node, cfg, snap, NOW, inflight_by_lane={"a-over-tier": 0, "z-exact-tier": 3})
            self.assertEqual(res["lane_id"], "z-exact-tier", res)
            self.assertEqual(res["excluded"], [])
            # Level 4 sits below level 2: once the exact-tier lane is local, the over-provisioned
            # off-machine lane wins.
            local_lanes = [lanes[0], make_lane("z-exact-tier", agent="grok", placement="local", priority=9)]
            _, cfg_l, snap_l = _build_real_env(
                self.docs, lanes=local_lanes, accounts=accounts, ratings=ratings,
                plane_caps=caps, lane_caps={"a-over-tier": 4, "z-exact-tier": 3}, local_workers=[2, 3],
            )
            # M3C: with free capacity the local exact-tier lane is an eligible fast lane and wins.
            res_fast = route(node, cfg_l, snap_l, NOW, inflight_by_lane={"a-over-tier": 0, "z-exact-tier": 0})
            self.assertEqual((res_fast["lane_id"], res_fast["placement"]), ("z-exact-tier", "local"), res_fast)
            # At its local plane cap the fast lane is ineligible and the original order holds.
            res_l = route(node, cfg_l, snap_l, NOW, inflight_by_lane={"a-over-tier": 0, "z-exact-tier": 0},
                          inflight_by_plane={"local": 3, "cloud": 0})
            self.assertEqual((res_l["lane_id"], res_l["placement"]), ("a-over-tier", "agy_cloud"), res_l)

        with self.subTest("5_work_kind"):
            # Same payment tier, off-machine, healthy weekly, exact tier fit: matching work_kinds
            # beats generalist even while losing on load (3/4 vs 0/4), priority, remaining, lane_id.
            ratings = [
                _rating("r-gen", "agy", "google", "Gemini Models", "gemini-4-neon",
                        tier="S", priority=0),
                _rating("r-spec", "grok", "xai", "xai", "grok-4.7",
                        tier="S", priority=5, work_kinds=["frontend"]),
            ]
            lanes = [
                make_lane("a-generalist", agent="agy", placement="agy_cloud", priority=0),
                make_lane("z-specialist", agent="grok", placement="vm_free", priority=9),
            ]
            accounts = [
                make_account("acct-agy", lane="agy", family="google", group="Gemini Models",
                             windows={"5h": 95, "7d": 95}),
                make_account("acct-grok", lane="grok", family="xai", group="xai",
                             windows={"5h": 30, "7d": 80}),
            ]
            _, cfg, snap = _build_real_env(
                self.docs, lanes=lanes, accounts=accounts, ratings=ratings,
                plane_caps=caps, lane_caps={"a-generalist": 4, "z-specialist": 4},
            )
            res = route(node, cfg, snap, NOW, inflight_by_lane={"a-generalist": 0, "z-specialist": 3})
            self.assertEqual(res["lane_id"], "z-specialist", res)
            self.assertEqual(res["excluded"], [])

        with self.subTest("6_load"):
            # Same payment tier, off-machine, healthy weekly, exact tier, matching work_kinds:
            # lower load ratio (1/4) beats higher load ratio (2/4) even with worse priority,
            # lower remaining quota, and larger lane_id.
            ratings = [
                _rating("r-heavy", "agy", "google", "Gemini Models", "gemini-4-neon",
                        tier="S", priority=0, work_kinds=["frontend"]),
                _rating("r-light", "grok", "xai", "xai", "grok-4.7",
                        tier="S", priority=5, work_kinds=["frontend"]),
            ]
            lanes = [
                make_lane("a-heavier", agent="agy", placement="agy_cloud", priority=0),
                make_lane("z-lighter", agent="grok", placement="vm_free", priority=9),
            ]
            accounts = [
                make_account("acct-agy", lane="agy", family="google", group="Gemini Models",
                             windows={"5h": 95, "7d": 95}),
                make_account("acct-grok", lane="grok", family="xai", group="xai",
                             windows={"5h": 30, "7d": 80}),
            ]
            _, cfg, snap = _build_real_env(
                self.docs, lanes=lanes, accounts=accounts, ratings=ratings,
                plane_caps=caps, lane_caps={"a-heavier": 4, "z-lighter": 4},
            )
            res = route(node, cfg, snap, NOW, inflight_by_lane={"a-heavier": 2, "z-lighter": 1})
            self.assertEqual(res["lane_id"], "z-lighter", res)
            self.assertEqual(res["excluded"], [])
            # Level 6 sits below level 5: once the lighter lane's rating is a generalist, the
            # heavier matching-work-kind lane wins.
            gen_ratings = [ratings[0], _rating("r-light", "grok", "xai", "xai", "grok-4.7", tier="S", priority=5)]
            _, cfg_g, snap_g = _build_real_env(
                self.docs, lanes=lanes, accounts=accounts, ratings=gen_ratings,
                plane_caps=caps, lane_caps={"a-heavier": 4, "z-lighter": 4},
            )
            # Risk "low" keeps the M3C small-fix preference off (see docstring).
            low_node = _impl_node("example/repo", risk="low", est_lines=40, work_kinds=["frontend"])
            res_g = route(low_node, cfg_g, snap_g, NOW, inflight_by_lane={"a-heavier": 2, "z-lighter": 1})
            self.assertEqual(res_g["lane_id"], "a-heavier", res_g)

        with self.subTest("7_priority"):
            # Same payment tier, off-machine, healthy weekly, exact tier, matching work_kinds,
            # equal load (1/4): better rating priority (0 < 2) beats worse rating priority
            # even with lower remaining quota (30% vs 95%) and larger lane_id.
            ratings = [
                _rating("r-lower-prio", "agy", "google", "Gemini Models", "gemini-4-neon",
                        tier="S", priority=2, work_kinds=["frontend"]),
                _rating("r-higher-prio", "grok", "xai", "xai", "grok-4.7",
                        tier="S", priority=0, work_kinds=["frontend"]),
            ]
            lanes = [
                make_lane("a-lower-prio", agent="agy", placement="agy_cloud", priority=0),
                make_lane("z-higher-prio", agent="grok", placement="vm_free", priority=9),
            ]
            accounts = [
                make_account("acct-agy", lane="agy", family="google", group="Gemini Models",
                             windows={"5h": 95, "7d": 95}),
                make_account("acct-grok", lane="grok", family="xai", group="xai",
                             windows={"5h": 30, "7d": 80}),
            ]
            _, cfg, snap = _build_real_env(
                self.docs, lanes=lanes, accounts=accounts, ratings=ratings,
                plane_caps=caps, lane_caps={"a-lower-prio": 4, "z-higher-prio": 4},
            )
            res = route(node, cfg, snap, NOW, inflight_by_lane={"a-lower-prio": 1, "z-higher-prio": 1})
            self.assertEqual(res["lane_id"], "z-higher-prio", res)
            self.assertEqual(res["decided_by"]["capability_rating"], "r-higher-prio")
            self.assertEqual(res["excluded"], [])

        with self.subTest("8_lane_priority"):
            # Same payment tier, off-machine, healthy weekly, exact tier, matching work_kinds,
            # equal load (1/4) and equal rating priority: better lane priority (0 < 9) beats worse
            # lane priority even with lower remaining quota (30% vs 95%) and larger lane_id.
            ratings = [
                _rating("r-agy", "agy", "google", "Gemini Models", "gemini-4-neon",
                        tier="S", priority=1, work_kinds=["frontend"]),
                _rating("r-grok", "grok", "xai", "xai", "grok-4.7",
                        tier="S", priority=1, work_kinds=["frontend"]),
            ]
            lanes = [
                make_lane("a-worse-lane-prio", agent="agy", placement="agy_cloud", priority=9),
                make_lane("z-better-lane-prio", agent="grok", placement="vm_free", priority=0),
            ]
            accounts = [
                make_account("acct-agy", lane="agy", family="google", group="Gemini Models",
                             windows={"5h": 95, "7d": 95}),
                make_account("acct-grok", lane="grok", family="xai", group="xai",
                             windows={"5h": 30, "7d": 80}),
            ]
            _, cfg, snap = _build_real_env(
                self.docs, lanes=lanes, accounts=accounts, ratings=ratings,
                plane_caps=caps, lane_caps={"a-worse-lane-prio": 4, "z-better-lane-prio": 4},
            )
            res = route(node, cfg, snap, NOW, inflight_by_lane={"a-worse-lane-prio": 1, "z-better-lane-prio": 1})
            self.assertEqual((res["lane_id"], res["placement"]), ("z-better-lane-prio", "vm_free"), res)
            self.assertEqual(res["excluded"], [])


class ExpiringWeeklyFirstRankingTests(unittest.TestCase):
    """Card 2B: expiring/weekly-first quota ordering for implement writers only."""

    def setUp(self):
        self.docs = _load_real_configs()

    def _cursor_readings_map(self):
        return {
            "valid": True,
            "lanes": {
                "cursor": {"required_windows": ["cursor_models"]},
                "grok": {"required_windows": ["5h", "7d"]},
                "codex": {"required_windows": ["5h", "7d"]},
                "claude": {"required_windows": ["5h", "7d"]},
            },
            "providers": {},
        }

    def _grok_vs_cursor_env(self, *, grok_windows, cursor_windows, grok_reset=None, cursor_reset=None,
                            grok_cap=2, cursor_cap=4):
        ratings = [
            {
                "id": "impl-cursor",
                "source": "catalog/model-info.json#composer-2.5/high",
                "task_type": "implement",
                "agent": "cursor",
                "family": "cursor",
                "group": "cursor",
                "model": "composer-2.5",
                "effort": "high",
                "tier": "S",
                "priority": 1,
            },
            {
                "id": "impl-grok",
                "source": "catalog/model-info.json#grok-4.7/high",
                "task_type": "implement",
                "agent": "grok",
                "family": "xai",
                "group": "xai",
                "model": "grok-4.7",
                "effort": "high",
                "tier": "S",
                "priority": 1,
            },
        ]
        lanes = [
            make_lane("cursor-cloud", agent="cursor", placement="cursor_cloud", priority=1),
            make_lane("grok-vm-free", agent="grok", placement="vm_free", priority=1),
        ]
        accounts = [
            make_account("acct-cursor", lane="cursor", family="cursor", group="cursor",
                         windows=cursor_windows, reset_at=cursor_reset),
            make_account("acct-grok", lane="grok", family="xai", group="xai",
                         windows=grok_windows, reset_at=grok_reset),
        ]
        _, config, snapshot = _build_real_env(
            self.docs,
            lanes=lanes,
            accounts=accounts,
            ratings=ratings,
            plane_caps={"cloud": 4, "remote": 4, "vm": grok_cap, "local": 3},
            lane_caps={"cursor-cloud": cursor_cap, "grok-vm-free": grok_cap},
        )
        config["readings_map"] = self._cursor_readings_map()
        return config, snapshot

    def test_expiring_first_key_helper_cadence_and_horizon(self):
        from datetime import datetime, timezone
        import math
        from workro.route import _expiring_first_key

        now_dt = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
        rmap = self._cursor_readings_map()

        acct_7d_soon = {"paid": False, "lane": "grok", "windows": {"5h": 80, "7d": 80}, "reset_at": "2026-12-10T12:00:00Z"}
        acct_7d_no_reset = {"paid": False, "lane": "grok", "windows": {"5h": 80, "7d": 80}, "reset_at": None}
        acct_cursor_soon = {"paid": False, "lane": "cursor", "windows": {"cursor_models": 95}, "reset_at": "2026-12-09T18:00:00Z"}
        acct_30d = {"paid": False, "lane": "cursor", "windows": {"30d": 90}, "reset_at": "2026-12-15T12:00:00Z"}
        acct_paid = {"paid": True, "lane": "openai", "windows": {"balance": 50}, "reset_at": "2026-12-09T13:00:00Z"}
        acct_past = {"paid": False, "lane": "grok", "windows": {"7d": 80}, "reset_at": "2026-12-09T11:00:00Z"}

        self.assertEqual(_expiring_first_key(acct_7d_soon, now_dt, rmap, False), (0, 86400.0))
        self.assertEqual(_expiring_first_key(acct_7d_no_reset, now_dt, rmap, False), (0, math.inf))
        self.assertEqual(_expiring_first_key(acct_cursor_soon, now_dt, rmap, False), (1, 21600.0))
        self.assertEqual(_expiring_first_key(acct_30d, now_dt, rmap, False), (1, 6 * 86400.0))
        self.assertEqual(_expiring_first_key(acct_paid, now_dt, rmap, False), (2, math.inf))
        self.assertEqual(_expiring_first_key(acct_7d_soon, now_dt, rmap, True), (2, math.inf))
        self.assertEqual(_expiring_first_key(acct_past, now_dt, rmap, False), (0, math.inf))
        # Healthy 7d always beats monthly cursor_models even when cursor resets sooner or 7d lacks reset_at.
        self.assertLess(
            _expiring_first_key(acct_7d_no_reset, now_dt, rmap, False),
            _expiring_first_key(acct_cursor_soon, now_dt, rmap, False),
        )

    def test_healthy_weekly_grok_beats_monthly_cursor_and_earlier_reset_wins_within_weekly(self):
        # cursor-cloud has higher remaining quota (95% vs 50%), earlier lane id alphabetically,
        # and even a sooner reset_at; healthy weekly grok (cadence_rank 0) must still win over
        # monthly cursor_models (cadence_rank 1) for implement.
        config, snapshot = self._grok_vs_cursor_env(
            grok_windows={"5h": 50, "7d": 50},
            cursor_windows={"cursor_models": 95},
            grok_reset="2026-12-15T12:00:00Z",
            cursor_reset="2026-12-10T12:00:00Z",
        )
        node = _impl_node("example/repo", risk="small", est_lines=60)
        res = route(node, config, snapshot, NOW)
        self.assertEqual((res["lane_id"], res["placement"], res["agent"]), ("grok-vm-free", "vm_free", "grok"), res)
        self.assertEqual(res["excluded"], [])

        # Even without reset_at on grok, healthy 7d (0, inf) beats monthly cursor (1, 24h).
        snap_no_reset = copy.deepcopy(snapshot)
        snap_no_reset["accounts"][1]["reset_at"] = None
        res_no_reset = route(node, config, snap_no_reset, NOW)
        self.assertEqual(res_no_reset["lane_id"], "grok-vm-free", res_no_reset)
        self.assertEqual(res_no_reset["excluded"], [])

        # Within two healthy weekly 7d accounts tied on priority/load, sooner future reset_at wins
        # even with lower remaining quota and larger lane_id.
        ratings = [
            {
                "id": "impl-codex",
                "source": "catalog/model-info.json#gpt-6.2-sol/medium",
                "task_type": "implement",
                "agent": "codex",
                "family": "openai",
                "group": "openai",
                "model": "gpt-6.2-sol",
                "effort": "medium",
                "tier": "S",
                "priority": 1,
            },
            {
                "id": "impl-grok",
                "source": "catalog/model-info.json#grok-4.7/high",
                "task_type": "implement",
                "agent": "grok",
                "family": "xai",
                "group": "xai",
                "model": "grok-4.7",
                "effort": "high",
                "tier": "S",
                "priority": 1,
            },
        ]
        lanes = [
            make_lane("a-codex-vm", agent="codex", placement="vm_free", priority=1),
            make_lane("z-grok-vm", agent="grok", placement="vm_free", priority=1),
        ]
        accounts = [
            make_account("acct-codex", lane="codex", family="openai", group="openai",
                         windows={"5h": 95, "7d": 95}, reset_at="2026-12-15T12:00:00Z"),
            make_account("acct-grok", lane="grok", family="xai", group="xai",
                         windows={"5h": 40, "7d": 40}, reset_at="2026-12-10T12:00:00Z"),
        ]
        _, cfg_w, snap_w = _build_real_env(
            self.docs, lanes=lanes, accounts=accounts, ratings=ratings,
            plane_caps={"cloud": 4, "remote": 4, "vm": 4, "local": 3},
            lane_caps={"a-codex-vm": 4, "z-grok-vm": 4},
        )
        cfg_w["readings_map"] = self._cursor_readings_map()
        res_w = route(node, cfg_w, snap_w, NOW)
        self.assertEqual(res_w["lane_id"], "z-grok-vm", res_w)
        self.assertEqual(res_w["excluded"], [])

    def test_low_weekly_or_busy_vm_free_overflows_cleanly_to_cursor_cloud(self):
        node = _impl_node("example/repo", risk="small", est_lines=60)

        # 1. Low weekly (<20%) grok overflows cleanly to healthy monthly cursor_cloud.
        config_low, snap_low = self._grok_vs_cursor_env(
            grok_windows={"5h": 80, "7d": 15},
            cursor_windows={"cursor_models": 90},
            grok_reset="2026-12-10T12:00:00Z",
            cursor_reset="2026-12-25T12:00:00Z",
        )
        res_low = route(node, config_low, snap_low, NOW)
        self.assertEqual((res_low["lane_id"], res_low["placement"]), ("cursor-cloud", "cursor_cloud"), res_low)

        # 2. Busy vm_free (loaded or capped) overflows cleanly to idle cursor_cloud.
        config_ok, snap_ok = self._grok_vs_cursor_env(
            grok_windows={"5h": 80, "7d": 80},
            cursor_windows={"cursor_models": 90},
            grok_reset="2026-12-10T12:00:00Z",
            cursor_reset="2026-12-25T12:00:00Z",
            grok_cap=2,
            cursor_cap=4,
        )
        res_loaded = route(node, config_ok, snap_ok, NOW, inflight_by_lane={"grok-vm-free": 1, "cursor-cloud": 0})
        self.assertEqual((res_loaded["lane_id"], res_loaded["placement"]), ("cursor-cloud", "cursor_cloud"), res_loaded)

        res_capped = route(node, config_ok, snap_ok, NOW, inflight_by_lane={"grok-vm-free": 2, "cursor-cloud": 0})
        self.assertEqual((res_capped["lane_id"], res_capped["placement"]), ("cursor-cloud", "cursor_cloud"), res_capped)
        self.assertIn({"cand": "grok-vm-free/grok-4.7", "reason": "lane_inflight_cap"}, res_capped["excluded"])

    def test_review_and_diagnose_ranking_unchanged_when_claude_lacks_reset_at(self):
        # Claude (reset_at=None, higher remaining 95%) vs Codex (imminent reset_at in 1h, remaining 60%)
        # tied on payment, plane, work_kind, weekly_band, plane_ratio, rating priority, and lane priority.
        # For implement, expiring-first would promote Codex; for review and diagnose, Claude MUST win.
        for task_type in ("review", "diagnose"):
            with self.subTest(task_type=task_type):
                ratings = [
                    {
                        "id": f"{task_type}-claude",
                        "source": "catalog/model-info.json#claude-fable-5-2/xhigh",
                        "task_type": task_type,
                        "agent": "claude",
                        "family": "anthropic",
                        "group": "anthropic",
                        "model": "claude-fable-5-2",
                        "effort": "xhigh",
                        "priority": 1,
                    },
                    {
                        "id": f"{task_type}-codex",
                        "source": "catalog/model-info.json#gpt-6.3-astra/xhigh",
                        "task_type": task_type,
                        "agent": "codex",
                        "family": "openai",
                        "group": "openai",
                        "model": "gpt-6.3-astra",
                        "effort": "xhigh",
                        "priority": 1,
                    },
                ]
                lanes = [
                    make_lane("claude-local", agent="claude", placement="local", priority=1),
                    make_lane("codex-local", agent="codex", placement="local", priority=1),
                ]
                accounts = [
                    make_account("acct-claude", lane="claude", family="anthropic", group="anthropic",
                                 windows={"5h": 95, "7d": 95}, reset_at=None),
                    make_account("acct-codex", lane="codex", family="openai", group="openai",
                                 windows={"5h": 60, "7d": 60}, reset_at="2026-12-09T13:00:00Z"),
                ]
                _, cfg, snap = _build_real_env(
                    self.docs, lanes=lanes, accounts=accounts, ratings=ratings,
                    plane_caps={"cloud": 4, "remote": 4, "vm": 2, "local": 4},
                    lane_caps={"claude-local": 4, "codex-local": 4},
                    local_workers=[2, 4],
                )
                cfg["readings_map"] = self._cursor_readings_map()
                node = make_node(task_type=task_type, risk="normal", repo="example/repo",
                                 stage=("review" if task_type == "review" else "build"))
                if task_type == "review":
                    node["writer"] = verified_writer("google")
                res = route(node, cfg, snap, NOW)
                self.assertEqual((res["agent"], res["family"], res["lane_id"]),
                                 ("claude", "anthropic", "claude-local"), res)
                self.assertEqual(res["excluded"], [])


if __name__ == "__main__":
    unittest.main()
