"""`workro stop` confirms a stop only when no writer for the task can still be running.

A stopped dispatch is not enough: its Orca task must be terminal, no other dispatch of that
task, terminal handle or worktree may be unreleased, and for remote placements the stopped
dispatch's own terminal must read released. Fake Orca runners only; synthetic ids.
"""
from __future__ import annotations

import json
import unittest

from tests import test_s9_stop_verb as _stop_verb
from workro import dispatch, exec_local, host_reservations, ledger, orca_remote

TASK_ID = "task_synth_writer1"
RUN_ID = "run_synth_shared1"
HANDLE = "term_synth_writer1"
WORKTREE = "wt_synth_writer1"
OTHER_DID = "ctx_synthother1"
SUCCESSOR_DID = "ctx_synthsucc1"
NOW = 1700010000.0


def _ok(result) -> exec_local.CommandResult:
    return exec_local.CommandResult(0, json.dumps({"ok": True, "result": result}), "")


def _verb(argv) -> str | None:
    return argv[2] if len(argv) >= 3 and argv[1] == "orchestration" else None


def clean_orca_reads(inner, calls=None, *, task_id: str = TASK_ID, run_id: str = RUN_ID):
    """Wrap an existing fake Orca runner so the stop checks read a clean Orca.

    worker-show answers gain the dispatch's task and run ids; task-update succeeds;
    task-list shows that task terminal; worker-list shows only the stopped dispatch, released.
    New calls go to ``calls`` when given: appended to a list, or passed to a callable.
    """
    shown: list[str] = []

    def _runner(argv, **kwargs):
        verb = _verb(argv)
        if verb in ("task-update", "task-list", "worker-list"):
            if callable(calls):
                calls(list(argv))
            elif calls is not None:
                calls.append(list(argv))
            if verb == "task-update":
                return _ok({"id": task_id, "status": argv[argv.index("--status") + 1]})
            if verb == "task-list":
                return _ok([{"id": task_id, "status": "failed"}])
            rows = [{"dispatchId": did, "taskId": task_id, "runId": run_id, "workerState": "stopped",
                     "dispatchStatus": "failed", "terminalState": "released"} for did in shown[-1:]]
            return _ok({"workers": rows})
        res = inner(argv, **kwargs)
        if verb == "worker-show" and res.returncode == 0:
            doc = exec_local._try_parse_json_obj(res.stdout)
            if doc is not None and isinstance(doc.get("result"), dict):
                doc["result"].setdefault("taskId", task_id)
                doc["result"].setdefault("runId", run_id)
                shown.append(argv[argv.index("--dispatch") + 1])
                res = exec_local.CommandResult(res.returncode, json.dumps(doc), res.stderr)
        return res

    return _runner


class FakeOrca:
    """One Orca run shared by every engine task, as on the live server."""

    def __init__(self, did: str) -> None:
        self.did = did
        self.calls: list[list[str]] = []
        self.tasks = {TASK_ID: "dispatched", "task_synth_other1": "dispatched"}
        self.workers = {
            did: self._worker(did, TASK_ID, HANDLE, WORKTREE),
            # A live writer of another engine task in the same run must not block the stop.
            OTHER_DID: self._worker(OTHER_DID, "task_synth_other1", "term_synth_other1", "wt_synth_other1"),
        }
        self.stop_leaves_process = False
        self.reply_after_stop = False
        self.task_update_rc = 0
        self.task_update_applies = True

    @staticmethod
    def _worker(did, task, handle, worktree):
        return {"dispatchId": did, "taskId": task, "runId": RUN_ID, "workerState": "ready",
                "dispatchStatus": "dispatched", "agentTerminalHandle": handle,
                "terminalState": "active", "resource": {"worktreeId": worktree}}

    def process_exits(self) -> None:
        self.workers[self.did]["terminalState"] = "released"

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        verb = _verb(argv)
        if verb == "worker-stop":
            w = self.workers[argv[argv.index("--dispatch") + 1]]
            w.update(workerState="stopped", dispatchStatus="failed")
            if not self.stop_leaves_process:
                w["terminalState"] = "released"
            if self.reply_after_stop:
                # A reply re-dispatches the writer under a new task on the same terminal and worktree.
                self.tasks["task_synth_reply1"] = "dispatched"
                self.workers[SUCCESSOR_DID] = self._worker(SUCCESSOR_DID, "task_synth_reply1", HANDLE, WORKTREE)
            return _ok({"dispatchId": w["dispatchId"], "stopped": True})
        if verb == "worker-show":
            w = self.workers[argv[argv.index("--dispatch") + 1]]
            stopped = w["workerState"] == "stopped"
            return _ok({
                "dispatchId": w["dispatchId"], "taskId": w["taskId"], "runId": RUN_ID,
                "state": w["workerState"], "stage": "process_stopped" if stopped else "running",
                "liveness": "exited" if stopped else "live", "waitingOnHuman": "unknown",
                "dispatch": {"id": w["dispatchId"], "status": w["dispatchStatus"], "runId": RUN_ID},
                "agentTerminalHandle": w["agentTerminalHandle"],
                "terminalResource": {"worktreeId": w["resource"]["worktreeId"]},
                "projection": {"resource": {"terminalState": w["terminalState"]}},
            })
        if verb == "task-update":
            if self.task_update_rc != 0:
                return exec_local.CommandResult(self.task_update_rc, "", "task update refused")
            task = argv[argv.index("--id") + 1]
            if self.task_update_applies:
                self.tasks[task] = argv[argv.index("--status") + 1]
            return _ok({"id": task, "status": self.tasks[task]})
        if verb == "task-list":
            return _ok([{"id": tid, "status": st} for tid, st in self.tasks.items()])
        if verb == "worker-list":
            return _ok({"workers": [dict(w) for w in self.workers.values()]})
        raise AssertionError(f"unexpected orca argv: {argv}")


_BORROWED = (
    "setUp", "tearDown", "_write_configs", "_remote_orca_block", "_invoke", "_ledger_bytes",
    "_intake_plan_claim", "_setup_open_local_submit", "_setup_open_remote_a_submit",
)


class StopSuccessorTests(unittest.TestCase):
    REPO = _stop_verb.StopVerbTests.REPO
    PLAN_SHA = _stop_verb.StopVerbTests.PLAN_SHA
    BASE_SHA = _stop_verb.StopVerbTests.BASE_SHA
    NODE_ID = _stop_verb.StopVerbTests.NODE_ID
    LOCAL_DID = _stop_verb.StopVerbTests.LOCAL_DID
    REMOTE_DID = _stop_verb.StopVerbTests.REMOTE_DID
    REMOTE_NODE = "remote-1"

    # -- fixtures ---------------------------------------------------------

    def _open_local(self) -> FakeOrca:
        self._setup_open_local_submit()
        self.node, self.did, self.host, self.pool = self.NODE_ID, self.LOCAL_DID, "local", "local"
        return FakeOrca(self.did)

    def _open_remote(self) -> FakeOrca:
        attempt, _ = self._setup_open_remote_a_submit(node_id=self.REMOTE_NODE, dispatch_id=self.REMOTE_DID)
        self.node, self.did, self.host, self.pool = self.REMOTE_NODE, self.REMOTE_DID, "remote-a", "remote"
        ok, err = host_reservations.reserve(
            self.host, self.pool, f"tok-{self.node}-{attempt}", 1, self.state_dir, cap=3,
            config_dir=self.config_dir, now=1700000002.0, node_id=self.node, task_id=self.node,
            attempt_id=attempt, dispatch_id=self.did, deadline_utc="2026-12-18T00:01:00Z",
        )
        self.assertTrue(ok, err)
        return FakeOrca(self.did)

    def _stop(self, orca: FakeOrca):
        return self._invoke("stop", self.node, "--reason", "operator stop", "--config-dir", str(self.config_dir), runner=orca)

    def _release(self, orca: FakeOrca):
        return self._invoke("release", self.node, "--reason", "process gone", "--verify-stopped", runner=orca)

    def _events(self, kind: str):
        events = ledger.Ledger(str(self.state_dir)).read_events()
        return [ev for ev in events if ev.get("node") == self.node and ev.get("type") == kind]

    def _seats(self) -> int:
        return host_reservations.counts(self.host, config_dir=self.config_dir, now=NOW).get(self.host, {}).get(self.pool, 0)

    def _assert_unconfirmed(self, code, rows, reason: str) -> None:
        self.assertEqual(code, 1, rows)
        self.assertEqual(rows[0], {"stopped": False, "node": self.node, "dispatch_id": self.did,
                                   "reason": reason, "state": "writer_unconfirmed"})
        receipts = self._events("receipt")
        self.assertEqual([(ev["state"], ev["status"], ev["reason"]) for ev in receipts],
                         [("writer_unconfirmed", "failed", reason)])
        self.assertEqual(receipts[0]["sample_ref"], self.did)
        self.assertEqual(self._events("worker_release"), [])
        self.assertEqual(self._events("release"), [])
        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual(dispatch.count_inflight_dispatches(events), 1)
        self.assertEqual(self._seats(), 1)

    def _assert_confirmed(self, rows) -> None:
        receipts = self._events("receipt")
        self.assertEqual((receipts[-1]["state"], receipts[-1]["status"], receipts[-1]["reason"]),
                         ("failed", "failed", "operator_stopped"))
        wrels = self._events("worker_release")
        self.assertEqual([(ev["status"], ev["command"]) for ev in wrels], [("stopped_and_released", "proof:orca_worker_show")])
        self.assertEqual([ev["status"] for ev in self._events("release")], ["attempt_failed"])
        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual(dispatch.count_inflight_dispatches(events), 0)
        self.assertEqual(self._seats(), 0)

    def _remote_argv(self, verb, *tail):
        return ["orca-rem", "orchestration", verb, "--environment", "remote-a-env", *tail]

    # -- acceptance -------------------------------------------------------

    def test_x1_successor_dispatch_on_same_terminal_and_worktree_keeps_stop_unconfirmed(self) -> None:
        orca = self._open_remote()
        orca.reply_after_stop = True
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_other_dispatch_live")
        self.assertEqual(orca.tasks[TASK_ID], orca_remote.OPERATOR_STOP_TASK_STATUS)

    def test_x2_stopped_dispatch_with_non_terminal_task_is_unconfirmed(self) -> None:
        orca = self._open_local()
        orca.task_update_applies = False
        orca.tasks[TASK_ID] = "blocked"
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_task_not_terminal")

    def test_x3_remote_process_still_present_is_unconfirmed(self) -> None:
        orca = self._open_remote()
        orca.stop_leaves_process = True
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_process_present")
        self.assertEqual(orca.tasks[TASK_ID], orca_remote.OPERATOR_STOP_TASK_STATUS)

    def test_x4_ignored_stop_confirms_later_through_release_verify_stopped(self) -> None:
        orca = self._open_remote()
        orca.stop_leaves_process = True
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_process_present")

        before = len(orca.calls)
        code, rows, err = self._release(orca)
        self.assertEqual(code, 1, (rows, err))
        self.assertEqual(rows[0], {"released": False, "reason": "orca_process_present"})
        self.assertEqual(self._events("worker_release"), [])
        self.assertEqual(self._seats(), 1)

        orca.process_exits()
        code, rows, err = self._release(orca)
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0], {"released": True, "node": self.node, "dispatch_id": self.did, "reason": "operator_stopped"})
        self._assert_confirmed(rows)
        # release --verify-stopped only reads; the task was ended by the stop.
        self.assertEqual({argv[2] for argv in orca.calls[before:]}, {"worker-show", "task-list", "worker-list"})

    def test_x5_clean_stop_is_confirmed_as_before(self) -> None:
        orca = self._open_remote()
        code, rows, err = self._stop(orca)
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0], {"stopped": True, "released": True, "node": self.node,
                                   "dispatch_id": self.did, "reason": "operator_stopped"})
        self._assert_confirmed(rows)
        self.assertEqual(len(self._events("receipt")), 1)
        self.assertEqual(orca.calls, [
            self._remote_argv("worker-stop", "--dispatch", self.did),
            self._remote_argv("worker-show", "--dispatch", self.did, "--json"),
            self._remote_argv("task-update", "--id", TASK_ID, "--status", "failed", "--run", RUN_ID, "--json"),
            self._remote_argv("task-list", "--run", RUN_ID, "--json"),
            self._remote_argv("worker-list", "--run", RUN_ID, "--json", "--full"),
        ])
        self.assertEqual(orca.tasks, {TASK_ID: "failed", "task_synth_other1": "dispatched"})

    def test_x5_clean_local_stop_is_confirmed_as_before(self) -> None:
        orca = self._open_local()
        code, rows, err = self._stop(orca)
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0]["reason"], "operator_stopped")
        self._assert_confirmed(rows)
        self.assertEqual([argv[2:4] + argv[4:5] for argv in orca.calls], [
            ["worker-stop", "--environment", "local"], ["worker-show", "--environment", "local"],
            ["task-update", "--environment", "local"], ["task-list", "--environment", "local"],
            ["worker-list", "--environment", "local"],
        ])

    def test_x6_task_update_failure_is_unconfirmed_with_named_reason(self) -> None:
        orca = self._open_remote()
        orca.task_update_rc = 1
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_task_update_failed")
        self.assertEqual(orca.tasks[TASK_ID], "dispatched")

    def test_unreadable_reads_are_named(self) -> None:
        for verb, reason in (("task-list", "orca_task_list_unreadable"), ("worker-list", "orca_worker_list_unreadable")):
            with self.subTest(verb=verb):
                self.tearDown()
                self.setUp()
                orca = self._open_remote()

                def runner(argv, _verb_name=verb, **kwargs):
                    if _verb(argv) == _verb_name:
                        return exec_local.CommandResult(1, "", "unavailable")
                    return orca(argv, **kwargs)

                code, rows, _ = self._invoke("stop", self.node, "--reason", "operator stop", runner=runner)
                self._assert_unconfirmed(code, rows, reason)

    def test_remote_process_state_absent_is_unconfirmed(self) -> None:
        orca = self._open_remote()

        def runner(argv, **kwargs):
            res = orca(argv, **kwargs)
            doc = json.loads(res.stdout) if res.stdout else None
            if _verb(argv) == "worker-show":
                doc["result"].pop("projection")
            elif _verb(argv) == "worker-list":
                for row in doc["result"]["workers"]:
                    row.pop("terminalState")
            else:
                return res
            return exec_local.CommandResult(0, json.dumps(doc), "")

        code, rows, _ = self._invoke("stop", self.node, "--reason", "operator stop", runner=runner)
        self._assert_unconfirmed(code, rows, "orca_process_state_unreadable")

    # -- review findings, attempt 2 ----------------------------------------

    def test_related_dispatch_on_a_later_worker_list_page_keeps_stop_unconfirmed(self) -> None:
        orca = self._open_remote()
        # An older writer on the same worktree, under another task, still holds its terminal.
        orca.workers["ctx_synthold1"] = FakeOrca._worker("ctx_synthold1", "task_synth_old1", "term_synth_old1", WORKTREE)
        cursor = "cur_synth_page2"
        pages: list[list[str]] = []

        def runner(argv, **kwargs):
            if _verb(argv) != "worker-list":
                return orca(argv, **kwargs)
            pages.append(list(argv))
            orca.calls.append(list(argv))
            rows = [dict(w) for w in orca.workers.values()]
            older = [w for w in rows if w["dispatchId"] == "ctx_synthold1"]
            first = [w for w in rows if w["dispatchId"] != "ctx_synthold1"]
            first += [FakeOrca._worker(f"ctx_synthfill{i:02d}", f"task_synth_fill{i:02d}", f"term_synth_fill{i:02d}",
                                       f"wt_synth_fill{i:02d}") for i in range(99)]
            if "--cursor" not in argv:
                return _ok({"workers": first, "page": {"hasMore": True, "nextCursor": cursor}})
            self.assertEqual(argv[argv.index("--cursor") + 1], cursor)
            return _ok({"workers": older, "page": {"hasMore": False, "nextCursor": None}})

        code, rows, _ = self._invoke("stop", self.node, "--reason", "operator stop", runner=runner)
        self._assert_unconfirmed(code, rows, "orca_other_dispatch_live")
        self.assertEqual(len(pages), 2)
        self.assertEqual(pages[1][-2:], ["--cursor", cursor])

    def test_worker_list_with_more_pages_but_no_cursor_is_unreadable(self) -> None:
        orca = self._open_remote()

        def runner(argv, **kwargs):
            res = orca(argv, **kwargs)
            if _verb(argv) != "worker-list":
                return res
            doc = json.loads(res.stdout)
            doc["result"]["page"] = {"hasMore": True, "nextCursor": None}
            return exec_local.CommandResult(0, json.dumps(doc), "")

        code, rows, _ = self._invoke("stop", self.node, "--reason", "operator stop", runner=runner)
        self._assert_unconfirmed(code, rows, "orca_worker_list_unreadable")

    def test_local_successor_on_handed_on_worktree_keeps_stop_unconfirmed(self) -> None:
        orca = self._open_local()
        orca.reply_after_stop = True

        def runner(argv, **kwargs):
            res = orca(argv, **kwargs)
            verb = _verb(argv)
            if verb not in ("worker-show", "worker-list"):
                return res
            doc = json.loads(res.stdout)
            if verb == "worker-show":
                # The transferred resource: the stopped dispatch names its worktree and successor
                # only through workspace and handedOnTo.
                doc["result"].pop("agentTerminalHandle")
                doc["result"].pop("terminalResource")
                doc["result"]["workspace"] = WORKTREE
                doc["result"]["handedOnTo"] = SUCCESSOR_DID
            else:
                for row in doc["result"]["workers"]:
                    if row["dispatchId"] == self.did:
                        row.update(agentTerminalHandle=None, resource=None,
                                   projection={"workspace": {"id": WORKTREE}})
                    elif row["dispatchId"] == SUCCESSOR_DID:
                        # Neither the task nor the handle links the successor; only the worktree does.
                        row["agentTerminalHandle"] = "term_synth_succ1"
            return exec_local.CommandResult(0, json.dumps(doc), "")

        code, rows, _ = self._invoke("stop", self.node, "--reason", "operator stop", runner=runner)
        self._assert_unconfirmed(code, rows, "orca_other_dispatch_live")

    def test_local_handed_on_successor_missing_from_listing_is_unconfirmed(self) -> None:
        orca = self._open_local()

        def runner(argv, **kwargs):
            res = orca(argv, **kwargs)
            if _verb(argv) != "worker-show":
                return res
            doc = json.loads(res.stdout)
            doc["result"]["handedOnTo"] = SUCCESSOR_DID
            return exec_local.CommandResult(0, json.dumps(doc), "")

        code, rows, _ = self._invoke("stop", self.node, "--reason", "operator stop", runner=runner)
        self._assert_unconfirmed(code, rows, "orca_successor_not_listed")

    def test_remote_dispatch_still_live_after_worker_stop_is_unconfirmed(self) -> None:
        orca = self._open_remote()

        def runner(argv, **kwargs):
            if _verb(argv) == "worker-stop":
                # The stop reports success, but the writer keeps running.
                orca.calls.append(list(argv))
                return _ok({"dispatchId": self.did, "stopped": True})
            return orca(argv, **kwargs)

        code, rows, _ = self._invoke("stop", self.node, "--reason", "operator stop", runner=runner)
        self._assert_unconfirmed(code, rows, "worker_still_live")
        # The task is still ended so nothing can re-dispatch it.
        self.assertEqual(orca.tasks[TASK_ID], orca_remote.OPERATOR_STOP_TASK_STATUS)

        orca.workers[self.did].update(workerState="stopped", dispatchStatus="failed", terminalState="released")
        code, rows, err = self._release(orca)
        self.assertEqual(code, 0, (rows, err))
        self._assert_confirmed(rows)

    def test_remote_worker_show_failure_after_worker_stop_is_unconfirmed(self) -> None:
        orca = self._open_remote()

        def runner(argv, **kwargs):
            if _verb(argv) == "worker-show":
                return exec_local.CommandResult(1, "", "unavailable")
            return orca(argv, **kwargs)

        code, rows, _ = self._invoke("stop", self.node, "--reason", "operator stop", runner=runner)
        self._assert_unconfirmed(code, rows, "worker_status_unreadable")


# Reuse the stop-verb fixtures without inheriting (and re-running) its tests.
for _name in _BORROWED:
    setattr(StopSuccessorTests, _name, getattr(_stop_verb.StopVerbTests, _name))


if __name__ == "__main__":
    unittest.main()
