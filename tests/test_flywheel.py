"""Tests for scripts/ops/flywheel.py with made-up run folders and a fixed clock."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ops" / "flywheel.py"
_SPEC = importlib.util.spec_from_file_location("flywheel_under_test", SCRIPT)
flywheel = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = flywheel
_SPEC.loader.exec_module(flywheel)

NOW, HOUR, DAY = 1_700_000_000.0, 3600.0, 86400.0
REPO = "acme/demo"
COMMON = "".join(f"Common rule number {i} at the end of every order\n" for i in range(5))


def text(name: str, count: int = 4) -> str:
    return "".join(f"{name} has its very own telling line {i}\n" for i in range(count))


class FlywheelCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.use_state_dir(tmp.name)

    def use_state_dir(self, directory: str) -> None:
        self.root = Path(os.path.realpath(directory))
        self.entry = self.root / "entry"
        self.entry.mkdir()

    def add(self, run, *, goal=None, status="done", reason="", started=NOW - HOUR, ended=None, repo=REPO,
            parent=None, parts=(), rows=(), stop=False, children=None, merges=None, marker=None) -> Path:
        folder = self.entry / run
        (folder / "engine").mkdir(parents=True)
        journal = dict(run=run, repo=repo, status=status, reason=reason, started_at=started)
        if parent:
            journal["parent"] = parent
        if parts:
            journal["parts"] = {f"p{i}": part for i, part in enumerate(parts)}
        if children is not None:
            journal["children"] = children
        if merges is not None:
            journal["merges"] = merges
        (folder / "goal.md").write_text(text(run) if goal is None else goal, encoding="utf-8")
        (folder / "engine" / "ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        if stop:
            (folder / "stop").touch()
        if marker:
            (folder / marker).touch()
        (folder / "journal.json").write_text(json.dumps(journal), encoding="utf-8")
        ended = started + 600 if ended is None else ended
        os.utime(folder / "journal.json", (ended, ended))
        return folder

    def judged(self, prefix, hits, *, start=NOW - 5 * DAY, step=600.0, cause="refused", minutes=30, repo=REPO) -> None:
        """Add one judged order for each entry of hits, oldest first."""
        for i, hit in enumerate(hits):
            begin = start + i * step
            end = begin + 2 * HOUR
            rows, stopped = [{"type": "pr_opened", "node": "n", "timestamp": end - 60}], hit and cause != "refused"
            if hit and not stopped:
                # As the engine writes it: without a node_type.
                rows.insert(0, {"type": "reject", "node": "n", "reason": "review_rework",
                                "timestamp": end - 60 - minutes * 60})
            self.add(f"{prefix}{i:03d}", started=begin, ended=end, rows=rows, repo=repo,
                     status="refused" if stopped else "done", reason=cause if stopped else "")

    def report(self, *args) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = flywheel.main(["--state-dir", str(self.root), *args], now=NOW)
        return code, out.getvalue()

    def assert_orders(self, expected: str, label="recent", repo=REPO) -> None:
        self.assertIn(f"{repo} {label}: {expected}", self.report()[1])


class OrderTests(FlywheelCase):
    def test_rewritten_run_is_one_order_with_a_hand(self) -> None:
        self.add("aaaa1111", goal=text("x"), status="refused", started=NOW - 5 * HOUR)
        self.add("bbbb2222", goal=text("x") + "One more telling line in the second order\n",
                 started=NOW - 2 * HOUR, ended=NOW - HOUR)
        self.assert_orders("orders=1 delivered=1 no_hand=0 unmerged=0 stopped=0 open=0 median_min=240.0")

    def test_replaces_line_joins_texts_that_share_nothing(self) -> None:
        self.add("aaaa1111aaaa1111", status="refused", started=NOW - 5 * DAY)
        self.add("bbbb2222bbbb2222", goal="Replaces: aaaa1111\n" + text("y"))
        self.assert_orders("orders=1 delivered=1 no_hand=0")

    def test_replaces_line_wins_over_the_text(self) -> None:
        self.add("aaaa1111", status="refused", started=NOW - 5 * HOUR)
        self.add("bbbb2222", goal=text("x"), status="refused", started=NOW - 4 * HOUR)
        self.add("cccc3333", goal="Replaces: aaaa1111\n" + text("x"))
        self.assert_orders("orders=2 delivered=1")

    def test_common_rules_do_not_join_orders(self) -> None:
        for i in range(8):
            self.add(f"run{i}", goal=text(f"order {i}") + COMMON, status="refused", started=NOW - (9 - i) * HOUR)
        self.assert_orders("orders=8 delivered=0")

    def test_only_two_orders_share_the_same_rules(self) -> None:
        self.add("first", goal=text("import") + COMMON, status="waiting", stop=True, started=NOW - 3 * HOUR)
        self.add("second", goal=text("export") + COMMON)
        self.assert_orders("orders=2 delivered=1 no_hand=1 unmerged=0 stopped=1 open=0 median_min=10.0")

    def test_short_requests_with_a_work_rules_section_stay_separate(self) -> None:
        rules = ("\nRules for the work:\n- Run each test separately in a temporary directory.\n"
                 "- Keep the examples free of private data.\n")
        self.add("first", goal="Add a filter" + rules, status="refused", started=NOW - 3 * HOUR)
        self.add("second", goal="Fix sorting" + rules)
        self.assert_orders("orders=2 delivered=1 no_hand=1")

    def test_unheaded_test_and_commit_rules_do_not_join_orders(self) -> None:
        footer = ("- Run tests under nice -n 15, one command at a time.\n"
                  "- Commit messages must contain no trailers.\n")
        self.add("first", goal=text("filter", 1) + footer, status="refused", started=NOW - 3 * HOUR)
        self.add("second", goal=text("sort", 1) + footer)
        self.assert_orders("orders=2 delivered=1 no_hand=1")

    def test_shared_requirements_at_the_end_still_count_at_forty_percent(self) -> None:
        shared = text("shared", 2)
        self.add("first", goal=text("old", 3) + shared, status="refused", started=NOW - 3 * HOUR)
        self.add("second", goal=text("new", 3) + shared)
        self.assert_orders("orders=1 delivered=1 no_hand=0")

    def test_ordinary_lines_count_in_six_orders_but_not_seven(self) -> None:
        self.add("first", goal=text("same"), status="refused", started=NOW - 3 * HOUR)
        for i in range(5):
            self.add(f"run{i}", goal=text("same"))
        self.assert_orders("orders=5 delivered=5 no_hand=4")
        self.add("seventh", goal=text("same"))
        self.assert_orders("orders=7 delivered=6 no_hand=6")

    def test_only_a_stopped_run_is_continued_by_text(self) -> None:
        for status, stop, orders in (("running", False, 2), ("waiting", False, 2), ("done", False, 2),
                                     ("done", True, 2), ("waiting", True, 1), ("refused", False, 1)):
            with self.subTest(status=status, stop=stop), tempfile.TemporaryDirectory() as tmp:
                self.use_state_dir(tmp)
                self.add("first", goal=text("x"), status=status, stop=stop, started=NOW - 5 * HOUR)
                self.add("second", goal=text("x"))
                self.assert_orders(f"orders={orders} ")

    def test_text_needs_three_days_and_forty_percent(self) -> None:
        self.add("late1", goal=text("x"), status="refused", started=NOW - 4 * DAY)
        self.add("late2", goal=text("x"))
        shared = text("y").splitlines(True)
        self.add("less1", goal="".join(shared[:1]) + text("p"), status="refused", started=NOW - 3 * HOUR)
        self.add("less2", goal="".join(shared[:1]) + text("q"))
        self.assert_orders("orders=4 ")

    def test_largest_share_wins_then_the_latest(self) -> None:
        half = "".join(text("x").splitlines(True)[:2] + text("z").splitlines(True)[:2])
        self.add("half", goal="Replaces: none-half\n" + half, status="refused", started=NOW - 2 * HOUR)
        for name, hours in (("full1", 5), ("full2", 4)):
            self.add(name, goal=f"Replaces: none-{name}\n" + text("x"), status="refused", started=NOW - hours * HOUR)
        self.add("last", goal=text("x"))
        orders, _ = flywheel.read(self.entry)
        self.assertIn(["full2", "last"], [[r.id for r in c] for c in flywheel.chain(orders)])

    def _split(self, **part) -> None:
        self.add("order", parts=("part1", "part2"), started=NOW - 3 * HOUR)
        self.add("part1", parent="order")
        self.add("part2", parent="order", **part)

    def test_clean_split_order_is_one_order_without_a_hand(self) -> None:
        self._split()
        self.assert_orders("orders=1 delivered=1 no_hand=1")

    def test_split_part_stop_counts_as_hand(self) -> None:
        self._split(stop=True)
        self.assert_orders("orders=1 delivered=1 no_hand=0")

    def test_ledger_rows_that_show_a_hand(self) -> None:
        self._split(rows=[{"type": "worker_release", "status": "operator_override"}])
        self.add("type", rows=[{"type": "operator_stop"}])
        self.add("reason", rows=[{"type": "receipt", "reason": "operator_stopped"}])
        self.add("clean", rows=[{"type": "receipt", "status": "completed"}])
        self.assert_orders("orders=4 delivered=4 no_hand=1")

    def test_open_orders_and_the_days_before(self) -> None:
        self.add("run1", status="running")
        self.add("run2", status="waiting")
        self.add("run3", status="waiting", stop=True)
        self.add("old1", started=NOW - 10 * DAY)
        self.add("old2", started=NOW - 20 * DAY)
        self.assert_orders("orders=3 delivered=0 no_hand=0 unmerged=0 stopped=1 open=2 median_min=-")
        self.assert_orders("orders=1 delivered=1 no_hand=1 unmerged=0 stopped=0 open=0 median_min=10.0", label="prior")


class CauseTests(FlywheelCase):
    def test_half_hits_real_exit_zero(self) -> None:
        self.judged("run", [i % 2 == 0 for i in range(60)])
        code, out = self.report()
        self.assertIn("REAL refused hits=30/60 last12=6 min_per_order=15.0\n"
                      "  run058\n  run056\n  run054\n  run052\n  run050\nREPAIRS", out)
        self.assertEqual(code, 0)

    def test_no_recent_hits_quiet_exit_three(self) -> None:
        self.judged("run", [i < 48 for i in range(60)])
        code, out = self.report()
        self.assertIn("quiet refused hits=48/60 last12=0", out)
        self.assertEqual(code, 3)

    def test_four_hits_quiet(self) -> None:
        self.judged("run", [i in (2, 5, 15, 18) for i in range(20)], minutes=100)
        code, out = self.report()
        self.assertIn("quiet refused hits=4/20 last12=2 min_per_order=20.0", out)
        self.assertEqual(code, 3)

    def test_refused_cost_is_spread_over_all_judged_orders(self) -> None:
        self.judged("run", [i in (5, 15, 50, 53, 56) for i in range(60)], minutes=12)
        code, out = self.report()
        self.assertIn("quiet refused hits=5/60 last12=3 min_per_order=1.0", out)
        self.assertEqual(code, 3)

    def test_stop_reason_needs_every_condition(self) -> None:
        for hits, size, tag in (((2, 7, 50, 53, 56), 60, "quiet"), ((2, 5, 7, 50, 53, 56), 60, "REAL"),
                                ((18, 19), 20, "quiet"), ((1, 15, 16, 17, 18, 19), 20, "quiet"),
                                ((1, 2, 3, 4, 19), 20, "quiet"), ((2, 3, 4, 5, 6, 10), 14, "quiet")):
            with self.subTest(hits=hits), tempfile.TemporaryDirectory() as tmp:
                self.use_state_dir(tmp)
                self.judged("run", [i in hits for i in range(size)], cause="scope")
                code, out = self.report()
                self.assertIn(f"{tag} stop scope hits={len(hits)}/{size}", out)
                self.assertEqual(code, 0 if tag == "REAL" else 3)

    def test_each_repository_has_its_own_sixty_orders(self) -> None:
        self.judged("old", [True] * 20, repo="acme/other", start=NOW - 9 * DAY)
        self.judged("new", [False] * 70)
        code, out = self.report()
        self.assertIn("acme/demo: 60 judged", out)
        self.assertIn("REAL refused hits=20/20", out)
        self.assertEqual(code, 0)

    def test_reasons_are_joined_without_ids_and_numbers(self) -> None:
        self.add("one", status="refused", reason="checks_failed:unit 12 at 0123456789abcdef")
        self.add("two", status="refused", reason="checks_failed:unit 7 at fedcba9876543210")
        self.add("three", status="refused", reason="stop_requested")
        out = self.report()[1]
        self.assertIn("acme/demo: 2 judged", out)
        self.assertIn("quiet stop checks_failed:unit # at # hits=2/2", out)
        self.assertNotIn("stop_requested", out)

    def test_judged_and_parts(self) -> None:
        self.add("verdict", status="waiting", rows=[{"type": "accept", "node_type": "review"}])
        self.add("rework", status="waiting", rows=[{"type": "reject", "reason": "review_rework", "timestamp": NOW}])
        self.add("nothing", status="waiting", rows=[{"type": "submit"}])
        self.add("order", status="waiting", parts=("part",))
        self.add("part", status="refused", reason="scope", parent="order")
        out = self.report()[1]
        self.assertIn("acme/demo: 3 judged", out)
        self.assertIn("quiet refused hits=1/3", out)
        self.assertIn("quiet stop scope hits=1/3", out)

    def test_rework_minutes_run_from_the_first_to_the_end_without_a_pull_request(self) -> None:
        self.add("one", status="refused", started=NOW - 2 * HOUR, ended=NOW - HOUR, rows=[
            {"type": "reject", "reason": "review_rework", "timestamp": NOW - HOUR - 1800},
            {"type": "reject", "reason": "review_rework", "timestamp": NOW - HOUR - 60}])
        self.assertIn("refused hits=1/1 last12=1 min_per_order=30.0", self.report()[1])


class RepairTests(FlywheelCase):
    def repair(self, line, days=5) -> None:
        self.add("repair", goal=line + "\n", repo="acme/engine", started=NOW - days * DAY - HOUR, ended=NOW - days * DAY)

    def assert_repair(self, verdict, code) -> None:
        got, out = self.report()
        self.assertIn(f"\n{verdict}: ", out.split("REPAIRS")[1])
        self.assertEqual(got, code, out)

    def test_keep_uses_the_old_share_of_the_line(self) -> None:
        self.repair("Loop: refused in demo, before 10 of 20")
        self.judged("run", [i in (3, 8, 13, 18) for i in range(20)], start=NOW - 4 * DAY)
        self.assert_repair("keep", 3)

    def test_take_back_above_half_of_the_old_share(self) -> None:
        self.repair("Loop: refused in demo, before 5 of 20")
        self.judged("run", [i in (3, 8, 13) for i in range(20)], start=NOW - 4 * DAY)
        self.assert_repair("take back", 0)

    def test_take_back_does_not_wait_for_the_full_number(self) -> None:
        self.repair("Loop: refused in demo, before 5 of 20")
        self.judged("run", [True] * 3, start=NOW - 4 * DAY)
        self.assert_repair("take back", 0)

    def test_wait_holds_the_exit_code_even_with_a_real_cause(self) -> None:
        self.repair("Loop: refused in demo, before 5 of 20")
        self.judged("other", [True] * 20, repo="acme/other")
        self.judged("run", [False] * 19, start=NOW - 4 * DAY)
        self.assertIn("REAL refused", self.report()[1])
        self.assert_repair("wait", 3)

    def test_too_few_orders_after_fourteen_days(self) -> None:
        self.repair("Loop: refused in demo, before 5 of 20", days=14)
        self.judged("run", [False] * 19, start=NOW - 4 * DAY)
        self.assert_repair("too few orders", 3)

    def test_orders_that_started_before_the_end_do_not_count(self) -> None:
        self.repair("Loop: refused in demo, before 5 of 20")
        self.judged("run", [False] * 20, start=NOW - 5 * DAY - 60, step=1)
        self.assert_repair("wait", 3)

    def test_only_the_next_twenty_orders_count(self) -> None:
        self.repair("Loop: refused in demo, before 5 of 20")
        self.judged("run", [i >= 20 for i in range(26)], start=NOW - 4 * DAY, minutes=1)
        self.assert_repair("keep", 3)

    def test_stop_reason_needs_forty_orders_without_a_hit(self) -> None:
        self.repair("Loop: stop checks_failed:unit 3 in demo, before 9 of 60")
        self.judged("run", [False] * 39, start=NOW - 4 * DAY)
        self.assert_repair("wait", 3)
        self.judged("more", [False], start=NOW - 2 * DAY)
        self.assert_repair("keep", 3)
        self.judged("hit", [True], start=NOW - 4 * DAY + 60, cause="checks_failed:unit 8")
        self.assert_repair("take back", 0)

    def test_undo_ends_the_take_back(self) -> None:
        self.repair("Loop: refused in demo, before 5 of 20")
        self.judged("run", [True] * 3, start=NOW - 4 * DAY)
        self.add("undo-other", goal="Loop: undo refused in other\n", repo="acme/engine")
        self.add("undo-early", goal="Loop: undo refused in demo\n", repo="acme/engine", started=NOW - 9 * DAY)
        self.assert_repair("take back", 0)
        self.add("undo", goal="Loop: undo refused in demo\n", repo="acme/engine")
        self.assert_repair("take back (undone)", 3)

    def test_undo_counts_only_when_done_and_fully_merged(self) -> None:
        pulls = dict(reason="prs_open", children=[{"pr": 8}, {"pr": 9}])
        for name, extra, undone in (
                ("refused", dict(status="refused", reason="scope"), False), ("running", dict(status="running"), False),
                ("unmerged", dict(pulls, merges={"8": "a" * 40}), False),
                ("merged", dict(pulls, merges={"8": "a" * 40, "9": "b" * 40}), True)):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                self.use_state_dir(tmp)
                self.repair("Loop: refused in demo, before 5 of 20")
                self.judged("run", [True] * 3, start=NOW - 4 * DAY)
                self.add("undo", goal="Loop: undo refused in demo\n", repo="acme/engine", **extra)
                self.assert_repair("take back (undone)" if undone else "take back", 3 if undone else 0)

    def test_stopped_order_does_not_count_after_a_repair(self) -> None:
        self.repair("Loop: refused in demo, before 5 of 20")
        self.judged("run", [False] * 19, start=NOW - 4 * DAY)
        self.add("halt", status="refused", reason="stop_requested", rows=[{"type": "pr_opened"}])
        self.assert_repair("wait", 3)
        self.assertIn("hits=0/19", self.report()[1].split("REPAIRS")[1])

    def test_stopped_replacement_excludes_the_earlier_stuck_run(self) -> None:
        self.repair("Loop: stuck in demo, before 5 of 20", days=1)
        self.add("aaaa1111", status="waiting", marker="stuck", started=NOW - 2 * HOUR)
        self.add("bbbb2222", goal="Replaces: aaaa1111\n", status="waiting", stop=True)
        code, out = self.report()
        self.assertIn("acme/demo recent: orders=1 delivered=0 no_hand=0 unmerged=0 stopped=1", out)
        self.assertIn("acme/demo: 0 judged", out)
        self.assertIn("wait: stuck in acme/demo, repair repair, hits=0/0", out)
        self.assertEqual(code, 3)

    def test_loop_line_can_name_stuck(self) -> None:
        self.repair("Loop: stuck in demo, before 9 of 60")
        self.add("hang", status="waiting", marker="stuck")
        self.assert_repair("take back", 0)
        self.assertIn("take back: stuck in acme/demo, repair repair, hits=1/1", self.report()[1])

    def test_unfinished_repair_does_not_count(self) -> None:
        self.add("repair", goal="Loop: refused in demo, before 5 of 20\n", status="refused", reason="scope")
        self.assertTrue(self.report()[1].endswith("REPAIRS\n"))

    def merged_repair(self, *days, ended=5, line="Loop: refused in demo, before 5 of 20", **extra) -> None:
        """A handed-in repair with one merged pull request for each age in days. A text is kept as it is."""
        children = [{"pr": i, "merged_at": day if isinstance(day, str) else datetime.fromtimestamp(
            NOW - day * DAY, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")} for i, day in enumerate(days, 1)]
        self.add("repair", **{**dict(
            goal=line + "\n", repo="acme/engine", reason="prs_open", children=children,
            merges={str(child["pr"]): "a" * 40 for child in children},
            started=NOW - ended * DAY - HOUR, ended=NOW - ended * DAY), **extra})

    def test_repair_with_an_open_pull_request_gives_no_line(self) -> None:
        self.judged("run", [True] * 3, start=NOW - 2 * DAY)
        self.merged_repair(3, merges={})
        code, out = self.report()
        self.assertTrue(out.endswith("REPAIRS\n"), out)
        self.assertEqual(code, 3)
        path = self.entry / "repair" / "journal.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), merges={"1": "a" * 40})), encoding="utf-8")
        self.assert_repair("take back", 0)

    def test_orders_count_from_the_merge(self) -> None:
        self.merged_repair(3)
        self.judged("between", [True] * 3, start=NOW - 4 * DAY)
        self.assert_repair("wait", 3)
        self.assertIn("hits=0/0", self.report()[1].split("REPAIRS")[1])
        self.judged("after", [True] * 3, start=NOW - 2 * DAY)
        self.assert_repair("take back", 0)
        self.assertIn("hits=3/3", self.report()[1].split("REPAIRS")[1])

    def test_fourteen_days_run_from_the_merge(self) -> None:
        for merged, verdict in ((13.9, "wait"), (14.1, "too few orders")):
            with self.subTest(merged=merged), tempfile.TemporaryDirectory() as tmp:
                self.use_state_dir(tmp)
                self.merged_repair(merged, ended=merged + 2)
                self.assert_repair(verdict, 3)

    def test_latest_merge_of_the_order_and_its_parts_decides(self) -> None:
        for split in (False, True):
            with self.subTest(split=split), tempfile.TemporaryDirectory() as tmp:
                self.use_state_dir(tmp)
                if split:
                    self.merged_repair(parts=("part",), reason="parts_done")
                    (self.entry / "repair").rename(self.entry / "order")
                    self.merged_repair(2, 4, parent="order")
                else:
                    self.merged_repair(2, 4)
                self.judged("between", [True] * 3, start=NOW - 3 * DAY)
                self.assertIn("hits=0/0", self.report()[1].split("REPAIRS")[1])
                self.judged("after", [True], start=NOW - DAY)
                self.assertIn("hits=1/1", self.report()[1].split("REPAIRS")[1])

    def test_unreadable_merge_time_counts_from_the_end_of_the_run(self) -> None:
        self.merged_repair("no time")
        self.judged("early", [True] * 3, start=NOW - 6 * DAY)
        self.judged("run", [True] * 3, start=NOW - 4 * DAY)
        self.assert_repair("take back", 0)
        self.assertIn("hits=3/3", self.report()[1].split("REPAIRS")[1])

    def test_undo_and_overall_failure_count_from_the_merge(self) -> None:
        self.merged_repair(3, line="Loop: refused in demo, before 10 of 20")
        self._window_before("old", [False] * 20)
        self.judged("between", [True] * 3, cause="other", start=NOW - 4 * DAY)
        self.assert_repair("wait", 3)
        self.judged("after", [True] * 3, cause="other", start=NOW - 2 * DAY)
        self.add("undo-early", goal="Loop: undo refused in demo\n", repo="acme/engine", started=NOW - 4 * DAY)
        self.assert_repair("take back", 0)
        self.assertIn("failed_before=0 failed_after=3", self.report()[1])
        self.add("undo", goal="Loop: undo refused in demo\n", repo="acme/engine")
        self.assert_repair("take back (undone)", 3)

    def _window_before(self, prefix, hits, **kwargs) -> None:
        self.judged(prefix, hits, start=NOW - 30 * DAY, step=HOUR, **kwargs)

    def test_overall_failure_below_margin_keeps_own_cause_verdict(self) -> None:
        self.repair("Loop: refused in demo, before 10 of 20")
        self._window_before("old", [False] * 20)
        self.judged("run", [i in (3, 8) for i in range(20)], start=NOW - 4 * DAY)
        self.assert_repair("keep", 3)

    def test_overall_failure_at_margin_is_take_back_for_twenty(self) -> None:
        self.repair("Loop: refused in demo, before 10 of 20")
        self._window_before("old", [False] * 20)
        self.judged("run", [i < 3 for i in range(20)], start=NOW - 4 * DAY)
        code, out = self.report()
        line = out.split("REPAIRS")[1].strip()
        self.assertIn("take back: refused in acme/demo", line)
        self.assertIn("failed_before=0 failed_after=3", line)
        self.assertEqual(code, 0)

    def test_overall_failure_reaches_margin_before_window_is_full(self) -> None:
        self.repair("Loop: refused in demo, before 10 of 20")
        self._window_before("old", [False] * 20)
        self.judged("run", [True, True, True], start=NOW - 4 * DAY)
        self.assert_repair("take back", 0)
        self.assertIn("failed_before=0 failed_after=3", self.report()[1])

    def test_overall_failure_take_back_does_not_end_with_age(self) -> None:
        for line, need, margin in (("refused in demo, before 10 of 20", 20, 3),
                                   ("stop scope in demo, before 0 of 60", 40, 5)):
            for days in (13.9, 14.1):
                for failed in (margin - 1, margin):
                    with self.subTest(line=line, days=days, failed=failed), \
                            tempfile.TemporaryDirectory() as directory:
                        self.use_state_dir(directory)
                        self.repair("Loop: " + line, days=days)
                        self._window_before("old", [False] * need)
                        self.judged("run", [True] * failed, start=NOW - 13 * DAY)
                        if failed == margin:
                            self.assert_repair("take back", 0)
                            self.assertIn(f"failed_before=0 failed_after={margin}", self.report()[1])
                        else:
                            self.assert_repair("wait" if days < 14 else "too few orders", 3)
                            self.assertNotIn("failed_before=", self.report()[1])

    def test_overall_failure_other_cause_rises_when_own_cause_is_gone(self) -> None:
        self.repair("Loop: refused in demo, before 10 of 20")
        self._window_before("old", [False] * 20)
        for i in range(3):
            begin = NOW - 4 * DAY + i * 600
            self.add(f"st{i}", status="waiting", marker="stuck", started=begin, ended=begin + 2 * HOUR,
                     rows=[{"type": "pr_opened", "node": "n", "timestamp": begin + 2 * HOUR - 60}])
        self.assert_repair("take back", 0)
        self.assertIn("failed_before=0 failed_after=3", self.report()[1])

    def test_overall_failure_needs_enough_orders_before_the_repair(self) -> None:
        self.repair("Loop: refused in demo, before 10 of 20")
        self._window_before("old", [False] * 19)
        self.judged("run", [True] * 20, start=NOW - 4 * DAY)
        self.assert_repair("take back", 0)
        self.assertNotIn("failed_before=", self.report()[1])

    def test_overall_failure_ignores_another_repository(self) -> None:
        self.repair("Loop: refused in demo, before 10 of 20")
        self.judged("other", [True] * 30, repo="acme/other", start=NOW - 30 * DAY, step=HOUR)
        self._window_before("old", [False] * 20)
        self.judged("run", [True, True, True], start=NOW - 4 * DAY)
        self.assert_repair("take back", 0)
        self.assertIn("failed_before=0 failed_after=3", self.report()[1])

    def test_overall_failure_needs_a_full_history_in_one_repository(self) -> None:
        for cause, need, margin in (("refused", 20, 3), ("stop scope", 40, 5)):
            with self.subTest(cause=cause), tempfile.TemporaryDirectory() as tmp:
                self.use_state_dir(tmp)
                self.repair(f"Loop: {cause} in demo, before 0 of {need}")
                self.judged("other", [False], repo="other/demo", start=NOW - 31 * DAY)
                self._window_before("old", [False] * (need - 1))
                self.judged("run", [True] * margin, cause="other", start=NOW - 4 * DAY)
                self.assert_repair("wait", 3)
                # This order starts before the repair but finishes during it.
                self.judged("last", [False], start=NOW - 5 * DAY - 2.5 * HOUR)
                self.assert_repair("take back", 0)
                self.assertIn(f"failed_before=0 failed_after={margin}", self.report()[1])

    def test_overall_failure_uses_the_latest_starts_even_when_finishes_overlap(self) -> None:
        self.repair("Loop: refused in demo, before 0 of 20")
        self.add("earlier", status="refused", reason="other", started=NOW - 31 * DAY, ended=NOW - 29 * DAY)
        self._window_before("old", [False] * 20)
        self.judged("run", [True] * 3, cause="other", start=NOW - 4 * DAY)
        self.assert_repair("take back", 0)
        self.assertIn("hits=0/3, failed_before=0 failed_after=3", self.report()[1])

    def test_overall_failure_limits_the_after_window_to_the_same_repository(self) -> None:
        for cause, need, margin in (("refused", 20, 3), ("stop scope", 40, 5)):
            with self.subTest(cause=cause), tempfile.TemporaryDirectory() as tmp:
                self.use_state_dir(tmp)
                self.repair(f"Loop: {cause} in demo, before 1 of {need}")
                self._window_before("old", [True] + [False] * (need - 1))
                self.judged("other", [True], repo="other/demo", cause="other", start=NOW - 4 * DAY)
                self.judged("run", [i < margin for i in range(need)], cause="other", start=NOW - 3 * DAY)
                self.judged("late", [True], cause="other", start=NOW - DAY)
                self.assert_repair("keep", 3)
                self.assertNotIn("failed_before=", self.report()[1])
                self.judged("early", [True], cause="other", start=NOW - 4 * DAY)
                self.assert_repair("take back", 0)
                self.assertIn(f"failed_before=1 failed_after={margin + 1}", self.report()[1])

    def test_overall_failure_forty_window_margin(self) -> None:
        self.repair("Loop: stop scope in demo, before 0 of 60")
        self._window_before("old", [False] * 40)
        self.judged("run", [True] * 4, start=NOW - 4 * DAY)
        self.assert_repair("wait", 3)
        self.judged("one", [True], start=NOW - 3 * DAY)
        line = self.report()[1].split("REPAIRS")[1].strip()
        self.assertIn("take back: stop scope", line)
        self.assertIn("failed_before=0 failed_after=5", line)

    def test_overall_failure_take_back_still_shows_undo(self) -> None:
        self.repair("Loop: refused in demo, before 10 of 20")
        self._window_before("old", [False] * 20)
        self.judged("run", [True] * 3, start=NOW - 4 * DAY)
        self.add("undo", goal="Loop: undo refused in demo\n", repo="acme/engine")
        self.assert_repair("take back (undone)", 3)
        self.assertNotIn("failed_before=", self.report()[1])


class DeliveryTests(FlywheelCase):
    def test_unmerged_open_pull_request_is_not_delivered(self) -> None:
        self.add("open", reason="prs_open", children=[{"pr": 7}], merges={})
        self.assert_orders("orders=1 delivered=0 no_hand=0 unmerged=1 stopped=0")

    def test_stopped_order_is_counted_but_not_judged(self) -> None:
        self.add("quiet", status="waiting", reason="stop_requested", rows=[{"type": "pr_opened"}])
        out = self.report()[1]
        self.assert_orders("orders=1 delivered=0 no_hand=0 unmerged=0 stopped=1")
        self.assertIn("acme/demo: 0 judged", out)

    def test_stopped_order_does_not_change_cause_hits(self) -> None:
        self.judged("run", [i % 2 == 0 for i in range(20)])
        self.assertIn("REAL refused hits=10/20", self.report()[1])
        self.add("reason", status="refused", reason="stop_requested", rows=[{"type": "pr_opened"}])
        self.add("file", status="waiting", stop=True, marker="stuck", rows=[{"type": "pr_opened"}])
        out = self.report()[1]
        self.assertIn("REAL refused hits=10/20", out)
        self.assertNotIn("stuck hits=", out)

    def test_stop_requested_excludes_a_rewrite_matched_by_text(self) -> None:
        self.judged("run", [True, False])
        self.add("first", goal=text("rewrite"), status="refused", reason="scope", started=NOW - 2 * HOUR)
        self.add("second", goal=text("rewrite"), status="waiting", reason="stop_requested")
        out = self.report()[1]
        self.assertIn("quiet refused hits=1/2", out)
        self.assertNotIn("stop scope hits=", out)

    def test_finished_part_does_not_hide_the_stop_of_a_split_order(self) -> None:
        self.add("order", status="waiting", stop=True, parts=("part",), started=NOW - 3 * HOUR)
        self.add("part", parent="order", rows=[{"type": "pr_opened"}])
        self.assert_orders("orders=1 delivered=0 no_hand=0 unmerged=0 stopped=1 open=0")
        self.assertIn("acme/demo: 0 judged", self.report()[1])

    def test_running_order_with_a_stop_reason_is_not_open(self) -> None:
        self.add("halt", status="running", reason="stop_requested")
        self.assert_orders("orders=1 delivered=0 no_hand=0 unmerged=0 stopped=1 open=0")

    def test_stuck_run_without_ledger_rows_is_judged_with_elapsed_minutes(self) -> None:
        for marker, status in (("stuck", "running"), ("sweep-notified", "waiting")):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as tmp:
                self.use_state_dir(tmp)
                self.add("hang", status=status, started=NOW - 2 * HOUR, ended=NOW - HOUR, marker=marker)
                out = self.report()[1]
                self.assertIn("acme/demo: 1 judged", out)
                self.assertIn("quiet stuck hits=1/1 last12=1 min_per_order=60.0", out)

    def test_stuck_marker_on_a_finished_run_is_ignored(self) -> None:
        self.add("done", marker="stuck", rows=[{"type": "pr_opened"}])
        self.add("refused", status="refused", reason="scope", marker="sweep-notified")
        out = self.report()[1]
        self.assertIn("acme/demo: 2 judged", out)
        self.assertNotIn("stuck hits=", out)

    def test_only_the_last_run_decides_about_the_merge(self) -> None:
        for first, last, counts in (({}, {"8": "a" * 40}, "delivered=1 no_hand=0 unmerged=0"),
                                    ({"7": "a" * 40}, {}, "delivered=0 no_hand=0 unmerged=1")):
            with self.subTest(counts=counts), tempfile.TemporaryDirectory() as tmp:
                self.use_state_dir(tmp)
                self.add("aaaa1111", reason="prs_open", children=[{"pr": 7}], merges=first, started=NOW - 5 * HOUR)
                self.add("bbbb2222", goal="Replaces: aaaa1111\n", reason="prs_open", children=[{"pr": 8}], merges=last)
                self.assert_orders(f"orders=1 {counts}")

    def test_children_decide_about_the_merge(self) -> None:
        for children, unmerged in ((None, 1), ([], 1), ([{"task": "t"}], 0)):
            with self.subTest(children=children), tempfile.TemporaryDirectory() as tmp:
                self.use_state_dir(tmp)
                self.add("run", reason="prs_open: no checks", children=children)
                self.assert_orders(f"orders=1 delivered={1 - unmerged} no_hand={1 - unmerged} unmerged={unmerged}")

    def test_split_part_with_open_pulls_counts_as_unmerged(self) -> None:
        self.add("order", parts=("part",), started=NOW - 3 * HOUR)
        self.add("part", parent="order", reason="prs_open", children=[{"pr": 3}], merges={})
        self.assert_orders("orders=1 delivered=0 no_hand=0 unmerged=1 stopped=0")

    def test_rows_without_a_node_are_one_node_of_their_own(self) -> None:
        end = NOW - HOUR
        self.add("mixed", status="refused", started=NOW - 3 * HOUR, ended=end, rows=[
            {"type": "reject", "reason": "review_rework", "timestamp": end - 1800},
            {"type": "reject", "reason": "review_rework", "timestamp": end - 60},
            {"type": "reject", "node": "a", "reason": "review_rework", "timestamp": end - 1200},
            {"type": "pr_opened", "node": "a", "timestamp": end - 600}])
        self.assertIn("refused hits=1/1 last12=1 min_per_order=40.0", self.report()[1])

    def test_rework_minutes_sum_across_two_nodes(self) -> None:
        end = NOW - HOUR
        self.add("two", status="refused", started=NOW - 3 * HOUR, ended=end, rows=[
            {"type": "reject", "node": "a", "reason": "review_rework", "timestamp": end - 2400},
            {"type": "pr_opened", "node": "a", "timestamp": end - 1800},
            {"type": "reject", "node": "b", "reason": "review_rework", "timestamp": end - 1200},
            {"type": "pr_opened", "node": "b", "timestamp": end - 600}])
        self.assertIn("refused hits=1/1 last12=1 min_per_order=20.0", self.report()[1])


class ReadTests(FlywheelCase):
    def test_child_that_is_not_an_object_skips_only_its_folder(self) -> None:
        self.add("bad", reason="prs_open", children=["x"])
        self.add("good")
        self.assert_orders("orders=1 delivered=1")
        self.assertIn("skipped unreadable folders: 1\n", self.report()[1])

    def test_unreadable_folders_are_counted_and_skipped(self) -> None:
        for name, journal in (("cut", "{"), ("list", "[]"), ("empty", "{}")):
            (self.entry / name).mkdir()
            (self.entry / name / "journal.json").write_text(journal, encoding="utf-8")
        (self.entry / "none").mkdir()
        self.add("good")
        self.assert_orders("orders=1 delivered=1")
        self.assertIn("skipped unreadable folders: 4\n", self.report()[1])

    def test_cut_last_ledger_line_is_ignored(self) -> None:
        folder = self.add("good", rows=[{"type": "pr_opened"}])
        for cut in (b'{"type":"rej', b'{"type":"operator_stop"}'):
            (folder / "engine" / "ledger.jsonl").write_bytes(b'{"type":"pr_opened"}\n' + cut)
            self.assert_orders("orders=1 delivered=1 no_hand=1")
            out = self.report()[1]
            self.assertIn("skipped unreadable folders: 0\n", out)
            self.assertIn("acme/demo: 1 judged", out)

    def test_no_file_changes(self) -> None:
        self.judged("run", [True] * 6)
        self.add("order", parts=("part",))
        self.add("part", parent="order", stop=True)

        def snapshot():
            return {str(p): (p.stat().st_mtime_ns, p.stat().st_size) for p in [self.root, *self.root.rglob("*")]}

        before = snapshot()
        proc = subprocess.run([sys.executable, "-B", str(SCRIPT), "--state-dir", str(self.root)],
                              capture_output=True, text=True, timeout=60)
        self.assertIn("ORIGINAL ORDERS", proc.stdout, proc.stderr)
        self.assertEqual(before, snapshot())

    def test_goal_text_and_accounts_are_not_printed(self) -> None:
        self.add("run", goal="Private line of the order\nLoop: refused in secret, before 1 of 2\n",
                 rows=[{"type": "pr_opened", "account": "seat-one"}])
        out = self.report()[1]
        for word in ("Private", "secret", "seat-one"):
            self.assertNotIn(word, out)

    def test_default_folder_and_wrong_arguments(self) -> None:
        with mock.patch.dict(os.environ, {"WORKRO_STATE_DIR": "", "HOME": str(self.root)}):
            self.assertEqual(flywheel.default_state_dir(), str(self.root / ".config" / "workro" / "state"))
            os.environ["WORKRO_STATE_DIR"] = "elsewhere"
            self.assertEqual(flywheel.default_state_dir(), "elsewhere")
        for args in (["--days", "0"], ["--days", "x"], ["--nope"], ["--state-dir", str(self.root / "missing")]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    flywheel.main(args)
                self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
