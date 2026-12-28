"""Rework asks once for Claude before the present order when Claude has written nothing."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests import test_s9_peer_writer as peer
from tests import test_s9_rework_writer_fallback as prior_rework
from tests.test_s9_review_leg_deadline import _VIRTUAL_CLOCK_WRAPPER
from tests.test_workro_run import REPO_KEY, _WorkroRunRealEndToEndBase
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
        self.cfg_dir = Path(self.tmp.name)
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
        cases = (
            ("google", GEMINI),
            ("xai", GROK),
            ("cursor", COMPOSER),
            ("openai", CODEX),
        )
        claude = _route_decision("anthropic", CLAUDE, step="peer")
        for family, model in cases:
            with self.subTest(family=family):
                events = _round_events("r-impl", 1, 1, family, model)

                def respond(flags, _wait):
                    self.assertEqual(flags, CLAUDE_FLAGS)
                    return 0, {"routed": True, "decision": claude}, ""

                chosen, calls, sleeps = self._run_decision(events, respond)
                self.assertEqual(chosen, claude)
                self.assertEqual(calls, [{"flags": CLAUDE_FLAGS, "capacity_wait": 0}])
                self.assertEqual(sleeps, [])

    def test_b_claude_unavailable_falls_back_once_without_pause_keeping_present_waits(self):
        codex = _route_decision("openai", CODEX, agent="codex")
        google = _route_decision("google", GEMINI)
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
                expected_claude = [*pin_flags, *CLAUDE_FLAGS]
                expected_codex = [*pin_flags, "--codex-rewrite"]

                def respond(flags, _wait, reply=claude_reply):
                    if flags == expected_claude:
                        return reply
                    self.assertEqual(flags, expected_codex)
                    return 0, {"routed": True, "decision": codex}, ""

                chosen, calls, sleeps = self._run_decision(events, respond, placement=pin, wait_s=45.0)
                self.assertEqual(chosen, codex)
                self.assertEqual(calls, [
                    {"flags": expected_claude, "capacity_wait": 0},
                    {"flags": expected_codex, "capacity_wait": 45.0},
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
        for family, model, present_first in (
            ("google", GEMINI, ["--codex-rewrite"]),
            ("openai", CODEX, [EXCLUDE, "openai"]),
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
                    self.assertEqual(calls, [
                        {"flags": CLAUDE_FLAGS, "capacity_wait": 0},
                        {"flags": present_first, "capacity_wait": 30.0},
                    ])

    def test_g_seats_unreadable_on_claude_question_falls_through_to_present_order(self):
        codex = _route_decision("openai", CODEX, agent="codex")
        google = _route_decision("google", GEMINI)
        reply = (1, {"routed": False, "reason": "seats_unreadable"}, "seats_unreadable")
        for family, model, present_first, expected in (
            ("google", GEMINI, ["--codex-rewrite"], codex),
            ("openai", CODEX, [EXCLUDE, "openai"], google),
        ):
            with self.subTest(refused=family):
                events = _round_events("r-impl", 1, 1, family, model)

                def respond(flags, _wait, next_flags=present_first, winner=expected):
                    if flags == CLAUDE_FLAGS:
                        return reply
                    self.assertEqual(flags, next_flags)
                    return 0, {"routed": True, "decision": winner}, ""

                chosen, calls, sleeps = self._run_decision(events, respond, wait_s=45.0)
                self.assertEqual(chosen, expected)
                self.assertEqual(calls, [
                    {"flags": CLAUDE_FLAGS, "capacity_wait": 0},
                    {"flags": present_first, "capacity_wait": 45.0},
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
                                      claude_cap=None, claude_exhausted=False):
        self._configure_rework(blocks=blocks)
        routing_path = self.cfg_dir / "routing.json"
        lanes_path = self.cfg_dir / "lanes.json"
        routing = peer.read_json(routing_path)
        lanes = peer.read_json(lanes_path)
        codex_rating, google_rating, claude_review = routing["ratings"]
        writer_lane = next(lane for lane in lanes["lanes"] if lane["id"] == self.WRITER.split(":")[1])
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

        routing["ratings"] = [
            codex_rating,
            google_rating,
            claude_impl,
            claude_review,
            dict(google_rating, task_type="review", id="rev-google", priority=0),
        ]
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
        self._configure_with_claude_writer(blocks=1, first_writer="google")
        proc = self._run_rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([call["args"][2:] for call in self.route_calls("r-impl")], [[], CLAUDE_FLAGS])
        self.assertEqual([(row["attempt"], row["family"]) for row in self._writer_events("submit")],
                         [(1, "google"), (2, "anthropic")])
        route_rows = self._writer_events("route")
        self.assertTrue((route_rows[0].get("state") or "").startswith("writer_min_tier:"))
        peer_row = route_rows[-1]
        self.assertEqual(peer_row["step"], "peer")
        self.assertEqual(peer_row["rejected_writer"], {"family": "google", "model": GEMINI, "effort": "high"})
        self.assertEqual(peer_row["chosen_writer"], {"family": "anthropic", "model": CLAUDE, "effort": "xhigh"})

    def test_e2e_b_claude_lane_full_has_no_pause_and_falls_back_to_codex(self):
        self._configure_with_claude_writer(blocks=1, first_writer="google", claude_cap=0)
        sleep_log = self.tmp / "sleeps.jsonl"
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
                         [[], CLAUDE_FLAGS, ["--codex-rewrite"]])
        sleeps = ([json.loads(line) for line in sleep_log.read_text().splitlines() if line.strip()]
                  if sleep_log.exists() else [])
        self.assertFalse(any(row["step"] >= 0.25 for row in sleeps), sleeps)
        self.assertEqual([(row["attempt"], row["family"]) for row in self._writer_events("submit")],
                         [(1, "google"), (2, "openai")])

    def test_e2e_c_google_then_anthropic_refused_skips_claude_in_round_three(self):
        self._configure_with_claude_writer(blocks=2, first_writer="google")
        proc = self._run_rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([call["args"][2:] for call in self.route_calls("r-impl")],
                         [[], CLAUDE_FLAGS, ["--codex-rewrite"]])
        self.assertEqual([(row["attempt"], row["family"]) for row in self._writer_events("submit")],
                         [(1, "google"), (2, "anthropic"), (3, "openai")])


if __name__ == "__main__":
    unittest.main()
