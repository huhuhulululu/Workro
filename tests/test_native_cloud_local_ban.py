"""Native-cloud agents may not run routine work on this machine without a verified necessity."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import inspect
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests import test_s1b_go as go_fixture
from tests import test_s1b_split_worker as split_fixture
from tests.cli_harness import CliFlowMixin, write_synthetic_repo_policy
from tests.test_denied_placements import NOW_ISO, REPO_KEY, _example_live_config, _normal_node, _signed_policy, _writer_fact
from tests.test_s358_data_level import PROJ_ID, TIP_SHA, _S358Harness, _init_git_repo
from tests.test_s358_data_level import REPO_KEY as REPO_A
from workro import cli, dispatch, doctor, entry, exec_local, intake_split, ledger, policy, route, schema, split_worker

REPO_ROOT = Path(__file__).resolve().parent.parent
BAN = route.NATIVE_CLOUD_LOCAL_BAN_REASON
INVALID = route.INVALID_NATIVE_CLOUD_LOCAL_BAN_REASON
ROLES = ["implement", "review", "diagnose"]
NORMAL = {"local_only": False, "repo_class": "normal"}
LOCAL_ONLY = {"local_only": True, "repo_class": "normal"}
SCOPED = {"cursor": ["replay"]}
# Every wrong value the shared parser refuses. The schema alone catches the first five.
BAD_BANS = (
    ("empty", {}), ("not_a_dict", ["claude"]), ("empty_roles", {"claude": []}),
    ("unknown_role", {"claude": ["merge"]}), ("unknown_agent", {"gemini": ["review"]}),
    ("null", None), ("repeated_role", {"claude": ["review", "review"]}),
    ("alias_collision", {"agy": ["review"], "antigravity": ["implement"]}),
    ("case_duplicate", {"AGY": ["review"], "agy": ["review"]}),
)


def _set_ban(config_dir, value="omit"):
    """Rewrite routing.json: drop the key (the production default applies) or set it to value."""
    path = Path(config_dir) / "routing.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc.pop("native_cloud_local_ban", None)
    if value != "omit":
        doc["native_cloud_local_ban"] = value
    path.write_text(json.dumps(doc), encoding="utf-8")


def _edit_json(path, change):
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    change(doc)
    Path(path).write_text(json.dumps(doc), encoding="utf-8")


def _reasons(result):
    return {row["cand"].split("/")[0]: row["reason"] for row in result.get("excluded") or ()}


class ParserAndSchemaTests(unittest.TestCase):
    def test_schema_and_parser_accept_the_committed_ban_and_refuse_wrong_values(self):
        committed = json.loads((REPO_ROOT / "config" / "routing.json").read_text(encoding="utf-8"))
        self.assertEqual(committed["native_cloud_local_ban"], route.DEFAULT_NATIVE_CLOUD_LOCAL_BAN_CONFIG)
        self.assertTrue(schema.validate(committed, route._EXTENDED_ROUTING))
        self.assertEqual(route.parse_native_cloud_local_ban(committed), (route.DEFAULT_NATIVE_CLOUD_LOCAL_BAN, None))
        for name, bad in BAD_BANS[:5]:
            with self.subTest(schema=name):
                self.assertFalse(schema.validate(bad, schema.NATIVE_CLOUD_LOCAL_BAN))
        self.assertTrue(schema.validate({"m": []}, {"type": "map", "key": schema.TEXT, "value": schema.ANY}))
        for name, bad in BAD_BANS:
            with self.subTest(parser=name):
                for default in (True, False):
                    self.assertEqual(route.parse_native_cloud_local_ban(
                        {"native_cloud_local_ban": bad}, default_when_missing=default), (None, INVALID))
                blocked = route.route(_normal_node("implement"), {"routing": {"native_cloud_local_ban": bad}}, {}, NOW_ISO)
                self.assertEqual((blocked["placement"], blocked["reason"]), (None, INVALID))
        self.assertEqual(route.parse_native_cloud_local_ban("routing"), (None, INVALID))
        # Step 2B can later add codex on implement without touching the engine.
        self.assertEqual(route.parse_native_cloud_local_ban({"native_cloud_local_ban": {"antigravity": ["review"], "codex": ["implement"]}}),
                         ({"agy": frozenset({"review"}), "codex": frozenset({"implement"})}, None))

    def test_missing_key_bans_the_default_agents_only_at_production_entry_points(self):
        default = {agent: frozenset(ROLES) for agent in ("claude", "cursor", "agy")}
        self.assertEqual(route.parse_native_cloud_local_ban({}), (default, None))
        self.assertEqual(route.parse_native_cloud_local_ban({}, default_when_missing=False), ({}, None))

    def test_only_a_verified_necessity_lifts_the_ban(self):
        self.assertEqual(set(inspect.signature(route.local_native_cloud_necessity_allowed).parameters),
                         {"verified_local_only", "trusted_host_verify"})
        ban = route.DEFAULT_NATIVE_CLOUD_LOCAL_BAN
        applies = lambda **kw: route.native_cloud_local_ban_applies(ban, **{"placement": "local", "node_type": "review", **kw})
        for agent in ("claude", "cursor", "agy", "antigravity", "Claude"):
            for role in ROLES:
                with self.subTest(agent=agent, role=role):
                    self.assertTrue(applies(declared_agent=agent, node_type=role))
                    self.assertTrue(applies(declared_agent="codex", resolved_orca_agent=agent, node_type=role))
                    self.assertFalse(applies(declared_agent=agent, node_type=role, verified_local_only=True))
                    self.assertFalse(applies(declared_agent=agent, node_type=role, trusted_host_verify=True))
                    self.assertFalse(applies(declared_agent=agent, node_type=role, placement="agy_cloud"))
        for agent in ("codex", "grok", None, " claude", ""):
            self.assertFalse(applies(declared_agent=agent, resolved_orca_agent=agent))
        self.assertFalse(applies(declared_agent="claude", node_type="replay"))
        self.assertFalse(route.native_cloud_local_ban_applies({}, placement="local", node_type="review", declared_agent="claude"))


class PolicyProvenanceTests(unittest.TestCase):
    def _classify(self, main, legacy_doc):
        merged = policy.merge_repo_policies(_signed_policy({REPO_KEY: main}), legacy_doc)
        return merged, policy.classify_repo_policy(REPO_KEY, merged)

    def test_only_raw_entries_authorize_and_a_tightened_entry_never_does(self):
        too_many = sorted(policy.DENIABLE_PLACEMENTS) * 3
        cases = (
            ("normal", NORMAL, {"repos": {REPO_KEY: NORMAL}}, "normal", "trusted_normal"),
            ("local_only", LOCAL_ONLY, {"repos": {REPO_KEY: LOCAL_ONLY}}, "local_only", "trusted_local_only"),
            ("legacy_list", NORMAL, {"repos": {REPO_KEY: NORMAL}, "local_only": [REPO_KEY]}, "local_only", "trusted_local_only"),
            ("missing_legacy_entry", NORMAL, {"repos": {"other/repo": NORMAL}}, "local_only", "defensive_downgrade"),
            ("empty_denied", {**NORMAL, "denied_placements": []}, {"repos": {REPO_KEY: NORMAL}}, "local_only", "defensive_downgrade"),
            ("local_only_with_empty_denied", {**LOCAL_ONLY, "denied_placements": []}, {"repos": {REPO_KEY: LOCAL_ONLY}},
             "local_only", "defensive_downgrade"),
            ("too_many_denied", {**NORMAL, "denied_placements": too_many}, {"repos": {REPO_KEY: NORMAL}}, "local_only", "defensive_downgrade"),
            ("unknown_class", {"local_only": False, "repo_class": "secret"}, {"repos": {REPO_KEY: NORMAL}}, "local_only", "defensive_downgrade"),
        )
        for name, main, legacy_doc, level, provenance in cases:
            with self.subTest(case=name):
                merged, decision = self._classify(main, legacy_doc)
                self.assertEqual((decision.ok, decision.policy_level, decision.provenance, decision.trusted_local_only),
                                 (True, level, provenance, provenance == "trusted_local_only"))
                # Egress stays closed whenever the level is not normal, whatever the provenance says.
                self.assertEqual(merged["repos"][REPO_KEY]["local_only"], level != "normal")
                again = policy.merge_repo_policies(merged, legacy_doc)
                self.assertEqual(again[policy.REPO_PROVENANCE_KEY][REPO_KEY], provenance)
                self.assertEqual(policy.classify_repo_policy(REPO_KEY, again), decision)
                self.assertEqual(merged["sha256"], policy.policy_digest(
                    {key: value for key, value in merged.items() if key != policy.REPO_PROVENANCE_KEY}))
                self.assertEqual(dict(route.parse_repo_policy(merged).repo_provenance)[REPO_KEY], provenance)
        phi = self._classify({"local_only": True, "repo_class": "phi"}, {"repos": {REPO_KEY: LOCAL_ONLY}})
        self.assertEqual((phi[0][policy.REPO_PROVENANCE_KEY][REPO_KEY], phi[1].ok, phi[1].trusted_local_only), ("phi", False, False))
        self.assertEqual(policy.DataLevelDecision(True, "local_only", None, None).trusted_local_only, False)

    def test_provenance_written_into_the_policy_file_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_synthetic_repo_policy(tmp, REPO_KEY, entry=NORMAL)
            self.assertEqual(policy.load_repo_policy_checked(config_dir=tmp)[1], None)
            _edit_json(Path(tmp) / "repo-policy.json",
                       lambda doc: doc.update({policy.REPO_PROVENANCE_KEY: {REPO_KEY: "trusted_local_only"}}))
            self.assertIsNone(policy.load_repo_policy(config_dir=tmp))
            self.assertEqual(policy.load_repo_policy_checked(config_dir=tmp)[:2], (None, policy.POLICY_UNREADABLE_REASON))


def _matrix_config(main=None, legacy_doc=None, ban="default"):
    """The committed example with live lanes, plus local claude and alias lanes and a rating for every role."""
    config, snapshot = _example_live_config(main_entry=main)
    if legacy_doc is not None:
        config["repo_policy"] = policy.merge_repo_policies(_signed_policy({REPO_KEY: main or NORMAL}), legacy_doc)
    lanes, ratings = config["lanes"]["lanes"], config["routing"]["ratings"]
    template = next(lane for lane in lanes if lane["id"] == "grok-local")
    lanes.append({**template, "id": "claude-local", "agent": "claude", "account_lane": "claude", "key": "direct"})
    lanes.append({**template, "id": "alias-local", "agent": "antigravity", "account_lane": "agy", "key": "direct"})
    lanes.append({**template, "id": "mapped-local", "agent": "grok", "orca_agent": "cursor", "key": "direct"})
    by_id = {rating["id"]: rating for rating in ratings}
    for source_id, new_id, agent, task_type in (
            ("review-claude", "diagnose-claude", "claude", "diagnose"), ("review-agy", "diagnose-agy", "agy", "diagnose"),
            ("implement-agy", "implement-alias", "antigravity", "implement"), ("review-agy", "review-alias", "antigravity", "review")):
        ratings.append({**by_id[source_id], "id": new_id, "agent": agent, "task_type": task_type, "priority": 9})
    if ban == "default":
        config["routing"]["native_cloud_local_ban"] = copy.deepcopy(route.DEFAULT_NATIVE_CLOUD_LOCAL_BAN_CONFIG)
    elif ban is not None:
        config["routing"]["native_cloud_local_ban"] = ban
    return config, snapshot


_NATIVE_LOCAL = {
    "implement": {"agy-local", "cursor-local", "alias-local", "mapped-local"},
    "review": {"agy-local", "claude-local", "alias-local", "mapped-local"},
    "diagnose": {"agy-local", "claude-local", "mapped-local"},
}


def _node(node_type, *, writer="cursor", **extra):
    if node_type == "review":
        return _normal_node("review", stage="review", writer=_writer_fact(writer), **extra)
    return _normal_node(node_type, **{**({"owned_files": ["src/a.py"], "est_lines": 40} if node_type == "implement" else {}), **extra})


class RouteNecessityMatrixTests(unittest.TestCase):
    def _banned(self, result, node_type):
        reasons = _reasons(result)
        return {lane for lane in _NATIVE_LOCAL[node_type] if reasons.get(lane) == BAN}

    def test_normal_repo_never_routes_native_cloud_agents_to_local(self):
        variants = (
            ("plain", {}, {}), ("host_local_pin", {}, {"placement_constraint": "host:local"}),
            ("small_fix", {"risk": "small"}, {}), ("high_risk", {"risk": "high"}, {}),
            ("rework", {"round": 2}, {}), ("observed_host_verify", {"observed_work_kinds": ["host_verify"]}, {}),
            ("trusted_false", {}, {"trusted_local_only": False}), ("paid_tier", {}, {}),
        )
        for node_type in ROLES:
            for name, node_extra, route_extra in variants:
                with self.subTest(node_type=node_type, variant=name):
                    config, snapshot = _matrix_config()
                    if name == "paid_tier":
                        for row in snapshot["accounts"]:
                            row["paid"] = True
                    result = route.route(_node(node_type, **node_extra), config, snapshot, NOW_ISO, **route_extra)
                    self.assertEqual(self._banned(result, node_type), _NATIVE_LOCAL[node_type], result)
                    for seat in (result, result.get("second_reviewer") or {}):
                        self.assertFalse(seat.get("placement") == "local" and seat.get("agent") in ("claude", "cursor", "agy", "antigravity"), result)
                    if name == "host_local_pin":
                        self.assertEqual((result["placement"], result["agent"] in ("codex", "grok")), ("local", True), result)
        for lane_id in ("agy-local", "cursor-local", "alias-local", "mapped-local"):
            with self.subTest(lane_pin=lane_id):
                config, snapshot = _matrix_config()
                pinned = route.route(_node("implement"), config, snapshot, NOW_ISO, placement_constraint=f"lane:{lane_id}")
                self.assertEqual((pinned["placement"], _reasons(pinned)[lane_id]), (None, BAN), pinned)
        for lane_id in ("codex-local", "grok-local"):
            with self.subTest(lane_pin=lane_id):
                config, snapshot = _matrix_config()
                pinned = route.route(_node("implement"), config, snapshot, NOW_ISO, placement_constraint=f"lane:{lane_id}")
                self.assertEqual((pinned["placement"], pinned["lane_id"]), ("local", lane_id), pinned)

    def test_cloud_full_paused_or_without_quota_never_spills_to_native_local(self):
        def fill(config, snapshot):
            config["limits"][route.LANE_INFLIGHT_CAP_KEY] = {"value": {"agy-cloud": 2}, "source": "fixture"}
            return {"inflight_by_lane": {"agy-cloud": 2}}

        def pause(config, snapshot):
            for lane in config["lanes"]["lanes"]:
                if lane["placement"] != "local":
                    lane["paused"] = True
            return {}

        def no_quota(config, snapshot):
            # Only the native-cloud accounts keep quota and nothing off this machine runs,
            # so their banned local lanes are the only seats that could still take the task.
            snapshot["accounts"] = [row for row in snapshot["accounts"] if row["lane"] in ("agy", "cursor", "claude")]
            return pause(config, snapshot)

        for name, change in (("agy_cloud_cap_2", fill), ("cloud_paused", pause), ("no_quota_fallback", no_quota)):
            with self.subTest(case=name):
                config, snapshot = _matrix_config()
                result = route.route(_node("implement", est_lines=400), config, snapshot, NOW_ISO, **change(config, snapshot))
                reasons = _reasons(result)
                self.assertEqual((reasons["agy-local"], reasons["cursor-local"]), (BAN, BAN), result)
                self.assertNotIn(result.get("lane_id"), ("agy-local", "cursor-local", "alias-local", "mapped-local"), result)
                if name == "agy_cloud_cap_2":
                    self.assertEqual(reasons["agy-cloud"], "lane_inflight_cap", result)
                if name == "no_quota_fallback":
                    self.assertEqual((result["placement"], result["reason"]), (None, "no_legal_candidate"), result)

    def test_verified_necessity_keeps_native_cloud_local_legal(self):
        both_local = {"repos": {REPO_KEY: LOCAL_ONLY}}
        cases = (
            ("repo_local_only", LOCAL_ONLY, both_local, {}, {}),
            ("task_data_level", None, None, {"data_level": "local_only"}, {}),
            ("task_local_only", None, None, {"data": {"repo_class": "normal", "task_local_only": True, "no_model_read": []}}, {}),
            ("caller_verified", None, None, {}, {"trusted_local_only": True}),
            ("host_verify", None, None, {"work_kinds": ["host_verify"]}, {}),
        )
        for node_type in ROLES:
            for name, main, legacy_doc, node_extra, route_extra in cases:
                with self.subTest(node_type=node_type, case=name):
                    config, snapshot = _matrix_config(main, legacy_doc)
                    result = route.route(_node(node_type, **node_extra), config, snapshot, NOW_ISO, **route_extra)
                    self.assertEqual(self._banned(result, node_type), set(), result)
                    self.assertIsNotNone(result.get("placement"), result)
                    pinned = route.route(_node(node_type, **node_extra), config, snapshot, NOW_ISO,
                                         placement_constraint="lane:agy-local", **route_extra)
                    self.assertEqual((pinned.get("placement"), pinned.get("lane_id")), ("local", "agy-local"), pinned)
        config, snapshot = _matrix_config(LOCAL_ONLY, both_local)
        pair = route.route(_node("review", risk="high", writer="openai"), config, snapshot, NOW_ISO)
        self.assertEqual((pair["placement"], pair["second_reviewer"]["placement"]), ("local", "local"), pair)
        self.assertTrue({pair["agent"], pair["second_reviewer"]["agent"]} & {"agy", "claude", "antigravity"}, pair)

    def test_defensive_downgrades_block_egress_without_lifting_the_ban(self):
        cases = (
            ("missing_legacy_entry", NORMAL, {"repos": {"other/repo": NORMAL}}, {}, {}),
            ("empty_denied", {**NORMAL, "denied_placements": []}, {"repos": {REPO_KEY: NORMAL}}, {}, {}),
            ("too_many_denied", {**NORMAL, "denied_placements": sorted(policy.DENIABLE_PLACEMENTS) * 3},
             {"repos": {REPO_KEY: NORMAL}}, {}, {}),
            ("bad_data_level", None, None, {"data_level": "bogus"}, {}),
            ("bad_data_level_with_host_verify", None, None, {"data_level": "bogus", "work_kinds": ["host_verify"]}, {}),
            ("bad_data_level_caller_verified", None, None, {"data_level": "bogus"}, {"trusted_local_only": True}),
            ("task_local_only_on_downgraded_repo", NORMAL, {"repos": {"other/repo": NORMAL}}, {"data_level": "local_only"}, {}),
            ("cross_repo_restriction", None, None,
             {"data": {"repo_class": "local_only", "task_local_only": True, "no_model_read": []}}, {"trusted_local_only": False}),
        )
        for node_type in ROLES:
            for name, main, legacy_doc, node_extra, route_extra in cases:
                with self.subTest(node_type=node_type, case=name):
                    config, snapshot = _matrix_config(main, legacy_doc)
                    result = route.route(_node(node_type, **node_extra), config, snapshot, NOW_ISO, **route_extra)
                    self.assertEqual(self._banned(result, node_type), _NATIVE_LOCAL[node_type], result)
                    # Nothing leaves the machine either: codex or grok on local is all that is left.
                    self.assertEqual((result.get("placement"), result.get("agent") in ("codex", "grok")), ("local", True), result)
        config, snapshot = _matrix_config(None, {"repos": {REPO_KEY: NORMAL}})
        config["legacy_repo_policy"] = None
        unreadable = route.route(_node("review"), config, snapshot, NOW_ISO)
        self.assertEqual(self._banned(unreadable, "review"), _NATIVE_LOCAL["review"], unreadable)
        phi_config, snapshot = _matrix_config({"local_only": True, "repo_class": "phi"}, {"repos": {REPO_KEY: LOCAL_ONLY}})
        phi = route.route(_node("review", work_kinds=["host_verify"]), phi_config, snapshot, NOW_ISO, trusted_local_only=True)
        self.assertEqual((phi["placement"], phi["reason"]), (None, policy.DATA_LEVEL_NO_MODEL_REASON))

    def test_bundle_assign_and_last_resort_keep_the_ban(self):
        config, snapshot = _matrix_config(LOCAL_ONLY, {"repos": {REPO_KEY: LOCAL_ONLY}})
        next(r for r in config["routing"]["ratings"] if r["id"] == "review-agy")["last_resort"] = True
        allowed = route.route(_node("review", risk="high", writer="openai"), config, snapshot, NOW_ISO)
        self.assertEqual(allowed.get("second_reviewer", {}).get("placement"), "local", allowed)
        config, snapshot = _matrix_config()
        next(r for r in config["routing"]["ratings"] if r["id"] == "review-agy")["last_resort"] = True
        for lane in config["lanes"]["lanes"]:
            if lane["placement"] != "local":
                lane["paused"] = True
        refused = route.route(_node("review", risk="high", writer="openai"), config, snapshot, NOW_ISO)
        self.assertEqual((refused["placement"], refused["reason"]), (None, "two_reviewer_families_unavailable"), refused)
        # The last-resort agy rating is tried in the retry and is banned there as well.
        self.assertLessEqual({"claude-local", "alias-local", "mapped-local"}, self._banned(refused, "review"), refused)
        config, snapshot = _matrix_config()
        bundle = route.route(_node("implement", bundle_assign=True), config, snapshot, NOW_ISO)
        self.assertNotIn(bundle.get("lane_id"), _NATIVE_LOCAL["implement"], bundle)
        self.assertNotIn((bundle.get("reviewer") or {}).get("lane_id"), _NATIVE_LOCAL["review"], bundle)

    def test_reverting_the_committed_ban_would_route_agy_local_again(self):
        committed = json.loads((REPO_ROOT / "config" / "routing.json").read_text(encoding="utf-8"))["native_cloud_local_ban"]
        for ban, expected in ((committed, None), (SCOPED, "agy-local")):
            with self.subTest(ban=ban):
                config, snapshot = _matrix_config(ban=ban)
                result = route.route(_node("implement"), config, snapshot, NOW_ISO, placement_constraint="lane:agy-local")
                self.assertEqual(result.get("lane_id"), expected, result)
                self.assertEqual(_reasons(result).get("agy-local"), BAN if expected is None else None, result)


class EntryPointTests(CliFlowMixin, unittest.TestCase):
    def _findings(self):
        return [f for f in doctor.run_doctor(config_dir=self.config_dir)["findings"] if f["check"] == "native_cloud_local_ban_invalid"]

    def test_every_production_entry_point_defaults_a_missing_key_and_refuses_a_wrong_one(self):
        default = route.DEFAULT_NATIVE_CLOUD_LOCAL_BAN
        _set_ban(self.config_dir)
        loaded = route.load_config(config_dir=self.config_dir)
        self.assertEqual(loaded["routing"]["native_cloud_local_ban"], route.DEFAULT_NATIVE_CLOUD_LOCAL_BAN_CONFIG)
        self.assertNotIn("native_cloud_local_ban", json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8")))
        self.assertNotEqual(route.preflight_lanes_config(self.config_dir), INVALID)
        self.assertEqual(self._findings(), [])
        self.assertEqual(dispatch._load_native_cloud_local_ban(), (default, None))
        self.assertEqual(split_worker._load_split_ban_map(self.config_dir), default)
        for name, bad in BAD_BANS:
            with self.subTest(bad=name):
                _set_ban(self.config_dir, bad)
                self.assertEqual(route.load_config(config_dir=self.config_dir), {"reason": INVALID})
                self.assertEqual(route.preflight_lanes_config(self.config_dir), INVALID)
                self.assertEqual([f["severity"] for f in self._findings()], ["error"])
                self.assertEqual(dispatch._load_native_cloud_local_ban(), (None, INVALID))
                with self.assertRaises(intake_split.SplitRefused) as refused:
                    split_worker._load_split_ban_map(self.config_dir)
                self.assertEqual(refused.exception.kind, INVALID)
        (self.config_dir / "routing.json").write_text("not json", encoding="utf-8")
        self.assertEqual(dispatch._load_native_cloud_local_ban(), (None, "invalid_config"))
        with self.assertRaises(intake_split.SplitRefused) as refused:
            split_worker._load_split_ban_map(self.config_dir)
        self.assertEqual(refused.exception.kind, INVALID)
        (self.config_dir / "routing.json").unlink()
        self.assertEqual(dispatch._load_native_cloud_local_ban(), (default, None))
        self.assertEqual(split_worker._load_split_ban_map(self.config_dir), default)


class CliRouteAndDispatchTests(CliFlowMixin, unittest.TestCase):
    """One synthetic repository: codex writes on local, claude is the only reviewer and only on local."""

    def _policy(self, entry=None, legacy_entry=None, *, drop_legacy=False):
        write_synthetic_repo_policy(self.config_dir, self.REPO, entry=entry, legacy_entry=legacy_entry)
        if drop_legacy:
            (self.config_dir / "legacy-policy.json").write_text(json.dumps({"repos": {"other/repo": NORMAL}}), encoding="utf-8")

    def _claim_review(self):
        split = [
            {"id": "impl-1", "type": "implement", "risk": "small", "hard_deps": [], "owned_files": ["src/app.py"],
             "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "data": {}},
            {"id": "rev-1", "type": "review", "risk": "small", "hard_deps": ["impl-1"], "review_of": "impl-1", "owned_files": [],
             "data": {}, "writer": {"actual_family": "openai", "verified": True, "verified_by": "ledger", "status": "verified"}},
        ]
        self.intake_plan_claim(item_ref="item-rev", draft_split=split)
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, _ = self.make_runner(dispatch_id="ctx_impl_ban_1")
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 0, rows)
        worktree = Path(rows[0]["worktree_path"]).resolve()
        (worktree / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(worktree, "add", "src/app.py")
        self.git(worktree, "commit", "--no-gpg-sign", "-m", "synthetic change")
        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_impl_ban_1", "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[0], 0)
        self.assertEqual(self.invoke("next")[1][0]["node"], "rev-1")

    def _dispatch(self, node_id, **kwargs):
        """Dispatch and return (code, row, whether a base fetch ran, the worker starts made)."""
        runner, calls = self.make_runner(**kwargs)
        with patch.object(exec_local, "prepare_local_base", wraps=exec_local.prepare_local_base) as prepare:
            code, rows, _ = self.invoke("dispatch", node_id, "--spec-file", str(self.spec_file), runner=runner)
        starts = [c for c in calls if "worker-start" in str(c) and "--help" not in str(c)]
        return code, rows[0], prepare.called, starts

    def test_route_and_dispatch_agree_for_every_policy_shape(self):
        self._claim_review()
        self.assertEqual(self.route_node("rev-1")[0], 0)  # routed while the fixture's scoped ban was in force
        _set_ban(self.config_dir)
        refused_policies = (
            ("no_policy_file", None),
            ("normal", lambda: self._policy(NORMAL)),
            ("missing_legacy_entry", lambda: self._policy(NORMAL, drop_legacy=True)),
            ("empty_denied", lambda: self._policy({**NORMAL, "denied_placements": []}, NORMAL)),
            ("too_many_denied", lambda: self._policy({**NORMAL, "denied_placements": sorted(policy.DENIABLE_PLACEMENTS) * 3}, NORMAL)),
            ("local_only_with_empty_denied", lambda: self._policy({**LOCAL_ONLY, "denied_placements": []}, LOCAL_ONLY)),
            ("repo_absent_from_policy", lambda: write_synthetic_repo_policy(self.config_dir, "other/repo", entry=LOCAL_ONLY)),
        )
        # The stale local route is refused at dispatch for each shape, before any base fetch or launch.
        for name, write in refused_policies:
            with self.subTest(dispatch=name):
                if write is not None:
                    write()
                before = self.ledger_bytes()
                code, row, prepared, starts = self._dispatch("rev-1")
                self.assertEqual((code, row["dispatched"], row["reason"], prepared, starts), (1, False, BAN, False, []))
                self.assertEqual(self.ledger_bytes(), before)
        # A policy file that cannot be read stops both commands with its own reason and authorizes nothing.
        (self.config_dir / "repo-policy.json").write_text("not json", encoding="utf-8")
        code, row, prepared, starts = self._dispatch("rev-1")
        self.assertEqual((code, row["reason"], prepared, starts), (1, policy.POLICY_UNREADABLE_REASON, False, []))
        code, rows, _ = self.route_node("rev-1")
        self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, policy.POLICY_UNREADABLE_REASON), rows)
        for name, write in refused_policies[1:]:
            with self.subTest(route=name):
                write()
                code, rows, _ = self.route_node("rev-1")
                self.assertEqual((code, rows[0]["routed"]), (1, False), rows)
                self.assertIn({"cand": "local_audit/claude-sonnet-4-6", "reason": BAN}, rows[0]["excluded"], rows)
        # A trusted local_only repository is the necessity: both commands now let claude run on local.
        self._policy(LOCAL_ONLY)
        code, rows, _ = self.route_node("rev-1")
        self.assertEqual((code, rows[0]["decision"]["placement"], rows[0]["decision"]["agent"]), (0, "local", "claude"), rows)
        code, row, prepared, starts = self._dispatch("rev-1", dispatch_id="ctx_rev_ban_1")
        self.assertEqual((code, row["dispatched"], prepared, len(starts)), (0, True, True, 1), row)

    def test_resolved_launch_agent_is_checked_before_base_fetch_and_again_under_the_lock(self):
        self._policy(NORMAL)
        _set_ban(self.config_dir)
        self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-1")[0], 0)
        local_exec, lanes = self.config_dir / "local-exec.json", self.config_dir / "lanes.json"
        saved = (local_exec.read_text(encoding="utf-8"), lanes.read_text(encoding="utf-8"))

        def restore():
            local_exec.write_text(saved[0], encoding="utf-8")
            lanes.write_text(saved[1], encoding="utf-8")

        overrides = (
            ("local_exec_agents", lambda: _edit_json(local_exec, lambda doc: doc.update({"agents": {"codex": "claude"}}))),
            ("lane_orca_agent", lambda: _edit_json(lanes, lambda doc: doc["lanes"][0].update({"orca_agent": "antigravity"}))),
        )
        for name, override in overrides:
            with self.subTest(before_base_fetch=name):
                override()
                code, row, prepared, starts = self._dispatch("impl-1")
                self.assertEqual((code, row["reason"], prepared, starts), (1, BAN, False, []), row)
                restore()
        real_resolve = exec_local.resolve_dispatch_environment
        for name, agent, reason in (("banned_agent", "cursor", BAN), ("other_agent", "grok", "launch_identity_changed")):
            with self.subTest(after_binding=name):
                seen = []

                def drifting(record, **kwargs):
                    result = real_resolve(record, **kwargs)
                    if not seen:  # the launch is bound from this first answer, then the file changes
                        _edit_json(local_exec, lambda doc: doc.update({"agents": {"codex": agent}}))
                    seen.append(kwargs.get("exec_config"))
                    return result

                with patch.object(exec_local, "resolve_dispatch_environment", side_effect=drifting):
                    code, row, _, starts = self._dispatch("impl-1")
                self.assertEqual((code, row["dispatched"], row["reason"], starts), (1, False, reason, []), row)
                self.assertIsNone(seen[-1], "the check under the lock must read local-exec.json again")
                restore()
        code, row, prepared, starts = self._dispatch("impl-1")
        self.assertEqual((code, row["dispatched"], prepared, len(starts)), (0, True, True, 1), row)

    def test_non_repo_entry_binds_its_script_and_never_resolves_an_orca_agent(self):
        _set_ban(self.config_dir)
        _edit_json(self.config_dir / "routing.json", lambda doc: doc["ratings"].append({
            "id": "diag-codex", "source": "owner line", "task_type": "diagnose", "agent": "codex", "family": "openai",
            "group": "openai", "model": "gpt-5.4", "effort": "high", "priority": 0}))
        self.handover_file.write_text(json.dumps({
            "item_ref": "diag-1", "repo": self.REPO, "acceptance": ["diagnose ok"], "data_level": "normal",
            "risk_tier": "small", "handed_at": "2026-12-09T10:00:00Z", "kind": "diagnose", "stage": "build"}), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", "diag-1")[0], 0)
        self.assertEqual(self.invoke("next")[0], 0)
        self.assertEqual(self.route_node("diag-1")[0], 0)
        plan = {"orca_agent": None, "entries": ["/synthetic/diag-entry"]}

        def fake_resolve(record, *, exec_config=None, require_limits=False):
            lane_cfg = exec_local.LaneConfig(lane_id=record.lane, placement="local", status="live", entry="diag-entry",
                                             submit_point="dispatch accepted", agent="codex", orca_agent=plan["orca_agent"])
            entry = plan["entries"].pop(0) if len(plan["entries"]) > 1 else plan["entries"][0]
            return lane_cfg, exec_local.LocalExecConfig(repos={}, non_repo_entry=entry), None, [entry], None

        def fake_execute(record, **kwargs):
            refusal = kwargs["pre_submit_check"]()
            return exec_local._result_from_dispatch(record, status="rejected" if refusal else "submitted", submitted=not refusal,
                                                    retryable=False, slot_kept=not refusal, dispatch_id=self.DISPATCH_ID, reason=refusal)

        def run():
            with patch.object(exec_local, "validate_dispatch", side_effect=lambda record, **_: record), \
                    patch.object(exec_local, "resolve_dispatch_environment", side_effect=fake_resolve), \
                    patch.object(exec_local, "execute_local", side_effect=fake_execute) as executed, \
                    patch.object(exec_local, "_resolve_orca_agent", side_effect=AssertionError("no Orca agent for a non-repo entry")):
                code, rows, _ = self.invoke("dispatch", "diag-1", "--spec-file", str(self.spec_file))
            return code, rows[0].get("reason"), executed.called

        for native in ("claude", "antigravity", "cursor"):
            with self.subTest(lane_orca_agent=native):
                plan["orca_agent"] = native
                self.assertEqual(run(), (1, BAN, False))
        plan.update(orca_agent=None, entries=["/synthetic/diag-entry", "/synthetic/other-entry"])
        self.assertEqual(run(), (1, "launch_identity_changed", False))
        plan["entries"] = ["/synthetic/diag-entry"]
        code, _, executed = run()
        self.assertEqual((code, executed), (0, True))

    def test_submitted_local_claude_run_is_still_collected_after_the_ban_applies(self):
        _edit_json(self.config_dir / "routing.json", lambda doc: (
            doc["ratings"][0].update({"agent": "claude", "family": "anthropic", "group": "anthropic", "model": "claude-sonnet-4-6"}),
            doc["model_tiers"].update({"claude-sonnet-4-6": "L"})))
        _edit_json(self.config_dir / "lanes.json", lambda doc: doc["lanes"][1].update({"id": "claude-writer-lane"}))
        self._policy(LOCAL_ONLY)
        _set_ban(self.config_dir)
        self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
        code, rows, _ = self.route_node("impl-1")
        self.assertEqual((code, rows[0]["decision"]["agent"], rows[0]["decision"]["placement"]), (0, "claude", "local"), rows)
        code, row, _, _ = self._dispatch("impl-1")
        self.assertEqual((code, row["dispatched"]), (0, True), row)
        self._policy(NORMAL)  # the repository no longer authorizes a local claude run
        worktree = Path(row["worktree_path"]).resolve()
        (worktree / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(worktree, "add", "src/app.py")
        self.git(worktree, "commit", "--no-gpg-sign", "-m", "synthetic change")
        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
        code, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
        self.assertEqual((code, rows[0]["reported"]), (0, True), rows)
        self.assertEqual(self.invoke("status")[1][0]["nodes"]["impl-1"]["state"], "done")


class CrossRepoReviewTests(_S358Harness):
    """A review in repository B of a writer in repository A, through the real bin/workro commands."""

    REPO_B = "org-s358/synth-repo-b"

    def setUp(self):
        super().setUp()
        self._setup_local_audit_lane()
        self.base_b = _init_git_repo(self.tmp / "repo-b")

        def add_repo_b(doc):
            doc["repos"][self.REPO_B] = str(self.tmp / "repo-b")
            doc["repo_selectors"][self.REPO_B] = f"id:{PROJ_ID}"
            doc["worktree_selectors"][self.REPO_B] = "new-top-level"

        _edit_json(self.cfg_dir / "local-exec.json", add_repo_b)

    def _pair_policy(self, entry_a, entry_b, *, legacy_a="same"):
        legacy_repos = {self.REPO_B: dict(entry_b)}
        if legacy_a is not None:
            legacy_repos[REPO_A] = dict(entry_a if legacy_a == "same" else legacy_a)
        repo_doc = {"version": 1, "repos": {REPO_A: dict(entry_a), self.REPO_B: dict(entry_b)}, "legacy_policy_path": "legacy-policy.json"}
        repo_doc["sha256"] = policy.policy_digest(repo_doc)
        (self.cfg_dir / "legacy-policy.json").write_text(json.dumps({"repos": legacy_repos}), encoding="utf-8")
        (self.cfg_dir / "repo-policy.json").write_text(json.dumps(repo_doc), encoding="utf-8")

    def _seed(self, tag, *, review_level="normal"):
        """A completed codex writer in repository A and a claimed review of it in repository B."""
        sd = self.tmp / f"state-{tag}"
        self._pair_policy(NORMAL, NORMAL)
        _set_ban(self.cfg_dir, SCOPED)
        self._seed_claimed_node(f"w-{tag}", repo=REPO_A, approval=f"workro-run:ban-{tag}", state_dir=sd)
        common = {"node": f"w-{tag}", "graph": f"w-{tag}", "node_type": "implement", "placement": "local", "lane": "local-codex",
                  "agent": "codex", "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1", "family": "openai",
                  "attempt": 1, "fence": 1, "sample_ref": f"d-ban-{tag}", "sha": self.base_sha}
        ledger.Ledger(str(sd)).append_many([
            {**common, "type": "submit", "status": "submitted", "state": "submitted", "timestamp": 1_700_000_001.0},
            {**common, "type": "receipt", "status": "completed", "state": "completed", "reason": "ok", "exit_code": 0,
             "commit": TIP_SHA, "timestamp": 1_700_000_002.0},
        ])
        handover = {
            "item_ref": f"r-{tag}", "repo": self.REPO_B, "acceptance": ["true"], "handed_at": "2026-12-22T00:00:00Z",
            "kind": "review", "data_level": review_level, "base_sha": self.base_b, "review_role": "blind_primary",
            "writer_node": {"id": f"w-{tag}", "type": "implement", "risk": "small", "actual_family": "openai", "mainline": f"w-{tag}"},
        }
        handover_file = self.tmp / f"r-{tag}-ho.json"
        handover_file.write_text(json.dumps(handover), encoding="utf-8")
        for args in (["intake-handover", str(handover_file)], ["plan", f"r-{tag}"], ["next"]):
            rc, out, err = self._run_workro(args, state_dir=sd)
            self.assertEqual(rc, 0, f"{args[0]} failed: {out} {err}")
        spec = self.tmp / f"r-{tag}-spec.txt"
        spec.write_text(f"Synthetic cross-repo review spec {tag}\n", encoding="utf-8")
        _set_ban(self.cfg_dir)
        return sd, spec

    def _route_then_dispatch(self, tag, sd, spec):
        rc, routed, _ = self._run_workro(["route", f"r-{tag}"], state_dir=sd)
        if not routed.get("routed"):
            # Dispatch must refuse the same local claude seat even when a route for it is already recorded.
            claim = [ev for ev in self._events(sd) if ev.get("type") == "claim" and ev.get("node") == f"r-{tag}"][-1]
            ledger.Ledger(str(sd)).append({
                "type": "route", "node": f"r-{tag}", "timestamp": 1_700_000_010.0, "attempt": claim["attempt"],
                "fence": claim["fence"], "reason": "routed", "single_legal_candidate": False, "placement": "local",
                "lane": "local-claude", "agent": "claude", "model": "claude-fable-5-2", "effort": "high",
                "account": "acct-d1", "family": "anthropic"})
        self._clear_logs()
        _, dispatched, _ = self._run_workro(["dispatch", f"r-{tag}", "--spec-file", str(spec)], state_dir=sd)
        return rc, routed, dispatched

    def test_cross_repo_restriction_and_defensive_downgrades_never_lift_the_ban(self):
        cases = (
            ("both_normal", lambda: self._pair_policy(NORMAL, NORMAL)),
            ("writer_missing_legacy", lambda: self._pair_policy(NORMAL, NORMAL, legacy_a=None)),
            ("writer_empty_denied", lambda: self._pair_policy({**NORMAL, "denied_placements": []}, NORMAL, legacy_a=NORMAL)),
            ("review_repo_empty_denied_and_local_only", lambda: self._pair_policy(NORMAL, {**LOCAL_ONLY, "denied_placements": []})),
        )
        for tag, write_policy in cases:
            with self.subTest(case=tag):
                sd, spec = self._seed(tag)
                write_policy()
                rc, routed, dispatched = self._route_then_dispatch(tag, sd, spec)
                self.assertEqual((rc, routed["routed"]), (1, False), routed)
                reasons = _reasons(routed)
                # Egress stays blocked and the local claude seats stay banned: nothing may take the review.
                self.assertEqual((reasons["local-claude"], reasons["local_audit"]), (BAN, BAN), routed)
                self.assertEqual((dispatched["dispatched"], dispatched["reason"], self._launches()), (False, BAN, 0), dispatched)

    def test_explicit_local_only_on_either_repo_or_handover_lifts_the_ban_in_both_commands(self):
        cases = (
            ("review_repo_local_only", "normal", lambda: self._pair_policy(NORMAL, LOCAL_ONLY)),
            ("writer_repo_local_only", "normal", lambda: self._pair_policy(LOCAL_ONLY, NORMAL)),
            ("review_handover_local_only", "local_only", lambda: self._pair_policy(NORMAL, NORMAL)),
        )
        for tag, review_level, write_policy in cases:
            with self.subTest(case=tag):
                sd, spec = self._seed(tag, review_level=review_level)
                write_policy()
                rc, routed, dispatched = self._route_then_dispatch(tag, sd, spec)
                self.assertEqual((rc, routed["routed"], routed["decision"]["placement"], routed["decision"]["agent"]),
                                 (0, True, "local", "claude"), routed)
                self.assertNotIn(dispatched.get("reason"), (BAN, INVALID, "launch_identity_changed"), dispatched)
                self.assertEqual(self._launches(), 1, dispatched)


class SplitWorkerBanTests(unittest.TestCase):
    """``workro split`` through the fixture of tests.test_s1b_split_worker, used here as a helper object."""

    def setUp(self):
        self.h = split_fixture.SplitWorkerTests("test_policy_must_match_at_launch")
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        self.cfg = self.h.cfg

    def _refused(self, tag, **kwargs):
        code, out, _ = self.h._run(*self.h._case(tag), **kwargs)
        return code, self.h._kind(out), len(self.h._starts()), self.h._seats()

    def _lanes(self, **lane):
        (self.cfg / "lanes.json").write_text(json.dumps({
            "stages": [{"name": "build", "placement_constraint": "any"}],
            "lanes": [{"id": "local-split", "agent": "codex", "placement": "local", "status": "live", "key": "direct",
                       "entry": "orca orchestration worker-start", "submit_point": "dispatch accepted",
                       "reject_codes": [17], **lane}]}), encoding="utf-8")

    def test_new_split_launch_checks_declared_and_resolved_agents(self):
        codex = lambda node: dict(split_fixture._DECISION, agent="codex")
        agents = lambda mapping: _edit_json(self.cfg / "local-exec.json", lambda doc: doc.update({"agents": mapping}))
        # No routing.json: the default ban applies, and the trusted local_only repository is the necessity.
        self.assertEqual(self.h._run(*self.h._case("trusted"))[0], 0)
        self.assertEqual((len(self.h._starts()), self.h._seats()), (1, {}))
        write_synthetic_repo_policy(self.cfg, "example/repo", entry=NORMAL)
        self.assertEqual(self._refused("declared"), (1, BAN, 1, {}))
        for name, mapping in (("claude", {"codex": "claude"}), ("cursor", {"codex": "cursor"}), ("antigravity", {"codex": "antigravity"})):
            with self.subTest(local_exec_agent=name):
                agents(mapping)
                self.assertEqual(self._refused(f"mapped-{name}", route_fn=codex), (1, BAN, 1, {}))
        agents({"codex": "codex", "agy": "antigravity"})
        self._lanes(orca_agent="claude")
        self.assertEqual(self._refused("lane-orca", route_fn=codex), (1, BAN, 1, {}))
        self._lanes(agent="cursor", orca_agent="codex")
        self.assertEqual(self._refused("lane-agent", route_fn=codex), (1, BAN, 1, {}))
        (self.cfg / "lanes.json").write_text("not json", encoding="utf-8")
        self.assertEqual(self._refused("lanes-unreadable", route_fn=codex)[1:], ("invalid_lanes_config", 1, {}))
        (self.cfg / "lanes.json").unlink()
        for name, bad in BAD_BANS[:2] + BAD_BANS[-2:]:
            with self.subTest(bad_ban=name):
                (self.cfg / "routing.json").write_text(json.dumps({"native_cloud_local_ban": bad}), encoding="utf-8")
                self.assertEqual(self._refused(f"bad-{name}", route_fn=codex), (1, INVALID, 1, {}))
        (self.cfg / "routing.json").unlink()
        # codex is not a banned agent: the same normal repository starts a worker.
        self.assertEqual(self.h._run(*self.h._case("codex"), route_fn=codex)[0], 0)
        self.assertEqual((len(self.h._starts()), self.h._seats()), (2, {}))

    def test_launch_identity_is_read_again_after_the_seat_wait(self):
        write_synthetic_repo_policy(self.cfg, "example/repo", entry=NORMAL)
        _edit_json(self.cfg / "local-exec.json", lambda doc: doc.update({"agents": {"codex": "codex"}}))
        codex = lambda node: dict(split_fixture._DECISION, agent="codex")
        for name, mapping, kind in (("banned", {"codex": "claude"}, BAN), ("other", {"codex": "grok"}, "split_policy_changed")):
            with self.subTest(drift=name):
                def drift(stage, _directory):
                    if stage == "intent":  # the seat is reserved and the start command is already built
                        _edit_json(self.cfg / "local-exec.json", lambda doc: doc.update({"agents": mapping}))
                source = split_worker.worker_reply_source(self.h.state, on_stage=drift)
                code, out, _ = self.h._run(*self.h._case(f"drift-{name}"), route_fn=codex, reply_source=source)
                self.assertEqual((code, self.h._kind(out), self.h._starts(), self.h._seats()), (1, kind, [], {}))
                self.assertEqual(self.h._entries(), {})
                _edit_json(self.cfg / "local-exec.json", lambda doc: doc.update({"agents": {"codex": "codex"}}))

    def _old_key_worker(self, goal):
        """Move the worker of ``goal`` to the cache key of the brief without the estimate paragraph."""
        workers = Path(self.h.state) / "split-workers"
        (current,) = workers.iterdir()
        brief = intake_split.build_brief(intake_split.load_skill_text(), goal.read_text(encoding="utf-8"),
                                         repo="example/repo", base_sha=self.h.base)
        self.assertIn(intake_split._ESTIMATE_REQUIREMENT, brief)
        key = json.dumps(["example/repo", self.h.base, brief.replace(intake_split._ESTIMATE_REQUIREMENT, "", 1)],
                         ensure_ascii=True, separators=(",", ":"))
        old = workers / hashlib.sha256(key.encode("utf-8")).hexdigest()
        current.rename(old)
        _edit_json(old / "state.json", lambda doc: doc.update(
            {name: doc[name].replace(current.name, old.name) for name in ("reply_path", "spec_path")}))
        return old

    def test_existing_worker_is_recovered_before_any_route_through_cli_split(self):
        goal, out = self.h._case("recover")
        self.assertEqual(self.h._run(goal, out)[0], 0)
        write_synthetic_repo_policy(self.cfg, "example/repo", entry=NORMAL)  # a new launch would now be banned
        routes = []

        def no_route(node):
            routes.append(node)
            return {"placement": None, "reason": "no_legal_candidate", "excluded": [{"cand": "local-split/synth-model", "reason": BAN}]}

        for name, prepare in (("finished", lambda: None), ("old_cache_key", lambda: self._old_key_worker(goal))):
            with self.subTest(worker=name):
                prepare()
                target = self.h.root / f"again-{name}"
                self.assertEqual(self.h._run(goal, target, route_fn=no_route)[0], 0)
                self.assertEqual((routes, len(self.h._starts()), (target / "alpha.json").is_file()), ([], 1, True))
        # A goal without a worker still routes and still meets the ban.
        code, kind, starts, _ = self._refused("fresh", route_fn=no_route)
        self.assertEqual((code, kind, starts, len(routes)), (1, "no_decompose_route", 1, 1))
        self.assertEqual(self._refused("fresh-local")[1:3], (BAN, 1))

    def test_running_worker_is_settled_without_a_route(self):
        goal, out = self.h._case("running")
        self.h._set_orca("recover")

        def stop_after_start(stage, _directory):
            if stage == "dispatched":
                raise split_fixture._SimulatedKill()

        with self.assertRaises(split_fixture._SimulatedKill):
            self.h._run(goal, out, reply_source=split_worker.worker_reply_source(self.h.state, on_stage=stop_after_start))
        write_synthetic_repo_policy(self.cfg, "example/repo", entry=NORMAL)
        routes = []
        code, _, err = self.h._run(goal, out, route_fn=lambda node: routes.append(node) or {"reason": "no_legal_candidate"},
                                   reply_source=self.h._clock_src())
        self.assertEqual((code, routes, len(self.h._starts()), self.h._seats()), (0, [], 1, {}), err)

    def test_reply_source_without_recovery_still_routes_first(self):
        calls = []
        plain = lambda brief, node, decision: calls.append("reply") or json.dumps(self.h.plan)
        route_fn = lambda node: calls.append("route") or dict(split_fixture._DECISION)
        self.assertEqual(self.h._run(*self.h._case("plain"), route_fn=route_fn, reply_source=plain)[0], 0)
        self.assertEqual(calls, ["route", "reply"])


class GoPlanRecoveryTests(unittest.TestCase):
    """``workro go`` on the fixture of tests.test_s1b_go: the plan phase stops before the drive."""

    @classmethod
    def setUpClass(cls):
        go_fixture.GoOrderPassTests.setUpClass()
        cls.addClassCleanup(go_fixture.GoOrderPassTests.doClassCleanups)

    def setUp(self):
        self.g = go_fixture.GoOrderPassTests("test_a_complete_order_is_the_plan")
        self.g.setUp()
        self.addCleanup(self.g.doCleanups)

    def _go(self, source, route_fn):
        g = self.g
        before = set((g.state / "entry").glob("*"))
        goal = "\n".join((g.ONE, g.TIER, "Allowed files: ../outside.py", g.VERIFY, g.SIZE))  # not a complete order
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                patch.object(cli._GoDeps, "drive", side_effect=entry.PhaseRefused("stop_before_drive")):
            cli.main(["go", goal, "--repo", go_fixture.REPO, "--risk", "normal"], split_reply_source=source, split_route_fn=route_fn)
        (run_dir,) = set((g.state / "entry").glob("*")) - before
        return json.loads(out.getvalue().splitlines()[-1]), run_dir

    def test_go_recovers_an_existing_reply_without_a_route_and_records_the_manifest(self):
        asked = []
        banned_route = lambda node: asked.append("route") or {"placement": None, "reason": "no_legal_candidate"}

        def source(*_args):
            asked.append("reply")
            return json.dumps(self.g.model_plan)

        source.recover_existing = lambda brief, node: (asked.append("recover"), (True, json.dumps(self.g.model_plan)))[1]
        doc, run_dir = self._go(source, banned_route)
        self.assertEqual((doc["phase"], doc["reason"], asked), ("drive", "stop_before_drive", ["recover"]))
        self.assertEqual(json.loads((run_dir / "entry-plan.json").read_text(encoding="utf-8")), {"tasks": ["alpha"]})
        self.assertTrue((run_dir / "plan" / "alpha.json").is_file())
        # Nothing to recover: the route is asked, and its refusal stops the plan.
        asked.clear()
        source.recover_existing = lambda brief, node: (asked.append("recover"), (False, None))[1]
        doc, _ = self._go(source, banned_route)
        self.assertEqual((doc["reason"], asked), ("no_decompose_route", ["recover", "route"]))
        # A plain callable without recover_existing keeps the old order: route, then reply.
        asked.clear()
        plain = lambda *_args: asked.append("reply") or json.dumps(self.g.model_plan)
        doc, _ = self._go(plain, lambda node: asked.append("route") or {"placement": "local", "lane_id": "fixture"})
        self.assertEqual((doc["reason"], asked), ("stop_before_drive", ["route", "reply"]))



if __name__ == "__main__":
    unittest.main()
