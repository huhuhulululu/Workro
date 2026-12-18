"""Confirmed release and definite pre-submit refusal with synthetic inputs."""

from pathlib import Path
import unittest

from tests.cli_harness import CliFlowMixin
from workro import cursor_cloud, dispatch, exec_local
from workro.ledger import Ledger


class CursorConfirmedRejectionTests(CliFlowMixin, unittest.TestCase):
    NODE = "impl-1"
    AGENT = "bc_synthetic"

    def setUp(self):
        super().setUp()
        bare = self.root / "remote.git"
        self.git(self.root, "init", "--bare", str(bare))
        self.git(self.repo_dir, "push", str(bare), "HEAD:refs/heads/main")
        self.script = str(self.root / "cursor-dispatch.sh")
        self.write_operator_configs(local_exec={
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: bare.as_uri()},
            "cursor_cloud": {"dispatch_script": self.script},
        })
        self.ledger = Ledger(self.state)
        self.record = exec_local.DispatchRecord(
            node_id=self.NODE, task_id=self.NODE, attempt_id=1, fence=1,
            lane="cursor-cloud", agent="cursor", model="composer-2.5",
            effort="high", account_handle="synthetic", target_repo_key=self.REPO,
            base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Use synthetic data.", node_type="implement", family="cursor",
        )

    def _dispatch(self, code, stdout=""):
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            return exec_local.CommandResult(code, stdout, "")

        result = cursor_cloud.execute_cursor_cloud(
            self.record, placement="cursor_cloud", ledger=self.ledger,
            runner=runner, now=1_700_000_000,
        )
        self.assertEqual([argv[0] for argv in calls], [self.script])
        self.assertEqual(result.exit_code, code)
        return result, self.ledger.read_events(), Path(calls[0][calls[0].index("--prompt-file") + 1])

    def _assert_rejected(self, code, reason):
        result, events, prompt = self._dispatch(code)
        self.assertEqual(result.status, "rejected")
        self.assertEqual(result.reason, reason)
        self.assertIs(result.submitted, False)
        self.assertFalse(result.retryable)
        self.assertFalse(result.slot_kept)
        self.assertEqual([event["type"] for event in events], ["receipt"])
        self.assertEqual(events[0]["state"], "before_submit_point")
        self.assertEqual(events[0]["status"], "submit_not_started")
        self.assertEqual(events[0]["reason"], f"before_submit_point:{reason}")
        self.assertEqual((events[0]["attempt"], events[0]["fence"], events[0]["exit_code"]), (1, 1, code))
        self.assertEqual(dispatch.count_inflight_dispatches(events, "cursor_cloud"), 0)
        self.assertFalse(dispatch.unresolved_write_ahead(events, self.NODE))
        self.assertFalse(cursor_cloud.has_inflight_claim(self.state, self.NODE, self.NODE))
        self.assertFalse(prompt.exists())

    def test_exit_64_rejects_usage_before_submit(self):
        self._assert_rejected(64, "cursor_cloud_usage")

    def test_exit_65_rejects_secret_scan_before_submit(self):
        self._assert_rejected(65, "cursor_cloud_secret_shape")

    def test_exit_66_rejects_egress_gate_before_submit(self):
        self._assert_rejected(66, "cursor_cloud_egress_gate")

    def test_exit_2_keeps_unknown_submit_and_seat(self):
        result, events, _ = self._dispatch(2)
        self.assertEqual((result.status, result.reason), ("unknown_submitted", "cursor_cloud_env"))
        self.assertIsNone(result.submitted)
        self.assertTrue(result.slot_kept)
        self.assertEqual([event["type"] for event in events], ["claim", "submit", "unknown_submitted"])
        self.assertEqual(events[-1]["status"], "needs_you")
        self.assertEqual(dispatch.count_inflight_dispatches(events, "cursor_cloud"), 1)

    def test_exit_0_records_submit_and_keeps_seat(self):
        result, events, _ = self._dispatch(0, self._success_output())
        self.assertEqual((result.status, result.dispatch_id), ("submitted", self.AGENT))
        self.assertIs(result.submitted, True)
        self.assertTrue(result.slot_kept)
        self.assertEqual([event["type"] for event in events], ["claim", "submit"])
        self.assertEqual(dispatch.count_inflight_dispatches(events, "cursor_cloud"), 1)

    def test_exit_64_with_agent_output_keeps_seat(self):
        result, events, _ = self._dispatch(64, self._success_output())
        self.assertEqual(result.status, "unknown_submitted")
        self.assertIsNone(result.submitted)
        self.assertTrue(result.slot_kept)
        self.assertEqual(events[-1]["type"], "unknown_submitted")
        self.assertEqual(dispatch.count_inflight_dispatches(events, "cursor_cloud"), 1)

    def _success_output(self):
        return f"agent={self.AGENT} branch=workro/{self.NODE} url=https://example.invalid/agent\n"
