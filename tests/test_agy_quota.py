"""Native agy quota collection and unhealthy gateway-row exclusion."""

import json
import os
import unittest
import unittest.mock
from datetime import datetime, timezone
from pathlib import Path

from tests import config_test_dir
from workro import gateway_snapshot as gs
from workro import readings

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
NOW_ISO = "2026-12-09T12:00:00Z"
RESET = "2099-01-01T00:00:00Z"
GW = "/opt/workro-example/bin/gw"
AGY = ["/opt/workro-example/bin/agy", "-p", "/usage", "--output-format", "json"]
ACCT = "a1"
LIMITS = Path(__file__).resolve().parent / "fixtures" / "readings" / "limits.example.json"


def _usage_doc():
    return {
        "status": "SUCCESS",
        "command": {"data": {"groups": [
            {
                "name": "Gemini Models",
                "buckets": [
                    {"window": "5h", "remaining_fraction": 0.8, "reset_time": RESET},
                    {"window": "weekly", "remaining_fraction": 0.75, "reset_time": RESET},
                    {"window": "5h", "remaining_fraction": True},
                ],
            },
            {"name": "Claude and GPT models", "buckets": []},
        ]}},
    }


def _local_cmd(argv, timeout=None, env=None):
    if "worker-list" in argv:
        return 0, '{"ok": true, "result": {"workers": []}}'
    if argv[:1] == ["ps"]:
        return 0, ""
    raise AssertionError(argv)


class AgyQuotaTests(unittest.TestCase):
    def test_norm_agy_usage_parses_groups_and_keeps_empty(self):
        rows = gs.norm_agy_usage(_usage_doc(), origin="agy", read_at=NOW_ISO, account=ACCT)
        self.assertEqual(
            [(r["account"], r["window"], r["remaining"], r["held"], r["channel"], r["kind"]) for r in rows],
            [
                (ACCT, "Gemini Models/5h", 0.8, False, "agy", "subscription"),
                (ACCT, "Gemini Models/weekly", 0.75, False, "agy", "subscription"),
                (ACCT, "Gemini Models/5h", None, False, "agy", "subscription"),
                (ACCT, "Claude and GPT models/", None, False, "agy", "subscription"),
            ],
        )
        self.assertNotEqual(ACCT, gs.code("agy", "Gemini Models"))
        self.assertEqual(rows[0]["resets_at"], RESET)
        self.assertEqual(round(0.123456, 4), gs.norm_agy_usage({
            "status": "SUCCESS",
            "command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
                {"window": "5h", "remaining_fraction": 0.123456, "reset_time": RESET},
            ]}]}},
        }, origin="agy", read_at=NOW_ISO, account=ACCT)[0]["remaining"])
        zero = gs.norm_agy_usage({
            "status": "SUCCESS",
            "command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
                {"window": "weekly", "remaining_fraction": 0, "reset_time": RESET},
            ]}]}},
        }, origin="agy", read_at=NOW_ISO, account=ACCT)[0]
        self.assertEqual((zero["remaining"], zero["held"]), (0.0, True))
        for bad in (None, [], {"status": "FAIL"}, {"status": "SUCCESS"}, {"status": "SUCCESS", "command": {}}):
            with self.assertRaises(RuntimeError):
                gs.norm_agy_usage(bad, origin="agy", read_at=NOW_ISO, account=ACCT)
        with self.assertRaises(RuntimeError):
            gs.norm_agy_usage(_usage_doc(), origin="agy", read_at=NOW_ISO, account="Not A Token")

    def _fetch(self, doc, agy_argv, agy_result, lanes=None):
        calls = []

        def runner(argv, timeout_s, max_output_bytes, env):
            calls.append(list(argv))
            if list(argv) == list(agy_argv or []):
                return agy_result
            if argv[-2:] == ["quota", "--json"]:
                return 0, "[]", None
            return 1, "", "unused"

        with config_test_dir() as raw:
            cfg = Path(os.path.realpath(raw))
            cfg.joinpath("config.json").write_text(json.dumps(doc), encoding="utf-8")
            if lanes is not None:
                cfg.joinpath("lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
            snap = gs.fetch_snapshot(config_dir=cfg, runner=runner, now=NOW)
        return snap, calls

    def test_absent_or_failed_agy_is_unknown_not_enough(self):
        rows, src = gs.collect_agy_quota(
            None, origin="agy", read_at=NOW_ISO, timeout_s=5, max_output_bytes=1000,
            env=None, runner=lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran")),
        )
        self.assertEqual(src, {"status": "unknown", "error": "agy_argv_missing"})
        self.assertEqual(rows[0]["source"], "unknown")
        self.assertIsNone(rows[0]["remaining"])

        bare, calls = self._fetch({"gateway_cmd": GW}, None, (0, "{}", None))
        self.assertNotIn("agy", bare["sources"])
        self.assertFalse(any(row.get("channel") == "agy" for row in bare["quota"]))
        self.assertFalse(any(argv == AGY for argv in calls))

        cases = {
            "nonzero": (3, "", None),
            "timeout": (None, "", "timeout"),
            "parse": (0, "{", None),
            "status": (0, json.dumps({"status": "FAIL"}), None),
        }
        for label, result in cases.items():
            with self.subTest(label=label):
                snap, seen = self._fetch(
                    {"gateway_cmd": GW, "agy_quota_argv": AGY, "agy_quota_account": ACCT}, AGY, result,
                )
                self.assertEqual(snap["sources"]["agy"]["status"], "unknown")
                agy_rows = [row for row in snap["quota"] if row.get("channel") == "agy"]
                self.assertTrue(agy_rows)
                self.assertTrue(all(row["source"] == "unknown" and row["remaining"] is None for row in agy_rows))
                self.assertNotEqual(agy_rows[0].get("held"), True)
                self.assertIn(AGY, seen)
                accounts, _gen, _fresh = readings._accounts_from_gateway_snapshot(
                    snap, {"lanes": {"agy": {"required_windows": ["5h", "7d"], "group": "google"}},
                           "providers": {}, "valid": True},
                    NOW, 600,
                )
                self.assertFalse(any(acct["state"] == "enough" for acct in accounts))

        bad, _seen = self._fetch({"gateway_cmd": GW, "agy_quota_argv": "relative/agy"}, None, (0, "{}", None))
        self.assertEqual(bad["sources"]["agy"]["status"], "unknown")
        self.assertEqual(bad["sources"]["quota"]["status"], "ok")

        missing, missed = self._fetch(
            {"gateway_cmd": GW, "agy_quota_argv": AGY}, AGY, (0, json.dumps(_usage_doc()), None),
        )
        self.assertEqual(missing["sources"]["agy"]["error"], "agy_account_missing")
        self.assertNotIn(AGY, missed)
        self.assertTrue(all(
            row["source"] == "unknown" and row["remaining"] is None
            for row in missing["quota"] if row.get("channel") == "agy"
        ))

        lanes = {"lanes": [{"account_lane": "agy", "account_ref": ACCT}, {"account_lane": "codex", "account_ref": "c1"}]}
        via_lanes, lane_calls = self._fetch(
            {"gateway_cmd": GW, "agy_quota_argv": AGY}, AGY, (0, json.dumps(_usage_doc()), None), lanes,
        )
        self.assertEqual(via_lanes["sources"]["agy"]["status"], "ok")
        self.assertIn(AGY, lane_calls)
        self.assertTrue(all(
            row["account"] == ACCT for row in via_lanes["quota"] if row.get("source") == "measured" and row.get("channel") == "agy"
        ))
        mixed = {"lanes": [
            {"account_lane": "agy", "account_ref": ACCT},
            {"agent": "agy", "account_ref": "a2"},
        ]}
        ambiguous, amb_calls = self._fetch(
            {"gateway_cmd": GW, "agy_quota_argv": AGY}, AGY, (0, json.dumps(_usage_doc()), None), mixed,
        )
        self.assertEqual(ambiguous["sources"]["agy"]["error"], "agy_account_ambiguous")
        self.assertNotIn(AGY, amb_calls)
        self.assertEqual(ambiguous["sources"]["quota"]["status"], "ok")

    def test_shell_argv_is_never_executed(self):
        seen = []

        def runner(*args, **kwargs):
            seen.append(args)
            return 0, json.dumps(_usage_doc()), None

        rows, src = gs.collect_agy_quota(
            ["/bin/sh", "-c", "id"], origin="agy", read_at=NOW_ISO, timeout_s=5,
            max_output_bytes=1000, env=None, runner=runner, account=ACCT,
        )
        self.assertEqual(seen, [])
        self.assertEqual(src["status"], "unknown")
        self.assertEqual(src["error"], "invalid_gateway_cmd")
        self.assertEqual(rows[0]["source"], "unknown")
        self.assertIsNone(rows[0]["remaining"])

    def _snap(self, quota_text, agy_text=None):
        doc = {"gateway_cmd": GW}
        if agy_text is not None:
            doc["agy_quota_argv"] = AGY
            doc["agy_quota_account"] = ACCT

        def gw(argv, timeout_s, max_output_bytes, env):
            if list(argv) == AGY:
                return 0, agy_text, None
            if argv[-2:] == ["quota", "--json"]:
                return 0, quota_text, None
            return 1, "", "unused"

        tmp = config_test_dir()
        self.addCleanup(tmp.cleanup)
        cfg = Path(os.path.realpath(tmp.name))
        (cfg / "config.json").write_text(json.dumps(doc), encoding="utf-8")
        (cfg / "limits.json").write_bytes(LIMITS.read_bytes())
        (cfg / "readings-map.json").write_text(json.dumps({
            "lanes": {"agy": {"group": "google", "family": "google", "required_windows": ["5h", "7d"]}},
            "providers": {},
        }), encoding="utf-8")
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "WORKRO_CONFIG_DIR": str(cfg),
        }
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            snap = readings.snapshot(
                limits_path=cfg / "limits.json", now=NOW, run_cmd=_local_cmd, gateway_runner=gw,
            )
        self.assertNotIn("reason", snap)
        return snap

    def _route(self, snap, group, account_ref=None):
        from tests.test_route import RouteDirectLaneTest
        from workro.route import route

        routed = RouteDirectLaneTest()._fixture()
        routed["config"]["lanes"]["lanes"][2]["id"] = "agy-local"
        if account_ref is not None:
            routed["config"]["lanes"]["lanes"][2]["account_ref"] = account_ref
        routed["config"]["routing"]["ratings"][0]["group"] = group
        routed["config"]["routing"]["groups"].setdefault(group, ["google"])
        routed["snapshot"]["accounts"] = snap["accounts"]
        routed["snapshot"]["taken_at"] = snap["taken_at"]
        routed["snapshot"]["capacity_fresh"] = snap["capacity_fresh"]
        routed["snapshot"]["local"] = snap["local"]
        routed["now"] = snap["taken_at"]
        return route(routed["node"], routed["config"], routed["snapshot"], routed["now"])

    def test_fresh_agy_reading_routes_agy_local(self):
        snap = self._snap("[]", json.dumps(_usage_doc()))
        acct = next(row for row in snap["accounts"] if row["group"] == "Gemini Models")
        self.assertEqual(acct["state"], "enough")
        self.assertEqual(acct["account"], ACCT)
        self.assertEqual(acct["windows"], {"5h": 80, "7d": 75})
        self.assertEqual(acct["lane"], "agy")
        self.assertTrue(snap["capacity_fresh"])
        self.assertEqual(snap["local"]["state"], "enough")
        empty = next(row for row in snap["accounts"] if row["group"] == "Claude and GPT models")
        self.assertEqual(empty["account"], ACCT)
        self.assertEqual(empty["state"], "unknown")
        result = self._route(snap, "Gemini Models")
        self.assertEqual(result.get("lane_id"), "agy-local", result)
        self.assertEqual(result.get("account"), ACCT, result)
        bound = self._route(snap, "Gemini Models", ACCT)
        self.assertEqual(bound.get("lane_id"), "agy-local", bound)
        self.assertEqual(bound.get("account"), ACCT, bound)
        stale = self._route(snap, "Gemini Models", "a2")
        self.assertTrue(any(
            item.get("reason") == "lane_unavailable:agy-local:reading_stale"
            for item in stale.get("excluded") or []
        ), stale)
        self.assertNotEqual(stale.get("account"), ACCT)

    def _gateway_row(self, **extra):
        row = {
            "provider": "agy",
            "user": "s1",
            "readAt": NOW_ISO,
            "kind": "subscription",
            "windows": [
                {"name": "5 hours", "remaining": 90, "resetsAt": RESET},
                {"name": "7 days", "remaining": 80, "resetsAt": RESET},
            ],
        }
        row.update(extra)
        return row

    def test_revoked_unhealthy_or_missing_windows_never_score_enough(self):
        healthy = self._snap(json.dumps([self._gateway_row(error="ok")]))
        ok = self._route(healthy, "google")
        self.assertEqual(ok.get("lane_id"), "agy-local", ok)
        self.assertEqual(ok.get("account"), gs.code("agy", "s1"), ok)

        flagged = (
            {"revoked": True},
            {"Status": "revoked"},
            {"Error": "revoked"},
            {"status": False},
            {"status": 0},
            {"status": "needs-sign-in"},
            {"error": "unhealthy"},
            {"windows": [{"name": "5 hours", "remaining": 90, "resetsAt": RESET, "needsSignIn": True},
                         {"name": "7 days", "remaining": 80, "resetsAt": RESET}]},
        )
        for extra in ({"error": "OK"}, {"revoked": "False"}, {"revoked": "No"}, {"revoked": "0"}):
            with self.subTest(ok=sorted(extra)):
                snap = self._snap(json.dumps([self._gateway_row(**extra)]))
                self.assertTrue(any(row["state"] == "enough" for row in snap["accounts"]), extra)
                self.assertEqual(self._route(snap, "google").get("lane_id"), "agy-local")
        for extra in flagged:
            with self.subTest(extra=sorted(extra)):
                snap = self._snap(json.dumps([self._gateway_row(**extra)]))
                self.assertTrue(snap["accounts"])
                self.assertTrue(all(row["state"] == "unknown" for row in snap["accounts"]))
                result = self._route(snap, "google")
                self.assertNotEqual(result.get("account"), gs.code("agy", "s1"))
                self.assertIn(
                    {"cand": "agy-local/gemini-4-carbon/%s" % gs.code("agy", "s1"), "reason": "capacity_unknown"},
                    result.get("excluded") or [],
                )

        mixed = [
            self._gateway_row(),
            self._gateway_row(windows=[]),
        ]
        snap = self._snap(json.dumps(mixed))
        self.assertTrue(all(row["state"] == "unknown" for row in snap["accounts"]))
        result = self._route(snap, "google")
        self.assertIn("capacity_unknown", [item["reason"] for item in result.get("excluded") or []])

    def _filled(self, name):
        return {"name": name, "buckets": [
            {"window": "5h", "remaining_fraction": 0.8, "reset_time": RESET},
            {"window": "weekly", "remaining_fraction": 0.8, "reset_time": RESET},
        ]}

    def _map_agy(self, groups, account):
        rows = gs.norm_agy_usage(
            {"status": "SUCCESS", "command": {"data": {"groups": groups}}},
            origin="agy", read_at=NOW_ISO, account=account,
        )
        accounts, _generated, fresh = readings._accounts_from_gateway_snapshot(
            {"quota": rows, "sources": {"agy": {"status": "ok"}, "quota": {"status": "ok"}}},
            {"valid": True, "providers": {}, "lanes": {"agy": {
                "group": "google", "family": "google", "paid": False, "required_windows": ["5h", "7d"],
            }}},
            NOW, 600,
        )
        self.assertTrue(fresh)
        return accounts

    def test_distinct_agy_accounts_stay_distinct_for_dual_review(self):
        from tests.test_replay import fixture
        from workro.route import parse_accounts, route

        shared = self._map_agy([self._filled("Gemini Models"), self._filled("Claude and GPT models")], ACCT)
        self.assertEqual({row["account"] for row in shared}, {ACCT})
        self.assertEqual({row["state"] for row in shared}, {"enough"})
        s1 = fixture("S1")
        agy_lane = next(dict(item) for item in s1["config"]["lanes"]["lanes"] if item["id"] == "agy-local")
        agy_claude = dict(agy_lane, id="agy-claude", agent="claude", priority=1)
        s1["config"]["lanes"]["lanes"] = [agy_lane, agy_claude]
        s1["config"]["routing"]["groups"].update({
            "Gemini Models": ["google"], "Claude and GPT models": ["anthropic"],
        })
        s1["config"]["routing"]["group_members"] = {
            "Gemini Models": [ACCT], "Claude and GPT models": [ACCT],
        }
        s1["config"]["routing"]["ratings"] = [
            {"id": "review-agy-gemini", "source": "owner line", "task_type": "review", "agent": "agy",
             "family": "google", "group": "Gemini Models", "model": "gemini-2.5-pro", "effort": "high", "priority": 1},
            {"id": "review-agy-claude", "source": "owner line", "task_type": "review", "agent": "claude",
             "family": "anthropic", "group": "Claude and GPT models", "model": "claude-sonnet-4-6",
             "effort": "high", "priority": 2},
        ]
        s1["snapshot"]["accounts"] = shared
        s1["snapshot"]["key_allow"] = [
            {"key": "key-a", "account": ACCT, "model": "gemini-2.5-pro", "allowed": True},
            {"key": "key-a", "account": ACCT, "model": "claude-sonnet-4-6", "allowed": True},
        ]
        self.assertIsNotNone(parse_accounts(shared, s1["config"]["routing"], s1["config"]["lanes"]))
        blocked = route(s1["node"], s1["config"], s1["snapshot"], s1["now"])
        self.assertEqual(blocked.get("reason"), "two_reviewer_families_unavailable", blocked)

        other = self._map_agy([self._filled("Claude and GPT models")], "a2")
        self.assertEqual(other[0]["account"], "a2")
        self.assertNotEqual(other[0]["account"], ACCT)
        s1["snapshot"]["accounts"] = [row for row in shared if row["group"] == "Gemini Models"] + other
        s1["config"]["routing"]["group_members"]["Claude and GPT models"] = ["a2"]
        s1["snapshot"]["key_allow"][1]["account"] = "a2"
        paired = route(s1["node"], s1["config"], s1["snapshot"], s1["now"])
        self.assertEqual((paired.get("account"), paired.get("family")), (ACCT, "google"), paired)
        self.assertEqual(
            (paired["second_reviewer"]["account"], paired["second_reviewer"]["family"]),
            ("a2", "anthropic"), paired,
        )
