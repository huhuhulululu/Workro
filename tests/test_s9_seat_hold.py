"""Host seats survive uncertain receipts and loss of the supervising driver."""
from __future__ import annotations

import json
import multiprocessing
import os
import signal
import subprocess
import sys
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from tests._helpers_stop_successor import CleanOrcaStop
from workro import exec_local, host_reservations, slot_hold, slots
from workro.ledger import Ledger


def _driver(state, config_dir, claim, route, pipe):
    """Run the driver in a killable process. The test owns the CLI and writer."""
    def invoke(cmd, env):
        pipe.send(env)
        return pipe.recv()

    holds = slot_hold._DriverSlots(Ledger(state), config_dir)
    dispatch = holds.dispatch(invoke, claim["node"], claim, route)
    result = dispatch(["workro", "dispatch", claim["node"]], {})
    pipe.send(result.returncode)
    pipe.recv()


class SeatHoldTests(CliFlowMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.history = Ledger(os.path.realpath(self.state))
        path = self.config_dir / "limits.json"
        limits = json.loads(path.read_text())
        limits["hosts"] = {"fixture": {"placements": ["local"], "max_total": 2, "max_heavy": 1}}
        path.write_text(json.dumps(limits))
        self.claim = self.intake_plan_claim()
        self.node = self.claim["node"]
        code, _, err = self.route_node(self.node)
        self.assertEqual(code, 0, err)
        self.route = next(ev for ev in self.history.read_events() if ev["type"] == "route")

    def _usage(self):
        code, rows, err = self.invoke("occupancy", "show")
        self.assertEqual(code, 0, (rows, err))
        return rows[0]["hosts"]["fixture"]

    def _dispatch(self, env, on_start=None):
        runner, _ = self.make_runner(on_worker_start=on_start)
        args = ["dispatch", self.node, "--spec-file", str(self.spec_file)]
        with patch.dict(os.environ, env):
            code, rows, err = self.invoke(*args, runner=runner)
        self.assertEqual(code, 0, (rows, err))
        self.submit = next(ev for ev in self.history.read_events() if ev["type"] == "submit")
        self.assertEqual(self.submit["sample_ref"], self.DISPATCH_ID)
        return subprocess.CompletedProcess(args, code, json.dumps(rows[0]), err)

    def _held_dispatch(self):
        self.holds = slot_hold._DriverSlots(self.history, self.config_dir)
        self.addCleanup(self._close_slots)
        invoke = self.holds.dispatch(lambda cmd, env: self._dispatch(env), self.node, self.claim, self.route)
        result = invoke(["workro", "dispatch", self.node], {})
        self.assertEqual(result.returncode, 0, result.stdout)

    def _close_slots(self):
        for seat, _ in self.holds._held.values():
            seat.close()
        self.holds._held.clear()

    def _receipt(self, status, **fields):
        event = dict(self.submit, type="receipt", status=status, state=status, exit_code=int(status != "completed"))
        self.history.append({**event, **fields})
        self.holds.settle(self.node, self.claim["attempt"])

    def _start_writer(self, *args):
        self.writer = subprocess.Popen([sys.executable, "-B", "-c", "import sys; sys.stdin.read()"],
                                       stdin=subprocess.PIPE)
        self.addCleanup(self.writer.communicate, timeout=10)

    def _kill_driver(self):
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe()
        driver = ctx.Process(target=_driver, args=(self.state, self.config_dir, self.claim, self.route, child))
        with parent, child:
            driver.start()
            child.close()
            try:
                self.assertTrue(parent.poll(10))
                parent.send(self._dispatch(parent.recv(), self._start_writer))
                self.assertTrue(parent.poll(10))
                self.assertEqual(parent.recv(), 0)
                before = self._usage()["total"]
                self.assertEqual(before, 1)
            finally:
                driver.kill()
                driver.join(timeout=10)
        self.assertEqual(driver.exitcode, -signal.SIGKILL)
        driver.close()
        self.assertIsNone(self.writer.poll())
        self.assertEqual(slots.snapshot(config_dir=self.config_dir).total, 0)
        return before

    def test_no_new_seat_after_a_stop(self):
        stop = self.root / "stop"  # The state folder of a run lies in the folder of the run.
        cmd = ["workro", "dispatch", self.node]
        for kind, placement in (("heavy", "local"), ("light", "local"), ("heavy", "claude_cloud")):
            with self.subTest(kind=kind, placement=placement), patch.dict(os.environ):
                os.environ.pop("WORKRO_KNOWN_STOP", None)
                stop.unlink(missing_ok=True)
                calls = []

                def launch(cmd, env):
                    calls.append(env[slot_hold.DRIVER_SLOT_ENV])
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(dict(dispatched=True, dispatch_id="d")), "")

                def start():
                    self.holds = slot_hold._DriverSlots(self.history, self.config_dir)
                    return self.holds.dispatch(launch, self.node, self.claim, dict(self.route, placement=placement), kind)

                def assert_refused(invoke):
                    before = self.ledger_bytes()
                    calls.clear()
                    result = invoke(cmd, {})
                    self.assertEqual((result.returncode, json.loads(result.stdout)), (1, {
                        "dispatched": False, "dispatch_outcome": "refused", "reason": "stop_requested"}))
                    self.assertEqual((calls, self.holds._held), ([], {}))
                    self.assertEqual(slots.snapshot(config_dir=self.config_dir).total, 0)
                    self.assertEqual(self.ledger_bytes(), before)

                def assert_started(invoke):
                    calls.clear()
                    self.assertEqual(invoke(cmd, {}).returncode, 0)
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(len(self.holds._held), int(placement == "local"))
                    self._close_slots()

                assert_started(start())
                invoke = start()
                stop.touch()
                os.utime(stop, ns=(5, 5))
                assert_refused(invoke)
                os.environ["WORKRO_KNOWN_STOP"] = ""
                assert_refused(invoke)
                os.environ["WORKRO_KNOWN_STOP"] = str(stop.stat().st_mtime_ns)
                assert_started(invoke)
                os.utime(stop, ns=(6000, 6000))
                assert_refused(invoke)

    def test_stop_while_dispatch_waits_for_ledger_or_capacity(self):
        stop = self.root / "stop"
        self.holds = slot_hold._DriverSlots(self.history, self.config_dir)
        self.addCleanup(self._close_slots)
        invoke = self.holds.dispatch(lambda *_: self.fail("launched after stop"), self.node, self.claim, self.route)
        before = self.ledger_bytes()
        lock, take = self.history.exclusive_lock, self.holds._take

        def wait_for_ledger():
            stop.touch()
            return lock()

        def take_after_wait(*args):
            stop.touch()
            if waiting == "full":
                raise slots.SlotRefused("full", code="host_full", key="fixture")
            return take(*args)

        for waiting in ("ledger", "capacity", "full"):
            acquire_lock = wait_for_ledger if waiting == "ledger" else lock
            with self.subTest(waiting=waiting), patch.dict(os.environ, WORKRO_KNOWN_STOP=""), \
                    patch.object(self.history, "exclusive_lock", side_effect=acquire_lock), \
                    patch.object(self.holds, "_take", side_effect=take_after_wait) as acquire:
                stop.unlink(missing_ok=True)
                result = invoke(["workro", "dispatch", self.node], {})
                self.assertEqual(json.loads(result.stdout), {
                    "dispatched": False, "dispatch_outcome": "refused", "reason": "stop_requested"})
                self.assertEqual(acquire.call_count, int(waiting != "ledger"))
                self.assertEqual(self.holds._held, {})
                self.assertEqual(slots.snapshot(config_dir=self.config_dir).total, 0)
                self.assertEqual(self.ledger_bytes(), before)

    def test_h1_unconfirmed_failure_keeps_seat_until_confirmed_receipt(self):
        self._held_dispatch()
        before = self._usage()["total"]
        self.assertEqual(before, 1)
        self._receipt("failed", state="writer_unconfirmed")
        self.assertEqual(self._usage()["total"], before)
        self.assertEqual(slots.snapshot(config_dir=self.config_dir).total, 1)
        self._receipt("failed")
        self.assertEqual(self._usage()["total"], 0)

    def test_h2_sigkill_keeps_live_writer_counted(self):
        before = self._kill_driver()
        self.assertEqual(self._usage()["total"], before)
        with self.assertRaises(slots.SlotRefused) as refused:
            with slots.take("other", placement="local", lane="other", config_dir=self.config_dir):
                pass
        self.assertEqual(refused.exception.code, "host_heavy_full")

        # A resumed collector can occupy the already-counted seat at the cap.
        key = slot_hold.slot_key(self.state, self.submit["graph"], self.node,
                                 self.submit["attempt"], self.submit["fence"])
        with slots.take(key, placement="local", lane=self.route["lane"], config_dir=self.config_dir,
                        driver=True, resuming=True):
            self.assertEqual(self._usage()["total"], before)

    def test_h3_only_matching_completion_releases_immediately(self):
        self._held_dispatch()
        for field in ("attempt", "fence"):
            self._receipt("completed", **{field: self.submit[field] + 1})
            self.assertEqual(self._usage()["total"], 1)
        self._receipt("completed")
        self.assertEqual(self._usage()["total"], 0)

    def test_h4_live_slot_and_ledger_count_once_across_runs(self):
        self._held_dispatch()
        self.assertEqual(self._usage()["total"], 1)
        # An identical attempt in a second state directory has its own seat.
        other = Ledger(os.path.realpath(self.root / "other-state"))
        host_reservations.register_state_dir(other.state_dir, config_dir=self.config_dir)
        review = dict(self.submit, node_type="review")
        review.pop("worktree_path", None)
        other.append(review)
        self.assertEqual(self._usage()["total"], 2)
        self.assertEqual(self._usage()["heavy"], 1)
        with self.assertRaises(slots.SlotRefused) as refused:
            with slots.take("other", placement="local", lane="other", kind="light", config_dir=self.config_dir):
                pass
        self.assertEqual(refused.exception.code, "host_full")
        self._receipt("completed")
        self.assertEqual(self._usage()["total"], 1)

    def test_h6_verify_stopped_clears_seat_after_driver_death(self):
        self._kill_driver()

        code, rows, _ = self._verify_stopped()
        self.assertEqual((code, rows[0]["reason"]), (1, "submission_live"))
        self.assertEqual(self._usage()["total"], 1)
        self.writer.communicate(timeout=10)
        self.assertEqual(self._usage()["total"], 1)
        code, rows, _ = self._verify_stopped()
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"))
        self.assertEqual(self._usage()["total"], 0)

    def _worker_show(self, argv, *, terminal=None, **kwargs):
        self.assertEqual(argv[1:3], ["orchestration", "worker-show"])
        self.assertIn(self.DISPATCH_ID, argv)
        stopped = self.writer.poll() is not None
        reply = {"dispatchId": self.DISPATCH_ID, "state": "stopped" if stopped else "running",
                 "liveness": "exited" if stopped else "alive", "terminal": terminal}
        return exec_local.CommandResult(0, json.dumps({"ok": True, "result": reply}), "")

    def _verify_stopped(self):
        clean = CleanOrcaStop()
        return self.invoke("release", self.node, "--verify-stopped", "--reason", "fixture stop",
                           runner=lambda argv, **kwargs: clean.reply(argv) or self._worker_show(argv, **kwargs))

    def _assert_pool_cleanup_keeps_host_seat(self, *, writer_exited):
        self._dispatch({}, self._start_writer)
        self.assertEqual(slots.snapshot(config_dir=self.config_dir).total, 0)
        before = self._usage()["total"]
        self.assertEqual(before, 1)
        if writer_exited:
            self.writer.communicate(timeout=10)
        registry = host_reservations.registry_path(self.config_dir)
        [(token, entry)] = json.loads(registry.read_text())["entries"].items()
        terminal = entry["terminal_handle"]
        self.assertNotIn("deadline_utc", entry)
        now = entry["reserved_at"] + (1.0 if writer_exited else 86400.0)
        original_ledger = self.ledger_bytes()
        close_calls = []

        def runner(argv, **kwargs):
            if argv[1:3] == ["orchestration", "worker-show"]:
                return self._worker_show(argv, terminal=terminal)
            self.assertEqual(argv[1:3], ["terminal", "close"])
            self.assertIn(terminal, argv)
            self.assertIn(token, json.loads(registry.read_text())["entries"])
            close_calls.append(list(argv))
            reply = {"ok": True, "result": {"close": {"handle": terminal, "ptyKilled": True}}}
            return exec_local.CommandResult(0, json.dumps(reply), "")

        reserve_result = host_reservations.reserve(
            "local", "local", "fixture-next", 1, self.state, cap=1, config_dir=self.config_dir,
            now=now, runner=runner,
        )
        reconciled = json.loads(registry.read_text())
        if writer_exited:
            self.assertEqual(reserve_result, (True, None))
            self.assertEqual(len(close_calls), 1)
            self.assertNotIn(token, reconciled["entries"])
            self.assertTrue(any(marker["attempt_token"] == token for marker in reconciled["released"]))
        else:
            self.assertEqual(reserve_result, (False, "pool_cap_reached"))
            self.assertEqual(close_calls, [])
            self.assertIn(token, reconciled["entries"])
        self.assertEqual(self.ledger_bytes(), original_ledger)
        self.assertEqual(self._usage()["total"], before)
        with self.assertRaises(slots.SlotRefused) as refused:
            with slots.take("fixture-next", placement="local", lane="other", config_dir=self.config_dir):
                pass
        self.assertEqual(refused.exception.code, "host_heavy_full")
        if not writer_exited:
            self.assertIsNone(self.writer.poll())
            code, rows, _ = self._verify_stopped()
            self.assertEqual((code, rows[0]["reason"]), (1, "submission_live"))
            self.assertEqual(self._usage()["total"], before)
            self.writer.communicate(timeout=10)
        code, rows, _ = self._verify_stopped()
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"))
        self.assertEqual(self._usage()["total"], 0)

    def test_pool_deadline_cleanup_keeps_host_seat_while_writer_alive(self):
        self._assert_pool_cleanup_keeps_host_seat(writer_exited=False)

    def test_pool_exited_worker_cleanup_keeps_host_seat_until_verified(self):
        self._assert_pool_cleanup_keeps_host_seat(writer_exited=True)

    def test_ledger_needs_human_requires_a_confirmed_state(self):
        self._kill_driver()
        event = dict(self.submit, type="receipt", status="needs_human", exit_code=20)
        self.history.append(dict(event, state="writer_unconfirmed"))
        self.assertEqual(self._usage()["total"], 1)
        self.history.append(dict(event, state="needs_human"))
        self.assertEqual(self._usage()["total"], 0)
