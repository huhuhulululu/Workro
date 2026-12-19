"""A retry after a known failed attempt re-binds to the current main and dispatches a new gate."""

import json
import os
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from tests import test_s9_ship_fix
from tests.test_ship import BASE, CHANGE, HEAD, MAIN, OTHER, REPO, RUN, SQUASH

NEXT_MAIN = "9" * 40
DISPATCH = f"repos/{REPO}/actions/workflows/merge-gate.yml/dispatches"
RUN_PATH = re.compile(rf"repos/{re.escape(REPO)}/actions/runs/([0-9]+)")


class ShipMainMoved(unittest.TestCase):
    def setUp(self):
        self.fix = test_s9_ship_fix.ShipFix()
        self.addCleanup(self.fix.doCleanups)
        self.fix.setUp()
        self.cli = self.fix.cli
        self.fix.install_stubs()
        self.generic_git()
        self.outcomes = []
        self.runs = {}
        self.run_reads = []
        self.gh = self.cli.gh
        self.cli.gh = self.hosted_gates

    def generic_git(self):
        # The precheck script reads the snapshot's merge tree against whichever main is bound.
        path = self.cli.root / "git"
        stub = path.read_text(encoding="utf-8")
        for old in (f"merge-tree --write-tree {MAIN} {HEAD}", f"rev-list --reverse {MAIN}..{HEAD}"):
            self.assertIn(old, stub)
            stub = stub.replace(old, old.replace(MAIN, '"*"'))
        path.write_text(stub, encoding="utf-8")

    def hosted_gates(self, args, payload):
        """Give each dispatch its own run ID, bound to the main it was dispatched for."""
        if args[:2] == ["run", "download"]:
            self.assertIn(int(args[2]), self.runs)
            (Path(args[args.index("-D") + 1]) / "merge-gate-record").write_text(
                f"{self.cli.gate_tree}\n7 passed in 1.00s\n3 passed in 2.00s\nleak=0\nsuite_seconds=3\n", encoding="utf-8")
            return b""
        if args[0] == "api" and args[1] == DISPATCH:
            self.gh(args, payload)
            run_id = RUN + len(self.runs)
            conclusion = self.outcomes.pop(0) if self.outcomes else "success"
            self.runs[run_id] = dict(self.cli.run, id=run_id, head_sha=self.cli.dispatches[-1]["base_sha"],
                                     conclusion=conclusion)
            return {"workflow_run_id": run_id}
        match = RUN_PATH.fullmatch(args[1]) if args[0] == "api" else None
        if match:
            self.run_reads.append(int(match[1]))
            self.cli.gate_reads += 1
            self.cli.interrupt("gate")
            return self.runs[int(match[1])]
        return self.gh(args, payload)

    def move_main(self, main):
        self.cli.main = self.cli.parent = main
        self.cli.ancestry.add((BASE, main))
        self.cli.merge_bases[main, HEAD] = BASE

    def record(self):
        path, = self.cli.state.rglob(f"ship-{HEAD}.json")
        return json.loads(path.read_text(encoding="utf-8"))

    def merge_refused_after_main_moved(self, main):
        self.cli.merge_result = "open"
        self.fix.merge_exit = 9
        self.fix.after_merge = lambda: self.move_main(main)
        self.cli.refuse("merge_failed")
        self.assertEqual(self.fix.phase(), "commented")
        self.fix.after_merge = None
        self.cli.merge_result = "merged"
        self.fix.merge_exit = 0

    def assert_completed(self, main, run_id, mail):
        record = self.record()
        self.assertEqual(record["phase"], "complete")
        self.assertEqual((record["binding"]["main"], record["run_id"]), (main, run_id))
        self.assertNotIn("outcome", record)
        self.assertEqual(self.cli.merges[-1], ["7", HEAD, "--run", str(run_id)])
        self.assertIn(f"gate_run={run_id}\nmerge_commit={SQUASH}\n", mail)
        self.assertEqual(self.cli.statuses[-1]["state"], "success")

    def test_m1_merge_refused_after_main_moved_rebinds(self):
        self.merge_refused_after_main_moved(OTHER)
        mail = self.cli.success()
        self.assertEqual(self.cli.dispatches, [{"base_sha": base, "head_shas": HEAD} for base in (MAIN, OTHER)])
        self.assertEqual(len(self.cli.merges), 2)
        self.assert_completed(OTHER, RUN + 1, mail)

    def test_m2_red_second_gate_then_rebinds_again(self):
        self.outcomes = ["success", "failure"]
        self.merge_refused_after_main_moved(OTHER)
        self.cli.refuse("gate_failed")
        self.assertEqual(len(self.cli.dispatches), 2)
        self.assertEqual(len(self.cli.merges), 1)
        record = self.record()
        self.assertEqual((record["run_id"], record["outcome"], record["binding"]["main"]),
                         (RUN + 1, "gate_failed", OTHER))
        self.move_main(NEXT_MAIN)
        mail = self.cli.success()
        self.assertEqual([item["base_sha"] for item in self.cli.dispatches], [MAIN, OTHER, NEXT_MAIN])
        self.assertEqual(len(self.cli.merges), 2)
        self.assert_completed(NEXT_MAIN, RUN + 2, mail)

    def test_m3_merging_keeps_recorded_main(self):
        # The squash landed although the script failed: recovery verifies it on the recorded main.
        self.fix.merge_exit = 9
        self.cli.refuse("merge_failed")
        self.assertEqual(self.fix.phase(), "merging")
        self.assertEqual(self.cli.main, SQUASH)
        mail = self.cli.success()
        self.assertEqual((len(self.cli.dispatches), len(self.cli.merges)), (1, 1))
        self.assert_completed(MAIN, RUN, mail)

    def test_m3_merging_with_open_pr_stays_unverified(self):
        self.cli.merge_result = "open"
        self.fix.merge_exit = 9
        gh = self.cli.gh

        def failed_read(args, payload):
            if args[1] == f"repos/{REPO}/pulls/7" and self.cli.merges:
                return b""
            return gh(args, payload)

        self.cli.gh = failed_read
        self.cli.refuse("merge_failed")
        self.assertEqual(self.fix.phase(), "merging")
        self.cli.gh = gh
        self.move_main(OTHER)
        self.cli.refuse("merge_unverified")
        self.assertEqual(self.fix.phase(), "merging")
        self.assertEqual(self.record()["binding"]["main"], MAIN)
        self.assertEqual((len(self.cli.dispatches), len(self.cli.merges)), (1, 1))

    def test_m4_interrupted_gate_then_main_moved_rebinds(self):
        self.cli.interrupt_at("gate")
        self.move_main(OTHER)
        mail = self.cli.success()
        self.assertEqual(self.cli.dispatches, [{"base_sha": base, "head_shas": HEAD} for base in (MAIN, OTHER)])
        self.assertEqual(len(self.cli.merges), 1)
        self.assert_completed(OTHER, RUN + 1, mail)

    def red_gate_then_retry(self, conclusion):
        self.outcomes = [conclusion]
        self.cli.refuse("gate_failed")
        self.assertEqual((len(self.cli.dispatches), self.cli.merges), (1, []))
        self.assertEqual(self.record()["outcome"], "gate_failed")

    def test_m5_red_gate_retry_dispatches_new_gate(self):
        self.red_gate_then_retry("failure")
        mail = self.cli.success()
        self.assertEqual(self.cli.dispatches, [{"base_sha": MAIN, "head_shas": HEAD}] * 2)
        self.assertEqual(len(self.cli.merges), 1)
        self.assert_completed(MAIN, RUN + 1, mail)

    def test_m6_cancelled_gate_retry_dispatches_new_gate(self):
        self.red_gate_then_retry("cancelled")
        mail = self.cli.success()
        self.assertEqual(self.cli.dispatches, [{"base_sha": MAIN, "head_shas": HEAD}] * 2)
        self.assertEqual(len(self.cli.merges), 1)
        self.assert_completed(MAIN, RUN + 1, mail)

    def test_m7_rerun_of_red_gate_is_not_the_gate(self):
        self.red_gate_then_retry("failure")
        self.runs[RUN].update(run_attempt=2, conclusion="success")
        reads = len(self.run_reads)
        mail = self.cli.success()
        self.assertNotIn(RUN, self.run_reads[reads:])
        self.assertEqual(len(self.cli.dispatches), 2)
        self.assert_completed(MAIN, RUN + 1, mail)

    def test_m7_rerun_without_recorded_outcome_is_refused(self):
        # The run_attempt 1 rule is unchanged when the red result was never recorded.
        self.cli.interrupt_at("gate")
        self.runs[RUN].update(run_attempt=2, conclusion="success")
        self.cli.refuse("run_binding_mismatch")
        self.assertEqual((len(self.cli.dispatches), self.cli.merges), (1, []))

    def state_files(self):
        return {path: path.read_bytes() for path in self.cli.state.rglob("*") if path.is_file()}

    def test_check_only_refuses_recorded_red_gate(self):
        # The read-only preflight reads the recorded gate; only a real retry re-binds.
        self.red_gate_then_retry("failure")
        before = self.state_files()
        statuses = len(self.cli.statuses)
        result = self.cli.invoke(check_only=True)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("gate_failed", result.stderr)
        self.move_main(OTHER)
        result = self.cli.invoke(check_only=True)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("main_moved", result.stderr)
        self.assertEqual(self.state_files(), before)
        self.assertEqual((len(self.cli.dispatches), len(self.cli.statuses)), (1, statuses))
        mail = self.cli.success()
        self.assertEqual([item["base_sha"] for item in self.cli.dispatches], [MAIN, OTHER])
        self.assert_completed(OTHER, RUN + 1, mail)

    def test_failed_rebind_write_reports_failure_status(self):
        self.cli.interrupt_at("gate")
        self.move_main(OTHER)
        journal, = self.cli.state.rglob(f"ship-{HEAD}.json")
        before = journal.read_bytes()
        replace = os.replace

        def refuse_journal(source, target, *args, **kwargs):
            if Path(target).name == f"ship-{HEAD}.json":
                raise PermissionError("synthetic read-only journal directory")
            return replace(source, target, *args, **kwargs)

        with patch.object(os, "replace", refuse_journal):
            result = self.cli.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertIn("ship_unverified", result.stderr)
        self.assertEqual((self.cli.statuses[-1]["state"], self.cli.statuses[-1]["description"]),
                         ("failure", "ship_unverified"))
        self.assertEqual(journal.read_bytes(), before)
        self.assertEqual(len(self.cli.dispatches), 1)
        mail = self.cli.success()
        self.assertEqual([item["base_sha"] for item in self.cli.dispatches], [MAIN, OTHER])
        self.assert_completed(OTHER, RUN + 1, mail)

    def test_g3_refusals_survive_a_stale_record(self):
        for case, reason in (("threads", "unresolved_threads"), ("scope", "out_of_scope_file"),
                             ("base", "task_base_not_in_main")):
            with self.subTest(case=case):
                self.cli.state = self.cli.root / case
                self.cli.dispatches.clear()
                self.runs.clear()
                self.cli.paths[:] = [CHANGE]
                self.move_main(MAIN)
                self.fix.install_stubs()
                self.generic_git()
                self.cli.interrupt_at("gate")
                self.move_main(OTHER)
                if case == "threads":
                    self.fix.install_stubs(resolved=False)
                    self.generic_git()
                elif case == "scope":
                    self.cli.paths.append("src/other.py")
                else:
                    self.cli.ancestry.discard((BASE, OTHER))
                result = self.cli.invoke()
                self.assertEqual(result.returncode, 1)
                self.assertIn(reason, result.stderr)
                if case != "base":
                    self.assertEqual(self.cli.statuses[-1]["description"], reason)
                self.assertEqual(len(self.cli.dispatches), 1)
                record = self.record()
                self.assertEqual((record["binding"]["main"], record["run_id"]), (MAIN, RUN))

if __name__ == "__main__":
    unittest.main()
