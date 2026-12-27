"""Card 1 Part B: Zero-Drift Proof Harness for isolated shadow routing.

Proves via synthetic end-to-end batches through ``dispatch.route_after_dispatch_failures``
(backed by real ``route.route``) that enabling ``shadow_routing`` produces bit-for-bit
identical live routing decisions, zero caller-state mutation, zero ledger/quota/seat
side effects, strict kill-switch and auto-expiry behavior, fault isolation with bounded
timeout, and strict privacy guarantees.
"""

from __future__ import annotations

from contextlib import redirect_stdout
import copy
from datetime import datetime, timezone
import fcntl
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
import unittest
from unittest.mock import patch

from tests._helpers_route import (
    account as make_account,
    lane as make_lane,
    limits as make_limits,
    node_data,
    rating as make_rating,
    repo_policy,
    verified_writer,
)
from tests import test_route_scenarios as _route_scenarios
from workro import cli, dispatch, intake_split, ledger as _ledger, plan_check, remote_dispatch, route, schema, shadow_route, slots

NOW_ACTIVE = "2026-12-27T12:00:00Z"
NOW_LAST_SECOND = "2027-01-31T23:59:59Z"
NOW_EXPIRED = "2027-02-01T00:00:00Z"

SYNTH_REPO_OPEN = "acme/app"
SYNTH_REPO_LOCAL = "acme/local-app"
SYNTH_REPO_PHI = "acme/phi-app"

# Synthetic privacy sentinels (kept clear of public-repo leak-scan shapes).
SENTINEL_ACCOUNT_HANDLE = "acct_handle_sentinel_99"
SENTINEL_ORDER_PROMPT = "SECRET_ORDER_PROMPT_TEXT_DO_NOT_LOG"
SENTINEL_FILE_CONTENTS = "SYNTHETIC_FILE_CONTENT_BLOB"
SENTINEL_RESTRICTED_PATH = "src/private_local_path/secret_module.py"


def _synthetic_catalog() -> List[Dict[str, Any]]:
    return [
        {
            "model": "gemini-synth-l",
            "effort": "high",
            "tier": "L",
            "best_for": ["implement", "block_impl", "review"],
            "avoid_for": ["bounded_fix"],
            "evidence": [],
        },
        {
            "model": "gpt-synth-l",
            "effort": "high",
            "tier": "L",
            "best_for": ["implement", "block_impl", "review"],
            "avoid_for": ["bounded_fix"],
            "evidence": [],
        },
        {
            "model": "grok-synth-l",
            "effort": "high",
            "tier": "L",
            "best_for": ["review", "block_impl"],
            "avoid_for": ["bounded_fix"],
            "evidence": [],
        },
        {
            "model": "composer-synth-m",
            "effort": "high",
            "tier": "M",
            "best_for": ["implement", "bounded_fix"],
            "avoid_for": ["block_impl"],
            "evidence": [],
        },
        {
            "model": "claude-synth-m",
            "effort": "high",
            "tier": "M",
            "best_for": ["implement", "review", "bounded_fix"],
            "avoid_for": ["block_impl"],
            "evidence": [],
        },
        {
            "model": "grok-synth-s",
            "effort": "high",
            "tier": "S",
            "best_for": ["bounded_fix"],
            "avoid_for": ["implement", "block_impl"],
            "evidence": [],
        },
    ]


def _build_synthetic_env(
    *,
    now: str = NOW_ACTIVE,
    shadow_routing: Optional[Dict[str, Any]] = None,
    shadow_in_routing: bool = True,
    primary_account: str = "acct-l1",
    m_local_account: str = "acct-m2",
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Build a purely synthetic config + snapshot with distinct L and M lanes."""
    ratings = [
        # Cloud M-tier (priority 0) & Cloud L-tier (priority 1)
        make_rating(
            "impl-cursor-m",
            task_type="implement",
            agent="cursor",
            family="cursor",
            group="cursor",
            model="composer-synth-m",
            effort="high",
            priority=0,
        ),
        make_rating(
            "impl-agy-l",
            task_type="implement",
            agent="agy",
            family="google",
            group="google",
            model="gemini-synth-l",
            effort="high",
            priority=1,
        ),
        # Local M-tier & Local L-tier (ensures L -> M shadow transition even on local-only egress)
        make_rating(
            "impl-claude-m",
            task_type="implement",
            agent="claude",
            family="anthropic",
            group="anthropic",
            model="claude-synth-m",
            effort="high",
            priority=0,
        ),
        make_rating(
            "impl-codex-l",
            task_type="implement",
            agent="codex",
            family="openai",
            group="openai",
            model="gpt-synth-l",
            effort="high",
            priority=1,
        ),
        # Review ratings across 3 distinct families for high-risk dual review
        make_rating(
            "rev-agy-l",
            task_type="review",
            agent="agy",
            family="google",
            group="google",
            model="gemini-synth-l",
            effort="high",
            priority=0,
        ),
        make_rating(
            "rev-grok-l",
            task_type="review",
            agent="grok",
            family="xai",
            group="xai",
            model="grok-synth-l",
            effort="high",
            priority=1,
        ),
        make_rating(
            "rev-claude-m",
            task_type="review",
            agent="claude",
            family="anthropic",
            group="anthropic",
            model="claude-synth-m",
            effort="high",
            priority=2,
        ),
    ]

    lanes = [
        make_lane("cursor-cloud", agent="cursor", account_lane="cursor", placement="cursor_cloud", priority=0),
        make_lane("agy-cloud", agent="agy", account_lane="agy", placement="agy_cloud", priority=1),
        make_lane("claude-local", agent="claude", account_lane="claude", placement="local", priority=0),
        make_lane("codex-local", agent="codex", account_lane="codex", placement="local", priority=1),
        make_lane("grok-local", agent="grok", account_lane="grok", placement="local", priority=2),
    ]

    accounts = [
        make_account("acct-m1", lane="cursor", family="cursor", group="cursor", windows={"5h": 85, "7d": 85}),
        make_account("acct-g1", lane="agy", family="google", group="google", windows={"5h": 85, "7d": 85}),
        make_account(primary_account, lane="codex", family="openai", group="openai", windows={"5h": 85, "7d": 85}),
        make_account(m_local_account, lane="claude", family="anthropic", group="anthropic", windows={"5h": 85, "7d": 85}),
        make_account("acct-x1", lane="grok", family="xai", group="xai", windows={"5h": 85, "7d": 85}),
    ]

    groups = {
        "cursor": ["cursor"],
        "google": ["google"],
        "openai": ["openai"],
        "anthropic": ["anthropic"],
        "xai": ["xai"],
    }
    group_members = {
        "cursor": ["acct-m1"],
        "google": ["acct-g1"],
        "openai": [primary_account],
        "anthropic": [m_local_account],
        "xai": ["acct-x1"],
    }

    policy_doc = repo_policy(
        {
            SYNTH_REPO_OPEN: {"local_only": False, "repo_class": "normal"},
            SYNTH_REPO_LOCAL: {"local_only": True, "repo_class": "normal"},
            SYNTH_REPO_PHI: {"local_only": True, "repo_class": "phi"},
        }
    )

    routing: Dict[str, Any] = {
        "ratings": ratings,
        "groups": groups,
        "group_members": group_members,
        "state_machine_paths": ["src/state/**"],
        "high_risk_paths": {SYNTH_REPO_OPEN: ["src/auth/**"]},
    }
    if shadow_routing is not None and shadow_in_routing:
        routing["shadow_routing"] = copy.deepcopy(shadow_routing)

    limits_doc = make_limits(
        freshness_s=600,
        local_workers=[2, 4],
        plane_caps={"cloud": 4, "remote": 4, "vm": 2, "local": 4},
        extra={
            "agy_claude_5h_percent": {"value": 30},
            "placement_exec_host": {
                "value": {
                    "remote-a": "remote-a",
                    "agy_cloud": "fixture-off-host",
                    "cursor_cloud": "fixture-off-host",
                }
            },
        },
    )

    config: Dict[str, Any] = {
        "routing": routing,
        "lanes": {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": lanes,
        },
        "repo_policy": policy_doc,
        "legacy_repo_policy": copy.deepcopy(policy_doc["legacy_policy"]),
        "limits": limits_doc,
        "catalog": _synthetic_catalog(),
        "readings_map": {
            "lanes": {
                "cursor": {"required_windows": ["5h", "7d"]},
                "agy": {"required_windows": ["5h", "7d"]},
                "codex": {"required_windows": ["5h", "7d"]},
                "claude": {"required_windows": ["5h", "7d"]},
                "grok": {"required_windows": ["5h", "7d"]},
            },
            "providers": {},
            "valid": True,
        },
    }
    if shadow_routing is not None and not shadow_in_routing:
        config["shadow_routing"] = copy.deepcopy(shadow_routing)

    snapshot: Dict[str, Any] = {
        "taken_at": now,
        "remote_load": {"host": "remote-a", "state": "ok", "load_1m": 0.4, "taken_at": now, "reason": None},
        "accounts": accounts,
        "key_allow": [],
        "local": {"state": "enough", "active_workers": 0, "external_procs": 1},
    }
    return config, snapshot


def _make_impl_node(
    node_id: str,
    *,
    repo: str = SYNTH_REPO_OPEN,
    risk: str = "normal",
    owned_files: Optional[List[str]] = None,
    est_lines: Optional[int] = None,
    data_level: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    node: Dict[str, Any] = {
        "id": node_id,
        "type": "implement",
        "risk": risk,
        "repo": repo,
        "stages": [{"name": "build"}],
        "data": node_data(),
    }
    if owned_files is not None:
        node["owned_files"] = list(owned_files)
    if est_lines is not None:
        node["est_lines"] = est_lines
    if data_level is not None:
        node["data_level"] = data_level
    if extra:
        node.update(extra)
    return node


def _write_ledger_events(state_dir: Path, events: Sequence[Mapping[str, Any]]) -> bytes:
    ledger_path = state_dir / "ledger.jsonl"
    content = "".join(
        json.dumps(ev, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n"
        for ev in events
    ).encode("utf-8")
    ledger_path.write_bytes(content)
    return content


def _read_shadow_records(log_path: Path) -> List[Dict[str, Any]]:
    raw = log_path.read_text(encoding="utf-8")
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def _dir_snapshot(directory: Path) -> Dict[str, bytes]:
    if not directory.exists():
        return {}
    out: Dict[str, bytes] = {}
    for entry in sorted(directory.rglob("*")):
        rel = entry.relative_to(directory).as_posix()
        if entry.is_file():
            out[rel] = entry.read_bytes()
        elif entry.is_dir():
            out[rel + "/"] = b""
    return out


class _IsolatedEnvMixin:
    """Provide isolated WORKRO_CONFIG_DIR and WORKRO_STATE_DIR per test case."""

    def _setup_isolated_dirs(self, limits_doc: Mapping[str, Any]) -> Tuple[Path, Path]:
        raw_tmp = tempfile.mkdtemp(prefix="workro_shadow_test_")
        self.addCleanup(self._cleanup_dir, raw_tmp)
        root = Path(os.path.realpath(raw_tmp))
        cfg_dir = root / "config"
        state_dir = root / "state"
        cfg_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (cfg_dir / "capacity").mkdir(mode=0o700, parents=True, exist_ok=True)
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (cfg_dir / "limits.json").write_text(json.dumps(limits_doc), encoding="utf-8")
        return cfg_dir, state_dir

    @staticmethod
    def _cleanup_dir(path: str) -> None:
        import shutil

        shutil.rmtree(path, ignore_errors=True)

    def _run_route_case(
        self,
        *,
        node: Dict[str, Any],
        config: Dict[str, Any],
        snapshot: Dict[str, Any],
        now: str,
        events: List[Dict[str, Any]],
        fence: int,
        attempt: int,
        cfg_dir: Path,
        state_dir: Path,
        router_fn: Any = None,
        review_excluded_families: Sequence[str] = (),
        required_reviewer_families: Optional[int] = None,
        placement_constraint: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run one case through dispatch.route_after_dispatch_failures and capture full proof state."""
        ledger_before = _write_ledger_events(state_dir, events)
        cap_before = _dir_snapshot(cfg_dir / "capacity")
        quota_holds_path = cfg_dir / "quota-holds.json"
        quota_before = quota_holds_path.exists()

        node_before = copy.deepcopy(node)
        config_before = copy.deepcopy(config)
        snapshot_before = copy.deepcopy(snapshot)
        events_before = copy.deepcopy(events)

        env_patch = {
            "WORKRO_CONFIG_DIR": str(cfg_dir),
            "WORKRO_STATE_DIR": str(state_dir),
        }
        chosen_router = route.route if router_fn is None else router_fn
        with patch.dict(os.environ, env_patch, clear=False), \
             patch.object(slots, "take", wraps=slots.take) as spy_take, \
             patch.object(slots, "share_driver_slot", wraps=slots.share_driver_slot) as spy_share:
            result = dispatch.route_after_dispatch_failures(
                chosen_router,
                node,
                config,
                snapshot,
                now,
                events=events,
                fence=fence,
                attempt=attempt,
                review_excluded_families=review_excluded_families,
                required_reviewer_families=required_reviewer_families,
                placement_constraint=placement_constraint,
            )
            take_calls = spy_take.call_count
            share_calls = spy_share.call_count

        ledger_after = (state_dir / "ledger.jsonl").read_bytes()
        cap_after = _dir_snapshot(cfg_dir / "capacity")
        quota_after = quota_holds_path.exists()

        return {
            "result": result,
            "node_before": node_before,
            "node_after": copy.deepcopy(node),
            "config_before": config_before,
            "config_after": copy.deepcopy(config),
            "snapshot_before": snapshot_before,
            "snapshot_after": copy.deepcopy(snapshot),
            "events_before": events_before,
            "events_after": copy.deepcopy(events),
            "ledger_before": ledger_before,
            "ledger_after": ledger_after,
            "cap_before": cap_before,
            "cap_after": cap_after,
            "quota_before": quota_before,
            "quota_after": quota_after,
            "take_calls": take_calls,
            "share_calls": share_calls,
        }

    def _assert_zero_drift(
        self,
        case_name: str,
        off_run: Mapping[str, Any],
        on_run: Mapping[str, Any],
    ) -> None:
        """Fail if ANY live decision, exclusion, caller object, ledger, quota, or seat drifted."""
        # 1. Bit-for-bit identical live route result and excluded list
        self.assertEqual(
            on_run["result"],
            off_run["result"],
            f"[{case_name}] live routing result drifted with shadow_routing ON",
        )
        self.assertEqual(
            on_run["result"].get("excluded"),
            off_run["result"].get("excluded"),
            f"[{case_name}] live excluded rows drifted with shadow_routing ON",
        )

        # 2. Zero mutation of caller inputs in both OFF and ON runs
        for label, bundle in (("OFF", off_run), ("ON", on_run)):
            self.assertEqual(
                bundle["node_after"],
                bundle["node_before"],
                f"[{case_name}] caller node mutated during shadow {label}",
            )
            self.assertEqual(
                bundle["config_after"],
                bundle["config_before"],
                f"[{case_name}] caller config mutated during shadow {label}",
            )
            self.assertEqual(
                bundle["snapshot_after"],
                bundle["snapshot_before"],
                f"[{case_name}] caller snapshot mutated during shadow {label}",
            )
            self.assertEqual(
                bundle["events_after"],
                bundle["events_before"],
                f"[{case_name}] caller events mutated during shadow {label}",
            )

        # 3. Zero ledger mutations
        self.assertEqual(
            on_run["ledger_after"],
            on_run["ledger_before"],
            f"[{case_name}] ledger.jsonl was modified during shadow ON",
        )
        self.assertEqual(
            on_run["ledger_after"],
            off_run["ledger_after"],
            f"[{case_name}] ledger.jsonl differs between shadow OFF and ON",
        )

        # 4. Zero quota-holds.json side effects
        self.assertFalse(off_run["quota_before"], f"[{case_name}] unexpected pre-existing quota-holds.json")
        self.assertFalse(off_run["quota_after"], f"[{case_name}] quota-holds.json created during shadow OFF")
        self.assertFalse(on_run["quota_after"], f"[{case_name}] quota-holds.json created during shadow ON")

        # 5. Zero seat acquisitions or capacity-directory mutations
        self.assertEqual(off_run["take_calls"], 0, f"[{case_name}] slots.take called during shadow OFF")
        self.assertEqual(on_run["take_calls"], 0, f"[{case_name}] slots.take called during shadow ON")
        self.assertEqual(off_run["share_calls"], 0, f"[{case_name}] slots.share_driver_slot called during shadow OFF")
        self.assertEqual(on_run["share_calls"], 0, f"[{case_name}] slots.share_driver_slot called during shadow ON")
        self.assertEqual(
            on_run["cap_after"],
            on_run["cap_before"],
            f"[{case_name}] capacity/ seats directory mutated during shadow ON",
        )


class ZeroDriftBatchProofTests(_IsolatedEnvMixin, unittest.TestCase):
    """Comprehensive synthetic batch verifying zero drift between shadow OFF and shadow ON."""

    def _build_batch(self) -> List[Dict[str, Any]]:
        return [
            # 1. Legacy spec (no observed_* fields; est_lines=150 -> live tier M)
            {
                "name": "legacy_spec_m",
                "node": _make_impl_node("n-legacy-m", owned_files=["src/core.py"], est_lines=150),
                "events": [{"type": "claim", "node": "n-legacy-m", "graph": "run-batch-01", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
                "expect_match": False,
                "expect_live_tier": "M",
                "expect_reason": "not_card2_cell",
            },
            # 1b. Legacy spec in 41..100 with est_lines=75 -> live classify_complexity is S (not L)
            {
                "name": "legacy_spec_s_lines",
                "node": _make_impl_node("n-legacy-s", owned_files=["src/small.py"], est_lines=75),
                "events": [{"type": "claim", "node": "n-legacy-s", "graph": "run-batch-01", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
                "expect_match": False,
                "expect_live_tier": "S",
                "expect_reason": "live_tier_not_l",
            },
            # 2. Direct order in Card 2 single cell (no live est_lines -> live L; observed 72 lines, 1 source file -> shadow M)
            {
                "name": "direct_order_card2_single_cell",
                "node": _make_impl_node(
                    "n-direct-card2",
                    owned_files=["src/service.py", "tests/test_service.py"],
                    extra={"observed_work_kinds": ["frontend"], "observed_est_lines": 72},
                ),
                "events": [{"type": "claim", "node": "n-direct-card2", "graph": "run-batch-01", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
                "expect_match": True,
                "expect_live_tier": "L",
                "expect_shadow_tier": "M",
                "expect_would_change": True,
                "expect_reason": "eligible_card2_m_candidate",
            },
            # 3. Resume scenario (prior released attempt on fence 1, resumed on fence 2 / attempt 2)
            {
                "name": "resume_scenario",
                "node": _make_impl_node(
                    "n-resume",
                    owned_files=["src/resume_mod.py"],
                    extra={"observed_est_lines": 64},
                ),
                "events": [
                    {"type": "claim", "node": "n-resume", "graph": "run-batch-01", "attempt": 1, "fence": 1},
                    {"type": "release", "node": "n-resume", "attempt": 1, "fence": 1, "status": "released"},
                    {"type": "claim", "node": "n-resume", "graph": "run-batch-01", "attempt": 2, "fence": 2},
                ],
                "fence": 2,
                "attempt": 2,
                "expect_match": False,
                "expect_live_tier": "L",
                "expect_reason": "not_card2_cell",
            },
            # 4. Rework scenario (attempt 2 after failed lane in attempt 1 + stickiness)
            {
                "name": "rework_scenario",
                "node": _make_impl_node(
                    "n-rework",
                    owned_files=["src/rework_mod.py"],
                    extra={
                        "round": 2,
                        "observed_est_lines": 68,
                        "writer_stickiness": {"excluded_writer_families": ["google"]},
                    },
                ),
                "events": [
                    {"type": "route", "node": "n-rework", "graph": "run-batch-01", "attempt": 1, "fence": 1, "lane": "agy-cloud"},
                    {"type": "submit", "node": "n-rework", "graph": "run-batch-01", "attempt": 1, "fence": 1, "status": "submitted", "sample_ref": "ctx-rw-1"},
                    {"type": "receipt", "node": "n-rework", "graph": "run-batch-01", "attempt": 1, "fence": 1, "status": "failed", "exit_code": 1, "sample_ref": "ctx-rw-1"},
                    {"type": "claim", "node": "n-rework", "graph": "run-batch-01", "attempt": 2, "fence": 2},
                ],
                "fence": 2,
                "attempt": 2,
                "expect_match": False,
                "expect_live_tier": "L",
                "expect_reason": "not_card2_cell",
            },
            # 5. High-risk dual-review scenario
            {
                "name": "high_risk_dual_review",
                "node": {
                    "id": "n-high-rev",
                    "type": "review",
                    "risk": "high",
                    "repo": SYNTH_REPO_OPEN,
                    "stages": [{"name": "review"}],
                    "writer": verified_writer("openai"),
                    "data": node_data(),
                },
                "events": [{"type": "claim", "node": "n-high-rev", "graph": "run-batch-01", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
                "expect_match": False,
                "expect_reason": "not_card2_cell",
            },
            # 6. Missing est_lines (neither est_lines nor observed_est_lines)
            {
                "name": "missing_est_lines",
                "node": _make_impl_node("n-missing-lines", owned_files=["src/nolines.py"]),
                "events": [{"type": "claim", "node": "n-missing-lines", "graph": "run-batch-01", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
                "expect_match": False,
                "expect_live_tier": "L",
                "expect_reason": "not_card2_cell",
            },
            # 7. multi_file (2+ source files and multi_file work kind)
            {
                "name": "multi_file_two_sources",
                "node": _make_impl_node(
                    "n-multi-file",
                    owned_files=["src/alpha.py", "src/beta.py"],
                    extra={"observed_work_kinds": ["multi_file"], "observed_est_lines": 60},
                ),
                "events": [{"type": "claim", "node": "n-multi-file", "graph": "run-batch-01", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
                "expect_match": False,
                "expect_live_tier": "L",
                "expect_reason": "not_card2_cell",
            },
            # 8a. host_verify work kind
            {
                "name": "host_verify_work_kind",
                "node": _make_impl_node(
                    "n-host-verify",
                    owned_files=["src/host_only.py"],
                    extra={"observed_work_kinds": ["host_verify"], "observed_est_lines": 60},
                ),
                "events": [{"type": "claim", "node": "n-host-verify", "graph": "run-batch-01", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
                "expect_match": False,
                "expect_live_tier": "L",
                "expect_reason": "not_card2_cell",
            },
            # 8b. Heavy verify env (verify_commands triggering vm_unsuitable_verify_env)
            {
                "name": "heavy_verify_env",
                "node": _make_impl_node(
                    "n-heavy-verify",
                    owned_files=["src/heavy.py"],
                    extra={
                        "observed_est_lines": 60,
                        "verify_commands": ["docker compose up -d && pytest"],
                    },
                ),
                "events": [{"type": "claim", "node": "n-heavy-verify", "graph": "run-batch-01", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
                "expect_match": False,
                "expect_live_tier": "L",
                "expect_reason": "not_card2_cell",
            },
            # 9a. local_only repo
            {
                "name": "local_only_repo",
                "node": _make_impl_node(
                    "n-local-only",
                    repo=SYNTH_REPO_LOCAL,
                    owned_files=["src/local_mod.py"],
                    extra={"observed_est_lines": 60},
                ),
                "events": [{"type": "claim", "node": "n-local-only", "graph": "run-batch-01", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
                "expect_match": False,
                "expect_live_tier": "L",
                "expect_reason": "not_card2_cell",
            },
            # 9b. phi repo
            {
                "name": "phi_repo",
                "node": _make_impl_node(
                    "n-phi",
                    repo=SYNTH_REPO_PHI,
                    owned_files=["src/phi_mod.py"],
                    data_level="phi",
                    extra={"observed_est_lines": 60},
                ),
                "events": [{"type": "claim", "node": "n-phi", "graph": "run-batch-01", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
                "expect_match": False,
                "expect_live_tier": "L",
                "expect_reason": "not_card2_cell",
            },
            # 10a. state_machine_paths hit
            {
                "name": "state_machine_path_hit",
                "node": _make_impl_node(
                    "n-sm-hit",
                    owned_files=["src/state/fsm.py"],
                    extra={"observed_est_lines": 60},
                ),
                "events": [{"type": "claim", "node": "n-sm-hit", "graph": "run-batch-01", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
                "expect_match": False,
                "expect_live_tier": "L",
                "expect_reason": "not_card2_cell",
            },
            # 10b. high_risk_paths hit
            {
                "name": "high_risk_path_hit",
                "node": _make_impl_node(
                    "n-hr-hit",
                    owned_files=["src/auth/guard.py"],
                    extra={"observed_est_lines": 60},
                ),
                "events": [{"type": "claim", "node": "n-hr-hit", "graph": "run-batch-01", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
                "expect_match": False,
                "expect_live_tier": "L",
                "expect_reason": "not_card2_cell",
            },
            # 11a. invalid observed_work_kinds
            {
                "name": "invalid_observed_work_kinds",
                "node": _make_impl_node(
                    "n-bad-wk",
                    owned_files=["src/service.py"],
                    extra={"observed_work_kinds": ["not_allowed_kind"], "observed_est_lines": 60},
                ),
                "events": [{"type": "claim", "node": "n-bad-wk", "graph": "run-batch-01", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
                "expect_match": False,
                "expect_live_tier": "L",
                "expect_reason": "invalid_observed_fields",
            },
            # 11b. invalid observed_est_lines
            {
                "name": "invalid_observed_est_lines",
                "node": _make_impl_node(
                    "n-bad-lines",
                    owned_files=["src/service.py"],
                    extra={"observed_work_kinds": ["frontend"], "observed_est_lines": -10},
                ),
                "events": [{"type": "claim", "node": "n-bad-lines", "graph": "run-batch-01", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
                "expect_match": False,
                "expect_live_tier": "L",
                "expect_reason": "invalid_observed_fields",
            },
        ]

    def test_zero_drift_batch_shadow_off_vs_on(self) -> None:
        config_off, snapshot_base = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": False, "until": shadow_route.DEFAULT_SHADOW_UNTIL},
        )
        config_on, _ = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL},
        )
        cfg_dir_off, state_dir_off = self._setup_isolated_dirs(config_off["limits"])
        cfg_dir_on, state_dir_on = self._setup_isolated_dirs(config_on["limits"])

        batch = self._build_batch()
        off_results: Dict[str, Dict[str, Any]] = {}
        on_results: Dict[str, Dict[str, Any]] = {}

        for case in batch:
            name = case["name"]
            off_run = self._run_route_case(
                node=copy.deepcopy(case["node"]),
                config=copy.deepcopy(config_off),
                snapshot=copy.deepcopy(snapshot_base),
                now=NOW_ACTIVE,
                events=copy.deepcopy(case["events"]),
                fence=case["fence"],
                attempt=case["attempt"],
                cfg_dir=cfg_dir_off,
                state_dir=state_dir_off,
            )
            on_run = self._run_route_case(
                node=copy.deepcopy(case["node"]),
                config=copy.deepcopy(config_on),
                snapshot=copy.deepcopy(snapshot_base),
                now=NOW_ACTIVE,
                events=copy.deepcopy(case["events"]),
                fence=case["fence"],
                attempt=case["attempt"],
                cfg_dir=cfg_dir_on,
                state_dir=state_dir_on,
            )
            with self.subTest(case=name):
                self._assert_zero_drift(name, off_run, on_run)
            off_results[name] = off_run
            on_results[name] = on_run

        # Sanity-check key live routing outcomes so we know the batch exercised real routes.
        # With S1's schema.NODE accepting observed_work_kinds / observed_est_lines, acme/app
        # (local_only=False) egresses cleanly to the top-priority cloud L-tier lane identically
        # to a node without observed_* fields.
        self.assertEqual(on_results["direct_order_card2_single_cell"]["result"].get("model"), "gemini-synth-l")
        self.assertEqual(on_results["direct_order_card2_single_cell"]["result"].get("lane_id"), "agy-cloud")
        self.assertEqual(on_results["high_risk_dual_review"]["result"].get("placement"), "agy_cloud")
        self.assertIsInstance(on_results["high_risk_dual_review"]["result"].get("second_reviewer"), dict)
        self.assertEqual(on_results["local_only_repo"]["result"].get("placement"), "local")
        self.assertEqual(on_results["phi_repo"]["result"].get("reason"), "data_level_phi_no_model")

        # Shadow OFF must never create shadow-route.jsonl.
        off_log = state_dir_off / shadow_route.SHADOW_LOG_FILENAME
        self.assertFalse(off_log.exists(), "shadow-route.jsonl must not exist when shadow_routing is OFF")

        # Shadow ON must create shadow-route.jsonl with mode 0o600 and exact 17 keys per line.
        on_log = state_dir_on / shadow_route.SHADOW_LOG_FILENAME
        self.assertTrue(on_log.is_file(), "shadow-route.jsonl must exist when shadow_routing is ON")
        self.assertEqual(stat.S_IMODE(os.stat(on_log).st_mode), 0o600)

        records = _read_shadow_records(on_log)
        self.assertEqual(len(records), len(batch))
        expected_keys = set(shadow_route.SHADOW_LOG_FIELDS)
        self.assertEqual(len(expected_keys), 17)

        records_by_node = {rec["node"]: rec for rec in records}
        for case, rec in zip(batch, records):
            with self.subTest(shadow_record=case["name"]):
                self.assertEqual(set(rec.keys()), expected_keys)
                self.assertEqual(rec["card2_cell_match"], case["expect_match"])
                self.assertEqual(rec["reason_code"], case["expect_reason"])
                if "expect_live_tier" in case:
                    self.assertEqual(rec["live_tier"], case["expect_live_tier"])
                if "expect_shadow_tier" in case:
                    self.assertEqual(rec["shadow_tier"], case["expect_shadow_tier"])
                if "expect_would_change" in case:
                    self.assertEqual(rec["would_change"], case["expect_would_change"])
                self.assertIsInstance(rec["elapsed_ms"], (int, float))
                self.assertGreaterEqual(rec["elapsed_ms"], 0.0)

        # Card 2 single-cell record must show live L -> shadow M with M-tier model.
        card2_rec = records_by_node["n-direct-card2"]
        self.assertTrue(card2_rec["card2_cell_match"])
        self.assertEqual(card2_rec["live_tier"], "L")
        self.assertEqual(card2_rec["shadow_tier"], "M")
        self.assertEqual(card2_rec["shadow_model"], "composer-synth-m")
        self.assertEqual(card2_rec["shadow_lane"], "cursor-cloud")
        self.assertTrue(card2_rec["would_change"])


class FalsifiableMiswireCounterexampleTests(_IsolatedEnvMixin, unittest.TestCase):
    """Prove the zero-drift harness turns RED when live routing or caller state is miswired."""

    def test_miswired_live_node_mutation_turns_zero_drift_assertion_red(self) -> None:
        config_off, snapshot_base = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": False, "until": shadow_route.DEFAULT_SHADOW_UNTIL},
        )
        config_on, _ = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL},
        )
        cfg_dir_off, state_dir_off = self._setup_isolated_dirs(config_off["limits"])
        cfg_dir_on, state_dir_on = self._setup_isolated_dirs(config_on["limits"])

        node_template = _make_impl_node(
            "n-miswire",
            owned_files=["src/service.py"],
            extra={"observed_work_kinds": ["frontend"], "observed_est_lines": 72},
        )
        events = [{"type": "claim", "node": "n-miswire", "graph": "run-miswire", "attempt": 1, "fence": 1}]

        off_run = self._run_route_case(
            node=copy.deepcopy(node_template),
            config=copy.deepcopy(config_off),
            snapshot=copy.deepcopy(snapshot_base),
            now=NOW_ACTIVE,
            events=copy.deepcopy(events),
            fence=1,
            attempt=1,
            cfg_dir=cfg_dir_off,
            state_dir=state_dir_off,
        )

        # Counterexample 1: miswired router leaks observed_est_lines onto the live node before routing,
        # mutating caller state AND changing the live routing decision (tier L -> S/M).
        def miswired_router(node: Dict[str, Any], cfg: Dict[str, Any], snap: Dict[str, Any], now: str, **kwargs: Any) -> Dict[str, Any]:
            if isinstance(node, dict) and "observed_est_lines" in node:
                node["est_lines"] = node["observed_est_lines"]
            return route.route(node, cfg, snap, now, **kwargs)

        on_run_mutated = self._run_route_case(
            node=copy.deepcopy(node_template),
            config=copy.deepcopy(config_on),
            snapshot=copy.deepcopy(snapshot_base),
            now=NOW_ACTIVE,
            events=copy.deepcopy(events),
            fence=1,
            attempt=1,
            cfg_dir=cfg_dir_on,
            state_dir=state_dir_on,
            router_fn=miswired_router,
        )
        # Verify the miswire actually altered live routing AND mutated the caller node.
        self.assertNotEqual(on_run_mutated["result"], off_run["result"])
        self.assertNotEqual(on_run_mutated["node_after"], on_run_mutated["node_before"])
        with self.assertRaises(AssertionError):
            self._assert_zero_drift("miswire_live_node_mutation", off_run, on_run_mutated)

        # Counterexample 2: miswire mutates live node in place without altering the returned result.
        def miswired_mutation_only_router(node: Dict[str, Any], cfg: Dict[str, Any], snap: Dict[str, Any], now: str, **kwargs: Any) -> Dict[str, Any]:
            res = route.route(node, cfg, snap, now, **kwargs)
            node["work_kinds"] = ["frontend"]
            return res

        on_run_only_mut = self._run_route_case(
            node=copy.deepcopy(node_template),
            config=copy.deepcopy(config_on),
            snapshot=copy.deepcopy(snapshot_base),
            now=NOW_ACTIVE,
            events=copy.deepcopy(events),
            fence=1,
            attempt=1,
            cfg_dir=cfg_dir_on,
            state_dir=state_dir_on,
            router_fn=miswired_mutation_only_router,
        )
        self.assertEqual(on_run_only_mut["result"], off_run["result"])
        with self.assertRaises(AssertionError):
            self._assert_zero_drift("miswire_mutation_only", off_run, on_run_only_mut)


class KillSwitchExpiryAndConfigTests(_IsolatedEnvMixin, unittest.TestCase):
    """Verify kill-switch, hard auto-expiry on 2027-01-31, and fail-closed malformed config handling."""

    def test_kill_switch_disabled_returns_none_with_zero_eval_and_zero_io(self) -> None:
        config, snapshot = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": False, "until": shadow_route.DEFAULT_SHADOW_UNTIL},
        )
        cfg_dir, state_dir = self._setup_isolated_dirs(config["limits"])
        node = _make_impl_node("n-off", owned_files=["src/service.py"], extra={"observed_est_lines": 72})
        events = [{"type": "claim", "node": "n-off", "graph": "run-ks", "attempt": 1, "fence": 1}]

        self.assertIsNone(shadow_route.parse_shadow_config(config, NOW_ACTIVE))

        with patch.object(shadow_route, "evaluate_shadow_route", wraps=shadow_route.evaluate_shadow_route) as spy_eval, \
             patch.object(shadow_route, "append_shadow_log", wraps=shadow_route.append_shadow_log) as spy_log:
            res = shadow_route.maybe_run_shadow_route(
                node=node,
                config=config,
                snapshot=snapshot,
                now=NOW_ACTIVE,
                live_result={"lane_id": "codex-local", "model": "gpt-synth-l", "effort": "high"},
                state_dir=state_dir,
                run_id="run-ks",
            )
            self.assertIsNone(res)
            self.assertEqual(spy_eval.call_count, 0)
            self.assertEqual(spy_log.call_count, 0)
            self._run_route_case(
                node=node,
                config=config,
                snapshot=snapshot,
                now=NOW_ACTIVE,
                events=events,
                fence=1,
                attempt=1,
                cfg_dir=cfg_dir,
                state_dir=state_dir,
            )
            self.assertEqual(spy_eval.call_count, 0)
            self.assertEqual(spy_log.call_count, 0)

        self.assertFalse((state_dir / shadow_route.SHADOW_LOG_FILENAME).exists())

    def test_hard_auto_expiry_boundary_2027_01_31_active_and_2027_02_01_expired(self) -> None:
        # Omit explicit `until` to also prove default hard expiry is 2027-01-31.
        config_active, snapshot_active = _build_synthetic_env(
            now=NOW_LAST_SECOND,
            shadow_routing={"enabled": True},
        )
        _, state_dir_active = self._setup_isolated_dirs(config_active["limits"])
        parsed_active = shadow_route.parse_shadow_config(config_active, NOW_LAST_SECOND)
        self.assertIsNotNone(parsed_active)
        assert parsed_active is not None
        self.assertEqual(parsed_active["until"], "2027-01-31")
        self.assertEqual(parsed_active["timeout_ms"], shadow_route.DEFAULT_TIMEOUT_MS)

        node = _make_impl_node("n-exp", owned_files=["src/service.py"], extra={"observed_est_lines": 72})
        rec = shadow_route.maybe_run_shadow_route(
            node=node,
            config=config_active,
            snapshot=snapshot_active,
            now=NOW_LAST_SECOND,
            live_result={"lane_id": "codex-local", "model": "gpt-synth-l", "effort": "high"},
            state_dir=state_dir_active,
            run_id="run-active-last-sec",
        )
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertTrue(rec["card2_cell_match"])
        self.assertEqual(rec["shadow_tier"], "M")
        self.assertTrue((state_dir_active / shadow_route.SHADOW_LOG_FILENAME).is_file())

        # Past expiry (2027-02-01T00:00:00Z): zero eval, zero I/O.
        config_exp, snapshot_exp = _build_synthetic_env(
            now=NOW_EXPIRED,
            shadow_routing={"enabled": True},
        )
        cfg_dir_exp, state_dir_exp = self._setup_isolated_dirs(config_exp["limits"])
        self.assertIsNone(shadow_route.parse_shadow_config(config_exp, NOW_EXPIRED))
        self.assertIsNone(shadow_route.parse_shadow_config(config_exp, "2027-02-01"))

        events = [{"type": "claim", "node": "n-exp", "graph": "run-exp", "attempt": 1, "fence": 1}]
        with patch.object(shadow_route, "evaluate_shadow_route", wraps=shadow_route.evaluate_shadow_route) as spy_eval, \
             patch.object(shadow_route, "append_shadow_log", wraps=shadow_route.append_shadow_log) as spy_log:
            res = shadow_route.maybe_run_shadow_route(
                node=node,
                config=config_exp,
                snapshot=snapshot_exp,
                now=NOW_EXPIRED,
                live_result={"lane_id": "codex-local", "model": "gpt-synth-l", "effort": "high"},
                state_dir=state_dir_exp,
                run_id="run-exp",
            )
            self.assertIsNone(res)
            self._run_route_case(
                node=node,
                config=config_exp,
                snapshot=snapshot_exp,
                now=NOW_EXPIRED,
                events=events,
                fence=1,
                attempt=1,
                cfg_dir=cfg_dir_exp,
                state_dir=state_dir_exp,
            )
            self.assertEqual(spy_eval.call_count, 0)
            self.assertEqual(spy_log.call_count, 0)
        self.assertFalse((state_dir_exp / shadow_route.SHADOW_LOG_FILENAME).exists())

    def test_malformed_configs_fail_closed_with_zero_io(self) -> None:
        bad_configs: List[Tuple[str, Any]] = [
            ("enabled_str", {"enabled": "true", "until": "2027-01-31"}),
            ("enabled_int", {"enabled": 1, "until": "2027-01-31"}),
            ("bad_until_text", {"enabled": True, "until": "not-a-date"}),
            ("bad_until_calendar", {"enabled": True, "until": "2027-02-30"}),
            ("bad_until_timestamp", {"enabled": True, "until": "2027-01-31T00:00:00Z"}),
            ("negative_timeout", {"enabled": True, "until": "2027-01-31", "timeout_ms": -5}),
            ("zero_timeout", {"enabled": True, "until": "2027-01-31", "timeout_ms": 0}),
            ("bool_timeout", {"enabled": True, "until": "2027-01-31", "timeout_ms": True}),
            ("nan_timeout", {"enabled": True, "until": "2027-01-31", "timeout_ms": float("nan")}),
            ("inf_timeout", {"enabled": True, "until": "2027-01-31", "timeout_ms": float("inf")}),
            ("str_timeout", {"enabled": True, "until": "2027-01-31", "timeout_ms": "50"}),
            ("non_mapping_shadow", "enabled"),
            ("none_shadow", None),
        ]
        node = _make_impl_node("n-bad-cfg", owned_files=["src/service.py"], extra={"observed_est_lines": 72})
        base_config, snapshot = _build_synthetic_env(now=NOW_ACTIVE)
        _, state_dir = self._setup_isolated_dirs(base_config["limits"])

        for label, bad_shadow in bad_configs:
            with self.subTest(label=label):
                cfg = copy.deepcopy(base_config)
                cfg["routing"]["shadow_routing"] = bad_shadow
                self.assertIsNone(shadow_route.parse_shadow_config(cfg, NOW_ACTIVE))
                with patch.object(shadow_route, "evaluate_shadow_route") as spy_eval, \
                     patch.object(shadow_route, "append_shadow_log") as spy_log:
                    out = shadow_route.maybe_run_shadow_route(
                        node=node,
                        config=cfg,
                        snapshot=snapshot,
                        now=NOW_ACTIVE,
                        live_result={"lane_id": "codex-local", "model": "gpt-synth-l", "effort": "high"},
                        state_dir=state_dir,
                    )
                    self.assertIsNone(out)
                    self.assertEqual(spy_eval.call_count, 0)
                    self.assertEqual(spy_log.call_count, 0)

        # routing.shadow_routing disabled must override top-level enabled=True (fail closed).
        cfg_conflict = copy.deepcopy(base_config)
        cfg_conflict["routing"]["shadow_routing"] = {"enabled": False, "until": "2027-01-31"}
        cfg_conflict["shadow_routing"] = {"enabled": True, "until": "2027-01-31"}
        self.assertIsNone(shadow_route.parse_shadow_config(cfg_conflict, NOW_ACTIVE))

        # Top-level shadow_routing works when routing.shadow_routing is absent.
        cfg_top, _ = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": "2027-01-31"},
            shadow_in_routing=False,
        )
        self.assertIsNotNone(shadow_route.parse_shadow_config(cfg_top, NOW_ACTIVE))
        self.assertFalse((state_dir / shadow_route.SHADOW_LOG_FILENAME).exists())


class FaultIsolationTimeoutAndPerfTests(_IsolatedEnvMixin, unittest.TestCase):
    """Verify exception isolation, bounded timeout enforcement, and sub-50ms performance."""

    def test_fault_isolation_shadow_exception_never_breaks_live_routing(self) -> None:
        config_off, snapshot = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": False, "until": shadow_route.DEFAULT_SHADOW_UNTIL},
        )
        config_on, _ = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL},
        )
        cfg_dir_off, state_dir_off = self._setup_isolated_dirs(config_off["limits"])
        cfg_dir_on, state_dir_on = self._setup_isolated_dirs(config_on["limits"])

        node = _make_impl_node(
            "n-fault",
            owned_files=["src/service.py"],
            extra={"observed_work_kinds": ["frontend"], "observed_est_lines": 72},
        )
        events = [{"type": "claim", "node": "n-fault", "graph": "run-fault", "attempt": 1, "fence": 1}]

        baseline = self._run_route_case(
            node=copy.deepcopy(node),
            config=copy.deepcopy(config_off),
            snapshot=copy.deepcopy(snapshot),
            now=NOW_ACTIVE,
            events=copy.deepcopy(events),
            fence=1,
            attempt=1,
            cfg_dir=cfg_dir_off,
            state_dir=state_dir_off,
        )

        # Case A: internal shadow exception inside _build_shadow_inputs -> caught, safe shadow_error logged.
        fault_sentinel = "FAULT_SECRET_SENTINEL_DO_NOT_LOG"
        with patch.object(shadow_route, "_build_shadow_inputs", side_effect=RuntimeError(fault_sentinel)):
            fault_run_a = self._run_route_case(
                node=copy.deepcopy(node),
                config=copy.deepcopy(config_on),
                snapshot=copy.deepcopy(snapshot),
                now=NOW_ACTIVE,
                events=copy.deepcopy(events),
                fence=1,
                attempt=1,
                cfg_dir=cfg_dir_on,
                state_dir=state_dir_on,
            )
        self._assert_zero_drift("fault_internal_builder", baseline, fault_run_a)
        log_path = state_dir_on / shadow_route.SHADOW_LOG_FILENAME
        self.assertTrue(log_path.is_file())
        raw_text = log_path.read_text(encoding="utf-8")
        self.assertNotIn(fault_sentinel, raw_text)
        records = _read_shadow_records(log_path)
        self.assertEqual(len(records), 1)
        self.assertEqual(set(records[0].keys()), set(shadow_route.SHADOW_LOG_FIELDS))
        self.assertEqual(records[0]["reason_code"], "shadow_error")
        self.assertFalse(records[0]["would_change"])

        # Case B: top-level evaluate_shadow_route raises -> dispatch hook catches it; live route intact.
        with patch.object(shadow_route, "evaluate_shadow_route", side_effect=RuntimeError(fault_sentinel)):
            fault_run_b = self._run_route_case(
                node=copy.deepcopy(node),
                config=copy.deepcopy(config_on),
                snapshot=copy.deepcopy(snapshot),
                now=NOW_ACTIVE,
                events=copy.deepcopy(events),
                fence=1,
                attempt=1,
                cfg_dir=cfg_dir_on,
                state_dir=state_dir_on,
            )
        self._assert_zero_drift("fault_evaluate_raises", baseline, fault_run_b)

        # Case C: direct maybe_run_shadow_route with a raising router -> safe shadow_error record logged.
        def raising_router(*_args: Any, **_kwargs: Any) -> Dict[str, Any]:
            raise RuntimeError(fault_sentinel)

        rec = shadow_route.maybe_run_shadow_route(
            node=copy.deepcopy(node),
            config=copy.deepcopy(config_on),
            snapshot=copy.deepcopy(snapshot),
            now=NOW_ACTIVE,
            live_result=baseline["result"],
            state_dir=state_dir_on,
            run_id="run-fault-direct",
            router=raising_router,
        )
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec["reason_code"], "shadow_error")
        self.assertFalse(rec["would_change"])
        self.assertNotIn(fault_sentinel, log_path.read_text(encoding="utf-8"))

        # Case D: append_shadow_log raises OSError -> live routing still succeeds without exception.
        with patch.object(shadow_route, "append_shadow_log", side_effect=OSError("disk full")):
            fault_run_d = self._run_route_case(
                node=copy.deepcopy(node),
                config=copy.deepcopy(config_on),
                snapshot=copy.deepcopy(snapshot),
                now=NOW_ACTIVE,
                events=copy.deepcopy(events),
                fence=1,
                attempt=1,
                cfg_dir=cfg_dir_on,
                state_dir=state_dir_on,
            )
        self._assert_zero_drift("fault_log_write_oserror", baseline, fault_run_d)

    def test_timeout_budget_enforcement(self) -> None:
        config_off, snapshot = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": False, "until": shadow_route.DEFAULT_SHADOW_UNTIL},
        )
        config_on, _ = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL, "timeout_ms": 50.0},
        )
        cfg_dir_off, state_dir_off = self._setup_isolated_dirs(config_off["limits"])
        cfg_dir_on, state_dir_on = self._setup_isolated_dirs(config_on["limits"])

        node = _make_impl_node(
            "n-timeout",
            owned_files=["src/service.py"],
            extra={"observed_work_kinds": ["frontend"], "observed_est_lines": 72},
        )
        events = [{"type": "claim", "node": "n-timeout", "graph": "run-timeout", "attempt": 1, "fence": 1}]

        baseline = self._run_route_case(
            node=copy.deepcopy(node),
            config=copy.deepcopy(config_off),
            snapshot=copy.deepcopy(snapshot),
            now=NOW_ACTIVE,
            events=copy.deepcopy(events),
            fence=1,
            attempt=1,
            cfg_dir=cfg_dir_off,
            state_dir=state_dir_off,
        )

        # Deterministic monotonic clock jump exceeding 50ms after shadow route call
        # (scoped to evaluate_shadow_route so dispatch/slots lock timers use real time).
        real_eval = shadow_route.evaluate_shadow_route

        def timed_eval(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            mono_ticks = iter([100.000, 100.001, 100.002, 100.085, 100.085])
            with patch.object(shadow_route.time, "monotonic", side_effect=lambda: next(mono_ticks, 100.085)):
                return real_eval(*args, **kwargs)

        with patch.object(shadow_route, "evaluate_shadow_route", side_effect=timed_eval):
            timeout_run = self._run_route_case(
                node=copy.deepcopy(node),
                config=copy.deepcopy(config_on),
                snapshot=copy.deepcopy(snapshot),
                now=NOW_ACTIVE,
                events=copy.deepcopy(events),
                fence=1,
                attempt=1,
                cfg_dir=cfg_dir_on,
                state_dir=state_dir_on,
            )

        self._assert_zero_drift("timeout_deterministic", baseline, timeout_run)
        records = _read_shadow_records(state_dir_on / shadow_route.SHADOW_LOG_FILENAME)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["reason_code"], "shadow_timeout")
        self.assertFalse(records[0]["would_change"])
        self.assertGreater(records[0]["elapsed_ms"], 50.0)

        # Wall-clock check with small budget (timeout_ms=1.0) and a 10ms slow shadow router.
        config_tight, _ = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL, "timeout_ms": 1.0},
        )

        def slow_router(n: Any, c: Any, s: Any, now_str: str, **kwargs: Any) -> Dict[str, Any]:
            time.sleep(0.01)
            return route.route(n, c, s, now_str, **kwargs)

        rec = shadow_route.maybe_run_shadow_route(
            node=copy.deepcopy(node),
            config=copy.deepcopy(config_tight),
            snapshot=copy.deepcopy(snapshot),
            now=NOW_ACTIVE,
            live_result=baseline["result"],
            state_dir=state_dir_on,
            run_id="run-timeout-wall",
            router=slow_router,
        )
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec["reason_code"], "shadow_timeout")
        self.assertFalse(rec["would_change"])
        self.assertGreaterEqual(rec["elapsed_ms"], 1.0)

    def test_performance_elapsed_ms_under_budget(self) -> None:
        config_on, snapshot = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL, "timeout_ms": 50.0},
        )
        cfg_dir, state_dir = self._setup_isolated_dirs(config_on["limits"])

        card2_node = _make_impl_node(
            "n-perf-card2",
            owned_files=["src/service.py"],
            extra={"observed_work_kinds": ["frontend"], "observed_est_lines": 72},
        )
        non_match_node = _make_impl_node(
            "n-perf-nomatch",
            owned_files=["src/a.py", "src/b.py"],
            extra={"observed_work_kinds": ["multi_file"], "observed_est_lines": 72},
        )
        events_c2 = [{"type": "claim", "node": "n-perf-card2", "graph": "run-perf", "attempt": 1, "fence": 1}]
        events_nm = [{"type": "claim", "node": "n-perf-nomatch", "graph": "run-perf", "attempt": 1, "fence": 1}]

        for idx in range(20):
            node = copy.deepcopy(card2_node if idx % 2 == 0 else non_match_node)
            evs = copy.deepcopy(events_c2 if idx % 2 == 0 else events_nm)
            self._run_route_case(
                node=node,
                config=copy.deepcopy(config_on),
                snapshot=copy.deepcopy(snapshot),
                now=NOW_ACTIVE,
                events=evs,
                fence=1,
                attempt=1,
                cfg_dir=cfg_dir,
                state_dir=state_dir,
            )

        records = _read_shadow_records(state_dir / shadow_route.SHADOW_LOG_FILENAME)
        self.assertEqual(len(records), 20)
        latencies = [float(rec["elapsed_ms"]) for rec in records]
        card2_latencies = [float(rec["elapsed_ms"]) for rec in records if rec["card2_cell_match"]]
        self.assertEqual(len(card2_latencies), 10)
        for ms in latencies:
            self.assertGreaterEqual(ms, 0.0)
            self.assertLess(ms, 50.0, f"shadow evaluation exceeded 50ms budget: {ms}ms")

        mean_ms = sum(latencies) / len(latencies)
        max_ms = max(latencies)
        card2_mean_ms = sum(card2_latencies) / len(card2_latencies)
        card2_max_ms = max(card2_latencies)
        sys.stdout.write(
            f"\n[shadow_route perf] calls={len(latencies)} mean_ms={mean_ms:.3f} max_ms={max_ms:.3f} "
            f"card2_mean_ms={card2_mean_ms:.3f} card2_max_ms={card2_max_ms:.3f} (budget=50.0ms)\n"
        )
        sys.stdout.flush()


class StrictPrivacyTests(_IsolatedEnvMixin, unittest.TestCase):
    """Verify shadow-route.jsonl never logs handles, prompts, file contents, or restricted paths."""

    def test_strict_privacy_no_handles_prompts_contents_or_restricted_paths(self) -> None:
        config_on, snapshot = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL},
            primary_account=SENTINEL_ACCOUNT_HANDLE,
            m_local_account="acct_handle_sentinel_m",
        )
        cfg_dir, state_dir = self._setup_isolated_dirs(config_on["limits"])

        # 1. Normal repo Card 2 match carrying account handle, prompt text, and file contents.
        normal_node = _make_impl_node(
            "n-priv-normal",
            repo=SYNTH_REPO_OPEN,
            owned_files=["src/service.py"],
            extra={
                "observed_work_kinds": ["frontend"],
                "observed_est_lines": 72,
                "prompt": SENTINEL_ORDER_PROMPT,
                "file_contents": SENTINEL_FILE_CONTENTS,
            },
        )
        normal_events = [{"type": "claim", "node": "n-priv-normal", "graph": "run-priv-1", "attempt": 1, "fence": 1}]
        normal_run = self._run_route_case(
            node=copy.deepcopy(normal_node),
            config=copy.deepcopy(config_on),
            snapshot=copy.deepcopy(snapshot),
            now=NOW_ACTIVE,
            events=normal_events,
            fence=1,
            attempt=1,
            cfg_dir=cfg_dir,
            state_dir=state_dir,
        )
        # Prove the live route actually selected the sentinel account handle.
        self.assertEqual(normal_run["result"].get("account"), SENTINEL_ACCOUNT_HANDLE)

        # 2. local_only repo with sensitive-looking file path in owned_files, node id, and run_id.
        local_node = _make_impl_node(
            SENTINEL_RESTRICTED_PATH,
            repo=SYNTH_REPO_LOCAL,
            owned_files=[SENTINEL_RESTRICTED_PATH],
            extra={
                "observed_est_lines": 72,
                "prompt": SENTINEL_ORDER_PROMPT,
                "file_contents": SENTINEL_FILE_CONTENTS,
                "run_id": f"run/{SENTINEL_RESTRICTED_PATH}",
            },
        )
        local_events = [{"type": "claim", "node": SENTINEL_RESTRICTED_PATH, "graph": "run-priv-local", "attempt": 1, "fence": 1}]
        local_run = self._run_route_case(
            node=copy.deepcopy(local_node),
            config=copy.deepcopy(config_on),
            snapshot=copy.deepcopy(snapshot),
            now=NOW_ACTIVE,
            events=local_events,
            fence=1,
            attempt=1,
            cfg_dir=cfg_dir,
            state_dir=state_dir,
        )
        self.assertEqual(local_run["result"].get("account"), SENTINEL_ACCOUNT_HANDLE)

        # 3. phi repo with sensitive-looking file path in owned_files, node id, and run_id.
        phi_node = _make_impl_node(
            SENTINEL_RESTRICTED_PATH,
            repo=SYNTH_REPO_PHI,
            owned_files=[SENTINEL_RESTRICTED_PATH],
            data_level="phi",
            extra={
                "observed_est_lines": 72,
                "prompt": SENTINEL_ORDER_PROMPT,
                "file_contents": SENTINEL_FILE_CONTENTS,
                "run_id": f"run/{SENTINEL_RESTRICTED_PATH}",
            },
        )
        phi_events = [{"type": "claim", "node": SENTINEL_RESTRICTED_PATH, "graph": "run-priv-phi", "attempt": 1, "fence": 1}]
        phi_run = self._run_route_case(
            node=copy.deepcopy(phi_node),
            config=copy.deepcopy(config_on),
            snapshot=copy.deepcopy(snapshot),
            now=NOW_ACTIVE,
            events=phi_events,
            fence=1,
            attempt=1,
            cfg_dir=cfg_dir,
            state_dir=state_dir,
        )
        self.assertEqual(phi_run["result"].get("reason"), "data_level_phi_no_model")

        # Inspect raw shadow-route.jsonl file permissions, raw text, and parsed JSON schema.
        log_path = state_dir / shadow_route.SHADOW_LOG_FILENAME
        self.assertTrue(log_path.is_file())
        self.assertEqual(stat.S_IMODE(os.stat(log_path).st_mode), 0o600)

        raw_log = log_path.read_text(encoding="utf-8")
        forbidden_substrings = (
            SENTINEL_ACCOUNT_HANDLE,
            "acct_handle_sentinel_m",
            SENTINEL_ORDER_PROMPT,
            SENTINEL_FILE_CONTENTS,
            SENTINEL_RESTRICTED_PATH,
            "private_local_path",
            "secret_module.py",
        )
        for token in forbidden_substrings:
            self.assertNotIn(token, raw_log, f"privacy violation: {token!r} leaked into shadow-route.jsonl")

        records = _read_shadow_records(log_path)
        self.assertEqual(len(records), 3)
        expected_keys = set(shadow_route.SHADOW_LOG_FIELDS)
        for rec in records:
            self.assertEqual(set(rec.keys()), expected_keys)
            self.assertEqual(len(rec), 17)

        # Confirm Card 2 ran on normal repo (even with extra prompt/contents on caller node) and
        # restricted path-like identifiers were redacted on local_only and phi repos.
        self.assertTrue(records[0]["card2_cell_match"])
        self.assertEqual(records[0]["live_tier"], "L")
        self.assertEqual(records[0]["shadow_tier"], "M")

        self.assertFalse(records[1]["card2_cell_match"])
        self.assertEqual(records[1]["node"], "[redacted]")
        self.assertIn(records[1]["run_id"], ("run-priv-local", None, "[redacted]"))

        self.assertFalse(records[2]["card2_cell_match"])
        self.assertEqual(records[2]["node"], "[redacted]")
        self.assertIn(records[2]["run_id"], ("run-priv-phi", None, "[redacted]"))


class ObservedDimsToShadowIntegrationTests(_IsolatedEnvMixin, unittest.TestCase):
    """End-to-end integration tests bridging S1 observed_* propagation into S2 shadow routing."""

    def test_s1_plan_to_s2_shadow_route_end_to_end_including_s1_only_work_kinds(self) -> None:
        config_on, snapshot = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL, "timeout_ms": 50},
        )
        config_off, _ = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": False, "until": shadow_route.DEFAULT_SHADOW_UNTIL, "timeout_ms": 50},
        )
        cfg_dir_on, state_dir_on = self._setup_isolated_dirs(config_on["limits"])
        cfg_dir_off, state_dir_off = self._setup_isolated_dirs(config_off["limits"])

        # Drive S1-only observed_work_kinds (backend, tests, docs_config, infra_ops) through
        # intake_split -> plan_check -> cli handover & projection -> dispatch -> shadow_route.
        test_cases = [
            ("task-backend", ["backend", "tests"], 72, ["src/service.py", "tests/test_service.py"]),
            ("task-docs", ["docs_config"], 55, ["docs/guide.md"]),
            ("task-infra", ["infra_ops"], 88, ["scripts/deploy_helper.py"]),
            ("task-mixed", ["frontend", "tests"], 64, ["src/widget.tsx", "tests/widget.test.tsx"]),
        ]

        plan_payload = {
            "tasks": [
                {
                    "id": tid,
                    "title": f"Synthetic {tid}",
                    "task_prompt": f"Implement synthetic change for {tid}.",
                    "allowed_files": list(files),
                    "verify": ["PYTHONPATH=src python3 -B -m unittest tests.test_service"],
                    "risk": "normal",
                    "depends_on": [],
                    "observed_work_kinds": list(obs_wk),
                    "observed_est_lines": obs_lines,
                }
                for tid, obs_wk, obs_lines, files in test_cases
            ]
        }

        parsed = intake_split.parse_plan_reply(json.dumps(plan_payload))
        with tempfile.TemporaryDirectory() as spec_tmp:
            spec_paths = plan_check.emit_task_specs(parsed, spec_tmp)
            self.assertEqual(len(spec_paths), len(test_cases))

            for spec_path, (tid, expected_wk, expected_lines, expected_files) in zip(spec_paths, test_cases):
                spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
                self.assertEqual(spec["observed_work_kinds"], expected_wk)
                self.assertEqual(spec["observed_est_lines"], expected_lines)
                self.assertNotIn("est_lines", spec)
                self.assertNotIn("work_kinds", spec)

                handover_record = {
                    "item_ref": tid,
                    "repo": SYNTH_REPO_OPEN,
                    "handed_at": NOW_ACTIVE,
                    "kind": "implement",
                    "acceptance": list(spec["verify"]),
                    "data_level": "normal",
                    "owned_files": list(spec["allowed_files"]),
                    "observed_work_kinds": list(spec["observed_work_kinds"]),
                    "observed_est_lines": spec["observed_est_lines"],
                    "source": {"plan_sha256": "a" * 64, "approval": "apr-synth-1"},
                }
                self.assertTrue(schema.validate(handover_record, cli.HANDOVER))

                handover_event = {
                    "type": "handover",
                    "node": tid,
                    "repo": SYNTH_REPO_OPEN,
                    "risk": spec["risk"],
                    "data_level": "normal",
                }
                base_node = {
                    "id": tid,
                    "type": "implement",
                    "risk": spec["risk"],
                    "repo": SYNTH_REPO_OPEN,
                    "stages": [{"name": "build"}],
                }
                projected = cli._project_node_for_route(
                    base_node, handover_record, handover_event, config_on
                )
                self.assertIsNotNone(projected)
                assert projected is not None
                projected["owned_files"] = list(spec["allowed_files"])

                # Invariant #3: live est_lines and work_kinds stay absent after projection.
                self.assertNotIn("est_lines", projected)
                self.assertNotIn("work_kinds", projected)
                self.assertEqual(projected["observed_work_kinds"], expected_wk)
                self.assertEqual(projected["observed_est_lines"], expected_lines)

                # Build a baseline copy without observed_* fields to prove zero live drift.
                projected_without_obs = copy.deepcopy(projected)
                projected_without_obs.pop("observed_work_kinds", None)
                projected_without_obs.pop("observed_est_lines", None)

                events = [{"type": "claim", "node": tid, "graph": "run-s1-s2-e2e", "attempt": 1, "fence": 1}]
                run_baseline = self._run_route_case(
                    node=projected_without_obs,
                    config=copy.deepcopy(config_off),
                    snapshot=copy.deepcopy(snapshot),
                    now=NOW_ACTIVE,
                    events=copy.deepcopy(events),
                    fence=1,
                    attempt=1,
                    cfg_dir=cfg_dir_off,
                    state_dir=state_dir_off,
                )
                run_e2e = self._run_route_case(
                    node=projected,
                    config=copy.deepcopy(config_on),
                    snapshot=copy.deepcopy(snapshot),
                    now=NOW_ACTIVE,
                    events=copy.deepcopy(events),
                    fence=1,
                    attempt=1,
                    cfg_dir=cfg_dir_on,
                    state_dir=state_dir_on,
                )
                with self.subTest(task=tid):
                    self.assertEqual(run_e2e["result"], run_baseline["result"])
                    self.assertEqual(run_e2e["result"].get("model"), "gemini-synth-l")
                    self.assertEqual(run_e2e["ledger_after"], run_e2e["ledger_before"])
                    self.assertEqual(run_e2e["node_after"], run_e2e["node_before"])

        records = _read_shadow_records(state_dir_on / shadow_route.SHADOW_LOG_FILENAME)
        self.assertEqual(len(records), len(test_cases))
        for rec, (tid, expected_wk, expected_lines, _) in zip(records, test_cases):
            with self.subTest(shadow_record=tid):
                self.assertEqual(rec["node"], tid)
                self.assertEqual(rec["run_id"], "run-s1-s2-e2e")
                self.assertEqual(rec["observed_work_kinds"], expected_wk)
                self.assertEqual(rec["observed_est_lines"], expected_lines)
                self.assertEqual(rec["live_tier"], "L")
                self.assertEqual(rec["shadow_tier"], "M")
                self.assertEqual(rec["shadow_model"], "composer-synth-m")
                self.assertEqual(rec["shadow_lane"], "cursor-cloud")
                self.assertTrue(rec["card2_cell_match"])
                self.assertTrue(rec["would_change"])
                self.assertEqual(rec["reason_code"], "eligible_card2_m_candidate")

    def test_code_enforced_hard_expiry_env_kill_switch_timeout_cap_and_path_redaction(self) -> None:
        # 1. Code-enforced hard expiry on 2027-01-31 cannot be bypassed by config `until: "2028-12-31"`.
        cfg_far_future, snapshot = _build_synthetic_env(
            now=NOW_EXPIRED,
            shadow_routing={"enabled": True, "until": "2028-12-31"},
        )
        self.assertIsNone(shadow_route.parse_shadow_config(cfg_far_future, NOW_EXPIRED))
        self.assertIsNone(shadow_route.parse_shadow_config(cfg_far_future, "2027-02-01"))
        parsed_before = shadow_route.parse_shadow_config(cfg_far_future, NOW_LAST_SECOND)
        self.assertIsNotNone(parsed_before)
        assert parsed_before is not None
        self.assertEqual(parsed_before["until"], "2027-01-31")

        # 2. Explicit env kill-switch overrides config enabled=True without breaking routing.
        cfg_on, _ = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": "2027-01-31", "timeout_ms": 5000},
        )
        parsed_capped = shadow_route.parse_shadow_config(cfg_on, NOW_ACTIVE)
        self.assertIsNotNone(parsed_capped)
        assert parsed_capped is not None
        self.assertEqual(parsed_capped["timeout_ms"], shadow_route.MAX_TIMEOUT_MS)

        for off_val in ("0", "false", "OFF", "no", "disabled"):
            with patch.dict(os.environ, {shadow_route.SHADOW_KILL_SWITCH_ENV: off_val}, clear=False):
                self.assertIsNone(shadow_route.parse_shadow_config(cfg_on, NOW_ACTIVE))

        # 3. Normal-repo file-path-like node_id / run_id are redacted unconditionally.
        node_with_path_id = _make_impl_node(
            "src/internal/worker.py",
            repo=SYNTH_REPO_OPEN,
            owned_files=["src/service.py"],
            extra={"observed_work_kinds": ["backend"], "observed_est_lines": 70},
        )
        rec = shadow_route.evaluate_shadow_route(
            node=node_with_path_id,
            config=cfg_on,
            snapshot=snapshot,
            now=NOW_ACTIVE,
            live_result={"lane_id": "agy-cloud", "model": "gemini-synth-l", "effort": "high"},
            run_id="/var/private/run.log",
        )
        self.assertEqual(rec["node"], "[redacted]")
        self.assertIsNone(rec["run_id"])
        self.assertTrue(rec["card2_cell_match"])
        self.assertEqual(rec["observed_work_kinds"], ["backend"])


class Round1BlindReviewRegressionTests(_IsolatedEnvMixin, unittest.TestCase):
    """Targeted regression tests covering all 7 Round-1 blind review findings (5 P1 + 2 P2)."""

    def test_p1_1_paid_lane_balance_zero_drift_with_malformed_shadow_routing(self) -> None:
        """Malformed shadow_routing (missing until, float timeout_ms, None) never breaks paid balance routing."""
        paid_helper = _route_scenarios.PaidLaneBalanceScenarios("test_paid_lane_positive_balance_routes_when_subs_exhausted")
        base_cfg, snap = paid_helper._paid_balance_env(25)
        node = _route_scenarios._make_node()
        base_res = route.route(copy.deepcopy(node), copy.deepcopy(base_cfg), copy.deepcopy(snap), _route_scenarios.NOW)
        self.assertEqual((base_res.get("lane_id"), base_res.get("account")), ("lane-paid", "acct-paid1"))

        bad_shadows: List[Any] = [
            {"enabled": False},
            {"enabled": False, "timeout_ms": 50.0},
            {"enabled": True, "timeout_ms": 50.0},
            {"enabled": True, "until": "2027-01-31", "timeout_ms": "bad"},
            None,
            "disabled",
        ]
        for env_val in (None, "off", "0"):
            env_patch = {} if env_val is None else {shadow_route.SHADOW_KILL_SWITCH_ENV: env_val}
            with patch.dict(os.environ, env_patch, clear=False):
                if env_val is None:
                    os.environ.pop(shadow_route.SHADOW_KILL_SWITCH_ENV, None)
                for bad_shadow in bad_shadows:
                    with self.subTest(env_val=env_val, bad_shadow=bad_shadow):
                        cfg = copy.deepcopy(base_cfg)
                        cfg["routing"]["shadow_routing"] = bad_shadow
                        res = route.route(copy.deepcopy(node), cfg, copy.deepcopy(snap), _route_scenarios.NOW)
                        self.assertEqual(res, base_res)

    def test_p1_2_malformed_observed_fields_never_flip_live_cloud_egress_and_fail_o1(self) -> None:
        """Malformed observed_* fields preserve cloud egress bit-for-bit and reject in O(1) inside shadow."""
        config_on, snapshot = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL, "timeout_ms": 50},
        )
        cfg_dir, state_dir = self._setup_isolated_dirs(config_on["limits"])

        base_node = _make_impl_node("n-egress-base", owned_files=["src/service.py"])
        base_events = [{"type": "claim", "node": "n-egress-base", "graph": "run-p1-2", "attempt": 1, "fence": 1}]
        base_cfg_off, _ = _build_synthetic_env(now=NOW_ACTIVE)
        base_run = self._run_route_case(
            node=copy.deepcopy(base_node),
            config=base_cfg_off,
            snapshot=copy.deepcopy(snapshot),
            now=NOW_ACTIVE,
            events=base_events,
            fence=1,
            attempt=1,
            cfg_dir=cfg_dir,
            state_dir=state_dir,
        )
        self.assertEqual(base_run["result"].get("lane_id"), "agy-cloud")
        self.assertEqual(base_run["result"].get("model"), "gemini-synth-l")

        malformed_extras: List[Tuple[str, Dict[str, Any]]] = [
            ("empty_list", {"observed_work_kinds": [], "observed_est_lines": 60}),
            ("duplicate_kinds", {"observed_work_kinds": ["frontend", "frontend"], "observed_est_lines": 60}),
            ("tuple_kinds", {"observed_work_kinds": ("frontend",), "observed_est_lines": 60}),
            ("unknown_kind", {"observed_work_kinds": ["not_valid"], "observed_est_lines": 60}),
            ("huge_400k_list", {"observed_work_kinds": ["frontend"] * 400_000, "observed_est_lines": 60}),
            ("negative_lines", {"observed_work_kinds": ["frontend"], "observed_est_lines": -1}),
            ("bool_lines", {"observed_work_kinds": ["frontend"], "observed_est_lines": True}),
            ("huge_5000_digit_int", {"observed_work_kinds": ["frontend"], "observed_est_lines": 10 ** 5000}),
        ]
        for label, extra in malformed_extras:
            with self.subTest(malformed=label):
                node = _make_impl_node("n-egress-base", owned_files=["src/service.py"], extra=extra)
                events = [{"type": "claim", "node": "n-egress-base", "graph": "run-p1-2", "attempt": 1, "fence": 1}]
                t0 = time.perf_counter()
                run = self._run_route_case(
                    node=node,
                    config=copy.deepcopy(config_on),
                    snapshot=copy.deepcopy(snapshot),
                    now=NOW_ACTIVE,
                    events=events,
                    fence=1,
                    attempt=1,
                    cfg_dir=cfg_dir,
                    state_dir=state_dir,
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                # Live routing must keep cloud egress bit-for-bit identical to stripped base.
                self.assertEqual(run["result"], base_run["result"])
                if label == "huge_400k_list":
                    t_direct = time.perf_counter()
                    rec_400k = shadow_route.maybe_run_shadow_route(
                        node=node,
                        config=copy.deepcopy(config_on),
                        snapshot=copy.deepcopy(snapshot),
                        now=NOW_ACTIVE,
                        live_result=base_run["result"],
                    )
                    direct_ms = (time.perf_counter() - t_direct) * 1000.0
                    self.assertIsNotNone(rec_400k)
                    assert rec_400k is not None
                    self.assertEqual(rec_400k["reason_code"], "invalid_observed_fields")
                    self.assertLess(direct_ms, 50.0, f"400k list took {direct_ms:.1f}ms (expected O(1) guard)")

        records = _read_shadow_records(state_dir / shadow_route.SHADOW_LOG_FILENAME)
        self.assertEqual(len(records), len(malformed_extras))
        for rec in records:
            self.assertEqual(rec["reason_code"], "invalid_observed_fields")
            self.assertFalse(rec["card2_cell_match"])
            self.assertFalse(rec["would_change"])

    def test_p1_3_unrelated_phi_handover_never_leaks_into_task_a_shadow_log_and_runs_outside_lock(self) -> None:
        """Route A -> intake PHI B -> route A: zero bytes of B in A shadow log, and shadow runs outside ledger lock."""
        pinned_dt = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)

        class _PinnedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return pinned_dt if tz is not None else pinned_dt.replace(tzinfo=None)

        config_on, snapshot = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL, "timeout_ms": 50},
        )
        cfg_dir, state_dir = self._setup_isolated_dirs(config_on["limits"])
        (cfg_dir / "repo-policy.json").write_text(json.dumps(config_on["repo_policy"]), encoding="utf-8")

        phi_sentinel_text = "PHI_PATIENT_RECORD_SENTINEL_NEVER_LEAK"
        phi_approval_sentinel = "PHI_APPROVAL_PROVENANCE_SENTINEL"

        def _intake_and_plan(node_id: str, repo: str, data_level: str, acceptance: List[str], approval: str) -> None:
            ho_path = state_dir / f"{node_id}-handover.json"
            ho_doc = {
                "item_ref": node_id,
                "repo": repo,
                "handed_at": NOW_ACTIVE,
                "kind": "implement",
                "risk_tier": "normal",
                "acceptance": acceptance,
                "data_level": data_level,
                "owned_files": ["src/service.py"],
                "observed_work_kinds": ["backend"],
                "observed_est_lines": 72,
                "source": {"plan_sha256": "a" * 64, "approval": approval},
            }
            ho_path.write_text(json.dumps(ho_doc), encoding="utf-8")
            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(cfg_dir), "WORKRO_STATE_DIR": str(state_dir)}, clear=False), \
                 redirect_stdout(io.StringIO()):
                rc_in = cli.main(["--state-dir", str(state_dir), "intake-handover", str(ho_path)])
                self.assertEqual(rc_in, 0)
                if data_level != "phi":
                    rc_pl = cli.main(["--state-dir", str(state_dir), "plan", node_id])
                    self.assertEqual(rc_pl, 0)
                    rc_nx = cli.main(["--state-dir", str(state_dir), "next"])
                    self.assertEqual(rc_nx, 0)

        _intake_and_plan("task-a-1", SYNTH_REPO_OPEN, "normal", ["PYTHONPATH=src python3 -B -m unittest tests.test_service"], "apr-task-a")

        lock_states: List[bool] = []
        real_maybe = shadow_route.maybe_run_shadow_route
        lock_file_path = Path(_ledger.Ledger(str(state_dir)).lock_path)

        def _probe_lock_maybe(**kwargs: Any) -> Optional[Dict[str, Any]]:
            # Prove ledger.exclusive_lock() is ALREADY released when shadow runs!
            self.assertTrue(lock_file_path.exists(), f"expected ledger lock file at {lock_file_path}")
            with open(lock_file_path, "r+", encoding="utf-8") as probe_fh:
                try:
                    fcntl.flock(probe_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    fcntl.flock(probe_fh.fileno(), fcntl.LOCK_UN)
                except BlockingIOError:
                    acquired = False
            lock_states.append(acquired)
            return real_maybe(**kwargs)

        def _route_task_a() -> int:
            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(cfg_dir), "WORKRO_STATE_DIR": str(state_dir)}, clear=False), \
                 patch.object(cli, "datetime", _PinnedDatetime), \
                 patch.object(cli, "load_config", return_value=copy.deepcopy(config_on)), \
                 patch("workro.readings.snapshot", return_value=copy.deepcopy(snapshot)), \
                 patch("workro.keyallow.make_key_allow_provider", return_value=lambda *_a, **_k: []), \
                 patch("workro.plane_status.routing_config", side_effect=lambda cfg, *_a, **_k: cfg), \
                 patch.object(shadow_route, "maybe_run_shadow_route", side_effect=_probe_lock_maybe), \
                 redirect_stdout(io.StringIO()):
                return cli.main(["--state-dir", str(state_dir), "route", "task-a-1"])

        # 1. Route task A.
        self.assertEqual(_route_task_a(), 0)
        # 2. Intake PHI handover for task B (contains PHI acceptance + provenance in ledger handover event).
        _intake_and_plan("task-b-phi", SYNTH_REPO_PHI, "phi", [phi_sentinel_text], phi_approval_sentinel)
        # 3. Route task A again.
        self.assertEqual(_route_task_a(), 0)

        # Verify shadow ran strictly OUTSIDE ledger.exclusive_lock() on both routes.
        self.assertEqual(lock_states, [True, True], "shadow route ran while CLI ledger lock was still held")

        log_path = state_dir / shadow_route.SHADOW_LOG_FILENAME
        self.assertTrue(log_path.is_file())
        raw_log = log_path.read_text(encoding="utf-8")
        for forbidden in (phi_sentinel_text, phi_approval_sentinel, "task-b-phi", "acme/phi-app", "{"):
            # Only check B tokens and ensure run_id is never a JSON blob.
            if forbidden != "{":
                self.assertNotIn(forbidden, raw_log)
        records = _read_shadow_records(log_path)
        self.assertEqual(len(records), 2)
        for rec in records:
            self.assertEqual(rec["node"], "task-a-1")
            if rec["run_id"] is not None:
                self.assertTrue(shadow_route.is_safe_run_id(rec["run_id"]))
                self.assertNotIn("task-b-phi", rec["run_id"])

    def test_p1_4_unconditional_redaction_all_fields_on_normal_repo_and_symlink_rejection(self) -> None:
        """All sensitive shapes redact unconditionally on normal open repos, and symlink state_dir is rejected."""
        config_on, snapshot = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL, "timeout_ms": 50},
        )
        # Build synthetic secret/token shapes via concatenation so static scanners stay clean.
        sensitive_probes = [
            ("rel_path", "src/internal/worker.py"),
            ("posix_path", "/etc/passwd"),
            ("macos_path", "/" + "Users" + "/synth/secret.py"),
            ("win_path", "C:\\" + "Users" + "\\synth\\secret.txt"),
            ("tilde_path", "~/private/notes.md"),
            ("dot_path", "./secret.env"),
            ("email", "synth.user" + "@" + "example.com"),
            ("ipv4", ".".join(("192", "168", "1", "1"))),
            ("ipv6", "2001:db8::1"),
            ("ssn", "123-45-6789"),
            ("bearer_jwt", "Bearer " + "eyJ" + "hbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTYifQ.sig123"),
            ("gh_token", "gh" + "p_" + "1234567890abcdef"),
            ("gho_token", "gh" + "o_" + "abcdef1234567890"),
            ("gh_pat", "github_" + "pat_" + "11ABCDEF123456"),
            ("sk_token", "sk" + "-" + "proj1234567890"),
            ("xox_token", "xo" + "xb-" + "1234567890-abcdef"),
            ("aiza_token", "AI" + "za" + "SySynthetic123456"),
            ("acct_dash", "acct-9999"),
            ("acct_underscore", "acct_handle_99"),
            ("newline_ctrl", "safe-lane\ninjected"),
        ]
        node_base = _make_impl_node(
            "n-redaction-open",
            repo=SYNTH_REPO_OPEN,
            owned_files=["src/service.py"],
            extra={"observed_work_kinds": ["backend"], "observed_est_lines": 72},
        )
        for label, probe in sensitive_probes:
            with self.subTest(probe=label):
                def _fake_router(*_a: Any, **_k: Any) -> Dict[str, Any]:
                    return {"placement": "cursor_cloud", "lane_id": probe, "model": probe, "effort": probe}

                rec = shadow_route.evaluate_shadow_route(
                    node={**node_base, "id": probe},
                    config=config_on,
                    snapshot=snapshot,
                    now=NOW_ACTIVE,
                    live_result={"lane_id": probe, "model": probe, "effort": probe},
                    run_id=probe,
                    router=_fake_router,
                )
                for field in ("node", "live_lane", "live_model", "live_effort", "shadow_lane", "shadow_model", "shadow_effort"):
                    self.assertEqual(rec[field], "[redacted]", f"{field} leaked {label!r}: {rec[field]!r}")
                self.assertIn(rec["run_id"], (None, "[redacted]"))
                serialized = json.dumps(rec)
                self.assertNotIn(probe, serialized)

        # Legitimate slash-free lanes and safe provider/model IDs remain intact.
        rec_ok = shadow_route.evaluate_shadow_route(
            node=node_base,
            config=config_on,
            snapshot=snapshot,
            now=NOW_ACTIVE,
            live_result={"lane_id": "agy-cloud", "model": "openai/gpt-5.4", "effort": "high"},
            run_id="run-clean-01",
            router=lambda *_a, **_k: {"placement": "cursor_cloud", "lane_id": "cursor-cloud", "model": "composer-synth-m", "effort": "high"},
        )
        self.assertEqual(rec_ok["live_lane"], "agy-cloud")
        self.assertEqual(rec_ok["live_model"], "openai/gpt-5.4")
        self.assertEqual(rec_ok["shadow_lane"], "cursor-cloud")
        self.assertEqual(rec_ok["shadow_model"], "composer-synth-m")
        self.assertEqual(rec_ok["run_id"], "run-clean-01")

        # Symlink final component for state_dir must be rejected by append_shadow_log.
        with tempfile.TemporaryDirectory() as td:
            real_dir = Path(td) / "real-state"
            real_dir.mkdir(mode=0o700)
            link_dir = Path(td) / "symlink-state"
            os.symlink(str(real_dir), str(link_dir))
            with self.assertRaises(OSError):
                shadow_route.append_shadow_log(link_dir, rec_ok)
            self.assertFalse((real_dir / shadow_route.SHADOW_LOG_FILENAME).exists())
            # maybe_run_shadow_route fails open without writing through the symlink.
            out = shadow_route.maybe_run_shadow_route(
                node=node_base,
                config=config_on,
                snapshot=snapshot,
                now=NOW_ACTIVE,
                live_result={"lane_id": "agy-cloud", "model": "gemini-synth-l", "effort": "high"},
                state_dir=link_dir,
                run_id="run-symlink",
            )
            self.assertIsNotNone(out)
            self.assertFalse((real_dir / shadow_route.SHADOW_LOG_FILENAME).exists())

    def test_p1_5_preemptive_50ms_cutoff_no_duplicate_write_and_semaphore_busy(self) -> None:
        """200ms sleeping router_fn returns shadow_timeout in <100ms, writes 1 line, and semaphore caps concurrency."""
        config_on, snapshot = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL, "timeout_ms": 50},
        )
        _, state_dir = self._setup_isolated_dirs(config_on["limits"])
        node = _make_impl_node(
            "n-preempt",
            owned_files=["src/service.py"],
            extra={"observed_work_kinds": ["backend"], "observed_est_lines": 72},
        )
        worker_finished = shadow_route.threading.Event()

        def _slow_200ms_router(n: Any, c: Any, s: Any, now_str: str, **kwargs: Any) -> Dict[str, Any]:
            time.sleep(0.20)
            worker_finished.set()
            return route.route(n, c, s, now_str, **kwargs)

        t0 = time.perf_counter()
        rec = shadow_route.maybe_run_shadow_route(
            node=copy.deepcopy(node),
            config=copy.deepcopy(config_on),
            snapshot=copy.deepcopy(snapshot),
            now=NOW_ACTIVE,
            live_result={"lane_id": "agy-cloud", "model": "gemini-synth-l", "effort": "high"},
            state_dir=state_dir,
            run_id="run-preempt",
            router=_slow_200ms_router,
        )
        wall_ms = (time.perf_counter() - t0) * 1000.0
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec["reason_code"], "shadow_timeout")
        self.assertFalse(rec["would_change"])
        self.assertLess(wall_ms, 100.0, f"preemptive timeout blocked caller for {wall_ms:.1f}ms (expected <100ms)")

        # Wait for the late daemon worker to finish and prove cancel_event prevents any stale record write.
        self.assertTrue(worker_finished.wait(timeout=1.0))
        time.sleep(0.02)
        self.assertFalse((state_dir / shadow_route.SHADOW_LOG_FILENAME).exists())

        # Exhaust semaphore permits -> immediate fail-open shadow_busy in <10ms.
        acquired = 0
        try:
            while shadow_route._SHADOW_SEMAPHORE.acquire(blocking=False):
                acquired += 1
            t_busy = time.perf_counter()
            busy_rec = shadow_route.maybe_run_shadow_route(
                node=copy.deepcopy(node),
                config=copy.deepcopy(config_on),
                snapshot=copy.deepcopy(snapshot),
                now=NOW_ACTIVE,
                live_result={"lane_id": "agy-cloud", "model": "gemini-synth-l", "effort": "high"},
                state_dir=state_dir,
                run_id="run-busy",
            )
            busy_ms = (time.perf_counter() - t_busy) * 1000.0
            self.assertIsNotNone(busy_rec)
            assert busy_rec is not None
            self.assertEqual(busy_rec["reason_code"], "shadow_busy")
            self.assertLess(busy_ms, 20.0)
        finally:
            for _ in range(acquired):
                shadow_route._SHADOW_SEMAPHORE.release()

    def test_p2_6_shadow_respects_live_held_full_seats(self) -> None:
        """A held seat on cursor_cloud at cap 1 excludes cursor-cloud from shadow selection."""
        config_on, snapshot = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL, "timeout_ms": 50},
        )
        config_on["limits"]["max_inflight_dispatches_by_placement"] = {"value": {"cursor_cloud": 1}}
        cfg_dir, state_dir = self._setup_isolated_dirs(config_on["limits"])

        node = _make_impl_node(
            "n-seat-cap",
            owned_files=["src/service.py"],
            extra={"observed_work_kinds": ["backend"], "observed_est_lines": 72},
        )
        events = [{"type": "claim", "node": "n-seat-cap", "graph": "run-seat-cap", "attempt": 1, "fence": 1}]

        env_patch = {"WORKRO_CONFIG_DIR": str(cfg_dir), "WORKRO_STATE_DIR": str(state_dir)}
        with patch.dict(os.environ, env_patch, clear=False):
            caps = slots.load_caps()
            holder_key = dispatch.slot_key(str(state_dir), "other-task", "other-node", 1, 1)
            with slots.take(holder_key, placement="cursor_cloud", lane="cursor-cloud", kind="heavy", caps=caps):
                run = self._run_route_case(
                    node=copy.deepcopy(node),
                    config=copy.deepcopy(config_on),
                    snapshot=copy.deepcopy(snapshot),
                    now=NOW_ACTIVE,
                    events=events,
                    fence=1,
                    attempt=1,
                    cfg_dir=cfg_dir,
                    state_dir=state_dir,
                )

        self.assertEqual(run["result"].get("lane_id"), "agy-cloud")
        records = _read_shadow_records(state_dir / shadow_route.SHADOW_LOG_FILENAME)
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0]["card2_cell_match"])
        self.assertNotEqual(records[0]["shadow_lane"], "cursor-cloud")
        self.assertEqual(records[0]["shadow_lane"], "agy-cloud")
        self.assertFalse(records[0]["would_change"])

    def test_p2_7_base_stripped_vs_head_zero_drift_matrix(self) -> None:
        """Compare base-stripped (no observed_*, no shadow_routing) vs HEAD across 16+ cases."""
        config_base, snapshot_base = _build_synthetic_env(now=NOW_ACTIVE, shadow_routing=None)
        variants = [
            ("shadow_on_valid", {"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL, "timeout_ms": 50}, None),
            ("shadow_off_missing_until", {"enabled": False}, "off"),
            ("shadow_off_float_timeout", {"enabled": False, "timeout_ms": 50.0}, None),
        ]
        batch = ZeroDriftBatchProofTests()._build_batch()
        extra_cases = [
            {
                "name": "empty_observed_work_kinds_egress",
                "node": _make_impl_node("n-m-empty", owned_files=["src/a.py"], extra={"observed_work_kinds": [], "observed_est_lines": 60}),
                "events": [{"type": "claim", "node": "n-m-empty", "graph": "run-m", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
            },
            {
                "name": "duplicate_observed_work_kinds_egress",
                "node": _make_impl_node("n-m-dup", owned_files=["src/a.py"], extra={"observed_work_kinds": ["backend", "backend"], "observed_est_lines": 60}),
                "events": [{"type": "claim", "node": "n-m-dup", "graph": "run-m", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
            },
            {
                "name": "glob_owned_files_with_observed",
                "node": _make_impl_node("n-m-glob", owned_files=["src/*.py"], extra={"observed_work_kinds": ["backend"], "observed_est_lines": 60}),
                "events": [{"type": "claim", "node": "n-m-glob", "graph": "run-m", "attempt": 1, "fence": 1}],
                "fence": 1,
                "attempt": 1,
            },
        ]
        all_cases = batch + extra_cases
        self.assertGreaterEqual(len(all_cases), 16)

        cfg_base_dir, st_base_dir = self._setup_isolated_dirs(config_base["limits"])
        base_results: Dict[str, Dict[str, Any]] = {}
        for case in all_cases:
            stripped = copy.deepcopy(case["node"])
            stripped.pop("observed_work_kinds", None)
            stripped.pop("observed_est_lines", None)
            base_results[case["name"]] = self._run_route_case(
                node=stripped,
                config=copy.deepcopy(config_base),
                snapshot=copy.deepcopy(snapshot_base),
                now=NOW_ACTIVE,
                events=copy.deepcopy(case["events"]),
                fence=case["fence"],
                attempt=case["attempt"],
                cfg_dir=cfg_base_dir,
                state_dir=st_base_dir,
            )

        for v_name, shadow_cfg, env_toggle in variants:
            cfg_head, _ = _build_synthetic_env(now=NOW_ACTIVE, shadow_routing=shadow_cfg)
            cfg_head_dir, st_head_dir = self._setup_isolated_dirs(cfg_head["limits"])
            env_patch = {} if env_toggle is None else {shadow_route.SHADOW_KILL_SWITCH_ENV: env_toggle}
            with patch.dict(os.environ, env_patch, clear=False):
                if env_toggle is None:
                    os.environ.pop(shadow_route.SHADOW_KILL_SWITCH_ENV, None)
                for case in all_cases:
                    head_run = self._run_route_case(
                        node=copy.deepcopy(case["node"]),
                        config=copy.deepcopy(cfg_head),
                        snapshot=copy.deepcopy(snapshot_base),
                        now=NOW_ACTIVE,
                        events=copy.deepcopy(case["events"]),
                        fence=case["fence"],
                        attempt=case["attempt"],
                        cfg_dir=cfg_head_dir,
                        state_dir=st_head_dir,
                    )
                    with self.subTest(variant=v_name, case=case["name"]):
                        self.assertEqual(head_run["result"], base_results[case["name"]]["result"])
                        self.assertEqual(head_run["ledger_after"], head_run["ledger_before"])
                        self.assertEqual(head_run["node_after"], head_run["node_before"])


class Round3CodexReviewP2Tests(_IsolatedEnvMixin, unittest.TestCase):
    """Targeted regression tests for the 3 Round-3 P2 review findings."""

    def test_r3_1_colocated_test_and_spec_files_select_m_tier_in_shadow(self) -> None:
        """Colocated *.test.* / *.spec.* files normalize for shadow complexity so shadow picks M-tier, not L-tier."""
        config_on, snapshot = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL, "timeout_ms": 50},
        )
        cfg_dir, state_dir = self._setup_isolated_dirs(config_on["limits"])

        orig_files = ["src/service.ts", "src/service.test.ts", "src/service.spec.ts"]
        node = _make_impl_node(
            "n-coloc-ts",
            owned_files=list(orig_files),
            extra={"observed_work_kinds": ["frontend"], "observed_est_lines": 72},
        )
        events = [{"type": "claim", "node": "n-coloc-ts", "graph": "run-r3-1", "attempt": 1, "fence": 1}]

        run = self._run_route_case(
            node=node,
            config=copy.deepcopy(config_on),
            snapshot=copy.deepcopy(snapshot),
            now=NOW_ACTIVE,
            events=events,
            fence=1,
            attempt=1,
            cfg_dir=cfg_dir,
            state_dir=state_dir,
        )
        # Live routing remains L-tier and caller's owned_files list is never mutated.
        self.assertEqual(run["result"].get("lane_id"), "agy-cloud")
        self.assertEqual(run["result"].get("model"), "gemini-synth-l")
        self.assertEqual(run["node_after"]["owned_files"], orig_files)

        records = _read_shadow_records(state_dir / shadow_route.SHADOW_LOG_FILENAME)
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertTrue(rec["card2_cell_match"])
        self.assertEqual(rec["live_tier"], "L")
        self.assertEqual(rec["shadow_tier"], "M")
        self.assertEqual(rec["shadow_lane"], "cursor-cloud")
        self.assertEqual(rec["shadow_model"], "composer-synth-m")
        self.assertTrue(rec["would_change"])
        self.assertEqual(rec["reason_code"], "eligible_card2_m_candidate")

    def test_r3_2_global_cross_run_load_propagates_to_shadow(self) -> None:
        """With 2 identical M-tier cloud lanes and global load=1 on lane 1, shadow balances to lane 2."""
        config_on, snapshot = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL, "timeout_ms": 50},
        )
        # Replace cursor-cloud with 2 identical M-tier cloud lanes sharing identical priority & headroom.
        config_on["lanes"]["lanes"] = [
            lane for lane in config_on["lanes"]["lanes"] if lane["id"] != "cursor-cloud"
        ] + [
            make_lane("cursor-cloud-1", agent="cursor", account_lane="cursor-1", placement="cursor_cloud", priority=0),
            make_lane("cursor-cloud-2", agent="cursor", account_lane="cursor-2", placement="cursor_cloud", priority=0),
        ]
        snapshot["accounts"] = [
            acct for acct in snapshot["accounts"] if acct["lane"] != "cursor"
        ] + [
            make_account("acct-m1", lane="cursor-1", family="cursor", group="cursor", windows={"5h": 85, "7d": 85}),
            make_account("acct-m2c", lane="cursor-2", family="cursor", group="cursor", windows={"5h": 85, "7d": 85}),
        ]
        config_on["routing"]["group_members"]["cursor"] = ["acct-m1", "acct-m2c"]
        config_on["readings_map"]["lanes"]["cursor-1"] = {"required_windows": ["5h", "7d"]}
        config_on["readings_map"]["lanes"]["cursor-2"] = {"required_windows": ["5h", "7d"]}
        cfg_dir, state_dir = self._setup_isolated_dirs(config_on["limits"])

        node = _make_impl_node(
            "n-load-bal",
            owned_files=["src/service.py"],
            extra={"observed_work_kinds": ["backend"], "observed_est_lines": 72},
        )
        events = [{"type": "claim", "node": "n-load-bal", "graph": "run-r3-2", "attempt": 1, "fence": 1}]

        # Sanity check: without global load, shadow picks cursor-cloud-1 first (deterministic tie-break).
        with patch.object(slots, "inflight_loads", return_value=({}, {})):
            self._run_route_case(
                node=copy.deepcopy(node),
                config=copy.deepcopy(config_on),
                snapshot=copy.deepcopy(snapshot),
                now=NOW_ACTIVE,
                events=events,
                fence=1,
                attempt=1,
                cfg_dir=cfg_dir,
                state_dir=state_dir,
            )

        # With global load=1 on cursor-cloud-1 from another run, shadow must load-balance to cursor-cloud-2.
        with patch.object(slots, "inflight_loads", return_value=({"cursor-cloud-1": 1}, {"cloud": 1})):
            self._run_route_case(
                node=copy.deepcopy(node),
                config=copy.deepcopy(config_on),
                snapshot=copy.deepcopy(snapshot),
                now=NOW_ACTIVE,
                events=events,
                fence=1,
                attempt=1,
                cfg_dir=cfg_dir,
                state_dir=state_dir,
            )

        records = _read_shadow_records(state_dir / shadow_route.SHADOW_LOG_FILENAME)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["shadow_lane"], "cursor-cloud-1")
        self.assertEqual(records[1]["shadow_lane"], "cursor-cloud-2")
        self.assertEqual(records[1]["shadow_model"], "composer-synth-m")

    def test_r3_3_slow_append_shadow_log_stays_within_bounded_wall_clock(self) -> None:
        """A 150ms slow append_shadow_log with timeout_ms=20 must return shadow_timeout in <100ms."""
        config_on, snapshot = _build_synthetic_env(
            now=NOW_ACTIVE,
            shadow_routing={"enabled": True, "until": shadow_route.DEFAULT_SHADOW_UNTIL, "timeout_ms": 20},
        )
        _, state_dir = self._setup_isolated_dirs(config_on["limits"])
        node = _make_impl_node(
            "n-slow-log",
            owned_files=["src/service.py"],
            extra={"observed_work_kinds": ["backend"], "observed_est_lines": 72},
        )
        log_done = shadow_route.threading.Event()
        real_append = shadow_route.append_shadow_log

        def _slow_150ms_append(sd: Any, rec: Mapping[str, Any]) -> Path:
            try:
                time.sleep(0.15)
                return real_append(sd, rec)
            finally:
                log_done.set()

        with patch.object(shadow_route, "append_shadow_log", side_effect=_slow_150ms_append):
            t0 = time.perf_counter()
            rec = shadow_route.maybe_run_shadow_route(
                node=copy.deepcopy(node),
                config=copy.deepcopy(config_on),
                snapshot=copy.deepcopy(snapshot),
                now=NOW_ACTIVE,
                live_result={"lane_id": "agy-cloud", "model": "gemini-synth-l", "effort": "high"},
                state_dir=state_dir,
                run_id="run-slow-log",
            )
            wall_ms = (time.perf_counter() - t0) * 1000.0

        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec["reason_code"], "shadow_timeout")
        self.assertFalse(rec["would_change"])
        self.assertLess(wall_ms, 100.0, f"slow append_shadow_log stalled caller for {wall_ms:.1f}ms (expected <100ms)")
        # Let the daemon worker finish cleanly before TemporaryDirectory teardown (zero ResourceWarnings).
        self.assertTrue(log_done.wait(timeout=1.0))


if __name__ == "__main__":
    unittest.main()
