"""The writer of a repair round: Claude first when it wrote nothing, and no wait on one family alone."""
import json
from pathlib import Path
import runpy
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from tests import test_s9_rework_family as family
from tests.test_workro_run import _WorkroRunRealEndToEndBase, _write_exec
from workro import accept_policy, rework_writer
from workro.types import VALID_FAMILIES


def excluding(*families):
    return [flag for name in families for flag in (family.EXCLUDE, name)]


CLAUDE = excluding(*sorted(VALID_FAMILIES - {"anthropic"}))
CODEX = ["--codex-rewrite"]
LANE = "claude-writer"
MODELS = {"google": family.GEMINI, "xai": family.GROK, "cursor": "composer-2.5"}


class ClaudeFirstRunTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    Family = family.ReworkFamilyTests
    WRITER, REWRITE = Family.WRITER, Family.REWRITE
    _configure_rework, _run_rework, _writer_events = Family._configure_rework, Family._run_rework, Family._writer_events
    route_calls, route_args, submits = Family.route_calls, Family.route_args, Family.submits
    install_route_logger, configure_family = Family.install_route_logger, Family.configure_family

    def configure(self, writer="google", decisions=("block", "approve")):
        """Round one goes to ``writer``; codex and a Claude that has written nothing stand by."""
        self.sleep_log = family.prior_rework.use_virtual_clock(self.driver)
        self.install_route_logger()
        self.configure_family(writer="google", codex=True, decisions=decisions)
        routing, lanes = (family.read_json(self.cfg_dir / name) for name in ("routing.json", "lanes.json"))
        first, review = (next(row for row in routing["ratings"] if row["id"] == name) for name in ("impl-agy", "rev-claude"))
        cloud = next(row for row in lanes["lanes"] if row["agent"] == "codex")
        routing["ratings"].append(dict(review, id="impl-anthropic", task_type="implement", agent="agy", priority=5,
                                       effort="xhigh", source=f"catalog/model-info.json#{family.CLAUDE}/xhigh"))
        lanes["lanes"].append(dict(cloud, id=LANE, agent="agy", account_lane="claude"))
        if writer != "google":
            lane, window = {"xai": ("grok", "7 days"), "cursor": ("cursor", "Cursor Models")}[writer]
            first.update(family=writer, model=MODELS[writer], group=writer,
                         source=f"catalog/model-info.json#{MODELS[writer]}/high")
            routing["groups"][writer], routing["group_members"][writer] = [writer], ["acct-b1"]
            lanes["lanes"].append(dict(cloud, id="first-writer", agent="agy", account_lane=lane))
            with self.cap_script.open("a") as capacity:
                capacity.write(f"printf '{lane}   acct-b1   {window} 85%%                 可用     -                 实测/{lane}\\n'\n")
        family.write_json(self.cfg_dir / "routing.json", routing)
        family.write_json(self.cfg_dir / "lanes.json", lanes)

    def rework(self, pin=None, *args):
        # A small task admits every family's catalog tier.
        return self._run_rework(pin, "--est-lines", "42", *args)

    def assert_claude_follows(self, writer):
        self.configure(writer)
        proc = self.rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.submits(), [(1, writer), (2, "anthropic")])
        self.assertEqual(self.route_args(), [[], CLAUDE])
        row = self._writer_events("route")[-1]
        self.assertEqual((row["step"], row["rejected_writer"]["family"], row["chosen_writer"]),
                         ("peer", writer, {"family": "anthropic", "model": family.CLAUDE, "effort": "xhigh"}))

    def test_a_claude_follows_google(self):
        self.assert_claude_follows("google")

    def test_a_claude_follows_xai(self):
        self.assert_claude_follows("xai")

    def test_a_claude_follows_cursor(self):
        self.assert_claude_follows("cursor")

    def assert_codex_at_once(self, reason, pin=None):
        flags = [] if pin is None else ["--placement", pin]
        proc = self.rework(pin)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.route_args(), [flags, [*flags, *CLAUDE], [*flags, *CODEX]])
        self.assertEqual(self.submits(), [(1, "google"), (2, "openai")])
        if self.sleep_log.exists():
            self.assertNotIn(0.25, [json.loads(line)["step"] for line in self.sleep_log.read_text().splitlines()])
        excluded = json.loads(self.route_calls("r-impl")[1]["body"])["excluded"]
        self.assertIn(reason, [row["reason"] for row in excluded if row["cand"].startswith(f"{LANE}/{family.CLAUDE}")])

    def test_b_full_claude_places_go_to_codex(self):
        self.configure()
        path = self.cfg_dir / "limits.json"
        limits = family.read_json(path) if path.exists() else {}
        family.write_json(path, {**limits, family.LANE_CAP_KEY: {"value": {LANE: 0}}})
        self.assert_codex_at_once("lane_inflight_cap")

    def test_b_used_up_claude_account_goes_to_codex(self):
        self.configure()
        # The Claude account reviews round one and has nothing left once that round is refused.
        capacity = self.cap_script.read_text()
        line = next(row for row in capacity.splitlines() if row.startswith("printf 'claude "))
        self.cap_script.write_text(capacity.replace(
            line, f"if grep -q review_rework '{self.state_dir}/ledger.jsonl' 2>/dev/null\n"
                  f"then {line.replace('85%%', '0%%')}\nelse {line}\nfi"))
        self.assert_codex_at_once("capacity_exhausted")

    def pin_shared_placement(self, claude=None):
        """Put the first writer, codex and optionally Claude on one placement and return it as a pin."""
        lanes = family.read_json(self.cfg_dir / "lanes.json")
        by_id = {row["id"]: row for row in lanes["lanes"]}
        shared = by_id[self.REWRITE.split(":")[1]]["placement"]
        by_id[self.WRITER.split(":")[1]]["placement"], by_id[LANE]["placement"] = shared, claude or shared
        family.write_json(self.cfg_dir / "lanes.json", lanes)
        return shared

    def test_b_pin_without_a_claude_place_goes_to_codex(self):
        self.configure()
        self.assert_codex_at_once("placement_constraint", self.pin_shared_placement("remote-a"))

    def test_c_refused_claude_does_not_write_round_three(self):
        self.configure(decisions=("block", "block", "approve"))
        proc = self.rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.route_args(), [[], CLAUDE, CODEX])
        self.assertEqual(self.submits(), [(1, "google"), (2, "anthropic"), (3, "openai")])

    def assert_resume_keeps_route(self, pin=None):
        driver = self.driver.with_name("workro")
        logged = driver.with_name("workro-logged")
        driver.rename(logged)
        # Stop the first dispatch of round two before it starts.
        _write_exec(driver, f'''#!{sys.executable}
import os, sys
marker = {str(self.tmp / "stopped")!r}
if sys.argv[3:5] == ["dispatch", "r-impl"] and "--model" in sys.argv and not os.path.exists(marker):
    open(marker, "w").close()
    print('{{"reason": "synthetic_stop"}}')
    raise SystemExit(1)
os.execv({str(logged)!r}, [{str(logged)!r}, *sys.argv[1:]])
''')
        stopped = self.rework(pin)
        self.assertIn("synthetic_stop", stopped.stderr)
        self.assertEqual(self.submits(), [(1, "google")])
        recorded, asked = self._writer_events("route"), self.route_args()
        self.assertEqual(asked[-1][-len(CLAUDE):], CLAUDE)
        resumed = self.rework(pin, "--retry-failed")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual((self.route_args(), self._writer_events("route")), (asked, recorded))
        self.assertEqual(self.submits(), [(1, "google"), (2, "anthropic")])

    def test_d_resume_keeps_the_recorded_route(self):
        self.configure()
        self.assert_resume_keeps_route()

    def test_d_resume_with_the_same_pin_keeps_the_recorded_route(self):
        self.configure()
        self.assert_resume_keeps_route(self.pin_shared_placement())

    def test_g_changing_the_pin_after_a_ledger_error_keeps_the_stop(self):
        self.configure()
        pin = self.pin_shared_placement()
        cli = self.driver.with_name("workro")
        logged = cli.with_name("workro-logged")
        cli.rename(logged)
        _write_exec(cli, f'''#!{sys.executable}
import os, sys
if sys.argv[3:5] == ["route", "r-impl"] and {family.EXCLUDE!r} in sys.argv:
    print('{{"error": "corrupt JSONL at line 1"}}')
    raise SystemExit(1)
os.execv({str(logged)!r}, [{str(logged)!r}, *sys.argv[1:]])
''')
        stopped = self.rework()
        self.assertEqual(stopped.returncode, 20, stopped.stderr)
        self.assertIn("corrupt JSONL", stopped.stderr)
        state = family.read_json(self.state_dir / "runs" / "r" / "review-state.json")
        self.assertNotIn("stronger_writer_placement", state)
        self.assertIn("started", state)

        logged.replace(cli)
        asked = self.route_args()
        resumed = self.rework(pin, "--retry-failed")
        self.assertEqual(resumed.returncode, 20, resumed.stderr)
        self.assertEqual(self.route_args(), asked)
        self.assertEqual(self.submits(), [(1, "google")])
        self.assertNotIn("implement_placement_changed", [row.get("reason") for row in self._writer_events("route")])


class WriterTurnTests(unittest.TestCase):
    """writer_decision with the driver's own run_json, a scripted route command and a clock that only pauses move."""
    FULL = {"reason": "no_legal_candidate", "excluded": [{"cand": "lane-a", "reason": "lane_inflight_cap"}]}
    NONE = {"reason": "no_legal_candidate", "excluded": [{"cand": "lane-a", "reason": "below_min_tier"}]}
    DRIVER = str(Path(__file__).resolve().parent.parent / "bin" / "workro-run")

    @staticmethod
    def rounds(*writers, **last):
        """Ledger rows of refused rounds; ``last`` changes the last submit, None drops a field."""
        rows = []
        for number, name in enumerate(writers, 1):
            model = {"anthropic": family.CLAUDE, "openai": "gpt-5.4"}.get(name) or MODELS[name]
            common = {"node": "n", "fence": number, "attempt": number}
            submit = {**common, "type": "submit", "status": "submitted", "state": "submitted", "family": name,
                      "model": model, "effort": "high", "sample_ref": f"d{number}"}
            submit = {key: value for key, value in {**submit, **(last if number == len(writers) else {})}.items()
                      if value is not None}
            rows += [{**common, "type": "claim", "status": "claimed"}, submit,
                     {**common, "type": "receipt", "status": "completed", "state": "completed", "exit_code": 0,
                      "sample_ref": f"d{number}"},
                     {**common, "type": "reject", "reason": "review_rework"}]
        return rows

    def decide(self, events, answer, *, wait=1.0, review_left=None, **options):
        """``answer(flags, pauses)`` is a family to route or a refusal; returns (family, questions, pauses)."""
        clock, asked, pauses, lock = [0.0], [], [], Mock()
        driver = runpy.run_path(self.DRIVER)["run_json"].__globals__

        def sleep(seconds):
            self.assertEqual(lock.release.call_count, lock.acquire.call_count + 1)
            pauses.append(seconds)
            clock[0] += seconds

        def route_command(cmd, _env):
            asked.append(cmd[cmd.index("n") + 1:])
            reply = answer(asked[-1], len(pauses))
            if isinstance(reply, dict):
                return subprocess.CompletedProcess(cmd, 1, json.dumps(reply), "")
            decision = {"placement": "cloud", "agent": "codex" if reply == "openai" else "agy", "family": reply}
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"decision": decision}), "")

        fake = Mock(monotonic=lambda: clock[0], sleep=sleep)
        self.asked, self.pauses = asked, pauses
        with patch.dict(driver, time=fake, sh=route_command), patch.object(accept_policy, "time", fake):
            driver["_task"].review_deadline = review_left
            chosen = rework_writer.writer_decision(
                {}, ["workro"], "n", None, True, {}, "/nonexistent", ["status"], run_json=driver["run_json"],
                capacity_wait=lambda: wait - clock[0], wait_lock=lock, events=events, step="route n", **options)
        return chosen["family"], asked, len(pauses)

    def test_c_and_e_refused_or_unknown_writer_goes_to_codex(self):
        for events in (self.rounds("anthropic"), self.rounds("google", "anthropic"), self.rounds("google", effort=None)):
            with self.subTest(events=events):
                self.assertEqual(self.decide(events, lambda *_: "openai"), ("openai", [CODEX], 0))

    def test_family_of_a_row_without_family_is_that_of_its_model(self):
        events = self.rounds("google", "anthropic", family=None) + self.rounds("google", "google", "xai")[8:]
        self.assertEqual(self.decide(events, lambda *_: "openai"), ("openai", [CODEX], 0))
        self.assertEqual(self.decide(self.rounds("xai", family=None), lambda *_: "anthropic"), ("anthropic", [CLAUDE], 0))

    def test_d_pinned_drive_gets_an_undispatched_matching_route_once(self):
        claim = {"node": "n", "type": "claim", "status": "claimed", "fence": 2, "attempt": 2}
        recorded = {"node": "n", "type": "route", "reason": "routed", "step": "peer", "placement": "cloud",
                    "agent": "agy", "family": "anthropic", "fence": 2, "attempt": 2}
        receipt = {"node": "n", "type": "receipt", "state": "before_submit_point", "fence": 2, "attempt": 2}
        asked_again = {"placement": "cloud", "agent": "agy", "family": "google"}

        def decide(rows, mismatch, capacity_wait):
            with patch.object(rework_writer.route, "check_route_satisfies_constraint", return_value=mismatch), \
                    patch.object(rework_writer.policy, "read_config_object", return_value={}), \
                    patch.object(rework_writer, "_ask_in_turn", return_value=asked_again):
                return rework_writer.writer_decision(
                    {}, ["workro"], "n", "cloud", True, {}, "", [], run_json=None, capacity_wait=capacity_wait,
                    wait_lock=None, events=self.rounds("google") + rows, step="route n")

        def drive():
            return 1.0
        self.assertIs(decide([claim, recorded], None, drive), recorded)
        # The same drive comes back only after its dispatch was refused.
        self.assertIs(decide([claim, recorded], None, drive), asked_again)
        for rows, mismatch in (([claim, recorded], "route_placement_constraint_mismatch"),
                               ([claim, recorded, receipt], None), ([recorded, claim], None)):
            with self.subTest(rows=len(rows), mismatch=mismatch):
                self.assertIs(decide(rows, mismatch, lambda: 1.0), asked_again)

    def test_f_full_codex_gives_the_round_to_google_without_a_pause(self):
        self.assertEqual(self.decide(self.rounds("anthropic"), lambda flags, _: self.FULL if flags == CODEX else "google"),
                         ("google", [CODEX, excluding("anthropic")], 0))

    def test_f_all_full_asks_again_from_the_first_choice(self):
        turn = [CODEX, excluding("anthropic")]
        result = self.decide(self.rounds("anthropic"),
                             lambda flags, pauses: "openai" if pauses == 2 and flags == CODEX else self.FULL)
        self.assertEqual(result, ("openai", [*turn, *turn, CODEX], 2))

    def test_f_claude_is_asked_first_again_when_the_turn_restarts(self):
        turn = [CLAUDE, CODEX, excluding("google")]

        def answer(flags, pauses):
            if flags == CLAUDE:
                return "anthropic" if pauses else self.NONE
            return "openai" if pauses else self.FULL

        self.assertEqual(self.decide(self.rounds("google"), answer), ("anthropic", [*turn, CLAUDE], 1))

    def test_f_one_choice_that_can_clear_is_enough_to_pause(self):
        def answer(flags, pauses):
            return self.NONE if flags != CODEX else "openai" if pauses else self.FULL
        self.assertEqual(self.decide(self.rounds("anthropic"), answer)[::2], ("openai", 1))

    def test_f_refused_openai_writer(self):
        turn = [CLAUDE, excluding("openai")]
        events = self.rounds("openai")
        self.assertEqual(self.decide(events, lambda flags, _: self.FULL if flags == CLAUDE else "google"),
                         ("google", turn, 0))
        self.assertEqual(self.decide(events, lambda flags, pauses: "anthropic" if pauses == 2 else self.FULL),
                         ("anthropic", [*turn, *turn, CLAUDE], 2))
        turn = [excluding("anthropic", "openai"), excluding("openai")]
        self.assertEqual(self.decide(self.rounds("anthropic", "openai"),
                                     lambda flags, _: self.FULL if flags == turn[0] else "anthropic"),
                         ("anthropic", turn, 0))

    def test_f_all_full_ends_with_the_capacity_wait(self):
        with self.assertRaisesRegex(rework_writer.StrongerWriterUnavailable,
                                    "^no stronger writer available: .*lane_inflight_cap.*no peer writer available: .*"
                                    "round 2 rewrite excluding writer family anthropic"):
            self.decide(self.rounds("anthropic"), lambda *_: self.FULL)
        self.assertEqual((len(self.asked), self.pauses), (8, [0.25] * 4))

    def test_f_review_clock_bounds_the_pause(self):
        with self.assertRaisesRegex(accept_policy.ReviewNeedsHuman, "review stop-loss elapsed"):
            self.decide(self.rounds("anthropic"), lambda *_: self.FULL, review_left=0.4)
        self.assertEqual([round(pause, 2) for pause in self.pauses], [0.25, 0.15])

    def test_no_choice_that_can_clear_ends_at_once(self):
        with self.assertRaisesRegex(rework_writer.StrongerWriterUnavailable, "round 2 rewrite excluding writer family google"):
            self.decide(self.rounds("google"), lambda *_: self.NONE)
        self.assertEqual((self.asked, self.pauses), ([CLAUDE, CODEX, excluding("google")], []))

    def test_g_answer_not_about_the_writer_stops(self):
        for reply in ({"reason": "already_submitted", "excluded": []}, {"error": "corrupt JSONL at line 1"}):
            for writer, first in (("google", CLAUDE), ("anthropic", CODEX)):
                with self.subTest(reply=reply, writer=writer):
                    with self.assertRaisesRegex(accept_policy.ReviewNeedsHuman, next(iter(reply.values()))) as raised:
                        self.decide(self.rounds(writer), lambda *_: reply)
                    self.assertIs(type(raised.exception), accept_policy.ReviewNeedsHuman)
                    self.assertEqual((self.asked, self.pauses), ([first], []))


if __name__ == "__main__":
    unittest.main()
