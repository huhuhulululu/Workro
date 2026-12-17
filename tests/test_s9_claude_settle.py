"""Unit tests for Sprint-9 claude_cloud settle rule (_claude_session_phase and _poll_claude_branch)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from typing import Callable, Dict, List, Optional, Tuple
import unittest

from workro import cursor_cloud, exec_local

_SHA_1 = "1111111111111111111111111111111111111111"
_SHA_2 = "2222222222222222222222222222222222222222"
_ATTEMPT_UUID = "12345678-1234-4123-8123-123456789abc"
_BRANCH = "workro/s9-settle-1"
_FAKE_URL = "https://example.invalid/synth/repo.git"


class S9ClaudeSettleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_root_obj = tempfile.TemporaryDirectory(prefix="s9-claude-settle-")
        self.root = Path(os.path.realpath(self._tmp_root_obj.name))
        self.fake_home = self.root / "home"
        self.state_dir = self.root / "state"
        self.test_tmp = self.root / "tmp"
        for folder in (self.fake_home, self.state_dir, self.test_tmp):
            folder.mkdir(parents=True, exist_ok=True)
        self._old_env = {k: os.environ.get(k) for k in ("HOME", "TMPDIR", "TEMP", "TMP")}
        self._old_tempdir = tempfile.tempdir
        os.environ["HOME"] = str(self.fake_home)
        os.environ["TMPDIR"] = str(self.test_tmp)
        os.environ.pop("TEMP", None)
        os.environ.pop("TMP", None)
        tempfile.tempdir = str(self.test_tmp)

    def tearDown(self) -> None:
        tempfile.tempdir = self._old_tempdir
        for key, val in self._old_env.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        self._tmp_root_obj.cleanup()

    def _write_receipt(self, dispatch_id: str, status: object, *, doc_dispatch_id: Optional[str] = None) -> Path:
        folder = self.state_dir / "claude_sessions"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{dispatch_id}.json"
        payload = {"dispatch_id": dispatch_id if doc_dispatch_id is None else doc_dispatch_id, "status": status}
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _fake_clock(
        self,
        start: float = 100.0,
        *,
        on_sleep: Optional[Callable[[int, float], None]] = None,
    ) -> Tuple[Dict[str, float], List[float], Callable[[], float], Callable[[float], None]]:
        clock = {"now": start}
        sleeps: List[float] = []

        def mono() -> float:
            return clock["now"]

        def slp(dt: float) -> None:
            sleeps.append(dt)
            clock["now"] += dt
            if on_sleep is not None:
                on_sleep(len(sleeps), dt)

        return clock, sleeps, mono, slp

    def _fake_git(
        self,
        *,
        sha_seq: List[Optional[str]],
        branch: str = _BRANCH,
        trailer_uuid: str = _ATTEMPT_UUID,
        clock: Optional[Dict[str, float]] = None,
        ls_remote_step: float = 0.0,
    ) -> Tuple[List[Optional[str]], Callable[..., exec_local.CommandResult]]:
        """Fake git runner; each target-branch ls-remote consumes the next entry (clamping to last)."""
        observed: List[Optional[str]] = []
        target_ref = f"refs/heads/{branch}"
        state: Dict[str, Optional[str]] = {"sha": None}

        def runner(cmd, cwd=None, env=None, timeout=None) -> exec_local.CommandResult:
            argv = [str(part) for part in cmd]
            if "ls-remote" in argv:
                ref = argv[-1]
                if ref == target_ref:
                    idx = min(len(observed), len(sha_seq) - 1)
                    sha = sha_seq[idx]
                    observed.append(sha)
                    state["sha"] = sha
                    if clock is not None and ls_remote_step:
                        clock["now"] += ls_remote_step
                    if sha is None:
                        return exec_local.CommandResult(0, "", "")
                    return exec_local.CommandResult(0, f"{sha}\t{target_ref}\n", "")
                return exec_local.CommandResult(0, "", "")
            if "init" in argv or "fetch" in argv:
                return exec_local.CommandResult(0, "", "")
            if "rev-parse" in argv:
                return exec_local.CommandResult(0, f"{state['sha']}\n", "")
            if "cat-file" in argv:
                msg = f"feat: synth commit\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {trailer_uuid}"
                raw = (
                    f"tree {'0' * 40}\n"
                    "author Workro <workro> 1700000000 +0000\n"
                    "committer Workro <workro> 1700000000 +0000\n"
                    f"\n{msg}\n"
                )
                return exec_local.CommandResult(0, raw, "")
            return exec_local.CommandResult(1, "", f"unexpected git: {argv}")

        return observed, runner

    def test_session_phase_maps_non_terminal_terminal_and_unknown_statuses(self) -> None:
        non_terminal = ("running", "queued", "pending", "in_progress", "starting")
        for status in non_terminal:
            with self.subTest(non_terminal=status):
                did = f"sess_active_{status}"
                self._write_receipt(did, status)
                self.assertEqual(cursor_cloud._claude_session_phase(str(self.state_dir), did), "running")

        terminal = ("ended", "finished", "stopped")
        for status in terminal:
            with self.subTest(terminal=status):
                did = f"sess_term_{status}"
                self._write_receipt(did, status)
                self.assertEqual(cursor_cloud._claude_session_phase(str(self.state_dir), did), "ended")

        unknown_values: Tuple[object, ...] = ("unknown", "", "RUNNING", "QUEUED", None, 42, ["running"], {"s": "running"})
        for idx, status in enumerate(unknown_values):
            with self.subTest(unknown=status):
                did = f"sess_unk_{idx}"
                self._write_receipt(did, status)
                self.assertIsNone(cursor_cloud._claude_session_phase(str(self.state_dir), did))

        self.assertIsNone(cursor_cloud._claude_session_phase(str(self.state_dir), "sess_missing"))
        self._write_receipt("sess_mismatch", "running", doc_dispatch_id="sess_other")
        self.assertIsNone(cursor_cloud._claude_session_phase(str(self.state_dir), "sess_mismatch"))

    def test_non_terminal_statuses_block_early_unlock_in_poll(self) -> None:
        for status in ("running", "queued", "pending", "in_progress", "starting"):
            with self.subTest(status=status):
                did = f"sess_block_{status}"
                self._write_receipt(did, status)
                _, sleeps, mono, slp = self._fake_clock(100.0)
                observed, git_runner = self._fake_git(sha_seq=[_SHA_1])
                br, sha, err = cursor_cloud._poll_claude_branch(
                    "git", _FAKE_URL, _BRANCH, _ATTEMPT_UUID, (), str(self.state_dir),
                    git_runner, timeout_s=15.0, poll_s=5.0, repo_roots=(), mono=mono, slp=slp,
                    session_phase=lambda d=did: cursor_cloud._claude_session_phase(str(self.state_dir), d),
                )
                self.assertEqual((br, sha, err), (None, None, None))
                self.assertGreaterEqual(len(observed), 3)
                self.assertEqual(sleeps, [5.0, 5.0, 5.0])

    def test_ended_tip_changing_once_is_returned_only_after_seen_twice(self) -> None:
        did = "sess_trailing_push"
        self._write_receipt(did, "ended")
        clock, sleeps, mono, slp = self._fake_clock(100.0)
        # Poll 1 sees _SHA_1; trailing push lands before Poll 2 (_SHA_2); Poll 3 confirms _SHA_2.
        observed, git_runner = self._fake_git(sha_seq=[_SHA_1, _SHA_2, _SHA_2])
        br, sha, err = cursor_cloud._poll_claude_branch(
            "git", _FAKE_URL, _BRANCH, _ATTEMPT_UUID, (), str(self.state_dir),
            git_runner, timeout_s=30.0, poll_s=5.0, repo_roots=(), mono=mono, slp=slp,
            session_phase=lambda: cursor_cloud._claude_session_phase(str(self.state_dir), did),
        )
        self.assertEqual((br, sha, err), (_BRANCH, _SHA_2, None))
        self.assertEqual(observed, [_SHA_1, _SHA_2, _SHA_2])
        self.assertEqual(sleeps, [5.0, 5.0])
        self.assertEqual(clock["now"], 110.0)

    def test_ended_stable_tip_returns_after_two_observations_when_budget_exceeds_poll_s(self) -> None:
        did = "sess_stable_ended"
        self._write_receipt(did, "ended")
        for timeout_s, poll_s in ((20.0, 5.0), (5.5, 5.0)):
            with self.subTest(timeout_s=timeout_s, poll_s=poll_s):
                clock, sleeps, mono, slp = self._fake_clock(100.0)
                observed, git_runner = self._fake_git(sha_seq=[_SHA_1])
                br, sha, err = cursor_cloud._poll_claude_branch(
                    "git", _FAKE_URL, _BRANCH, _ATTEMPT_UUID, (), str(self.state_dir),
                    git_runner, timeout_s=timeout_s, poll_s=poll_s, repo_roots=(), mono=mono, slp=slp,
                    session_phase=lambda: cursor_cloud._claude_session_phase(str(self.state_dir), did),
                )
                self.assertEqual((br, sha, err), (_BRANCH, _SHA_1, None))
                self.assertEqual(observed, [_SHA_1, _SHA_1])
                self.assertEqual(sleeps, [poll_s])
                self.assertEqual(clock["now"], 100.0 + poll_s)

    def test_ended_single_observation_adopted_when_remaining_budget_at_most_poll_s(self) -> None:
        did = "sess_low_budget"
        self._write_receipt(did, "ended")

        # Remaining budget equal to poll_s and strictly less than poll_s both adopt on first observation.
        for timeout_s, poll_s in ((5.0, 5.0), (2.5, 5.0)):
            with self.subTest(case="initial_low_budget", timeout_s=timeout_s, poll_s=poll_s):
                clock, sleeps, mono, slp = self._fake_clock(100.0)
                observed, git_runner = self._fake_git(sha_seq=[_SHA_1])
                br, sha, err = cursor_cloud._poll_claude_branch(
                    "git", _FAKE_URL, _BRANCH, _ATTEMPT_UUID, (), str(self.state_dir),
                    git_runner, timeout_s=timeout_s, poll_s=poll_s, repo_roots=(), mono=mono, slp=slp,
                    session_phase=lambda: cursor_cloud._claude_session_phase(str(self.state_dir), did),
                )
                self.assertEqual((br, sha, err), (_BRANCH, _SHA_1, None))
                self.assertEqual(observed, [_SHA_1])
                self.assertEqual(sleeps, [])
                self.assertEqual(clock["now"], 100.0)

        # Late arrival: branch appears only after elapsed time leaves rem <= poll_s.
        with self.subTest(case="late_arrival_low_budget"):
            clock, sleeps, mono, slp = self._fake_clock(100.0)
            # t=100 (rem=12): None; t=105 (rem=7): None; t=110 (rem=2 <= 5): _SHA_1 -> adopt immediately.
            observed, git_runner = self._fake_git(sha_seq=[None, None, _SHA_1])
            br, sha, err = cursor_cloud._poll_claude_branch(
                "git", _FAKE_URL, _BRANCH, _ATTEMPT_UUID, (), str(self.state_dir),
                git_runner, timeout_s=12.0, poll_s=5.0, repo_roots=(), mono=mono, slp=slp,
                session_phase=lambda: cursor_cloud._claude_session_phase(str(self.state_dir), did),
            )
            self.assertEqual((br, sha, err), (_BRANCH, _SHA_1, None))
            self.assertEqual(observed, [None, None, _SHA_1])
            self.assertEqual(sleeps, [5.0, 5.0])
            self.assertEqual(clock["now"], 110.0)

        # Slow git poll consumes the remaining budget so rem <= 0 <= poll_s: single sighting still adopted.
        with self.subTest(case="window_expired_during_poll"):
            clock, sleeps, mono, slp = self._fake_clock(100.0)
            observed, git_runner = self._fake_git(sha_seq=[_SHA_1], clock=clock, ls_remote_step=12.0)
            br, sha, err = cursor_cloud._poll_claude_branch(
                "git", _FAKE_URL, _BRANCH, _ATTEMPT_UUID, (), str(self.state_dir),
                git_runner, timeout_s=10.0, poll_s=5.0, repo_roots=(), mono=mono, slp=slp,
                session_phase=lambda: cursor_cloud._claude_session_phase(str(self.state_dir), did),
            )
            self.assertEqual((br, sha, err), (_BRANCH, _SHA_1, None))
            self.assertEqual(observed, [_SHA_1])
            self.assertEqual(sleeps, [])

    def test_phase_none_keeps_two_observations_even_when_budget_at_most_poll_s(self) -> None:
        # With no session receipt (phase None), rem <= poll_s still requires two consecutive sightings.
        with self.subTest(case="none_stable_two_polls"):
            clock, sleeps, mono, slp = self._fake_clock(100.0)
            observed, git_runner = self._fake_git(sha_seq=[_SHA_1])
            br, sha, err = cursor_cloud._poll_claude_branch(
                "git", _FAKE_URL, _BRANCH, _ATTEMPT_UUID, (), str(self.state_dir),
                git_runner, timeout_s=5.0, poll_s=5.0, repo_roots=(), mono=mono, slp=slp,
                session_phase=lambda: None,
            )
            self.assertEqual((br, sha, err), (_BRANCH, _SHA_1, None))
            self.assertEqual(observed, [_SHA_1, _SHA_1])
            self.assertEqual(sleeps, [5.0])
            self.assertEqual(clock["now"], 105.0)

        # Changing tip on final poll with phase None times out instead of single-sighting adoption.
        with self.subTest(case="none_unstable_times_out"):
            _, sleeps, mono, slp = self._fake_clock(100.0)
            observed, git_runner = self._fake_git(sha_seq=[_SHA_1, _SHA_2])
            br, sha, err = cursor_cloud._poll_claude_branch(
                "git", _FAKE_URL, _BRANCH, _ATTEMPT_UUID, (), str(self.state_dir),
                git_runner, timeout_s=5.0, poll_s=5.0, repo_roots=(), mono=mono, slp=slp,
                session_phase=lambda: None,
            )
            self.assertEqual((br, sha, err), (None, None, None))
            self.assertEqual(observed, [_SHA_1, _SHA_2])
            self.assertEqual(sleeps, [5.0])

    def test_transition_from_queued_to_ended_still_settles_trailing_push(self) -> None:
        did = "sess_queued_to_ended"
        self._write_receipt(did, "queued")

        def advance_receipt(sleep_count: int, _dt: float) -> None:
            if sleep_count == 1:
                self._write_receipt(did, "in_progress")
            elif sleep_count == 2:
                self._write_receipt(did, "ended")

        clock, sleeps, mono, slp = self._fake_clock(100.0, on_sleep=advance_receipt)
        # Polls 1-2 see _SHA_1 while queued/in_progress (must not count toward prev_matched);
        # Poll 3 sees _SHA_1 after ended (first ended sighting);
        # Poll 4 sees trailing push _SHA_2; Poll 5 confirms _SHA_2.
        observed, git_runner = self._fake_git(sha_seq=[_SHA_1, _SHA_1, _SHA_1, _SHA_2, _SHA_2])
        br, sha, err = cursor_cloud._poll_claude_branch(
            "git", _FAKE_URL, _BRANCH, _ATTEMPT_UUID, (), str(self.state_dir),
            git_runner, timeout_s=30.0, poll_s=5.0, repo_roots=(), mono=mono, slp=slp,
            session_phase=lambda: cursor_cloud._claude_session_phase(str(self.state_dir), did),
        )
        self.assertEqual((br, sha, err), (_BRANCH, _SHA_2, None))
        self.assertEqual(observed, [_SHA_1, _SHA_1, _SHA_1, _SHA_2, _SHA_2])
        self.assertEqual(sleeps, [5.0, 5.0, 5.0, 5.0])
        self.assertEqual(clock["now"], 120.0)


if __name__ == "__main__":
    unittest.main()
