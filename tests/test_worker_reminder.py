import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests import config_test_dir
from tests.test_s9_collect_deadline import FakeClock
from tests.test_s9_session_boundary import DID, NODE, submit
from workro import accept_policy, exec_local, orca_remote, remote_dispatch
from workro.ledger import Ledger
from workro.worker_reminder import remind_unreported


ESC = {"id": "msg_1", "type": "escalation", "payload": json.dumps({"dispatchId": DID, "stopReason": "finished"})}
DONE = {"type": "worker_done", "payload": json.dumps({"taskId": NODE, "dispatchId": DID, "outcome": "succeeded"})}
SEND = ["orca", "orchestration", "send", "--environment", "local", "--to", f"dispatch:{DID}", "--type", "handoff", "--subject",
        "Send worker_done for the finished work", "--body", "Your turn ended without worker_done. If your work is "
        "finished, send worker_done for this dispatch now, as your instructions say. If it is not finished, "
        "finish it first and then send worker_done."]
PATHS = ("local writer", "local reviewer", "paired writer", "paired review leg")


class WorkerReminderTests(unittest.TestCase):
    def wait(self, path, messages, *, show=None, send="ok", limit=132, finish=125, history=None, inbox_rc=0,
             inbox_cost=0, ok=True):
        root = config_test_dir()
        self.addCleanup(root.cleanup)
        ledger = history or Ledger(root.name)
        row = submit(placement="local") if path.startswith("local") else submit()
        if "review" in path:
            row["node_type"] = "review"
        if not history:
            ledger.append(row)
        cfg = orca_remote.OrcaRemoteConfig("orca", "paired", None, {}, frozenset(), orca_remote.WorkerIdentity("", ""),
                                           enabled=True, poll_interval_s=5)
        environment = "local" if path.startswith("local") else cfg.environment
        run_id = "run_local" if environment == "local" else "run_paired"
        driver_env = os.environ.copy()
        clock = FakeClock(0)
        reads, mails, ready = [], [], True

        def runner(cmd, env, cwd=None, timeout=None):
            nonlocal ready
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, limit - clock.now)
            verb, rc = cmd[2], 0
            if verb == "worker-show":
                self.assertEqual(cmd[cmd.index("--environment") + 1], environment)
                ready = clock.now < finish
                result = dict(dispatchId=DID, state="ready" if ready else "succeeded", runId=run_id)
                result.update(show or {})
            elif verb == "inbox":
                if ready:
                    reads.append(clock.now)
                    target = cmd[cmd.index("--environment") + 1] if "--environment" in cmd else env.get("ORCA_ENVIRONMENT", "local")
                    if target == "local" and cmd[cmd.index("--run") + 1] == "run_paired":
                        return exec_local.CommandResult(1, json.dumps({"ok": False, "error": {"code": "run_not_found"}}), "")
                    self.assertEqual(cmd[3:], ["--environment", environment, "--run", run_id, "--limit", "50", "--full", "--json"])
                    clock.sleep(inbox_cost)
                    rc = inbox_rc
                result = {"messages": messages if ready else [DONE]}
            elif verb == "send":
                self.assertEqual(cmd, SEND)
                markers = [r for r in ledger.read_events() if r.get("status") == "worker_reminded"]
                self.assertEqual(len(markers), 1)
                marker = markers[0]
                self.assertEqual({k: marker[k] for k in ("node", "attempt", "fence", "sample_ref")},
                                 {k: row[k] for k in ("node", "attempt", "fence", "sample_ref")})
                self.assertEqual((marker["type"], marker["reason"]), ("supervisor_message", "msg_1"))
                if send == "kill":
                    raise KeyboardInterrupt
                mails.append(cmd)
                if send == "timeout":
                    clock.sleep(timeout)
                    raise subprocess.TimeoutExpired(cmd, timeout)
                rc, result = int(send == "fail"), {}
            else:
                self.assertEqual(verb, "worker-release")
                result = {}
            raw = json.dumps({"ok": ok if ready and verb == "inbox" else True, "result": result})
            return exec_local.CommandResult(rc, raw, "")

        def collect(*args, **kw):
            return accept_policy.collect_local_review_aware(*args, run_ok=lambda cmd, env, *a, **k: runner(cmd, env, **k).stdout,
                fail=lambda reason, *_: self.fail(reason), review_time_left=lambda: None, clock=clock, sleep=clock.sleep, **kw)

        with patch.object(orca_remote, "load_orca_remote_config", return_value=(cfg, None)):
            if path.startswith("local"):
                leg = accept_policy.ReviewLegCollection(ledger, NODE, 1, cfg_dir=root.name, placement="local", did=DID,
                    is_review=path.endswith("reviewer"), pending_submit=row, timeout_s=limit, run_deadline=None, clock=clock)
                report = Path(root.name, "report")
                self.assertFalse(leg.collect_local("orca", DID, report, 5, driver_env, collect=collect, sh=runner))
                self.assertIn(DID, report.read_text())
            elif path == "paired review leg":
                result = accept_policy.wait_remote_orca_review_leg(root.name, row, DID, 5, limit, driver_env, run_ok=self.fail,
                    sh=runner, fail=lambda reason, *_: self.fail(reason), review_time_left=lambda: None, clock=clock, sleep=clock.sleep,
                    leg_deadline_s=limit, history=ledger, node_id=NODE, attempt=1)
                self.assertEqual(result, (None, False))
            else:
                ex, placement, err = remote_dispatch.load_submitted_remote_execution(ledger.read_events(), NODE)
                self.assertIsNone(err)
                with patch.object(remote_dispatch, "_ls_remote_commit", return_value=("a" * 40, None)):
                    result = remote_dispatch.collect_remote(ex, ledger=ledger, placement=placement, config_dir=root.name,
                        runner=runner, timeout_s=limit, monotonic=clock, sleep=clock.sleep)
                expected = "waiting_on_human" if (show or {}).get("waitingOnHuman") is True else (
                    "collect_timeout" if finish >= limit else "pushed")
                self.assertEqual(result.reason, expected)
        return reads, mails, ledger

    @patch.dict(os.environ, ORCA_ENVIRONMENT="other")
    def test_finished_turn_and_then_normal_collection(self):
        for path in PATHS:
            with self.subTest(path=path):
                reads, mails, ledger = self.wait(path, [dict(DONE, payload={"dispatchId": "other"}), ESC])
                self.assertEqual((reads, mails), ([0], [SEND]))
                self.assertEqual(sum(r.get("status") == "worker_reminded" for r in ledger.read_events()), 1)

    def test_dead_paired_writer_collects_its_branch_without_a_reminder(self):
        # Two dead observations five seconds apart fit the budget. Reading the inbox between them would exhaust it.
        reads, mails, ledger = self.wait("paired writer", [ESC], show={"state": "dead", "liveness": "dead"},
                                         finish=5, limit=6, inbox_cost=5)
        self.assertEqual((reads, mails), ([], []))
        receipt, = [row for row in ledger.read_events() if row["type"] == "receipt"]
        self.assertEqual((receipt["reason"], receipt["commit"]), ("pushed", "a" * 40))

    def test_only_matching_finished_escalation_without_report(self):
        for path in PATHS:
            for messages, options in (([], {}), ([ESC], {"inbox_rc": 2}), ([ESC], {"ok": False}),
                    ([dict(ESC, type="handoff")], {}), ([dict(ESC, payload="{")], {}), ([dict(ESC, id=None)], {}),
                    ([dict(ESC, id="bad id")], {}), ([None], {}),
                    ([dict(ESC, payload={"stopReason": "finished", "dispatchId": "other"})], {}),
                    ([dict(ESC, payload={"dispatchId": DID, "stopReason": "cancelled"})], {}),
                    ([dict(ESC, payload={"dispatchId": DID})], {}), ([ESC, DONE], {}), ([DONE, ESC], {})):
                with self.subTest(path=path, messages=messages, options=options):
                    reads, mails, ledger = self.wait(path, messages, **options)
                    self.assertEqual((reads, mails), ([0, 60, 120], []))
                    self.assertFalse(any(r.get("status") == "worker_reminded" for r in ledger.read_events()))

    def test_damaged_payload_beside_matching_escalation(self):
        for path in PATHS:
            for payload in (None, [], "null", "{"):
                with self.subTest(path=path, payload=payload):
                    self.assertEqual(self.wait(path, [dict(ESC, payload=payload), ESC])[1], [SEND])
                    damaged_report = dict(DONE, payload=payload)
                    for messages in ([damaged_report, ESC], [ESC, damaged_report]):
                        self.assertEqual(self.wait(path, messages)[1], [])

    def test_missing_run_or_human_wait(self):
        for path in PATHS:
            for show in ({"runId": None}, {"runId": "--full"}, {"waitingOnHuman": True}, {"worker": {"waitingOnHuman": True}}):
                with self.subTest(path=path, show=show):
                    self.assertEqual(self.wait(path, [ESC], show=show)[:2], ([], []))

    def test_resume_after_interruption_before_send(self):
        for path in PATHS:
            with self.subTest(path=path), tempfile.TemporaryDirectory() as tmp:
                ledger = Ledger(tmp)
                row = submit(placement="local") if path.startswith("local") else submit()
                ledger.append(dict(row, node_type="review") if "review" in path else row)
                with self.assertRaises(KeyboardInterrupt):
                    self.wait(path, [ESC], send="kill", history=ledger)
                self.assertEqual(self.wait(path, [ESC], history=Ledger(tmp))[1], [])
                self.assertEqual(sum(r.get("status") == "worker_reminded" for r in ledger.read_events()), 1)

    def test_failed_or_timed_out_send_preserves_deadline_result(self):
        for path in PATHS:
            for send in ("fail", "timeout"):
                with self.subTest(path=path, send=send):
                    if path == "paired writer":
                        self.assertEqual(self.wait(path, [ESC], limit=7, inbox_cost=2, send=send)[1], [SEND])
                    else:
                        with self.assertRaisesRegex(AssertionError, "timed out waiting for"):
                            self.wait(path, [ESC], limit=7, inbox_cost=2, send=send)

    def test_only_the_recorded_attempt_can_reserve_the_send(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger, row = Ledger(tmp), submit()
            clock, calls = FakeClock(0), []
            def call(argv, limit):
                calls.append(argv[2])
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"messages": [ESC]}}), "")

            def check(history, binding, *, deadline=10):
                return remind_unreported("orca", DID, {"runId": "run_1"}, history, binding, inbox_environment="local", call=call,
                                         clock=clock, deadline=deadline, next_check=0)

            check(None, row)
            check(ledger, row, deadline=0)
            check(ledger, dict(row, sample_ref="other"))
            self.assertEqual(calls, [])
            check(ledger, row)
            self.assertEqual(ledger.read_events(), [])
            ledger.append(row)
            marker = {k: row[k] for k in ("node", "attempt", "fence", "sample_ref")}
            marker.update(type="supervisor_message", status="worker_reminded")
            ledger.append_many([dict(marker, **{k: v}) for k, v in dict(
                type="handover", status="waiting", node="other", attempt=2, fence=2, sample_ref="other").items()])
            read = ledger.read_events
            def locked_read():
                self.assertGreater(ledger._lock_depth, 0)
                return read()
            with patch.object(ledger, "read_events", locked_read):
                check(ledger, row)
            self.assertEqual(calls, ["inbox", "inbox", "send"])

    def test_budget_consumed_in_inbox_or_ledger(self):
        for step in ("inbox", "append"):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as tmp:
                ledger, row, clock, calls = Ledger(tmp), submit(), FakeClock(0), []
                ledger.append(row)
                def call(argv, limit):
                    calls.append(argv[2])
                    if step == "inbox":
                        clock.sleep(limit)
                    return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"messages": [ESC]}}), "")
                append = ledger.append
                def record(event):
                    append(event)
                    clock.sleep(3)
                with patch.object(ledger, "append", record):
                    remind_unreported("orca", DID, {"runId": "run_1"}, ledger, row, inbox_environment="local", call=call,
                                      clock=clock, deadline=3, next_check=0)
                self.assertEqual(calls, ["inbox"])
                self.assertEqual(len(ledger.read_events()), 2 if step == "append" else 1)
