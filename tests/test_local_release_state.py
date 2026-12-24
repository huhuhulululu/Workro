"""Tests for local worker-release --json state confirmation (order s2release)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests._helpers_accept_exec import _FakeEnv, _make_fake_runner, run_exec
from workro import host_reservations
from workro.exec_local import CommandResult, record_worker_report


def _release_json(state=None, *, ok=True, dispatch_id="ctx_worker_0001", include_ok=True, include_result=True):
    doc = {}
    if include_ok:
        doc["ok"] = ok
    if include_result:
        res = {"processAction": "none", "archive": "synth-archive"}
        if dispatch_id is not None:
            res["dispatchId"] = dispatch_id
        if state is not None:
            res["state"] = state
        doc["result"] = res
    return json.dumps(doc)


def _cleanup_calls(runner):
    return [
        c["argv"] for c in runner.calls
        if len(c["argv"]) >= 3 and c["argv"][1] == "orchestration" and c["argv"][2] in ("worker-release", "worker-stop")
    ]


class LocalReleaseStateTests(unittest.TestCase):
    """Acceptance A-E for interpreting `orca orchestration worker-release --json`."""

    def _run_report(self, *, release_result=None, release_exc=None, stop_result=None, stop_exc=None, exit_code=0, task_id="task-rel-state", captured_errors=None):
        with tempfile.TemporaryDirectory() as raw_td:
            root = Path(os.path.realpath(raw_td))
            home = root / "home"
            tmp = root / "tmp"
            home.mkdir()
            tmp.mkdir()
            with patch.dict(os.environ, {"HOME": str(home), "TMPDIR": str(tmp)}):
                h = _FakeEnv(root / "env")
                runner = _make_fake_runner(
                    h,
                    release_result=release_result,
                    release_exc=release_exc,
                    stop_result=stop_result,
                    stop_exc=stop_exc,
                )
                sub = run_exec(h, runner, now=1700000000.0, task_id=task_id, fence=1)
                self.assertEqual(sub.status, "submitted")
                assert sub.dispatch_id is not None
                try:
                    rep = record_worker_report(
                        sub,
                        {"dispatch_id": sub.dispatch_id, "exit_code": exit_code},
                        ledger=h.ledger,
                        runner=runner,
                        config_dir=h.config_dir,
                        now=1700000010.0,
                    )
                except BaseException as exc:
                    if captured_errors is None:
                        raise
                    captured_errors.append(exc)
                    rep = None
                events = h.ledger.read_events()
                held = host_reservations.count_local_attempts(events)
                retry_runner = _make_fake_runner(h)
                next_attempt = run_exec(h, retry_runner, now=1700000020.0, task_id=task_id, attempt_id=2, fence=2)
                return sub, rep, events, held, _cleanup_calls(runner), next_attempt, retry_runner.calls

    def test_a_released_and_already_released_confirm_in_one_call_and_free_seat(self) -> None:
        for label, payload in (
            ("released", _release_json("released")),
            ("already_released", _release_json("already_released")),
            ("released_without_dispatch_id", _release_json("released", dispatch_id=None)),
        ):
            with self.subTest(case=label):
                sub, rep, events, held, calls, _, _ = self._run_report(
                    release_result=CommandResult(0, payload),
                    task_id=f"task-a-{label}",
                )
                self.assertEqual((rep.release_status, rep.slot_kept, held), ("released", False, 0))
                self.assertEqual(calls, [["orca", "orchestration", "worker-release", "--dispatch", sub.dispatch_id, "--json"]])
                self.assertEqual([e["type"] for e in events], ["claim", "submit", "receipt", "worker_release"])
                self.assertEqual(events[-1]["status"], "released")
                self.assertNotIn("reason", events[-1])

    def test_b_retained_then_stop_then_released_is_stopped_and_released(self) -> None:
        replies = iter([
            CommandResult(0, _release_json("retained")),
            CommandResult(0, _release_json("released")),
        ])
        sub, rep, events, held, calls, next_attempt, _ = self._run_report(
            release_result=lambda _cmd: next(replies),
            stop_result=CommandResult(0, "stopped\n"),
            exit_code=1,
            task_id="task-b-retained",
        )
        self.assertEqual((rep.release_status, rep.slot_kept, held), ("stopped_and_released", False, 0))
        self.assertEqual(
            calls,
            [
                ["orca", "orchestration", "worker-release", "--dispatch", sub.dispatch_id, "--json"],
                ["orca", "orchestration", "worker-stop", "--dispatch", sub.dispatch_id],
                ["orca", "orchestration", "worker-release", "--dispatch", sub.dispatch_id, "--json"],
            ],
        )
        self.assertNotIn("unknown_submitted", [e["type"] for e in events])
        self.assertEqual((events[-1]["type"], events[-1]["status"], events[-1]["reason"]), ("worker_release", "stopped_and_released", "worker_stopped_then_released"))
        self.assertEqual(next_attempt.status, "submitted")

    def test_c_release_pending_before_and_after_stop_holds_seat_and_names_state(self) -> None:
        sub, rep, events, held, calls, next_attempt, retry_calls = self._run_report(
            release_result=CommandResult(0, _release_json("release_pending")),
            stop_result=CommandResult(0, "stopped\n"),
            task_id="task-c-pending",
        )
        self.assertEqual((rep.release_status, rep.slot_kept, held), ("release_failed", True, 1))
        self.assertEqual(
            calls,
            [
                ["orca", "orchestration", "worker-release", "--dispatch", sub.dispatch_id, "--json"],
                ["orca", "orchestration", "worker-stop", "--dispatch", sub.dispatch_id],
                ["orca", "orchestration", "worker-release", "--dispatch", sub.dispatch_id, "--json"],
            ],
        )
        self.assertEqual([e["type"] for e in events[-2:]], ["worker_release", "unknown_submitted"])
        rel_ev, unk_ev = events[-2], events[-1]
        self.assertEqual(rel_ev["status"], "release_failed")
        self.assertEqual(unk_ev["status"], "unknown_submitted")
        self.assertIn("release_pending", rel_ev["reason"])
        self.assertEqual(unk_ev["reason"], rel_ev["reason"])
        self.assertEqual((next_attempt.status, next_attempt.reason, retry_calls), ("rejected", "prior_attempt_unknown_submitted", []))

    def test_stop_failure_other_state_and_not_ok_remain_unconfirmed(self) -> None:
        # Stop fails after retained -> no second release; reason names both stop failure and retained.
        sub, rep, events, held, calls, _, _ = self._run_report(
            release_result=CommandResult(0, _release_json("retained")),
            stop_result=CommandResult(2, "", "stop_failed"),
            exit_code=1,
            task_id="task-stop-fail-retained",
        )
        self.assertEqual((rep.release_status, rep.slot_kept, held), ("release_failed", True, 1))
        self.assertEqual(
            calls,
            [
                ["orca", "orchestration", "worker-release", "--dispatch", sub.dispatch_id, "--json"],
                ["orca", "orchestration", "worker-stop", "--dispatch", sub.dispatch_id],
            ],
        )
        self.assertFalse(any(e.get("status") == "ownership_released" for e in events))
        rel_ev, unk_ev = events[-2], events[-1]
        self.assertIn("worker_stop_nonzero", rel_ev["reason"])
        self.assertIn("retained", rel_ev["reason"])
        self.assertEqual((unk_ev["type"], unk_ev["reason"]), ("unknown_submitted", rel_ev["reason"]))

        # Second release exits nonzero after retained -> the reason still names the first state.
        replies = iter([CommandResult(0, _release_json("retained")), CommandResult(1, "", "err")])
        _, rep, events, held, calls, _, _ = self._run_report(
            release_result=lambda _cmd: next(replies),
            stop_result=CommandResult(0, "stopped\n"),
            task_id="task-retained-then-nonzero",
        )
        self.assertEqual((rep.release_status, rep.slot_kept, held, len(calls)), ("release_failed", True, 1, 3))
        self.assertEqual(events[-2]["reason"], "worker_release_nonzero_after_stop_first_state_retained")

        # Unknown state, empty state, ok!=true with a state, and another dispatch are not confirmed either.
        for label, payload, expected_token in (
            ("other_state", _release_json("still_active"), "still_active"),
            ("empty_state", _release_json(""), "invalid_state"),
            ("ok_false_with_released", _release_json("released", ok=False), "released"),
            ("missing_ok_with_released", _release_json("released", include_ok=False), "released"),
            ("other_dispatch_without_state", _release_json(state=None, dispatch_id="ctx_other_9999"), "dispatch_mismatch"),
        ):
            with self.subTest(case=label):
                _, rep2, events2, held2, calls2, _, _ = self._run_report(
                    release_result=CommandResult(0, payload),
                    stop_result=CommandResult(0, "stopped\n"),
                    task_id=f"task-unconf-{label}",
                )
                self.assertEqual((rep2.release_status, rep2.slot_kept, held2, len(calls2)), ("release_failed", True, 1, 3))
                self.assertEqual([e["type"] for e in events2[-2:]], ["worker_release", "unknown_submitted"])
                self.assertIn(expected_token, events2[-2]["reason"])

    def test_d_legacy_exit_zero_and_nonzero_and_timeout_keep_existing_behaviour(self) -> None:
        for label, out in (
            ("empty", ""),
            ("text", "released\n"),
            ("empty_json", "{}"),
            ("json_no_state", _release_json(state=None)),
            ("ok_false_only", _release_json(ok=False, include_result=False)),
            ("ok_false_no_state", _release_json(state=None, ok=False)),
            ("ok_null_empty_result", '{"ok":null,"result":{}}'),
        ):
            with self.subTest(legacy=label):
                sub, rep, events, held, calls, _, _ = self._run_report(
                    release_result=CommandResult(0, out),
                    task_id=f"task-d-{label}",
                )
                self.assertEqual((rep.release_status, rep.slot_kept, held), ("released", False, 0))
                self.assertEqual(calls, [["orca", "orchestration", "worker-release", "--dispatch", sub.dispatch_id, "--json"]])
                self.assertNotIn("unknown_submitted", [e["type"] for e in events])

        # Nonzero exit code (even with released JSON) follows stop+retry as today.
        _, rep_nz, events_nz, held_nz, calls_nz, _, _ = self._run_report(
            release_result=CommandResult(1, _release_json("released"), "err"),
            stop_result=CommandResult(0, "stopped\n"),
            task_id="task-d-nonzero",
        )
        self.assertEqual((rep_nz.release_status, rep_nz.slot_kept, held_nz, len(calls_nz)), ("release_failed", True, 1, 3))
        self.assertEqual(events_nz[-2]["reason"], "worker_release_nonzero_after_stop")

        # Timeout follows stop+retry as today.
        attempts = [0]

        def timeout_once(_cmd):
            attempts[0] += 1
            if attempts[0] == 1:
                raise subprocess.TimeoutExpired(cmd="orca", timeout=15.0)
            return CommandResult(0, _release_json("released"))

        _, rep_to, events_to, held_to, calls_to, _, _ = self._run_report(
            release_result=timeout_once,
            stop_result=CommandResult(0, "stopped\n"),
            task_id="task-d-timeout",
        )
        self.assertEqual((rep_to.release_status, rep_to.slot_kept, held_to, len(calls_to)), ("stopped_and_released", False, 0, 3))
        self.assertNotIn("unknown_submitted", [e["type"] for e in events_to])

    def test_e_answer_for_another_dispatch_is_not_confirmed(self) -> None:
        sub, rep, events, held, calls, next_attempt, retry_calls = self._run_report(
            release_result=CommandResult(0, _release_json("released", dispatch_id="ctx_other_9999")),
            stop_result=CommandResult(0, "stopped\n"),
            task_id="task-e-other-dispatch",
        )
        self.assertEqual((rep.release_status, rep.slot_kept, held), ("release_failed", True, 1))
        self.assertEqual(
            calls,
            [
                ["orca", "orchestration", "worker-release", "--dispatch", sub.dispatch_id, "--json"],
                ["orca", "orchestration", "worker-stop", "--dispatch", sub.dispatch_id],
                ["orca", "orchestration", "worker-release", "--dispatch", sub.dispatch_id, "--json"],
            ],
        )
        self.assertEqual([e["type"] for e in events[-2:]], ["worker_release", "unknown_submitted"])
        self.assertIn("dispatch_mismatch", events[-2]["reason"])
        self.assertEqual((next_attempt.status, next_attempt.reason, retry_calls), ("rejected", "prior_attempt_unknown_submitted", []))

    def test_retry_dispatch_mismatch_keeps_first_observed_state_in_reason(self) -> None:
        replies = iter([
            CommandResult(0, _release_json("release_pending")),
            CommandResult(0, _release_json("released", dispatch_id="ctx_other_9999")),
        ])
        _, rep, events, held, calls, next_attempt, retry_calls = self._run_report(
            release_result=lambda _cmd: next(replies),
            stop_result=CommandResult(0, "stopped\n"),
            task_id="task-retry-dispatch-mismatch",
        )
        self.assertEqual((rep.release_status, rep.slot_kept, held, len(calls)), ("release_failed", True, 1, 3))
        self.assertIn("release_pending", events[-2]["reason"])
        self.assertIn("dispatch_mismatch", events[-2]["reason"])
        self.assertEqual((next_attempt.status, next_attempt.reason, retry_calls), ("rejected", "prior_attempt_unknown_submitted", []))

    def test_sensitive_shaped_state_is_recorded_without_ledger_failure(self) -> None:
        state = "-".join(("sk", "pending"))
        sub, rep, events, held, calls, next_attempt, retry_calls = self._run_report(
            release_result=CommandResult(0, _release_json(state)),
            stop_result=CommandResult(0, "stopped\n"),
            task_id="task-sensitive-shaped-state",
        )
        self.assertEqual((rep.release_status, rep.slot_kept, held, len(calls)), ("release_failed", True, 1, 3))
        self.assertIn("sk_pending", events[-2]["reason"])
        self.assertEqual([event["type"] for event in events[-2:]], ["worker_release", "unknown_submitted"])
        self.assertEqual((next_attempt.status, next_attempt.reason, retry_calls), ("rejected", "prior_attempt_unknown_submitted", []))

    def test_stop_interruption_persists_unknown_submission_before_propagating(self) -> None:
        captured_errors = []
        sub, rep, events, held, calls, next_attempt, retry_calls = self._run_report(
            release_result=CommandResult(0, _release_json("retained")),
            stop_exc=KeyboardInterrupt(),
            task_id="task-stop-interrupted",
            captured_errors=captured_errors,
        )
        self.assertIsNone(rep)
        self.assertEqual(len(captured_errors), 1)
        self.assertIsInstance(captured_errors[0], KeyboardInterrupt)
        self.assertEqual((held, len(calls)), (1, 2))
        self.assertEqual(
            calls,
            [
                ["orca", "orchestration", "worker-release", "--dispatch", sub.dispatch_id, "--json"],
                ["orca", "orchestration", "worker-stop", "--dispatch", sub.dispatch_id],
            ],
        )
        self.assertEqual([event["type"] for event in events[-2:]], ["worker_release", "unknown_submitted"])
        self.assertEqual(events[-2]["status"], "release_failed")
        self.assertIn("retained", events[-2]["reason"])
        self.assertEqual((next_attempt.status, next_attempt.reason, retry_calls), ("rejected", "prior_attempt_unknown_submitted", []))


if __name__ == "__main__":
    unittest.main()
