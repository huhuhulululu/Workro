"""A resume goes on after a refusal that sent nothing, and waiting does not use up the review clock."""
from __future__ import annotations

from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
from threading import Lock, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests._helpers_cli_run import git_identity_env
from tests.cli_harness import CliFlowMixin, write_synthetic_repo_policy
from workro import accept, accept_policy, cli, exec_local, ledger, readings, slot_hold, slots

ROOT = Path(__file__).resolve().parents[1]
NODE, LANE = "fixture-impl", "local_orca_worker"
BUDGET, MINUTE = 720, 60


class Killed(BaseException):
    pass


class ResumeAfterBackpressureTests(unittest.TestCase):
    """Drive one writer with the real next, route and dispatch commands, a virtual clock and a scripted Orca."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.fixture = fixture = CliFlowMixin()
        fixture.root, fixture.config_dir = self.root, self.root / "config"
        fixture.state, fixture.repo_dir = str(self.root / "state"), self.root / "repo"
        fixture.config_dir.mkdir()
        fixture.repo_dir.mkdir()
        self.base = fixture.init_synthetic_repo(fixture.repo_dir)
        fixture.write_operator_configs()
        write_synthetic_repo_policy(fixture.config_dir, fixture.REPO)
        self.history = ledger.Ledger(fixture.state)
        self.env = dict(git_identity_env(self.root, isolate_config=True), WORKRO_CONFIG_DIR=str(fixture.config_dir))
        self.state_path = self.root / "review-state.json"
        self.now, self.cost = 1_800_000_000.0, {}
        self.procs, self.probe_failures, self.kill_after, self.launches = 2, 0, None, 0

    def rows(self, kind):
        return [ev for ev in self.history.read_events() if ev["type"] == kind and ev.get("node") == NODE]

    def limits(self, **updates):
        path = self.fixture.config_dir / "limits.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), **updates)))

    def state(self, **fields):
        self.state_path.write_text(json.dumps(fields))

    def saved(self):
        return accept.load_review_state(self.state_path)

    def advance(self, seconds):
        self.now += seconds

    def _orca(self, argv, **kwargs):
        if argv[:3] == ["orca", "orchestration", "worker-start"]:
            if "--help" not in argv:
                self.launches += 1
            elif self.probe_failures:
                self.probe_failures -= 1
                return exec_local.CommandResult(1, "", "not running")
        return self.runner(argv, **kwargs)

    def _sh(self, cmd, env, **_kwargs):
        accept.review_time_remaining(self.task.review_deadline)
        verb = cmd[3]
        self.calls.append(verb)
        self.advance(self.cost.get(verb, 0))
        if verb == "report":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"status": "completed"}), "")
        snapshot, out = self.fixture.fresh_snapshot(), io.StringIO()
        if verb == "dispatch":
            snapshot["local"]["external_procs"] = self.procs
        with ExitStack() as call_stack:
            for ctx in (patch.object(readings, "snapshot", return_value=snapshot), patch.dict(os.environ, env),
                        patch.object(exec_local, "default_runner", side_effect=self._orca),
                        redirect_stdout(out), redirect_stderr(io.StringIO())):
                call_stack.enter_context(ctx)
            code = cli.main(cmd[1:], runner=self._orca)
        if self.kill_after == verb:
            self.kill_after = None
            raise Killed
        return subprocess.CompletedProcess(cmd, code, out.getvalue(), "")

    def drive(self, *, feedback="", pause=None, timeout=1800):
        """Run one driver process up to the delivery. Return the placement, or None after a stop."""
        self.calls, self.task, threads, err = [], SimpleNamespace(review_deadline=None), [], io.StringIO()
        self.runner, _ = self.fixture.make_runner()
        run_dir = self.root / "run"
        run_dir.mkdir(exist_ok=True)
        clock = SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now - 1_700_000_000,
                                sleep=pause or self.advance)
        driver = runpy.run_path(str(ROOT / "bin" / "workro-run"))["main"].__globals__
        time_left = lambda: accept.review_time_remaining(self.task.review_deadline)
        driver.update(sh=self._sh, time=clock, review_time_left=time_left)
        base = ["workro", "--state-dir", self.fixture.state]
        options = SimpleNamespace(est_lines=None, retry_failed=False, timeout=timeout, poll_interval=10, implement_placement=None)
        owner = slot_hold._DriverSlots(self.history, str(self.fixture.config_dir))

        def thread(**kwargs):
            threads.append(Thread(**kwargs))
            return threads[-1]

        with ExitStack() as stack:
            for target, name, value in ((slot_hold, "_DriverSlots", lambda *_args: owner), (slot_hold, "Thread", thread),
                                        (slot_hold, "time", clock), (accept_policy, "time", clock)):
                stack.enter_context(patch.object(target, name, value))
            stack.enter_context(redirect_stderr(err))
            state = accept.load_review_state(self.state_path)
            try:
                self.task.review_deadline = accept.reconcile_review_clock(
                    self.state_path, state, BUDGET, self.history.read_events(), NODE)
                self.left_at_start = time_left()
                drive = slot_hold.node_driver(
                    options, self.history, str(self.fixture.config_dir), self.env, base, [*base, "status"],
                    ["workro-run", "--resume"], run_dir, "orca", NODE, [None], state, self.state_path, BUDGET, self.task,
                    None, False, batch_route_lock=Lock(), review_time_left=time_left, fmt_cmd=driver["fmt_cmd"],
                    fail=driver["fail"], run_json=driver["run_json"], sh=self._sh, run_ok=self.fail,
                    collect_local=lambda *_args, **_kwargs: None, pinned_env=lambda: self.env, publish_review=self.fail,
                    writer_revision=lambda: (self.base, feedback), clock=clock.monotonic)
                handover = {"item_ref": NODE, "repo": self.fixture.REPO, "base_sha": self.base, "kind": "implement",
                            "acceptance": ["true"], "data_level": "normal", "risk_tier": "small",
                            "handed_at": "2026-01-01T00:00:00Z", "owned_files": ["src/app.py"],
                            "source": {"plan_sha256": self.fixture.PLAN_SHA, "approval": "fixture"}}
                return drive(NODE, handover, lambda _attempt, _placement: "Fixture task.\n")
            except SystemExit:
                return None
            finally:
                for item in threads:
                    item.join()
                self.stderr = err.getvalue()
                while owner._held:  # the end of a driver process frees its slots
                    owner._held.popitem()[1][0].close()

    def assert_one_dispatch(self):
        self.assertEqual((len(self.rows("submit")), self.launches), (1, 1), self.stderr)
        self.assertEqual({ev["attempt"] for ev in self.rows("claim")}, {1})

    # A
    def test_resume_dispatches_once_after_a_full_machine(self):
        for killed in (False, True):
            with self.subTest(killed=killed):
                self.setUp()
                self.procs = 99
                if killed:
                    self.kill_after = "dispatch"
                    self.assertRaises(Killed, self.drive)
                else:
                    self.assertIsNone(self.drive())
                    self.assertIn("external_procs_saturated", self.stderr)
                self.assertIsNone(self.drive())  # still full
                self.assertNotIn("failed before submit", self.stderr)
                self.assertEqual([ev["status"] for ev in self.rows("receipt")].count("backpressure"), 2)
                self.assertEqual(self.launches, 0)
                self.procs = 2
                self.assertEqual(self.drive(), "local", self.stderr)
                self.assert_one_dispatch()

    def test_kill_between_the_new_fence_and_the_route(self):
        self.procs = 99
        self.assertIsNone(self.drive())
        self.procs, self.kill_after = 2, "route"
        self.assertRaises(Killed, self.drive)
        fences = [ev["fence"] for ev in self.rows("claim")]
        self.assertEqual(self.drive(), "local", self.stderr)
        self.assertEqual([ev["fence"] for ev in self.rows("claim") if ev["status"] == "claimed"], fences)
        self.assert_one_dispatch()

    # A2
    def test_resume_asks_the_local_orca_command_again(self):
        self.probe_failures = 2
        for _run in range(2):
            self.assertIsNone(self.drive())
            self.assertIn("all_lanes_failed", self.stderr)
            self.assertEqual(self.launches, 0)
        self.assertEqual(self.drive(), "local", self.stderr)
        self.assert_one_dispatch()

    def test_failed_question_does_not_end_a_rewrite_for_good(self):
        self.state(started=self.now, seen=self.now, escalation="escalated")
        self.probe_failures = 1
        self.assertIsNone(self.drive(feedback=" Fix it."))
        self.assertIn("all_lanes_failed", self.stderr)
        self.assertEqual(self.drive(feedback=" Fix it."), "local", self.stderr)
        self.assert_one_dispatch()

    # B
    def test_other_receipts_before_submit_stop_as_today(self):
        cases = (dict(status="before_submit_point", reason="before_submit_point:invalid_config"),
                 dict(status="submit_not_started", reason="before_submit_point:worker_start_exec_failed"))
        for case in cases:
            for refused_first in (False, True):
                with self.subTest(case=case, refused_first=refused_first):
                    self.setUp()
                    self.procs, self.kill_after = 99, "dispatch" if refused_first else "route"
                    self.assertRaises(Killed, self.drive)
                    self.history.append(dict(case, type="receipt", node=NODE, attempt=1, state="before_submit_point"))
                    self.procs = 2
                    self.assertIsNone(self.drive())
                    self.assertIn("failed before submit", self.stderr)
                    self.assertEqual((self.launches, len(self.rows("claim"))), (0, 1))

    def test_no_second_dispatch_with_a_submit_or_an_open_launch(self):
        self.kill_after = "dispatch"
        self.assertRaises(Killed, self.drive)
        refusal = dict(type="receipt", node=NODE, attempt=1, state="before_submit_point", status="backpressure",
                       reason="before_submit_point:external_procs_saturated")
        self.history.append(refusal)
        self.assertEqual(self.drive(), "local", self.stderr)
        self.assertNotIn("dispatch", self.calls)
        self.assert_one_dispatch()

        self.setUp()
        self.kill_after = "route"
        self.assertRaises(Killed, self.drive)
        open_launch = dict(type="claim", node=NODE, attempt=1, fence=1, state="write_ahead", status="write_ahead", placement=LANE)
        self.history.append_many([refusal, open_launch])
        self.assertIsNone(self.drive())
        self.assertIn("failed before submit", self.stderr)
        self.assertEqual(self.launches, 0)

    # C
    def test_wait_for_a_seat_or_for_capacity_is_not_counted(self):
        for wait in ("seat", "pool", "dispatch_seat"):
            with self.subTest(wait=wait):
                self.setUp()
                start, seat, held_after_route = self.now, None, []
                if wait == "seat":
                    self.limits(max_inflight_dispatches={"value": 1})
                    seat = slots.take("other-run", placement="local", lane="other", config_dir=self.fixture.config_dir)
                    self.addCleanup(seat.close)
                    freed = seat.close
                elif wait == "pool":
                    self.limits(host_pool_caps={"value": {"local": {"local": 0}}})
                    freed = lambda: self.limits(host_pool_caps={"value": {"local": {"local": 1}}})
                else:
                    self.limits(max_inflight_dispatches={"value": 1})
                    freed = lambda: held_after_route and held_after_route.pop().close()

                released, sleeps = False, 0

                def pause(seconds):
                    nonlocal released, sleeps
                    self.assertGreaterEqual(seconds, 0)
                    self.assertLessEqual(seconds, 0.25)
                    sleeps += 1
                    self.advance(seconds)
                    if not released and self.now >= start + 20 * MINUTE:
                        released = True
                        freed()

                orig_sh = self._sh

                def sh_with_seat_race(cmd, env, **kwargs):
                    result = orig_sh(cmd, env, **kwargs)
                    if wait == "dispatch_seat" and cmd[3] == "route" and result.returncode == 0 and not released and not held_after_route:
                        blocker = slots.take("other-run", placement="local", lane="other", config_dir=self.fixture.config_dir)
                        self.addCleanup(blocker.close)
                        held_after_route.append(blocker)
                    return result

                self.cost = {"route": 10, "dispatch": 10}
                self.state(started=self.now, seen=self.now)
                with patch.object(self, "_sh", sh_with_seat_race if wait == "dispatch_seat" else orig_sh):
                    self.assertEqual(self.drive(feedback=" Fix it.", pause=pause), "local", self.stderr)
                self.assertGreaterEqual(self.now, start + 20 * MINUTE)
                self.assertGreater(sleeps, 50)
                if wait == "seat":
                    self.assertGreater(self.calls.count("route"), 100)
                elif wait == "pool":
                    self.assertGreater(self.calls.count("route"), 50)
                    self.assertGreater(self.calls.count("dispatch"), 50)
                self.assert_one_dispatch()
                state = self.saved()
                expected_spent = 10 if wait == "dispatch_seat" else 20
                self.assertEqual(state["spent"], expected_spent)
                accept.start_review(self.state_path, state, "c" * 40, submit=self.rows("submit")[0],
                                    events=self.history.read_events())
                self.assertTrue(self.saved()["reviewing"])

    def test_wait_stays_bounded_and_a_resume_goes_on(self):
        self.limits(max_inflight_dispatches={"value": 1})
        self.cost = {"route": 10}
        start, sleeps = self.now, 0

        def pause(seconds):
            nonlocal sleeps
            self.assertGreaterEqual(seconds, 0)
            self.assertLessEqual(seconds, 0.25)
            sleeps += 1
            self.advance(seconds)

        self.state(started=self.now, seen=self.now)
        with slots.take("other-run", placement="local", lane="other", config_dir=self.fixture.config_dir):
            self.assertIsNone(self.drive(feedback=" Fix it.", pause=pause))
        self.assertGreaterEqual(self.now - start, 1800)
        self.assertLess(self.now - start, 1815)
        self.assertGreater(sleeps, 150)
        self.assertNotIn("started", self.saved())
        self.assertEqual(self.saved()["spent"], self.cost["route"])
        self.advance(60 * MINUTE)
        self.assertEqual(self.drive(feedback=" Fix it."), "local", self.stderr)
        self.assertEqual(self.left_at_start, BUDGET - self.cost["route"])

    # D
    def test_stopped_time_is_not_counted(self):
        for stop in ("refusal", "exception", "kill"):
            with self.subTest(stop=stop):
                self.setUp()
                self.state(started=self.now, seen=self.now)
                self.procs, self.cost = 99, {"route": 5 * MINUTE}
                if stop == "refusal":
                    self.assertIsNone(self.drive(feedback=" Fix it."))
                else:
                    self.kill_after = "dispatch" if stop == "kill" else "route"
                    # A killed process runs no handler: only the notes made at the calls are there.
                    with patch.object(accept, "note_driver_seen", accept.note_driver_seen if stop == "exception" else lambda *_args: None):
                        with self.assertRaises(Killed):
                            self.drive(feedback=" Fix it.")
                self.advance(60 * MINUTE)
                self.procs, self.cost = 2, {}
                self.assertEqual(self.drive(feedback=" Fix it."), "local", self.stderr)
                self.assertEqual(self.left_at_start, 7 * MINUTE)
                self.assertEqual(self.saved()["spent"], 5 * MINUTE)

    def test_a_long_call_leaves_notes_for_the_resume(self):
        clock = SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now)
        test = self

        class Process:
            pid = returncode = 0
            __enter__ = lambda self: self
            __exit__ = lambda self, *_exc: None

            def communicate(self, timeout):
                test.advance(timeout)
                if test.now >= start + 100:
                    raise Killed
                raise subprocess.TimeoutExpired("fixture", timeout)

        start = self.now
        with patch.object(accept_policy, "time", clock), patch.object(accept_policy.subprocess, "Popen", return_value=Process()):
            deadline = accept.resume_review_clock(self.state_path, {"spent": 0.0}, BUDGET)
            with self.assertRaises(Killed):
                accept.run_review_bounded(["fixture"], {}, None, None, lambda: accept.review_time_remaining(deadline))
            self.now += 3600
            accept.reconcile_review_clock(self.state_path, self.saved(), BUDGET, [], NODE)
        self.assertAlmostEqual(self.saved()["spent"], 100, delta=accept_policy.REVIEW_CLOCK_STEP_S)

    # E
    def test_coordination_around_a_capacity_wait_still_expires(self):
        # 5 minutes of coordination before a 20-minute seat wait plus 8 minutes after it still trip the 12-minute budget.
        self.limits(max_inflight_dispatches={"value": 1})
        seat = slots.take("other-run", placement="local", lane="other", config_dir=self.fixture.config_dir)
        self.addCleanup(seat.close)
        start, released = self.now, False
        self.state(started=self.now, seen=self.now)
        self.cost = {"route": 5 * MINUTE, "dispatch": 8 * MINUTE}

        def pause(seconds):
            nonlocal released
            self.assertLessEqual(seconds, 0.25)
            self.cost["route"] = 10
            self.advance(seconds)
            if not released and self.now >= start + 25 * MINUTE:
                released = True
                seat.close()

        with self.assertRaisesRegex(accept.ReviewNeedsHuman, "coordination budget"):
            self.drive(feedback=" Fix it.", pause=pause)
        self.assertGreaterEqual(self.now, start + 25 * MINUTE)

        # A pre-submit failure after a pool wait resumes the clock so further routing counts toward the 12-minute budget.
        self.setUp()
        lanes_path = self.fixture.config_dir / "lanes.json"
        lanes_doc = json.loads(lanes_path.read_text())
        lanes_doc["lanes"].append(dict(lanes_doc["lanes"][0], id="local_alternate", priority=2))
        lanes_path.write_text(json.dumps(lanes_doc))
        self.limits(host_pool_caps={"value": {"local": {"local": 0}}})
        start, released = self.now, False
        self.state(started=self.now, seen=self.now)
        self.cost = {"route": 5 * MINUTE, "dispatch": 10}

        def release_pool(seconds):
            nonlocal released
            self.assertLessEqual(seconds, 0.25)
            self.cost["route"] = 10
            self.advance(seconds)
            if not released and self.now >= start + 25 * MINUTE:
                released = True
                self.probe_failures = 1
                self.cost["route"] = 8 * MINUTE
                self.limits(host_pool_caps={"value": {"local": {"local": 1}}})

        with self.assertRaisesRegex(accept.ReviewNeedsHuman, "coordination budget"):
            self.drive(feedback=" Fix it.", pause=release_pool)
        self.assertGreaterEqual(self.now, start + 25 * MINUTE)
        self.assertEqual(self.launches, 0)

    def test_twelve_minutes_of_coordination_need_a_human(self):
        self.state(started=self.now, seen=self.now)
        self.cost = {"route": 13 * MINUTE}
        with self.assertRaisesRegex(accept.ReviewNeedsHuman, "coordination budget"):
            self.drive(feedback=" Fix it.")
        self.assertEqual(self.launches, 0)

    def test_coordination_adds_up_over_stopped_runs(self):
        self.state(started=self.now, seen=self.now)
        self.procs, self.cost = 99, {"route": 5 * MINUTE}
        for _run in range(2):
            self.assertIsNone(self.drive(feedback=" Fix it."))
            self.advance(60 * MINUTE)
        with self.assertRaisesRegex(accept.ReviewNeedsHuman, "coordination budget"):
            self.drive(feedback=" Fix it.")

    def test_old_state_files_and_a_stop_for_good(self):
        clock = SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now)
        left = lambda: accept.review_time_remaining(
            accept.reconcile_review_clock(self.state_path, self.saved(), BUDGET, [], NODE))
        with patch.object(accept_policy, "time", clock):
            self.state(started=self.now - 100, spent=20.0)
            self.assertEqual(left(), 600)
            self.state(spent=20.0, writer_expires=self.now + 50, writer_expiry_attempt=2)
            self.assertEqual(left(), 50)
            for stopped in (dict(started=self.now - 5, seen=self.now), dict(spent=5.0)):
                self.state(status="needs_human", escalation="needs_human", reason="fixture stop", **stopped)
                before = self.state_path.read_bytes()
                with self.assertRaisesRegex(accept.ReviewNeedsHuman, "fixture stop"):
                    left()
                self.assertEqual(self.state_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
