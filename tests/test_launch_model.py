import json
import os
from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import patch

from tests._helpers_cli_run import impl_node, review_node, verified_writer
from tests.cli_harness import CliFlowMixin
from tests import config_test_dir
from tests import test_exec_local as local_tests
from tests import _helpers_remote_dispatch as remote_tests
from tests.test_replay import fixture
from workro import cli, dispatch, exec_local, keyallow, policy, route
from workro.ledger import Ledger, LedgerError, validate_event
from workro.types import valid_launch_model


class LaunchModelTests(CliFlowMixin, unittest.TestCase):
    def _commit_worktree_change(self, worktree_path: str, rel_path: str = "src/app.py", content: str = "def answer():\n    return 42\n") -> str:
        wt = os.path.realpath(str(worktree_path))
        target = os.path.join(wt, rel_path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(content)
        self.git(wt, "add", rel_path)
        self.git(wt, "commit", "--no-gpg-sign", "-m", f"synthetic change for {rel_path}")
        return self.git(wt, "rev-parse", "HEAD")

    def test_invalid_suffix_and_group_shapes(self):
        for value in ("gpt-5.4-", "gpt-5.4--x", "gpt-5.4-..", "gpt-5.4-fast", "gpt-5.4-high ", "gpt-5.4-high\n", "group/-", "group/--", "group/a-", "group/" + "a" * 65, "group/a ", "group/a\n"):
            with self.subTest(value=value):
                self.assertFalse(valid_launch_model(value, "gpt-5.4"))
                self.set_launch_model(value)
                self.assertIn("impl-codex", route.load_config(config_dir=self.config_dir)["reason"])
                self.assertIn("impl-codex", route.preflight_lanes_config(self.config_dir))
                sample = fixture("R1")
                rating = sample["config"]["routing"]["ratings"][0]
                rating["launch_model"] = value
                result = route.route(sample["node"], sample["config"], sample["snapshot"], sample["now"])
                self.assertEqual(result["reason"], "invalid_launch_model")

    def test_valid_suffix_and_group_boundaries(self):
        for value in ("gpt-5.4", "gpt-5.4-high", "gpt-5.4-high.2-x", "group/a", "group/" + "a" * 64):
            self.assertTrue(valid_launch_model(value, "gpt-5.4"), value)
        for value in exec_local.FORBIDDEN_MODELS:
            self.assertFalse(valid_launch_model(value, value))

    def test_disabled_launch_model_rejected_at_all_route_entries(self):
        routing = self.set_launch_model("gpt-5.4-high")
        routing["disabled_models"] = [{"model": "gpt-5.4-high", "source": "test"}]
        (self.config_dir / "routing.json").write_text(json.dumps(routing), encoding="utf-8")
        self.assertIn("impl-codex", route.load_config(config_dir=self.config_dir)["reason"])
        self.assertIn("impl-codex", route.preflight_lanes_config(self.config_dir))
        with self.assertRaises(exec_local.ExecLocalError) as error:
            exec_local.validate_dispatch(local_tests._make_valid_dispatch(launch_model="gpt-5.4-high"),
                                         allowed_models_by_agent={"codex": ("gpt-5.4",)})
        self.assertEqual(error.exception.code, "invalid_launch_model")
        sample = fixture("R1")
        rating = sample["config"]["routing"]["ratings"][0]
        rating["launch_model"] = rating["model"] + "-high"
        sample["config"]["routing"]["disabled_models"] = [{"model": rating["launch_model"], "source": "test"}]
        result = route.route(sample["node"], sample["config"], sample["snapshot"], sample["now"])
        self.assertEqual(result["reason"], "invalid_launch_model")
        self.assertIn(rating["id"], [entry["cand"] for entry in result["excluded"]])

    def test_ledger_rejects_unbound_or_malformed_launch_model(self):
        for kind in ("route", "submit", "receipt"):
            for value in (None, "gpt-5.4--x", "gpt-5.4x", "unrelated", "--flag", "group/a ", "group/a\n", "gpt-5.4-high\t"):
                with self.subTest(kind=kind, value=value), self.assertRaises(LedgerError):
                    validate_event({"type": kind, "model": "gpt-5.4", "launch_model": value})
        with self.assertRaises(LedgerError):
            validate_event({"type": "route", "launch_model": "group/a"})

    def test_route_event_invalid_launch_model_is_not_dropped(self):
        event = {"type": "route", "node": "node", "fence": 1, "lane": "local", "placement": "local", "agent": "codex", "model": "gpt-5.4", "effort": "high", "account": "acct", "family": "openai"}
        for value in (None, "unrelated", "gpt-5.4--x"):
            with self.subTest(value=value):
                event["launch_model"] = value
                self.assertEqual(dispatch._consume_route([{}, event], "node", 1, 0, {})[-1], "invalid_launch_model")

    def test_dispatch_refuses_changed_or_ambiguous_rating(self):
        self.set_launch_model("group/audit-b")
        self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
        self.assertEqual(self.route_node()[0], 0)
        path = self.config_dir / "routing.json"
        routing = json.loads(path.read_text(encoding="utf-8"))
        for change in ("group/other", None, "ambiguous"):
            current = json.loads(json.dumps(routing))
            if change == "ambiguous":
                current["ratings"].append(dict(current["ratings"][0], id="another", launch_model="group/other"))
            elif change is None:
                current["ratings"][0].pop("launch_model")
            else:
                current["ratings"][0]["launch_model"] = change
            path.write_text(json.dumps(current), encoding="utf-8")
            runner, calls = self.make_runner()
            code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
            self.assertEqual((code, rows[0]["reason"]), (1, "route_launch_model_mismatch"))
            self.assertEqual(calls, [])

    def test_dispatch_accepts_matching_launch_model_with_risk_effort(self):
        self._assert_dispatch_risk_effort_launch_model("group/audit-b")

    def test_dispatch_refuses_missing_launch_model_with_risk_effort(self):
        self._assert_dispatch_risk_effort_launch_model(None)

    def _assert_dispatch_risk_effort_launch_model(self, launch_model):
        path = self.config_dir / "routing.json"
        routing = json.loads(path.read_text(encoding="utf-8"))
        rating = routing["ratings"][0]
        rating["effort"] = {"small": "medium", "normal": "high", "high": "xhigh"}
        if launch_model is not None:
            rating["launch_model"] = launch_model
        path.write_text(json.dumps(routing), encoding="utf-8")
        self.intake_plan_claim(item_ref="impl-1")
        self.assertEqual(self.route_node()[0], 0)
        event = next(event for event in Ledger(self.state).read_events() if event["type"] == "route")
        self.assertEqual((event["effort"], event.get("launch_model")), ("medium", launch_model))
        self.set_launch_model("group/audit-b")
        runner, calls = self.make_runner()
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        if launch_model is None:
            self.assertEqual((code, rows[0].get("reason")), (1, "route_launch_model_mismatch"))
            self.assertEqual(calls, [])
        else:
            self.assertEqual(code, 0, rows)
            submit = next(event for event in Ledger(self.state).read_events() if event["type"] == "submit")
            self.assertEqual(submit["launch_model"], launch_model)

    def test_write_ahead_binding_includes_launch_model(self):
        self.set_launch_model("group/audit-b")
        self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
        self.assertEqual(self.route_node()[0], 0)
        runner, _ = self.make_runner()
        self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)[0], 0)
        events = Ledger(self.state).read_events()
        submit = next(event for event in events if event["type"] == "submit")
        submit["launch_model"] = "group/other"
        self.assertEqual(dispatch.find_bound_submit_and_receipt(events, "impl-1", "impl-1", 1, 1, -1, require_write_ahead=True)[-1], "submit_claim_mismatch")

    def set_launch_model(self, value):
        path = self.config_dir / "routing.json"
        routing = json.loads(path.read_text(encoding="utf-8"))
        routing["ratings"][0]["launch_model"] = value
        path.write_text(json.dumps(routing), encoding="utf-8")
        return routing

    def test_invalid_launch_models_refused_on_load_by_rating(self):
        for value in ("unrelated", "GPT-5.4", "other/gpt-5.4", "gpt-5.4 high",
                      "gpt-5.4x", "", None, "group/UPPER", "group/"):
            with self.subTest(value=value):
                self.set_launch_model(value)
                result = route.load_config(config_dir=self.config_dir)
                self.assertIn("invalid_launch_model", result.get("reason", ""))
                self.assertIn("impl-codex", result["reason"])
                self.assertIn("impl-codex", route.preflight_lanes_config(self.config_dir))

    def test_codex_launch_model_without_provider_prefix_is_unqualified(self):
        catalog = self.root / "catalog.json"
        catalog.write_text(
            json.dumps([{"model": "gpt-5.4"}, {"model": "claude-sonnet-4-6"}]),
            encoding="utf-8",
        )
        path = self.config_dir / "routing.json"
        lanes_path = self.config_dir / "lanes.json"
        routing = json.loads(path.read_text(encoding="utf-8"))
        lanes = json.loads(lanes_path.read_text(encoding="utf-8"))

        def written():
            path.write_text(json.dumps(routing), encoding="utf-8")
            lanes_path.write_text(json.dumps(lanes), encoding="utf-8")
            loaded = route.load_config(config_dir=self.config_dir).get("reason", "")
            preflight = route.preflight_lanes_config(self.config_dir, catalog_path=catalog)
            return loaded, preflight

        routing["ratings"][0]["launch_model"] = "gpt-5.4"
        loaded, preflight = written()
        self.assertIn("launch_model_unqualified", loaded)
        self.assertIn("impl-codex", loaded)
        self.assertIn("launch_model_unqualified", preflight or "")
        self.assertIn("impl-codex", preflight or "")

        routing["ratings"][0]["launch_model"] = "auto/codex/gpt-5.4"
        loaded, preflight = written()
        self.assertIn("launch_model_unqualified", loaded)
        self.assertIn("launch_model_unqualified", preflight or "")

        routing["ratings"][0]["launch_model"] = "acme-gw/codex/gpt-5.4"
        loaded, preflight = written()
        self.assertNotIn("launch_model_unqualified", loaded)
        self.assertIsNone(preflight)

        routing["ratings"][0]["launch_model"] = "group/audit-b"
        loaded, preflight = written()
        self.assertNotIn("launch_model_unqualified", loaded)
        self.assertIsNone(preflight)

        routing["ratings"][0].pop("launch_model")
        routing["ratings"][1]["launch_model"] = "claude-sonnet-4-6"
        loaded, preflight = written()
        self.assertNotIn("launch_model_unqualified", loaded)
        self.assertIsNone(preflight)

        routing["ratings"][1].pop("launch_model")
        lanes["lanes"][0]["launch_model"] = "gpt-5.4"
        loaded, preflight = written()
        self.assertIn("launch_model_unqualified", loaded)
        self.assertIn("local_orca_worker", loaded)
        self.assertIn("local_orca_worker", preflight or "")

        lanes["lanes"][0]["launch_model"] = "auto/gpt-5.4"
        loaded, preflight = written()
        self.assertIn("launch_model_unqualified", loaded)
        self.assertIn("local_orca_worker", preflight or "")

        lanes["lanes"][0]["launch_model"] = "acme-gw/codex/gpt-5.4"
        loaded, preflight = written()
        self.assertNotIn("launch_model_unqualified", loaded)
        self.assertIsNone(preflight)

        sample = fixture("R1")
        rating = sample["config"]["routing"]["ratings"][0]
        self.assertEqual(rating["agent"], "codex")
        rating["launch_model"] = rating["model"]
        result = route.route(sample["node"], sample["config"], sample["snapshot"], sample["now"])
        self.assertEqual(result["reason"], "launch_model_unqualified")
        self.assertIn({"cand": rating["id"], "reason": "launch_model_unqualified"}, result["excluded"])

        rating["launch_model"] = "auto/" + rating["model"]
        auto_result = route.route(sample["node"], sample["config"], sample["snapshot"], sample["now"])
        self.assertEqual(auto_result["reason"], "launch_model_unqualified")

        rating["launch_model"] = rating["model"] + "-high"
        sample["config"]["routing"]["disabled_models"] = [{"model": rating["launch_model"], "source": "test"}]
        banned = route.route(sample["node"], sample["config"], sample["snapshot"], sample["now"])
        self.assertEqual(banned["reason"], "invalid_launch_model")

        rating["launch_model"] = "acme-gw/codex/" + rating["model"]
        sample["config"]["routing"].pop("disabled_models")
        qualified = route.route(sample["node"], sample["config"], sample["snapshot"], sample["now"])
        self.assertNotEqual(qualified.get("reason"), "launch_model_unqualified")

    def test_unrelated_bare_codex_launch_does_not_block_other_route_or_dispatch(self):
        sample = fixture("R1")
        sample["config"]["routing"]["ratings"].append({
            "id": "implement-codex",
            "source": "owner line",
            "task_type": "implement",
            "agent": "codex",
            "family": "openai",
            "group": "openai",
            "model": "gpt-5.4",
            "effort": "high",
            "priority": 0,
            "launch_model": "gpt-5.4",
        })
        result = route.route(sample["node"], sample["config"], sample["snapshot"], sample["now"])
        self.assertNotEqual(result.get("reason"), "launch_model_unqualified")
        self.assertEqual(result.get("agent"), "codex")

        path = self.config_dir / "routing.json"
        routing = json.loads(path.read_text(encoding="utf-8"))
        for rating in routing["ratings"]:
            if rating.get("id") == "impl-codex":
                rating["launch_model"] = rating["model"]
        path.write_text(json.dumps(routing), encoding="utf-8")
        claude = {
            "lane": "local_audit", "placement": "local", "agent": "claude",
            "model": "claude-sonnet-4-6", "effort": "high", "account": "acct", "family": "anthropic",
        }
        allowed, err = dispatch._load_allowed_models_by_agent(claude, "review", risk="normal")
        self.assertIsNone(err)
        self.assertIn("claude", allowed)
        untouched, untouched_err = dispatch._load_allowed_models_by_agent(None, None)
        self.assertIsNone(untouched_err)
        self.assertIsNotNone(untouched)
        bare = {
            "lane": "local_orca_worker", "placement": "local", "agent": "codex",
            "model": "gpt-5.4", "effort": "high", "account": "acct", "family": "openai",
            "launch_model": "gpt-5.4",
        }
        blocked, blocked_err = dispatch._load_allowed_models_by_agent(bare, "implement", risk="normal")
        self.assertIsNone(blocked)
        self.assertEqual(blocked_err, "launch_model_unqualified")

    def test_empty_launch_model_parts_are_not_qualified(self):
        self.assertFalse(route._has_provider_prefix("//"))
        self.assertFalse(route._has_provider_prefix("acme-gw//gpt-5.4"))
        self.assertFalse(route._has_provider_prefix("acme-gw/codex/"))
        self.assertTrue(route._has_provider_prefix("acme-gw/codex/gpt-5.4"))
        self.assertTrue(route._has_provider_prefix("group/audit-b"))
        item = route._build_item((
            {"id": "impl-codex", "source": "owner line", "agent": "codex", "family": "openai", "launch_model": "//"},
            {"id": "codex-local", "placement": "local", "entry": "e", "submit_point": "s", "reject_codes": []},
            {"account": "acct"},
            None, "gpt-5.4", "high",
        ))
        self.assertNotIn("launch_model", item)
        catalog = self.root / "catalog.json"
        catalog.write_text(json.dumps([{"model": "gpt-5.4"}, {"model": "claude-sonnet-4-6"}]), encoding="utf-8")
        lanes_path = self.config_dir / "lanes.json"
        lanes = json.loads(lanes_path.read_text(encoding="utf-8"))
        for value in ("//", "acme-gw//gpt-5.4", "acme-gw/codex/"):
            lanes["lanes"][0]["launch_model"] = value
            lanes_path.write_text(json.dumps(lanes), encoding="utf-8")
            preflight = route.preflight_lanes_config(self.config_dir, catalog_path=catalog)
            self.assertIn("launch_model_unqualified", preflight or "", value)
        lanes["lanes"][0]["launch_model"] = "acme-gw/codex/gpt-5.4"
        lanes_path.write_text(json.dumps(lanes), encoding="utf-8")
        self.assertIsNone(route.preflight_lanes_config(self.config_dir, catalog_path=catalog))

    def test_launch_model_validation_at_dispatch_boundary(self):
        models = {"codex": ("gpt-5.4",)}
        for value in ("gpt-5.4", "gpt-5.4-high", "group/audit-b"):
            with self.subTest(value=value):
                dispatch = local_tests._make_valid_dispatch(launch_model=value)
                self.assertEqual(exec_local.validate_dispatch(dispatch, allowed_models_by_agent=models).launch_model, value)
        for value in ("gpt-5.4x", "other", "group/UPPER", "", None):
            with self.subTest(value=value):
                dispatch = local_tests._make_valid_dispatch(launch_model=value)
                with self.assertRaises(exec_local.ExecLocalError) as error:
                    exec_local.validate_dispatch(dispatch, allowed_models_by_agent=models)
                self.assertEqual(error.exception.code, "invalid_launch_model")

    def test_review_plan_retains_second_reviewer_launch_model(self):
        result = {"second_reviewer": {"model": "gpt-5.4", "launch_model": "group/audit-b"}}
        plan = json.loads(cli._review_plan_from_route_result(result))
        self.assertEqual(plan["second_reviewer"], result["second_reviewer"])

    def test_local_launch_and_receipt(self):
        for value in (None, "group/audit-b"):
            with self.subTest(value=value):
                if value is not None:
                    self.set_launch_model(value)
                self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
                code, rows, _ = self.route_node()
                self.assertEqual(code, 0, rows)
                decision = rows[0]["decision"]
                self.assertEqual(decision["model"], "gpt-5.4")
                self.assertEqual(decision.get("launch_model"), value)
                runner, calls = self.make_runner()
                code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
                self.assertEqual(code, 0, rows)
                argv = next(cmd for cmd, _ in calls if cmd[:3] == ["orca", "orchestration", "worker-start"])
                self.assertEqual(argv[argv.index("--model") + 1], value or "gpt-5.4")
                self._commit_worktree_change(rows[0]["worktree_path"])
                self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
                code, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
                self.assertEqual(code, 0, rows)
                events = Ledger(self.state).read_events()
                for kind in ("route", "submit", "receipt"):
                    event = next(event for event in events if event["type"] == kind)
                    self.assertEqual(event["model"], "gpt-5.4")
                    self.assertEqual(event.get("launch_model"), value)
                    if value is None:
                        self.assertNotIn("launch_model", event)
                self.tearDown()
                self.setUp()

    def test_catalog_and_keyallow_use_catalog_model(self):
        routing = self.set_launch_model("group/audit-b")
        self.assertIsNone(policy.validate_routing_catalog(routing, catalog_models={"gpt-5.4", "claude-sonnet-4-6"}))
        catalog = self.root / "catalog.json"
        catalog.write_text(json.dumps([{"model": "gpt-5.4"}, {"model": "claude-sonnet-4-6"}]), encoding="utf-8")
        self.assertIsNone(route.preflight_lanes_config(self.config_dir, catalog_path=catalog))
        catalog.write_text(json.dumps([{"model": "group/audit-b"}, {"model": "claude-sonnet-4-6"}]), encoding="utf-8")
        self.assertIn("impl-codex:gpt-5.4", route.preflight_lanes_config(self.config_dir, catalog_path=catalog))
        lanes = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
        self.assertEqual(keyallow.rated_models_from_config(routing, lanes)["codex"], ("gpt-5.4",))
        self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
        with patch("workro.cli.keyallow.make_key_allow_provider", wraps=__import__("workro.keyallow", fromlist=["make_key_allow_provider"]).make_key_allow_provider) as provider:
            code, rows, _ = self.route_node()
        self.assertEqual(code, 0, rows)
        self.assertEqual(provider.call_args.kwargs["routing_cfg"]["ratings"][0]["model"], "gpt-5.4")
        self.assertEqual(rows[0]["decision"]["model"], "gpt-5.4")

    def test_local_non_repo_launch(self):
        for value in ("group/audit-b", "grok-4-high"):
            with self.subTest(value=value), config_test_dir() as directory:
                harness = local_tests._FakeEnv(Path(directory))
                runner = local_tests._make_fake_runner(harness)
                dispatch = local_tests._make_valid_dispatch(exec_local.LANE_NON_REPO, launch_model=value)
                result = exec_local.execute_local(dispatch, ledger=harness.ledger, runner=runner,
                                                  config_dir=harness.config_dir, now=1700000000.0)
                self.assertEqual(result.status, "completed")
                argv = next(call["argv"] for call in runner.calls if call["argv"][0] == str(harness.non_repo_script))
                self.assertEqual(argv[argv.index("--model") + 1], value)
                for event in harness.ledger.read_events():
                    if event["type"] in ("submit", "receipt"):
                        self.assertEqual((event["model"], event["launch_model"]), ("grok-4", value))

    def test_valid_launch_model_refuses_placeholders_and_fast_in_group_and_suffix(self):
        for placeholder in ("auto", "fast", "default", "inherit"):
            with self.subTest(placeholder=placeholder):
                self.assertFalse(valid_launch_model(placeholder, placeholder))
                self.assertFalse(valid_launch_model(placeholder, "gpt-5.4"))
        for fast_value in ("gpt-5.4-fast", "gpt-5.4-fast-1", "gpt-5.4-myfast",
                           "group/fast", "group/audit-fast", "group/fast-1"):
            with self.subTest(fast_value=fast_value):
                self.assertFalse(valid_launch_model(fast_value, "gpt-5.4"))

    def test_valid_launch_model_pins_group_interior_double_dash(self):
        # Pin current valid_launch_model behaviour: the group/ regex allows interior double dashes (--).
        self.assertTrue(valid_launch_model("group/a--b", "gpt-5.4"))
        self.assertFalse(valid_launch_model("gpt-5.4--x", "gpt-5.4"))
        self.assertFalse(valid_launch_model("group/--", "gpt-5.4"))
        self.assertFalse(valid_launch_model("group/a-", "gpt-5.4"))

    def test_exec_local_rejects_disabled_and_malformed_disabled_models_launch_model(self):
        models = {"codex": ("gpt-5.4",)}
        with config_test_dir() as directory:
            explicit_cfg = Path(os.path.realpath(directory))
            routing = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
            routing["disabled_models"] = [
                {"model": "gpt-5.4-high", "source": "test"},
                {"model": "group/audit-b", "source": "test"},
            ]
            (explicit_cfg / "routing.json").write_text(json.dumps(routing), encoding="utf-8")
            for value in ("gpt-5.4-high", "group/audit-b"):
                with self.subTest(disabled=value):
                    with self.assertRaises(exec_local.ExecLocalError) as error:
                        exec_local.validate_dispatch(
                            local_tests._make_valid_dispatch(launch_model=value),
                            allowed_models_by_agent=models,
                            config_dir=explicit_cfg,
                        )
                    self.assertEqual(error.exception.code, "invalid_launch_model")
            routing["disabled_models"] = "malformed"
            (explicit_cfg / "routing.json").write_text(json.dumps(routing), encoding="utf-8")
            with self.assertRaises(exec_local.ExecLocalError) as error:
                exec_local.validate_dispatch(
                    local_tests._make_valid_dispatch(launch_model="gpt-5.4-high"),
                    allowed_models_by_agent=models,
                    config_dir=explicit_cfg,
                )
            self.assertEqual(error.exception.code, "invalid_launch_model")

    def test_claim_submit_keys_detects_missing_or_added_launch_model(self):
        self.set_launch_model("group/audit-b")
        self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
        self.assertEqual(self.route_node()[0], 0)
        runner, _ = self.make_runner()
        self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)[0], 0)
        base_events = Ledger(self.state).read_events()
        self.assertIsNone(
            dispatch.find_bound_submit_and_receipt(base_events, "impl-1", "impl-1", 1, 1, -1, require_write_ahead=True)[-1]
        )
        for mode in ("changed", "dropped_from_submit", "added_to_submit"):
            with self.subTest(mode=mode):
                events = json.loads(json.dumps(base_events))
                wa = next(ev for ev in events if exec_local._is_write_ahead_claim(ev))
                sub = next(ev for ev in events if ev["type"] == "submit")
                if mode == "changed":
                    sub["launch_model"] = "group/other"
                elif mode == "dropped_from_submit":
                    sub.pop("launch_model")
                else:
                    wa.pop("launch_model")
                self.assertEqual(
                    dispatch.find_bound_submit_and_receipt(events, "impl-1", "impl-1", 1, 1, -1, require_write_ahead=True)[-1],
                    "submit_claim_mismatch",
                )

    def test_dispatch_refuses_unmatched_rating_and_added_rating_launch_model(self):
        self.set_launch_model("group/audit-b")
        self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
        self.assertEqual(self.route_node()[0], 0)
        path = self.config_dir / "routing.json"
        routing = json.loads(path.read_text(encoding="utf-8"))
        routing["ratings"][0]["effort"] = "medium"
        path.write_text(json.dumps(routing), encoding="utf-8")
        runner, calls = self.make_runner()
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["reason"]), (1, "route_launch_model_mismatch"))
        self.assertEqual(calls, [])

        self.tearDown()
        self.setUp()
        self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
        self.assertEqual(self.route_node()[0], 0)
        self.set_launch_model("group/audit-b")
        runner, calls = self.make_runner()
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["reason"]), (1, "route_launch_model_mismatch"))
        self.assertEqual(calls, [])

    def test_ledger_append_rejects_invalid_launch_model_and_accepts_valid(self):
        validate_event({"type": "route", "model": "gpt-5.4", "launch_model": "group/audit-b"})
        validate_event({"type": "submit", "model": "gpt-5.4", "launch_model": "gpt-5.4-high"})
        ledger = Ledger(self.state)
        for kind in ("claim", "route", "submit", "receipt"):
            for value in ("unrelated", "gpt-5.4-fast", "auto", "group/fast"):
                with self.subTest(kind=kind, value=value), self.assertRaises(LedgerError):
                    ledger.append({"type": kind, "model": "gpt-5.4", "launch_model": value})
        with self.assertRaises(LedgerError):
            ledger.append({"type": "submit", "launch_model": "group/audit-b"})
        self.assertEqual(ledger.read_events(), [])

    def test_valid_launch_model_qualified_accepts_and_rejects_shapes(self):
        for value, model in (
            ("acme-gw/codex/gpt-6.2-sol", "gpt-6.2-sol"),
            ("acme-gw/codex/gpt-6.2-sol-high", "gpt-6.2-sol"),
            ("acme-gw/agy-cli/gemini-4-neon-high.2", "gemini-4-neon"),
            ("a/b/gpt-6.2-sol", "gpt-6.2-sol"),
            ("a" * 63 + "/" + "b" * 63 + "/gpt-6.2-sol", "gpt-6.2-sol"),
            ("gpt-6.2-sol", "gpt-6.2-sol"),
            ("gpt-6.2-sol-high", "gpt-6.2-sol"),
            ("group/audit-b", "gpt-6.2-sol"),
        ):
            with self.subTest(valid=value):
                self.assertTrue(valid_launch_model(value, model))

        invalid_cases = (
            # Fewer or more than three segments
            "acme-gw/gpt-6.2-sol",
            "codex/gpt-6.2-sol",
            "acme-gw/codex/extra/gpt-6.2-sol",
            "acme-gw/codex/group/audit-b",
            # Empty segments
            "/codex/gpt-6.2-sol",
            "acme-gw//gpt-6.2-sol",
            "acme-gw/codex/",
            "acme-gw/codex/gpt-6.2-sol/",
            "//",
            # Forbidden tokens / group/ inside qualified form
            "auto/codex/gpt-6.2-sol",
            "acme-gw/auto/gpt-6.2-sol",
            "acme-gw/codex/auto",
            "default/codex/gpt-6.2-sol",
            "acme-gw/default/gpt-6.2-sol",
            "acme-gw/codex/default",
            "inherit/codex/gpt-6.2-sol",
            "acme-gw/inherit/gpt-6.2-sol",
            "acme-gw/codex/inherit",
            "group/codex/gpt-6.2-sol",
            "acme-gw/group/gpt-6.2-sol",
            # Anything with "fast"
            "fast/codex/gpt-6.2-sol",
            "acme-fast/codex/gpt-6.2-sol",
            "acme-gw/fast/gpt-6.2-sol",
            "acme-gw/codex-fast/gpt-6.2-sol",
            "acme-gw/codex/gpt-6.2-sol-fast",
            "acme-gw/codex/gpt-6.2-sol-myfast",
            # Uppercase
            "Acme-gw/codex/gpt-6.2-sol",
            "acme-gw/Codex/gpt-6.2-sol",
            "acme-gw/codex/GPT-6.2-sol",
            # Whitespace
            " acme-gw/codex/gpt-6.2-sol",
            "acme-gw/codex/gpt-6.2-sol ",
            "acme-gw/codex/gpt-6.2-sol\n",
            "acme-gw/ codex/gpt-6.2-sol",
            "acme-gw/codex/gpt-6.2-sol\t",
            # Bad prefix/provider token syntax or length > 63
            "-gw/codex/gpt-6.2-sol",
            "acme-gw/-codex/gpt-6.2-sol",
            "acme.gw/codex/gpt-6.2-sol",
            "acme_gw/codex/gpt-6.2-sol",
            "a" * 64 + "/codex/gpt-6.2-sol",
            "acme-gw/" + "b" * 64 + "/gpt-6.2-sol",
            # Launch segment does not match rating model
            "acme-gw/codex/other-model",
            "acme-gw/codex/gpt-6.2-sol-",
            "acme-gw/codex/gpt-6.2-sol--x",
            "acme-gw/codex/gpt-6.2-solx",
        )
        for value in invalid_cases:
            with self.subTest(invalid=value):
                self.assertFalse(valid_launch_model(value, "gpt-6.2-sol"))
        for bad_model in ("auto", "fast", "default", "inherit"):
            with self.subTest(bad_model=bad_model):
                self.assertFalse(valid_launch_model(f"acme-gw/codex/{bad_model}", bad_model))
                self.assertFalse(valid_launch_model(f"acme-gw/codex/{bad_model}-1", bad_model))

    def test_ledger_and_dispatch_consume_route_accept_qualified_launch_model(self):
        qualified = "acme-gw/codex/gpt-6.2-sol"
        qualified_suffix = "acme-gw/codex/gpt-6.2-sol-high"
        ledger = Ledger(self.state)
        for kind in ("route", "submit", "receipt"):
            for value in (qualified, qualified_suffix):
                with self.subTest(kind=kind, value=value):
                    ledger.append({"type": kind, "model": "gpt-6.2-sol", "launch_model": value})
        self.assertEqual(len(ledger.read_events()), 6)
        for bad in (
            "acme-gw/gpt-6.2-sol",
            "acme-gw/codex/extra/gpt-6.2-sol",
            "auto/codex/gpt-6.2-sol",
            "Acme-gw/codex/gpt-6.2-sol",
            "acme-gw/codex/gpt-6.2-sol-fast",
            "group/codex/gpt-6.2-sol",
        ):
            with self.subTest(bad=bad), self.assertRaises(LedgerError):
                validate_event({"type": "submit", "model": "gpt-6.2-sol", "launch_model": bad})

        event = {
            "type": "route", "node": "node", "fence": 1, "lane": "local_orca_worker",
            "placement": "local", "agent": "codex", "model": "gpt-6.2-sol",
            "effort": "high", "account": "acct", "family": "openai",
            "launch_model": qualified,
        }
        _, _, consumed, err = dispatch._consume_route([{}, event], "node", 1, 0, {})
        self.assertIsNone(err)
        self.assertEqual(consumed["launch_model"], qualified)
        for bad in ("acme-gw/gpt-6.2-sol", "auto/codex/gpt-6.2-sol", "acme-gw/codex/gpt-6.2-sol-fast"):
            with self.subTest(consume_bad=bad):
                bad_event = dict(event, launch_model=bad)
                self.assertEqual(dispatch._consume_route([{}, bad_event], "node", 1, 0, {})[-1], "invalid_launch_model")

    def test_qualified_launch_model_config_validation_prefix_and_provider(self):
        models = {"codex": ("gpt-5.4",), "claude": ("claude-sonnet-4-6",)}
        with config_test_dir() as directory:
            cfg = Path(os.path.realpath(directory))
            routing = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
            lanes = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
            lanes["lanes"].append({
                "id": "agy-claude",
                "agent": "claude",
                "account_lane": "agy",
                "placement": "local",
                "priority": 2,
                "key": "gateway",
                "status": "live",
                "entry": "orca orchestration worker-start",
                "submit_point": "orca_worker_start_invoked",
                "reject_codes": [17, "REJECTED_PREFLIGHT"],
            })
            (cfg / "routing.json").write_text(json.dumps(routing), encoding="utf-8")
            (cfg / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")

            # Missing config.json / keyallow-map.json: existing forms still work, qualified rejected.
            for legacy in ("gpt-5.4", "gpt-5.4-high", "group/audit-b"):
                rec = exec_local.validate_dispatch(
                    local_tests._make_valid_dispatch(launch_model=legacy),
                    allowed_models_by_agent=models,
                    config_dir=cfg,
                )
                self.assertEqual(rec.launch_model, legacy)
            with self.assertRaises(exec_local.ExecLocalError) as error:
                exec_local.validate_dispatch(
                    local_tests._make_valid_dispatch(launch_model="acme-gw/codex/gpt-5.4"),
                    allowed_models_by_agent=models,
                    config_dir=cfg,
                )
            self.assertEqual(error.exception.code, "invalid_launch_model")

            # Configure gateway_prefix only (missing keyallow-map.json): qualified still rejected.
            (cfg / "config.json").write_text(json.dumps({"gateway_prefix": "acme-gw"}), encoding="utf-8")
            with self.assertRaises(exec_local.ExecLocalError) as error:
                exec_local.validate_dispatch(
                    local_tests._make_valid_dispatch(launch_model="acme-gw/codex/gpt-5.4"),
                    allowed_models_by_agent=models,
                    config_dir=cfg,
                )
            self.assertEqual(error.exception.code, "invalid_launch_model")

            # Configure keyallow-map.json: matching prefix + lane provider accepted.
            (cfg / "keyallow-map.json").write_text(
                json.dumps({"lanes": {"codex": "codex", "agy": "agy-cli", "claude": "anthropic"}}),
                encoding="utf-8",
            )
            for valid_q in ("acme-gw/codex/gpt-5.4", "acme-gw/codex/gpt-5.4-high"):
                rec = exec_local.validate_dispatch(
                    local_tests._make_valid_dispatch(launch_model=valid_q),
                    allowed_models_by_agent=models,
                    config_dir=cfg,
                )
                self.assertEqual(rec.launch_model, valid_q)

            # Direct _validate_launch_model requires lane/agent context for qualified form.
            exec_local._validate_launch_model("acme-gw/codex/gpt-5.4", "gpt-5.4", cfg, lane="codex")
            with self.assertRaises(exec_local.ExecLocalError) as error:
                exec_local._validate_launch_model("acme-gw/codex/gpt-5.4", "gpt-5.4", cfg)
            self.assertEqual(error.exception.code, "invalid_launch_model")

            # Wrong prefix and wrong provider rejected.
            for rejected_q in ("other-gw/codex/gpt-5.4", "acme-gw/openai/gpt-5.4", "acme-gw/anthropic/gpt-5.4"):
                with self.subTest(rejected=rejected_q), self.assertRaises(exec_local.ExecLocalError) as error:
                    exec_local.validate_dispatch(
                        local_tests._make_valid_dispatch(launch_model=rejected_q),
                        allowed_models_by_agent=models,
                        config_dir=cfg,
                    )
                self.assertEqual(error.exception.code, "invalid_launch_model")

            # Lane with distinct account_lane (agy-claude -> agy -> agy-cli) enforces agy-cli, not anthropic.
            agy_claude_dispatch = local_tests._make_valid_dispatch(
                lane="agy-claude",
                node_type="implement",
                agent="claude",
                model="claude-sonnet-4-6",
                family="anthropic",
                launch_model="acme-gw/agy-cli/claude-sonnet-4-6",
            )
            rec = exec_local.validate_dispatch(agy_claude_dispatch, allowed_models_by_agent=models, config_dir=cfg)
            self.assertEqual(rec.launch_model, "acme-gw/agy-cli/claude-sonnet-4-6")
            with self.assertRaises(exec_local.ExecLocalError) as error:
                exec_local.validate_dispatch(
                    dict(agy_claude_dispatch, launch_model="acme-gw/anthropic/claude-sonnet-4-6"),
                    allowed_models_by_agent=models,
                    config_dir=cfg,
                )
            self.assertEqual(error.exception.code, "invalid_launch_model")

            # Disabled base launch model inside qualified form is rejected.
            routing["disabled_models"] = [{"model": "gpt-5.4-high", "source": "test"}]
            (cfg / "routing.json").write_text(json.dumps(routing), encoding="utf-8")
            with self.assertRaises(exec_local.ExecLocalError) as error:
                exec_local.validate_dispatch(
                    local_tests._make_valid_dispatch(launch_model="acme-gw/codex/gpt-5.4-high"),
                    allowed_models_by_agent=models,
                    config_dir=cfg,
                )
            self.assertEqual(error.exception.code, "invalid_launch_model")

    def test_qualified_launch_model_local_dispatch_argv_and_rejections(self):
        (self.config_dir / "config.json").write_text(
            json.dumps({"gateway_prefix": "acme-gw"}),
            encoding="utf-8",
        )
        (self.config_dir / "keyallow-map.json").write_text(
            json.dumps({"lanes": {"codex": "codex", "claude": "anthropic"}}),
            encoding="utf-8",
        )
        for value in ("acme-gw/codex/gpt-5.4", "acme-gw/codex/gpt-5.4-high"):
            with self.subTest(value=value):
                self.set_launch_model(value)
                self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
                code, rows, _ = self.route_node()
                self.assertEqual(code, 0, rows)
                self.assertEqual(rows[0]["decision"]["model"], "gpt-5.4")
                self.assertEqual(rows[0]["decision"]["launch_model"], value)
                runner, calls = self.make_runner()
                code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
                self.assertEqual(code, 0, rows)
                argv = next(cmd for cmd, _ in calls if cmd[:3] == ["orca", "orchestration", "worker-start"])
                self.assertEqual(argv[argv.index("--model") + 1], value)
                self._commit_worktree_change(rows[0]["worktree_path"])
                self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
                code, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
                self.assertEqual(code, 0, rows)
                events = Ledger(self.state).read_events()
                for kind in ("route", "submit", "receipt"):
                    event = next(event for event in events if event["type"] == kind)
                    self.assertEqual((event["model"], event["launch_model"]), ("gpt-5.4", value))
                self.tearDown()
                self.setUp()
                (self.config_dir / "config.json").write_text(
                    json.dumps({"gateway_prefix": "acme-gw"}),
                    encoding="utf-8",
                )
                (self.config_dir / "keyallow-map.json").write_text(
                    json.dumps({"lanes": {"codex": "codex", "claude": "anthropic"}}),
                    encoding="utf-8",
                )

        # Wrong prefix or wrong provider fails closed at dispatch boundary without launching worker.
        for bad_value in ("other-gw/codex/gpt-5.4", "acme-gw/openai/gpt-5.4"):
            with self.subTest(bad_dispatch=bad_value):
                self.set_launch_model(bad_value)
                self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
                code, rows, _ = self.route_node()
                self.assertEqual(code, 0, rows)
                runner, calls = self.make_runner()
                code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
                self.assertEqual((code, rows[0]["reason"]), (1, "invalid_launch_model"))
                self.assertEqual(calls, [])
                self.tearDown()
                self.setUp()
                (self.config_dir / "config.json").write_text(
                    json.dumps({"gateway_prefix": "acme-gw"}),
                    encoding="utf-8",
                )
                (self.config_dir / "keyallow-map.json").write_text(
                    json.dumps({"lanes": {"codex": "codex", "claude": "anthropic"}}),
                    encoding="utf-8",
                )

    def test_cli_route_of_claude_review_ignores_bare_codex_implement_rating(self):
        split = [
            impl_node("impl-1", ["src/app.py"], plan_sha=self.PLAN_SHA),
            review_node("rev-1", ["impl-1"], review_of="impl-1", writer=verified_writer()),
        ]
        self.intake_plan_claim(item_ref="item-bare-impl", draft_split=split)
        self.assertEqual(self.route_node("impl-1")[0], 0)
        runner, _ = self.make_runner()
        dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(dcode, 0, drows)
        self._commit_worktree_change(drows[0]["worktree_path"])
        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[0], 0)
        next_code, next_rows, _ = self.invoke("next")
        self.assertEqual((next_code, next_rows[0]["node"]), (0, "rev-1"))
        self.set_launch_model("gpt-5.4")
        loaded = route.load_config(config_dir=self.config_dir)
        self.assertIn("launch_model_unqualified", loaded.get("reason", ""))
        self.assertIn("impl-codex", loaded["reason"])
        code, rows, err = self.route_node("rev-1")
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0]["decision"]["agent"], "claude")

    def test_lane_agent_list_is_rejected_by_lane_validation(self):
        sample = fixture("R1")
        lanes = sample["config"]["lanes"]["lanes"]
        lanes[0] = dict(lanes[0], agent=[])
        result = route.route(sample["node"], sample["config"], sample["snapshot"], sample["now"])
        self.assertEqual(result["reason"], "invalid_lanes_config")


class RemoteLaunchModelTests(CliFlowMixin, unittest.TestCase):
    _configure_remote_env = remote_tests.RemoteDispatchAdapterBase._configure_remote_env

    def fresh_snapshot(self):
        snap = super().fresh_snapshot()
        snap["remote_load"] = {"host": "remote-a", "state": "ok", "load_1m": 0.5,
                               "taken_at": snap["taken_at"], "reason": None}
        return snap

    def setUp(self) -> None:
        super().setUp()
        self.ssh_bin = self.root / "fake_ssh_bin"
        self.ssh_bin.mkdir(exist_ok=True)
        fake_ssh = self.ssh_bin / "ssh"
        fake_ssh.write_text(
            '#!/bin/sh\nfor arg do command=$arg; done\nexec /bin/sh -c "$command"\n',
            encoding="utf-8",
        )
        fake_ssh.chmod(0o700)
        self._path_patch = patch.dict(
            os.environ,
            {"PATH": f"{self.ssh_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
        )
        self._path_patch.start()
        self.default_worktree = f"id:wt-1::{self.repo_dir}"

    def tearDown(self) -> None:
        path_patch = getattr(self, "_path_patch", None)
        if path_patch is not None:
            path_patch.stop()
            self._path_patch = None
        super().tearDown()

    def test_remote_rejects_invalid_and_secret_launch_models(self):
        self._configure_remote_env()
        raw = local_tests._make_valid_dispatch()
        raw["base_sha"] = self.base_sha
        record = exec_local.validate_dispatch(raw, allowed_models_by_agent={"codex": ("gpt-5.4",)})
        for value, reason in (("gpt-5.4--x", "invalid_launch_model"), ("unrelated", "invalid_launch_model"), ("group/sk-" + "synthsecret1234567890", "secret_in_argv")):
            with self.subTest(value=value):
                result = remote_tests.remote_dispatch.execute_remote(replace(record, launch_model=value), placement="vm_pro", ledger=Ledger(self.state), config_dir=self.config_dir, runner=lambda *args, **kwargs: None)
                self.assertEqual((result.status, result.reason), ("rejected", reason))
                self.assertEqual(Ledger(self.state).read_events(), [])

    def test_remote_rejects_disabled_launch_model(self):
        self._configure_remote_env()
        path = self.config_dir / "routing.json"
        routing = json.loads(path.read_text(encoding="utf-8"))
        routing["disabled_models"] = [{"model": "gpt-5.4-high", "source": "test"}]
        path.write_text(json.dumps(routing), encoding="utf-8")
        record = exec_local.validate_dispatch(local_tests._make_valid_dispatch(), allowed_models_by_agent={"codex": ("gpt-5.4",)})
        result = remote_tests.remote_dispatch.execute_remote(replace(record, launch_model="gpt-5.4-high"), placement="vm_pro", ledger=Ledger(self.state), config_dir=self.config_dir)
        self.assertEqual((result.status, result.reason), ("rejected", "invalid_launch_model"))
        self.assertEqual(Ledger(self.state).read_events(), [])

    def test_remote_secret_in_argv_blocks_secret_launch_model_without_running(self):
        self._configure_remote_env()
        raw = local_tests._make_valid_dispatch()
        raw["base_sha"] = self.base_sha
        record = exec_local.validate_dispatch(raw, allowed_models_by_agent={"codex": ("gpt-5.4",)})
        calls = []

        def spy_runner(argv, **kwargs):
            calls.append(list(argv))
            return (0, "TERMINAL=term-x\nBRANCH=workro/x\n", "")

        secret_launch = "group/sk-" + "synthsecret1234567890"
        result = remote_tests.remote_dispatch.execute_remote(
            replace(record, launch_model=secret_launch),
            placement="vm_pro",
            ledger=Ledger(self.state),
            config_dir=self.config_dir,
            runner=spy_runner,
        )
        self.assertEqual((result.status, result.reason), ("rejected", "secret_in_argv"))
        self.assertIsNone(result.spec_file)
        self.assertEqual(calls, [])
        self.assertEqual(Ledger(self.state).read_events(), [])

    def test_remote_launch_and_collected_receipt(self):
        for value in (None, "group/audit-b"):
            with self.subTest(value=value):
                self.fake_log = self.root / "fake_calls.log"
                self._configure_remote_env()
                if value is not None:
                    path = self.config_dir / "routing.json"
                    routing = json.loads(path.read_text(encoding="utf-8"))
                    routing["ratings"][0]["launch_model"] = value
                    path.write_text(json.dumps(routing), encoding="utf-8")
                self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
                code, rows, _ = self.route_node()
                self.assertEqual(code, 0, rows)
                env = {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok",
                       "FAKE_TERMINAL": "term-launch", "FAKE_BRANCH": "workro/impl-1",
                       "FAKE_WAIT_RC": "0", "FAKE_WAIT_COMMIT": remote_tests._SYNTH_COMMIT}
                with patch.dict(os.environ, env):
                    code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                    self.assertEqual(code, 0, rows)
                    code, rows, _ = self.invoke("collect", "impl-1")
                    self.assertEqual(code, 0, rows)
                argv = remote_tests._parse_fake_log(self.fake_log)[0]["argv"]
                self.assertEqual(argv[argv.index("--model") + 1], value or "gpt-5.4")
                for kind in ("route", "submit", "receipt"):
                    event = next(event for event in Ledger(self.state).read_events() if event["type"] == kind)
                    self.assertEqual(event["model"], "gpt-5.4")
                    self.assertEqual(event.get("launch_model"), value)
                    if value is None:
                        self.assertNotIn("launch_model", event)
                self.tearDown()
                self.setUp()
