"""Tests for pure vendor cloud placement `codex_cloud` and isolated CODEX_HOME dispatch."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

from tests import config_test_dir
from tests._helpers_remote_dispatch import FAKE_SCRIPT
from tests._helpers_route import (
    build_env, make_account, make_lane, make_node, make_rating, orca_remote, verified_writer,
)
from tests.cli_harness import CliFlowMixin, write_synthetic_repo_policy
from tests.synthetic_shapes import mail_address
from workro import (
    accept, cli, dispatch, doctor, exec_local, exec_local_config, exec_local_report,
    keyallow, policy, readings, remote_dispatch, rework_writer, route, slot_hold, slots,
)
from workro.ledger import Ledger

NOW = "2026-12-09T12:00:00Z"
REPO_KEY = "org-a/repo-open"


def _limits_doc(*, cloud="OMIT", hosts=None, extra=None) -> dict:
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


def _route_env(
    lanes_spec,
    *,
    task_type="implement",
    cloud="OMIT",
    hosts=None,
    extra_limits=None,
    remote_load=None,
    denied_placements=None,
    repo_policy_override=None,
    data_level=None,
):
    ratings, lanes, accounts, seen = [], [], [], set()
    for idx, (lid, placement, agent, family, model, priority) in enumerate(lanes_spec):
        group = f"grp-{family}"
        ratings.append({
            **make_rating(
                f"rate-{idx}",
                task_type=task_type,
                agent=agent,
                family=family,
                group=group,
                model=model,
                priority=priority,
            ),
            "tier": "S",
        })
        lanes.append(make_lane(lid, agent=agent, placement=placement, priority=0, account_lane=agent))
        key = (agent, family, group)
        if key not in seen:
            seen.add(key)
            accounts.append(make_account(f"acct-{agent}", lane=agent, family=family, group=group))
    if repo_policy_override is not None:
        repos = repo_policy_override
    elif denied_placements is not None:
        repos = {REPO_KEY: {"local_only": False, "repo_class": "normal", "denied_placements": list(denied_placements)}}
    else:
        repos = None
    config, snapshot = build_env(ratings, lanes, accounts, repos=repos)
    config["limits"] = _limits_doc(cloud=cloud, hosts=hosts, extra=extra_limits)
    config["orca_remote"] = orca_remote(agents=("codex",), repo=REPO_KEY)
    if remote_load is not None:
        snapshot["remote_load"] = remote_load
    writer = {"writer": verified_writer("anthropic")} if task_type == "review" else {}
    node = {
        **make_node(task_type=task_type, risk="small", repo=REPO_KEY, **writer),
        "est_lines": 45,
        "owned_files": ["src/app.py"],
    }
    if data_level is not None:
        node["data_level"] = data_level
    return node, config, snapshot


def _jsonl(*events: dict) -> str:
    return "\n".join(json.dumps(ev) for ev in events) + "\n"


class CodexCloudRoutingAndConcurrencyTests(unittest.TestCase):
    def test_uncapped_pure_cloud_routing_and_remote_load_exemption(self) -> None:
        self.assertIn("codex_cloud", route.PURE_VENDOR_CLOUD_PLACEMENTS)
        self.assertIn("codex_cloud", route.OFF_REMOTE_HOST_PLACEMENTS)
        self.assertIn("codex_cloud", route.DELIVERABLE_REVIEW_PLACEMENTS)
        self.assertTrue(route._review_placement_deliverable({"placement": "codex_cloud", "agent": "codex"}, None))
        self.assertEqual(remote_dispatch.CODEX_CLOUD_PLACEMENT, "codex_cloud")
        self.assertIn("codex_cloud", remote_dispatch._IMMUTABLE_BASE_PLACEMENTS)
        self.assertIn("codex_cloud", policy.DENIABLE_PLACEMENTS)
        self.assertIn("codex_cloud", exec_local_report._KNOWN_REMOTE_PLACEMENTS)
        self.assertNotIn("codex_cloud", readings.DEFAULT_PLACEMENT_EXEC_HOST)

        host_pool = {"host-peer": {"placements": ["remote-a", "agy_cloud"], "max_total": 2, "max_heavy": 1}}
        hot_load = {"host": "remote-a", "state": "ok", "load_1m": 9.5, "taken_at": NOW, "reason": None}
        for cloud_val in ("OMIT", None):
            with self.subTest(cloud=cloud_val):
                limits = _limits_doc(cloud=cloud_val, hosts=host_pool)
                parsed, err = route._parse_plane_caps(limits)
                self.assertIsNone(err)
                mapped, map_err = route._parse_host_mapped_placements(limits)
                self.assertIsNone(map_err)
                self.assertTrue(route._is_uncapped_pure_vendor_cloud("codex_cloud", parsed, host_mapped_placements=mapped))
                for task_type in ("implement", "review"):
                    node, cfg, snap = _route_env(
                        [
                            ("codex-cloud", "codex_cloud", "codex", "openai", "gpt-6.3-astra", 0),
                            ("codex-remote", "remote-a", "codex", "openai", "gpt-6.3-astra", 1),
                        ],
                        task_type=task_type,
                        cloud=cloud_val,
                        hosts=host_pool,
                        remote_load=hot_load,
                    )
                    res = route.route(
                        node, cfg, snap, NOW,
                        inflight_by_lane={"codex-cloud": 12, "codex-remote": 1},
                        inflight_by_plane={"cloud": 12, "remote": 1},
                    )
                    self.assertEqual((res.get("lane_id"), res.get("placement")), ("codex-cloud", "codex_cloud"), res)
                    excl = {(e["cand"].split("/")[0], e["reason"]) for e in res["excluded"]}
                    self.assertIn(("codex-remote", route.REMOTE_HOST_LOAD_EXCLUSION), excl)
                    self.assertNotIn(("codex-cloud", route.REMOTE_HOST_LOAD_EXCLUSION), excl)
                    self.assertNotIn(("codex-cloud", "plane_inflight_cap"), excl)

    def test_slots_and_rework_decoupled_from_remote_host_pool(self) -> None:
        with config_test_dir() as td:
            cfg_dir = Path(os.path.realpath(td)) / "cfg"
            cfg_dir.mkdir(mode=0o700)
            limits = _limits_doc(
                cloud=None,
                hosts={"host-peer": {"placements": ["remote-a", "agy_cloud"], "max_total": 2, "max_heavy": 1}},
            )
            lanes = {"lanes": [make_lane("codex-cloud", agent="codex", placement="codex_cloud", priority=0, account_lane="codex")]}
            (cfg_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")
            (cfg_dir / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
            write_synthetic_repo_policy(cfg_dir, REPO_KEY)

            self.assertTrue(rework_writer._remote_load_can_clear(["codex-cloud/gpt-6.3-astra"], cfg_dir))
            specs = [(0, "item-1", {"placement_constraint": "codex_cloud"})]
            self.assertEqual(dispatch.count_cloud_eligible_specs(specs, REPO_KEY, str(cfg_dir), data_level="normal"), 1)

            caps = slots.load_caps(config_dir=cfg_dir)
            self.assertFalse(slots.placement_has_host("codex_cloud", config_dir=cfg_dir))
            self.assertFalse(slots.placement_takes_cap_seat("codex_cloud", caps=caps))

    def test_codex_cloud_requires_codex_and_policy_phi_local_only_guards(self) -> None:
        self.assertIsNone(route.remote_dispatch_exclusion("codex", "codex_cloud"))
        for bad_agent in ("agy", "grok", "claude", "cursor", "vm"):
            self.assertEqual(route.remote_dispatch_exclusion(bad_agent, "codex_cloud"), "codex_cloud_requires_codex")
            self.assertIn(
                "remote_dispatch_exclusion:codex_cloud_requires_codex",
                doctor._lane_exclusion_rules(bad_agent, "codex_cloud", {}),
            )
        self.assertEqual(doctor._lane_exclusion_rules("codex", "codex_cloud", {}), ())

        for agent, fam, model, want_reason in (
            ("grok", "xai", "grok-4.7", "codex_cloud_requires_codex"),
            ("agy", "google", "gemini-4-neon", "agent_placement_banned"),
            ("claude", "anthropic", "claude-sonnet-4-6", "agent_placement_banned"),
            ("cursor", "openai", "composer-2", "agent_placement_banned"),
        ):
            with self.subTest(agent=agent):
                node, cfg, snap = _route_env([(f"{agent}-cc", "codex_cloud", agent, fam, model, 0)], cloud=None)
                res = route.route(node, cfg, snap, NOW)
                self.assertIsNone(res.get("placement"), res)
                self.assertTrue(any(e["reason"] == want_reason for e in res["excluded"]), res)

        # denied_placements blocks codex_cloud cleanly and falls back to codex-local
        node, cfg, snap = _route_env(
            [
                ("codex-cloud", "codex_cloud", "codex", "openai", "gpt-6.3-astra", 0),
                ("codex-local", "local", "codex", "openai", "gpt-6.3-astra", 1),
            ],
            cloud=None,
            denied_placements=["codex_cloud"],
        )
        res = route.route(node, cfg, snap, NOW)
        self.assertEqual((res.get("lane_id"), res.get("placement")), ("codex-local", "local"), res)
        self.assertTrue(
            any(e["cand"].startswith("codex-cloud") and e["reason"] == policy.PLACEMENT_DENIED_BY_POLICY_REASON
                for e in res["excluded"]),
            res,
        )

        # local_only keeps codex-local allowed (native_cloud_local_ban does NOT ban codex) and blocks codex_cloud
        node_lo, cfg_lo, snap_lo = _route_env(
            [
                ("codex-cloud", "codex_cloud", "codex", "openai", "gpt-6.3-astra", 0),
                ("codex-local", "local", "codex", "openai", "gpt-6.3-astra", 1),
            ],
            cloud=None,
            repo_policy_override={REPO_KEY: {"local_only": True, "repo_class": "local_only"}},
        )
        res_lo = route.route(node_lo, cfg_lo, snap_lo, NOW)
        self.assertEqual((res_lo.get("lane_id"), res_lo.get("placement")), ("codex-local", "local"), res_lo)
        self.assertTrue(any(e["cand"].startswith("codex-cloud") and e["reason"] == "local_only" for e in res_lo["excluded"]))

        # PHI refuses ALL models including codex_cloud
        node_phi, cfg_phi, snap_phi = _route_env(
            [("codex-cloud", "codex_cloud", "codex", "openai", "gpt-6.3-astra", 0)],
            cloud=None,
            repo_policy_override={REPO_KEY: {"local_only": True, "repo_class": "phi"}},
        )
        res_phi = route.route(node_phi, cfg_phi, snap_phi, NOW)
        self.assertIsNone(res_phi.get("placement"))
        self.assertEqual(res_phi.get("reason"), policy.DATA_LEVEL_NO_MODEL_REASON)

    def test_codex_cloud_oauth_lane_routing_keyallow_and_dispatch_validation(self) -> None:
        # Real-shape OAuth reading rows alongside non-oauth rows:
        # route.py selects codex_cloud with key="oauth" and account="acct-cloud-1" (no launch_model).
        rating = {
            **make_rating(
                "rate-codex-oauth",
                task_type="implement",
                agent="codex",
                family="openai",
                group="openai",
                model="gpt-6.3-astra",
                priority=0,
            ),
            "tier": "S",
            "launch_model": "gw/codex/gpt-6.3-astra",
        }
        cc_oauth_lane = {
            **make_lane(
                "codex-cloud-oauth",
                agent="codex",
                placement="codex_cloud",
                priority=0,
                account_lane="codex",
                key="oauth",
            ),
            "account_ref": "acct-cloud-1",
        }
        remote_gw_lane = make_lane(
            "codex-remote-gw",
            agent="codex",
            placement="remote-a",
            priority=1,
            account_lane="codex",
            key="gateway",
        )
        oauth_acct = {
            **make_account("acct-cloud-1", lane="codex", family="openai", group="openai", paid=False, windows={"5h": 80, "7d": 70}),
            "account_source": "orca_oauth",
        }
        non_oauth_acct = make_account("acct-gw-1", lane="codex", family="openai", group="openai", paid=False, windows={"5h": 90, "7d": 90})

        config, snapshot = build_env(
            [rating],
            [cc_oauth_lane, remote_gw_lane],
            [oauth_acct, non_oauth_acct],
            key_allow=[{"lane": "codex", "key": "gateway", "accounts": ["acct-gw-1"], "models": ["gpt-6.3-astra"]}],
        )
        config["limits"] = _limits_doc(cloud=None)
        config["orca_remote"] = orca_remote(agents=("codex",), repo=REPO_KEY)
        snapshot["capacity_fresh"] = True
        node = {**make_node(task_type="implement", risk="small", repo=REPO_KEY), "est_lines": 40, "owned_files": ["src/app.py"]}

        res = route.route(node, config, snapshot, NOW)
        self.assertEqual((res.get("lane_id"), res.get("placement"), res.get("account")), ("codex-cloud-oauth", "codex_cloud", "acct-cloud-1"), res)
        self.assertNotIn("launch_model", res)
        self.assertFalse(any(e["reason"] == "oauth_lane_forbids_paid" for e in res["excluded"]), res)
        self.assertFalse(
            any(e["cand"].startswith("codex-cloud-oauth/gpt-6.3-astra/acct-cloud-1") and e["reason"] == "oauth_account_source_mismatch"
                for e in res["excluded"]),
            res,
        )

        # keyallow.extract_lane_keys succeeds (does not return None) for codex_cloud + key="oauth".
        extracted = keyallow.extract_lane_keys(config["lanes"])
        self.assertEqual(extracted, {"codex": ("gateway",)})
        self.assertEqual(keyallow.extract_lane_keys({"lanes": [cc_oauth_lane]}), {})

        # Paid account on codex_cloud oauth lane is rejected with oauth_lane_forbids_paid.
        paid_oauth_acct = {
            **make_account("acct-cloud-1", lane="codex", family="openai", group="openai", paid=True, windows={"balance": 50}),
            "account_source": "orca_oauth",
        }
        cfg_paid, snap_paid = build_env([rating], [cc_oauth_lane], [paid_oauth_acct], paid_accounts={"openai": ["acct-cloud-1"]})
        cfg_paid["limits"] = _limits_doc(cloud=None)
        snap_paid["capacity_fresh"] = True
        res_paid = route.route(node, cfg_paid, snap_paid, NOW)
        self.assertIsNone(res_paid.get("placement"), res_paid)
        self.assertIn({"cand": "codex-cloud-oauth/gpt-6.3-astra/acct-cloud-1", "reason": "oauth_lane_forbids_paid"}, res_paid["excluded"])

        # Missing account_source="orca_oauth" on codex_cloud oauth lane is rejected with oauth_account_source_mismatch.
        no_src_acct = make_account("acct-cloud-1", lane="codex", family="openai", group="openai", paid=False, windows={"5h": 80, "7d": 70})
        cfg_ns, snap_ns = build_env([rating], [cc_oauth_lane], [no_src_acct])
        cfg_ns["limits"] = _limits_doc(cloud=None)
        snap_ns["capacity_fresh"] = True
        res_ns = route.route(node, cfg_ns, snap_ns, NOW)
        self.assertIsNone(res_ns.get("placement"), res_ns)
        self.assertIn({"cand": "codex-cloud-oauth/gpt-6.3-astra/acct-cloud-1", "reason": "oauth_account_source_mismatch"}, res_ns["excluded"])

        # _is_invalid_oauth_lane still rejects other agents and other placements with key="oauth".
        self.assertFalse(route._is_invalid_oauth_lane(cc_oauth_lane))
        for bad_agent in ("claude", "cursor", "agy", "grok"):
            bad = make_lane(f"{bad_agent}-oauth", agent=bad_agent, placement="codex_cloud", key="oauth")
            self.assertTrue(route._is_invalid_oauth_lane(bad), bad_agent)
            self.assertIsNone(keyallow.extract_lane_keys({"lanes": [bad]}), bad_agent)
        for bad_pl in ("vm_pro", "vm_free", "claude_cloud", "cursor_cloud", "agy_cloud", "agy_native_cloud"):
            bad = make_lane(f"codex-oauth-{bad_pl}", agent="codex", placement=bad_pl, key="oauth")
            self.assertTrue(route._is_invalid_oauth_lane(bad), bad_pl)
            self.assertIsNone(keyallow.extract_lane_keys({"lanes": [bad]}), bad_pl)

        # dispatch._non_paid_launch_error (dispatch.py:396) accepts codex_cloud + key="oauth" + paid=False + no launch_model.
        consumed = {
            "lane": "codex-cloud-oauth",
            "agent": "codex",
            "family": "openai",
            "model": "gpt-6.3-astra",
            "effort": "high",
            "account": "acct-cloud-1",
            "group": "openai",
            "paid": False,
        }
        with patch.object(dispatch, "_policy_doc", return_value=(config["lanes"], None)):
            self.assertIsNone(dispatch._non_paid_launch_error([rating], consumed, "implement", "small"))
            self.assertEqual(
                dispatch._non_paid_launch_error([rating], {**consumed, "launch_model": "gw/codex/gpt-6.3-astra"}, "implement", "small"),
                "route_launch_model_mismatch",
            )


class CodexCloudArgvEnvAndConfigValidationTests(unittest.TestCase):
    def test_argv_strips_gateway_prefix_and_forbids_rejected_cloud_flags(self) -> None:
        argv = remote_dispatch.build_codex_cloud_argv(
            "codex",
            "Goal: ship feature",
            model="gpt-6.3-astra",
            launch_model="gw/codex/gpt-6.3-astra",
            env_id="env_synth_01",
        )
        self.assertEqual(
            argv,
            ["codex", "exec", "--cloud", "--json", "-m", "gpt-6.3-astra", "--env", "env_synth_01", "Goal: ship feature"],
        )
        argv_provider = remote_dispatch.build_codex_cloud_argv(
            "codex",
            "Goal: review diff",
            model="openai/gpt-6.2-sol",
        )
        self.assertEqual(
            argv_provider,
            ["codex", "exec", "--cloud", "--json", "-m", "gpt-6.2-sol", "Goal: review diff"],
        )
        for exact_flag in ("-c", "--sandbox", "--profile"):
            self.assertNotIn(exact_flag, argv)
            self.assertNotIn(exact_flag, argv_provider)
        for forbidden in ("model_reasoning_effort", "service_tier", "--sandbox", "--profile"):
            self.assertFalse(any(forbidden in tok for tok in argv), (forbidden, argv))
            self.assertFalse(any(forbidden in tok for tok in argv_provider), (forbidden, argv_provider))

    def test_isolated_codex_home_env_never_mutates_os_environ(self) -> None:
        before_home = os.environ.get("CODEX_HOME")
        with patch.dict(os.environ, {"CODEX_HOME": "/ambient/should-not-leak", "CODEX_PROFILE": "bad-prof"}, clear=False):
            child_env = remote_dispatch.build_codex_cloud_env("/isolated/acct-cloud-1")
            self.assertEqual(child_env["CODEX_HOME"], "/isolated/acct-cloud-1")
            self.assertNotIn("CODEX_PROFILE", child_env)
            self.assertEqual(os.environ["CODEX_HOME"], "/ambient/should-not-leak")
            self.assertEqual(os.environ["CODEX_PROFILE"], "bad-prof")
        self.assertEqual(os.environ.get("CODEX_HOME"), before_home)

    def test_config_validation_rejects_missing_symlink_traversal_and_bad_env_id(self) -> None:
        with config_test_dir() as td:
            root = Path(os.path.realpath(td))
            wt = root / "worktree"
            wt.mkdir()
            h1 = root / "homes" / "acct-cloud-1"
            h2 = root / "homes" / "acct-cloud-2"
            h1.mkdir(parents=True)
            h2.mkdir(parents=True)
            sym_home = root / "homes" / "sym-home"
            sym_home.symlink_to(h1)
            sym_parent = root / "sym-parent"
            sym_parent.symlink_to(root / "homes")
            not_a_dir = root / "not-a-dir"
            not_a_dir.write_text("file", encoding="utf-8")

            # Missing codex_homes / account_homes
            with self.assertRaises(exec_local.ExecLocalError) as exc_missing:
                exec_local_config.parse_codex_cloud_lane_config({"worktree": str(wt)})
            self.assertEqual(exc_missing.exception.code, "missing_codex_home")

            # Symlinked CODEX_HOME
            with self.assertRaises(exec_local.ExecLocalError) as exc_sym:
                exec_local_config.parse_codex_cloud_lane_config({"worktree": str(wt), "codex_homes": [str(sym_home)]})
            self.assertEqual(exc_sym.exception.code, "invalid_codex_home")

            # Symlink ancestor in CODEX_HOME
            with self.assertRaises(exec_local.ExecLocalError) as exc_sym_p:
                exec_local_config.parse_codex_cloud_lane_config(
                    {"worktree": str(wt), "codex_homes": [str(sym_parent / "acct-cloud-1")]},
                )
            self.assertEqual(exc_sym_p.exception.code, "invalid_codex_home")

            # Parent traversal '..'
            with self.assertRaises(exec_local.ExecLocalError) as exc_dotdot:
                exec_local_config.parse_codex_cloud_lane_config(
                    {"worktree": str(wt), "codex_homes": [f"{root}/homes/../homes/acct-cloud-1"]},
                )
            self.assertEqual(exc_dotdot.exception.code, "invalid_codex_home")

            # Non-directory CODEX_HOME
            with self.assertRaises(exec_local.ExecLocalError) as exc_file:
                exec_local_config.parse_codex_cloud_lane_config({"worktree": str(wt), "codex_homes": [str(not_a_dir)]})
            self.assertEqual(exc_file.exception.code, "invalid_codex_home")

            # Non-existent CODEX_HOME
            with self.assertRaises(exec_local.ExecLocalError) as exc_nonexist:
                exec_local_config.parse_codex_cloud_lane_config(
                    {"worktree": str(wt), "codex_homes": [str(root / "homes" / "does-not-exist")]},
                )
            self.assertEqual(exc_nonexist.exception.code, "invalid_codex_home")

            # Invalid env_id charset
            with self.assertRaises(exec_local.ExecLocalError) as exc_env:
                exec_local_config.parse_codex_cloud_lane_config(
                    {"worktree": str(wt), "codex_homes": [str(h1)], "env_id": "-bad env;id"},
                )
            self.assertEqual(exc_env.exception.code, "invalid_codex_env_id")

            # Valid accounts_root + account_ids and account_homes selection / fallback rotation
            cfg = exec_local_config.parse_codex_cloud_lane_config(
                {
                    "worktree": str(wt),
                    "accounts_root": str(root / "homes"),
                    "account_ids": ["acct-cloud-1", "acct-cloud-2"],
                    "env_id_by_repo": {REPO_KEY: "env_synth_02"},
                },
                repo=REPO_KEY,
            )
            self.assertEqual(cfg.env_id, "env_synth_02")
            self.assertEqual(cfg.codex_homes, (str(h1), str(h2)))

            class _FakeDispatch:
                def __init__(self, acct, attempt=1, selected=None):
                    self.account_handle = acct
                    self.selected_account = selected
                    self.task_id = "t-rot"
                    self.node_id = "n-rot"
                    self.attempt_id = attempt

            self.assertEqual(remote_dispatch.resolve_codex_cloud_home(cfg, _FakeDispatch("acct-cloud-2"))[0], str(h2))
            self.assertEqual(
                remote_dispatch.resolve_codex_cloud_home(cfg, _FakeDispatch("acct-other", selected="acct-cloud-1"))[0],
                str(h1),
            )
            pick1, err1 = remote_dispatch.resolve_codex_cloud_home(cfg, _FakeDispatch("acct-unmapped", attempt=1))
            pick2, err2 = remote_dispatch.resolve_codex_cloud_home(cfg, _FakeDispatch("acct-unmapped", attempt=2))
            self.assertIsNone(err1)
            self.assertIsNone(err2)
            self.assertEqual({pick1, pick2}, {str(h1), str(h2)})

            # account_homes only without fallback fails closed for unmapped account
            cfg_strict = exec_local_config.parse_codex_cloud_lane_config(
                {"worktree": str(wt), "account_homes": {"acct-cloud-1": str(h1)}},
                repo=REPO_KEY,
            )
            self.assertEqual(
                remote_dispatch.resolve_codex_cloud_home(cfg_strict, _FakeDispatch("acct-unmapped")),
                (None, "missing_codex_home"),
            )

    def test_worker_identity_config_parsing_inheritance_defaults_and_rejection(self) -> None:
        default_email = mail_address("noreply", "users.noreply.github.com")
        custom_email = mail_address("bot-cc", "example.test")
        orca_email = mail_address("bot-orca", "example.test")
        with config_test_dir() as td:
            root = Path(os.path.realpath(td))
            cfg_dir = root / "cfg"
            cfg_dir.mkdir(mode=0o700)
            wt = root / "worktree"
            wt.mkdir()
            h1 = root / "homes" / "acct-cloud-1"
            h1.mkdir(parents=True)

            # 1. Defaults to Workro + noreply address when omitted
            cfg_default = exec_local_config.parse_codex_cloud_lane_config(
                {"worktree": str(wt), "codex_homes": [str(h1)]},
            )
            self.assertEqual(cfg_default.identity_name, "Workro")
            self.assertEqual(cfg_default.identity_email, default_email)

            # 2. Accepts explicit valid worker_identity
            cfg_custom = exec_local_config.parse_codex_cloud_lane_config(
                {
                    "worktree": str(wt),
                    "codex_homes": [str(h1)],
                    "worker_identity": {"name": "Workro CI", "email": custom_email},
                },
            )
            self.assertEqual(cfg_custom.identity_name, "Workro CI")
            self.assertEqual(cfg_custom.identity_email, custom_email)

            # 3. Inherits fallback_worker_identity (orca.worker_identity) when lane omits worker_identity
            cfg_inherited = exec_local_config.parse_codex_cloud_lane_config(
                {"worktree": str(wt), "codex_homes": [str(h1)]},
                fallback_worker_identity={"name": "Workro Orca", "email": orca_email},
            )
            self.assertEqual(cfg_inherited.identity_name, "Workro Orca")
            self.assertEqual(cfg_inherited.identity_email, orca_email)

            # Explicit lane worker_identity takes precedence over fallback
            cfg_override = exec_local_config.parse_codex_cloud_lane_config(
                {
                    "worktree": str(wt),
                    "codex_homes": [str(h1)],
                    "worker_identity": {"name": "Workro CI", "email": custom_email},
                },
                fallback_worker_identity={"name": "Workro Orca", "email": orca_email},
            )
            self.assertEqual((cfg_override.identity_name, cfg_override.identity_email), ("Workro CI", custom_email))

            # Malformed fallback falls back cleanly to default
            cfg_bad_fb = exec_local_config.parse_codex_cloud_lane_config(
                {"worktree": str(wt), "codex_homes": [str(h1)]},
                fallback_worker_identity={"name": "Bad$(id)", "email": "not-an-email"},
            )
            self.assertEqual((cfg_bad_fb.identity_name, cfg_bad_fb.identity_email), ("Workro", default_email))

            # 4. load_codex_cloud_config inherits doc["orca"]["worker_identity"] from local-exec.json
            local_exec = {
                "orca": {"worker_identity": {"name": "Workro Orca", "email": orca_email}},
                "remote_dispatch_by_lane": {
                    "codex-cloud": {"worktree": str(wt), "codex_homes": [str(h1)]},
                },
            }
            (cfg_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")
            loaded, err = exec_local_config.load_codex_cloud_config(config_dir=cfg_dir)
            self.assertIsNone(err)
            self.assertIsNotNone(loaded)
            self.assertEqual((loaded.identity_name, loaded.identity_email), ("Workro Orca", orca_email))

            # 5. Rejects malformed, injection, control-char, angle-bracket, bad-email, and secret worker_identity
            secret_tok = "sk" + "-" + "0123456789abcdef0123"
            bad_identities = (
                "not-a-dict",
                {},
                {"name": "Workro"},
                {"email": custom_email},
                {"name": "Workro", "email": custom_email, "extra": "x"},
                {"name": "", "email": custom_email},
                {"name": " Workro ", "email": custom_email},
                {"name": "Workro\nInjected", "email": custom_email},
                {"name": "Workro <x>", "email": custom_email},
                {"name": "Workro$(id)", "email": custom_email},
                {"name": 'Workro"; rm -rf /', "email": custom_email},
                {"name": "Workro`id`", "email": custom_email},
                {"name": secret_tok, "email": custom_email},
                {"name": "Workro", "email": "not-an-email"},
                {"name": "Workro", "email": f"{custom_email};id"},
                {"name": "Workro", "email": f"<{custom_email}>"},
                {"name": "Workro", "email": mail_address(secret_tok, "example.test")},
            )
            for bad in bad_identities:
                with self.subTest(bad_identity=bad):
                    with self.assertRaises(exec_local.ExecLocalError) as ctx:
                        exec_local_config.parse_codex_cloud_lane_config(
                            {"worktree": str(wt), "codex_homes": [str(h1)], "worker_identity": bad},
                        )
                    self.assertEqual(ctx.exception.code, "invalid_codex_worker_identity")

    def test_codex_cloud_implement_instructions_enforce_neutral_identity(self) -> None:
        base_sha = "a" * 40
        branch = "workro/t-ident"
        default_email = mail_address("noreply", "users.noreply.github.com")
        text = remote_dispatch._codex_cloud_implement_instructions(branch, base_sha)
        self.assertIn(f'git config user.name "Workro" && git config user.email "{default_email}"', text)
        self.assertIn('GIT_AUTHOR_NAME="Workro"', text)
        self.assertIn(f'GIT_AUTHOR_EMAIL="{default_email}"', text)
        self.assertIn('GIT_COMMITTER_NAME="Workro"', text)
        self.assertIn(f'GIT_COMMITTER_EMAIL="{default_email}"', text)
        self.assertIn("Co-authored-by:", text)
        self.assertIn(f"git log --format='%an <%ae> | %cn <%ce>' {base_sha}..HEAD", text)
        self.assertIn(f"Workro <{default_email}>", text)
        self.assertIn("BEFORE `git push`", text)

        custom_email = mail_address("ci-bot", "example.test")
        custom_text = remote_dispatch._codex_cloud_implement_instructions(
            branch, base_sha, identity_name="CI Bot", identity_email=custom_email,
        )
        self.assertIn(f'git config user.name "CI Bot" && git config user.email "{custom_email}"', custom_text)
        self.assertIn(f'GIT_AUTHOR_EMAIL="{custom_email}"', custom_text)
        self.assertIn(f'GIT_COMMITTER_EMAIL="{custom_email}"', custom_text)

        with self.assertRaises(exec_local.ExecLocalError) as bad_ctx:
            remote_dispatch._codex_cloud_implement_instructions(
                branch, base_sha, identity_name="Bad$(id)", identity_email=custom_email,
            )
        self.assertEqual(bad_ctx.exception.code, "invalid_codex_worker_identity")


class CodexCloudExecutionWriterAndReviewerTests(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.bare_origin = self.root / "origin.git"
        subprocess.run(["git", "clone", "--bare", "-q", str(self.repo_dir), str(self.bare_origin)], check=True)
        self.worktree = self.root / "codex-wt"
        subprocess.run(["git", "clone", "-q", str(self.bare_origin), str(self.worktree)], check=True)
        self.pusher = self.root / "pusher"
        subprocess.run(["git", "clone", "-q", str(self.bare_origin), str(self.pusher)], check=True)
        self.git(self.pusher, "config", "user.name", exec_local_config.CODEX_CLOUD_DEFAULT_IDENTITY_NAME)
        self.git(self.pusher, "config", "user.email", exec_local_config.CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL)

        self.homes_root = self.root / "codex-homes"
        self.home_1 = self.homes_root / "acct-cloud-1"
        self.home_2 = self.homes_root / "acct-cloud-2"
        self.home_1.mkdir(parents=True)
        self.home_2.mkdir(parents=True)
        write_synthetic_repo_policy(self.config_dir, self.REPO)
        self._write_codex_local_exec()

    def _write_codex_local_exec(self, codex_lane_cfg: dict | None = None, *, include_agy: bool = False) -> None:
        doc = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        doc["repo_push_urls"] = {self.REPO: self.bare_origin.as_uri()}
        by_lane: dict = {}
        if include_agy:
            doc["remote_dispatch"] = {
                "script": str(FAKE_SCRIPT),
                "host": "host-peer",
                "worktree": str(self.repo_dir),
                "where": "cloud",
                "wait_timeout_s": 60,
            }
            by_lane["agy-native"] = {
                "script": str(FAKE_SCRIPT),
                "host": None,
                "worktree": str(self.repo_dir),
                "where": "cloud",
            }
        by_lane["codex-cloud"] = (
            codex_lane_cfg
            if codex_lane_cfg is not None
            else {
                "codex_bin": "codex",
                "worktree": str(self.worktree),
                "env_id": "env_synth_01",
                "account_homes": {
                    "acct-cloud-1": str(self.home_1),
                    "acct-cloud-2": str(self.home_2),
                },
                "codex_homes": [str(self.home_1), str(self.home_2)],
                "wait_timeout_s": 120,
            }
        )
        doc["remote_dispatch_by_lane"] = by_lane
        (self.config_dir / "local-exec.json").write_text(json.dumps(doc), encoding="utf-8")

    def _record(self, **overrides) -> exec_local.DispatchRecord:
        base = dict(
            node_id="n-cc",
            task_id="t-cc",
            attempt_id=1,
            lane="codex-cloud",
            agent="codex",
            model="gpt-6.3-astra",
            effort="high",
            account_handle="acct-cloud-2",
            target_repo_key=self.REPO,
            base_sha=self.base_sha,
            owned_files=("src/app.py",),
            spec_text="Goal: implement codex cloud feature",
            node_type="implement",
            family="openai",
            fence=1,
        )
        base.update(overrides)
        return exec_local.DispatchRecord(**base)

    def _push_commit_on_branch(self, branch: str, content: str, msg: str = "Cloud commit") -> str:
        self.git(self.pusher, "checkout", "-q", "--detach", self.base_sha)
        (self.pusher / "src" / "app.py").write_text(content, encoding="utf-8")
        self.git(self.pusher, "add", "src/app.py")
        self.git(
            self.pusher,
            "-c", f"user.name={exec_local_config.CODEX_CLOUD_DEFAULT_IDENTITY_NAME}",
            "-c", f"user.email={exec_local_config.CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL}",
            "commit", "-qm", msg,
        )
        sha = self.git(self.pusher, "rev-parse", "HEAD")
        self.git(self.pusher, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        return sha

    def test_coexistence_with_agy_lane_in_local_exec_json(self) -> None:
        self._write_codex_local_exec(include_agy=True)
        agy_cfg, agy_err = remote_dispatch.load_remote_config(
            config_dir=self.config_dir, check_exec=False, lane="agy-native", repo=self.REPO,
        )
        self.assertIsNone(agy_err)
        self.assertIsNotNone(agy_cfg)
        self.assertEqual(agy_cfg["where"], "cloud")

        cc_cfg, cc_err = exec_local_config.load_codex_cloud_config(
            config_dir=self.config_dir, lane="codex-cloud", repo=self.REPO,
        )
        self.assertIsNone(cc_err)
        self.assertIsNotNone(cc_cfg)
        self.assertEqual(cc_cfg.env_id, "env_synth_01")

    def test_fail_closed_guards_zero_side_effects(self) -> None:
        # 1. Non-codex agent rejected
        for bad_agent in ("agy", "claude", "grok"):
            ledger = Ledger(str(self.root / f"state-bad-{bad_agent}"))
            runner = Mock(side_effect=AssertionError("must not invoke codex"))
            res = remote_dispatch.execute_remote(
                self._record(agent=bad_agent, family="google" if bad_agent == "agy" else "anthropic" if bad_agent == "claude" else "xai"),
                placement="codex_cloud", ledger=ledger,
                handover={"node": "n-cc", "data_level": "normal"},
                config_dir=self.config_dir, runner=runner, now=1700000000.0,
            )
            self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "codex_cloud_requires_codex"))
            runner.assert_not_called()
            self.assertEqual(ledger.read_events(), [])

        # 2. PHI and local_only rejected
        for label, handover, expected_reason in (
            ("phi", {"node": "n-cc", "data_level": "phi"}, policy.DATA_LEVEL_NO_MODEL_REASON),
            ("local_only", {"node": "n-cc", "data_level": "local_only"}, "data_level_local_only"),
        ):
            ledger = Ledger(str(self.root / f"state-{label}"))
            runner = Mock(side_effect=AssertionError("must not invoke codex"))
            res = remote_dispatch.execute_remote(
                self._record(), placement="codex_cloud", ledger=ledger,
                handover=handover, config_dir=self.config_dir, runner=runner, now=1700000001.0,
            )
            self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, expected_reason))
            runner.assert_not_called()
            self.assertEqual(ledger.read_events(), [])

        # 3. denied_placements rejected
        write_synthetic_repo_policy(
            self.config_dir,
            self.REPO,
            entry={"local_only": False, "repo_class": "normal", "source": "fixture", "denied_placements": ["codex_cloud"]},
        )
        ledger_den = Ledger(str(self.root / "state-denied"))
        runner = Mock(side_effect=AssertionError("must not invoke codex"))
        res_den = remote_dispatch.execute_remote(
            self._record(), placement="codex_cloud", ledger=ledger_den,
            handover={"node": "n-cc", "data_level": "normal"},
            config_dir=self.config_dir, runner=runner, now=1700000002.0,
        )
        self.assertEqual((res_den.status, res_den.submitted, res_den.reason), ("rejected", False, policy.PLACEMENT_DENIED_BY_POLICY_REASON))
        runner.assert_not_called()
        write_synthetic_repo_policy(self.config_dir, self.REPO)

        # 4. Origin mismatch rejected
        other_wt = self.root / "other-wt"
        subprocess.run(["git", "clone", "-q", str(self.bare_origin), str(other_wt)], check=True)
        self.git(other_wt, "remote", "set-url", "origin", "https://github.com/org-b/wrong-repo.git")
        self._write_codex_local_exec({
            "codex_bin": "codex",
            "worktree": str(other_wt),
            "codex_homes": [str(self.home_1)],
        })
        ledger_orig = Ledger(str(self.root / "state-origin-mismatch"))
        res_orig = remote_dispatch.execute_remote(
            self._record(), placement="codex_cloud", ledger=ledger_orig,
            handover={"node": "n-cc", "data_level": "normal"},
            config_dir=self.config_dir, runner=runner, now=1700000003.0,
        )
        self.assertEqual((res_orig.status, res_orig.submitted, res_orig.reason), ("rejected", False, "codex_cloud_origin_mismatch"))
        runner.assert_not_called()

    def test_writer_happy_path_branch_verification_and_no_delivery_settlement(self) -> None:
        expected_branch = f"workro/{remote_dispatch._cloud_task('t-cc', 1)}"
        captured: list[dict] = []

        def fake_codex(argv, *, cwd=None, env=None, timeout=None):
            captured.append({"argv": list(argv), "cwd": cwd, "env": dict(env or {}), "timeout": timeout})
            pushed_sha = self._push_commit_on_branch(expected_branch, "print('implemented via codex cloud')\n")
            stdout = _jsonl(
                {"type": "thread.started", "thread_id": "thr_synth_writer_01"},
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": f"Pushed {pushed_sha}"}},
                {"type": "turn.completed"},
            )
            return exec_local.CommandResult(0, stdout, "")

        ledger = Ledger(str(self.root / "state-writer-ok"))
        rec = self._record(model="gpt-6.3-astra")
        expected_did = remote_dispatch._codex_cloud_dispatch_id(rec, None)
        res = remote_dispatch.execute_remote(
            rec,
            placement="codex_cloud",
            ledger=ledger,
            handover={"node": "n-cc", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=fake_codex,
            now=1700000100.0,
        )
        self.assertEqual((res.status, res.submitted, res.exit_code), ("completed", True, 0), res)
        self.assertEqual(res.dispatch_id, expected_did)
        self.assertEqual(res.branch, expected_branch)
        self.assertEqual(len(captured), 1)
        call = captured[0]
        self.assertEqual(call["cwd"], str(self.worktree))
        self.assertEqual(call["env"]["CODEX_HOME"], str(self.home_2))
        self.assertEqual(call["argv"][:6], ["codex", "exec", "--cloud", "--json", "-m", "gpt-6.3-astra"])
        self.assertEqual(call["argv"][6:8], ["--env", "env_synth_01"])
        self.assertNotIn("-c", call["argv"][:-1])
        for bad_flag in ("model_reasoning_effort", "service_tier", "--sandbox", "--profile"):
            self.assertFalse(any(bad_flag in tok for tok in call["argv"][:-1]), (bad_flag, call["argv"]))

        # Ledger is cleanly settled (zero unsettled submits) with matching deterministic sample_ref
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger), 0)
        events = ledger.read_events()
        submit_ev = next(ev for ev in events if ev["type"] == "submit")
        receipt = next(ev for ev in events if ev["type"] == "receipt")
        rel = next(ev for ev in events if ev["type"] == "worker_release")
        self.assertEqual(submit_ev["sample_ref"], expected_did)
        self.assertEqual(receipt["sample_ref"], expected_did)
        self.assertEqual(rel["sample_ref"], expected_did)
        self.assertTrue(submit_ev["reason"].startswith(remote_dispatch._CODEX_CLOUD_BINDING_PREFIX))
        self.assertIn("effort=cloud_default(requested=high)", submit_ev["reason"])
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(receipt["reason"], "pushed")
        self.assertEqual(receipt["placement"], "codex_cloud")
        self.assertTrue(accept._normalize_git_sha(receipt["commit"]))
        self.assertNotEqual(receipt["commit"], self.base_sha)

        # Writer exits 0 without pushing expected branch -> fail-closed codex_cloud_no_delivery and settled
        def fake_no_push(argv, *, cwd=None, env=None, timeout=None):
            stdout = _jsonl(
                {"type": "thread.started", "thread_id": "thr_synth_nopush_01"},
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": "Done"}},
                {"type": "turn.completed"},
            )
            return exec_local.CommandResult(0, stdout, "")

        ledger_np = Ledger(str(self.root / "state-writer-nopush"))
        res_np = remote_dispatch.execute_remote(
            self._record(task_id="t-nopush", node_id="n-nopush"),
            placement="codex_cloud",
            ledger=ledger_np,
            handover={"node": "n-nopush", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=fake_no_push,
            now=1700000110.0,
        )
        self.assertEqual((res_np.status, res_np.submitted, res_np.reason), ("failed", True, "codex_cloud_no_delivery"))
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_np), 0)

    def test_reviewer_jsonl_extraction_verdict_commit_and_grpc_code_7_failure(self) -> None:
        writer_branch = "workro/t-writer-rev"
        writer_tip = self._push_commit_on_branch(writer_branch, "print('reviewed change')\n", msg="Writer change")
        digest, _, diff_err = accept.compute_diff_sha256(self.pusher, self.base_sha, writer_tip)
        self.assertIsNone(diff_err)

        def _seed_writer(ledger: Ledger, review_node: str, *, writer_family="anthropic", writer_agent="claude", writer_model="claude-sonnet-4-6") -> None:
            w_ev = dict(
                node="writer",
                graph="writer",
                feature="writer",
                node_type="implement",
                attempt=1,
                fence=1,
                placement="claude_cloud",
                sample_ref="ctx_writer_rev",
                repo=self.REPO,
                sha=self.base_sha,
                branch=writer_branch,
                agent=writer_agent,
                model=writer_model,
                effort="high",
                account="acct-a1",
                family=writer_family,
                timestamp=1700000200.0,
            )
            ledger.append_many([
                dict(w_ev, type="submit", state="submitted", status="submitted"),
                dict(w_ev, type="receipt", state="completed", status="completed", exit_code=0, commit=writer_tip),
                {"type": "graph_accepted", "node": review_node, "writer_node_id": "writer"},
            ])

        # 1. Happy path: extracts final_answer agent_message (ignoring intermediate commentary), writes verdict file
        verdict_doc = {
            "repo": self.REPO,
            "base": self.base_sha,
            "tip": writer_tip,
            "diff_sha256": digest,
            "verdict": "approve",
        }

        def fake_review_ok(argv, *, cwd=None, env=None, timeout=None):
            stdout = _jsonl(
                {"type": "thread.started", "thread_id": "thr_synth_rev_01"},
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "agent_message", "phase": "commentary", "text": "Inspecting diff..."}},
                {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": f"```json\n{json.dumps(verdict_doc)}\n```"}},
                {"type": "turn.completed"},
            )
            return exec_local.CommandResult(0, stdout, "")

        ledger_ok = Ledger(str(self.root / "state-rev-ok"))
        _seed_writer(ledger_ok, "rev-cc")
        res_ok = remote_dispatch.execute_remote(
            self._record(node_id="rev-cc", task_id="t-rev-ok", node_type="review", owned_files=(), spec_text="Review carefully."),
            placement="codex_cloud",
            ledger=ledger_ok,
            handover={"node": "rev-cc", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=fake_review_ok,
            now=1700000210.0,
        )
        self.assertEqual((res_ok.status, res_ok.submitted, res_ok.exit_code), ("completed", True, 0), res_ok)
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_ok), 0)
        rec_ev = [ev for ev in ledger_ok.read_events() if ev["type"] == "receipt" and ev["node"] == "rev-cc"][-1]
        self.assertEqual(rec_ev["commit"], writer_tip)
        self.assertTrue(rec_ev.get("report_path"))
        verdict_file = Path(ledger_ok.state_dir) / rec_ev["report_path"]
        self.assertTrue(verdict_file.is_file())
        self.assertEqual(json.loads(verdict_file.read_text(encoding="utf-8")), verdict_doc)

        # 2. gRPC code 7 failure handling (fail-closed + settled)
        def fake_grpc7(argv, *, cwd=None, env=None, timeout=None):
            stdout = _jsonl(
                {"type": "thread.started", "thread_id": "thr_synth_grpc7"},
                {"type": "error", "message": "gRPC code 7: PERMISSION_DENIED on cloud account"},
            )
            return exec_local.CommandResult(1, stdout, "Error: gRPC code 7 PERMISSION_DENIED\n")

        ledger_g7 = Ledger(str(self.root / "state-rev-grpc7"))
        _seed_writer(ledger_g7, "rev-g7")
        res_g7 = remote_dispatch.execute_remote(
            self._record(node_id="rev-g7", task_id="t-rev-g7", node_type="review", owned_files=()),
            placement="codex_cloud",
            ledger=ledger_g7,
            handover={"node": "rev-g7", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=fake_grpc7,
            now=1700000220.0,
        )
        self.assertEqual((res_g7.status, res_g7.submitted, res_g7.reason), ("failed", True, "codex_cloud_grpc_permission_denied"))
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_g7), 0)

        # 3. Empty final_answer fails closed
        def fake_empty(argv, *, cwd=None, env=None, timeout=None):
            stdout = _jsonl(
                {"type": "thread.started", "thread_id": "thr_synth_empty"},
                {"type": "turn.started"},
                {"type": "turn.completed"},
            )
            return exec_local.CommandResult(0, stdout, "")

        ledger_emp = Ledger(str(self.root / "state-rev-empty"))
        _seed_writer(ledger_emp, "rev-empty")
        res_emp = remote_dispatch.execute_remote(
            self._record(node_id="rev-empty", task_id="t-rev-empty", node_type="review", owned_files=()),
            placement="codex_cloud",
            ledger=ledger_emp,
            handover={"node": "rev-empty", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=fake_empty,
            now=1700000230.0,
        )
        self.assertEqual((res_emp.status, res_emp.submitted, res_emp.reason), ("failed", True, "codex_cloud_empty_review_output"))
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_emp), 0)

        # 4. Same-family writer/reviewer rejected fail-closed by _commit_recorded_verdict
        ledger_sf = Ledger(str(self.root / "state-rev-samefam"))
        _seed_writer(ledger_sf, "rev-sf", writer_family="openai", writer_agent="codex", writer_model="gpt-6.2-sol")
        res_sf = remote_dispatch.execute_remote(
            self._record(node_id="rev-sf", task_id="t-rev-sf", node_type="review", owned_files=()),
            placement="codex_cloud",
            ledger=ledger_sf,
            handover={"node": "rev-sf", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=fake_review_ok,
            now=1700000240.0,
        )
        self.assertEqual((res_sf.status, res_sf.submitted, res_sf.reason), ("failed", True, "same_family_reviewer"))
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_sf), 0)

    def test_timeout_unknown_submitted_and_collect_recovery(self) -> None:
        def fake_timeout(argv, *, cwd=None, env=None, timeout=None):
            raise subprocess.TimeoutExpired(argv, timeout or 10)

        ledger_to = Ledger(str(self.root / "state-timeout"))
        res_to = remote_dispatch.execute_remote(
            self._record(task_id="t-timeout", node_id="n-timeout"),
            placement="codex_cloud",
            ledger=ledger_to,
            handover={"node": "n-timeout", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=fake_timeout,
            now=1700000300.0,
        )
        self.assertEqual((res_to.status, res_to.submitted, res_to.slot_kept, res_to.reason), ("unknown_submitted", None, True, "codex_cloud_timeout"))
        self.assertGreater(exec_local_config._count_ledger_submitted_unsettled(ledger_to), 0)

        # Crash recovery via collect_remote on an unsettled codex_cloud writer submit
        branch = f"workro/{remote_dispatch._cloud_task('t-rec', 1)}"
        pushed_sha = self._push_commit_on_branch(branch, "print('recovered')\n")
        ledger_rec = Ledger(str(self.root / "state-collect-rec"))
        sub_rec = self._record(task_id="t-rec", node_id="n-rec", branch=branch)
        ledger_rec.append(remote_dispatch._event(
            sub_rec, "codex_cloud", 1700000310.0, "submit",
            state="submitted", status="submitted", sample_ref="thr_synth_rec_01",
            branch=branch, reason="codex_cloud:codex_cloud",
        ))
        ex_rec = exec_local._result_from_dispatch(
            sub_rec, status="submitted", submitted=True, retryable=False, slot_kept=True, dispatch_id="thr_synth_rec_01",
        )
        col = remote_dispatch.collect_remote(
            ex_rec, ledger=ledger_rec, placement="codex_cloud", config_dir=self.config_dir, now=1700000320.0,
        )
        self.assertEqual((col.outcome, col.exit_code, col.commit), ("pushed", 0, pushed_sha))
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_rec), 0)

    def test_stderr_grpc_error_classification_avoids_benign_false_positives(self) -> None:
        ok_stdout = _jsonl(
            {"type": "thread.started", "thread_id": "thr_synth_benign_01"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": "Done"}},
            {"type": "turn.completed"},
        )

        # 1. Parser ignores benign stderr codes (0, HTTP 200, out-of-range, non-gRPC exit/http codes)
        benign_stderr = "info: http status code=200\nexit code=0\n"
        parsed_benign = remote_dispatch.parse_codex_cloud_jsonl(ok_stdout, benign_stderr)
        self.assertTrue(parsed_benign.turn_completed)
        self.assertFalse(parsed_benign.turn_failed)
        self.assertIsNone(parsed_benign.error_message)
        self.assertIsNone(parsed_benign.grpc_error_code)

        for extra_benign in (
            "gRPC code 0\n",
            "gRPC code 200\n",
            "info: http status code=7\n",
            "error: command failed with exit code=1\n",
            "error: http status code=200\n",
        ):
            with self.subTest(benign_stderr=extra_benign):
                self.assertIsNone(remote_dispatch.parse_codex_cloud_jsonl(ok_stdout, extra_benign).grpc_error_code)

        # End-to-end writer run with benign stderr + rc=0 + turn.completed succeeds (no false fail-closed)
        benign_branch = f"workro/{remote_dispatch._cloud_task('t-benign', 1)}"

        def fake_benign_ok(argv, *, cwd=None, env=None, timeout=None):
            self._push_commit_on_branch(benign_branch, "print('benign stderr ok')\n")
            return exec_local.CommandResult(0, ok_stdout, benign_stderr)

        ledger_ok = Ledger(str(self.root / "state-benign-stderr"))
        res_ok = remote_dispatch.execute_remote(
            self._record(task_id="t-benign", node_id="n-benign"),
            placement="codex_cloud",
            ledger=ledger_ok,
            handover={"node": "n-benign", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=fake_benign_ok,
            now=1700000400.0,
        )
        self.assertEqual((res_ok.status, res_ok.submitted, res_ok.exit_code, res_ok.reason), ("completed", True, 0, None), res_ok)
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_ok), 0)

        # 2. Real gRPC errors still fail closed with codex_cloud_grpc_permission_denied / codex_cloud_grpc_error_<N>
        partial_stdout = _jsonl({"type": "thread.started", "thread_id": "thr_synth_grpc_fail"})
        cases = (
            ("grpc7_rc0", 0, ok_stdout, "Error: gRPC code 7\n", 7, "codex_cloud_grpc_permission_denied"),
            ("perm_rc0", 0, ok_stdout, "request rejected: PERMISSION_DENIED\n", 7, "codex_cloud_grpc_permission_denied"),
            ("status_code7_rc1", 1, partial_stdout, "status: code=7\n", 7, "codex_cloud_grpc_permission_denied"),
            ("grpc14_rc0", 0, ok_stdout, "transport failure: gRPC code 14\n", 14, "codex_cloud_grpc_error_14"),
            ("grpc14_rc1", 1, partial_stdout, "gRPC code 14\n", 14, "codex_cloud_grpc_error_14"),
            (
                "json_error_code14",
                0,
                _jsonl(
                    {"type": "thread.started", "thread_id": "thr_synth_json_err"},
                    {"type": "error", "message": "upstream unavailable code=14"},
                ),
                "",
                14,
                "codex_cloud_grpc_error_14",
            ),
        )
        for idx, (label, rc, stdout_txt, stderr_txt, want_code, want_reason) in enumerate(cases):
            with self.subTest(case=label):
                parsed = remote_dispatch.parse_codex_cloud_jsonl(stdout_txt, stderr_txt)
                self.assertEqual(parsed.grpc_error_code, want_code)

                def _make_runner(rc_val: int, out_val: str, err_val: str):
                    def _run(argv, *, cwd=None, env=None, timeout=None):
                        return exec_local.CommandResult(rc_val, out_val, err_val)
                    return _run

                ledger_err = Ledger(str(self.root / f"state-grpc-{label}"))
                res_err = remote_dispatch.execute_remote(
                    self._record(task_id=f"t-grpc-{idx}", node_id=f"n-grpc-{idx}"),
                    placement="codex_cloud",
                    ledger=ledger_err,
                    handover={"node": f"n-grpc-{idx}", "data_level": "normal"},
                    config_dir=self.config_dir,
                    runner=_make_runner(rc, stdout_txt, stderr_txt),
                    now=1700000410.0 + idx,
                )
                self.assertEqual((res_err.status, res_err.submitted, res_err.reason), ("failed", True, want_reason), res_err)
                self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_err), 0)

    def test_ledger_lock_released_during_codex_cloud_exec_and_pre_spawn_submit_visible(self) -> None:
        state_dir = str(self.root / "state-concurrent-lock")
        ledger = Ledger(state_dir)
        rec = self._record(task_id="t-conc", node_id="n-conc", effort="medium")
        expected_branch = f"workro/{remote_dispatch._cloud_task('t-conc', 1)}"
        expected_did = remote_dispatch._codex_cloud_dispatch_id(rec, None)

        runner_entered = threading.Event()
        allow_finish = threading.Event()
        result_box: list[exec_local.ExecutionResult] = []
        err_box: list[BaseException] = []

        def slow_codex(argv, *, cwd=None, env=None, timeout=None):
            runner_entered.set()
            self.assertTrue(allow_finish.wait(timeout=10.0), "timed out waiting for probe release")
            pushed_sha = self._push_commit_on_branch(expected_branch, "print('concurrent codex cloud')\n")
            stdout = _jsonl(
                {"type": "thread.started", "thread_id": "thr_synth_conc_01"},
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": f"Pushed {pushed_sha}"}},
                {"type": "turn.completed"},
            )
            return exec_local.CommandResult(0, stdout, "")

        def worker_thread() -> None:
            try:
                result_box.append(
                    remote_dispatch.execute_remote(
                        rec,
                        placement="codex_cloud",
                        ledger=ledger,
                        handover={"node": "n-conc", "data_level": "normal"},
                        config_dir=self.config_dir,
                        runner=slow_codex,
                        now=1700000500.0,
                    )
                )
            except BaseException as exc:  # pragma: no cover - surfaced in main thread
                err_box.append(exc)

        thread = threading.Thread(target=worker_thread, daemon=True)
        thread.start()
        try:
            self.assertTrue(runner_entered.wait(timeout=10.0), "fake codex runner never started")

            # From a SECOND OS process (separate open file description for fcntl.flock):
            # (a) acquire ledger.exclusive_lock() immediately (< 1s) while runner is blocked, AND
            # (b) observe the pre-spawn submit row in ledger.jsonl before the runner finishes.
            src_dir = str(Path(__file__).resolve().parents[1] / "src")
            probe_code = (
                "import json, sys, time\n"
                "from workro.ledger import Ledger\n"
                "led = Ledger(sys.argv[1])\n"
                "t0 = time.monotonic()\n"
                "with led.exclusive_lock():\n"
                "    elapsed = time.monotonic() - t0\n"
                "    events = led.read_events()\n"
                "submits = [ev for ev in events if ev.get('type') == 'submit']\n"
                "receipts = [ev for ev in events if ev.get('type') == 'receipt']\n"
                "print(json.dumps({'elapsed': elapsed, 'submits': submits, 'receipts': receipts}))\n"
            )
            probe_env = dict(os.environ, PYTHONPATH=src_dir)
            probe = subprocess.run(
                [sys.executable, "-c", probe_code, state_dir],
                env=probe_env,
                capture_output=True,
                text=True,
                timeout=5.0,
                check=True,
            )
            info = json.loads(probe.stdout)
            self.assertLess(info["elapsed"], 1.0, info)
            self.assertEqual(len(info["submits"]), 1, info)
            self.assertEqual(len(info["receipts"]), 0, info)
            mid_sub = info["submits"][0]
            self.assertEqual(mid_sub["status"], "submitted")
            self.assertEqual(mid_sub["placement"], "codex_cloud")
            self.assertEqual(mid_sub["sample_ref"], expected_did)
            self.assertEqual(mid_sub["branch"], expected_branch)
            self.assertEqual(
                mid_sub["reason"],
                f"{remote_dispatch._CODEX_CLOUD_BINDING_PREFIX}:effort=cloud_default(requested=medium)",
            )
        finally:
            allow_finish.set()
            thread.join(timeout=15.0)

        self.assertFalse(err_box, err_box)
        self.assertEqual(len(result_box), 1)
        res = result_box[0]
        self.assertEqual((res.status, res.submitted, res.exit_code, res.dispatch_id), ("completed", True, 0, expected_did), res)
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger), 0)
        final_events = ledger.read_events()
        submits = [ev for ev in final_events if ev["type"] == "submit"]
        receipts = [ev for ev in final_events if ev["type"] == "receipt"]
        releases = [ev for ev in final_events if ev["type"] == "worker_release"]
        self.assertEqual(len(submits), 1)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(len(releases), 1)
        self.assertEqual(submits[0]["sample_ref"], expected_did)
        self.assertEqual(receipts[0]["sample_ref"], expected_did)
        self.assertEqual(releases[0]["sample_ref"], expected_did)
        self.assertEqual(receipts[0]["status"], "completed")
        self.assertEqual(receipts[0]["reason"], "pushed")

    def test_pre_spawn_submit_error_settlement_and_effort_recording(self) -> None:
        # 1. Spawn OSError settles the pre-written submit with matching sample_ref and releases the seat.
        def raise_oserror(argv, *, cwd=None, env=None, timeout=None):
            raise FileNotFoundError("codex binary missing")

        ledger_os = Ledger(str(self.root / "state-spawn-oserror"))
        rec_os = self._record(task_id="t-oserr", node_id="n-oserr", effort="high")
        did_os = remote_dispatch._codex_cloud_dispatch_id(rec_os, None)
        res_os = remote_dispatch.execute_remote(
            rec_os,
            placement="codex_cloud",
            ledger=ledger_os,
            handover={"node": "n-oserr", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=raise_oserror,
            now=1700000600.0,
        )
        self.assertEqual((res_os.status, res_os.submitted, res_os.reason, res_os.dispatch_id), ("failed", True, "codex_cloud_exec_failed", did_os))
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_os), 0)
        os_events = ledger_os.read_events()
        os_sub = next(ev for ev in os_events if ev["type"] == "submit")
        os_rec = next(ev for ev in os_events if ev["type"] == "receipt")
        os_rel = next(ev for ev in os_events if ev["type"] == "worker_release")
        self.assertEqual((os_sub["sample_ref"], os_rec["sample_ref"], os_rel["sample_ref"]), (did_os, did_os, did_os))
        self.assertTrue(os_sub["reason"].startswith(remote_dispatch._CODEX_CLOUD_BINDING_PREFIX))
        self.assertIn("effort=cloud_default(requested=high)", os_sub["reason"])

        # 2. Spawn ExecLocalError also settles cleanly with matching sample_ref.
        def raise_exec_err(argv, *, cwd=None, env=None, timeout=None):
            raise exec_local.ExecLocalError("blocked", "codex_cloud_spawn_blocked")

        ledger_ex = Ledger(str(self.root / "state-spawn-execerr"))
        rec_ex = self._record(task_id="t-exerr", node_id="n-exerr", effort="low")
        did_ex = remote_dispatch._codex_cloud_dispatch_id(rec_ex, None)
        res_ex = remote_dispatch.execute_remote(
            rec_ex,
            placement="codex_cloud",
            ledger=ledger_ex,
            handover={"node": "n-exerr", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=raise_exec_err,
            now=1700000610.0,
        )
        self.assertEqual((res_ex.status, res_ex.submitted, res_ex.reason, res_ex.dispatch_id), ("failed", True, "codex_cloud_spawn_blocked", did_ex))
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_ex), 0)
        ex_sub = next(ev for ev in ledger_ex.read_events() if ev["type"] == "submit")
        self.assertEqual(ex_sub["reason"], f"{remote_dispatch._CODEX_CLOUD_BINDING_PREFIX}:effort=cloud_default(requested=low)")

        # 3. Timeout appends ONLY unknown_submitted (no double-write of submit) with matching sample_ref.
        def raise_timeout(argv, *, cwd=None, env=None, timeout=None):
            raise subprocess.TimeoutExpired(argv, timeout or 10)

        ledger_to = Ledger(str(self.root / "state-single-submit-timeout"))
        rec_to = self._record(task_id="t-to2", node_id="n-to2", effort="high")
        did_to = remote_dispatch._codex_cloud_dispatch_id(rec_to, None)
        res_to = remote_dispatch.execute_remote(
            rec_to,
            placement="codex_cloud",
            ledger=ledger_to,
            handover={"node": "n-to2", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=raise_timeout,
            now=1700000620.0,
        )
        self.assertEqual((res_to.status, res_to.reason, res_to.dispatch_id), ("unknown_submitted", "codex_cloud_timeout", did_to))
        to_events = ledger_to.read_events()
        to_submits = [ev for ev in to_events if ev["type"] == "submit"]
        to_unknowns = [ev for ev in to_events if ev["type"] == "unknown_submitted"]
        self.assertEqual(len(to_submits), 1)
        self.assertEqual(len(to_unknowns), 1)
        self.assertEqual(to_submits[0]["sample_ref"], did_to)
        self.assertEqual(to_unknowns[0]["sample_ref"], did_to)

        # 4. _collect_codex_cloud crash recovery works with the new effort-annotated submit_reason.
        branch = f"workro/{remote_dispatch._cloud_task('t-rec2', 1)}"
        pushed_sha = self._push_commit_on_branch(branch, "print('recovered effort submit')\n")
        ledger_rec = Ledger(str(self.root / "state-collect-rec-effort"))
        sub_rec = self._record(task_id="t-rec2", node_id="n-rec2", branch=branch, effort="high")
        rec_did = remote_dispatch._codex_cloud_dispatch_id(sub_rec, None)
        ledger_rec.append(remote_dispatch._event(
            sub_rec, "codex_cloud", 1700000630.0, "submit",
            state="submitted", status="submitted", sample_ref=rec_did,
            branch=branch, exit_code=0,
            reason=f"{remote_dispatch._CODEX_CLOUD_BINDING_PREFIX}:effort=cloud_default(requested=high)",
        ))
        ex_rec = exec_local._result_from_dispatch(
            sub_rec, status="submitted", submitted=True, retryable=False, slot_kept=True, dispatch_id=rec_did,
        )
        col = remote_dispatch.collect_remote(
            ex_rec, ledger=ledger_rec, placement="codex_cloud", config_dir=self.config_dir, now=1700000640.0,
        )
        self.assertEqual((col.outcome, col.exit_code, col.commit), ("pushed", 0, pushed_sha))
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_rec), 0)

    def test_phase3_already_settled_concurrently_does_not_duplicate_rows(self) -> None:
        # 1. Writer attempt concurrently settled via collect_remote during Phase 2:
        # Phase 3 must NOT append duplicate receipt / worker_release / release rows.
        expected_branch = f"workro/{remote_dispatch._cloud_task('t-conc-settle', 1)}"
        rec = self._record(task_id="t-conc-settle", node_id="n-conc-settle")
        expected_did = remote_dispatch._codex_cloud_dispatch_id(rec, None)
        ledger = Ledger(str(self.root / "state-phase3-concurrent-writer"))
        pushed_box: list[str] = []

        def fake_writer_concurrent_collect(argv, *, cwd=None, env=None, timeout=None):
            pushed_sha = self._push_commit_on_branch(expected_branch, "print('settled during phase 2')\n")
            pushed_box.append(pushed_sha)
            sub_rec = self._record(task_id="t-conc-settle", node_id="n-conc-settle", branch=expected_branch)
            ex_sub = exec_local._result_from_dispatch(
                sub_rec, status="submitted", submitted=True, retryable=False, slot_kept=True, dispatch_id=expected_did,
            )
            col = remote_dispatch.collect_remote(
                ex_sub, ledger=ledger, placement="codex_cloud", config_dir=self.config_dir, now=1700000705.0,
            )
            self.assertEqual((col.outcome, col.exit_code, col.commit), ("pushed", 0, pushed_sha))
            stdout = _jsonl(
                {"type": "thread.started", "thread_id": "thr_synth_conc_settle_01"},
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": f"Pushed {pushed_sha}"}},
                {"type": "turn.completed"},
            )
            return exec_local.CommandResult(0, stdout, "")

        res = remote_dispatch.execute_remote(
            rec,
            placement="codex_cloud",
            ledger=ledger,
            handover={"node": "n-conc-settle", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=fake_writer_concurrent_collect,
            now=1700000700.0,
        )
        self.assertEqual((res.status, res.submitted, res.exit_code, res.dispatch_id), ("completed", True, 0, expected_did), res)
        self.assertEqual(res.receipt, {"commit": pushed_box[0], "branch": expected_branch})
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger), 0)
        events = ledger.read_events()
        self.assertEqual(len([ev for ev in events if ev["type"] == "submit"]), 1)
        self.assertEqual(len([ev for ev in events if ev["type"] == "receipt"]), 1)
        self.assertEqual(len([ev for ev in events if ev["type"] == "worker_release"]), 1)
        self.assertEqual(len([ev for ev in events if ev["type"] == "release"]), 0)

        # 2. Reviewer attempt concurrently settled during Phase 2:
        # Phase 3 must NOT call _commit_recorded_verdict or append duplicate terminal rows.
        writer_branch = "workro/t-writer-conc-rev"
        writer_tip = self._push_commit_on_branch(writer_branch, "print('writer for conc rev')\n", msg="Writer conc rev")
        digest, _, diff_err = accept.compute_diff_sha256(self.pusher, self.base_sha, writer_tip)
        self.assertIsNone(diff_err)
        ledger_rev = Ledger(str(self.root / "state-phase3-concurrent-review"))
        w_ev = dict(
            node="writer",
            graph="writer",
            feature="writer",
            node_type="implement",
            attempt=1,
            fence=1,
            placement="claude_cloud",
            sample_ref="ctx_writer_conc_rev",
            repo=self.REPO,
            sha=self.base_sha,
            branch=writer_branch,
            agent="claude",
            model="claude-sonnet-4-6",
            effort="high",
            account="acct-a1",
            family="anthropic",
            timestamp=1700000710.0,
        )
        ledger_rev.append_many([
            dict(w_ev, type="submit", state="submitted", status="submitted"),
            dict(w_ev, type="receipt", state="completed", status="completed", exit_code=0, commit=writer_tip),
            {"type": "graph_accepted", "node": "rev-conc-settle", "writer_node_id": "writer"},
        ])
        rev_rec = self._record(
            node_id="rev-conc-settle",
            task_id="t-rev-conc-settle",
            node_type="review",
            owned_files=(),
            spec_text="Review carefully.",
        )
        rev_did = remote_dispatch._codex_cloud_dispatch_id(rev_rec, None)
        verdict_doc = {
            "repo": self.REPO,
            "base": self.base_sha,
            "tip": writer_tip,
            "diff_sha256": digest,
            "verdict": "approve",
        }

        def fake_review_concurrent_collect(argv, *, cwd=None, env=None, timeout=None):
            sub_rev = self._record(
                node_id="rev-conc-settle",
                task_id="t-rev-conc-settle",
                node_type="review",
                owned_files=(),
                branch=writer_branch,
            )
            ex_rev = exec_local._result_from_dispatch(
                sub_rev, status="submitted", submitted=True, retryable=False, slot_kept=True, dispatch_id=rev_did,
            )
            col = remote_dispatch.collect_remote(
                ex_rev, ledger=ledger_rev, placement="codex_cloud", config_dir=self.config_dir, now=1700000715.0,
            )
            self.assertEqual((col.outcome, col.reason), ("failed", "codex_cloud_review_collect_unrecoverable"))
            stdout = _jsonl(
                {"type": "thread.started", "thread_id": "thr_synth_conc_rev_01"},
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": json.dumps(verdict_doc)}},
                {"type": "turn.completed"},
            )
            return exec_local.CommandResult(0, stdout, "")

        with patch.object(remote_dispatch, "_commit_recorded_verdict", side_effect=AssertionError("must not commit verdict after concurrent settlement")):
            res_rev = remote_dispatch.execute_remote(
                rev_rec,
                placement="codex_cloud",
                ledger=ledger_rev,
                handover={"node": "rev-conc-settle", "data_level": "normal"},
                config_dir=self.config_dir,
                runner=fake_review_concurrent_collect,
                now=1700000712.0,
            )
        self.assertEqual(
            (res_rev.status, res_rev.submitted, res_rev.reason, res_rev.dispatch_id),
            ("failed", True, "codex_cloud_review_collect_unrecoverable", rev_did),
            res_rev,
        )
        rev_events = [ev for ev in ledger_rev.read_events() if ev.get("node") == "rev-conc-settle"]
        self.assertEqual(len([ev for ev in rev_events if ev["type"] == "submit"]), 1)
        self.assertEqual(len([ev for ev in rev_events if ev["type"] == "receipt"]), 1)
        self.assertEqual(len([ev for ev in rev_events if ev["type"] == "worker_release"]), 1)
        self.assertEqual(len([ev for ev in rev_events if ev["type"] == "release"]), 1)

        # 3. Worker-release-only concurrent settlement returns failed + already_settled without appending rows.
        wr_branch = f"workro/{remote_dispatch._cloud_task('t-conc-wr', 1)}"
        wr_rec = self._record(task_id="t-conc-wr", node_id="n-conc-wr")
        wr_did = remote_dispatch._codex_cloud_dispatch_id(wr_rec, None)
        ledger_wr = Ledger(str(self.root / "state-phase3-concurrent-wr-only"))

        def fake_wr_only(argv, *, cwd=None, env=None, timeout=None):
            with ledger_wr.exclusive_lock():
                ledger_wr.append(remote_dispatch._worker_release_row(
                    wr_rec, "codex_cloud", 1700000725.0, sample_ref=wr_did, reason="operator_override", status="operator_override",
                ))
            self._push_commit_on_branch(wr_branch, "print('late push after override')\n")
            stdout = _jsonl(
                {"type": "thread.started", "thread_id": "thr_synth_wr_only"},
                {"type": "turn.started"},
                {"type": "turn.completed"},
            )
            return exec_local.CommandResult(0, stdout, "")

        res_wr = remote_dispatch.execute_remote(
            wr_rec,
            placement="codex_cloud",
            ledger=ledger_wr,
            handover={"node": "n-conc-wr", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=fake_wr_only,
            now=1700000720.0,
        )
        self.assertEqual((res_wr.status, res_wr.submitted, res_wr.reason), ("failed", True, "already_settled"), res_wr)
        wr_events = ledger_wr.read_events()
        self.assertEqual(len([ev for ev in wr_events if ev["type"] == "submit"]), 1)
        self.assertEqual(len([ev for ev in wr_events if ev["type"] == "receipt"]), 0)
        self.assertEqual(len([ev for ev in wr_events if ev["type"] == "worker_release"]), 1)
        self.assertEqual(len([ev for ev in wr_events if ev["type"] == "release"]), 0)

    def test_reviewer_preflight_git_ls_remote_runs_outside_ledger_lock(self) -> None:
        writer_branch = "workro/t-writer-preflight-lock"
        writer_tip = self._push_commit_on_branch(writer_branch, "print('preflight unlocked')\n", msg="Writer preflight")
        digest, _, diff_err = accept.compute_diff_sha256(self.pusher, self.base_sha, writer_tip)
        self.assertIsNone(diff_err)

        state_dir = str(self.root / "state-rev-preflight-lock")
        ledger = Ledger(state_dir)
        w_ev = dict(
            node="writer",
            graph="writer",
            feature="writer",
            node_type="implement",
            attempt=1,
            fence=1,
            placement="claude_cloud",
            sample_ref="ctx_writer_preflight_lock",
            repo=self.REPO,
            sha=self.base_sha,
            branch=writer_branch,
            agent="claude",
            model="claude-sonnet-4-6",
            effort="high",
            account="acct-a1",
            family="anthropic",
            timestamp=1700000800.0,
        )
        ledger.append_many([
            dict(w_ev, type="submit", state="submitted", status="submitted"),
            dict(w_ev, type="receipt", state="completed", status="completed", exit_code=0, commit=writer_tip),
            {"type": "graph_accepted", "node": "rev-preflight", "writer_node_id": "writer"},
        ])

        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        probe_code = (
            "import json, sys, time\n"
            "from workro.ledger import Ledger\n"
            "led = Ledger(sys.argv[1])\n"
            "t0 = time.monotonic()\n"
            "with led.exclusive_lock():\n"
            "    elapsed = time.monotonic() - t0\n"
            "    events = led.read_events()\n"
            "rev_submits = [ev for ev in events if ev.get('node') == 'rev-preflight' and ev.get('type') == 'submit']\n"
            "print(json.dumps({'elapsed': elapsed, 'rev_submits': len(rev_submits)}))\n"
        )
        probe_env = dict(os.environ, PYTHONPATH=src_dir)
        preflight_ls_remote_probes: list[dict] = []

        def probing_git_runner(argv, *, cwd=None, env=None, timeout=None):
            if "ls-remote" in argv and f"refs/heads/{writer_branch}" in argv and not preflight_ls_remote_probes:
                probe = subprocess.run(
                    [sys.executable, "-c", probe_code, state_dir],
                    env=probe_env,
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    check=True,
                )
                preflight_ls_remote_probes.append(json.loads(probe.stdout))
            return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)

        verdict_doc = {
            "repo": self.REPO,
            "base": self.base_sha,
            "tip": writer_tip,
            "diff_sha256": digest,
            "verdict": "approve",
        }

        def fake_review_ok(argv, *, cwd=None, env=None, timeout=None):
            stdout = _jsonl(
                {"type": "thread.started", "thread_id": "thr_synth_preflight_ok"},
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": json.dumps(verdict_doc)}},
                {"type": "turn.completed"},
            )
            return exec_local.CommandResult(0, stdout, "")

        res = remote_dispatch.execute_remote(
            self._record(node_id="rev-preflight", task_id="t-rev-preflight", node_type="review", owned_files=(), spec_text="Review diff."),
            placement="codex_cloud",
            ledger=ledger,
            handover={"node": "rev-preflight", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=fake_review_ok,
            git_runner=probing_git_runner,
            now=1700000810.0,
        )
        self.assertEqual((res.status, res.submitted, res.exit_code), ("completed", True, 0), res)
        self.assertEqual(len(preflight_ls_remote_probes), 1)
        self.assertLess(preflight_ls_remote_probes[0]["elapsed"], 1.0, preflight_ls_remote_probes[0])
        self.assertEqual(preflight_ls_remote_probes[0]["rev_submits"], 0, preflight_ls_remote_probes[0])

        # Also verify that if the bound writer tip changes concurrently during unlocked preflight,
        # Phase 1's locked re-check rejects cleanly with review_tip_mismatch before spawning codex.
        writer_branch_v2 = "workro/t-writer-preflight-lock-v2"
        newer_tip = self._push_commit_on_branch(writer_branch_v2, "print('newer writer tip')\n", msg="Newer writer tip")
        state_dir_race = str(self.root / "state-rev-preflight-race")
        ledger_race = Ledger(state_dir_race)
        ledger_race.append_many([
            dict(w_ev, type="submit", state="submitted", status="submitted"),
            dict(w_ev, type="receipt", state="completed", status="completed", exit_code=0, commit=writer_tip),
            {"type": "graph_accepted", "node": "rev-preflight-race", "writer_node_id": "writer"},
        ])
        mutated = [False]

        def racing_git_runner(argv, *, cwd=None, env=None, timeout=None):
            res_git = exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)
            if "ls-remote" in argv and f"refs/heads/{writer_branch}" in argv and not mutated[0]:
                mutated[0] = True
                with ledger_race.exclusive_lock():
                    ledger_race.append_many([
                        dict(w_ev, attempt=2, fence=2, branch=writer_branch_v2, sample_ref="ctx_writer_preflight_2", type="submit", state="submitted", status="submitted"),
                        dict(w_ev, attempt=2, fence=2, branch=writer_branch_v2, sample_ref="ctx_writer_preflight_2", type="receipt", state="completed", status="completed", exit_code=0, commit=newer_tip),
                    ])
            return res_git

        never_run = Mock(side_effect=AssertionError("must not invoke codex after writer tip changed"))
        res_race = remote_dispatch.execute_remote(
            self._record(node_id="rev-preflight-race", task_id="t-rev-preflight-race", node_type="review", owned_files=(), spec_text="Review diff."),
            placement="codex_cloud",
            ledger=ledger_race,
            handover={"node": "rev-preflight-race", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=never_run,
            git_runner=racing_git_runner,
            now=1700000820.0,
        )
        self.assertEqual((res_race.status, res_race.submitted, res_race.reason), ("before_submit_point", False, "review_tip_mismatch"), res_race)
        never_run.assert_not_called()
        self.assertEqual([ev for ev in ledger_race.read_events() if ev.get("node") == "rev-preflight-race" and ev.get("type") == "submit"], [])

    def test_collect_codex_cloud_releases_ledger_lock_during_ls_remote_and_handles_concurrent_settlement(self) -> None:
        # (a) A separate Ledger(state_dir) acquires exclusive_lock() immediately while
        # _collect_codex_cloud's git_runner (_ls_remote_commit) is executing.
        branch = f"workro/{remote_dispatch._cloud_task('task_test001', 1)}"
        pushed_sha = self._push_commit_on_branch(branch, "print('collect lock free')\n")
        state_dir = str(self.root / "state-collect-lock-free")
        ledger_a = Ledger(state_dir)
        sub_rec = self._record(task_id="task_test001", node_id="node_test001", branch=branch)
        did = remote_dispatch._codex_cloud_dispatch_id(sub_rec, None)
        ledger_a.append(remote_dispatch._event(
            sub_rec, "codex_cloud", 1700000900.0, "submit",
            state="submitted", status="submitted", sample_ref=did,
            branch=branch, exit_code=0,
            reason=f"{remote_dispatch._CODEX_CLOUD_BINDING_PREFIX}:effort=cloud_default",
        ))
        ex = exec_local._result_from_dispatch(
            sub_rec, status="submitted", submitted=True, retryable=False, slot_kept=True, dispatch_id=did,
        )
        probes: list[dict] = []

        def probing_git_runner(argv, *, cwd=None, env=None, timeout=None):
            if "ls-remote" in argv:
                t0 = time.monotonic()
                other_ledger = Ledger(state_dir)
                with other_ledger.exclusive_lock():
                    elapsed = time.monotonic() - t0
                    ev_count = len(other_ledger.read_events())
                probes.append({"elapsed": elapsed, "ev_count": ev_count})
            return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)

        col = remote_dispatch.collect_remote(
            ex, ledger=ledger_a, placement="codex_cloud", config_dir=self.config_dir,
            git_runner=probing_git_runner, now=1700000910.0,
        )
        self.assertEqual((col.outcome, col.exit_code, col.commit), ("pushed", 0, pushed_sha), col)
        self.assertEqual(len(probes), 1)
        self.assertLess(probes[0]["elapsed"], 1.0, probes[0])
        self.assertEqual(probes[0]["ev_count"], 1)
        events = ledger_a.read_events()
        self.assertEqual(len([ev for ev in events if ev["type"] == "receipt"]), 1)
        self.assertEqual(len([ev for ev in events if ev["type"] == "worker_release"]), 1)

        # (b) Concurrent settlement during _ls_remote_commit prevents duplicate receipt/worker_release rows.
        branch_race = f"workro/{remote_dispatch._cloud_task('task_test002', 1)}"
        pushed_sha_race = self._push_commit_on_branch(branch_race, "print('collect race')\n")
        state_dir_race = str(self.root / "state-collect-concurrent-settle")
        ledger_race = Ledger(state_dir_race)
        sub_rec_race = self._record(task_id="task_test002", node_id="node_test002", branch=branch_race)
        did_race = remote_dispatch._codex_cloud_dispatch_id(sub_rec_race, None)
        ledger_race.append(remote_dispatch._event(
            sub_rec_race, "codex_cloud", 1700000920.0, "submit",
            state="submitted", status="submitted", sample_ref=did_race,
            branch=branch_race, exit_code=0,
            reason=f"{remote_dispatch._CODEX_CLOUD_BINDING_PREFIX}:effort=cloud_default",
        ))
        ex_race = exec_local._result_from_dispatch(
            sub_rec_race, status="submitted", submitted=True, retryable=False, slot_kept=True, dispatch_id=did_race,
        )
        settled_during_ls_remote = [False]

        def concurrent_settle_git_runner(argv, *, cwd=None, env=None, timeout=None):
            res_git = exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)
            if "ls-remote" in argv and not settled_during_ls_remote[0]:
                settled_during_ls_remote[0] = True
                peer_ledger = Ledger(state_dir_race)
                col_peer = remote_dispatch.collect_remote(
                    ex_race, ledger=peer_ledger, placement="codex_cloud",
                    config_dir=self.config_dir, now=1700000925.0,
                )
                self.assertEqual((col_peer.outcome, col_peer.exit_code, col_peer.commit), ("pushed", 0, pushed_sha_race))
            return res_git

        col_race = remote_dispatch.collect_remote(
            ex_race, ledger=ledger_race, placement="codex_cloud", config_dir=self.config_dir,
            git_runner=concurrent_settle_git_runner, now=1700000930.0,
        )
        self.assertTrue(settled_during_ls_remote[0])
        self.assertEqual(col_race.outcome, "refused", col_race)
        self.assertIn(col_race.reason, ("already_collected", "already_settled"), col_race)
        race_events = ledger_race.read_events()
        self.assertEqual(len([ev for ev in race_events if ev["type"] == "receipt"]), 1, race_events)
        self.assertEqual(len([ev for ev in race_events if ev["type"] == "worker_release"]), 1, race_events)

    def _push_commits_with_identities(
        self,
        branch: str,
        commits: list[tuple[str, str, str, str, str, str]],
    ) -> str:
        self.git(self.pusher, "checkout", "-q", "--detach", self.base_sha)
        for content, msg, a_name, a_email, c_name, c_email in commits:
            (self.pusher / "src" / "app.py").write_text(content, encoding="utf-8")
            self.git(self.pusher, "add", "src/app.py")
            env = dict(
                os.environ,
                GIT_AUTHOR_NAME=a_name,
                GIT_AUTHOR_EMAIL=a_email,
                GIT_COMMITTER_NAME=c_name,
                GIT_COMMITTER_EMAIL=c_email,
            )
            subprocess.run(
                ["git", "-C", str(self.pusher), "commit", "-qm", msg],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
        sha = self.git(self.pusher, "rev-parse", "HEAD")
        self.git(self.pusher, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        return sha

    def test_post_push_commit_identity_verification_and_fail_closed_behavior(self) -> None:
        neutral_name = exec_local_config.CODEX_CLOUD_DEFAULT_IDENTITY_NAME
        neutral_email = exec_local_config.CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL
        person_email = mail_address("person", "example.test")
        bob_email = mail_address("bob", "example.test")

        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        lock_probe_code = (
            "import json, sys, time\n"
            "from workro.ledger import Ledger\n"
            "led = Ledger(sys.argv[1])\n"
            "t0 = time.monotonic()\n"
            "with led.exclusive_lock():\n"
            "    elapsed = time.monotonic() - t0\n"
            "print(json.dumps({'elapsed': elapsed}))\n"
        )
        lock_probe_env = dict(os.environ, PYTHONPATH=src_dir)

        def _make_ok_runner(push_fn, seen_prompts: list[str] | None = None):
            def _run(argv, *, cwd=None, env=None, timeout=None):
                if seen_prompts is not None:
                    seen_prompts.append(argv[-1])
                pushed = push_fn()
                stdout = _jsonl(
                    {"type": "thread.started", "thread_id": "thr_synth_idchk"},
                    {"type": "turn.started"},
                    {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": f"Pushed {pushed}"}},
                    {"type": "turn.completed"},
                )
                return exec_local.CommandResult(0, stdout, "")
            return _run

        # 1. Neutral multi-commit range passes BOTH _execute_codex_cloud and _collect_codex_cloud
        #    without mutating self.worktree, and lock is NOT held during git log identity check.
        wt_head_before = self.git(self.worktree, "rev-parse", "HEAD")
        ok_branch = f"workro/{remote_dispatch._cloud_task('t-id-ok', 1)}"
        ok_commits = [
            ("print('c1')\n", "Commit 1", neutral_name, neutral_email, neutral_name, neutral_email),
            ("print('c2')\n", "Commit 2", neutral_name, neutral_email.upper(), neutral_name, neutral_email),
        ]
        state_ok = str(self.root / "state-id-ok")
        ledger_ok = Ledger(state_ok)
        seen_prompts: list[str] = []
        exec_log_probes: list[dict] = []

        def probing_exec_git(argv, *, cwd=None, env=None, timeout=None):
            if "log" in argv and not exec_log_probes:
                probe = subprocess.run(
                    [sys.executable, "-c", lock_probe_code, state_ok],
                    env=lock_probe_env,
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    check=True,
                )
                exec_log_probes.append(json.loads(probe.stdout))
            return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)

        res_ok = remote_dispatch.execute_remote(
            self._record(task_id="t-id-ok", node_id="n-id-ok"),
            placement="codex_cloud",
            ledger=ledger_ok,
            handover={"node": "n-id-ok", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=_make_ok_runner(lambda: self._push_commits_with_identities(ok_branch, ok_commits), seen_prompts),
            git_runner=probing_exec_git,
            now=1700001000.0,
        )
        self.assertEqual((res_ok.status, res_ok.submitted, res_ok.exit_code), ("completed", True, 0), res_ok)
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_ok), 0)
        self.assertEqual(len(exec_log_probes), 1)
        self.assertLess(exec_log_probes[0]["elapsed"], 1.0, exec_log_probes[0])
        self.assertEqual(self.git(self.worktree, "rev-parse", "HEAD"), wt_head_before)
        self.assertEqual(len(seen_prompts), 1)
        self.assertIn(f'git config user.name "{neutral_name}" && git config user.email "{neutral_email}"', seen_prompts[0])
        self.assertIn(f'GIT_AUTHOR_EMAIL="{neutral_email}"', seen_prompts[0])

        # Collect path on the same neutral multi-commit branch also passes and runs unlocked
        state_col_ok = str(self.root / "state-id-col-ok")
        ledger_col_ok = Ledger(state_col_ok)
        sub_col_ok = self._record(task_id="t-id-ok", node_id="n-id-col-ok", branch=ok_branch)
        did_col_ok = remote_dispatch._codex_cloud_dispatch_id(sub_col_ok, None)
        ledger_col_ok.append(remote_dispatch._event(
            sub_col_ok, "codex_cloud", 1700001005.0, "submit",
            state="submitted", status="submitted", sample_ref=did_col_ok,
            branch=ok_branch, exit_code=0, reason=f"{remote_dispatch._CODEX_CLOUD_BINDING_PREFIX}:effort=cloud_default",
        ))
        ex_col_ok = exec_local._result_from_dispatch(
            sub_col_ok, status="submitted", submitted=True, retryable=False, slot_kept=True, dispatch_id=did_col_ok,
        )
        col_log_probes: list[dict] = []

        def probing_col_git(argv, *, cwd=None, env=None, timeout=None):
            if "log" in argv and not col_log_probes:
                probe = subprocess.run(
                    [sys.executable, "-c", lock_probe_code, state_col_ok],
                    env=lock_probe_env,
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    check=True,
                )
                col_log_probes.append(json.loads(probe.stdout))
            return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)

        col_ok = remote_dispatch.collect_remote(
            ex_col_ok, ledger=ledger_col_ok, placement="codex_cloud", config_dir=self.config_dir,
            git_runner=probing_col_git, now=1700001010.0,
        )
        self.assertEqual((col_ok.outcome, col_ok.exit_code), ("pushed", 0), col_ok)
        self.assertEqual(len(col_log_probes), 1)
        self.assertLess(col_log_probes[0]["elapsed"], 1.0, col_log_probes[0])
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_col_ok), 0)

        # 2. Non-neutral author, committer, or Co-authored-by on ANY commit in base..tip is rejected fail-closed
        #    in BOTH _execute_codex_cloud and _collect_codex_cloud, releasing the seat cleanly.
        bad_cases = (
            (
                "personal-author",
                [
                    ("print('bad-a1')\n", "First commit", "Alice", person_email, neutral_name, neutral_email),
                    ("print('bad-a2')\n", "Second neutral tip", neutral_name, neutral_email, neutral_name, neutral_email),
                ],
            ),
            (
                "personal-committer",
                [
                    ("print('bad-c1')\n", "First commit", neutral_name, neutral_email, "Alice", person_email),
                    ("print('bad-c2')\n", "Second neutral tip", neutral_name, neutral_email, neutral_name, neutral_email),
                ],
            ),
            (
                "personal-coauthor",
                [
                    (
                        "print('bad-co1')\n",
                        f"First commit\n\nCo-authored-by: Bob <{bob_email}>\n",
                        neutral_name,
                        neutral_email,
                        neutral_name,
                        neutral_email,
                    ),
                    ("print('bad-co2')\n", "Second neutral tip", neutral_name, neutral_email, neutral_name, neutral_email),
                ],
            ),
            (
                "personal-name-neutral-email-coauthor",
                [
                    (
                        "print('bad-co3')\n",
                        f"First commit\n\nCo-authored-by: Personal Name <{neutral_email}>\n",
                        neutral_name,
                        neutral_email,
                        neutral_name,
                        neutral_email,
                    ),
                    ("print('bad-co4')\n", "Second neutral tip", neutral_name, neutral_email, neutral_name, neutral_email),
                ],
            ),
            (
                "neutral-coauthor",
                [
                    (
                        "print('bad-co5')\n",
                        f"First commit\n\nCo-authored-by: {neutral_name} <{neutral_email}>\n",
                        neutral_name,
                        neutral_email,
                        neutral_name,
                        neutral_email,
                    ),
                    ("print('bad-co6')\n", "Second neutral tip", neutral_name, neutral_email, neutral_name, neutral_email),
                ],
            ),
            (
                "indented-lowercase-coauthor",
                [
                    (
                        "print('bad-co7')\n",
                        f"First commit\n\n  co-authored-by : {neutral_name} <{neutral_email}>\n",
                        neutral_name,
                        neutral_email,
                        neutral_name,
                        neutral_email,
                    ),
                    ("print('bad-co8')\n", "Second neutral tip", neutral_name, neutral_email, neutral_name, neutral_email),
                ],
            ),
        )
        for idx, (label, commits) in enumerate(bad_cases):
            with self.subTest(case=label):
                br = f"workro/{remote_dispatch._cloud_task(f't-id-{label}', 1)}"
                ledger_exec = Ledger(str(self.root / f"state-exec-{label}"))
                res_bad = remote_dispatch.execute_remote(
                    self._record(task_id=f"t-id-{label}", node_id=f"n-id-{label}"),
                    placement="codex_cloud",
                    ledger=ledger_exec,
                    handover={"node": f"n-id-{label}", "data_level": "normal"},
                    config_dir=self.config_dir,
                    runner=_make_ok_runner(lambda b=br, cs=commits: self._push_commits_with_identities(b, cs)),
                    now=1700001100.0 + idx,
                )
                self.assertEqual(
                    (res_bad.status, res_bad.submitted, res_bad.exit_code, res_bad.reason),
                    ("failed", True, 1, "codex_cloud_non_neutral_commit_identity"),
                    res_bad,
                )
                self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_exec), 0)

                # Collect path against the same pushed branch also rejects fail-closed and releases the seat
                ledger_col = Ledger(str(self.root / f"state-col-{label}"))
                sub_col = self._record(task_id=f"t-id-{label}", node_id=f"n-col-{label}", branch=br)
                did_col = remote_dispatch._codex_cloud_dispatch_id(sub_col, None)
                ledger_col.append(remote_dispatch._event(
                    sub_col, "codex_cloud", 1700001200.0 + idx, "submit",
                    state="submitted", status="submitted", sample_ref=did_col,
                    branch=br, exit_code=0, reason=f"{remote_dispatch._CODEX_CLOUD_BINDING_PREFIX}:effort=cloud_default",
                ))
                ex_col = exec_local._result_from_dispatch(
                    sub_col, status="submitted", submitted=True, retryable=False, slot_kept=True, dispatch_id=did_col,
                )
                col_bad = remote_dispatch.collect_remote(
                    ex_col, ledger=ledger_col, placement="codex_cloud", config_dir=self.config_dir,
                    now=1700001210.0 + idx,
                )
                self.assertEqual(
                    (col_bad.outcome, col_bad.exit_code, col_bad.reason),
                    ("failed", 1, "codex_cloud_non_neutral_commit_identity"),
                    col_bad,
                )
                self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_col), 0)

        # 3. Transient git fetch / log failure fails closed (NEVER marks completed/pushed)
        for fail_cmd in ("fetch", "log"):
            with self.subTest(transient_fail=fail_cmd):
                br_tf = f"workro/{remote_dispatch._cloud_task(f't-id-fail-{fail_cmd}', 1)}"
                pushed_tf = self._push_commits_with_identities(br_tf, ok_commits)

                def failing_git(argv, *, cwd=None, env=None, timeout=None, target=fail_cmd, target_br=br_tf):
                    if target == "fetch" and "fetch" in argv and f"+refs/heads/{target_br}:refs/heads/fetched" in argv:
                        return exec_local.CommandResult(128, "", "transient git error")
                    if target == "log" and "log" in argv:
                        return exec_local.CommandResult(128, "", "transient git error")
                    return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)

                ledger_tf_exec = Ledger(str(self.root / f"state-tf-exec-{fail_cmd}"))
                res_tf = remote_dispatch.execute_remote(
                    self._record(task_id=f"t-id-fail-{fail_cmd}", node_id=f"n-tf-exec-{fail_cmd}"),
                    placement="codex_cloud",
                    ledger=ledger_tf_exec,
                    handover={"node": f"n-tf-exec-{fail_cmd}", "data_level": "normal"},
                    config_dir=self.config_dir,
                    runner=_make_ok_runner(lambda s=pushed_tf: s),
                    git_runner=failing_git,
                    now=1700001300.0,
                )
                self.assertEqual(res_tf.status, "unknown_submitted", res_tf)
                self.assertEqual(res_tf.reason, "codex_cloud_identity_check_failed", res_tf)
                self.assertNotEqual(res_tf.status, "completed")

                ledger_tf_col = Ledger(str(self.root / f"state-tf-col-{fail_cmd}"))
                sub_tf = self._record(task_id=f"t-id-fail-{fail_cmd}", node_id=f"n-tf-col-{fail_cmd}", branch=br_tf)
                did_tf = remote_dispatch._codex_cloud_dispatch_id(sub_tf, None)
                ledger_tf_col.append(remote_dispatch._event(
                    sub_tf, "codex_cloud", 1700001310.0, "submit",
                    state="submitted", status="submitted", sample_ref=did_tf,
                    branch=br_tf, exit_code=0, reason=f"{remote_dispatch._CODEX_CLOUD_BINDING_PREFIX}:effort=cloud_default",
                ))
                ex_tf = exec_local._result_from_dispatch(
                    sub_tf, status="submitted", submitted=True, retryable=False, slot_kept=True, dispatch_id=did_tf,
                )
                col_tf = remote_dispatch.collect_remote(
                    ex_tf, ledger=ledger_tf_col, placement="codex_cloud", config_dir=self.config_dir,
                    git_runner=failing_git, now=1700001320.0,
                )
                self.assertEqual((col_tf.outcome, col_tf.exit_code, col_tf.reason), ("failed", None, "codex_cloud_identity_check_failed"), col_tf)
                self.assertGreater(exec_local_config._count_ledger_submitted_unsettled(ledger_tf_col), 0)


if __name__ == "__main__":
    unittest.main()
