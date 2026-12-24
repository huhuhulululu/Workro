"""Process-level acceptance tests for the local dispatch slot owner."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, redirect_stderr
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile
from threading import Lock
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin, write_synthetic_repo_policy
from tests._helpers_cli_run import git_identity_env, policy_docs
from workro import accept, accept_policy, cli, cursor_cloud, exec_local, ledger, orca_probe, remote_dispatch, slot_hold, slots

ROOT = Path(__file__).resolve().parents[1]
NODE = "fixture-impl"
SLOT_ENV = "WORKRO_DRIVER_SLOT"
LOCAL_A = "local_orca_worker"
LOCAL_B = "local_alternate"
REMOTE = "cloud_alternate"


def _fixture(root: Path) -> CliFlowMixin:
    fixture = CliFlowMixin()
    fixture.root = root
    fixture.config_dir = root / "config"
    fixture.state = str(root / "state")
    fixture.repo_dir = root / "repo"
    fixture.spec_file = root / "task.txt"
    return fixture


def _write_observation(root: Path, stage: str, **extra) -> None:
    snap = slots.snapshot(config_dir=root / "config")
    target = root / stage
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps({"keys": sorted(snap.keys), "total": snap.total, **extra}))
    temp.replace(target)


def _wait_for_file(path: Path) -> None:
    deadline = time.monotonic() + 20
    while not path.is_file():
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for fixture stage {path.name}")
        time.sleep(0.01)


def _workro_main() -> int:
    """Run the actual CLI with synthetic readings, launch responses, and faults."""
    root = Path(os.environ["SLOT_FIXTURE_ROOT"])
    fixture = _fixture(root)
    mode = os.environ["SLOT_FIXTURE_MODE"]
    args = sys.argv[1:]
    node = args[3] if len(args) > 3 else None
    if args[2] == "route":
        with (root / "route-count").open("a", encoding="utf-8") as count:
            count.write(node + "\n")
        _write_observation(root, f"before-route-{node}")
    if args[2] == "dispatch":
        with (root / "dispatch-count").open("a", encoding="utf-8") as count:
            count.write(node + "\n")
        _write_observation(root, "before-dispatch")
        history = ledger.Ledger(fixture.state)
        route = next(ev for ev in reversed(history.read_events()) if ev["type"] == "route" and ev["node"] == node)
        _write_observation(root, f"dispatch-{node}-{route['lane']}")
        if mode == "dispatch-result":
            print((root / "dispatch-result.json").read_text())
            return 1
        if mode == "invalid-spec" or (mode == "batch-fail" and node == "fixture-1-impl"):
            args[args.index("--spec-file") + 1] = str(root / "missing-spec")
        if mode in ("reroute", "missing-inbox") and route["lane"] == LOCAL_A:
            # A concurrent pre-submit failure can disqualify the recorded lane before dispatch checks it.
            history.append({
                "type": "dispatch_failed", "node": node, "lane": LOCAL_A,
                "attempt": route["attempt"], "fence": route["fence"],
                "timestamp": route["timestamp"], "status": "pre_submit_failure", "reason": "fixture_lane_failed",
            })
    fake_runner, _ = fixture.make_runner()

    def runner(argv, *, cwd=None, env=None, timeout=None):
        if argv[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in argv:
            _write_observation(root, "at-launch")
            if mode == "pre-submit":
                raise FileNotFoundError(errno.ENOENT, "fixture launch unavailable")
            if mode in ("timeout-with-id", "timeout-without-id", "batch-fail"):
                output = orca_probe.format_receipt_line(fixture.DISPATCH_ID) if mode == "timeout-with-id" else None
                raise subprocess.TimeoutExpired(argv, timeout, output=output)
            if mode == "kill":
                _wait_for_file(root / "exit-launch")
        return fake_runner(argv, cwd=cwd, env=env, timeout=timeout)

    def remote_launch(*args, **kwargs):
        _write_observation(root, "remote-launch")
        return exec_local.ExecutionResult(status="failed", submitted=True, retryable=False, slot_kept=False,
                                          reason="fixture_remote_finished")

    try:
        with ExitStack() as patches:
            snapshot = fixture.fresh_snapshot()
            if mode in ("external-saturated", "kill-after-backpressure"):
                snapshot["local"]["external_procs"] = 12
            patches.enter_context(patch.object(cli.readings, "snapshot", return_value=snapshot))
            patches.enter_context(patch.object(exec_local, "default_runner", side_effect=runner))
            if mode == "rejected":
                patches.enter_context(patch.object(exec_local, "_check_ledger_dispatch_allowed", return_value="ledger_unreadable"))
            if mode in ("reroute", "capacity-reroute"):
                patches.enter_context(patch.object(remote_dispatch, "execute_remote", side_effect=remote_launch))
            rc = cli.main(args, runner=runner)
            if mode == "missing-plane-caps" and args[2] == "route" and rc == 0:
                path = fixture.config_dir / "limits.json"
                limits = json.loads(path.read_text())
                del limits["plane_caps"]
                path.write_text(json.dumps(limits))
            return rc
    finally:
        if mode == "kill" and args[2] == "dispatch":
            (root / "dispatch-exited").touch()


def _orca_main() -> None:
    """Supply deterministic worker-show and worker_done responses to the driver."""
    root = Path(os.environ["SLOT_FIXTURE_ROOT"])
    fixture = _fixture(root)
    mode = os.environ["SLOT_FIXTURE_MODE"]
    command = sys.argv[2]
    if command == "worker-show":
        index = len(list(root.glob("poll-*"))) + 1
        finished = (root / "finish-worker").is_file()
        _write_observation(root, f"poll-{index}", finished=finished)
        print(json.dumps({"ok": True, "result": {"state": "failed" if finished else "running"}}))
    elif command == "inbox":
        payload = {"taskId": "fixture-task", "dispatchId": fixture.DISPATCH_ID, "outcome": "failed"}
        result = {"messages": [{"type": "worker_done", "payload": payload}]}
        if mode == "missing-inbox":
            result = {"messages": [], "truncated": True}
        print(json.dumps({"ok": True, "result": result}))
    else:
        raise AssertionError(f"unexpected Orca command {command}")


def _driver_main() -> None:
    """Run the driver with fixture preflight and observe its ordinary error exit path."""
    root = Path(os.environ["SLOT_FIXTURE_ROOT"])
    fixture = _fixture(root)
    mode = os.environ["SLOT_FIXTURE_MODE"]
    namespace = runpy.run_path(sys.argv.pop(1))["main"].__globals__
    fail = namespace["fail"]
    take = slots.take

    def observe_refusal(*args, **kwargs):
        try:
            return take(*args, **kwargs)
        except slots.SlotRefused:
            (root / "take-refused").touch()
            raise

    def observed_fail(*args, **kwargs):
        if mode == "batch-fail" and "invalid_spec_file" in args[0]:
            _write_observation(root, "batch-refusal")
        _write_observation(root, "driver-exit")
        fail(*args, **kwargs)

    def preflight(*args, **kwargs):
        if mode == "batch-fail" and kwargs["owned_files"] == ["src/other.py"]:
            _wait_for_file(root / "batch-refusal")
        return "orca", "git", str(fixture.repo_dir), "", ["true"], None, None

    namespace["fail"] = observed_fail
    namespace["preflight"] = preflight
    driver_now = [0.0]
    if mode in ("external-saturated", "kill-after-backpressure", "ledger-saturated"):
        namespace["time"] = SimpleNamespace(
            monotonic=lambda: driver_now[0],
            sleep=lambda seconds: driver_now.__setitem__(0, driver_now[0] + seconds),
        )
    with ExitStack() as patches:
        patches.enter_context(patch.object(slots, "take", side_effect=observe_refusal))
        if mode in ("external-saturated", "kill-after-backpressure", "ledger-saturated"):
            patches.enter_context(patch.object(accept_policy.time, "monotonic", lambda: driver_now[0]))
            patches.enter_context(patch.object(accept_policy.time, "sleep", lambda seconds: driver_now.__setitem__(0, driver_now[0] + seconds)))
        if mode == "kill-after-backpressure":
            driver_sh = namespace["sh"]

            def kill_after_receipt(cmd, env, *args, **kwargs):
                result = driver_sh(cmd, env, *args, **kwargs)
                if len(cmd) > 3 and cmd[3] == "dispatch" and accept.parse_driver_response(result.stdout).get("status") == "backpressure":
                    os.kill(os.getpid(), signal.SIGKILL)
                return result

            namespace["sh"] = kill_after_receipt
        if mode == "take-io":
            take_for_dispatch = slot_hold._DriverSlots._take_for_dispatch
            failures = iter((("exclusive_lock", OSError("fixture lock failure")),
                             ("read_events", ledger.LedgerError("fixture read failure"))))

            def interpose_take(holds, *args):
                failure = next(failures, None)
                if failure is None:
                    return take_for_dispatch(holds, *args)
                method, error = failure
                (root / method).touch()
                with patch.object(holds.history, method, side_effect=error):
                    return take_for_dispatch(holds, *args)

            patches.enter_context(patch.object(slot_hold._DriverSlots, "_take_for_dispatch", interpose_take))
        if mode == "pool-backpressure":
            sh = namespace["sh"]
            read_events = ledger.Ledger.read_events
            fail_next_read = False

            def dispatch_then_fail_read(cmd, env, *args, **kwargs):
                nonlocal fail_next_read
                result = sh(cmd, env, *args, **kwargs)
                if cmd[0] == str(root / "bin" / "workro") and cmd[3] == "dispatch":
                    fail_next_read = accept.is_pool_cap_backpressure(json.loads(result.stdout))
                return result

            def read_with_fault(history):
                nonlocal fail_next_read
                if fail_next_read:
                    fail_next_read = False
                    raise ledger.LedgerError("fixture settlement read failure")
                return read_events(history)

            patches.enter_context(patch.object(ledger.Ledger, "read_events", read_with_fault))
            namespace["sh"] = dispatch_then_fail_read
        namespace["main"]()


class SlotHoldTests(TestCase):
    def test_unsubmitted_backpressure_requires_absent_submit_evidence(self):
        receipt = {"type": "receipt", "node": NODE, "attempt": 1, "fence": 1,
                   "state": "before_submit_point", "status": "backpressure",
                   "reason": "external_procs_saturated"}
        self.assertTrue(accept_policy.is_unsubmitted_backpressure([receipt], receipt, node=NODE, attempt=1, fence=1))
        for event in (
            {"type": "submit", "node": NODE, "attempt": 1, "fence": 1},
            {"type": "unknown_submitted", "node": NODE, "attempt": 1, "fence": 1},
            {"type": "dispatch_unknown", "node": NODE, "attempt": 1, "fence": 1},
            {"type": "receipt", "node": NODE, "attempt": 1, "fence": 1, "sample_ref": "dispatch-x"},
            {"type": "claim", "node": NODE, "attempt": 1, "fence": 1, "state": "write_ahead", "status": "write_ahead"},
        ):
            with self.subTest(event=event["type"]):
                self.assertFalse(accept_policy.is_unsubmitted_backpressure(
                    [receipt, event], receipt, node=NODE, attempt=1, fence=1))

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.fixture = _fixture(self.root)
        self.fixture.config_dir.mkdir()
        self.fixture.repo_dir.mkdir()
        self.base = self.fixture.init_synthetic_repo(self.fixture.repo_dir)
        self.fixture.write_operator_configs()
        write_synthetic_repo_policy(self.fixture.config_dir, self.fixture.REPO)
        self.fixture.spec_file.write_text("Update src/app.py.\n")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.driver = self.bin / "workro-run"
        shutil.copy2(ROOT / "bin" / "workro-run", self.driver)
        (self.root / "src").symlink_to(ROOT / "src", target_is_directory=True)
        for name, entry in (("workro", "_workro_main"), ("orca", "_orca_main")):
            path = self.bin / name
            path.write_text(f"#!{sys.executable}\nfrom tests import test_s9_slot_hold\nraise SystemExit(test_s9_slot_hold.{entry}())\n")
            path.chmod(0o700)
        self.env = git_identity_env(self.root, isolate_config=True)
        self.env.update(
            PATH=os.pathsep.join((str(self.bin), self.env["PATH"])),
            PYTHONPATH=os.pathsep.join((str(ROOT / "src"), str(ROOT))),
            PYTHONDONTWRITEBYTECODE="1",
            WORKRO_CONFIG_DIR=str(self.fixture.config_dir),
            SLOT_FIXTURE_ROOT=str(self.root),
            SLOT_FIXTURE_MODE="normal",
        )
        self.history = ledger.Ledger(self.fixture.state)

    def _claim(self, node):
        return next(event for event in reversed(self.history.read_events())
                    if event["type"] == "claim" and event.get("status") == "claimed" and event["node"] == node)

    def _claim_key(self, node=NODE) -> str:
        claim = self._claim(node)
        fields = [self.fixture.state, claim.get("graph") or node, node, claim["attempt"], claim["fence"]]
        return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()

    def _keys(self, stage: str) -> set[str]:
        path = self.root / stage
        _wait_for_file(path)
        snap = json.loads(path.read_text())
        self.assertEqual(snap["total"], len(snap["keys"]))
        return set(snap["keys"])

    def _snapshot(self) -> set[str]:
        code = "from workro import slots; import json; print(json.dumps(sorted(slots.snapshot().keys)))"
        proc = subprocess.run([sys.executable, "-B", "-c", code], env=self.env, capture_output=True, text=True, timeout=10, check=True)
        return set(json.loads(proc.stdout))

    @contextmanager
    def _start_driver(self, mode="normal", *, specs=(), timeout=15):
        driver_args = [
            "--repo", self.fixture.REPO, "--data-level", "normal",
            "--state-dir", self.fixture.state, "--run-id", "fixture", "--base-sha", self.base,
            "--poll-interval", "0.03", "--timeout", str(timeout), "--scope-check-off",
        ]
        if specs:
            for spec in specs:
                driver_args.extend(("--task-spec", str(spec)))
        else:
            driver_args.extend(("--task-file", str(self.fixture.spec_file), "--allowed-file", "src/app.py",
                                "--verify", "true", "--title", "Fixture"))
        command = [sys.executable, "-B", "-c", "from tests.test_s9_slot_hold import _driver_main; _driver_main()", str(self.driver), *driver_args]
        with (self.root / "stdout").open("w+") as out, (self.root / "stderr").open("w+") as err:
            with subprocess.Popen(command, env=dict(self.env, SLOT_FIXTURE_MODE=mode), stdout=out, stderr=err) as proc:
                try:
                    yield proc, err
                finally:
                    (self.root / "exit-launch").touch()
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=20)

    @contextmanager
    def _start_resume_driver(self, *, timeout=15):
        command = [sys.executable, "-B", "-c", "from tests.test_s9_slot_hold import _driver_main; _driver_main()",
                   str(self.driver), "--repo", self.fixture.REPO, "--data-level", "normal",
                   "--state-dir", self.fixture.state, "--run-id", "fixture", "--base-sha", self.base,
                   "--poll-interval", "0.03", "--timeout", str(timeout), "--scope-check-off",
                   "--task-file", str(self.fixture.spec_file), "--allowed-file", "src/app.py",
                   "--verify", "true", "--title", "Fixture"]
        with (self.root / "resume-stdout").open("w+") as out, (self.root / "resume-stderr").open("w+") as err:
            with subprocess.Popen(command, env=dict(self.env, SLOT_FIXTURE_MODE="normal"),
                                  stdout=out, stderr=err) as proc:
                try:
                    yield proc, err
                finally:
                    (self.root / "exit-launch").touch()
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=20)

    def _dispatch_count(self) -> int:
        path = self.root / "dispatch-count"
        return len(path.read_text().splitlines()) if path.exists() else 0

    def _seed_unsettled_local_submit(self):
        self.history.append({
            "type": "submit", "node": "capacity-holder", "graph": "capacity-holder", "feature": "capacity-holder",
            "node_type": "implement", "placement": "local_orca_worker", "lane": LOCAL_A,
            "agent": "codex", "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
            "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted",
            "sample_ref": "ctx_capacity_holder", "timestamp": time.time(),
        })

    def _route_count(self) -> int:
        path = self.root / "route-count"
        return len(path.read_text().splitlines()) if path.exists() else 0

    def _prepare_backpressure_exit(self, mode="external-saturated"):
        self._prepare_claim()
        with self._start_driver(mode, timeout=3) as (proc, err):
            if mode == "kill-after-backpressure":
                self.assertEqual(proc.wait(timeout=10), -signal.SIGKILL)
            else:
                self._result(proc, err, "dispatch fixture-impl failed")
        self.assertEqual(self._receipts()[-1]["status"], "backpressure")
        self.assertEqual(self._receipts()[-1]["reason"], "before_submit_point:external_procs_saturated")
        self.assertEqual(self._dispatch_count(), 1)
        self._set_limits(external_procs={"value": 13, "source": "fixture"})
        (self.root / "finish-worker").touch()

    def _result(self, proc, err, reason: str) -> str:
        code = proc.wait(timeout=20)
        err.seek(0)
        stderr = err.read()
        self.assertEqual(code, 1, stderr)
        self.assertIn(reason, stderr)
        return stderr

    def test_resume_retries_external_process_backpressure(self):
        self._prepare_backpressure_exit()
        with self._start_resume_driver(timeout=3) as (proc, err):
            self._result(proc, err, "report fixture-impl failed")
        self.assertEqual(self._dispatch_count(), 2)
        submits = [ev for ev in self.history.read_events() if ev.get("node") == NODE and ev.get("type") == "submit"]
        self.assertEqual(len(submits), 1)
        self.assertEqual(submits[0]["attempt"], 1)
        self.assertEqual(self._route_count(), 2)

    def test_resume_retries_after_kill_following_backpressure_receipt(self):
        self._prepare_backpressure_exit("kill-after-backpressure")
        with self._start_resume_driver(timeout=3) as (proc, err):
            self._result(proc, err, "report fixture-impl failed")
        self.assertEqual(self._dispatch_count(), 2)
        self.assertEqual(
            [ev.get("lane") for ev in self.history.read_events()
             if ev.get("node") == NODE and ev.get("type") == "route"],
            [LOCAL_A, LOCAL_A],
        )
        self.assertEqual(sum(ev.get("node") == NODE and ev.get("type") == "submit"
                             for ev in self.history.read_events()), 1)

    def test_resume_ignores_capacity_receipt_from_another_attempt(self):
        self._prepare_backpressure_exit()
        claim = self._claim(NODE)
        self.history.append({"type": "receipt", "node": NODE, "attempt": claim["attempt"] + 1,
                             "fence": claim["fence"], "state": "before_submit_point", "status": "backpressure",
                             "reason": "before_submit_point:external_procs_saturated", "timestamp": time.time()})
        with self._start_resume_driver(timeout=3) as (proc, err):
            self._result(proc, err, "report fixture-impl failed")
        self.assertEqual(self._dispatch_count(), 2)

    def test_resume_ignores_capacity_receipt_from_another_fence(self):
        self._prepare_backpressure_exit()
        claim = self._claim(NODE)
        self.history.append({"type": "receipt", "node": NODE, "attempt": claim["attempt"],
                             "fence": claim["fence"] + 1, "state": "before_submit_point", "status": "backpressure",
                             "reason": "before_submit_point:external_procs_saturated", "timestamp": time.time()})
        with self._start_resume_driver(timeout=3) as (proc, err):
            self._result(proc, err, "report fixture-impl failed")
        self.assertEqual(self._dispatch_count(), 2)

    def test_cloud_claim_file_blocks_capacity_resume_before_rerouting(self):
        self._prepare_backpressure_exit()
        claim = self._claim(NODE)
        task_id = claim.get("graph") or claim.get("feature") or NODE
        self.history.append({"type": "route", "node": NODE, "attempt": claim["attempt"], "fence": claim["fence"],
                             "lane": REMOTE, "placement": "claude_cloud", "timestamp": time.time()})
        claim_file = (Path(self.fixture.state) / "cursor_claims" / exec_local._safe_segment(task_id)
                      / exec_local._safe_segment(NODE) / "in-flight.json")
        claim_file.parent.mkdir(parents=True, exist_ok=True)
        claim_file.write_text("{}")
        self.assertTrue(cursor_cloud.has_inflight_claim(self.fixture.state, task_id, NODE))
        route_count, dispatch_count = self._route_count(), self._dispatch_count()
        with self._start_resume_driver(timeout=3) as (proc, err):
            self._result(proc, err, "in-flight cloud claim")
        self.assertEqual((self._route_count(), self._dispatch_count()), (route_count, dispatch_count))

    def test_cloud_claim_file_uses_feature_without_graph(self):
        feature = "fixture-feature"
        self._prepare_claim(feature=feature)
        claim = self._claim(NODE)
        self.assertNotIn("graph", claim)
        self.assertNotIn("feature", claim)
        self.history.append({"type": "receipt", "node": NODE, "attempt": claim["attempt"], "fence": claim["fence"],
                             "state": "before_submit_point", "status": "backpressure",
                             "reason": "before_submit_point:external_procs_saturated", "timestamp": time.time()})
        self.history.append({"type": "route", "node": NODE, "attempt": claim["attempt"], "fence": claim["fence"],
                             "lane": REMOTE, "placement": "claude_cloud", "timestamp": time.time()})
        claim_file = Path(self.fixture.state) / "cursor_claims" / feature / NODE / "in-flight.json"
        claim_file.parent.mkdir(parents=True, exist_ok=True)
        claim_file.write_text("{}")
        self.assertTrue(cursor_cloud.has_inflight_claim(self.fixture.state, feature, NODE))
        route_count, dispatch_count = self._route_count(), self._dispatch_count()
        with self._start_resume_driver(timeout=3) as (proc, err):
            self._result(proc, err, "in-flight cloud claim")
        self.assertEqual((self._route_count(), self._dispatch_count()), (route_count, dispatch_count))

    def test_resume_retries_ledger_submitted_saturation_on_the_only_lane(self):
        self._prepare_claim()
        self._seed_unsettled_local_submit()
        self._set_limits(local_workers={"value": [1, 2], "source": "fixture"},
                         plane_caps={"value": {"local": 2, "cloud": 3, "remote": 3, "vm": 3}, "source": "fixture"})
        rc, result = self._dispatch()
        self.assertEqual((rc, result["status"], result["reason"]), (1, "backpressure", "ledger_submitted_saturated"), result)
        self.assertEqual(self._receipts()[-1]["reason"], "before_submit_point:ledger_submitted_saturated")
        self.assertEqual(self._dispatch_count(), 1)
        self._set_limits(local_workers={"value": [2, 3], "source": "fixture"},
                         plane_caps={"value": {"local": 3, "cloud": 3, "remote": 3, "vm": 3}, "source": "fixture"})
        (self.root / "finish-worker").touch()
        with self._start_resume_driver(timeout=3) as (proc, err):
            self._result(proc, err, "report fixture-impl failed")
        self.assertEqual(self._dispatch_count(), 2)
        self.assertEqual(sum(ev.get("node") == NODE and ev.get("type") == "submit"
                             for ev in self.history.read_events()), 1)

    def test_fresh_ledger_saturation_routes_to_a_free_lane(self):
        self._prepare_claim()
        self._seed_unsettled_local_submit()
        self._set_limits(local_workers={"value": [1, 2], "source": "fixture"},
                         plane_caps={"value": {"local": 2, "cloud": 3, "remote": 3, "vm": 3}})
        self._add_alternate(remote=True)
        script = self.root / "remote-dispatch"
        script.write_text("#!/bin/sh" + chr(10) + "exit 0" + chr(10))
        script.chmod(0o700)
        local_exec_path = self.fixture.config_dir / "local-exec.json"
        local_exec = json.loads(local_exec_path.read_text())
        remote_cfg = json.loads(json.dumps(local_exec.get("remote_dispatch", {})))
        remote_cfg.update({"script": str(script), "host": "fixture-host",
                           "worktree": f"id:fixture::{self.fixture.repo_dir}", "where": "cloud", "wait_timeout_s": 30})
        local_exec["remote_dispatch"] = remote_cfg
        local_exec_path.write_text(json.dumps(local_exec))
        self._set_limits(local_workers={"value": [1, 2], "source": "fixture"},
                         plane_caps={"value": {"local": 2, "cloud": 3, "remote": 3, "vm": 3}})
        (self.root / "finish-worker").touch()
        with self._start_driver("capacity-reroute", timeout=3) as (proc, err):
            self._result(proc, err, "fixture_remote_finished")
        routes = [ev.get("lane") for ev in self.history.read_events()
                  if ev.get("node") == NODE and ev.get("type") == "route"]
        self.assertEqual(routes, [LOCAL_A, REMOTE])
        self.assertEqual(self._dispatch_count(), 2)

    def test_fresh_ledger_saturation_waits_when_no_lane_is_free(self):
        self._prepare_claim()
        self._seed_unsettled_local_submit()
        self._set_limits(local_workers={"value": [1, 2], "source": "fixture"},
                         plane_caps={"value": {"local": 2, "cloud": 3, "remote": 3, "vm": 3}})
        with self._start_driver("ledger-saturated", timeout=0.5) as (proc, err):
            stderr = self._result(proc, err, "ledger_submitted_saturated")
        self.assertGreaterEqual(self._dispatch_count(), 2)
        self.assertEqual(self._dispatch_count(), len(self._receipts()))
        self.assertIn("ledger_submitted_saturated", stderr)

    def test_attempt_token_conflict_stops_plain_resume_without_dispatch(self):
        self._prepare_claim()
        claim = self._claim(NODE)
        self.history.append({"type": "receipt", "node": NODE, "graph": NODE, "attempt": claim["attempt"],
                             "fence": claim["fence"], "state": "before_submit_point", "status": "backpressure",
                             "reason": "before_submit_point:attempt_token_conflict", "timestamp": time.time()})
        with self._start_resume_driver(timeout=3) as (proc, err):
            self._result(proc, err, "failed before submit")
        self.assertEqual(self._dispatch_count(), 0)

    def test_unknown_backpressure_reason_stops_plain_resume_without_dispatch(self):
        self._prepare_claim()
        claim = self._claim(NODE)
        self.history.append({"type": "receipt", "node": NODE, "graph": NODE, "attempt": claim["attempt"],
                             "fence": claim["fence"], "state": "before_submit_point", "status": "backpressure",
                             "reason": "before_submit_point:unknown_reason", "timestamp": time.time()})
        with self._start_resume_driver(timeout=3) as (proc, err):
            self._result(proc, err, "failed before submit")
        self.assertEqual(self._dispatch_count(), 0)

    def test_non_backpressure_before_submit_receipt_still_stops(self):
        self._prepare_claim()
        claim = self._claim(NODE)
        self.history.append({"type": "receipt", "node": NODE, "graph": NODE, "attempt": claim["attempt"],
                             "fence": claim["fence"], "state": "before_submit_point", "status": "submit_not_started",
                             "reason": "before_submit_point:invalid_config", "timestamp": time.time()})
        with self._start_resume_driver(timeout=3) as (proc, err):
            self._result(proc, err, "failed before submit")
        self.assertEqual(self._dispatch_count(), 0)

    def test_submitted_attempt_with_backpressure_receipt_is_not_dispatched_again(self):
        self._prepare_claim()
        code, result = self._dispatch()
        self.assertEqual((code, result["status"]), (0, "submitted"), result)
        submit = next(ev for ev in reversed(self.history.read_events()) if ev.get("node") == NODE and ev.get("type") == "submit")
        self.history.append({key: submit[key] for key in ("type", "node", "graph", "feature", "node_type", "attempt", "fence",
                                                          "placement", "lane", "agent", "model", "effort", "account", "family", "timestamp")
                             if key in submit} | {"type": "receipt", "state": "before_submit_point", "status": "backpressure",
                                                  "reason": "before_submit_point:external_procs_saturated"})
        (self.root / "finish-worker").touch()
        with self._start_resume_driver(timeout=3) as (proc, err):
            self._result(proc, err, "report fixture-impl failed")
        self.assertEqual(self._dispatch_count(), 1)

    def _operator(self, *args, **extra_env):
        proc = subprocess.run([self.bin / "workro", "--state-dir", self.fixture.state, *args], env=dict(self.env, **extra_env), capture_output=True, text=True, timeout=15)
        return proc.returncode, json.loads(proc.stdout)

    def _prepare_claim(self, node=NODE, owned_file="src/app.py", *, feature=None) -> None:
        handover = self.root / f"{node}-handover.json"
        record = {
            "item_ref": node, "repo": self.fixture.REPO, "base_sha": self.base, "kind": "implement",
            "owned_files": [owned_file], "source": {"plan_sha256": self.fixture.PLAN_SHA, "approval": "fixture"},
            "acceptance": ["true"], "data_level": "normal", "risk_tier": "small", "handed_at": "2026-01-01T00:00:00Z",
        }
        if feature is not None:
            record.pop("owned_files")
            record["draft_split"] = [{"id": node, "type": "implement", "feature": feature, "hard_deps": [],
                                      "owned_files": [owned_file],
                                      "source": {"plan_sha256": self.fixture.PLAN_SHA, "approval": "fixture"}}]
        handover.write_text(json.dumps(record))
        for args in (("intake-handover", str(handover)), ("plan", node), ("next",), ("route", node)):
            rc, result = self._operator(*args)
            self.assertEqual(rc, 0, result)

    def _dispatch(self, node=NODE, **extra_env):
        return self._operator("dispatch", node, "--spec-file", str(self.fixture.spec_file), **extra_env)

    def _receipts(self) -> list[dict]:
        return [event for event in self.history.read_events() if event["type"] == "receipt" and event["node"] == NODE]

    def _set_limits(self, **updates):
        path = self.fixture.config_dir / "limits.json"
        limits = json.loads(path.read_text())
        path.with_suffix(".tmp").write_text(json.dumps(dict(limits, **updates)))
        path.with_suffix(".tmp").replace(path)

    def _add_alternate(self, *, remote=False):
        path = self.fixture.config_dir / "lanes.json"
        doc = json.loads(path.read_text())
        alternate = dict(doc["lanes"][0], id=LOCAL_B, priority=2)
        if remote:
            alternate.update(id=REMOTE, placement="agy_cloud", entry="scripts/cloud/agy-dispatch.sh",
                             submit_point="remote_dispatch_invoked")
            legacy, policy = policy_docs(self.fixture.REPO)
            for name, payload in (("legacy-policy.json", legacy), ("repo-policy.json", policy),
                                  ("config.json", {"legacy_repo_policy_path": "legacy-policy.json"})):
                (self.fixture.config_dir / name).write_text(json.dumps(payload))
        doc["lanes"].append(alternate)
        path.write_text(json.dumps(doc))

    def _batch_spec(self, owned_file):
        path = self.root / f"{Path(owned_file).stem}-batch.json"
        path.write_text(json.dumps({"task_file": self.fixture.spec_file.name, "allowed_files": [owned_file],
                                    "verify": ["true"], "title": "Fixture"}))
        return path

    def test_h1_driver_holds_one_slot_before_dispatch_through_collection(self):
        with self._start_driver() as (proc, err):
            before = self._keys("before-dispatch")
            polled = self._keys("poll-1")
            (self.root / "finish-worker").touch()
            self._result(proc, err, "report fixture-impl failed")
        key = self._claim_key()
        self.assertEqual(before, {key})
        self.assertEqual(self._keys("at-launch"), {key})
        self.assertEqual(polled, {key})
        self.assertEqual(self._receipts()[-1]["status"], "failed")
        self.assertEqual(self._keys("driver-exit"), set())
        self.assertEqual(self._snapshot(), set())

    def test_h2_pre_submit_receipt_releases(self):
        with self._start_driver("pre-submit") as (proc, err):
            self._result(proc, err, "all_lanes_failed")
        self.assertEqual(self._receipts()[-1]["reason"], "before_submit_point:worker_start_exec_failed")
        self.assertEqual(self._keys("at-launch"), {self._claim_key()})
        self.assertEqual(self._keys("driver-exit"), set())
        self.assertEqual(self._snapshot(), set())

    def _assert_ambiguous_exit(self, mode, dispatch_id):
        with self._start_driver(mode) as (proc, err):
            stderr = self._result(proc, err, "worker_start_timeout")
        self.assertEqual(self._receipts(), [])
        unknown = next(ev for ev in self.history.read_events() if ev["type"] == "unknown_submitted")
        self.assertEqual(unknown.get("sample_ref"), dispatch_id)
        self.assertEqual(self._keys("driver-exit"), {self._claim_key()})
        self.assertIn(f"{NODE} attempt 1 (fence 1) slot ended with the driver", stderr)
        self.assertEqual(self._snapshot(), set())

    def test_h2_timeout_with_dispatch_id(self):
        self._assert_ambiguous_exit("timeout-with-id", self.fixture.DISPATCH_ID)

    def test_h2_timeout_without_dispatch_id(self):
        self._assert_ambiguous_exit("timeout-without-id", None)

    def test_h3_sigkill_keeps_seat_while_dispatch_is_still_alive(self):
        self._set_limits(hosts={"fixture": {"placements": ["local"], "max_total": 1, "max_heavy": 1}})
        with self._start_driver("kill") as (proc, _):
            launched = self._keys("at-launch")
            proc.send_signal(signal.SIGKILL)
            self.assertEqual(proc.wait(timeout=10), -signal.SIGKILL)
            after_kill = self._snapshot()
            occupied = slots.occupancy(config_dir=self.fixture.config_dir)["hosts"]["fixture"]
            self.assertFalse((self.root / "dispatch-exited").exists())
        _wait_for_file(self.root / "dispatch-exited")
        self.assertEqual(launched, {self._claim_key()})
        self.assertEqual(after_kill, launched)
        self.assertEqual(occupied["total"], 1)
        self.assertEqual(slots.occupancy(config_dir=self.fixture.config_dir)["hosts"]["fixture"]["total"], 1)

    def _hold_only_slot(self):
        limits = self.fixture.config_dir / "limits.json"
        doc = json.loads(limits.read_text())
        doc["max_inflight_dispatches"] = {"value": 1}
        limits.write_text(json.dumps(doc))
        return slots.take("fixture-blocker", placement="local", lane="other-lane", config_dir=self.fixture.config_dir)

    def _prepare_resume(self):
        self._prepare_claim()
        rc, result = self._dispatch()
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["status"], "submitted")
        (self.root / "before-dispatch").unlink()

    def test_h4_resume_retakes_in_flight_slot(self):
        self._prepare_resume()
        key = self._claim_key()
        with self._start_driver() as (proc, err):
            self._keys("poll-1")
            visible = self._wait_for_slot(key)
            (self.root / "finish-worker").touch()
            self._result(proc, err, "report fixture-impl failed")
        self.assertIn(key, visible)
        self.assertFalse((self.root / "before-dispatch").exists())
        self.assertEqual(self._keys("driver-exit"), set())

    def test_h4_resume_collects_even_if_slot_stays_full(self):
        self._prepare_resume()
        with self._hold_only_slot() as blocker, self._start_driver() as (proc, err):
            self.assertEqual(self._keys("poll-1"), {blocker.key})
            (self.root / "finish-worker").touch()
            self._result(proc, err, "report fixture-impl failed")
            self.assertEqual(self._keys("driver-exit"), {blocker.key})
        self.assertFalse((self.root / "before-dispatch").exists())
        self.assertEqual(self._receipts()[-1]["status"], "failed")
        self.assertTrue((self.root / "take-refused").is_file())

    def test_h4_resume_retakes_after_capacity_returns(self):
        self._prepare_resume()
        key = self._claim_key()
        with self._hold_only_slot() as blocker, self._start_driver() as (proc, err):
            self.assertEqual(self._keys("poll-1"), {blocker.key})
            # Seeing several worker polls ensures collection ran while the blocker was held.
            self.assertEqual(self._keys("poll-3"), {blocker.key})
            blocker.close()
            acquired = self._wait_for_slot(key)
            (self.root / "finish-worker").touch()
            self._result(proc, err, "report fixture-impl failed")
        self.assertIn(key, acquired)
        self.assertEqual(self._keys("driver-exit"), set())

    def _wait_for_slot(self, key: str) -> set[str]:
        deadline = time.monotonic() + 5
        while True:
            held = self._snapshot()
            if key in held or time.monotonic() >= deadline:
                return held
            time.sleep(0.03)

    def _wait_lines(self):
        return [event for event in self.history.read_events() if event["type"] == "supervisor_message"]

    def _until(self, proc, ready):
        deadline = time.monotonic() + 10
        while not ready():
            if proc.poll() is not None or time.monotonic() >= deadline:
                self.fail("driver did not reach the expected state before the fixture deadline")
            time.sleep(0.01)

    def test_driver_waits_for_capacity_before_calling_dispatch(self):
        with self._hold_only_slot() as blocker, self._start_driver() as (proc, err):
            self._until(proc, self._wait_lines)
            polled = self.root / f"before-route-{NODE}"
            polled.unlink()
            # Another poll of the same wait starts after the line was written.
            self._until(proc, polled.is_file)
            self.assertFalse((self.root / "before-dispatch").exists())
            self.assertEqual(self._receipts(), [])
            self.assertEqual(self._snapshot(), {blocker.key})
            blocker.close()
            self._keys("before-dispatch")
            (self.root / "finish-worker").touch()
            self._result(proc, err, "report fixture-impl failed")
        self.assertEqual(self._keys("at-launch"), {self._claim_key()})
        self.assertEqual(self._snapshot(), set())
        (line,) = self._wait_lines()
        claim = self._claim(NODE)
        self.assertEqual((line["node"], line["attempt"], line["fence"]), (NODE, claim["attempt"], claim["fence"]))
        self.assertEqual((line["status"], line["reason"]), ("waiting", "lane_inflight_cap"))

    def test_driver_starts_the_writer_on_the_lane_other_runs_left_free(self):
        self._add_alternate()
        self._set_limits(max_inflight_dispatches_by_lane={LOCAL_A: 1, LOCAL_B: 1})
        (self.root / "finish-worker").touch()
        with slots.take("other-run", placement="local", lane=LOCAL_A, config_dir=self.fixture.config_dir) as other:
            with self._start_driver() as (proc, err):
                self._result(proc, err, "report fixture-impl failed")
            self.assertEqual(self._keys(f"dispatch-{NODE}-{LOCAL_B}"), {other.key, self._claim_key()})
            self.assertFalse((self.root / f"dispatch-{NODE}-{LOCAL_A}").exists())
        self.assertEqual(self._wait_lines(), [])

    def _drive_after_seat_loss(self, kind, *, batch=False, timeout=6):
        """Drive one claimed node with the real route command. Another run takes its lane right after the first route."""
        lane, alternate = ("local_audit", "audit_b") if kind == "review" else (LOCAL_A, LOCAL_B)
        path = self.fixture.config_dir / "lanes.json"
        doc = json.loads(path.read_text())
        doc["lanes"].append(dict(next(row for row in doc["lanes"] if row["id"] == lane), id=alternate, priority=2))
        path.write_text(json.dumps(doc))
        self._set_limits(max_inflight_dispatches_by_lane={lane: 1, alternate: 1})
        handover = {"item_ref": f"fixture-{kind}", "repo": self.fixture.REPO, "base_sha": self.base, "kind": kind,
                    "acceptance": ["true"], "data_level": "normal", "risk_tier": "small", "handed_at": "2026-01-01T00:00:00Z"}
        if kind == "review":
            binding = {"node": "fixture-writer", "attempt": 1, "fence": 1, "sample_ref": "ctx_writer", "placement": "local",
                       "node_type": "implement", "family": "openai", "model": "gpt-5.4"}
            self.history.append_many([
                dict(binding, type="submit", state="submitted", status="submitted"),
                dict(binding, type="receipt", state="completed", status="completed", exit_code=0, commit=self.base)])
            handover["writer_node"] = {"id": "fixture-writer", "type": "implement", "risk": "small",
                                       "actual_family": "openai", "mainline": "fixture-writer"}
        else:
            handover.update(owned_files=["src/app.py"], source={"plan_sha256": self.fixture.PLAN_SHA, "approval": "fixture"})
        node, launched, other = handover["item_ref"], [], []
        namespace = runpy.run_path(str(self.driver))["main"].__globals__

        def sh(cmd, env, **kwargs):
            if cmd[3] == "dispatch":
                launched.append(slots.snapshot(config_dir=self.fixture.config_dir).lane)
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"dispatched": True, "status": "completed"}), "")
            proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=20)
            if cmd[3] == "route" and proc.returncode == 0 and not other:
                other.append(slots.take("other-run", placement="local", lane=lane, config_dir=self.fixture.config_dir))
                self.addCleanup(other[0].close)
            return proc

        namespace["sh"] = sh
        status = [str(self.bin / "workro"), "--state-dir", self.fixture.state, "status"]
        run_dir = self.root / "run"
        run_dir.mkdir()
        options = SimpleNamespace(est_lines=None, retry_failed=False, timeout=timeout, poll_interval=0.03, implement_placement=None)
        drive = slot_hold.node_driver(
            options, self.history, str(self.fixture.config_dir), self.env, status[:3], status, status, run_dir, "orca",
            "fixture-implement", [None], {}, run_dir / "review.json", 60, SimpleNamespace(), None, batch,
            batch_route_lock=Lock(), review_time_left=lambda: None, fmt_cmd=namespace["fmt_cmd"], fail=namespace["fail"],
            run_json=namespace["run_json"], sh=sh, run_ok=namespace["run_ok"], collect_local=self.fail,
            pinned_env=self.fail, publish_review=self.fail, writer_revision=lambda: (self.base, ""), clock=time.monotonic)
        try:
            with redirect_stderr(io.StringIO()):
                placement = drive(node, handover, lambda attempt, placement: "Fixture task.\n")
        except SystemExit:
            placement = None
        events = self.history.read_events()
        self.assertEqual(sum(ev["type"] == "claim" and ev["node"] == node for ev in events), 1)
        return placement, launched, [ev["lane"] for ev in events if ev["type"] == "route" and ev["node"] == node]

    def test_review_is_routed_again_when_its_seat_is_taken_before_submit(self):
        placement, launched, routes = self._drive_after_seat_loss("review")
        self.assertEqual((self.root / "run" / "fixture-review-spec.md").read_bytes(), b"Fixture task.\n")
        self.assertEqual((placement, routes), ("local", ["local_audit", "audit_b"]))
        self.assertEqual(launched, [{"local_audit": 1, "audit_b": 1}])

    def test_single_writer_keeps_its_route_when_its_seat_is_taken_before_submit(self):
        placement, launched, routes = self._drive_after_seat_loss("implement", timeout=2)
        self.assertEqual((placement, launched, routes), (None, [], [LOCAL_A]))

    def test_h5_hand_dispatch_holds_its_own_slot(self):
        self._prepare_claim()
        rc, result = self._dispatch()
        self.assertEqual(rc, 0, result)
        self.assertEqual(self._keys("at-launch"), {self._claim_key()})
        self.assertEqual(result["slot_holder"], "dispatch")
        self.assertEqual(self._snapshot(), set())

    def test_h5_dispatch_refuses_missing_driver_slot(self):
        self._prepare_claim()
        rc, result = self._dispatch(**{SLOT_ENV: f"{self._claim_key()}:local_orca_worker"})
        self.assertEqual(rc, 1, result)
        self.assertEqual(result["reason"], "driver_slot_not_held")
        self.assertFalse((self.root / "at-launch").exists())
        self.assertFalse(any(ev["type"] == "submit" for ev in self.history.read_events()))

    def test_missing_plane_caps_refuses_local_dispatch_without_taking_slot(self):
        store = slots.capacity_dir(self.fixture.config_dir)
        before = list(store.iterdir()) if store.exists() else None

        with self._start_driver("missing-plane-caps") as (proc, err):
            self._result(proc, err, f"dispatch {NODE} failed (rc=1): invalid_caps")

        self.assertEqual(self._keys("driver-exit"), set())
        self.assertFalse((self.root / "before-dispatch").exists())
        self.assertEqual(list(store.iterdir()) if store.exists() else None, before)

    def test_r1_refusal_releases_without_receipt(self):
        with self._start_driver("invalid-spec") as (proc, err):
            stderr = self._result(proc, err, "invalid_spec_file")
        self.assertEqual(self._keys("before-dispatch"), {self._claim_key()})
        self.assertEqual(self._receipts(), [])
        self.assertEqual(self._keys("driver-exit"), set())
        self.assertNotIn("slot ended with the driver", stderr)

    def test_r1_rejected_execution_releases_without_receipt(self):
        with self._start_driver("rejected") as (proc, err):
            stderr = self._result(proc, err, "ledger_unreadable")
        self.assertEqual(self._keys("before-dispatch"), {self._claim_key()})
        self.assertEqual(self._receipts(), [])
        self.assertEqual(self._keys("driver-exit"), set())
        self.assertNotIn("slot ended with the driver", stderr)

    def _assert_dispatch_result_keeps_slot(self, **fields):
        result = {"dispatch_outcome": "refused", "reason": "fixture_dispatch_result", **fields}
        (self.root / "dispatch-result.json").write_text(json.dumps(result))
        with self._start_driver("dispatch-result") as (proc, err):
            self._result(proc, err, result["reason"])
        key = self._claim_key()
        self.assertEqual(self._keys("before-dispatch"), {key})
        self.assertEqual(self._receipts(), [])
        self.assertEqual(self._keys("driver-exit"), {key})
        self.assertEqual(self._snapshot(), set())

    def test_unknown_submission_result_keeps_slot(self):
        for field, value in (("status", "unknown_submitted"), ("terminal_reason", "submission_unknown")):
            with self.subTest(field=field):
                self._assert_dispatch_result_keeps_slot(dispatched=False, **{field: value})

    def test_dispatch_id_result_keeps_slot(self):
        for fields in ({"dispatched": False}, {"dispatched": True}, {}):
            with self.subTest(fields=fields):
                self._assert_dispatch_result_keeps_slot(dispatch_id=self.fixture.DISPATCH_ID, **fields)

    def test_refused_result_with_submitted_true_keeps_slot(self):
        self._assert_dispatch_result_keeps_slot(dispatched=False, submitted=True)

    def test_r2_single_task_reroutes_to_a_different_local_lane(self):
        self._add_alternate()
        (self.root / "finish-worker").touch()
        with self._start_driver("reroute", timeout=3) as (proc, err):
            self._result(proc, err, "report fixture-impl failed")
        self.assertEqual(self._keys(f"before-route-{NODE}"), set())
        self.assertEqual(self._keys(f"dispatch-{NODE}-{LOCAL_B}"), {self._claim_key()})

    def test_r2_batch_reroutes_after_ledger_lane_cap_refusal(self):
        node = "fixture-1-impl"
        self._add_alternate()
        self._set_limits(max_inflight_dispatches=2, max_inflight_dispatches_by_lane={LOCAL_A: 1, LOCAL_B: 1},
                         plane_caps={"value": {"local": 2, "cloud": 3, "remote": 3, "vm": 3}},
                         local_workers={"value": [2, 2]})
        self._prepare_claim(node)
        self._prepare_claim("peer-impl", "src/other.py")
        rc, result = self._dispatch("peer-impl")
        self.assertEqual((rc, result["status"], result["route"]["lane"]), (0, "submitted", LOCAL_A), result)
        self.assertEqual(self._snapshot(), set())
        (self.root / "finish-worker").touch()
        with self._start_driver(specs=(self._batch_spec("src/app.py"),), timeout=4) as (proc, err):
            self._result(proc, err, f"report {node} failed")
        key = self._claim_key(node)
        self.assertEqual(self._keys(f"dispatch-{node}-{LOCAL_A}"), {key})
        self.assertEqual(self._keys(f"dispatch-{node}-{LOCAL_B}"), {key})
        self.assertEqual(self._keys(f"before-route-{node}"), set())

    def test_r2_remote_reroute_has_no_local_slot(self):
        self._prepare_claim()
        self._add_alternate(remote=True)
        with self._start_driver("reroute") as (proc, err):
            self._result(proc, err, "fixture_remote_finished")
        self.assertEqual(self._keys("remote-launch"), set())

    def test_r3_batch_releases_refused_slot_while_other_task_runs(self):
        specs = (self._batch_spec("src/app.py"), self._batch_spec("src/other.py"))
        with self._start_driver("batch-fail", specs=specs) as (proc, err):
            stderr = self._result(proc, err, "worker_start_timeout")
        self.assertIn("invalid_spec_file", stderr)
        self.assertEqual(self._keys("at-launch"), {self._claim_key("fixture-2-impl")})
        self.assertNotIn("fixture-1-impl attempt 1 (fence 1) slot ended with the driver", stderr)
        fence = self._claim("fixture-2-impl")["fence"]
        self.assertIn(f"fixture-2-impl attempt 1 (fence {fence}) slot ended with the driver", stderr)
        self.assertEqual(self._snapshot(), set())

    def test_r4_missing_worker_done_after_reroute_keeps_unsettled_slot_through_exit(self):
        self._add_alternate()
        (self.root / "finish-worker").touch()
        with self._start_driver("missing-inbox", timeout=3) as (proc, err):
            stderr = self._result(proc, err, f"worker_done for {self.fixture.DISPATCH_ID} not found (inbox may be truncated)")
        self.assertEqual(self._receipts(), [])
        self.assertEqual(self._keys("driver-exit"), {self._claim_key()})
        self.assertIn(f"{NODE} attempt 1 (fence 1) slot ended with the driver", stderr)
        self.assertEqual(self._snapshot(), set())

    def test_r5_pool_backpressure_receipt_releases_before_reroute(self):
        self._prepare_claim()
        self._set_limits(host_pool_caps={"value": {"local": {"local": 0}}})
        (self.root / f"before-route-{NODE}").unlink()
        with self._start_driver("pool-backpressure") as (proc, err):
            self.assertEqual(self._keys(f"before-route-{NODE}"), set())
            self.assertEqual(self._receipts()[-1]["reason"], "before_submit_point:pool_cap_reached")
            self._set_limits(host_pool_caps={"value": {"local": {"local": 1}}})
            (self.root / "finish-worker").touch()
            self._result(proc, err, "report fixture-impl failed")
        self.assertEqual(self._snapshot(), set())

    def test_r6_slot_take_retries_after_ledger_lock_and_read_failures(self):
        (self.root / "finish-worker").touch()
        with self._start_driver("take-io") as (proc, err):
            self._result(proc, err, "report fixture-impl failed")
        self.assertTrue((self.root / "exclusive_lock").is_file())
        self.assertTrue((self.root / "read_events").is_file())
        self.assertEqual(self._keys("at-launch"), {self._claim_key()})
        self.assertEqual(self._snapshot(), set())
