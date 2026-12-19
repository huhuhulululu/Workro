"""Cursor cloud collect tests for Cursor-Task done/ask markers and CLOUD_ASK.md detection."""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import unittest
from unittest.mock import patch

from tests import test_cursor_cloud as tc
from workro import accept, cursor_cloud, exec_local, remote_dispatch, scheduler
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


for _name in dir(tc.CursorCloudAdapterTests):
    if _name.startswith("test_"):
        setattr(CursorDoneMarkerTests, _name, None)


if __name__ == "__main__":
    unittest.main()
