"""Remote host load guard for the shared remote-a placement (synthetic readings only, no ssh)."""

import copy
import json
import os
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from tests import config_test_dir
from tests._helpers_readings_boundary import EXAMPLE_MAP_PATH, LIMITS_PATH, _fixture_text, ps_runner, workro_config_env
from tests._helpers_route import (
    ROUTE_NOW,
    account,
    build_env,
    lane,
    node_data,
    orca_remote,
    rating,
    verified_writer,
)
from workro import readings, route

REASON = route.REMOTE_LOAD_EXCLUSION
NOW_DT = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
FAKE_DISPATCH_SCRIPT = Path(__file__).resolve().parent / "fixtures" / "remote_dispatch" / "fake_agy_dispatch.sh"
SYNTH_HOST = "synth-remote-host"


def _iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def load_reading(load1, *, read_at=ROUTE_NOW):
    return {"placement": "remote-a", "load1": load1, "read_at": read_at, "reason": None}


def missing_reading(reason="remote_load_timeout"):
    return readings.remote_load_missing(reason)


def remote_env(*, only_remote=False, limits_extra=None, drop_limit_key=False):
    """Codex has a remote-a lane (ranked first) and a local alternative; grok is the second review family."""
    ratings = [
        rating("review-codex", task_type="review", agent="codex", family="openai", group="openai", model="gpt-5.4", priority=0),
        rating("review-grok", task_type="review", agent="grok", family="xai", group="xai", model="grok-4", priority=1),
        rating("implement-codex", task_type="implement", agent="codex", family="openai", group="openai", model="gpt-5.4", priority=0),
    ]
    lanes = [lane("codex-remote", agent="codex", account_lane="codex", placement="remote-a")]
    if not only_remote:
        lanes += [
            lane("codex-local", agent="codex", account_lane="codex", placement="local", priority=1),
            lane("grok-local", agent="grok", account_lane="grok", placement="local", priority=1),
        ]
    clock = {"cooldown_until": None, "reset_at": None}
    accounts = [
        account("acct-a1", lane="codex", family="openai", group="openai", **clock),
        account("acct-b1", lane="grok", family="xai", group="xai", **clock),
    ]
    config, snapshot = build_env(
        ratings, lanes, accounts, local={"state": "enough", "active_workers": 0, "external_procs": 0},
    )
    config["orca_remote"] = orca_remote(agents=["codex"])
    if limits_extra:
        config["limits"].update(limits_extra)
    if drop_limit_key:
        config["limits"].pop(readings.REMOTE_LOAD_LIMIT_KEY, None)
    return config, snapshot


def review_node(risk="high"):
    return {
        "id": "rev-1", "type": "review", "risk": risk, "repo": "org-a/repo-open",
        "stages": [{"name": "work"}], "data": node_data(), "writer": verified_writer("google"),
    }


def writer_node():
    return {
        "id": "imp-1", "type": "implement", "risk": "normal", "repo": "org-a/repo-open",
        "stages": [{"name": "work"}], "data": node_data(),
    }


def with_load(snapshot, reading):
    snap = copy.deepcopy(snapshot)
    snap["remote_load"] = reading
    return snap


def excluded_reasons(result, lane_id="codex-remote"):
    return [row["reason"] for row in result.get("excluded", []) if row["cand"].startswith(lane_id + "/")]


class L1HighLoadReviewLegTest(unittest.TestCase):
    def test_l1_load_4_2_moves_high_risk_review_leg_off_remote_a(self):
        config, snapshot = remote_env()
        today = route.route(review_node(), config, snapshot, ROUTE_NOW)
        self.assertEqual((today["placement"], today["lane_id"]), ("remote-a", "codex-remote"))

        result = route.route(review_node(), config, with_load(snapshot, load_reading(4.2)), ROUTE_NOW)
        self.assertNotIn("reason", result)
        self.assertEqual((result["placement"], result["lane_id"]), ("local", "codex-local"))
        self.assertEqual(result["second_reviewer"]["lane_id"], "grok-local")
        self.assertIn({"cand": "codex-remote/gpt-5.4", "reason": REASON}, result["excluded"])


class L2WriterVersusReviewThresholdTest(unittest.TestCase):
    def test_l2_load_3_4_excludes_remote_a_for_writer_only(self):
        config, snapshot = remote_env()
        snap = with_load(snapshot, load_reading(3.4))
        writer = route.route(writer_node(), config, snap, ROUTE_NOW)
        self.assertEqual((writer["placement"], writer["lane_id"]), ("local", "codex-local"))
        self.assertEqual(excluded_reasons(writer), [REASON])

        review = route.route(review_node(), config, snap, ROUTE_NOW)
        self.assertEqual((review["placement"], review["lane_id"]), ("remote-a", "codex-remote"))
        self.assertEqual(excluded_reasons(review), [])

    def test_threshold_is_inclusive(self):
        config, snapshot = remote_env()
        cases = ((writer_node(), 2.99, "remote-a"), (writer_node(), 3.0, "local"),
                 (review_node(), 3.99, "remote-a"), (review_node(), 4.0, "local"))
        for node, load1, placement in cases:
            with self.subTest(node=node["type"], load1=load1):
                result = route.route(node, config, with_load(snapshot, load_reading(load1)), ROUTE_NOW)
                self.assertEqual(result["placement"], placement)


class L3MissingOrStaleReadingTest(unittest.TestCase):
    def _assert_excluded_for_both(self, reading):
        config, snapshot = remote_env()
        for node in (writer_node(), review_node()):
            with self.subTest(node=node["type"]):
                result = route.route(node, config, with_load(snapshot, reading), ROUTE_NOW)
                self.assertEqual(result["placement"], "local")
                self.assertEqual(excluded_reasons(result), [REASON])

    def test_l3_missing_reading_excludes_remote_a(self):
        for why in ("remote_load_timeout", "remote_load_unparsable", "remote_load_read_failed", "remote_host_unconfigured"):
            with self.subTest(reason=why):
                self._assert_excluded_for_both(missing_reading(why))

    def test_l3_stale_reading_excludes_remote_a(self):
        stale_at = _iso(NOW_DT - timedelta(seconds=601))
        self._assert_excluded_for_both(load_reading(0.5, read_at=stale_at))

    def test_reading_at_freshness_limit_still_counts(self):
        config, snapshot = remote_env()
        at_limit = _iso(NOW_DT - timedelta(seconds=600))
        result = route.route(writer_node(), config, with_load(snapshot, load_reading(0.5, read_at=at_limit)), ROUTE_NOW)
        self.assertEqual(result["placement"], "remote-a")

    def test_malformed_readings_fail_closed_never_as_zero(self):
        future = _iso(NOW_DT + timedelta(seconds=120))
        for reading in (None, "4.2", {}, {"load1": 0}, {"load1": True, "read_at": ROUTE_NOW},
                        {"load1": float("nan"), "read_at": ROUTE_NOW}, {"load1": -1, "read_at": ROUTE_NOW},
                        {"load1": 0.5, "read_at": "not-a-time"}, load_reading(0.5, read_at=future)):
            with self.subTest(reading=reading):
                self._assert_excluded_for_both(reading)

    def test_no_legal_lane_left_gives_existing_no_legal_candidate(self):
        config, snapshot = remote_env(only_remote=True)
        result = route.route(writer_node(), config, with_load(snapshot, missing_reading()), ROUTE_NOW)
        self.assertEqual(result["reason"], "no_legal_candidate")
        self.assertIn({"cand": "codex-remote/gpt-5.4", "reason": REASON}, result["excluded"])


class L4LowLoadUnchangedTest(unittest.TestCase):
    def test_l4_load_1_0_gives_exactly_todays_result(self):
        config, snapshot = remote_env()
        for node in (writer_node(), review_node()):
            with self.subTest(node=node["type"]):
                today = route.route(node, config, snapshot, ROUTE_NOW)
                guarded = route.route(node, config, with_load(snapshot, load_reading(1.0)), ROUTE_NOW)
                self.assertEqual(guarded, today)
                self.assertEqual(guarded["placement"], "remote-a")

    def test_other_placements_unchanged_under_high_or_missing_load(self):
        config, snapshot = remote_env()
        config["lanes"]["lanes"] = [l for l in config["lanes"]["lanes"] if l["placement"] != "remote-a"]
        for reading in (load_reading(9.0), missing_reading()):
            for node in (writer_node(), review_node()):
                with self.subTest(node=node["type"], reading=reading):
                    today = route.route(node, config, snapshot, ROUTE_NOW)
                    self.assertEqual(route.route(node, config, with_load(snapshot, reading), ROUTE_NOW), today)


class L5LimitsKeyTest(unittest.TestCase):
    def test_l5_absent_key_means_writer_3_review_4(self):
        doc = json.loads(LIMITS_PATH.read_text(encoding="utf-8"))
        doc.pop(readings.REMOTE_LOAD_LIMIT_KEY, None)
        parsed = readings.parse_limits(doc)
        self.assertTrue(parsed["valid"])
        self.assertEqual(parsed["remote_load_max"], {"writer": 3.0, "review": 4.0})

        config, snapshot = remote_env(drop_limit_key=True)
        cases = ((writer_node(), 2.9, "remote-a"), (writer_node(), 3.0, "local"),
                 (review_node(), 3.9, "remote-a"), (review_node(), 4.0, "local"))
        for node, load1, placement in cases:
            with self.subTest(node=node["type"], load1=load1):
                result = route.route(node, config, with_load(snapshot, load_reading(load1)), ROUTE_NOW)
                self.assertEqual(result["placement"], placement)

    def test_present_key_sets_thresholds(self):
        key = {readings.REMOTE_LOAD_LIMIT_KEY: {"value": {"writer": 5, "review": 2.5}, "source": "synthetic"}}
        config, snapshot = remote_env(limits_extra=key)
        snap = with_load(snapshot, load_reading(4.2))
        self.assertEqual(route.route(writer_node(), config, snap, ROUTE_NOW)["placement"], "remote-a")
        self.assertEqual(route.route(review_node(), config, with_load(snapshot, load_reading(2.5)), ROUTE_NOW)["placement"], "local")
        self.assertEqual(readings.parse_limits(key)["remote_load_max"], {"writer": 5.0, "review": 2.5})

    def test_l5_invalid_value_makes_limits_invalid(self):
        base = json.loads(LIMITS_PATH.read_text(encoding="utf-8"))
        bad_values = (
            None, 3, "3", [3, 4], {"writer": 3, "review": 4},
            {"value": {"writer": 3}}, {"value": {"writer": 3, "review": 4, "vm": 1}},
            {"value": {"writer": "3", "review": 4}}, {"value": {"writer": 0, "review": 4}},
            {"value": {"writer": -1, "review": 4}}, {"value": {"writer": True, "review": 4}},
            {"value": {"writer": float("nan"), "review": 4}}, {"value": {"writer": 3, "review": float("inf")}},
            {"value": {"writer": 3, "review": 4}, "source": ""}, {"value": {"writer": 3, "review": 4}, "extra": "x"},
        )
        for bad in bad_values:
            with self.subTest(value=bad):
                doc = dict(base, **{readings.REMOTE_LOAD_LIMIT_KEY: bad})
                parsed = readings.parse_limits(doc)
                self.assertFalse(parsed["valid"])
                self.assertEqual(parsed["reason"], "invalid threshold in limits.json")
                self.assertFalse(readings.snapshot(parsed_limits=parsed, now=NOW_DT).get("capacity_fresh", False))
                self.assertEqual(readings.snapshot(parsed_limits=parsed, now=NOW_DT)["reason"], parsed["reason"])

                config, snapshot = remote_env(limits_extra={readings.REMOTE_LOAD_LIMIT_KEY: bad})
                result = route.route(writer_node(), config, with_load(snapshot, load_reading(1.0)), ROUTE_NOW)
                self.assertEqual(result["reason"], "invalid threshold in limits.json")

    def test_load_config_rejects_invalid_value(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            for name in ("routing.json", "lanes.json", "repo-policy.json"):
                (root / name).write_bytes((Path(__file__).resolve().parents[1] / "config" / name).read_bytes())
            doc = json.loads((Path(__file__).resolve().parents[1] / "config" / "limits.json").read_text(encoding="utf-8"))
            doc[readings.REMOTE_LOAD_LIMIT_KEY] = {"value": {"writer": 0, "review": 4}, "source": "synthetic"}
            (root / "limits.json").write_text(json.dumps(doc), encoding="utf-8")
            result = route.load_config(config_dir=root, enforce_launch_qualification=False)
        self.assertEqual(result, {"reason": "invalid threshold in limits.json"})


class SnapshotFixture(unittest.TestCase):
    def setUp(self):
        tmp = config_test_dir()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        script = self.root / "capacity.sh"
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
        (self.root / "readings-map.json").write_bytes(EXAMPLE_MAP_PATH.read_bytes())
        self.limits_path = self.root / "limits.json"
        self.limits_path.write_bytes(LIMITS_PATH.read_bytes())
        env = patch.dict(os.environ, {"WORKRO_CAPACITY_SCRIPT": str(script)})
        env.start()
        self.addCleanup(env.stop)
        self.cache = readings.RemoteLoadCache()
        self.base_runner = ps_runner(capacity_out=_fixture_text("capacity_summary_normal.txt"))

    def snapshot(self, now, **kwargs):
        kwargs.setdefault("run_cmd", self.base_runner)
        with workro_config_env(self.root):
            return readings.snapshot(limits_path=self.limits_path, now=now, remote_load_cache=self.cache, **kwargs)

    def write_remote_dispatch(self, **overrides):
        entry = {"script": str(FAKE_DISPATCH_SCRIPT), "host": SYNTH_HOST,
                 "worktree": "id:wt-1::/srv/synthetic/repo", "where": "local"}
        entry.update(overrides)
        entry = {k: v for k, v in entry.items() if v is not None}
        (self.root / "local-exec.json").write_text(json.dumps({"remote_dispatch": entry}), encoding="utf-8")


class L6CacheTest(SnapshotFixture):
    def test_l6_two_route_calls_in_cache_window_take_one_reading(self):
        calls = []

        def reader(now_dt):
            calls.append(now_dt)
            return {"placement": "remote-a", "load1": 4.2, "read_at": _iso(now_dt), "reason": None}

        config, env_snapshot = remote_env()
        decisions = []
        for offset in (0, 10):
            now = NOW_DT + timedelta(seconds=offset)
            snap = self.snapshot(now, remote_load_reader=reader)
            routed = dict(env_snapshot, remote_load=snap["remote_load"])
            decisions.append(route.route(review_node(), config, routed, _iso(now)))
        self.assertEqual(len(calls), 1)
        for result in decisions:
            self.assertEqual(result["lane_id"], "codex-local")
            self.assertEqual(excluded_reasons(result), [REASON])

        self.snapshot(NOW_DT + timedelta(seconds=readings.REMOTE_LOAD_CACHE_TTL_S + 1), remote_load_reader=reader)
        self.assertEqual(len(calls), 2)

    def test_missing_reading_is_cached_and_never_zero(self):
        calls = []

        def reader(now_dt):
            calls.append(now_dt)
            raise OSError("synthetic failure")

        first = self.snapshot(NOW_DT, remote_load_reader=reader)
        second = self.snapshot(NOW_DT + timedelta(seconds=5), remote_load_reader=reader)
        self.assertEqual(len(calls), 1)
        for snap in (first, second):
            self.assertIsNone(snap["remote_load"]["load1"])
            self.assertEqual(snap["remote_load"]["reason"], "remote_load_read_failed")


class SshReadingPathTest(SnapshotFixture):
    """The default reader goes through run_cmd with remote_dispatch's ssh call shape; run_cmd is faked."""

    def runner(self, reply):
        self.ssh_calls = []

        def run(argv, timeout=None, env=None):
            if argv and argv[0] == "ssh":
                self.ssh_calls.append((list(argv), timeout))
                return reply(argv)
            return self.base_runner(argv, timeout=timeout, env=env)

        return run

    def test_reads_loadavg_over_ssh_with_batchmode_and_cache(self):
        self.write_remote_dispatch()
        run = self.runner(lambda argv: (0, "4.20 3.10 2.00 3/512 4242\n"))
        first = self.snapshot(NOW_DT, run_cmd=run)
        second = self.snapshot(NOW_DT + timedelta(seconds=20), run_cmd=run)
        self.assertEqual(len(self.ssh_calls), 1)
        argv, timeout = self.ssh_calls[0]
        self.assertEqual(argv, ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", SYNTH_HOST,
                                "cat /proc/loadavg"])
        self.assertEqual(timeout, readings.REMOTE_LOAD_TIMEOUT_S)
        expected = {"placement": "remote-a", "load1": 4.2, "read_at": "2026-12-09T12:00:00Z", "reason": None}
        self.assertEqual(first["remote_load"], expected)
        self.assertEqual(second["remote_load"], expected)

    def test_failed_reads_are_missing_with_reason(self):
        self.write_remote_dispatch()

        def timeout(argv):
            raise subprocess.TimeoutExpired(argv, readings.REMOTE_LOAD_TIMEOUT_S)

        cases = (
            (lambda argv: (255, ""), "remote_load_read_failed"),
            (lambda argv: (0, "garbage\n"), "remote_load_unparsable"),
            (lambda argv: (0, ""), "remote_load_unparsable"),
            (lambda argv: (0, "-1 0 0 1/1 1\n"), "remote_load_unparsable"),
            (timeout, "remote_load_timeout"),
        )
        for reply, why in cases:
            with self.subTest(reason=why):
                self.cache.clear()
                snap = self.snapshot(NOW_DT, run_cmd=self.runner(reply))
                self.assertEqual(snap["remote_load"], readings.remote_load_missing(why))

    def test_unusable_remote_dispatch_entry_is_missing_without_ssh(self):
        for overrides, why in (({"host": None}, "remote_config_missing_remote_host"),
                               ({"script": None}, "remote_config_missing_remote_dispatch_script")):
            with self.subTest(reason=why):
                self.cache.clear()
                self.write_remote_dispatch(**overrides)
                snap = self.snapshot(NOW_DT, run_cmd=self.runner(lambda argv: (0, "0.1 0.1 0.1 1/1 1\n")))
                self.assertEqual(snap["remote_load"], readings.remote_load_missing(why))
                self.assertEqual(self.ssh_calls, [])

    def test_no_remote_dispatch_config_attaches_no_reading(self):
        snap = self.snapshot(NOW_DT, run_cmd=self.runner(lambda argv: (0, "0.1 0.1 0.1 1/1 1\n")))
        self.assertNotIn("remote_load", snap)
        self.assertEqual(self.ssh_calls, [])

    def test_local_saturation_snapshot_never_reads_remote_load(self):
        self.write_remote_dispatch()
        run = self.runner(lambda argv: (0, "0.1 0.1 0.1 1/1 1\n"))
        snap = self.snapshot(NOW_DT, run_cmd=run, include_accounts=False)
        self.assertNotIn("remote_load", snap)
        self.assertEqual(self.ssh_calls, [])


if __name__ == "__main__":
    unittest.main()
