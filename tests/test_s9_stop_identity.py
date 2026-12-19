"""Confirmed operator stop and release --verify-stopped skip ended worker-list rows.

All Orca replies come from in-process fakes with synthetic ids; nothing here talks to a real Orca.
"""
from __future__ import annotations

import json
import unittest

from tests import test_s9_stop_successor as stop_successor
from tests import test_s9_stop_verb as stop_verb
from workro import dispatch, host_reservations, ledger


def _ended_row(
    dispatch_id: str,
    task_id: str,
    run_id: str,
    *,
    worker_state: str = "succeeded",
    dispatch_status: str = "completed",
    terminal_state: str | None = None,
    include_resource: bool = True,
) -> dict:
    row: dict = {
        "dispatchId": dispatch_id,
        "taskId": task_id,
        "runId": run_id,
        "workerState": worker_state,
        "dispatchStatus": dispatch_status,
        "terminalState": terminal_state,
    }
    if include_resource:
        row["resource"] = {}
    return row


class StopEndedRowIdentityTests(unittest.TestCase):
    REPO = stop_verb.StopVerbTests.REPO
    PLAN_SHA = stop_verb.StopVerbTests.PLAN_SHA
    BASE_SHA = stop_verb.StopVerbTests.BASE_SHA
    REMOTE_DID = "ctx_remid01"
    LOCAL_DID = "ctx_locid01"
    NODE = "remote-1"
    LOCAL_NODE = stop_verb.StopVerbTests.NODE_ID
    ENV = "remote-a-env"
    HOST = "remote-box"
    LOCAL_HOST = "workstation-box"

    setUp = stop_verb.StopVerbTests.setUp
    tearDown = stop_verb.StopVerbTests.tearDown
    _write_configs = stop_verb.StopVerbTests._write_configs
    _remote_orca_block = stop_verb.StopVerbTests._remote_orca_block
    _invoke = stop_verb.StopVerbTests._invoke
    _ledger_bytes = stop_verb.StopVerbTests._ledger_bytes
    _intake_plan_claim = stop_verb.StopVerbTests._intake_plan_claim
    _setup_open_local_submit = stop_verb.StopVerbTests._setup_open_local_submit
    _setup_open_remote_a_submit = stop_verb.StopVerbTests._setup_open_remote_a_submit
    _open_remote = stop_successor.StopSuccessorTests._open_remote
    _seats = stop_successor.StopSuccessorTests._seats
    _events = stop_successor.StopSuccessorTests._events
    _stop = stop_successor.StopSuccessorTests._stop
    _release = stop_successor.StopSuccessorTests._release
    _assert_unconfirmed = stop_successor.StopSuccessorTests._assert_unconfirmed
    _assert_confirmed_release = stop_successor.StopSuccessorTests._assert_confirmed_release

    def _open_local(self) -> stop_successor.ScenarioOrca:
        self._setup_open_local_submit(node_id=self.LOCAL_NODE, dispatch_id=self.LOCAL_DID)
        limits_path = self.config_dir / "limits.json"
        limits = json.loads(limits_path.read_text(encoding="utf-8"))
        limits["hosts"] = {self.LOCAL_HOST: {"placements": ["local"], "max_total": 2, "max_heavy": 1}}
        limits_path.write_text(json.dumps(limits), encoding="utf-8")
        host_reservations.register_state_dir(str(self.state_dir), config_dir=self.config_dir)
        self.assertEqual(self._host_seats(self.LOCAL_HOST), 1)
        orca = stop_successor.ScenarioOrca(self.LOCAL_DID)
        orca.dest_run = stop_successor.ORIGIN_RUN
        return orca

    def _host_seats(self, host: str) -> int:
        code, rows, err = self._invoke("occupancy", "show", "--config-dir", str(self.config_dir), prepend_state_dir=False)
        self.assertEqual(code, 0, (rows, err))
        return rows[0]["hosts"][host]["total"]

    def _node_events(self, node: str, kind: str) -> list:
        return [
            ev for ev in ledger.Ledger(str(self.state_dir)).read_events()
            if ev.get("node") == node and ev.get("type") == kind
        ]

    def _assert_confirmed_local_release(self) -> None:
        receipts = self._node_events(self.LOCAL_NODE, "receipt")
        self.assertEqual((receipts[-1]["state"], receipts[-1]["reason"]), ("failed", "operator_stopped"))
        self.assertEqual([ev["status"] for ev in self._node_events(self.LOCAL_NODE, "worker_release")], ["stopped_and_released"])
        self.assertEqual([ev["status"] for ev in self._node_events(self.LOCAL_NODE, "release")], ["attempt_failed"])
        self.assertEqual(self._host_seats(self.LOCAL_HOST), 0)
        self.assertEqual(dispatch.count_inflight_dispatches(ledger.Ledger(str(self.state_dir)).read_events()), 0)

    def _assert_two_full_paged_reads(
        self, orca: stop_successor.ScenarioOrca, *, environment: str, run_id: str,
    ) -> None:
        list_calls = [argv for argv in orca.calls if stop_successor._verb(argv) == "worker-list"]
        self.assertEqual(orca.read_index, 2)
        self.assertGreaterEqual(len(list_calls), 4)
        for argv in list_calls:
            self.assertEqual(argv[argv.index("--environment") + 1], environment)
            self.assertEqual(argv[argv.index("--run") + 1], run_id)
            self.assertIn("--json", argv)
            self.assertIn("--full", argv)
        cursors = [argv[argv.index("--cursor") + 1] for argv in list_calls if "--cursor" in argv]
        self.assertTrue(any(cur.startswith("cur_1_") for cur in cursors), cursors)
        self.assertTrue(any(cur.startswith("cur_2_") for cur in cursors), cursors)

    def _populate_remote_live_shaped_run(
        self, orca: stop_successor.ScenarioOrca, *, include_same_task_ended: bool = False,
    ) -> None:
        orca.full_pages = True
        orca.page_size = 4
        # Stopped and released successor of the same task.
        orca.others.append({
            "dispatchId": "ctx_synth_succ_stopped",
            "taskId": orca.task,
            "runId": stop_successor.DEST_RUN,
            "workerState": "stopped",
            "dispatchStatus": "failed",
            "terminalState": "released",
            "agentTerminalHandle": "term_synth_succ_stopped",
            "resource": {"worktreeId": "wt_synth_succ_stopped"},
        })
        # Released rows of other tasks across pages.
        for idx in range(6):
            orca.others.append({
                "dispatchId": f"ctx_synth_rel_{idx}",
                "taskId": f"task_synth_rel_{idx}",
                "runId": stop_successor.DEST_RUN,
                "workerState": "succeeded",
                "dispatchStatus": "completed",
                "terminalState": "released",
                "agentTerminalHandle": f"term_synth_rel_{idx}",
                "resource": {"worktreeId": f"wt_synth_rel_{idx}"},
            })
        if include_same_task_ended:
            orca.others.append(_ended_row(
                "ctx_synth_same_task_done",
                orca.task,
                stop_successor.DEST_RUN,
                worker_state="succeeded",
                dispatch_status="completed",
                terminal_state=None,
                include_resource=True,
            ))
        # Retained and reclaimable ended rows of other tasks, as observed in live destination runs.
        orca.others.append(_ended_row(
            "ctx_synth_retained", "task_synth_retained", stop_successor.DEST_RUN, terminal_state="retained",
        ))
        orca.others.append(_ended_row(
            "ctx_synth_reclaimable", "task_synth_reclaimable", stop_successor.DEST_RUN, terminal_state="reclaimable",
        ))
        # Unreleased completed rows of other tasks with terminalState null and no handle or worktree id.
        for idx in range(4):
            orca.others.append(_ended_row(
                f"ctx_synth_done_{idx}",
                f"task_synth_done_{idx}",
                stop_successor.DEST_RUN,
                worker_state="succeeded",
                dispatch_status="completed",
                terminal_state=None,
                include_resource=(idx % 2 == 0),
            ))

    def _populate_local_live_shaped_run(self, orca: stop_successor.ScenarioOrca) -> None:
        orca.full_pages = True
        orca.page_size = 4
        for idx in range(6):
            orca.others.append({
                "dispatchId": f"ctx_synth_loc_rel_{idx}",
                "taskId": f"task_synth_loc_rel_{idx}",
                "runId": stop_successor.ORIGIN_RUN,
                "workerState": "succeeded",
                "dispatchStatus": "completed",
                "terminalState": "released",
                "agentTerminalHandle": f"term_synth_loc_rel_{idx}",
                "resource": {"worktreeId": f"wt_synth_loc_rel_{idx}"},
            })
        ended_shapes = (
            ("succeeded", "completed", True),
            ("succeeded", "completed", False),
            ("failed", "failed", True),
            ("stopped", "failed", False),
            ("stopped", "stopped", True),
        )
        for idx, (worker_state, dispatch_status, include_resource) in enumerate(ended_shapes):
            orca.others.append(_ended_row(
                f"ctx_synth_loc_ended_{idx}",
                f"task_synth_loc_ended_{idx}",
                stop_successor.ORIGIN_RUN,
                worker_state=worker_state,
                dispatch_status=dispatch_status,
                terminal_state=None,
                include_resource=include_resource,
            ))

    # ---- T1 ----

    def test_t1_remote_stop_skips_unreleased_ended_other_task_rows(self) -> None:
        orca = self._open_remote()
        self._populate_remote_live_shaped_run(orca, include_same_task_ended=False)
        code, rows, err = self._stop(orca)
        self.assertEqual(
            (code, rows[0]),
            (0, {"stopped": True, "released": True, "node": self.NODE,
                 "dispatch_id": self.REMOTE_DID, "reason": "operator_stopped"}),
            err,
        )
        self._assert_confirmed_release()
        self._assert_two_full_paged_reads(orca, environment=self.ENV, run_id=stop_successor.DEST_RUN)

    def test_t1_remote_stop_skips_unreleased_ended_same_task_row(self) -> None:
        orca = self._open_remote()
        self._populate_remote_live_shaped_run(orca, include_same_task_ended=True)
        code, rows, err = self._stop(orca)
        self.assertEqual(
            (code, rows[0]),
            (0, {"stopped": True, "released": True, "node": self.NODE,
                 "dispatch_id": self.REMOTE_DID, "reason": "operator_stopped"}),
            err,
        )
        self._assert_confirmed_release()
        self._assert_two_full_paged_reads(orca, environment=self.ENV, run_id=stop_successor.DEST_RUN)

    # ---- T2 ----

    def test_t2_remote_release_verify_stopped_skips_unreleased_ended_rows(self) -> None:
        orca = self._open_remote()
        self._populate_remote_live_shaped_run(orca, include_same_task_ended=True)
        orca.state = "stopped"
        orca.process = "released"
        orca.tasks[orca.task] = "failed"
        code, rows, err = self._release(orca)
        self.assertEqual(
            (code, rows[0]),
            (0, {"released": True, "node": self.NODE,
                 "dispatch_id": self.REMOTE_DID, "reason": "operator_stopped"}),
            err,
        )
        self._assert_confirmed_release()
        self._assert_two_full_paged_reads(orca, environment=self.ENV, run_id=stop_successor.DEST_RUN)
        self.assertNotIn("task-update", [stop_successor._verb(argv) for argv in orca.calls])

    # ---- T1b ----

    def test_t1b_local_stop_skips_ended_rows_and_frees_workstation_seat(self) -> None:
        orca = self._open_local()
        self._populate_local_live_shaped_run(orca)
        code, rows, err = self._invoke("stop", self.LOCAL_NODE, "--reason", "operator stop synth", runner=orca)
        self.assertEqual(
            (code, rows[0]),
            (0, {"stopped": True, "released": True, "node": self.LOCAL_NODE,
                 "dispatch_id": self.LOCAL_DID, "reason": "operator_stopped"}),
            err,
        )
        self._assert_confirmed_local_release()
        self._assert_two_full_paged_reads(orca, environment=stop_successor.LOCAL_ENV, run_id=stop_successor.ORIGIN_RUN)

    def test_t1b_local_release_verify_stopped_skips_ended_rows_and_frees_workstation_seat(self) -> None:
        orca = self._open_local()
        self._populate_local_live_shaped_run(orca)
        orca.state = "stopped"
        orca.process = "released"
        orca.tasks[orca.task] = "failed"
        code, rows, err = self._invoke(
            "release", self.LOCAL_NODE, "--reason", "operator checked", "--verify-stopped", runner=orca,
        )
        self.assertEqual(
            (code, rows[0]),
            (0, {"released": True, "node": self.LOCAL_NODE,
                 "dispatch_id": self.LOCAL_DID, "reason": "operator_stopped"}),
            err,
        )
        self._assert_confirmed_local_release()
        self._assert_two_full_paged_reads(orca, environment=stop_successor.LOCAL_ENV, run_id=stop_successor.ORIGIN_RUN)
        self.assertNotIn("task-update", [stop_successor._verb(argv) for argv in orca.calls])

    # ---- T3 (guard) ----

    def test_t3_live_successor_of_same_task_still_blocks(self) -> None:
        orca = self._open_remote()
        orca.add_successor(
            dispatch_id="ctx_synth_live_same_task",
            task_id=orca.task,
            handle="term_synth_live_same_task",
            worktree="wt_synth_live_same_task",
        )
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")

    # ---- T4 (guard) ----

    def test_t4_non_ended_same_task_row_without_identity_still_blocks(self) -> None:
        orca = self._open_remote()
        orca.others.append({
            "dispatchId": "ctx_synth_live_noid",
            "taskId": orca.task,
            "runId": stop_successor.DEST_RUN,
            "workerState": "running",
            "dispatchStatus": "dispatched",
            "terminalState": None,
            "resource": {},
        })
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")

    # ---- Guard: both workerState and dispatchStatus must be terminal ----

    def test_partially_terminal_unreleased_row_still_blocks(self) -> None:
        cases = (
            ("other_worker_only", False, "succeeded", "dispatched", "orca_worker_list_identity_missing"),
            ("other_dispatch_only", False, "running", "completed", "orca_worker_list_identity_missing"),
            ("same_worker_only", True, "succeeded", "dispatched", "orca_successor_dispatch_live"),
            ("same_dispatch_only", True, "running", "completed", "orca_successor_dispatch_live"),
        )
        for label, same_task, worker_state, dispatch_status, expected_reason in cases:
            self.tearDown()
            self.setUp()
            with self.subTest(case=label):
                orca = self._open_remote()
                orca.others.append({
                    "dispatchId": f"ctx_synth_{label}",
                    "taskId": orca.task if same_task else f"task_synth_{label}",
                    "runId": stop_successor.DEST_RUN,
                    "workerState": worker_state,
                    "dispatchStatus": dispatch_status,
                    "terminalState": None,
                    "resource": {},
                })
                code, rows, _ = self._stop(orca)
                self._assert_unconfirmed(code, rows, expected_reason)

    # ---- T5 ----

    def test_t5_ended_same_task_successor_with_active_terminal_blocks_stop(self) -> None:
        orca = self._open_remote()
        orca.others.append({
            "dispatchId": "ctx_synth_d2_active",
            "taskId": orca.task,
            "runId": stop_successor.DEST_RUN,
            "workerState": "succeeded",
            "dispatchStatus": "completed",
            "terminalState": "active",
            "agentTerminalHandle": "term_synth_d2_active",
            "resource": {"worktreeId": "wt_synth_d2_active"},
        })
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")

    def test_t5_ended_same_task_successor_with_active_terminal_blocks_release_verify_stopped(self) -> None:
        orca = self._open_remote()
        orca.state = "stopped"
        orca.process = "released"
        orca.tasks[orca.task] = "failed"
        orca.others.append({
            "dispatchId": "ctx_synth_d2_active",
            "taskId": orca.task,
            "runId": stop_successor.DEST_RUN,
            "workerState": "succeeded",
            "dispatchStatus": "completed",
            "terminalState": "active",
            "agentTerminalHandle": "term_synth_d2_active",
            "resource": {"worktreeId": "wt_synth_d2_active"},
        })
        before = self._ledger_bytes()
        code, rows, _ = self._release(orca)
        self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
        self.assertEqual(self._ledger_bytes(), before)
        self.assertEqual(self._seats(), 1)

    # ---- R1 matching-row terminal-liveness boundaries ----

    def test_ended_matching_row_by_dest_task_handle_or_worktree_with_active_terminal_blocks(self) -> None:
        for match_by in ("dest_task", "handle", "worktree"):
            self.tearDown()
            self.setUp()
            with self.subTest(match_by=match_by):
                orca = self._open_remote()
                dest_task = "task_synth_dest_only"
                row = {
                    "dispatchId": f"ctx_synth_match_{match_by}",
                    "taskId": dest_task if match_by == "dest_task" else f"task_synth_other_{match_by}",
                    "runId": stop_successor.DEST_RUN,
                    "workerState": "failed" if match_by == "worktree" else "succeeded",
                    "dispatchStatus": "failed" if match_by == "worktree" else "completed",
                    "terminalState": "active",
                    "agentTerminalHandle": orca.handle if match_by == "handle" else f"term_synth_other_{match_by}",
                    "resource": {"worktreeId": orca.worktree if match_by == "worktree" else f"wt_synth_other_{match_by}"},
                }
                orca.others.append(row)
                if match_by == "dest_task":
                    def _with_dest_task(argv, _orca=orca, _dt=dest_task, **kwargs):
                        res = _orca(argv, **kwargs)
                        if stop_successor._verb(argv) == "worker-show" and "--full" in argv:
                            doc = json.loads(res.stdout)
                            doc["result"]["taskId"] = _dt
                            return stop_successor._ok(doc["result"])
                        return res
                    code, rows, _ = self._invoke("stop", self.NODE, "--reason", "operator stop synth", runner=_with_dest_task)
                else:
                    code, rows, _ = self._stop(orca)
                self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")

    def test_ended_same_task_row_with_unreleased_or_live_terminal_variants_blocks(self) -> None:
        cases = (
            (
                "retained_with_terminal",
                {
                    "terminalState": "retained",
                    "agentTerminalHandle": "term_synth_retained",
                    "resource": {"worktreeId": "wt_synth_retained"},
                },
            ),
            (
                "null_state_with_handle",
                {
                    "terminalState": None,
                    "agentTerminalHandle": "term_synth_only_handle",
                    "resource": {},
                },
            ),
            (
                "null_state_with_worktree",
                {
                    "terminalState": None,
                    "resource": {"worktreeId": "wt_synth_only_wt"},
                },
            ),
            (
                "active_without_identity",
                {
                    "terminalState": "active",
                    "resource": {},
                },
            ),
            (
                "live_liveness_without_identity",
                {
                    "terminalState": None,
                    "liveness": "live",
                    "resource": {},
                },
            ),
            (
                "waiting_on_human",
                {
                    "terminalState": "reclaimable",
                    "waitingOnHuman": True,
                    "agentTerminalHandle": "term_synth_woh",
                    "resource": {"worktreeId": "wt_synth_woh"},
                },
            ),
        )
        for label, extra in cases:
            self.tearDown()
            self.setUp()
            with self.subTest(case=label):
                orca = self._open_remote()
                orca.others.append({
                    "dispatchId": f"ctx_synth_var_{label}",
                    "taskId": orca.task,
                    "runId": stop_successor.DEST_RUN,
                    "workerState": "succeeded",
                    "dispatchStatus": "completed",
                    **extra,
                })
                code, rows, _ = self._stop(orca)
                self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")

    def test_ended_same_task_row_with_no_live_terminal_skips(self) -> None:
        cases = (
            ("reclaimable", {"terminalState": "reclaimable"}),
            ("closed", {"terminalState": "closed"}),
            ("exited_liveness", {"terminalState": "retained", "liveness": "exited"}),
        )
        for label, extra in cases:
            self.tearDown()
            self.setUp()
            with self.subTest(case=label):
                orca = self._open_remote()
                orca.others.append({
                    "dispatchId": f"ctx_synth_nolive_{label}",
                    "taskId": orca.task,
                    "runId": stop_successor.DEST_RUN,
                    "workerState": "succeeded",
                    "dispatchStatus": "completed",
                    "agentTerminalHandle": f"term_synth_nolive_{label}",
                    "resource": {"worktreeId": f"wt_synth_nolive_{label}"},
                    **extra,
                })
                code, rows, err = self._stop(orca)
                self.assertEqual(
                    (code, rows[0]),
                    (0, {"stopped": True, "released": True, "node": self.NODE,
                         "dispatch_id": self.REMOTE_DID, "reason": "operator_stopped"}),
                    err,
                )
                self._assert_confirmed_release()


if __name__ == "__main__":
    unittest.main()
