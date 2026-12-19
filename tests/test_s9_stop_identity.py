"""Confirm operator stops against paged, sparse Orca worker lists."""
from __future__ import annotations

import json
import subprocess
import time
import unittest
from unittest.mock import patch

from tests import test_s9_stop_successor as successor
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


class StopIdentityTests(successor._StopSuccessorCase):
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
        cached = json.loads((self.state_dir / "orca-stop-identities.json").read_text(encoding="utf-8"))
        self.assertEqual(cached, {"ctx_sparse0": [successor.synth_task("ctx_sparse0"),
                                                  successor.synth_handle("ctx_sparse0"), "wt_synth_ctx_sparse0"]})
        self._assert_released(self._stop(orca))
        self.assertEqual([argv[6] for argv in _lookups(orca)], ["ctx_sparse0", "ctx_sparse1", "ctx_sparse1"])

    def test_t9_lookup_budget_resumes_from_cache(self) -> None:
        orca = self._open_sparse(61)
        code, rows, _ = self._stop(orca)
        self._assert_unconfirmed(code, rows, "orca_worker_list_identity_lookup_budget_exceeded")
        self.assertEqual(len(_lookups(orca)), 60)
        self._assert_released(self._stop(orca))
        self.assertEqual([argv[6] for argv in _lookups(orca)], [f"ctx_sparse{i}" for i in range(61)])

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
