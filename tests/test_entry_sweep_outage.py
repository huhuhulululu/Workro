"""A refused run whose next step is a resume goes on by itself, and a failed report is sent again."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import subprocess
import time
import unittest
from unittest import mock

from tests.test_entry_sweep import REPO, SweepTests
from workro import cli, entry, entry_sweep, entry_wait, host_reservations, notify, rework_writer

FAILED = subprocess.CompletedProcess([], 1, b"", b"connection refused")
UNANSWERED = subprocess.CompletedProcess([], 0, b"invalid")
SENT = subprocess.CompletedProcess([], 0, b'{"ok":true}')
RESUME = "workro go --resume example"
NEW_ORDER = f"workro go '<requirement>' --repo {REPO} --risk normal"
FAULT = "plane_inflight_cap"
DAY = 24 * 3600
DELAYS = (60, 300, 1500, 1800, 1800)
PHASES = {"handoff": (cli._GoDeps, "_handoff"), "split": (entry, "_split"), "drive": (entry, "_drive")}
WRITER = dict(node="task-1-impl", node_type="implement", attempt=1, fence=1, sample_ref="ctx-1")
WAITS_FOR_ANSWER = dict(WRITER, type="receipt", state="retryable_failed", status="backpressure",
                        reason="waiting_on_human", exit_code=20)
RELEASE = dict(type="release", status="released", node="task-1-impl", node_type="implement",
               reason="superseded", graph="task-1")


class OutageFixture(unittest.TestCase):
    def setUp(self):
        self.start = time.time() + 1000
        self.clock = mock.patch.object(time, "time", return_value=self.start).start()
        self.addCleanup(mock.patch.stopall)
        self.fresh()

    def fresh(self):
        self.clock.return_value = self.start
        self.harness = SweepTests()
        self.addCleanup(self.harness.doCleanups)
        self.harness.setUp()
        self.harness.patch(mock.patch.object(entry_sweep.time, "sleep"))
        self.put()

    def __getattr__(self, name):
        if name == "harness":
            raise AttributeError(name)
        return getattr(self.harness, name)

    def stamp(self, seconds=400):
        for path in (self.journal, self.ledger, self.directory / "notify.json"):
            if path.exists():
                os.utime(path, (self.clock.return_value - seconds,) * 2)

    def put(self, **changes):
        entry._write_json(self.journal, dict(self.doc, **dict(dict(status="refused", reason=FAULT, next_command=RESUME), **changes)))
        self.stamp()

    def append(self, *rows):
        with self.ledger.open("a") as stream:
            stream.writelines(json.dumps(row) + "\n" for row in rows)
        self.stamp()

    def attempt(self, *rows, reason=FAULT, command=RESUME):
        """Sweep, then let the real driver loop end with this refusal. Return the resume record."""
        phase = json.loads(self.journal.read_text())["phase"]

        def refuse(*args, **kwargs):
            self.append(*rows)
            return dict(phase=phase, status="refused", reason=reason, next_command=command, updates={})

        with mock.patch.object(*PHASES[phase], side_effect=refuse) as work, \
                mock.patch.object(entry_wait, "before_phase", return_value=None):
            self.assertEqual(self.resume()[1]["reason"], reason)
        work.assert_called_once()
        self.stamp()
        return json.loads(self.record.read_text())

    def will_retry(self):
        return entry_sweep.will_retry(self.directory, json.loads(self.journal.read_text()), REPO)

    def assert_left(self, result=None):
        self.launch.reset_mock()
        self.assertEqual(self.sweep(), result)
        self.launch.assert_not_called()

    def five_tries(self, *rows, **outcome):
        for count, delay in enumerate(DELAYS, 1):
            self.assertEqual(self.attempt(*rows, **outcome)["count"], count)
            self.clock.return_value += delay - 1
            self.assert_left()
            self.assertEqual(self.will_retry(), count < 5)
            self.clock.return_value += 1
            self.stamp()
        self.assert_left("stuck")
        self.assertTrue((self.directory / "stuck").exists())
        self.assertFalse(self.will_retry())


class EngineResumeTests(OutageFixture):
    def test_each_phase_resumes_until_stuck_unless_new_order(self):
        for phase in PHASES:
            for command in (RESUME, ""):
                with self.subTest(phase=phase, command=command):
                    self.fresh()
                    self.put(phase=phase, next_command=command)
                    self.five_tries(command=command)
            for reason in (FAULT, "base_sha_unavailable"):
                with self.subTest(phase=phase, reason=reason):
                    self.fresh()
                    self.put(phase=phase, reason=reason, next_command=NEW_ORDER)
                    self.assert_left()
                    self.assertFalse(self.will_retry())

    def test_progress_of_every_try_ends_after_fifty(self):
        for total in range(1, 51):
            if total == 25:
                self.put(phase="split")
            record = self.attempt(dict(type="receipt", node=f"n{total}", status="failed"))
            self.assertEqual((record["count"], record["total"], record["first"]), (1, total, self.start))
            self.clock.return_value += 1500
            self.stamp()
        self.assert_left("stuck")
        self.assertFalse(self.will_retry())

    def test_progress_of_every_try_ends_after_a_day(self):
        for hour in range(25):
            if hour == 12:
                self.put(phase="split")
            self.clock.return_value = self.start + hour * 3600
            self.stamp()
            self.attempt(dict(type="receipt", node=f"n{hour}", status="failed"))
        self.clock.return_value += 1
        self.assert_left("stuck")
        self.assertEqual(json.loads(self.record.read_text())["total"], 25)

    def test_backpressure_receipts_are_no_progress(self):
        for row in (WAITS_FOR_ANSWER, dict(WAITS_FOR_ANSWER, reason="usage_limit", exit_code=1)):
            with self.subTest(reason=row["reason"]):
                self.fresh()
                self.five_tries(row)

    def test_record_keys_survive_every_write(self):
        entry._write_json(self.record, dict(count=0, last_resume=1, progress={}))
        record = self.attempt()
        self.assertEqual((record["first"], record["total"]), (self.start, 1))
        self.put(status="waiting", reason="awaiting_files")
        self.clock.return_value += 60
        with mock.patch.object(entry, "_run", return_value=dict(entry._refused("drive", "awaiting_files"), status="waiting")):
            self.resume()
        record = json.loads(self.record.read_text())
        self.assertEqual((record["count"], record["first"], record["total"]), (0, self.start, 2))


class SupplyRetryTests(OutageFixture):
    def test_fifty_tries(self):
        for reason in ("base_sha_unavailable", "route: no_legal_candidate (x)", "two_reviewer_families_unavailable"):
            with self.subTest(reason=reason):
                self.fresh()
                self.put(reason=reason)
                for count in range(1, 51):
                    self.assertEqual(self.attempt(reason=reason)["count"], count)
                    if count < 50:
                        self.clock.return_value += DELAYS[min(count, 5) - 1] - 1
                        self.assert_left()
                        self.assertTrue(self.will_retry())
                        self.clock.return_value += 1
                        self.stamp()
                self.clock.return_value += 1500
                self.stamp()
                self.assert_left("stuck")

    def test_same_words_in_split_and_ship(self):
        for reason in ("no_legal_candidate", "two_reviewer_families_unavailable"):
            with self.subTest(reason=reason):
                self.fresh()
                self.put(phase="ship", reason=reason)
                self.assert_left()
                self.put(phase="split", reason=reason)
                self.five_tries(reason=reason)


class GuardTests(OutageFixture):
    def review_stop(self):
        first, second = (self.directory / engine / "runs" / task / "review-state.json"
                         for engine, task in (("engine", "task-1"), ("engine-w2", "task-2")))
        for path in (first, second):
            path.parent.mkdir(parents=True)
            entry._write_json(path, dict(escalation="same_writer", started=1.0))
        self.assertTrue(self.will_retry())
        rework_writer.stop_review(second, dict(started=1.0), RuntimeError("writer escalation exhausted"), "", mock.Mock())

    def test_each_guard_wins(self):
        def write(name, doc):
            return lambda: entry._write_json(self.directory / name, doc)

        def rows(*events):
            return lambda: self.append(*events)

        guards = {
            "stop": (lambda: (self.directory / "stop").touch(), None),
            "journal_silence": (lambda: self.stamp(119), None),
            "ledger_silence": (lambda: (self.ledger.touch(), os.utime(self.ledger, (self.start - 119,) * 2)), None),
            "needs_human": (rows(dict(WRITER, type="receipt", status="needs_human")), "needs_human"),
            "unknown_submit": (rows(dict(WRITER, type="unknown_submitted", status="needs_you")), "unknown_submitted"),
            "unknown_launch": (rows(dict(WRITER, type="claim", status="write_ahead")), "prior_attempt_pending_claim"),
            "unknown_handoff": (write("handoff.json", dict(intent=True)), "handoff_start_unknown"),
            "release": (rows(RELEASE), "operator_stopped"),
            "review_of_other_task": (self.review_stop, "needs_human"),
        }
        self.assertEqual(self.sweep(), "resume")
        for name, (arm, result) in guards.items():
            with self.subTest(guard=name):
                self.fresh()
                arm()
                self.assert_left(result)
                if result or name == "stop":
                    self.assertFalse(self.will_retry())
            with self.subTest(second_look=name):
                self.fresh()
                self.assertEqual(self.sweep(), "resume")
                arm()
                with mock.patch.object(entry, "_run") as work:
                    skipped = self.command(*self.launch.call_args.args[0][1:])[1]
                self.assertEqual(skipped["reason"], "sweep_skipped")
                work.assert_not_called()
                self.assertFalse(self.record.exists())

    def test_locks_win(self):
        for parent in ("", "engine/batch-locks/example", "engine/runs/task-1"):
            with self.subTest(lock=parent), cli._GoRunLock(self.directory / parent, create=True):
                self.assert_left()

    def test_every_human_reason_wins(self):
        for reason in sorted(entry_sweep._HUMAN):
            with self.subTest(reason=reason):
                self.put(reason=reason)
                self.assert_left(reason)
                self.assertFalse(self.will_retry())

    def test_writer_waiting_for_an_answer_is_no_stop(self):
        self.append(WAITS_FOR_ANSWER)
        self.assertEqual(self.sweep(), "resume")

    def test_old_journal_and_free_ship_reason_left_alone(self):
        self.stamp(DAY + 1)
        self.assert_left()
        self.assertFalse(self.will_retry())
        self.put(phase="ship", reason="checks_failed")
        self.assert_left()
        self.assertFalse(self.will_retry())

    def test_ship_and_waiting_keep_their_rules(self):
        self.review_stop()
        self.append(RELEASE)
        for state in (dict(phase="ship", reason="run_busy"), dict(status="waiting", reason="awaiting_files")):
            with self.subTest(state=state):
                self.put(**state)
                self.assertEqual(self.sweep(), "resume")

    def test_rework_seat_wait_open_state_resumes_and_needs_human_does_not(self):
        review_path = self.directory / "engine" / "runs" / "task-1" / "review-state.json"
        review_path.parent.mkdir(parents=True)
        open_state = dict(escalation="escalated", started=self.start - 60)
        entry._write_json(review_path, open_state)

        seat_wait_doc = {
            "routed": False, "reason": "no_legal_candidate",
            "excluded": [{"cand": "fixture-writer/gemini-4-neon", "reason": "lane_inflight_cap",
                          "legal_with_free_seat": True}],
        }
        cmd = ["workro", "route", "task-1-impl", "--exclude-writer-family", "openai"]
        detail = "no_legal_candidate (fixture-writer/gemini-4-neon: lane_inflight_cap)"
        events = [
            {"type": "claim", "node": "task-1-impl", "attempt": 1, "fence": 1},
            {"type": "route", "node": "task-1-impl", "attempt": 1, "fence": 1, "family": "openai",
             "model": "gpt-6.2-astra", "effort": "xhigh", "placement": "local"},
            {"type": "submit", "node": "task-1-impl", "attempt": 1, "fence": 1, "family": "openai",
             "model": "gpt-6.2-astra", "effort": "xhigh", "placement": "local",
             "status": "submitted", "state": "submitted", "sample_ref": "ctx_1"},
            {"type": "receipt", "node": "task-1-impl", "attempt": 1, "fence": 1,
             "status": "completed", "state": "completed", "exit_code": 0, "sample_ref": "ctx_1"},
            {"type": "reject", "node": "task-1-impl", "attempt": 1, "fence": 1, "reason": "review_rework"},
        ]
        rejected = {"family": "openai", "model": "gpt-6.2-astra", "effort": "xhigh"}

        def stop_for(doc):
            recorded = []
            with self.assertRaises(rework_writer.ReviewNeedsHuman) as exc:
                rework_writer._peer_decision(
                    lambda *_flags: rework_writer.check_route_failure(cmd, str(self.root), doc, detail),
                    events, "task-1-impl", rejected, None, None,
                )
            rework_writer.stop_review(review_path, dict(open_state), exc.exception, "",
                                      lambda reason, _status, rc=1: recorded.append((reason, rc)))
            return recorded[0]

        wait_reason, wait_rc = stop_for(seat_wait_doc)
        self.assertEqual(wait_rc, 20)
        self.assertEqual(json.loads(review_path.read_text()), open_state)
        self.put(phase="drive", status="refused", reason=wait_reason, next_command=RESUME)
        self.assertEqual(entry_sweep._decision(self.directory, json.loads(self.journal.read_text()), REPO)[0], "resume")
        self.assertTrue(self.will_retry())
        self.assertEqual(self.sweep(), "resume")

        hard_stop_doc = {
            "routed": False, "reason": "no_legal_candidate",
            "excluded": [{"cand": "fixture-writer/gemini-4-neon", "reason": "below_min_tier"}],
        }
        stop_reason, stop_rc = stop_for(hard_stop_doc)
        self.assertEqual(stop_rc, 20)
        self.assertEqual(json.loads(review_path.read_text())["status"], "needs_human")
        for journal_reason in (stop_reason, wait_reason):
            with self.subTest(journal_reason=journal_reason):
                self.put(phase="drive", status="refused", reason=journal_reason, next_command=RESUME)
                self.assertEqual(
                    entry_sweep._decision(self.directory, json.loads(self.journal.read_text()), REPO)[0],
                    "needs_human",
                )
                self.assertFalse(self.will_retry())
                self.assert_left("needs_human")


class WillRetryTests(OutageFixture):
    def test_writes_nothing_and_is_false_for_other_ends(self):
        def files():
            return {path: (path.stat().st_mtime_ns, path.is_file() and path.read_bytes()) for path in self.root.rglob("*")}

        self.attempt()
        before = files()
        self.assertTrue(self.will_retry())
        self.assertEqual(files(), before)
        self.assert_left()
        for change in (dict(status="done"), dict(repo="other/project"), dict(auto_resume=False), dict(run="other"),
                       dict(status="waiting", reason="checks_timeout")):
            with self.subTest(change=change):
                self.put(**change)
                self.assertFalse(self.will_retry())
        self.put()
        for path in (self.record, self.ledger):
            with self.subTest(unreadable=path.name):
                path.write_text("{")
                self.assertFalse(self.will_retry())
                path.unlink()
        self.assertTrue(self.will_retry())


class FailedReportTests(OutageFixture):
    def failed(self, directory=None, *, seconds=400, outcome="failed", unanswered=None):
        path = (directory or self.directory) / "notify.json"
        entry._write_json(path, dict(dict(outcome=outcome), **({} if unanswered is None else dict(unanswered=unanswered))))
        os.utime(path, (self.clock.return_value - seconds,) * 2)

    def reports(self):
        """Names of the runs whose report was sent, in order."""
        names = [Path(call.args[0][call.args[0].index("--body-file") + 1]).parent.name for call in self.send.call_args_list]
        self.send.reset_mock()
        return names

    def test_done_run_is_reported_once(self):
        self.put(status="done", reason="ok", next_command="")
        self.failed()
        self.assert_left()
        self.assertEqual(self.reports(), ["example"])
        self.assertIn("state: succeeded", (self.directory / "report.md").read_text())
        self.clock.return_value += 1000
        self.assert_left()
        self.assertEqual(self.reports(), [])

    def test_unanswered_report_of_a_done_run_is_sent_again(self):
        for unanswered in (2, None):
            with self.subTest(unanswered=unanswered):
                self.fresh()
                self.put(status="done", reason="ok", next_command="")
                self.failed(outcome="unknown", unanswered=unanswered)
                self.assert_left()
                self.assertEqual(self.reports(), ["example"])
                self.clock.return_value += 1000
                self.assert_left()
                self.assertEqual(self.reports(), [])

    def test_no_report(self):
        cases = {
            "young": lambda: self.failed(seconds=300),
            "old_journal": lambda: os.utime(self.journal, (self.start - DAY - 1,) * 2),
            "stop": lambda: (self.directory / "stop").touch(),
            "no_consent": lambda: (self.put(status="done", auto_resume=False), self.failed()),
            "sent": lambda: entry._write_json(self.directory / "notify.json", dict(outcome="sent")),
            "unanswered_three_times": lambda: self.failed(outcome="unknown", unanswered=3),
            "no_record": lambda: (self.directory / "notify.json").unlink(),
            "locked": lambda: None,
            "locked_after_first_look": lambda: self.patch(mock.patch.object(entry_wait, "_probe_run_lock", return_value="not_held")),
        }
        for name, arm in cases.items():
            with self.subTest(case=name):
                self.fresh()
                self.put(status="done", reason="ok")
                self.failed()
                arm()
                with cli._GoRunLock(self.directory, create=True) if name.startswith("locked") else contextlib.nullcontext():
                    self.assert_left()
                self.assertEqual(self.reports(), [])

    def test_scan_with_its_own_action_sends_no_second_report(self):
        self.failed()
        self.assertEqual(self.sweep(), "resume")
        self.assertEqual(self.reports(), [])
        self.put(reason="head_moved")
        self.failed()
        self.assert_left("head_moved")
        self.assertEqual(self.reports(), ["example"])

    def test_two_per_scan_and_longest_wait_first(self):
        directories = {"example": self.directory}
        for name in ("second", "third"):
            directories[name] = directory = self.state / "entry" / name
            (directory / "engine").mkdir(parents=True)
            host_reservations.register_state_dir(directory / "engine")
            entry._write_json(directory / "journal.json", dict(self.doc, run=name, status="done", state_dir=str(directory / "engine")))
        self.put(status="done")
        for name, seconds in (("example", 400), ("second", 600), ("third", 500)):
            self.failed(directories[name], seconds=seconds)
        self.send.return_value = FAILED
        self.assertEqual(self.command("go", "--sweep", "--repo", REPO)[:2], (0, {}))
        self.assertEqual(self.reports(), ["second", "third"])
        for name in ("second", "third"):
            self.failed(directories[name], seconds=0)
        self.clock.return_value += 301
        self.assert_left()
        self.assertEqual(self.reports()[0], "example")

    def test_failure_keeps_the_scan(self):
        self.put(status="done")
        self.failed()
        with mock.patch.object(entry, "_report_fields", side_effect=RuntimeError):
            self.assertEqual(self.command("go", "--sweep", "--repo", REPO)[:2], (0, {}))
        self.assertEqual(self.reports(), [])

    def test_legacy_unanswered_report_with_marker_gets_a_warning(self):
        self.send.return_value = UNANSWERED
        self.attempt(reason="head_moved")
        self.assertEqual(self.reports(), ["example"])
        path = self.directory / "notify.json"
        record = json.loads(path.read_text())
        del record["unanswered"]
        entry._write_json(path, record)
        marker = self.directory / "sweep-notified"
        marker.touch()
        self.stamp(299)
        self.assertEqual(self.command("go", "--sweep", "--check")[:2], (3, {}))
        self.stamp(600)
        self.assertEqual(self.command("go", "--sweep", "--check")[:2], (0, {"example": "head_moved"}))
        self.assertTrue(marker.exists())
        self.assert_left("head_moved")
        self.assertEqual(self.reports(), ["example"])
        self.assertFalse(marker.exists())
        self.assertEqual(json.loads(path.read_text())["unanswered"], 1)

    def test_failed_report_of_a_resumed_run_is_followed_by_a_warning(self):
        for reply, warnings in ((FAILED, ["example"]), (UNANSWERED, ["example"]), (SENT, [])):
            with self.subTest(reply=reply):
                self.fresh()
                marker = self.directory / "sweep-notified"
                self.send.return_value = reply
                self.attempt(reason="head_moved")
                self.assertEqual(self.send.call_args.kwargs["timeout"], 30)
                self.assertEqual(self.reports(), ["example"])
                self.assertEqual(marker.exists(), reply is SENT)
                self.send.return_value = SENT
                self.assert_left("head_moved")
                self.assertEqual(self.reports(), warnings)
                self.assertTrue(marker.exists())
        self.fresh()
        with mock.patch.object(notify, "notify"):
            self.attempt(reason="head_moved")
        self.assertFalse((self.directory / "notify.json").exists())
        self.assertTrue((self.directory / "sweep-notified").exists())


if __name__ == "__main__":
    unittest.main()
