"""Accept integrity for a high-tier writer: one decision per attempt, fail-closed reads, one open-pr rule.

Every case runs the real accept and open-pr code against a synthetic repository, a real ledger and
three accepted role reviews. Only external commands (agent start, push, the PR host) are faked.
"""

import fcntl
import os
import sys
import threading
import time
import traceback
from unittest import mock

from tests.test_accept_remote_guard import _py
from tests.test_s1a_review_roles import ROLES, _ReviewedWriterCase
from workro import accept, dispatch
from workro.ledger import Ledger


# Bounds a broken handshake so a regression fails instead of hanging. No step waits for time to pass.
HANDSHAKE_GUARD_S = 120
NODE = "impl-1"
BRANCH = "feat/high-risk"


class _ReadFaultLedger(Ledger):
    """A ledger whose read number ``fail_on`` raises OSError; every other read is the parent's."""

    def __init__(self, state_dir, fail_on):
        super().__init__(state_dir)
        self.fail_on, self.reads, self.failed_in = fail_on, 0, ()

    def read_events(self):
        self.reads += 1
        if self.reads == self.fail_on:
            self.failed_in = tuple(frame.name for frame in traceback.extract_stack())
            raise OSError("synthetic ledger read failure")
        return super().read_events()


class _AcceptIntegrityCase(_ReviewedWriterCase):
    """A completed writer attempt 1 with three passing role reviews."""

    def setUp(self):
        super().setUp()
        for role in ROLES:
            self.add_review(role)

    def api_accept(self, *, ledger=None, runner=None, **ids):
        return accept.accept_worker_result(
            ledger=ledger or Ledger(self.state), worker_path=self.writer, repo=self.REPO, base_sha=self.base_sha,
            node=NODE, risk="high", owned_files=["src/app.py"], review_nodes=list(self.reviews),
            repo_policy=dict(repo=self.REPO, verify_commands=[_py("pass")]), runner=runner, **ids)

    def api_open_pr(self, *, ledger=None):
        """The public open_pr on the accepted revision; returns the result and the commands it ran."""
        runner, calls = self.make_runner()
        result = accept.open_pr(
            self.writer, self.REPO, BRANCH, "main", self.tip, "t", "b",
            push_url=f"https://github.com/{self.REPO}.git", ledger=ledger or Ledger(self.state), node=NODE,
            diff_sha256=self.diff, runner=dispatch.adapt_command_runner(runner))
        return result, calls

    def cli_open_pr(self):
        """The open-pr command; returns its exit code, its row and the commands it ran."""
        runner, calls = self.make_runner()
        code, row = self.open_pr_cli(runner)
        return code, row, calls

    def writer_decisions(self):
        return [event for event in Ledger(self.state).read_events()
                if event.get("node") == NODE and event["type"] in ("accept", "reject")
                and event.get("node_type") != "review"]

    def decision_ids(self):
        return [(event["type"], event.get("attempt"), event.get("fence")) for event in self.writer_decisions()]

    def revoke_security_review(self, ledger=None):
        """Record a later reject of the security review under the binding its accept carries."""
        (ledger or Ledger(self.state)).append(accept._build_whitelisted_event(
            "reject", timestamp=time.time(), node=self.reviews[ROLES.index("security")], node_type="review",
            repo=self.REPO, commit=self.base_sha, sha=self.tip, diff_sha256=self.diff,
            reason="review_failed", status="rejected"))

    def assert_no_delivery(self, calls):
        self.assertFalse([argv for argv, _ in calls
                          if argv[:3] == ["gh", "pr", "create"] or (argv[:1] == ["git"] and "push" in argv)])

    def run_two_accepts(self, first_ids, second_ids, *, ledger_cls=Ledger):
        """Hold one accept inside its verify runner, start a second, then let both finish.

        The first accept is released by an event: the second either starts waiting for a lock the
        first holds, or returns. The interleaving is therefore the same on every run, and ``waits``
        lists each (waiting call, holding call) pair seen on a lock file.
        """
        in_verify, proceed = threading.Event(), threading.Event()
        results, errors, waits, holders = {}, [], [], {}
        real_flock = fcntl.flock

        def flock(fd, operation):
            name, lock_file = threading.current_thread().name, os.fstat(fd).st_ino
            if operation & fcntl.LOCK_UN:
                holders.pop(lock_file, None)
                return real_flock(fd, operation)
            try:
                real_flock(fd, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                waits.append((name, holders.get(lock_file)))
                if name == "second":
                    proceed.set()
                real_flock(fd, operation)
            holders[lock_file] = name

        def held_in_verify(argv, **kwargs):
            if list(argv[:2]) == [sys.executable, "-c"] and not in_verify.is_set():
                in_verify.set()
                if not proceed.wait(HANDSHAKE_GUARD_S):
                    errors.append("the second accept neither waited nor returned")
            return accept.default_runner(argv, **kwargs)

        def call(name, ids, runner):
            try:
                results[name] = self.api_accept(ledger=ledger_cls(self.state), runner=runner, **ids)
            except BaseException as exc:  # Reported by the test thread below.
                errors.append(repr(exc))
            finally:
                if name == "second":
                    proceed.set()

        with mock.patch.object(fcntl, "flock", flock):
            first = threading.Thread(target=call, args=("first", first_ids, held_in_verify), name="first")
            first.start()
            try:
                self.assertTrue(in_verify.wait(HANDSHAKE_GUARD_S), "the first accept never reached its verify runner")
                second = threading.Thread(target=call, args=("second", second_ids, None), name="second")
                second.start()
                second.join(HANDSHAKE_GUARD_S)
            finally:
                proceed.set()
                first.join(HANDSHAKE_GUARD_S)
        self.assertEqual(errors, [])
        self.assertFalse(first.is_alive() or second.is_alive())
        return results["first"], results["second"], waits


class OneDecisionPerAttemptTests(_AcceptIntegrityCase):
    def test_g1_concurrent_accepts_with_the_same_ids_leave_one_accept(self):
        first, second, waits = self.run_two_accepts(dict(attempt=1, fence=1), dict(attempt=1, fence=1))
        with self.subTest(check="one consistent accept"):
            self.assertEqual(self.decision_ids(), [("accept", 1, 1)])
            self.assertEqual((first.ok, second.ok), (True, True))
            self.assertEqual(second.ledger_event, first.ledger_event)
        with self.subTest(check="the second accept waited for the first"):
            self.assertEqual(waits, [("second", "first")])
        with self.subTest(check="open-pr"):
            code, row, calls = self.cli_open_pr()
            self.assertNotEqual(row["reason"], "missing_accept")
            self.assertEqual((code, row["opened"]), (0, True))
            self.assertTrue(any(argv[:3] == ["gh", "pr", "create"] for argv, _ in calls))

    def test_g2_explicit_and_default_ids_take_the_same_lock(self):
        first, second, waits = self.run_two_accepts(dict(attempt=1, fence=1), {})
        with self.subTest(check="both take the same lock"):
            self.assertEqual(waits, [("second", "first")])
        with self.subTest(check="the valid accept is kept"):
            self.assertEqual(self.decision_ids(), [("accept", 1, 1)])
            self.assertEqual((first.ok, second.ok), (True, True))
            self.assertEqual(second.ledger_event, first.ledger_event)
        with self.subTest(check="open-pr"):
            code, row, calls = self.cli_open_pr()
            self.assertEqual((code, row["opened"], row["reason"]), (0, True, None))
            self.assertTrue(any(argv[:3] == ["gh", "pr", "create"] for argv, _ in calls))

    def test_g3_revocation_between_two_accepts_ends_in_a_reject(self):
        case, revoked = self, []

        class RevokingLedger(Ledger):
            """Appends the security revocation directly after the first writer accept, under the same lock."""

            def append_many(self, events):
                super().append_many(events)
                if not revoked and any(e.get("type") == "accept" and e.get("node") == NODE for e in events):
                    revoked.append(True)
                    case.revoke_security_review(self)

        first, second, waits = self.run_two_accepts(
            dict(attempt=1, fence=1), dict(attempt=1, fence=1), ledger_cls=RevokingLedger)
        with self.subTest(check="the later decision is a writer reject"):
            self.assertEqual(revoked, [True])
            self.assertEqual((first.ok, second.ok, second.reason), (True, False, "verdict_digest_mismatch"))
            self.assertEqual(self.decision_ids(), [("accept", 1, 1), ("reject", 1, 1)])
            self.assertEqual(waits, [("second", "first")])
        with self.subTest(check="open-pr command"):
            code, row, calls = self.cli_open_pr()
            self.assertEqual((code, row["opened"], row["reason"]), (1, False, "missing_accept"))
            self.assert_no_delivery(calls)
        with self.subTest(check="open_pr api"):
            result, calls = self.api_open_pr()
            self.assertEqual((result.ok, result.reason), (False, "missing_accept"))
            self.assert_no_delivery(calls)


class OpenPrDecisionTests(_AcceptIntegrityCase):
    def test_g4_open_pr_read_error_fails_closed(self):
        accepted = self.api_accept(attempt=1, fence=1)
        self.assertTrue(accepted.ok, accepted)
        Ledger(self.state).append(dict(accepted.ledger_event, type="reject", status="rejected",
                                       reason="verdict_digest_mismatch", exit_code=1))
        self.assertEqual(self.decision_ids(), [("accept", 1, 1), ("reject", 1, 1)])
        before = self.ledger_bytes()
        ledger = _ReadFaultLedger(self.state, fail_on=1)
        result, calls = self.api_open_pr(ledger=ledger)
        self.assertEqual(ledger.reads, 1)
        self.assertEqual((result.ok, result.reason), (False, "corrupt_ledger"))
        self.assert_no_delivery(calls)
        self.assertEqual(self.ledger_bytes(), before)
        self.assertIsNone(result.ledger_event)

    def test_g5_api_and_cli_agree_after_a_later_writer_reject(self):
        self.assertTrue(self.api_accept(attempt=1, fence=1).ok)
        self.revoke_security_review()
        rejected = self.api_accept(attempt=1, fence=1)
        self.assertEqual((rejected.ok, rejected.event_type), (False, "reject"))
        self.assertEqual(self.decision_ids(), [("accept", 1, 1), ("reject", 1, 1)])
        before = self.ledger_bytes()
        with self.subTest(entry="open-pr command"):
            code, row, calls = self.cli_open_pr()
            self.assertEqual((code, row["opened"], row["reason"]), (1, False, "missing_accept"))
            self.assert_no_delivery(calls)
        with self.subTest(entry="open_pr api"):
            result, calls = self.api_open_pr()
            self.assertEqual((result.ok, result.reason), (False, "missing_accept"))
            self.assert_no_delivery(calls)
        self.assertEqual(self.ledger_bytes(), before)


class LedgerReadErrorTests(_AcceptIntegrityCase):
    def accept_with_read_fault(self, fail_on, **ids):
        before = self.ledger_bytes()
        ledger = _ReadFaultLedger(self.state, fail_on)
        result = self.api_accept(ledger=ledger, **ids)
        if ledger.reads < fail_on:
            return None, result
        self.assertEqual((result.ok, result.reason, result.ledger_event), (False, "corrupt_ledger", None),
                         f"ledger read {fail_on}")
        self.assertEqual(self.ledger_bytes(), before, f"ledger read {fail_on}")
        return ledger, result

    def cli_with_read_fault(self, fail_on, command):
        """Run a command with ledger read number ``fail_on`` failing; returns whether the fault was reached."""
        real_read, reads = Ledger.read_events, []

        def read_events(ledger):
            reads.append(ledger)
            if len(reads) == fail_on:
                raise OSError("synthetic ledger read failure")
            return real_read(ledger)

        before = self.ledger_bytes()
        runner, calls = self.make_runner()
        args = (["accept", NODE, *(arg for node in self.reviews for arg in ("--review-node", node))]
                if command == "accept" else ["open-pr", NODE, "--branch", BRANCH, "--title", "t", "--body", "b"])
        with mock.patch.object(Ledger, "read_events", read_events):
            code, rows, _ = self.invoke(*args, runner=runner)
        if len(reads) < fail_on:
            return False, code, rows[0], calls
        self.assertEqual((code, rows[0].get("reason")), (1, "corrupt_ledger"), f"ledger read {fail_on}: {rows[0]}")
        self.assertFalse(rows[0].get("accepted") or rows[0].get("opened"))
        self.assert_no_delivery(calls)
        self.assertEqual(self.ledger_bytes(), before, f"ledger read {fail_on}")
        return True, code, rows[0], calls

    def test_g6_accept_fourth_read_error_fails_closed(self):
        ledger, _ = self.accept_with_read_fault(4, attempt=1, fence=1)
        self.assertIsNotNone(ledger, "the accept made fewer than four ledger reads")
        self.assertIn("_review_scheduler", ledger.failed_in)

    def test_g6_accept_fifth_read_error_fails_closed(self):
        ledger, _ = self.accept_with_read_fault(5, attempt=1, fence=1)
        self.assertIsNotNone(ledger, "the accept made fewer than five ledger reads")
        self.assertIn("_review_scheduler", ledger.failed_in)

    def test_g6_open_pr_fourth_read_error_fails_closed(self):
        self.assertTrue(self.api_accept(attempt=1, fence=1).ok)
        self.assertTrue(self.cli_with_read_fault(4, "open-pr")[0], "open-pr made fewer than four ledger reads")
        self.assertEqual(self.decision_ids(), [("accept", 1, 1)])

    def test_g6_open_pr_fifth_read_error_fails_closed(self):
        self.assertTrue(self.api_accept(attempt=1, fence=1).ok)
        self.assertTrue(self.cli_with_read_fault(5, "open-pr")[0], "open-pr made fewer than five ledger reads")
        self.assertEqual(self.decision_ids(), [("accept", 1, 1)])

    def test_g6_every_accept_read_error_fails_closed(self):
        for label, ids in (("explicit ids", dict(attempt=1, fence=1)), ("default ids", {})):
            with self.subTest(ids=label):
                for fail_on in range(1, 40):
                    ledger, result = self.accept_with_read_fault(fail_on, **ids)
                    if ledger is None:
                        break
                # The first run no fault reached is a clean accept: the gate was otherwise open.
                self.assertGreater(fail_on, 5)
                self.assertTrue(result.ok, result)
                self.assertEqual(self.decision_ids(), [("accept", 1, 1)])

    def test_g6_every_accept_command_read_error_fails_closed(self):
        for fail_on in range(1, 60):
            reached, code, row, _ = self.cli_with_read_fault(fail_on, "accept")
            if not reached:
                break
        self.assertGreater(fail_on, 5)
        self.assertEqual((code, row["accepted"]), (0, True), row)
        self.assertEqual(self.decision_ids(), [("accept", 1, 1)])

    def test_g6_every_open_pr_read_error_fails_closed(self):
        self.assertTrue(self.api_accept(attempt=1, fence=1).ok)
        for fail_on in range(1, 60):
            reached, code, row, calls = self.cli_with_read_fault(fail_on, "open-pr")
            if not reached:
                break
        self.assertGreater(fail_on, 5)
        self.assertEqual((code, row["opened"]), (0, True), row)
        self.assertTrue(any(argv[:3] == ["gh", "pr", "create"] for argv, _ in calls))
