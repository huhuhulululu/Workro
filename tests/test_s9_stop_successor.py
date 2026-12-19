"""Confirmed operator stop: end the Orca task and see no successor before the seat is released.

All Orca replies come from in-process fakes with synthetic ids; nothing here talks to a real Orca.
"""
from __future__ import annotations

import copy
import json
import os
import unittest

from tests import test_s9_stop_verb as stop_verb
from workro import dispatch, exec_local, host_reservations, ledger, orca_remote


ORIGIN_RUN = "run_synth_origin"


def synth_handle(dispatch_id: str) -> str:
    return f"term_synth_{dispatch_id}"


def synth_task(dispatch_id: str) -> str:
    return f"task_synth_{dispatch_id}"


def _ok(result) -> exec_local.CommandResult:
    return exec_local.CommandResult(0, json.dumps({"ok": True, "result": result}), "")


def _verb(argv) -> str | None:
    return argv[2] if len(argv) > 2 and argv[1] == "orchestration" else None


class CleanOrcaStop:
    """Answer the confirmed-stop calls with a clean result: task terminal, no other dispatch, process gone.

    Existing fakes call ``reply(argv)`` first and fall back to their own answer when it returns None.
    """

    def __init__(self) -> None:
        self.dispatch_ids: list[str] = []

    def reply(self, argv):
        verb = _verb(argv)
        if verb == "worker-show" and "--environment" not in argv:
            did = argv[argv.index("--dispatch") + 1]
            if did not in self.dispatch_ids:
                self.dispatch_ids.append(did)
            return _ok({"dispatchId": did, "taskId": synth_task(did), "runId": ORIGIN_RUN,
                        "state": "stopped", "terminal": synth_handle(did)})
        if verb == "task-update":
            return _ok({"id": argv[argv.index("--id") + 1], "status": argv[argv.index("--status") + 1]})
        if verb == "task-list":
            return _ok([{"id": synth_task(did), "status": "failed"} for did in self.dispatch_ids])
        if verb == "worker-list":
            return _ok({"workers": [clean_worker_row(did) for did in self.dispatch_ids]})
        return None


def clean_worker_row(dispatch_id: str) -> dict:
    return {
        "dispatchId": dispatch_id, "taskId": synth_task(dispatch_id), "runId": ORIGIN_RUN,
        "workerState": "stopped", "dispatchStatus": "failed",
        "agentTerminalHandle": synth_handle(dispatch_id), "terminalState": "released",
        "resource": {"worktreeId": f"wt_synth_{dispatch_id}"},
    }


def clean_stop_responses(dispatch_id: str) -> list:
    """The clean replies, in call order, for fakes that answer from a fixed list."""
    return [
        (0, {"ok": True, "result": {"dispatchId": dispatch_id, "taskId": synth_task(dispatch_id), "runId": ORIGIN_RUN,
                                    "state": "stopped", "terminal": synth_handle(dispatch_id)}}),
        (0, {"ok": True, "result": {"id": synth_task(dispatch_id), "status": "failed"}}),
        (0, {"ok": True, "result": [{"id": synth_task(dispatch_id), "status": "failed"}]}),
        (0, {"ok": True, "result": {"workers": [clean_worker_row(dispatch_id)]}}),
        (0, {"ok": True, "result": {"workers": [clean_worker_row(dispatch_id)]}}),
    ]


def clean_stop_calls(command: str, dispatch_id: str, environment: str) -> list:
    """The Orca calls the confirmed-stop check makes after the dispatch's own worker-show."""
    task = synth_task(dispatch_id)
    worker_list = [command, "orchestration", "worker-list", "--environment", environment,
                   "--run", ORIGIN_RUN, "--json", "--full"]
    return [
        [command, "orchestration", "worker-show", "--dispatch", dispatch_id, "--json"],
        [command, "orchestration", "task-update", "--id", task, "--status", "failed", "--run", ORIGIN_RUN, "--json"],
        [command, "orchestration", "task-list", "--run", ORIGIN_RUN, "--json"],
        worker_list,
        list(worker_list),
    ]


class ScenarioOrca:
    """A small stateful Orca: one stopped writer plus optional other dispatches, paged worker-list reads."""

    def __init__(self, dispatch_id: str, *, page_size: int | None = None) -> None:
        self.did = dispatch_id
        self.task = synth_task(dispatch_id)
        self.handle = synth_handle(dispatch_id)
        self.worktree = f"wt_synth_{dispatch_id}"
        self.state = "running"
        self.process = "active"
        self.stop_keeps_process = False
        self.tasks = {self.task: "dispatched"}
        self.task_update_fails = False
        self.task_update_ignored = False
        self.show_terminal = True
        self.row_handle = True
        self.others: list[dict] = []
        self.page_size = page_size
        self.snapshots: dict[int, list] = {}
        self.read_index = 0
        self.calls: list[list[str]] = []
        self.envs: list[dict] = []
        self.on_task_update = None
        self.on_list_page = None

    def own_row(self) -> dict:
        row = {
            "dispatchId": self.did, "taskId": self.task, "runId": ORIGIN_RUN,
            "workerState": self.state, "dispatchStatus": "failed" if self.state == "stopped" else "dispatched",
            "terminalState": self.process, "resource": {"worktreeId": self.worktree},
        }
        if self.row_handle:
            row["agentTerminalHandle"] = self.handle
        return row

    def add_successor(self, *, dispatch_id: str = "ctx_synthsucc1", task_id: str = "task_synth_reply",
                      handle: str | None = None, worktree: str | None = None) -> None:
        self.others.append({
            "dispatchId": dispatch_id, "taskId": task_id, "runId": ORIGIN_RUN,
            "workerState": "ready", "dispatchStatus": "dispatched", "terminalState": "active",
            "agentTerminalHandle": handle if handle is not None else self.handle,
            "resource": {"worktreeId": worktree if worktree is not None else self.worktree},
        })

    def __call__(self, argv, **kwargs):
        argv = list(argv)
        self.calls.append(argv)
        self.envs.append(dict(kwargs.get("env") or {}))
        verb = _verb(argv)
        if verb == "worker-stop":
            self.state = "stopped"
            if not self.stop_keeps_process:
                self.process = "released"
            return _ok({"dispatchId": self.did, "stopped": True})
        if verb == "worker-show":
            result = {"dispatchId": self.did, "taskId": self.task, "runId": ORIGIN_RUN, "state": self.state}
            if self.show_terminal:
                result["terminal"] = self.handle
            if "--environment" in argv:
                if self.state == "stopped":
                    result.update(stage="process_stopped", liveness="exited", waitingOnHuman="unknown")
                else:
                    result.update(stage="running", liveness="live")
                result["projection"] = {"resource": {"terminalState": self.process}}
            return _ok(result)
        if verb == "task-update":
            if self.task_update_fails:
                return exec_local.CommandResult(1, json.dumps({"ok": False, "error": {"code": "refused"}}), "")
            if not self.task_update_ignored:
                self.tasks[argv[argv.index("--id") + 1]] = argv[argv.index("--status") + 1]
            if self.on_task_update is not None:
                self.on_task_update(self)
            return _ok({"id": argv[argv.index("--id") + 1]})
        if verb == "task-list":
            return _ok([{"id": tid, "status": status} for tid, status in self.tasks.items()])
        if verb == "worker-list":
            cursor = argv[argv.index("--cursor") + 1] if "--cursor" in argv else None
            if cursor is None:
                self.read_index += 1
                read, offset = self.read_index, 0
                self.snapshots[read] = [self.own_row(), *copy.deepcopy(self.others)]
            else:
                _, read_s, offset_s = cursor.split("_")
                read, offset = int(read_s), int(offset_s)
            rows = self.snapshots[read]
            size = self.page_size or len(rows) or 1
            page = rows[offset:offset + size]
            result = {"workers": page}
            if offset + size < len(rows):
                result["nextCursor"] = f"cur_{read}_{offset + size}"
            if self.on_list_page is not None:
                self.on_list_page(self, read, offset)
            return _ok(result)
        raise AssertionError(f"unexpected Orca call: {argv}")


class StopSuccessorTests(unittest.TestCase):
    REPO = stop_verb.StopVerbTests.REPO
    PLAN_SHA = stop_verb.StopVerbTests.PLAN_SHA
    BASE_SHA = stop_verb.StopVerbTests.BASE_SHA
    REMOTE_DID = "ctx_remsucc01"
    NODE = "remote-1"
    ENV = "remote-a-env"
    HOST = "remote-box"

    setUp = stop_verb.StopVerbTests.setUp
    tearDown = stop_verb.StopVerbTests.tearDown
    _write_configs = stop_verb.StopVerbTests._write_configs
    _remote_orca_block = stop_verb.StopVerbTests._remote_orca_block
    _invoke = stop_verb.StopVerbTests._invoke
    _ledger_bytes = stop_verb.StopVerbTests._ledger_bytes
    _intake_plan_claim = stop_verb.StopVerbTests._intake_plan_claim
    _setup_open_remote_a_submit = stop_verb.StopVerbTests._setup_open_remote_a_submit

    def _open_remote(self) -> ScenarioOrca:
        self._setup_open_remote_a_submit(node_id=self.NODE, dispatch_id=self.REMOTE_DID, env_name=self.ENV)
        limits_path = self.config_dir / "limits.json"
        limits = json.loads(limits_path.read_text(encoding="utf-8"))
        limits["hosts"] = {self.HOST: {"placements": ["remote-a"], "max_total": 2, "max_heavy": 1}}
        limits_path.write_text(json.dumps(limits), encoding="utf-8")
        host_reservations.register_state_dir(str(self.state_dir), config_dir=self.config_dir)
        self.assertEqual(self._seats(), 1)
        return ScenarioOrca(self.REMOTE_DID)

    def _seats(self) -> int:
        code, rows, err = self._invoke("occupancy", "show", "--config-dir", str(self.config_dir), prepend_state_dir=False)
        self.assertEqual(code, 0, (rows, err))
        return rows[0]["hosts"][self.HOST]["total"]

    def _events(self, kind: str) -> list:
        return [ev for ev in ledger.Ledger(str(self.state_dir)).read_events()
                if ev.get("node") == self.NODE and ev.get("type") == kind]

    def _stop(self, orca: ScenarioOrca):
        return self._invoke("stop", self.NODE, "--reason", "operator stop synth", runner=orca)

    def _release(self, orca: ScenarioOrca):
        return self._invoke("release", self.NODE, "--reason", "operator checked", "--verify-stopped", runner=orca)

    def _assert_unconfirmed(self, code, rows, reason: str) -> None:
        receipts = self._events("receipt")
        self.assertEqual([(ev["state"], ev["status"], ev["reason"]) for ev in receipts],
                         [("writer_unconfirmed", "failed", reason)])
        self.assertEqual(self._events("worker_release"), [])
        self.assertEqual(self._events("release"), [])
        self.assertEqual((code, rows[0]), (1, {"stopped": False, "node": self.NODE,
                                               "dispatch_id": self.REMOTE_DID, "reason": reason}))
        self.assertEqual(self._seats(), 1)
        self.assertEqual(dispatch.count_inflight_dispatches(ledger.Ledger(str(self.state_dir)).read_events()), 1)

    def _assert_confirmed_release(self) -> None:
        receipts = self._events("receipt")
        self.assertEqual((receipts[-1]["state"], receipts[-1]["reason"]), ("failed", "operator_stopped"))
        self.assertEqual([ev["status"] for ev in self._events("worker_release")], ["stopped_and_released"])
        self.assertEqual([ev["status"] for ev in self._events("release")], ["attempt_failed"])
        self.assertEqual(self._seats(), 0)
        self.assertEqual(dispatch.count_inflight_dispatches(ledger.Ledger(str(self.state_dir)).read_events()), 0)

    def test_x1_successor_under_new_task_keeps_writer_unconfirmed(self) -> None:
        orca = self._open_remote()
        orca.on_task_update = lambda o: o.add_successor()
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")

    def test_x2_task_not_terminal_keeps_writer_unconfirmed(self) -> None:
        orca = self._open_remote()
        orca.task_update_ignored = True
        orca.tasks[orca.task] = "blocked"
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_task_not_terminal")

    def test_x3_remote_process_present_keeps_writer_unconfirmed(self) -> None:
        orca = self._open_remote()
        orca.stop_keeps_process = True
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_remote_process_present")

    def test_x4_later_verify_stopped_confirms_after_process_gone(self) -> None:
        orca = self._open_remote()
        orca.stop_keeps_process = True
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_remote_process_present")
        before = self._ledger_bytes()
        code, rows, _ = self._release(orca)
        self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
        self.assertEqual(self._ledger_bytes(), before)
        self.assertEqual(self._seats(), 1)
        orca.process = "released"
        code, rows, err = self._release(orca)
        self.assertEqual((code, rows[0]), (0, {"released": True, "node": self.NODE, "dispatch_id": self.REMOTE_DID,
                                              "reason": "operator_stopped"}), err)
        self._assert_confirmed_release()

    def test_x5_clean_stop_confirms_as_today(self) -> None:
        orca = self._open_remote()
        code, rows, err = self._stop(orca)
        self.assertEqual((code, rows[0]), (0, {"stopped": True, "released": True, "node": self.NODE,
                                              "dispatch_id": self.REMOTE_DID, "reason": "operator_stopped"}), err)
        self.assertEqual(len(self._events("receipt")), 1)
        self._assert_confirmed_release()
        self.assertEqual(orca.tasks[orca.task], "failed")

    def test_x6_task_update_failure_keeps_writer_unconfirmed(self) -> None:
        orca = self._open_remote()
        orca.task_update_fails = True
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_task_update_failed")
        self.assertFalse(any(_verb(argv) in ("task-list", "worker-list") for argv in orca.calls))

    def test_x7_task_calls_run_on_origin_side_without_environment(self) -> None:
        os.environ["ORCA_SYNTH_CALLER_SESSION"] = "session-synth"
        try:
            orca = self._open_remote()
            code, rows, err = self._stop(orca)
        finally:
            os.environ.pop("ORCA_SYNTH_CALLER_SESSION", None)
        self.assertEqual(code, 0, (rows, err))
        cfg, _ = orca_remote.parse_orca_remote_config(self._remote_orca_block(environment=self.ENV))
        expected = [
            orca_remote.build_worker_stop_argv(cfg, self.REMOTE_DID),
            orca_remote.build_worker_show_argv(cfg, self.REMOTE_DID),
            *clean_stop_calls("orca-rem", self.REMOTE_DID, self.ENV),
        ]
        self.assertEqual(orca.calls, expected)
        for argv, env in zip(orca.calls, orca.envs):
            if _verb(argv) in ("task-update", "task-list") or (_verb(argv) == "worker-show" and "--environment" not in argv):
                self.assertNotIn("--environment", argv)
                self.assertEqual(env.get("ORCA_SYNTH_CALLER_SESSION"), "session-synth", argv)
            else:
                self.assertIn("--environment", argv)
        self.assertEqual(orca.calls[0][2:5], ["worker-stop", "--environment", self.ENV])

    def test_x8_successor_in_second_complete_read_keeps_writer_unconfirmed(self) -> None:
        orca = self._open_remote()
        orca.page_size = 1
        orca.add_successor(dispatch_id="ctx_synthother1", task_id="task_synth_other",
                           handle="term_synth_other", worktree="wt_synth_other")
        orca.others[0]["terminalState"] = "released"

        def _create_during_first_read(o, read, offset):
            if read == 1 and offset == 0 and len(o.others) == 1:
                o.add_successor()

        orca.on_list_page = _create_during_first_read
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")
        first_read = [argv for argv in orca.calls if _verb(argv) == "worker-list"][:2]
        self.assertEqual(len(orca.snapshots[1]), 2)
        self.assertEqual(len(orca.snapshots[2]), 3)
        self.assertEqual(first_read[1][-2:], ["--cursor", "cur_1_1"])

    def test_x9_handle_only_in_show_terminal_blocks_other_task_dispatch(self) -> None:
        orca = self._open_remote()
        orca.row_handle = False
        orca.add_successor(dispatch_id="ctx_synthlive1", task_id="task_synth_unrelated", worktree="wt_synth_unrelated")
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")

    def test_x9_missing_handle_keeps_writer_unconfirmed(self) -> None:
        orca = self._open_remote()
        orca.row_handle = False
        orca.show_terminal = False
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_terminal_handle_missing")

    def test_x10_verify_stopped_without_stop_receipt_waits_for_process(self) -> None:
        orca = self._open_remote()
        orca.state = "stopped"
        orca.tasks[orca.task] = "failed"
        before = self._ledger_bytes()
        code, rows, _ = self._release(orca)
        self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
        self.assertEqual(self._ledger_bytes(), before)
        self.assertEqual(self._seats(), 1)
        orca.process = "released"
        code, rows, err = self._release(orca)
        self.assertEqual((code, rows[0]), (0, {"released": True, "node": self.NODE, "dispatch_id": self.REMOTE_DID,
                                              "reason": "operator_stopped"}), err)
        self._assert_confirmed_release()

    def test_incomplete_paged_read_keeps_writer_unconfirmed(self) -> None:
        orca = self._open_remote()
        orca.page_size = 1
        orca.add_successor(dispatch_id="ctx_synthother2", task_id="task_synth_other2",
                           handle="term_synth_other2", worktree="wt_synth_other2")
        orca.others[0]["terminalState"] = "released"
        real_call = orca.__call__

        def _broken_second_page(argv, **kwargs):
            if _verb(argv) == "worker-list" and "--cursor" in argv:
                orca.calls.append(list(argv))
                return exec_local.CommandResult(1, "", "page unavailable")
            return real_call(argv, **kwargs)

        code, rows, _ = self._invoke("stop", self.NODE, "--reason", "operator stop synth", runner=_broken_second_page)
        self._assert_unconfirmed(code, rows, "orca_worker_list_failed")


if __name__ == "__main__":
    unittest.main()
