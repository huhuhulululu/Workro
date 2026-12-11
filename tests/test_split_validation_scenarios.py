"""Scenario-table tests for deterministic split (task graph) validation (task wk-split-cases).

Exercises ``workro.scheduler.validate_graph`` directly and the ``workro plan`` CLI path
through ``tests.cli_harness.CliFlowMixin`` against synthetic draft splits. Does not
duplicate scenarios already covered in ``test_scheduler.py``, ``test_cli.py``, or
``test_graph_refill_cases.py``. Missing behaviours on ``main`` are kept as
``@unittest.expectedFailure`` with a one-line gap note.
"""

from __future__ import annotations

import hashlib
import json
import os
import unittest
from pathlib import Path

from tests.cli_harness import CliFlowMixin
from tests.test_scheduler import make_node
from workro import cli
from workro.ledger import Ledger
from workro.scheduler import GraphError, validate_graph


def _impl_draft_node(
    node_id: str,
    owned_files: list[str],
    *,
    plan_sha: str,
    hard_deps: list[str] | None = None,
    risk: str = "small",
    **extra,
) -> dict:
    node = {
        "id": node_id,
        "type": "implement",
        "risk": risk,
        "hard_deps": list(hard_deps or []),
        "owned_files": list(owned_files),
        "source": {"plan_sha256": plan_sha, "approval": "approval-1"},
        "data": {},
    }
    node.update(extra)
    return node


class DirectValidateGraphScenarioTests(unittest.TestCase):
    """Direct ``validate_graph`` scenarios not already covered by existing unit tests."""

    def test_scenario_uncovered_implement_rejected_when_reviews_required(self) -> None:
        impl = make_node("impl-no-rev", ["src/app.py"], risk="normal")
        with self.assertRaises(GraphError) as ctx:
            validate_graph([impl], require_reviews=True)
        # Knock-out: dropping require_reviews check would accept an implement node with 0 reviews.
        self.assertEqual(ctx.exception.code, "incomplete_review_topology")

    def test_scenario_missing_mandatory_reuses_declaration_rejected(self) -> None:
        impl = make_node(
            "impl-no-reuses",
            ["src/app.py"],
            size={"estimate_lines": 50, "budget_lines": 100},
        )
        impl["size"].pop("reuses", None)
        # Knock-out: without checking size.reuses, validate_graph accepts nodes omitting reuse info.
        with self.assertRaises(GraphError) as ctx:
            validate_graph([impl])
        self.assertEqual(ctx.exception.code, "missing_reuses_declaration")

    def test_scenario_empty_draft_list_rejected_by_validate_graph(self) -> None:
        # Knock-out: allowing [] lets an empty task graph pass deterministic split validation.
        with self.assertRaises(GraphError) as ctx:
            validate_graph([])
        self.assertEqual(ctx.exception.code, "empty_graph")

    def test_scenario_non_normal_data_level_on_non_local_placement_rejected(self) -> None:
        phi_remote = make_node(
            "impl-phi-remote",
            ["src/app.py"],
            data_level="phi",
            data={"repo_class": "phi", "task_local_only": True, "no_model_read": []},
            stages=[{"name": "build", "placement_constraint": "host:remote-a"}],
        )
        # Knock-out: ignoring non-local placement on non-normal data_level defers rejection past plan.
        with self.assertRaises(GraphError) as ctx:
            validate_graph([phi_remote])
        self.assertEqual(ctx.exception.code, "non_normal_data_on_remote_placement")

    def test_scenario_non_normal_data_level_unpinned_placement_accepted(self) -> None:
        phi_any = make_node(
            "impl-phi-any",
            ["src/app.py"],
            data_level="phi",
            data={"repo_class": "phi", "task_local_only": True, "no_model_read": []},
            stages=[{"name": "build", "placement_constraint": "any"}],
        )
        # Knock-out: refusing unpinned non-normal nodes would block valid handover splits that rely on routing to stay local.
        self.assertTrue(validate_graph([phi_any]))

    def test_scenario_non_normal_data_level_host_local_placement_accepted(self) -> None:
        local_only_host = make_node(
            "impl-lo-local",
            ["src/app.py"],
            data_level="local_only",
            data={"repo_class": "local_only", "task_local_only": True, "no_model_read": []},
            stages=[{"name": "build", "placement_constraint": "host:local"}],
        )
        self.assertTrue(validate_graph([local_only_host]))

    def test_scenario_data_level_phi_pins_remote_even_when_repo_class_normal(self) -> None:
        permissive_data = {"repo_class": "normal", "task_local_only": False, "no_model_read": []}
        remote_stage = [{"name": "build", "placement_constraint": "host:remote-a"}]
        for level in ("phi", "PHI"):
            with self.subTest(data_level=level):
                node = make_node(
                    f"impl-dl-{level.lower()}",
                    ["src/app.py"],
                    data_level=level,
                    data=dict(permissive_data),
                    stages=remote_stage,
                )
                # Knock-out: if _effective_data_level stops reading node["data_level"], normal repo_class masks phi.
                with self.assertRaises(GraphError) as ctx:
                    validate_graph([node])
                self.assertEqual(ctx.exception.code, "non_normal_data_on_remote_placement")

    def test_scenario_uppercase_phi_repo_class_remote_placement_rejected(self) -> None:
        node = make_node(
            "impl-phi-class",
            ["src/app.py"],
            data={"repo_class": "PHI", "task_local_only": False, "no_model_read": []},
            stages=[{"name": "build", "placement_constraint": "host:remote-a"}],
        )
        with self.assertRaises(GraphError) as ctx:
            validate_graph([node])
        self.assertEqual(ctx.exception.code, "non_normal_data_on_remote_placement")

    def test_scenario_unknown_repo_class_remote_placement_rejected(self) -> None:
        node = make_node(
            "impl-sensitive",
            ["src/app.py"],
            data={"repo_class": "sensitive", "task_local_only": False, "no_model_read": []},
            stages=[{"name": "build", "placement_constraint": "host:remote-a"}],
        )
        with self.assertRaises(GraphError) as ctx:
            validate_graph([node])
        self.assertEqual(ctx.exception.code, "non_normal_data_on_remote_placement")

    def test_scenario_normalized_normal_data_level_remote_placement_accepted(self) -> None:
        normal_remote = make_node(
            "impl-normal-case",
            ["src/app.py"],
            data_level="Normal",
            stages=[{"name": "build", "placement_constraint": "host:remote-a"}],
        )
        self.assertTrue(validate_graph([normal_remote]))

    def test_scenario_missing_reuses_reported_before_oversized_budget(self) -> None:
        impl = make_node(
            "impl-both",
            ["src/app.py"],
            size={"estimate_lines": 240, "budget_lines": 100},
        )
        impl["size"].pop("reuses", None)
        with self.assertRaises(GraphError) as ctx:
            validate_graph([impl])
        self.assertEqual(ctx.exception.code, "missing_reuses_declaration")

    def test_scenario_mixed_graph_refuses_only_non_normal_pinned_remote_node(self) -> None:
        normal_remote = make_node(
            "impl-normal-remote",
            ["src/a.py"],
            stages=[{"name": "build", "placement_constraint": "host:remote-a"}],
        )
        phi_remote = make_node(
            "impl-phi-remote",
            ["src/b.py"],
            data_level="phi",
            data={"repo_class": "phi", "task_local_only": True, "no_model_read": []},
            stages=[{"name": "build", "placement_constraint": "host:vm_pro"}],
        )
        with self.assertRaises(GraphError) as ctx:
            validate_graph([normal_remote, phi_remote])
        self.assertEqual(ctx.exception.code, "non_normal_data_on_remote_placement")
        self.assertIn("impl-phi-remote", str(ctx.exception))


class PlanCommandSplitScenarioTests(CliFlowMixin, unittest.TestCase):
    """``workro plan`` CLI split-validation scenarios using isolated temp state dirs."""

    def _write_and_intake_split(
        self,
        item_ref: str,
        draft_split,
        *,
        risk_tier: str = "small",
        data_level: str = "normal",
        **extra_handover,
    ):
        handover = {
            "item_ref": item_ref,
            "repo": self.REPO,
            "acceptance": ["checks pass"],
            "data_level": data_level,
            "risk_tier": risk_tier,
            "handed_at": "2026-12-09T10:00:00Z",
            "kind": "implement",
            "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
            "base_sha": self.base_sha,
            "draft_split": draft_split,
        }
        handover.update(extra_handover)
        self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
        return self.invoke("intake-handover", str(self.handover_file))

    def _intake_then_plan(self, item_ref: str, draft_split, **kwargs):
        intake_code, intake_rows, _ = self._write_and_intake_split(item_ref, draft_split, **kwargs)
        self.assertEqual(intake_code, 0, intake_rows)
        return self.invoke("plan", item_ref)

    def _seed_split_handover_for_plan(
        self,
        item_ref: str,
        draft_split,
        *,
        repo: str | None = None,
        data_level: str = "normal",
        risk_tier: str = "small",
    ) -> None:
        raw = json.dumps(draft_split, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        split_path = cli._split_path(item_ref, self.state)
        os.makedirs(os.path.dirname(split_path), exist_ok=True)
        with open(split_path, "wb") as fh:
            fh.write(raw)
        Ledger(self.state).append(
            {
                "type": "handover",
                "node": item_ref,
                "repo": self.REPO if repo is None else repo,
                "node_type": "implement",
                "risk": risk_tier,
                "timestamp": "2026-12-09T10:00:00Z",
                "graph": json.dumps(
                    {
                        "item_ref": item_ref,
                        "kind": "implement",
                        "acceptance": ["checks pass"],
                        "data_level": data_level,
                        "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                    },
                    ensure_ascii=True,
                    separators=(",", ":"),
                ),
                "acceptance": ["checks pass"],
                "data_level": data_level,
                "split_sha256": digest,
            }
        )

    def _last_ledger_event(self) -> dict:
        events = Ledger(self.state).read_events()
        self.assertTrue(events, "expected at least one ledger event")
        return events[-1]

    def test_scenario_plan_rejects_missing_mandatory_reuses_declaration(self) -> None:
        split = [
            _impl_draft_node(
                "impl-no-reuses",
                ["src/app.py"],
                plan_sha=self.PLAN_SHA,
                size={"estimate_lines": 50, "budget_lines": 100},
            ),
        ]
        code, _, _ = self._intake_then_plan("item-no-reuses", split)
        last = self._last_ledger_event()
        self.assertEqual(
            (code, last["type"], last["reason"]),
            (2, "graph_rejected", "missing_reuses_declaration"),
        )

    def test_scenario_plan_rejects_blank_handover_repo_with_owned_files(self) -> None:
        split = [
            _impl_draft_node("impl-no-repo", ["src/app.py"], plan_sha=self.PLAN_SHA),
        ]
        intake_code, intake_rows, _ = self._write_and_intake_split("item-blank-repo", split)
        self.assertEqual(intake_code, 0, intake_rows)
        ledger_path = Path(self.state) / "ledger.jsonl"
        updated = []
        for line in ledger_path.read_text(encoding="utf-8").splitlines():
            ev = json.loads(line)
            if ev.get("type") == "handover" and ev.get("node") == "item-blank-repo":
                ev["repo"] = "   "
            updated.append(json.dumps(ev, separators=(",", ":")))
        ledger_path.write_text("\n".join(updated) + "\n", encoding="utf-8")
        code, _, _ = self.invoke("plan", "item-blank-repo")
        last = self._last_ledger_event()
        self.assertEqual((code, last["type"], last["reason"]), (2, "graph_rejected", "missing_repo"))

    def test_scenario_plan_rejects_empty_draft_split(self) -> None:
        self._seed_split_handover_for_plan("item-empty-split", [])
        code, _, _ = self.invoke("plan", "item-empty-split")
        last = self._last_ledger_event()
        self.assertEqual((code, last["type"], last["reason"]), (2, "graph_rejected", "empty_graph"))

    def test_scenario_draft_split_malformed_nodes_refused_like_pre_projection(self) -> None:
        impl_base = _impl_draft_node("impl-base", ["src/app.py"], plan_sha=self.PLAN_SHA)
        with self.subTest(case="non_dict_data"):
            split = [dict(impl_base, data="not-a-dict")]
            self._seed_split_handover_for_plan("item-bad-data", split, data_level="phi")
            code, _, _ = self.invoke("plan", "item-bad-data")
            last = self._last_ledger_event()
            self.assertEqual((code, last["type"], last["reason"]), (2, "graph_rejected", "invalid_data"))
        with self.subTest(case="non_dict_node"):
            with self.assertRaises(GraphError) as ctx:
                validate_graph(["not-a-node"])
            self.assertEqual(ctx.exception.code, "invalid_node")
        with self.subTest(case="duplicate_no_model_read_on_phi_handover"):
            split = [
                _impl_draft_node(
                    "impl-dup-nmr",
                    ["src/app.py"],
                    plan_sha=self.PLAN_SHA,
                    data={"no_model_read": ["secrets.env", "secrets.env"]},
                ),
            ]
            code, _, _ = self._intake_then_plan("item-dup-nmr", split, data_level="phi")
            last = self._last_ledger_event()
            self.assertEqual(
                (code, last["type"], last["reason"]),
                (2, "graph_rejected", "file_isolation_unavailable"),
            )

    def test_scenario_plan_rejects_handover_event_missing_repo(self) -> None:
        split = [
            _impl_draft_node("impl-missing-repo", ["src/app.py"], plan_sha=self.PLAN_SHA),
        ]
        intake_code, intake_rows, _ = self._write_and_intake_split("item-missing-repo", split)
        self.assertEqual(intake_code, 0, intake_rows)
        ledger_path = Path(self.state) / "ledger.jsonl"
        updated = []
        for line in ledger_path.read_text(encoding="utf-8").splitlines():
            ev = json.loads(line)
            if ev.get("type") == "handover" and ev.get("node") == "item-missing-repo":
                ev.pop("repo", None)
            updated.append(json.dumps(ev, separators=(",", ":")))
        ledger_path.write_text("\n".join(updated) + "\n", encoding="utf-8")
        code, _, _ = self.invoke("plan", "item-missing-repo")
        last = self._last_ledger_event()
        self.assertEqual((code, last["type"], last["reason"]), (2, "graph_rejected", "missing_repo"))

    def test_scenario_plan_rejects_non_normal_data_on_remote_placement(self) -> None:
        split = [
            _impl_draft_node(
                "impl-phi-remote",
                ["src/app.py"],
                plan_sha=self.PLAN_SHA,
                data={"repo_class": "phi", "task_local_only": True, "no_model_read": []},
                stages=[{"name": "build", "placement_constraint": "host:remote-a"}],
            ),
        ]
        self._seed_split_handover_for_plan("item-phi-remote", split, data_level="phi")
        code, _, _ = self.invoke("plan", "item-phi-remote")
        last = self._last_ledger_event()
        self.assertEqual(
            (code, last["type"], last["reason"]),
            (2, "graph_rejected", "non_normal_data_on_remote_placement"),
        )

    def test_scenario_plan_rejects_overlapping_implement_owned_files(self) -> None:
        split = [
            _impl_draft_node("impl-a", ["src/app.py"], plan_sha=self.PLAN_SHA),
            _impl_draft_node("impl-b", ["./src/app.py"], plan_sha=self.PLAN_SHA),
        ]
        code, _, _ = self._intake_then_plan("item-overlap", split)
        last = self._last_ledger_event()
        # Knock-out: removing Rule 1 overlap check in plan would accept both parallel writers.
        self.assertEqual((code, last["type"], last["reason"]), (2, "graph_rejected", "overlapping_owned_files"))

    def test_scenario_plan_rejects_hard_dependency_cycle(self) -> None:
        split = [
            _impl_draft_node("impl-a", ["src/app.py"], plan_sha=self.PLAN_SHA, hard_deps=["impl-b"]),
            _impl_draft_node("impl-b", ["src/part2.py"], plan_sha=self.PLAN_SHA, hard_deps=["impl-a"]),
        ]
        code, _, _ = self._intake_then_plan("item-cycle", split)
        last = self._last_ledger_event()
        # Knock-out: skipping cycle detection in plan would accept a deadlocked graph.
        self.assertEqual((code, last["type"], last["reason"]), (2, "graph_rejected", "cyclic_dependencies"))

    def test_scenario_plan_rejects_unknown_hard_dependency(self) -> None:
        split = [
            _impl_draft_node("impl-a", ["src/app.py"], plan_sha=self.PLAN_SHA, hard_deps=["ghost-node"]),
        ]
        code, _, _ = self._intake_then_plan("item-unknown-dep", split)
        last = self._last_ledger_event()
        # Knock-out: skipping unknown hard_dep validation would accept an unresolvable dependency.
        self.assertEqual((code, last["type"], last["reason"]), (2, "graph_rejected", "unknown_dependency"))

    def test_scenario_plan_rejects_duplicate_node_ids_in_draft(self) -> None:
        split = [
            _impl_draft_node("dup-id", ["src/app.py"], plan_sha=self.PLAN_SHA),
            _impl_draft_node("dup-id", ["src/part2.py"], plan_sha=self.PLAN_SHA),
        ]
        code, _, _ = self._intake_then_plan("item-dup-id", split)
        last = self._last_ledger_event()
        # Knock-out: silently overwriting duplicate ids would drop one node from the graph.
        self.assertEqual((code, last["type"], last["reason"]), (2, "graph_rejected", "duplicate_node_id"))

    def test_scenario_plan_rejects_review_of_pointing_to_non_implement_hard_dep(self) -> None:
        split = [
            {"id": "diag-1", "type": "diagnose", "hard_deps": [], "owned_files": [], "data": {}},
            _impl_draft_node("impl-1", ["src/app.py"], plan_sha=self.PLAN_SHA, hard_deps=["diag-1"]),
            {
                "id": "rev-1",
                "type": "review",
                "risk": "small",
                "hard_deps": ["diag-1", "impl-1"],
                "review_of": "diag-1",
                "owned_files": [],
                "data": {},
            },
        ]
        code, _, _ = self._intake_then_plan("item-rev-non-impl", split)
        last = self._last_ledger_event()
        # Knock-out: allowing review_of to point at a non-implement hard_dep breaks writer binding.
        self.assertEqual((code, last["type"], last["reason"]), (2, "graph_rejected", "review_missing_writer_dep"))

    def test_high_risk_split_plan_refuses_zero_or_malformed_roles(self):
        good = ("blind_primary", "blind_secondary", "security")
        cases = [(), (None, None), ("blind_primary", "blind_primary", "security"),
                 ("blind_primary", "blind_secondary", "security", "security"), (*good, "blind_primary"),
                 ("BLIND_PRIMARY", "blind_secondary", "security"),
                 ("blind_accept", "blind_secondary", "security"), good]
        for index, roles in enumerate(cases):
            with self.subTest(roles=roles):
                writer = f"writer-{index}"
                split = [_impl_draft_node(writer, [], plan_sha=self.PLAN_SHA, risk="high")]
                for j, role in enumerate(roles):
                    review = {"id": f"review-{index}-{j}", "type": "review", "hard_deps": [writer]}
                    if role is not None:
                        review["review_role"] = role
                    split.append(review)
                if roles == good:
                    split[0]["review_role"] = "security"
                item = f"shape-{index}"
                intake, _, _ = self._write_and_intake_split(item, split, risk_tier="high")
                if index >= len(cases) - 3:
                    self.assertEqual(intake, 2)
                else:
                    self.assertEqual(intake, 0)
                    self.assertEqual(self.invoke("plan", item)[0], 2)
                    self.assertEqual(self._last_ledger_event()["reason"], "incomplete_review_topology")

    def test_high_risk_split_review_downgrade_refused_at_intake_or_plan(self):
        for i, risk in enumerate(("normal", "small", None)):
            with self.subTest(risk=risk):
                writer = f"w-{i}"
                split = [_impl_draft_node(writer, [], plan_sha=self.PLAN_SHA, risk="high")]
                for role in ("blind_primary", "blind_secondary", "security"):
                    split.append({"id": f"r-{i}-{role}", "type": "review", "hard_deps": [writer],
                                  "review_role": role, "risk": risk if role == "blind_primary" else "high"})
                item = f"downgrade-{i}"
                intake, _, _ = self._write_and_intake_split(item, split, risk_tier="high")
                if risk is None:
                    self.assertEqual(intake, 2)
                    self._seed_split_handover_for_plan(item, split, risk_tier="high")
                else:
                    self.assertEqual(intake, 0)
                self.assertEqual(self.invoke("plan", item)[0], 2)
                self.assertEqual(self._last_ledger_event()["reason"], "review_risk_downgrade")

    def test_scenario_plan_rejects_high_risk_implement_with_single_review(self) -> None:
        split = [
            _impl_draft_node("impl-hi", ["src/app.py"], plan_sha=self.PLAN_SHA, risk="high"),
            {
                "id": "rev-hi-1",
                "type": "review",
                "risk": "high",
                "hard_deps": ["impl-hi"],
                "review_of": "impl-hi",
                "owned_files": [],
                "data": {},
            },
        ]
        code, _, _ = self._intake_then_plan("item-high-1rev", split, risk_tier="high")
        last = self._last_ledger_event()
        # Knock-out: omitting high-risk review topology check would accept a single review node.
        self.assertEqual((code, last["type"], last["reason"]), (2, "graph_rejected", "incomplete_review_topology"))

    def test_scenario_plan_rejects_oversized_node_over_twice_budget(self) -> None:
        split = [
            _impl_draft_node(
                "impl-big",
                ["src/app.py"],
                plan_sha=self.PLAN_SHA,
                size={"estimate_lines": 240, "budget_lines": 100, "reuses": ["src/app.py patterns"]},
            ),
        ]
        code, _, _ = self._intake_then_plan("item-oversized", split)
        last = self._last_ledger_event()
        # Knock-out: dropping Rule 5 (estimate_lines > 2 * budget_lines) would accept 240/100.
        self.assertEqual((code, last["type"], last["reason"]), (2, "graph_rejected", "oversized_node"))

    def test_scenario_plan_accepts_same_work_split_into_two_within_budget(self) -> None:
        split = [
            _impl_draft_node(
                "impl-part-1",
                ["src/app.py"],
                plan_sha=self.PLAN_SHA,
                size={"estimate_lines": 120, "budget_lines": 100, "reuses": ["src/app.py patterns"]},
            ),
            _impl_draft_node(
                "impl-part-2",
                ["src/part2.py"],
                plan_sha=self.PLAN_SHA,
                size={"estimate_lines": 120, "budget_lines": 100, "reuses": ["src/part2.py patterns"]},
            ),
        ]
        code, rows, _ = self._intake_then_plan("item-split-ok", split)
        # Knock-out: splitting 240 lines into two 120-line disjoint nodes must be accepted.
        self.assertEqual((code, rows[0]["accepted"], rows[0]["nodes"]), (0, True, ["impl-part-1", "impl-part-2"]))

    def test_scenario_intake_rejects_non_list_draft_split(self) -> None:
        code, _, _ = self._write_and_intake_split(
            "item-nonlist-intake",
            {"id": "diag-1", "type": "diagnose"},
        )
        # Knock-out: accepting a dict draft_split at intake would persist malformed split state.
        self.assertEqual((code, Ledger(self.state).read_events()), (2, []))

    def test_scenario_plan_rejects_persisted_non_list_draft_split(self) -> None:
        raw = json.dumps({"id": "diag-1", "type": "diagnose"}, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        split_path = cli._split_path("item-nonlist-plan", self.state)
        os.makedirs(os.path.dirname(split_path), exist_ok=True)
        with open(split_path, "wb") as fh:
            fh.write(raw)
        Ledger(self.state).append(
            {
                "type": "handover",
                "node": "item-nonlist-plan",
                "repo": self.REPO,
                "node_type": "implement",
                "risk": "small",
                "timestamp": "2026-12-09T10:00:00Z",
                "graph": json.dumps(
                    {
                        "item_ref": "item-nonlist-plan",
                        "kind": "implement",
                        "acceptance": ["checks pass"],
                        "data_level": "normal",
                        "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                    },
                    ensure_ascii=True,
                    separators=(",", ":"),
                ),
                "acceptance": ["checks pass"],
                "data_level": "normal",
                "split_sha256": digest,
            }
        )
        code, _, _ = self.invoke("plan", "item-nonlist-plan")
        last = self._last_ledger_event()
        # Knock-out: omitting isinstance(split, list) check in _handover_record would iterate dict keys.
        self.assertEqual((code, last["type"], last["reason"]), (2, "graph_rejected", "draft split must be a list"))

    def test_scenario_plan_rejects_readonly_node_owning_files(self) -> None:
        split = [
            {"id": "diag-write", "type": "diagnose", "hard_deps": [], "owned_files": ["src/app.py"], "data": {}},
        ]
        code, _, _ = self._intake_then_plan("item-ro-files", split)
        last = self._last_ledger_event()
        # Knock-out: dropping Rule 4/W-20 check would let a read-only diagnose node own writable files.
        self.assertEqual((code, last["type"], last["reason"]), (2, "graph_rejected", "readonly_owns_files"))

    def test_scenario_plan_rejects_no_model_read_node(self) -> None:
        split = [
            _impl_draft_node(
                "impl-nmr",
                ["src/app.py"],
                plan_sha=self.PLAN_SHA,
                data={"no_model_read": ["config/restricted.env"]},
            ),
        ]
        code, _, _ = self._intake_then_plan("item-nmr", split)
        last = self._last_ledger_event()
        # Knock-out: dropping Rule 8 check would plan a node with non-empty data.no_model_read.
        self.assertEqual((code, last["type"], last["reason"]), (2, "graph_rejected", "file_isolation_unavailable"))

    def test_scenario_plan_rejects_implement_with_embedded_host_accept_stage(self) -> None:
        split = [
            _impl_draft_node(
                "impl-host-accept",
                ["src/app.py"],
                plan_sha=self.PLAN_SHA,
                stages=[{"name": "build"}, {"name": "host_accept"}],
            ),
        ]
        code, _, _ = self._intake_then_plan("item-host-accept", split)
        last = self._last_ledger_event()
        # Knock-out: dropping Rule 2 check would let implement embed a host_accept stage.
        self.assertEqual(
            (code, last["type"], last["reason"]),
            (2, "graph_rejected", "host_accept_must_be_separate_node"),
        )

    def test_scenario_three_node_graph_accepted_and_next_offers_only_root(self) -> None:
        split = [
            {"id": "diag-1", "type": "diagnose", "hard_deps": [], "owned_files": [], "data": {}},
            _impl_draft_node("impl-1", ["src/app.py"], plan_sha=self.PLAN_SHA, hard_deps=["diag-1"]),
            {
                "id": "rev-1",
                "type": "review",
                "risk": "small",
                "hard_deps": ["impl-1"],
                "review_of": "impl-1",
                "owned_files": [],
                "data": {},
            },
        ]
        plan_code, plan_rows, _ = self._intake_then_plan("item-3node", split)
        next1_code, next1_rows, _ = self.invoke("next")
        next2_code, next2_rows, _ = self.invoke("next")
        # Knock-out: releasing dependent nodes early would make next2 claimable for impl-1 or rev-1.
        self.assertEqual(
            (plan_code, plan_rows[0]["nodes"], next1_code, next1_rows[0]["node"], next2_code, next2_rows[0]["claimable"]),
            (0, ["diag-1", "impl-1", "rev-1"], 0, "diag-1", 0, False),
        )

    def test_scenario_plan_rerun_identical_draft_is_idempotent(self) -> None:
        split = [
            {"id": "diag-idem", "type": "diagnose", "hard_deps": [], "owned_files": [], "data": {}},
        ]
        first_code, _, _ = self._intake_then_plan("item-idem", split)
        self.assertEqual(first_code, 0)
        split_path = Path(cli._split_path("item-idem", self.state))
        before_ledger_bytes = self.ledger_bytes()
        before_split_bytes = split_path.read_bytes()
        before_split_mtime_ns = split_path.stat().st_mtime_ns
        second_code, second_rows, _ = self.invoke("plan", "item-idem")
        after_ledger_bytes = self.ledger_bytes()
        after_split_bytes = split_path.read_bytes()
        after_split_mtime_ns = split_path.stat().st_mtime_ns
        # Knock-out: non-idempotent plan either fails on identical re-run or mutates ledger/split files.
        self.assertEqual(
            (second_code, second_rows, after_ledger_bytes, after_split_bytes, after_split_mtime_ns),
            (0, [{"accepted": True, "nodes": ["diag-idem"]}], before_ledger_bytes, before_split_bytes, before_split_mtime_ns),
        )

    def test_scenario_plan_rerun_rejects_mutated_inherited_handover_fields(self) -> None:
        split = [
            {
                "id": "impl-inherit",
                "type": "implement",
                "hard_deps": [],
                "owned_files": ["src/app.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                "data": {},
            },
        ]

        def _mutate_base_sha(ev: dict, graph: dict) -> None:
            graph["base_sha"] = "f" * 40

        def _mutate_required_checks(ev: dict, graph: dict) -> None:
            graph["required_checks"] = ["unit", "security"]

        def _mutate_risk(ev: dict, graph: dict) -> None:
            ev["risk"] = "normal"

        def _mutate_stages(ev: dict, graph: dict) -> None:
            graph["stages"] = [{"name": "verify"}]

        def _mutate_kind(ev: dict, graph: dict) -> None:
            graph["kind"] = "review"

        def _mutate_node_type(ev: dict, graph: dict) -> None:
            ev["node_type"] = "review"

        def _mutate_event_data_level(ev: dict, graph: dict) -> None:
            ev["data_level"] = "local_only"

        def _mutate_event_acceptance(ev: dict, graph: dict) -> None:
            ev["acceptance"] = ["different check"]

        mutations = (
            ("base_sha", _mutate_base_sha),
            ("required_checks", _mutate_required_checks),
            ("risk", _mutate_risk),
            ("stages", _mutate_stages),
            ("kind", _mutate_kind),
            ("node_type", _mutate_node_type),
            ("event_data_level", _mutate_event_data_level),
            ("event_acceptance", _mutate_event_acceptance),
        )
        for label, mutate in mutations:
            with self.subTest(field=label):
                self.state = str(self.root / f"state-inherit-{label}")
                item_ref = f"item-inherit-{label}"
                code, _, _ = self._intake_then_plan(
                    item_ref,
                    split,
                    risk_tier="small",
                    required_checks=["unit"],
                    stages=[{"name": "build"}],
                )
                self.assertEqual(code, 0)
                split_path = Path(cli._split_path(item_ref, self.state))
                before_split_bytes = split_path.read_bytes()
                ledger_path = Path(self.state) / "ledger.jsonl"
                updated_lines = []
                for line in ledger_path.read_text(encoding="utf-8").splitlines():
                    ev = json.loads(line)
                    if ev.get("type") == "handover" and ev.get("node") == item_ref:
                        graph = json.loads(ev["graph"])
                        mutate(ev, graph)
                        ev["graph"] = json.dumps(graph, ensure_ascii=True, separators=(",", ":"))
                    updated_lines.append(json.dumps(ev, ensure_ascii=True, separators=(",", ":")))
                ledger_path.write_text("\n".join(updated_lines) + "\n", encoding="utf-8")
                mutated_ledger_bytes = self.ledger_bytes()

                rerun_code, rerun_rows, rerun_err = self.invoke("plan", item_ref)
                # Knock-out: hashing only raw split bytes would return 0 even when inherited handover fields changed.
                self.assertEqual(rerun_code, 2, (label, rerun_rows, rerun_err))
                self.assertIn("handover_already_planned", rerun_rows[0]["error"])
                self.assertEqual(self.ledger_bytes(), mutated_ledger_bytes)
                self.assertEqual(split_path.read_bytes(), before_split_bytes)

    def test_scenario_different_draft_for_same_handover_rejected_on_reintake(self) -> None:
        split_v1 = [
            _impl_draft_node("impl-v1", ["src/app.py"], plan_sha=self.PLAN_SHA),
        ]
        self.assertEqual(self._intake_then_plan("item-same-ref", split_v1)[0], 0)
        before_events = Ledger(self.state).read_events()
        split_v2 = [
            _impl_draft_node("impl-v2", ["src/part2.py"], plan_sha=self.PLAN_SHA),
        ]
        reintake_code, reintake_rows, _ = self._write_and_intake_split("item-same-ref", split_v2)
        # Knock-out: allowing a second draft under the same item_ref would overwrite the planned graph.
        self.assertEqual(
            (reintake_code, "item_ref already exists" in reintake_rows[0]["error"], Ledger(self.state).read_events()),
            (2, True, before_events),
        )

    def test_scenario_plan_rerun_with_mutated_draft_bytes_rejected_without_ledger_write(self) -> None:
        split_v1 = [
            _impl_draft_node("impl-orig", ["src/app.py"], plan_sha=self.PLAN_SHA),
        ]
        self.assertEqual(self._intake_then_plan("item-mut-bytes", split_v1)[0], 0)
        before_events = Ledger(self.state).read_events()
        split_v2 = [
            _impl_draft_node("impl-alt", ["src/part2.py"], plan_sha=self.PLAN_SHA),
        ]
        split_path = cli._split_path("item-mut-bytes", self.state)
        with open(split_path, "wb") as fh:
            fh.write(json.dumps(split_v2, ensure_ascii=True, separators=(",", ":")).encode("utf-8"))
        rerun_code, _, _ = self.invoke("plan", "item-mut-bytes")
        # Knock-out: re-planning an already-accepted handover with mutated draft bytes must fail cleanly.
        self.assertEqual((rerun_code, Ledger(self.state).read_events()), (2, before_events))

    def test_scenario_plan_rerun_with_whitespace_or_reordered_split_bytes_rejected(self) -> None:
        split = [
            _impl_draft_node("impl-fmt", ["src/app.py"], plan_sha=self.PLAN_SHA),
        ]
        for label, transform in (
            ("trailing-newline", lambda raw: raw + b"\n"),
            (
                "reordered-keys",
                lambda raw: json.dumps(
                    [dict(reversed(list(node.items()))) for node in json.loads(raw.decode("utf-8"))],
                    ensure_ascii=True,
                    separators=(",", ":"),
                ).encode("utf-8"),
            ),
        ):
            with self.subTest(mutation=label):
                self.state = str(self.root / f"state-fmt-{label}")
                item_ref = f"item-fmt-{label}"
                self.assertEqual(self._intake_then_plan(item_ref, split)[0], 0)
                before_ledger_bytes = self.ledger_bytes()
                split_path = Path(cli._split_path(item_ref, self.state))
                orig_raw = split_path.read_bytes()
                mutated_raw = transform(orig_raw)
                self.assertNotEqual(mutated_raw, orig_raw)
                split_path.write_bytes(mutated_raw)
                rerun_code, rerun_rows, _ = self.invoke("plan", item_ref)
                self.assertEqual(rerun_code, 2, rerun_rows)
                self.assertIn("handover_already_planned", rerun_rows[0]["error"])
                self.assertEqual(self.ledger_bytes(), before_ledger_bytes)

    def test_scenario_plan_rerun_maps_blank_or_deleted_repo_to_handover_already_planned(self) -> None:
        split = [
            _impl_draft_node("impl-repo-rerun", ["src/app.py"], plan_sha=self.PLAN_SHA),
        ]

        def _blank_empty(ev: dict) -> None:
            ev["repo"] = ""

        def _blank_spaces(ev: dict) -> None:
            ev["repo"] = "   "

        def _delete_repo(ev: dict) -> None:
            ev.pop("repo", None)

        for label, mutate in (
            ("empty_repo", _blank_empty),
            ("whitespace_repo", _blank_spaces),
            ("deleted_repo", _delete_repo),
        ):
            with self.subTest(case=label):
                self.state = str(self.root / f"state-repo-{label}")
                item_ref = f"item-repo-{label}"
                self.assertEqual(self._intake_then_plan(item_ref, split)[0], 0)
                split_path = Path(cli._split_path(item_ref, self.state))
                before_split_bytes = split_path.read_bytes()
                ledger_path = Path(self.state) / "ledger.jsonl"
                updated = []
                for line in ledger_path.read_text(encoding="utf-8").splitlines():
                    ev = json.loads(line)
                    if ev.get("type") == "handover" and ev.get("node") == item_ref:
                        mutate(ev)
                    updated.append(json.dumps(ev, ensure_ascii=True, separators=(",", ":")))
                ledger_path.write_text("\n".join(updated) + "\n", encoding="utf-8")
                mutated_ledger_bytes = self.ledger_bytes()

                rerun_code, rerun_rows, rerun_err = self.invoke("plan", item_ref)
                self.assertEqual(rerun_code, 2, (label, rerun_rows, rerun_err))
                self.assertIn("handover_already_planned", rerun_rows[0]["error"])
                self.assertNotIn("missing_repo", rerun_rows[0]["error"])
                self.assertNotIn("missing_repo", rerun_err)
                self.assertEqual(self.ledger_bytes(), mutated_ledger_bytes)
                self.assertEqual(split_path.read_bytes(), before_split_bytes)

    def test_scenario_plan_rerun_maps_deleted_split_and_malformed_record_to_handover_already_planned(self) -> None:
        split = [
            _impl_draft_node("impl-broken-rerun", ["src/app.py"], plan_sha=self.PLAN_SHA),
        ]

        with self.subTest(case="deleted_split_file"):
            self.state = str(self.root / "state-deleted-split")
            item_ref = "item-deleted-split"
            self.assertEqual(self._intake_then_plan(item_ref, split)[0], 0)
            before_ledger_bytes = self.ledger_bytes()
            Path(cli._split_path(item_ref, self.state)).unlink()

            rerun_code, rerun_rows, rerun_err = self.invoke("plan", item_ref)
            self.assertEqual(rerun_code, 2, (rerun_rows, rerun_err))
            self.assertIn("handover_already_planned", rerun_rows[0]["error"])
            for leak in ("No such file", "Errno", "handover-splits"):
                self.assertNotIn(leak, rerun_rows[0]["error"])
                self.assertNotIn(leak, rerun_err)
            self.assertEqual(self.ledger_bytes(), before_ledger_bytes)

        def _corrupt_graph_json(ev: dict) -> None:
            ev["graph"] = "{not-json"

        def _missing_graph_keys(ev: dict) -> None:
            ev["graph"] = "{}"

        def _delete_graph_field(ev: dict) -> None:
            ev.pop("graph", None)

        for label, mutate in (
            ("corrupt_graph_json", _corrupt_graph_json),
            ("missing_graph_keys", _missing_graph_keys),
            ("deleted_graph_field", _delete_graph_field),
        ):
            with self.subTest(case=label):
                self.state = str(self.root / f"state-malformed-{label}")
                item_ref = f"item-malformed-{label}"
                self.assertEqual(self._intake_then_plan(item_ref, split)[0], 0)
                ledger_path = Path(self.state) / "ledger.jsonl"
                updated = []
                for line in ledger_path.read_text(encoding="utf-8").splitlines():
                    ev = json.loads(line)
                    if ev.get("type") == "handover" and ev.get("node") == item_ref:
                        mutate(ev)
                    updated.append(json.dumps(ev, ensure_ascii=True, separators=(",", ":")))
                ledger_path.write_text("\n".join(updated) + "\n", encoding="utf-8")
                mutated_ledger_bytes = self.ledger_bytes()

                rerun_code, rerun_rows, rerun_err = self.invoke("plan", item_ref)
                self.assertEqual(rerun_code, 2, (label, rerun_rows, rerun_err))
                self.assertIn("handover_already_planned", rerun_rows[0]["error"])
                self.assertNotIn("malformed handover record", rerun_rows[0]["error"])
                self.assertNotIn("malformed handover record", rerun_err)
                self.assertEqual(self.ledger_bytes(), mutated_ledger_bytes)

    def test_scenario_plan_rerun_plan_digest_field_legacy_compat_and_missing_digest_refused(self) -> None:
        split = [
            _impl_draft_node("impl-digest-compat", ["src/app.py"], plan_sha=self.PLAN_SHA),
        ]
        self.assertEqual(self._intake_then_plan("item-digest-compat", split)[0], 0)
        events = Ledger(self.state).read_events()
        accepted_ev = next(ev for ev in events if ev.get("type") == "graph_accepted")
        recorded = accepted_ev.get("plan_digest")
        self.assertIsInstance(recorded, str)
        self.assertEqual(len(recorded), 64)
        self.assertNotIn("split_sha256", accepted_ev)

        def _rewrite_accepted(transform) -> bytes:
            ledger_path = Path(self.state) / "ledger.jsonl"
            updated = []
            for line in ledger_path.read_text(encoding="utf-8").splitlines():
                ev = json.loads(line)
                if ev.get("type") == "graph_accepted" and ev.get("node") == "item-digest-compat":
                    transform(ev)
                updated.append(json.dumps(ev, ensure_ascii=True, separators=(",", ":")))
            ledger_path.write_text("\n".join(updated) + "\n", encoding="utf-8")
            return self.ledger_bytes()

        with self.subTest(case="legacy_split_sha256_on_graph_accepted"):
            def _to_legacy(ev: dict) -> None:
                ev["split_sha256"] = recorded
                ev.pop("plan_digest", None)

            before = _rewrite_accepted(_to_legacy)
            code, rows, err = self.invoke("plan", "item-digest-compat")
            self.assertEqual(code, 0, (rows, err))
            self.assertEqual(rows, [{"accepted": True, "nodes": ["impl-digest-compat"]}])
            self.assertEqual(self.ledger_bytes(), before)

        with self.subTest(case="mismatched_plan_digest_does_not_fall_back_to_legacy"):
            def _bad_new_with_legacy(ev: dict) -> None:
                ev["plan_digest"] = "0" * 64
                ev["split_sha256"] = recorded

            before = _rewrite_accepted(_bad_new_with_legacy)
            code, rows, err = self.invoke("plan", "item-digest-compat")
            self.assertEqual(code, 2, (rows, err))
            self.assertIn("handover_already_planned", rows[0]["error"])
            self.assertEqual(self.ledger_bytes(), before)

        with self.subTest(case="graph_accepted_lacking_digest_refused"):
            def _strip_digest(ev: dict) -> None:
                ev.pop("plan_digest", None)
                ev.pop("split_sha256", None)

            before = _rewrite_accepted(_strip_digest)
            code, rows, err = self.invoke("plan", "item-digest-compat")
            self.assertEqual(code, 2, (rows, err))
            self.assertIn("handover_already_planned", rows[0]["error"])
            self.assertEqual(self.ledger_bytes(), before)


if __name__ == "__main__":
    unittest.main()
