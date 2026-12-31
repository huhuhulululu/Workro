"""Tests for the canonical model-lineage table and reader parity.

Covers all five acceptance criteria for the canonical model-lineage table:
1. Parity across accept, exec_local, and scheduler route exclusion
   (test_lineage_reader_drift)
2. Unknown model blocks review route with no ledger append
   (test_route_unknown_model_appends_nothing)
3. Dual family labels on the same model count one writer family
   (test_dual_label_same_model_counts_one_family)
4. Pre-migration ledgers replay bit-identically
   (test_legacy_ledger_replay_unchanged)
5. Equal-length prefix tie in the code table returns None
   (test_lineage_equal_length_prefix_tie_returns_none)
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timezone
from io import StringIO
from unittest.mock import patch

from tests import config_test_dir
from tests.replay_helpers import load_replay_fixture
from workro import accept, cli, exec_local, route, scheduler
from workro.exec_local import ExecLocalError, LANE_IMPLEMENT, validate_dispatch
from workro.ledger import Ledger
from workro.scheduler import (
    DEFAULT_CANDIDATE_FAMILIES,
    GraphError,
    Scheduler,
    generate_review_nodes,
    resolve_review_exclusion,
)

FIXTURE_CLI_DIR = Path(__file__).resolve().parent / "fixtures" / "cli"
BASE_SHA = "a" * 40
PLAN_SHA = "b" * 64


def _make_node(
    node_id: str,
    *,
    typ: str = "implement",
    files=None,
    deps=None,
    risk: str = "normal",
    **extra,
):
    node = {
        "id": node_id,
        "graph": "g-lineage",
        "owned_files": list(files) if files is not None else (["src/a.py"] if typ == "implement" else []),
        "hard_deps": list(deps) if deps is not None else [],
        "soft_order": [],
        "type": typ,
        "risk": risk,
        "stack_depth": 0,
        "mainline": "goal-lineage",
        "stages": [{"name": "build", "placement_constraint": "any"}],
        "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
        "size": {"estimate_lines": 50, "budget_lines": 100, "reuses": ["lineage-reuse"]},
        "repo": "example/lineage-repo",
        "source": (
            {"plan_sha256": PLAN_SHA, "approval": "appr-lineage"}
            if typ == "implement"
            else {"plan_sha256": None, "approval": None}
        ),
    }
    node.update(extra)
    return node


def _make_dispatch(**overrides):
    rec = {
        "node_id": "n-lineage-1",
        "task_id": "task-lineage-1",
        "attempt_id": 1,
        "lane": LANE_IMPLEMENT,
        "agent": "cursor",
        "model": "gpt-5.4",
        "effort": "high",
        "account_handle": "acct-a1",
        "target_repo_key": "example/lineage-repo",
        "base_sha": BASE_SHA,
        "owned_files": ["src/app.py"],
        "spec_text": "Implement lineage check.",
    }
    rec.update(overrides)
    return rec


class ModelLineageTests(unittest.TestCase):
    def test_agy_unknown_model_omitted_family_defaults_to_google(self) -> None:
        dispatch = _make_dispatch(agent="agy", model="unknown-model")
        self.assertNotIn("family", dispatch)
        self.assertEqual(
            validate_dispatch(dispatch, allowed_models_by_agent={"agy": ("unknown-model",)}).family,
            "google",
        )

    def test_non_bundle_reviewer_cannot_relabel_writer_model(self) -> None:
        case = load_replay_fixture("R1")
        node = case["node"]
        node["writer"]["actual_family"] = "openai"
        self.assertIsNot(node.get("bundle_assign"), True)
        case["config"]["routing"]["ratings"][0]["family"] = "cursor"
        for account in case["snapshot"]["accounts"]:
            if account["lane"] == "codex":
                account["family"] = "cursor"

        result = route.route(node, case["config"], case["snapshot"], case["now"])
        self.assertIn({"cand": "codex-local/gpt-5.4/acct-a5", "reason": "writer_family"}, result["excluded"])
        self.assertEqual(result.get("model"), "grok-4")

    def test_non_bundle_review_excludes_verified_writer_model_family(self) -> None:
        for writer_models in ({"model": "gpt-5.4"}, {"model": "composer-2", "served_model": "gpt-5.4"}):
            with self.subTest(writer_models=writer_models):
                case = load_replay_fixture("R1")
                node = case["node"]
                del node["writer"]["actual_family"]
                node["writer"].update(writer_models)

                result = route.route(node, case["config"], case["snapshot"], case["now"])

                self.assertEqual(result.get("family"), "xai", result)
                self.assertIn({"cand": "codex-local/gpt-5.4", "reason": "writer_family"}, result["excluded"])

    def test_unverified_review_excludes_model_and_gateway_families(self) -> None:
        for field in ("model", "served_model"):
            with self.subTest(field=field):
                case = load_replay_fixture("R1")
                case["node"]["writer"] = {"group": "xai", "verified": False, field: "gpt-5.4"}

                result = route.route(case["node"], case["config"], case["snapshot"], case["now"])

                self.assertEqual(result["family"], "google", result)
                self.assertIn({"cand": "codex-local/gpt-5.4", "reason": "writer_family"}, result["excluded"])
                self.assertIn({"cand": "grok-local/grok-4", "reason": "writer_family"}, result["excluded"])

    def test_direct_review_blocks_unknown_writer_model(self) -> None:
        for verified in (True, False):
            for model in (None, "", "mystery-model-v9"):
                for field in ("model", "served_model"):
                    with self.subTest(verified=verified, field=field, model=model):
                        case = load_replay_fixture("R1")
                        writer = case["node"]["writer"]
                        writer.update(actual_family="xai", group="xai", verified=verified)
                        if field == "served_model":
                            writer["model"] = "grok-4"
                        writer[field] = model

                        result = route.route(case["node"], case["config"], case["snapshot"], case["now"])

                        self.assertIsNone(result["placement"], result)
                        self.assertEqual(result["reason"], "unknown_writer_family", result)

    def test_direct_review_blocks_contradictory_writer_family_like_scheduler(self) -> None:
        for family in ("anthropic", "unknown", "cursor"):
            for verified in (True, False):
                with self.subTest(family=family, verified=verified):
                    case = load_replay_fixture("R1")
                    node = case["node"]
                    node["writer"].update(actual_family=family, group="xai", model="gpt-5.4")
                    expected = resolve_review_exclusion(node, {node["id"]: node})
                    self.assertEqual(expected["reason"], "contradictory_writer_family")
                    node["writer"]["verified"] = verified

                    result = route.route(node, case["config"], case["snapshot"], case["now"])

                    self.assertIsNone(result["placement"], result)
                    self.assertEqual(result["reason"], expected["reason"], result)

    def test_direct_review_rejects_invalid_review_excluded_families(self) -> None:
        case = load_replay_fixture("R1")
        for excluded in (None, "openai", {"openai": True}, ["OpenAI"], ["unknown"], [False]):
            with self.subTest(excluded=excluded):
                result = route.route(
                    case["node"], case["config"], case["snapshot"], case["now"],
                    review_excluded_families=excluded,
                )

                self.assertIsNone(result["placement"], result)
                self.assertEqual(result["reason"], "invalid_review_excluded_families", result)

    def test_direct_review_rejects_invalid_writer_families_and_required_count(self) -> None:
        case = load_replay_fixture("R1")
        node = case["node"]
        writer = node["writer"]
        for extra, reason in (
            ({"actual_families": None}, "writer_group_unknown"),
            ({"actual_families": []}, "writer_group_unknown"),
            ({"actual_families": "openai"}, "writer_group_unknown"),
            ({"actual_families": [["openai"]]}, "writer_group_unknown"),
            ({"actual_families": ["openai"], "actual_family": "bogus"}, "writer_group_unknown"),
            ({"actual_families": ["google"], "actual_family": "openai"}, "contradictory_writer_family"),
            ({"actual_families": ["google"], "actual_family": None, "served_model": "gpt-5.4"},
             "contradictory_writer_family"),
        ):
            with self.subTest(extra=extra):
                node["writer"] = {**writer, **extra}
                result = route.route(node, case["config"], case["snapshot"], case["now"])
                self.assertEqual((result["placement"], result["reason"]), (None, reason))
        node["writer"] = writer
        for count in (0, 3, "2", 2.0, True, []):
            with self.subTest(count=count):
                result = route.route(node, case["config"], case["snapshot"], case["now"],
                                     required_reviewer_families=count)
                self.assertEqual((result["placement"], result["reason"]), (None, "invalid_required_reviewer_families"))

    def test_review_exclusions_do_not_bypass_explicit_writer_validation(self) -> None:
        case = load_replay_fixture("R1")
        case["node"]["writer"]["model"] = "mystery-model-v9"

        result = route.route(
            case["node"], case["config"], case["snapshot"], case["now"],
            review_excluded_families={"google"},
        )

        self.assertIsNone(result["placement"], result)
        self.assertEqual(result["reason"], "unknown_writer_family", result)

    def test_unverified_writer_cannot_claim_family_for_null_model(self) -> None:
        review = _make_node("review", typ="review", deps=["writer"])
        for field in ("route", "actual"):
            with self.subTest(field=field):
                writer = _make_node("writer", **{field: {"model": None, "family": "openai", "group": "known"}})
                result = resolve_review_exclusion(
                    review, {"review": review, "writer": writer}, gateway_groups={"known": ["openai"]},
                )
                self.assertTrue(result["blocked"])
                self.assertEqual(result["reason"], "unknown_writer_family")

    def test_lineage_reader_drift(self) -> None:
        """All three readers agree on every table row and crossed cursor/gpt-5.4; agy miss keeps compat set."""
        model_lineage = importlib.import_module("workro.model_lineage")

        self.assertFalse(hasattr(accept, "_MODEL_PREFIX_TO_FAMILY"))
        self.assertFalse(hasattr(scheduler, "_AGENT_TO_FAMILY"))
        self.assertIs(accept.infer_family_from_model, model_lineage.infer_family_from_model)
        self.assertTrue(model_lineage.PREFIX_TO_FAMILY)

        all_agents = ("codex", "grok", "cursor", "claude", "agy")

        for prefix, expected_family in model_lineage.PREFIX_TO_FAMILY:
            sample_model = f"{prefix}sample"
            with self.subTest(prefix=prefix, model=sample_model):
                self.assertEqual(model_lineage.infer_family_from_model(sample_model), expected_family)
                self.assertEqual(accept.infer_family_from_model(sample_model), expected_family)

                for agent in all_agents:
                    self.assertEqual(exec_local._infer_family(agent, sample_model), expected_family)
                    self.assertEqual(
                        exec_local._compatible_families(agent, sample_model),
                        frozenset({expected_family}),
                    )

                sentinel_group_fam = "xai" if expected_family != "xai" else "google"
                writer = _make_node(
                    "w1",
                    route={"agent": "cursor", "model": sample_model, "group": "gw-probe"},
                )
                review = _make_node("r1", typ="review", deps=["w1"])
                excl = resolve_review_exclusion(
                    review,
                    {"w1": writer, "r1": review},
                    gateway_groups={"gw-probe": [sentinel_group_fam]},
                    candidate_families=DEFAULT_CANDIDATE_FAMILIES,
                )
                self.assertFalse(excl["blocked"])
                self.assertEqual(
                    excl["excluded"] - {sentinel_group_fam},
                    frozenset({expected_family}),
                )

        # Crossed case (a): agent cursor + model gpt-5.4 -> all three return openai.
        self.assertEqual(model_lineage.infer_family_from_model("gpt-5.4"), "openai")
        self.assertEqual(accept.infer_family_from_model("gpt-5.4"), "openai")
        self.assertEqual(exec_local._infer_family("cursor", "gpt-5.4"), "openai")
        self.assertEqual(exec_local._compatible_families("cursor", "gpt-5.4"), frozenset({"openai"}))

        w_cross = _make_node("w-cross", route={"agent": "cursor", "model": "gpt-5.4", "group": "gw-probe"})
        r_cross = _make_node("r-cross", typ="review", deps=["w-cross"])
        excl_cross = resolve_review_exclusion(
            r_cross,
            {"w-cross": w_cross, "r-cross": r_cross},
            gateway_groups={"gw-probe": ["xai"]},
            candidate_families=DEFAULT_CANDIDATE_FAMILIES,
        )
        self.assertFalse(excl_cross["blocked"])
        self.assertEqual(excl_cross["excluded"] - {"xai"}, frozenset({"openai"}))

        allowed_models = {"cursor": ("gpt-5.4",), "agy": ("unknown-model",)}
        ok_cursor = validate_dispatch(
            _make_dispatch(agent="cursor", model="gpt-5.4"),
            allowed_models_by_agent=allowed_models,
        )
        self.assertEqual(ok_cursor.family, "openai")
        with self.assertRaises(ExecLocalError) as ctx_contra:
            validate_dispatch(
                _make_dispatch(agent="cursor", model="gpt-5.4", family="cursor"),
                allowed_models_by_agent=allowed_models,
            )
        self.assertEqual(ctx_contra.exception.code, "contradictory_family")

        # Crossed case (b): two-family agent agy + unknown-model -> lookup None, compat set stays {google, anthropic}.
        self.assertIsNone(model_lineage.infer_family_from_model("unknown-model"))
        self.assertIsNone(accept.infer_family_from_model("unknown-model"))
        self.assertEqual(
            exec_local._compatible_families("agy", "unknown-model"),
            frozenset({"google", "anthropic"}),
        )
        ok_agy = validate_dispatch(
            _make_dispatch(agent="agy", model="unknown-model", family="google"),
            allowed_models_by_agent=allowed_models,
        )
        self.assertEqual(ok_agy.family, "google")
        with self.assertRaises(ExecLocalError) as ctx_agy_bad:
            validate_dispatch(
                _make_dispatch(agent="agy", model="unknown-model", family="openai"),
                allowed_models_by_agent=allowed_models,
            )
        self.assertEqual(ctx_agy_bad.exception.code, "contradictory_family")

        # Unknown agent still raises invalid_agent.
        with self.assertRaises(ExecLocalError) as ctx_bad_agent:
            exec_local._compatible_families("bogus-agent", "gpt-5.4")
        self.assertEqual(ctx_bad_agent.exception.code, "invalid_agent")

        # Normalization: exact alias on full string; basename retry scans prefixes only (no alias step).
        self.assertEqual(model_lineage.infer_family_from_model("  OpenAI  "), "openai")
        self.assertEqual(model_lineage.infer_family_from_model("openrouter/gpt-5.4"), "openai")
        self.assertIsNone(model_lineage.infer_family_from_model("openrouter/openai"))
        self.assertIsNone(model_lineage.infer_family_from_model(""))
        self.assertIsNone(model_lineage.infer_family_from_model(None))

    def test_route_unknown_model_appends_nothing(self) -> None:
        """Model absent from table blocks review exclusion and CLI route with zero ledger events appended."""
        # 1. Direct route exclusion: unverified writer with unknown route.model blocks even with known gateway group.
        w_unknown = _make_node(
            "w1",
            route={"agent": "codex", "model": "mystery-model-v9", "group": "gw-known"},
        )
        r_unknown = _make_node("r1", typ="review", deps=["w1"])
        excl = resolve_review_exclusion(
            r_unknown,
            {"w1": w_unknown, "r1": r_unknown},
            gateway_groups={"gw-known": ["openai"]},
            candidate_families=DEFAULT_CANDIDATE_FAMILIES,
        )
        self.assertTrue(excl["blocked"])
        self.assertEqual(excl["eligible"], frozenset())

        w_unknown_labeled = _make_node(
            "w1",
            route={"agent": "codex", "model": "mystery-model-v9", "family": "openai", "group": "gw-known"},
        )
        excl_labeled = resolve_review_exclusion(
            r_unknown,
            {"w1": w_unknown_labeled, "r1": r_unknown},
            gateway_groups={"gw-known": ["openai"]},
            candidate_families=DEFAULT_CANDIDATE_FAMILIES,
        )
        self.assertTrue(excl_labeled["blocked"])
        self.assertEqual(excl_labeled["eligible"], frozenset())

        # 2. End-to-end CLI `workro route`: completed writer with unknown model blocks review route and appends nothing.
        with config_test_dir() as cfg_dir:
            state_dir = os.path.join(cfg_dir, "state")
            handover_path = os.path.join(cfg_dir, "handover.json")
            handover_obj = {
                "item_ref": "item-unk-1",
                "repo": "example/lineage-repo",
                "acceptance": ["checks pass"],
                "data_level": "normal",
                "risk_tier": "small",
                "handed_at": "2026-12-09T10:00:00Z",
                "kind": "implement",
                "source": {"plan_sha256": PLAN_SHA, "approval": "appr-lineage"},
                "draft_split": [
                    {
                        "id": "impl-1",
                        "type": "implement",
                        "risk": "small",
                        "hard_deps": [],
                        "owned_files": ["src/a.py"],
                        "source": {"plan_sha256": PLAN_SHA, "approval": "appr-lineage"},
                        "data": {},
                    },
                    {
                        "id": "rev-1",
                        "type": "review",
                        "risk": "small",
                        "hard_deps": ["impl-1"],
                        "owned_files": [],
                        "data": {},
                    },
                ],
            }
            with open(handover_path, "w", encoding="utf-8") as fh:
                json.dump(handover_obj, fh)

            def _invoke(*argv):
                out, err = StringIO(), StringIO()
                with patch("sys.stdout", out), patch("sys.stderr", err):
                    rc = cli.main(["--state-dir", state_dir, *argv])
                rows = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
                return rc, rows, err.getvalue()

            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": cfg_dir}):
                self.assertEqual(_invoke("intake-handover", handover_path)[0], 0)
                self.assertEqual(_invoke("plan", "item-unk-1")[0], 0)

                ledger = Ledger(state_dir)
                did = "ctx_unk_writer_1"
                ledger.append_many([
                    {
                        "type": "claim",
                        "node": "impl-1",
                        "graph": "item-unk-1",
                        "node_type": "implement",
                        "attempt": 1,
                        "fence": 1,
                        "timestamp": 100.0,
                        "lease_until": 700.0,
                        "status": "claimed",
                    },
                    {
                        "type": "submit",
                        "node": "impl-1",
                        "graph": "item-unk-1",
                        "node_type": "implement",
                        "attempt": 1,
                        "fence": 1,
                        "timestamp": 101.0,
                        "placement": "local_orca_worker",
                        "agent": "codex",
                        "model": "mystery-model-v9",
                        "family": "openai",
                        "state": "submitted",
                        "status": "submitted",
                        "sample_ref": did,
                    },
                    {
                        "type": "receipt",
                        "node": "impl-1",
                        "graph": "item-unk-1",
                        "node_type": "implement",
                        "attempt": 1,
                        "fence": 1,
                        "timestamp": 102.0,
                        "placement": "local_orca_worker",
                        "agent": "codex",
                        "model": "mystery-model-v9",
                        "family": "openai",
                        "state": "completed",
                        "status": "completed",
                        "exit_code": 0,
                        "sample_ref": did,
                    },
                    {
                        "type": "claim",
                        "node": "rev-1",
                        "graph": "item-unk-1",
                        "node_type": "review",
                        "attempt": 1,
                        "fence": 2,
                        "timestamp": 103.0,
                        "lease_until": 703.0,
                        "status": "claimed",
                    },
                ])

                before_events = ledger.read_events()
                config_fixture = json.loads((FIXTURE_CLI_DIR / "config.json").read_text(encoding="utf-8"))
                snapshot_fixture = json.loads((FIXTURE_CLI_DIR / "snapshot.json").read_text(encoding="utf-8"))
                snapshot_fixture["taken_at"] = datetime.now(timezone.utc).isoformat()

                with patch("workro.cli.load_config", return_value=config_fixture), \
                        patch("workro.cli.keyallow.make_key_allow_provider", return_value=lambda _accts: snapshot_fixture["key_allow"]), \
                        patch("workro.cli.readings.snapshot", return_value=snapshot_fixture):
                    rc, rows, _ = _invoke("route", "rev-1")

                self.assertEqual(rc, 1)
                self.assertEqual(len(rows), 1)
                self.assertFalse(rows[0]["routed"])
                self.assertEqual(rows[0]["reason"], "unknown_writer_family")
                self.assertEqual(ledger.read_events(), before_events)

        # 3. Accept also refuses unknown models.
        _, _, rev_reason, _ = accept._validate_strict_model_identity(
            {"requested": "mystery-model-v9", "served": "mystery-model-v9", "swapped": False}
        )
        self.assertEqual(rev_reason, "unknown_reviewer_family")
        with tempfile.TemporaryDirectory() as d:
            _, _, wa_reason, _ = accept._resolve_trusted_writer_actual_family(
                ledger=Ledger(d),
                node="w1",
                repo="example/lineage-repo",
                writer_actual={"family": "openai", "served_model": "mystery-model-v9"},
                writer_family=None,
            )
            self.assertEqual(wa_reason, "missing_writer_actual_identity")

    def test_dual_label_same_model_counts_one_family(self) -> None:
        """Two ratings for the same model with different family labels never count two writer families."""
        # Case A: two routes for the same model (codex/gpt-5.4 + cursor/gpt-5.4) without conflicting claims -> 1 family.
        w1 = _make_node(
            "w1",
            files=["src/a.py"],
            route={"agent": "codex", "model": "gpt-5.4", "group": "gw-openai"},
        )
        w2 = _make_node(
            "w2",
            files=["src/b.py"],
            route={"agent": "cursor", "model": "gpt-5.4", "group": "gw-openai"},
        )
        r_same = _make_node("r1", typ="review", deps=["w1", "w2"])
        excl_same = resolve_review_exclusion(
            r_same,
            {"w1": w1, "w2": w2, "r1": r_same},
            gateway_groups={"gw-openai": ["openai"]},
            candidate_families=DEFAULT_CANDIDATE_FAMILIES,
        )
        self.assertFalse(excl_same["blocked"])
        self.assertEqual(excl_same["excluded"], frozenset({"openai"}))
        self.assertEqual(len(excl_same["excluded"]), 1)

        # Case B: two ratings, same model gpt-5.4, different family labels (openai vs cursor) -> mismatch rejected, not 2nd family.
        w_ok = _make_node(
            "w1",
            files=["src/a.py"],
            route={"agent": "codex", "model": "gpt-5.4", "family": "openai", "group": "gw-openai"},
        )
        w_mislabeled = _make_node(
            "w2",
            files=["src/b.py"],
            route={"agent": "cursor", "model": "gpt-5.4", "family": "cursor", "group": "gw-openai"},
        )
        r_dual = _make_node("r-dual", typ="review", deps=["w1", "w2"])
        excl_dual = resolve_review_exclusion(
            r_dual,
            {"w1": w_ok, "w2": w_mislabeled, "r-dual": r_dual},
            gateway_groups={"gw-openai": ["openai"]},
            candidate_families=DEFAULT_CANDIDATE_FAMILIES,
        )
        self.assertTrue(excl_dual["blocked"])
        self.assertEqual(excl_dual["reason"], "contradictory_writer_family")
        self.assertNotIn("cursor", excl_dual["excluded"])
        self.assertEqual(excl_dual["excluded"], frozenset({"openai"}))

        # Case C: exec-local launch manifest rejects the mismatched family label on the same model.
        allowed = {"codex": ("gpt-5.4",), "cursor": ("gpt-5.4",)}
        d_ok = validate_dispatch(
            _make_dispatch(agent="codex", model="gpt-5.4", family="openai"),
            allowed_models_by_agent=allowed,
        )
        self.assertEqual(d_ok.family, "openai")
        with self.assertRaises(ExecLocalError) as ctx:
            validate_dispatch(
                _make_dispatch(agent="cursor", model="gpt-5.4", family="cursor"),
                allowed_models_by_agent=allowed,
            )
        self.assertEqual(ctx.exception.code, "contradictory_family")

    def test_legacy_ledger_replay_unchanged(self) -> None:
        """Pure replay snapshot matches the 6cb26f8 baseline digest; live review entries block contradictory r-agy."""
        model_lineage = importlib.import_module("workro.model_lineage")
        self.assertFalse(hasattr(scheduler, "_AGENT_TO_FAMILY"))
        self.assertEqual(model_lineage.infer_family_from_model("gpt-5.4"), "openai")

        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            w_legacy = _make_node("w-legacy", files=["src/a.py"], feature="feat-legacy")
            w_model = _make_node("w-model", files=["src/b.py"], feature="feat-model")
            w_agy = _make_node("w-agy", files=["src/c.py"], feature="feat-agy")
            r_legacy = _make_node("r-legacy", typ="review", deps=["w-legacy"])
            r_model = _make_node("r-model", typ="review", deps=["w-model"])
            r_agy = _make_node("r-agy", typ="review", deps=["w-agy"])
            nodes = [w_legacy, w_model, w_agy, r_legacy, r_model, r_agy]

            # Seed a pre-migration ledger mixing legacy family-only submits and model+family submits.
            ledger.append_many([
                {
                    "type": "claim", "node": "w-legacy", "graph": "g-lineage", "node_type": "implement",
                    "attempt": 1, "fence": 1, "timestamp": 100.0, "lease_until": 700.0, "status": "claimed",
                },
                {
                    "type": "submit", "node": "w-legacy", "graph": "g-lineage", "node_type": "implement",
                    "attempt": 1, "fence": 1, "timestamp": 101.0, "state": "submitted", "status": "submitted",
                    "sample_ref": "ctx_legacy_1", "family": "openai",
                },
                {
                    "type": "receipt", "node": "w-legacy", "graph": "g-lineage", "node_type": "implement",
                    "attempt": 1, "fence": 1, "timestamp": 102.0, "state": "completed", "status": "completed",
                    "exit_code": 0, "sample_ref": "ctx_legacy_1", "family": "openai",
                },
                {
                    "type": "claim", "node": "w-model", "graph": "g-lineage", "node_type": "implement",
                    "attempt": 1, "fence": 2, "timestamp": 103.0, "lease_until": 703.0, "status": "claimed",
                },
                {
                    "type": "submit", "node": "w-model", "graph": "g-lineage", "node_type": "implement",
                    "attempt": 1, "fence": 2, "timestamp": 104.0, "state": "submitted", "status": "submitted",
                    "sample_ref": "ctx_model_2", "agent": "codex", "model": "gpt-5.4", "family": "openai",
                },
                {
                    "type": "receipt", "node": "w-model", "graph": "g-lineage", "node_type": "implement",
                    "attempt": 1, "fence": 2, "timestamp": 105.0, "state": "completed", "status": "completed",
                    "exit_code": 0, "sample_ref": "ctx_model_2", "agent": "codex", "model": "gpt-5.4", "family": "openai",
                },
                {
                    "type": "claim", "node": "w-agy", "graph": "g-lineage", "node_type": "implement",
                    "attempt": 1, "fence": 3, "timestamp": 106.0, "lease_until": 706.0, "status": "claimed",
                },
                {
                    "type": "submit", "node": "w-agy", "graph": "g-lineage", "node_type": "implement",
                    "attempt": 1, "fence": 3, "timestamp": 107.0, "state": "submitted", "status": "submitted",
                    "sample_ref": "ctx_agy_3", "agent": "cursor", "model": "gpt-5.4", "family": "cursor",
                },
                {
                    "type": "receipt", "node": "w-agy", "graph": "g-lineage", "node_type": "implement",
                    "attempt": 1, "fence": 3, "timestamp": 108.0, "state": "completed", "status": "completed",
                    "exit_code": 0, "sample_ref": "ctx_agy_3", "agent": "cursor", "model": "gpt-5.4", "family": "cursor",
                },
            ])

            ledger_bytes_before = Path(ledger.path).read_bytes()

            sched = Scheduler(nodes, Ledger(d), candidate_families=DEFAULT_CANDIDATE_FAMILIES)
            with sched.ledger.exclusive_lock():
                snapshot = sched._replay_locked()

            self.assertEqual(Path(ledger.path).read_bytes(), ledger_bytes_before)
            replay_json = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
            self.assertEqual(
                hashlib.sha256(replay_json.encode("utf-8")).hexdigest(),
                "1dae19e01c7327e33179b8915402a12e6ebc757b956b623c9b40d135e4257836",
            )

            # Live review entry points agree on blocking contradictory r-agy while keeping valid nodes ready.
            ready = sched.ready(now=110.0)
            blocked = sched.blocked_reviews(now=110.0)
            excl_agy = sched.review_exclusion("r-agy", now=110.0)
            by_id = {n["id"]: n for n in ready}
            self.assertEqual(set(by_id), {"r-legacy", "r-model"})
            self.assertEqual(by_id["r-legacy"]["exclude_families"], ["openai"])
            self.assertEqual(by_id["r-model"]["exclude_families"], ["openai"])
            self.assertEqual(blocked, {"r-agy": "contradictory_writer_family"})
            self.assertTrue(excl_agy["blocked"])
            self.assertEqual(excl_agy["reason"], "contradictory_writer_family")

            # Accept ledger receipt resolution also agrees bit-for-bit on pre-migration receipts.
            fam_model, mod_model, err_model, _ = accept._resolve_trusted_writer_actual_family(
                ledger=Ledger(d),
                node="w-model",
                repo="example/lineage-repo",
                writer_actual=None,
                writer_family=None,
            )
            self.assertIsNone(err_model)
            self.assertEqual((fam_model, mod_model), ("openai", "gpt-5.4"))

    def test_infer_family_routing_prefix_uses_tail_model(self) -> None:
        """Slash paths use the last segment when it names a model; vendor/model mismatch -> None."""
        model_lineage = importlib.import_module("workro.model_lineage")

        routing_ok = (
            ("cursor/gpt-6.2-sol", "openai"),
            ("cursor/claude-opus-5-5", "anthropic"),
            ("cursor/grok-4.7", "xai"),
            ("cursor/composer-2.5", "cursor"),
            ("gateway/pool/gpt-6.3-astra", "openai"),
            ("gateway/plan/gpt-6.3-astra", "openai"),
            ("cursor/unknown", "cursor"),
            ("openai/foo", "openai"),
        )
        for model_id, expected in routing_ok:
            with self.subTest(model=model_id):
                self.assertEqual(model_lineage.infer_family_from_model(model_id), expected)

        vendor_mismatch = (
            "google/claude-fable-5-2",
            "openai/gemini-4-neon",
            "anthropic/gpt-6.2-sol",
        )
        for model_id in vendor_mismatch:
            with self.subTest(model=model_id):
                self.assertIsNone(model_lineage.infer_family_from_model(model_id))

    def test_lineage_equal_length_prefix_tie_returns_none(self) -> None:
        """Equal-length conflicting prefix tie in PREFIX_TO_FAMILY returns None; longer prefix wins."""
        model_lineage = importlib.import_module("workro.model_lineage")

        # 1. Exact equal-length conflicting tie -> None across lookup, accept, and route exclusion.
        tie_table = (
            ("tie-", "openai"),
            ("tie-", "google"),
        )
        with patch.object(model_lineage, "PREFIX_TO_FAMILY", tie_table):
            self.assertIsNone(model_lineage.infer_family_from_model("tie-1"))
            self.assertIsNone(accept.infer_family_from_model("tie-1"))
            self.assertIsNone(model_lineage.infer_family_from_model("proxy/tie-1"))

            w_tie = _make_node("w-tie", route={"agent": "codex", "model": "tie-1", "group": "gw"})
            r_tie = _make_node("r-tie", typ="review", deps=["w-tie"])
            excl = resolve_review_exclusion(
                r_tie,
                {"w-tie": w_tie, "r-tie": r_tie},
                gateway_groups={"gw": ["openai"]},
                candidate_families=DEFAULT_CANDIDATE_FAMILIES,
            )
            self.assertTrue(excl["blocked"])
            self.assertEqual(excl["reason"], "unknown_writer_family")

        # 2. Case-insensitive equal-length tie -> None.
        case_tie_table = (
            ("Tie-", "openai"),
            ("tie-", "anthropic"),
        )
        with patch.object(model_lineage, "PREFIX_TO_FAMILY", case_tie_table):
            self.assertIsNone(model_lineage.infer_family_from_model("tie-2"))

        # 3. Equal-length tie on full string with '/' must NOT bypass ambiguity via basename retry.
        slash_tie_table = (
            ("vendor/", "openai"),
            ("vendor/", "google"),
            ("gpt-", "openai"),
        )
        with patch.object(model_lineage, "PREFIX_TO_FAMILY", slash_tie_table):
            self.assertIsNone(model_lineage.infer_family_from_model("vendor/gpt-5.4"))

        # 4. Strictly longer matching prefix wins over a shorter conflicting prefix.
        longer_wins_table = (
            ("gpt-", "openai"),
            ("gpt-5", "google"),
        )
        with patch.object(model_lineage, "PREFIX_TO_FAMILY", longer_wins_table):
            self.assertEqual(model_lineage.infer_family_from_model("gpt-5.4"), "google")
            self.assertEqual(model_lineage.infer_family_from_model("gpt-4o"), "openai")

        # 5. Equal-length duplicate with agreeing family returns that family.
        agreeing_table = (
            ("dup-", "openai"),
            ("dup-", "openai"),
        )
        with patch.object(model_lineage, "PREFIX_TO_FAMILY", agreeing_table):
            self.assertEqual(model_lineage.infer_family_from_model("dup-1"), "openai")

    def test_h1_submit_inferred_family_and_unknown_family_contradiction(self) -> None:
        """H1: submit(model=gpt-5.4) without family excludes openai; family='unknown'/'' contradicts."""
        # 1. Omitted family on submit uses inferred family from model instead of falling back to route.
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            w1 = _make_node("w1", route={"model": "gemini-2.5-pro", "group": "g-google"})
            r1 = _make_node("r1", typ="review", deps=["w1"])
            ledger.append_many([
                {
                    "type": "claim", "node": "w1", "graph": "g-lineage", "node_type": "implement",
                    "attempt": 1, "fence": 1, "timestamp": 100.0, "lease_until": 700.0, "status": "claimed",
                },
                {
                    "type": "submit", "node": "w1", "graph": "g-lineage", "node_type": "implement",
                    "attempt": 1, "fence": 1, "timestamp": 101.0, "state": "submitted", "status": "submitted",
                    "sample_ref": "ctx_h1_1", "model": "gpt-5.4",
                },
                {
                    "type": "receipt", "node": "w1", "graph": "g-lineage", "node_type": "implement",
                    "attempt": 1, "fence": 1, "timestamp": 102.0, "state": "completed", "status": "completed",
                    "exit_code": 0, "sample_ref": "ctx_h1_1", "model": "gpt-5.4",
                },
            ])
            sched = Scheduler(
                [w1, r1],
                ledger,
                gateway_groups={"g-google": ["google"]},
                candidate_families=DEFAULT_CANDIDATE_FAMILIES,
            )
            excl = sched.review_exclusion("r1", now=110.0)
            self.assertFalse(excl["blocked"])
            self.assertEqual(excl["excluded"], frozenset({"openai"}))
            self.assertNotIn("openai", excl["eligible"])
            ready = sched.ready(now=110.0)
            self.assertEqual([n["id"] for n in ready], ["r1"])
            self.assertEqual(ready[0]["exclude_families"], ["openai"])

        # 2. Explicit family="unknown" or "" on submit with known model must reach contradictory_writer_family.
        for bad_family in ("unknown", ""):
            with self.subTest(bad_family=bad_family), tempfile.TemporaryDirectory() as d:
                ledger = Ledger(d)
                w1 = _make_node("w1", route={"model": "gemini-2.5-pro", "group": "g-google"})
                r1 = _make_node("r1", typ="review", deps=["w1"])
                events = [
                    {
                        "type": "claim", "node": "w1", "graph": "g-lineage", "node_type": "implement",
                        "attempt": 1, "fence": 1, "timestamp": 100.0, "lease_until": 700.0, "status": "claimed",
                    },
                    {
                        "type": "submit", "node": "w1", "graph": "g-lineage", "node_type": "implement",
                        "attempt": 1, "fence": 1, "timestamp": 101.0, "state": "submitted", "status": "submitted",
                        "sample_ref": "ctx_h1_bad", "model": "gpt-5.4", "family": bad_family,
                    },
                    {
                        "type": "receipt", "node": "w1", "graph": "g-lineage", "node_type": "implement",
                        "attempt": 1, "fence": 1, "timestamp": 102.0, "state": "completed", "status": "completed",
                        "exit_code": 0, "sample_ref": "ctx_h1_bad", "model": "gpt-5.4",
                    },
                ]
                with open(ledger.path, "w", encoding="utf-8") as fh:
                    for ev in events:
                        fh.write(json.dumps(ev) + "\n")
                sched = Scheduler(
                    [w1, r1],
                    ledger,
                    gateway_groups={"g-google": ["google"]},
                    candidate_families=DEFAULT_CANDIDATE_FAMILIES,
                )
                excl = sched.review_exclusion("r1", now=110.0)
                self.assertTrue(excl["blocked"])
                self.assertEqual(excl["reason"], "contradictory_writer_family")
                self.assertEqual(sched.blocked_reviews(now=110.0), {"r1": "contradictory_writer_family"})

    def test_h2_all_live_review_entrypoints_verify_writer_models(self) -> None:
        """H2: ready, blocked_reviews, claim, claim_batch, review_exclusion, and workro next all verify writer models."""
        cases = (
            ("contradictory_cursor_gpt", {"agent": "cursor", "model": "gpt-5.4", "family": "cursor"}, "contradictory_writer_family"),
            ("unknown_model", {"agent": "codex", "model": "mystery-model-v9", "family": "openai"}, "unknown_writer_family"),
            ("null_model", {"agent": "codex", "model": None, "family": "openai"}, "unknown_writer_family"),
        )
        for label, extra, expected_reason in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as d:
                ledger = Ledger(d)
                w1 = _make_node("w1")
                r1 = _make_node("r1", typ="review", deps=["w1"])
                events = [
                    {
                        "type": "claim", "node": "w1", "graph": "g-lineage", "node_type": "implement",
                        "attempt": 1, "fence": 1, "timestamp": 100.0, "lease_until": 700.0, "status": "claimed",
                    },
                    {
                        "type": "submit", "node": "w1", "graph": "g-lineage", "node_type": "implement",
                        "attempt": 1, "fence": 1, "timestamp": 101.0, "state": "submitted", "status": "submitted",
                        "sample_ref": f"ctx_h2_{label}", **extra,
                    },
                    {
                        "type": "receipt", "node": "w1", "graph": "g-lineage", "node_type": "implement",
                        "attempt": 1, "fence": 1, "timestamp": 102.0, "state": "completed", "status": "completed",
                        "exit_code": 0, "sample_ref": f"ctx_h2_{label}",
                    },
                ]
                with open(ledger.path, "w", encoding="utf-8") as fh:
                    for ev in events:
                        fh.write(json.dumps(ev) + "\n")
                sched = Scheduler([w1, r1], ledger, candidate_families=DEFAULT_CANDIDATE_FAMILIES)
                with sched.ledger.exclusive_lock():
                    pure_snap = sched._replay_locked()
                self.assertEqual(pure_snap["actual_families"].get("w1"), extra["family"])

                excl = sched.review_exclusion("r1", now=110.0)
                self.assertTrue(excl["blocked"])
                self.assertEqual(excl["reason"], expected_reason)
                self.assertEqual(sched.ready(now=110.0), [])
                self.assertEqual(sched.blocked_reviews(now=110.0), {"r1": expected_reason})
                with self.assertRaises(GraphError) as ctx:
                    sched.claim("r1", now=110.0)
                self.assertEqual(ctx.exception.code, expected_reason)
                self.assertEqual(sched.claim_batch(now=110.0), [])

        # CLI `workro next` must not claim a review whose writer submit has a contradictory model.
        with config_test_dir() as cfg_dir:
            state_dir = os.path.join(cfg_dir, "state")
            handover_path = os.path.join(cfg_dir, "handover.json")
            handover_obj = {
                "item_ref": "item-h2-next",
                "repo": "example/lineage-repo",
                "acceptance": ["checks pass"],
                "data_level": "normal",
                "risk_tier": "small",
                "handed_at": "2026-12-09T10:00:00Z",
                "kind": "implement",
                "source": {"plan_sha256": PLAN_SHA, "approval": "appr-lineage"},
                "draft_split": [
                    {
                        "id": "impl-1",
                        "type": "implement",
                        "risk": "small",
                        "hard_deps": [],
                        "owned_files": ["src/a.py"],
                        "source": {"plan_sha256": PLAN_SHA, "approval": "appr-lineage"},
                        "data": {},
                    },
                    {
                        "id": "rev-1",
                        "type": "review",
                        "risk": "small",
                        "hard_deps": ["impl-1"],
                        "owned_files": [],
                        "data": {},
                    },
                ],
            }
            with open(handover_path, "w", encoding="utf-8") as fh:
                json.dump(handover_obj, fh)

            def _invoke(*argv):
                out, err = StringIO(), StringIO()
                with patch("sys.stdout", out), patch("sys.stderr", err):
                    rc = cli.main(["--state-dir", state_dir, *argv])
                rows = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
                return rc, rows, err.getvalue()

            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": cfg_dir}):
                self.assertEqual(_invoke("intake-handover", handover_path)[0], 0)
                self.assertEqual(_invoke("plan", "item-h2-next")[0], 0)
                ledger = Ledger(state_dir)
                ledger.append_many([
                    {
                        "type": "claim", "node": "impl-1", "graph": "item-h2-next", "node_type": "implement",
                        "attempt": 1, "fence": 1, "timestamp": 100.0, "lease_until": 700.0, "status": "claimed",
                    },
                    {
                        "type": "submit", "node": "impl-1", "graph": "item-h2-next", "node_type": "implement",
                        "attempt": 1, "fence": 1, "timestamp": 101.0, "placement": "local_orca_worker",
                        "agent": "cursor", "model": "gpt-5.4", "family": "cursor",
                        "state": "submitted", "status": "submitted", "sample_ref": "ctx_h2_cli",
                    },
                    {
                        "type": "receipt", "node": "impl-1", "graph": "item-h2-next", "node_type": "implement",
                        "attempt": 1, "fence": 1, "timestamp": 102.0, "placement": "local_orca_worker",
                        "agent": "cursor", "model": "gpt-5.4", "family": "cursor",
                        "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": "ctx_h2_cli",
                    },
                ])
                before_events = ledger.read_events()
                rc, rows, _ = _invoke("next")
                self.assertEqual(rc, 0)
                self.assertEqual(rows, [{"claimable": False, "message": "nothing claimable"}])
                self.assertEqual(ledger.read_events(), before_events)

    def test_h3_high_risk_blind_sibling_verifies_lineage_and_fails_closed(self) -> None:
        """H3: high-risk blind sibling with contradictory/unknown model blocks rev-w1-blind-2 fail-closed."""
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            nodes = generate_review_nodes([_make_node("w1", risk="high")])
            ledger.append_many([
                {
                    "type": "claim", "node": "w1", "graph": "g-lineage", "node_type": "implement",
                    "attempt": 1, "fence": 1, "timestamp": 100.0, "lease_until": 700.0, "status": "claimed",
                },
                {
                    "type": "submit", "node": "w1", "graph": "g-lineage", "node_type": "implement",
                    "attempt": 1, "fence": 1, "timestamp": 101.0, "state": "submitted", "status": "submitted",
                    "sample_ref": "ctx_h3_w1", "agent": "claude", "model": "claude-sonnet-4-6", "family": "anthropic",
                },
                {
                    "type": "receipt", "node": "w1", "graph": "g-lineage", "node_type": "implement",
                    "attempt": 1, "fence": 1, "timestamp": 102.0, "state": "completed", "status": "completed",
                    "exit_code": 0, "sample_ref": "ctx_h3_w1", "family": "anthropic",
                },
                {
                    "type": "claim", "node": "rev-w1-blind-1", "graph": "g-lineage", "node_type": "review",
                    "attempt": 1, "fence": 2, "timestamp": 110.0, "lease_until": 710.0, "status": "claimed",
                },
                {
                    "type": "submit", "node": "rev-w1-blind-1", "graph": "g-lineage", "node_type": "review",
                    "attempt": 1, "fence": 2, "timestamp": 111.0, "state": "submitted", "status": "submitted",
                    "sample_ref": "ctx_h3_b1", "agent": "cursor", "model": "gpt-5.4", "family": "cursor",
                },
                {
                    "type": "receipt", "node": "rev-w1-blind-1", "graph": "g-lineage", "node_type": "review",
                    "attempt": 1, "fence": 2, "timestamp": 112.0, "state": "completed", "status": "completed",
                    "exit_code": 0, "sample_ref": "ctx_h3_b1",
                },
            ])
            sched = Scheduler(
                nodes,
                ledger,
                candidate_families=frozenset({"anthropic", "openai", "google", "cursor"}),
            )
            excl = sched.review_exclusion("rev-w1-blind-2", now=120.0)
            self.assertTrue(excl["blocked"])
            self.assertEqual(excl["reason"], "unverifiable_sibling_family")
            self.assertEqual(excl["eligible"], frozenset())
            self.assertNotIn("rev-w1-blind-2", [n["id"] for n in sched.ready(now=120.0)])
            self.assertEqual(
                sched.blocked_reviews(now=120.0).get("rev-w1-blind-2"),
                "unverifiable_sibling_family",
            )

        # Direct resolve_review_exclusion also resolves other["actual"] through _resolve_claimed_and_model.
        nodes = generate_review_nodes([_make_node("w1", risk="high", actual={"family": "anthropic", "model": "claude-sonnet-4-6"})])
        by_id = {n["id"]: n for n in nodes}
        by_id["rev-w1-blind-1"]["actual"] = {"family": "cursor", "model": "gpt-5.4"}
        excl_direct = resolve_review_exclusion(
            by_id["rev-w1-blind-2"],
            by_id,
            candidate_families=frozenset({"anthropic", "openai", "google", "cursor"}),
        )
        self.assertTrue(excl_direct["blocked"])
        self.assertEqual(excl_direct["reason"], "unverifiable_sibling_family")

        by_id["rev-w1-blind-1"]["actual"] = {"model": "gpt-5.4"}
        excl_inferred = resolve_review_exclusion(
            by_id["rev-w1-blind-2"],
            by_id,
            candidate_families=frozenset({"anthropic", "openai", "google", "cursor"}),
        )
        self.assertFalse(excl_inferred["blocked"])
        self.assertEqual(excl_inferred["excluded"], frozenset({"anthropic", "openai"}))

    def test_h4_standalone_review_handover_verifies_writer_submit_model(self) -> None:
        """H4: standalone review handover carries writer submit.model and refuses contradictory cursor/gpt-5.4."""
        config_fixture = json.loads((FIXTURE_CLI_DIR / "config.json").read_text(encoding="utf-8"))
        snapshot_fixture = json.loads((FIXTURE_CLI_DIR / "snapshot.json").read_text(encoding="utf-8"))
        snapshot_fixture["taken_at"] = datetime.now(timezone.utc).isoformat()

        def _make_review_handover(item_ref: str = "rev-1", writer_id: str = "impl-1") -> dict:
            return {
                "item_ref": item_ref,
                "repo": "example/repo",
                "acceptance": ["review passes"],
                "data_level": "normal",
                "risk_tier": "small",
                "handed_at": "2026-12-09T10:05:00Z",
                "kind": "review",
                "writer_node": {
                    "id": writer_id,
                    "type": "implement",
                    "risk": "small",
                    "actual_family": "cursor",
                    "mainline": writer_id,
                },
            }

        def _writer_events(writer_id: str, **submit_extra) -> list[dict]:
            did = f"ctx_h4_{writer_id}"
            return [
                {
                    "type": "claim", "node": writer_id, "attempt": 1, "fence": 1,
                    "timestamp": 100.0, "lease_until": 700.0, "status": "claimed",
                },
                {
                    "type": "submit", "node": writer_id, "attempt": 1, "fence": 1,
                    "timestamp": 101.0, "placement": "local_orca_worker",
                    "state": "submitted", "status": "submitted", "sample_ref": did,
                    **submit_extra,
                },
                {
                    "type": "receipt", "node": writer_id, "attempt": 1, "fence": 1,
                    "timestamp": 102.0, "placement": "local_orca_worker",
                    "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": did,
                },
            ]

        # 1. Fresh plan + route path: contradictory submit(agent=cursor, model=gpt-5.4, family=cursor) is rejected at plan.
        with config_test_dir() as cfg_dir:
            state_dir = os.path.join(cfg_dir, "state")
            ho_path = os.path.join(cfg_dir, "rev1.json")
            with open(ho_path, "w", encoding="utf-8") as fh:
                json.dump(_make_review_handover(), fh)

            def _invoke(*argv):
                out, err = StringIO(), StringIO()
                with patch("sys.stdout", out), patch("sys.stderr", err):
                    rc = cli.main(["--state-dir", state_dir, *argv])
                rows = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
                return rc, rows, err.getvalue()

            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": cfg_dir}):
                ledger = Ledger(state_dir)
                ledger.append_many(_writer_events("impl-1", agent="cursor", model="gpt-5.4", family="cursor"))
                self.assertEqual(_invoke("intake-handover", ho_path)[0], 0)
                plan_rc, _, _ = _invoke("plan", "rev-1")
                self.assertEqual(plan_rc, 2)
                self.assertEqual(ledger.read_events()[-1]["type"], "graph_rejected")
                self.assertEqual(ledger.read_events()[-1]["reason"], "contradictory_writer_family")

        # 2. Pre-accepted standalone review handover: next, review_exclusion, and route all block without routing codex/gpt-5.4.
        with config_test_dir() as cfg_dir:
            state_dir = os.path.join(cfg_dir, "state")
            ho_path = os.path.join(cfg_dir, "rev1.json")
            with open(ho_path, "w", encoding="utf-8") as fh:
                json.dump(_make_review_handover(), fh)

            def _invoke(*argv):
                out, err = StringIO(), StringIO()
                with patch("sys.stdout", out), patch("sys.stderr", err):
                    rc = cli.main(["--state-dir", state_dir, *argv])
                rows = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
                return rc, rows, err.getvalue()

            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": cfg_dir}):
                ledger = Ledger(state_dir)
                ledger.append_many(_writer_events("impl-1", agent="cursor", model="gpt-5.4", family="cursor"))
                self.assertEqual(_invoke("intake-handover", ho_path)[0], 0)
                ledger.append({
                    "type": "graph_accepted", "node": "rev-1", "graph": "rev-1",
                    "family": "cursor", "writer_node_id": "impl-1", "data_level": "normal",
                })
                # Unclaimed: `workro next` must refuse to claim rev-1.
                next_rc, next_rows, _ = _invoke("next")
                self.assertEqual(next_rc, 0)
                self.assertEqual(next_rows, [{"claimable": False, "message": "nothing claimable"}])

                # Even if already claimed, `workro route rev-1` and review_exclusion must block and append nothing.
                ledger.append({
                    "type": "claim", "node": "rev-1", "graph": "rev-1", "node_type": "review",
                    "attempt": 1, "fence": 2, "timestamp": 103.0, "lease_until": 703.0, "status": "claimed",
                })
                sched = cli._scheduler_for(ledger.read_events(), ledger, "rev-1")
                excl = sched.review_exclusion("rev-1", now=104.0)
                self.assertTrue(excl["blocked"])
                self.assertEqual(excl["reason"], "contradictory_writer_family")

                before_events = ledger.read_events()
                with patch("workro.cli.load_config", return_value=config_fixture), \
                        patch("workro.cli.keyallow.make_key_allow_provider", return_value=lambda _accts: snapshot_fixture["key_allow"]), \
                        patch("workro.cli.readings.snapshot", return_value=snapshot_fixture):
                    route_rc, route_rows, _ = _invoke("route", "rev-1")
                self.assertEqual(route_rc, 1)
                self.assertFalse(route_rows[0]["routed"])
                self.assertEqual(route_rows[0]["reason"], "contradictory_writer_family")
                self.assertEqual(ledger.read_events(), before_events)

        # 3. Positive path: submit(model=gpt-5.4) with omitted family binds openai and excludes codex/gpt-5.4 on route.
        with config_test_dir() as cfg_dir:
            state_dir = os.path.join(cfg_dir, "state")
            ho_path = os.path.join(cfg_dir, "rev1.json")
            with open(ho_path, "w", encoding="utf-8") as fh:
                json.dump(_make_review_handover(), fh)

            def _invoke(*argv):
                out, err = StringIO(), StringIO()
                with patch("sys.stdout", out), patch("sys.stderr", err):
                    rc = cli.main(["--state-dir", state_dir, *argv])
                rows = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
                return rc, rows, err.getvalue()

            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": cfg_dir}):
                ledger = Ledger(state_dir)
                ledger.append_many(_writer_events("impl-1", agent="codex", model="gpt-5.4"))
                self.assertEqual(_invoke("intake-handover", ho_path)[0], 0)
                self.assertEqual(_invoke("plan", "rev-1")[0], 0)
                accepted = next(e for e in ledger.read_events() if e["type"] == "graph_accepted")
                self.assertEqual(accepted["family"], "openai")
                self.assertEqual(_invoke("next")[1][0]["node"], "rev-1")
                with patch("workro.cli.load_config", return_value=config_fixture), \
                        patch("workro.cli.keyallow.make_key_allow_provider", return_value=lambda _accts: snapshot_fixture["key_allow"]), \
                        patch("workro.cli.readings.snapshot", return_value=snapshot_fixture):
                    route_rc, route_rows, _ = _invoke("route", "rev-1")
                self.assertEqual(route_rc, 0, route_rows)
                self.assertNotEqual(route_rows[0]["decision"]["family"], "openai")
                self.assertEqual(route_rows[0]["decision"]["model"], "grok-4")

    def test_m1_empty_actual_and_group_only_route_restore_b6474c4_behaviour(self) -> None:
        """M1: empty/unknown actual falls through to route; group-only route excludes all group families; contradictions still block."""
        r1 = _make_node("r1", typ="review", deps=["w1"])

        # 1. Empty actual {} or {"family": "unknown"} falls through to valid writer route.
        for empty_actual in ({}, {"family": "unknown"}):
            with self.subTest(actual=empty_actual):
                w1 = _make_node(
                    "w1",
                    actual=empty_actual,
                    route={"model": "gemini-2.5-pro", "group": "g-google"},
                )
                excl = resolve_review_exclusion(
                    r1,
                    {"w1": w1, "r1": r1},
                    gateway_groups={"g-google": ["google"]},
                    candidate_families=DEFAULT_CANDIDATE_FAMILIES,
                )
                self.assertFalse(excl["blocked"], excl)
                self.assertEqual(excl["excluded"], frozenset({"google"}))

        # 2. A gateway group alone leaves writer lineage unknown.
        w_multi = _make_node("w1", route={"group": "gw-multi"})
        excl_multi = resolve_review_exclusion(
            r1,
            {"w1": w_multi, "r1": r1},
            gateway_groups={"gw-multi": ["openai", "google"]},
            candidate_families=DEFAULT_CANDIDATE_FAMILIES,
        )
        self.assertEqual(excl_multi["reason"], "unknown_writer_family")

        # 3. A family label without a model also leaves lineage unknown.
        w_fam_only = _make_node("w1", route={"family": "openai", "group": "auto/codex"})
        excl_fam = resolve_review_exclusion(
            r1,
            {"w1": w_fam_only, "r1": r1},
            gateway_groups={"auto/codex": ["openai", "xai"]},
            candidate_families=DEFAULT_CANDIDATE_FAMILIES,
        )
        self.assertEqual(excl_fam["reason"], "unknown_writer_family")

        # 4. Real contradictions and explicit null models still block.
        w_contra_actual = _make_node(
            "w1",
            actual={"family": "cursor", "model": "gpt-5.4"},
            route={"model": "gemini-2.5-pro", "group": "g-google"},
        )
        excl_ca = resolve_review_exclusion(
            r1,
            {"w1": w_contra_actual, "r1": r1},
            gateway_groups={"g-google": ["google"]},
            candidate_families=DEFAULT_CANDIDATE_FAMILIES,
        )
        self.assertTrue(excl_ca["blocked"])
        self.assertEqual(excl_ca["reason"], "contradictory_writer_family")

        w_contra_route = _make_node(
            "w1",
            route={"family": "cursor", "model": "gpt-5.4", "group": "gw-multi"},
        )
        excl_cr = resolve_review_exclusion(
            r1,
            {"w1": w_contra_route, "r1": r1},
            gateway_groups={"gw-multi": ["openai", "google"]},
            candidate_families=DEFAULT_CANDIDATE_FAMILIES,
        )
        self.assertTrue(excl_cr["blocked"])
        self.assertEqual(excl_cr["reason"], "contradictory_writer_family")

    def test_low_key_allows_only_exhausted_requires_clean_lineage(self) -> None:
        """LOW: key_allows_only_exhausted is not emitted when a review rating fails lineage checks."""
        config = json.loads((FIXTURE_CLI_DIR / "config.json").read_text(encoding="utf-8"))
        snapshot = json.loads((FIXTURE_CLI_DIR / "snapshot.json").read_text(encoding="utf-8"))
        now = datetime.now(timezone.utc).isoformat()
        snapshot["taken_at"] = now

        # Make review-codex a mismatched rating (model=gpt-5.4, family=cursor) with only an exhausted allowed account.
        config["routing"]["ratings"][0]["family"] = "cursor"
        config["routing"]["ratings"][0]["group"] = "cursor"
        config["routing"]["group_members"]["cursor"] = ["acct-a1"]
        snapshot["accounts"] = [
            a for a in snapshot["accounts"] if a["lane"] != "codex"
        ] + [
            {
                "lane": "codex",
                "account": "acct-a1",
                "family": "cursor",
                "group": "cursor",
                "paid": False,
                "state": "exhausted",
                "windows": {"5h": 0, "7d": 0},
                "cooldown_until": None,
                "reset_at": None,
            }
        ]
        node = {
            "id": "rev-low",
            "type": "review",
            "repo": "example/repo",
            "stages": [{"name": "review"}],
            "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
            "writer": {
                "actual_family": "google",
                "verified": True,
                "verified_by": "ledger",
                "status": "verified",
            },
        }
        result = route.route(node, config, snapshot, now)
        self.assertIn(
            {"cand": "codex-local/gpt-5.4/acct-a1", "reason": "family_mismatch"},
            result["excluded"],
        )
        self.assertNotIn(
            {"cand": "codex-local/gpt-5.4", "reason": "key_allows_only_exhausted"},
            result["excluded"],
        )

    def test_unified_valid_families_and_deepseek_lineage_and_spoofs(self) -> None:
        from workro import exec_local_model, model_lineage, scheduler_graph, types, vm_writer_cmd

        self.assertIn("deepseek", types.VALID_FAMILIES)
        for deferred in ("kimi", "minimax", "hunyuan"):
            self.assertNotIn(deferred, types.VALID_FAMILIES)
        self.assertIs(exec_local_model.VALID_FAMILIES, types.VALID_FAMILIES)
        self.assertIs(vm_writer_cmd._VALID_WRITER_FAMILIES, types.VALID_FAMILIES)
        self.assertIs(scheduler_graph.DEFAULT_CANDIDATE_FAMILIES, types.VALID_FAMILIES)

        for model_id in (
            "deepseek",
            "  DeepSeek  ",
            "deepseek-v4.1-flash-sg",
            "deepseek-v4.1-flash",
            "deepseek_v4",
            "deepseek/deepseek-v4.1-flash-sg",
            "deepseek/custom-model",
            "openrouter/deepseek-v4.1-flash-sg",
        ):
            with self.subTest(valid_deepseek=model_id):
                self.assertEqual(model_lineage.infer_family_from_model(model_id), "deepseek")

        for spoof in (
            "deepseek/gpt-6.3-astra",
            "openai/deepseek-v4.1-flash-sg",
            "anthropic/deepseek-v4.1-flash-sg",
            "google/deepseek-v4.1-flash-sg",
            "xai/deepseek-v4.1-flash-sg",
            "deepseek/claude-fable-5-2",
            "deepseek/grok-4.7",
            "openrouter/deepseek",
        ):
            with self.subTest(spoof=spoof):
                self.assertIsNone(model_lineage.infer_family_from_model(spoof))


if __name__ == "__main__":
    unittest.main()
