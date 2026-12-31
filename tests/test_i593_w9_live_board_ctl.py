"""Regression tests for Wave 9 W9-2 live-board-ctl.sh fail-closed hardening."""
from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
LIVE_BOARD_CTL = ROOT / "scripts" / "live-board" / "live-board-ctl.sh"


def _write_exec(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o700)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class _HealthHTTPServer(http.server.HTTPServer):
    allow_reuse_address = True


def _make_health_handler(payload: bytes, status: int = 200) -> type[http.server.BaseHTTPRequestHandler]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/api/health":
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, *_args) -> None:
            pass

    return _Handler


class LiveBoardCtlHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="w9-live-board-ctl-")
        self.addCleanup(self._td.cleanup)
        self.root = Path(os.path.realpath(self._td.name))
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir(mode=0o700)
        self.state_dir = self.root / "state"
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir(mode=0o700)
        self.label = "org.example.workro.live-board.w9"
        self.port = _free_port()

        fake_workro = self.bin_dir / "workro"
        fake_orca = self.bin_dir / "orca"
        _write_exec(fake_workro, "#!/bin/sh\nexit 0\n")
        _write_exec(fake_orca, "#!/bin/sh\nexit 0\n")

        cfg_file = self.cfg_dir / "live-board.json"
        cfg_file.write_text(
            json.dumps({
                "version": 1,
                "host_label": "host-w9-test",
                "bind_host": "127.0.0.1",
                "port": self.port,
                "state_dir": str(self.state_dir),
                "launchd_label": self.label,
                "workro_bin": str(fake_workro),
                "orca_cmd": str(fake_orca),
                "local_bots": ["bot-alpha"],
                "remote_bots": [],
                "bot_repo_map": {"bot-alpha": "org/app-alpha"},
                "plane_labels": {},
                "allowed_hosts": [],
                "allowed_host_suffixes": [],
                "cache_ttl_s": 2.0,
                "collection_budget_s": 4.2,
            }) + "\n",
            encoding="utf-8",
        )
        cfg_file.chmod(0o600)

    def _ctl(
        self,
        *args: str,
        path_prefix: list[Path] | None = None,
        extra_env: dict[str, str] | None = None,
        timeout: int = 90,
    ) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if not k.startswith("LIVE_BOARD_")}
        env["LIVE_BOARD_CTL_POLL_S"] = "0.02"
        prefixes = [str(p) for p in (path_prefix or [])]
        if prefixes:
            env["PATH"] = os.pathsep.join(prefixes) + os.pathsep + env.get("PATH", "/usr/bin:/bin")
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(LIVE_BOARD_CTL), *args, "--workro-config", str(self.cfg_dir)],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def _start_inline_health_server(
        self,
        port: int,
        payload: bytes | None = None,
        status: int = 200,
    ) -> _HealthHTTPServer:
        body = json.dumps({"ok": True}).encode("utf-8") if payload is None else payload
        server = _HealthHTTPServer(("127.0.0.1", port), _make_health_handler(body, status=status))
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()

        def _stop() -> None:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(_stop)
        return server

    def _spawn_sleeper(self) -> subprocess.Popen:
        proc = subprocess.Popen([sys.executable, "-I", "-B", "-c", "import time; time.sleep(120)"])

        def _cleanup() -> None:
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

        self.addCleanup(_cleanup)
        return proc

    def _write_fake_live_board_server(self) -> Path:
        script = self.root / "live_board_server.py"
        script.write_text(
            "import argparse, http.server, json, signal, sys\n"
            "parser = argparse.ArgumentParser()\n"
            "parser.add_argument('--host', default='127.0.0.1')\n"
            "parser.add_argument('--port', type=int, required=True)\n"
            "parser.add_argument('--workro-config', default='')\n"
            "parser.add_argument('--enable-routing-write', action='store_true')\n"
            "args = parser.parse_args()\n"
            "class Server(http.server.HTTPServer):\n"
            "    allow_reuse_address = True\n"
            "class Handler(http.server.BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        if self.path == '/api/health':\n"
            "            body = json.dumps({'ok': True}).encode('utf-8')\n"
            "            self.send_response(200)\n"
            "            self.send_header('Content-Type', 'application/json')\n"
            "            self.send_header('Content-Length', str(len(body)))\n"
            "            self.end_headers()\n"
            "            self.wfile.write(body)\n"
            "            return\n"
            "        self.send_response(404)\n"
            "        self.end_headers()\n"
            "    def log_message(self, *a):\n"
            "        pass\n"
            "srv = Server((args.host, args.port), Handler)\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            "srv.serve_forever()\n",
            encoding="utf-8",
        )
        script.chmod(0o700)
        return script

    def _install_launchctl_stub(
        self,
        bin_dir: Path,
        *,
        loaded_file: Path,
        pid_file: Path,
        log_file: Path,
        kickstart_script: str = "",
    ) -> None:
        _write_exec(
            bin_dir / "launchctl",
            f"""#!/usr/bin/env bash
set -eu
echo "$*" >> {str(log_file)!r}
cmd="${{1:-}}"
if [ "$cmd" = "list" ] && [ "${{2:-}}" = "{self.label}" ]; then
  if [ ! -f {str(loaded_file)!r} ]; then
    exit 113
  fi
  pid=""
  if [ -f {str(pid_file)!r} ]; then
    pid=$(cat {str(pid_file)!r})
  fi
  printf '{{\\n\\t"Label" = "{self.label}";\\n'
  if [ -n "$pid" ]; then
    printf '\\t"PID" = %s;\\n' "$pid"
  fi
  printf '}};\\n'
  exit 0
fi
if [ "$cmd" = "bootout" ]; then
  rm -f {str(loaded_file)!r}
  exit 0
fi
if [ "$cmd" = "kickstart" ] && [ "${{2:-}}" = "-k" ]; then
{kickstart_script if kickstart_script else "  exit 0"}
fi
exit 1
""",
        )

    # (a) stop boots out launchd even when server.pid verifies (does not leave launchd loaded).
    def test_stop_boots_out_launchd_even_when_server_pid_verifies(self) -> None:
        fake_server = self._write_fake_live_board_server()
        # Start server cleanly without launchctl loaded first so server.pid is created and verified.
        start_res = self._ctl("start", extra_env={"LIVE_BOARD_SERVER_SCRIPT": str(fake_server)})
        self.assertEqual(start_res.returncode, 0, start_res.stderr)
        server_pid = int((self.state_dir / "server.pid").read_text(encoding="utf-8").splitlines()[0])

        def _cleanup_started() -> None:
            try:
                os.kill(server_pid, signal.SIGKILL)
            except OSError:
                pass

        self.addCleanup(_cleanup_started)

        launch_bin = self.root / "launch-bin"
        loaded_file = self.root / "launchd.loaded"
        pid_file = self.root / "launchd.pid"
        log_file = self.root / "launchctl.log"
        loaded_file.write_text("1\n", encoding="utf-8")
        pid_file.write_text(f"{server_pid}\n", encoding="utf-8")
        self._install_launchctl_stub(
            launch_bin,
            loaded_file=loaded_file,
            pid_file=pid_file,
            log_file=log_file,
        )

        stop_res = self._ctl("stop", path_prefix=[launch_bin])
        self.assertEqual(stop_res.returncode, 0, stop_res.stderr)
        self.assertIn("stopped", stop_res.stdout)
        self.assertFalse(loaded_file.exists(), "launchd label must be booted out even when server.pid verifies")
        uid = os.getuid()
        logged = log_file.read_text(encoding="utf-8").splitlines()
        self.assertIn(f"bootout gui/{uid}/{self.label}", logged)
        self.assertFalse((self.state_dir / "server.pid").exists())
        self.assertFalse((self.state_dir / "ctl.lock").exists())

    # (b) stop fails closed nonzero when launchd label disappears but tracked PID stays alive
    #     (both with normal ps AND with failing/empty ps on PATH).
    def test_stop_fails_closed_when_launchd_pid_stays_alive_normal_and_broken_ps(self) -> None:
        sleeper = self._spawn_sleeper()
        launch_bin = self.root / "launch-bin-b"
        loaded_file = self.root / "launchd-b.loaded"
        pid_file = self.root / "launchd-b.pid"
        log_file = self.root / "launchctl-b.log"
        pid_file.write_text(f"{sleeper.pid}\n", encoding="utf-8")
        self._install_launchctl_stub(
            launch_bin,
            loaded_file=loaded_file,
            pid_file=pid_file,
            log_file=log_file,
        )

        fail_ps_bin = self.root / "ps-fail-bin"
        _write_exec(fail_ps_bin / "ps", "#!/bin/sh\nexit 1\n")

        empty_ps_bin = self.root / "ps-empty-bin"
        _write_exec(empty_ps_bin / "ps", "#!/bin/sh\nexit 0\n")

        cases = [
            ("normal_ps", [launch_bin]),
            ("failing_ps", [fail_ps_bin, launch_bin]),
            ("empty_ps", [empty_ps_bin, launch_bin]),
        ]
        for case_name, prefix in cases:
            with self.subTest(case=case_name):
                loaded_file.write_text("1\n", encoding="utf-8")
                res = self._ctl("stop", path_prefix=prefix, extra_env={"LIVE_BOARD_CTL_WAIT_TRIES": "3"})
                self.assertNotEqual(res.returncode, 0, f"{case_name}: expected fail-closed nonzero exit")
                self.assertIn("still alive", res.stderr)
                self.assertFalse(loaded_file.exists(), f"{case_name}: bootout should have been invoked")
                self.assertIsNone(sleeper.poll(), f"{case_name}: unverified launchd pid must not be SIGKILLed")
                self.assertFalse((self.state_dir / "ctl.lock").exists())

    # (c) stop fails closed nonzero when launchctl list prints only Label (empty PID),
    #     bootout removes label, and a persistent /api/health server keeps serving.
    def test_stop_fails_closed_when_launchd_empty_pid_and_health_stays_up(self) -> None:
        server = self._start_inline_health_server(self.port)
        launch_bin = self.root / "launch-bin-c"
        loaded_file = self.root / "launchd-c.loaded"
        pid_file = self.root / "launchd-c.pid"
        log_file = self.root / "launchctl-c.log"
        loaded_file.write_text("1\n", encoding="utf-8")
        pid_file.write_text("", encoding="utf-8")  # empty PID -> only Label printed
        self._install_launchctl_stub(
            launch_bin,
            loaded_file=loaded_file,
            pid_file=pid_file,
            log_file=log_file,
        )

        res = self._ctl("stop", path_prefix=[launch_bin], extra_env={"LIVE_BOARD_CTL_WAIT_TRIES": "3"})
        self.assertNotEqual(res.returncode, 0, "expected nonzero when /api/health stays 200 after bootout")
        self.assertIn("/api/health", res.stderr)
        self.assertFalse(loaded_file.exists())
        uid = os.getuid()
        self.assertIn(f"bootout gui/{uid}/{self.label}", log_file.read_text(encoding="utf-8").splitlines())
        self.assertFalse((self.state_dir / "ctl.lock").exists())

        # Once /api/health stops serving, bootout succeeds cleanly.
        server.shutdown()
        loaded_file.write_text("1\n", encoding="utf-8")
        res_ok = self._ctl("stop", path_prefix=[launch_bin])
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        self.assertIn("stopped", res_ok.stdout)

    # (d) acquire_lock refuses to steal ctl.lock when owner PID is alive and ps exits 1.
    def test_acquire_lock_refuses_to_steal_live_owner_when_ps_fails(self) -> None:
        sleeper = self._spawn_sleeper()
        self.state_dir.mkdir(mode=0o700, exist_ok=True)
        lock_dir = self.state_dir / "ctl.lock"
        lock_dir.mkdir(mode=0o700)
        pid_path = lock_dir / "pid"
        pid_path.write_text(f"{sleeper.pid}\n", encoding="utf-8")
        pid_path.chmod(0o600)

        fail_ps_bin = self.root / "ps-fail-lock"
        _write_exec(fail_ps_bin / "ps", "#!/bin/sh\nexit 1\n")

        res = self._ctl("stop", path_prefix=[fail_ps_bin], extra_env={"LIVE_BOARD_CTL_WAIT_TRIES": "3"})
        self.assertNotEqual(res.returncode, 0, "acquire_lock must not steal lock when kill -0 succeeds and ps fails")
        self.assertIn("holds the lock", res.stderr)
        self.assertTrue(lock_dir.is_dir(), "ctl.lock must remain intact")
        self.assertEqual(pid_path.read_text(encoding="utf-8").strip(), str(sleeper.pid))

    # (e) restart under launchd fails closed nonzero when unhealthy
    #     (both crash-loop and unknown-PID unhealthy cases).
    def test_restart_under_launchd_fails_closed_when_unhealthy(self) -> None:
        # Subcase 1: crash-loop (kickstart spawns a process that immediately exits 1; /api/health never up).
        crash_bin = self.root / "launch-bin-crash"
        loaded_file = self.root / "launchd-crash.loaded"
        pid_file = self.root / "launchd-crash.pid"
        log_file = self.root / "launchctl-crash.log"
        loaded_file.write_text("1\n", encoding="utf-8")
        pid_file.write_text("4242\n", encoding="utf-8")
        kickstart_crash = (
            f"  {sys.executable!r} -I -B -c 'import sys; sys.exit(1)' </dev/null >/dev/null 2>&1 9<&- &\n"
            f"  cpid=$!\n"
            f"  wait \"$cpid\" 2>/dev/null || true\n"
            f"  echo \"$cpid\" > {str(pid_file)!r}\n"
            f"  exit 0\n"
        )
        self._install_launchctl_stub(
            crash_bin,
            loaded_file=loaded_file,
            pid_file=pid_file,
            log_file=log_file,
            kickstart_script=kickstart_crash,
        )

        res_crash = self._ctl("restart", path_prefix=[crash_bin])
        self.assertNotEqual(res_crash.returncode, 0, "crash-loop launchd restart must fail closed")
        self.assertIn("healthy", res_crash.stderr)
        uid = os.getuid()
        self.assertIn(f"kickstart -k gui/{uid}/{self.label}", log_file.read_text(encoding="utf-8").splitlines())
        self.assertFalse((self.state_dir / "ctl.lock").exists())

        # Subcase 2: unknown-PID unhealthy (list prints only Label after kickstart; /api/health never up).
        unknown_bin = self.root / "launch-bin-unknown"
        loaded_u = self.root / "launchd-unknown.loaded"
        pid_u = self.root / "launchd-unknown.pid"
        log_u = self.root / "launchctl-unknown.log"
        loaded_u.write_text("1\n", encoding="utf-8")
        pid_u.write_text("4242\n", encoding="utf-8")
        kickstart_unknown = (
            f"  : > {str(pid_u)!r}\n"
            f"  exit 0\n"
        )
        self._install_launchctl_stub(
            unknown_bin,
            loaded_file=loaded_u,
            pid_file=pid_u,
            log_file=log_u,
            kickstart_script=kickstart_unknown,
        )

        res_unknown = self._ctl("restart", path_prefix=[unknown_bin], extra_env={"LIVE_BOARD_CTL_WAIT_TRIES": "3"})
        self.assertNotEqual(res_unknown.returncode, 0, "unknown-PID unhealthy launchd restart must fail closed")
        self.assertIn("healthy", res_unknown.stderr)
        self.assertIn(f"kickstart -k gui/{uid}/{self.label}", log_u.read_text(encoding="utf-8").splitlines())
        self.assertFalse((self.state_dir / "ctl.lock").exists())

        # Subcase 3: unknown-PID healthy succeeds once /api/health returns 200.
        self._start_inline_health_server(self.port)
        res_ok = self._ctl("restart", path_prefix=[unknown_bin])
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        self.assertIn(f"restarted under launchd label={self.label}", res_ok.stdout)

    # (f) Fresh empty ctl.lock refused; stale empty ctl.lock recovered cleanly.
    def test_empty_ctl_lock_fresh_refused_and_stale_recovered(self) -> None:
        self.state_dir.mkdir(mode=0o700, exist_ok=True)
        lock_dir = self.state_dir / "ctl.lock"

        # 1. Fresh empty ctl.lock directory must be refused.
        lock_dir.mkdir(mode=0o700)
        res_fresh_dir = self._ctl("stop", extra_env={"LIVE_BOARD_CTL_WAIT_TRIES": "3"})
        self.assertNotEqual(res_fresh_dir.returncode, 0)
        self.assertIn("holds the lock", res_fresh_dir.stderr)
        self.assertTrue(lock_dir.is_dir())

        # 2. Fresh 0-byte ctl.lock/pid must be refused.
        pid_path = lock_dir / "pid"
        pid_path.write_text("", encoding="utf-8")
        pid_path.chmod(0o600)
        res_fresh_zero = self._ctl("stop", extra_env={"LIVE_BOARD_CTL_WAIT_TRIES": "3"})
        self.assertNotEqual(res_fresh_zero.returncode, 0)
        self.assertIn("holds the lock", res_fresh_zero.stderr)
        self.assertTrue(pid_path.is_file())

        # 3. Stale ctl.lock with unexpected entries must NEVER be deleted.
        pid_path.unlink()
        extra = lock_dir / "unexpected"
        extra.write_text("keep\n", encoding="utf-8")
        old_ts = time.time() - 600
        os.utime(extra, (old_ts, old_ts))
        os.utime(lock_dir, (old_ts, old_ts))
        res_extra = self._ctl("stop", extra_env={"LIVE_BOARD_CTL_WAIT_TRIES": "3"})
        self.assertNotEqual(res_extra.returncode, 0)
        self.assertIn("holds the lock", res_extra.stderr)
        self.assertTrue(extra.is_file())

        # 4. Stale empty ctl.lock directory is recovered cleanly under exclusive flock.
        extra.unlink()
        os.utime(lock_dir, (old_ts, old_ts))
        res_stale_dir = self._ctl("stop")
        self.assertEqual(res_stale_dir.returncode, 0, res_stale_dir.stderr)
        self.assertIn("not running", res_stale_dir.stdout)
        self.assertFalse(lock_dir.exists())

        # 5. Stale 0-byte ctl.lock/pid is recovered cleanly under exclusive flock.
        lock_dir.mkdir(mode=0o700)
        pid_path.write_text("", encoding="utf-8")
        pid_path.chmod(0o600)
        os.utime(pid_path, (old_ts, old_ts))
        os.utime(lock_dir, (old_ts, old_ts))
        res_stale_zero = self._ctl("stop")
        self.assertEqual(res_stale_zero.returncode, 0, res_stale_zero.stderr)
        self.assertIn("not running", res_stale_zero.stdout)
        self.assertFalse(lock_dir.exists())

    # (g) restart with BOTH verified server.pid AND loaded launchd uses kickstart -k
    #     (never boots out to detached nohup).
    def test_restart_preserves_launchd_when_server_pid_also_verifies(self) -> None:
        fake_server = self._write_fake_live_board_server()
        start_res = self._ctl("start", extra_env={"LIVE_BOARD_SERVER_SCRIPT": str(fake_server)})
        self.assertEqual(start_res.returncode, 0, start_res.stderr)
        old_pid = int((self.state_dir / "server.pid").read_text(encoding="utf-8").splitlines()[0])

        launch_bin = self.root / "launch-bin-g"
        loaded_file = self.root / "launchd-g.loaded"
        pid_file = self.root / "launchd-g.pid"
        log_file = self.root / "launchctl-g.log"
        loaded_file.write_text("1\n", encoding="utf-8")
        pid_file.write_text(f"{old_pid}\n", encoding="utf-8")

        def _cleanup_pids() -> None:
            pids = {old_pid}
            if pid_file.exists():
                raw = pid_file.read_text(encoding="utf-8").strip()
                if raw.isdigit():
                    pids.add(int(raw))
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass

        self.addCleanup(_cleanup_pids)

        kickstart_script = (
            f"  old=$(cat {str(pid_file)!r} 2>/dev/null || true)\n"
            "  if [ -n \"$old\" ]; then\n"
            "    kill -TERM \"$old\" 2>/dev/null || true\n"
            "    tries=0\n"
            "    while kill -0 \"$old\" 2>/dev/null && [ \"$tries\" -lt 25 ]; do\n"
            "      tries=$((tries + 1))\n"
            "      sleep 0.02\n"
            "    done\n"
            "  fi\n"
            f"  {sys.executable!r} -I -B {str(fake_server)!r} --host 127.0.0.1 --port {self.port}"
            " </dev/null >/dev/null 2>&1 9<&- &\n"
            "  new_pid=$!\n"
            f"  echo \"$new_pid\" > {str(pid_file)!r}\n"
            "  exit 0\n"
        )
        self._install_launchctl_stub(
            launch_bin,
            loaded_file=loaded_file,
            pid_file=pid_file,
            log_file=log_file,
            kickstart_script=kickstart_script,
        )

        res = self._ctl(
            "restart",
            path_prefix=[launch_bin],
            extra_env={"LIVE_BOARD_SERVER_SCRIPT": str(fake_server)},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        new_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self.assertNotEqual(new_pid, old_pid)
        self.assertIn(f"restarted under launchd pid={new_pid}", res.stdout)
        uid = os.getuid()
        logged = log_file.read_text(encoding="utf-8").splitlines()
        self.assertIn(f"kickstart -k gui/{uid}/{self.label}", logged)
        self.assertFalse(
            any(line.startswith("bootout ") for line in logged),
            f"restart must not bootout launchd when server.pid also verifies: {logged}",
        )
        self.assertTrue(loaded_file.exists(), "launchd job must remain loaded after restart")
        self.assertFalse((self.state_dir / "server.pid").exists(), "restart must not fall back to nohup server.pid")
        self.assertFalse((self.state_dir / "ctl.lock").exists())

    # (h) stop with running server.pid and failing/empty ps on PATH fails closed nonzero
    #     and keeps server.pid intact.
    def test_stop_fails_closed_and_keeps_pid_file_when_ps_fails_or_empty(self) -> None:
        fake_server = self._write_fake_live_board_server()
        start_res = self._ctl("start", extra_env={"LIVE_BOARD_SERVER_SCRIPT": str(fake_server)})
        self.assertEqual(start_res.returncode, 0, start_res.stderr)
        pid_path = self.state_dir / "server.pid"
        pid_text = pid_path.read_text(encoding="utf-8")
        server_pid = int(pid_text.splitlines()[0])

        def _cleanup_started() -> None:
            try:
                os.kill(server_pid, signal.SIGKILL)
            except OSError:
                pass

        self.addCleanup(_cleanup_started)

        fail_ps_bin = self.root / "ps-fail-h"
        _write_exec(fail_ps_bin / "ps", "#!/bin/sh\nexit 1\n")

        empty_ps_bin = self.root / "ps-empty-h"
        _write_exec(empty_ps_bin / "ps", "#!/bin/sh\nexit 0\n")

        for case_name, prefix in (("failing_ps", [fail_ps_bin]), ("empty_ps", [empty_ps_bin])):
            with self.subTest(case=case_name):
                res = self._ctl("stop", path_prefix=prefix)
                self.assertNotEqual(res.returncode, 0, f"{case_name}: stop must fail closed when ps cannot verify pid")
                self.assertIn("could not be verified", res.stderr)
                self.assertTrue(pid_path.is_file(), f"{case_name}: server.pid must remain intact")
                self.assertEqual(pid_path.read_text(encoding="utf-8"), pid_text)
                os.kill(server_pid, 0)
                self.assertFalse((self.state_dir / "ctl.lock").exists())

        # With normal ps restored, stop cleanly terminates the server and removes server.pid.
        res_ok = self._ctl("stop")
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        self.assertIn("stopped", res_ok.stdout)
        self.assertFalse(pid_path.exists())

    # (i) stop with /api/health returning 200 {"ok": false} fails closed nonzero
    #     both with Label-only launchd AND with no launchd / missing server.pid.
    def test_stop_fails_closed_when_health_returns_200_ok_false(self) -> None:
        server = self._start_inline_health_server(
            self.port,
            payload=json.dumps({"ok": False}).encode("utf-8"),
            status=200,
        )
        launch_bin = self.root / "launch-bin-i"
        loaded_file = self.root / "launchd-i.loaded"
        pid_file = self.root / "launchd-i.pid"
        log_file = self.root / "launchctl-i.log"
        pid_file.write_text("", encoding="utf-8")  # Label-only launchd output
        self._install_launchctl_stub(
            launch_bin,
            loaded_file=loaded_file,
            pid_file=pid_file,
            log_file=log_file,
        )

        # Case 1: Label-only launchd loaded, bootout removes label, listener returns 200 {"ok": false}.
        with self.subTest(case="label_only_launchd"):
            loaded_file.write_text("1\n", encoding="utf-8")
            res_launchd = self._ctl("stop", path_prefix=[launch_bin], extra_env={"LIVE_BOARD_CTL_WAIT_TRIES": "3"})
            self.assertNotEqual(res_launchd.returncode, 0, "stop must fail closed on 200 {'ok': false} after bootout")
            self.assertIn("/api/health", res_launchd.stderr)
            self.assertFalse(loaded_file.exists())
            self.assertFalse((self.state_dir / "ctl.lock").exists())

        # Case 2: No launchd loaded and missing server.pid, listener returns 200 {"ok": false}.
        with self.subTest(case="no_launchd_missing_pid_file"):
            self.assertFalse(loaded_file.exists())
            self.assertFalse((self.state_dir / "server.pid").exists())
            res_no_launchd = self._ctl("stop", path_prefix=[launch_bin])
            self.assertNotEqual(
                res_no_launchd.returncode,
                0,
                "stop must fail closed on 200 {'ok': false} even without launchd or server.pid",
            )
            self.assertIn("/api/health", res_no_launchd.stderr)
            self.assertFalse((self.state_dir / "ctl.lock").exists())

        # Once the listener stops, stop with no launchd / missing server.pid succeeds cleanly.
        server.shutdown()
        res_ok = self._ctl("stop", path_prefix=[launch_bin])
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        self.assertIn("not running", res_ok.stdout)

    # (j) launchd restart succeeds when kickstart -k kills old PID and starts a healthy replacement,
    #     even while launchctl list lags and keeps returning the dead old PID for >2s.
    def test_restart_under_launchd_succeeds_when_launchctl_list_lags_on_old_pid(self) -> None:
        fake_server = self._write_fake_live_board_server()
        old_proc = self._spawn_sleeper()
        old_pid = old_proc.pid

        launch_bin = self.root / "launch-bin-j"
        loaded_file = self.root / "launchd-j.loaded"
        replacement_pid_file = self.root / "launchd-j.replacement.pid"
        lag_until_file = self.root / "launchd-j.lag_until"
        log_file = self.root / "launchctl-j.log"
        loaded_file.write_text("1\n", encoding="utf-8")

        def _cleanup_replacement() -> None:
            if not replacement_pid_file.exists():
                return
            raw = replacement_pid_file.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                try:
                    os.kill(int(raw), signal.SIGKILL)
                except OSError:
                    pass

        self.addCleanup(_cleanup_replacement)

        _write_exec(
            launch_bin / "launchctl",
            f"""#!/usr/bin/env bash
set -eu
echo "$*" >> {str(log_file)!r}
cmd="${{1:-}}"
if [ "$cmd" = "list" ] && [ "${{2:-}}" = "{self.label}" ]; then
  if [ ! -f {str(loaded_file)!r} ]; then
    exit 113
  fi
  report_pid={old_pid}
  if [ -f {str(lag_until_file)!r} ] && [ -f {str(replacement_pid_file)!r} ]; then
    lag_done=$({sys.executable!r} -I -B -c '
import sys, time
with open(sys.argv[1], encoding="utf-8") as fh:
    until = float(fh.read().strip())
print("1" if time.time() >= until else "0")
' {str(lag_until_file)!r})
    if [ "$lag_done" = "1" ]; then
      report_pid=$(cat {str(replacement_pid_file)!r})
    fi
  fi
  printf '{{\\n\\t"Label" = "{self.label}";\\n\\t"PID" = %s;\\n}};\\n' "$report_pid"
  exit 0
fi
if [ "$cmd" = "kickstart" ] && [ "${{2:-}}" = "-k" ]; then
  kill -KILL {old_pid} 2>/dev/null || true
  tries=0
  while kill -0 {old_pid} 2>/dev/null && [ "$tries" -lt 25 ]; do
    tries=$((tries + 1))
    sleep 0.02
  done
  {sys.executable!r} -I -B {str(fake_server)!r} --host 127.0.0.1 --port {self.port} </dev/null >/dev/null 2>&1 9<&- &
  new_pid=$!
  echo "$new_pid" > {str(replacement_pid_file)!r}
  {sys.executable!r} -I -B -c 'import time; print(time.time() + 2.5)' > {str(lag_until_file)!r}
  exit 0
fi
exit 1
""",
        )

        res = self._ctl("restart", path_prefix=[launch_bin])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("restarted under launchd", res.stdout)
        self.assertNotIn(f"pid={old_pid}", res.stdout, "must not report stale dead pre-kickstart PID")
        self.assertIsNotNone(old_proc.wait(timeout=5))
        self.assertTrue(replacement_pid_file.is_file())
        new_pid = int(replacement_pid_file.read_text(encoding="utf-8").strip())
        self.assertNotEqual(new_pid, old_pid)
        os.kill(new_pid, 0)
        uid = os.getuid()
        self.assertIn(f"kickstart -k gui/{uid}/{self.label}", log_file.read_text(encoding="utf-8").splitlines())
        self.assertFalse((self.state_dir / "ctl.lock").exists())

    # (k) stop with intermittent ps lstart failure NEVER leaves server running while deleting server.pid.
    def test_stop_handles_intermittent_ps_lstart_failure_without_deleting_pid_file(self) -> None:
        fake_server = self._write_fake_live_board_server()
        real_ps = shutil.which("ps") or "/bin/ps"

        # Subcase 1: ps fails on the 1st lstart call and succeeds on subsequent calls ->
        # stop re-verifies identity and terminates the server cleanly.
        with self.subTest(case="first_lstart_fails_then_succeeds"):
            start_res = self._ctl("start", extra_env={"LIVE_BOARD_SERVER_SCRIPT": str(fake_server)})
            self.assertEqual(start_res.returncode, 0, start_res.stderr)
            pid_path = self.state_dir / "server.pid"
            server_pid = int(pid_path.read_text(encoding="utf-8").splitlines()[0])

            def _cleanup_sub1() -> None:
                try:
                    os.kill(server_pid, signal.SIGKILL)
                except OSError:
                    pass

            self.addCleanup(_cleanup_sub1)

            ps_flaky_bin = self.root / "ps-flaky-k1"
            lstart_count = self.root / "ps-flaky-k1.count"
            _write_exec(
                ps_flaky_bin / "ps",
                f"""#!/usr/bin/env bash
set -eu
case "$*" in
  *lstart*)
    count=0
    if [ -f {str(lstart_count)!r} ]; then
      count=$(cat {str(lstart_count)!r})
    fi
    count=$((count + 1))
    echo "$count" > {str(lstart_count)!r}
    if [ "$count" -eq 1 ]; then
      exit 1
    fi
    ;;
esac
exec {real_ps!r} "$@"
""",
            )

            stop_res = self._ctl("stop", path_prefix=[ps_flaky_bin])
            self.assertEqual(stop_res.returncode, 0, stop_res.stderr)
            self.assertIn("stopped", stop_res.stdout)
            self.assertGreaterEqual(int(lstart_count.read_text(encoding="utf-8").strip()), 2)
            self.assertFalse(pid_path.exists())
            with self.assertRaises(OSError):
                os.kill(server_pid, 0)
            self.assertFalse((self.state_dir / "ctl.lock").exists())

        # Subcase 2: ps fails on 1st+2nd lstart calls and always fails on command= ->
        # indeterminate: must keep server.pid intact and fail closed nonzero.
        with self.subTest(case="command_ps_fails_keeps_pid_file"):
            start_res = self._ctl("start", extra_env={"LIVE_BOARD_SERVER_SCRIPT": str(fake_server)})
            self.assertEqual(start_res.returncode, 0, start_res.stderr)
            pid_path = self.state_dir / "server.pid"
            pid_text = pid_path.read_text(encoding="utf-8")
            server_pid = int(pid_text.splitlines()[0])

            def _cleanup_sub2() -> None:
                try:
                    os.kill(server_pid, signal.SIGKILL)
                except OSError:
                    pass

            self.addCleanup(_cleanup_sub2)

            ps_fail_cmd_bin = self.root / "ps-flaky-k2"
            lstart_count_2 = self.root / "ps-flaky-k2.count"
            _write_exec(
                ps_fail_cmd_bin / "ps",
                f"""#!/usr/bin/env bash
set -eu
case "$*" in
  *lstart*)
    count=0
    if [ -f {str(lstart_count_2)!r} ]; then
      count=$(cat {str(lstart_count_2)!r})
    fi
    count=$((count + 1))
    echo "$count" > {str(lstart_count_2)!r}
    if [ "$count" -le 2 ]; then
      exit 1
    fi
    ;;
  *command*)
    exit 1
    ;;
esac
exec {real_ps!r} "$@"
""",
            )

            stop_res = self._ctl("stop", path_prefix=[ps_fail_cmd_bin])
            self.assertNotEqual(stop_res.returncode, 0, "stop must fail closed when ps command= fails")
            self.assertIn("could not be verified", stop_res.stderr)
            self.assertTrue(pid_path.is_file(), "server.pid must remain intact when ps verification fails")
            self.assertEqual(pid_path.read_text(encoding="utf-8"), pid_text)
            os.kill(server_pid, 0)
            self.assertFalse((self.state_dir / "ctl.lock").exists())

            # Normal stop cleanly terminates the server afterwards.
            cleanup_stop = self._ctl("stop")
            self.assertEqual(cleanup_stop.returncode, 0, cleanup_stop.stderr)
            self.assertFalse(pid_path.exists())

    # (l) launchd restart stops a co-existing detached server.pid listener before kickstart -k
    #     so wait_healthy cannot falsely pass against the leftover detached server.
    def test_restart_under_launchd_stops_detached_server_before_kickstart(self) -> None:
        fake_server = self._write_fake_live_board_server()

        # Subcase 1: detached server running with valid server.pid + launchd loaded (empty PID) +
        # kickstart does NOT start a replacement -> must stop detached server and fail closed nonzero.
        with self.subTest(case="stops_detached_and_fails_closed_when_kickstart_unhealthy"):
            start_res = self._ctl("start", extra_env={"LIVE_BOARD_SERVER_SCRIPT": str(fake_server)})
            self.assertEqual(start_res.returncode, 0, start_res.stderr)
            pid_path = self.state_dir / "server.pid"
            detached_pid = int(pid_path.read_text(encoding="utf-8").splitlines()[0])

            def _cleanup_det1() -> None:
                try:
                    os.kill(detached_pid, signal.SIGKILL)
                except OSError:
                    pass

            self.addCleanup(_cleanup_det1)

            launch_bin = self.root / "launch-bin-l1"
            loaded_file = self.root / "launchd-l1.loaded"
            pid_file = self.root / "launchd-l1.pid"
            log_file = self.root / "launchctl-l1.log"
            loaded_file.write_text("1\n", encoding="utf-8")
            pid_file.write_text("", encoding="utf-8")  # loaded label with empty PID
            self._install_launchctl_stub(
                launch_bin,
                loaded_file=loaded_file,
                pid_file=pid_file,
                log_file=log_file,
                kickstart_script="  exit 0\n",
            )

            res = self._ctl("restart", path_prefix=[launch_bin], extra_env={"LIVE_BOARD_CTL_WAIT_TRIES": "3"})
            self.assertNotEqual(
                res.returncode,
                0,
                "restart must not pass wait_healthy against leftover detached server",
            )
            self.assertIn("healthy", res.stderr)
            with self.assertRaises(OSError):
                os.kill(detached_pid, 0)
            self.assertFalse(pid_path.exists())
            uid = os.getuid()
            self.assertIn(f"kickstart -k gui/{uid}/{self.label}", log_file.read_text(encoding="utf-8").splitlines())
            self.assertFalse((self.state_dir / "ctl.lock").exists())

        # Subcase 2: detached server running + launchd loaded + ps fails ->
        # must fail closed BEFORE kickstart and keep server.pid intact.
        with self.subTest(case="ps_failure_keeps_pid_file_and_aborts_before_kickstart"):
            start_res = self._ctl("start", extra_env={"LIVE_BOARD_SERVER_SCRIPT": str(fake_server)})
            self.assertEqual(start_res.returncode, 0, start_res.stderr)
            pid_path = self.state_dir / "server.pid"
            pid_text = pid_path.read_text(encoding="utf-8")
            detached_pid = int(pid_text.splitlines()[0])

            def _cleanup_det2() -> None:
                try:
                    os.kill(detached_pid, signal.SIGKILL)
                except OSError:
                    pass

            self.addCleanup(_cleanup_det2)

            launch_bin = self.root / "launch-bin-l2"
            loaded_file = self.root / "launchd-l2.loaded"
            pid_file = self.root / "launchd-l2.pid"
            log_file = self.root / "launchctl-l2.log"
            loaded_file.write_text("1\n", encoding="utf-8")
            pid_file.write_text("", encoding="utf-8")
            self._install_launchctl_stub(
                launch_bin,
                loaded_file=loaded_file,
                pid_file=pid_file,
                log_file=log_file,
                kickstart_script="  exit 0\n",
            )
            fail_ps_bin = self.root / "ps-fail-l2"
            _write_exec(fail_ps_bin / "ps", "#!/bin/sh\nexit 1\n")

            res = self._ctl("restart", path_prefix=[fail_ps_bin, launch_bin])
            self.assertNotEqual(res.returncode, 0, "restart must fail closed when server.pid cannot be verified")
            self.assertIn("could not be verified", res.stderr)
            self.assertTrue(pid_path.is_file(), "server.pid must remain intact on ps failure")
            self.assertEqual(pid_path.read_text(encoding="utf-8"), pid_text)
            os.kill(detached_pid, 0)
            logged = log_file.read_text(encoding="utf-8").splitlines() if log_file.exists() else []
            self.assertFalse(
                any(line.startswith("kickstart ") for line in logged),
                f"restart must abort before kickstart when server.pid verification fails: {logged}",
            )
            self.assertFalse((self.state_dir / "ctl.lock").exists())

            # Clean up detached server.
            cleanup_stop = self._ctl("stop")
            self.assertEqual(cleanup_stop.returncode, 0, cleanup_stop.stderr)
            self.assertFalse(pid_path.exists())

    # (m) corrupt/mismatched port line in server.pid pointing to a live live_board_server.py
    #     must fail closed as indeterminate (rc=1) instead of dropping server.pid and
    #     false-passing launchd restart against the leftover listener.
    def test_corrupt_port_in_pid_file_for_live_server_fails_closed(self) -> None:
        fake_server = self._write_fake_live_board_server()
        start_res = self._ctl("start", extra_env={"LIVE_BOARD_SERVER_SCRIPT": str(fake_server)})
        self.assertEqual(start_res.returncode, 0, start_res.stderr)
        pid_path = self.state_dir / "server.pid"
        orig_lines = pid_path.read_text(encoding="utf-8").splitlines()
        detached_pid = int(orig_lines[0])
        orig_lstart = orig_lines[2]

        def _cleanup_corrupt() -> None:
            try:
                os.kill(detached_pid, signal.SIGKILL)
            except OSError:
                pass

        self.addCleanup(_cleanup_corrupt)

        launch_bin = self.root / "launch-bin-m"
        loaded_file = self.root / "launchd-m.loaded"
        pid_file = self.root / "launchd-m.pid"
        log_file = self.root / "launchctl-m.log"
        loaded_file.write_text("1\n", encoding="utf-8")
        pid_file.write_text("", encoding="utf-8")
        self._install_launchctl_stub(
            launch_bin,
            loaded_file=loaded_file,
            pid_file=pid_file,
            log_file=log_file,
            kickstart_script="  exit 0\n",
        )

        wrong_port = 1 if self.port != 1 else 2
        for case_name, bad_port in (("mismatched_numeric_port", str(wrong_port)), ("non_numeric_port", "corrupt")):
            with self.subTest(case=case_name):
                corrupt_text = f"{detached_pid}\n{bad_port}\n{orig_lstart}\n"
                pid_path.write_text(corrupt_text, encoding="utf-8")
                if log_file.exists():
                    log_file.unlink()

                res_restart = self._ctl(
                    "restart",
                    path_prefix=[launch_bin],
                    extra_env={"LIVE_BOARD_CTL_WAIT_TRIES": "3"},
                )
                self.assertNotEqual(
                    res_restart.returncode,
                    0,
                    f"{case_name}: restart must fail closed rather than dropping server.pid and false-passing",
                )
                self.assertIn("could not be verified", res_restart.stderr)
                self.assertTrue(pid_path.is_file(), f"{case_name}: server.pid must remain intact")
                self.assertEqual(pid_path.read_text(encoding="utf-8"), corrupt_text)
                os.kill(detached_pid, 0)
                logged = log_file.read_text(encoding="utf-8").splitlines() if log_file.exists() else []
                self.assertFalse(
                    any(line.startswith("kickstart ") for line in logged),
                    f"{case_name}: restart must abort before kickstart: {logged}",
                )
                self.assertFalse((self.state_dir / "ctl.lock").exists())

                res_stop = self._ctl("stop", extra_env={"LIVE_BOARD_CTL_WAIT_TRIES": "3"})
                self.assertNotEqual(res_stop.returncode, 0, f"{case_name}: stop must fail closed")
                self.assertIn("could not be verified", res_stop.stderr)
                self.assertTrue(pid_path.is_file(), f"{case_name}: stop must keep server.pid intact")
                self.assertEqual(pid_path.read_text(encoding="utf-8"), corrupt_text)
                self.assertFalse((self.state_dir / "ctl.lock").exists())

        # Restore original valid server.pid and stop cleanly.
        pid_path.write_text("\n".join(orig_lines) + "\n", encoding="utf-8")
        cleanup_stop = self._ctl("stop")
        self.assertEqual(cleanup_stop.returncode, 0, cleanup_stop.stderr)
        self.assertFalse(pid_path.exists())

    # (n) Invalid or out-of-range LIVE_BOARD_CTL_POLL_S / LIVE_BOARD_CTL_WAIT_TRIES values
    #     are ignored or clamped safely without breaking ctl commands.
    def test_timing_override_env_vars_ignore_invalid_and_clamp_safely(self) -> None:
        for env_case in (
            {"LIVE_BOARD_CTL_POLL_S": "not-a-number", "LIVE_BOARD_CTL_WAIT_TRIES": "abc"},
            {"LIVE_BOARD_CTL_POLL_S": "0", "LIVE_BOARD_CTL_WAIT_TRIES": "0"},
            {"LIVE_BOARD_CTL_POLL_S": "0.02\n99", "LIVE_BOARD_CTL_WAIT_TRIES": "-10"},
            {"LIVE_BOARD_CTL_POLL_S": "0.0001", "LIVE_BOARD_CTL_WAIT_TRIES": "1"},
            {"LIVE_BOARD_CTL_POLL_S": "99.9", "LIVE_BOARD_CTL_WAIT_TRIES": "999999999999"},
        ):
            with self.subTest(env=env_case):
                res = self._ctl("status", extra_env=env_case)
                self.assertEqual(res.returncode, 3, res.stderr)
                self.assertEqual(res.stdout.strip(), "stopped")


if __name__ == "__main__":
    unittest.main()
