"""An unknown_submitted row with a dispatch id clears its host seat after a confirmed stop."""
from __future__ import annotations

import errno
import json
import os
import shlex
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from tests.test_s9_seat_hold import SeatHoldTests
from tests.test_s9_stop_successor import CleanOrcaStop, clean_destination_show, clean_stop_calls
from workro import dispatch, exec_local, host_reservations, orca_remote, remote_dispatch, rule_bundle
from workro.ledger import Ledger

_IDENTITY = (
    "node", "graph", "feature", "node_type", "placement", "lane", "agent", "model", "launch_model",
    "effort", "account", "family", "attempt", "fence", "sample_ref", "branch", "repo", "sha", "rules_digest",
)


class UnknownSeatTests(SeatHoldTests):
    """Reuses the seat-hold harness: local dispatch, fake Orca runner and a live writer process."""

    AGY_TERMINAL = "term_fixture"
    AGY_TARGET = "fixture"

    def _configure_agy_remote(self):
        path = self.config_dir / "local-exec.json"
        config = json.loads(path.read_text())
        config["remote_dispatch_by_lane"] = {"agy-remote": {
            "script": str(self.root / "agy-dispatch.sh"),
            "host": self.AGY_TARGET,
            "worktree": f"id:{self.REPO_PROJECT_ID}::{self.repo_dir}",
            "where": "local",
        }}
        config["repo_push_urls"][self.REPO] = self.repo_dir.as_uri()
        path.write_text(json.dumps(config))
        path = self.config_dir / "limits.json"
        limits = json.loads(path.read_text())
        limits["hosts"]["fixture"]["placements"].append("remote-a")
        path.write_text(json.dumps(limits))

    def _agy_stop_result(self, response):
        calls = []

        def runner(argv, **kwargs):
            calls.append(list(argv))
            return response

        code, rows, err = self.invoke("release", self.node, "--verify-stopped", "--reason", "fixture stop",
                                      runner=runner)
        return code, rows, err, calls

    def _assert_agy_stop_call(self, calls, code, rows, err):
        self.assertEqual(len(calls), 1, (code, rows, err))
        self.assertEqual(calls[0][0], "ssh")
        self.assertEqual(calls[0][-2], self.AGY_TARGET)
        self.assertEqual(shlex.split(calls[0][-1])[1:],
                         ["orca", "terminal", "show", "--terminal", self.AGY_TERMINAL, "--json"])

    def _unknown_row(self, reason, *, with_dispatch_id=True):
        self._dispatch({}, self._start_writer)
        row = {key: self.submit[key] for key in _IDENTITY if key in self.submit}
        if not with_dispatch_id:
            row.pop("sample_ref")
        row.update(type="unknown_submitted", state="unknown_submitted", status="needs_you", reason=reason,
                   exit_code=0, timestamp=datetime.now(timezone.utc).timestamp())
        self.history.append(row)
        self.assertEqual(self._usage()["total"], 1)

    def _stop_writer(self):
        self.writer.communicate(timeout=10)

    def _released_rows(self, start):
        return [ev for ev in self.history.read_events()[start:] if ev.get("node") == self.node]

    def _assert_origin_released(self, reason):
        self._unknown_row(reason)
        self._stop_writer()
        start = len(self.history.read_events())
        code, rows, _ = self._verify_stopped()
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"))
        self.assertEqual(rows[0]["dispatch_id"], self.DISPATCH_ID)
        written = self._released_rows(start)
        self.assertEqual([ev["type"] for ev in written], ["receipt", "worker_release", "release"])
        for ev in written:
            self.assertEqual((ev["attempt"], ev["fence"], ev["sample_ref"]),
                             (self.submit["attempt"], self.submit["fence"], self.DISPATCH_ID))
        self.assertEqual(written[1]["status"], "stopped_and_released")
        self.assertEqual(self._usage()["total"], 0)
        # A repeated release is idempotent and writes nothing more.
        before = self.ledger_bytes()
        code, rows, _ = self._verify_stopped()
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"))
        self.assertEqual(self.ledger_bytes(), before)

    def test_u1_collect_timeout_releases_after_confirmed_stop(self):
        self._assert_origin_released("collect_timeout")

    def test_u2_unclear_orca_poll_releases_after_confirmed_stop(self):
        self._assert_origin_released("collect_orca_poll_unknown")

    def test_u3_remote_commit_not_found_releases_after_confirmed_stop(self):
        self._assert_origin_released("collect_remote_commit_not_found")

    def test_u4_agy_collect_error_releases_after_confirmed_stop(self):
        self._configure_agy_remote()
        path = self.config_dir / "routing.json"
        routing = json.loads(path.read_text())
        model = "gemini-2.5-pro"
        routing["ratings"].append(dict(routing["ratings"][0], id="impl-agy", agent="agy", family="google",
                                       group="google", model=model))
        routing["groups"]["google"] = ["google"]
        routing["group_members"]["google"] = [self.route["account"]]
        path.write_text(json.dumps(routing))
        path = self.config_dir / "lanes.json"
        lanes = json.loads(path.read_text())
        lanes["lanes"].append(dict(lanes["lanes"][0], id="agy-remote", agent="agy", account_lane="agy",
                                  placement="remote-a", entry="scripts/cloud/agy-dispatch.sh",
                                  submit_point=remote_dispatch.SUBMIT_POINT))
        path.write_text(json.dumps(lanes))
        self.history.append(dict(self.route, placement="remote-a", lane="agy-remote", agent="agy",
                                 model=model, family="google", group="google"))

        branch = f"workro/{self.node}"
        agy_script = str(self.root / "agy-dispatch.sh")
        checkout = f"{self.REPO_PROJECT_ID}::{self.root / 'child'}"
        digest = rule_bundle.rules_digest(self.repo_dir)

        def dispatch_runner(argv, **kwargs):
            if argv[0] == "ssh" and argv[-2] == self.AGY_TARGET:
                if "orca worktree create" in argv[-1]:
                    result = {"ok": True, "result": {"worktree": {"id": checkout}}}
                    return exec_local.CommandResult(0, json.dumps(result), "")
                if "rules_digest=" in argv[-1]:
                    return exec_local.CommandResult(0, f"rules_digest={digest}\n", "")
            self.assertEqual(argv[0], agy_script)
            self.assertEqual(argv[argv.index("--host") + 1], self.AGY_TARGET)
            self.assertEqual(argv[argv.index("--worktree") + 1], f"id:{checkout}")
            self.assertEqual(argv[argv.index("--task") + 1], self.node)
            return exec_local.CommandResult(0, f"terminal={self.AGY_TERMINAL} branch={branch}\n", "")

        code, rows, err = self.invoke("dispatch", self.node, "--spec-file", str(self.spec_file), runner=dispatch_runner)
        self.assertEqual(code, 0, (rows, err))
        submit = next(ev for ev in self.history.read_events() if ev["type"] == "submit")
        self.assertEqual((submit["agent"], submit["placement"], submit["lane"], submit["sample_ref"]),
                         ("agy", "remote-a", "agy-remote", self.AGY_TERMINAL))

        def collect_runner(argv, **kwargs):
            if argv[0] == "git" and "ls-remote" in argv:
                return exec_local.CommandResult(128, "", "fixture remote read failed")
            self.assertEqual(argv[:2], [agy_script, "wait"])
            self.assertEqual(argv[argv.index("--host") + 1], self.AGY_TARGET)
            self.assertEqual(argv[argv.index("--terminal") + 1], self.AGY_TERMINAL)
            return exec_local.CommandResult(0, "status=done commit=abcdef1\n", "")

        clock, pauses = [100.0], []

        def pause(seconds):
            pauses.append(seconds)
            clock[0] += seconds

        fake_time = MagicMock(wraps=time, monotonic=lambda: clock[0], sleep=pause)
        with patch.object(remote_dispatch, "time", fake_time):
            code, rows, err = self.invoke("collect", self.node, runner=collect_runner)
        self.assertEqual(pauses, [1.0] * 4)
        self.assertEqual((code, rows[0]["reason"]), (1, "collect_ls_remote_failed"), err)
        events = self.history.read_events()
        unknown = events[-1]
        self.assertEqual((unknown["type"], unknown["sample_ref"]), ("unknown_submitted", self.AGY_TERMINAL))
        self.assertEqual(self._usage()["total"], 1)
        terminal = {"handle": self.AGY_TERMINAL, "connected": False, "writable": False,
                    "exitCause": {"kind": "signaled"}}
        response = exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"terminal": terminal}}), "")
        code, rows, err, calls = self._agy_stop_result(response)
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"), err)
        self.assertEqual(rows[0]["dispatch_id"], self.AGY_TERMINAL)
        self._assert_agy_stop_call(calls, code, rows, err)
        written = self._released_rows(len(events))
        self.assertEqual([ev["type"] for ev in written], ["receipt", "worker_release", "release"])
        self.assertEqual(written[1]["status"], "stopped_and_released")
        self.assertEqual(written[1]["command"], "proof:remote_terminal_closed")
        expected = (submit["attempt"], submit["fence"], self.AGY_TERMINAL)
        for ev in written:
            self.assertEqual((ev["attempt"], ev["fence"], ev["sample_ref"]), expected)
        self.assertEqual(self._usage()["total"], 0)

    def test_u5_running_dispatch_keeps_seat_and_writes_nothing(self):
        self._unknown_row("collect_timeout")
        self.assertIsNone(self.writer.poll())
        before = self.ledger_bytes()
        code, rows, _ = self._verify_stopped()
        self.assertNotEqual(code, 0)
        self.assertFalse(rows[0]["released"])
        self.assertEqual((rows[0]["reason"], rows[0]["proof"]), ("orca_worker_show_live", "orca_worker_show"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(self._usage()["total"], 1)
        self._stop_writer()

    def test_u6_unknown_without_dispatch_id_stays_refused(self):
        self._unknown_row("collect_timeout", with_dispatch_id=False)
        self._stop_writer()
        before = self.ledger_bytes()
        code, rows, _ = self._verify_stopped()
        self.assertEqual((code, rows[0]["reason"]), (1, "unknown_submitted"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(self._usage()["total"], 1)

    def test_u7_plain_release_and_stop_stay_refused(self):
        self._unknown_row("collect_timeout")
        self._stop_writer()
        before = self.ledger_bytes()
        code, rows, _ = self.invoke("release", self.node, "--reason", "fixture release")
        self.assertEqual((code, rows[0]["reason"]), (1, "unknown_submitted"))
        code, rows, _ = self.invoke("stop", self.node, "--reason", "fixture stop")
        self.assertEqual((code, rows[0]["reason"]), (1, "unknown_submitted"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(self._usage()["total"], 1)

    def test_f1_confirmed_release_frees_remote_inflight_capacity(self):
        limits_path = self.config_dir / "limits.json"
        limits = json.loads(limits_path.read_text())
        limits["max_inflight_dispatches"] = 1
        limits["hosts"]["fixture"]["placements"].append("remote-a")
        limits_path.write_text(json.dumps(limits))

        next_claim = self.intake_plan_claim(item_ref="impl-next", owned_files=["src/other.py"])
        next_node = next_claim["node"]
        self.assertEqual(next_node, "impl-next")
        code, rows, err = self.route_node(next_node)
        self.assertEqual(code, 0, (rows, err))
        next_lane = rows[0]["decision"]["lane_id"]

        did, environment = "ctx_fixture1", "fixture-env"
        remote_route = dict(self.route, placement="remote-a", lane="codex-remote")
        remote_attempt = {key: remote_route[key] for key in _IDENTITY if key in remote_route}
        self.history.append_many([
            remote_route,
            dict(remote_attempt, type="submit", state="submitted", status="submitted", sample_ref=did,
                 reason=orca_remote.format_environment_binding(environment, attempt_id=self.claim["attempt"])),
            dict(remote_attempt, type="unknown_submitted", state="unknown_submitted", status="needs_you",
                 sample_ref=did, reason="collect_timeout"),
        ])
        host_reservations.register_state_dir(self.history.state_dir, config_dir=self.config_dir)

        code, rows, err = self.route_node(next_node)
        self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, "no_legal_candidate"), err)
        self.assertEqual({row["reason"] for row in rows[0]["excluded"] if row["cand"].split("/")[0] == next_lane},
                         {"lane_inflight_cap"})
        next_runner, _ = self.make_runner()
        dispatch_next = ("dispatch", next_node, "--spec-file", str(self.spec_file))
        code, rows, _ = self.invoke(*dispatch_next, runner=next_runner)
        self.assertEqual((code, rows[0]["reason"]), (1, "workro_inflight_cap"))
        self.assertEqual(self._usage()["total"], 1)
        code, rows, err = self.invoke("status", "--planes")
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0]["planes"]["remote"], 1)
        self.assertTrue(rows[0]["nodes"][self.node]["unknown_submitted"])

        stop_proof = CleanOrcaStop()

        def runner(argv, **kwargs):
            reply = stop_proof.reply(argv)
            if reply is not None:
                return reply
            self.assertEqual(argv[1:3], ["orchestration", "worker-show"])
            self.assertIn(did, argv)
            result = clean_destination_show(did, environment)
            return exec_local.CommandResult(0, json.dumps({"ok": True, "result": result}), "")

        cfg = orca_remote.OrcaRemoteConfig(
            command="orca", environment=environment, enabled=True, agents=frozenset({"codex"}),
            repo_selector=None, repo_selectors={}, worker_identity=None,
        )
        with patch.object(orca_remote, "load_orca_remote_config", return_value=(cfg, None)):
            code, rows, err = self.invoke("release", self.node, "--verify-stopped", "--reason", "fixture stop",
                                          runner=runner)
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"), err)
        self.assertEqual(self._usage()["total"], 0)

        code, rows, err = self.invoke("status", "--planes")
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0]["planes"]["remote"], 0)
        self.assertEqual(rows[0]["nodes"][self.node]["state"], "released")
        self.assertFalse(rows[0]["nodes"][self.node]["unknown_submitted"])
        self.assertEqual(self.route_node(next_node)[0], 0)
        code, rows, err = self.invoke(*dispatch_next, runner=next_runner)
        self.assertEqual(code, 0, (rows, err))

    def test_f2_agy_live_or_unreadable_terminal_keeps_unknown_seat(self):
        self._configure_agy_remote()
        identity = dict(node=self.node, graph=self.node, node_type="implement", placement="remote-a",
                        lane="agy-remote", agent="agy", attempt=self.claim["attempt"], fence=self.claim["fence"])
        self.history.append_many([
            dict(identity, type="route"),
            dict(identity, type="submit", status="submitted", sample_ref=self.AGY_TERMINAL, repo=self.REPO,
                 reason=remote_dispatch._host_binding(self.AGY_TARGET)),
            dict(identity, type="unknown_submitted", status="needs_you", sample_ref=self.AGY_TERMINAL,
                 reason="collect_ls_remote_failed"),
        ])
        host_reservations.register_state_dir(self.history.state_dir, config_dir=self.config_dir)
        before = self.ledger_bytes()
        live = {"handle": self.AGY_TERMINAL, "connected": True, "writable": True}
        for response, reason in (
            (exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"terminal": live}}), ""),
             "remote_terminal_live"),
            (exec_local.CommandResult(1, "", "fixture read failed"), "remote_terminal_status_unreadable"),
        ):
            with self.subTest(reason=reason):
                code, rows, err, calls = self._agy_stop_result(response)
                self._assert_agy_stop_call(calls, code, rows, err)
                row = rows[0]
                self.assertEqual((code, row["released"], row["reason"], row["proof"]),
                                 (1, False, reason, "agy_terminal_show"))
                self.assertEqual(self.ledger_bytes(), before)
                self.assertEqual(self._usage()["total"], 1)

    def test_f3_retry_completes_interrupted_verified_release(self):
        self._unknown_row("collect_timeout")
        self._stop_writer()
        start = len(self.history.read_events())
        append_many = Ledger.append_many

        def interrupt(ledger, events):
            self.assertEqual([ev["type"] for ev in events], ["receipt", "worker_release", "release"])
            append_many(ledger, events[:2])
            raise OSError(errno.EFBIG, "fixture write limit")

        with patch.object(Ledger, "append_many", interrupt):
            code, rows, err = self._verify_stopped()
        self.assertNotEqual(code, 0, (rows, err))
        self.assertEqual([ev["type"] for ev in self._released_rows(start)], ["receipt", "worker_release"])

        def no_runner(argv, **kwargs):
            self.fail("Retry should use the durable stop proof")

        retry = ("release", self.node, "--verify-stopped", "--reason", "fixture retry")
        code, rows, err = self.invoke(*retry, runner=no_runner)
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"), err)
        written = self._released_rows(start)
        self.assertEqual([ev["type"] for ev in written], ["receipt", "worker_release", "release"])
        self.assertEqual(written[-1]["status"], "attempt_failed")
        self.assertEqual(written[-1]["reason"], written[-2]["reason"])
        for field in ("attempt", "fence", "sample_ref"):
            self.assertEqual(written[-1][field], self.submit[field])
        self.assertEqual(self._usage()["total"], 0)
        before = self.ledger_bytes()
        self.assertEqual(self.invoke(*retry, runner=no_runner)[0], 0)
        self.assertEqual(self.ledger_bytes(), before)

    def _report_with_failed_cleanup(self, *, exit_code=0, stop_succeeds=False):
        self._dispatch({})
        if exit_code == 0:
            worktree = Path(os.path.realpath(self.submit["worktree_path"]))
            (worktree / "src/app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
            self.git(worktree, "commit", "-am", "Update synthetic answer")
        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": exit_code}))
        git_runner, _ = self.make_runner()

        def runner(argv, **kwargs):
            if argv[0] == "git":
                return git_runner(argv, **kwargs)
            if argv[1:3] == ["orchestration", "worker-stop"] and stop_succeeds:
                return exec_local.CommandResult(0, "", "")
            return exec_local.CommandResult(1, "", "fixture cleanup failed")

        code, rows, err = self.invoke("report", self.node, "--file", str(self.report_file), runner=runner)
        self.assertEqual((code, rows[0]["release_status"]), (int(exit_code != 0), "release_failed"), err)
        events = self.history.read_events()
        report = [ev for ev in events if ev["type"] in ("receipt", "worker_release", "unknown_submitted")]
        self.assertEqual([(ev["type"], ev["status"]) for ev in report], [
            ("receipt", "completed" if exit_code == 0 else "failed"),
            ("worker_release", "release_failed"), ("unknown_submitted", "unknown_submitted"),
        ])
        return report

    def _verify_reported_worker(self, *, live=False):
        proof = CleanOrcaStop()
        calls = []

        def runner(argv, **kwargs):
            calls.append(list(argv))
            result = {"dispatchId": self.DISPATCH_ID, "state": "succeeded", "stage": "settled",
                      "liveness": "live" if live else "exited", "terminalState": "active" if live else "released"}
            return proof.reply(argv) or exec_local.CommandResult(0, json.dumps({"ok": True, "result": result}), "")

        response = self.invoke("release", self.node, "--verify-stopped", "--reason", "fixture stop", runner=runner)
        expected = [["orca", "orchestration", "worker-show", "--environment", "local",
                     "--dispatch", self.DISPATCH_ID, "--json"]]
        if not live:
            expected.extend(clean_stop_calls("orca", self.DISPATCH_ID, "local", end_task=False))
        self.assertEqual(calls, expected, response)
        return response

    def _assert_done_refusal(self, command="release", *, verify=True):
        before = self.ledger_bytes()
        calls = []
        args = [command, self.node, "--reason", "fixture stop"]
        if verify:
            args.append("--verify-stopped")
        code, rows, err = self.invoke(*args, runner=lambda argv, **kw: calls.append(argv))
        self.assertEqual((code, rows[0]["reason"]), (1, "node_already_done"), err)
        self.assertFalse(rows[0]["stopped" if command == "stop" else "released"])
        self.assertEqual(calls, [])
        self.assertEqual(self.ledger_bytes(), before)

    def test_t1_completed_report_releases_only_the_worker_after_confirmed_stop(self):
        receipt, _, _ = self._report_with_failed_cleanup()
        self.assertEqual(self._usage()["heavy"], 1)
        self.assertIn("commit", receipt)
        self._assert_done_refusal(verify=False)
        self._assert_done_refusal("stop", verify=False)
        before = self.history.read_events()
        code, rows, err = self._verify_reported_worker()
        self.assertEqual((code, rows[0]), (0, {"released": True, "reason": "operator_stopped",
                                              "node": self.node, "dispatch_id": self.DISPATCH_ID}), err)
        events = self.history.read_events()
        self.assertEqual(events[:-1], before)
        released = events[-1]
        self.assertEqual((released["type"], released["status"], released["command"], released["reason"]),
                         ("worker_release", "stopped_and_released", "proof:orca_worker_show", "fixture stop"))
        for key in ("node", "graph", "attempt", "fence", "sample_ref"):
            self.assertEqual(released[key], self.submit[key])
        self.assertEqual([ev for ev in events if ev["type"] == "receipt"], [receipt])
        self.assertEqual(self._usage()["heavy"], 0)
        self.assertEqual(self.invoke("status")[1][0]["nodes"][self.node]["state"], "done")

    def test_t2_completed_report_with_live_worker_keeps_seat(self):
        self._report_with_failed_cleanup(stop_succeeds=True)
        before = self.ledger_bytes()
        code, rows, err = self._verify_reported_worker(live=True)
        self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "orca_worker_show_live",
                                              "proof": "orca_worker_show", "dispatch_id": self.DISPATCH_ID}), err)
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(self._usage()["heavy"], 1)

    def test_t3_failed_report_keeps_existing_unknown_release_path(self):
        self._report_with_failed_cleanup(exit_code=1)
        self.assertEqual(self._usage()["heavy"], 1)
        start = len(self.history.read_events())
        code, rows, err = self._verify_reported_worker()
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"), err)
        self.assertEqual([(ev["type"], ev["status"]) for ev in self._released_rows(start)], [
            ("receipt", "failed"), ("worker_release", "stopped_and_released"), ("release", "attempt_failed"),
        ])
        self.assertEqual(self._usage()["heavy"], 0)

    def test_t4_done_requires_trailing_unknown_for_the_same_dispatch(self):
        receipt, failed, unknown = self._report_with_failed_cleanup()
        events = self.history.read_events()
        Path(self.history.path).write_bytes(b"")
        self.history.append_many(events[:events.index(receipt) + 1])
        self._assert_done_refusal()
        self.history.append(failed)
        self._assert_done_refusal()
        self.history.append(dict(unknown, sample_ref="ctx_other"))
        self._assert_done_refusal()

    def test_t5_completed_cleanup_retry_uses_durable_proof(self):
        lanes_path = self.config_dir / "lanes.json"
        lanes = json.loads(lanes_path.read_text())
        lanes["lanes"][0]["id"] = "fixture-lane"
        lanes_path.write_text(json.dumps(lanes))
        self.assertEqual(self.route_node(self.node)[0], 0)
        self._report_with_failed_cleanup()
        self.assertEqual(self.submit["placement"], "fixture-lane")
        self.assertEqual(self._verify_reported_worker()[0], 0)
        before = self.ledger_bytes()
        calls = []
        code, rows, err = self.invoke("release", self.node, "--verify-stopped", "--reason", "fixture retry",
                                      runner=lambda argv, **kw: calls.append(argv))
        self.assertEqual((code, rows[0]["released"], rows[0]["dispatch_id"]), (0, True, self.DISPATCH_ID), err)
        self.assertEqual(calls, [])
        self.assertEqual(self.ledger_bytes(), before)

    def test_t6_confirmed_cleanup_preserves_completion_in_all_projections(self):
        receipt, _, _ = self._report_with_failed_cleanup()
        events = self.history.read_events()
        completed = dispatch.replay_ledger_nodes(events[:events.index(receipt) + 1])[self.node]
        self.assertEqual(self._usage()["heavy"], 1)
        self.assertIn(self.node, dispatch._resolve_inflight_entries(events)[1])
        self.assertEqual(host_reservations.count_local_attempts(events), 1)
        identity = {key: self.submit[key] for key in _IDENTITY if key in self.submit}
        self.history.append(dict(identity, type="worker_release", state="stopped_and_released",
                                 status="stopped_and_released", command="proof:orca_worker_show", reason="fixture stop"))
        events = self.history.read_events()
        self.assertEqual(self._usage()["total"], 0)
        self.assertEqual(dispatch._resolve_inflight_entries(events), ([], {}))
        self.assertEqual(host_reservations.count_local_attempts(events), 0)
        self.assertEqual(host_reservations.counts("local", config_dir=self.config_dir), {})
        code, rows, err = self.invoke("status", "--planes")
        self.assertEqual(code, 0, err)
        self.assertEqual(rows[0]["planes"]["local"], 0)
        status = rows[0]["nodes"][self.node]
        self.assertEqual((status["state"], status["unknown_submitted"]), ("done", False))
        self.assertEqual(dispatch.replay_ledger_nodes(events)[self.node], completed)
        self.assertEqual([ev for ev in events if ev["type"] == "receipt"], [receipt])

    def test_t7_completed_cleanup_requires_order_identity_and_local_orca(self):
        prefix = self.ledger_bytes()
        receipt, failed, unknown = self._report_with_failed_cleanup()
        submit = self.submit
        cases = {
            "cleanup before receipt": [submit, failed, receipt, unknown],
            "unknown before cleanup": [submit, receipt, unknown, failed],
            "no failed cleanup": [submit, receipt, unknown],
            "different graph": [submit, receipt, dict(failed, graph="other"), unknown],
            "different fence": [submit, receipt, failed, dict(unknown, fence=submit["fence"] + 1)],
            "different attempt": [submit, receipt, dict(failed, attempt=submit["attempt"] + 1), unknown],
            "different dispatch": [submit, receipt, dict(failed, sample_ref="ctx_other"), unknown],
            "missing graph": [submit, receipt, failed, {k: v for k, v in unknown.items() if k != "graph"}],
            "missing placement": [{k: v for k, v in submit.items() if k != "placement"}, receipt, failed, unknown],
            "remote route": [dict(self.route, placement="remote-a"), submit, receipt, failed, unknown],
            "remote binding": [dict(submit, reason=orca_remote.format_environment_binding("fixture")),
                               receipt, failed, unknown],
        }
        for placement in ("local_non_repo", "vm_pro", "remote-a", "cursor_cloud", "unresolved"):
            cases[placement] = [dict(submit, placement=placement), receipt, failed, unknown]
        for label, rows in cases.items():
            with self.subTest(case=label):
                Path(self.history.path).write_bytes(prefix)
                self.history.append_many(rows)
                self._assert_done_refusal()

    def test_completed_cleanup_preserves_claim_guards(self):
        self._report_with_failed_cleanup()
        with patch("workro.cli.cursor_cloud.has_inflight_claim", return_value=True):
            self._assert_done_refusal()
        self.history.append(dict(type="claim", state="write_ahead", status="write_ahead", node=self.node,
                                 graph=self.submit["graph"], attempt=self.submit["attempt"], fence=self.submit["fence"]))
        self._assert_done_refusal()

    def test_completed_cleanup_requires_a_matching_verified_release(self):
        self._report_with_failed_cleanup()
        identity = {key: self.submit[key] for key in _IDENTITY if key in self.submit}
        proof = dict(identity, type="worker_release", status="stopped_and_released", command="proof:orca_worker_show")
        for field, value in (("graph", "other"), ("node", "other"), ("attempt", self.submit["attempt"] + 1),
                             ("fence", self.submit["fence"] + 1), ("sample_ref", "ctx_other")):
            with self.subTest(field=field):
                self.history.append({**proof, field: value})
                events = self.history.read_events()
                self.assertEqual(self._usage()["heavy"], 1)
                self.assertIn(self.node, dispatch._resolve_inflight_entries(events)[1])
                self.assertEqual(host_reservations.count_local_attempts(events), 1)
                self.assertTrue(dispatch.replay_ledger_nodes(events)[self.node]["unknown_submitted"])
        self.assertEqual(self._verify_reported_worker()[0], 0)
        self.assertEqual(self._usage()["heavy"], 0)


def load_tests(loader, tests, pattern):
    """Run only this module's cases; the inherited seat-hold cases run in their own module."""
    names = sorted(name for name in vars(UnknownSeatTests) if name.startswith("test_"))
    return unittest.TestSuite(UnknownSeatTests(name) for name in names)


if __name__ == "__main__":
    unittest.main()
