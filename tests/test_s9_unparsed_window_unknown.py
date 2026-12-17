"""Issue 317 step 1: a capacity row with an unparsable own window reads as unknown.

Synthetic summaries only, driven through readings.parse_capacity_summary with the
checked-in example readings map.
"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

from tests._helpers_readings_boundary import EXAMPLE_MAP_PATH, _fixture_text, readings_map
from workro import readings

NOW = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
HEADER = (
    "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
    "通道       账户      关键窗口剩余                                   状态     重置/恢复             来源\n"
)
AGY_BASE = "Gemini Models/5h 80% · Gemini Models/weekly 70%"
AGY_REPORT = "够用的组：Gemini Models（Gemini Models 确认够用）"


def _example_map():
    data = json.loads(EXAMPLE_MAP_PATH.read_text(encoding="utf-8"))
    return readings_map(data["lanes"], providers=data["providers"])


def _rows(lane, detail, status="可用", text=None, now=NOW):
    if text is None:
        text = HEADER + "%-8s acct-x    %s    %s     -                 实测/remote\n" % (lane, detail, status)
    return readings.parse_capacity_summary(text, now=now, freshness_s=600, readings_map=_example_map())


def _row(lane, detail, status="可用"):
    rows = _rows(lane, detail, status)
    if lane == "agy":
        rows = [row for row in rows if row["group"] == "Gemini Models"]
    assert len(rows) == 1, rows
    return rows[0]


class TestUnparsedOwnWindowUnknown(unittest.TestCase):
    def assertUnknown(self, lane, detail):
        row = _row(lane, detail)
        self.assertEqual(row["state"], "unknown", detail)
        self.assertEqual(row.get("capacity_unavailable"), "unknown", detail)

    def assertEnough(self, lane, detail):
        row = _row(lane, detail)
        self.assertEqual(row["state"], "enough", detail)
        self.assertNotIn("capacity_unavailable", row, detail)

    def test_case1_grok_nan_5h_is_unknown(self):
        self.assertUnknown("grok", "7 days 80% · 5 hours NaN%")

    def test_case2_codex_repeated_nan_5h_is_unknown(self):
        self.assertUnknown("codex", "5 hours 80% · 7 days 60% · 5 hours NaN%")

    def test_case3_codex_30d_not_a_percent_is_unknown(self):
        for tail in ("30 days N/A", "30d unknown"):
            with self.subTest(tail=tail):
                self.assertUnknown("codex", "5 hours 80% · 7 days 60% · " + tail)

    def test_case4_codex_total_not_a_window_stays_enough(self):
        self.assertEnough("codex", "5 hours 80% · 7 days 60% · Total N/A")

    def test_case5_grok_valueless_5h_forms_are_unknown(self):
        for tail in ("5 hours not available", "5 hours", "5 hours - used", "5 hours: N/A"):
            with self.subTest(tail=tail):
                self.assertUnknown("grok", "7 days 80% · " + tail)

    def test_case6_agy_bare_standard_window_without_value_is_unknown(self):
        self.assertEnough("agy", "%s · %s" % (AGY_BASE, AGY_REPORT))
        for tail in ("30 days -", "5 hours -"):
            with self.subTest(tail=tail):
                self.assertUnknown("agy", "%s · %s · %s" % (AGY_BASE, tail, AGY_REPORT))

    def test_case6b_agy_own_group_valueless_window_is_unknown(self):
        for seg in ("Gemini Models/5h", "Gemini Models/weekly NaN%"):
            with self.subTest(seg=seg):
                self.assertUnknown("agy", "%s · %s · %s" % (AGY_BASE, seg, AGY_REPORT))

    def test_case7_agy_other_group_valueless_window_does_not_count(self):
        detail = "%s · Claude and GPT models/5h · %s" % (AGY_BASE, AGY_REPORT)
        rows = _rows("agy", detail)
        self.assertEqual([row["group"] for row in rows], ["Gemini Models"])
        self.assertEnough("agy", detail)

    def test_case8_existing_fixtures_match_base(self):
        edge = _rows(
            None, None,
            text=_fixture_text("capacity_summary_edge_cases.txt"),
            now=datetime(2026, 12, 30, 23, 56, 0, tzinfo=timezone.utc),
        )
        agy2 = {row["group"]: row for row in edge if row["account"] == "acct-agy2"}
        self.assertEqual(
            {g: (r["state"], r.get("capacity_unavailable")) for g, r in agy2.items()},
            {"Gemini Models": ("enough", None), "Claude and GPT models": ("unknown", "unknown")},
        )
        normal = _rows(None, None, text=_fixture_text("capacity_summary_normal.txt"))
        cursor = [row for row in normal if row["account"] == "acct-a"]
        self.assertEqual(len(cursor), 1)
        self.assertEqual((cursor[0]["state"], cursor[0].get("capacity_unavailable")), ("enough", None))

    def test_case9_controls_stay_enough(self):
        for lane, detail in (
            ("codex", "5 hours 80% · 7 days 60%"),
            ("grok", "7 days 80% · 5 hours 70%"),
            ("claude", "weekly 42% · 5 hours 50%"),
        ):
            with self.subTest(lane=lane):
                self.assertEnough(lane, detail)

    def test_case10_probe_supplied_7d_counts_as_parsed(self):
        detail = "5 hours 70% · weekly -"
        text = HEADER + "claude   acct-x    %s    可用     -                 实测/claude\n" % detail
        accounts, _gen, fresh = readings._parse_capacity_summary_with_meta(
            text, now=NOW, freshness_s=600, readings_map=_example_map(), claude_7d_probe=lambda: 77,
        )
        self.assertTrue(fresh)
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]["state"], "enough")
        self.assertEqual(accounts[0]["windows"], {"5h": 70, "7d": 77})
        self.assertNotIn("capacity_unavailable", accounts[0])
        # Without the probe the same row stays unknown.
        self.assertEqual(_row("claude", detail)["state"], "unknown")


if __name__ == "__main__":
    unittest.main()
