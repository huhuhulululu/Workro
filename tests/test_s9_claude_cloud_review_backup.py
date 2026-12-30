"""Sprint-9 s9-claude-cloud-review-backup acceptance tests (synthetic fixtures only)."""

from __future__ import annotations

from functools import partial
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import unittest
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

from tests import test_cursor_cloud, test_cursor_refusal
from tests.cli_harness import CliFlowMixin
from tests._helpers_route import account, digested_policy, lane, limits, orca_remote, rating, review_delivery_env, verified_writer
from workro import accept_policy, cursor_cloud, dispatch as workro_dispatch, exec_local, route as workro_route
from workro.ledger import Ledger
from workro.policy import policy_digest

_MODEL = "claude-fable-5-2"
_CODEX_MODEL = "gpt-6.2-sol"
_GROK_MODEL = "grok-4.7"
_CURSOR_MODEL = "composer-2.5"
_AGY_MODEL = "gemini-4-neon"
_NOW_ISO = "2026-12-17T12:00:00+00:00"
_A_KEY = "ANTHROPIC_" + "API_KEY"
_A_TOK = "ANTHROPIC_" + "AUTH_TOKEN"


def _signed_policy(repos: dict, legacy: dict) -> dict:
    doc = {"version": 1, "repos": repos, "legacy_policy": legacy}
    doc["sha256"] = policy_digest(doc)
    return doc


def _orca_remote_cfg(agents: Tuple[str, ...] = ("codex", "grok")) -> Dict[str, Any]:
    return orca_remote(agents=agents, repo="synth/repo")


def _backup_review_env(
    *,
    writer: Optional[Dict[str, Any]] = None,
    risk: str = "normal",
    priorities: Optional[Dict[str, int]] = None,
    paused_lanes: Tuple[str, ...] = (),
    include_cursor_cloud: bool = False,
    include_claude_local: bool = False,
    extra_lanes: Optional[List[Dict[str, Any]]] = None,
    extra_accounts: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    pri = {"codex": 0, "grok": 1, "claude": 3, "cursor": 1}
    if priorities:
        pri.update(priorities)
    lanes_list = [
        lane(
            "codex-remote", agent="codex", account_lane="codex", placement="remote-a",
            priority=2, key="direct", status="live",
        ),
        lane(
            "grok-remote", agent="grok", account_lane="grok", placement="remote-a",
            priority=2, key="direct", status="live",
        ),
        lane(
            "claude-cloud", agent="claude", account_lane="claude", placement="claude_cloud",
            priority=0, key="direct", status="live",
            entry="claude --cloud", submit_point="claude_cloud_dispatch_invoked",
            reject_codes=[8, 16, 64, 65, 66],
        ),
    ]
    if include_cursor_cloud:
        lanes_list.append(
            lane(
                "cursor-cloud", agent="cursor", account_lane="cursor", placement="cursor_cloud",
                priority=0, key="direct", status="live",
                entry="cursor --cloud", submit_point="cursor_cloud_dispatch_invoked",
                reject_codes=[8, 64, 65, 66],
            )
        )
    if include_claude_local:
        lanes_list.append(
            lane(
                "claude-local", agent="claude", account_lane="claude", placement="local",
                priority=3, key="direct", status="live",
            )
        )
    if extra_lanes:
        lanes_list.extend(extra_lanes)
    for ln in lanes_list:
        if ln["id"] in paused_lanes:
            ln["paused"] = True

    ratings_list = [
        rating(
            "review-codex", task_type="review", agent="codex", family="openai",
            group="openai", model=_CODEX_MODEL, effort="high", priority=pri["codex"],
        ),
        rating(
            "review-grok", task_type="review", agent="grok", family="xai",
            group="xai", model=_GROK_MODEL, effort="high", priority=pri["grok"],
        ),
        rating(
            "review-claude", task_type="review", agent="claude", family="anthropic",
            group="anthropic", model=_MODEL, effort="high", priority=pri["claude"],
        ),
    ]
    if include_cursor_cloud:
        ratings_list.append(
            rating(
                "review-cursor", task_type="review", agent="cursor", family="cursor",
                group="cursor", model=_CURSOR_MODEL, effort="high", priority=pri["cursor"],
            )
        )

    groups = {
        "openai": ["openai"],
        "xai": ["xai"],
        "anthropic": ["anthropic"],
        "google": ["google"],
        "cursor": ["cursor"],
        "Claude and GPT models": ["anthropic", "openai"],
    }
    group_members = {
        "openai": ["acct-o1"],
        "xai": ["acct-x1"],
        "anthropic": ["acct-a1", "acct-a2"] if include_claude_local else ["acct-a1"],
        "google": ["acct-g1"],
        "cursor": ["acct-c1"],
    }
    legacy = {"repos": {"synth/repo": {"local_only": False}}}
    cfg: Dict[str, Any] = {
        "routing": {
            "ratings": ratings_list,
            "groups": groups,
            "group_members": group_members,
        },
        "lanes": {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": lanes_list,
        },
        "repo_policy": digested_policy({"synth/repo": {"local_only": False}}, legacy=legacy, blank_sha=True),
        "limits": limits(
            freshness_s=300,
            local_workers=[1, 2],
            plane_caps={"local": 2, "remote": 4, "cloud": 4, "vm": 2},
            external_procs=4,
        ),
        "readings_map": {
            "lanes": {
                "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
                "grok": {"group": "xai", "required_windows": ["5h", "7d"]},
                "claude": {"group": "anthropic", "required_windows": ["5h", "7d"]},
                "cursor": {"group": "cursor", "required_windows": ["5h", "7d"]},
            },
            "providers": {},
            "valid": True,
        },
        "orca_remote": _orca_remote_cfg(("codex", "grok")),
    }

    accts = [
        account("acct-o1", lane="codex", family="openai", group="openai", windows={"5h": 80, "7d": 80}),
        account("acct-x1", lane="grok", family="xai", group="xai", windows={"5h": 80, "7d": 80}),
        account("acct-a1", lane="claude", family="anthropic", group="anthropic", windows={"5h": 80, "7d": 80}),
    ]
    if include_cursor_cloud:
        accts.append(account("acct-c1", lane="cursor", family="cursor", group="cursor", windows={"5h": 80, "7d": 80}))
    if include_claude_local:
        accts.append(account("acct-a2", lane="claude", family="anthropic", group="anthropic", windows={"5h": 80, "7d": 80}))
    if extra_accounts:
        accts.extend(extra_accounts)
    snap: Dict[str, Any] = {
        "taken_at": _NOW_ISO,
        "remote_load": {"host": "remote-a", "state": "ok", "load_1m": 0.5, "taken_at": _NOW_ISO, "reason": None},
        "accounts": accts,
        "key_allow": [],
        "local": {"state": "enough", "external_procs": 0},
    }

    node_doc: Dict[str, Any] = {
        "id": "rev-1",
        "type": "review",
        "repo": "synth/repo",
        "stages": [{"name": "review"}],
        "risk": risk,
        "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
        "writer": writer if writer is not None else verified_writer("google"),
    }
    return node_doc, cfg, snap


def _paid_account(name: str, lane_name: str) -> Dict[str, Any]:
    family, group = {"codex": ("openai", "openai"), "grok": ("xai", "xai"), "claude": ("anthropic", "anthropic")}[lane_name]
    return account(name, lane=lane_name, family=family, group=group, paid=True, windows={"5h": 80, "7d": 80})


def _set_account_state(snap: Dict[str, Any], name: str, state: str) -> None:
    for acct in snap["accounts"]:
        if acct["account"] == name:
            acct["state"] = state
            return
    raise AssertionError(f"account {name} not in fixture")


def _chosen_account(snap: Dict[str, Any], res: Dict[str, Any]) -> Dict[str, Any]:
    return next(a for a in snap["accounts"] if a["account"] == res["account"])


class ClaudeCloudReviewRoutingTests(unittest.TestCase):
    """Acceptance items 1, 2, 3, and 6 (routing surface)."""

    def test_1_ranking_backup_after_codex_and_grok_driven_by_priority(self) -> None:
        # 1a) All three available -> codex (priority 0) chosen first.
        node, cfg, snap = _backup_review_env(include_cursor_cloud=True)
        res = workro_route.route(node, cfg, snap, _NOW_ISO)
        self.assertEqual((res["lane_id"], res["placement"], res["agent"]), ("codex-remote", "remote-a", "codex"), res)
        # cursor_cloud is still excluded as review_placement_not_deliverable.
        self.assertIn(
            {"cand": f"cursor-cloud/{_CURSOR_MODEL}", "reason": "review_placement_not_deliverable"},
            res["excluded"],
        )

        # 1b) codex unavailable -> grok (priority 1) chosen before claude_cloud (priority 3).
        node2, cfg2, snap2 = _backup_review_env(paused_lanes=("codex-remote",))
        res2 = workro_route.route(node2, cfg2, snap2, _NOW_ISO)
        self.assertEqual((res2["lane_id"], res2["placement"], res2["agent"]), ("grok-remote", "remote-a", "grok"), res2)

        # 1c) grok excluded while codex available -> codex still chosen first.
        node3, cfg3, snap3 = _backup_review_env()
        res3 = workro_route.route(node3, cfg3, snap3, _NOW_ISO, excluded_lanes=("grok-remote",))
        self.assertEqual((res3["lane_id"], res3["placement"], res3["agent"]), ("codex-remote", "remote-a", "codex"), res3)

        # 1d) Both codex and grok unavailable or excluded -> claude_cloud backup chosen.
        node4, cfg4, snap4 = _backup_review_env(paused_lanes=("codex-remote",))
        res4 = workro_route.route(node4, cfg4, snap4, _NOW_ISO, excluded_lanes=("grok-remote",))
        self.assertEqual(
            (res4["lane_id"], res4["placement"], res4["agent"], res4["family"]),
            ("claude-cloud", "claude_cloud", "claude", "anthropic"),
            res4,
        )

        # 1e) Negative/invariance check: order comes from routing priority, not a hardcoded agent name.
        node5, cfg5, snap5 = _backup_review_env(priorities={"claude": 0, "codex": 2, "grok": 3})
        res5 = workro_route.route(node5, cfg5, snap5, _NOW_ISO)
        self.assertEqual(
            (res5["lane_id"], res5["placement"], res5["agent"]),
            ("claude-cloud", "claude_cloud", "claude"),
            res5,
        )

        # 1f) Under plane or lane load below capacity, higher-priority review lanes still beat claude_cloud backup.
        for label, paused, kw, expected in (
            ("grok_over_claude_with_remote_plane_load_1", ("codex-remote",), {"inflight_by_plane": {"remote": 1}}, ("grok-remote", "remote-a", "grok")),
            ("grok_over_claude_with_remote_plane_load_3", ("codex-remote",), {"inflight_by_plane": {"remote": 3}}, ("grok-remote", "remote-a", "grok")),
            ("grok_over_claude_with_grok_lane_load_1", ("codex-remote",), {"inflight_by_lane": {"grok-remote": 1}}, ("grok-remote", "remote-a", "grok")),
            ("codex_over_grok_and_claude_with_remote_load_1", (), {"inflight_by_plane": {"remote": 1}}, ("codex-remote", "remote-a", "codex")),
        ):
            with self.subTest(loaded_ranking=label):
                n_ld, c_ld, s_ld = _backup_review_env(paused_lanes=paused)
                r_ld = workro_route.route(n_ld, c_ld, s_ld, _NOW_ISO, **kw)
                self.assertEqual((r_ld["lane_id"], r_ld["placement"], r_ld["agent"]), expected, r_ld)

        # When remote plane reaches its hard cap (4), grok is excluded and claude_cloud backup is chosen.
        n_cap, c_cap, s_cap = _backup_review_env(paused_lanes=("codex-remote",))
        r_cap = workro_route.route(n_cap, c_cap, s_cap, _NOW_ISO, inflight_by_plane={"remote": 4})
        self.assertEqual((r_cap["lane_id"], r_cap["placement"], r_cap["agent"]), ("claude-cloud", "claude_cloud", "claude"), r_cap)
        self.assertIn({"cand": f"grok-remote/{_GROK_MODEL}", "reason": "plane_inflight_cap"}, r_cap["excluded"])

        # High-risk review under remote load still picks codex + grok before claude_cloud.
        n_hr, c_hr, s_hr = _backup_review_env(risk="high")
        r_hr = workro_route.route(n_hr, c_hr, s_hr, _NOW_ISO, inflight_by_plane={"remote": 1})
        self.assertEqual((r_hr["lane_id"], r_hr["second_reviewer"]["lane_id"]), ("codex-remote", "grok-remote"), r_hr)

        # Priority inversion under cloud load still honors configured priority over plane load.
        n_inv, c_inv, s_inv = _backup_review_env(priorities={"claude": 0, "codex": 2, "grok": 3})
        r_inv = workro_route.route(n_inv, c_inv, s_inv, _NOW_ISO, inflight_by_plane={"cloud": 1})
        self.assertEqual((r_inv["lane_id"], r_inv["placement"], r_inv["agent"]), ("claude-cloud", "claude_cloud", "claude"), r_inv)

        # Equal rating and lane priorities across planes still use plane load ratio to break ties.
        n_eq, c_eq, s_eq = _backup_review_env(paused_lanes=("codex-remote",), priorities={"codex": 0, "grok": 1, "claude": 1})
        for ln in c_eq["lanes"]["lanes"]:
            if ln["id"] in ("grok-remote", "claude-cloud"):
                ln["priority"] = 2
        r_eq = workro_route.route(n_eq, c_eq, s_eq, _NOW_ISO, inflight_by_plane={"remote": 1})
        self.assertEqual((r_eq["lane_id"], r_eq["placement"]), ("claude-cloud", "claude_cloud"), r_eq)

    def test_r3_finding_1_backup_waits_for_low_weekly_higher_priority_grok(self) -> None:
        # Round 2 finding 1: Codex and Grok rated before Claude. Codex paused, Grok's account is
        # still "enough" but its 7d window is low (19). Grok is a live higher-priority review lane,
        # so claude_cloud stays a backup and must not be chosen.
        node, cfg, snap = _backup_review_env(paused_lanes=("codex-remote",))
        for acct in snap["accounts"]:
            if acct["account"] == "acct-x1":
                acct["windows"] = {"5h": 80, "7d": 19}
                self.assertEqual(acct["state"], "enough")
        res = workro_route.route(node, cfg, snap, _NOW_ISO)
        self.assertEqual((res["lane_id"], res["placement"], res["agent"]), ("grok-remote", "remote-a", "grok"), res)
        self.assertNotIn("grok-remote", {row["cand"].split("/", 1)[0] for row in res["excluded"]}, res)

        # Same low weekly window with Grok excluded too: claude_cloud backup is chosen.
        node2, cfg2, snap2 = _backup_review_env(paused_lanes=("codex-remote",))
        for acct in snap2["accounts"]:
            if acct["account"] == "acct-x1":
                acct["windows"] = {"5h": 80, "7d": 19}
        res2 = workro_route.route(node2, cfg2, snap2, _NOW_ISO, excluded_lanes=("grok-remote",))
        self.assertEqual((res2["lane_id"], res2["placement"]), ("claude-cloud", "claude_cloud"), res2)

    def test_r3_finding_2_backup_excluded_keeps_base_plane_load_order(self) -> None:
        # Round 2 finding 2: with claude-cloud excluded, routing among the existing review
        # placements follows the base order, where plane load ranks ahead of priority.
        # grok-remote sits on agy_cloud, the remote plane carries 1 inflight, both lanes eligible:
        # base selects Grok on agy_cloud even though Codex has the better rating priority.
        node, cfg, snap = _backup_review_env()
        for ln in cfg["lanes"]["lanes"]:
            if ln["id"] == "grok-remote":
                ln["placement"] = "agy_cloud"
        res = workro_route.route(
            node, cfg, snap, _NOW_ISO,
            excluded_lanes=("claude-cloud",), inflight_by_plane={"remote": 1},
        )
        self.assertEqual((res["lane_id"], res["placement"], res["agent"]), ("grok-remote", "agy_cloud", "grok"), res)
        excl = {row["cand"].split("/", 1)[0] for row in res["excluded"]}
        self.assertNotIn("codex-remote", excl, res)
        self.assertNotIn("grok-remote", excl, res)

        # Without the plane load, base order falls through to rating priority and picks Codex.
        node2, cfg2, snap2 = _backup_review_env()
        for ln in cfg2["lanes"]["lanes"]:
            if ln["id"] == "grok-remote":
                ln["placement"] = "agy_cloud"
        res2 = workro_route.route(node2, cfg2, snap2, _NOW_ISO, excluded_lanes=("claude-cloud",))
        self.assertEqual((res2["lane_id"], res2["placement"]), ("codex-remote", "remote-a"), res2)

        # The backup rank applies to claude_cloud only: with it eligible again it still ranks last
        # and the Grok-on-agy_cloud choice under remote load is unchanged.
        node3, cfg3, snap3 = _backup_review_env()
        for ln in cfg3["lanes"]["lanes"]:
            if ln["id"] == "grok-remote":
                ln["placement"] = "agy_cloud"
        res3 = workro_route.route(node3, cfg3, snap3, _NOW_ISO, inflight_by_plane={"remote": 1})
        self.assertEqual((res3["lane_id"], res3["placement"]), ("grok-remote", "agy_cloud"), res3)

        # Round 4 item 3: one paid mix with claude-cloud excluded. Codex's subscription is
        # exhausted and a paid Codex account is enough; Grok's subscription is healthy. Base order
        # puts every subscription candidate before every paid one, so Grok is chosen over paid Codex
        # even though Codex has the better rating priority.
        node4, cfg4, snap4 = _backup_review_env(
            extra_accounts=[_paid_account("acct-o2", "codex")],
        )
        cfg4["routing"]["paid_accounts"] = {"openai": ["acct-o2"]}
        _set_account_state(snap4, "acct-o1", "exhausted")
        res4 = workro_route.route(node4, cfg4, snap4, _NOW_ISO, excluded_lanes=("claude-cloud",))
        self.assertEqual((res4["lane_id"], res4["account"]), ("grok-remote", "acct-x1"), res4)
        self.assertIs(_chosen_account(snap4, res4)["paid"], False, res4)

    def test_r4_item_1a_subscription_claude_cloud_before_paid_grok(self) -> None:
        # Codex paused, Grok's subscription exhausted, a paid Grok account enough, Claude's
        # subscription healthy. Grok has the better rating priority (1 vs 3), but it is paid:
        # the backup rank must not lift paid Grok over the subscription claude_cloud candidate.
        node, cfg, snap = _backup_review_env(
            paused_lanes=("codex-remote",),
            extra_accounts=[_paid_account("acct-x2", "grok")],
        )
        cfg["routing"]["paid_accounts"] = {"xai": ["acct-x2"]}
        _set_account_state(snap, "acct-x1", "exhausted")
        res = workro_route.route(node, cfg, snap, _NOW_ISO)
        self.assertEqual(
            (res["lane_id"], res["placement"], res["agent"], res["account"]),
            ("claude-cloud", "claude_cloud", "claude", "acct-a1"),
            res,
        )
        self.assertIs(_chosen_account(snap, res)["paid"], False, res)

        # Control: with claude-cloud excluded too, paid Grok is the remaining candidate.
        node2, cfg2, snap2 = _backup_review_env(
            paused_lanes=("codex-remote",),
            extra_accounts=[_paid_account("acct-x2", "grok")],
        )
        cfg2["routing"]["paid_accounts"] = {"xai": ["acct-x2"]}
        _set_account_state(snap2, "acct-x1", "exhausted")
        res2 = workro_route.route(node2, cfg2, snap2, _NOW_ISO, excluded_lanes=("claude-cloud",))
        self.assertEqual((res2["lane_id"], res2["account"]), ("grok-remote", "acct-x2"), res2)

    def test_r4_item_1b_subscription_grok_before_paid_claude_cloud(self) -> None:
        # Priorities claude 0, grok 1, codex 2; Codex paused, Claude's subscription exhausted, a
        # paid Claude account enough, Grok's subscription healthy. Claude's better priority must
        # not lift the paid claude_cloud candidate over the subscription Grok candidate.
        node, cfg, snap = _backup_review_env(
            priorities={"claude": 0, "grok": 1, "codex": 2},
            paused_lanes=("codex-remote",),
            extra_accounts=[_paid_account("acct-a3", "claude")],
        )
        cfg["routing"]["paid_accounts"] = {"anthropic": ["acct-a3"]}
        _set_account_state(snap, "acct-a1", "exhausted")
        res = workro_route.route(node, cfg, snap, _NOW_ISO)
        self.assertEqual(
            (res["lane_id"], res["placement"], res["agent"], res["account"]),
            ("grok-remote", "remote-a", "grok", "acct-x1"),
            res,
        )
        self.assertIs(_chosen_account(snap, res)["paid"], False, res)

        # Control: with Grok excluded, the paid claude_cloud backup is chosen.
        node2, cfg2, snap2 = _backup_review_env(
            priorities={"claude": 0, "grok": 1, "codex": 2},
            paused_lanes=("codex-remote",),
            extra_accounts=[_paid_account("acct-a3", "claude")],
        )
        cfg2["routing"]["paid_accounts"] = {"anthropic": ["acct-a3"]}
        _set_account_state(snap2, "acct-a1", "exhausted")
        res2 = workro_route.route(node2, cfg2, snap2, _NOW_ISO, excluded_lanes=("grok-remote",))
        self.assertEqual((res2["lane_id"], res2["account"]), ("claude-cloud", "acct-a3"), res2)

    def test_r4_item_1c_subscription_claude_cloud_before_paid_codex(self) -> None:
        # Codex variant of 1a: Grok paused, Codex's subscription exhausted, a paid Codex account
        # enough, Claude's subscription healthy -> subscription claude_cloud, not paid Codex.
        node, cfg, snap = _backup_review_env(
            paused_lanes=("grok-remote",),
            extra_accounts=[_paid_account("acct-o2", "codex")],
        )
        cfg["routing"]["paid_accounts"] = {"openai": ["acct-o2"]}
        _set_account_state(snap, "acct-o1", "exhausted")
        res = workro_route.route(node, cfg, snap, _NOW_ISO)
        self.assertEqual(
            (res["lane_id"], res["placement"], res["agent"], res["account"]),
            ("claude-cloud", "claude_cloud", "claude", "acct-a1"),
            res,
        )
        self.assertIs(_chosen_account(snap, res)["paid"], False, res)

    def test_r4_item_2_work_kinds_specialist_before_backup_rank(self) -> None:
        # Node work_kinds frontend; the Grok review rating is a frontend specialist and the Claude
        # rating is a generalist with the best priority of all. The work-kind rank ranks ahead of
        # the backup rank, so Grok is chosen even though Claude's priority is better.
        node, cfg, snap = _backup_review_env(priorities={"claude": 0, "codex": 2, "grok": 3})
        node["work_kinds"] = ["frontend"]
        for rt in cfg["routing"]["ratings"]:
            if rt["id"] == "review-grok":
                rt["work_kinds"] = ["frontend"]
        res = workro_route.route(node, cfg, snap, _NOW_ISO)
        self.assertEqual((res["lane_id"], res["placement"], res["agent"]), ("grok-remote", "remote-a", "grok"), res)

        # Control: without node work_kinds the better-priority Claude rating wins as before.
        node2, cfg2, snap2 = _backup_review_env(priorities={"claude": 0, "codex": 2, "grok": 3})
        for rt in cfg2["routing"]["ratings"]:
            if rt["id"] == "review-grok":
                rt["work_kinds"] = ["frontend"]
        res2 = workro_route.route(node2, cfg2, snap2, _NOW_ISO)
        self.assertEqual((res2["lane_id"], res2["placement"]), ("claude-cloud", "claude_cloud"), res2)

    def test_2_family_rule_never_routes_claude_cloud_for_anthropic_or_unknown_writer(self) -> None:
        cases = [
            (
                "claude_cloud_verified_anthropic",
                verified_writer("anthropic"),
                "no_legal_candidate",
                "writer_family",
            ),
            (
                "agy_claude_unverified_group",
                {"group": "Claude and GPT models"},
                "no_legal_candidate",
                "writer_family",
            ),
            (
                "claude_local_unverified_group",
                {"group": "anthropic"},
                "no_legal_candidate",
                "writer_family",
            ),
            (
                "inferred_anthropic_from_served_model",
                {"group": "google", "served_model": _MODEL},
                "no_legal_candidate",
                "writer_family",
            ),
            (
                "claimed_non_anthropic_but_inferred_anthropic_model",
                {"actual_family": "google", "model": _MODEL, "verified": True, "verified_by": "ledger"},
                "contradictory_writer_family",
                None,
            ),
            (
                "unknown_writer_family",
                {"group": "unknown-group"},
                "writer_group_unknown",
                None,
            ),
            (
                "missing_writer_dict",
                None,
                "writer_group_unknown",
                None,
            ),
        ]
        for label, writer_doc, expected_reason, expected_excl_reason in cases:
            with self.subTest(case=label):
                node, cfg, snap = _backup_review_env(
                    writer=writer_doc,
                    paused_lanes=("codex-remote", "grok-remote"),
                )
                if writer_doc is None:
                    node.pop("writer", None)
                res = workro_route.route(node, cfg, snap, _NOW_ISO)
                self.assertIsNone(res["placement"], res)
                self.assertEqual(res["reason"], expected_reason, res)
                if expected_excl_reason is not None:
                    self.assertIn(
                        {"cand": f"claude-cloud/{_MODEL}", "reason": expected_excl_reason},
                        res["excluded"],
                    )

        # Also verify scheduler-supplied review_excluded_families={"anthropic"} blocks claude_cloud.
        node_ex, cfg_ex, snap_ex = _backup_review_env(paused_lanes=("codex-remote", "grok-remote"))
        node_ex.pop("writer", None)
        res_ex = workro_route.route(
            node_ex, cfg_ex, snap_ex, _NOW_ISO, review_excluded_families=frozenset({"anthropic"}),
        )
        self.assertIsNone(res_ex["placement"], res_ex)
        self.assertEqual(res_ex["reason"], "no_legal_candidate", res_ex)
        self.assertIn({"cand": f"claude-cloud/{_MODEL}", "reason": "writer_family"}, res_ex["excluded"])

    def test_3_high_risk_two_distinct_non_writer_families_counts_claude_cloud_as_anthropic(self) -> None:
        # 3a) High risk, writer=openai, only claude_cloud + claude_local (both anthropic) -> refuses!
        node1, cfg1, snap1 = _backup_review_env(
            writer=verified_writer("openai"),
            risk="high",
            paused_lanes=("codex-remote", "grok-remote"),
            include_claude_local=True,
        )
        res1 = workro_route.route(node1, cfg1, snap1, _NOW_ISO)
        self.assertIsNone(res1["placement"], res1)
        self.assertEqual(res1["reason"], "two_reviewer_families_unavailable", res1)

        # 3b) High risk, writer=anthropic, codex-remote (openai) + claude-cloud (anthropic) -> refuses!
        node2, cfg2, snap2 = _backup_review_env(
            writer=verified_writer("anthropic"),
            risk="high",
            paused_lanes=("grok-remote",),
        )
        res2 = workro_route.route(node2, cfg2, snap2, _NOW_ISO)
        self.assertIsNone(res2["placement"], res2)
        self.assertEqual(res2["reason"], "two_reviewer_families_unavailable", res2)
        self.assertIn({"cand": f"claude-cloud/{_MODEL}", "reason": "writer_family"}, res2["excluded"])

        # 3c) High risk, writer=openai, grok-remote (xai) + claude-cloud (anthropic) -> succeeds with 2 distinct families!
        node3, cfg3, snap3 = _backup_review_env(
            writer=verified_writer("openai"),
            risk="high",
        )
        res3 = workro_route.route(node3, cfg3, snap3, _NOW_ISO)
        self.assertEqual((res3["lane_id"], res3["family"]), ("grok-remote", "xai"), res3)
        sec = res3.get("second_reviewer")
        self.assertIsNotNone(sec, res3)
        self.assertEqual((sec["lane_id"], sec["placement"], sec["family"]), ("claude-cloud", "claude_cloud", "anthropic"), sec)

        # 3d) High risk, writer=google, all three available -> codex + grok chosen ahead of claude-cloud.
        node4, cfg4, snap4 = _backup_review_env(risk="high")
        res4 = workro_route.route(node4, cfg4, snap4, _NOW_ISO)
        self.assertEqual((res4["lane_id"], res4["second_reviewer"]["lane_id"]), ("codex-remote", "grok-remote"), res4)

    def test_unmapped_cursor_lane_wins_over_local_and_a_named_environment_never_reviews(self) -> None:
        for environments, expected in (
            ({}, ("cursor-cloud", "cursor_cloud")),
            ({"other-lane": "env-fixture"}, ("cursor-cloud", "cursor_cloud")),
            ({"cursor-cloud": "env-fixture"}, ("claude-local", "local")),
            (None, ("claude-local", "local")),
        ):
            with self.subTest(environments=environments):
                node, cfg, snap = _backup_review_env(
                    paused_lanes=("codex-remote", "grok-remote", "claude-cloud"),
                    include_cursor_cloud=True, include_claude_local=True,
                )
                # The Cursor lane reviews with a Grok model, because the catalog keeps composer from reviews.
                next(r for r in cfg["routing"]["ratings"] if r["id"] == "review-cursor").update(model=_GROK_MODEL, family="xai")
                cfg["routing"]["groups"]["cursor"] = ["cursor", "xai"]
                next(acct for acct in snap["accounts"] if acct["account"] == "acct-c1")["family"] = "xai"
                cfg["cursor_environments"] = environments
                res = workro_route.route(node, cfg, snap, _NOW_ISO)
                self.assertEqual((res.get("lane_id"), res.get("placement")), expected, res)
        deliverable = workro_route._review_placement_deliverable
        self.assertFalse(deliverable({"placement": "cursor_cloud", "agent": "claude", "id": "x"}, None, {}))

    def test_6_unchanged_other_review_placements_deliverable_and_cursor_cloud_excluded(self) -> None:
        self.assertEqual(
            workro_route.DELIVERABLE_REVIEW_PLACEMENTS,
            frozenset({"local", "remote-a", "agy_cloud", "agy_native_cloud", "claude_cloud", "codex_cloud"}),
        )
        self.assertNotIn("cursor_cloud", workro_route.DELIVERABLE_REVIEW_PLACEMENTS)
        for placement, expected in (
            ("local", True),
            ("agy_cloud", True),
            ("vm_free", False),
            ("claude_cloud", True),
            ("cursor_cloud", False),
            ("vm_pro", False),
        ):
            self.assertEqual(
                workro_route._review_placement_deliverable({"placement": placement, "agent": "claude"}, None),
                expected,
                placement,
            )
        # remote-a still requires orca_config containing the agent.
        self.assertFalse(workro_route._review_placement_deliverable({"placement": "remote-a", "agent": "codex"}, None))
        # Local review path via review_delivery_env still picks agy_cloud / local unchanged.
        node_d, cfg_d, snap_d = review_delivery_env(now=_NOW_ISO, local_state="enough")
        res_d = workro_route.route(node_d, cfg_d, snap_d, _NOW_ISO)
        self.assertEqual((res_d["placement"], res_d["lane_id"]), ("agy_cloud", "agy-cloud"), res_d)


class ClaudeCloudReviewDispatchAndCollectTests(CliFlowMixin, unittest.TestCase):
    """Acceptance items 4, 5, and 6 (dispatch, collect, acceptance, and unchanged paths)."""

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(os.path.realpath(str(self.root)))
        self.config_dir = Path(os.path.realpath(str(self.config_dir)))
        self.repo_dir = Path(os.path.realpath(str(self.repo_dir)))
        self.state = os.path.realpath(self.state)
        self.fake_home = self.root / "fake_home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self._old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.fake_home)
        os.environ["WORKRO_CONFIG_DIR"] = str(self.config_dir)

        self.bare_remote = self.root / "bare_remote.git"
        self.git(self.root, "init", "--bare", "-q", str(self.bare_remote))
        self.git(self.bare_remote, "symbolic-ref", "HEAD", "refs/heads/main")
        self.git(self.repo_dir, "push", "-q", str(self.bare_remote), "HEAD:refs/heads/main")

        self.writer_branch = "workro/impl-1"
        self.receipt_sha = self._push_commit(
            self.writer_branch,
            parent_ref="refs/heads/main",
            files={"src/app.py": "def run():\n    return 42\n"},
            tag="writer",
        )
        self.captured_spec = self.root / "captured_claude_spec.json"
        self.captured_argv = self.root / "captured_claude_argv.json"
        self.captured_env = self.root / "captured_claude_env.json"
        self.fake_claude_script = self._write_fake_claude_script()
        self.fake_cursor_script = self._write_fake_cursor_script()
        self._configure_operator_files()

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._old_home
        super().tearDown()

    def _write_fake_claude_script(self) -> Path:
        script = self.root / "fake_claude_review_dispatch.py"
        script.write_text(
            "#!/usr/bin/python3\n"
            "import json, os, sys\n"
            f"spec_out = {str(self.captured_spec)!r}\n"
            f"argv_out = {str(self.captured_argv)!r}\n"
            f"env_out = {str(self.captured_env)!r}\n"
            "argv = sys.argv[1:]\n"
            "with open(argv_out, 'w', encoding='utf-8') as fh:\n"
            "    json.dump(argv, fh)\n"
            "spec_path = argv[argv.index('--spec-file') + 1]\n"
            "doc = json.load(open(spec_path, encoding='utf-8'))\n"
            "with open(spec_out, 'w', encoding='utf-8') as fh:\n"
            "    json.dump(doc, fh, ensure_ascii=False)\n"
            "with open(env_out, 'w', encoding='utf-8') as fh:\n"
            "    json.dump(sorted(os.environ.keys()), fh)\n"
            "print(json.dumps({'ok': True, 'lane': 'claude-cloud', 'dispatch_id': 'sess_rev_001', 'branch': doc['branch_out'], 'url': None}, separators=(',', ':')))\n",
            encoding="utf-8",
        )
        script.chmod(0o700)
        return script

    def _write_fake_cursor_script(self) -> Path:
        script = self.root / "fake_cursor_dispatch.sh"
        script.write_text(
            "#!/bin/sh\nset -eu\n"
            'TASK=""\n'
            'while [ "$#" -gt 0 ]; do\n'
            '  if [ "$1" = "--task" ] && [ "$#" -ge 2 ]; then TASK="$2"; shift 2\n'
            '  else shift; fi\n'
            "done\n"
            'printf "agent=bc_cur_001 branch=workro/%s url=https://cursor.example/agents/bc_cur_001\\n" "$TASK"\n',
            encoding="utf-8",
        )
        script.chmod(0o700)
        return script

    def _configure_operator_files(self, *, wait_timeout_s: float = 30.0, poll_s: float = 1.0) -> None:
        routing = {
            "ratings": [
                {
                    "id": "impl-codex", "source": "owner line", "task_type": "implement",
                    "agent": "codex", "family": "openai", "group": "openai",
                    "model": _CODEX_MODEL, "effort": "high", "priority": 0,
                },
                {
                    "id": "impl-claude", "source": "owner line", "task_type": "implement",
                    "agent": "claude", "family": "anthropic", "group": "anthropic",
                    "model": _MODEL, "effort": "high", "priority": 1,
                },
                {
                    "id": "rev-claude", "source": "owner line", "task_type": "review",
                    "agent": "claude", "family": "anthropic", "group": "anthropic",
                    "model": _MODEL, "effort": "high", "priority": 3,
                },
                {
                    "id": "rev-cursor", "source": "owner line", "task_type": "review",
                    "agent": "cursor", "family": "cursor", "group": "cursor",
                    "model": _CURSOR_MODEL, "effort": "high", "priority": 0,
                },
            ],
            "groups": {
                "openai": ["openai"],
                "anthropic": ["anthropic"],
                "cursor": ["cursor"],
            },
            "group_members": {
                "openai": ["acct-o1"],
                "anthropic": ["acct-a1"],
                "cursor": ["acct-c1"],
            },
        }
        lanes = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {
                    "id": "claude-cloud", "agent": "claude", "account_lane": "claude",
                    "placement": "claude_cloud", "priority": 0, "key": "direct", "status": "live",
                    "entry": "claude --cloud",
                    "submit_point": "claude_cloud_dispatch_invoked",
                    "reject_codes": [8, 16, 64, 65, 66],
                    "probe": "fixture probe", "source": "plan §7",
                },
                {
                    "id": "cursor-cloud", "agent": "cursor", "account_lane": "cursor",
                    "placement": "cursor_cloud", "priority": 0, "key": "direct", "status": "live",
                    "entry": "cursor --cloud",
                    "submit_point": "cursor_cloud_dispatch_invoked",
                    "reject_codes": [8, 64, 65, 66],
                    "probe": "fixture probe", "source": "plan §7",
                },
                {
                    "id": "codex-local", "agent": "codex", "account_lane": "codex",
                    "placement": "local", "priority": 2, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "dispatch accepted",
                    "reject_codes": [17],
                    "probe": "fixture probe", "source": "plan §7",
                },
            ],
        }
        key, repo_policy, cloud_lane = (self.root / name for name in ("cursor.key", "cursor-policy.json", "cursor-lanes.md"))
        key.write_bytes(b"dummy012")
        key.chmod(0o600)
        repo_policy.write_text("{}\n", encoding="utf-8")
        cloud_lane.write_text("fixture\n", encoding="utf-8")
        local_exec = {
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: self.bare_remote.as_uri()},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "claude_cloud": {
                "dispatch_script": str(self.fake_claude_script),
                "base": "main",
                "wait_timeout_s": wait_timeout_s,
                "poll_s": poll_s,
            },
            "cursor_cloud": {
                "dispatch_script": str(self.fake_cursor_script),
                "base": "main",
                "wait_timeout_s": wait_timeout_s,
                "poll_s": poll_s,
                "key_file": str(key), "repo_policy": str(repo_policy), "cloud_lane_file": str(cloud_lane),
            },
        }
        self.write_operator_configs(routing=routing, lanes=lanes, local_exec=local_exec)
        legacy = {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}}
        (self.config_dir / "legacy-policy.json").write_text(json.dumps(legacy), encoding="utf-8")
        (self.config_dir / "config.json").write_text(
            json.dumps({"legacy_repo_policy_path": "legacy-policy.json"}), encoding="utf-8"
        )
        (self.config_dir / "repo-policy.json").write_text(
            json.dumps(_signed_policy({self.REPO: {"local_only": False, "repo_class": "normal"}}, legacy)),
            encoding="utf-8",
        )

    def _push_commit(
        self,
        branch: str,
        *,
        parent_ref: str,
        files: Optional[Dict[str, bytes | str]] = None,
        mode_overrides: Optional[Dict[str, str]] = None,
        tag: str = "c",
        commit_msg: Optional[str] = None,
    ) -> str:
        work = self.root / f"work_{tag}_{os.urandom(3).hex()}"
        self.git(self.root, "clone", "-q", str(self.bare_remote), str(work))
        self.git(work, "config", "user.name", "Synth Reviewer")
        self.git(work, "config", "user.email", "synth-rev" + "@" + "example.invalid")
        self.git(work, "fetch", "-q", "origin", parent_ref)
        self.git(work, "checkout", "-q", "-B", "tmp-build", "FETCH_HEAD")
        if files:
            for rel, content in files.items():
                raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
                blob_oid = subprocess.check_output(
                    ["git", "-C", str(work), "hash-object", "-w", "--stdin"], input=raw
                ).decode("ascii").strip()
                mode = (mode_overrides or {}).get(rel, "100644")
                self.git(work, "update-index", "--add", "--cacheinfo", f"{mode},{blob_oid},{rel}")
            self.git(work, "commit", "-q", "-m", commit_msg or f"commit {tag}")
        else:
            self.git(work, "commit", "-q", "--allow-empty", "-m", commit_msg or f"empty {tag}")
        sha = self.git(work, "rev-parse", "HEAD").strip()
        self.git(work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        return sha

    def _fake_clock(self, start: float = 0.0) -> Tuple[List[float], Any, Any]:
        box = [start]
        return box, (lambda: box[0]), (lambda dt: box.__setitem__(0, box[0] + max(0.0, float(dt))))

    def _verdict_bytes(
        self, verdict: str, nonce: str, sha: str, findings: Optional[List[str]] = None
    ) -> bytes:
        lines = [f"VERDICT: {verdict}", f"NONCE: {nonce}", f"SHA: {sha}"] + (findings or [])
        return ("\n".join(lines) + "\n").encode("utf-8")

    def _setup_claimed_routed_review(
        self,
        *,
        item_ref: str = "item-s9ccr",
        writer_family: str = "openai",
        writer_model: str = _CODEX_MODEL,
        review_placement: str = "claude_cloud",
        review_lane: str = "claude-cloud",
        review_agent: str = "claude",
        review_model: str = _MODEL,
        review_family: str = "anthropic",
        review_account: str = "acct-a1",
        writer_worktree: Optional[Path] = None,
    ) -> Tuple[Ledger, int, int]:
        split = [
            {
                "id": "impl-1",
                "type": "implement",
                "risk": "small",
                "hard_deps": [],
                "owned_files": ["src/app.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                "data": {},
            },
            {
                "id": "rev-1",
                "type": "review",
                "risk": "small",
                "hard_deps": ["impl-1"],
                "review_of": "impl-1",
                "owned_files": [],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                "data": {},
            },
        ]
        self.intake_plan_claim(item_ref=item_ref, draft_split=split)
        ledger = Ledger(self.state)
        writer_agent = "codex" if writer_family == "openai" else "claude"
        writer_account = "acct-o1" if writer_family == "openai" else "acct-a1"
        writer_common = {
            "node": "impl-1",
            "graph": item_ref,
            "feature": item_ref,
            "node_type": "implement",
            "attempt": 1,
            "fence": 1,
            "placement": "local",
            "lane": "codex-local",
            "agent": writer_agent,
            "model": writer_model,
            "effort": "high",
            "account": writer_account,
            "family": writer_family,
            "repo": self.REPO,
            "sha": self.base_sha,
            "branch": self.writer_branch,
            "sample_ref": "ctx_impl1",
        }
        ledger.append_many(
            [
                {
                    **writer_common,
                    "type": "submit",
                    "status": "submitted",
                    "state": "submitted",
                    "timestamp": 1699999900.0,
                    **({"worktree_path": os.path.realpath(str(writer_worktree))} if writer_worktree is not None else {}),
                },
                {
                    **writer_common,
                    "type": "receipt",
                    "status": "completed",
                    "state": "completed",
                    "exit_code": 0,
                    "commit": self.receipt_sha,
                    "timestamp": 1699999950.0,
                },
            ]
        )
        code_n, rows_n, _ = self.invoke("next")
        self.assertEqual((code_n, rows_n[0]["node"]), (0, "rev-1"), rows_n)
        rev_fence, rev_attempt = rows_n[0]["fence"], rows_n[0]["attempt"]
        ledger.append(
            {
                "type": "route",
                "node": "rev-1",
                "attempt": rev_attempt,
                "fence": rev_fence,
                "lane": review_lane,
                "placement": review_placement,
                "agent": review_agent,
                "model": review_model,
                "effort": "high",
                "account": review_account,
                "family": review_family,
            }
        )
        return ledger, rev_attempt, rev_fence

    def _dispatch_claude_review_via_cli(
        self, *, now: float = 1700000000.0
    ) -> Tuple[int, Dict[str, Any], Dict[str, Any]]:
        self.spec_file.write_text("FREE_TEXT_MUST_NOT_LEAK_INTO_CLOUD_REVIEW\n", encoding="utf-8")
        orig = cursor_cloud.execute_cursor_cloud_review
        with patch.dict(os.environ, {_A_KEY: "sk-synth-scrub", _A_TOK: "tok-synth-scrub"}), patch.object(
            cursor_cloud,
            "execute_cursor_cloud_review",
            wraps=lambda *a, **kw: orig(*a, **{**kw, "now": now}),
        ) as spy_exec:
            code, rows, _ = self.invoke("dispatch", "rev-1", "--spec-file", str(self.spec_file))
        self.assertGreaterEqual(spy_exec.call_count, 1)
        ledger = Ledger(self.state)
        sub = [ev for ev in ledger.read_events() if ev.get("node") == "rev-1" and ev.get("type") == "submit"]
        return code, rows[0], (sub[-1] if sub else {})

    def test_claude_review_sends_targeted_testing_requirement_once(self) -> None:
        self._setup_claimed_routed_review(item_ref="item-review")
        code, disp, _ = self._dispatch_claude_review_via_cli()
        self.assertEqual((code, disp["status"]), (0, "submitted"), disp)
        prompt = json.loads(self.captured_spec.read_text(encoding="utf-8"))["goal"]
        targeted = (
            "Do not rerun the full suite; run only targeted commands "
            "needed to reproduce or rule out a specific finding. "
            "The form of a commit message (order of trailer lines, blank lines between them, lines a tool adds by itself) is at most a note and never a reason to reject, "
            "even if the task text or the original goal has a rule about it. A secret or a private name in a commit message is still a reason to reject."
        )
        ci = "The hosted CI runs the full suite."
        self.assertEqual(prompt.count(targeted), 1)
        self.assertEqual(prompt.count(ci), 1)
        self.assertTrue(prompt.endswith(f"\n6. {targeted} {ci}\n"))

    def test_4_dispatch_through_execute_cursor_cloud_review_readonly_prompt_order_and_pre_submit_check(self) -> None:
        ledger, _, _ = self._setup_claimed_routed_review(item_ref="item-disp")
        code, disp, sub = self._dispatch_claude_review_via_cli(now=1700000000.0)
        self.assertEqual((code, disp["dispatched"], disp["status"]), (0, True, "submitted"), disp)

        # Verify claude-cloud dispatch script argv & scrubbed env.
        argv = json.loads(self.captured_argv.read_text(encoding="utf-8"))
        self.assertEqual(argv[0], "--spec-file")
        self.assertEqual(argv[2:], ["--lane", "claude-cloud"])
        env_keys = json.loads(self.captured_env.read_text(encoding="utf-8"))
        self.assertFalse(any(k.upper().startswith("ANTHROPIC_") for k in env_keys), env_keys)

        # Verify JSON spec document has readonly review prompt, receipt_sha base, and only verdict file writable.
        spec_doc = json.loads(self.captured_spec.read_text(encoding="utf-8"))
        nonce = sub["review_nonce"]
        expected_branch = cursor_cloud.review_branch_name("rev-1", nonce)
        self.assertEqual(spec_doc["agent"], "claude")
        self.assertEqual(spec_doc["repo"], self.REPO)
        self.assertEqual(spec_doc["model"], _MODEL)
        self.assertEqual(spec_doc["base"], self.receipt_sha)
        self.assertEqual(spec_doc["branch_out"], expected_branch)
        self.assertEqual(spec_doc["write"], [cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE])
        expected_prompt = cursor_cloud.compose_cloud_review_prompt(
            repo=self.REPO,
            base=self.base_sha,
            branch_to_review=self.writer_branch,
            receipt_sha=self.receipt_sha,
            nonce=nonce,
            verdict_file=cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE,
        )
        self.assertEqual(spec_doc["goal"], expected_prompt)
        self.assertNotIn("FREE_TEXT_MUST_NOT_LEAK_INTO_CLOUD_REVIEW", spec_doc["goal"])
        self.assertNotIn("Workro-Attempt-UUID", spec_doc["goal"])

        # Verify nonce + receipt_sha + commit binding in ledger submit.
        self.assertEqual(sub["placement"], "claude_cloud")
        self.assertEqual(sub["branch"], expected_branch)
        self.assertEqual(sub["receipt_sha"], self.receipt_sha)
        self.assertEqual(sub["commit"], self.receipt_sha)
        self.assertEqual(sub["dispatched_agent_id"], "sess_rev_001")
        self.assertEqual(sub["review_verdict_file"], cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE)
        self.assertEqual(sub["expires_at"], 1700000030.0)

        # Push valid APPROVE verdict and collect, then verify ledger order: write_ahead -> submit -> receipt.
        self._push_commit(
            expected_branch,
            parent_ref=self.receipt_sha,
            files={cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE: self._verdict_bytes("APPROVE", nonce, self.receipt_sha)},
            tag="order_ok",
        )
        _, mono, slp = self._fake_clock(0.0)
        with patch.object(
            cursor_cloud,
            "collect_cursor_cloud_review",
            partial(cursor_cloud.collect_cursor_cloud_review, now=1700000010.0, monotonic_fn=mono, sleep_fn=slp),
        ):
            code_c, rows_c, _ = self.invoke("collect", "rev-1")
        self.assertEqual((code_c, rows_c[0]["collected"], rows_c[0]["status"]), (0, True, "completed"), rows_c)

        rev_events = [ev for ev in ledger.read_events() if ev.get("node") == "rev-1"]
        seq = [
            (ev.get("type"), ev.get("state"), ev.get("status"))
            for ev in rev_events
            if (ev.get("type") == "claim" and ev.get("state") == "write_ahead")
            or ev.get("type") in ("submit", "receipt")
        ]
        self.assertEqual(
            seq,
            [
                ("claim", "write_ahead", "write_ahead"),
                ("submit", "submitted", "submitted"),
                ("receipt", "completed", "completed"),
            ],
        )

        # Negative test: pre_submit_check failure prevents script execution and prevents submit.
        self.tearDown(); self.setUp()
        ledger2 = Ledger(self.state)
        rec = exec_local.DispatchRecord(
            node_id="rev-pre", task_id="rev-pre", attempt_id=1, lane="claude-cloud",
            agent="claude", model=_MODEL, effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=(),
            spec_text="unused", node_type="review", family="anthropic", fence=1, branch="workro/rev-pre",
        )
        res_pre = cursor_cloud.execute_cursor_cloud_review(
            rec,
            receipt_sha=self.receipt_sha,
            branch_to_review=self.writer_branch,
            placement="claude_cloud",
            ledger=ledger2,
            handover={"node": "rev-pre", "data_level": "normal"},
            config_dir=self.config_dir,
            now=1700000000.0,
            pre_submit_check=lambda: "stale_fence_at_submit",
        )
        self.assertEqual((res_pre.status, res_pre.submitted, res_pre.reason), ("rejected", False, "stale_fence_at_submit"))
        self.assertEqual(ledger2.read_events(), [])
        self.assertFalse(self.captured_argv.exists())

        # Negative test: dispatch_node refuses claude_cloud review when writer family is anthropic.
        self.tearDown(); self.setUp()
        self._setup_claimed_routed_review(
            item_ref="item-same-fam", writer_family="anthropic", writer_model=_MODEL,
        )
        before = self.ledger_bytes()
        code_sf, rows_sf, _ = self.invoke("dispatch", "rev-1", "--spec-file", str(self.spec_file))
        self.assertEqual((code_sf, rows_sf[0]["dispatched"], rows_sf[0]["reason"]), (1, False, "same_family_reviewer"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertFalse(self.captured_argv.exists())

        # Negative test: paused claude_cloud plane refuses review before_submit_point with zero submit.
        self.tearDown(); self.setUp()
        ledger_p, _, _ = self._setup_claimed_routed_review(item_ref="item-paused")
        pause_dir = self.fake_home / ".claude" / "state"
        pause_dir.mkdir(parents=True, exist_ok=True)
        (pause_dir / "claude-cloud-paused").write_text("paused\n", encoding="utf-8")
        code_p, rows_p, _ = self.invoke("dispatch", "rev-1", "--spec-file", str(self.spec_file))
        self.assertEqual(
            (code_p, rows_p[0]["dispatched"], rows_p[0]["status"], rows_p[0]["reason"]),
            (1, False, "before_submit_point", "claude_cloud_paused"),
            rows_p,
        )
        self.assertFalse(any(ev.get("node") == "rev-1" and ev.get("type") == "submit" for ev in ledger_p.read_events()))
        self.assertFalse(self.captured_argv.exists())

        # Real scripts/cloud/claude-cloud-dispatch.sh compatibility with a fake claude CLI on PATH.
        self.tearDown(); self.setUp()
        real_script = Path(__file__).resolve().parents[1] / "scripts" / "cloud" / "claude-cloud-dispatch.sh"
        fake_bin = self.root / "fake_bin"
        fake_bin.mkdir(parents=True, exist_ok=True)
        captured_cli = self.root / "captured_claude_cli.json"
        fake_claude = fake_bin / "claude"
        fake_claude.write_text(
            "#!/usr/bin/python3\n"
            "import json, sys\n"
            f"out = {str(captured_cli)!r}\n"
            "with open(out, 'w', encoding='utf-8') as fh:\n"
            "    json.dump(sys.argv[1:], fh, ensure_ascii=False)\n"
            "print('https://claude.ai/code/session_rev_real_01')\n",
            encoding="utf-8",
        )
        fake_claude.chmod(0o700)
        lex = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        lex["claude_cloud"]["dispatch_script"] = str(real_script)
        (self.config_dir / "local-exec.json").write_text(json.dumps(lex), encoding="utf-8")
        self._setup_claimed_routed_review(item_ref="item-real-script")
        with patch.dict(os.environ, {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"}):
            code_rs, disp_rs, sub_rs = self._dispatch_claude_review_via_cli(now=1700000000.0)
        self.assertEqual((code_rs, disp_rs["dispatched"], disp_rs["status"]), (0, True, "submitted"), disp_rs)
        self.assertEqual(sub_rs["dispatched_agent_id"], "session_rev_real_01")
        cli_argv = json.loads(captured_cli.read_text(encoding="utf-8"))
        self.assertEqual(cli_argv[0], "--cloud")
        self.assertIn(f"git checkout -B {sub_rs['branch']} {self.receipt_sha}", cli_argv[1])
        self.assertIn(f'Write only these files: ["{cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE}"]', cli_argv[1])
        self.assertIn(f"NONCE: {sub_rs['review_nonce']}", cli_argv[1])
        self.assertIn(f"SHA: {self.receipt_sha}", cli_argv[1])

    def test_5_collect_approve_reject_with_findings_and_malformed_or_dead_reason_mapping(self) -> None:
        # 5a) Approved verdict reaches existing review acceptance (read_bound_review + driver_review).
        ledger, _, _ = self._setup_claimed_routed_review(item_ref="item-approve")
        code_d, disp, sub = self._dispatch_claude_review_via_cli(now=1700000000.0)
        self.assertEqual(code_d, 0, disp)
        nonce, rev_branch = sub["review_nonce"], sub["branch"]
        tip_ok = self._push_commit(
            rev_branch,
            parent_ref=self.receipt_sha,
            files={cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE: self._verdict_bytes("APPROVE", nonce, self.receipt_sha)},
            tag="approve",
        )
        _, mono, slp = self._fake_clock(0.0)
        with patch.object(
            cursor_cloud,
            "collect_cursor_cloud_review",
            partial(cursor_cloud.collect_cursor_cloud_review, now=1700000010.0, monotonic_fn=mono, sleep_fn=slp),
        ):
            code_c, rows_c, _ = self.invoke("collect", "rev-1")
        col = rows_c[0]
        self.assertEqual(
            (code_c, col["collected"], col["status"], col["outcome"], col["verdict"], col["approved"], col["reason"], col["commit"]),
            (0, True, "completed", "approve", "approve", True, "review_approved", tip_ok),
            col,
        )
        _, receipt, bad = workro_dispatch.latest_node(ledger.read_events(), "rev-1")
        self.assertFalse(bad)
        self.assertIsNotNone(receipt.get("report_path"))
        verdict_doc, vpath, verr, vdetail = accept_policy.read_bound_review(
            self.state, receipt["report_path"], (self.REPO, self.base_sha, self.receipt_sha)
        )
        self.assertEqual((verr, vdetail), (None, None))
        self.assertEqual(verdict_doc["verdict"], "approve")
        drv_doc, drv_path = workro_dispatch.driver_review(
            self.state, "rev-1", receipt, bad, self.REPO, self.base_sha, self.receipt_sha
        )
        self.assertEqual((drv_doc["verdict"], drv_path), ("approve", vpath))

        # 5b) Rejected with findings -> parsed, scrubbed, reaches acceptance, secret never in the ledger.
        self.tearDown(); self.setUp()
        ledger, _, _ = self._setup_claimed_routed_review(item_ref="item-reject")
        code_d, _, sub = self._dispatch_claude_review_via_cli(now=1700000000.0)
        self.assertEqual(code_d, 0)
        nonce, rev_branch = sub["review_nonce"], sub["branch"]
        secret_tok = "sk" + "-synthsecretfinding987654"
        self._push_commit(
            rev_branch,
            parent_ref=self.receipt_sha,
            files={
                cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE: self._verdict_bytes(
                    "REJECT", nonce, self.receipt_sha,
                    [f"F1: src/app.py:2 wrong return value {secret_tok}", "F2: missing edge test"],
                )
            },
            tag="reject",
        )
        _, mono, slp = self._fake_clock(0.0)
        with patch.object(
            cursor_cloud,
            "collect_cursor_cloud_review",
            partial(cursor_cloud.collect_cursor_cloud_review, now=1700000010.0, monotonic_fn=mono, sleep_fn=slp),
        ):
            code_c, rows_c, _ = self.invoke("collect", "rev-1")
        col = rows_c[0]
        self.assertEqual(
            (code_c, col["collected"], col["status"], col["outcome"], col["verdict"], col["approved"], col["reason"]),
            (0, True, "completed", "reject", "reject", False, "review_rejected"),
            col,
        )
        self.assertEqual(len(col["findings"]), 2)
        self.assertIn("src/app.py:2", col["findings"][0])
        self.assertNotIn(secret_tok, "\n".join(col["findings"]))
        _, receipt, bad = workro_dispatch.latest_node(ledger.read_events(), "rev-1")
        drv_doc, _ = workro_dispatch.driver_review(
            self.state, "rev-1", receipt, bad, self.REPO, self.base_sha, self.receipt_sha
        )
        self.assertTrue(drv_doc["verdict"].startswith("reject:"))
        self.assertIn("missing edge test", drv_doc["verdict"])
        self.assertNotIn(secret_tok, (Path(self.state) / "ledger.jsonl").read_text(encoding="utf-8"))

        # 5c) Malformed cases -> map to accept_policy.MALFORMED_VERDICT with zero verdict JSON written.
        wrong_nonce, wrong_sha = "9" * 24, "b" * 40
        malformed_cases = [
            ("wrong_nonce", lambda n: {cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE: self._verdict_bytes("APPROVE", wrong_nonce, self.receipt_sha)}, "invalid_review_verdict", "nonce_mismatch"),
            ("wrong_sha", lambda n: {cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE: self._verdict_bytes("APPROVE", n, wrong_sha)}, "invalid_review_verdict", "sha_mismatch"),
            ("missing_verdict_file", lambda n: {"OTHER.txt": self._verdict_bytes("APPROVE", n, self.receipt_sha)}, "missing_verdict_file", "wrong_verdict_file"),
            ("malformed_first_line", lambda n: {cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE: f"VERDICT: approve\nNONCE: {n}\nSHA: {self.receipt_sha}\n".encode("utf-8")}, "invalid_review_verdict", "bad_first_line"),
            ("oversize_verdict", lambda n: {cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE: self._verdict_bytes("APPROVE", n, self.receipt_sha) + b"x" * (cursor_cloud.REVIEW_VERDICT_MAX_BYTES + 1)}, "invalid_review_verdict_size", "oversize"),
        ]
        good = lambda n: {cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE: self._verdict_bytes("APPROVE", n, self.receipt_sha)}
        malformed_cases += [
            ("first_fetch_fails", good, "invalid_review_verdict", "fetch_failed"),
            ("second_fetch_fails", good, "invalid_review_verdict", "invalid_review_verdict"),
            ("filtered_probe_interrupted", good, "invalid_review_verdict_size", "oversize"),
        ]
        lost_fetch = {"first_fetch_fails": 1, "second_fetch_fails": 2}
        for label, files_fn, expected_reason, expected_detail in malformed_cases:
            with self.subTest(malformed=label):
                self.tearDown(); self.setUp()
                ledger, _, _ = self._setup_claimed_routed_review(item_ref=f"item-{label}")
                code_d, _, sub = self._dispatch_claude_review_via_cli(now=1700000000.0)
                self.assertEqual(code_d, 0)
                nonce, rev_branch = sub["review_nonce"], sub["branch"]
                self._push_commit(rev_branch, parent_ref=self.receipt_sha, files=files_fn(nonce), tag=label)
                git = self._git_failing_at("fetch", lost_fetch[label]) if label in lost_fetch else None
                if label == "filtered_probe_interrupted":
                    self.git(self.bare_remote, "config", "uploadpack.allowFilter", "true")
                    git = self._git_failing_at("cat-file", "-e", 2, returncode=-signal.SIGTERM)
                code_c, col = self._collect_review(git)
                self.assertEqual((code_c, col["collected"], col["status"], col["approved"]), (1, False, "failed", False), col)
                self.assertEqual((col["reason"], col["detail"]), (expected_reason, expected_detail), col)
                self.assertIn(col["reason"], accept_policy.MALFORMED_VERDICT)
                _, receipt, _ = workro_dispatch.latest_node(ledger.read_events(), "rev-1")
                self.assertEqual((receipt.get("status"), receipt.get("reason")), ("failed", expected_reason))
                self.assertNotIn("report_path", receipt)

        # 5d) Timeout (no branch pushed) and late verdict -> map to dispatch._REVIEW_DEAD_REASONS.
        for label, collect_now, push_branch, expected_reason in (
            ("timeout_missing", 1700000010.0, False, "review_verdict_missing"),
            ("late_past_expiry", 1700000040.0, True, "review_verdict_late"),
        ):
            with self.subTest(dead=label):
                self.tearDown(); self.setUp()
                ledger, _, _ = self._setup_claimed_routed_review(item_ref=f"item-{label}")
                code_d, _, sub = self._dispatch_claude_review_via_cli(now=1700000000.0)
                self.assertEqual(code_d, 0)
                nonce, rev_branch = sub["review_nonce"], sub["branch"]
                if push_branch:
                    self._push_commit(
                        rev_branch,
                        parent_ref=self.receipt_sha,
                        files={cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE: self._verdict_bytes("APPROVE", nonce, self.receipt_sha)},
                        tag=label,
                    )
                _, mono, slp = self._fake_clock(0.0)
                with patch.object(
                    cursor_cloud,
                    "collect_cursor_cloud_review",
                    partial(
                        cursor_cloud.collect_cursor_cloud_review,
                        timeout_s=3.0,
                        poll_s=1.0,
                        now=collect_now,
                        monotonic_fn=mono,
                        sleep_fn=slp,
                    ),
                ):
                    code_c, rows_c, _ = self.invoke("collect", "rev-1")
                col = rows_c[0]
                self.assertEqual((code_c, col["collected"], col["status"], col["approved"]), (1, False, "failed", False), col)
                self.assertEqual(col["reason"], expected_reason, col)
                self.assertIn(col["reason"], workro_dispatch._REVIEW_DEAD_REASONS)
                self.assertIn("claude-cloud", workro_dispatch.failed_lanes(ledger.read_events(), "rev-1", 2))

    def _git_failing_at(self, *words_and_nth: Any, on_ls_remote: Any = None, returncode: int = 128) -> Any:
        """Real git without the fake-clock timeout. The nth command that holds the given words fails."""
        *words, nth = words_and_nth
        seen = {"match": 0, "ls-remote": 0}

        def git(cmd, cwd=None, env=None, timeout=None):
            if "ls-remote" in cmd and on_ls_remote is not None:
                seen["ls-remote"] += 1
                on_ls_remote(seen["ls-remote"])
            if words and all(word in cmd for word in words):
                seen["match"] += 1
                if seen["match"] == nth:
                    return returncode, b"", b"synthetic failure"
            p = subprocess.run(list(cmd), cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=False)
            return p.returncode, p.stdout, p.stderr

        return git

    def _collect_review(self, git: Any = None, **kw: Any) -> Tuple[int, Dict[str, Any]]:
        _, mono, slp = self._fake_clock(0.0)
        real = cursor_cloud.collect_cursor_cloud_review
        fixed = {"now": 1700000010.0, "monotonic_fn": mono, "sleep_fn": slp, **kw, **({"git_runner": git} if git else {})}
        with patch.object(cursor_cloud, "collect_cursor_cloud_review", lambda *a, **given: real(*a, **{**given, **fixed})):
            code, rows, _ = self.invoke("collect", "rev-1")
        return code, rows[0]

    def _start_cursor_review(self, reply: Any = None, *, environments: Optional[Dict[str, str]] = None, **setup: Any) -> Any:
        """Route rev-1 to the Cursor lane with the real start script; the server knows only branches and commits on main."""
        bare = ["git", "-C", str(self.bare_remote)]
        quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "check": False}

        def respond(raw, idx):
            ref = json.loads(raw)["source"].get("ref", "")
            known = (subprocess.run([*bare, "show-ref", "--verify", "--quiet", f"refs/heads/{ref}"], **quiet).returncode == 0
                     or subprocess.run([*bare, "merge-base", "--is-ancestor", ref, "refs/heads/main"], **quiet).returncode == 0)
            status, doc = reply or (200, {"id": f"bc-rev-{idx}", "target": {"url": "https://cursor.example/agents/bc-rev"}})
            if not known:
                status, doc = 400, {"error": "Error", "code": "invalid_argument"}
            return status, {"Content-Type": "application/json"}, json.dumps(doc).encode("utf-8")

        server = test_cursor_refusal._LoopbackServer(respond)
        self.addCleanup(server.close)
        script = test_cursor_cloud.CursorCloudAdapterTests._make_real_cursor_dispatch_copy(
            self, server.port, synth_key="neutral-cursor-key-review-01", tag="review")
        self._edit_cursor_config(dispatch_script=str(script), environments=environments or {})
        ledger, _, _ = self._setup_claimed_routed_review(
            item_ref="item-cursor", review_placement="cursor_cloud", review_lane="cursor-cloud", review_agent="cursor",
            review_model=_CURSOR_MODEL, review_family="cursor", review_account="acct-c1", **setup)
        return server, ledger

    def _edit_cursor_config(self, **values: Any) -> None:
        path = self.config_dir / "local-exec.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["cursor_cloud"].update(values)
        path.write_text(json.dumps(doc), encoding="utf-8")

    def _push_verdict(self, sub: Dict[str, Any], verdict: str) -> str:
        body = self._verdict_bytes(verdict, sub["review_nonce"], self.receipt_sha, ["F1: bug"])
        return self._push_commit(sub["branch"], parent_ref=self.receipt_sha, files={sub["review_verdict_file"]: body}, tag="verdict")

    def test_cursor_failed_blob_probe_preserves_reject(self) -> None:
        self._start_cursor_review()
        _, _, sub = self._dispatch_claude_review_via_cli()
        tip = self._push_verdict(sub, "REJECT")
        before = self.ledger_bytes()
        for nth, filtered in ((2, "true"), (1, "false")):
            with self.subTest(probe=nth):
                self.git(self.bare_remote, "config", "uploadpack.allowFilter", filtered)
                code, col = self._collect_review(self._git_failing_at("cat-file", "-e", nth))
                self.assertEqual((code, col["outcome"], col["reason"]), (1, "refused", "cursor_fetch_failed"), col)
                self.assertEqual(self.ledger_bytes(), before)
        self.git(self.bare_remote, "config", "uploadpack.allowFilter", "true")
        code, col = self._collect_review(self._git_failing_at(0))
        self.assertEqual((code, col["reason"], col["commit"]), (0, "review_rejected", tip), col)

    def test_cursor_retry_reads_only_the_head_seen_before_expiry(self) -> None:
        for delay, replaced in ((0.25, False), (2.0, False), (2.0, True)):
            with self.subTest(delay=delay, replaced=replaced):
                self.tearDown()
                self.setUp()
                self._start_cursor_review()
                _, _, sub = self._dispatch_claude_review_via_cli()
                tip = self._push_verdict(sub, "REJECT")
                before = self.ledger_bytes()
                receipts = lambda: [ev for ev in Ledger(self.state).read_events() if ev.get("node") == "rev-1" and ev.get("type") == "receipt"]
                _, mono, slp = self._fake_clock(sub["expires_at"] - 2.0)
                code, col = self._collect_review(self._git_failing_at("fetch", 1), now=mono(), monotonic_fn=mono, sleep_fn=slp)
                self.assertEqual((code, col["reason"], mono()), (1, "cursor_fetch_failed", sub["expires_at"] - 1.0), col)
                self.assertIs(col["retryable"], True, col)
                self.assertEqual(self.ledger_bytes(), before)
                slp(delay)
                if replaced:
                    self.git(self.bare_remote, "update-ref", "-d", f"refs/heads/{sub['branch']}")
                    self._push_verdict(sub, "APPROVE")
                code, col = self._collect_review(self._git_failing_at(0), now=mono(), monotonic_fn=mono, sleep_fn=slp)
                if replaced:
                    self.assertEqual((code, col["reason"]), (1, "review_verdict_late"), col)
                else:
                    self.assertEqual((code, col["reason"], col["commit"]), (0, "review_rejected", tip), col)
                self.assertIs(col["retryable"], False, col)
                self.assertEqual([ev["reason"] for ev in receipts()], [col["reason"]])

    def test_cursor_start_commit_only_is_missing_at_the_submit_deadline(self) -> None:
        _, ledger = self._start_cursor_review()
        _, _, sub = self._dispatch_claude_review_via_cli()
        self.git(self.bare_remote, "update-ref", f"refs/heads/{sub['branch']}", self.receipt_sha)
        _, mono, slp = self._fake_clock(sub["expires_at"] - 20.0)
        code, col = self._collect_review(self._git_failing_at(0), now=mono(), monotonic_fn=mono, sleep_fn=slp)
        self.assertEqual((code, col["reason"], mono()), (1, "review_verdict_missing", sub["expires_at"]), col)
        _, receipt, _ = workro_dispatch.latest_node(ledger.read_events(), "rev-1")
        self.assertEqual((receipt["status"], receipt["reason"]), ("failed", "review_verdict_missing"))

    def test_cursor_review_runs_through_the_real_script_or_leaves_the_lane(self) -> None:
        failures = lambda ledger: [ev for ev in ledger.read_events() if ev.get("type") == "dispatch_failed"]
        fresh = lambda: (self.tearDown(), self.setUp())

        with self.subTest(case="approve"):
            server, ledger = self._start_cursor_review(writer_worktree=self._make_clean_writer_checkout("writer_cursor"))
            code, row, sub = self._dispatch_claude_review_via_cli()
            self.assertEqual((code, row["status"], sub.get("commit")), (0, "submitted", self.receipt_sha), row)
            claim = [ev for ev in ledger.read_events() if ev.get("type") == "claim" and ev.get("state") == "write_ahead"][-1]
            self.assertEqual(claim.get("commit"), self.receipt_sha)
            self.assertEqual((len(server.bodies), failures(ledger)), (1, []))
            sent = json.loads(server.bodies[0])
            self.assertEqual((sent["source"]["ref"], sent["target"]["branchName"]), (self.writer_branch, sub["branch"]))
            tail = Path(__file__).resolve().parents[1] / "vendor" / "legacy" / "scripts" / "cloud" / "prompt-tail.md"
            self.assertNotIn(tail.read_text(encoding="utf-8").splitlines()[0], sent["prompt"]["text"])
            script_text = tail.with_name("cursor-dispatch.sh").read_text(encoding="utf-8")
            block = script_text.split("read -r -d '' PREAMBLE <<'EOT'\n", 1)[1].split("\nEOT\n", 1)[0]
            rules = block.replace("@TASK@", sub["branch"].split("/", 1)[1]).split("\n")
            preamble, _, order = sent["prompt"]["text"].partition("\n\n---\n\n")
            self.assertEqual((len(rules), preamble.split("\n")), (8, [rules[0], rules[1], rules[-1]]))
            for words in ("不开 PR", "不 force-push", "git ls-remote origin"):
                self.assertIn(words, preamble)
            for absent in ("CLOUD_ASK.md", *rules[2:-1]):
                self.assertNotIn(absent, sent["prompt"]["text"])
            numbered = {line[:2]: line for line in order.splitlines() if re.match(r"[2-6]\. ", line)}
            self.assertEqual(list(numbered), ["2.", "3.", "4.", "5.", "6."])
            self.assertTrue(numbered["3."].endswith(
                " This is a review: a command that fails is something to report, never something to repair. Push once."))
            self.assertTrue(numbered["5."].endswith(
                " A finding is a reason for VERDICT: REJECT only when it demonstrates a violation caused by this revision, "
                "or a departure from the goal when a goal is given below. Preferences, speculation about unsupported inputs, "
                "and unrelated baseline defects are notes. Write notes from line 4 on as well; with only notes write VERDICT: APPROVE."))
            before = self.ledger_bytes()
            code, row, _ = self._dispatch_claude_review_via_cli()
            self.assertEqual((code, len(server.bodies), self.ledger_bytes()), (1, 1, before), row)
            tip = self._push_verdict(sub, "APPROVE")
            for nth in (1, 2):
                code, col = self._collect_review(self._git_failing_at("fetch", nth))
                self.assertEqual((code, col["outcome"], col["reason"]), (1, "refused", "cursor_fetch_failed"), (nth, col))
                self.assertEqual(self.ledger_bytes(), before)
            code, col = self._collect_review(self._git_failing_at(0))
            self.assertEqual((code, col["outcome"], col["commit"]), (0, "approve", tip), col)
            code, rows, _ = self.invoke("accept", "rev-1")
            self.assertEqual((code, rows[0].get("accepted")), (0, True), rows)
            self.assertEqual(rows[0]["ledger_event"]["sha"], self.receipt_sha)

        for delivered in (True, False):
            with self.subTest(case="start commit first", delivered=delivered):
                fresh()
                self._start_cursor_review()
                _, _, sub = self._dispatch_claude_review_via_cli()
                self.git(self.bare_remote, "update-ref", f"refs/heads/{sub['branch']}", self.receipt_sha)
                publish = lambda poll: self._push_verdict(sub, "APPROVE") if delivered and poll == 4 else None
                code, col = self._collect_review(self._git_failing_at(0, on_ls_remote=publish), timeout_s=9.0, poll_s=1.0)
                expected = (0, "review_approved") if delivered else (1, "review_verdict_missing")
                self.assertEqual((code, col["reason"]), expected, col)

        for words, verdict in ((("cat-file", "-p"), "APPROVE"), (("diff-tree",), "REJECT"), (("cat-file", "-p"), "REJECT"),
                               (("cat-file", "-t"), "REJECT"), (("diff", "--no-color"), "REJECT")):
            with self.subTest(case="one failed git read", words=words, verdict=verdict):
                fresh()
                self._start_cursor_review()
                _, _, sub = self._dispatch_claude_review_via_cli()
                self._push_verdict(sub, verdict)
                before = self.ledger_bytes()
                code, col = self._collect_review(self._git_failing_at(*words, 1))
                self.assertEqual((code, col["outcome"], col["reason"]), (1, "refused", "cursor_fetch_failed"), col)
                self.assertEqual(self.ledger_bytes(), before)
                code, col = self._collect_review(self._git_failing_at(0))
                self.assertEqual((code, col["outcome"]), (0, verdict.lower()), col)

        with self.subTest(case="killed while the start script runs"):
            fresh()

            class Killed(BaseException):
                pass

            server, ledger = self._start_cursor_review()
            real_run = cursor_cloud._run_script

            def killed(*args, **kwargs):
                real_run(*args, **kwargs)
                raise Killed

            with patch.object(cursor_cloud, "_run_script", killed), self.assertRaises(Killed):
                self.invoke("dispatch", "rev-1", "--spec-file", str(self.spec_file))
            for environments in ({}, {"cursor-cloud": "env-fixture"}):  # Another error must not hide the open start.
                self._edit_cursor_config(environments=environments)
                code, row, _ = self._dispatch_claude_review_via_cli()
                self.assertEqual((code, row["dispatched"], len(server.bodies)), (1, False, 1), row)
                self.assertNotIn("failure_class", row)
                self.assertEqual((failures(ledger), workro_dispatch.failed_lanes(ledger.read_events(), "rev-1", 1)), ([], set()))

        long_name = patch.object(cursor_cloud, "generate_review_nonce", return_value="ab" * 32)
        for label, requests, options in (
            ("http_429", 1, {"reply": (429, {"error": "slow down"})}), ("reviewed_branch_missing", 1, {}),
            ("name_too_long", 0, {}), ("named_environment", 0, {"environments": {"cursor-cloud": "env-fixture"}}),
        ):
            with self.subTest(case=label):
                fresh()
                server, ledger = self._start_cursor_review(**options)
                self.assertEqual(workro_route.load_config(self.config_dir)["cursor_environments"], options.get("environments", {}))
                if label == "reviewed_branch_missing":
                    self.git(self.bare_remote, "update-ref", "-d", f"refs/heads/{self.writer_branch}")
                if label == "name_too_long":
                    with long_name:
                        code, row, sub = self._dispatch_claude_review_via_cli()
                else:
                    code, row, sub = self._dispatch_claude_review_via_cli()
                self.assertEqual((code, row["failure_class"], sub, len(server.bodies)), (1, "pre_submit_failure", {}, requests), row)
                self.assertEqual([ev["lane"] for ev in failures(ledger)], ["cursor-cloud"])
                self.assertIn("cursor-cloud", workro_dispatch.failed_lanes(ledger.read_events(), "rev-1", 1))
        self._edit_cursor_config(dispatch_script=None)
        self.assertIsNone(workro_route.load_config(self.config_dir)["cursor_environments"])

    def _make_clean_writer_checkout(self, name: str, *, linked: bool = False) -> Path:
        wt = Path(os.path.realpath(str(self.root / name)))
        if linked:
            self.git(self.repo_dir, "fetch", "-q", str(self.bare_remote), f"refs/heads/{self.writer_branch}:refs/heads/{self.writer_branch}")
            self.git(self.repo_dir, "worktree", "add", "-q", str(wt), self.writer_branch)
        else:
            self.git(self.root, "clone", "-q", str(self.bare_remote), str(wt))
            self.git(wt, "fetch", "-q", "origin", self.writer_branch)
            self.git(wt, "checkout", "-q", self.receipt_sha)
        return Path(os.path.realpath(str(wt)))

    def test_5b_collect_reaches_workro_accept_bound_to_writer_tip_without_tip_override(self) -> None:
        # Both standalone and linked clean writer checkouts at receipt_sha must pass `workro accept rev-1`
        # without an operator-supplied --tip-sha or --expected-tip override.
        for label, linked in (("standalone_checkout", False), ("linked_worktree", True)):
            with self.subTest(checkout=label):
                self.tearDown(); self.setUp()
                writer_wt = self._make_clean_writer_checkout(f"writer_{label}", linked=linked)
                self._setup_claimed_routed_review(item_ref=f"item-accept-{label}", writer_worktree=writer_wt)
                code_d, disp, sub = self._dispatch_claude_review_via_cli(now=1700000000.0)
                self.assertEqual((code_d, disp["dispatched"]), (0, True), disp)
                self.assertEqual(sub.get("receipt_sha"), self.receipt_sha, sub)
                self.assertEqual(sub.get("commit"), self.receipt_sha, sub)
                nonce, rev_branch = sub["review_nonce"], sub["branch"]
                self._push_commit(
                    rev_branch,
                    parent_ref=self.receipt_sha,
                    files={cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE: self._verdict_bytes("APPROVE", nonce, self.receipt_sha)},
                    tag=f"acc_{label}",
                )
                _, mono, slp = self._fake_clock(0.0)
                with patch.object(
                    cursor_cloud,
                    "collect_cursor_cloud_review",
                    partial(cursor_cloud.collect_cursor_cloud_review, now=1700000010.0, monotonic_fn=mono, sleep_fn=slp),
                ):
                    code_c, rows_c, _ = self.invoke("collect", "rev-1")
                self.assertEqual((code_c, rows_c[0]["collected"], rows_c[0]["outcome"]), (0, True, "approve"), rows_c)

                code_a, rows_a, _ = self.invoke("accept", "rev-1")
                acc = rows_a[0]
                self.assertEqual((code_a, acc.get("accepted"), acc.get("ok"), acc.get("reason")), (0, True, True, None), acc)
                self.assertEqual(acc["ledger_event"]["type"], "accept")
                self.assertEqual(acc["ledger_event"]["sha"], self.receipt_sha)
                self.assertEqual(acc["ledger_event"]["commit"], self.base_sha)

        # Negative check: a collected REJECT verdict also binds to receipt_sha (refusing as review_rejected, not readonly_tracked_change).
        self.tearDown(); self.setUp()
        writer_wt_rej = self._make_clean_writer_checkout("writer_reject", linked=False)
        self._setup_claimed_routed_review(item_ref="item-accept-reject", writer_worktree=writer_wt_rej)
        code_d, _, sub = self._dispatch_claude_review_via_cli(now=1700000000.0)
        self.assertEqual(code_d, 0)
        nonce, rev_branch = sub["review_nonce"], sub["branch"]
        self._push_commit(
            rev_branch,
            parent_ref=self.receipt_sha,
            files={cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE: self._verdict_bytes("REJECT", nonce, self.receipt_sha, ["F1: bug"])},
            tag="acc_reject",
        )
        _, mono, slp = self._fake_clock(0.0)
        with patch.object(
            cursor_cloud,
            "collect_cursor_cloud_review",
            partial(cursor_cloud.collect_cursor_cloud_review, now=1700000010.0, monotonic_fn=mono, sleep_fn=slp),
        ):
            code_c, rows_c, _ = self.invoke("collect", "rev-1")
        self.assertEqual((code_c, rows_c[0]["collected"], rows_c[0]["outcome"]), (0, True, "reject"), rows_c)
        code_a, rows_a, _ = self.invoke("accept", "rev-1")
        self.assertEqual((code_a, rows_a[0].get("accepted"), rows_a[0].get("reason")), (1, False, "review_verdict_rejected"), rows_a)

    def test_6_cursor_cloud_wrong_nonce_unparseable_and_claude_cloud_implement_unchanged(self) -> None:
        # 6a) Direct cursor_cloud review plumbing (wrong nonce -> review_unparseable, no report_path).
        cur_ledger = Ledger(os.path.realpath(str(self.root / "state_cur_unchanged")))
        cur_rec = exec_local.DispatchRecord(
            node_id="rev-cur", task_id="rev-cur", attempt_id=1, lane="cursor-cloud",
            agent="cursor", model=_CURSOR_MODEL, effort="high", account_handle="acct-c1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=(),
            spec_text="unused", node_type="review", family="cursor", fence=1, branch="workro/rev-cur",
        )
        cur_dres = cursor_cloud.execute_cursor_cloud_review(
            cur_rec, receipt_sha=self.receipt_sha, branch_to_review=self.writer_branch,
            placement="cursor_cloud", ledger=cur_ledger,
            handover={"node": "rev-cur", "data_level": "normal"},
            config_dir=self.config_dir, now=1700000000.0,
        )
        self.assertEqual(cur_dres.status, "submitted", cur_dres)
        cur_sub = [ev for ev in cur_ledger.read_events() if ev.get("type") == "submit"][-1]
        self.assertEqual(cur_sub.get("receipt_sha"), self.receipt_sha)
        self.assertEqual(cur_sub.get("commit"), self.receipt_sha)
        self._push_commit(
            cur_dres.review_branch,
            parent_ref=self.receipt_sha,
            files={cur_dres.verdict_file: self._verdict_bytes("APPROVE", "9" * 24, self.receipt_sha)},
            tag="cur_bad_nonce",
        )
        _, mono_c, slp_c = self._fake_clock(0.0)
        cur_cres = cursor_cloud.collect_cursor_cloud_review(
            cur_dres, ledger=cur_ledger, config_dir=self.config_dir,
            now=1700000010.0, sleep_fn=slp_c, monotonic_fn=mono_c,
        )
        self.assertEqual(
            (cur_cres.outcome, cur_cres.approved, cur_cres.reason, cur_cres.detail, cur_cres.report_path),
            ("unparseable", False, "review_unparseable", "nonce_mismatch", None),
        )

        # 6b) claude_cloud implement node still dispatches with Workro-Attempt-UUID and collects via collect_cursor_cloud.
        self.tearDown(); self.setUp()
        split = [
            {
                "id": "impl-c",
                "type": "implement",
                "risk": "small",
                "hard_deps": [],
                "owned_files": ["src/app.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                "data": {},
            }
        ]
        self.intake_plan_claim(item_ref="item-impl-c", draft_split=split)
        ledger = Ledger(self.state)
        ledger.append(
            {
                "type": "route",
                "node": "impl-c",
                "attempt": 1,
                "fence": 1,
                "lane": "claude-cloud",
                "placement": "claude_cloud",
                "agent": "claude",
                "model": _MODEL,
                "effort": "high",
                "account": "acct-a1",
                "family": "anthropic",
            }
        )
        self.spec_file.write_text("Goal: update src/app.py\n", encoding="utf-8")
        code_i, rows_i, _ = self.invoke("dispatch", "impl-c", "--spec-file", str(self.spec_file))
        self.assertEqual((code_i, rows_i[0]["dispatched"], rows_i[0]["status"]), (0, True, "submitted"), rows_i)
        impl_spec = json.loads(self.captured_spec.read_text(encoding="utf-8"))
        self.assertEqual(impl_spec["base"], self.base_sha)
        self.assertEqual(impl_spec["write"], ["src/app.py"])
        attempt_uuid = impl_spec["attempt_uuid"]
        self.assertTrue(attempt_uuid)
        pushed_sha = self._push_commit(
            impl_spec["branch_out"],
            parent_ref=self.base_sha,
            files={"src/app.py": "def run():\n    return 99\n"},
            tag="impl_c",
            commit_msg=f"implement feature\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {attempt_uuid}",
        )
        _, mono, slp = self._fake_clock(0.0)
        with patch.object(
            cursor_cloud,
            "collect_cursor_cloud",
            partial(cursor_cloud.collect_cursor_cloud, monotonic_fn=mono, sleep_fn=slp),
        ):
            code_ic, rows_ic, _ = self.invoke("collect", "impl-c")
        self.assertEqual(
            (code_ic, rows_ic[0]["collected"], rows_ic[0]["status"], rows_ic[0]["commit"]),
            (0, True, "completed", pushed_sha),
            rows_ic,
        )

    def _dispatch_claude_review_with_spec(
        self, spec_text: str, *, now: float = 1700000000.0, task_text: Optional[str] = None
    ) -> Tuple[int, Dict[str, Any], Dict[str, Any]]:
        self.spec_file.write_text(spec_text, encoding="utf-8")
        if task_text is not None:
            accept_policy.save_review_task_text(self.state, "rev-1", 1, spec_text, task_text)
        orig = cursor_cloud.execute_cursor_cloud_review
        with patch.dict(os.environ, {_A_KEY: "sk-synth-scrub", _A_TOK: "tok-synth-scrub"}), patch.object(
            cursor_cloud,
            "execute_cursor_cloud_review",
            wraps=lambda *a, **kw: orig(*a, **{**kw, "now": now}),
        ):
            code, rows, _ = self.invoke("dispatch", "rev-1", "--spec-file", str(self.spec_file))
        ledger = Ledger(self.state)
        sub = [ev for ev in ledger.read_events() if ev.get("node") == "rev-1" and ev.get("type") == "submit"]
        return code, rows[0], (sub[-1] if sub else {})

    def test_go_run_claude_review_spec_includes_task_goal_and_shared_comparison_rule(self) -> None:
        task_text = (
            "Use a limit of one second.\r\nVerification commands:\r\nInner check.\nVerification commands:\n"
            "Original go goal:\nInner goal.\nTask acceptance instructions:\nInner task.\n\n"
            "---\nnode_id: inner\ntask_id: inner\nattempt_id: 1\nbranch: inner\nRetain the recorded time."
        )
        original = "  Record the one second run.\r\nRetain its résumé.\n"
        spec_cases = (
            (
                "goal_copy_after_task",
                "Goal: Review branch workro/impl-1 PREAMBLE_SENTINEL\n"
                "Allowed files: src/app.py\n"
                "Deadline: 300s\n"
                f"Task acceptance instructions:\n{task_text}\n"
                "Original go goal:\nSPEC_COPY_GOAL_SENTINEL\n"
                "Verification commands:\nVERIFY_CMD_SENTINEL\n",
            ),
            (
                "verification_commands_after_task",
                "Goal: Review branch workro/impl-1 PREAMBLE_SENTINEL\n"
                f"Task acceptance instructions:\n{task_text}\n"
                "Verification commands:\nVERIFY_CMD_SENTINEL\n"
                "Original go goal:\nSPEC_COPY_GOAL_SENTINEL\n",
            ),
            (
                "dispatch_footer_after_task",
                f"Task acceptance instructions:\n{task_text}\n",
            ),
        )
        for label, spec_text in spec_cases:
            with self.subTest(case=label):
                self.tearDown(); self.setUp()
                self._setup_claimed_routed_review(item_ref=f"item-go-{label}")
                run_dir = Path(self.state).parent
                (run_dir / "journal.json").write_text(json.dumps({"goal_file": "goal.md"}), encoding="utf-8")
                (run_dir / "goal.md").write_bytes(original.encode("utf-8"))

                code, disp, sub = self._dispatch_claude_review_with_spec(spec_text, now=1700000000.0, task_text=task_text)
                self.assertEqual((code, disp["dispatched"], disp["status"]), (0, True, "submitted"), disp)

                spec_doc = json.loads(self.captured_spec.read_text(encoding="utf-8"))
                goal_text = spec_doc["goal"]
                expected_base = cursor_cloud.compose_cloud_review_prompt(
                    repo=self.REPO,
                    base=self.base_sha,
                    branch_to_review=self.writer_branch,
                    receipt_sha=self.receipt_sha,
                    nonce=sub["review_nonce"],
                    verdict_file=cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE,
                )
                expected_block = accept_policy.review_go_goal_block(self.state)
                expected_task_section = f"Task acceptance instructions:\n{task_text}\n"
                self.assertTrue(goal_text.startswith(expected_base))
                self.assertEqual(goal_text.count(task_text), 1)
                self.assertIn(original, goal_text)
                self.assertIn(expected_block, goal_text)
                self.assertEqual(
                    goal_text,
                    f"{expected_base}\n{expected_task_section}{expected_block}{cursor_cloud._CLOUD_REVIEW_GOAL_REJECT_SENTENCE}",
                )
                idx_task = goal_text.index(expected_task_section)
                idx_goal = goal_text.index(original)
                idx_rule = goal_text.index("Before reading the diff, compare the task text with the original goal")
                self.assertLess(idx_task, idx_goal)
                self.assertLess(idx_goal, idx_rule)
                tail = goal_text[goal_text.index(expected_block) + len(expected_block):]
                self.assertIn("VERDICT: REJECT", tail)
                self.assertIn("line 4", tail)
                for forbidden in (
                    "PREAMBLE_SENTINEL",
                    "SPEC_COPY_GOAL_SENTINEL",
                    "VERIFY_CMD_SENTINEL",
                    f"item-go-{label}",
                ):
                    self.assertNotIn(forbidden, goal_text)

    def test_non_go_claude_review_spec_stays_byte_for_byte_unchanged(self) -> None:
        self._setup_claimed_routed_review(item_ref="item-plain-claude")
        self.assertFalse((Path(self.state).parent / "journal.json").exists())
        spec_text = (
            "Goal: Review branch workro/impl-1\n"
            "Task acceptance instructions:\nUse a limit of one second.\n"
            "Verification commands:\npytest\n"
        )
        code, disp, sub = self._dispatch_claude_review_with_spec(spec_text, now=1700000000.0)
        self.assertEqual((code, disp["dispatched"], disp["status"]), (0, True, "submitted"), disp)

        argv = json.loads(self.captured_argv.read_text(encoding="utf-8"))
        launch_spec_path = Path(argv[argv.index("--spec-file") + 1])
        expected_prompt = cursor_cloud.compose_cloud_review_prompt(
            repo=self.REPO,
            base=self.base_sha,
            branch_to_review=self.writer_branch,
            receipt_sha=self.receipt_sha,
            nonce=sub["review_nonce"],
            verdict_file=cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE,
        )
        expected_branch = cursor_cloud.review_branch_name("rev-1", sub["review_nonce"])
        expected_doc = json.dumps(
            {
                "repo": self.REPO,
                "model": _MODEL,
                "sample": cursor_cloud.DEFAULT_SAMPLE_LINE.split("：", 1)[-1],
                "base": self.receipt_sha,
                "branch_out": expected_branch,
                "goal": expected_prompt,
                "write": [cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE],
                "agent": "claude",
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        self.assertEqual(launch_spec_path.read_bytes(), expected_doc)

    def test_go_run_claude_review_refuses_missing_task_text_without_launch_claim_or_ledger(self) -> None:
        spec_text = "Task acceptance instructions:\nUse a limit of one second.\nVerification commands:\ntrue\n"
        for label in ("missing", "malformed", "other_spec"):
            with self.subTest(case=label):
                self.tearDown(); self.setUp()
                self._setup_claimed_routed_review(item_ref=f"item-text-{label}")
                run_dir = Path(self.state).parent
                (run_dir / "journal.json").write_text(json.dumps({"goal_file": "goal.md"}), encoding="utf-8")
                (run_dir / "goal.md").write_text("Record the run.\n", encoding="utf-8")
                if label != "missing":
                    accept_policy.save_review_task_text(self.state, "rev-1", 1, "another spec", "another task")
                if label == "malformed":
                    accept_policy._review_task_text_path(self.state, "rev-1", 1).write_text("{", encoding="utf-8")

                before = self.ledger_bytes()
                code, disp, _ = self._dispatch_claude_review_with_spec(spec_text)
                self.assertEqual(
                    (code, disp["dispatched"], disp["status"], disp["submitted"], disp["reason"]),
                    (1, False, "rejected", False, "review_task_text_unavailable"),
                    disp,
                )
                self.assertFalse(self.captured_argv.exists())
                self.assertFalse((Path(self.state) / "cursor_claims").exists())
                self.assertFalse((Path(self.state) / "specs").exists())
                self.assertEqual(self.ledger_bytes(), before)

    def test_go_run_claude_review_refuses_unreadable_goal_without_launch_claim_or_ledger(self) -> None:
        for label, body in (("missing", None), ("empty", b""), ("invalid_utf8", b"\xff\xfe")):
            with self.subTest(case=label):
                self.tearDown(); self.setUp()
                self._setup_claimed_routed_review(item_ref=f"item-bad-{label}")
                run_dir = Path(self.state).parent
                (run_dir / "journal.json").write_text(json.dumps({"goal_file": "goal.md"}), encoding="utf-8")
                if body is not None:
                    (run_dir / "goal.md").write_bytes(body)

                before = self.ledger_bytes()
                code, disp, _ = self._dispatch_claude_review_with_spec(
                    "Task acceptance instructions:\nUse a limit of one second.\nVerification commands:\ntrue\n",
                    now=1700000000.0,
                )
                self.assertEqual(
                    (code, disp["dispatched"], disp["status"], disp["submitted"], disp["reason"]),
                    (1, False, "rejected", False, "review_goal_unreadable"),
                    disp,
                )
                self.assertFalse(self.captured_argv.exists())
                self.assertFalse(self.captured_spec.exists())
                self.assertFalse(cursor_cloud.has_inflight_claim(self.state, "rev-1", "rev-1"))
                self.assertFalse((Path(self.state) / "cursor_claims").exists())
                self.assertEqual(self.ledger_bytes(), before)


if __name__ == "__main__":
    unittest.main()
