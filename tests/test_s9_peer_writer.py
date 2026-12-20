"""Writer-family exclusion through workro route and the rework driver."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
import hashlib
import io
import json
import shutil
import sys
import unittest
from unittest.mock import patch

from tests._helpers_cli_run import policy_docs
from tests._helpers_route import make_account, make_lane, make_rating
from tests.cli_harness import CliFlowMixin
from tests import test_s9_rework_writer_fallback as prior_rework
from tests.test_workro_run import REPO_ROOT, SRC_DIR, _WorkroRunRealEndToEndBase, _write_exec
from workro import cli, ledger, readings, route

CLAUDE = "claude-fable-5-2"
GEMINI = "gemini-4-neon"
REJECTED = {"family": "anthropic", "model": CLAUDE, "effort": "xhigh"}
PEER = {"family": "google", "model": GEMINI, "effort": "high"}


def read_json(path):
    return json.loads(path.read_text())


def write_json(path, doc):
    path.write_text(json.dumps(doc))


class ExcludeWriterFamilyTests(CliFlowMixin, unittest.TestCase):
    NOW = "2026-12-09T12:00:00+00:00"

    def configure(self, peer_placement="local", *, only_rejected=False, data_level="normal"):
        lanes = [make_lane("writer", agent="agy")]
        ratings = [make_rating("writer", agent="agy", group="anthropic", source="owner line",
                               family="anthropic", model=CLAUDE, effort="xhigh")]
        snap = self.fresh_snapshot()
        snap["taken_at"] = snap["remote_load"]["taken_at"] = self.NOW
        snap["accounts"] = [make_account("fixture-a", lane="agy", group="anthropic", family="anthropic")]
        groups = {"anthropic": ["anthropic"]}
        members = {"anthropic": ["fixture-a"]}
        if not only_rejected:
            if peer_placement != "local":
                lanes.append(make_lane("peer", agent="agy", placement=peer_placement, account_lane="gemini"))
            ratings.append(make_rating("peer", agent="agy", group="google", source="owner line",
                                       family="google", model=GEMINI, priority=1))
            account_lane = "agy" if peer_placement == "local" else "gemini"
            snap["accounts"].append(make_account("fixture-b", lane=account_lane, group="google", family="google"))
            groups["google"], members["google"] = ["google"], ["fixture-b"]
        self.write_operator_configs(routing={"ratings": ratings, "groups": groups, "group_members": members},
                                    lanes={"lanes": lanes, "stages": [{"name": "build", "placement_constraint": "any"}]})
        limits = read_json(self.config_dir / "limits.json")
        limits.pop(readings.PLACEMENT_EXEC_HOST_KEY, None)
        write_json(self.config_dir / "limits.json", limits)
        legacy, repo_policy = policy_docs(self.REPO)
        write_json(self.config_dir / "legacy-policy.json", legacy)
        write_json(self.config_dir / "config.json", {"legacy_repo_policy_path": "legacy-policy.json"})
        write_json(self.config_dir / "repo-policy.json", repo_policy)
        handover = {"item_ref": "impl-1", "repo": self.REPO, "acceptance": ["checks pass"], "data_level": data_level,
                    "risk_tier": "small", "handed_at": self.NOW, "kind": "implement", "owned_files": ["src/app.py"],
                    "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "base_sha": self.base_sha}
        write_json(self.handover_file, handover)
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", "impl-1")[0], 0)
        self.assertTrue(self.invoke("next")[1][0]["claimable"])
        return snap

    def route_command(self, snap, *extra):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch.object(readings, "snapshot", return_value=snap), \
                patch.object(cli, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat(self.NOW)
            try:
                code = cli.main(["--state-dir", self.state, "route", "impl-1", *extra])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_p1_excludes_ratings_on_the_same_lane(self):
        snap = self.configure()
        code, body, err = self.route_command(snap, "--exclude-writer-family", "anthropic")
        self.assertEqual(code, 0, err)
        decision = json.loads(body)["decision"]
        self.assertEqual((decision["lane_id"], decision["family"], decision["model"]), ("writer", "google", GEMINI))
        self.assertIn({"cand": f"writer/{CLAUDE}", "reason": "excluded_writer_family"}, decision["excluded"])
        code, body, err = self.route_command(snap, "--exclude-writer-family", "anthropic",
                                             "--exclude-writer-family", "google")
        self.assertEqual((code, json.loads(body)["reason"]), (1, "no_legal_candidate"), err)

    def test_p1_no_flag_matches_baseline_stdout_byte_for_byte(self):
        snap = self.configure()
        for flags, code, expected in (
            ((), 0, "67dac44ccd2ba1bee48bdad61c99a3dbbba17ebc6d11da367bb49586f6c87057"),
            (("--placement", "lane:writer"), 0, "67dac44ccd2ba1bee48bdad61c99a3dbbba17ebc6d11da367bb49586f6c87057"),
            (("--placement", "lane:absent"), 1, "361acf1cec495e1130cc9268e8a69d77f0e0b1aca8bb651871aa6eeee281db5b"),
        ):
            with self.subTest(flags=flags):
                rc, body, err = self.route_command(snap, *flags)
                self.assertEqual(rc, code, err)
                self.assertEqual(hashlib.sha256(body.encode()).hexdigest(), expected)

    def test_p2_all_ratings_excluded(self):
        snap = self.configure(only_rejected=True)
        code, body, err = self.route_command(snap, "--exclude-writer-family", "anthropic")
        self.assertEqual(code, 1, err)
        self.assertEqual(json.loads(body), {"routed": False, "reason": "no_legal_candidate", "excluded": [
            {"cand": f"writer/{CLAUDE}", "reason": "excluded_writer_family"},
        ]})

    def test_p8_local_only_peer_does_not_route_off_machine(self):
        placement_hosts, valid = readings.parse_placement_exec_hosts({})
        self.assertTrue(valid)
        self.assertTrue(placement_hosts)
        for placement in placement_hosts:
            with self.subTest(placement=placement):
                self.tearDown()
                self.setUp()
                snap = self.configure(placement, data_level="local_only")
                code, body, err = self.route_command(snap, "--exclude-writer-family", "anthropic")
                self.assertEqual(code, 1, err)
                result = json.loads(body)
                self.assertEqual(result["reason"], "no_legal_candidate")
                self.assertIsNone(result.get("decision"))
                self.assertIn({"cand": f"writer/{CLAUDE}", "reason": "excluded_writer_family"}, result["excluded"])
                self.assertFalse(any(item["cand"].startswith("peer/") for item in result["excluded"]))


class PeerReworkTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    WRITER = prior_rework.ReworkWriterFallbackTests.WRITER
    REWRITE = prior_rework.ReworkWriterFallbackTests.REWRITE
    _configure_rework = prior_rework.ReworkWriterFallbackTests._configure_rework
    _run_rework = prior_rework.ReworkWriterFallbackTests._run_rework
    _writer_events = prior_rework.ReworkWriterFallbackTests._writer_events

    def install_cli_logger(self, *, cap_once=False):
        self.cli_log = self.tmp / "route-calls.jsonl"
        _write_exec(self.driver.with_name("workro"), f'''#!{sys.executable}
import json, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
marker = Path({str(self.tmp / "cap-applied")!r})
cap_once = {cap_once!r} and "--exclude-writer-family" in args and not marker.exists()
if cap_once:
    limits = Path({str(self.cfg_dir / "limits.json")!r})
    original = limits.read_text()
    capped = json.loads(original)
    capped[{route.LANE_INFLIGHT_CAP_KEY!r}] = {{"value": {{{self.WRITER.split(':')[1]!r}: 0}}}}
    limits.write_text(json.dumps(capped))
try:
    process = subprocess.run([sys.executable, "-B", "-m", "workro", *args], capture_output=True)
finally:
    if cap_once:
        limits.write_text(original)
        marker.touch()
if args[2] == "route":
    with Path({str(self.cli_log)!r}).open("a") as log:
        log.write(json.dumps({{"args": args[2:], "body": process.stdout.decode()}}) + "\\n")
sys.stdout.buffer.write(process.stdout)
sys.stderr.buffer.write(process.stderr)
raise SystemExit(process.returncode)
''')

    def setUp(self):
        super().setUp()
        self.install_cli_logger()

    def route_calls(self, node):
        return [call for line in self.cli_log.read_text().splitlines()
                if (call := json.loads(line))["args"][1] == node]

    def configure_peer(self, *, same_lane=False, high_risk=False, reviewer_shortage=False):
        self._configure_rework(blocks=1)
        routing_path = self.cfg_dir / "routing.json"
        routing = read_json(routing_path)
        codex, google, claude = routing["ratings"]
        rejected = dict(claude, id="impl-anthropic", task_type="implement", agent="agy", priority=0,
                        effort="xhigh", source=f"catalog/model-info.json#{CLAUDE}/xhigh")
        lanes_path = self.cfg_dir / "lanes.json"
        lanes = read_json(lanes_path)
        spare = next(lane for lane in lanes["lanes"] if lane["id"] == self.REWRITE.split(":")[1])
        ratings = [rejected, google, claude]
        if same_lane:
            rejected["group"] = google["group"]
            routing["groups"][google["group"]].append("anthropic")
            readings_path = self.cfg_dir / "readings-map.json"
            reading_map = read_json(readings_path)
            reading_map["lanes"]["agy"]["model_families"] = {CLAUDE: "anthropic", GEMINI: "google"}
            write_json(readings_path, reading_map)
        else:
            spare.update(agent="agy", account_lane="claude", id="rejected-writer")
        audit = next(lane for lane in lanes["lanes"] if lane["agent"] == "claude" and lane["status"] == "live")
        ratings.append(dict(google, task_type="review", id="rev-google", priority=0))
        lanes["lanes"].append(dict(audit, id="local-google", agent="agy", orca_agent="antigravity",
                                   account_lane="agy", priority=2))
        ratings.append(dict(claude, task_type="review", id="rev-grok", agent="grok", group="xai",
                            family="xai", model="grok-4.7", source="catalog/model-info.json#grok-4.7/high", priority=3))
        routing["groups"]["xai"], routing["group_members"]["xai"] = ["xai"], ["acct-b1"]
        lanes["lanes"].append(dict(audit, id="grok-audit", agent="grok", account_lane="grok", priority=3))
        with self.cap_script.open("a") as capacity:
            capacity.write("printf 'grok     acct-b1   7 days 85%%                 可用     -                 实测/grok\\n'\n")
        if high_risk:
            ratings.append(dict(codex, task_type="review", id="rev-openai", priority=1))
            lanes["lanes"].append(dict(audit, id="local-openai", agent="codex", account_lane="codex"))
            if not reviewer_shortage:
                (self.tmp / "src").unlink()
                shutil.copytree(SRC_DIR, self.tmp / "src", ignore=shutil.ignore_patterns("__pycache__"))
                (self.tmp / "scripts").symlink_to(REPO_ROOT / "scripts", target_is_directory=True)
                catalog = read_json(REPO_ROOT / "catalog/model-info.json")
                catalog.append(dict(family="cursor", model="composer-synthetic", effort="high", tier="L", best_for=["review"]))
                (self.tmp / "catalog").mkdir(exist_ok=True)
                write_json(self.tmp / "catalog/model-info.json", catalog)
                ratings.append(dict(claude, task_type="review", id="rev-independent", agent="cursor", group="cursor",
                                    family="cursor", model="composer-synthetic", source="owner line", priority=4))
                routing["groups"]["cursor"], routing["group_members"]["cursor"] = ["cursor"], ["synthetic"]
                lanes["lanes"].append(dict(audit, id="independent", agent="cursor", account_lane="cursor", priority=4))
                with self.cap_script.open("a") as capacity:
                    capacity.write("printf 'cursor   synthetic   Cursor Models 85%%                 可用     -                 实测/cursor\\n'\n")
        if reviewer_shortage:
            ratings.remove(claude)
        routing["ratings"] = ratings
        write_json(routing_path, routing)
        write_json(lanes_path, lanes)
        if high_risk:
            doc = read_json(self.orca_state)
            reject = doc["decisions"][0]
            doc.update(decisions=[reject] * 3 + ["approve"] * 3)
            write_json(self.orca_state, doc)

    def test_p3_peer_dispatched_and_recorded(self):
        self.configure_peer()
        proc = self._run_rework()
        self.assertEqual([row["family"] for row in self._writer_events("submit")[:2]], ["anthropic", "google"])
        submit = self._writer_events("submit")[-1]
        self.assertEqual((submit["attempt"], submit["family"], submit["model"]), (2, "google", GEMINI), proc.stderr)
        row = self._writer_events("route")[-1]
        self.assertEqual((row["step"], row["rejected_writer"], row["chosen_writer"]), ("peer", REJECTED, PEER))
        self.assertNotEqual(row["lane"], self._writer_events("route")[0]["lane"])
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_p4_same_lane_other_family(self):
        self.configure_peer(same_lane=True)
        proc = self._run_rework(self.WRITER)
        rows = self._writer_events("submit")
        self.assertEqual([row["family"] for row in rows], ["anthropic", "google"], proc.stderr)
        self.assertEqual({row["lane"] for row in rows}, {self.WRITER.split(":")[1]})
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_p4_waits_for_capacity_on_shared_lane(self):
        self.configure_peer(same_lane=True)
        self.install_cli_logger(cap_once=True)
        proc = self._run_rework(self.WRITER)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = [call for call in self.route_calls("r-impl") if "--exclude-writer-family" in call["args"]]
        self.assertEqual(len(calls), 2)
        first, second = (json.loads(call["body"]) for call in calls)
        self.assertEqual(first["reason"], "no_legal_candidate")
        self.assertIn("lane_inflight_cap", {item["reason"] for item in first["excluded"]})
        self.assertEqual(second["decision"]["family"], "google")
        self.assertEqual([row["family"] for row in self._writer_events("submit")], ["anthropic", "google"])

    def test_p5_both_writer_refusals_are_reported(self):
        self._configure_rework()
        proc = self._run_rework(self.WRITER)
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn(f"--implement-placement {self.WRITER!r} conflicts with the stronger rewrite", proc.stderr)
        self.assertIn("no peer writer available: no_legal_candidate", proc.stderr)
        self.assertEqual([row["attempt"] for row in self._writer_events("submit")], [1])

    def test_p6_routable_codex_keeps_existing_rewrite(self):
        self._configure_rework(blocks=1)
        proc = self._run_rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        routes = self._writer_events("route")
        self.assertEqual([(row["attempt"], row["agent"], row["family"]) for row in routes],
                         [(1, "agy", "google"), (2, "codex", "openai")])
        self.assertEqual([call["args"][2:] for call in self.route_calls("r-impl")], [[], ["--codex-rewrite"]])
        self.assertFalse(any(row.get("step") == "peer" for row in routes))

    def test_p7_blind_review_seats_exclude_peer_writer_family(self):
        self.configure_peer(high_risk=True)
        proc = self._run_rework(None, "--risk", "high")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        history = ledger.Ledger(str(self.state_dir)).read_events()
        third = [event for event in history if event["node"].startswith("r-rev-attempt-2-")]
        self.assertEqual({event["family"] for event in third if event["type"] == "graph_accepted"}, {"google"})
        self.assertEqual({event["family"] for event in third if event["type"] == "submit"}, {"cursor", "openai", "xai"})
        for row in (event for event in third if event["type"] == "route"):
            self.assertTrue(any(item["reason"] == "writer_family" and GEMINI in item["cand"]
                                for item in row["excluded"]), row["node"])
            self.assertTrue(any(item["reason"] == "writer_family" and CLAUDE in item["cand"]
                                for item in row["excluded"]), row["node"])
        accepted = next(event for event in history if event.get("reason") == "remote_accept_ok")
        self.assertEqual(accepted["review_families"], ["cursor", "openai", "xai"])

    def test_p7_peer_round_refuses_review_when_writer_family_is_needed(self):
        self.configure_peer(high_risk=True, reviewer_shortage=True)
        proc = self._run_rework(None, "--risk", "high")
        self.assertEqual([row["family"] for row in self._writer_events("submit")], ["anthropic", "google"], proc.stderr)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("missing_security_review", proc.stderr)
        state = read_json(self.state_dir / "runs" / "r" / "review-state.json")
        self.assertNotEqual(state.get("status"), "needs_human")
        history = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertFalse(any(event["type"] == "submit" and event["node"] == "r-rev-attempt-2-security"
                             for event in history))
        self.assertFalse(any(event["type"] == "submit" and event["node"].startswith("r-rev-attempt-2-")
                             and event.get("family") in {"anthropic", "google"} for event in history))
        self.assertFalse(any(event["type"] in ("accept", "pr_opened") for event in history))

    def test_p9_removing_pin_resumes_same_round(self):
        self._configure_rework(blocks=1)
        stopped = self._run_rework(self.WRITER)
        self.assertEqual(stopped.returncode, 20, stopped.stderr)
        resumed = self._run_rework()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual([row["attempt"] for row in self._writer_events("submit")], [1, 2])
        self.assertEqual(self._writer_events("route")[-1]["agent"], "codex")
        reroute = next(row for row in self._writer_events("route") if row["reason"] == "implement_placement_changed")
        self.assertEqual((reroute["review_round"], reroute["previous_placement"], reroute["new_placement"]),
                         (2, self.WRITER, "(unset)"))
