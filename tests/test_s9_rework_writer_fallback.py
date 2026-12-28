"""Exercise the round-three rewrite and capacity wait through bin/workro-run."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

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

    MODELS = {"openai": "gpt-6.2-astra", "google": "gemini-4-neon", "anthropic": "claude-fable-5-2"}
    REFUSED = {"routed": False, "reason": "no_legal_candidate", "excluded": []}
    CAPPED = dict(REFUSED, excluded=[{"cand": "fixture-writer/model", "reason": "lane_inflight_cap"}])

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
            except rework_writer.StrongerWriterUnavailable:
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


class ReworkSeatWaitUnitTests(unittest.TestCase):
    """Decision and stop_review rules for seat waits vs stops that must still ask a person."""

    STARTED = accept_policy.time.time() - 50.0
    MODELS = RejectedFamilyChoiceTests.MODELS
    REFUSED = {"routed": False, "reason": "no_legal_candidate", "excluded": []}
    SEAT_WAIT = {
        "routed": False, "reason": "no_legal_candidate",
        "excluded": [{"cand": "fixture-claude/claude-fable-5-2", "reason": "lane_inflight_cap",
                      "legal_with_free_seat": True}],
    }
    HOST_LOAD = {
        "routed": False, "reason": "no_legal_candidate",
        "excluded": [{"cand": "fixture-claude/claude-fable-5-2", "reason": "local_host_load"}],
    }

    def _events(self, families, *, unknown=False):
        events = []
        for number, family in enumerate(families, 1):
            row = dict(node="r-impl", attempt=number, fence=number)
            writer = dict(row, family=family, model=self.MODELS[family], effort="high", placement="local")
            submit = dict(writer, type="submit", state="submitted", status="submitted", sample_ref=f"ctx_{number}")
            if unknown:
                submit.pop("family")
                submit["model"] = "mystery-model"
            events += [dict(row, type="claim"), dict(writer, type="route"), submit,
                       dict(row, type="receipt", state="completed", status="completed", exit_code=0,
                            sample_ref=f"ctx_{number}"),
                       dict(row, type="reject", reason="review_rework")]
        return events

    def _run_stop(self, families, answers, *, placement=None, unknown=False, initial_state=None):
        calls, it = [], iter(answers)

        def run_json(cmd, env, config_dir, step, status_cmd, *, capacity_wait, wait_lock):
            calls.append((cmd[3:], capacity_wait))
            answer = next(it)
            if isinstance(answer, dict) and answer.get("routed") is False:
                rework_writer.check_route_failure(cmd, config_dir, answer, answer.get("reason", "failed"))
                raise AssertionError(f"unexpected unhandled failure: {answer}")
            return {"decision": answer}

        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            cfg = root / "cfg"
            cfg.mkdir()
            (cfg / "lanes.json").write_text(json.dumps({"lanes": [
                {"id": "fixture-writer", "agent": "agy", "placement": "local", "status": "live"},
                {"id": "fixture-rewrite", "agent": "codex", "placement": "local", "status": "live"},
            ]}))
            (cfg / "routing.json").write_text(json.dumps({"ratings": [
                {"task_type": "implement", "agent": "codex", "family": "openai", "model": self.MODELS["openai"]},
            ]}))
            (cfg / "limits.json").write_text(json.dumps({}))
            history = ledger.Ledger(str(root / "state"))
            history.append_many(self._events(families, unknown=unknown))
            state_path = root / "review-state.json"
            state = dict(initial_state or {"escalation": "escalated", "started": self.STARTED})
            accept_policy.write_json(state_path, state)
            failed = []

            def fake_fail(reason, status_cmd, rc=1):
                failed.append((reason, rc))

            with self.assertRaises(accept_policy.ReviewNeedsHuman) as ctx:
                rework_writer.writer_decision(
                    {}, ["workro"], "r-impl", placement, True, {}, str(cfg), [], run_json=run_json,
                    capacity_wait=lambda: 30.0, wait_lock=None, events=history.read_events(), step="route r-impl",
                )
            rework_writer.stop_review(state_path, dict(state), ctx.exception, "workro status", fake_fail)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(len(failed), 1)
        return saved, failed[0], calls

    def test_claude_first_full_codex_none_peer_seat_wait_keeps_review_open(self):
        saved, (reason, rc), calls = self._run_stop(("google",), [self.SEAT_WAIT, self.REFUSED, self.SEAT_WAIT])
        self.assertEqual(rc, 20)
        self.assertEqual(saved, {"escalation": "escalated", "started": self.STARTED})
        self.assertIn("no_legal_candidate", reason)
        self.assertFalse(reason.startswith("needs_human"), reason)
        self.assertEqual([wait for _, wait in calls], [0, 30.0, 30.0])

    def test_peer_seat_wait_after_the_review_clock_ran_out_saves_needs_human(self):
        now, day = accept_policy.time.time(), 24 * 60 * 60
        for case, clock in (("started", {"started": now - day - 3}),
                            ("spent", {"started": now - 60, "spent": day - 30.0})):
            with self.subTest(case=case):
                saved, (reason, rc), _ = self._run_stop(
                    ("openai",), [self.REFUSED, self.SEAT_WAIT], initial_state={"escalation": "escalated", **clock})
                self.assertEqual(rc, 20)
                self.assertEqual((saved["status"], saved["escalation"], saved["reason"]),
                                 ("needs_human", "needs_human", accept_policy.REVIEW_STOP_LOSS))
                self.assertNotIn("stronger_writer_placement", saved)
                self.assertEqual(reason, f"needs_human: {accept_policy.REVIEW_STOP_LOSS}")

    def test_codex_rewrite_seat_wait_does_not_decide_when_peer_has_none(self):
        cases = (
            ("plain_no_legal", self.REFUSED),
            ("unreadable_seats", {"routed": False, "reason": "seats_unreadable", "excluded": []}),
            ("all_lanes_failed", {"routed": False, "reason": "all_lanes_failed",
                                  "excluded": [{"cand": "a/m", "reason": "lane_inflight_cap", "legal_with_free_seat": True}]}),
            ("non_bool_flag", {"routed": False, "reason": "no_legal_candidate",
                               "excluded": [{"cand": "a/m", "reason": "lane_inflight_cap", "legal_with_free_seat": "true"}]}),
            ("false_flag", {"routed": False, "reason": "no_legal_candidate",
                            "excluded": [{"cand": "a/m", "reason": "lane_inflight_cap", "legal_with_free_seat": False}]}),
            ("host_load", self.HOST_LOAD),
        )
        for name, peer_answer in cases:
            with self.subTest(case=name):
                saved, (reason, rc), _ = self._run_stop(("google",), [self.SEAT_WAIT, self.SEAT_WAIT, peer_answer])
                self.assertEqual(rc, 20)
                self.assertEqual((saved.get("status"), saved.get("escalation")), ("needs_human", "needs_human"))
                self.assertIn("stronger_writer_placement", saved)
                self.assertTrue(reason.startswith("needs_human: "), reason)

    def test_must_still_stop_cases_save_needs_human(self):
        with self.subTest(case="pin_excludes_rewrite"):
            saved, (reason, rc), _ = self._run_stop(
                ("google",), [self.REFUSED, self.REFUSED, self.REFUSED], placement="lane:fixture-writer",
            )
            self.assertEqual((rc, saved.get("status"), saved.get("stronger_writer_placement")),
                             (20, "needs_human", "lane:fixture-writer"))
            self.assertTrue(reason.startswith("needs_human: "), reason)

        with self.subTest(case="unknown_rejected_writer_even_with_codex_seat_wait"):
            saved, (reason, rc), _ = self._run_stop(("google",), [self.SEAT_WAIT], unknown=True)
            self.assertEqual((rc, saved.get("status")), (20, "needs_human"))
            self.assertIn("rejected writer identity unavailable", reason)
            self.assertTrue(reason.startswith("needs_human: "), reason)

        with self.subTest(case="invalid_peer_route_rejected_family"):
            bad_route = {"placement": "local", "family": "google", "agent": "agy"}
            saved, (reason, rc), _ = self._run_stop(("google",), [self.REFUSED, self.REFUSED, bad_route])
            self.assertEqual((rc, saved.get("status")), (20, "needs_human"))
            self.assertIn("invalid peer route", reason)

        with self.subTest(case="invalid_peer_route_missing_placement"):
            saved, (reason, rc), _ = self._run_stop(("google",), [self.REFUSED, self.REFUSED, {"family": "xai"}])
            self.assertEqual((rc, saved.get("status")), (20, "needs_human"))
            self.assertIn("invalid peer route", reason)

        with self.subTest(case="non_last_peer_host_load_does_not_fall_through_and_stops"):
            saved, (reason, rc), calls = self._run_stop(("google", "anthropic"), [self.REFUSED, self.HOST_LOAD])
            self.assertEqual((rc, saved.get("status")), (20, "needs_human"))
            self.assertEqual(len(calls), 2)

        with self.subTest(case="three_revisions_or_clock_stop_and_existing_needs_human_not_reopened"):
            with tempfile.TemporaryDirectory() as td:
                root = Path(os.path.realpath(td))
                state_path = root / "review-state.json"
                for err_msg in ("three reviewed revisions exhausted", accept_policy.REVIEW_STOP_LOSS):
                    initial = {"escalation": "escalated", "started": 50.0}
                    accept_policy.write_json(state_path, initial)
                    failed = []
                    rework_writer.stop_review(state_path, dict(initial), accept_policy.ReviewNeedsHuman(err_msg),
                                              "workro status", lambda r, _s, rc=1: failed.append((r, rc)))
                    saved = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertEqual((saved["status"], saved["escalation"], failed[0][1]), ("needs_human", "needs_human", 20))
                    self.assertTrue(failed[0][0].startswith("needs_human: "))

                for existing in (
                    {"status": "needs_human", "escalation": "needs_human", "reason": "prior stop",
                     "stronger_writer_placement": None},
                    {"status": "needs_human", "escalation": "needs_human", "reason": "prior clock stop"},
                ):
                    accept_policy.write_json(state_path, existing)
                    with self.assertRaises(accept_policy.ReviewNeedsHuman) as replay:
                        rework_writer.review_deadline(state_path, dict(existing), 3600, str(root), "r-impl", None)
                    failed = []
                    rework_writer.stop_review(state_path, dict(existing), replay.exception, "workro status",
                                              lambda r, _s, rc=1: failed.append((r, rc)))
                    self.assertEqual(json.loads(state_path.read_text(encoding="utf-8")), existing)
                    self.assertTrue(failed[0][0].startswith("needs_human: "))
