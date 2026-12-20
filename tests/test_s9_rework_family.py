"""Round-two rework moves to a writer of another family after the first evidence-backed rejection."""
import json
import shutil
import sys
import unittest

from tests import test_s9_peer_writer as peer
from tests import test_s9_rework_writer_fallback as prior_rework
from tests.test_workro_run import REPO_ROOT, SRC_DIR, _WorkroRunRealEndToEndBase, _write_exec
from workro import ledger

CLAUDE = peer.CLAUDE
GEMINI = peer.GEMINI
GROK = "grok-4.7"
EXCLUDE = "--exclude-writer-family"
LANE_CAP_KEY = "max_inflight_dispatches_by_lane"


def read_json(path):
    return json.loads(path.read_text())


def write_json(path, doc):
    path.write_text(json.dumps(doc))


class ReworkFamilyTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    WRITER = prior_rework.ReworkWriterFallbackTests.WRITER
    REWRITE = prior_rework.ReworkWriterFallbackTests.REWRITE
    _configure_rework = prior_rework.ReworkWriterFallbackTests._configure_rework
    _run_rework = prior_rework.ReworkWriterFallbackTests._run_rework
    _writer_events = prior_rework.ReworkWriterFallbackTests._writer_events
    route_calls = peer.PeerReworkTests.route_calls

    def setUp(self):
        super().setUp()
        self.install_route_logger()

    def install_route_logger(self):
        """Log every route call; peer routes may see a synthetic routing patch (see patch_peer_ratings)."""
        self.cli_log = self.tmp / "route-calls.jsonl"
        self.peer_patch = self.tmp / "peer-rating-patch.json"
        self.peer_caps = self.tmp / "peer-lane-caps.json"
        self.rewrite_tier_config = self.tmp / "rewrite-tier-config.json"
        _write_exec(self.driver.with_name("workro"), f'''#!{sys.executable}
import json, subprocess, sys
from pathlib import Path
from workro import ledger

args = sys.argv[1:]
patch_path = Path({str(self.peer_patch)!r})
caps_path = Path({str(self.peer_caps)!r})
routing = Path({str(self.cfg_dir / "routing.json")!r})
limits = Path({str(self.cfg_dir / "limits.json")!r})
rewrite_tier = Path({str(self.rewrite_tier_config)!r})
peer_route = {EXCLUDE!r} in args and len(args) > 2 and args[2] == "route"
if args[2:4] == ["route", "r-impl"] and (peer_route or "--codex-rewrite" in args) and rewrite_tier.exists():
    change = json.loads(rewrite_tier.read_text())
    doc = json.loads(routing.read_text())
    doc.pop("state_machine_paths", None)
    if change["paths"]:
        doc["state_machine_paths"] = change["paths"]
    routing.write_text(json.dumps(doc))
    if change["legacy"]:
        history = ledger.Ledger(args[1])
        with history.exclusive_lock():
            events = history.read_events()
            for event in events:
                if event["type"] == "route" and event["node"] == "r-impl":
                    event.pop("state", None)
            Path(history.path).write_text("".join(json.dumps(event) + "\\n" for event in events))
    rewrite_tier.unlink()
patched = {EXCLUDE!r} in args and patch_path.exists()
capped = None
if peer_route and caps_path.exists():
    caps = json.loads(caps_path.read_text())
    if caps["remaining"] > 0:
        caps["remaining"] -= 1
        caps_path.write_text(json.dumps(caps))
        capped = limits.read_text() if limits.exists() else ""
        doc = json.loads(capped) if capped else {{}}
        doc[{LANE_CAP_KEY!r}] = {{"value": {{lane: 0 for lane in caps["lanes"]}}}}
        limits.write_text(json.dumps(doc))
if patched:
    original = routing.read_text()
    doc = json.loads(original)
    updates = json.loads(patch_path.read_text())
    for rating in doc["ratings"]:
        rating.update(updates.get(rating.get("id"), {{}}))
    routing.write_text(json.dumps(doc))
try:
    process = subprocess.run([sys.executable, "-B", "-m", "workro", *args], capture_output=True)
finally:
    if patched:
        routing.write_text(original)
    if capped:
        limits.write_text(capped)
    elif capped is not None:
        limits.unlink()
if args[2] == "route":
    with Path({str(self.cli_log)!r}).open("a") as log:
        log.write(json.dumps({{"args": args[2:], "body": process.stdout.decode()}}) + "\\n")
sys.stdout.buffer.write(process.stdout)
sys.stderr.buffer.write(process.stderr)
raise SystemExit(process.returncode)
''')

    def patch_peer_ratings(self, updates):
        write_json(self.peer_patch, updates)

    def configure_family(self, *, writer="anthropic", codex=False, google=True, xai_below=False, xai_weekly=85,
                         decisions=("block", "approve")):
        """Synthetic writers: the round-1 writer, optional codex, google peer and below-tier xai lanes."""
        self._configure_rework(blocks=1)
        routing_path, lanes_path = self.cfg_dir / "routing.json", self.cfg_dir / "lanes.json"
        routing, lanes = read_json(routing_path), read_json(lanes_path)
        codex_rating, google_rating, claude_review = routing["ratings"]
        codex_lane = next(lane for lane in lanes["lanes"] if lane["id"] == self.REWRITE.split(":")[1])
        audit = next(lane for lane in lanes["lanes"] if lane["agent"] == "claude" and lane["status"] == "live")
        ratings = [claude_review, dict(google_rating, task_type="review", id="rev-google", priority=0)]
        lanes["lanes"].append(dict(audit, id="local-google", agent="agy", orca_agent="antigravity",
                                   account_lane="agy", priority=2))
        if (self.tmp / "src").is_symlink():
            (self.tmp / "src").unlink()
            shutil.copytree(SRC_DIR, self.tmp / "src", ignore=shutil.ignore_patterns("__pycache__"))
        if not (self.tmp / "scripts").exists():
            (self.tmp / "scripts").symlink_to(REPO_ROOT / "scripts", target_is_directory=True)
        catalog = read_json(REPO_ROOT / "catalog/model-info.json")
        catalog.append(dict(family="cursor", model="composer-synthetic", effort="high", tier="L", best_for=["review"]))
        (self.tmp / "catalog").mkdir(exist_ok=True)
        write_json(self.tmp / "catalog/model-info.json", catalog)
        ratings.append(dict(claude_review, task_type="review", id="rev-independent", agent="cursor", group="cursor",
                            family="cursor", model="composer-synthetic", source="owner line", priority=5))
        routing["groups"]["cursor"], routing["group_members"]["cursor"] = ["cursor"], ["synthetic"]
        lanes["lanes"].append(dict(audit, id="independent", agent="cursor", account_lane="cursor", priority=5))
        with self.cap_script.open("a") as capacity:
            capacity.write("printf 'cursor   synthetic   Cursor Models 85%%                 可用     -                 实测/cursor\\n'\n")
        if writer == "anthropic":
            ratings.append(dict(claude_review, id="impl-anthropic", task_type="implement", agent="agy", priority=0,
                                effort="xhigh", source=f"catalog/model-info.json#{CLAUDE}/xhigh"))
            lanes["lanes"].append(dict(codex_lane, id="rejected-writer", agent="agy", account_lane="claude"))
        if writer == "openai" or codex:
            ratings.append(dict(codex_rating, priority=0 if writer == "openai" else 2))
        else:
            lanes["lanes"].remove(codex_lane)
        if google:
            ratings.append(google_rating)
        if xai_below:
            # Preferred by priority, but its catalog tier is below the implement tier this task requires.
            ratings.append(dict(google_rating, id="impl-xai", agent="grok", group="xai", family="xai", model=GROK,
                                source=f"catalog/model-info.json#{GROK}/high", priority=0))
            routing["groups"]["xai"], routing["group_members"]["xai"] = ["xai"], ["acct-b1"]
            lanes["lanes"].append(dict(audit, id="grok-writer", agent="grok", account_lane="grok", priority=0))
            with self.cap_script.open("a") as capacity:
                capacity.write(f"printf 'grok     acct-b1   7 days {xai_weekly}%%                 可用     -                 实测/grok\\n'\n")
        routing["ratings"] = ratings
        write_json(routing_path, routing)
        write_json(lanes_path, lanes)
        block = read_json(self.orca_state)["decisions"][0]
        doc = read_json(self.orca_state)
        doc.update(decisions=[block if item == "block" else item for item in decisions])
        write_json(self.orca_state, doc)

    def writers(self):
        return [(row["attempt"], row["family"], row.get("agent")) for row in self._writer_events("route")
                if row.get("reason") != "implement_placement_changed"]

    def submits(self):
        return [(row["attempt"], row["family"]) for row in self._writer_events("submit")]

    def route_args(self):
        return [call["args"][2:] for call in self.route_calls("r-impl")]

    def test_w1_first_block_takes_codex_rewrite_in_round_two(self):
        self.configure_family(codex=True, google=False)
        proc = self._run_rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.route_args()[1], ["--codex-rewrite"])
        self.assertEqual(self.writers(), [(1, "anthropic", "agy"), (2, "openai", "codex")])
        self.assertEqual(self.submits(), [(1, "anthropic"), (2, "openai")])

    def test_b1_codex_rewrite_excludes_non_codex_openai_writers(self):
        self.configure_family(codex=True, google=False)
        routing_path, lanes_path = self.cfg_dir / "routing.json", self.cfg_dir / "lanes.json"
        routing, lanes = read_json(routing_path), read_json(lanes_path)
        codex_rating = next(rating for rating in routing["ratings"] if rating["id"] == "impl-codex")
        codex_lane = next(lane for lane in lanes["lanes"] if lane["agent"] == "codex")
        routing["ratings"].append(dict(codex_rating, id="impl-non-codex-openai", agent="agy", priority=1))
        lanes["lanes"].append(dict(codex_lane, id="non-codex-openai", agent="agy"))
        write_json(routing_path, routing)
        write_json(lanes_path, lanes)

        proc = self._run_rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([(row["attempt"], row["family"], row["agent"]) for row in self._writer_events("submit")],
                         [(1, "anthropic", "agy"), (2, "openai", "codex")])
        self.assertEqual(self.route_args(), [[], ["--codex-rewrite"]])

    def test_w2_peer_route_keeps_the_required_tier(self):
        self.configure_family(xai_below=True)
        proc = self._run_rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.route_args(), [[], ["--codex-rewrite"], [EXCLUDE, "anthropic"]])
        self.assertEqual(self.submits(), [(1, "anthropic"), (2, "google")])
        routes = [row for row in self._writer_events("route") if row.get("excluded") is not None]
        self.assertEqual([row["attempt"] for row in routes], [1, 2])
        for row in routes:
            self.assertIn({"cand": f"grok-writer/{GROK}", "reason": "below_min_tier"}, row["excluded"])
        peer_route = self._writer_events("route")[-1]
        self.assertEqual((peer_route["step"], peer_route["family"]), ("peer", "google"))
        self.assertNotIn("xai", [family for _, family, _ in self.writers()])

    def test_b2_rewrite_enforces_the_higher_of_original_and_current_tier(self):
        cases = (
            ("recorded L, current S", ["note.txt"], [], False, 20),
            ("no record, current S", ["note.txt"], [], True, 0),
            ("no record, current L", [], ["note.txt"], True, 20),
            ("recorded S, current L", [], ["note.txt"], False, 20),
        )
        for index, (name, original_paths, rewrite_paths, legacy, expected_rc) in enumerate(cases):
            with self.subTest(name=name):
                if index:
                    self.setUp()
                self.configure_family(google=False, xai_below=True, xai_weekly=15)
                routing_path, lanes_path = self.cfg_dir / "routing.json", self.cfg_dir / "lanes.json"
                routing, lanes = read_json(routing_path), read_json(lanes_path)
                if original_paths:
                    routing["state_machine_paths"] = original_paths
                # The lower-tier writer uses the remote dispatch stub if the current tier permits it.
                writer_lane = next(lane for lane in lanes["lanes"] if lane["id"] == "rejected-writer")
                grok_index = next(i for i, lane in enumerate(lanes["lanes"]) if lane["id"] == "grok-writer")
                lanes["lanes"][grok_index] = dict(writer_lane, id="grok-writer", agent="grok", account_lane="grok")
                write_json(routing_path, routing)
                write_json(lanes_path, lanes)
                write_json(self.rewrite_tier_config, {"paths": rewrite_paths, "legacy": legacy})

                proc = self._run_rework(None, "--est-lines", "42")
                self.assertEqual(proc.returncode, expected_rc, proc.stderr)
                original_route = self._writer_events("route")[0]
                expected_state = None if legacy else f"writer_min_tier:{'L' if original_paths else 'S'}"
                self.assertEqual(original_route.get("state"), expected_state)
                if expected_rc == 0:
                    self.assertEqual(self.submits(), [(1, "anthropic"), (2, "xai")])
                else:
                    self.assertEqual(self.submits(), [(1, "anthropic")])
                    self.assertIn("needs_human", proc.stderr)
                    self.assertIn("round 2 rewrite excluding writer family anthropic", proc.stderr)
                    refusals = json.loads(self.route_calls("r-impl")[-1]["body"])["excluded"]
                    self.assertIn({"cand": f"grok-writer/{GROK}", "reason": "below_min_tier"}, refusals)

    def test_w3_openai_writer_goes_straight_to_peer(self):
        self.configure_family(writer="openai")
        proc = self._run_rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(["--codex-rewrite"], self.route_args())
        self.assertEqual(self.route_args(), [[], [EXCLUDE, "openai"]])
        self.assertEqual(self.writers(), [(1, "openai", "codex"), (2, "google", "agy")])

    def test_w4_no_other_family_stops_before_round_two(self):
        self.configure_family(google=False)
        proc = self._run_rework()
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("needs_human", proc.stderr)
        self.assertIn("round 2 rewrite excluding writer family anthropic", proc.stderr)
        self.assertEqual(self.submits(), [(1, "anthropic")])
        self.assertEqual(self.writers(), [(1, "anthropic", "agy")])
        state = read_json(self.state_dir / "runs" / "r" / "review-state.json")
        self.assertEqual((state["status"], state["escalation"]), ("needs_human", "needs_human"))

    def test_w5_unbacked_rejection_keeps_the_same_writer(self):
        self.configure_family(codex=True, decisions=("reject: preserve whitespace in note.txt", "approve"))
        proc = self._run_rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.route_args(), [[], []])
        self.assertEqual(self.submits(), [(1, "anthropic"), (2, "anthropic")])

    def test_w7_round_three_after_openai_prefers_an_unused_family(self):
        self.configure_family(codex=True, decisions=("block", "block", "approve"))
        proc = self._run_rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.route_args(), [[], ["--codex-rewrite"], [EXCLUDE, "anthropic", EXCLUDE, "openai"]])
        self.assertEqual(self.writers(), [(1, "anthropic", "agy"), (2, "openai", "codex"), (3, "google", "agy")])
        self.assertEqual(self._writer_events("route")[-1]["step"], "peer")

    def test_w7_transient_cap_on_preferred_family_does_not_fall_back(self):
        self.configure_family(codex=True, decisions=("block", "block", "approve"))
        # Synthetic: the first two round-3 peer routes see both non-openai writer lanes capped.
        write_json(self.peer_caps, {"remaining": 2, "lanes": ["rejected-writer", "fixture-writer", "local-google"]})
        proc = self._run_rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        preferred = [EXCLUDE, "anthropic", EXCLUDE, "openai"]
        self.assertEqual(self.route_args(), [[], ["--codex-rewrite"], preferred, preferred, preferred])
        capped = [json.loads(call["body"]) for call in self.route_calls("r-impl")[2:4]]
        for doc in capped:
            self.assertEqual(doc["reason"], "no_legal_candidate")
            self.assertIn("lane_inflight_cap", [row.get("reason") for row in doc["excluded"]])
        self.assertEqual(read_json(self.peer_caps)["remaining"], 0)
        self.assertEqual(self.writers(), [(1, "anthropic", "agy"), (2, "openai", "codex"), (3, "google", "agy")])

    def test_w7_round_three_falls_back_to_a_used_non_openai_family(self):
        self.configure_family(codex=True, google=False, decisions=("block", "block", "approve"))
        proc = self._run_rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.route_args(), [[], ["--codex-rewrite"], [EXCLUDE, "anthropic", EXCLUDE, "openai"],
                                             [EXCLUDE, "openai"]])
        self.assertEqual(self.writers(), [(1, "anthropic", "agy"), (2, "openai", "codex"), (3, "anthropic", "agy")])

    def test_w7_round_three_without_non_openai_writer_at_tier_stops(self):
        self.configure_family(codex=True, google=False, decisions=("block", "block", "approve"))
        # Synthetic: by round three the only non-openai writer reads below the required tier.
        self.patch_peer_ratings({"impl-anthropic": {"tier": "S"}})
        proc = self._run_rework()
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("round 3 rewrite excluding writer family openai", proc.stderr)
        self.assertEqual(self.submits(), [(1, "anthropic"), (2, "openai")])
        self.assertEqual(self.route_args()[2:], [[EXCLUDE, "anthropic", EXCLUDE, "openai"], [EXCLUDE, "openai"]])
        state = read_json(self.state_dir / "runs" / "r" / "review-state.json")
        self.assertEqual(state["status"], "needs_human")
        history = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertFalse(any(event["type"] == "submit" and event["node"] == "r-impl" and event.get("attempt") == 3
                             for event in history))


if __name__ == "__main__":
    unittest.main()
