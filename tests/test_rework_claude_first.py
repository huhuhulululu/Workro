"""After another family's writer is refused, a Claude that wrote nothing is asked first, once and without a wait."""
import json
import sys
import unittest
from unittest.mock import patch

from tests import test_s9_rework_family as family
from tests.test_workro_run import _WorkroRunRealEndToEndBase, _write_exec
from workro import ledger, rework_writer
from workro.types import VALID_FAMILIES

CLAUDE_FLAGS = [flag for name in sorted(VALID_FAMILIES - {"anthropic"}) for flag in (family.EXCLUDE, name)]
CODEX = ["--codex-rewrite"]
CLAUDE_LANE = "claude-writer"
MODELS = {"google": family.GEMINI, "xai": family.GROK, "cursor": "composer-2.5"}


class ClaudeFirstRunTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    Family = family.ReworkFamilyTests
    WRITER, REWRITE = Family.WRITER, Family.REWRITE
    _configure_rework, _run_rework, _writer_events = Family._configure_rework, Family._run_rework, Family._writer_events
    route_calls, route_args, submits = Family.route_calls, Family.route_args, Family.submits
    install_route_logger, configure_family = Family.install_route_logger, Family.configure_family

    def setUp(self):
        super().setUp()
        self.install_route_logger()

    def configure(self, writer="google", *, used_up=False, decisions=("block", "approve")):
        """Round one goes to ``writer``; codex and a Claude that has written nothing stand by."""
        self.configure_family(writer="google", codex=True, decisions=decisions)
        routing_path, lanes_path = self.cfg_dir / "routing.json", self.cfg_dir / "lanes.json"
        routing, lanes = family.read_json(routing_path), family.read_json(lanes_path)
        first = next(row for row in routing["ratings"] if row["id"] == "impl-agy")
        review = next(row for row in routing["ratings"] if row["id"] == "rev-claude")
        cloud = next(row for row in lanes["lanes"] if row["agent"] == "codex")
        routing["ratings"].append(dict(review, id="impl-anthropic", task_type="implement", agent="agy", priority=5,
                                       effort="xhigh", source=f"catalog/model-info.json#{family.CLAUDE}/xhigh"))
        lanes["lanes"].append(dict(cloud, id=CLAUDE_LANE, agent="agy", account_lane="claude"))
        capacity = self.cap_script.read_text()
        if used_up:
            # The Claude account reviews round one and has nothing left once that round is refused.
            line = next(row for row in capacity.splitlines() if row.startswith("printf 'claude "))
            capacity = capacity.replace(line, f"if grep -q review_rework '{self.state_dir}/ledger.jsonl' 2>/dev/null\n"
                                              f"then {line.replace('85%%', '0%%')}\nelse {line}\nfi")
        if writer != "google":
            lane, window = {"xai": ("grok", "7 days"), "cursor": ("cursor", "Cursor Models")}[writer]
            first.update(family=writer, model=MODELS[writer], group=writer,
                         source=f"catalog/model-info.json#{MODELS[writer]}/high")
            routing["groups"][writer], routing["group_members"][writer] = [writer], ["acct-b1"]
            lanes["lanes"].append(dict(cloud, id="first-writer", agent="agy", account_lane=lane))
            capacity += f"printf '{lane}   acct-b1   {window} 85%%                 可用     -                 实测/{lane}\\n'\n"
        self.cap_script.write_text(capacity)
        family.write_json(routing_path, routing)
        family.write_json(lanes_path, lanes)

    def rework(self, *args):
        # A small task admits every family's catalog tier.
        return self._run_rework(*(args or (None,)), "--est-lines", "42")

    def test_a_claude_writes_after_each_other_family(self):
        for index, writer in enumerate(MODELS):
            with self.subTest(writer=writer):
                if index:
                    self.setUp()
                self.configure(writer)
                proc = self.rework()
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.submits(), [(1, writer), (2, "anthropic")])
                self.assertEqual(self.route_args(), [[], CLAUDE_FLAGS])
                row = self._writer_events("route")[-1]
                self.assertEqual((row["step"], row["rejected_writer"]["family"], row["chosen_writer"]),
                                 ("peer", writer, {"family": "anthropic", "model": family.CLAUDE, "effort": "xhigh"}))

    def assert_codex_at_once(self, *args):
        pin = ["--placement", *args] if args else []
        proc = self.rework(*args)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.route_args(), [pin, [*pin, *CLAUDE_FLAGS], [*pin, *CODEX]])
        self.assertEqual(self.submits(), [(1, "google"), (2, "openai")])
        excluded = json.loads(self.route_calls("r-impl")[1]["body"])["excluded"]
        return next(row["reason"] for row in excluded if row["cand"].startswith(f"{CLAUDE_LANE}/{family.CLAUDE}"))

    def test_b_full_claude_places_go_to_codex(self):
        self.configure()
        limits_path = self.cfg_dir / "limits.json"
        limits = family.read_json(limits_path) if limits_path.exists() else {}
        family.write_json(limits_path, {**limits, family.LANE_CAP_KEY: {"value": {CLAUDE_LANE: 0}}})
        self.assertEqual(self.assert_codex_at_once(), "lane_inflight_cap")

    def test_b_used_up_claude_account_goes_to_codex(self):
        self.configure(used_up=True)
        self.assertEqual(self.assert_codex_at_once(), "capacity_exhausted")

    def test_b_pin_without_a_claude_place_goes_to_codex(self):
        self.configure()
        lanes = family.read_json(self.cfg_dir / "lanes.json")
        # The first writer and codex share a placement that Claude's lane is not on.
        by_id = {row["id"]: row for row in lanes["lanes"]}
        shared = by_id[self.REWRITE.split(":")[1]]["placement"]
        by_id[self.WRITER.split(":")[1]]["placement"] = shared
        by_id[CLAUDE_LANE]["placement"] = "remote-a"
        family.write_json(self.cfg_dir / "lanes.json", lanes)
        self.assertEqual(self.assert_codex_at_once(shared), "placement_constraint")

    def test_c_refused_claude_does_not_write_round_three(self):
        self.configure(decisions=("block", "block", "approve"))
        proc = self.rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.route_args(), [[], CLAUDE_FLAGS, CODEX])
        self.assertEqual(self.submits(), [(1, "google"), (2, "anthropic"), (3, "openai")])

    def test_d_resume_keeps_the_recorded_claude_route(self):
        self.configure()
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
        stopped = self.rework()
        self.assertEqual(stopped.returncode, 1, stopped.stderr)
        self.assertIn("synthetic_stop", stopped.stderr)
        self.assertEqual(self.submits(), [(1, "google")])
        recorded = self._writer_events("route")
        resumed = self.rework()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(self.route_args(), [[], CLAUDE_FLAGS])
        self.assertEqual(self._writer_events("route"), recorded)
        self.assertEqual(self.submits(), [(1, "google"), (2, "anthropic")])


class ClaudeFirstDecisionTests(unittest.TestCase):
    ROUTED = {"placement": "cloud", "agent": "agent-a", "family": "anthropic"}
    REWRITE = {"placement": "cloud", "agent": "codex", "family": "openai"}
    REFUSED = [{"type": "submit", "node": "n", "status": "submitted", "family": "google"},
               {"type": "reject", "node": "n", "reason": "review_rework"}]

    def decide(self, *, rejected="google", decision=None, events=REFUSED, stored=None, claude=ROUTED):
        asked = []

        def run_json(cmd, *_args, capacity_wait, **_kwargs):
            flags = cmd[cmd.index("n") + 1:]
            asked.append((flags, capacity_wait))
            return {"decision": claude if flags == CLAUDE_FLAGS else self.REWRITE}

        writer = rejected and {"family": rejected, "model": "m", "effort": "high"}
        base = ["workro"] if stored is None else ["workro", "--state-dir", "synthetic"]
        with patch.object(rework_writer, "_last_rejected_writer", return_value=writer), \
                patch.object(ledger, "Ledger") as history:
            history.return_value.read_events.side_effect = [stored]
            chosen = rework_writer.writer_decision(
                decision or {}, base, "n", None, True, {}, "", [], run_json=run_json,
                capacity_wait=lambda: 9, wait_lock=None, events=events, step="route n")
        return chosen["family"], asked

    def test_claude_is_asked_without_a_wait(self):
        self.assertEqual(self.decide(), ("anthropic", [(CLAUDE_FLAGS, 0)]))

    def test_c_refused_claude_is_followed_by_codex(self):
        events = [dict(self.REFUSED[0], family="anthropic"), self.REFUSED[1]]
        self.assertEqual(self.decide(rejected="anthropic", events=events), ("openai", [(CODEX, 9)]))

    def test_d_recorded_codex_route_is_kept(self):
        self.assertEqual(self.decide(decision=self.REWRITE), ("openai", []))

    def test_e_unknown_refused_writer_goes_to_codex(self):
        self.assertEqual(self.decide(rejected=None), ("openai", [(CODEX, 9)]))

    def test_dispatch_refused_by_a_full_pool_goes_to_codex(self):
        route = {"type": "route", "node": "n", "reason": "routed", "family": "anthropic"}
        full = {"type": "receipt", "node": "n", "state": "before_submit_point",
                "reason": "before_submit_point:pool_cap_reached"}
        self.assertEqual(self.decide(stored=[*self.REFUSED, route, full]), ("openai", [(CODEX, 9)]))
        for stored in ([*self.REFUSED, route], [*self.REFUSED, dict(route, family="openai"), full],
                       ledger.LedgerError("synthetic")):
            with self.subTest(stored=stored):
                self.assertEqual(self.decide(stored=stored), ("anthropic", [(CLAUDE_FLAGS, 0)]))

    def test_another_family_in_the_answer_stops(self):
        with self.assertRaisesRegex(rework_writer.StrongerWriterUnavailable, "invalid peer route"):
            self.decide(claude=dict(self.ROUTED, family="xai"))


if __name__ == "__main__":
    unittest.main()
