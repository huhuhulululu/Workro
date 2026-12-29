"""Tests for workro.readings and scripts/probe-local.sh (stdlib unittest only)."""

import json
import os
import re
import subprocess
import unittest
from datetime import datetime, timezone
from pathlib import Path

from unittest.mock import patch
from tests import config_test_dir
from tests._helpers_readings_boundary import (
    EXAMPLE_MAP_PATH,
    FIXTURES_DIR,
    LIMITS_PATH,
    forbid_bash,
    REPO_ROOT,
    _fake_runner,
    _fixture_text,
    _parse_cap,
    assert_account_row,
    codex_local_lane,
    cursor_models_map,
    cursor_routing,
    flat_limits,
    ps_runner,
    readings_map,
    review_node,
    review_rating,
    run_gateway_snapshot,
    run_probe_local,
    wrapped_limits,
    workro_config_env,
)

from workro import gateway_snapshot
from workro import readings

ALLOWED_LANES = frozenset({
    "codex",
    "grok",
    "cursor",
    "agy",
    "claude",
    "gemini",
    "openai",
    "anthropic",
    "provider-a",
})
ALLOWED_FAMILIES = frozenset({"openai", "anthropic", "google", "xai", "cursor"})
ALLOWED_STATES = frozenset({"enough", "exhausted", "unknown"})
ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


class ReadingsFixtureTest(unittest.TestCase):
    def setUp(self):
        tmp = config_test_dir()
        self.addCleanup(tmp.cleanup)
        tmp_real = Path(os.path.realpath(tmp.name))
        self.capacity_script = tmp_real / "capacity.sh"
        self.capacity_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.capacity_script.chmod(0o755)
        env = patch.dict(
            os.environ,
            {
                "WORKRO_CONFIG_DIR": str(tmp_real),
                "WORKRO_CAPACITY_SCRIPT": str(self.capacity_script),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.limits_path = tmp_real / "limits.json"
        self.limits_path.write_bytes(LIMITS_PATH.read_bytes())
        (tmp_real / "readings-map.json").write_bytes(EXAMPLE_MAP_PATH.read_bytes())


class TestReadingsSchemaAndParsing(ReadingsFixtureTest):
    def _assert_valid_snapshot_schema(self, snap):
        self.assertEqual(set(snap.keys()), {"taken_at", "capacity_fresh", "accounts", "key_allow", "local"})
        self.assertIs(type(snap["capacity_fresh"]), bool)
        self.assertRegex(snap["taken_at"], ISO_UTC_RE)
        self.assertIsInstance(snap["accounts"], list)
        self.assertIsInstance(snap["key_allow"], list)
        self.assertIsInstance(snap["local"], dict)
        self.assertEqual(
            set(snap["local"].keys()),
            {"active_workers", "orphans_excluded", "external_procs", "state"},
        )
        self.assertIn(snap["local"]["state"], ALLOWED_STATES)
        if snap["local"]["active_workers"] is not None:
            self.assertIsInstance(snap["local"]["active_workers"], int)
            self.assertGreaterEqual(snap["local"]["active_workers"], 0)
        if snap["local"]["orphans_excluded"] is not None:
            self.assertIsInstance(snap["local"]["orphans_excluded"], int)
            self.assertGreaterEqual(snap["local"]["orphans_excluded"], 0)
        if snap["local"]["external_procs"] is not None:
            self.assertIsInstance(snap["local"]["external_procs"], int)
            self.assertGreaterEqual(snap["local"]["external_procs"], 0)

        for acct in snap["accounts"]:
            self.assertEqual(
                set(acct.keys()) - {"capacity_unavailable"},
                {
                    "lane",
                    "account",
                    "family",
                    "group",
                    "paid",
                    "state",
                    "windows",
                    "cooldown_until",
                    "reset_at",
                },
            )
            self.assertIn(acct["lane"], ALLOWED_LANES)
            self.assertIn(acct["family"], ALLOWED_FAMILIES)
            self.assertIsInstance(acct["account"], str)
            self.assertTrue(acct["account"])
            self.assertIsNone(EMAIL_RE.search(acct["account"]))
            self.assertIsInstance(acct["group"], str)
            self.assertTrue(acct["group"])
            self.assertIsInstance(acct["paid"], bool)
            self.assertIn(acct["state"], ALLOWED_STATES)
            self.assertLessEqual(set(acct["windows"].keys()), {"5h", "7d", "cursor_models", "balance"})
            if not acct["paid"]:
                # Subscription rows keep 5h/7d keys (None where unknown) and never carry balance.
                self.assertIn("5h", acct["windows"])
                self.assertIn("7d", acct["windows"])
                self.assertNotIn("balance", acct["windows"])
            if "balance" in acct["windows"]:
                bal = acct["windows"]["balance"]
                self.assertIsInstance(bal, float)
                self.assertTrue(bal >= 0 and bal != float("inf"))
            for wval in acct["windows"].values():
                self.assertTrue(wval is None or isinstance(wval, (int, float)))
            if acct["cooldown_until"] is not None:
                self.assertRegex(acct["cooldown_until"], ISO_UTC_RE)
            if acct["reset_at"] is not None:
                self.assertRegex(acct["reset_at"], ISO_UTC_RE)

        for entry in snap["key_allow"]:
            self.assertEqual(set(entry.keys()), {"key", "account", "model", "allowed", "why"})
            self.assertIsInstance(entry["key"], str)
            self.assertIsInstance(entry["account"], str)
            self.assertIsInstance(entry["model"], str)
            self.assertTrue(entry["allowed"] is None or isinstance(entry["allowed"], bool))
            self.assertIn(entry["why"], {"served", "not_served", "not_in_catalog", "unknown"})

        # Ensure zero emails anywhere in serialized snapshot.
        raw_json = json.dumps(snap, ensure_ascii=False)
        self.assertIsNone(EMAIL_RE.search(raw_json))

    def test_normal_snapshot_parses_all_lanes_states_windows_and_paid(self):
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        runner = ps_runner(
            capacity_out=_fixture_text("capacity_summary_normal.txt"),
        )
        # Load synthetic example map via WORKRO_CONFIG_DIR/readings-map.json.
        with config_test_dir() as cfg_tmp:
            (Path(cfg_tmp) / "readings-map.json").write_text(
                EXAMPLE_MAP_PATH.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            with workro_config_env(cfg_tmp):
                snap = readings.snapshot(limits_path=self.limits_path, now=now, run_cmd=runner)

        self._assert_valid_snapshot_schema(snap)
        self.assertEqual(snap["taken_at"], "2026-12-09T17:47:29Z")
        self.assertEqual(runner.capacity_envs[0].get("WF_CAPACITY_MAX_AGE_SEC"), "600")

        by_key = {(a["lane"], a["account"], a["group"]): a for a in snap["accounts"]}

        # Unsupported lane 'other-prov' must not pollute enum-validated lanes.
        self.assertFalse(any(a["account"] == "acct-o" for a in snap["accounts"]))

        # state, family, paid, windows, reset_at. None family/paid/windows means that field was not asserted.
        rows = (
            (("codex", "acct-c", "group-a"), "enough", "openai", False, {"5h": 100, "7d": 23}, "2026-12-09T22:47:00Z", False),
            (("codex", "acct-d", "group-a"), "exhausted", None, None, {"5h": 100, "7d": 0}, "2026-12-10T07:43:00Z", False),
            (("codex", "acct-f", "group-a"), "enough", None, None, {"5h": 100, "7d": 43}, None, False),
            (("grok", "acct-b", "group-b"), "exhausted", "xai", False, {"5h": None, "7d": 0}, None, False),
            (("cursor", "acct-a", "group-c"), "enough", "cursor", False, None, "2026-12-13T05:11:00Z", False),
            (("anthropic", "acct-h", "group-d"), "enough", "anthropic", True, None, None, False),
            (("openai", "acct-i", "group-a"), "exhausted", None, True, None, None, False),
            (("openai", "acct-j", "group-a"), "enough", None, True, None, None, False),
            (("provider-a", "acct-n", "group-a"), "enough", "openai", True, None, None, False),
            (("gemini", "acct-k", "group-e"), "enough", "google", True, None, None, False),
            (("claude", "acct-q", "group-d"), "unknown", None, False, {"5h": None, "7d": 42}, None, False),
            (("agy", "acct-p", "Gemini Models"), "enough", "google", False, {"5h": 74, "7d": 53}, None, False),
            (("agy", "acct-p", "Claude and GPT models"), "exhausted", "anthropic", None, {"5h": 88, "7d": 0}, "2026-12-13T13:54:00Z", True),
        )
        for key, state, family, paid, windows, reset_at, not_enough in rows:
            with self.subTest(account=key):
                kwargs = {"state": state, "not_enough": not_enough}
                if family is not None:
                    kwargs["family"] = family
                if paid is not None:
                    kwargs["paid"] = paid
                if windows is not None:
                    kwargs["windows"] = windows
                # reset_at is asserted only when the original case named it.
                # A sentinel distinguishes "not checked" from assertIsNone.
                if key == ("anthropic", "acct-h", "group-d"):
                    kwargs["reset_at"] = None
                elif key in {
                    ("codex", "acct-c", "group-a"),
                    ("codex", "acct-d", "group-a"),
                    ("cursor", "acct-a", "group-c"),
                    ("agy", "acct-p", "Claude and GPT models"),
                }:
                    kwargs["reset_at"] = reset_at
                assert_account_row(self, by_key[key], **kwargs)

        # Key allow: no read-only key->account reader in old repo => allowed=None for every account.
        self.assertTrue(len(snap["key_allow"]) > 0)
        self.assertTrue(all(k["allowed"] is None for k in snap["key_allow"]))
        acct_handles = {a["account"] for a in snap["accounts"]}
        key_acct_handles = {k["account"] for k in snap["key_allow"]}
        self.assertEqual(key_acct_handles, acct_handles)

        # Local lane: live + unverifiable-with-agent both count as active.
        self.assertEqual(snap["local"]["active_workers"], 2)
        self.assertEqual(snap["local"]["orphans_excluded"], 0)
        self.assertEqual(snap["local"]["external_procs"], 8)
        self.assertEqual(snap["local"]["state"], "enough")


class TestReadingsNegativeRules(ReadingsFixtureTest):
    """Negative tests: removing any rule turns its test red."""

    def test_paused_agy_rows_keep_capacity_unavailability(self):
        summary = _fixture_text("capacity_summary_normal.txt")
        summary = summary.replace("部分受限   12-13T13:54Z", "暂停     12-13T13:54Z")
        now = datetime(2026, 12, 9, 17, 48, tzinfo=timezone.utc)
        rows = readings.parse_capacity_summary(summary, now=now)
        agy = [row for row in rows if row["lane"] == "agy"]
        self.assertEqual(len(agy), 2)
        self.assertEqual([row.get("capacity_unavailable") for row in agy], ["paused", "paused"])

    def test_negative_partial_restricted_agy_never_marks_non_enough_group_enough(self):
        """Rule: 部分受限 must be per-group; only groups explicitly marked 够用 can be enough."""
        now = datetime(2026, 12, 30, 23, 56, 0, tzinfo=timezone.utc)
        edge_map = {
            "lanes": {"agy": {"group": "google", "required_windows": ["5h", "7d"]}},
            "providers": {},
            "valid": True,
        }
        accounts = _parse_cap(
            _fixture_text("capacity_summary_edge_cases.txt"), now=now, readings_map=edge_map,
        )
        by_key = {(a["lane"], a["account"], a["group"]): a for a in accounts}

        # 余量低 maps to exhausted (never enough) and rolls Dec -> Jan year properly.
        low1 = by_key[("codex", "acct-low1", "unknown")]
        self.assertEqual(low1["state"], "exhausted")
        self.assertEqual(low1["reset_at"], "2027-01-02T03:04:00Z")

        # Agy overall '可用' with one '确认够用' and one '未知' group => unknown group stays unknown!
        agy2_gem = by_key[("agy", "acct-agy2", "Gemini Models")]
        agy2_cld = by_key[("agy", "acct-agy2", "Claude and GPT models")]
        self.assertEqual(agy2_gem["state"], "enough")
        self.assertEqual(agy2_cld["state"], "unknown")

        # Agy '部分受限' WITHOUT '够用的组' report: missing-5h group is unknown, explicit 0% group is exhausted!
        agy3_gem = by_key[("agy", "acct-agy3", "Gemini Models")]
        agy3_cld = by_key[("agy", "acct-agy3", "Claude and GPT models")]
        self.assertEqual(agy3_gem["state"], "unknown")
        self.assertEqual(agy3_cld["state"], "exhausted")

        # Agy overall '未知' => all groups unknown.
        agy4_entries = [a for a in accounts if a["account"] == "acct-agy4"]
        self.assertTrue(agy4_entries)
        for entry in agy4_entries:
            self.assertEqual(entry["state"], "unknown")

        # Failed claude source row ('claude - - 未知') has no usable account handle => omitted.
        cld_err = [a for a in accounts if a["lane"] == "claude"]
        self.assertEqual(len(cld_err), 0)

    def test_negative_stale_reading_forces_all_accounts_and_key_allow_unknown(self):
        """Rule: reading older than limits.json freshness_s (600) is unknown (never enough)."""
        text = _fixture_text("capacity_summary_stale.txt")
        # Exactly 600s old => still fresh.
        at_600s = datetime(2026, 12, 9, 17, 40, 0, tzinfo=timezone.utc)
        fresh = _parse_cap(text, now=at_600s)
        self.assertTrue(all(a["state"] == "enough" for a in fresh))

        # 601s old => stale => ALL accounts MUST become unknown!
        at_601s = datetime(2026, 12, 9, 17, 40, 1, tzinfo=timezone.utc)
        stale_runner = ps_runner(
            capacity_out=text,
        )

        def fake_key_allow(accounts_list):
            return [
                {"key": "k1", "account": a["account"], "model": "codex/*", "allowed": True}
                for a in accounts_list
            ]

        snap = readings.snapshot(
            limits_path=self.limits_path,
            now=at_601s,
            run_cmd=stale_runner,
            key_allow_provider=fake_key_allow,
        )
        self.assertTrue(len(snap["accounts"]) >= 3)
        for acct in snap["accounts"]:
            self.assertEqual(acct["state"], "unknown", "Stale account leaked non-unknown: %r" % (acct,))
        for ka in snap["key_allow"]:
            self.assertIsNone(ka["allowed"], "Stale key_allow leaked non-null allowed: %r" % (ka,))

    def test_negative_custom_limits_json_freshness_enforced(self):
        """Rule: freshness_s comes from limits.json (supports flat or {value, source} schema)."""
        text = _fixture_text("capacity_summary_stale.txt")  # 17:30:00Z
        at_301s = datetime(2026, 12, 9, 17, 35, 1, tzinfo=timezone.utc)

        for label, payload in (
            ("flat", flat_limits(300, (2, 3), 12)),
            ("sourced", wrapped_limits(300, (2, 3), 12, source="default-unsourced")),
        ):
            with self.subTest(schema=label), config_test_dir() as tmp:
                limits_file = Path(tmp) / "limits.json"
                limits_file.write_text(json.dumps(payload), encoding="utf-8")
                runner = ps_runner(
                    capacity_out=text,
                )
                snap = readings.snapshot(now=at_301s, limits_path=limits_file, run_cmd=runner)
                self.assertEqual(runner.capacity_envs[0].get("WF_CAPACITY_MAX_AGE_SEC"), "300")
                self.assertTrue(snap["accounts"])
                for acct in snap["accounts"]:
                    self.assertEqual(acct["state"], "unknown")

    def test_negative_missing_header_timestamp_is_unknown(self):
        """Rule: missing 生成于 timestamp cannot prove freshness => unknown, never enough."""
        text = (
            "通道       账户      关键窗口剩余          状态     重置/恢复    来源\n"
            "codex    acct-nt1  5 hours 100% · 7 days 90% 可用 12-09T22:47Z 实测/remote\n"
        )
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        accounts = _parse_cap(text, now=now)
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]["account"], "acct-nt1")
        self.assertEqual(accounts[0]["state"], "unknown")

    def test_negative_malformed_and_missing_column_rows_are_unknown(self):
        """Rule: missing columns / unparsable status / '*' failure => unknown, never enough."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        accounts = _parse_cap(_fixture_text("capacity_summary_malformed.txt"), now=now)
        by_acct = {a["account"]: a for a in accounts}

        self.assertIn("acct-m1", by_acct)
        self.assertEqual(by_acct["acct-m1"]["state"], "unknown")

        self.assertIn("acct-m2", by_acct)
        self.assertEqual(by_acct["acct-m2"]["state"], "unknown")

        self.assertIn("acct-m3", by_acct)
        self.assertEqual(by_acct["acct-m3"]["state"], "unknown")

        # Valid claude row in same table still parses cleanly.
        self.assertEqual(by_acct["acct-m4"]["state"], "enough")
        self.assertEqual(by_acct["acct-m4"]["windows"], {"5h": 50, "7d": 60})

        # '*' error row must not emit lane='*' or synthesize account='unknown' placeholders.
        self.assertTrue(all(a["lane"] in ALLOWED_LANES for a in accounts))
        self.assertFalse(any(a["account"] == "unknown" for a in accounts))
        self.assertFalse(any(a["lane"] == "cursor" for a in accounts))

    def test_negative_capacity_timeout_or_nonzero_exit_never_returns_enough(self):
        """Rule: timeout or non-zero exit from capacity.sh => accounts unknown, never enough."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        partial_ok = _fixture_text("capacity_summary_stale.txt").replace(
            "17:30:00Z", "17:47:30Z"
        )

        # Case 1: Non-zero exit even with partial '可用' stdout.
        runner_nz = ps_runner(
            capacity_rc=1,
            capacity_out=partial_ok,
        )
        snap_nz = readings.snapshot(limits_path=self.limits_path, now=now, run_cmd=runner_nz)
        self.assertTrue(snap_nz["accounts"])
        for acct in snap_nz["accounts"]:
            self.assertEqual(acct["state"], "unknown")

        # Case 2: TimeoutExpired.
        runner_to = ps_runner(
            capacity_exc=subprocess.TimeoutExpired(cmd=["bash"], timeout=10),
        )
        snap_to = readings.snapshot(limits_path=self.limits_path, now=now, run_cmd=runner_to)
        self.assertEqual(snap_to["accounts"], [])
        self.assertFalse(any(a["account"] == "unknown" for a in snap_to["accounts"]))

        # Case 3: Missing script / FileNotFoundError.
        runner_missing = ps_runner(
            capacity_exc=FileNotFoundError("no such file"),
        )
        snap_missing = readings.snapshot(limits_path=self.limits_path, now=now, run_cmd=runner_missing)
        self.assertEqual(snap_missing["accounts"], [])
        self.assertFalse(any(a["account"] == "unknown" for a in snap_missing["accounts"]))

    def test_negative_email_and_secret_handles_scrubbed(self):
        """Rule: account ids must be handles, NEVER emails or secret tokens."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        fake_email = "alice.person" + "@" + "example.invalid"
        fake_secret = "sk" + "-liveSecretToken987654"
        raw = (
            "实时余量（阈值 10%%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                状态     重置/恢复        来源\n"
            "codex    %s  5 hours 100%% · 7 days 80%%  可用     12-09T22:47Z   实测/remote\n"
            "openai   %s  余额≈$10.00（网关估）        可用     -               实测/remote\n"
        ) % (fake_email, fake_secret)
        accounts = _parse_cap(raw, now=now)
        self.assertEqual(len(accounts), 2)
        serialized = json.dumps(accounts, ensure_ascii=False)
        self.assertNotIn(fake_email, serialized)
        self.assertNotIn("@", serialized)
        self.assertNotIn(fake_secret, serialized)
        for acct in accounts:
            self.assertTrue(acct["account"].startswith("acct-"))

    def test_negative_corrupt_limits_json_and_future_skew_fail_closed(self):
        """Rule: corrupt limits.json or excessive future timestamp fails closed to unknown."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        cap_out = _fixture_text("capacity_summary_normal.txt")

        # Corrupt limits.json stops collection and reports the invalid file.
        with config_test_dir() as tmp:
            bad_limits = Path(tmp) / "limits.json"
            bad_limits.write_text("{not-json", encoding="utf-8")
            snap = readings.snapshot(
                now=now,
                limits_path=bad_limits,
                run_cmd=ps_runner(
                    capacity_out=cap_out,
                ),
            )
            self.assertEqual(snap["accounts"], [])
            self.assertIn("invalid JSON: limits.json", snap["reason"])
            self.assertEqual(snap["local"]["state"], "unknown")

        # Suspicious future timestamp (>60s ahead of now) => stale/unknown.
        future_cap = cap_out.replace("2026-12-09T17:47:29Z", "2026-12-09T17:55:00Z")
        future_accounts = _parse_cap(future_cap, now=now)
        self.assertTrue(future_accounts)
        self.assertTrue(all(a["state"] == "unknown" for a in future_accounts))

    def test_negative_empty_capacity_stdout_and_orca_cursor_loop_fail_closed(self):
        """Rule: missing table header, bad ps text, or looping Orca cursor fail closed."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        loop_page = json.dumps({
            "ok": True,
            "result": {
                "workers": [
                    {"dispatchId": "ctx_loop", "state": "ready", "liveness": "live", "terminalState": "active", "host": "local"}
                ],
                "nextCursor": "same-cursor",
            },
        })
        snap = readings.snapshot(
            limits_path=self.limits_path,
            now=now,
            run_cmd=_fake_runner(
                capacity_out="not a table at all\n",
                orca_pages={None: loop_page, "same-cursor": loop_page},
                ps_comm_out="garbage-not-pid\n",
                ps_args_out="garbage-not-pid\n",
            ),
        )
        self.assertEqual(snap["accounts"], [])
        self.assertFalse(any(a["account"] == "unknown" for a in snap["accounts"]))
        self.assertIsNone(snap["local"]["active_workers"])
        self.assertIsNone(snap["local"]["orphans_excluded"])
        self.assertIsNone(snap["local"]["external_procs"])
        self.assertEqual(snap["local"]["state"], "unknown")

    def test_negative_non_agy_partial_and_agy_unknown_override(self):
        """Rule: non-agy 部分受限 => unknown; agy overall 未知/暂停 overrides any 确认够用 text."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        raw = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                                         状态     重置/恢复      来源\n"
            "codex    acct-np1  5 hours 100% · 7 days 80%                            部分受限   12-09T22:47Z 实测/remote\n"
            "agy      acct-ov1  Gemini Models/5h 90% · 够用的组：Gemini Models（Gemini Models 确认够用） 未知     -            实测/agy\n"
            "agy      acct-ov2  Gemini Models/5h 90% · 够用的组：Gemini Models（Gemini Models 确认够用） 暂停     -            实测/agy\n"
        )
        accounts = _parse_cap(raw, now=now)
        by_acct = {a["account"]: a for a in accounts}
        self.assertEqual(by_acct["acct-np1"]["state"], "unknown")
        self.assertEqual(by_acct["acct-ov1"]["state"], "unknown")
        self.assertEqual(by_acct["acct-ov2"]["state"], "exhausted")

    def test_negative_agy_unparsed_or_missing_windows_never_fallback_to_enough(self):
        """P1(1): AGY row with unparsed or missing window fields must be unknown, never enough."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        raw = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                                         状态     重置/恢复      来源\n"
            "agy      acct-a    unparsable-windows-blob                              可用     -            实测/agy\n"
            "agy      acct-b    -                                                    可用     -            实测/agy\n"
            "agy      acct-c    Gemini Models/weekly 53% · 够用的组：Gemini Models（Gemini Models 确认够用） 可用     -            实测/agy\n"
            "agy      acct-d    Gemini Models/5h 80% · Gemini Models/weekly - · 够用的组：Gemini Models（Gemini Models 确认够用） 可用     -            实测/agy\n"
            "agy      acct-e    Gemini Models/5h 80% · Gemini Models/weekly bad% · 够用的组：Gemini Models（Gemini Models 确认够用） 可用     -            实测/agy\n"
            "agy      acct-f    够用的组：Gemini Models（Gemini Models 确认够用）      部分受限   -            实测/agy\n"
        )
        accounts = _parse_cap(raw, now=now)
        by_acct = {a["account"]: a for a in accounts}
        for handle in ("acct-a", "acct-b", "acct-c", "acct-d", "acct-e", "acct-f"):
            self.assertIn(handle, by_acct)
            self.assertEqual(
                by_acct[handle]["state"],
                "unknown",
                "AGY %s with unparsed/missing windows fell back to %r" % (handle, by_acct[handle]["state"]),
            )

    def test_negative_agy_required_windows_enforced_via_load_and_snapshot(self):
        """R4 P1: AGY required_windows from WORKRO_CONFIG_DIR/readings-map.json must be present & parsed."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        # Repro: map requires 'Claude and GPT models/5h', row has only the two Gemini windows.
        row_gemini_only = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                                         状态     重置/恢复      来源\n"
            "agy      acct-a    Gemini Models/weekly 53% · Gemini Models/5h 74% · 够用的组：Gemini Models（Gemini Models 确认够用） 可用     -            实测/agy\n"
        )
        # Unparsable required window value ('bad%') for 'Claude and GPT models/5h'.
        row_unparsable_req = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                                         状态     重置/恢复      来源\n"
            "agy      acct-a    Gemini Models/weekly 53% · Gemini Models/5h 74% · Claude and GPT models/5h bad% · 够用的组：Gemini Models（Gemini Models 确认够用） 可用     -            实测/agy\n"
        )
        # Explicit 0% in Gemini window still yields exhausted even when another required window is missing.
        row_gemini_zero = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                                         状态     重置/恢复      来源\n"
            "agy      acct-a    Gemini Models/weekly 0% · Gemini Models/5h 74% · 够用的组：Gemini Models（Gemini Models 确认够用） 可用     -            实测/agy\n"
        )
        # Satisfied case: both Gemini windows and required 'Claude and GPT models/5h' are present & parsed.
        row_all_present = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                                         状态     重置/恢复      来源\n"
            "agy      acct-a    Gemini Models/weekly 53% · Gemini Models/5h 74% · Claude and GPT models/weekly 0% · Claude and GPT models/5h 88% · 够用的组：Gemini Models（Gemini Models 确认够用，Claude and GPT models 确认不够） 部分受限   12-13T13:54Z 实测/agy\n"
        )

        with config_test_dir() as cfg_tmp:
            map_file = Path(cfg_tmp) / "readings-map.json"
            map_file.write_text(
                json.dumps({
                    "lanes": {
                        "agy": {
                            "group": "group-a",
                            "required_windows": ["Claude and GPT models/5h"],
                        },
                    },
                }),
                encoding="utf-8",
            )
            with workro_config_env(cfg_tmp):
                loaded = readings.load_readings_map()
                self.assertTrue(loaded["valid"])
                self.assertEqual(
                    loaded["lanes"]["agy"]["required_windows"],
                    ("Claude and GPT models/5h",),
                )

                # (1) Missing required AGY window => must be unknown, NEVER enough.
                snap_missing = readings.snapshot(
                    limits_path=self.limits_path,
                    now=now,
                    run_cmd=ps_runner(
                        capacity_out=row_gemini_only,
                    ),
                )
                self.assertEqual(len(snap_missing["accounts"]), 1)
                self.assertEqual(snap_missing["accounts"][0]["group"], "Gemini Models")
                self.assertEqual(snap_missing["accounts"][0]["state"], "unknown")

                # (2) Unparsable required AGY window => must be unknown, NEVER enough.
                snap_unparsable = readings.snapshot(
                    limits_path=self.limits_path,
                    now=now,
                    run_cmd=ps_runner(
                        capacity_out=row_unparsable_req,
                    ),
                )
                self.assertTrue(snap_unparsable["accounts"])
                self.assertTrue(all(a["state"] == "unknown" for a in snap_unparsable["accounts"]))

                # (3) Explicit 0% still yields exhausted as before.
                snap_zero = readings.snapshot(
                    limits_path=self.limits_path,
                    now=now,
                    run_cmd=ps_runner(
                        capacity_out=row_gemini_zero,
                    ),
                )
                self.assertEqual(snap_zero["accounts"][0]["state"], "exhausted")

                # (4) When required AGY window IS present and parsed: Gemini => enough, Claude (0%) => exhausted.
                snap_ok = readings.snapshot(
                    limits_path=self.limits_path,
                    now=now,
                    run_cmd=ps_runner(
                        capacity_out=row_all_present,
                    ),
                )
                by_group = {a["group"]: a for a in snap_ok["accounts"]}
                self.assertEqual(by_group["Gemini Models"]["state"], "enough")
                self.assertEqual(by_group["Claude and GPT models"]["state"], "exhausted")

    def test_negative_zero_percent_key_window_always_exhausted(self):
        """P1(2): explicit 0% in any key window => exhausted in standard & AGY paths regardless of status."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        raw = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                                         状态     重置/恢复      来源\n"
            "codex    acct-z1   5 hours 0% · 7 days 50%                              可用     12-09T22:47Z 实测/remote\n"
            "codex    acct-z2   5 hours 100% · 7 days 0%                             可用     12-09T22:47Z 实测/remote\n"
            "codex    acct-z3   5 hours 0.0% · 7 days 40%                            未知     12-09T22:47Z 实测/remote\n"
            "grok     acct-z4   7 days 0%                                            可用     12-11T04:27Z 实测/remote\n"
            "claude   acct-z5   weekly 0% · 缺5 hours                                未知     -            实测/claude\n"
            "claude   acct-z6   weekly (Sonnet) 0% · 5 hours 90%                     可用     -            实测/claude\n"
            "cursor   acct-z7   Cursor Models 50% · Total 0%                         可用     12-13T05:11Z 实测/remote\n"
            "agy      acct-z8   Gemini Models/weekly 0% · Gemini Models/5h 80% · 够用的组：Gemini Models（Gemini Models 确认够用） 可用     -            实测/agy\n"
            "agy      acct-z9   Gemini Models/5h 0% · Gemini Models/weekly 70% · Claude and GPT models/5h 80% · Claude and GPT models/weekly 60% · 够用的组：Gemini Models、Claude and GPT models（Gemini Models 确认够用，Claude and GPT models 确认够用） 部分受限   -            实测/agy\n"
            "agy      acct-z10  Gemini Models/weekly 0% · 够用的组：无（Gemini Models 未知） 未知     -            实测/agy\n"
            "agy      acct-z11  Gemini Models/daily 0% · Gemini Models/5h 80% · Gemini Models/weekly 60% · 够用的组：Gemini Models（Gemini Models 确认够用） 可用     -            实测/agy\n"
            "agy      acct-z12  5 hours 0%                                           可用     -            实测/agy\n"
        )
        accounts = _parse_cap(raw, now=now)
        by_key = {(a["account"], a["group"]): a for a in accounts}

        for handle, grp in (
            ("acct-z1", "openai"),
            ("acct-z2", "openai"),
            ("acct-z3", "openai"),
            ("acct-z4", "xai"),
            ("acct-z5", "anthropic"),
            ("acct-z6", "anthropic"),
            ("acct-z7", "cursor"),
            ("acct-z8", "Gemini Models"),
            ("acct-z9", "Gemini Models"),
            ("acct-z10", "Gemini Models"),
            ("acct-z11", "Gemini Models"),
            ("acct-z12", "unknown"),
        ):
            self.assertEqual(
                by_key[(handle, grp)]["state"],
                "exhausted",
                "0%% window for (%s, %s) must be exhausted, got %r" % (handle, grp, by_key[(handle, grp)]["state"]),
            )
        # Non-zero group named 够用 in acct-z9 remains enough.
        self.assertEqual(by_key[("acct-z9", "Claude and GPT models")]["state"], "enough")

        # Stale snapshot precedence: old 0% values in stale reading (>600s) stay unknown (plan §4.1).
        stale_now = datetime(2026, 12, 9, 18, 5, 0, tzinfo=timezone.utc)
        stale_accounts = _parse_cap(raw, now=stale_now)
        self.assertTrue(all(a["state"] == "unknown" for a in stale_accounts))

    def test_negative_partial_restricted_only_named_enough_groups_may_be_enough(self):
        """P1(3): for 部分受限 rows, only groups named as 够用 may be enough; all others exhausted/unknown."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        raw = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                                         状态     重置/恢复      来源\n"
            "agy      acct-p1   Gemini Models/5h 80% · Gemini Models/weekly 60% · Claude and GPT models/5h 90% · Claude and GPT models/weekly 70% · Extra Group/5h 50% · Extra Group/weekly 50% · 够用的组：Gemini Models（Gemini Models 确认够用，Claude and GPT models 确认不够） 部分受限   12-13T13:54Z 实测/agy\n"
            "agy      acct-p2   Gemini Models/5h 80% · Gemini Models/weekly 60% · Claude and GPT models/5h 80% · Claude and GPT models/weekly 60% · 够用的组：无（Gemini Models 确认够用，Claude and GPT models 确认不够） 部分受限   12-13T13:54Z 实测/agy\n"
            "agy      acct-p3   Gemini Models/5h 80% · Gemini Models/weekly 60% · Claude and GPT models/5h 80% · Claude and GPT models/weekly 60% 部分受限   12-13T13:54Z 实测/agy\n"
        )
        accounts = _parse_cap(raw, now=now)
        by_key = {(a["account"], a["group"]): a for a in accounts}

        # acct-p1: ONLY Gemini Models is named 够用; Claude is exhausted; unmentioned Extra Group is unknown.
        self.assertEqual(by_key[("acct-p1", "Gemini Models")]["state"], "enough")
        self.assertEqual(by_key[("acct-p1", "Claude and GPT models")]["state"], "exhausted")
        self.assertEqual(by_key[("acct-p1", "Extra Group")]["state"], "unknown")

        # acct-p2: 够用的组：无 => Gemini Models MUST NOT be enough even if breakdown contradicts!
        self.assertEqual(by_key[("acct-p2", "Gemini Models")]["state"], "unknown")
        self.assertEqual(by_key[("acct-p2", "Claude and GPT models")]["state"], "exhausted")

        # acct-p3: no 够用的组 clause => ALL groups unknown, never enough.
        self.assertEqual(by_key[("acct-p3", "Gemini Models")]["state"], "unknown")
        self.assertEqual(by_key[("acct-p3", "Claude and GPT models")]["state"], "unknown")

    def test_negative_no_local_readings_map_sets_group_unknown_and_corrupt_fails_closed(self):
        """Item(1): with no local readings-map.json, group is 'unknown'; corrupt map fails closed."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        runner = ps_runner(
            capacity_out=_fixture_text("capacity_summary_normal.txt"),
        )
        with config_test_dir() as empty_cfg:
            with workro_config_env(empty_cfg):
                snap = readings.snapshot(limits_path=self.limits_path, now=now, run_cmd=runner)

        # Without local map: non-AGY accounts have group='unknown', unmapped provider-a omitted.
        non_agy = [a for a in snap["accounts"] if a["lane"] != "agy"]
        self.assertTrue(non_agy)
        for acct in non_agy:
            self.assertEqual(acct["group"], "unknown", "Unmapped lane %r leaked group %r" % (acct["lane"], acct["group"]))
        self.assertFalse(any(a["lane"] == "provider-a" for a in snap["accounts"]))

        # A corrupt map stops collection before any readings are taken.
        with config_test_dir() as bad_cfg:
            (Path(bad_cfg) / "readings-map.json").write_text("{corrupt-json", encoding="utf-8")
            with workro_config_env(bad_cfg):
                bad_snap = readings.snapshot(
                    limits_path=self.limits_path, now=now,
                    run_cmd=lambda *args: self.fail("unexpected collector invocation"),
                )
        self.assertEqual(bad_snap["accounts"], [])
        self.assertEqual(bad_snap["reason"], "config file invalid JSON: readings-map.json")

    def test_negative_required_windows_missing_or_unparsable_yields_unknown(self):
        """Item(2): per-lane required windows missing or unparsable => unknown even when status is 可用."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        raw = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                                         状态     重置/恢复      来源\n"
            "codex    acct-r1   5 hours 80%                                          可用     12-09T22:47Z 实测/remote\n"
            "codex    acct-r2   7 days 80%                                           可用     12-09T22:47Z 实测/remote\n"
            "codex    acct-r3   5 hours 80% · 7 days -                               可用     12-09T22:47Z 实测/remote\n"
            "codex    acct-r4   5 hours 80% · 7 days bad%                            可用     12-09T22:47Z 实测/remote\n"
            "codex    acct-r5   5 hours 80% · 7 days 150%                            可用     12-09T22:47Z 实测/remote\n"
            "claude   acct-r6   weekly 60%                                           可用     -            实测/claude\n"
            "grok     acct-r7   -                                                    可用     -            实测/remote\n"
            "cursor   acct-r8   Other Models 50%                                     可用     12-13T05:11Z 实测/remote\n"
            "openai   acct-r9   余额≈未知（网关估）                                    可用     -            实测/remote\n"
            "openai   acct-r10  余额≈$0.00（网关估）                                   可用     -            实测/remote\n"
            "codex    acct-ok1  5 hours 80% · 7 days 50%                             可用     12-09T22:47Z 实测/remote\n"
        )
        accounts = _parse_cap(raw, now=now)
        by_acct = {a["account"]: a for a in accounts}

        for handle in ("acct-r1", "acct-r2", "acct-r3", "acct-r4", "acct-r5", "acct-r6", "acct-r7", "acct-r8", "acct-r9"):
            self.assertEqual(
                by_acct[handle]["state"],
                "unknown",
                "Missing/unparsable required window for %s returned %r" % (handle, by_acct[handle]["state"]),
            )
        # Explicit $0.00 balance => exhausted even if status says 可用.
        self.assertEqual(by_acct["acct-r10"]["state"], "exhausted")
        # Complete required windows => enough.
        self.assertEqual(by_acct["acct-ok1"]["state"], "enough")

    def test_negative_required_windows_config_typo_and_unknown_field_fail_closed(self):
        """R3(1): typo like '7days' in required_windows => config error + check returns False => unknown."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        raw_codex_missing_7d = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                状态     重置/恢复      来源\n"
            "codex    acct-t1   5 hours 80%                 可用     12-09T22:47Z 实测/remote\n"
            "codex    acct-t2   5 hours 80% · 7 days 60%    可用     12-09T22:47Z 实测/remote\n"
        )

        # (a) Typo '7days' in WORKRO_CONFIG_DIR/readings-map.json => config error => every codex account unknown.
        with config_test_dir() as tmp:
            cfg_file = Path(tmp) / "readings-map.json"
            cfg_file.write_text(
                json.dumps({
                    "lanes": {
                        "codex": {"group": "group-a", "required_windows": ["5h", "7days"]},
                    },
                }),
                encoding="utf-8",
            )
            rmap = readings.load_readings_map(cfg_file)
            self.assertFalse(rmap["valid"])

            # Direct parse_capacity_summary with invalid map fails closed.
            parsed = readings.parse_capacity_summary(
                raw_codex_missing_7d, now=now, freshness_s=600, readings_map=rmap
            )
            self.assertTrue(parsed)
            self.assertTrue(all(a["state"] == "unknown" for a in parsed))

            snap = readings.snapshot(
                limits_path=self.limits_path, now=now, readings_map_path=cfg_file,
                run_cmd=lambda *args: self.fail("unexpected collector invocation"),
            )
            self.assertEqual(snap["accounts"], [])
            self.assertEqual(snap["reason"], "invalid schema: readings-map.json")

            # Empty required_windows list is also rejected as a config error.
            cfg_file.write_text(
                json.dumps({"lanes": {"codex": {"group": "group-a", "required_windows": []}}}),
                encoding="utf-8",
            )
            self.assertFalse(readings.load_readings_map(cfg_file)["valid"])

            # Valid known window names ('weekly' and named AGY group windows) are accepted.
            cfg_file.write_text(
                json.dumps({
                    "lanes": {
                        "codex": {"group": "group-a", "required_windows": ["5h", "weekly"]},
                        "agy": {"group": "group-b", "required_windows": ["Gemini Models/5h", "Gemini Models/weekly"]},
                    },
                }),
                encoding="utf-8",
            )
            self.assertTrue(readings.load_readings_map(cfg_file)["valid"])

        # (b) Direct check function MUST return False on unknown window names (never silently skip).
        self.assertFalse(
            readings._required_windows_satisfied(
                ("5h", "7days"), "5 hours 80%", {"5h": 80, "7d": None}
            )
        )
        self.assertFalse(
            readings._required_windows_satisfied((), "5 hours 80% · 7 days 60%", {"5h": 80, "7d": 60})
        )

        # (c) Even an unvalidated in-memory map dict with typo '7days' fails closed to unknown.
        unvalidated_map = {
            "lanes": {"codex": {"group": "group-a", "required_windows": ("5h", "7days")}},
            "providers": {},
            "valid": True,
        }
        parsed_mem = readings.parse_capacity_summary(
            raw_codex_missing_7d, now=now, freshness_s=600, readings_map=unvalidated_map
        )
        self.assertTrue(parsed_mem)
        self.assertTrue(all(a["state"] == "unknown" for a in parsed_mem))

    def test_negative_subscription_lane_with_balance_text_never_uses_balance_rule(self):
        """R3(2): free text containing 余额 must not override subscription lane required windows."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        raw = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                                 状态     重置/恢复      来源\n"
            "codex    acct-s1   余额≈$50.00（网关估）                          可用     -            实测/remote\n"
            "grok     acct-s2   余额≈$50.00（网关估）                          可用     -            实测/remote\n"
            "cursor   acct-s3   余额≈$50.00（网关估）                          可用     -            实测/remote\n"
            "claude   acct-s4   余额≈$50.00（网关估）                          可用     -            实测/claude\n"
            "agy      acct-s5   余额≈$50.00（网关估）                          可用     -            实测/agy\n"
            "codex    acct-s6   5 hours 90% · 7 days 40% · 余额≈$50.00        可用     12-09T22:47Z 实测/remote\n"
        )
        accounts = _parse_cap(raw, now=now)
        by_acct = {a["account"]: a for a in accounts}

        for handle in ("acct-s1", "acct-s2", "acct-s3", "acct-s4", "acct-s5"):
            self.assertEqual(
                by_acct[handle]["state"],
                "unknown",
                "Subscription lane %s with balance-only text returned %r" % (handle, by_acct[handle]["state"]),
            )
            self.assertFalse(by_acct[handle]["paid"])

        # Subscription row with valid 5h+7d AND incidental 余额 text stays subscription (paid=False, enough).
        self.assertEqual(by_acct["acct-s6"]["state"], "enough")
        self.assertFalse(by_acct["acct-s6"]["paid"])

        # Config attempting to mark subscription lane as paid or require 'balance' is rejected on load.
        with config_test_dir() as tmp:
            cfg_file = Path(tmp) / "readings-map.json"
            for bad_spec in (
                {"lanes": {"codex": {"group": "group-a", "paid": True}}},
                {"lanes": {"codex": {"group": "group-a", "required_windows": ["balance"]}}},
            ):
                cfg_file.write_text(json.dumps(bad_spec), encoding="utf-8")
                self.assertFalse(readings.load_readings_map(cfg_file)["valid"])

    def test_load_readings_map_model_families_validation(self):
        """Acceptance (6): valid model_families loads cleanly; malformed refuses the whole map."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        with config_test_dir() as raw_tmp:
            tmp = Path(os.path.realpath(raw_tmp))
            cfg_file = tmp / "readings-map.json"

            # Valid model_families mapping.
            cfg_file.write_text(
                json.dumps({
                    "lanes": {
                        "cursor": {
                            "group": "group-c",
                            "required_windows": ["cursor_models"],
                            "model_families": {"grok-4.7": "xai"},
                        },
                        "codex": {"group": "group-a", "required_windows": ["5h", "7d"]},
                    },
                }),
                encoding="utf-8",
            )
            loaded = readings.load_readings_map(cfg_file)
            self.assertTrue(loaded["valid"], loaded)
            self.assertEqual(loaded["lanes"]["cursor"]["model_families"], {"grok-4.7": "xai"})
            self.assertNotIn("model_families", loaded["lanes"]["codex"])

            # Empty object is accepted as a valid empty mapping.
            cfg_file.write_text(
                json.dumps({"lanes": {"cursor": {"group": "group-c", "model_families": {}}}}),
                encoding="utf-8",
            )
            loaded_empty = readings.load_readings_map(cfg_file)
            self.assertTrue(loaded_empty["valid"], loaded_empty)
            self.assertEqual(loaded_empty["lanes"]["cursor"]["model_families"], {})

            # Every malformed model_families shape must refuse the whole map.
            bad_values = (
                [],
                ["xai"],
                "xai",
                None,
                123,
                True,
                {"": "xai"},
                {"   ": "xai"},
                {" grok-4.7 ": "xai"},
                {"grok-4.7": "bogus"},
                {"grok-4.7": "XAI"},
                {"grok-4.7": ""},
                {"grok-4.7": None},
                {"grok-4.7": 42},
                {"grok-4.7": ["xai"]},
                {"grok-4.7": True},
            )
            for bad_mf in bad_values:
                with self.subTest(bad_mf=bad_mf):
                    cfg_file.write_text(
                        json.dumps({
                            "lanes": {
                                "codex": {"group": "group-a", "required_windows": ["5h", "7d"]},
                                "cursor": {
                                    "group": "group-c",
                                    "required_windows": ["cursor_models"],
                                    "model_families": bad_mf,
                                },
                            },
                        }),
                        encoding="utf-8",
                    )
                    bad_rmap = readings.load_readings_map(cfg_file)
                    self.assertFalse(bad_rmap["valid"], f"expected invalid for {bad_mf!r}")
                    self.assertEqual(bad_rmap["lanes"], {})
                    self.assertEqual(bad_rmap["providers"], {})

            # Snapshot also fails closed on malformed model_families without invoking collectors.
            cfg_file.write_text(
                json.dumps({"lanes": {"cursor": {"model_families": {"grok-4.7": "bogus"}}}}),
                encoding="utf-8",
            )
            snap = readings.snapshot(
                limits_path=self.limits_path,
                now=now,
                readings_map_path=cfg_file,
                run_cmd=lambda *args: self.fail("unexpected collector invocation"),
            )
            self.assertEqual(snap["accounts"], [])
            self.assertEqual(snap["reason"], "invalid schema: readings-map.json")

    @staticmethod
    def _scan_files_with_denylist(paths, denylist_path):
        """Return list of (path, term) hits from denylist_path across paths."""
        if not denylist_path.exists():
            return []
        terms = []
        for raw_line in denylist_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            terms.append(line)
        hits = []
        for path in paths:
            text = path.read_text(encoding="utf-8")
            for term in terms:
                if term.startswith("re:"):
                    pat = re.compile(term[3:], re.I)
                else:
                    prefix = r"(?<![A-Za-z0-9])" if term[0].isalnum() else ""
                    suffix = r"(?![A-Za-z0-9])" if term[-1].isalnum() else ""
                    pat = re.compile(prefix + re.escape(term) + suffix, re.I)
                if pat.search(text):
                    hits.append((str(path), term))
        return hits

    def test_public_repo_sanitization_of_all_pr_files_and_denylist(self):
        """Item(3): scan EVERY file in the PR for generic public-repo rules and WORKRO_CONFIG_DIR/denylist.txt."""
        pr_files = [
            REPO_ROOT / "src" / "workro" / "__init__.py",
            REPO_ROOT / "src" / "workro" / "readings.py",
            REPO_ROOT / "tests" / "__init__.py",
            REPO_ROOT / "tests" / "test_readings.py",
            REPO_ROOT / "scripts" / "probe-local.sh",
            *sorted(FIXTURES_DIR.glob("*")),
            *sorted((REPO_ROOT / "docs" / "probes").glob("*.md")),
        ]
        self.assertTrue(pr_files)
        forbidden = [
            re.compile("/" + "(?:Users|home)/"),
            re.compile(r"\." + "claude"),
            re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
            re.compile(r"\b(?:sk[-_][A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|xox[bp]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{12,})"),
            re.compile(r"\bauto/" + r"(?:openai|anthropic|google|xai|cursor)\b", re.I),
        ]
        for path in pr_files:
            text = path.read_text(encoding="utf-8")
            for pat in forbidden:
                self.assertIsNone(
                    pat.search(text),
                    "Public-repo rule violation in %s matching %s" % (path.name, pat.pattern),
                )

        # Scan every PR file against WORKRO_CONFIG_DIR/denylist.txt when present.
        cfg_dir = (os.environ.get("WORKRO_CONFIG_DIR") or "").strip()
        if not cfg_dir:
            cfg_dir = os.path.join(os.path.expanduser("~"), ".config", "workro")
        denylist_path = Path(cfg_dir) / "denylist.txt"
        if denylist_path.exists():
            hits = self._scan_files_with_denylist(pr_files, denylist_path)
            self.assertEqual(hits, [], "Denylist violations found in PR files: %r" % (hits,))

        # Negative check: denylist scanner must fail when a forbidden token appears.
        with config_test_dir() as tmp:
            dl = Path(tmp) / "denylist.txt"
            dl.write_text("# comment\nsecret-codename-xyz\n", encoding="utf-8")
            bad_file = Path(tmp) / "sample.txt"
            bad_file.write_text("contains SECRET-CODENAME-XYZ inside\n", encoding="utf-8")
            self.assertEqual(len(self._scan_files_with_denylist([bad_file], dl)), 1)

        # Capacity summary fixtures must use placeholder handles ('acct-*' or '-'), never 6-hex real ids.
        for path in sorted(FIXTURES_DIR.glob("capacity_summary_*.txt")):
            in_table = False
            for line in path.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s.startswith("通道") and "账户" in s:
                    in_table = True
                    continue
                if not in_table:
                    continue
                if not s or s.startswith("按服务商") or s.startswith("异常"):
                    break
                parts = s.split()
                if parts and parts[0] in ALLOWED_LANES and len(parts) >= 2:
                    self.assertTrue(
                        parts[1] == "-" or parts[1].startswith("acct-"),
                        "Non-placeholder account id %r in %s" % (parts[1], path.name),
                    )

        # Orca worker fixture must use placeholder host/agent/workspace names.
        orca_doc = json.loads((FIXTURES_DIR / "orca_workers_active.json").read_text(encoding="utf-8"))
        for worker in orca_doc["result"]["workers"]:
            self.assertRegex(worker["host"], r"^(local|remote-[a-z0-9-]+)$")
            self.assertRegex(worker["workspace"], r"^repo-[a-z0-9-]+::wt-[0-9]+$")
            if "agent" in worker:
                self.assertRegex(worker["agent"], r"^agent-[a-z0-9-]+/model-[a-z0-9-]+$")

        # Probe docs must not contain raw terminal handles.
        for path in sorted((REPO_ROOT / "docs" / "probes").glob("*.md")):
            self.assertNotIn("term_", path.read_text(encoding="utf-8"))

    def test_negative_key_allow_defaults_unknown_never_true(self):
        """Rule: without a verified read-only key->account source, key_allow emits allowed=None."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        runner = ps_runner(
            capacity_out=_fixture_text("capacity_summary_normal.txt"),
        )
        snap = readings.snapshot(limits_path=self.limits_path, now=now, run_cmd=runner)
        self.assertTrue(snap["key_allow"])
        for row in snap["key_allow"]:
            self.assertIsNone(row["allowed"])
            self.assertEqual(row["why"], "unknown")

    def test_key_allow_why_passthrough_validation_and_stale_downgrade(self):
        """readings.snapshot carries validated why through and downgrades invalid or stale rows to unknown."""
        fresh_now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        cap_fresh = _fixture_text("capacity_summary_normal.txt")

        # 1. Positive pass-through for every valid (allowed, why) pair.
        def valid_provider(_accounts):
            return [
                {"key": "gateway", "account": "acct-c", "model": "gpt-5.4", "allowed": True, "why": "served"},
                {"key": "gateway", "account": "acct-c", "model": "gpt-5.2", "allowed": False, "why": "not_served"},
                {"key": "gateway", "account": "acct-c", "model": "gpt-6.2-astra", "allowed": False, "why": "not_in_catalog"},
                {"key": "gateway", "account": "acct-c", "model": "gpt-5.0", "allowed": None, "why": "unknown"},
            ]

        snap_ok = readings.snapshot(
            limits_path=self.limits_path,
            now=fresh_now,
            run_cmd=ps_runner(
                capacity_out=cap_fresh,
            ),
            key_allow_provider=valid_provider,
        )
        self.assertEqual(
            snap_ok["key_allow"],
            [
                {"key": "gateway", "account": "acct-c", "model": "gpt-5.4", "allowed": True, "why": "served"},
                {"key": "gateway", "account": "acct-c", "model": "gpt-5.2", "allowed": False, "why": "not_served"},
                {"key": "gateway", "account": "acct-c", "model": "gpt-6.2-astra", "allowed": False, "why": "not_in_catalog"},
                {"key": "gateway", "account": "acct-c", "model": "gpt-5.0", "allowed": None, "why": "unknown"},
            ],
        )

        # 2. Negative validation: mismatched why, unknown/padded/non-str why, or non-bool allowed => why='unknown'.
        def bad_why_provider(_accounts):
            return [
                {"key": "gateway", "account": "acct-c", "model": "m-true-nic", "allowed": True, "why": "not_in_catalog"},
                {"key": "gateway", "account": "acct-c", "model": "m-true-ns", "allowed": True, "why": "not_served"},
                {"key": "gateway", "account": "acct-c", "model": "m-true-bogus", "allowed": True, "why": "bogus"},
                {"key": "gateway", "account": "acct-c", "model": "m-true-missing", "allowed": True},
                {"key": "gateway", "account": "acct-c", "model": "m-false-served", "allowed": False, "why": "served"},
                {"key": "gateway", "account": "acct-c", "model": "m-false-padded", "allowed": False, "why": " not_in_catalog "},
                {"key": "gateway", "account": "acct-c", "model": "m-false-int", "allowed": False, "why": 123},
                {"key": "gateway", "account": "acct-c", "model": "m-false-missing", "allowed": False},
                {"key": "gateway", "account": "acct-c", "model": "m-none-nic", "allowed": None, "why": "not_in_catalog"},
                {"key": "gateway", "account": "acct-c", "model": "m-int1-served", "allowed": 1, "why": "served"},
                {"key": "gateway", "account": "acct-c", "model": "m-int0-nic", "allowed": 0, "why": "not_in_catalog"},
                {"key": "gateway", "account": "acct-c", "model": "m-str-nic", "allowed": "false", "why": "not_in_catalog"},
            ]

        snap_bad = readings.snapshot(
            limits_path=self.limits_path,
            now=fresh_now,
            run_cmd=ps_runner(
                capacity_out=cap_fresh,
            ),
            key_allow_provider=bad_why_provider,
        )
        by_model = {row["model"]: (row["allowed"], row["why"]) for row in snap_bad["key_allow"]}
        self.assertEqual(
            by_model,
            {
                "m-true-nic": (True, "unknown"),
                "m-true-ns": (True, "unknown"),
                "m-true-bogus": (True, "unknown"),
                "m-true-missing": (True, "unknown"),
                "m-false-served": (False, "unknown"),
                "m-false-padded": (False, "unknown"),
                "m-false-int": (False, "unknown"),
                "m-false-missing": (False, "unknown"),
                "m-none-nic": (None, "unknown"),
                "m-int1-served": (None, "unknown"),
                "m-int0-nic": (None, "unknown"),
                "m-str-nic": (None, "unknown"),
            },
        )

        # 3. Negative stale downgrade: stale capacity forces allowed=None AND why='unknown'.
        stale_now = datetime(2026, 12, 9, 17, 40, 1, tzinfo=timezone.utc)
        snap_stale = readings.snapshot(
            limits_path=self.limits_path,
            now=stale_now,
            run_cmd=ps_runner(
                capacity_out=_fixture_text("capacity_summary_stale.txt"),
            ),
            key_allow_provider=valid_provider,
        )
        self.assertEqual(len(snap_stale["key_allow"]), 4)
        for row in snap_stale["key_allow"]:
            self.assertIsNone(row["allowed"], row)
            self.assertEqual(row["why"], "unknown", row)

    def test_end_to_end_snapshot_then_route_excludes_model_not_in_catalog(self):
        """Production path: readings.snapshot with keyallow provider -> route excludes missing catalog member as model_not_in_catalog."""
        from workro import keyallow
        from workro import route as workro_route
        from workro.policy import policy_digest

        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        now_iso = "2026-12-09T17:48:00Z"
        cap_out = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                     状态     重置/恢复      来源\n"
            "codex    acct-c1   5 hours 100% · 7 days 60%        可用     12-09T22:47Z 实测/remote\n"
        )
        gw_out = (
            "  Group Paid    group/paid    order · stays turn   gw/openai/gpt-6.2-astra:high\n"
            "  Group Codex   group/codex   order · stays turn   gw/codex/gpt-5.4:high\n"
        )
        orca_empty = json.dumps({"ok": True, "result": {"workers": []}})

        def runner(argv, timeout=None, env=None):
            cmd_str = " ".join(argv)
            if "capacity.sh" in cmd_str:
                return 0, cap_out
            if "worker-list" in argv:
                return 0, orca_empty
            if argv and argv[0] == "ps":
                return 0, ("  201 S claude\n" if "stat=,comm=" in cmd_str else "  201 claude -p one\n")
            if argv == ["/opt/workro-example/bin/gw", "groups"]:
                return 0, gw_out
            raise AssertionError("Unexpected command: %r" % (argv,))

        lanes_cfg = codex_local_lane()
        routing_cfg = json.loads((REPO_ROOT / "config" / "routing.json").read_text(encoding="utf-8"))
        routing_cfg["group_members"] = {"openai": ["acct-c1"]}
        routing_cfg["ratings"] = [
            review_rating("gpt-6.2-astra", rating_id="review-codex-missing", priority=0),
            review_rating("gpt-5.4", rating_id="review-codex-served", priority=1),
        ]
        legacy = {"repos": {"example/repo": {"local_only": True}}}
        repo_policy = {
            "version": 1,
            "repos": {"example/repo": {"local_only": True}},
            "legacy_policy": legacy,
        }
        repo_policy["sha256"] = policy_digest(repo_policy)
        limits_cfg = json.loads((REPO_ROOT / "config" / "limits.json").read_text(encoding="utf-8"))
        rmap = readings_map({"codex": {"group": "openai", "required_windows": ["5h", "7d"]}})
        cfg = {
            "lanes": lanes_cfg,
            "routing": routing_cfg,
            "repo_policy": repo_policy,
            "limits": limits_cfg,
            "readings_map": rmap,
        }
        node = review_node(node_id="n-e2e-not-in-catalog", repo="example/repo")

        with config_test_dir() as raw_tmp:
            cfg_dir = Path(os.path.realpath(raw_tmp))
            (cfg_dir / "config.json").write_text(
                json.dumps({"gateway_cmd": "/opt/workro-example/bin/gw", "gateway_prefix": "gw"}),
                encoding="utf-8",
            )
            (cfg_dir / "keyallow-map.json").write_text(
                json.dumps({"lanes": {"codex": "codex", "openai": "openai"}}),
                encoding="utf-8",
            )
            rmap_path = cfg_dir / "readings-map.json"
            rmap_path.write_text(json.dumps({"lanes": rmap["lanes"], "providers": {}}), encoding="utf-8")
            limits_path = cfg_dir / "limits.json"
            limits_path.write_text(json.dumps(wrapped_limits()), encoding="utf-8")
            provider = keyallow.make_key_allow_provider(
                lanes_cfg=lanes_cfg,
                routing_cfg=routing_cfg,
                config_dir=cfg_dir,
                runner=runner,
            )
            snap = readings.snapshot(
                limits_path=limits_path,
                now=now,
                run_cmd=runner,
                readings_map_path=rmap_path,
                key_allow_provider=provider,
            )
            result = workro_route.route(node, cfg, snap, now_iso)
            self.assertEqual(result["agent"], "codex")
            self.assertEqual(result["model"], "gpt-5.4")
            self.assertEqual(result["account"], "acct-c1")
            self.assertIn(
                {"cand": "codex-local/gpt-6.2-astra/acct-c1", "reason": "model_not_in_catalog"},
                result["excluded"],
            )

    def test_negative_local_orca_or_ps_failure_yields_unknown(self):
        """Rule: local probe failure in Orca or ps yields null count and state='unknown'."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        cap_out = _fixture_text("capacity_summary_normal.txt")

        # Orca non-zero => active_workers=None, state=unknown.
        snap_orca_rc = readings.snapshot(
            limits_path=self.limits_path,
            now=now,
            run_cmd=ps_runner(
                capacity_out=cap_out,
                orca_rc=1,
                orca_pages={None: "error"},
            ),
        )
        self.assertIsNone(snap_orca_rc["local"]["active_workers"])
        self.assertEqual(snap_orca_rc["local"]["external_procs"], 8)
        self.assertEqual(snap_orca_rc["local"]["state"], "unknown")

        # Orca ok=false => unknown.
        snap_orca_not_ok = readings.snapshot(
            limits_path=self.limits_path,
            now=now,
            run_cmd=ps_runner(
                capacity_out=cap_out,
                orca_pages={None: json.dumps({"ok": False, "error": "runtime_unavailable"})},
            ),
        )
        self.assertIsNone(snap_orca_not_ok["local"]["active_workers"])
        self.assertEqual(snap_orca_not_ok["local"]["state"], "unknown")

        # ps failure => external_procs=None, state=unknown.
        snap_ps_fail = readings.snapshot(
            limits_path=self.limits_path,
            now=now,
            run_cmd=_fake_runner(
                capacity_out=cap_out,
                ps_rc=1,
            ),
        )
        self.assertEqual(snap_ps_fail["local"]["active_workers"], 2)
        self.assertEqual(snap_ps_fail["local"]["orphans_excluded"], 0)
        self.assertIsNone(snap_ps_fail["local"]["external_procs"])
        self.assertEqual(snap_ps_fail["local"]["state"], "unknown")

    def test_negative_local_saturation_yields_exhausted_and_supports_pagination(self):
        """Rule: active_workers >= 3 or external_procs >= 12 => local.state == 'exhausted'."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        cap_out = _fixture_text("capacity_summary_normal.txt")

        # Paginated Orca worker-list returning 3 local active workers across 2 pages.
        page1 = json.dumps({
            "ok": True,
            "result": {
                "workers": [
                    {"dispatchId": "ctx_a1", "state": "ready", "liveness": "live", "terminalState": "active", "host": "local"},
                    {"dispatchId": "ctx_a2", "state": "ready", "liveness": "live", "terminalState": "active", "host": "local"},
                ],
                "nextCursor": "cur-page-2",
            },
        })
        page2 = json.dumps({
            "ok": True,
            "result": {
                "workers": [
                    {"dispatchId": "ctx_a2", "state": "ready", "liveness": "live", "terminalState": "active", "host": "local"},
                    {"dispatchId": "ctx_a3", "state": "ready", "liveness": "live", "terminalState": "active", "host": "local"},
                ],
            },
        })
        runner_workers_full = _fake_runner(
            capacity_out=cap_out,
            orca_pages={None: page1, "cur-page-2": page2},
            ps_comm_out="  201 S claude\n",
            ps_args_out="  201 claude -p one\n",
        )
        snap_wf = readings.snapshot(limits_path=self.limits_path, now=now, run_cmd=runner_workers_full)
        self.assertEqual(snap_wf["local"]["active_workers"], 3)
        self.assertEqual(snap_wf["local"]["external_procs"], 1)
        self.assertEqual(snap_wf["local"]["state"], "exhausted")
        self.assertEqual(len(runner_workers_full.orca_calls), 2)

        # 12 external processes => exhausted even with 0 active workers.
        comm_12 = "\n".join("  %d S claude" % (300 + i) for i in range(12)) + "\n"
        args_12 = "\n".join("  %d claude -p task-%d" % (300 + i, i) for i in range(12)) + "\n"
        empty_workers = json.dumps({"ok": True, "result": {"workers": []}})
        snap_pf = readings.snapshot(
            limits_path=self.limits_path,
            now=now,
            run_cmd=_fake_runner(
                capacity_out=cap_out,
                orca_pages={None: empty_workers},
                ps_comm_out=comm_12,
                ps_args_out=args_12,
            ),
        )
        self.assertEqual(snap_pf["local"]["active_workers"], 0)
        self.assertEqual(snap_pf["local"]["orphans_excluded"], 0)
        self.assertEqual(snap_pf["local"]["external_procs"], 12)
        self.assertEqual(snap_pf["local"]["state"], "exhausted")


class TestReadingsG2G12G13Fixes(ReadingsFixtureTest):
    """Regression tests for e2e gaps G2, G12, G13 (revert => red)."""

    def test_g2_parse_limits_reads_local_workers_hard_cap(self):
        parsed = readings.parse_limits({
            "freshness_s": 600,
            "local_workers": [2, 20],
            "external_procs": 12,
        })
        self.assertTrue(parsed["valid"])
        self.assertEqual(parsed["local_workers_soft"], 2)
        self.assertEqual(parsed["max_active_workers"], 20)
        self.assertEqual(parsed["max_external_procs"], 12)

        wrapped = readings.parse_limits({
            "freshness_s": {"value": 600},
            "local_workers": {"value": [2, 5]},
            "external_procs": {"value": 8},
        })
        self.assertTrue(wrapped["valid"])
        self.assertEqual(wrapped["max_active_workers"], 5)

        for bad in (
            {"freshness_s": 600, "external_procs": 12},
            {"freshness_s": 600, "local_workers": [2, "bad"], "external_procs": 12},
            {"freshness_s": 600, "local_workers": [2, 0], "external_procs": 12},
            {"freshness_s": 600, "local_workers": [2, True], "external_procs": 12},
            {"freshness_s": 600, "local_workers": [30, 20], "external_procs": 12},
        ):
            invalid = readings.parse_limits(bad)
            self.assertFalse(invalid["valid"], "expected invalid for %r" % (bad,))

    def test_g2_unverifiable_without_agent_not_counted_as_active(self):
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        orca_doc = json.dumps({
            "ok": True,
            "result": {
                "workers": [
                    {"dispatchId": "ctx_live", "state": "ready", "liveness": "live",
                     "agent": "agent-a/model-a", "terminalState": "active", "host": "local"},
                    {"dispatchId": "ctx_orphan", "state": "ready", "liveness": "unverifiable",
                     "agent": None, "terminalState": "active", "host": "local"},
                    {"dispatchId": "ctx_uv_agent", "state": "ready", "liveness": "unverifiable",
                     "agent": "agent-b/model-b", "terminalState": "active", "host": "local"},
                ],
            },
        })
        snap = readings.snapshot(
            limits_path=self.limits_path,
            now=now,
            run_cmd=ps_runner(
                capacity_out=_fixture_text("capacity_summary_normal.txt"),
                orca_pages={None: orca_doc},
            ),
        )
        self.assertEqual(snap["local"]["active_workers"], 2)
        self.assertEqual(snap["local"]["orphans_excluded"], 1)

    def test_g12_empty_capacity_emits_no_unknown_accounts_and_route_valid(self):
        from workro import route

        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        snap = readings.snapshot(
            limits_path=self.limits_path,
            now=now,
            run_cmd=ps_runner(
                capacity_out="",
                orca_pages={None: json.dumps({"ok": True, "result": {"workers": []}})},
            ),
        )
        self.assertEqual(snap["accounts"], [])
        self.assertFalse(any(a.get("account") == "unknown" for a in snap["accounts"]))
        valid, invalid = route._reading_violations(snap["accounts"])
        self.assertTrue(valid)
        self.assertEqual(invalid, set())

    def test_g13_cursor_model_quota_is_required_window_per_lane_config(self):
        from workro import route

        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        cap = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                状态     重置/恢复      来源\n"
            "cursor   acct-c1   Cursor Models 85%           可用     12-13T05:11Z 实测/remote\n"
        )
        rmap = cursor_models_map()
        routing = cursor_routing()
        accounts = readings.parse_capacity_summary(cap, now=now, freshness_s=600, readings_map=rmap)
        self.assertEqual(len(accounts), 1)
        acct = accounts[0]
        self.assertEqual(acct["state"], "enough")
        self.assertEqual(acct["windows"]["cursor_models"], 85)
        self.assertEqual(route._remaining_window(acct, routing, readings_map=rmap), 85)
        corrupt = dict(acct)
        corrupt["windows"] = {"cursor_models": 85, "daily": 0}
        self.assertIsNone(route._remaining_window(corrupt, routing, readings_map=rmap))

    def test_g13_cursor_models_zero_is_exhausted_and_duplicate_takes_minimum(self):
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        cap_zero = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                状态     重置/恢复      来源\n"
            "cursor   acct-cz   Cursor Models 0%            可用     12-13T05:11Z 实测/remote\n"
        )
        cap_dup = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                状态     重置/恢复      来源\n"
            "cursor   acct-cd   Cursor Models 85% · Cursor Models 0%  可用  12-13T05:11Z 实测/remote\n"
        )
        rmap = cursor_models_map()
        zero = readings.parse_capacity_summary(cap_zero, now=now, freshness_s=600, readings_map=rmap)[0]
        self.assertEqual(zero["state"], "exhausted")
        dup = readings.parse_capacity_summary(cap_dup, now=now, freshness_s=600, readings_map=rmap)[0]
        self.assertEqual(dup["windows"]["cursor_models"], 0)
        self.assertEqual(dup["state"], "exhausted")

    def test_g13_undefined_subscription_lane_stays_fail_closed_for_route(self):
        from workro import route

        rmap = readings_map({})
        acct = {
            "lane": "other-prov",
            "account": "acct-x",
            "paid": False,
            "state": "enough",
            "windows": {"5h": 50, "7d": 50},
        }
        self.assertIsNone(readings.subscription_required_windows("other-prov", rmap))
        self.assertIsNone(route._remaining_window(acct, {}, readings_map=rmap))

    def test_g12_mixed_healthy_and_garbled_handle_routes_without_readings_invalid(self):
        from workro.route import route
        from tests.replay_helpers import load_replay_fixture

        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        stamp = "2026-12-09T17:47:29Z"
        text = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                状态     重置/恢复      来源\n"
            "codex    acct-ok1  5 hours 80% · 7 days 50%   可用     12-09T22:47Z 实测/remote\n"
            "claude   UNKNOWN   weekly 60%                 未知     -            实测/claude\n"
        )
        rmap = readings_map({
            "codex": {"group": "group-a", "required_windows": ["5h", "7d"]},
            "claude": {"group": "group-d", "required_windows": ["5h", "7d"]},
        })
        accounts = readings.parse_capacity_summary(text, now=now, freshness_s=600, readings_map=rmap)
        self.assertEqual([a["account"] for a in accounts], ["acct-ok1"])
        x = load_replay_fixture("R1")
        x["snapshot"]["accounts"] = accounts
        x["snapshot"]["taken_at"] = stamp
        x["config"]["readings_map"] = rmap
        result = route(x["node"], x["config"], x["snapshot"], stamp)
        self.assertNotEqual(result.get("reason"), "readings_invalid")

    def test_guard_removal_subscription_windows_fail_closed(self):
        cases = (
            ("invalid_map", readings_map({"codex": {"required_windows": ["5h", "7d"]}}, valid=False), "codex"),
            ("missing_lane", readings_map({}), "missing-lane"),
        )
        for label, rmap, lane in cases:
            with self.subTest(case=label):
                self.assertIsNone(readings.subscription_required_windows(lane, rmap))

    def test_guard_removal_local_workers_validation_caught(self):
        self.assertFalse(readings.parse_limits({"freshness_s": 600, "external_procs": 12})["valid"])

    def test_guard_removal_load_config_readings_map_wiring_caught(self):
        from workro.route import load_config
        from tests.replay_helpers import load_replay_fixture

        x = load_replay_fixture("R1")
        with config_test_dir() as cfg_dir:
            root = Path(cfg_dir)
            for name in ("routing", "lanes", "limits"):
                (root / f"{name}.json").write_text(json.dumps(x["config"][name]))
            self.assertNotIn("reason", load_config(config_dir=cfg_dir))
            (root / "readings-map.json").write_text("{corrupt-json", encoding="utf-8")
            cfg = load_config(config_dir=cfg_dir)
        self.assertEqual(cfg, {"reason": "config file invalid JSON: readings-map.json"})

class TestLivenessCountingFinalRules(ReadingsFixtureTest):
    """Falsifiable tests for coordinator final liveness / occupancy counting rules."""

    def test_r1_unverifiable_with_agent_counts_as_occupied(self):
        """Unverifiable liveness WITH an agent counts toward active_workers."""
        active, excluded = readings._collect_active_workers(
            _fake_runner(
                orca_pages={
                    None: json.dumps({
                        "ok": True,
                        "result": {
                            "workers": [{
                                "dispatchId": "ctx_uv1",
                                "state": "ready",
                                "liveness": "unverifiable",
                                "agent": "cursor/model-a",
                                "terminalState": "active",
                                "host": "local",
                            }],
                        },
                    }),
                },
            ),
        )
        self.assertEqual(active, 1)
        self.assertEqual(excluded, 0)

    def test_r2_orphans_excluded_reported_separately(self):
        """Unverifiable ∧ no-agent rows are excluded but counted in orphans_excluded."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        snap = readings.snapshot(
            limits_path=self.limits_path,
            now=now,
            run_cmd=ps_runner(
                capacity_out=_fixture_text("capacity_summary_normal.txt"),
                orca_pages={
                    None: json.dumps({
                        "ok": True,
                        "result": {
                            "workers": [
                                {"dispatchId": "ctx_orphan", "state": "ready", "liveness": "unverifiable",
                                 "terminalState": "active", "host": "local"},
                            ],
                        },
                    }),
                },
            ),
        )
        self.assertEqual(snap["local"]["active_workers"], 0)
        self.assertEqual(snap["local"]["orphans_excluded"], 1)

    def test_r3_unobtainable_worker_reading_yields_unknown_local_state(self):
        """When worker-list cannot be read, local.state is unknown (never enough)."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        snap = readings.snapshot(
            limits_path=self.limits_path,
            now=now,
            run_cmd=ps_runner(
                capacity_out=_fixture_text("capacity_summary_normal.txt"),
                orca_rc=1,
            ),
        )
        self.assertIsNone(snap["local"]["active_workers"])
        self.assertEqual(snap["local"]["state"], "unknown")

    def test_r5_malformed_limits_refuses_without_default_fallback(self):
        """Malformed limits.json is invalid and omits max_active_workers (no silent default)."""
        bad = readings.parse_limits({"freshness_s": 600, "external_procs": 12})
        self.assertFalse(bad["valid"])
        self.assertNotIn("max_active_workers", bad)
        self.assertNotIn("local_workers_soft", bad)


class TestProbeLocalScript(unittest.TestCase):
    def test_probe_local_report_and_terminal_cleanup(self):
        cases = (
            ("pass", 0, "PASS"),
            ("fail", 1, "FAIL"),
        )
        for label, wait_rc, marker in cases:
            with self.subTest(outcome=label):
                with config_test_dir() as tmp:
                    proc, out_md, content, calls = run_probe_local(tmp, wait_rc=wait_rc, status_ok=True)
                    self.assertTrue(out_md.exists())
                    if label == "pass":
                        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                        self.assertIn("PASS", content)
                        self.assertIn("ms", content)
                        self.assertIsNone(EMAIL_RE.search(content))
                        self.assertNotIn("term_probe_fake_1", content)
                        self.assertIn("terminal create", calls)
                        self.assertIn("terminal wait", calls)
                        self.assertIn("terminal close", calls)
                        self.assertNotIn("worker-start", calls)
                    else:
                        self.assertNotEqual(proc.returncode, 0)
                        self.assertIn("FAIL", content)
                        self.assertIn("terminal close", calls)
                    self.assertIn(marker, content)


class TestCapacitySourceConfig(ReadingsFixtureTest):
    """Regression tests for GitHub issue #45: no hard-coded capacity script path."""

    def test_unset_capacity_env_returns_capacity_source_missing_without_subprocess(self):
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        for env_val in (None, "", "   "):
            with self.subTest(env_val=env_val):
                cleaned_env = dict(os.environ)
                if env_val is None:
                    cleaned_env.pop("WORKRO_CAPACITY_SCRIPT", None)
                else:
                    cleaned_env["WORKRO_CAPACITY_SCRIPT"] = env_val
                calls = []

                def forbidden_runner(argv, timeout=None, env=None):
                    calls.append(list(argv))
                    raise AssertionError("subprocess runner must not be called when capacity source is unset")

                with patch.dict(os.environ, cleaned_env, clear=True):
                    self.assertIsNone(readings._default_capacity_script())
                    snap = readings.snapshot(
                        limits_path=self.limits_path,
                        now=now,
                        run_cmd=forbidden_runner,
                    )
                    self.assertEqual(snap["reason"], "capacity_source_missing")
                    self.assertEqual(snap["accounts"], [])
                    self.assertEqual(snap["key_allow"], [])
                    self.assertEqual(snap["local"]["state"], "unknown")
                    self.assertEqual(calls, [])

                    with patch(
                        "workro.readings.subprocess.run",
                        side_effect=AssertionError("subprocess.run must not be called"),
                    ):
                        snap_default = readings.snapshot(limits_path=self.limits_path, now=now)
                    self.assertEqual(snap_default["reason"], "capacity_source_missing")
                    self.assertEqual(snap_default["accounts"], [])

    def test_set_capacity_env_uses_configured_script_and_explicit_arg_overrides(self):
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        cap_out = _fixture_text("capacity_summary_normal.txt")
        with config_test_dir() as raw_tmp:
            tmp = Path(os.path.realpath(raw_tmp))
            env_script = tmp / "env-cap-probe.sh"
            explicit_script = tmp / "explicit-cap-probe.sh"
            for script in (env_script, explicit_script):
                script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                script.chmod(0o755)

            runner = ps_runner(capacity_out=cap_out, bash_is_capacity=True, record_argvs=True)

            with patch.dict(os.environ, {"WORKRO_CAPACITY_SCRIPT": str(env_script)}):
                snap_env = readings.snapshot(limits_path=self.limits_path, now=now, run_cmd=runner)
                self.assertNotIn("reason", snap_env)
                self.assertTrue(snap_env["capacity_fresh"])
                self.assertTrue(snap_env["accounts"])
                self.assertEqual(runner.argvs[0], ["bash", str(env_script), "summary"])

                runner.argvs.clear()
                snap_explicit = readings.snapshot(
                    limits_path=self.limits_path,
                    now=now,
                    capacity_script=str(explicit_script),
                    run_cmd=runner,
                )
                self.assertNotIn("reason", snap_explicit)
                self.assertTrue(snap_explicit["accounts"])
                self.assertEqual(runner.argvs[0], ["bash", str(explicit_script), "summary"])

            # Real subprocess execution via WORKRO_CAPACITY_SCRIPT with a synthetic stub script.
            real_script = tmp / "real-cap-probe.sh"
            real_script.write_text(
                "#!/bin/sh\n"
                'if [ "$1" != "summary" ]; then exit 2; fi\n'
                "cat <<'EOF'\n"
                "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
                "通道       账户      关键窗口剩余                     状态     重置/恢复      来源\n"
                "codex    acct-env1 5 hours 90% · 7 days 70%         可用     12-09T22:47Z 实测/remote\n"
                "EOF\n",
                encoding="utf-8",
            )
            real_script.chmod(0o755)
            with patch.dict(os.environ, {"WORKRO_CAPACITY_SCRIPT": str(real_script)}):
                rmap = readings.load_readings_map()
                accounts, gen_at, fresh = readings._collect_accounts(
                    readings._default_run_cmd,
                    now_dt=now,
                    freshness_s=600,
                    readings_map=rmap,
                )
            self.assertTrue(fresh)
            self.assertIsNotNone(gen_at)
            self.assertEqual(len(accounts), 1)
            self.assertEqual(accounts[0]["account"], "acct-env1")
            self.assertEqual(accounts[0]["state"], "enough")

    def test_configured_missing_or_non_executable_capacity_script_fails_closed(self):
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        with config_test_dir() as raw_tmp:
            tmp = Path(os.path.realpath(raw_tmp))
            missing_path = tmp / "does-not-exist.sh"
            subdir_path = tmp / "cap-dir"
            subdir_path.mkdir()
            nonexec_path = tmp / "nonexec-cap.sh"
            nonexec_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            nonexec_path.chmod(0o644)

            def forbidden_runner(argv, timeout=None, env=None):
                raise AssertionError("runner must not be called for invalid capacity script: %r" % (argv,))

            cases = (
                ("env_missing", {"WORKRO_CAPACITY_SCRIPT": str(missing_path)}, None, "capacity_source_missing"),
                ("env_dir", {"WORKRO_CAPACITY_SCRIPT": str(subdir_path)}, None, "capacity_source_missing"),
                ("env_nonexec", {"WORKRO_CAPACITY_SCRIPT": str(nonexec_path)}, None, "capacity_source_not_executable"),
                ("arg_missing", {}, str(missing_path), "capacity_source_missing"),
                ("arg_nonexec", {}, str(nonexec_path), "capacity_source_not_executable"),
                ("arg_empty_overrides_env", {}, "", "capacity_source_missing"),
            )
            for label, env_patch, cap_arg, expected_reason in cases:
                with self.subTest(label=label):
                    with patch.dict(os.environ, env_patch):
                        snap = readings.snapshot(
                            limits_path=self.limits_path,
                            now=now,
                            capacity_script=cap_arg,
                            run_cmd=forbidden_runner,
                        )
                    self.assertEqual(snap["reason"], expected_reason)
                    self.assertEqual(snap["accounts"], [])
                    self.assertEqual(snap["local"]["state"], "unknown")

    def test_unset_script_uses_gateway_snapshot_and_explicit_script_wins(self):
        now = datetime(2026, 12, 9, 17, 48, tzinfo=timezone.utc)
        cfg = self.limits_path.parent
        quota = json.dumps([{"provider": "codex", "user": "acct-env1", "readAt": "2026-12-09T17:47:29Z", "kind": "subscription", "windows": [{"name": "5 hours", "remaining": 90, "resetsAt": "2026-12-09T22:47:00Z"}, {"name": "7 days", "remaining": 70, "resetsAt": "2026-12-16T17:47:00Z"}]}])
        local = ps_runner()
        no_script = forbid_bash(local, "capacity script must not run")
        snap, calls = run_gateway_snapshot(self.limits_path, quota, now, no_script)
        account = snap["accounts"][0]
        self.assertNotIn("reason", snap)
        self.assertTrue(snap["capacity_fresh"])
        self.assertEqual(
            (account["lane"], account["state"], account["windows"]["5h"], account["windows"]["7d"], account["account"]),
            ("codex", "enough", 90, 70, gateway_snapshot.code("codex", "acct-env1")),
        )
        self.assertTrue(any(argv[1:] == ["quota", "--json"] for argv in calls))

        def forbid_gw(*_args):
            raise AssertionError("explicit script must not fall back to gateway")

        missing = readings.snapshot(
            limits_path=self.limits_path, now=now, capacity_script=str(cfg / "missing-cap.sh"),
            run_cmd=no_script, gateway_runner=forbid_gw,
        )
        self.assertEqual(missing["reason"], "capacity_source_missing")
        seen = []

        def script_runner(argv, timeout=None, env=None):
            seen.append(list(argv))
            return local(argv, timeout=timeout, env=env)

        with patch.dict(os.environ, {"WORKRO_CAPACITY_SCRIPT": str(self.capacity_script)}):
            explicit = readings.snapshot(
                limits_path=self.limits_path, now=now, run_cmd=script_runner, gateway_runner=forbid_gw,
            )
        self.assertNotIn("reason", explicit)
        self.assertEqual(seen[0][:3], ["bash", str(self.capacity_script), "summary"])

    def test_untimed_account_does_not_inherit_timed_zero_quota(self):
        now = datetime(2026, 12, 9, 17, 48, tzinfo=timezone.utc)
        quota = json.dumps([
            {"provider": "agy", "user": "timed-zero", "readAt": "2026-12-09T17:47:29Z", "kind": "subscription",
             "windows": [{"name": "5 hours", "remaining": 0, "resetsAt": "2026-12-09T22:47:00Z"},
                         {"name": "7 days", "remaining": 0, "resetsAt": "2026-12-16T17:47:00Z"}]},
            {"provider": "agy", "user": "untimed-open", "kind": "subscription",
             "windows": [{"name": "5 hours", "remaining": 90, "resetsAt": "2026-12-09T22:47:00Z"},
                         {"name": "7 days", "remaining": 70, "resetsAt": "2026-12-16T17:47:00Z"}]},
        ])
        snap, _calls = run_gateway_snapshot(self.limits_path, quota, now, ps_runner())
        timed = gateway_snapshot.code("agy", "timed-zero")
        untimed = gateway_snapshot.code("agy", "untimed-open")
        by_account = {row["account"]: row for row in snap["accounts"]}
        self.assertEqual(by_account[timed]["state"], "exhausted")
        self.assertEqual(by_account[untimed]["state"], "unknown")
        self.assertEqual(snap["taken_at"], "2026-12-09T17:47:29Z")
        self.assertTrue(snap["capacity_fresh"])
        from tests.test_route import RouteDirectLaneTest
        from workro.route import route
        routed = RouteDirectLaneTest()._fixture()
        routed["snapshot"]["accounts"] = snap["accounts"]
        routed["snapshot"]["taken_at"] = snap["taken_at"]
        routed["snapshot"]["capacity_fresh"] = snap["capacity_fresh"]
        routed["config"]["routing"]["ratings"][0]["group"] = "group-a"
        routed["now"] = "2026-12-09T17:48:00Z"
        result = route(routed["node"], routed["config"], routed["snapshot"], routed["now"])
        self.assertNotEqual(result.get("account"), untimed)
        self.assertIn("capacity_unknown", [item["reason"] for item in result.get("excluded") or []])

    def test_gateway_snapshot_does_not_invent_unmetered_accounts(self):
        now = datetime(2026, 12, 9, 17, 48, tzinfo=timezone.utc)
        quota = json.dumps([
            {"provider": "grok", "user": "acct-g", "readAt": "2026-12-09T17:47:29Z", "kind": "subscription",
             "windows": [{"name": "7 days", "remaining": 80, "resetsAt": "2026-12-16T17:47:00Z"}]},
        ])
        snap, _calls = run_gateway_snapshot(self.limits_path, quota, now, ps_runner())
        self.assertNotIn("reason", snap)
        lanes = [row["lane"] for row in snap["accounts"]]
        self.assertEqual(lanes, ["grok"])
        self.assertEqual(snap["accounts"][0]["state"], "enough")
        self.assertNotIn("agy", lanes)
        self.assertNotIn("cursor", lanes)

    def test_no_src_file_references_old_default_capacity_path(self):
        old_rel = "/".join(("workflow", "scripts", "fleet", "capacity.sh"))
        old_full = "/".join(("code", "workflow", "scripts", "fleet", "capacity.sh"))
        old_dir_prefix = "/".join(("workflow", "scripts", "fleet"))
        src_files = sorted((REPO_ROOT / "src").rglob("*.py"))
        self.assertTrue(src_files)
        for path in src_files:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(old_rel, text, "Old default path leaked in %s" % path)
            self.assertNotIn(old_full, text, "Old default path leaked in %s" % path)
            self.assertNotIn(old_dir_prefix, text, "Old repo fleet path leaked in %s" % path)
            self.assertNotRegex(
                text,
                r'["\']code["\']\s*,\s*["\']workflow["\']\s*,\s*["\']scripts["\']\s*,\s*["\']fleet["\']',
                "Old default path tuple leaked in %s" % path,
            )
        self.assertNotIn(old_dir_prefix, readings.__doc__ or "")

    def test_readings_main_surfaces_capacity_source_missing_exit_1(self):
        import io

        cleaned_env = dict(os.environ)
        cleaned_env.pop("WORKRO_CAPACITY_SCRIPT", None)
        buf = io.StringIO()
        with patch.dict(os.environ, cleaned_env, clear=True), patch("sys.stdout", buf), patch(
            "workro.readings.subprocess.run",
            side_effect=AssertionError("subprocess.run must not be called"),
        ):
            rc = readings.main()
        self.assertEqual(rc, 1)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["reason"], "capacity_source_missing")
        self.assertEqual(payload["accounts"], [])

    def test_snapshot_include_accounts_false_collects_local_without_capacity_script(self):
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        for env_patch in ({}, {"WORKRO_CAPACITY_SCRIPT": "/nonexistent/capacity.sh"}):
            with self.subTest(env_patch=env_patch):
                cleaned_env = dict(os.environ)
                cleaned_env.pop("WORKRO_CAPACITY_SCRIPT", None)
                cleaned_env.update(env_patch)
                calls = []
                runner = forbid_bash(
                    ps_runner(),
                    "capacity script must not be called when include_accounts=False",
                    calls,
                )

                with patch.dict(os.environ, cleaned_env, clear=True):
                    snap = readings.snapshot(
                        limits_path=self.limits_path,
                        now=now,
                        run_cmd=runner,
                        include_accounts=False,
                    )
                self.assertNotIn("reason", snap)
                self.assertFalse(snap["capacity_fresh"])
                self.assertEqual(snap["accounts"], [])
                self.assertEqual(snap["key_allow"], [])
                self.assertEqual(snap["local"]["state"], "enough")
                self.assertIsInstance(snap["local"]["active_workers"], int)
                self.assertIsInstance(snap["local"]["external_procs"], int)
                self.assertTrue(calls)
                self.assertFalse(any(argv and argv[0] == "bash" for argv in calls))

        # Still fails closed on invalid readings-map.json even when include_accounts=False.
        with config_test_dir() as raw_tmp:
            bad_map = Path(os.path.realpath(raw_tmp)) / "readings-map.json"
            bad_map.write_text("{not-json", encoding="utf-8")

            def forbidden_runner(argv, timeout=None, env=None):
                raise AssertionError("runner must not be called on invalid readings-map.json")

            cleaned_env = dict(os.environ)
            cleaned_env.pop("WORKRO_CAPACITY_SCRIPT", None)
            with patch.dict(os.environ, cleaned_env, clear=True):
                snap_bad = readings.snapshot(
                    limits_path=self.limits_path,
                    now=now,
                    readings_map_path=bad_map,
                    run_cmd=forbidden_runner,
                    include_accounts=False,
                )
            self.assertIn("readings-map.json", snap_bad["reason"])
            self.assertEqual(snap_bad["local"]["state"], "unknown")


class TestClaudeWeeklyTotalVsSubBucket(unittest.TestCase):
    """Issue #198: only account-total weekly lines feed the 7d window (synthetic text only)."""

    NOW = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)

    def _by_acct(self, fixture_name):
        return {a["account"]: a for a in _parse_cap(_fixture_text(fixture_name), now=self.NOW)}

    def test_subbucket_only_is_unknown_7d_never_subbucket_value(self):
        by_acct = self._by_acct("claude_usage_subbucket_only.txt")
        for handle in ("acct-s1", "acct-s2"):
            row = by_acct[handle]
            self.assertIsNone(row["windows"]["7d"], handle)
            self.assertEqual(row["windows"]["5h"], 70, handle)
            self.assertEqual(row["state"], "unknown", handle)
            self.assertEqual(row["capacity_unavailable"], "unknown", handle)

    def test_total_plus_subbucket_uses_total_in_either_order(self):
        by_acct = self._by_acct("claude_usage_mixed.txt")
        for handle in ("acct-u1", "acct-u2"):
            row = by_acct[handle]
            self.assertEqual(row["windows"]["7d"], 81, handle)
            self.assertEqual(row["windows"]["5h"], 70, handle)
            self.assertEqual(row["state"], "enough", handle)
        self.assertEqual(by_acct["acct-u3"]["windows"]["7d"], 19)
        self.assertEqual(by_acct["acct-u3"]["state"], "enough")

    def test_current_week_all_models_with_middle_segment(self):
        by_acct = self._by_acct("claude_usage_total_only.txt")
        self.assertEqual(by_acct["acct-t1"]["windows"]["7d"], 19)
        self.assertEqual(by_acct["acct-t1"]["windows"]["5h"], 70)
        self.assertEqual(by_acct["acct-t1"]["state"], "enough")
        self.assertEqual(by_acct["acct-t2"]["windows"]["7d"], 64)
        self.assertEqual(by_acct["acct-t2"]["state"], "enough")

    def test_inline_window_parsing_labels(self):
        parse = readings._parse_standard_windows
        self.assertIsNone(parse("weekly (Fable) 100%")["7d"])
        self.assertIsNone(parse("weekly (Sonnet) 40% · 5h 50%")["7d"])
        self.assertEqual(parse("weekly 81% · weekly (Fable) 100%")["7d"], 81)
        self.assertEqual(parse("weekly (Fable) 100% · weekly 81%")["7d"], 81)
        self.assertEqual(parse("weekly (all models) 33%")["7d"], 33)
        self.assertEqual(parse("7 days 23%")["7d"], 23)
        self.assertEqual(parse("7d 12%")["7d"], 12)
        self.assertEqual(
            parse("Current week (all models): 19% used · day 3 of 7 · resets Dec 12")["7d"], 19,
        )
        self.assertEqual(parse("5 hours 70% · weekly (Fable) 100%")["5h"], 70)

    def test_zero_subbucket_never_becomes_7d_but_stays_exhausted(self):
        raw = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                       状态     重置/恢复      来源\n"
            "claude   acct-v1   5 hours 70% · weekly 81% · weekly (Fable) 0%   可用     -            实测/claude\n"
        )
        row = _parse_cap(raw, now=self.NOW)[0]
        self.assertEqual(row["windows"]["7d"], 81)
        self.assertEqual(row["state"], "exhausted")


class TestClaudeUsageDirectProbe(ReadingsFixtureTest):
    """Direct bounded Claude /usage probe fallback when summary leaves total 7d missing or unknown."""

    NOW = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
    CLAUDE_ARGV = ["/opt/workro-example/bin/claude", "-p", "/usage", "--output-format", "json"]

    def _write_config(self, doc):
        (self.limits_path.parent / "config.json").write_text(json.dumps(doc), encoding="utf-8")

    def _remove_config(self):
        cfg = self.limits_path.parent / "config.json"
        if cfg.exists():
            cfg.unlink()

    def _snap(self, capacity_out, probe_runner, *, capacity_rc=0, now=None):
        return readings.snapshot(
            limits_path=self.limits_path,
            now=self.NOW if now is None else now,
            run_cmd=ps_runner(capacity_out=capacity_out, capacity_rc=capacity_rc),
            claude_usage_runner=probe_runner,
        )

    def test_subbucket_only_summary_runs_one_probe_and_converts_used_to_remaining(self):
        self._write_config({"claude_usage_argv": self.CLAUDE_ARGV})
        probe_out = _fixture_text("claude_usage_probe.json")
        calls = []

        def fake_probe(argv, timeout_s, max_output_bytes, env):
            calls.append({
                "argv": list(argv),
                "timeout_s": timeout_s,
                "max_output_bytes": max_output_bytes,
                "env": dict(env) if env is not None else None,
            })
            return 0, probe_out, None

        with patch.dict(os.environ, {"WORKRO_AMBIENT_SECRET_TEST": "should-not-leak"}):
            snap = self._snap(_fixture_text("claude_usage_subbucket_only.txt"), fake_probe)

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"], self.CLAUDE_ARGV)
        self.assertGreater(calls[0]["timeout_s"], 0)
        self.assertLessEqual(calls[0]["timeout_s"], 30.0)
        self.assertGreater(calls[0]["max_output_bytes"], 0)
        self.assertIsInstance(calls[0]["env"], dict)
        self.assertIn("PATH", calls[0]["env"])
        self.assertNotIn("WORKRO_AMBIENT_SECRET_TEST", calls[0]["env"])

        by_acct = {row["account"]: row for row in snap["accounts"]}
        for handle in ("acct-s1", "acct-s2"):
            row = by_acct[handle]
            self.assertEqual(row["windows"], {"5h": 70, "7d": 77}, handle)
            self.assertEqual(row["state"], "enough", handle)
            self.assertNotIn("capacity_unavailable", row, handle)

        bound, err = readings.restrict_lane_accounts(
            {"id": "claude-cloud", "account_ref": "acct-s1"},
            snap["accounts"],
            fresh=True,
            now_dt=self.NOW,
            capacity_fresh=snap["capacity_fresh"],
        )
        self.assertIsNone(err)
        self.assertEqual(len(bound), 1)
        self.assertEqual(bound[0]["windows"]["7d"], 77)

    def test_probe_result_formats_boundary_values_and_unknown_summary_segment(self):
        self._write_config({"claude_usage_argv": self.CLAUDE_ARGV})
        subbucket_summary = _fixture_text("claude_usage_subbucket_only.txt")
        cases = (
            ("plain_line", "Current week (all models): 23% used", 77, "enough", None),
            ("resets_only", "Current week (all models): 23% used · resets Dec 15, 3am (UTC)", 77, "enough", None),
            ("zero_used", "Current week (all models): 0% used · day 1 of 7 · resets Dec 15", 100, "enough", None),
            ("full_used", "Current week (all models): 100% used · day 7 of 7 · resets Dec 15", 0, "exhausted", "low_headroom"),
            ("decimal_used", "Current week (all models): 23.5% used · resets Dec 15", 76.5, "enough", None),
            ("low_headroom", "Current week (all models): 95% used · resets Dec 15", 5, "enough", "low_headroom"),
        )
        for label, result_text, exp_7d, exp_state, exp_unavail in cases:
            with self.subTest(case=label):
                payload = json.dumps({"type": "result", "is_error": False, "result": result_text})
                snap = self._snap(subbucket_summary, lambda *a: (0, payload, None))
                row = next(r for r in snap["accounts"] if r["account"] == "acct-s1")
                self.assertEqual(row["windows"]["7d"], exp_7d)
                self.assertEqual(row["state"], exp_state)
                self.assertEqual(row.get("capacity_unavailable"), exp_unavail)

        # Summary with explicit unknown 7d (`weekly -`) also recovers via probe.
        dash_summary = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                状态     重置/恢复             来源\n"
            "claude   acct-d1   5 hours 70% · weekly -      可用     12-12T00:00Z      实测/claude\n"
        )
        snap_dash = self._snap(dash_summary, lambda *a: (0, _fixture_text("claude_usage_probe.json"), None))
        row_dash = snap_dash["accounts"][0]
        self.assertEqual(row_dash["windows"], {"5h": 70, "7d": 77})
        self.assertEqual(row_dash["state"], "enough")
        self.assertNotIn("capacity_unavailable", row_dash)

    def test_probe_without_all_models_line_keeps_7d_unknown(self):
        self._write_config({"claude_usage_argv": self.CLAUDE_ARGV})
        subbucket_summary = _fixture_text("claude_usage_subbucket_only.txt")
        cases = (
            ("subbuckets_only", "Current session: 30% used\nCurrent week (Fable): 10% used\nCurrent week (Sonnet): 5% used\n"),
            ("session_only", "Current session: 30% used · resets 5pm\n"),
            ("empty_result", ""),
            ("remaining_not_used", "Current week (all models): 23% remaining · resets Dec 15\n"),
            ("missing_sep_after_used", "Current week (all models): 23% usedresets Dec 15\n"),
            ("conflicting_lines", "Current week (all models): 23% used\nCurrent week (all models): 40% used\n"),
        )
        for label, result_text in cases:
            with self.subTest(case=label):
                payload = json.dumps({"type": "result", "is_error": False, "result": result_text})
                snap = self._snap(subbucket_summary, lambda *a: (0, payload, None))
                for row in snap["accounts"]:
                    self.assertIsNone(row["windows"]["7d"])
                    self.assertEqual(row["state"], "unknown")
                    self.assertEqual(row.get("capacity_unavailable"), "unknown")

    def test_probe_timeout_nonzero_bad_json_out_of_range_and_oversized_keep_7d_unknown(self):
        self._write_config({"claude_usage_argv": self.CLAUDE_ARGV})
        subbucket_summary = _fixture_text("claude_usage_subbucket_only.txt")
        valid_probe = _fixture_text("claude_usage_probe.json")

        def raise_timeout(*_args):
            raise subprocess.TimeoutExpired(cmd=self.CLAUDE_ARGV, timeout=30)

        cases = (
            ("timeout_err", lambda *a: (None, "", "timeout")),
            ("timeout_exc", raise_timeout),
            ("nonzero_rc", lambda *a: (1, valid_probe, None)),
            ("bad_json", lambda *a: (0, "{not-json", None)),
            ("non_dict_json", lambda *a: (0, "[]", None)),
            ("missing_result", lambda *a: (0, '{"type":"result"}', None)),
            ("non_str_result", lambda *a: (0, '{"result": ["Current week (all models): 23% used"]}', None)),
            ("is_error_true", lambda *a: (0, json.dumps({"is_error": True, "result": "Current week (all models): 23% used"}), None)),
            ("out_of_range_neg", lambda *a: (0, json.dumps({"result": "Current week (all models): -1% used"}), None)),
            ("out_of_range_over", lambda *a: (0, json.dumps({"result": "Current week (all models): 101% used"}), None)),
            ("oversized", lambda *a: (0, "x" * (readings.DEFAULT_CLAUDE_USAGE_MAX_OUTPUT_BYTES + 1), None)),
        )
        for label, runner in cases:
            with self.subTest(case=label):
                snap = self._snap(subbucket_summary, runner)
                for row in snap["accounts"]:
                    self.assertIsNone(row["windows"]["7d"])
                    self.assertEqual(row["state"], "unknown")
                    self.assertEqual(row.get("capacity_unavailable"), "unknown")

    def test_absent_or_invalid_claude_usage_argv_never_invokes_probe(self):
        subbucket_summary = _fixture_text("claude_usage_subbucket_only.txt")
        calls = []

        def forbid_probe(*args):
            calls.append(args)
            raise AssertionError("probe runner must not be invoked: %r" % (args,))

        cases = (
            ("no_config_file", None),
            ("absent_key", {"gateway_cmd": "/opt/workro-example/bin/gw"}),
            ("null_argv", {"claude_usage_argv": None}),
            ("empty_list", {"claude_usage_argv": []}),
            ("relative_cmd", {"claude_usage_argv": ["claude", "-p", "/usage"]}),
            ("shell_cmd", {"claude_usage_argv": ["/bin/sh", "-c", "claude -p /usage"]}),
            ("env_wrapper", {"claude_usage_argv": ["/usr/bin/env", "claude", "-p", "/usage"]}),
            ("python_interp", {"claude_usage_argv": ["/usr/bin/python3", "-c", "print(1)"]}),
            ("dotdot_path", {"claude_usage_argv": ["/opt/bin/../bin/claude", "-p", "/usage"]}),
            ("empty_arg", {"claude_usage_argv": ["/opt/workro-example/bin/claude", ""]}),
            ("control_char_arg", {"claude_usage_argv": ["/opt/workro-example/bin/claude", "-p", "/usage\n"]}),
        )
        for label, cfg_doc in cases:
            with self.subTest(case=label):
                calls.clear()
                if cfg_doc is None:
                    self._remove_config()
                else:
                    self._write_config(cfg_doc)
                snap = self._snap(subbucket_summary, forbid_probe)
                self.assertEqual(calls, [])
                for row in snap["accounts"]:
                    self.assertIsNone(row["windows"]["7d"])
                    self.assertEqual(row["state"], "unknown")

    def test_summary_with_total_line_or_stale_or_failed_never_invokes_probe(self):
        self._write_config({"claude_usage_argv": self.CLAUDE_ARGV})
        calls = []

        def forbid_probe(*args):
            calls.append(args)
            raise AssertionError("probe runner must not be invoked when total already present or summary invalid")

        for fixture_name, expected in (
            ("claude_usage_total_only.txt", {"acct-t1": 19, "acct-t2": 64}),
            ("claude_usage_mixed.txt", {"acct-u1": 81, "acct-u2": 81, "acct-u3": 19}),
            ("capacity_summary_normal.txt", {"acct-q": 42}),
        ):
            with self.subTest(fixture=fixture_name):
                calls.clear()
                snap = self._snap(_fixture_text(fixture_name), forbid_probe)
                self.assertEqual(calls, [])
                by_acct = {row["account"]: row for row in snap["accounts"] if row["lane"] == "claude"}
                for handle, exp_7d in expected.items():
                    self.assertEqual(by_acct[handle]["windows"]["7d"], exp_7d)

        # Stale summary (>600s) and non-zero capacity script rc never invoke probe.
        calls.clear()
        stale_now = datetime(2026, 12, 9, 17, 58, 0, tzinfo=timezone.utc)
        snap_stale = self._snap(_fixture_text("claude_usage_subbucket_only.txt"), forbid_probe, now=stale_now)
        self.assertEqual(calls, [])
        self.assertTrue(all(row["state"] == "unknown" for row in snap_stale["accounts"]))

        calls.clear()
        snap_rc = self._snap(_fixture_text("claude_usage_subbucket_only.txt"), forbid_probe, capacity_rc=1)
        self.assertEqual(calls, [])
        self.assertTrue(all(row["state"] == "unknown" for row in snap_rc["accounts"]))

    def test_default_probe_runner_uses_bounded_no_shell_runner_and_zero_subbucket_stays_exhausted(self):
        self._write_config({"claude_usage_argv": self.CLAUDE_ARGV})
        probe_out = _fixture_text("claude_usage_probe.json")
        seen = []

        def fake_bounded(argv, timeout_s, max_output_bytes, env=None):
            seen.append((list(argv), timeout_s, max_output_bytes, dict(env or {})))
            return 0, probe_out, None

        zero_subbucket = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                                   状态     重置/恢复             来源\n"
            "claude   acct-z0   5 hours 70% · weekly (Fable) 0%             可用     12-12T00:00Z      实测/claude\n"
        )
        with patch("workro.gateway_snapshot._run_bounded", side_effect=fake_bounded):
            snap = readings.snapshot(
                limits_path=self.limits_path,
                now=self.NOW,
                run_cmd=ps_runner(capacity_out=zero_subbucket),
            )
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], self.CLAUDE_ARGV)
        self.assertLessEqual(seen[0][1], 30.0)
        self.assertEqual(seen[0][2], readings.DEFAULT_CLAUDE_USAGE_MAX_OUTPUT_BYTES)
        self.assertEqual(snap["accounts"][0]["windows"], {"5h": 70, "7d": 77})
        self.assertEqual(snap["accounts"][0]["state"], "exhausted")

    def _write_readings_map(self, doc):
        (self.limits_path.parent / "readings-map.json").write_text(json.dumps(doc), encoding="utf-8")

    def _claude_7d_map(self):
        return {
            "lanes": {
                "codex": {"group": "group-a", "required_windows": ["5h", "7d"]},
                "grok": {"group": "group-b", "required_windows": ["7d"]},
                "claude": {"group": "group-d", "required_windows": ["7d"]},
            },
            "providers": {},
        }

    def _gateway_snap(self, quota_json, probe_runner, *, config_extra=None, lanes_doc=None, now=None):
        cfg = self.limits_path.parent
        gateway = cfg / "gw-bin"
        gateway.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        gateway.chmod(0o755)
        cfg_doc = {"gateway_cmd": str(gateway)}
        if config_extra is not None:
            cfg_doc.update(config_extra)
        self._write_config(cfg_doc)
        lanes_path = cfg / "lanes.json"
        if lanes_doc is not None:
            lanes_path.write_text(json.dumps(lanes_doc), encoding="utf-8")
        elif lanes_path.exists():
            lanes_path.unlink()

        def gw_runner(argv, timeout_s, max_output_bytes, env):
            return (0, quota_json, None) if "quota" in argv else (1, "", "unused")

        cleaned = dict(os.environ)
        cleaned.pop("WORKRO_CAPACITY_SCRIPT", None)
        local = forbid_bash(ps_runner(), "capacity script must not run in gateway path")
        with patch.dict(os.environ, cleaned, clear=True):
            return readings.snapshot(
                limits_path=self.limits_path,
                now=self.NOW if now is None else now,
                run_cmd=local,
                gateway_runner=gw_runner,
                claude_usage_runner=probe_runner,
            )

    def _route_claude(self, snap, account_ref):
        from tests._helpers_route import build_env, make_lane, make_node, make_rating
        from workro.route import route

        rating = make_rating("impl-claude", task_type="implement", agent="claude", family="anthropic", group="group-d", model="claude-synth-1")
        lane = dict(
            make_lane("claude-cloud", agent="claude", placement="claude_cloud", key="direct"),
            account_lane="claude", account_ref=account_ref,
        )
        cfg_env, _ = build_env(
            [rating], [lane], snap["accounts"],
            groups={"group-d": ["anthropic"]},
            group_members={"group-d": [account_ref]},
            readings_map=readings.load_readings_map(),
        )
        return route(make_node(task_type="implement"), cfg_env, snap, "2026-12-09T17:48:00Z")

    def test_unknown_claude_summary_row_recovers_when_probe_supplies_all_required_windows(self):
        self._write_config({"claude_usage_argv": self.CLAUDE_ARGV})
        self._write_readings_map(self._claude_7d_map())
        probe_out = _fixture_text("claude_usage_probe.json")
        calls = []

        def fake_probe(argv, timeout_s, max_output_bytes, env):
            calls.append(list(argv))
            return 0, probe_out, None

        live_summary = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                                         状态     重置/恢复      来源\n"
            "claude   acct-c1   weekly (Fable) 100% · 缺5 hours、weekly 未知           未知     -            实测/claude\n"
            "grok     acct-g1   7 days 未知                                            未知     -            实测/remote\n"
        )
        snap = self._snap(live_summary, fake_probe)
        self.assertEqual(calls, [self.CLAUDE_ARGV])

        by_acct = {row["account"]: row for row in snap["accounts"]}
        claude_row = by_acct["acct-c1"]
        self.assertEqual(claude_row["windows"], {"5h": None, "7d": 77})
        self.assertEqual(claude_row["state"], "enough")
        self.assertNotIn("capacity_unavailable", claude_row)

        bound, err = readings.restrict_lane_accounts(
            {"id": "claude-cloud", "account_ref": "acct-c1"},
            snap["accounts"],
            fresh=True,
            now_dt=self.NOW,
            capacity_fresh=snap["capacity_fresh"],
        )
        self.assertIsNone(err)
        self.assertEqual(len(bound), 1)
        self.assertEqual(bound[0]["windows"]["7d"], 77)
        routed = self._route_claude(snap, "acct-c1")
        self.assertEqual((routed.get("lane_id"), routed.get("account")), ("claude-cloud", "acct-c1"), routed)

        # Non-claude unknown rows must remain fail-closed unknown.
        grok_row = by_acct["acct-g1"]
        self.assertEqual(grok_row["state"], "unknown")
        self.assertEqual(grok_row.get("capacity_unavailable"), "unknown")

        # When readings-map requires both 5h and 7d, probing 7d alone cannot upgrade an 未知 row.
        self._write_readings_map({
            "lanes": {"claude": {"group": "group-d", "required_windows": ["5h", "7d"]}},
            "providers": {},
        })
        summary_with_5h = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                                   状态     重置/恢复      来源\n"
            "claude   acct-c2   5 hours 70% · weekly (Fable) 100%              未知     -            实测/claude\n"
        )
        snap_5h = self._snap(summary_with_5h, lambda *a: (0, probe_out, None))
        row_5h = snap_5h["accounts"][0]
        self.assertEqual(row_5h["state"], "unknown")
        self.assertEqual(row_5h.get("capacity_unavailable"), "unknown")

    def test_unknown_claude_summary_threshold_boundary_and_probe_failure(self):
        self._write_config({"claude_usage_argv": self.CLAUDE_ARGV})
        self._write_readings_map(self._claude_7d_map())
        unknown_summary = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                                         状态     重置/恢复      来源\n"
            "claude   acct-c1   weekly (Fable) 100% · 缺5 hours、weekly 未知           未知     -            实测/claude\n"
        )
        cases = (
            ("above_threshold", "Current week (all models): 89% used · resets Dec 15", 11, "enough", None),
            ("at_threshold", "Current week (all models): 90% used · resets Dec 15", 10, "enough", None),
            ("below_threshold", "Current week (all models): 91% used · resets Dec 15", 9, "enough", "low_headroom"),
            ("exhausted_zero", "Current week (all models): 100% used · resets Dec 15", 0, "exhausted", "low_headroom"),
        )
        for label, result_text, exp_7d, exp_state, exp_unavail in cases:
            with self.subTest(case=label):
                payload = json.dumps({"type": "result", "is_error": False, "result": result_text})
                snap = self._snap(unknown_summary, lambda *a, p=payload: (0, p, None))
                row = snap["accounts"][0]
                self.assertEqual(row["windows"]["7d"], exp_7d)
                self.assertEqual(row["state"], exp_state)
                self.assertEqual(row.get("capacity_unavailable"), exp_unavail)

        # Custom header threshold (20%) is respected identically to a 可用 row.
        summary_20 = unknown_summary.replace("阈值 10%", "阈值 20%")
        for label, used, exp_7d, exp_unavail in (("at_20", 80, 20, None), ("below_20", 81, 19, "low_headroom")):
            with self.subTest(case=label):
                payload = json.dumps({"type": "result", "is_error": False, "result": f"Current week (all models): {used}% used"})
                snap = self._snap(summary_20, lambda *a, p=payload: (0, p, None))
                row = snap["accounts"][0]
                self.assertEqual(row["windows"]["7d"], exp_7d)
                self.assertEqual(row["state"], "enough")
                self.assertEqual(row.get("capacity_unavailable"), exp_unavail)

        # Probe failure or sub-bucket-only output keeps fail-closed unknown.
        fail_cases = (
            ("timeout", lambda *a: (None, "", "timeout")),
            ("nonzero", lambda *a: (1, _fixture_text("claude_usage_probe.json"), None)),
            ("subbucket_only", lambda *a: (0, json.dumps({"result": "Current week (Fable): 10% used\n"}), None)),
        )
        for label, runner in fail_cases:
            with self.subTest(fail=label):
                snap = self._snap(unknown_summary, runner)
                row = snap["accounts"][0]
                self.assertIsNone(row["windows"]["7d"])
                self.assertEqual(row["state"], "unknown")
                self.assertEqual(row.get("capacity_unavailable"), "unknown")

        # Explicit 0% sub-bucket on an 未知 row stays exhausted even when probe returns 77%.
        zero_sub_unknown = unknown_summary.replace("weekly (Fable) 100%", "weekly (Fable) 0%")
        snap_zero_sub = self._snap(zero_sub_unknown, lambda *a: (0, _fixture_text("claude_usage_probe.json"), None))
        row_zero_sub = snap_zero_sub["accounts"][0]
        self.assertEqual(row_zero_sub["windows"]["7d"], 77)
        self.assertEqual(row_zero_sub["state"], "exhausted")
        self.assertEqual(row_zero_sub.get("capacity_unavailable"), "low_headroom")

    def test_paused_and_low_headroom_claude_summary_rows_stay_unchanged(self):
        self._write_config({"claude_usage_argv": self.CLAUDE_ARGV})
        self._write_readings_map(self._claude_7d_map())
        calls = []

        def probe_runner(argv, timeout_s, max_output_bytes, env):
            calls.append(list(argv))
            return 0, _fixture_text("claude_usage_probe.json"), None

        summary = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                                         状态     重置/恢复      来源\n"
            "claude   acct-p1   weekly (Fable) 100% · 缺5 hours、weekly 未知           暂停     12-12T00:00Z  实测/claude\n"
            "claude   acct-l1   weekly (Fable) 100% · 缺5 hours、weekly 未知           余量低   12-12T00:00Z  实测/claude\n"
        )
        snap = self._snap(summary, probe_runner)
        self.assertEqual(calls, [self.CLAUDE_ARGV])
        by_acct = {row["account"]: row for row in snap["accounts"]}
        self.assertEqual(by_acct["acct-p1"]["state"], "exhausted")
        self.assertEqual(by_acct["acct-p1"].get("capacity_unavailable"), "paused")
        self.assertEqual(by_acct["acct-p1"]["windows"], {"5h": None, "7d": 77})
        self.assertEqual(by_acct["acct-l1"]["state"], "exhausted")
        self.assertEqual(by_acct["acct-l1"].get("capacity_unavailable"), "low_headroom")
        self.assertEqual(by_acct["acct-l1"]["windows"], {"5h": None, "7d": 77})

        direct_calls = []

        def direct_probe():
            direct_calls.append(1)
            return 77

        direct_accounts, _gen, direct_fresh = readings._parse_capacity_summary_with_meta(
            summary, now=self.NOW, freshness_s=600, readings_map=None, claude_7d_probe=direct_probe,
        )
        self.assertTrue(direct_fresh)
        self.assertEqual(direct_calls, [1])
        direct_by_acct = {row["account"]: row for row in direct_accounts}
        self.assertEqual(direct_by_acct["acct-p1"]["state"], "exhausted")
        self.assertEqual(direct_by_acct["acct-p1"].get("capacity_unavailable"), "paused")
        self.assertEqual(direct_by_acct["acct-p1"]["windows"], {"5h": None, "7d": 77})
        self.assertEqual(direct_by_acct["acct-l1"]["state"], "exhausted")
        self.assertEqual(direct_by_acct["acct-l1"].get("capacity_unavailable"), "low_headroom")
        self.assertEqual(direct_by_acct["acct-l1"]["windows"], {"5h": None, "7d": 77})

    def test_gateway_snapshot_probes_claude_when_absent_and_emits_subscription_row(self):
        from workro.schema import ACCOUNT, validate

        self._write_readings_map(self._claude_7d_map())
        codex_quota = json.dumps([{
            "provider": "codex", "user": "acct-env1", "readAt": "2026-12-09T17:47:29Z",
            "kind": "subscription",
            "windows": [
                {"name": "5 hours", "remaining": 90, "resetsAt": "2026-12-09T22:47:00Z"},
                {"name": "7 days", "remaining": 70, "resetsAt": "2026-12-16T17:47:00Z"},
            ],
        }])
        probe_out = _fixture_text("claude_usage_probe.json")
        calls = []

        def fake_probe(argv, timeout_s, max_output_bytes, env):
            calls.append({
                "argv": list(argv),
                "timeout_s": timeout_s,
                "max_output_bytes": max_output_bytes,
                "env": dict(env) if env is not None else None,
            })
            return 0, probe_out, None

        with patch.dict(os.environ, {"WORKRO_AMBIENT_SECRET_TEST": "should-not-leak"}):
            snap = self._gateway_snap(
                codex_quota, fake_probe, config_extra={"claude_usage_argv": self.CLAUDE_ARGV},
            )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"], self.CLAUDE_ARGV)
        self.assertLessEqual(calls[0]["timeout_s"], 30.0)
        self.assertNotIn("WORKRO_AMBIENT_SECRET_TEST", calls[0]["env"])
        self.assertTrue(snap["capacity_fresh"])

        claude_rows = [row for row in snap["accounts"] if row["lane"] == "claude"]
        self.assertEqual(len(claude_rows), 1)
        claude_row = claude_rows[0]
        self.assertTrue(validate(claude_row, ACCOUNT), claude_row)
        self.assertEqual(claude_row["family"], "anthropic")
        self.assertEqual(claude_row["group"], "group-d")
        self.assertIs(claude_row["paid"], False)
        self.assertEqual(claude_row["state"], "enough")
        self.assertEqual(claude_row["windows"], {"7d": 77})
        self.assertNotIn("capacity_unavailable", claude_row)
        self.assertIn(claude_row["account"], {row["account"] for row in snap["key_allow"]})

        # Bound claude lane account_ref from lanes.json is reused and passes restrict_lane_accounts.
        bound_snap = self._gateway_snap(
            "[]",
            lambda *a: (0, probe_out, None),
            config_extra={"claude_usage_argv": self.CLAUDE_ARGV},
            lanes_doc={"lanes": [{"id": "claude-cloud", "agent": "claude", "account_lane": "claude", "account_ref": "acct-c1"}]},
        )
        self.assertTrue(bound_snap["capacity_fresh"])
        self.assertEqual(bound_snap["taken_at"], "2026-12-09T17:48:00Z")
        bound_row = bound_snap["accounts"][0]
        self.assertEqual((bound_row["lane"], bound_row["account"], bound_row["state"]), ("claude", "acct-c1", "enough"))
        bound, err = readings.restrict_lane_accounts(
            {"id": "claude-cloud", "account_ref": "acct-c1"},
            bound_snap["accounts"],
            fresh=True,
            now_dt=self.NOW,
            capacity_fresh=bound_snap["capacity_fresh"],
        )
        self.assertIsNone(err)
        self.assertEqual(len(bound), 1)

        # End-to-end route() check: claude lane routes on the emitted gateway probe row.
        routed = self._route_claude(bound_snap, "acct-c1")
        self.assertEqual((routed.get("lane_id"), routed.get("account")), ("claude-cloud", "acct-c1"), routed)

    def test_gateway_snapshot_claude_probe_exhausted_failure_and_subbucket_only(self):
        self._write_readings_map(self._claude_7d_map())
        codex_quota = json.dumps([{
            "provider": "codex", "user": "acct-env1", "readAt": "2026-12-09T17:47:29Z",
            "kind": "subscription",
            "windows": [
                {"name": "5 hours", "remaining": 90, "resetsAt": "2026-12-09T22:47:00Z"},
                {"name": "7 days", "remaining": 70, "resetsAt": "2026-12-16T17:47:00Z"},
            ],
        }])
        cases = (
            ("full_used_exhausted", (0, json.dumps({"result": "Current week (all models): 100% used"}), None),
             "exhausted", "low_headroom", {"7d": 0}),
            ("probe_timeout", (None, "", "timeout"), "unknown", "unknown", {}),
            ("probe_nonzero", (1, _fixture_text("claude_usage_probe.json"), None), "unknown", "unknown", {}),
            ("subbucket_only", (0, json.dumps({"result": "Current week (Fable): 10% used\nCurrent week (Sonnet): 5% used\n"}), None),
             "unknown", "unknown", {}),
        )
        for label, result, exp_state, exp_unavail, exp_windows in cases:
            with self.subTest(case=label):
                snap = self._gateway_snap(
                    codex_quota,
                    lambda *a, r=result: r,
                    config_extra={"claude_usage_argv": self.CLAUDE_ARGV},
                )
                self.assertTrue(snap["capacity_fresh"])
                by_lane = {row["lane"]: row for row in snap["accounts"]}
                self.assertEqual(by_lane["codex"]["state"], "enough")
                claude_row = by_lane["claude"]
                self.assertEqual(claude_row["state"], exp_state)
                self.assertEqual(claude_row.get("capacity_unavailable"), exp_unavail)
                self.assertEqual(claude_row["windows"], exp_windows)

    def test_gateway_snapshot_skips_claude_probe_when_unconfigured_wrong_windows_or_present(self):
        calls = []

        def forbid_probe(*args):
            calls.append(args)
            raise AssertionError("claude probe must not run: %r" % (args,))

        codex_only = json.dumps([{
            "provider": "codex", "user": "acct-env1", "readAt": "2026-12-09T17:47:29Z",
            "kind": "subscription",
            "windows": [
                {"name": "5 hours", "remaining": 90, "resetsAt": "2026-12-09T22:47:00Z"},
                {"name": "7 days", "remaining": 70, "resetsAt": "2026-12-16T17:47:00Z"},
            ],
        }])
        with_claude = json.dumps([
            json.loads(codex_only)[0],
            {
                "provider": "claude", "user": "acct-c1", "readAt": "2026-12-09T17:47:29Z",
                "kind": "subscription",
                "windows": [{"name": "7 days", "remaining": 65, "resetsAt": "2026-12-16T17:47:00Z"}],
            },
        ])
        cases = (
            ("no_claude_argv", self._claude_7d_map(), {}, codex_only, 0),
            ("invalid_shell_argv", self._claude_7d_map(),
             {"claude_usage_argv": ["/bin/sh", "-c", "claude -p /usage"]}, codex_only, 0),
            ("claude_not_in_map", {"lanes": {"codex": {"group": "group-a", "required_windows": ["5h", "7d"]}}, "providers": {}},
             {"claude_usage_argv": self.CLAUDE_ARGV}, codex_only, 0),
            ("claude_requires_5h_and_7d",
             {"lanes": {"codex": {"group": "group-a", "required_windows": ["5h", "7d"]},
                        "claude": {"group": "group-d", "required_windows": ["5h", "7d"]}}, "providers": {}},
             {"claude_usage_argv": self.CLAUDE_ARGV}, codex_only, 0),
            ("gateway_already_has_claude", self._claude_7d_map(),
             {"claude_usage_argv": self.CLAUDE_ARGV}, with_claude, 1),
        )
        for label, rmap, cfg_extra, quota_json, exp_claude_count in cases:
            with self.subTest(case=label):
                calls.clear()
                self._write_readings_map(rmap)
                snap = self._gateway_snap(quota_json, forbid_probe, config_extra=cfg_extra)
                self.assertEqual(calls, [])
                self.assertEqual(sum(1 for r in snap["accounts"] if r["lane"] == "claude"), exp_claude_count)


class OrcaOAuthAccountsProbeTests(unittest.TestCase):
    NOW = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
    FUTURE_5H_MS = int(datetime(2026, 12, 9, 21, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    FUTURE_7D_MS = int(datetime(2026, 12, 16, 17, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    PAST_5H_MS = int(datetime(2026, 12, 9, 16, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    ORCA_ARGV = ["/opt/workro-example/bin/orca", "account", "list", "--json"]

    def setUp(self):
        self._tmp = config_test_dir()
        self.cfg_dir = Path(os.path.realpath(self._tmp.name))
        self.limits_path = self.cfg_dir / "limits.json"
        self.limits_path.write_text(json.dumps({
            "freshness_s": {"value": 600},
            "local_workers": {"value": [2, 3]},
            "external_procs": {"value": 12},
        }), encoding="utf-8")
        self.map_path = self.cfg_dir / "readings-map.json"
        self.map_path.write_text(json.dumps({
            "lanes": {
                "codex": {"family": "openai", "group": "openai-synth", "required_windows": ["5h", "7d"]},
                "grok": {"family": "xai", "group": "xai-synth", "required_windows": ["7d"]},
            },
            "providers": {},
        }), encoding="utf-8")
        self.gw_bin = self.cfg_dir / "gw-bin"
        self.gw_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.gw_bin.chmod(0o755)
        self.cap_script = self.cfg_dir / "cap.sh"
        self.cap_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.cap_script.chmod(0o755)

    def tearDown(self):
        self._tmp.cleanup()

    def _write_config(self, extra=None):
        doc = {"gateway_cmd": str(self.gw_bin)}
        if extra:
            doc.update(extra)
        (self.cfg_dir / "config.json").write_text(json.dumps(doc), encoding="utf-8")

    def _envelope(self, *, active_id="raw-codex-active-1", active_rl=None, inactive=None, accounts=None, ok=True):
        from tests.synthetic_shapes import mail_address

        acct_list = accounts if accounts is not None else [
            {"id": active_id, "email": mail_address("active-user", "example.invalid")},
            {"id": "raw-codex-inactive-2", "email": mail_address("inactive-user", "example.invalid")},
        ]
        default_active = {
            "status": "ok",
            "session": {"usedPercent": 20, "resetsAt": self.FUTURE_5H_MS},
            "weekly": {"usedPercent": 35, "resetsAt": self.FUTURE_7D_MS},
        }
        default_inactive = [{
            "accountId": "raw-codex-inactive-2",
            "email": mail_address("inactive-user", "example.invalid"),
            "rateLimits": {
                "status": "ok",
                "session": {"usedPercent": 100, "resetsAt": self.FUTURE_5H_MS},
                "weekly": {"usedPercent": 40, "resetsAt": self.FUTURE_7D_MS},
            },
        }]
        return json.dumps({
            "ok": ok,
            "result": {
                "codex": {"activeAccountId": active_id, "accounts": acct_list},
                "rateLimits": {
                    "codex": default_active if active_rl is None else active_rl,
                    "inactiveCodexAccounts": default_inactive if inactive is None else inactive,
                },
            },
        })

    def _gateway_snap(self, quota_json, oauth_runner, *, config_extra=None, quota_rc=0):
        self._write_config(config_extra)

        def gw_runner(argv, timeout_s, max_output_bytes, env):
            if "quota" in argv:
                return (quota_rc, quota_json, None)
            return (1, "", "unused")

        cleaned = dict(os.environ)
        cleaned.pop("WORKRO_CAPACITY_SCRIPT", None)
        cleaned.pop("WORKRO_CONFIG_DIR", None)
        local = forbid_bash(ps_runner(), "capacity script must not run in gateway path")
        with patch.dict(os.environ, cleaned, clear=True):
            return readings.snapshot(
                limits_path=self.limits_path,
                readings_map_path=self.map_path,
                now=self.NOW,
                run_cmd=local,
                config_dir=self.cfg_dir,
                gateway_runner=gw_runner,
                orca_oauth_runner=oauth_runner,
            )

    def test_parses_active_and_inactive_accounts_merges_with_remote_and_anonymizes_handles(self):
        from tests.synthetic_shapes import mail_address

        remote_quota = json.dumps([{
            "provider": "codex", "user": "remote-acct-1", "readAt": "2026-12-09T17:47:00Z",
            "kind": "subscription",
            "windows": [
                {"name": "5 hours", "remaining": 90, "resetsAt": "2026-12-09T22:00:00Z"},
                {"name": "7 days", "remaining": 70, "resetsAt": "2026-12-16T17:00:00Z"},
            ],
        }])
        calls = []

        def fake_oauth(argv, timeout_s, max_output_bytes, env):
            calls.append({"argv": list(argv), "timeout_s": timeout_s, "max_bytes": max_output_bytes, "env": dict(env or {})})
            return 0, self._envelope(), None

        with patch.dict(os.environ, {"WORKRO_AMBIENT_SECRET_TEST": "must-not-leak"}):
            snap = self._gateway_snap(
                remote_quota, fake_oauth, config_extra={"orca_oauth_accounts_argv": self.ORCA_ARGV},
            )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"], self.ORCA_ARGV)
        self.assertLessEqual(calls[0]["timeout_s"], 30.0)
        self.assertLessEqual(calls[0]["max_bytes"], 256 * 1024)
        self.assertNotIn("WORKRO_AMBIENT_SECRET_TEST", calls[0]["env"])
        self.assertTrue(snap["capacity_fresh"])

        codex_rows = [r for r in snap["accounts"] if r["lane"] == "codex"]
        self.assertEqual(len(codex_rows), 3)
        oauth_rows = [r for r in codex_rows if r.get("account_source") == "orca_oauth"]
        remote_rows = [r for r in codex_rows if "account_source" not in r]
        self.assertEqual(len(remote_rows), 1)
        self.assertEqual(len(oauth_rows), 2)

        by_state = {r["state"]: r for r in oauth_rows}
        self.assertIn("enough", by_state)
        self.assertIn("exhausted", by_state)
        enough_row = by_state["enough"]
        self.assertEqual((enough_row["family"], enough_row["group"], enough_row["paid"]), ("openai", "openai-synth", False))
        self.assertEqual(enough_row["windows"], {"5h": 80, "7d": 65})
        self.assertEqual(enough_row["reset_at"], "2026-12-09T21:00:00Z")
        self.assertNotIn("capacity_unavailable", enough_row)

        exh_row = by_state["exhausted"]
        self.assertEqual(exh_row["windows"], {"5h": 0, "7d": 60})
        self.assertEqual(exh_row["reset_at"], "2026-12-09T21:00:00Z")
        self.assertEqual(exh_row.get("capacity_unavailable"), "low_headroom")

        # Zero raw email or accountId leakage anywhere in snapshot.
        serialized = json.dumps(snap)
        self.assertNotIn("raw-codex-active-1", serialized)
        self.assertNotIn("raw-codex-inactive-2", serialized)
        self.assertNotIn(mail_address("active-user", "example.invalid"), serialized)
        self.assertNotIn(mail_address("inactive-user", "example.invalid"), serialized)

    def test_passed_reset_and_bad_status_emit_unknown_and_empty_gateway_keeps_freshness(self):
        payload = self._envelope(
            accounts=[
                {"id": "raw-codex-active-1"},
                {"id": "raw-codex-inactive-2"},
                {"id": "raw-codex-ok-3"},
            ],
            active_rl={
                "status": "ok",
                "session": {"usedPercent": 100, "resetsAt": self.PAST_5H_MS},
                "weekly": {"usedPercent": 20, "resetsAt": self.FUTURE_7D_MS},
            },
            inactive=[
                {
                    "accountId": "raw-codex-inactive-2",
                    "rateLimits": {
                        "status": "error",
                        "session": {"usedPercent": 10, "resetsAt": self.FUTURE_5H_MS},
                        "weekly": {"usedPercent": 10, "resetsAt": self.FUTURE_7D_MS},
                    },
                },
                {
                    "accountId": "raw-codex-ok-3",
                    "rateLimits": {
                        "status": "ok",
                        "session": {"usedPercent": 10, "resetsAt": self.FUTURE_5H_MS},
                        "weekly": {"usedPercent": 25, "resetsAt": self.FUTURE_7D_MS},
                    },
                },
            ],
        )
        # Empty gateway quota ("[]") must stay fresh when probe returns valid rows.
        snap = self._gateway_snap(
            "[]",
            lambda *a: (0, payload, None),
            config_extra={"orca_oauth_accounts_argv": self.ORCA_ARGV},
        )
        self.assertTrue(snap["capacity_fresh"])
        self.assertEqual(len(snap["accounts"]), 3)
        states = sorted(r["state"] for r in snap["accounts"])
        self.assertEqual(states, ["enough", "unknown", "unknown"])

    def test_inactive_unmanaged_and_system_default_accounts_filtered(self):
        payload = self._envelope(
            accounts=[
                {"id": "raw-codex-active-1"},
                {"id": "codex-system-default"},
                {"id": "SYSTEM"},
            ],
            active_id="raw-codex-active-1",
            active_rl={
                "status": "ok",
                "session": {"usedPercent": 20, "resetsAt": self.FUTURE_5H_MS},
                "weekly": {"usedPercent": 35, "resetsAt": self.FUTURE_7D_MS},
            },
            inactive=[
                {
                    "accountId": "codex-system-default",
                    "rateLimits": {"status": "error", "message": "api key fallback"},
                },
                {
                    "accountId": "CODEX-SYSTEM-DEFAULT",
                    "rateLimits": {"status": "error"},
                },
                {
                    "accountId": "system",
                    "rateLimits": {"status": "error"},
                },
                {
                    "accountId": "raw-unmanaged-99",
                    "rateLimits": {
                        "status": "error",
                        "session": {"usedPercent": 10, "resetsAt": self.FUTURE_5H_MS},
                        "weekly": {"usedPercent": 10, "resetsAt": self.FUTURE_7D_MS},
                    },
                },
            ],
        )
        snap = self._gateway_snap(
            "[]",
            lambda *a: (0, payload, None),
            config_extra={"orca_oauth_accounts_argv": self.ORCA_ARGV},
        )
        self.assertTrue(snap["capacity_fresh"])
        self.assertEqual(len(snap["accounts"]), 1)
        expected_handle = readings._normalize_account_handle("orca_oauth/raw-codex-active-1")
        self.assertEqual(snap["accounts"][0]["account"], expected_handle)
        self.assertEqual(snap["accounts"][0]["state"], "enough")

        # Also verify activeAccountId="codex-system-default" or "system" is excluded.
        sys_payload = self._envelope(
            accounts=[{"id": "codex-system-default"}, {"id": "system"}],
            active_id="codex-system-default",
            inactive=[{"accountId": "codex-system-default", "rateLimits": {"status": "error"}}],
        )
        sys_snap = self._gateway_snap(
            "[]",
            lambda *a: (0, sys_payload, None),
            config_extra={"orca_oauth_accounts_argv": self.ORCA_ARGV},
        )
        self.assertEqual(sys_snap["accounts"], [])

    def test_exhausted_managed_oauth_with_errored_system_default_allows_paid_fallback(self):
        from tests._helpers_route import build_env, make_lane, make_node, make_rating
        from workro import route

        payload = self._envelope(
            accounts=[
                {"id": "raw-codex-active-1"},
                {"id": "raw-codex-inactive-2"},
            ],
            active_id="raw-codex-active-1",
            active_rl={
                "status": "ok",
                "session": {"usedPercent": 100, "resetsAt": self.FUTURE_5H_MS},
                "weekly": {"usedPercent": 50, "resetsAt": self.FUTURE_7D_MS},
            },
            inactive=[
                {
                    "accountId": "raw-codex-inactive-2",
                    "rateLimits": {
                        "status": "ok",
                        "session": {"usedPercent": 100, "resetsAt": self.FUTURE_5H_MS},
                        "weekly": {"usedPercent": 60, "resetsAt": self.FUTURE_7D_MS},
                    },
                },
                {
                    "accountId": "codex-system-default",
                    "rateLimits": {"status": "error"},
                },
            ],
        )
        snap = self._gateway_snap(
            "[]",
            lambda *a: (0, payload, None),
            config_extra={"orca_oauth_accounts_argv": self.ORCA_ARGV},
        )
        self.assertTrue(snap["capacity_fresh"])
        self.assertEqual(len(snap["accounts"]), 2)
        self.assertTrue(all(r["state"] == "exhausted" for r in snap["accounts"]))

        h1 = readings._normalize_account_handle("orca_oauth/raw-codex-active-1")
        h2 = readings._normalize_account_handle("orca_oauth/raw-codex-inactive-2")
        paid_acct = "acct-p1"
        accounts = list(snap["accounts"]) + [{
            "lane": "openai", "account": paid_acct, "family": "openai", "group": "openai-synth",
            "paid": True, "state": "enough", "windows": {"balance": 25},
            "cooldown_until": None, "reset_at": None,
        }]
        rating = make_rating(
            "impl-codex", task_type="implement", agent="codex", family="openai",
            group="openai-synth", model="gpt-5.4", effort="high", priority=0, source="owner line",
        )
        rating["launch_model"] = "gw-sub/prov-a/gpt-5.4"
        paid_lane = make_lane("openai-paid-local", agent="codex", account_lane="openai", priority=1, key="key-gw")
        paid_lane["launch_model"] = "gw-paid/prov-a/gpt-5.4-high"
        lanes = [
            make_lane("codex-oauth-local", agent="codex", account_lane="codex", placement="local", priority=0, key="oauth"),
            paid_lane,
        ]
        now_iso = self.NOW.isoformat().replace("+00:00", "Z")
        cfg, route_snap = build_env(
            [rating],
            lanes,
            accounts,
            groups={"openai-synth": ["openai"]},
            group_members={"openai-synth": [h1, h2]},
            paid_accounts={"openai-synth": [paid_acct]},
            account_windows={
                "subscription": {"required": ["5h", "7d"], "optional": []},
                "paid": {"required": ["balance"], "optional": []},
            },
            key_allow=[{"key": "key-gw", "account": paid_acct, "model": "gpt-5.4", "allowed": True}],
            taken_at=now_iso,
        )
        node = dict(make_node(task_type="implement", stage="work", risk="normal"), owned_files=["src/app.py"], est_lines=40)
        res = route.route(node, cfg, route_snap, now_iso)
        self.assertEqual(res["lane_id"], "openai-paid-local", res)
        self.assertEqual(res["account"], paid_acct, res)
        self.assertIs(res["paid"], True, res)

    def test_probe_failure_preserves_existing_freshness_and_skips_when_primary_failed(self):
        grok_quota = json.dumps([{
            "provider": "grok", "user": "acct-g1", "readAt": "2026-12-09T17:47:00Z",
            "kind": "subscription",
            "windows": [{"name": "7 days", "remaining": 80, "resetsAt": "2026-12-16T17:00:00Z"}],
        }])
        for fail_res in ((None, "", "timeout"), (1, "", None), (0, "{not-json", None), (0, self._envelope(ok=False), None)):
            with self.subTest(fail=fail_res[0]):
                snap = self._gateway_snap(
                    grok_quota,
                    lambda *a, r=fail_res: r,
                    config_extra={"orca_oauth_accounts_argv": self.ORCA_ARGV},
                )
                self.assertTrue(snap["capacity_fresh"])
                self.assertEqual(len(snap["accounts"]), 1)
                self.assertEqual((snap["accounts"][0]["lane"], snap["accounts"][0]["state"]), ("grok", "enough"))

        # Primary source failed -> probe must NOT be invoked.
        calls = []
        snap_fail = self._gateway_snap(
            "[]",
            lambda *a: (calls.append(a) or (0, self._envelope(), None)),
            config_extra={"orca_oauth_accounts_argv": self.ORCA_ARGV},
            quota_rc=1,
        )
        self.assertEqual(calls, [])
        self.assertFalse(snap_fail["capacity_fresh"])

    def test_capacity_script_path_merges_without_duplicates_and_plumbs_config_dir(self):
        self._write_config({"orca_oauth_accounts_argv": self.ORCA_ARGV})
        active_handle = readings._normalize_account_handle("orca_oauth/raw-codex-active-1")
        summary = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:00Z）\n"
            "通道       账户      关键窗口剩余                     状态   重置/恢复      来源\n"
            f"codex    {active_handle}  5 hours 50% · 7 days 50%         可用   12-09T21:00Z  实测/remote\n"
        )
        base_runner = ps_runner()

        def cap_runner(argv, timeout=None, env=None):
            if argv and argv[0] == "bash":
                return 0, summary
            return base_runner(argv, timeout, env)

        cleaned = dict(os.environ)
        cleaned.pop("WORKRO_CONFIG_DIR", None)
        with patch.dict(os.environ, cleaned, clear=True):
            snap = readings.snapshot(
                limits_path=self.limits_path,
                readings_map_path=self.map_path,
                capacity_script=str(self.cap_script),
                now=self.NOW,
                run_cmd=cap_runner,
                config_dir=self.cfg_dir,
                orca_oauth_runner=lambda *a: (0, self._envelope(), None),
            )
        self.assertTrue(snap["capacity_fresh"])
        # Active handle already present from summary -> skipped; inactive account appended.
        codex_accounts = [r["account"] for r in snap["accounts"] if r["lane"] == "codex"]
        self.assertEqual(len(codex_accounts), len(set(codex_accounts)))
        self.assertEqual(len(codex_accounts), 2)
        oauth_rows = [r for r in snap["accounts"] if r.get("account_source") == "orca_oauth"]
        self.assertEqual(len(oauth_rows), 1)
        self.assertEqual(oauth_rows[0]["state"], "exhausted")


if __name__ == "__main__":
    unittest.main()
