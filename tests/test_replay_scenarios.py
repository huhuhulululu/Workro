"""Plan §14.2 replay scenarios: handover + readings + expected decision sequences.

Drives route, scheduler, and cli.main. Base snapshots stay in R1.json–S2.json (read-only).
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from tests import config_test_dir
from tests.replay_helpers import load_replay_fixture

from workro import cli
from workro.ledger import Ledger
from workro.redclass import classify_failure
from workro.route import route
from workro.scheduler import Scheduler

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "replay"
VALID_SHA = "a" * 64


def load_json(name: str) -> dict:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def base_replay(name: str) -> dict:
    return copy.deepcopy(load_replay_fixture(name))


def metric_a(result: dict, snapshot: dict, config: dict) -> int:
    """Plan §10.3 Metric A (same rule as tests/test_replay.py)."""
    if not result.get("account"):
        return 0
    accounts = snapshot["accounts"]
    chosen = next(a for a in accounts if a["account"] == result["account"])
    if chosen.get("paid") is not True:
        return 0
    lane = next(l for l in config["lanes"]["lanes"] if l["id"] == result["lane_id"])
    key_allow = snapshot["key_allow"]
    has_sub = any(
        a.get("group") == chosen.get("group")
        and a.get("paid") is False
        and a.get("state") == "enough"
        and any(
            k.get("key") == lane.get("key")
            and k.get("account") == a.get("account")
            and k.get("model") == result["model"]
            and k.get("allowed") is True
            for k in key_allow
        )
        for a in accounts
    )
    return 1 if has_sub else 0


def _make_node(node_id: str, files: list[str], *, feature: str) -> dict:
    return {
        "id": node_id,
        "graph": "g-replay",
        "owned_files": list(files),
        "hard_deps": [],
        "soft_order": [],
        "type": "implement",
        "risk": "normal",
        "stack_depth": 0,
        "mainline": "ml-replay",
        "stages": [{"name": "build", "placement_constraint": "any"}],
        "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
        "size": {"estimate_lines": 50, "budget_lines": 100, "reuses": ["replay-reuse-basis"]},
        "repo": "example/replay-repo",
        "feature": feature,
        "source": {"plan_sha256": VALID_SHA, "approval": "appr-replay"},
    }


def apply_negative_mutate(base: dict, control: dict) -> dict:
    data = copy.deepcopy(base)
    mutate = control.get("mutate")
    if mutate == "exhaust_all_openai_subscriptions":
        for account in data["snapshot"]["accounts"]:
            if account.get("group") == "openai" and account.get("paid") is not True:
                account["state"] = "exhausted"
    elif mutate == "key_vm_allows_only_enough_account":
        for entry in data["snapshot"]["key_allow"]:
            if entry.get("key") == "key-vm":
                entry["allowed"] = entry.get("account") == "acct-a5"
    elif mutate == "writer_not_openai_family":
        family = control.get("writer_family", "google")
        data["node"]["writer"]["actual_family"] = family
    elif mutate == "restore_local_capacity":
        data["snapshot"]["local"] = {
            "active_workers": 0,
            "external_procs": 2,
            "state": "enough",
        }
    else:
        raise ValueError(f"unknown mutate {mutate!r}")
    return data


def assert_route_match(test: unittest.TestCase, result: dict, spec: dict) -> None:
    match = spec.get("match") or {}
    for key, expected in match.items():
        test.assertEqual(result.get(key), expected, msg=f"field {key}")

    forbid = spec.get("forbid") or {}
    for account in forbid.get("accounts") or ():
        test.assertNotEqual(result.get("account"), account)
    for agent in forbid.get("agents") or ():
        test.assertNotEqual(result.get("agent"), agent)

    for placement in spec.get("forbid_placement") or ():
        test.assertNotEqual(result.get("placement"), placement)

    if "excluded_contains" in spec:
        needle = spec["excluded_contains"]
        excluded = result.get("excluded") or []
        test.assertIn(needle, excluded)

    second = result.get("second_reviewer") or {}

    if spec.get("forbid_families"):
        families = {result.get("family")}
        if second:
            families.add(second.get("family"))
        for banned in spec["forbid_families"]:
            test.assertNotIn(banned, families)

    if spec.get("require_distinct_reviewer_families"):
        test.assertIsNotNone(result.get("second_reviewer"))
        test.assertNotEqual(result.get("family"), second.get("family"))

    if "second_reviewer" in spec:
        for key, expected in spec["second_reviewer"].items():
            test.assertEqual(second.get(key), expected)


class ReplayScenarioRouteTests(unittest.TestCase):
    def _run_base_route(self, base_name: str, *, node_key: str | None = None) -> dict:
        base = base_replay(base_name)
        if node_key:
            node = base["nodes"][node_key]
        else:
            node = base["node"]
        return route(node, base["config"], base["snapshot"], base["now"])

    def test_r1_scenario_route_and_metric_a(self):
        spec = load_json("R1_scenario.json")
        base = base_replay(spec["base_fixture"])
        result = route(base["node"], base["config"], base["snapshot"], base["now"])
        for step in spec["expected_sequence"]:
            if step["module"] == "route":
                assert_route_match(self, result, step)
            elif step["module"] == "metric_a":
                self.assertEqual(metric_a(result, base["snapshot"], base["config"]), step["value"])

        neg = apply_negative_mutate(base, spec["negative_control"])
        neg_result = route(neg["node"], neg["config"], neg["snapshot"], neg["now"])
        for key, expected in spec["negative_control"]["expect_route"].items():
            self.assertEqual(neg_result.get(key), expected)

    def test_r2_scenario_route_and_key_exhausted_fallback(self):
        # Review nodes reject non-local vm_pro with review_placement_not_deliverable even when key-vm allows acct-a5.
        spec = load_json("R2_scenario.json")
        base = base_replay(spec["base_fixture"])
        result = route(base["node"], base["config"], base["snapshot"], base["now"])
        assert_route_match(self, result, spec["expected_sequence"][0])
        self.assertIn(
            {"cand": "codex-vm/gpt-5.4", "reason": "review_placement_not_deliverable"},
            result.get("excluded") or [],
        )
        self.assertNotIn(
            {"cand": "codex-vm/gpt-5.4", "reason": "local_only"},
            result.get("excluded") or [],
        )

        neg = apply_negative_mutate(base, spec["negative_control"])
        neg_result = route(neg["node"], neg["config"], neg["snapshot"], neg["now"])
        self.assertEqual(
            (neg_result.get("agent"), neg_result.get("lane_id"), neg_result.get("placement"), neg_result.get("account")),
            ("grok", "grok-local", "local", "acct-b1"),
        )
        self.assertIn(
            {"cand": "codex-vm/gpt-5.4", "reason": "review_placement_not_deliverable"},
            neg_result.get("excluded") or [],
        )

    def test_s1_scenario_high_risk_distinct_non_writer_families(self):
        spec = load_json("S1_scenario.json")
        base = base_replay(spec["base_fixture"])
        result = route(base["node"], base["config"], base["snapshot"], base["now"])
        for step in spec["expected_sequence"]:
            self.assertEqual(step["module"], "route")
            assert_route_match(self, result, step)

        neg = apply_negative_mutate(base, spec["negative_control"])
        neg_result = route(neg["node"], neg["config"], neg["snapshot"], neg["now"])
        for key, expected in spec["negative_control"]["expect_route"].items():
            self.assertEqual(neg_result.get(key), expected)

    def test_s2_scenario_phi_queue_and_review_overflow(self):
        # Review nodes no longer overflow to non-local remote-a; local exhaustion returns backpressure until a local slot frees.
        spec = load_json("S2_scenario.json")
        base = base_replay(spec["base_fixture"])
        phi_step = spec["expected_sequence"][0]
        self.assertEqual(phi_step["module"], "route")
        phi_res = route(base["nodes"][phi_step["node"]], base["config"], base["snapshot"], base["now"])
        assert_route_match(self, phi_res, phi_step)

        rev_res = route(base["nodes"]["non_phi_review"], base["config"], base["snapshot"], base["now"])
        self.assertIsNone(rev_res.get("placement"))
        self.assertEqual(rev_res.get("reason"), "backpressure")
        self.assertIn({"cand": "codex-remote/gpt-5.4", "reason": "review_placement_not_deliverable"}, rev_res.get("excluded") or [])
        self.assertIn({"cand": "codex-local/gpt-5.4/acct-a5", "reason": "local_capacity"}, rev_res.get("excluded") or [])

        neg = apply_negative_mutate(base, spec["negative_control"])
        node = neg["nodes"][spec["negative_control"]["node"]]
        neg_result = route(node, neg["config"], neg["snapshot"], neg["now"])
        for key, expected in spec["negative_control"]["expect_route"].items():
            self.assertEqual(neg_result.get(key), expected)
        rev_restored = route(neg["nodes"]["non_phi_review"], neg["config"], neg["snapshot"], neg["now"])
        self.assertEqual((rev_restored.get("agent"), rev_restored.get("placement"), rev_restored.get("lane_id")), ("codex", "local", "codex-local"))

    def test_route_refuses_without_readings_map(self):
        """Negative: without readings_map, subscription accounts fail closed as capacity_unknown."""
        for base_name, node_key in (
            ("R1", None),
            ("R2", None),
            ("S1", None),
            ("S2", "non_phi_review"),
        ):
            with self.subTest(base=base_name):
                base = base_replay(base_name)
                base["config"].pop("readings_map", None)
                node = base["nodes"][node_key] if node_key else base["node"]
                result = route(node, base["config"], base["snapshot"], base["now"])
                self.assertIsNone(result.get("placement"))
                self.assertIsNone(result.get("agent"))
                self.assertIsNone(result.get("account"))
                self.assertEqual(result.get("reason"), "no_legal_candidate")
                excluded_reasons = {entry.get("reason") for entry in (result.get("excluded") or [])}
                self.assertIn("capacity_unknown", excluded_reasons)

    def _run_readings_gate_negative(self, case_name: str) -> None:
        doc = load_json("readings_gate_negatives.json")
        case = next(entry for entry in doc["cases"] if entry["name"] == case_name)
        base = base_replay(case["base_fixture"])

        # Sanity control: with valid generous windows and state="enough", target account ranks first.
        control = copy.deepcopy(base)
        control_acct = next(
            acct for acct in control["snapshot"]["accounts"] if acct["account"] == case["target_account"]
        )
        control_acct["state"] = "enough"
        control_acct["windows"] = {"5h": 95, "7d": 95}
        control_result = route(control["node"], control["config"], control["snapshot"], control["now"])
        self.assertEqual(control_result.get("account"), case["target_account"])

        mutated = copy.deepcopy(base)
        target_acct = next(
            acct for acct in mutated["snapshot"]["accounts"] if acct["account"] == case["target_account"]
        )
        target_acct.update(copy.deepcopy(case["override"]))
        result = route(mutated["node"], mutated["config"], mutated["snapshot"], mutated["now"])
        for step in case["expected_sequence"]:
            if step["module"] == "route":
                assert_route_match(self, result, step)
            elif step["module"] == "metric_a":
                self.assertEqual(metric_a(result, mutated["snapshot"], mutated["config"]), step["value"])

    def test_readings_gate_excludes_missing_required_window(self):
        """Negative: account lacking a required window is excluded as capacity_unknown even if top-ranked."""
        self._run_readings_gate_negative("missing_required_window")

    def test_readings_gate_excludes_unknown_status_with_generous_windows(self):
        """Negative: account with state='unknown' is excluded even when its windows look valid and generous."""
        self._run_readings_gate_negative("unknown_status_with_generous_windows")


class ReplayScenarioSchedulerTests(unittest.TestCase):
    def test_r3_scenario_infra_red_does_not_count_writer_rounds(self):
        spec = load_json("R3.json")
        summary = spec["job_summary"]
        self.assertEqual(classify_failure(summary), "infra_red")

        with tempfile.TemporaryDirectory() as state_dir:
            ledger = Ledger(state_dir)
            node = _make_node(spec["node_id"], ["src/synth.py"], feature=spec["feature"])
            sched = Scheduler([node], ledger)

            sched_step = next(
                step
                for step in spec["expected_sequence"]
                if step.get("module") == "scheduler" and step.get("action") == "record_failure"
            )
            repeats = sched_step.get("repeats", 1)
            for idx in range(repeats):
                shelved = sched.record_failure(
                    spec["feature"],
                    summary,
                    sample_ref="ci-job-r3",
                    now=100.0 + idx,
                )
                self.assertEqual(shelved, sched_step["returns_shelved"])

            ready_ids = [item["id"] for item in sched.ready(now=200.0)]
            self.assertIn(spec["node_id"], ready_ids)

    def test_r3_record_failure_knockout_uses_test_red_path(self):
        """Negative: without apt/package 404 rule, failures count toward the 3-round shelf."""
        spec = load_json("R3.json")
        summary = spec["job_summary"]
        disabled = tuple(spec["negative_control"]["disabled_rules"])

        with tempfile.TemporaryDirectory() as state_dir:
            ledger = Ledger(state_dir)
            node = _make_node("n-r3-knockout", ["src/k.py"], feature="feat-knockout-r3")
            sched = Scheduler([node], ledger)

            for round_no in range(3):
                classification = classify_failure(summary, disabled_rules=disabled)
                self.assertEqual(classification, "test_red")
                shelved = sched.record_red(
                    "feat-knockout-r3",
                    classification,
                    sample_ref=f"sample-{round_no}",
                    now=400.0 + round_no,
                )
                if round_no < 2:
                    self.assertFalse(shelved)
                else:
                    self.assertTrue(shelved)
            self.assertEqual(sched.ready(now=500.0), [])

    def test_s2_scenario_scheduler_phi_waits_in_queue_while_review_overflows(self):
        """Plan §14.2 S2: PHI implement waits in scheduler queue while non-PHI review overflows remotely."""
        spec = load_json("S2_scenario.json")
        qspec = spec["scheduler_queue"]
        base = base_replay(spec["base_fixture"])

        phi_route_node = copy.deepcopy(base["nodes"]["phi_implement"])
        rev_route_node = copy.deepcopy(base["nodes"]["non_phi_review"])
        phi_id = phi_route_node["id"]
        rev_id = rev_route_node["id"]
        route_nodes = {phi_id: phi_route_node, rev_id: rev_route_node}

        phi_graph_node = dict(
            phi_route_node,
            graph="g-replay-s2",
            owned_files=["src/phi_synth.py"],
            hard_deps=[],
            soft_order=[],
            stack_depth=0,
            mainline="ml-replay-s2",
            size={"estimate_lines": 40, "budget_lines": 100, "reuses": ["replay-reuse-basis"]},
            feature=qspec["feature_phi"],
            source={"plan_sha256": VALID_SHA, "approval": "appr-s2"},
        )
        rev_graph_node = dict(
            rev_route_node,
            graph="g-replay-s2",
            owned_files=[],
            hard_deps=[],
            soft_order=[],
            stack_depth=0,
            mainline="ml-replay-s2",
            feature=qspec["feature_review"],
        )
        graph_nodes = [phi_graph_node, rev_graph_node]

        with tempfile.TemporaryDirectory() as state_dir:
            ledger = Ledger(state_dir)
            sched = Scheduler(graph_nodes, ledger)

            # Pass 1 (local slots full): review has fill priority 0, PHI implement priority 2.
            ready_pass1 = sched.ready(now=100.0)
            self.assertEqual([n["id"] for n in ready_pass1], qspec["initial_ready_order"])

            pass1 = qspec["pass_1_local_full"]
            dispatched_pass1 = {}
            queued_decisions = {}
            for ready_node in ready_pass1:
                nid = ready_node["id"]
                decision = route(route_nodes[nid], base["config"], base["snapshot"], base["now"])
                if decision.get("placement") is not None:
                    claim = sched.claim(nid, now=100.0)
                    ledger.append_many(
                        [
                            {
                                "type": "route",
                                "node": nid,
                                "graph": "g-replay-s2",
                                "attempt": claim["attempt"],
                                "fence": claim["fence"],
                                "placement": decision["placement"],
                                "agent": decision["agent"],
                                "model": decision["model"],
                                "effort": decision["effort"],
                                "account": decision["account"],
                                "family": decision["family"],
                                "lane": decision["lane_id"],
                                "single_legal_candidate": decision["single_legal_candidate"],
                                "reason": "routed",
                            },
                            {
                                "type": "submit",
                                "node": nid,
                                "graph": "g-replay-s2",
                                "attempt": claim["attempt"],
                                "fence": claim["fence"],
                                "timestamp": 100.0,
                                "placement": decision["placement"],
                                "agent": decision["agent"],
                                "model": decision["model"],
                                "effort": decision["effort"],
                                "account": decision["account"],
                                "family": decision["family"],
                                "lane": decision["lane_id"],
                                "state": "submitted",
                                "status": "submitted",
                                "sample_ref": f"ctx_{nid}_1",
                            },
                        ]
                    )
                    dispatched_pass1[nid] = decision
                else:
                    queued_decisions[nid] = decision

            # Review nodes no longer overflow to non-local remote-a; both nodes stay queued until local capacity frees.
            self.assertEqual(dispatched_pass1, {})
            self.assertEqual(set(queued_decisions.keys()), {rev_id, phi_id})
            rev_pass1 = queued_decisions[rev_id]
            self.assertIsNone(rev_pass1.get("placement"))
            self.assertEqual(rev_pass1.get("reason"), "backpressure")
            self.assertIn({"cand": "codex-remote/gpt-5.4", "reason": "review_placement_not_deliverable"}, rev_pass1.get("excluded") or [])
            self.assertIn({"cand": "codex-local/gpt-5.4/acct-a5", "reason": "local_capacity"}, rev_pass1.get("excluded") or [])

            # PHI implement is not dispatched, never leaves the machine, and fails closed locally.
            phi_pass1 = queued_decisions[phi_id]
            self.assertIsNone(phi_pass1.get("placement"))
            self.assertEqual(phi_pass1.get("reason"), pass1["queued_route_reason"])
            self.assertNotIn(phi_pass1.get("placement"), pass1["queued_forbid_placement"])
            phi_excluded_reasons = {entry.get("reason") for entry in (phi_pass1.get("excluded") or [])}
            for req_reason in pass1["queued_excluded_reasons"]:
                self.assertIn(req_reason, phi_excluded_reasons)

            # Reload from durable ledger: both nodes remain pending/queued, unfailed, unshelved, 0 writer rounds.
            reloaded = Scheduler(graph_nodes, Ledger(state_dir))
            self.assertEqual([n["id"] for n in reloaded.ready(now=101.0)], qspec["initial_ready_order"])
            self.assertNotIn(rev_id, reloaded.claims)
            self.assertNotIn(phi_id, reloaded.claims)
            self.assertEqual(reloaded.shelved_features, {})
            with reloaded.ledger.exclusive_lock():
                snap = reloaded._replay_locked()
            self.assertEqual(snap["states"][phi_id]["status"], "idle")
            self.assertEqual(snap["states"][rev_id]["status"], "idle")
            self.assertEqual(snap["test_red_counts"], {})

            events_after_pass1 = Ledger(state_dir).read_events()
            self.assertEqual(events_after_pass1, [])

            # Pass 2 (after a local slot frees): both review and PHI implement dispatch locally.
            restored = apply_negative_mutate(base, spec["negative_control"])
            ready_pass2 = reloaded.ready(now=200.0)
            pass2 = qspec["pass_2_local_restored"]
            self.assertEqual([n["id"] for n in ready_pass2], [rev_id, phi_id])

            rev_decision = route(
                route_nodes[rev_id], restored["config"], restored["snapshot"], restored["now"]
            )
            self.assertEqual(
                (rev_decision.get("agent"), rev_decision.get("placement"), rev_decision.get("lane_id"), rev_decision.get("account")),
                ("codex", "local", "codex-local", "acct-a5"),
            )
            rev_claim = reloaded.claim(rev_id, now=200.0)
            reloaded.ledger.append_many(
                [
                    {
                        "type": "route",
                        "node": rev_id,
                        "graph": "g-replay-s2",
                        "attempt": rev_claim["attempt"],
                        "fence": rev_claim["fence"],
                        "placement": rev_decision["placement"],
                        "agent": rev_decision["agent"],
                        "model": rev_decision["model"],
                        "effort": rev_decision["effort"],
                        "account": rev_decision["account"],
                        "family": rev_decision["family"],
                        "lane": rev_decision["lane_id"],
                        "single_legal_candidate": rev_decision["single_legal_candidate"],
                        "reason": "routed",
                    },
                    {
                        "type": "submit",
                        "node": rev_id,
                        "graph": "g-replay-s2",
                        "attempt": rev_claim["attempt"],
                        "fence": rev_claim["fence"],
                        "timestamp": 200.0,
                        "placement": rev_decision["placement"],
                        "agent": rev_decision["agent"],
                        "model": rev_decision["model"],
                        "effort": rev_decision["effort"],
                        "account": rev_decision["account"],
                        "family": rev_decision["family"],
                        "lane": rev_decision["lane_id"],
                        "state": "submitted",
                        "status": "submitted",
                        "sample_ref": f"ctx_{rev_id}_1",
                    },
                ]
            )

            phi_decision = route(
                route_nodes[phi_id], restored["config"], restored["snapshot"], restored["now"]
            )
            for key, expected in pass2["dispatched_route"].items():
                self.assertEqual(phi_decision.get(key), expected)

            phi_claim = reloaded.claim(phi_id, now=200.0)
            reloaded.ledger.append_many(
                [
                    {
                        "type": "route",
                        "node": phi_id,
                        "graph": "g-replay-s2",
                        "attempt": phi_claim["attempt"],
                        "fence": phi_claim["fence"],
                        "placement": phi_decision["placement"],
                        "agent": phi_decision["agent"],
                        "model": phi_decision["model"],
                        "effort": phi_decision["effort"],
                        "account": phi_decision["account"],
                        "family": phi_decision["family"],
                        "lane": phi_decision["lane_id"],
                        "single_legal_candidate": phi_decision["single_legal_candidate"],
                        "reason": "routed",
                    },
                    {
                        "type": "submit",
                        "node": phi_id,
                        "graph": "g-replay-s2",
                        "attempt": phi_claim["attempt"],
                        "fence": phi_claim["fence"],
                        "timestamp": 200.0,
                        "placement": phi_decision["placement"],
                        "agent": phi_decision["agent"],
                        "model": phi_decision["model"],
                        "effort": phi_decision["effort"],
                        "account": phi_decision["account"],
                        "family": phi_decision["family"],
                        "lane": phi_decision["lane_id"],
                        "state": "submitted",
                        "status": "submitted",
                        "sample_ref": f"ctx_{phi_id}_1",
                    },
                ]
            )
            self.assertEqual([n["id"] for n in reloaded.ready(now=201.0)], pass2["remaining_ready_ids"])
            self.assertTrue(reloaded.claims[phi_id]["active"])
            phi_submits = [
                ev for ev in Ledger(state_dir).read_events()
                if ev.get("node") == phi_id and ev.get("type") == "submit"
            ]
            self.assertEqual(len(phi_submits), 1)
            self.assertEqual(phi_submits[0]["placement"], "local")


class ReplayScenarioCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = config_test_dir()
        self.env = patch.dict(os.environ, {"WORKRO_CONFIG_DIR": self.tmp.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.state = os.path.join(self.tmp.name, "state")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def invoke(self, *args):
        out, err = StringIO(), StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            code = cli.main(["--state-dir", self.state, *args])
        rows = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        return code, rows, err.getvalue()

    def _seed_writer_done(
        self,
        writer_id: str,
        family: str,
        *,
        repo: str = "example/repo",
        data_level: str = "normal",
    ) -> None:
        sample_ref = f"ctx_{writer_id}_1"
        writer_record = {
            "item_ref": writer_id,
            "kind": "implement",
            "acceptance": ["synthetic writer acceptance"],
            "data_level": data_level,
            "source": {"plan_sha256": VALID_SHA, "approval": "appr-replay"},
        }
        Ledger(self.state).append_many(
            [
                {
                    "type": "handover",
                    "node": writer_id,
                    "repo": repo,
                    "node_type": "implement",
                    "risk": "small",
                    "timestamp": "2026-12-09T09:00:00Z",
                    "graph": json.dumps(writer_record, ensure_ascii=True, separators=(",", ":")),
                    "acceptance": ["synthetic writer acceptance"],
                    "data_level": data_level,
                },
                {
                    "type": "submit",
                    "node": writer_id,
                    "attempt": 1,
                    "fence": 1,
                    "timestamp": 1,
                    "placement": "local_orca_worker",
                    "family": family,
                    "state": "submitted",
                    "status": "submitted",
                    "sample_ref": sample_ref,
                },
                {
                    "type": "receipt",
                    "node": writer_id,
                    "attempt": 1,
                    "fence": 1,
                    "timestamp": 2,
                    "placement": "local_orca_worker",
                    "state": "completed",
                    "status": "completed",
                    "exit_code": 0,
                    "sample_ref": sample_ref,
                    "family": family,
                },
            ]
        )

    def _cli_route_review_scenario(
        self, scenario_name: str, *, base_override: dict | None = None, state_suffix: str = ""
    ) -> tuple[dict, dict]:
        spec = load_json(scenario_name)
        base = copy.deepcopy(base_override) if base_override is not None else base_replay(spec["base_fixture"])
        if state_suffix:
            self.state = os.path.join(self.tmp.name, f"state-{state_suffix}")
        handover_path = os.path.join(self.tmp.name, f"{scenario_name}{state_suffix}.handover.json")
        with open(handover_path, "w", encoding="utf-8") as fh:
            json.dump(spec["handover"], fh)

        writer_id = spec["handover"]["writer_node"]["id"]
        self._seed_writer_done(
            writer_id,
            spec["writer_receipt_family"],
            repo=spec["handover"]["repo"],
            data_level=spec["handover"]["data_level"],
        )
        item_ref = spec["handover"]["item_ref"]
        self.assertEqual(self.invoke("intake-handover", handover_path)[0], 0)
        self.assertEqual(self.invoke("plan", item_ref)[0], 0)
        self.assertEqual(self.invoke("next")[0], 0)

        config = base["config"]
        snapshot = copy.deepcopy(base["snapshot"])
        snapshot["taken_at"] = datetime.now(timezone.utc).isoformat()
        with patch("workro.cli.load_config", return_value=config), patch(
            "workro.cli.readings.snapshot", return_value=snapshot
        ):
            code, rows, _ = self.invoke("route", item_ref)
        self.assertEqual(code, 0, rows)
        decision = rows[0]["decision"]
        events = Ledger(self.state).read_events()
        self.assertEqual(events[-1]["type"], "route")
        self.assertEqual(events[-1]["node"], item_ref)
        return decision, spec

    def test_cli_route_replay_r1_scenario(self):
        decision, spec = self._cli_route_review_scenario("R1_scenario.json")
        for step in spec["expected_sequence"]:
            if step["module"] == "route":
                assert_route_match(self, decision, step)
            elif step["module"] == "metric_a":
                base = base_replay(spec["base_fixture"])
                self.assertEqual(metric_a(decision, base["snapshot"], base["config"]), step["value"])

    def test_cli_route_replay_r2_scenario(self):
        # Review nodes reject non-local vm_pro with review_placement_not_deliverable even when key-vm allows acct-a5.
        decision, spec = self._cli_route_review_scenario("R2_scenario.json")
        assert_route_match(self, decision, spec["expected_sequence"][0])
        self.assertIn(
            {"cand": "codex-vm/gpt-5.4", "reason": "review_placement_not_deliverable"},
            decision.get("excluded") or [],
        )
        self.assertNotIn(
            {"cand": "codex-vm/gpt-5.4", "reason": "local_only"},
            decision.get("excluded") or [],
        )

        base = base_replay(spec["base_fixture"])
        neg = apply_negative_mutate(base, spec["negative_control"])
        neg_decision, _ = self._cli_route_review_scenario(
            "R2_scenario.json", base_override=neg, state_suffix="r2-neg"
        )
        self.assertEqual(
            (neg_decision.get("agent"), neg_decision.get("lane_id"), neg_decision.get("placement"), neg_decision.get("account")),
            ("grok", "grok-local", "local", "acct-b1"),
        )
        self.assertIn(
            {"cand": "codex-vm/gpt-5.4", "reason": "review_placement_not_deliverable"},
            neg_decision.get("excluded") or [],
        )

    def test_cli_route_replay_s1_scenario(self):
        decision, spec = self._cli_route_review_scenario("S1_scenario.json")
        for step in spec["expected_sequence"]:
            assert_route_match(self, decision, step)

    def test_cli_plan_refuses_unbound_writer_receipt_without_submit(self):
        """Negative: plan refuses a writer receipt that has no matching submit event."""
        spec = load_json("R1_scenario.json")
        writer_id = spec["handover"]["writer_node"]["id"]
        family = spec["writer_receipt_family"]
        item_ref = spec["handover"]["item_ref"]
        handover_path = os.path.join(self.tmp.name, "unbound_writer.handover.json")
        with open(handover_path, "w", encoding="utf-8") as fh:
            json.dump(spec["handover"], fh)

        unbound_receipts = (
            (
                "completed_without_submit",
                {
                    "type": "receipt",
                    "node": writer_id,
                    "attempt": 1,
                    "fence": 1,
                    "timestamp": 2,
                    "placement": "local_orca_worker",
                    "state": "completed",
                    "status": "completed",
                    "exit_code": 0,
                    "sample_ref": f"ctx_{writer_id}_1",
                    "family": family,
                },
            ),
            (
                "accepted_without_submit",
                {
                    "type": "receipt",
                    "node": writer_id,
                    "attempt": 1,
                    "fence": 1,
                    "timestamp": 1,
                    "status": "accepted",
                    "family": family,
                },
            ),
        )
        for label, receipt_event in unbound_receipts:
            with self.subTest(case=label):
                self.state = os.path.join(self.tmp.name, f"state-{label}")
                Ledger(self.state).append(receipt_event)
                self.assertEqual(self.invoke("intake-handover", handover_path)[0], 0)
                code, _, _ = self.invoke("plan", item_ref)
                self.assertEqual(code, 2)
                events = Ledger(self.state).read_events()
                self.assertEqual(events[-1]["type"], "graph_rejected")
                self.assertEqual(events[-1]["node"], item_ref)
                self.assertEqual(events[-1]["reason"], "writer_not_in_ledger")
                self.assertFalse(
                    any(
                        ev.get("type") == "graph_accepted" and ev.get("node") == item_ref
                        for ev in events
                    )
                )


if __name__ == "__main__":
    unittest.main()