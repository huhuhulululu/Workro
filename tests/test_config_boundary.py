import subprocess
import hashlib
import builtins
import json
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from tests import config_test_dir

from workro import exec_local, keyallow, readings, route
from workro.policy import ConfigFileError, load_json_config
from workro.schema import ROUTING, unique_object, validate


EXAMPLES = Path(__file__).resolve().parents[1] / "config"


class CommittedExamplesTest(unittest.TestCase):
    def test_committed_example_bytes_match_reviewed_sha256(self):
        expected = {
            "accept-policy.example.json": "e0a723ff9805a8d1c17db8e5dc8335e997b157afbfb006621c4d4d73760d2004",
            "capacity.example.json": "315e690448e54cb4812834bc4a291e72f42a783dff6722251efea72c36bec959",
            "lanes.json": "82c13196121b7a2668f4f7bc4a1932f189255ec5fec6f3a9b748ca7a7817690f",
            "live-board.example.json": "88b1c8c024d92dbdda5fb765743f3ce08c3c6c8b61187d486b273a89abbf20a0",
            "limits.json": "4e10ea0a02e616160d1b1aa0f07f468dc569f6dcdc67a9cb03a9917f28f2b833",
            "local-exec.example.json": "a7bf21f58aa931bbd4cf9c2fc097a6ee8a78aef6106231200c8ff46dd29743e9",
            "repo-policy.json": "d507b9cec10d0bf598b699e1f5956674a2bfe1df3c6d5b1816be823a43dbde83",
            "routing.json": "778651ecba8def99c704a47c21b720c5ac637066c4573d28519d02b6514a5db0",
        }
        self.assertEqual({p.name for p in EXAMPLES.glob("*.json")}, expected.keys())
        for name, digest in expected.items():
            with self.subTest(example=name):
                self.assertEqual(hashlib.sha256((EXAMPLES / name).read_bytes()).hexdigest(), digest)

    def test_lanes_example_has_no_live_or_direct_lane(self):
        with config_test_dir() as tmp:
            lanes = load_json_config("lanes.json", config_dir=tmp, example_dir=EXAMPLES,
                                     fallback_to_example=True)
        self.assertTrue(lanes["lanes"])
        for lane in lanes["lanes"]:
            with self.subTest(lane=lane["id"]):
                self.assertNotEqual(lane.get("status"), "live")
                self.assertNotEqual(lane.get("key"), "direct")

    def test_routing_example_has_no_egress_fields_paid_register_members_or_allowed_paid_rating(self):
        routing = json.loads((EXAMPLES / "routing.json").read_text(), object_pairs_hook=unique_object)
        # ROUTING excludes repo and stage authorization fields, which are the
        # only inputs to may_egress besides node facts. Paid choice requires
        # both a paid account registration and trusted subscription members.
        self.assertTrue(validate(routing, ROUTING))
        self.assertLessEqual(routing.keys(), {
            "disabled_models", "agent_placement_bans", "native_cloud_local_ban", "groups", "group_sources",
            "group_members", "account_windows", "ratings", "paid_accounts",
            "tier_table", "paid_allow", "model_family",
        })
        paid_groups = set(routing.get("paid_accounts", {}))
        for rating in routing["ratings"]:
            self.assertFalse(route.is_allowed_rating_source(rating["source"], rating["model"], rating["effort"]["normal"])
                             and rating["group"] in paid_groups, rating["id"])
        self.assertNotIn("paid_accounts", routing)
        self.assertEqual(routing["group_members"], {})

    def test_limits_example_never_exceeds_each_committed_maximum(self):
        maxima = {
            "freshness_s": 600, "local_workers": [2, 3], "external_procs": 12,
            "vm_running": [2, 3], "vm_stagger_s": [30, 60], "vm_cooldown_s": 600,
            "vm_breaker_s": 3600, "pending_reviews": 3, "stack_depth": 1,
            "agy_claude_5h_percent": 30,
            "remote_host_load_max": {"writer": 3, "review": 4},
            "plane_caps": {"cloud": 3, "remote": 3, "vm": 3, "local": 3},
        }
        limits = json.loads((EXAMPLES / "limits.json").read_text(), object_pairs_hook=unique_object)
        self.assertEqual(limits.keys(), maxima.keys() | {"placement_exec_host"})
        for name, ceiling in maxima.items():
            with self.subTest(limit=name):
                value = limits[name]["value"]
                if isinstance(ceiling, list):
                    self.assertIsInstance(value, list)
                    self.assertEqual(len(value), len(ceiling))
                    pairs = zip(value, ceiling)
                elif isinstance(ceiling, dict):
                    self.assertEqual(value.keys(), ceiling.keys())
                    pairs = [(value[key], maximum) for key, maximum in ceiling.items()]
                else:
                    pairs = [(value, ceiling)]
                for actual, maximum in pairs:
                    self.assertIs(type(actual), int)
                    self.assertLessEqual(actual, maximum)


class LocalConfigBoundaryTest(unittest.TestCase):
    def test_limits_reject_non_integer_thresholds_and_expand_home(self):
        with config_test_dir() as tmp, patch.dict(os.environ, {"HOME": tmp}):
            path = Path(tmp) / "limits.json"
            for number in (12.5, 12.0, True, "12"):
                with self.subTest(number=number):
                    path.write_text(json.dumps({"freshness_s": {"value": number}}), encoding="utf-8")
                    limits = readings.load_limits(Path("~/limits.json"))
                    self.assertFalse(limits["valid"])
                    self.assertEqual(limits["reason"], "invalid threshold in limits.json")
            path.write_text(
                json.dumps({
                    "freshness_s": {"value": 12},
                    "local_workers": {"value": [2, 3]},
                    "external_procs": {"value": 12},
                }),
                encoding="utf-8",
            )
            loaded = readings.load_limits(Path("~/limits.json"))
            self.assertTrue(loaded["valid"])
            self.assertEqual(loaded["freshness_s"], 12)
            with patch("workro.policy.open", wraps=builtins.open, create=True) as opens:
                runner = Mock(return_value=(0, ""))
                exec_local.check_local_saturation(runner, limits_path="~/limits.json",
                                                readings_map_path="~/readings-map.json")
            self.assertGreater(runner.call_count, 0)
            self.assertEqual([call.args[0].name for call in opens.call_args_list],
                             ["limits.json", "readings-map.json"])

    def test_invalid_readings_map_blocks_collectors_and_local_capacity(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            path = root / "readings-map.json"
            limits = root / "limits.json"
            limits.write_text(
                json.dumps({
                    "freshness_s": {"value": 600},
                    "local_workers": {"value": [2, 3]},
                    "external_procs": {"value": 12},
                }),
                encoding="utf-8",
            )
            target = root / "map-target.json"
            target.write_text('{"lanes":{"codex":"group-a"}}', encoding="utf-8")
            runner = Mock(side_effect=AssertionError("unexpected collector invocation"))
            provider = Mock(side_effect=AssertionError("unexpected key allow invocation"))
            for reason in ("symlink rejected", "unreadable", "invalid schema"):
                with self.subTest(reason=reason):
                    if reason == "symlink rejected":
                        path.symlink_to(target)
                    elif reason == "unreadable":
                        path.mkdir()
                    else:
                        path.write_text('{"lanes":{"codex":{"family":[]}}}', encoding="utf-8")
                    snap = readings.snapshot(limits_path=limits, readings_map_path=path,
                                             run_cmd=runner, key_allow_provider=provider)
                    self.assertIn("readings-map.json", snap["reason"])
                    self.assertIn(reason, snap["reason"])
                    self.assertEqual(snap["local"]["state"], "unknown")
                    sat = exec_local.check_local_saturation(runner, limits_path=limits,
                                                            readings_map_path=path)
                    self.assertFalse(sat["ok"])
                    self.assertEqual(sat["state"], "unknown")
                    self.assertEqual(sat["reason"], snap["reason"])
                    if path.is_dir():
                        path.rmdir()
                    else:
                        path.unlink()
            runner.assert_not_called()
            provider.assert_not_called()
            path.write_text(target.read_text(encoding="utf-8"), encoding="utf-8")
            self.assertTrue(readings.load_readings_map(path)["valid"])

    def test_route_rejects_symlinked_config_dir_ancestors_and_checkout(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            link = root / "linked"
            link.symlink_to(EXAMPLES, target_is_directory=True)
            result = route.load_config(env={"WORKRO_CONFIG_DIR": str(link)})
            self.assertEqual(result["reason"], "config_dir_invalid")
            link.unlink()
            local = root / "real" / "operator"
            local.mkdir(parents=True)
            (local / "routing.json").write_text("{}", encoding="utf-8")
            link.symlink_to(local.parent, target_is_directory=True)
            result = route.load_config(config_dir=link / local.name)
            self.assertEqual(result["reason"], "config_dir_invalid")
            checkout = root / "checkout"
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
            with patch("workro.policy.__file__", str(checkout / "src" / "workro" / "policy.py")):
                result = route.load_config(config_dir=checkout)
            self.assertEqual(result["reason"], "config_dir_invalid")
            (local / "lanes.json").write_text("{}", encoding="utf-8")
            (local / "limits.json").write_bytes((EXAMPLES / "limits.json").read_bytes())
            self.assertNotIn("reason", route.load_config(config_dir=local))
            for alias in (Path("/var"), Path("/tmp")):
                if alias.is_symlink() and local.is_relative_to(alias.resolve()):
                    aliased = alias / local.relative_to(alias.resolve())
                    self.assertEqual(route.load_config(config_dir=aliased)["reason"],
                                     "config_dir_invalid")

    def test_loader_requires_explicit_fallback(self):
        with config_test_dir() as tmp:
            self.assertIsNone(load_json_config("lanes.json", config_dir=tmp, example_dir=EXAMPLES))
            self.assertIsInstance(load_json_config("lanes.json", config_dir=tmp, example_dir=EXAMPLES,
                                                     fallback_to_example=True), dict)

    def test_loader_rejects_local_and_example_symlinks(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            local, examples = root / "local", root / "examples"
            local.mkdir()
            examples.mkdir()
            regular = root / "regular.json"
            regular.write_text("{}", encoding="utf-8")
            example_link = examples / "lanes.json"
            example_link.symlink_to(regular)
            self.assertIsNone(load_json_config("lanes.json", local, examples, fallback_to_example=True))
            example_link.unlink()
            example_link.write_text("{}", encoding="utf-8")
            local_link = local / "lanes.json"
            for target in (regular, root / "absent.json"):
                local_link.symlink_to(target)
                self.assertIsNone(load_json_config("lanes.json", local, examples, fallback_to_example=True))
                local_link.unlink()
            os.mkfifo(local_link)
            self.assertIsNone(load_json_config("lanes.json", local, examples, fallback_to_example=True))

    def test_readings_missing_or_symlink_limits_names_file_before_collection(self):
        with config_test_dir() as tmp, patch.dict(os.environ, {"WORKRO_CONFIG_DIR": tmp}):
            def runner(*args, **kwargs):
                self.fail("unexpected collection without limits")
            regular = Path(tmp) / "regular.json"
            regular.write_text("{}", encoding="utf-8")
            for problem in ("missing", "symlink"):
                with self.subTest(problem=problem):
                    if problem == "symlink":
                        (Path(tmp) / "limits.json").symlink_to(regular)
                    snap = readings.snapshot(run_cmd=runner)
                    self.assertIn("limits.json", snap["reason"])
                    self.assertIn(problem, snap["reason"])
                    self.assertEqual(snap["local"]["state"], "unknown")

    def test_keyallow_identifies_missing_local_config_before_invoking_gateway(self):
        runner = Mock(return_value=(0, ""))
        with config_test_dir() as tmp:
            for name in ("lanes.json", "routing.json", "limits.json"):
                with self.subTest(name=name):
                    with self.assertRaisesRegex(ConfigFileError, f"missing: {name}"):
                        keyallow.collect_key_allow([{"lane": "codex", "account": "acct-test"}],
                                                   config_dir=tmp, runner=runner)
                    (Path(tmp) / name).write_text("{}", encoding="utf-8")
        runner.assert_not_called()

    def test_keyallow_reports_symlinked_settings_and_map(self):
        runner = Mock(return_value=(0, ""))
        with config_test_dir() as tmp:
            root = Path(tmp)
            regular = root / "regular.json"
            regular.write_text("{}", encoding="utf-8")
            for name in ("config.json", "keyallow-map.json"):
                with self.subTest(name=name):
                    link = root / name
                    link.symlink_to(regular)
                    with self.assertRaisesRegex(ConfigFileError, f"symlink rejected: {name}"):
                        keyallow.collect_key_allow([{"lane": "codex", "account": "acct-test"}],
                                                   config_dir=root, runner=runner,
                                                   lanes_cfg={}, routing_cfg={})
                    link.unlink()
        runner.assert_not_called()

    def test_exec_lane_loader_rejects_missing_local_file_and_symlink(self):
        with config_test_dir() as tmp:
            lanes = Path(tmp) / "lanes.json"
            with self.assertRaisesRegex(exec_local.ExecLocalError, r"missing.*lanes\.json") as raised:
                exec_local.load_lanes_config(config_dir=tmp)
            self.assertEqual(raised.exception.code, "missing_lanes_config")
            lanes.symlink_to(EXAMPLES / "lanes.json")
            with self.assertRaisesRegex(exec_local.ExecLocalError, r"symlink.*lanes\.json"):
                exec_local.load_lanes_config(config_dir=tmp)

    def test_gateway_rejects_relative_traversal_and_interpreter_commands(self):
        runner = Mock(return_value=(0, ""))
        with config_test_dir() as tmp:
            settings = Path(tmp) / "config.json"
            for cmd in ("./bin/gw", "bin/gw", "gw", "/opt/bin/../gw", "/opt/bin/env",
                        "/bin/sh", "/bin/ash", "/bin/bash", "/bin/rbash", "/bin/bash5.2", "/bin/zsh",
                        "/usr/bin/fish", "/bin/dash", "/bin/ksh", "/bin/mksh", "/usr/bin/yash",
                        "/bin/csh", "/bin/tcsh", "/usr/bin/pwsh", "/bin/busybox",
                        "/bin/python", "/bin/python3", "/usr/bin/python3.11",
                        "/usr/bin/perl5.34", "/usr/bin/ruby3.2",
                        "/usr/bin/node", "/usr/bin/node20", "/usr/bin/osascript"):
                with self.subTest(cmd=cmd):
                    settings.write_text(json.dumps({"gateway_cmd": cmd}), encoding="utf-8")
                    self.assertIsNone(keyallow.load_gateway_cmd(config_dir=tmp))
                    self.assertIsNone(keyallow.fetch_gateway_catalog(cmd, runner=runner))
            runner.assert_not_called()
            settings.write_text('{"gateway_cmd":"/opt/test/gateway-entry"}', encoding="utf-8")
            self.assertEqual(keyallow.load_gateway_cmd(config_dir=tmp), "/opt/test/gateway-entry")
            settings.write_text('{"gateway_cmd":"/opt/bin/gw"}', encoding="utf-8")
            self.assertEqual(keyallow.load_gateway_cmd(config_dir=tmp), "/opt/bin/gw")
            keyallow.fetch_gateway_catalog("/opt/bin/gw", runner=runner)
            runner.assert_called_once()
