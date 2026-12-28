"""Shared negative table and deterministic field corruption properties for routing gates."""

import copy
import inspect
import json
from pathlib import Path
import unittest

from tests import config_test_dir

from workro.policy import load_repo_policy, local_only, policy_digest
from workro.route import (may_choose_paid as paid_gate, may_egress as egress_gate, route,
                          parse_accounts, parse_paid_register, parse_windows_spec, _trusted_group_members,
                          parse_node_egress, parse_repo_policy, parse_stage_register,
                          )




def may_egress(node, policy, lanes):
    return egress_gate(parse_node_egress(node, lanes), parse_repo_policy(policy),
                       parse_stage_register(lanes))


def may_choose_paid(account, accounts, routing, group, fresh):
    readings = parse_accounts(accounts, routing, fixture("R1")["config"]["lanes"]) if fresh is True else None
    target = next((item for item in readings or () if isinstance(account, dict)
                   and item.account == account.get("account")), None)
    if not isinstance(account, dict) or target is None or account not in accounts:
        return False
    groups = routing.get("groups") if isinstance(routing, dict) else None
    return paid_gate(target, readings, _trusted_group_members(routing, group),
                     parse_paid_register(routing), parse_windows_spec(routing), groups)


from tests.replay_helpers import load_replay_fixture as fixture




def egress_inputs():
    x = fixture("S2")
    return [x["nodes"]["non_phi_review"], x["config"]["repo_policy"], x["config"]["lanes"]]


def paid_inputs():
    x = fixture("R1")
    accounts = x["snapshot"]["accounts"]
    for account in accounts:
        if account["group"] == "openai" and account["paid"] is False:
            account["state"] = "exhausted"
    paid = next(a for a in accounts if a["paid"] is True)
    return [copy.deepcopy(paid), accounts, x["config"]["routing"], "openai", True]


class GateTest(unittest.TestCase):



    def test_egress_rejects_raw_inputs(self):
        self.assertFalse(egress_gate(*egress_inputs()))




class StrictSchemaValidatorTests(unittest.TestCase):
    def test_recursive_schema(self):
        from workro.schema import validate
        text = {"type": "str"}
        schema = {"type": "dict", "keys": {"version": {"type": "int", "min": 1},
                  "names": {"type": "list", "item": text, "unique": True, "min": 1}},
                  "optional": {"enabled": {"type": "bool"}}}
        self.assertTrue(validate({"version": 1, "names": ["a"]}, schema))
        for value in ({"version": True, "names": ["a"]}, {"version": 1, "names": ["a", "a"]},
                      {"version": 1, "names": [" a "]}, {"version": 1, "names": ["a"], "extra": 1}):
            with self.subTest(value=value):
                self.assertFalse(validate(value, schema))

    def test_strict_register_and_policy_rows(self):
        _, _, routing, _, _ = paid_inputs()
        for bad in ({"openai": ["acct-a1"], " padded ": ["x"]},
                    {"openai": ["acct-a1"], "": ["x"]},
                    {"openai": {"accounts": ["acct-a1"], "extra": "x"}}):
            altered = copy.deepcopy(routing)
            altered["group_members"] = bad
            self.assertIsNone(_trusted_group_members(altered, "openai"))
        for spec in ({"required": ["5h"], "optional": [], "extra": "x"},
                     {"required": [], "optional": []},
                     {"required": ["5h", "5h"], "optional": []}):
            altered = copy.deepcopy(routing)
            altered["account_windows"] = {"subscription": spec, "paid": {"required": [], "optional": ["5h"]}}
            self.assertIsNone(parse_windows_spec(altered))
        node, policy, lanes = egress_inputs()
        for change in (lambda p: p.update(version="1"), lambda p: p["repos"].update({"example/repo": "bad"})):
            altered = copy.deepcopy(policy)
            change(altered)
            altered["sha256"] = policy_digest(altered)
            self.assertFalse(may_egress(node, altered, lanes))


    def test_config_loaders_reject_duplicate_keys(self):
        from workro.policy import load_json_config
        from workro.readings import load_limits, load_readings_map
        with config_test_dir() as directory:
            path = Path(directory) / "duplicate.json"
            path.write_text('{"lanes": {}, "lanes": {}}')
            self.assertIsNone(load_json_config("duplicate.json", config_dir=directory))
            self.assertFalse(load_limits(path)["valid"])
            self.assertFalse(load_readings_map(path)["valid"])




    def test_legacy_sources_must_match(self):
        _, policy, _ = egress_inputs()
        conflicting = {"repos": {"example/repo": {"local_only": True}}}
        from workro.policy import merge_repo_policies
        self.assertIsNone(merge_repo_policies(policy, conflicting))

    def test_noncanonical_local_host_is_denied(self):
        node, policy, lanes = egress_inputs()
        lanes["stages"][1]["placement_constraint"] = "host:LOCAL"
        self.assertFalse(may_egress(node, policy, lanes))

    def test_paid_register_rejects_unregistered_group(self):
        _, _, routing, _, _ = paid_inputs()
        routing["paid_accounts"]["unknown-group"] = ["unknown-account"]
        self.assertIsNone(parse_paid_register(routing))

class RestoredGateTests(unittest.TestCase):
    def test_positive_controls(self):
        for gate, factory in ((may_egress, egress_inputs), (may_choose_paid, paid_inputs)):
            with self.subTest(gate=gate.__name__):
                self.assertTrue(gate(*factory()))
        node, policy, lanes = egress_inputs()
        self.assertFalse(local_only(node, policy, lanes_cfg=lanes))
        self.assertTrue(local_only(node, policy))

    def test_negative_table(self):
        rows = []

        def add(label, gate, factory, mutate):
            args = factory()
            mutate(args)
            rows.append((label, gate, args))

        add("unregistered stage dict", may_egress, egress_inputs, lambda a: a[0].update(stage={"name": "missing"}))
        add("caller constraint", may_egress, egress_inputs, lambda a: a[0].update(placement_constraint="any"))
        add("no node stages", may_egress, egress_inputs, lambda a: a[0].pop("stages"))
        add("empty lane stages", may_egress, egress_inputs, lambda a: a[2].update(stages=[]))
        add("missing lane stages", may_egress, egress_inputs, lambda a: a[2].pop("stages"))
        add("missing legacy in pure input", may_egress, egress_inputs, lambda a: a[1].pop("legacy_policy"))
        add("caller any against registered local", may_egress, egress_inputs,
            lambda a: a[0].update(stage={"name": "verify", "placement_constraint": "any"}, stages=[{"name": "verify"}]))
        add("local only cannot egress", may_egress, egress_inputs,
            lambda a: a[2]["stages"][1].update(placement_constraint="local_only"))
        add("host local cannot egress", may_egress, egress_inputs,
            lambda a: a[2]["stages"][1].update(placement_constraint="host:local"))
        # One loaded object must retain separate per-repository restrictions.
        for label, legacy, requested in (
            ("empty legacy entry", {"repos": {"example/repo": {}}}, "example/repo"),
            ("missing legacy", None, "example/repo"),
            ("legacy says local", {"repos": {"example/repo": {"local_only": True}}}, "example/repo"),
            ("legacy omits example", {"repos": {"other/repo": {"local_only": False}}}, "example/repo"),
            ("same load restricted repo", {"repos": {"example/repo": {"local_only": False}, "other/repo": {"local_only": True}}}, "other/repo"),
        ):
            with config_test_dir() as folder:
                root = Path(folder)
                policy = egress_inputs()[1]
                policy.pop("legacy_policy")
                policy["repos"]["other/repo"] = {"local_only": False}
                if legacy is not None:
                    (root / "legacy.json").write_text(json.dumps(legacy))
                    (root / "config.json").write_text(json.dumps({"repos": ["example/repo"], "legacy_repo_policy_path": "legacy.json"}))
                policy["sha256"] = policy_digest(policy)
                (root / "repo-policy.json").write_text(json.dumps(policy))
                loaded = load_repo_policy(config_dir=root)
                args = egress_inputs()
                if label == "same load restricted repo":
                    self.assertTrue(may_egress(args[0], loaded, args[2]))
                args[0]["repo"] = requested
                args[1] = loaded
                rows.append((label, may_egress, args))

        def non_openai_subscription_unknown(a):
            paid_ant = dict(a[0], lane="claude", account="acct-ant-paid", family="anthropic", group="anthropic")
            a[0] = paid_ant
            a[1].append(paid_ant)
            next(item for item in a[1] if item["group"] == "anthropic" and item["paid"] is False).update(state="unknown")
            a[2]["paid_accounts"]["anthropic"] = ["acct-ant-paid"]
            a[3] = "anthropic"
        add("subscription unknown", may_choose_paid, paid_inputs, non_openai_subscription_unknown)
        with self.subTest(row="openai subscriptions unknown, signed out or exhausted"):
            pos = paid_inputs()
            pos[1][1].update(state="unknown", windows={"5h": 40, "7d": 30})
            pos[1][2].update(state="unknown", windows={"5h": None, "7d": None})
            pos[1][3].update(state="unknown", windows={})
            pos[1][4].update(state="unknown", windows={"5h": None, "7d": None})
            self.assertFalse(may_choose_paid(*pos))
        add("openai subscription enough", may_choose_paid, paid_inputs,
            lambda a: a[1][0].update(state="enough", windows={"5h": 40, "7d": 30}))
        add("subscription missing group", may_choose_paid, paid_inputs, lambda a: a[1][0].pop("group"))
        add("exhausted subscription missing required window", may_choose_paid, paid_inputs, lambda a: a[1][0]["windows"].update({"5h": None}))
        add("configured member absent", may_choose_paid, paid_inputs, lambda a: a[1].pop(0))
        add("shortened snapshot members", may_choose_paid, paid_inputs, lambda a: a[2].pop("group_members"))
        def shortened_snapshot(a):
            a[1].pop(0)
            a[2]["snapshot_group_members"] = {"openai": ["acct-a2"]}
        add("snapshot member list cannot replace absent member", may_choose_paid, paid_inputs, shortened_snapshot)
        add("duplicate paid enough and unknown", may_choose_paid, paid_inputs, lambda a: a[1].append(dict(a[0], state="unknown")))
        def replace_paid(a, field, value):
            original = a[0]["account"]
            for reading in a[1]:
                if reading["account"] == original:
                    reading[field] = value
            a[0][field] = value
        for field, value in (("account", "unknown-future-value"), ("account", " acct-paid "),
                             ("group", " openai "), ("paid", "unknown"), ("lane", ""), ("family", None)):
            add("paid invalid " + field, may_choose_paid, paid_inputs,
                lambda a, f=field, v=value: replace_paid(a, f, v))
        for value in ("", None, {}, [], "unknown", {"subscription": "bad"}):
            add("invalid account windows " + repr(value), may_choose_paid, paid_inputs,
                lambda a, v=value: a[2].update(account_windows=v))
        add("empty groups", may_choose_paid, paid_inputs, lambda a: a[2].update(groups={}))
        for windows in ({"5h": 0, "7d": 0}, {"5h": 0, "7d": 100}):
            add("zero paid capacity " + repr(windows), may_choose_paid, paid_inputs,
                lambda a, v=windows: replace_paid(a, "windows", v))
        x = fixture("S2")
        x["config"]["legacy_repo_policy"] = {"repos": {"example/repo": {"local_only": True}}}
        rows.append(("conflicting legacy policies", route,
                     [x["nodes"]["non_phi_review"], x["config"], x["snapshot"], x["now"]]))
        for value in (None, "unparsable"):
            from workro import readings as readings_mod

            x = fixture("R1")
            rmap = x["config"].get("readings_map") or {}
            for account in x["snapshot"]["accounts"]:
                if account.get("paid"):
                    continue
                req = readings_mod.subscription_required_windows(account.get("lane"), rmap) or ()
                for key in req:
                    storage = "7d" if key == "weekly" else key
                    if storage in account.get("windows", {}):
                        account["windows"][storage] = value
                        break
            rows.append(("required window " + repr(value), route,
                         [x["node"], x["config"], x["snapshot"], x["now"]]))
        for writer in (
            {"actual_family": "google"},
            {"actual_family": "google", "verified": True, "verified_by": "ledger", "status": "unverified"},
        ):
            x = fixture("R1")
            x["node"]["writer"] = writer
            rows.append(("untrusted actual family " + repr(writer), route,
                         [x["node"], x["config"], x["snapshot"], x["now"]]))

        for label, gate, args in rows:
            with self.subTest(row=label):
                result = gate(*args)
                if gate is route:
                    self.assertIsNone(result["placement"])
                else:
                    self.assertFalse(result)
                if gate is may_egress:
                    x = fixture("S2")
                    x["config"].update(repo_policy=args[1], lanes=args[2])
                    self.assertIn(route(args[0], x["config"], x["snapshot"], x["now"])["placement"], (None, "local"))
                elif gate is may_choose_paid:
                    x = fixture("R1")
                    x["config"]["routing"] = args[2]
                    x["snapshot"]["accounts"] = args[1]
                    self.assertNotEqual(route(x["node"], x["config"], x["snapshot"], x["now"])["account"], args[0]["account"])

    def test_each_decision_input_field_defaults_to_deny(self):
        invalid = ("", None, {}, [], "unknown-future-value", " padded ")
        for gate, factory in ((may_egress, egress_inputs), (may_choose_paid, paid_inputs)):
            baseline = factory()
            for index, name in enumerate(inspect.signature(gate).parameters):
                for value in invalid:
                    args = copy.deepcopy(baseline)
                    args[index] = value
                    with self.subTest(gate=gate.__name__, field=name, value=value):
                        self.assertFalse(gate(*args))
            # Corrupt mandatory evidence fields within the structured inputs too.
            fields = {
                may_egress: [(0, "repo"), (0, "data"), (0, "stages"), (1, "version"), (1, "sha256"), (1, "repos"), (2, "stages")],
                may_choose_paid: [(0, "account"), (0, "group"), (0, "paid"), (0, "state"), (0, "windows"), (2, "group_members")],
            }[gate]
            for index, field in fields:
                for value in invalid:
                    args = copy.deepcopy(baseline)
                    args[index][field] = value
                    with self.subTest(gate=gate.__name__, nested=field, value=value):
                        self.assertFalse(gate(*args))

    def test_nested_parse_inputs_fail_closed(self):
        invalid = ("", None, {}, [], "unknown-future-value", " padded ")
        for value in invalid:
            for field in ("lane", "account", "family", "group", "paid", "state", "windows"):
                args = paid_inputs()
                paid = next(item for item in args[1] if item["paid"] is True)
                paid[field] = value
                args[0] = paid
                with self.subTest(input="account", field=field, value=value):
                    self.assertFalse(may_choose_paid(*args))
            for field in ("paid_accounts", "account_windows", "groups"):
                args = paid_inputs()
                args[2][field] = value
                with self.subTest(input="routing", field=field, value=value):
                    self.assertFalse(may_choose_paid(*args))
            for field in ("name", "placement_constraint"):
                args = egress_inputs()
                args[2]["stages"][1][field] = value
                with self.subTest(input="stage", field=field, value=value):
                    self.assertFalse(may_egress(*args))
            for field in ("repo_class", "task_local_only", "no_model_read"):
                if field == "no_model_read" and value == []:
                    continue
                args = egress_inputs()
                args[0]["data"][field] = value
                with self.subTest(input="node.data", field=field, value=value):
                    self.assertFalse(may_egress(*args))
            args = egress_inputs()
            args[1]["legacy_policy"]["repos"][args[0]["repo"]]["local_only"] = value
            args[1]["sha256"] = policy_digest(args[1])
            with self.subTest(input="legacy", value=value):
                self.assertFalse(may_egress(*args))

    def test_egress_and_failure_schemas_reject_unknown_fields(self):
        node, policy, lanes = egress_inputs()
        for mutate in (lambda n, l: n.update(extra="unknown"),
                       lambda n, l: n["data"].update(extra="unknown"),
                       lambda n, l: n["stages"][0].update(extra="unknown"),
                       lambda n, l: l["stages"][0].update(extra="unknown")):
            candidate, register = copy.deepcopy(node), copy.deepcopy(lanes)
            mutate(candidate, register)
            self.assertFalse(may_egress(candidate, policy, register))

    def test_cross_source_consistency(self):
        _, policy, _ = egress_inputs()
        configured = copy.deepcopy(policy["legacy_policy"])
        changed = copy.deepcopy(policy)
        changed["legacy_policy"] = None
        changed["sha256"] = policy_digest(changed)
        self.assertIsNone(parse_repo_policy(changed, configured))
        changed = copy.deepcopy(policy)
        changed["legacy_policy"] = {"repos": {"example/repo": {"local_only": True}}}
        changed["sha256"] = policy_digest(changed)
        self.assertIsNone(parse_repo_policy(changed, configured))
        paid, accounts, routing, group, fresh = paid_inputs()
        for account in accounts:
            if account["group"] == group and account["paid"] is False:
                account["family"] = "google"
                break
        self.assertFalse(may_choose_paid(paid, accounts, routing, group, fresh))

