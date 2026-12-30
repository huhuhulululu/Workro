import json
from pathlib import Path
import unittest
from tests import config_test_dir

from tests._helpers_route import (
    account as account_row,
    digested_policy,
    fixed_sha_policy,
    lane as route_lane,
    limits,
    node_data,
    orca_remote,
    rating as route_rating,
    review_delivery_env,
    verified_writer,
)
from workro.policy import merge_repo_policies, policy_digest
from workro.route import (
    ALLOWED_RATING_SOURCES,
    classify_complexity,
    is_allowed_rating_source,
    load_config,
    may_egress,
    model_tier_from_catalog,
    parse_node_egress,
    parse_repo_policy,
    parse_run_placement_constraint,
    parse_stage_register,
    route,
    update_writer_stickiness,
)


VALID_FAMILIES = {"openai", "anthropic", "google", "xai", "cursor", "deepseek"}
ROUTE_ITEM_REQUIRED_KEYS = {
    "placement",
    "agent",
    "family",
    "model",
    "effort",
    "account",
    "lane_id",
    "entry",
    "submit_point",
    "reject_codes",
    "decided_by",
}


class RouteTest(unittest.TestCase):
    def test_no_model_read_rejected(self):
        result = route({"data": {"no_model_read": ["secret"]}}, {}, {}, "2026-12-09T00:00:00Z")
        self.assertEqual(result["reason"], "file_isolation_unavailable")

    def test_non_normal_data_level_refused_without_crash(self):
        node = {
            "id": "node-1",
            "type": "diagnose",
            "risk": "normal",
            "repo": "example/repo",
            "data_level": 99,
            "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
        }
        result = route(node, {}, {"taken_at": "2026-12-09T00:00:00Z"}, "2026-12-09T00:00:00Z")
        self.assertEqual(result["reason"], "invalid_routing_config")

    def test_phi_data_level_blocks_cloud_only_lanes(self):
        node = {
            "id": "item-1", "type": "review", "risk": "normal", "repo": "example/repo",
            "data_level": "phi", "stages": [{"name": "review"}],
            "writer": verified_writer("google"), "data": node_data(),
        }
        config = {
            "routing": {
                "ratings": [route_rating(
                    "review-agy", task_type="review", agent="agy", family="google",
                    group="google", model="gemini-2.5-pro",
                )],
                "groups": {"google": ["google"]},
                "group_members": {"google": ["acct-c1"]},
            },
            "lanes": {
                "stages": [{"name": "review", "placement_constraint": "any"}],
                "lanes": [route_lane("agy-cloud", agent="agy", account_lane="agy", placement="agy_cloud")],
            },
            "repo_policy": fixed_sha_policy({"example/repo": {"local_only": False}}),
            "limits": limits(),
        }
        snapshot = {
            "taken_at": "2026-12-09T00:00:00Z",
            "accounts": [account_row(
                "acct-c1", lane="agy", family="google", group="google", windows={"5h": 80, "7d": 400},
            )],
            "key_allow": [],
            "local": {"state": "enough"},
        }
        result = route(node, config, snapshot, "2026-12-09T00:00:00Z")
        self.assertEqual(result["reason"], "data_level_phi_no_model")

    def test_local_only_data_level_rejects_invalid_lanes_config_shape(self):
        node = {
            "id": "item-1",
            "type": "review",
            "risk": "normal",
            "repo": "example/repo",
            "data_level": "local_only",
            "stages": [{"name": "review"}],
            "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
        }
        for bad_lanes in (None, [], "bad"):
            with self.subTest(bad_lanes=bad_lanes):
                result = route(node, {"lanes": bad_lanes}, {"taken_at": "2026-12-09T00:00:00Z"}, "2026-12-09T00:00:00Z")
                self.assertEqual(result["reason"], "invalid_routing_config")

    def test_invalid_node_data_and_config_types_refused_without_crash(self):
        review = {
            "id": "n1",
            "type": "review",
            "risk": "normal",
            "repo": "example/repo",
            "data_level": "local_only",
            "data": "bad",
            "stages": [{"name": "review"}],
        }
        result = route(review, None, {"taken_at": "2026-12-09T00:00:00Z"}, "2026-12-09T00:00:00Z")
        self.assertEqual(result["reason"], "invalid_node")


class RouteBoundaryTest(unittest.TestCase):
    def setUp(self):
        from tests.test_replay import fixture
        self.x = fixture("R1")
        self.x["snapshot"]["remote_load"] = {"host": "remote-a", "state": "ok", "load_1m": 0.5,
                                             "taken_at": self.x["now"], "reason": None}

    def run_route(self):
        return route(self.x["node"], self.x["config"], self.x["snapshot"], self.x["now"])


    def test_route_items_carry_required_metadata(self):
        result = self.run_route()
        self.assertEqual(result["task_id"], "n-replay-r1")
        for item in [result]:
            self.assertTrue(ROUTE_ITEM_REQUIRED_KEYS.issubset(item.keys()), f"missing keys in {item}")
            self.assertIn(item["family"], VALID_FAMILIES)
            self.assertTrue(item["lane_id"])
            self.assertTrue(item["entry"])
            self.assertTrue(item["submit_point"])
            self.assertTrue(isinstance(item["reject_codes"], list) and item["reject_codes"])

    def test_writer_actual_family_requires_trusted_verified_marker(self):
        # P1-2 negatives: bare actual_family without marker, untrusted source, or conflicting verification status.
        for bad_writer in (
            {"actual_family": "google"},
            {"actual_family": "google", "verified": True},
            {"actual_family": "google", "verified": True, "verified_by": "self_report"},
            {"actual_family": "google", "verified": True, "verified_by": "ledger", "status": "unverified"},
            {"actual_family": "google", "verified": True, "actual_verified": False, "verified_by": "ledger"},
            {"actual_family": "google", "verified": False, "verified_by": "ledger", "status": "verified"},
            {"actual_family": "unknown", "verified": True, "verified_by": "ledger", "status": "verified"},
            {"actual_family": "UNKNOWN", "verified": True, "verified_by": "ledger"},
            {"actual_family": "unverified", "verified": True, "verified_by": "ledger"},
            {"actual_family": "", "verified": True, "verified_by": "ledger"},
            {"actual_family": "bogus", "verified": True, "verified_by": "ledger"},
            {"actual_family": 123, "verified": True, "verified_by": "ledger"},
        ):
            self.x["node"]["writer"] = bad_writer
            self.assertEqual(
                self.run_route()["reason"],
                "writer_group_unknown",
                f"expected writer_group_unknown for {bad_writer!r}",
            )

        # Bare actual_family without verified marker falls into unverified branch: excludes group + requested_family.
        self.x["node"]["writer"] = {
            "actual_family": "google",
            "requested_family": "xai",
            "group": "openai",
        }
        result = self.run_route()
        self.assertEqual(result["agent"], "agy")
        self.assertNotIn("openai", {i["family"] for i in [result]})
        self.assertNotIn("xai", {i["family"] for i in [result]})

        # Conflicting marker with valid group also falls into unverified branch.
        self.x["node"]["writer"] = {
            "actual_family": "google",
            "verified": True,
            "verified_by": "ledger",
            "status": "unverified",
            "requested_family": "xai",
            "group": "openai",
        }
        result_conflict = self.run_route()
        self.assertEqual(result_conflict["agent"], "agy")
        self.assertNotIn("openai", {i["family"] for i in [result_conflict]})
        self.assertNotIn("xai", {i["family"] for i in [result_conflict]})

    def test_high_risk_shared_account_across_families_never_overlaps(self):
        from tests.test_replay import fixture
        s1 = fixture("S1")
        for acct in s1["snapshot"]["accounts"]:
            if acct["family"] == "google":
                acct["account"] = "acct-b1"
        for ka in s1["snapshot"]["key_allow"]:
            if ka["model"] == "gemini-2.5-pro":
                ka["account"] = "acct-b1"
        result = route(s1["node"], s1["config"], s1["snapshot"], s1["now"])
        second = result["second_reviewer"]
        primary_chain = [result]
        second_chain = [second]
        self.assertTrue({i["family"] for i in primary_chain}.isdisjoint({i["family"] for i in second_chain}))
        self.assertTrue({i["account"] for i in primary_chain}.isdisjoint({i["account"] for i in second_chain}))

    def test_high_risk_disjoint_fallback_chains(self):
        from tests.test_replay import fixture
        s1 = fixture("S1")
        result = route(s1["node"], s1["config"], s1["snapshot"], s1["now"])
        second = result["second_reviewer"]
        primary_chain = [result]
        second_chain = [second]

        primary_families = {item["family"] for item in primary_chain}
        second_families = {item["family"] for item in second_chain}
        primary_accounts = {item["account"] for item in primary_chain}
        second_accounts = {item["account"] for item in second_chain}

        self.assertTrue(primary_families.isdisjoint(second_families))
        self.assertTrue(primary_accounts.isdisjoint(second_accounts))
        self.assertNotIn("openai", primary_families | second_families)
        self.assertFalse(result["single_legal_candidate"])
        self.assertFalse(second["single_legal_candidate"])
        for item in primary_chain + second_chain:
            self.assertTrue(ROUTE_ITEM_REQUIRED_KEYS.issubset(item.keys()))

    def test_high_risk_s1_per_chain_single_legal_candidate(self):
        # P2: count legal candidates per chain independently.
        from tests.test_replay import fixture
        s1 = fixture("S1")
        # Leave ONLY the two preferred reviewers (acct-b1 xai + acct-c1 google).
        for acct in s1["snapshot"]["accounts"]:
            if acct["account"] not in ("acct-b1", "acct-c1"):
                acct["state"] = "exhausted"
        result = route(s1["node"], s1["config"], s1["snapshot"], s1["now"])
        second = result["second_reviewer"]
        self.assertTrue(result["single_legal_candidate"])
        self.assertTrue(second["single_legal_candidate"])

        # Add one more xai candidate -> primary has 2 (False), second still has 1 (True).
        for acct in s1["snapshot"]["accounts"]:
            if acct["account"] == "acct-b2":
                acct["state"] = "enough"
        result2 = route(s1["node"], s1["config"], s1["snapshot"], s1["now"])
        self.assertFalse(result2["single_legal_candidate"])
        self.assertTrue(result2["second_reviewer"]["single_legal_candidate"])

    def test_high_risk_reviewers_cannot_share_an_account(self):
        from tests.test_replay import fixture
        s1 = fixture("S1")
        # Make the otherwise distinct reviewer candidates share one exact account.
        shared = next(item for item in s1["snapshot"]["accounts"] if item["account"] == "acct-c1")
        for item in s1["snapshot"]["accounts"]:
            if item["account"] == "acct-b1":
                item["account"] = shared["account"]
        result = route(s1["node"], s1["config"], s1["snapshot"], s1["now"])
        self.assertTrue(any(item["reason"] == "invalid_account" for item in result["excluded"]))

    def test_high_risk_agy_two_buckets_same_account_cannot_overlap(self):
        from tests.test_replay import fixture
        from workro.route import parse_accounts

        s1 = fixture("S1")
        agy_lane = next(dict(item) for item in s1["config"]["lanes"]["lanes"] if item["id"] == "agy-local")
        agy_claude = dict(agy_lane, id="agy-claude", agent="claude", account_lane="agy", priority=1)
        s1["config"]["lanes"]["lanes"] = [agy_lane, agy_claude]
        s1["config"]["routing"]["groups"].update({
            "Gemini Models": ["google"], "Claude and GPT models": ["anthropic"],
        })
        s1["config"]["routing"]["group_members"] = {
            "Gemini Models": ["acct-agy-shared"], "Claude and GPT models": ["acct-agy-shared"],
        }
        s1["config"]["routing"]["ratings"] = [
            {"id": "review-agy-gemini", "source": "owner line", "task_type": "review", "agent": "agy",
             "family": "google", "group": "Gemini Models", "model": "gemini-2.5-pro", "effort": "high", "priority": 1},
            {"id": "review-agy-claude", "source": "owner line", "task_type": "review", "agent": "claude",
             "family": "anthropic", "group": "Claude and GPT models", "model": "claude-sonnet-4-6", "effort": "high", "priority": 2},
        ]
        s1["snapshot"]["accounts"] = [
            {"lane": "agy", "account": "acct-agy-shared", "family": "google", "group": "Gemini Models",
             "paid": False, "state": "enough", "windows": {"5h": 80, "7d": 80}, "cooldown_until": None, "reset_at": None},
            {"lane": "agy", "account": "acct-agy-shared", "family": "anthropic", "group": "Claude and GPT models",
             "paid": False, "state": "enough", "windows": {"5h": 80, "7d": 80}, "cooldown_until": None, "reset_at": None},
        ]
        s1["snapshot"]["key_allow"] = [
            {"key": "key-a", "account": "acct-agy-shared", "model": "gemini-2.5-pro", "allowed": True},
            {"key": "key-a", "account": "acct-agy-shared", "model": "claude-sonnet-4-6", "allowed": True},
        ]
        self.assertIsNotNone(parse_accounts(s1["snapshot"]["accounts"], s1["config"]["routing"], s1["config"]["lanes"]))
        result = route(s1["node"], s1["config"], s1["snapshot"], s1["now"])
        self.assertEqual(result.get("reason"), "two_reviewer_families_unavailable", result)
        self.assertEqual(result["excluded"], [])

        s1["config"]["lanes"]["lanes"].append(dict(agy_claude, id="claude-local", account_lane="claude", priority=2))
        s1["config"]["routing"]["group_members"]["Claude and GPT models"].append("acct-claude-2")
        s1["snapshot"]["accounts"].append({
            "lane": "claude", "account": "acct-claude-2", "family": "anthropic", "group": "Claude and GPT models",
            "paid": False, "state": "enough", "windows": {"5h": 40, "7d": 40}, "cooldown_until": None, "reset_at": None,
        })
        s1["snapshot"]["key_allow"].append(
            {"key": "key-a", "account": "acct-claude-2", "model": "claude-sonnet-4-6", "allowed": True}
        )
        self.assertIsNotNone(parse_accounts(s1["snapshot"]["accounts"], s1["config"]["routing"], s1["config"]["lanes"]))
        paired = route(s1["node"], s1["config"], s1["snapshot"], s1["now"])
        self.assertEqual((paired.get("account"), paired.get("family")), ("acct-agy-shared", "google"), paired)
        self.assertEqual((paired["second_reviewer"]["account"], paired["second_reviewer"]["family"]),
                         ("acct-claude-2", "anthropic"), paired)
        self.assertTrue(paired["single_legal_candidate"])
        self.assertTrue(paired["second_reviewer"]["single_legal_candidate"])

    def test_account_rows_share_account_across_gemini_and_anthropic_lanes(self):
        from tests.test_replay import fixture
        x = fixture("R1")
        x["snapshot"]["accounts"].append({
            "lane": "anthropic", "account": "acct-a5", "family": "anthropic",
            "group": "anthropic", "paid": False, "state": "enough",
            "windows": {"5h": 80, "7d": 80},
        })
        result = route(x["node"], x["config"], x["snapshot"], x["now"])
        self.assertTrue(any(item["reason"] == "invalid_account" for item in result["excluded"]))

    def test_account_rows_reject_paid_mismatch_between_agy_buckets(self):
        from tests.test_replay import fixture
        from workro.route import parse_accounts
        x = fixture("R1")
        first = dict(x["snapshot"]["accounts"][7], lane="agy", account="acct-agy-mismatch",
                     family="google", group="Gemini Models", paid=True)
        second = dict(first, group="Claude and GPT models", paid=False,
                      windows={"5h": 80, "7d": 80})
        rows = [first, second]
        x["config"]["routing"]["groups"].update({
            "Gemini Models": ["google"], "Claude and GPT models": ["google"],
        })
        self.assertIsNone(parse_accounts(rows, x["config"]["routing"], x["config"]["lanes"]))

    def test_agy_bucket_paid_mismatch_bool_and_integer_is_invalid(self):
        from tests.test_replay import fixture
        from workro.route import parse_accounts
        x = fixture("R1")
        first = dict(x["snapshot"]["accounts"][7], lane="agy", account="acct-agy-mismatch",
                     family="google", group="Gemini Models", paid=True)
        for paid in (False, 0):
            second = dict(first, group="Claude and GPT models", paid=paid)
            rows = [first, second]
            x["config"]["routing"]["groups"].update({"Gemini Models": ["google"], "Claude and GPT models": ["google"]})
            self.assertIsNone(parse_accounts(rows, x["config"]["routing"], x["config"]["lanes"]))

    def test_agy_duplicate_group_is_invalid(self):
        from tests.test_replay import fixture
        from workro.route import parse_accounts
        from workro.schema import ACCOUNT, validate

        x = fixture("R1")
        enough_row = dict(x["snapshot"]["accounts"][7], lane="agy", account="acct-agy-duplicate",
                          family="google", group="Gemini Models", paid=False,
                          state="enough", windows={"5h": 80, "7d": 80})
        rows = [enough_row, dict(enough_row, state="exhausted", windows={"5h": 0, "7d": 0})]
        x["config"]["routing"]["groups"]["Gemini Models"] = ["google"]
        self.assertTrue(validate(rows, {"type": "list", "item": ACCOUNT, "unique": True, "min": 1}))
        self.assertIsNone(parse_accounts(rows, x["config"]["routing"], x["config"]["lanes"]))

    def test_non_agy_multi_row_account_is_invalid(self):
        from tests.test_replay import fixture
        from workro.route import parse_accounts
        from workro.schema import ACCOUNT, validate

        x = fixture("R1")
        x["config"]["routing"]["groups"].update({
            "Gemini Models": ["openai"], "Claude and GPT models": ["openai"],
        })
        first = dict(x["snapshot"]["accounts"][0], lane="codex", account="acct-codex-duplicate",
                     family="openai", group="Gemini Models", paid=False,
                     state="enough", windows={"5h": 80, "7d": 80})
        second = dict(first, group="Claude and GPT models", state="exhausted", windows={"5h": 0, "7d": 0})
        for rows in ([first, second], [dict(first, lane="agy"), second]):
            self.assertTrue(validate(rows, {"type": "list", "item": ACCOUNT, "unique": True, "min": 1}))
            self.assertIsNone(parse_accounts(rows, x["config"]["routing"], x["config"]["lanes"]))

        x["config"]["routing"]["ratings"] = [dict(x["config"]["routing"]["ratings"][0], group="Gemini Models")]
        x["snapshot"]["accounts"] = [first, second]
        x["snapshot"]["key_allow"] = [
            {"key": "key-a", "account": "acct-codex-duplicate", "model": "gpt-5.4", "allowed": True}
        ]
        result = route(x["node"], x["config"], x["snapshot"], x["now"])
        self.assertEqual(result.get("reason"), "no_legal_candidate", result)
        self.assertIn("invalid_account", [item["reason"] for item in result["excluded"]])

    def test_invalid_multi_row_account_rejected_by_may_choose_paid(self):
        from tests.test_replay import fixture
        from workro.route import (
            AccountReading, may_choose_paid, parse_accounts, parse_paid_register, parse_windows_spec,
        )

        x = fixture("R1")
        for row in x["snapshot"]["accounts"]:
            if row["group"] == "openai" and row["paid"] is False:
                row.update(state="exhausted", windows={"5h": 0, "7d": 0})
        routing = x["config"]["routing"]
        parsed = parse_accounts(x["snapshot"]["accounts"], routing, x["config"]["lanes"])
        account = next(item for item in parsed if item.account == "acct-paid")
        members = tuple(routing["group_members"]["openai"])
        paid_register = parse_paid_register(routing)
        windows_spec = parse_windows_spec(routing)
        self.assertTrue(may_choose_paid(account, parsed, members, paid_register, windows_spec, routing["groups"]))

        extra_paid = AccountReading(account.lane, account.account, account.family, account.group,
                                    account.paid, "exhausted", (("5h", 0), ("7d", 0)))
        self.assertFalse(
            may_choose_paid(account, parsed + (extra_paid,), members, paid_register, windows_spec, routing["groups"])
        )
        unknown_acct = AccountReading("grok", "unknown", "xai", "xai", False, "exhausted", (("5h", 0), ("7d", 0)))
        self.assertFalse(
            may_choose_paid(account, parsed + (unknown_acct,), members, paid_register, windows_spec, routing["groups"])
        )

    def test_snapshot_non_dict_group_paid_values_block_without_exception(self):
        for field, value in (("group", []), ("group", {}), ("paid", []), ("paid", {})):
            with self.subTest(field=field, value=value):
                from tests.test_replay import fixture
                x = fixture("R1")
                chosen = route(x["node"], x["config"], x["snapshot"], x["now"])["account"]
                self.assertEqual(chosen, "acct-a5")
                next(row for row in x["snapshot"]["accounts"] if row["account"] == chosen)[field] = value
                result = route(x["node"], x["config"], x["snapshot"], x["now"])
                self.assertEqual(result["account"], "acct-a4", result)
                if field == "paid":
                    self.assertIn({"cand": "codex-local/gpt-5.4/acct-a5", "reason": "invalid_account"}, result["excluded"])

    def test_snapshot_non_dict_row_and_account_length_cap(self):
        from tests.test_replay import fixture
        x = fixture("R1")
        x["snapshot"]["accounts"].append(None)
        self.assertEqual(route(x["node"], x["config"], x["snapshot"], x["now"])["account"], "acct-a5")
        x = fixture("R1")
        lane = next(row for row in x["config"]["lanes"]["lanes"] if row["id"] == "codex-local")
        lane["key"] = "direct"
        next(row for row in x["snapshot"]["accounts"] if row["account"] == "acct-a5")["account"] = "a" * 65
        self.assertEqual(route(x["node"], x["config"], x["snapshot"], x["now"])["account"], "acct-a4")

    def test_account_rows_reject_non_strict_lane_and_account_tokens(self):
        for field, value in (("lane", None), ("lane", 1), ("lane", ""),
                             ("lane", " AGY"), ("lane", "AGY"), ("lane", "agy-é"),
                             ("account", None), ("account", 1), ("account", ""),
                             ("account", " acct-c1"), ("account", "ACCT-C1"),
                             ("account", "acct-é")):
            with self.subTest(field=field, value=value):
                from tests.test_replay import fixture
                x = fixture("R1")
                lane = next(row for row in x["config"]["lanes"]["lanes"] if row["id"] == "codex-local")
                lane["key"] = "direct"
                next(row for row in x["snapshot"]["accounts"] if row["account"] == "acct-a5")[field] = value
                result = route(x["node"], x["config"], x["snapshot"], x["now"])
                self.assertEqual(result["account"], "acct-a4", result)

    def test_subscription_with_usable_quota_keeps_its_route(self):
        from tests.test_replay import fixture

        for case in ("extra_window", "null_window", "empty_window", "extra_field", "family_outside_group"):
            with self.subTest(case=case):
                x = fixture("R1")
                sub = next(row for row in x["snapshot"]["accounts"] if row["account"] == "acct-a5")
                if case == "extra_window":
                    sub["windows"]["balance"] = 60
                elif case == "null_window":
                    sub["windows"]["balance"] = None
                elif case == "empty_window":
                    sub["windows"]["balance"] = ""
                elif case == "extra_field":
                    sub["note"] = "measured"
                else:
                    x["config"]["routing"]["groups"][sub["group"]] = ["xai"]
                result = route(x["node"], x["config"], x["snapshot"], x["now"])
                self.assertEqual((result["account"], result["paid"]), ("acct-a5", False), result)

    def test_paid_fallback_refuses_extra_row_with_non_boolean_paid_flag(self):
        from tests._helpers_route import ROUTE_NOW, make_node
        from tests.test_readings_one_bad_account import paid_env, third_sub

        sibling = third_sub(paid=True, windows=None)
        config, snapshot = paid_env(sibling)
        self.assertEqual(route(make_node(), config, snapshot, ROUTE_NOW)["account"], "acct-p1")
        sibling["paid"] = 1
        result = route(make_node(), config, snapshot, ROUTE_NOW)
        self.assertIsNone(result["placement"], result)
        self.assertIn({"cand": "lane-paid/model-m1/acct-p1", "reason": "subscription_not_exhausted"}, result["excluded"])

    def test_default_paid_windows_do_not_count_balance_as_capacity(self):
        from tests._helpers_route import ROUTE_NOW, make_node
        from tests.test_readings_one_bad_account import paid_env

        config, snapshot = paid_env()
        del config["routing"]["account_windows"]
        config["readings_map"]["lanes"]["lane-paid"] = {"required_windows": ["balance"]}
        result = route(make_node(), config, snapshot, ROUTE_NOW)
        self.assertIsNone(result["placement"], result)
        self.assertIn({"cand": "lane-paid/model-m1/acct-p1", "reason": "capacity_unknown"}, result["excluded"])

    def test_may_choose_paid_requires_the_lane_balance_among_optional_windows(self):
        from tests.test_readings_one_bad_account import paid_env
        from workro.route import may_choose_paid, parse_accounts, parse_paid_register, parse_windows_spec

        config, snapshot = paid_env()
        routing = config["routing"]
        routing["account_windows"]["paid"] = {"required": [], "optional": ["7d", "balance"]}
        rmap = config["readings_map"]
        rmap["lanes"]["lane-paid"] = {"required_windows": ["balance"]}
        for windows, expected in (({"7d": 60, "balance": 25}, True), ({"7d": 60}, False)):
            with self.subTest(windows=windows):
                snapshot["accounts"][2]["windows"] = windows
                parsed = parse_accounts(snapshot["accounts"], routing, config["lanes"], readings_map=rmap)
                paid = next(row for row in parsed if row.paid)
                self.assertEqual(may_choose_paid(paid, parsed, tuple(routing["group_members"][paid.group]),
                                                 parse_paid_register(routing), parse_windows_spec(routing),
                                                 routing["groups"], readings_map=rmap), expected)


    def test_single_candidate_and_fallback(self):
        for account in self.x["snapshot"]["accounts"]:
            if account["account"] != "acct-a5":
                account["state"] = "exhausted"
        result = self.run_route()
        self.assertTrue(result["single_legal_candidate"])


    def test_unknown_writer_group_blocks(self):
        self.x["node"]["writer"] = {"requested_family": "google"}
        self.assertEqual(self.run_route()["reason"], "writer_group_unknown")


    def test_writer_group_must_be_nonempty_valid_families(self):
        for bad_groups in (
            {"openai": []},
            {"openai": "openai"},
            {"openai": ["unknown"]},
            {"openai": ["openai", ""]},
            {"openai": ["openai", 123]},
            {"openai": ["openai", "bogus"]},
        ):
            self.x["node"]["writer"] = {"actual_family": "unknown", "group": "openai"}
            self.x["config"]["routing"]["groups"] = bad_groups
            self.assertEqual(
                self.run_route()["reason"],
                "writer_group_unknown",
                f"expected writer_group_unknown for groups={bad_groups!r}",
            )

    def test_rating_requires_valid_family_and_account_family_must_match(self):
        self.x["config"]["routing"]["ratings"][0]["family"] = ""
        self.assertEqual(self.run_route()["agent"], "grok")
        del self.x["config"]["routing"]["ratings"][0]["family"]
        self.assertEqual(self.run_route()["agent"], "grok")

        self.x["config"]["routing"]["ratings"][0]["family"] = "openai"
        for acct in self.x["snapshot"]["accounts"]:
            if acct["account"] == "acct-a5":
                acct["family"] = "google"
            elif acct["account"] == "acct-a4":
                acct["family"] = "xai"
        result = self.run_route()
        self.assertEqual(result["account"], "acct-a3")
        reasons = {(e["cand"], e["reason"]) for e in result["excluded"]}
        self.assertIn(("codex-local/gpt-5.4/acct-a5", "writer_family"), reasons)
        self.assertIn(("codex-local/gpt-5.4/acct-a4", "account_family_mismatch"), reasons)

    def test_unhashable_rating_family_excludes_as_invalid_family(self):
        self.x["config"]["routing"]["ratings"][0]["family"] = ["openai"]
        result = self.run_route()
        self.assertIn({"cand": "codex-local/gpt-5.4", "reason": "invalid_family"}, result["excluded"])

    def test_unhashable_family_on_invalid_account_excludes_as_invalid_account(self):
        accounts = self.x["snapshot"]["accounts"]
        row = next(account for account in accounts if account["account"] == "acct-a5")
        row["family"] = ["openai"]
        accounts.append(dict(row))
        result = self.run_route()
        matched = [entry for entry in result["excluded"] if entry["cand"] == "codex-local/gpt-5.4/acct-a5"]
        self.assertTrue(matched)
        self.assertTrue(all(entry["reason"] == "invalid_account" for entry in matched))

    def test_unhashable_family_on_unique_account_excludes_as_invalid_account(self):
        accounts = self.x["snapshot"]["accounts"]
        row = next(account for account in accounts if account["account"] == "acct-a5")
        self.assertEqual(sum(account["account"] == "acct-a5" for account in accounts), 1)
        row["family"] = ["openai"]
        result = self.run_route()
        self.assertIsNotNone(result.get("placement"))
        matched = [entry for entry in result["excluded"] if entry["cand"] == "codex-local/gpt-5.4/acct-a5"]
        self.assertTrue(matched)
        self.assertTrue(all(entry["reason"] == "invalid_account" for entry in matched))

    def test_explicit_null_lane_stages_block_as_invalid_stage(self):
        self.x["config"]["lanes"]["stages"] = None
        self.assertEqual(self.run_route()["reason"], "invalid_stage")

    def test_source_predicate_skips_lane_already_excluded(self):
        from unittest.mock import patch
        import workro.route as route_mod

        rating = self.x["config"]["routing"]["ratings"][0]
        rating["source"] = "catalog/model-info.json#excluded-before-source"
        for lane in self.x["config"]["lanes"]["lanes"]:
            if lane["id"] == "codex-local":
                lane["status"] = "forbidden"
        source_calls = []
        real_source = route_mod.is_allowed_rating_source

        def spy_source(source, model=None, effort=None):
            source_calls.append(source)
            return real_source(source, model, effort)

        with patch.object(route_mod, "is_allowed_rating_source", side_effect=spy_source):
            result = self.run_route()
        self.assertIn({"cand": "codex-local/gpt-5.4", "reason": "lane_forbidden"}, result["excluded"])
        self.assertNotIn("catalog/model-info.json#excluded-before-source", source_calls)

    def test_paid_predicate_skips_account_already_excluded(self):
        from unittest.mock import patch
        import workro.route as route_mod

        accounts = self.x["snapshot"]["accounts"]
        paid = next(account for account in accounts if account["account"] == "acct-paid")
        accounts.append(dict(paid))
        paid_calls = []
        real_paid = route_mod.may_choose_paid

        def spy_paid(*args, **kwargs):
            paid_calls.append(args[0] if args else None)
            return real_paid(*args, **kwargs)

        with patch.object(route_mod, "may_choose_paid", side_effect=spy_paid):
            result = self.run_route()
        paid_rows = [entry for entry in result["excluded"] if entry["cand"] == "codex-local/gpt-5.4/acct-paid"]
        self.assertTrue(paid_rows)
        self.assertTrue(all(entry["reason"] == "invalid_account" for entry in paid_rows))
        self.assertEqual(paid_calls, [])



    def test_invalid_risk_fails_closed(self):
        for bad_risk in ("HIGH", "Normal", "", None, 123):
            self.x["node"]["risk"] = bad_risk
            self.assertEqual(self.run_route()["reason"], "invalid_risk")




    def _exhaust_non_openai_free_accounts(self, sample):
        """Leave acct-paid as the only account another open paid gate could choose."""
        for account in sample["snapshot"]["accounts"]:
            if account.get("paid") is False and account.get("group") != "openai":
                account["state"] = "exhausted"
                account["windows"] = {"5h": 0, "7d": 0}

    def _assert_paid_account_refused(self, sample, detail):
        chosen = route(sample["node"], sample["config"], sample["snapshot"], sample["now"])
        self.assertNotEqual(chosen.get("account"), "acct-paid", detail)
        self.assertIsNone(chosen.get("placement"), detail)
        self.assertEqual(chosen.get("reason"), "no_legal_candidate", detail)
        self.assertIn(
            {"cand": "codex-local/gpt-5.4/acct-paid", "reason": "subscription_not_exhausted"},
            chosen["excluded"],
            detail,
        )

    def test_unknown_subscription_and_non_bool_paid_blocks_paid(self):
        for account in self.x["snapshot"]["accounts"]:
            if account["group"] == "openai" and account["paid"] is False:
                account["state"] = "exhausted"
        # Unknown subscription refuses paid for openai as well as non-openai groups.
        self._exhaust_non_openai_free_accounts(self.x)
        self.x["snapshot"]["accounts"][0]["state"] = "unknown"
        self._assert_paid_account_refused(self.x, "unknown openai subscription must refuse paid")
        import copy
        ant_sample = copy.deepcopy(self.x)
        ant_sample["snapshot"]["accounts"][5]["state"] = "exhausted"
        ant_paid = dict(ant_sample["snapshot"]["accounts"][5], lane="claude", account="acct-ant-paid",
                        family="anthropic", group="anthropic", state="enough")
        ant_sample["snapshot"]["accounts"].append(ant_paid)
        next(a for a in ant_sample["snapshot"]["accounts"] if a["group"] == "anthropic" and a["paid"] is False)["state"] = "unknown"
        ant_sample["config"]["routing"]["paid_accounts"]["anthropic"] = ["acct-ant-paid"]
        ant_sample["snapshot"]["key_allow"].append(
            {"key": "key-a", "account": "acct-ant-paid", "model": "claude-sonnet-4-6", "allowed": True}
        )
        ant_chosen = route(ant_sample["node"], ant_sample["config"], ant_sample["snapshot"], ant_sample["now"])
        self.assertIsNone(ant_chosen.get("placement"))
        self.assertIn(
            {"cand": "claude-local/claude-sonnet-4-6/acct-ant-paid", "reason": "subscription_not_exhausted"},
            ant_chosen["excluded"],
        )
        # Any account in group with non-bool paid -> blocks paid.
        self.x["snapshot"]["accounts"][0]["state"] = "exhausted"
        for bad_paid in (None, 0, 1, "false", "true"):
            self.x["snapshot"]["accounts"][0]["paid"] = bad_paid
            self.assertNotEqual(
                self.run_route()["account"],
                "acct-paid",
                f"paid must be blocked when another group account has paid={bad_paid!r}",
            )
        # Paid account with integer 1 instead of bool True is rejected as payment_unknown.
        self.x["snapshot"]["accounts"][0]["paid"] = False
        self.x["snapshot"]["accounts"][5]["paid"] = 1
        self.assertNotEqual(self.run_route()["account"], "acct-paid")
        # All authoritative non-paid members fresh and exhausted, paid is exact True -> allowed.
        # Other free lanes are exhausted so the open paid gate is the account that wins.
        self.x["snapshot"]["accounts"][5]["paid"] = True
        for account in self.x["snapshot"]["accounts"]:
            if account.get("paid") is False and account.get("group") != "openai":
                account["state"] = "exhausted"
                account["windows"] = {"5h": 0, "7d": 0}
        self.assertEqual(self.run_route()["account"], "acct-paid")

    def test_paid_path_rejects_unpaid_or_not_enough_when_subscriptions_exhausted(self):
        from workro.route import (
            AccountReading, may_choose_paid, parse_accounts, parse_paid_register, parse_windows_spec,
        )

        for account in self.x["snapshot"]["accounts"]:
            if account["group"] == "openai" and account["paid"] is False:
                account.update(state="exhausted", windows={"5h": 0, "7d": 0})
        paid = next(account for account in self.x["snapshot"]["accounts"] if account["account"] == "acct-paid")
        # Windows stay positive so only the paid/enough guard can reject this row.
        paid.update(state="exhausted", windows={"5h": 100, "7d": 100})
        chosen = self.run_route()
        self.assertEqual(chosen.get("account"), "acct-b1", chosen)
        self.assertIn(
            {"cand": "codex-local/gpt-5.4/acct-paid", "reason": "capacity_exhausted"},
            chosen["excluded"],
        )

        routing = self.x["config"]["routing"]
        parsed = parse_accounts(self.x["snapshot"]["accounts"], routing, self.x["config"]["lanes"])
        reading = next(item for item in parsed if item.account == "acct-paid")
        members = tuple(routing["group_members"]["openai"])
        paid_register = parse_paid_register(routing)
        windows_spec = parse_windows_spec(routing)
        groups = routing["groups"]
        self.assertFalse(may_choose_paid(reading, parsed, members, paid_register, windows_spec, groups))

        for state in ("unknown", "exhausted"):
            blocked = AccountReading(
                reading.lane, reading.account, reading.family, reading.group,
                True, state, reading.windows,
            )
            altered = tuple(blocked if item.account == "acct-paid" else item for item in parsed)
            self.assertFalse(
                may_choose_paid(blocked, altered, members, paid_register, windows_spec, groups),
                state,
            )

        unpaid = AccountReading(
            reading.lane, reading.account, reading.family, reading.group,
            False, "exhausted", reading.windows,
        )
        altered = tuple(unpaid if item.account == "acct-paid" else item for item in parsed)
        self.assertFalse(
            may_choose_paid(
                unpaid, altered, members + ("acct-paid",), paid_register, windows_spec, groups,
            )
        )

    def test_optional_rating_bundle_fields_do_not_break_paid_gate(self):
        for account in self.x["snapshot"]["accounts"]:
            if account["group"] == "openai" and account["paid"] is False:
                account["state"] = "exhausted"
        codex_rating = next(
            rating for rating in self.x["config"]["routing"]["ratings"] if rating.get("agent") == "codex"
        )
        codex_rating.update({
            "roles": ["writer", "reviewer"],
            "tiers": ["bounded_fix", "review_std"],
            "lane_vendor": "codex",
            "metered": False,
        })
        for account in self.x["snapshot"]["accounts"]:
            if account.get("paid") is False and account.get("group") != "openai":
                account["state"] = "exhausted"
                account["windows"] = {"5h": 0, "7d": 0}
        self.assertEqual(self.run_route()["account"], "acct-paid")

    def test_paid_gate_authoritative_group_membership_and_unassigned_readings(self):
        # P1-1 negative: R1-derived, one subscription unknown with group field removed => must not pick acct-paid.
        for account in self.x["snapshot"]["accounts"]:
            if account["group"] == "openai" and account["paid"] is False:
                account["state"] = "exhausted"
        self._exhaust_non_openai_free_accounts(self.x)
        self.x["snapshot"]["accounts"][0]["state"] = "unknown"
        del self.x["snapshot"]["accounts"][0]["group"]
        self.assertNotEqual(self.run_route()["account"], "acct-paid")

        # Even if that reading says exhausted, missing group cannot prove group membership -> paid blocked.
        self.x["snapshot"]["accounts"][0]["state"] = "exhausted"
        self.assertNotEqual(self.run_route()["account"], "acct-paid")

        # Missing authoritative member completely dropped from snapshot -> paid blocked.
        # The malformed row is gone, so only an open paid gate could still choose acct-paid.
        self.x["snapshot"]["accounts"] = [
            a for a in self.x["snapshot"]["accounts"] if a["account"] != "acct-a1"
        ]
        self._assert_paid_account_refused(self.x, "authoritative member dropped")

        # Restore acct-a1 properly -> all 5 authoritative members exhausted -> paid allowed.
        self.x["snapshot"]["accounts"].insert(
            0,
            {
                "lane": "codex",
                "account": "acct-a1",
                "family": "openai",
                "group": "openai",
                "paid": False,
                "state": "exhausted",
                "windows": {"5h": 0, "7d": 0},
                "cooldown_until": None,
                "reset_at": None,
            },
        )
        for account in self.x["snapshot"]["accounts"]:
            if account.get("paid") is False and account.get("group") != "openai":
                account["state"] = "exhausted"
                account["windows"] = {"5h": 0, "7d": 0}
        self.assertEqual(self.run_route()["account"], "acct-paid")

        # Extra unassigned reading (missing group) in snapshot still blocks paid.
        self.x["snapshot"]["accounts"].append(
            {
                "lane": "codex",
                "account": "acct-stray",
                "family": "openai",
                "paid": False,
                "state": "unknown",
                "windows": {"5h": None, "7d": None},
                "cooldown_until": None,
                "reset_at": None,
            }
        )
        self.assertNotEqual(self.run_route()["account"], "acct-paid")
        self.x["snapshot"]["accounts"].pop()

        # Missing authoritative group_members list in routing config -> paid blocked,
        # EVEN IF snapshot injects a shortened group_members list!
        del self.x["config"]["routing"]["group_members"]["openai"]
        self.x["snapshot"]["group_members"] = {"openai": ["acct-a2", "acct-a3", "acct-a4", "acct-a5"]}
        self._assert_paid_account_refused(self.x, "routing group_members missing")

        # P1 table: snapshot shortened members + missing configured subscription => NO acct-paid.
        from tests.test_replay import fixture
        base = fixture("R1")
        for a in base["snapshot"]["accounts"]:
            if a["group"] == "openai" and a["paid"] is False:
                a["state"] = "exhausted"
        cases = [
            (
                "all 5 trusted config members fresh & exhausted",
                True,
                lambda d: [
                    account.update(state="exhausted", windows={"5h": 0, "7d": 0})
                    for account in d["snapshot"]["accounts"]
                    if account.get("paid") is False and account.get("group") != "openai"
                ],
            ),
            (
                "snapshot shortened members + acct-a1 missing from snapshot",
                False,
                lambda d: (
                    d["snapshot"].__setitem__("group_members", {"openai": ["acct-a2", "acct-a3", "acct-a4", "acct-a5"]}),
                    d["snapshot"].__setitem__(
                        "accounts", [a for a in d["snapshot"]["accounts"] if a["account"] != "acct-a1"]
                    ),
                ),
            ),
            (
                "routing omits group_members while snapshot provides shortened list",
                False,
                lambda d: (
                    d["config"]["routing"].pop("group_members", None),
                    d["snapshot"].__setitem__("group_members", {"openai": ["acct-a2", "acct-a3", "acct-a4", "acct-a5"]}),
                    d["snapshot"].__setitem__(
                        "accounts", [a for a in d["snapshot"]["accounts"] if a["account"] != "acct-a1"]
                    ),
                ),
            ),
            (
                "configured member absent from snapshot",
                False,
                lambda d: d["snapshot"].__setitem__(
                    "accounts", [a for a in d["snapshot"]["accounts"] if a["account"] != "acct-a3"]
                ),
            ),
            (
                "configured member duplicated in another group",
                False,
                lambda d: d["snapshot"]["accounts"].append(
                    {
                        "lane": "codex",
                        "account": "acct-a1",
                        "family": "openai",
                        "group": "other-group",
                        "paid": False,
                        "state": "enough",
                        "windows": {"5h": 50, "7d": 50},
                        "cooldown_until": None,
                        "reset_at": None,
                    }
                ),
            ),
            (
                "one subscription unknown with group field removed",
                False,
                lambda d: (
                    d["snapshot"]["accounts"][0].__setitem__("state", "unknown"),
                    d["snapshot"]["accounts"][0].pop("group", None),
                ),
            ),
        ]
        for label, expect_paid, mutate in cases:
            sample = fixture("R1")
            for a in sample["snapshot"]["accounts"]:
                if a["group"] == "openai" and a["paid"] is False:
                    a["state"] = "exhausted"
            self._exhaust_non_openai_free_accounts(sample)
            mutate(sample)
            chosen = route(sample["node"], sample["config"], sample["snapshot"], sample["now"])
            if expect_paid:
                self.assertEqual(chosen["account"], "acct-paid", f"case failed: {label}")
            else:
                self._assert_paid_account_refused(sample, f"case failed: {label}")

    def test_key_allows_only_exhausted_boundaries(self):
        from tests.test_replay import fixture
        def _r2_implement():
            data = fixture("R2")
            data["node"]["type"] = "implement"
            data["node"].pop("writer", None)
            for lane in data["config"]["lanes"]["lanes"]:
                if lane["placement"] == "vm_pro":
                    lane["placement"] = "cursor_cloud"
            for rating in data["config"]["routing"]["ratings"]:
                rating["task_type"] = "implement"
            return data

        stale = _r2_implement()
        stale["snapshot"]["taken_at"] = "2000-01-01T00:00:00+00:00"
        res_stale = route(stale["node"], stale["config"], stale["snapshot"], stale["now"])
        self.assertNotIn("key_allows_only_exhausted", [e["reason"] for e in res_stale["excluded"]])

        other_lane = _r2_implement()
        other_lane["snapshot"]["accounts"][0]["lane"] = "openai"
        res_other = route(other_lane["node"], other_lane["config"], other_lane["snapshot"], other_lane["now"])
        self.assertNotIn("key_allows_only_exhausted", [e["reason"] for e in res_other["excluded"]])

        dup = _r2_implement()
        dup["snapshot"]["key_allow"].append(
            {"key": "key-vm", "account": "acct-a1", "model": "gpt-5.4", "allowed": False}
        )
        res_dup = route(dup["node"], dup["config"], dup["snapshot"], dup["now"])
        self.assertNotIn("key_allows_only_exhausted", [e["reason"] for e in res_dup["excluded"]])

        per_pair = _r2_implement()
        per_pair["config"]["routing"]["ratings"].insert(
            0,
            {
                "id": "implement-codex-alt",
                "source": "owner line",
                "task_type": "implement",
                "agent": "codex",
                "family": "openai",
                "group": "openai",
                "model": "gpt-5.4-alt",
                "effort": "high",
                "priority": 0,
            },
        )
        per_pair["config"]["routing"].setdefault("model_tiers", {})["gpt-5.4-alt"] = "L"
        for acct in per_pair["snapshot"]["accounts"]:
            if acct["account"] == "acct-a5":
                acct["windows"] = {"5h": 95, "7d": 95}
        per_pair["snapshot"]["key_allow"].append(
            {"key": "key-vm", "account": "acct-a5", "model": "gpt-5.4-alt", "allowed": True}
        )
        res_pair = route(per_pair["node"], per_pair["config"], per_pair["snapshot"], per_pair["now"])
        self.assertEqual(res_pair["model"], "gpt-5.4-alt")
        self.assertIn(
            {"cand": "codex-vm/gpt-5.4", "reason": "key_allows_only_exhausted"},
            res_pair["excluded"],
        )

    def test_placement_constraint_allowlist_and_multistage(self):
        self.x["node"]["stages"] = [{"name": "review"}, {"name": "verify"}]
        self.x["config"]["lanes"]["stages"].append({"name": "verify", "placement_constraint": "local_only"})
        self.assertEqual(self.run_route()["reason"], "ambiguous_stage")
        self.x["node"]["stage"] = "review"
        self.assertEqual(self.run_route()["agent"], "codex")
        for value in ("any", "local_only", None, [], {}):
            self.x["node"]["stage"] = {"name": "review", "placement_constraint": value}
            self.assertEqual(self.run_route()["reason"], "invalid_placement_constraint")

    def test_p0_3_stage_register_allowlist_table(self):
        # P0-3 table: when lane register has any stage entries, placement constraint comes ONLY from the register,
        # never from the node; node without stages/stage, unregistered stage, or caller-supplied placement_constraint => blocked.
        from tests.test_replay import fixture

        # Review nodes reject non-local remote-a (review_placement_not_deliverable) and return backpressure when local review lanes hit local_capacity.
        cases = [
            # (label, mutate_node, expected_placement, expected_reason, expected_remote_excl)
            ("valid registered review stage (no caller constraint)", lambda n: None, None, "backpressure", "review_placement_not_deliverable"),
            (
                "S2 with stages removed (and no stage) => blocked from egress",
                lambda n: (n.pop("stages", None), n.pop("stage", None)),
                None,
                "stage_required",
                None,
            ),
            (
                "unregistered stage with caller placement_constraint=any => blocked",
                lambda n: (
                    n.pop("stages", None),
                    n.__setitem__("stage", {"name": "unregistered", "placement_constraint": "any"}),
                ),
                None,
                "invalid_placement_constraint",
                None,
            ),
            (
                "unregistered stage name in stages without caller constraint => blocked",
                lambda n: n.__setitem__("stages", [{"name": "unregistered"}]),
                None,
                "unregistered_stage",
                None,
            ),
            (
                "unregistered stage string => blocked",
                lambda n: (n.pop("stages", None), n.__setitem__("stage", "unregistered")),
                None,
                "unregistered_stage",
                None,
            ),
            (
                "registered stage verify/local_only via stage={name: verify} => stays local & backpressure",
                lambda n: (
                    n.__setitem__("stages", [{"name": "verify"}]),
                    n.__setitem__("stage", {"name": "verify"}),
                ),
                None,
                "backpressure",
                "local_only",
            ),
            (
                "registered stage verify with caller placement_constraint=any => blocked",
                lambda n: (
                    n.__setitem__("stages", [{"name": "verify"}]),
                    n.__setitem__("stage", {"name": "verify", "placement_constraint": "any"}),
                ),
                None,
                "invalid_placement_constraint",
                None,
            ),
            (
                "registered stage review with caller placement_constraint=any on stages entry => blocked",
                lambda n: n.__setitem__("stages", [{"name": "review", "placement_constraint": "any"}]),
                None,
                "invalid_placement_constraint",
                None,
            ),
            (
                "registered stage review with caller placement_constraint=any on stage dict => blocked",
                lambda n: (
                    n.__setitem__("stages", [{"name": "review"}]),
                    n.__setitem__("stage", {"name": "review", "placement_constraint": "any"}),
                ),
                None,
                "invalid_placement_constraint",
                None,
            ),
            (
                "multi-stage node without explicit stage => ambiguous_stage",
                lambda n: (
                    n.pop("stage", None),
                    n.__setitem__("stages", [{"name": "review"}, {"name": "verify"}]),
                ),
                None,
                "ambiguous_stage",
                None,
            ),
            (
                "multi-stage node selecting registered review by name => review_placement_not_deliverable & backpressure",
                lambda n: (
                    n.__setitem__("stages", [{"name": "review"}, {"name": "verify"}]),
                    n.__setitem__("stage", "review"),
                ),
                None,
                "backpressure",
                "review_placement_not_deliverable",
            ),
        ]
        for label, mutate_node, expected_placement, expected_reason, expected_remote_excl in cases:
            s2 = fixture("S2")
            node = s2["nodes"]["non_phi_review"]
            mutate_node(node)
            res = route(node, s2["config"], s2["snapshot"], s2["now"])
            self.assertEqual(res["placement"], expected_placement, f"case failed: {label} (got {res})")
            if expected_reason is not None:
                self.assertEqual(res["reason"], expected_reason, f"wrong reason for {label}")
            if expected_remote_excl is not None:
                self.assertIn(
                    {"cand": "codex-remote/gpt-5.4", "reason": expected_remote_excl},
                    res["excluded"],
                    f"wrong remote exclusion for {label}",
                )

        # Without lane stage register, node-level stages register still blocks verify/local_only on stage={name: verify}.
        s2_no_lane_stages = fixture("S2")
        del s2_no_lane_stages["config"]["lanes"]["stages"]
        node = s2_no_lane_stages["nodes"]["non_phi_review"]
        node["stages"] = [{"name": "verify", "placement_constraint": "local_only"}]
        node["stage"] = {"name": "verify"}
        res = route(node, s2_no_lane_stages["config"], s2_no_lane_stages["snapshot"], s2_no_lane_stages["now"])
        self.assertIsNone(res["placement"])
        self.assertEqual(res["reason"], "stage_required")

    def test_p0_3_pure_route_receives_merged_legacy_restriction(self):
        from tests.test_replay import fixture
        s2 = fixture("S2")
        node = s2["nodes"]["non_phi_review"]
        # Review nodes reject non-local remote-a (review_placement_not_deliverable) and return backpressure under local exhaustion; merged legacy restriction switches remote exclusion to local_only.
        before = route(node, s2["config"], s2["snapshot"], s2["now"])
        self.assertIsNone(before["placement"])
        self.assertEqual(before["reason"], "backpressure")
        self.assertIn({"cand": "codex-remote/gpt-5.4", "reason": "review_placement_not_deliverable"}, before["excluded"])
        self.assertNotIn("local_only", {e["reason"] for e in before["excluded"]})
        # Merge synthetic legacy policy that restricts example/repo to local_only => pure route blocks remote-a as local_only.
        legacy = {"repos": {"example/repo": {"local_only": True}}}
        s2["config"]["repo_policy"] = merge_repo_policies(s2["config"]["repo_policy"], legacy)
        res = route(node, s2["config"], s2["snapshot"], s2["now"])
        self.assertIsNone(res["placement"])
        self.assertEqual(res["reason"], "backpressure")
        self.assertIn("local_only", {e["reason"] for e in res["excluded"]})

    def test_section_63_agent_placement_bans(self):
        for remote_host in ("remote-a", "remote-custom"):
            for agent, family, model, acct in (
                ("claude", "anthropic", "claude-sonnet-4-6", "acct-d1"),
                ("agy", "google", "gemini-2.5-pro", "acct-c1"),
                ("cursor", "cursor", "composer-2.5", "acct-e1"),
            ):
                if agent == "agy" and remote_host == "remote-a":
                    continue
                cfg = {
                    "routing": {
                        "ratings": [route_rating(
                            f"impl-{agent}", task_type="implement", agent=agent, family=family,
                            group=family, model=model,
                        )],
                        "groups": {family: [family]},
                    },
                    "lanes": {
                        "stages": [{"name": "review", "placement_constraint": "any"}],
                        "lanes": [route_lane(
                            f"{agent}-{remote_host}", agent=agent, account_lane=agent,
                            placement=remote_host, key="key-a", entry="fixture entry",
                            submit_point="fixture submit", probe="fixture probe",
                        )],
                    },
                    "repo_policy": self.x["config"]["repo_policy"],
                    "limits": self.x["config"]["limits"],
                }
                snap = {
                    "taken_at": self.x["now"],
                    "accounts": [account_row(
                        acct, lane=agent, family=family, group=family,
                        windows={"5h": 80, "7d": 80}, cooldown_until=None, reset_at=None,
                    )],
                    "key_allow": [{"key": "key-a", "account": acct, "model": model, "allowed": True}],
                    "local": {"state": "enough"},
                }
                node = {
                    "id": "n-ban-check", "type": "implement", "risk": "normal",
                    "repo": "example/repo", "data": node_data(),
                }
                cfg["lanes"]["stages"] = self.x["config"]["lanes"]["stages"]
                node["stages"] = [{"name": "review"}]
                res = route(node, cfg, snap, self.x["now"])
                self.assertEqual(res["reason"], "no_legal_candidate", f"{agent} must not route to {remote_host}")
                self.assertIn("agent_placement_banned", [e["reason"] for e in res["excluded"]])

    def test_agy_claude_5h_threshold_rule(self):
        node = {
            "id": "n-agy-claude", "type": "review", "risk": "normal", "repo": "example/repo",
            "data": node_data(), "writer": verified_writer("openai"),
        }
        cfg = {
            "routing": {
                "ratings": [route_rating(
                    "review-claude", task_type="review", agent="claude", family="anthropic",
                    group="anthropic", model="claude-sonnet-4-6",
                )],
                "groups": {"anthropic": ["anthropic"]},
            },
            "lanes": {"lanes": [
                route_lane("claude-cloud", agent="claude", account_lane="claude", placement="claude_cloud", priority=0, key="key-a", status="stopped", entry="claude --cloud", submit_point="dispatch accepted", probe="probe"),
                route_lane("agy-claude", agent="claude", account_lane="agy", placement="local", priority=1, key="key-a", entry="orca orchestration worker-start", submit_point="dispatch accepted", probe="probe"),
                route_lane("claude-local", agent="claude", account_lane="claude", placement="local", priority=3, key="key-a", entry="orca orchestration worker-start", submit_point="dispatch accepted", probe="probe"),
            ]},
            "repo_policy": self.x["config"]["repo_policy"],
            "readings_map": self.x["config"]["readings_map"],
            "limits": {
                "freshness_s": {"value": 600, "source": "default-unsourced"},
                "local_workers": {"value": [2, 3], "source": "default-unsourced"},
                "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}},
                "external_procs": {"value": 12, "source": "default-unsourced"},
                "agy_claude_5h_percent": {"value": 30, "source": "R:1128"},
            },
        }
        snap = {
            "taken_at": self.x["now"],
            "accounts": [
                account_row("acct-agy-c1", lane="agy", family="anthropic", group="anthropic", windows={"5h": 31, "7d": 70}, cooldown_until=None, reset_at=None),
                account_row("acct-claude-1", lane="claude", family="anthropic", group="anthropic", windows={"5h": 90, "7d": 90}, cooldown_until=None, reset_at=None),
            ],
            "key_allow": [
                {"key": "key-a", "account": "acct-agy-c1", "model": "claude-sonnet-4-6", "allowed": True},
                {"key": "key-a", "account": "acct-claude-1", "model": "claude-sonnet-4-6", "allowed": True},
            ],
            "local": {"state": "enough"},
        }
        cfg["lanes"]["stages"] = self.x["config"]["lanes"]["stages"]
        node["stages"] = [{"name": "review"}]
        res_above = route(node, cfg, snap, self.x["now"])
        self.assertEqual(res_above["lane_id"], "agy-claude")
        self.assertEqual(res_above["account"], "acct-agy-c1")

        snap["accounts"][0]["windows"]["5h"] = 30
        res_equal = route(node, cfg, snap, self.x["now"])
        self.assertEqual(res_equal["lane_id"], "claude-local")
        self.assertIn("agy_claude_5h_threshold", [e["reason"] for e in res_equal["excluded"]])

        snap["accounts"][0]["windows"]["5h"] = None
        res_none = route(node, cfg, snap, self.x["now"])
        self.assertEqual(res_none["lane_id"], "claude-local")

        snap["accounts"][0]["windows"]["5h"] = 80
        cfg["limits"]["agy_claude_5h_percent"] = None
        res_nolimit = route(node, cfg, snap, self.x["now"])
        self.assertEqual(res_nolimit["lane_id"], "claude-local")

    def test_p2_model_effort_normalization_and_bans(self):
        for bad_model in ("auto", "AUTO", "Auto", "fast", "FAST", "gpt-5-Fast", "default", "DEFAULT", "inherit", "INHERIT", "", "   ", None, 123):
            self.x["config"]["routing"]["ratings"][0]["model"] = bad_model
            self.assertEqual(self.run_route()["agent"], "grok", f"model={bad_model!r} must be banned")

        self.x["config"]["routing"]["ratings"][0]["model"] = "  gpt-5.4  "
        for bad_effort in ("auto", "AUTO", "fast", "FAST", "default", "DEFAULT", "inherit", "INHERIT", "", "   ", None, 123):
            self.x["config"]["routing"]["ratings"][0]["effort"] = bad_effort
            self.assertEqual(self.run_route()["agent"], "grok", f"effort={bad_effort!r} must be banned")

        self.x["config"]["routing"]["ratings"][0]["effort"] = "  high  "
        res = self.run_route()
        self.assertEqual(res["agent"], "grok")

    def test_required_and_optional_windows_per_account_type(self):
        # P1-4 negative: R1-derived preferred subscription account 5h=None, 7d=99 must NOT be chosen.
        for bad_windows in (
            {"5h": None, "7d": 99},
            {"7d": 99},
            {"5h": 99, "7d": None},
            {"5h": "99", "7d": 99},
            {"5h": True, "7d": 99},
            {"5h": 99, "7d": 99, "30d": "bad"},
            {},
            {"5h": None, "7d": None},
            {"5h": True},
            None,
        ):
            self.x["snapshot"]["accounts"][4]["windows"] = bad_windows
            res = self.run_route()
            self.assertEqual(res["account"], "acct-a4", f"windows={bad_windows!r} must be unknown/excluded")
            self.assertIn(
                {"cand": "codex-local/gpt-5.4/acct-a5", "reason": "capacity_unknown"},
                res["excluded"],
            )

        # Optional window explicitly null on subscription (with required 5h & 7d valid) is allowed.
        self.x["snapshot"]["accounts"][4]["windows"] = {"5h": 43, "7d": 43, "30d": None}
        self.assertEqual(self.run_route()["account"], "acct-a5")

        # Paid selection requires integer values for every supplied window.
        for account in self.x["snapshot"]["accounts"]:
            if account["group"] == "openai" and account["paid"] is False:
                account["state"] = "exhausted"
        self.x["snapshot"]["accounts"][5]["windows"] = {"5h": None, "7d": 100}
        self.assertNotEqual(self.run_route()["account"], "acct-paid")

        # Paid account with all optional windows null -> unknown (not chosen).
        self.x["snapshot"]["accounts"][5]["windows"] = {"5h": None, "7d": None}
        self.assertNotEqual(self.run_route()["account"], "acct-paid")

    def test_p2_none_freshness_local_round_fail_closed(self):
        valid_limits = limits()
        for bad_limits in (None, {}):
            self.x["config"]["limits"] = bad_limits
            self.assertIn("plane_caps.value", self.run_route()["reason"])
        for bad_freshness in (None, {"value": None}, {"value": True}):
            self.x["config"]["limits"] = dict(valid_limits, freshness_s=bad_freshness)
            self.assertEqual(self.run_route()["reason"], "no_legal_candidate")

        self.x["config"]["limits"] = valid_limits
        # Review nodes blocked solely by local_capacity (including snapshot["local"]=None) now return backpressure.
        self.x["snapshot"]["local"] = None
        self.assertEqual(self.run_route()["reason"], "backpressure")

        self.x["snapshot"]["local"] = {"state": "enough"}
        for bad_round in (None, True, False, -1, "1"):
            self.x["node"]["round"] = bad_round
            self.assertEqual(self.run_route()["reason"], "invalid_round")

    def test_p2_filter_by_task_type_before_recording_exclusions(self):
        self.x["config"]["routing"]["ratings"].append(
            {
                "id": "implement-cursor",
                "source": "owner line",
                "task_type": "implement",
                "agent": "cursor",
                "family": "cursor",
                "group": "cursor",
                "model": "auto",
                "effort": "high",
                "priority": 0,
            }
        )
        self.x["config"]["lanes"]["lanes"].append(
            {
                "id": "cursor-local",
                "agent": "cursor",
                "account_lane": "cursor",
                "placement": "local",
                "priority": 1,
                "key": "key-a",
                "status": "live",
                "paused": True,
                "entry": "fixture entry",
                "submit_point": "fixture submit",
                "reject_codes": [17],
                "probe": "fixture probe",
            }
        )
        res = self.run_route()
        self.assertFalse(any("cursor-local" in e["cand"] for e in res["excluded"]))

    def test_stale_snapshot_blocks(self):
        self.x["snapshot"]["taken_at"] = "2000-01-01T00:00:00+00:00"
        self.assertEqual(self.run_route()["reason"], "no_legal_candidate")

    def test_non_live_and_paused_lanes_excluded(self):
        for lane in self.x["config"]["lanes"]["lanes"]:
            lane["status"] = "entry_present_unprobed"
        self.assertEqual(self.run_route()["reason"], "no_legal_candidate")
        lane = self.x["config"]["lanes"]["lanes"][0]
        lane["status"] = "live"
        lane["paused"] = True
        self.assertEqual(self.run_route()["reason"], "no_legal_candidate")
        lane["paused"] = False
        self.assertEqual(self.run_route()["agent"], "codex")

    def test_round_limit(self):
        self.x["node"]["round"] = 4
        self.assertEqual(self.run_route()["reason"], "round_limit")
        self.x["node"]["round"] = 3
        self.assertEqual(self.run_route()["agent"], "codex")

    def test_key_and_cooldown_per_account(self):
        self.x["snapshot"]["key_allow"][4]["allowed"] = None
        self.assertEqual(self.run_route()["account"], "acct-a4")
        self.x["snapshot"]["key_allow"][4]["allowed"] = True
        self.x["snapshot"]["accounts"][4]["cooldown_until"] = "2999-01-01T00:00:00+00:00"
        self.assertEqual(self.run_route()["account"], "acct-a4")

    def test_missing_snapshot_clock_fails_closed(self):
        self.x["now"] = None
        self.assertEqual(self.run_route()["reason"], "no_legal_candidate")

    def test_incomplete_lane_is_ineligible(self):
        lane = self.x["config"]["lanes"]["lanes"][0]
        del lane["probe"]
        self.assertNotEqual(self.run_route()["agent"], "codex")
        lane["probe"] = "fixture probe"
        lane["reject_codes"] = []
        self.assertNotEqual(self.run_route()["agent"], "codex")

    def test_missing_rating_source_is_ineligible(self):
        del self.x["config"]["routing"]["ratings"][0]["source"]
        self.assertNotEqual(self.run_route()["agent"], "codex")

    def test_measured_rating_source_refused_through_route(self):
        self.assertNotIn("measured", ALLOWED_RATING_SOURCES)
        self.assertEqual(ALLOWED_RATING_SOURCES, frozenset({"owner line", "benchmark"}))

        # Priority-0 rating with source="measured" must be excluded with named reason and not selected.
        self.x["config"]["routing"]["ratings"][0]["source"] = "measured"
        res_fallback = self.run_route()
        self.assertEqual(res_fallback["agent"], "grok")
        self.assertIn({"cand": "codex-local/gpt-5.4", "reason": "capability_unrated"}, res_fallback["excluded"])

        # When all matching ratings carry source="measured", route() refuses the node.
        for rating in self.x["config"]["routing"]["ratings"]:
            rating["source"] = "measured"
        res_blocked = self.run_route()
        self.assertIsNone(res_blocked["placement"])
        self.assertEqual(res_blocked["reason"], "no_legal_candidate")
        self.assertIn({"cand": "codex-local/gpt-5.4", "reason": "capability_unrated"}, res_blocked["excluded"])

        # Positive control: "benchmark" and "owner line" remain legal.
        for source in ("benchmark", "owner line"):
            with self.subTest(source=source):
                self.x["config"]["routing"]["ratings"][0]["source"] = source
                self.assertEqual(self.run_route()["agent"], "codex")

    def test_catalog_entry_rating_source_accepted_and_mismatch_refused(self):
        rating = self.x["config"]["routing"]["ratings"][0]
        model = rating["model"]
        effort = rating["effort"]

        # Positive control: exact catalog entry citation matches model/effort and routes cleanly.
        rating["source"] = f"catalog/model-info.json#{model}/{effort}"
        self.assertTrue(is_allowed_rating_source(rating["source"], model, effort))
        res_ok = self.run_route()
        self.assertEqual(res_ok["agent"], "codex")
        self.assertEqual(res_ok["decided_by"]["source"], f"catalog/model-info.json#{model}/{effort}")

        # Negative cases: mismatched model/effort, empty fragment, bare path, or self-assigned score.
        for bad_source in (
            f"catalog/model-info.json#other-model/{effort}",
            f"catalog/model-info.json#{model}/low",
            "catalog/model-info.json#",
            "catalog/model-info.json",
            "measured",
            "self-score:99",
        ):
            with self.subTest(bad_source=bad_source):
                self.assertFalse(is_allowed_rating_source(bad_source, model, effort))
                rating["source"] = bad_source
                res_bad = self.run_route()
                self.assertNotEqual(res_bad["agent"], "codex")
                self.assertIn(
                    {"cand": f"codex-local/{model}", "reason": "capability_unrated"},
                    res_bad["excluded"],
                )

    def test_disabled_model_and_unrated_task(self):
        self.x["config"]["routing"]["disabled_models"] = ["gpt-5.4"]
        self.assertEqual(self.run_route()["agent"], "grok")
        self.x["config"]["routing"]["disabled_models"] = []
        self.x["node"]["type"] = "unrated"
        self.assertEqual(self.run_route()["reason"], "no_legal_candidate")

    def test_issue41_disabled_model_caught_for_bare_and_qualified_launch_model(self):
        from workro.route import preflight_lanes_config

        base_rating = self.x["config"]["routing"]["ratings"][0]
        rating_id = base_rating["id"]
        model = base_rating["model"]
        banned_bare = f"{model}-high"
        banned_qualified = f"acme-gw/codex/{banned_bare}"
        allowed_qualified = f"acme-gw/codex/{model}-medium"

        for disabled_entry in (
            [{"model": banned_bare, "source": "test"}],
            [banned_bare],
            [{"model": banned_bare.upper(), "source": "test"}],
        ):
            for launch_model in (banned_bare, banned_qualified):
                with self.subTest(disabled=disabled_entry, launch_model=launch_model):
                    cfg = json.loads(json.dumps(self.x["config"]))
                    cfg["routing"]["ratings"][0]["launch_model"] = launch_model
                    cfg["routing"]["disabled_models"] = disabled_entry
                    res = route(self.x["node"], cfg, self.x["snapshot"], self.x["now"])
                    self.assertEqual(res["reason"], "invalid_launch_model")
                    self.assertIn({"cand": rating_id, "reason": "invalid_launch_model"}, res["excluded"])

                    with config_test_dir() as cfg_dir:
                        root = Path(cfg_dir)
                        (root / "routing.json").write_text(json.dumps(cfg["routing"]), encoding="utf-8")
                        (root / "lanes.json").write_text(json.dumps(cfg["lanes"]), encoding="utf-8")
                        limits_doc = dict(cfg["limits"], plane_caps={"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}})
                        (root / "limits.json").write_text(json.dumps(limits_doc), encoding="utf-8")
                        loaded = load_config(config_dir=root)
                        self.assertIn("invalid_launch_model", loaded.get("reason", ""))
                        self.assertIn(rating_id, loaded["reason"])
                        preflight_err = preflight_lanes_config(root)
                        self.assertIsNotNone(preflight_err)
                        self.assertIn("invalid_launch_model", preflight_err)
                        self.assertIn(rating_id, preflight_err)

        # Non-banned third segment in qualified form is not falsely rejected.
        cfg_ok = json.loads(json.dumps(self.x["config"]))
        cfg_ok["routing"]["ratings"][0]["launch_model"] = allowed_qualified
        cfg_ok["routing"]["disabled_models"] = [{"model": banned_bare, "source": "test"}]
        res_ok = route(self.x["node"], cfg_ok, self.x["snapshot"], self.x["now"])
        self.assertNotEqual(res_ok.get("reason"), "invalid_launch_model")
        self.assertEqual(res_ok["launch_model"], allowed_qualified)

    def test_requested_and_group_family_excluded_when_actual_unknown(self):
        self.x["node"]["writer"] = {"requested_family": "xai", "group": "openai"}
        self.assertEqual(self.run_route()["agent"], "agy")

    def test_stage_and_task_local_only(self):
        # Review requires a deliverable verdict even when its stage requests remote-a.
        self.x["config"]["lanes"]["lanes"][0]["placement"] = "remote-a"
        self.x["node"]["data"]["task_local_only"] = True
        self.assertEqual(self.run_route()["agent"], "grok")
        self.x["node"]["data"]["task_local_only"] = False
        self.x["config"]["lanes"]["stages"][0]["placement_constraint"] = "host:remote-a"
        res_rev_remote = self.run_route()
        self.assertIsNone(res_rev_remote["placement"])
        self.assertEqual(res_rev_remote["reason"], "no_legal_candidate")
        self.assertIn({"cand": "codex-local/gpt-5.4", "reason": "review_placement_not_deliverable"}, res_rev_remote["excluded"])
        self.x["config"]["lanes"]["stages"][0]["placement_constraint"] = "local_only"
        self.assertEqual(self.run_route()["agent"], "grok")


    def test_remote_a_implement_routes_only_agy(self):
        node = dict(self.x["node"], type="implement")
        node.pop("writer")
        config = self.x["config"]
        for rating in config["routing"]["ratings"]:
            rating["task_type"] = "implement"
        config["lanes"]["stages"][0]["placement_constraint"] = "host:remote-a"
        for lane in config["lanes"]["lanes"]:
            lane.update(id=f"{lane['agent']}-remote", placement="remote-a")
        result = route(node, config, self.x["snapshot"], self.x["now"])
        self.assertEqual(result["lane_id"], "agy-remote")
        for candidate in ("codex-remote/gpt-5.4", "grok-remote/grok-4"):
            self.assertIn({"cand": candidate, "reason": "remote_a_orca_unconfigured"}, result["excluded"])

    def test_remote_a_orca_allows_codex_and_grok_only_with_valid_config(self):
        import copy
        from workro.route import remote_dispatch_exclusion

        valid_orca = {
            "enabled": True,
            "command": "orca",
            "environment": "remote-a-env",
            "repo_selectors": {"example/repo": "id:proj-remote-1"},
            "agents": ["codex", "grok"],
            "worker_identity": {"name": "Workro", "email": "workro@localhost"},
        }
        disabled_orca = dict(valid_orca, enabled=False)
        omitted_enabled_orca = {k: v for k, v in valid_orca.items() if k != "enabled"}
        # Direct exclusion checks
        self.assertIsNone(remote_dispatch_exclusion("agy", "remote-a"))
        self.assertIsNone(remote_dispatch_exclusion("agy", "remote-a", orca_config=valid_orca))
        self.assertEqual(remote_dispatch_exclusion("codex", "remote-a"), "remote_a_orca_unconfigured")
        self.assertEqual(remote_dispatch_exclusion("grok", "remote-a"), "remote_a_orca_unconfigured")
        self.assertEqual(remote_dispatch_exclusion("codex", "remote-a", orca_config=disabled_orca), "remote_a_orca_unconfigured")
        self.assertEqual(remote_dispatch_exclusion("grok", "remote-a", orca_config=disabled_orca), "remote_a_orca_unconfigured")
        self.assertEqual(remote_dispatch_exclusion("codex", "remote-a", orca_config=omitted_enabled_orca), "remote_a_orca_unconfigured")
        self.assertEqual(remote_dispatch_exclusion("grok", "remote-a", orca_config=omitted_enabled_orca), "remote_a_orca_unconfigured")
        self.assertIsNone(remote_dispatch_exclusion("codex", "remote-a", orca_config=valid_orca))
        self.assertIsNone(remote_dispatch_exclusion("grok", "remote-a", orca_config=valid_orca))
        self.assertEqual(remote_dispatch_exclusion("claude", "remote-a", orca_config=valid_orca), "remote_a_requires_agy")
        self.assertEqual(remote_dispatch_exclusion("cursor", "remote-a", orca_config=valid_orca), "remote_a_requires_agy")
        # Invalid or partial orca config stays closed
        self.assertEqual(remote_dispatch_exclusion("codex", "remote-a", orca_config={"command": "bash"}), "remote_a_orca_unconfigured")
        codex_only = dict(valid_orca, agents=["codex"])
        self.assertIsNone(remote_dispatch_exclusion("codex", "remote-a", orca_config=codex_only))
        self.assertEqual(remote_dispatch_exclusion("grok", "remote-a", orca_config=codex_only), "remote_a_orca_unconfigured")

        # Full route(): codex and grok become routable on remote-a with valid config; claude/cursor stay excluded
        node = dict(self.x["node"], type="implement")
        node.pop("writer")
        config = copy.deepcopy(self.x["config"])
        for rating in config["routing"]["ratings"]:
            rating["task_type"] = "implement"
        config["routing"]["ratings"].append({
            "id": "impl-cursor", "source": "owner line", "task_type": "implement",
            "agent": "cursor", "family": "openai", "group": "openai",
            "model": "composer-1", "effort": "high", "priority": 0,
        })
        config["lanes"]["stages"][0]["placement_constraint"] = "host:remote-a"
        for lane in config["lanes"]["lanes"]:
            lane.update(id=f"{lane['agent']}-remote", placement="remote-a")
        config["lanes"]["lanes"].append(dict(config["lanes"]["lanes"][0], id="cursor-remote", agent="cursor", account_lane="cursor", placement="remote-a"))

        # With valid orca config for codex & grok:
        config["orca_remote"] = valid_orca
        snap_remote = copy.deepcopy(self.x["snapshot"])
        for acct in snap_remote["accounts"]:
            if acct["account"] == "acct-a5":
                acct["windows"] = {"5h": 95, "7d": 95}
            elif acct["account"] == "acct-b1":
                acct["windows"] = {"5h": 90, "7d": 90}
        res_codex = route(node, config, snap_remote, self.x["now"])
        self.assertEqual((res_codex["lane_id"], res_codex["agent"], res_codex["placement"]), ("codex-remote", "codex", "remote-a"))
        self.assertTrue(any(e["cand"].startswith("claude-remote/") and e["reason"] == "agent_placement_banned" for e in res_codex["excluded"]))
        self.assertIn({"cand": "cursor-remote/composer-1", "reason": "agent_placement_banned"}, res_codex["excluded"])

        # Grok routes on remote-a when codex is omitted from orca agents
        config_grok = copy.deepcopy(config)
        config_grok["orca_remote"] = dict(valid_orca, agents=["grok"])
        res_grok = route(node, config_grok, snap_remote, self.x["now"])
        self.assertEqual((res_grok["lane_id"], res_grok["agent"], res_grok["placement"]), ("grok-remote", "grok", "remote-a"))
        self.assertIn({"cand": "codex-remote/gpt-5.4", "reason": "remote_a_orca_unconfigured"}, res_grok["excluded"])

        # PHI data_level stops before routing even with valid orca config
        phi_node = dict(node, data_level="phi")
        res_phi = route(phi_node, config, self.x["snapshot"], self.x["now"])
        self.assertIsNone(res_phi["placement"])
        self.assertEqual(res_phi["reason"], "data_level_phi_no_model")

        # Repo policy local_only still refuses remote-a even with valid orca config
        pol_cfg = copy.deepcopy(config)
        pol_cfg["repo_policy"] = {
            "version": 1,
            "repos": {"example/repo": {"local_only": True, "repo_class": "normal"}},
            "legacy_policy": {"repos": {"example/repo": {"local_only": True, "repo_class": "normal"}}},
        }
        pol_cfg["repo_policy"]["sha256"] = policy_digest(pol_cfg["repo_policy"])
        res_pol = route(node, pol_cfg, self.x["snapshot"], self.x["now"])
        self.assertIsNone(res_pol["placement"])
        self.assertIn({"cand": "codex-remote/gpt-5.4", "reason": "local_only"}, res_pol["excluded"])

        # load_config populates config["orca_remote"] when local-exec.json has a valid orca block
        with config_test_dir() as cfg_dir:
            root = Path(cfg_dir)
            for name in ("routing.json", "lanes.json", "limits.json"):
                (root / name).write_bytes((Path(__file__).resolve().parents[1] / "config" / name).read_bytes())
            loaded_no_exec = load_config(config_dir=root)
            self.assertNotIn("reason", loaded_no_exec)
            self.assertIsNone(loaded_no_exec.get("orca_remote"))
            (root / "local-exec.json").write_text(json.dumps({"orca": disabled_orca}), encoding="utf-8")
            loaded_disabled = load_config(config_dir=root)
            self.assertNotIn("reason", loaded_disabled)
            self.assertIsNone(loaded_disabled.get("orca_remote"))
            (root / "local-exec.json").write_text(json.dumps({"orca": valid_orca}), encoding="utf-8")
            loaded_with_orca = load_config(config_dir=root)
            self.assertNotIn("reason", loaded_with_orca)
            self.assertIsNotNone(loaded_with_orca.get("orca_remote"))
            self.assertIsNone(remote_dispatch_exclusion("codex", "remote-a", orca_config=loaded_with_orca["orca_remote"]))
            self.assertIsNone(remote_dispatch_exclusion("grok", "remote-a", orca_config=loaded_with_orca["orca_remote"]))

    def test_config_metadata_complete(self):
        routing = json.loads(Path("config/routing.json").read_text())
        catalog = json.loads(Path("catalog/model-info.json").read_text())
        catalog_pairs = {(entry["model"], entry["effort"]) for entry in catalog}
        for rating in routing["ratings"]:
            self.assertTrue(rating.get("id"))
            self.assertEqual(rating["effort"], {"small": "medium", "normal": "high", "high": "xhigh"})
            normal_effort = rating["effort"]["normal"]
            self.assertTrue(
                is_allowed_rating_source(rating.get("source"), rating.get("model"), normal_effort),
                rating,
            )
            self.assertEqual(
                rating.get("source"),
                f"catalog/model-info.json#{rating['model']}/{normal_effort}",
            )
            self.assertIn((rating["model"], normal_effort), catalog_pairs)
            self.assertIn(rating.get("family"), VALID_FAMILIES)
        for item in routing["disabled_models"]:
            self.assertIsInstance(item, dict)
            self.assertTrue(isinstance(item.get("model"), str) and item["model"].strip())
            self.assertTrue(isinstance(item.get("source"), str) and item["source"].strip())
        for ban in routing["agent_placement_bans"]:
            self.assertIsInstance(ban, dict)
            self.assertTrue(isinstance(ban.get("agent"), str) and ban["agent"].strip())
            self.assertTrue(isinstance(ban.get("placement"), str) and ban["placement"].strip())
            self.assertTrue(isinstance(ban.get("source"), str) and ban["source"].strip())
        for group_name, families in routing["groups"].items():
            self.assertIsInstance(families, list)
            self.assertTrue(families)
            self.assertTrue(all(f in VALID_FAMILIES for f in families))
            self.assertTrue(isinstance(routing.get("group_sources", {}).get(group_name), str))
            self.assertTrue(routing["group_sources"][group_name].strip())
        for acct_type in ("subscription", "paid"):
            spec = routing["account_windows"][acct_type]
            self.assertIsInstance(spec["required"], list)
            self.assertIsInstance(spec["optional"], list)
            self.assertTrue(isinstance(spec.get("source"), str) and spec["source"].strip())

        lanes = json.loads(Path("config/lanes.json").read_text())["lanes"]
        by_id = {lane["id"]: lane for lane in lanes}
        for retired in ("codex-local", "agy-claude", "claude-local", "cursor-cloud"):
            self.assertNotIn(retired, by_id)
        self.assertIn("claude-cloud", by_id)
        self.assertEqual(by_id["claude-cloud"]["status"], "stopped")
        self.assertIn("gemini-app", by_id)
        self.assertEqual(by_id["gemini-app"]["status"], "forbidden")

        allowed_example_placements = {"local", "remote-a", "agy_cloud", "cursor_cloud", "claude_cloud", "vm_pro", "vm_free"}
        for lane in lanes:
            self.assertNotEqual(lane.get("status"), "live", "unprobed config lanes must not start live")
            self.assertTrue(isinstance(lane.get("source"), str) and lane["source"].strip(), f"missing source on {lane}")
            self.assertIn(lane["placement"], allowed_example_placements)
            if lane["agent"] in ("claude", "cursor"):
                self.assertNotEqual(lane["placement"], "remote-a")
            if lane["status"] != "forbidden":
                for field in ("status", "entry", "submit_point", "probe"):
                    self.assertTrue(isinstance(lane.get(field), str) and lane[field].strip())
                self.assertIsInstance(lane.get("reject_codes"), list)
                self.assertTrue(lane["reject_codes"])

        limits = json.loads(Path("config/limits.json").read_text())
        for key, item in limits.items():
            self.assertIn("value", item, f"missing value in limits.{key}")
            self.assertTrue(isinstance(item.get("source"), str) and item["source"].strip(), f"missing source in limits.{key}")

    def test_load_config_workro_config_dir_and_fail_closed_without_local(self):
        with config_test_dir() as empty_dir:
            cfg = load_config(example_dir=Path(__file__).resolve().parents[1] / "config",
                              env={"WORKRO_CONFIG_DIR": empty_dir})
            self.assertIsInstance(cfg["routing"], dict)
            self.assertIsInstance(cfg["lanes"], dict)
            self.assertIsInstance(cfg["limits"], dict)
            cfg["lanes"] = {
                "lanes": [
                    {
                        "id": "codex-remote",
                        "agent": "codex",
                        "account_lane": "codex",
                        "placement": "remote-a",
                        "priority": 0,
                        "key": "key-a",
                        "status": "live",
                        "entry": "fixture entry",
                        "submit_point": "fixture submit",
                        "reject_codes": [17],
                        "probe": "fixture probe",
                    }
                ]
            }
            node = {
                "id": "n-local-check",
                "type": "review",
                "risk": "normal",
                "repo": "example/repo",
                "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
                "writer": verified_writer("google"),
            }
            cfg["lanes"]["stages"] = self.x["config"]["lanes"]["stages"]
            node["stages"] = [{"name": "review"}]
            res = route(node, cfg, self.x["snapshot"], self.x["now"])
            self.assertEqual(res["reason"], "no_legal_candidate")
            self.assertIn({"cand": "codex-remote/gpt-6.2-sol", "reason": "local_only"}, res["excluded"])

        with config_test_dir() as local_dir:
            for name in ("routing", "limits"):
                doc = self.x["config"][name]
                if name == "limits":
                    doc = dict(doc, plane_caps={"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}})
                (Path(local_dir) / f"{name}.json").write_text(json.dumps(doc))
            # Local policy WITHOUT legacy policy and WITHOUT trusted migration waiver => stays local-only.
            local_policy_no_legacy = {
                "version": 1,
                "sha256": "",
                "repos": {"example/repo": {"local_only": False, "source": "local"}},
            }
            local_policy_no_legacy["sha256"] = policy_digest(local_policy_no_legacy)
            (Path(local_dir) / "repo-policy.json").write_text(json.dumps(local_policy_no_legacy))
            (Path(local_dir) / "lanes.json").write_text(
                json.dumps(
                    {
                        "stages": [{"name": "review", "placement_constraint": "any"}],
                        "lanes": [
                            {
                                "id": "codex-remote",
                                "agent": "codex",
                                "account_lane": "codex",
                                "placement": "remote-b",
                                "priority": 0,
                                "key": "key-a",
                                "status": "live",
                                "entry": "local entry",
                                "submit_point": "local submit",
                                "reject_codes": [17],
                                "probe": "local probe",
                                "source": "local",
                            }
                        ]
                    }
                )
            )
            node = {
                "id": "n-remote-ok",
                "type": "review",
                "risk": "normal",
                "repo": "example/repo",
                "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
                "writer": verified_writer("google"),
            }
            node["stages"] = [{"name": "review"}]
            cfg_no_legacy = load_config(env={"WORKRO_CONFIG_DIR": local_dir})
            res_no_legacy = route(node, cfg_no_legacy, self.x["snapshot"], self.x["now"])
            self.assertEqual(res_no_legacy["reason"], "no_legal_candidate")
            self.assertIn({"cand": "codex-remote/gpt-5.4", "reason": "local_only"}, res_no_legacy["excluded"])

            # Add synthetic legacy policy restricting example/repo to local => load_config merges => route blocks remote-b.
            legacy_file = Path(local_dir) / "legacy-policy.json"
            legacy_file.write_text(json.dumps({"repos": {"example/repo": {"local_only": True}}}))
            local_policy_with_legacy = {
                "version": 1,
                "sha256": "",
                "legacy_policy_path": "legacy-policy.json",
                "repos": {"example/repo": {"local_only": False, "source": "local"}},
            }
            local_policy_with_legacy["sha256"] = policy_digest(local_policy_with_legacy)
            (Path(local_dir) / "repo-policy.json").write_text(json.dumps(local_policy_with_legacy))
            cfg_merged = load_config(env={"WORKRO_CONFIG_DIR": local_dir})
            res_merged = route(node, cfg_merged, self.x["snapshot"], self.x["now"])
            self.assertEqual(res_merged["reason"], "no_legal_candidate")
            self.assertIn({"cand": "codex-remote/gpt-5.4", "reason": "local_only"}, res_merged["excluded"])

            (Path(local_dir) / "lanes.json").write_text("{corrupt")
            cfg_corrupt = load_config(env={"WORKRO_CONFIG_DIR": local_dir})
            self.assertEqual(cfg_corrupt["reason"], "config file invalid JSON: lanes.json")

class RouteDirectLaneTest(unittest.TestCase):
    def _fixture(self, key="direct", status="live"):
        from tests.test_replay import fixture
        x = fixture("R1")
        x["node"]["type"] = "review"
        x["node"]["writer"] = verified_writer("openai")
        routing = x["config"]["routing"]
        routing["ratings"] = [{
            "id": "review-agy-synthetic", "source": "owner line", "task_type": "review",
            "agent": "agy", "family": "google", "group": "google",
            "model": "gemini-4-carbon", "effort": "high", "priority": 0,
        }]
        lane = x["config"]["lanes"]["lanes"][2]
        lane.update({"id": "agy-local-synthetic", "agent": "agy", "account_lane": "agy",
                     "key": key, "status": status, "placement": "local"})
        x["snapshot"]["accounts"] = [{
            "lane": "agy", "account": "acct-synthetic-agy", "family": "google", "group": "google",
            "paid": False, "state": "enough", "windows": {"5h": 80, "7d": 80},
            "cooldown_until": None, "reset_at": None,
        }]
        x["snapshot"]["key_allow"] = []
        x["snapshot"]["local"] = {"state": "enough"}
        return x

    def test_direct_lane_routes_without_key_allow(self):
        x = self._fixture()
        result = route(x["node"], x["config"], x["snapshot"], x["now"])
        self.assertEqual(result["account"], "acct-synthetic-agy")
        self.assertEqual(result["lane_id"], "agy-local-synthetic")

    def test_direct_lane_unknown_capacity_is_blocked(self):
        x = self._fixture()
        x["snapshot"]["accounts"][0]["state"] = "unknown"
        result = route(x["node"], x["config"], x["snapshot"], x["now"])
        self.assertEqual(result["reason"], "no_legal_candidate")
        self.assertIn("capacity_unknown", [item["reason"] for item in result["excluded"]])

    def test_direct_lane_not_live_is_excluded(self):
        x = self._fixture(status="stopped")
        result = route(x["node"], x["config"], x["snapshot"], x["now"])
        self.assertEqual(result["reason"], "no_legal_candidate")
        self.assertIn({"cand": "agy-local-synthetic/gemini-4-carbon", "reason": "lane_not_live"}, result["excluded"])

    def test_gateway_lane_without_key_allow_still_blocked(self):
        x = self._fixture(key="key-synthetic")
        result = route(x["node"], x["config"], x["snapshot"], x["now"])
        self.assertEqual(result["reason"], "no_legal_candidate")
        self.assertIn("key_not_allowed", [item["reason"] for item in result["excluded"]])

    def test_untrusted_direct_marker_has_no_effect(self):
        x = self._fixture(key="key-synthetic")
        x["node"]["key"] = "direct"
        x["snapshot"]["key"] = "direct"
        x["snapshot"]["key_allow"] = [{"key": "direct", "account": "acct-synthetic-agy", "model": "gemini-4-carbon", "allowed": True}]
        result = route(x["node"], x["config"], x["snapshot"], x["now"])
        self.assertEqual(result["reason"], "no_legal_candidate")
        self.assertIn("key_not_allowed", [item["reason"] for item in result["excluded"]])

    def test_rating_matched_lane_without_account_reading_is_excluded(self):
        x = self._fixture()
        x["snapshot"]["accounts"] = []
        result = route(x["node"], x["config"], x["snapshot"], x["now"])
        self.assertEqual(result["reason"], "no_legal_candidate")
        self.assertIn({"cand": "agy-local-synthetic/gemini-4-carbon", "reason": "account_reading_missing"}, result["excluded"])

    def _assert_excluded(self, x, reason):
        result = route(x["node"], x["config"], x["snapshot"], x["now"])
        self.assertIsNone(result["placement"], result)
        reasons = [entry["reason"] for entry in result["excluded"]]
        self.assertIn(reason, reasons)
        return reasons

    def _summary(self, details):
        from datetime import datetime, timezone
        from workro.readings import parse_capacity_summary

        x = self._fixture()
        stamp = "2026-12-09T17:47:29Z"
        x["now"] = x["snapshot"]["taken_at"] = stamp
        text = (f"实时余量（阈值 10%，生成于 {stamp}）\n"
                "通道  账户  关键窗口剩余  状态  重置/恢复  来源\n"
                + "\n".join(details))
        x["snapshot"]["accounts"] = parse_capacity_summary(
            text,
            now=datetime(2026, 12, 9, 17, 47, 29, tzinfo=timezone.utc),
            readings_map=x["config"]["readings_map"],
        )
        x["config"]["routing"]["ratings"][0]["group"] = "Gemini Models"
        return x

    def test_agy_summary_failed_row_invalidates_enough_row(self):
        x = self._summary([
            "agy  acct-synthetic-agy  Gemini Models/5h 80% · Gemini Models/weekly 80% · 够用的组：Gemini Models  可用  -  实测",
            "agy  acct-synthetic-agy  拉取失败  未知  -  实测",
        ])
        self.assertEqual([(a["group"], a["state"]) for a in x["snapshot"]["accounts"]
                          if a["account"] == "acct-synthetic-agy"],
                         [("Gemini Models", "enough"), ("unknown", "unknown")])
        self._assert_excluded(x, "invalid_account")

    def test_agy_summary_case_variant_bucket_is_invalid(self):
        x = self._summary([
            "agy  acct-synthetic-agy  Gemini Models/5h 80% · Gemini Models/weekly 80% · "
            "gemini models/5h 0% · gemini models/weekly 0% · 够用的组：Gemini Models  部分受限  -  实测",
        ])
        self.assertEqual([(a["group"], a["state"]) for a in x["snapshot"]["accounts"]
                          if a["account"] == "acct-synthetic-agy"],
                         [("Gemini Models", "enough"), ("gemini models", "exhausted")])
        self._assert_excluded(x, "invalid_account")

    def test_agy_account_multiple_quota_groups_matches_rating_group(self):
        x = self._fixture()
        base = dict(x["snapshot"]["accounts"][0], group="Gemini Models")
        other = dict(base, group="Claude and GPT models", family="anthropic",
                     state="exhausted", windows={"5h": 0, "7d": 0})
        x["config"]["routing"]["ratings"][0]["group"] = "Gemini Models"
        x["snapshot"]["accounts"] = [base, other]
        result = route(x["node"], x["config"], x["snapshot"], x["now"])
        self.assertEqual(result["account"], "acct-synthetic-agy")

    def test_agy_multi_bucket_accounts_keep_paid_selection_valid(self):
        from workro.route import parse_accounts
        from tests.test_replay import fixture

        x = fixture("R1")
        rows = x["snapshot"]["accounts"]
        for row in rows:
            if row["group"] == "openai" and not row["paid"]:
                row.update(state="exhausted", windows={"5h": 0, "7d": 0})
            if row.get("paid") is False and row.get("group") != "openai":
                row.update(state="exhausted", windows={"5h": 0, "7d": 0})
            if row["lane"] == "agy":
                row["group"] = "Gemini Models"
        rows.append({"lane": "agy", "account": "acct-c1", "family": "anthropic",
                     "group": "Claude and GPT models", "paid": False, "state": "exhausted",
                     "windows": {"5h": 0, "7d": 0}})
        routing = x["config"]["routing"]
        routing["groups"].update({"Gemini Models": ["google"], "Claude and GPT models": ["anthropic"]})
        self.assertIsNotNone(parse_accounts(rows, routing, x["config"]["lanes"]))
        result = route(x["node"], x["config"], x["snapshot"], x["now"])
        self.assertEqual(result["account"], "acct-paid", result)

    def test_agy_two_bucket_paid_readings_keyed_by_group(self):
        from tests.test_replay import fixture
        from workro.route import parse_accounts

        ratings = {
            "Gemini Models": {"id": "review-agy-gemini", "source": "owner line", "task_type": "review",
                              "agent": "agy", "family": "google", "group": "Gemini Models",
                              "model": "gemini-2.5-pro", "effort": "high", "priority": 0},
            "Claude and GPT models": {"id": "review-agy-claude", "source": "owner line", "task_type": "review",
                                      "agent": "claude", "family": "anthropic", "group": "Claude and GPT models",
                                      "model": "claude-sonnet-4-6", "effort": "high", "priority": 0},
        }

        def build(rating_group, paid_accounts, claude_sub_state, paid_first_gemini):
            x = fixture("R1")
            x["node"]["writer"] = verified_writer("openai")
            agy_lane = dict(x["config"]["lanes"]["lanes"][2], id="agy-local", agent="agy",
                            account_lane="agy", key="direct", status="live", placement="local")
            x["config"]["lanes"]["lanes"] = [agy_lane, dict(agy_lane, id="agy-claude", agent="claude")]
            routing = x["config"]["routing"]
            routing["groups"] = {"openai": ["openai"], "Gemini Models": ["google"],
                                 "Claude and GPT models": ["anthropic"]}
            routing["group_members"] = {"Gemini Models": ["acct-agy-sub"],
                                        "Claude and GPT models": ["acct-agy-sub"]}
            routing["paid_accounts"] = paid_accounts
            routing["ratings"] = [ratings[rating_group]]
            paid_gemini = {"lane": "agy", "account": "acct-agy-paid", "family": "google", "group": "Gemini Models",
                           "paid": True, "state": "enough", "windows": {"5h": 80, "7d": 80},
                           "cooldown_until": None, "reset_at": None}
            paid_claude = dict(paid_gemini, family="anthropic", group="Claude and GPT models")
            sub_gemini = dict(paid_gemini, account="acct-agy-sub", paid=False,
                              state="exhausted", windows={"5h": 0, "7d": 0})
            sub_claude = dict(sub_gemini, family="anthropic", group="Claude and GPT models",
                              state=claude_sub_state,
                              windows={"5h": 0, "7d": 0} if claude_sub_state == "exhausted" else {"5h": 50, "7d": 50})
            paid_pair = [paid_gemini, paid_claude] if paid_first_gemini else [paid_claude, paid_gemini]
            x["snapshot"]["accounts"] = paid_pair + [sub_gemini, sub_claude]
            x["snapshot"]["key_allow"] = []
            self.assertIsNotNone(parse_accounts(x["snapshot"]["accounts"], routing, x["config"]["lanes"]))
            return x

        cases = (
            ("unregistered_bucket", {"Gemini Models": ["acct-agy-paid"]}, "exhausted"),
            ("subscription_not_exhausted",
             {"Gemini Models": ["acct-agy-paid"], "Claude and GPT models": ["acct-agy-paid"]}, "unknown"),
        )
        for case, paid_reg, claude_sub_state in cases:
            for paid_first_gemini in (True, False):
                with self.subTest(case=case, paid_first_gemini=paid_first_gemini):
                    valid_x = build("Gemini Models", paid_reg, claude_sub_state, paid_first_gemini)
                    valid_res = route(valid_x["node"], valid_x["config"], valid_x["snapshot"], valid_x["now"])
                    self.assertEqual(valid_res.get("account"), "acct-agy-paid", valid_res)
                    self.assertEqual(valid_res.get("lane_id"), "agy-local", valid_res)

                    blocked_x = build("Claude and GPT models", paid_reg, claude_sub_state, paid_first_gemini)
                    blocked_res = route(blocked_x["node"], blocked_x["config"], blocked_x["snapshot"], blocked_x["now"])
                    self.assertEqual(blocked_res.get("reason"), "no_legal_candidate", blocked_res)
                    self.assertIn(
                        {"cand": "agy-claude/claude-sonnet-4-6/acct-agy-paid", "reason": "subscription_not_exhausted"},
                        blocked_res["excluded"],
                    )

    def test_codex_contradictory_group_or_provider_alias_is_invalid(self):
        from tests.test_replay import fixture

        for lane, group in (("codex", "unknown"), ("openai", "openai")):
            with self.subTest(lane=lane, group=group):
                x = fixture("R1")
                x["snapshot"]["accounts"].append({
                    "lane": lane, "account": "acct-a5", "family": "openai", "group": group,
                    "paid": False, "state": "exhausted", "windows": {"5h": 0, "7d": 0},
                })
                result = route(x["node"], x["config"], x["snapshot"], x["now"])
                self.assertNotEqual(result["account"], "acct-a5")
                self.assertTrue(any(e["cand"].endswith("/acct-a5") and e["reason"] == "invalid_account"
                                    for e in result["excluded"]), result)

    def test_agy_contradictory_group_and_identity_variants_are_invalid(self):
        variants = [dict(group=group) for group in (None, "", "unknown", " google ", "Google", "Gemini Models")]
        variants += [dict(lane=" agy "), dict(lane="gemini"), dict(account=" acct-synthetic-agy "),
                     dict(account="ACCT-SYNTHETIC-AGY")]
        for variant in variants:
            with self.subTest(variant=variant):
                x = self._fixture()
                row = dict(x["snapshot"]["accounts"][0], state="exhausted")
                row.update(variant)
                if variant == {"group": None}:
                    row.pop("group")
                x["snapshot"]["accounts"].append(row)
                result = route(x["node"], x["config"], x["snapshot"], x["now"]); self.assertTrue(result["reason"] in ("readings_invalid", "no_legal_candidate")); self.assertTrue(any(e["reason"] == "invalid_account" for e in result.get("excluded", [])) or result["reason"] == "readings_invalid")

    def test_direct_lane_rejects_unknown_account_from_summary(self):
        x = self._summary([
            "agy  -  Gemini Models/5h 80% · Gemini Models/weekly 80% · 够用的组：Gemini Models  可用  -  实测",
        ])
        self.assertFalse(any(a["account"] == "unknown" for a in x["snapshot"]["accounts"]))
        self.assertEqual(
            [a for a in x["snapshot"]["accounts"] if a["group"] == "Gemini Models"],
            [],
        )
        self.assertEqual(route(x["node"], x["config"], x["snapshot"], x["now"])["reason"], "no_legal_candidate")

    def test_direct_lane_rejects_non_strict_account_tokens(self):
        for account in ("UNKNOWN", "acct bad", " acct-synthetic-agy ", "-", None):
            with self.subTest(account=account):
                x = self._fixture()
                x["snapshot"]["accounts"][0]["account"] = account
                self.assertEqual(route(x["node"], x["config"], x["snapshot"], x["now"])["reason"], "readings_invalid")

    def test_direct_lane_single_reason_gates(self):
        cases = (
            ("exhausted", "capacity_exhausted"),
            ("untrusted_source", "capability_unrated"),
            ("writer_family", "writer_family"),
            ("forbidden", "lane_forbidden"),
        )
        for name, reason in cases:
            with self.subTest(name=name):
                x = self._fixture(status="forbidden") if name == "forbidden" else self._fixture()
                if name == "exhausted":
                    x["snapshot"]["accounts"][0]["state"] = "exhausted"
                    self.assertNotIn("key_allows_only_exhausted", self._assert_excluded(x, reason))
                elif name == "untrusted_source":
                    x["config"]["routing"]["ratings"][0]["source"] = "untrusted"
                    self._assert_excluded(x, reason)
                elif name == "writer_family":
                    x["node"]["writer"] = verified_writer("google")
                    self._assert_excluded(x, reason)
                else:
                    self._assert_excluded(x, reason)

    def test_direct_lane_placement_gates(self):
        for placement, constraint, expected in (
            ("remote-test", "any", "agent_placement_banned"),
            ("agy_cloud", "local_only", "local_only"),
            ("local", "host:agy_cloud", "placement_constraint"),
        ):
            with self.subTest(expected=expected):
                x = self._fixture()
                x["config"]["lanes"]["lanes"][2]["placement"] = placement
                x["config"]["lanes"]["stages"][0]["placement_constraint"] = constraint
                if constraint == "local_only":
                    x["node"]["data"]["task_local_only"] = True
                self._assert_excluded(x, expected)

    def test_agy_account_duplicate_same_lane_account_group_invalid(self):
        x = self._fixture()
        x["config"]["routing"]["ratings"][0]["group"] = "Gemini Models"
        x["config"]["routing"]["groups"]["Gemini Models"] = ["google"]
        first = dict(x["snapshot"]["accounts"][0], group="Gemini Models", state="enough", windows={"5h": 80, "7d": 80})
        second = dict(first, state="exhausted", windows={"5h": 0, "7d": 0})
        x["snapshot"]["accounts"] = [first, second]
        result = route(x["node"], x["config"], x["snapshot"], x["now"])
        self.assertEqual(result.get("reason"), "no_legal_candidate", result)
        self.assertIn("invalid_account", [item["reason"] for item in result["excluded"]])


class LaneModelFamiliesRouteTest(unittest.TestCase):
    NOW = "2026-12-09T00:00:00Z"

    def _build_env(
        self,
        *,
        ratings,
        accounts,
        model_families=None,
        include_grok_lane=True,
        include_codex_lane=False,
        risk="normal",
        node_type="review",
        writer_family="openai",
        bundle_assign=False,
    ):
        lanes = [route_lane("cursor-local", agent="cursor", account_lane="cursor", entry="cursor-agent")]
        rmap_lanes = {
            "cursor": {"group": "cursor", "required_windows": ["cursor_models"]},
        }
        if model_families is not None:
            rmap_lanes["cursor"]["model_families"] = model_families
        groups = {"cursor": ["cursor", "xai"]}
        group_members = {
            "cursor": [a["account"] for a in accounts if a.get("group") == "cursor"] or ["acct-cur-1"],
        }
        if include_grok_lane:
            lanes.append(route_lane("grok-local", agent="grok", account_lane="grok", priority=1, entry="grok"))
            rmap_lanes["grok"] = {"group": "xai", "required_windows": ["7d"]}
            groups["xai"] = ["xai"]
            group_members["xai"] = [a["account"] for a in accounts if a.get("group") == "xai"] or ["acct-grok-1"]
        if include_codex_lane:
            lanes.append(route_lane("codex-local", agent="codex", account_lane="codex", entry="codex"))
            rmap_lanes["codex"] = {"group": "openai", "required_windows": ["5h", "7d"]}
            groups["openai"] = ["openai"]
            group_members["openai"] = [a["account"] for a in accounts if a.get("group") == "openai"] or ["acct-oai-1"]

        routing = {
            "ratings": ratings,
            "groups": groups,
            "group_members": group_members,
            "model_tiers": {"gpt-5.4": "L", "grok-4": "L", "composer-1": "L"},
        }
        if bundle_assign:
            routing["tier_table"] = [{"task_type": node_type, "tier": "high"}]
            routing["model_family"] = [
                {"prefix": "grok", "family": "xai"},
                {"prefix": "composer", "family": "cursor"},
                {"prefix": "gpt-", "family": "openai"},
            ]
        node = {
            "id": "n-mf-1",
            "type": node_type,
            "risk": risk,
            "repo": "example/repo",
            "stages": [{"name": node_type}],
            "data": node_data(),
        }
        if bundle_assign:
            node["bundle_assign"] = True
        elif node_type == "review":
            node["writer"] = verified_writer(writer_family)

        config = {
            "routing": routing,
            "lanes": {
                "stages": [{"name": node_type, "placement_constraint": "any"}],
                "lanes": lanes,
            },
            "repo_policy": fixed_sha_policy({"example/repo": {"local_only": False}}),
            "limits": limits(),
            "readings_map": {"lanes": rmap_lanes, "providers": {}, "valid": True},
        }
        snapshot = {
            "taken_at": self.NOW,
            "accounts": accounts,
            "key_allow": [],
            "local": {"state": "enough"},
        }
        return node, config, snapshot

    @staticmethod
    def _cursor_account(name, *, state="enough", pct=80):
        return account_row(name, lane="cursor", family="cursor", group="cursor", state=state, windows={"cursor_models": pct})

    @staticmethod
    def _grok_account(name, *, state="enough", pct=80):
        return account_row(name, lane="grok", family="xai", group="xai", state=state, windows={"7d": pct})

    @staticmethod
    def _codex_account(name, *, state="enough", pct=80):
        return account_row(name, lane="codex", family="openai", group="openai", state=state, windows={"5h": pct, "7d": pct})

    @staticmethod
    def _rating(rid, agent, family, group, model, *, priority=0, task_type="review", roles=None, tiers=None):
        extra = {}
        if roles is not None:
            extra["roles"] = roles
        if tiers is not None:
            extra["tiers"] = tiers
        return route_rating(rid, task_type=task_type, agent=agent, family=family, group=group, model=model, priority=priority, **extra)

    def test_model_families_absent_keeps_routing_unchanged(self):
        """Acceptance (1): with no model_families map, existing routing behavior is unchanged."""
        from tests.test_replay import fixture

        r1 = fixture("R1")
        self.assertNotIn("model_families", r1["config"]["readings_map"]["lanes"].get("cursor", {}))
        r1_res = route(r1["node"], r1["config"], r1["snapshot"], r1["now"])
        self.assertEqual(r1_res["task_id"], "n-replay-r1")
        self.assertEqual(r1_res["agent"], "codex")
        self.assertEqual(r1_res["account"], "acct-a5")
        self.assertEqual(r1_res["model"], "gpt-5.4")
        self.assertEqual(r1_res["family"], "openai")

        # Without model_families on cursor, grok-4.7 (xai) stays excluded as account_family_mismatch.
        ratings = [
            self._rating("cur-grok", "cursor", "xai", "cursor", "grok-4.7", priority=0),
            self._rating("cur-comp", "cursor", "cursor", "cursor", "composer", priority=1),
        ]
        node, config, snapshot = self._build_env(
            ratings=ratings,
            accounts=[self._cursor_account("acct-cur-1")],
            model_families=None,
            include_grok_lane=False,
        )
        res = route(node, config, snapshot, self.NOW)
        self.assertEqual(res["model"], "composer")
        self.assertEqual(res["family"], "cursor")
        self.assertIn(
            {"cand": "cursor-local/grok-4.7/acct-cur-1", "reason": "account_family_mismatch"},
            res["excluded"],
        )

    def test_model_families_absent_model_falls_back_to_lane_family(self):
        """Acceptance (2): a model absent from model_families falls back to the lane family."""
        ratings = [
            self._rating("cur-comp", "cursor", "cursor", "cursor", "composer", priority=0),
            self._rating("cur-comp-bad", "cursor", "xai", "cursor", "composer", priority=1),
        ]
        node, config, snapshot = self._build_env(
            ratings=ratings,
            accounts=[self._cursor_account("acct-cur-1")],
            model_families={"grok-4.7": "xai"},
            include_grok_lane=False,
        )
        res = route(node, config, snapshot, self.NOW)
        self.assertEqual(res["agent"], "cursor")
        self.assertEqual(res["model"], "composer")
        self.assertEqual(res["family"], "cursor")
        self.assertIn(
            {"cand": "cursor-local/composer/acct-cur-1", "reason": "account_family_mismatch"},
            res["excluded"],
        )

    def test_model_families_mismatch_with_rating_family_excluded(self):
        """Acceptance (3): mapped family must equal rating's declared family or stay excluded with account_family_mismatch."""
        # Rating declares cursor for grok-4.7, which is mapped to xai -> must be refused (account_family_mismatch).
        node_bad, cfg_bad, snap_bad = self._build_env(
            ratings=[
                self._rating("cur-grok-wrong-cur", "cursor", "cursor", "cursor", "grok-4.7", priority=0),
                self._rating("cur-grok-wrong-oai", "cursor", "openai", "cursor", "grok-4.7", priority=1),
            ],
            accounts=[self._cursor_account("acct-cur-1")],
            model_families={"grok-4.7": "xai"},
            include_grok_lane=False,
            writer_family="anthropic",
        )
        res_bad = route(node_bad, cfg_bad, snap_bad, self.NOW)
        self.assertEqual(res_bad["reason"], "no_legal_candidate")
        self.assertIn(
            {"cand": "cursor-local/grok-4.7/acct-cur-1", "reason": "account_family_mismatch"},
            res_bad["excluded"],
        )

        # Positive counterpart: matching rating family xai routes cleanly.
        node_ok, cfg_ok, snap_ok = self._build_env(
            ratings=[self._rating("cur-grok-ok", "cursor", "xai", "cursor", "grok-4.7", priority=0)],
            accounts=[self._cursor_account("acct-cur-1")],
            model_families={"grok-4.7": "xai"},
            include_grok_lane=False,
            writer_family="anthropic",
        )
        res_ok = route(node_ok, cfg_ok, snap_ok, self.NOW)
        self.assertEqual(res_ok["agent"], "cursor")
        self.assertEqual(res_ok["model"], "grok-4.7")
        self.assertEqual(res_ok["family"], "xai")
        self.assertEqual(res_ok["account"], "acct-cur-1")

    def test_model_families_cursor_high_risk_review_pair_and_same_family_dedupe(self):
        """Acceptance (4): grok-4.7 + composer via cursor count as two families; grok via cursor + grok via grok count as one."""
        mf = {"grok-4.7": "xai"}

        # (a) High-risk review: grok-4.7 (xai) + composer (cursor) through cursor lane -> 2 independent families.
        node_two, cfg_two, snap_two = self._build_env(
            ratings=[
                self._rating("cur-grok", "cursor", "xai", "cursor", "grok-4.7", priority=0),
                self._rating("cur-comp", "cursor", "cursor", "cursor", "composer", priority=1),
            ],
            accounts=[
                self._cursor_account("acct-cur-1", pct=90),
                self._cursor_account("acct-cur-2", pct=80),
            ],
            model_families=mf,
            include_grok_lane=False,
            risk="high",
            writer_family="openai",
        )
        res_two = route(node_two, cfg_two, snap_two, self.NOW)
        self.assertIn("second_reviewer", res_two, res_two)
        second = res_two["second_reviewer"]
        self.assertEqual({res_two["family"], second["family"]}, {"xai", "cursor"})
        self.assertEqual({res_two["model"], second["model"]}, {"grok-4.7", "composer"})
        self.assertEqual({res_two["account"], second["account"]}, {"acct-cur-1", "acct-cur-2"})

        # (b) High-risk review: grok-4.7 via cursor (xai) + grok-4.7 via grok lane (xai) -> only 1 family -> refused.
        node_one, cfg_one, snap_one = self._build_env(
            ratings=[
                self._rating("cur-grok", "cursor", "xai", "cursor", "grok-4.7", priority=0),
                self._rating("grk-grok", "grok", "xai", "xai", "grok-4.7", priority=1),
            ],
            accounts=[
                self._cursor_account("acct-cur-1", pct=90),
                self._grok_account("acct-grok-1", pct=85),
            ],
            model_families=mf,
            include_grok_lane=True,
            risk="high",
            writer_family="openai",
        )
        res_one = route(node_one, cfg_one, snap_one, self.NOW)
        self.assertEqual(res_one["reason"], "two_reviewer_families_unavailable", res_one)
        self.assertNotIn(
            {"cand": "cursor-local/grok-4.7/acct-cur-1", "reason": "account_family_mismatch"},
            res_one["excluded"],
        )

        # (c) Bundle high-tier review pair: same two-family vs one-family distinction.
        writer_rating = self._rating(
            "oai-w", "codex", "openai", "openai", "gpt-5.4",
            priority=0, task_type="implement", roles=["writer"], tiers=["high"],
        )
        cur_grok_r = self._rating(
            "cur-grok-r", "cursor", "xai", "cursor", "grok-4.7",
            priority=0, task_type="implement", roles=["reviewer"], tiers=["high"],
        )
        cur_comp_r = self._rating(
            "cur-comp-r", "cursor", "cursor", "cursor", "composer",
            priority=1, task_type="implement", roles=["reviewer"], tiers=["high"],
        )
        grk_grok_r = self._rating(
            "grk-grok-r", "grok", "xai", "xai", "grok-4.7",
            priority=1, task_type="implement", roles=["reviewer"], tiers=["high"],
        )

        b_node_two, b_cfg_two, b_snap_two = self._build_env(
            ratings=[writer_rating, cur_grok_r, cur_comp_r],
            accounts=[
                self._codex_account("acct-oai-1"),
                self._cursor_account("acct-cur-1", pct=90),
                self._cursor_account("acct-cur-2", pct=80),
            ],
            model_families=mf,
            include_grok_lane=False,
            include_codex_lane=True,
            risk="high",
            node_type="implement",
            bundle_assign=True,
        )
        b_res_two = route(b_node_two, b_cfg_two, b_snap_two, self.NOW)
        self.assertEqual(b_res_two["writer"]["family"], "openai", b_res_two)
        self.assertEqual({r["family"] for r in b_res_two["reviewers"]}, {"xai", "cursor"})
        self.assertEqual({r["model"] for r in b_res_two["reviewers"]}, {"grok-4.7", "composer"})

        b_node_one, b_cfg_one, b_snap_one = self._build_env(
            ratings=[writer_rating, cur_grok_r, grk_grok_r],
            accounts=[
                self._codex_account("acct-oai-1"),
                self._cursor_account("acct-cur-1", pct=90),
                self._grok_account("acct-grok-1", pct=85),
            ],
            model_families=mf,
            include_grok_lane=True,
            include_codex_lane=True,
            risk="high",
            node_type="implement",
            bundle_assign=True,
        )
        b_res_one = route(b_node_one, b_cfg_one, b_snap_one, self.NOW)
        self.assertEqual(b_res_one["reason"], "insufficient_reviewers", b_res_one)
        self.assertNotIn(
            {"cand": "cursor-local/grok-4.7/acct-cur-1", "reason": "account_family_mismatch"},
            b_res_one["excluded"],
        )

    def test_high_risk_multiple_writer_lineages_route_both_blind_steps(self):
        ratings = [self._rating("cur-comp", "cursor", "cursor", "cursor", "composer", priority=0),
                   self._rating("cur-grok", "cursor", "xai", "cursor", "grok-4.7", priority=1),
                   self._rating("writer", "codex", "openai", "openai", "gpt-5.4", priority=2)]
        node, config, snapshot = self._build_env(
            ratings=ratings, accounts=[self._cursor_account("acct-cur-1"), self._cursor_account("acct-cur-2"),
                                       self._codex_account("acct-oai-1")], model_families={"grok-4.7": "xai"},
            include_grok_lane=False, include_codex_lane=True, risk="high", writer_family="google",
        )
        node["writer"]["actual_families"] = ["google", "openai"]
        first = route(node, config, snapshot, self.NOW, required_reviewer_families=2)
        self.assertEqual((first["family"], first["second_reviewer"]["family"]), ("cursor", "xai"))
        second = route(node, config, snapshot, self.NOW, review_excluded_families={"cursor"}, required_reviewer_families=1)
        self.assertEqual(second["family"], "xai")
        config["routing"]["ratings"] = [ratings[0], ratings[2]]
        refused = route(node, config, snapshot, self.NOW, required_reviewer_families=2)
        self.assertEqual(refused["reason"], "two_reviewer_families_unavailable")

    def test_model_families_writer_family_exclusion(self):
        """Acceptance (5): writer and reviewer on the same mapped family are still refused (writer_family)."""
        mf = {"grok-4.7": "xai"}

        # (a) Writer is xai; grok-4.7 via cursor (mapped xai) is refused with writer_family.
        node_xai, cfg_xai, snap_xai = self._build_env(
            ratings=[self._rating("cur-grok", "cursor", "xai", "cursor", "grok-4.7", priority=0)],
            accounts=[self._cursor_account("acct-cur-1")],
            model_families=mf,
            include_grok_lane=False,
            writer_family="xai",
        )
        res_xai = route(node_xai, cfg_xai, snap_xai, self.NOW)
        self.assertEqual(res_xai["reason"], "no_legal_candidate")
        self.assertIn({"cand": "cursor-local/grok-4.7", "reason": "writer_family"}, res_xai["excluded"])

        # (b) Even if a rating misdeclares family='cursor' for grok-4.7, mapped acct_family='xai' hits writer_family.
        node_mislabeled, cfg_mislabeled, snap_mislabeled = self._build_env(
            ratings=[self._rating("cur-grok-mis", "cursor", "cursor", "cursor", "grok-4.7", priority=0)],
            accounts=[self._cursor_account("acct-cur-1")],
            model_families=mf,
            include_grok_lane=False,
            writer_family="xai",
        )
        res_mislabeled = route(node_mislabeled, cfg_mislabeled, snap_mislabeled, self.NOW)
        self.assertEqual(res_mislabeled["reason"], "no_legal_candidate")
        self.assertIn(
            {"cand": "cursor-local/grok-4.7/acct-cur-1", "reason": "writer_family"},
            res_mislabeled["excluded"],
        )

        # (c) Writer is cursor; grok-4.7 via cursor (mapped xai) is allowed while composer (cursor) is refused.
        node_cur, cfg_cur, snap_cur = self._build_env(
            ratings=[
                self._rating("cur-comp", "cursor", "cursor", "cursor", "composer", priority=0),
                self._rating("cur-grok", "cursor", "xai", "cursor", "grok-4.7", priority=1),
            ],
            accounts=[self._cursor_account("acct-cur-1")],
            model_families=mf,
            include_grok_lane=False,
            writer_family="cursor",
        )
        res_cur = route(node_cur, cfg_cur, snap_cur, self.NOW)
        self.assertEqual(res_cur["model"], "grok-4.7")
        self.assertEqual(res_cur["family"], "xai")
        self.assertIn({"cand": "cursor-local/composer", "reason": "writer_family"}, res_cur["excluded"])

    def test_model_families_malformed_in_memory_fails_closed(self):
        """Defense in depth: unvalidated non-dict model_families in memory fails closed."""
        node, cfg, snap = self._build_env(
            ratings=[self._rating("cur-comp", "cursor", "cursor", "cursor", "composer", priority=0)],
            accounts=[self._cursor_account("acct-cur-1")],
            model_families=["xai"],
            include_grok_lane=False,
            writer_family="openai",
        )
        res = route(node, cfg, snap, self.NOW)
        self.assertEqual(res["reason"], "no_legal_candidate")
        self.assertIn(
            {"cand": "cursor-local/composer/acct-cur-1", "reason": "account_family_mismatch"},
            res["excluded"],
        )


class ReviewPlacementDeliveryTest(unittest.TestCase):
    NOW = "2026-12-09T17:49:36+00:00"

    def _build_env(self, **kwargs):
        return review_delivery_env(now=self.NOW, **kwargs)

    def test_deliverable_review_placements_constant(self):
        from workro.route import DELIVERABLE_REVIEW_PLACEMENTS

        self.assertIsInstance(DELIVERABLE_REVIEW_PLACEMENTS, frozenset)
        self.assertEqual(DELIVERABLE_REVIEW_PLACEMENTS, frozenset({"local", "remote-a", "agy_cloud", "agy_native_cloud", "claude_cloud", "codex_cloud"}))

    def _pause_agy_cloud(self, config):
        for lane in config["lanes"]["lanes"]:
            if lane.get("id") == "agy-cloud":
                lane["paused"] = True

    def test_a_local_review_at_capacity_with_cloud_rating_returns_backpressure(self):
        extra = [
            {
                "id": "grok-remote",
                "agent": "grok",
                "account_lane": "grok",
                "placement": "remote-a",
                "priority": 1,
                "key": "direct",
                "status": "live",
                "entry": "orca orchestration worker-start",
                "submit_point": "dispatch accepted",
                "reject_codes": [17],
                "probe": "fixture probe",
            },
        ]
        node, config, snapshot = self._build_env(
            local_state="exhausted",
            extra_non_local_lanes=extra,
        )
        self._pause_agy_cloud(config)
        res = route(node, config, snapshot, self.NOW)
        self.assertIsNone(res["placement"], res)
        self.assertEqual(res["reason"], "backpressure", res)
        self.assertIn(
            {"cand": "agy-cloud/gemini-2.5-pro", "reason": "lane_paused"},
            res["excluded"],
        )
        self.assertIn(
            {"cand": "grok-remote/grok-4", "reason": "review_placement_not_deliverable"},
            res["excluded"],
        )
        self.assertIn(
            {"cand": "grok-local/grok-4/acct-b1", "reason": "local_capacity"},
            res["excluded"],
        )

    def test_b_local_slot_free_picks_off_machine_cross_family_review_lane(self):
        node, config, snapshot = self._build_env(local_state="enough")
        res = route(node, config, snapshot, self.NOW)
        self.assertEqual(res["placement"], "agy_cloud", res)
        self.assertEqual(res["lane_id"], "agy-cloud", res)
        self.assertEqual(res["family"], "google", res)
        self.assertEqual(res["agent"], "agy", res)

    def test_c_review_with_only_cloud_ratings_and_no_local_lane_selects_agy_cloud(self):
        for local_state in ("enough", "exhausted"):
            with self.subTest(local_state=local_state):
                node, config, snapshot = self._build_env(
                    local_state=local_state,
                    include_local_review_lanes=False,
                )
                config["routing"]["ratings"] = [
                    r for r in config["routing"]["ratings"] if r["id"] == "review-agy"
                ]
                res = route(node, config, snapshot, self.NOW)
                self.assertEqual(res["placement"], "agy_cloud", res)
                self.assertEqual(res["lane_id"], "agy-cloud", res)
                self.assertEqual(res["family"], "google", res)
                self.assertEqual(res["agent"], "agy", res)

    def test_d_implement_nodes_still_route_to_cloud_placements_unchanged(self):
        node, config, snapshot = self._build_env(
            node_type="implement",
            local_state="exhausted",
        )
        res = route(node, config, snapshot, self.NOW)
        self.assertEqual(res["placement"], "agy_cloud", res)
        self.assertEqual(res["lane_id"], "agy-cloud", res)
        self.assertEqual(res["agent"], "agy", res)
        self.assertFalse(
            any(e["reason"] == "review_placement_not_deliverable" for e in res["excluded"]),
            res["excluded"],
        )

    def test_local_review_non_capacity_blocker_still_returns_no_legal_candidate(self):
        # Local grok quota exhausted while local capacity is also exhausted -> no_legal_candidate (not backpressure).
        node, config, snapshot = self._build_env(local_state="exhausted")
        self._pause_agy_cloud(config)
        for acct in snapshot["accounts"]:
            if acct["lane"] == "grok":
                acct["state"] = "exhausted"
                acct["windows"] = {"5h": 0, "7d": 0}
        res = route(node, config, snapshot, self.NOW)
        self.assertIsNone(res["placement"], res)
        self.assertEqual(res["reason"], "no_legal_candidate", res)
        self.assertIn(
            {"cand": "agy-cloud/gemini-2.5-pro", "reason": "lane_paused"},
            res["excluded"],
        )
        self.assertIn(
            {"cand": "grok-local/grok-4/acct-b1", "reason": "capacity_exhausted"},
            res["excluded"],
        )

        # agy-claude below 5h threshold while local capacity is also exhausted -> agy_claude_5h_threshold, not backpressure.
        node2, config2, snapshot2 = self._build_env(
            local_state="exhausted",
            include_local_review_lanes=False,
            include_second_local_family=True,
        )
        config2["lanes"]["lanes"] = [lane for lane in config2["lanes"]["lanes"] if lane.get("id") != "agy-cloud"]
        config2["lanes"]["lanes"][-1].update({"id": "agy-claude", "account_lane": "agy"})
        snapshot2["accounts"] = [
            {
                "lane": "agy",
                "account": "acct-agy-c1",
                "family": "anthropic",
                "group": "anthropic",
                "paid": False,
                "state": "enough",
                "windows": {"5h": 20, "7d": 80},
                "cooldown_until": None,
                "reset_at": None,
            },
        ]
        res2 = route(node2, config2, snapshot2, self.NOW)
        self.assertIsNone(res2["placement"], res2)
        self.assertEqual(res2["reason"], "no_legal_candidate", res2)
        self.assertIn(
            {"cand": "agy-claude/claude-sonnet-4-6/acct-agy-c1", "reason": "agy_claude_5h_threshold"},
            res2["excluded"],
        )

    def test_high_risk_review_backpressure_requires_two_distinct_local_families(self):
        # One cross-family local lane at capacity cannot satisfy high-risk review even after local slot frees.
        node_one, config_one, snapshot_one = self._build_env(
            risk="high",
            local_state="exhausted",
            include_second_local_family=False,
        )
        self._pause_agy_cloud(config_one)
        res_one = route(node_one, config_one, snapshot_one, self.NOW)
        self.assertIsNone(res_one["placement"], res_one)
        self.assertEqual(res_one["reason"], "no_legal_candidate", res_one)

        # Two distinct cross-family local lanes at capacity -> backpressure.
        node_two, config_two, snapshot_two = self._build_env(
            risk="high",
            local_state="exhausted",
            include_second_local_family=True,
        )
        self._pause_agy_cloud(config_two)
        res_two = route(node_two, config_two, snapshot_two, self.NOW)
        self.assertIsNone(res_two["placement"], res_two)
        self.assertEqual(res_two["reason"], "backpressure", res_two)
        self.assertIn(
            {"cand": "agy-cloud/gemini-2.5-pro", "reason": "lane_paused"},
            res_two["excluded"],
        )
        self.assertIn(
            {"cand": "grok-local/grok-4/acct-b1", "reason": "local_capacity"},
            res_two["excluded"],
        )
        self.assertIn(
            {"cand": "claude-local/claude-sonnet-4-6/acct-d1", "reason": "local_capacity"},
            res_two["excluded"],
        )

    def test_implement_agy_claude_5h_keeps_local_capacity_precedence(self):
        # Finding 1: for implement (writer) nodes, the local exclusion stays ahead of agy_claude_5h_threshold as on main.
        node, config, snapshot = self._build_env(
            node_type="implement",
            local_state="exhausted",
            include_local_review_lanes=False,
            include_second_local_family=True,
        )
        config["routing"]["ratings"] = [{
            "id": "implement-claude",
            "source": "owner line",
            "task_type": "implement",
            "agent": "claude",
            "family": "anthropic",
            "group": "anthropic",
            "model": "claude-sonnet-4-6",
            "effort": "high",
            "priority": 0,
        }]
        config["lanes"]["lanes"] = [{
            "id": "agy-claude",
            "agent": "claude",
            "account_lane": "agy",
            "placement": "local",
            "priority": 0,
            "key": "direct",
            "status": "live",
            "entry": "orca orchestration worker-start",
            "submit_point": "dispatch accepted",
            "reject_codes": [17],
            "probe": "fixture probe",
        }]
        snapshot["accounts"] = [{
            "lane": "agy",
            "account": "acct-agy-c1",
            "family": "anthropic",
            "group": "anthropic",
            "paid": False,
            "state": "enough",
            "windows": {"5h": 20, "7d": 80},
            "cooldown_until": None,
            "reset_at": None,
        }]
        res_full = route(node, config, snapshot, self.NOW)
        self.assertIsNone(res_full["placement"], res_full)
        self.assertEqual(res_full["reason"], "no_legal_candidate", res_full)
        self.assertEqual(
            res_full["excluded"],
            [{"cand": "agy-claude/claude-sonnet-4-6/acct-agy-c1", "reason": "local_busy"}],
        )

        # Positive control: with local capacity free, implement still enforces agy_claude_5h_threshold.
        snapshot["local"] = {"active_workers": 1, "external_procs": 2, "state": "enough"}
        res_free = route(node, config, snapshot, self.NOW)
        self.assertIsNone(res_free["placement"], res_free)
        self.assertEqual(res_free["reason"], "no_legal_candidate", res_free)
        self.assertEqual(
            res_free["excluded"],
            [{"cand": "agy-claude/claude-sonnet-4-6/acct-agy-c1", "reason": "agy_claude_5h_threshold"}],
        )

    def test_local_busy_names_only_a_busy_implement_exclusion(self):
        def local_row(node_type, reading):
            node, config, snapshot = self._build_env(node_type=node_type)
            self._pause_agy_cloud(config)
            config["routing"]["ratings"].append(dict(
                config["routing"]["ratings"][2], id="implement-grok", task_type="implement"))
            snapshot["local"] = reading
            result = route(node, config, snapshot, self.NOW)
            rows = [row["reason"] for row in result["excluded"] if row["cand"] == "grok-local/grok-4/acct-b1"]
            return result, rows

        # The fixture caps are 3 workers and 12 processes.
        for workers, procs, state, expected in (
            (3, 2, "exhausted", "local_busy"),
            (1, 12, "exhausted", "local_busy"),
            (1, 13, "enough", "local_busy"),
            (1, 2, "exhausted", "local_capacity"),
            (3, 13, "unknown", "local_capacity"),
            (True, 13, "exhausted", "local_capacity"),
            (-1, 13, "exhausted", "local_capacity"),
            (None, 13, "exhausted", "local_capacity"),
            (3, None, "exhausted", "local_capacity"),
            (3, True, "exhausted", "local_capacity"),
        ):
            reading = {"active_workers": workers, "external_procs": procs, "state": state}
            with self.subTest(reading=reading):
                result, rows = local_row("implement", reading)
                self.assertEqual((result["reason"], rows), ("no_legal_candidate", [expected]))
                result, rows = local_row("review", reading)
                self.assertEqual((result["reason"], rows), ("backpressure", ["local_capacity"]))

        # Counts equal to a cap stay legal while the reading says enough.
        result, _ = local_row("implement", {"active_workers": 3, "external_procs": 12, "state": "enough"})
        self.assertEqual(result["lane_id"], "grok-local", result)

    def test_bundle_assign_review_at_local_capacity_returns_backpressure(self):
        # Finding 2: bundle_assign=True on a review node still returns backpressure when local review lanes hit local_capacity.
        node, config, snapshot = self._build_env(local_state="exhausted")
        self._pause_agy_cloud(config)
        node["bundle_assign"] = True
        res = route(node, config, snapshot, self.NOW)
        self.assertIsNone(res["placement"], res)
        self.assertEqual(res["reason"], "backpressure", res)
        self.assertIn(
            {"cand": "agy-cloud/gemini-2.5-pro", "reason": "lane_paused"},
            res["excluded"],
        )
        self.assertIn(
            {"cand": "grok-local/grok-4/acct-b1", "reason": "local_capacity"},
            res["excluded"],
        )

    def test_agy_cloud_is_selected_for_grok_writer_when_it_is_the_only_live_off_machine_cross_family_lane(self):
        node, config, snapshot = self._build_env(writer_family="xai", include_local_review_lanes=False)
        config["lanes"]["lanes"].append({
            "id": "codex-remote",
            "agent": "codex",
            "account_lane": "codex",
            "placement": "remote-a",
            "priority": 0,
            "key": "direct",
            "status": "live",
            "entry": "orca orchestration worker-start",
            "submit_point": "dispatch accepted",
            "reject_codes": [17],
            "probe": "fixture probe",
        })
        res = route(node, config, snapshot, self.NOW)
        self.assertEqual(res["placement"], "agy_cloud", res)
        self.assertEqual(res["lane_id"], "agy-cloud", res)
        self.assertEqual(res["family"], "google", res)
        self.assertEqual(res["agent"], "agy", res)
        self.assertIn(
            {"cand": "codex-remote/gpt-5.4", "reason": "review_placement_not_deliverable"},
            res["excluded"],
        )


class FloatBalanceGateTest(unittest.TestCase):
    def _paid_balance_setup(self, balance):
        from tests.test_replay import fixture

        x = fixture("R1")
        routing = x["config"]["routing"]
        routing["account_windows"] = {
            "subscription": {"required": ["5h", "7d"], "optional": []},
            "paid": {"required": ["balance"], "optional": []},
        }
        for row in x["snapshot"]["accounts"]:
            if row["group"] == "openai" and row["paid"] is False:
                row.update(state="exhausted", windows={"5h": 0, "7d": 0})
            elif row["account"] == "acct-paid":
                row.update(state="enough", windows={"balance": balance})
        return x["snapshot"]["accounts"], routing, x["config"]["lanes"]

    def test_parse_accounts_accepts_nonneg_finite_balances_and_rejects_invalid(self):
        from workro.route import parse_accounts

        for valid_bal in (0, 25, 0.0, 0.01, 25.5):
            with self.subTest(valid_bal=valid_bal):
                accounts, routing, lanes = self._paid_balance_setup(valid_bal)
                parsed = parse_accounts(accounts, routing, lanes)
                self.assertIsNotNone(parsed)
                paid = next(item for item in parsed if item.account == "acct-paid")
                self.assertEqual(paid.windows, (("balance", valid_bal),))

        for bad_bal in (
            True,
            False,
            float("nan"),
            float("inf"),
            float("-inf"),
            -1,
            -0.5,
            "25.5",
            "25",
            "bad",
            None,
        ):
            with self.subTest(bad_bal=bad_bal):
                accounts, routing, lanes = self._paid_balance_setup(bad_bal)
                self.assertIsNone(parse_accounts(accounts, routing, lanes))

    def test_may_choose_paid_float_balance_acceptance_and_rejections(self):
        from workro.route import (
            AccountReading,
            may_choose_paid,
            parse_accounts,
            parse_paid_register,
            parse_windows_spec,
        )

        for positive_bal in (25, 25.5, 0.01):
            with self.subTest(positive_bal=positive_bal):
                accounts, routing, lanes = self._paid_balance_setup(positive_bal)
                parsed = parse_accounts(accounts, routing, lanes)
                paid = next(item for item in parsed if item.account == "acct-paid")
                self.assertTrue(
                    may_choose_paid(
                        paid,
                        parsed,
                        tuple(routing["group_members"]["openai"]),
                        parse_paid_register(routing),
                        parse_windows_spec(routing),
                        routing["groups"],
                    )
                )

        # Paid selection rules stay strict for positive float balance (unexhausted sub or unknown non-openai sub).
        accounts, routing, lanes = self._paid_balance_setup(25.5)
        accounts[0].update(state="enough", windows={"5h": 50, "7d": 50})
        parsed_sub = parse_accounts(accounts, routing, lanes)
        paid_sub = next(item for item in parsed_sub if item.account == "acct-paid")
        self.assertFalse(
            may_choose_paid(
                paid_sub,
                parsed_sub,
                tuple(routing["group_members"]["openai"]),
                parse_paid_register(routing),
                parse_windows_spec(routing),
                routing["groups"],
            )
        )
        accounts_ant, routing_ant, lanes_ant = self._paid_balance_setup(25.5)
        ant_paid = dict(accounts_ant[5], lane="claude", account="acct-ant-paid",
                        family="anthropic", group="anthropic")
        accounts_ant.append(ant_paid)
        next(a for a in accounts_ant if a["group"] == "anthropic" and a["paid"] is False)["state"] = "unknown"
        routing_ant["paid_accounts"]["anthropic"] = ["acct-ant-paid"]
        parsed_ant = parse_accounts(accounts_ant, routing_ant, lanes_ant)
        paid_ant = next(item for item in parsed_ant if item.account == "acct-ant-paid")
        self.assertFalse(
            may_choose_paid(
                paid_ant,
                parsed_ant,
                tuple(routing_ant["group_members"]["anthropic"]),
                parse_paid_register(routing_ant),
                parse_windows_spec(routing_ant),
                routing_ant["groups"],
            )
        )

        accounts, routing, lanes = self._paid_balance_setup(1)
        parsed = parse_accounts(accounts, routing, lanes)
        paid_one = next(item for item in parsed if item.account == "acct-paid")
        members = tuple(routing["group_members"]["openai"])
        paid_register = parse_paid_register(routing)
        windows_spec = parse_windows_spec(routing)
        groups = routing["groups"]

        # Forged bool True balance must not pass via Python True == 1 equality against accounts.
        forged_bool = AccountReading(
            paid_one.lane, paid_one.account, paid_one.family, paid_one.group,
            paid_one.paid, paid_one.state, (("balance", True),),
        )
        self.assertFalse(may_choose_paid(forged_bool, parsed, members, paid_register, windows_spec, groups))

        for bad_bal in (
            0,
            0.0,
            -1,
            -0.5,
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
            "25.5",
            None,
        ):
            with self.subTest(bad_bal=bad_bal):
                bad_paid = AccountReading(
                    paid_one.lane, paid_one.account, paid_one.family, paid_one.group,
                    paid_one.paid, paid_one.state, (("balance", bad_bal),),
                )
                altered = tuple(bad_paid if item.account == "acct-paid" else item for item in parsed)
                self.assertFalse(may_choose_paid(bad_paid, altered, members, paid_register, windows_spec, groups))

    def test_example_routing_config_routes_review_to_agy_gemini_models_group(self):
        from datetime import datetime, timezone
        from workro import policy, readings

        repo_root = Path(__file__).resolve().parents[1]
        routing_cfg = json.loads((repo_root / "config" / "routing.json").read_text(encoding="utf-8"))
        lanes_cfg = json.loads((repo_root / "config" / "lanes.json").read_text(encoding="utf-8"))
        limits_cfg = json.loads((repo_root / "config" / "limits.json").read_text(encoding="utf-8"))
        legacy_repo_policy = {"repos": {"example/repo": {"local_only": False, "repo_class": "normal"}}}
        repo_policy = {
            "version": 1,
            "repos": {"example/repo": {"local_only": False, "repo_class": "normal"}},
        }
        repo_policy["sha256"] = policy.policy_digest(repo_policy)

        for rating_id in ("implement-agy", "review-agy"):
            rating = next(r for r in routing_cfg["ratings"] if r["id"] == rating_id)
            self.assertEqual(rating["group"], "Gemini Models")
        self.assertEqual(routing_cfg["groups"].get("Gemini Models"), ["google"])

        for lane in lanes_cfg["lanes"]:
            if lane["id"] in ("agy-local", "agy-cloud"):
                lane["status"] = "live"
                lane["key"] = "direct"

        now_iso = "2026-12-09T12:00:00Z"
        now_dt = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
        readings_map = {
            "lanes": {"agy": {"required_windows": ["5h", "7d"]}},
            "providers": {},
            "valid": True,
        }
        summary = (
            "实时余量（阈值 10%，生成于 2026-12-09T11:59:30Z）\n"
            "通道       账户       关键窗口剩余                                                                                  状态  重置/恢复  来源\n"
            "agy        acct-agy1  Gemini Models/weekly 80% · Gemini Models/5h 90% · 够用的组：Gemini Models（Gemini Models 确认够用）  可用  -          实测/agy\n"
        )
        accounts = readings.parse_capacity_summary(
            summary, now=now_dt, freshness_s=600, readings_map=readings_map
        )
        self.assertTrue(any(a["lane"] == "agy" and a["group"] == "Gemini Models" and a["state"] == "enough" for a in accounts))

        config = {
            "routing": routing_cfg,
            "lanes": lanes_cfg,
            "limits": limits_cfg,
            "repo_policy": repo_policy,
            "legacy_repo_policy": legacy_repo_policy,
            "readings_map": readings_map,
        }
        snapshot = {
            "taken_at": "2026-12-09T11:59:30Z",
            "remote_load": {
                "host": readings.REMOTE_LOAD_HOST,
                "state": "ok",
                "load_1m": 0.5,
                "taken_at": "2026-12-09T11:59:30Z",
                "reason": None,
            },
            "accounts": accounts,
            "key_allow": [],
            "local": {"state": "enough"},
        }
        review_node = {
            "id": "n-review-agy-example",
            "type": "review",
            "risk": "normal",
            "repo": "example/repo",
            "stages": [{"name": "review"}],
            "writer": verified_writer("openai"),
            "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
        }
        res = route(review_node, config, snapshot, now_iso)
        self.assertEqual(res.get("agent"), "agy", res)
        self.assertEqual(res.get("lane_id"), "agy-cloud", res)
        self.assertEqual(res.get("account"), "acct-agy1", res)
        self.assertEqual(res.get("family"), "google", res)
        self.assertIn({"cand": "agy-local/gemini-4-neon", "reason": "native_cloud_local_ban"}, res.get("excluded", []), res)
        self.assertFalse(
            any(
                e.get("cand", "").startswith("agy-local/") and e.get("reason") == "account_reading_missing"
                for e in res.get("excluded", [])
            ),
            res,
        )

        impl_node = {
            "id": "n-impl-agy-example",
            "type": "implement",
            "risk": "normal",
            "repo": "example/repo",
            "stages": [{"name": "build"}],
            "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
        }
        impl_res = route(impl_node, config, snapshot, now_iso)
        self.assertEqual(impl_res.get("agent"), "agy", impl_res)
        self.assertEqual(impl_res.get("lane_id"), "agy-cloud", impl_res)
        self.assertEqual(impl_res.get("account"), "acct-agy1", impl_res)
        self.assertIn({"cand": "agy-local/gemini-4-neon", "reason": "native_cloud_local_ban"}, impl_res.get("excluded", []), impl_res)

        local_review = {
            **review_node,
            "data": {"repo_class": "normal", "task_local_only": True, "no_model_read": []},
        }
        local_review_res = route(local_review, config, snapshot, now_iso)
        self.assertEqual(local_review_res.get("lane_id"), "agy-local", local_review_res)
        self.assertEqual(local_review_res.get("account"), "acct-agy1", local_review_res)

        local_impl = {
            **impl_node,
            "data_level": "local_only",
            "data": {"repo_class": "normal", "task_local_only": True, "no_model_read": []},
        }
        local_impl_res = route(local_impl, config, snapshot, now_iso)
        self.assertEqual(local_impl_res.get("lane_id"), "agy-local", local_impl_res)
        self.assertEqual(local_impl_res.get("account"), "acct-agy1", local_impl_res)


class TestKeyAllowWhyRouting(unittest.TestCase):
    """Distinguish model_not_in_catalog from key_not_allowed without loosening allow checks."""

    def _base_fixture(self):
        from tests.test_replay import fixture

        x = fixture("R1")
        codex_lane = next(
            dict(lane) for lane in x["config"]["lanes"]["lanes"] if lane["id"] == "codex-local"
        )
        codex_lane.update({"key": "gateway", "status": "live", "placement": "local"})
        x["config"]["lanes"]["stages"] = [{"name": "build", "placement_constraint": "any"}]
        x["config"]["lanes"]["lanes"] = [codex_lane]
        x["config"]["routing"]["ratings"] = [
            {
                "id": "impl-codex-astra",
                "source": "owner line",
                "task_type": "implement",
                "agent": "codex",
                "family": "openai",
                "group": "openai",
                "model": "gpt-6.2-astra",
                "effort": "xhigh",
                "priority": 1,
            },
            {
                "id": "impl-codex-fallback",
                "source": "owner line",
                "task_type": "implement",
                "agent": "codex",
                "family": "openai",
                "group": "openai",
                "model": "gpt-5.4",
                "effort": "high",
                "priority": 2,
            },
        ]
        x["config"]["routing"]["group_members"] = {"openai": ["acct-a1"]}
        x["config"]["routing"]["model_tiers"] = {"gpt-5.4": "L"}
        x["snapshot"]["accounts"] = [
            {
                "lane": "codex",
                "account": "acct-a1",
                "family": "openai",
                "group": "openai",
                "paid": False,
                "state": "enough",
                "windows": {"5h": 80, "7d": 70},
                "cooldown_until": None,
                "reset_at": None,
            }
        ]
        x["snapshot"]["local"] = {"state": "enough"}
        x["node"] = {
            "id": "n-why-test",
            "type": "implement",
            "risk": "normal",
            "repo": "example/repo",
            "stages": [{"name": "build"}],
            "data": {"repo_class": "normal", "task_local_only": True, "no_model_read": []},
        }
        return x

    def test_not_in_catalog_excludes_model_and_selects_second_served_rated_model(self):
        from workro import keyallow

        x = self._base_fixture()
        catalog = keyallow.parse_groups_output(
            "  Group Paid    group/paid    order · stays turn   gw/openai/gpt-6.2-astra:high\n"
            "  Group Codex   group/codex   order · stays turn   gw/codex/gpt-5.4:high\n"
        )
        entries = keyallow.evaluate_key_allow(
            x["snapshot"]["accounts"],
            catalog=catalog,
            lane_to_provider={"codex": "codex", "openai": "openai"},
            lane_keys=keyallow.extract_lane_keys(x["config"]["lanes"]),
            rated_models={"codex": ["gpt-6.2-astra", "gpt-5.4"]},
            gateway_prefix="gw",
        )
        by_model = {e["model"]: (e["allowed"], e["why"]) for e in entries}
        self.assertEqual(
            by_model,
            {
                "gpt-6.2-astra": (False, "not_in_catalog"),
                "gpt-5.4": (True, "served"),
            },
        )

        x["snapshot"]["key_allow"] = entries
        res = route(x["node"], x["config"], x["snapshot"], x["now"])
        self.assertEqual(res["agent"], "codex")
        self.assertEqual(res["model"], "gpt-5.4")
        self.assertEqual(res["account"], "acct-a1")
        self.assertIn(
            {"cand": "codex-local/gpt-6.2-astra/acct-a1", "reason": "model_not_in_catalog"},
            res["excluded"],
        )

    def test_not_served_unknown_old_format_and_ambiguous_entries_stay_key_not_allowed(self):
        from workro import keyallow

        # 1. Explicit not_served member from keyallow => why='not_served' and route reason key_not_allowed.
        x_ns = self._base_fixture()
        ns_catalog = keyallow.parse_groups_output(
            "  Group Codex   group/codex   order · stays turn   "
            "gw/codex/gpt-6.2-astra (not served: Codex is off) → gw/codex/gpt-5.4:high\n"
        )
        ns_entries = keyallow.evaluate_key_allow(
            x_ns["snapshot"]["accounts"],
            catalog=ns_catalog,
            lane_to_provider={"codex": "codex"},
            lane_keys=keyallow.extract_lane_keys(x_ns["config"]["lanes"]),
            rated_models={"codex": ["gpt-6.2-astra", "gpt-5.4"]},
            gateway_prefix="gw",
        )
        self.assertEqual(
            {e["model"]: (e["allowed"], e["why"]) for e in ns_entries},
            {"gpt-6.2-astra": (False, "not_served"), "gpt-5.4": (True, "served")},
        )
        x_ns["snapshot"]["key_allow"] = ns_entries
        res_ns = route(x_ns["node"], x_ns["config"], x_ns["snapshot"], x_ns["now"])
        self.assertEqual(res_ns["model"], "gpt-5.4")
        self.assertIn(
            {"cand": "codex-local/gpt-6.2-astra/acct-a1", "reason": "key_not_allowed"},
            res_ns["excluded"],
        )

        # 2. Old-format snapshot entries without 'why' behave identically to today (key_not_allowed).
        for old_allowed in (False, None):
            x_old = self._base_fixture()
            x_old["snapshot"]["key_allow"] = [
                {"key": "gateway", "account": "acct-a1", "model": "gpt-6.2-astra", "allowed": old_allowed},
                {"key": "gateway", "account": "acct-a1", "model": "gpt-5.4", "allowed": True},
            ]
            res_old = route(x_old["node"], x_old["config"], x_old["snapshot"], x_old["now"])
            self.assertEqual(res_old["model"], "gpt-5.4")
            self.assertIn(
                {"cand": "codex-local/gpt-6.2-astra/acct-a1", "reason": "key_not_allowed"},
                res_old["excluded"],
            )

        # 3. Unknown catalog (catalog=None) yields allowed=None, why='unknown', stays key_not_allowed and blocks all.
        x_unk = self._base_fixture()
        unk_entries = keyallow.evaluate_key_allow(
            x_unk["snapshot"]["accounts"],
            catalog=None,
            lane_to_provider={"codex": "codex"},
            lane_keys=keyallow.extract_lane_keys(x_unk["config"]["lanes"]),
            rated_models={"codex": ["gpt-6.2-astra", "gpt-5.4"]},
            gateway_prefix="gw",
        )
        self.assertEqual(
            {e["model"]: (e["allowed"], e["why"]) for e in unk_entries},
            {"gpt-6.2-astra": (None, "unknown"), "gpt-5.4": (None, "unknown")},
        )
        x_unk["snapshot"]["key_allow"] = unk_entries
        res_unk = route(x_unk["node"], x_unk["config"], x_unk["snapshot"], x_unk["now"])
        self.assertEqual(res_unk["reason"], "no_legal_candidate")
        self.assertEqual(
            res_unk["excluded"],
            [
                {"cand": "codex-local/gpt-6.2-astra/acct-a1", "reason": "key_not_allowed"},
                {"cand": "codex-local/gpt-5.4/acct-a1", "reason": "key_not_allowed"},
            ],
        )

        # 4. Duplicate matching entries with why='not_in_catalog' (non-single match) stay key_not_allowed.
        x_dup = self._base_fixture()
        x_dup["snapshot"]["key_allow"] = [
            {"key": "gateway", "account": "acct-a1", "model": "gpt-6.2-astra", "allowed": False, "why": "not_in_catalog"},
            {"key": "gateway", "account": "acct-a1", "model": "gpt-6.2-astra", "allowed": False, "why": "not_in_catalog"},
            {"key": "gateway", "account": "acct-a1", "model": "gpt-5.4", "allowed": True, "why": "served"},
        ]
        res_dup = route(x_dup["node"], x_dup["config"], x_dup["snapshot"], x_dup["now"])
        self.assertEqual(res_dup["model"], "gpt-5.4")
        self.assertIn(
            {"cand": "codex-local/gpt-6.2-astra/acct-a1", "reason": "key_not_allowed"},
            res_dup["excluded"],
        )

        # 5. Malformed allowed=None with why='not_in_catalog' stays key_not_allowed (never model_not_in_catalog).
        x_mal = self._base_fixture()
        x_mal["snapshot"]["key_allow"] = [
            {"key": "gateway", "account": "acct-a1", "model": "gpt-6.2-astra", "allowed": None, "why": "not_in_catalog"},
            {"key": "gateway", "account": "acct-a1", "model": "gpt-5.4", "allowed": True, "why": "served"},
        ]
        res_mal = route(x_mal["node"], x_mal["config"], x_mal["snapshot"], x_mal["now"])
        self.assertEqual(res_mal["model"], "gpt-5.4")
        self.assertIn(
            {"cand": "codex-local/gpt-6.2-astra/acct-a1", "reason": "key_not_allowed"},
            res_mal["excluded"],
        )

        # 6. Order of checks preserved: exhausted capacity still beats model_not_in_catalog; model_not_in_catalog beats cooldown.
        x_ord = self._base_fixture()
        x_ord["snapshot"]["accounts"][0]["state"] = "exhausted"
        x_ord["snapshot"]["accounts"][0]["windows"] = {"5h": 0, "7d": 70}
        x_ord["snapshot"]["key_allow"] = [
            {"key": "gateway", "account": "acct-a1", "model": "gpt-6.2-astra", "allowed": False, "why": "not_in_catalog"},
        ]
        res_exh = route(x_ord["node"], x_ord["config"], x_ord["snapshot"], x_ord["now"])
        self.assertIn(
            {"cand": "codex-local/gpt-6.2-astra/acct-a1", "reason": "capacity_exhausted"},
            res_exh["excluded"],
        )

        x_cd = self._base_fixture()
        x_cd["snapshot"]["accounts"][0]["cooldown_until"] = "2099-01-01T00:00:00Z"
        x_cd["snapshot"]["key_allow"] = [
            {"key": "gateway", "account": "acct-a1", "model": "gpt-6.2-astra", "allowed": False, "why": "not_in_catalog"},
            {"key": "gateway", "account": "acct-a1", "model": "gpt-5.4", "allowed": True, "why": "served"},
        ]
        res_cd = route(x_cd["node"], x_cd["config"], x_cd["snapshot"], x_cd["now"])
        self.assertIn(
            {"cand": "codex-local/gpt-6.2-astra/acct-a1", "reason": "model_not_in_catalog"},
            res_cd["excluded"],
        )
        self.assertIn(
            {"cand": "codex-local/gpt-5.4/acct-a1", "reason": "cooldown"},
            res_cd["excluded"],
        )


class RunPlacementConstraintTests(unittest.TestCase):
    """Regression tests for per-run placement_constraint in route()."""

    def _fixture(self):
        from tests.replay_helpers import REPLAY_READINGS_MAP

        legacy = {"repos": {"example/repo": {"local_only": False, "repo_class": "normal"}}}
        repo_policy = digested_policy(
            {"example/repo": {"local_only": False, "repo_class": "normal"}}, legacy=legacy,
        )
        return {
            "now": "2026-12-10T00:05:00Z",
            "node": {
                "id": "impl-1",
                "type": "implement",
                "risk": "small",
                "repo": "example/repo",
                "data_level": "normal",
                "stages": [{"name": "build"}],
                "data": node_data(),
            },
            "config": {
                "repo_policy": repo_policy,
                "legacy_repo_policy": legacy,
                "readings_map": REPLAY_READINGS_MAP,
                "limits": limits(external_procs=99, plane_caps={"cloud": 3, "local": 3, "remote": 3, "vm": 3}),
                "orca_remote": orca_remote(agents=["codex", "grok"]),
                "routing": {
                    "ratings": [
                        {"id": "impl-codex", "source": "owner line", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-5.4", "effort": "high", "priority": 0},
                        {"id": "impl-grok", "source": "owner line", "task_type": "implement", "agent": "grok", "family": "xai", "group": "xai", "model": "grok-4", "effort": "high", "priority": 1},
                        {"id": "rev-claude", "source": "owner line", "task_type": "review", "agent": "claude", "family": "anthropic", "group": "anthropic", "model": "claude-sonnet-4-6", "effort": "high", "priority": 0},
                        {"id": "rev-codex", "source": "owner line", "task_type": "review", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-5.4", "effort": "high", "priority": 1},
                    ],
                    "groups": {"openai": ["openai"], "xai": ["xai"], "anthropic": ["anthropic"]},
                    "group_members": {"openai": ["acct-o1"], "xai": ["acct-x1"], "anthropic": ["acct-c1"]},
                    "model_tiers": {"gpt-5.4": "L", "grok-4": "L", "claude-sonnet-4-6": "L"},
                },
                "lanes": {
                    "stages": [
                        {"name": "build", "placement_constraint": "any"},
                        {"name": "review", "placement_constraint": "any"},
                        {"name": "verify", "placement_constraint": "local_only"},
                    ],
                    "lanes": [
                        {"id": "codex-local", "agent": "codex", "account_lane": "codex", "placement": "local", "priority": 0, "key": "direct", "status": "live", "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok"},
                        {"id": "codex-remote", "agent": "codex", "account_lane": "codex", "placement": "remote-a", "priority": 1, "key": "direct", "status": "live", "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok"},
                        {"id": "grok-remote", "agent": "grok", "account_lane": "grok", "placement": "remote-a", "priority": 2, "key": "direct", "status": "live", "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok"},
                        {"id": "claude-local", "agent": "claude", "account_lane": "claude", "placement": "local", "priority": 3, "key": "direct", "status": "live", "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok"},
                        {"id": "claude-cloud", "agent": "claude", "account_lane": "claude", "placement": "claude_cloud", "priority": 0, "key": "direct", "status": "stopped", "entry": None, "submit_point": None, "reject_codes": None, "probe": None},
                        {"id": "grok-unprobed", "agent": "grok", "account_lane": "grok", "placement": "remote-b", "priority": 0, "key": "direct", "status": "entry_present_unprobed", "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok"},
                        {"id": "gemini-app", "agent": "agy", "account_lane": "gemini", "placement": "local", "priority": 99, "key": "none", "status": "forbidden", "entry": None, "submit_point": None, "reject_codes": None, "probe": None},
                    ],
                },
            },
            "snapshot": {
                "taken_at": "2026-12-10T00:04:00Z",
                "remote_load": {"host": "remote-a", "state": "ok", "load_1m": 0.5,
                                "taken_at": "2026-12-10T00:04:00Z", "reason": None},
                "local": {"state": "enough", "external_procs": 0},
                "accounts": [
                    {"lane": "codex", "account": "acct-o1", "family": "openai", "group": "openai", "paid": False, "state": "enough", "windows": {"5h": 80, "7d": 80}},
                    {"lane": "grok", "account": "acct-x1", "family": "xai", "group": "xai", "paid": False, "state": "enough", "windows": {"5h": 80, "7d": 80}},
                    {"lane": "claude", "account": "acct-c1", "family": "anthropic", "group": "anthropic", "paid": False, "state": "enough", "windows": {"5h": 80, "7d": 80}},
                ],
                "key_allow": [],
            },
        }

    def test_parse_run_placement_constraint_syntax(self):
        for raw, expected in (
            ("any", ("any", None)),
            ("local_only", ("placement", "local")),
            ("local", ("auto", "local")),
            ("remote-a", ("auto", "remote-a")),
            ("grok-remote", ("auto", "grok-remote")),
            ("host:remote-a", ("placement", "remote-a")),
            ("host:local", ("placement", "local")),
            ("lane:grok-remote", ("lane", "grok-remote")),
            ("grok@remote-a", ("agent_placement", ("grok", "remote-a"))),
            ("codex@local", ("agent_placement", ("codex", "local"))),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(parse_run_placement_constraint(raw), (None, expected))

        for bad in (
            "", "   ", " remote-a", "remote-a ", "remote a", "host:", "lane:",
            "foo:bar", "host:a:b", "lane:a:b", "@remote-a", "grok@", "a@b@c",
            "LOCAL", "host:LOCAL", "grok@LOCAL", "ANY", "LOCAL_ONLY",
            "-remote-a", "host:-a", "lane:-a", "-grok@remote-a", "grok@-remote-a",
            "remote\na", 123, True, None, [], {},
        ):
            with self.subTest(bad=bad):
                self.assertEqual(parse_run_placement_constraint(bad), ("invalid_placement_constraint", None))

    def test_constraint_takes_effect_and_default_unchanged(self):
        fx = self._fixture()
        # Without constraint: off-machine codex-remote beats local codex-local.
        default_res = route(fx["node"], fx["config"], fx["snapshot"], fx["now"])
        self.assertEqual((default_res["placement"], default_res["lane_id"]), ("remote-a", "codex-remote"))

        # Placement constraint selects local when pinned, and remote-a when constrained to remote-a.
        local_res = route(fx["node"], fx["config"], fx["snapshot"], fx["now"], placement_constraint="local")
        self.assertEqual((local_res["placement"], local_res["lane_id"]), ("local", "codex-local"))
        for spec in ("remote-a", "host:remote-a"):
            with self.subTest(spec=spec):
                res = route(fx["node"], fx["config"], fx["snapshot"], fx["now"], placement_constraint=spec)
                self.assertEqual((res["placement"], res["lane_id"]), ("remote-a", "codex-remote"))
                self.assertIn({"cand": "codex-local/gpt-5.4", "reason": "placement_constraint"}, res["excluded"])

        # Lane / agent@placement constraint selects exact grok-remote over higher-priority codex-remote & codex-local.
        for spec in ("grok-remote", "lane:grok-remote", "grok@remote-a"):
            with self.subTest(spec=spec):
                res = route(fx["node"], fx["config"], fx["snapshot"], fx["now"], placement_constraint=spec)
                self.assertEqual((res["placement"], res["lane_id"], res["agent"]), ("remote-a", "grok-remote", "grok"))
                self.assertIn({"cand": "codex-remote/gpt-5.4", "reason": "placement_constraint"}, res["excluded"])

        # "any" preserves default routing.
        any_res = route(fx["node"], fx["config"], fx["snapshot"], fx["now"], placement_constraint="any")
        self.assertEqual((any_res["placement"], any_res["lane_id"]), ("remote-a", "codex-remote"))

    def test_illegal_lane_and_policy_constraints_fail_closed(self):
        # 1. Forbidden lane (unrated or rated) -> lane_forbidden.
        fx = self._fixture()
        res_forb = route(fx["node"], fx["config"], fx["snapshot"], fx["now"], placement_constraint="gemini-app")
        self.assertIsNone(res_forb["placement"])
        self.assertEqual(res_forb["reason"], "no_legal_candidate")
        self.assertIn({"cand": "gemini-app", "reason": "lane_forbidden"}, res_forb["excluded"])

        # 2. Stopped or entry_present_unprobed lane -> lane_not_live.
        for target, exp_cand in (("claude-cloud", "claude-cloud"), ("grok-unprobed", "grok-unprobed/grok-4")):
            with self.subTest(not_live=target):
                res_nl = route(fx["node"], fx["config"], fx["snapshot"], fx["now"], placement_constraint=target)
                self.assertIsNone(res_nl["placement"])
                self.assertEqual(res_nl["reason"], "no_legal_candidate")
                self.assertIn({"cand": exp_cand, "reason": "lane_not_live"}, res_nl["excluded"])

        # 3. Paused lane -> lane_paused.
        fx_paused = self._fixture()
        for lane in fx_paused["config"]["lanes"]["lanes"]:
            if lane["id"] == "grok-remote":
                lane["paused"] = True
        res_p = route(fx_paused["node"], fx_paused["config"], fx_paused["snapshot"], fx_paused["now"], placement_constraint="grok-remote")
        self.assertIsNone(res_p["placement"])
        self.assertEqual(res_p["reason"], "no_legal_candidate")
        self.assertIn({"cand": "grok-remote/grok-4", "reason": "lane_paused"}, res_p["excluded"])

        # 4. Disabled model -> disabled_model.
        fx_dis = self._fixture()
        fx_dis["config"]["routing"]["disabled_models"] = [{"model": "grok-4", "source": "R:dis"}]
        res_dis = route(fx_dis["node"], fx_dis["config"], fx_dis["snapshot"], fx_dis["now"], placement_constraint="grok-remote")
        self.assertIsNone(res_dis["placement"])
        self.assertEqual(res_dis["reason"], "no_legal_candidate")
        self.assertIn({"cand": "grok-remote/grok-4", "reason": "disabled_model"}, res_dis["excluded"])

        # 5. Live lane with no implement rating -> capability_unrated.
        res_unr = route(fx["node"], fx["config"], fx["snapshot"], fx["now"], placement_constraint="claude-local")
        self.assertIsNone(res_unr["placement"])
        self.assertEqual(res_unr["reason"], "no_legal_candidate")
        self.assertIn({"cand": "claude-local", "reason": "capability_unrated"}, res_unr["excluded"])

        # 6. data_level local_only refuses remote constraint (never falls back to local); phi stops no-model.
        for dl in ("local_only", "phi"):
            for spec in ("remote-a", "grok-remote", "grok@remote-a"):
                with self.subTest(data_level=dl, spec=spec):
                    fx_dl = self._fixture()
                    fx_dl["node"]["data_level"] = dl
                    res_dl = route(fx_dl["node"], fx_dl["config"], fx_dl["snapshot"], fx_dl["now"], placement_constraint=spec)
                    self.assertIsNone(res_dl["placement"])
                    if dl == "phi":
                        self.assertEqual(res_dl["reason"], "data_level_phi_no_model")
                    else:
                        self.assertEqual(res_dl["reason"], "data_level_local_only")
                        self.assertTrue(any(e["reason"] == "data_level_local_only" for e in res_dl["excluded"]))

        # 6b. data_level local_only + local forbidden lane -> lane_forbidden.
        fx_dl_forb = self._fixture()
        fx_dl_forb["node"]["data_level"] = "local_only"
        res_dl_forb = route(fx_dl_forb["node"], fx_dl_forb["config"], fx_dl_forb["snapshot"], fx_dl_forb["now"], placement_constraint="gemini-app")
        self.assertIsNone(res_dl_forb["placement"])
        self.assertEqual(res_dl_forb["reason"], "no_legal_candidate")
        self.assertIn({"cand": "gemini-app", "reason": "lane_forbidden"}, res_dl_forb["excluded"])

        # 7. repo-policy local_only refuses remote constraint (never falls back to local).
        fx_pol = self._fixture()
        legacy_lo = {"repos": {"example/repo": {"local_only": True, "repo_class": "normal"}}}
        rp_lo = digested_policy({"example/repo": {"local_only": True, "repo_class": "normal"}}, legacy=legacy_lo)
        fx_pol["config"]["repo_policy"] = rp_lo
        fx_pol["config"]["legacy_repo_policy"] = legacy_lo
        res_pol = route(fx_pol["node"], fx_pol["config"], fx_pol["snapshot"], fx_pol["now"], placement_constraint="grok-remote")
        self.assertIsNone(res_pol["placement"])
        self.assertEqual(res_pol["reason"], "no_legal_candidate")
        self.assertIn({"cand": "grok-remote/grok-4", "reason": "local_only"}, res_pol["excluded"])

        # 8. Stage register local_only cannot be weakened by run constraint (remote-a or any).
        fx_stg = self._fixture()
        fx_stg["node"]["stages"] = [{"name": "verify"}]
        res_stg_r = route(fx_stg["node"], fx_stg["config"], fx_stg["snapshot"], fx_stg["now"], placement_constraint="grok-remote")
        self.assertIsNone(res_stg_r["placement"])
        self.assertIn({"cand": "grok-remote/grok-4", "reason": "local_only"}, res_stg_r["excluded"])
        res_stg_any = route(fx_stg["node"], fx_stg["config"], fx_stg["snapshot"], fx_stg["now"], placement_constraint="any")
        self.assertEqual(res_stg_any["placement"], "local")

        # 9. Review node constrained to writer family is refused with writer_family.
        fx_rev = self._fixture()
        fx_rev["node"]["type"] = "review"
        fx_rev["node"]["stages"] = [{"name": "review"}]
        fx_rev["node"]["writer"] = verified_writer("openai")
        res_rev = route(fx_rev["node"], fx_rev["config"], fx_rev["snapshot"], fx_rev["now"], placement_constraint="codex-local")
        self.assertIsNone(res_rev["placement"])
        self.assertEqual(res_rev["reason"], "no_legal_candidate")
        self.assertIn({"cand": "codex-local/gpt-5.4", "reason": "writer_family"}, res_rev["excluded"])

        # 10. Unknown placement / lane fails closed with unknown_placement_constraint.
        for unk in ("remote-z", "host:remote-z", "lane:no-such-lane", "grok@remote-z"):
            with self.subTest(unknown=unk):
                res_u = route(fx["node"], fx["config"], fx["snapshot"], fx["now"], placement_constraint=unk)
                self.assertIsNone(res_u["placement"])
                self.assertEqual(res_u["reason"], "unknown_placement_constraint")

        # 11. Ambiguous bare token matching both a lane placement and a distinct lane id fails closed.
        fx_amb = self._fixture()
        fx_amb["config"]["lanes"]["lanes"].append(
            {"id": "remote-a", "agent": "codex", "account_lane": "codex", "placement": "local", "priority": 5, "key": "direct", "status": "live", "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok"}
        )
        res_amb = route(fx_amb["node"], fx_amb["config"], fx_amb["snapshot"], fx_amb["now"], placement_constraint="remote-a")
        self.assertIsNone(res_amb["placement"])
        self.assertEqual(res_amb["reason"], "ambiguous_placement_constraint")
        # Explicit host:/lane: disambiguates cleanly.
        res_dis_h = route(fx_amb["node"], fx_amb["config"], fx_amb["snapshot"], fx_amb["now"], placement_constraint="host:remote-a")
        self.assertEqual((res_dis_h["placement"], res_dis_h["lane_id"]), ("remote-a", "codex-remote"))
        res_dis_l = route(fx_amb["node"], fx_amb["config"], fx_amb["snapshot"], fx_amb["now"], placement_constraint="lane:remote-a")
        self.assertEqual((res_dis_l["placement"], res_dis_l["lane_id"]), ("local", "remote-a"))


class UnconstrainedRemoteACandidateTests(unittest.TestCase):
    """Live remote-a lanes of a rated, Orca-enabled agent stay in the unconstrained set."""

    def _fixture(self, *, grok_key="gateway", orca_agents=("codex", "grok"), key_allow=True):
        legacy = {"repos": {"example/repo": {"local_only": False, "repo_class": "normal"}}}
        repo_policy = digested_policy(
            {"example/repo": {"local_only": False, "repo_class": "normal"}}, legacy=legacy,
        )
        allow = []
        if key_allow:
            allow.append({
                "key": grok_key,
                "account": "acct-g",
                "model": "grok-4.7",
                "allowed": True,
                "why": "served",
            })
        return {
            "now": "2026-12-11T00:05:00Z",
            "node": {
                "id": "impl-1",
                "type": "implement",
                "risk": "small",
                "est_lines": 50,
                "owned_files": ["src/app.py"],
                "repo": "example/repo",
                "data_level": "normal",
                "stages": [{"name": "build"}],
                "data": node_data(),
            },
            "config": {
                "repo_policy": repo_policy,
                "legacy_repo_policy": legacy,
                "readings_map": {
                    "lanes": {
                        "grok": {"group": "xai", "required_windows": ["7d"]},
                        "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
                        "agy": {"group": "google", "required_windows": ["5h", "7d"]},
                        "cursor": {"group": "cursor", "required_windows": ["cursor_models"]},
                    },
                    "providers": {},
                    "valid": True,
                },
                "limits": limits(external_procs=99, plane_caps={"cloud": 3, "local": 3, "remote": 3, "vm": 3}),
                "orca_remote": orca_remote(agents=orca_agents),
                "routing": {
                    "ratings": [
                        {"id": "implement-agy", "source": "owner line", "task_type": "implement", "agent": "agy", "family": "google", "group": "google", "model": "gemini-4-neon", "effort": "high", "priority": 0},
                        {"id": "implement-cursor", "source": "owner line", "task_type": "implement", "agent": "cursor", "family": "cursor", "group": "cursor", "model": "composer-2.5", "effort": "high", "priority": 1},
                        {"id": "implement-grok", "source": "catalog/model-info.json#grok-4.7/high", "task_type": "implement", "agent": "grok", "family": "xai", "group": "xai", "model": "grok-4.7", "effort": "high", "priority": 0},
                        {"id": "implement-codex", "source": "catalog/model-info.json#gpt-6.2-sol/high", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-6.2-sol", "effort": "high", "priority": 1},
                    ],
                    "groups": {"google": ["google"], "cursor": ["cursor"], "xai": ["xai"], "openai": ["openai"]},
                },
                "lanes": {
                    "stages": [{"name": "build", "placement_constraint": "any"}],
                    "lanes": [
                        {"id": "agy-local", "agent": "agy", "account_lane": "agy", "placement": "local", "priority": 0, "key": "direct", "status": "live", "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok"},
                        {"id": "agy-native", "agent": "agy", "account_lane": "agy", "placement": "local", "priority": 1, "key": "direct", "status": "live", "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok"},
                        {"id": "agy-cloud", "agent": "agy", "account_lane": "agy", "placement": "agy_cloud", "priority": 0, "key": "direct", "status": "live", "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok"},
                        {"id": "cursor-local", "agent": "cursor", "account_lane": "cursor", "placement": "local", "priority": 0, "key": "direct", "status": "live", "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok"},
                        {"id": "cursor-cloud", "agent": "cursor", "account_lane": "cursor", "placement": "cursor_cloud", "priority": 0, "key": "gateway", "status": "entry_present_unprobed", "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok"},
                        {"id": "grok-remote", "agent": "grok", "account_lane": "grok", "placement": "remote-a", "priority": 2, "key": grok_key, "status": "live", "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok"},
                        {"id": "codex-remote", "agent": "codex", "account_lane": "codex", "placement": "remote-a", "priority": 2, "key": "gateway", "status": "live", "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok"},
                    ],
                },
            },
            "snapshot": {
                "taken_at": "2026-12-11T00:04:00Z",
                "remote_load": {"host": "remote-a", "state": "ok", "load_1m": 0.5,
                                "taken_at": "2026-12-11T00:04:00Z", "reason": None},
                "local": {"state": "enough", "external_procs": 0},
                "accounts": [
                    {"lane": "grok", "account": "acct-g", "family": "xai", "group": "xai", "paid": False, "state": "enough", "windows": {"7d": 80}},
                ],
                "key_allow": allow,
            },
        }

    def _reasons(self, result, lane_id):
        return [item["reason"] for item in result["excluded"] if str(item.get("cand", "")).startswith(lane_id)]

    def test_unconstrained_live_grok_remote_is_candidate(self):
        fx = self._fixture()
        result = route(fx["node"], fx["config"], fx["snapshot"], fx["now"])
        self.assertEqual((result["placement"], result["lane_id"], result["agent"]), ("remote-a", "grok-remote", "grok"))
        self.assertNotIn("grok-remote", [item["cand"].split("/", 1)[0] for item in result["excluded"]])
        for lane_id in ("agy-local", "agy-native", "agy-cloud", "cursor-local"):
            self.assertIn("account_reading_missing", self._reasons(result, lane_id))
        self.assertIn("lane_not_live", self._reasons(result, "cursor-cloud"))
        self.assertIn("account_reading_missing", self._reasons(result, "codex-remote"))
        pinned = route(fx["node"], fx["config"], fx["snapshot"], fx["now"], placement_constraint="lane:grok-remote")
        self.assertEqual((pinned["placement"], pinned["lane_id"]), ("remote-a", "grok-remote"))

    def test_direct_key_remote_a_routes_without_key_allow(self):
        fx = self._fixture(grok_key="direct", key_allow=False)
        result = route(fx["node"], fx["config"], fx["snapshot"], fx["now"])
        self.assertEqual(result["lane_id"], "grok-remote")

    def test_gateway_key_without_allow_stays_visible_and_blocked(self):
        fx = self._fixture(key_allow=False)
        result = route(fx["node"], fx["config"], fx["snapshot"], fx["now"])
        self.assertEqual(result["reason"], "no_legal_candidate")
        self.assertIn({"cand": "grok-remote/grok-4.7/acct-g", "reason": "key_not_allowed"}, result["excluded"])
        self.assertIn("account_reading_missing", self._reasons(result, "codex-remote"))

    def test_unconfigured_orca_agent_is_excluded_not_dropped(self):
        fx = self._fixture(orca_agents=("codex",))
        result = route(fx["node"], fx["config"], fx["snapshot"], fx["now"])
        self.assertIsNone(result["placement"])
        self.assertIn({"cand": "grok-remote/grok-4.7", "reason": "remote_a_orca_unconfigured"}, result["excluded"])


_SPREAD_NOW = "2026-12-10T12:00:00Z"
_SPREAD_FAMILY = {"codex": "openai", "grok": "xai"}
_SPREAD_MODEL = {"codex": "gpt-5.4", "grok": "grok-4"}


def _spread_lane(lane_id, agent, placement, priority, status="live"):
    lane = {
        "id": lane_id, "agent": agent, "account_lane": agent, "placement": placement,
        "priority": priority, "key": "direct", "status": status,
        "entry": "orca", "submit_point": "ok", "reject_codes": [17], "probe": "ok",
    }
    if status in ("stopped", "forbidden"):
        lane.update(entry=None, submit_point=None, reject_codes=None, probe=None)
    return lane


def _spread_account(agent, weekly, account):
    family = _SPREAD_FAMILY[agent]
    return account_row(
        account, lane=agent, family=family, group=family,
        windows={"5h": 80, "7d": weekly}, cooldown_until=None, reset_at=None,
    )


def _spread_env(lanes, accounts, lane_caps=None):
    from tests.replay_helpers import REPLAY_READINGS_MAP

    legacy = {"repos": {"example/repo": {"local_only": False, "repo_class": "normal"}}}
    repo_policy = digested_policy(
        {"example/repo": {"local_only": False, "repo_class": "normal"}}, legacy=legacy,
    )
    agents = []
    for lane in lanes:
        if lane.get("status") == "live" and lane["agent"] not in agents:
            agents.append(lane["agent"])
    ratings = [
        {
            "id": f"impl-{agent}", "source": "owner line", "task_type": "implement",
            "agent": agent, "family": _SPREAD_FAMILY[agent], "group": _SPREAD_FAMILY[agent],
            "model": _SPREAD_MODEL[agent], "effort": "high", "priority": 0,
        }
        for agent in agents
    ]
    groups = {_SPREAD_FAMILY[agent]: [_SPREAD_FAMILY[agent]] for agent in agents}
    members = {}
    for row in accounts:
        members.setdefault(row["group"], [])
        if row["account"] not in members[row["group"]]:
            members[row["group"]].append(row["account"])
    limits = {
        "freshness_s": {"value": 600, "source": "default-unsourced"},
        "local_workers": {"value": [4, 6], "source": "default-unsourced"},
        "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 6}},
        "external_procs": {"value": 12, "source": "default-unsourced"},
    }
    if lane_caps is not None:
        limits["max_inflight_dispatches_by_lane"] = lane_caps
    node = {
        "id": "impl-1", "type": "implement", "risk": "small", "repo": "example/repo", "stage": "build",
        "data": node_data(),
    }
    config = {
        "repo_policy": repo_policy, "legacy_repo_policy": legacy, "readings_map": REPLAY_READINGS_MAP,
        "orca_remote": orca_remote(agents=("codex", "grok")),
        "limits": limits,
        "routing": {
            "ratings": ratings,
            "groups": groups,
            "group_members": members,
            "model_tiers": {model: "L" for model in _SPREAD_MODEL.values()},
        },
        "lanes": {"stages": [{"name": "build", "placement_constraint": "any"}], "lanes": lanes},
    }
    snapshot = {
        "taken_at": _SPREAD_NOW, "accounts": accounts, "key_allow": [],
        "remote_load": {"host": "remote-a", "state": "ok", "load_1m": 0.5, "taken_at": _SPREAD_NOW, "reason": None},
        "local": {"active_workers": 0, "external_procs": 0, "state": "enough"},
    }
    return node, config, snapshot


class RouteSpreadTests(unittest.TestCase):
    def test_vm_implement_refused_even_when_pinned(self):
        lane = dict(_spread_lane("instabox-vm", "grok", "vm_pro", 0), key="none", account_lane="instabox")
        node, config, snapshot = _spread_env([lane], [])
        for constraint in (None, "lane:instabox-vm"):
            with self.subTest(constraint=constraint):
                result = route(node, config, snapshot, _SPREAD_NOW, placement_constraint=constraint)
                self.assertEqual(result["reason"], "no_legal_candidate")
                self.assertIn({"cand": "instabox-vm/grok-4", "reason": "vm_implement_not_supported"}, result["excluded"])

    def test_vm_accept_routes_without_models_or_quota_readings(self):
        _, config, _ = _spread_env([_spread_lane("local-lane", "codex", "local", 0)], [])
        lane = dict(_spread_lane("instabox-vm", "vm", "vm_pro", 0), key="none", account_lane="instabox",
                    submit_point="lease acquired")
        config["lanes"]["lanes"].append(lane)
        config.pop("routing")
        node = dict(id="verify-1", type="vm_accept", repo="example/repo", data=node_data(), stage="build")
        res = route(node, config, {}, _SPREAD_NOW)
        self.assertEqual((res["placement"], res["agent"], res["lane_id"]), ("vm_pro", "vm", "instabox-vm"))
        self.assertFalse({"account", "model", "family", "effort"}.intersection(res))
        self.assertEqual(route(node, config, {}, _SPREAD_NOW, placement_constraint="local")["excluded"],
                         [{"cand": "local-lane", "reason": "vm_accept_requires_vm_pro"}])
        lane["key"] = "gateway"
        self.assertEqual(route(node, config, {}, _SPREAD_NOW, placement_constraint="vm_pro")["excluded"],
                         [{"cand": "instabox-vm", "reason": "invalid_vm_accept_lane"}])

    def test_review_and_generic_test_cannot_route_on_vm(self):
        lane = dict(_spread_lane("grok-vm", "grok", "vm_pro", 0), key="none", account_lane="instabox")
        node, config, snapshot = _spread_env([lane], [])
        for kind, reason in (("review", "review_placement_not_deliverable"), ("test", "unsupported_vm_node_type"),
                             ("accept", "unsupported_vm_node_type")):
            with self.subTest(kind=kind):
                node["type"] = config["routing"]["ratings"][0]["task_type"] = kind
                node["writer"] = {"actual_family": "openai", "verified": True, "verified_by": "ledger", "status": "verified"}
                self.assertEqual(route(node, config, snapshot, _SPREAD_NOW, placement_constraint="vm_pro")["excluded"],
                                 [{"cand": "grok-vm/grok-4", "reason": reason}])

    def test_unconstrained_batch_spreads_across_off_machine_planes(self):
        lanes = [
            _spread_lane("cloud-a", "codex", "cursor_cloud", 0),
            _spread_lane("remote-b", "codex", "remote-a", 0),
        ]
        node, config, snapshot = _spread_env(lanes, [_spread_account("codex", 80, "acct-codex")])
        inflight = {}
        chosen = []
        for _ in range(3):
            res = route(node, config, snapshot, _SPREAD_NOW, inflight_by_lane=dict(inflight))
            self.assertIsNotNone(res.get("placement"), res.get("reason"))
            chosen.append(res["lane_id"])
            inflight[res["lane_id"]] = inflight.get(res["lane_id"], 0) + 1
        self.assertEqual(chosen, ["cloud-a", "remote-b", "cloud-a"])

    def test_less_loaded_plane_wins_across_priority_and_raw_count(self):
        lanes = [
            _spread_lane("cloud-busy", "codex", "cursor_cloud", 4),
            _spread_lane("remote-light", "codex", "remote-a", 0),
        ]
        node, config, snapshot = _spread_env(lanes, [_spread_account("codex", 80, "acct-codex")])
        caps = config["limits"]["plane_caps"]["value"]
        caps["cloud"] = 6
        caps["remote"] = 2
        # 2/6 < 1/2, so the higher raw count and worse lane priority still wins.
        ratio = route(node, config, snapshot, _SPREAD_NOW, inflight_by_lane={"cloud-busy": 2, "remote-light": 1})
        self.assertEqual(ratio["lane_id"], "cloud-busy")
        self.assertFalse(any(item["reason"] == "lane_inflight_cap" for item in ratio["excluded"]))
        caps["cloud"] = 3
        caps["remote"] = 3
        idle = route(node, config, snapshot, _SPREAD_NOW, inflight_by_lane={"cloud-busy": 2})
        self.assertEqual(idle["lane_id"], "remote-light")

    def test_low_quota_demoted_below_healthy_account(self):
        lanes = [
            _spread_lane("healthy", "codex", "cursor_cloud", 5),
            _spread_lane("low", "grok", "remote-a", 0),
        ]
        accounts = [
            _spread_account("codex", 80, "acct-codex"),
            _spread_account("grok", 19, "acct-grok"),
        ]
        node, config, snapshot = _spread_env(lanes, accounts)
        first = route(node, config, snapshot, _SPREAD_NOW, inflight_by_lane={"healthy": 2})
        self.assertEqual(first["lane_id"], "healthy")
        self.assertFalse(any(item["cand"].startswith("low/") for item in first["excluded"]))
        boundary = [
            _spread_account("codex", 20, "acct-codex"),
            _spread_account("grok", 19, "acct-grok"),
        ]
        node, config, snapshot = _spread_env(
            [_spread_lane("at-floor", "codex", "cursor_cloud", 4), _spread_lane("below", "grok", "remote-a", 0)],
            boundary,
        )
        held = route(node, config, snapshot, _SPREAD_NOW)
        self.assertEqual(held["lane_id"], "at-floor")
        node, config, snapshot = _spread_env(lanes, accounts, lane_caps={"healthy": 1})
        second = route(node, config, snapshot, _SPREAD_NOW, inflight_by_lane={"healthy": 1})
        self.assertEqual(second["lane_id"], "low")
        self.assertTrue(any(item["reason"] == "lane_inflight_cap" and item["cand"].startswith("healthy/") for item in second["excluded"]))

    def test_non_live_lane_never_chosen(self):
        lanes = [
            _spread_lane("stopped", "codex", "cursor_cloud", 0, status="stopped"),
            _spread_lane("unprobed", "codex", "cursor_cloud", 0, status="entry_present_unprobed"),
            _spread_lane("live", "codex", "remote-a", 9),
        ]
        node, config, snapshot = _spread_env(lanes, [_spread_account("codex", 10, "acct-codex")])
        res = route(node, config, snapshot, _SPREAD_NOW, inflight_by_lane={"live": 2})
        self.assertEqual(res["lane_id"], "live")
        reasons = {item["cand"].split("/")[0]: item["reason"] for item in res["excluded"]}
        self.assertEqual(reasons.get("stopped"), "lane_not_live")
        self.assertEqual(reasons.get("unprobed"), "lane_not_live")
        dead = [_spread_lane("stopped", "codex", "cursor_cloud", 0, status="stopped")]
        node, config, snapshot = _spread_env(dead, [_spread_account("codex", 80, "acct-codex")])
        blocked = route(node, config, snapshot, _SPREAD_NOW)
        self.assertIsNone(blocked.get("placement"))
        self.assertEqual(blocked["reason"], "no_legal_candidate")

    def test_local_never_ahead_of_off_machine_for_normal_work(self):
        lanes = [
            _spread_lane("codex-remote", "codex", "remote-a", 9),
            _spread_lane("local_orca_worker", "codex", "local", 0),
        ]
        node, config, snapshot = _spread_env(lanes, [_spread_account("codex", 80, "acct-a1")])
        # Off-machine beats local even when loaded below cap; only when capped does it spill to local.
        idle = route(node, config, snapshot, _SPREAD_NOW, inflight_by_lane={})
        loaded = route(node, config, snapshot, _SPREAD_NOW, inflight_by_lane={"codex-remote": 2}, inflight_by_plane={"remote": 2})
        capped = route(node, config, snapshot, _SPREAD_NOW, inflight_by_lane={"codex-remote": 3}, inflight_by_plane={"remote": 3})
        self.assertEqual(idle["lane_id"], "codex-remote")
        self.assertEqual(loaded["lane_id"], "codex-remote")
        self.assertEqual(loaded["placement"], "remote-a")
        self.assertEqual(capped["lane_id"], "local_orca_worker")
        self.assertEqual(capped["placement"], "local")

    def test_low_quota_peers_keep_lane_priority(self):
        """Among low-quota off-machine peers, lane priority decides before remaining quota.

        Cloud-first implement ranking puts rating priority (#7) and the lane's priority (#8) ahead of
        the remaining-quota tiebreaker, so the priority-0 lane "better" now wins over the priority-4
        lane "worse" even though "worse" has more 7d quota left (15% > 10%). Before, remaining quota
        decided and "worse" was chosen.
        """
        lanes = [
            _spread_lane("better", "codex", "cursor_cloud", 0),
            _spread_lane("worse", "grok", "remote-a", 4),
        ]
        accounts = [
            _spread_account("codex", 10, "acct-codex"),
            _spread_account("grok", 15, "acct-grok"),
        ]
        node, config, snapshot = _spread_env(lanes, accounts)
        # Among low-quota peers (<20%), lane priority (0 < 4) wins ahead of remaining quota (15% > 10%).
        res = route(node, config, snapshot, _SPREAD_NOW, inflight_by_lane={})
        self.assertEqual(res["lane_id"], "better")
        self.assertFalse(res["excluded"])
        accounts_tied = [
            _spread_account("codex", 15, "acct-codex"),
            _spread_account("grok", 15, "acct-grok"),
        ]
        node2, config2, snapshot2 = _spread_env(lanes, accounts_tied)
        res2 = route(node2, config2, snapshot2, _SPREAD_NOW, inflight_by_lane={})
        self.assertEqual(res2["lane_id"], "better")

    def test_tie_break_is_deterministic(self):
        lanes = [
            _spread_lane("cloud-b", "codex", "cursor_cloud", 1),
            _spread_lane("cloud-a", "codex", "cursor_cloud", 1),
        ]
        accounts = [
            _spread_account("codex", 80, "acct-b"),
            _spread_account("codex", 80, "acct-a"),
        ]
        node, config, snapshot = _spread_env(lanes, accounts)
        forward = route(node, config, snapshot, _SPREAD_NOW)
        rev_node, rev_config, rev_snapshot = _spread_env(list(reversed(lanes)), list(reversed(accounts)))
        backward = route(rev_node, rev_config, rev_snapshot, _SPREAD_NOW)
        self.assertEqual((forward["lane_id"], forward["account"]), ("cloud-a", "acct-a"))
        self.assertEqual((backward["lane_id"], backward["account"]), ("cloud-a", "acct-a"))
        rating = config["routing"]["ratings"][0]
        config["routing"]["ratings"] = [dict(rating, id="impl-z"), dict(rating, id="impl-a")]
        rated = route(node, config, snapshot, _SPREAD_NOW)
        self.assertEqual(rated["decided_by"]["capability_rating"], "impl-a")

    def test_plane_cap_is_a_hard_exclusion(self):
        lanes = [
            _spread_lane("cloud-a", "codex", "cursor_cloud", 0),
            _spread_lane("remote-b", "codex", "remote-a", 4),
        ]
        node, config, snapshot = _spread_env(lanes, [_spread_account("codex", 80, "acct-codex")])
        config["limits"]["plane_caps"]["value"]["cloud"] = 2
        res = route(node, config, snapshot, _SPREAD_NOW, inflight_by_lane={"cloud-a": 2})
        self.assertEqual(res["lane_id"], "remote-b")
        self.assertTrue(any(
            item["reason"] == "plane_inflight_cap" and item["cand"].startswith("cloud-a/")
            for item in res["excluded"]
        ))
        alone = [_spread_lane("cloud-a", "codex", "cursor_cloud", 0)]
        node, config, snapshot = _spread_env(alone, [_spread_account("codex", 80, "acct-codex")])
        blocked = route(node, config, snapshot, _SPREAD_NOW, inflight_by_lane={"cloud-a": 4})
        self.assertIsNone(blocked.get("placement"))
        self.assertEqual(blocked["reason"], "no_legal_candidate")
        self.assertTrue(any(item["reason"] == "plane_inflight_cap" for item in blocked["excluded"]))

    def test_free_lane_beats_paid_without_weekly_window(self):
        """Free (subscription) lanes always beat paid (pay-per-use) lanes, even across plane and weekly band.

        Owner rule: subscription first, pay-per-use only as fallback. Because payment tier
        (account.get("paid") is True) is the #1 key in the implement rank order—strictly ahead
        of plane == "local" (#2) and weekly_low_or_unk (#3)—a free local lane beats a paid
        remote lane both when the paid account lacks a 7d weekly window and when it reports
        a healthy 7d weekly window.
        """
        lanes = [
            _spread_lane("free-cloud", "codex", "cursor_cloud", 9),
            _spread_lane("paid-remote", "grok", "remote-a", 0),
            _spread_lane("free-local", "codex", "local", 0),
        ]
        free = _spread_account("codex", 10, "acct-codex")
        sub = _spread_account("grok", 0, "acct-sub")
        sub["state"] = "exhausted"
        paid = _spread_account("grok", 40, "acct-paid")
        paid["paid"] = True
        paid["windows"] = {"5h": 40}
        node, config, snapshot = _spread_env(lanes, [free, sub, paid])
        config["routing"]["group_members"]["xai"] = ["acct-sub"]
        config["routing"]["paid_accounts"] = {"xai": ["acct-paid"]}
        res = route(node, config, snapshot, _SPREAD_NOW, inflight_by_lane={"free-cloud": 2})
        self.assertEqual(res["lane_id"], "free-cloud")
        self.assertFalse(any(item["cand"].endswith("/acct-paid") for item in res["excluded"]))
        # Even when free-cloud is unavailable, free-local still beats idle paid-remote (unknown weekly).
        cfg_no_cloud = dict(config, lanes=dict(
            config["lanes"],
            lanes=[l for l in config["lanes"]["lanes"] if l["id"] != "free-cloud"],
        ))
        res_local = route(node, cfg_no_cloud, snapshot, _SPREAD_NOW)
        self.assertEqual(res_local["lane_id"], "free-local")
        self.assertEqual(res_local["placement"], "local")
        self.assertFalse(any(item["cand"].endswith("/acct-paid") for item in res_local["excluded"]))
        # Without the paid windows override (paid remote has a healthy 7d=40% window while free local
        # is in the low 7d=10% band), free-local still beats paid-remote because payment tier ranks #1.
        snap_paid_healthy = dict(snapshot, accounts=[
            dict(acct, windows={"5h": 40, "7d": 40}) if acct["account"] == "acct-paid" else acct
            for acct in snapshot["accounts"]
        ])
        res_local_vs_healthy_paid = route(node, cfg_no_cloud, snap_paid_healthy, _SPREAD_NOW)
        self.assertEqual(res_local_vs_healthy_paid["lane_id"], "free-local")
        self.assertEqual(res_local_vs_healthy_paid["placement"], "local")
        self.assertFalse(any(item["cand"].endswith("/acct-paid") for item in res_local_vs_healthy_paid["excluded"]))
        # Even with only the loaded free-cloud lane vs idle paid-remote (unknown weekly), free still beats paid.
        cfg_no_local = dict(config, lanes=dict(
            config["lanes"],
            lanes=[l for l in config["lanes"]["lanes"] if l["id"] != "free-local"],
        ))
        res_cloud = route(node, cfg_no_local, snapshot, _SPREAD_NOW, inflight_by_lane={"free-cloud": 2})
        self.assertEqual(res_cloud["lane_id"], "free-cloud")


class ComplexityTieredQuotaRoutingTests(unittest.TestCase):
    """Tests for S/M/L classification, catalog tier filtering, quota sort key, stickiness, and cross-family pairs."""

    NOW = "2026-12-12T12:00:00Z"

    def _base_env(
        self,
        *,
        ratings=None,
        lanes=None,
        accounts=None,
        state_machine_paths=None,
        lane_caps=None,
        plane_caps=None,
        paid_accounts=None,
        group_members=None,
        readings_map_lanes=None,
    ):
        legacy = {"repos": {"example/repo": {"local_only": False, "repo_class": "normal"}}}
        repo_policy = digested_policy(
            {"example/repo": {"local_only": False, "repo_class": "normal"}}, legacy=legacy,
        )
        eff_ratings = ratings if ratings is not None else [
            {
                "id": "impl-grok", "source": "catalog/model-info.json#grok-4.7/high",
                "task_type": "implement", "agent": "grok", "family": "xai", "group": "xai",
                "model": "grok-4.7", "effort": "high", "priority": 2,
            },
            {
                "id": "impl-codex-sol", "source": "catalog/model-info.json#gpt-6.2-sol/high",
                "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai",
                "model": "gpt-6.2-sol", "effort": "high", "priority": 1,
            },
            {
                "id": "impl-agy", "source": "catalog/model-info.json#gemini-4-neon/high",
                "task_type": "implement", "agent": "agy", "family": "google", "group": "google",
                "model": "gemini-4-neon", "effort": "high", "priority": 0,
            },
        ]
        eff_lanes = lanes if lanes is not None else [
            route_lane("grok-local", agent="grok", account_lane="grok", placement="local", priority=3, key="direct"),
            route_lane("codex-local", agent="codex", account_lane="codex", placement="local", priority=2, key="direct"),
            route_lane("agy-local", agent="agy", account_lane="agy", placement="local", priority=1, key="direct"),
        ]
        eff_accounts = accounts if accounts is not None else [
            account_row("acct-grok", lane="grok", family="xai", group="xai", windows={"5h": 80, "7d": 80}, cooldown_until=None, reset_at=None),
            account_row("acct-codex", lane="codex", family="openai", group="openai", windows={"5h": 80, "7d": 80}, cooldown_until=None, reset_at=None),
            account_row("acct-agy", lane="agy", family="google", group="google", windows={"5h": 80, "7d": 80}, cooldown_until=None, reset_at=None),
        ]
        eff_groups = {
            "xai": ["xai"],
            "openai": ["openai"],
            "google": ["google"],
            "anthropic": ["anthropic"],
            "cursor": ["cursor"],
        }
        eff_members = group_members if group_members is not None else {
            "xai": ["acct-grok"],
            "openai": ["acct-codex"],
            "google": ["acct-agy"],
        }
        routing = {
            "ratings": eff_ratings,
            "groups": eff_groups,
            "group_members": eff_members,
        }
        if state_machine_paths is not None:
            routing["state_machine_paths"] = list(state_machine_paths)
        if paid_accounts is not None:
            routing["paid_accounts"] = paid_accounts
        eff_limits = limits(
            external_procs=12,
            plane_caps=plane_caps or {"cloud": 4, "remote": 4, "vm": 4, "local": 6},
            local_workers=[2, (plane_caps or {}).get("local", 6)],
        )
        if lane_caps is not None:
            eff_limits["max_inflight_dispatches_by_lane"] = lane_caps
        rmap_lanes = readings_map_lanes if readings_map_lanes is not None else {
            "grok": {"group": "xai", "required_windows": ["5h", "7d"]},
            "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
            "agy": {"group": "google", "required_windows": ["5h", "7d"]},
            "claude": {"group": "anthropic", "required_windows": ["5h", "7d"]},
            "cursor": {"group": "cursor", "required_windows": ["5h", "7d"]},
        }
        config = {
            "routing": routing,
            "lanes": {
                "stages": [
                    {"name": "build", "placement_constraint": "any"},
                    {"name": "review", "placement_constraint": "any"},
                ],
                "lanes": eff_lanes,
            },
            "limits": eff_limits,
            "repo_policy": repo_policy,
            "legacy_repo_policy": legacy,
            "readings_map": {"lanes": rmap_lanes, "providers": {}, "valid": True},
        }
        snapshot = {
            "taken_at": self.NOW,
            "accounts": eff_accounts,
            "key_allow": [],
            "local": {"active_workers": 0, "external_procs": 0, "state": "enough"},
        }
        return config, snapshot

    def _impl_node(self, **overrides):
        node = {
            "id": "impl-tier-1",
            "type": "implement",
            "risk": "small",
            "est_lines": 50,
            "owned_files": ["src/app.py"],
            "repo": "example/repo",
            "stage": "build",
            "data": node_data(),
        }
        node.update(overrides)
        return node

    def test_classifier_all_s_m_l_boundaries_and_missing_inputs_fail_closed(self):
        sm_cfg = {"routing": {"state_machine_paths": ["src/workro/route.py", "src/workro/scheduler*.py", "src/workro/accept/**"]}}
        base = {"risk": "small", "est_lines": 100, "owned_files": ["src/app.py"]}
        # S boundaries
        self.assertEqual(classify_complexity(base, sm_cfg), "S")
        self.assertEqual(classify_complexity({**base, "risk": "low", "est_lines": 0}, sm_cfg), "S")
        self.assertEqual(classify_complexity({**base, "risk": "normal", "est_lines": 100}, sm_cfg), "S")
        self.assertEqual(
            classify_complexity({"risk": "small", "size": {"estimate_lines": 100}, "owned_files": ["src/app.py"]}, sm_cfg),
            "S",
        )

        # M boundaries: risk == medium, exactly 2 owned files, est_lines > 100 (up to 350)
        self.assertEqual(classify_complexity({**base, "risk": "medium", "est_lines": 10}, sm_cfg), "M")
        self.assertEqual(classify_complexity({**base, "est_lines": 10, "owned_files": ["src/a.py", "src/b.py"]}, sm_cfg), "M")
        self.assertEqual(classify_complexity({**base, "est_lines": 101}, sm_cfg), "M")
        self.assertEqual(classify_complexity({**base, "est_lines": 350}, sm_cfg), "M")
        self.assertEqual(
            classify_complexity({"risk": "small", "size": {"estimate_lines": 101}, "owned_files": ["src/app.py"]}, sm_cfg),
            "M",
        )

        # L boundaries: risk == high, est_lines > 350, kind == multi_file, >= 3 owned files, state-machine path match
        self.assertEqual(classify_complexity({**base, "risk": "high", "est_lines": 10}, sm_cfg), "L")
        self.assertEqual(classify_complexity({**base, "est_lines": 351}, sm_cfg), "L")
        self.assertEqual(
            classify_complexity({"risk": "small", "size": {"estimate_lines": 351}, "owned_files": ["src/app.py"]}, sm_cfg),
            "L",
        )
        self.assertEqual(classify_complexity({**base, "kind": "multi_file", "est_lines": 10}, sm_cfg), "L")
        self.assertEqual(classify_complexity({**base, "work_kinds": ["multi_file"], "est_lines": 10}, sm_cfg), "L")
        self.assertEqual(
            classify_complexity({**base, "est_lines": 10, "owned_files": ["src/a.py", "src/b.py", "src/c.py"]}, sm_cfg),
            "L",
        )
        for sm_path in (
            "src/workro/route.py",
            "./src/workro/route.py",
            "src/workro/scheduler_graph.py",
            "src/workro/accept/core.py",
            "src/workro/**",
        ):
            with self.subTest(sm_path=sm_path):
                self.assertEqual(classify_complexity({**base, "est_lines": 10, "owned_files": [sm_path]}, sm_cfg), "L")

        # Closed fail-to-L on missing or malformed inputs
        for missing_or_bad in (
            None,
            "not-a-dict",
            {"est_lines": 10, "owned_files": ["src/a.py"]},  # missing risk
            {"risk": "small", "owned_files": ["src/a.py"]},  # missing est_lines
            {"risk": "small", "est_lines": 10},  # missing owned_files
            {"risk": "small", "est_lines": 10, "owned_files": []},  # empty owned_files
            {"risk": "small", "est_lines": -1, "owned_files": ["src/a.py"]},
            {"risk": "small", "est_lines": True, "owned_files": ["src/a.py"]},
            {"risk": "small", "est_lines": 10, "size": {"estimate_lines": 20}, "owned_files": ["src/a.py"]},
            {"risk": "unknown", "est_lines": 10, "owned_files": ["src/a.py"]},
            {"risk": "small", "est_lines": 10, "owned_files": ["src/a.py"], "kind": None},
            {"risk": "small", "est_lines": 10, "owned_files": [""]},
        ):
            with self.subTest(missing_or_bad=missing_or_bad):
                self.assertEqual(classify_complexity(missing_or_bad, sm_cfg), "L")
        self.assertEqual(classify_complexity(base, {"routing": {"state_machine_paths": "bad"}}), "L")

    def test_classifier_excludes_top_level_tests_from_owned_file_count(self):
        sm_cfg = {"routing": {"state_machine_paths": ["src/workro/route.py"]}}
        # A: two source files plus test files → M, not L from total owned count
        two_src = {"risk": "normal", "est_lines": 100, "owned_files": ["src/a.py", "src/b.py", "tests/t1.py", "tests/t2.py"]}
        self.assertEqual(classify_complexity(two_src, sm_cfg), "M")
        self.assertEqual(
            classify_complexity({**two_src, "owned_files": ["src/a.py", "src/b.py", "Tests/t1.py", "Tests/t2.py"]}, sm_cfg),
            "M",
        )
        # Negative A: without test-file exclusion, four owned files would be L
        self.assertEqual(classify_complexity({**two_src, "owned_files": ["src/a.py", "src/b.py", "src/c.py", "src/d.py"]}, sm_cfg), "L")

        # B: three source files → L; extra test files do not change that
        three_src = {"risk": "normal", "est_lines": 10, "owned_files": ["src/a.py", "src/b.py", "src/c.py"]}
        self.assertEqual(classify_complexity(three_src, sm_cfg), "L")
        self.assertEqual(classify_complexity({**three_src, "owned_files": [*three_src["owned_files"], "tests/t.py"]}, sm_cfg), "L")

        # C: one source plus one test file
        one_src_one_test = {"owned_files": ["src/a.py", "tests/t.py"]}
        for risk in ("small", "low", "normal"):
            for est in (0, 100):
                with self.subTest(risk=risk, est_lines=est):
                    self.assertEqual(classify_complexity({"risk": risk, "est_lines": est, **one_src_one_test}, sm_cfg), "S")
            for est in (101, 350):
                with self.subTest(risk=risk, est_lines=est):
                    self.assertEqual(classify_complexity({"risk": risk, "est_lines": est, **one_src_one_test}, sm_cfg), "M")
            self.assertEqual(classify_complexity({"risk": risk, "est_lines": 351, **one_src_one_test}, sm_cfg), "L")
        self.assertEqual(
            classify_complexity({"risk": "medium", "est_lines": 10, **one_src_one_test}, sm_cfg),
            "M",
        )

        # D: only test-owned files → M up to 350 lines, never S; three test files stay M
        for risk in ("small", "low", "normal"):
            for path in ("tests/a.py", "Tests/a.py"):
                for est in (0, 10, 350):
                    with self.subTest(risk=risk, owned=path, est_lines=est):
                        self.assertEqual(classify_complexity({"risk": risk, "est_lines": est, "owned_files": [path]}, sm_cfg), "M")
                self.assertEqual(classify_complexity({"risk": risk, "est_lines": 351, "owned_files": [path]}, sm_cfg), "L")
        self.assertEqual(
            classify_complexity(
                {"risk": "normal", "est_lines": 10, "owned_files": ["tests/a.py", "tests/b.py", "tests/c.py"]},
                sm_cfg,
            ),
            "M",
        )

        # E: gates that still return L for test-only or test paths
        self.assertEqual(classify_complexity({"risk": "high", "est_lines": 10, "owned_files": ["tests/a.py"]}, sm_cfg), "L")
        self.assertEqual(classify_complexity({"risk": "small", "est_lines": 351, "owned_files": ["tests/a.py"]}, sm_cfg), "L")
        self.assertEqual(classify_complexity({"risk": "small", "owned_files": ["tests/a.py"]}, sm_cfg), "L")
        gate_cfg = {"routing": {"state_machine_paths": ["tests/gate.py"]}}
        self.assertEqual(
            classify_complexity({"risk": "small", "est_lines": 10, "owned_files": ["tests/gate.py"]}, gate_cfg),
            "L",
        )
        self.assertEqual(classify_complexity({"risk": "small", "est_lines": 10, "owned_files": ["tests/a.py"], "kind": "multi_file"}, sm_cfg), "L")

        # F: paths that still count as source files
        self.assertEqual(classify_complexity({"risk": "small", "est_lines": 100, "owned_files": ["tests.py"]}, sm_cfg), "S")
        self.assertEqual(classify_complexity({"risk": "small", "est_lines": 100, "owned_files": ["src/tests/a.py"]}, sm_cfg), "S")
        self.assertEqual(
            classify_complexity({"risk": "small", "est_lines": 100, "owned_files": ["tests.py", "src/tests/a.py"]}, sm_cfg),
            "M",
        )
        self.assertEqual(
            classify_complexity({"risk": "small", "est_lines": 100, "owned_files": ["tests.py", "tests/a.py"]}, sm_cfg),
            "S",
        )
        self.assertEqual(
            classify_complexity(
                {"risk": "small", "est_lines": 10, "owned_files": ["tests.py", "src/tests/a.py", "src/c.py"]},
                sm_cfg,
            ),
            "L",
        )
        self.assertEqual(
            classify_complexity({"risk": "small", "est_lines": 10, "owned_files": ["src/a.py", r"tests\t.py"]}, sm_cfg),
            "S",
        )

    def test_classifier_normalizes_top_level_tests_paths(self):
        base = {"risk": "small", "est_lines": 10}
        for path in (r"tests\a.py", r".\tests\a.py", "././TESTS/nested/b.py"):
            with self.subTest(path=path):
                self.assertEqual(classify_complexity({**base, "owned_files": [path]}), "M")
        for path in ("tests", "./Tests", "Tests.py", "test/a.py", "spec/a.py", r"src\Tests\a.py"):
            with self.subTest(path=path):
                self.assertEqual(classify_complexity({**base, "owned_files": [path]}), "S")
        self.assertEqual(classify_complexity({
            "risk": "normal", "est_lines": 100,
            "owned_files": ["src/a.py", "src/b.py", r"tests\t1.py", r"Tests\t2.py"],
        }), "M")

    def test_classifier_keeps_state_machine_matches_case_sensitive_for_tests(self):
        node = {"risk": "small", "est_lines": 10, "owned_files": [r".\Tests\gate.py"]}
        self.assertEqual(classify_complexity(node, state_machine_paths=["Tests/gate.py"]), "L")
        self.assertEqual(classify_complexity(node, state_machine_paths=["tests/gate.py"]), "M")

    def test_catalog_tier_helper_resolves_effort_and_task_type(self):
        self.assertEqual(model_tier_from_catalog("gpt-6.2-sol", effort="medium"), "M")
        self.assertEqual(model_tier_from_catalog("gpt-6.2-sol", effort="medium", task_type="implement"), "M")
        self.assertEqual(model_tier_from_catalog("gpt-6.2-sol", effort="high", task_type="implement"), "M")
        self.assertIsNone(model_tier_from_catalog("gpt-6.2-sol", effort="xhigh"))
        self.assertEqual(model_tier_from_catalog("gpt-6.2-sol"), "M")

    def test_catalog_avoid_for_disqualifies_matching_effort_even_at_class_s(self):
        config, snapshot = self._base_env()
        rating = dict(config["routing"]["ratings"][1], tier="L", effort="medium", source="owner line")
        config["routing"]["ratings"] = [rating]
        config["routing"]["model_tiers"] = {"gpt-6.2-sol": "L"}
        config["catalog"] = [
            {"model": "gpt-6.2-sol", "effort": "medium", "tier": "L", "avoid_for": ["implement"]},
            {"model": "gpt-6.2-sol", "effort": "high", "tier": "L", "avoid_for": []},
        ]
        result = route(self._impl_node(), config, snapshot, self.NOW)
        self.assertEqual(result.get("reason"), "no_legal_candidate", result)
        self.assertIn({"cand": "codex-local/gpt-6.2-sol", "reason": "below_min_tier"}, result["excluded"])
        rating["effort"] = "high"
        self.assertEqual(route(self._impl_node(), config, snapshot, self.NOW)["effort"], "high")

    def test_catalog_tier_requires_matching_effort_above_class_s(self):
        config, snapshot = self._base_env()
        rating = dict(config["routing"]["ratings"][1], tier="L", effort="xhigh", source="owner line")
        config["routing"]["ratings"] = [rating]
        config["routing"]["model_tiers"] = {rating["model"]: "L"}
        node = self._impl_node(est_lines=101)
        result = route(node, config, snapshot, self.NOW)
        self.assertEqual(result.get("reason"), "no_legal_candidate", result)
        self.assertIn({"cand": "codex-local/gpt-6.2-sol", "reason": "below_min_tier"}, result["excluded"])
        rating["effort"] = "high"
        self.assertEqual(route(node, config, snapshot, self.NOW)["effort"], "high")

    def test_catalog_tiers_filter_and_tier_excess_routing_for_s_m_l(self):
        # Catalog tier derivation
        self.assertEqual(model_tier_from_catalog("grok-4.7"), "S")
        self.assertEqual(model_tier_from_catalog("gpt-6.2-sol", effort="high"), "M")
        self.assertEqual(model_tier_from_catalog("composer-2.5"), "M")
        self.assertEqual(model_tier_from_catalog("gemini-4-neon"), "L")
        self.assertEqual(model_tier_from_catalog("gpt-6.3-astra", effort="xhigh"), "L")
        self.assertEqual(model_tier_from_catalog("claude-fable-5-2", effort="xhigh"), "L")

        config, snapshot = self._base_env(state_machine_paths=["src/workro/route.py"])

        # Class S -> grok-4.7 (S, tier_excess=0) beats gpt-6.2-sol (M, 1) and gemini-4-neon (L, 2).
        res_s = route(self._impl_node(risk="small", est_lines=100, owned_files=["src/app.py"]), config, snapshot, self.NOW)
        self.assertEqual((res_s["agent"], res_s["model"]), ("grok", "grok-4.7"))

        # Class M (risk="medium", 2 files, or est_lines=101) -> grok-4.7 excluded (below_min_tier), gpt-6.2-sol (M, tier_excess=0) wins.
        for m_overrides in (
            {"risk": "medium", "est_lines": 10, "owned_files": ["src/app.py"]},
            {"risk": "small", "est_lines": 10, "owned_files": ["src/a.py", "src/b.py"]},
            {"risk": "small", "est_lines": 101, "owned_files": ["src/app.py"]},
        ):
            with self.subTest(m_case=m_overrides):
                res_m = route(self._impl_node(**m_overrides), config, snapshot, self.NOW)
                self.assertEqual((res_m["agent"], res_m["model"]), ("codex", "gpt-6.2-sol"))
                self.assertIn({"cand": "grok-local/grok-4.7", "reason": "below_min_tier"}, res_m["excluded"])

        # Class L (high risk, >350 lines, multi_file, 3 files, state-machine path, or missing inputs) -> only L-tier eligible.
        missing_node = self._impl_node()
        del missing_node["est_lines"]
        for l_node in (
            self._impl_node(risk="high", est_lines=10, owned_files=["src/app.py"]),
            self._impl_node(est_lines=351),
            self._impl_node(kind="multi_file"),
            self._impl_node(owned_files=["src/a.py", "src/b.py", "src/c.py"]),
            self._impl_node(owned_files=["src/workro/route.py"]),
            missing_node,
        ):
            with self.subTest(l_node=l_node):
                res_l = route(l_node, config, snapshot, self.NOW)
                self.assertEqual((res_l["agent"], res_l["model"]), ("agy", "gemini-4-neon"))
                self.assertIn({"cand": "grok-local/grok-4.7", "reason": "below_min_tier"}, res_l["excluded"])
                self.assertIn({"cand": "codex-local/gpt-6.2-sol", "reason": "below_min_tier"}, res_l["excluded"])

        # New node fields do not break egress check.
        egress_node = self._impl_node(
            est_lines=80, owned_files=["src/app.py"], kind="single_file",
            excluded_writer_families=["xai"], min_tier="M", spec_revision="rev-1",
        )
        self.assertTrue(may_egress(
            parse_node_egress(egress_node, config["lanes"]),
            parse_repo_policy(config["repo_policy"]),
            parse_stage_register(config["lanes"]),
        ))

    def test_sort_key_order_unknown_quota_and_no_40pct_floor(self):
        # 1. weekly_remaining < 20% (or, without a 7d window, the lane's required window < 20%) dominates paid, tier_excess, inflight/cap, -remaining_pct, lane_id.
        config, snapshot = self._base_env(
            accounts=[
                account_row("acct-grok", lane="grok", family="xai", group="xai", windows={"5h": 95, "7d": 19}, cooldown_until=None, reset_at=None),
                account_row("acct-codex", lane="codex", family="openai", group="openai", windows={"5h": 19}, cooldown_until=None, reset_at=None),
                account_row("acct-agy", lane="agy", family="google", group="google", windows={"5h": 25, "7d": 20}, cooldown_until=None, reset_at=None),
            ],
            readings_map_lanes={
                "grok": {"group": "xai", "required_windows": ["5h", "7d"]},
                "codex": {"group": "openai", "required_windows": ["5h"]},
                "agy": {"group": "google", "required_windows": ["5h", "7d"]},
            },
            lane_caps={"grok-local": 4, "codex-local": 4, "agy-local": 4},
        )
        # agy has weekly=20 (>=20, healthy), tier_excess=2, inflight=3/4, 5h=25 -> beats grok (7d=19) and codex (no 7d, its lane's 5h=19).
        res1 = route(self._impl_node(), config, snapshot, self.NOW, inflight_by_lane={"agy-local": 3})
        self.assertEqual(res1["lane_id"], "agy-local")

        # 2. An account without a 7d window is ranked by its lane's required window (here 5h):
        # at 95 it is healthy and beats a known 7d=5; at 4 it is low and sorts after it.
        unk_ratings = [
            {"id": "r-g1", "source": "catalog/model-info.json#grok-4.7/high", "task_type": "implement", "agent": "grok", "family": "xai", "group": "xai", "model": "grok-4.7", "effort": "high", "priority": 0},
            {"id": "r-c1", "source": "owner line", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-5.4", "effort": "high", "priority": 0, "tier": "S"},
        ]
        unk_lanes = [
            route_lane("lane-z-low", agent="grok", account_lane="grok", placement="local", priority=0, key="direct"),
            route_lane("lane-a-unk", agent="codex", account_lane="codex", placement="local", priority=0, key="direct"),
        ]
        unk_accts = [
            account_row("acct-low-5", lane="grok", family="xai", group="xai", windows={"5h": 5, "7d": 5}, cooldown_until=None, reset_at=None),
            account_row("acct-unk-95", lane="codex", family="openai", group="openai", windows={"5h": 95}, cooldown_until=None, reset_at=None),
        ]
        cfg_unk, snap_unk = self._base_env(
            ratings=unk_ratings, lanes=unk_lanes, accounts=unk_accts,
            readings_map_lanes={
                "grok": {"group": "xai", "required_windows": ["5h", "7d"]},
                "codex": {"group": "openai", "required_windows": ["5h"]},
            },
        )
        cfg_unk["routing"]["model_tiers"] = {"gpt-5.4": "S"}
        res_unk = route(self._impl_node(), cfg_unk, snap_unk, self.NOW)
        self.assertEqual((res_unk["lane_id"], res_unk["account"]), ("lane-a-unk", "acct-unk-95"))
        snap_unk["accounts"][1]["windows"] = {"5h": 4}
        res_unk = route(self._impl_node(), cfg_unk, snap_unk, self.NOW)
        self.assertEqual((res_unk["lane_id"], res_unk["account"]), ("lane-z-low", "acct-low-5"))
        # Once known-low is exhausted, the low lane without a 7d window is still eligible and picked.
        snap_unk["accounts"][0]["state"] = "exhausted"
        snap_unk["accounts"][0]["windows"] = {"5h": 0, "7d": 0}
        res_unk2 = route(self._impl_node(), cfg_unk, snap_unk, self.NOW)
        self.assertEqual((res_unk2["lane_id"], res_unk2["account"]), ("lane-a-unk", "acct-unk-95"))

        # 3. paid dominates tier_excess, inflight/cap, -remaining_pct:
        # Free L-tier agy (tier_excess=2, loaded 2/4, 30% remaining) beats paid S-tier grok (tier_excess=0, idle, 99% remaining).
        paid_accts = [
            account_row("acct-grok-sub", lane="grok", family="xai", group="xai", state="exhausted", paid=False, windows={"5h": 0, "7d": 0}, cooldown_until=None, reset_at=None),
            account_row("acct-grok-paid", lane="grok", family="xai", group="xai", state="enough", paid=True, windows={"5h": 99, "7d": 99}, cooldown_until=None, reset_at=None),
            account_row("acct-agy", lane="agy", family="google", group="google", state="enough", paid=False, windows={"5h": 30, "7d": 30}, cooldown_until=None, reset_at=None),
        ]
        cfg_paid, snap_paid = self._base_env(
            accounts=paid_accts,
            paid_accounts={"xai": ["acct-grok-paid"]},
            group_members={"xai": ["acct-grok-sub"], "google": ["acct-agy"]},
            lane_caps={"agy-local": 4, "grok-local": 4},
        )
        res_paid = route(self._impl_node(), cfg_paid, snap_paid, self.NOW, inflight_by_lane={"agy-local": 2})
        self.assertEqual((res_paid["lane_id"], res_paid["account"]), ("agy-local", "acct-agy"))

        # 4. tier_excess dominates inflight/cap and -remaining_pct:
        # S-tier grok (tier_excess=0, 3/4 load, 25% remaining) beats M-tier codex (tier_excess=1, idle, 95% remaining).
        cfg_te, snap_te = self._base_env(
            accounts=[
                account_row("acct-grok", lane="grok", family="xai", group="xai", windows={"5h": 25, "7d": 25}, cooldown_until=None, reset_at=None),
                account_row("acct-codex", lane="codex", family="openai", group="openai", windows={"5h": 95, "7d": 95}, cooldown_until=None, reset_at=None),
                account_row("acct-agy", lane="agy", family="google", group="google", windows={"5h": 99, "7d": 99}, cooldown_until=None, reset_at=None),
            ],
            lane_caps={"grok-local": 4, "codex-local": 4, "agy-local": 4},
        )
        res_te = route(self._impl_node(), cfg_te, snap_te, self.NOW, inflight_by_lane={"grok-local": 3})
        self.assertEqual(res_te["lane_id"], "grok-local")

        # 5. inflight/cap dominates -remaining_pct and lane_id:
        # Two M-tier lanes for M task: lane-z (1/4 = 0.25, 25% remaining) beats lane-a (1/2 = 0.50, 95% remaining).
        ratio_ratings = [
            {"id": "r-a", "source": "owner line", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "m-a", "effort": "high", "priority": 0, "tier": "M"},
            {"id": "r-z", "source": "owner line", "task_type": "implement", "agent": "agy", "family": "google", "group": "google", "model": "m-z", "effort": "high", "priority": 5, "tier": "M"},
        ]
        ratio_lanes = [
            route_lane("lane-a", agent="codex", account_lane="codex", placement="local", priority=0, key="direct"),
            route_lane("lane-z", agent="agy", account_lane="agy", placement="local", priority=5, key="direct"),
        ]
        ratio_accts = [
            account_row("acct-codex", lane="codex", family="openai", group="openai", windows={"5h": 95, "7d": 95}, cooldown_until=None, reset_at=None),
            account_row("acct-agy", lane="agy", family="google", group="google", windows={"5h": 25, "7d": 25}, cooldown_until=None, reset_at=None),
        ]
        cfg_rat, snap_rat = self._base_env(
            ratings=ratio_ratings, lanes=ratio_lanes, accounts=ratio_accts,
            lane_caps={"lane-a": 2, "lane-z": 4},
        )
        cfg_rat["routing"]["model_tiers"] = {"m-a": "M", "m-z": "M"}
        m_node = self._impl_node(risk="medium", est_lines=150)
        res_rat = route(m_node, cfg_rat, snap_rat, self.NOW, inflight_by_lane={"lane-a": 1, "lane-z": 1})
        self.assertEqual(res_rat["lane_id"], "lane-z")

        # 6. -remaining_pct dominates lane_id, and lane_id breaks full ties:
        res_rem = route(m_node, cfg_rat, snap_rat, self.NOW, inflight_by_lane={"lane-a": 1, "lane-z": 2})
        self.assertEqual(res_rem["lane_id"], "lane-a")  # both 0.5 -> 95% beats 25%
        snap_rat["accounts"][1]["windows"] = {"5h": 95, "7d": 95}
        res_tie = route(m_node, cfg_rat, snap_rat, self.NOW, inflight_by_lane={"lane-a": 1, "lane-z": 2})
        self.assertEqual(res_tie["lane_id"], "lane-a")  # full tie -> lane-a < lane-z

        # 7. No fixed 40% quota floor: low-quota lane (15% and 35%) stays eligible for S/M work and for reviews.
        low_cfg, low_snap = self._base_env(
            ratings=[
                {"id": "impl-grok", "source": "catalog/model-info.json#grok-4.7/high", "task_type": "implement", "agent": "grok", "family": "xai", "group": "xai", "model": "grok-4.7", "effort": "high", "priority": 0},
                {"id": "impl-codex", "source": "catalog/model-info.json#gpt-6.2-sol/high", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-6.2-sol", "effort": "high", "priority": 0},
                {"id": "rev-grok", "source": "catalog/model-info.json#grok-4.7/high", "task_type": "review", "agent": "grok", "family": "xai", "group": "xai", "model": "grok-4.7", "effort": "high", "priority": 0},
            ],
            lanes=[
                route_lane("grok-local", agent="grok", account_lane="grok", placement="local", priority=0, key="direct"),
                route_lane("codex-local", agent="codex", account_lane="codex", placement="local", priority=0, key="direct"),
            ],
            accounts=[
                account_row("acct-grok", lane="grok", family="xai", group="xai", windows={"5h": 15, "7d": 15}, cooldown_until=None, reset_at=None),
                account_row("acct-codex", lane="codex", family="openai", group="openai", windows={"5h": 35, "7d": 35}, cooldown_until=None, reset_at=None),
            ],
        )
        # S work with 15% grok (only S lane) and 35% codex: 35% >= 20% beats 15%, and when codex is exhausted 15% grok routes cleanly!
        self.assertEqual(route(self._impl_node(risk="medium", est_lines=150), low_cfg, low_snap, self.NOW)["lane_id"], "codex-local")
        low_snap["accounts"][1]["state"] = "exhausted"
        low_snap["accounts"][1]["windows"] = {"5h": 0, "7d": 0}
        self.assertEqual(route(self._impl_node(risk="small", est_lines=40), low_cfg, low_snap, self.NOW)["lane_id"], "grok-local")
        rev_node = {
            "id": "rev-low", "type": "review", "risk": "normal", "repo": "example/repo",
            "stage": "review", "data": node_data(), "writer": verified_writer("openai"),
        }
        self.assertEqual(route(rev_node, low_cfg, low_snap, self.NOW)["lane_id"], "grok-local")

    def test_writer_family_stickiness_exclusions_raised_tier_and_monotonicity(self):
        config, snapshot = self._base_env()

        # 1. Node exclusion list excludes xai as writer -> falls back from grok (S) to codex (M).
        node_excl = self._impl_node(excluded_writer_families=["xai"])
        res_excl = route(node_excl, config, snapshot, self.NOW)
        self.assertEqual((res_excl["agent"], res_excl["family"]), ("codex", "openai"))
        self.assertIn({"cand": "grok-local/grok-4.7", "reason": "excluded_writer_family"}, res_excl["excluded"])

        # Excluding all writer families blocks with excluded_writer_family reasons.
        node_all_excl = self._impl_node(excluded_writer_families=["xai", "openai", "google"])
        res_all_excl = route(node_all_excl, config, snapshot, self.NOW)
        self.assertEqual(res_all_excl["reason"], "no_legal_candidate")
        self.assertEqual(
            {row["reason"] for row in res_all_excl["excluded"]},
            {"excluded_writer_family"},
        )

        # 2. Raised min_tier on an S node escalates from S -> M or L; min_tier="S" never relaxes an M/L node.
        res_raise_m = route(self._impl_node(min_tier="M"), config, snapshot, self.NOW)
        self.assertEqual((res_raise_m["agent"], res_raise_m["model"]), ("codex", "gpt-6.2-sol"))
        self.assertIn({"cand": "grok-local/grok-4.7", "reason": "below_min_tier"}, res_raise_m["excluded"])

        res_raise_l = route(self._impl_node(min_tier="L"), config, snapshot, self.NOW)
        self.assertEqual((res_raise_l["agent"], res_raise_l["model"]), ("agy", "gemini-4-neon"))
        self.assertIn({"cand": "codex-local/gpt-6.2-sol", "reason": "below_min_tier"}, res_raise_l["excluded"])

        # Attempting to relax an L node (est_lines=400) with min_tier="S" stays L!
        res_no_relax = route(self._impl_node(est_lines=400, min_tier="S"), config, snapshot, self.NOW)
        self.assertEqual((res_no_relax["agent"], res_no_relax["model"]), ("agy", "gemini-4-neon"))
        self.assertIn({"cand": "grok-local/grok-4.7", "reason": "below_min_tier"}, res_no_relax["excluded"])
        self.assertIn({"cand": "codex-local/gpt-6.2-sol", "reason": "below_min_tier"}, res_no_relax["excluded"])

        # 3. Monotonicity across updates within the same spec_revision via update_writer_stickiness and route().
        s0 = update_writer_stickiness(None, spec_revision="rev-1", block_family="xai", substantive_block=False)
        self.assertEqual(s0, {"spec_revision": "rev-1", "excluded_writer_families": []})

        s1 = update_writer_stickiness(s0, spec_revision="rev-1", block_family="xai", substantive_block=True, raised_min_tier="M")
        self.assertEqual(s1, {"spec_revision": "rev-1", "excluded_writer_families": ["xai"], "min_tier": "M"})

        # Trying to relax exclusions to [] or lower min_tier to "S" in same rev-1 MUST keep xai excluded and tier >= M.
        s2 = update_writer_stickiness(s1, spec_revision="rev-1", excluded_writer_families=[], raised_min_tier="S")
        self.assertEqual(s2, {"spec_revision": "rev-1", "excluded_writer_families": ["xai"], "min_tier": "M"})

        # Accumulating another substantive block and raising tier to L is monotone.
        s3 = update_writer_stickiness(s2, spec_revision="rev-1", block_family="openai", substantive_block=True, raised_min_tier="L")
        self.assertEqual(s3, {"spec_revision": "rev-1", "excluded_writer_families": ["openai", "xai"], "min_tier": "L"})

        # Passing a node in rev-1 that tries to relax to excluded=[] and min_tier="S" still enforces prior stickiness s3.
        relaxed_attempt = self._impl_node(
            spec_revision="rev-1", excluded_writer_families=[], min_tier="S", prior_writer_stickiness=s3,
        )
        res_mono = route(relaxed_attempt, config, snapshot, self.NOW)
        self.assertEqual((res_mono["agent"], res_mono["family"]), ("agy", "google"))
        self.assertIn({"cand": "grok-local/grok-4.7", "reason": "excluded_writer_family"}, res_mono["excluded"])
        self.assertIn({"cand": "codex-local/gpt-6.2-sol", "reason": "excluded_writer_family"}, res_mono["excluded"])

        # New spec_revision rev-2 clears rev-1 stickiness.
        s_new_rev = update_writer_stickiness(s3, spec_revision="rev-2")
        self.assertEqual(s_new_rev, {"spec_revision": "rev-2", "excluded_writer_families": []})
        fresh_rev_node = self._impl_node(spec_revision="rev-2", prior_writer_stickiness=s3)
        res_rev2 = route(fresh_rev_node, config, snapshot, self.NOW)
        self.assertEqual((res_rev2["agent"], res_rev2["family"]), ("grok", "xai"))

        # Invalid stickiness fields fail closed.
        self.assertEqual(route(self._impl_node(excluded_writer_families=["bogus"]), config, snapshot, self.NOW)["reason"], "invalid_excluded_writer_families")
        self.assertEqual(route(self._impl_node(min_tier="XL"), config, snapshot, self.NOW)["reason"], "invalid_min_tier")
        self.assertEqual(route(self._impl_node(writer_stickiness={"bad": 1}), config, snapshot, self.NOW)["reason"], "invalid_writer_stickiness")

    def test_bidirectional_codex_and_grok_implement_and_cross_family_review(self):
        ratings = [
            {"id": "impl-grok", "source": "catalog/model-info.json#grok-4.7/high", "task_type": "implement", "agent": "grok", "family": "xai", "group": "xai", "model": "grok-4.7", "effort": "high", "priority": 1},
            {"id": "impl-codex", "source": "catalog/model-info.json#gpt-6.3-astra/xhigh", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-6.3-astra", "effort": "xhigh", "priority": 0},
            {"id": "rev-codex", "source": "catalog/model-info.json#gpt-6.2-sol/high", "task_type": "review", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-6.2-sol", "effort": "high", "priority": 0},
            {"id": "rev-grok", "source": "catalog/model-info.json#grok-4.7/high", "task_type": "review", "agent": "grok", "family": "xai", "group": "xai", "model": "grok-4.7", "effort": "high", "priority": 1},
        ]
        lanes = [
            route_lane("codex-local", agent="codex", account_lane="codex", placement="local", priority=1, key="direct"),
            route_lane("grok-local", agent="grok", account_lane="grok", placement="local", priority=1, key="direct"),
        ]
        accounts = [
            account_row("acct-codex", lane="codex", family="openai", group="openai", windows={"5h": 15, "7d": 15}, cooldown_until=None, reset_at=None),
            account_row("acct-grok", lane="grok", family="xai", group="xai", windows={"5h": 15, "7d": 15}, cooldown_until=None, reset_at=None),
        ]
        config, snapshot = self._base_env(
            ratings=ratings, lanes=lanes, accounts=accounts,
            group_members={"openai": ["acct-codex"], "xai": ["acct-grok"]},
        )

        # Direction 1: Codex implements L task -> Grok reviews (even with 15% low quota).
        impl_l = route(self._impl_node(risk="high", est_lines=400), config, snapshot, self.NOW)
        self.assertEqual((impl_l["agent"], impl_l["family"], impl_l["model"]), ("codex", "openai", "gpt-6.3-astra"))

        rev_of_codex = {
            "id": "rev-after-codex", "type": "review", "risk": "normal", "repo": "example/repo",
            "stage": "review", "data": node_data(), "writer": verified_writer("openai"),
        }
        rev_res_1 = route(rev_of_codex, config, snapshot, self.NOW)
        self.assertEqual((rev_res_1["agent"], rev_res_1["family"], rev_res_1["model"]), ("grok", "xai", "grok-4.7"))
        self.assertIn({"cand": "codex-local/gpt-6.2-sol", "reason": "writer_family"}, rev_res_1["excluded"])

        # Direction 2: Grok implements S task -> Codex reviews (even with 15% low quota).
        impl_s = route(self._impl_node(risk="small", est_lines=40), config, snapshot, self.NOW)
        self.assertEqual((impl_s["agent"], impl_s["family"], impl_s["model"]), ("grok", "xai", "grok-4.7"))

        rev_of_grok = {
            "id": "rev-after-grok", "type": "review", "risk": "normal", "repo": "example/repo",
            "stage": "review", "data": node_data(), "writer": verified_writer("xai"),
        }
        rev_res_2 = route(rev_of_grok, config, snapshot, self.NOW)
        self.assertEqual((rev_res_2["agent"], rev_res_2["family"], rev_res_2["model"]), ("codex", "openai", "gpt-6.2-sol"))
        self.assertIn({"cand": "grok-local/grok-4.7", "reason": "writer_family"}, rev_res_2["excluded"])

        # Same-family review is rejected in both directions when only writer's own family is available.
        cfg_codex_only = dict(config, lanes=dict(config["lanes"], lanes=[lanes[0]]))
        blocked_self_codex = route(rev_of_codex, cfg_codex_only, snapshot, self.NOW)
        self.assertEqual(blocked_self_codex["reason"], "no_legal_candidate")
        self.assertIn({"cand": "codex-local/gpt-6.2-sol", "reason": "writer_family"}, blocked_self_codex["excluded"])

        cfg_grok_only = dict(config, lanes=dict(config["lanes"], lanes=[lanes[1]]))
        blocked_self_grok = route(rev_of_grok, cfg_grok_only, snapshot, self.NOW)
        self.assertEqual(blocked_self_grok["reason"], "no_legal_candidate")
        self.assertIn({"cand": "grok-local/grok-4.7", "reason": "writer_family"}, blocked_self_grok["excluded"])

        # High-risk dual review of a google-written change pairs codex + grok as two distinct non-writer families.
        rev_high = {
            "id": "rev-dual-codex-grok", "type": "review", "risk": "high", "repo": "example/repo",
            "stage": "review", "data": node_data(), "writer": verified_writer("google"),
        }
        dual_res = route(rev_high, config, snapshot, self.NOW)
        self.assertEqual(
            {dual_res["family"], dual_res["second_reviewer"]["family"]},
            {"openai", "xai"},
        )
        self.assertEqual(
            {dual_res["agent"], dual_res["second_reviewer"]["agent"]},
            {"codex", "grok"},
        )

    def test_unreadable_or_invalid_catalog_fails_closed(self):
        import os
        import tempfile
        from unittest.mock import patch
        from workro import route as route_mod

        config, snapshot = self._base_env()
        # Keep only S (grok-4.7) and M (gpt-6.2-sol) ratings; with valid catalog both are below_min_tier for L.
        config["routing"]["ratings"] = [
            r for r in config["routing"]["ratings"] if r["model"] in ("grok-4.7", "gpt-6.2-sol")
        ]
        l_node = self._impl_node(risk="high", est_lines=400)

        # Positive control: with real catalog, both S and M are excluded below_min_tier.
        res_ok = route(l_node, config, snapshot, self.NOW)
        self.assertIsNone(res_ok["placement"], res_ok)
        self.assertEqual(res_ok["reason"], "no_legal_candidate")
        self.assertIn({"cand": "grok-local/grok-4.7", "reason": "below_min_tier"}, res_ok["excluded"])
        self.assertIn({"cand": "codex-local/gpt-6.2-sol", "reason": "below_min_tier"}, res_ok["excluded"])

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(os.path.realpath(tmpdir))
            missing = tmp / "missing.json"
            bad_json = tmp / "corrupt.json"
            bad_json.write_text("{not valid json", encoding="utf-8")
            empty_list = tmp / "empty.json"
            empty_list.write_text("[]", encoding="utf-8")
            bad_entry = tmp / "bad-entry.json"
            bad_entry.write_text(json.dumps([{"model": ""}]), encoding="utf-8")
            duplicate_effort = tmp / "duplicate-effort.json"
            catalog_row = {"model": "gpt-6.2-sol", "effort": "high", "tier": "M"}
            duplicate_effort.write_text(json.dumps([catalog_row, dict(catalog_row, tier="L")]), encoding="utf-8")
            good_target = tmp / "good.json"
            good_target.write_text(
                json.dumps([{"model": "grok-4.7", "effort": "high", "best_for": [], "avoid_for": ["implement"]}]),
                encoding="utf-8",
            )
            symlink_cat = tmp / "link.json"
            os.symlink(good_target, symlink_cat)

            for label, bad_path in (
                ("missing", missing),
                ("corrupt_json", bad_json),
                ("empty_list", empty_list),
                ("bad_entry", bad_entry),
                ("duplicate_effort", duplicate_effort),
                ("symlink", symlink_cat),
            ):
                with self.subTest(case=label):
                    route_mod._CATALOG_TIER_CACHE.clear()
                    with patch.object(route_mod, "default_catalog_path", return_value=bad_path):
                        res = route(l_node, config, snapshot, self.NOW)
                    self.assertIsNone(res["placement"], res)
                    self.assertEqual(res["reason"], "invalid_routing_config", res)

    def test_unknown_model_tier_fails_closed_above_s(self):
        # Catalog present, NO routing.model_tiers key; rating uses a model absent from the catalog.
        ratings = [
            {
                "id": "impl-grok", "source": "catalog/model-info.json#grok-4.7/high",
                "task_type": "implement", "agent": "grok", "family": "xai", "group": "xai",
                "model": "grok-4.7", "effort": "high", "priority": 2,
            },
            {
                "id": "impl-unlisted", "source": "owner line",
                "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai",
                "model": "gpt-unlisted-9.9", "effort": "high", "priority": 0,
            },
            {
                "id": "impl-agy", "source": "catalog/model-info.json#gemini-4-neon/high",
                "task_type": "implement", "agent": "agy", "family": "google", "group": "google",
                "model": "gemini-4-neon", "effort": "high", "priority": 1,
            },
        ]
        config, snapshot = self._base_env(ratings=ratings)
        self.assertNotIn("model_tiers", config["routing"])

        # Class L node: unlisted model MUST NOT be selected; both grok-4.7 and unlisted model excluded below_min_tier.
        res_l = route(self._impl_node(risk="high", est_lines=400), config, snapshot, self.NOW)
        self.assertEqual((res_l["agent"], res_l["model"]), ("agy", "gemini-4-neon"), res_l)
        self.assertIn({"cand": "grok-local/grok-4.7", "reason": "below_min_tier"}, res_l["excluded"])
        self.assertIn({"cand": "codex-local/gpt-unlisted-9.9", "reason": "below_min_tier"}, res_l["excluded"])

        # Class M node: unlisted model also fails closed below_min_tier (minimum above S).
        res_m = route(self._impl_node(risk="medium", est_lines=150), config, snapshot, self.NOW)
        self.assertEqual((res_m["agent"], res_m["model"]), ("agy", "gemini-4-neon"), res_m)
        self.assertIn({"cand": "grok-local/grok-4.7", "reason": "below_min_tier"}, res_m["excluded"])
        self.assertIn({"cand": "codex-local/gpt-unlisted-9.9", "reason": "below_min_tier"}, res_m["excluded"])

        # Without any L-tier fallback, class L blocks with no_legal_candidate and records both below_min_tier.
        cfg_no_l = dict(config, routing=dict(config["routing"], ratings=ratings[:2]))
        res_blocked = route(self._impl_node(risk="high", est_lines=400), cfg_no_l, snapshot, self.NOW)
        self.assertIsNone(res_blocked["placement"], res_blocked)
        self.assertEqual(res_blocked["reason"], "no_legal_candidate", res_blocked)
        self.assertIn({"cand": "grok-local/grok-4.7", "reason": "below_min_tier"}, res_blocked["excluded"])
        self.assertIn({"cand": "codex-local/gpt-unlisted-9.9", "reason": "below_min_tier"}, res_blocked["excluded"])

    def test_rating_tier_may_only_lower_never_raise_catalog_tier(self):
        # Attempting to raise grok-4.7 (catalog S) via rating.tier=L or gpt-6.2-sol (catalog M) via model_tier=L must fail.
        ratings_raise = [
            {
                "id": "impl-grok-forged", "source": "catalog/model-info.json#grok-4.7/high",
                "task_type": "implement", "agent": "grok", "family": "xai", "group": "xai",
                "model": "grok-4.7", "effort": "high", "priority": 0, "tier": "L",
            },
            {
                "id": "impl-sol-forged", "source": "catalog/model-info.json#gpt-6.2-sol/high",
                "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai",
                "model": "gpt-6.2-sol", "effort": "high", "priority": 0, "model_tier": "L",
            },
        ]
        config, snapshot = self._base_env(ratings=ratings_raise)
        l_node = self._impl_node(risk="high", est_lines=400)
        res_blocked = route(l_node, config, snapshot, self.NOW)
        self.assertIsNone(res_blocked["placement"], res_blocked)
        self.assertEqual(res_blocked["reason"], "no_legal_candidate", res_blocked)
        self.assertIn({"cand": "grok-local/grok-4.7", "reason": "below_min_tier"}, res_blocked["excluded"])
        self.assertIn({"cand": "codex-local/gpt-6.2-sol", "reason": "below_min_tier"}, res_blocked["excluded"])

        # Same for model_tier_from_catalog helper.
        self.assertEqual(model_tier_from_catalog("grok-4.7", rating={"tier": "L"}), "S")
        self.assertEqual(model_tier_from_catalog("gpt-6.2-sol", rating={"effort": "high", "model_tier": "L"}), "M")
        self.assertEqual(model_tier_from_catalog("gemini-4-neon", rating={"tier": "M"}), "M")
        self.assertEqual(model_tier_from_catalog("gemini-4-neon", rating={"tier": "L", "model_tier": "S"}), "S")
        self.assertIsNone(model_tier_from_catalog("gpt-unlisted-9.9", rating={"tier": "L"}))

        # Unlisted model claiming rating.tier=L also cannot satisfy a class L node.
        ratings_unlisted_forged = [
            {
                "id": "impl-unlisted-forged", "source": "owner line",
                "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai",
                "model": "gpt-unlisted-9.9", "effort": "high", "priority": 0, "tier": "L",
            },
        ]
        cfg_uf, snap_uf = self._base_env(ratings=ratings_unlisted_forged)
        res_uf = route(l_node, cfg_uf, snap_uf, self.NOW)
        self.assertIsNone(res_uf["placement"], res_uf)
        self.assertEqual(res_uf["reason"], "no_legal_candidate", res_uf)
        self.assertIn({"cand": "codex-local/gpt-unlisted-9.9", "reason": "below_min_tier"}, res_uf["excluded"])

        # Positive control: rating MAY lower a catalog L model (gemini-4-neon) down to M or S.
        ratings_lower = [
            {
                "id": "impl-agy-capped-m", "source": "catalog/model-info.json#gemini-4-neon/high",
                "task_type": "implement", "agent": "agy", "family": "google", "group": "google",
                "model": "gemini-4-neon", "effort": "high", "priority": 0, "tier": "M",
            },
        ]
        cfg_low, snap_low = self._base_env(ratings=ratings_lower)
        res_low_l = route(l_node, cfg_low, snap_low, self.NOW)
        self.assertIsNone(res_low_l["placement"], res_low_l)
        self.assertIn({"cand": "agy-local/gemini-4-neon", "reason": "below_min_tier"}, res_low_l["excluded"])
        res_low_m = route(self._impl_node(risk="medium", est_lines=150), cfg_low, snap_low, self.NOW)
        self.assertEqual((res_low_m["agent"], res_low_m["model"]), ("agy", "gemini-4-neon"), res_low_m)

        # When both tier and model_tier are present on a rating, the stricter (lower) one wins.
        ratings_both = [
            {
                "id": "impl-agy-both", "source": "catalog/model-info.json#gemini-4-neon/high",
                "task_type": "implement", "agent": "agy", "family": "google", "group": "google",
                "model": "gemini-4-neon", "effort": "high", "priority": 0, "tier": "S", "model_tier": "L",
            },
        ]
        cfg_both, snap_both = self._base_env(ratings=ratings_both)
        res_both_m = route(self._impl_node(risk="medium", est_lines=150), cfg_both, snap_both, self.NOW)
        self.assertIsNone(res_both_m["placement"], res_both_m)
        self.assertIn({"cand": "agy-local/gemini-4-neon", "reason": "below_min_tier"}, res_both_m["excluded"])








class LiveReviewLaneRedundancyTests(unittest.TestCase):
    """w4live: grok-remote must not be the only live review lane; agy-cloud (google) also reviews."""

    NOW = "2026-12-09T17:49:36+00:00"

    def _env(self, writer_family, *, risk="normal", codex_low_headroom=True):
        remote = dict(entry="orca orchestration worker-start", submit_point="dispatch accepted", probe="fixture probe", priority=2)
        extra = [
            route_lane("grok-remote", agent="grok", account_lane="grok", placement="remote-a", account_ref="acct-b1", **remote),
            route_lane("codex-remote", agent="codex", account_lane="codex", placement="remote-a", account_ref="acct-a1", **remote),
        ]
        node, config, snapshot = review_delivery_env(
            now=self.NOW, writer_family=writer_family, risk=risk,
            include_local_review_lanes=False, extra_non_local_lanes=extra,
        )
        config["lanes"]["lanes"][0]["account_ref"] = "acct-c1"
        config["orca_remote"] = orca_remote(agents=["codex", "grok"])
        snapshot["capacity_fresh"] = True
        if codex_low_headroom:
            for acct in snapshot["accounts"]:
                if acct["lane"] == "codex":
                    acct["windows"] = {"5h": 80, "7d": 3}
                    acct["capacity_unavailable"] = "low_headroom"
        return node, config, snapshot

    def test_agy_cloud_reviews_when_codex_is_below_its_weekly_threshold(self):
        for writer in ("anthropic", "xai"):
            with self.subTest(writer=writer):
                res = route(*self._env(writer), self.NOW)
                self.assertEqual((res["lane_id"], res["placement"], res["family"]), ("agy-cloud", "agy_cloud", "google"), res)
                self.assertNotEqual(res["family"], writer)
                self.assertIn({"cand": "codex-remote/gpt-5.4", "reason": "lane_unavailable:codex-remote:low_headroom"}, res["excluded"])
                # The existing subscription account; no paid route is involved.
                self.assertEqual(res["account"], "acct-c1")

    def test_reviewer_family_never_matches_writer_family(self):
        res = route(*self._env("google"), self.NOW)
        self.assertEqual((res["lane_id"], res["family"]), ("grok-remote", "xai"), res)
        self.assertIn({"cand": "agy-cloud/gemini-2.5-pro", "reason": "writer_family"}, res["excluded"])
        res = route(*self._env("openai", codex_low_headroom=False), self.NOW)
        self.assertEqual(res["lane_id"], "agy-cloud", res)
        self.assertIn({"cand": "codex-remote/gpt-5.4", "reason": "writer_family"}, res["excluded"])

    def test_high_risk_review_pairs_agy_cloud_with_grok_remote(self):
        res = route(*self._env("anthropic", risk="high"), self.NOW)
        families = {res["family"], res["second_reviewer"]["family"]}
        self.assertEqual(families, {"google", "xai"}, res)
        self.assertEqual({res["lane_id"], res["second_reviewer"]["lane_id"]}, {"agy-cloud", "grok-remote"})


class TrustedOAuthCodexLaneTests(unittest.TestCase):
    NOW = "2026-12-09T12:00:00Z"
    SHARED_LAUNCH = "acme-gw/codex/gpt-6.2-sol"

    def _coexist_env(self, *, accounts, lanes, key_allow=None, paid_accounts=None, group_members=None):
        from tests._helpers_route import build_env, make_node

        shared_rating = route_rating(
            "implement-codex",
            task_type="implement",
            agent="codex",
            family="openai",
            group="openai",
            model="gpt-6.2-sol",
            effort="high",
            priority=0,
            source="catalog/model-info.json#gpt-6.2-sol/high",
        )
        shared_rating["launch_model"] = self.SHARED_LAUNCH
        config, snapshot = build_env(
            [shared_rating],
            lanes,
            accounts,
            groups={"openai": ["openai"], "anthropic": ["anthropic"]},
            group_members=group_members if group_members is not None else {"openai": ["acct-gw1", "acct-oa1"]},
            paid_accounts=paid_accounts if paid_accounts is not None else {"openai": ["acct-p1"]},
            key_allow=[] if key_allow is None else key_allow,
            taken_at=self.NOW,
        )
        config["orca_remote"] = orca_remote(agents=["codex"])
        node = dict(make_node(task_type="implement", stage="work", risk="normal"),
                    owned_files=["src/app.py"], est_lines=100)
        return node, config, snapshot

    def test_trusted_local_oauth_coexists_with_gateway_remote_on_one_rating(self):
        lanes = [
            route_lane("codex-oauth-local", agent="codex", account_lane="codex", placement="local", priority=0, key="oauth"),
            route_lane("codex-remote", agent="codex", account_lane="codex", placement="remote-a", priority=1, key="gateway"),
        ]
        accounts = [
            account_row("acct-oa1", lane="codex", family="openai", group="openai", paid=False,
                        state="enough", windows={"5h": 80, "7d": 70}, account_source="orca_oauth"),
            account_row("acct-gw1", lane="codex", family="openai", group="openai", paid=False,
                        state="enough", windows={"5h": 80, "7d": 70}),
        ]
        key_allow = [{"key": "gateway", "account": "acct-gw1", "model": "gpt-6.2-sol", "allowed": True}]
        node, config, snapshot = self._coexist_env(accounts=accounts, lanes=lanes, key_allow=key_allow)

        # Force local-only so trusted local OAuth wins: skips key_allow and omits launch_model.
        local_node = dict(node, data=dict(node["data"], task_local_only=True))
        res_local = route(local_node, config, snapshot, self.NOW)
        self.assertEqual((res_local["lane_id"], res_local["account"], res_local["model"]),
                         ("codex-oauth-local", "acct-oa1", "gpt-6.2-sol"), res_local)
        self.assertIs(res_local["paid"], False)
        self.assertNotIn("launch_model", res_local)

        # Remote placement picks codex-remote (key=gateway) and keeps the 3-segment launch_model unchanged.
        res_remote = route(node, config, snapshot, self.NOW, placement_constraint="host:remote-a")
        self.assertEqual((res_remote["lane_id"], res_remote["account"], res_remote["launch_model"]),
                         ("codex-remote", "acct-gw1", self.SHARED_LAUNCH), res_remote)

    def test_invalid_oauth_lanes_and_accounts_excluded_with_oauth_lane_forbids_paid(self):
        from unittest.mock import patch
        from tests._helpers_route import build_env, make_node

        # 1. Wrong agent (claude + key=oauth) excluded at lane level before account_reading_missing.
        claude_rating = route_rating(
            "implement-claude", task_type="implement", agent="claude", family="anthropic",
            group="anthropic", model="claude-fable-5-2", effort="high", priority=0,
            source="catalog/model-info.json#claude-fable-5-2/high",
        )
        cfg_agent, snap_agent = build_env(
            [claude_rating],
            [route_lane("claude-oauth-local", agent="claude", account_lane="claude", placement="local", key="oauth")],
            [],
            groups={"anthropic": ["anthropic"]},
            taken_at=self.NOW,
        )
        res_agent = route(make_node(task_type="implement", stage="work"), cfg_agent, snap_agent, self.NOW)
        self.assertIsNone(res_agent["placement"])
        self.assertIn({"cand": "claude-oauth-local/claude-fable-5-2", "reason": "oauth_lane_forbids_paid"},
                      res_agent["excluded"])
        self.assertFalse(any(e["reason"] == "account_reading_missing" for e in res_agent["excluded"]))

        # 2. Wrong placement (codex + remote-a + key=oauth) excluded at lane level before account_reading_missing.
        node_pl, cfg_pl, snap_pl = self._coexist_env(
            accounts=[],
            lanes=[route_lane("codex-oauth-remote", agent="codex", account_lane="codex", placement="remote-a", key="oauth")],
        )
        res_pl = route(node_pl, cfg_pl, snap_pl, self.NOW)
        self.assertIsNone(res_pl["placement"])
        self.assertIn({"cand": "codex-oauth-remote/gpt-6.2-sol", "reason": "oauth_lane_forbids_paid"},
                      res_pl["excluded"])

        # 3. Trusted OAuth lane rejects paid=True and paid=None before key_not_allowed and may_choose_paid.
        trusted_lane = [route_lane("codex-oauth-local", agent="codex", account_lane="codex", placement="local", key="oauth")]
        for paid_val, windows in ((True, {"balance": 50}), (None, {"5h": 80, "7d": 70})):
            with self.subTest(paid=paid_val):
                acct = account_row("acct-bad", lane="codex", family="openai", group="openai",
                                   paid=paid_val, state="enough", windows=windows, account_source="orca_oauth")
                node_acc, cfg_acc, snap_acc = self._coexist_env(
                    accounts=[acct], lanes=trusted_lane, paid_accounts={"openai": ["acct-bad"]},
                    group_members={"openai": ["acct-sub1"]},
                )
                with patch("workro.route.may_choose_paid", side_effect=AssertionError("must not call may_choose_paid")):
                    res_acc = route(node_acc, cfg_acc, snap_acc, self.NOW)
                self.assertIsNone(res_acc["placement"], res_acc)
                self.assertIn({"cand": "codex-oauth-local/gpt-6.2-sol/acct-bad", "reason": "oauth_lane_forbids_paid"},
                              res_acc["excluded"])
                self.assertFalse(any(e["reason"] in ("key_not_allowed", "key_allows_only_exhausted")
                                     for e in res_acc["excluded"]))

    def test_account_source_isolation_both_directions(self):
        oauth_lane = route_lane("codex-oauth-local", agent="codex", account_lane="codex", placement="local", priority=0, key="oauth")
        gw_lane = route_lane("codex-remote", agent="codex", account_lane="codex", placement="remote-a", priority=1, key="gateway")

        # Direction 1: gateway codex lane with its own account exhausted and a probed OAuth account enough
        # MUST NOT pick the probed OAuth account.
        accounts_d1 = [
            account_row("acct-gw1", lane="codex", family="openai", group="openai", paid=False,
                        state="exhausted", windows={"5h": 0, "7d": 0}),
            account_row("acct-oa1", lane="codex", family="openai", group="openai", paid=False,
                        state="enough", windows={"5h": 90, "7d": 90}, account_source="orca_oauth"),
        ]
        key_allow_d1 = [
            {"key": "gateway", "account": "acct-gw1", "model": "gpt-6.2-sol", "allowed": True},
            {"key": "gateway", "account": "acct-oa1", "model": "gpt-6.2-sol", "allowed": True},
        ]
        node_d1, cfg_d1, snap_d1 = self._coexist_env(accounts=accounts_d1, lanes=[gw_lane], key_allow=key_allow_d1)
        res_d1 = route(node_d1, cfg_d1, snap_d1, self.NOW)
        self.assertIsNone(res_d1["placement"], res_d1)
        self.assertIn({"cand": "codex-remote/gpt-6.2-sol/acct-oa1", "reason": "oauth_account_source_mismatch"},
                      res_d1["excluded"])

        # An exhausted probed OAuth account alone on a gateway lane must NOT trip key_allows_only_exhausted.
        accounts_d1_exh = [
            account_row("acct-oa1", lane="codex", family="openai", group="openai", paid=False,
                        state="exhausted", windows={"5h": 0, "7d": 0}, account_source="orca_oauth"),
        ]
        node_d1e, cfg_d1e, snap_d1e = self._coexist_env(accounts=accounts_d1_exh, lanes=[gw_lane], key_allow=key_allow_d1)
        res_d1e = route(node_d1e, cfg_d1e, snap_d1e, self.NOW)
        self.assertIn({"cand": "codex-remote/gpt-6.2-sol/acct-oa1", "reason": "oauth_account_source_mismatch"},
                      res_d1e["excluded"])
        self.assertFalse(any(e["reason"] == "key_allows_only_exhausted" for e in res_d1e["excluded"]), res_d1e["excluded"])

        # Direction 2: trusted local OAuth lane with its probed account exhausted and a gateway account enough
        # MUST NOT pick the gateway account and MUST NOT trip key_allows_only_exhausted.
        accounts_d2 = [
            account_row("acct-gw1", lane="codex", family="openai", group="openai", paid=False,
                        state="enough", windows={"5h": 90, "7d": 90}),
            account_row("acct-oa1", lane="codex", family="openai", group="openai", paid=False,
                        state="exhausted", windows={"5h": 0, "7d": 0}, account_source="orca_oauth"),
        ]
        node_d2, cfg_d2, snap_d2 = self._coexist_env(accounts=accounts_d2, lanes=[oauth_lane], key_allow=[])
        res_d2 = route(node_d2, cfg_d2, snap_d2, self.NOW)
        self.assertIsNone(res_d2["placement"], res_d2)
        self.assertIn({"cand": "codex-oauth-local/gpt-6.2-sol/acct-gw1", "reason": "oauth_account_source_mismatch"},
                      res_d2["excluded"])
        self.assertIn({"cand": "codex-oauth-local/gpt-6.2-sol/acct-oa1", "reason": "capacity_exhausted"},
                      res_d2["excluded"])
        self.assertFalse(any(e["reason"] == "key_allows_only_exhausted" for e in res_d2["excluded"]), res_d2["excluded"])
