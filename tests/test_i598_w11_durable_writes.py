"""W11-2: durable atomic state writes, process-group timeout reaping, O_NOFOLLOW guards."""
from __future__ import annotations

import errno
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from workro import entry, entry_sweep, exec_local_support, host_reservations, notify
from workro.exec_local_model import DispatchRecord
from workro.exec_local_support import ExecLocalError, default_runner


def _minimal_dispatch(**overrides) -> DispatchRecord:
    base = dict(
        node_id="n1",
        task_id="task1",
        attempt_id=1,
        lane="local_orca_worker",
        agent="codex",
        model="gpt-5.4",
        effort="high",
        account_handle="acct1",
        target_repo_key="owner/repo",
        base_sha="a" * 40,
        owned_files=(),
        spec_text="do work",
        node_type="implement",
        family="openai",
    )
    base.update(overrides)
    return DispatchRecord(**base)


class EntryWriteJsonTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-w11-2-entry-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))

    def test_write_json_mode_0600_and_rejects_symlink_dest(self) -> None:
        target = self.root / "journal.json"
        entry._write_json(target, {"ok": True})
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True})

        decoy = self.root / "decoy.json"
        decoy.write_text('{"decoy":true}', encoding="utf-8")
        link = self.root / "linked.json"
        link.symlink_to(decoy)
        with self.assertRaises(OSError):
            entry._write_json(link, {"overwrite": True})
        self.assertEqual(decoy.read_text(encoding="utf-8"), '{"decoy":true}')

    def test_write_json_rejects_preplaced_symlink_temp_pattern(self) -> None:
        target = self.root / "state.json"
        legacy_tmp = target.with_name(target.name + ".tmp")
        legacy_tmp.symlink_to(self.root / "trap.json")
        self.root.joinpath("trap.json").write_text("x", encoding="utf-8")
        entry._write_json(target, {"v": 1})
        self.assertTrue(target.is_file())
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"v": 1})

    def test_write_json_does_not_create_missing_parent_directory(self) -> None:
        target = self.root / "missing" / "nested.json"
        with self.assertRaises((FileNotFoundError, OSError)):
            entry._write_json(target, {"x": 1})
        self.assertFalse(target.parent.exists())


class NotifyRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-w11-2-notify-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))

    def test_corrupt_notify_json_non_string_outcome_does_not_raise(self) -> None:
        notify_path = self.root / "notify.json"
        for payload in ('{"outcome": []}', '{"outcome": {}}'):
            with self.subTest(payload=payload):
                notify_path.write_text(payload, encoding="utf-8")
                record = entry._read_notify_record(notify_path)
                self.assertEqual(record, {"outcome": "unknown", "unanswered": 0})

    def test_corrupt_notify_json_counts_as_notify_failed(self) -> None:
        notify_path = self.root / "notify.json"
        for payload in ("not-json", "{}", '{"outcome": "invalid"}'):
            with self.subTest(payload=payload):
                notify_path.write_text(payload, encoding="utf-8")
                record = entry._read_notify_record(notify_path)
                self.assertEqual(record, {"outcome": "unknown", "unanswered": 0})
                self.assertTrue(notify.needs_resend(record))
                self.assertTrue(entry_sweep._notify_failed(self.root))

    def test_symlink_notify_json_does_not_trigger_notify_failed(self) -> None:
        victim = self.root / "victim.json"
        victim.write_text('{"outcome":"sent"}', encoding="utf-8")
        notify_path = self.root / "notify.json"
        notify_path.symlink_to(victim)
        record = entry._read_notify_record(notify_path)
        self.assertIsNone(record)
        self.assertFalse(entry_sweep._notify_failed(self.root))
        notify_path.unlink()
        notify_path.symlink_to(self.root / "dangling-target")
        self.assertIsNone(entry._read_notify_record(notify_path))
        self.assertFalse(entry_sweep._notify_failed(self.root))


class DefaultRunnerTimeoutTests(unittest.TestCase):
    def test_timeout_reaps_sigterm_ignoring_grandchild_in_new_session(self) -> None:
        if os.name != "posix":
            self.skipTest("POSIX process groups only")
        work = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-w11-2-pgrp-")))
        self.addCleanup(lambda: __import__("shutil").rmtree(work, ignore_errors=True))
        pidfile = work / "gc.pid"

        script = (
            "import signal, subprocess, sys, time, pathlib\n"
            f"pidfile = pathlib.Path({str(pidfile)!r})\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "gc = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)'],\n"
            "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
            ")\n"
            "pidfile.write_text(str(gc.pid))\n"
            "time.sleep(120)\n"
        )
        argv = [sys.executable, "-c", script]
        with self.assertRaises(subprocess.TimeoutExpired):
            default_runner(argv, timeout=0.6)
        self.assertTrue(pidfile.is_file(), "grandchild never recorded its pid")
        gc_pid = int(pidfile.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                os.kill(gc_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail(f"grandchild pid {gc_pid} still alive after timeout reap")

    def test_sigint_reaps_grandchild_in_new_session(self) -> None:
        if os.name != "posix":
            self.skipTest("POSIX process groups only")
        repo_src = Path(__file__).resolve().parents[1] / "src"
        work = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-w11-2-sigint-")))
        self.addCleanup(lambda: __import__("shutil").rmtree(work, ignore_errors=True))
        pidfile = work / "gc.pid"
        inner_gc = (
            "import signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "time.sleep(30)\n"
        )
        wrapper_script = (
            "import signal, subprocess, sys, time, pathlib\n"
            f"pidfile = pathlib.Path({str(pidfile)!r})\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "gc = subprocess.Popen(\n"
            f"    [sys.executable, '-c', {inner_gc!r}],\n"
            "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
            ")\n"
            "pidfile.write_text(str(gc.pid))\n"
            "time.sleep(120)\n"
        )
        caller = work / "caller.py"
        caller.write_text(
            "import subprocess, sys\n"
            "from workro.exec_local_support import default_runner\n"
            f"argv = [sys.executable, '-c', {wrapper_script!r}]\n"
            "default_runner(argv, timeout=20)\n",
            encoding="utf-8",
        )
        env = {**os.environ, "PYTHONPATH": str(repo_src)}
        proc = subprocess.Popen(
            [sys.executable, str(caller)],
            env=env,
            cwd=str(work),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.addCleanup(lambda: proc.poll() is None and os.kill(proc.pid, signal.SIGKILL))
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if pidfile.is_file():
                break
            if proc.poll() is not None:
                self.fail(f"caller exited early with code {proc.returncode}")
            time.sleep(0.05)
        else:
            proc.kill()
            self.fail("grandchild pid was never recorded")
        os.kill(proc.pid, signal.SIGINT)
        proc.wait(timeout=15)
        gc_pid = int(pidfile.read_text(encoding="utf-8").strip())
        reap_deadline = time.monotonic() + 5.0
        while time.monotonic() < reap_deadline:
            try:
                os.kill(gc_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            os.kill(gc_pid, signal.SIGKILL)
            self.fail(f"grandchild pid {gc_pid} still alive after SIGINT reap")


class SpecFileWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-w11-2-spec-")
        self.addCleanup(tmp.cleanup)
        self.state_dir = Path(os.path.realpath(tmp.name))

    def test_spec_write_atomic_exclusive_fsync_and_0700_parent(self) -> None:
        dispatch = _minimal_dispatch()
        path = exec_local_support._write_spec_file(str(self.state_dir), dispatch)
        spec = Path(path)
        self.assertTrue(spec.is_file())
        self.assertEqual(spec.read_text(encoding="utf-8"), dispatch.spec_text)
        self.assertEqual(stat.S_IMODE(spec.stat().st_mode), 0o600)
        parent = spec.parent
        self.assertEqual(stat.S_IMODE(parent.stat().st_mode) & 0o777, 0o700)
        with self.assertRaises(ExecLocalError) as ctx:
            exec_local_support._write_spec_file(str(self.state_dir), dispatch)
        self.assertEqual(ctx.exception.code, "spec_file_already_exists")

    def test_spec_write_failure_leaves_no_destination_file(self) -> None:
        dispatch = _minimal_dispatch(task_id="task-fail", node_id="n-fail")
        parent_rel = os.path.dirname(
            exec_local_support._attempt_subpath(
                str(self.state_dir), "specs", dispatch, exec_local_support._spec_leaf(dispatch),
            ),
        )
        spec_path = self.state_dir / parent_rel / exec_local_support._spec_leaf(dispatch)

        with mock.patch(
            "workro.exec_local_support.os.fsync",
            side_effect=OSError(errno.EIO, "simulated fsync failure"),
        ):
            with self.assertRaises(OSError):
                exec_local_support._write_spec_file(str(self.state_dir), dispatch)
        self.assertFalse(os.path.lexists(spec_path))
        leftovers = list(spec_path.parent.glob(f".{spec_path.name}.tmp.*"))
        self.assertEqual(leftovers, [])


class LaunchGuardNofollowTests(unittest.TestCase):
    def test_launch_guard_open_uses_o_nofollow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(os.path.realpath(tmp)) / "cfg"
            cfg.mkdir(mode=0o700)
            seen: list[int] = []
            real_open = os.open
            nofollow = getattr(os, "O_NOFOLLOW", 0)

            def spy_open(path, flags, *args, **kwargs):
                seen.append(flags)
                return real_open(path, flags, *args, **kwargs)

            with mock.patch("os.open", side_effect=spy_open):
                with host_reservations.launch_guard(cfg):
                    pass
            self.assertTrue(seen)
            self.assertTrue(all(flags & nofollow for flags in seen if nofollow))


if __name__ == "__main__":
    unittest.main()