"""Native agy quota collection and unhealthy gateway-row exclusion."""

import json
import os
import unittest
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
        rows = gs.norm_agy_usage(_usage_doc(), origin="agy", read_at=NOW_ISO)
        gemini = gs.code("agy", "Gemini Models")
        claude = gs.code("agy", "Claude and GPT models")
        self.assertEqual(
            [(r["account"], r["window"], r["remaining"], r["held"], r["channel"], r["kind"]) for r in rows],
            [
                (gemini, "Gemini Models/5h", 0.8, False, "agy", "subscription"),
                (gemini, "Gemini Models/weekly", 0.75, False, "agy", "subscription"),
                (gemini, "Gemini Models/5h", None, False, "agy", "subscription"),
                (claude, "Claude and GPT models/", None, False, "agy", "subscription"),
            ],
        )
        self.assertEqual(rows[0]["resets_at"], RESET)
        self.assertEqual(round(0.123456, 4), gs.norm_agy_usage({
            "status": "SUCCESS",
            "command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
                {"window": "5h", "remaining_fraction": 0.123456, "reset_time": RESET},
            ]}]}},
        }, origin="agy", read_at=NOW_ISO)[0]["remaining"])
        zero = gs.norm_agy_usage({
            "status": "SUCCESS",
            "command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
                {"window": "weekly", "remaining_fraction": 0, "reset_time": RESET},
            ]}]}},
        }, origin="agy", read_at=NOW_ISO)[0]
        self.assertEqual((zero["remaining"], zero["held"]), (0.0, True))
        for bad in (None, [], {"status": "FAIL"}, {"status": "SUCCESS"}, {"status": "SUCCESS", "command": {}}):
            with self.assertRaises(RuntimeError):
                gs.norm_agy_usage(bad, origin="agy", read_at=NOW_ISO)

    def _fetch(self, doc, agy_argv, agy_result):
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
                    {"gateway_cmd": GW, "agy_quota_argv": AGY}, AGY, result,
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

    def _snap(self, quota_text, agy_text=None):
        doc = {"gateway_cmd": GW}
        if agy_text is not None:
            doc["agy_quota_argv"] = AGY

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

    def _route(self, snap, group):
        from tests.test_route import RouteDirectLaneTest
        from workro.route import route

        routed = RouteDirectLaneTest()._fixture()
        routed["config"]["lanes"]["lanes"][2]["id"] = "agy-local"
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
        self.assertEqual(acct["account"], gs.code("agy", "Gemini Models"))
        self.assertEqual(acct["windows"], {"5h": 80, "7d": 75})
        self.assertEqual(acct["lane"], "agy")
        self.assertTrue(snap["capacity_fresh"])
        self.assertEqual(snap["local"]["state"], "enough")
        empty = next(row for row in snap["accounts"] if row["account"] == gs.code("agy", "Claude and GPT models"))
        self.assertEqual(empty["state"], "unknown")
        result = self._route(snap, "Gemini Models")
        self.assertEqual(result.get("lane_id"), "agy-local", result)
        self.assertEqual(result.get("account"), acct["account"], result)
        self.assertFalse(any(
            item.get("cand", "").startswith("agy-local/") and item.get("reason") == "account_reading_missing"
            for item in result.get("excluded") or []
        ), result)

    def _gateway_row(self, **extra):
        row = {
            "provider": "agy",
            "user": "s1",
            "readAt": NOW_ISO,
            "kind": "subscription",
            "status": "ok",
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
            {"status": "needs-sign-in"},
            {"error": "unhealthy"},
            {"windows": [{"name": "5 hours", "remaining": 90, "resetsAt": RESET, "needsSignIn": True},
                         {"name": "7 days", "remaining": 80, "resetsAt": RESET}]},
        )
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
