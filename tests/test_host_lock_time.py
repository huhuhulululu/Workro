"""The host lock is free while Orca is asked, and an old answer never frees or closes a changed entry.

The second request runs inside the fake Orca's answer to the first one, so it always meets the first
request in the middle of its questions. No thread, process or real wait is needed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import patch

from tests import config_test_dir
from workro import host_reservations
from workro.host_reservations import (
    HostReservationError, counts, heartbeat, reap_expired_reservations, registry_path, release, reserve,
)

NOW = 1_800_000_000.0
PAST_DEADLINE = "2027-01-01T00:00:00Z"
ANSWER_S = 0.8


class HostLockTimeTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = config_test_dir()
        self.addCleanup(tmp.cleanup)
        self.cfg, self.state = Path(tmp.name) / "cfg", Path(tmp.name) / "state"
        self.cfg.mkdir()
        self.state.mkdir()
        self.clock = 0.0
        fake_time = SimpleNamespace(monotonic=lambda: self.clock, sleep=self._advance,
                                    time=lambda: NOW + self.clock, time_ns=lambda: int(self.clock * 1e9))
        patcher = patch.object(host_reservations, "time", fake_time)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.exited: set = set()
        self.asked: List[str] = []
        self.closed: List[str] = []
        self.while_asked: Optional[Callable[[], Any]] = None  # runs once, during the next answer
        self.show_failure: Optional[Callable[[], Any]] = None

    def _advance(self, seconds: float) -> None:
        self.clock += seconds

    def _entry(self, n: int, **fields: Any) -> Dict[str, Any]:
        return {
            "host": "local", "pool": "local", "attempt_token": f"tok-{n}", "fence": 1, "state_dir": str(self.state),
            "state": "live", "reserved_at": NOW, "heartbeat_at": NOW, "dispatch_id": f"ctx_synth{n}",
            "launch_id": f"{n:032x}", "terminal_handle": f"term_synth{n}", "ledger_start": 0, **fields,
        }

    def _write(self, *entries: Dict[str, Any]) -> None:
        registry_path(self.cfg).write_text(json.dumps({
            "version": 1, "entries": {e["attempt_token"]: e for e in entries}, "state_dirs": [str(self.state)],
        }), encoding="utf-8")

    def _entries(self) -> Dict[str, Any]:
        return json.loads(registry_path(self.cfg).read_text(encoding="utf-8"))["entries"]

    def _append_event(self, kind: str, **fields: Any) -> None:
        event = {"type": kind, "node": "n-one", "attempt": 1, "fence": 1, "sample_ref": "ctx_synth1", **fields}
        with (self.state / "ledger.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event) + "\n")

    def _orca(self, argv, **_kwargs):
        if argv[1:3] == ["terminal", "close"]:
            handle = argv[argv.index("--terminal") + 1]
            self.closed.append(handle)
            return 0, json.dumps({"ok": True, "result": {"close": {"handle": handle, "ptyKilled": True}}})
        self.assertEqual(argv[1:3], ["orchestration", "worker-show"])
        dispatch_id = argv[argv.index("--dispatch") + 1]
        self.asked.append(dispatch_id)
        self._advance(ANSWER_S)
        if dispatch_id.replace("ctx_", "term_") in self.closed:
            return 1, ""
        action, self.while_asked = self.while_asked, None
        if action is not None:
            action()
        if self.show_failure is not None:
            return self.show_failure()
        return 0, json.dumps({"ok": True, "result": {
            "dispatchId": dispatch_id, "terminal": dispatch_id.replace("ctx_", "term_"),
            "liveness": "exited" if dispatch_id in self.exited else "alive",
        }})

    def _reserve(self, token: str, cap: int):
        # A zero timeout refuses at once when the other request still holds the lock.
        return reserve("local", "local", token, 1, self.state, cap=cap, config_dir=self.cfg, now=NOW,
                       lock_timeout_s=0.0, runner=self._orca)

    def _counts(self):
        return counts(config_dir=self.cfg, now=NOW, lock_timeout_s=0.0, runner=self._orca)

    def _reap(self):
        return reap_expired_reservations(config_dir=self.cfg, now=NOW, lock_timeout_s=0.0, runner=self._orca)

    def _release(self, **kwargs):
        return release("tok-1", 1, config_dir=self.cfg, now=NOW, lock_timeout_s=0.0, runner=self._orca, **kwargs)

    # A
    def test_second_request_gets_the_lock_while_eight_workers_are_asked(self) -> None:
        self._write(*(self._entry(n) for n in range(1, 9)))
        second = []
        real_answer = self._orca

        def runner(argv, **kwargs):
            # Every single question leaves the lock free, not only the first.
            with host_reservations._host_lock(self.cfg, 0.0):
                pass
            return real_answer(argv, **kwargs)

        self.while_asked = lambda: second.append(self._reserve("tok-second", 10))
        first = reserve("local", "local", "tok-first", 1, self.state, cap=10, config_dir=self.cfg, now=NOW,
                        lock_timeout_s=0.0, runner=runner)
        self.assertEqual((first, second), ((True, None), [(True, None)]))
        self.assertEqual(len(self._entries()), 10)
        self.assertEqual(len(self.asked), 16)
        self.assertAlmostEqual(self.clock, 16 * ANSWER_S)

    def test_every_public_request_asks_without_the_lock(self) -> None:
        for name, request in (("counts", self._counts), ("reap", self._reap), ("release", self._release)):
            with self.subTest(request=name):
                self._write(self._entry(1))
                self.asked.clear()
                self.while_asked = lambda: self.assertEqual(
                    heartbeat("tok-other", 1, config_dir=self.cfg, lock_timeout_s=0.0), (False, "not_found"))
                request()
                self.assertEqual(self.asked, ["ctx_synth1"])
                self.assertIsNone(self.while_asked)

    # B
    def test_last_seat_goes_to_exactly_one_of_two_requests(self) -> None:
        self._write(self._entry(1))
        second = []
        self.while_asked = lambda: second.append(self._reserve("tok-second", 2))
        self.assertEqual(self._reserve("tok-first", 2), (False, "pool_cap_reached"))
        self.assertEqual(second, [(True, None)])
        self.assertEqual(set(self._entries()), {"tok-1", "tok-second"})

    # C
    def test_old_answer_changes_nothing_for_a_released_entry(self) -> None:
        self._write(self._entry(1), self._entry(2))
        self.exited = {"ctx_synth1"}
        self.while_asked = lambda: self._write(self._entry(2))
        self.assertEqual(self._counts(), {"local": {"local": 1}})
        self.assertEqual((set(self._entries()), self.closed), ({"tok-2"}, []))

    def test_old_answer_changes_nothing_for_a_changed_entry(self) -> None:
        requests = (("reserve", lambda: self._reserve("tok-new", 1), (False, "pool_cap_reached")),
                    ("counts", self._counts, {"local": {"local": 1}}),
                    ("reap", self._reap, {"closed": [], "close_failed": []}),
                    ("release", self._release, (False, "reservation_live")),
                    ("release_close", lambda: self._release(close_terminal=True), (False, "reservation_live")))
        changes = (("launch", {"launch_id": "f" * 32}), ("heartbeat", {"heartbeat_at": NOW + 1}),
                   ("past_deadline", {"deadline_utc": PAST_DEADLINE}), ("generation", {"fence": 2}))
        self.exited = {"ctx_synth1"}
        for change, fields in changes:
            for name, request, expected in requests:
                if change == "generation" and name.startswith("release"):
                    expected = (False, "stale_fence")
                with self.subTest(change=change, request=name):
                    changed = self._entry(1, **fields)
                    self._write(self._entry(1))
                    self.while_asked = lambda: self._write(changed)
                    self.assertEqual(request(), expected)
                    self.assertEqual((self._entries(), self.closed), ({"tok-1": changed}, []))

    def test_entry_that_appears_while_orca_is_asked_is_held(self) -> None:
        self._write(self._entry(1))
        self.exited = {"ctx_synth1", "ctx_synth2"}
        self.while_asked = lambda: self._write(self._entry(1), self._entry(2, deadline_utc=PAST_DEADLINE))
        self.assertEqual(self._counts(), {"local": {"local": 1}})
        self.assertEqual((set(self._entries()), self.asked, self.closed), ({"tok-2"}, ["ctx_synth1"], ["term_synth1"]))
        # The next request asks about it and frees it.
        self.assertEqual(self._counts(), {})
        self.assertEqual(self.closed, ["term_synth1", "term_synth2"])

    def test_dispatcher_reservation_created_during_query_keeps_its_terminal(self) -> None:
        self._write(self._entry(1))
        nested = []
        self.while_asked = lambda: nested.append(reserve(
            "local", "local", "tok-second", 1, self.state, cap=2, config_dir=self.cfg, now=NOW,
            lock_timeout_s=0.0, deadline_utc=PAST_DEADLINE, terminal_handle="term-second", runner=self._orca,
        ))
        first = self._reserve("tok-first", 2)
        self.assertEqual(nested, [(True, None)])
        self.assertEqual(first, (False, "pool_cap_reached"))
        self.assertEqual(set(self._entries()), {"tok-1", "tok-second"})
        self.assertEqual(self._entries()["tok-second"]["owner_pid"], os.getpid())
        self.assertEqual(self.closed, [])

    def test_heartbeat_during_query_defers_ledger_settlement(self) -> None:
        self._write(self._entry(1))
        self._append_event("submit")
        updates = []

        def settle():
            updates.append(heartbeat("tok-1", 1, config_dir=self.cfg, now=NOW + 1, lock_timeout_s=0.0))
            self._append_event("receipt", status="completed", exit_code=0)

        self.while_asked = settle
        first = self._reserve("tok-new", 1)
        self.assertEqual(updates, [(True, None)])
        self.assertEqual(first, (False, "pool_cap_reached"))
        self.assertEqual(self._entries(), {"tok-1": self._entry(1, heartbeat_at=NOW + 1)})
        self.assertEqual(self._counts(), {})
        self.assertEqual((self.asked, self.closed), (["ctx_synth1"], []))

    def test_conflicting_reserve_persists_terminal_close(self) -> None:
        for conflict in ("existing_launch", "unreserved_submit"):
            with self.subTest(conflict=conflict), host_reservations.launch_guard(self.cfg) as (launch_id, _fd):
                self._write(self._entry(1), self._entry(2))
                self.exited = {"ctx_synth1"}
                self.closed.clear()
                token, options, expected_count = "tok-2", {}, 1
                if conflict == "unreserved_submit":
                    self._append_event("submit", node="n-other", sample_ref="ctx_other")
                    token, options, expected_count = "tok-other", {"launch_id": launch_id, "dispatch_id": "ctx_other"}, 2
                nested = []
                self.while_asked = lambda: nested.append(reserve(
                    "local", "local", token, 1, self.state, cap=3, config_dir=self.cfg, now=NOW,
                    lock_timeout_s=0.0, runner=self._orca, **options,
                ))
                self.assertEqual(self._counts(), {"local": {"local": expected_count}})
                self.assertEqual(nested, [(False, "attempt_token_conflict")])
                self.assertEqual(self.closed, ["term_synth1"])
                self.assertEqual(set(self._entries()), {"tok-2"})

    def test_malformed_ledger_stops_before_any_worker_query(self) -> None:
        other_state = self.state.parent / "other-state"
        other_state.mkdir()
        self._write(self._entry(1), self._entry(2, state_dir=str(other_state)))
        ledger = self.state / "ledger.jsonl"
        ledger.write_text("{broken}\n", encoding="utf-8")
        self.while_asked = lambda: ledger.write_text("", encoding="utf-8")
        self.assertEqual(self._reserve("tok-new", 3), (False, "ledger_unreadable"))
        self.assertEqual(self.asked, [])
        self.assertEqual(set(self._entries()), {"tok-1", "tok-2"})

    def test_reaper_probes_worker_after_state_directory_is_replaced(self) -> None:
        self._write(self._entry(1))
        self.state.rename(self.state.with_name("moved-state"))
        self.state.touch()
        self.exited = {"ctx_synth1"}
        closed = {"attempt_token": "tok-1", "fence": 1, "host": "local", "terminal_handle": "term_synth1"}
        self.assertEqual(self._reap(), {"closed": [closed], "close_failed": []})
        self.assertEqual((self.asked, self.closed), (["ctx_synth1"], ["term_synth1"]))
        self.assertEqual(self._entries(), {})

    def test_explicit_release_survives_concurrent_counts_or_heartbeat(self) -> None:
        self._append_event("submit")
        for operation in ("counts", "heartbeat"):
            with self.subTest(operation=operation):
                self._write(self._entry(1, state="reserved"))
                observed = []

                def update():
                    if operation == "counts":
                        self._counts()
                    else:
                        heartbeat("tok-1", 1, config_dir=self.cfg, now=NOW + 1, lock_timeout_s=0.0)
                    observed.append(self._entries()["tok-1"])

                self.while_asked = update
                result = self._release()
                expected = self._entry(1)
                if operation == "heartbeat":
                    expected.update(state="reserved", heartbeat_at=NOW + 1)
                self.assertEqual(observed, [expected])
                self.assertEqual(result, (True, None))
                self.assertEqual((self._entries(), self._counts(), self.closed), ({}, {}, []))

    # D
    def test_exited_worker_is_freed_and_closed_once_by_two_requests(self) -> None:
        second = []
        self.exited = {"ctx_synth1"}
        for name, request, expected in (("reserve", lambda: self._reserve("tok-first", 2), (True, None)),
                                        ("counts", self._counts, {"local": {"local": 1}}),
                                        ("reap", self._reap, {"closed": [], "close_failed": []}),
                                        ("release", self._release, (False, "not_found"))):
            with self.subTest(first=name):
                self._write(self._entry(1))
                self.asked.clear()
                self.closed.clear()
                second.clear()
                self.while_asked = lambda: second.append(self._reserve("tok-second", 1))
                self.assertEqual((request(), second), (expected, [(True, None)]))
                self.assertNotIn("tok-1", self._entries())
                self.assertEqual((self.asked, self.closed), (["ctx_synth1"] * 2, ["term_synth1"]))

    # E
    def test_failed_or_late_question_keeps_the_seat(self) -> None:
        def late():
            raise subprocess.TimeoutExpired(cmd=["orca"], timeout=5.0)

        for name, failure in (("late", late), ("error", lambda: (1, "")), ("not_json", lambda: (0, "?"))):
            with self.subTest(failure=name):
                self._write(self._entry(1, deadline_utc=PAST_DEADLINE))
                self.exited, self.show_failure = {"ctx_synth1"}, failure
                self.assertEqual(self._reserve("tok-new", 1), (False, "pool_cap_reached"))
                self.assertEqual(self._counts(), {"local": {"local": 1}})
                self.assertEqual((set(self._entries()), self.closed), ({"tok-1"}, []))

    def test_unreadable_ledger_is_still_reported(self) -> None:
        self._write(self._entry(1))
        (self.state / "ledger.jsonl").write_text("{broken}\n", encoding="utf-8")
        self.assertEqual(self._reserve("tok-new", 2), (False, "ledger_unreadable"))
        with self.assertRaises(HostReservationError):
            self._counts()
        self.assertEqual((set(self._entries()), self.asked), ({"tok-1"}, []))

    def test_launcher_that_is_gone_after_the_questions_gets_no_seat(self) -> None:
        self._write(self._entry(1))
        with host_reservations.launch_guard(self.cfg) as (launch_id, _fd):
            self.while_asked = lambda: os.unlink(host_reservations._launch_path(self.cfg, launch_id))
            self.assertEqual(
                reserve("local", "local", "tok-new", 1, self.state, cap=2, config_dir=self.cfg, now=NOW,
                        lock_timeout_s=0.0, launch_id=launch_id, runner=self._orca),
                (False, "reservation_lock_invalid"))
        self.assertEqual(set(self._entries()), {"tok-1"})


if __name__ == "__main__":
    unittest.main()
