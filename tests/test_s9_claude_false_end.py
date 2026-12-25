"""Exercise late Claude writer pushes through dispatch, collection and the ledger."""

import json
import unittest

from tests import test_claude_cloud as cc
from tests import test_s9_claude_cloud_ask as ask
from workro import cursor_cloud, exec_local, remote_dispatch
from workro.ledger import Ledger


class ClaudeFalseEndTests(cc.ClaudeCloudAdapterTests):
    def _collect_with_tip(self, *, status="ended", initial_tip=None, pushed_at=None,
                          diff=ask._SRC_ROW, attempt_budget=1400.0, collect_timeout=1000.0):
        config = self.config_dir / "local-exec.json"
        doc = json.loads(config.read_text(encoding="utf-8"))
        doc["claude_cloud"]["deadline_s"] = attempt_budget
        config.write_text(json.dumps(doc), encoding="utf-8")

        started_at = 1700000000.0
        collected_at = started_at + 10.0
        ledger = Ledger(str(self.root / "false-end-state"))
        node = "fixture-writer"
        captured = []
        result = cursor_cloud.execute_cursor_cloud(
            self._record(node_id=node, task_id=node), placement="claude_cloud", ledger=ledger,
            config_dir=self.config_dir, now=started_at, runner=self._spec_capturing_runner(captured),
        )
        self.assertEqual(result.status, "submitted", result.reason)
        spec = captured[0]
        self._write_session(ledger.state_dir, result.dispatch_id, status)

        polls = []
        mono, sleep = self._clock(0.0)
        current = {"sha": initial_tip}
        branch = spec["branch_out"]
        run_git = self._session_git(branch=branch, trailer=spec["attempt_uuid"], current=current)

        def git_runner(cmd, **kwargs):
            if "ls-remote" in cmd and cmd[-1] == f"refs/heads/{branch}":
                polls.append(mono())
                if pushed_at is not None and mono() >= pushed_at:
                    current["sha"] = cc._SHA_A
                if current["sha"] is None:
                    return exec_local.CommandResult(0, "", "")
            if "diff" in cmd:
                return exec_local.CommandResult(0, diff, "")
            return run_git(cmd, **kwargs)

        collected = cursor_cloud.collect_cursor_cloud(
            result, ledger=ledger, placement="claude_cloud", config_dir=self.config_dir,
            timeout_s=collect_timeout, poll_s=100.0, git_runner=git_runner, now=collected_at,
            sleep_fn=sleep, monotonic_fn=mono,
        )
        events = ledger.read_events()
        receipt, = [ev for ev in events if ev.get("type") == "receipt" and ev.get("node") == node]
        return collected, receipt, polls, mono(), events, node

    def test_e1_ended_receipt_adopts_late_delivery(self):
        result, receipt, polls, _, _, _ = self._collect_with_tip(pushed_at=700.0)
        self.assertEqual((result.outcome, result.commit), ("pushed", cc._SHA_A))
        self.assertEqual(receipt["reason"], "pushed")
        self.assertEqual(polls[-3:], [700.0, 800.0, 800.0])

    def test_e2_ended_receipt_without_branch_spends_remaining_attempt_budget(self):
        result, receipt, polls, elapsed, _, _ = self._collect_with_tip(attempt_budget=900.0)
        self.assertGreater(len(polls), 1)
        reason = "claude_cloud_no_delivery:session=ended:branch_sha=absent"
        self.assertEqual((result.outcome, result.reason, receipt["reason"]), ("failed", reason, reason))
        self.assertEqual((elapsed, polls[-1]), (890.0, 890.0))

    def test_e3_ended_receipt_with_stale_tip_spends_collect_timeout(self):
        result, receipt, polls, elapsed, _, _ = self._collect_with_tip(initial_tip=self.base_sha)
        self.assertGreater(len(polls), 1)
        reason = f"claude_cloud_no_delivery:session=ended:branch_sha={self.base_sha}"
        self.assertEqual((result.outcome, result.reason, receipt["reason"]), ("failed", reason, reason))
        self.assertEqual((elapsed, polls[-1]), (1000.0, 1000.0))

    def test_e4_running_receipt_without_branch_still_times_out(self):
        result, receipt, polls, elapsed, _, _ = self._collect_with_tip(status="running")
        self.assertEqual((result.outcome, result.reason, result.exit_code),
                         ("timeout", "claude_cloud_collect_timeout", 124))
        self.assertEqual((receipt["status"], receipt["reason"]), ("backpressure", result.reason))
        self.assertEqual((elapsed, polls[-1]), (1000.0, 1000.0))

    def test_e7_ended_receipt_routes_late_ask_only_branch(self):
        result, receipt, polls, _, events, node = self._collect_with_tip(pushed_at=900.0, diff=ask._ASK_ROW)
        self.assertEqual((result.outcome, result.reason, result.commit), ("needs_human", "needs_human", None))
        pointer = f"question in CLOUD_ASK.md on branch {result.branch} at {cc._SHA_A}"
        self.assertEqual((receipt["status"], receipt["ask_lines"]), ("needs_human", [pointer]))
        self.assertEqual(remote_dispatch.latest_ask_lines(events, node), [pointer])
        # The strict read after the ended answer sees the question's commit again and proves the end.
        self.assertEqual(polls[-3:], [800.0, 900.0, 900.0])
        self.assertEqual([ev["type"] for ev in events[events.index(receipt):]], ["receipt", "worker_release"])


for _name in dir(cc.ClaudeCloudAdapterTests):
    if _name.startswith("test_"):
        setattr(ClaudeFalseEndTests, _name, None)


if __name__ == "__main__":
    unittest.main()
