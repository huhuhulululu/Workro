"""A dispatch refused before the submit point with pool_cap_reached waits for a local slot under the capacity deadline.

Drives the real bin/workro-run against the fake workro/orca stubs from tests/test_workro_run.py. A thin wrapper in
front of the fake workro answers chosen dispatch calls the way dispatch does when exec_local finds the host
reservation pool full: rc 1, status backpressure, a before_submit_point receipt, and the matching ledger row.
All names, paths and identifiers are synthetic.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
import unittest

from tests.test_workro_run import TIP_SHA, _WorkroRunDriverBase, _write_exec

WRAPPER_TEMPLATE = '''#!{python}
import json, os, sys, time
from pathlib import Path

cfg = json.loads(Path({cfg_file!r}).read_text(encoding="utf-8"))
argv = sys.argv[1:]
state_dir = argv[1] if argv[:1] == ["--state-dir"] else None
args = argv[2:] if state_dir else argv
node = args[1] if len(args) > 1 else None
rule = cfg.get(node) if args[:1] == ["dispatch"] else None
if rule:
    ledger = Path(state_dir) / "ledger.jsonl"
    wait_for = rule.get("after_submit_of")
    until = time.monotonic() + 20
    while wait_for and time.monotonic() < until:
        rows = [json.loads(ln) for ln in ledger.read_text(encoding="utf-8").splitlines() if ln.strip()] if ledger.exists() else []
        if any(r.get("type") == "submit" and r.get("node") == wait_for for r in rows):
            break
        time.sleep(0.01)
    counter = Path({count_dir!r}) / (node + ".refusals")
    seen = int(counter.read_text(encoding="utf-8")) if counter.exists() else 0
    limit = rule.get("refusals")
    if limit is None or seen < limit:
        counter.write_text(str(seen + 1), encoding="utf-8")
        with Path({log_file!r}).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(["dispatch", node, "refused", time.monotonic()]) + "\\n")
        reason, status = rule.get("reason", "pool_cap_reached"), rule.get("status", "backpressure")
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({{"type": "receipt", "node": node, "lane": "lane-synth-local", "attempt": 1,
                                  "state": "before_submit_point", "status": status,
                                  "reason": "before_submit_point:" + reason, "readings_state": "exhausted"}}) + "\\n")
        print(json.dumps({{"dispatched": False, "dispatch_outcome": "dispatch_failed", "status": status, "submitted": False,
                          "retryable": True, "slot_kept": False, "node_id": node, "reason": reason,
                          "receipt": {{"kind": "before_submit_point", "node_id": node, "reached_submit_point": False,
                                      "submitted": False, "reason": reason}}}}))
        raise SystemExit(1)
os.execv({inner!r}, [{inner!r}, *argv])
'''

PRIMARY, SECONDARY, WRITER = "t1-rev-blind_primary", "t1-rev-blind_secondary", "t1-impl"


class PoolCapWaitTests(_WorkroRunDriverBase, unittest.TestCase):
    def _refuse(self, rules: dict, **stub_kwargs) -> None:
        """Rewrite the stubs, then put the pool-cap wrapper in front of the fake workro."""
        self._write_stubs(**stub_kwargs)
        inner = self.stub_bin / "workro-inner"
        (self.stub_bin / "workro").replace(inner)
        rules_file, self.refusal_log = self.tmp / "pool-rules.json", self.tmp / "pool-refusals.log"
        rules_file.write_text(json.dumps(rules), encoding="utf-8")
        _write_exec(self.stub_bin / "workro", WRAPPER_TEMPLATE.format(
            python=sys.executable, cfg_file=str(rules_file), count_dir=str(self.tmp),
            log_file=str(self.refusal_log), inner=str(inner)))

    def _refusals(self, node: str) -> int:
        return sum(1 for row in self._read_log(self.refusal_log) if row[1] == node)

    def _ledger(self) -> list[dict]:
        return self._read_log(self.state_dir / "ledger.jsonl")

    def test_a1_second_seat_waits_for_a_pool_slot_and_the_run_ends_with_two_verdicts(self):
        # Live shape: the primary seat is submitted and stays in flight; the second seat's first dispatch is refused.
        self._refuse({SECONDARY: {"refusals": 2, "after_submit_of": PRIMARY}}, orca_overrides={"primary_wait": "secondary"})
        process = self._run_driver(["--risk", "high", "--no-rework", "--timeout", "20"], process_timeout=120)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertNotIn("pool_cap_reached", process.stderr)
        self.assertEqual(self._refusals(SECONDARY), 2)
        calls = self._read_log(self.workro_log)
        self.assertEqual([c[1] for c in calls if c[0] == "dispatch"].count(SECONDARY), 1)
        # Each resubmission routes again before it dispatches again.
        self.assertGreaterEqual([c[1] for c in calls if c[0] == "route"].count(SECONDARY), 3)
        events = self._ledger()
        primary_submit = next(i for i, e in enumerate(events) if e.get("type") == "submit" and e.get("node") == PRIMARY)
        first_refusal = next(i for i, e in enumerate(events) if e.get("node") == SECONDARY and e.get("type") == "receipt")
        self.assertLess(primary_submit, first_refusal)
        verdicts = [e["node"] for e in events if e.get("type") == "receipt" and e.get("status") == "completed" and e.get("report_path")]
        self.assertCountEqual(verdicts, [PRIMARY, SECONDARY])
        self.assertFalse(any(e.get("type") == "dispatch_failed" for e in events))
        self.assertEqual([c[1] for c in calls if c[0] == "accept"], [PRIMARY, SECONDARY, WRITER])
        self.assertEqual(calls[-1][:2], ["open-pr", WRITER])

    def test_a2_pool_full_for_the_whole_deadline_fails_naming_pool_cap(self):
        self._refuse({SECONDARY: {"refusals": None}})
        started = time.monotonic()
        process = self._run_driver(["--risk", "high", "--no-rework", "--timeout", "2"], process_timeout=120)
        self.assertEqual(process.returncode, 1, process.stderr)
        line = next(ln for ln in process.stderr.splitlines() if ln.startswith(f"workro-run: dispatch {SECONDARY} failed"))
        self.assertIn("pool_cap_reached", line)
        self.assertGreater(self._refusals(SECONDARY), 1)
        self.assertLess(time.monotonic() - started, 60)
        calls = self._read_log(self.workro_log)
        self.assertNotIn(["dispatch", SECONDARY], [c[:2] for c in calls])
        self.assertFalse(any(c[0] in ("accept", "open-pr") for c in calls))

    def test_a3_implement_dispatch_waits_for_a_pool_slot(self):
        self._refuse({WRITER: {"refusals": 1}})
        process = self._run_driver(["--no-rework"], process_timeout=120)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(self._refusals(WRITER), 1)
        calls = self._read_log(self.workro_log)
        self.assertEqual([c[1] for c in calls if c[0] == "route"].count(WRITER), 2)
        self.assertEqual([c[1] for c in calls if c[0] == "dispatch"].count(WRITER), 1)
        self.assertEqual(calls[-1][:2], ["open-pr", WRITER])
        commits = [e for e in self._ledger() if e.get("node") == WRITER and e.get("commit") == TIP_SHA]
        self.assertTrue(commits)

    def test_a4_other_before_submit_reason_fails_at_once(self):
        self._refuse({WRITER: {"refusals": None, "reason": "worker_launch_failed", "status": "before_submit_point"}})
        process = self._run_driver(["--no-rework"], process_timeout=120)
        self.assertEqual(process.returncode, 1, process.stderr)
        self.assertIn(f"workro-run: dispatch {WRITER} failed (rc=1): worker_launch_failed", process.stderr)
        self.assertNotIn("pool_cap_reached", process.stderr)
        self.assertEqual(self._refusals(WRITER), 1)
        calls = self._read_log(self.workro_log)
        self.assertEqual([c[1] for c in calls if c[0] == "route"].count(WRITER), 1)
        self.assertFalse(any(c[0] in ("report", "accept", "open-pr") for c in calls))


if __name__ == "__main__":
    unittest.main()
