"""Acceptance and boundary tests for workro.slots (Issue 309, part A)."""

from __future__ import annotations

import fcntl
import gc
import inspect
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from typing import Any, Dict, List, Optional, Tuple

from tests import config_test_dir
from workro import host_reservations
from workro import slots
from workro.exec_local_support import default_runner
from workro.slots import (
    SlotCaps,
    SlotError,
    SlotRefused,
    SlotSnapshot,
    capacity_dir,
    load_caps,
    slot_path,
    snapshot,
    take,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"


def _subproc_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    parts = [str(_SRC_DIR)]
    if existing:
        parts.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    if extra:
        env.update(extra)
    return env


def _spawn_holder(
    cfg_dir: Path,
    *,
    key: str,
    placement: str,
    lane: str,
    plane: Optional[str] = None,
    caps: Optional[SlotCaps] = None,
    extra_env: Optional[Dict[str, str]] = None,
    use_env_config: bool = False,
    umask: Optional[int] = None,
) -> subprocess.Popen[str]:
    """Spawn a real child process that takes a slot, reports JSON on stdout, and waits on stdin."""
    payload = {
        "cfg": None if use_env_config else str(cfg_dir),
        "key": key,
        "placement": placement,
        "lane": lane,
        "plane": plane,
        "umask": umask,
        "caps": None if caps is None else {
            "total": caps.total,
            "placement": dict(caps.placement),
            "lane": dict(caps.lane),
            "plane": dict(caps.plane),
        },
    }
    script = (
        "import json, os, sys\n"
        "from workro import slots\n"
        "p = json.loads(sys.argv[1])\n"
        "if p['umask'] is not None:\n"
        "    os.umask(p['umask'])\n"
        "caps = None if p['caps'] is None else slots.SlotCaps(**p['caps'])\n"
        "try:\n"
        "    with slots.take(p['key'], placement=p['placement'], lane=p['lane'], "
        "plane=p['plane'], caps=caps, config_dir=p['cfg']) as slot:\n"
        "        fd = slot.dup_fd()\n"
        "        try:\n"
        "            print(json.dumps({'status': 'taken', 'path': str(slot.path), 'fd': fd}), flush=True)\n"
        "        finally:\n"
        "            os.close(fd)\n"
        "        sys.stdin.readline()\n"
        "except slots.SlotRefused as exc:\n"
        "    print(json.dumps({'status': 'refused', 'code': exc.code, 'cap_kind': exc.cap_kind, "
        "'cap_target': exc.cap_target, 'cap': exc.cap, 'current': exc.current, 'message': str(exc)}), flush=True)\n"
    )
    env = _subproc_env(extra_env)
    if use_env_config:
        env["WORKRO_CONFIG_DIR"] = str(cfg_dir)
    return subprocess.Popen(
        [sys.executable, "-B", "-c", script, json.dumps(payload)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


def _read_json_line(proc: subprocess.Popen[str]) -> Dict[str, Any]:
    assert proc.stdout is not None
    line = proc.stdout.readline()
    if not line:
        err = proc.stderr.read() if proc.stderr is not None else ""
        raise AssertionError(f"subprocess exited without output (rc={proc.poll()}): {err!r}")
    return json.loads(line)


def _cleanup_proc(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is None:
        try:
            os.kill(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        pass
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _attempt_take(cfg: Path) -> str:
    script = (
        "import sys\n"
        "from workro import slots\n"
        "slots.DEFAULT_LOCK_TIMEOUT_S = 0.0\n"
        "try:\n"
        "    with slots.take('contender:1', placement='local', lane='lane-a',\n"
        "                    caps=slots.SlotCaps(total=1), config_dir=sys.argv[1]):\n"
        "        print('taken')\n"
        "except slots.SlotError as exc:\n"
        "    print(exc.code)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script, str(cfg)],
        env=_subproc_env(), capture_output=True, text=True, timeout=5, check=True,
    )
    return proc.stdout.strip()


def _run_concurrent_takers(
    cfg_dir: Path,
    specs: List[Dict[str, Any]],
    *,
    while_held: Optional[Any] = None,
) -> Tuple[List[Dict[str, Any]], SlotSnapshot]:
    """Race N separate processes into slots.take() and snapshot while winners still hold locks."""
    script = (
        "import json, sys\n"
        "from workro import slots\n"
        "p = json.loads(sys.argv[1])\n"
        "caps = slots.SlotCaps(**p['caps'])\n"
        "print('ready', flush=True)\n"
        "if sys.stdin.readline().strip() != 'go':\n"
        "    sys.exit(2)\n"
        "try:\n"
        "    with slots.take(p['key'], placement=p['placement'], lane=p['lane'], "
        "plane=p['plane'], caps=caps, config_dir=p['cfg']) as slot:\n"
        "        print(json.dumps({'status': 'taken', 'key': p['key']}), flush=True)\n"
        "        sys.stdin.readline()\n"
        "except slots.SlotRefused as exc:\n"
        "    print(json.dumps({'status': 'refused', 'key': p['key'], 'code': exc.code, "
        "'cap_kind': exc.cap_kind, 'cap_target': exc.cap_target, 'cap': exc.cap, "
        "'current': exc.current, 'message': str(exc)}), flush=True)\n"
    )
    env = _subproc_env()
    procs: List[subprocess.Popen[str]] = []
    try:
        for spec in specs:
            payload = dict(spec, cfg=str(cfg_dir))
            proc = subprocess.Popen(
                [sys.executable, "-B", "-c", script, json.dumps(payload)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            procs.append(proc)

        for proc in procs:
            assert proc.stdout is not None
            ready = proc.stdout.readline().strip()
            if ready != "ready":
                err = proc.stderr.read() if proc.stderr is not None else ""
                raise AssertionError(f"worker failed to start: {ready!r} stderr={err!r}")

        for proc in procs:
            assert proc.stdin is not None
            proc.stdin.write("go\n")
            proc.stdin.flush()

        results = [_read_json_line(proc) for proc in procs]
        live_snap = snapshot(config_dir=cfg_dir)
        if while_held is not None:
            while_held(live_snap)

        for proc, res in zip(procs, results):
            if res["status"] == "taken" and proc.stdin is not None:
                proc.stdin.write("release\n")
                proc.stdin.flush()

        for proc in procs:
            proc.wait(timeout=5.0)
        return results, live_snap
    finally:
        for proc in procs:
            _cleanup_proc(proc)


class TestSlotsAcceptance(unittest.TestCase):
    """Acceptance criteria A1-A6 and invariants 1-4 for workro.slots."""

    def test_a1_child_holder_stays_counted_without_timeout(self) -> None:
        # No timeout, TTL, expiry, deadline, heartbeat, PID, or state_dir parameters on the slot API.
        forbidden_fragments = ("timeout", "ttl", "expire", "deadline", "heartbeat", "pid", "now", "state_dir")
        for fn in (take, snapshot, load_caps, capacity_dir, slot_path, slots.Slot.__init__):
            params = list(inspect.signature(fn).parameters)
            for name in params:
                low = name.lower()
                for bad in forbidden_fragments:
                    self.assertNotIn(bad, low, f"{fn.__qualname__} unexpectedly exposes parameter {name!r}")

        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            caps = SlotCaps(total=2, plane={"local": 2})

            child: Optional[subprocess.Popen[str]] = None
            grandchild_pid: Optional[int] = None
            try:
                # 1. Direct pass_fds handoff via Popen: parent exits take context while child lives.
                with take(
                    "task-a1:n1:1:f1",
                    placement="local",
                    lane="local_orca_worker",
                    plane="local",
                    caps=caps,
                    config_dir=cfg,
                ) as slot:
                    # Global host lock must NOT be held while the slot is held.
                    lock_fd = os.open(host_reservations.lock_path(cfg), os.O_RDWR)
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    finally:
                        os.close(lock_fd)

                    fd = slot.dup_fd()
                    try:
                        child = subprocess.Popen(
                            [sys.executable, "-B", "-c", "import sys, time; print('up', flush=True); time.sleep(30)"],
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            pass_fds=(fd,),
                        )
                    finally:
                        os.close(fd)
                    assert child.stdout is not None
                    self.assertEqual(child.stdout.readline().strip(), "up")

                # Parent FD is closed, child still lives -> stays counted across a real sleep.
                time.sleep(0.35)
                snap = snapshot(config_dir=cfg)
                self.assertEqual(snap.total, 1)
                self.assertEqual(snap.placement, {"local": 1})
                self.assertEqual(snap.lane, {"local_orca_worker": 1})
                self.assertEqual(snap.plane, {"local": 1})
                self.assertEqual(snap.keys, frozenset({"task-a1:n1:1:f1"}))

                # 2. Handoff via exec_local_support.default_runner(pass_fds=...) to a surviving grandchild.
                launcher_code = (
                    "import os, subprocess, sys\n"
                    "fd = int(sys.argv[1])\n"
                    "p = subprocess.Popen("
                    "[sys.executable, '-B', '-c', 'import time; time.sleep(30)'], "
                    "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
                    "pass_fds=(fd,), start_new_session=True)\n"
                    "print(p.pid, flush=True)\n"
                )
                with take(
                    "task-a1:n2:1:f1",
                    placement="local",
                    lane="local_audit",
                    plane="local",
                    caps=caps,
                    config_dir=cfg,
                ) as slot2:
                    fd = slot2.dup_fd()
                    try:
                        res = default_runner(
                            [sys.executable, "-B", "-c", launcher_code, str(fd)],
                            pass_fds=(fd,),
                        )
                    finally:
                        os.close(fd)
                    self.assertEqual(res.returncode, 0, res.stderr)
                    grandchild_pid = int(res.stdout.strip())

                time.sleep(0.25)
                snap2 = snapshot(config_dir=cfg)
                self.assertEqual(snap2.total, 2)
                self.assertEqual(snap2.lane, {"local_audit": 1, "local_orca_worker": 1})
                self.assertEqual(snap2.keys, frozenset({"task-a1:n1:1:f1", "task-a1:n2:1:f1"}))
            finally:
                if child is not None:
                    _cleanup_proc(child)
                if grandchild_pid is not None:
                    try:
                        os.kill(grandchild_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        try:
                            os.kill(grandchild_pid, 0)
                        except ProcessLookupError:
                            break
                        time.sleep(0.02)

            # Once both holders are dead, snapshot drops immediately to zero.
            self.assertEqual(snapshot(config_dir=cfg), SlotSnapshot(0, {}, {}, {}, frozenset()))

    def test_a2_sigkill_holder_retake_counts_once_and_live_duplicate_refused(self) -> None:
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            caps = SlotCaps(total=4, placement={"remote-a": 4}, lane={"lane-r1": 4}, plane={"remote": 4})
            key = "task-a2:node-1:1:f7"

            proc1 = _spawn_holder(cfg, key=key, placement="remote-a", lane="lane-r1", plane="remote", caps=caps)
            proc2: Optional[subprocess.Popen[str]] = None
            proc3: Optional[subprocess.Popen[str]] = None
            try:
                r1 = _read_json_line(proc1)
                self.assertEqual(r1["status"], "taken", r1)
                self.assertEqual(snapshot(config_dir=cfg).total, 1)

                # While original holder lives, duplicate take for the same key is refused.
                with self.assertRaises(SlotRefused) as dup1:
                    take(key, placement="remote-a", lane="lane-r1", plane="remote", caps=caps, config_dir=cfg)
                self.assertEqual(dup1.exception.code, "slot_already_held")
                self.assertEqual(snapshot(config_dir=cfg).total, 1)

                # Kill original holder with SIGKILL.
                os.kill(proc1.pid, signal.SIGKILL)
                proc1.wait(timeout=5.0)
                self.assertEqual(snapshot(config_dir=cfg).total, 0)

                # Re-take same fenced key in a new process -> succeeds and counts exactly once.
                proc2 = _spawn_holder(cfg, key=key, placement="remote-a", lane="lane-r1", plane="remote", caps=caps)
                r2 = _read_json_line(proc2)
                self.assertEqual(r2["status"], "taken", r2)
                snap = snapshot(config_dir=cfg)
                self.assertEqual(snap.total, 1)
                self.assertEqual(snap.placement, {"remote-a": 1})
                self.assertEqual(snap.lane, {"lane-r1": 1})
                self.assertEqual(snap.plane, {"remote": 1})
                self.assertEqual(snap.keys, frozenset({key}))

                # Second re-take while proc2 lives is refused (both in-process and cross-process).
                with self.assertRaises(SlotRefused) as dup2:
                    take(key, placement="remote-a", lane="lane-r1", plane="remote", caps=caps, config_dir=cfg)
                self.assertEqual(dup2.exception.code, "slot_already_held")

                proc3 = _spawn_holder(cfg, key=key, placement="remote-a", lane="lane-r1", plane="remote", caps=caps)
                r3 = _read_json_line(proc3)
                self.assertEqual(r3["status"], "refused", r3)
                self.assertEqual(r3["code"], "slot_already_held")
                proc3.wait(timeout=5.0)

                self.assertEqual(snapshot(config_dir=cfg).total, 1)
            finally:
                _cleanup_proc(proc1)
                if proc2 is not None:
                    _cleanup_proc(proc2)
                if proc3 is not None:
                    _cleanup_proc(proc3)

            self.assertEqual(snapshot(config_dir=cfg).total, 0)

    def test_a3_exception_and_sigkill_before_launch_leave_snapshot_unchanged(self) -> None:
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            caps = SlotCaps(total=2, plane={"local": 2})

            # Hold one baseline slot so we prove snapshot returns to the exact prior state.
            with take(
                "task-a3:baseline:1:f1",
                placement="local",
                lane="local_orca_worker",
                plane="local",
                caps=caps,
                config_dir=cfg,
            ):
                before = snapshot(config_dir=cfg)
                self.assertEqual(before.total, 1)

                # 1. Exception inside take context after lock is acquired.
                exc_key = "task-a3:exc:1:f1"
                with self.assertRaisesRegex(RuntimeError, "boom before launch"):
                    with take(
                        exc_key,
                        placement="local",
                        lane="local_audit",
                        plane="local",
                        caps=caps,
                        config_dir=cfg,
                    ):
                        self.assertEqual(snapshot(config_dir=cfg).total, 2)
                        raise RuntimeError("boom before launch")

                self.assertEqual(snapshot(config_dir=cfg), before)
                # Later take for the same key is not blocked.
                with take(
                    exc_key,
                    placement="local",
                    lane="local_audit",
                    plane="local",
                    caps=caps,
                    config_dir=cfg,
                ):
                    self.assertEqual(snapshot(config_dir=cfg).total, 2)
                self.assertEqual(snapshot(config_dir=cfg), before)

                # 2. SIGKILL of taker process after lock is taken, before launch boundary.
                kill_key = "task-a3:killed:1:f1"
                taker = _spawn_holder(
                    cfg,
                    key=kill_key,
                    placement="local",
                    lane="local_audit",
                    plane="local",
                    caps=caps,
                )
                try:
                    taken = _read_json_line(taker)
                    self.assertEqual(taken["status"], "taken", taken)
                    self.assertEqual(snapshot(config_dir=cfg).total, 2)
                    os.kill(taker.pid, signal.SIGKILL)
                    taker.wait(timeout=5.0)
                finally:
                    _cleanup_proc(taker)

                self.assertEqual(snapshot(config_dir=cfg), before)
                with take(
                    kill_key,
                    placement="local",
                    lane="local_audit",
                    plane="local",
                    caps=caps,
                    config_dir=cfg,
                ):
                    self.assertEqual(snapshot(config_dir=cfg).total, 2)
                self.assertEqual(snapshot(config_dir=cfg), before)

    def test_a4_killed_waiting_dispatcher_leaves_nothing_blocking_or_counted(self) -> None:
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            caps = SlotCaps(total=1, placement={"local": 1}, lane={"local_orca_worker": 1}, plane={"local": 1})
            old_key = "task-a4:waiter:1:f1"

            dispatcher = _spawn_holder(
                cfg,
                key=old_key,
                placement="local",
                lane="local_orca_worker",
                plane="local",
                caps=caps,
            )
            try:
                info = _read_json_line(dispatcher)
                self.assertEqual(info["status"], "taken", info)
                stale_file = Path(info["path"])
                self.assertTrue(stale_file.is_file())

                # While dispatcher waits, cap=1 refuses another taker.
                with self.assertRaises(SlotRefused) as blocked:
                    take(
                        "task-a4:next:1:f1",
                        placement="local",
                        lane="local_orca_worker",
                        plane="local",
                        caps=caps,
                        config_dir=cfg,
                    )
                self.assertEqual(blocked.exception.code, "total_cap_reached")

                # Kill the waiting dispatcher with SIGKILL.
                os.kill(dispatcher.pid, signal.SIGKILL)
                dispatcher.wait(timeout=5.0)
            finally:
                _cleanup_proc(dispatcher)

            # Snapshot immediately stops counting the killed dispatcher's slot.
            self.assertEqual(snapshot(config_dir=cfg), SlotSnapshot(0, {}, {}, {}, frozenset()))

            # A new take with a different key succeeds and removes the dead dispatcher's stale file.
            with take(
                "task-a4:next:1:f1",
                placement="local",
                lane="local_orca_worker",
                plane="local",
                caps=caps,
                config_dir=cfg,
            ):
                self.assertFalse(stale_file.exists())
                snap = snapshot(config_dir=cfg)
                self.assertEqual(snap.total, 1)
                self.assertEqual(snap.keys, frozenset({"task-a4:next:1:f1"}))

            # Re-taking the old key also succeeds cleanly.
            with take(
                old_key,
                placement="local",
                lane="local_orca_worker",
                plane="local",
                caps=caps,
                config_dir=cfg,
            ):
                self.assertEqual(snapshot(config_dir=cfg).keys, frozenset({old_key}))

    def test_a5_concurrent_caps_total_placement_lane_plane(self) -> None:
        # 1. Total cap = N (N=3, 4 concurrent processes across distinct placements/lanes/planes).
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            caps = {"total": 3, "placement": {}, "lane": {}, "plane": {}}
            specs = [
                {"key": f"task-a5-tot:{plane}:1:f1", "placement": plane, "lane": f"lane-{plane}", "plane": plane,
                 "caps": caps}
                for plane in ("local", "remote", "cloud", "vm")
            ]
            results, live_snap = _run_concurrent_takers(cfg, specs)
            taken = [r for r in results if r["status"] == "taken"]
            refused = [r for r in results if r["status"] == "refused"]
            self.assertEqual(len(taken), 3, results)
            self.assertEqual(len(refused), 1, results)
            self.assertEqual(live_snap.total, 3)
            self.assertEqual(refused[0]["code"], "total_cap_reached")
            self.assertEqual(refused[0]["cap_kind"], "total")
            self.assertEqual(refused[0]["cap"], 3)
            self.assertIn("total", refused[0]["message"])

        # 2. Placement cap = N (N=2, 3 concurrent processes on one placement, higher total/plane/lane caps).
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            caps = {"total": 10, "placement": {"remote-a": 2}, "lane": {}, "plane": {"remote": 10}}
            specs = [
                {"key": f"task-a5-pl:{i}:1:f1", "placement": "remote-a", "lane": f"lane-r-{i}", "plane": "remote", "caps": caps}
                for i in range(3)
            ]

            def _check_other_placement(_snap: SlotSnapshot) -> None:
                with take(
                    "task-a5-pl:other:1:f1",
                    placement="remote-b",
                    lane="lane-other",
                    plane="remote",
                    caps=SlotCaps(**caps),
                    config_dir=cfg,
                ):
                    self.assertEqual(snapshot(config_dir=cfg).placement, {"remote-a": 2, "remote-b": 1})

            results, live_snap = _run_concurrent_takers(cfg, specs, while_held=_check_other_placement)
            taken = [r for r in results if r["status"] == "taken"]
            refused = [r for r in results if r["status"] == "refused"]
            self.assertEqual(len(taken), 2, results)
            self.assertEqual(len(refused), 1, results)
            self.assertEqual(live_snap.total, 2)
            self.assertEqual(live_snap.placement, {"remote-a": 2})
            self.assertEqual(refused[0]["code"], "placement_cap_reached")
            self.assertEqual(refused[0]["cap_kind"], "placement")
            self.assertEqual(refused[0]["cap_target"], "remote-a")
            self.assertEqual(refused[0]["cap"], 2)
            self.assertIn("placement", refused[0]["message"])
            self.assertIn("remote-a", refused[0]["message"])

        # 3. Lane cap = N (N=2, 3 concurrent processes on one lane, higher total/plane/placement caps).
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            caps = {"total": 10, "placement": {"remote-a": 10}, "lane": {"lane-alpha": 2}, "plane": {"remote": 10}}
            specs = [
                {"key": f"task-a5-ln:{i}:1:f1", "placement": "remote-a", "lane": "lane-alpha", "plane": "remote", "caps": caps}
                for i in range(3)
            ]

            def _check_other_lane(_snap: SlotSnapshot) -> None:
                with take(
                    "task-a5-ln:other:1:f1",
                    placement="remote-a",
                    lane="lane-beta",
                    plane="remote",
                    caps=SlotCaps(**caps),
                    config_dir=cfg,
                ):
                    self.assertEqual(snapshot(config_dir=cfg).lane, {"lane-alpha": 2, "lane-beta": 1})

            results, live_snap = _run_concurrent_takers(cfg, specs, while_held=_check_other_lane)
            taken = [r for r in results if r["status"] == "taken"]
            refused = [r for r in results if r["status"] == "refused"]
            self.assertEqual(len(taken), 2, results)
            self.assertEqual(len(refused), 1, results)
            self.assertEqual(live_snap.total, 2)
            self.assertEqual(live_snap.lane, {"lane-alpha": 2})
            self.assertEqual(refused[0]["code"], "lane_cap_reached")
            self.assertEqual(refused[0]["cap_kind"], "lane")
            self.assertEqual(refused[0]["cap_target"], "lane-alpha")
            self.assertEqual(refused[0]["cap"], 2)
            self.assertIn("lane", refused[0]["message"])
            self.assertIn("lane-alpha", refused[0]["message"])

        # 4. Plane cap = N (N=2, 3 concurrent processes across distinct placements/lanes on one plane).
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            caps = {"total": 10, "placement": {}, "lane": {}, "plane": {"cloud": 2}}
            specs = [
                {"key": f"task-a5-pn:{i}:1:f1", "placement": f"cloud-p{i}", "lane": f"cloud-l{i}", "plane": "cloud", "caps": caps}
                for i in range(3)
            ]

            def _check_other_plane(_snap: SlotSnapshot) -> None:
                with take(
                    "task-a5-pn:other:1:f1",
                    placement="vm-p0",
                    lane="vm-l0",
                    plane="vm",
                    caps=SlotCaps(**caps),
                    config_dir=cfg,
                ):
                    self.assertEqual(snapshot(config_dir=cfg).plane, {"cloud": 2, "vm": 1})

            results, live_snap = _run_concurrent_takers(cfg, specs, while_held=_check_other_plane)
            taken = [r for r in results if r["status"] == "taken"]
            refused = [r for r in results if r["status"] == "refused"]
            self.assertEqual(len(taken), 2, results)
            self.assertEqual(len(refused), 1, results)
            self.assertEqual(live_snap.total, 2)
            self.assertEqual(live_snap.plane, {"cloud": 2})
            self.assertEqual(refused[0]["code"], "plane_cap_reached")
            self.assertEqual(refused[0]["cap_kind"], "plane")
            self.assertEqual(refused[0]["cap_target"], "cloud")
            self.assertEqual(refused[0]["cap"], 2)
            self.assertIn("plane", refused[0]["message"])
            self.assertIn("cloud", refused[0]["message"])

    def test_a6_stale_slot_file_uncounted_and_does_not_block_take(self) -> None:
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cap_dir = capacity_dir(cfg)
            cfg.mkdir(mode=0o700)
            cap_dir.mkdir(mode=0o700)

            target_key = "task-a6:node-1:1:f1"
            other_key = "task-a6:node-2:1:f1"

            stale_same = slot_path(target_key, config_dir=cfg)
            stale_same.write_text(
                json.dumps({"key": target_key, "placement": "local", "lane": "local_orca_worker", "plane": "local"}) + "\n",
                encoding="utf-8",
            )
            stale_other = slot_path(other_key, config_dir=cfg)
            stale_other.write_text(
                json.dumps({"key": other_key, "placement": "local", "lane": "local_orca_worker", "plane": "local"}) + "\n",
                encoding="utf-8",
            )
            stale_corrupt = cap_dir / "corrupt-stale.slot"
            stale_corrupt.write_text("{truncated", encoding="utf-8")
            for stale in (stale_same, stale_other, stale_corrupt):
                stale.chmod(0o600)

            # Stale files with no lock holder must not be counted, and snapshot does not sweep them.
            self.assertEqual(snapshot(config_dir=cfg), SlotSnapshot(0, {}, {}, {}, frozenset()))
            self.assertTrue(stale_same.exists())
            self.assertTrue(stale_other.exists())
            self.assertTrue(stale_corrupt.exists())

            # Taking with cap=1 for the exact same key succeeds and prunes stale unlocked files.
            with take(
                target_key,
                placement="local",
                lane="local_orca_worker",
                plane="local",
                caps=SlotCaps(total=1, placement={"local": 1}, lane={"local_orca_worker": 1}, plane={"local": 1}),
                config_dir=cfg,
            ):
                self.assertFalse(stale_other.exists())
                self.assertFalse(stale_corrupt.exists())
                snap = snapshot(config_dir=cfg)
                self.assertEqual(snap.total, 1)
                self.assertEqual(snap.keys, frozenset({target_key}))


class TestSlotsInvariantsAndBoundaries(unittest.TestCase):
    """Cross-run sharing, limits.json caps, resumed run re-take, and fail-closed checks."""

    def test_shared_capacity_dir_independent_of_state_dir(self) -> None:
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir(mode=0o700)
            state_a = root / "state-run-a"
            state_b = root / "state-run-b"
            state_a.mkdir()
            state_b.mkdir()
            caps = SlotCaps(total=1, plane={"local": 1})

            p1 = _spawn_holder(
                cfg,
                key="run-a:n1:1:f1",
                placement="local",
                lane="local_orca_worker",
                plane="local",
                caps=caps,
                extra_env={"WORKRO_STATE_DIR": str(state_a)},
                use_env_config=True,
            )
            p2: Optional[subprocess.Popen[str]] = None
            try:
                r1 = _read_json_line(p1)
                self.assertEqual(r1["status"], "taken", r1)
                self.assertEqual(Path(r1["path"]).parent, capacity_dir(cfg))

                # Second run with a completely different WORKRO_STATE_DIR shares the same cap.
                p2 = _spawn_holder(
                    cfg,
                    key="run-b:n1:1:f1",
                    placement="local",
                    lane="local_orca_worker",
                    plane="local",
                    caps=caps,
                    extra_env={"WORKRO_STATE_DIR": str(state_b)},
                    use_env_config=True,
                )
                r2 = _read_json_line(p2)
                self.assertEqual(r2["status"], "refused", r2)
                self.assertEqual(r2["code"], "total_cap_reached")
                p2.wait(timeout=5.0)
                self.assertEqual(list(state_a.iterdir()), [])
                self.assertEqual(list(state_b.iterdir()), [])
            finally:
                _cleanup_proc(p1)
                if p2 is not None:
                    _cleanup_proc(p2)

    def test_resumed_run_retakes_multiple_inflight_dispatches_once_each(self) -> None:
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            caps = SlotCaps(total=2, plane={"remote": 2})

            p1 = _spawn_holder(cfg, key="resume:n1:1:f1", placement="remote-a", lane="lane-r1", plane="remote", caps=caps)
            p2 = _spawn_holder(cfg, key="resume:n2:1:f1", placement="remote-a", lane="lane-r2", plane="remote", caps=caps)
            try:
                self.assertEqual(_read_json_line(p1)["status"], "taken")
                self.assertEqual(_read_json_line(p2)["status"], "taken")
                self.assertEqual(snapshot(config_dir=cfg).total, 2)
                os.kill(p1.pid, signal.SIGKILL)
                os.kill(p2.pid, signal.SIGKILL)
                p1.wait(timeout=5.0)
                p2.wait(timeout=5.0)
            finally:
                _cleanup_proc(p1)
                _cleanup_proc(p2)

            # Resumed run re-takes both in-flight keys; each counts once.
            with take("resume:n1:1:f1", placement="remote-a", lane="lane-r1", plane="remote", caps=caps, config_dir=cfg):
                with take("resume:n2:1:f1", placement="remote-a", lane="lane-r2", plane="remote", caps=caps, config_dir=cfg):
                    snap = snapshot(config_dir=cfg)
                    self.assertEqual(snap.total, 2)
                    self.assertEqual(snap.placement, {"remote-a": 2})
                    self.assertEqual(snap.lane, {"lane-r1": 1, "lane-r2": 1})
                    self.assertEqual(snap.plane, {"remote": 2})
                    self.assertEqual(
                        snap.to_dict(),
                        {
                            "total": 2,
                            "placement": {"remote-a": 2},
                            "lane": {"lane-r1": 1, "lane-r2": 1},
                            "plane": {"remote": 2},
                        },
                    )
                    with self.assertRaises(SlotRefused) as dup:
                        take("resume:n1:1:f1", placement="remote-a", lane="lane-r1", plane="remote", caps=caps, config_dir=cfg)
                    self.assertEqual(dup.exception.code, "slot_already_held")

    def test_limits_json_loading_and_plane_inference(self) -> None:
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            (cfg / "limits.json").write_text(
                json.dumps({
                    "freshness_s": {"value": 600, "source": "synthetic"},
                    "local_workers": {"value": [1, 2], "source": "synthetic"},
                    "plane_caps": {"value": {"cloud": 2, "remote": 2, "vm": 1, "local": 2}},
                    "max_inflight_dispatches": {"value": 3, "source": "synthetic"},
                    "max_inflight_dispatches_by_placement": {"value": {"remote-a": 1}},
                    "max_inflight_dispatches_by_lane": {"value": {"lane-zero": 0, "local_orca_worker": 2}},
                }),
                encoding="utf-8",
            )
            loaded = load_caps(config_dir=cfg)
            self.assertEqual(loaded.total, 3)
            self.assertEqual(loaded.placement, {"remote-a": 1})
            self.assertEqual(loaded.lane, {"lane-zero": 0, "local_orca_worker": 2})
            self.assertEqual(loaded.plane, {"cloud": 2, "remote": 2, "vm": 1, "local": 2})

            # Plane inferred from placement when omitted; lane cap 0 refuses immediately.
            with self.assertRaises(SlotRefused) as zero_lane:
                take("lim:n0:1:f1", placement="local", lane="lane-zero", config_dir=cfg)
            self.assertEqual(zero_lane.exception.code, "lane_cap_reached")
            self.assertEqual(zero_lane.exception.cap_target, "lane-zero")

            with take("lim:n1:1:f1", placement="remote-a", lane="lane-r1", config_dir=cfg) as slot1:
                self.assertEqual(slot1.plane, "remote")
                # Permissions check: capacity dir 0o700, slot file 0o600.
                self.assertEqual(stat.S_IMODE(os.stat(capacity_dir(cfg)).st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(os.stat(slot1.path).st_mode), 0o600)
                with self.assertRaises(SlotRefused) as pl_ref:
                    take("lim:n2:1:f1", placement="remote-a", lane="lane-r2", config_dir=cfg)
                self.assertEqual(pl_ref.exception.code, "placement_cap_reached")

            # Unknown plane fails closed when caps are loaded from limits.json.
            with self.assertRaises(SlotError) as unk:
                take("lim:n3:1:f1", placement="custom-zone", lane="lane-c", plane="custom", config_dir=cfg)
            self.assertEqual(unk.exception.code, "plane_cap_unknown")

    def test_fail_closed_on_symlinks_corrupt_locked_slot_and_bad_inputs(self) -> None:
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir(mode=0o700)

            # Non-existent config_dir returns empty snapshot without creating directories.
            missing_cfg = root / "does-not-exist"
            self.assertEqual(snapshot(config_dir=missing_cfg), SlotSnapshot(0, {}, {}, {}, frozenset()))
            self.assertFalse(missing_cfg.exists())

            # Path traversal in config_dir fails closed.
            with self.assertRaises(SlotError) as trav:
                snapshot(config_dir=str(cfg / ".." / "cfg"))
            self.assertEqual(trav.exception.code, "config_dir_invalid")

            # Symlinked config_dir fails closed.
            sym_cfg = root / "sym-cfg"
            os.symlink(str(cfg), str(sym_cfg))
            with self.assertRaises(SlotError) as sym_err:
                snapshot(config_dir=sym_cfg)
            self.assertEqual(sym_err.exception.code, "config_dir_invalid")

            # Symlinked capacity_dir fails closed.
            decoy_dir = root / "decoy-cap"
            decoy_dir.mkdir()
            os.symlink(str(decoy_dir), str(capacity_dir(cfg)))
            with self.assertRaises(SlotError) as cap_sym:
                snapshot(config_dir=cfg)
            self.assertEqual(cap_sym.exception.code, "capacity_dir_invalid")
            capacity_dir(cfg).unlink()

            # Symlinked .slot entry inside capacity_dir fails closed.
            cap_dir = capacity_dir(cfg)
            cap_dir.mkdir(mode=0o700)
            decoy_file = root / "decoy.slot"
            decoy_file.write_text("{}", encoding="utf-8")
            os.symlink(str(decoy_file), str(cap_dir / "link.slot"))
            with self.assertRaises(SlotError) as file_sym:
                snapshot(config_dir=cfg)
            self.assertEqual(file_sym.exception.code, "capacity_dir_invalid")
            (cap_dir / "link.slot").unlink()

            # Locked corrupt .slot file fails closed.
            bad_path = cap_dir / "locked-corrupt.slot"
            bad_fd = os.open(bad_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            try:
                os.write(bad_fd, b"{not-json")
                fcntl.flock(bad_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(SlotError) as corrupt_err:
                    snapshot(config_dir=cfg)
                self.assertEqual(corrupt_err.exception.code, "slot_corrupt")
            finally:
                os.close(bad_fd)
            bad_path.unlink()

            # Invalid inputs and cap types fail closed.
            with self.assertRaises(SlotError):
                take("   ", placement="local", lane="l1", caps=SlotCaps(total=1), config_dir=cfg)
            with self.assertRaises(SlotError):
                take("k1", placement="local", lane="l1", caps=SlotCaps(total=-1), config_dir=cfg)
            with self.assertRaises(SlotError):
                take("k1", placement="local", lane="l1", caps=SlotCaps(total=True), config_dir=cfg)  # type: ignore[arg-type]
            with self.assertRaises(SlotError) as both_err:
                take("k1", placement="local", lane="l1", caps=SlotCaps(total=1), limits_path=cfg / "limits.json", config_dir=cfg)
            self.assertEqual(both_err.exception.code, "invalid_slot_input")

            # Slot.close() is idempotent and duplicating the FD or re-entering after close fails closed.
            slot_obj = take("close-k1", placement="local", lane="l1", caps=SlotCaps(total=1), config_dir=cfg)
            slot_obj.close()
            slot_obj.close()
            self.assertTrue(slot_obj.closed)
            with self.assertRaises(SlotError) as closed_fd:
                os.close(slot_obj.dup_fd())
            self.assertEqual(closed_fd.exception.code, "slot_closed")
            with self.assertRaises(SlotError) as closed_enter:
                with slot_obj:
                    pass
            self.assertEqual(closed_enter.exception.code, "slot_closed")

            # WORKRO_CONFIG_DIR env resolution works when config_dir is omitted.
            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(cfg)}):
                with take("env-k1", placement="local", lane="l1", caps=SlotCaps(total=1)):
                    self.assertEqual(snapshot().total, 1)
                self.assertEqual(snapshot().total, 0)

    def test_shares_host_reservations_host_lock(self) -> None:
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            with host_reservations._host_lock(cfg, 0.0):
                self.assertEqual(_attempt_take(cfg), "reservation_lock_timeout")
            with self.assertRaises(host_reservations.HostReservationError) as blocked:
                with slots._open_config_dir(cfg, create=False) as cfg_fd, slots._host_lock(cfg_fd, 0.0):
                    with host_reservations._host_lock(cfg, 0.0):
                        pass
            self.assertEqual(blocked.exception.code, "reservation_lock_timeout")
            self.assertEqual(_attempt_take(cfg), "taken")

    def test_incomplete_slot_metadata_is_not_counted(self) -> None:
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            real_write = slots._write_all

            def scan_partial_write(fd: int, payload: bytes) -> None:
                middle = len(payload) // 2
                real_write(fd, payload[:middle])
                # The take already holds the host lock, so exercise its slot scanner directly.
                cap_fd = os.open(capacity_dir(cfg), os.O_RDONLY | os.O_DIRECTORY)
                try:
                    try:
                        observed = slots._scan_slots_locked(cap_fd, prune_stale=False)
                    except SlotError as exc:
                        self.fail(f"slot scan reached incomplete metadata: {exc.code}")
                    self.assertEqual(observed.total, 0)
                finally:
                    os.close(cap_fd)
                real_write(fd, payload[middle:])

            with patch.object(slots, "_write_all", side_effect=scan_partial_write) as write:
                with take("partial:1", placement="local", lane="lane-a", caps=SlotCaps(total=1), config_dir=cfg):
                    self.assertEqual(snapshot(config_dir=cfg).keys, frozenset({"partial:1"}))
            write.assert_called_once()

    def test_snapshot_cannot_read_while_take_holds_host_lock(self) -> None:
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            real_link = os.link

            def snapshot_after_link(*args, **kwargs) -> None:
                real_link(*args, **kwargs)
                with patch.object(slots, "DEFAULT_LOCK_TIMEOUT_S", 0.0):
                    with self.assertRaises(SlotError) as blocked:
                        snapshot(config_dir=cfg)
                self.assertEqual(blocked.exception.code, "reservation_lock_timeout")

            with patch.object(os, "link", side_effect=snapshot_after_link) as publish:
                with take("held:1", placement="local", lane="lane-a", caps=SlotCaps(total=1), config_dir=cfg):
                    self.assertEqual(snapshot(config_dir=cfg).keys, frozenset({"held:1"}))
            publish.assert_called_once()

    def test_oversized_metadata_rejected_and_exact_boundary_readable(self) -> None:
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            caps = SlotCaps(total=2)

            # Oversized lane (16384 ASCII chars -> > 16384-byte JSON payload) must fail before creating a slot.
            with self.assertRaises(SlotError) as too_big:
                take(
                    "run:node:1:f1",
                    placement="local",
                    lane="x" * 16384,
                    plane="local",
                    caps=caps,
                    config_dir=cfg,
                )
            self.assertEqual(too_big.exception.code, "invalid_slot_input")
            self.assertEqual(snapshot(config_dir=cfg), SlotSnapshot(0, {}, {}, {}, frozenset()))

            # Exact _MAX_SLOT_BYTES payload succeeds and stays readable to snapshot and unrelated takes.
            base_payload = slots._encode_slot_metadata(
                key="run:node:1:f1",
                placement="local",
                lane="x",
                plane="local",
            )
            exact_lane = "x" * (1 + slots._MAX_SLOT_BYTES - len(base_payload))
            self.assertEqual(
                len(
                    slots._encode_slot_metadata(
                        key="run:node:1:f1",
                        placement="local",
                        lane=exact_lane,
                        plane="local",
                    )
                ),
                slots._MAX_SLOT_BYTES,
            )

            with take(
                "run:node:1:f1",
                placement="local",
                lane=exact_lane,
                plane="local",
                caps=caps,
                config_dir=cfg,
            ):
                snap = snapshot(config_dir=cfg)
                self.assertEqual(snap.total, 1)
                self.assertEqual(snap.lane, {exact_lane: 1})
                with take(
                    "run:node:2:f1",
                    placement="local",
                    lane="short",
                    plane="local",
                    caps=caps,
                    config_dir=cfg,
                ):
                    self.assertEqual(snapshot(config_dir=cfg).total, 2)

            # One byte past _MAX_SLOT_BYTES is rejected cleanly.
            with self.assertRaises(SlotError) as one_over:
                take(
                    "run:node:1:f1",
                    placement="local",
                    lane=exact_lane + "x",
                    plane="local",
                    caps=caps,
                    config_dir=cfg,
                )
            self.assertEqual(one_over.exception.code, "invalid_slot_input")
            self.assertEqual(snapshot(config_dir=cfg), SlotSnapshot(0, {}, {}, {}, frozenset()))

            # Lone surrogate input fails closed as invalid_slot_input rather than raw UnicodeEncodeError.
            with self.assertRaises(SlotError) as surr_err:
                take("bad-\ud800-key", placement="local", lane="short", plane="local", caps=caps, config_dir=cfg)
            self.assertEqual(surr_err.exception.code, "invalid_slot_input")

    def test_restrictive_umask_slot_stays_readable_and_sigkill_does_not_block(self) -> None:
        for mask in (0o400, 0o777):
            with self.subTest(umask=oct(mask)):
                with config_test_dir() as td:
                    cfg = Path(td) / "cfg"
                    cfg.mkdir(mode=0o700)
                    caps = SlotCaps(total=2, plane={"local": 2})

                    # Initialize capacity directory and host lock with a normal take and close.
                    with take("init:n1:1:f1", placement="local", lane="l1", plane="local", caps=caps, config_dir=cfg):
                        pass

                    # Another process with restrictive umask takes a slot.
                    proc = _spawn_holder(
                        cfg,
                        key="umask:n1:1:f1",
                        placement="local",
                        lane="l1",
                        plane="local",
                        caps=caps,
                        umask=mask,
                    )
                    try:
                        info = _read_json_line(proc)
                        self.assertEqual(info["status"], "taken", info)
                        slot_file = Path(info["path"])
                        self.assertEqual(stat.S_IMODE(os.stat(slot_file).st_mode), 0o600)

                        # While holder lives, snapshot succeeds and counts the slot.
                        snap = snapshot(config_dir=cfg)
                        self.assertEqual(snap.total, 1)
                        self.assertEqual(snap.keys, frozenset({"umask:n1:1:f1"}))

                        # SIGKILL and wait for the holder.
                        os.kill(proc.pid, signal.SIGKILL)
                        proc.wait(timeout=5.0)
                    finally:
                        _cleanup_proc(proc)

                    # Dead holder's file does not block snapshot or a new take.
                    self.assertEqual(snapshot(config_dir=cfg), SlotSnapshot(0, {}, {}, {}, frozenset()))
                    with take("after:n2:1:f1", placement="local", lane="l1", plane="local", caps=caps, config_dir=cfg):
                        self.assertFalse(slot_file.exists())
                        self.assertEqual(snapshot(config_dir=cfg).keys, frozenset({"after:n2:1:f1"}))

        # Restrictive umask also creates capacity_dir with 0o700 when it does not yet exist,
        # and an orphan 0o000 staging file from a mid-create crash is ignored by snapshot and pruned by take.
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            caps = SlotCaps(total=2, plane={"local": 2})
            # Initialize host lock only (remove capacity dir if absent).
            with host_reservations._host_lock(cfg, host_reservations.DEFAULT_LOCK_TIMEOUT_S):
                pass
            self.assertFalse(capacity_dir(cfg).exists())

            proc = _spawn_holder(
                cfg,
                key="umask-newdir:n1:1:f1",
                placement="local",
                lane="l1",
                plane="local",
                caps=caps,
                umask=0o777,
            )
            try:
                info = _read_json_line(proc)
                self.assertEqual(info["status"], "taken", info)
                self.assertEqual(stat.S_IMODE(os.stat(capacity_dir(cfg)).st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(os.stat(info["path"]).st_mode), 0o600)
                self.assertEqual(snapshot(config_dir=cfg).total, 1)
            finally:
                _cleanup_proc(proc)

            orphan_tmp = capacity_dir(cfg) / ".tmp-99999-0123456789abcdef.slot.tmp"
            orphan_fd = os.open(orphan_tmp, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.fchmod(orphan_fd, 0o000)
            os.close(orphan_fd)
            self.assertEqual(snapshot(config_dir=cfg), SlotSnapshot(0, {}, {}, {}, frozenset()))
            with take("after-orphan:n1:1:f1", placement="local", lane="l1", plane="local", caps=caps, config_dir=cfg):
                self.assertFalse(orphan_tmp.exists())
                self.assertEqual(snapshot(config_dir=cfg).total, 1)

    def test_snapshot_is_linearizable_point_in_time_under_concurrent_kills(self) -> None:
        # Pick two keys whose .slot filenames sort deterministically with A < B.
        candidates = ["pt-in-time:a:1:f1", "pt-in-time:b:1:f1"]
        key_a, key_b = sorted(candidates, key=slots._slot_filename)
        self.assertLess(slots._slot_filename(key_a), slots._slot_filename(key_b))

        # Case 1: Held sets transition {A, B} -> {B} -> {}; {A} never existed.
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            caps = SlotCaps(total=4)
            proc_a = _spawn_holder(cfg, key=key_a, placement="local", lane="lane-a", plane="local", caps=caps)
            proc_b = _spawn_holder(cfg, key=key_b, placement="local", lane="lane-b", plane="local", caps=caps)
            try:
                self.assertEqual(_read_json_line(proc_a)["status"], "taken")
                self.assertEqual(_read_json_line(proc_b)["status"], "taken")

                real_parse = slots._parse_slot_metadata
                triggered = False

                def pause_after_reading_a(raw: bytes) -> Dict[str, str]:
                    nonlocal triggered
                    meta = real_parse(raw)
                    if not triggered and meta["key"] == key_a:
                        triggered = True
                        os.kill(proc_a.pid, signal.SIGKILL)
                        proc_a.wait(timeout=5.0)
                        os.kill(proc_b.pid, signal.SIGKILL)
                        proc_b.wait(timeout=5.0)
                    return meta

                with patch.object(slots, "_parse_slot_metadata", side_effect=pause_after_reading_a):
                    snap = snapshot(config_dir=cfg)
                self.assertTrue(triggered)
                self.assertEqual(snap, SlotSnapshot(0, {}, {}, {}, frozenset()))
            finally:
                _cleanup_proc(proc_a)
                _cleanup_proc(proc_b)

        # Case 2: Held sets transition {A, B} -> {B} (only A dies after A is read); snapshot must return {B}.
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            caps = SlotCaps(total=4)
            proc_a = _spawn_holder(cfg, key=key_a, placement="local", lane="lane-a", plane="local", caps=caps)
            proc_b = _spawn_holder(cfg, key=key_b, placement="local", lane="lane-b", plane="local", caps=caps)
            try:
                self.assertEqual(_read_json_line(proc_a)["status"], "taken")
                self.assertEqual(_read_json_line(proc_b)["status"], "taken")

                real_parse = slots._parse_slot_metadata
                triggered = False

                def kill_a_after_reading_a(raw: bytes) -> Dict[str, str]:
                    nonlocal triggered
                    meta = real_parse(raw)
                    if not triggered and meta["key"] == key_a:
                        triggered = True
                        os.kill(proc_a.pid, signal.SIGKILL)
                        proc_a.wait(timeout=5.0)
                    return meta

                with patch.object(slots, "_parse_slot_metadata", side_effect=kill_a_after_reading_a):
                    snap = snapshot(config_dir=cfg)
                self.assertTrue(triggered)
                self.assertEqual(snap.total, 1)
                self.assertEqual(snap.lane, {"lane-b": 1})
                self.assertEqual(snap.keys, frozenset({key_b}))
            finally:
                _cleanup_proc(proc_a)
                _cleanup_proc(proc_b)

        # Case 3: take() with total cap 1 when A and B both die mid-scan prunes both and succeeds.
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            caps_init = SlotCaps(total=2)
            proc_a = _spawn_holder(cfg, key=key_a, placement="local", lane="lane-a", plane="local", caps=caps_init)
            proc_b = _spawn_holder(cfg, key=key_b, placement="local", lane="lane-b", plane="local", caps=caps_init)
            try:
                self.assertEqual(_read_json_line(proc_a)["status"], "taken")
                self.assertEqual(_read_json_line(proc_b)["status"], "taken")

                real_parse = slots._parse_slot_metadata
                triggered = False

                def kill_both_after_reading_a(raw: bytes) -> Dict[str, str]:
                    nonlocal triggered
                    meta = real_parse(raw)
                    if not triggered and meta["key"] == key_a:
                        triggered = True
                        os.kill(proc_a.pid, signal.SIGKILL)
                        proc_a.wait(timeout=5.0)
                        os.kill(proc_b.pid, signal.SIGKILL)
                        proc_b.wait(timeout=5.0)
                    return meta

                with patch.object(slots, "_parse_slot_metadata", side_effect=kill_both_after_reading_a):
                    with take(
                        "pt-in-time:c:1:f1",
                        placement="local",
                        lane="lane-c",
                        plane="local",
                        caps=SlotCaps(total=1),
                        config_dir=cfg,
                    ):
                        self.assertTrue(triggered)
                        self.assertFalse(slot_path(key_a, config_dir=cfg).exists())
                        self.assertFalse(slot_path(key_b, config_dir=cfg).exists())
                        self.assertEqual(snapshot(config_dir=cfg).keys, frozenset({"pt-in-time:c:1:f1"}))
            finally:
                _cleanup_proc(proc_a)
                _cleanup_proc(proc_b)


class TestSlotsRoundThree(unittest.TestCase):
    def test_recovers_when_taker_dies_after_capacity_mkdir(self) -> None:
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cfg.mkdir(mode=0o700)
            with host_reservations._host_lock(cfg, host_reservations.DEFAULT_LOCK_TIMEOUT_S):
                pass

            script = (
                "import os, signal, sys\n"
                "from unittest.mock import patch\n"
                "from workro import slots\n"
                "real_mkdir = os.mkdir\n"
                "def mkdir_then_kill(*args, **kwargs):\n"
                "    real_mkdir(*args, **kwargs)\n"
                "    os.kill(os.getpid(), signal.SIGKILL)\n"
                "os.umask(0o777)\n"
                "with patch.object(os, 'mkdir', mkdir_then_kill):\n"
                "    slots.take('round3:mkdir:1:f1', placement='local', lane='lane-a',\n"
                "               caps=slots.SlotCaps(total=1), config_dir=sys.argv[1])\n"
            )
            proc = subprocess.run([sys.executable, "-B", "-c", script, str(cfg)], env=_subproc_env(), timeout=5)
            self.assertEqual(proc.returncode, -signal.SIGKILL)

            try:
                observed = snapshot(config_dir=cfg)
            except SlotError as exc:
                self.fail(f"snapshot blocked after capacity mkdir: {exc.code}")
            self.assertEqual(observed, SlotSnapshot(0, {}, {}, {}))
            cap_dir = capacity_dir(cfg)
            key = "round3:recover:1:f1"
            with take(key, placement="local", lane="lane-a", caps=SlotCaps(total=1), config_dir=cfg):
                self.assertEqual(stat.S_IMODE(cap_dir.stat().st_mode), 0o700)
                self.assertEqual(snapshot(config_dir=cfg).keys, frozenset({key}))

    def test_explicit_plane_cannot_bypass_local_plane_cap(self) -> None:
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            caps = SlotCaps(plane={"local": 1, "remote": 1})
            with take("round3:first:1:f1", placement="local", lane="lane-a", caps=caps, config_dir=cfg):
                for placement in ("local", "local_aux"):
                    with self.subTest(placement=placement):
                        with self.assertRaises(SlotError) as refused:
                            with take(
                                "round3:second:1:f1", placement=placement, lane="lane-b",
                                plane="remote", caps=caps, config_dir=cfg,
                            ):
                                pass
                        self.assertIn(refused.exception.code, {"invalid_slot_input", "plane_cap_reached"})
                self.assertEqual(snapshot(config_dir=cfg).plane, {"local": 1})

    def test_snapshot_uses_canonical_plane_for_existing_slot(self) -> None:
        with config_test_dir() as td:
            cfg = Path(td) / "cfg"
            cap_dir = capacity_dir(cfg)
            cfg.mkdir(mode=0o700)
            cap_dir.mkdir(mode=0o700)
            key = "round3:legacy:1:f1"
            with slot_path(key, config_dir=cfg).open("w", encoding="utf-8") as legacy:
                os.fchmod(legacy.fileno(), 0o600)
                json.dump({"key": key, "placement": "local_aux", "lane": "lane-a", "plane": "remote"}, legacy)
                legacy.flush()
                fcntl.flock(legacy.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(snapshot(config_dir=cfg).plane, {"local": 1})
                with self.assertRaises(SlotRefused) as refused:
                    take(
                        "round3:second:1:f1", placement="local", lane="lane-b",
                        caps=SlotCaps(plane={"local": 1}), config_dir=cfg,
                    )
                self.assertEqual(refused.exception.cap_kind, "plane")

    def test_close_failure_after_publication_releases_slot_before_return(self) -> None:
        for close_target in ("capacity_dir", "host_lock"):
            with self.subTest(close_target=close_target), config_test_dir() as td:
                cfg = Path(td) / "cfg"
                caps = SlotCaps(total=2)
                with take("round3:existing:1:f1", placement="local", lane="lane-a", caps=caps, config_dir=cfg):
                    before = snapshot(config_dir=cfg)
                    key = "round3:failed:1:f1"
                    published_path = slot_path(key, config_dir=cfg)
                    target = capacity_dir(cfg) if close_target == "capacity_dir" else host_reservations.lock_path(cfg)
                    target_stat = target.stat()
                    real_close = os.close
                    injected = OSError("injected close failure after publication")

                    def close_then_fail(fd: int) -> None:
                        fail = os.path.samestat(os.fstat(fd), target_stat) and published_path.exists()
                        real_close(fd)
                        if fail:
                            raise injected

                    with patch.object(os, "close", close_then_fail):
                        try:
                            take(key, placement="local", lane="lane-b", caps=caps, config_dir=cfg)
                        except OSError as exc:
                            self.assertIs(exc, injected)
                        else:
                            self.fail("take did not raise the injected close failure")

                    self.assertIsNotNone(injected.__traceback__)
                    self.assertEqual(snapshot(config_dir=cfg), before)
                    with take("round3:unrelated:1:f1", placement="local", lane="lane-b", caps=caps, config_dir=cfg):
                        self.assertEqual(snapshot(config_dir=cfg).total, before.total + 1)


class TestSlotsRoundFour(unittest.TestCase):
    def _take(self, cfg: Path):
        return take("holder:1", placement="local", lane="lane-a", caps=SlotCaps(total=1), config_dir=cfg)

    def _assert_private_config_under(self, temp_dir: str) -> None:
        with tempfile.TemporaryDirectory(dir=os.path.realpath(temp_dir)) as td:
            root = Path(os.path.realpath(td))
            (root / "cfg").mkdir(mode=0o700)
            parent = Path(temp_dir) / root.name
            if parent == root:  # Reproduce the macOS symlink on systems with a real temp root.
                parent = root / "alias"
                parent.symlink_to(root, target_is_directory=True)
            cfg = parent / "cfg"
            with self._take(cfg) as slot:
                self.assertEqual(snapshot(config_dir=cfg).keys, frozenset({slot.key}))

    def test_accepts_private_config_under_tmp(self) -> None:
        self._assert_private_config_under("/tmp")

    def test_accepts_private_config_under_system_temp_dir(self) -> None:
        self._assert_private_config_under(tempfile.gettempdir())

    def _assert_capacity_dir_refused(self, cfg: Path) -> None:
        for operation in ("take", "snapshot"):
            with self.subTest(operation=operation):
                with self.assertRaises(SlotError) as refused:
                    if operation == "take":
                        self._take(cfg).close()
                    else:
                        snapshot(config_dir=cfg)
                self.assertEqual(refused.exception.code, "capacity_dir_invalid")

    def test_refuses_non_private_capacity_directory(self) -> None:
        for mode in (0o755, 0o777):
            with self.subTest(mode=oct(mode)), config_test_dir() as td:
                cfg = Path(os.path.realpath(td)) / "cfg"
                cfg.mkdir(mode=0o700)
                cap_dir = capacity_dir(cfg)
                cap_dir.mkdir(mode=0o700)
                cap_dir.chmod(mode)
                self._assert_capacity_dir_refused(cfg)
                self.assertEqual(stat.S_IMODE(cap_dir.stat().st_mode), mode)

    def test_refuses_capacity_directory_symlink(self) -> None:
        with config_test_dir() as td:
            cfg = Path(os.path.realpath(td)) / "cfg"
            cfg.mkdir(mode=0o700)
            decoy_dir = cfg.with_name("decoy")
            decoy_dir.mkdir(mode=0o700)
            capacity_dir(cfg).symlink_to(decoy_dir, target_is_directory=True)
            self._assert_capacity_dir_refused(cfg)
            self.assertEqual(list(decoy_dir.iterdir()), [])

    def test_refuses_capacity_directory_with_wrong_owner(self) -> None:
        with config_test_dir() as td:
            cfg = Path(os.path.realpath(td)) / "cfg"
            cfg.mkdir(mode=0o700)
            cap_dir = capacity_dir(cfg)
            cap_dir.mkdir(mode=0o700)
            cap_stat = cap_dir.stat()
            owner = os.geteuid()
            real_fstat = os.fstat
            effective_uid = owner

            def observe_fstat(fd):
                nonlocal effective_uid
                observed = real_fstat(fd)
                effective_uid = owner + 1 if os.path.samestat(observed, cap_stat) else owner
                return observed

            with patch.object(os, "fstat", side_effect=observe_fstat):
                with patch.object(os, "geteuid", side_effect=lambda: effective_uid):
                    self._assert_capacity_dir_refused(cfg)

    def test_refuses_unknown_placement_even_with_explicit_known_plane(self) -> None:
        with config_test_dir() as td:
            cfg = Path(os.path.realpath(td)) / "cfg"
            caps = SlotCaps(plane={"local": 1, "cloud": 1})
            with take("holder:1", placement="local", lane="lane-a", caps=caps, config_dir=cfg):
                for placement in ("local-2", "localhost"):
                    with self.subTest(placement=placement):
                        with self.assertRaises(SlotError) as refused:
                            with take("unknown:1", placement=placement, lane="lane-a", plane="cloud",
                                      caps=caps, config_dir=cfg):
                                pass
                        self.assertEqual(refused.exception.code, "invalid_slot_input")

    def test_handover_fd_outlives_slot_object(self) -> None:
        with config_test_dir() as td:
            cfg = Path(os.path.realpath(td)) / "cfg"
            self.assertTrue(hasattr(slots.Slot, "dup_fd"), "Slot does not offer an owned handover descriptor")
            slot = self._take(cfg)
            fd = slot.dup_fd()
            try:
                del slot
                gc.collect()
                self.assertEqual(snapshot(config_dir=cfg).total, 1)
            finally:
                os.close(fd)
            self.assertEqual(snapshot(config_dir=cfg).total, 0)

    def test_take_uses_same_capacity_descriptor_for_scan_and_publish(self) -> None:
        with config_test_dir() as td:
            cfg = Path(os.path.realpath(td)) / "cfg"
            cfg.mkdir(mode=0o700)
            cap_dir = capacity_dir(cfg)
            cap_dir.mkdir(mode=0o700)
            original_dir = cfg / "original"
            real_check = slots._check_duplicate_and_caps

            def replace_dir_after_check(*args, **kwargs):
                real_check(*args, **kwargs)
                cap_dir.rename(original_dir)
                cap_dir.mkdir(mode=0o700)

            with patch.object(slots, "_check_duplicate_and_caps", side_effect=replace_dir_after_check):
                with self._take(cfg) as slot:
                    self.assertTrue((original_dir / slot.path.name).is_file())
                    self.assertFalse(slot.path.exists())

    def test_accepts_config_directory_with_group_or_other_permissions(self) -> None:
        for mode in (0o755, 0o775):
            with config_test_dir() as td:
                cfg = Path(td) / "cfg"
                cfg.mkdir()
                cfg.chmod(mode)
                with self.subTest(mode=oct(mode), operation="snapshot"):
                    self.assertEqual(snapshot(config_dir=cfg).total, 0)
                with self.subTest(mode=oct(mode), operation="take"):
                    with self._take(cfg) as slot:
                        self.assertEqual(snapshot(config_dir=cfg).keys, frozenset({slot.key}))

    def test_refuses_non_private_lock_files(self) -> None:
        for kind, code in (("host", "reservation_lock_invalid"), ("slot", "capacity_dir_invalid")):
            with self.subTest(kind=kind), config_test_dir() as td:
                cfg = Path(os.path.realpath(td)) / "cfg"
                with self._take(cfg) as slot:
                    target = host_reservations.lock_path(cfg) if kind == "host" else slot.path
                    target.chmod(0o644)
                    with self.assertRaises(SlotError) as refused:
                        snapshot(config_dir=cfg)
                    self.assertEqual(refused.exception.code, code)

    def test_refuses_legacy_slot_with_unknown_placement(self) -> None:
        with config_test_dir() as td:
            cfg = Path(os.path.realpath(td)) / "cfg"
            cfg.mkdir(mode=0o700)
            capacity_dir(cfg).mkdir(mode=0o700)
            key = "legacy:unknown:1"
            fd = os.open(slot_path(key, config_dir=cfg), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            try:
                os.write(fd, b'{"key":"legacy:unknown:1","placement":"local-2","lane":"lane-a","plane":"cloud"}')
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(SlotError) as refused:
                    snapshot(config_dir=cfg)
                self.assertEqual(refused.exception.code, "slot_corrupt")
            finally:
                os.close(fd)


class TestPlacementCapAcrossRuns(unittest.TestCase):
    CAPS = SlotCaps(total=1, placement={"cloud-a": 2, "local": 2}, plane={"cloud": 1, "local": 2})

    def _run_with_submit(self, root: Path, cfg: Path, name: str, placement: str, **extra: Any) -> str:
        """Register a state folder with one unsettled submission and return the key of its attempt."""
        state = root / name
        state.mkdir()
        (state / "ledger.jsonl").write_text(json.dumps({
            "type": "submit", "node": name, "graph": "task-fixture", "attempt": 1, "fence": 1, "placement": placement,
            "state": "submitted", "status": "submitted", "timestamp": 1_700_000_000, **extra,
        }) + "\n", encoding="utf-8")
        host_reservations.register_state_dir(str(state), config_dir=cfg)
        return slots.slot_key(state, "task-fixture", name, 1, 1)

    def test_live_seats_and_submissions_share_the_cap_and_count_once(self) -> None:
        with config_test_dir() as td:
            root = Path(os.path.realpath(td))
            cfg = root / "cfg"
            own = self._run_with_submit(root, cfg, "run-a", "cloud-a")
            seat = dict(placement="cloud-a", caps=self.CAPS, config_dir=cfg, placement_only=True)
            # The seat of run-a and its own submit row are one attempt, so a second place is free.
            with take(own, lane="lane-a", resuming=True, **seat), take("run-b", lane="lane-b", **seat) as second:
                with self.assertRaises(SlotRefused) as refused:
                    take("run-c", lane="lane-c", **seat)
                self.assertEqual((refused.exception.code, refused.exception.current), ("placement_cap_reached", 2))
                second.close()
                take("run-c", lane="lane-c", **seat).close()
                # These seats count toward no shared total or plane cap.
                take("run-l", placement="local", lane="lane-l", caps=SlotCaps(total=1, placement={"cloud-a": 2}),
                     config_dir=cfg).close()

    def test_inflight_loads_require_the_existing_lock_for_registered_ledgers(self) -> None:
        with config_test_dir() as td:
            root = Path(os.path.realpath(td))
            cfg = root / "cfg"
            self._run_with_submit(root, cfg, "run-a", "cloud-a", lane="lane-a")
            lock = host_reservations.lock_path(cfg)
            with host_reservations._host_lock(cfg, 0.0), patch.object(slots, "DEFAULT_LOCK_TIMEOUT_S", 0.0):
                with self.assertRaises(SlotError) as busy:
                    slots.inflight_loads(config_dir=cfg)
                self.assertEqual(busy.exception.code, "reservation_lock_timeout")
            lock.chmod(0o400)
            self.assertEqual(slots.inflight_loads(config_dir=cfg), ({"lane-a": 1}, {"cloud": 1}))
            lock.chmod(0o644)
            with self.assertRaises(SlotError) as invalid:
                slots.inflight_loads(config_dir=cfg)
            self.assertEqual(invalid.exception.code, "reservation_lock_invalid")
            lock.unlink()
            with self.assertRaises(SlotError) as missing:
                slots.inflight_loads(config_dir=cfg)
            self.assertEqual(missing.exception.code, "reservation_lock_invalid")
            self.assertFalse(lock.exists())

    def test_inflight_loads_count_every_attempt_of_all_runs_once(self) -> None:
        with config_test_dir() as td:
            root = Path(os.path.realpath(td))
            cfg = root / "cfg"
            self.assertEqual(slots.inflight_loads(config_dir=cfg), ({}, {}))
            self.assertFalse(cfg.exists())
            own = self._run_with_submit(root, cfg, "run-a", "cloud-a", lane="lane-a")
            submitted = ({"lane-a": 1}, {"cloud": 1})
            self.assertEqual(slots.inflight_loads(config_dir=cfg), submitted)
            # A dispatch seat is left out of the shared caps, but it is a dispatch in flight.
            with take(own, placement="cloud-a", lane="lane-a", caps=self.CAPS, config_dir=cfg,
                      placement_only=True, resuming=True):
                self.assertEqual(slots.inflight_loads(config_dir=cfg), submitted)
                self._run_with_submit(root, cfg, "run-b", "cloud-a", lane="lane-a")
                self._run_with_submit(root, cfg, "run-c", "local")  # This submission names no lane.
                with take("run-d", placement="local", lane="lane-l", caps=self.CAPS, config_dir=cfg):
                    self.assertEqual(slots.inflight_loads(config_dir=cfg),
                                     ({"lane-a": 2, "lane-l": 1}, {"cloud": 2, "local": 2}))
            self.assertEqual(slots.inflight_loads(config_dir=cfg), ({"lane-a": 2}, {"cloud": 2, "local": 1}))
            (root / "run-b" / "ledger.jsonl").write_text("{\n", encoding="utf-8")
            with self.assertRaises(SlotError):
                slots.inflight_loads(config_dir=cfg)

    def test_ordinary_seats_on_a_capped_placement_enforce_shared_caps(self) -> None:
        for limits, reason in (({"total": 1}, "total_cap_reached"),
                               ({"plane": {"cloud": 1}}, "plane_cap_reached")):
            with self.subTest(reason=reason), config_test_dir() as td:
                cfg = Path(os.path.realpath(td)) / "cfg"
                caps = SlotCaps(placement={"claude_cloud": 3}, **limits)
                seat = dict(placement="claude_cloud", caps=caps, config_dir=cfg)
                with take("first", lane="lane-a", **seat):
                    with self.assertRaises(SlotRefused) as refused:
                        take("second", lane="lane-b", **seat)
                    self.assertEqual((refused.exception.code, refused.exception.current), (reason, 1))
                    self.assertEqual(snapshot(config_dir=cfg).total, 1)
                    with take("dispatch", lane="lane-c", placement_only=True, **seat):
                        with self.assertRaises(SlotRefused) as mixed:
                            take("second", lane="lane-b", **seat)
                        self.assertEqual((mixed.exception.code, mixed.exception.current), (reason, 1))

    def test_dispatch_seat_is_exempt_even_if_the_next_take_has_different_limits(self) -> None:
        with config_test_dir() as td:
            cfg = Path(os.path.realpath(td)) / "cfg"
            with take("dispatch", placement="cloud-a", lane="lane-a", caps=self.CAPS,
                      placement_only=True, config_dir=cfg):
                caps = SlotCaps(total=1, plane={"cloud": 1}, lane={"lane-a": 1})
                with take("ordinary", placement="cloud-a", lane="lane-a", caps=caps, config_dir=cfg):
                    self.assertEqual(snapshot(config_dir=cfg).keys, {"dispatch", "ordinary"})

    def test_invalid_accounting_scope_fails_closed(self) -> None:
        with config_test_dir() as td:
            cfg = Path(os.path.realpath(td)) / "cfg"
            with take("run-a", placement="cloud-a", lane="lane-a", caps=self.CAPS,
                      placement_only=True, config_dir=cfg) as held:
                meta = json.loads(held.path.read_text())
                held.path.write_text(json.dumps(dict(meta, scope="unknown")))
                with self.assertRaises(SlotError) as invalid:
                    take("run-b", placement="local", lane="lane-b", caps=self.CAPS, config_dir=cfg)
                self.assertEqual(invalid.exception.code, "slot_corrupt")

    def test_local_and_uncapped_placements_read_no_ledger(self) -> None:
        with config_test_dir() as td:
            root = Path(os.path.realpath(td))
            cfg = root / "cfg"
            for name in ("run-a", "run-b"):
                self._run_with_submit(root, cfg, name, "local")
            with patch.object(slots, "unsettled_submissions_locked", side_effect=AssertionError("ledger read")):
                take("run-l", placement="local", lane="lane-l", caps=self.CAPS, config_dir=cfg).close()
                take("run-v", placement="vm-a", lane="lane-v", caps=self.CAPS, config_dir=cfg).close()
                lanes = {"lane-l": "local", "lane-v": "vm-a"}
                self.assertEqual(slots.probe("run-p", lanes, kind="heavy", caps=self.CAPS, config_dir=cfg), {})

    def test_two_dispatches_at_once_cannot_both_take_the_last_place(self) -> None:
        with config_test_dir() as td:
            root = Path(os.path.realpath(td))
            cfg = root / "cfg"
            self._run_with_submit(root, cfg, "run-a", "cloud-a")
            caps = {"total": 9, "placement": {"cloud-a": 2}, "lane": {}, "plane": {}}
            results, _ = _run_concurrent_takers(cfg, [
                {"key": f"run-{i}", "placement": "cloud-a", "lane": f"lane-{i}", "plane": "cloud", "caps": caps}
                for i in range(2)
            ])
            self.assertEqual(sorted(row["status"] for row in results), ["refused", "taken"], results)


if __name__ == "__main__":
    unittest.main()
