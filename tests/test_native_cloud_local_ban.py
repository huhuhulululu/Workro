"""Acceptance and regression tests for native_cloud_local_ban (Item 567 Card 1A)."""

from __future__ import annotations

import contextlib
import copy
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from tests.cli_harness import CliFlowMixin, write_synthetic_repo_policy
from tests.replay_helpers import REPLAY_READINGS_MAP
from tests.test_s1b_split_worker import _FAKE_ORCA, _FakeClock
from tests.test_s9_intake_split import _FIXTURE_FILES, _git_env, _task
from workro import cli, dispatch, doctor, exec_local, host_reservations, intake_split, ledger, policy, readings, route, schema, split_worker

REPO_ROOT = Path(__file__).resolve().parent.parent
NOW_ISO = "2026-12-28T12:00:00Z"
TAKEN_ISO = "2026-12-28T11:59:30Z"
REPO_A = "org-synth/repo-a"
REPO_B = "org-synth/repo-b"
_UNSET = object()


def _signed_policy(repos: dict, *, legacy_policy: dict | None = None, **extra) -> dict:
    doc: dict = {"version": 1, "repos": copy.deepcopy(repos), **extra}
    if legacy_policy is not None:
        doc["legacy_policy"] = copy.deepcopy(legacy_policy)
    doc["sha256"] = policy.policy_digest(doc)
    return doc


def _write_dual_policy(
    cfg_dir: Path,
    workro_repos: dict,
    legacy_doc: dict,
    *,
    legacy_name: str = "legacy-policy.json",
) -> None:
    (cfg_dir / legacy_name).write_text(json.dumps(legacy_doc), encoding="utf-8")
    (cfg_dir / "config.json").write_text(json.dumps({"legacy_repo_policy_path": legacy_name}), encoding="utf-8")
    pol = _signed_policy(workro_repos)
    (cfg_dir / "repo-policy.json").write_text(json.dumps(pol), encoding="utf-8")


def _base_lanes() -> dict:
    def _lane(lid: str, agent: str, placement: str, *, priority: int = 1, orca_agent: str | None = None) -> dict:
        row = {
            "id": lid,
            "agent": agent,
            "account_lane": agent,
            "placement": placement,
            "priority": priority,
            "key": "direct",
            "status": "live",
            "entry": "orca orchestration worker-start" if placement == "local" else "scripts/cloud/agy-dispatch.sh",
            "submit_point": "dispatch accepted",
            "reject_codes": [17, "REJECTED_PREFLIGHT"],
            "probe": "fixture",
            "source": "synth",
        }
        if orca_agent is not None:
            row["orca_agent"] = orca_agent
        return row

    return {
        "stages": [
            {"name": "build", "placement_constraint": "any"},
            {"name": "review", "placement_constraint": "any"},
            {"name": "verify", "placement_constraint": "local_only"},
        ],
        "lanes": [
            _lane("agy-local", "agy", "local", priority=0),
            _lane("claude-local", "claude", "local", priority=0),
            _lane("cursor-local", "cursor", "local", priority=0),
            _lane("codex-local", "codex", "local", priority=2),
            _lane("grok-local", "grok", "local", priority=3),
            _lane("agy-cloud", "agy", "agy_cloud", priority=0),
            _lane("claude-cloud", "claude", "claude_cloud", priority=1),
            _lane("cursor-cloud", "cursor", "cursor_cloud", priority=1),
        ],
    }


def _base_routing(*, include_ban: bool = True, ban_override: object = _UNSET) -> dict:
    routing: dict = {
        "disabled_models": [],
        "agent_placement_bans": [],
        "groups": {
            "openai": ["openai"],
            "anthropic": ["anthropic"],
            "Gemini Models": ["google"],
            "google": ["google"],
            "xai": ["xai"],
            "cursor": ["cursor"],
        },
        "group_members": {
            "openai": ["acct-o1"],
            "anthropic": ["acct-c1"],
            "Gemini Models": ["acct-g1"],
            "google": ["acct-g1"],
            "xai": ["acct-x1"],
            "cursor": ["acct-u1"],
        },
        "tier_table": [
            {"task_type": "implement", "max_lines": 350, "tier": "bounded_fix"},
            {"task_type": "implement", "min_lines": 351, "tier": "block_impl"},
            {"task_type": "review", "tier": "review_std"},
        ],
        "paid_allow": [],
        "model_family": [
            {"prefix": "gemini-", "family": "google"},
            {"prefix": "gpt-", "family": "openai"},
            {"prefix": "claude-", "family": "anthropic"},
            {"prefix": "grok-", "family": "xai"},
            {"prefix": "composer-", "family": "cursor"},
        ],
        "ratings": [
            {
                "id": "impl-agy", "source": "catalog/model-info.json#gemini-4-neon/high",
                "task_type": "implement", "agent": "agy", "family": "google", "group": "Gemini Models",
                "model": "gemini-4-neon", "effort": {"small": "medium", "normal": "high", "high": "xhigh"}, "priority": 0,
            },
            {
                "id": "impl-claude", "source": "catalog/model-info.json#claude-fable-5-2/high",
                "task_type": "implement", "agent": "claude", "family": "anthropic", "group": "anthropic",
                "model": "claude-fable-5-2", "effort": {"small": "medium", "normal": "high", "high": "xhigh"}, "priority": 0,
            },
            {
                "id": "impl-cursor", "source": "catalog/model-info.json#composer-2.5/high",
                "task_type": "implement", "agent": "cursor", "family": "cursor", "group": "cursor",
                "model": "composer-2.5", "effort": {"small": "medium", "normal": "high", "high": "xhigh"}, "priority": 0,
            },
            {
                "id": "impl-codex", "source": "catalog/model-info.json#gpt-6.2-sol/high",
                "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai",
                "model": "gpt-6.2-sol", "effort": {"small": "medium", "normal": "high", "high": "xhigh"}, "priority": 2,
            },
            {
                "id": "impl-grok", "source": "catalog/model-info.json#grok-4.7/high",
                "task_type": "implement", "agent": "grok", "family": "xai", "group": "xai",
                "model": "grok-4.7", "effort": {"small": "medium", "normal": "high", "high": "xhigh"}, "priority": 3,
            },
            {
                "id": "rev-agy", "source": "catalog/model-info.json#gemini-4-neon/high",
                "task_type": "review", "agent": "agy", "family": "google", "group": "Gemini Models",
                "model": "gemini-4-neon", "effort": {"small": "medium", "normal": "high", "high": "xhigh"}, "priority": 0,
            },
            {
                "id": "rev-claude", "source": "catalog/model-info.json#claude-fable-5-2/high",
                "task_type": "review", "agent": "claude", "family": "anthropic", "group": "anthropic",
                "model": "claude-fable-5-2", "effort": {"small": "medium", "normal": "high", "high": "xhigh"}, "priority": 0,
            },
            {
                "id": "rev-cursor", "source": "catalog/model-info.json#composer-2.5/high",
                "task_type": "review", "agent": "cursor", "family": "cursor", "group": "cursor",
                "model": "composer-2.5", "effort": {"small": "medium", "normal": "high", "high": "xhigh"}, "priority": 0,
            },
            {
                "id": "rev-codex", "source": "catalog/model-info.json#gpt-6.2-sol/high",
                "task_type": "review", "agent": "codex", "family": "openai", "group": "openai",
                "model": "gpt-6.2-sol", "effort": {"small": "medium", "normal": "high", "high": "xhigh"}, "priority": 2,
            },
            {
                "id": "rev-grok", "source": "catalog/model-info.json#grok-4.7/high",
                "task_type": "review", "agent": "grok", "family": "xai", "group": "xai",
                "model": "grok-4.7", "effort": {"small": "medium", "normal": "high", "high": "xhigh"}, "priority": 3,
            },
            {
                "id": "diag-agy", "source": "catalog/model-info.json#gemini-4-neon/high",
                "task_type": "diagnose", "agent": "agy", "family": "google", "group": "Gemini Models",
                "model": "gemini-4-neon", "effort": {"small": "medium", "normal": "high", "high": "xhigh"}, "priority": 0,
            },
            {
                "id": "diag-claude", "source": "catalog/model-info.json#claude-fable-5-2/high",
                "task_type": "diagnose", "agent": "claude", "family": "anthropic", "group": "anthropic",
                "model": "claude-fable-5-2", "effort": {"small": "medium", "normal": "high", "high": "xhigh"}, "priority": 0,
            },
            {
                "id": "diag-cursor", "source": "catalog/model-info.json#composer-2.5/high",
                "task_type": "diagnose", "agent": "cursor", "family": "cursor", "group": "cursor",
                "model": "composer-2.5", "effort": {"small": "medium", "normal": "high", "high": "xhigh"}, "priority": 0,
            },
            {
                "id": "diag-codex", "source": "catalog/model-info.json#gpt-6.2-sol/high",
                "task_type": "diagnose", "agent": "codex", "family": "openai", "group": "openai",
                "model": "gpt-6.2-sol", "effort": {"small": "medium", "normal": "high", "high": "xhigh"}, "priority": 2,
            },
            {
                "id": "diag-grok", "source": "catalog/model-info.json#grok-4.7/high",
                "task_type": "diagnose", "agent": "grok", "family": "xai", "group": "xai",
                "model": "grok-4.7", "effort": {"small": "medium", "normal": "high", "high": "xhigh"}, "priority": 3,
            },
        ],
    }
    if ban_override is not _UNSET:
        routing["native_cloud_local_ban"] = ban_override
    elif include_ban:
        routing["native_cloud_local_ban"] = {
            k: list(v) for k, v in route.DEFAULT_NATIVE_CLOUD_LOCAL_BAN_CONFIG.items()
        }
    return routing


def _base_limits() -> dict:
    return {
        "freshness_s": {"value": 600, "source": "synth"},
        "local_workers": {"value": [2, 3], "source": "synth"},
        "external_procs": {"value": 12, "source": "synth"},
        "plane_caps": {"value": {"cloud": 4, "remote": 3, "vm": 3, "local": 3}, "source": "synth"},
        "remote_host_load_max": {"value": {"writer": 3, "review": 4}, "source": "synth"},
        "placement_exec_host": {"value": {"agy_cloud": "synth-host", "claude_cloud": "claude_cloud", "cursor_cloud": "cursor_cloud"}, "source": "synth"},
    }


def _base_snapshot(*, paid_accounts: bool = False) -> dict:
    def _acct(lane: str, acct: str, family: str, group: str, *, paid: bool = False) -> dict:
        return {
            "lane": lane,
            "account": acct,
            "family": family,
            "group": group,
            "paid": paid,
            "state": "enough",
            "windows": {"5h": 80, "7d": 80},
            "cooldown_until": None,
            "reset_at": None,
        }

    accounts = [
        _acct("agy", "acct-g1", "google", "Gemini Models"),
        _acct("claude", "acct-c1", "anthropic", "anthropic"),
        {**_acct("cursor", "acct-u1", "cursor", "cursor"), "windows": {"cursor_models": 80, "30d": 80}},
        _acct("codex", "acct-o1", "openai", "openai"),
        _acct("grok", "acct-x1", "xai", "xai"),
    ]
    if paid_accounts:
        accounts.append(_acct("agy", "acct-g-paid", "google", "Gemini Models", paid=True))
    return {
        "taken_at": TAKEN_ISO,
        "remote_load": {
            "host": readings.REMOTE_LOAD_HOST,
            "state": "ok",
            "load_1m": 0.5,
            "taken_at": TAKEN_ISO,
            "reason": None,
        },
        "accounts": accounts,
        "key_allow": [],
        "local": {"active_workers": 0, "external_procs": 2, "state": "enough"},
    }


def _merged_policy(
    main_repos: dict,
    legacy_repos: dict | None = None,
    *,
    legacy_local_only: list[str] | None = None,
) -> dict:
    legacy: dict = {}
    if legacy_repos is not None:
        legacy["repos"] = copy.deepcopy(legacy_repos)
    if legacy_local_only is not None:
        legacy["local_only"] = list(legacy_local_only)
    if not legacy:
        legacy = {"repos": copy.deepcopy(main_repos)}
    merged = policy.merge_repo_policies(_signed_policy(main_repos), legacy)
    assert merged is not None
    return merged


def _make_config(
    *,
    repo_policy: dict | None = None,
    routing: dict | None = None,
    lanes: dict | None = None,
    limits: dict | None = None,
) -> dict:
    if repo_policy is None:
        repo_policy = _merged_policy({REPO_A: {"local_only": False, "repo_class": "normal"}})
    return {
        "routing": _base_routing() if routing is None else routing,
        "lanes": _base_lanes() if lanes is None else lanes,
        "limits": _base_limits() if limits is None else limits,
        "repo_policy": repo_policy,
        "readings_map": copy.deepcopy(REPLAY_READINGS_MAP),
    }


def _make_node(
    node_type: str = "implement",
    *,
    repo: str = REPO_A,
    risk: str = "normal",
    data: dict | None = None,
    extra: dict | None = None,
) -> dict:
    node: dict = {
        "id": f"n-{node_type}",
        "type": node_type,
        "risk": risk,
        "repo": repo,
        "stages": [{"name": "review" if node_type == "review" else "build"}],
        "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []} if data is None else data,
    }
    if node_type == "implement":
        node["owned_files"] = ["src/a.py"]
        node["est_lines"] = 40
    if node_type == "review":
        node["writer"] = {"actual_family": "openai", "actual_verified": True, "verified_by": "ledger"}
    if extra:
        node.update(extra)
    return node


def _excluded_reasons(result: dict, cand_prefix: str) -> list[str]:
    return [
        row["reason"]
        for row in (result.get("excluded") or ())
        if isinstance(row, dict) and str(row.get("cand", "")).startswith(cand_prefix)
    ]


class TestSchemaAndConfigValidation(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-nclb-cfg-")
        self.addCleanup(tmp.cleanup)
        self.cfg_dir = Path(os.path.realpath(tmp.name))

    def _write_cfg(self, routing: dict, *, include_routing: bool = True) -> None:
        if include_routing:
            (self.cfg_dir / "routing.json").write_text(json.dumps(routing), encoding="utf-8")
        elif (self.cfg_dir / "routing.json").exists():
            (self.cfg_dir / "routing.json").unlink()
        (self.cfg_dir / "lanes.json").write_text(json.dumps(_base_lanes()), encoding="utf-8")
        (self.cfg_dir / "limits.json").write_text(json.dumps(_base_limits()), encoding="utf-8")
        rm = {k: v for k, v in REPLAY_READINGS_MAP.items() if k != "valid"}
        (self.cfg_dir / "readings-map.json").write_text(json.dumps(rm), encoding="utf-8")
        write_synthetic_repo_policy(self.cfg_dir, REPO_A, entry={"local_only": False, "repo_class": "normal"})

    def test_omitted_key_fails_closed_to_default_across_entrypoints(self) -> None:
        routing = _base_routing(include_ban=False)
        self._write_cfg(routing)

        loaded = route.load_config(config_dir=self.cfg_dir, enforce_launch_qualification=False)
        self.assertNotIn("reason", loaded, loaded)
        self.assertEqual(loaded["routing"]["native_cloud_local_ban"], route.DEFAULT_NATIVE_CLOUD_LOCAL_BAN_CONFIG)

        self.assertIsNone(route.preflight_lanes_config(self.cfg_dir, repo=REPO_A))

        doc_report = doctor.run_doctor(config_dir=self.cfg_dir, env={"PATH": "/usr/bin:/bin"})
        self.assertFalse(
            any(f["check"] == "native_cloud_local_ban_invalid" for f in doc_report["findings"]),
            doc_report,
        )

        expected = {agent: frozenset(("implement", "review", "diagnose")) for agent in ("agy", "claude", "cursor")}
        with mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.cfg_dir)}):
            self.assertEqual(dispatch._load_dispatch_native_cloud_local_ban(), (expected, None))
        self.assertEqual(split_worker._load_split_ban_map(self.cfg_dir), expected)
        for agent, roles in expected.items():
            lid = f"{agent}-local"
            for role in roles:
                with self.subTest(agent=agent, role=role):
                    res = route.route(_make_node(role), loaded, _base_snapshot(), NOW_ISO, placement_constraint=lid)
                    self.assertIsNone(res.get("placement"), res)
                    self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(res, f"{lid}/"), res)

    def test_schema_and_all_entrypoints_reject_invalid_native_cloud_local_ban(self) -> None:
        schema_invalid = [
            ("empty_dict", {}),
            ("none", None),
            ("list", ["agy"]),
            ("string", "agy"),
            ("int", 42),
            ("empty_role_list", {"agy": []}),
            ("unknown_role", {"agy": ["bogus_role"]}),
            ("duplicate_role", {"agy": ["implement", "implement"]}),
            ("unknown_agent", {"unknown_agent": ["implement"]}),
            ("uppercase_key", {"AGY": ["implement"]}),
        ]
        parser_only_invalid = [
            ("alias_collision", {"agy": ["implement"], "antigravity": ["review"]}),
            ("case_duplicate", {"AGY": ["implement"], "agy": ["review"]}),
        ]

        for label, bad_val in schema_invalid:
            with self.subTest(layer="schema", case=label):
                self.assertFalse(schema.validate(_base_routing(ban_override=bad_val), schema.ROUTING))

        for label, bad_val in schema_invalid + parser_only_invalid:
            with self.subTest(layer="entrypoints", case=label):
                bad_routing = _base_routing(ban_override=bad_val)
                parsed, err = route.parse_native_cloud_local_ban(bad_routing, default_when_missing=True)
                self.assertIsNone(parsed)
                self.assertEqual(err, route.INVALID_NATIVE_CLOUD_LOCAL_BAN_REASON)

                routed = route.route(_make_node("implement"), _make_config(routing=bad_routing), _base_snapshot(), NOW_ISO)
                self.assertIsNone(routed.get("placement"))
                self.assertEqual(routed.get("reason"), route.INVALID_NATIVE_CLOUD_LOCAL_BAN_REASON)

                self._write_cfg(bad_routing)
                loaded = route.load_config(config_dir=self.cfg_dir, enforce_launch_qualification=False)
                self.assertEqual(loaded.get("reason"), route.INVALID_NATIVE_CLOUD_LOCAL_BAN_REASON)

                pre = route.preflight_lanes_config(self.cfg_dir, repo=REPO_A)
                self.assertEqual(pre, route.INVALID_NATIVE_CLOUD_LOCAL_BAN_REASON)

                doc_report = doctor.run_doctor(config_dir=self.cfg_dir, env={"PATH": "/usr/bin:/bin"})
                self.assertFalse(doc_report["ok"], doc_report)
                self.assertTrue(
                    any(
                        f["check"] == "native_cloud_local_ban_invalid" and f["severity"] == "error"
                        for f in doc_report["findings"]
                    ),
                    doc_report,
                )

                with self.assertRaises(intake_split.SplitRefused) as raised:
                    split_worker._load_split_ban_map(self.cfg_dir)
                self.assertEqual(raised.exception.kind, route.INVALID_NATIVE_CLOUD_LOCAL_BAN_REASON)

                with mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.cfg_dir)}):
                    ban_map, disp_err = dispatch._load_dispatch_native_cloud_local_ban()
                self.assertIsNone(ban_map)
                self.assertEqual(disp_err, route.INVALID_NATIVE_CLOUD_LOCAL_BAN_REASON)


class TestNecessityMatrixRouting(unittest.TestCase):
    def _local_only_lanes(self, *, extra_lanes: list[dict] | None = None) -> dict:
        lanes = _base_lanes()
        lanes["lanes"] = [l for l in lanes["lanes"] if l["placement"] == "local"]
        if extra_lanes:
            lanes["lanes"].extend(extra_lanes)
        return lanes

    def test_normal_repo_bans_native_cloud_local_across_roles_and_allows_codex_grok(self) -> None:
        cfg = _make_config(lanes=self._local_only_lanes())
        snap = _base_snapshot()

        for node_type in ("implement", "review", "diagnose"):
            for banned_lane in ("agy-local", "claude-local", "cursor-local"):
                with self.subTest(node_type=node_type, lane=banned_lane):
                    res = route.route(_make_node(node_type), cfg, snap, NOW_ISO, placement_constraint=banned_lane)
                    self.assertIsNone(res.get("placement"), res)
                    self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(res, f"{banned_lane}/"), res)

            with self.subTest(node_type=node_type, legal="codex_or_grok"):
                res = route.route(_make_node(node_type), cfg, snap, NOW_ISO)
                self.assertEqual(res.get("placement"), "local", res)
                self.assertIn(res.get("agent"), ("codex", "grok"), res)

        # antigravity alias via lane orca_agent is also banned on local for normal repos.
        alias_lanes = self._local_only_lanes()
        for lane in alias_lanes["lanes"]:
            if lane["id"] == "codex-local":
                lane["orca_agent"] = "antigravity"
        alias_cfg = _make_config(lanes=alias_lanes)
        alias_res = route.route(_make_node("implement"), alias_cfg, snap, NOW_ISO, placement_constraint="codex-local")
        self.assertIsNone(alias_res.get("placement"), alias_res)
        self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(alias_res, "codex-local/"), alias_res)

    def test_normal_repo_bans_native_cloud_under_rework_bundle_high_risk_last_resort_and_edge_gates(self) -> None:
        lanes = self._local_only_lanes()
        # Keep only native-cloud local lanes to prove none of these modes bypass the ban.
        lanes["lanes"] = [l for l in lanes["lanes"] if l["agent"] in ("agy", "claude", "cursor")]
        routing = _base_routing()
        routing["paid_accounts"] = {"Gemini Models": ["acct-g-paid"]}
        # Add last_resort review rating on local claude.
        routing["ratings"].append({
            "id": "rev-claude-lr", "source": "catalog/model-info.json#claude-fable-5-2/high",
            "task_type": "review", "agent": "claude", "family": "anthropic", "group": "anthropic",
            "model": "claude-fable-5-2", "effort": {"small": "medium", "normal": "high", "high": "xhigh"},
            "priority": 9, "last_resort": True,
        })
        for r in routing["ratings"]:
            if r["task_type"] == "implement":
                r["roles"] = ["writer", "reviewer"]
                r["tiers"] = ["bounded_fix", "block_impl"]
        cfg = _make_config(routing=routing, lanes=lanes)

        # Paid-tier fallback (subscription exhausted, paid enough).
        paid_snap = _base_snapshot(paid_accounts=True)
        for acct in paid_snap["accounts"]:
            if acct["account"] == "acct-g1":
                acct["state"] = "exhausted"
        paid_res = route.route(_make_node("implement"), cfg, paid_snap, NOW_ISO)
        self.assertIsNone(paid_res.get("placement"), paid_res)
        self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(paid_res, "agy-local/"), paid_res)

        # Small-fix / S-tier promotion + host:local pin.
        small_fix = _make_node("implement", risk="small", extra={"est_lines": 20, "owned_files": ["src/a.py"]})
        sf_res = route.route(small_fix, cfg, _base_snapshot(), NOW_ISO, placement_constraint="host:local")
        self.assertIsNone(sf_res.get("placement"), sf_res)
        self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(sf_res, "agy-local/"), sf_res)

        # Rework (implement with prior_writer_family / excluded_writer_families).
        rework_node = _make_node("implement", extra={"prior_writer_family": "openai", "excluded_writer_families": ["openai"]})
        rw_res = route.route(rework_node, cfg, _base_snapshot(), NOW_ISO)
        self.assertIsNone(rw_res.get("placement"), rw_res)
        self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(rw_res, "claude-local/"), rw_res)

        # Bundle assign.
        bundle_node = _make_node("implement", extra={"bundle_assign": True, "size": {"estimate_lines": 50}})
        b_res = route.route(bundle_node, cfg, _base_snapshot(), NOW_ISO)
        self.assertIsNone(b_res.get("placement"), b_res)
        self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(b_res, "agy-local/"), b_res)

        # High-risk dual-blind.
        hr_node = _make_node("review", risk="high")
        hr_res = route.route(hr_node, cfg, _base_snapshot(), NOW_ISO, allow_single_seat_last_resort=True)
        self.assertIsNone(hr_res.get("placement"), hr_res)
        self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(hr_res, "claude-local/"), hr_res)

        # Force a real retry with only the last-resort rating eligible. The
        # projected egress restriction must not mask an explicit False on retry.
        fallback = copy.deepcopy(cfg)
        fallback["routing"]["ratings"] = [r for r in routing["ratings"] if r.get("last_resort")]
        retry_node = dict(hr_node, data_level="local_only")
        retry_options = dict(required_reviewer_families=1, allow_single_seat_last_resort=True)
        with mock.patch.object(route, "_route_core", wraps=route._route_core) as core:
            refused = route.route(retry_node, fallback, _base_snapshot(), NOW_ISO,
                                  trusted_local_only=False, **retry_options)
        self.assertEqual(refused.get("reason"), "no_legal_candidate", refused)
        self.assertEqual([c.kwargs.get("_last_resort", False) for c in core.call_args_list], [False, True])
        self.assertIs(core.call_args.kwargs["trusted_local_only"], False)
        allowed = route.route(retry_node, fallback, _base_snapshot(), NOW_ISO,
                              trusted_local_only=True, **retry_options)
        self.assertEqual(allowed.get("lane_id"), "claude-local", allowed)
        self.assertIs(allowed.get("last_resort"), True, allowed)

        # Cloud paused / exhausted does not spill to local native-cloud.
        cloud_and_local = _base_lanes()
        cloud_and_local["lanes"] = [
            l for l in cloud_and_local["lanes"] if l["agent"] in ("agy", "claude", "cursor")
        ]
        for l in cloud_and_local["lanes"]:
            if l["placement"] != "local":
                l["paused"] = True
        spill_res = route.route(_make_node("implement"), _make_config(lanes=cloud_and_local), _base_snapshot(), NOW_ISO)
        self.assertIsNone(spill_res.get("placement"), spill_res)
        self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(spill_res, "agy-local/"), spill_res)

    def test_agy_cloud_cap_2_does_not_spill_to_agy_local(self) -> None:
        lanes = _base_lanes()
        lanes["lanes"] = [l for l in lanes["lanes"] if l["id"] in ("agy-cloud", "agy-local", "codex-local")]
        limits = _base_limits()
        limits["max_inflight_dispatches_by_placement"] = {"value": {"agy_cloud": 2}, "source": "synth"}
        limits["max_inflight_dispatches_by_lane"] = {"value": {"agy-cloud": 2}, "source": "synth"}
        cfg = _make_config(lanes=lanes, limits=limits)
        res = route.route(_make_node("implement"), cfg, _base_snapshot(), NOW_ISO, inflight_by_lane={"agy-cloud": 2})
        self.assertEqual(res.get("lane_id"), "codex-local", res)
        self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(res, "agy-local/"), res)

    def test_verified_local_only_and_trusted_host_verify_allow_local_native_cloud_while_untrusted_signals_and_phi_refuse(self) -> None:
        lanes = self._local_only_lanes()
        lanes["lanes"] = [l for l in lanes["lanes"] if l["agent"] in ("agy", "claude", "cursor")]
        snap = _base_snapshot()

        # 1. Verified merged repo policy local_only=True with valid legacy entry and valid denied_placements.
        lo_policy = _merged_policy(
            {REPO_A: {"local_only": True, "repo_class": "local_only", "denied_placements": ["agy_cloud"]}},
            {REPO_A: {"local_only": True, "repo_class": "local_only"}},
        )
        lo_cfg = _make_config(repo_policy=lo_policy, lanes=lanes)
        for lid in ("agy-local", "claude-local", "cursor-local"):
            res = route.route(_make_node("implement"), lo_cfg, snap, NOW_ISO, placement_constraint=lid)
            self.assertEqual(res.get("lane_id"), lid, res)

        # 2. Explicit task data_level=local_only or task_local_only=True on trusted_normal repo.
        normal_cfg = _make_config(lanes=lanes)
        res_dl = route.route(_make_node("implement", extra={"data_level": "local_only"}), normal_cfg, snap, NOW_ISO, placement_constraint="agy-local")
        self.assertEqual(res_dl.get("lane_id"), "agy-local", res_dl)
        res_tlo = route.route(
            _make_node("implement", data={"repo_class": "normal", "task_local_only": True, "no_model_read": []}),
            normal_cfg, snap, NOW_ISO, placement_constraint="claude-local",
        )
        self.assertEqual(res_tlo.get("lane_id"), "claude-local", res_tlo)

        # 3. Trusted host_verify in node["work_kinds"] allowed on local.
        hv_res = route.route(
            _make_node("implement", extra={"work_kinds": ["host_verify"]}),
            normal_cfg, snap, NOW_ISO, placement_constraint="agy-local",
        )
        self.assertEqual(hv_res.get("lane_id"), "agy-local", hv_res)

        # 4. observed_work_kinds=["host_verify"] alone NOT allowed.
        obs_res = route.route(
            _make_node("implement", extra={"observed_work_kinds": ["host_verify"]}),
            normal_cfg, snap, NOW_ISO, placement_constraint="agy-local",
        )
        self.assertIsNone(obs_res.get("placement"), obs_res)
        self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(obs_res, "agy-local/"), obs_res)

        # 5. macos_only text alone NOT allowed.
        macos_res = route.route(
            _make_node("implement", extra={"acceptance": ["macos_only check on host"]}),
            normal_cfg, snap, NOW_ISO, placement_constraint="agy-local",
        )
        self.assertIsNone(macos_res.get("placement"), macos_res)
        self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(macos_res, "agy-local/"), macos_res)

        # 6. PHI remains strictly forbidden for all models (even with host_verify).
        phi_res = route.route(
            _make_node("implement", extra={"data_level": "phi", "work_kinds": ["host_verify"]}),
            normal_cfg, snap, NOW_ISO,
        )
        self.assertEqual(phi_res.get("reason"), policy.DATA_LEVEL_NO_MODEL_REASON, phi_res)


class TestProvenanceAndCrossRepoAgreement(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo_b_dir = self.root / "repo-b"
        self.repo_b_dir.mkdir()
        self._init_git_repo(self.repo_b_dir)

    def _init_git_repo(self, path: Path) -> str:
        env = _git_env(str(self.root / "home"))
        (self.root / "home").mkdir(exist_ok=True)
        git = lambda *a: subprocess.run(
            ["git", "-c", "gc.auto=0", "-c", "user.useConfigOnly=false", "-c", "user.email=", *a],
            env=env, check=True, capture_output=True, text=True,
        ).stdout.strip()
        git("init", "-q", str(path))
        (path / "README.md").write_text("synth\n", encoding="utf-8")
        (path / "AGENTS.md").write_text("# Synthetic Repo Rules\n", encoding="utf-8")
        git("-C", str(path), "add", "README.md", "AGENTS.md")
        git("-C", str(path), "commit", "-q", "-m", "init")
        return git("-C", str(path), "rev-parse", "HEAD")

    def test_policy_provenance_defensive_downgrades_and_spoof_rejection(self) -> None:
        # Missing legacy entry -> defensive_downgrade, egress blocked, native-cloud local banned.
        merged_missing_leg = _merged_policy(
            {REPO_A: {"local_only": False, "repo_class": "normal"}},
            {"other/repo": {"local_only": False, "repo_class": "normal"}},
        )
        dec = policy.classify_repo_policy(REPO_A, merged_missing_leg)
        self.assertEqual((dec.ok, dec.policy_level, dec.provenance, dec.trusted_local_only),
                         (True, "local_only", "defensive_downgrade", False))
        # Idempotent re-merge must NOT upgrade defensive_downgrade to trusted_local_only!
        remerged = policy.merge_repo_policies(merged_missing_leg, merged_missing_leg["legacy_policy"])
        dec_re = policy.classify_repo_policy(REPO_A, remerged)
        self.assertEqual((dec_re.provenance, dec_re.trusted_local_only), ("defensive_downgrade", False))

        res = route.route(_make_node("implement"), _make_config(repo_policy=merged_missing_leg), _base_snapshot(), NOW_ISO, placement_constraint="agy-local")
        self.assertIsNone(res.get("placement"), res)
        self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(res, "agy-local/"), res)
        # Cloud egress also remains blocked.
        res_cloud = route.route(_make_node("implement"), _make_config(repo_policy=merged_missing_leg), _base_snapshot(), NOW_ISO, placement_constraint="agy-cloud")
        self.assertIn("local_only", _excluded_reasons(res_cloud, "agy-cloud/"), res_cloud)

        # Invalid denied_placements=[] -> defensive_downgrade.
        merged_bad_dp = _merged_policy(
            {REPO_A: {"local_only": False, "repo_class": "normal", "denied_placements": []}},
            {REPO_A: {"local_only": False, "repo_class": "normal"}},
        )
        dec_dp = policy.classify_repo_policy(REPO_A, merged_bad_dp)
        self.assertEqual((dec_dp.ok, dec_dp.policy_level, dec_dp.provenance, dec_dp.trusted_local_only),
                         (True, "local_only", "defensive_downgrade", False))
        res_dp = route.route(_make_node("implement"), _make_config(repo_policy=merged_bad_dp), _base_snapshot(), NOW_ISO, placement_constraint="agy-local")
        self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(res_dp, "agy-local/"), res_dp)

        # > MAX_DENIED_PLACEMENTS union -> defensive_downgrade.
        with mock.patch.object(policy, "MAX_DENIED_PLACEMENTS", 1):
            merged_over = _merged_policy(
                {REPO_A: {"local_only": False, "repo_class": "normal", "denied_placements": ["remote-a"]}},
                {REPO_A: {"local_only": False, "repo_class": "normal", "denied_placements": ["agy_cloud"]}},
            )
            dec_over = policy.classify_repo_policy(REPO_A, merged_over)
            self.assertEqual((dec_over.ok, dec_over.policy_level, dec_over.provenance, dec_over.trusted_local_only),
                             (True, "local_only", "defensive_downgrade", False))
            res_over = route.route(_make_node("implement"), _make_config(repo_policy=merged_over), _base_snapshot(), NOW_ISO, placement_constraint="agy-local")
            self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(res_over, "agy-local/"), res_over)

        # Spoofed _merged_provenance on disk rejected fail-closed by load_repo_policy & load_repo_policy_checked.
        spoof_dir = self.root / "spoof-cfg"
        spoof_dir.mkdir()
        legacy = {"repos": {REPO_A: {"local_only": False, "repo_class": "normal"}}}
        (spoof_dir / "legacy.json").write_text(json.dumps(legacy), encoding="utf-8")
        (spoof_dir / "config.json").write_text(json.dumps({"legacy_repo_policy_path": "legacy.json"}), encoding="utf-8")
        spoof_pol = _signed_policy({REPO_A: {"local_only": False, "repo_class": "normal"}})
        spoof_pol[policy.REPO_PROVENANCE_KEY] = {REPO_A: "trusted_local_only"}
        (spoof_dir / "repo-policy.json").write_text(json.dumps(spoof_pol), encoding="utf-8")
        self.assertIsNone(policy.load_repo_policy(config_dir=spoof_dir))
        loaded_m, err_r, _ = policy.load_repo_policy_checked(config_dir=spoof_dir)
        self.assertIsNone(loaded_m)
        self.assertEqual(err_r, policy.POLICY_UNREADABLE_REASON)

        # Bad data_level ("bogus"), missing policy, unreadable policy, or absent repo MUST NOT grant local exemption.
        for label, bad_cfg, bad_node in (
            ("bad_data_level", _make_config(), _make_node("implement", extra={"data_level": "bogus"})),
            ("missing_policy", _make_config(repo_policy=None), _make_node("implement", extra={"data_level": "local_only"})),
            ("repo_absent", _make_config(), _make_node("implement", repo="org-synth/unlisted", extra={"data_level": "local_only"})),
        ):
            with self.subTest(case=label):
                if label == "missing_policy":
                    bad_cfg["repo_policy"] = None
                out = route.route(bad_node, bad_cfg, _base_snapshot(), NOW_ISO, placement_constraint="agy-local")
                self.assertIsNone(out.get("placement"), out)
                self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(out, "agy-local/"), out)

    def _seed_cross_repo_review(
        self,
        tag: str,
        *,
        writer_level: str = "normal",
        review_level: str = "normal",
    ) -> tuple[Path, str, Path]:
        sd = self.root / f"sd-{tag}"
        sd.mkdir()
        base_b = self._init_git_repo(self.root / f"rb-{tag}")
        local_exec = {
            "repos": {REPO_A: str(self.repo_dir), REPO_B: str(self.root / f"rb-{tag}")},
            "repo_push_urls": {REPO_A: "https://example.invalid/a.git", REPO_B: "https://example.invalid/b.git"},
            "repo_selectors": {REPO_A: "id:proj_a", REPO_B: "id:proj_b"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "agents": {"agy": "antigravity", "claude": "claude", "codex": "codex", "grok": "grok"},
        }
        self.write_operator_configs(
            routing=_base_routing(include_ban=True),
            lanes=_base_lanes(),
            limits=_base_limits(),
            local_exec=local_exec,
        )
        # Writer handover on REPO_A, completed as openai.
        w_ho = self.root / f"ho-w-{tag}.json"
        w_ho.write_text(json.dumps({
            "item_ref": f"w-{tag}", "kind": "implement", "repo": REPO_A, "risk_tier": "normal",
            "data_level": writer_level, "base_sha": self.base_sha, "handed_at": "2026-12-28T10:00:00Z",
            "owned_files": ["src/app.py"],
            "acceptance": ["ok"], "source": {"plan_sha256": self.PLAN_SHA, "approval": "manual"},
        }), encoding="utf-8")
        r_ho = self.root / f"ho-r-{tag}.json"
        r_ho.write_text(json.dumps({
            "item_ref": f"r-{tag}", "kind": "review", "repo": REPO_B, "risk_tier": "normal",
            "data_level": review_level, "base_sha": base_b, "handed_at": "2026-12-28T10:01:00Z",
            "review_role": "blind_primary",
            "writer_node": {"id": f"w-{tag}", "type": "implement", "risk": "normal", "actual_family": "openai", "mainline": f"w-{tag}"},
            "acceptance": ["ok"], "source": {"plan_sha256": self.PLAN_SHA, "approval": "manual"},
        }), encoding="utf-8")

        def run_cli(*argv: str):
            out, err = io.StringIO(), io.StringIO()
            env = {"WORKRO_CONFIG_DIR": str(self.config_dir), "WORKRO_STATE_DIR": str(sd)}
            with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["--state-dir", str(sd), *argv])
            return code, json.loads(out.getvalue().splitlines()[-1]) if out.getvalue().strip() else {}

        self.assertEqual(run_cli("intake-handover", str(w_ho))[0], 0)
        self.assertEqual(run_cli("plan", f"w-{tag}")[0], 0)
        self.assertEqual(run_cli("next")[0], 0)
        led = ledger.Ledger(str(sd))
        led.append({
            "type": "submit", "node": f"w-{tag}", "graph": f"w-{tag}", "node_type": "implement", "status": "submitted",
            "state": "submitted", "placement": "local", "lane": "codex-local", "agent": "codex",
            "model": "gpt-6.2-sol", "effort": "high", "account": "acct-o1", "family": "openai",
            "attempt": 1, "fence": 1, "repo": REPO_A, "sha": self.base_sha, "sample_ref": "disp-w1", "timestamp": 10.0,
        })
        led.append({
            "type": "receipt", "node": f"w-{tag}", "graph": f"w-{tag}", "node_type": "implement", "status": "completed",
            "state": "completed", "reason": "ok", "exit_code": 0, "placement": "local", "lane": "codex-local", "agent": "codex",
            "model": "gpt-6.2-sol", "effort": "high", "account": "acct-o1", "family": "openai",
            "attempt": 1, "fence": 1, "repo": REPO_A, "sha": self.base_sha, "commit": self.base_sha, "sample_ref": "disp-w1", "timestamp": 11.0,
        })
        self.assertEqual(run_cli("intake-handover", str(r_ho))[0], 0)
        self.assertEqual(run_cli("plan", f"r-{tag}")[0], 0)
        self.assertEqual(run_cli("next")[0], 0)
        spec = self.root / f"spec-r-{tag}.md"
        spec.write_text("Synthetic review spec.\n", encoding="utf-8")
        return sd, f"r-{tag}", spec

    def test_cross_repo_review_route_and_dispatch_agree_across_all_provenance_cases(self) -> None:
        normal = {"local_only": False, "repo_class": "normal"}
        local_only_entry = {"local_only": True, "repo_class": "local_only"}
        bad_dp = {"local_only": False, "repo_class": "normal", "denied_placements": []}

        cases = [
            # (tag, workro_repos, legacy_repos, writer_level, review_level, expect_local_agy_allowed)
            ("normal_x_missing_leg", {REPO_A: normal, REPO_B: normal}, {REPO_B: normal}, "normal", "normal", False),
            ("normal_x_bad_dp", {REPO_A: bad_dp, REPO_B: normal}, {REPO_A: normal, REPO_B: normal}, "normal", "normal", False),
            ("normal_x_normal", {REPO_A: normal, REPO_B: normal}, {REPO_A: normal, REPO_B: normal}, "normal", "normal", False),
            ("trusted_lo_writer_repo", {REPO_A: local_only_entry, REPO_B: normal}, {REPO_A: local_only_entry, REPO_B: normal}, "normal", "normal", True),
            ("explicit_lo_writer_ho", {REPO_A: normal, REPO_B: normal}, {REPO_A: normal, REPO_B: normal}, "local_only", "normal", True),
            ("explicit_lo_review_ho", {REPO_A: normal, REPO_B: normal}, {REPO_A: normal, REPO_B: normal}, "normal", "local_only", True),
            ("bad_writer_explicit_review", {REPO_A: bad_dp, REPO_B: normal}, {REPO_A: normal, REPO_B: normal}, "normal", "local_only", False),
            ("bad_review_explicit_writer", {REPO_A: normal, REPO_B: bad_dp}, {REPO_A: normal, REPO_B: normal}, "local_only", "normal", False),
        ]

        for tag, w_repos, l_repos, w_lv, r_lv, expect_allowed in cases:
            with self.subTest(case=tag):
                sd, review_id, spec = self._seed_cross_repo_review(tag, writer_level=w_lv, review_level=r_lv)
                _write_dual_policy(self.config_dir, w_repos, {"repos": l_repos})
                snap = _base_snapshot()
                fresh_now = datetime.now(timezone.utc).isoformat()
                snap["taken_at"] = fresh_now
                snap["remote_load"]["taken_at"] = fresh_now
                env = {"WORKRO_CONFIG_DIR": str(self.config_dir), "WORKRO_STATE_DIR": str(sd)}

                # 1. workro route pinned to agy-local
                out, err = io.StringIO(), io.StringIO()
                with (
                    mock.patch.dict(os.environ, env),
                    mock.patch.object(readings, "snapshot", return_value=snap),
                    contextlib.redirect_stdout(out),
                    contextlib.redirect_stderr(err),
                ):
                    rc = cli.main(["--state-dir", str(sd), "route", review_id, "--placement", "agy-local"])
                payload = json.loads(out.getvalue().splitlines()[-1])
                if not expect_allowed:
                    self.assertEqual(rc, 1, payload)
                    self.assertIn(
                        route.NATIVE_CLOUD_LOCAL_BAN_REASON,
                        _excluded_reasons(payload, "agy-local/"),
                        payload,
                    )
                    # Cloud egress is ALSO still blocked for cross-repo review.
                    out_c = io.StringIO()
                    with (
                        mock.patch.dict(os.environ, env),
                        mock.patch.object(readings, "snapshot", return_value=snap),
                        contextlib.redirect_stdout(out_c),
                    ):
                        rc_c = cli.main(["--state-dir", str(sd), "route", review_id, "--placement", "agy-cloud"])
                    self.assertEqual(rc_c, 1)
                    cloud_payload = json.loads(out_c.getvalue().splitlines()[-1])
                    self.assertEqual(cloud_payload.get("reason"), "data_level_local_only", cloud_payload)

                    # And dispatch on a stale agy-local route agrees and refuses with native_cloud_local_ban!
                    led = ledger.Ledger(str(sd))
                    rev_claim = [ev for ev in led.read_events() if ev.get("type") == "claim" and ev.get("node") == review_id][-1]
                    led.append({
                        "type": "route", "node": review_id,
                        "attempt": rev_claim["attempt"], "fence": rev_claim["fence"], "timestamp": 20.0,
                        "reason": "routed", "single_legal_candidate": False,
                        "placement": "local", "lane": "agy-local", "agent": "agy",
                        "model": "gemini-4-neon", "effort": "high", "account": "acct-g1", "family": "google",
                    })
                    with (
                        mock.patch.dict(os.environ, env),
                        mock.patch.object(exec_local, "prepare_local_base", side_effect=AssertionError("should not prepare base")),
                    ):
                        d_rc, d_res = dispatch.dispatch_node(
                            ledger=led, node_id=review_id, spec_file=str(spec),
                            find_node_context=cli._find_node_context,
                            handover_record_loader=cli._handover_record,
                        )
                    self.assertEqual((d_rc, d_res["dispatched"], d_res["reason"]), (1, False, route.NATIVE_CLOUD_LOCAL_BAN_REASON))
                else:
                    self.assertEqual(rc, 0, payload)
                    self.assertEqual(payload["decision"]["lane_id"], "agy-local", payload)
                    # Dispatch also agrees and reaches execute_local (mocked cleanly).
                    led = ledger.Ledger(str(sd))
                    fake_exec = exec_local.ExecutionResult(
                        status="submitted", submitted=True, retryable=False, slot_kept=True,
                        node_id=review_id, task_id=review_id, attempt_id=1, lane="agy-local",
                        agent="agy", model="gemini-4-neon", effort="high",
                        dispatch_id="disp-r-ok", reason="submitted", exit_code=0,
                    )
                    with (
                        mock.patch.dict(os.environ, env),
                        mock.patch.object(exec_local, "prepare_local_base", return_value=None),
                        mock.patch.object(exec_local, "execute_local", return_value=fake_exec) as mock_exec,
                    ):
                        d_rc, d_res = dispatch.dispatch_node(
                            ledger=led, node_id=review_id, spec_file=str(spec),
                            find_node_context=cli._find_node_context,
                            handover_record_loader=cli._handover_record,
                        )
                    self.assertEqual((d_rc, d_res["dispatched"]), (0, True), d_res)
                    mock_exec.assert_called_once()


class TestDispatchRevalidationAndLaunchIdentity(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.non_repo_bin = self.root / "fake-non-repo"
        self.non_repo_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(self.non_repo_bin, 0o755)
        self.non_repo_bin_2 = self.root / "fake-non-repo-2"
        self.non_repo_bin_2.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(self.non_repo_bin_2, 0o755)

    def _setup_node(
        self,
        tag: str,
        *,
        node_type: str = "implement",
        route_lane: str = "agy-local",
        route_agent: str = "agy",
        route_model: str = "gemini-4-neon",
        route_family: str = "google",
        route_account: str = "acct-g1",
        lanes: dict | None = None,
        local_exec: dict | None = None,
        include_routing: bool = True,
        repo_entry: dict | None = None,
    ) -> tuple[ledger.Ledger, str, Path, dict]:
        sd = self.root / f"sd-{tag}"
        sd.mkdir()
        lanes_doc = _base_lanes() if lanes is None else lanes
        if local_exec is None:
            local_exec = {
                "repos": {REPO_A: str(self.repo_dir)},
                "repo_push_urls": {REPO_A: "https://example.invalid/a.git"},
                "repo_selectors": {REPO_A: "id:proj_a"},
                "entries": {"orca_cmd": "orca", "git_cmd": "git", "local_non_repo": str(self.non_repo_bin)},
                "agents": {"agy": "antigravity", "claude": "claude", "cursor": "cursor", "codex": "codex", "grok": "grok"},
            }
        self.write_operator_configs(
            routing=_base_routing(include_ban=True),
            lanes=lanes_doc,
            limits=_base_limits(),
            local_exec=local_exec,
        )
        if not include_routing:
            (self.config_dir / "routing.json").unlink()
        entry = {"local_only": False, "repo_class": "normal"} if repo_entry is None else repo_entry
        write_synthetic_repo_policy(self.config_dir, REPO_A, entry=entry)

        node_id = f"n-{tag}"
        ho_path = self.root / f"ho-{tag}.json"
        ho_doc: dict = {
            "item_ref": node_id, "kind": node_type, "repo": REPO_A, "risk_tier": "normal",
            "data_level": "normal", "base_sha": self.base_sha, "handed_at": "2026-12-28T10:00:00Z",
            "acceptance": ["ok"], "source": {"plan_sha256": self.PLAN_SHA, "approval": "manual"},
        }
        if node_type == "implement":
            ho_doc["owned_files"] = ["src/app.py"]
        ho_path.write_text(json.dumps(ho_doc), encoding="utf-8")
        env = {"WORKRO_CONFIG_DIR": str(self.config_dir), "WORKRO_STATE_DIR": str(sd)}
        for cmd in (["intake-handover", str(ho_path)], ["plan", node_id], ["next"]):
            out = io.StringIO()
            with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
                rc = cli.main(["--state-dir", str(sd), *cmd])
            self.assertEqual(rc, 0, out.getvalue())

        led = ledger.Ledger(str(sd))
        led.append({
            "type": "route", "node": node_id, "attempt": 1, "fence": 1, "timestamp": 100.0,
            "reason": "routed", "single_legal_candidate": False,
            "placement": "local", "lane": route_lane, "agent": route_agent,
            "model": route_model, "effort": "high", "account": route_account, "family": route_family,
        })
        spec = self.root / f"spec-{tag}.md"
        spec.write_text("Synthetic task spec.\n", encoding="utf-8")
        return led, node_id, spec, env

    def test_stale_local_route_and_alias_overrides_refused_before_prepare_local_base(self) -> None:
        # 1. Stale local route for claude, cursor, agy (and missing routing.json default).
        for tag, lane, agent, model, fam, acct, inc_rt in (
            ("stale-agy", "agy-local", "agy", "gemini-4-neon", "google", "acct-g1", True),
            ("stale-claude", "claude-local", "claude", "claude-fable-5-2", "anthropic", "acct-c1", True),
            ("stale-cursor", "cursor-local", "cursor", "composer-2.5", "cursor", "acct-u1", True),
            ("missing-rt-agy", "agy-local", "agy", "gemini-4-neon", "google", "acct-g1", False),
        ):
            with self.subTest(case=tag):
                led, nid, spec, env = self._setup_node(
                    tag, route_lane=lane, route_agent=agent, route_model=model,
                    route_family=fam, route_account=acct, include_routing=inc_rt,
                )
                with (
                    mock.patch.dict(os.environ, env),
                    mock.patch.object(exec_local, "prepare_local_base", side_effect=AssertionError("must not call")) as mock_prep,
                ):
                    rc, res = dispatch.dispatch_node(
                        ledger=led, node_id=nid, spec_file=str(spec),
                        find_node_context=cli._find_node_context,
                        handover_record_loader=cli._handover_record,
                    )
                self.assertEqual((rc, res["dispatched"], res["reason"]), (1, False, route.NATIVE_CLOUD_LOCAL_BAN_REASON))
                mock_prep.assert_not_called()

        # 2. Alias override via lane_cfg.orca_agent="antigravity" on codex-local.
        lanes_alias = _base_lanes()
        for l in lanes_alias["lanes"]:
            if l["id"] == "codex-local":
                l["orca_agent"] = "antigravity"
        led, nid, spec, env = self._setup_node(
            "lane-orca-alias", route_lane="codex-local", route_agent="codex",
            route_model="gpt-6.2-sol", route_family="openai", route_account="acct-o1", lanes=lanes_alias,
        )
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(exec_local, "prepare_local_base", side_effect=AssertionError("must not call")) as mock_prep,
        ):
            rc, res = dispatch.dispatch_node(
                ledger=led, node_id=nid, spec_file=str(spec),
                find_node_context=cli._find_node_context,
                handover_record_loader=cli._handover_record,
            )
        self.assertEqual((rc, res["dispatched"], res["reason"]), (1, False, route.NATIVE_CLOUD_LOCAL_BAN_REASON))
        mock_prep.assert_not_called()

        # 3. Alias override via local-exec.json agents={"codex": "antigravity"}.
        le_alias = {
            "repos": {REPO_A: str(self.repo_dir)},
            "repo_push_urls": {REPO_A: "https://example.invalid/a.git"},
            "repo_selectors": {REPO_A: "id:proj_a"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "agents": {"codex": "antigravity"},
        }
        led2, nid2, spec2, env2 = self._setup_node(
            "exec-agents-alias", route_lane="codex-local", route_agent="codex",
            route_model="gpt-6.2-sol", route_family="openai", route_account="acct-o1", local_exec=le_alias,
        )
        with (
            mock.patch.dict(os.environ, env2),
            mock.patch.object(exec_local, "prepare_local_base", side_effect=AssertionError("must not call")) as mock_prep2,
        ):
            rc2, res2 = dispatch.dispatch_node(
                ledger=led2, node_id=nid2, spec_file=str(spec2),
                find_node_context=cli._find_node_context,
                handover_record_loader=cli._handover_record,
            )
        self.assertEqual((rc2, res2["dispatched"], res2["reason"]), (1, False, route.NATIVE_CLOUD_LOCAL_BAN_REASON))
        mock_prep2.assert_not_called()

    def test_driver_review_copy_does_not_promote_an_old_restriction(self) -> None:
        merged = _merged_policy({REPO_A: {"local_only": False}})
        review = {"item_ref": "r", "kind": "review", "data_level": "local_only", "writer_node": {"id": "w"}}
        for intake in (None, "defensive_downgrade", "trusted_normal"):
            writer = {"item_ref": "w", "kind": "implement", "data_level": "local_only",
                      "source": {"approval": "workro-run:driver"}}
            if intake:
                writer["intake_policy_provenance"] = intake
            events = [{"type": "handover", "node": rec["item_ref"], "repo": REPO_A,
                       "data_level": "local_only", "graph": json.dumps(rec)} for rec in (writer, review)]
            events.append({"type": "graph_accepted", "node": "r", "writer_node_id": "w"})
            for rec, ev in zip((writer, review), events):
                with self.subTest(intake=intake, kind=rec["kind"]):
                    node = {"type": rec["kind"], "id": ev["node"], "repo": REPO_A,
                            "data": {"task_local_only": True}}
                    authorized = cli.resolve_trusted_local_only_necessity(
                        node, rec, ev, None, events, str(self.root), {}, merged,
                    )
                    self.assertEqual(authorized, intake == "trusted_normal")

    def test_unrelated_diagnose_cannot_authorize_writer(self) -> None:
        led, nid, spec, env = self._setup_node("unbound")
        path = self.root / "unrelated.json"
        path.write_text(json.dumps({
            "item_ref": "unrelated", "repo": REPO_A, "kind": "diagnose",
            "risk_tier": "normal", "handed_at": NOW_ISO, "acceptance": ["ok"],
            "data_level": "local_only", "writer_node": {
                "id": nid, "type": "implement", "risk": "normal", "actual_family": "google", "mainline": nid,
            },
        }))
        snap = _base_snapshot()
        snap["taken_at"] = datetime.now(timezone.utc).isoformat()
        with mock.patch.dict(os.environ, env), mock.patch.object(readings, "snapshot", return_value=snap):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["intake-handover", str(path)]), 0)
                self.assertEqual(cli.main(["plan", "unrelated"]), 0)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli.main(["route", nid, "--placement", "agy-local"])
            self.assertEqual(rc, 1, out.getvalue())
            self.assertIn("native_cloud_local_ban", _excluded_reasons(json.loads(out.getvalue()), "agy-local/"))
            with mock.patch.object(exec_local, "prepare_local_base", side_effect=AssertionError("unexpected checkout")):
                rc, result = dispatch.dispatch_node(
                    ledger=led, node_id=nid, spec_file=str(spec),
                    find_node_context=cli._find_node_context, handover_record_loader=cli._handover_record,
                )
            self.assertEqual((rc, result["reason"]), (1, "native_cloud_local_ban"))

    def test_mid_dispatch_drift_under_lock_refuses_before_submit(self) -> None:
        # Case A: mid-dispatch drift to banned orca_agent -> native_cloud_local_ban.
        # Case B: mid-dispatch drift of orca_cmd -> launch_identity_changed.
        for tag, mutate_kind, expected_reason in (
            ("drift-ban", "ban", route.NATIVE_CLOUD_LOCAL_BAN_REASON),
            ("drift-id", "agent", "launch_identity_changed"),
            ("drift-cmd", "orca_cmd", "launch_identity_changed"),
            ("drift-lane", "lane", route.NATIVE_CLOUD_LOCAL_BAN_REASON),
            ("drift-other", "other", "launch_identity_changed"),
        ):
            with self.subTest(case=tag):
                led, nid, spec, env = self._setup_node(
                    tag, route_lane="codex-local", route_agent="codex",
                    route_model="gpt-6.2-sol", route_family="openai", route_account="acct-o1",
                )
                real_resolve = exec_local.resolve_dispatch_environment
                calls = [0]

                def drifting_resolve(*args, **kwargs):
                    calls[0] += 1
                    if calls[0] == 2:
                        le_path = self.config_dir / "local-exec.json"
                        doc = json.loads(le_path.read_text(encoding="utf-8"))
                        if mutate_kind in ("lane", "other"):
                            le_path = self.config_dir / "lanes.json"
                            doc = json.loads(le_path.read_text())
                            lane = next(row for row in doc["lanes"] if row["id"] == "codex-local")
                            lane["agent"] = "claude" if mutate_kind == "lane" else "grok"
                        elif mutate_kind == "orca_cmd":
                            doc["entries"]["orca_cmd"] = str(self.non_repo_bin_2)
                        else:
                            doc["agents"]["codex"] = "antigravity" if mutate_kind == "ban" else "grok"
                        le_path.write_text(json.dumps(doc), encoding="utf-8")
                    return real_resolve(*args, **kwargs)

                with (
                    mock.patch.dict(os.environ, env),
                    mock.patch.object(exec_local, "prepare_local_base", return_value=None),
                    mock.patch.object(exec_local, "resolve_dispatch_environment", side_effect=drifting_resolve),
                    mock.patch.object(exec_local, "execute_local", side_effect=AssertionError("must not submit")) as mock_exec,
                ):
                    rc, res = dispatch.dispatch_node(
                        ledger=led, node_id=nid, spec_file=str(spec),
                        find_node_context=cli._find_node_context,
                        handover_record_loader=cli._handover_record,
                    )
                self.assertEqual((rc, res["dispatched"], res["reason"]), (1, False, expected_reason), res)
                mock_exec.assert_not_called()

    def test_diagnose_checks_routing_before_model_loading(self) -> None:
        lanes = _base_lanes()
        next(row for row in lanes["lanes"] if row["id"] == "agy-local")["entry"] = str(self.non_repo_bin)
        led, nid, spec, env = self._setup_node("routing", node_type="diagnose", lanes=lanes)
        path = self.config_dir / "routing.json"
        for contents, reason in ((None, "native_cloud_local_ban"), ("{", "invalid_config"),
                                 ('{"native_cloud_local_ban":{}}', "invalid_native_cloud_local_ban")):
            with self.subTest(routing=contents), mock.patch.dict(os.environ, env):
                if contents is None:
                    path.unlink()
                else:
                    path.write_text(contents)
                rc, res = dispatch.dispatch_node(
                    ledger=led, node_id=nid, spec_file=str(spec),
                    find_node_context=cli._find_node_context, handover_record_loader=cli._handover_record,
                )
                self.assertEqual((rc, res["dispatched"], res["reason"]), (1, False, reason))

    def test_non_repo_local_entry_and_drift(self) -> None:
        # 1. codex diagnose succeeds cleanly WITHOUT calling _resolve_orca_agent (no Orca agent mapping needed).
        non_repo_lanes = _base_lanes()
        for lane in non_repo_lanes["lanes"]:
            if lane["placement"] == "local":
                lane["entry"] = str(self.non_repo_bin)
        le_no_agents = {
            "repos": {REPO_A: str(self.repo_dir)},
            "repo_push_urls": {REPO_A: "https://example.invalid/a.git"},
            "repo_selectors": {REPO_A: "id:proj_a"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git", "local_non_repo": str(self.non_repo_bin)},
        }
        led, nid, spec, env = self._setup_node(
            "nonrepo-codex", node_type="diagnose", route_lane="codex-local", route_agent="codex",
            route_model="gpt-6.2-sol", route_family="openai", route_account="acct-o1",
            lanes=non_repo_lanes, local_exec=le_no_agents,
        )
        fake_res = exec_local.ExecutionResult(
            status="completed", submitted=True, retryable=False, slot_kept=False,
            node_id=nid, task_id=nid, attempt_id=1, lane="codex-local",
            agent="codex", model="gpt-6.2-sol", effort="high",
            dispatch_id="disp-diag-1", reason="completed", exit_code=0,
        )
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(exec_local, "_resolve_orca_agent", side_effect=AssertionError("must not call _resolve_orca_agent")),
            mock.patch.object(exec_local, "execute_local", return_value=fake_res) as mock_exec,
        ):
            rc, res = dispatch.dispatch_node(
                ledger=led, node_id=nid, spec_file=str(spec),
                find_node_context=cli._find_node_context,
                handover_record_loader=cli._handover_record,
            )
        self.assertEqual((rc, res["dispatched"]), (0, True), res)
        mock_exec.assert_called_once()

        # 2. claude/agy/cursor diagnose refuses with native_cloud_local_ban.
        for tag, lane, agent, model, fam, acct in (
            ("nonrepo-claude", "claude-local", "claude", "claude-fable-5-2", "anthropic", "acct-c1"),
            ("nonrepo-agy", "agy-local", "agy", "gemini-4-neon", "google", "acct-g1"),
            ("nonrepo-cursor", "cursor-local", "cursor", "composer-2.5", "cursor", "acct-u1"),
        ):
            with self.subTest(case=tag):
                led_b, nid_b, spec_b, env_b = self._setup_node(
                    tag, node_type="diagnose", route_lane=lane, route_agent=agent,
                    route_model=model, route_family=fam, route_account=acct,
                    lanes=non_repo_lanes, local_exec=le_no_agents,
                )
                with (
                    mock.patch.dict(os.environ, env_b),
                    mock.patch.object(exec_local, "_resolve_orca_agent", side_effect=AssertionError("must not call")),
                    mock.patch.object(exec_local, "execute_local", side_effect=AssertionError("must not submit")),
                ):
                    rc_b, res_b = dispatch.dispatch_node(
                        ledger=led_b, node_id=nid_b, spec_file=str(spec_b),
                        find_node_context=cli._find_node_context,
                        handover_record_loader=cli._handover_record,
                    )
                self.assertEqual((rc_b, res_b["dispatched"], res_b["reason"]), (1, False, route.NATIVE_CLOUD_LOCAL_BAN_REASON))

        # 3. Mid-dispatch local_cfg.non_repo_entry drift refuses with launch_identity_changed.
        for update_lane in (False, True):
            with self.subTest(update_lane=update_lane):
                self._assert_non_repo_drift(non_repo_lanes, le_no_agents, update_lane)

    def _assert_non_repo_drift(self, non_repo_lanes, le_no_agents, update_lane):
        led_d, nid_d, spec_d, env_d = self._setup_node(
            f"nonrepo-drift-{update_lane}", node_type="diagnose", route_lane="codex-local", route_agent="codex",
            route_model="gpt-6.2-sol", route_family="openai", route_account="acct-o1",
            lanes=non_repo_lanes, local_exec=le_no_agents,
        )
        real_resolve = exec_local.resolve_dispatch_environment
        seen = [0]

        def drift_non_repo(*args, **kwargs):
            seen[0] += 1
            if seen[0] == 2:
                le_path = self.config_dir / "local-exec.json"
                doc = json.loads(le_path.read_text(encoding="utf-8"))
                doc["entries"]["local_non_repo"] = str(self.non_repo_bin_2)
                le_path.write_text(json.dumps(doc), encoding="utf-8")
                if not update_lane:
                    return real_resolve(*args, **kwargs)
                lanes_path = self.config_dir / "lanes.json"
                ldoc = json.loads(lanes_path.read_text(encoding="utf-8"))
                for row in ldoc["lanes"]:
                    if row["id"] == "codex-local":
                        row["entry"] = str(self.non_repo_bin_2)
                lanes_path.write_text(json.dumps(ldoc), encoding="utf-8")
            return real_resolve(*args, **kwargs)

        with (
            mock.patch.dict(os.environ, env_d),
            mock.patch.object(exec_local, "resolve_dispatch_environment", side_effect=drift_non_repo),
            mock.patch.object(exec_local, "execute_local", side_effect=AssertionError("must not submit")),
        ):
            rc_d, res_d = dispatch.dispatch_node(
                ledger=led_d, node_id=nid_d, spec_file=str(spec_d),
                find_node_context=cli._find_node_context,
                handover_record_loader=cli._handover_record,
            )
        self.assertEqual((rc_d, res_d["dispatched"], res_d["reason"]), (1, False, "launch_identity_changed"), res_d)

    def test_already_submitted_local_native_cloud_run_still_reports_cleanly(self) -> None:
        led, nid, _, env = self._setup_node(
            "already-sub", route_lane="agy-local", route_agent="agy",
            route_model="gemini-4-neon", route_family="google", route_account="acct-g1",
        )
        wt = self.root / "wt-already-sub"
        branch = f"workro/{nid}"
        git_env = _git_env(str(self.root / "home"))
        (self.root / "home").mkdir(exist_ok=True)
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "worktree", "add", "-q", "-b", branch, str(wt), self.base_sha],
            env=git_env, check=True, capture_output=True, text=True,
        )
        (wt / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt), "add", "src/app.py"], env=git_env, check=True, capture_output=True, text=True)
        subprocess.run(
            ["git", "-c", "user.useConfigOnly=false", "-c", "user.email=", "-C", str(wt), "commit", "-q", "-m", "synth change"],
            env=git_env, check=True, capture_output=True, text=True,
        )
        led.append({
            "type": "claim", "node": nid, "graph": nid, "node_type": "implement",
            "status": "write_ahead", "state": "write_ahead",
            "reason": "write_ahead_entry:orca orchestration worker-start",
            "placement": "local",
            "lane": "agy-local", "agent": "agy", "model": "gemini-4-neon", "effort": "high",
            "account": "acct-g1", "family": "google", "attempt": 1, "fence": 1,
            "repo": REPO_A, "sha": self.base_sha, "branch": branch, "timestamp": 104.0,
        })
        led.append({
            "type": "submit", "node": nid, "graph": nid, "node_type": "implement", "status": "submitted",
            "state": "submitted", "placement": "local", "lane": "agy-local", "agent": "agy",
            "model": "gemini-4-neon", "effort": "high", "account": "acct-g1", "family": "google",
            "attempt": 1, "fence": 1, "repo": REPO_A, "sha": self.base_sha,
            "worktree_path": str(wt), "branch": branch,
            "sample_ref": "disp-existing-1", "timestamp": 105.0,
        })
        done_file = self.root / "worker-done.json"
        done_file.write_text(json.dumps({
            "taskId": nid, "dispatchId": "disp-existing-1", "outcome": "succeeded",
        }), encoding="utf-8")
        with mock.patch.dict(os.environ, env):
            rc, rep = dispatch.report_node(
                ledger=led, node_id=nid,
                report_file=str(done_file),
                find_node_context=cli._find_node_context,
                now=110.0,
            )
        self.assertEqual((rc, rep["reported"]), (0, True), rep)


class TestSplitWorkerAndRecovery(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-nclb-split-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.repo = self.root / "repo"
        self.cfg = self.root / "cfg"
        self.state = self.root / "state"
        self.home = self.root / "home"
        self.cfg.mkdir()
        self.home.mkdir()
        env = _git_env(str(self.home))
        git = lambda *a: subprocess.run(
            ["git", "-c", "gc.auto=0", "-c", "user.useConfigOnly=false", "-c", "user.email=", *a],
            env=env, check=True, capture_output=True, text=True,
        ).stdout
        git("init", "-q", str(self.repo))
        for rel, body in _FIXTURE_FILES.items():
            p = self.repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")
        git("-C", str(self.repo), "add", "--", *sorted(_FIXTURE_FILES))
        git("-C", str(self.repo), "commit", "-q", "-m", "fixture")
        self.base = git("-C", str(self.repo), "rev-parse", "HEAD").strip()
        self.orca = self.root / "fake-orca"
        self.orca.write_text(_FAKE_ORCA.format(root=str(self.root), cfg=str(self.cfg)), encoding="utf-8")
        os.chmod(self.orca, os.stat(self.orca).st_mode | stat.S_IXUSR)
        (self.cfg / "limits.json").write_text('{"local_workers":[1,1]}', encoding="utf-8")
        (self.cfg / "local-exec.json").write_text(json.dumps({
            "entries": {"orca_cmd": str(self.orca)},
            "repos": {REPO_A: str(self.repo)},
            "repo_selectors": {REPO_A: "id:proj_synth_1"},
            "worktree_selectors": {REPO_A: "new-child"},
            "agents": {"agy": "antigravity", "claude": "claude", "cursor": "cursor", "codex": "codex"},
        }), encoding="utf-8")
        self.plan = {
            "tasks": [
                _task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"]),
                _task("beta", ["src/pkg/beta.py", "tests/test_beta.py"]),
            ]
        }
        (self.root / "orca-ctrl.json").write_text(
            json.dumps({"mode": "ok", "stop_confirms": True, "plan": self.plan}),
            encoding="utf-8",
        )
        p = mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.cfg), "WORKRO_STATE_DIR": str(self.state)})
        p.start()
        self.addCleanup(p.stop)

    def _log(self) -> list[dict]:
        p = self.root / "orca-log.jsonl"
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []

    def _starts(self) -> list[dict]:
        return [e for e in self._log() if e["argv"][:2] == ["orchestration", "worker-start"]]

    def _seats(self) -> dict:
        return host_reservations.counts("local", config_dir=self.cfg, runner=lambda *a, **kw: (1, ""))

    def _goal(self, tag: str) -> tuple[Path, Path]:
        g = self.root / f"goal-{tag}.md"
        g.write_text(f"# Goal {tag}\n\nUpdate alpha and beta.\n", encoding="utf-8")
        return g, self.root / f"out-{tag}"

    def _run_split(self, goal: Path, out_d: Path, *, route_fn, reply_source=None):
        out, err = io.StringIO(), io.StringIO()
        kw = {"split_route_fn": route_fn, **({} if reply_source is None else {"split_reply_source": reply_source})}
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(
                ["split", str(goal), "--repo", str(self.repo), "--base-sha", self.base, "--out", str(out_d), "--repo-id", REPO_A],
                **kw,
            )
        return code, out.getvalue(), err.getvalue()

    def test_split_worker_bans_native_cloud_declared_or_resolved_and_fails_closed_when_routing_missing(self) -> None:
        # Missing routing.json fails closed to DEFAULT_NATIVE_CLOUD_LOCAL_BAN:
        # bans normal repo for agy/claude/cursor (declared or resolved via lanes.json or local-exec.json).
        write_synthetic_repo_policy(self.cfg, REPO_A, entry={"local_only": False, "repo_class": "normal"})

        for agent in ("agy", "claude", "cursor"):
            with self.subTest(declared_agent=agent):
                g, out_d = self._goal(f"ban-{agent}")
                dec = {"placement": "local", "lane_id": f"{agent}-local", "agent": agent, "model": "synth-model", "effort": "high"}
                code, out_s, _ = self._run_split(g, out_d, route_fn=lambda _n, d=dec: dict(d))
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(out_s.splitlines()[-1])["kind"], route.NATIVE_CLOUD_LOCAL_BAN_REASON)
                self.assertEqual((len(self._starts()), self._seats()), (0, {}))

        # Resolved via lanes.json orca_agent="antigravity" on codex-local.
        lanes = _base_lanes()
        for l in lanes["lanes"]:
            if l["id"] == "codex-local":
                l["orca_agent"] = "antigravity"
        (self.cfg / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
        g_l, out_l = self._goal("ban-lane-orca")
        dec_codex = {"placement": "local", "lane_id": "codex-local", "agent": "codex", "model": "gpt-6.2-sol", "effort": "high"}
        code_l, out_ls, _ = self._run_split(g_l, out_l, route_fn=lambda _n: dict(dec_codex))
        self.assertEqual(code_l, 1)
        self.assertEqual(json.loads(out_ls.splitlines()[-1])["kind"], route.NATIVE_CLOUD_LOCAL_BAN_REASON)
        self.assertEqual((len(self._starts()), self._seats()), (0, {}))
        (self.cfg / "lanes.json").unlink()

        # Resolved via local-exec.json agents={"codex": "antigravity"}.
        le_path = self.cfg / "local-exec.json"
        le_orig = json.loads(le_path.read_text(encoding="utf-8"))
        le_alias = copy.deepcopy(le_orig)
        le_alias["agents"]["codex"] = "antigravity"
        le_path.write_text(json.dumps(le_alias), encoding="utf-8")
        g_a, out_a = self._goal("ban-exec-agents")
        code_a, out_as, _ = self._run_split(g_a, out_a, route_fn=lambda _n: dict(dec_codex))
        self.assertEqual(code_a, 1)
        self.assertEqual(json.loads(out_as.splitlines()[-1])["kind"], route.NATIVE_CLOUD_LOCAL_BAN_REASON)
        self.assertEqual((len(self._starts()), self._seats()), (0, {}))
        le_path.write_text(json.dumps(le_orig), encoding="utf-8")

        for tag, entry, legacy in (
            ("missing", {"local_only": False}, {}),
            ("invalid", {"local_only": False, "denied_placements": []}, {REPO_A: {"local_only": False}}),
        ):
            with self.subTest(defensive=tag):
                _write_dual_policy(self.cfg, {REPO_A: entry}, {"repos": legacy})
                g, out_d = self._goal(f"defensive-{tag}")
                code, output, _ = self._run_split(g, out_d, route_fn=lambda _n: {
                    "placement": "local", "lane_id": "agy-local", "agent": "agy",
                    "model": "synth-model", "effort": "high",
                })
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(output.splitlines()[-1])["kind"], "native_cloud_local_ban")
                self.assertEqual((len(self._starts()), self._seats()), (0, {}))

        # Explicitly authorized local_only=True repo succeeds even with missing routing.json.
        write_synthetic_repo_policy(self.cfg, REPO_A, entry={"local_only": True, "repo_class": "local_only"})
        g_ok, out_ok = self._goal("lo-ok")
        dec_agy = {"placement": "local", "lane_id": "agy-local", "agent": "agy", "model": "synth-model", "effort": "high"}
        code_ok, _, err_ok = self._run_split(g_ok, out_ok, route_fn=lambda _n: dict(dec_agy))
        self.assertEqual((code_ok, len(self._starts()), self._seats()), (0, 1, {}), err_ok)

    def test_split_mid_seat_wait_launch_identity_drift_refuses_and_releases_seat(self) -> None:
        write_synthetic_repo_policy(self.cfg, REPO_A, entry={"local_only": False, "repo_class": "normal"})
        dec_codex = {"placement": "local", "lane_id": "codex-local", "agent": "codex", "model": "gpt-6.2-sol", "effort": "high"}

        for tag, mutate_kind, expected_kind in (
            ("drift-selector", "selector", "split_policy_changed"),
            ("drift-ban-agent", "ban_agent", route.NATIVE_CLOUD_LOCAL_BAN_REASON),
        ):
            with self.subTest(case=tag):
                le_path = self.cfg / "local-exec.json"
                le_backup = le_path.read_text(encoding="utf-8")

                def on_intent(stage, _wdir, kind=mutate_kind):
                    if stage == "intent":
                        doc = json.loads(le_path.read_text(encoding="utf-8"))
                        if kind == "selector":
                            doc["repo_selectors"][REPO_A] = "id:proj_synth_2"
                        else:
                            doc["agents"]["codex"] = "antigravity"
                        le_path.write_text(json.dumps(doc), encoding="utf-8")

                src = split_worker.worker_reply_source(self.state, on_stage=on_intent)
                g, out_d = self._goal(tag)
                code, out_s, _ = self._run_split(g, out_d, route_fn=lambda _n: dict(dec_codex), reply_source=src)
                le_path.write_text(le_backup, encoding="utf-8")
                self.assertEqual(code, 1, out_s)
                self.assertEqual(json.loads(out_s.splitlines()[-1])["kind"], expected_kind, out_s)
                self.assertEqual((len(self._starts()), self._seats()), (0, {}))

    def test_recovery_before_reroute_for_split_and_go_including_old_cache_key_and_manifest(self) -> None:
        # Seed a finished worker under the OLD pre-estimate cache key on a normal repo where route_fn would fail!
        write_synthetic_repo_policy(self.cfg, REPO_A, entry={"local_only": False, "repo_class": "normal"})
        g, out_split = self._goal("recover-old-key")
        goal_text = g.read_text(encoding="utf-8")
        full_brief = intake_split.build_brief(intake_split.load_skill_text(), goal_text, repo=REPO_A, base_sha=self.base)
        old_brief = full_brief.replace(intake_split._ESTIMATE_REQUIREMENT, "", 1)
        self.assertNotEqual(old_brief, full_brief)

        def seed_finished(root_dir: Path, brief_text: str) -> None:
            digest = hashlib.sha256(
                json.dumps([REPO_A, self.base, brief_text], ensure_ascii=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            wdir = Path(os.path.realpath(root_dir)) / "split-workers" / digest
            wdir.mkdir(parents=True, exist_ok=True)
            reply_file = wdir / "attempt-1.reply.json"
            reply_file.write_text(json.dumps(self.plan), encoding="utf-8")
            split_worker._save_state(wdir, {
                "attempt": 1, "status": "finished", "attempt_token": "split:old:1",
                "fence": 1, "launch_id": "launch-old", "reply_path": str(reply_file),
                "spec_path": str(wdir / "attempt-1.spec.md"), "dispatch_id": "ctx_split_old",
            })

        # 1. CLI split recovers finished old-cache-key worker WITHOUT calling route_fn!
        seed_finished(self.state, old_brief)
        route_calls = [0]

        def failing_route(_node):
            route_calls[0] += 1
            return {"reason": "no_legal_candidate"}

        code, _, err = self._run_split(g, out_split, route_fn=failing_route)
        self.assertEqual((code, route_calls[0]), (0, 0), err)
        self.assertEqual(sorted(p.name for p in out_split.iterdir()), ["alpha.json", "alpha.md", "beta.json", "beta.md"])

        # 2. A genuinely new uncached goal still calls route_fn and refuses when route_fn fails.
        g_new, out_new = self._goal("uncached-new")
        code_new, out_new_s, _ = self._run_split(g_new, out_new, route_fn=failing_route)
        self.assertEqual((code_new, route_calls[0]), (1, 1))
        self.assertEqual(json.loads(out_new_s.splitlines()[-1])["kind"], "no_decompose_route")

        # 3. workro go _GoDeps.split recovers finished old-cache-key worker WITHOUT calling route_fn AND writes entry-plan.json!
        go_run_dir = self.root / "go-run"
        go_plan_dir = go_run_dir / "plan"
        go_run_dir.mkdir()
        go_plan_dir.mkdir()
        go_goal = go_run_dir / "goal.md"
        go_goal.write_text(goal_text, encoding="utf-8")
        seed_finished(go_run_dir, old_brief)
        go_route_calls = [0]

        def go_failing_route(_node):
            go_route_calls[0] += 1
            return {"reason": "no_legal_candidate"}

        fake_args = mock.Mock(resume=None, repo=REPO_A, auto_resume=None)
        deps = cli._GoDeps(fake_args, str(self.state), None, go_failing_route, None, None)
        with mock.patch.object(deps, "_prepare_launch", return_value=(None, {})):
            specs = deps.split(str(go_goal), REPO_A, str(self.repo), self.base, str(go_plan_dir), "normal")
        self.assertEqual(go_route_calls[0], 0)
        self.assertEqual(sorted(s["id"] for s in specs), ["alpha", "beta"])
        manifest = json.loads((go_run_dir / "entry-plan.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest, {"tasks": ["alpha", "beta"]})

        # 4. In-flight running worker recovers and settles through CLI split WITHOUT calling route_fn!
        g_run, out_run = self._goal("recover-running")
        run_brief = intake_split.build_brief(
            intake_split.load_skill_text(), g_run.read_text(encoding="utf-8"), repo=REPO_A, base_sha=self.base,
        )
        run_digest = hashlib.sha256(
            json.dumps([REPO_A, self.base, run_brief], ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        run_wdir = Path(os.path.realpath(self.state)) / "split-workers" / run_digest
        run_wdir.mkdir(parents=True, exist_ok=True)
        run_reply = run_wdir / "attempt-1.reply.json"
        run_reply.write_text(json.dumps(self.plan), encoding="utf-8")
        (self.root / "orca-state.json").write_text(json.dumps({
            "n": 1,
            "d": {"ctx_split_inflight": {"state": "succeeded", "liveness": "exited", "outcome": "succeeded", "term": "term_inflight"}},
            "terms": {"term_inflight": "ctx_split_inflight"},
        }), encoding="utf-8")
        split_worker._save_state(run_wdir, {
            "attempt": 1, "status": "running", "attempt_token": "split:inflight:1",
            "fence": 1, "launch_id": "launch-inflight", "reply_path": str(run_reply),
            "spec_path": str(run_wdir / "attempt-1.spec.md"), "dispatch_id": "ctx_split_inflight",
            "terminal": "term_inflight",
        })
        run_route_calls = [0]

        def run_failing_route(_node):
            run_route_calls[0] += 1
            return {"reason": "no_legal_candidate"}

        before_starts = len(self._starts())
        code_r, _, err_r = self._run_split(g_run, out_run, route_fn=run_failing_route)
        self.assertEqual((code_r, run_route_calls[0], len(self._starts())), (0, 0, before_starts), err_r)
        self.assertEqual(sorted(p.name for p in out_run.iterdir()), ["alpha.json", "alpha.md", "beta.json", "beta.md"])


class TestRevertMustFail(unittest.TestCase):
    def test_committed_routing_bans_normal_local_native_cloud_while_relaxed_ban_allows_agy_local(self) -> None:
        committed_routing = json.loads((REPO_ROOT / "config" / "routing.json").read_text(encoding="utf-8"))
        committed_lanes = json.loads((REPO_ROOT / "config" / "lanes.json").read_text(encoding="utf-8"))
        committed_limits = json.loads((REPO_ROOT / "config" / "limits.json").read_text(encoding="utf-8"))
        self.assertEqual(committed_routing["native_cloud_local_ban"], {
            agent: ["implement", "review", "diagnose"] for agent in ("agy", "claude", "cursor")
        })
        # The template has a Claude review rating but no local Claude lane.
        committed_lanes["lanes"].append(next(l for l in _base_lanes()["lanes"] if l["id"] == "claude-local"))
        for lane in committed_lanes["lanes"]:
            if lane["id"] in ("agy-local", "cursor-local"):
                lane["status"] = "live"
                lane["key"] = "direct"

        cfg = {
            "routing": committed_routing,
            "lanes": committed_lanes,
            "limits": committed_limits,
            "repo_policy": _merged_policy({REPO_A: {"local_only": False, "repo_class": "normal"}}),
            "readings_map": copy.deepcopy(REPLAY_READINGS_MAP),
        }
        node = _make_node("implement")
        snap = _base_snapshot()

        # With committed config/routing.json: normal-egress agy-local MUST be excluded with native_cloud_local_ban.
        banned_res = route.route(node, cfg, snap, NOW_ISO, placement_constraint="agy-local")
        self.assertIsNone(banned_res.get("placement"), banned_res)
        self.assertIn(route.NATIVE_CLOUD_LOCAL_BAN_REASON, _excluded_reasons(banned_res, "agy-local/"), banned_res)

        for lane, role in (("cursor-local", "implement"), ("claude-local", "review")):
            with self.subTest(lane=lane):
                result = route.route(_make_node(role), cfg, snap, NOW_ISO, placement_constraint=lane)
                self.assertIsNone(result.get("placement"), result)
                self.assertIn("native_cloud_local_ban", _excluded_reasons(result, lane + "/"), result)

        # Negative control: with an explicit ban excluding agy, the exact same agy-local candidate is selected.
        relaxed_routing = {
            **committed_routing,
            "native_cloud_local_ban": {
                "claude": ["implement", "review", "diagnose"],
                "cursor": ["implement", "review", "diagnose"],
            },
        }
        allowed_res = route.route(node, {**cfg, "routing": relaxed_routing}, snap, NOW_ISO, placement_constraint="agy-local")
        self.assertEqual(allowed_res.get("lane_id"), "agy-local", allowed_res)
        self.assertEqual(allowed_res.get("placement"), "local", allowed_res)


if __name__ == "__main__":
    unittest.main()
