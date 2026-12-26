"""Cursor cloud collect tests for Cursor-Task done/ask markers and CLOUD_ASK.md detection."""

from __future__ import annotations

import base64
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import socket
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import unittest
from unittest.mock import Mock, patch

from tests import test_cursor_cloud as tc
from workro import accept, cursor_cloud, entry_wait, exec_local, host_reservations, remote_dispatch, scheduler
from workro.ledger import Ledger, validate_event

_SHA_A = tc._SHA_A
_SHA_B = tc._SHA_B
_SHA_C = "3" * 40
_ASK_ADD_100644 = ("000000", "100644", "A", cursor_cloud.CLOUD_ASK_FILE)
_ASK_ADD_100755 = ("000000", "100755", "A", cursor_cloud.CLOUD_ASK_FILE)
_ASK_SYMLINK = ("000000", "120000", "A", cursor_cloud.CLOUD_ASK_FILE)
_SRC_MOD = ("100644", "100644", "M", "src/app.py")


def _raw_diff(rows: Sequence[Tuple[str, str, str, str]]) -> str:
    return "".join(f":{om} {nm} {'a' * 40} {'b' * 40} {st}\x00{p}\x00" for om, nm, st, p in rows)


def _commit_object(message: str, parent_sha: str = "0" * 40) -> str:
    return f"tree {'0' * 40}\nparent {parent_sha}\n\n{message}"


class CursorDoneMarkerTests(tc.CursorCloudAdapterTests):
    """Acceptance tests for cursor_cloud collect completion, asks, and timing."""

    def _dispatch_cursor(
        self,
        task_id: str,
        *,
        attempt_id: int = 1,
        wait_timeout_s: float = 20.0,
        poll_s: float = 5.0,
        state_tag: str = "",
    ) -> Tuple[Ledger, exec_local.ExecutionResult]:
        self._configure_cursor_env(include_repos=False, wait_timeout_s=wait_timeout_s, poll_s=poll_s)
        ledger = Ledger(str(self.root / f"state_{task_id}_{attempt_id}{state_tag}"))
        rec = self._make_record(
            node_id=task_id,
            task_id=task_id,
            attempt_id=attempt_id,
            fence=attempt_id,
            branch=f"workro/{remote_dispatch._cloud_task(task_id, attempt_id)}",
        )
        ex = cursor_cloud.execute_cursor_cloud(
            rec,
            placement="cursor_cloud",
            ledger=ledger,
            handover={"node": task_id, "data_level": "normal"},
            config_dir=self.config_dir,
            now=1700000000.0,
        )
        self.assertEqual(ex.status, "submitted", ex.reason)
        return ledger, ex

    def _make_fake_git(
        self,
        ls_remote_fn: Callable[..., exec_local.CommandResult],
        *,
        commits: Dict[str, Tuple[str, Sequence[Tuple[str, str, str, str]], bool]],
        calls: Optional[List[List[str]]] = None,
        fetch_head: Optional[Callable[[], str]] = None,
    ):
        """Fake git runner serving commit objects and raw diffs keyed by commit SHA."""
        state = {"fetched_sha": ""}

        def _runner(cmd, cwd=None, env=None, timeout=None):
            argv = [str(part) for part in cmd]
            if calls is not None:
                calls.append(argv)
            if "ls-remote" in argv:
                res = ls_remote_fn(argv, cwd=cwd, env=env, timeout=timeout)
                lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
                if len(lines) == 1 and "\t" in lines[0]:
                    state["fetched_sha"] = lines[0].split("\t", 1)[0]
                return res
            if "fetch" in argv and fetch_head is not None:
                state["fetched_sha"] = fetch_head()
            if "init" in argv or "fetch" in argv:
                return exec_local.CommandResult(0, "", "")
            sha = state["fetched_sha"]
            if "rev-parse" in argv:
                return exec_local.CommandResult(0, f"{sha}\n", "")
            if "cat-file" in argv:
                if "-p" in argv:
                    target = argv[-1]
                    if target in commits:
                        msg, _, _ = commits[target]
                        return exec_local.CommandResult(0, _commit_object(msg), "")
                return exec_local.CommandResult(1, "", f"unexpected cat-file: {argv}")
            if "merge-base" in argv:
                target = argv[-1]
                is_anc = commits[target][2] if target in commits else False
                return exec_local.CommandResult(0 if is_anc else 1, "", "")
            if "diff" in argv:
                rng = argv[-1]
                target = rng.split("..", 1)[1] if ".." in rng else sha
                rows = commits[target][1] if target in commits else ()
                return exec_local.CommandResult(0, _raw_diff(rows), "")
            return exec_local.CommandResult(1, "", f"unexpected git cmd: {argv}")

        return _runner

    def _collect(
        self,
        ledger: Ledger,
        ex: exec_local.ExecutionResult,
        git_runner,
        *,
        now: float = 1700000030.0,
        fake_clock=None,
        owned_files: Optional[Sequence[str]] = None,
    ) -> Tuple[remote_dispatch.CollectResult, List[Dict[str, Any]], Dict[str, Any]]:
        clock, mono, slp = self._fake_clock() if fake_clock is None else fake_clock
        cres = cursor_cloud.collect_cursor_cloud(
            ex,
            ledger=ledger,
            config_dir=self.config_dir,
            git_runner=git_runner,
            now=now,
            sleep_fn=slp,
            monotonic_fn=mono,
            owned_files=owned_files,
        )
        events = ledger.read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        receipts = [ev for ev in events if ev["type"] == "receipt"]
        return cres, receipts, clock

    # C1: stable head without a done marker: not completed; timeout receipt at the deadline.
    def test_c1_stable_head_without_done_marker_times_out_and_is_recollectable(self) -> None:
        ledger, ex = self._dispatch_cursor("c1-task", wait_timeout_s=20.0, poll_s=5.0)
        calls: List[List[str]] = []
        fake_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/c1-task\n", ""),
            commits={_SHA_A: ("wip: intermediate push without marker\n", (_SRC_MOD,), True)},
            calls=calls,
        )
        cres, receipts, clock = self._collect(ledger, ex, fake_git)
        self.assertEqual(
            (cres.outcome, cres.reason, cres.exit_code, cres.commit),
            ("timeout", "cursor_cloud_collect_timeout", 124, None),
        )
        self.assertEqual(clock["sleeps"], [5.0, 5.0, 5.0, 5.0])
        self.assertEqual(len(receipts), 1)
        self.assertEqual(
            (receipts[0]["state"], receipts[0]["status"], receipts[0]["reason"], receipts[0]["exit_code"]),
            ("retryable_failed", "backpressure", "cursor_cloud_collect_timeout", 124),
        )
        # Re-collectable once the agent pushes a commit ending with the done marker.
        done_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_B}\trefs/heads/workro/c1-task\n", ""),
            commits={_SHA_B: ("finish task\n\nCursor-Task: c1-task done\n", (_SRC_MOD,), True)},
        )
        cres2, receipts2, _ = self._collect(ledger, ex, done_git, now=1700000060.0)
        self.assertEqual((cres2.outcome, cres2.reason, cres2.exit_code, cres2.commit), ("pushed", "pushed", 0, _SHA_B))
        self.assertEqual(receipts2[-1]["status"], "completed")

    # C2: stable head whose last commit ends Cursor-Task: <task> ask after earlier work commits: needs_human.
    def test_c2_ask_marker_after_earlier_work_commits_is_needs_human(self) -> None:
        cases = (
            ("ask_marker_with_work_and_ask_file", (_SRC_MOD, _ASK_ADD_100644)),
            ("ask_marker_with_earlier_work_only", (_SRC_MOD,)),
        )
        for label, diff_rows in cases:
            with self.subTest(case=label):
                ledger, ex = self._dispatch_cursor("c2-task", state_tag=f"_{label}")
                calls: List[List[str]] = []
                fake_git = self._make_fake_git(
                    lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/c2-task\n", ""),
                    commits={_SHA_A: ("need clarification\n\nCursor-Task: c2-task ask\n", diff_rows, True)},
                    calls=calls,
                )
                cres, receipts, _ = self._collect(ledger, ex, fake_git)
                pointer = f"question in {cursor_cloud.CLOUD_ASK_FILE} on branch workro/c2-task at {_SHA_A}"
                self.assertEqual(
                    (cres.outcome, cres.reason, cres.exit_code, cres.branch, cres.commit),
                    ("needs_human", "needs_human", 20, "workro/c2-task", None),
                )
                self.assertEqual(len(receipts), 1)
                rec = receipts[0]
                self.assertEqual(
                    (rec["state"], rec["status"], rec["reason"], rec["exit_code"], rec["branch"], rec["ask_lines"]),
                    ("writer_unconfirmed", "needs_human", "needs_human", 20, "workro/c2-task", [pointer]),
                )
                self.assertNotIn("commit", rec)
                self.assertTrue(scheduler.is_needs_human_receipt(rec))
                self.assertEqual(remote_dispatch.latest_ask_lines(ledger.read_events(), "c2-task"), [pointer])
                for argv in calls:
                    self.assertNotIn("show", argv)
                    self.assertFalse(any("CLOUD_ASK" in part for part in argv), argv)
                    if "cat-file" in argv:
                        self.assertEqual(argv[argv.index("cat-file") + 1:], ["-p", _SHA_A])
                # Never completed; a subsequent collect refuses as already_collected.
                again, _, _ = self._collect(ledger, ex, fake_git, now=1700000040.0)
                self.assertEqual((again.outcome, again.reason), ("refused", "already_collected"))

    # C3: stable head that adds CLOUD_ASK.md among other files: needs_human.
    def test_c3_cloud_ask_added_among_other_files_is_needs_human(self) -> None:
        cases = (
            ("no_marker_regular_100644", "wip commit with ask file\n", (_SRC_MOD, _ASK_ADD_100644)),
            ("done_marker_still_needs_human", "wrongly marked done\n\nCursor-Task: c3-task done\n", (_SRC_MOD, _ASK_ADD_100644)),
            ("no_marker_exec_100755", "wip commit with exec ask file\n", (_SRC_MOD, _ASK_ADD_100755)),
        )
        for label, commit_msg, diff_rows in cases:
            with self.subTest(case=label):
                ledger, ex = self._dispatch_cursor("c3-task", state_tag=f"_{label}")
                calls: List[List[str]] = []
                fake_git = self._make_fake_git(
                    lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/c3-task\n", ""),
                    commits={_SHA_A: (commit_msg, diff_rows, True)},
                    calls=calls,
                )
                cres, receipts, _ = self._collect(ledger, ex, fake_git)
                pointer = f"question in {cursor_cloud.CLOUD_ASK_FILE} on branch workro/c3-task at {_SHA_A}"
                self.assertEqual(
                    (cres.outcome, cres.reason, cres.exit_code, cres.branch, cres.commit),
                    ("needs_human", "needs_human", 20, "workro/c3-task", None),
                )
                self.assertEqual(len(receipts), 1)
                rec = receipts[0]
                self.assertEqual(
                    (rec["state"], rec["status"], rec["reason"], rec["exit_code"], rec["branch"], rec["ask_lines"]),
                    ("writer_unconfirmed", "needs_human", "needs_human", 20, "workro/c3-task", [pointer]),
                )
                self.assertNotIn("commit", rec)
                self.assertTrue(scheduler.is_needs_human_receipt(rec))
                self.assertEqual(remote_dispatch.latest_ask_lines(ledger.read_events(), "c3-task"), [pointer])
                for argv in calls:
                    self.assertNotIn("show", argv)
                    self.assertFalse(any("CLOUD_ASK" in part for part in argv), argv)
                    if "cat-file" in argv:
                        self.assertEqual(argv[argv.index("cat-file") + 1:], ["-p", _SHA_A])

    # C4 (guard): stable head ending Cursor-Task: <task> done: completed with reason pushed, as today.
    def test_c4_done_marker_completes_with_pushed(self) -> None:
        for attempt_id, expected_task in ((1, "c4-task"), (2, "c4-task-attempt-2")):
            with self.subTest(attempt_id=attempt_id):
                ledger, ex = self._dispatch_cursor("c4-task", attempt_id=attempt_id)
                branch = f"workro/{expected_task}"
                calls: List[List[str]] = []
                fake_git = self._make_fake_git(
                    lambda *a, br=branch, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{br}\n", ""),
                    commits={_SHA_A: (f"implement feature\n\nCursor-Task: {expected_task} done\n", (_SRC_MOD,), True)},
                    calls=calls,
                )
                cres, receipts, clock = self._collect(ledger, ex, fake_git)
                self.assertEqual(
                    (cres.outcome, cres.reason, cres.exit_code, cres.branch, cres.commit),
                    ("pushed", "pushed", 0, branch, _SHA_A),
                )
                self.assertEqual(clock["sleeps"], [5.0])
                self.assertEqual(len(receipts), 1)
                self.assertEqual(
                    (receipts[0]["state"], receipts[0]["status"], receipts[0]["reason"], receipts[0]["commit"]),
                    ("completed", "completed", "pushed", _SHA_A),
                )
                self.assertEqual(sum(1 for argv in calls if "fetch" in argv), 1)

    # C5: done marker naming a different task id: not completed.
    def test_c5_done_marker_for_different_task_id_not_completed(self) -> None:
        cases = (
            ("other_task_on_att1", 1, "workro/c5-task", "finish\n\nCursor-Task: other-task done\n"),
            ("missing_attempt_suffix_on_att2", 2, "workro/c5-task-attempt-2", "finish\n\nCursor-Task: c5-task done\n"),
            ("marker_not_last_line", 1, "workro/c5-task", "Cursor-Task: c5-task done\nextra trailing line\n"),
            ("other_task_ask_marker", 1, "workro/c5-task", "question\n\nCursor-Task: other-task ask\n"),
        )
        for label, attempt_id, branch, msg in cases:
            with self.subTest(case=label):
                ledger, ex = self._dispatch_cursor("c5-task", attempt_id=attempt_id, wait_timeout_s=15.0, poll_s=5.0, state_tag=f"_{label}")
                fake_git = self._make_fake_git(
                    lambda *a, br=branch, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{br}\n", ""),
                    commits={_SHA_A: (msg, (_SRC_MOD,), True)},
                )
                cres, receipts, clock = self._collect(ledger, ex, fake_git)
                self.assertEqual(
                    (cres.outcome, cres.reason, cres.exit_code, cres.commit),
                    ("timeout", "cursor_cloud_collect_timeout", 124, None),
                )
                self.assertEqual(clock["sleeps"], [5.0, 5.0, 5.0])
                self.assertEqual(len(receipts), 1)
                self.assertEqual(
                    (receipts[0]["state"], receipts[0]["status"], receipts[0]["reason"]),
                    ("retryable_failed", "backpressure", "cursor_cloud_collect_timeout"),
                )

    def test_c6_regular_ask_file_with_an_unrelated_symlink_takes_precedence(self) -> None:
        ledger, ex = self._dispatch_cursor("c6-ask-link")
        symlink = ("000000", "120000", "A", "src/link")
        fake_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex.branch}\n", ""),
            commits={_SHA_A: ("Cursor-Task: c6-ask-link done\n", (_SRC_MOD, _ASK_ADD_100644, symlink), True)},
        )
        cres, receipts, _ = self._collect(ledger, ex, fake_git)
        self.assertEqual((cres.outcome, cres.reason, cres.exit_code, cres.commit), ("needs_human", "needs_human", 20, None))
        self.assertEqual([rec["status"] for rec in receipts], ["needs_human"])

    def test_c7_publishing_base_stays_pending_then_done_head_can_be_collected(self) -> None:
        ledger, ex = self._dispatch_cursor("c7-base", wait_timeout_s=15.0)
        base_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{self.base_sha}\trefs/heads/{ex.branch}\n", ""),
            commits={self.base_sha: ("init synthetic repo\n", (), True)},
        )
        cres, receipts, clock = self._collect(ledger, ex, base_git)
        self.assertEqual(clock["now"], 115.0)
        self.assertEqual((cres.outcome, cres.reason), ("timeout", "cursor_cloud_collect_timeout"))
        self.assertEqual([rec["status"] for rec in receipts], ["backpressure"])

        done_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex.branch}\n", ""),
            commits={_SHA_A: ("Cursor-Task: c7-base done\n", (_SRC_MOD,), True)},
        )
        cres, receipts, _ = self._collect(ledger, ex, done_git, now=1700000060.0)
        self.assertEqual((cres.outcome, cres.reason, cres.commit), ("pushed", "pushed", _SHA_A))
        self.assertEqual([rec["status"] for rec in receipts], ["backpressure", "completed"])

    def test_c8_ref_moves_between_poll_and_fetch_then_done_head_can_be_collected(self) -> None:
        ledger, ex = self._dispatch_cursor("c8-moving", wait_timeout_s=10.0)
        heads = iter((_SHA_A, _SHA_B, _SHA_B))
        commits = {
            _SHA_A: ("first push\n", (_SRC_MOD,), True),
            _SHA_B: ("second push\n", (_SRC_MOD,), True),
            _SHA_C: ("Cursor-Task: c8-moving done\n", (_SRC_MOD,), True),
        }
        calls: List[List[str]] = []
        moving_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{next(heads)}\trefs/heads/{ex.branch}\n", ""),
            commits=commits,
            calls=calls,
            fetch_head=lambda: _SHA_C,
        )
        cres, receipts, clock = self._collect(ledger, ex, moving_git)
        self.assertTrue(any("fetch" in argv for argv in calls))
        self.assertEqual(clock["now"], 110.0)
        self.assertEqual((cres.outcome, cres.reason), ("timeout", "cursor_cloud_collect_timeout"))
        self.assertEqual([rec["status"] for rec in receipts], ["backpressure"])

        done_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_C}\trefs/heads/{ex.branch}\n", ""),
            commits=commits,
        )
        cres, receipts, _ = self._collect(ledger, ex, done_git, now=1700000060.0)
        self.assertEqual((cres.outcome, cres.reason, cres.commit), ("pushed", "pushed", _SHA_C))
        self.assertEqual([rec["status"] for rec in receipts], ["backpressure", "completed"])

    def test_c9_verbatim_trailing_blank_line_leaves_head_pending(self) -> None:
        ledger, ex = self._dispatch_cursor("c9-verbatim")
        message = "synthetic change\n\nCursor-Task: c9-verbatim done\n\n"
        (self.repo_dir / "src/app.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.git(self.repo_dir, "add", "src/app.py")
        self.git(self.repo_dir, "commit", "--cleanup=verbatim", "-m", message)
        sha = self.git(self.repo_dir, "rev-parse", "HEAD")
        obj = accept.default_runner(["git", "cat-file", "-p", sha], cwd=str(self.repo_dir), timeout=10.0)
        self.assertEqual(obj.returncode, 0)
        stored_message = obj.stdout.split("\n\n", 1)[1]
        self.assertEqual(stored_message, message)
        fake_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{sha}\trefs/heads/{ex.branch}\n", ""),
            commits={sha: (stored_message, (_SRC_MOD,), True)},
        )
        cres, receipts, _ = self._collect(ledger, ex, fake_git)
        self.assertEqual((cres.outcome, cres.reason), ("timeout", "cursor_cloud_collect_timeout"))
        self.assertEqual([rec["status"] for rec in receipts], ["backpressure"])

    def test_real_git_off_base_without_matching_marker_times_out_and_is_recollectable(self) -> None:
        parent_sha = self.base_sha
        self.git(self.repo_dir, "commit", "--allow-empty", "-m", "advance base")
        self.base_sha = self.git(self.repo_dir, "rev-parse", "HEAD")
        self.git(self.repo_dir, "push", str(self.bare_remote), "HEAD:refs/heads/main")

        for task, message in (
            ("off-base-unmarked", "intermediate work"),
            ("off-base-other-marker", "Cursor-Task: other-task done"),
        ):
            with self.subTest(task=task):
                ledger, ex = self._dispatch_cursor(task, wait_timeout_s=15.0)
                self.git(self.repo_dir, "checkout", "--detach", parent_sha)
                (self.repo_dir / "src/app.py").write_text("VALUE = 42\n", encoding="utf-8")
                self.git(self.repo_dir, "add", "src/app.py")
                self.git(self.repo_dir, "commit", "-m", message)
                self.git(self.repo_dir, "push", str(self.bare_remote), f"HEAD:refs/heads/{ex.branch}")

                cres, receipts, clock = self._collect(ledger, ex, None)
                self.assertEqual(
                    (cres.outcome, cres.reason, cres.exit_code, cres.commit),
                    ("timeout", "cursor_cloud_collect_timeout", 124, None),
                )
                self.assertEqual(clock["sleeps"], [5.0, 5.0, 5.0])
                self.assertEqual([rec["status"] for rec in receipts], ["backpressure"])

                self.git(self.repo_dir, "merge", "--no-ff", "-m", f"Cursor-Task: {task} done", self.base_sha)
                sha = self.git(self.repo_dir, "rev-parse", "HEAD")
                self.git(self.repo_dir, "push", str(self.bare_remote), f"HEAD:refs/heads/{ex.branch}")
                cres, receipts, _ = self._collect(ledger, ex, None, now=1700000060.0)
                self.assertEqual((cres.outcome, cres.reason, cres.commit), ("pushed", "pushed", sha))
                self.assertEqual([rec["status"] for rec in receipts], ["backpressure", "completed"])

    def test_t1_poll_and_fetch_timeouts_and_receipt_time_match_base(self) -> None:
        # At base, a stable final observation enters verification even at the deadline.
        # Receipt timing is independent of the marker-dependent outcome.
        cases = (
            ("slow-fetch", 5.0, (_SHA_A, _SHA_A), 0.0, 6.0, [
                ("ls-remote", 100.0, 5.0), ("ls-remote", 105.0, 1.0), ("fetch", 105.0, 120.0),
            ], 111.0),
            ("slow-final-ls", 15.0, (_SHA_A, _SHA_B, _SHA_A, _SHA_A), 6.0, 0.0, [
                ("ls-remote", 100.0, 15.0), ("ls-remote", 105.0, 10.0), ("ls-remote", 110.0, 5.0),
                ("ls-remote", 115.0, 1.0), ("fetch", 121.0, 120.0),
            ], 121.0),
            ("unstable-final-ls", 15.0, (_SHA_A, _SHA_B, _SHA_A, _SHA_B), 6.0, 0.0, [
                ("ls-remote", 100.0, 15.0), ("ls-remote", 105.0, 10.0), ("ls-remote", 110.0, 5.0),
                ("ls-remote", 115.0, 1.0),
            ], 121.0),
        )
        for label, wait, heads, final_ls_delay, fetch_delay, expected_calls, expected_write in cases:
            with self.subTest(case=label):
                ledger, ex = self._dispatch_cursor(f"t1-{label}", wait_timeout_s=wait, poll_s=5.0)
                fake_clock = self._fake_clock(100.0)
                clock, mono, _ = fake_clock
                calls = []
                write_times = []
                head_iter = iter(heads)

                def ls_remote(argv, *, cwd, env, timeout):
                    calls.append(("ls-remote", mono(), timeout))
                    sha = next(head_iter)
                    if len(calls) == len(heads):
                        clock["now"] += final_ls_delay
                    return exec_local.CommandResult(0, f"{sha}\trefs/heads/{ex.branch}\n", "")

                def fetch_head():
                    clock["now"] += fetch_delay
                    return heads[-1]

                fake_git = self._make_fake_git(ls_remote, commits={_SHA_A: ("wip\n", (_SRC_MOD,), True)}, fetch_head=fetch_head)

                def timed_git(argv, *, cwd, env, timeout):
                    if "fetch" in argv:
                        calls.append(("fetch", mono(), timeout))
                    return fake_git(argv, cwd=cwd, env=env, timeout=timeout)

                append = ledger.append

                def timed_append(event):
                    if event["type"] == "receipt":
                        write_times.append(mono())
                    return append(event)

                with patch.object(ledger, "append", side_effect=timed_append):
                    self._collect(ledger, ex, timed_git, fake_clock=fake_clock)

                self.assertEqual(calls, expected_calls)
                self.assertEqual(write_times, [expected_write])

    def test_intermediate_head_advances_to_done_within_same_collect(self) -> None:
        ledger, ex = self._dispatch_cursor("c6-task", wait_timeout_s=30.0, poll_s=5.0)
        seq = [
            exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/c6-task\n", ""),
            exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/c6-task\n", ""),
            exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/c6-task\n", ""),
            exec_local.CommandResult(0, f"{_SHA_B}\trefs/heads/workro/c6-task\n", ""),
            exec_local.CommandResult(0, f"{_SHA_B}\trefs/heads/workro/c6-task\n", ""),
        ]
        calls: List[List[str]] = []
        fake_git = self._make_fake_git(
            lambda *a, **kw: seq.pop(0),
            commits={
                _SHA_A: ("wip push\n", (_SRC_MOD,), True),
                _SHA_B: ("done push\n\nCursor-Task: c6-task done\n", (_SRC_MOD,), True),
            },
            calls=calls,
        )
        cres, receipts, clock = self._collect(ledger, ex, fake_git)
        self.assertEqual((cres.outcome, cres.reason, cres.commit), ("pushed", "pushed", _SHA_B))
        self.assertEqual(clock["sleeps"], [5.0, 5.0, 5.0, 5.0])
        self.assertEqual(sum(1 for argv in calls if "fetch" in argv), 2)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["commit"], _SHA_B)

    def test_symlink_cloud_ask_and_off_base_ask_fail_closed(self) -> None:
        ledger1, ex1 = self._dispatch_cursor("c7-sym", wait_timeout_s=15.0, poll_s=5.0)
        sym_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/c7-sym\n", ""),
            commits={_SHA_A: ("done\n\nCursor-Task: c7-sym done\n", (_SRC_MOD, _ASK_SYMLINK), True)},
        )
        cres1, _, _ = self._collect(ledger1, ex1, sym_git)
        self.assertEqual((cres1.outcome, cres1.reason, cres1.commit), ("failed", "cursor_link_entry", None))

        ledger2, ex2 = self._dispatch_cursor("c7-off", wait_timeout_s=15.0, poll_s=5.0)
        off_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/c7-off\n", ""),
            commits={_SHA_A: ("ask\n\nCursor-Task: c7-off ask\n", (_ASK_ADD_100644,), False)},
        )
        cres2, _, _ = self._collect(ledger2, ex2, off_git)
        self.assertEqual((cres2.outcome, cres2.reason, cres2.commit), ("failed", "cursor_head_not_descendant", None))

    def _start_status_standin(
        self,
        responder: Callable[[str, str, int], Tuple[int, Dict[str, str], bytes]],
    ) -> Tuple[int, List[Dict[str, str]]]:
        """Start a loopback status stand-in on 127.0.0.1 and record every GET request."""
        requests: List[Dict[str, str]] = []
        lock = threading.Lock()

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                auth = self.headers.get("Authorization", "")
                with lock:
                    idx = len(requests)
                    requests.append({"method": "GET", "path": self.path, "auth": auth})
                code, hdrs, body = responder(self.path, auth, idx)
                self.send_response(code)
                for k, v in hdrs.items():
                    self.send_header(k, v)
                if "Content-Length" not in hdrs:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    try:
                        self.wfile.write(body)
                    except OSError:
                        pass

            def log_message(self, fmt: str, *args: Any) -> None:
                return

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        httpd.daemon_threads = True
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()

        def _stop() -> None:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

        self.addCleanup(_stop)
        return httpd.server_address[1], requests

    def _configure_status_dispatch(
        self,
        task_id: str,
        *,
        api_base: Optional[str],
        agent_id: str = "ag_neutral_001",
        neutral_key: str = "neutral-key-alpha-9001",
        wait_timeout_s: float = 20.0,
        poll_s: float = 5.0,
        attempt_id: int = 1,
        state_tag: str = "",
    ) -> Tuple[Ledger, exec_local.ExecutionResult, Path]:
        script_path = self.root / f"status_dispatch_{task_id}_{attempt_id}{state_tag}.sh"
        assign_line = f'C_API_BASE="{api_base}"\n' if api_base is not None else ""
        script_path.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            f"{assign_line}"
            'TASK=""\n'
            'while [ "$#" -gt 0 ]; do\n'
            '  if [ "$1" = "--task" ] && [ "$#" -ge 2 ]; then TASK="$2"; shift 2; else shift; fi\n'
            "done\n"
            f'printf "agent=%s branch=workro/%s url=http://127.0.0.1/agents/%s\\n" "{agent_id}" "$TASK" "{agent_id}"\n',
            encoding="utf-8",
        )
        script_path.chmod(0o700)
        self._configure_cursor_env(
            dispatch_script=str(script_path),
            include_repos=False,
            wait_timeout_s=wait_timeout_s,
            poll_s=poll_s,
        )
        key_path = self.root / "cursor-fixture.key"
        key_path.write_text(neutral_key + "\n", encoding="utf-8")
        key_path.chmod(0o600)
        ledger = Ledger(str(self.root / f"state_{task_id}_{attempt_id}{state_tag}"))
        rec = self._make_record(
            node_id=task_id,
            task_id=task_id,
            attempt_id=attempt_id,
            fence=attempt_id,
            branch=f"workro/{remote_dispatch._cloud_task(task_id, attempt_id)}",
        )
        ex = cursor_cloud.execute_cursor_cloud(
            rec,
            placement="cursor_cloud",
            ledger=ledger,
            handover={"node": task_id, "data_level": "normal"},
            config_dir=self.config_dir,
            now=1700000000.0,
        )
        self.assertEqual(ex.status, "submitted", ex.reason)
        return ledger, ex, key_path

    # Acceptance A: done marker, then Co-authored-by line, FINISHED, same head on read after answer -> pushed.
    def test_a_trailing_coauthor_done_and_ask_with_finished_and_same_head(self) -> None:
        neutral_key = "neutral-key-alpha-9001"
        expected_auth = "Basic " + base64.b64encode((neutral_key + ":").encode("utf-8")).decode("ascii")
        agent_id = "ag_neutral_001"
        port, reqs = self._start_status_standin(
            lambda path, auth, idx: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"id": agent_id, "status": "FINISHED"}).encode("utf-8"),
            )
        )
        api_base = f"http://127.0.0.1:{port}"

        # 1. Done marker followed by one Co-authored-by line -> pushed (also verify proxy bypass on 127.0.0.1).
        for label, msg in (
            ("single_coauthor", "implement fix\n\nCursor-Task: a-done done\nCo-authored-by: Synthetic Helper\n"),
            ("mixed_case_ws_and_blanks", "implement fix\n\nCursor-Task: a-done done\n\n  CO-AUTHORED-BY : Helper One\n\tco-authored-by: Helper Two\n\n"),
        ):
            with self.subTest(case=label):
                reqs.clear()
                ledger, ex, _ = self._configure_status_dispatch(
                    "a-done", api_base=api_base, agent_id=agent_id, neutral_key=neutral_key, state_tag=f"_{label}",
                )
                ls_count = [0]
                def ls_remote(*a, **kw):
                    ls_count[0] += 1
                    return exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex.branch}\n", "")
                fake_git = self._make_fake_git(ls_remote, commits={_SHA_A: (msg, (_SRC_MOD,), True)})
                with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}):
                    cres, receipts, _ = self._collect(ledger, ex, fake_git)
                self.assertEqual((cres.outcome, cres.reason, cres.exit_code, cres.commit), ("pushed", "pushed", 0, _SHA_A))
                self.assertEqual([r["status"] for r in receipts], ["completed"])
                self.assertEqual(len(reqs), 1)
                self.assertEqual(reqs[0], {"method": "GET", "path": f"/v0/agents/{agent_id}", "auth": expected_auth})
                # Two polls to establish stability + one fresh ls-remote after FINISHED.
                self.assertEqual(ls_count[0], 3)

        # 2. Ask marker followed by Co-authored-by line + FINISHED -> needs_human.
        reqs.clear()
        ledger_ask, ex_ask, _ = self._configure_status_dispatch(
            "a-ask", api_base=api_base, agent_id=agent_id, neutral_key=neutral_key,
        )
        ask_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex_ask.branch}\n", ""),
            commits={_SHA_A: ("question\n\nCursor-Task: a-ask ask\nCo-authored-by: Synthetic Helper\n", (_SRC_MOD,), True)},
        )
        cres_ask, receipts_ask, _ = self._collect(ledger_ask, ex_ask, ask_git)
        self.assertEqual((cres_ask.outcome, cres_ask.reason, cres_ask.exit_code, cres_ask.commit), ("needs_human", "needs_human", 20, None))
        self.assertEqual([r["status"] for r in receipts_ask], ["needs_human"])
        # One answer accepts the marker; a fresh one proves the end of the writer.
        self.assertEqual(len(reqs), 2)

        # 3. Existing checks (ancestry, file modes, scope) stay enforced in full after FINISHED + same head.
        for label, rows, is_anc, exp_reason in (
            ("off_base", (_SRC_MOD,), False, "cursor_head_not_descendant"),
            ("symlink_mode", (_SRC_MOD, ("000000", "120000", "A", "src/link")), True, "cursor_link_entry"),
            ("out_of_scope", (("100644", "100644", "M", "README.md"),), True, "cursor_out_of_scope"),
        ):
            with self.subTest(gate_check=label):
                reqs.clear()
                ledger_g, ex_g, _ = self._configure_status_dispatch(
                    f"a-g-{label[:4]}", api_base=api_base, agent_id=agent_id, neutral_key=neutral_key, state_tag=f"_{label}",
                )
                task_name = ex_g.branch[len("workro/"):]
                g_git = self._make_fake_git(
                    lambda *a, br=ex_g.branch, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{br}\n", ""),
                    commits={_SHA_A: (f"work\n\nCursor-Task: {task_name} done\nCo-authored-by: Helper\n", rows, is_anc)},
                )
                cres_g, _, _ = self._collect(ledger_g, ex_g, g_git)
                self.assertEqual((cres_g.outcome, cres_g.reason, cres_g.commit), ("failed", exp_reason, None))
                self.assertEqual(len(reqs), 2 if exp_reason in ("cursor_head_not_descendant", "cursor_out_of_scope") else 1)
                rows = [ev for ev in ledger_g.read_events() if ev.get("type") in ("receipt", "worker_release", "release")]
                if exp_reason in ("cursor_head_not_descendant", "cursor_out_of_scope"):
                    self.assertEqual([ev["type"] for ev in rows], ["receipt", "worker_release", "release"])
                    self.assertEqual(rows[0]["state"], "failed")
                    self.assertTrue(all(ev["reason"] == exp_reason for ev in rows))
                else:
                    self.assertEqual([ev["type"] for ev in rows], ["receipt"])

    def test_cursor_finished_refusal_releases_and_other_states_hold(self) -> None:
        agent_id = "ag_refused_state"
        for label, status, reason, rows, descends, heads in (
            ("off_base", "FINISHED", "cursor_head_not_descendant", (_SRC_MOD,), False, (_SHA_A,)),
            ("empty", "FINISHED", "cursor_empty_change", (), True, (_SHA_A,)),
            ("out_of_scope", "FINISHED", "cursor_out_of_scope", (("100644", "100644", "M", "README.md"),), True, (_SHA_A,)),
            ("running", "RUNNING", "cursor_out_of_scope", (("100644", "100644", "M", "README.md"),), True, (_SHA_A,)),
            ("error", "error", "cursor_out_of_scope", (("100644", "100644", "M", "README.md"),), True, (_SHA_A,)),
            *((f"ended-{text.lower()}", text, "cursor_out_of_scope", (("100644", "100644", "M", "README.md"),), True, (_SHA_A,))
              for text in ("ERROR", "CANCELLED", "EXPIRED")),
        ):
            with self.subTest(case=label):
                port, requests = self._start_status_standin(
                    lambda path, auth, idx, state=status: (200, {"Content-Type": "application/json"},
                                                           json.dumps({"id": agent_id, "status": state}).encode())
                )
                ledger, ex, _ = self._configure_status_dispatch(
                    f"refused-{label}", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id, wait_timeout_s=1.0, poll_s=0.1,
                )
                heads_left = list(heads)
                def ls_remote(*args, **kwargs):
                    head = heads_left.pop(0) if heads_left else heads[-1]
                    return exec_local.CommandResult(0, f"{head}\trefs/heads/{ex.branch}\n", "")
                fake_git = self._make_fake_git(
                    ls_remote,
                    commits={_SHA_A: (f"work\n\nCursor-Task: {ex.branch.split('/')[-1]} done\n", rows, descends)},
                )
                cres, _, _ = self._collect(ledger, ex, fake_git)
                events = [ev for ev in ledger.read_events() if ev.get("type") in ("receipt", "worker_release", "release")]
                self.assertEqual(cres.reason, reason)
                expected = ["receipt"] if status != "FINISHED" or label == "moved" else ["receipt", "worker_release", "release"]
                self.assertEqual([ev["type"] for ev in events], expected)
                self.assertEqual(events[0]["state"], "failed" if len(expected) == 3 else "writer_unconfirmed")
                self.assertEqual(len(requests), 1)

    def test_cursor_question_with_proven_end_releases_files_and_seat(self) -> None:
        for label, status, before, on_answer, released in (
            ("finished", "FINISHED", _SHA_A, _SHA_A, True),
            ("moves-on-answer", "FINISHED", _SHA_A, _SHA_B, False),
            ("running", "RUNNING", _SHA_A, _SHA_A, False),
            ("raises", None, _SHA_A, _SHA_A, False),
            ("moved", "FINISHED", _SHA_B, _SHA_B, False),
            ("gone", "FINISHED", _SHA_A, "", False),
            ("unread", "FINISHED", _SHA_A, None, False),
        ):
            with self.subTest(case=label):
                task = f"ask-end-{label}"
                ledger, ex, _ = self._configure_status_dispatch(task, api_base="http://127.0.0.1:1", wait_timeout_s=1.0, poll_s=0.1)
                # The branch really moves: once while the question is inspected, once with the status answer.
                remote: Dict[str, Optional[str]] = {"head": _SHA_A}
                log: List[Tuple[str, Optional[str]]] = []

                def answer(*args, **kwargs):
                    log.append(("status", remote["head"]))
                    remote["head"] = on_answer
                    if status is None:
                        raise RuntimeError("synthetic status failure")
                    return status

                def ls_remote(*args, **kwargs):
                    head = remote["head"]
                    log.append(("read", head))
                    if head is None:
                        return exec_local.CommandResult(128, "", "read failed")
                    return exec_local.CommandResult(0, f"{head}\trefs/heads/{ex.branch}\n" if head else "", "")

                inner = self._make_fake_git(
                    ls_remote, commits={_SHA_A: (f"question\n\nCursor-Task: {task} ask\n", (_ASK_ADD_100644,), True)},
                )

                def runner(cmd, **kwargs):
                    if "cat-file" in cmd:
                        log.clear()
                        remote["head"] = before
                    return inner(cmd, **kwargs)

                with patch.object(cursor_cloud, "_fetch_cursor_agent_status", answer):
                    cres, _, _ = self._collect(ledger, ex, runner)
                # What follows the inspection, with the head of the branch at that moment.
                self.assertEqual(log, [("status", before)] + ([("read", on_answer)] if status == "FINISHED" else []))
                self.assertEqual((cres.outcome, cres.reason, cres.exit_code, cres.commit), ("needs_human", "needs_human", 20, None))
                events = ledger.read_events()
                si = max(i for i, ev in enumerate(events) if ev["type"] == "submit")
                submit, after = events[si], events[si + 1:]
                self.assertEqual([ev["type"] for ev in after], ["receipt", "worker_release"] if released else ["receipt"])
                pointer = f"question in {cursor_cloud.CLOUD_ASK_FILE} on branch {ex.branch} at {_SHA_A}"
                self.assertEqual(
                    tuple(after[0][key] for key in ("state", "status", "reason", "exit_code", "branch", "ask_lines")),
                    ("writer_unconfirmed", "needs_human", "needs_human", 20, ex.branch, [pointer]),
                )
                if released:
                    self.assertEqual((after[1]["status"], after[1]["reason"]), ("released", "needs_human"))
                    for key in ("node", "attempt", "fence", "sample_ref"):
                        self.assertEqual(after[1][key], submit[key])
                self.assertEqual(bool(host_reservations._extract_unsettled_ledger_attempts(events)), not released)
                self.assertEqual(entry_wait._writer_activity(Path(ledger.state_dir))[2], not released)
                self.assertTrue(scheduler.is_unconfirmed_writer_receipt(after[0], submit, following_events=after[1:]))
                self.assertEqual(remote_dispatch.latest_ask_lines(events, task), [pointer])

    def test_finished_ask_keeps_receipt_when_final_read_cannot_create_scratch(self) -> None:
        task = "ask-scratch"
        ledger, ex, _ = self._configure_status_dispatch(task, api_base="http://127.0.0.1:1")
        git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex.branch}\n", ""),
            commits={_SHA_A: (f"Cursor-Task: {task} ask\n", (_ASK_ADD_100644,), True)},
        )
        denied = Mock(side_effect=PermissionError)

        def finished(*args, **kwargs):
            scratch.TemporaryDirectory = denied
            return "FINISHED"

        with patch.object(cursor_cloud, "tempfile", wraps=cursor_cloud.tempfile) as scratch:
            with patch.object(cursor_cloud, "_fetch_cursor_agent_status", finished):
                cres, _, _ = self._collect(ledger, ex, git)
        denied.assert_called()
        self.assertEqual((cres.outcome, cres.reason, cres.exit_code), ("needs_human", "needs_human", 20))
        events = ledger.read_events()
        self.assertEqual([ev["type"] for ev in events[-2:]], ["submit", "receipt"])
        self.assertEqual(events[-1]["state"], "writer_unconfirmed")
        pointer = f"question in {cursor_cloud.CLOUD_ASK_FILE} on branch {ex.branch} at {_SHA_A}"
        self.assertEqual(remote_dispatch.latest_ask_lines(events, task), [pointer])
        self.assertTrue(host_reservations._extract_unsettled_ledger_attempts(events))

    def test_cursor_refusal_without_status_function_stays_unconfirmed(self) -> None:
        ledger, ex = self._dispatch_cursor("refused-no-status")
        fake_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex.branch}\n", ""),
            commits={_SHA_A: (f"work\n\nCursor-Task: {ex.branch.split('/')[-1]} done\n", (_SRC_MOD,), False)},
        )
        cres, _, _ = self._collect(ledger, ex, fake_git)
        events = [ev for ev in ledger.read_events() if ev.get("type") in ("receipt", "worker_release", "release")]
        self.assertEqual(cres.reason, "cursor_head_not_descendant")
        self.assertEqual([ev["type"] for ev in events], ["receipt"])
        self.assertEqual(events[0]["state"], "writer_unconfirmed")

    def test_failed_cursor_collect_without_a_refusal_head_stays_unconfirmed(self) -> None:
        agent_id = "ag_failed_collect"
        for status in ("FINISHED", "RUNNING", "error"):
            with self.subTest(status=status):
                port, requests = self._start_status_standin(
                    lambda path, auth, idx, value=status: (200, {"Content-Type": "application/json"},
                                                          json.dumps({"id": agent_id, "status": value}).encode())
                )
                ledger, ex, _ = self._configure_status_dispatch(
                    f"failed-collect-{status}", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id,
                    wait_timeout_s=0.2, poll_s=0.1,
                )
                fake_git = self._make_fake_git(
                    lambda *a, **kw: exec_local.CommandResult(0, "", ""), commits={},
                )
                cres, _, _ = self._collect(ledger, ex, fake_git)
                self.assertEqual(cres.outcome, "timeout")
                self.assertEqual(len(requests), 1)
                rows = [ev for ev in ledger.read_events() if ev.get("type") in ("receipt", "worker_release", "release")]
                self.assertEqual([ev["type"] for ev in rows], ["receipt"])
                self.assertEqual(rows[0]["state"], "retryable_failed")

    def test_status_read_returns_the_ended_texts_and_error_for_any_other(self) -> None:
        agent_id = "ag_status_texts"
        texts = ("FINISHED", "RUNNING", "ERROR", "CANCELLED", "EXPIRED", "PAUSED", "error", "expired", "ERROR ", "")
        port, _ = self._start_status_standin(
            lambda path, auth, idx: (200, {"Content-Type": "application/json"}, json.dumps({"id": agent_id, "status": texts[idx]}).encode())
        )
        self._configure_status_dispatch("status-texts", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id)
        seen = [cursor_cloud._fetch_cursor_agent_status(f"http://127.0.0.1:{port}", agent_id, config_dir=self.config_dir, repo_roots=(), state_roots=())
                for _ in texts]
        self.assertEqual(seen, [*texts[:5], *["error"] * 5])

    def test_cursor_failed_head_read_after_finished_does_not_release(self) -> None:
        agent_id = "ag_head_read_failure"
        port, requests = self._start_status_standin(
            lambda path, auth, idx: (200, {"Content-Type": "application/json"},
                                    json.dumps({"id": agent_id, "status": "FINISHED"}).encode())
        )
        ledger, ex, _ = self._configure_status_dispatch(
            "head-read-failure", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id,
            wait_timeout_s=2.0, poll_s=0.1,
        )
        reads = [_SHA_A, _SHA_A]

        def ls_remote(*args, **kwargs):
            if reads:
                head = reads.pop(0)
                return exec_local.CommandResult(0, f"{head}\trefs/heads/{ex.branch}\n", "")
            return exec_local.CommandResult(128, "", "read failed")

        fake_git = self._make_fake_git(
            ls_remote,
            commits={_SHA_A: (f"work\n\nCursor-Task: {ex.branch.split('/')[-1]} done\n",
                              (("100644", "100644", "M", "README.md"),), True)},
        )
        cres, _, _ = self._collect(ledger, ex, fake_git)
        rows = [ev for ev in ledger.read_events() if ev.get("type") in ("receipt", "worker_release", "release")]
        self.assertEqual((cres.outcome, cres.reason), ("failed", "cursor_out_of_scope"))
        self.assertEqual([ev["type"] for ev in rows], ["receipt"])
        self.assertEqual(rows[0]["state"], "writer_unconfirmed")
        self.assertEqual(len(requests), 1)

    def test_cursor_refusal_with_moved_head_after_finished_stays_unconfirmed(self) -> None:
        agent_id = "ag_refused_moved"
        port, _ = self._start_status_standin(
            lambda path, auth, idx: (200, {"Content-Type": "application/json"},
                                    json.dumps({"id": agent_id, "status": "FINISHED"}).encode())
        )
        ledger, ex, _ = self._configure_status_dispatch(
            "refused-moved", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id, wait_timeout_s=1.0, poll_s=0.1,
        )
        heads = [_SHA_A, _SHA_A, _SHA_B]
        fake_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{heads.pop(0) if heads else _SHA_B}\trefs/heads/{ex.branch}\n", ""),
            commits={_SHA_A: (f"work\n\nCursor-Task: {ex.branch.split('/')[-1]} done\n", (_SRC_MOD,), False)},
        )
        cres, _, _ = self._collect(ledger, ex, fake_git)
        events = [ev for ev in ledger.read_events() if ev.get("type") in ("receipt", "worker_release", "release")]
        self.assertEqual(cres.reason, "cursor_head_not_descendant")
        self.assertEqual([ev["type"] for ev in events], ["receipt"])
        self.assertEqual(events[0]["state"], "writer_unconfirmed")
        self.assertEqual(heads, [])

    def test_finished_off_base_push_with_real_bare_repo_is_released(self) -> None:
        agent_id = "ag_real_bare"
        port, requests = self._start_status_standin(
            lambda path, auth, idx: (200, {"Content-Type": "application/json"},
                                    json.dumps({"id": agent_id, "status": "FINISHED"}).encode())
        )
        parent = self.base_sha
        (self.repo_dir / "src/app.py").write_text("BASE_ADVANCE = True\n", encoding="utf-8")
        self.git(self.repo_dir, "add", "src/app.py")
        self.git(self.repo_dir, "commit", "-qm", "advance base")
        self.base_sha = self.git(self.repo_dir, "rev-parse", "HEAD").strip()
        self.git(self.repo_dir, "push", "-q", str(self.bare_remote), "HEAD:refs/heads/main")
        ledger, ex, _ = self._configure_status_dispatch(
            "real-off-base", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id, wait_timeout_s=5.0, poll_s=0.1,
        )
        self.git(self.repo_dir, "checkout", "-q", "--detach", parent)
        (self.repo_dir / "src/app.py").write_text("REFUSED_CHANGE = True\n", encoding="utf-8")
        self.git(self.repo_dir, "add", "src/app.py")
        self.git(self.repo_dir, "commit", "-qm", f"work\n\nCursor-Task: {ex.branch.split('/')[-1]} done")
        bad_head = self.git(self.repo_dir, "rev-parse", "HEAD").strip()
        self.assertEqual(self.git(self.repo_dir, "rev-parse", "HEAD^").strip(), parent)
        self.git(self.repo_dir, "push", "-q", str(self.bare_remote), f"HEAD:refs/heads/{ex.branch}")
        cres = cursor_cloud.collect_cursor_cloud(
            ex, ledger=ledger, config_dir=self.config_dir, now=1700000010.0, timeout_s=2.0, poll_s=0.1,
            sleep_fn=lambda _: None, monotonic_fn=lambda: 100.0,
        )
        rows = [ev for ev in ledger.read_events() if ev.get("type") in ("receipt", "worker_release", "release")]
        self.assertEqual((cres.outcome, cres.reason), ("failed", "cursor_head_not_descendant"))
        self.assertEqual([ev["type"] for ev in rows], ["receipt", "worker_release", "release"])
        self.assertEqual(rows[0]["reason"], "cursor_head_not_descendant")
        self.assertEqual(self.git(self.repo_dir, "--git-dir", str(self.bare_remote), "rev-parse", f"refs/heads/{ex.branch}"), bad_head)
        self.assertEqual(len(requests), 1)

    # Acceptance B: RUNNING leaves pending; later FINISHED on same unchanged head collects; status asked again.
    def test_b_running_then_finished_asks_again_on_unchanged_head(self) -> None:
        agent_id = "ag_neutral_002"
        statuses = ["RUNNING", "RUNNING", "FINISHED"]
        port, reqs = self._start_status_standin(
            lambda path, auth, idx: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"id": agent_id, "status": statuses[min(idx, len(statuses) - 1)]}).encode("utf-8"),
            )
        )
        ledger, ex, _ = self._configure_status_dispatch(
            "b-run", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id, wait_timeout_s=30.0, poll_s=5.0,
        )
        calls: List[List[str]] = []
        fake_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex.branch}\n", ""),
            commits={_SHA_A: ("work\n\nCursor-Task: b-run done\nCo-authored-by: Synthetic Helper\n", (_SRC_MOD,), True)},
            calls=calls,
        )
        cres, receipts, clock = self._collect(ledger, ex, fake_git)
        self.assertEqual((cres.outcome, cres.reason, cres.commit), ("pushed", "pushed", _SHA_A))
        self.assertEqual([r["status"] for r in receipts], ["completed"])
        self.assertEqual(len(reqs), 3)
        self.assertEqual(clock["sleeps"], [5.0, 5.0, 5.0])
        # Initial inspection fetch + final verification fetch only (no redundant fetch on RUNNING polls).
        self.assertEqual(sum(1 for argv in calls if "fetch" in argv), 2)

    # Acceptance C: head moves between FINISHED answer and fresh read -> discarded, not collected on old answer.
    def test_c_head_moves_after_finished_discards_answer(self) -> None:
        agent_id = "ag_neutral_003"
        # Subtest 1: FINISHED on _SHA_A, fresh read sees _SHA_B; next poll status returns RUNNING -> not collected on old FINISHED.
        statuses_1 = ["FINISHED", "RUNNING", "RUNNING", "RUNNING"]
        port1, reqs1 = self._start_status_standin(
            lambda path, auth, idx: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"id": agent_id, "status": statuses_1[min(idx, len(statuses_1) - 1)]}).encode("utf-8"),
            )
        )
        ledger1, ex1, _ = self._configure_status_dispatch(
            "c-move1", api_base=f"http://127.0.0.1:{port1}", agent_id=agent_id, wait_timeout_s=15.0, poll_s=5.0,
        )
        ls_seq1 = [_SHA_A, _SHA_A, _SHA_B, _SHA_B, _SHA_B]
        fake_git1 = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{ls_seq1.pop(0) if ls_seq1 else _SHA_B}\trefs/heads/{ex1.branch}\n", ""),
            commits={
                _SHA_A: ("v1\n\nCursor-Task: c-move1 done\nCo-authored-by: Helper\n", (_SRC_MOD,), True),
                _SHA_B: ("v2\n\nCursor-Task: c-move1 done\nCo-authored-by: Helper\n", (_SRC_MOD,), True),
            },
        )
        cres1, _, _ = self._collect(ledger1, ex1, fake_git1)
        self.assertEqual((cres1.outcome, cres1.reason, cres1.commit), ("timeout", "cursor_cloud_collect_timeout", None))
        self.assertGreaterEqual(len(reqs1), 2)

        # Subtest 2: FINISHED on _SHA_A, fresh read sees _SHA_B; later FINISHED + fresh read _SHA_B collects _SHA_B.
        port2, reqs2 = self._start_status_standin(
            lambda path, auth, idx: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"id": agent_id, "status": "FINISHED"}).encode("utf-8"),
            )
        )
        ledger2, ex2, _ = self._configure_status_dispatch(
            "c-move2", api_base=f"http://127.0.0.1:{port2}", agent_id=agent_id, wait_timeout_s=30.0, poll_s=5.0,
        )
        ls_seq2 = [_SHA_A, _SHA_A, _SHA_B, _SHA_B, _SHA_B]
        fake_git2 = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{ls_seq2.pop(0) if ls_seq2 else _SHA_B}\trefs/heads/{ex2.branch}\n", ""),
            commits={
                _SHA_A: ("v1\n\nCursor-Task: c-move2 done\nCo-authored-by: Helper\n", (_SRC_MOD,), True),
                _SHA_B: ("v2\n\nCursor-Task: c-move2 done\nCo-authored-by: Helper\n", (_SRC_MOD,), True),
            },
        )
        cres2, _, _ = self._collect(ledger2, ex2, fake_git2)
        self.assertEqual((cres2.outcome, cres2.reason, cres2.commit), ("pushed", "pushed", _SHA_B))
        self.assertEqual(len(reqs2), 2)

    # Acceptance D: done marker followed by any non-blank non-Co-authored-by line never counts even when FINISHED.
    def test_d_non_coauthor_line_after_marker_never_counts(self) -> None:
        agent_id = "ag_neutral_004"
        port, reqs = self._start_status_standin(
            lambda path, auth, idx: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"id": agent_id, "status": "FINISHED"}).encode("utf-8"),
            )
        )
        cases = (
            ("other_trailer", "Cursor-Task: d-bad done\nSigned-off-by: Synthetic\n"),
            ("prose_mention", "Cursor-Task: d-bad done\nMentioning Co-authored-by: Helper in prose\n"),
            ("missing_colon", "Cursor-Task: d-bad done\nCo-authored-by Helper\n"),
            ("line_then_coauthor", "Cursor-Task: d-bad done\nextra line\nCo-authored-by: Helper\n"),
        )
        for label, msg in cases:
            with self.subTest(case=label):
                reqs.clear()
                ledger, ex, _ = self._configure_status_dispatch(
                    "d-bad", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id,
                    wait_timeout_s=300.0, poll_s=15.0, state_tag=f"_{label}",
                )
                fake_git = self._make_fake_git(
                    lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex.branch}\n", ""),
                    commits={_SHA_A: (msg, (_SRC_MOD,), True)},
                )
                cres, receipts, clock = self._collect(ledger, ex, fake_git)
                self.assertEqual((cres.outcome, cres.reason, cres.exit_code, cres.commit), ("timeout", "cursor_finished_without_marker", 124, None))
                self.assertEqual(clock["now"], 175.0)  # 100 + 15 (stability) + 60 (grace)
                self.assertEqual(len(reqs), 1)
                self.assertEqual(receipts[-1]["reason"], "cursor_finished_without_marker")

    # Acceptance E: another task's marker followed by Co-authored-by never counts even when FINISHED.
    def test_e_other_task_marker_with_coauthor_never_counts(self) -> None:
        agent_id = "ag_neutral_005"
        port, reqs = self._start_status_standin(
            lambda path, auth, idx: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"id": agent_id, "status": "FINISHED"}).encode("utf-8"),
            )
        )
        for label, msg in (
            ("other_done", "Cursor-Task: other-task done\nCo-authored-by: Helper\n"),
            ("other_ask", "Cursor-Task: other-task ask\nCo-authored-by: Helper\n"),
        ):
            with self.subTest(case=label):
                reqs.clear()
                ledger, ex, _ = self._configure_status_dispatch(
                    "e-own", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id,
                    wait_timeout_s=300.0, poll_s=15.0, state_tag=f"_{label}",
                )
                fake_git = self._make_fake_git(
                    lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex.branch}\n", ""),
                    commits={_SHA_A: (msg, (_SRC_MOD,), True)},
                )
                cres, _, clock = self._collect(ledger, ex, fake_git)
                self.assertEqual((cres.outcome, cres.reason, cres.exit_code, cres.commit), ("timeout", "cursor_finished_without_marker", 124, None))
                self.assertEqual(clock["now"], 175.0)
                self.assertEqual(len(reqs), 1)

    # Acceptance F: FINISHED without marker polls 60s -> cursor_finished_without_marker; re-collect works; arrival within 60s collects.
    def test_f_finished_without_marker_60s_grace_recollect_and_late_arrival(self) -> None:
        agent_id = "ag_neutral_006"
        port, reqs = self._start_status_standin(
            lambda path, auth, idx: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"id": agent_id, "status": "FINISHED"}).encode("utf-8"),
            )
        )
        # 1. Polls for 60 more seconds (not full 600s wait_timeout_s), ends as backpressure, and later collect works.
        ledger, ex, _ = self._configure_status_dispatch(
            "f-grace", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id, wait_timeout_s=600.0, poll_s=15.0,
        )
        wip_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex.branch}\n", ""),
            commits={_SHA_A: ("wip without marker\n", (_SRC_MOD,), True)},
        )
        cres, receipts, clock = self._collect(ledger, ex, wip_git)
        self.assertEqual((cres.outcome, cres.reason, cres.exit_code, cres.commit), ("timeout", "cursor_finished_without_marker", 124, None))
        # t=100 first poll, t=115 stable + FINISHED -> +60s = 175.0 (4 sleeps of 15s after FINISHED).
        self.assertEqual(clock["now"], 175.0)
        self.assertEqual(clock["sleeps"], [15.0, 15.0, 15.0, 15.0, 15.0])
        self.assertEqual(len(receipts), 1)
        self.assertEqual(
            (receipts[0]["state"], receipts[0]["status"], receipts[0]["exit_code"], receipts[0]["reason"]),
            ("retryable_failed", "backpressure", 124, "cursor_finished_without_marker"),
        )
        # The later collect must still query this attempt after a newer submit.
        submit = next(ev for ev in ledger.read_events() if ev["type"] == "submit")
        ledger.append(dict(submit, attempt=2, fence=2, branch="workro/f-grace-2",
                           sample_ref="ag_next_attempt", timestamp=1700000100.0))
        reqs.clear()
        later_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_B}\trefs/heads/{ex.branch}\n", ""),
            commits={_SHA_B: ("done\n\nCursor-Task: f-grace done\nCo-authored-by: Helper\n", (_SRC_MOD,), True)},
        )
        cres2, receipts2, _ = self._collect(ledger, ex, later_git, now=1700000200.0)
        self.assertEqual((cres2.outcome, cres2.reason, cres2.exit_code, cres2.commit), ("pushed", "pushed", 0, _SHA_B))
        self.assertEqual([r["status"] for r in receipts2], ["backpressure", "completed"])
        self.assertEqual([req["path"] for req in reqs], [f"/v0/agents/{agent_id}"])

        # 2. A last-line marker arrives between the penultimate and final grace polls.
        reqs.clear()
        ledger_arr, ex_arr, _ = self._configure_status_dispatch(
            "f-arr-last", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id, wait_timeout_s=600.0, poll_s=15.0,
        )
        self.git(self.bare_remote, "update-ref", f"refs/heads/{ex_arr.branch}", self.base_sha)
        clock_arr, mono, sleep = self._fake_clock(0.0)
        delivered = []

        def push_during_sleep(dt):
            if mono() < 65.0 <= mono() + dt:
                delivered.append(self._make_clone_and_push(ex_arr.branch, files={"src/app.py": "VALUE = 2\n"}))
            sleep(dt)

        cres_arr, _, _ = self._collect(ledger_arr, ex_arr, None, fake_clock=(clock_arr, mono, push_during_sleep))
        self.assertEqual((cres_arr.outcome, cres_arr.reason), ("pushed", "pushed"))
        self.assertEqual(delivered, [cres_arr.commit])
        self.assertEqual(mono(), 75.0)
        self.assertEqual(len(reqs), 2)

        # 3. A trailing-Co-authored-by marker arriving within the 60s window requires a fresh FINISHED + head read.
        reqs.clear()
        ledger_tr, ex_tr, _ = self._configure_status_dispatch(
            "f-arr-tr", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id, wait_timeout_s=600.0, poll_s=15.0,
        )
        tr_seq = [_SHA_A, _SHA_A, _SHA_B, _SHA_B, _SHA_B]
        tr_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{tr_seq.pop(0) if tr_seq else _SHA_B}\trefs/heads/{ex_tr.branch}\n", ""),
            commits={
                _SHA_A: ("wip\n", (_SRC_MOD,), True),
                _SHA_B: ("done\n\nCursor-Task: f-arr-tr done\nCo-authored-by: Helper\n", (_SRC_MOD,), True),
            },
        )
        cres_tr, _, _ = self._collect(ledger_tr, ex_tr, tr_git)
        self.assertEqual((cres_tr.outcome, cres_tr.reason, cres_tr.commit), ("pushed", "pushed", _SHA_B))
        self.assertEqual(len(reqs), 2)

    # Acceptance G: status failures/timeouts/redirects/unknowns/wrong-id keep pending & re-ask; mismatched ledger/script makes zero requests.
    def test_g_status_errors_retry_and_ledger_or_script_mismatch_makes_no_request(self) -> None:
        self.assertEqual(cursor_cloud._CURSOR_STATUS_TIMEOUT_S, 5.0)
        agent_id = "ag_neutral_007"
        redirect_hits = [0]
        timeout_release = threading.Event()
        self.addCleanup(timeout_release.set)

        mode = ["500"]
        def responder(path: str, auth: str, idx: int) -> Tuple[int, Dict[str, str], bytes]:
            if path == "/redirect-target":
                redirect_hits[0] += 1
                return 200, {"Content-Type": "application/json"}, json.dumps({"id": agent_id, "status": "FINISHED"}).encode("utf-8")
            m = mode[0]
            if m == "500":
                return 500, {"Content-Type": "application/json"}, b'{"error":"boom"}'
            if m == "redirect":
                return 302, {"Location": "/redirect-target"}, b""
            if m == "unknown_word":
                return 200, {"Content-Type": "application/json"}, json.dumps({"id": agent_id, "status": "STOPPED"}).encode("utf-8")
            if m == "other_id":
                return 200, {"Content-Type": "application/json"}, json.dumps({"id": "ag_other_999", "status": "FINISHED"}).encode("utf-8")
            if m == "non_json":
                return 200, {"Content-Type": "text/plain"}, b"not json at all"
            if m == "bad_types":
                return 200, {"Content-Type": "application/json"}, json.dumps({"id": 123, "status": True}).encode("utf-8")
            if m == "oversize":
                return 200, {"Content-Type": "application/json"}, b" " * ((1 << 20) + 16)
            if m == "timeout":
                timeout_release.wait(timeout=2.0)
                return 200, {"Content-Type": "application/json"}, json.dumps({"id": agent_id, "status": "FINISHED"}).encode("utf-8")
            return 500, {}, b""

        port, reqs = self._start_status_standin(responder)
        for case_mode in ("500", "redirect", "unknown_word", "other_id", "non_json", "bad_types", "oversize", "timeout"):
            with self.subTest(api_error=case_mode):
                mode[0] = case_mode
                reqs.clear()
                redirect_hits[0] = 0
                ledger, ex, _ = self._configure_status_dispatch(
                    "g-err", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id,
                    wait_timeout_s=15.0, poll_s=5.0, state_tag=f"_{case_mode}",
                )
                fake_git = self._make_fake_git(
                    lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex.branch}\n", ""),
                    commits={_SHA_A: ("work\n\nCursor-Task: g-err done\nCo-authored-by: Helper\n", (_SRC_MOD,), True)},
                )
                timeout_patch = patch.object(cursor_cloud, "_CURSOR_STATUS_TIMEOUT_S", 0.05) if case_mode == "timeout" else patch.object(cursor_cloud, "_CURSOR_STATUS_TIMEOUT_S", 5.0)
                with timeout_patch:
                    cres, receipts, clock = self._collect(ledger, ex, fake_git)
                self.assertEqual((cres.outcome, cres.reason, cres.exit_code), ("timeout", "cursor_cloud_collect_timeout", 124))
                self.assertEqual(clock["sleeps"], [5.0, 5.0, 5.0])
                self.assertEqual(receipts[-1]["reason"], "cursor_cloud_collect_timeout")
                self.assertEqual(redirect_hits[0], 0)
                # Polls at t=105, 110, 115 all re-ask even though head did not change.
                self.assertEqual(len(reqs), 3)

        # Transport error (closed loopback port) and unreadable/bad-mode key file are API errors, not refusals.
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
        sock.close()
        ledger_tr, ex_tr, _ = self._configure_status_dispatch(
            "g-conn", api_base=f"http://127.0.0.1:{closed_port}", agent_id=agent_id, wait_timeout_s=10.0, poll_s=5.0,
        )
        fake_git_tr = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex_tr.branch}\n", ""),
            commits={_SHA_A: ("work\n\nCursor-Task: g-conn done\nCo-authored-by: Helper\n", (_SRC_MOD,), True)},
        )
        cres_tr, _, _ = self._collect(ledger_tr, ex_tr, fake_git_tr)
        self.assertEqual((cres_tr.outcome, cres_tr.reason), ("timeout", "cursor_cloud_collect_timeout"))

        # Missing or bad-mode key file: API error (pending as today, zero HTTP requests opened).
        for bad_key in ("missing", "mode_644"):
            with self.subTest(bad_key=bad_key):
                reqs.clear()
                mode[0] = "500"
                ledger_k, ex_k, key_path = self._configure_status_dispatch(
                    "g-key", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id,
                    wait_timeout_s=10.0, poll_s=5.0, state_tag=f"_{bad_key}",
                )
                if bad_key == "missing":
                    key_path.unlink()
                else:
                    key_path.chmod(0o644)
                fake_git_k = self._make_fake_git(
                    lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex_k.branch}\n", ""),
                    commits={_SHA_A: ("work\n\nCursor-Task: g-key done\nCo-authored-by: Helper\n", (_SRC_MOD,), True)},
                )
                cres_k, _, _ = self._collect(ledger_k, ex_k, fake_git_k)
                self.assertEqual((cres_k.outcome, cres_k.reason), ("timeout", "cursor_cloud_collect_timeout"))
                self.assertEqual(reqs, [])

        # Ledger holding only a submit with different attempt, fence, branch, invalid id, or empty ledger -> zero requests.
        port_fin, reqs_fin = self._start_status_standin(
            lambda path, auth, idx: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"id": agent_id, "status": "FINISHED"}).encode("utf-8"),
            )
        )
        for label, sub_override in (
            ("no_submit", None),
            ("other_attempt", {"attempt": 2}),
            ("other_fence", {"fence": 9}),
            ("other_branch", {"branch": "workro/other-branch"}),
            ("invalid_agent_id", {"sample_ref": "bad..id"}),
        ):
            with self.subTest(ledger_case=label):
                reqs_fin.clear()
                submitted, ex_base, _ = self._configure_status_dispatch(
                    "g-led", api_base=f"http://127.0.0.1:{port_fin}", agent_id=agent_id,
                    wait_timeout_s=10.0, poll_s=5.0, state_tag=f"_{label}",
                )
                led_m = Ledger(str(self.root / f"state_g_led_only_{label}"))
                if sub_override is not None:
                    ev = next(ev for ev in submitted.read_events() if ev["type"] == "submit")
                    led_m.append({**ev, **sub_override})
                fake_git_m = self._make_fake_git(
                    lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/g-led\n", ""),
                    commits={_SHA_A: ("work\n\nCursor-Task: g-led done\nCo-authored-by: Helper\n", (_SRC_MOD,), True)},
                )
                cres_m, _, _ = self._collect(led_m, ex_base, fake_git_m, owned_files=["src/app.py"])
                self.assertEqual((cres_m.outcome, cres_m.reason), ("timeout", "cursor_cloud_collect_timeout"))
                self.assertEqual(reqs_fin, [])

        # Dispatch script without C_API_BASE or with invalid URL (non-http, userinfo) -> zero requests.
        for label, bad_base in (
            ("no_assign", None),
            ("userinfo", f"http://user:pw@127.0.0.1:{port_fin}"),
            ("ftp_scheme", f"ftp://127.0.0.1:{port_fin}"),
            ("extra_path", f"http://127.0.0.1:{port_fin}/prefix"),
            ("empty_query", f"http://127.0.0.1:{port_fin}?"),
            ("empty_fragment", f"http://127.0.0.1:{port_fin}#"),
            ("broken_ipv6", "http://[::1"),
        ):
            with self.subTest(bad_base=label):
                reqs_fin.clear()
                ledger_b, ex_b, _ = self._configure_status_dispatch(
                    "g-base", api_base=bad_base, agent_id=agent_id,
                    wait_timeout_s=10.0, poll_s=5.0, state_tag=f"_{label}",
                )
                fake_git_b = self._make_fake_git(
                    lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex_b.branch}\n", ""),
                    commits={_SHA_A: ("work\n\nCursor-Task: g-base done\nCo-authored-by: Helper\n", (_SRC_MOD,), True)},
                )
                cres_b, _, _ = self._collect(ledger_b, ex_b, fake_git_b)
                self.assertEqual((cres_b.outcome, cres_b.reason), ("timeout", "cursor_cloud_collect_timeout"))
                valid_git = self._make_fake_git(
                    lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_B}\trefs/heads/{ex_b.branch}\n", ""),
                    commits={_SHA_B: ("work\n\nCursor-Task: g-base done\n", (_SRC_MOD,), True)},
                )
                cres_valid, _, _ = self._collect(ledger_b, ex_b, valid_git)
                self.assertEqual((cres_valid.outcome, cres_valid.commit), ("pushed", _SHA_B))
                self.assertEqual(reqs_fin, [])

    def test_malformed_status_reply_retries_same_head_then_accepts_complete_json(self) -> None:
        agent_id = "ag_neutral_001"
        finished = json.dumps({"id": agent_id, "status": "FINISHED"}).encode()
        # Also exercise the echo scan on a valid deeply nested response.
        nested = finished[:-1] + b',"extra":' + b'[' * 550 + b'0' + b']' * 550 + b'}'
        cases = (
            ("non_ascii_id", {}, json.dumps({"id": "caf\u00e9", "status": "FINISHED"}).encode()),
            ("short_body", {"Content-Length": str(len(finished) + 4), "Connection": "close"}, finished),
            ("non_json_number", {}, finished[:-1] + b',"usage":NaN}'),
            ("deep_invalid_json", {}, b'[' * 10000),
            ("oversize", {}, finished.ljust((1 << 20) + 1)),
        )
        for label, headers, malformed in cases:
            with self.subTest(response=label):
                port, requests = self._start_status_standin(
                    lambda path, auth, idx: (200, headers, malformed) if idx == 0 else (200, {}, nested)
                )
                ledger, ex, _ = self._configure_status_dispatch(
                    "g-retry", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id, state_tag=f"_{label}",
                )
                git = self._make_fake_git(
                    lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex.branch}\n", ""),
                    commits={_SHA_A: ("work\n\nCursor-Task: g-retry done\nCo-authored-by: Helper\n", (_SRC_MOD,), True)},
                )
                result, _, clock = self._collect(ledger, ex, git)
                self.assertEqual((result.outcome, result.commit), ("pushed", _SHA_A))
                self.assertEqual(clock["sleeps"], [5.0, 5.0])
                self.assertEqual([r["path"] for r in requests], [f"/v0/agents/{agent_id}"] * 2)

    # Acceptance H: key and its Basic encoding never appear in argv, log, ledger, or error text; echoed secret is API error.
    def test_h_key_and_basic_encoding_never_leak_and_echo_is_api_error(self) -> None:
        neutral_key = "neutral-key-secret-7788"
        b64_key = base64.b64encode((neutral_key + ":").encode("utf-8")).decode("ascii")
        agent_id = "ag_neutral_008"
        echo_mode = ["plain"]

        def responder(path: str, auth: str, idx: int) -> Tuple[int, Dict[str, str], bytes]:
            if echo_mode[0] == "plain":
                return 200, {"Content-Type": "application/json"}, json.dumps({"id": agent_id, "status": "FINISHED", "note": neutral_key}).encode("utf-8")
            if echo_mode[0] == "b64":
                return 200, {"Content-Type": "application/json"}, json.dumps({"id": agent_id, "status": "FINISHED", "note": b64_key}).encode("utf-8")
            return 500, {"Content-Type": "text/plain"}, f"err {neutral_key} {b64_key}".encode("utf-8")

        port, reqs = self._start_status_standin(responder)
        for label in ("plain", "b64", "http500"):
            with self.subTest(echo_case=label):
                echo_mode[0] = label
                reqs.clear()
                ledger, ex, _ = self._configure_status_dispatch(
                    "h-sec", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id,
                    neutral_key=neutral_key, wait_timeout_s=10.0, poll_s=5.0, state_tag=f"_{label}",
                )
                git_argvs: List[List[str]] = []
                fake_git = self._make_fake_git(
                    lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex.branch}\n", ""),
                    commits={_SHA_A: ("work\n\nCursor-Task: h-sec done\nCo-authored-by: Helper\n", (_SRC_MOD,), True)},
                    calls=git_argvs,
                )
                out_buf, err_buf = io.StringIO(), io.StringIO()
                with redirect_stdout(out_buf), redirect_stderr(err_buf):
                    cres, _, _ = self._collect(ledger, ex, fake_git)
                # Echoed key or b64 must be treated as API error (NOT collected as FINISHED).
                self.assertEqual((cres.outcome, cres.reason), ("timeout", "cursor_cloud_collect_timeout"))
                self.assertGreaterEqual(len(reqs), 1)
                raw_ledger = (Path(ledger.state_dir) / "ledger.jsonl").read_text(encoding="utf-8")
                argv_blob = "\n".join(" ".join(a) for a in git_argvs)
                result_blob = repr(cres)
                for blob in (argv_blob, out_buf.getvalue(), err_buf.getvalue(), raw_ledger, result_blob):
                    self.assertNotIn(neutral_key, blob)
                    self.assertNotIn(b64_key, blob)

    # Acceptance I: a last-line marker needs no request to be recognised; done waits for FINISHED, ask proves the end once.
    def test_i_last_line_marker_makes_zero_requests(self) -> None:
        agent_id = "ag_neutral_009"
        port, reqs = self._start_status_standin(
            lambda path, auth, idx: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"id": agent_id, "status": "FINISHED"}).encode("utf-8"),
            )
        )
        for label, suffix, exp_outcome, remove_key, expected_requests in (
            ("done_last_line", "done", "pushed", False, 1),
            ("ask_last_line", "ask", "needs_human", False, 1),
            ("done_missing_key", "done", "timeout", True, 0),
        ):
            with self.subTest(case=label):
                reqs.clear()
                ledger, ex, key_path = self._configure_status_dispatch(
                    "i-last", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id, state_tag=f"_{label}",
                )
                if remove_key:
                    key_path.unlink()
                fake_git = self._make_fake_git(
                    lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex.branch}\n", ""),
                    commits={_SHA_A: (f"work\n\nCursor-Task: i-last {suffix}\n", (_SRC_MOD,), True)},
                )
                cres, _, _ = self._collect(ledger, ex, fake_git)
                self.assertEqual(cres.outcome, exp_outcome)
                self.assertEqual(len(reqs), expected_requests)
                if exp_outcome == "timeout":
                    receipt = next(ev for ev in ledger.read_events() if ev.get("type") == "receipt")
                    self.assertEqual(receipt["status"], "backpressure")

    def test_cursor_completed_candidate_waits_for_finished(self) -> None:
        agent_id = "ag_candidate_running"
        port, requests = self._start_status_standin(
            lambda path, auth, idx: (200, {"Content-Type": "application/json"},
                                    json.dumps({"id": agent_id, "status": "RUNNING"}).encode())
        )
        ledger, ex, _ = self._configure_status_dispatch(
            "candidate-running", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id,
            wait_timeout_s=3.0, poll_s=1.0,
        )
        fake_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex.branch}\n", ""),
            commits={_SHA_A: (f"work\n\nCursor-Task: {ex.branch.split('/')[-1]} done\n", (_SRC_MOD,), True)},
        )
        cres, receipts, _ = self._collect(ledger, ex, fake_git)
        self.assertEqual((cres.outcome, cres.reason), ("timeout", "cursor_cloud_collect_timeout"))
        self.assertEqual([receipt["status"] for receipt in receipts], ["backpressure"])
        self.assertNotIn("commit", receipts[-1])
        self.assertGreaterEqual(len(requests), 2)

    def test_cursor_error_then_finished_collects_completed_commit(self) -> None:
        agent_id = "ag_error_finished"
        statuses = ("error", "FINISHED")
        port, requests = self._start_status_standin(
            lambda path, auth, idx: (200, {"Content-Type": "application/json"},
                                    json.dumps({"id": agent_id, "status": statuses[min(idx, 1)]}).encode())
        )
        ledger, ex, _ = self._configure_status_dispatch(
            "error-finished", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id,
            wait_timeout_s=8.0, poll_s=1.0,
        )
        fake_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{ex.branch}\n", ""),
            commits={_SHA_A: (f"work\n\nCursor-Task: {ex.branch.split('/')[-1]} done\n", (_SRC_MOD,), True)},
        )
        cres, receipts, _ = self._collect(ledger, ex, fake_git)
        self.assertEqual((cres.outcome, cres.commit), ("pushed", _SHA_A))
        self.assertEqual(receipts[-1]["status"], "completed")
        self.assertEqual(len(requests), 2)

    def test_cursor_head_moves_between_finished_and_fresh_read(self) -> None:
        agent_id = "ag_head_moves_after_finished"
        port, requests = self._start_status_standin(
            lambda path, auth, idx: (200, {"Content-Type": "application/json"},
                                    json.dumps({"id": agent_id, "status": "FINISHED"}).encode())
        )
        ledger, ex, _ = self._configure_status_dispatch(
            "head-moves-after-finished", api_base=f"http://127.0.0.1:{port}", agent_id=agent_id,
            wait_timeout_s=12.0, poll_s=1.0,
        )
        heads = iter((_SHA_A, _SHA_A, _SHA_B, _SHA_B, _SHA_B))
        fake_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{next(heads, _SHA_B)}\trefs/heads/{ex.branch}\n", ""),
            commits={
                _SHA_A: (f"first\n\nCursor-Task: {ex.branch.split('/')[-1]} done\n", (_SRC_MOD,), True),
                _SHA_B: (f"amended\n\nCursor-Task: {ex.branch.split('/')[-1]} done\n", (_SRC_MOD,), True),
            },
        )
        cres, receipts, _ = self._collect(ledger, ex, fake_git)
        self.assertEqual((cres.outcome, cres.commit), ("pushed", _SHA_B))
        self.assertEqual(receipts[-1]["commit"], _SHA_B)
        self.assertNotEqual(receipts[-1]["commit"], _SHA_A)
        self.assertEqual(len(requests), 2)

    def test_real_bare_amended_tip_after_running_is_rework_base(self) -> None:
        agent_id = "ag_real_amended"
        callbacks = {}

        def responder(path, auth, index):
            if index == 1:
                callbacks["push_amendment"]()
            status = ("RUNNING", "RUNNING", "FINISHED")[min(index, 2)]
            return 200, {"Content-Type": "application/json"}, json.dumps({"id": agent_id, "status": status}).encode()

        port, requests = self._start_status_standin(responder)
        task = "real-amended"
        (self.repo_dir / "src/app.py").write_text("base change\n", encoding="utf-8")
        self.git(self.repo_dir, "add", "src/app.py")
        self.git(self.repo_dir, "commit", "-qm", "base change")
        base = self.git(self.repo_dir, "rev-parse", "HEAD").strip()
        self.git(self.repo_dir, "push", "-q", str(self.bare_remote), "HEAD:refs/heads/main")
        self.base_sha = base
        ledger, ex, _ = self._configure_status_dispatch(
            task, api_base=f"http://127.0.0.1:{port}", agent_id=agent_id, wait_timeout_s=12.0, poll_s=1.0,
        )
        clone = self.root / "real_amended_writer"
        self.git(self.repo_dir, "clone", "-q", str(self.bare_remote), str(clone))
        self.git(clone, "checkout", "-q", "--detach", base)
        (clone / "src/app.py").write_text("candidate A\n", encoding="utf-8")
        self.git(clone, "add", "src/app.py")
        self.git(clone, "commit", "-qm", f"candidate A\n\nCursor-Task: {task} done")
        first = self.git(clone, "rev-parse", "HEAD").strip()
        self.git(clone, "push", "-q", str(self.bare_remote), f"HEAD:refs/heads/{ex.branch}")
        self.git(clone, "reset", "--hard", base)
        (clone / "src/app.py").write_text("amended B\n", encoding="utf-8")
        self.git(clone, "add", "src/app.py")
        self.git(clone, "commit", "-qm", f"candidate B\n\nCursor-Task: {task} done")
        second = self.git(clone, "rev-parse", "HEAD").strip()
        self.assertEqual(self.git(clone, "rev-parse", "HEAD^").strip(), base)
        self.assertNotEqual(self.git(clone, "rev-parse", "HEAD^").strip(), first)
        callbacks["push_amendment"] = lambda: self.git(
            clone, "push", "--force", "-q", str(self.bare_remote), f"{second}:refs/heads/{ex.branch}")
        cres = cursor_cloud.collect_cursor_cloud(
            ex, ledger=ledger, config_dir=self.config_dir, timeout_s=12.0, poll_s=1.0,
            now=1700000030.0, sleep_fn=lambda _: None, monotonic_fn=lambda: 100.0,
        )
        receipts = [ev for ev in ledger.read_events() if ev.get("type") == "receipt"]
        self.assertEqual((cres.outcome, cres.commit), ("pushed", second))
        self.assertEqual(receipts[-1]["commit"], second)
        self.assertNotEqual(receipts[-1]["commit"], first)
        rework = self._make_record(
            node_id=task, task_id=task, attempt_id=2, base_sha=second,
            fence=2, branch=f"workro/{task}-attempt-2",
        )
        is_rework, prior_branch, rework_base, error = cursor_cloud._resolve_rework_base_spec(
            rework, ledger.read_events(), rework.branch,
        )
        self.assertEqual((is_rework, prior_branch, rework_base, error), (True, ex.branch, second, None))
        self.assertEqual(len(requests), 3)

    def test_writer_collect_docstring_documents_no_followup_invariant(self) -> None:
        doc = cursor_cloud.collect_cursor_cloud.__doc__ or ""
        low = " ".join(doc.lower().split())
        self.assertIn("follow-up", low)
        self.assertIn("rework", low)
        self.assertIn("only creates agents", low)
        self.assertIn("while a follow-up is open", low)


for _name in dir(tc.CursorCloudAdapterTests):
    if _name.startswith("test_"):
        setattr(CursorDoneMarkerTests, _name, None)


if __name__ == "__main__":
    unittest.main()
