"""Session isolation for paired Orca cleanup, using synthetic ledger rows and runners."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests._helpers_stop_successor import CleanOrcaStop
from workro import accept_policy, cli, dispatch, exec_local, exec_local_report
from workro import host_reservations, orca_remote, remote_dispatch
from workro.ledger import Ledger


SESSION_ID = "ORCA_AGENT_SESSION_ID"
SPAWN_TOKEN = "ORCA_AGENT_SESSION_SPAWN_TOKEN"
SESSION = {SESSION_ID: "placeholder-session", SPAWN_TOKEN: "placeholder-spawn"}
REMOTE = orca_remote.PLACEMENT
ENVIRONMENT = "paired"
NODE = "item"
DID = "ctx_sample1"
REPO = "example/project"
NOW = 1_700_000_000.0


def submit(**changes):
    return {
        "type": "submit", "state": "submitted", "status": "submitted", "node_type": "implement",
        "graph": NODE, "node": NODE, "attempt": 1, "fence": 1, "sample_ref": DID,
        "placement": REMOTE, "agent": "grok", "lane": "remote", "branch": f"workro/{NODE}",
        "reason": orca_remote.format_environment_binding(ENVIRONMENT), "timestamp": NOW,
        **changes,
    }


class RecordingRunner:
    def __init__(self):
        self.calls = []
        self.show_state = "stopped"
        self.stop_check = CleanOrcaStop()
        self.after_call = None
        self.release_codes = []

    def __call__(self, argv, env, cwd=None, timeout=None):
        self.calls.append((list(argv), dict(env), timeout))
        verb = argv[2]
        if self.after_call:
            self.after_call(verb)
        reply = self.stop_check.reply(argv)
        if reply is not None:
            return reply
        result = {"dispatchId": DID}
        if verb == "worker-show":
            result = {"dispatchId": argv[argv.index("--dispatch") + 1], "state": self.show_state}
            if self.show_state == "stopped":
                result.update(stage="process_stopped", liveness="exited", terminalState="released")
        elif verb == "worker-release" and self.release_codes:
            return exec_local.CommandResult(self.release_codes.pop(0), "", "")
        return exec_local.CommandResult(0, json.dumps({"ok": True, "result": result}), "")

    def run_ok(self, cmd, env, step, next_cmd, *, timeout):
        return self(cmd, env, timeout=timeout).stdout

    def verbs(self):
        return [cmd[2] for cmd, _, _ in self.calls]


class SessionBoundaryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.config = self.root / "config"
        self.config.mkdir()
        self.ledger = Ledger(str(self.root / "state"))
        self.cfg = orca_remote.OrcaRemoteConfig(
            enabled=True, command="orca", environment=ENVIRONMENT, repo_selector="name:project",
            repo_selectors={}, agents=orca_remote.SUPPORTED_AGENTS,
            worker_identity=orca_remote.WorkerIdentity("", ""), timeouts=orca_remote.OrcaTimeouts(release_s=7),
        )
        self.caller = {"HOME": str(self.root), "WORKRO_CONFIG_DIR": str(self.config), "EXTRA": "keep", **SESSION}
        self.driver = dict(self.caller, DRIVER="shared")
        self.runner = RecordingRunner()
        env_patch = patch.dict(os.environ, self.caller, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        config_patch = patch.object(orca_remote, "load_orca_remote_config", side_effect=lambda **kw: (self.cfg, None))
        config_patch.start()
        self.addCleanup(config_patch.stop)
        (self.config / "limits.json").write_text(json.dumps({
            "review_leg_deadline_s": {"value": {REMOTE: 1}, "source": "synthetic"},
            "freshness_s": {"value": 600, "source": "synthetic"},
        }), encoding="utf-8")

    def _cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(["--state-dir", self.ledger.state_dir, *args], runner=self.runner)
        self.assertTrue(out.getvalue(), err.getvalue())
        return rc, json.loads(out.getvalue())

    def _open_stop(self, **changes):
        handover = self.root / "handover.json"
        handover.write_text(json.dumps({
            "item_ref": NODE, "repo": REPO, "acceptance": ["checks pass"], "kind": "implement",
            "data_level": "normal", "risk_tier": "small", "handed_at": "2026-12-18T00:00:00Z",
            "source": {"plan_sha256": "a" * 64, "approval": "approved"},
            "base_sha": "b" * 40, "owned_files": ["src/example.py"],
        }), encoding="utf-8")
        for args in (("intake-handover", str(handover)), ("plan", NODE), ("next",)):
            rc, result = self._cli(*args)
            self.assertEqual(rc, 0, result)
        row = submit(attempt=result["attempt"], fence=result["fence"], **changes)
        if row["placement"] == "local":
            row.pop("reason")
        self.ledger.append(row)

    def _stop(self):
        return self._cli("stop", NODE, "--reason", "synthetic stop")

    def _collect(self):
        self.runner.show_state = "failed"
        return self._cli("collect", NODE)

    def _review(self, row, *, state="running", did=DID, timeout_s=60, ls_remote=None):
        self.runner.show_state = state
        leg = accept_policy.ReviewLegCollection(
            self.ledger, NODE, 1, cfg_dir=str(self.config), placement=REMOTE, did=did, is_review=True,
            pending_submit=row, timeout_s=timeout_s, run_deadline=None, clock=lambda: 0,
        )
        with patch.object(remote_dispatch, "_ls_remote_commit", side_effect=ls_remote,
                          return_value=(None, "remote_commit_not_found")):
            return leg.wait_remote(1, self.driver, run_ok=self.runner.run_ok, sh=self.runner,
                                   fail=self.fail, review_time_left=lambda: None)

    def _assert_cleanup(self, verb, *, driver=False):
        call, = [call for call in self.runner.calls if call[0][2] == verb]
        argv, child, timeout = call
        self.assertEqual(argv, ["orca", "orchestration", verb, "--environment", ENVIRONMENT, "--dispatch", DID])
        self.assertEqual(timeout, 7)
        base = self.driver if driver else self.caller
        self.assertEqual(child, {key: value for key, value in base.items() if key not in SESSION})
        self.assertEqual(dict(os.environ), self.caller)
        self.assertEqual(self.driver, dict(self.caller, DRIVER="shared"))

    def _assert_pending(self, reason, *, did=DID):
        events = self.ledger.read_events()
        self.assertEqual(events[-1]["type"], "worker_release")
        self.assertEqual(events[-1]["status"], "release_failed")
        self.assertEqual(events[-1]["state"], "release_pending")
        self.assertEqual(events[-1]["reason"], reason)
        self.assertEqual(events[-1].get("sample_ref"), did)
        self.assertTrue(remote_dispatch.has_pending_orca_release(events, NODE))
        self.assertEqual(len(host_reservations._extract_unsettled_ledger_attempts(events, host_seats=True)), 1)
        host_reservations.register_state_dir(self.ledger.state_dir, config_dir=self.config)
        self.assertEqual(host_reservations.counts(REMOTE, config_dir=self.config), {REMOTE: {"remote": 1}})

    def test_t1_workro_stop(self):
        self._open_stop()
        rc, result = self._stop()
        self.assertEqual((rc, result["stopped"], result["released"]), (0, True, True))
        self._assert_cleanup("worker-stop")

    def test_t2_collect_release(self):
        self.ledger.append(submit())
        rc, result = self._collect()
        self.assertEqual((rc, result["reason"]), (1, "orca_worker_failed"))
        self.assertEqual(self.runner.verbs(), ["worker-show", "worker-release"])
        self.assertEqual(self.runner.calls[0][1], exec_local._scrubbed_worker_env())
        self._assert_cleanup("worker-release")
        self.assertEqual([ev["status"] for ev in self.ledger.read_events()[1:]], ["failed", "released", "attempt_failed"])

    def test_t2_review_release(self):
        row = submit(node_type="review")
        self.ledger.append(row)
        self.assertTrue(self._review(row, state="exited"))
        self.assertEqual(self.runner.verbs(), ["worker-show", "worker-release"])
        self.assertEqual(self.runner.calls[0][1], self.driver)
        self._assert_cleanup("worker-release", driver=True)
        self.assertEqual(self.ledger.read_events()[1]["reason"], "orca_worker_stopped")

    def test_t2_review_deadline_stop(self):
        row = submit(node_type="review")
        self.ledger.append(row)
        self.assertTrue(self._review(row))
        self.assertEqual(self.runner.verbs(), ["worker-show", "worker-stop", "worker-release"])
        self.assertEqual(self.runner.calls[0][1], self.driver)
        self._assert_cleanup("worker-stop", driver=True)
        self._assert_cleanup("worker-release", driver=True)
        self.assertEqual(self.ledger.read_events()[1]["reason"], "review_leg_timeout")

    def _cleanup(self, events, *, verb="worker-release", did=DID, spawn=None, env=None):
        return orca_remote.run_worker_cleanup(
            self.cfg, events=events, graph=NODE, node=NODE, attempt=1, fence=1, dispatch_id=did, verb=verb,
            env=self.driver if env is None else env, spawn=spawn or self.runner,
        )

    def _refused(self, events, reason="dispatch_not_in_ledger", **kwargs):
        for env in (self.driver, {}):
            self.assertEqual(self._cleanup(events, env=env, **kwargs), (None, reason))
        self.assertEqual(self.runner.calls, [])

    def test_t3_no_submit(self):
        self._refused([])

    def test_t3_wrong_node(self):
        self._refused([submit(node="other")])

    def test_t3_wrong_graph(self):
        self._refused([submit(graph="other")])

    def test_t3_wrong_attempt(self):
        self._refused([submit(attempt=2)])

    def test_t3_wrong_fence(self):
        self._refused([submit(fence=2)])

    def test_t3_wrong_submit_status(self):
        self._refused([submit(status="failed")])
        self._refused([submit(state="failed")])

    def test_t3_reason_prefix_only(self):
        self._refused([submit(agent="other")])

    def test_t3_local_submit(self):
        self._refused([submit(placement="local")])

    def test_t3_detached_submit(self):
        self._refused([submit(), {"type": "claim", "node": NODE, "attempt": 2, "fence": 2}])

    def test_t3_duplicate_submit(self):
        self._refused([submit(), submit()])

    def test_t3_another_verb(self):
        self._refused([submit()], "unsupported_cleanup_verb", verb="worker-show")

    def test_t3_another_dispatch(self):
        self._refused([submit()], did="ctx_other")

    def test_t3_id_only_in_arguments(self):
        row = submit()
        del row["sample_ref"]
        self._refused([row])

    def test_t3_missing_fields(self):
        for key in ("graph", "node", "attempt", "fence", "type", "status", "placement", "agent", "reason"):
            with self.subTest(field=key):
                row = submit()
                del row[key]
                self._refused([row], "missing_recorded_orca_environment" if key == "reason" else "dispatch_not_in_ledger")
        self._refused([submit(reason="orca_env:local")], "missing_recorded_orca_environment")
        self._refused([submit(fence=True)])

    def test_t3_collect_environment_changed(self):
        self.ledger.append(submit())
        self.cfg = replace(self.cfg, environment="other")
        rc, result = self._collect()
        self.assertEqual((rc, result["reason"]), (1, "orca_environment_changed"))
        self.assertEqual(self.runner.calls, [])
        self._assert_pending("orca_environment_changed")

    def test_t3_review_environment_changed(self):
        row = submit(node_type="review")
        self.ledger.append(row)
        self.cfg = replace(self.cfg, environment="other")
        for state in ("exited", "running"):
            with self.subTest(state=state):
                self.assertFalse(self._review(row, state=state))
                self.assertEqual(self.runner.calls, [])

    def test_t3a_stop_refusal_writes_nothing(self):
        self._open_stop(agent="other")
        before = Path(self.ledger.path).read_bytes()
        rc, result = self._stop()
        self.assertEqual((rc, result["reason"]), (1, "dispatch_not_in_ledger"))
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(Path(self.ledger.path).read_bytes(), before)

    def test_t3b_fallback_or_unbound_after_poll(self):
        for state in ("exited", "running"):
            for case in ("fallback", "unbound", "detached"):
                with self.subTest(state=state, case=case):
                    self.ledger = Ledger(str(self.root / f"{state}-{case}"))
                    self.config = self.root / f"config-{state}-{case}"
                    self.config.mkdir()
                    (self.config / "limits.json").write_bytes((self.root / "config/limits.json").read_bytes())
                    self.runner.calls.clear()
                    row = submit(node_type="review")
                    if case == "fallback":
                        del row["sample_ref"]
                    if case == "unbound":
                        del row["graph"]
                    self.ledger.append(row)
                    supplied = dict(row, sample_ref="ctx_other") if case == "detached" else row
                    self.assertFalse(self._review(supplied, state=state, did="ctx_fallback"))
                    self.assertEqual(self.runner.verbs(), ["worker-show"])
                    self.assertEqual(self.runner.calls[0][1], self.driver)
                    self._assert_pending("dispatch_not_in_ledger", did=row.get("sample_ref"))
                    events = self.ledger.read_events()
                    self.assertEqual([ev["type"] for ev in events], ["submit", "worker_release"])
                    self.assertNotIn("ctx_fallback", str(events))
                    self.assertNotIn("ctx_other", str(events))

    def _change_environment(self, verb):
        self.cfg = replace(self.cfg, environment="other")

    def _review_at_release_deadline(self, row, *, state="exited", drift=False):
        self.ledger.append(row)
        budget = 5.0
        with patch.object(accept_policy, "time") as clock:
            clock.time.return_value = NOW + 1  # The leg deadline has elapsed at the first poll.
            clock.monotonic.return_value = 0.0

            def expire_run():
                clock.monotonic.return_value = budget
                if drift:
                    self.cfg = replace(self.cfg, environment="other")

            def missing_commit(*args, **kwargs):
                expire_run()
                return None, "remote_commit_not_found"

            self.runner.after_call = lambda verb: expire_run() if verb == "worker-stop" else None
            return self._review(row, state=state, did="ctx_fallback", timeout_s=budget, ls_remote=missing_commit)

    def _assert_unbound_at_release_deadline(self, missing):
        row = submit(node_type="review")
        del row[missing]
        self.assertFalse(self._review_at_release_deadline(row))
        self.assertEqual(self.runner.verbs(), ["worker-show"])
        self._assert_pending("dispatch_not_in_ledger", did=row.get("sample_ref"))
        events = self.ledger.read_events()
        self.assertEqual([ev["type"] for ev in events], ["submit", "worker_release"])
        self.assertNotIn("ctx_fallback", str(events))

    def test_t3b_fallback_at_release_deadline(self):
        self._assert_unbound_at_release_deadline("sample_ref")

    def test_t3b_missing_graph_at_release_deadline(self):
        self._assert_unbound_at_release_deadline("graph")

    def test_t3c_stop_consumes_run_budget_and_environment_changes(self):
        row = submit(node_type="review")
        self.assertFalse(self._review_at_release_deadline(row, state="running", drift=True))
        self.assertEqual(self.runner.verbs(), ["worker-show", "worker-stop"])
        self._assert_pending("orca_environment_changed")
        self.assertEqual([ev["type"] for ev in self.ledger.read_events()], ["submit", "worker_release"])

    def test_bound_review_at_release_deadline_keeps_terminal_receipt(self):
        for state, reason, verbs in (
            ("exited", "orca_worker_stopped", ["worker-show"]),
            ("running", "review_leg_timeout", ["worker-show", "worker-stop"]),
        ):
            with self.subTest(state=state):
                self.ledger = Ledger(str(self.root / state))
                self.runner.calls.clear()
                row = submit(node_type="review")
                self.assertTrue(self._review_at_release_deadline(row, state=state))
                self.assertEqual(self.runner.verbs(), verbs)
                events = self.ledger.read_events()
                self.assertEqual(events, [row, dict(row, type="receipt", state="failed", status="failed",
                                                    reason=reason, exit_code=1, timestamp=events[-1]["timestamp"])])
                self.assertTrue(remote_dispatch.has_pending_orca_release(events, NODE))
                self.assertEqual(host_reservations._extract_unsettled_ledger_attempts(events, host_seats=True), [])

    def test_t3c_stop_succeeds_release_gate_refuses(self):
        row = submit(node_type="review")
        self.ledger.append(row)
        self.runner.after_call = lambda verb: self._change_environment(verb) if verb == "worker-stop" else None
        self.assertFalse(self._review(row))
        self.assertEqual(self.runner.verbs(), ["worker-show", "worker-stop"])
        self._assert_pending("orca_environment_changed")
        events = self.ledger.read_events()
        self.assertEqual(events, [row, dict(row, type="worker_release", state="release_pending",
                                             status="release_failed", reason="orca_environment_changed",
                                             timestamp=events[-1]["timestamp"])])
        self.assertEqual(dispatch.count_inflight_dispatches(events), 1)

    def test_t3c_collect_release_gate_refuses_then_recovers(self):
        self.ledger.append(submit())
        self.runner.after_call = self._change_environment
        self.runner.show_state = "failed"
        execution, placement, _ = remote_dispatch.load_submitted_remote_execution(self.ledger.read_events(), NODE)
        result = remote_dispatch.collect_remote(execution, ledger=self.ledger, placement=placement,
                                                config_dir=self.config, runner=self.runner)
        self.assertEqual((result.outcome, result.reason), ("refused", "orca_environment_changed"))
        self.assertEqual(self.runner.verbs(), ["worker-show"])
        self._assert_pending("orca_environment_changed")
        self.cfg = replace(self.cfg, environment=ENVIRONMENT)
        self.runner.after_call = None
        self._collect()
        events = self.ledger.read_events()
        self.assertFalse(remote_dispatch.has_pending_orca_release(events, NODE))
        self.assertEqual(dispatch.count_inflight_dispatches(events), 0)

    def test_t3c_collect_binding_changes_during_poll(self):
        self.ledger.append(submit())
        self.runner.after_call = lambda verb: self.ledger.append(submit())
        rc, result = self._collect()
        self.assertEqual((rc, result["reason"]), (1, "dispatch_not_in_ledger"))
        self.assertEqual(self.runner.verbs(), ["worker-show"])
        self._assert_pending("dispatch_not_in_ledger")

    def test_t3d_stop_uses_recorded_environment(self):
        self._open_stop()
        self.cfg = replace(self.cfg, environment="other")
        self.assertEqual(self._stop()[0], 0)
        self._assert_cleanup("worker-stop")

    def test_t4_either_key_alone(self):
        for key in SESSION:
            with self.subTest(key=key):
                original = {key: SESSION[key], "EXTRA": "keep"}
                def spawn(argv, child):
                    self.assertEqual(child, {"EXTRA": "keep"})
                    child.clear()
                    return 0
                self.assertEqual(self._cleanup([submit()], env=original, spawn=spawn), (0, None))
                self.assertEqual(original, {key: SESSION[key], "EXTRA": "keep"})

    def _assert_stop_checks(self):
        for verb in ("worker-show", "worker-list", "task-update", "task-list"):
            self.assertIn(verb, self.runner.verbs())
        for argv, env, _ in self.runner.calls[1:]:
            # Origin show and task calls use the caller env. Destination checks use the worker env.
            expected = exec_local._scrubbed_worker_env() if "--environment" in argv else self.caller
            self.assertEqual(env, expected)
            self.assertEqual(env[SESSION_ID], SESSION[SESSION_ID])

    def test_t5_show_list_and_task_update_keep_base_env(self):
        self._open_stop()
        self.assertEqual(self._stop()[0], 0)
        self._assert_stop_checks()

    def test_t5_worker_start_keeps_scrubbed_env(self):
        record = exec_local.DispatchRecord(
            node_id=NODE, task_id=NODE, attempt_id=1, fence=1, lane="remote", agent="grok", model="grok-4",
            effort="high", account_handle="placeholder", family="xai", target_repo_key=REPO, base_sha="b" * 40,
            owned_files=("src/example.py",), spec_text="Synthetic task", node_type="implement",
        )
        with patch.object(remote_dispatch, "_repo_policy_snapshot", return_value=(True, ((REPO, False),))), \
                patch.object(remote_dispatch, "_resolve_remote_base_and_rules",
                             return_value=(record, record.base_sha, "a" * 64, None)):
            result = remote_dispatch.execute_remote(record, placement=REMOTE, ledger=self.ledger,
                                                    config_dir=self.config, runner=self.runner, now=NOW)
        self.assertEqual(result.status, "submitted", result.reason)
        self.assertEqual(self.runner.verbs(), ["worker-start"])
        self.assertEqual(self.runner.calls[0][1], exec_local._scrubbed_worker_env())
        self._collect()
        self._assert_cleanup("worker-release")

    def test_t5_local_workro_stop(self):
        self._open_stop(placement="local", lane="local_orca_worker")
        self.assertEqual(self._stop()[0], 0)
        self.assertEqual(self.runner.verbs()[0], "worker-stop")
        self.assertEqual(self.runner.calls[0][1], exec_local._scrubbed_worker_env())
        self._assert_stop_checks()

    def test_t5_local_report_release_stop_and_retry(self):
        execution = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True, lane="local_orca_worker",
            node_id=NODE, task_id=NODE, attempt_id=1, fence=1, dispatch_id=DID, node_type="implement",
            agent="grok", model="grok-4", family="xai", account_handle="placeholder", effort="high",
        )
        self.runner.release_codes = [1, 0]
        result = exec_local_report.record_worker_report(
            execution, {"dispatch_id": DID, "exit_code": 1}, ledger=self.ledger,
            config_dir=self.config, runner=self.runner, now=NOW,
        )
        self.assertEqual(result.release_status, "stopped_and_released")
        self.assertEqual(self.runner.verbs(), ["worker-release", "worker-stop", "worker-release"])
        for _, env, _ in self.runner.calls:
            self.assertEqual(env, exec_local._scrubbed_worker_env())

    def test_t5_local_review_stop(self):
        self.runner.show_state = "running"
        reason = accept_policy.collect_local_review_aware(
            "orca", DID, self.root / "report", 1, 60, self.driver, (self.ledger.state_dir, NODE, 1),
            run_ok=self.runner.run_ok, fail=self.fail, review_time_left=lambda: None, leg_deadline_s=0,
        )
        self.assertEqual(reason, "review_leg_timeout")
        self.assertEqual(self.runner.verbs(), ["worker-show", "worker-stop"])
        for _, env, _ in self.runner.calls:
            self.assertEqual(env, self.driver)

    def test_t6_bound_rows_without_session_variables(self):
        self.caller = {k: v for k, v in self.caller.items() if k not in SESSION}
        self.driver = dict(self.caller, DRIVER="shared")
        with patch.dict(os.environ, self.caller, clear=True):
            self._open_stop()
            self.assertEqual(self._stop()[0], 0)
            self._assert_cleanup("worker-stop")
            self.runner.calls.clear()
            self.ledger = Ledger(str(self.root / "collect"))
            self.ledger.append(submit())
            self.assertEqual(self._collect()[1]["reason"], "orca_worker_failed")
            self._assert_cleanup("worker-release")
            for state in ("exited", "running"):
                with self.subTest(state=state):
                    self.runner.calls.clear()
                    self.ledger = Ledger(str(self.root / state))
                    row = submit(node_type="review")
                    self.ledger.append(row)
                    self.assertTrue(self._review(row, state=state))
                    if state == "running":
                        self._assert_cleanup("worker-stop", driver=True)
                    self._assert_cleanup("worker-release", driver=True)
                    self.assertEqual([ev["status"] for ev in self.ledger.read_events()[1:]],
                                     ["failed", "stopped_and_released", "attempt_failed"])

    def test_t7_cleanup_returns_only_fixed_results(self):
        for outcome, expected in (("success", (0, None)), ("error", (None, "exec_error")),
                                  ("timeout", (None, "timeout"))):
            with self.subTest(outcome=outcome):
                def spawn(argv, child):
                    if outcome == "timeout":
                        raise subprocess.TimeoutExpired(argv, 1, stderr=SESSION[SESSION_ID])
                    if outcome == "error":
                        raise OSError(str(argv) + SESSION[SPAWN_TOKEN])
                    return 0

                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    result = self._cleanup([submit()], spawn=spawn)
                self.assertEqual((result, stderr.getvalue()), (expected, ""))
                self.assertEqual(self.ledger.read_events(), [])

    def test_t7_collect_keeps_runner_diagnostics_private(self):
        for outcome in ("success", "error", "timeout"):
            with self.subTest(outcome=outcome):
                self.ledger = Ledger(str(self.root / outcome))
                self.ledger.append(submit())
                self.runner.show_state = "failed"
                execution, placement, _ = remote_dispatch.load_submitted_remote_execution(self.ledger.read_events(), NODE)

                def runner(argv, **kwargs):
                    if argv[2] == "worker-show":
                        return self.runner(argv, **kwargs)
                    detail = " ".join(argv) + str(SESSION)
                    if outcome == "error":
                        raise OSError(detail)
                    if outcome == "timeout":
                        raise subprocess.TimeoutExpired(argv, 1, stderr=detail)
                    return exec_local.CommandResult(0, detail, detail)

                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    result = remote_dispatch.collect_remote(execution, ledger=self.ledger, placement=placement,
                                                            config_dir=self.config, runner=runner)
                events = self.ledger.read_events()
                release, = [ev for ev in events if ev["type"] == "worker_release"]
                self.assertEqual(release["status"], "released" if outcome == "success" else "release_failed")
                for value in (*SESSION.values(), "--dispatch", "--environment"):
                    self.assertNotIn(value, str((result, events, stderr.getvalue())))
