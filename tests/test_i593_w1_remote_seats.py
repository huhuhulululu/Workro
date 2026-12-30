"""Regression tests for Card W1-3 (remote seat leaks, vm_free collect routing, policy/security consistency)."""
from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch

from tests._helpers_remote_dispatch import (
    FAKE_SCRIPT,
    FAKE_SSH,
    install_agy_orca_stub,
    parse_fake_log,
    signed_policy,
    submit_ok,
    write_executable,
    write_repo_policy,
)
from tests.cli_harness import CliFlowMixin
from workro import (
    accept_policy,
    dispatch,
    exec_local,
    host_reservations,
    orca_remote,
    policy,
    remote_dispatch,
    scheduler,
)
from workro.ledger import Ledger, validate_event


def _write_policy_with_denied(
    config_dir: Path,
    repo: str,
    *,
    local_only: bool = False,
    repo_class: str = "normal",
    denied_placements: tuple[str, ...] = (),
) -> None:
    entry: dict = {"local_only": local_only, "repo_class": repo_class}
    if denied_placements:
        entry["denied_placements"] = list(denied_placements)
    legacy = {"repos": {repo: {"local_only": local_only, "repo_class": repo_class}}}
    (config_dir / "legacy-policy.json").write_text(json.dumps(legacy), encoding="utf-8")
    (config_dir / "config.json").write_text(
        json.dumps({"legacy_repo_policy_path": "legacy-policy.json"}), encoding="utf-8",
    )
    (config_dir / "repo-policy.json").write_text(
        json.dumps(signed_policy({repo: entry}, legacy)), encoding="utf-8",
    )


class AgyFailedWriterSeatAndHostNoneTests(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake_log = self.root / "fake_calls.log"
        self.close_log = self.root / "orca_close.log"
        self.ssh_bin = self.root / "fake_ssh_bin"
        self.ssh_bin.mkdir(exist_ok=True)
        write_executable(self.ssh_bin / "ssh", FAKE_SSH)
        path_patch = patch.dict(os.environ, {"PATH": f"{self.ssh_bin}{os.pathsep}{os.environ.get('PATH', '')}"})
        path_patch.start()
        self.addCleanup(path_patch.stop)
        install_agy_orca_stub(self)
        write_repo_policy(self.config_dir, self.REPO)

    def _write_local_exec(self, *, host, lane: str = "agy-native", where: str = "cloud") -> None:
        doc = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        doc["remote_dispatch"] = {
            "script": str(FAKE_SCRIPT),
            "host": "host-peer",
            "worktree": str(self.repo_dir),
            "where": where,
            "wait_timeout_s": 60,
        }
        doc["remote_dispatch_by_lane"] = {
            lane: {
                "script": str(FAKE_SCRIPT),
                "host": host,
                "worktree": str(self.repo_dir),
                "where": where,
                "wait_timeout_s": 60,
            },
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(doc), encoding="utf-8")

    def _record(self, **overrides) -> exec_local.DispatchRecord:
        base = dict(
            node_id="n-seat-1",
            task_id="t-seat-1",
            attempt_id=1,
            lane="agy-native",
            agent="agy",
            model="gemini-2.5-pro",
            effort="high",
            account_handle="acct-a1",
            target_repo_key=self.REPO,
            base_sha=self.base_sha,
            owned_files=("src/app.py",),
            spec_text="Goal: bounded fixture task",
            node_type="implement",
            family="google",
            fence=1,
        )
        base.update(overrides)
        return exec_local.DispatchRecord(**base)

    def test_agy_cloud_failed_writer_confirmed_close_releases_seat_and_unconfirmed_holds(self) -> None:
        self._write_local_exec(host="host-peer", lane="agy-cloud", where="cloud")
        for label, unconfirmed in (("confirmed", False), ("unconfirmed", True)):
            with self.subTest(case=label):
                ledger = Ledger(str(self.root / f"state-agy-cloud-{label}"))
                log_file = self.root / f"agy-cloud-{label}.log"
                close_log = self.root / f"close-{label}.log"
                env = {
                    "FAKE_LOG": str(log_file),
                    "FAKE_BRANCH": f"workro/t-ac-{label}",
                    "FAKE_TERMINAL": f"term-ac-{label}",
                    "FAKE_ORCA_CLOSE_LOG": str(close_log),
                }
                with patch.dict(os.environ, env, clear=False):
                    ex = remote_dispatch.execute_remote(
                        self._record(node_id=f"n-ac-{label}", task_id=f"t-ac-{label}", lane="agy-cloud"),
                        placement="agy_cloud",
                        ledger=ledger,
                        handover={"node": f"n-ac-{label}", "data_level": "normal"},
                        config_dir=self.config_dir,
                        now=1700000000.0,
                    )
                self.assertEqual((ex.status, ex.submitted), ("submitted", True), ex)
                wait_env = {**env, "FAKE_WAIT_RC": "22"}
                if unconfirmed:
                    wait_env["FAKE_ORCA_STOP_UNCONFIRMED"] = "1"
                with patch.dict(os.environ, wait_env, clear=False):
                    cres = remote_dispatch.collect_remote(
                        ex, ledger=ledger, placement="agy_cloud", config_dir=self.config_dir, timeout_s=5.0, now=1700000020.0,
                    )
                self.assertEqual((cres.outcome, cres.exit_code), ("failed", 22))
                events = ledger.read_events()
                for ev in events:
                    self.assertEqual(validate_event(ev), ev)
                self.assertEqual(close_log.read_text(encoding="utf-8").split(), [f"term-ac-{label}"])
                submit = next(ev for ev in events if ev["type"] == "submit")
                receipt = next(ev for ev in events if ev["type"] == "receipt")
                after = events[events.index(submit) + 1 :]
                unsettled = host_reservations._extract_unsettled_ledger_attempts(events)
                if not unconfirmed:
                    self.assertEqual((receipt["state"], receipt["status"]), ("failed", "failed"))
                    self.assertTrue(any(ev["type"] == "worker_release" and ev["status"] == "stopped_and_released" for ev in after))
                    self.assertTrue(any(ev["type"] == "release" and ev["status"] == "attempt_failed" for ev in after))
                    self.assertEqual(unsettled, [])
                    self.assertFalse(scheduler.is_unconfirmed_writer_receipt(receipt, submit, following_events=after))
                else:
                    self.assertEqual((receipt["state"], receipt["status"]), ("writer_unconfirmed", "failed"))
                    self.assertFalse(any(ev["type"] == "worker_release" for ev in after))
                    self.assertEqual(len(unsettled), 1)
                    self.assertTrue(scheduler.is_unconfirmed_writer_receipt(receipt, submit, following_events=after))

    def test_agy_native_cloud_host_none_requires_local_orca_close_and_keeps_exit_20_seat(self) -> None:
        self.assertFalse(hasattr(remote_dispatch, "_agy_cloud_exit_confirmed"))
        self._write_local_exec(host=None, lane="agy-native", where="cloud")
        cases = (
            (
                "fatal_22_confirmed_close",
                22,
                "status=failed terminal={term} branch={branch} commit=-\n",
                "",
                exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"close": {"handle": "{term}", "ptyKilled": True}}}), ""),
                True,
                True,
                "failed",
            ),
            (
                "fatal_21_confirmed_stale_handle",
                21,
                "status=leave_for_human terminal={term} branch={branch} commit=-\n",
                "",
                exec_local.CommandResult(1, json.dumps({"ok": False, "error": {"code": "terminal_handle_stale"}}), ""),
                True,
                True,
                "failed",
            ),
            (
                "fatal_22_unconfirmed_despite_status_and_headless_stderr",
                22,
                "status=failed terminal={term} branch={branch} commit=-\n",
                "headless status=ERROR exit=1\n",
                exec_local.CommandResult(1, json.dumps({"ok": False, "error": {"code": "close_failed"}}), ""),
                True,
                False,
                "failed",
            ),
            (
                "fatal_1_unconfirmed_wrong_handle",
                1,
                "",
                "",
                exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"close": {"handle": "term-other", "ptyKilled": True}}}), ""),
                True,
                False,
                "failed",
            ),
            (
                "exit_20_leave_for_human_never_closes_or_releases",
                20,
                "status=leave_for_human terminal={term} branch={branch} commit=-\n",
                "",
                None,
                False,
                False,
                "needs_human",
            ),
            (
                "exit_24_retryable_never_closes_or_releases",
                24,
                "status=backpressure terminal={term} branch={branch} commit=-\n",
                "",
                None,
                False,
                False,
                "failed",
            ),
        )
        for label, rc, out_tpl, err, orca_reply, expect_orca_close, expect_settled, expect_outcome in cases:
            with self.subTest(case=label):
                ledger = Ledger(str(self.root / f"state-nat-{label}"))
                log_file = self.root / f"nat-{label}.log"
                term = f"term-nat-{label[:16].replace('_', '-')}"
                task_id = f"t-nat-{label.replace('_', '-')}"
                branch = f"workro/{task_id}"
                env = {
                    "FAKE_LOG": str(log_file),
                    "FAKE_BRANCH": branch,
                    "FAKE_TERMINAL": term,
                }
                with patch.dict(os.environ, env, clear=False):
                    ex = remote_dispatch.execute_remote(
                        self._record(node_id=f"n-nat-{label}", task_id=task_id),
                        placement="agy_native_cloud",
                        ledger=ledger,
                        handover={"node": f"n-nat-{label}", "data_level": "normal"},
                        config_dir=self.config_dir,
                        now=1700000000.0,
                    )
                self.assertEqual((ex.status, ex.submitted), ("submitted", True), ex)

                seen_argv: list[list[str]] = []

                def wait_runner(argv, **kwargs):
                    seen_argv.append(list(argv))
                    if argv and argv[0] == "orca":
                        if orca_reply is None:
                            raise AssertionError(f"orca close must not run for {label}: {argv}")
                        return exec_local.CommandResult(
                            orca_reply.returncode,
                            orca_reply.stdout.replace("{term}", term),
                            orca_reply.stderr,
                        )
                    return exec_local.CommandResult(
                        rc,
                        out_tpl.format(term=term, branch=branch),
                        err,
                    )

                cres = remote_dispatch.collect_remote(
                    ex, ledger=ledger, placement="agy_native_cloud", config_dir=self.config_dir,
                    runner=wait_runner, timeout_s=5.0, now=1700000030.0,
                )
                self.assertEqual((cres.outcome, cres.exit_code), (expect_outcome, rc))
                orca_calls = [cmd for cmd in seen_argv if cmd and cmd[0] == "orca"]
                if expect_orca_close:
                    self.assertEqual(
                        orca_calls,
                        [["orca", "terminal", "close", "--terminal", term, "--tab", "--json"]],
                    )
                else:
                    self.assertEqual(orca_calls, [])
                events = ledger.read_events()
                for ev in events:
                    self.assertEqual(validate_event(ev), ev)
                submit = next(ev for ev in events if ev["type"] == "submit")
                receipt = next(ev for ev in events if ev["type"] == "receipt")
                after = events[events.index(submit) + 1 :]
                unsettled = host_reservations._extract_unsettled_ledger_attempts(events)
                if expect_settled:
                    self.assertEqual((receipt["state"], receipt["status"]), ("failed", "failed"))
                    self.assertTrue(any(ev["type"] == "worker_release" and ev["status"] == "stopped_and_released" for ev in after))
                    self.assertTrue(any(ev["type"] == "release" and ev["status"] == "attempt_failed" for ev in after))
                    self.assertEqual(unsettled, [])
                    self.assertFalse(scheduler.is_unconfirmed_writer_receipt(receipt, submit, following_events=after))
                elif rc == 24:
                    self.assertEqual((receipt["state"], receipt["status"]), ("retryable_failed", "backpressure"))
                    self.assertFalse(any(ev["type"] in ("worker_release", "release") for ev in after))
                    self.assertEqual(len(unsettled), 1)
                else:
                    self.assertEqual((receipt["state"], receipt["status"]), ("writer_unconfirmed", expect_outcome))
                    self.assertFalse(any(ev["type"] in ("worker_release", "release") for ev in after))
                    self.assertEqual(len(unsettled), 1)
                    self.assertTrue(scheduler.is_unconfirmed_writer_receipt(receipt, submit, following_events=after))

    def test_agy_native_cloud_host_none_stall_closes_local_orca_and_releases_only_when_confirmed(self) -> None:
        self._write_local_exec(host=None, lane="agy-native", where="cloud")
        for label, confirmed in (("confirmed", True), ("unconfirmed", False)):
            with self.subTest(case=label):
                ledger = Ledger(str(self.root / f"state-nat-stall-{label}"))
                term = f"term-nat-stall-{label}"
                branch = f"workro/t-stall-{label}"
                ex = exec_local.ExecutionResult(
                    status="submitted", submitted=True, retryable=False, slot_kept=True,
                    dispatch_id=term, lane="agy-native", node_id=f"n-stall-{label}", task_id=f"t-stall-{label}",
                    attempt_id=1, node_type="implement", agent="agy", model="gemini-2.5-pro", effort="high",
                    account_handle="acct-a1", family="google", target_repo_key=self.REPO,
                    base_sha=self.base_sha, branch=branch, fence=1,
                )
                ledger.append(remote_dispatch._event(
                    ex, "agy_native_cloud", 1700000000.0, "submit",
                    state="submitted", status="submitted", sample_ref=term, branch=branch,
                    reason=remote_dispatch.HOST_BINDING_NONE,
                ))
                seen_argv: list[list[str]] = []

                def orca_runner(argv, **kwargs):
                    seen_argv.append(list(argv))
                    if confirmed:
                        return exec_local.CommandResult(
                            0, json.dumps({"ok": True, "result": {"close": {"handle": term, "ptyKilled": True}}}), "",
                        )
                    return exec_local.CommandResult(
                        1, json.dumps({"ok": False, "error": {"code": "close_failed"}}), "",
                    )

                with ledger.exclusive_lock():
                    cres = remote_dispatch._record_remote_stall(
                        ex, ledger, None, term, ex.task_id, branch,
                        eff_placement="agy_native_cloud", rec_ts=1700000100.0, timeout=5.0,
                        runner=orca_runner, rules_digest=None, load_delta=None,
                    )
                self.assertEqual(
                    seen_argv,
                    [["orca", "terminal", "close", "--terminal", term, "--tab", "--json"]],
                )
                events = ledger.read_events()
                for ev in events:
                    self.assertEqual(validate_event(ev), ev)
                unsettled = host_reservations._extract_unsettled_ledger_attempts(events)
                if confirmed:
                    self.assertEqual((cres.outcome, cres.reason), ("failed", remote_dispatch.REMOTE_STALL_REASON))
                    self.assertTrue(any(ev["type"] == "worker_release" and ev["status"] == "stopped_and_released" for ev in events))
                    self.assertTrue(any(ev["type"] == "release" and ev["status"] == "attempt_failed" for ev in events))
                    self.assertEqual(unsettled, [])
                else:
                    self.assertEqual((cres.outcome, cres.reason), ("failed", f"{remote_dispatch.REMOTE_STALL_REASON}:stop_unconfirmed"))
                    self.assertFalse(any(ev["type"] in ("worker_release", "release") for ev in events))
                    self.assertEqual(len(unsettled), 1)


class RemoteADeadReleasedUnverifiableAndSshHardeningTests(CliFlowMixin, unittest.TestCase):
    def test_liveness_allows_death_unverifiable_only_when_terminal_released_or_closed(self) -> None:
        for tstate in ("released", "closed", "RELEASED", "Closed"):
            with self.subTest(terminalState=tstate):
                self.assertTrue(orca_remote._liveness_allows_death({"liveness": "unverifiable", "terminalState": tstate}))
                self.assertTrue(orca_remote._liveness_allows_death({
                    "worker": {"liveness": "unverifiable", "terminalState": tstate},
                }))
                self.assertTrue(orca_remote._liveness_allows_death({
                    "liveness": "unverifiable",
                    "projection": {"resource": {"terminalState": tstate}},
                }))
        # Fail closed when terminalState is absent, active, or conflicting, or when liveness is live/alive.
        for bad in (
            {"liveness": "unverifiable"},
            {"liveness": "unverifiable", "terminalState": "active"},
            {"liveness": "unverifiable", "terminalState": "reclaimable"},
            {"liveness": "unverifiable", "terminalState": "released", "worker": {"terminalState": "active"}},
            {"liveness": "alive", "terminalState": "released"},
            {"liveness": "live", "terminalState": "closed"},
            {"liveness": "unverifiable", "worker": {"liveness": "exited"}, "terminalState": "released"},
        ):
            with self.subTest(bad=bad):
                self.assertFalse(orca_remote._liveness_allows_death(bad))

        # US spelling "canceled" + waitingOnHuman "unknown" with settled terminalState settles as failed.
        parsed_canceled = orca_remote.parse_worker_show_response(
            json.dumps({
                "ok": True,
                "result": {
                    "dispatchId": "ctx_can01",
                    "state": "canceled",
                    "liveness": "unverifiable",
                    "terminalState": "released",
                    "waitingOnHuman": "unknown",
                },
            }),
            expected_dispatch_id="ctx_can01",
        )
        self.assertEqual((parsed_canceled.status, parsed_canceled.raw_state, parsed_canceled.liveness_allows_death), ("failed", "canceled", True))

    def test_remote_a_collect_settles_dead_released_unverifiable_worker(self) -> None:
        bare = self.root / "origin-ra.git"
        subprocess.run(["git", "clone", "--bare", "-q", str(self.repo_dir), str(bare)], check=True)
        write_repo_policy(self.config_dir, self.REPO)
        local_exec = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        local_exec["repo_push_urls"] = {self.REPO: bare.as_uri()}
        local_exec["orca"] = {
            "enabled": True,
            "command": "orca",
            "environment": "remote-a-env",
            "repo_selector": f"id:{self.REPO_PROJECT_ID}",
            "agents": ["codex", "grok"],
            "worker_identity": {"name": remote_dispatch.CODEX_CLOUD_DEFAULT_IDENTITY_NAME, "email": remote_dispatch.CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL},
            "poll_interval_s": 5.0,
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")

        for tstate in ("released", "closed"):
            with self.subTest(terminalState=tstate):
                ledger = Ledger(str(self.root / f"state-ra-dead-{tstate}"))
                rec = exec_local.DispatchRecord(
                    node_id=f"n-ra-{tstate}", task_id=f"t-ra-{tstate}", attempt_id=1, lane="codex-remote",
                    agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
                    target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
                    spec_text="Goal: fixture", node_type="implement", family="openai", fence=1,
                )
                did = f"ctx_dead{tstate[:3]}"
                sub = submit_ok(rec, ledger, self.config_dir, did)
                self.assertEqual(sub.status, "submitted", sub)
                clock = [0.0]
                verbs = []

                def runner(argv, **kwargs):
                    verbs.append(argv[2])
                    if argv[2] == "worker-show":
                        return exec_local.CommandResult(
                            0,
                            json.dumps({
                                "ok": True,
                                "result": {
                                    "dispatchId": did,
                                    "state": "stopped",
                                    "stage": "process_stopped",
                                    "liveness": "unverifiable",
                                    "terminalState": tstate,
                                    "waitingOnHuman": "unknown",
                                },
                            }),
                            "",
                        )
                    if argv[2] == "worker-release":
                        return exec_local.CommandResult(0, "", "")
                    raise AssertionError(f"unexpected argv: {argv}")

                cres = remote_dispatch.collect_remote(
                    sub, ledger=ledger, placement="remote-a", config_dir=self.config_dir,
                    runner=runner, git_runner=exec_local.default_runner, now=1700000050.0,
                    timeout_s=5400.0,
                    sleep=lambda s: clock.__setitem__(0, clock[0] + s),
                    monotonic=lambda: clock[0],
                )
                self.assertEqual((cres.outcome, cres.reason, cres.exit_code), ("failed", "orca_worker_stopped", 1))
                self.assertLess(clock[0], 30.0, "must settle quickly without waiting out 5400s timeout")
                self.assertEqual(verbs, ["worker-show", "worker-show", "worker-release"])
                events = ledger.read_events()
                self.assertFalse(any(ev["type"] == "unknown_submitted" for ev in events))
                self.assertEqual(host_reservations._extract_unsettled_ledger_attempts(events), [])

    def test_accept_policy_does_not_treat_running_unverifiable_released_as_dead(self) -> None:
        polls = [0]
        clock = [0.0]

        def run_ok(cmd, _env, _step, _cmd_str, timeout=None):
            if "worker-show" in cmd:
                polls[0] += 1
                if polls[0] <= 2:
                    return json.dumps({
                        "ok": True,
                        "result": {
                            "dispatchId": "ctx_runuv1",
                            "state": "running",
                            "liveness": "unverifiable",
                            "terminalState": "released",
                        },
                    })
                return json.dumps({
                    "ok": True,
                    "result": {
                        "dispatchId": "ctx_runuv1",
                        "state": "succeeded",
                        "liveness": "exited",
                        "terminalState": "released",
                    },
                })
            if "inbox" in cmd:
                return json.dumps({
                    "ok": True,
                    "result": {
                        "messages": [{
                            "type": "worker_done",
                            "dispatchId": "ctx_runuv1",
                            "payload": {"status": "done", "dispatchId": "ctx_runuv1"},
                        }],
                    },
                })
            raise AssertionError(f"unexpected cmd: {cmd}")

        rfile = self.root / "report.json"
        res = accept_policy.collect_local_review_aware(
            "orca", "ctx_runuv1", rfile, 1.0, 30.0, {}, None,
            run_ok=run_ok,
            fail=lambda msg, _hint=None: (_ for _ in ()).throw(AssertionError(msg)),
            review_time_left=lambda: None,
            clock=lambda: clock[0],
            sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        )
        self.assertIsNone(res)
        self.assertEqual(polls[0], 3, "running + unverifiable + released must keep polling until terminal state")

    def test_build_remote_account_select_argv_hardens_ssh_with_n_and_double_dash(self) -> None:
        cfg, err = orca_remote.parse_orca_remote_config({
            "enabled": True,
            "command": "orca",
            "environment": "remote-a-env",
            "repo_selector": f"id:{self.REPO_PROJECT_ID}",
            "agents": ["codex"],
            "worker_identity": {"name": remote_dispatch.CODEX_CLOUD_DEFAULT_IDENTITY_NAME, "email": remote_dispatch.CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL},
            "oauth_remote_accounts": {"acct-aaa111": "remote-acct-1"},
            "oauth_select_ssh_host": "remote-host-1",
        })
        self.assertIsNone(err)
        assert cfg is not None
        argv = orca_remote.build_remote_account_select_argv(cfg, "remote-acct-1")
        self.assertEqual(
            argv,
            [
                "ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", "remote-host-1",
                "orca", "account", "select", "--agent", "codex", "--account", "remote-acct-1", "--json",
            ],
        )


class VmFreeCollectRoutingTests(CliFlowMixin, unittest.TestCase):
    def test_classify_collect_backend_never_routes_vm_free_or_vm_pro_to_agy(self) -> None:
        for placement in ("vm_free", "vm_pro"):
            ex = exec_local.ExecutionResult(
                status="submitted", submitted=True, retryable=False, slot_kept=True,
                dispatch_id="vm_task_001", lane="instabox-vm", node_id="n-vm-1", task_id="t-vm-1",
                attempt_id=1, node_type="implement", agent="vm", model="deepseek-chat", effort="high",
                account_handle="instabox", family="deepseek", target_repo_key=self.REPO,
                base_sha=self.base_sha, branch="workro/t-vm-1", fence=1,
            )
            self.assertEqual(remote_dispatch._classify_collect_backend(ex, placement, None), ("vm_free", None))
            sub_vm = {"placement": placement, "agent": "vm", "reason": f"vm_writer:{placement}"}
            self.assertEqual(remote_dispatch._classify_collect_backend(ex, placement, sub_vm), ("vm_free", None))
            sub_no_reason = {"placement": placement, "agent": "vm"}
            self.assertEqual(remote_dispatch._classify_collect_backend(ex, placement, sub_no_reason), ("vm_free", None))
            sub_bad_agy = {"placement": placement, "agent": "vm", "reason": remote_dispatch.HOST_BINDING_NONE}
            self.assertEqual(
                remote_dispatch._classify_collect_backend(ex, placement, sub_bad_agy),
                ("refuse", "remote_backend_mismatch"),
            )

    def test_collect_remote_on_crashed_vm_free_refuses_without_invoking_agy(self) -> None:
        ledger = Ledger(str(self.root / "state-vm-crash"))
        sub_ev = {
            "type": "submit", "node": "n-vm-crash", "graph": "t-vm-crash", "feature": "t-vm-crash",
            "node_type": "implement", "placement": "vm_free", "lane": "instabox-vm", "agent": "vm",
            "model": "deepseek-chat", "effort": "high", "account": "instabox", "family": "deepseek",
            "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha,
            "branch": "workro/t-vm-crash", "sample_ref": "vm_task_crash_1",
            "state": "submitted", "status": "submitted", "reason": "vm_writer:vm_free", "timestamp": 1700000000.0,
        }
        ledger.append(sub_ev)
        before_bytes = (Path(ledger.state_dir) / "ledger.jsonl").read_bytes()
        ex = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True,
            dispatch_id="vm_task_crash_1", lane="instabox-vm", node_id="n-vm-crash", task_id="t-vm-crash",
            attempt_id=1, node_type="implement", agent="vm", model="deepseek-chat", effort="high",
            account_handle="instabox", family="deepseek", target_repo_key=self.REPO,
            base_sha=self.base_sha, branch="workro/t-vm-crash", fence=1,
        )
        forbid_runner = Mock(side_effect=AssertionError("crashed vm_free collect must never invoke agy or subprocesses"))
        cres = remote_dispatch.collect_remote(
            ex, ledger=ledger, placement="vm_free", config_dir=self.config_dir,
            runner=forbid_runner, git_runner=forbid_runner, now=1700000010.0,
        )
        forbid_runner.assert_not_called()
        self.assertEqual((cres.outcome, cres.reason), ("refused", "vm_free_collect_unsupported"))
        self.assertEqual((Path(ledger.state_dir) / "ledger.jsonl").read_bytes(), before_bytes)


class PolicyIdentityGitHardeningAndCleanupTests(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        install_agy_orca_stub(self)

    def test_repo_policy_snapshot_and_recheck_are_case_insensitive(self) -> None:
        _write_policy_with_denied(self.config_dir, "Example/Synth-Repo", local_only=False)
        allows, snap = remote_dispatch._repo_policy_snapshot("example/synth-repo", config_dir=self.config_dir)
        self.assertTrue(allows)
        self.assertIsNotNone(snap)
        rec = exec_local.DispatchRecord(
            node_id="n-ci", task_id="t-ci", attempt_id=1, lane="codex-remote", agent="codex",
            model="gpt-5.4", effort="high", account_handle="acct-a1", target_repo_key="example/synth-repo",
            base_sha=self.base_sha, owned_files=("src/app.py",), spec_text="Goal: test",
            node_type="implement", family="openai", fence=1,
        )
        ledger = Ledger(str(self.root / "state-ci"))
        self.assertIsNone(
            remote_dispatch._recheck_remote_egress_policy(
                rec, handover={"node": "n-ci", "data_level": "normal"}, node=None,
                ledger=ledger, config_dir=self.config_dir, repo_policy_snap=snap, placement="remote-a",
            )
        )

    def test_denied_placements_and_missing_policy_enforced_across_remote_a_vm_free_and_agy_native_cloud(self) -> None:
        local_exec = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        local_exec["remote_dispatch"] = {
            "script": str(FAKE_SCRIPT), "host": None, "worktree": str(self.repo_dir),
            "where": "cloud", "wait_timeout_s": 60,
        }
        local_exec["remote_dispatch_by_lane"] = {
            "agy-native": {
                "script": str(FAKE_SCRIPT), "host": None, "worktree": str(self.repo_dir),
                "where": "cloud", "wait_timeout_s": 60,
            },
        }
        local_exec["orca"] = {
            "enabled": True, "command": "orca", "environment": "remote-a-env",
            "repo_selector": f"id:{self.REPO_PROJECT_ID}", "agents": ["codex"],
            "worker_identity": {"name": remote_dispatch.CODEX_CLOUD_DEFAULT_IDENTITY_NAME, "email": remote_dispatch.CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL},
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")

        cases = (
            ("remote-a", "codex-remote", "codex", "gpt-5.4", "openai"),
            ("vm_free", "instabox-vm", "codex", "gpt-5.4", "openai"),
            ("agy_native_cloud", "agy-native", "agy", "gemini-2.5-pro", "google"),
        )
        for placement, lane, agent, model, family in cases:
            with self.subTest(case="denied", placement=placement):
                _write_policy_with_denied(self.config_dir, self.REPO, denied_placements=(placement,))
                ledger = Ledger(str(self.root / f"state-denied-{placement}"))
                rec = exec_local.DispatchRecord(
                    node_id=f"n-den-{placement}", task_id=f"t-den-{placement}", attempt_id=1, lane=lane,
                    agent=agent, model=model, effort="high", account_handle="acct-a1",
                    target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
                    spec_text="Goal: fixture", node_type="implement", family=family, fence=1,
                )
                forbid = Mock(side_effect=AssertionError("subprocess must not run on denied placement"))
                res = remote_dispatch.execute_remote(
                    rec, placement=placement, ledger=ledger,
                    handover={"node": rec.node_id, "data_level": "normal", "verify_commands": ["python3 -m unittest"]},
                    config_dir=self.config_dir, runner=forbid, git_runner=forbid, now=1700000000.0,
                )
                forbid.assert_not_called()
                self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, policy.PLACEMENT_DENIED_BY_POLICY_REASON))
                self.assertEqual(ledger.read_events(), [])

            with self.subTest(case="missing_policy", placement=placement):
                rp = self.config_dir / "repo-policy.json"
                if rp.exists():
                    rp.unlink()
                ledger = Ledger(str(self.root / f"state-miss-{placement}"))
                rec = exec_local.DispatchRecord(
                    node_id=f"n-miss-{placement}", task_id=f"t-miss-{placement}", attempt_id=1, lane=lane,
                    agent=agent, model=model, effort="high", account_handle="acct-a1",
                    target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
                    spec_text="Goal: fixture", node_type="implement", family=family, fence=1,
                )
                forbid = Mock(side_effect=AssertionError("subprocess must not run when repo-policy is missing"))
                res = remote_dispatch.execute_remote(
                    rec, placement=placement, ledger=ledger,
                    handover={"node": rec.node_id, "data_level": "normal", "verify_commands": ["python3 -m unittest"]},
                    config_dir=self.config_dir, runner=forbid, git_runner=forbid, now=1700000000.0,
                )
                forbid.assert_not_called()
                self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "repo_policy_local_only"))
                self.assertEqual(ledger.read_events(), [])

    def test_agy_native_cloud_implement_spec_enforces_neutral_identity_and_coauthored_ban(self) -> None:
        write_repo_policy(self.config_dir, self.REPO)
        bare_origin, remote_parent = self.root / "origin-id.git", self.root / "parent-id"
        subprocess.run(["git", "clone", "--bare", "-q", str(self.repo_dir), str(bare_origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(bare_origin), str(remote_parent)], check=True)
        local_exec = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        local_exec["remote_dispatch_by_lane"] = {
            "agy-native": {
                "script": str(FAKE_SCRIPT), "host": None, "worktree": str(remote_parent),
                "where": "cloud", "wait_timeout_s": 60,
            },
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")
        ledger = Ledger(str(self.root / "state-nat-id"))
        rec = exec_local.DispatchRecord(
            node_id="n-nat-id", task_id="t-nat-id", attempt_id=1, lane="agy-native", agent="agy",
            model="gemini-2.5-pro", effort="high", account_handle="acct-a1", target_repo_key=self.REPO,
            base_sha=self.base_sha, owned_files=("src/app.py",), spec_text="Goal: native cloud identity",
            node_type="implement", family="google", fence=1,
        )
        log_file = self.root / "nat-id.log"
        with patch.dict(os.environ, {"FAKE_LOG": str(log_file), "FAKE_BRANCH": "workro/t-nat-id", "FAKE_TERMINAL": "term-nat-id"}, clear=False):
            ex = remote_dispatch.execute_remote(
                rec, placement="agy_native_cloud", ledger=ledger,
                handover={"node": "n-nat-id", "data_level": "normal"},
                config_dir=self.config_dir, now=1700000000.0,
            )
        self.assertEqual((ex.status, ex.submitted), ("submitted", True), ex)
        spec_text = Path(ex.spec_file).read_text(encoding="utf-8")
        expected_id = f"{remote_dispatch.CODEX_CLOUD_DEFAULT_IDENTITY_NAME} <{remote_dispatch.CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL}>"
        self.assertIn(expected_id, spec_text)
        self.assertIn("Co-authored-by:", spec_text)
        self.assertIn("workro/t-nat-id", spec_text)

    def test_print_cloud_ask_hardens_git_init_and_fetch_flags(self) -> None:
        ledger = Ledger(str(self.root / "state-ask-harden"))
        seen: list[list[str]] = []

        def fake_subproc_run(argv, **kwargs):
            seen.append(list(argv))
            if "cat-file" in argv:
                return subprocess.CompletedProcess(argv, 0, b"synthetic ask line\n", b"")
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        with patch.object(remote_dispatch.subprocess, "run", side_effect=fake_subproc_run):
            remote_dispatch.print_cloud_ask(
                ledger.state_dir,
                "n-ask",
                "git",
                "https://github.com/example/synth-repo.git",
                None,
                {},
                str(self.repo_dir),
                lambda _evs, _nid: ({"branch": "workro/t-ask"}, {}, False),
                lambda _url, _cred, env, _tmp, _roots: ([], env, None),
            )
        self.assertGreaterEqual(len(seen), 2)
        init_argv = next(cmd for cmd in seen if "init" in cmd)
        fetch_argv = next(cmd for cmd in seen if "fetch" in cmd)
        self.assertIn(f"core.hooksPath={os.devnull}", init_argv)
        self.assertIn(f"core.hooksPath={os.devnull}", fetch_argv)
        self.assertIn("transfer.fsckObjects=true", fetch_argv)
        self.assertIn("protocol.ext.allow=never", fetch_argv)

    def test_verify_codex_cloud_commit_identity_fails_closed_on_credential_host_mismatch(self) -> None:
        local_exec = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        local_exec["repo_push_urls"] = {self.REPO: "https://github.com/example/synth-repo.git"}
        local_exec["push_credential"] = {
            "host": "other-git-host.invalid",
            "helper": "!/usr/bin/true",
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")
        git_calls = []

        def forbid_git(argv, **kwargs):
            git_calls.append(list(argv))
            raise AssertionError(f"git must not run when push_credential host mismatches push_url: {argv}")

        err = remote_dispatch._verify_codex_cloud_commit_identity(
            self.REPO,
            "workro/t-cc-id",
            self.base_sha,
            "a" * 40,
            expected_name=remote_dispatch.CODEX_CLOUD_DEFAULT_IDENTITY_NAME,
            expected_email=remote_dispatch.CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL,
            config_dir=self.config_dir,
            git_runner=forbid_git,
        )
        self.assertEqual(err, "codex_cloud_identity_check_failed")
        self.assertEqual(git_calls, [])

    def test_dead_constant_codex_cloud_lane_removed(self) -> None:
        self.assertFalse(hasattr(remote_dispatch, "CODEX_CLOUD_LANE"))


if __name__ == "__main__":
    unittest.main()
