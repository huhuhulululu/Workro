"""Failure fixtures for accept integrity (attempt lock, fail-closed reads, API/CLI open-pr parity)."""

from __future__ import annotations

import contextlib
from pathlib import Path
import sys
import threading
import traceback
import unittest
from unittest import mock

from tests import test_accept_remote_guard as remote_guard
from tests.test_accept_remote_guard import _ANTHROPIC, _REVIEWERS, _high_risk_evidence, _py
from tests.test_s1a_review_roles import ROLES, _ReviewedWriterCase
from workro import accept
from workro.ledger import Ledger

# Upper bound for a handshake wait. It only stops a broken run from hanging; no decision rests on it.
HANDSHAKE_LIMIT_S = 120.0
# More reads than any one call makes, so a sweep always ends on a run that needs no further read.
MAX_READS = 40


class _FailingReadLedger(Ledger):
    """Ledger whose chosen read_events call raises OSError; every other read uses the parent."""

    def __init__(self, state_dir: str, fail_at: int = 1) -> None:
        super().__init__(state_dir)
        self.fail_at = fail_at
        self.read_calls = 0
        self.failed_in = None

    def read_events(self):
        self.read_calls += 1
        if self.read_calls == self.fail_at:
            self.failed_in = {frame.name for frame in traceback.extract_stack()}
            raise OSError("synthetic ledger read error")
        return super().read_events()


@contextlib.contextmanager
def _nth_ledger_read_fails(fail_at: int):
    """Make the chosen read_events call of any Ledger raise OSError (the CLI builds its own ledger)."""
    real, state = Ledger.read_events, {"calls": 0, "failed": False}

    def read_events(ledger):
        state["calls"] += 1
        if state["calls"] == fail_at:
            state["failed"] = True
            raise OSError("synthetic ledger read error")
        return real(ledger)

    with mock.patch.object(Ledger, "read_events", read_events):
        yield state


def _creates_pr_or_pushes(commands) -> bool:
    return any(cmd[:3] == ["gh", "pr", "create"] or (cmd[:1] == ["git"] and "push" in cmd) for cmd in commands)


class AcceptIntegrityTests(_ReviewedWriterCase):
    def _accept_kwargs(self, *, ledger=None, runner=None, **overrides):
        kwargs = dict(
            ledger=ledger if ledger is not None else Ledger(self.state),
            worker_path=self.writer,
            repo=self.REPO,
            base_sha=self.base_sha,
            node="impl-1",
            risk="high",
            owned_files=["src/app.py"],
            review_nodes=list(self.reviews),
            repo_policy={"repo": self.REPO, "verify_commands": [_py("pass")]},
            runner=runner,
        )
        kwargs.update(overrides)
        return kwargs

    def _revoke_security_event(self):
        return {
            "type": "reject",
            "node": self.reviews[2],
            "node_type": "review",
            "repo": self.REPO,
            "commit": self.base_sha,
            "sha": self.tip,
            "reason": "review_verdict_rejected",
            "timestamp": 900.0,
        }

    def _writer_decisions(self):
        return [
            ev
            for ev in Ledger(self.state).read_events()
            if ev.get("node") == "impl-1"
            and ev.get("type") in ("accept", "reject")
            and ev.get("node_type") != "review"
        ]

    def _open_pr_api(self, branch, *, ledger=None, now=950.0):
        """The public accept.open_pr on the writer tip with a runner that only records its commands."""
        commands = []

        def runner(argv, **kwargs):
            commands.append(list(argv))
            return accept.CommandResult(0, "", "")

        result = accept.open_pr(
            self.writer, self.REPO, branch, "main", self.tip, "title", "body",
            push_url=f"https://github.com/{self.REPO}.git",
            ledger=ledger if ledger is not None else Ledger(self.state),
            node="impl-1", diff_sha256=self.diff, runner=runner, now=now,
        )
        return result, commands

    def _accept_twice(self, first_kwargs, second_kwargs):
        """Run two accepts, the first paused in its verify runner until the second has shown its hand.

        The second call signals at the attempt lock, or, when nothing held it back, on entering
        verify while the first is still paused. In that case it also finishes before the first
        resumes, so it decides on the state the first has not written yet.
        """
        first_in_verify, release_first = threading.Event(), threading.Event()
        second_arrived, second_in_verify = threading.Event(), threading.Event()
        seen = {"lock_keys": [], "decisions_at_second_verify": None}
        results = {}
        take_lock = getattr(accept, "_writer_attempt_lock", None)

        def verify_runner(on_enter):
            def runner(argv, **kwargs):
                if list(argv[:2]) == [sys.executable, "-c"]:
                    on_enter()
                return accept.default_runner(argv, **kwargs)
            return runner

        def first_enters():
            first_in_verify.set()
            release_first.wait(HANDSHAKE_LIMIT_S)

        def second_enters():
            seen["decisions_at_second_verify"] = [ev["type"] for ev in self._writer_decisions()]
            second_in_verify.set()
            second_arrived.set()

        def attempt_lock(state_dir, *key):
            seen["lock_keys"].append(key)
            if threading.current_thread() is second:
                second_arrived.set()
            return take_lock(state_dir, *key)

        def call(name, kwargs, runner):
            results[name] = accept.accept_worker_result(**self._accept_kwargs(runner=runner, **kwargs))

        first = threading.Thread(target=call, args=("first", first_kwargs, verify_runner(first_enters)))
        second = threading.Thread(target=call, args=("second", second_kwargs, verify_runner(second_enters)))
        with mock.patch.object(accept, "_writer_attempt_lock", attempt_lock, create=True):
            first.start()
            self.assertTrue(first_in_verify.wait(HANDSHAKE_LIMIT_S))
            second.start()
            self.assertTrue(second_arrived.wait(HANDSHAKE_LIMIT_S))
            overlapped = second_in_verify.is_set()
            if overlapped:
                second.join(HANDSHAKE_LIMIT_S)
            release_first.set()
            first.join(HANDSHAKE_LIMIT_S)
            second.join(HANDSHAKE_LIMIT_S)
        self.assertFalse(first.is_alive() or second.is_alive())
        return results, overlapped, seen

    def _assert_read_error_refused(self, result, before_bytes):
        self.assertEqual(
            (result.ok, result.reason, result.event_type, result.ledger_event),
            (False, "corrupt_ledger", None, None),
            result,
        )
        self.assertEqual(self.ledger_bytes(), before_bytes)

    def _sweep_accept_reads(self, **kwargs):
        """Fail each ledger read of one accept in turn; return the first run that needs no further read."""
        failed_in = []
        for fail_at in range(1, MAX_READS):
            before = self.ledger_bytes()
            ledger = _FailingReadLedger(self.state, fail_at=fail_at)
            result = accept.accept_worker_result(**self._accept_kwargs(ledger=ledger, **kwargs))
            if ledger.failed_in is None:
                return result, failed_in
            failed_in.append(ledger.failed_in)
            with self.subTest(failing_read=fail_at):
                self._assert_read_error_refused(result, before)
        self.fail("accept never ran without reaching a failing read")

    def test_g1_concurrent_accepts_same_ids_produce_one_accept(self):
        for role in ROLES:
            self.add_review(role)
        results, overlapped, seen = self._accept_twice(dict(attempt=1, fence=1), dict(attempt=1, fence=1))

        self.assertFalse(overlapped, "the second accept ran verify while the first was paused in verify")
        self.assertEqual(seen["decisions_at_second_verify"], ["accept"])
        self.assertTrue(results["first"].ok, results["first"])
        self.assertTrue(results["second"].ok, results["second"])
        decisions = self._writer_decisions()
        self.assertEqual([ev["type"] for ev in decisions], ["accept"])
        self.assertEqual(results["first"].ledger_event, decisions[0])
        self.assertEqual(results["second"].ledger_event, decisions[0])

        pr_code, pr = self.open_pr_cli(self.runner)
        self.assertNotEqual(pr["reason"], "missing_accept")
        self.assertEqual((pr_code, pr["opened"]), (0, True), pr)

    def test_g2_explicit_and_default_ids_share_attempt_lock(self):
        for role in ROLES:
            self.add_review(role)
        results, overlapped, seen = self._accept_twice(dict(attempt=1, fence=1), dict())

        self.assertFalse(overlapped, "the accept with default ids ran verify while the explicit one was paused")
        self.assertEqual(seen["lock_keys"], [(self.REPO, "impl-1", 1, 1)] * 2)
        self.assertEqual(seen["decisions_at_second_verify"], ["accept"])
        self.assertTrue(results["first"].ok, results["first"])
        self.assertTrue(results["second"].ok, results["second"])
        decisions = self._writer_decisions()
        self.assertEqual([ev["type"] for ev in decisions], ["accept"])
        self.assertEqual((decisions[0].get("attempt"), decisions[0].get("fence")), (1, 1))

        pr_code, pr = self.open_pr_cli(self.runner)
        self.assertEqual((pr_code, pr["opened"]), (0, True), pr)

    def test_g3_security_revocation_between_concurrent_accepts_blocks_open_pr(self):
        for role in ROLES:
            self.add_review(role)
        revocation = self._revoke_security_event()

        class _RevokeAfterAcceptLedger(Ledger):
            def __init__(self, state_dir: str) -> None:
                super().__init__(state_dir)
                self.revoked = False

            def append(self, event):
                super().append(event)
                if (
                    not self.revoked
                    and event.get("type") == "accept"
                    and event.get("node") == "impl-1"
                    and event.get("node_type") != "review"
                ):
                    self.revoked = True
                    super().append(revocation)

        results, _overlapped, _seen = self._accept_twice(
            dict(ledger=_RevokeAfterAcceptLedger(self.state), attempt=1, fence=1),
            dict(attempt=1, fence=1),
        )

        self.assertTrue(results["first"].ok, results["first"])
        self.assertFalse(results["second"].ok, results["second"])
        self.assertEqual(results["second"].event_type, "reject")
        decisions = self._writer_decisions()
        self.assertEqual([ev["type"] for ev in decisions], ["accept", "reject"])

        pr_code, pr = self.open_pr_cli(self.runner)
        self.assertEqual((pr_code, pr["opened"], pr["reason"]), (1, False, "missing_accept"))
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "create"] for cmd, _ in self.calls))

    def test_g4_open_pr_ledger_read_error_fails_closed_without_side_effects(self):
        ledger = Ledger(self.state)
        bound = dict(node="impl-1", node_type="implement", repo=self.REPO, commit=self.base_sha, sha=self.tip,
                     diff_sha256=self.diff, attempt=1, fence=1)
        ledger.append_many([
            dict(bound, type="accept", family="openai", status="accepted", exit_code=0, timestamp=800.0),
            dict(bound, type="reject", reason="verdict_digest_mismatch", status="rejected", timestamp=801.0),
        ])
        before_bytes = self.ledger_bytes()
        before_events = ledger.read_events()

        flaky_ledger = _FailingReadLedger(self.state)
        res, commands = self._open_pr_api("feat/g4", ledger=flaky_ledger, now=802.0)
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "corrupt_ledger")
        self.assertIsNone(res.ledger_event)
        self.assertEqual(flaky_ledger.read_calls, 1)
        self.assertFalse(_creates_pr_or_pushes(commands))
        self.assertEqual(commands, [])
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertEqual(flaky_ledger.read_events(), before_events)

    def test_g5_api_and_cli_open_pr_agree_after_security_revocation(self):
        for role in ROLES:
            self.add_review(role)
        first = accept.accept_worker_result(**self._accept_kwargs(attempt=1, fence=1))
        self.assertTrue(first.ok, first)

        Ledger(self.state).append(self._revoke_security_event())
        second = accept.accept_worker_result(**self._accept_kwargs(attempt=1, fence=1))
        self.assertFalse(second.ok, second)
        self.assertEqual(second.event_type, "reject")

        pr_code, pr = self.open_pr_cli(self.runner)
        self.assertEqual((pr_code, pr["opened"], pr["reason"]), (1, False, "missing_accept"))
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "create"] for cmd, _ in self.calls))

        api_res, api_commands = self._open_pr_api("feat/g5", now=905.0)
        self.assertFalse(api_res.ok)
        self.assertEqual(api_res.reason, "missing_accept")
        self.assertFalse(_creates_pr_or_pushes(api_commands))

    def _check_g6(self, fail_at):
        for role in ROLES:
            self.add_review(role)
        before = self.ledger_bytes()
        ledger = _FailingReadLedger(self.state, fail_at=fail_at)
        res = accept.accept_worker_result(**self._accept_kwargs(ledger=ledger, attempt=1, fence=1))

        # The reproduction: the failing read belongs to the plan build of the high-tier review check.
        self.assertIsNotNone(ledger.failed_in)
        self.assertLessEqual({"_accepted_review_error", "_review_scheduler"}, ledger.failed_in)
        self._assert_read_error_refused(res, before)

        pr_code, pr = self.open_pr_cli(self.runner)
        self.assertEqual((pr_code, pr["opened"]), (1, False), pr)
        api_res, api_commands = self._open_pr_api("feat/g6")
        self.assertFalse(api_res.ok, api_res)
        self.assertFalse(_creates_pr_or_pushes([cmd for cmd, _ in self.calls] + api_commands))
        self.assertEqual(self.ledger_bytes(), before)

    def test_g6_fourth_ledger_read_error_in_review_check_fails_closed(self):
        self._check_g6(4)

    def test_g6_fifth_ledger_read_error_in_review_check_fails_closed(self):
        self._check_g6(5)

    def test_accept_ledger_read_error_fails_closed_without_side_effects(self):
        """Every ledger read of an accept with default ids, not only the first one."""
        for role in ROLES:
            self.add_review(role)
        accepted, failed_in = self._sweep_accept_reads()
        self.assertTrue(any("_resolve_writer_attempt_fence" in names for names in failed_in), failed_in)
        self.assertTrue(any("_accepted_review_error" in names for names in failed_in), failed_in)
        self.assertTrue(accepted.ok, accepted)
        self.assertEqual([ev["type"] for ev in self._writer_decisions()], ["accept"])

    def test_lower_tier_request_fails_closed_when_recorded_tier_read_fails(self):
        """A lower-tier request reads the plan for the recorded tier before the review check reads it again."""
        for role in ROLES:
            self.add_review(role)
        accepted, failed_in = self._sweep_accept_reads(attempt=1, fence=1, risk="normal")
        self.assertTrue(any("_recorded_high_risk" in names for names in failed_in), failed_in)
        self.assertTrue(any("_accepted_review_error" in names for names in failed_in), failed_in)
        self.assertTrue(accepted.ok, accepted)
        self.assertEqual(accepted.ledger_event["risk"], "high")

    def test_cli_accept_any_ledger_read_error_fails_closed(self):
        for role in ROLES:
            self.add_review(role)
        for fail_at in range(1, MAX_READS):
            before = self.ledger_bytes()
            with _nth_ledger_read_fails(fail_at) as read:
                code, row = self.accept_cli(self.runner, list(self.reviews))
            if not read["failed"]:
                break
            with self.subTest(failing_read=fail_at):
                self.assertEqual((code, row["accepted"], row["reason"]), (1, False, "corrupt_ledger"), row)
                self.assertEqual(self.ledger_bytes(), before)
        else:
            self.fail("accept never ran without reaching a failing read")
        self.assertGreater(fail_at, 1)
        self.assertEqual((code, row["accepted"]), (0, True), row)
        self.assertEqual([ev["type"] for ev in self._writer_decisions()], ["accept"])

    def test_cli_open_pr_any_ledger_read_error_fails_closed(self):
        for role in ROLES:
            self.add_review(role)
        code, row = self.accept_cli(self.runner, list(self.reviews))
        self.assertEqual((code, row["accepted"]), (0, True), row)
        for fail_at in range(1, MAX_READS):
            before = self.ledger_bytes()
            with _nth_ledger_read_fails(fail_at) as read:
                pr_code, pr = self.open_pr_cli(self.runner)
            if not read["failed"]:
                break
            with self.subTest(failing_read=fail_at):
                self.assertEqual((pr_code, pr["opened"], pr["reason"]), (1, False, "corrupt_ledger"), pr)
                self.assertEqual(self.ledger_bytes(), before)
                self.assertFalse(_creates_pr_or_pushes([cmd for cmd, _ in self.calls]))
        else:
            self.fail("open-pr never ran without reaching a failing read")
        self.assertGreater(fail_at, 1)
        self.assertEqual((pr_code, pr["opened"]), (0, True), pr)
        self.assertEqual(sum(cmd[:3] == ["gh", "pr", "create"] for cmd, _ in self.calls), 1)

    def test_cli_accept_and_open_pr_fail_closed_on_corrupt_ledger(self):
        ledger_path = Ledger(self.state).path
        with open(ledger_path, "a", encoding="utf-8") as fh:
            fh.write("{corrupt\n")
        before_bytes = self.ledger_bytes()

        acc_code, acc_row = self.accept_cli(self.runner, [])
        self.assertEqual((acc_code, acc_row["accepted"], acc_row["reason"]), (1, False, "corrupt_ledger"))
        self.assertEqual(self.ledger_bytes(), before_bytes)

        pr_code, pr_row = self.open_pr_cli(self.runner)
        self.assertEqual((pr_code, pr_row["opened"], pr_row["reason"]), (1, False, "corrupt_ledger"))
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertFalse(_creates_pr_or_pushes([cmd for cmd, _ in self.calls]))


class RemoteOpenPRReadErrorTests(unittest.TestCase):
    """open_remote_pr builds the same review plan before it creates the PR for a remote writer."""

    # Borrow the fixture of the remote PR tests without loading their cases into this module.
    setUp = remote_guard.OpenRemotePRTests.setUp
    _runner = remote_guard.OpenRemotePRTests._runner
    _open = remote_guard.OpenRemotePRTests._open

    def test_any_ledger_read_error_fails_closed(self):
        accepted = accept._remote_decision("ok", base_sha=self.info["base"], tip_sha=self.info["tip"],
                                           diff_sha256=self.info["diff_sha"], changed_files=1)
        for risk, reviewers in (("high", _REVIEWERS), ("normal", [_ANTHROPIC])):
            state = str(self.root / f"reviewed-{risk}")
            seeded = Ledger(state)
            _high_risk_evidence(seeded, "n-impl", self.info, list(reviewers), risk=risk)
            self.assertIsNotNone(accept.record_remote_accept_decision(
                seeded, node="n-impl", repo="owner/demo-repo", attempt=1, fence=1, result=accepted, timestamp=2))
            self.gh.clear()
            plan_reads = 0  # failing reads made by the review plan build
            for fail_at in range(1, MAX_READS):
                before = Path(seeded.path).read_bytes()
                self.ledger = _FailingReadLedger(state, fail_at=fail_at)
                result = self._open()
                if self.ledger.failed_in is None:
                    break
                plan_reads += "_review_scheduler" in self.ledger.failed_in
                with self.subTest(risk=risk, failing_read=fail_at):
                    self.assertEqual((result.ok, result.reason, result.ledger_event), (False, "corrupt_ledger", None), result)
                    self.assertEqual(Path(seeded.path).read_bytes(), before)
                    self.assertEqual(self.gh, [])
            else:
                self.fail("open_remote_pr never ran without reaching a failing read")
            with self.subTest(risk=risk):
                self.assertGreater(plan_reads, 0)
                self.assertTrue(result.ok, result)
                self.assertEqual(sum(call[:3] == ["gh", "pr", "create"] for call in self.gh), 1)


if __name__ == "__main__":
    unittest.main()
