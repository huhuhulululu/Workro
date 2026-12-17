"""Issue 317 step 1: a capacity row whose own window value is not a plain percentage reads as unknown.

Grammar (readings._own_windows_parsed, applied once per row after every existing state branch):
G1 split the detail on the middle dot, strip, skip the 够用的组 report segment.
G2 a segment is an own window when it starts (any case) with an own label followed by a non letter/digit:
   5h, 5 hours, 5 hour, 7d, 7 days, weekly, 30d, 30 days on every row; on an AGY row also
   <own group>/<window> (window = standard label or a run of letters and digits); any other text after
   <own group>/ makes the row unknown. Other groups, Total and cursor model labels are not own windows.
G3 after the label: optional whitespace, at most one parenthesized qualifier plus whitespace, then the
   whole rest must be digits[.digits]% [used], from 0 to 100 inclusive (decimal string compare).
G4 a probe-supplied 7d counts only for the plain weekly or 7d label without a qualifier.
G5 the result only moves enough or exhausted to unknown (capacity_unavailable unknown); rows never change.

Synthetic summaries only, driven through readings.parse_capacity_summary with the checked-in example
readings map.
"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

from tests._helpers_readings_boundary import EXAMPLE_MAP_PATH, FIXTURES_DIR, _fixture_text, readings_map
from workro import readings

NOW = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
HEADER = (
    "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
    "通道       账户      关键窗口剩余                                   状态     重置/恢复             来源\n"
)
AGY_BASE = "Gemini Models/5h 80% · Gemini Models/weekly 70%"
AGY_REPORT = "够用的组：Gemini Models（Gemini Models 确认够用）"
GROK_BASE = "7 days 80%"
CODEX_BASE = "5 hours 80% · 7 days 60%"
CLAUDE_BASE = "5 hours 50% · weekly 42%"


def _agy(seg):
    return "%s · %s · %s" % (AGY_BASE, seg, AGY_REPORT)


# T1: every reviewer reproducer from rounds 1 and 2. All must read unknown with capacity_unavailable unknown.
REVIEWER_REPRODUCERS = (
    ("grok", "5 hours·7 days 80%"),
    ("grok", GROK_BASE + " · 5 hours (N/A)"),
    ("grok", GROK_BASE + " · 5 hours: (unknown)"),
    ("grok", GROK_BASE + " · 5h-"),
    ("grok", GROK_BASE + " · 5h/N/A"),
    ("codex", CODEX_BASE + " · 30d 100.000000000000001%"),
    ("codex", CODEX_BASE + " · 30 days (N/A)"),
    ("codex", CODEX_BASE + " · 30 days (unknown)"),
    ("codex", CODEX_BASE + " · 30d= N/A"),
    ("codex", CODEX_BASE + " · 30d[N/A]"),
    ("codex", CODEX_BASE + " · 30 days（N/A）"),
    # Base reads this exhausted (5h 0%); the unparsed 30d makes it unknown.
    ("codex", "5 hours 0% · 7 days 60% · 30d N/A"),
    ("agy", _agy("30 days (N/A)")),
    ("agy", _agy("Gemini Models/30 days N/A")),
    ("agy", _agy("Gemini Models/30d N/A")),
    ("agy", _agy("Gemini Models/5h: N/A")),
    ("agy", _agy("Gemini Models/5h-")),
    ("agy", _agy("Gemini Models/5h N/A used")),
    ("agy", _agy("Gemini Models/daily N/A")),
    ("agy", _agy("Gemini Models/daily (N/A)")),
    ("agy", _agy("Gemini Models/daily NaN%")),
    ("agy", _agy("Gemini Models/daily")),
    ("agy", _agy("Gemini Models/ 5h 80%")),
    # Base already unknown; stays unknown.
    ("cursor", "Cursor Models NaN% · Cursor Models 80%"),
)
# Round 1 cases that also read unknown.
ROUND1_UNKNOWN = (
    ("grok", GROK_BASE + " · 5 hours NaN%"),
    ("codex", CODEX_BASE + " · 5 hours NaN%"),
    ("codex", CODEX_BASE + " · 30 days N/A"),
    ("codex", CODEX_BASE + " · 30d unknown"),
    ("grok", GROK_BASE + " · 5 hours not available"),
    ("grok", GROK_BASE + " · 5 hours"),
    ("grok", GROK_BASE + " · 5 hours - used"),
    ("grok", GROK_BASE + " · 5 hours: N/A"),
    ("grok", GROK_BASE + " · 5 hours: 70%"),
    ("agy", _agy("30 days -")),
    ("agy", _agy("5 hours -")),
    ("agy", _agy("Gemini Models/5h")),
    ("agy", _agy("Gemini Models/weekly NaN%")),
    ("claude", "5 hours 70% · weekly -"),
    ("claude", CLAUDE_BASE + " · weekly (Fable) N/A"),
    ("claude", CLAUDE_BASE + " · weekly (Fable): 100%"),
)
# Values placed right after an own label; none is a plain 0-100 percentage.
BAD_VALUES = (
    " (N/A)", ": (unknown)", " (unknown)", " (80)", " (Fable)", " N/A", ": N/A", " N/A used", " n/a",
    " NaN%", " nan", " NaN% 80%", " unknown", " -", " —", " - used", "", ": ", " not available",
    " -5%", " 101%", " 250%", " 80", " 0.5", " 80 %", " /", " 80%/100%", " inf%", " +50%", " 1e2%",
    ": 80%", "-80%", "=80%", "/80%", "[80%]", "（80%）", " 100.01%", " 100.000000000000001%", " ８０%",
    " (Fable) (Sonnet) 80%", " (Fable)80%", " 80% left", " 80% used!", " 80%%",
)
# (lane, control text that reads enough alone, template appending an own window, own labels).
BAD_TEMPLATES = (
    ("codex", CODEX_BASE, CODEX_BASE + " · {label}{value}", ("5 hours", "7 days", "30 days", "30d", "5H", "7D", "5 hour")),
    ("grok", GROK_BASE, GROK_BASE + " · {label}{value}", ("5 hours", "7 days", "weekly", "5h")),
    ("claude", CLAUDE_BASE, CLAUDE_BASE + " · {label}{value}", ("weekly", "WEEKLY", "5 hours", "7d", "30 Days")),
    ("agy", _agy("Gemini Models/30d 50%"), _agy("Gemini Models/{label}{value}"),
     ("5h", "weekly", "30 days", "30d", "5 Hours", "daily")),
    ("agy", _agy("30d 50%"), _agy("{label}{value}"), ("30 days", "5h", "7 Days")),
)
# T2: (lane, detail, base state kept).
PARSED_ROWS = (
    ("claude", CLAUDE_BASE + " · weekly (Fable) 100%", "enough"),
    ("claude", "5 hours 50% · weekly (all models) 33%", "enough"),
    ("claude", CLAUDE_BASE + " · weekly (Sonnet) 0%", "exhausted"),
    ("claude", CLAUDE_BASE + " · Weekly (Fable) 0.5%", "enough"),
    ("claude", CLAUDE_BASE + " · weekly （Fable） 100%", "enough"),
    ("codex", "5 hours 80% used · 7 days 60%", "enough"),
    ("codex", "5 hours 100% · 7 days 60%", "enough"),
    ("codex", "5 hours 0% · 7 days 60%", "exhausted"),
    ("codex", CODEX_BASE + " · 30 days 100%", "enough"),
    ("codex", CODEX_BASE + " · 30d 100.000%", "enough"),
    ("codex", "5 Hours 80% · 7 Days 60% · 30D 0%", "enough"),
    ("codex", CODEX_BASE + " · Total N/A", "enough"),
    ("grok", GROK_BASE + " · 5 hours 70%", "enough"),
    ("cursor", "Cursor Models 80% · Total N/A", "enough"),
    ("agy", _agy("Gemini Models/weekly (Fable) 100%"), "enough"),
    ("agy", _agy("Gemini Models/30 days 55%"), "enough"),
    ("agy", _agy("Gemini Models/daily 55%"), "enough"),
    ("agy", "%s · %s" % (AGY_BASE, AGY_REPORT), "enough"),
    # Another group's window, however malformed, is not an own window of the Gemini Models row.
    ("agy", _agy("Claude and GPT models/ 30 days -"), "enough"),
    ("agy", _agy("Claude and GPT models/5h"), "enough"),
    ("agy", _agy("Claude and GPT models/30 days N/A"), "enough"),
)
FIXTURE_NOW = {
    "capacity_summary_normal.txt": datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc),
    "capacity_summary_edge_cases.txt": datetime(2026, 12, 30, 23, 56, 0, tzinfo=timezone.utc),
    "capacity_summary_malformed.txt": datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc),
    "capacity_summary_stale.txt": datetime(2026, 12, 9, 17, 31, 0, tzinfo=timezone.utc),
    "claude_usage_mixed.txt": NOW,
    "claude_usage_subbucket_only.txt": NOW,
    "claude_usage_total_only.txt": NOW,
}
# Claude rows read with a probe supplying the all-models week (77% left).
PROBE_ROWS = (
    ("claude", "5 hours 70% · weekly -"),
    ("claude", "5 hours 70% · weekly (Fable) 100%"),
    ("claude", "5 hours 70% · weekly (Fable) N/A"),
)

# (lane, account, group, state, capacity_unavailable) per source, recorded by running base 8ab3fb92 on
# every source below; regenerate only by running base, never by hand.
BASE_STATES = {
    'fixture:capacity_summary_edge_cases.txt': [
        ('agy', 'acct-agy2', 'Claude and GPT models', 'unknown', 'unknown'),
        ('agy', 'acct-agy2', 'Gemini Models', 'enough', None),
        ('agy', 'acct-agy3', 'Claude and GPT models', 'exhausted', 'low_headroom'),
        ('agy', 'acct-agy3', 'Gemini Models', 'unknown', 'unknown'),
        ('agy', 'acct-agy4', 'Claude and GPT models', 'unknown', 'unknown'),
        ('agy', 'acct-agy4', 'Gemini Models', 'unknown', 'unknown'),
        ('codex', 'acct-low1', 'group-a', 'exhausted', 'low_headroom'),
    ],
    'fixture+probe:capacity_summary_edge_cases.txt': [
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
    'fixture+probe:capacity_summary_malformed.txt': [
        ('claude', 'acct-m4', 'group-d', 'enough', None),
        ('codex', 'acct-m1', 'group-a', 'unknown', None),
        ('codex', 'acct-m2', 'group-a', 'unknown', None),
        ('grok', 'acct-m3', 'group-b', 'unknown', None),
    ],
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
    'fixture+probe:capacity_summary_normal.txt': [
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
    'fixture:capacity_summary_stale.txt': [
        ('agy', 'acct-st3', 'Gemini Models', 'enough', None),
        ('codex', 'acct-st1', 'group-a', 'enough', None),
        ('grok', 'acct-st2', 'group-b', 'enough', None),
    ],
    'fixture+probe:capacity_summary_stale.txt': [
        ('agy', 'acct-st3', 'Gemini Models', 'enough', None),
        ('codex', 'acct-st1', 'group-a', 'enough', None),
        ('grok', 'acct-st2', 'group-b', 'enough', None),
    ],
    'fixture:claude_usage_mixed.txt': [
        ('claude', 'acct-u1', 'group-d', 'enough', None),
        ('claude', 'acct-u2', 'group-d', 'enough', None),
        ('claude', 'acct-u3', 'group-d', 'enough', None),
    ],
    'fixture+probe:claude_usage_mixed.txt': [
        ('claude', 'acct-u1', 'group-d', 'enough', None),
        ('claude', 'acct-u2', 'group-d', 'enough', None),
        ('claude', 'acct-u3', 'group-d', 'enough', None),
    ],
    'fixture:claude_usage_subbucket_only.txt': [
        ('claude', 'acct-s1', 'group-d', 'unknown', 'unknown'),
        ('claude', 'acct-s2', 'group-d', 'unknown', 'unknown'),
    ],
    'fixture+probe:claude_usage_subbucket_only.txt': [
        ('claude', 'acct-s1', 'group-d', 'enough', None),
        ('claude', 'acct-s2', 'group-d', 'enough', None),
    ],
    'fixture:claude_usage_total_only.txt': [
        ('claude', 'acct-t1', 'group-d', 'enough', None),
        ('claude', 'acct-t2', 'group-d', 'enough', None),
    ],
    'fixture+probe:claude_usage_total_only.txt': [
        ('claude', 'acct-t1', 'group-d', 'enough', None),
        ('claude', 'acct-t2', 'group-d', 'enough', None),
    ],
    'grok:5 hours·7 days 80%': [
        ('grok', 'acct-x', 'group-b', 'enough', None),
    ],
    'grok:7 days 80% · 5 hours (N/A)': [
        ('grok', 'acct-x', 'group-b', 'enough', None),
    ],
    'grok:7 days 80% · 5 hours: (unknown)': [
        ('grok', 'acct-x', 'group-b', 'enough', None),
    ],
    'grok:7 days 80% · 5h-': [
        ('grok', 'acct-x', 'group-b', 'enough', None),
    ],
    'grok:7 days 80% · 5h/N/A': [
        ('grok', 'acct-x', 'group-b', 'enough', None),
    ],
    'codex:5 hours 80% · 7 days 60% · 30d 100.000000000000001%': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'codex:5 hours 80% · 7 days 60% · 30 days (N/A)': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'codex:5 hours 80% · 7 days 60% · 30 days (unknown)': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'codex:5 hours 80% · 7 days 60% · 30d= N/A': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'codex:5 hours 80% · 7 days 60% · 30d[N/A]': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'codex:5 hours 80% · 7 days 60% · 30 days（N/A）': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'codex:5 hours 0% · 7 days 60% · 30d N/A': [
        ('codex', 'acct-x', 'group-a', 'exhausted', 'low_headroom'),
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
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/5h- · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/5h N/A used · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
        ('agy', 'acct-x', 'Gemini Models/5h N', 'unknown', 'unknown'),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/daily N/A · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/daily (N/A) · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/daily NaN% · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/daily · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/ 5h 80% · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'cursor:Cursor Models NaN% · Cursor Models 80%': [
        ('cursor', 'acct-x', 'group-c', 'unknown', 'unknown'),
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
    'grok:7 days 80% · 5 hours: 70%': [
        ('grok', 'acct-x', 'group-b', 'enough', None),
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
    'claude:5 hours 70% · weekly -': [
        ('claude', 'acct-x', 'group-d', 'unknown', 'unknown'),
    ],
    'claude:5 hours 50% · weekly 42% · weekly (Fable) N/A': [
        ('claude', 'acct-x', 'group-d', 'enough', None),
    ],
    'claude:5 hours 50% · weekly 42% · weekly (Fable): 100%': [
        ('claude', 'acct-x', 'group-d', 'enough', None),
    ],
    'claude:5 hours 50% · weekly 42% · weekly (Fable) 100%': [
        ('claude', 'acct-x', 'group-d', 'enough', None),
    ],
    'claude:5 hours 50% · weekly (all models) 33%': [
        ('claude', 'acct-x', 'group-d', 'enough', None),
    ],
    'claude:5 hours 50% · weekly 42% · weekly (Sonnet) 0%': [
        ('claude', 'acct-x', 'group-d', 'exhausted', 'low_headroom'),
    ],
    'claude:5 hours 50% · weekly 42% · Weekly (Fable) 0.5%': [
        ('claude', 'acct-x', 'group-d', 'enough', None),
    ],
    'claude:5 hours 50% · weekly 42% · weekly （Fable） 100%': [
        ('claude', 'acct-x', 'group-d', 'enough', None),
    ],
    'codex:5 hours 80% used · 7 days 60%': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'codex:5 hours 100% · 7 days 60%': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'codex:5 hours 0% · 7 days 60%': [
        ('codex', 'acct-x', 'group-a', 'exhausted', 'low_headroom'),
    ],
    'codex:5 hours 80% · 7 days 60% · 30 days 100%': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'codex:5 hours 80% · 7 days 60% · 30d 100.000%': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'codex:5 Hours 80% · 7 Days 60% · 30D 0%': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'codex:5 hours 80% · 7 days 60% · Total N/A': [
        ('codex', 'acct-x', 'group-a', 'enough', None),
    ],
    'grok:7 days 80% · 5 hours 70%': [
        ('grok', 'acct-x', 'group-b', 'enough', None),
    ],
    'cursor:Cursor Models 80% · Total N/A': [
        ('cursor', 'acct-x', 'group-c', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/weekly (Fable) 100% · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/30 days 55% · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Gemini Models/daily 55% · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Claude and GPT models/ 30 days - · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Claude and GPT models', 'unknown', 'unknown'),
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Claude and GPT models/5h · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'agy:Gemini Models/5h 80% · Gemini Models/weekly 70% · Claude and GPT models/30 days N/A · 够用的组：Gemini Models（Gemini Models 确认够用）': [
        ('agy', 'acct-x', 'Gemini Models', 'enough', None),
    ],
    'probe:claude:5 hours 70% · weekly -': [
        ('claude', 'acct-x', 'group-d', 'enough', None),
    ],
    'probe:claude:5 hours 70% · weekly (Fable) 100%': [
        ('claude', 'acct-x', 'group-d', 'enough', None),
    ],
    'probe:claude:5 hours 70% · weekly (Fable) N/A': [
        ('claude', 'acct-x', 'group-d', 'enough', None),
    ],
}

# T4: full rows recorded from base 8ab3fb92.
BASE_EXACT = {'edge:acct-agy2': [{'account': 'acct-agy2',
                     'cooldown_until': None,
                     'family': 'google',
                     'group': 'Gemini Models',
                     'lane': 'agy',
                     'paid': False,
                     'reset_at': None,
                     'state': 'enough',
                     'windows': {'5h': 80, '7d': 60}},
                    {'account': 'acct-agy2',
                     'capacity_unavailable': 'unknown',
                     'cooldown_until': None,
                     'family': 'anthropic',
                     'group': 'Claude and GPT models',
                     'lane': 'agy',
                     'paid': False,
                     'reset_at': None,
                     'state': 'unknown',
                     'windows': {'5h': None, '7d': None}}],
 'normal:acct-a': [{'account': 'acct-a',
                    'cooldown_until': None,
                    'family': 'cursor',
                    'group': 'group-c',
                    'lane': 'cursor',
                    'paid': False,
                    'reset_at': '2026-12-13T05:11:00Z',
                    'state': 'enough',
                    'windows': {'5h': None, '7d': None, 'cursor_models': 20}}],
 'probe:claude weekly -': [{'account': 'acct-x',
                            'cooldown_until': None,
                            'family': 'anthropic',
                            'group': 'group-d',
                            'lane': 'claude',
                            'paid': False,
                            'reset_at': None,
                            'state': 'enough',
                            'windows': {'5h': 70, '7d': 77}}]}


def _example_map():
    data = json.loads(EXAMPLE_MAP_PATH.read_text(encoding="utf-8"))
    return readings_map(data["lanes"], providers=data["providers"])


def _row_text(lane, detail, status="可用"):
    return HEADER + "%-8s acct-x    %s    %s     -                 实测/remote\n" % (lane, detail, status)


def _parse(text, now=NOW):
    return readings.parse_capacity_summary(text, now=now, freshness_s=600, readings_map=_example_map())


def _parse_probed(text, now=NOW):
    accounts, _gen, _fresh = readings._parse_capacity_summary_with_meta(
        text, now=now, freshness_s=600, readings_map=_example_map(), claude_7d_probe=lambda: 77,
    )
    return accounts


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


def _capacity_fixtures():
    names = sorted(
        path.name for path in FIXTURES_DIR.iterdir()
        if path.name.endswith(".txt") and path.name.startswith(("capacity_summary_", "claude_usage_"))
    )
    assert set(names) == set(FIXTURE_NOW), names
    return names


def _sources():
    """Every monotonicity source: each capacity fixture (with and without probe) and every row text."""
    out = {}
    for name in _capacity_fixtures():
        text, now = _fixture_text(name), FIXTURE_NOW[name]
        out["fixture:" + name] = _summary(_parse(text, now=now))
        out["fixture+probe:" + name] = _summary(_parse_probed(text, now=now))
    for lane, detail in REVIEWER_REPRODUCERS + ROUND1_UNKNOWN + tuple(r[:2] for r in PARSED_ROWS):
        out["%s:%s" % (lane, detail)] = _summary(_rows(lane, detail))
    for lane, detail in PROBE_ROWS:
        out["probe:%s:%s" % (lane, detail)] = _summary(_parse_probed(_row_text(lane, detail)))
    return out


def _exact_sources():
    edge = _parse(_fixture_text("capacity_summary_edge_cases.txt"), now=FIXTURE_NOW["capacity_summary_edge_cases.txt"])
    normal = _parse(_fixture_text("capacity_summary_normal.txt"))
    probed = _parse_probed(_row_text("claude", "5 hours 70% · weekly -"))
    return {
        "edge:acct-agy2": [row for row in edge if row["account"] == "acct-agy2"],
        "normal:acct-a": [row for row in normal if row["account"] == "acct-a"],
        "probe:claude weekly -": probed,
    }


def _bad_table():
    for lane, _control, template, labels in BAD_TEMPLATES:
        for label in labels:
            for value in BAD_VALUES:
                yield lane, template.format(label=label, value=value)


class TestUnparsedOwnWindowUnknown(unittest.TestCase):
    def assertUnknown(self, lane, detail):
        row = _row(lane, detail)
        self.assertEqual(row["state"], "unknown", (lane, detail))
        self.assertEqual(row.get("capacity_unavailable"), "unknown", (lane, detail))

    def test_t1_reviewer_reproducers_are_unknown(self):
        for lane, detail in REVIEWER_REPRODUCERS + ROUND1_UNKNOWN:
            with self.subTest(lane=lane, detail=detail):
                self.assertUnknown(lane, detail)

    def test_t1_codex_zero_window_with_unparsed_30d_is_unknown_not_exhausted(self):
        detail = "5 hours 0% · 7 days 60% · 30d N/A"
        self.assertEqual(BASE_STATES["codex:" + detail][0][3], "exhausted")
        self.assertUnknown("codex", detail)

    def test_t1_grammar_table_non_percent_values_make_row_unknown(self):
        self.assertGreaterEqual(len(BAD_VALUES), 40)
        lanes = set()
        for lane, detail in _bad_table():
            lanes.add(lane)
            with self.subTest(lane=lane, detail=detail):
                self.assertUnknown(lane, detail)
        self.assertEqual(lanes, {"codex", "grok", "claude", "agy"})

    def test_t2_controls_and_qualifier_forms_keep_base_state(self):
        for lane, control, _template, _labels in BAD_TEMPLATES:
            with self.subTest(lane=lane, control=control):
                row = _row(lane, control)
                self.assertEqual(row["state"], "enough")
                self.assertNotIn("capacity_unavailable", row)
        for lane, detail, state in PARSED_ROWS:
            with self.subTest(lane=lane, detail=detail):
                self.assertEqual(_row(lane, detail)["state"], state)
                self.assertEqual(_summary(_rows(lane, detail)), BASE_STATES["%s:%s" % (lane, detail)])

    def test_t2_other_group_rows_keep_base_row_set(self):
        detail = _agy("Claude and GPT models/ 30 days -")
        got = _summary(_rows("agy", detail))
        self.assertEqual(got, BASE_STATES["agy:" + detail])
        self.assertIn(("agy", "acct-x", "Gemini Models", "enough", None), got)

    def test_g5_agy_na_value_keeps_base_extra_group_row(self):
        detail = _agy("Gemini Models/5h N/A used")
        # Base emits an extra group row for this text; it is kept on purpose.
        self.assertEqual([row["group"] for row in _rows("agy", detail)], ["Gemini Models", "Gemini Models/5h N"])
        self.assertUnknown("agy", detail)

    def test_g4_probe_counts_only_for_plain_weekly(self):
        rows = _parse_probed(_row_text("claude", "5 hours 70% · weekly -"))
        self.assertEqual((rows[0]["state"], rows[0].get("capacity_unavailable")), ("enough", None))
        rows = _parse_probed(_row_text("claude", "5 hours 70% · weekly (Fable) N/A"))
        self.assertEqual((rows[0]["state"], rows[0].get("capacity_unavailable")), ("unknown", "unknown"))
        # Without the probe the plain weekly row stays unknown.
        self.assertEqual(_row("claude", "5 hours 70% · weekly -")["state"], "unknown")

    def test_t3_monotone_against_base(self):
        got = _sources()
        self.assertEqual(set(got), set(BASE_STATES))
        rank = {"unknown": 0, "exhausted": 1, "enough": 1}
        for source, base_rows in BASE_STATES.items():
            new_rows = got[source]
            with self.subTest(source=source):
                self.assertEqual([r[:3] for r in new_rows], [tuple(r[:3]) for r in base_rows])
                for new, old in zip(new_rows, base_rows):
                    if tuple(new) == tuple(old):
                        continue
                    # Only enough or exhausted -> unknown, with capacity_unavailable set to unknown.
                    self.assertGreater(rank[old[3]], rank[new[3]], (new, old))
                    self.assertEqual(new[3:], ("unknown", "unknown"), (new, old))

    def test_t4_named_rows_stay_exactly_base(self):
        got = _exact_sources()
        self.assertEqual(set(got), set(BASE_EXACT))
        for key, rows in got.items():
            with self.subTest(key=key):
                self.assertEqual(json.loads(json.dumps(rows)), BASE_EXACT[key])


if __name__ == "__main__":
    unittest.main()
