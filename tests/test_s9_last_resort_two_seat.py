"""Issue 319 engine follow-up: last_resort review ratings in the two-seat high-risk flow.

All fixtures are synthetic (no real account names, emails, hostnames or key material).
Every test resolves temporary directories through os.path.realpath for macOS compatibility
and isolates HOME, TMPDIR, WORKRO_CONFIG_DIR and WORKRO_STATE_DIR.
"""

from __future__ import annotations

import copy
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests._helpers_cli_run import impl_node, receipt_event, review_node, submit_event
from tests.cli_harness import write_synthetic_repo_policy
from workro import accept_policy, cli
from workro import dispatch as workro_dispatch
from workro.ledger import Ledger


REPO = "example/synth-repo"
BASE_SHA = "b" * 40
PLAN_SHA = "a" * 64
FIXED_NOW = "2026-12-10T10:00:00+00:00"
HANDED_AT = "2026-12-10T10:00:00Z"


def _local_lane(lane_id: str, *, agent: str, priority: int = 1) -> dict:
    return {
        "id": lane_id,
        "agent": agent,
        "account_lane": agent,
        "placement": "local",
        "priority": priority,
        "key": "direct",
        "status": "live",
        "entry": "orca orchestration worker-start",
        "submit_point": "orca_worker_start_invoked",
        "reject_codes": [17, "REJECTED_PREFLIGHT"],
        "probe": "fixture probe",
        "source": "plan §7",
    }


def _rating(
    rating_id: str,
    *,
    task_type: str,
    agent: str,
    family: str,
    group: str,
    model: str,
    priority: int,
    last_resort: bool = False,
) -> dict:
    row = {
        "id": rating_id,
        "source": "owner line",
        "task_type": task_type,
        "agent": agent,
        "family": family,
        "group": group,
        "model": model,
        "effort": "high",
        "priority": priority,
    }
    if last_resort:
        row["last_resort"] = True
    return row


def _account(
    name: str,
    *,
    lane: str,
    family: str,
    group: str,
    state: str = "enough",
    windows: dict | None = None,
) -> dict:
    if windows is None:
        windows = {"5h": 0, "7d": 0} if state == "exhausted" else {"5h": 80, "7d": 80}
    return {
        "lane": lane,
        "account": name,
        "family": family,
        "group": group,
        "paid": False,
        "state": state,
        "windows": dict(windows),
        "cooldown_until": None,
        "reset_at": None,
    }


def _strip_last_resort_routing(routing: dict) -> dict:
    out = copy.deepcopy(routing)
    out["ratings"] = [
        r for r in out["ratings"]
        if not (isinstance(r, dict) and r.get("last_resort") is True)
    ]
    return out


class LastResortTwoSeatTests(unittest.TestCase):
    """Isolated on-disk config + ledger harness invoking workro CLI commands."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-s9lr2-")
        self.root = Path(os.path.realpath(self._tmp.name))
        self.home_dir = self.root / "home"
        self.tmp_dir = self.root / "tmp"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._case_idx = 0
        self._env_patch = patch.dict(
            os.environ,
            {
                "HOME": str(self.home_dir),
                "TMPDIR": str(self.tmp_dir),
            },
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _new_case_dirs(self) -> tuple[str, Path, Path]:
        self._case_idx += 1
        case_root = self.root / f"case-{self._case_idx}"
        state_dir = os.path.realpath(str(case_root / "state"))
        config_dir = Path(os.path.realpath(str(case_root / "config")))
        ho_dir = Path(os.path.realpath(str(case_root / "handovers")))
        os.makedirs(state_dir, exist_ok=True)
        config_dir.mkdir(parents=True, exist_ok=True)
        ho_dir.mkdir(parents=True, exist_ok=True)
        return state_dir, config_dir, ho_dir

    def _write_configs(
        self,
        config_dir: Path,
        *,
        routing: dict,
        lanes: dict,
        limits: dict | None = None,
        readings_map: dict | None = None,
    ) -> None:
        if limits is None:
            limits = {
                "freshness_s": {"value": 600, "source": "fixture"},
                "local_workers": {"value": [2, 3], "source": "fixture"},
                "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}},
                "external_procs": {"value": 12, "source": "fixture"},
            }
        if readings_map is None:
            readings_map = {
                "lanes": {
                    "agy": {"group": "Gemini Models", "required_windows": ["5h", "7d"]},
                    "cursor": {"group": "xai", "required_windows": ["5h", "7d"]},
                    "claude": {"group": "anthropic", "required_windows": ["5h", "7d"]},
                    "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
                },
                "providers": {},
            }
        for name, doc in (
            # A scoped ban: these fixtures run unrelated local claude and agy work on normal or policyless repositories.
            ("routing.json", {"native_cloud_local_ban": {"cursor": ["replay"]}, **routing}),
            ("lanes.json", lanes),
            ("limits.json", limits),
            ("readings-map.json", readings_map),
        ):
            (config_dir / name).write_text(json.dumps(doc), encoding="utf-8")
        write_synthetic_repo_policy(config_dir, REPO)

    def _invoke(self, state_dir: str, config_dir: Path, *args: str, extra_env: dict | None = None):
        env = {
            "WORKRO_CONFIG_DIR": str(config_dir),
            "WORKRO_STATE_DIR": state_dir,
            **(extra_env or {}),
        }
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env), redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--state-dir", state_dir, *args])
        rows = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        return code, rows, err.getvalue()

    def _route_cli(self, state_dir: str, config_dir: Path, node_id: str, snapshot: dict):
        snap = copy.deepcopy(snapshot)
        snap["taken_at"] = datetime.now(timezone.utc).isoformat()
        with patch("workro.cli.readings.snapshot", return_value=snap):
            return self._invoke(state_dir, config_dir, "route", node_id)

    def _background_bundle(
        self,
        *,
        include_normal_openai: bool = False,
        include_last_resort_openai: bool = False,
        claude_account: str = "acct-claude-1",
        claude_state: str = "enough",
        cursor_state: str = "enough",
        local_state: str = "enough",
    ) -> tuple[dict, dict, dict]:
        ratings = [
            _rating(
                "impl-agy-gemini",
                task_type="implement",
                agent="agy",
                family="google",
                group="Gemini Models",
                model="gemini-2.5-pro",
                priority=0,
            ),
            _rating(
                "review-agy-gemini",
                task_type="review",
                agent="agy",
                family="google",
                group="Gemini Models",
                model="gemini-2.5-pro",
                priority=0,
            ),
            _rating(
                "review-agy-claude",
                task_type="review",
                agent="agy",
                family="anthropic",
                group="Claude and GPT models",
                model="claude-opus-4-6",
                priority=1,
            ),
            _rating(
                "review-cursor-grok",
                task_type="review",
                agent="cursor",
                family="xai",
                group="xai",
                model="grok-4.7",
                priority=2,
            ),
            _rating(
                "review-claude-lr",
                task_type="review",
                agent="claude",
                family="anthropic",
                group="anthropic",
                model="claude-sonnet-4-6",
                priority=3,
                last_resort=True,
            ),
        ]
        lanes = [
            _local_lane("agy-local", agent="agy", priority=0),
            _local_lane("cursor-local", agent="cursor", priority=1),
            _local_lane("claude-local", agent="claude", priority=2),
        ]
        groups = {
            "Gemini Models": ["google"],
            "Claude and GPT models": ["anthropic"],
            "xai": ["xai"],
            "anthropic": ["anthropic"],
        }
        group_members = {
            "Gemini Models": ["acct-agy-1"],
            "Claude and GPT models": ["acct-agy-1"],
            "xai": ["acct-cursor-1"],
            "anthropic": [claude_account],
        }
        model_tiers = {
            "gemini-2.5-pro": "L",
            "claude-opus-4-6": "L",
            "grok-4.7": "L",
            "claude-sonnet-4-6": "L",
        }
        accounts = [
            _account("acct-agy-1", lane="agy", family="google", group="Gemini Models", state="enough"),
            _account("acct-agy-1", lane="agy", family="anthropic", group="Claude and GPT models", state="exhausted"),
            _account("acct-cursor-1", lane="cursor", family="xai", group="xai", state=cursor_state),
            _account(claude_account, lane="claude", family="anthropic", group="anthropic", state=claude_state),
        ]
        if include_normal_openai or include_last_resort_openai:
            ratings.append(
                _rating(
                    "review-codex-gpt",
                    task_type="review",
                    agent="codex",
                    family="openai",
                    group="openai",
                    model="gpt-5.4",
                    priority=4,
                    last_resort=include_last_resort_openai and not include_normal_openai,
                )
            )
            lanes.append(_local_lane("codex-local", agent="codex", priority=3))
            groups["openai"] = ["openai"]
            group_members["openai"] = ["acct-codex-1"]
            model_tiers["gpt-5.4"] = "L"
            accounts.append(_account("acct-codex-1", lane="codex", family="openai", group="openai", state="enough"))
        routing = {
            "ratings": ratings,
            "groups": groups,
            "group_members": group_members,
            "model_tiers": model_tiers,
        }
        lanes_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": lanes,
        }
        snapshot = {
            "taken_at": FIXED_NOW,
            "accounts": accounts,
            "key_allow": [],
            "local": {"active_workers": 0, "external_procs": 1, "state": local_state},
        }
        return routing, lanes_doc, snapshot

    def _seed_writer_done(
        self,
        state_dir: str,
        config_dir: Path,
        ho_dir: Path,
        *,
        impl_id: str = "task-1-impl",
        risk: str = "high",
        data_level: str = "local_only",
        writer_family: str = "google",
        writer_model: str = "gemini-2.5-pro",
        writer_lane: str = "agy-local",
        writer_account: str = "acct-agy-1",
        commit: str | None = None,
    ) -> None:
        ho = {
            "item_ref": impl_id,
            "repo": REPO,
            "acceptance": ["checks pass"],
            "risk_tier": risk,
            "handed_at": HANDED_AT,
            "kind": "implement",
            "data_level": data_level,
            "source": {"plan_sha256": PLAN_SHA, "approval": f"workro-run:{impl_id}"},
            "owned_files": ["src/app.py"],
            "base_sha": BASE_SHA,
        }
        ho_path = ho_dir / f"{impl_id}-handover.json"
        ho_path.write_text(json.dumps(ho), encoding="utf-8")
        self.assertEqual(self._invoke(state_dir, config_dir, "intake-handover", str(ho_path))[0], 0)
        self.assertEqual(self._invoke(state_dir, config_dir, "plan", impl_id)[0], 0)
        code, rows, err = self._invoke(
            state_dir, config_dir, "next", extra_env={"WORKRO_NEXT_NODE": impl_id},
        )
        self.assertEqual((code, rows[0].get("node")), (0, impl_id), (rows, err))
        claim = rows[0]
        common = {
            "node": impl_id,
            "attempt": claim["attempt"],
            "fence": claim["fence"],
            "family": writer_family,
            "model": writer_model,
            "account": writer_account,
            "lane": writer_lane,
            "placement": "local",
        }
        receipt_ev = {"type": "receipt", "status": "completed", "state": "completed", "exit_code": 0, "sample_ref": f"ctx_{impl_id}", **common}
        if commit is not None:
            receipt_ev["commit"] = commit
        Ledger(state_dir).append_many([
            {"type": "route", "agent": "agy", "effort": "high", "single_legal_candidate": True, "reason": "routed", **common},
            {"type": "submit", "status": "submitted", "state": "submitted", "sample_ref": f"ctx_{impl_id}", **common},
            receipt_ev,
        ])

    def _intake_plan_claim_review(
        self,
        state_dir: str,
        config_dir: Path,
        ho_dir: Path,
        *,
        review_id: str,
        role: str | None,
        impl_id: str = "task-1-impl",
        risk: str = "high",
        data_level: str = "local_only",
        writer_family: str = "google",
        legacy_security_claim: bool = False,
    ) -> dict:
        ho = {
            "item_ref": review_id,
            "repo": REPO,
            "acceptance": [f"Review {impl_id} and emit 5-key verdict json."],
            "risk_tier": risk,
            "handed_at": HANDED_AT,
            "kind": "review",
            "data_level": data_level,
            "base_sha": BASE_SHA,
            "writer_node": {
                "id": impl_id,
                "type": "implement",
                "risk": risk,
                "actual_family": writer_family,
                "mainline": impl_id,
            },
        }
        if role is not None:
            ho["review_role"] = role
        ho_path = ho_dir / f"{review_id}-handover.json"
        ho_path.write_text(json.dumps(ho), encoding="utf-8")
        code, rows, err = self._invoke(state_dir, config_dir, "intake-handover", str(ho_path))
        self.assertEqual(code, 0, (rows, err))
        code, rows, err = self._invoke(state_dir, config_dir, "plan", review_id)
        self.assertEqual(code, 0, (rows, err))
        code, rows, err = self._invoke(
            state_dir, config_dir, "next", extra_env={"WORKRO_NEXT_NODE": review_id},
        )
        if legacy_security_claim:
            self.assertEqual((code, rows[0]["claimable"]), (0, False), (rows, err))
            # Exercise route on a claim recorded by an older scheduler before both blinds returned.
            ledger = Ledger(state_dir)
            fence = max(event.get("fence", 0) for event in ledger.read_events()) + 1
            claim = {"node": review_id, "attempt": 1, "fence": fence}
            ledger.append({"type": "claim", **claim})
            return claim
        self.assertEqual((code, rows[0].get("node")), (0, review_id), (rows, err))
        return rows[0]

    def _seed_primary_route_event(
        self,
        state_dir: str,
        primary_claim: dict,
        *,
        lane: str = "cursor-local",
        agent: str = "cursor",
        family: str = "xai",
        model: str = "grok-4.7",
        account: str = "acct-cursor-1",
        last_resort: bool = False,
    ) -> None:
        ev = {
            "type": "route",
            "node": primary_claim["node"],
            "timestamp": 1765360860.0,
            "placement": "local",
            "agent": agent,
            "lane": lane,
            "model": model,
            "effort": "high",
            "account": account,
            "family": family,
            "single_legal_candidate": True,
            "reason": "routed",
            "attempt": primary_claim["attempt"],
            "fence": primary_claim["fence"],
        }
        if last_resort:
            ev["review_plan"] = json.dumps({"last_resort": True}, sort_keys=True, separators=(",", ":"))
        Ledger(state_dir).append(ev)

    def _normalize_cli_row(self, row: dict) -> dict:
        out = copy.deepcopy(row)
        decision = out.get("decision")
        if isinstance(decision, dict):
            decision.pop("readings_at", None)
        return out

    def _setup_two_seat_state(
        self,
        *,
        routing: dict,
        lanes: dict,
        snapshot: dict,
        writer_family: str = "google",
        writer_model: str = "gemini-2.5-pro",
        primary_family: str = "xai",
        primary_model: str = "grok-4.7",
        primary_lane: str = "cursor-local",
        primary_agent: str = "cursor",
        primary_account: str = "acct-cursor-1",
        primary_last_resort: bool = False,
        route_primary_via_cli: bool = False,
    ) -> tuple[str, Path, Path, dict, dict]:
        state_dir, config_dir, ho_dir = self._new_case_dirs()
        self._write_configs(config_dir, routing=routing, lanes=lanes)
        self._seed_writer_done(
            state_dir,
            config_dir,
            ho_dir,
            writer_family=writer_family,
            writer_model=writer_model,
        )
        primary_id = "task-1-rev-blind_primary"
        secondary_id = "task-1-rev-blind_secondary"
        primary_claim = self._intake_plan_claim_review(
            state_dir,
            config_dir,
            ho_dir,
            review_id=primary_id,
            role="blind_primary",
            writer_family=writer_family,
        )
        if route_primary_via_cli:
            p_code, p_rows, p_err = self._route_cli(state_dir, config_dir, primary_id, snapshot)
            self.assertEqual(p_code, 0, (p_rows, p_err))
            self.assertEqual(p_rows[0]["decision"]["lane_id"], primary_lane)
            self.assertEqual(p_rows[0]["decision"]["family"], primary_family)
        else:
            self._seed_primary_route_event(
                state_dir,
                primary_claim,
                lane=primary_lane,
                agent=primary_agent,
                family=primary_family,
                model=primary_model,
                account=primary_account,
                last_resort=primary_last_resort,
            )
        secondary_claim = self._intake_plan_claim_review(
            state_dir,
            config_dir,
            ho_dir,
            review_id=secondary_id,
            role="blind_secondary",
            writer_family=writer_family,
        )
        return state_dir, config_dir, ho_dir, primary_claim, secondary_claim

    def test_a1_high_risk_blind_secondary_routes_to_last_resort_via_cli(self) -> None:
        """A1: replay failing high-risk local_only two-seat shape through real workro route."""
        routing, lanes, snapshot = self._background_bundle()
        state_r0, cfg_r0, _, _, _ = self._setup_two_seat_state(
            routing=_strip_last_resort_routing(routing),
            lanes=lanes,
            snapshot=snapshot,
        )
        r0_code, r0_rows, _ = self._route_cli(state_r0, cfg_r0, "task-1-rev-blind_secondary", snapshot)
        self.assertEqual((r0_code, r0_rows[0]["routed"], r0_rows[0]["reason"]), (1, False, "no_legal_candidate"))
        self.assertIn({"cand": "agy-local/gemini-2.5-pro", "reason": "writer_family"}, r0_rows[0]["excluded"])
        self.assertIn(
            {"cand": "agy-local/claude-opus-4-6/acct-agy-1", "reason": "capacity_exhausted"},
            r0_rows[0]["excluded"],
        )
        self.assertIn({"cand": "cursor-local/grok-4.7", "reason": "writer_family"}, r0_rows[0]["excluded"])

        state_dir, config_dir, _, _, _ = self._setup_two_seat_state(
            routing=routing,
            lanes=lanes,
            snapshot=snapshot,
            route_primary_via_cli=True,
        )
        code, rows, err = self._route_cli(state_dir, config_dir, "task-1-rev-blind_secondary", snapshot)
        self.assertEqual((code, rows[0].get("routed"), rows[0].get("reason")), (0, True, None), (rows, err))
        decision = rows[0]["decision"]
        self.assertEqual(decision["lane_id"], "claude-local")
        self.assertEqual(decision["family"], "anthropic")
        self.assertEqual(decision["model"], "claude-sonnet-4-6")
        self.assertEqual(decision["account"], "acct-claude-1")
        self.assertIs(decision.get("last_resort"), True)
        self.assertEqual(decision["excluded"], r0_rows[0]["excluded"])
        route_ev = next(
            ev for ev in reversed(Ledger(state_dir).read_events())
            if ev.get("type") == "route" and ev.get("node") == "task-1-rev-blind_secondary"
        )
        self.assertEqual(route_ev["lane"], "claude-local")
        self.assertIs(json.loads(route_ev["review_plan"]).get("last_resort"), True)
        events = Ledger(state_dir).read_events()
        claim_idx = workro_dispatch.latest_scheduler_claim_index(
            events, "task-1-rev-blind_secondary", route_ev["fence"],
        )
        _, _, consumed, consume_err = workro_dispatch._consume_route(
            events, "task-1-rev-blind_secondary", route_ev["fence"], claim_idx, {},
        )
        self.assertIsNone(consume_err)
        self.assertEqual(consumed["review_plan"], {"last_resort": True})

    def test_a2_primary_filled_by_last_resort_blocks_second_last_resort(self) -> None:
        """A2: when primary seat itself holds a last_resort rating, secondary returns exact R0."""
        routing, lanes, snapshot = self._background_bundle()
        state_r0, cfg_r0, _, _, _ = self._setup_two_seat_state(
            routing=_strip_last_resort_routing(routing),
            lanes=lanes,
            snapshot=snapshot,
            primary_last_resort=True,
        )
        r0_code, r0_rows, _ = self._route_cli(state_r0, cfg_r0, "task-1-rev-blind_secondary", snapshot)

        state_lr, cfg_lr, _, _, _ = self._setup_two_seat_state(
            routing=routing,
            lanes=lanes,
            snapshot=snapshot,
            primary_last_resort=True,
        )
        lr_code, lr_rows, _ = self._route_cli(state_lr, cfg_lr, "task-1-rev-blind_secondary", snapshot)
        self.assertEqual((lr_code, lr_rows[0]["routed"], lr_rows[0]["reason"]), (1, False, "no_legal_candidate"))
        self.assertEqual((lr_code, lr_rows), (r0_code, r0_rows))
        self.assertFalse(
            any(
                ev.get("type") == "route" and ev.get("node") == "task-1-rev-blind_secondary"
                for ev in Ledger(state_lr).read_events()
            )
        )

    def test_a2_verdict_retry_and_reroute_keep_at_most_one_last_resort_seat(self) -> None:
        """Goal 2: verdict retry or pre-submit re-route of the sibling never creates a second last_resort seat."""
        routing, lanes, snapshot = self._background_bundle(include_last_resort_openai=True)

        # Path 1: secondary gets last_resort; primary gets rejected for invalid_verdict;
        # primary-verdict-retry routes with cursor exhausted -> must NOT take codex-local (last_resort).
        state_dir, config_dir, ho_dir, primary_claim, secondary_claim = self._setup_two_seat_state(
            routing=routing,
            lanes=lanes,
            snapshot=snapshot,
            route_primary_via_cli=True,
        )
        s_code, s_rows, s_err = self._route_cli(state_dir, config_dir, secondary_claim["node"], snapshot)
        self.assertEqual(s_code, 0, (s_rows, s_err))
        self.assertEqual(s_rows[0]["decision"]["lane_id"], "claude-local")

        # Complete both reviews, then reject primary for invalid_verdict as accept_policy.review_revision does.
        ledger = Ledger(state_dir)
        ledger.append_many([
            {
                "type": "submit", "node": primary_claim["node"], "attempt": primary_claim["attempt"],
                "fence": primary_claim["fence"], "status": "submitted", "state": "submitted",
                "placement": "local", "lane": "cursor-local", "family": "xai", "model": "grok-4.7",
                "account": "acct-cursor-1", "sample_ref": "ctx_primary_1",
            },
            {
                "type": "receipt", "node": primary_claim["node"], "attempt": primary_claim["attempt"],
                "fence": primary_claim["fence"], "status": "completed", "state": "completed",
                "exit_code": 0, "family": "xai", "model": "grok-4.7", "sample_ref": "ctx_primary_1",
            },
            {
                "type": "submit", "node": secondary_claim["node"], "attempt": secondary_claim["attempt"],
                "fence": secondary_claim["fence"], "status": "submitted", "state": "submitted",
                "placement": "local", "lane": "claude-local", "family": "anthropic",
                "model": "claude-sonnet-4-6", "account": "acct-claude-1", "sample_ref": "ctx_secondary_1",
            },
            {
                "type": "receipt", "node": secondary_claim["node"], "attempt": secondary_claim["attempt"],
                "fence": secondary_claim["fence"], "status": "completed", "state": "completed",
                "exit_code": 0, "family": "anthropic", "model": "claude-sonnet-4-6",
                "sample_ref": "ctx_secondary_1",
            },
            {
                "type": "reject", "node": primary_claim["node"], "reason": "invalid_verdict",
                "attempt": primary_claim["attempt"], "fence": primary_claim["fence"],
                "timestamp": 1765360900.0,
            },
        ])
        retry_id = "task-1-rev-blind_primary-verdict-retry"
        self._intake_plan_claim_review(
            state_dir, config_dir, ho_dir, review_id=retry_id, role="blind_primary",
        )
        _, _, exhausted_cursor_snap = self._background_bundle(
            include_last_resort_openai=True, cursor_state="exhausted",
        )
        # Compare against R0 (last_resort ratings removed) on the same state snapshot.
        r0_cfg = self.root / "r0-verdict-retry-cfg"
        r0_cfg.mkdir(parents=True, exist_ok=True)
        self._write_configs(r0_cfg, routing=_strip_last_resort_routing(routing), lanes=lanes)
        r0_code, r0_rows, _ = self._route_cli(state_dir, r0_cfg, retry_id, exhausted_cursor_snap)
        lr_code, lr_rows, _ = self._route_cli(state_dir, config_dir, retry_id, exhausted_cursor_snap)
        self.assertEqual((lr_code, lr_rows[0]["routed"], lr_rows[0]["reason"]), (1, False, "no_legal_candidate"))
        self.assertEqual((lr_code, lr_rows), (r0_code, r0_rows))

        # Path 2: pre-submit failure re-route of primary while secondary holds last_resort.
        state2, cfg2, _, p_claim2, s_claim2 = self._setup_two_seat_state(
            routing=routing,
            lanes=lanes,
            snapshot=snapshot,
            route_primary_via_cli=True,
        )
        self.assertEqual(self._route_cli(state2, cfg2, s_claim2["node"], snapshot)[0], 0)
        Ledger(state2).append({
            "type": "dispatch_failed",
            "status": "pre_submit_failure",
            "node": p_claim2["node"],
            "lane": "cursor-local",
            "attempt": p_claim2["attempt"],
            "fence": p_claim2["fence"],
            "reason": "fixture_pre_submit_failure",
        })
        r0_cfg2 = self.root / "r0-reroute-cfg"
        r0_cfg2.mkdir(parents=True, exist_ok=True)
        self._write_configs(r0_cfg2, routing=_strip_last_resort_routing(routing), lanes=lanes)
        r0_c2, r0_r2, _ = self._route_cli(state2, r0_cfg2, p_claim2["node"], snapshot)
        lr_c2, lr_r2, _ = self._route_cli(state2, cfg2, p_claim2["node"], snapshot)
        self.assertEqual((lr_c2, lr_r2[0]["routed"], lr_r2[0]["reason"]), (1, False, "all_lanes_failed"))
        self.assertEqual((lr_c2, lr_r2), (r0_c2, r0_r2))

        # Path 3: when the last_resort secondary itself is rejected (verdict retry) and primary is normal,
        # the replacement secondary may use last_resort (still at most one last_resort seat live).
        state3, cfg3, ho3, p_claim3, s_claim3 = self._setup_two_seat_state(
            routing=routing,
            lanes=lanes,
            snapshot=snapshot,
            route_primary_via_cli=True,
        )
        self.assertEqual(self._route_cli(state3, cfg3, s_claim3["node"], snapshot)[0], 0)
        Ledger(state3).append({
            "type": "reject",
            "node": s_claim3["node"],
            "reason": "invalid_verdict",
            "attempt": s_claim3["attempt"],
            "fence": s_claim3["fence"],
            "timestamp": 1765360950.0,
        })
        s_retry_id = "task-1-rev-blind_secondary-verdict-retry"
        self._intake_plan_claim_review(
            state3, cfg3, ho3, review_id=s_retry_id, role="blind_secondary",
        )
        s_rc, s_rr, s_re = self._route_cli(state3, cfg3, s_retry_id, snapshot)
        self.assertEqual((s_rc, s_rr[0].get("routed")), (0, True), (s_rr, s_re))
        self.assertEqual(s_rr[0]["decision"]["lane_id"], "claude-local")
        self.assertIs(s_rr[0]["decision"].get("last_resort"), True)

    def test_a3_normal_candidate_available_wins_and_equals_r0(self) -> None:
        """A3: when a normal candidate is available for secondary, it wins and equals R0."""
        routing, lanes, snapshot = self._background_bundle(include_normal_openai=True)
        state_r0, cfg_r0, _, _, _ = self._setup_two_seat_state(
            routing=_strip_last_resort_routing(routing),
            lanes=lanes,
            snapshot=snapshot,
            route_primary_via_cli=True,
        )
        r0_code, r0_rows, r0_err = self._route_cli(state_r0, cfg_r0, "task-1-rev-blind_secondary", snapshot)

        state_lr, cfg_lr, _, _, _ = self._setup_two_seat_state(
            routing=routing,
            lanes=lanes,
            snapshot=snapshot,
            route_primary_via_cli=True,
        )
        lr_code, lr_rows, lr_err = self._route_cli(state_lr, cfg_lr, "task-1-rev-blind_secondary", snapshot)
        self.assertEqual((lr_code, lr_rows[0]["routed"]), (0, True), (lr_rows, lr_err))
        self.assertEqual(lr_rows[0]["decision"]["lane_id"], "codex-local")
        self.assertEqual(lr_rows[0]["decision"]["family"], "openai")
        self.assertNotIn("last_resort", lr_rows[0]["decision"])
        self.assertEqual(
            (lr_code, [self._normalize_cli_row(r) for r in lr_rows]),
            (r0_code, [self._normalize_cli_row(r) for r in r0_rows]),
            (lr_rows, r0_rows, r0_err),
        )
        route_ev = next(
            ev for ev in reversed(Ledger(state_lr).read_events())
            if ev.get("type") == "route" and ev.get("node") == "task-1-rev-blind_secondary"
        )
        self.assertNotIn("review_plan", route_ev)

    def test_a4_normal_risk_and_high_risk_without_live_sibling_equal_r0(self) -> None:
        """A4: normal-risk review, high-risk without live sibling, security review and backpressure equal R0."""
        routing, lanes, snapshot = self._background_bundle(cursor_state="exhausted")

        # 1. Normal-risk review node with only a last_resort candidate available.
        with self.subTest("normal_risk_review"):
            for_lr = self._new_case_dirs()
            for_r0 = self._new_case_dirs()
            self._write_configs(for_lr[1], routing=routing, lanes=lanes)
            self._write_configs(for_r0[1], routing=_strip_last_resort_routing(routing), lanes=lanes)
            for sd, cd, hd in (for_lr, for_r0):
                self._seed_writer_done(sd, cd, hd, risk="normal")
                self._intake_plan_claim_review(sd, cd, hd, review_id="task-1-rev", role=None, risk="normal")
            lr_code, lr_rows, _ = self._route_cli(for_lr[0], for_lr[1], "task-1-rev", snapshot)
            r0_code, r0_rows, _ = self._route_cli(for_r0[0], for_r0[1], "task-1-rev", snapshot)
            self.assertEqual((lr_code, lr_rows[0]["routed"], lr_rows[0]["reason"]), (1, False, "no_legal_candidate"))
            self.assertEqual((lr_code, lr_rows), (r0_code, r0_rows))

        # 2. High-risk blind_primary without a live sibling when R0 is no_legal_candidate (no normal reviewer).
        with self.subTest("high_risk_no_live_sibling"):
            for_lr = self._new_case_dirs()
            for_r0 = self._new_case_dirs()
            self._write_configs(for_lr[1], routing=routing, lanes=lanes)
            self._write_configs(for_r0[1], routing=_strip_last_resort_routing(routing), lanes=lanes)
            for sd, cd, hd in (for_lr, for_r0):
                self._seed_writer_done(sd, cd, hd, risk="high")
                self._intake_plan_claim_review(
                    sd, cd, hd, review_id="task-1-rev-blind_primary", role="blind_primary", risk="high",
                )
            lr_code, lr_rows, _ = self._route_cli(for_lr[0], for_lr[1], "task-1-rev-blind_primary", snapshot)
            r0_code, r0_rows, _ = self._route_cli(for_r0[0], for_r0[1], "task-1-rev-blind_primary", snapshot)
            self.assertEqual((lr_code, lr_rows[0]["routed"], lr_rows[0]["reason"]), (1, False, "no_legal_candidate"))
            self.assertEqual((lr_code, lr_rows), (r0_code, r0_rows))

        # 3. A previously claimed security seat still waits for both blind receipts.
        with self.subTest("high_risk_security_review"):
            routing_sec, lanes_sec, snap_sec = self._background_bundle(cursor_state="exhausted")
            for_lr = self._new_case_dirs()
            for_r0 = self._new_case_dirs()
            self._write_configs(for_lr[1], routing=routing_sec, lanes=lanes_sec)
            self._write_configs(for_r0[1], routing=_strip_last_resort_routing(routing_sec), lanes=lanes_sec)
            for sd, cd, hd in (for_lr, for_r0):
                self._seed_writer_done(sd, cd, hd, risk="high")
                p_claim = self._intake_plan_claim_review(
                    sd, cd, hd, review_id="task-1-rev-blind_primary", role="blind_primary", risk="high",
                )
                self._seed_primary_route_event(sd, p_claim)
                self._intake_plan_claim_review(
                    sd, cd, hd, review_id="task-1-rev-security", role="security", risk="high",
                    legacy_security_claim=True,
                )
            lr_code, lr_rows, _ = self._route_cli(for_lr[0], for_lr[1], "task-1-rev-security", snap_sec)
            r0_code, r0_rows, _ = self._route_cli(for_r0[0], for_r0[1], "task-1-rev-security", snap_sec)
            self.assertEqual((lr_code, lr_rows[0]["routed"], lr_rows[0]["reason"]), (1, False, "blind_reviews_pending"))
            self.assertEqual((lr_code, lr_rows), (r0_code, r0_rows))

        # 4. High-risk blind_secondary with live sibling when R0 is backpressure (not no_legal_candidate).
        with self.subTest("high_risk_blind_secondary_backpressure"):
            routing_bp, lanes_bp, snap_bp = self._background_bundle(
                include_normal_openai=True, local_state="exhausted",
            )
            state_r0, cfg_r0, _, _, _ = self._setup_two_seat_state(
                routing=_strip_last_resort_routing(routing_bp),
                lanes=lanes_bp,
                snapshot=snap_bp,
            )
            state_lr, cfg_lr, _, _, _ = self._setup_two_seat_state(
                routing=routing_bp,
                lanes=lanes_bp,
                snapshot=snap_bp,
            )
            r0_code, r0_rows, _ = self._route_cli(state_r0, cfg_r0, "task-1-rev-blind_secondary", snap_bp)
            lr_code, lr_rows, _ = self._route_cli(state_lr, cfg_lr, "task-1-rev-blind_secondary", snap_bp)
            self.assertEqual((lr_code, lr_rows[0]["routed"], lr_rows[0]["reason"]), (1, False, "backpressure"))
            self.assertEqual((lr_code, lr_rows), (r0_code, r0_rows))

    def test_a5_writer_family_matches_last_resort_family_returns_r0(self) -> None:
        """A5: when writer family equals the last_resort rating's family, secondary returns exact R0."""
        routing, lanes, snapshot = self._background_bundle()
        # Writer is anthropic; remove agy-local google review so R0 is no_legal_candidate with primary=xai.
        routing_a5 = copy.deepcopy(routing)
        routing_a5["ratings"] = [
            r for r in routing_a5["ratings"] if r["id"] != "review-agy-gemini"
        ]
        state_r0, cfg_r0, _, _, _ = self._setup_two_seat_state(
            routing=_strip_last_resort_routing(routing_a5),
            lanes=lanes,
            snapshot=snapshot,
            writer_family="anthropic",
            writer_model="claude-opus-4-6",
        )
        r0_code, r0_rows, _ = self._route_cli(state_r0, cfg_r0, "task-1-rev-blind_secondary", snapshot)

        state_lr, cfg_lr, _, _, _ = self._setup_two_seat_state(
            routing=routing_a5,
            lanes=lanes,
            snapshot=snapshot,
            writer_family="anthropic",
            writer_model="claude-opus-4-6",
        )
        lr_code, lr_rows, _ = self._route_cli(state_lr, cfg_lr, "task-1-rev-blind_secondary", snapshot)
        self.assertEqual((lr_code, lr_rows[0]["routed"], lr_rows[0]["reason"]), (1, False, "no_legal_candidate"))
        self.assertEqual((lr_code, lr_rows), (r0_code, r0_rows))

    def test_sibling_family_and_account_rules_enforced_on_last_resort(self) -> None:
        """Goal 1: last_resort candidate obeys sibling-family, sibling-account and account capacity rules."""
        # 1. Sibling holds the last_resort rating's family (anthropic).
        with self.subTest("sibling_family_excluded"):
            routing, lanes, snapshot = self._background_bundle(cursor_state="exhausted")
            state_r0, cfg_r0, _, _, _ = self._setup_two_seat_state(
                routing=_strip_last_resort_routing(routing),
                lanes=lanes,
                snapshot=snapshot,
                primary_family="anthropic",
                primary_model="claude-opus-4-6",
                primary_lane="agy-local",
                primary_agent="agy",
                primary_account="acct-agy-1",
            )
            state_lr, cfg_lr, _, _, _ = self._setup_two_seat_state(
                routing=routing,
                lanes=lanes,
                snapshot=snapshot,
                primary_family="anthropic",
                primary_model="claude-opus-4-6",
                primary_lane="agy-local",
                primary_agent="agy",
                primary_account="acct-agy-1",
            )
            r0_code, r0_rows, _ = self._route_cli(state_r0, cfg_r0, "task-1-rev-blind_secondary", snapshot)
            lr_code, lr_rows, _ = self._route_cli(state_lr, cfg_lr, "task-1-rev-blind_secondary", snapshot)
            self.assertEqual((lr_code, lr_rows[0]["routed"], lr_rows[0]["reason"]), (1, False, "no_legal_candidate"))
            self.assertEqual((lr_code, lr_rows), (r0_code, r0_rows))

        # 2. Last_resort candidate shares the live sibling's account (valid multi-group agy account),
        #    while a distinct account on the same rating succeeds (proving account exclusion, not reading error).
        with self.subTest("sibling_account_excluded"):
            routing_acct = {
                "ratings": [
                    _rating(
                        "review-agy-gemini",
                        task_type="review",
                        agent="agy",
                        family="google",
                        group="Gemini Models",
                        model="gemini-2.5-pro",
                        priority=0,
                    ),
                    _rating(
                        "review-agy-claude-lr",
                        task_type="review",
                        agent="agy",
                        family="anthropic",
                        group="Claude and GPT models",
                        model="claude-opus-4-6",
                        priority=1,
                        last_resort=True,
                    ),
                ],
                "groups": {
                    "Gemini Models": ["google"],
                    "Claude and GPT models": ["anthropic"],
                },
                "group_members": {
                    "Gemini Models": ["acct-agy-1"],
                    "Claude and GPT models": ["acct-agy-1"],
                },
                "model_tiers": {
                    "gemini-2.5-pro": "L",
                    "claude-opus-4-6": "L",
                },
            }
            lanes_acct = {
                "stages": [
                    {"name": "build", "placement_constraint": "any"},
                    {"name": "review", "placement_constraint": "any"},
                ],
                "lanes": [_local_lane("agy-local", agent="agy", priority=0)],
            }
            snap_same_acct = {
                "taken_at": FIXED_NOW,
                "accounts": [
                    _account("acct-agy-1", lane="agy", family="google", group="Gemini Models", state="enough"),
                    _account("acct-agy-1", lane="agy", family="anthropic", group="Claude and GPT models", state="enough"),
                ],
                "key_allow": [],
                "local": {"active_workers": 0, "external_procs": 1, "state": "enough"},
            }
            state_r0, cfg_r0, _, _, _ = self._setup_two_seat_state(
                routing=_strip_last_resort_routing(routing_acct),
                lanes=lanes_acct,
                snapshot=snap_same_acct,
                writer_family="xai",
                writer_model="grok-4.7",
                primary_family="google",
                primary_model="gemini-2.5-pro",
                primary_lane="agy-local",
                primary_agent="agy",
                primary_account="acct-agy-1",
            )
            state_lr, cfg_lr, _, _, _ = self._setup_two_seat_state(
                routing=routing_acct,
                lanes=lanes_acct,
                snapshot=snap_same_acct,
                writer_family="xai",
                writer_model="grok-4.7",
                primary_family="google",
                primary_model="gemini-2.5-pro",
                primary_lane="agy-local",
                primary_agent="agy",
                primary_account="acct-agy-1",
            )
            r0_code, r0_rows, _ = self._route_cli(state_r0, cfg_r0, "task-1-rev-blind_secondary", snap_same_acct)
            lr_code, lr_rows, _ = self._route_cli(state_lr, cfg_lr, "task-1-rev-blind_secondary", snap_same_acct)
            self.assertEqual((lr_code, lr_rows[0]["routed"], lr_rows[0]["reason"]), (1, False, "no_legal_candidate"))
            self.assertEqual((lr_code, lr_rows), (r0_code, r0_rows))

            # Positive control: adding a distinct account acct-agy-2 allows the last_resort seat.
            routing_distinct = copy.deepcopy(routing_acct)
            routing_distinct["group_members"]["Claude and GPT models"].append("acct-agy-2")
            snap_distinct = copy.deepcopy(snap_same_acct)
            snap_distinct["accounts"].append(
                _account("acct-agy-2", lane="agy", family="anthropic", group="Claude and GPT models", state="enough"),
            )
            state_ok, cfg_ok, _, _, _ = self._setup_two_seat_state(
                routing=routing_distinct,
                lanes=lanes_acct,
                snapshot=snap_distinct,
                writer_family="xai",
                writer_model="grok-4.7",
                primary_family="google",
                primary_model="gemini-2.5-pro",
                primary_lane="agy-local",
                primary_agent="agy",
                primary_account="acct-agy-1",
            )
            ok_code, ok_rows, ok_err = self._route_cli(state_ok, cfg_ok, "task-1-rev-blind_secondary", snap_distinct)
            self.assertEqual((ok_code, ok_rows[0].get("routed")), (0, True), (ok_rows, ok_err))
            self.assertEqual(ok_rows[0]["decision"]["account"], "acct-agy-2")
            self.assertIs(ok_rows[0]["decision"].get("last_resort"), True)

        # 3. Last_resort candidate's own account is exhausted.
        with self.subTest("last_resort_account_exhausted"):
            routing, lanes, snapshot = self._background_bundle(claude_state="exhausted")
            state_r0, cfg_r0, _, _, _ = self._setup_two_seat_state(
                routing=_strip_last_resort_routing(routing),
                lanes=lanes,
                snapshot=snapshot,
            )
            state_lr, cfg_lr, _, _, _ = self._setup_two_seat_state(
                routing=routing,
                lanes=lanes,
                snapshot=snapshot,
            )
            r0_code, r0_rows, _ = self._route_cli(state_r0, cfg_r0, "task-1-rev-blind_secondary", snapshot)
            lr_code, lr_rows, _ = self._route_cli(state_lr, cfg_lr, "task-1-rev-blind_secondary", snapshot)
            self.assertEqual((lr_code, lr_rows[0]["routed"], lr_rows[0]["reason"]), (1, False, "no_legal_candidate"))
            self.assertEqual((lr_code, lr_rows), (r0_code, r0_rows))

    def _seed_blind_seat(
        self,
        state_dir: str,
        claim: dict,
        *,
        lane: str,
        agent: str,
        family: str,
        model: str,
        account: str,
        last_resort: bool = False,
        with_receipt: bool = True,
        with_submit: bool = False,
        commit: str | None = None,
    ) -> None:
        self._seed_primary_route_event(
            state_dir,
            claim,
            lane=lane,
            agent=agent,
            family=family,
            model=model,
            account=account,
            last_resort=last_resort,
        )
        if not (with_receipt or with_submit):
            return
        common = {
            "node": claim["node"],
            "attempt": claim["attempt"],
            "fence": claim["fence"],
            "placement": "local",
            "lane": lane,
            "family": family,
            "model": model,
            "account": account,
            "sample_ref": f"ctx_{claim['node']}_{claim['attempt']}",
        }
        submit_ev = {"type": "submit", "status": "submitted", "state": "submitted", **common}
        if commit is not None:
            submit_ev["commit"] = commit
        events = [submit_ev]
        if with_receipt:
            events.append({"type": "receipt", "status": "completed", "state": "completed", "exit_code": 0, **common})
        Ledger(state_dir).append_many(events)

    def _setup_security_seat_state(
        self,
        *,
        routing: dict,
        lanes: dict,
        writer_family: str = "openai",
        writer_model: str = "gpt-5.4",
        writer_lane: str = "codex-local",
        writer_account: str = "acct-codex-1",
        blind_seats: tuple[dict, ...] = (
            {"role": "blind_primary", "lane": "agy-local", "agent": "agy",
             "family": "google", "model": "gemini-2.5-pro", "account": "acct-agy-1"},
            {"role": "blind_secondary", "lane": "cursor-local", "agent": "cursor",
             "family": "xai", "model": "grok-4.7", "account": "acct-cursor-1"},
        ),
    ) -> tuple[str, Path]:
        state_dir, config_dir, ho_dir = self._new_case_dirs()
        self._write_configs(config_dir, routing=routing, lanes=lanes)
        self._seed_writer_done(
            state_dir, config_dir, ho_dir,
            writer_family=writer_family, writer_model=writer_model,
            writer_lane=writer_lane, writer_account=writer_account,
        )
        for seat in blind_seats:
            role = seat["role"]
            claim = self._intake_plan_claim_review(
                state_dir, config_dir, ho_dir,
                review_id=f"task-1-rev-{role}", role=role, writer_family=writer_family,
            )
            self._seed_blind_seat(state_dir, claim, **{k: v for k, v in seat.items() if k != "role"})
        self._intake_plan_claim_review(
            state_dir, config_dir, ho_dir,
            review_id="task-1-rev-security", role="security", writer_family=writer_family,
            legacy_security_claim=any(not seat.get("with_receipt", True) for seat in blind_seats),
        )
        return state_dir, config_dir

    def _assert_shared_security_route(self, code, rows, *, family="google"):
        self.assertEqual((code, rows[0]["routed"]), (0, True), rows)
        decision = rows[0]["decision"]
        self.assertEqual(decision["family"], family)
        self.assertNotIn("last_resort", decision)

    def _assert_same_route(self, lr_code, lr_rows, r0_code, r0_rows):
        self.assertEqual((lr_code, [self._normalize_cli_row(row) for row in lr_rows]),
                         (r0_code, [self._normalize_cli_row(row) for row in r0_rows]))

    def test_security_seat_last_resort_routes_and_passes_acceptance(self) -> None:
        """A & F: security seat takes last_resort once both blind receipts are in, and trio passes acceptance."""
        routing, lanes, snapshot = self._background_bundle()
        state_r0, cfg_r0 = self._setup_security_seat_state(
            routing=_strip_last_resort_routing(routing), lanes=lanes,
        )
        r0_code, r0_rows, _ = self._route_cli(state_r0, cfg_r0, "task-1-rev-security", snapshot)
        self._assert_shared_security_route(r0_code, r0_rows)

        state_dir, config_dir = self._setup_security_seat_state(routing=routing, lanes=lanes)
        code, rows, err = self._route_cli(state_dir, config_dir, "task-1-rev-security", snapshot)
        self.assertEqual((code, rows[0].get("routed"), rows[0].get("reason")), (0, True, None), (rows, err))
        decision = rows[0]["decision"]
        self.assertEqual(
            (decision["lane_id"], decision["family"], decision["model"], decision["account"]),
            ("claude-local", "anthropic", "claude-sonnet-4-6", "acct-claude-1"),
        )
        self.assertIs(decision.get("last_resort"), True)
        self.assertEqual(decision["excluded"], [
            {"cand": "agy-local/gemini-2.5-pro", "reason": "writer_family"},
            *r0_rows[0]["decision"]["excluded"],
            {"cand": "cursor-local/grok-4.7", "reason": "writer_family"},
        ])
        ledger = Ledger(state_dir)
        events = ledger.read_events()
        route_ev = next(
            ev for ev in reversed(events)
            if ev.get("type") == "route" and ev.get("node") == "task-1-rev-security"
        )
        self.assertIs(json.loads(route_ev["review_plan"]).get("last_resort"), True)

        families = {
            "task-1-rev-blind_primary": "google",
            "task-1-rev-blind_secondary": "xai",
            "task-1-rev-security": decision["family"],
        }
        self.assertEqual(len(set(families.values())), 3)
        self.assertNotIn("openai", families.values())
        scheduler = cli._scheduler_for(events, ledger)
        reports = {rid: {"verdict": "approve"} for rid in families}
        self.assertIsNone(
            accept_policy._high_risk_review_error(
                events, scheduler, reports, families,
                node="task-1-impl", repo=REPO, base=BASE_SHA, tip="c" * 40, diff="d" * 64,
                writer_family="openai",
            )
        )

    def test_security_seat_ordinary_candidate_wins_without_last_resort(self) -> None:
        """B: when the ordinary anthropic seat is live, security takes it without last_resort."""
        routing, lanes, snapshot = self._background_bundle()
        for acct in snapshot["accounts"]:
            if acct["group"] == "Claude and GPT models":
                acct["state"] = "enough"
                acct["windows"] = {"5h": 80, "7d": 80}
        state_r0, cfg_r0 = self._setup_security_seat_state(
            routing=_strip_last_resort_routing(routing), lanes=lanes,
        )
        r0_code, r0_rows, _ = self._route_cli(state_r0, cfg_r0, "task-1-rev-security", snapshot)
        state_lr, cfg_lr = self._setup_security_seat_state(routing=routing, lanes=lanes)
        lr_code, lr_rows, lr_err = self._route_cli(state_lr, cfg_lr, "task-1-rev-security", snapshot)
        self.assertEqual((lr_code, lr_rows[0]["routed"]), (0, True), (lr_rows, lr_err))
        decision = lr_rows[0]["decision"]
        self.assertEqual((decision["lane_id"], decision["family"]), ("agy-local", "anthropic"))
        self.assertNotIn("last_resort", decision)
        self.assertEqual(
            (lr_code, [self._normalize_cli_row(r) for r in lr_rows]),
            (r0_code, [self._normalize_cli_row(r) for r in r0_rows]),
        )

    def test_security_seat_blocks_last_resort_on_missing_receipt_or_blind_last_resort(self) -> None:
        """C & D: missing blind receipt or a blind seat on last_resort keeps security equal to R0."""
        cases = (
            ("route_only_no_receipt", "exhausted", {"with_receipt": False, "with_submit": False}),
            ("submit_only_no_receipt", "exhausted", {"with_receipt": False, "with_submit": True}),
            ("blind_used_last_resort", "enough", {"last_resort": True}),
        )
        for label, cursor_state, extra in cases:
            with self.subTest(label):
                routing, lanes, snapshot = self._background_bundle(cursor_state=cursor_state)
                blind = (
                    {"role": "blind_primary", "lane": "agy-local", "agent": "agy",
                     "family": "google", "model": "gemini-2.5-pro", "account": "acct-agy-1"},
                    {"role": "blind_secondary", "lane": "cursor-local", "agent": "cursor",
                     "family": "xai", "model": "grok-4.7", "account": "acct-cursor-1", **extra},
                )
                state_r0, cfg_r0 = self._setup_security_seat_state(
                    routing=_strip_last_resort_routing(routing), lanes=lanes, blind_seats=blind,
                )
                state_lr, cfg_lr = self._setup_security_seat_state(
                    routing=routing, lanes=lanes, blind_seats=blind,
                )
                r0_code, r0_rows, _ = self._route_cli(state_r0, cfg_r0, "task-1-rev-security", snapshot)
                lr_code, lr_rows, _ = self._route_cli(state_lr, cfg_lr, "task-1-rev-security", snapshot)
                if label == "blind_used_last_resort":
                    self._assert_shared_security_route(lr_code, lr_rows)
                else:
                    self.assertEqual((lr_code, lr_rows[0]["routed"], lr_rows[0]["reason"]), (1, False, "blind_reviews_pending"))
                self._assert_same_route(lr_code, lr_rows, r0_code, r0_rows)

    def test_security_seat_last_resort_enforces_family_and_blind_account_exclusions(self) -> None:
        """E & G: prefer a new family, excluding the writer and blind accounts on last resort."""
        # 1. Writer family is anthropic (same exhaustion picture as A).
        with self.subTest("writer_family_anthropic"):
            routing, lanes, snapshot = self._background_bundle()
            state_r0, cfg_r0 = self._setup_security_seat_state(
                routing=_strip_last_resort_routing(routing), lanes=lanes,
                writer_family="anthropic", writer_model="claude-opus-4-6",
                writer_lane="agy-local", writer_account="acct-agy-1",
            )
            state_lr, cfg_lr = self._setup_security_seat_state(
                routing=routing, lanes=lanes,
                writer_family="anthropic", writer_model="claude-opus-4-6",
                writer_lane="agy-local", writer_account="acct-agy-1",
            )
            r0_code, r0_rows, _ = self._route_cli(state_r0, cfg_r0, "task-1-rev-security", snapshot)
            lr_code, lr_rows, _ = self._route_cli(state_lr, cfg_lr, "task-1-rev-security", snapshot)
            self._assert_shared_security_route(lr_code, lr_rows)
            self._assert_same_route(lr_code, lr_rows, r0_code, r0_rows)

        # 2. Prefer unused xai, then ordinary google, then a distinct last-resort account.
        for cursor_state in ("exhausted", "enough"):
            with self.subTest(blind_family_anthropic=cursor_state):
                routing, lanes, snapshot = self._background_bundle(cursor_state=cursor_state)
                blind = (
                    {"role": "blind_primary", "lane": "agy-local", "agent": "agy",
                     "family": "google", "model": "gemini-2.5-pro", "account": "acct-agy-1"},
                    {"role": "blind_secondary", "lane": "agy-local", "agent": "agy",
                     "family": "anthropic", "model": "claude-opus-4-6", "account": "acct-agy-2"},
                )
                state_r0, cfg_r0 = self._setup_security_seat_state(
                    routing=_strip_last_resort_routing(routing), lanes=lanes, blind_seats=blind,
                )
                state_lr, cfg_lr = self._setup_security_seat_state(
                    routing=routing, lanes=lanes, blind_seats=blind,
                )
                r0_code, r0_rows, _ = self._route_cli(state_r0, cfg_r0, "task-1-rev-security", snapshot)
                lr_code, lr_rows, _ = self._route_cli(state_lr, cfg_lr, "task-1-rev-security", snapshot)
                if cursor_state == "exhausted":
                    self._assert_shared_security_route(lr_code, lr_rows)
                    for account in snapshot["accounts"]:
                        if account["family"] == "google":
                            account.update(state="exhausted", windows={"5h": 0, "7d": 0})
                    code, rows, _ = self._route_cli(state_lr, cfg_lr, "task-1-rev-security", snapshot)
                    self.assertEqual((code, rows[0]["routed"]), (0, True))
                    decision = rows[0]["decision"]
                    self.assertEqual((decision["family"], decision["last_resort"]), ("anthropic", True))
                    self.assertNotIn(decision["account"], {seat["account"] for seat in blind})
                else:
                    self.assertEqual((lr_code, lr_rows[0]["routed"]), (0, True))
                    self.assertEqual(lr_rows[0]["decision"]["family"], "xai")
                self._assert_same_route(lr_code, lr_rows, r0_code, r0_rows)

        # 3. Last-resort seat reuses an account from a returned blind review (with distinct-account control).
        with self.subTest("blind_account_excluded"):
            routing, lanes, snapshot = self._background_bundle()
            routing["ratings"] = [
                r for r in routing["ratings"] if r["id"] not in ("review-agy-claude", "review-claude-lr")
            ]
            routing["ratings"].append(
                _rating(
                    "review-agy-claude-lr", task_type="review", agent="agy", family="anthropic",
                    group="Claude and GPT models", model="claude-opus-4-6", priority=3, last_resort=True,
                )
            )
            for acct in snapshot["accounts"]:
                if acct["group"] == "Claude and GPT models":
                    acct["state"] = "enough"
                    acct["windows"] = {"5h": 80, "7d": 80}
            state_r0, cfg_r0 = self._setup_security_seat_state(
                routing=_strip_last_resort_routing(routing), lanes=lanes,
            )
            state_lr, cfg_lr = self._setup_security_seat_state(routing=routing, lanes=lanes)
            r0_code, r0_rows, _ = self._route_cli(state_r0, cfg_r0, "task-1-rev-security", snapshot)
            lr_code, lr_rows, _ = self._route_cli(state_lr, cfg_lr, "task-1-rev-security", snapshot)
            self._assert_shared_security_route(lr_code, lr_rows)
            self._assert_same_route(lr_code, lr_rows, r0_code, r0_rows)

            routing_ok = copy.deepcopy(routing)
            routing_ok["group_members"]["Claude and GPT models"].append("acct-agy-2")
            snap_ok = copy.deepcopy(snapshot)
            snap_ok["accounts"].append(
                _account("acct-agy-2", lane="agy", family="anthropic", group="Claude and GPT models", state="enough"),
            )
            state_ok, cfg_ok = self._setup_security_seat_state(routing=routing_ok, lanes=lanes)
            ok_code, ok_rows, ok_err = self._route_cli(state_ok, cfg_ok, "task-1-rev-security", snap_ok)
            self.assertEqual((ok_code, ok_rows[0].get("routed")), (0, True), (ok_rows, ok_err))
            self.assertEqual(ok_rows[0]["decision"]["account"], "acct-agy-2")
            self.assertIs(ok_rows[0]["decision"].get("last_resort"), True)

    def _rework_to_attempt_2(
        self,
        state_dir: str,
        config_dir: Path,
        *,
        impl_id: str = "task-1-impl",
        reject_reason: str = "verify_failed",
        writer_family: str = "openai",
        writer_model: str = "gpt-5.4",
        writer_lane: str = "codex-local",
        writer_account: str = "acct-codex-1",
        commit: str | None = None,
    ) -> dict:
        ledger = Ledger(state_dir)
        w1 = next(
            ev for ev in reversed(ledger.read_events())
            if ev.get("type") == "claim" and ev.get("node") == impl_id
        )
        ledger.append({
            "type": "reject", "node": impl_id, "attempt": w1["attempt"],
            "fence": w1["fence"], "reason": reject_reason, "timestamp": 1765361000.0,
        })
        code, rows, err = self._invoke(
            state_dir, config_dir, "next", extra_env={"WORKRO_NEXT_NODE": impl_id},
        )
        self.assertEqual((code, rows[0].get("node")), (0, impl_id), (rows, err))
        claim2 = rows[0]
        self.assertEqual(claim2["attempt"], 2)
        common = {
            "node": impl_id, "attempt": claim2["attempt"], "fence": claim2["fence"],
            "family": writer_family, "model": writer_model, "account": writer_account,
            "lane": writer_lane, "placement": "local",
        }
        receipt_ev = {"type": "receipt", "status": "completed", "state": "completed", "exit_code": 0, "sample_ref": f"ctx_{impl_id}_2", **common}
        if commit is not None:
            receipt_ev["commit"] = commit
        ledger.append_many([
            {"type": "route", "agent": "codex", "effort": "high", "single_legal_candidate": True, "reason": "routed", **common},
            {"type": "submit", "status": "submitted", "state": "submitted", "sample_ref": f"ctx_{impl_id}_2", **common},
            receipt_ev,
        ])
        return claim2

    def _seed_rev1_and_rework(
        self,
        routing: dict,
        lanes: dict,
        *,
        reject_reason: str = "verify_failed",
        rev1_commit: str | None = None,
        rev2_commit: str | None = None,
    ) -> tuple[str, Path, Path]:
        state_dir, config_dir, ho_dir = self._new_case_dirs()
        self._write_configs(config_dir, routing=routing, lanes=lanes)
        self._seed_writer_done(
            state_dir, config_dir, ho_dir,
            writer_family="openai", writer_model="gpt-5.4",
            writer_lane="codex-local", writer_account="acct-codex-1",
            commit=rev1_commit,
        )
        for rid, role, lane, agent, fam, model, acct in (
            ("task-1-rev-blind_primary", "blind_primary", "agy-local", "agy", "google", "gemini-2.5-pro", "acct-agy-1"),
            ("task-1-rev-blind_secondary", "blind_secondary", "cursor-local", "cursor", "xai", "grok-4.7", "acct-cursor-1"),
        ):
            claim = self._intake_plan_claim_review(
                state_dir, config_dir, ho_dir, review_id=rid, role=role, writer_family="openai",
            )
            self._seed_blind_seat(
                state_dir, claim, lane=lane, agent=agent, family=fam, model=model, account=acct, commit=rev1_commit,
            )
        self._rework_to_attempt_2(state_dir, config_dir, reject_reason=reject_reason, commit=rev2_commit)
        return state_dir, config_dir, ho_dir

    def test_verify_retry_keeps_prior_blind_sibling_exclusions(self):
        routing, lanes, snapshot = self._background_bundle()
        state, config, handovers = self._seed_rev1_and_rework(_strip_last_resort_routing(routing), lanes)
        target = "task-1-rev-attempt-2-blind_primary"
        self._intake_plan_claim_review(state, config, handovers, review_id=target,
                                       role="blind_primary", writer_family="openai")
        code, rows, _ = self._route_cli(state, config, target, snapshot)
        self.assertEqual((code, rows[0].get("reason")), (1, "no_legal_candidate"))
        self.assertEqual(sum(row["reason"] == "writer_family" for row in rows[0]["excluded"]), 2)

        state_new, config_new, handovers_new = self._seed_rev1_and_rework(
            _strip_last_resort_routing(routing), lanes, rev1_commit="1" * 40, rev2_commit="2" * 40,
        )
        self._intake_plan_claim_review(state_new, config_new, handovers_new, review_id=target,
                                       role="blind_primary", writer_family="openai")
        code_new, rows_new, err_new = self._route_cli(state_new, config_new, target, snapshot)
        self.assertEqual((code_new, rows_new[0].get("routed")), (0, True), (rows_new, err_new))
        self.assertEqual(rows_new[0]["decision"]["family"], "google")
        self.assertEqual(rows_new[0]["decision"]["second_reviewer"]["family"], "xai")

    def test_extra_writer_retry_preserves_shared_high_risk_reviews(self):
        for reason in ("verify_failed", "review_rework"):
            with self.subTest(reason=reason):
                self._check_extra_writer_retry(reason)

    def _check_extra_writer_retry(self, reason):
        state, config, handovers = self._new_case_dirs()
        routing, lanes, snapshot = self._background_bundle()
        self._write_configs(config, routing=routing, lanes=lanes)
        split = [impl_node(risk, [f"src/{risk}.py"], risk=risk, plan_sha=PLAN_SHA) for risk in ("high", "normal")]
        for role in ("blind_primary", "blind_secondary", "security"):
            deps = ["high"] if role == "blind_secondary" else ["high", "normal"]
            split.append(dict(review_node(role, deps, risk="high", review_of="high"), review_role=role))
        path = handovers / "split.json"
        path.write_text(json.dumps({
            "item_ref": "split", "repo": REPO, "acceptance": ["checks pass"], "risk_tier": "high",
            "handed_at": HANDED_AT, "kind": "implement", "data_level": "local_only", "draft_split": split,
        }), encoding="utf-8")
        self.assertEqual(self._invoke(state, config, "intake-handover", str(path))[0], 0)
        self.assertEqual(self._invoke(state, config, "plan", "split")[0], 0)
        ledger = Ledger(state)

        def claim(node):
            code, rows, err = self._invoke(state, config, "next", extra_env={"WORKRO_NEXT_NODE": node})
            self.assertEqual((code, rows[0].get("node")), (0, node), (rows, err))
            return rows[0]["fence"]

        fences = {}
        for item in split:
            node = item["id"]
            fences[node] = claim(node)
            if item["type"] == "review":
                code, rows, err = self._route_cli(state, config, node, snapshot)
                self.assertEqual(code, 0, (rows, err))
                decision = rows[0]["decision"]
                actual = {key: decision[key] for key in ("family", "model", "account")}
                self.assertEqual(decision.get("last_resort", False), node == "security")
            else:
                actual = {"family": "openai", "model": "gpt-5.4"}
            common = {"node": node, "sample_ref": f"ctx_{node}", "fence": fences[node], **actual}
            ledger.append_many([submit_event(**common), receipt_event(**common)])

        ledger.append({"type": "reject", "node": "blind_secondary", "reason": "invalid_verdict",
                       "attempt": 1, "fence": fences["blind_secondary"]})
        claim("blind_secondary")
        self._rework_to_attempt_2(state, config, impl_id="normal", reject_reason=reason)
        code, rows, err = self._route_cli(state, config, "blind_secondary", snapshot)
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0]["decision"]["family"], "xai")
        _, _, exhausted = self._background_bundle(cursor_state="exhausted")
        code, rows, _ = self._route_cli(state, config, "blind_secondary", exhausted)
        self.assertEqual((code, rows[0].get("reason")), (1, "no_legal_candidate"))

    def test_security_seat_rework_ignores_rev1_and_allows_rev2_blind_receipts(self) -> None:
        """A & B: rev-2 security seat ignores rev-1 blind receipts (last_resort, family, account) and uses rev-2 receipts."""
        for reject_reason in ("verify_failed", "review_rework"):
            with self.subTest(reject_reason=reject_reason):
                routing, lanes, snapshot = self._background_bundle()
                state_dir, config_dir, ho_dir = self._seed_rev1_and_rework(routing, lanes, reject_reason=reject_reason)
                self._intake_plan_claim_review(
                    state_dir, config_dir, ho_dir,
                    review_id="task-1-rev-attempt-2-security", role="security", writer_family="openai",
                    legacy_security_claim=True,
                )

                # A: old receipts cannot enable routing, regardless of ordinary capacity.
                snap_exhausted = copy.deepcopy(snapshot)
                for acct in snap_exhausted["accounts"]:
                    if acct["lane"] != "claude":
                        acct["state"], acct["windows"] = "exhausted", {"5h": 0, "7d": 0}
                code_a, rows_a, _ = self._route_cli(state_dir, config_dir, "task-1-rev-attempt-2-security", snap_exhausted)
                self.assertEqual((code_a, rows_a[0]["routed"], rows_a[0]["reason"]), (1, False, "blind_reviews_pending"))
                self.assertEqual(rows_a[0]["excluded"], [{"cand": "openai", "reason": "blind_reviews_pending"}])
                self.assertEqual(self._route_cli(state_dir, config_dir, "task-1-rev-attempt-2-security", snapshot)[:2],
                                 (code_a, rows_a))

                # Once the current receipts arrive, both old families are eligible again.
                for role, family, model in (("blind_primary", "anthropic", "claude-sonnet-4-6"),
                                            ("blind_secondary", "cursor", "composer-1")):
                    claim = self._intake_plan_claim_review(
                        state_dir, config_dir, ho_dir, review_id=f"task-1-rev-attempt-2-{role}",
                        role=role, writer_family="openai",
                    )
                    self._seed_blind_seat(state_dir, claim, lane="fixture", agent="fixture", family=family,
                                          model=model, account=role, last_resort=role == "blind_primary")
                code_a, rows_a, _ = self._route_cli(state_dir, config_dir, "task-1-rev-attempt-2-security", snap_exhausted)
                self.assertEqual((code_a, rows_a[0]["routed"], rows_a[0]["reason"]), (1, False, "no_legal_candidate"))
                self.assertIn({"cand": "agy-local/gemini-2.5-pro/acct-agy-1", "reason": "capacity_exhausted"}, rows_a[0]["excluded"])
                self.assertIn({"cand": "cursor-local/grok-4.7/acct-cursor-1", "reason": "capacity_exhausted"}, rows_a[0]["excluded"])

                # A2: old blind family (google) and old blind account (acct-agy-1) are still routable on rev-2 security.
                code_ord, rows_ord, err_ord = self._route_cli(state_dir, config_dir, "task-1-rev-attempt-2-security", snapshot)
                self.assertEqual((code_ord, rows_ord[0].get("routed")), (0, True), (rows_ord, err_ord))
                self.assertEqual((rows_ord[0]["decision"]["family"], rows_ord[0]["decision"]["account"]), ("google", "acct-agy-1"))
                self.assertNotIn("last_resort", rows_ord[0]["decision"])

                # B: both rev-2 blind receipts return (without last_resort) -> rev-2 security gets last_resort,
                # and rev-1's old account (acct-agy-1) is not excluded from last_resort either.
                routing_b = copy.deepcopy(routing)
                routing_b["ratings"] = [
                    r for r in routing_b["ratings"] if r["id"] not in ("review-agy-claude", "review-claude-lr")
                ] + [_rating("review-agy-claude-lr", task_type="review", agent="agy", family="anthropic",
                             group="Claude and GPT models", model="claude-opus-4-6", priority=3, last_resort=True)]
                routing_b["group_members"]["Gemini Models"].append("acct-agy-2")
                state_b, cfg_b, ho_b = self._seed_rev1_and_rework(routing_b, lanes, reject_reason=reject_reason)
                for rid, role, lane, agent, fam, model, acct in (
                    ("task-1-rev-attempt-2-blind_primary", "blind_primary", "agy-local", "agy", "google", "gemini-2.5-pro", "acct-agy-2"),
                    ("task-1-rev-attempt-2-blind_secondary", "blind_secondary", "cursor-local", "cursor", "xai", "grok-4.7", "acct-cursor-1"),
                ):
                    claim = self._intake_plan_claim_review(
                        state_b, cfg_b, ho_b, review_id=rid, role=role, writer_family="openai",
                    )
                    self._seed_blind_seat(state_b, claim, lane=lane, agent=agent, family=fam, model=model, account=acct)
                self._intake_plan_claim_review(
                    state_b, cfg_b, ho_b,
                    review_id="task-1-rev-attempt-2-security", role="security", writer_family="openai",
                )
                snap_b = copy.deepcopy(snapshot)
                for acct in snap_b["accounts"]:
                    if acct["group"] == "Claude and GPT models":
                        acct["state"], acct["windows"] = "enough", {"5h": 80, "7d": 80}
                snap_b["accounts"].append(
                    _account("acct-agy-2", lane="agy", family="google", group="Gemini Models", state="enough"),
                )
                code_b, rows_b, err_b = self._route_cli(state_b, cfg_b, "task-1-rev-attempt-2-security", snap_b)
                self.assertEqual((code_b, rows_b[0].get("routed")), (0, True), (rows_b, err_b))
                self.assertEqual(rows_b[0]["decision"]["account"], "acct-agy-1")
                self.assertIs(rows_b[0]["decision"].get("last_resort"), True)

    def test_rerouted_blind_seat_defers_security_family_while_alternatives_exist(self) -> None:
        """Blind re-read prefers another family over sharing security's when lineage holds a routed security seat."""
        routing, lanes, base_snapshot = self._background_bundle(include_normal_openai=True)
        routing["group_members"]["Claude and GPT models"] = ["acct-agy-1", "acct-agy-2"]

        def fresh_retry_state(cursor_state: str) -> tuple[str, Path, str, dict]:
            snapshot = copy.deepcopy(base_snapshot)
            for acct in snapshot["accounts"]:
                if acct["group"] == "Claude and GPT models":
                    acct["state"] = "enough"
                    acct["windows"] = {"5h": 80, "7d": 80}
                if acct["lane"] == "cursor":
                    acct["state"] = cursor_state
                    acct["windows"] = {"5h": 80, "7d": 80} if cursor_state == "enough" else {"5h": 0, "7d": 0}
            snapshot["accounts"].append(
                _account("acct-agy-2", lane="agy", family="anthropic", group="Claude and GPT models", state="enough"),
            )
            state_dir, config_dir, ho_dir = self._new_case_dirs()
            self._write_configs(config_dir, routing=routing, lanes=lanes)
            self._seed_writer_done(
                state_dir, config_dir, ho_dir,
                writer_family="openai", writer_model="gpt-5.4",
                writer_lane="codex-local", writer_account="acct-codex-1",
            )
            p1 = self._intake_plan_claim_review(
                state_dir, config_dir, ho_dir,
                review_id="task-1-rev-blind_primary", role="blind_primary", writer_family="openai",
            )
            self._seed_blind_seat(
                state_dir, p1, lane="agy-local", agent="agy",
                family="google", model="gemini-2.5-pro", account="acct-agy-1",
            )
            s1 = self._intake_plan_claim_review(
                state_dir, config_dir, ho_dir,
                review_id="task-1-rev-blind_secondary", role="blind_secondary", writer_family="openai",
            )
            self._seed_blind_seat(
                state_dir, s1, lane="cursor-local", agent="cursor",
                family="xai", model="grok-4.7", account="acct-cursor-1",
            )
            sec = self._intake_plan_claim_review(
                state_dir, config_dir, ho_dir,
                review_id="task-1-rev-security", role="security", writer_family="openai",
            )
            self._seed_blind_seat(
                state_dir, sec, lane="agy-local", agent="agy",
                family="anthropic", model="claude-opus-4-6", account="acct-agy-2",
            )
            Ledger(state_dir).append({
                "type": "reject", "node": s1["node"], "reason": "invalid_verdict",
                "attempt": s1["attempt"], "fence": s1["fence"], "timestamp": 1765360965.0,
            })
            retry_id = "task-1-rev-blind_secondary-verdict-retry"
            self._intake_plan_claim_review(
                state_dir, config_dir, ho_dir,
                review_id=retry_id, role="blind_secondary", writer_family="openai",
            )
            return state_dir, config_dir, retry_id, snapshot

        with self.subTest(cursor_enough=True):
            state_dir, config_dir, retry_id, snapshot = fresh_retry_state("enough")
            code, rows, err = self._route_cli(state_dir, config_dir, retry_id, snapshot)
            self.assertEqual((code, rows[0].get("routed")), (0, True), (rows, err))
            self.assertEqual(rows[0]["decision"]["family"], "xai")

        with self.subTest(cursor_exhausted=True):
            state_dir, config_dir, retry_id, snapshot = fresh_retry_state("exhausted")
            code, rows, err = self._route_cli(state_dir, config_dir, retry_id, snapshot)
            self.assertEqual((code, rows[0].get("routed")), (0, True), (rows, err))
            self.assertEqual(rows[0]["decision"]["family"], "anthropic")

    def test_rerouted_blind_seat_respects_security_last_resort_only_on_same_attempt(self) -> None:
        """C & D: current security last_resort blocks a rerouted blind seat; ordinary or earlier-attempt security does not."""
        for sec_last_resort in (True, False):
            with self.subTest(sec_last_resort=sec_last_resort):
                routing, lanes, snapshot = self._background_bundle(cursor_state="exhausted")
                state_dir, config_dir, ho_dir = self._new_case_dirs()
                self._write_configs(config_dir, routing=routing, lanes=lanes)
                self._seed_writer_done(
                    state_dir, config_dir, ho_dir,
                    writer_family="openai", writer_model="gpt-5.4",
                    writer_lane="codex-local", writer_account="acct-codex-1",
                )
                p1 = self._intake_plan_claim_review(
                    state_dir, config_dir, ho_dir,
                    review_id="task-1-rev-blind_primary", role="blind_primary", writer_family="openai",
                )
                self._seed_blind_seat(
                    state_dir, p1, lane="agy-local", agent="agy",
                    family="google", model="gemini-2.5-pro", account="acct-agy-1",
                )
                s1 = self._intake_plan_claim_review(
                    state_dir, config_dir, ho_dir,
                    review_id="task-1-rev-blind_secondary", role="blind_secondary", writer_family="openai",
                )
                self._seed_blind_seat(
                    state_dir, s1, lane="cursor-local", agent="cursor",
                    family="xai", model="grok-4.7", account="acct-cursor-1",
                )
                sec = self._intake_plan_claim_review(
                    state_dir, config_dir, ho_dir,
                    review_id="task-1-rev-security", role="security", writer_family="openai",
                )
                self._seed_blind_seat(
                    state_dir, sec,
                    lane="claude-local" if sec_last_resort else "agy-local",
                    agent="claude" if sec_last_resort else "agy",
                    family="anthropic",
                    model="claude-sonnet-4-6" if sec_last_resort else "claude-opus-4-6",
                    account="acct-claude-1" if sec_last_resort else "acct-agy-2",
                    last_resort=sec_last_resort,
                )
                Ledger(state_dir).append({
                    "type": "reject", "node": s1["node"], "reason": "invalid_verdict",
                    "attempt": s1["attempt"], "fence": s1["fence"], "timestamp": 1765360960.0,
                })
                retry_id = "task-1-rev-blind_secondary-verdict-retry"
                self._intake_plan_claim_review(
                    state_dir, config_dir, ho_dir,
                    review_id=retry_id, role="blind_secondary", writer_family="openai",
                )
                code, rows, err = self._route_cli(state_dir, config_dir, retry_id, snapshot)
                if sec_last_resort:
                    self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, "no_legal_candidate"))
                else:
                    self.assertEqual((code, rows[0].get("routed")), (0, True), (rows, err))
                    self.assertEqual(rows[0]["decision"]["lane_id"], "claude-local")
                    self.assertIs(rows[0]["decision"].get("last_resort"), True)

        # Earlier-attempt security last_resort does not block revision 2's blind seat.
        routing, lanes, snapshot = self._background_bundle()
        state_dir, config_dir, ho_dir = self._new_case_dirs()
        self._write_configs(config_dir, routing=routing, lanes=lanes)
        self._seed_writer_done(
            state_dir, config_dir, ho_dir,
            writer_family="google", writer_model="gemini-2.5-pro",
            writer_lane="agy-local", writer_account="acct-agy-1",
        )
        sec1 = self._intake_plan_claim_review(
            state_dir, config_dir, ho_dir,
            review_id="task-1-rev-security", role="security", writer_family="google",
            legacy_security_claim=True,
        )
        self._seed_blind_seat(
            state_dir, sec1, lane="claude-local", agent="claude",
            family="anthropic", model="claude-sonnet-4-6", account="acct-claude-1", last_resort=True,
        )
        self._rework_to_attempt_2(
            state_dir, config_dir, reject_reason="verify_failed",
            writer_family="google", writer_model="gemini-2.5-pro",
            writer_lane="agy-local", writer_account="acct-agy-1",
        )
        p2 = self._intake_plan_claim_review(
            state_dir, config_dir, ho_dir,
            review_id="task-1-rev-attempt-2-blind_primary", role="blind_primary", writer_family="google",
        )
        self._seed_primary_route_event(state_dir, p2)
        s2_id = "task-1-rev-attempt-2-blind_secondary"
        self._intake_plan_claim_review(
            state_dir, config_dir, ho_dir,
            review_id=s2_id, role="blind_secondary", writer_family="google",
        )
        code2, rows2, err2 = self._route_cli(state_dir, config_dir, s2_id, snapshot)
        self.assertEqual((code2, rows2[0].get("routed")), (0, True), (rows2, err2))
        self.assertIs(rows2[0]["decision"].get("last_resort"), True)

    def _cap_bundle(self, *, cap_kind: str, ordinary_state: str = "enough") -> tuple[dict, dict, dict, dict]:
        if cap_kind == "lane":
            routing, lanes, snapshot = self._background_bundle()
            routing["group_members"]["Claude and GPT models"] = ["acct-agy-2"]
            snapshot["accounts"] = [
                a for a in snapshot["accounts"] if a["group"] != "Claude and GPT models"
            ] + [
                _account("acct-agy-2", lane="agy", family="anthropic",
                         group="Claude and GPT models", state=ordinary_state),
            ]
            limits = {
                "freshness_s": {"value": 600, "source": "fixture"},
                "local_workers": {"value": [2, 3], "source": "fixture"},
                "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}},
                "max_inflight_dispatches_by_lane": {"value": {"agy-local": 1}},
                "external_procs": {"value": 12, "source": "fixture"},
            }
            return routing, lanes, snapshot, limits
        # Plane cap: ordinary anthropic seat on cloud (claude-cloud), last_resort anthropic seat on local (agy-local).
        routing, lanes, snapshot = self._background_bundle()
        routing["ratings"] = [
            r for r in routing["ratings"] if r["id"] not in ("review-agy-claude", "review-claude-lr")
        ] + [
            _rating("review-claude-cloud", task_type="review", agent="claude", family="anthropic",
                    group="anthropic", model="claude-opus-4-6", priority=1, last_resort=False),
            _rating("review-agy-claude-lr", task_type="review", agent="agy", family="anthropic",
                    group="Claude and GPT models", model="claude-sonnet-4-6", priority=3, last_resort=True),
        ]
        lanes["lanes"] = [l for l in lanes["lanes"] if l["id"] != "claude-local"] + [
            {**_local_lane("claude-cloud", agent="claude", priority=2), "placement": "claude_cloud"},
        ]
        routing["group_members"]["Claude and GPT models"] = ["acct-agy-2"]
        snapshot["accounts"] = [
            a for a in snapshot["accounts"] if a["group"] not in ("anthropic", "Claude and GPT models")
        ] + [
            _account("acct-claude-1", lane="claude", family="anthropic", group="anthropic", state=ordinary_state),
            _account("acct-agy-2", lane="agy", family="anthropic", group="Claude and GPT models", state="enough"),
        ]
        limits = {
            "freshness_s": {"value": 600, "source": "fixture"},
            "local_workers": {"value": [2, 3], "source": "fixture"},
            "plane_caps": {"value": {"cloud": 1, "remote": 3, "vm": 3, "local": 3}},
            "external_procs": {"value": 12, "source": "fixture"},
        }
        return routing, lanes, snapshot, limits

    def _setup_cap_seat(self, *, seat: str, cap_kind: str, routing: dict, lanes: dict, limits: dict) -> tuple[str, Path, str]:
        state_dir, config_dir, ho_dir = self._new_case_dirs()
        self._write_configs(config_dir, routing=routing, lanes=lanes, limits=limits)
        data_level = "normal" if cap_kind == "plane" else "local_only"
        if seat == "security":
            self._seed_writer_done(
                state_dir, config_dir, ho_dir, data_level=data_level,
                writer_family="openai", writer_model="gpt-5.4",
                writer_lane="codex-local", writer_account="acct-codex-1",
            )
            p1 = self._intake_plan_claim_review(
                state_dir, config_dir, ho_dir, data_level=data_level,
                review_id="task-1-rev-blind_primary", role="blind_primary", writer_family="openai",
            )
            self._seed_blind_seat(
                state_dir, p1, lane="agy-local", agent="agy",
                family="google", model="gemini-2.5-pro", account="acct-agy-1",
            )
            s1 = self._intake_plan_claim_review(
                state_dir, config_dir, ho_dir, data_level=data_level,
                review_id="task-1-rev-blind_secondary", role="blind_secondary", writer_family="openai",
            )
            self._seed_blind_seat(
                state_dir, s1, lane="cursor-local", agent="cursor",
                family="xai", model="grok-4.7", account="acct-cursor-1",
            )
            target = "task-1-rev-security"
            self._intake_plan_claim_review(
                state_dir, config_dir, ho_dir, data_level=data_level,
                review_id=target, role="security", writer_family="openai",
            )
        else:
            self._seed_writer_done(state_dir, config_dir, ho_dir, data_level=data_level)
            p1 = self._intake_plan_claim_review(
                state_dir, config_dir, ho_dir, data_level=data_level,
                review_id="task-1-rev-blind_primary", role="blind_primary", writer_family="google",
            )
            if seat == "single_blind":
                self._seed_primary_route_event(state_dir, p1)
                target = "task-1-rev-blind_secondary"
                self._intake_plan_claim_review(
                    state_dir, config_dir, ho_dir, data_level=data_level,
                    review_id=target, role="blind_secondary", writer_family="google",
                )
            else:
                target = "task-1-rev-blind_primary"
        inflight_ev = {
            "type": "submit", "node": "other-inflight", "attempt": 1, "fence": 99,
            "status": "submitted", "state": "submitted", "sample_ref": "ctx_other_cap",
            "placement": "local" if cap_kind == "lane" else "claude_cloud",
            "lane": "agy-local" if cap_kind == "lane" else "other-cloud-lane",
        }
        Ledger(state_dir).append(inflight_ev)
        return state_dir, config_dir, target

    def test_capped_ordinary_candidate_holds_pair_even_with_one_ordinary_family(self):
        for cap_kind, capped_lane in (("lane", "agy-local"), ("plane", "claude-cloud")):
            with self.subTest(cap_kind=cap_kind):
                routing, lanes, snapshot, limits = self._cap_bundle(cap_kind=cap_kind)
                for rating in routing["ratings"]:
                    if rating["task_type"] == "review":
                        rating["last_resort"] = rating["family"] == "xai"
                state, config, target = self._setup_cap_seat(
                    seat="pair", cap_kind=cap_kind, routing=_strip_last_resort_routing(routing), lanes=lanes, limits=limits,
                )
                code, rows, _ = self._route_cli(state, config, target, snapshot)
                self.assertEqual((code, rows[0].get("reason")), (1, "two_reviewer_families_unavailable"))
                self._write_configs(config, routing=routing, lanes=lanes, limits=limits)
                self.assertEqual(self._route_cli(state, config, target, snapshot)[:2], (code, rows))
                Ledger(state).append(receipt_event("other-inflight", "ctx_other_cap", fence=99))
                code, rows, err = self._route_cli(state, config, target, snapshot)
                self.assertEqual(code, 0, (rows, err))
                self.assertEqual(rows[0]["decision"]["lane_id"], capped_lane)

    def test_inflight_caps_hold_back_last_resort_unless_ordinary_otherwise_refused(self) -> None:
        """E, F, G: lane and plane caps hold back last_resort for pair, single blind, and security; lifted cap takes ordinary; exhausted ordinary takes last_resort."""
        for cap_kind in ("lane", "plane"):
            ordinary_lane = "agy-local" if cap_kind == "lane" else "claude-cloud"
            lr_lane = "claude-local" if cap_kind == "lane" else "agy-local"
            cap_reason = "lane_inflight_cap" if cap_kind == "lane" else "plane_inflight_cap"
            for seat in ("pair", "single_blind", "security"):
                with self.subTest(cap_kind=cap_kind, seat=seat):
                    # E: ordinary seat only capped -> matches R0 in reason and excluded rows.
                    routing, lanes, snapshot, limits = self._cap_bundle(cap_kind=cap_kind, ordinary_state="enough")
                    sd_r0, cfg_r0, target = self._setup_cap_seat(
                        seat=seat, cap_kind=cap_kind,
                        routing=_strip_last_resort_routing(routing), lanes=lanes, limits=limits,
                    )
                    sd_lr, cfg_lr, _ = self._setup_cap_seat(
                        seat=seat, cap_kind=cap_kind, routing=routing, lanes=lanes, limits=limits,
                    )
                    r0_code, r0_rows, _ = self._route_cli(sd_r0, cfg_r0, target, snapshot)
                    lr_code, lr_rows, _ = self._route_cli(sd_lr, cfg_lr, target, snapshot)
                    if seat == "security":
                        self._assert_shared_security_route(lr_code, lr_rows, family="xai" if cap_kind == "lane" else "google")
                        self._assert_same_route(lr_code, lr_rows, r0_code, r0_rows)
                        excluded = lr_rows[0]["decision"]["excluded"]
                    else:
                        expected_reason = "two_reviewer_families_unavailable" if seat == "pair" else "no_legal_candidate"
                        self.assertEqual((lr_code, lr_rows[0]["routed"], lr_rows[0]["reason"]), (1, False, expected_reason))
                        self.assertEqual((lr_code, lr_rows), (r0_code, r0_rows))
                        excluded = lr_rows[0]["excluded"]
                    self.assertTrue(any(row.get("reason") == cap_reason for row in excluded))

                    # F: once the cap is no longer reached, the ordinary seat is taken.
                    Ledger(sd_lr).append({
                        "type": "receipt", "node": "other-inflight", "attempt": 1, "fence": 99,
                        "status": "completed", "state": "completed", "exit_code": 0, "sample_ref": "ctx_other_cap",
                    })
                    ok_code, ok_rows, ok_err = self._route_cli(sd_lr, cfg_lr, target, snapshot)
                    self.assertEqual((ok_code, ok_rows[0].get("routed")), (0, True), (ok_rows, ok_err))
                    dec = ok_rows[0]["decision"]
                    chosen_lanes = {dec["lane_id"]}
                    if isinstance(dec.get("second_reviewer"), dict):
                        chosen_lanes.add(dec["second_reviewer"]["lane_id"])
                    self.assertIn(ordinary_lane, chosen_lanes)
                    self.assertNotIn("last_resort", dec)

                    # G: ordinary seat at cap AND account exhausted -> last_resort seat is given.
                    routing_g, lanes_g, snap_g, limits_g = self._cap_bundle(cap_kind=cap_kind, ordinary_state="exhausted")
                    sd_g, cfg_g, target_g = self._setup_cap_seat(
                        seat=seat, cap_kind=cap_kind, routing=routing_g, lanes=lanes_g, limits=limits_g,
                    )
                    g_code, g_rows, g_err = self._route_cli(sd_g, cfg_g, target_g, snap_g)
                    self.assertEqual((g_code, g_rows[0].get("routed")), (0, True), (g_rows, g_err))
                    g_dec = g_rows[0]["decision"]
                    if seat == "pair":
                        self.assertEqual(g_dec["second_reviewer"]["lane_id"], lr_lane)
                    else:
                        self.assertEqual(g_dec["lane_id"], lr_lane)
                        self.assertIs(g_dec.get("last_resort"), True)


if __name__ == "__main__":
    unittest.main()
