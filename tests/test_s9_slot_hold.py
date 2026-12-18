"""Process-level acceptance tests for the local dispatch slot owner."""
from __future__ import annotations

from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from unittest import TestCase
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from tests._helpers_cli_run import git_identity_env
from workro import cli, exec_local, ledger, orca_probe, slots

ROOT = Path(__file__).resolve().parents[1]
NODE = "fixture-impl"
SLOT_ENV = "WORKRO_DRIVER_SLOT"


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
    """Run the actual CLI and inject only readings and its external command runner."""
    root = Path(os.environ["SLOT_FIXTURE_ROOT"])
    fixture = _fixture(root)
    mode = os.environ["SLOT_FIXTURE_MODE"]
    args = sys.argv[1:]
    if args[2] == "dispatch":
        _write_observation(root, "before-dispatch")
    fake_runner, _ = fixture.make_runner()

    def runner(argv, *, cwd=None, env=None, timeout=None):
        if argv[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in argv:
            _write_observation(root, "at-launch")
            if mode == "pre-submit":
                raise FileNotFoundError(errno.ENOENT, "fixture launch unavailable")
            if mode in ("timeout-with-id", "timeout-without-id"):
                output = orca_probe.format_receipt_line(fixture.DISPATCH_ID) if mode == "timeout-with-id" else None
                raise subprocess.TimeoutExpired(argv, timeout, output=output)
            if mode == "kill":
                _wait_for_file(root / "exit-launch")
        return fake_runner(argv, cwd=cwd, env=env, timeout=timeout)

    try:
        with patch.object(cli.readings, "snapshot", return_value=fixture.fresh_snapshot()), patch.object(exec_local, "default_runner", side_effect=runner):
            return cli.main(args, runner=runner)
    finally:
        if mode == "kill" and args[2] == "dispatch":
            (root / "dispatch-exited").touch()


def _orca_main() -> None:
    """Supply deterministic worker-show and worker_done responses to the driver."""
    root = Path(os.environ["SLOT_FIXTURE_ROOT"])
    fixture = _fixture(root)
    command = sys.argv[2]
    if command == "worker-show":
        index = len(list(root.glob("poll-*"))) + 1
        finished = (root / "finish-worker").is_file()
        _write_observation(root, f"poll-{index}", finished=finished)
        print(json.dumps({"ok": True, "result": {"state": "failed" if finished else "running"}}))
    elif command == "inbox":
        payload = {"taskId": "fixture-task", "dispatchId": fixture.DISPATCH_ID, "outcome": "failed"}
        print(json.dumps({"ok": True, "result": {"messages": [{"type": "worker_done", "payload": payload}]}}))
    else:
        raise AssertionError(f"unexpected Orca command {command}")


def _driver_main() -> None:
    """Run the driver with fixture preflight and observe its ordinary error exit path."""
    root = Path(os.environ["SLOT_FIXTURE_ROOT"])
    fixture = _fixture(root)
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
        _write_observation(root, "driver-exit")
        fail(*args, **kwargs)

    namespace["fail"] = observed_fail
    namespace["preflight"] = lambda *args, **kwargs: (
        "orca", "git", str(fixture.repo_dir), "", ["true"], None, None,
    )
    with patch.object(slots, "take", side_effect=observe_refusal):
        namespace["main"]()


class SlotHoldTests(TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.fixture = _fixture(self.root)
        self.fixture.config_dir.mkdir()
        self.fixture.repo_dir.mkdir()
        self.base = self.fixture.init_synthetic_repo(self.fixture.repo_dir)
        self.fixture.write_operator_configs()
        self.fixture.spec_file.write_text("Update src/app.py.\n")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.driver = self.bin / "workro-run"
        shutil.copy2(ROOT / "bin" / "workro-run", self.driver)
        (self.root / "src").symlink_to(ROOT / "src", target_is_directory=True)
        for name, entry in (("workro", "_workro_main"), ("orca", "_orca_main")):
            path = self.bin / name
            path.write_text(f"#!{sys.executable}\nfrom tests.test_s9_slot_hold import {entry}\nraise SystemExit({entry}())\n")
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

    def _claim_key(self) -> str:
        claim = next(event for event in reversed(self.history.read_events()) if event["type"] == "claim" and event.get("status") == "claimed")
        fields = [self.fixture.state, claim.get("graph") or NODE, NODE, claim["attempt"], claim["fence"]]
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
    def _start_driver(self, mode="normal"):
        driver_args = [
            "--task-file", str(self.fixture.spec_file), "--repo", self.fixture.REPO,
            "--allowed-file", "src/app.py", "--verify", "true", "--data-level", "normal", "--title", "Fixture",
            "--state-dir", self.fixture.state, "--run-id", "fixture", "--base-sha", self.base,
            "--poll-interval", "0.03", "--timeout", "15", "--scope-check-off",
        ]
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

    def _result(self, proc, err, reason: str) -> str:
        code = proc.wait(timeout=20)
        err.seek(0)
        stderr = err.read()
        self.assertEqual(code, 1, stderr)
        self.assertIn(reason, stderr)
        return stderr

    def _operator(self, *args, **extra_env):
        proc = subprocess.run([self.bin / "workro", "--state-dir", self.fixture.state, *args], env=dict(self.env, **extra_env), capture_output=True, text=True, timeout=15)
        return proc.returncode, json.loads(proc.stdout)

    def _prepare_claim(self) -> None:
        handover = self.root / "handover.json"
        handover.write_text(json.dumps({
            "item_ref": NODE, "repo": self.fixture.REPO, "base_sha": self.base, "kind": "implement",
            "owned_files": ["src/app.py"], "source": {"plan_sha256": self.fixture.PLAN_SHA, "approval": "fixture"},
            "acceptance": ["true"], "data_level": "normal", "risk_tier": "small", "handed_at": "2026-01-01T00:00:00Z",
        }))
        for args in (("intake-handover", str(handover)), ("plan", NODE), ("next",), ("route", NODE)):
            rc, result = self._operator(*args)
            self.assertEqual(rc, 0, result)

    def _dispatch(self, **extra_env):
        return self._operator("dispatch", NODE, "--spec-file", str(self.fixture.spec_file), **extra_env)

    def _receipts(self) -> list[dict]:
        return [event for event in self.history.read_events() if event["type"] == "receipt" and event["node"] == NODE]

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

    def test_h3_sigkill_releases_while_dispatch_is_still_alive(self):
        with self._start_driver("kill") as (proc, _):
            launched = self._keys("at-launch")
            proc.send_signal(signal.SIGKILL)
            self.assertEqual(proc.wait(timeout=10), -signal.SIGKILL)
            after_kill = self._snapshot()
            self.assertFalse((self.root / "dispatch-exited").exists())
        _wait_for_file(self.root / "dispatch-exited")
        self.assertEqual(launched, {self._claim_key()})
        self.assertEqual(after_kill, set())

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

    def test_driver_waits_for_capacity_before_calling_dispatch(self):
        with self._hold_only_slot() as blocker, self._start_driver() as (proc, err):
            deadline = time.monotonic() + 10
            while not any((self.root / stage).exists() for stage in ("take-refused", "before-dispatch")):
                if proc.poll() is not None or time.monotonic() >= deadline:
                    self.fail("driver did not attempt to dispatch before the fixture deadline")
                time.sleep(0.01)
            self.assertFalse((self.root / "before-dispatch").exists())
            self.assertEqual(self._receipts(), [])
            self.assertEqual(self._snapshot(), {blocker.key})
            blocker.close()
            self._keys("before-dispatch")
            (self.root / "finish-worker").touch()
            self._result(proc, err, "report fixture-impl failed")
        self.assertEqual(self._keys("at-launch"), {self._claim_key()})
        self.assertEqual(self._snapshot(), set())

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
