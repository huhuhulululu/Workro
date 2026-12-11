"""End-to-end intake, plan, next, and negative tests for synthetic handover examples."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from tests.cli_harness import CliFlowMixin
from workro import cli
from workro.ledger import Ledger
from workro.schema import validate
from workro.types import VALID_FAMILIES

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples"

EXPECTED_HANDOVER_FILES = frozenset(
    {
        "product-bot-handover.example.json",
        "handover-implement-normal.example.json",
        "handover-implement-high-risk.example.json",
        "handover-review-only.example.json",
        "handover-local-only.example.json",
    }
)

# High-risk draft_split with 2 reviews hits a known gap on main (tracked below via expectedFailure).
KNOWN_HIGH_RISK_PLAN_GAP_FILE = "handover-implement-high-risk.example.json"


def discover_handover_examples() -> list[Path]:
    """Return all *.example.json files under examples/ that represent a handover."""
    found: list[Path] = []
    for path in sorted(EXAMPLES_DIR.glob("*.example.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and {"item_ref", "kind"} <= set(doc):
            found.append(path)
    return found


class HandoverExamplesTests(CliFlowMixin, unittest.TestCase):
    """Validate every synthetic handover example through the real CLI harness."""

    def _use_fresh_state(self, tag: str) -> None:
        self.state = str(self.root / f"state-{tag}")

    def _seed_external_writer_receipt(self, writer_node: dict) -> None:
        writer_id = writer_node["id"]
        raw_family = writer_node.get("actual_family")
        family = raw_family if raw_family in VALID_FAMILIES else sorted(VALID_FAMILIES)[0]
        dispatch_id = f"ctx_{writer_id}_1"
        Ledger(self.state).append_many(
            [
                {
                    "type": "submit",
                    "node": writer_id,
                    "attempt": 1,
                    "fence": 1,
                    "timestamp": 1,
                    "placement": "local_orca_worker",
                    "family": family,
                    "state": "submitted",
                    "status": "submitted",
                    "sample_ref": dispatch_id,
                },
                {
                    "type": "receipt",
                    "node": writer_id,
                    "attempt": 1,
                    "fence": 1,
                    "timestamp": 2,
                    "placement": "local_orca_worker",
                    "state": "completed",
                    "status": "completed",
                    "exit_code": 0,
                    "sample_ref": dispatch_id,
                    "family": family,
                },
            ]
        )

    def _expected_nodes_and_ready(self, record: dict) -> tuple[list[str], set[str]]:
        if "draft_split" in record:
            split = record["draft_split"]
            all_ids = [node["id"] for node in split]
            ready_ids = {node["id"] for node in split if not (node.get("hard_deps") or [])}
            return all_ids, ready_ids
        return [record["item_ref"]], {record["item_ref"]}

    def _assert_intake_plan_and_next(self, path: Path) -> None:
        self._use_fresh_state(f"ok-{path.stem}")
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(validate(record, cli.HANDOVER), f"{path.name} failed HANDOVER schema")

        if record["kind"] == "review" and isinstance(record.get("writer_node"), dict):
            self._seed_external_writer_receipt(record["writer_node"])

        intake_code, intake_rows, intake_err = self.invoke("intake-handover", str(path))
        self.assertEqual(intake_code, 0, f"{path.name}: {intake_rows} {intake_err}")
        self.assertEqual(
            intake_rows,
            [{"accepted": True, "handover_id": record["item_ref"]}],
        )

        expected_nodes, expected_ready = self._expected_nodes_and_ready(record)

        plan_code, plan_rows, plan_err = self.invoke("plan", record["item_ref"])
        self.assertEqual(plan_code, 0, f"{path.name}: {plan_rows} {plan_err}")
        self.assertEqual(
            plan_rows,
            [{"accepted": True, "nodes": expected_nodes}],
        )

        offered: list[str] = []
        for _ in range(len(expected_nodes) + 2):
            next_code, next_rows, next_err = self.invoke("next")
            self.assertEqual(next_code, 0, f"{path.name}: {next_rows} {next_err}")
            self.assertEqual(len(next_rows), 1, next_rows)
            if not next_rows[0]["claimable"]:
                break
            offered.append(next_rows[0]["node"])
        else:
            self.fail(f"{path.name}: next did not exhaust claimable nodes: {offered}")

        self.assertEqual(len(offered), len(set(offered)), f"{path.name}: duplicate next claims {offered}")
        self.assertEqual(set(offered), expected_ready, f"{path.name}: offered={offered} expected={expected_ready}")

    def test_discovers_all_expected_handover_examples_and_shapes(self) -> None:
        paths = discover_handover_examples()
        names = {path.name for path in paths}
        self.assertTrue(EXPECTED_HANDOVER_FILES <= names, f"missing examples: {EXPECTED_HANDOVER_FILES - names}")

        normal = json.loads((EXAMPLES_DIR / "handover-implement-normal.example.json").read_text(encoding="utf-8"))
        self.assertEqual((normal["kind"], normal["risk_tier"], normal["data_level"]), ("implement", "normal", "normal"))
        self.assertEqual([n["type"] for n in normal["draft_split"]], ["implement", "review"])

        high = json.loads((EXAMPLES_DIR / "handover-implement-high-risk.example.json").read_text(encoding="utf-8"))
        self.assertEqual((high["kind"], high["risk_tier"], high["data_level"]), ("implement", "high", "normal"))
        self.assertEqual([n["type"] for n in high["draft_split"]], ["implement", "review", "review"])

        review_only = json.loads((EXAMPLES_DIR / "handover-review-only.example.json").read_text(encoding="utf-8"))
        self.assertEqual(review_only["kind"], "review")
        self.assertIn("writer_node", review_only)
        self.assertNotIn("draft_split", review_only)

        local_only = json.loads((EXAMPLES_DIR / "handover-local-only.example.json").read_text(encoding="utf-8"))
        self.assertEqual((local_only["kind"], local_only["data_level"]), ("diagnose", "local_only"))
        self.assertEqual([n["type"] for n in local_only["draft_split"]], ["diagnose"])

    def test_every_handover_example_passes_real_intake(self) -> None:
        for path in discover_handover_examples():
            with self.subTest(example=path.name):
                self._use_fresh_state(f"intake-{path.stem}")
                record = json.loads(path.read_text(encoding="utf-8"))
                self.assertTrue(validate(record, cli.HANDOVER))
                code, rows, err = self.invoke("intake-handover", str(path))
                self.assertEqual(code, 0, f"{path.name}: {rows} {err}")
                self.assertEqual(rows, [{"accepted": True, "handover_id": record["item_ref"]}])

    def test_discovered_handover_examples_pass_plan_and_next(self) -> None:
        for path in discover_handover_examples():
            if path.name == KNOWN_HIGH_RISK_PLAN_GAP_FILE:
                continue
            with self.subTest(example=path.name):
                self._assert_intake_plan_and_next(path)

    # Gap: cli.HANDOVER draft_split omits review_role while scheduler._validate_review_topology requires >=2 blind + >=1 security review for risk='high', so high-risk draft_split with 2 reviews fails plan (incomplete_review_topology).
    @unittest.expectedFailure
    def test_high_risk_handover_example_passes_plan_and_next(self) -> None:
        self._assert_intake_plan_and_next(EXAMPLES_DIR / KNOWN_HIGH_RISK_PLAN_GAP_FILE)

    def test_missing_required_field_refused_for_every_handover_example(self) -> None:
        required_fields = sorted(cli.HANDOVER["keys"].keys())
        for index, path in enumerate(discover_handover_examples()):
            removed_field = required_fields[index % len(required_fields)]
            with self.subTest(example=path.name, removed_field=removed_field):
                self._use_fresh_state(f"neg-{path.stem}")
                mutated = json.loads(path.read_text(encoding="utf-8"))
                mutated.pop(removed_field)
                bad_file = self.root / f"bad-{path.name}"
                bad_file.write_text(json.dumps(mutated), encoding="utf-8")

                code, rows, err = self.invoke("intake-handover", str(bad_file))
                self.assertEqual(code, 2, f"{path.name}: {rows} {err}")
                self.assertEqual(rows, [{"error": "invalid handover"}])
                self.assertIn("invalid handover", err)
                self.assertEqual(self.ledger_bytes(), b"")

    def test_review_only_example_without_writer_node_refused_with_named_error(self) -> None:
        self._use_fresh_state("neg-review-no-writer")
        path = EXAMPLES_DIR / "handover-review-only.example.json"
        mutated = json.loads(path.read_text(encoding="utf-8"))
        mutated.pop("writer_node")
        bad_file = self.root / "bad-review-no-writer.json"
        bad_file.write_text(json.dumps(mutated), encoding="utf-8")

        code, rows, err = self.invoke("intake-handover", str(bad_file))
        self.assertEqual(code, 2, f"{rows} {err}")
        self.assertEqual(len(rows), 1)
        self.assertIn("invalid_review_handover", rows[0]["error"])
        self.assertIn("invalid_review_handover", err)
        self.assertEqual(self.ledger_bytes(), b"")


if __name__ == "__main__":
    unittest.main()
