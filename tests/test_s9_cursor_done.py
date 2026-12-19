"""Cursor cloud collect tests for Cursor-Task done/ask markers and CLOUD_ASK.md detection."""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import subprocess
import unittest

from tests import test_cursor_cloud as tc
from workro import cursor_cloud, exec_local, remote_dispatch, scheduler
from workro.ledger import Ledger, validate_event

_SHA_A = tc._SHA_A
_SHA_B = tc._SHA_B
_SHA_C = "3" * 40
_ASK_ADD_100644 = ("000000", "100644", "A", cursor_cloud.CLOUD_ASK_FILE)
_ASK_ADD_100755 = ("000000", "100755", "A", cursor_cloud.CLOUD_ASK_FILE)
_ASK_SYMLINK = ("000000", "120000", "A", cursor_cloud.CLOUD_ASK_FILE)
_UNRELATED_SYMLINK = ("000000", "120000", "A", "src/alias.py")
_SRC_MOD = ("100644", "100644", "M", "src/app.py")


def _raw_diff(rows: Sequence[Tuple[str, str, str, str]]) -> str:
    return "".join(f":{om} {nm} {'a' * 40} {'b' * 40} {st}\x00{p}\x00" for om, nm, st, p in rows)


def _commit_object(message: str, parent_sha: str = "0" * 40) -> str:
    return f"tree {'0' * 40}\nparent {parent_sha}\n\n{message}"


class CursorDoneMarkerTests(tc.CursorCloudAdapterTests):
    """Acceptance tests C1-C5 and edge cases for cursor_cloud collect completion/ask rules."""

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
    ) -> Tuple[remote_dispatch.CollectResult, List[Dict[str, Any]], Dict[str, Any]]:
        clock, mono, slp = self._fake_clock(100.0)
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

    def test_regular_cloud_ask_with_unrelated_symlink_is_needs_human(self) -> None:
        ledger, ex = self._dispatch_cursor("ask-mixed", wait_timeout_s=20.0, poll_s=5.0)
        calls: List[List[str]] = []
        fake_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/ask-mixed\n", ""),
            commits={
                _SHA_A: (
                    "mixed ask and symlink\n\nCursor-Task: ask-mixed done\n",
                    (_ASK_ADD_100644, _UNRELATED_SYMLINK),
                    True,
                ),
            },
            calls=calls,
        )
        cres, receipts, _ = self._collect(ledger, ex, fake_git)
        pointer = f"question in {cursor_cloud.CLOUD_ASK_FILE} on branch workro/ask-mixed at {_SHA_A}"
        self.assertEqual(
            (cres.outcome, cres.reason, cres.exit_code, cres.branch, cres.commit),
            ("needs_human", "needs_human", 20, "workro/ask-mixed", None),
        )
        self.assertEqual(len(receipts), 1)
        self.assertEqual(
            (receipts[0]["status"], receipts[0]["reason"], receipts[0]["exit_code"], receipts[0]["ask_lines"]),
            ("needs_human", "needs_human", 20, [pointer]),
        )
        self.assertNotIn("commit", receipts[0])
        for argv in calls:
            self.assertNotIn("show", argv)
            self.assertFalse(any("CLOUD_ASK" in part for part in argv), argv)

    def test_newly_published_branch_at_unmarked_base_head_times_out_and_recollects(self) -> None:
        ledger, ex = self._dispatch_cursor("base-head", wait_timeout_s=20.0, poll_s=5.0)
        base_sha = ex.base_sha
        assert base_sha is not None
        base_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{base_sha}\trefs/heads/workro/base-head\n", ""),
            commits={base_sha: ("initial base commit\n", (), True)},
        )
        cres1, receipts1, clock1 = self._collect(ledger, ex, base_git)
        self.assertEqual(
            (cres1.outcome, cres1.reason, cres1.exit_code, cres1.commit),
            ("timeout", "cursor_cloud_collect_timeout", 124, None),
        )
        self.assertEqual(clock1["sleeps"], [5.0, 5.0, 5.0, 5.0])
        self.assertEqual(len(receipts1), 1)
        self.assertEqual(
            (receipts1[0]["state"], receipts1[0]["status"], receipts1[0]["reason"], receipts1[0]["exit_code"]),
            ("retryable_failed", "backpressure", "cursor_cloud_collect_timeout", 124),
        )
        done_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_B}\trefs/heads/workro/base-head\n", ""),
            commits={_SHA_B: ("finish\n\nCursor-Task: base-head done\n", (_SRC_MOD,), True)},
        )
        cres2, receipts2, _ = self._collect(ledger, ex, done_git, now=1700000060.0)
        self.assertEqual((cres2.outcome, cres2.reason, cres2.exit_code, cres2.commit), ("pushed", "pushed", 0, _SHA_B))
        self.assertEqual(receipts2[-1]["status"], "completed")

    def test_branch_fast_forward_during_fetch_keeps_polling_to_done(self) -> None:
        polls = [_SHA_A, _SHA_A, _SHA_B, _SHA_B, _SHA_C, _SHA_C]
        commits = {
            _SHA_A: ("wip A\n", (_SRC_MOD,), True),
            _SHA_B: ("wip B\n", (_SRC_MOD,), True),
            _SHA_C: ("done C\n\nCursor-Task: race-task done\n", (_SRC_MOD,), True),
        }

        def _make_ff_runner():
            state = {"idx": 0, "rev_sha": "", "bumped": False}

            def _runner(cmd, cwd=None, env=None, timeout=None):
                argv = [str(part) for part in cmd]
                if "ls-remote" in argv:
                    sha = polls[min(state["idx"], len(polls) - 1)]
                    state["idx"] += 1
                    state["rev_sha"] = sha
                    return exec_local.CommandResult(0, f"{sha}\trefs/heads/workro/race-task\n", "")
                if "init" in argv:
                    return exec_local.CommandResult(0, "", "")
                if "fetch" in argv:
                    if state["rev_sha"] == _SHA_B and not state["bumped"]:
                        state["bumped"] = True
                        state["rev_sha"] = _SHA_C
                    return exec_local.CommandResult(0, "", "")
                if "rev-parse" in argv:
                    return exec_local.CommandResult(0, f"{state['rev_sha']}\n", "")
                if "cat-file" in argv:
                    msg, _, _ = commits[argv[-1]]
                    return exec_local.CommandResult(0, _commit_object(msg), "")
                if "merge-base" in argv:
                    return exec_local.CommandResult(0 if commits[argv[-1]][2] else 1, "", "")
                if "diff" in argv:
                    target = argv[-1].split("..", 1)[1]
                    return exec_local.CommandResult(0, _raw_diff(commits[target][1]), "")
                return exec_local.CommandResult(1, "", f"unexpected git cmd: {argv}")

            return _runner

        # 1. Enough budget: mid-fetch fast-forward B -> C resumes polling and completes on C.
        ledger1, ex1 = self._dispatch_cursor("race-task", wait_timeout_s=40.0, poll_s=5.0, state_tag="_same")
        cres1, receipts1, _ = self._collect(ledger1, ex1, _make_ff_runner())
        self.assertEqual((cres1.outcome, cres1.reason, cres1.exit_code, cres1.commit), ("pushed", "pushed", 0, _SHA_C))
        self.assertEqual(len(receipts1), 1)
        self.assertEqual((receipts1[0]["status"], receipts1[0]["commit"]), ("completed", _SHA_C))

        # 2. Tight deadline: mid-fetch fast-forward B -> C yields retryable timeout and subsequent collect completes C.
        ledger2, ex2 = self._dispatch_cursor("race-task", wait_timeout_s=20.0, poll_s=5.0, state_tag="_recollect")
        cres2, receipts2, _ = self._collect(ledger2, ex2, _make_ff_runner())
        self.assertEqual((cres2.outcome, cres2.reason, cres2.exit_code, cres2.commit), ("timeout", "cursor_cloud_collect_timeout", 124, None))
        self.assertEqual(receipts2[0]["status"], "backpressure")

        done_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_C}\trefs/heads/workro/race-task\n", ""),
            commits={_SHA_C: commits[_SHA_C]},
        )
        cres3, receipts3, _ = self._collect(ledger2, ex2, done_git, now=1700000060.0)
        self.assertEqual((cres3.outcome, cres3.reason, cres3.exit_code, cres3.commit), ("pushed", "pushed", 0, _SHA_C))
        self.assertEqual(receipts3[-1]["status"], "completed")

    def test_slow_verification_fetch_bounded_by_wait_deadline(self) -> None:
        ledger, ex = self._dispatch_cursor("slow-fetch", wait_timeout_s=1.0, poll_s=0.2)
        clock, mono, slp = self._fake_clock(100.0)
        fetch_timeouts: List[Optional[float]] = []

        def slow_runner(cmd, cwd=None, env=None, timeout=None):
            argv = [str(part) for part in cmd]
            if "ls-remote" in argv:
                return exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/slow-fetch\n", "")
            if "init" in argv:
                return exec_local.CommandResult(0, "", "")
            if "fetch" in argv:
                fetch_timeouts.append(timeout)
                if timeout is not None and timeout < 1.5:
                    clock["now"] += float(timeout)
                    raise subprocess.TimeoutExpired(argv, timeout)
                clock["now"] += 1.5
                return exec_local.CommandResult(0, "", "")
            if "rev-parse" in argv:
                return exec_local.CommandResult(0, f"{_SHA_A}\n", "")
            if "cat-file" in argv:
                return exec_local.CommandResult(0, _commit_object("wip slow\n"), "")
            if "merge-base" in argv:
                return exec_local.CommandResult(0, "", "")
            if "diff" in argv:
                return exec_local.CommandResult(0, _raw_diff((_SRC_MOD,)), "")
            return exec_local.CommandResult(1, "", f"unexpected git cmd: {argv}")

        cres = cursor_cloud.collect_cursor_cloud(
            ex,
            ledger=ledger,
            config_dir=self.config_dir,
            git_runner=slow_runner,
            now=1700000030.0,
            sleep_fn=slp,
            monotonic_fn=mono,
        )
        self.assertEqual(
            (cres.outcome, cres.reason, cres.exit_code, cres.commit),
            ("timeout", "cursor_cloud_collect_timeout", 124, None),
        )
        self.assertEqual(len(fetch_timeouts), 1)
        self.assertIsNotNone(fetch_timeouts[0])
        self.assertLessEqual(fetch_timeouts[0], 0.8 + 1e-9)
        self.assertAlmostEqual(clock["now"], 101.0, places=6)
        receipts = [ev for ev in ledger.read_events() if ev["type"] == "receipt"]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(
            (receipts[0]["state"], receipts[0]["status"], receipts[0]["reason"], receipts[0]["exit_code"]),
            ("retryable_failed", "backpressure", "cursor_cloud_collect_timeout", 124),
        )


for _name in dir(tc.CursorCloudAdapterTests):
    if _name.startswith("test_"):
        setattr(CursorDoneMarkerTests, _name, None)


if __name__ == "__main__":
    unittest.main()
