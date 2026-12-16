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
                    plane_caps=None, lane_caps=None, local_workers=None):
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
        config["routing"]["group_members"].setdefault(acct["group"], [])
        if acct["account"] not in config["routing"]["group_members"][acct["group"]]:
            config["routing"]["group_members"][acct["group"]].append(acct["account"])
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


class ImplementRankingAndVmFreeTests(unittest.TestCase):
    def setUp(self):
        self.docs = _load_real_configs()

    def test_agy_cloud_loaded_1_of_4_beats_idle_agy_local_0_of_3_for_normal_repo(self):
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

        # Even on a Class S node where grok-local has tier_excess=0 and higher remaining quota (95% vs 60%),
        # off-machine agy-cloud (tier_excess=2, load 1/4) still beats local lanes for a normal repo.
        small_node = _impl_node("example/repo", risk="small", est_lines=40)
        res_small = route(small_node, config, snapshot, NOW, inflight_by_lane={"agy-cloud": 1, "agy-local": 0})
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

    def test_vm_free_legal_for_grok_and_codex_implement_and_review_while_vm_pro_stays_vm_accept_only(self):
        # Constant & direct helper contracts.
        self.assertIn("vm_free", DELIVERABLE_REVIEW_PLACEMENTS)
        self.assertNotIn("vm_pro", DELIVERABLE_REVIEW_PLACEMENTS)
        self.assertIsNone(vm_placement_refusal("vm_free", "implement"))
        self.assertIsNone(vm_placement_refusal("vm_free", "review"))
        self.assertEqual(vm_placement_refusal("vm_free", "vm_accept"), "vm_accept_requires_vm_pro")
        self.assertEqual(vm_placement_refusal("vm_pro", "implement"), "vm_implement_not_supported")
        self.assertEqual(vm_placement_refusal("vm_pro", "review"), "vm_review_not_routed")
        self.assertIsNone(vm_placement_refusal("vm_pro", "vm_accept"))

        accounts = [
            make_account("acct-grok", lane="grok", family="xai", group="xai", windows={"5h": 80, "7d": 80}),
            make_account("acct-codex", lane="codex", family="openai", group="openai", windows={"5h": 80, "7d": 80}),
        ]

        # 1. grok on vm_free: legal for both implement (beats idle local even at load 1/3) and review (no Orca needed).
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
                         ("vm_free", "grok", "grok-vm-free"), grok_rev)

        # 2. codex on vm_free: legal for both implement (beats idle local even at load 1/3) and review (no Orca needed).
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
                         ("vm_free", "codex", "codex-vm-free"), codex_rev)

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
        self.assertEqual(accept_on_free["excluded"],
                         [{"cand": "grok-vm-free", "reason": "vm_accept_requires_vm_pro"}])


if __name__ == "__main__":
    unittest.main()
