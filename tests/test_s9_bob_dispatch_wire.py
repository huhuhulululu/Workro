"""S9 bob dispatch wire: dispatch authorizes a paid lane launch model only from explicit route group and paid.

Synthetic fixtures only: neutral gateway, account, group and lane names; no real readings or hosts.
"""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from workro import dispatch
from workro.ledger import Ledger
from workro.types import valid_launch_model

RATING_LAUNCH = "acme-gw/codex/gpt-5.4"
LANE_LAUNCH = "acme-gw/codex/gpt-5.4-high"
OTHER_LANE_LAUNCH = "acme-gw/codex/gpt-5.4-xhigh"
PAID_ACCOUNT = "acct-p1"
SUB_ACCOUNT = "acct-a1"
MISMATCH = "route_launch_model_mismatch"


class BobDispatchWireTests(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.assertEqual(str(self.root), os.path.realpath(str(self.root)))
        self._write("config.json", {"gateway_prefix": "acme-gw"})
        self._write("keyallow-map.json", {"lanes": {"codex": "codex", "claude": "anthropic"}})
        routing = self._read("routing.json")
        routing["ratings"][0]["launch_model"] = RATING_LAUNCH
        routing["paid_accounts"] = {"openai": [PAID_ACCOUNT]}
        routing["account_windows"] = {
            "subscription": {"required": ["5h", "7d"], "optional": []},
            "paid": {"required": ["balance"], "optional": []},
        }
        self._write("routing.json", routing)
        lanes = self._read("lanes.json")
        lanes["lanes"][0]["launch_model"] = LANE_LAUNCH
        second = dict(lanes["lanes"][0], id="local_orca_paid2", launch_model=OTHER_LANE_LAUNCH, priority=5)
        lanes["lanes"].append(second)
        self._write("lanes.json", lanes)

    # --- fixture helpers ---------------------------------------------------------------------

    def _read(self, name):
        return json.loads((self.config_dir / name).read_text(encoding="utf-8"))

    def _write(self, name, doc):
        (self.config_dir / name).write_text(json.dumps(doc), encoding="utf-8")

    def _edit(self, name, change):
        doc = self._read(name)
        change(doc)
        self._write(name, doc)

    def _snapshot(self, *, subscription_enough):
        snap = self.fresh_snapshot()
        if not subscription_enough:
            snap["accounts"][0].update(state="exhausted", windows={"5h": 0, "7d": 0})
        snap["accounts"].append({
            "lane": "codex", "account": PAID_ACCOUNT, "family": "openai", "group": "openai", "paid": True,
            "state": "enough", "windows": {"balance": 25}, "cooldown_until": None, "reset_at": None,
        })
        return snap

    def _route(self, *, subscription_enough):
        with patch("workro.cli.readings.snapshot", return_value=self._snapshot(subscription_enough=subscription_enough)):
            code, rows, err = self.invoke("route", "impl-1")
        self.assertEqual(code, 0, (rows, err))
        return rows[0]["decision"]

    def _route_events(self):
        return [ev for ev in Ledger(self.state).read_events() if ev["type"] == "route"]

    def _tamper(self, **changes):
        """Append a later route event for the same claim, as a tampered or older writer could."""
        event = {key: value for key, value in self._route_events()[-1].items() if key != "timestamp"}
        for key, value in changes.items():
            if value is None: event.pop(key, None)
            else: event[key] = value
        event["timestamp"] = self._route_events()[-1]["timestamp"] + 1
        Ledger(self.state).append(event)
        return event

    def _dispatch(self):
        runner, calls = self.make_runner()
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        started = [argv for argv, _ in calls if argv[:3] == ["orca", "orchestration", "worker-start"]]
        return code, rows[0], started

    def _assert_rejected(self, reason=MISMATCH):
        code, row, started = self._dispatch()
        self.assertEqual((code, row.get("reason")), (1, reason), row)
        self.assertEqual(started, [])
        self.assertFalse(any(ev["type"] == "submit" for ev in Ledger(self.state).read_events()))

    def _assert_accepted(self, launch_model):
        code, row, started = self._dispatch()
        self.assertEqual(code, 0, row)
        self.assertEqual(len(started), 1)
        argv = started[0]
        self.assertEqual(argv[argv.index("--model") + 1], launch_model)
        submit = next(ev for ev in Ledger(self.state).read_events() if ev["type"] == "submit")
        self.assertEqual(submit["launch_model"], launch_model)
        self.assertNotIn("paid", submit)
        self.assertNotIn("group", submit)
        return row

    def _paid_route(self):
        self.intake_plan_claim()
        decision = self._route(subscription_enough=False)
        self.assertEqual((decision["account"], decision["paid"], decision["group"]), (PAID_ACCOUNT, True, "openai"))
        self.assertEqual(decision["launch_model"], LANE_LAUNCH)
        return decision

    # --- paid round trip ---------------------------------------------------------------------

    def test_paid_round_trip_route_event_dispatch_accepted(self):
        self._paid_route()
        events = self._route_events()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual((event["group"], event["paid"], event["account"]), ("openai", True, PAID_ACCOUNT))
        self.assertEqual((event["lane"], event["launch_model"]), ("local_orca_worker", LANE_LAUNCH))
        row = self._assert_accepted(LANE_LAUNCH)
        self.assertEqual((row["route"]["group"], row["route"]["paid"]), ("openai", True))

    def test_same_paid_route_decision_is_not_appended_twice(self):
        self._paid_route()
        self._route(subscription_enough=False)
        self.assertEqual(len(self._route_events()), 1)

    def test_unrelated_group_with_same_model_and_effort_does_not_break_paid(self):
        def add_unrelated(routing):
            routing["ratings"].append(dict(routing["ratings"][0], id="impl-codex-alt", group="openai-alt",
                                           launch_model="acme-gw/codex/gpt-5.4-low"))
            routing["groups"]["openai-alt"] = ["openai"]
            routing["group_members"]["openai-alt"] = ["acct-alt1"]
        self._edit("routing.json", add_unrelated)
        self._paid_route()
        self._assert_accepted(LANE_LAUNCH)

    # --- subscription accounts ---------------------------------------------------------------

    def test_subscription_route_writes_unpaid_fields_and_keeps_rating_launch(self):
        self.intake_plan_claim()
        decision = self._route(subscription_enough=True)
        self.assertEqual((decision["account"], decision["paid"]), (SUB_ACCOUNT, False))
        event = self._route_events()[-1]
        self.assertEqual((event["group"], event["paid"], event["launch_model"]), ("openai", False, RATING_LAUNCH))
        self._assert_accepted(RATING_LAUNCH)

    def test_subscription_account_with_substituted_lane_launch_rejected(self):
        for paid in (False, None):
            with self.subTest(paid=paid):
                self.intake_plan_claim()
                self._route(subscription_enough=True)
                self._tamper(launch_model=LANE_LAUNCH, paid=paid)
                self._assert_rejected()
                self.tearDown()
                self.setUp()

    def test_paid_true_on_account_not_in_paid_register_rejected(self):
        self.intake_plan_claim()
        self._route(subscription_enough=True)
        self._tamper(launch_model=LANE_LAUNCH, paid=True)
        self._assert_rejected()

    def test_paid_true_on_account_registered_only_for_another_group_rejected(self):
        def register_elsewhere(routing):
            routing["paid_accounts"] = {"anthropic": [PAID_ACCOUNT]}
        self._paid_route()
        self._edit("routing.json", register_elsewhere)
        self._assert_rejected()

    def test_paid_registration_is_not_inferred_from_group_membership(self):
        def member_only(routing):
            routing["paid_accounts"] = {"openai": ["acct-other"]}
            routing["group_members"]["openai"].append(PAID_ACCOUNT)
        self._paid_route()
        self._edit("routing.json", member_only)
        self._assert_rejected()

    # --- tampered paid route events ----------------------------------------------------------

    def test_paid_true_with_group_mismatch_rejected(self):
        for group in ("anthropic", "openai-alt", None):
            with self.subTest(group=group):
                def register(routing):
                    routing["paid_accounts"]["openai-alt"] = [PAID_ACCOUNT]
                    routing["groups"]["openai-alt"] = ["openai"]
                    routing["group_members"]["openai-alt"] = ["acct-alt1"]
                self._edit("routing.json", register)
                self._paid_route()
                self._tamper(group=group)
                self._assert_rejected()
                self.tearDown()
                self.setUp()

    def test_paid_true_with_missing_lane_launch_model_rejected(self):
        self._paid_route()
        self._edit("lanes.json", lambda lanes: lanes["lanes"][0].pop("launch_model"))
        self._assert_rejected()

    def test_paid_true_with_unqualified_lane_launch_model_rejected(self):
        for bad in ("gpt-5.4-high", "auto/gpt-5.4-high", "acme-gw//gpt-5.4-high"):
            with self.subTest(lane_launch=bad):
                self._paid_route()
                self._edit("lanes.json", lambda lanes: lanes["lanes"][0].update(launch_model=bad))
                if valid_launch_model(bad, "gpt-5.4"):
                    # A route event naming the unqualified lane launch must still be refused.
                    self._tamper(launch_model=bad)
                self._assert_rejected()
                self.tearDown()
                self.setUp()

    def test_paid_true_with_rating_launch_rejected(self):
        for launch in (RATING_LAUNCH, None):
            with self.subTest(launch_model=launch):
                self._paid_route()
                self._tamper(launch_model=launch)
                self._assert_rejected()
                self.tearDown()
                self.setUp()

    def test_paid_true_with_different_lane_rejected(self):
        self._paid_route()
        self._tamper(lane="local_orca_paid2")
        self._assert_rejected()

    def test_paid_true_with_lane_of_another_agent_rejected(self):
        self._paid_route()
        self._edit("lanes.json", lambda lanes: lanes["lanes"][1].update(launch_model=LANE_LAUNCH))
        self._tamper(lane="local_audit")
        code, row, started = self._dispatch()
        self.assertEqual(code, 1, row)
        self.assertEqual(started, [])

    def test_paid_true_with_lane_launch_for_another_model_rejected(self):
        self._paid_route()
        self._edit("lanes.json", lambda lanes: lanes["lanes"][0].update(launch_model="acme-gw/codex/gpt-5.5-high"))
        self._assert_rejected()

    # --- explicit lane launch_model validation: malformed config vs. structurally valid refusal --

    def test_malformed_lane_launch_model_fails_closed_invalid_lanes_config(self):
        for bad in ("", None, 7):
            with self.subTest(lane_launch=bad):
                self._paid_route()
                self._edit("lanes.json", lambda lanes: lanes["lanes"][0].update(launch_model=bad))
                self._assert_rejected("invalid_lanes_config")
                self.tearDown()
                self.setUp()

    def test_omitted_lane_launch_model_fails_closed_mismatch(self):
        self._paid_route()
        self._edit("lanes.json", lambda lanes: lanes["lanes"][0].pop("launch_model"))
        self._assert_rejected(MISMATCH)

    def test_unqualified_lane_launch_model_fails_closed(self):
        self._paid_route()
        self._edit("lanes.json", lambda lanes: lanes["lanes"][0].update(launch_model="gpt-5.4-high"))
        self._tamper(launch_model="gpt-5.4-high")
        code, row, started = self._dispatch()
        self.assertEqual(code, 1, row)
        self.assertIn(row.get("reason"), (MISMATCH, "launch_model_unqualified"))
        self.assertEqual(started, [])
        self.assertFalse(any(ev["type"] == "submit" for ev in Ledger(self.state).read_events()))

    def test_mismatched_lane_launch_model_fails_closed_mismatch(self):
        self._paid_route()
        self._edit("lanes.json", lambda lanes: lanes["lanes"][0].update(launch_model=OTHER_LANE_LAUNCH))
        self._assert_rejected(MISMATCH)

    # --- paid lanes without a lane launch_model: a rating launch never authorizes paid ---------

    def test_paid_lane_without_launch_model_refuses_rating_launch_round_trip(self):
        for rating_launch in (RATING_LAUNCH, None):
            with self.subTest(rating_launch=rating_launch):
                self._edit("lanes.json", lambda lanes: [lane.pop("launch_model", None) for lane in lanes["lanes"]])
                if rating_launch is None:
                    self._edit("routing.json", lambda routing: routing["ratings"][0].pop("launch_model"))
                self.intake_plan_claim()
                decision = self._route(subscription_enough=False)
                self.assertEqual((decision["account"], decision["paid"], decision["group"]), (PAID_ACCOUNT, True, "openai"))
                self.assertEqual(decision.get("launch_model"), rating_launch)
                event = self._route_events()[-1]
                self.assertEqual((event["group"], event["paid"], event.get("launch_model")), ("openai", True, rating_launch))
                self._assert_rejected()
                self.tearDown()
                self.setUp()

    def _route_with_rating_equal_to_lane_launch(self):
        """openai-alt keeps the rating launch; the openai rating launch equals the lane launch."""
        def setup(routing):
            routing["ratings"].append(dict(routing["ratings"][0], id="impl-codex-alt", group="openai-alt"))
            routing["ratings"][0]["launch_model"] = LANE_LAUNCH
            routing["groups"]["openai-alt"] = ["openai"]
            routing["group_members"]["openai-alt"] = ["acct-alt1"]
        self._edit("routing.json", setup)
        self.assertEqual(self._read("routing.json")["ratings"][-1]["launch_model"], RATING_LAUNCH)
        self._paid_route()

    def test_paid_true_lane_launch_removed_rating_equality_rejected(self):
        self._route_with_rating_equal_to_lane_launch()
        self._edit("lanes.json", lambda lanes: lanes["lanes"][0].pop("launch_model"))
        self._assert_rejected()

    def test_paid_true_unqualified_lane_launch_rating_equality_rejected(self):
        for bad in ("gpt-5.4-high", "auto/gpt-5.4-high", "acme-gw//gpt-5.4-high"):
            with self.subTest(lane_launch=bad):
                self._route_with_rating_equal_to_lane_launch()
                self._edit("lanes.json", lambda lanes: lanes["lanes"][0].update(launch_model=bad))
                self._assert_rejected()
                self.tearDown()
                self.setUp()

    def test_paid_lane_without_launch_model_still_rejects_substitution_and_unregistered(self):
        cases = (
            ({"launch_model": LANE_LAUNCH}, None),
            ({"launch_model": None}, None),
            ({"group": "anthropic"}, None),
            ({}, lambda routing: routing.update(paid_accounts={"openai": ["acct-other"]})),
        )
        for changes, routing_edit in cases:
            with self.subTest(changes=changes, routing_edit=routing_edit is not None):
                self._edit("lanes.json", lambda lanes: [lane.pop("launch_model", None) for lane in lanes["lanes"]])
                self.intake_plan_claim()
                self._route(subscription_enough=False)
                if changes: self._tamper(**changes)
                if routing_edit is not None: self._edit("routing.json", routing_edit)
                self._assert_rejected()
                self.tearDown()
                self.setUp()

    # --- old events ---------------------------------------------------------------------------

    def test_old_event_without_group_and_paid_behaves_as_before(self):
        self.intake_plan_claim()
        self._route(subscription_enough=True)
        self._tamper(group=None, paid=None)
        self._assert_accepted(RATING_LAUNCH)

    def test_old_event_without_group_and_paid_on_paid_account_keeps_rating_check(self):
        self._paid_route()
        self._tamper(group=None, paid=None)
        self._assert_rejected()

    def test_old_event_without_group_and_paid_with_rating_launch_accepted(self):
        self._paid_route()
        self._tamper(group=None, paid=None, launch_model=RATING_LAUNCH)
        self._assert_accepted(RATING_LAUNCH)


def _event(**extra):
    base = {"type": "route", "node": "node", "fence": 1, "lane": "lane-a", "placement": "local", "agent": "codex",
            "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai"}
    base.update(extra)
    return base


class ConsumeRouteGroupPaidTests(unittest.TestCase):
    def test_carries_group_and_paid_when_present(self):
        _, _, consumed, err = dispatch._consume_route([{}, _event(group="grp-a", paid=True)], "node", 1, 0, {})
        self.assertIsNone(err)
        self.assertEqual((consumed["group"], consumed["paid"]), ("grp-a", True))

    def test_old_event_consumed_unchanged(self):
        _, _, consumed, err = dispatch._consume_route([{}, _event()], "node", 1, 0, {})
        self.assertIsNone(err)
        self.assertNotIn("group", consumed)
        self.assertNotIn("paid", consumed)

    def test_malformed_group_or_paid_fail_closed(self):
        for extra, reason in (({"group": ""}, "invalid_route_group"), ({"group": " grp-a"}, "invalid_route_group"),
                              ({"group": 1}, "invalid_route_group"), ({"paid": 1}, "invalid_route_paid"),
                              ({"paid": "true"}, "invalid_route_paid"), ({"paid": None}, "invalid_route_paid")):
            with self.subTest(extra=extra):
                self.assertEqual(dispatch._consume_route([{}, _event(**extra)], "node", 1, 0, {})[-1], reason)



class ReviewPlanGroupPaidTests(unittest.TestCase):
    def test_review_plan_keeps_optional_group_and_paid(self):
        from workro import cli
        second = {"lane_id": "local_orca_worker", "placement": "local", "agent": "codex", "family": "openai",
                  "model": "gpt-5.4", "launch_model": LANE_LAUNCH, "effort": "high", "account": PAID_ACCOUNT,
                  "group": "openai", "paid": True, "single_legal_candidate": False}
        plan = json.loads(cli._review_plan_from_route_result({"second_reviewer": second}))["second_reviewer"]
        self.assertEqual((plan["group"], plan["paid"], plan["launch_model"], plan["lane"]),
                         ("openai", True, LANE_LAUNCH, "local_orca_worker"))
        unpaid = json.loads(cli._review_plan_from_route_result({"second_reviewer": dict(second, paid=False)}))
        self.assertIs(unpaid["second_reviewer"]["paid"], False)

    def test_review_plan_without_group_and_paid_unchanged(self):
        from workro import cli
        second = {"lane_id": "local_audit", "placement": "local", "agent": "claude", "family": "anthropic",
                  "model": "claude-x", "effort": "high", "account": "acct-b1", "single_legal_candidate": True}
        plan = json.loads(cli._review_plan_from_route_result({"second_reviewer": second}))["second_reviewer"]
        self.assertNotIn("group", plan)
        self.assertNotIn("paid", plan)


class TrustedOAuthAndGroupScopingDispatchTests(CliFlowMixin, unittest.TestCase):
    SHARED_LAUNCH = "acme-gw/codex/gpt-5.4"
    ALT_LAUNCH = "acme-gw/codex/gpt-5.4-low"

    def setUp(self) -> None:
        super().setUp()
        self.assertEqual(str(self.root), os.path.realpath(str(self.root)))
        self._write("config.json", {"gateway_prefix": "acme-gw"})
        self._write("keyallow-map.json", {"lanes": {"codex": "codex", "claude": "anthropic"}})
        routing = self._read("routing.json")
        routing["ratings"][0]["launch_model"] = self.SHARED_LAUNCH
        routing["paid_accounts"] = {"openai": [PAID_ACCOUNT]}
        self._write("routing.json", routing)

    def _read(self, name):
        return json.loads((self.config_dir / name).read_text(encoding="utf-8"))

    def _write(self, name, doc):
        (self.config_dir / name).write_text(json.dumps(doc), encoding="utf-8")

    def _dispatch(self):
        runner, calls = self.make_runner()
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        started = [argv for argv, _ in calls if argv[:3] == ["orca", "orchestration", "worker-start"]]
        return code, rows[0], started

    def _set_codex_lane(self, *, key, placement="local", launch_model=None):
        lanes = self._read("lanes.json")
        lanes["lanes"][0]["key"] = key
        lanes["lanes"][0]["placement"] = placement
        if launch_model is not None:
            lanes["lanes"][0]["launch_model"] = launch_model
        else:
            lanes["lanes"][0].pop("launch_model", None)
        self._write("lanes.json", lanes)

    def _append_route_event(self, **changes):
        events = Ledger(self.state).read_events()
        route_events = [ev for ev in events if ev["type"] == "route"]
        base = {k: v for k, v in route_events[-1].items() if k != "timestamp"}
        for k, v in changes.items():
            if v is None:
                base.pop(k, None)
            else:
                base[k] = v
        base["timestamp"] = route_events[-1]["timestamp"] + 1
        Ledger(self.state).append(base)

    def test_dispatch_accepts_trusted_local_oauth_omitted_launch_model_even_with_gateway_rating(self):
        from workro import exec_local, readings

        self._set_codex_lane(key="oauth", placement="local")
        oauth_handle = readings._normalize_account_handle("orca_oauth/raw-codex-1")
        snap = self.fresh_snapshot()
        snap["accounts"][0]["account"] = oauth_handle
        snap["accounts"][0]["account_source"] = "orca_oauth"
        self.intake_plan_claim()
        with patch("workro.cli.readings.snapshot", return_value=snap):
            code, rows, err = self.invoke("route", "impl-1")
        self.assertEqual(code, 0, (rows, err))
        self.assertNotIn("launch_model", rows[0]["decision"])

        base_runner, base_calls = self.make_runner()
        seq = []

        def oauth_runner(argv, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            seq.append(cmd)
            if cmd == ["orca", "account", "list", "--agent", "codex", "--json"]:
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"accounts": [{"id": "raw-codex-1"}]}}), "")
            if cmd == ["orca", "account", "select", "--agent", "codex", "--account", "raw-codex-1", "--json"]:
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"activeAccountId": "raw-codex-1"}}), "")
            return base_runner(cmd, cwd=cwd, env=env, timeout=timeout)

        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=oauth_runner)
        row = rows[0]
        started = [argv for argv, _ in base_calls if argv[:3] == ["orca", "orchestration", "worker-start"]]
        self.assertEqual(code, 0, row)
        self.assertEqual(len(started), 1)
        argv = started[0]
        self.assertEqual(argv[argv.index("--model") + 1], "gpt-5.4")
        select_idx = next(i for i, cmd in enumerate(seq) if cmd[:3] == ["orca", "account", "select"])
        start_idx = next(i for i, cmd in enumerate(seq) if cmd[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in cmd)
        self.assertLess(select_idx, start_idx)

    def test_dispatch_refuses_omitted_launch_model_on_gateway_or_paid_or_untrusted_oauth(self):
        # 1. Gateway lane + omitted launch_model (rating has 3-segment launch_model -> mismatch)
        self._set_codex_lane(key="gateway", placement="local")
        self.intake_plan_claim()
        snap = self.fresh_snapshot()
        snap["key_allow"] = [{"key": "gateway", "account": "acct-a1", "model": "gpt-5.4", "allowed": True}]
        with patch("workro.cli.readings.snapshot", return_value=snap):
            self.assertEqual(self.invoke("route", "impl-1")[0], 0)
        self._append_route_event(launch_model=None)
        code, row, started = self._dispatch()
        self.assertEqual(code, 1, row)
        self.assertIn(row.get("reason"), ("route_launch_model_mismatch", "launch_model_unqualified"))
        self.assertEqual(started, [])

        # 2. Gateway lane + omitted launch_model when rating also omits launch_model -> launch_model_unqualified
        routing = self._read("routing.json")
        routing["ratings"][0].pop("launch_model", None)
        self._write("routing.json", routing)
        code, row, started = self._dispatch()
        self.assertEqual((code, row.get("reason")), (1, "launch_model_unqualified"), row)
        self.assertEqual(started, [])

        # 3. Trusted oauth lane with paid=True and omitted launch_model -> refused
        self._set_codex_lane(key="oauth", placement="local")
        self._append_route_event(launch_model=None, paid=True, account=PAID_ACCOUNT)
        code, row, started = self._dispatch()
        self.assertEqual((code, row.get("reason")), (1, "route_launch_model_mismatch"), row)
        self.assertEqual(started, [])

        # 4. Trusted oauth lane with paid omitted (None) -> refused
        self._append_route_event(launch_model=None, paid=None, account=SUB_ACCOUNT)
        code, row, started = self._dispatch()
        self.assertEqual((code, row.get("reason")), (1, "route_launch_model_mismatch"), row)
        self.assertEqual(started, [])

        # 5. Gateway lane with non-3-segment group/ launch_model -> launch_model_unqualified
        self._set_codex_lane(key="gateway", placement="local")
        routing = self._read("routing.json")
        routing["ratings"][0]["launch_model"] = "group/audit-b"
        self._write("routing.json", routing)
        self._append_route_event(launch_model="group/audit-b", paid=False, account=SUB_ACCOUNT)
        code, row, started = self._dispatch()
        self.assertEqual((code, row.get("reason")), (1, "launch_model_unqualified"), row)
        self.assertEqual(started, [])

    def test_dispatch_scopes_non_paid_rating_lookup_by_group(self):
        routing = self._read("routing.json")
        routing["ratings"].append(dict(
            routing["ratings"][0],
            id="impl-codex-alt",
            group="openai-alt",
            launch_model=self.ALT_LAUNCH,
        ))
        routing["groups"]["openai-alt"] = ["openai"]
        routing["group_members"]["openai-alt"] = ["acct-alt1"]
        self._write("routing.json", routing)

        self.intake_plan_claim()
        with patch("workro.cli.readings.snapshot", return_value=self.fresh_snapshot()):
            code, rows, err = self.invoke("route", "impl-1")
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0]["decision"]["group"], "openai")
        self.assertEqual(rows[0]["decision"]["launch_model"], self.SHARED_LAUNCH)

        # Accepted because lookup is scoped to group="openai" (does not collide with openai-alt).
        code, row, started = self._dispatch()
        self.assertEqual(code, 0, row)
        self.assertEqual(len(started), 1)

        # Tampering group to openai-alt with openai's launch_model must be refused.
        self.tearDown()
        self.setUp()
        routing = self._read("routing.json")
        routing["ratings"].append(dict(
            routing["ratings"][0],
            id="impl-codex-alt",
            group="openai-alt",
            launch_model=self.ALT_LAUNCH,
        ))
        routing["groups"]["openai-alt"] = ["openai"]
        routing["group_members"]["openai-alt"] = ["acct-alt1"]
        self._write("routing.json", routing)
        self.intake_plan_claim()
        with patch("workro.cli.readings.snapshot", return_value=self.fresh_snapshot()):
            self.assertEqual(self.invoke("route", "impl-1")[0], 0)
        self._append_route_event(group="openai-alt")
        code, row, started = self._dispatch()
        self.assertEqual((code, row.get("reason")), (1, "route_launch_model_mismatch"), row)
        self.assertEqual(started, [])


if __name__ == "__main__":
    unittest.main()
