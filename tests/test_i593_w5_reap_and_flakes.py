"""Deterministic tests for W5-1 _reap_wait_pgrp hardening & process-group cleanup."""
from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from workro import remote_dispatch


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)
        self.sleeps: list = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, dt: float) -> None:
        if dt < 0:
            raise AssertionError(f"negative sleep duration: {dt}")
        self.sleeps.append(dt)
        self.now += dt


class ReapWaitPgrpUnitTests(unittest.TestCase):
    def test_keyboard_interrupt_during_sigterm_grace_escalates_to_sigkill_and_reraises(self) -> None:
        clock = _FakeClock()
        killpg_calls = []

        class FakeProc:
            pid = 42424

            def __init__(self) -> None:
                self.reaped = False

            def poll(self):
                return -signal.SIGKILL if self.reaped else None

            def wait(self, timeout=None):
                if timeout is None or timeout < 0:
                    raise AssertionError(f"invalid wait timeout: {timeout}")
                self.reaped = True
                return -signal.SIGKILL

        proc = FakeProc()
        group_alive = [True]

        def fake_killpg(pgid: int, sig: int) -> None:
            killpg_calls.append((pgid, sig))
            if sig == signal.SIGKILL:
                group_alive[0] = False
                return
            if not group_alive[0]:
                raise ProcessLookupError

        def interrupt_on_first_sleep(dt: float) -> None:
            clock.sleep(dt)
            raise KeyboardInterrupt("ctrl-c during SIGTERM grace")

        with patch.object(remote_dispatch.os, "killpg", side_effect=fake_killpg), \
                patch.object(remote_dispatch.os, "kill", side_effect=AssertionError("unexpected os.kill")), \
                patch.object(remote_dispatch.time, "monotonic", side_effect=clock.monotonic), \
                patch.object(remote_dispatch.time, "sleep", side_effect=interrupt_on_first_sleep):
            with self.assertRaises(KeyboardInterrupt):
                remote_dispatch._reap_wait_pgrp(proc, proc.pid, grace_s=0.5, reap_timeout_s=2.0)

        self.assertIn((proc.pid, signal.SIGTERM), killpg_calls)
        self.assertIn((proc.pid, signal.SIGKILL), killpg_calls)
        self.assertLess(
            killpg_calls.index((proc.pid, signal.SIGTERM)),
            killpg_calls.index((proc.pid, signal.SIGKILL)),
        )
        self.assertTrue(proc.reaped)

    def test_base_exception_during_sigterm_dispatch_still_escalates_to_sigkill(self) -> None:
        clock = _FakeClock()
        killpg_calls = []

        class FakeProc:
            pid = 42425
            reaped = False

            def poll(self):
                return -signal.SIGKILL if self.reaped else None

            def wait(self, timeout=None):
                self.reaped = True
                return -signal.SIGKILL

        proc = FakeProc()
        killed = [False]

        def fake_killpg(pgid: int, sig: int) -> None:
            killpg_calls.append((pgid, sig))
            if sig == signal.SIGTERM:
                raise remote_dispatch.WaitTerminated(143)
            if sig == signal.SIGKILL:
                killed[0] = True
                return
            if killed[0]:
                raise ProcessLookupError

        with patch.object(remote_dispatch.os, "killpg", side_effect=fake_killpg), \
                patch.object(remote_dispatch.time, "monotonic", side_effect=clock.monotonic), \
                patch.object(remote_dispatch.time, "sleep", side_effect=clock.sleep):
            with self.assertRaises(remote_dispatch.WaitTerminated):
                remote_dispatch._reap_wait_pgrp(proc, proc.pid, grace_s=0.5, reap_timeout_s=2.0)

        self.assertIn((proc.pid, signal.SIGKILL), killpg_calls)
        self.assertTrue(proc.reaped)

    def test_keyboard_interrupt_during_sigkill_wait_does_not_skip_sigkill_or_hang(self) -> None:
        clock = _FakeClock()
        killpg_calls = []
        wait_calls = []

        class FakeProc:
            pid = 42426

            def poll(self):
                return None

            def wait(self, timeout=None):
                wait_calls.append(timeout)
                raise KeyboardInterrupt("second ctrl-c inside wait")

        proc = FakeProc()

        def fake_killpg(pgid: int, sig: int) -> None:
            killpg_calls.append((pgid, sig))

        with patch.object(remote_dispatch.os, "killpg", side_effect=fake_killpg), \
                patch.object(remote_dispatch.time, "monotonic", side_effect=clock.monotonic), \
                patch.object(remote_dispatch.time, "sleep", side_effect=clock.sleep):
            with self.assertRaises(KeyboardInterrupt):
                remote_dispatch._reap_wait_pgrp(proc, proc.pid, grace_s=0.0, reap_timeout_s=2.0)

        self.assertEqual(killpg_calls, [(proc.pid, signal.SIGKILL)])
        self.assertEqual(len(wait_calls), 1)

    def test_permission_error_falls_back_to_os_kill_and_retries_until_missing(self) -> None:
        clock = _FakeClock()
        reap_timeout_s = 5.0
        killpg_calls = []
        kill_calls = []

        class FakeProc:
            pid = 42427

            def __init__(self) -> None:
                self.leader_killed = False

            def poll(self):
                return -signal.SIGKILL if self.leader_killed else None

            def wait(self, timeout=None):
                if timeout is None or timeout <= 0:
                    raise AssertionError(f"wait must have positive bounded timeout, got {timeout}")
                clock.now += min(timeout, 0.01)
                return -signal.SIGKILL

        proc = FakeProc()

        def fake_killpg(pgid: int, sig: int) -> None:
            killpg_calls.append(sig)
            if sig == signal.SIGTERM:
                raise PermissionError("macOS zombie pgrp EPERM on SIGTERM")
            if sig == 0:
                raise PermissionError("macOS zombie pgrp EPERM on probe")
            if killpg_calls.count(signal.SIGKILL) < 4:
                raise PermissionError("macOS zombie pgrp EPERM on SIGKILL")
            raise ProcessLookupError

        def fake_kill(pid: int, sig: int) -> None:
            kill_calls.append((pid, sig))
            if sig == signal.SIGKILL:
                proc.leader_killed = True

        wall_start = time.monotonic()
        with patch.object(remote_dispatch.os, "killpg", side_effect=fake_killpg), \
                patch.object(remote_dispatch.os, "kill", side_effect=fake_kill), \
                patch.object(remote_dispatch.time, "monotonic", side_effect=clock.monotonic), \
                patch.object(remote_dispatch.time, "sleep", side_effect=clock.sleep):
            remote_dispatch._reap_wait_pgrp(proc, proc.pid, grace_s=0.05, reap_timeout_s=reap_timeout_s)
        wall_elapsed = time.monotonic() - wall_start

        self.assertLess(wall_elapsed, 0.2)
        self.assertEqual(kill_calls, [(proc.pid, signal.SIGTERM), (proc.pid, signal.SIGKILL)])
        sigkill_idx = killpg_calls.index(signal.SIGKILL)
        kill_phase = killpg_calls[sigkill_idx:]
        k = signal.SIGKILL
        self.assertEqual(kill_phase, [k, 0, k, 0, k, 0, k])
        self.assertLess(clock.now - 1000.0, 0.05 + reap_timeout_s)

    def test_permission_error_persistent_obeys_reap_timeout_budget_without_doubling(self) -> None:
        for grace_s, reap_timeout_s in ((0.0, 1.0), (0.3, 1.0)):
            with self.subTest(grace_s=grace_s, reap_timeout_s=reap_timeout_s):
                clock = _FakeClock()
                kill_calls = []
                wait_timeouts = []

                class StubbornProc:
                    pid = 42428

                    def poll(self):
                        return None

                    def wait(self, timeout=None):
                        if timeout is None or timeout <= 0 or timeout > reap_timeout_s + 1e-9:
                            raise AssertionError(f"unbounded or oversized wait timeout: {timeout}")
                        wait_timeouts.append(timeout)
                        clock.now += timeout
                        raise subprocess.TimeoutExpired("proc", timeout)

                def fake_killpg(pgid: int, sig: int) -> None:
                    raise PermissionError("persistent EPERM")

                def fake_kill(pid: int, sig: int) -> None:
                    kill_calls.append((pid, sig))
                    raise PermissionError("persistent EPERM on leader")

                wall_start = time.monotonic()
                with patch.object(remote_dispatch.os, "killpg", side_effect=fake_killpg), \
                        patch.object(remote_dispatch.os, "kill", side_effect=fake_kill), \
                        patch.object(remote_dispatch.time, "monotonic", side_effect=clock.monotonic), \
                        patch.object(remote_dispatch.time, "sleep", side_effect=clock.sleep):
                    remote_dispatch._reap_wait_pgrp(
                        StubbornProc(), 42428, grace_s=grace_s, reap_timeout_s=reap_timeout_s
                    )
                wall_elapsed = time.monotonic() - wall_start
                fake_elapsed = clock.now - 1000.0
                expected_budget = grace_s + reap_timeout_s

                self.assertLess(wall_elapsed, 0.2)
                self.assertGreaterEqual(fake_elapsed, expected_budget - 1e-6)
                self.assertLessEqual(fake_elapsed, expected_budget + 1e-6)
                self.assertTrue(wait_timeouts)
                self.assertTrue(any(sig == signal.SIGKILL for _, sig in kill_calls))

    def test_run_wait_keyboard_interrupt_mid_wait_still_reaps_process_group(self) -> None:
        reaped = []

        class FakeStream:
            def close(self) -> None:
                pass

        class FakePopen:
            pid = 42429

            def __init__(self, *args, **kwargs) -> None:
                self.stdout = FakeStream()
                self.stderr = FakeStream()
                self.returncode = None

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                self.returncode = -signal.SIGKILL
                return self.returncode

        class FakeSelector:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def register(self, fileobj, events):
                pass

            def get_map(self):
                return {1: True}

            def select(self, timeout=None):
                raise KeyboardInterrupt("mid-wait ctrl-c")

        def record_reap(proc, pgid, *args, **kwargs):
            reaped.append((proc.pid, pgid))
            proc.returncode = -signal.SIGKILL

        with patch.object(remote_dispatch.subprocess, "Popen", FakePopen), \
                patch.object(remote_dispatch.selectors, "DefaultSelector", FakeSelector), \
                patch.object(remote_dispatch, "_reap_wait_pgrp", side_effect=record_reap):
            with self.assertRaises(KeyboardInterrupt):
                remote_dispatch._run_wait(["true"], 5.0, None)

        self.assertEqual(reaped, [(42429, 42429)])


@unittest.skipUnless(os.name == "posix", "POSIX process groups required")
class ReapWaitPgrpRealSubprocessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="w5-reap-")
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(os.path.realpath(self._td.name))

    @staticmethod
    def _is_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        cp = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], text=True, capture_output=True, check=False)
        state = cp.stdout.strip()
        return cp.returncode == 0 and bool(state) and not state.startswith("Z")

    @staticmethod
    def _live_pgrp_members(pgid: int) -> list:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return []
        except PermissionError:
            pass
        cp = subprocess.run(
            ["ps", "-e", "-o", "pid=", "-o", "pgid=", "-o", "stat="],
            text=True,
            capture_output=True,
            check=True,
        )
        members = []
        for line in cp.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
                pid, p_pgid, stat = int(parts[0]), int(parts[1]), parts[2]
                if p_pgid == pgid and not stat.startswith("Z"):
                    members.append(pid)
        return members

    def _force_cleanup_pids(self, pgid: int, pids: list) -> None:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass

    def _wait_for_marker_pids(self, marker: Path, proc: subprocess.Popen, count: int) -> list:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if marker.exists():
                parts = marker.read_text(encoding="utf-8").split()
                if len(parts) == count:
                    return [int(tok) for tok in parts]
            if proc.poll() is not None and not marker.exists():
                self.fail(f"helper leader exited early with rc={proc.returncode}")
            time.sleep(0.01)
        self.fail("timed out waiting for subprocess marker")

    def _assert_zero_orphans(self, pgid: int, pids: list) -> None:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if not any(self._is_alive(pid) for pid in pids) and self._live_pgrp_members(pgid) == []:
                return
            time.sleep(0.01)
        still_alive = [pid for pid in pids if self._is_alive(pid)]
        self.assertEqual(still_alive, [], f"orphan processes still alive: {still_alive}")
        self.assertEqual(self._live_pgrp_members(pgid), [])

    def _spawn_leader_and_sigterm_ignoring_grandchild(self, *, leader_exits: bool):
        marker = self.tmp / ("pids-exit" if leader_exits else "pids-stay")
        grandchild_ready = self.tmp / ("gc-ready-exit" if leader_exits else "gc-ready-stay")
        grandchild_code = (
            "import os, pathlib, signal, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "p = pathlib.Path(sys.argv[1])\n"
            "tmp = p.with_suffix('.tmp')\n"
            "tmp.write_text(str(os.getpid()), encoding='utf-8')\n"
            "os.replace(tmp, p)\n"
            "time.sleep(30)\n"
        )
        leader_code = (
            "import os, pathlib, signal, subprocess, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "gc = subprocess.Popen(\n"
            "    [sys.executable, '-c', sys.argv[1], sys.argv[2]],\n"
            "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
            ")\n"
            "gc_ready = pathlib.Path(sys.argv[2])\n"
            "dl = time.monotonic() + 10.0\n"
            "while not gc_ready.exists() and time.monotonic() < dl:\n"
            "    time.sleep(0.005)\n"
            "m = pathlib.Path(sys.argv[3])\n"
            "tmp = m.with_suffix('.tmp')\n"
            "tmp.write_text(f'{os.getpid()} {gc.pid}', encoding='utf-8')\n"
            "os.replace(tmp, m)\n"
            + ("sys.exit(0)\n" if leader_exits else "time.sleep(30)\n")
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", leader_code, grandchild_code, str(grandchild_ready), str(marker)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.addCleanup(self._force_cleanup_pids, proc.pid, [proc.pid])
        leader_pid, gc_pid = self._wait_for_marker_pids(marker, proc, 2)
        self.addCleanup(self._force_cleanup_pids, proc.pid, [leader_pid, gc_pid])
        self.assertEqual(leader_pid, proc.pid)
        return proc, leader_pid, gc_pid

    def test_real_pgrp_cleanup_kills_sigterm_ignoring_grandchild_and_leaves_zero_orphans(self) -> None:
        proc, leader_pid, gc_pid = self._spawn_leader_and_sigterm_ignoring_grandchild(leader_exits=False)
        self.assertTrue(self._is_alive(leader_pid))
        self.assertTrue(self._is_alive(gc_pid))

        remote_dispatch._reap_wait_pgrp(proc, proc.pid, grace_s=0.05, reap_timeout_s=2.0)

        self.assertIsNotNone(proc.poll())
        self._assert_zero_orphans(proc.pid, [leader_pid, gc_pid])

    def test_real_pgrp_cleanup_after_leader_exit_leaves_zero_orphan_descendants(self) -> None:
        proc, leader_pid, gc_pid = self._spawn_leader_and_sigterm_ignoring_grandchild(leader_exits=True)
        self.assertEqual(proc.wait(timeout=10), 0)
        self.assertTrue(self._is_alive(gc_pid), "grandchild should still be alive before reap")

        remote_dispatch._reap_wait_pgrp(proc, proc.pid, grace_s=0.05, reap_timeout_s=2.0)

        self._assert_zero_orphans(proc.pid, [leader_pid, gc_pid])

    def test_real_pgrp_keyboard_interrupt_during_grace_still_sigkills_all_descendants(self) -> None:
        proc, leader_pid, gc_pid = self._spawn_leader_and_sigterm_ignoring_grandchild(leader_exits=False)
        real_sleep = time.sleep
        fired = [False]

        def interrupt_once(dt: float) -> None:
            if not fired[0]:
                fired[0] = True
                raise KeyboardInterrupt("injected during SIGTERM grace")
            real_sleep(dt)

        with patch.object(remote_dispatch.time, "sleep", side_effect=interrupt_once):
            with self.assertRaises(KeyboardInterrupt):
                remote_dispatch._reap_wait_pgrp(proc, proc.pid, grace_s=0.5, reap_timeout_s=2.0)

        self.assertTrue(fired[0])
        self.assertIsNotNone(proc.poll())
        self._assert_zero_orphans(proc.pid, [leader_pid, gc_pid])


if __name__ == "__main__":
    unittest.main()
