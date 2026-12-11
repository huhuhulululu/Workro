"""Scenario-table tests for src/workro/export.py (task wk-export-cases).

Each scenario is one test method with a single falsifiable assertion. Builds synthetic
ledgers via Ledger.append / append_many and checks export() metrics. Does not repeat
the fixtures in tests/test_export.py; overlaps only at the rule level.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest

from workro.export import export
from workro.ledger import Ledger

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run_export_cli(state_dir: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.path.join(_REPO_ROOT, "src")
    env.setdefault("HOME", state_dir)
    env.setdefault("TMPDIR", state_dir)
    return subprocess.run(
        [sys.executable, "-m", "workro", "--state-dir", state_dir, "export"],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )


class ExportScenarioTableTests(unittest.TestCase):
  def test_scenario_handover_to_merge_uses_handed_at_not_pr_open(self) -> None:
      """Duration is merge minus handover timestamp, not PR-open to merge."""
      with tempfile.TemporaryDirectory() as state_dir:
          Ledger(state_dir).append_many(
              [
                  {
                      "type": "handover",
                      "node": "h-duration",
                      "repo": "acct-a/repo-s1",
                      "timestamp": "2026-12-09T10:00:00Z",
                  },
                  {
                      "type": "pr_opened",
                      "node": "h-duration",
                      "repo": "acct-a/repo-s1",
                      "pr_number": 11,
                      "timestamp": "2026-12-09T10:45:00Z",
                  },
                  {
                      "type": "merge",
                      "repo": "acct-a/repo-s1",
                      "pr_number": 11,
                      "status": "merged",
                      "exit_code": 0,
                      "timestamp": "2026-12-09T11:00:00Z",
                  },
              ]
          )
          row = export(state_dir)["handovers"][0]
          # Knock-out: using pr_open (10:45) to merge (11:00) would yield 900s, not 3600s.
          self.assertEqual(row["elapsed_handover_to_merge_s"], 3600.0)

  def test_scenario_open_pr_without_external_merge_stays_unverified(self) -> None:
      with tempfile.TemporaryDirectory() as state_dir:
          Ledger(state_dir).append_many(
              [
                  {
                      "type": "handover",
                      "node": "h-open-only",
                      "repo": "acct-a/repo-s2",
                      "timestamp": "2026-12-09T10:00:00Z",
                  },
                  {
                      "type": "pr_opened",
                      "node": "h-open-only",
                      "repo": "acct-a/repo-s2",
                      "pr_number": 22,
                      "timestamp": "2026-12-09T10:20:00Z",
                  },
              ]
          )
          # Knock-out: counting opened PR as merged would make summary["merged"] == 1.
          self.assertEqual(export(state_dir)["summary"]["merged"], 0)

  def test_scenario_duplicate_merged_receipt_counts_once(self) -> None:
      with tempfile.TemporaryDirectory() as state_dir:
          Ledger(state_dir).append_many(
              [
                  {
                      "type": "handover",
                      "node": "h-dup-once",
                      "repo": "acct-a/repo-s3",
                      "timestamp": "2026-12-09T10:00:00Z",
                  },
                  {
                      "type": "pr_opened",
                      "node": "h-dup-once",
                      "repo": "acct-a/repo-s3",
                      "pr_number": 33,
                      "timestamp": "2026-12-09T10:10:00Z",
                  },
                  {
                      "type": "receipt",
                      "repo": "acct-a/repo-s3",
                      "pr_number": 33,
                      "status": "merged",
                      "exit_code": 0,
                      "timestamp": "2026-12-09T10:30:00Z",
                  },
                  {
                      "type": "merge",
                      "repo": "acct-a/repo-s3",
                      "pr_number": 33,
                      "status": "merged",
                      "exit_code": 0,
                      "timestamp": "2026-12-09T10:30:00Z",
                  },
                  {
                      "type": "merge",
                      "repo": "acct-a/repo-s3",
                      "pr_number": 33,
                      "status": "merged",
                      "exit_code": 0,
                      "timestamp": "2026-12-09T10:35:00Z",
                  },
              ]
          )
          # Knock-out: duplicate receipts would inflate summary["merged"] above 1.
          self.assertEqual(export(state_dir)["summary"]["merged"], 1)

  def test_scenario_rework_counts_review_scope_test_not_operator_errors(self) -> None:
      with tempfile.TemporaryDirectory() as state_dir:
          Ledger(state_dir).append_many(
              [
                  {"type": "handover", "node": "h-rev", "repo": "acct-a/repo-s4", "timestamp": 100},
                  {"type": "claim", "node": "h-rev", "attempt": 1, "fence": 1},
                  {"type": "receipt", "node": "h-rev", "attempt": 1, "fence": 1, "status": "completed", "exit_code": 0},
                  {"type": "reject", "node": "h-rev", "attempt": 1, "fence": 1, "reason": "review_rejected", "status": "rejected"},
                  {"type": "claim", "node": "h-rev", "attempt": 2, "fence": 2},
                  {"type": "handover", "node": "h-scope", "repo": "acct-a/repo-s4", "timestamp": 200},
                  {"type": "claim", "node": "h-scope", "attempt": 1, "fence": 1},
                  {"type": "receipt", "node": "h-scope", "attempt": 1, "fence": 1, "status": "completed", "exit_code": 0},
                  {"type": "reject", "node": "h-scope", "attempt": 1, "fence": 1, "reason": "out_of_scope_change", "status": "rejected"},
                  {"type": "claim", "node": "h-scope", "attempt": 2, "fence": 2},
                  {"type": "handover", "node": "h-test", "repo": "acct-a/repo-s4", "timestamp": 300},
                  {"type": "claim", "node": "h-test", "attempt": 1, "fence": 1},
                  {"type": "receipt", "node": "h-test", "attempt": 1, "fence": 1, "status": "completed", "exit_code": 0},
                  {"type": "reject", "node": "h-test", "attempt": 1, "fence": 1, "reason": "verify_failed", "status": "rejected"},
                  {"type": "claim", "node": "h-test", "attempt": 2, "fence": 2},
                  {"type": "handover", "node": "h-op", "repo": "acct-a/repo-s4", "timestamp": 400},
                  {"type": "claim", "node": "h-op", "attempt": 1, "fence": 1},
                  {"type": "receipt", "node": "h-op", "attempt": 1, "fence": 1, "status": "completed", "exit_code": 0},
                  {"type": "accept", "node": "h-op", "attempt": 1, "fence": 1, "status": "accepted", "exit_code": 0},
                  {"type": "reject", "node": "h-op", "reason": "invalid_branch"},
                  {"type": "reject", "node": "h-op", "reason": "gh_pr_create_failed", "exit_code": 1},
                  {"type": "claim", "node": "h-op", "attempt": 2, "fence": 2},
              ]
          )
          by_id = {row["handover_id"]: row["rework_rounds"] for row in export(state_dir)["handovers"]}
          # Knock-out: treating operator errors as rework would make h-op nonzero.
          self.assertEqual(
              (by_id["h-rev"], by_id["h-scope"], by_id["h-test"], by_id["h-op"]),
              (1, 1, 1, 0),
          )

  def test_scenario_two_handovers_do_not_leak_rework(self) -> None:
      with tempfile.TemporaryDirectory() as state_dir:
          Ledger(state_dir).append_many(
              [
                  {"type": "handover", "node": "h-busy", "repo": "acct-a/repo-s5a", "timestamp": 10},
                  {"type": "claim", "node": "h-busy", "attempt": 1, "fence": 1},
                  {"type": "receipt", "node": "h-busy", "attempt": 1, "fence": 1, "status": "failed", "exit_code": 1},
                  {"type": "claim", "node": "h-busy", "attempt": 2, "fence": 2},
                  {"type": "handover", "node": "h-quiet", "repo": "acct-a/repo-s5b", "timestamp": 20},
                  {"type": "claim", "node": "h-quiet", "attempt": 1, "fence": 3},
                  {"type": "receipt", "node": "h-quiet", "attempt": 1, "fence": 3, "status": "completed", "exit_code": 0},
              ]
          )
          by_id = {row["handover_id"]: row for row in export(state_dir)["handovers"]}
          # Knock-out: shared ledger replay without isolation would add h-busy rework to h-quiet.
          self.assertEqual((by_id["h-busy"]["rework_rounds"], by_id["h-quiet"]["rework_rounds"]), (1, 0))

  def test_scenario_requeued_node_prior_attempt_counts_as_same_handover_rework(self) -> None:
      with tempfile.TemporaryDirectory() as state_dir:
          Ledger(state_dir).append_many(
              [
                  {"type": "handover", "node": "h-req", "repo": "acct-a/repo-s6", "timestamp": 50},
                  {"type": "claim", "node": "h-req", "attempt": 1, "fence": 1},
                  {"type": "receipt", "node": "h-req", "attempt": 1, "fence": 1, "status": "failed", "exit_code": 1},
                  {"type": "release", "node": "h-req", "attempt": 1, "fence": 1, "reason": "requeue"},
                  {"type": "claim", "node": "h-req", "attempt": 2, "fence": 2},
                  {"type": "receipt", "node": "h-req", "attempt": 2, "fence": 2, "status": "completed", "exit_code": 0},
              ]
          )
          # Knock-out: ignoring requeue continuation would leave rework_rounds at 0.
          self.assertEqual(export(state_dir)["handovers"][0]["rework_rounds"], 1)

  def test_scenario_merge_before_handover_not_negative_duration(self) -> None:
      with tempfile.TemporaryDirectory() as state_dir:
          Ledger(state_dir).append_many(
              [
                  {
                      "type": "handover",
                      "node": "h-skew",
                      "repo": "acct-a/repo-s7",
                      "timestamp": "2026-12-09T10:00:00Z",
                  },
                  {
                      "type": "pr_opened",
                      "node": "h-skew",
                      "repo": "acct-a/repo-s7",
                      "pr_number": 77,
                      "timestamp": "2026-12-09T09:55:00Z",
                  },
                  {
                      "type": "merge",
                      "repo": "acct-a/repo-s7",
                      "pr_number": 77,
                      "status": "merged",
                      "exit_code": 0,
                      "timestamp": "2026-12-09T09:58:00Z",
                  },
              ]
          )
          row = export(state_dir)["handovers"][0]
          # Knock-out: naive delta without validation could expose a negative elapsed.
          self.assertIsNone(row["elapsed_handover_to_merge_s"])

  def test_scenario_empty_ledger_cli_exits_zero(self) -> None:
      with tempfile.TemporaryDirectory() as state_dir:
          os.makedirs(state_dir, exist_ok=True)
          self.assertEqual(_run_export_cli(state_dir).returncode, 0)

  def test_scenario_invalid_ledger_line_cli_names_line_and_nonzero_exit(self) -> None:
      with tempfile.TemporaryDirectory() as state_dir:
          path = os.path.join(state_dir, "ledger.jsonl")
          with open(path, "w", encoding="utf-8") as fh:
              fh.write('{"type":"handover","node":"h-ok"}\n')
              fh.write("{ this is not json }\n")
          proc = _run_export_cli(state_dir)
          combined = proc.stderr + proc.stdout
          # Knock-out: nonzero exit without naming the bad line would hide which row broke export.
          self.assertTrue(proc.returncode != 0 and "line 2" in combined)

  def test_scenario_old_ledger_cli_export_drops_worktree_path_and_abs_paths(self) -> None:
      users_wt = "/" + "Us" + "ers/synth-op/orca/wt-1"
      home_item = "/" + "ho" + "me/synth-op/secret-item"
      with tempfile.TemporaryDirectory() as raw_dir:
          state_dir = os.path.realpath(raw_dir)
          old_events = [
              {
                  "type": "handover",
                  "node": users_wt,
                  "graph": "h-cli-safe",
                  "repo": "acct-a/repo-s8",
                  "worktree_path": users_wt,
                  "local_repo": "/opt/repos/acct-a",
                  "timestamp": "2026-12-09T10:00:00Z",
              },
              {
                  "type": "handover",
                  "graph": json.dumps({"item_ref": home_item, "kind": "implement"}),
                  "timestamp": "2026-12-09T10:00:00Z",
              },
              {
                  "type": "submit",
                  "graph": "h-cli-safe",
                  "node_type": "implement",
                  "attempt": 1,
                  "fence": 1,
                  "worktree_path": users_wt,
                  "timestamp": "2026-12-09T10:02:00Z",
              },
              {
                  "type": "pr_opened",
                  "graph": "h-cli-safe",
                  "repo": "acct-a/repo-s8",
                  "pr_number": 88,
                  "worktree_path": users_wt,
                  "timestamp": "2026-12-09T10:05:00Z",
              },
              {
                  "type": "merge",
                  "repo": "acct-a/repo-s8",
                  "pr_number": 88,
                  "status": "merged",
                  "exit_code": 0,
                  "worktree_path": users_wt,
                  "timestamp": "2026-12-09T10:20:00Z",
              },
          ]
          with open(os.path.join(state_dir, "ledger.jsonl"), "w", encoding="utf-8") as fh:
              for ev in old_events:
                  fh.write(json.dumps(ev, separators=(",", ":")) + "\n")
          proc = _run_export_cli(state_dir)
          doc = json.loads(proc.stdout)
          # Knock-out: without path stripping, CLI stdout emits users_wt / home_item as handover_id.
          self.assertTrue(
              proc.returncode == 0
              and [row["handover_id"] for row in doc["handovers"]] == ["h-cli-safe"]
              and doc["handovers"][0]["status"] == "merged"
              and "worktree_path" not in proc.stdout
              and users_wt not in proc.stdout
              and home_item not in proc.stdout
              and "/opt/repos/" not in proc.stdout
          )


if __name__ == "__main__":
    unittest.main()