"""A writer may have started even though its submit is missing."""
from contextlib import redirect_stderr
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests._helpers_accept_exec import _FakeEnv, _make_valid_dispatch
from tests._helpers_s1b_entry import pause_after_drive
from tests.test_s1b_wait import REPO, _FakeClock, _WaitDeps
from workro import cursor_cloud, entry, exec_local, host_reservations, remote_dispatch
from workro.ledger import Ledger


def write_cloud_claim(state_dir, task, node, attempt=1):
    path = Path(state_dir) / "cursor_claims" / task / node / "in-flight.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    claim = dict(state="write_ahead", node=node, task=task, attempt=attempt,
                 entry=exec_local._entry_binding_tag("fixture"))
    path.write_text(json.dumps(claim), encoding="utf-8")
    return path


@mock.patch.object(entry, "_drive", pause_after_drive)
class ClaimWaitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.deps = _WaitDeps(self.root, self.root / "config", self.root / "repo", clock=_FakeClock(),
                              specs=[], base_sha_fn=lambda: "b" * 40, deadline=0)
        self.peer = self.journal("earlier", 1)
        self.own = self.journal("later", 2)
        self.deps.announce_state_dir(self.peer["state_dir"])
        self.ledger = Ledger(self.peer["state_dir"])
        self.node = "earlier-1-impl"
        self.basis = dict(node=self.node, graph=self.node, node_type="implement", attempt=1,
                          placement="cursor_cloud", fence=1)
        self.claim = dict(self.basis, type="claim", state="write_ahead", status="write_ahead")
        self.submit = dict(self.basis, type="submit", status="submitted", sample_ref="ctx_fixture")

    def journal(self, run, started):
        directory = self.root / "entry" / run
        engine = directory / "engine"
        engine.mkdir(parents=True)
        spec = directory / "work.spec.json"
        entry._write_json(spec, dict(allowed_files=["shared.py"], risk="normal"))
        return dict(run=run, repo=REPO, phase="drive", status="running", reason="", started_at=started,
                    state_dir=str(engine), plan_dir=str(directory / "plan"), specs=[str(spec)],
                    base_sha="a" * 40, children=[], merges={}, deferred=[])

    def resume(self, reason):
        for journal in (self.peer, self.own):
            entry._write_json(self.root / "entry" / journal["run"] / "journal.json", journal)
        with redirect_stderr(io.StringIO()) as err:
            result = entry.resume("later", state_root=self.root, deps=self.deps)
        self.assertEqual(result["reason"], reason, result)
        return err.getvalue()

    def assert_held(self):
        message = self.resume("awaiting_files")
        self.assertIn("dead run earlier", message)
        self.assertIn(f"node={self.node} launch result unknown", message)
        self.assertFalse(self.deps.drive_journals)

    def test_dead_peer_write_ahead(self):
        self.ledger.append(self.claim)
        self.assert_held()

    def test_dead_peer_cloud_claim_only(self):
        write_cloud_claim(self.ledger.state_dir, self.node, self.node)
        self.assert_held()
        self.assertFalse(Path(self.ledger.path).exists())

    def test_refused_peer_write_ahead(self):
        self.peer["status"] = "refused"
        self.ledger.append(self.claim)
        self.assert_held()

    def test_refused_peer_cloud_claim_only(self):
        self.peer["status"] = "refused"
        write_cloud_claim(self.ledger.state_dir, self.node, self.node)
        self.assert_held()

    def test_unknown_launch_appearing_during_wait_is_reported_once(self):
        def launch(poll, seconds):
            if poll == 1:
                write_cloud_claim(self.ledger.state_dir, self.node, self.node)

        self.deps.wait_deadline = 15
        self.deps._on_sleep = launch
        with self.deps.lock(Path(self.ledger.state_dir).parent):
            message = self.resume("awaiting_files")
        self.assertEqual(message.count(f"node={self.node} launch result unknown"), 1)

    def test_submit_not_started_resolves_ledger_claim_only(self):
        self.ledger.append_many([self.claim, dict(self.basis, type="receipt", state="before_submit_point",
                                                  status="submit_not_started")])
        self.resume("awaiting_ship")

    def test_same_attempt_refusal_cannot_resolve_a_new_cloud_claim(self):
        self.ledger.append(dict(self.basis, type="route"))
        receipt = dict(self.basis, type="receipt", state="before_submit_point")
        del receipt["fence"]
        for status, code in (("backpressure", 8), ("submit_not_started", 1), ("before_submit_point", 1)):
            with self.subTest(status=status):
                self.ledger.append(dict(receipt, status=status, exit_code=code))
                write_cloud_claim(self.ledger.state_dir, self.node, self.node)
                self.assert_held()

    def test_only_a_matching_submit_supersedes_a_cloud_claim(self):
        self.ledger.append_many([self.claim, self.submit])
        self.assertNotIn("launch result unknown", self.resume("awaiting_files"))
        self.ledger.append_terminal_receipt(
            dict(self.submit, type="receipt", state="completed", status="completed", exit_code=0, commit="a" * 40),
            release_reason="completed",
        )
        self.resume("awaiting_ship")
        path = write_cloud_claim(self.ledger.state_dir, self.node, self.node)
        self.resume("awaiting_ship")
        for content in ('{"attempt": 2}', '{}', '{', '{"attempt": true}'):
            with self.subTest(claim=content):
                path.write_text(content, encoding="utf-8")
                self.assertIn(f"node={self.node} launch result unknown", self.resume("awaiting_files"))

    def test_submit_for_another_task_does_not_resolve_claim(self):
        self.ledger.append(self.submit)
        write_cloud_claim(self.ledger.state_dir, "other", self.node)
        self.assert_held()

    def test_legacy_submit_identifies_attempt_by_node(self):
        del self.submit["graph"]
        self.ledger.append(self.submit)
        write_cloud_claim(self.ledger.state_dir, self.node, self.node)
        self.assertNotIn("launch result unknown", self.resume("awaiting_files"))

    def test_non_writers_do_not_hold(self):
        for kind in ("review", "vm_accept"):
            node = f"{kind}-1-impl"
            self.ledger.append(dict(self.claim, node=node, node_type=kind))
            write_cloud_claim(self.ledger.state_dir, self.node, node)
        self.resume("awaiting_ship")

    def test_disjoint_files_do_not_block(self):
        self.ledger.append(self.claim)
        entry._write_json(Path(self.peer["specs"][0]), dict(allowed_files=["other.py"]))
        self.resume("awaiting_ship")

    def test_submit_replaces_file_between_observations(self):
        claim = write_cloud_claim(self.ledger.state_dir, self.node, self.node)

        def publish_after_first_read(read):
            def snapshot(state_dir, *args):
                result = read(state_dir, *args)
                if str(state_dir) == self.ledger.state_dir and claim.exists():
                    self.ledger.append(self.submit)
                    claim.unlink()
                return result
            return snapshot

        read_ledger = publish_after_first_read(host_reservations._read_ledger_events_readonly)
        read_claim = publish_after_first_read(cursor_cloud.has_inflight_claim)
        with mock.patch.object(host_reservations, "_read_ledger_events_readonly", read_ledger), \
                mock.patch.object(cursor_cloud, "has_inflight_claim", read_claim):
            self.assertNotIn("launch result unknown", self.resume("awaiting_files"))
        self.assertFalse(claim.exists())

    def test_own_possible_launch_skips_wait_and_keeps_base(self):
        self.ledger.append(self.claim)
        self.own["reason"] = "awaiting_files"
        node = "later-1-impl"
        path = write_cloud_claim(self.own["state_dir"], node, node)
        self.resume("awaiting_ship")
        path.unlink()
        Ledger(self.own["state_dir"]).append(dict(self.claim, node=node, graph=node))
        self.resume("awaiting_ship")
        self.assertEqual(self.deps.calls, [("drive", "later", "a" * 40)] * 2)


class ClaimDispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = _FakeEnv(Path(os.path.realpath(tmp.name)))
        self.record = exec_local.validate_dispatch(
            _make_valid_dispatch(node_id="job-1-impl", task_id="job", attempt_id=2),
            config_dir=self.env.config_dir,
        )
        self.runner = mock.Mock(return_value=exec_local.CommandResult(returncode=1, stdout=""))
        self.options = dict(ledger=self.env.ledger, config_dir=self.env.config_dir, runner=self.runner)

    def assert_blocked(self, result):
        self.assertEqual((result.status, result.reason), ("rejected", "prior_attempt_pending_claim"))
        self.assertFalse(result.submitted)
        self.assertTrue(result.slot_kept)
        self.runner.assert_not_called()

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
        self.assertEqual(self.env.ledger.read_events(), [])

    def test_claim_still_blocks_dispatch_after_submit(self):
        write_cloud_claim(self.env.state_dir, self.record.task_id, self.record.node_id)
        self.env.ledger.append(dict(type="submit", status="submitted", graph=self.record.task_id,
                                    node=self.record.node_id, attempt=1, placement="cursor_cloud"))
        self.assert_blocked(exec_local.execute_local(self.record, **self.options))

    def test_claim_path_lookup_error_blocks_launch(self):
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
