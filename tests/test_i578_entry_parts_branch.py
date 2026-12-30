"""Tests for non-main default/base branch handling in workro.entry_parts."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from workro import entry, entry_parts


REPO = "org/demo-repo"
HEAD = "b" * 40
MERGE = "a" * 40
BASE_SHA = "1" * 40


def _pr_info(*, ref: str, head: str = HEAD, merged: bool = True, state: str = "closed", merge_sha: str = MERGE) -> dict:
    return {
        "state": state,
        "merged": merged,
        "head": {"sha": head},
        "base": {"ref": ref},
        "merge_commit_sha": merge_sha,
    }


def _part_doc(
    *,
    pr: int = 7,
    head: str = HEAD,
    merges: dict | None = None,
    state_dir: str = "",
    base_sha: str = BASE_SHA,
    **extra,
) -> dict:
    doc = {
        "repo": REPO,
        "phase": "ship",
        "status": "done",
        "reason": "prs_open",
        "base_sha": base_sha,
        "state_dir": state_dir,
        "children": [{"task": "a", "pr": pr, "head": head}],
        "merges": {} if merges is None else merges,
    }
    doc.update(extra)
    return doc


class EntryPartsLandingBaseBranchTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-i578-parts-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))

    def test_landing_accepts_master_when_doc_records_base_branch_and_rejects_mismatches(self) -> None:
        doc = _part_doc(base_branch="master")

        commits, note = entry_parts._landing(doc, lambda repo, pr: _pr_info(ref="master"))
        self.assertEqual((commits, note), ([MERGE], "landed"))

        for wrong_ref in ("main", "develop"):
            with self.subTest(wrong_ref=wrong_ref):
                commits, note = entry_parts._landing(doc, lambda repo, pr, ref=wrong_ref: _pr_info(ref=ref))
                self.assertEqual((commits, note), (None, "pull request merged into another branch"))

    def test_landing_accepts_expected_base_argument_and_default_branch_field(self) -> None:
        legacy_doc = _part_doc()
        self.assertEqual(
            entry_parts._landing(legacy_doc, lambda repo, pr: _pr_info(ref="master"), expected_base="master"),
            ([MERGE], "landed"),
        )
        self.assertEqual(
            entry_parts._landing(legacy_doc, lambda repo, pr: _pr_info(ref="main"), expected_base="master"),
            (None, "pull request merged into another branch"),
        )
        self.assertEqual(
            entry_parts._landing(legacy_doc, lambda repo, pr: _pr_info(ref="develop"), expected_base="master"),
            (None, "pull request merged into another branch"),
        )

        default_branch_doc = _part_doc(default_branch="trunk")
        self.assertEqual(
            entry_parts._landing(default_branch_doc, lambda repo, pr: _pr_info(ref="trunk")),
            ([MERGE], "landed"),
        )
        self.assertEqual(
            entry_parts._landing(default_branch_doc, lambda repo, pr: _pr_info(ref="main")),
            (None, "pull request merged into another branch"),
        )

    def test_landing_legacy_journal_without_base_branch_falls_back_to_main(self) -> None:
        doc = _part_doc()
        self.assertEqual(entry_parts._landing(doc, lambda repo, pr: _pr_info(ref="main")), ([MERGE], "landed"))
        self.assertEqual(
            entry_parts._landing(doc, lambda repo, pr: _pr_info(ref="master")),
            (None, "pull request merged into another branch"),
        )

    def test_landing_ignores_invalid_base_branch_and_falls_back(self) -> None:
        for bad_val in ("", "   ", "../escape", "-bad", 123, None):
            with self.subTest(bad_val=bad_val):
                doc = _part_doc(base_branch=bad_val)
                self.assertEqual(
                    entry_parts._landing(doc, lambda repo, pr: _pr_info(ref="master"), expected_base="master"),
                    ([MERGE], "landed"),
                )
                self.assertEqual(
                    entry_parts._landing(doc, lambda repo, pr: _pr_info(ref="main")),
                    ([MERGE], "landed"),
                )
                self.assertEqual(
                    entry_parts._landing(doc, lambda repo, pr: _pr_info(ref="master")),
                    (None, "pull request merged into another branch"),
                )

    def test_landing_reads_entry_base_branch_json_from_run_dir(self) -> None:
        run_dir = self.root / "part-run"
        (run_dir / "engine").mkdir(parents=True)
        entry._write_json(
            run_dir / "entry-base-branch.json",
            {"repo": REPO, "base_sha": BASE_SHA, "base_branch": "master"},
        )
        doc = _part_doc(state_dir=str(run_dir / "engine"))
        self.assertEqual(entry_parts._landing(doc, lambda repo, pr: _pr_info(ref="master")), ([MERGE], "landed"))
        self.assertEqual(
            entry_parts._landing(doc, lambda repo, pr: _pr_info(ref="main")),
            (None, "pull request merged into another branch"),
        )

        # Mismatched repo or symlinked entry-base-branch.json is ignored and falls back to main.
        other_dir = self.root / "other-run"
        (other_dir / "engine").mkdir(parents=True)
        entry._write_json(
            other_dir / "entry-base-branch.json",
            {"repo": "org/other-repo", "base_sha": BASE_SHA, "base_branch": "master"},
        )
        doc_other = _part_doc(state_dir=str(other_dir / "engine"))
        self.assertEqual(entry_parts._landing(doc_other, lambda repo, pr: _pr_info(ref="main")), ([MERGE], "landed"))

        sym_dir = self.root / "sym-run"
        (sym_dir / "engine").mkdir(parents=True)
        (sym_dir / "entry-base-branch.json").symlink_to(run_dir / "entry-base-branch.json")
        doc_sym = _part_doc(state_dir=str(sym_dir / "engine"))
        self.assertEqual(entry_parts._landing(doc_sym, lambda repo, pr: _pr_info(ref="main")), ([MERGE], "landed"))

    def test_due_write_folder_and_follow_propagate_order_master_base_branch(self) -> None:
        entry_root = self.root / "entry"
        order_run = "order111111111111"
        part_a_run = entry_parts.run_id(order_run, "a")
        part_b_run = entry_parts.run_id(order_run, "b")
        order_dir = entry_root / order_run
        part_a_dir = entry_root / part_a_run
        part_b_dir = entry_root / part_b_run
        for d in (order_dir / "plan", order_dir / "engine", part_a_dir / "engine"):
            d.mkdir(parents=True)
        (order_dir / "goal.md").write_text("Goal text\n", encoding="utf-8")
        for spec_id, deps in (("a", []), ("b", ["a"])):
            (order_dir / "plan" / f"{spec_id}.md").write_text(f"Task {spec_id}\n", encoding="utf-8")
            entry._write_json(
                order_dir / "plan" / f"{spec_id}.json",
                {"id": spec_id, "task_file": f"{spec_id}.md", "depends_on": deps},
            )
        entry._write_json(
            order_dir / "entry-base-branch.json",
            {"repo": REPO, "base_sha": BASE_SHA, "base_branch": "master"},
        )
        order_journal = {
            "run": order_run,
            "repo": REPO,
            "checkout": str(self.root),
            "base_sha": BASE_SHA,
            "risk": "normal",
            "goal_file": "goal.md",
            "origin": "starter-1",
            "phase": "drive",
            "status": "waiting",
            "reason": "parts_open",
            "next_command": "",
            "state_dir": str(order_dir / "engine"),
            "plan_dir": str(order_dir / "plan"),
            "parts": {"a": part_a_run, "b": part_b_run},
            "parts_told": {
                "a": {"phase": "ship", "status": "done", "reason": "prs_open", "note": "pull request open"},
                "b": {"note": "not started"},
            },
        }
        entry._write_json(order_dir / "journal.json", order_journal)
        entry._write_json(
            part_a_dir / "journal.json",
            _part_doc(state_dir=str(part_a_dir / "engine"), parent=order_run),
        )

        # due() sees part a landed when PR merged into master -> ready to start part b.
        self.assertTrue(entry_parts.due(order_journal, lambda repo, pr: _pr_info(ref="master")))

        # due() reports a mismatch when PR merged into main (not master) instead of silently staying quiet.
        self.assertTrue(entry_parts.due(order_journal, lambda repo, pr: _pr_info(ref="main")))
        row_wrong = entry_parts._look(
            part_a_dir,
            pull=lambda repo, pr: _pr_info(ref="main"),
            expected_base="master",
        )
        self.assertIsNone(row_wrong["commits"])
        self.assertEqual(row_wrong["told"]["note"], "pull request merged into another branch")

        # _write_folder propagates base_branch="master" into the new part b journal.
        class _DummyLock:
            refusal = None

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        started: list[Path] = []

        class _DummyProc:
            def poll(self):
                return 0

        deps = SimpleNamespace(
            _auto=False,
            manual_command=lambda phase, j: "workro go --resume " + j["run"],
            announce_state_dir=lambda path: None,
            part_lock=lambda directory: _DummyLock(),
            clock=lambda: 1000.0,
            pull=lambda repo, pr: _pr_info(ref="master"),
            base_sha=lambda repo: BASE_SHA,
            base_contains=lambda repo, base, commits: commits == [MERGE],
            start_part=lambda directory: (started.append(directory) or _DummyProc()),
            scan=lambda: None,
            sleep=lambda seconds: None,
        )

        with unittest.mock.patch.object(entry_parts.entry_bot_repo, "decide", return_value=(True, None)):
            # First test: when base_contains raises, stderr names "master" instead of hardcoded "main".
            class _StopFollow(Exception):
                pass

            def _fail_base_sha(_repo):
                raise entry.PhaseRefused("base_sha_unavailable")

            def _stop_sleep(_seconds):
                raise _StopFollow()

            err_buf = io.StringIO()
            failing_deps = SimpleNamespace(
                **{**deps.__dict__, "base_sha": _fail_base_sha, "sleep": _stop_sleep}
            )
            with contextlib.redirect_stderr(err_buf), self.assertRaises(_StopFollow):
                entry_parts.follow(order_dir, dict(order_journal), deps=failing_deps)
            self.assertIn("could not check master for b", err_buf.getvalue())

            # Second test: normal follow starts part b and propagates base_branch="master".
            # End part b immediately on start so follow returns done cleanly.
            def start_and_finish_b(directory: Path):
                started.append(directory)
                b_doc = entry_parts._read_journal(directory)
                self.assertEqual(b_doc.get("base_branch"), "master")
                entry._write_json(
                    directory / "journal.json",
                    dict(b_doc, phase="ship", status="done", reason="ok", children=[{"task": "b", "pr": 8, "head": HEAD}], merges={"8": MERGE}),
                )
                return _DummyProc()

            deps.start_part = start_and_finish_b
            result = entry_parts.follow(order_dir, dict(order_journal), deps=deps)
            self.assertEqual((result["phase"], result["status"]), ("drive", "done"))
            self.assertEqual(started, [part_b_dir])
            self.assertEqual(result["updates"]["parts_told"]["a"]["note"], "landed")


if __name__ == "__main__":
    unittest.main()
