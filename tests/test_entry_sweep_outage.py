"""Automatic resume when the engine named resume, supply retries, and failed report resend."""
from __future__ import annotations

import json
import os
import subprocess
import time
import unittest
from unittest import mock

from tests.test_entry_sweep import REPO, SweepTests, age
from workro import entry, entry_sweep, host_reservations, notify

FAILED = subprocess.CompletedProcess([], 1, b"", b"connection refused")


def resume_command(run):
    return f"workro go --resume {run} --auto-resume {REPO}"


def new_order_command():
    return f"workro go '<req>' --repo {REPO} --risk normal"


def sweep_ready(path, *, seconds=200, now=None):
    base = now if now is not None else time.time()
    stamp = base - seconds
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.touch()
    os.utime(path, (stamp, stamp))


class OutageFixture(unittest.TestCase):
    def setUp(self):
        self.refresh_harness()

    def refresh_harness(self):
        self.harness = SweepTests()
        self.addCleanup(self.harness.doCleanups)
        self.harness.setUp()

    def __getattr__(self, name):
        if name == "harness":
            raise AttributeError(name)
        return getattr(self.harness, name)


class EngineResumeTests(OutageFixture):
    def _refused_engine(self, phase, *, next_command=None, **extra):
        cmd = resume_command(self.directory.name) if next_command is None else next_command
        self.save(phase=phase, status="refused", reason="plane_inflight_cap", next_command=cmd, **extra)
        sweep_ready(self.journal)
        sweep_ready(self.ledger)

    def test_resume_and_empty_command_per_phase(self):
        for phase in ("handoff", "split", "drive"):
            for cmd in (resume_command(self.directory.name), ""):
                with self.subTest(phase=phase, cmd=cmd):
                    self.refresh_harness()
                    self._refused_engine(phase, next_command=cmd)
                    delays = entry_sweep._DELAYS
                    with mock.patch.object(entry_sweep.time, "time", return_value=100_000.0) as clock:
                        sweep_ready(self.journal, now=clock.return_value)
                        sweep_ready(self.ledger, now=clock.return_value)
                        self.assertEqual(self.crash(), 1)
                        clock.return_value += delays[0]
                        self.assertEqual(self.crash(), 2)
                        clock.return_value += delays[1]
                        self.assertEqual(self.crash(), 3)
                        clock.return_value += delays[2]
                        self.assertEqual(self.sweep(), "stuck")

    def test_new_order_command_left_alone(self):
        for phase in ("handoff", "split", "drive"):
            with self.subTest(phase=phase):
                self.refresh_harness()
                self._refused_engine(phase, next_command=new_order_command())
                self.assertIsNone(self.sweep())
                self.launch.assert_not_called()


class OutageHardCapTests(OutageFixture):
    def test_ledger_progress_stucks_at_fifty_or_day(self):
        reason = "no_legal_candidate (lane busy)"
        self.save(status="refused", reason=reason, next_command=resume_command(self.directory.name))
        sweep_ready(self.journal)
        sweep_ready(self.ledger)
        now = 1_000_000.0
        with mock.patch.object(entry_sweep.time, "time", return_value=now) as clock:
            sweep_ready(self.journal, now=now)
            sweep_ready(self.ledger, now=now)
            for n in range(entry_sweep._EXTENDED_TRIES):
                self.ledger.write_text(json.dumps(dict(type="receipt", node=f"n{n}", status="failed")) + "\n")
                sweep_ready(self.ledger, now=clock.return_value)
                clock.return_value = now + n * entry_sweep._DELAYS[-1]
                self.assertEqual(self.crash(), n + 1)
            self.assertEqual(self.sweep(), "stuck")
            entry._write_json(self.record, dict(count=0, last_resume=now, progress=dict(phase="drive", rows=0, ship={}, merges={}, deploy={}),
                               first=now - entry_sweep._JOURNAL_HORIZON - 2, total=2))
            sweep_ready(self.journal)
            self.assertEqual(self.sweep(), "stuck")

    def test_backpressure_only_three_tries(self):
        row = dict(type="receipt", state="retryable_failed", status="backpressure", reason="waiting_on_human")
        self.refresh_harness()
        base = 100_000.0
        with mock.patch.object(entry_sweep.time, "time", return_value=base) as clock:
            self.save(status="refused", reason="plane_inflight_cap", next_command=resume_command(self.directory.name))
            self.ledger.write_text(json.dumps(row) + "\n")
            sweep_ready(self.journal, now=base)
            sweep_ready(self.ledger, now=base)
            self.assertEqual(self.crash(), 1)
            clock.return_value += entry_sweep._DELAYS[0]
            self.assertEqual(self.crash(), 2)
            clock.return_value += entry_sweep._DELAYS[1]
            self.assertEqual(self.crash(), 3)
            clock.return_value += entry_sweep._DELAYS[2]
            self.assertEqual(self.sweep(), "stuck")


class SupplyRetryTests(OutageFixture):
    def _supply(self, reason):
        self.refresh_harness()
        self.save(status="refused", reason=reason, next_command=resume_command(self.directory.name))
        self.ledger.write_text("")
        sweep_ready(self.journal)
        sweep_ready(self.ledger)

    def test_supply_waits_fifteen_hundred_after_third(self):
        for reason in ("base_sha_unavailable", "no_legal_candidate (x)", "two_reviewer_families_unavailable"):
            with self.subTest(reason=reason):
                self._supply(reason)
                delays = entry_sweep._DELAYS
                with mock.patch.object(entry_sweep.time, "time", return_value=500_000.0) as clock:
                    sweep_ready(self.journal, now=clock.return_value)
                    sweep_ready(self.ledger, now=clock.return_value)
                    self.assertEqual(self.crash(), 1)
                    clock.return_value += delays[0]
                    self.assertEqual(self.crash(), 2)
                    clock.return_value += delays[1]
                    self.assertEqual(self.crash(), 3)
                    clock.return_value += delays[2] - 1
                    self.assertIsNone(self.sweep())
                    clock.return_value += 1
                    self.assertEqual(self.crash(), 4)

    def test_supply_words_in_split_ship_no_extended_ceiling(self):
        self.refresh_harness()
        self.save(phase="split", status="refused", reason="no_legal_candidate", next_command=resume_command(self.directory.name))
        sweep_ready(self.journal)
        sweep_ready(self.ledger)
        self.assertFalse(entry_sweep._supply_resume(json.loads(self.journal.read_text())))
        with mock.patch.object(entry_sweep.time, "time", return_value=100_000.0) as clock:
            sweep_ready(self.journal, now=clock.return_value)
            sweep_ready(self.ledger, now=clock.return_value)
            self.assertEqual(self.crash(), 1)
            clock.return_value += entry_sweep._DELAYS[0]
            self.assertEqual(self.crash(), 2)
            clock.return_value += entry_sweep._DELAYS[1]
            self.assertEqual(self.crash(), 3)
            clock.return_value += entry_sweep._DELAYS[2]
            self.assertEqual(self.sweep(), "stuck")
        self.refresh_harness()
        self.save(phase="ship", status="refused", reason="two_reviewer_families_unavailable",
                  next_command=resume_command(self.directory.name))
        sweep_ready(self.journal)
        self.assertIsNone(self.sweep())


class GuardTests(OutageFixture):
    def test_stale_journal_left_alone(self):
        self.save(status="refused", reason="x", next_command=resume_command(self.directory.name))
        os.utime(self.journal, (1, 1))
        self.assertIsNone(self.sweep())

    def test_review_stop_left_alone(self):
        self.save(status="refused", reason="plane_inflight_cap", next_command=resume_command(self.directory.name))
        sweep_ready(self.journal)
        state = self.engine / "runs" / "t1" / "review-state.json"
        state.parent.mkdir(parents=True)
        entry._write_json(state, dict(status="needs_human", escalation="needs_human", writer_attempt=1, reviewing=False))
        self.launch.assert_not_called()
        self.assertEqual(self.sweep(), "needs_human")

    def test_ship_reason_outside_list(self):
        self.save(phase="ship", status="refused", reason="checks_failed", next_command=resume_command(self.directory.name))
        sweep_ready(self.journal)
        self.assertIsNone(self.sweep())

    def test_human_reasons_never_launch(self):
        for reason in sorted(entry_sweep._HUMAN - {"ok", "host_busy"}):
            with self.subTest(reason=reason):
                self.refresh_harness()
                self.save(status="refused", reason=reason, next_command=resume_command(self.directory.name))
                sweep_ready(self.journal)
                self.sweep()
                self.launch.assert_not_called()


class WillRetryTests(OutageFixture):
    def test_matches_decision_and_writes_nothing(self):
        self.save(status="refused", reason="plane_inflight_cap", next_command=resume_command(self.directory.name))
        sweep_ready(self.journal)
        journal = json.loads(self.journal.read_text())
        self.assertTrue(entry_sweep.will_retry(self.directory, journal, REPO))
        self.assertEqual(self.crash(), 1)
        base = 100_000.0
        with mock.patch.object(entry_sweep.time, "time", return_value=base) as clock:
            sweep_ready(self.journal, now=base)
            journal = json.loads(self.journal.read_text())
            self.assertTrue(entry_sweep.will_retry(self.directory, journal, REPO))
            before = set(self.directory.iterdir())
            self.assertIsNone(self.sweep())
            self.assertEqual(set(self.directory.iterdir()), before)
            clock.return_value += entry_sweep._DELAYS[0]
            journal = json.loads(self.journal.read_text())
            self.assertTrue(entry_sweep.will_retry(self.directory, journal, REPO))
        self.save(status="done")
        journal = json.loads(self.journal.read_text())
        self.assertFalse(entry_sweep.will_retry(self.directory, journal, REPO))


class FailedReportResendTests(OutageFixture):
    def _failed_notify(self, *, seconds_ago=400):
        entry._write_json(self.directory / "notify.json", dict(outcome="failed", error="x"))
        t = time.time() - seconds_ago
        os.utime(self.directory / "notify.json", (t, t))
        sweep_ready(self.journal)

    def test_done_failed_resend_once(self):
        self.save(status="done", reason="ok")
        self._failed_notify()
        self.assertIsNone(self.sweep())
        self.assertEqual(self.send.call_count, 1)
        entry._write_json(self.directory / "notify.json", dict(outcome="sent", report_sha256="a" * 64))
        self.send.reset_mock()
        self.assertIsNone(self.sweep())
        self.send.assert_not_called()

    def test_too_young_no_send(self):
        self.save(status="done")
        self._failed_notify(seconds_ago=10)
        self.assertIsNone(self.sweep())
        self.send.assert_not_called()

    def test_max_two_per_scan(self):
        root = self.state / "entry"
        now = time.time()
        for name, notify_at in (("two", now - 500), ("three", now - 400)):
            path = root / name
            path.mkdir()
            engine = path / "engine"
            engine.mkdir()
            host_reservations.register_state_dir(engine)
            doc = dict(self.doc, run=name, status="done", reason="ok", state_dir=str(engine))
            entry._write_json(path / "journal.json", doc)
            entry._write_json(path / "notify.json", dict(outcome="failed"))
            os.utime(path / "journal.json", (now - 200, now - 200))
            os.utime(path / "notify.json", (notify_at, notify_at))
        self.save(status="done")
        self._failed_notify(seconds_ago=600)
        self.assertIsNone(self.sweep())
        self.assertEqual(self.send.call_count, 2)

    def test_no_resend_when_resumed_this_scan(self):
        self.save(status="refused", reason="run_busy", next_command=resume_command(self.directory.name))
        sweep_ready(self.journal)
        self._failed_notify()
        self.assertEqual(self.sweep(), "resume")
        self.send.assert_not_called()

    def test_failed_resume_report_no_sweep_notified(self):
        self.save(status="refused", reason="run_busy", next_command=resume_command(self.directory.name))
        sweep_ready(self.journal)
        self.send.side_effect = [FAILED]
        with mock.patch.object(entry, "_run", return_value=entry._refused("drive", "head_moved")):
            self.resume()
        self.assertEqual(notify.notify(self.directory, dict(repo=REPO, phase="drive", state="refused", reason="head_moved"),
                                       self.doc["origin"], "handoff"), "failed")
        self.assertFalse((self.directory / "sweep-notified").exists())


if __name__ == "__main__":
    unittest.main()