"""Regression tests for Item 620 PR A (Ultrareview sweep, redclass, ledger hardening).

Covers all 6 verified findings:
1. [S1-1] entry_sweep tolerates torn trailing ledger fragments after committed rows
          while still failing closed on corrupt complete lines or lone fragments.
2. [S1-2] entry_sweep resets the overall 24h/50-try retry budget on forward progress
          or clean recovery (wait exit, phase/wave advance, manual resume after stuck,
          busy-only recovery) while preserving stuck caps on unrecovered retry loops.
3. [S1-4] entry_sweep.resume_locked clears stale sweep-notified after clean recovery
          so subsequent unrelated needs_human failures emit a fresh notice.
4. [S1-5] entry_sweep.sweep bounds repeated failing _release_seats attempts on
          unknown_submitted so operator notice is delivered instead of suppressed 24h.
5. [S1-3] redclass.apt_package_404 requires an apt command failure or package/fetch/404
          error signal so bare token `apt` in test paths/messages stays test_red.
6. [S1-7] ledger._validate_dict_against_schema runs _scan_raw_string on every element
          of str_list fields (acceptance, review_nodes, review_families, review_rework_paths).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from workro import cli, entry, entry_sweep, host_reservations, notify
from workro.ledger import Ledger, LedgerError, validate_event
from workro.redclass import classify_failure

REPO = entry.GO_REPOS[0]
DAY = 24 * 3600
RESUME_CMD = "workro go --resume example"

# Synthetic sensitive patterns assembled from fragments so static leak scanners
# never flag literal credentials, paths, or addresses in test source.
_SK_TOKEN = "sk" + "-placeholder1234567890"
_GH_TOKEN = "gh" + "p_placeholder1234567890abcdef"
_AKIA_TOKEN = "AK" + "IAPLACEHOLDER00001"
_PEM_HEADER = "-----BEGIN RSA " + "PRIVATE" + " KEY-----"
_SYNTH_EMAIL = "user-a" + "@" + "example.invalid"
_SYNTH_HOME_PATH = "/".join(["", "ho" + "me", "user-a", "workspace"])
_SYNTH_TILDE_PATH = "~" + "/.placeholder/token"


def _age(path: Path, ts: float = 1.0) -> None:
    os.utime(path, (ts, ts))


class SweepHardeningBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-i620-a-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.state = self.root / "state"
        self.cfg = self.root / "config"
        self.cfg.mkdir(mode=0o700)
        self.directory = self.state / "entry" / "example"
        self.engine = self.directory / "engine"
        self.engine.mkdir(parents=True)
        self.journal = self.directory / "journal.json"
        self.record = self.directory / "resumes.json"
        self.ledger_path = self.engine / "ledger.jsonl"
        self.env = {
            "HOME": str(self.root),
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.defpath,
            "WORKRO_CONFIG_DIR": str(self.cfg),
            "WORKRO_STATE_DIR": str(self.state),
            "ORCA_AGENT_SESSION_ID": "caller",
            "ORCA_AGENT_SESSION_SPAWN_TOKEN": "synthetic-token",
        }
        self._patch(mock.patch.dict(os.environ, self.env, clear=True))
        host_reservations.register_state_dir(self.engine, config_dir=self.cfg)
        self.send = mock.Mock(return_value=subprocess.CompletedProcess([], 0, b'{"ok":true}'))
        orca = SimpleNamespace(run=self.send, TimeoutExpired=subprocess.TimeoutExpired)
        self._patch(mock.patch.object(notify, "subprocess", orca))
        self.launch = self._patch(mock.patch.object(subprocess, "Popen"))
        self._patch(mock.patch.object(cli._GoDeps, "landing", return_value=None))
        self._patch(mock.patch.object(cli, "_scan_soon"))
        self._patch(mock.patch.object(entry_sweep.time, "sleep"))
        self.doc = {
            "run": "example",
            "auto_resume": True,
            "repo": REPO,
            "phase": "drive",
            "status": "running",
            "state_dir": str(self.engine),
            "checkout": str(self.root),
            "reason": "",
            "next_command": "",
            "children": [],
            "merges": {},
            "hosts": [],
            "deferred": [],
            "origin": "starter",
        }
        self.save_journal()

    def _patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def save_journal(self, *, ts: float = 1.0, **changes) -> dict:
        doc = dict(self.doc, **changes)
        entry._write_json(self.journal, doc)
        _age(self.journal, ts)
        return doc

    def run_cli(self, *args: str):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(args))
        lines = out.getvalue().splitlines()
        payload = json.loads(lines[-1]) if lines else {}
        return rc, payload, err.getvalue()

    def sweep(self):
        rc, results, err = self.run_cli("go", "--sweep", "--repo", REPO)
        self.assertEqual(rc, 0, err)
        return results.get("example")

    def auto_resume(self):
        self.assertEqual(self.sweep(), "resume")
        cmd, options = self.launch.call_args
        with mock.patch.dict(os.environ, options["env"], clear=True):
            return self.run_cli(*cmd[0][1:])


class TornLedgerTailSweepTests(SweepHardeningBase):
    """[S1-1] Tolerate torn trailing ledger fragments while failing closed on real corruption."""

    def test_torn_tail_after_valid_rows_still_resumes(self) -> None:
        committed = [
            {"type": "claim", "node": "task-1-impl", "node_type": "implement", "attempt": 1, "fence": 1},
            {"type": "submit", "node": "task-1-impl", "node_type": "implement", "attempt": 1, "fence": 1,
             "status": "submitted", "state": "submitted", "sample_ref": "ctx-1", "placement": "local"},
        ]
        raw = "".join(json.dumps(r) + "\n" for r in committed).encode("utf-8") + b'{"type":"receipt","node":"task-1-impl"'
        self.ledger_path.write_bytes(raw)
        _age(self.ledger_path)

        journal = json.loads(self.journal.read_text(encoding="utf-8"))
        self.assertEqual(entry_sweep._decision(self.directory, journal, REPO)[0], "resume")
        self.assertEqual(entry_sweep._look(self.directory)[1], "resume")
        self.assertTrue(entry_sweep.will_retry(self.directory, journal, REPO))
        self.assertEqual(self.sweep(), "resume")

    def test_torn_tail_preserves_person_stop_and_collect_limit_resume(self) -> None:
        # 1. Operator release before a torn tail still stops auto-resume via _person_stop.
        rows = [
            {"type": "claim", "node": "task-1-impl", "node_type": "implement", "attempt": 1, "fence": 1},
            {"type": "release", "node": "task-1-impl", "node_type": "implement", "status": "released",
             "reason": "operator_stop"},
        ]
        self.ledger_path.write_bytes(
            "".join(json.dumps(r) + "\n" for r in rows).encode("utf-8") + b'{"type":"receipt","node":"x'
        )
        _age(self.ledger_path)
        self.assertEqual(entry_sweep._person_stop(self.directory), "operator_stopped")
        self.assertEqual(self.sweep(), "operator_stopped")

        # 2. Open collect_timeout receipt before a torn tail still resumes via _collect_limit_resume.
        writer = {"node": "task-1-impl", "node_type": "implement", "attempt": 1, "fence": 1,
                  "sample_ref": "ctx-open", "placement": "remote-a"}
        collect_rows = [
            dict(writer, type="claim"),
            dict(writer, type="submit", status="submitted", state="submitted"),
            dict(writer, type="receipt", state="retryable_failed", status="backpressure",
                 reason="collect_timeout", exit_code=20),
        ]
        self.ledger_path.write_bytes(
            "".join(json.dumps(r) + "\n" for r in collect_rows).encode("utf-8") + b'{"type":"supervisor_message"'
        )
        _age(self.ledger_path)
        reason = "collect task-1-impl did not complete (status='needs_human', rc=1): collect_timeout (limit 5400s)"
        journal = self.save_journal(status="refused", reason=reason)
        self.assertTrue(entry_sweep._collect_limit_resume(journal, self.directory))
        self.assertEqual(entry_sweep._decision(self.directory, journal, REPO)[0], "resume")
        self.assertEqual(self.sweep(), "resume")

    def test_corrupt_complete_lines_and_lone_fragment_still_fail_closed(self) -> None:
        valid = json.dumps({"type": "claim", "node": "n-1", "attempt": 1, "fence": 1}).encode("utf-8") + b"\n"
        bad_payloads = (
            ("corrupt_complete_line", valid + b"{corrupt\n"),
            ("corrupt_complete_before_torn_tail", valid + b"{corrupt\n" + b'{"type":"sub'),
            ("unknown_event_type_line", valid + b'{"type":"not_real"}\n'),
            ("lone_fragment_without_valid_rows", b'{"type":"claim","node":"n-1"'),
        )
        for label, payload in bad_payloads:
            with self.subTest(case=label):
                (self.directory / "sweep-notified").unlink(missing_ok=True)
                (self.directory / "notify.json").unlink(missing_ok=True)
                self.ledger_path.write_bytes(payload)
                _age(self.ledger_path)
                journal = json.loads(self.journal.read_text(encoding="utf-8"))
                self.assertFalse(entry_sweep.will_retry(self.directory, journal, REPO))
                self.assertEqual(entry_sweep._look(self.directory)[1], "ledger_unreadable")
                self.assertEqual(self.sweep(), "ledger_unreadable")

    def test_whitespace_only_and_lone_fragment_parity_with_ledger_read_events(self) -> None:
        ledger = Ledger(str(self.engine))
        for label, payload in (("space_newline", b" \n"), ("spaces_only", b"   "), ("blank_lines", b"\n  \n")):
            with self.subTest(case=label):
                self.ledger_path.write_bytes(payload)
                self.assertEqual(ledger.read_events(), [])
                self.assertEqual(entry_sweep._read_ledger_events(self.engine), [])

        for label, payload in (("lone_brace", b"{"), ("space_nl_brace", b" \n{"), ("nl_brace", b"\n{")):
            with self.subTest(case=label):
                self.ledger_path.write_bytes(payload)
                with self.assertRaises(LedgerError):
                    ledger.read_events()
                with self.assertRaises(host_reservations.HostReservationError) as ctx:
                    entry_sweep._read_ledger_events(self.engine)
                self.assertEqual(ctx.exception.code, "ledger_unreadable")


class SweepBudgetResetTests(SweepHardeningBase):
    """[S1-2] Reset 24h/50-try budget on wait exit, phase/wave advance, or manual resume."""

    def setUp(self) -> None:
        super().setUp()
        self.start = time.time() + 1000
        self.clock = self._patch(mock.patch.object(time, "time", return_value=self.start))
        self._patch(mock.patch.object(entry_sweep.time, "time", side_effect=lambda: self.clock.return_value))

    def _stamp(self, age_s: float = 400.0) -> None:
        ts = self.clock.return_value - age_s
        for p in (self.journal, self.ledger_path, self.directory / "notify.json"):
            if p.exists():
                _age(p, ts)

    def test_waiting_past_24h_then_fresh_fault_gets_fresh_budget(self) -> None:
        self.save_journal(status="waiting", reason="awaiting_files")
        self._stamp()
        waiting_result = dict(entry._refused("drive", "awaiting_files"), status="waiting")
        with mock.patch.object(entry, "_run", return_value=waiting_result):
            self.assertEqual(self.auto_resume()[0], 20)
        rec = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(rec["waiting"], "awaiting_files")
        self.assertEqual(rec["first"], self.start)

        # More than 24h later, files arrive and the run hits its first transient engine fault.
        self.clock.return_value = self.start + DAY + 600
        journal = self.save_journal(status="refused", reason="plane_inflight_cap", next_command=RESUME_CMD)
        self._stamp()
        action, next_rec = entry_sweep._decision(self.directory, journal, REPO)
        self.assertEqual(action, "resume")
        self.assertEqual(next_rec["first"], self.clock.return_value)
        self.assertEqual(next_rec["total"], 1)
        self.assertEqual(next_rec["count"], 1)
        self.assertTrue(entry_sweep.will_retry(self.directory, journal, REPO))

    def test_phase_and_wave_advancement_past_24h_reset_budget(self) -> None:
        # Phase advancement: split -> drive after >24h.
        self.save_journal(phase="split", status="refused", reason="plane_inflight_cap", next_command=RESUME_CMD)
        self._stamp()
        with mock.patch.object(entry, "_run", return_value=entry._refused("split", "plane_inflight_cap")):
            self.auto_resume()
        self.clock.return_value = self.start + DAY + 600
        journal = self.save_journal(phase="drive", status="refused", reason="plane_inflight_cap",
                                    next_command=RESUME_CMD)
        self._stamp()
        action, next_rec = entry_sweep._decision(self.directory, journal, REPO)
        self.assertEqual(action, "resume")
        self.assertEqual((next_rec["first"], next_rec["total"]), (self.clock.return_value, 1))

        # Wave advancement: wave 1 -> wave 2 after another >24h.
        entry._write_json(self.record, next_rec)
        self.clock.return_value += DAY + 600
        journal = self.save_journal(phase="drive", wave=2, status="refused", reason="plane_inflight_cap",
                                    next_command=RESUME_CMD)
        self._stamp()
        action2, next_rec2 = entry_sweep._decision(self.directory, journal, REPO)
        self.assertEqual(action2, "resume")
        self.assertEqual((next_rec2["first"], next_rec2["total"], next_rec2["wave"]),
                         (self.clock.return_value, 1, 2))

    def test_busy_only_resume_past_24h_does_not_trip_immediate_stuck(self) -> None:
        self.save_journal(status="refused", reason="host_busy")
        self._stamp()
        with mock.patch.object(entry, "_run", return_value=entry._refused("drive", "host_busy")):
            self.auto_resume()
        self.clock.return_value = self.start + DAY + 600
        journal = self.save_journal(status="refused", reason="plane_inflight_cap", next_command=RESUME_CMD)
        self._stamp()
        action, next_rec = entry_sweep._decision(self.directory, journal, REPO)
        self.assertEqual(action, "resume")
        self.assertEqual((next_rec["first"], next_rec["total"]), (self.clock.return_value, 1))

    def test_manual_resume_after_stuck_grants_fresh_budget(self) -> None:
        self.save_journal(status="refused", reason="plane_inflight_cap", next_command=RESUME_CMD)
        self._stamp()
        entry._write_json(self.record, {
            "count": 2,
            "total": 50,
            "first": self.start - DAY - 10,
            "last_resume": self.start - 2000,
            "wave": 1,
            "progress": {"phase": "drive", "rows": 0, "ship": {}, "merges": {}, "deploy": {}},
        })
        self.assertEqual(self.sweep(), "stuck")
        self.assertTrue((self.directory / "stuck").exists())
        self.assertTrue(json.loads(self.record.read_text(encoding="utf-8")).get("stuck_notified"))

        # Manual `go --resume` clears `stuck` marker and runs the driver.
        with mock.patch.object(entry, "_run", return_value=entry._refused("drive", "plane_inflight_cap")):
            self.run_cli("--state-dir", str(self.state), "go", "--resume", "example")
        self.assertFalse((self.directory / "stuck").exists())
        self._stamp()
        journal = json.loads(self.journal.read_text(encoding="utf-8"))
        action, next_rec = entry_sweep._decision(self.directory, journal, REPO)
        self.assertEqual(action, "resume")
        self.assertEqual((next_rec["first"], next_rec["total"]), (self.clock.return_value, 1))

    def test_unrecovered_loop_still_hits_horizon_and_attempt_cap(self) -> None:
        journal = self.save_journal(status="refused", reason="plane_inflight_cap", next_command=RESUME_CMD)
        self._stamp()
        # Horizon exceeded with no forward progress -> stuck.
        entry._write_json(self.record, {
            "count": 1,
            "total": 5,
            "first": self.start - DAY - 1,
            "last_resume": self.start - 2000,
            "wave": 1,
            "progress": {"phase": "drive", "rows": 0, "ship": {}, "merges": {}, "deploy": {}},
        })
        self.assertEqual(entry_sweep._decision(self.directory, journal, REPO)[0], "stuck")
        self.assertFalse(entry_sweep.will_retry(self.directory, journal, REPO))

    def test_waiting_then_busy_retry_loop_consumes_reset_and_hits_stuck(self) -> None:
        self.save_journal(status="waiting", reason="awaiting_files")
        self._stamp()
        waiting_result = dict(entry._refused("drive", "awaiting_files"), status="waiting")
        with mock.patch.object(entry, "_run", return_value=waiting_result):
            self.assertEqual(self.auto_resume()[0], 20)
        self.assertEqual(json.loads(self.record.read_text(encoding="utf-8"))["waiting"], "awaiting_files")

        # Exit waiting into a retryable engine refusal, then repeatedly return host_busy.
        self.clock.return_value = self.start + DAY + 600
        reset_anchor = self.clock.return_value
        self.save_journal(status="refused", reason="plane_inflight_cap", next_command=RESUME_CMD)
        self._stamp()
        with mock.patch.object(entry, "_run", return_value=entry._refused("drive", "host_busy")):
            for expected_total in range(1, entry_sweep._SUPPLY_TRIES + 1):
                self.auto_resume()
                rec = json.loads(self.record.read_text(encoding="utf-8"))
                self.assertNotIn("waiting", rec)
                self.assertEqual(rec["first"], reset_anchor)
                self.assertEqual(rec["total"], expected_total)
                self.clock.return_value += 60
                self._stamp()
        self.assertEqual(self.sweep(), "stuck")
        self.assertTrue((self.directory / "stuck").exists())

    def test_phase_advance_then_busy_retry_loop_consumes_reset_and_hits_stuck(self) -> None:
        self.save_journal(phase="split", status="refused", reason="plane_inflight_cap", next_command=RESUME_CMD)
        self._stamp()
        with mock.patch.object(entry, "_run", return_value=entry._refused("split", "plane_inflight_cap")):
            self.auto_resume()
        self.assertEqual(json.loads(self.record.read_text(encoding="utf-8"))["progress"]["phase"], "split")

        # Advance split -> drive, then repeatedly return host_busy past the 24h horizon.
        self.clock.return_value = self.start + 600
        reset_anchor = self.clock.return_value
        self.save_journal(phase="drive", status="refused", reason="plane_inflight_cap", next_command=RESUME_CMD)
        self._stamp()
        with mock.patch.object(entry, "_run", return_value=entry._refused("drive", "host_busy")):
            self.auto_resume()
            rec = json.loads(self.record.read_text(encoding="utf-8"))
            self.assertEqual(rec["progress"]["phase"], "drive")
            self.assertEqual((rec["first"], rec["total"]), (reset_anchor, 1))

            # Subsequent busy retries must NOT reset first again; after 24h the run hits stuck.
            self.clock.return_value = reset_anchor + 3600
            self._stamp()
            self.auto_resume()
            rec2 = json.loads(self.record.read_text(encoding="utf-8"))
            self.assertEqual((rec2["first"], rec2["total"]), (reset_anchor, 2))

        self.clock.return_value = reset_anchor + DAY + 1
        self._stamp()
        self.assertEqual(self.sweep(), "stuck")
        self.assertTrue((self.directory / "stuck").exists())

        # 50-try cap reached with no forward progress -> stuck.
        entry._write_json(self.record, {
            "count": 1,
            "total": 50,
            "first": self.start - 1000,
            "last_resume": self.start - 2000,
            "wave": 1,
            "progress": {"phase": "drive", "rows": 0, "ship": {}, "merges": {}, "deploy": {}},
        })
        self.assertEqual(entry_sweep._decision(self.directory, journal, REPO)[0], "stuck")
        self.assertFalse(entry_sweep.will_retry(self.directory, journal, REPO))

    def test_waiting_then_busy_retry_loop_consumes_reset_and_hits_stuck(self) -> None:
        self.save_journal(status="waiting", reason="awaiting_files")
        self._stamp()
        waiting_result = dict(entry._refused("drive", "awaiting_files"), status="waiting")
        with mock.patch.object(entry, "_run", return_value=waiting_result):
            self.assertEqual(self.auto_resume()[0], 20)
        self.assertEqual(json.loads(self.record.read_text(encoding="utf-8"))["waiting"], "awaiting_files")

        # Exit waiting into a retryable engine refusal, then repeatedly return host_busy.
        self.clock.return_value = self.start + DAY + 600
        reset_anchor = self.clock.return_value
        self.save_journal(status="refused", reason="plane_inflight_cap", next_command=RESUME_CMD)
        self._stamp()
        with mock.patch.object(entry, "_run", return_value=entry._refused("drive", "host_busy")):
            for expected_total in range(1, entry_sweep._SUPPLY_TRIES + 1):
                self.auto_resume()
                rec = json.loads(self.record.read_text(encoding="utf-8"))
                self.assertNotIn("waiting", rec)
                self.assertEqual(rec["first"], reset_anchor)
                self.assertEqual(rec["total"], expected_total)
                self.clock.return_value += 60
                self._stamp()
        self.assertEqual(self.sweep(), "stuck")
        self.assertTrue((self.directory / "stuck").exists())

    def test_phase_advance_then_busy_retry_loop_consumes_reset_and_hits_stuck(self) -> None:
        self.save_journal(phase="split", status="refused", reason="plane_inflight_cap", next_command=RESUME_CMD)
        self._stamp()
        with mock.patch.object(entry, "_run", return_value=entry._refused("split", "plane_inflight_cap")):
            self.auto_resume()
        self.assertEqual(json.loads(self.record.read_text(encoding="utf-8"))["progress"]["phase"], "split")

        # Advance split -> drive, then repeatedly return host_busy past the 24h horizon.
        self.clock.return_value = self.start + 600
        reset_anchor = self.clock.return_value
        self.save_journal(phase="drive", status="refused", reason="plane_inflight_cap", next_command=RESUME_CMD)
        self._stamp()
        with mock.patch.object(entry, "_run", return_value=entry._refused("drive", "host_busy")):
            self.auto_resume()
            rec = json.loads(self.record.read_text(encoding="utf-8"))
            self.assertEqual(rec["progress"]["phase"], "drive")
            self.assertEqual((rec["first"], rec["total"]), (reset_anchor, 1))

            # Subsequent busy retries must NOT reset first again; after 24h the run hits stuck.
            self.clock.return_value = reset_anchor + 3600
            self._stamp()
            self.auto_resume()
            rec2 = json.loads(self.record.read_text(encoding="utf-8"))
            self.assertEqual((rec2["first"], rec2["total"]), (reset_anchor, 2))

        self.clock.return_value = reset_anchor + DAY + 1
        self._stamp()
        self.assertEqual(self.sweep(), "stuck")
        self.assertTrue((self.directory / "stuck").exists())


class SweepNotifiedRecoveryTests(SweepHardeningBase):
    """[S1-4] Clear stale sweep-notified after clean recovery so future needs_human notifies."""

    def test_recovered_run_emits_new_notice_on_later_needs_human(self) -> None:
        marker = self.directory / "sweep-notified"
        # 1. Transient non-stuck needs_human emits initial sweep notice and writes marker.
        self.save_journal(status="refused", reason="pr_not_open")
        self.assertEqual(self.sweep(), "pr_not_open")
        self.assertTrue(marker.exists())
        self.assertEqual(self.send.call_count, 1)

        # 2. Condition clears, run resumes cleanly and recovers (e.g. enters waiting or retryable state).
        self.save_journal(status="running", reason="")
        with mock.patch.object(entry, "_run", return_value=entry._refused("drive", "pr_unverified")):
            self.auto_resume()
        self.assertFalse(marker.exists())

        # 3. Later, a new needs_human condition (different reason) MUST emit a fresh notice.
        self.save_journal(status="refused", reason="head_moved")
        self.assertEqual(self.sweep(), "head_moved")
        self.assertTrue(marker.exists())
        self.assertEqual(self.send.call_count, 2)

        # 4. Recover again (after backoff window), then hit the exact same earlier reason -> still emits notice.
        self.save_journal(status="running", reason="")
        rec = json.loads(self.record.read_text(encoding="utf-8"))
        entry._write_json(self.record, dict(rec, last_resume=rec["last_resume"] - 120))
        with mock.patch.object(entry, "_run", return_value=entry._refused("drive", "pr_unverified")):
            self.auto_resume()
        self.assertFalse(marker.exists())
        self.save_journal(status="refused", reason="pr_not_open")
        self.assertEqual(self.sweep(), "pr_not_open")
        self.assertTrue(marker.exists())
        self.assertEqual(self.send.call_count, 3)

    def test_needs_human_from_run_itself_still_prevents_duplicate_sweep_notice(self) -> None:
        marker = self.directory / "sweep-notified"
        self.save_journal(status="running", reason="")

        def fail_head_moved(run_dir, journal, deps):
            entry._write_json(run_dir / "journal.json", dict(journal, status="refused", reason="head_moved"))
            fields = {"repo": REPO, "phase": "drive", "state": "needs_human", "reason": "head_moved"}
            entry._send(deps, run_dir, fields, journal.get("origin"))
            return entry._refused("drive", "head_moved")

        with mock.patch.object(entry, "_run", side_effect=fail_head_moved):
            self.auto_resume()
        self.assertTrue(marker.exists())
        self.assertEqual(self.send.call_count, 1)

        # Next sweep sees marker and does not send a duplicate notice.
        _age(self.journal)
        self.assertEqual(self.sweep(), "head_moved")
        self.assertEqual(self.send.call_count, 1)

    def test_killed_auto_resume_keeps_existing_sweep_notified(self) -> None:
        marker = self.directory / "sweep-notified"
        marker.touch(mode=0o600)
        self.save_journal(status="running", reason="")
        with mock.patch.object(entry, "_run", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.auto_resume()
        self.assertTrue(marker.exists())


class BoundedReleaseSeatsNoticeTests(SweepHardeningBase):
    """[S1-5] Bound repeated failing _release_seats attempts so operator notice is not suppressed 24h."""

    def _seed_finished_unreleased_local_worker(self, node: str = "review-1", sample_ref: str = "ctx_synth_rev1") -> None:
        ledger = Ledger(str(self.engine))
        base = {
            "node": node,
            "graph": node,
            "feature": node,
            "node_type": "review",
            "placement": "local",
            "lane": "local_audit",
            "agent": "claude",
            "attempt": 1,
            "fence": 1,
            "sample_ref": sample_ref,
        }
        ledger.append_many([
            dict(base, type="submit", status="submitted", state="submitted"),
            dict(base, type="receipt", status="completed", state="completed", exit_code=0),
            dict(base, type="worker_release", status="release_failed", state="release_failed"),
            dict(base, type="unknown_submitted", status="needs_you", state="unknown_submitted"),
        ])
        now = time.time()
        self.save_journal(ts=now - 400, status="refused", reason=f"review {node} did not complete cleanly in ledger")
        _age(self.ledger_path, now - 400)

    def test_repeated_failing_release_attempts_eventually_deliver_notice(self) -> None:
        self._seed_finished_unreleased_local_worker()
        # First _MAX_RELEASE_ATTEMPTS scans spawn release and suppress duplicate notice.
        for attempt in range(1, entry_sweep._MAX_RELEASE_ATTEMPTS + 1):
            self.assertEqual(self.sweep(), "unknown_submitted")
            self.assertEqual(self.launch.call_count, attempt)
            self.assertEqual(self.send.call_count, 0)
            self.assertFalse((self.directory / "sweep-notified").exists())

        # Next scan stops suppressing and delivers needs_human notice promptly.
        self.assertEqual(self.sweep(), "unknown_submitted")
        self.assertEqual(self.launch.call_count, entry_sweep._MAX_RELEASE_ATTEMPTS)
        self.assertEqual(self.send.call_count, 1)
        self.assertTrue((self.directory / "sweep-notified").exists())

        # Subsequent scans neither re-spawn failing release nor spam notices.
        self.assertEqual(self.sweep(), "unknown_submitted")
        self.assertEqual(self.launch.call_count, entry_sweep._MAX_RELEASE_ATTEMPTS)
        self.assertEqual(self.send.call_count, 1)

    def test_successful_release_does_not_spuriously_notify_and_clears_tracker_on_resume(self) -> None:
        self._seed_finished_unreleased_local_worker()
        # First scan spawns release and does not notify.
        self.assertEqual(self.sweep(), "unknown_submitted")
        self.assertEqual(self.launch.call_count, 1)
        self.assertEqual(self.send.call_count, 0)
        self.assertTrue((self.directory / entry_sweep._RELEASE_ATTEMPTS_FILE).exists())

        # Simulated successful release writes worker_release to ledger.
        ledger = Ledger(str(self.engine))
        ledger.append({
            "type": "worker_release",
            "node": "review-1",
            "graph": "review-1",
            "feature": "review-1",
            "node_type": "review",
            "placement": "local",
            "lane": "local_audit",
            "attempt": 1,
            "fence": 1,
            "sample_ref": "ctx_synth_rev1",
            "status": "stopped_and_released",
            "state": "stopped_and_released",
            "command": "proof:orca_worker_show",
        })
        now = time.time()
        self.save_journal(ts=now - 400, status="running", reason="")
        _age(self.ledger_path, now - 400)

        # Next scan resumes cleanly without any spurious notice, and cleans up tracker on resume.
        with mock.patch.object(entry, "_run", return_value={"phase": "drive", "status": "done", "reason": "ok",
                                                            "next_command": "", "updates": {}}):
            self.auto_resume()
        self.assertEqual(self.send.call_count, 0)
        self.assertFalse((self.directory / entry_sweep._RELEASE_ATTEMPTS_FILE).exists())

    def test_corrupt_release_attempts_file_fails_safe_to_notify(self) -> None:
        self._seed_finished_unreleased_local_worker()
        (self.directory / entry_sweep._RELEASE_ATTEMPTS_FILE).write_text("{corrupt", encoding="utf-8")
        self.assertEqual(self.sweep(), "unknown_submitted")
        self.launch.assert_not_called()
        self.assertEqual(self.send.call_count, 1)
        self.assertTrue((self.directory / "sweep-notified").exists())

    def test_release_attempt_is_persisted_before_spawn_and_survives_crash(self) -> None:
        self._seed_finished_unreleased_local_worker()
        tracker = self.directory / entry_sweep._RELEASE_ATTEMPTS_FILE
        seen_before_spawn = []

        def spawn_then_crash(*args, **kwargs):
            seen_before_spawn.append(json.loads(tracker.read_text(encoding="utf-8"))["attempts"])
            raise KeyboardInterrupt("simulated crash right after spawn")

        self.launch.side_effect = spawn_then_crash
        for expected_attempt in range(1, entry_sweep._MAX_RELEASE_ATTEMPTS + 1):
            with self.assertRaises(KeyboardInterrupt):
                self.sweep()
            self.assertEqual(seen_before_spawn[-1], expected_attempt)
            self.assertEqual(json.loads(tracker.read_text(encoding="utf-8"))["attempts"], expected_attempt)

        # After MAX attempts (even though every sweep crashed mid-spawn), next sweep delivers notice.
        self.launch.side_effect = None
        self.launch.reset_mock()
        self.assertEqual(self.sweep(), "unknown_submitted")
        self.launch.assert_not_called()
        self.assertEqual(self.send.call_count, 1)
        self.assertTrue((self.directory / "sweep-notified").exists())

    def test_concurrent_sweeps_serialize_release_cap_without_double_spawn(self) -> None:
        self._seed_finished_unreleased_local_worker()
        # Pre-seed attempts to MAX - 1 so only ONE final release attempt remains.
        key = entry_sweep._unknown_release_key(self.directory)
        entry_sweep._write_release_attempts(self.directory, key, entry_sweep._MAX_RELEASE_ATTEMPTS - 1)

        entered = threading.Event()
        proceed = threading.Event()
        orig_release = entry_sweep._release_seats

        def slow_release(directory, executable, env, *, stopped):
            entered.set()
            proceed.wait(timeout=10)
            return orig_release(directory, executable, env, stopped=stopped)

        results = []

        def run_scan():
            args = cli._build_parser().parse_args(["go", "--sweep", "--repo", REPO])
            deps = cli._GoDeps(args, self.state, None, None, None, None)
            with contextlib.redirect_stderr(io.StringIO()):
                results.append(entry_sweep.sweep(REPO, deps, "workro", cli.orca_session_env_error))

        with mock.patch.object(entry_sweep, "_release_seats", side_effect=slow_release):
            t1 = threading.Thread(target=run_scan)
            t1.start()
            self.assertTrue(entered.wait(timeout=10))
            t2 = threading.Thread(target=run_scan)
            t2.start()
            t2.join(timeout=10)
            proceed.set()
            t1.join(timeout=10)

        # Only ONE sweep spawned the final release; the concurrent sweep neither double-spawned nor notified.
        self.assertEqual(self.launch.call_count, 1)
        self.assertEqual(self.send.call_count, 0)
        # Next sweep sees cap exhausted and delivers notice.
        self.assertEqual(self.sweep(), "unknown_submitted")
        self.assertEqual(self.launch.call_count, 1)
        self.assertEqual(self.send.call_count, 1)
        self.assertTrue((self.directory / "sweep-notified").exists())

    def test_symlinked_release_lock_fails_safe_to_notify(self) -> None:
        self._seed_finished_unreleased_local_worker()
        outside = self.root / "outside.lock"
        outside.write_text("", encoding="utf-8")
        (self.directory / entry_sweep._RELEASE_LOCK_FILE).symlink_to(outside)
        self.assertEqual(self.sweep(), "unknown_submitted")
        self.launch.assert_not_called()
        self.assertEqual(self.send.call_count, 1)
        self.assertTrue((self.directory / "sweep-notified").exists())


class RedclassAptTighteningTests(unittest.TestCase):
    """[S1-3] Bare token `apt` must not swallow real unit test failures as infra_red."""

    def test_negative_unit_test_failures_mentioning_apt_stay_test_red(self) -> None:
        cases = (
            {"step": "pytest", "exit_reason": "FAILED tests/apt.py::test_x"},
            {"step": "unit tests", "exit_reason": "AssertionError in tests/apt.py"},
            {"step": "api tests", "exit_reason": "FAILED tests/apt.py: expected HTTP 200 got 404"},
            {"step": "pytest", "exit_reason": "AssertionError: apt description did not match"},
            {"step": "unit tests", "exit_reason": "apt helper assertion failed with exit_code=1"},
            {"step": "unit tests", "exit_reason": "apt-get mock returned unexpected payload"},
            {"step": "apt unit tests", "exit_reason": "1 failed, 12 passed"},
            {"step": "apt unit tests", "exit_reason": "expected HTTP 200 got 404"},
            {"step": "api tests", "exit_reason": "apt client expected HTTP 200 got 404"},
        )
        for summary in cases:
            with self.subTest(summary=summary):
                self.assertEqual(classify_failure(summary), "test_red")

    def test_positive_apt_infra_failures_classify_as_infra_red(self) -> None:
        cases = (
            {"step": "playwright install", "exit_reason": "apt package index 404"},
            {"step": "playwright install", "exit_reason": "apt install failed"},
            {"step": "setup", "exit_reason": "apt-get update failed with 404"},
            {"step": "setup", "exit_reason": "apt-get update: 404 Not Found"},
            {"step": "setup", "exit_reason": "apt-get: 404"},
            {"step": "setup", "exit_reason": "apt: 404 Not Found"},
            {"step": "setup", "exit_reason": "apt-get: Failed to fetch http://example.invalid/Packages"},
            {"step": "setup", "exit_reason": "apt-get: Unable to fetch some archives"},
            {"step": "setup", "exit_reason": "apt: Temporary failure resolving 'archive.example.invalid'"},
            {"step": "setup", "exit_reason": "apt-get: Could not resolve 'deb.example.invalid'"},
            {"step": "setup", "exit_reason": "apt-get: E: Unable to locate package libexample"},
            {"step": "setup", "exit_reason": "apt: dpkg was interrupted"},
            {"step": "apt-get update", "exit_reason": "exit_code=100"},
            {"step": "apt-get -y install libexample", "exit_reason": "exit_code=100"},
            {"step": "apt-get -qq --no-install-recommends -o acquire::retries=3 install libexample", "exit_reason": "failed"},
            {"step": "apt -y update", "exit_reason": "error"},
        )
        for summary in cases:
            with self.subTest(summary=summary):
                self.assertEqual(classify_failure(summary), "infra_red")
                self.assertEqual(classify_failure(summary, disabled_rules=("apt_package_404",)), "test_red")


class LedgerStrListScanTests(unittest.TestCase):
    """[S1-7] str_list fields must run _scan_raw_string on every element."""

    STR_LIST_FIELDS = ("acceptance", "review_nodes", "review_families", "review_rework_paths")

    def test_str_list_fields_accept_clean_values(self) -> None:
        event = {
            "type": "accept",
            "node": "impl-1",
            "acceptance": ["python3 -m unittest tests/test_ok.py", "checks pass"],
            "review_nodes": ["rev-1", "rev-2"],
            "review_families": ["anthropic", "google"],
            "review_rework_paths": ["src/workro/ledger.py", "tests/test_ledger.py"],
        }
        self.assertEqual(validate_event(event), event)

    def test_str_list_fields_reject_secrets_sensitive_patterns_and_control_chars(self) -> None:
        bad_values = (
            ("sk_secret", _SK_TOKEN, "sensitive value"),
            ("gh_secret", _GH_TOKEN, "sensitive value"),
            ("akia_secret", _AKIA_TOKEN, "sensitive value"),
            ("pem_secret", _PEM_HEADER, "sensitive value"),
            ("email", _SYNTH_EMAIL, "sensitive value"),
            ("abs_path", _SYNTH_HOME_PATH, "sensitive value"),
            ("tilde_path", _SYNTH_TILDE_PATH, "sensitive value"),
            ("nul_char", "safe\x00value", "disallowed control character"),
            ("newline", "line1\nline2", "disallowed control character"),
            ("carriage_return", "line1\rline2", "disallowed control character"),
        )
        for field in self.STR_LIST_FIELDS:
            for label, bad_item, expected_msg in bad_values:
                with self.subTest(field=field, case=label):
                    ev = {"type": "accept", "node": "impl-1", field: ["clean-first", bad_item]}
                    with self.assertRaises(LedgerError) as ctx:
                        validate_event(ev)
                    msg = str(ctx.exception)
                    self.assertIn(expected_msg, msg)
                    self.assertIn(f"{field}[1]", msg)

    def test_ledger_append_refuses_dirty_str_list_without_writing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-i620-ledger-") as raw_dir:
            ledger = Ledger(os.path.realpath(raw_dir))
            bad_event = {
                "type": "handover",
                "node": "impl-1",
                "acceptance": ["checks pass", f"export TOKEN={_SK_TOKEN}"],
            }
            with self.assertRaises(LedgerError):
                ledger.append(bad_event)
            self.assertEqual(ledger.read_events(), [])


if __name__ == "__main__":
    unittest.main()
