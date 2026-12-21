"""Accept and open_pr integrity tests for ledger read failures and API/CLI agreement."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from tests._helpers_accept_exec import (
    BASE_SHA,
    FakeRunner,
    PUSH_URL,
    REPO_NAME,
    SAMPLE_DIFF_SHA256,
    TIP_SHA,
    _create_stub_worktree,
    _seed_writer_accept,
)
from tests.test_accept_remote_guard import _ANTHROPIC, _GOOGLE, _high_risk_evidence, _py
from tests.test_high_risk_gates import _XAI
from tests.test_s1a_review_roles import ROLES, _ReviewedWriterCase
from workro import accept
from workro.ledger import Ledger, LedgerError


class _FailOnNthReadLedger(Ledger):
    """Ledger subclass that raises a configured error on one 1-indexed read_events call."""

    def __init__(self, state_dir: str, *, fail_on: int, exc: BaseException):
        super().__init__(state_dir)
        self.fail_on = fail_on
        self.exc = exc
        self.read_calls = 0

    def read_events(self):
        self.read_calls += 1
        if self.read_calls == self.fail_on:
            raise self.exc
        return super().read_events()


def _has_push_or_pr_create(calls) -> bool:
    for item in calls:
        argv = item[0]
        if not argv:
            continue
        if argv[0] == "git" and "push" in argv:
            return True
        if argv[:3] == ["gh", "pr", "create"]:
            return True
    return False


class OpenPrIntegrityTests(unittest.TestCase):
    def test_g4_open_pr_read_error_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-s1s2a-g4-") as tmp_dir:
            root = Path(os.path.realpath(tmp_dir))
            worker = _create_stub_worktree(root, "worker", tip_sha=TIP_SHA)
            state_dir = str(root / "state")
            base_ledger = Ledger(state_dir)
            _seed_writer_accept(base_ledger, node="impl-1", repo=REPO_NAME, base_sha=BASE_SHA,
                                tip_sha=TIP_SHA, diff_sha256=SAMPLE_DIFF_SHA256)
            base_ledger.append({
                "type": "reject",
                "timestamp": 2.0,
                "node": "impl-1",
                "node_type": "implement",
                "repo": REPO_NAME,
                "commit": BASE_SHA,
                "sha": TIP_SHA,
                "diff_sha256": SAMPLE_DIFF_SHA256,
                "reason": "security_revoked",
                "status": "rejected",
            })
            before_events = base_ledger.read_events()

            flaky = _FailOnNthReadLedger(state_dir, fail_on=1, exc=OSError("synthetic ledger read failure"))
            runner = FakeRunner(worker_dir=worker, tip_sha=TIP_SHA)
            res = accept.open_pr(
                worker,
                REPO_NAME,
                "workro/impl-1",
                "main",
                TIP_SHA,
                "Sample PR",
                "Synthetic body",
                push_url=PUSH_URL,
                ledger=flaky,
                node="impl-1",
                diff_sha256=SAMPLE_DIFF_SHA256,
                runner=runner,
                now=10.0,
            )

            self.assertFalse(res.ok)
            self.assertEqual(res.reason, "corrupt_ledger")
            self.assertIsNone(res.ledger_event)
            self.assertEqual(flaky.read_calls, 1)
            self.assertEqual(base_ledger.read_events(), before_events)
            self.assertFalse(_has_push_or_pr_create(runner.calls))
            self.assertEqual(runner.calls, [])


class HighTierAcceptIntegrityTests(_ReviewedWriterCase):
    TIER = "high"

    def _call_direct_open_pr(self, ledger: Ledger, runner: FakeRunner):
        return accept.open_pr(
            self.writer,
            self.REPO,
            "workro/impl-1",
            "main",
            self.tip,
            "Sample PR",
            "Synthetic body",
            push_url=f"https://github.com/{self.REPO}.git",
            ledger=ledger,
            node="impl-1",
            diff_sha256=self.diff,
            runner=runner,
            now=20.0,
        )

    def test_g5_api_and_cli_agree_after_security_revocation(self) -> None:
        for role in ROLES:
            self.add_review(role)
        code, row = self.accept_cli(self.runner, list(self.reviews))
        self.assertEqual((code, row["accepted"]), (0, True), row)

        security_node = self.reviews[2]
        Ledger(self.state).append({
            "type": "reject",
            "timestamp": 11.0,
            "node": security_node,
            "node_type": "review",
            "repo": self.REPO,
            "commit": self.base_sha,
            "sha": self.tip,
            "diff_sha256": self.diff,
            "reason": "security_revoked",
            "status": "rejected",
        })

        rej_code, rej_row = self.accept_cli(self.runner, list(self.reviews))
        self.assertEqual((rej_code, rej_row["accepted"]), (1, False))
        writer_decisions = [
            ev for ev in Ledger(self.state).read_events()
            if ev.get("node") == "impl-1" and ev.get("type") in ("accept", "reject") and ev.get("node_type") != "review"
        ]
        self.assertEqual([ev["type"] for ev in writer_decisions], ["accept", "reject"])
        self.assertEqual(writer_decisions[-1]["sha"], self.tip)

        calls_before_cli = len(self.calls)
        pr_code, pr_row = self.open_pr_cli(self.runner)
        self.assertEqual((pr_code, pr_row["opened"], pr_row["reason"]), (1, False, "missing_accept"))
        self.assertFalse(_has_push_or_pr_create(self.calls[calls_before_cli:]))

        api_runner = FakeRunner(worker_dir=self.writer, tip_sha=self.tip)
        api_res = self._call_direct_open_pr(Ledger(self.state), api_runner)
        self.assertFalse(api_res.ok)
        self.assertEqual(api_res.reason, "missing_accept")
        self.assertFalse(_has_push_or_pr_create(api_runner.calls))
        self.assertEqual(api_runner.calls, [])

    def test_g6_fifth_read_error_high_tier_fails_closed(self) -> None:
        for role in ROLES:
            self.add_review(role)
        before_events = Ledger(self.state).read_events()
        flaky = _FailOnNthReadLedger(self.state, fail_on=5, exc=OSError("synthetic fifth read failure"))

        res = accept.accept_worker_result(
            ledger=flaky,
            worker_path=self.writer,
            repo=self.REPO,
            base_sha=self.base_sha,
            node="impl-1",
            risk="high",
            owned_files=["src/app.py"],
            review_nodes=list(self.reviews),
            repo_policy={"repo": self.REPO, "verify_commands": [_py("pass")]},
            now=30.0,
        )

        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "corrupt_ledger")
        self.assertIsNone(res.event_type)
        self.assertIsNone(res.ledger_event)
        self.assertEqual(flaky.read_calls, 5)
        self.assertEqual(Ledger(self.state).read_events(), before_events)

        calls_before_cli = len(self.calls)
        pr_code, pr_row = self.open_pr_cli(self.runner)
        self.assertEqual((pr_code, pr_row["opened"], pr_row["reason"]), (1, False, "missing_accept"))
        self.assertFalse(_has_push_or_pr_create(self.calls[calls_before_cli:]))

        api_runner = FakeRunner(worker_dir=self.writer, tip_sha=self.tip)
        api_res = self._call_direct_open_pr(Ledger(self.state), api_runner)
        self.assertFalse(api_res.ok)
        self.assertEqual(api_res.reason, "missing_accept")
        self.assertFalse(_has_push_or_pr_create(api_runner.calls))

    def test_ledger_error_and_early_reads_fail_closed_without_decision_event(self) -> None:
        for role in ROLES:
            self.add_review(role)
        for fail_on, exc in (
            (1, OSError("synthetic read 1")),
            (2, LedgerError("synthetic read 2")),
            (3, OSError("synthetic read 3")),
            (4, LedgerError("synthetic read 4")),
            (5, LedgerError("synthetic read 5")),
        ):
            with self.subTest(fail_on=fail_on, exc=type(exc).__name__), tempfile.TemporaryDirectory(prefix="workro-s1s2a-hi-") as tmp:
                state_copy = str(Path(os.path.realpath(tmp)) / "state")
                shutil.copytree(self.state, state_copy)
                before_events = Ledger(state_copy).read_events()
                flaky = _FailOnNthReadLedger(state_copy, fail_on=fail_on, exc=exc)
                res = accept.accept_worker_result(
                    ledger=flaky,
                    worker_path=self.writer,
                    repo=self.REPO,
                    base_sha=self.base_sha,
                    node="impl-1",
                    risk="high",
                    owned_files=["src/app.py"],
                    review_nodes=list(self.reviews),
                    repo_policy={"repo": self.REPO, "verify_commands": [_py("pass")]},
                    now=31.0,
                )
                self.assertEqual((res.ok, res.reason, res.event_type, res.ledger_event), (False, "corrupt_ledger", None, None))
                self.assertEqual(flaky.read_calls, fail_on)
                self.assertEqual(Ledger(state_copy).read_events(), before_events)

    def test_cli_accept_and_open_pr_read_errors_fail_closed(self) -> None:
        for role in ROLES:
            self.add_review(role)

        # CLI accept fails closed on OSError / LedgerError during early ledger reads (including scheduler build).
        for fail_on, exc in ((1, OSError("cli accept read 1")), (4, LedgerError("cli accept read 4")), (5, OSError("cli accept read 5"))):
            with self.subTest(cmd="accept", fail_on=fail_on, exc=type(exc).__name__):
                before_events = Ledger(self.state).read_events()
                orig = Ledger.read_events
                count = [0]

                def flaky_read(ledger_self, _orig=orig, _fail=fail_on, _exc=exc, _cnt=count):
                    _cnt[0] += 1
                    if _cnt[0] == _fail:
                        raise _exc
                    return _orig(ledger_self)

                with mock.patch.object(Ledger, "read_events", flaky_read):
                    code, row = self.accept_cli(self.runner, list(self.reviews))
                self.assertEqual((code, row["accepted"], row["reason"]), (1, False, "corrupt_ledger"))
                self.assertEqual(Ledger(self.state).read_events(), before_events)

        # After a real accept, CLI open-pr fails closed on OSError / LedgerError without pushing or calling gh.
        acc_code, acc_row = self.accept_cli(self.runner, list(self.reviews))
        self.assertEqual((acc_code, acc_row["accepted"]), (0, True), acc_row)
        for fail_on, exc in ((1, OSError("cli open-pr read 1")), (4, LedgerError("cli open-pr read 4")), (7, OSError("cli open-pr read 7"))):
            with self.subTest(cmd="open-pr", fail_on=fail_on, exc=type(exc).__name__):
                before_events = Ledger(self.state).read_events()
                calls_before = len(self.calls)
                orig = Ledger.read_events
                count = [0]

                def flaky_read(ledger_self, _orig=orig, _fail=fail_on, _exc=exc, _cnt=count):
                    _cnt[0] += 1
                    if _cnt[0] == _fail:
                        raise _exc
                    return _orig(ledger_self)

                with mock.patch.object(Ledger, "read_events", flaky_read):
                    pr_code, pr_row = self.open_pr_cli(self.runner)
                self.assertEqual((pr_code, pr_row["opened"], pr_row["reason"]), (1, False, "corrupt_ledger"))
                self.assertEqual(Ledger(self.state).read_events(), before_events)
                self.assertFalse(_has_push_or_pr_create(self.calls[calls_before:]))


class NormalTierAcceptIntegrityTests(_ReviewedWriterCase):
    TIER = "normal"

    def test_g6_fourth_read_error_normal_tier_fails_closed(self) -> None:
        self.add_review(None)
        before_events = Ledger(self.state).read_events()
        flaky = _FailOnNthReadLedger(self.state, fail_on=4, exc=OSError("synthetic fourth read failure"))

        res = accept.accept_worker_result(
            ledger=flaky,
            worker_path=self.writer,
            repo=self.REPO,
            base_sha=self.base_sha,
            node="impl-1",
            risk="normal",
            owned_files=["src/app.py"],
            review_nodes=list(self.reviews),
            repo_policy={"repo": self.REPO, "verify_commands": [_py("pass")]},
            now=40.0,
        )

        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "corrupt_ledger")
        self.assertIsNone(res.event_type)
        self.assertIsNone(res.ledger_event)
        self.assertEqual(flaky.read_calls, 4)
        self.assertEqual(Ledger(self.state).read_events(), before_events)

        calls_before_cli = len(self.calls)
        pr_code, pr_row = self.open_pr_cli(self.runner)
        self.assertEqual((pr_code, pr_row["opened"], pr_row["reason"]), (1, False, "missing_accept"))
        self.assertFalse(_has_push_or_pr_create(self.calls[calls_before_cli:]))

        api_runner = FakeRunner(worker_dir=self.writer, tip_sha=self.tip)
        api_res = accept.open_pr(
            self.writer,
            self.REPO,
            "workro/impl-1",
            "main",
            self.tip,
            "Sample PR",
            "Synthetic body",
            push_url=f"https://github.com/{self.REPO}.git",
            ledger=Ledger(self.state),
            node="impl-1",
            diff_sha256=self.diff,
            runner=api_runner,
            now=41.0,
        )
        self.assertFalse(api_res.ok)
        self.assertEqual(api_res.reason, "missing_accept")
        self.assertFalse(_has_push_or_pr_create(api_runner.calls))

    def test_normal_tier_scheduler_ledger_error_fails_closed(self) -> None:
        self.add_review(None)
        for fail_on, exc in ((3, OSError("normal read 3")), (4, LedgerError("normal read 4"))):
            with self.subTest(fail_on=fail_on, exc=type(exc).__name__), tempfile.TemporaryDirectory(prefix="workro-s1s2a-norm-") as tmp:
                state_copy = str(Path(os.path.realpath(tmp)) / "state")
                shutil.copytree(self.state, state_copy)
                before_events = Ledger(state_copy).read_events()
                flaky = _FailOnNthReadLedger(state_copy, fail_on=fail_on, exc=exc)
                res = accept.accept_worker_result(
                    ledger=flaky,
                    worker_path=self.writer,
                    repo=self.REPO,
                    base_sha=self.base_sha,
                    node="impl-1",
                    risk="normal",
                    owned_files=["src/app.py"],
                    review_nodes=list(self.reviews),
                    repo_policy={"repo": self.REPO, "verify_commands": [_py("pass")]},
                    now=42.0,
                )
                self.assertEqual((res.ok, res.reason, res.event_type, res.ledger_event), (False, "corrupt_ledger", None, None))
                self.assertEqual(flaky.read_calls, fail_on)
                self.assertEqual(Ledger(state_copy).read_events(), before_events)


class RemoteOpenPrReadErrorTests(unittest.TestCase):
    def test_open_remote_pr_scheduler_read_error_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-s1s2a-remote-") as tmp:
            root = Path(os.path.realpath(tmp))
            state_dir = str(root / "state")
            body = root / "body.md"
            body.write_text("Synthetic remote PR body\n", encoding="utf-8")
            ledger = Ledger(state_dir)
            info = {"base": BASE_SHA, "tip": TIP_SHA, "diff_sha": SAMPLE_DIFF_SHA256}
            _high_risk_evidence(ledger, "impl-1", info, [_ANTHROPIC, _GOOGLE, _XAI])
            ok = accept._remote_decision("ok", base_sha=BASE_SHA, tip_sha=TIP_SHA,
                                         diff_sha256=SAMPLE_DIFF_SHA256, changed_files=1)
            self.assertIsNotNone(accept.record_remote_accept_decision(
                ledger, node="impl-1", repo="owner/demo-repo", attempt=1, fence=1, result=ok, timestamp=2.0,
            ))
            before_events = ledger.read_events()

            for fail_on, exc in ((2, OSError("remote scheduler read 2")), (3, LedgerError("remote scheduler read 3"))):
                with self.subTest(fail_on=fail_on, exc=type(exc).__name__):
                    calls = []
                    flaky = _FailOnNthReadLedger(state_dir, fail_on=fail_on, exc=exc)
                    res = accept.open_remote_pr(
                        ledger=flaky,
                        node="impl-1",
                        repo="owner/demo-repo",
                        branch="workro/impl-1",
                        base_branch="main",
                        base_sha=BASE_SHA,
                        tip_sha=TIP_SHA,
                        title="Sample PR",
                        body_file=body,
                        push_url=(root / "bare.git").as_uri(),
                        runner=lambda argv, **kw: calls.append(list(argv)),
                        now=50.0,
                    )
                    self.assertFalse(res.ok)
                    self.assertEqual(res.reason, "corrupt_ledger")
                    self.assertIsNone(res.ledger_event)
                    self.assertEqual(calls, [])
                    self.assertEqual(ledger.read_events(), before_events)


if __name__ == "__main__":
    unittest.main()
