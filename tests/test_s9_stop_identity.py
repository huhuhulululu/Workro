"""Confirm operator stops against paged, sparse Orca worker lists."""
from __future__ import annotations

import json
import subprocess
import time
import unittest
from unittest.mock import patch

from tests import _helpers_stop_successor as successor
from workro import exec_local, exec_local_support, host_reservations


def _sparse_row(index: int, state: str = "succeeded") -> dict:
    did = f"ctx_sparse{index}"
    return {
        "dispatchId": did, "taskId": successor.synth_task(did), "terminalState": None,
        "workerState": state, "dispatchStatus": "completed" if state == "succeeded" else "failed",
    }


def _identity(did: str) -> dict:
    return {
        "dispatchId": did, "taskId": successor.synth_task(did), "terminal": {"handle": successor.synth_handle(did)},
        "projection": {"resource": {"worktreeId": f"wt_synth_{did}"}}, "stage": "settled", "liveness": "exited",
    }


def _lookups(orca) -> list[list[str]]:
    return [argv for argv in orca.calls if successor._verb(argv) == "worker-show"
            and argv[argv.index("--dispatch") + 1] != orca.did]


def _stopped(orca) -> None:
    orca.state = "stopped"
    orca.process = "released"
    orca.tasks[orca.task] = "failed"


DESTINATION = "env_synth_destination"


def _server_record(did: str, run: str = successor.ORIGIN_RUN) -> dict:
    return {
        "dispatch": {"id": did, "taskId": successor.synth_task(did), "runId": run},
        "worker": {"stage": "server_record", "agentTerminalHandle": None, "worktreeId": None},
        "server": {"environmentId": DESTINATION}, "observation": {"status": "unverifiable"},
    }


def _full_identity(did: str) -> dict:
    return {
        "dispatch": {"id": did, "taskId": successor.synth_task(did), "runId": successor.DEST_RUN},
        "worker": {"stage": "settled", "agentTerminalHandle": successor.synth_handle(did),
                   "worktreeId": f"wt_synth_{did}"},
        "projection": {"liveness": {"verdict": "exited"}, "resource": {"terminalState": "released"}},
    }


def unmaterialized_show(did: str, stage: str = "worktree_create") -> dict:
    return {
        "dispatch": {"id": did, "taskId": successor.synth_task(did), "runId": successor.ORIGIN_RUN,
                     "status": "failed", "assigneeHandle": None, "assigneePaneKey": None,
                     "processIncarnation": None, "completedAt": 1},
        "worker": {"dispatchId": did, "state": "failed", "stage": stage, "agentTerminalHandle": None,
                   "worktreeId": None, "effects": [], "residualResources": []},
        "projection": {"dispatchId": did, "stage": {"worker": "failed", "dispatch": "failed", "detail": stage,
                                                   "activity": "unknown"}, "workspace": None,
                       "evidence": {"durable": True, "liveStatus": "unavailable", "lastObservedAt": None},
                       "outcome": "failed", "resource": {"state": "absent", "reason": "not_materialized"},
                       "liveness": ({"verdict": "exited", "source": "execution_host"} if stage == "released"
                                    else {"verdict": "unverifiable", "reason": "missing_status"})},
        "terminal": None, "terminalResource": None, "observation": {"status": "unattached", "exactWorker": False},
    }


def unmaterialized_row(did, stage="worktree_create"):
    projection = unmaterialized_show(did, stage)["projection"]
    projection.update(role="worker", parent=None, provider=None, host={"kind": "local", "id": "local"},
                      nextAction={"kind": "none", "argv": []}, attention={"categories": ["failure"], "requiresAction": True})
    return {"dispatchId": did, "taskId": successor.synth_task(did), "workerState": "failed", "dispatchStatus": "failed",
            "agentTerminalHandle": None, "terminalState": None, "coordinatedFrom": None, "resource": None,
            "projection": projection}


def conflicting_activity(record, stage):
    projection = record["projection"]
    missing = {"verdict": "unverifiable", "reason": "missing_status"}
    yield record, "liveness", "live"
    yield record, "liveness", None
    yield record, "liveness", {"verdict": "dead"}
    yield record, "liveness", "unverifiable"
    yield record, "waitingOnHuman", True
    yield record, "waitingOnHuman", 0
    yield projection, "stage", None
    yield projection, "stage", {"worker": "running"}
    yield projection, "stage", {"dispatch": "dispatched"}
    yield projection, "outcome", "succeeded"
    yield projection, "liveness", {"verdict": "live"}
    yield projection, "liveness", "exited"
    yield projection, "liveness", {"verdict": False}
    yield projection, "liveness", dict(missing, reason="other")
    yield projection, "liveness", dict(missing, extra=True)
    yield record, "history", [{"liveness": "live"}]
    for state in ("active", "live", "reclaimable", False):
        yield record, "terminalState", state
    yield record, "terminalHandle", "term_x"
    yield record, "resource", {"state": "absent", "reason": "not_materialized", "terminalHandle": "term_x"}
    for resource in (False, {}, {"state": "present", "terminalHandle": "term_x"},
                     {"state": "present", "reason": "not_materialized"}, {"state": "absent"},
                     {"state": "absent", "reason": "other"}):
        yield record, "resource", resource
        yield projection, "resource", resource
    for observation in (False, {"status": "attached"}, {"status": "other"}, {"exactWorker": False},
                        {"status": "unattached", "exactWorker": True}, {"status": "unattached", "exactWorker": 0}):
        yield record, "observation", observation
    yield projection, "stage", {"activity": "running"}
    yield record, "taskId", "task_other"
    yield projection, "taskId", "task_other"
    for nested in ({"taskId": "task_other"}, {"terminalState": "released"}, {"terminalHandle": "term_x"},
                   {"resource": {"state": "present"}}, {"observation": {"status": "attached"}},
                   {"projection": {"stage": {"activity": "running"}}}):
        yield record, "history", [nested]
    if stage == "released":
        yield projection, "liveness", missing


def conflicting_row_fields():
    return (
        {"agentTerminalHandle": "term_x"}, {"terminal": {"handle": "term_x"}},
        {"worktreeId": "wt_x"}, {"resource": {"worktreeId": "wt_x"}},
        {"projection": {"worktreeId": "wt_x"}}, {"projection": {"resource": {"worktreeId": "wt_x"}}},
        {"workerState": "running"}, {"workerState": None}, {"dispatchStatus": "dispatched"},
    )


class _OriginOrca(successor.ScenarioOrca):
    def __init__(self, did: str, local_rows: int, remote_rows: int) -> None:
        super().__init__(did, page_size=100, full_pages=True)
        self.dest_run = successor.ORIGIN_RUN
        self.origins = {}
        self.destinations = {}
        for index in range(local_rows + remote_rows):
            row = _sparse_row(index)
            other = row["dispatchId"]
            row.update(runId=self.dest_run, resource=None, projection=None)
            if index < local_rows:
                row["projection"] = {"host": {"kind": "local"}}
                self.origins[other] = _identity(other)
            else:
                self.origins[other] = _server_record(other)
                self.destinations[other] = _full_identity(other)
            self.others.append(row)
        self.on_other_show = self.show_other

    def show_other(self, did, timeout):
        environment = self.calls[-1][4]
        if environment == successor.LOCAL_ENV:
            return successor._ok(self.origins[did])
        if environment == DESTINATION:
            return successor._ok(self.destinations[did])
        raise AssertionError("unexpected lookup environment")


class StopIdentityTests(successor._StopSuccessorCase):
    def test_conflicting_unmaterialized_activity_keeps_seat(self):
        orca = self._open_unmaterialized()
        row = orca.others[0]
        did = row["dispatchId"]
        for stage in ("worktree_create", "released"):
            full = orca.origins[did] = unmaterialized_show(did, stage)
            row.update(unmaterialized_row(did, stage))
            for record in (full, row):
                for block, key, value in conflicting_activity(record, stage):
                    with self.subTest(stage=stage, full=record is full, key=key, value=value), patch.dict(block, {key: value}):
                        code, rows, _ = self._release(orca)
                        self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
                        self.assertEqual(self._seats(), 1)
        for fields in conflicting_row_fields():
            with self.subTest(fields=fields), patch.dict(row, fields):
                code, rows, _ = self._release(orca)
                self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
                self.assertEqual(self._seats(), 1)
        self._assert_released(self._release(orca))

    def _open_unmaterialized(self, count=1):
        orca = self._open_origin(local_rows=count, remote_rows=0)
        for row in orca.others:
            did = row["dispatchId"]
            row.update(unmaterialized_row(did))
            orca.origins[did] = unmaterialized_show(did)
        _stopped(orca)
        return orca

    def test_unmaterialized_dispatch_allows_stop(self):
        orca = self._open_unmaterialized()
        self._assert_released(self._stop(orca))
        self.assertEqual([argv[6:] for argv in _lookups(orca)], [["ctx_sparse0", "--json", "--full"]] * 2)

    def test_unmaterialized_dispatch_requires_complete_fresh_proof(self):
        orca = self._open_unmaterialized()
        did = orca.others[0]["dispatchId"]
        result = orca.origins[did] = unmaterialized_show(did, "released")
        orca.others[0].update(unmaterialized_row(did, "released"))
        missing = object()
        for block, changes in (
            (result, {"terminal": [missing, {}], "terminalResource": [missing, {}], "cached": [True],
                      "partial": [True], "dispatchId": ["ctx_other"]}),
            (result["dispatch"], {"id": ["ctx_other"], "status": ["dispatched"], "assigneeHandle": ["term_x"],
                                  "assigneePaneKey": [1], "processIncarnation": [{}]}),
            (result["worker"], {"dispatchId": ["ctx_other"], "state": ["running"], "stage": ["ready", "server_record"],
                                "worktreeId": [missing, "wt_x"], "agentTerminalHandle": [missing, "term_x"],
                                "effects": [[1], {}], "residualResources": [missing, [1], None]}),
            (result["projection"], {"dispatchId": ["ctx_other"], "resource": [missing]}),
            (result["projection"]["resource"], {"state": ["present"], "reason": ["other"], "worktreeId": ["wt_x"]}),
        ):
            for field, values in changes.items():
                for value in values:
                    with self.subTest(field=field, value=value), patch.dict(block):
                        if value is missing:
                            del block[field]
                        else:
                            block[field] = value
                        code, rows, _ = self._release(orca)
                        self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
                        self.assertEqual(self._seats(), 1)
        self._assert_released(self._release(orca))

    def test_unmaterialized_dispatch_gaining_resources_on_reread_blocks_stop(self):
        orca = self._open_unmaterialized()
        _stopped(orca)
        for change in ({"agentTerminalHandle": "term_x"}, {"resource": {"worktreeId": "wt_x"}},
                       {"terminalState": "active"}, {"terminalState": "released"},
                       {"agentTerminalHandle": "term_x", "resource": {"worktreeId": "wt_x"}},
                       {"projection": {"resource": {"worktreeId": "wt_x"}}}, {"taskId": None}):
            with self.subTest(change=change), patch.dict(orca.others[0]):
                orca.read_index = 0
                def change_row(o, read, offset):
                    if read == 1:
                        o.others[0].update(change)

                orca.on_list_page = change_row
                code, rows, _ = self._release(orca)
                self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
                self.assertEqual(orca.read_index, 2)
                self.assertEqual(self._seats(), 1)

    def test_unmaterialized_dispatch_proof_must_hold_on_final_read(self):
        orca = self._open_unmaterialized(2)
        new_row = orca.others.pop()
        def change_snapshot(o, read, offset):
            if read == 1:
                o.others.append(new_row)
            if read == 3:
                o.origins["ctx_sparse0"]["partial"] = True

        orca.on_list_page = change_snapshot
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_worker_list_identity_missing")
        self.assertEqual([argv[6] for argv in _lookups(orca)], ["ctx_sparse0", "ctx_sparse0", "ctx_sparse1", "ctx_sparse0"])

    def test_unmaterialized_dispatch_with_same_task_blocks_stop(self):
        orca = self._open_unmaterialized()
        row = orca.others[0]
        del row["taskId"]
        orca.origins[row["dispatchId"]]["dispatch"]["taskId"] = orca.task
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")

    @patch.object(exec_local_support, "_IDENTITY_LOOKUP_LIMIT", 3)
    def test_unmaterialized_dispatches_count_against_budget_on_each_stop(self):
        orca = self._open_unmaterialized(4)
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_worker_list_identity_lookup_budget_exceeded")
        self.assertEqual(len(_lookups(orca)), 3)
        del orca.others[1:]
        self._assert_released(self._release(orca))
        self.assertEqual(_lookups(orca)[3:], [_lookups(orca)[0]] * 2)

    def _seats(self) -> int:
        if self.ENV == successor.LOCAL_ENV:
            counts = host_reservations.counts("local", config_dir=self.config_dir, now=1700010000.0)
            return counts.get("local", {}).get("local", 0)
        return super()._seats()

    def _open_sparse(self, count: int = 1):
        orca = self._open_remote()
        orca.others.extend(_sparse_row(index) for index in range(count))
        orca.on_other_show = lambda did, timeout: successor._ok(_identity(did))
        return orca

    def _open_origin(self, *, local_rows: int = 0, remote_rows: int = 1) -> _OriginOrca:
        self.ENV = successor.LOCAL_ENV
        self.REMOTE_DID = "ctx_local1"
        self._setup_open_local_submit(node_id=self.NODE, dispatch_id=self.REMOTE_DID)
        self.assertEqual(self._seats(), 1)
        return _OriginOrca(self.REMOTE_DID, local_rows, remote_rows)

    def _assert_released(self, result) -> None:
        code, rows, err = result
        self.assertEqual((code, rows[0].get("released"), rows[0]["reason"]), (0, True, "operator_stopped"), err)
        self._assert_confirmed_release()

    def _assert_paged_confirmation(self, *, local: bool, verify: bool) -> None:
        if local:
            self.ENV = successor.LOCAL_ENV
            self._setup_open_local_submit(node_id=self.NODE, dispatch_id="ctx_local1")
            orca = successor.ScenarioOrca("ctx_local1")
            orca.dest_run = successor.ORIGIN_RUN
            self.assertEqual(self._seats(), 1)
        else:
            orca = self._open_remote()
        orca.full_pages = True
        orca.page_size = 100
        orca.add_successor(task_id=orca.task)
        orca.others[0].update(workerState="stopped", dispatchStatus="failed", terminalState="released")
        orca.others.extend({"dispatchId": f"ctx_released{i}", "terminalState": "released"} for i in range(927))
        for index, terminal in enumerate(("retained", "reclaimable")):
            row = successor.clean_worker_row(f"ctx_other{index}", orca.dest_run)
            row["terminalState"] = terminal
            orca.others.append(row)
        states = ("succeeded", "failed", "stopped") if local else ("succeeded",)
        for index in range(22):
            orca.others.insert(40 * index + 1, _sparse_row(index, states[index % len(states)]))
        orca.on_other_show = lambda did, timeout: successor._ok(_identity(did))
        if verify:
            _stopped(orca)
            self._assert_released(self._release(orca))
        else:
            self._assert_released(self._stop(orca))

        lists = [argv for argv in orca.calls if successor._verb(argv) == "worker-list"]
        self.assertEqual(len(lists), 20)
        for argv in lists:
            self.assertEqual(argv[3:9], ["--environment", self.ENV, "--run", orca.dest_run, "--json", "--full"])
        self.assertEqual([argv[3:] for argv in _lookups(orca)], [
            ["--environment", self.ENV, "--dispatch", f"ctx_sparse{index}", "--json", "--full"] for index in range(22)
        ])
        # All pages of the first snapshot precede the lookups. All pages of the second follow them.
        self.assertEqual(orca.calls[-42:], lists[:10] + _lookups(orca) + lists[10:])

    def test_t1_remote_stop_after_successor_released(self) -> None:
        self._assert_paged_confirmation(local=False, verify=False)

    def test_t1_remote_verify_after_successor_released(self) -> None:
        self._assert_paged_confirmation(local=False, verify=True)

    def test_t1b_local_stop_after_successor_released(self) -> None:
        self._assert_paged_confirmation(local=True, verify=False)

    def test_t1b_local_verify_after_successor_released(self) -> None:
        self._assert_paged_confirmation(local=True, verify=True)

    def _assert_mixed_origin_release(self, *, verify: bool) -> None:
        orca = self._open_origin(local_rows=147, remote_rows=100)
        orca.page_size = 110
        # Encounter a server record on the first page, before even the previous lookup cap.
        orca.others.insert(1, orca.others.pop())
        sparse_ids = [row["dispatchId"] for row in orca.others]
        for index, state in enumerate(("retained", "reclaimable")):
            row = successor.clean_worker_row(f"ctx_other{index}")
            row["terminalState"] = state
            orca.others.append(row)
        orca.others.extend({"dispatchId": f"ctx_released{i}", "terminalState": "released"} for i in range(872))
        for index, result in enumerate(orca.destinations.values()):
            result["worker"].update(
                stage="process_stopped" if index < 8 else "settled",
                agentTerminalHandle=f"term_shared{index // 2}", worktreeId=f"wt_shared{index // 2}",
            )
        if verify:
            _stopped(orca)
            self._assert_released(self._release(orca))
        else:
            self._assert_released(self._stop(orca))
        self.assertEqual(orca.read_index, 2)
        self.assertEqual(sum(successor._verb(argv) == "worker-list" for argv in orca.calls), 22)
        self.assertEqual([argv[3:] for argv in _lookups(orca)], [
            ["--environment", env, "--dispatch", did, "--json", "--full"]
            for did in sparse_ids
            for env in ([self.ENV, DESTINATION] if did in orca.destinations else [self.ENV])
        ])

    def test_origin_t1_stop_releases_local_seat_across_mixed_pages(self) -> None:
        self._assert_mixed_origin_release(verify=False)

    def test_origin_t1_verify_releases_local_seat_across_mixed_pages(self) -> None:
        self._assert_mixed_origin_release(verify=True)

    def test_origin_t2_matching_identity_blocks_even_with_destination_released(self) -> None:
        for field in ("taskId", "agentTerminalHandle", "worktreeId"):
            with self.subTest(field=field):
                self.tearDown()
                self.setUp()
                orca = self._open_origin(local_rows=2, remote_rows=2)
                orca.page_size = 2
                did = orca.others[-1]["dispatchId"]
                if field == "taskId":
                    orca.others[-1].pop("taskId")
                    orca.origins[did]["dispatch"][field] = orca.task
                    orca.destinations[did]["dispatch"][field] = orca.task
                else:
                    value = orca.handle if field == "agentTerminalHandle" else orca.worktree
                    orca.destinations[did]["worker"][field] = value
                code, rows, _ = self._stop(orca)
                self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")
                self.assertEqual(_lookups(orca)[-1][4:7], [DESTINATION, "--dispatch", did])

    def test_origin_t3_destination_failure_retries_only_the_incomplete_identity(self) -> None:
        for failure in ("error", "timeout", "server_record"):
            with self.subTest(failure=failure):
                self.tearDown()
                self.setUp()
                orca = self._open_origin(local_rows=1, remote_rows=2)
                last = orca.others[-1]["dispatchId"]

                def fail_last(did, timeout):
                    if did != last or orca.calls[-1][4] != DESTINATION:
                        return orca.show_other(did, timeout)
                    if failure == "timeout":
                        raise subprocess.TimeoutExpired("worker-show", timeout)
                    if failure == "server_record":
                        result = _full_identity(did)
                        result["worker"]["stage"] = "server_record"
                        result["server"] = {"environmentId": "env_synth_next"}
                        return successor._ok(result)
                    return exec_local.CommandResult(1, "", "unavailable")

                orca.on_other_show = fail_last
                code, rows, _ = self._stop(orca)
                self._assert_unconfirmed(code, rows, "orca_worker_list_identity_missing")
                self.assertEqual(len(_lookups(orca)), 5)
                orca.on_other_show = orca.show_other
                self._assert_released(self._stop(orca))
                self.assertEqual([argv[4:7] for argv in _lookups(orca)[5:]], [[DESTINATION, "--dispatch", last]])

    def test_origin_t4_server_record_without_destination_blocks(self) -> None:
        orca = self._open_origin()
        orca.origins["ctx_sparse0"]["server"].pop("environmentId")
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_worker_list_identity_missing")
        self.assertEqual([argv[4] for argv in _lookups(orca)], [self.ENV])

    def test_origin_t5_legacy_and_other_environment_entries_are_misses(self) -> None:
        remote = self._open_sparse()
        did = remote.others[0]["dispatchId"]
        path = self.state_dir / "orca-stop-identities.json"
        path.write_text(json.dumps({did: [remote.task, remote.handle, remote.worktree]}), encoding="utf-8")
        self._assert_released(self._stop(remote))
        self.assertEqual([argv[4] for argv in _lookups(remote)], [self.ENV])
        remote_cache = path.read_bytes()

        self.tearDown()
        self.setUp()
        local = self._open_origin()
        (self.state_dir / path.name).write_bytes(remote_cache)
        local.destinations[did]["worker"]["agentTerminalHandle"] = local.handle
        code, rows, _ = self._stop(local)
        self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")
        self.assertEqual([argv[4] for argv in _lookups(local)], [self.ENV, DESTINATION])

    def test_origin_t6_shared_budget_resumes_between_origin_and_destination(self) -> None:
        orca = self._open_origin(local_rows=1, remote_rows=200)
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_worker_list_identity_lookup_budget_exceeded")
        self.assertEqual(len(_lookups(orca)), 400)
        self.assertEqual(_lookups(orca)[-1][4:7], [self.ENV, "--dispatch", "ctx_sparse200"])
        self._assert_released(self._stop(orca))
        self.assertEqual([argv[4:7] for argv in _lookups(orca)[400:]], [[DESTINATION, "--dispatch", "ctx_sparse200"]])

    def test_origin_t7_nested_and_concise_dispatch_fields_must_agree(self) -> None:
        orca = self._open_origin(remote_rows=3)
        _stopped(orca)
        did = "ctx_sparse0"
        invalid = [
            {"dispatchId": "ctx_other"}, {"taskId": "task_other"}, {"runId": "run_other"},
            {"dispatchId": None}, {"taskId": None}, {"cached": True}, {"partial": True},
            {"worker": {"stage": "server_record", "dispatchId": "ctx_other"}},
            {"worker": {"stage": "server_record", "taskId": "task_other"}},
            {"dispatch": {"id": "ctx_other"}}, {"dispatch": {"taskId": "task_other"}},
            {"dispatch": {"runId": "run_other"}}, {"server": {"environmentId": self.ENV}},
            {"server": {"environmentId": "--invalid"}},
        ]
        for index, fields in enumerate(invalid, 1):
            with self.subTest(fields=fields):
                record = _server_record(did)
                if "dispatch" in fields:
                    record["dispatch"].update(fields["dispatch"])
                else:
                    record.update(fields)
                orca.origins[did] = record
                code, rows, _ = self._release(orca)
                self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
                self.assertEqual([argv[4] for argv in _lookups(orca)], [self.ENV] * index)
                self.assertEqual(self._seats(), 1)

        orca.origins[did] = _server_record(did)
        for records in (orca.origins, orca.destinations):
            for other in ("ctx_sparse1", "ctx_sparse2"):
                record = records[other]
                record.update(dispatchId=other, taskId=successor.synth_task(other), runId=record["dispatch"]["runId"])
                if other == "ctx_sparse1":
                    record.pop("dispatch")
        self._assert_released(self._stop(orca))
        self.assertEqual([argv[4] for argv in _lookups(orca)[len(invalid):]], [self.ENV, DESTINATION] * 3)

    def test_origin_t8_binding_only_resumes_at_destination(self) -> None:
        orca = self._open_origin()
        did = "ctx_sparse0"
        orca.destinations[did]["worker"].pop("worktreeId")
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_worker_list_identity_missing")
        orca.destinations[did] = _full_identity(did)
        self._assert_released(self._stop(orca))
        self.assertEqual([argv[4] for argv in _lookups(orca)], [self.ENV, DESTINATION, DESTINATION])

    def test_origin_t9_unwritable_cache_still_serves_later_snapshots(self) -> None:
        orca = self._open_origin(local_rows=1)
        (self.state_dir / "orca-stop-identities.json").mkdir()
        self._assert_released(self._stop(orca))
        self.assertEqual(orca.read_index, 2)
        self.assertEqual([argv[4] for argv in _lookups(orca)], [self.ENV, self.ENV, DESTINATION])

    def test_destination_must_be_distinct_from_resolved_list_environment(self) -> None:
        orca = self._open_sparse(2)
        _stopped(orca)
        resolutions = []

        def show(did, timeout):
            if orca.calls[-1][4] == self.ENV:
                return successor._ok(_server_record(did, orca.dest_run))
            return successor._ok(_full_identity(did))

        def runner(argv, **kwargs):
            if argv[1:3] == ["environment", "show"]:
                resolutions.append(argv[3:])
                return successor._ok({"environment": {"id": resolved_id}})
            return orca(argv, **kwargs)

        orca.on_other_show = show
        for resolved_id in (None, DESTINATION):
            with self.subTest(resolved_id=resolved_id):
                code, rows, _ = self._release(runner)
                self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
                self.assertEqual([argv[4] for argv in _lookups(orca)], [self.ENV])
                self.assertEqual(self._seats(), 1)
        resolved_id = "env_synth_origin"
        self._assert_released(self._stop(runner))
        self.assertEqual(resolutions, [["--environment", self.ENV, "--json"]] * 3)
        self.assertEqual([argv[4] for argv in _lookups(orca)], [self.ENV, DESTINATION] * 2)

    def test_destination_rejects_unverified_mismatched_and_ambiguous_answers(self) -> None:
        orca = self._open_origin()
        _stopped(orca)
        did = "ctx_sparse0"
        invalid = [
            {"dispatchId": "ctx_other"}, {"taskId": "task_other"}, {"dispatchId": None}, {"taskId": None},
            {"dispatch": {"id": "ctx_other", "taskId": successor.synth_task(did)}},
            {"dispatch": {"id": did, "taskId": "task_other"}}, {"dispatch": {}},
            {"partial": True}, {"observation": {"status": "partial"}}, {"source": "cache"},
            {"stage": "cached"}, {"stage": "server_record"},
            {"worker": {**_full_identity(did)["worker"], "cached": True}},
            {"projection": {"resource": {"source": "cache", "worktreeId": f"wt_synth_{did}"}}},
            {"terminal": {"partial": True, "handle": successor.synth_handle(did)}},
            {"terminal": {"handle": "term_other"}}, {"resource": {"worktreeId": "wt_other"}},
        ]
        for index, fields in enumerate(invalid, 1):
            with self.subTest(fields=fields):
                orca.destinations[did] = {**_full_identity(did), **fields}
                code, rows, _ = self._release(orca)
                self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
                self.assertEqual([argv[4] for argv in _lookups(orca)], [self.ENV] + [DESTINATION] * index)
                self.assertEqual(self._seats(), 1)
        orca.destinations[did] = _full_identity(did)
        self._assert_released(self._release(orca))

    def test_destination_shares_origin_deadline_and_resumes_after_timeout(self) -> None:
        orca = self._open_origin(remote_rows=4)
        timeouts = []
        with patch.object(exec_local_support, "time", wraps=time) as clock:
            clock.monotonic.return_value = 100.0

            def slow_show(did, timeout):
                timeouts.append(timeout)
                clock.monotonic.return_value += min(12, timeout)
                if timeout < 12:
                    raise subprocess.TimeoutExpired("worker-show", timeout)
                return orca.show_other(did, timeout)

            orca.on_other_show = slow_show
            code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_worker_list_identity_lookup_budget_exceeded")
        self.assertEqual(timeouts, [15] * 7 + [6])
        orca.on_other_show = orca.show_other
        self._assert_released(self._stop(orca))
        self.assertEqual([argv[4:7] for argv in _lookups(orca)[8:]], [[DESTINATION, "--dispatch", "ctx_sparse3"]])

    def test_completed_identity_survives_deadline_and_must_match_the_next_row(self) -> None:
        orca = self._open_origin()
        with patch.object(exec_local_support, "time", wraps=time) as clock:
            clock.monotonic.return_value = 100.0

            def advance_on_reread(o, read, offset):
                if read == 2:
                    clock.monotonic.return_value = 190.0

            orca.on_list_page = advance_on_reread
            code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_worker_list_identity_lookup_budget_exceeded")
        orca.on_list_page = None
        with patch.dict(orca.others[0], taskId="task_other"):
            code, rows, _ = self._release(orca)
            self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
            self.assertEqual(self._seats(), 1)
        self._assert_released(self._stop(orca))
        self.assertEqual([argv[4] for argv in _lookups(orca)], [self.ENV, DESTINATION])

    def test_t7_live_worktree_match_blocks_stop_and_verify(self) -> None:
        orca = self._open_sparse()

        def show(did, timeout):
            result = _identity(did)
            result.update(liveness="live", stage="running")
            result["projection"]["resource"]["worktreeId"] = orca.worktree
            return successor._ok(result)

        orca.on_other_show = show
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")
        before = self._ledger_bytes()
        code, rows, _ = self._release(orca)
        self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
        self.assertEqual(self._ledger_bytes(), before)
        self.assertEqual(self._seats(), 1)
        self.assertEqual(len(_lookups(orca)), 1)

    def test_t8_failed_lookup_retried_on_next_stop(self) -> None:
        orca = self._open_sparse(2)

        def show(did, timeout):
            if len(_lookups(orca)) == 2:
                return exec_local.CommandResult(1, "", "unavailable")
            return successor._ok(_identity(did))

        orca.on_other_show = show
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_worker_list_identity_missing")
        cached = json.loads((self.state_dir / "orca-stop-identities.json").read_text(encoding="utf-8"))[self.ENV]
        self.assertEqual(cached, {"ctx_sparse0": [successor.synth_task("ctx_sparse0"),
                                                  successor.synth_handle("ctx_sparse0"), "wt_synth_ctx_sparse0"]})
        self._assert_released(self._stop(orca))
        self.assertEqual([argv[6] for argv in _lookups(orca)], ["ctx_sparse0", "ctx_sparse1", "ctx_sparse1"])

    @patch.object(exec_local_support, "_IDENTITY_LOOKUP_LIMIT", 60)
    def test_t9_lookup_budget_resumes_from_cache(self) -> None:
        orca = self._open_sparse(61)
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_worker_list_identity_lookup_budget_exceeded")
        self.assertEqual(len(_lookups(orca)), 60)
        self._assert_released(self._stop(orca))
        self.assertEqual([argv[6] for argv in _lookups(orca)], [f"ctx_sparse{i}" for i in range(61)])

    @patch.object(exec_local_support, "_IDENTITY_LOOKUP_LIMIT", 60)
    def test_verify_budget_progress_is_available_to_stop(self) -> None:
        orca = self._open_sparse(61)
        _stopped(orca)
        before = self._ledger_bytes()
        code, rows, _ = self._release(orca)
        self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
        self.assertEqual(self._ledger_bytes(), before)
        self.assertEqual(self._seats(), 1)
        self.assertEqual(len(_lookups(orca)), 60)
        self._assert_released(self._stop(orca))
        self.assertEqual(len(_lookups(orca)), 61)

    def test_lookup_timeout_is_capped_by_remaining_budget(self) -> None:
        orca = self._open_sparse(7)
        timeouts = []
        with patch.object(exec_local_support, "time", wraps=time) as clock:
            clock.monotonic.return_value = 100.0

            def slow_show(did, timeout):
                timeouts.append(timeout)
                clock.monotonic.return_value += min(14, timeout)
                if timeout < 14:
                    raise subprocess.TimeoutExpired("worker-show", timeout)
                return successor._ok(_identity(did))

            orca.on_other_show = slow_show
            code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_worker_list_identity_lookup_budget_exceeded")
        self.assertEqual(timeouts, [15] * 6 + [6])
        orca.on_other_show = lambda did, timeout: successor._ok(_identity(did))
        self._assert_released(self._release(orca))
        self.assertEqual([argv[6] for argv in _lookups(orca)[7:]], ["ctx_sparse6"])

    def test_unverified_or_incomplete_shows_are_never_cached(self) -> None:
        orca = self._open_sparse()
        _stopped(orca)
        before = self._ledger_bytes()
        invalid = [
            {"stage": "server_record"}, {"worker": {"stage": "server_record"}}, {"stage": "cached"},
            {"cached": True}, {"source": "cache"}, {"dispatchId": None}, {"dispatchId": "ctx_unrelated"},
            {"taskId": None}, {"terminal": None}, {"projection": {}},
        ]
        for index, fields in enumerate(invalid, 1):
            with self.subTest(fields=fields):
                orca.on_other_show = lambda did, timeout: successor._ok({**_identity(did), **fields})
                code, rows, _ = self._release(orca)
                self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
                self.assertEqual(len(_lookups(orca)), index)
                self.assertEqual(self._ledger_bytes(), before)
                self.assertEqual(self._seats(), 1)
        orca.on_other_show = lambda did, timeout: successor._ok({
            "dispatch": {"id": did, "taskId": successor.synth_task(did)},
            "worker": {"agentTerminalHandle": successor.synth_handle(did), "liveness": "live"},
            "terminalResource": {"worktreeId": "wt_other"},
        })
        self._assert_released(self._release(orca))
        self.assertEqual(len(_lookups(orca)), len(invalid) + 1)

    def test_new_sparse_row_on_second_read_requires_complete_third_read(self) -> None:
        orca = self._open_sparse()
        orca.page_size = 2
        orca.full_pages = True

        def add_row(o, read, offset):
            if read == 1:
                o.others.append(_sparse_row(1))

        orca.on_list_page = add_row
        self._assert_released(self._stop(orca))
        self.assertEqual([successor._verb(argv) for argv in orca.calls[-7:]], [
            "worker-list", "worker-show", "worker-list", "worker-list", "worker-show", "worker-list", "worker-list",
        ])
        self.assertEqual(orca.calls[-1][-2:], ["--cursor", "cur_3_2"])

    def test_new_sparse_row_on_third_read_holds_seat_until_retry(self) -> None:
        orca = self._open_sparse()

        def add_row(o, read, offset):
            if read <= 2:
                o.others.append(_sparse_row(read))

        orca.on_list_page = add_row
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_worker_list_identity_lookup_budget_exceeded")
        self.assertEqual(orca.read_index, 3)
        self.assertEqual([argv[6] for argv in _lookups(orca)], ["ctx_sparse0", "ctx_sparse1"])
        self._assert_released(self._release(orca))
        self.assertEqual([argv[6] for argv in _lookups(orca)], ["ctx_sparse0", "ctx_sparse1", "ctx_sparse2"])

    def test_earlier_identity_matches_handle_revealed_in_later_snapshot(self) -> None:
        orca = self._open_sparse()

        def change_snapshot(o, read, offset):
            if read == 1:
                o.handle = successor.synth_handle(o.others[0]["dispatchId"])
                o.others.clear()

        orca.on_list_page = change_snapshot
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")
        self.assertEqual(orca.read_index, 2)
        self.assertEqual(len(_lookups(orca)), 1)

    def test_show_recovers_matching_destination_task_even_with_released_show_state(self) -> None:
        orca = self._open_sparse()
        orca.others[0].pop("taskId")
        destination_task = "task_synth_destination"
        orca.on_other_show = lambda did, timeout: successor._ok({
            **_identity(did), "taskId": destination_task, "terminalState": "released",
        })

        def different_destination_task(argv, **kwargs):
            reply = orca(argv, **kwargs)
            if successor._verb(argv) == "worker-show" and "--full" in argv and orca.did in argv:
                return successor._ok({**json.loads(reply.stdout)["result"], "taskId": destination_task})
            return reply

        code, rows, _ = self._stop(different_destination_task)
        self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")
        self.assertEqual(len(_lookups(orca)), 1)

    def test_live_same_task_successor_blocks(self) -> None:
        orca = self._open_remote()
        orca.add_successor(task_id=orca.task, handle="term_other", worktree="wt_other")
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")
        self.assertEqual(_lookups(orca), [])

    def test_same_task_without_released_terminal_blocks_even_when_ended(self) -> None:
        orca = self._open_sparse()
        orca.others[0]["taskId"] = orca.task
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_successor_dispatch_live")
        self.assertEqual(_lookups(orca), [])


if __name__ == "__main__":
    unittest.main()
