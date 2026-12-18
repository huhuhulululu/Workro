"""Remote host load routing guard (synthetic fixtures only; no network, no ssh)."""

from __future__ import annotations

import copy
import json
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

from tests._helpers_route import (account, config_dir, digested_policy, lane, limits, orca_remote, rating,
                                  real_config_root, verified_writer)
from workro import readings, route as workro_route

_NOW = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)
_NOW_ISO = "2026-12-17T12:00:00+00:00"
_REASON = "remote_host_load"
_CODEX_MODEL = "gpt-6.2-sol"
_CLAUDE_MODEL = "claude-fable-5-2"
_AGY_MODEL = "gemini-4-neon"


def _env(*, risk: str = "high", node_type: str = "review", limits_extra: Optional[Dict[str, Any]] = None,
         writer_family: str = "anthropic") -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """Codex on remote-a (preferred) with a local codex alternative, claude on claude_cloud and
    local, and agy on agy_cloud. Every lane is live and every account has headroom. Review nodes
    default to an anthropic writer, so the claude lanes sit out by writer family."""
    lanes_list = [
        lane("codex-remote", agent="codex", account_lane="codex", placement="remote-a", priority=0),
        lane("codex-local", agent="codex", account_lane="codex", placement="local", priority=0),
        lane("claude-cloud", agent="claude", account_lane="claude", placement="claude_cloud", priority=0,
             entry="claude --cloud", submit_point="claude_cloud_dispatch_invoked", reject_codes=[8, 16, 64, 65, 66]),
        lane("claude-local", agent="claude", account_lane="claude", placement="local", priority=0),
        lane("agy-cloud", agent="agy", account_lane="agy", placement="agy_cloud", priority=0),
    ]
    ratings_list = []
    for task_type in ("review", "implement"):
        ratings_list += [
            rating(f"{task_type}-codex", task_type=task_type, agent="codex", family="openai", group="openai",
                   model=_CODEX_MODEL, priority=0),
            rating(f"{task_type}-claude", task_type=task_type, agent="claude", family="anthropic", group="anthropic",
                   model=_CLAUDE_MODEL, priority=5),
            rating(f"{task_type}-agy", task_type=task_type, agent="agy", family="google", group="google",
                   model=_AGY_MODEL, priority=6),
        ]
    legacy = {"repos": {"synth/repo": {"local_only": False}}}
    cfg: Dict[str, Any] = {
        "routing": {
            "ratings": ratings_list,
            "groups": {"openai": ["openai"], "anthropic": ["anthropic"], "google": ["google"]},
            "group_members": {"openai": ["acct-o1"], "anthropic": ["acct-a1"], "google": ["acct-g1"]},
        },
        "lanes": {
            "stages": [{"name": "build", "placement_constraint": "any"},
                       {"name": "review", "placement_constraint": "any"}],
            "lanes": lanes_list,
        },
        "repo_policy": digested_policy({"synth/repo": {"local_only": False}}, legacy=legacy, blank_sha=True),
        "limits": limits(freshness_s=300, local_workers=[2, 3], external_procs=12, extra=limits_extra),
        "readings_map": {
            "lanes": {
                "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
                "claude": {"group": "anthropic", "required_windows": ["5h", "7d"]},
            },
            "providers": {},
            "valid": True,
        },
        "orca_remote": orca_remote(agents=("codex", "grok"), repo="synth/repo"),
    }
    snap: Dict[str, Any] = {
        "taken_at": _NOW_ISO,
        "accounts": [
            account("acct-o1", lane="codex", family="openai", group="openai"),
            account("acct-a1", lane="claude", family="anthropic", group="anthropic"),
        ],
        "key_allow": [],
        "local": {"state": "enough", "external_procs": 0, "active_workers": 0},
    }
    node: Dict[str, Any] = {
        "id": "node-1",
        "type": node_type,
        "repo": "synth/repo",
        "risk": risk,
        "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
    }
    if node_type == "review":
        node["stages"] = [{"name": "review"}]
        node["writer"] = verified_writer(writer_family)
    else:
        # Class M (not the small-fix path), so the catalog tier of every rated model qualifies.
        node["stages"] = [{"name": "build"}]
        node["est_lines"] = 320
        node["owned_files"] = ["src/app.py"]
    return node, cfg, snap


def _reading(load: Optional[float], *, age_s: float = 5.0, state: Optional[str] = None) -> Dict[str, Any]:
    taken = (_NOW - timedelta(seconds=age_s)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if load is None:
        return {"host": "remote-a", "state": state or "missing", "load_1m": None, "taken_at": taken,
                "reason": "remote_load_read_failed"}
    return {"host": "remote-a", "state": "ok", "load_1m": load, "taken_at": taken, "reason": None}


def _with_load(snap: Dict[str, Any], reading: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(snap)
    out["remote_load"] = reading
    return out


def _route(node, cfg, snap, **kw):
    if node.get("type") == "review" and "required_reviewer_families" not in kw:
        kw["required_reviewer_families"] = 1  # one review leg, as the engine routes it
    return workro_route.route(node, cfg, snap, _NOW_ISO, **kw)


def _load_rows(result: Dict[str, Any], lane_id: str) -> List[Dict[str, Any]]:
    return [row for row in result.get("excluded") or []
            if row.get("reason") == _REASON and str(row.get("cand", "")).split("/", 1)[0] == lane_id]


def _next_legal_lane(node, cfg, snap):
    """Today's pick once every lane on the remote host is out of the running (existing order)."""
    on_host = [ln["id"] for ln in cfg["lanes"]["lanes"] if workro_route.lane_executes_on_remote_host(ln)]
    return _route(node, cfg, snap, excluded_lanes=tuple(on_host)).get("lane_id")


class RemoteLoadRouteTests(unittest.TestCase):
    def assertLoadExcluded(self, result, lane_id):
        self.assertTrue(_load_rows(result, lane_id), result)
        self.assertNotEqual(result.get("lane_id"), lane_id, result)

    def assertNotLoadExcluded(self, result, lane_id):
        self.assertFalse(_load_rows(result, lane_id), result)

    def test_l1_high_load_moves_high_risk_review_leg_to_local_alternative(self):
        node, cfg, snap = _env(risk="high", node_type="review")
        self.assertEqual(node["risk"], "high")
        today = _route(node, cfg, snap)
        self.assertEqual((today.get("lane_id"), today.get("placement")), ("codex-remote", "remote-a"), today)
        result = _route(node, cfg, _with_load(snap, _reading(4.2)))
        self.assertIsNone(result.get("reason"), result)
        self.assertEqual((result.get("lane_id"), result.get("placement")), ("codex-local", "local"), result)
        self.assertLoadExcluded(result, "codex-remote")
        self.assertNotLoadExcluded(result, "codex-local")

    def test_l2_load_between_thresholds_excludes_writer_only(self):
        reading = _reading(3.4)
        node, cfg, snap = _env(node_type="implement", risk="normal")
        self.assertEqual(_route(node, cfg, snap).get("lane_id"), "codex-remote")
        writer = _route(node, cfg, _with_load(snap, reading))
        self.assertLoadExcluded(writer, "codex-remote")
        self.assertEqual(writer.get("lane_id"), _next_legal_lane(node, cfg, snap), writer)
        self.assertEqual(writer.get("lane_id"), "claude-cloud", writer)

        node, cfg, snap = _env(node_type="review", risk="high")
        review = _route(node, cfg, _with_load(snap, reading))
        self.assertNotLoadExcluded(review, "codex-remote")
        self.assertEqual(review.get("lane_id"), "codex-remote", review)

    def test_l3_missing_or_stale_reading_fails_closed_for_writers_and_reviews(self):
        cases = {
            "missing": _reading(None),
            "unknown_state": _reading(0.5, age_s=1) | {"state": "missing", "reason": "remote_load_timeout"},
            "stale": _reading(0.5, age_s=301),
            "future": _reading(0.5, age_s=-120),
            "not_a_dict": None,
            "bool_load": _reading(0.5) | {"load_1m": True},
        }
        for name, reading in cases.items():
            for node_type, risk in (("implement", "normal"), ("review", "high")):
                with self.subTest(case=name, node_type=node_type):
                    node, cfg, snap = _env(node_type=node_type, risk=risk)
                    result = _route(node, cfg, _with_load(snap, reading))
                    self.assertLoadExcluded(result, "codex-remote")
                    self.assertLoadExcluded(result, "agy-cloud")
                    self.assertEqual(result.get("lane_id"), _next_legal_lane(node, cfg, snap), result)
                    self.assertNotIn(result.get("placement"), ("remote-a", "agy_cloud"), result)

    def test_l3_every_remote_lane_excluded_gives_existing_no_legal_candidate(self):
        node, cfg, snap = _env(node_type="review", risk="high")
        cfg["lanes"]["lanes"] = [ln for ln in cfg["lanes"]["lanes"] if ln["placement"] in ("remote-a", "agy_cloud")]
        result = _route(node, cfg, _with_load(snap, _reading(None)))
        self.assertEqual(result.get("reason"), "no_legal_candidate", result)
        self.assertLoadExcluded(result, "codex-remote")
        self.assertLoadExcluded(result, "agy-cloud")

    def test_l4_low_load_gives_exactly_todays_result(self):
        for node_type, risk in (("implement", "normal"), ("review", "high"), ("review", "normal")):
            with self.subTest(node_type=node_type, risk=risk):
                node, cfg, snap = _env(node_type=node_type, risk=risk)
                today = _route(node, cfg, snap)
                self.assertIsNone(today.get("reason"), today)
                self.assertEqual(_route(node, cfg, _with_load(snap, _reading(1.0))), today)
        node, cfg, snap = _env(node_type="review", risk="high")
        pair_today = workro_route.route(node, cfg, snap, _NOW_ISO)
        self.assertEqual(workro_route.route(node, cfg, _with_load(snap, _reading(1.0)), _NOW_ISO), pair_today)

    def test_l5_absent_key_defaults_to_writer_3_review_4(self):
        node, cfg, snap = _env(node_type="implement", risk="normal")
        self.assertNotIn(readings.REMOTE_LOAD_LIMIT_KEY, cfg["limits"])
        self.assertNotLoadExcluded(_route(node, cfg, _with_load(snap, _reading(2.99))), "codex-remote")
        self.assertLoadExcluded(_route(node, cfg, _with_load(snap, _reading(3.0))), "codex-remote")
        node, cfg, snap = _env(node_type="review", risk="high")
        self.assertNotLoadExcluded(_route(node, cfg, _with_load(snap, _reading(3.99))), "codex-remote")
        self.assertLoadExcluded(_route(node, cfg, _with_load(snap, _reading(4.0))), "codex-remote")
        parsed = readings.parse_limits({"freshness_s": 600, "local_workers": [2, 3], "external_procs": 12})
        self.assertTrue(parsed["valid"])
        self.assertEqual(parsed["remote_load_max"], {"writer": 3, "review": 4})

    def test_l5_configured_thresholds_apply(self):
        extra = {readings.REMOTE_LOAD_LIMIT_KEY: {"value": {"writer": 5, "review": 2.5}, "source": "synthetic"}}
        node, cfg, snap = _env(node_type="implement", risk="normal", limits_extra=extra)
        self.assertNotLoadExcluded(_route(node, cfg, _with_load(snap, _reading(4.2))), "codex-remote")
        node, cfg, snap = _env(node_type="review", risk="high", limits_extra=extra)
        self.assertLoadExcluded(_route(node, cfg, _with_load(snap, _reading(2.5))), "codex-remote")

    def test_l5_invalid_value_makes_limits_invalid(self):
        key = readings.REMOTE_LOAD_LIMIT_KEY
        base = {"freshness_s": 600, "local_workers": [2, 3], "external_procs": 12}
        bad_values = [
            None, 3, "3", [3, 4], {"writer": 3, "review": 4},
            {"value": {"writer": 3}},
            {"value": {"writer": 3, "review": 4, "other": 1}},
            {"value": {"writer": 0, "review": 4}},
            {"value": {"writer": -1, "review": 4}},
            {"value": {"writer": True, "review": 4}},
            {"value": {"writer": "3", "review": 4}},
            {"value": {"writer": float("inf"), "review": 4}},
            {"value": {"writer": float("nan"), "review": 4}},
            {"value": {"writer": 3, "review": 4}, "source": ""},
            {"value": {"writer": 3, "review": 4}, "note": "x"},
        ]
        for bad in bad_values:
            with self.subTest(value=bad):
                parsed = readings.parse_limits(dict(base, **{key: bad}))
                self.assertFalse(parsed["valid"])
                self.assertEqual(parsed["reason"], "invalid threshold in limits.json")
                node, cfg, snap = _env(node_type="review", risk="high", limits_extra={key: bad})
                for snapshot in (_with_load(snap, _reading(1.0)), snap):
                    result = _route(node, cfg, snapshot)
                    self.assertEqual(result.get("reason"), "invalid threshold in limits.json", result)
        good = readings.parse_limits(dict(base, **{key: {"value": {"writer": 3, "review": 4}, "source": "s"}}))
        self.assertTrue(good["valid"])

    def test_l5_load_config_rejects_invalid_key(self):
        cfg_limits = limits(extra={readings.REMOTE_LOAD_LIMIT_KEY: {"value": {"writer": 3}}})
        with config_dir() as tmp:
            root = real_config_root(tmp)
            (root / "limits.json").write_text(json.dumps(cfg_limits), encoding="utf-8")
            for name in ("lanes", "routing"):
                (root / f"{name}.json").write_bytes((Path(__file__).resolve().parents[1] / "config" / f"{name}.json").read_bytes())
            result = workro_route.load_config(config_dir=str(root), enforce_launch_qualification=False, model_free=True)
        self.assertEqual(result.get("reason"), "invalid threshold in limits.json", result)

    def test_l7_agy_cloud_excluded_local_and_claude_cloud_not(self):
        node, cfg, snap = _env(node_type="review", risk="high", writer_family="xai")
        result = _route(node, cfg, _with_load(snap, _reading(4.2)))
        self.assertLoadExcluded(result, "agy-cloud")
        self.assertLoadExcluded(result, "codex-remote")
        for lane_id in ("codex-local", "claude-cloud", "claude-local"):
            self.assertNotLoadExcluded(result, lane_id)
        self.assertEqual(result.get("lane_id"), "claude-cloud", result)
        low = _route(node, cfg, _with_load(snap, _reading(1.0)))
        self.assertNotLoadExcluded(low, "agy-cloud")

    def test_scope_follows_exec_host_not_lane_name(self):
        node, cfg, snap = _env(node_type="review", risk="high", writer_family="xai")
        lanes_by_id = {ln["id"]: ln for ln in cfg["lanes"]["lanes"]}
        # A remote-a placement whose work runs elsewhere is not covered; a local placement whose
        # work runs on the remote host is.
        lanes_by_id["codex-remote"]["exec_host"] = "other-host"
        lanes_by_id["claude-local"]["exec_host"] = "remote-a"
        result = _route(node, cfg, _with_load(snap, _reading(4.2)))
        self.assertNotLoadExcluded(result, "codex-remote")
        self.assertLoadExcluded(result, "claude-local")
        self.assertEqual(result.get("lane_id"), "codex-remote", result)

    def test_lane_without_exec_host_off_host_only_for_known_placements(self):
        self.assertEqual(workro_route.REMOTE_HOST_LOAD_EXCLUSION, _REASON)
        for placement in ("local", "claude_cloud", "cursor_cloud", "vm_free"):
            self.assertFalse(workro_route.lane_executes_on_remote_host({"placement": placement}), placement)
        for placement in ("remote-a", "agy_cloud", "vm_pro", "remote-b", None):
            self.assertTrue(workro_route.lane_executes_on_remote_host({"placement": placement}), placement)
        self.assertTrue(workro_route.lane_executes_on_remote_host({"placement": "local", "exec_host": "remote-a"}))
        self.assertFalse(workro_route.lane_executes_on_remote_host({"placement": "remote-a", "exec_host": "local"}))

    def test_invalid_exec_host_value_makes_lanes_invalid(self):
        node, cfg, snap = _env(node_type="review", risk="high")
        cfg["lanes"]["lanes"][0]["exec_host"] = ""
        result = _route(node, cfg, _with_load(snap, _reading(1.0)))
        self.assertEqual(result.get("reason"), "invalid_lanes_config", result)

    def test_shipped_example_lanes_scope(self):
        doc = json.loads((Path(__file__).resolve().parents[1] / "config" / "lanes.json").read_text())
        covered = {ln["id"] for ln in doc["lanes"] if workro_route.lane_executes_on_remote_host(ln)}
        by_id = {ln["id"]: ln for ln in doc["lanes"]}
        for lane_id, ln in by_id.items():
            if ln["placement"] in ("remote-a", "agy_cloud"):
                self.assertIn(lane_id, covered)
            if ln["placement"] in ("local", "claude_cloud"):
                self.assertNotIn(lane_id, covered)


class _Counter:
    def __init__(self, result=(0, "4.20 3.10 2.00 3/900 12345\n"), exc=None):
        self.calls = 0
        self.result, self.exc = result, exc

    def __call__(self):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.result


def _quiet_runner(argv, timeout=None, env=None):
    return 1, ""


class RemoteLoadReadingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = config_dir()
        self.addCleanup(self._tmp.cleanup)
        self.root = real_config_root(self._tmp.name)
        self.cache = self.root / "remote-load-cache.json"
        env = patch.dict("os.environ", {"WORKRO_CONFIG_DIR": str(self.root), "WORKRO_STATE_DIR": str(self.root)})
        env.start()
        self.addCleanup(env.stop)

    def _snapshot(self, now, reader):
        return readings.snapshot(
            now=now, parsed_limits=readings.parse_limits(limits()), include_accounts=False,
            include_remote_load=True, remote_load_reader=reader, remote_load_cache_path=self.cache,
            run_cmd=_quiet_runner,
        )

    def test_l6_two_route_calls_within_cache_window_take_one_reading(self):
        reader = _Counter()
        node, cfg, base = _env(node_type="implement", risk="normal")
        results = []
        for offset in (0, 20):
            now = _NOW + timedelta(seconds=offset)
            snap = self._snapshot(now, reader)
            self.assertEqual(snap["remote_load"]["load_1m"], 4.2)
            merged = dict(base, remote_load=snap["remote_load"])
            results.append(workro_route.route(node, cfg, merged, now.isoformat()))
        self.assertEqual(reader.calls, 1)
        for result in results:
            self.assertTrue(_load_rows(result, "codex-remote"), result)
        self._snapshot(_NOW + timedelta(seconds=readings.REMOTE_LOAD_CACHE_S + 1), reader)
        self.assertEqual(reader.calls, 2)

    def test_snapshot_records_reading_with_time(self):
        snap = self._snapshot(_NOW, _Counter(result=(0, "0.52 0.40 0.30 1/200 999\n")))
        self.assertEqual(snap["remote_load"], {"host": "remote-a", "state": "ok", "load_1m": 0.52,
                                               "taken_at": "2026-12-17T12:00:00Z", "reason": None})

    def test_failed_reads_are_missing_with_reason_never_zero(self):
        cases = {
            "remote_load_read_failed": _Counter(result=(255, "")),
            "remote_load_unparsable": _Counter(result=(0, "garbage\n")),
            "remote_load_timeout": _Counter(exc=subprocess.TimeoutExpired(["ssh"], 15)),
            "remote_load_unreachable": _Counter(exc=OSError("unreachable")),
        }
        node, cfg, base = _env(node_type="review", risk="high")
        for idx, (reason, reader) in enumerate(cases.items()):
            with self.subTest(reason=reason):
                now = _NOW + timedelta(minutes=5 * idx)
                reading = self._snapshot(now, reader)["remote_load"]
                self.assertEqual(reading["state"], "missing")
                self.assertIsNone(reading["load_1m"])
                self.assertEqual(reading["reason"], reason)
                result = workro_route.route(node, cfg, dict(base, remote_load=reading, taken_at=now.isoformat()),
                                            now.isoformat(), required_reviewer_families=1)
                self.assertTrue(_load_rows(result, "codex-remote"), result)

    def test_parse_loadavg(self):
        self.assertEqual(readings.parse_loadavg("1.25 0.5 0.1 1/2 3\n"), 1.25)
        for bad in ("", "x y z", "-1 0 0", "nan 0 0", "inf 0 0", "1.0", None, 3):
            self.assertIsNone(readings.parse_loadavg(bad), bad)

    def test_ssh_read_uses_dispatch_host_alias_with_batch_mode(self):
        script = self.root / "remote-dispatch.sh"
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
        (self.root / "local-exec.json").write_text(json.dumps({
            "remote_dispatch": {"script": str(script), "host": "synth-host", "where": "cloud"},
        }), encoding="utf-8")
        seen = []

        def runner(argv, timeout=None, env=None):
            seen.append((list(argv), timeout))
            return 0, "0.75 0.5 0.25 1/100 42\n"

        reading = readings.remote_load_reading(_NOW, run_cmd=runner, config_dir=str(self.root), cache_path=self.cache)
        self.assertEqual(reading["load_1m"], 0.75)
        self.assertEqual(len(seen), 1)
        argv, timeout = seen[0]
        self.assertEqual(argv[:7], ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--"])
        self.assertEqual(argv[7], "synth-host")
        self.assertEqual(argv[8], "cat /proc/loadavg")
        self.assertEqual(timeout, readings.REMOTE_LOAD_TIMEOUT_S)
        self.assertNotIn("synth-host", self.cache.read_text())
        readings.remote_load_reading(_NOW + timedelta(seconds=10), run_cmd=runner, config_dir=str(self.root),
                                     cache_path=self.cache)
        self.assertEqual(len(seen), 1)

    def test_present_but_broken_remote_entry_is_missing(self):
        for doc in ({"remote_dispatch": {"where": "cloud"}},
                    {"remote_dispatch": {"script": "/nonexistent/x.sh", "host": "bad host!", "where": "cloud"}},
                    {"remote_dispatch": "not-an-object"},
                    {"remote_host": ""}):
            with self.subTest(doc=doc):
                (self.root / "local-exec.json").write_text(json.dumps(doc), encoding="utf-8")
                reading = readings.remote_load_reading(_NOW, run_cmd=_quiet_runner, config_dir=str(self.root),
                                                       cache_path=None)
                self.assertEqual(reading["state"], "missing", reading)
                self.assertIsNone(reading["load_1m"])
                self.assertTrue(reading["reason"].startswith("remote_host_"), reading)
        (self.root / "local-exec.json").write_text("{not json", encoding="utf-8")
        reading = readings.remote_load_reading(_NOW, run_cmd=_quiet_runner, config_dir=str(self.root), cache_path=None)
        self.assertEqual((reading["state"], reading["reason"]), ("missing", "remote_host_config_invalid"))

    def test_no_remote_dispatch_entry_means_no_remote_load_field(self):
        self.assertIsNone(readings.remote_load_reading(_NOW, run_cmd=_quiet_runner, config_dir=str(self.root),
                                                       cache_path=self.cache))
        (self.root / "local-exec.json").write_text(json.dumps({"repos": {}}), encoding="utf-8")
        self.assertIsNone(readings.remote_load_reading(_NOW, run_cmd=_quiet_runner, config_dir=str(self.root),
                                                       cache_path=self.cache))
        snap = readings.snapshot(now=_NOW, parsed_limits=readings.parse_limits(limits()), include_accounts=False,
                                 include_remote_load=True, run_cmd=_quiet_runner)
        self.assertNotIn("remote_load", snap)


if __name__ == "__main__":
    unittest.main()
