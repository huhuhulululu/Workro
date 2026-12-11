"""Tests for bundle assignment via route() single selection path."""

import copy
import unittest
from itertools import combinations
from unittest.mock import patch

from workro.policy import policy_digest
import workro.route as route_mod
from workro.route import (
    _dedupe_excluded,
    _derive_family_from_model,
    resolve_tier,
    route,
)

BUNDLE_NOW = "2026-12-09T12:00:00+00:00"
_VALID_FAMILIES = frozenset({"openai", "anthropic", "google", "xai", "cursor"})
_AGY_ACCOUNT_GROUPS = ("Gemini Models", "Claude and GPT models")


def _bundle_repo_policy(repos):
    policy = {
        "version": 1,
        "repos": repos,
        "legacy_policy": {"repos": {name: dict(entry) for name, entry in repos.items()}},
    }
    policy["sha256"] = policy_digest(policy)
    return policy


def _account_row(cand, agent, family, group):
    paid = cand.get("paid", False)
    lane_name = "agy" if group in _AGY_ACCOUNT_GROUPS else agent
    row = {
        "lane": lane_name,
        "account": cand.get("account", f"acct-{cand.get('id', 'x')}"),
        "group": group,
        "family": family if family in _VALID_FAMILIES else "google",
        "state": "enough",
        "paid": paid if isinstance(paid, bool) else paid,
        "windows": {"5h": 99, "7d": 99},
    }
    return row


def _pool_to_fixtures(pool, rules, task_type="implement"):
    ratings = []
    lanes = []
    accounts = []
    key_allow = []
    groups = {name: [name] for name in _VALID_FAMILIES}
    account_use_count = {}
    for idx, raw in enumerate(pool):
        cand = dict(raw)
        cid = cand.get("id")
        family = cand.get("family", "google")
        model = cand.get("model", "gemini-2.5-pro")
        raw_group = cand.get("quota_group", "sub-g")
        group = family if raw_group == "sub-g" and family in _VALID_FAMILIES else raw_group
        acct = cand.get("account", f"acct-{cid or idx}")
        account_use_count[acct] = account_use_count.get(acct, 0) + 1
        if account_use_count[acct] > 1 and group not in _AGY_ACCOUNT_GROUPS:
            group = _AGY_ACCOUNT_GROUPS[(account_use_count[acct] - 1) % len(_AGY_ACCOUNT_GROUPS)]
        force_agy = group in _AGY_ACCOUNT_GROUPS
        agent = f"ag-{cid}" if cid is not None else f"ag-missing-{idx}"
        lane_vendor = "agy" if force_agy else cand.get("lane_vendor", "local")
        if group not in groups:
            groups[group] = [family] if family in _VALID_FAMILIES else ["google"]
        rating = {
            "source": "owner line",
            "task_type": task_type,
            "agent": agent,
            "family": family,
            "group": group,
            "model": model,
            "effort": "high",
            "priority": cand.get("priority", 10),
            "roles": cand.get("roles", ["writer", "reviewer"]),
            "tiers": cand.get("tiers", ["bounded_fix", "block_impl", "review_std"]),
            "lane_vendor": lane_vendor,
        }
        if cid is not None:
            rating["id"] = cid
        if "metered" in cand:
            rating["metered"] = cand["metered"]
        ratings.append(rating)
        lane_entry = {
            "id": f"lane-{cid or idx}",
            "agent": agent,
            "placement": "agy_cloud" if force_agy else "local",
            "status": "live",
            "entry": "entry",
            "submit_point": "submit",
            "probe": "probe",
            "reject_codes": ["blocked"],
            "key": "bundle-key",
        }
        if force_agy:
            lane_entry["account_lane"] = "agy"
        lanes.append(lane_entry)
        accounts.append(_account_row({**cand, "account": acct}, agent, family, group))
        key_allow.append({
            "key": "bundle-key",
            "account": acct,
            "model": model,
            "allowed": True,
        })
    routing = dict(rules)
    routing["groups"] = {**groups, **routing.get("groups", {})}
    routing["group_members"] = routing.get("group_members", {})
    routing["ratings"] = ratings
    paid_candidates = [c for c in pool if isinstance(c, dict) and c.get("paid") is True]
    if paid_candidates:
        paid_accts = [c.get("account", f"acct-{c.get('id', 'paid')}") for c in paid_candidates]
        paid_group = paid_candidates[0].get("quota_group", "paid-oai")
        routing["paid_accounts"] = {paid_group: paid_accts}
        sub_acct = "acct-sub-exhausted"
        paid_id = paid_candidates[0].get("id", "paid")
        routing["group_members"] = {paid_group: [sub_acct]}
        routing["groups"].setdefault(paid_group, ["openai"])
        accounts.append({
            "lane": f"ag-{paid_id}",
            "account": sub_acct,
            "group": paid_group,
            "family": "openai",
            "state": "exhausted",
            "paid": False,
            "windows": {"5h": 0, "7d": 0},
        })
    map_lanes = {}
    for acct in accounts:
        lane = acct.get("lane")
        if isinstance(lane, str) and lane not in map_lanes:
            map_lanes[lane] = {"required_windows": ["5h", "7d"]}
    return {
        "routing": routing,
        "lanes": {
            "stages": [{"name": "bundle-stage", "placement_constraint": "any"}],
            "lanes": lanes,
        },
        "limits": {
            "freshness_s": {"value": 86400},
            "local_workers": {"value": [2, 3]},
            "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}},
            "external_procs": {"value": 12},
        },
        "repo_policy": _bundle_repo_policy({"bundle-repo": {"local_only": False}}),
        "readings_map": {"lanes": map_lanes, "providers": {}, "valid": True},
    }, {
        "taken_at": BUNDLE_NOW,
        "accounts": accounts,
        "key_allow": key_allow,
        "local": {"state": "enough"},
    }


def _task_to_node(task):
    node = {
        "id": "bundle-test",
        "repo": "bundle-repo",
        "bundle_assign": True,
        "type": task["type"],
        "risk": task.get("risk", "normal"),
        "round": task.get("round", 1),
        "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
        "stage": "bundle-stage",
    }
    if task.get("type") == "review":
        node["writer"] = {"group": "xai"}
    if "size" in task:
        node["size"] = task["size"]
    if "prior_writer_family" in task:
        node["prior_writer_family"] = task["prior_writer_family"]
    for key in ("submit_state", "status", "unknown_submitted"):
        if key in task:
            node[key] = task[key]
    return node


def build_bundle(task, pool, rules):
    """Exercise bundle selection through route()'s gated candidate list."""
    config, snapshot = _pool_to_fixtures(pool, rules, task_type=task.get("type", "implement"))
    raw = route(_task_to_node(task), config, snapshot, BUNDLE_NOW)
    if raw.get("reason"):
        return {"ok": False, "reason": raw["reason"], "excluded": raw.get("excluded", [])}
    return {
        "ok": True,
        "writer": raw["writer"],
        "reviewers": raw["reviewers"],
        "final_round_rescue": raw.get("final_round_rescue"),
        "fallback": raw["fallback"],
    }


# Equivalent mutations documented for stacked-guard cases (rule 4+5 stack on paid).
MUTATION_RULE1_SKIP_TIER = "resolve_tier always returns tier table first match without size bounds"
MUTATION_RULE3_ALLOW_SAME_FAMILY = "reviewer picker skips family != writer check"
MUTATION_RULE4_ACCEPT_MISSING_FAMILY = "_candidate_family treats empty as valid"
MUTATION_RULE5_ALLOW_ALL_PAID = "_paid_allowed returns True for any paid candidate"
MUTATION_RULE5_CROSS_FAMILY_ALLOW = "paid_allow matches only model_prefix, ignores family"
MUTATION_RULE6_SKIP_RESCUE_FAMILY = "round 3 writer chosen without prior_family constraint"
MUTATION_RULE7_UNKNOWN_OK = "unknown_submitted submit_state builds bundle"
MUTATION_RULE7_RELAX_FALLBACK = "fallback alternates skip reviewer family constraint"
MUTATION_RULE1_DROP_MAX_LINES = "resolve_tier skips max_lines upper bound"
MUTATION_RULE3_DROP_ACCOUNT_DUP = "_bundle_validate_topology / _bundle_reviewer_combos skip duplicate account check"
MUTATION_RULE5_DROP_MODEL_PREFIX = "_paid_allowed skips model_prefix prefix match"
MUTATION_RULE5_DROP_ALLOW_FAMILY = "_paid_allowed skips entry_family != family check"
MUTATION_RULE5_DROP_PAID_FLAG = "_paid_flags accepts non-bool paid/metered"
MUTATION_RULE3_PRIOR_FAMILY = "round 3 accepts unknown prior_writer_family"
MUTATION_G10_UNKNOWN_FIELD = "unknown_submitted only checks submit_state"
MUTATION_METERED_ALLOW = "_paid_allowed treats metered=True without allow as allowed"
MUTATION_METERED_FLAG = "_paid_flags accepts metered='true'"
MUTATION_ACCOUNT_UNKNOWN = "_valid_account accepts account 'unknown'"
MUTATION_TIER_BOUNDED_NO_SIZE = "resolve_tier matches bounded entry without estimate_lines"
MUTATION_RESCUE_BEFORE_REVIEW = "round 3 falls through to insufficient_reviewers without rescue writers"
MUTATION_MULTI_PREFIX_UNIQUE = "_derive_family_from_model rejects ambiguous prefix families"


def synth_rules():
    return {
        "tier_table": [
            {"task_type": "implement", "max_lines": 350, "tier": "bounded_fix"},
            {"task_type": "implement", "min_lines": 351, "tier": "block_impl"},
            {"task_type": "review", "tier": "review_std"},
        ],
        "paid_allow": [
            {"family": "openai", "quota_group": "paid-oai", "model_prefix": "gpt-"},
        ],
        "model_family": [
            {"prefix": "gemini-", "family": "google"},
            {"prefix": "gpt-", "family": "openai"},
            {"prefix": "claude-", "family": "anthropic"},
            {"prefix": "grok-", "family": "xai"},
            {"prefix": "composer-", "family": "cursor"},
        ],
    }


_FAMILY_DEFAULT_MODEL = {
    "google": "gemini-2.5-pro",
    "openai": "gpt-5.4",
    "anthropic": "claude-sonnet",
    "xai": "grok-4",
    "cursor": "composer-2.5",
}


def cand(cid, **kw):
    family = kw.get("family", "google")
    base = {
        "id": cid,
        "family": family,
        "account": "acct-" + cid,
        "model": _FAMILY_DEFAULT_MODEL.get(family, "gemini-2.5-pro"),
        "lane_vendor": "local",
        "paid": False,
        "quota_group": "sub-g",
        "tiers": ["bounded_fix", "block_impl", "review_std"],
        "roles": ["writer", "reviewer"],
        "priority": 10,
    }
    base.update(kw)
    if "family" in kw and "model" not in kw:
        base["model"] = _FAMILY_DEFAULT_MODEL.get(base["family"], base["model"])
    return base


def base_task(**overrides):
    task = {
        "type": "implement",
        "risk": "normal",
        "size": {"estimate_lines": 120},
        "round": 1,
    }
    task.update(overrides)
    return task


def base_pool():
    return [
        cand("w-google", family="google", roles=["writer"], priority=0),
        cand("w-xai", family="xai", roles=["writer"], priority=1, model="grok-4", lane_vendor="remote"),
        cand("r-openai", family="openai", roles=["reviewer"], priority=0, model="gpt-5.4", lane_vendor="codex"),
        cand("r-anthropic", family="anthropic", roles=["reviewer"], priority=1, model="claude-sonnet", lane_vendor="agy"),
    ]


class TierTableTest(unittest.TestCase):
    """Rule 1: task tier by type and size via rules table."""

    def test_bounded_fix_vs_block_impl_tiers(self):
        rules = synth_rules()
        fix_task = base_task(size={"estimate_lines": 300})
        block_task = base_task(size={"estimate_lines": 500})
        self.assertEqual(resolve_tier(fix_task, rules)[0], "bounded_fix")
        self.assertEqual(resolve_tier(block_task, rules)[0], "block_impl")

    def test_rule1_guard_removal_tier_ignored_for_size(self):
        # Mutation: MUTATION_RULE1_SKIP_TIER — drop max_lines check → 500-line task resolves bounded_fix.
        rules = synth_rules()
        task = base_task(size={"estimate_lines": 500})
        pool = [
            cand("w-fix", family="google", tiers=["bounded_fix"], roles=["writer"], priority=0),
            cand("w-block", family="xai", tiers=["block_impl"], roles=["writer"], priority=1),
            cand("r-openai", family="openai", roles=["reviewer"]),
        ]
        ok = build_bundle(task, pool, rules)
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["cand"], "w-block")
        # If guard removed and tier always bounded_fix, writer would be w-fix → test fails.

    def test_rule1_guard_removal_max_lines_only_table(self):
        # Mutation: MUTATION_RULE1_DROP_MAX_LINES — 500-line task would match bounded_fix.
        rules = {
            "tier_table": [{"task_type": "implement", "max_lines": 350, "tier": "bounded_fix"}],
            "paid_allow": [],
            "model_family": synth_rules()["model_family"],
        }
        task = base_task(size={"estimate_lines": 500})
        pool = [
            cand("w-fix", family="google", tiers=["bounded_fix"], roles=["writer"]),
            cand("r-openai", family="openai", roles=["reviewer"]),
        ]
        result = build_bundle(task, pool, rules)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "unknown_task_tier")

    def test_different_tier_picks_different_writer(self):
        rules = synth_rules()
        task = base_task(size={"estimate_lines": 280})
        pool = base_pool()
        for c in pool:
            if c["id"] == "w-google":
                c["tiers"] = ["bounded_fix"]
            if c["id"] == "w-xai":
                c["tiers"] = ["block_impl"]
        ok = build_bundle(task, pool, rules)
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["cand"], "w-google")


class ServedFamilyTest(unittest.TestCase):
    """Rule 2 / G6: family is served model family via model_family map, not lane vendor."""

    def test_agy_lane_serves_anthropic_family(self):
        task = base_task()
        pool = [
            cand("w-anth", family="anthropic", model="claude-sonnet", lane_vendor="agy",
                 roles=["writer"], priority=0),
            cand("r-openai", family="openai", roles=["reviewer"], priority=0),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["family"], "anthropic")
        self.assertEqual(ok["writer"]["lane_vendor"], "agy")
        self.assertEqual(ok["reviewers"][0]["family"], "openai")

    def test_g6_declared_family_must_match_derived_model_family(self):
        task = base_task()
        pool = [
            cand("w-bad", family="google", model="claude-sonnet", roles=["writer"], priority=0),
            cand("w-good", family="anthropic", model="claude-sonnet", roles=["writer"], priority=1),
            cand("r-openai", family="openai", roles=["reviewer"]),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["cand"], "w-good")

    def test_g6_same_served_family_writer_and_reviewer_refused(self):
        task = base_task(risk="normal")
        pool = [
            cand("w-anth", family="anthropic", model="claude-sonnet", roles=["writer"], priority=0),
            cand("r-anth", family="anthropic", model="claude-opus", lane_vendor="agy",
                 roles=["reviewer"], priority=0),
            cand("r-openai", family="openai", roles=["reviewer"], priority=1),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["reviewers"][0]["family"], "openai")


class ReviewerTopologyTest(unittest.TestCase):
    """Rule 3: reviewer count and family/account constraints."""

    def test_writer_lane_priority_beats_rating_priority(self):
        config, snapshot = _pool_to_fixtures(base_pool(), synth_rules())
        for lane in config["lanes"]["lanes"]:
            lane["priority"] = 0 if lane["id"] == "lane-w-xai" else 1
        result = route(_task_to_node(base_task()), config, snapshot, BUNDLE_NOW)
        self.assertEqual(result["writer"]["cand"], "w-xai")

    def test_normal_risk_one_cross_family_reviewer(self):
        ok = build_bundle(base_task(risk="normal"), base_pool(), synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(len(ok["reviewers"]), 1)
        self.assertNotEqual(ok["reviewers"][0]["family"], ok["writer"]["family"])

    def test_high_risk_two_distinct_families_and_accounts(self):
        task = base_task(risk="high")
        pool = base_pool()
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(len(ok["reviewers"]), 2)
        fams = {r["family"] for r in ok["reviewers"]}
        accts = {r["account"] for r in ok["reviewers"]}
        self.assertEqual(len(fams), 2)
        self.assertEqual(len(accts), 2)
        self.assertNotIn(ok["writer"]["family"], fams)

    def test_high_risk_refuses_when_only_same_family_reviewers(self):
        task = base_task(risk="high")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("r-g1", family="openai", roles=["reviewer"], priority=0, account="acct-r1"),
            cand("r-g2", family="openai", roles=["reviewer"], priority=1, account="acct-r2"),
        ]
        result = build_bundle(task, pool, synth_rules())
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "insufficient_reviewers")

    def test_high_risk_refuses_reviewers_sharing_account(self):
        task = base_task(risk="high")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("r-o", family="openai", roles=["reviewer"], priority=0, account="acct-shared",
                 quota_group="Gemini Models", lane_vendor="agy"),
            cand("r-a", family="anthropic", roles=["reviewer"], priority=1, account="acct-shared",
                 quota_group="Claude and GPT models", lane_vendor="agy"),
        ]
        config, snapshot = _pool_to_fixtures(pool, synth_rules())
        gated = route(_task_to_node(task), config, snapshot, BUNDLE_NOW)
        self.assertEqual(gated.get("reason"), "insufficient_reviewers")
        self.assertFalse(any(e.get("reason") == "invalid_account" for e in gated.get("excluded", [])))
        result = build_bundle(task, pool, synth_rules())
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "insufficient_reviewers")

    def test_rule3_guard_removal_shared_account_reviewer(self):
        # Mutation: MUTATION_RULE3_DROP_ACCOUNT_DUP — lax account dedup would build a bundle.
        task = base_task(risk="high")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("r-o", family="openai", roles=["reviewer"], priority=0, account="acct-shared",
                 quota_group="Gemini Models", lane_vendor="agy"),
            cand("r-a", family="anthropic", roles=["reviewer"], priority=1, account="acct-shared",
                 quota_group="Claude and GPT models", lane_vendor="agy"),
        ]

        def _combos_skip_account_dedup(pool_in, needed, writer):
            writer_fam = writer.get("family")
            combos = []
            if needed > len(pool_in):
                return combos
            for combo in combinations(pool_in, needed):
                fams = [item.get("family") for item in combo]
                if len(set(fams)) != needed or writer_fam in fams:
                    continue
                combos.append(combo)
            combos.sort(key=lambda combo: tuple(route_mod._bundle_sort_key(item) for item in combo))
            return combos

        def _validate_skip_account_dedup(writer_cand, reviewer_cands, risk, prior_family, round_num):
            writer_fam = writer_cand.get("family")
            writer_slot = route_mod._bundle_slot(writer_cand)
            if writer_slot is None:
                return False
            if round_num == 3 and prior_family is not None and writer_fam == prior_family:
                return False
            if len(reviewer_cands) != route_mod._bundle_needed_reviewer_count(risk):
                return False
            seen_slots = {writer_slot}
            seen_families = {writer_fam}
            for reviewer in reviewer_cands:
                rev_slot = route_mod._bundle_slot(reviewer)
                rev_fam = reviewer.get("family")
                if rev_slot is None or rev_slot in seen_slots:
                    return False
                if rev_fam in seen_families:
                    return False
                seen_slots.add(rev_slot)
                seen_families.add(rev_fam)
            return True

        with patch.object(route_mod, "_bundle_reviewer_combos", _combos_skip_account_dedup), patch.object(
            route_mod, "_bundle_validate_topology", _validate_skip_account_dedup
        ):
            ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(len(ok["reviewers"]), 2)
        self.assertEqual({r["account"] for r in ok["reviewers"]}, {"acct-shared"})

    def test_rule3_guard_removal_same_family_reviewer(self):
        # Mutation: MUTATION_RULE3_ALLOW_SAME_FAMILY — would pick google reviewer for google writer.
        task = base_task(risk="normal")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("r-g", family="google", roles=["reviewer"], priority=0),
            cand("r-o", family="openai", roles=["reviewer"], priority=1),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["reviewers"][0]["family"], "openai")
        # Without guard, r-g (priority 0) would be chosen → test fails.


class MissingFamilyTest(unittest.TestCase):
    """Rule 4: unknown/missing family excludes candidate (fail closed)."""

    def test_missing_family_excluded(self):
        task = base_task()
        pool = [
            cand("w-bad", family="", roles=["writer"], priority=0),
            cand("w-good", family="google", roles=["writer"], priority=1),
            cand("r-openai", family="openai", roles=["reviewer"]),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["cand"], "w-good")
        result = build_bundle(task, [pool[0], pool[2]], synth_rules())
        self.assertFalse(result["ok"])
        self.assertTrue(any(e["reason"] in ("missing_family", "invalid_family") for e in result["excluded"]))

    def test_rule4_guard_removal_empty_family_accepted(self):
        # Mutation: MUTATION_RULE4_ACCEPT_MISSING_FAMILY
        task = base_task()
        pool = [
            cand("w-bad", family="unknown", roles=["writer"], priority=0),
            cand("r-openai", family="openai", roles=["reviewer"]),
        ]
        result = build_bundle(task, pool, synth_rules())
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "no_writer_candidate")


class PaidAllowTest(unittest.TestCase):
    """Rule 5: paid/metered excluded unless allow triple matches."""

    def test_paid_excluded_by_default(self):
        task = base_task()
        pool = [
            cand("w-paid", family="openai", paid=True, quota_group="paid-other",
                 model="gpt-5.4", roles=["writer"], priority=0),
            cand("w-free", family="google", roles=["writer"], priority=1),
            cand("r-anthropic", family="anthropic", roles=["reviewer"]),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["cand"], "w-free")

    def test_paid_allowed_when_triple_matches(self):
        task = base_task()
        pool = [
            cand("w-paid", family="openai", paid=True, quota_group="paid-oai",
                 model="gpt-5.4", roles=["writer"], priority=0),
            cand("w-free", family="google", roles=["writer"], priority=1),
            cand("r-anthropic", family="anthropic", roles=["reviewer"]),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["cand"], "w-paid")

    def test_allow_entry_for_one_family_does_not_admit_another(self):
        task = base_task()
        pool = [
            cand("w-xai-paid", family="xai", paid=True, quota_group="paid-oai",
                 model="gpt-imposter", roles=["writer"], priority=0),
            cand("w-free", family="google", roles=["writer"], priority=1),
            cand("r-anthropic", family="anthropic", roles=["reviewer"]),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["cand"], "w-free")
        # Mutation: MUTATION_RULE5_CROSS_FAMILY_ALLOW — xai paid would win priority 0.

    def test_rule5_guard_removal_model_prefix_mismatch(self):
        # Stacked: family_mismatch fires before paid_allow; see test_rule5_guard_model_prefix_only.
        task = base_task()
        pool = [
            cand("w-paid", family="openai", paid=True, quota_group="paid-oai",
                 model="claude-sonnet", roles=["writer"], priority=0),
            cand("w-free", family="google", roles=["writer"], priority=1),
            cand("r-anthropic", family="anthropic", roles=["reviewer"]),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["cand"], "w-free")

    def test_rule5_guard_model_prefix_only_rejects(self):
        # Mutation: MUTATION_RULE5_DROP_MODEL_PREFIX (routing_rules.py:136) — w allowed as writer.
        task = base_task()
        rules = copy.deepcopy(synth_rules())
        rules["paid_allow"][0]["model_prefix"] = "gpt-5"
        pool = [
            cand("w", family="openai", model="gpt-other", paid=True, quota_group="paid-oai",
                 roles=["writer"], priority=0),
            cand("r-a", family="anthropic", roles=["reviewer"]),
        ]
        result = build_bundle(task, pool, rules)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "no_writer_candidate")
        self.assertEqual(
            [e for e in result["excluded"] if e["reason"] == "paid_not_allowed"],
            [{"cand": "w", "reason": "paid_not_allowed"}],
        )

    def test_rule5_guard_allow_family_only_rejects(self):
        # Mutation: MUTATION_RULE5_DROP_ALLOW_FAMILY (routing_rules.py:132) — w allowed as writer.
        task = base_task()
        rules = copy.deepcopy(synth_rules())
        rules["paid_allow"] = [
            {"family": "google", "quota_group": "paid-oai", "model_prefix": "gpt-"},
        ]
        pool = [
            cand("w", family="openai", model="gpt-other", paid=True, quota_group="paid-oai",
                 roles=["writer"], priority=0),
            cand("r-a", family="anthropic", roles=["reviewer"]),
        ]
        result = build_bundle(task, pool, rules)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "no_writer_candidate")
        self.assertEqual(
            [e for e in result["excluded"] if e["reason"] == "paid_not_allowed"],
            [{"cand": "w", "reason": "paid_not_allowed"}],
        )

    def test_metered_without_allow_excluded(self):
        # Mutation: MUTATION_METERED_ALLOW
        task = base_task()
        rules = {
            "tier_table": synth_rules()["tier_table"],
            "paid_allow": [],
            "model_family": synth_rules()["model_family"],
        }
        pool = [
            cand("w", family="openai", model="gpt-other", metered=True, quota_group="paid-oai",
                 roles=["writer"], priority=0),
            cand("r-a", family="anthropic", roles=["reviewer"]),
        ]
        result = build_bundle(task, pool, rules)
        self.assertFalse(result["ok"])
        self.assertEqual(
            [e for e in result["excluded"] if e["reason"] == "paid_not_allowed"],
            [{"cand": "w", "reason": "paid_not_allowed"}],
        )

    def test_metered_non_bool_invalid_paid_flag(self):
        # Mutation: MUTATION_METERED_FLAG
        task = base_task()
        pool = [
            cand("w", family="openai", model="gpt-other", metered="true", quota_group="paid-oai",
                 roles=["writer"], priority=0),
            cand("r-a", family="anthropic", roles=["reviewer"]),
        ]
        result = build_bundle(task, pool, synth_rules())
        self.assertFalse(result["ok"])
        self.assertTrue(any(e["cand"] == "w" and e["reason"] == "invalid_paid_flag"
                            for e in result["excluded"]))

    def test_rule5_guard_removal_paid_always_allowed(self):
        # Mutation: MUTATION_RULE5_ALLOW_ALL_PAID
        task = base_task()
        pool = [
            cand("w-paid", family="openai", paid=True, quota_group="wrong",
                 model="gpt-5.4", roles=["writer"], priority=0),
            cand("r-anthropic", family="anthropic", roles=["reviewer"]),
        ]
        result = build_bundle(task, pool, synth_rules())
        self.assertFalse(result["ok"])
        # Paid writer excluded → only reviewer left → no writer.


class FinalRoundRescueTest(unittest.TestCase):
    """Rule 6: round 3 rescue writer from different prior family; round > 3 refuses."""

    def test_round3_rescue_different_family(self):
        task = base_task(round=3, prior_writer_family="google", size={"estimate_lines": 300})
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("w-x", family="xai", roles=["writer"], priority=1),
            cand("r-openai", family="openai", roles=["reviewer"]),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["family"], "xai")
        self.assertIsNotNone(ok["final_round_rescue"])
        self.assertEqual(ok["final_round_rescue"]["family"], "xai")
        self.assertNotEqual(ok["final_round_rescue"]["family"], "google")

    def test_round3_refuses_without_cross_family_rescue(self):
        task = base_task(round=3, prior_writer_family="google")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("r-openai", family="openai", roles=["reviewer"]),
        ]
        result = build_bundle(task, pool, synth_rules())
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "insufficient_rescue_writer")

    def test_round_over_3_refuses(self):
        task = base_task(round=4)
        result = build_bundle(task, base_pool(), synth_rules())
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "round_limit")

    def test_rule6_guard_removal_rescue_same_family(self):
        # Mutation: MUTATION_RULE6_SKIP_RESCUE_FAMILY
        task = base_task(round=3, prior_writer_family="google")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("r-o", family="openai", roles=["reviewer"]),
            cand("r-a", family="anthropic", roles=["reviewer"], priority=1),
        ]
        # If rescue guard removed, w-g would be writer; test expects refusal with only google writers.
        result = build_bundle(task, pool, synth_rules())
        self.assertFalse(result["ok"])


class CombinatorialSearchTest(unittest.TestCase):
    """G8: bundle search tries later writers/reviewer combos after greedy traps."""

    def test_g8_trap_skips_blocked_top_priority_writer(self):
        task = base_task(risk="normal")
        pool = [
            cand("w-o", family="openai", roles=["writer"], priority=0),
            cand("w-g", family="google", roles=["writer"], priority=1),
            cand("r-o", family="openai", roles=["reviewer"], priority=0),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["cand"], "w-g")
        self.assertEqual(ok["reviewers"][0]["cand"], "r-o")

    def test_g8_trap_high_risk_finds_second_writer(self):
        task = base_task(risk="high")
        pool = [
            cand("w-o", family="openai", roles=["writer"], priority=0, account="acct-block",
                 quota_group="Gemini Models", lane_vendor="agy"),
            cand("w-g", family="google", roles=["writer"], priority=1),
            cand("r-a", family="anthropic", roles=["reviewer"], priority=0, account="acct-block",
                 quota_group="Claude and GPT models", lane_vendor="agy"),
            cand("r-x", family="xai", roles=["reviewer"], priority=1),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["cand"], "w-g")
        self.assertEqual(len(ok["reviewers"]), 2)


class AccountAndTierValidationTest(unittest.TestCase):
    """G4/G5 structural validation."""

    def test_g4_invalid_account_excluded(self):
        task = base_task()
        pool = [
            cand("w-bad", account="  padded  ", roles=["writer"], priority=0),
            cand("w-good", roles=["writer"], priority=1),
            cand("r-openai", family="openai", roles=["reviewer"]),
        ]
        result = build_bundle(task, [pool[0], pool[2]], synth_rules())
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "readings_invalid")

    def test_g5_missing_size_refuses_bounded_implement(self):
        # Mutation: MUTATION_TIER_BOUNDED_NO_SIZE — bounded_fix would match without lines.
        task = base_task()
        del task["size"]
        result = build_bundle(task, base_pool(), synth_rules())
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "unknown_task_tier")

    def test_g5_missing_size_allowed_for_unbounded_review(self):
        task = {"type": "review", "risk": "normal", "round": 1}
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("r-o", family="openai", roles=["reviewer"], priority=0),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(resolve_tier(task, synth_rules())[0], "review_std")

    def test_g5_malformed_size_refuses(self):
        task = base_task(size={"estimate_lines": "120"})
        result = build_bundle(task, base_pool(), synth_rules())
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "unknown_task_tier")

    def test_g4_account_unknown_invalid(self):
        # Mutation: MUTATION_ACCOUNT_UNKNOWN
        task = base_task()
        pool = [
            cand("w-bad", account="unknown", roles=["writer"], priority=0),
            cand("w-good", roles=["writer"], priority=1),
            cand("r-o", family="openai", roles=["reviewer"]),
        ]
        result = build_bundle(task, [pool[0], pool[2]], synth_rules())
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "readings_invalid")

    def test_g5_tier_ambiguous_on_overlap(self):
        task = base_task(size={"estimate_lines": 300})
        rules = {
            "tier_table": [
                {"task_type": "implement", "max_lines": 350, "tier": "bounded_fix"},
                {"task_type": "implement", "max_lines": 400, "tier": "review_std"},
            ],
            "paid_allow": [],
            "model_family": synth_rules()["model_family"],
        }
        result = build_bundle(task, base_pool(), rules)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "tier_ambiguous")


class RoundThreeAndFlagsTest(unittest.TestCase):
    """G3/G7/G10."""

    def test_g3_invalid_prior_writer_family_refused(self):
        for bad_prior in ("unknown", "UNKNOWN", "", "bogus"):
            task = base_task(round=3, prior_writer_family=bad_prior)
            result = build_bundle(task, base_pool(), synth_rules())
            self.assertFalse(result["ok"])
            self.assertEqual(result["reason"], "missing_prior_writer_family")

    def test_rule3_guard_prior_family_round3(self):
        task = base_task(round=3, prior_writer_family="google")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("w-x", family="xai", model="grok-4", roles=["writer"], priority=1),
            cand("r-openai", family="openai", roles=["reviewer"]),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["family"], "xai")

    def test_g7_invalid_paid_flag_excluded(self):
        task = base_task()
        pool = [
            cand("w-bad", metered="yes", roles=["writer"], priority=0),
            cand("w-good", roles=["writer"], priority=1),
            cand("r-openai", family="openai", roles=["reviewer"]),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["cand"], "w-good")

    def test_rule5_guard_invalid_paid_flag_type(self):
        task = base_task()
        pool = [
            cand("w-bad", metered=1, roles=["writer"], priority=0),
            cand("r-openai", family="openai", roles=["reviewer"]),
        ]
        result = build_bundle(task, pool, synth_rules())
        self.assertFalse(result["ok"])
        self.assertTrue(any(e["reason"] == "invalid_paid_flag" for e in result["excluded"]))

    def test_g10_unknown_submitted_variants(self):
        pool = base_pool()
        for task in (
            base_task(submit_state="unknown_submitted"),
            base_task(unknown_submitted=True),
            base_task(status="unknown_submitted"),
        ):
            result = build_bundle(task, pool, synth_rules())
            self.assertFalse(result["ok"])
            self.assertEqual(result["reason"], "unknown_submitted")

    def test_g10_invalid_unknown_submitted_field_values(self):
        pool = base_pool()
        for task in (
            base_task(submit_state=True),
            base_task(unknown_submitted="true"),
        ):
            result = build_bundle(task, pool, synth_rules())
            self.assertFalse(result["ok"])
            self.assertEqual(result["reason"], "invalid_task")

    def test_g10_normal_status_and_submit_state_allowed(self):
        pool = base_pool()
        for task in (
            base_task(status="idle", submit_state="normal"),
            base_task(status="pending", submit_state="submitted"),
        ):
            result = build_bundle(task, pool, synth_rules())
            self.assertTrue(result["ok"], msg=str(task))

    def test_rule6_guard_insufficient_rescue_before_reviewers(self):
        # Mutation: MUTATION_RESCUE_BEFORE_REVIEW
        task = base_task(round=3, prior_writer_family="google")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("r-o", family="openai", roles=["reviewer"]),
        ]
        result = build_bundle(task, pool, synth_rules())
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "insufficient_rescue_writer")

    def test_g10_id_collision_refuses(self):
        task = base_task()
        pool = [
            cand("dup", family="google", roles=["writer"], priority=0, account="acct-dup-w"),
            cand("dup", family="xai", model="grok-4", roles=["reviewer"], priority=0, account="acct-dup-r"),
        ]
        result = build_bundle(task, pool, synth_rules())
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "id_collision")

    def test_g10_missing_id_excluded(self):
        task = base_task()
        pool = [
            {"family": "google", "account": "acct-noid", "model": "gemini-2.5-pro",
             "roles": ["writer"], "tiers": ["bounded_fix"], "priority": 0},
            cand("w-good", roles=["writer"], priority=1),
            cand("r-openai", family="openai", roles=["reviewer"]),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["cand"], "w-good")


class FallbackExclusionTest(unittest.TestCase):
    """G1/G2: fallback excludes all assigned ids/families/accounts."""

    def test_g2_dual_role_reviewer_not_in_writer_fallback(self):
        task = base_task(risk="normal")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("dual", family="openai", roles=["writer", "reviewer"], priority=1),
            cand("r-a", family="anthropic", roles=["reviewer"], priority=5),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["cand"], "w-g")
        self.assertEqual(ok["reviewers"][0]["cand"], "dual")
        writer_fb_ids = {alt["cand"] for alt in ok["fallback"]["writer"]}
        self.assertNotIn("dual", writer_fb_ids)

    def test_rule7_round3_writer_fallback_excludes_prior_family(self):
        task = base_task(round=3, prior_writer_family="google", risk="normal")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("w-x", family="xai", roles=["writer"], priority=1),
            cand("w-a", family="anthropic", roles=["writer"], priority=2),
            cand("r-o", family="openai", roles=["reviewer"], priority=0),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        prior = task["prior_writer_family"]
        for alt in ok["fallback"]["writer"]:
            self.assertNotEqual(alt["family"], prior)

    def test_rule7_writer_fallback_excludes_shared_account_with_assigned(self):
        task = base_task(risk="normal")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0, account="acct-w",
                 quota_group="Gemini Models", lane_vendor="agy"),
            cand("w-x", family="xai", roles=["writer"], priority=1, account="acct-w",
                 quota_group="Claude and GPT models", lane_vendor="agy"),
            cand("r-o", family="openai", roles=["reviewer"], priority=0),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        writer_fb_accounts = {alt["account"] for alt in ok["fallback"]["writer"]}
        self.assertNotIn(ok["writer"]["account"], writer_fb_accounts)

    def test_rule7_reviewer_fallback_excludes_shared_account_with_assigned(self):
        task = base_task(risk="high")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0, account="acct-w"),
            cand("r-o", family="openai", roles=["reviewer"], priority=0, account="acct-shared",
                 quota_group="Gemini Models", lane_vendor="agy"),
            cand("r-a", family="anthropic", roles=["reviewer"], priority=1, account="acct-r1"),
            cand("r-alt", family="xai", roles=["reviewer"], priority=2, account="acct-shared",
                 quota_group="Claude and GPT models", lane_vendor="agy"),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        slot1_fb_ids = {alt["cand"] for alt in ok["fallback"]["reviewers"][1]}
        self.assertNotIn("r-alt", slot1_fb_ids)

    def test_g1_reviewer_fallback_excludes_other_slot_ids(self):
        task = base_task(risk="high")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("r-o", family="openai", roles=["reviewer"], priority=0),
            cand("r-a", family="anthropic", roles=["reviewer"], priority=1),
            cand("r-x", family="xai", model="grok-4", roles=["reviewer"], priority=2),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        slot0_ids = {alt["cand"] for alt in ok["fallback"]["reviewers"][0]}
        self.assertNotIn(ok["reviewers"][1]["cand"], slot0_ids)


class FallbackAndUnknownSubmittedTest(unittest.TestCase):
    """Rule 7: fallback chains and unknown_submitted refusal."""

    def test_unknown_submitted_refuses(self):
        task = base_task(submit_state="unknown_submitted")
        result = build_bundle(task, base_pool(), synth_rules())
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "unknown_submitted")

    def test_writer_fallback_excludes_reviewer_family_f1(self):
        task = base_task(risk="normal")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("w-o", family="openai", roles=["writer"], priority=1),
            cand("r-o", family="openai", roles=["reviewer"], priority=0),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["cand"], "w-g")
        self.assertEqual(ok["reviewers"][0]["family"], "openai")
        writer_fb_fams = {alt["family"] for alt in ok["fallback"]["writer"]}
        self.assertNotIn("openai", writer_fb_fams)

    def test_high_risk_reviewer_fallback_excludes_other_slot_family_f2(self):
        task = base_task(risk="high")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("r-o1", family="openai", roles=["reviewer"], priority=0),
            cand("r-a1", family="anthropic", roles=["reviewer"], priority=1),
            cand("r-a2", family="anthropic", roles=["reviewer"], priority=2, account="acct-a2"),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        # Slot-0 alternate must not be anthropic while slot-1 primary is anthropic.
        slot0_fb_ids = {alt["cand"] for alt in ok["fallback"]["reviewers"][0]}
        self.assertNotIn("r-a1", slot0_fb_ids)
        self.assertNotIn("r-a2", slot0_fb_ids)

    def test_round3_rescue_fallback_excludes_reviewer_family_f1(self):
        task = base_task(round=3, prior_writer_family="google", risk="normal")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("w-x", family="xai", roles=["writer"], priority=1),
            cand("w-o", family="openai", roles=["writer"], priority=2),
            cand("r-o", family="openai", roles=["reviewer"], priority=0),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        rescue_fb_fams = {alt["family"] for alt in ok["fallback"]["final_round_rescue"]}
        self.assertNotIn("openai", rescue_fb_fams)

    def test_fallback_never_relaxes_family_rule(self):
        task = base_task(risk="normal")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("w-g2", family="google", roles=["writer"], priority=1, account="acct-w2"),
            cand("r-same", family="google", roles=["reviewer"], priority=0),
            cand("r-openai", family="openai", roles=["reviewer"], priority=1),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["reviewers"][0]["family"], "openai")
        fb_reviewer_fams = [alt["family"] for alt in ok["fallback"]["reviewers"][0]]
        for fam in fb_reviewer_fams:
            self.assertNotEqual(fam, ok["writer"]["family"])
        # Mutation: MUTATION_RULE7_RELAX_FALLBACK — google alt would appear in fb.

    def test_fallback_writer_alternates_present(self):
        ok = build_bundle(base_task(), base_pool(), synth_rules())
        self.assertTrue(ok["ok"])
        self.assertTrue(isinstance(ok["fallback"]["writer"], list))
        self.assertTrue(len(ok["fallback"]["writer"]) >= 1)
        for alt in ok["fallback"]["writer"]:
            self.assertNotEqual(alt["cand"], ok["writer"]["cand"])

    def test_rule7_guard_removal_unknown_submitted_ok(self):
        # Mutation: MUTATION_RULE7_UNKNOWN_OK
        task = base_task(submit_state="unknown_submitted")
        result = build_bundle(task, base_pool(), synth_rules())
        self.assertFalse(result["ok"])


class ExtraReferenceCasesTest(unittest.TestCase):
    """Rows from P4-extra case table mapped where this library owns the rule."""

    def test_r3a_excluded_family_absent_from_writer_and_fallback(self):
        """Cross-family writer/reviewer; excluded family cannot appear as reviewer."""
        task = base_task(risk="normal")
        pool = [
            cand("w-g", family="google", roles=["writer"], priority=0),
            cand("w-a", family="anthropic", roles=["writer"], priority=1),
            cand("r-g", family="google", roles=["reviewer"], priority=0),
            cand("r-a", family="anthropic", roles=["reviewer"], priority=5),
            cand("r-o", family="openai", roles=["reviewer"], priority=1),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["family"], "google")
        self.assertEqual(ok["reviewers"][0]["family"], "openai")
        for alt in ok["fallback"]["reviewers"][0]:
            self.assertNotEqual(alt["family"], ok["writer"]["family"])

    def test_r4a_blocked_tier_candidate_excluded(self):
        task = base_task()
        pool = [
            cand("w-blocked", family="google", tiers=["blocked_tier"], roles=["writer"], priority=0),
            cand("w-ok", family="xai", model="grok-4", roles=["writer"], priority=1),
            cand("r-o", family="openai", roles=["reviewer"]),
        ]
        rules = {
            "tier_table": [{"task_type": "implement", "max_lines": 350, "tier": "bounded_fix"}],
            "paid_allow": [],
            "model_family": synth_rules()["model_family"],
        }
        ok = build_bundle(task, pool, rules)
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["cand"], "w-ok")

    def test_r5d_paid_disallowed_by_default(self):
        task = base_task()
        rules = {
            "tier_table": synth_rules()["tier_table"],
            "paid_allow": [],
            "model_family": synth_rules()["model_family"],
        }
        pool = [
            cand("w-paid", family="openai", paid=True, quota_group="paid-oai",
                 model="gpt-5.4", roles=["writer"], priority=0),
            cand("r-a", family="anthropic", roles=["reviewer"], tiers=["bounded_fix"]),
        ]
        result = build_bundle(task, pool, rules)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "no_writer_candidate")
        self.assertTrue(any(e["reason"] == "paid_not_allowed" for e in result["excluded"]))


class ModelFamilyDeriveTest(unittest.TestCase):
    def test_agreeing_prefixes_yield_one_family(self):
        rules = {
            "model_family": [
                {"prefix": "gpt-", "family": "openai"},
                {"prefix": "gpt-5", "family": "openai"},
            ],
        }
        self.assertEqual(_derive_family_from_model("gpt-5.4", rules), "openai")

    def test_conflicting_prefix_families_unknown_model(self):
        # Mutation: MUTATION_MULTI_PREFIX_UNIQUE
        rules = {
            "model_family": [
                {"prefix": "gpt-", "family": "openai"},
                {"prefix": "gpt-5", "family": "google"},
            ],
        }
        self.assertIsNone(_derive_family_from_model("gpt-5.4", rules))
        task = base_task()
        pool = [
            cand("w", family="openai", model="gpt-5.4", roles=["writer"], priority=0),
            cand("r-g", family="google", roles=["reviewer"]),
        ]
        rules_full = dict(synth_rules())
        rules_full["model_family"] = rules["model_family"] + [
            {"prefix": "gemini-", "family": "google"},
        ]
        result = build_bundle(task, pool, rules_full)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "no_writer_candidate")
        self.assertTrue(any(e["cand"] == "w" and e["reason"] == "unknown_model" for e in result["excluded"]))


class DedupeExcludedTest(unittest.TestCase):
    def test_dedupe_excluded_collapses_duplicates(self):
        raw = [
            {"cand": "w", "reason": "paid_not_allowed"},
            {"cand": "w", "reason": "paid_not_allowed"},
            {"cand": "w", "reason": "tier_mismatch"},
        ]
        self.assertEqual(
            _dedupe_excluded(raw),
            [
                {"cand": "w", "reason": "paid_not_allowed"},
                {"cand": "w", "reason": "tier_mismatch"},
            ],
        )


class CanonicalFamilyTest(unittest.TestCase):
    def test_padded_family_rejected_without_strip(self):
        task = base_task()
        pool = [
            cand("w-bad", family=" google ", roles=["writer"], priority=0),
            cand("w-good", roles=["writer"], priority=1),
            cand("r-o", family="openai", roles=["reviewer"]),
        ]
        ok = build_bundle(task, pool, synth_rules())
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["writer"]["cand"], "w-good")


class BundleGateIsolationTest(unittest.TestCase):
    """F1/F2: bundle_assign does not bypass route() gates."""

    def test_f1_phi_local_only_blocks_cloud_bundle_assign(self):
        task = base_task()
        config, snapshot = _pool_to_fixtures(base_pool(), synth_rules())
        config["repo_policy"] = _bundle_repo_policy({"phi-repo-a": {"local_only": True}})
        node = _task_to_node(task)
        node["repo"] = "phi-repo-a"
        for lane in config["lanes"]["lanes"]:
            lane["placement"] = "remote-a"
        raw = route(node, config, snapshot, BUNDLE_NOW)
        self.assertEqual(raw.get("reason"), "no_legal_candidate")
        self.assertTrue(any(e["reason"] == "local_only" for e in raw.get("excluded", [])))

    def test_f2a_paid_allow_does_not_bypass_may_choose_paid(self):
        task = base_task()
        pool = [
            cand("w-paid", family="openai", paid=True, quota_group="paid-oai",
                 model="gpt-5.4", roles=["writer"], priority=0),
            cand("w-free", family="google", roles=["writer"], priority=1),
            cand("r-a", family="anthropic", roles=["reviewer"]),
        ]
        config, snapshot = _pool_to_fixtures(pool, synth_rules())
        for acct in snapshot["accounts"]:
            if acct["account"] == "acct-sub-exhausted":
                acct["state"] = "enough"
                acct["windows"] = {"5h": 99, "7d": 99}
        result = route(_task_to_node(task), config, snapshot, BUNDLE_NOW)
        self.assertTrue(any(e["reason"] == "subscription_not_exhausted" for e in result.get("excluded", [])))
        self.assertNotEqual((result.get("writer") or {}).get("cand"), "w-paid")

    def test_f2b_paid_allow_does_not_bypass_local_capacity(self):
        task = base_task()
        pool = [
            cand("w-paid", family="openai", paid=True, quota_group="paid-oai",
                 model="gpt-5.4", roles=["writer"], priority=0, lane_vendor="local"),
            cand("w-free", family="google", roles=["writer"], priority=1),
            cand("r-a", family="anthropic", roles=["reviewer"]),
        ]
        config, snapshot = _pool_to_fixtures(pool, synth_rules())
        del snapshot["local"]
        result = route(_task_to_node(task), config, snapshot, BUNDLE_NOW)
        self.assertTrue(any(e["reason"] == "local_capacity" for e in result.get("excluded", [])))

    def test_f2c_paid_allow_does_not_bypass_agy_claude_5h_threshold(self):
        task = base_task()
        pool = [
            cand("w-paid", family="openai", paid=True, quota_group="paid-oai",
                 model="gpt-5.4", roles=["writer"], priority=0),
            cand("w-free", family="google", roles=["writer"], priority=1),
            cand("r-a", family="anthropic", roles=["reviewer"]),
        ]
        config, snapshot = _pool_to_fixtures(pool, synth_rules())
        config["limits"]["agy_claude_5h_percent"] = {"value": 50}
        for rating in config["routing"]["ratings"]:
            if rating.get("id") == "w-paid":
                rating["agent"] = "claude"
        for lane in config["lanes"]["lanes"]:
            if lane.get("id") == "lane-w-paid":
                lane.update({"agent": "claude", "id": "agy-claude", "placement": "local"})
                lane["account_lane"] = "agy"
        for acct in snapshot["accounts"]:
            if acct["group"] == "paid-oai":
                acct["lane"] = "agy"
            if acct["account"] == "acct-w-paid":
                acct["windows"] = {"5h": 10, "7d": 99}
        result = route(_task_to_node(task), config, snapshot, BUNDLE_NOW)
        self.assertTrue(any(e["reason"] == "agy_claude_5h_threshold" for e in result.get("excluded", [])))
        self.assertNotEqual((result.get("writer") or {}).get("cand"), "w-paid")


class BundleSlotIdentityTest(unittest.TestCase):
    """F3: candidate slots are (rating_id, lane_id, account)."""

    def test_f3_one_rating_two_accounts_picks_one_other_in_fallback(self):
        rules = synth_rules()
        config = {
            "routing": {
                **rules,
                "groups": {"sub-g": ["google"]},
                "group_members": {},
                "ratings": [{
                    "id": "w-dual",
                    "source": "owner line",
                    "task_type": "implement",
                    "agent": "ag-w-dual",
                    "family": "google",
                    "group": "sub-g",
                    "model": "gemini-2.5-pro",
                    "effort": "high",
                    "priority": 0,
                    "roles": ["writer"],
                    "tiers": ["bounded_fix", "review_std"],
                }],
            },
            "lanes": {
                "stages": [{"name": "bundle-stage", "placement_constraint": "any"}],
                "lanes": [{
                    "id": "lane-w-dual",
                    "agent": "ag-w-dual",
                    "placement": "local",
                    "status": "live",
                    "entry": "e",
                    "submit_point": "s",
                    "probe": "p",
                    "reject_codes": ["blocked"],
                    "key": "bundle-key",
                }],
            },
            "limits": {
                "freshness_s": {"value": 86400},
                "local_workers": {"value": [2, 3]},
                "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}},
                "external_procs": {"value": 12},
            },
            "repo_policy": _bundle_repo_policy({"bundle-repo": {"local_only": False}}),
        }
        snapshot = {
            "taken_at": BUNDLE_NOW,
            "accounts": [
                {"lane": "ag-w-dual", "account": "acct-a", "group": "sub-g", "family": "google",
                 "state": "enough", "paid": False, "windows": {"5h": 99, "7d": 99}},
                {"lane": "ag-w-dual", "account": "acct-b", "group": "sub-g", "family": "google",
                 "state": "enough", "paid": False, "windows": {"5h": 99, "7d": 99}},
            ],
            "key_allow": [
                {"key": "bundle-key", "account": "acct-a", "model": "gemini-2.5-pro", "allowed": True},
                {"key": "bundle-key", "account": "acct-b", "model": "gemini-2.5-pro", "allowed": True},
            ],
            "local": {"state": "enough"},
        }
        task = base_task()
        pool = [cand("r-o", family="openai", roles=["reviewer"], priority=0)]
        rev_cfg, rev_snap = _pool_to_fixtures(pool, rules)
        config["routing"]["ratings"].extend(rev_cfg["routing"]["ratings"])
        config["lanes"]["lanes"].extend(rev_cfg["lanes"]["lanes"])
        snapshot["accounts"].extend(rev_snap["accounts"])
        snapshot["key_allow"].extend(rev_snap["key_allow"])
        map_lanes = {}
        for acct in snapshot["accounts"]:
            lane = acct.get("lane")
            if isinstance(lane, str):
                map_lanes.setdefault(lane, {"required_windows": ["5h", "7d"]})
        config["readings_map"] = {"lanes": map_lanes, "providers": {}, "valid": True}
        raw = route(_task_to_node(task), config, snapshot, BUNDLE_NOW)
        self.assertTrue(raw.get("writer"))
        fb_accounts = {alt["account"] for alt in raw["fallback"]["writer"]}
        picked = raw["writer"]["account"]
        alt = "acct-b" if picked == "acct-a" else "acct-a"
        self.assertIn(alt, fb_accounts)


class BundleShapeTest(unittest.TestCase):
    def test_bundle_review_excludes_verified_writer_model_family(self):
        task = base_task(type="review")
        pool = [
            cand("review-codex", family="openai", priority=0),
            cand("review-grok", family="xai", priority=1),
            cand("review-claude", family="anthropic", priority=2),
        ]
        config, snapshot = _pool_to_fixtures(pool, synth_rules(), task_type="review")
        node = _task_to_node(task)
        node["writer"] = {"verified": True, "verified_by": "ledger", "model": "gpt-5.4"}

        result = route(node, config, snapshot, BUNDLE_NOW)

        self.assertIsNone(result.get("reason"), result)
        self.assertEqual(result["writer"]["family"], "xai", result)
        self.assertIn(
            {"cand": "lane-review-codex/gpt-5.4", "reason": "writer_family"}, result["excluded"],
        )

    def test_bundle_review_blocks_unknown_writer_model(self):
        task = base_task(type="review")
        pool = [cand("review-codex", family="openai"), cand("review-grok", family="xai")]
        config, snapshot = _pool_to_fixtures(pool, synth_rules(), task_type="review")
        node = _task_to_node(task)
        node["writer"] = {
            "actual_family": "cursor", "verified": True, "verified_by": "ledger",
            "model": "composer-2", "served_model": "mystery-model-v9",
        }

        result = route(node, config, snapshot, BUNDLE_NOW)

        self.assertIsNone(result["placement"], result)
        self.assertEqual(result["reason"], "unknown_writer_family", result)

    def test_success_bundle_fields(self):
        ok = build_bundle(base_task(), base_pool(), synth_rules())
        self.assertTrue(ok["ok"])
        for key in ("writer", "reviewers", "final_round_rescue", "fallback"):
            self.assertIn(key, ok)
        self.assertIn("writer", ok["fallback"])
        self.assertIn("reviewers", ok["fallback"])
        self.assertIn("final_round_rescue", ok["fallback"])

    def test_refusal_shape(self):
        result = build_bundle(base_task(round=5), base_pool(), synth_rules())
        self.assertFalse(result["ok"])
        self.assertIn("reason", result)
        self.assertIn("excluded", result)
        self.assertIsInstance(result["excluded"], list)


if __name__ == "__main__":
    unittest.main()
