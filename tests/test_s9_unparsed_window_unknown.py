"""Issue 317 step 1: a capacity row whose own window value is not a percentage reads as unknown.

Allowlist rule: for each own standard-window label (5h, 5 hours, 7d, 7 days, weekly, 30d, 30 days, any
case) and each window of the row's own AGY group, the token right after the label (and at most one
parenthesized model qualifier and an optional colon) must be a percentage from 0 to 100. Anything else
turns an enough row into unknown. The change never makes a row better than base and never adds or
removes a row.

Synthetic summaries only, driven through readings.parse_capacity_summary with the checked-in example
readings map.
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

# Values placed right after an own label. Each one is not a plain 0-100 percentage in the value position.
BAD_VALUES = (
    " (N/A)", ": (unknown)", " (unknown)", " (80)", " (Fable)", " N/A", ": N/A", " N/A used", " n/a",
    " NaN%", " nan", " NaN% 80%", " unknown", " -", " —", " - used", "", ": ", " not available",
    " -5%", " 101%", " 250%", " 80", " 0.5", " 80 %", " /", " 80%/100%", " inf%", " +50%", " 1e2%",
)
# Own labels per lane, appended after windows that alone would read enough.
BAD_TEMPLATES = (
    ("codex", "5 hours 80% · 7 days 60% · {label}{value}", ("5 hours", "7 days", "30 days", "30d", "5H", "7D")),
    ("grok", "7 days 80% · 5 hours 70% · {label}{value}", ("5 hours", "7 days", "weekly", "5h")),
    ("claude", "5 hours 50% · weekly 42% · {label}{value}", ("weekly", "WEEKLY", "5 hours", "7d", "30 Days")),
    ("agy", AGY_BASE + " · Gemini Models/{label}{value} · " + AGY_REPORT, ("5h", "weekly", "30 days", "30d", "5 Hours")),
    ("agy", AGY_BASE + " · {label}{value} · " + AGY_REPORT, ("30 days", "5h", "7 Days")),
)
# Every reviewer reproducer from round 1, verbatim.
REVIEWER_REPRODUCERS = (
    ("grok", "7 days 80% · 5 hours (N/A)"),
    ("grok", "7 days 80% · 5 hours: (unknown)"),
    ("codex", "5 hours 80% · 7 days 60% · 30 days (N/A)"),
    ("codex", "5 hours 80% · 7 days 60% · 30 days (unknown)"),
    ("agy", AGY_BASE + " · 30 days (N/A) · " + AGY_REPORT),
    ("agy", AGY_BASE + " · Gemini Models/30 days N/A · " + AGY_REPORT),
    ("agy", AGY_BASE + " · Gemini Models/30d N/A · " + AGY_REPORT),
    ("agy", AGY_BASE + " · Gemini Models/5h: N/A · " + AGY_REPORT),
    ("agy", AGY_BASE + " · Gemini Models/5h N/A used · " + AGY_REPORT),
)
# Qualifier forms and plain percentages that stay parsed.
PARSED_ROWS = (
    ("claude", "5 hours 50% · weekly 42% · weekly (Fable) 100%"),
    ("claude", "5 hours 50% · weekly (all models) 33%"),
    ("claude", "5 hours 50% · weekly 42% · weekly (Fable): 100%"),
    ("claude", "5 hours 50% · weekly 42% · Weekly (Fable) 0.5%"),
    ("codex", "5 hours 80% · 7 days 60% · 30 days 100%"),
    ("codex", "5 Hours 80% · 7 Days 60% · 30D 0%"),
    ("grok", "7 days 80% · 5 hours: 70%"),
    ("agy", AGY_BASE + " · Gemini Models/weekly (Fable) 100% · " + AGY_REPORT),
    ("agy", AGY_BASE + " · Gemini Models/30 days 55% · " + AGY_REPORT),
)
# Row texts of the round 1 cases.
ROUND1_ROWS = (
    ("grok", "7 days 80% · 5 hours NaN%"),
    ("codex", "5 hours 80% · 7 days 60% · 5 hours NaN%"),
    ("codex", "5 hours 80% · 7 days 60% · 30 days N/A"),
    ("codex", "5 hours 80% · 7 days 60% · 30d unknown"),
    ("codex", "5 hours 80% · 7 days 60% · Total N/A"),
    ("grok", "7 days 80% · 5 hours not available"),
    ("grok", "7 days 80% · 5 hours"),
    ("grok", "7 days 80% · 5 hours - used"),
    ("grok", "7 days 80% · 5 hours: N/A"),
    ("agy", AGY_BASE + " · " + AGY_REPORT),
    ("agy", AGY_BASE + " · 30 days - · " + AGY_REPORT),
    ("agy", AGY_BASE + " · 5 hours - · " + AGY_REPORT),
    ("agy", AGY_BASE + " · Gemini Models/5h · " + AGY_REPORT),
    ("agy", AGY_BASE + " · Gemini Models/weekly NaN% · " + AGY_REPORT),
    ("agy", AGY_BASE + " · Claude and GPT models/5h · " + AGY_REPORT),
    ("codex", "5 hours 80% · 7 days 60%"),
    ("grok", "7 days 80% · 5 hours 70%"),
    ("claude", "weekly 42% · 5 hours 50%"),
    ("claude", "5 hours 70% · weekly -"),
    ("cursor", "Cursor Models NaN% · Cursor Models 80%"),
)
FIXTURES = (
    ("capacity_summary_normal.txt", datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)),
    ("capacity_summary_edge_cases.txt", datetime(2026, 12, 30, 23, 56, 0, tzinfo=timezone.utc)),
    ("capacity_summary_malformed.txt", datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)),
    ("capacity_summary_stale.txt", datetime(2026, 12, 9, 17, 31, 0, tzinfo=timezone.utc)),
)

# (state, capacity_unavailable) per (lane, account, group), recorded by running base 8ab3fb92 on every
# source below; regenerate only by running base, never by hand.
BASE_STATES = {
    'fixture:capacity_summary_normal.txt': [
        ('agy', 'acct-p', 'Claude and GPT models', 'exhausted', 'low_headroom'),
        ('agy', 'acct-p', 'Gemini Models', 'enough', None),
        ('anthropic', 'acct-h', 'group-d', 'enough', None),
        ('claude', 'acct-q', 'group-d', 'unknown', 'unknown'),
        ('codex', 'acct-c', 'group-a', 'enough', None),
        ('codex', 'acct-d', 'group-a', 'exhausted', 'paused'),
        ('codex', 'acct-e', 'group-a', 'enough', None),
        ('codex', 'acct-f', 'group-a', 'enough', None),
        ('codex', 'acct-g', 'group-a', 'exhausted', 'paused'),
        ('cursor', 'acct-a', 'group-c', 'enough', None),
        ('gemini', 'acct-k', 'group-e', 'enough', None),
        ('gemini', 'acct-l', 'group-e', 'enough', None),
        ('gemini', 'acct-m', 'group-e', 'enough', None),
        ('grok', 'acct-b', 'group-b', 'exhausted', 'paused'),
        ('openai', 'acct-i', 'group-a', 'exhausted', 'paused'),
        ('openai', 'acct-j', 'group-a', 'enough', None),
        ('provider-a', 'acct-n', 'group-a', 'enough', None),
    ],
    'fixture:capacity_summary_edge_cases.txt': [
        ('agy', 'acct-agy2', 'Claude and GPT models', 'unknown', 'unknown'),
        ('agy', 'acct-agy2', 'Gemini Models', 'enough', None),
        ('agy', 'acct-agy3', 'Claude and GPT models', 'exhausted', 'low_headroom'),
        ('agy', 'acct-agy3', 'Gemini Models', 'unknown', 'unknown'),
        ('agy', 'acct-agy4', 'Claude and GPT models', 'unknown', 'unknown'),
        ('agy', 'acct-agy4', 'Gemini Models', 'unknown', 'unknown'),
        ('codex', 'acct-low1', 'group-a', 'exhausted', 'low_headroom'),
    ],
    'fixture:capacity_summary_malformed.txt': [
        ('claude', 'acct-m4', 'group-d', 'enough', None),
        ('codex', 'acct-m1', 'group-a', 'unknown', None),
        ('codex', 'acct-m2', 'group-a', 'unknown', None),
        ('grok', 'acct-m3', 'group-b', 'unknown', None),
    ],
    'fixture:capacity_summary_stale.txt': [
        ('agy', 'acct-st3', 'Gemini Models', 'enough', None),
        ('codex', 'acct-st1', 'group-a', 'enough', None),
        ('grok', 'acct-st2', 'group-b', 'enough', None),
    ],
    'grok:7 days 80% · 5 hours (N/A)': [
        ('grok', 'acct-x', 'group-b', 'enough', None),
    ],
    'grok:7 days 80% · 5 hours: (unknown)': [
        ('grok', 'acct-x', 'group-b', 'enough', None),
    ],
    'codex:5 hours 80% · 7 days 60% · 30 days (N/A)': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'codex:5 hours 80% · 7 days 60% · 30 days (unknown)': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · 30 days (N/A) · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/30 days N/A · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/30d N/A · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/5h: N/A · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/5h N/A used · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
        ('agy', 'acct-x', 'Gemini Models/5h N', 'unknown', 'unknown'),
    ],
    'claude:5 hours 50% · weekly 42% · weekly (Fable) 100%': [
        ('claude', 'acct-x', 'group-d', 'enough', None),
    ],
    'claude:5 hours 50% · weekly (all models) 33%': [
        ('claude', 'acct-x', 'group-d', 'enough', None),
    ],
    'claude:5 hours 50% · weekly 42% · weekly (Fable): 100%': [
        ('claude', 'acct-x', 'group-d', 'enough', None),
    ],
    'claude:5 hours 50% · weekly 42% · Weekly (Fable) 0.5%': [
        ('claude', 'acct-x', 'group-d', 'enough', None),
    ],
    'codex:5 hours 80% · 7 days 60% · 30 days 100%': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'codex:5 Hours 80% · 7 Days 60% · 30D 0%': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'grok:7 days 80% · 5 hours: 70%': [
        ('grok', 'acct-x', 'group-b', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/weekly (Fable) 100% · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/30 days 55% · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'grok:7 days 80% · 5 hours NaN%': [
        ('grok', 'acct-x', 'group-b', 'enough', None),
    ],
    'codex:5 hours 80% · 7 days 60% · 5 hours NaN%': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'codex:5 hours 80% · 7 days 60% · 30 days N/A': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'codex:5 hours 80% · 7 days 60% · 30d unknown': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'codex:5 hours 80% · 7 days 60% · Total N/A': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'grok:7 days 80% · 5 hours not available': [
        ('grok', 'acct-x', 'group-b', 'enough', None),
    ],
    'grok:7 days 80% · 5 hours': [
        ('grok', 'acct-x', 'group-b', 'enough', None),
    ],
    'grok:7 days 80% · 5 hours - used': [
        ('grok', 'acct-x', 'group-b', 'enough', None),
    ],
    'grok:7 days 80% · 5 hours: N/A': [
        ('grok', 'acct-x', 'group-b', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · 30 days - · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · 5 hours - · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/5h · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/weekly NaN% · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Claude and GPT models/5h · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'codex:5 hours 80% · 7 days 60%': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'grok:7 days 80% · 5 hours 70%': [
        ('grok', 'acct-x', 'group-b', 'enough', None),
    ],
    'claude:weekly 42% · 5 hours 50%': [
        ('claude', 'acct-x', 'group-d', 'enough', None),
    ],
    'claude:5 hours 70% · weekly -': [
        ('claude', 'acct-x', 'group-d', 'unknown', 'unknown'),
    ],
    'cursor:Cursor Models NaN% · Cursor Models 80%': [
        ('cursor', 'acct-x', 'group-c', 'unknown', 'unknown'),
    ],
}


def _example_map():
    data = json.loads(EXAMPLE_MAP_PATH.read_text(encoding="utf-8"))
    return readings_map(data["lanes"], providers=data["providers"])


def _row_text(lane, detail, status="可用"):
    return HEADER + "%-8s acct-x    %s    %s     -                 实测/remote\n" % (lane, detail, status)


def _parse(text, now=NOW):
    return readings.parse_capacity_summary(text, now=now, freshness_s=600, readings_map=_example_map())


def _rows(lane, detail, status="可用"):
    return _parse(_row_text(lane, detail, status))


def _row(lane, detail, status="可用"):
    rows = _rows(lane, detail, status)
    if lane == "agy":
        rows = [row for row in rows if row["group"] == "Gemini Models"]
    assert len(rows) == 1, rows
    return rows[0]


def _summary(rows):
    return sorted(
        (row["lane"], row["account"], row["group"], row["state"], row.get("capacity_unavailable"))
        for row in rows
    )


def _sources():
    """Every monotonicity source: each capacity fixture and every synthetic row text."""
    out = {}
    for name, now in FIXTURES:
        out["fixture:" + name] = _summary(_parse(_fixture_text(name), now=now))
    for lane, detail in REVIEWER_REPRODUCERS + PARSED_ROWS + ROUND1_ROWS:
        out["%s:%s" % (lane, detail)] = _summary(_rows(lane, detail))
    return out


def _bad_table():
    for lane, template, labels in BAD_TEMPLATES:
        for label in labels:
            for value in BAD_VALUES:
                yield lane, template.format(label=label, value=value)
    for lane, detail in REVIEWER_REPRODUCERS:
        yield lane, detail


class TestUnparsedOwnWindowUnknown(unittest.TestCase):
    def assertUnknown(self, lane, detail):
        row = _row(lane, detail)
        self.assertEqual(row["state"], "unknown", (lane, detail))
        self.assertEqual(row.get("capacity_unavailable"), "unknown", (lane, detail))

    def assertEnough(self, lane, detail):
        row = _row(lane, detail)
        self.assertEqual(row["state"], "enough", (lane, detail))
        self.assertNotIn("capacity_unavailable", row, (lane, detail))

    def test_allowlist_table_non_percent_values_make_row_unknown(self):
        self.assertGreaterEqual(len(BAD_VALUES), 20)
        lanes = set()
        for lane, detail in _bad_table():
            lanes.add(lane)
            with self.subTest(lane=lane, detail=detail):
                self.assertUnknown(lane, detail)
        self.assertEqual(lanes, {"codex", "grok", "claude", "agy"})

    def test_allowlist_table_controls_and_qualifier_forms_stay_parsed(self):
        for lane, template, _labels in BAD_TEMPLATES:
            with self.subTest(lane=lane, template=template):
                self.assertEnough(lane, template.replace(" · {label}{value}", ""))
        for lane, detail in PARSED_ROWS:
            with self.subTest(lane=lane, detail=detail):
                self.assertEnough(lane, detail)

    def test_agy_na_value_is_never_split_into_a_group_name(self):
        detail = AGY_BASE + " · Gemini Models/5h N/A used · " + AGY_REPORT
        # The N/A belongs to Gemini Models' own 5h window, so that row is unknown.
        self.assertUnknown("agy", detail)
        # The row set is base's: the allowlist neither adds nor removes a row.
        self.assertEqual([row["group"] for row in _rows("agy", detail)], ["Gemini Models", "Gemini Models/5h N"])

    def test_monotone_against_base(self):
        got = _sources()
        self.assertEqual(set(got), set(BASE_STATES))
        better = {"unknown": 0, "exhausted": 1, "enough": 1}
        for source, base_rows in BASE_STATES.items():
            new_rows = got[source]
            with self.subTest(source=source):
                self.assertEqual([r[:3] for r in new_rows], [tuple(r[:3]) for r in base_rows])
                for new, old in zip(new_rows, base_rows):
                    if tuple(new) == tuple(old):
                        continue
                    # Only enough or exhausted -> unknown, with capacity_unavailable set to unknown.
                    self.assertGreater(better[old[3]], better[new[3]], (new, old))
                    self.assertEqual(new[3:], ("unknown", "unknown"), (new, old))

    def test_case1_grok_nan_5h_is_unknown(self):
        self.assertUnknown("grok", "7 days 80% · 5 hours NaN%")

    def test_case2_codex_repeated_nan_5h_is_unknown(self):
        self.assertUnknown("codex", "5 hours 80% · 7 days 60% · 5 hours NaN%")

    def test_case3_codex_30d_not_a_percent_is_unknown(self):
        for tail in ("30 days N/A", "30d unknown"):
            with self.subTest(tail=tail):
                self.assertUnknown("codex", "5 hours 80% · 7 days 60% · " + tail)

    def test_case4_total_is_not_a_standard_window(self):
        self.assertEnough("codex", "5 hours 80% · 7 days 60% · Total N/A")
        self.assertEnough("cursor", "Cursor Models 80% · Total N/A")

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

    def test_case7_agy_other_group_window_does_not_count(self):
        for seg in ("Claude and GPT models/5h", "Claude and GPT models/30 days N/A"):
            detail = "%s · %s · %s" % (AGY_BASE, seg, AGY_REPORT)
            with self.subTest(seg=seg):
                self.assertEqual([row["group"] for row in _rows("agy", detail)], ["Gemini Models"])
                self.assertEnough("agy", detail)

    def test_case8_existing_fixtures_match_base(self):
        edge = _parse(
            _fixture_text("capacity_summary_edge_cases.txt"),
            now=datetime(2026, 12, 30, 23, 56, 0, tzinfo=timezone.utc),
        )
        agy2 = {row["group"]: row for row in edge if row["account"] == "acct-agy2"}
        self.assertEqual(
            {g: (r["state"], r.get("capacity_unavailable")) for g, r in agy2.items()},
            {"Gemini Models": ("enough", None), "Claude and GPT models": ("unknown", "unknown")},
        )
        normal = _parse(_fixture_text("capacity_summary_normal.txt"))
        cursor = [row for row in normal if row["account"] == "acct-a"]
        self.assertEqual(len(cursor), 1)
        self.assertEqual((cursor[0]["state"], cursor[0].get("capacity_unavailable")), ("enough", None))

    def test_case9_cursor_leading_nan_stays_unknown(self):
        row = _row("cursor", "Cursor Models NaN% · Cursor Models 80%")
        self.assertEqual((row["state"], row.get("capacity_unavailable")), ("unknown", "unknown"))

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
