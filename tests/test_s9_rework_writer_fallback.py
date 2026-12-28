"""Exercise the round-three rewrite and capacity wait through bin/workro-run."""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import shlex
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests.test_s9_review_leg_deadline import _VIRTUAL_CLOCK_WRAPPER
from tests.test_workro_run import FAKE_AGY_DISPATCH, REPO_KEY, _WorkroRunRealEndToEndBase, _write_exec
from workro import accept_policy, ledger, rework_writer


class ReworkWriterFallbackTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    WRITER = "lane:fixture-writer"
    REWRITE = "lane:fixture-rewrite"

    def _configure_rework(self, final_verdict="approve", blocks=2):
        wrapper = self.tmp / "fixture-dispatch.sh"
        tips, _ = self._setup_multi_lane_stack(branches={"initial": "workro/r-impl"}, dispatch_script=wrapper)
        routing_path = self.cfg_dir / "routing.json"
        routing = json.loads(routing_path.read_text())
        for rating in routing["ratings"]:
            if rating["id"] == "impl-codex":
                rating["priority"] = 2
        routing_path.write_text(json.dumps(routing))

        lanes_path = self.cfg_dir / "lanes.json"
        lanes = json.loads(lanes_path.read_text())
        writer_lanes = {"codex": self.REWRITE, "agy": self.WRITER}
        for lane in lanes["lanes"]:
            if lane["status"] == "live" and lane["agent"] in writer_lanes:
                lane["id"] = writer_lanes[lane["agent"]].split(":", 1)[1]
        lanes_path.write_text(json.dumps(lanes))

        self.first_tip = tips["initial"]
        second = self._push_child(self.first_tip, "workro/r-impl-attempt-2")
        third = self._push_child(second, "workro/r-impl-attempt-3")
        _write_exec(wrapper, "#!/bin/sh\ncase \"$*\" in\n" +
                    f"*attempt-2*) export FAKE_WAIT_COMMIT={second} ;;\n"
                    f"*attempt-3*) export FAKE_WAIT_COMMIT={third} ;;\n"
                    f"esac\nexec {shlex.quote(str(FAKE_AGY_DISPATCH))} \"$@\"\n")
        block = json.dumps({"findings": [{"location": "note.txt:1", "invariant": "keep whitespace",
                                          "reproducer": "compare indent"}]})
        orca = json.loads(self.orca_state.read_text())
        self.orca_state.write_text(json.dumps(dict(orca, decisions=[block] * blocks + [final_verdict])))

    def _run_rework(self, placement=None, *args):
        pin = () if placement is None else ("--implement-placement", placement)
        return self._run_real_driver("r", {"FAKE_WAIT_COMMIT": self.first_tip}, (*pin, *args))

    def _writer_events(self, kind):
        return [event for event in ledger.Ledger(str(self.state_dir)).read_events()
                if event["node"] == "r-impl" and event["type"] == kind]

    def _reroutes(self):
        return [row for row in self._writer_events("route") if row.get("reason") == "implement_placement_changed"]

    def test_w1_round_three_uses_codex_rewrite(self):
        self._configure_rework()
        proc = self._run_rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([(row["attempt"], row["agent"], row["family"]) for row in self._writer_events("route")],
                         [(1, "agy", "google"), (2, "codex", "openai"), (3, "agy", "google")])
        self.assertFalse(self._reroutes())

    def test_openai_then_google_rejected_asks_for_no_codex_rewrite(self):
        self._configure_rework()
        routing_path = self.cfg_dir / "routing.json"
        routing = json.loads(routing_path.read_text())
        next(row for row in routing["ratings"] if row["id"] == "impl-codex")["priority"] = -1
        routing_path.write_text(json.dumps(routing))
        proc = self._run_rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # No third family is configured, so round three falls back to any family but the last rejected one.
        self.assertEqual([(row["attempt"], row["family"], row.get("step")) for row in self._writer_events("route")],
                         [(1, "openai", None), (2, "google", "peer"), (3, "openai", "peer")])

    def test_w3_pin_conflict_names_the_pin(self):
        self._configure_rework()
        proc = self._run_rework(self.WRITER)
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn(f"--implement-placement {self.WRITER!r} conflicts with the stronger rewrite", proc.stderr)
        self.assertEqual([row["attempt"] for row in self._writer_events("submit")], [1])

    def test_w5_changed_pin_reroutes_the_same_round(self):
        self._configure_rework(blocks=1)
        stopped = self._run_rework(self.WRITER)
        self.assertEqual(stopped.returncode, 20, stopped.stderr)
        for flags in ((), ("--retry-failed",)):
            same = self._run_rework(self.WRITER, *flags)
            self.assertEqual(same.returncode, 20, same.stderr)
            start = "workro-run: engine source=unenforced"
            self.assertEqual(stopped.stderr.splitlines().count(start), 1)
            self.assertEqual(stopped.stderr.partition("\n"), (start, "\n", same.stderr))
        self.assertFalse(self._reroutes())
        self.assertEqual([row["attempt"] for row in self._writer_events("submit")], [1])

        resumed = self._run_rework(self.REWRITE)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual([row["attempt"] for row in self._writer_events("submit")], [1, 2])
        self.assertEqual(self._writer_events("route")[-1]["agent"], "codex")
        self.assertEqual(self._reroutes(), [{"type": "route", "node": "r-impl",
                                           "reason": "implement_placement_changed", "review_round": 2,
                                           "previous_placement": self.WRITER, "new_placement": self.REWRITE}])

    def test_w5_changed_pin_keeps_the_round_three_stop_latched(self):
        self._configure_rework(final_verdict="reject: final finding")
        stopped = self._run_rework()
        self.assertEqual(stopped.returncode, 20, stopped.stderr)
        self.assertIn("three reviewed revisions exhausted", stopped.stderr)
        resumed = self._run_rework(self.REWRITE, "--retry-failed")
        self.assertEqual(resumed.returncode, 20, resumed.stderr)
        start = "workro-run: engine source=unenforced"
        self.assertEqual(stopped.stderr.splitlines().count(start), 1)
        self.assertEqual(stopped.stderr.partition("\n"), (start, "\n", resumed.stderr))
        self.assertEqual([row["attempt"] for row in self._writer_events("submit")], [1, 2, 3])
        self.assertFalse(self._reroutes())

    def test_unclassified_load_exclusion_fails_without_waiting(self):
        self._setup_real_stack(branch="workro/r-impl")
        lanes_path = self.cfg_dir / "lanes.json"
        lanes = json.loads(lanes_path.read_text())
        lanes["lanes"][0].update(id="fixture-unclassified", placement="fixture-unclassified")
        lanes_path.write_text(json.dumps(lanes))
        sleep_log = self.tmp / "capacity-sleeps.jsonl"
        proc = subprocess.run(
            [sys.executable, "-B", "-c", _VIRTUAL_CLOCK_WRAPPER, str(self.driver), str(sleep_log),
             "--task-file", str(self.task_file), "--repo", REPO_KEY, "--allowed-file", "note.txt",
             "--verify", "true", "--data-level", "normal", "--title", "Synthetic update",
             "--state-dir", str(self.state_dir), "--run-id", "r", "--timeout", "1"],
            env=self._e2e_env(), capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("remote_host_load", proc.stderr)
        self.assertFalse(sleep_log.exists(), sleep_log.read_text() if sleep_log.exists() else "")
        self.assertFalse(self._writer_events("submit"))


class RejectedFamilyChoiceTests(unittest.TestCase):
    """Ask for the round-three writer after two rejections, with synthetic route answers."""

    MODELS = {"openai": "gpt-6.2-astra", "google": "gemini-4-neon", "anthropic": "claude-fable-5-2",
              "unknown": "mystery-model"}
    REFUSED = {"routed": False, "reason": "no_legal_candidate", "excluded": []}
    CAPPED = dict(REFUSED, excluded=[{"cand": "fixture-writer/model", "reason": "lane_inflight_cap"}])
    SEAT_WAIT = dict(REFUSED, excluded=[
        {"cand": "fixture-writer/model", "reason": "lane_inflight_cap", "legal_with_free_seat": True}])
    OPEN = {"escalation": "escalated", "started": 1_800_000_000.0, "writer_attempt": 1}

    def _choose(self, families, answers, *, omit_first_family=False):
        """Return the chosen family and the flags of each route call; a refusal is what the wait ended with."""
        events, calls, answers = [], [], iter(answers)
        for number, family in enumerate(families, 1):
            row = dict(node="r-impl", attempt=number, fence=number)
            writer = dict(row, family=family, model=self.MODELS[family], effort="high", placement="local")
            submit = dict(writer, type="submit", state="submitted", status="submitted", sample_ref=f"ctx_{number}")
            if omit_first_family and number == 1:
                del submit["family"]
            events += [dict(row, type="claim"), dict(writer, type="route"), submit,
                       dict(row, type="receipt", state="completed", status="completed", exit_code=0,
                            sample_ref=f"ctx_{number}"),
                       dict(row, type="reject", reason="review_rework")]

        def run_json(cmd, env, config_dir, step, status_cmd, *, capacity_wait, wait_lock):
            calls.append((cmd[3:], capacity_wait))
            answer = next(answers)
            if isinstance(answer, dict):
                rework_writer.check_route_failure(cmd, config_dir, answer, answer["reason"])
            return {"decision": {"placement": "local", "family": answer,
                                 "agent": "codex" if "--codex-rewrite" in cmd else "agy"}}

        with tempfile.TemporaryDirectory() as td:
            config_dir = os.path.realpath(td)
            history = ledger.Ledger(config_dir)
            history.append_many(events)
            try:
                decision = rework_writer.writer_decision(
                    {}, ["workro"], "r-impl", None, True, {}, config_dir, [], run_json=run_json,
                    capacity_wait=lambda: 30.0, wait_lock=None, events=history.read_events(), step="route r-impl")
            except rework_writer.StrongerWriterUnavailable as stopped:
                self.stopped = stopped
                return None, calls
        return decision["family"], calls

    @staticmethod
    def _exclude(*families):
        return [flag for family in families for flag in (rework_writer.EXCLUDE_WRITER_FAMILY, family)], 30.0

    def test_google_then_anthropic_takes_a_third_family_before_the_choice_of_today(self):
        codex, both, last = (["--codex-rewrite"], 30.0), self._exclude("google", "anthropic"), self._exclude("anthropic")
        rejected = ("google", "anthropic")
        self.assertEqual(self._choose(rejected, ["openai"]), ("openai", [codex]))
        self.assertEqual(self._choose(rejected, [self.REFUSED, "xai"]), ("xai", [codex, both]))
        self.assertEqual(self._choose(rejected, [self.REFUSED, self.REFUSED, "google"]), ("google", [codex, both, last]))

    def test_a_cap_or_an_unreadable_seat_does_not_lead_to_the_second_choice(self):
        codex, both = (["--codex-rewrite"], 30.0), self._exclude("google", "anthropic")
        for refusal in (self.CAPPED, {"routed": False, "reason": "seats_unreadable", "excluded": []}):
            with self.subTest(reason=refusal["reason"]):
                self.assertEqual(self._choose(("google", "anthropic"), [self.REFUSED, refusal]), (None, [codex, both]))

    def test_openai_rejected_first_goes_to_a_peer(self):
        claude = [flag for family in ("cursor", "google", "openai", "xai")
                  for flag in (rework_writer.EXCLUDE_WRITER_FAMILY, family)], 0
        both, last = self._exclude("openai", "google"), self._exclude("google")
        self.assertEqual(self._choose(("openai", "google"), [self.REFUSED, "xai"]), ("xai", [claude, both]))
        self.assertEqual(self._choose(("openai", "google"), [self.REFUSED, self.REFUSED, "openai"]),
                         ("openai", [claude, both, last]))

    def test_rejected_family_inferred_from_the_first_submitted_model(self):
        for rejected in (("openai", "google"), ("google", "anthropic"), ("anthropic", "openai")):
            with self.subTest(rejected=rejected):
                answers = ["xai"] if rejected[0] == "anthropic" else [self.REFUSED, "xai"]
                family, calls = self._choose(rejected, answers, omit_first_family=True)
                self.assertEqual(family, "xai")
                self.assertEqual(calls[-1], self._exclude(*rejected))
                if "openai" in rejected:
                    self.assertTrue(all("--codex-rewrite" not in flags for flags, _ in calls))

    def _stop(self, families, answers, *, deadline=None, **kwargs):
        """Let the driver stop on the refusal. Return the saved state and what it prints."""
        self.assertIsNone(self._choose(families, answers, **kwargs)[0])
        with tempfile.TemporaryDirectory() as td:
            path, fail = Path(os.path.realpath(td), "review-state.json"), mock.Mock()
            path.write_text(json.dumps(self.OPEN))
            rework_writer.stop_review(path, dict(self.OPEN), self.stopped, "status", fail, deadline)
            fail.assert_called_once_with(mock.ANY, "status", rc=20)
            return json.loads(path.read_text()), fail.call_args.args[0]

    def _assert_open(self, *args, **kwargs):
        state, printed = self._stop(*args, **kwargs)
        self.assertEqual(state, self.OPEN)
        self.assertIn("no_legal_candidate", printed)
        self.assertNotIn("needs_human", printed)

    def _assert_person(self, *args, **kwargs):
        state, printed = self._stop(*args, **kwargs)
        self.assertEqual((state["status"], state["escalation"]), ("needs_human", "needs_human"))
        self.assertIn("stronger_writer_placement", state)
        self.assertTrue(printed.startswith("needs_human: "), printed)

    def test_only_the_last_peer_answer_keeps_the_review_open(self):
        refused, wait = self.REFUSED, self.SEAT_WAIT
        self._assert_open(("anthropic",), [refused, wait])
        self._assert_open(("anthropic",), [wait, wait])
        # The Claude question does not wait, and codex has no legal writer.
        self._assert_open(("google",), [wait, refused, wait])
        # No family is left without a rejection, and the second choice waits for a seat.
        self._assert_open(("google", "anthropic"), [refused, refused, wait])
        self._assert_person(("anthropic",), [wait, refused])
        self._assert_person(("anthropic",), [wait, self.CAPPED])
        self._assert_person(("google",), [wait, wait, refused])

    def test_every_other_peer_failure_stops_for_a_person(self):
        row = self.SEAT_WAIT["excluded"][0]
        answers = {
            "no legal writer": self.REFUSED,
            "cap row alone": self.CAPPED,
            "unreadable seats": dict(self.REFUSED, reason="seats_unreadable"),
            "other reason": dict(self.SEAT_WAIT, reason="all_lanes_failed"),
            "other failure": {"reason": "already_submitted"},
            "field is not true": dict(self.REFUSED, excluded=[dict(row, legal_with_free_seat=1)]),
            "pin": dict(self.REFUSED, excluded=[{"cand": "fixture-writer/model", "reason": "placement_constraint"}]),
            "invalid peer route": "anthropic",
            **{reason: dict(self.REFUSED, excluded=[{"cand": "fixture-writer/model", "reason": reason}, *self.CAPPED["excluded"]])
               for reason in ("local_host_load", "local_disk_low", "local_host_memory", "remote_host_load")},
        }
        for name, answer in answers.items():
            with self.subTest(case=name):
                self._assert_person(("anthropic",), [self.SEAT_WAIT, answer])

    def test_unknown_rejected_writer_stops_for_a_person_with_a_full_seat(self):
        self._assert_person(("unknown",), [self.SEAT_WAIT], omit_first_family=True)

    def test_exhausted_review_clock_stops_for_a_person(self):
        now = accept_policy.time.monotonic()
        for deadline in (now - 1, (now - 1, accept_policy.REWORK_WRITER_EXPIRED)):
            self._assert_person(("anthropic",), [self.REFUSED, self.SEAT_WAIT], deadline=deadline)
        self._assert_open(("anthropic",), [self.REFUSED, self.SEAT_WAIT], deadline=now + 600)

    def _drive_seat_wait(self, budget, *, wall_step=0.0):
        """Wait 30 virtual seconds for the peer seat in the real driver loop, and return the saved state."""
        clock = SimpleNamespace(now=0.0, wall=self.OPEN["started"])
        fake = mock.Mock(wraps=accept_policy.time)
        fake.monotonic.side_effect = lambda: clock.now
        fake.time.side_effect = lambda: clock.wall + clock.now
        fake.sleep.side_effect = lambda seconds: setattr(clock, "now", clock.now + seconds)
        driver = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin" / "workro-run"))
        scope, task = driver["run_task"].__globals__, driver["_task"]
        with tempfile.TemporaryDirectory() as td, mock.patch.object(accept_policy, "time", fake):
            real_td = os.path.realpath(td)
            path = Path(real_td, "review-state.json")
            path.write_text(json.dumps(self.OPEN))

            def work(*_):
                task.review_state_path, task.review_state, task.review_status_cmd = path, dict(self.OPEN), "status"
                task.review_deadline = accept_policy.resume_review(task.review_state, budget)
                clock.wall += wall_step
                scope["run_json"](["workro", "route", "r-impl", rework_writer.EXCLUDE_WRITER_FAMILY, "anthropic"],
                                  {}, real_td, "route r-impl", ["status"], capacity_wait=30.0)

            def refuse(cmd, env):
                return subprocess.CompletedProcess(cmd, 1, json.dumps(self.SEAT_WAIT), "")

            def peer_stop(*args):
                try:
                    work()
                except rework_writer._PeerRouteRefused as peer:
                    raise rework_writer.StrongerWriterUnavailable(str(peer), None, seat_wait=peer.seat_wait) from peer

            with mock.patch.dict(scope, time=fake, sh=refuse, _run_task=peer_stop), \
                    mock.patch("sys.stderr"), self.assertRaises(SystemExit) as end:
                scope["run_task"](None, [])
            self.assertEqual((end.exception.code, clock.now), (20, 30.0))
            return json.loads(path.read_text())

    def test_review_clock_that_ends_in_the_last_pause_stops_for_a_person(self):
        self.assertEqual(self._drive_seat_wait(30.5), self.OPEN)
        for wall_step in (0.0, -1.0):
            with self.subTest(wall_step=wall_step):
                state = self._drive_seat_wait(30.0, wall_step=wall_step)
                self.assertEqual((state["status"], state["escalation"]), ("needs_human", "needs_human"))

    def test_cached_peer_route_and_codex_order_survive_earlier_waiting_messages(self):
        row = dict(node="r-impl", attempt=1, fence=1)
        writer = dict(row, family="google", model=self.MODELS["google"], effort="high", placement="local")
        events = [
            dict(row, type="claim"),
            dict(writer, type="route"),
            dict(writer, type="submit", state="submitted", status="submitted", sample_ref="ctx_1"),
            dict(row, type="receipt", state="completed", status="completed", exit_code=0, sample_ref="ctx_1"),
            dict(row, type="reject", reason="review_rework"),
            dict(node="r-impl", attempt=2, fence=2, type="claim"),
            dict(node="r-impl", attempt=2, fence=2, type="supervisor_message",
                 status="waiting", reason="lane_inflight_cap"),
            dict(node="r-impl", attempt=2, fence=2, type="supervisor_message",
                 status="waiting", reason="lane_inflight_cap:peer_seat_wait"),
        ]
        cached = {"step": "peer", "placement": "local", "family": "anthropic", "attempt": 2, "fence": 2}
        with tempfile.TemporaryDirectory() as td:
            cfg = os.path.realpath(td)
            run_json = mock.Mock(side_effect=AssertionError("cached peer decision must be reused"))
            chosen = rework_writer.writer_decision(
                cached, ["workro"], "r-impl", None, True, {}, cfg, [], run_json=run_json,
                capacity_wait=lambda: 30.0, wait_lock=None, events=events, step="route r-impl",
            )
            self.assertEqual(chosen, cached)

            calls = []

            def respond(cmd, env, config_dir, step, status_cmd, *, capacity_wait, wait_lock):
                calls.append(cmd[3:])
                if "--codex-rewrite" in cmd:
                    return {"decision": {"placement": "local", "family": "openai", "agent": "codex"}}
                rework_writer.check_route_failure(cmd, config_dir, self.REFUSED, self.REFUSED["reason"])

            chosen = rework_writer.writer_decision(
                {}, ["workro"], "r-impl", None, True, {}, cfg, [], run_json=respond,
                capacity_wait=lambda: 30.0, wait_lock=None, events=events, step="route r-impl",
            )
            self.assertEqual(chosen["agent"], "codex")
            self.assertIn(["--codex-rewrite"], calls)

    def test_already_needs_human_review_state_is_not_reopened(self):
        error = rework_writer.StrongerWriterUnavailable("no peer writer available: no_legal_candidate", None, seat_wait=True)
        for name, state in (
            ("writer_stop", {"status": "needs_human", "escalation": "needs_human",
                             "stronger_writer_placement": None, "reason": "previous stop"}),
            ("plain_needs_human", {"status": "needs_human", "escalation": "needs_human",
                                   "reason": "three reviewed revisions exhausted"}),
        ):
            with self.subTest(case=name), tempfile.TemporaryDirectory() as td:
                real_td = os.path.realpath(td)
                path = Path(real_td, "review-state.json")
                path.write_text(json.dumps(state))
                with self.assertRaises(accept_policy.ReviewNeedsHuman):
                    rework_writer.review_deadline(path, dict(state), 3600.0, real_td, "r-impl", None)
                fail = mock.Mock()
                rework_writer.stop_review(path, dict(state), error, "status", fail, accept_policy.time.monotonic() + 600)
                fail.assert_called_once_with(mock.ANY, "status", rc=20)
                self.assertTrue(fail.call_args.args[0].startswith("needs_human: "))
                saved = json.loads(path.read_text())
                self.assertEqual((saved["status"], saved["escalation"]), ("needs_human", "needs_human"))
