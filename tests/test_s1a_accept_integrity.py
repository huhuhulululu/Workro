"""Failure fixtures for accept integrity (attempt lock, fail-closed reads, API/CLI open-pr parity)."""

from __future__ import annotations

import sys
import threading
import unittest

from tests.test_accept_remote_guard import _py
from tests.test_s1a_review_roles import ROLES, _ReviewedWriterCase
from workro import accept
from workro.ledger import Ledger


class _FlakyReadLedger(Ledger):
    """Ledger subclass whose first read_events raises OSError and later reads delegate to parent."""

    def __init__(self, state_dir: str) -> None:
        super().__init__(state_dir)
        self.read_calls = 0

    def read_events(self):
        self.read_calls += 1
        if self.read_calls == 1:
            raise OSError("synthetic ledger read error")
        return super().read_events()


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

    def _make_verify_runners(self):
        state_lock = threading.Lock()
        active = {"current": 0, "max": 0}
        t1_in_verify = threading.Event()
        t2_in_verify = threading.Event()
        release_t1 = threading.Event()

        def _track_verify(entered_event, wait_event, argv, kwargs):
            with state_lock:
                active["current"] += 1
                active["max"] = max(active["max"], active["current"])
            entered_event.set()
            try:
                if wait_event is not None:
                    self.assertTrue(wait_event.wait(timeout=10.0), "timed out waiting to release verify")
                return accept.default_runner(argv, **kwargs)
            finally:
                with state_lock:
                    active["current"] -= 1

        def runner_one(argv, **kwargs):
            if list(argv[:2]) == [sys.executable, "-c"]:
                return _track_verify(t1_in_verify, release_t1, argv, kwargs)
            return accept.default_runner(argv, **kwargs)

        def runner_two(argv, **kwargs):
            if list(argv[:2]) == [sys.executable, "-c"]:
                return _track_verify(t2_in_verify, None, argv, kwargs)
            return accept.default_runner(argv, **kwargs)

        return runner_one, runner_two, t1_in_verify, t2_in_verify, release_t1, active

    def test_g1_concurrent_accepts_same_ids_produce_one_accept(self):
        for role in ROLES:
            self.add_review(role)
        runner_one, runner_two, t1_in_verify, t2_in_verify, release_t1, active = self._make_verify_runners()
        results = {}

        def run_first():
            results["first"] = accept.accept_worker_result(
                **self._accept_kwargs(attempt=1, fence=1, runner=runner_one)
            )

        def run_second():
            results["second"] = accept.accept_worker_result(
                **self._accept_kwargs(attempt=1, fence=1, runner=runner_two)
            )

        t1 = threading.Thread(target=run_first)
        t2 = threading.Thread(target=run_second)
        t1.start()
        self.assertTrue(t1_in_verify.wait(timeout=10.0))
        t2.start()
        second_overlapped = t2_in_verify.wait(timeout=1.5)
        release_t1.set()
        t1.join(timeout=15.0)
        t2.join(timeout=15.0)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())

        self.assertFalse(second_overlapped)
        self.assertEqual(active["max"], 1)
        self.assertTrue(results["first"].ok, results["first"])
        self.assertTrue(results["second"].ok, results["second"])
        decisions = self._writer_decisions()
        self.assertEqual([ev["type"] for ev in decisions], ["accept"])

        pr_code, pr = self.open_pr_cli(self.runner)
        self.assertNotEqual(pr["reason"], "missing_accept")
        self.assertEqual((pr_code, pr["opened"]), (0, True), pr)

    def test_g2_explicit_and_default_ids_share_attempt_lock(self):
        for role in ROLES:
            self.add_review(role)
        runner_one, runner_two, t1_in_verify, t2_in_verify, release_t1, active = self._make_verify_runners()
        results = {}

        def run_explicit():
            results["explicit"] = accept.accept_worker_result(
                **self._accept_kwargs(attempt=1, fence=1, runner=runner_one)
            )

        def run_defaults():
            results["defaults"] = accept.accept_worker_result(
                **self._accept_kwargs(runner=runner_two)
            )

        t1 = threading.Thread(target=run_explicit)
        t2 = threading.Thread(target=run_defaults)
        t1.start()
        self.assertTrue(t1_in_verify.wait(timeout=10.0))
        t2.start()
        second_overlapped = t2_in_verify.wait(timeout=1.5)
        release_t1.set()
        t1.join(timeout=15.0)
        t2.join(timeout=15.0)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())

        self.assertFalse(second_overlapped)
        self.assertEqual(active["max"], 1)
        self.assertTrue(results["explicit"].ok, results["explicit"])
        self.assertTrue(results["defaults"].ok, results["defaults"])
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

        runner_one, runner_two, t1_in_verify, t2_in_verify, release_t1, _active = self._make_verify_runners()
        results = {}

        def run_first():
            results["first"] = accept.accept_worker_result(
                **self._accept_kwargs(ledger=_RevokeAfterAcceptLedger(self.state), attempt=1, fence=1, runner=runner_one)
            )

        def run_second():
            results["second"] = accept.accept_worker_result(
                **self._accept_kwargs(ledger=Ledger(self.state), attempt=1, fence=1, runner=runner_two)
            )

        t1 = threading.Thread(target=run_first)
        t2 = threading.Thread(target=run_second)
        t1.start()
        self.assertTrue(t1_in_verify.wait(timeout=10.0))
        t2.start()
        if t2_in_verify.wait(timeout=1.5):
            t2.join(timeout=15.0)
        release_t1.set()
        t1.join(timeout=15.0)
        t2.join(timeout=15.0)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())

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
        ledger.append_many([
            {
                "type": "accept",
                "node": "impl-1",
                "node_type": "implement",
                "repo": self.REPO,
                "commit": self.base_sha,
                "sha": self.tip,
                "diff_sha256": self.diff,
                "family": "openai",
                "status": "accepted",
                "exit_code": 0,
                "attempt": 1,
                "fence": 1,
                "timestamp": 800.0,
            },
            {
                "type": "reject",
                "node": "impl-1",
                "node_type": "implement",
                "repo": self.REPO,
                "commit": self.base_sha,
                "sha": self.tip,
                "diff_sha256": self.diff,
                "reason": "verdict_digest_mismatch",
                "status": "rejected",
                "attempt": 1,
                "fence": 1,
                "timestamp": 801.0,
            },
        ])
        before_bytes = self.ledger_bytes()
        before_events = ledger.read_events()

        recorded = []

        def fake_runner(argv, **kwargs):
            recorded.append(list(argv))
            return accept.CommandResult(0, "", "")

        flaky_ledger = _FlakyReadLedger(self.state)
        res = accept.open_pr(
            self.writer,
            self.REPO,
            "feat/g4",
            "main",
            self.tip,
            "title",
            "body",
            push_url=f"https://github.com/{self.REPO}.git",
            ledger=flaky_ledger,
            node="impl-1",
            diff_sha256=self.diff,
            runner=fake_runner,
            now=802.0,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "corrupt_ledger")
        self.assertIsNone(res.ledger_event)
        self.assertEqual(flaky_ledger.read_calls, 1)
        self.assertFalse(any(cmd[0] == "git" and "push" in cmd for cmd in recorded))
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "create"] for cmd in recorded))
        self.assertEqual(recorded, [])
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

        api_calls = []

        def api_runner(argv, **kwargs):
            api_calls.append(list(argv))
            return accept.CommandResult(0, "", "")

        api_res = accept.open_pr(
            self.writer,
            self.REPO,
            "feat/g5",
            "main",
            self.tip,
            "title",
            "body",
            push_url=f"https://github.com/{self.REPO}.git",
            ledger=Ledger(self.state),
            node="impl-1",
            diff_sha256=self.diff,
            runner=api_runner,
            now=905.0,
        )
        self.assertFalse(api_res.ok)
        self.assertEqual(api_res.reason, "missing_accept")
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "create"] for cmd in api_calls))
        self.assertFalse(any(cmd[0] == "git" and "push" in cmd for cmd in api_calls))

    def test_accept_ledger_read_error_fails_closed_without_side_effects(self):
        for role in ROLES:
            self.add_review(role)
        before_bytes = self.ledger_bytes()
        before_events = Ledger(self.state).read_events()

        for kwargs in (
            dict(attempt=1, fence=1),
            dict(),
        ):
            with self.subTest(kwargs=kwargs):
                flaky = _FlakyReadLedger(self.state)
                res = accept.accept_worker_result(**self._accept_kwargs(ledger=flaky, **kwargs))
                self.assertFalse(res.ok)
                self.assertEqual(res.reason, "corrupt_ledger")
                self.assertIsNone(res.ledger_event)
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(flaky.read_events(), before_events)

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
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "create"] for cmd, _ in self.calls))
        self.assertFalse(any(cmd[:1] == ["git"] and "push" in cmd for cmd, _ in self.calls))


if __name__ == "__main__":
    unittest.main()
