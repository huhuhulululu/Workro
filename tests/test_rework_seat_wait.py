"""End-to-end and unit tests for rework writer seat-wait handling."""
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
from unittest.mock import patch

from tests import test_s9_rework_family as family_rework
from tests.test_rework_claude_first import CLAUDE, CLAUDE_FLAGS, CODEX, GEMINI, _round_events
from tests._helpers_workro_run import FAKE_AGY_DISPATCH, REPO_KEY, _WorkroRunRealEndToEndBase, _write_exec
from workro import accept_policy, dispatch, ledger, rework_writer, route, slots

EXCLUDE = rework_writer.EXCLUDE_WRITER_FAMILY
LANE_CAP_KEY = route.LANE_INFLIGHT_CAP_KEY
ROOT = Path(__file__).resolve().parents[1]


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, doc):
    path.write_text(json.dumps(doc), encoding="utf-8")


class ReworkSeatWaitEndToEndTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    WRITER = family_rework.ReworkFamilyTests.WRITER
    REWRITE = family_rework.ReworkFamilyTests.REWRITE
    _configure_rework = family_rework.ReworkFamilyTests._configure_rework
    _run_rework = family_rework.ReworkFamilyTests._run_rework
    _writer_events = family_rework.ReworkFamilyTests._writer_events
    install_route_logger = family_rework.ReworkFamilyTests.install_route_logger
    configure_family = family_rework.ReworkFamilyTests.configure_family
    route_calls = family_rework.ReworkFamilyTests.route_calls
    route_args = family_rework.ReworkFamilyTests.route_args
    submits = family_rework.ReworkFamilyTests.submits

    def setUp(self):
        super().setUp()
        self.install_route_logger()

    def _setup_single_peer_lane(self, *, lane_cap: int = 1):
        """OpenAI round-1 writer rejected; fixture-writer on remote-a is the only legal google peer lane."""
        self.configure_family(writer="openai", codex=False, google=True, decisions=("block", "approve"))
        lanes_path = self.cfg_dir / "lanes.json"
        lanes = _read_json(lanes_path)
        lanes["lanes"] = [lane for lane in lanes["lanes"] if lane["id"] != "local-google"]
        _write_json(lanes_path, lanes)
        limits_path = self.cfg_dir / "limits.json"
        limits = _read_json(limits_path)
        limits["hosts"] = {"host-peer": {"placements": ["remote-a"], "max_total": 4, "max_heavy": 4}}
        limits[LANE_CAP_KEY] = {"value": {"fixture-writer": lane_cap}}
        _write_json(limits_path, limits)

    def _run_short_timeout(self, timeout_s="5"):
        return self._run_rework(None, "--timeout", str(timeout_s), "--poll-interval", "0.05")

    def test_e2e_seat_wait_keeps_review_open_and_resumes_when_seat_frees(self):
        self._setup_single_peer_lane(lane_cap=1)
        review_state_path = self.state_dir / "runs" / "r" / "review-state.json"

        with slots.take("other-run:peer-seat", placement="remote-a", lane="fixture-writer", config_dir=self.cfg_dir):
            first = self._run_short_timeout()
        self.assertEqual(first.returncode, 20, first.stderr)
        self.assertEqual(self.submits(), [(1, "openai")])
        self.assertIn("no_legal_candidate", first.stderr)
        driver_lines = [line for line in first.stderr.splitlines() if line.startswith("workro-run: ")]
        self.assertTrue(driver_lines, first.stderr)
        self.assertFalse(any(line.startswith("workro-run: needs_human:") for line in driver_lines), first.stderr)
        state = _read_json(review_state_path)
        self.assertNotIn("status", state)
        self.assertNotIn("stronger_writer_placement", state)
        self.assertEqual(state["escalation"], "escalated")
        self.assertIn("started", state)

        # With the seat now free, the exact same command resumes round two and succeeds.
        resumed = self._run_short_timeout()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(self.submits(), [(1, "openai"), (2, "google")])
        attempt2_routes = [
            call["args"][2:] for call in self.route_calls("r-impl")
            if EXCLUDE in call["args"] and call["args"][2:] == [EXCLUDE, "openai"]
        ]
        self.assertGreaterEqual(len(attempt2_routes), 2)

    def test_e2e_same_setup_with_cap_zero_saves_needs_human(self):
        self._setup_single_peer_lane(lane_cap=0)
        review_state_path = self.state_dir / "runs" / "r" / "review-state.json"

        proc = self._run_short_timeout()
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertEqual(self.submits(), [(1, "openai")])
        self.assertIn("needs_human:", proc.stderr)
        state = _read_json(review_state_path)
        self.assertEqual((state.get("status"), state.get("escalation")), ("needs_human", "needs_human"))
        self.assertIn("stronger_writer_placement", state)

    def test_e2e_pre_submit_exit_64_on_second_peer_lane_saves_needs_human(self):
        self._setup_single_peer_lane(lane_cap=1)
        lanes_path = self.cfg_dir / "lanes.json"
        lanes = _read_json(lanes_path)
        writer_lane = next(lane for lane in lanes["lanes"] if lane["id"] == "fixture-writer")
        # Second legal google peer lane on agy_cloud (no seat held), whose dispatch exits 64 before submit in round 2.
        lanes["lanes"].append(dict(writer_lane, id="fixture-writer-broken", placement="agy_cloud", priority=5))
        _write_json(lanes_path, lanes)
        # Round two has pushed nothing yet, so exit 64 is proven before submit.
        subprocess.run(
            ["git", "-C", str(self.tmp / "remote.git"), "update-ref", "-d", "refs/heads/workro/r-impl-attempt-2"],
            check=True, capture_output=True, text=True,
        )

        wrapper = self.tmp / "fixture-dispatch.sh"
        _write_exec(wrapper, (
            "#!/bin/sh\n"
            'case "$*" in\n'
            "*attempt-2*) echo 'simulated pre-submit failure' >&2; exit 64 ;;\n"
            "esac\n"
            f'exec {shlex.quote(str(FAKE_AGY_DISPATCH))} "$@"\n'
        ))
        review_state_path = self.state_dir / "runs" / "r" / "review-state.json"

        with slots.take("other-run:peer-seat", placement="remote-a", lane="fixture-writer", config_dir=self.cfg_dir):
            proc = self._run_short_timeout()
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertEqual(self.submits(), [(1, "openai")])
        self.assertIn("needs_human:", proc.stderr)
        state = _read_json(review_state_path)
        self.assertEqual((state.get("status"), state.get("escalation")), ("needs_human", "needs_human"))
        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertTrue(any(
            ev.get("node") == "r-impl" and ev.get("attempt") == 2 and ev.get("type") == "receipt"
            and ev.get("state") == "before_submit_point"
            for ev in events
        ))
        self.assertTrue(any(
            ev.get("node") == "r-impl" and ev.get("attempt") == 2 and ev.get("type") == "dispatch_failed"
            and ev.get("lane") == "fixture-writer-broken"
            for ev in events
        ))
        last_peer = json.loads(self.route_calls("r-impl")[-1]["body"])
        self.assertEqual(last_peer["reason"], "no_legal_candidate")
        self.assertTrue(any(row.get("reason") == "lane_inflight_cap" for row in last_peer["excluded"]), last_peer)
        self.assertFalse(any(row.get("legal_with_free_seat") is True for row in last_peer["excluded"]), last_peer)


class ReworkSeatWaitUnitTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self._td.name))
        self.cfg_dir = self.tmp / "cfg"
        self.cfg_dir.mkdir(mode=0o700)
        _write_json(self.cfg_dir / "lanes.json", {"lanes": [
            {"id": "lane-peer", "agent": "agy", "placement": "local", "status": "live"},
            {"id": "lane-codex", "agent": "codex", "placement": "local", "status": "live"},
        ]})
        _write_json(self.cfg_dir / "routing.json", {"ratings": [
            {"task_type": "implement", "agent": "codex", "family": "openai", "model": CODEX},
        ]})
        _write_json(self.cfg_dir / "limits.json", {
            "freshness_s": {"value": 600, "source": "synthetic"},
            "local_workers": {"value": [1, 4], "source": "synthetic"},
            "plane_caps": {"value": {"cloud": 4, "remote": 4, "vm": 1, "local": 4}},
            "max_inflight_dispatches": {"value": 8, "source": "synthetic"},
            LANE_CAP_KEY: {"value": {"lane-peer": 1}},
        })

    def tearDown(self):
        self._td.cleanup()

    def _prove_with_events(self, events, *, attempt=2, fence=2):
        node = {"id": "r-impl", "type": "implement"}
        cfg = {
            "lanes": _read_json(self.cfg_dir / "lanes.json"),
            "limits": _read_json(self.cfg_dir / "limits.json"),
        }

        def fake_router(_node, _cfg, _snap, _now, *, inflight_by_lane, excluded_lanes, **_kw):
            if not inflight_by_lane and "lane-peer" not in excluded_lanes:
                return {"placement": "local", "lane_id": "lane-peer", "model": GEMINI, "excluded": []}
            return {
                "placement": None, "reason": "no_legal_candidate",
                "excluded": [{"cand": f"lane-peer/{GEMINI}", "reason": "lane_inflight_cap"}],
            }

        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.cfg_dir)}), \
                slots.take("other-run:seat", placement="local", lane="lane-peer", config_dir=self.cfg_dir):
            return dispatch.route_after_dispatch_failures(
                fake_router, node, cfg, {}, "2026-12-17T12:00:00Z",
                events=events, fence=fence, attempt=attempt,
            )

    def _has_legal_free_seat(self, doc):
        return any(row.get("legal_with_free_seat") is True for row in doc.get("excluded") or ())

    def test_before_submit_facts_control_legal_with_free_seat(self):
        claim = {"type": "claim", "node": "r-impl", "attempt": 2, "fence": 2, "status": "claimed"}
        # Baseline: no pre-submit failure -> legal_with_free_seat is True.
        self.assertTrue(self._has_legal_free_seat(self._prove_with_events([claim])))

        # Only receipt (with fence, and without fence) and no dispatch_failed -> no seat wait.
        for receipt in (
            {"type": "receipt", "node": "r-impl", "attempt": 2, "fence": 2,
             "state": "before_submit_point", "status": "submit_not_started", "reason": "remote_dispatch_usage"},
            {"type": "receipt", "node": "r-impl", "attempt": 2,
             "state": "before_submit_point", "status": "submit_not_started", "reason": "remote_dispatch_usage"},
        ):
            with self.subTest(case="receipt_only", fence=receipt.get("fence")):
                self.assertFalse(self._has_legal_free_seat(self._prove_with_events([claim, receipt])))

        # Only dispatch_failed (with fence and without fence) -> no seat wait.
        for failed in (
            {"type": "dispatch_failed", "status": "pre_submit_failure", "node": "r-impl",
             "attempt": 2, "fence": 2, "lane": "other-lane"},
            {"type": "dispatch_failed", "status": "pre_submit_failure", "node": "r-impl",
             "attempt": 2, "lane": "other-lane"},
        ):
            with self.subTest(case="dispatch_failed_only", fence=failed.get("fence")):
                self.assertFalse(self._has_legal_free_seat(self._prove_with_events([claim, failed])))

        # Retryable backpressure receipt still gives a seat wait.
        backpressure = {
            "type": "receipt", "node": "r-impl", "attempt": 2, "fence": 2,
            "state": "before_submit_point", "status": "backpressure", "reason": "pool_cap_reached",
        }
        self.assertTrue(self._has_legal_free_seat(self._prove_with_events([claim, backpressure])))

        # Receipt or dispatch_failed of an earlier attempt or another fence still gives a seat wait.
        for label, old_event in (
            ("earlier_attempt_receipt", {"type": "receipt", "node": "r-impl", "attempt": 1, "fence": 1,
                                         "state": "before_submit_point", "status": "submit_not_started", "reason": "err"}),
            ("earlier_attempt_dispatch_failed", {"type": "dispatch_failed", "status": "pre_submit_failure",
                                                 "node": "r-impl", "attempt": 1, "fence": 1, "lane": "other-lane"}),
            ("other_fence_receipt", {"type": "receipt", "node": "r-impl", "attempt": 2, "fence": 1,
                                     "state": "before_submit_point", "status": "submit_not_started", "reason": "err"}),
            ("other_fence_dispatch_failed", {"type": "dispatch_failed", "status": "pre_submit_failure",
                                             "node": "r-impl", "attempt": 2, "fence": 1, "lane": "other-lane"}),
        ):
            with self.subTest(case=label):
                self.assertTrue(self._has_legal_free_seat(self._prove_with_events([old_event, claim])))

    def _run_stop(self, state, error, *, deadline=None, write_initial=True):
        path = self.tmp / "review-state.json"
        if write_initial:
            _write_json(path, state)
        outcome = {}

        def fake_fail(reason, next_cmd=None, rc=1):
            outcome.update(reason=reason, rc=rc)

        rework_writer.stop_review(path, dict(state), error, "workro status", fake_fail, deadline)
        return _read_json(path) if path.exists() else None, outcome

    def test_review_clock_expires_during_last_pause_and_backward_wall_clock(self):
        driver_ns = runpy.run_path(str(ROOT / "bin" / "workro-run"))
        run_json = driver_ns["run_json"]
        task_local = driver_ns["_task"]
        seat_wait_doc = {
            "routed": False, "reason": "no_legal_candidate",
            "excluded": [{"cand": f"lane-peer/{GEMINI}", "reason": "lane_inflight_cap", "legal_with_free_seat": True}],
        }
        for wall_jump in (0.0, -1.0):
            with self.subTest(wall_jump=wall_jump):
                mono = [100.0]
                wall = [1_800_000_000.0 + 24 * 3600 - 2.0]  # 2s left on 24h clock
                state = {"writer_attempt": 1, "escalation": "escalated", "started": 1_800_000_000.0}
                clock_ns = SimpleNamespace(
                    monotonic=lambda: mono[0],
                    time=lambda: wall[0],
                    sleep=lambda dt: (mono.__setitem__(0, mono[0] + dt), wall.__setitem__(0, wall[0] + dt + wall_jump)),
                )
                with patch.object(accept_policy, "time", clock_ns), \
                        patch.dict(run_json.__globals__, time=clock_ns):
                    deadline = accept_policy.resume_review(state, 24 * 3600)
                    task_local.review_deadline = deadline
                    # Confirm wall clock moved back after driver start so wall-clock recomputation would think time remains.
                    invoke = lambda cmd, _env: subprocess.CompletedProcess(cmd, 1, json.dumps(seat_wait_doc), "")
                    cmd = ["workro", "--state-dir", str(self.tmp), "route", "r-impl", EXCLUDE, "openai"]
                    with self.assertRaises(rework_writer._PeerRouteRefused) as raised:
                        run_json(cmd, {}, str(self.cfg_dir), "route r-impl", ["workro", "status"],
                                 capacity_wait=2.0, invoke=invoke)
                    self.assertTrue(raised.exception.seat_wait)
                    if wall_jump < 0:
                        # Wall clock thinks 1s is still left, but monotonic deadline is expired!
                        self.assertLess(wall[0], state["started"] + 24 * 3600)
                    err = rework_writer.StrongerWriterUnavailable(
                        f"{raised.exception} (round 2 rewrite excluding writer family openai)",
                        None, seat_wait=raised.exception.seat_wait,
                    )
                    saved, outcome = self._run_stop(state, err, deadline=deadline)
                task_local.review_deadline = None
                self.assertEqual(outcome["rc"], 20)
                self.assertTrue(outcome["reason"].startswith("needs_human:"), outcome)
                self.assertEqual((saved["status"], saved["escalation"]), ("needs_human", "needs_human"))
                self.assertNotIn("stronger_writer_placement", saved)

    def test_codex_rewrite_seat_wait_without_peer_seat_wait_saves_needs_human(self):
        events = _round_events("r-impl", 1, 1, "anthropic", CLAUDE)
        codex_seat_wait = {
            "routed": False, "reason": "no_legal_candidate",
            "excluded": [{"cand": f"lane-codex/{CODEX}", "reason": "lane_inflight_cap", "legal_with_free_seat": True}],
        }
        for label, peer_doc in (
            ("peer_no_legal_without_proof", {"routed": False, "reason": "no_legal_candidate", "excluded": []}),
            ("peer_seats_unreadable", {"routed": False, "reason": "seats_unreadable", "excluded": []}),
        ):
            with self.subTest(case=label):
                answers = iter([codex_seat_wait, peer_doc])

                def fake_run_json(cmd, _env, cfg_dir, _step, _st, capacity_wait=0, wait_lock=None):
                    doc = next(answers)
                    rework_writer.check_route_failure(cmd, cfg_dir, doc, doc["reason"])
                    raise AssertionError("expected check_route_failure to raise")

                with self.assertRaises(rework_writer.StrongerWriterUnavailable) as raised:
                    rework_writer.writer_decision(
                        {}, ["workro"], "r-impl", None, True, {}, str(self.cfg_dir), ["workro", "status"],
                        run_json=fake_run_json, capacity_wait=lambda: 30.0, wait_lock=None,
                        events=events, step="route r-impl",
                    )
                self.assertFalse(raised.exception.seat_wait)
                saved, outcome = self._run_stop({"writer_attempt": 1, "escalation": "escalated", "started": 1.0}, raised.exception)
                self.assertEqual((saved["status"], saved["escalation"]), ("needs_human", "needs_human"))
                self.assertTrue(outcome["reason"].startswith("needs_human:"))

    def test_claude_first_full_codex_no_writer_peer_seat_wait_on_claude_keeps_open(self):
        events = _round_events("r-impl", 1, 1, "google", GEMINI)
        claude_full = {
            "routed": False, "reason": "no_legal_candidate",
            "excluded": [{"cand": f"lane-claude/{CLAUDE}", "reason": "lane_inflight_cap", "legal_with_free_seat": True}],
        }
        codex_none = {"routed": False, "reason": "no_legal_candidate", "excluded": []}
        calls = []

        def fake_run_json(cmd, _env, cfg_dir, _step, _st, capacity_wait=0, wait_lock=None):
            flags = cmd[3:]
            calls.append((flags, capacity_wait))
            if flags == CLAUDE_FLAGS:
                rework_writer.check_route_failure(cmd, cfg_dir, claude_full, "no_legal_candidate")
            elif flags == ["--codex-rewrite"]:
                rework_writer.check_route_failure(cmd, cfg_dir, codex_none, "no_legal_candidate")
            elif flags == [EXCLUDE, "google"]:
                rework_writer.check_route_failure(cmd, cfg_dir, claude_full, "no_legal_candidate")
            raise AssertionError(f"unexpected call: {flags}")

        with self.assertRaises(rework_writer.StrongerWriterUnavailable) as raised:
            rework_writer.writer_decision(
                {}, ["workro"], "r-impl", None, True, {}, str(self.cfg_dir), ["workro", "status"],
                run_json=fake_run_json, capacity_wait=lambda: 30.0, wait_lock=None,
                events=events, step="route r-impl",
            )
        self.assertEqual(calls, [(["--codex-rewrite"], 30.0), (CLAUDE_FLAGS, 0), ([EXCLUDE, "google"], 30.0)])
        self.assertTrue(raised.exception.seat_wait)
        open_state = {"writer_attempt": 1, "escalation": "escalated", "started": 100.0}
        saved, outcome = self._run_stop(open_state, raised.exception)
        self.assertEqual(saved, open_state)
        self.assertEqual(outcome["rc"], 20)
        self.assertIn("no_legal_candidate", outcome["reason"])
        self.assertFalse(outcome["reason"].startswith("needs_human:"))

    def test_must_still_stop_cases_save_needs_human(self):
        open_state = {"writer_attempt": 1, "escalation": "escalated", "started": 100.0}

        # 1. Placement pin excluding every rewrite writer with no seat wait behind it.
        events = _round_events("r-impl", 1, 1, "anthropic", CLAUDE)
        pin_refusal = {"routed": False, "reason": "no_legal_candidate",
                       "excluded": [{"cand": "lane-peer/model", "reason": "placement_constraint"}]}

        def pin_run(cmd, _env, cfg_dir, _step, _st, capacity_wait=0, wait_lock=None):
            rework_writer.check_route_failure(cmd, cfg_dir, pin_refusal, "no_legal_candidate")

        with self.assertRaises(rework_writer.StrongerWriterUnavailable) as raised:
            rework_writer.writer_decision(
                {}, ["workro"], "r-impl", "lane:lane-peer", True, {}, str(self.cfg_dir), ["workro", "status"],
                run_json=pin_run, capacity_wait=lambda: 30.0, wait_lock=None, events=events, step="route r-impl",
            )
        self.assertFalse(raised.exception.seat_wait)
        saved, _ = self._run_stop(open_state, raised.exception)
        self.assertEqual((saved["status"], saved["escalation"]), ("needs_human", "needs_human"))

        # 2. Unknown rejected writer, even when a seat is full.
        unknown_events = [
            {"type": "claim", "node": "r-impl", "attempt": 1, "fence": 1},
            {"type": "submit", "node": "r-impl", "attempt": 1, "fence": 1, "status": "submitted", "state": "submitted"},
            {"type": "receipt", "node": "r-impl", "attempt": 1, "fence": 1, "status": "completed", "state": "completed"},
            {"type": "reject", "node": "r-impl", "attempt": 1, "fence": 1, "reason": "review_rework"},
        ]
        codex_full = {"routed": False, "reason": "no_legal_candidate",
                      "excluded": [{"cand": f"lane-codex/{CODEX}", "reason": "lane_inflight_cap", "legal_with_free_seat": True}]}

        def unknown_run(cmd, _env, cfg_dir, _step, _st, capacity_wait=0, wait_lock=None):
            rework_writer.check_route_failure(cmd, cfg_dir, codex_full, "no_legal_candidate")

        with self.assertRaises(rework_writer.StrongerWriterUnavailable) as raised:
            rework_writer.writer_decision(
                {}, ["workro"], "r-impl", None, True, {}, str(self.cfg_dir), ["workro", "status"],
                run_json=unknown_run, capacity_wait=lambda: 30.0, wait_lock=None,
                events=unknown_events, step="route r-impl",
            )
        self.assertFalse(raised.exception.seat_wait)
        saved, _ = self._run_stop(open_state, raised.exception)
        self.assertEqual((saved["status"], saved["escalation"]), ("needs_human", "needs_human"))

        # 3. Invalid peer route (returns excluded family).
        def invalid_peer_run(cmd, _env, cfg_dir, _step, _st, capacity_wait=0, wait_lock=None):
            if cmd[3:] == CLAUDE_FLAGS:
                rework_writer.check_route_failure(cmd, cfg_dir, {"routed": False, "reason": "no_legal_candidate", "excluded": []}, "no_legal_candidate")
            return {"decision": {"placement": "local", "family": "openai", "agent": "codex"}}

        with self.assertRaises(rework_writer.StrongerWriterUnavailable) as raised:
            rework_writer.writer_decision(
                {}, ["workro"], "r-impl", None, True, {}, str(self.cfg_dir), ["workro", "status"],
                run_json=invalid_peer_run, capacity_wait=lambda: 30.0, wait_lock=None,
                events=_round_events("r-impl", 1, 1, "openai", CODEX), step="route r-impl",
            )
        self.assertFalse(raised.exception.seat_wait)
        saved, _ = self._run_stop(open_state, raised.exception)
        self.assertEqual((saved["status"], saved["escalation"]), ("needs_human", "needs_human"))

        # 4. Three reviewed revisions used up.
        self.assertEqual(accept_policy.writer_escalation(["openai", "google", "anthropic"], [("rev", "p", "reject: x")]), "needs_human")
        exhausted_state = {"writer_attempt": 3, "escalation": "needs_human"}
        saved, _ = self._run_stop(exhausted_state, accept_policy.ReviewNeedsHuman("three reviewed revisions exhausted"))
        self.assertEqual((saved["status"], saved["escalation"]), ("needs_human", "needs_human"))

        # 5. review-state.json that already holds needs_human is not reopened or repaired.
        already = {"writer_attempt": 1, "status": "needs_human", "escalation": "needs_human", "reason": "prior stop"}
        saved, outcome = self._run_stop(
            already,
            rework_writer.StrongerWriterUnavailable("no peer writer available: no_legal_candidate", None, seat_wait=True),
        )
        self.assertEqual(saved, already)
        self.assertTrue(outcome["reason"].startswith("needs_human:"))
        with self.assertRaises(accept_policy.ReviewNeedsHuman):
            rework_writer.review_deadline(self.tmp / "review-state.json", already, 24 * 3600, str(self.tmp), "r-impl", None)


if __name__ == "__main__":
    unittest.main()
