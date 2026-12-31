"""Rework tries OpenAI Codex first and falls back to Claude once before peer exclusion."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests import test_s9_peer_writer as peer
from tests import test_s9_rework_writer_fallback as prior_rework
from tests.test_s9_review_leg_deadline import _VIRTUAL_CLOCK_WRAPPER
from tests._helpers_workro_run import REPO_KEY, _WorkroRunRealEndToEndBase
from workro import accept_policy, rework_writer, route

CLAUDE = peer.CLAUDE
GEMINI = peer.GEMINI
CODEX = "gpt-6.2-astra"
GROK = "grok-4.7"
COMPOSER = "composer-2"
EXCLUDE = rework_writer.EXCLUDE_WRITER_FAMILY
CLAUDE_FLAGS = [flag for family in ("cursor", "deepseek", "google", "openai", "xai") for flag in (EXCLUDE, family)]


def _round_events(node, attempt, fence, family, model, *, effort="high", rejected=True, omit_family=False):
    sample_ref = f"ctx_{node}_{attempt}"
    submit = {
        "type": "submit", "node": node, "status": "submitted", "state": "submitted",
        "attempt": attempt, "fence": fence, "model": model, "effort": effort,
        "sample_ref": sample_ref,
    }
    if not omit_family:
        submit["family"] = family
    rows = [
        {"type": "claim", "node": node, "attempt": attempt, "fence": fence},
        {"type": "route", "node": node, "attempt": attempt, "fence": fence,
         "family": family, "model": model, "effort": effort, "placement": "local"},
        submit,
        {"type": "receipt", "node": node, "attempt": attempt, "fence": fence,
         "status": "completed", "state": "completed", "exit_code": 0, "sample_ref": sample_ref},
    ]
    if rejected:
        rows.append({
            "type": "reject", "node": node, "attempt": attempt, "fence": fence,
            "reason": "review_rework",
        })
    return rows


def _route_decision(family, model, *, agent="agy", placement="local", effort="xhigh", step=None):
    doc = {
        "placement": placement, "agent": agent, "family": family,
        "model": model, "effort": effort, "lane_id": f"lane-{family}",
    }
    if step is not None:
        doc["step"] = step
    return doc


class WriterDecisionClaudeFirstUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg_dir = Path(os.path.realpath(self.tmp.name))
        (self.cfg_dir / "lanes.json").write_text(json.dumps({"lanes": [
            {"id": "fixture-writer", "agent": "agy", "placement": "local", "status": "live"},
            {"id": "fixture-rewrite", "agent": "codex", "placement": "local", "status": "live"},
        ]}))
        (self.cfg_dir / "routing.json").write_text(json.dumps({"ratings": [
            {"task_type": "implement", "agent": "codex", "family": "openai", "model": CODEX},
        ]}))
        (self.cfg_dir / "limits.json").write_text(json.dumps({}))

    def tearDown(self):
        self.tmp.cleanup()

    def _run_decision(self, events, responder, *, decision=None, placement=None, wait_s=30.0):
        calls = []
        sleeps = []

        def fake_run_json(cmd, env, cfg_dir, step, status_cmd, capacity_wait=0, wait_lock=None):
            calls.append({"flags": cmd[3:], "capacity_wait": capacity_wait})
            rc, doc, detail = responder(cmd[3:], capacity_wait)
            if rc != 0:
                excluded = doc.get("excluded") or ()
                if (capacity_wait and doc.get("reason") == "no_legal_candidate"
                        and rework_writer.capacity_exclusion_can_clear(excluded, cfg_dir)):
                    sleeps.append(capacity_wait)
                rework_writer.check_route_failure(cmd, cfg_dir, doc, detail or doc.get("reason", "failed"))
                raise AssertionError(f"unexpected unhandled failure: {doc}")
            return doc

        result = rework_writer.writer_decision(
            decision or {}, ["workro"], "r-impl", placement, True, {}, str(self.cfg_dir), ["workro", "status"],
            run_json=fake_run_json, capacity_wait=lambda: wait_s, wait_lock=None,
            events=events, step="route r-impl",
        )
        return result, calls, sleeps

    def test_a_other_families_refused_route_claude_without_asking_codex(self):
        non_openai = (
            ("google", GEMINI),
            ("xai", GROK),
            ("cursor", COMPOSER),
        )
        codex = _route_decision("openai", CODEX, agent="codex")
        claude = _route_decision("anthropic", CLAUDE, step="peer")
        no_codex = (1, {"routed": False, "reason": "no_legal_candidate", "excluded": []}, "no_legal_candidate")

        for family, model in non_openai:
            events = _round_events("r-impl", 1, 1, family, model)
            with self.subTest(family=family, codex="available"):
                def respond_codex(flags, _wait):
                    self.assertEqual(flags, ["--codex-rewrite"])
                    return 0, {"routed": True, "decision": codex}, ""

                chosen, calls, sleeps = self._run_decision(events, respond_codex)
                self.assertEqual(chosen, codex)
                self.assertEqual(calls, [{"flags": ["--codex-rewrite"], "capacity_wait": 30.0}])
                self.assertEqual(sleeps, [])

            with self.subTest(family=family, codex="unavailable"):
                def respond_claude_fallback(flags, _wait):
                    if flags == ["--codex-rewrite"]:
                        return no_codex
                    self.assertEqual(flags, CLAUDE_FLAGS)
                    return 0, {"routed": True, "decision": claude}, ""

                chosen, calls, sleeps = self._run_decision(events, respond_claude_fallback)
                self.assertEqual(chosen, claude)
                self.assertEqual(calls, [
                    {"flags": ["--codex-rewrite"], "capacity_wait": 30.0},
                    {"flags": CLAUDE_FLAGS, "capacity_wait": 0},
                ])
                self.assertEqual(sleeps, [])

        with self.subTest(family="openai"):
            events = _round_events("r-impl", 1, 1, "openai", CODEX)

            def respond_openai_refused(flags, _wait):
                self.assertEqual(flags, CLAUDE_FLAGS)
                return 0, {"routed": True, "decision": claude}, ""

            chosen, calls, sleeps = self._run_decision(events, respond_openai_refused)
            self.assertEqual(chosen, claude)
            self.assertEqual(calls, [{"flags": CLAUDE_FLAGS, "capacity_wait": 0}])
            self.assertEqual(sleeps, [])

    def test_b_claude_unavailable_falls_back_once_without_pause_keeping_present_waits(self):
        google = _route_decision("google", GEMINI)
        xai = _route_decision("xai", GROK)
        no_codex = (1, {"routed": False, "reason": "no_legal_candidate", "excluded": []}, "no_legal_candidate")
        cases = (
            ("places full", None, (1, {"routed": False, "reason": "no_legal_candidate", "excluded": [
                {"cand": f"fixture-claude/{CLAUDE}", "reason": "lane_inflight_cap"},
            ]}, "no_legal_candidate")),
            ("account used up", None, (1, {"routed": False, "reason": "no_legal_candidate", "excluded": [
                {"cand": f"fixture-claude/{CLAUDE}", "reason": "cooldown"},
            ]}, "no_legal_candidate")),
            ("pin without claude", "lane:fixture-rewrite", (1, {"routed": False, "reason": "no_legal_candidate", "excluded": [
                {"cand": f"fixture-rewrite/{CODEX}", "reason": "excluded_writer_family"},
            ]}, "no_legal_candidate")),
            ("wrong family answer", None, (0, {"routed": True, "decision": google}, "")),
        )
        for name, pin, claude_reply in cases:
            with self.subTest(case=name, refused="google"):
                events = _round_events("r-impl", 1, 1, "google", GEMINI)
                pin_flags = ["--placement", pin] if pin else []
                expected_codex = [*pin_flags, "--codex-rewrite"]
                expected_claude = [*pin_flags, *CLAUDE_FLAGS]
                expected_peer = [*pin_flags, EXCLUDE, "google"]

                def respond(flags, _wait, reply=claude_reply):
                    if flags == expected_codex:
                        return no_codex
                    if flags == expected_claude:
                        return reply
                    self.assertEqual(flags, expected_peer)
                    return 0, {"routed": True, "decision": xai}, ""

                chosen, calls, sleeps = self._run_decision(events, respond, placement=pin, wait_s=45.0)
                self.assertEqual(chosen, xai)
                self.assertEqual(calls, [
                    {"flags": expected_codex, "capacity_wait": 45.0},
                    {"flags": expected_claude, "capacity_wait": 0},
                    {"flags": expected_peer, "capacity_wait": 45.0},
                ])
                self.assertEqual(sleeps, [])

            with self.subTest(case=name, refused="openai"):
                events = _round_events("r-impl", 1, 1, "openai", CODEX)
                pin_flags = ["--placement", pin] if pin else []
                expected_claude = [*pin_flags, *CLAUDE_FLAGS]
                expected_peer = [*pin_flags, EXCLUDE, "openai"]

                def respond_openai(flags, _wait, reply=claude_reply):
                    if flags == expected_claude:
                        return reply
                    self.assertEqual(flags, expected_peer)
                    return 0, {"routed": True, "decision": google}, ""

                chosen, calls, sleeps = self._run_decision(events, respond_openai, placement=pin, wait_s=45.0)
                self.assertEqual(chosen, google)
                self.assertEqual(calls, [
                    {"flags": expected_claude, "capacity_wait": 0},
                    {"flags": expected_peer, "capacity_wait": 45.0},
                ])
                self.assertEqual(sleeps, [])

    def test_c_anthropic_refused_or_previously_submitted_skips_claude_question(self):
        codex = _route_decision("openai", CODEX, agent="codex")
        google = _route_decision("google", GEMINI)
        xai = _route_decision("xai", GROK)
        no_codex = (1, {"routed": False, "reason": "no_legal_candidate", "excluded": []}, "no_legal_candidate")

        with self.subTest(case="anthropic refused in round 1"):
            events = _round_events("r-impl", 1, 1, "anthropic", CLAUDE)
            chosen, calls, _ = self._run_decision(
                events, lambda flags, _w: (0, {"routed": True, "decision": codex}, ""),
            )
            self.assertEqual(chosen, codex)
            self.assertEqual(calls, [{"flags": ["--codex-rewrite"], "capacity_wait": 30.0}])

        with self.subTest(case="google round 1, anthropic round 2, both refused"):
            events = (
                _round_events("r-impl", 1, 1, "google", GEMINI)
                + _round_events("r-impl", 2, 2, "anthropic", CLAUDE)
            )
            chosen, calls, _ = self._run_decision(
                events, lambda flags, _w: (0, {"routed": True, "decision": codex}, ""),
            )
            self.assertEqual(chosen, codex)
            self.assertEqual(calls, [{"flags": ["--codex-rewrite"], "capacity_wait": 30.0}])

        with self.subTest(case="submit without family but known claude model counts as anthropic"):
            events = (
                _round_events("r-impl", 1, 1, "anthropic", CLAUDE, omit_family=True)
                + _round_events("r-impl", 2, 2, "openai", CODEX)
            )
            chosen, calls, _ = self._run_decision(
                events, lambda flags, _w: (0, {"routed": True, "decision": google}, ""),
            )
            self.assertEqual(chosen, google)
            self.assertEqual(calls, [{"flags": [EXCLUDE, "anthropic", EXCLUDE, "openai"], "capacity_wait": 30.0}])

        with self.subTest(case="anthropic already submitted skipped on codex-unavailable fallback"):
            events = (
                _round_events("r-impl", 1, 1, "anthropic", CLAUDE)
                + _round_events("r-impl", 2, 2, "google", GEMINI)
            )

            def respond_skip_claude(flags, _wait):
                if flags == ["--codex-rewrite"]:
                    return no_codex
                self.assertEqual(flags, [EXCLUDE, "anthropic", EXCLUDE, "google"])
                return 0, {"routed": True, "decision": xai}, ""

            chosen, calls, _ = self._run_decision(events, respond_skip_claude)
            self.assertEqual(chosen, xai)
            self.assertEqual(calls, [
                {"flags": ["--codex-rewrite"], "capacity_wait": 30.0},
                {"flags": [EXCLUDE, "anthropic", EXCLUDE, "google"], "capacity_wait": 30.0},
            ])

    def test_d_resume_keeps_recorded_anthropic_and_codex_routes_without_asking(self):
        events = _round_events("r-impl", 1, 1, "google", GEMINI)

        def fail_if_called(flags, _wait):
            raise AssertionError(f"unexpected route call on resume: {flags}")

        recorded_claude = _route_decision("anthropic", CLAUDE, step="peer")
        chosen, calls, _ = self._run_decision(events, fail_if_called, decision=recorded_claude)
        self.assertEqual(chosen, recorded_claude)
        self.assertEqual(calls, [])

        recorded_codex = _route_decision("openai", CODEX, agent="codex")
        chosen, calls, _ = self._run_decision(events, fail_if_called, decision=recorded_codex)
        self.assertEqual(chosen, recorded_codex)
        self.assertEqual(calls, [])

    def test_resume_with_a_recorded_plain_route_uses_the_rework_order(self):
        codex = _route_decision("openai", CODEX, agent="codex")
        claude = _route_decision("anthropic", CLAUDE, step="peer")
        cases = (
            ("google", GEMINI, _route_decision("google", GEMINI), codex, ["--codex-rewrite"], 30.0),
            ("google", GEMINI, _route_decision("anthropic", CLAUDE), codex, ["--codex-rewrite"], 30.0),
            ("google", GEMINI, _route_decision("openai", CODEX), codex, ["--codex-rewrite"], 30.0),
            ("openai", CODEX, codex, claude, CLAUDE_FLAGS, 0),
            ("openai", CODEX, _route_decision("google", GEMINI), claude, CLAUDE_FLAGS, 0),
        )
        for family, model, recorded, expected, flags, wait in cases:
            with self.subTest(refused=family, recorded=(recorded["agent"], recorded["family"])):
                chosen, calls, _ = self._run_decision(
                    _round_events("r-impl", 1, 1, family, model),
                    lambda _flags, _w, reply=expected: (0, {"routed": True, "decision": reply}, ""),
                    decision=recorded,
                )
                self.assertEqual(chosen, expected)
                self.assertEqual(calls, [{"flags": flags, "capacity_wait": wait}])

    def test_e_unknown_refused_family_uses_present_order(self):
        codex = _route_decision("openai", CODEX, agent="codex")
        events = [
            {"type": "claim", "node": "r-impl", "attempt": 1, "fence": 1},
            {"type": "submit", "node": "r-impl", "status": "submitted", "state": "submitted",
             "attempt": 1, "fence": 1, "model": "mystery-model", "effort": "high"},
            {"type": "receipt", "node": "r-impl", "attempt": 1, "fence": 1, "status": "completed"},
            {"type": "reject", "node": "r-impl", "attempt": 1, "fence": 1, "reason": "review_rework"},
        ]
        chosen, calls, _ = self._run_decision(
            events, lambda flags, _w: (0, {"routed": True, "decision": codex}, ""),
        )
        self.assertEqual(chosen, codex)
        self.assertEqual(calls, [{"flags": ["--codex-rewrite"], "capacity_wait": 30.0}])

    def test_f_non_choice_refusal_stops_after_present_first_question(self):
        cases = (
            ("already_submitted", {"routed": False, "reason": "already_submitted"}, "already_submitted"),
            ("unreadable ledger", {}, "ledger unreadable"),
        )
        for family, model, expected_calls in (
            ("google", GEMINI, [{"flags": ["--codex-rewrite"], "capacity_wait": 30.0}]),
            ("openai", CODEX, [
                {"flags": CLAUDE_FLAGS, "capacity_wait": 0},
                {"flags": [EXCLUDE, "openai"], "capacity_wait": 30.0},
            ]),
        ):
            events = _round_events("r-impl", 1, 1, family, model)
            for name, doc, detail in cases:
                with self.subTest(refused=family, refusal=name):
                    calls = []

                    def fake_run_json(cmd, env, cfg_dir, step, status_cmd, capacity_wait=0, wait_lock=None):
                        calls.append({"flags": cmd[3:], "capacity_wait": capacity_wait})
                        rework_writer.check_route_failure(cmd, cfg_dir, doc, detail)
                        raise AssertionError("check_route_failure must raise")

                    with self.assertRaises(accept_policy.ReviewNeedsHuman) as ctx:
                        rework_writer.writer_decision(
                            {}, ["workro"], "r-impl", None, True, {}, str(self.cfg_dir), ["workro", "status"],
                            run_json=fake_run_json, capacity_wait=lambda: 30.0, wait_lock=None,
                            events=events, step="route r-impl",
                        )
                    if family == "google":
                        self.assertNotIsInstance(ctx.exception, rework_writer.StrongerWriterUnavailable)
                    self.assertIn(detail, str(ctx.exception))
                    self.assertEqual(calls, expected_calls)

    def test_g_seats_unreadable_on_claude_question_falls_through_to_present_order(self):
        google = _route_decision("google", GEMINI)
        xai = _route_decision("xai", GROK)
        no_codex = (1, {"routed": False, "reason": "no_legal_candidate", "excluded": []}, "no_legal_candidate")
        reply = (1, {"routed": False, "reason": "seats_unreadable"}, "seats_unreadable")

        with self.subTest(refused="google"):
            events = _round_events("r-impl", 1, 1, "google", GEMINI)

            def respond_google(flags, _wait):
                if flags == ["--codex-rewrite"]:
                    return no_codex
                if flags == CLAUDE_FLAGS:
                    return reply
                self.assertEqual(flags, [EXCLUDE, "google"])
                return 0, {"routed": True, "decision": xai}, ""

            chosen, calls, sleeps = self._run_decision(events, respond_google, wait_s=45.0)
            self.assertEqual(chosen, xai)
            self.assertEqual(calls, [
                {"flags": ["--codex-rewrite"], "capacity_wait": 45.0},
                {"flags": CLAUDE_FLAGS, "capacity_wait": 0},
                {"flags": [EXCLUDE, "google"], "capacity_wait": 45.0},
            ])
            self.assertEqual(sleeps, [])

        with self.subTest(refused="openai"):
            events = _round_events("r-impl", 1, 1, "openai", CODEX)

            def respond_openai(flags, _wait):
                if flags == CLAUDE_FLAGS:
                    return reply
                self.assertEqual(flags, [EXCLUDE, "openai"])
                return 0, {"routed": True, "decision": google}, ""

            chosen, calls, sleeps = self._run_decision(events, respond_openai, wait_s=45.0)
            self.assertEqual(chosen, google)
            self.assertEqual(calls, [
                {"flags": CLAUDE_FLAGS, "capacity_wait": 0},
                {"flags": [EXCLUDE, "openai"], "capacity_wait": 45.0},
            ])
            self.assertEqual(sleeps, [])


class ReworkClaudeFirstEndToEndTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    WRITER = prior_rework.ReworkWriterFallbackTests.WRITER
    REWRITE = prior_rework.ReworkWriterFallbackTests.REWRITE
    _configure_rework = prior_rework.ReworkWriterFallbackTests._configure_rework
    _run_rework = prior_rework.ReworkWriterFallbackTests._run_rework
    _writer_events = prior_rework.ReworkWriterFallbackTests._writer_events
    install_cli_logger = peer.PeerReworkTests.install_cli_logger
    route_calls = peer.PeerReworkTests.route_calls

    def setUp(self):
        super().setUp()
        self.install_cli_logger()

    def _configure_with_claude_writer(self, *, blocks=1, first_writer="google",
                                      claude_cap=None, claude_exhausted=False,
                                      codex_available=True):
        self._configure_rework(blocks=blocks)
        routing_path = self.cfg_dir / "routing.json"
        lanes_path = self.cfg_dir / "lanes.json"
        routing = peer.read_json(routing_path)
        lanes = peer.read_json(lanes_path)
        codex_rating, google_rating, claude_review = routing["ratings"]
        writer_lane = next(lane for lane in lanes["lanes"] if lane["id"] == self.WRITER.split(":")[1])
        codex_lane = next(lane for lane in lanes["lanes"] if lane["id"] == self.REWRITE.split(":")[1])
        audit = next(lane for lane in lanes["lanes"] if lane["agent"] == "claude" and lane["status"] == "live")

        claude_impl = dict(
            claude_review, id="impl-anthropic", task_type="implement", agent="agy",
            effort="xhigh", source=f"catalog/model-info.json#{CLAUDE}/xhigh", priority=3,
        )
        if first_writer == "openai":
            codex_rating["priority"] = 0
            google_rating["priority"] = 2
        elif first_writer == "google":
            google_rating["priority"] = 1
            codex_rating["priority"] = 2
        elif first_writer == "anthropic":
            claude_impl["priority"] = 0
            google_rating["priority"] = 1
            codex_rating["priority"] = 2

        ratings = [
            google_rating,
            claude_impl,
            claude_review,
            dict(google_rating, task_type="review", id="rev-google", priority=0),
        ]
        if codex_available:
            ratings.insert(0, codex_rating)
        else:
            lanes["lanes"].remove(codex_lane)
        routing["ratings"] = ratings
        lanes["lanes"].append(dict(writer_lane, id="fixture-claude", agent="agy", account_lane="claude", priority=3))
        lanes["lanes"].append(dict(audit, id="local-google", agent="agy", orca_agent="antigravity",
                                   account_lane="agy", priority=2))
        peer.write_json(routing_path, routing)
        peer.write_json(lanes_path, lanes)

        if claude_cap is not None:
            limits_path = self.cfg_dir / "limits.json"
            limits = peer.read_json(limits_path)
            limits[route.LANE_INFLIGHT_CAP_KEY] = {"value": {"fixture-claude": claude_cap}}
            peer.write_json(limits_path, limits)
        if claude_exhausted:
            text = self.cap_script.read_text()
            self.cap_script.write_text(text.replace("80%", "0%").replace("可用", "耗尽", 1))

    def test_e2e_a_google_refused_routes_claude_as_peer_with_min_tier(self):
        with self.subTest(case="codex available routes openai first"):
            self._configure_with_claude_writer(blocks=1, first_writer="google")
            proc = self._run_rework()
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual([call["args"][2:] for call in self.route_calls("r-impl")], [[], ["--codex-rewrite"]])
            self.assertEqual([(row["attempt"], row["family"]) for row in self._writer_events("submit")],
                             [(1, "google"), (2, "openai")])

        with self.subTest(case="codex unavailable falls back to claude peer with min_tier"):
            self.doCleanups()
            self.setUp()
            self._configure_with_claude_writer(blocks=1, first_writer="google", codex_available=False)
            proc = self._run_rework()
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual([call["args"][2:] for call in self.route_calls("r-impl")],
                             [[], ["--codex-rewrite"], CLAUDE_FLAGS])
            self.assertEqual([(row["attempt"], row["family"]) for row in self._writer_events("submit")],
                             [(1, "google"), (2, "anthropic")])
            route_rows = self._writer_events("route")
            self.assertTrue((route_rows[0].get("state") or "").startswith("writer_min_tier:"))
            peer_row = route_rows[-1]
            self.assertEqual(peer_row["step"], "peer")
            self.assertEqual(peer_row["rejected_writer"], {"family": "google", "model": GEMINI, "effort": "high"})
            self.assertEqual(peer_row["chosen_writer"], {"family": "anthropic", "model": CLAUDE, "effort": "xhigh"})

    def test_e2e_b_claude_lane_full_has_no_pause_and_falls_back_to_codex(self):
        with self.subTest(case="codex available chosen directly without probing claude"):
            self._configure_with_claude_writer(blocks=1, first_writer="google", claude_cap=0)
            sleep_log = self.tmp / "sleeps-codex.jsonl"
            proc = subprocess.run(
                [sys.executable, "-B", "-c", _VIRTUAL_CLOCK_WRAPPER, str(self.driver), str(sleep_log),
                 "--task-file", str(self.task_file), "--repo", REPO_KEY, "--allowed-file", "note.txt",
                 "--verify", "true", "--data-level", "normal", "--title", "Synthetic update",
                 "--state-dir", str(self.state_dir), "--run-id", "r",
                 "--poll-interval", "0.05", "--timeout", "60"],
                env=dict(self._e2e_env(), FAKE_WAIT_COMMIT=self.first_tip),
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual([call["args"][2:] for call in self.route_calls("r-impl")],
                             [[], ["--codex-rewrite"]])
            sleeps = ([json.loads(line) for line in sleep_log.read_text().splitlines() if line.strip()]
                      if sleep_log.exists() else [])
            self.assertFalse(any(row["step"] >= 0.25 for row in sleeps), sleeps)
            self.assertEqual([(row["attempt"], row["family"]) for row in self._writer_events("submit")],
                             [(1, "google"), (2, "openai")])

        with self.subTest(case="openai refused with claude lane full has no pause and falls back to peer"):
            self.doCleanups()
            self.setUp()
            self._configure_with_claude_writer(blocks=1, first_writer="openai", claude_cap=0)
            sleep_log = self.tmp / "sleeps-peer.jsonl"
            proc = subprocess.run(
                [sys.executable, "-B", "-c", _VIRTUAL_CLOCK_WRAPPER, str(self.driver), str(sleep_log),
                 "--task-file", str(self.task_file), "--repo", REPO_KEY, "--allowed-file", "note.txt",
                 "--verify", "true", "--data-level", "normal", "--title", "Synthetic update",
                 "--state-dir", str(self.state_dir), "--run-id", "r",
                 "--poll-interval", "0.05", "--timeout", "60"],
                env=dict(self._e2e_env(), FAKE_WAIT_COMMIT=self.first_tip),
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual([call["args"][2:] for call in self.route_calls("r-impl")],
                             [[], CLAUDE_FLAGS, [EXCLUDE, "openai"]])
            sleeps = ([json.loads(line) for line in sleep_log.read_text().splitlines() if line.strip()]
                      if sleep_log.exists() else [])
            self.assertFalse(any(row["step"] >= 0.25 for row in sleeps), sleeps)
            self.assertEqual([(row["attempt"], row["family"]) for row in self._writer_events("submit")],
                             [(1, "openai"), (2, "google")])

    def test_e2e_c_google_then_anthropic_refused_skips_claude_in_round_three(self):
        with self.subTest(case="google then openai falls back to anthropic in round three"):
            self._configure_with_claude_writer(blocks=2, first_writer="google")
            proc = self._run_rework()
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual([call["args"][2:] for call in self.route_calls("r-impl")],
                             [[], ["--codex-rewrite"], CLAUDE_FLAGS])
            self.assertEqual([(row["attempt"], row["family"]) for row in self._writer_events("submit")],
                             [(1, "google"), (2, "openai"), (3, "anthropic")])

        with self.subTest(case="anthropic then openai skips claude in round three"):
            self.doCleanups()
            self.setUp()
            self._configure_with_claude_writer(blocks=2, first_writer="anthropic")
            proc = self._run_rework()
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual([call["args"][2:] for call in self.route_calls("r-impl")],
                             [[], ["--codex-rewrite"], [EXCLUDE, "anthropic", EXCLUDE, "openai"]])
            self.assertEqual([(row["attempt"], row["family"]) for row in self._writer_events("submit")],
                             [(1, "anthropic"), (2, "openai"), (3, "google")])

    def _stop_after_plain_route_in_round_two(self):
        """Replace the first rework route with a recorded plain route, then kill the driver."""
        entry = self.driver.with_name("workro")
        logger = entry.read_text()
        shebang, body = logger.split("\n", 1)
        entry.write_text(f"""{shebang}
import os, signal, subprocess, sys
if sys.argv[3] == "route" and sys.argv[4] == "r-impl" and len(sys.argv) > 5:
    subprocess.run([sys.executable, "-B", "-m", "workro", *sys.argv[1:5]], check=True, stdout=subprocess.DEVNULL)
    os.kill(os.getppid(), signal.SIGKILL)
    raise SystemExit(1)
{body}""")
        killed = self._run_rework()
        entry.write_text(logger)
        self.assertEqual(killed.returncode, -signal.SIGKILL, killed.stderr)

    def test_e2e_resume_after_a_plain_route_keeps_the_rework_order(self):
        for first, plain, flags, second in (
            ("google", ("agy", "google"), ["--codex-rewrite"], "openai"),
            ("openai", ("codex", "openai"), CLAUDE_FLAGS, "anthropic"),
        ):
            with self.subTest(first=first):
                self.doCleanups()
                self.setUp()
                self._configure_with_claude_writer(blocks=1, first_writer=first)
                self._stop_after_plain_route_in_round_two()
                recorded = self._writer_events("route")[-1]
                self.assertEqual((recorded["attempt"], recorded["agent"], recorded["family"], recorded.get("step")),
                                 (2, *plain, None))
                resumed = self._run_rework()
                self.assertEqual(resumed.returncode, 0, resumed.stderr)
                self.assertEqual([call["args"][2:] for call in self.route_calls("r-impl")], [[], flags])
                self.assertEqual([(row["attempt"], row["family"]) for row in self._writer_events("submit")],
                                 [(1, first), (2, second)])


if __name__ == "__main__":
    unittest.main()
