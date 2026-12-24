"""A possible cloud launch blocks another lane for the same task and node."""
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from tests._helpers_accept_exec import _FakeEnv, _make_valid_dispatch
from workro import exec_local, remote_dispatch


def write_cloud_claim(state_dir, task, node, attempt=1):
    path = Path(state_dir) / "cursor_claims" / task / node / "in-flight.json"
    path.parent.mkdir(parents=True)
    claim = dict(state="write_ahead", node=node, task=task, attempt=attempt,
                 entry=exec_local._entry_binding_tag("fixture"))
    path.write_text(json.dumps(claim), encoding="utf-8")
    return path


class ClaimHoldTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = _FakeEnv(Path(os.path.realpath(tmp.name)))
        self.record = exec_local.validate_dispatch(
            _make_valid_dispatch(node_id="job-1-impl", task_id="job", attempt_id=2),
            config_dir=self.env.config_dir,
        )
        self.runner = Mock(return_value=exec_local.CommandResult(returncode=1, stdout=""))
        self.options = dict(ledger=self.env.ledger, config_dir=self.env.config_dir, runner=self.runner)

    def assert_blocked(self, result):
        self.assertEqual((result.status, result.reason), ("rejected", "prior_attempt_pending_claim"))
        self.assertFalse(result.submitted)
        self.assertTrue(result.slot_kept)
        self.runner.assert_not_called()
        self.assertEqual(self.env.ledger.read_events(), [])

    def test_cloud_claim_blocks_local_and_remote_launch(self):
        write_cloud_claim(self.env.state_dir, self.record.task_id, self.record.node_id)
        with self.subTest(lane="local"):
            self.assert_blocked(exec_local.execute_local(self.record, **self.options))

        remote = replace(self.record, lane=remote_dispatch.AGY_CLOUD_LANE, agent="agy",
                         family="google", model="gemini-2.5-pro")
        path = self.env.config_dir / "local-exec.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["remote_dispatch_by_lane"] = {remote.lane: dict(
            script=str(self.env.bin_dir / "dispatch"), where="cloud", worktree=f"path:{self.env.repo_dir}",
        )}
        path.write_text(json.dumps(config), encoding="utf-8")
        with self.subTest(lane="remote"):
            result = remote_dispatch.execute_remote(remote, placement="agy_cloud", git_runner=self.runner, **self.options)
            self.assert_blocked(result)

    def test_claim_path_lookup_error_blocks_launch(self):
        # A file in place of the node directory makes lstat fail even for a privileged test runner.
        task = self.env.state_dir / "cursor_claims" / self.record.task_id
        task.mkdir(parents=True)
        (task / self.record.node_id).touch()
        self.assert_blocked(exec_local.execute_local(self.record, **self.options))

    def test_claim_must_match_both_task_and_node(self):
        write_cloud_claim(self.env.state_dir, "other", self.record.node_id)
        write_cloud_claim(self.env.state_dir, self.record.task_id, "other-impl")
        result = exec_local.execute_local(self.record, pre_submit_check=lambda: "reached_pre_submit", **self.options)
        self.assertEqual(result.reason, "reached_pre_submit")
        self.runner.assert_not_called()
