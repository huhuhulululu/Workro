"""Tests for local backpressure, seat lock waits, and retry pauses in bin/workro-run."""
from __future__ import annotations

from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import threading
import time as _real_time
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from tests.test_s9_pool_cap_wait import _pool_cap_backpressure_body
from tests.test_workro_run import REPO_KEY, _WorkroRunDriverBase
from workro import accept, accept_policy, cli, dispatch, exec_local, exec_local_support, host_reservations, ledger, slot_hold, slots

LOCAL_BACKPRESSURE_REASONS = (
    "external_procs_saturated",
    "active_workers_saturated",
    "local_saturated",
    "local_saturation_unknown",
    "reservation_lock_timeout",
)


class _VirtualClock:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        with self._lock:
            return self.now

    def sleep(self, dt: float) -> None:
        step = max(0.0, float(dt))
        with self._lock:
            self.now += step
            self.sleeps.append(round(step, 6))

    def __getattr__(self, name: str):
        return getattr(_real_time, name)


class LocalBackpressureDriverTests(_WorkroRunDriverBase, unittest.TestCase):
    def setUp(self) -> None:
        orig_sys_path = list(sys.path)
        self.addCleanup(lambda: sys.path.__setitem__(slice(None), orig_sys_path))
        super().setUp()
        self._driver_ns = runpy.run_path(str(self.driver))["main"].__globals__

    def _reset_run(self) -> None:
        self.workro_log.unlink(missing_ok=True)
        self.workro_state.with_suffix(".fail_count").unlink(missing_ok=True)

    def _run_driver_vc(
        self,
        extra_args: list[str],
        *,
        driver_refusal: dict | None = None,
    ) -> tuple[int, str, str, list[float]]:
        clock = _VirtualClock()
        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
        env["HOME"] = str(self.home_dir)
        env["TMPDIR"] = str(self.scratch_tmp)
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        argv = [
            "--task-file", str(self.task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "note.txt",
            "--verify", "python3 -I -B -c 'print(1)'",
            "--data-level", "normal",
            "--title", "feat: synthetic backpressure check",
            "--state-dir", str(self.state_dir),
            "--run-id", "t1",
            "--base-sha", self.base_sha,
            "--scope-check-off",
            "--poll-interval", "0.01",
            "--timeout", "60",
            *extra_args,
        ]
        orig_take = slot_hold._DriverSlots._take_for_dispatch
        out, err = io.StringIO(), io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, env, clear=True))
            stack.enter_context(patch.dict(self._driver_ns, {"time": clock}))
            stack.enter_context(patch.object(accept_policy.time, "sleep", lambda _dt: None))
            if driver_refusal:
                target, reason, max_fails, count = (
                    driver_refusal["node"], driver_refusal["reason"], driver_refusal.get("fail_times"), [0]
                )

                def _patched_take(this, node, attempt, lane, kind="heavy", placement="local"):
                    if node == target and (max_fails is None or count[0] < max_fails):
                        count[0] += 1
                        raise slots.SlotError(f"synthetic {reason}", code=reason)
                    return orig_take(this, node, attempt, lane, kind, placement)

                stack.enter_context(patch.object(slot_hold._DriverSlots, "_take_for_dispatch", _patched_take))
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(err))
            try:
                self._driver_ns["main"](argv)
                rc = 0
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
        return rc, out.getvalue(), err.getvalue(), clock.sleeps

    def _busy_pause(self, command: str, doc: dict) -> float:
        return self._driver_ns["host_busy_pause"](["workro", "--state-dir", "/tmp/s", command, "n1"], doc)

    def _submits(self, node_id: str) -> list[dict]:
        return [
            ev for ev in ledger.Ledger(str(self.state_dir)).read_events()
            if ev.get("type") == "submit" and ev.get("node") == node_id
        ]

    def test_a_five_reasons_three_times_wait_and_complete_with_one_submit(self) -> None:
        for idx, reason in enumerate(LOCAL_BACKPRESSURE_REASONS):
            with self.subTest(reason=reason):
                self._reset_run()
                run_id, writer = f"a{idx}", f"a{idx}-impl"
                self._write_stubs(
                    orca_overrides={"polls_until_done": 1},
                    workro_overrides={
                        "fail_at": {
                            "cmd": "dispatch", "node": writer, "rc": 1, "fail_times": 3,
                            "body": _pool_cap_backpressure_body(writer, reason=reason),
                        }
                    },
                )
                rc, _out, err, sleeps = self._run_driver_vc(["--run-id", run_id, "--risk", "small", "--timeout", "60"])
                self.assertEqual(rc, 0, err)
                self.assertEqual(sleeps, [10.0, 10.0, 10.0])
                calls = self._read_log(self.workro_log)
                self.assertEqual(len([c for c in calls if c[:2] == ["route", writer]]), 1, calls)
                self.assertEqual(len([c for c in calls if c[:2] == ["dispatch", writer]]), 4, calls)
                self.assertEqual(calls[-1][:2], ["open-pr", writer])
                self.assertEqual(len(self._submits(writer)), 1)

    def test_b_five_reasons_until_timeout_end_with_reason_and_ten_second_pauses(self) -> None:
        for idx, reason in enumerate(LOCAL_BACKPRESSURE_REASONS):
            with self.subTest(reason=reason):
                self._reset_run()
                run_id, writer = f"b{idx}", f"b{idx}-impl"
                self._write_stubs(
                    orca_overrides={"polls_until_done": 1},
                    workro_overrides={
                        "fail_at": {
                            "cmd": "dispatch", "node": writer, "rc": 1,
                            "body": _pool_cap_backpressure_body(writer, reason=reason),
                        }
                    },
                )
                rc, _out, err, sleeps = self._run_driver_vc(["--run-id", run_id, "--risk", "small", "--timeout", "25"])
                self.assertEqual(rc, 1, err)
                self.assertIn(reason, err)
                self.assertIn("Next command:", err)
                self.assertEqual(sleeps, [10.0, 10.0, 5.0])
                calls = self._read_log(self.workro_log)
                self.assertEqual(len([c for c in calls if c[:2] == ["route", writer]]), 1, calls)
                self.assertEqual(len([c for c in calls if c[:2] == ["dispatch", writer]]), 3, calls)
                self.assertFalse(any(c[0] in ("accept", "open-pr") for c in calls), calls)

    def test_c_disqualifying_answers_never_retry(self) -> None:
        variants = (
            ("submitted-true", lambda base: {**base, "submitted": True}),
            ("dispatch-id", lambda base: {**base, "dispatch_id": "ctx_1"}),
            ("reached-submit", lambda base: {**base, "receipt": {**base["receipt"], "reached_submit_point": True}}),
            ("receipt-submitted", lambda base: {**base, "receipt": {**base["receipt"], "submitted": True}}),
            ("no-receipt", lambda base: {k: v for k, v in base.items() if k != "receipt"}),
            ("null-receipt", lambda base: {**base, "receipt": None}),
        )
        for idx, (label, mutate) in enumerate(variants):
            reason = LOCAL_BACKPRESSURE_REASONS[idx % len(LOCAL_BACKPRESSURE_REASONS)]
            with self.subTest(end_to_end=label, reason=reason):
                self._reset_run()
                run_id, writer = f"c{idx}", f"c{idx}-impl"
                body = mutate(_pool_cap_backpressure_body(writer, reason=reason))
                self._write_stubs(
                    orca_overrides={"polls_until_done": 1},
                    workro_overrides={"fail_at": {"cmd": "dispatch", "node": writer, "rc": 1, "fail_times": 1, "body": body}},
                )
                rc, _out, err, sleeps = self._run_driver_vc(["--run-id", run_id, "--risk", "small", "--timeout", "60"])
                self.assertEqual(rc, 1, err)
                self.assertEqual(sleeps, [])
                calls = self._read_log(self.workro_log)
                self.assertEqual(len([c for c in calls if c[:2] == ["dispatch", writer]]), 1, calls)

        for reason in LOCAL_BACKPRESSURE_REASONS:
            base = _pool_cap_backpressure_body("n1", reason=reason)
            for label, mutate in variants:
                with self.subTest(matrix=reason, variant=label):
                    doc = mutate(base)
                    self.assertEqual(self._busy_pause("dispatch", doc), 0.0)
            with self.subTest(matrix=reason, variant="rc-zero"):
                tries = [0]
                def _rc0(_cmd, _env):
                    tries[0] += 1
                    return subprocess.CompletedProcess(["dispatch", "n1"], 0, json.dumps(base), "")
                out = self._driver_ns["run_json"](["dispatch", "n1"], {}, str(self.cfg_dir), "dispatch n1", ["status"], capacity_wait=60, invoke=_rc0)
                self.assertEqual((out["reason"], tries[0]), (reason, 1))
        for bad_refusal in (
            {"dispatched": False, "dispatch_outcome": "refused", "reason": "reservation_lock_timeout", "dispatch_id": "ctx_1"},
            {"dispatched": False, "dispatch_outcome": "refused", "reason": "reservation_lock_timeout", "submitted": True},
            {"dispatched": False, "dispatch_outcome": "refused", "reason": "seats_unreadable", "status": "unknown_submitted"},
            {"routed": False, "reason": "seats_unreadable"},
        ):
            self.assertEqual(self._busy_pause("dispatch", bad_refusal), 0.0)
        for bad_route in (
            {"routed": False, "reason": ["seats_unreadable"]},
            {"routed": False, "reason": {"code": "seats_unreadable"}},
            {"routed": False, "reason": "seats_unreadable", "status": "unknown_submitted"},
            {"routed": False, "reason": "seats_unreadable", "submitted": True},
        ):
            self.assertEqual(self._busy_pause("route", bad_route), 0.0)

    def test_d_ledger_unreadable_and_unknown_backpressure_never_retry(self) -> None:
        for idx, reason in enumerate(("ledger_unreadable", "invalid threshold in limits.json", "unknown_backpressure_reason")):
            with self.subTest(reason=reason):
                self._reset_run()
                run_id, writer = f"d{idx}", f"d{idx}-impl"
                self._write_stubs(
                    orca_overrides={"polls_until_done": 1},
                    workro_overrides={
                        "fail_at": {
                            "cmd": "dispatch", "node": writer, "rc": 1, "fail_times": 1,
                            "body": _pool_cap_backpressure_body(writer, reason=reason),
                        }
                    },
                )
                rc, _out, err, sleeps = self._run_driver_vc(["--run-id", run_id, "--risk", "small", "--timeout", "60"])
                self.assertEqual(rc, 1, err)
                self.assertIn(reason, err)
                self.assertEqual(sleeps, [])
                calls = self._read_log(self.workro_log)
                self.assertEqual(len([c for c in calls if c[:2] == ["dispatch", writer]]), 1, calls)

    def test_e_pool_cap_reached_reroutes_with_five_second_pause_and_predicate_unchanged(self) -> None:
        for reason in LOCAL_BACKPRESSURE_REASONS:
            self.assertFalse(accept.is_pool_cap_backpressure(_pool_cap_backpressure_body("n1", reason=reason)))
        self._reset_run()
        writer = "e1-impl"
        self._write_stubs(
            orca_overrides={"polls_until_done": 1},
            workro_overrides={
                "fail_at": {
                    "cmd": "dispatch", "node": writer, "rc": 1, "fail_times": 2,
                    "body": _pool_cap_backpressure_body(writer, reason="pool_cap_reached"),
                }
            },
        )
        rc, _out, err, sleeps = self._run_driver_vc(["--run-id", "e1", "--risk", "small", "--timeout", "60"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(sleeps, [5.0, 5.0])
        calls = self._read_log(self.workro_log)
        self.assertEqual(len([c for c in calls if c[:2] == ["route", writer]]), 3, calls)
        self.assertEqual(len([c for c in calls if c[:2] == ["dispatch", writer]]), 3, calls)
        self.assertEqual(calls[-1][:2], ["open-pr", writer])
        self.assertEqual(len(self._submits(writer)), 1)

    def test_g_route_seats_unreadable_and_driver_refusal_wait_and_bound(self) -> None:
        # 1. route seats_unreadable twice then routes -> succeeds with 1 submit.
        self._reset_run()
        writer = "g1-impl"
        self._write_stubs(
            orca_overrides={"polls_until_done": 1},
            workro_overrides={
                "fail_at": {
                    "cmd": "route", "node": writer, "rc": 1, "fail_times": 2,
                    "body": {"routed": False, "reason": "seats_unreadable", "excluded": []},
                }
            },
        )
        rc, _out, err, sleeps = self._run_driver_vc(["--run-id", "g1", "--risk", "small", "--timeout", "60"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(sleeps, [5.0, 5.0])
        calls = self._read_log(self.workro_log)
        self.assertEqual(len([c for c in calls if c[:2] == ["route", writer]]), 3, calls)
        self.assertEqual(len([c for c in calls if c[:2] == ["dispatch", writer]]), 1, calls)
        self.assertEqual(calls[-1][:2], ["open-pr", writer])
        self.assertEqual(len(self._submits(writer)), 1)

        # 2. driver itself refuses with reservation_lock_timeout twice -> succeeds with 1 submit.
        self._reset_run()
        writer = "g2-impl"
        self._write_stubs(orca_overrides={"polls_until_done": 1})
        rc, _out, err, sleeps = self._run_driver_vc(
            ["--run-id", "g2", "--risk", "small", "--timeout", "60"],
            driver_refusal={"node": writer, "reason": "reservation_lock_timeout", "fail_times": 2},
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(sleeps, [5.0, 5.0])
        calls = self._read_log(self.workro_log)
        self.assertEqual(len([c for c in calls if c[:2] == ["route", writer]]), 1, calls)
        self.assertEqual(len([c for c in calls if c[:2] == ["dispatch", writer]]), 1, calls)
        self.assertEqual(calls[-1][:2], ["open-pr", writer])
        self.assertEqual(len(self._submits(writer)), 1)

        # 3. route seats_unreadable up to timeout -> ends with seats_unreadable.
        self._reset_run()
        writer = "g3-impl"
        self._write_stubs(
            orca_overrides={"polls_until_done": 1},
            workro_overrides={
                "fail_at": {
                    "cmd": "route", "node": writer, "rc": 1,
                    "body": {"routed": False, "reason": "seats_unreadable", "excluded": []},
                }
            },
        )
        rc, _out, err, sleeps = self._run_driver_vc(["--run-id", "g3", "--risk", "small", "--timeout", "12"])
        self.assertEqual(rc, 1, err)
        self.assertIn("seats_unreadable", err)
        self.assertEqual(sleeps, [5.0, 5.0, 2.0])
        calls = self._read_log(self.workro_log)
        self.assertEqual(len([c for c in calls if c[:2] == ["route", writer]]), 3, calls)
        self.assertFalse(any(c[0] in ("dispatch", "accept", "open-pr") for c in calls), calls)

        # 4. driver refusal reservation_lock_timeout up to timeout -> ends with reservation_lock_timeout.
        self._reset_run()
        writer = "g4-impl"
        self._write_stubs(orca_overrides={"polls_until_done": 1})
        rc, _out, err, sleeps = self._run_driver_vc(
            ["--run-id", "g4", "--risk", "small", "--timeout", "12"],
            driver_refusal={"node": writer, "reason": "reservation_lock_timeout"},
        )
        self.assertEqual(rc, 1, err)
        self.assertIn("reservation_lock_timeout", err)
        self.assertEqual(sleeps, [5.0, 5.0, 2.0])
        calls = self._read_log(self.workro_log)
        self.assertEqual(len([c for c in calls if c[:2] == ["route", writer]]), 1, calls)
        self.assertFalse(any(c[0] in ("dispatch", "accept", "open-pr") for c in calls), calls)

        # 5. route reservation_lock_timeout and driver seats_unreadable also match.
        for command, doc in (
            ("route", {"routed": False, "reason": "reservation_lock_timeout", "excluded": []}),
            ("dispatch", {"dispatched": False, "dispatch_outcome": "refused", "reason": "seats_unreadable"}),
        ):
            self.assertEqual(self._busy_pause(command, doc), 5.0)

    def test_h_sixty_second_full_pool_wait_asks_at_most_thirteen_times(self) -> None:
        self._reset_run()
        writer = "h1-impl"
        self._write_stubs(
            orca_overrides={"polls_until_done": 1},
            workro_overrides={
                "fail_at": {
                    "cmd": "dispatch", "node": writer, "rc": 1,
                    "body": _pool_cap_backpressure_body(writer, reason="pool_cap_reached"),
                }
            },
        )
        rc, _out, err, sleeps = self._run_driver_vc(["--run-id", "h1", "--risk", "small", "--timeout", "60"])
        self.assertEqual(rc, 1, err)
        self.assertIn("pool_cap_reached", err)
        calls = self._read_log(self.workro_log)
        dispatches = [c for c in calls if c[:2] == ["dispatch", writer]]
        self.assertLessEqual(len(dispatches), 13, dispatches)
        self.assertEqual(sleeps, [5.0] * 12)
        self.assertFalse(any(c[0] in ("accept", "open-pr") for c in calls), calls)

    def test_wait_lock_released_and_review_budget_bounds_local_backpressure_pause(self) -> None:
        clock, lock, held_during_sleep = _VirtualClock(), threading.Lock(), []
        orig_sleep = clock.sleep

        def _track_sleep(dt: float) -> None:
            held_during_sleep.append(lock.locked())
            orig_sleep(dt)

        clock.sleep = _track_sleep
        bp = _pool_cap_backpressure_body("n1", reason="external_procs_saturated")
        responses = iter([
            subprocess.CompletedProcess(["dispatch", "n1"], 1, json.dumps(bp), ""),
            subprocess.CompletedProcess(["dispatch", "n1"], 0, '{"dispatched": true, "status": "submitted"}', ""),
        ])
        lock.acquire()
        try:
            with patch.dict(self._driver_ns, {"time": clock, "review_time_left": lambda: 3.0}):
                out = self._driver_ns["run_json"](
                    ["workro", "--state-dir", "/tmp/s", "dispatch", "n1"],
                    {}, str(self.cfg_dir), "dispatch n1", ["status"],
                    capacity_wait=60, allow_reroute=True, wait_lock=lock,
                    invoke=lambda _cmd, _env: next(responses),
                )
            self.assertTrue(lock.locked())
        finally:
            if lock.locked():
                lock.release()
        self.assertTrue(out["dispatched"])
        self.assertEqual(clock.sleeps, [3.0])
        self.assertEqual(held_during_sleep, [False])


class RealCliLocalBackpressureTests(CliFlowMixin, unittest.TestCase):
    """Acceptance F: real route + dispatch keeps the lane usable for all five reasons."""

    LANE = "local_orca_worker"

    def _claim(self) -> dict:
        events = ledger.Ledger(self.state).read_events()
        return next(ev for ev in reversed(events) if ev.get("type") == "claim" and ev.get("node") == "impl-1")

    def _routed_lane(self) -> str:
        code, rows, _ = self.route_node("impl-1")
        self.assertEqual(code, 0, rows)
        return rows[0]["decision"]["lane_id"]

    def _first_dispatch_under_reason(self, reason: str):
        if reason == "external_procs_saturated":
            base_runner, _ = self.make_runner()

            def busy_ps(argv, cwd=None, env=None, timeout=None):
                if argv and argv[0] == "ps":
                    if "pid=,stat=,comm=" in argv:
                        return exec_local.CommandResult(0, "".join(f"{100 + i} S claude\n" for i in range(12)), "")
                    return exec_local.CommandResult(0, "".join(f"{100 + i} claude -p task\n" for i in range(12)), "")
                return base_runner(argv, cwd=cwd, env=env, timeout=timeout)

            return self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=busy_ps)
        if reason == "active_workers_saturated":
            runner, _ = self.make_runner(active_workers=3)
            return self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        if reason == "local_saturated":
            runner, _ = self.make_runner()
            with patch.object(
                exec_local_support.readings, "snapshot",
                return_value={"local": {"active_workers": 0, "external_procs": 2, "state": "exhausted"}},
            ):
                return self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        if reason == "local_saturation_unknown":
            base_runner, _ = self.make_runner()

            def failing_ps(argv, cwd=None, env=None, timeout=None):
                if argv and argv[0] == "ps":
                    return exec_local.CommandResult(1, "", "ps unavailable")
                return base_runner(argv, cwd=cwd, env=env, timeout=timeout)

            return self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=failing_ps)
        if reason == "reservation_lock_timeout":
            runner, _ = self.make_runner()
            err = host_reservations.HostReservationError("timed out acquiring reservation lock", code="reservation_lock_timeout")
            with patch.object(host_reservations, "reserve", side_effect=err):
                return self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        raise AssertionError(f"unexpected reason: {reason}")

    def test_f_real_dispatch_keeps_lane_for_each_of_the_five_reasons(self) -> None:
        driver = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin" / "workro-run"))["main"].__globals__
        for reason in LOCAL_BACKPRESSURE_REASONS:
            with self.subTest(reason=reason):
                self.tearDown()
                self.setUp()
                self.intake_plan_claim()
                self.assertEqual(self._routed_lane(), self.LANE)

                code, rows, _ = self._first_dispatch_under_reason(reason)
                self.assertEqual(code, 1, rows)
                self.assertEqual(rows[0].get("reason"), reason, rows)
                self.assertEqual(driver["host_busy_pause"](["workro", "--state-dir", self.state, "dispatch", "impl-1"], rows[0]), 10.0, rows)
                self.assertFalse(accept.is_pool_cap_backpressure(rows[0]), rows)

                events = ledger.Ledger(self.state).read_events()
                receipts = [ev for ev in events if ev.get("type") == "receipt" and ev.get("node") == "impl-1"]
                self.assertEqual(
                    [(ev.get("state"), ev.get("status"), ev.get("reason")) for ev in receipts],
                    [("before_submit_point", "backpressure", f"before_submit_point:{reason}")],
                )
                claim = self._claim()
                self.assertNotIn(self.LANE, dispatch.failed_lanes(events, "impl-1", claim["attempt"], fence=claim["fence"]))
                self.assertNotIn(self.LANE, cli.failed_lanes_after_submit(events, "impl-1", claim["attempt"], fence=claim["fence"]))

                runner, _ = self.make_runner()
                code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
                self.assertEqual(code, 0, rows)
                self.assertEqual((rows[0].get("status"), rows[0].get("dispatched")), ("submitted", True), rows)
                submits = [ev for ev in ledger.Ledger(self.state).read_events() if ev.get("type") == "submit" and ev.get("node") == "impl-1"]
                self.assertEqual(len(submits), 1)
                self.assertEqual(submits[0].get("lane") or submits[0].get("placement"), self.LANE)


if __name__ == "__main__":
    unittest.main()
