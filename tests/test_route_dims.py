"""Tests for optional work_kinds routing dimension in workro.route."""

import copy
import unittest

from workro.policy import policy_digest
from workro import route as route_mod
from workro import schema as schema_mod
from workro.route import (
    may_egress,
    parse_node_egress,
    parse_paid_register,
    parse_repo_policy,
    parse_stage_register,
    parse_windows_spec,
    route,
)

NOW = "2026-12-09T12:00:00+00:00"


def _repo_policy(local_only=False):
    repos = {"example/repo": {"local_only": local_only}}
    policy = {
        "version": 1,
        "repos": repos,
        "legacy_policy": {"repos": {"example/repo": {"local_only": local_only}}},
    }
    policy["sha256"] = policy_digest(policy)
    return policy


def _make_lane(lane_id, agent, placement="local", priority=0, account_lane=None):
    return {
        "id": lane_id,
        "agent": agent,
        "account_lane": account_lane or agent,
        "placement": placement,
        "priority": priority,
        "key": "direct",
        "status": "live",
        "entry": "fixture entry",
        "submit_point": "fixture submit",
        "reject_codes": [17],
        "probe": "fixture probe",
    }


def _make_rating(rid, agent, family, model, priority=0, task_type="implement", work_kinds=None, extra=None):
    item = {
        "id": rid,
        "source": "owner line",
        "task_type": task_type,
        "agent": agent,
        "family": family,
        "group": family,
        "model": model,
        "effort": "high",
        "priority": priority,
    }
    if work_kinds is not None:
        item["work_kinds"] = work_kinds
    if extra:
        item.update(extra)
    return item


def _make_account(lane, account, family, state="enough", paid=False, remaining=80):
    return {
        "lane": lane,
        "account": account,
        "family": family,
        "group": family,
        "paid": paid,
        "state": state,
        "windows": {"5h": remaining, "7d": remaining},
        "cooldown_until": None,
        "reset_at": None,
    }


def _build_fixture(ratings=None, lanes=None, accounts=None, local_only=False, stage_constraint="any"):
    if ratings is None:
        ratings = [
            _make_rating("impl-codex", "codex", "openai", "gpt-5.4", priority=0),
            _make_rating("impl-grok", "grok", "xai", "grok-4", priority=1),
            _make_rating("impl-agy", "agy", "google", "gemini-2.5-pro", priority=2),
        ]
    if lanes is None:
        lanes = [
            _make_lane("codex-local", "codex", placement="local", priority=0),
            _make_lane("grok-local", "grok", placement="local", priority=0),
            _make_lane("agy-local", "agy", placement="local", priority=0),
        ]
    if accounts is None:
        accounts = [
            _make_account("codex", "acct-a1", "openai"),
            _make_account("grok", "acct-b1", "xai"),
            _make_account("agy", "acct-c1", "google"),
        ]
    node = {
        "id": "node-wk-1",
        "type": "implement",
        "risk": "normal",
        "repo": "example/repo",
        "stages": [{"name": "implement"}],
        "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
    }
    catalog_tiers = route_mod._load_catalog_model_tiers() or {}
    synthetic_tiers = {
        r["model"]: "L"
        for r in ratings
        if isinstance(r, dict)
        and isinstance(r.get("model"), str)
        and r["model"].strip()
        and r["model"] not in catalog_tiers
    }
    config = {
        "routing": {
            "ratings": ratings,
            **({"model_tiers": synthetic_tiers} if synthetic_tiers else {}),
            "groups": {
                "openai": ["openai"],
                "xai": ["xai"],
                "google": ["google"],
                "anthropic": ["anthropic"],
                "cursor": ["cursor"],
            },
            "group_members": {
                "openai": ["acct-a1"],
                "xai": ["acct-b1"],
                "google": ["acct-c1"],
            },
        },
        "lanes": {
            "stages": [{"name": "implement", "placement_constraint": stage_constraint}],
            "lanes": lanes,
        },
        "repo_policy": _repo_policy(local_only=local_only),
        "readings_map": {
            "lanes": {
                "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
                "grok": {"group": "xai", "required_windows": ["5h", "7d"]},
                "agy": {"group": "google", "required_windows": ["5h", "7d"]},
                "claude": {"group": "anthropic", "required_windows": ["5h", "7d"]},
                "cursor": {"group": "cursor", "required_windows": ["5h", "7d"]},
            },
            "providers": {},
            "valid": True,
        },
        "limits": {
            "freshness_s": {"value": 600},
            "local_workers": {"value": [2, 3]},
            "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}},
            "external_procs": {"value": 12},
        },
    }
    snapshot = {
        "taken_at": NOW,
        "remote_load": {"host": "remote-a", "state": "ok", "load_1m": 0.5, "taken_at": NOW, "reason": None},
        "accounts": accounts,
        "key_allow": [],
        "local": {"state": "enough"},
    }
    return node, config, snapshot


class WorkKindsRoutingTest(unittest.TestCase):
    def test_allow_list_matches_spec(self):
        self.assertEqual(
            getattr(route_mod, "ALLOWED_WORK_KINDS", None),
            frozenset({"frontend", "plugin", "multi_file", "host_verify"}),
        )

    def test_intersecting_rating_preferred_ahead_of_rating_without_work_kinds(self):
        # Generalist codex has priority 0; specialist agy has priority 5 with frontend.
        ratings = [
            _make_rating("impl-codex", "codex", "openai", "gpt-5.4", priority=0),
            _make_rating("impl-agy", "agy", "google", "gemini-2.5-pro", priority=5, work_kinds=["frontend"]),
        ]
        node, config, snapshot = _build_fixture(ratings=ratings)
        node["work_kinds"] = ["frontend"]
        result = route(node, config, snapshot, NOW)
        self.assertEqual(result["agent"], "agy")
        self.assertEqual(result["decided_by"]["capability_rating"], "impl-agy")
        self.assertEqual(result["excluded"], [])

    def test_multi_token_intersection_and_priority_between_matching_ratings(self):
        ratings = [
            _make_rating("impl-codex", "codex", "openai", "gpt-5.4", priority=0),
            _make_rating("impl-grok", "grok", "xai", "grok-4", priority=4, work_kinds=["plugin", "multi_file"]),
            _make_rating("impl-agy", "agy", "google", "gemini-2.5-pro", priority=2, work_kinds=["frontend", "multi_file"]),
        ]
        node, config, snapshot = _build_fixture(ratings=ratings)
        node["work_kinds"] = ["multi_file"]
        result = route(node, config, snapshot, NOW)
        self.assertEqual(result["agent"], "agy")
        self.assertEqual(result["decided_by"]["capability_rating"], "impl-agy")

        # When higher-priority matching rating is exhausted, falls back to next matching rating before generalist.
        snapshot["accounts"][2]["state"] = "exhausted"
        result2 = route(node, config, snapshot, NOW)
        self.assertEqual(result2["agent"], "grok")

        # When all matching ratings are exhausted, falls back to rating without work_kinds.
        snapshot["accounts"][1]["state"] = "exhausted"
        result3 = route(node, config, snapshot, NOW)
        self.assertEqual(result3["agent"], "codex")

    def test_disjoint_rating_ineligible_and_reported_in_excluded(self):
        ratings = [
            _make_rating("impl-codex", "codex", "openai", "gpt-5.4", priority=0, work_kinds=["plugin"]),
            _make_rating("impl-grok", "grok", "xai", "grok-4", priority=1),
            _make_rating("impl-agy", "agy", "google", "gemini-2.5-pro", priority=2, work_kinds=["multi_file"]),
        ]
        node, config, snapshot = _build_fixture(ratings=ratings)
        node["work_kinds"] = ["frontend"]
        result = route(node, config, snapshot, NOW)
        self.assertEqual(result["agent"], "grok")
        self.assertIn({"cand": "codex-local/gpt-5.4", "reason": "work_kind_mismatch"}, result["excluded"])
        self.assertIn({"cand": "agy-local/gemini-2.5-pro", "reason": "work_kind_mismatch"}, result["excluded"])

    def test_all_ratings_disjoint_blocks_with_excluded_reasons(self):
        ratings = [
            _make_rating("impl-codex", "codex", "openai", "gpt-5.4", priority=0, work_kinds=["plugin"]),
            _make_rating("impl-grok", "grok", "xai", "grok-4", priority=1, work_kinds=["multi_file"]),
        ]
        node, config, snapshot = _build_fixture(ratings=ratings)
        node["work_kinds"] = ["frontend"]
        result = route(node, config, snapshot, NOW)
        self.assertEqual(result["reason"], "no_legal_candidate")
        self.assertIsNone(result["placement"])
        self.assertIn({"cand": "codex-local/gpt-5.4", "reason": "work_kind_mismatch"}, result["excluded"])
        self.assertIn({"cand": "grok-local/grok-4", "reason": "work_kind_mismatch"}, result["excluded"])

    def test_node_without_work_kinds_behaves_exactly_as_today(self):
        """A node without work_kinds routes identically whether or not ratings declare work_kinds.

        Cloud-first implement ranking moves rating priority (#7) ahead of the lane-id tiebreaker. All
        three fixture lanes are local, free, priority 0 and equally loaded, so the priority-0 codex
        rating now wins; before, lane id ("agy-local" sorts first) chose agy.
        """
        # Even when ratings declare work_kinds, a node without work_kinds uses existing priority order
        # and never excludes ratings for work_kind_mismatch.
        ratings_plain = [
            _make_rating("impl-codex", "codex", "openai", "gpt-5.4", priority=0),
            _make_rating("impl-grok", "grok", "xai", "grok-4", priority=1),
            _make_rating("impl-agy", "agy", "google", "gemini-2.5-pro", priority=2),
        ]
        ratings_tagged = [
            _make_rating("impl-codex", "codex", "openai", "gpt-5.4", priority=0, work_kinds=["plugin"]),
            _make_rating("impl-grok", "grok", "xai", "grok-4", priority=1),
            _make_rating("impl-agy", "agy", "google", "gemini-2.5-pro", priority=2, work_kinds=["frontend"]),
        ]
        node_a, cfg_a, snap_a = _build_fixture(ratings=ratings_plain)
        node_b, cfg_b, snap_b = _build_fixture(ratings=ratings_tagged)

        res_plain = route(node_a, cfg_a, snap_a, NOW)
        res_tagged = route(node_b, cfg_b, snap_b, NOW)
        self.assertEqual(res_tagged, res_plain)
        self.assertEqual(res_tagged["agent"], "codex")
        self.assertEqual(res_tagged["excluded"], [])

    def test_host_verify_routes_only_to_local_placement(self):
        ratings = [
            _make_rating("impl-codex", "codex", "openai", "gpt-5.4", priority=0, work_kinds=["host_verify"]),
            _make_rating("impl-agy", "agy", "google", "gemini-2.5-pro", priority=1, work_kinds=["host_verify"]),
        ]
        lanes = [
            _make_lane("codex-remote", "codex", placement="remote-a", priority=0),
            _make_lane("agy-cloud", "agy", placement="agy_cloud", priority=0),
            _make_lane("codex-local", "codex", placement="local", priority=5),
        ]
        node, config, snapshot = _build_fixture(ratings=ratings, lanes=lanes, local_only=False)
        node["work_kinds"] = ["host_verify"]
        result = route(node, config, snapshot, NOW)
        self.assertEqual(result["placement"], "local")
        self.assertEqual(result["lane_id"], "codex-local")
        self.assertIn({"cand": "codex-remote/gpt-5.4", "reason": "local_only"}, result["excluded"])
        self.assertIn({"cand": "agy-cloud/gemini-2.5-pro", "reason": "local_only"}, result["excluded"])

        # Combined with another work_kind, host_verify still forces local placement.
        node_combo = copy.deepcopy(node)
        node_combo["work_kinds"] = ["frontend", "host_verify"]
        res_combo = route(node_combo, config, snapshot, NOW)
        self.assertEqual(res_combo["placement"], "local")
        self.assertEqual(res_combo["lane_id"], "codex-local")

        # Without any local lane, host_verify blocks rather than overflowing to remote/cloud.
        config["lanes"]["lanes"] = [l for l in lanes if l["placement"] != "local"]
        res_blocked = route(node, config, snapshot, NOW)
        self.assertEqual(res_blocked["reason"], "no_legal_candidate")
        self.assertIsNone(res_blocked["placement"])
        self.assertIn({"cand": "codex-remote/gpt-5.4", "reason": "local_only"}, res_blocked["excluded"])
        self.assertIn({"cand": "agy-cloud/gemini-2.5-pro", "reason": "local_only"}, res_blocked["excluded"])

    def test_host_verify_with_remote_host_stage_constraint_refused(self):
        ratings = [
            _make_rating("impl-codex", "codex", "openai", "gpt-5.4", priority=0, work_kinds=["host_verify"]),
            _make_rating("impl-agy", "agy", "google", "gemini-2.5-pro", priority=1, work_kinds=["host_verify"]),
        ]
        lanes = [
            _make_lane("codex-remote", "codex", placement="remote-a", priority=0),
            _make_lane("codex-local", "codex", placement="local", priority=5),
        ]
        for work_kinds, constraint in (
            (["host_verify"], "host:remote-a"),
            (["frontend", "host_verify"], "host:vm_pro"),
        ):
            with self.subTest(work_kinds=work_kinds, constraint=constraint):
                node, config, snapshot = _build_fixture(
                    ratings=ratings, lanes=lanes, local_only=False, stage_constraint=constraint,
                )
                node["work_kinds"] = work_kinds
                res = route(node, config, snapshot, NOW)
                self.assertIsNone(res["placement"])
                self.assertEqual(res["reason"], "host_verify_placement_conflict")

        # Compatible local stage constraints still route to local.
        for constraint in ("host:local", "local_only"):
            with self.subTest(compatible_constraint=constraint):
                node, config, snapshot = _build_fixture(
                    ratings=ratings, lanes=lanes, local_only=False, stage_constraint=constraint,
                )
                node["work_kinds"] = ["host_verify"]
                res = route(node, config, snapshot, NOW)
                self.assertEqual(res["placement"], "local")
                self.assertEqual(res["lane_id"], "codex-local")

    def test_non_host_verify_work_kinds_still_allow_remote_egress(self):
        ratings = [
            _make_rating("impl-agy", "agy", "google", "gemini-2.5-pro", priority=0, work_kinds=["frontend"]),
        ]
        lanes = [
            _make_lane("agy-remote", "agy", placement="remote-a", priority=0),
            _make_lane("agy-local", "agy", placement="local", priority=5),
        ]
        node, config, snapshot = _build_fixture(ratings=ratings, lanes=lanes, local_only=False)
        node["work_kinds"] = ["frontend"]
        result = route(node, config, snapshot, NOW, inflight_by_lane={"agy-local": 1})
        self.assertEqual(result["placement"], "remote-a")
        self.assertEqual(result["lane_id"], "agy-remote")

        # Direct egress gate check agrees with route().
        policy = parse_repo_policy(config["repo_policy"])
        stages = parse_stage_register(config["lanes"])
        self.assertTrue(may_egress(parse_node_egress(node, config["lanes"]), policy, stages))
        node["work_kinds"] = ["host_verify"]
        self.assertFalse(may_egress(parse_node_egress(node, config["lanes"]), policy, stages))
        node["work_kinds"] = ["bogus"]
        self.assertFalse(may_egress(parse_node_egress(node, config["lanes"]), policy, stages))

    def test_invalid_node_work_kinds_refused_with_named_reason(self):
        bad_values = [
            [],
            ["unknown_kind"],
            ["frontend", "backend"],
            ["FRONTEND"],
            [" frontend "],
            [""],
            [None],
            [123],
            ["frontend", "frontend"],
            ["plugin", "multi_file", "plugin"],
            "frontend",
            ("frontend",),
            {"frontend": True},
            None,
            123,
            True,
        ]
        for bad in bad_values:
            with self.subTest(node_work_kinds=bad):
                node, config, snapshot = _build_fixture()
                node["work_kinds"] = bad
                result = route(node, config, snapshot, NOW)
                self.assertEqual(result["reason"], "invalid_work_kinds")
                self.assertIsNone(result["placement"])

    def test_invalid_rating_work_kinds_refused_with_named_reason(self):
        bad_values = [
            [],
            ["unknown_kind"],
            ["plugin", "bogus"],
            ["PLUGIN"],
            [" plugin"],
            [""],
            [42],
            ["multi_file", "multi_file"],
            ["host_verify", "frontend", "host_verify"],
            "plugin",
            ("plugin",),
            {"plugin": 1},
            None,
            99,
            False,
        ]
        for bad in bad_values:
            for node_has_wk in (False, True):
                with self.subTest(rating_work_kinds=bad, node_has_wk=node_has_wk):
                    node, config, snapshot = _build_fixture()
                    if node_has_wk:
                        node["work_kinds"] = ["frontend"]
                    # Put invalid work_kinds on a lower-priority rating so it cannot be silently ignored.
                    config["routing"]["ratings"][2]["work_kinds"] = bad
                    result = route(node, config, snapshot, NOW)
                    self.assertEqual(result["reason"], "invalid_work_kinds")
                    self.assertIsNone(result["placement"])
                    self.assertIn({"cand": "impl-agy", "reason": "invalid_work_kinds"}, result["excluded"])

    def test_determinism_same_input_and_token_order(self):
        ratings = [
            _make_rating("impl-codex", "codex", "openai", "gpt-5.4", priority=1),
            _make_rating("impl-grok", "grok", "xai", "grok-4", priority=2, work_kinds=["frontend", "plugin"]),
            _make_rating("impl-agy", "agy", "google", "gemini-2.5-pro", priority=2, work_kinds=["plugin", "multi_file"]),
        ]
        node, config, snapshot = _build_fixture(ratings=ratings)
        node["work_kinds"] = ["plugin", "multi_file"]
        node_before = copy.deepcopy(node)
        config_before = copy.deepcopy(config)
        snapshot_before = copy.deepcopy(snapshot)

        first = route(node, config, snapshot, NOW)
        second = route(node, config, snapshot, NOW)
        self.assertEqual(first, second)
        self.assertEqual(first["agent"], "agy")
        self.assertEqual(node, node_before)
        self.assertEqual(config, config_before)
        self.assertEqual(snapshot, snapshot_before)

        # Reversing token order in node.work_kinds gives the exact same choice.
        node_rev = copy.deepcopy(node)
        node_rev["work_kinds"] = ["multi_file", "plugin"]
        self.assertEqual(route(node_rev, config, snapshot, NOW), first)

        # Reversing rating order in config gives the exact same choice.
        cfg_rev = copy.deepcopy(config)
        cfg_rev["routing"]["ratings"] = list(reversed(cfg_rev["routing"]["ratings"]))
        self.assertEqual(route(node, cfg_rev, snapshot, NOW)["agent"], first["agent"])
        self.assertEqual(route(node, cfg_rev, snapshot, NOW)["account"], first["account"])

    def test_invalid_work_kinds_on_other_task_type_rating_still_refused(self):
        node, config, snapshot = _build_fixture()
        config["routing"]["ratings"].append(
            _make_rating("rev-bad", "agy", "google", "gemini-2.5-pro", priority=0, task_type="review", work_kinds=["bogus"])
        )
        result = route(node, config, snapshot, NOW)
        self.assertEqual(result["reason"], "invalid_work_kinds")
        self.assertIsNone(result["placement"])
        self.assertIn({"cand": "rev-bad", "reason": "invalid_work_kinds"}, result["excluded"])

    def test_invalid_rating_work_kinds_refusal_names_offending_rating_ids(self):
        node, config, snapshot = _build_fixture()
        config["routing"]["ratings"][1]["work_kinds"] = []
        config["routing"]["ratings"].append(
            _make_rating("rev-dup", "agy", "google", "gemini-2.5-pro", priority=0, task_type="review", work_kinds=["plugin", "plugin"])
        )
        result = route(node, config, snapshot, NOW)
        self.assertIsNone(result["placement"])
        self.assertEqual(result["reason"], "invalid_work_kinds")
        self.assertEqual(
            result["excluded"],
            [
                {"cand": "impl-grok", "reason": "invalid_work_kinds"},
                {"cand": "rev-dup", "reason": "invalid_work_kinds"},
            ],
        )

        # Offending rating with missing id falls back to index label rather than empty/None.
        node2, cfg2, snap2 = _build_fixture()
        del cfg2["routing"]["ratings"][2]["id"]
        cfg2["routing"]["ratings"][2]["work_kinds"] = ["bogus"]
        res2 = route(node2, cfg2, snap2, NOW)
        self.assertIsNone(res2["placement"])
        self.assertEqual(res2["reason"], "invalid_work_kinds")
        self.assertEqual(res2["excluded"], [{"cand": "ratings[2]", "reason": "invalid_work_kinds"}])

    def test_empty_work_kinds_list_refused_on_node_and_rating(self):
        node, config, snapshot = _build_fixture()
        node["work_kinds"] = []
        res_node = route(node, config, snapshot, NOW)
        self.assertIsNone(res_node["placement"])
        self.assertEqual(res_node["reason"], "invalid_work_kinds")
        self.assertIsNone(parse_node_egress(node, config["lanes"]))

        node2, cfg2, snap2 = _build_fixture()
        cfg2["routing"]["paid_accounts"] = {"openai": ["acct-paid"]}
        cfg2["routing"]["ratings"][0]["work_kinds"] = []
        res_rating = route(node2, cfg2, snap2, NOW)
        self.assertIsNone(res_rating["placement"])
        self.assertEqual(res_rating["reason"], "invalid_work_kinds")
        self.assertEqual(res_rating["excluded"], [{"cand": "impl-codex", "reason": "invalid_work_kinds"}])
        self.assertIsNone(parse_windows_spec(cfg2["routing"]))
        self.assertIsNone(parse_paid_register(cfg2["routing"]))

    def test_work_kinds_schema_single_definition_and_parse_paths(self):
        self.assertEqual(
            getattr(schema_mod, "ALLOWED_WORK_KINDS", None),
            frozenset({"frontend", "plugin", "multi_file", "host_verify"}),
        )
        self.assertIs(route_mod.ALLOWED_WORK_KINDS, schema_mod.ALLOWED_WORK_KINDS)
        for dup_name in ("_WORK_KINDS_SCHEMA", "_NODE_SCHEMA", "_RATING_SCHEMA", "_ROUTING_SCHEMA"):
            self.assertFalse(hasattr(route_mod, dup_name), f"route.py must not duplicate {dup_name}")
        self.assertIs(schema_mod.NODE["optional"].get("work_kinds"), schema_mod.WORK_KINDS)
        self.assertIs(schema_mod.RATING["optional"].get("work_kinds"), schema_mod.WORK_KINDS)

        node, config, _ = _build_fixture()
        config["routing"].pop("model_tiers", None)
        config["routing"]["paid_accounts"] = {"openai": ["acct-paid"]}

        # Valid work_kinds pass schema.NODE / schema.ROUTING and parse_* helpers.
        node["work_kinds"] = ["frontend", "multi_file"]
        config["routing"]["ratings"][0]["work_kinds"] = ["frontend"]
        self.assertTrue(schema_mod.validate(node, schema_mod.NODE))
        self.assertTrue(schema_mod.validate(config["routing"], schema_mod.ROUTING))
        self.assertIsNotNone(parse_node_egress(node, config["lanes"]))
        self.assertIsNotNone(parse_windows_spec(config["routing"]))
        self.assertIsNotNone(parse_paid_register(config["routing"]))

        # Duplicate and empty work_kinds fail schema and parse_* paths (unique: True, min: 1).
        for bad in ([], ["frontend", "frontend"]):
            with self.subTest(bad_work_kinds=bad):
                bad_node = copy.deepcopy(node)
                bad_node["work_kinds"] = bad
                self.assertFalse(schema_mod.validate(bad_node, schema_mod.NODE))
                self.assertIsNone(parse_node_egress(bad_node, config["lanes"]))

                bad_routing = copy.deepcopy(config["routing"])
                bad_routing["ratings"][0]["work_kinds"] = bad
                self.assertFalse(schema_mod.validate(bad_routing, schema_mod.ROUTING))
                self.assertIsNone(parse_windows_spec(bad_routing))
                self.assertIsNone(parse_paid_register(bad_routing))

    def test_preferred_work_kinds_rating_excluded_by_writer_family(self):
        ratings = [
            _make_rating("rev-agy", "agy", "google", "gemini-2.5-pro", priority=0, task_type="review", work_kinds=["frontend"]),
            _make_rating("rev-codex", "codex", "openai", "gpt-5.4", priority=5, task_type="review"),
        ]
        node, config, snapshot = _build_fixture(ratings=ratings)
        node["type"] = "review"
        node["work_kinds"] = ["frontend"]
        node["writer"] = {
            "actual_family": "google",
            "verified": True,
            "verified_by": "ledger",
            "status": "verified",
        }
        result = route(node, config, snapshot, NOW)
        self.assertEqual(result["agent"], "codex")
        self.assertEqual(result["family"], "openai")
        self.assertIn({"cand": "agy-local/gemini-2.5-pro", "reason": "writer_family"}, result["excluded"])

        # Unverified writer group excluding google also excludes preferred work_kinds rating.
        node_unverified = copy.deepcopy(node)
        node_unverified["writer"] = {"group": "google"}
        res_unverified = route(node_unverified, config, snapshot, NOW)
        self.assertEqual(res_unverified["agent"], "codex")
        self.assertIn({"cand": "agy-local/gemini-2.5-pro", "reason": "writer_family"}, res_unverified["excluded"])

        # When only the writer-family preferred rating exists, route() refuses rather than picking writer family.
        cfg_only = copy.deepcopy(config)
        cfg_only["routing"]["ratings"] = [ratings[0]]
        res_only = route(node, cfg_only, snapshot, NOW)
        self.assertIsNone(res_only["placement"])
        self.assertEqual(res_only["reason"], "no_legal_candidate")
        self.assertIn({"cand": "agy-local/gemini-2.5-pro", "reason": "writer_family"}, res_only["excluded"])

    def test_preferred_work_kinds_rating_with_non_normal_data_level_stays_local_or_blocked(self):
        for data_level in ("phi", "local_only"):
            with self.subTest(data_level=data_level):
                ratings = [
                    _make_rating("impl-agy", "agy", "google", "gemini-2.5-pro", priority=0, work_kinds=["frontend"]),
                    _make_rating("impl-codex", "codex", "openai", "gpt-5.4", priority=5),
                ]
                lanes = [
                    _make_lane("agy-cloud", "agy", placement="agy_cloud", priority=0),
                    _make_lane("codex-local", "codex", placement="local", priority=5),
                ]
                node, config, snapshot = _build_fixture(ratings=ratings, lanes=lanes, local_only=False)
                node["data_level"] = data_level
                node["work_kinds"] = ["frontend"]

                res = route(node, config, snapshot, NOW)
                if data_level == "phi":
                    self.assertIsNone(res["placement"])
                    self.assertEqual(res["reason"], "data_level_phi_no_model")
                    continue
                # Preferred work_kinds rating is cloud-only: must stay local via local fallback.
                self.assertEqual(res["placement"], "local")
                self.assertEqual(res["lane_id"], "codex-local")
                self.assertEqual(res["agent"], "codex")
                self.assertFalse(
                    may_egress(
                        parse_node_egress(node, config["lanes"]),
                        parse_repo_policy(config["repo_policy"]),
                        parse_stage_register(config["lanes"]),
                    )
                )

                # When preferred rating also has a local lane, it picks local, never cloud.
                cfg_both = copy.deepcopy(config)
                cfg_both["lanes"]["lanes"].append(_make_lane("agy-local", "agy", placement="local", priority=5))
                res_both = route(node, cfg_both, snapshot, NOW)
                self.assertEqual(res_both["placement"], "local")
                self.assertEqual(res_both["lane_id"], "agy-local")

                # When no live local lane exists at all, refuse with data_level_local_only.
                cfg_cloud_only = copy.deepcopy(config)
                cfg_cloud_only["lanes"]["lanes"] = [_make_lane("agy-cloud", "agy", placement="agy_cloud", priority=0)]
                res_cloud = route(node, cfg_cloud_only, snapshot, NOW)
                self.assertIsNone(res_cloud["placement"])
                self.assertEqual(res_cloud["reason"], "data_level_local_only")

                # When the only local lane belongs to a disjoint work_kinds rating, block (never escape to cloud).
                cfg_disjoint = copy.deepcopy(config)
                cfg_disjoint["routing"]["ratings"][1]["work_kinds"] = ["plugin"]
                res_disjoint = route(node, cfg_disjoint, snapshot, NOW)
                self.assertIsNone(res_disjoint["placement"])
                self.assertEqual(res_disjoint["reason"], "no_legal_candidate")
                self.assertIn({"cand": "codex-local/gpt-5.4", "reason": "work_kind_mismatch"}, res_disjoint["excluded"])

    def test_paid_gate_preserved_when_ratings_declare_work_kinds(self):
        ratings = [
            _make_rating("impl-codex", "codex", "openai", "gpt-5.4", priority=0, work_kinds=["multi_file"]),
        ]
        accounts = [
            _make_account("codex", "acct-a1", "openai", state="exhausted", paid=False, remaining=0),
            _make_account("codex", "acct-paid", "openai", state="enough", paid=True, remaining=100),
        ]
        node, config, snapshot = _build_fixture(ratings=ratings, accounts=accounts)
        config["routing"]["paid_accounts"] = {"openai": ["acct-paid"]}
        node["work_kinds"] = ["multi_file"]
        result = route(node, config, snapshot, NOW)
        self.assertEqual(result["account"], "acct-paid")

    def test_bundle_assign_respects_work_kinds_preference_and_exclusion(self):
        ratings = [
            _make_rating(
                "impl-codex", "codex", "openai", "gpt-5.4", priority=0,
                extra={"roles": ["writer", "reviewer"], "tiers": ["bounded_fix"]},
            ),
            _make_rating(
                "impl-agy", "agy", "google", "gemini-2.5-pro", priority=5,
                work_kinds=["frontend"],
                extra={"roles": ["writer", "reviewer"], "tiers": ["bounded_fix"]},
            ),
            _make_rating(
                "impl-grok", "grok", "xai", "grok-4", priority=0,
                work_kinds=["plugin"],
                extra={"roles": ["writer", "reviewer"], "tiers": ["bounded_fix"]},
            ),
        ]
        node, config, snapshot = _build_fixture(ratings=ratings)
        config["routing"]["tier_table"] = [{"task_type": "implement", "max_lines": 350, "tier": "bounded_fix"}]
        config["routing"]["model_family"] = [
            {"prefix": "gpt-", "family": "openai"},
            {"prefix": "gemini-", "family": "google"},
            {"prefix": "grok-", "family": "xai"},
        ]
        node["bundle_assign"] = True
        node["size"] = {"estimate_lines": 50}
        node["work_kinds"] = ["frontend"]
        result = route(node, config, snapshot, NOW)
        self.assertEqual(result["writer"]["cand"], "impl-agy")
        self.assertEqual(result["reviewers"][0]["cand"], "impl-codex")
        self.assertIn({"cand": "grok-local/grok-4", "reason": "work_kind_mismatch"}, result["excluded"])


if __name__ == "__main__":
    unittest.main()
