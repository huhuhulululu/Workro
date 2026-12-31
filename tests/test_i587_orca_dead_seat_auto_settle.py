"""Item 587: Orca dead+released auto-settlement, workro stop on terminal tasks, and remote dead states."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest

from tests import _helpers_remote_dispatch as test_remote_dispatch
from tests._helpers_remote_dispatch import remote_submit_event, submit_ok
from tests._helpers_stop_successor import ORIGIN_RUN, ScenarioOrca, clean_worker_row, synth_handle, synth_task
from workro import accept_policy, dispatch, exec_local, exec_local_support, remote_dispatch
from workro.ledger import Ledger

Result = exec_local.CommandResult


class StopIdempotencyTerminalTaskTests(unittest.TestCase):
    """FIX 1: confirm_orca_operator_stop handles task-update failure cleanly when task-list proves terminal."""

    DID = "ctx_dead001"

    def _local_submit(self) -> dict:
        return {
            "type": "submit",
            "node": "impl-1",
            "graph": "task_test001",
            "node_type": "implement",
            "attempt": 1,
            "fence": 1,
            "placement": "local",
            "lane": "local_orca_worker",
            "agent": "codex",
            "sample_ref": self.DID,
            "status": "submitted",
            "state": "submitted",
        }

    def _make_local_orca(
        self,
        *,
        worker_state: str = "failed",
        worker_liveness: str | None = "exited",
        terminal_state: str = "released",
        task_status: str = "failed",
        task_update_fails: bool = True,
        task_list_fails: bool = False,
        omit_task_row: bool = False,
    ):
        task_id = synth_task(self.DID)
        handle = synth_handle(self.DID)
        calls: list[list[str]] = []

        def runner(argv, **kwargs):
            argv = list(argv)
            calls.append(argv)
            verb = argv[2] if len(argv) > 2 and argv[1] == "orchestration" else None
            if verb == "worker-show":
                result = {
                    "dispatchId": self.DID,
                    "taskId": task_id,
                    "runId": ORIGIN_RUN,
                    "state": worker_state,
                    "terminal": handle,
                    "terminalState": terminal_state,
                }
                if worker_liveness is not None:
                    result["liveness"] = worker_liveness
                return Result(0, json.dumps({"ok": True, "result": result}), "")
            if verb == "task-update":
                if task_update_fails:
                    return Result(1, json.dumps({"ok": False, "error": {"code": "task_already_terminal"}}), "")
                return Result(0, json.dumps({"ok": True, "result": {"id": task_id, "status": "failed"}}), "")
            if verb == "task-list":
                if task_list_fails:
                    return Result(1, json.dumps({"ok": False, "error": {"code": "list_unavailable"}}), "")
                rows = [] if omit_task_row else [{"id": task_id, "status": task_status}]
                return Result(0, json.dumps({"ok": True, "result": rows}), "")
            if verb == "worker-list":
                row = clean_worker_row(self.DID, ORIGIN_RUN)
                row["workerState"] = worker_state
                row["terminalState"] = terminal_state
                return Result(0, json.dumps({"ok": True, "result": {"workers": [row]}}), "")
            raise AssertionError(f"unexpected argv: {argv}")

        return runner, calls

    def test_task_update_failure_confirms_stop_when_task_already_terminal(self) -> None:
        for task_status in ("failed", "stopped", "completed", "cancelled", "canceled"):
            for worker_state, liveness in (
                ("failed", "exited"),
                ("stopped", "exited"),
                ("failed", None),
                ("failed", "unverifiable"),
                ("stopped", "unverifiable"),
            ):
                with self.subTest(task_status=task_status, worker_state=worker_state, liveness=liveness):
                    runner, calls = self._make_local_orca(
                        worker_state=worker_state,
                        worker_liveness=liveness,
                        terminal_state="released",
                        task_status=task_status,
                        task_update_fails=True,
                    )
                    stop_state, detail = exec_local_support.confirm_orca_operator_stop(
                        self._local_submit(),
                        end_task=True,
                        resolved_placement="local",
                        runner=runner,
                    )
                    self.assertEqual((stop_state, detail), (exec_local_support.STOP_CONFIRMED, worker_state))
                    verbs = [argv[2] for argv in calls]
                    self.assertIn("task-update", verbs)
                    self.assertIn("task-list", verbs)
                    self.assertEqual(verbs.count("worker-list"), 2)

    def test_task_update_failure_fails_closed_when_task_still_live_or_list_fails(self) -> None:
        for label, kw in (
            ("running_task", {"task_status": "running"}),
            ("dispatched_task", {"task_status": "dispatched"}),
            ("task_list_fails", {"task_list_fails": True}),
            ("missing_task_row", {"omit_task_row": True}),
        ):
            with self.subTest(case=label):
                runner, calls = self._make_local_orca(
                    worker_state="failed",
                    worker_liveness="exited",
                    terminal_state="released",
                    task_update_fails=True,
                    **kw,
                )
                stop_state, reason = exec_local_support.confirm_orca_operator_stop(
                    self._local_submit(),
                    end_task=True,
                    resolved_placement="local",
                    runner=runner,
                )
                self.assertEqual((stop_state, reason), (exec_local_support.STOP_UNCONFIRMED, "orca_task_update_failed"))
                verbs = [argv[2] for argv in calls]
                self.assertIn("task-update", verbs)
                self.assertIn("task-list", verbs)
                self.assertNotIn("worker-list", verbs)

    def test_remote_scenario_task_update_fails_on_already_failed_task(self) -> None:
        orca = ScenarioOrca(self.DID)
        orca.state = "stopped"
        orca.process = "released"
        orca.tasks[orca.task] = "failed"
        orca.task_update_fails = True
        orca.dest_run = ORIGIN_RUN
        stop_state, detail = exec_local_support.confirm_orca_operator_stop(
            self._local_submit(),
            end_task=True,
            resolved_placement="local",
            runner=orca,
        )
        self.assertEqual((stop_state, detail), (exec_local_support.STOP_CONFIRMED, "stopped"))


class LocalDeadReleasedAutoSettleTests(unittest.TestCase):
    """FIX 2 (local): dead+released Orca worker without worker_done auto-settles and frees seats."""

    DID = "ctx_dead001"
    RUN_ID = "run_test001"
    TASK_ID = "task_test001"

    def _seed_local_submit(self, state_dir: str, *, node_id: str, node_type: str, lane: str = "codex-local") -> Ledger:
        history = Ledger(state_dir)
        base = {
            "node": node_id,
            "graph": self.TASK_ID,
            "feature": self.TASK_ID,
            "node_type": node_type,
            "attempt": 1,
            "fence": 1,
            "placement": "local",
            "lane": lane,
            "agent": "codex",
            "model": "gpt-5.4",
            "effort": "high",
            "account": "acct-test-1",
            "family": "openai",
            "repo": "org-a/repo-open",
            "sha": "a" * 40,
            "branch": f"workro/{node_id}",
        }
        history.append_many([
            {"type": "claim", "node": node_id, "graph": self.TASK_ID, "attempt": 1, "fence": 1, "timestamp": 1700000001.0},
            {**base, "type": "route", "timestamp": 1700000002.0},
            {**base, "type": "submit", "state": "submitted", "status": "submitted", "sample_ref": self.DID, "timestamp": 1700000003.0},
        ])
        return history

    def _make_local_collector(self, show_doc: dict, inbox_doc: dict, *, failures: list[str]):
        def run_ok(cmd, env, step, next_cmd, cwd=None, timeout=None):
            verb = cmd[2]
            if verb == "worker-show":
                return json.dumps(show_doc)
            if verb == "inbox":
                return json.dumps(inbox_doc)
            raise AssertionError(f"unexpected verb: {verb}")

        def fail(reason, next_cmd=None, rc=1):
            failures.append(reason)
            raise RuntimeError(reason)

        def collect(orca_cmd, did, rfile, poll_s, timeout_s, env, verdict_ref, *, leg_deadline_s=None):
            return accept_policy.collect_local_review_aware(
                orca_cmd, did, rfile, poll_s, timeout_s, env, verdict_ref,
                run_ok=run_ok, fail=fail, review_time_left=lambda: None,
                clock=lambda: 0.0, sleep=lambda _: None, leg_deadline_s=leg_deadline_s,
            )

        return collect

    def test_local_review_dead_released_without_worker_done_settles_frees_seat_and_reroutes(self) -> None:
        cases = (
            ("failed", "worker_failed_without_report"),
            ("stopped", "worker_stopped_without_report"),
            ("errored", "worker_failed_without_report"),
            ("dead", "worker_failed_without_report"),
            ("cancelled", "worker_failed_without_report"),
            ("canceled", "worker_failed_without_report"),
        )
        for worker_state, expected_reason in cases:
            with self.subTest(worker_state=worker_state):
                with tempfile.TemporaryDirectory() as tmp:
                    sd = os.path.realpath(tmp)
                    cfg_dir = os.path.join(sd, "cfg")
                    os.makedirs(cfg_dir, exist_ok=True)
                    history = self._seed_local_submit(sd, node_id="rev-1", node_type="review", lane="codex-local")
                    self.assertEqual(dispatch.count_inflight_dispatches(history.read_events()), 1)

                    show_doc = {
                        "ok": True,
                        "result": {
                            "dispatchId": self.DID,
                            "taskId": self.TASK_ID,
                            "runId": self.RUN_ID,
                            "state": worker_state,
                            "terminalState": "released",
                        },
                    }
                    inbox_doc = {"ok": True, "result": {"messages": [], "truncated": True}}
                    failures: list[str] = []
                    collect = self._make_local_collector(show_doc, inbox_doc, failures=failures)
                    review_leg = accept_policy.ReviewLegCollection(
                        history, "rev-1", 1, cfg_dir=cfg_dir, placement="local",
                        did=self.DID, is_review=True, pending_submit=None,
                        timeout_s=60.0, run_deadline=None, clock=lambda: 0.0,
                    )
                    reroute = review_leg.collect_local(
                        "orca", self.DID, Path(sd, "report.json"), 1.0, {}, collect=collect,
                    )
                    self.assertTrue(reroute)
                    self.assertEqual(failures, [])
                    self.assertEqual(review_leg.dead_without_report_reason, expected_reason)

                    events = history.read_events()
                    self.assertEqual(dispatch.count_inflight_dispatches(events), 0)
                    receipts = [ev for ev in events if ev.get("type") == "receipt"]
                    releases = [ev for ev in events if ev.get("type") == "worker_release"]
                    attempt_releases = [ev for ev in events if ev.get("type") == "release"]
                    self.assertEqual(len(receipts), 1)
                    self.assertEqual(len(releases), 1)
                    self.assertEqual(len(attempt_releases), 1)
                    self.assertEqual(
                        (receipts[0]["status"], receipts[0]["reason"], receipts[0]["sample_ref"]),
                        ("failed", expected_reason, self.DID),
                    )
                    self.assertEqual(
                        (releases[0]["status"], releases[0]["reason"], releases[0]["sample_ref"]),
                        ("released", "worker_terminal_released", self.DID),
                    )
                    self.assertEqual(attempt_releases[0]["status"], "attempt_failed")
                    self.assertIn("codex-local", dispatch.failed_lanes(events, "rev-1", 1, fence=1))

    def test_local_writer_dead_released_without_worker_done_settles_and_is_idempotent(self) -> None:
        for worker_state, expected_reason in (
            ("failed", "worker_failed_without_report"),
            ("stopped", "worker_stopped_without_report"),
        ):
            with self.subTest(worker_state=worker_state):
                with tempfile.TemporaryDirectory() as tmp:
                    sd = os.path.realpath(tmp)
                    cfg_dir = os.path.join(sd, "cfg")
                    os.makedirs(cfg_dir, exist_ok=True)
                    history = self._seed_local_submit(sd, node_id="impl-1", node_type="implement", lane="codex-local")
                    self.assertEqual(dispatch.count_inflight_dispatches(history.read_events()), 1)

                    show_doc = {
                        "ok": True,
                        "result": {
                            "dispatchId": self.DID,
                            "taskId": self.TASK_ID,
                            "runId": self.RUN_ID,
                            "state": worker_state,
                            "liveness": "unverifiable",
                            "projection": {"resource": {"terminalState": "released"}},
                        },
                    }
                    inbox_doc = {"ok": True, "result": {"messages": [], "truncated": True}}
                    failures: list[str] = []
                    collect = self._make_local_collector(show_doc, inbox_doc, failures=failures)
                    leg = accept_policy.ReviewLegCollection(
                        history, "impl-1", 1, cfg_dir=cfg_dir, placement="local",
                        did=self.DID, is_review=False, pending_submit=None,
                        timeout_s=60.0, run_deadline=None, clock=lambda: 0.0,
                    )
                    reroute = leg.collect_local(
                        "orca", self.DID, Path(sd, "report.json"), 1.0, {}, collect=collect,
                    )
                    self.assertFalse(reroute)
                    self.assertEqual(failures, [])
                    self.assertEqual(leg.dead_without_report_reason, expected_reason)

                    events = history.read_events()
                    self.assertEqual(dispatch.count_inflight_dispatches(events), 0)
                    self.assertEqual(len([ev for ev in events if ev.get("type") == "receipt"]), 1)
                    self.assertEqual(len([ev for ev in events if ev.get("type") == "worker_release"]), 1)

                    # Concurrent / repeated settlement must NOT duplicate receipt or worker_release rows.
                    before_bytes = Path(history.path).read_bytes()
                    second = dispatch.settle_dead_local_worker(
                        history, "impl-1", reason=expected_reason, attempt=1, dispatch_id=self.DID,
                    )
                    self.assertIsNotNone(second)
                    self.assertEqual(Path(history.path).read_bytes(), before_bytes)

    def test_valid_worker_done_in_inbox_keeps_normal_path_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sd = os.path.realpath(tmp)
            cfg_dir = os.path.join(sd, "cfg")
            os.makedirs(cfg_dir, exist_ok=True)
            history = self._seed_local_submit(sd, node_id="impl-1", node_type="implement")
            show_doc = {
                "ok": True,
                "result": {
                    "dispatchId": self.DID,
                    "taskId": self.TASK_ID,
                    "runId": self.RUN_ID,
                    "state": "failed",
                    "terminalState": "released",
                },
            }
            payload = {"dispatchId": self.DID, "taskId": self.TASK_ID, "outcome": "failed"}
            inbox_doc = {"ok": True, "result": {"messages": [{"type": "worker_done", "payload": payload}]}}
            failures: list[str] = []
            rfile = Path(sd, "report.json")
            collect = self._make_local_collector(show_doc, inbox_doc, failures=failures)
            leg = accept_policy.ReviewLegCollection(
                history, "impl-1", 1, cfg_dir=cfg_dir, placement="local",
                did=self.DID, is_review=False, pending_submit=None,
                timeout_s=60.0, run_deadline=None, clock=lambda: 0.0,
            )
            reroute = leg.collect_local("orca", self.DID, rfile, 1.0, {}, collect=collect)
            self.assertFalse(reroute)
            self.assertIsNone(leg.dead_without_report_reason)
            self.assertEqual(failures, [])
            self.assertEqual(json.loads(rfile.read_text(encoding="utf-8")), payload)
            # Seat not auto-settled because normal report command handles worker_done.
            self.assertEqual(dispatch.count_inflight_dispatches(history.read_events()), 1)

    def test_fail_closed_negative_cases_never_release_seat(self) -> None:
        bad_shows = (
            ("running_even_with_released", {"ok": True, "result": {"dispatchId": self.DID, "state": "running", "terminalState": "released"}}),
            ("failed_active_terminal", {"ok": True, "result": {"dispatchId": self.DID, "state": "failed", "terminalState": "active"}}),
            ("failed_reclaimable_terminal", {"ok": True, "result": {"dispatchId": self.DID, "state": "failed", "terminalState": "reclaimable"}}),
            ("failed_missing_terminal", {"ok": True, "result": {"dispatchId": self.DID, "state": "failed"}}),
            ("failed_live_liveness", {"ok": True, "result": {"dispatchId": self.DID, "state": "failed", "liveness": "live", "terminalState": "released"}}),
            ("failed_waiting_on_human", {"ok": True, "result": {"dispatchId": self.DID, "state": "failed", "waitingOnHuman": True, "terminalState": "released"}}),
            ("failed_server_record", {"ok": True, "result": {"dispatchId": self.DID, "state": "failed", "stage": "server_record", "terminalState": "released"}}),
            ("failed_dispatch_mismatch", {"ok": True, "result": {"dispatchId": "ctx_other999", "state": "failed", "terminalState": "released"}}),
            ("worker_show_not_ok", {"ok": False, "result": {"dispatchId": self.DID, "state": "failed", "terminalState": "released"}}),
        )
        for label, show_doc in bad_shows:
            with self.subTest(case=label):
                ok, st = (
                    exec_local_support.is_dead_released_worker_show(show_doc.get("result", {}), expected_dispatch_id=self.DID)
                    if show_doc.get("ok") is True
                    else (False, None)
                )
                self.assertEqual((ok, st), (False, None))

        # End-to-end check on ReviewLegCollection: failed + terminalState="active" must fail closed and keep seat.
        with tempfile.TemporaryDirectory() as tmp:
            sd = os.path.realpath(tmp)
            cfg_dir = os.path.join(sd, "cfg")
            os.makedirs(cfg_dir, exist_ok=True)
            history = self._seed_local_submit(sd, node_id="impl-1", node_type="implement")
            show_doc = {
                "ok": True,
                "result": {
                    "dispatchId": self.DID,
                    "taskId": self.TASK_ID,
                    "runId": self.RUN_ID,
                    "state": "failed",
                    "terminalState": "active",
                },
            }
            inbox_doc = {"ok": True, "result": {"messages": []}}
            failures: list[str] = []
            collect = self._make_local_collector(show_doc, inbox_doc, failures=failures)
            leg = accept_policy.ReviewLegCollection(
                history, "impl-1", 1, cfg_dir=cfg_dir, placement="local",
                did=self.DID, is_review=False, pending_submit=None,
                timeout_s=60.0, run_deadline=None, clock=lambda: 0.0,
            )
            with self.assertRaises(RuntimeError):
                leg.collect_local("orca", self.DID, Path(sd, "report.json"), 1.0, {}, collect=collect)
            self.assertEqual(len(failures), 1)
            self.assertIn(f"worker_done for {self.DID} not found", failures[0])
            self.assertEqual(dispatch.count_inflight_dispatches(history.read_events()), 1)
            self.assertEqual([ev for ev in history.read_events() if ev.get("type") in ("receipt", "worker_release")], [])

        # unknown_submitted must never be settled by settle_dead_local_worker.
        with tempfile.TemporaryDirectory() as tmp:
            sd = os.path.realpath(tmp)
            history = self._seed_local_submit(sd, node_id="impl-1", node_type="implement")
            history.append({
                "type": "unknown_submitted",
                "node": "impl-1",
                "graph": self.TASK_ID,
                "attempt": 1,
                "fence": 1,
                "sample_ref": self.DID,
                "reason": "timeout",
                "timestamp": 1700000005.0,
            })
            before_bytes = Path(history.path).read_bytes()
            settled = dispatch.settle_dead_local_worker(
                history, "impl-1", reason="worker_failed_without_report", attempt=1, dispatch_id=self.DID,
            )
            self.assertIsNone(settled)
            self.assertEqual(Path(history.path).read_bytes(), before_bytes)


class RemoteDeadReviewStatesTests(unittest.TestCase):
    """FIX 2 (remote-a): _DEAD_REVIEW_STATES and _DEAD_WRITER_STATES include failed/cancelled/canceled."""

    def test_dead_states_include_failed_cancelled_canceled(self) -> None:
        for state in ("errored", "dead", "stopped", "failed", "cancelled", "canceled"):
            self.assertIn(state, remote_dispatch._DEAD_REVIEW_STATES)
            self.assertIn(state, remote_dispatch._DEAD_WRITER_STATES)
        self.assertIn("exited", remote_dispatch._DEAD_WRITER_STATES)

    def test_collect_orca_remote_treats_failed_waiting_unknown_as_dead_without_hanging(self) -> None:
        fx = test_remote_dispatch.RemoteAOrcaDispatchBase()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.addCleanup(fx.tearDown)
        did = "ctx_dead001"
        tip = fx._push_branch_commit("workro/task_test001")

        for dead_state in ("failed", "cancelled", "canceled"):
            with self.subTest(dead_state=dead_state):
                ld = Ledger(str(fx.root / f"state-rem-dead-{dead_state}"))
                writer = remote_submit_event(
                    node="impl-1", graph="task_test001", feature="task_test001",
                    branch="workro/task_test001", sample_ref="ctx_writer001",
                    timestamp=1700000000.0, repo=fx.REPO, sha=fx.base_sha,
                )
                ld.append_many([
                    writer,
                    dict(writer, type="receipt", state="completed", status="completed", exit_code=0, commit=tip),
                    {"type": "graph_accepted", "node": "rev-1", "writer_node_id": "impl-1"},
                ])
                import dataclasses
                rec = fx._make_record(agent="grok", model="grok-4", family="xai", node_id="rev-1", task_id="task_test001")
                sub = submit_ok(dataclasses.replace(rec, node_type="review", owned_files=()), ld, fx.config_dir, did)
                now = [0.0]
                verbs: list[str] = []

                def runner(argv, **kwargs):
                    verbs.append(argv[2])
                    if argv[2] == "worker-release":
                        return Result(0, "", "")
                    # Unsettled worker with waitingOnHuman="unknown" -> poll.status=="unknown", reason=="waiting_on_human_unknown".
                    return Result(0, json.dumps({
                        "ok": True,
                        "result": {"dispatchId": did, "state": dead_state, "waitingOnHuman": "unknown"},
                    }), "")

                def sleep(dt):
                    now[0] += dt

                col = remote_dispatch.collect_remote(
                    sub, ledger=ld, placement="remote-a", config_dir=fx.config_dir,
                    runner=runner, now=1700000010.0, timeout_s=300.0,
                    sleep=sleep, monotonic=lambda: now[0],
                )
                self.assertEqual((col.outcome, col.reason, col.exit_code), ("failed", f"orca_worker_{dead_state}", 1), col)
                self.assertEqual(now[0], 0.0)
                self.assertEqual(verbs, ["worker-show", "worker-release"])
                self.assertEqual(dispatch.count_inflight_dispatches(ld.read_events()), 0)


if __name__ == "__main__":
    unittest.main()
