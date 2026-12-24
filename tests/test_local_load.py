"""Local load admission with synthetic lanes and load samples."""

import json
import os
import runpy
import subprocess
import unittest
from unittest.mock import patch

from tests._helpers_route import config_dir, plant_json, real_config_root
from tests.test_local_disk import _ROOT, _route_env
from workro import dispatch, local_disk, readings, rework_writer, route

_KEY = "local_host_load_max"
_LIMITS = {"writer": 2.5, "review": 6}
_REAL_MEMORY_PRESSURE = route._local_memory_pressure


def _env(node_type="implement", *, remote=False):
    node, cfg, snap = _route_env(node_type=node_type, include_remote=remote)
    cfg["limits"][_KEY] = {"value": dict(_LIMITS), "source": "synthetic"}
    return node, cfg, snap, snap["taken_at"]


class LocalLoadTests(unittest.TestCase):
    def setUp(self):
        disk = patch.object(local_disk, "local_disk_exclusion", return_value=None)
        self.disk = disk.start()
        self.addCleanup(disk.stop)
        sample = patch.object(os, "getloadavg", return_value=(10, 0, 0), create=True)
        self.sample = sample.start()
        self.addCleanup(sample.stop)
        memory = patch.object(route, "_local_memory_pressure", return_value=False)
        self.memory = memory.start()
        self.addCleanup(memory.stop)

    def test_absent_key_skips_sampling(self):
        node, cfg, snap, now = _env()
        del cfg["limits"][_KEY]
        self.assertNotIn("local_load_max", readings.parse_limits(cfg["limits"]))
        self.assertEqual(route.route(node, cfg, snap, now)["placement"], "local")
        self.sample.assert_not_called()

    def test_one_minute_threshold_by_kind(self):
        for kind, threshold in (("implement", 2.5), ("review", 6)):
            with self.subTest(kind=kind):
                self.sample.return_value = (threshold - 0.01, 20, 20)
                self.assertEqual(route.route(*_env(kind))["placement"], "local")
                self.sample.return_value = (threshold, 0, 0)
                result = route.route(*_env(kind, remote=True))
                self.assertEqual(result["lane_id"], "codex-remote", result)
                self.assertEqual([row["reason"] for row in result["excluded"]], ["local_host_load"])

    def test_only_local_lane_left_after_failure_waits_then_recovers(self):
        args = _env(remote=True)
        events = [{"node": args[0]["id"], "type": "dispatch_failed", "status": "pre_submit_failure",
                   "lane": "codex-remote", "attempt": 1, "fence": 1}]
        self.sample.side_effect = [(10, 0, 0), (1, 0, 0)]
        results = []

        def invoke(cmd, env):
            result = dispatch.route_after_dispatch_failures(route.route, *args, events=events, fence=1, attempt=1)
            results.append(result)
            return subprocess.CompletedProcess(cmd, int(not result.get("placement")), json.dumps(result))

        run_json = runpy.run_path(str(_ROOT / "bin" / "workro-run"))["run_json"]
        with patch.object(dispatch.slots, "load_caps", return_value=None), \
                patch("time.monotonic", return_value=0), patch("time.sleep") as sleep:
            routed = run_json(["route", args[0]["id"]], {}, "cfg", "route", ["status"], capacity_wait=10, invoke=invoke)
        self.assertEqual(results[0]["reason"], "no_legal_candidate")
        self.assertIn("local_host_load", [row["reason"] for row in results[0]["excluded"]])
        sleep.assert_called_once_with(5.0)
        self.assertEqual(routed["placement"], "local")

    def test_memory_pressure_holds_writer_and_review_only(self):
        self.sample.return_value = (1, 0, 0)
        self.memory.return_value = True
        for kind in ("implement", "review"):
            with self.subTest(kind=kind):
                result = route.route(*_env(kind, remote=True))
                self.assertEqual(result["lane_id"], "codex-remote", result)
                self.assertEqual([row["reason"] for row in result["excluded"]], ["local_host_memory"])
                self.assertTrue(rework_writer.capacity_exclusion_can_clear(result["excluded"], "unused"))
        self.memory.reset_mock()
        self.assertEqual(route.route(*_env("diagnose"))["placement"], "local")
        route.route(*_env(), static_preflight=True)
        node, cfg, snap, now = _env()
        del cfg["limits"][_KEY]
        self.assertEqual(route.route(node, cfg, snap, now)["placement"], "local")
        self.memory.assert_not_called()

    def test_disk_and_load_win_over_memory(self):
        self.memory.return_value = True
        self.assertEqual(route.route(*_env())["excluded"][0]["reason"], "local_host_load")
        self.sample.return_value = (1, 0, 0)
        self.disk.return_value = "local_disk_low"
        self.assertEqual(route.route(*_env())["excluded"][0]["reason"], "local_disk_low")
        self.memory.assert_not_called()

    def test_memory_hold_after_remote_failure_is_not_all_lanes_failed(self):
        args = _env(remote=True)
        events = [{"node": args[0]["id"], "type": "dispatch_failed", "status": "pre_submit_failure",
                   "lane": "codex-remote", "attempt": 1, "fence": 1}]
        self.sample.return_value = (1, 0, 0)
        self.memory.return_value = True
        with patch.object(dispatch.slots, "load_caps", return_value=None):
            result = dispatch.route_after_dispatch_failures(route.route, *args, events=events, fence=1, attempt=1)
        self.assertEqual(result["reason"], "no_legal_candidate")
        self.assertIn("local_host_memory", [row["reason"] for row in result["excluded"]])

    def test_memory_pressure_reading(self):
        cmd = ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"]
        with patch.object(route.sys, "platform", "darwin"), patch.object(route.subprocess, "run") as run:
            for output, expected in ((b"1\n", False), (b"2\n", False), (b"4\n", True), (b"", False), (b"high\n", False)):
                with self.subTest(output=output):
                    run.return_value = subprocess.CompletedProcess(cmd, 0, output, b"")
                    self.assertIs(_REAL_MEMORY_PRESSURE(), expected)
            run.assert_called_with(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=True)
            for error in (OSError(), subprocess.TimeoutExpired(cmd, 5), subprocess.CalledProcessError(1, cmd)):
                with self.subTest(error=error):
                    run.side_effect = error
                    self.assertIs(_REAL_MEMORY_PRESSURE(), False)
            run.reset_mock()
            with patch.object(route.sys, "platform", "linux"):
                self.assertIs(_REAL_MEMORY_PRESSURE(), False)
            run.assert_not_called()

    def test_unreadable_or_invalid_load_blocks_local(self):
        for reading in (OSError(), (float("nan"), 0, 0), (-1, 0, 0)):
            with self.subTest(reading=reading):
                self.sample.side_effect = [reading]
                result = route.route(*_env("review"))
                self.assertEqual(result["reason"], "no_legal_candidate")
                self.assertEqual(result["excluded"][0]["reason"], "local_host_load")

    def test_disk_first_and_static_preflight_skip_sampling(self):
        self.disk.return_value = "local_disk_low"
        self.assertEqual(route.route(*_env())["excluded"][0]["reason"], "local_disk_low")
        self.disk.return_value = None
        result = route.route(*_env(), static_preflight=True)
        self.assertEqual(result["excluded"][0]["reason"], "account_reading_missing")
        self.sample.assert_not_called()

    def test_invalid_limits_rejected_by_both_parsers_and_preflight(self):
        node, cfg, snap, now = _env()
        limits = cfg["limits"]
        self.assertEqual(readings.parse_limits(limits)["local_load_max"], _LIMITS)
        invalid = [None, _LIMITS, {"value": {"writer": 1}}, {"value": dict(_LIMITS, writer=0)},
                   {"value": dict(_LIMITS, extra=1)},
                   {"value": _LIMITS, "source": ""}]
        invalid.extend({"value": dict(_LIMITS, review=value)}
                       for value in (0, -1, True, "1", float("inf"), float("nan"), 10**400))
        reason = "invalid threshold in limits.json"
        with config_dir() as tmp:
            root = real_config_root(tmp)
            plant_json(root, "lanes.json", cfg["lanes"])
            plant_json(root, "limits.json", limits)
            self.assertEqual(route.load_config(root, model_free=True)["limits"], limits)
            for bad in invalid:
                with self.subTest(bad=bad):
                    limits[_KEY] = bad
                    plant_json(root, "limits.json", limits)
                    self.assertEqual(readings.parse_limits(limits)["reason"], reason)
                    self.assertEqual(route.load_config(root, model_free=True)["reason"], reason)
                    self.assertEqual(route.route(node, cfg, snap, now, static_preflight=True)["reason"], reason)
        self.sample.assert_not_called()
