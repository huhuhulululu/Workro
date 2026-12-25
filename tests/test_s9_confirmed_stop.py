"""Confirmed release and definite pre-submit refusal with synthetic inputs."""

from collections.abc import Mapping
import json
from pathlib import Path
import shlex
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from tests.test_s9_stop_identity import conflicting_activity, conflicting_row_fields, unmaterialized_row, unmaterialized_show
from tests.test_s9_stop_successor import clean_stop_calls, clean_stop_responses
from workro import (
    accept, cursor_cloud, dispatch, exec_local, exec_local_report, exec_local_validate,
    host_reservations, remote_dispatch,
)
from workro.ledger import Ledger
from workro.scheduler import is_unconfirmed_writer_receipt


class ConfirmedStopReleaseTests(CliFlowMixin, unittest.TestCase):
    NODE = "impl-1"
    TERMINAL = "term_x"
    SSH_TARGET = "synthetic-target"
    REASON = "checked the stopped attempt"
    NOW = 1_700_000_000

    def _open_submit(self, placement="agy_cloud", *, binding=None):
        self.intake_plan_claim(item_ref=self.NODE)
        self.ledger = Ledger(self.state)
        self.sample = self.TERMINAL if placement == "agy_cloud" else self.DISPATCH_ID
        self.placement = placement
        self.pool = "cloud" if placement == "agy_cloud" else "local"
        lane, agent = ("agy-cloud", "agy") if placement == "agy_cloud" else ("local_orca_worker", "codex")
        if placement == "agy_cloud":
            config_path = self.config_dir / "local-exec.json"
            config = json.loads(config_path.read_text(encoding="utf-8"))
            config["remote_dispatch_by_lane"] = {lane: {
                "script": str(self.root / "agy-dispatch.sh"),
                "host": self.SSH_TARGET,
                "where": "cloud",
                "worktree": f"path:{self.repo_dir}",
            }}
            config_path.write_text(json.dumps(config), encoding="utf-8")
            self.child = f"id:{self.REPO_PROJECT_ID}::{self.root / 'synthetic-child'}"
            self.assertIsNotNone(remote_dispatch._save_remote_worktree_record(
                self.state, self.NODE, self.NODE, 1, worktree=self.child,
                parent=f"path:{self.repo_dir}", host=self.SSH_TARGET,
                branch=f"workro/{self.NODE}", base_sha=self.base_sha,
            ))
        identity = {
            "node": self.NODE, "graph": self.NODE, "node_type": "implement",
            "attempt": 1, "fence": 1, "placement": placement, "lane": lane, "agent": agent,
        }
        submit = {
            **identity, "type": "submit", "state": "submitted", "status": "submitted",
            "sample_ref": self.sample, "repo": self.REPO, "sha": self.base_sha,
            "branch": f"workro/{self.NODE}",
        }
        if placement == "agy_cloud":
            submit["reason"] = binding or remote_dispatch._host_binding(self.SSH_TARGET)
        self.ledger.append_many([{**identity, "type": "route"}, submit])
        self.assertEqual(host_reservations.reserve(
            self.placement, self.pool, "synthetic-seat", 1, self.state,
            config_dir=self.config_dir, cap=1, now=self.NOW,
            node_id=self.NODE, task_id=self.NODE, attempt_id=1, dispatch_id=self.sample,
        ), (True, None))
        self.assertEqual(self._seats(), 1)

    def _verify(self, *responses):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            rc, doc = responses[len(calls) - 1]
            return exec_local.CommandResult(rc, json.dumps(doc) if isinstance(doc, dict) else doc, "")

        code, rows, _ = self.invoke("release", self.NODE, "--reason", self.REASON, "--verify-stopped", runner=run)
        return (code, rows[0]), calls

    def _seats(self):
        inflight = dispatch.count_inflight_dispatches(self.ledger.read_events(), self.placement)
        reserved = host_reservations.counts(self.placement, config_dir=self.config_dir, now=self.NOW + 1)
        self.assertEqual(reserved.get(self.placement, {}).get(self.pool, 0), inflight)
        return inflight

    def _assert_released(self, result, proof):
        self.assertEqual(result, (0, {
            "released": True, "node": self.NODE, "dispatch_id": self.sample, "reason": "operator_stopped",
        }))
        self.assertEqual(self._seats(), 0)
        events = self.ledger.read_events()
        self.assertEqual([event["type"] for event in events[-3:]], ["receipt", "worker_release", "release"])
        releases = [event for event in events if event["type"] == "worker_release"]
        self.assertEqual(len(releases), 1)
        self.assertEqual(releases[0]["reason"], self.REASON)
        self.assertEqual(releases[0].get("command"), f"proof:{proof}")
        self.assertEqual((releases[0]["attempt"], releases[0]["fence"], releases[0]["sample_ref"]), (1, 1, self.sample))

    def _assert_refused(self, responses, reason):
        before = self.ledger_bytes()
        result, calls = self._verify(*responses)
        self.assertEqual(result, (1, {"released": False, "reason": reason}))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(self._seats(), 1)
        return calls

    def _remote_command(self, *args):
        return ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", self.SSH_TARGET,
                'PATH="$PATH:$HOME/.local/bin" ' + shlex.join(["orca", *args])]

    def _terminal_reply(self, **fields):
        terminal = {
            "handle": self.TERMINAL, "orphaned": True, "connected": False, "writable": False,
            "lastOutputAt": 1, "executionHostId": "local", "paneRuntimeId": -1, **fields,
        }
        return 0, {"ok": True, "result": {"terminal": terminal}}

    def test_agy_closed_terminal_releases_and_records_proof_once(self):
        self._open_submit()
        result, calls = self._verify(self._terminal_reply(exitCause={"kind": "operator_close"}))
        self._assert_released(result, "remote_terminal_closed")
        self.assertEqual(calls, [self._remote_command("terminal", "show", "--terminal", self.TERMINAL, "--json")])
        before = self.ledger_bytes()
        retried, calls = self._verify()
        self.assertEqual(retried[0], 0)
        self.assertTrue(retried[1]["released"])
        self.assertEqual(calls, [])
        self.assertEqual(self.ledger_bytes(), before)

    def test_agy_signaled_terminal_releases(self):
        self._open_submit()
        result, _ = self._verify(self._terminal_reply(exitCause={"kind": "signaled"}))
        self._assert_released(result, "remote_terminal_closed")

    def test_agy_terminal_show_does_not_read_verdict(self):
        class Terminal(dict):
            # Route get and membership checks through the same guarded lookup.
            get = Mapping.get
            __contains__ = Mapping.__contains__

            def __getitem__(self, key):
                if key == "verdict":
                    raise AssertionError("terminal show has no verdict field")
                return super().__getitem__(key)

        self._open_submit()
        rc, doc = self._terminal_reply(exitCause={"kind": "operator_close"})
        doc["result"]["terminal"] = Terminal(doc["result"]["terminal"])
        with patch.object(accept, "_loads_json_strict", return_value=(doc, None)):
            result, _ = self._verify((rc, doc))
        self._assert_released(result, "remote_terminal_closed")

    def test_agy_absent_terminal_releases_with_complete_remote_inventory(self):
        self._open_submit()
        result, calls = self._verify(
            (1, {"ok": False, "error": {"code": "terminal_handle_stale"}}),
            (0, {"ok": True, "result": {
                "terminals": [], "totalCount": 0, "truncated": False,
                "hostScope": {"hostIds": ["synthetic-scope"], "omittedHostIds": []},
            }}),
        )
        self._assert_released(result, "remote_terminal_absent")
        self.assertEqual(calls[-1], self._remote_command("terminal", "list", "--worktree", self.child, "--limit", "1", "--json"))

    def test_agy_live_terminal_keeps_seat(self):
        self.TERMINAL = "term_y"
        self._open_submit()
        running = self._terminal_reply(
            orphaned=False, connected=True, writable=True, lastOutputAt=None, agentWait=None,
        )
        calls = self._assert_refused([running], "remote_terminal_live")
        self.assertEqual(len(calls), 1)

    def test_agy_exited_terminal_releases_only_when_both_flags_are_false(self):
        self._open_submit()
        cause = {"kind": "exited", "exitCode": 0}
        for flags in ({"connected": True}, {"writable": True}):
            with self.subTest(**flags):
                reply = self._terminal_reply(exitCause=cause, **flags)
                self._assert_refused([reply], "remote_terminal_live")
        result, _ = self._verify(self._terminal_reply(exitCause=cause))
        self._assert_released(result, "remote_terminal_closed")

    def test_agy_remote_read_failure_keeps_seat(self):
        self._open_submit()
        calls = self._assert_refused([(255, "transport failed")], "remote_terminal_status_unreadable")
        self.assertEqual(len(calls), 1)

    def test_agy_mismatched_terminal_cannot_prove_stop(self):
        self._open_submit()
        other = self._terminal_reply(exitCause={"kind": "operator_close"}, handle="term_other")
        self._assert_refused([other], "remote_terminal_status_unreadable")

    def test_agy_disconnect_without_exit_proof_keeps_seat(self):
        self._open_submit()
        for fields in ({}, {"exitCause": None}, {"verdict": "exited"}):
            with self.subTest(**fields):
                self._assert_refused([self._terminal_reply(**fields)], "remote_terminal_live")

    def test_agy_malformed_close_evidence_keeps_seat(self):
        self._open_submit()
        for fields in (
            {"exitCause": "exited"}, {"exitCause": {}}, {"exitCause": {"kind": 1}},
            {"exitCause": {"kind": " "}}, {"exitCause": {"kind": "exited"}, "connected": 0},
            {"exitCause": {"kind": "exited"}, "writable": None},
            {"exitCause": {"kind": ""}, "verdict": "exited"},
        ):
            with self.subTest(**fields):
                self._assert_refused([self._terminal_reply(**fields)], "remote_terminal_stop_unconfirmed")

    def test_agy_conflicting_remote_status_keeps_seat(self):
        self._open_submit()
        self._assert_refused([(0, '{"ok":false,"ok":true}')], "remote_terminal_status_unreadable")

    def test_agy_changed_remote_host_cannot_prove_stop(self):
        self._open_submit(binding=remote_dispatch._host_binding("synthetic-other"))
        self.assertEqual(self._assert_refused([], "remote_host_changed"), [])

    def test_agy_stale_handle_with_replacement_keeps_seat(self):
        self._open_submit()
        self._assert_refused([
            (1, {"ok": False, "error": {"code": "terminal_handle_stale"}}),
            (0, {"ok": True, "result": {
                "terminals": [{"handle": "term_replacement", "connected": True}],
                "totalCount": 1, "truncated": False,
                "hostScope": {"hostIds": ["synthetic-scope"], "omittedHostIds": []},
            }}),
        ], "remote_terminal_stop_unconfirmed")

    def test_orca_worker_show_still_releases_and_records_proof(self):
        self._open_submit("local")
        result, calls = self._verify((0, {"ok": True, "result": {
            "dispatchId": self.DISPATCH_ID, "state": "stopped", "liveness": "exited",
        }}), *clean_stop_responses(self.DISPATCH_ID))
        self._assert_released(result, "orca_worker_show")
        self.assertEqual(calls, [["orca", "orchestration", "worker-show", "--environment", "local",
                                  "--dispatch", self.DISPATCH_ID, "--json"],
                                 *clean_stop_calls("orca", self.DISPATCH_ID, "local", end_task=False)])

    def test_unmaterialized_worker_releases_own_seat_after_task_and_list_checks(self):
        self._open_submit("local")
        full = unmaterialized_show(self.sample)
        concise = {"dispatchId": self.sample, "state": "failed", "liveness": "unverifiable"}
        first = (0, {"ok": True, "result": concise})
        proof = (0, {"ok": True, "result": full})
        origin = {**concise, "taskId": full["dispatch"]["taskId"], "runId": full["dispatch"]["runId"]}
        row = unmaterialized_row(self.sample)
        rest = [(0, {"ok": True, "result": result}) for result in (
            origin, [{"id": origin["taskId"], "status": "failed"}],
            {"workers": [row]}, {"workers": [row]},
        )]
        rest.insert(3, proof)
        rest.append(proof)
        with patch.dict(full["worker"], worktreeId="wt_x"):
            self.assertEqual(len(self._assert_refused([first, proof, *rest], "submission_live")), 2)
        with patch.dict(row, concise):
            self.assertEqual(len(self._assert_refused([first, proof, *rest], "submission_live")), 6)
        with patch.dict(rest[1][1]["result"][0], status="running"):
            unreadable = (1, "show unavailable")
            self.assertEqual(len(self._assert_refused([unreadable, proof, *rest], "submission_live")), 4)
        result, calls = self._verify(first, proof, *rest)
        self._assert_released(result, "orca_worker_show")
        self.assertEqual(calls[1], [*calls[0], "--full"])
        self.assertEqual(calls[2:5] + calls[6:7], clean_stop_calls("orca", self.sample, "local", end_task=False))
        self.assertEqual([calls[5], calls[7]], [calls[1], calls[1]])

    def test_own_unmaterialized_proof_must_agree_with_each_read(self):
        self._open_submit("local")
        concise = {"dispatchId": self.sample, "state": "failed", "liveness": "unverifiable"}
        origin = clean_stop_responses(self.sample)[:2]
        del origin[0][1]["result"]["terminal"]
        origin[0][1]["result"]["state"] = "failed"
        for stage in ("worktree_create", "released"):
            full = unmaterialized_show(self.sample, stage)
            rows = [unmaterialized_row(self.sample, stage) for _ in range(2)]
            responses = [(0, {"ok": True, "result": value}) for value in (concise, full)] + origin + [
                (0, {"ok": True, "result": {"workers": [row]}}) for row in rows]
            responses.insert(5, responses[1])
            responses.append(responses[1])
            for record, count in ((full, 2), (rows[0], 6), (rows[1], 8)):
                for block, key, value in conflicting_activity(record, stage):
                    with self.subTest(stage=stage, call=count, key=key, value=value), patch.dict(block, {key: value}):
                        self.assertEqual(len(self._assert_refused(responses, "submission_live")), count)
            for row, count in zip(rows, (6, 8)):
                for fields in conflicting_row_fields():
                    with self.subTest(call=count, fields=fields), patch.dict(row, fields):
                        self.assertEqual(len(self._assert_refused(responses, "submission_live")), count)
        for fields in ({"cached": True}, {"partial": True}, {"stage": "server_record"}):
            with self.subTest(fields=fields), patch.dict(full, fields):
                self.assertEqual(len(self._assert_refused(responses, "submission_live")), 2)
        with patch.dict(concise, waitingOnHuman=True):
            self._assert_refused(responses, "submission_live")
        for liveness in ({}, {"liveness": "unverifiable"}):
            with patch.dict(concise, {"dispatchId": self.sample, "state": "running", **liveness}, clear=True):
                self.assertEqual(len(self._assert_refused(responses, "submission_live")), 1)
        for fields in ({"terminal": "term_x"}, {"liveness": "live"}, {"state": "running"}):
            with patch.dict(origin[0][1]["result"], fields):
                self.assertEqual(len(self._assert_refused(responses, "submission_live")), 3)
        for index in (5, 7):
            different_task = unmaterialized_show(self.sample, stage)
            different_task["dispatch"]["taskId"] = "task_other"
            for bad in ((1, "unavailable"), (0, {"ok": True, "result": dict(full, partial=True)}),
                        (0, {"ok": True, "result": different_task}),
                        (0, {"ok": True, "result": dict(full, terminalState="active")})):
                changed = list(responses)
                changed[index] = bad
                self.assertEqual(len(self._assert_refused(changed, "submission_live")), index + 1)
        with patch("workro.exec_local_support._IDENTITY_LOOKUP_LIMIT", 2):
            self.assertEqual(len(self._assert_refused(responses, "submission_live")), 7)
        concise.update(stage="released", liveness="exited", waitingOnHuman="unknown")
        full["projection"]["stage"]["activity"] = "unknown"
        rows[0].update(liveness="dead", waitingOnHuman=False)
        result, _ = self._verify(*responses)
        self._assert_released(result, "orca_worker_show")


class CursorConfirmedRejectionTests(CliFlowMixin, unittest.TestCase):
    NODE = "impl-1"
    AGENT = "bc_synthetic"

    def setUp(self):
        super().setUp()
        bare = self.root / "remote.git"
        self.git(self.root, "init", "--bare", str(bare))
        self.git(self.repo_dir, "push", str(bare), "HEAD:refs/heads/main")
        self.script = str(self.root / "cursor-dispatch.sh")
        key, repo_policy, cloud_lane = (self.root / name for name in ("cursor.key", "cursor-policy.json", "cursor-lanes.md"))
        key.write_bytes(b"dummy012")
        key.chmod(0o600)
        repo_policy.write_text("{}\n", encoding="utf-8")
        cloud_lane.write_text("fixture\n", encoding="utf-8")
        self.write_operator_configs(local_exec={
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: bare.as_uri()},
            "cursor_cloud": {
                "dispatch_script": self.script, "key_file": str(key),
                "repo_policy": str(repo_policy), "cloud_lane_file": str(cloud_lane),
            },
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

    def _assert_rejected(self, code, reason, status):
        result, events, prompt = self._dispatch(code)
        self.assertEqual(result.status, status)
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
        self._assert_rejected(64, "cursor_cloud_usage", "before_submit_point")

    def test_exit_65_rejects_secret_scan_before_submit(self):
        self._assert_rejected(65, "cursor_cloud_secret_shape", "rejected")

    def test_exit_66_rejects_egress_gate_before_submit(self):
        self._assert_rejected(66, "cursor_cloud_egress_gate", "before_submit_point")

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

    def test_exit_66_with_blank_output_keeps_seat(self):
        result, events, _ = self._dispatch(66, " \n")
        self.assertEqual((result.status, result.reason), ("unknown_submitted", "cursor_cloud_egress_gate"))
        self.assertIsNone(result.submitted)
        self.assertTrue(result.slot_kept)
        self.assertEqual(events[-1]["type"], "unknown_submitted")
        self.assertEqual(dispatch.count_inflight_dispatches(events, "cursor_cloud"), 1)

    def _success_output(self):
        return f"agent={self.AGENT} branch=workro/{self.NODE} url=https://example.invalid/agent\n"


class LocalLaneWriterStopTests(unittest.TestCase):
    """A failed local writer is stopped once its own worker_release is confirmed."""

    BOUND = {"node": "impl-1", "sample_ref": "sample-1", "attempt": 1, "fence": 1}
    LOCAL_LANES = ("agy-local", "codex-local", "claude-local", "vm")
    ATTEMPT_FAILED = {"type": "release", "node": "impl-1", "status": "attempt_failed", "fence": 1}

    def _submit(self, placement, **fields):
        return {**self.BOUND, "type": "submit", "node_type": "implement", "status": "submitted",
                "placement": placement, **fields}

    def _receipt(self, **fields):
        return {**self.BOUND, "type": "receipt", "state": "failed", "status": "failed", "exit_code": 1, **fields}

    def _release(self, **fields):
        return {**self.BOUND, "type": "worker_release", "status": "released", **fields}

    def _unconfirmed(self, submit, receipt, *after):
        return is_unconfirmed_writer_receipt(receipt, submit, following_events=[receipt, *after])

    def _remote_names(self):
        names = sorted({*exec_local_report._KNOWN_REMOTE_PLACEMENTS, *exec_local_validate._VM_PLACEMENTS})
        self.assertTrue(names)
        return names

    def test_local_lane_failed_receipt_with_matching_release_is_stopped(self):
        for placement in self.LOCAL_LANES:
            for status in ("released", "stopped_and_released", "operator_override"):
                with self.subTest(placement=placement, status=status):
                    self.assertIs(self._unconfirmed(
                        self._submit(placement), self._receipt(), self._release(status=status)), False)

    def test_local_lane_failed_receipt_without_release_is_unconfirmed(self):
        for placement in self.LOCAL_LANES:
            with self.subTest(placement=placement):
                self.assertIs(self._unconfirmed(self._submit(placement), self._receipt()), True)
                self.assertIs(is_unconfirmed_writer_receipt(self._receipt(), self._submit(placement)), True)

    def test_local_lane_release_must_match_and_be_confirmed(self):
        for placement in self.LOCAL_LANES:
            for state in ("failed", "writer_unconfirmed"):
                for fields in ({"sample_ref": "sample-2"}, {"attempt": 2}, {"fence": 2}, {"status": "failed"}):
                    with self.subTest(placement=placement, state=state, **{f"release_{k}": v for k, v in fields.items()}):
                        self.assertIs(self._unconfirmed(
                            self._submit(placement), self._receipt(state=state), self._release(**fields)), True)

    def test_receipt_of_another_attempt_is_not_cleared(self):
        for fields in ({"sample_ref": "sample-2"}, {"attempt": 2}, {"fence": 2}):
            with self.subTest(**fields):
                self.assertIs(self._unconfirmed(
                    self._submit("agy-local"), self._receipt(**fields), self._release()), True)

    def test_known_remote_name_with_only_worker_release_is_unconfirmed(self):
        for placement in self._remote_names():
            for lane in ({}, {"lane": "lane-1"}):
                with self.subTest(placement=placement, **lane):
                    self.assertIs(self._unconfirmed(
                        self._submit(placement, **lane), self._receipt(), self._release()), True)

    def test_unlisted_placement_with_lane_field_keeps_remote_proof(self):
        submit = self._submit("remote-placeholder", lane="lane-1")
        self.assertIs(self._unconfirmed(submit, self._receipt(), self._release()), True)
        self.assertIs(self._unconfirmed(submit, self._receipt(), self._release(), self.ATTEMPT_FAILED), False)

    def test_remote_placement_named_like_a_local_lane_keeps_remote_proof(self):
        submit = self._submit("local_audit", lane="codex-vm")
        release = self._release(status="stopped_and_released")
        self.assertEqual(dispatch.placement_of({}, submit), "local")
        self.assertNotIn(submit["placement"], self._remote_names())
        for state in ("failed", "writer_unconfirmed"):
            with self.subTest(state=state):
                receipt = self._receipt(state=state)
                self.assertTrue(self._unconfirmed(submit, receipt, release))
                self.assertIs(self._unconfirmed(submit, receipt, release, self.ATTEMPT_FAILED),
                              state == "writer_unconfirmed")
        self.assertFalse(self._unconfirmed(self._submit("local_audit"), self._receipt(), release))

    def test_writer_unconfirmed_clears_only_on_local_lane(self):
        receipt = self._receipt(state="writer_unconfirmed")
        for placement in ("agy-local", "local", "local_orca_worker", None):
            with self.subTest(placement=placement):
                self.assertIs(self._unconfirmed(self._submit(placement), receipt), True)
                self.assertIs(self._unconfirmed(self._submit(placement), receipt, self._release()), False)
        for placement in self._remote_names():
            for lane in ({}, {"lane": "lane-1"}):
                with self.subTest(placement=placement, **lane):
                    submit = self._submit(placement, **lane)
                    self.assertIs(self._unconfirmed(submit, receipt, self._release()), True)
                    self.assertIs(self._unconfirmed(
                        submit, receipt, self._release(), self.ATTEMPT_FAILED), True)

    def test_needs_human_receipt_is_not_cleared_by_release(self):
        for state in ("needs_human", "writer_unconfirmed"):
            with self.subTest(state=state):
                self.assertIs(self._unconfirmed(
                    self._submit("agy-local"), self._receipt(state=state, status="needs_human", exit_code=20),
                    self._release()), True)

    def test_builtin_local_placements_need_no_release(self):
        for placement in ("local", "local_orca_worker", None):
            with self.subTest(placement=placement):
                self.assertIs(self._unconfirmed(self._submit(placement), self._receipt()), False)
