"""Review independence across writer rounds, replay, acceptance, and shipping."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from workro.ledger import Ledger
from workro.scheduler import GraphError, Scheduler, generate_review_nodes, validate_graph
from tests import test_cli, test_scheduler, test_ship, test_workro_run


class ReviewRoutingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = os.path.realpath(temporary.name)
        self.history = Ledger(self.state)

    def after_rework(self, risk):
        nodes = generate_review_nodes([test_scheduler.make_node("writer", risk=risk)])
        scheduler = Scheduler(nodes, self.history)
        first = scheduler.claim("writer", now=1)
        test_scheduler.record_bound_completion(self.history, scheduler, "writer", first, now=2,
                                               actual={"family": "google", "model": "gemini-synthetic"})
        self.history.append(dict(type="reject", node="writer", reason="review_rework", status="rework",
                                 attempt=first["attempt"], fence=first["fence"], timestamp=3))
        second = scheduler.claim("writer", now=4)
        self.assertEqual(second["attempt"], 2)
        test_scheduler.record_bound_completion(self.history, scheduler, "writer", second, now=5,
                                               actual={"family": "openai", "model": "gpt-synthetic"})
        return Scheduler(nodes, Ledger(self.state))

    def test_high_excludes_both_writers_and_all_routed_siblings_after_restart(self):
        scheduler = self.after_rework("high")
        reviewers = [("blind_primary", "anthropic", "claude-synthetic"),
                     ("blind_secondary", "xai", "grok-synthetic"), ("security", "cursor", "composer-synthetic")]
        excluded = {"google", "openai"}
        for now, (role, family, model) in enumerate(reviewers, 6):
            node = next(n for n in scheduler.ready(now=now) if n["review_role"] == role)
            self.assertEqual(set(node["exclude_families"]), excluded)
            self.assertIn(family, node["eligible_families"])
            claim = scheduler.claim(node["id"], now=now)
            test_scheduler.record_bound_completion(self.history, scheduler, node["id"], claim, now=now + 0.5,
                                                   actual={"family": family, "model": model})
            excluded.add(family)

    def test_normal_single_review_excludes_every_writer_round(self):
        scheduler = self.after_rework("normal")
        review, = scheduler.ready(now=6)
        self.assertEqual(review["exclude_families"], ["google", "openai"])
        self.assertEqual(set(review["eligible_families"]), {"anthropic", "cursor", "xai"})

    def test_high_graph_with_only_blind_roles_is_incomplete(self):
        nodes = generate_review_nodes([test_scheduler.make_node("writer", risk="high")])
        with self.assertRaises(GraphError) as raised:
            validate_graph([n for n in nodes if n.get("review_role") != "security"])
        self.assertEqual(raised.exception.code, "incomplete_review_topology")

    def test_cli_routes_all_three_legs_away_from_both_writer_rounds(self):
        harness = test_cli.CliTests()
        self.addCleanup(harness.doCleanups)
        harness.setUp()
        self.addCleanup(harness.tearDown)
        roles = ("blind_primary", "blind_secondary", "security")
        harness._plan_review_split(["writer"], [dict(id=role, type="review", review_role=role,
                                                   hard_deps=["writer"]) for role in roles], "high")
        harness._complete_split_node("writer", "google", "gemini-synthetic")
        history = Ledger(os.path.realpath(harness.state))
        history.append(dict(type="reject", node="writer", reason="review_rework", status="rework",
                            attempt=1, fence=harness._claim_fence("writer")))
        harness._claim_split_node("writer")
        common = dict(node="writer", attempt=2, fence=harness._claim_fence("writer"), sample_ref="ctx_second",
                      family="openai", model="gpt-synthetic")
        history.append_many([dict(common, type="submit", status="submitted"),
                             dict(common, type="receipt", status="completed", exit_code=0)])

        config, readings = test_cli.load_cli_config_snapshot(stamp=True)
        routing = config["routing"]
        routing["ratings"].append(dict(routing["ratings"][-1], id="independent", agent="cursor", family="cursor",
                                       group="cursor", model="composer-synthetic", priority=4))
        routing["group_members"]["cursor"] = ["synthetic"]
        config["catalog"] = [dict(model=r["model"], effort=r["effort"], tier="L") for r in routing["ratings"]]
        lanes = config["lanes"]["lanes"]
        lanes.append(dict(lanes[-1], id="independent", agent="cursor", account_lane="cursor"))
        for lane in lanes:
            lane["key"] = "direct"
        readings["accounts"].append(dict(readings["accounts"][-1], account="synthetic", lane="cursor",
                                         group="cursor", family="cursor", windows={"cursor_models": 90}))
        routed = set()
        with patch("workro.cli.load_config", return_value=config), patch("workro.cli.readings.snapshot", return_value=readings):
            for role in roles:
                harness._claim_split_node(role)
                code, rows, error = harness.invoke("route", role)
                self.assertEqual(code, 0, (rows, error))
                family = rows[0]["decision"]["family"]
                self.assertNotIn(family, routed | {"google", "openai"})
                routed.add(family)
        self.assertEqual(routed, {"anthropic", "cursor", "xai"})


class ReviewResumeTests(test_workro_run._WorkroRunRealEndToEndBase, unittest.TestCase):
    def test_two_live_families_stop_then_only_security_runs_on_resume(self):
        branch = "workro/high-impl"
        tip = self._setup_high_risk_stack(branch, security=False)
        config = json.loads(self.orca_state.read_text())
        self.orca_state.write_text(json.dumps(dict(config, decisions=["approve"] * 3)))
        args = ("high", {"FAKE_WAIT_COMMIT": tip, "FAKE_BRANCH": branch}, ["--risk", "high"])
        stopped = self._run_real_driver(*args)
        self.assertNotEqual(stopped.returncode, 0, stopped.stdout)
        self.assertIn("missing_security_review", stopped.stderr)
        history = Ledger(str(self.state_dir))
        before = history.read_events()
        self.assertCountEqual([e["node"] for e in before if e["type"] == "submit"],
                              ["high-impl", "high-rev-blind_primary", "high-rev-blind_secondary"])
        self.assertFalse(any(e["type"] in ("accept", "pr_opened") or e.get("reason") == "review_rework" for e in before))
        reports = [self.state_dir / e["report_path"] for e in before
                   if e["type"] == "receipt" and e["node"].startswith("high-rev-blind_")]
        self.assertEqual(len(reports), 2)
        contents = [path.read_bytes() for path in reports]
        self._add_security_lane()
        resumed = self._run_real_driver(*args)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        tail = history.read_events()[len(before):]
        self.assertEqual([e["node"] for e in tail if e["type"] == "submit"], ["high-rev-security"])
        self.assertFalse(any(e["node"] == "high-impl" for e in tail if e["type"] in ("route", "claim")))
        self.assertEqual([path.read_bytes() for path in reports], contents)
        accepted, = [e for e in tail if e["type"] == "accept" and e["node"] == "high-impl"]
        self.assertEqual(accepted["sha"], tip)
        self.assertEqual(set(accepted["review_families"]), {"anthropic", "xai", "cursor"})
        self.assertCountEqual(accepted["review_nodes"], ["high-rev-blind_primary", "high-rev-blind_secondary", "high-rev-security"])


class ShipReviewTests(unittest.TestCase):
    def setUp(self):
        self.command = test_ship.ShipTest()
        self.addCleanup(self.command.doCleanups)
        self.command.setUp()
        self.task = self.command.task

    def test_missing_security_blocks_ship_with_two_passing_blind_reviews(self):
        self.command.task = self.command.evidence(8, test_ship.HEAD, "high", reviewers=test_ship.REVIEWERS[:2])
        self.command.task["pr"] = self.task["pr"]
        self.command.refuse("missing_security_review", preflight=True)

    def test_failed_security_cannot_be_omitted_from_ship(self):
        security = self.task["verdicts"].pop()
        history = Ledger(self.task["engine_state_dir"])
        receipt = next(e for e in history.read_events() if e.get("report_path") == security)
        history.append(dict(receipt, status="failed", exit_code=1))
        self.command.refuse("insufficient_high_risk_reviews", preflight=True)
