import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests import config_test_dir
from tests._helpers_cli_run import (
    impl_node,
    load_cli_config_snapshot,
    load_cli_json,
    receipt_event,
    review_node,
    submit_event,
    verified_writer,
    write_config_fragments,
)
from tests.cli_harness import CliFlowMixin
from tests.test_s9_stop_successor import CleanOrcaStop, clean_stop_calls

from workro import accept as workro_accept
from workro import cli
from workro import exec_local
from workro.ledger import Ledger, validate_event
from workro.ledger import LedgerError
from workro.policy import policy_digest
from workro.scheduler import GraphError, Scheduler


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = config_test_dir()
        env = patch.dict(os.environ, {"WORKRO_CONFIG_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.state = os.path.join(self.tmp.name, "state")
        self.handover = os.path.join(self.tmp.name, "handover.json")

    def tearDown(self):
        self.tmp.cleanup()

    def invoke(self, *args, runner=None, gateway_runner=None):
        from io import StringIO
        out, err = StringIO(), StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            code = cli.main(["--state-dir", self.state, *args], runner=runner, gateway_runner=gateway_runner)
        rows = [json.loads(line) for line in out.getvalue().splitlines()]
        return code, rows, err.getvalue()

    def write_handover(self, **changes):
        obj = {"item_ref": "item-1", "repo": "example/repo", "acceptance": ["checks pass"], "data_level": "normal", "risk_tier": "small", "handed_at": "2026-12-09T10:00:00Z", "kind": "review", "writer_node": {"id": "writer-1", "type": "implement", "risk": "small", "actual_family": "google", "mainline": "writer-main"}, "writer": {"actual_family": "google", "verified": True, "verified_by": "ledger", "status": "verified"}}
        obj.update(changes)
        if obj.get("writer") is None:
            obj.pop("writer")
        if obj.get("writer_node") is None:
            obj.pop("writer_node")
        with open(self.handover, "w", encoding="utf-8") as fh:
            json.dump(obj, fh)

    def seed_writer_receipt(self, writer_id="writer-1", family="google"):
        did = f"ctx_{writer_id}_1"
        Ledger(self.state).append_many([
            {"type": "submit", "node": writer_id, "attempt": 1, "fence": 1, "timestamp": 1, "placement": "local_orca_worker", "family": family, "state": "submitted", "status": "submitted", "sample_ref": did},
            {"type": "receipt", "node": writer_id, "attempt": 1, "fence": 1, "timestamp": 2, "placement": "local_orca_worker", "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": did, "family": family},
        ])

    def _claim_fence(self, node_id="item-1"):
        for event in reversed(Ledger(self.state).read_events()):
            if event.get("type") == "claim" and event.get("node") == node_id:
                return event.get("fence", 1)
        return 1

    def _seed_high_risk_writer(self):
        self.write_handover(item_ref="writer-1", kind="implement", risk_tier="high", writer=None, writer_node=None,
                            source={"plan_sha256": "a" * 64, "approval": "approval-1"})
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "writer-1")[0], 0)
        claim = self.invoke("next")[1][0]
        common = {"node": "writer-1", "model": "gpt-5.4", "family": "openai", "sample_ref": "ctx_writer_1",
                  "attempt": claim["attempt"], "fence": claim["fence"]}
        Ledger(self.state).append_many([{"type": "route", **common}, {"type": "submit", "status": "submitted", **common},
                                       {"type": "receipt", "status": "completed", "exit_code": 0, **common}])

    def _write_blind_review(self, nid, role, *, risk="high"):
        self.write_handover(item_ref=nid, review_role=role, risk_tier=risk)
        if risk == "omit" or role is None:
            path = Path(self.handover)
            data = json.loads(path.read_text())
            if risk == "omit":
                del data["risk_tier"]
            if role is None:
                del data["review_role"]
            path.write_text(json.dumps(data))

    def test_high_risk_review_downgraded_risk_refused(self):
        self._seed_high_risk_writer()
        for risk, intake, plan in (("normal", 0, 2), ("small", 0, 2), (None, 2, None), ("omit", 0, 0)):
            with self.subTest(risk=risk):
                node = f"review-{risk}"
                self._write_blind_review(node, "blind_primary", risk=risk)
                self.assertEqual(self.invoke("intake-handover", self.handover)[0], intake)
                if plan is not None:
                    self.assertEqual(self.invoke("plan", node)[0], plan)
        history = Ledger(self.state)
        events = history.read_events()
        self.assertNotIn("risk", next(ev for ev in events if ev["type"] == "handover" and ev["node"] == "review-omit"))
        self.assertEqual((events[-1]["risk"], events[-1]["writer_node_id"]), ("high", "writer-1"))
        projected = cli._scheduler_for(events, history).nodes["review-omit"]
        self.assertEqual((projected["risk"], projected["review_role"]), ("high", "blind_primary"))
        self.write_handover(kind="implement")
        path = Path(self.handover)
        data = json.loads(path.read_text())
        del data["risk_tier"]
        path.write_text(json.dumps(data))
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 2)

    def test_route_applies_review_exclusion_set(self):
        self._seed_high_risk_writer()
        ledger = Ledger(self.state)
        for node, role in (("first", "blind_primary"), ("second", "blind_secondary"), ("legacy", None)):
            self._write_blind_review(node, role)
            self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
            self.assertEqual(self.invoke("plan", node)[0], 0)
            with patch.dict(os.environ, {"WORKRO_NEXT_NODE": node}):
                self.assertEqual(self.invoke("next")[1][0].get("node"), node)
        config, snapshot = load_cli_config_snapshot(stamp=True)
        snapshot["local"] = {"state": "enough", "active_workers": 0, "external_procs": 0}
        for lane in config["lanes"]["lanes"]:
            lane["key"] = "direct"
        ratings = config["routing"]["ratings"]
        first = next(r for r in ratings if r["family"] == "anthropic")
        second = next(r for r in ratings if r["family"] == "google")
        third = next(r for r in ratings if r["family"] == "xai")
        first["priority"] = 0
        with patch("workro.cli.load_config", return_value=config), patch("workro.cli.readings.snapshot", return_value=snapshot):
            config["routing"]["ratings"] = [first]
            self.assertEqual(self.invoke("route", "first")[1][0]["reason"], "two_reviewer_families_unavailable")
            config["routing"]["ratings"] = [first, {**second, "family": "google", "model": "claude-sonnet-4-6"}]
            self.assertEqual(self.invoke("route", "first")[1][0]["reason"], "two_reviewer_families_unavailable")
            config["routing"]["ratings"] = [{**first, "model": "unmapped-model"}]
            self.assertEqual(self.invoke("route", "first")[0], 1)
            self.assertEqual([ev["node"] for ev in ledger.read_events() if ev["type"] == "route"], ["writer-1"])
            config["routing"]["ratings"] = [first, second]
            code, rows, _ = self.invoke("route", "first")
            self.assertEqual(code, 0, rows)
            self.assertEqual((rows[0]["decision"]["family"], rows[0]["decision"]["second_reviewer"]["family"]), ("anthropic", "google"))
            config["routing"]["ratings"] = [first]
            self.assertEqual(self.invoke("route", "second")[1][0]["reason"], "no_legal_candidate")
            self.assertFalse(any(ev["node"] == "second" and ev["type"] == "route" for ev in ledger.read_events()))
            existing = next(ev for ev in ledger.read_events() if ev["type"] == "route" and ev["node"] == "first")
            ledger.append({**existing, "model": "unmapped-model"})
            self.assertEqual(self.invoke("route", "second")[1][0]["reason"], "unverifiable_sibling_family")
            self.assertFalse(any(ev["node"] == "second" and ev["type"] == "route" for ev in ledger.read_events()))
            ledger.append(existing)
            config["routing"]["ratings"] = [first, second]
            code, rows, _ = self.invoke("route", "second")
            self.assertEqual(code, 0, rows)
            self.assertEqual(rows[0]["decision"]["family"], "google")
            config["routing"]["ratings"] = [first, second, third]
            code, rows, _ = self.invoke("route", "legacy")
            self.assertEqual(code, 0, rows)
            self.assertEqual(rows[0]["decision"]["family"], "xai")

    def test_concurrent_blind_routes_cannot_commit_same_family(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        self._seed_high_risk_writer()
        history = Ledger(self.state)
        for i, role in enumerate(("blind_primary", "blind_secondary"), 2):
            self._write_blind_review(role, role)
            self.invoke("intake-handover", self.handover)
            self.assertEqual(self.invoke("plan", role)[0], 0)
            history.append({"type": "claim", "node": role, "attempt": 1, "fence": i})
        first_entered, second_started, release_first = Event(), Event(), Event()
        def router(node, *args, **kwargs):
            if node["id"] == "blind_primary":
                first_entered.set()
                if not release_first.wait(5):
                    raise AssertionError("primary route was not released")
            family = "google" if "anthropic" in kwargs["review_excluded_families"] else "anthropic"
            return {"placement": "local", "agent": "claude", "model": "gemini-3" if family == "google" else "claude-sonnet-4-6",
                    "family": family, "effort": "high", "account": "acct-d1", "single_legal_candidate": True}
        def invoke(node):
            if node == "blind_secondary":
                second_started.set()
            return cli.main(["--state-dir", self.state, "route", node])
        config = dict(lanes={}, routing={})
        with (patch("workro.cli.load_config", return_value=config), patch("workro.cli.readings.snapshot", return_value={"taken_at": "now"}),
              patch("workro.cli.keyallow.make_key_allow_provider"), patch("workro.cli.route_node", side_effect=router),
              patch("workro.cli._emit"), ThreadPoolExecutor(2) as pool):
            first = pool.submit(invoke, "blind_primary")
            self.assertTrue(first_entered.wait(5))
            second = pool.submit(invoke, "blind_secondary")
            self.assertTrue(second_started.wait(5))
            try:
                # A separate ledger instance models the lock held by the other CLI invocation.
                from concurrent.futures import TimeoutError
                with self.assertRaises(TimeoutError):
                    second.result(timeout=0.15)
            finally:
                release_first.set()
            self.assertEqual((first.result(5), second.result(5)), (0, 0))
        self.assertEqual([ev["family"] for ev in history.read_events() if ev["type"] == "route"],
                         ["openai", "anthropic", "google"])

    def test_legacy_high_risk_ledger_replays_next_and_route(self):
        self._seed_high_risk_writer()
        writer = {"id": "legacy-writer", "type": "implement", "source": {"plan_sha256": "a" * 64, "approval": "legacy-ok"}}
        split = [writer, *({"id": f"legacy-{i}", "type": "review", "hard_deps": [writer["id"]]} for i in (1, 2))]
        self.write_handover(item_ref="legacy-split", kind="implement", risk_tier="high", draft_split=split)
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        Ledger(self.state).append({"type": "graph_accepted", "node": "legacy-split"})
        self.write_handover(item_ref="new-normal", kind="diagnose", risk_tier="normal")
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "new-normal")[0], 0)
        with patch.dict(os.environ, {"WORKRO_NEXT_NODE": "legacy-writer"}):
            self.assertEqual(self.invoke("next")[1][0]["node"], "legacy-writer")
        def confirms_replay(**kwargs):
            history = kwargs["ledger"]
            _, node, sched = kwargs["find_node_context"](history.read_events(), history, "legacy-writer")
            self.assertEqual(node["risk"], "high")
            self.assertIn("legacy-2", sched.nodes)
            return 0, {"ok": True}
        for cmd, target, extra in (("dispatch", "workro_dispatch.dispatch_node", ["--spec-file", self.handover]),
                                   ("accept", "delivery.accept_node", []), ("open-pr", "delivery.open_pr_for_node", ["--title", "Legacy"] )):
            with patch(f"workro.cli.{target}", side_effect=confirms_replay):
                self.assertEqual(self.invoke(cmd, "legacy-writer", *extra)[0], 0)
        with patch("workro.cli.load_config", return_value={"lanes": {}, "routing": {}}), patch("workro.cli.keyallow.make_key_allow_provider"), patch("workro.cli.readings.snapshot", return_value={"taken_at": "now"}), patch("workro.cli.route_node", return_value={"placement": "local", "agent": "codex", "model": "gpt-5.4", "family": "openai", "effort": "high", "account": "acct-a1", "single_legal_candidate": True}):
            self.assertEqual(self.invoke("route", "legacy-writer")[0], 0)

    def test_intake_preserves_record_time(self):
        self.write_handover()
        code, rows, _ = self.invoke("intake-handover", self.handover)
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]["handover_id"], "item-1")
        self.assertEqual(Ledger(self.state).read_events()[0]["timestamp"], "2026-12-09T10:00:00Z")

    def test_release_drops_ownership_and_refuses_live_or_unknown_submission(self):
        for node_id, status in (("live", "submitted"), ("unknown", "unknown_submitted"), ("idle", None)):
            self.write_handover(item_ref=node_id, kind="implement", source={"plan_sha256": "a" * 64, "approval": "approval-1"}, owned_files=[f"{node_id}.py"])
            self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
            self.assertEqual(self.invoke("plan", node_id)[0], 0)
            if status:
                with patch.dict(os.environ, {"WORKRO_NEXT_NODE": node_id}):
                    claim = self.invoke("next")[1][0]
                event = {"node": node_id, "attempt": claim["attempt"], "fence": claim["fence"], "sample_ref": f"ctx_{node_id}"}
                Ledger(self.state).append(dict(event, type="submit", status="submitted"))
                if status == "unknown_submitted":
                    Ledger(self.state).append(dict(event, type=status, status="needs_you"))
                before = Ledger(self.state).read_events()
                code, rows, _ = self.invoke("release", node_id, "--reason", "superseded")
                self.assertEqual((code, rows[0]["reason"]), (1, "submission_live" if status == "submitted" else "unknown_submitted"))
                self.assertEqual(Ledger(self.state).read_events(), before)
        self.assertEqual(self.invoke("release", "idle", "--reason", "superseded")[0], 0)
        event = Ledger(self.state).read_events()[-1]
        self.assertEqual((event["type"], event["node"], event["status"], event["reason"]), ("release", "idle", "released", "superseded"))
        self.assertEqual(self.invoke("status")[1][0]["nodes"]["idle"]["state"], "released")
        self.write_handover(item_ref="replacement", kind="implement", source={"plan_sha256": "b" * 64, "approval": "approval-2"}, owned_files=["idle.py"])
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "replacement")[0], 0)
        self.assertEqual(self.invoke("next")[1][0]["node"], "replacement")

    def test_release_checks_prior_write_ahead_cursor_marker_and_done(self):
        self.write_handover(item_ref="writer", kind="implement", source={"plan_sha256": "a" * 64, "approval": "approval-1"}, owned_files=["writer.py"])
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "writer")[0], 0)
        first = self.invoke("next")[1][0]
        ledger = Ledger(self.state)
        binding = {"node": "writer", "attempt": first["attempt"], "fence": first["fence"], "placement": "local_orca_worker"}
        ledger.append_many([dict(binding, type="claim", state="write_ahead", status="write_ahead"), dict(binding, type="submit", status="rejected"), dict(binding, type="release", reason="lease_expired")])
        second = self.invoke("next")[1][0]
        self.assertEqual(second["attempt"], 2)
        self.assertEqual(self.invoke("release", "writer", "--reason", "superseded")[1][0]["reason"], "submission_unknown")
        ledger.append(dict(binding, type="receipt", state="before_submit_point", status="before_submit_point"))
        self.assertEqual(self.invoke("release", "writer", "--reason", "superseded")[1][0]["reason"], "submission_unknown")
        ledger.append(dict(binding, type="receipt", state="before_submit_point", status="submit_not_started"))
        marker = os.path.join(self.state, "cursor_claims", "writer", "writer", "in-flight.json")
        os.makedirs(os.path.dirname(marker))
        os.symlink("missing-target", marker)
        self.assertEqual(self.invoke("release", "writer", "--reason", "superseded")[1][0]["reason"], "submission_unknown")
        os.unlink(marker)
        second_binding = {"node": "writer", "attempt": second["attempt"], "fence": second["fence"], "sample_ref": "ctx_writer"}
        ledger.append_many([dict(second_binding, type="submit", status="submitted"), dict(second_binding, type="receipt", status="completed", exit_code=0)])
        self.assertEqual(self.invoke("release", "writer", "--reason", "superseded")[1][0]["reason"], "node_already_done")

    def test_release_claimed_node_records_current_fence(self):
        self.write_handover(kind="implement", source={"plan_sha256": "a" * 64, "approval": "approval-1"}, owned_files=["writer.py"])
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        claim = self.invoke("next")[1][0]
        self.assertEqual(self.invoke("release", "item-1", "--reason", "no submission")[0], 0)
        release = Ledger(self.state).read_events()[-1]
        self.assertEqual((release["attempt"], release["fence"]), (claim["attempt"], claim["fence"]))
        self.assertEqual(self.invoke("status")[1][0]["nodes"]["item-1"]["state"], "released")

    def test_release_replays_legacy_remote_failures_as_live(self):
        self.write_handover(kind="implement", source={"plan_sha256": "a" * 64, "approval": "approval-1"}, owned_files=["writer.py"])
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        claim = self.invoke("next")[1][0]
        ledger = Ledger(self.state)
        binding = {"node": "item-1", "node_type": "implement", "attempt": claim["attempt"], "fence": claim["fence"], "sample_ref": "term_writer", "placement": "vm_pro"}
        ledger.append_many([dict(binding, type="submit", status="submitted"),
                            dict(binding, type="receipt", status="backpressure", state="retryable_failed", exit_code=20, reason="needs_human"),
                            dict(binding, type="release", status="ownership_released", reason="needs_human")])
        self.assertEqual(self.invoke("status")[1][0]["nodes"]["item-1"]["state"], "claimed")
        self.assertEqual(self.invoke("release", "item-1", "--reason", "operator request")[1][0]["reason"], "submission_live")
        self.assertFalse(self.invoke("next")[1][0]["claimable"])

    def test_release_clears_overlapping_stale_nodes_so_next_succeeds(self):
        for second_state in ("idle", "claimed"):
            with self.subTest(second_state=second_state):
                self.state = os.path.join(self.tmp.name, f"state-{second_state}")
                self.write_handover(
                    item_ref="stale-a",
                    kind="implement",
                    source={"plan_sha256": "a" * 64, "approval": "approval-1"},
                    owned_files=["shared.py"],
                )
                self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
                self.assertEqual(self.invoke("plan", "stale-a")[0], 0)
                claim_a = self.invoke("next")[1][0]
                self.assertTrue(claim_a["claimable"])
                self.assertEqual(claim_a["node"], "stale-a")

                self.write_handover(
                    item_ref="stale-b",
                    kind="implement",
                    source={"plan_sha256": "b" * 64, "approval": "approval-2"},
                    owned_files=["shared.py"],
                )
                self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
                self.assertEqual(self.invoke("plan", "stale-b")[0], 0)
                if second_state == "claimed":
                    Ledger(self.state).append({
                        "type": "claim",
                        "node": "stale-b",
                        "node_type": "implement",
                        "attempt": 1,
                        "fence": claim_a["fence"] + 1,
                        "timestamp": 1.0,
                        "lease_until": 601.0,
                        "status": "claimed",
                    })

                code, rows, _ = self.invoke("next")
                self.assertEqual(code, 2)
                self.assertIn("overlapping_owned_files", rows[0]["error"])

                code_a, rows_a, _ = self.invoke("release", "stale-a", "--reason", "clear stale overlap")
                self.assertEqual((code_a, rows_a[0]), (0, {"released": True, "node": "stale-a"}))
                release_a = Ledger(self.state).read_events()[-1]
                self.assertEqual((release_a["attempt"], release_a["fence"]), (claim_a["attempt"], claim_a["fence"]))

                code_b, rows_b, _ = self.invoke("release", "stale-b", "--reason", "clear stale overlap")
                self.assertEqual((code_b, rows_b[0]), (0, {"released": True, "node": "stale-b"}))
                release_b = Ledger(self.state).read_events()[-1]
                if second_state == "claimed":
                    self.assertEqual((release_b["attempt"], release_b["fence"]), (1, claim_a["fence"] + 1))
                else:
                    self.assertNotIn("fence", release_b)

                status_nodes = self.invoke("status")[1][0]["nodes"]
                self.assertEqual(status_nodes["stale-a"]["state"], "released")
                self.assertEqual(status_nodes["stale-b"]["state"], "released")

                next_code, next_rows, _ = self.invoke("next")
                self.assertEqual(next_code, 0)
                self.assertEqual(next_rows[0], {"claimable": False, "message": "nothing claimable"})

                self.write_handover(
                    item_ref="fresh",
                    kind="implement",
                    source={"plan_sha256": "c" * 64, "approval": "approval-3"},
                    owned_files=["shared.py"],
                )
                self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
                self.assertEqual(self.invoke("plan", "fresh")[0], 0)
                fresh_code, fresh_rows, _ = self.invoke("next")
                self.assertEqual(fresh_code, 0)
                self.assertTrue(fresh_rows[0]["claimable"])
                self.assertEqual(fresh_rows[0]["node"], "fresh")

    def test_collect_orca_remote_with_overlapping_handover_exits_zero(self):
        # Two accepted implement handovers may own the same file. Overlap
        # validation runs only when collect takes the cursor_cloud branch.
        self.write_handover(
            item_ref="orca-a",
            kind="implement",
            source={"plan_sha256": "a" * 64, "approval": "approval-1"},
            owned_files=["shared.py"],
        )
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "orca-a")[0], 0)
        claim = self.invoke("next")[1][0]
        self.assertTrue(claim["claimable"])
        self.assertEqual(claim["node"], "orca-a")

        self.write_handover(
            item_ref="orca-b",
            kind="implement",
            source={"plan_sha256": "b" * 64, "approval": "approval-2"},
            owned_files=["shared.py"],
        )
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "orca-b")[0], 0)
        overlap_code, overlap_rows, _ = self.invoke("next")
        self.assertEqual(overlap_code, 2)
        self.assertIn("overlapping_owned_files", overlap_rows[0]["error"])

        Ledger(self.state).append({
            "type": "submit",
            "node": "orca-a",
            "graph": "orca-a",
            "feature": "orca-a",
            "node_type": "implement",
            "attempt": claim["attempt"],
            "fence": claim["fence"],
            "placement": "remote-a",
            "lane": "grok-remote",
            "agent": "grok",
            "branch": "workro/orca-a",
            "sample_ref": "ctx_orca_a",
            "state": "submitted",
            "status": "submitted",
            "timestamp": 10.0,
        })
        pushed = cli.remote_dispatch.CollectResult(
            "pushed", "term_orca_a", "orca-a", "workro/orca-a", 0, "pushed", "a" * 40,
        )
        with patch("workro.cli.remote_dispatch.collect_remote", return_value=pushed) as collect:
            code, rows, err = self.invoke("collect", "orca-a")
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0]["status"], "completed")
        self.assertEqual(rows[0]["outcome"], "pushed")
        self.assertEqual(rows[0]["commit"], "a" * 40)
        self.assertEqual(collect.call_args.kwargs["placement"], "remote-a")

    def test_release_refuses_nonexistent_and_non_releasable_nodes_even_with_overlap(self):
        # Create two overlapping stale nodes plus non-releasable (done, live, unknown_submitted) and unplanned nodes.
        self.write_handover(
            item_ref="done-node",
            kind="implement",
            source={"plan_sha256": "a" * 64, "approval": "approval-1"},
            owned_files=["done.py"],
        )
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "done-node")[0], 0)
        done_claim = self.invoke("next")[1][0]
        ledger = Ledger(self.state)
        done_binding = {
            "node": "done-node",
            "attempt": done_claim["attempt"],
            "fence": done_claim["fence"],
            "sample_ref": "ctx_done",
        }
        ledger.append_many([
            dict(done_binding, type="submit", status="submitted"),
            dict(done_binding, type="receipt", status="completed", exit_code=0),
        ])

        self.write_handover(
            item_ref="live-node",
            kind="implement",
            source={"plan_sha256": "b" * 64, "approval": "approval-2"},
            owned_files=["live.py"],
        )
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "live-node")[0], 0)
        live_claim = self.invoke("next")[1][0]
        ledger.append({
            "type": "submit",
            "status": "submitted",
            "node": "live-node",
            "attempt": live_claim["attempt"],
            "fence": live_claim["fence"],
            "sample_ref": "ctx_live",
        })

        self.write_handover(
            item_ref="unknown-node",
            kind="implement",
            source={"plan_sha256": "c" * 64, "approval": "approval-3"},
            owned_files=["unknown.py"],
        )
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "unknown-node")[0], 0)
        unk_claim = self.invoke("next")[1][0]
        ledger.append_many([
            {
                "type": "submit",
                "status": "submitted",
                "node": "unknown-node",
                "attempt": unk_claim["attempt"],
                "fence": unk_claim["fence"],
                "sample_ref": "ctx_unknown",
            },
            {
                "type": "unknown_submitted",
                "status": "needs_you",
                "node": "unknown-node",
                "attempt": unk_claim["attempt"],
                "fence": unk_claim["fence"],
            },
        ])

        for item_ref, digest in (("overlap-a", "d" * 64), ("overlap-b", "e" * 64)):
            self.write_handover(
                item_ref=item_ref,
                kind="implement",
                source={"plan_sha256": digest, "approval": f"approval-{item_ref}"},
                owned_files=["shared.py"],
            )
            self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
            self.assertEqual(self.invoke("plan", item_ref)[0], 0)

        self.write_handover(
            item_ref="unplanned-node",
            kind="implement",
            source={"plan_sha256": "f" * 64, "approval": "approval-unplanned"},
            owned_files=["unplanned.py"],
        )
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)

        before = ledger.read_events()
        for target, expected_reason in (
            ("missing-node", "unknown_node"),
            ("unplanned-node", "unknown_node"),
            ("done-node", "node_already_done"),
            ("live-node", "submission_live"),
            ("unknown-node", "unknown_submitted"),
        ):
            code, rows, _ = self.invoke("release", target, "--reason", "should refuse")
            self.assertEqual((code, rows[0]), (1, {"released": False, "reason": expected_reason}))
        self.assertEqual(ledger.read_events(), before)

    def test_invalid_handover_is_not_written(self):
        self.write_handover(unknown="reject")
        code, _, _ = self.invoke("intake-handover", self.handover)
        self.assertEqual(code, 2)
        self.assertEqual(Ledger(self.state).read_events(), [])

    def test_plan_rejects_implement_without_provenance(self):
        self.write_handover(kind="implement")
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        code, _, _ = self.invoke("plan", "item-1")
        self.assertEqual(code, 2)
        events = Ledger(self.state).read_events()
        self.assertEqual(events[-1]["type"], "graph_rejected")
        self.assertEqual(events[-1]["reason"], "missing_plan_provenance")

    def test_plan_and_next_without_handover_are_rejected(self):
        for argv in (("plan", "missing"), ("next",)):
            with self.subTest(argv=argv):
                code, _, _ = self.invoke(*argv)
                self.assertEqual(code, 2)

    def test_two_node_split_persists_and_plans_both_nodes(self):
        split = [
            {"id": "node-a", "type": "diagnose", "hard_deps": [], "owned_files": [], "data": {}},
            {"id": "node-b", "type": "diagnose", "hard_deps": ["node-a"], "owned_files": [], "data": {}},
        ]
        self.write_handover(kind="implement", source={"plan_sha256": "a" * 64, "approval": "approval-1"}, draft_split=split)
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        code, rows, _ = self.invoke("plan", "item-1")
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]["nodes"], ["node-a", "node-b"])
        self.assertEqual(Ledger(self.state).read_events()[-1]["type"], "graph_accepted")

    def test_plan_rejects_invalid_split_and_digest_mismatch(self):
        cases = (
            ("bogus_type", [{"id": "node-a", "type": "bogus", "hard_deps": [], "owned_files": [], "data": {}}], False, None),
            ("digest_mismatch", [{"id": "node-a", "type": "diagnose", "hard_deps": [], "owned_files": [], "data": {}}], True, "draft split digest mismatch"),
        )
        for label, split, corrupt, reason in cases:
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                self.write_handover(kind="implement", source={"plan_sha256": "a" * 64, "approval": "approval-1"}, draft_split=split)
                self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
                if corrupt:
                    with open(cli._split_path("item-1", self.state), "wb") as fh:
                        fh.write(b"[] ")
                code, _, _ = self.invoke("plan", "item-1")
                self.assertEqual(code, 2)
                events = Ledger(self.state).read_events()
                self.assertEqual(events[-1]["type"], "graph_rejected")
                if reason is None:
                    self.assertTrue(events[-1]["reason"])
                else:
                    self.assertEqual(events[-1]["reason"], reason)

    def test_route_without_fresh_snapshot_does_not_append(self):
        self.seed_writer_receipt()
        self.write_handover()
        self.invoke("intake-handover", self.handover)
        self.invoke("plan", "item-1")
        self.invoke("next")
        with patch("workro.cli.load_config", return_value={"lanes": {}, "routing": {}}), patch("workro.cli.keyallow.make_key_allow_provider"), patch("workro.cli.readings.snapshot", return_value={"taken_at": ""}) as collect:
            code, rows, _ = self.invoke("route", "item-1")
        collect.assert_called_once()
        self.assertEqual(rows, [{"error": "fresh snapshot required"}])
        self.assertEqual(code, 2)
        self.assertFalse(any(e.get("type") == "route" for e in Ledger(self.state).read_events()))

    def test_route_requires_all_operator_configs_before_collecting(self):
        self._prepare_route()
        config = Path(self.tmp.name) / "operator"
        config.mkdir()
        names = ("routing.json", "lanes.json", "limits.json")
        for name in names:
            (config / name).write_text("{}", encoding="utf-8")
        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(config)}), \
                patch("workro.cli.readings.snapshot", return_value={}) as collect:
            for name in names:
                with self.subTest(name=name):
                    path = config / name
                    path.unlink()
                    code, rows, _ = self.invoke("route", "item-1")
                    self.assertEqual(code, 1)
                    self.assertEqual(rows, [{"routed": False, "reason": f"config file missing: {name}", "excluded": []}])
                    path.write_text("{}", encoding="utf-8")
            target = config / "lanes.json"
            target.unlink()
            target.symlink_to(config / "routing.json")
            code, rows, _ = self.invoke("route", "item-1")
            self.assertEqual(code, 1)
            self.assertEqual(rows, [{"routed": False, "reason": "config file symlink rejected: lanes.json", "excluded": []}])
            collect.assert_not_called()
        self.assertFalse(any(e.get("type") == "route" for e in Ledger(self.state).read_events()))

    def test_backpressure_prevents_implement_claim(self):
        ledger = Ledger(self.state)
        nodes = [{"id": "impl", "type": "implement", "risk": "small", "stack_depth": 0, "hard_deps": [], "owned_files": [], "data": {}, "mainline": "main", "source": {"plan_sha256": "a" * 64, "approval": {"approval_id": "approval-1", "plan_sha256": "a" * 64}}}]
        sched = Scheduler(nodes, ledger, review_drafts=4)
        self.assertEqual(sched.ready(now=0), [])
        with self.assertRaises(Exception):
            sched.claim("impl", now=0)

    def test_cli_next_respects_review_draft_backpressure(self):
        split = [{"id": "impl", "type": "implement", "risk": "small", "hard_deps": [], "owned_files": [], "data": {}, "mainline": "main", "source": {"plan_sha256": "a" * 64, "approval": "approval-1"}}]
        self.write_handover(kind="implement", source={"plan_sha256": "a" * 64, "approval": "approval-1"}, draft_split=split)
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        Ledger(self.state).append({"type": "review", "node": "drafts", "draft_count": 4, "draft_state": "open"})
        code, rows, _ = self.invoke("next")
        self.assertEqual(code, 0)
        self.assertFalse(rows[0]["claimable"])
        self.assertFalse(any(event.get("type") == "claim" for event in Ledger(self.state).read_events()))

    def test_cli_next_uses_latest_review_draft_state(self):
        self.seed_writer_receipt(family="anthropic")
        self.write_handover(writer={"actual_family": "anthropic", "verified": True, "verified_by": "ledger", "status": "verified"}, writer_node={"id": "writer-1", "type": "implement", "risk": "small", "actual_family": "anthropic", "mainline": "writer-main"})
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        ledger = Ledger(self.state)
        ledger.append({"type": "review", "node": "drafts", "draft_count": 4, "draft_state": "open"})
        ledger.append({"type": "review", "node": "drafts", "draft_count": 4, "draft_state": "closed"})
        code, rows, _ = self.invoke("next")
        self.assertEqual(code, 0)
        self.assertTrue(rows[0]["claimable"])
        self.assertTrue(any(event.get("type") == "claim" for event in ledger.read_events()))

    def test_review_handover_plan_claim_route_end_to_end(self):
        config, snapshot = load_cli_config_snapshot(stamp=True)
        handover = load_cli_json("handover.json")
        handover.pop("draft_split")
        handover["writer"] = {"actual_family": "google", "verified": True, "verified_by": "ledger", "status": "verified"}
        handover["writer_node"] = {"id": "writer-1", "type": "implement", "risk": "small", "actual_family": "google", "mainline": "writer-main"}
        handover["item_ref"] = "item-1"
        with open(self.handover, "w", encoding="utf-8") as fh:
            json.dump(handover, fh)
        self.seed_writer_receipt()
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        code, _, _ = self.invoke("next")
        self.assertEqual(code, 0)
        with patch("workro.cli.load_config", return_value=config), patch("workro.cli.readings.snapshot", return_value=snapshot):
            code, rows, _ = self.invoke("route", "item-1")
        self.assertEqual(code, 0, rows)
        google_writer_exclusions = [entry for entry in rows[0]["decision"]["excluded"] if entry.get("reason") == "writer_family" and "agy-local" in entry.get("cand", "")]
        openai_writer_exclusions = [entry for entry in rows[0]["decision"]["excluded"] if entry.get("reason") == "writer_family" and "codex-local" in entry.get("cand", "")]
        self.assertTrue(google_writer_exclusions)
        self.assertFalse(openai_writer_exclusions)
        events = Ledger(self.state).read_events()
        types = [e["type"] for e in events]
        self.assertEqual(types[-4:], ["handover", "graph_accepted", "claim", "route"])
        route_event = events[-1]
        self.assertEqual(route_event["node"], "item-1")
        self.assertIsInstance(route_event["single_legal_candidate"], bool)
        for event in events:
            self.assertEqual(validate_event(event), event)
        self.assertTrue({"placement", "agent", "model", "effort", "account", "family", "single_legal_candidate"} <= set(route_event))

    def _prepare_route(self):
        self.seed_writer_receipt(family="anthropic")
        self.write_handover(writer={"actual_family": "anthropic", "verified": True, "verified_by": "ledger", "status": "verified"}, writer_node={"id": "writer-1", "type": "implement", "risk": "small", "actual_family": "anthropic", "mainline": "writer-main"})
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        next_code, next_rows, _ = self.invoke("next")
        self.assertEqual(next_code, 0)
        self.assertEqual(next_rows[0].get("node"), "item-1")

    def test_direct_route_rejects_bad_gateway_files_before_collecting(self):
        self._prepare_route()
        config, snapshot = load_cli_config_snapshot(stamp=True)
        snapshot["key_allow"] = []
        for lane in config["lanes"]["lanes"]:
            lane["key"] = "direct"
        root = Path(self.tmp.name)
        write_config_fragments(root, config)
        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(root)}), \
                patch("workro.cli.readings.snapshot", return_value=snapshot) as collect:
            for filename in ("config.json", "keyallow-map.json"):
                path = root / filename
                for problem in ("fifo", "directory", "invalid JSON"):
                    with self.subTest(filename=filename, problem=problem):
                        if problem == "fifo":
                            os.mkfifo(path)
                        elif problem == "directory":
                            path.mkdir()
                        else:
                            path.write_text("{invalid")
                        code, rows, _ = self.invoke("route", "item-1")
                        if problem == "directory":
                            path.rmdir()
                        else:
                            path.unlink()
                        self.assertEqual(code, 1, rows)
                        self.assertFalse(rows[0]["routed"])
                        self.assertIn(filename, rows[0]["reason"])
            collect.assert_not_called()
            self.assertEqual(self.invoke("route", "item-1")[0], 0)

    def test_route_gateway_allow_provider_routes_allowed_account(self):
        self._prepare_route()
        config, snapshot = load_cli_config_snapshot(stamp=True)
        gateway_calls = []
        def gateway_runner(argv, timeout=None, env=None):
            gateway_calls.append(argv)
            return (0, "  Synthetic Group          group/synth   order                  gw/google/gemini-2.5-pro\n")
        def snapshot_wrapper(*args, **kwargs):
            snapshot["key_allow"] = kwargs["key_allow_provider"](snapshot["accounts"])
            return snapshot
        with patch("workro.cli.load_config", return_value=config), patch("workro.cli.keyallow._load_gateway_config", return_value=({"gateway_cmd": "/example/bin/gw", "gateway_prefix": "gw"}, {"agy": "google"})), patch("workro.cli.readings.snapshot", side_effect=snapshot_wrapper):
            code, rows, _ = self.invoke("route", "item-1", gateway_runner=gateway_runner)
        self.assertEqual(code, 0, rows)
        self.assertTrue(gateway_calls)
        self.assertEqual(rows[0]["decision"]["account"], "acct-c1")
        self.assertTrue(any(e.get("type") == "route" for e in Ledger(self.state).read_events()))

    def test_route_gateway_failure_blocks_without_event(self):
        self._prepare_route()
        config, snapshot = load_cli_config_snapshot(stamp=True)
        for gateway_result in ((1, ""), (0, "garbage")):
            with self.subTest(gateway_result=gateway_result):
                def gateway_runner(argv, timeout=None, env=None, result=gateway_result):
                    return result
                def snapshot_wrapper(*args, **kwargs):
                    snapshot["key_allow"] = kwargs["key_allow_provider"](snapshot["accounts"])
                    return snapshot
                with patch("workro.cli.load_config", return_value=config), patch("workro.cli.keyallow._load_gateway_config", return_value=({"gateway_cmd": "/example/bin/gw", "gateway_prefix": "gw"}, {"agy": "google"})), patch("workro.cli.readings.snapshot", side_effect=snapshot_wrapper):
                    code, rows, _ = self.invoke("route", "item-1", gateway_runner=gateway_runner)
                self.assertEqual(code, 1, rows)
                self.assertFalse(any(e.get("type") == "route" for e in Ledger(self.state).read_events()))
                self.assertTrue(all(entry.get("allowed") is None for entry in snapshot["key_allow"]))

    def test_route_provider_does_not_receive_rated_models(self):
        self._prepare_route()
        provider = lambda accounts: []
        snapshot = {"taken_at": datetime.now(timezone.utc).isoformat(), "accounts": [], "key_allow": [], "local": {}}
        with patch("workro.cli.load_config", return_value={"routing": {}, "lanes": {}}), patch("workro.cli.keyallow.make_key_allow_provider", return_value=provider) as factory, patch("workro.cli.readings.snapshot", return_value=snapshot):
            self.invoke("route", "item-1")
        self.assertNotIn("rated_models", factory.call_args.kwargs)

    def test_route_surfaces_capacity_source_missing_when_env_unset(self):
        self._prepare_route()
        config, _snapshot = load_cli_config_snapshot()
        for lane in config["lanes"]["lanes"]:
            lane["key"] = "direct"
        root = Path(self.tmp.name)
        write_config_fragments(root, config)
        cleaned_env = dict(os.environ)
        cleaned_env.pop("WORKRO_CAPACITY_SCRIPT", None)
        cleaned_env["WORKRO_CONFIG_DIR"] = str(root)

        def forbidden_runner(argv, timeout=None, env=None):
            raise AssertionError(f"runner must not be called when capacity source is missing: {argv!r}")

        with patch.dict(os.environ, cleaned_env, clear=True):
            code, rows, _ = self.invoke("route", "item-1", runner=forbidden_runner)
        self.assertEqual(code, 1, rows)
        self.assertFalse(rows[0]["routed"])
        self.assertEqual(rows[0]["reason"], "capacity_source_missing")

    def test_review_handover_is_single_claimable_node(self):
        self.seed_writer_receipt()
        self.write_handover()
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        code, rows, _ = self.invoke("next")
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]["node"], "item-1")
        types = [e["type"] for e in Ledger(self.state).read_events()]
        self.assertEqual(types[-3:], ["handover", "graph_accepted", "claim"])

    def test_implement_split_plans_without_external_done_event(self):
        self.write_handover(kind="implement", source={"plan_sha256": "a" * 64, "approval": "approval-1"}, draft_split=[{"id": "impl", "type": "implement", "hard_deps": [], "owned_files": [], "source": {"plan_sha256": "a" * 64, "approval": "approval-1"}, "data": {}}, {"id": "rev", "type": "review", "graph": "g-1", "hard_deps": ["impl"], "owned_files": [], "data": {}}])
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        code, rows, err = self.invoke("plan", "item-1")
        self.assertEqual(code, 0, (rows, err))
        events = Ledger(self.state).read_events()
        self.assertFalse(any(event.get("type") == "external_done" for event in events))
        self.assertEqual(self.invoke("next")[1][0]["node"], "impl")

    def test_rejected_plan_has_no_synthetic_writer_completion(self):
        self.write_handover(kind="implement", source={"plan_sha256": "a" * 64, "approval": "approval-1"}, draft_split=[{"id": "bad", "type": "bogus", "hard_deps": [], "owned_files": [], "data": {}}])
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "item-1")[0], 2)
        self.assertFalse(any(event.get("type") == "external_done" for event in Ledger(self.state).read_events()))

    def test_review_handover_plan_requires_ledger_writer_receipt(self):
        self.write_handover()
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        code, _, _ = self.invoke("plan", "item-1")
        self.assertEqual(code, 2)
        self.assertEqual(Ledger(self.state).read_events()[-1]["reason"], "writer_not_in_ledger")

    def test_review_handover_plan_binds_family_from_ledger_receipt(self):
        self.seed_writer_receipt(family="openai")
        self.write_handover(writer={"actual_family": "google", "verified": True, "verified_by": "ledger", "status": "verified"})
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        accepted = next(event for event in Ledger(self.state).read_events() if event["type"] == "graph_accepted")
        self.assertEqual(accepted["family"], "openai")

    def test_g7_review_plan_rejects_impossible_receipt_accepted_and_unbound_receipts(self):
        bad_seeds = (
            (
                "impossible_receipt_accepted",
                [{"type": "receipt", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 1, "status": "accepted", "family": "google"}],
            ),
            (
                "completed_without_submit",
                [{"type": "receipt", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 1, "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": "ctx_w1", "family": "google"}],
            ),
            (
                "mismatched_dispatch_id",
                [
                    {"type": "submit", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 1, "placement": "local_orca_worker", "state": "submitted", "status": "submitted", "sample_ref": "ctx_w1"},
                    {"type": "receipt", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 2, "placement": "local_orca_worker", "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": "ctx_other", "family": "google"},
                ],
            ),
            (
                "failed_bound_receipt",
                [
                    {"type": "route", "node": "writer-1", "attempt": 1, "fence": 1, "family": "google", "reason": "routed"},
                    {"type": "submit", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 1, "placement": "local_orca_worker", "family": "google", "state": "submitted", "status": "submitted", "sample_ref": "ctx_w1"},
                    {"type": "receipt", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 2, "placement": "local_orca_worker", "state": "failed", "status": "failed", "exit_code": 1, "sample_ref": "ctx_w1", "family": "google"},
                ],
            ),
            (
                "receipt_only_family_without_route_or_submit_family",
                [
                    {"type": "submit", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 1, "placement": "local_orca_worker", "state": "submitted", "status": "submitted", "sample_ref": "ctx_w1"},
                    {"type": "receipt", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 2, "placement": "local_orca_worker", "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": "ctx_w1", "family": "google"},
                ],
            ),
            (
                "contradictory_route_and_submit_family",
                [
                    {"type": "route", "node": "writer-1", "attempt": 1, "fence": 1, "family": "openai", "reason": "routed"},
                    {"type": "submit", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 1, "placement": "local_orca_worker", "family": "google", "state": "submitted", "status": "submitted", "sample_ref": "ctx_w1"},
                    {"type": "receipt", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 2, "placement": "local_orca_worker", "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": "ctx_w1", "family": "google"},
                ],
            ),
        )
        for label, seed_events in bad_seeds:
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                Ledger(self.state).append_many(seed_events)
                self.write_handover()
                self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
                code, _, _ = self.invoke("plan", "item-1")
                self.assertEqual(code, 2)
                self.assertEqual(Ledger(self.state).read_events()[-1]["reason"], "writer_not_in_ledger")

    def test_g7_review_plan_uses_routed_dispatch_family_never_worker_reported_receipt_family(self):
        # Writer was routed & dispatched as openai, but receipt carries a self-reported "google" family.
        # Review binding must take "openai" from the route/dispatch record, never "google" from the receipt.
        Ledger(self.state).append_many([
            {"type": "route", "node": "writer-1", "attempt": 1, "fence": 1, "placement": "local", "lane": "local_orca_worker", "family": "openai", "single_legal_candidate": True, "reason": "routed"},
            {"type": "submit", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 1, "placement": "local_orca_worker", "family": "openai", "state": "submitted", "status": "submitted", "sample_ref": "ctx_w1"},
            {"type": "receipt", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 2, "placement": "local_orca_worker", "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": "ctx_w1", "family": "google"},
        ])
        self.write_handover(writer={"actual_family": "google", "verified": True, "verified_by": "ledger", "status": "verified"})
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        accepted = next(event for event in Ledger(self.state).read_events() if event["type"] == "graph_accepted")
        self.assertEqual(accepted["family"], "openai")

    def test_review_handover_plan_rejects_missing_writer_node(self):
        ledger = Ledger(self.state)
        ledger.append({
            "type": "handover",
            "node": "legacy-1",
            "repo": "example/repo",
            "node_type": "review",
            "risk": "small",
            "timestamp": "2026-12-09T10:00:00Z",
            "graph": json.dumps({"item_ref": "legacy-1", "kind": "review", "acceptance": ["checks pass"], "data_level": "normal", "writer": {"actual_family": "google", "verified": True, "verified_by": "ledger", "status": "verified"}}, ensure_ascii=True, separators=(",", ":")),
            "acceptance": ["checks pass"],
            "data_level": "normal",
        })
        code, rows, _ = self.invoke("plan", "legacy-1")
        self.assertEqual(code, 2)
        self.assertEqual(Ledger(self.state).read_events()[-1]["reason"], "missing_writer_node")

    def test_rejected_handover_is_not_schedulable(self):
        self.write_handover(writer=None)
        self.invoke("intake-handover", self.handover)
        self.assertEqual(self.invoke("plan", "item-1")[0], 2)
        self.assertEqual(Ledger(self.state).read_events()[-1]["reason"], "writer_not_in_ledger")
        with self.assertRaises(Exception):
            cli._scheduler_for(Ledger(self.state).read_events(), Ledger(self.state))

    def test_plan_rejects_review_handover_with_split_sha256(self):
        ledger = Ledger(self.state)
        split = [{"id": "s1", "type": "diagnose", "hard_deps": [], "owned_files": [], "data": {}}]
        split_raw = json.dumps(split, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        split_digest = __import__("hashlib").sha256(split_raw).hexdigest()
        split_dir = os.path.join(self.state, "handover-splits")
        os.makedirs(split_dir, exist_ok=True)
        with open(cli._split_path("rev-split-legacy", self.state), "wb") as fh:
            fh.write(split_raw)
        ledger.append({
            "type": "handover",
            "node": "rev-split-legacy",
            "repo": "example/repo",
            "node_type": "review",
            "risk": "small",
            "timestamp": "2026-12-09T10:00:00Z",
            "graph": json.dumps({"item_ref": "rev-split-legacy", "kind": "review", "acceptance": ["checks pass"], "data_level": "normal", "writer_node": {"id": "writer-1", "type": "implement", "risk": "small", "actual_family": "google", "mainline": "writer-main"}}, ensure_ascii=True, separators=(",", ":")),
            "acceptance": ["checks pass"],
            "data_level": "normal",
            "split_sha256": split_digest,
        })
        self.seed_writer_receipt()
        code, _, _ = self.invoke("plan", "rev-split-legacy")
        self.assertEqual(code, 2)
        self.assertEqual(ledger.read_events()[-1]["reason"], "invalid_review_handover")

    def test_node_id_collision_with_accepted_graph_uses_string_ids(self):
        self.write_handover(kind="implement", source={"plan_sha256": "a" * 64, "approval": "approval-1"}, draft_split=[{"id": "same", "type": "diagnose", "hard_deps": [], "owned_files": [], "data": {}}])
        self.invoke("intake-handover", self.handover)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        self.write_handover(item_ref="item-2", kind="implement", source={"plan_sha256": "a" * 64, "approval": "approval-1"}, draft_split=[{"id": "same", "type": "diagnose", "hard_deps": [], "owned_files": [], "data": {}}])
        self.invoke("intake-handover", self.handover)
        Ledger(self.state).append({"type": "claim", "node": "same", "attempt": 1, "fence": 1, "timestamp": 1, "lease_until": 2, "status": "claimed"})
        self.assertEqual(self.invoke("plan", "item-2")[0], 2)
        self.assertEqual(Ledger(self.state).read_events()[-1]["reason"], "node_id_collision")

    def test_intake_rejects_duplicate_item_ref(self):
        self.write_handover(kind="diagnose")
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 2)
        self.assertEqual(Ledger(self.state).read_events()[-1]["type"], "handover")

    def test_route_writer_binding_never_uses_later_writer_family_event(self):
        self.seed_writer_receipt(family="google")
        self.write_handover()
        self.invoke("intake-handover", self.handover)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        self.invoke("next")
        Ledger(self.state).append({"type": "receipt", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 1, "status": "accepted", "family": "anthropic"})
        before = len(Ledger(self.state).read_events())
        code, rows, _ = self.invoke("route", "item-1")
        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["reason"], "writer_family_mismatch")
        self.assertEqual(rows[0]["excluded"], [])
        self.assertEqual(len(Ledger(self.state).read_events()), before)

    def test_route_writer_binding_flags_any_prior_mismatch_even_if_later_event_matches(self):
        self.seed_writer_receipt(family="google")
        self.write_handover()
        self.invoke("intake-handover", self.handover)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        self.invoke("next")
        ledger = Ledger(self.state)
        ledger.append({"type": "receipt", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 2, "status": "accepted", "family": "anthropic"})
        ledger.append({"type": "accept", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 3, "status": "accepted", "family": "google"})
        before = len(ledger.read_events())
        code, rows, _ = self.invoke("route", "item-1")
        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["reason"], "writer_family_mismatch")
        self.assertEqual(rows[0]["excluded"], [])
        self.assertEqual(len(ledger.read_events()), before)

    def test_next_and_route_cover_all_accepted_graphs(self):
        self.write_handover(kind="diagnose")
        self.invoke("intake-handover", self.handover)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        self.write_handover(item_ref="item-2", kind="diagnose")
        self.invoke("intake-handover", self.handover)
        self.assertEqual(self.invoke("plan", "item-2")[0], 0)
        code, rows, _ = self.invoke("next")
        self.assertEqual(code, 0)
        self.assertIn(rows[0]["node"], {"item-1", "item-2"})

    def test_plan_rejects_already_accepted_or_rejected_handover(self):
        self.write_handover(kind="diagnose")
        self.invoke("intake-handover", self.handover)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        self.assertEqual(self.invoke("plan", "item-1")[0], 2)
        self.assertEqual(Ledger(self.state).read_events()[-1]["type"], "graph_accepted")

    def test_review_split_and_empty_split_rejected_at_intake(self):
        self.write_handover(draft_split=[])
        code, rows, _ = self.invoke("intake-handover", self.handover)
        self.assertEqual(code, 2)
        self.assertEqual(rows[0]["error"], "invalid handover")
        self.write_handover(draft_split=[{"id": "review-split", "type": "review"}])
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 2)

    def test_review_handover_rejects_split_sha256_at_intake(self):
        self.write_handover()
        with open(self.handover, encoding="utf-8") as fh:
            payload = json.load(fh)
        payload["split_sha256"] = "a" * 64
        with open(self.handover, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 2)
        self.assertEqual(Ledger(self.state).read_events(), [])

    def test_review_handover_missing_writer_node_rejected_at_intake(self):
        self.write_handover(writer_node=None)
        code, rows, _ = self.invoke("intake-handover", self.handover)
        self.assertEqual(code, 2)
        self.assertIn("writer_node", rows[0]["error"])
        self.assertEqual(Ledger(self.state).read_events(), [])

    def test_implement_empty_draft_split_rejected_at_intake(self):
        self.write_handover(kind="implement", source={"plan_sha256": "a" * 64, "approval": "approval-1"}, draft_split=[])
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 2)
        self.assertEqual(Ledger(self.state).read_events(), [])

    def test_node_id_collision_includes_writer_and_accepted_split_ids(self):
        for label, clash_id, seed_writer in (
            ("writer_node_id", "writer-1", True),
            ("accepted_split_node_ids", "split-node", False),
        ):
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                if seed_writer:
                    self.seed_writer_receipt()
                    self.write_handover(
                        writer=verified_writer(),
                        writer_node={"id": "writer-1", "type": "implement", "risk": "small", "actual_family": "google", "mainline": "writer-main"},
                    )
                else:
                    self.write_handover(
                        kind="implement",
                        source={"plan_sha256": "a" * 64, "approval": "approval-1"},
                        draft_split=[{"id": clash_id, "type": "diagnose", "hard_deps": [], "owned_files": [], "data": {}}],
                    )
                self.invoke("intake-handover", self.handover)
                self.assertEqual(self.invoke("plan", "item-1")[0], 0)
                self.write_handover(
                    item_ref="item-2",
                    kind="implement",
                    source={"plan_sha256": "a" * 64, "approval": "approval-1"},
                    draft_split=[{"id": clash_id, "type": "diagnose", "hard_deps": [], "owned_files": [], "data": {}}],
                )
                self.invoke("intake-handover", self.handover)
                self.assertEqual(self.invoke("plan", "item-2")[0], 2)
                self.assertEqual(Ledger(self.state).read_events()[-1]["reason"], "node_id_collision")

    def test_intake_item_ref_collides_with_accepted_writer_node_id(self):
        self.seed_writer_receipt()
        self.write_handover(writer={"actual_family": "google", "verified": True, "verified_by": "ledger", "status": "verified"}, writer_node={"id": "writer-1", "type": "implement", "risk": "small", "actual_family": "google", "mainline": "writer-main"})
        self.invoke("intake-handover", self.handover)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        before = len(Ledger(self.state).read_events())
        self.write_handover(item_ref="writer-1", kind="diagnose")
        code, rows, _ = self.invoke("intake-handover", self.handover)
        self.assertEqual(code, 2)
        self.assertIn("item_ref already exists", rows[0]["error"])
        self.assertEqual(len(Ledger(self.state).read_events()), before)

    def test_route_checks_claim_before_review_exclusion(self):
        self.seed_writer_receipt()
        self.write_handover(writer={"actual_family": "google", "verified": True, "verified_by": "ledger", "status": "verified"}, writer_node={"id": "writer-1", "type": "implement", "risk": "small", "actual_family": "google", "mainline": "writer-main"})
        self.invoke("intake-handover", self.handover)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        with patch("workro.cli.Scheduler.review_exclusion", return_value={"blocked": True, "reason": "synthetic_block", "excluded": {"google"}, "eligible": set()}):
            code, rows, _ = self.invoke("route", "item-1")
        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["reason"], "node_not_claimed")
        self.assertEqual(rows[0]["excluded"], [])

    def test_route_refuses_unplanned_graph(self):
        self.write_handover(kind="diagnose")
        self.invoke("intake-handover", self.handover)
        code, rows, _ = self.invoke("route", "item-1")
        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["reason"], "graph_not_accepted")

    def test_review_handover_plans_single_node_without_implement_writer(self):
        self.seed_writer_receipt()
        self.write_handover()
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        code, rows, _ = self.invoke("plan", "item-1")
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]["nodes"], ["item-1"])

    def test_writer_family_binding_comes_from_graph_accepted_not_handover_writer(self):
        self.seed_writer_receipt(family="openai")
        self.write_handover(writer={"actual_family": "anthropic", "verified": True, "verified_by": "ledger", "status": "verified"}, writer_node={"id": "writer-1", "type": "implement", "risk": "small", "actual_family": "anthropic", "mainline": "writer-main"})
        self.invoke("intake-handover", self.handover)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        accepted = next(event for event in Ledger(self.state).read_events() if event["type"] == "graph_accepted")
        self.assertEqual(accepted["family"], "openai")
        scheduler = cli._scheduler_for(Ledger(self.state).read_events(), Ledger(self.state), "item-1")
        self.assertEqual(scheduler.nodes["item-1"]["writer"]["actual_family"], "openai")

    def test_plan_rejects_already_rejected_handover(self):
        self.write_handover(kind="diagnose")
        self.invoke("intake-handover", self.handover)
        ledger = Ledger(self.state)
        ledger.append({"type": "graph_rejected", "node": "item-1", "reason": "test"})
        code, rows, _ = self.invoke("plan", "item-1")
        self.assertEqual(code, 2)
        self.assertIn("handover already planned", rows[0]["error"])

    def test_next_does_not_claim_unplanned_graph(self):
        self.write_handover(kind="implement", source={"plan_sha256": "a" * 64, "approval": "approval-1"}, draft_split=[{"id": "split-a", "type": "diagnose", "hard_deps": [], "owned_files": [], "data": {}}])
        self.invoke("intake-handover", self.handover)
        code, rows, _ = self.invoke("next")
        self.assertEqual(code, 0)
        self.assertFalse(rows[0]["claimable"])
        self.assertFalse(any(event.get("type") == "claim" for event in Ledger(self.state).read_events()))

    def test_local_only_handover_routes_only_local_or_blocks(self):
        self.seed_writer_receipt()
        self.write_handover(data_level="local_only")
        self.invoke("intake-handover", self.handover)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        self.invoke("next")
        config, snapshot = load_cli_config_snapshot(stamp=True)
        with patch("workro.cli.load_config", return_value=config), patch("workro.cli.readings.snapshot", return_value=snapshot):
            code, rows, _ = self.invoke("route", "item-1")
        if code == 0:
            self.assertEqual(rows[0]["decision"]["placement"], "local")
        else:
            self.assertEqual(rows[0]["reason"], "data_level_local_only")
            self.assertFalse(any(event.get("type") == "route" for event in Ledger(self.state).read_events()))

    def test_phi_handover_data_level_blocks_cloud_only_routing(self):
        self.seed_writer_receipt()
        self.write_handover(data_level="phi")
        self.invoke("intake-handover", self.handover)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        self.invoke("next")
        config, _snapshot = load_cli_config_snapshot()
        config["lanes"]["lanes"] = [{
            "id": "agy-cloud",
            "agent": "agy",
            "account_lane": "agy",
            "placement": "agy_cloud",
            "priority": 0,
            "key": "direct",
            "status": "live",
            "entry": "fixture entry",
            "submit_point": "fixture submit",
            "reject_codes": [17],
            "probe": "fixture probe",
            "source": "default-unsourced",
        }]
        config["repo_policy"] = {
            "version": 1,
            "sha256": "a" * 64,
            "repos": {"example/repo": {"local_only": False}},
        }
        _config, snapshot = load_cli_config_snapshot(stamp=True)
        with patch("workro.cli.load_config", return_value=config), patch("workro.cli.readings.snapshot", return_value=snapshot):
            code, rows, _ = self.invoke("route", "item-1")
        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["reason"], "data_level_phi_no_model")
        self.assertFalse(any(event.get("type") == "route" for event in Ledger(self.state).read_events()))

    def test_route_refuses_unclaimed_unknown_done_and_unknown_submitted(self):
        for label, node, reason, prep, check_len in (
            ("unclaimed", "item-1", "node_not_claimed", "release", True),
            ("unknown", "missing", "unknown_node", None, False),
            ("done", "item-1", "node_not_claimed", "done", False),
            ("unknown_submitted", "item-1", "node_not_claimed", "unknown_submitted", False),
        ):
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                self._prepare_route()
                ledger = Ledger(self.state)
                before = None
                if prep == "release":
                    ledger.append({"type": "release", "node": "item-1", "fence": self._claim_fence(), "reason": "test"})
                    before = len(ledger.read_events())
                elif prep == "done":
                    fence = self._claim_fence()
                    ledger.append_many([
                        {"type": "submit", "node": "item-1", "attempt": 1, "fence": fence, "timestamp": 1, "state": "submitted", "status": "submitted", "sample_ref": "ctx_done_0001"},
                        {"type": "receipt", "node": "item-1", "attempt": 1, "fence": fence, "timestamp": 2, "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": "ctx_done_0001", "family": "anthropic"},
                    ])
                elif prep == "unknown_submitted":
                    ledger.append({"type": "unknown_submitted", "node": "item-1", "attempt": 1, "fence": self._claim_fence(), "timestamp": 1, "reason": "timeout"})
                code, rows, _ = self.invoke("route", node)
                self.assertEqual(code, 1)
                self.assertEqual(rows[0]["reason"], reason)
                if check_len:
                    self.assertEqual(len(ledger.read_events()), before)

    def test_route_refuses_blocked_review_and_returns_exclusions(self):
        self.seed_writer_receipt()
        self.write_handover(writer={"actual_family": "google", "verified": True, "verified_by": "ledger", "status": "verified"}, writer_node={"id": "writer-1", "type": "implement", "risk": "small", "actual_family": "google", "mainline": "writer-main"})
        self.invoke("intake-handover", self.handover)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        Ledger(self.state).append({"type": "claim", "node": "item-1", "attempt": 1, "fence": self._claim_fence(), "timestamp": 0, "lease_until": 100, "status": "claimed"})
        with patch("workro.cli.Scheduler.review_exclusion", return_value={"blocked": True, "reason": "synthetic_block", "excluded": {"google"}, "eligible": set()}):
            code, rows, _ = self.invoke("route", "item-1")
        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["reason"], "synthetic_block")
        self.assertIn("excluded", rows[0])

    def _plan_review_split(self, writers, reviews, risk):
        split = [
            {"id": writer, "type": "implement", "owned_files": [f"src/{writer}.py"], "hard_deps": [],
             "source": {"plan_sha256": "a" * 64, "approval": "approval-1"}}
            for writer in writers
        ] + reviews
        self.write_handover(kind="implement", risk_tier=risk, draft_split=split)
        code, rows, _ = self.invoke("intake-handover", self.handover)
        self.assertEqual(code, 0, rows)
        code, rows, _ = self.invoke("plan", "item-1")
        self.assertEqual(code, 0, rows)

    def _claim_split_node(self, node):
        with patch.dict(os.environ, {"WORKRO_NEXT_NODE": node}):
            code, rows, _ = self.invoke("next")
        self.assertEqual(code, 0, rows)
        self.assertEqual(rows[0].get("node"), node, rows)

    def _complete_split_node(self, node, family, model):
        self._claim_split_node(node)
        fence = self._claim_fence(node)
        sample_ref = f"ctx_{node}_1"
        Ledger(self.state).append_many([
            {"type": "submit", "node": node, "attempt": 1, "fence": fence, "timestamp": 1,
             "family": family, "model": model, "state": "submitted", "status": "submitted", "sample_ref": sample_ref},
            {"type": "receipt", "node": node, "attempt": 1, "fence": fence, "timestamp": 2,
             "family": family, "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": sample_ref},
        ])

    def _split_review_readings(self, families):
        config, snapshot = load_cli_config_snapshot(stamp=True)
        config["routing"]["ratings"] = [row for row in config["routing"]["ratings"] if row["family"] in families]
        return config, snapshot

    def _route_split_review(self, node, *, families, check_backpressure=False):
        self._claim_split_node(node)
        config, snapshot = self._split_review_readings(families)
        with patch("workro.cli.load_config", return_value=config), \
                patch("workro.cli.readings.snapshot", return_value=snapshot):
            if check_backpressure:
                available = snapshot["local"]
                snapshot["local"] = {"active_workers": 9, "external_procs": 2, "state": "exhausted"}
                ledger = Ledger(self.state)
                before = ledger.read_events()
                code, rows, _ = self.invoke("route", node)
                self.assertEqual(code, 1, rows)
                self.assertEqual(rows[0]["reason"], "backpressure", rows)
                self.assertEqual(ledger.read_events(), before)
                snapshot["local"] = available
            code, rows, _ = self.invoke("route", node)
        self.assertEqual(code, 0, rows)
        event = Ledger(self.state).read_events()[-1]
        self.assertEqual((event["type"], event["node"]), ("route", node))
        return rows[0]["decision"]

    def _prepare_secondary_blind_review(self):
        self._plan_review_split(["writer"], [
            {"id": "primary", "type": "review", "hard_deps": ["writer"], "review_role": "blind_primary"},
            {"id": "secondary", "type": "review", "hard_deps": ["writer"], "review_role": "blind_secondary"},
            {"id": "security", "type": "review", "hard_deps": ["writer"], "review_role": "security"},
        ], "high")
        self._complete_split_node("writer", "anthropic", "claude-sonnet-4-6")
        self._complete_split_node("primary", "openai", "gpt-5.4")

    def test_route_applies_blind_sibling_family_exclusion(self):
        self._prepare_secondary_blind_review()

        decision = self._route_split_review(
            "secondary", families={"openai", "anthropic", "xai"}, check_backpressure=True,
        )

        self.assertEqual(decision["family"], "xai", decision)
        self.assertTrue(decision["single_legal_candidate"], decision)
        self.assertIn({"cand": "codex-local/gpt-5.4", "reason": "writer_family"}, decision["excluded"])
        self.assertIn({"cand": "claude-local/claude-sonnet-4-6", "reason": "writer_family"}, decision["excluded"])

    def test_reroute_after_lane_failure_preserves_blind_sibling_and_writer_exclusions(self):
        self._prepare_secondary_blind_review()
        self._claim_split_node("secondary")
        config, snapshot = self._split_review_readings({"openai", "anthropic", "xai", "google"})
        ledger = Ledger(self.state)
        with patch("workro.cli.load_config", return_value=config), \
                patch("workro.cli.readings.snapshot", return_value=snapshot):
            code, rows, _ = self.invoke("route", "secondary")
            self.assertEqual(code, 0, rows)
            self.assertEqual(rows[0]["decision"]["lane_id"], "grok-local")
            ledger.append({
                "type": "dispatch_failed", "status": "pre_submit_failure", "node": "secondary",
                "lane": "grok-local", "attempt": 1, "fence": self._claim_fence("secondary"),
                "reason": "fixture_failure",
            })

            code, rows, _ = self.invoke("route", "secondary")

        self.assertEqual(code, 0, rows)
        decision = rows[0]["decision"]
        self.assertEqual((decision["lane_id"], decision["family"]), ("agy-local", "google"), decision)
        self.assertIn({"cand": "grok-local", "reason": "lane_excluded:grok-local:dispatch_failed"}, decision["excluded"])
        self.assertIn({"cand": "codex-local/gpt-5.4", "reason": "writer_family"}, decision["excluded"])
        self.assertIn({"cand": "claude-local/claude-sonnet-4-6", "reason": "writer_family"}, decision["excluded"])

    def test_high_risk_route_uses_all_upstream_writer_families(self):
        writers = [
            {"id": node, "type": "implement", "risk": risk, "owned_files": [f"src/{node}.py"],
             "source": {"plan_sha256": "a" * 64, "approval": "approval-1"}}
            for node, risk in (("impl-high", "high"), ("impl-low", "normal"))
        ]
        reviews = [
            {"id": role, "type": "review", "review_role": role, "review_of": "impl-high",
             "hard_deps": ["impl-high", "impl-low"]}
            for role in ("blind_primary", "blind_secondary", "security")
        ]
        self.write_handover(kind="implement", risk_tier="high", draft_split=writers + reviews)
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        code, rows, _ = self.invoke("plan", "item-1")
        self.assertEqual(code, 0, rows)
        self._complete_split_node("impl-high", "openai", "gpt-5.4")
        self._complete_split_node("impl-low", "google", "gemini-2.5-pro")
        self._claim_split_node("blind_primary")
        ledger = Ledger(self.state)
        before = ledger.read_events()
        scheduler = cli._scheduler_for(before, ledger)
        self.assertEqual(scheduler.nodes["blind_primary"].get("writer", {}).get("actual_families"), ["google", "openai"])
        self.assertEqual(scheduler.review_exclusion("blind_primary")["required_reviewer_families"], 2)

        config, snapshot = self._split_review_readings({"anthropic", "openai", "google", "xai"})
        ratings = config["routing"]["ratings"]
        next(r for r in ratings if r["family"] == "anthropic")["priority"] = 0
        config["routing"]["ratings"] = [r for r in ratings if r["family"] != "xai"]
        with patch("workro.cli.load_config", return_value=config), patch("workro.cli.readings.snapshot", return_value=snapshot):
            code, rows, _ = self.invoke("route", "blind_primary")
            self.assertEqual((code, rows[0]["reason"]), (1, "two_reviewer_families_unavailable"))
            self.assertEqual(ledger.read_events(), before)
            config["routing"]["ratings"] = ratings
            code, rows, _ = self.invoke("route", "blind_primary")
            self.assertEqual(code, 0, rows)
            primary = rows[0]["decision"]
            self.assertEqual((primary["family"], primary["second_reviewer"]["family"]), ("anthropic", "xai"))
            self._claim_split_node("blind_secondary")
            scheduler = cli._scheduler_for(ledger.read_events(), ledger)
            self.assertEqual(scheduler.review_exclusion("blind_secondary")["required_reviewer_families"], 1)
            code, rows, _ = self.invoke("route", "blind_secondary")
            self.assertEqual(code, 0, rows)
            secondary = rows[0]["decision"]
            self.assertEqual(secondary["family"], "xai")
            self.assertNotIn("second_reviewer", secondary)

    def test_route_checks_model_lineage_before_appending_review_route(self):
        self._prepare_route()
        ledger = Ledger(self.state)
        before = ledger.read_events()
        config, snapshot = self._split_review_readings({"anthropic", "openai"})
        decision = {"placement": "local", "agent": "codex", "effort": "high", "account": "acct-a1",
                    "family": "openai", "single_legal_candidate": True}
        with (patch("workro.cli.load_config", return_value=config),
              patch("workro.cli.readings.snapshot", return_value=snapshot),
              patch("workro.cli.route_node") as router):
            for model, reason in (("claude-sonnet-4-6", "no_eligible_reviewer_family"),
                                  ("unmapped-model", "no_legal_candidate"), ("grok-4", "no_legal_candidate")):
                with self.subTest(model=model):
                    router.return_value = {**decision, "model": model}
                    code, rows, _ = self.invoke("route", "item-1")
                    self.assertEqual((code, rows[0].get("reason")), (1, reason), rows)
                    self.assertEqual(ledger.read_events(), before)

    def test_route_applies_all_draft_split_writer_families(self):
        self._plan_review_split(["writer-a", "writer-b"], [
            {"id": "review", "type": "review", "hard_deps": ["writer-a", "writer-b"]},
        ], "normal")
        self._complete_split_node("writer-a", "openai", "gpt-5.4")
        self._complete_split_node("writer-b", "anthropic", "claude-sonnet-4-6")

        decision = self._route_split_review("review", families={"openai", "anthropic", "xai"})

        self.assertEqual(decision["family"], "xai", decision)
        self.assertIn({"cand": "codex-local/gpt-5.4", "reason": "writer_family"}, decision["excluded"])
        self.assertIn({"cand": "claude-local/claude-sonnet-4-6", "reason": "writer_family"}, decision["excluded"])

    def test_g1_route_refusal_includes_excluded_list(self):
        self._prepare_route()
        config, snapshot = load_cli_config_snapshot(stamp=True)
        snapshot["local"] = {"active_workers": 9, "external_procs": 2, "state": "exhausted"}
        for lane in config["lanes"]["lanes"]:
            if lane.get("placement") != "local":
                lane["status"] = "stopped"
        with patch("workro.cli.load_config", return_value=config), patch("workro.cli.readings.snapshot", return_value=snapshot):
            code, rows, _ = self.invoke("route", "item-1")
        self.assertEqual(code, 1, rows)
        self.assertFalse(rows[0]["routed"])
        # Review nodes blocked solely by local_capacity now return backpressure instead of no_legal_candidate.
        self.assertEqual(rows[0]["reason"], "backpressure")
        self.assertIsInstance(rows[0].get("excluded"), list)
        self.assertTrue(
            any(entry.get("reason") == "local_capacity" for entry in rows[0]["excluded"]),
            rows[0],
        )
        self.assertFalse(any(e.get("type") == "route" for e in Ledger(self.state).read_events()))

    def test_route_refuses_writer_family_mismatch(self):
        self.seed_writer_receipt(family="anthropic")
        self.write_handover(writer={"actual_family": "anthropic", "verified": True, "verified_by": "ledger", "status": "verified"}, writer_node={"id": "writer-1", "type": "implement", "risk": "small", "actual_family": "anthropic", "mainline": "writer-main"})
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        self.invoke("next")
        Ledger(self.state).append({"type": "receipt", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 1, "status": "accepted", "family": "google"})
        code, rows, _ = self.invoke("route", "item-1")
        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["reason"], "writer_family_mismatch")
        self.assertEqual(rows[0]["excluded"], [])

    def test_ruling3_writer_binding_ignores_earlier_failed_attempt_family(self):
        # Writer-1 failed attempt 1 on google, then succeeded attempt 2 on openai.
        # Review binding must use attempt 2 ("openai") and ignore attempt 1's failed "google" events.
        Ledger(self.state).append_many([
            {"type": "claim", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 1, "lease_until": 600, "status": "claimed"},
            {"type": "route", "node": "writer-1", "attempt": 1, "fence": 1, "placement": "local", "lane": "agy-local", "family": "google", "single_legal_candidate": True, "reason": "routed"},
            {"type": "submit", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 2, "placement": "local_orca_worker", "family": "google", "state": "submitted", "status": "submitted", "sample_ref": "ctx_w_fail_1"},
            {"type": "receipt", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 3, "placement": "local_orca_worker", "state": "failed", "status": "failed", "exit_code": 1, "sample_ref": "ctx_w_fail_1", "family": "google"},
            {"type": "claim", "node": "writer-1", "attempt": 2, "fence": 2, "timestamp": 4, "lease_until": 600, "status": "claimed"},
            {"type": "route", "node": "writer-1", "attempt": 2, "fence": 2, "placement": "local", "lane": "codex-local", "family": "openai", "single_legal_candidate": True, "reason": "routed"},
            {"type": "submit", "node": "writer-1", "attempt": 2, "fence": 2, "timestamp": 5, "placement": "local_orca_worker", "family": "openai", "state": "submitted", "status": "submitted", "sample_ref": "ctx_w_ok_2"},
            {"type": "receipt", "node": "writer-1", "attempt": 2, "fence": 2, "timestamp": 6, "placement": "local_orca_worker", "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": "ctx_w_ok_2", "family": "openai"},
        ])
        self.write_handover(writer={"actual_family": "google", "verified": True, "verified_by": "ledger", "status": "verified"})
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        accepted = next(e for e in Ledger(self.state).read_events() if e["type"] == "graph_accepted")
        self.assertEqual(accepted["family"], "openai")
        self.assertEqual(self.invoke("next")[0], 0)

        config, snapshot = load_cli_config_snapshot(stamp=True)
        with patch("workro.cli.load_config", return_value=config), patch("workro.cli.readings.snapshot", return_value=snapshot):
            code, rows, _ = self.invoke("route", "item-1")
        self.assertEqual(code, 0, rows)
        self.assertNotEqual(rows[0]["decision"]["family"], "openai")
        self.assertTrue(
            any(e.get("reason") == "writer_family" and "codex-local" in e.get("cand", "") for e in rows[0]["decision"]["excluded"]),
            rows[0]["decision"]["excluded"],
        )

    def test_ruling5_every_route_refusal_includes_excluded_array(self):
        # 1. graph_not_accepted
        c1, r1, _ = self.invoke("route", "item-1")
        self.assertEqual((c1, r1[0]["routed"], r1[0]["reason"], r1[0]["excluded"]), (1, False, "graph_not_accepted", []))
        # 2. unknown_node & node_not_claimed
        self.seed_writer_receipt(family="google")
        self.write_handover()
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        c2, r2, _ = self.invoke("route", "missing-node")
        self.assertEqual((c2, r2[0]["routed"], r2[0]["reason"], r2[0]["excluded"]), (1, False, "unknown_node", []))
        c3, r3, _ = self.invoke("route", "item-1")
        self.assertEqual((c3, r3[0]["routed"], r3[0]["reason"], r3[0]["excluded"]), (1, False, "node_not_claimed", []))
        # 3. already_submitted
        self.assertEqual(self.invoke("next")[0], 0)
        fence = self._claim_fence("item-1")
        Ledger(self.state).append({
            "type": "submit", "node": "item-1", "attempt": 1, "fence": fence, "timestamp": 10,
            "placement": "local_orca_worker", "family": "openai",
            "state": "submitted", "status": "submitted", "sample_ref": "ctx_sub_1",
        })
        c4, r4, _ = self.invoke("route", "item-1")
        self.assertEqual((c4, r4[0]["routed"], r4[0]["reason"], r4[0]["excluded"]), (1, False, "already_submitted", []))

    def test_superseded_pre_submit_route_ignored_on_review_route(self):
        # Within one attempt/fence: route google -> route openai -> submit openai -> complete.
        # Review must bind openai (from the submit record) and ignore the superseded google route.
        Ledger(self.state).append_many([
            {"type": "claim", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 1, "lease_until": 600, "status": "claimed"},
            {"type": "route", "node": "writer-1", "attempt": 1, "fence": 1, "placement": "local", "lane": "agy-local", "family": "google", "single_legal_candidate": True, "reason": "routed"},
            {"type": "route", "node": "writer-1", "attempt": 1, "fence": 1, "placement": "local", "lane": "codex-local", "family": "openai", "single_legal_candidate": True, "reason": "routed"},
            {"type": "submit", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 2, "placement": "local_orca_worker", "family": "openai", "state": "submitted", "status": "submitted", "sample_ref": "ctx_superseded_1"},
            {"type": "receipt", "node": "writer-1", "attempt": 1, "fence": 1, "timestamp": 3, "placement": "local_orca_worker", "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": "ctx_superseded_1", "family": "openai"},
        ])
        self.write_handover(writer={"actual_family": "google", "verified": True, "verified_by": "ledger", "status": "verified"})
        self.assertEqual(self.invoke("intake-handover", self.handover)[0], 0)
        self.assertEqual(self.invoke("plan", "item-1")[0], 0)
        self.assertEqual(self.invoke("next")[0], 0)

        base_config, snapshot = load_cli_config_snapshot(stamp=True)

        # 1. With only openai reviewer live -> refused with writer_family exclusion.
        openai_only_cfg = json.loads(json.dumps(base_config))
        openai_only_cfg["lanes"]["lanes"] = [
            lane for lane in openai_only_cfg["lanes"]["lanes"] if lane.get("id") == "codex-local"
        ]
        with patch("workro.cli.load_config", return_value=openai_only_cfg), patch("workro.cli.readings.snapshot", return_value=snapshot):
            rc_ref, rows_ref, _ = self.invoke("route", "item-1")
        self.assertEqual(rc_ref, 1, rows_ref)
        self.assertFalse(rows_ref[0]["routed"])
        self.assertEqual(rows_ref[0]["reason"], "no_legal_candidate")
        self.assertTrue(
            any(e.get("reason") == "writer_family" and "codex-local" in e.get("cand", "") for e in rows_ref[0]["excluded"]),
            rows_ref[0],
        )

        # 2. With google reviewer live -> succeeds and routes to google (excluding openai).
        google_and_openai_cfg = json.loads(json.dumps(base_config))
        google_and_openai_cfg["lanes"]["lanes"] = [
            lane for lane in google_and_openai_cfg["lanes"]["lanes"] if lane.get("id") in ("codex-local", "agy-local")
        ]
        with patch("workro.cli.load_config", return_value=google_and_openai_cfg), patch("workro.cli.readings.snapshot", return_value=snapshot):
            rc_ok, rows_ok, _ = self.invoke("route", "item-1")
        self.assertEqual(rc_ok, 0, rows_ok)
        self.assertTrue(rows_ok[0]["routed"])
        self.assertEqual(rows_ok[0]["decision"]["family"], "google")
        self.assertTrue(
            any(e.get("reason") == "writer_family" and "codex-local" in e.get("cand", "") for e in rows_ok[0]["decision"]["excluded"]),
            rows_ok[0]["decision"]["excluded"],
        )

    WRITER = {"node": "writer-1", "attempt": 1}
    REFUSED_ROUTE = {**WRITER, "type": "route", "fence": 1, "placement": "local", "lane": "agy-local", "family": "google", "single_legal_candidate": True, "reason": "routed"}
    REFUSED_RECEIPT = {**WRITER, "type": "receipt", "placement": "agy-local", "state": "before_submit_point", "status": "backpressure", "reason": "before_submit_point:pool_cap_reached", "family": "google"}
    COMPLETED_RUN = [
        {**WRITER, "type": "route", "fence": 1, "placement": "local", "lane": "codex-local", "family": "openai", "single_legal_candidate": True, "reason": "routed"},
        {**WRITER, "type": "submit", "fence": 1, "timestamp": 5, "placement": "codex-local", "family": "openai", "state": "submitted", "status": "submitted", "sample_ref": "ctx_completed"},
        {**WRITER, "type": "receipt", "fence": 1, "timestamp": 6, "placement": "codex-local", "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": "ctx_completed", "family": "openai"},
    ]

    def _claim_review_after(self, *writer_events):
        Ledger(self.state).append_many([
            {**self.WRITER, "type": "claim", "fence": 1, "timestamp": 1, "lease_until": 600, "status": "claimed"}, *writer_events,
        ])
        self.write_handover()
        for command in (("intake-handover", self.handover), ("plan", "item-1"), ("next",)):
            self.assertEqual(self.invoke(*command)[0], 0)

    def _route_review_with_live_lanes(self):
        config, snapshot = load_cli_config_snapshot(stamp=True)
        config["lanes"]["lanes"] = [lane for lane in config["lanes"]["lanes"] if lane.get("id") in ("codex-local", "agy-local")]
        with patch("workro.cli.load_config", return_value=config), patch("workro.cli.readings.snapshot", return_value=snapshot):
            code, rows, _ = self.invoke("route", "item-1")
        return code, rows[0]

    def _assert_review_routed(self):
        code, row = self._route_review_with_live_lanes()
        self.assertEqual((code, row["routed"]), (0, True), row)
        self.assertNotEqual(row["decision"]["family"], "openai")

    def _assert_review_family_mismatch(self):
        code, row = self._route_review_with_live_lanes()
        self.assertEqual((code, row.get("reason")), (1, "writer_family_mismatch"), row)

    def test_review_route_ignores_writer_receipt_before_submit_point(self):
        self._claim_review_after(self.REFUSED_ROUTE, self.REFUSED_RECEIPT, *self.COMPLETED_RUN)
        self._assert_review_routed()

    def test_review_route_ignores_only_receipts_without_a_standing_submit(self):
        refused = {**self.REFUSED_RECEIPT, "state": "retryable_failed"}
        for fence, submit_fence, routed in ((None, None, True), (None, 1, False), (1, 1, False), (1, None, True)):
            with self.subTest(fence=fence, submit_fence=submit_fence):
                receipt = refused if fence is None else {**refused, "fence": fence}
                submit = {**self.WRITER, "type": "submit", "status": "submitted", "family": "openai"}
                if submit_fence is not None: submit["fence"] = submit_fence
                earlier = [] if fence is None and submit_fence is None else [submit]
                events = [*earlier, receipt, *self.COMPLETED_RUN]
                self.assertEqual(cli._writer_binding_mismatched(events, "writer-1", "openai", False), not routed)
                self.assertTrue(cli._writer_binding_mismatched(events, "writer-1", "openai", True))
        unsent = {**self.WRITER, "type": "submit", "status": "failed", "family": "google"}
        self.assertTrue(cli._writer_binding_mismatched([unsent, *self.COMPLETED_RUN], "writer-1", "openai", False))
        # A receipt without attempt written after a standing submit still counts (wildcard attempt).
        no_att = {k: v for k, v in refused.items() if k != "attempt"}
        standing = {**self.WRITER, "type": "submit", "fence": 1, "status": "submitted", "family": "openai"}
        self.assertTrue(cli._writer_binding_mismatched([standing, no_att, *self.COMPLETED_RUN], "writer-1", "openai", False))
        self.assertTrue(cli._writer_binding_mismatched([standing, {**no_att, "fence": 1}, *self.COMPLETED_RUN], "writer-1", "openai", False))
        self.assertFalse(cli._writer_binding_mismatched([standing, {**no_att, "fence": 2}, *self.COMPLETED_RUN], "writer-1", "openai", False))
        self.assertFalse(cli._writer_binding_mismatched([no_att, *self.COMPLETED_RUN], "writer-1", "openai", False))
        self.assertTrue(cli._writer_binding_mismatched([no_att, *self.COMPLETED_RUN], "writer-1", "openai", True))

    def test_review_route_refuses_second_family_after_collect_timeout(self):
        cloud = {**self.WRITER, "fence": 1, "placement": "cursor_cloud", "lane": "cursor-cloud", "family": "google", "sample_ref": "synthetic-run"}
        timeout = {**cloud, "type": "receipt", "state": "retryable_failed", "status": "backpressure", "reason": "cursor_cloud_collect_timeout"}
        root = Path(os.path.realpath(self.tmp.name))
        for case in ("family_on_both_rows", "family_only_on_receipt"):
            with self.subTest(case=case), patch.object(self, "state", str(root / case)):
                submit = {**cloud, "type": "submit", "state": "submitted", "status": "submitted"}
                if case == "family_only_on_receipt":
                    del submit["family"]
                self._claim_review_after(submit, timeout, *self.COMPLETED_RUN)
                self._assert_review_family_mismatch()

    def test_review_route_refuses_unknown_submitted_writer(self):
        self._claim_review_after(self.REFUSED_ROUTE, self.REFUSED_RECEIPT, *self.COMPLETED_RUN)
        Ledger(self.state).append({**self.WRITER, "type": "unknown_submitted", "fence": 1, "placement": "codex-local", "family": "openai", "status": "unknown_submitted"})
        self._assert_review_family_mismatch()

    def test_review_route_refuses_while_cloud_writer_claim_is_in_flight(self):
        root = Path(os.path.realpath(self.tmp.name))
        for name, identity, task_id in (("node", {}, "writer-1"), ("feature", {"feature": "feature-1"}, "feature-1"),
                                        ("graph", {"graph": "graph-1", "feature": "feature-1"}, "graph-1")):
            with self.subTest(task_id=name), patch.object(self, "state", str(root / f"state-{name}")):
                cloud = {"placement": "cursor_cloud", "lane": "cursor-cloud"}
                self._claim_review_after(*({**event, **identity} for event in (
                    {**self.REFUSED_ROUTE, **cloud}, {**self.REFUSED_RECEIPT, **cloud}, *self.COMPLETED_RUN)))
                claim = Path(self.state, "cursor_claims", task_id, "writer-1", "in-flight.json")
                claim.parent.mkdir(parents=True)
                claim.write_text("{}", encoding="utf-8")
                self._assert_review_family_mismatch()
                claim.unlink()
                self._assert_review_routed()

    def test_review_route_refuses_in_flight_cloud_claim_after_gateway_usage(self):
        root = Path(os.path.realpath(self.tmp.name))
        usage = {
            **self.WRITER, "type": "gateway_usage", "fence": 1, "timestamp": 7,
            "lane": "codex-local", "model": "gpt-5.4", "status": "ok",
            "gateway_wide_scope": "gateway_wide_model_window_not_seat_proof",
            "gateway_wide_window": {"start": 5.0, "end": 6.0},
            "gateway_wide_counts": {"own": {"gpt-5.4": {"200": 1}}},
        }
        for name, identity, task_id in (
            ("node", {}, "writer-1"),
            ("feature", {"feature": "feature-1"}, "feature-1"),
            ("graph", {"graph": "graph-1", "feature": "feature-1"}, "graph-1"),
        ):
            with self.subTest(task_id=name), patch.object(self, "state", str(root / f"state-gw-{name}")):
                cloud = {"placement": "cursor_cloud", "lane": "cursor-cloud"}
                self._claim_review_after(
                    *({**event, **identity} for event in (
                        {**self.REFUSED_ROUTE, **cloud}, {**self.REFUSED_RECEIPT, **cloud}, *self.COMPLETED_RUN)),
                    usage,
                )
                claim = Path(self.state, "cursor_claims", task_id, "writer-1", "in-flight.json")
                claim.parent.mkdir(parents=True)
                claim.write_text("{}", encoding="utf-8")
                self._assert_review_family_mismatch()
                claim.unlink()
                self._assert_review_routed()

    def test_review_route_refuses_second_family_receipt_without_attempt_after_submit(self):
        no_att_receipt = {k: v for k, v in self.REFUSED_RECEIPT.items() if k != "attempt"}
        no_att_receipt["state"] = "retryable_failed"
        self._claim_review_after(*self.COMPLETED_RUN, no_att_receipt)
        self._assert_review_family_mismatch()

    def test_review_route_refuses_while_write_ahead_is_pending(self):
        write_ahead = {**self.WRITER, "type": "claim", "fence": 1, "placement": "agy-local", "state": "write_ahead", "status": "write_ahead"}
        self._claim_review_after(self.REFUSED_ROUTE, write_ahead, self.REFUSED_RECEIPT, *self.COMPLETED_RUN)
        self.assertTrue(cli.workro_dispatch.unresolved_write_ahead(Ledger(self.state).read_events(), "writer-1"))
        self._assert_review_family_mismatch()

    def test_status_and_w3_stubs(self):
        self.assertEqual(self.invoke("status")[0], 0)
        self.assertEqual(self.invoke("reconcile")[0], 1)
        self.assertEqual(self.invoke("export")[0], 0)

    def test_export_end_to_end_stdout_and_output_file(self):
        Ledger(self.state).append_many([
            {"type": "handover", "node": "h-1", "repo": "example/repo", "timestamp": "2026-12-09T10:00:00Z"},
            {"type": "claim", "node": "h-1", "attempt": 1, "fence": 1},
            {"type": "receipt", "node": "h-1", "attempt": 1, "fence": 1, "status": "failed", "exit_code": 1},
            {"type": "claim", "node": "h-1", "attempt": 2, "fence": 2},
            {"type": "pr_opened", "node": "h-1", "repo": "example/repo", "pr_number": 7, "timestamp": "2026-12-09T10:05:00Z"},
            {"type": "merge", "node": "h-1", "repo": "example/repo", "pr_number": 7, "status": "merged", "exit_code": 0, "timestamp": "2026-12-09T10:20:00Z"},
        ])
        lock_path = os.path.join(self.state, "ledger.jsonl.lock")
        os.unlink(lock_path)
        code, rows, err = self.invoke("export")
        self.assertEqual((code, err), (0, ""))
        self.assertFalse(os.path.exists(lock_path))
        self.assertEqual(rows, [{
            "handovers": [{
                "elapsed_handover_to_merge_s": 1200.0,
                "handover_id": "h-1",
                "handover_time": "2026-12-09T10:00:00Z",
                "merge_time": "2026-12-09T10:20:00Z",
                "pr_open_time": "2026-12-09T10:05:00Z",
                "rework_rounds": 1,
                "status": "merged",
            }],
            "summary": {"merged": 1, "total": 1, "unverified": 0},
        }])
        out_file = os.path.join(self.tmp.name, "export.json")
        from io import StringIO
        out, err_buf = StringIO(), StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err_buf):
            code = cli.main(["export", "--state-dir", self.state, "--output", out_file])
        self.assertEqual((code, out.getvalue(), err_buf.getvalue()), (0, "", ""))
        self.assertEqual(json.loads(Path(out_file).read_text(encoding="utf-8")), rows[0])

    def test_export_invalid_state_dir_fails_nonzero(self):
        bad_state = os.path.join(self.tmp.name, "not-a-dir")
        Path(bad_state).write_text("x", encoding="utf-8")
        out_file = os.path.join(self.tmp.name, "never.json")
        with patch.object(self, "state", bad_state):
            code, rows, err = self.invoke("export", "-o", out_file)
        self.assertEqual(code, 2)
        self.assertIn("directory", err)
        self.assertIn("directory", rows[0]["error"])
        self.assertFalse(os.path.exists(out_file))

    def test_status_replays_node_state_lease_fence_and_unknown(self):
        ledger = Ledger(self.state)
        ledger.append_many([
            {"type": "claim", "node": "node-1", "node_type": "diagnose", "attempt": 1, "fence": 9, "timestamp": 10, "lease_until": 30, "status": "claimed", "agent": "fixture-agent"},
            {"type": "unknown_submitted", "node": "node-2", "fence": 10, "timestamp": 11, "reason": "uncertain submission"},
        ])
        code, rows, _ = self.invoke("status")
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]["nodes"]["node-1"], {"state": "claimed", "lease_holder": "fixture-agent", "lease_until": 30, "fence": 9, "unknown_submitted": False})
        self.assertTrue(rows[0]["nodes"]["node-2"]["unknown_submitted"])

    def test_status_keeps_unknown_submitted_after_attempted_claim(self):
        ledger = Ledger(self.state)
        ledger.append_many([
            {"type": "claim", "node": "node-1", "node_type": "diagnose", "attempt": 1, "fence": 9, "timestamp": 10, "lease_until": 30, "status": "claimed"},
            {"type": "unknown_submitted", "node": "node-1", "fence": 9, "timestamp": 11, "reason": "uncertain submission"},
        ])
        code, rows, _ = self.invoke("status")
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]["nodes"]["node-1"]["state"], "unknown_submitted")
        self.assertTrue(rows[0]["nodes"]["node-1"]["unknown_submitted"])

    def test_init_copies_templates_refuses_overwrite_and_runs_doctor(self):
        from workro.policy import default_example_dir

        dest = Path(self.tmp.name) / "operator-config"
        cleaned = dict(os.environ)
        cleaned.pop("WORKRO_CAPACITY_SCRIPT", None)
        cleaned["WORKRO_CONFIG_DIR"] = self.tmp.name
        with patch.dict(os.environ, cleaned, clear=True):
            code, rows, err = self.invoke("init", "--config-dir", str(dest))
            self.assertEqual(code, 0, (rows, err))
            self.assertTrue(rows[0]["ok"])
            self.assertEqual(rows[0]["findings"][0]["check"], "capacity_source_missing")
            src = default_example_dir()
            names = sorted(path.name for path in src.glob("*.json"))
            before = {name: (dest / name).read_bytes() for name in names}
            self.assertTrue(names)
            self.assertEqual(before, {name: (src / name).read_bytes() for name in names})
            code2, rows2, err2 = self.invoke("init", "--config-dir", str(dest))
            self.assertEqual((code2, rows2[0]["reason"]), (2, "exists"), err2)
            self.assertEqual({name: (dest / name).read_bytes() for name in names}, before)
            self.assertTrue(all((dest / name).stat().st_mode & 0o777 == 0o600 for name in names))
            (dest / names[0]).write_bytes(b"{}\n")
            code3, rows3, err3 = self.invoke("init", "--config-dir", str(dest))
            self.assertEqual((code3, rows3[0]["reason"]), (2, "exists"), err3)
            self.assertEqual((dest / names[0]).read_bytes(), b"{}\n")

    def test_init_refuses_symlink_ancestor_without_writing(self):
        root = Path(self.tmp.name) / "link-root"
        real = root / "real"
        real.mkdir(parents=True)
        link = root / "link"
        link.symlink_to(real, target_is_directory=True)
        dest = link / "operator-config"
        cleaned = dict(os.environ)
        cleaned.pop("WORKRO_CAPACITY_SCRIPT", None)
        with patch.dict(os.environ, cleaned, clear=True):
            code, rows, err = self.invoke("init", "--config-dir", str(dest))
        self.assertEqual(code, 2, (rows, err))
        self.assertEqual(rows[0]["reason"], "config_dir_invalid")
        self.assertFalse((real / "operator-config").exists())
        self.assertEqual(list(real.iterdir()), [])

    def test_init_race_after_preflight_does_not_clobber(self):
        from workro.policy import default_example_dir

        dest = Path(self.tmp.name) / "race-config"
        names = sorted(path.name for path in default_example_dir().glob("*.json"))
        planted = dest / names[0]
        real_open = os.open

        def racing(path, flags, mode=0o777, *args, **kwargs):
            if flags & os.O_CREAT and os.fspath(path) == os.fspath(planted) and not os.path.lexists(path):
                fd = real_open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                os.write(fd, b"planted\n")
                os.close(fd)
            return real_open(path, flags, mode, *args, **kwargs)

        cleaned = dict(os.environ)
        cleaned.pop("WORKRO_CAPACITY_SCRIPT", None)
        with patch.dict(os.environ, cleaned, clear=True), patch("workro.doctor.os.open", racing):
            code, rows, err = self.invoke("init", "--config-dir", str(dest))
        self.assertEqual(code, 2, (rows, err))
        self.assertEqual(rows[0]["reason"], "exists")
        self.assertEqual(planted.read_bytes(), b"planted\n")


class CliDispatchAcceptTests(CliFlowMixin, unittest.TestCase):
    REPO = "example/repo"

    def _commit_worktree_change(
        self,
        worktree_path: str,
        rel_path: str = "src/app.py",
        content: str = "def answer():\n    return 42\n",
    ) -> str:
        wt = Path(worktree_path).resolve()
        target = wt / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self.git(wt, "add", rel_path)
        self.git(wt, "commit", "--no-gpg-sign", "-m", f"synthetic change for {rel_path}")
        return self.git(wt, "rev-parse", "HEAD")

    def _assert_codex_rewrite(self, estimate, expected_class):
        from workro.route import classify_complexity

        delivered = json.loads((Path(__file__).resolve().parents[1] / "config/routing.json").read_text())
        rating = next(row for row in delivered["ratings"] if row["id"] == "implement-codex")
        routing = json.loads((self.config_dir / "routing.json").read_text())
        routing["ratings"][0] = dict(rating, effort=rating["effort"]["normal"])
        self.write_operator_configs(routing=routing)
        self.intake_plan_claim(est_lines=estimate)
        with patch("workro.cli.readings.snapshot", return_value=self.fresh_snapshot()), patch.object(cli, "route_node", wraps=cli.route_node) as router:
            code, rows, _ = self.invoke("route", "impl-1", "--codex-rewrite")
        self.assertEqual(classify_complexity(*router.call_args.args[:2]), expected_class)
        self.assertEqual(code, 0, rows)
        decision = rows[0]["decision"]
        self.assertEqual(decision["decided_by"]["capability_rating"], "implement-codex")
        self.assertEqual((decision["model"], decision["effort"]), ("gpt-6.2-sol", "high"))

    def test_class_s_codex_rewrite_uses_delivered_rating(self):
        self._assert_codex_rewrite(42, "S")

    def test_class_m_codex_rewrite_uses_delivered_rating(self):
        self._assert_codex_rewrite(150, "M")

    def test_intake_projects_estimate_to_writer_route(self):
        from workro.route import classify_complexity

        self.intake_plan_claim(est_lines=42)
        with patch.object(cli, "route_node", wraps=cli.route_node) as router:
            code, rows, _ = self.route_node()
            self.assertEqual(code, 0, rows)
            node, config = router.call_args.args[:2]
        self.assertEqual(classify_complexity(node, config), "S")
        self.assertEqual(node.pop("est_lines"), 42)
        self.assertEqual(classify_complexity(node, config), "L")

    def test_dispatch_origin_only_base_uses_host_reservation(self):
        from workro import host_reservations

        remote = self.root / "upstream"
        self.git(self.root, "clone", str(self.repo_dir), str(remote))
        self.git(remote, "branch", "-M", "main")
        self.git(remote, "commit", "--allow-empty", "-m", "origin only")
        origin_tip = self.git(remote, "rev-parse", "HEAD")
        config = self.config_dir / "local-exec.json"
        doc = json.loads(config.read_text())
        doc["repo_push_urls"][self.REPO] = remote.as_uri()
        config.write_text(json.dumps(doc))
        self.intake_plan_claim()
        self.assertEqual(self.route_node()[0], 0)
        runner, _ = self.make_runner()
        with patch.object(host_reservations, "reserve", wraps=host_reservations.reserve) as reserve:
            code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), "--base-sha", origin_tip, runner=runner)
        self.assertEqual(code, 0, rows)
        reserve.assert_called_once()
        self.assertEqual(self.git(self.repo_dir, "rev-parse", "HEAD"), self.base_sha)
        self.assertEqual(next(event for event in Ledger(self.state).read_events() if event["type"] == "submit")["sha"], origin_tip)

    def test_planes_include_idle_and_unknown_submissions(self):
        Ledger(self.state).append_many([
            {"node": "first", "type": "submit", "placement": "local_orca_worker", "status": "submitted", "attempt": 1},
            {"node": "second", "type": "unknown_submitted", "placement": "agy_cloud"},
        ])
        code, rows, _ = self.invoke("status", "--planes")
        self.assertEqual(code, 0, rows)
        self.assertEqual(rows[0]["planes"], {"local": 1, "cloud": 1, "remote": 0, "vm": 0})

    def test_trial_lane_rechecked_at_dispatch(self):
        self.intake_plan_claim()
        lanes = self.config_dir / "lanes.json"
        original = lanes.read_text()
        doc = json.loads(original)
        doc["lanes"][0]["paused"] = True
        lanes.write_text(json.dumps(doc))
        self.assertNotEqual(self.route_node()[0], 0)
        lanes.write_text(original)
        decision = self.route_node()[1][0]["decision"]
        Ledger(self.state).append({"type": "submit", "node": "other", "status": "submitted", "state": "submitted",
            "lane": decision["lane_id"], "placement": "local", "attempt": 1, "timestamp": datetime.now(timezone.utc).timestamp()})
        runner, calls = self.make_runner()
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 1, rows)
        self.assertEqual(rows[0]["reason"], "workro_inflight_cap")
        self.assertFalse(calls)
        self.assertEqual(self.route_node()[0], 1)
        Ledger(self.state).append({"type": "receipt", "node": "other", "status": "failed", "state": "failed",
            "attempt": 1, "exit_code": 1, "timestamp": datetime.now(timezone.utc).timestamp()})
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["reason"]), (1, "lane_cooldown"))
        self.assertFalse(calls)

    def test_happy_path_route_dispatch_report_accept_open_pr(self):
        self.intake_plan_claim()
        code, rows, _ = self.route_node("impl-1")
        self.assertEqual(code, 0, rows)
        self.assertTrue(rows[0]["routed"])

        runner, calls = self.make_runner(pr_number=77)
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 0, rows)
        self.assertTrue(rows[0]["dispatched"] and rows[0]["status"] == "submitted")
        worktree_path = Path(rows[0]["worktree_path"])
        self.assertTrue(worktree_path.is_dir())

        (worktree_path / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(worktree_path, "add", "src/app.py")
        self.git(worktree_path, "commit", "-m", "update answer to 42")
        tip_sha = self.git(worktree_path, "rev-parse", "HEAD")

        self.report_file.write_text(
            json.dumps({"dispatch_id": self.DISPATCH_ID, "node_id": "impl-1", "task_id": "impl-1", "attempt_id": 1, "exit_code": 0}),
            encoding="utf-8",
        )
        code, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
        self.assertEqual(code, 0, rows)
        self.assertTrue(rows[0]["reported"] and rows[0]["status"] == "completed")

        self.seed_trusted_review(worktree_path, tip_sha, review_node="rev-1")

        code, rows, _ = self.invoke("accept", "impl-1", "--review-node", "rev-1", runner=runner)
        self.assertEqual(code, 0, rows)
        self.assertTrue(rows[0]["accepted"] and rows[0]["event_type"] == "accept")

        code, rows, _ = self.invoke("open-pr", "impl-1", "--branch", "feat/demo", "--title", "demo PR", "--body", "demo body", runner=runner)
        self.assertEqual(code, 0, rows)
        self.assertTrue(rows[0]["opened"])
        self.assertEqual(rows[0]["pr_url"], f"https://github.com/{self.REPO}/pull/77")

        events = Ledger(self.state).read_events()
        self.assertEqual(
            [ev["type"] for ev in events],
            ["handover", "graph_accepted", "claim", "route", "claim", "submit", "receipt", "worker_release", "accept", "accept", "pr_opened"],
        )
        self.assertEqual(events[3]["fence"], 1)
        self.assertEqual((events[8]["node_type"], events[9]["node_type"], events[10]["pr_number"]), ("review", "implement", 77))
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        self.assertTrue(any(c[:3] == ["orca", "orchestration", "worker-start"] for c, _ in calls))
        self.assertTrue(any(c[:3] == ["gh", "pr", "create"] for c, _ in calls))
        self.assertTrue(any(c[:3] == ["gh", "pr", "view"] for c, _ in calls))

        _, status_rows, _ = self.invoke("status")
        self.assertEqual(status_rows[0]["nodes"]["impl-1"]["state"], "done")
        self.assertEqual(status_rows[0]["unknown_submitted"], 0)

    def test_cli_accept_readonly_review_node_then_writer_accept(self):
        split = [
            impl_node("impl-1", ["src/app.py"], plan_sha=self.PLAN_SHA),
            review_node("rev-1", ["impl-1"], review_of="impl-1"),
        ]
        self.intake_plan_claim(item_ref="item-split", draft_split=split)
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, _ = self.make_runner(pr_number=88)
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 0, rows)
        wt = Path(rows[0]["worktree_path"])
        (wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "update answer")
        tip_sha = self.git(wt, "rev-parse", "HEAD")

        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[0], 0)

        # Claim rev-1 and record its audit + bound submit + completed receipt, then accept rev-1 via CLI.
        next_code, next_rows, _ = self.invoke("next")
        self.assertEqual((next_code, next_rows[0]["node"]), (0, "rev-1"))
        rev_fence = next_rows[0]["fence"]
        review_wt = self.root / "review-wt"
        subprocess.run(
            ["git", "clone", "--no-local", "--no-hardlinks", str(wt), str(review_wt)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
        )
        self.git(review_wt, "checkout", "--detach", tip_sha)
        diff_sha, diff_text, diff_err = workro_accept.compute_diff_sha256(review_wt, self.base_sha, tip_sha)
        self.assertIsNone(diff_err)
        (review_wt / "verdict.json").write_text(
            json.dumps({"repo": self.REPO, "base": self.base_sha, "tip": tip_sha, "diff_sha256": diff_sha, "verdict": "approve"}),
            encoding="utf-8",
        )
        ledger = Ledger(self.state)
        cap = workro_accept.capture_review_audit(
            ledger=ledger, node="rev-1", session="sess-rev-1", repo=self.REPO,
            base_sha=self.base_sha, tip_sha=tip_sha, diff_sha256=diff_sha,
            audit_argv=["/opt/workro-example/bin/audit-entry.sh", "--dump"],
            runner=lambda argv, cwd=None, env=None, timeout=None: workro_accept.CommandResult(
                0,
                json.dumps({
                    "session": "sess-rev-1", "node": "rev-1", "repo": self.REPO,
                    "base": self.base_sha, "tip": tip_sha, "diff_sha256": diff_sha,
                    "commands": [{"command": f"git diff {self.base_sha}..{tip_sha}", "exit_code": 0, "stdout": diff_text}],
                    "model_identity": {"requested": "claude-sonnet-4-6", "served": "claude-sonnet-4-6", "swapped": False},
                }),
                "",
            ),
        )
        self.assertTrue(cap.ok, cap)
        rev_common = {
            "node": "rev-1", "graph": "rev-1", "feature": "rev-1", "node_type": "review",
            "placement": "local_audit", "agent": "claude", "model": "claude-sonnet-4-6",
            "effort": "high", "account": "acct-d1", "family": "anthropic",
            "attempt": 1, "fence": rev_fence, "repo": self.REPO, "sha": self.base_sha, "timestamp": 10,
        }
        ledger.append_many([
            {"type": "submit", **rev_common, "state": "submitted", "status": "submitted"},
            {"type": "receipt", **rev_common, "state": "completed", "status": "completed", "exit_code": 0},
        ])
        # E2: --review-node is not applicable to a review node -> refused before write, ledger byte-identical.
        rev_before_bytes = self.ledger_bytes()
        bad_rev_code, bad_rev_rows, _ = self.invoke(
            "accept", "rev-1", "--worktree", str(review_wt), "--verdict-file", "verdict.json",
            "--expected-tip", tip_sha, "--review-node", "rev-other", runner=runner,
        )
        self.assertEqual((bad_rev_code, bad_rev_rows[0]["accepted"], bad_rev_rows[0]["reason"]), (1, False, "invalid_review_node"))
        self.assertEqual(self.ledger_bytes(), rev_before_bytes)

        code, rows, _ = self.invoke(
            "accept", "rev-1", "--worktree", str(review_wt), "--verdict-file", "verdict.json",
            "--expected-tip", tip_sha, runner=runner,
        )
        self.assertEqual(code, 0, rows)
        self.assertTrue(rows[0]["accepted"])

        # Auto-discover rev-1 from the graph when accepting impl-1 without --review-node.
        code, rows, _ = self.invoke("accept", "impl-1", runner=runner)
        self.assertEqual(code, 0, rows)
        self.assertTrue(rows[0]["accepted"])

    def test_c1_failed_receipt_never_marks_done_or_unlocks_dependent(self):
        split = [
            impl_node("impl-1", ["src/app.py"], plan_sha=self.PLAN_SHA),
            impl_node("impl-2", ["src/part2.py"], hard_deps=["impl-1"], plan_sha=self.PLAN_SHA),
        ]
        self.intake_plan_claim(item_ref="item-c1", draft_split=split)
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, _ = self.make_runner()
        self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)[0], 0)

        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 1}), encoding="utf-8")
        rep_code, rep_rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
        self.assertEqual(rep_code, 1)
        self.assertEqual((rep_rows[0]["status"], rep_rows[0]["exit_code"]), ("failed", 1))

        _, status_rows, _ = self.invoke("status")
        self.assertEqual(status_rows[0]["nodes"]["impl-1"]["state"], "failed")
        self.assertNotEqual(status_rows[0]["nodes"]["impl-1"]["state"], "done")

        ledger = Ledger(self.state)
        sched = cli._scheduler_for(ledger.read_events(), ledger)
        snap = sched._replay_locked()
        self.assertFalse(snap["states"]["impl-1"]["done"])
        self.assertEqual(snap["states"]["impl-1"]["status"], "failed")
        self.assertNotIn("impl-2", [n["id"] for n in sched.ready(now=0)])
        with self.assertRaises(GraphError):
            sched.claim("impl-2", now=0)

        # `workro next` must NOT claim impl-2; it re-claims impl-1 for attempt 2.
        next_code, next_rows, _ = self.invoke("next")
        self.assertEqual(next_code, 0)
        self.assertEqual(next_rows[0]["node"], "impl-1")
        self.assertEqual((next_rows[0]["attempt"], next_rows[0]["fence"]), (2, 2))

    def test_d1_scheduler_receipt_requires_submit_attempt_dispatch_exit_and_explicit_success(self):
        split = [
            impl_node("impl-1", ["src/app.py"], plan_sha=self.PLAN_SHA),
            impl_node("impl-2", ["src/part2.py"], hard_deps=["impl-1"], plan_sha=self.PLAN_SHA),
        ]
        submit_ev = submit_event("impl-1", self.DISPATCH_ID, timestamp=5)
        good_rec = receipt_event("impl-1", self.DISPATCH_ID, timestamp=6, family="openai")
        defective_cases = (
            ("missing_submit", False, dict(good_rec)),
            ("wrong_attempt", True, {**good_rec, "attempt": 2}),
            ("missing_attempt", True, {k: v for k, v in good_rec.items() if k != "attempt"}),
            ("wrong_dispatch_id", True, {**good_rec, "sample_ref": "ctx_wrong_9999"}),
            ("missing_dispatch_id", True, {k: v for k, v in good_rec.items() if k != "sample_ref"}),
            ("missing_exit_code", True, {k: v for k, v in good_rec.items() if k != "exit_code"}),
            ("nonzero_exit_code", True, {**good_rec, "exit_code": 1}),
            ("non_explicit_status", True, {**good_rec, "status": "accepted", "state": "accepted"}),
            ("non_completed_state", True, {**good_rec, "state": "submitted"}),
        )
        for label, include_submit, rec_ev in defective_cases:
            with self.subTest(label=label):
                self.tearDown()
                self.setUp()
                self.intake_plan_claim(item_ref="item-d1", draft_split=split)
                ledger = Ledger(self.state)
                if include_submit:
                    ledger.append(submit_ev)
                ledger.append(rec_ev)
                sched = cli._scheduler_for(ledger.read_events(), ledger)
                self.assertFalse(sched._replay_locked()["states"]["impl-1"]["done"])
                self.assertNotIn("impl-2", [n["id"] for n in sched.ready(now=0)])
                _, status_rows, _ = self.invoke("status")
                self.assertNotEqual(status_rows[0]["nodes"]["impl-1"]["state"], "done")

        # Only a complete bound success receipt marks done and unlocks impl-2.
        self.tearDown()
        self.setUp()
        self.intake_plan_claim(item_ref="item-d1", draft_split=split)
        ledger = Ledger(self.state)
        ledger.append_many([submit_ev, good_rec])
        sched = cli._scheduler_for(ledger.read_events(), ledger)
        self.assertTrue(sched._replay_locked()["states"]["impl-1"]["done"])
        self.assertIn("impl-2", [n["id"] for n in sched.ready(now=0)])
        _, status_rows, _ = self.invoke("status")
        self.assertEqual(status_rows[0]["nodes"]["impl-1"]["state"], "done")

    def test_d2_total_prewrite_report_validation_and_later_valid_report_succeeds(self):
        self.intake_plan_claim()
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, _ = self.make_runner()
        dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(dcode, 0, drows)
        before_bytes = self.ledger_bytes()

        bad_reports = (
            ("unknown_family", {"dispatch_id": self.DISPATCH_ID, "exit_code": 0, "family": "bogus"}, "worker_report_invalid_family"),
            ("family_mismatch", {"dispatch_id": self.DISPATCH_ID, "exit_code": 0, "family": "anthropic"}, "worker_report_family_mismatch"),
            ("timeout_missing_dispatch_id", {"timeout": True}, "worker_report_dispatch_id_mismatch"),
            ("timeout_wrong_dispatch_id", {"timeout": True, "dispatch_id": "ctx_wrong_9999"}, "worker_report_dispatch_id_mismatch"),
            ("timeout_wrong_node_id", {"timeout": True, "dispatch_id": self.DISPATCH_ID, "node_id": "other-node"}, "worker_report_identity_mismatch"),
            ("timeout_wrong_attempt", {"timeout": True, "dispatch_id": self.DISPATCH_ID, "attempt": 2}, "worker_report_identity_mismatch"),
            ("timeout_wrong_attempt_id", {"timeout": True, "dispatch_id": self.DISPATCH_ID, "attempt_id": 2}, "worker_report_identity_mismatch"),
            ("timeout_wrong_family", {"timeout": True, "dispatch_id": self.DISPATCH_ID, "family": "anthropic"}, "worker_report_family_mismatch"),
            ("invalid_served_model", {"dispatch_id": self.DISPATCH_ID, "exit_code": 0, "served_model": ""}, "worker_report_invalid_model"),
            ("invalid_account_handle", {"dispatch_id": self.DISPATCH_ID, "exit_code": 0, "account_handle": "unknown"}, "worker_report_invalid_account"),
            ("missing_exit_code", {"dispatch_id": self.DISPATCH_ID}, "worker_report_missing_exit_code"),
            ("wrong_dispatch_id", {"dispatch_id": "ctx_wrong_9999", "exit_code": 0}, "worker_report_dispatch_id_mismatch"),
        )
        for label, doc, expected_reason in bad_reports:
            with self.subTest(label=label):
                self.report_file.write_text(json.dumps(doc), encoding="utf-8")
                code, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
                self.assertEqual((code, rows[0]["reported"], rows[0]["reason"]), (1, False, expected_reason))
                self.assertEqual(self.ledger_bytes(), before_bytes)

        # Later legitimate report still succeeds on the same attempt.
        self._commit_worktree_change(drows[0]["worktree_path"])
        self.report_file.write_text(
            json.dumps({
                "dispatch_id": self.DISPATCH_ID, "node_id": "impl-1", "task_id": "impl-1",
                "attempt_id": 1, "family": "openai", "exit_code": 0,
            }),
            encoding="utf-8",
        )
        ok_code, ok_rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
        self.assertEqual((ok_code, ok_rows[0]["reported"], ok_rows[0]["status"]), (0, True, "completed"))

    def test_d3_accept_invalid_args_byte_identical_and_out_of_scope_appends_one_line(self):
        self.intake_plan_claim()
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, _ = self.make_runner(pr_number=91)
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 0, rows)
        wt1 = Path(rows[0]["worktree_path"])
        (wt1 / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        (wt1 / "src" / "other.py").write_text("VALUE = 999\n", encoding="utf-8")
        self.git(wt1, "add", "src/app.py", "src/other.py")
        self.git(wt1, "commit", "-m", "out of scope edit")
        tip1 = self.git(wt1, "rev-parse", "HEAD")
        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[0], 0)
        self.seed_trusted_review(wt1, tip1, review_node="rev-1")

        # Byte baseline captured BEFORE invoking accept.
        before_bytes = self.ledger_bytes()
        for label, extra_args, expected_reason in (
            ("invalid_base_sha", ("--base-sha", "not-a-valid-sha"), "invalid_base_sha"),
            ("invalid_expected_tip", ("--expected-tip", "not-a-valid-tip"), "invalid_expected_tip"),
            ("invalid_worktree", ("--worktree", str(self.root / "does-not-exist")), "invalid_worktree"),
            ("invalid_review_node", ("--review-node", ""), "invalid_review_node"),
            ("verdict_file_on_implement_node", ("--verdict-file", "verdict.json"), "invalid_verdict_file"),
        ):
            with self.subTest(label=label):
                bad_code, bad_rows, _ = self.invoke("accept", "impl-1", *extra_args, runner=runner)
                self.assertEqual((bad_code, bad_rows[0]["accepted"], bad_rows[0]["reason"]), (1, False, expected_reason))
                self.assertEqual(self.ledger_bytes(), before_bytes)

        # Out-of-scope verdict appends EXACTLY ONE reject line and does not block attempt 2.
        rej_code, rej_rows, _ = self.invoke("accept", "impl-1", "--review-node", "rev-1", runner=runner)
        self.assertEqual((rej_code, rej_rows[0]["accepted"], rej_rows[0]["reason"], rej_rows[0]["event_type"]), (1, False, "out_of_scope_change", "reject"))
        after_bytes = self.ledger_bytes()
        self.assertTrue(after_bytes.startswith(before_bytes))
        appended_lines = after_bytes[len(before_bytes):].splitlines()
        self.assertEqual(len(appended_lines), 1)
        appended_ev = json.loads(appended_lines[0].decode("utf-8"))
        self.assertEqual((appended_ev["type"], appended_ev["reason"]), ("reject", "out_of_scope_change"))

        # Attempt 2 succeeds cleanly.
        self.assertEqual(self.invoke("next")[1][0]["attempt"], 2)
        runner2, _ = self.make_runner(dispatch_id="ctx_synth_0002", pr_number=92)
        self.run_to_accept(node_id="impl-1", dispatch_id="ctx_synth_0002", review_node="rev-2", runner=runner2, intake=False)
        self.assertEqual(self.invoke("open-pr", "impl-1", runner=runner2)[0], 0)

    def test_dispatch_refuses_without_route_and_stale_route_fence(self):
        self.intake_plan_claim()
        runner, calls = self.make_runner()
        before_bytes = self.ledger_bytes()
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["dispatched"], rows[0]["reason"]), (1, False, "missing_route"))
        self.assertEqual((self.ledger_bytes(), calls), (before_bytes, []))

        self.assertEqual(self.route_node("impl-1")[0], 0)
        Ledger(self.state).append({"type": "release", "node": "impl-1", "fence": 1, "reason": "requeue"})
        self.assertEqual(self.invoke("next")[1][0]["fence"], 2)
        before_bytes = self.ledger_bytes()
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["dispatched"], rows[0]["reason"]), (1, False, "stale_route_fence"))
        self.assertEqual((self.ledger_bytes(), calls), (before_bytes, []))

    def test_dispatch_refuses_unknown_node_and_wrong_states(self):
        self.intake_plan_claim()
        ledger = Ledger(self.state)
        runner, calls = self.make_runner()

        with self.subTest("unknown_node"):
            before_bytes = self.ledger_bytes()
            code, rows, _ = self.invoke("dispatch", "missing", "--spec-file", str(self.spec_file), runner=runner)
            self.assertEqual((code, rows[0]["reason"], self.ledger_bytes()), (1, "unknown_node", before_bytes))

        with self.subTest("non_local_placement_missing_remote_config"):
            ledger.append({
                "type": "route", "node": "impl-1", "fence": 1, "lane": "agy-cloud",
                "placement": "agy_cloud", "agent": "claude", "model": "claude-sonnet-4-6",
                "effort": "high", "account": "acct-d1", "family": "anthropic",
                "single_legal_candidate": True, "reason": "routed",
            })
            before_bytes = self.ledger_bytes()
            code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
            self.assertEqual((code, rows[0]["reason"], self.ledger_bytes()), (1, "missing_remote_dispatch_script", before_bytes))

        with self.subTest("node_not_claimed"):
            ledger.append({
                "type": "route", "node": "impl-1", "fence": 1, "lane": "local_orca_worker",
                "placement": "local", "agent": "codex", "model": "gpt-5.4", "effort": "high",
                "account": "acct-a1", "family": "openai", "single_legal_candidate": True, "reason": "routed",
            })
            ledger.append({"type": "release", "node": "impl-1", "fence": 1, "reason": "test"})
            before_bytes = self.ledger_bytes()
            code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
            self.assertEqual((code, rows[0]["reason"], self.ledger_bytes()), (1, "node_not_claimed", before_bytes))

        self.assertEqual(self.invoke("next")[0], 0)
        self.assertEqual(self.route_node("impl-1")[0], 0)

        with self.subTest("invalid_and_empty_spec_file"):
            before_bytes = self.ledger_bytes()
            code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.root / "no-such-spec.txt"), runner=runner)
            self.assertEqual((code, rows[0]["reason"], self.ledger_bytes()), (1, "invalid_spec_file", before_bytes))

            empty_spec = self.root / "empty.txt"
            empty_spec.write_text("   \n", encoding="utf-8")
            code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(empty_spec), runner=runner)
            self.assertEqual((code, rows[0]["reason"], self.ledger_bytes()), (1, "empty_spec_file", before_bytes))

        with self.subTest("duplicate_pending_submit"):
            self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)[0], 0)
            before_bytes, calls_before = self.ledger_bytes(), len(calls)
            code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
            self.assertEqual((code, rows[0]["reason"], self.ledger_bytes(), len(calls)), (1, "prior_attempt_pending_submit", before_bytes, calls_before))

        with self.subTest("unknown_submitted"):
            ledger.append({"type": "unknown_submitted", "node": "impl-1", "attempt": 2, "fence": 2, "timestamp": 5, "reason": "lost"})
            before_bytes = self.ledger_bytes()
            code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
            self.assertEqual((code, rows[0]["reason"], self.ledger_bytes()), (1, "unknown_submitted", before_bytes))

    def test_dispatch_refuses_done_node(self):
        self.intake_plan_claim()
        self.assertEqual(self.route_node("impl-1")[0], 0)
        Ledger(self.state).append_many([
            {"type": "submit", "node": "impl-1", "attempt": 1, "fence": 1, "timestamp": 1, "state": "submitted", "status": "submitted", "sample_ref": self.DISPATCH_ID},
            {"type": "receipt", "node": "impl-1", "attempt": 1, "fence": 1, "timestamp": 2, "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": self.DISPATCH_ID, "family": "openai"},
        ])
        before_bytes = self.ledger_bytes()
        runner, calls = self.make_runner()
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["reason"], self.ledger_bytes(), calls), (1, "node_already_done", before_bytes, []))

    def test_dispatch_runner_timeout_and_failure_leave_node_not_done(self):
        cases = (
            ("timeout", subprocess.TimeoutExpired(cmd=["orca", "orchestration", "worker-start"], timeout=5), None, "unknown_submitted", "worker_start_timeout", "unknown_submitted"),
            ("post_submit_nonzero", None, exec_local.CommandResult(1, "", "failed"), "unknown_submitted", "worker_start_nonzero_after_submit", "unknown_submitted"),
            ("preflight_reject_17", None, exec_local.CommandResult(17, json.dumps({"code": "REJECTED_PREFLIGHT"}), ""), "before_submit_point", "worker_start_preflight_rejected", "claimed"),
        )
        for label, exc, res_obj, expected_status, expected_reason, expected_cli_state in cases:
            with self.subTest(label=label):
                self.tearDown()
                self.setUp()
                self.intake_plan_claim()
                self.assertEqual(self.route_node("impl-1")[0], 0)
                runner, calls = self.make_runner(worker_start_exc=exc, worker_start_result=res_obj)
                code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
                self.assertEqual((code, rows[0]["dispatched"], rows[0]["status"], rows[0]["reason"]), (1, False, expected_status, expected_reason))
                self.assertEqual(len([c for c, _ in calls if c[:3] == ["orca", "orchestration", "worker-start"]]), 1)
                ledger = Ledger(self.state)
                st = cli._scheduler_for(ledger.read_events(), ledger)._replay_locked()["states"]["impl-1"]
                self.assertFalse(st["done"])
                _, status_rows, _ = self.invoke("status")
                self.assertEqual(status_rows[0]["nodes"]["impl-1"]["state"], expected_cli_state)

    def test_report_refuses_missing_preconditions_and_wrong_state(self):
        self.intake_plan_claim()
        self.assertEqual(self.route_node("impl-1")[0], 0)
        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
        ledger = Ledger(self.state)

        with self.subTest("unknown_node"):
            before_bytes = self.ledger_bytes()
            code, rows, _ = self.invoke("report", "missing", "--file", str(self.report_file))
            self.assertEqual((code, rows[0]["reason"], self.ledger_bytes()), (1, "unknown_node", before_bytes))

        base_ev = {
            "node": "impl-1", "graph": "impl-1", "feature": "impl-1", "node_type": "implement",
            "placement": "local_orca_worker", "agent": "codex", "model": "gpt-5.4", "effort": "high",
            "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1,
            "repo": self.REPO, "sha": self.base_sha,
        }
        with self.subTest("missing_write_ahead_claim_even_with_submit"):
            ledger.append({"type": "submit", **base_ev, "state": "submitted", "status": "submitted", "sample_ref": self.DISPATCH_ID, "exit_code": 0, "timestamp": 1})
            before_bytes = self.ledger_bytes()
            code, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
            self.assertEqual((code, rows[0]["reason"], self.ledger_bytes()), (1, "missing_write_ahead_claim", before_bytes))

        with self.subTest("missing_submit_after_write_ahead"):
            ledger.append({"type": "claim", **base_ev, "state": "write_ahead", "status": "write_ahead", "reason": "write_ahead_entry:0123456789abcdef", "timestamp": 2})
            before_bytes = self.ledger_bytes()
            code, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
            self.assertEqual((code, rows[0]["reason"], self.ledger_bytes()), (1, "missing_submit", before_bytes))

        with self.subTest("submit_claim_mismatch"):
            ledger.append({
                "type": "submit", **{**base_ev, "agent": "grok", "model": "grok-4", "account": "acct-b1", "family": "xai"},
                "state": "submitted", "status": "submitted", "sample_ref": self.DISPATCH_ID, "exit_code": 0, "timestamp": 3,
            })
            before_bytes = self.ledger_bytes()
            code, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
            self.assertEqual((code, rows[0]["reason"], self.ledger_bytes()), (1, "submit_claim_mismatch", before_bytes))

        with self.subTest("node_not_claimed"):
            ledger.append({"type": "release", "node": "impl-1", "fence": 1, "reason": "test"})
            before_bytes = self.ledger_bytes()
            code, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
            self.assertEqual((code, rows[0]["reason"], self.ledger_bytes()), (1, "node_not_claimed", before_bytes))

    def test_report_refuses_unknown_submitted_and_already_done(self):
        self.intake_plan_claim()
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, _ = self.make_runner()
        dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(dcode, 0, drows)
        self._commit_worktree_change(drows[0]["worktree_path"])
        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[0], 0)
        before_bytes = self.ledger_bytes()
        code, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
        self.assertEqual((code, rows[0]["reason"], self.ledger_bytes()), (1, "node_already_done", before_bytes))

        self.tearDown()
        self.setUp()
        self.intake_plan_claim()
        self.assertEqual(self.route_node("impl-1")[0], 0)
        to_runner, _ = self.make_runner(worker_start_exc=subprocess.TimeoutExpired(cmd=["orca", "orchestration", "worker-start"], timeout=5))
        self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=to_runner)[0], 1)
        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
        before_bytes = self.ledger_bytes()
        code, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
        self.assertEqual((code, rows[0]["reason"], self.ledger_bytes()), (1, "unknown_submitted", before_bytes))

    def test_release_settles_timed_out_local_worker_start(self):
        from workro.host_reservations import counts

        self.intake_plan_claim()
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, _ = self.make_runner(worker_start_exc=subprocess.TimeoutExpired(cmd=["orca"], timeout=5))
        self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)[1][0]["reason"], "worker_start_timeout")
        self.assertEqual(counts("local", config_dir=self.config_dir), {"local": {"local": 1}})
        self.assertEqual(self.invoke("release", "impl-1", "--reason", "verified worker absent")[0], 0)
        self.assertEqual(counts("local", config_dir=self.config_dir), {})
        before = self.ledger_bytes()
        self.assertEqual(self.invoke("release", "impl-1", "--reason", "verified worker absent")[0], 0)
        self.assertEqual(self.ledger_bytes(), before)

    def test_report_settles_timed_out_local_worker_start(self):
        from workro.host_reservations import counts

        self.intake_plan_claim()
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, _ = self.make_runner(worker_start_exc=subprocess.TimeoutExpired(cmd=["orca"], timeout=5))
        self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)[1][0]["reason"], "worker_start_timeout")
        self.assertEqual(counts("local", config_dir=self.config_dir), {"local": {"local": 1}})
        report = {
            "dispatch_id": self.DISPATCH_ID, "node_id": "impl-1", "task_id": "impl-1",
            "attempt_id": 1, "fence": 2, "exit_code": 0,
        }
        self.report_file.write_text(json.dumps(report), encoding="utf-8")
        before = self.ledger_bytes()
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[1][0]["reason"], "worker_report_identity_mismatch")
        self.assertEqual(self.ledger_bytes(), before)
        report["fence"] = 1
        self.report_file.write_text(json.dumps(report), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[0], 0)
        self.assertEqual(counts("local", config_dir=self.config_dir), {})
        before = self.ledger_bytes()
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[1][0]["reason"], "already_reported")
        self.assertEqual(self.ledger_bytes(), before)

    def test_timeout_report_binds_to_dispatch_id_from_partial_stdout(self):
        from workro.host_reservations import counts

        self.intake_plan_claim()
        self.assertEqual(self.route_node("impl-1")[0], 0)
        timeout = subprocess.TimeoutExpired(cmd=["orca"], timeout=5, output=f"dispatchId={self.DISPATCH_ID}\n".encode())
        runner, _ = self.make_runner(worker_start_exc=timeout)
        result = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)[1][0]
        self.assertEqual((result["reason"], result["dispatch_id"]), ("worker_start_timeout", self.DISPATCH_ID))
        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_other", "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[1][0]["reason"], "worker_report_dispatch_id_mismatch")
        self.assertEqual(counts("local", config_dir=self.config_dir), {"local": {"local": 1}})
        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[0], 0)
        self.assertEqual(counts("local", config_dir=self.config_dir), {})

    def test_c6_precondition_refusals_write_nothing_and_never_lock_legitimate_attempt(self):
        # 1. Missing lanes.json / local-exec.json refuse with byte-identical ledger.
        self.intake_plan_claim()
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, calls = self.make_runner()
        lanes_path = self.config_dir / "lanes.json"
        lanes_backup = lanes_path.read_text(encoding="utf-8")
        lanes_path.unlink()
        before_bytes = self.ledger_bytes()
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["reason"], self.ledger_bytes(), calls), (1, "missing_lanes_config", before_bytes, []))
        lanes_path.write_text(lanes_backup, encoding="utf-8")

        exec_path = self.config_dir / "local-exec.json"
        exec_backup = exec_path.read_text(encoding="utf-8")
        exec_path.unlink()
        before_bytes = self.ledger_bytes()
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["reason"], self.ledger_bytes(), calls), (1, "missing_exec_config", before_bytes, []))
        exec_path.write_text(exec_backup, encoding="utf-8")

        # 2. Wrong dispatch_id report refuses with byte-identical ledger and does NOT lock legitimate report.
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 0, rows)
        wt1 = Path(rows[0]["worktree_path"])
        before_bytes = self.ledger_bytes()
        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_wrong_9999", "exit_code": 0}), encoding="utf-8")
        bad_code, bad_rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
        self.assertEqual((bad_code, bad_rows[0]["reported"], bad_rows[0]["reason"], self.ledger_bytes()), (1, False, "worker_report_dispatch_id_mismatch", before_bytes))

        # Now commit an out-of-scope edit and send the legitimate report -> succeeds!
        (wt1 / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        (wt1 / "src" / "other.py").write_text("VALUE = 999\n", encoding="utf-8")
        self.git(wt1, "add", "src/app.py", "src/other.py")
        self.git(wt1, "commit", "-m", "out of scope edit")
        tip1 = self.git(wt1, "rev-parse", "HEAD")
        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
        ok_code, ok_rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
        self.assertEqual((ok_code, ok_rows[0]["reported"], ok_rows[0]["status"]), (0, True, "completed"))

        # 3. Substantive accept reject (out_of_scope_change) appends 1 reject event, blocks open-pr,
        #    and does NOT lock a legitimate Attempt 2 (claim -> route -> dispatch -> report -> accept -> open-pr).
        self.seed_trusted_review(wt1, tip1, review_node="rev-1")
        acc1_code, acc1_rows, _ = self.invoke("accept", "impl-1", "--review-node", "rev-1", runner=runner)
        self.assertEqual((acc1_code, acc1_rows[0]["accepted"], acc1_rows[0]["reason"], acc1_rows[0]["event_type"]), (1, False, "out_of_scope_change", "reject"))
        bytes_after_reject = self.ledger_bytes()
        pr1_code, pr1_rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
        self.assertEqual((pr1_code, pr1_rows[0]["reason"], self.ledger_bytes()), (1, "missing_accept", bytes_after_reject))
        _, status_rows, _ = self.invoke("status")
        self.assertEqual(status_rows[0]["nodes"]["impl-1"]["state"], "rejected")

        # Attempt 2 succeeds end-to-end!
        next2_code, next2_rows, _ = self.invoke("next")
        self.assertEqual((next2_code, next2_rows[0]["node"], next2_rows[0]["attempt"], next2_rows[0]["fence"]), (0, "impl-1", 2, 2))
        runner2, _ = self.make_runner(dispatch_id="ctx_synth_0002", pr_number=99)
        self.run_to_accept(node_id="impl-1", dispatch_id="ctx_synth_0002", review_node="rev-2", runner=runner2, intake=False)
        pr2_code, pr2_rows, _ = self.invoke("open-pr", "impl-1", runner=runner2)
        self.assertEqual(pr2_code, 0, pr2_rows)
        self.assertEqual(pr2_rows[0]["pr_url"], f"https://github.com/{self.REPO}/pull/99")

    def test_c7_argparse_errors_return_nonzero_json(self):
        self.intake_plan_claim()
        for bad_argv in (
            ("dispatch", "impl-1"),
            ("report", "impl-1"),
            ("accept", "impl-1", "--repo-policy", "x.json"),
            ("open-pr", "impl-1", "--repo-policy", "x.json"),
        ):
            with self.subTest(bad_argv=bad_argv):
                before_bytes = self.ledger_bytes()
                code, rows, _ = self.invoke(*bad_argv)
                self.assertEqual(code, 2)
                self.assertEqual(len(rows), 1)
                self.assertIn("error", rows[0])
                self.assertEqual(rows[0]["reason"], "invalid_arguments")
                self.assertEqual(self.ledger_bytes(), before_bytes)

        # Real subprocess invocation also emits nonzero + JSON on stdout.
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        proc = subprocess.run(
            [sys.executable, "-m", "workro", "--state-dir", self.state, "dispatch", "impl-1"],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(proc.returncode, 2)
        payload = json.loads(proc.stdout.decode("utf-8").strip())
        self.assertIn("error", payload)
        self.assertEqual(payload["reason"], "invalid_arguments")

    def test_accept_refuses_without_receipt_and_wrong_states(self):
        self.intake_plan_claim()
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, calls = self.make_runner()
        d_code, d_rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(d_code, 0, d_rows)

        for label, argv, expected_reason in (
            ("unknown_node", ("accept", "missing"), "unknown_node"),
            ("missing_receipt", ("accept", "impl-1"), "missing_receipt"),
        ):
            with self.subTest(label=label):
                before_bytes, calls_before = self.ledger_bytes(), len(calls)
                code, rows, _ = self.invoke(*argv, runner=runner)
                self.assertEqual((code, rows[0]["reason"], self.ledger_bytes(), len(calls)), (1, expected_reason, before_bytes, calls_before))

        with self.subTest("receipt_failed"):
            wt_path = Path(d_rows[0]["worktree_path"])
            self.assertNotEqual(wt_path, Path(cli._worktree_path_for(self.state, "impl-1", "impl-1", 1)))
            (wt_path / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
            self.git(wt_path, "add", "src/app.py")
            self.git(wt_path, "commit", "-m", "valid edit")
            self.seed_trusted_review(wt_path, self.git(wt_path, "rev-parse", "HEAD"), review_node="rev-1")
            self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 1}), encoding="utf-8")
            self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[0], 1)
            before_bytes, calls_before = self.ledger_bytes(), len(calls)
            code, rows, _ = self.invoke("accept", "impl-1", "--review-node", "rev-1", runner=runner)
            self.assertEqual((code, rows[0]["reason"], self.ledger_bytes(), len(calls)), (1, "receipt_failed", before_bytes, calls_before))

        with self.subTest("unknown_submitted"):
            self.tearDown()
            self.setUp()
            self.intake_plan_claim()
            self.assertEqual(self.route_node("impl-1")[0], 0)
            to_runner, to_calls = self.make_runner(worker_start_exc=subprocess.TimeoutExpired(cmd=["orca", "orchestration", "worker-start"], timeout=5))
            self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=to_runner)[0], 1)
            before_bytes, calls_before = self.ledger_bytes(), len(to_calls)
            code, rows, _ = self.invoke("accept", "impl-1", runner=to_runner)
            self.assertEqual((code, rows[0]["reason"], self.ledger_bytes(), len(to_calls)), (1, "unknown_submitted", before_bytes, calls_before))

    def test_open_pr_refuses_without_accept_and_wrong_states(self):
        self.intake_plan_claim()
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, calls = self.make_runner(pr_number=66)
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 0, rows)
        wt = Path(rows[0]["worktree_path"])
        (wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "update answer")
        tip_sha = self.git(wt, "rev-parse", "HEAD")
        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[0], 0)

        for label, node_arg, expected_reason in (("unknown_node", "missing", "unknown_node"), ("missing_accept", "impl-1", "missing_accept")):
            with self.subTest(label=label):
                before_bytes, calls_before = self.ledger_bytes(), len(calls)
                code, rows, _ = self.invoke("open-pr", node_arg, runner=runner)
                self.assertEqual((code, rows[0]["reason"], self.ledger_bytes(), len(calls)), (1, expected_reason, before_bytes, calls_before))

        self.seed_trusted_review(wt, tip_sha, review_node="rev-1")
        self.assertEqual(self.invoke("accept", "impl-1", "--review-node", "rev-1", runner=runner)[0], 0)
        with self.subTest("reject_after_accept_blocks_open_pr"):
            Ledger(self.state).append({"type": "reject", "node": "impl-1", "node_type": "implement", "repo": self.REPO, "sha": tip_sha, "reason": "manual_reject", "timestamp": 99})
            before_bytes, calls_before = self.ledger_bytes(), len(calls)
            code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
            self.assertEqual((code, rows[0]["reason"], self.ledger_bytes(), len(calls)), (1, "missing_accept", before_bytes, calls_before))

        self.assertEqual(self.invoke("accept", "impl-1", "--review-node", "rev-1", runner=runner)[0], 0)
        self.assertEqual(self.invoke("open-pr", "impl-1", runner=runner)[0], 0)
        with self.subTest("pr_already_opened"):
            before_bytes, calls_before = self.ledger_bytes(), len(calls)
            code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
            self.assertEqual((code, rows[0]["reason"], self.ledger_bytes(), len(calls)), (1, "pr_already_opened", before_bytes, calls_before))

    def test_open_pr_refuses_review_node_and_unknown_submitted(self):
        Ledger(self.state).append_many([
            {
                "type": "route", "node": "writer-1", "attempt": 1, "fence": 1,
                "placement": "local", "lane": "local_orca_worker", "family": "openai",
                "single_legal_candidate": True, "reason": "routed",
            },
            {
                "type": "submit", "node": "writer-1", "attempt": 1, "fence": 1,
                "timestamp": 1, "placement": "local_orca_worker", "family": "openai",
                "state": "submitted", "status": "submitted", "sample_ref": "ctx_writer_1",
            },
            {
                "type": "receipt", "node": "writer-1", "attempt": 1, "fence": 1,
                "timestamp": 2, "placement": "local_orca_worker", "state": "completed",
                "status": "completed", "exit_code": 0, "sample_ref": "ctx_writer_1",
                "family": "openai",
            },
        ])
        review_handover = {
            "item_ref": "rev-only", "repo": self.REPO, "acceptance": ["review passes"],
            "data_level": "normal", "risk_tier": "small", "handed_at": "2026-12-09T10:00:00Z",
            "kind": "review",
            "writer_node": {"id": "writer-1", "type": "implement", "risk": "small", "actual_family": "openai", "mainline": "writer-main"},
        }
        self.handover_file.write_text(json.dumps(review_handover), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", "rev-only")[0], 0)
        self.assertEqual(self.invoke("next")[0], 0)
        before_bytes = self.ledger_bytes()
        runner, calls = self.make_runner()
        code, rows, _ = self.invoke("open-pr", "rev-only", runner=runner)
        self.assertEqual((code, rows[0]["reason"], self.ledger_bytes(), calls), (1, "review_node_cannot_open_pr", before_bytes, []))

        self.tearDown()
        self.setUp()
        self.intake_plan_claim()
        self.assertEqual(self.route_node("impl-1")[0], 0)
        to_runner, to_calls = self.make_runner(worker_start_exc=subprocess.TimeoutExpired(cmd=["orca", "orchestration", "worker-start"], timeout=5))
        self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=to_runner)[0], 1)
        before_bytes, calls_before = self.ledger_bytes(), len(to_calls)
        code, rows, _ = self.invoke("open-pr", "impl-1", runner=to_runner)
        self.assertEqual((code, rows[0]["reason"], self.ledger_bytes(), len(to_calls)), (1, "unknown_submitted", before_bytes, calls_before))

    def test_g14_draft_split_review_strips_draft_writer_and_binds_from_receipt(self):
        # Add an openai review rating at higher priority (0) than claude (1) so that
        # only true writer_family exclusion from impl-1's openai receipt routes to claude.
        routing = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
        routing["ratings"].append({
            "id": "rev-codex", "source": "owner line", "task_type": "review",
            "agent": "codex", "family": "openai", "group": "openai",
            "model": "gpt-5.4", "effort": "high", "priority": 0,
        })
        for r in routing["ratings"]:
            if r["id"] == "rev-claude":
                r["priority"] = 1
        (self.config_dir / "routing.json").write_text(json.dumps(routing), encoding="utf-8")

        # 1. Ruling 1: plan rejects any draft_split review node that does not hard-depend
        #    on an implement node of the same graph (or whose review_of is not such a hard dep).
        bad_splits = (
            (
                "review_without_hard_deps",
                [
                    impl_node("impl-1", ["src/app.py"], plan_sha=self.PLAN_SHA),
                    review_node("rev-1", [], writer=verified_writer()),
                ],
            ),
            (
                "review_depending_only_on_diagnose",
                [
                    {"id": "diag-1", "type": "diagnose", "risk": "small", "hard_deps": [], "owned_files": [], "data": {}},
                    review_node("rev-1", ["diag-1"]),
                ],
            ),
            (
                "review_of_not_in_hard_deps",
                [
                    impl_node("impl-1", ["src/app.py"], plan_sha=self.PLAN_SHA),
                    impl_node("impl-2", ["src/part2.py"], plan_sha=self.PLAN_SHA),
                    review_node("rev-1", ["impl-1"], review_of="impl-2"),
                ],
            ),
        )
        for label, bad_split in bad_splits:
            with self.subTest(bad_split=label):
                self.tearDown()
                self.setUp()
                handover = {
                    "item_ref": f"item-{label}", "repo": self.REPO, "acceptance": ["checks pass"],
                    "data_level": "normal", "risk_tier": "small", "handed_at": "2026-12-09T10:00:00Z",
                    "kind": "implement", "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                    "base_sha": self.base_sha, "draft_split": bad_split,
                }
                self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
                self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
                pcode, prows, _ = self.invoke("plan", f"item-{label}")
                self.assertEqual(pcode, 2, prows)
                events = Ledger(self.state).read_events()
                self.assertEqual(events[-1]["type"], "graph_rejected")
                self.assertEqual(events[-1]["reason"], "review_missing_writer_dep")

        # 2. Normal draft_split review node with spoofed draft writer ("google") waits for impl-1's
        #    bound completed receipt ("openai"), then routes excluding openai (picking claude/anthropic).
        self.tearDown()
        self.setUp()
        (self.config_dir / "routing.json").write_text(json.dumps(routing), encoding="utf-8")
        split = [
            impl_node("impl-1", ["src/app.py"], plan_sha=self.PLAN_SHA),
            review_node("rev-1", ["impl-1"], review_of="impl-1", writer=verified_writer()),
        ]
        self.intake_plan_claim(item_ref="item-g14", draft_split=split)
        # Before impl-1 has a bound completed receipt, rev-1 is neither claimable nor routable.
        self.assertEqual(self.invoke("next")[1][0]["claimable"], False)
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, _ = self.make_runner()
        dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(dcode, 0, drows)
        self._commit_worktree_change(drows[0]["worktree_path"])
        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[0], 0)

        # After impl-1 has its bound completed receipt (family="openai"), rev-1 claims and routes
        # with openai excluded via writer_family (never trusting spoofed draft "google").
        next_code, next_rows, _ = self.invoke("next")
        self.assertEqual((next_code, next_rows[0]["node"]), (0, "rev-1"))
        rev_route_code, rev_route_rows, _ = self.route_node("rev-1")
        self.assertEqual(rev_route_code, 0, rev_route_rows)
        decision = rev_route_rows[0]["decision"]
        self.assertEqual(decision["family"], "anthropic")
        self.assertEqual(decision["agent"], "claude")
        self.assertTrue(
            any(e.get("reason") == "writer_family" and "local_orca_worker" in e.get("cand", "") for e in decision["excluded"]),
            decision["excluded"],
        )

        # 3. Draft-split review binding uses route/dispatch family ("openai"), never a self-reported
        #    receipt family ("google") — even if the receipt itself carries a different family or omits family.
        for label, receipt_family in (("self_reported_google_on_receipt", "google"), ("omitted_family_on_receipt", None)):
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                (self.config_dir / "routing.json").write_text(json.dumps(routing), encoding="utf-8")
                self.intake_plan_claim(item_ref="item-g14-route-fam", draft_split=split)
                self.assertEqual(self.route_node("impl-1")[0], 0)
                rec_ev = {
                    "type": "receipt", "node": "impl-1", "attempt": 1, "fence": 1, "timestamp": 2,
                    "placement": "local_orca_worker", "state": "completed", "status": "completed",
                    "exit_code": 0, "sample_ref": self.DISPATCH_ID,
                }
                if receipt_family is not None:
                    rec_ev["family"] = receipt_family
                Ledger(self.state).append_many([
                    {
                        "type": "submit", "node": "impl-1", "attempt": 1, "fence": 1, "timestamp": 1,
                        "placement": "local_orca_worker", "family": "openai",
                        "state": "submitted", "status": "submitted", "sample_ref": self.DISPATCH_ID,
                    },
                    rec_ev,
                ])
                ncode, nrows, _ = self.invoke("next")
                self.assertEqual((ncode, nrows[0]["node"]), (0, "rev-1"))
                rcode, rrows, _ = self.route_node("rev-1")
                self.assertEqual(rcode, 0, rrows)
                self.assertEqual(rrows[0]["decision"]["family"], "anthropic")
                self.assertTrue(
                    any(e.get("reason") == "writer_family" and "local_orca_worker" in e.get("cand", "") for e in rrows[0]["decision"]["excluded"]),
                    rrows[0]["decision"]["excluded"],
                )

    def test_g7_standalone_review_handover_plans_and_routes_after_real_writer_report(self):
        # End-to-end: impl-1 dispatched + reported (real completed receipt, no accept yet)
        # unlocks a standalone review handover bound to impl-1's receipt family.
        self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, _ = self.make_runner()
        dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(dcode, 0, drows)
        self._commit_worktree_change(drows[0]["worktree_path"])
        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[0], 0)

        rev_handover = {
            "item_ref": "rev-standalone-1",
            "repo": self.REPO,
            "acceptance": ["review passes"],
            "data_level": "normal",
            "risk_tier": "small",
            "handed_at": "2026-12-09T10:05:00Z",
            "kind": "review",
            "writer_node": {
                "id": "impl-1",
                "type": "implement",
                "risk": "small",
                "actual_family": "google",
                "mainline": "impl-1",
            },
        }
        self.handover_file.write_text(json.dumps(rev_handover), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        pcode, prows, _ = self.invoke("plan", "rev-standalone-1")
        self.assertEqual(pcode, 0, prows)
        accepted = next(
            e for e in Ledger(self.state).read_events()
            if e["type"] == "graph_accepted" and e["node"] == "rev-standalone-1"
        )
        self.assertEqual(accepted["family"], "openai")
        self.assertEqual(self.invoke("next")[1][0]["node"], "rev-standalone-1")
        rcode, rrows, _ = self.route_node("rev-standalone-1")
        self.assertEqual(rcode, 0, rrows)
        self.assertEqual(rrows[0]["decision"]["family"], "anthropic")

    def test_ruling2_route_refuses_reroute_after_submit_for_current_attempt(self):
        self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, _ = self.make_runner()
        self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)[0], 0)
        before_bytes = self.ledger_bytes()
        code, rows, _ = self.route_node("impl-1")
        self.assertEqual((code, rows[0]["routed"], rows[0]["reason"], rows[0]["excluded"]), (1, False, "already_submitted", []))
        self.assertEqual(self.ledger_bytes(), before_bytes)

    def test_collect_cli_args_unknown_and_local_refusal_without_remote_config(self):
        # Missing node argument returns exit 2 structured JSON error.
        bad_code, bad_rows, _ = self.invoke("collect")
        self.assertEqual((bad_code, bad_rows[0]["reason"]), (2, "invalid_arguments"))

        # Unknown node returns exit 1 with status/branch/commit keys.
        u_code, u_rows, _ = self.invoke("collect", "missing-node")
        self.assertEqual(
            (u_code, u_rows[0]["status"], u_rows[0]["branch"], u_rows[0]["commit"], u_rows[0]["reason"]),
            (1, "failed", None, None, "unknown_node"),
        )

        # Locally dispatched node refuses as local_placement even when no remote_dispatch config exists.
        self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, _ = self.make_runner()
        self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)[0], 0)
        before_bytes = self.ledger_bytes()
        l_code, l_rows, _ = self.invoke("collect", "impl-1")
        self.assertEqual(
            (l_code, l_rows[0]["status"], l_rows[0]["branch"], l_rows[0]["commit"], l_rows[0]["reason"]),
            (1, "failed", None, None, "local_placement"),
        )
        self.assertEqual(self.ledger_bytes(), before_bytes)


class PlanRerunErrorMappingTests(CliFlowMixin, unittest.TestCase):
    ITEM = "item-rerun"

    def setUp(self) -> None:
        super().setUp()
        handover = {
            "item_ref": self.ITEM, "repo": self.REPO, "acceptance": ["checks pass"],
            "data_level": "normal", "risk_tier": "small", "handed_at": "2026-12-09T10:00:00Z",
            "kind": "implement", "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
            "base_sha": self.base_sha,
            "draft_split": [impl_node("impl-rerun", ["src/app.py"], plan_sha=self.PLAN_SHA)],
        }
        self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        code, rows, _ = self.invoke("plan", self.ITEM)
        self.assertEqual(code, 0, rows)

    def test_identical_rerun_short_circuits_before_graph_rejected_scan(self):
        Ledger(self.state).append({"type": "graph_rejected", "node": self.ITEM, "reason": "synthetic"})
        before = self.ledger_bytes()
        code, rows, err = self.invoke("plan", self.ITEM)
        self.assertEqual((code, rows), (0, [{"accepted": True, "nodes": ["impl-rerun"]}]), err)
        self.assertEqual(self.ledger_bytes(), before)

    def test_graph_rejected_without_accepted_plan_still_refuses(self):
        handover = json.loads(self.handover_file.read_text(encoding="utf-8"))
        handover["item_ref"] = "item-rejected"
        handover["draft_split"][0]["id"] = "impl-rejected"
        self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        Ledger(self.state).append({"type": "graph_rejected", "node": "item-rejected", "reason": "synthetic"})
        before = self.ledger_bytes()
        code, rows, _ = self.invoke("plan", "item-rejected")
        self.assertEqual(code, 2)
        self.assertIn("handover_already_planned", rows[0]["error"])
        self.assertEqual(self.ledger_bytes(), before)

    def test_non_missing_os_error_is_not_mapped_to_already_planned(self):
        split_path = Path(cli._split_path(self.ITEM, self.state))
        split_path.unlink()
        split_path.mkdir()
        before = self.ledger_bytes()
        code, rows, _ = self.invoke("plan", self.ITEM)
        self.assertEqual(code, 2)
        self.assertNotIn("handover_already_planned", rows[0]["error"])
        self.assertEqual(self.ledger_bytes(), before)

    def test_type_error_is_not_mapped_to_already_planned(self):
        before = self.ledger_bytes()
        with patch("workro.cli._plan_content_digest", side_effect=TypeError("synthetic programming error")):
            code, rows, _ = self.invoke("plan", self.ITEM)
        self.assertEqual(code, 2)
        self.assertNotIn("handover_already_planned", rows[0]["error"])
        self.assertIn("synthetic programming error", rows[0]["error"])
        self.assertEqual(self.ledger_bytes(), before)

    def test_missing_split_file_still_maps_to_already_planned(self):
        Path(cli._split_path(self.ITEM, self.state)).unlink()
        code, rows, _ = self.invoke("plan", self.ITEM)
        self.assertEqual(code, 2)
        self.assertIn("handover_already_planned", rows[0]["error"])


class CliRoutePlacementConstraintTests(CliFlowMixin, unittest.TestCase):
    """Regression tests for `workro route <node> --placement <constraint>`."""

    REPO = "example/repo"

    def _configure_multi_lane(self, *, repo_local_only: bool = False):
        routing = {
            "ratings": [
                {"id": "impl-codex", "source": "owner line", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-5.4", "effort": "high", "priority": 0},
                {"id": "impl-grok", "source": "owner line", "task_type": "implement", "agent": "grok", "family": "xai", "group": "xai", "model": "grok-4", "effort": "high", "priority": 1},
                {"id": "rev-claude", "source": "owner line", "task_type": "review", "agent": "claude", "family": "anthropic", "group": "anthropic", "model": "claude-sonnet-4-6", "effort": "high", "priority": 0},
            ],
            "groups": {"openai": ["openai"], "xai": ["xai"], "anthropic": ["anthropic"]},
            "group_members": {"openai": ["acct-a1"], "xai": ["acct-x1"], "anthropic": ["acct-d1"]},
            "model_tiers": {"gpt-5.4": "L", "grok-4": "L"},
        }
        lanes = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {"id": "codex-local", "agent": "codex", "account_lane": "codex", "placement": "local", "priority": 0, "key": "direct", "status": "live", "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok"},
                {"id": "grok-remote", "agent": "grok", "account_lane": "grok", "placement": "remote-a", "priority": 2, "key": "direct", "status": "live", "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok"},
                {"id": "claude-local", "agent": "claude", "account_lane": "claude", "placement": "local", "priority": 1, "key": "direct", "status": "live", "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok"},
                {"id": "claude-stopped", "agent": "claude", "account_lane": "claude", "placement": "claude_cloud", "priority": 0, "key": "direct", "status": "stopped", "entry": None, "submit_point": None, "reject_codes": None, "probe": None},
                {"id": "gemini-app", "agent": "agy", "account_lane": "gemini", "placement": "local", "priority": 99, "key": "none", "status": "forbidden", "entry": None, "submit_point": None, "reject_codes": None, "probe": None},
            ],
        }
        local_exec = {
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: f"https://github.com/{self.REPO}.git"},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "orca": {
                "enabled": True,
                "command": "orca",
                "environment": "remote-a-env",
                "agents": ["grok"],
                "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
                "worker_identity": {"name": "Workro", "email": "workro@localhost"},
            },
        }
        self.write_operator_configs(routing=routing, lanes=lanes, local_exec=local_exec)
        legacy = {"repos": {self.REPO: {"local_only": repo_local_only, "repo_class": "normal"}}}
        repo_pol = {"version": 1, "repos": {self.REPO: {"local_only": repo_local_only, "repo_class": "normal"}}, "legacy_policy": legacy}
        repo_pol["sha256"] = policy_digest(repo_pol)
        (self.config_dir / "legacy-policy.json").write_text(json.dumps(legacy), encoding="utf-8")
        (self.config_dir / "config.json").write_text(json.dumps({"legacy_repo_policy_path": "legacy-policy.json"}), encoding="utf-8")
        (self.config_dir / "repo-policy.json").write_text(json.dumps(repo_pol), encoding="utf-8")

    def _snapshot(self):
        snap = self.fresh_snapshot()
        snap["remote_load"] = {"host": "remote-a", "state": "ok", "load_1m": 0.5,
                               "taken_at": snap["taken_at"], "reason": None}
        snap["accounts"].append({
            "lane": "grok", "account": "acct-x1", "family": "xai", "group": "xai",
            "paid": False, "state": "enough", "windows": {"5h": 80, "7d": 80},
            "cooldown_until": None, "reset_at": None,
        })
        return snap

    def _route_with(self, node_id, *extra):
        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.config_dir)}), patch(
            "workro.cli.readings.snapshot", return_value=self._snapshot()
        ):
            return self.invoke("route", node_id, *extra)

    def test_vm_accept_route_uses_no_gateway_or_model_config(self):
        self._configure_multi_lane()
        config = self.config_dir / "lanes.json"
        lanes = json.loads(config.read_text())
        lanes["lanes"].append(dict(id="instabox-vm", agent="vm", placement="vm_pro", status="live",
            key="none", account_lane="instabox", entry="fixture", submit_point="lease acquired",
            reject_codes=[2], probe="fixture"))
        config.write_text(json.dumps(lanes))
        self.intake_plan_claim()
        with patch.object(cli.readings, "snapshot", return_value=self._snapshot()) as readings:
            self.assertEqual(self.invoke("route", "impl-1", "--placement", "local")[0], 0)
            readings.assert_called_once()
        (self.config_dir / "routing.json").unlink()
        (self.config_dir / "readings-map.json").unlink()
        self.handover_file.write_text(json.dumps(dict(item_ref="verify-1", repo=self.REPO, kind="vm_accept",
            base_sha=self.base_sha, acceptance=["true"], data_level="normal", risk_tier="small",
            handed_at="2026-01-01T00:00:00Z")))
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", "verify-1")[0], 0)
        with patch.dict(os.environ, {"WORKRO_NEXT_NODE": "verify-1"}):
            self.assertEqual(self.invoke("next")[1][0]["node"], "verify-1")
        with patch.object(cli.keyallow, "make_key_allow_provider", side_effect=AssertionError("gateway")), \
                patch.object(cli.readings, "snapshot", side_effect=AssertionError("quota read")):
            code, rows, err = self.invoke("route", "verify-1")
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0]["decision"]["lane_id"], "instabox-vm")
        self.assertNotIn("model", Ledger(self.state).read_events()[-1])

    def test_route_records_epoch_timestamp(self):
        self._configure_multi_lane()
        self.intake_plan_claim()
        instant = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)
        snapshot = {**self._snapshot(), "taken_at": instant.isoformat()}
        with patch.object(cli, "datetime", wraps=datetime) as clock, patch.object(self, "_snapshot", return_value=snapshot):
            clock.now.return_value = instant
            code, rows, err = self._route_with("impl-1")

        self.assertEqual(code, 0, (rows, err))
        event = Ledger(self.state).read_events()[-1]
        self.assertEqual(event["type"], "route")
        self.assertEqual(event.get("timestamp"), instant.timestamp())

    def test_route_placement_flag_overrides_default_writer_ranking(self):
        """--placement overrides the default writer ranking.

        Cloud-first implement ranking puts off-machine lanes ahead of local ones within the same
        payment tier, so the default writer is now grok-remote on remote-a; before, quota and load
        were tied and codex-local won by lane id. Pinning codex-local still overrides that default.
        """
        self._configure_multi_lane()
        self.intake_plan_claim()
        # Off-machine beats local within the same payment tier, so the default is grok-remote.
        code_def, rows_def, _ = self._route_with("impl-1")
        self.assertEqual(code_def, 0, rows_def)
        self.assertEqual((rows_def[0]["decision"]["placement"], rows_def[0]["decision"]["lane_id"]), ("remote-a", "grok-remote"))

        code_local, rows_local, _ = self._route_with("impl-1", "--placement", "codex-local")
        self.assertEqual(code_local, 0, rows_local)
        self.assertEqual((rows_local[0]["decision"]["placement"], rows_local[0]["decision"]["lane_id"]), ("local", "codex-local"))

        # With --placement: remote constraints still select grok-remote.
        for spec in ("remote-a", "host:remote-a", "grok-remote", "lane:grok-remote", "grok@remote-a"):
            with self.subTest(spec=spec):
                code, rows, _ = self._route_with("impl-1", "--placement", spec)
                self.assertEqual(code, 0, rows)
                self.assertEqual((rows[0]["decision"]["placement"], rows[0]["decision"]["lane_id"]), ("remote-a", "grok-remote"))

    def test_route_placement_flag_rejects_illegal_or_malformed_without_ledger_write(self):
        self._configure_multi_lane()
        self.intake_plan_claim()
        before = self.ledger_bytes()

        for spec, exp_reason, exp_excl_reason in (
            ("gemini-app", "no_legal_candidate", "lane_forbidden"),
            ("claude-stopped", "no_legal_candidate", "lane_not_live"),
            ("claude-local", "no_legal_candidate", "capability_unrated"),
            ("remote-z", "unknown_placement_constraint", "unknown_placement_constraint"),
            ("host:", "invalid_placement_constraint", None),
            ("", "invalid_placement_constraint", None),
        ):
            with self.subTest(spec=spec):
                code, rows, _ = self._route_with("impl-1", "--placement", spec)
                self.assertEqual(code, 1, rows)
                self.assertFalse(rows[0]["routed"])
                self.assertEqual(rows[0]["reason"], exp_reason)
                if exp_excl_reason is not None:
                    self.assertTrue(any(e["reason"] == exp_excl_reason for e in rows[0]["excluded"]), rows[0])
                self.assertEqual(self.ledger_bytes(), before)

    def test_route_placement_flag_enforces_local_only_data_level(self):
        self._configure_multi_lane()
        handover = {
            "item_ref": "impl-lo",
            "repo": self.REPO,
            "acceptance": ["checks pass"],
            "data_level": "local_only",
            "risk_tier": "small",
            "handed_at": "2026-12-09T10:00:00Z",
            "kind": "implement",
            "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
            "base_sha": self.base_sha,
            "owned_files": ["src/app.py"],
        }
        self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", "impl-lo")[0], 0)
        self.assertEqual(self.invoke("next")[0], 0)
        before = self.ledger_bytes()
        code, rows, _ = self._route_with("impl-lo", "--placement", "grok@remote-a")
        self.assertEqual(code, 1, rows)
        self.assertFalse(rows[0]["routed"])
        self.assertEqual(rows[0]["reason"], "data_level_local_only")
        self.assertEqual(self.ledger_bytes(), before)

    def test_dispatch_refuses_intervening_route_outside_placement_constraint(self):
        self._configure_multi_lane()
        self.intake_plan_claim()
        # 1. The initial route honors the local placement constraint.
        code_r1, rows_r1, _ = self._route_with("impl-1", "--placement", "codex-local")
        self.assertEqual(code_r1, 0, rows_r1)
        self.assertEqual((rows_r1[0]["decision"]["placement"], rows_r1[0]["decision"]["lane_id"]), ("local", "codex-local"))

        # 2. An intervening route with a remote constraint supersedes the local route.
        code_r2, rows_r2, _ = self._route_with("impl-1", "--placement", "grok-remote")
        self.assertEqual(code_r2, 0, rows_r2)
        self.assertEqual((rows_r2[0]["decision"]["placement"], rows_r2[0]["decision"]["lane_id"]), ("remote-a", "grok-remote"))

        before_dispatch = self.ledger_bytes()
        runner, calls = self.make_runner()
        # 3. Dispatch carrying the earlier local constraint refuses cleanly with zero submission.
        for spec in ("local", "host:local", "codex-local", "lane:codex-local", "codex@local"):
            with self.subTest(spec=spec):
                with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.config_dir)}):
                    code_d, rows_d, _ = self.invoke(
                        "dispatch", "impl-1", "--spec-file", str(self.spec_file),
                        "--placement", spec, runner=runner,
                    )
                self.assertEqual(code_d, 1, rows_d)
                self.assertFalse(rows_d[0]["dispatched"])
                self.assertEqual(rows_d[0]["reason"], "route_placement_constraint_mismatch")
                self.assertEqual(self.ledger_bytes(), before_dispatch)
                self.assertEqual(calls, [])

        # 4. Malformed / unknown placement constraint on dispatch also refuses cleanly.
        for bad, exp in (("host:", "invalid_placement_constraint"), ("remote-z", "unknown_placement_constraint")):
            with self.subTest(bad=bad):
                with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.config_dir)}):
                    code_b, rows_b, _ = self.invoke(
                        "dispatch", "impl-1", "--spec-file", str(self.spec_file),
                        "--placement", bad, runner=runner,
                    )
                self.assertEqual(code_b, 1, rows_b)
                self.assertFalse(rows_b[0]["dispatched"])
                self.assertEqual(rows_b[0]["reason"], exp)
                self.assertEqual(self.ledger_bytes(), before_dispatch)
                self.assertEqual(calls, [])

        # 5. A later route back onto codex-local, then the matching constraint dispatches.
        code_r3, rows_r3, _ = self._route_with("impl-1", "--placement", "codex-local")
        self.assertEqual(code_r3, 0, rows_r3)
        self.assertEqual((rows_r3[0]["decision"]["placement"], rows_r3[0]["decision"]["lane_id"]), ("local", "codex-local"))
        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.config_dir)}):
            code_ok, rows_ok, _ = self.invoke(
                "dispatch", "impl-1", "--spec-file", str(self.spec_file),
                "--placement", "codex-local", runner=runner,
            )
        self.assertEqual(code_ok, 0, rows_ok)
        self.assertTrue(rows_ok[0]["dispatched"])


class PlanCheckAliasTests(unittest.TestCase):
    def _codes(self, cli_argv, check_argv):
        from io import StringIO
        from workro.plan_check import main as plan_check_main
        out, err = StringIO(), StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            alias = cli.main(cli_argv)
        out, err = StringIO(), StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            direct = plan_check_main(check_argv)
        return alias, direct

    def _write(self, root, name, payload):
        path = os.path.join(root, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        return path

    def test_check_parallel_alias_returns_plan_check_exit_code(self):
        import tempfile
        valid_doc = [
            {"id": "t1", "allowed_files": ["src/a.py"], "verify": ["python3 -m unittest"], "data_level": "normal"},
            {"id": "t2", "allowed_files": ["src/b.py"], "verify": ["python3 -m unittest"], "data_level": "normal"},
        ]
        invalid_doc = [
            {"id": "t1", "allowed_files": ["src/a.py"], "verify": ["python3 -m unittest"], "data_level": "normal"},
            {"id": "t2", "allowed_files": ["src/a.py"], "verify": ["python3 -m unittest"], "data_level": "normal"},
        ]
        with tempfile.TemporaryDirectory(prefix="workro-plan-alias-") as root:
            valid = self._write(root, "valid.json", valid_doc)
            invalid = self._write(root, "invalid.json", invalid_doc)
            alias, direct = self._codes(["plan", "--check-parallel", valid], [valid])
            self.assertEqual(alias, direct)
            self.assertEqual(alias, 0)
            alias, direct = self._codes(["plan", "--check-parallel", invalid], [invalid])
            self.assertEqual(alias, direct)
            self.assertEqual(alias, 1)
            alias, direct = self._codes(["plan", "--check-parallel=" + valid], [valid])
            self.assertEqual(alias, direct)
            self.assertEqual(alias, 0)

    def test_check_parallel_accepts_several_spec_files(self):
        import tempfile
        first = [
            {"id": "t1", "allowed_files": ["src/a.py"], "verify": ["python3 -m unittest"], "data_level": "normal"},
        ]
        second = [
            {"id": "t2", "allowed_files": ["src/b.py"], "verify": ["python3 -m unittest"], "data_level": "normal"},
        ]
        overlap = [
            {"id": "t3", "allowed_files": ["src/a.py"], "verify": ["python3 -m unittest"], "data_level": "normal"},
        ]
        with tempfile.TemporaryDirectory(prefix="workro-plan-alias-") as root:
            path_a = self._write(root, "a.json", first)
            path_b = self._write(root, "b.json", second)
            path_c = self._write(root, "c.json", overlap)
            alias, direct = self._codes(["plan", "--check-parallel", path_a, path_b], [path_a, path_b])
            self.assertEqual(alias, direct)
            self.assertEqual(alias, 0)
            alias, direct = self._codes(["plan", "--check-parallel", path_a, path_c], [path_a, path_c])
            self.assertEqual(alias, direct)
            self.assertEqual(alias, 1)

    def test_check_parallel_rejects_option_shaped_paths(self):
        for flag in ("--help", "-h", "--h", "--he", "--hel"):
            with self.subTest(flag=flag):
                code, rows, err = self._reject(["plan", "--check-parallel=" + flag])
                self.assertEqual(code, 2)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["reason"], "invalid_arguments")
                self.assertIn(flag, rows[0]["error"])
                self.assertIn(flag, err)
                self.assertNotIn("ok", rows[0])

    def _reject(self, argv):
        from io import StringIO
        out, err = StringIO(), StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            code = cli.main(argv)
        rows = [json.loads(line) for line in out.getvalue().splitlines()]
        return code, rows, err.getvalue()

    def test_check_parallel_rejects_dropped_specs(self):
        cases = (
            ["plan", "h1", "--check-parallel", "a.json"],
            ["plan", "--check-parallel=a.json", "b.json"],
            ["plan", "a.json", "--check-parallel", "b.json"],
            ["plan", "--check-parallel", "a.json", "--", "b.json"],
            ["plan", "--check-parallel=a.json", "--check-parallel=b.json"],
            ["plan", "--check-parallel"],
        )
        for argv in cases:
            with self.subTest(argv=argv):
                code, rows, _ = self._reject(argv)
                self.assertEqual(code, 2)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["reason"], "invalid_arguments")
                self.assertTrue(rows[0]["error"])

    def test_plan_help_lists_check_parallel(self):
        from io import StringIO
        buf = StringIO()
        with patch("sys.stdout", buf):
            with self.assertRaises(SystemExit) as caught:
                cli.main(["plan", "--help"])
        self.assertIn(caught.exception.code, (0, None))
        self.assertIn("--check-parallel", buf.getvalue())

    def test_plan_without_handover_id_stays_invalid_arguments(self):
        from io import StringIO
        out, err = StringIO(), StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            code = cli.main(["plan"])
        rows = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(code, 2)
        self.assertEqual(rows[0]["reason"], "invalid_arguments")
        self.assertEqual(rows[0]["error"], "the following arguments are required: handover_id")


class CliDriverHelperTests(unittest.TestCase):
    def test_orca_session_env_error_only_for_live_worker_start_lanes(self):
        import tempfile
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = os.path.realpath(raw_tmp)
            self.assertIsNone(cli.orca_session_env_error(tmp, {}))  # no lanes.json
            lane = {"id": "l1", "placement": "local", "status": "live", "entry": "orca orchestration worker-start"}
            full = {"ORCA_AGENT_SESSION_ID": "synthetic-id", "ORCA_AGENT_SESSION_SPAWN_TOKEN": "synthetic-token"}
            orca = {"command": "orca", "environment": "remote-a-env", "agents": ["grok"],
                    "repo_selectors": {"example/repo": "id:proj-1"}, "worker_identity": {"name": "Workro", "email": "workro@localhost"}}
            remote = {**lane, "entry": "remote-dispatch.sh", "placement": "remote-a"}
            for lanes, env, missing, orca_enabled in (
                ([lane], {}, "ORCA_AGENT_SESSION_ID, ORCA_AGENT_SESSION_SPAWN_TOKEN", None),
                ([lane], {**full, "ORCA_AGENT_SESSION_SPAWN_TOKEN": "  "}, "ORCA_AGENT_SESSION_SPAWN_TOKEN", None),
                ([remote], {"ORCA_AGENT_SESSION_SPAWN_TOKEN": "x"}, "ORCA_AGENT_SESSION_ID", True),
                ([remote], {}, None, False),  # remote-a refuses before worker-start while Orca is disabled
                ([remote], {}, None, None),
                ([lane], full, None, None),
                ([{**lane, "status": "stopped"}], {}, None, None),
                ([{**lane, "entry": "claude --cloud", "placement": "claude_cloud"}], {}, None, None),
            ):
                with self.subTest(lanes=lanes, env=sorted(env), orca_enabled=orca_enabled):
                    Path(tmp, "lanes.json").write_text(json.dumps({"lanes": lanes}), encoding="utf-8")
                    Path(tmp, "local-exec.json").unlink(missing_ok=True)
                    if orca_enabled is not None:
                        Path(tmp, "local-exec.json").write_text(json.dumps({"orca": {**orca, "enabled": orca_enabled}}), encoding="utf-8")
                    err = cli.orca_session_env_error(tmp, env)
                    if missing is None:
                        self.assertIsNone(err)
                    else:
                        self.assertEqual(err, f"orca_session_env_missing ({missing} unset; live Orca worker-start lanes: l1)")
                        self.assertNotIn("synthetic", err)

    def test_orca_session_env_error_skips_synthetic_orca_stubs_but_fails_closed_for_real_commands(self):
        import stat
        import tempfile
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(os.path.realpath(raw_tmp))
            cfg = tmp / "cfg"
            cfg.mkdir()
            stub_bin = tmp / "bin"
            stub_bin.mkdir()
            local_lane = {"id": "local_audit", "placement": "local", "status": "live", "entry": "orca orchestration worker-start"}
            remote_lane = {"id": "codex-remote", "placement": "remote-a", "status": "live", "entry": "orca orchestration worker-start"}
            orca_doc = {"enabled": True, "command": "orca", "environment": "remote-a-env", "agents": ["codex"],
                        "repo_selectors": {"example/repo": "id:proj-1"}, "worker_identity": {"name": "Workro", "email": "workro@localhost"}}
            (cfg / "lanes.json").write_text(json.dumps({"lanes": [local_lane, remote_lane]}), encoding="utf-8")
            (cfg / "local-exec.json").write_text(json.dumps({"entries": {"orca_cmd": "orca"}, "orca": orca_doc}), encoding="utf-8")
            orca_bin = stub_bin / "orca"
            env = {"PATH": str(stub_bin)}
            for label, body, expect_error in (
                ("orca_probe_stub", f"#!{sys.executable}\nfrom workro import orca_probe\n", False),
                ("tests_module_stub", f"#!{sys.executable}\nfrom tests import test_w4_regate as mod\n", False),
                ("shell_wrapper", "#!/bin/sh\nexit 0\n", True),
                ("non_stub_python", f"#!{sys.executable}\nimport sys\nsys.exit(0)\n", True),
                ("binary_bytes", None, True),
            ):
                with self.subTest(case=label):
                    if body is None:
                        orca_bin.write_bytes(b"\x7fELF\x00\x00\x00\x00")
                    else:
                        orca_bin.write_text(body, encoding="utf-8")
                    orca_bin.chmod(orca_bin.stat().st_mode | stat.S_IXUSR)
                    err = cli.orca_session_env_error(cfg, env)
                    if expect_error:
                        self.assertEqual(
                            err,
                            "orca_session_env_missing (ORCA_AGENT_SESSION_ID, ORCA_AGENT_SESSION_SPAWN_TOKEN unset; "
                            "live Orca worker-start lanes: local_audit, codex-remote)",
                        )
                    else:
                        self.assertIsNone(err)
            orca_bin.unlink()
            self.assertIsNotNone(cli.orca_session_env_error(cfg, env))

    def test_orca_session_env_required_names_exact_and_passes_with_both_set(self):
        import tempfile
        self.assertEqual(cli.ORCA_SESSION_ENV, ("ORCA_AGENT_SESSION_ID", "ORCA_AGENT_SESSION_SPAWN_TOKEN"))
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(os.path.realpath(raw_tmp))
            lane = {"id": "l1", "placement": "local", "status": "live", "entry": "orca orchestration worker-start"}
            (tmp / "lanes.json").write_text(json.dumps({"lanes": [lane]}), encoding="utf-8")
            missing_token = {"ORCA_AGENT_SESSION_ID": "synthetic-id"}
            self.assertEqual(
                cli.orca_session_env_error(tmp, missing_token),
                "orca_session_env_missing (ORCA_AGENT_SESSION_SPAWN_TOKEN unset; live Orca worker-start lanes: l1)",
            )
            valid = {"ORCA_AGENT_SESSION_ID": "synthetic-id", "ORCA_AGENT_SESSION_SPAWN_TOKEN": "synthetic-token"}
            self.assertIsNone(cli.orca_session_env_error(tmp, valid))

    def test_reusable_collected_receipt_requires_bound_verified_completion(self):
        submit = {"type": "submit", "node": "n1", "status": "submitted", "state": "submitted", "attempt": 1, "fence": 1, "sample_ref": "term-1"}
        done = {"type": "receipt", "node": "n1", "status": "completed", "state": "completed", "reason": "pushed",
                "exit_code": 0, "attempt": 1, "fence": 1, "sample_ref": "term-1", "commit": "c" * 40}
        self.assertEqual(cli.reusable_collected_receipt([submit, done], "n1", "term-1"), done)
        self.assertEqual(cli.reusable_collected_receipt([submit, done], "n1"), done)
        for label, events, dispatch_id in (
            ("other_dispatch", [submit, done], "term-2"),
            ("no_receipt", [submit], "term-1"),
            ("failed", [submit, {**done, "status": "failed", "state": "failed", "exit_code": 1}], "term-1"),
            ("unbound_attempt", [submit, {**done, "attempt": 2}], "term-1"),
            ("no_commit", [submit, {k: v for k, v in done.items() if k != "commit"}], "term-1"),
            ("rejected", [submit, done, {"type": "reject", "node": "n1", "attempt": 1, "fence": 1}], "term-1"),
            ("unknown", [submit, done, {"type": "unknown_submitted", "node": "n1"}], "term-1"),
        ):
            with self.subTest(label):
                self.assertIsNone(cli.reusable_collected_receipt(events, "n1", dispatch_id))


class SingleLaneReviewPreSubmitRetryTests(CliFlowMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        from tests._helpers_remote_dispatch import install_agy_orca_stub
        install_agy_orca_stub(self)

    def _claimed_review(self):
        self.intake_plan_claim(item_ref="writer-1", owned_files=["src/app.py"])
        history = Ledger(self.state)
        claim = next(ev for ev in reversed(history.read_events()) if ev.get("type") == "claim" and ev.get("node") == "writer-1")
        common = {"node": "writer-1", "attempt": claim["attempt"], "fence": claim["fence"], "timestamp": 10, "placement": "local", "family": "openai", "model": "gpt-5.4", "sample_ref": "ctx_writer1", "node_type": "implement"}
        history.append_many([
            {"type": "submit", "status": "submitted", "state": "submitted", **common},
            {"type": "receipt", "status": "completed", "state": "completed", "exit_code": 0, "commit": self.base_sha, **common},
        ])
        review = {
            "item_ref": "rev-1", "repo": self.REPO, "acceptance": ["review passes"], "data_level": "normal",
            "risk_tier": "small", "handed_at": "2026-12-10T01:00:00Z", "kind": "review", "base_sha": self.base_sha,
            "writer_node": {"id": "writer-1", "type": "implement", "risk": "small", "actual_family": "openai", "mainline": "writer-1"},
        }
        self.handover_file.write_text(json.dumps(review), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", "rev-1")[0], 0)
        nxt = self.invoke("next")[1][0]
        self.assertEqual((nxt.get("claimable"), nxt.get("node")), (True, "rev-1"), nxt)
        return history, nxt

    def _fail_and_reroute(self, history, nxt, *, sample_ref):
        bound = {"node": "rev-1", "attempt": nxt["attempt"], "fence": nxt["fence"], "timestamp": 20, "lane": "local_audit", "placement": "local",
                 "family": "anthropic", "model": "claude-sonnet-4-6", "node_type": "review", "reason": "orca_submit_unknown", "exit_code": 1,
                 **({"sample_ref": sample_ref} if sample_ref else {})}
        # Orca worker-start refused: the attempt ends with a submit_not_started receipt and a failed receipt.
        history.append_many([
            {"type": "receipt", "status": "submit_not_started", "state": "before_submit_point", **bound},
            {"type": "receipt", "status": "failed", "state": "failed", **bound},
        ])
        return self.route_node("rev-1")

    def test_single_lane_review_pre_submit_failure_retries_same_lane(self):
        history, nxt = self._claimed_review()
        code, rows, _ = self._fail_and_reroute(history, nxt, sample_ref=None)
        self.assertEqual(code, 0, rows)
        self.assertEqual(rows[0]["decision"]["lane_id"], "local_audit", rows)
        self.assertFalse(any(ev.get("type") == "unknown_submitted" and ev.get("node") == "rev-1" for ev in history.read_events()))

    def test_single_lane_review_failure_with_dispatch_id_still_burns_lane(self):
        history, nxt = self._claimed_review()
        code, rows, _ = self._fail_and_reroute(history, nxt, sample_ref="ctx_revdead")
        self.assertEqual(code, 1, rows)
        self.assertEqual((rows[0].get("status"), rows[0].get("reason")), ("needs_human", "needs_human: no_eligible_review_lane"), rows)


class GraphRejectedTimestampTests(CliFlowMixin, unittest.TestCase):
    def test_plan_graph_rejected_writes_numeric_timestamp(self):
        from workro import w4_verify

        # Review handover referencing a writer not in ledger triggers graph_rejected in cli.py.
        bad_review = {
            "item_ref": "rev-missing-writer",
            "repo": self.REPO,
            "acceptance": ["review passes"],
            "data_level": "normal",
            "risk_tier": "small",
            "handed_at": "2026-12-10T01:00:00Z",
            "kind": "review",
            "base_sha": self.base_sha,
            "writer_node": {
                "id": "writer-never-ran",
                "type": "implement",
                "risk": "small",
                "actual_family": "openai",
                "mainline": "writer-never-ran",
            },
        }
        self.handover_file.write_text(json.dumps(bad_review), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        code, _, _ = self.invoke("plan", "rev-missing-writer")
        self.assertEqual(code, 2)
        rej = [ev for ev in Ledger(self.state).read_events() if ev.get("type") == "graph_rejected"][-1]
        ts = rej.get("timestamp")
        self.assertIsInstance(ts, (int, float))
        self.assertNotIsInstance(ts, bool)
        self.assertIsNotNone(w4_verify._parse_ts_seconds(ts))


class StatusAccelTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()

    def _write_config(self, *, lanes, limits):
        (self.cfg_dir / "lanes.json").write_text(json.dumps({"lanes": lanes}), encoding="utf-8")
        (self.cfg_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")

    def _default_limits(self, *, cloud_cap=3, lane_caps=None):
        doc = {
            "freshness_s": {"value": 600},
            "local_workers": {"value": [2, 3]},
            "plane_caps": {"value": {"cloud": cloud_cap, "remote": 3, "vm": 3, "local": 3}},
        }
        if lane_caps is not None:
            doc["max_inflight_dispatches_by_lane"] = lane_caps
        return doc

    def _invoke_accel(self, *extra_args, state_dir=None):
        from io import StringIO
        sd = str(state_dir if state_dir is not None else self.state_dir)
        out, err = StringIO(), StringIO()
        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.cfg_dir)}), \
                patch("sys.stdout", out), patch("sys.stderr", err):
            code = cli.main(["--state-dir", sd, "status", "--accel", *extra_args])
        rows = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        return code, rows, err.getvalue()

    def test_status_accel_healthy_state_exits_0_and_is_read_only(self):
        now = datetime.now(timezone.utc).timestamp()
        self._write_config(
            lanes=[
                {"id": "agy-local", "placement": "local", "status": "live"},
                {"id": "codex-remote", "placement": "remote-a", "status": "live"},
                {"id": "agy-cloud", "placement": "agy_cloud", "status": "stopped"},
            ],
            limits=self._default_limits(cloud_cap=3),
        )
        ledger_path = self.state_dir / "ledger.jsonl"
        events = [
            {"type": "submit", "node": "n1", "attempt": 1, "fence": 1, "placement": "remote-a",
             "lane": "codex-remote", "status": "submitted", "state": "submitted", "sample_ref": "d1", "timestamp": now - 10},
        ]
        raw_before = "".join(json.dumps(e) + "\n" for e in events)
        ledger_path.write_text(raw_before, encoding="utf-8")
        files_before = sorted(p.name for p in self.state_dir.iterdir())

        with patch("subprocess.run", side_effect=AssertionError("status --accel must not spawn subprocesses")):
            code, rows, err = self._invoke_accel()

        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["findings"], [])
        self.assertNotIn("advisory", rows[0])
        self.assertEqual(err, "")
        self.assertEqual(ledger_path.read_text(encoding="utf-8"), raw_before)
        self.assertEqual(sorted(p.name for p in self.state_dir.iterdir()), files_before)

    def test_status_accel_detects_merge_queue_and_idle_off_host_exits_3(self):
        now = datetime.now(timezone.utc).timestamp()
        self._write_config(
            lanes=[
                {"id": "agy-local", "placement": "local", "status": "live"},
                {"id": "codex-remote", "placement": "remote-a", "status": "live"},
                {"id": "agy-cloud", "placement": "agy_cloud", "status": "stopped"},
            ],
            limits=self._default_limits(cloud_cap=3),
        )
        (self.state_dir / "run-metadata.json").write_text(json.dumps({
            "manifest_node_map": {"t1": "b-1-impl", "t2": "b-2-impl", "t3": "b-3-impl"},
            "node_dependency_edges": {"b-3-impl": ["b-1-impl"]},
        }), encoding="utf-8")
        events = [
            {"type": "submit", "node": "b-1-impl", "attempt": 1, "fence": 1, "placement": "remote-a",
             "lane": "codex-remote", "status": "submitted", "state": "submitted", "sample_ref": "d1", "timestamp": now - 300},
            {"type": "receipt", "node": "b-1-impl", "attempt": 1, "fence": 1, "placement": "remote-a",
             "lane": "codex-remote", "status": "completed", "state": "completed", "exit_code": 0, "sample_ref": "d1", "timestamp": now - 180},
            {"type": "accept", "node": "b-1-impl", "status": "accepted", "sha": "a" * 40, "timestamp": now - 170},
            {"type": "pr_opened", "node": "b-1-impl", "status": "opened", "pr_number": 101, "sha": "a" * 40, "timestamp": now - 160},
            {"type": "accept", "node": "b-2-impl", "status": "accepted", "sha": "b" * 40, "timestamp": now - 150},
            {"type": "pr_opened", "node": "b-2-impl", "status": "opened", "pr_number": 102, "sha": "b" * 40, "timestamp": now - 140},
        ]
        (self.state_dir / "ledger.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")

        code, rows, _ = self._invoke_accel()
        self.assertEqual(code, 3, rows)
        by_signal = {f["signal"]: f for f in rows[0]["findings"]}
        self.assertEqual(by_signal["merge_queue_batchable"]["severity"], "warn")
        self.assertEqual(by_signal["idle_off_host_plane"]["severity"], "warn")
        self.assertEqual(rows[0]["snapshot"]["tasks"]["ready_tasks"], 1)
        self.assertEqual(rows[0]["snapshot"]["tasks"]["ready_roots"], 0)

    def test_status_accel_root_wave_cap_advisory_and_cloud_cap_finding(self):
        now = datetime.now(timezone.utc).timestamp()
        self._write_config(
            lanes=[
                {"id": "agy-local", "placement": "local", "status": "live"},
                {"id": "agy-cloud", "placement": "agy_cloud", "status": "live"},
            ],
            limits=self._default_limits(cloud_cap=4, lane_caps={"agy-cloud": 2}),
        )
        (self.state_dir / "run-metadata.json").write_text(json.dumps({
            "manifest_node_map": {
                "r1": "w-1-impl", "r2": "w-2-impl", "r3": "w-3-impl",
                "r4": "w-4-impl", "r5": "w-5-impl", "c1": "w-6-impl",
            },
            "node_dependency_edges": {"w-6-impl": ["w-1-impl"]},
            "plane_quota": {"agy-cloud": 85},
        }), encoding="utf-8")
        (self.state_dir / "ledger.jsonl").write_text(
            json.dumps({"type": "supervisor_message", "graph": "w", "feature": "r1", "status": "planned", "timestamp": now - 5}) + "\n",
            encoding="utf-8",
        )
        code, rows, err = self._invoke_accel()
        self.assertEqual(code, 3, (rows, err))
        snap_tasks = rows[0]["snapshot"]["tasks"]
        self.assertEqual(snap_tasks["ready_roots"], 5)
        self.assertEqual(snap_tasks["active_cloud_cap"], 2)
        self.assertEqual(snap_tasks["safe_cloud_cap"], 4)
        by_signal = {f["signal"]: f for f in rows[0]["findings"]}
        self.assertEqual(by_signal["cloud_cap_below_ready_roots"]["severity"], "warn")
        self.assertIn("ready_roots=5", rows[0]["advisory"])
        self.assertIn("active_cloud_cap=2", rows[0]["advisory"])
        self.assertIn("ready_roots=5", err)

    def test_status_accel_missing_state_dir_is_not_created(self):
        self._write_config(
            lanes=[{"id": "agy-local", "placement": "local", "status": "live"}],
            limits=self._default_limits(cloud_cap=3),
        )
        missing_sd = self.root / "never-created-state"
        code, rows, err = self._invoke_accel(state_dir=missing_sd)
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0]["findings"], [])
        self.assertFalse(missing_sd.exists())

    def test_status_accel_draft_split_ready_roots_and_no_ledger_reconcile_write(self):
        self._write_config(
            lanes=[
                {"id": "agy-local", "placement": "local", "status": "live"},
                {"id": "agy-cloud", "placement": "agy_cloud", "status": "live"},
            ],
            limits=self._default_limits(cloud_cap=2),
        )
        plan_sha = "1" * 64
        handover_path = self.root / "split-handover.json"
        handover = {
            "item_ref": "split-plan",
            "repo": "org-x/repo-y",
            "acceptance": ["pytest"],
            "handed_at": "2026-12-14T10:00:00Z",
            "kind": "implement",
            "data_level": "normal",
            "risk_tier": "small",
            "source": {"plan_sha256": plan_sha, "approval": "ok"},
            "draft_split": [
                impl_node("root-a", ["src/a.py"], plan_sha=plan_sha),
                impl_node("root-b", ["src/b.py"], plan_sha=plan_sha),
                impl_node("root-c", ["src/c.py"], plan_sha=plan_sha),
                impl_node("child-d", ["src/d.py"], hard_deps=["root-a"], plan_sha=plan_sha),
            ],
        }
        handover_path.write_text(json.dumps(handover), encoding="utf-8")
        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.cfg_dir)}):
            from io import StringIO
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                self.assertEqual(cli.main(["--state-dir", str(self.state_dir), "intake-handover", str(handover_path)]), 0)
                self.assertEqual(cli.main(["--state-dir", str(self.state_dir), "plan", "split-plan"]), 0)

        ledger_path = self.state_dir / "ledger.jsonl"
        before_bytes = ledger_path.read_bytes()
        code, rows, err = self._invoke_accel()
        # Live cloud lane has no quota reading on disk -> accel_probe reports unknown (exit 3),
        # AND ready_roots=3 > active_cloud_cap=2 prints the root-wave cap advisory.
        self.assertEqual(code, 3, (rows, err))
        self.assertEqual(rows[0]["snapshot"]["tasks"]["ready_roots"], 3)
        self.assertEqual(rows[0]["snapshot"]["tasks"]["ready_tasks"], 3)
        self.assertEqual(rows[0]["snapshot"]["tasks"]["active_cloud_cap"], 2)
        self.assertIn("ready_roots=3", rows[0]["advisory"])
        self.assertIn("ready_roots=3", err)
        self.assertEqual(ledger_path.read_bytes(), before_bytes)

    def test_status_accel_ignores_nonpositive_timestamps_and_reports_null_idle_for_inactive_planes(self):
        now = datetime.now(timezone.utc).timestamp()
        self._write_config(
            lanes=[
                {"id": "agy-local", "placement": "local", "status": "live"},
                {"id": "codex-remote", "placement": "remote-a", "status": "live"},
                {"id": "agy-cloud", "placement": "agy_cloud", "status": "live"},
            ],
            limits=self._default_limits(cloud_cap=3),
        )
        (self.state_dir / "run-metadata.json").write_text(json.dumps({
            "manifest_node_map": {"t1": "n-1-impl", "t2": "n-2-impl"},
            "plane_quota": {"agy-cloud": 80},
        }), encoding="utf-8")
        events = [
            {"type": "claim", "node": "n-1-impl", "attempt": 1, "fence": 1, "timestamp": 0.0},
            {"type": "route", "node": "n-1-impl", "placement": "remote-a", "lane": "codex-remote",
             "attempt": 1, "fence": 1, "timestamp": 0.0},
            {"type": "supervisor_message", "graph": "n", "feature": "t1", "status": "planned",
             "timestamp": now - 600},
        ]
        (self.state_dir / "ledger.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in events),
            encoding="utf-8",
        )
        with patch("subprocess.run", side_effect=AssertionError("status --accel must not spawn subprocesses")):
            code, rows, err = self._invoke_accel()
        self.assertEqual(code, 0, (rows, err))
        planes = {p["name"]: p for p in rows[0]["snapshot"]["planes"]}
        self.assertIsNone(planes["codex-remote"]["idle_seconds"])
        self.assertIsNone(planes["agy-cloud"]["idle_seconds"])
        self.assertIsNone(planes["agy-local"]["idle_seconds"])
        self.assertEqual(rows[0]["findings"], [])

    def test_status_accel_cloud_quota_from_readings_snapshot_without_network(self):
        now = datetime.now(timezone.utc).timestamp()
        self._write_config(
            lanes=[
                {"id": "agy-local", "agent": "agy", "account_lane": "agy", "placement": "local", "status": "live"},
                {"id": "agy-cloud", "agent": "agy", "account_lane": "agy", "placement": "agy_cloud", "status": "live"},
                {"id": "claude-cloud", "agent": "claude", "account_lane": "claude", "placement": "claude_cloud", "status": "live"},
            ],
            limits=self._default_limits(cloud_cap=4, lane_caps={"agy-cloud": 2, "claude-cloud": 0}),
        )
        (self.state_dir / "run-metadata.json").write_text(json.dumps({
            "manifest_node_map": {"r1": "w-1-impl", "r2": "w-2-impl", "r3": "w-3-impl"},
            "readings_snapshot": {
                "taken_at": "2026-12-14T10:00:00Z",
                "capacity_fresh": True,
                "accounts": [
                    {
                        "lane": "agy",
                        "account": "acct-a",
                        "family": "google",
                        "group": "Gemini Models",
                        "paid": False,
                        "state": "enough",
                        "windows": {"5h": 82, "7d": 68},
                    },
                    {
                        "lane": "agy",
                        "account": "acct-b",
                        "family": "google",
                        "group": "Gemini Models",
                        "paid": False,
                        "state": "enough",
                        "windows": {"5h": 30, "7d": 25},
                    },
                ],
            },
        }), encoding="utf-8")
        (self.state_dir / "ledger.jsonl").write_text(
            json.dumps({"type": "supervisor_message", "graph": "w", "feature": "r1", "status": "planned", "timestamp": now - 5}) + "\n",
            encoding="utf-8",
        )
        with patch("subprocess.run", side_effect=AssertionError("status --accel must not spawn subprocesses")):
            code, rows, err = self._invoke_accel()
        self.assertEqual(code, 3, (rows, err))
        planes = {p["name"]: p for p in rows[0]["snapshot"]["planes"]}
        self.assertEqual(planes["agy-cloud"]["quota_remaining_pct"], 68.0)
        self.assertIsNone(planes["claude-cloud"]["quota_remaining_pct"])

        # Direct readings_snapshot injection into _build_accel_snapshot also works and prefers fresh snapshot.
        injected = {
            "taken_at": "2026-12-14T10:05:00Z",
            "capacity_fresh": True,
            "accounts": [
                {"lane": "agy", "account": "acct-a", "state": "enough", "windows": {"5h": 91, "7d": 77}},
                {"lane": "claude", "account": "acct-c", "state": "enough", "windows": {"5h": 55, "7d": 55}},
            ],
        }
        snap, _, _ = cli._build_accel_snapshot(
            str(self.state_dir), config_dir=self.cfg_dir, now=now, readings_snapshot=injected,
        )
        by_name = {p["name"]: p for p in snap["planes"]}
        self.assertEqual(by_name["agy-cloud"]["quota_remaining_pct"], 77.0)
        self.assertEqual(by_name["claude-cloud"]["quota_remaining_pct"], 55.0)

        # Stale readings snapshot or balance-only window does not fabricate quota_remaining_pct.
        stale = {
            "taken_at": "2026-12-14T10:05:00Z",
            "capacity_fresh": False,
            "accounts": [
                {"lane": "agy", "account": "acct-a", "state": "enough", "windows": {"5h": 95}},
            ],
        }
        snap_stale, _, _ = cli._build_accel_snapshot(
            str(self.state_dir), config_dir=self.cfg_dir, now=now, readings_snapshot=stale,
        )
        by_name_stale = {p["name"]: p for p in snap_stale["planes"]}
        self.assertIsNone(by_name_stale["agy-cloud"]["quota_remaining_pct"])

        balance_only = {
            "taken_at": "2026-12-14T10:05:00Z",
            "capacity_fresh": True,
            "accounts": [
                {"lane": "agy", "account": "acct-a", "state": "enough", "windows": {"balance": 42.5}},
                {"lane": "claude", "account": "acct-c", "state": "exhausted", "windows": {"5h": 0}},
            ],
        }
        snap_bal, _, _ = cli._build_accel_snapshot(
            str(self.state_dir), config_dir=self.cfg_dir, now=now, readings_snapshot=balance_only,
        )
        by_name_bal = {p["name"]: p for p in snap_bal["planes"]}
        self.assertIsNone(by_name_bal["agy-cloud"]["quota_remaining_pct"])
        self.assertEqual(by_name_bal["claude-cloud"]["quota_remaining_pct"], 0.0)


class RouteReadingsSnapshotPersistTests(CliFlowMixin, unittest.TestCase):
    """route persists its live readings snapshot for status --accel (synthetic data only)."""

    REPO = "example/repo"

    def _snapshot(self):
        snap = self.fresh_snapshot()
        snap["capacity_fresh"] = True
        snap["accounts"].append({
            "lane": "agy", "account": "acct-g1", "family": "google", "group": "google",
            "paid": False, "state": "enough", "windows": {"5h": 88, "7d": 72},
            "cooldown_until": None, "reset_at": None,
        })
        return snap

    def _route(self, snapshot):
        with patch("workro.cli.readings.snapshot", return_value=snapshot) as collect:
            code, rows, err = self.invoke("route", "impl-1")
        collect.assert_called_once()
        return code, rows, err

    def _snapshot_path(self):
        return Path(self.state) / "readings-snapshot.json"

    def test_route_persists_live_snapshot_atomically_with_mode_0600(self):
        self.intake_plan_claim()
        snapshot = self._snapshot()
        code, rows, err = self._route(snapshot)
        self.assertEqual(code, 0, (rows, err))
        self.assertTrue(rows[0]["routed"])
        path = self._snapshot_path()
        self.assertTrue(path.is_file())
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), snapshot)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        leftovers = [p.name for p in Path(self.state).iterdir() if p.name.startswith(".readings-snapshot")]
        self.assertEqual(leftovers, [])

    def test_status_accel_reads_quota_from_snapshot_persisted_by_route(self):
        self.intake_plan_claim()
        self.assertEqual(self._route(self._snapshot())[0], 0)
        lanes_path = self.config_dir / "lanes.json"
        lanes = json.loads(lanes_path.read_text(encoding="utf-8"))
        lanes["lanes"].append({
            "id": "agy-cloud", "agent": "agy", "account_lane": "agy", "placement": "agy_cloud",
            "priority": 5, "key": "direct", "status": "live", "entry": "fixture",
            "submit_point": "fixture", "reject_codes": [17], "probe": "fixture",
        })
        lanes_path.write_text(json.dumps(lanes), encoding="utf-8")
        with patch("subprocess.run", side_effect=AssertionError("status --accel must not spawn subprocesses")):
            code, rows, err = self.invoke("status", "--accel")
        planes = {p["name"]: p for p in rows[0]["snapshot"]["planes"]}
        self.assertEqual(planes["agy-cloud"]["quota_remaining_pct"], 72.0, (code, rows, err))
        signals = " ".join(str(f) for f in rows[0]["findings"])
        self.assertNotIn("missing quota_remaining_pct", signals)

    def test_route_does_not_persist_failed_snapshot_with_reason(self):
        self.intake_plan_claim()
        code, rows, _ = self._route({"reason": "readings_unavailable"})
        self.assertNotEqual(code, 0)
        self.assertFalse(os.path.lexists(self._snapshot_path()))

    def test_snapshot_write_failure_leaves_routing_unaffected(self):
        self.intake_plan_claim()
        # A directory squatting on the destination makes the atomic rename fail.
        self._snapshot_path().mkdir()
        code, rows, err = self._route(self._snapshot())
        self.assertEqual(code, 0, (rows, err))
        self.assertTrue(rows[0]["routed"])
        events = Ledger(self.state).read_events()
        self.assertEqual(events[-1]["type"], "route")
        self.assertEqual(events[-1]["node"], "impl-1")
        self.assertTrue(self._snapshot_path().is_dir())
        leftovers = [p.name for p in Path(self.state).iterdir() if p.name.startswith(".readings-snapshot")]
        self.assertEqual(leftovers, [])


class ReleaseVerifyStoppedTests(CliFlowMixin, unittest.TestCase):
    """Red-first tests for `workro release --verify-stopped` recovery of operator-stopped Orca workers."""

    def _dispatch_local_node(self, node_id: str = "impl-1", *, dispatch_id: str = None, owned_files=None):
        did = dispatch_id or self.DISPATCH_ID
        self.intake_plan_claim(item_ref=node_id, owned_files=owned_files or [f"src/{node_id}.py"])
        rcode, rrows, rerr = self.route_node(node_id)
        self.assertEqual(rcode, 0, (rrows, rerr))
        runner, _ = self.make_runner(dispatch_id=did)
        code, rows, err = self.invoke("dispatch", node_id, "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0]["dispatch_id"], did)
        return did, rrows[0]["decision"]["lane_id"]

    def _add_fallback_lane_and_rating(self):
        lanes_path = self.config_dir / "lanes.json"
        lanes = json.loads(lanes_path.read_text(encoding="utf-8"))
        lanes["lanes"].append({
            "id": "codex-local-fallback", "agent": "codex", "account_lane": "codex",
            "placement": "local", "priority": 2, "key": "direct", "status": "live",
            "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked",
            "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture probe", "source": "plan §7",
        })
        lanes_path.write_text(json.dumps(lanes), encoding="utf-8")

    def test_release_verify_stopped_dead_or_stopped_worker_succeeds_and_reroutes_only_that_node(self):
        from workro import dispatch as workro_dispatch
        from workro.host_reservations import counts

        cases = (
            ("stopped", {"ok": True, "result": {
                "dispatchId": self.DISPATCH_ID, "state": "stopped", "stage": "process_stopped",
                "liveness": "exited", "terminalState": "released", "waitingOnHuman": "unknown",
            }}),
            ("dead", {"ok": True, "result": {"dispatchId": self.DISPATCH_ID, "state": "dead"}}),
            ("liveness_exited", {"ok": True, "result": {"dispatchId": self.DISPATCH_ID, "liveness": "exited"}}),
        )
        for label, show_doc in cases:
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                self._add_fallback_lane_and_rating()
                did1, lane1 = self._dispatch_local_node("impl-1", dispatch_id=self.DISPATCH_ID, owned_files=["src/app.py"])
                did2, _ = self._dispatch_local_node("impl-2", dispatch_id="ctx_synth_0002", owned_files=["src/other.py"])
                self.assertEqual(counts("local", config_dir=self.config_dir), {"local": {"local": 2}})

                show_calls = []
                clean = CleanOrcaStop()

                def show_runner(argv, **kwargs):
                    show_calls.append(list(argv))
                    return clean.reply(argv) or exec_local.CommandResult(0, json.dumps(show_doc), "")

                code, rows, err = self.invoke(
                    "release", "impl-1", "--reason", "operator stopped worker", "--verify-stopped", runner=show_runner,
                )
                self.assertEqual(code, 0, (rows, err))
                self.assertTrue(rows[0]["released"])
                self.assertEqual(rows[0]["node"], "impl-1")
                self.assertEqual(rows[0]["reason"], "operator_stopped")
                self.assertEqual(
                    show_calls,
                    [["orca", "orchestration", "worker-show", "--environment", "local", "--dispatch", did1, "--json"],
                     *clean_stop_calls("orca", did1, "local", end_task=False)],
                )

                events = Ledger(self.state).read_events()
                impl1_receipts = [ev for ev in events if ev.get("node") == "impl-1" and ev.get("type") == "receipt"]
                impl1_releases = [ev for ev in events if ev.get("node") == "impl-1" and ev.get("type") == "release"]
                impl1_wrels = [ev for ev in events if ev.get("node") == "impl-1" and ev.get("type") == "worker_release"]
                self.assertEqual(len(impl1_receipts), 1)
                rec = impl1_receipts[0]
                self.assertEqual((rec["state"], rec["status"], rec["reason"], rec["exit_code"], rec["sample_ref"]),
                                 ("failed", "failed", "operator_stopped", 1, did1))
                self.assertEqual((rec["attempt"], rec["fence"]), (1, 1))
                self.assertEqual(len(impl1_releases), 1)
                self.assertEqual((impl1_releases[0]["status"], impl1_releases[0]["reason"], impl1_releases[0]["attempt"], impl1_releases[0]["fence"]),
                                 ("attempt_failed", "operator stopped worker", 1, 1))
                self.assertFalse(any(ev.get("status") == "released" for ev in impl1_releases))
                self.assertEqual(len(impl1_wrels), 1)
                self.assertEqual((impl1_wrels[0]["status"], impl1_wrels[0]["sample_ref"]), ("stopped_and_released", did1))

                # Slot for impl-1 is freed while impl-2 remains live and untouched.
                self.assertEqual(counts("local", config_dir=self.config_dir), {"local": {"local": 1}})
                self.assertEqual([ev for ev in events if ev.get("node") == "impl-2" and ev.get("type") in ("receipt", "release")], [])
                self.assertEqual(workro_dispatch.count_inflight_dispatches(events), 1)

                # Idempotent re-run must not mark impl-1 permanently `status="released"`.
                before_repeat = self.ledger_bytes()
                rep_code, rep_rows, _ = self.invoke(
                    "release", "impl-1", "--reason", "operator stopped worker", "--verify-stopped", runner=show_runner,
                )
                self.assertEqual((rep_code, rep_rows[0]["released"], self.ledger_bytes()), (0, True, before_repeat))

                # Only impl-1 becomes claimable and re-routes to the fallback lane; impl-2 stays untouched.
                next_code, next_rows, _ = self.invoke("next")
                self.assertEqual((next_code, next_rows[0]["claimable"], next_rows[0]["node"], next_rows[0]["attempt"]),
                                 (0, True, "impl-1", 2))
                route_code, route_rows, route_err = self.route_node("impl-1")
                self.assertEqual(route_code, 0, (route_rows, route_err))
                self.assertEqual(route_rows[0]["decision"]["placement"], "local")
                lane2 = route_rows[0]["decision"]["lane_id"]
                self.assertNotEqual(lane2, lane1)
                self.assertIn(lane2, {"local_orca_worker", "codex-local-fallback"})
                # Re-dispatching attempt 2 succeeds cleanly without leftover slot or ledger conflicts.
                retry_runner, _ = self.make_runner(dispatch_id="ctx_synth_retry2")
                disp2_code, disp2_rows, disp2_err = self.invoke(
                    "dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=retry_runner,
                )
                self.assertEqual(disp2_code, 0, (disp2_rows, disp2_err))
                self.assertEqual(disp2_rows[0]["dispatch_id"], "ctx_synth_retry2")
                # Attempting to release impl-2 without --verify-stopped still refuses with submission_live.
                self.assertEqual(self.invoke("release", "impl-2", "--reason", "check")[1][0]["reason"], "submission_live")
                self.assertTrue(any(ev.get("sample_ref") == did2 for ev in events if ev.get("node") == "impl-2"))

    def test_release_verify_stopped_live_worker_fails_closed(self):
        live_payloads = (
            ("running", {"ok": True, "result": {"dispatchId": self.DISPATCH_ID, "state": "running", "liveness": "live"}}),
            ("working", {"ok": True, "result": {"dispatchId": self.DISPATCH_ID, "state": "working"}}),
            ("contradictory_liveness", {"ok": True, "result": {"dispatchId": self.DISPATCH_ID, "state": "stopped", "liveness": "live"}}),
            ("succeeded_exited", {"ok": True, "result": {"dispatchId": self.DISPATCH_ID, "state": "succeeded", "liveness": "exited"}}),
            ("waiting_on_human", {"ok": True, "result": {"dispatchId": self.DISPATCH_ID, "state": "stopped", "waitingOnHuman": True}}),
        )
        self._dispatch_local_node("impl-1")
        before = self.ledger_bytes()
        for label, payload in live_payloads:
            with self.subTest(case=label):
                runner = lambda argv, payload=payload, **kw: exec_local.CommandResult(0, json.dumps(payload), "")
                code, rows, _ = self.invoke(
                    "release", "impl-1", "--reason", "operator stopped worker", "--verify-stopped", runner=runner,
                )
                self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
                self.assertEqual(self.ledger_bytes(), before)

    def test_release_verify_stopped_unreadable_status_fails_closed(self):
        self._dispatch_local_node("impl-1")
        before = self.ledger_bytes()

        def _raise_os(argv, **kw):
            raise OSError("orca unavailable")

        def _raise_timeout(argv, **kw):
            raise subprocess.TimeoutExpired(cmd=argv, timeout=5)

        unreadable_cases = (
            ("nonzero_exit", lambda argv, **kw: exec_local.CommandResult(1, "", "daemon down")),
            ("invalid_json", lambda argv, **kw: exec_local.CommandResult(0, "{not-json", "")),
            ("ok_false", lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": False, "error": {"code": "not_found"}}), "")),
            ("wrong_dispatch_id", lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_other_9999", "state": "stopped"}}), "")),
            ("server_record_stage", lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": self.DISPATCH_ID, "state": "stopped", "stage": "server_record"}}), "")),
            ("missing_state_and_liveness", lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": self.DISPATCH_ID}}), "")),
            ("os_error", _raise_os),
            ("timeout", _raise_timeout),
        )
        for label, runner in unreadable_cases:
            with self.subTest(case=label):
                code, rows, _ = self.invoke(
                    "release", "impl-1", "--reason", "operator stopped worker", "--verify-stopped", runner=runner,
                )
                self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
                self.assertEqual(self.ledger_bytes(), before)

    def test_release_without_verify_stopped_flag_is_unchanged(self):
        self._dispatch_local_node("impl-1")
        before = self.ledger_bytes()
        called = []

        def forbid_runner(argv, **kw):
            called.append(argv)
            return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": self.DISPATCH_ID, "state": "stopped"}}), "")

        code, rows, _ = self.invoke("release", "impl-1", "--reason", "operator stopped worker", runner=forbid_runner)
        self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(called, [])

    def test_release_verify_stopped_remote_orca_and_non_orca_refusal(self):
        from workro import scheduler as workro_scheduler

        self.intake_plan_claim(item_ref="remote-1", owned_files=["src/app.py"])
        local_exec_path = self.config_dir / "local-exec.json"
        local_exec = json.loads(local_exec_path.read_text(encoding="utf-8"))
        local_exec["orca"] = {
            "enabled": True, "command": "orca", "environment": "remote-a-env",
            "repo_selector": "name:synth-repo", "agents": ["codex"],
            "worker_identity": {"name": "Workro", "email": "workro@localhost"},
        }
        local_exec_path.write_text(json.dumps(local_exec), encoding="utf-8")
        did = "ctx_remstop1"
        Ledger(self.state).append({
            "type": "submit", "status": "submitted", "state": "submitted",
            "node": "remote-1", "graph": "remote-1", "feature": "remote-1", "node_type": "implement",
            "placement": "remote-a", "lane": "codex-remote", "agent": "codex", "model": "gpt-5.4",
            "effort": "high", "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1,
            "sample_ref": did, "branch": "workro/remote-1", "repo": self.REPO, "sha": self.base_sha,
            "reason": "orca_env:remote-a-env", "timestamp": 1700000000.0,
        })
        show_calls = []
        clean = CleanOrcaStop()

        def remote_runner(argv, **kw):
            show_calls.append(list(argv))
            return clean.reply(argv) or exec_local.CommandResult(0, json.dumps({"ok": True, "result": {
                "dispatchId": did, "state": "stopped", "liveness": "exited", "waitingOnHuman": "unknown",
            }}), "")

        code, rows, err = self.invoke("release", "remote-1", "--reason", "stopped remote", "--verify-stopped", runner=remote_runner)
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(show_calls, [["orca", "orchestration", "worker-show", "--environment", "remote-a-env", "--dispatch", did, "--json"],
                                      *clean_stop_calls("orca", did, "remote-a-env", end_task=False)])
        events = Ledger(self.state).read_events()
        sub_ev = next(ev for ev in events if ev.get("type") == "submit" and ev.get("node") == "remote-1")
        post_sub = [ev for ev in events[events.index(sub_ev) + 1:] if ev.get("node") == "remote-1"]
        rec_ev = next(ev for ev in post_sub if ev.get("type") == "receipt")
        self.assertFalse(workro_scheduler.is_unconfirmed_writer_receipt(rec_ev, sub_ev, following_events=post_sub))
        self.assertEqual(self.invoke("next")[1][0]["node"], "remote-1")

        # Non-Orca placement (vm_pro) must fail closed without invoking Orca.
        self.intake_plan_claim(item_ref="vm-1", owned_files=["src/other.py"])
        Ledger(self.state).append({
            "type": "submit", "status": "submitted", "state": "submitted",
            "node": "vm-1", "graph": "vm-1", "feature": "vm-1", "node_type": "implement",
            "placement": "vm_pro", "lane": "instabox-vm", "agent": "codex", "model": "gpt-5.4",
            "effort": "high", "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 3,
            "sample_ref": "ctx_vm1", "timestamp": 1700000001.0,
        })
        before_vm = self.ledger_bytes()
        vm_calls = []
        code_vm, rows_vm, _ = self.invoke(
            "release", "vm-1", "--reason", "stopped", "--verify-stopped",
            runner=lambda argv, **kw: (vm_calls.append(argv), exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_vm1", "state": "stopped"}}), ""))[1],
        )
        self.assertEqual((code_vm, rows_vm[0], self.ledger_bytes(), vm_calls),
                         (1, {"released": False, "reason": "submission_live"}, before_vm, []))

    def test_go_cli_flags_and_risk_default(self):
        p = cli._build_parser()
        self.assertEqual(p.parse_args(["go", "ship it", "--repo", "huhuhulululu/Workro"]).risk, "normal")
        self.assertEqual(p.parse_args(["go", "--resume", "abc123"]).resume, "abc123")
        for bad in (["go", "x", "--repo", "a/b", "--no-rework"], ["go", "x", "--repo", "a/b", "--reply-file", "f"],
                    ["go", "--resume", "r1", "--repo", "a/b"], ["go", "only-req"]):
            self.assertEqual(self.invoke(*bad)[0], 2, bad)


if __name__ == "__main__":
    unittest.main()
