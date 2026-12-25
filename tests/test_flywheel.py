"""Tests for scripts/ops/flywheel.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = "acme/demo"
NOW = 1_700_000_000.0
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ops" / "flywheel.py"


def _run(state: Path, days: int = 7, now: float = NOW) -> tuple[int, str]:
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "WORKRO_FLYWHEEL_NOW": str(now),
    }
    proc = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), "--state-dir", str(state), "--days", str(days)],
        env=env,
        capture_output=True,
        text=True,
    )
    return proc.returncode, proc.stdout


class FlywheelFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.entry = self.root / "entry"
        self.entry.mkdir()
        self._t = NOW
    def touch(self, path: Path, when: float | None = None) -> None:
        ts = self._t if when is None else when
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text("", encoding="utf-8")
        os.utime(path, (ts, ts))

    def write_run(
        self,
        run_id: str,
        *,
        goal: str,
        status: str = "done",
        reason: str = "",
        started: float | None = None,
        ended: float | None = None,
        parent: str | None = None,
        parts: dict | None = None,
        ledger_lines: list | None = None,
        stop: bool = False,
    ) -> Path:
        d = self.entry / run_id
        d.mkdir()
        st = started if started is not None else self._t - 3600
        ed = ended if ended is not None else self._t - 60
        journal = {
            "run": run_id,
            "repo": REPO,
            "status": status,
            "reason": reason,
            "started_at": st,
            "state_dir": str(d / "engine"),
        }
        if parent:
            journal["parent"] = parent
        if parts:
            journal["parts"] = parts
        jp = d / "journal.json"
        jp.write_text(json.dumps(journal), encoding="utf-8")
        (d / "goal.md").write_text(goal, encoding="utf-8")
        eng = d / "engine"
        eng.mkdir()
        if ledger_lines is not None:
            text = "\n".join(json.dumps(row) for row in ledger_lines)
            if ledger_lines:
                text += "\n"
            (eng / "ledger.jsonl").write_text(text, encoding="utf-8")
        self.touch(jp, ed)
        if stop:
            (d / "stop").write_text("", encoding="utf-8")
            self.touch(d / "stop", ed)
        return d

    def snapshots(self) -> dict[str, tuple[str, float]]:
        out: dict[str, tuple[str, float]] = {}
        for path in self.root.rglob("*"):
            if path.is_file():
                out[str(path)] = (path.name, path.stat().st_mtime)
        return out


class ChainTests(FlywheelFixture):
    def test_rewrite_with_replaces_counts_one_delivered_with_hand(self) -> None:
        a = self._t - 2 * 86400
        b = self._t - 86400
        self.write_run("run-aaaa1111aaaa", goal="Unique alpha content " + "x" * 30 + "\n", status="refused", reason="stop_requested", started=a, ended=a + 100, stop=True)
        self.write_run(
            "run-bbbb2222bbbb",
            goal="Replaces: run-aaaa1111aaaa\nCompletely different body " + "y" * 30 + "\n",
            status="done",
            started=b,
            ended=b + 200,
        )
        code, out = _run(self.root, now=self._t)
        self.assertIn("orders=1", out)
        self.assertIn("delivered=1", out)
        self.assertIn("no_hand=0", out)

    def test_fuzzy_chain_without_shared_text(self) -> None:
        a = self._t - 86400
        b = self._t - 3600
        self.write_run("old1111111111111", goal="Block A " + "p" * 30 + "\n", status="refused", reason="x", started=a, ended=a + 10)
        self.write_run("new2222222222222", goal="Replaces: old1111111111111\nBlock B " + "q" * 30 + "\n", status="done", started=b, ended=b + 10)
        _, out = _run(self.root, now=self._t)
        self.assertIn("orders=1", out)
        self.assertIn("delivered=1", out)

    def test_common_tail_keeps_two_orders(self) -> None:
        tail = ("COMMON RULE LINE " + "z" * 20 + "\n") * 3
        self.write_run("one3333333333333", goal="Alpha unique " + "a" * 30 + "\n" + tail, status="done", started=self._t - 5000, ended=self._t - 4000)
        self.write_run("two4444444444444", goal="Beta unique " + "b" * 30 + "\n" + tail, status="done", started=self._t - 3000, ended=self._t - 2000)
        _, out = _run(self.root, now=self._t)
        self.assertIn("orders=2", out)

    def test_split_part_stop_counts_as_hand(self) -> None:
        part = "part555555555555"
        self.write_run(
            "order666666666666",
            goal="Split parent " + "s" * 30 + "\n",
            status="done",
            parts={"a": part},
            started=self._t - 2000,
            ended=self._t - 1000,
        )
        pd = self.write_run(
            "part555555555555",
            goal="Part task " + "t" * 30 + "\n",
            status="done",
            parent="order666666666666",
            started=self._t - 1900,
            ended=self._t - 900,
            stop=True,
        )
        self.assertTrue(pd.exists())
        _, out = _run(self.root, now=self._t)
        self.assertIn("orders=1", out)
        self.assertIn("no_hand=0", out)


class CauseTests(FlywheelFixture):
    def _sixty_refused(self, recent_hits: int) -> None:
        for i in range(60):
            ended = self._t - i * 60
            rows = []
            if i < 30 or (i >= 48 and recent_hits > 0 and i < 48 + recent_hits):
                rows = [{"type": "reject", "reason": "review_rework", "timestamp": ended - 1200}]
            if i < recent_hits:
                rows.append({"type": "reject", "reason": "review_rework", "timestamp": ended - 900})
            rows.append({"type": "pr_opened", "timestamp": ended - 300})
            self.write_run(
                f"r{i:02d}{'a' * 12}",
                goal=f"Task body {i} " + "m" * 30 + "\n",
                status="refused" if rows else "done",
                reason="scope",
                started=ended - 2000,
                ended=ended,
                ledger_lines=rows or [{"type": "pr_opened"}],
            )

    def test_half_hits_real_exit_zero(self) -> None:
        for i in range(60):
            ended = self._t - i * 60
            rows = [
                {"type": "reject", "reason": "review_rework", "timestamp": ended - 1200},
                {"type": "pr_opened", "timestamp": ended - 300},
            ]
            self.write_run(
                f"r{i:02d}{'b' * 12}",
                goal=f"Work {i} " + "n" * 30 + "\n",
                status="refused",
                started=ended - 2000,
                ended=ended,
                ledger_lines=rows,
            )
        code, out = _run(self.root, now=self._t)
        self.assertIn("REAL refused", out)
        self.assertEqual(code, 0)

    def test_no_recent_hits_quiet_exit_three(self) -> None:
        for i in range(60):
            ended = self._t - i * 60
            rows = [{"type": "reject", "reason": "review_rework", "timestamp": ended - 1200}, {"type": "pr_opened", "timestamp": ended - 300}]
            if i < 12:
                rows = [{"type": "pr_opened"}]
            self.write_run(
                f"r{i:02d}{'c' * 12}",
                goal=f"Work {i} " + "o" * 30 + "\n",
                status="refused" if i >= 12 else "done",
                started=ended - 2000,
                ended=ended,
                ledger_lines=rows,
            )
        code, out = _run(self.root, now=self._t)
        self.assertIn("quiet refused", out)
        self.assertEqual(code, 3)

    def test_four_hits_quiet(self) -> None:
        for i in range(4):
            ended = self._t - i * 60
            rows = [{"type": "reject", "reason": "review_rework", "timestamp": ended - 1200}, {"type": "pr_opened"}]
            self.write_run(
                f"r{i:02d}{'d' * 12}",
                goal=f"Work {i} " + "p" * 30 + "\n",
                status="refused",
                started=ended - 2000,
                ended=ended,
                ledger_lines=rows,
            )
        code, out = _run(self.root, now=self._t)
        self.assertIn("quiet refused", out)
        self.assertEqual(code, 3)


class RepairTests(FlywheelFixture):
    def _judged_pool(self, n: int, cause: str = "refused") -> None:
        for i in range(n):
            ended = self._t - (n - i) * 100
            rows = [{"type": "pr_opened"}]
            if cause == "refused":
                rows = [{"type": "reject", "reason": "review_rework", "timestamp": ended - 900}, {"type": "pr_opened", "timestamp": ended - 100}]
            self.write_run(
                f"j{i:02d}{'e' * 12}",
                goal=f"Pool {i} " + "u" * 30 + "\n",
                status="refused" if cause == "refused" else "done",
                reason="head_moved" if cause != "refused" else "",
                started=ended - 2000,
                ended=ended,
                ledger_lines=rows,
            )

    def test_repair_verdicts_and_exit_codes(self) -> None:
        repair_end = self._t - 8000
        self.write_run(
            "repair00000000000",
            goal="Loop: refused in demo, before 5 of 20\n",
            status="done",
            started=repair_end - 1000,
            ended=repair_end,
        )
        for i in range(10):
            ended = self._t - i * 100
            if ended <= repair_end:
                continue
            self.write_run(
                f"j{i:02d}{'e' * 12}",
                goal=f"Pool {i} " + "u" * 30 + "\n",
                status="done",
                started=ended - 500,
                ended=ended,
                ledger_lines=[{"type": "pr_opened"}],
            )
        code, out = _run(self.root, now=self._t)
        self.assertIn("wait", out)
        self.assertEqual(code, 3)
        for i in range(10, 25):
            ended = self._t - i * 100
            self.write_run(
                f"j{i:02d}{'e' * 12}",
                goal=f"Pool {i} " + "u" * 30 + "\n",
                status="done",
                started=ended - 500,
                ended=ended,
                ledger_lines=[{"type": "pr_opened"}],
            )
        code, out = _run(self.root, now=self._t)
        self.assertIn("keep", out)
        self.assertEqual(code, 3)

    def test_undo_blocks_take_back(self) -> None:
        repair_end = self._t - 8000
        self.write_run(
            "repair11111111111",
            goal="Loop: refused in demo, before 5 of 20\n",
            status="done",
            started=repair_end - 500,
            ended=repair_end,
        )
        for i in range(20):
            ended = self._t - i * 60
            if ended <= repair_end:
                continue
            rows = [{"type": "pr_opened"}]
            if i == 0:
                rows = [
                    {"type": "reject", "reason": "review_rework", "timestamp": ended - 600},
                    {"type": "pr_opened"},
                ]
            self.write_run(
                f"k{i:02d}{'f' * 12}",
                goal=f"After {i} " + "v" * 30 + "\n",
                status="refused" if i == 0 else "done",
                started=ended - 800,
                ended=ended,
                ledger_lines=rows,
            )
        code_before, out_before = _run(self.root, now=self._t)
        self.assertIn("take back", out_before)
        self.assertIn("quiet refused", out_before)
        self.assertEqual(code_before, 0)
        self.write_run(
            "undo222222222222",
            goal="Loop: undo refused in demo\n",
            status="done",
            started=self._t - 100,
            ended=self._t - 50,
        )
        code, out = _run(self.root, now=self._t)
        self.assertIn("take back", out)
        self.assertEqual(code, 3)


class RobustnessTests(FlywheelFixture):
    def test_skips_bad_journal_and_truncated_ledger(self) -> None:
        bad = self.entry / "broken777777777"
        bad.mkdir()
        (bad / "journal.json").write_text("{", encoding="utf-8")
        self.touch(bad / "journal.json")
        d = self.write_run("good888888888888", goal="Ok " + "w" * 30 + "\n", status="done", ledger_lines=[{"type": "pr_opened"}])
        ledger = d / "engine" / "ledger.jsonl"
        ledger.write_bytes(ledger.read_bytes().rstrip(b"\n") + b'{"type":"pr_opened","partial":')
        code, out = _run(self.root, now=self._t)
        self.assertIn("skipped unreadable folders: 1", out)
        self.assertEqual(code, 3)

    def test_no_file_changes(self) -> None:
        self.write_run("safe999999999999", goal="Stable " + "r" * 30 + "\n", status="done", ledger_lines=[{"type": "pr_opened"}])
        before = self.snapshots()
        _run(self.root, now=self._t)
        after = self.snapshots()
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()