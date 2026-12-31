"""Confirmed operator stop: end the Orca task and see no successor before the seat is released.

All Orca replies come from in-process fakes with synthetic ids; nothing here talks to a real Orca.
"""
from __future__ import annotations

import copy
import json
import os
import unittest
from unittest.mock import patch


from tests._helpers_stop_successor import (
    CleanOrcaStop,
    DEST_RUN,
    LOCAL_ENV,
    ORIGIN_RUN,
    ScenarioOrca,
    _StopSuccessorCase,
    _StopVerbBase,
    _ok,
    _verb,
    clean_destination_show,
    clean_stop_calls,
    clean_stop_responses,
    clean_worker_row,
    list_run,
    synth_handle,
    synth_task,
)
from workro import dispatch, exec_local, host_reservations, ledger, orca_remote


class StopSuccessorTests(_StopSuccessorCase):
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
        self.assertTrue(any(_verb(argv) == "task-list" for argv in orca.calls))
        self.assertFalse(any(_verb(argv) == "worker-list" for argv in orca.calls))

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

    def _assert_x11_missing_handle(self, verb: str, field: str) -> None:
        orca = self._open_remote()
        orca.show_terminal = False
        orca.row_handle = False
        orca.add_successor(dispatch_id="ctx_synthlive11", task_id="task_synth_unrelated", worktree="wt_synth_unrelated")

        def _misleading_handle(argv, **kwargs):
            res = orca(argv, **kwargs)
            if _verb(argv) != verb or "--full" not in argv:
                return res
            result = json.loads(res.stdout)["result"]
            if verb == "worker-show":
                result[field] = "term_synth_different"
            else:
                for row in result["workers"]:
                    if row["dispatchId"] == orca.did:
                        row[field] = "term_synth_different"
            return _ok(result)

        code, rows, _ = self._invoke("stop", self.NODE, "--reason", "operator stop synth", runner=_misleading_handle)
        self._assert_unconfirmed(code, rows, "orca_terminal_handle_missing")

    def test_x11_full_show_agent_handle_keeps_writer_unconfirmed(self) -> None:
        self._assert_x11_missing_handle("worker-show", "agentTerminalHandle")

    def test_x11_full_show_terminal_keeps_writer_unconfirmed(self) -> None:
        self._assert_x11_missing_handle("worker-show", "terminal")

    def test_x11_worker_row_terminal_keeps_writer_unconfirmed(self) -> None:
        self._assert_x11_missing_handle("worker-list", "terminal")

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

    # ---- Review findings of the earlier attempt ----

    def _add_paged_successor(self, orca: ScenarioOrca) -> None:
        # Page 1 holds only the stopped writer; the next page holds a live dispatch of another task that
        # shares its terminal handle and worktree.
        orca.page_size = 1
        orca.add_successor(dispatch_id="ctx_synthpaged1", task_id="task_synth_paged")

    def test_full_page_shape_cursor_is_followed(self) -> None:
        orca = self._open_remote()
        orca.full_pages = True
        self._add_paged_successor(orca)
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")
        cursors = [argv[-1] for argv in orca.calls if _verb(argv) == "worker-list" and "--cursor" in argv]
        self.assertEqual(cursors[:1], ["cur_1_1"])

    def test_full_page_shape_verify_stopped_keeps_seat(self) -> None:
        orca = self._open_remote()
        orca.full_pages = True
        orca.state = "stopped"
        orca.process = "released"
        orca.tasks[orca.task] = "failed"
        self._add_paged_successor(orca)
        before = self._ledger_bytes()
        code, rows, _ = self._release(orca)
        self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
        self.assertEqual(self._ledger_bytes(), before)
        self.assertEqual(self._seats(), 1)

    def test_has_more_without_cursor_is_a_failed_read(self) -> None:
        orca = self._open_remote()
        orca.full_pages = True
        orca.drop_cursor = True
        self._add_paged_successor(orca)
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_worker_list_failed")

    def test_remote_lists_the_destination_run(self) -> None:
        orca = self._open_remote()
        self.assertNotEqual(orca.dest_run, ORIGIN_RUN)
        code, rows, err = self._stop(orca)
        self.assertEqual(code, 0, (rows, err))
        self._assert_confirmed_release()
        runs = {argv[argv.index("--run") + 1] for argv in orca.calls if _verb(argv) == "worker-list"}
        self.assertEqual(runs, {DEST_RUN})
        task_runs = {argv[argv.index("--run") + 1] for argv in orca.calls if _verb(argv) in ("task-update", "task-list")}
        self.assertEqual(task_runs, {ORIGIN_RUN})

    def test_missing_destination_run_keeps_writer_unconfirmed(self) -> None:
        orca = self._open_remote()
        real_call = orca.__call__

        def _no_run(argv, **kwargs):
            res = real_call(argv, **kwargs)
            if _verb(argv) == "worker-show" and "--full" in argv:
                doc = json.loads(res.stdout)
                doc["result"].pop("runId")
                return exec_local.CommandResult(0, json.dumps(doc), "")
            return res

        code, rows, _ = self._invoke("stop", self.NODE, "--reason", "operator stop synth", runner=_no_run)
        self._assert_unconfirmed(code, rows, "orca_destination_run_id_missing")
        self.assertFalse(any(_verb(argv) == "worker-list" for argv in orca.calls))

    def test_missing_worktree_keeps_writer_unconfirmed(self) -> None:
        orca = self._open_remote()
        orca.row_worktree = False
        orca.show_worktree = False
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_worktree_id_missing")

    def test_worktree_from_show_blocks_other_dispatch_in_same_worktree(self) -> None:
        orca = self._open_remote()
        orca.row_worktree = False
        orca.add_successor(dispatch_id="ctx_synthwt1", task_id="task_synth_wt", handle="term_synth_wt")
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")

    def test_unreadable_worker_show_after_stop_writes_named_reason(self) -> None:
        orca = self._open_remote()
        orca.show_fails = True
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_worker_show_failed")
        self.assertFalse(any(_verb(argv) in ("task-update", "worker-list") for argv in orca.calls))

    def test_unreleased_row_with_incomplete_identity_keeps_seat(self) -> None:
        for field, value in (("resource", {}), ("taskId", None), ("agentTerminalHandle", None), ("dispatchId", None)):
            self.tearDown()
            self.setUp()
            with self.subTest(field=field):
                orca = self._open_remote()
                orca.add_successor(task_id="task_synth_other", handle="term_synth_other", worktree="wt_synth_other")
                orca.others[0][field] = value
                code, rows, _ = self._stop(orca)
                self._assert_unconfirmed(code, rows, "orca_worker_list_identity_missing")

    def test_local_stop_origin_calls_ignore_paired_selector_and_keep_session(self) -> None:
        node, did = stop_verb.StopVerbTests.NODE_ID, stop_verb.StopVerbTests.LOCAL_DID
        self._setup_open_local_submit(node_id=node, dispatch_id=did)
        orca = ScenarioOrca(did)
        orca.dest_run = ORIGIN_RUN

        def _route(argv, **kwargs):
            env = kwargs["env"]
            if "--environment" in argv:
                target = argv[argv.index("--environment") + 1]
            else:
                self.assertEqual(env.get("ORCA_SYNTH_CALLER_SESSION"), "session-synth")
                target = env.get("ORCA_ENVIRONMENT") or env.get("ORCA_PAIRING_CODE") or LOCAL_ENV
            if target != LOCAL_ENV:
                return exec_local.CommandResult(1, "", "dispatch unavailable on selected runtime")
            return orca(argv, **kwargs)

        selectors = {"ORCA_ENVIRONMENT": "paired-synth-env", "ORCA_PAIRING_CODE": "paired-synth-code"}
        with patch.dict(os.environ, {**selectors, "ORCA_SYNTH_CALLER_SESSION": "session-synth"}):
            code, rows, err = self._invoke("stop", node, "--reason", "operator stop synth", runner=_route)
            self.assertEqual({name: os.environ.get(name) for name in selectors}, selectors)
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"), err)
        self.assertEqual(orca.tasks[orca.task], "failed")

    def test_release_with_blocked_origin_task_is_read_only(self) -> None:
        orca = self._open_remote()
        orca.state = "stopped"
        orca.process = "released"
        before = self._ledger_bytes()

        for reason in ("operator checked", "   "):
            with self.subTest(reason=reason):
                orca.tasks[orca.task] = "blocked"
                code, rows, _ = self._invoke("release", self.NODE, "--reason", reason, "--verify-stopped", runner=orca)
                self.assertEqual(orca.tasks[orca.task], "blocked")
                self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
                self.assertEqual(self._ledger_bytes(), before)
                self.assertEqual(self._seats(), 1)

        orca.tasks[orca.task] = "failed"
        code, rows, err = self._release(orca)
        self.assertEqual((code, rows[0]["released"]), (0, True), err)
        self._assert_confirmed_release()
        self.assertNotIn("task-update", [_verb(argv) for argv in orca.calls])

    def test_server_record_after_stop_writes_named_reason(self) -> None:
        orca = self._open_remote()

        def _server_record(argv, **kwargs):
            res = orca(argv, **kwargs)
            if _verb(argv) == "worker-show" and "--environment" in argv:
                result = json.loads(res.stdout)["result"]
                result["stage"] = "server_record"
                return _ok(result)
            return res

        code, rows, _ = self._invoke("stop", self.NODE, "--reason", "operator stop synth", runner=_server_record)
        self._assert_unconfirmed(code, rows, "orca_worker_show_unverified")
        self.assertEqual([_verb(argv) for argv in orca.calls], ["worker-stop", "worker-show"])

    def test_stop_follows_more_than_64_pages_in_both_reads(self) -> None:
        orca = self._open_remote()
        orca.full_pages = True
        orca.page_size = 100
        for index in range(6400):
            orca.others.append({"dispatchId": f"ctx_synth_row_{index}", "terminalState": "released"})
        code, rows, err = self._stop(orca)
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"), err)
        self._assert_confirmed_release()
        pages = [argv for argv in orca.calls if _verb(argv) == "worker-list"]
        self.assertEqual(len(pages), 130)
        self.assertEqual(pages[64][-2:], ["--cursor", "cur_1_6400"])
        self.assertEqual(pages[129][-2:], ["--cursor", "cur_2_6400"])


if __name__ == "__main__":
    unittest.main()
