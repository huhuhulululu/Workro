"""Tests for W6-1 ops & deploy script reliability fixes (synthetic fixtures only)."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request


ROOT = Path(__file__).resolve().parents[1]
DEPLOY_HOST_SH = ROOT / "scripts" / "deploy-host.sh"
DEPLOY_MAIN_SH = ROOT / "scripts" / "deploy-main.sh"
LIVE_BOARD_CTL = ROOT / "scripts" / "live-board" / "live-board-ctl.sh"
MERGE_PR_SH = ROOT / "scripts" / "ops" / "merge-pr.sh"
REAL_GIT = shutil.which("git") or "git"
REPO = "example-org/demo"


def _write_exec(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o700)


def _git_env(home: Path) -> dict:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Workro Test",
        "GIT_AUTHOR_EMAIL": "workro-test.invalid",
        "GIT_COMMITTER_NAME": "Workro Test",
        "GIT_COMMITTER_EMAIL": "workro-test.invalid",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    }


def _git(cwd: Path, *args: str, home: Path) -> str:
    cp = subprocess.run(
        [REAL_GIT, "-C", str(cwd), *args],
        env=_git_env(home),
        capture_output=True,
        text=True,
        check=True,
    )
    return cp.stdout.strip()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class DeployMainReliabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from tests import test_deploy_gate

        cls.gate = test_deploy_gate.DeployGateTest()
        cls.gate.setUp()
        cls.gate.install()
        # Keep real deploy-main.sh + real deploy_gate.py verification; only stub drift-check.sh
        # so repeated deploy-main reliability assertions stay fast (<15s total).
        checker = cls.gate.dest / "scripts" / "drift-check.sh"
        _write_exec(
            checker,
            '#!/bin/sh\nif [ "${1:-}" = "--apply" ]; then mkdir -p "$DEST_ROOT/release"; fi\nexit 0\n',
        )
        cls.default_git_wrapper = (cls.gate.root / "git").read_text(encoding="utf-8")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.gate.doCleanups()

    def setUp(self) -> None:
        _write_exec(self.gate.root / "git", self.default_git_wrapper)
        self.gate.env["WORKRO_DEPLOY_FETCH_DELAYS"] = "0 0"
        lock = self.gate.dest / ".deploy-lock"
        if lock.exists():
            shutil.rmtree(lock, ignore_errors=True)

    def _install_git_fetch_harness(
        self,
        *,
        fail_times: int = 0,
        lag_sha: str = "",
        lag_times: int = 0,
    ) -> Path:
        count_file = self.gate.root / "fetch-attempts"
        count_file.unlink(missing_ok=True)
        wrapper = self.gate.root / "git"
        _write_exec(
            wrapper,
            f"""#!{sys.executable}
import os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
real_git = {self.gate.env["REAL_GIT"]!r}
count_file = Path({str(count_file)!r})
fail_times = {fail_times}
lag_sha = {lag_sha!r}
lag_times = {lag_times}

if len(args) >= 3 and args[0] == "-C" and args[2] == "fetch":
    n = int(count_file.read_text()) + 1 if count_file.exists() else 1
    count_file.write_text(str(n))
    if n <= fail_times:
        sys.stderr.write("fatal: simulated transient fetch error\\n")
        sys.exit(128)
    repo_dir = args[1]
    if lag_sha and n <= lag_times:
        ref_spec = lag_sha
    else:
        ref_spec = "refs/heads/main"
    cp = subprocess.run([real_git, "-C", repo_dir, "fetch", "-q", "--no-tags", ".", ref_spec])
    sys.exit(cp.returncode)

sys.exit(subprocess.run([real_git, *args]).returncode)
""",
        )
        return count_file

    def test_fetch_transient_failure_retries_and_succeeds(self) -> None:
        count_file = self._install_git_fetch_harness(fail_times=2)
        res = self.gate.deploy(expected=0)
        self.assertIn("deploy-main: drift rc=0", res.stdout)
        self.assertEqual(int(count_file.read_text()), 3)
        self.assertIn("retrying", res.stderr)

    def test_fetch_persistent_failure_refuses_after_bounded_retries(self) -> None:
        count_file = self._install_git_fetch_harness(fail_times=5)
        res = self.gate.deploy(expected=3)
        self.assertEqual(int(count_file.read_text()), 3)
        self.assertIn("git fetch origin main 失败", res.stderr)

    def test_fetch_lagging_behind_head_retries_and_recovers(self) -> None:
        old_sha = self.gate.env["TARGET"]
        (self.gate.src / "bin" / "sample").write_text("two\n", encoding="utf-8")
        self.gate.commit()
        count_file = self._install_git_fetch_harness(lag_sha=old_sha, lag_times=1)
        res = self.gate.deploy(expected=0)
        self.assertIn("deploy-main: drift rc=0", res.stdout)
        self.assertEqual(int(count_file.read_text()), 2)
        self.assertIn("lagging behind HEAD", res.stderr)

    def test_stale_empty_deploy_lock_and_empty_pid_recovered_while_live_refused(self) -> None:
        lock = self.gate.dest / ".deploy-lock"
        stale_ts = time.time() - 120.0

        # 1. Stale empty .deploy-lock dir (no PID, age >= 60s) is safely reclaimed under flock(9).
        lock.mkdir()
        os.utime(lock, (stale_ts, stale_ts))
        res = self.gate.deploy(expected=0)
        self.assertIn("deploy-main: drift rc=0", res.stdout)
        self.assertFalse(lock.exists())

        # 2. Stale 0-byte .deploy-lock/pid (crashed mid-write, age >= 60s) is safely reclaimed.
        lock.mkdir()
        pid_file = lock / "pid"
        pid_file.write_text("", encoding="utf-8")
        os.utime(pid_file, (stale_ts, stale_ts))
        os.utime(lock, (stale_ts, stale_ts))
        res2 = self.gate.deploy(expected=0)
        self.assertIn("deploy-main: drift rc=0", res2.stdout)
        self.assertFalse(lock.exists())

        # 3. Stale empty .deploy-lock with pending .stage.*/previous must still refuse.
        lock.mkdir()
        os.utime(lock, (stale_ts, stale_ts))
        pending_prev = self.gate.dest / ".stage.pending1" / "previous"
        pending_prev.mkdir(parents=True)
        res_pending = self.gate.deploy(expected=3)
        self.assertIn("部署目录被锁定", res_pending.stderr)
        self.assertTrue(lock.is_dir())
        shutil.rmtree(self.gate.dest / ".stage.pending1")
        lock.rmdir()

        # 4. Live PID lock still refuses with stderr message intact.
        lock.mkdir()
        (lock / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
        res_live = self.gate.deploy(expected=3)
        self.assertIn("部署目录被锁定", res_live.stderr)
        self.assertTrue((lock / "pid").exists())

    def test_deploy_lock_fails_closed_when_kill_succeeds_and_ps_fails_or_empty(self) -> None:
        lock = self.gate.dest / ".deploy-lock"
        lock.mkdir()
        live_pid = str(os.getpid())
        (lock / "pid").write_text(f"{live_pid}\n", encoding="utf-8")
        orig_path = self.gate.env["PATH"]
        with tempfile.TemporaryDirectory(prefix="w6-fake-ps-main-") as tmp:
            fake_bin = Path(os.path.realpath(tmp))
            try:
                # 1. ps exits 1 while kill -0 succeeds -> must refuse (exit 3) and preserve .deploy-lock.
                _write_exec(fake_bin / "ps", "#!/bin/sh\nexit 1\n")
                self.gate.env["PATH"] = str(fake_bin) + os.pathsep + orig_path
                res_fail = self.gate.deploy(expected=3)
                self.assertIn("部署目录被锁定", res_fail.stderr)
                self.assertIn("ps check failed", res_fail.stderr)
                self.assertTrue((lock / "pid").exists())
                self.assertEqual((lock / "pid").read_text(encoding="utf-8").strip(), live_pid)

                # 2. ps exits 0 with empty stdout while kill -0 succeeds -> must refuse and preserve .deploy-lock.
                _write_exec(fake_bin / "ps", "#!/bin/sh\nexit 0\n")
                res_empty = self.gate.deploy(expected=3)
                self.assertIn("部署目录被锁定", res_empty.stderr)
                self.assertIn("ps check failed", res_empty.stderr)
                self.assertTrue((lock / "pid").exists())
                self.assertEqual((lock / "pid").read_text(encoding="utf-8").strip(), live_pid)
            finally:
                self.gate.env["PATH"] = orig_path


class DeployHostReliabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._td = tempfile.TemporaryDirectory(prefix="w6-deploy-host-")
        cls.root = Path(os.path.realpath(cls._td.name))
        cls.home = cls.root / "home"
        cls.home.mkdir()
        cls.dest = cls.home / "dest"
        cls.bin = cls.home / "bin"
        cls.bin.mkdir()
        cls.origin = cls.root / "origin.git"
        cls.origin.mkdir()
        _git(cls.origin, "init", "-q", "--bare", "-b", "main", home=cls.home)

        cls.seed = cls.root / "seed"
        cls.seed.mkdir()
        _git(cls.seed, "init", "-q", "-b", "main", home=cls.home)
        _git(cls.seed, "remote", "add", "origin", str(cls.origin), home=cls.home)

        # Stub deploy-main.sh that mimics stale lock removal + pointer update.
        cls.deploy_stub = (
            "#!/bin/sh\nset -eu\n"
            'rm -rf "$DEST_ROOT/.deploy-lock"\n'
            'mkdir -p "$DEST_ROOT/state/deploy-main" "$HOME/.local/state/workro"\n'
            'git -C "$3" rev-parse HEAD > "$DEST_ROOT/state/deploy-main/last-deployed"\n'
            'printf "%s\\n" "$DEST_ROOT" > "$HOME/.local/state/workro/deploy-root"\n'
            'echo deployed >> "$HOME/deploy.log"\n'
        )
        cls.drift_stub = "#!/bin/sh\nexit 0\n"
        cls.gate_stub = "#!/bin/sh\nexit 0\n"
        cls.host_src = DEPLOY_HOST_SH.read_text(encoding="utf-8")

        files = {
            "deploy-main.sh": cls.deploy_stub,
            "lib/deploy-gate.sh": cls.gate_stub,
            "lib/deploy_gate.py": cls.gate_stub,
            "drift-check.sh": cls.drift_stub,
            "deploy-host.sh": cls.host_src,
        }
        for rel, body in files.items():
            p_seed = cls.seed / "scripts" / rel
            p_seed.parent.mkdir(parents=True, exist_ok=True)
            p_seed.write_text(body, encoding="utf-8")
            p_seed.chmod(0o700)
            _write_exec(cls.dest / "scripts" / rel, body)
        (cls.dest / "scripts" / "repository").write_text(REPO + "\n", encoding="utf-8")
        (cls.dest / "state" / "deploy-main").mkdir(parents=True, exist_ok=True)

        pkg = cls.dest / "release" / "src" / "workro"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "__main__.py").write_text(
            "import json\nprint(json.dumps({'enforced': True, 'source': 'marker'}))\n",
            encoding="utf-8",
        )
        for name in ("engine_pin.py", "policy.py", "schema.py", "orca_probe.py"):
            shutil.copyfile(ROOT / "src" / "workro" / name, pkg / name)

        _git(cls.seed, "add", "-A", home=cls.home)
        _git(cls.seed, "commit", "-q", "-m", "c0", home=cls.home)
        cls.c0 = _git(cls.seed, "rev-parse", "HEAD", home=cls.home)
        _git(cls.seed, "push", "-q", "origin", "main", home=cls.home)

        (cls.seed / "README.md").write_text("c1\n", encoding="utf-8")
        _git(cls.seed, "add", "README.md", home=cls.home)
        _git(cls.seed, "commit", "-q", "-m", "c1", home=cls.home)
        cls.c1 = _git(cls.seed, "rev-parse", "HEAD", home=cls.home)

        (cls.seed / "README.md").write_text("c2\n", encoding="utf-8")
        _git(cls.seed, "add", "README.md", home=cls.home)
        _git(cls.seed, "commit", "-q", "-m", "c2", home=cls.home)
        cls.c2 = _git(cls.seed, "rev-parse", "HEAD", home=cls.home)
        _git(cls.seed, "push", "-q", "origin", "refs/heads/main:refs/heads/staged", home=cls.home)

        cls.git_log = cls.home / "git-calls.jsonl"
        cls.clone_count = cls.home / "clone-count"
        cls.fetch_count = cls.home / "fetch-count"
        _write_exec(
            cls.bin / "git",
            f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
with open({str(cls.git_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

real_git = {REAL_GIT!r}
origin = {str(cls.origin)!r}
clone_fail_times = int(os.environ.get("CLONE_FAIL_TIMES", "0"))
fetch_fail_times = int(os.environ.get("FETCH_FAIL_TIMES", "0"))
publish_on = int(os.environ.get("PUBLISH_ON_FETCH", "0"))
publish_sha = os.environ.get("PUBLISH_SHA", "")

if args and args[0] == "clone":
    cp_path = Path({str(cls.clone_count)!r})
    n = int(cp_path.read_text()) + 1 if cp_path.exists() else 1
    cp_path.write_text(str(n))
    if n <= clone_fail_times:
        # Simulate partial dir creation before transient rc=128 failure.
        Path(args[-1]).mkdir(parents=True, exist_ok=True)
        sys.stderr.write("fatal: simulated transient clone failure\\n")
        sys.exit(128)
    rewritten = [origin if a == f"https://github.com/{REPO}.git" else a for a in args]
    sys.exit(subprocess.run([real_git, *rewritten]).returncode)

if len(args) >= 3 and args[0] == "-C" and args[2] == "fetch":
    fp_path = Path({str(cls.fetch_count)!r})
    n = int(fp_path.read_text()) + 1 if fp_path.exists() else 1
    fp_path.write_text(str(n))
    if n <= fetch_fail_times:
        sys.stderr.write("fatal: simulated transient fetch failure\\n")
        sys.exit(128)
    if publish_on and publish_sha and n >= publish_on:
        subprocess.run([real_git, "-C", origin, "update-ref", "refs/heads/main", publish_sha], check=True)
    sys.exit(subprocess.run([real_git, *args]).returncode)

sys.exit(subprocess.run([real_git, *args]).returncode)
""",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._td.cleanup()

    def setUp(self) -> None:
        _git(self.origin, "update-ref", "refs/heads/main", self.c0, home=self.home)
        for path in (
            self.git_log,
            self.clone_count,
            self.fetch_count,
            self.dest / "state" / "deploy-main" / "last-deployed",
        ):
            path.unlink(missing_ok=True)
        lock = self.dest / ".deploy-lock"
        if lock.exists():
            shutil.rmtree(lock, ignore_errors=True)

    def _invoke(self, sha: str, extra_env: dict | None = None) -> tuple[dict, subprocess.CompletedProcess]:
        env = {
            "HOME": str(self.home),
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        if extra_env:
            env.update(extra_env)
        cp = subprocess.run(
            [str(self.dest / "scripts" / "deploy-host.sh"), "deploy", sha],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        return json.loads(cp.stdout), cp

    def test_does_not_bypass_stale_deploy_lock_recovery_but_blocks_live_lock(self) -> None:
        lock = self.dest / ".deploy-lock"

        # 1. Stale PID lock must NOT be short-circuited as host_busy; deploy-main.sh runs and recovers.
        lock.mkdir()
        (lock / "pid").write_text("99999999\n", encoding="utf-8")
        data, cp = self._invoke(self.c0)
        self.assertTrue(data["ok"], cp.stderr)
        self.assertEqual(data["reason"], "ok")
        self.assertFalse(lock.exists())

        # 2. Stale empty .deploy-lock dir (age >= 60s) must also reach deploy-main.sh even when pointer == commit.
        stale_ts = time.time() - 120.0
        lock.mkdir()
        os.utime(lock, (stale_ts, stale_ts))
        data2, cp2 = self._invoke(self.c0)
        self.assertTrue(data2["ok"], cp2.stderr)
        self.assertEqual(data2["reason"], "ok")
        self.assertFalse(lock.exists())

        # 3. Live PID lock must immediately return host_busy without cloning.
        self.git_log.unlink(missing_ok=True)
        lock.mkdir()
        (lock / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
        data_live, _ = self._invoke(self.c0)
        self.assertFalse(data_live["ok"])
        self.assertEqual(data_live["reason"], "host_busy")
        self.assertFalse(self.git_log.exists())

        # 4. Active flock on dest root must return host_busy even if PID is stale.
        (lock / "pid").write_text("99999999\n", encoding="utf-8")
        dest_fd = os.open(self.dest, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(dest_fd, fcntl.LOCK_EX)
            data_flock, _ = self._invoke(self.c0)
            self.assertFalse(data_flock["ok"])
            self.assertEqual(data_flock["reason"], "host_busy")
            self.assertFalse(self.git_log.exists())
        finally:
            os.close(dest_fd)

    def test_deploy_lock_fails_closed_when_kill_succeeds_and_ps_fails_or_empty(self) -> None:
        lock = self.dest / ".deploy-lock"
        lock.mkdir()
        live_pid = str(os.getpid())
        (lock / "pid").write_text(f"{live_pid}\n", encoding="utf-8")
        base_path = str(self.bin) + os.pathsep + os.environ["PATH"]
        with tempfile.TemporaryDirectory(prefix="w6-fake-ps-host-") as tmp:
            fake_bin = Path(os.path.realpath(tmp))

            # 1. ps exits 1 while kill -0 succeeds -> must return host_busy and preserve .deploy-lock.
            _write_exec(fake_bin / "ps", "#!/bin/sh\nexit 1\n")
            data_fail, cp_fail = self._invoke(
                self.c0,
                extra_env={"PATH": str(fake_bin) + os.pathsep + base_path},
            )
            self.assertNotEqual(cp_fail.returncode, 0)
            self.assertFalse(data_fail["ok"])
            self.assertEqual(data_fail["reason"], "host_busy")
            self.assertIn("ps check failed", cp_fail.stderr)
            self.assertTrue((lock / "pid").exists())
            self.assertEqual((lock / "pid").read_text(encoding="utf-8").strip(), live_pid)
            self.assertFalse(self.git_log.exists())

            # 2. ps exits 0 with empty stdout while kill -0 succeeds -> must return host_busy and preserve .deploy-lock.
            _write_exec(fake_bin / "ps", "#!/bin/sh\nexit 0\n")
            data_empty, cp_empty = self._invoke(
                self.c0,
                extra_env={"PATH": str(fake_bin) + os.pathsep + base_path},
            )
            self.assertNotEqual(cp_empty.returncode, 0)
            self.assertFalse(data_empty["ok"])
            self.assertEqual(data_empty["reason"], "host_busy")
            self.assertIn("ps check failed", cp_empty.stderr)
            self.assertTrue((lock / "pid").exists())
            self.assertEqual((lock / "pid").read_text(encoding="utf-8").strip(), live_pid)
            self.assertFalse(self.git_log.exists())

    def test_clone_transient_rc128_retries_and_succeeds(self) -> None:
        data, cp = self._invoke(
            self.c0,
            extra_env={"CLONE_FAIL_TIMES": "2", "WORKRO_DEPLOY_CLONE_DELAYS": "0 0"},
        )
        self.assertTrue(data["ok"], cp.stderr)
        self.assertEqual(data["reason"], "ok")
        self.assertEqual(int(self.clone_count.read_text()), 3)
        self.assertIn("clone origin main failed rc=128", cp.stderr)

    def test_short_circuits_when_expected_is_already_ancestor_of_head(self) -> None:
        _git(self.origin, "update-ref", "refs/heads/main", self.c2, home=self.home)
        t0 = time.monotonic()
        # Use default (1, 2, 3) delays: short-circuit must skip all 6s of sleeps and 0 fetches.
        data, cp = self._invoke(self.c1)
        elapsed = time.monotonic() - t0
        self.assertFalse(data["ok"])
        self.assertEqual(data["reason"], "main_moved")
        self.assertFalse(self.fetch_count.exists())
        self.assertLess(elapsed, 2.5, f"expected immediate short-circuit, took {elapsed:.2f}s")
        self.assertIn("ancestor of HEAD", cp.stderr)

    def test_short_circuits_when_expected_becomes_ancestor_of_fetch_head_and_retries_fetch_rc128(self) -> None:
        # Case 1: FETCH_HEAD advances past c1 to c2 on attempt 1 -> short-circuit without sleeping 5s+5s.
        t0 = time.monotonic()
        data, cp = self._invoke(
            self.c1,
            extra_env={
                "PUBLISH_ON_FETCH": "1",
                "PUBLISH_SHA": self.c2,
                "WORKRO_DEPLOY_FETCH_DELAYS": "0 5 5",
            },
        )
        elapsed = time.monotonic() - t0
        self.assertFalse(data["ok"])
        self.assertEqual(data["reason"], "main_moved")
        self.assertEqual(int(self.fetch_count.read_text()), 1)
        self.assertLess(elapsed, 2.5, f"expected short-circuit after fetch 1, took {elapsed:.2f}s")
        self.assertIn("ancestor of FETCH_HEAD", cp.stderr)

        # Case 2: Fetch fails transiently with rc=128 on attempt 1, succeeds with c1 on attempt 2.
        _git(self.origin, "update-ref", "refs/heads/main", self.c0, home=self.home)
        self.fetch_count.unlink(missing_ok=True)
        data2, cp2 = self._invoke(
            self.c1,
            extra_env={
                "FETCH_FAIL_TIMES": "1",
                "PUBLISH_ON_FETCH": "2",
                "PUBLISH_SHA": self.c1,
                "WORKRO_DEPLOY_FETCH_DELAYS": "0 0 0",
            },
        )
        self.assertTrue(data2["ok"], cp2.stderr)
        self.assertEqual(data2["pointer"], self.c1)
        self.assertEqual(int(self.fetch_count.read_text()), 2)


class LiveBoardCtlReliabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="w6-live-board-")
        self.addCleanup(self._td.cleanup)
        self.root = Path(os.path.realpath(self._td.name))
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir(mode=0o700)
        self.state_dir = self.root / "state"
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.label = "org.example.workro.live-board"
        self.port = _free_port()
        fake_workro = self.bin_dir / "workro"
        fake_orca = self.bin_dir / "orca"
        _write_exec(fake_workro, "#!/bin/sh\nexit 0\n")
        _write_exec(fake_orca, "#!/bin/sh\nexit 0\n")
        cfg_file = self.cfg_dir / "live-board.json"
        cfg_file.write_text(
            json.dumps({
                "version": 1,
                "host_label": "host-test",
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

    def _base_env(self, **extra: str) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith("LIVE_BOARD_")}
        env["PATH"] = str(self.bin_dir) + os.pathsep + env["PATH"]
        env.update(extra)
        return env

    def _cleanup_pid_file(self, path: Path) -> None:
        if not path.exists():
            return
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        for _ in range(20):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def test_cmd_stop_boots_out_launchd_service_cleanly(self) -> None:
        log = self.root / "launchctl.log"
        loaded_state = self.root / "launchd-loaded"
        loaded_state.write_text("4242\n", encoding="utf-8")
        _write_exec(
            self.bin_dir / "launchctl",
            f"""#!/usr/bin/env bash
set -eu
echo "$*" >> {str(log)!r}
if [ "$1" = "list" ] && [ "$2" = "{self.label}" ]; then
  if [ ! -f {str(loaded_state)!r} ]; then
    exit 113
  fi
  pid=$(cat {str(loaded_state)!r})
  printf '{{\\n\\t"PID" = %s;\\n}}\\n' "$pid"
  exit 0
fi
if [ "$1" = "bootout" ]; then
  if [ "${{FAKE_BOOTOUT_FAIL:-0}}" = "1" ]; then
    exit 1
  fi
  rm -f {str(loaded_state)!r}
  exit 0
fi
if [ "$1" = "remove" ]; then
  exit 1
fi
exit 1
""",
        )

        # Clean bootout succeeds and unloads label.
        res = subprocess.run(
            ["bash", str(LIVE_BOARD_CTL), "stop", "--workro-config", str(self.cfg_dir)],
            env=self._base_env(),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(f"stopped under launchd label={self.label}", res.stdout)
        uid = os.getuid()
        self.assertIn(f"bootout gui/{uid}/{self.label}", log.read_text(encoding="utf-8").splitlines())

        # Subsequent status reports stopped (rc=3).
        st = subprocess.run(
            ["bash", str(LIVE_BOARD_CTL), "status", "--workro-config", str(self.cfg_dir)],
            env=self._base_env(),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(st.returncode, 3)

        # If bootout and remove both fail while label stays loaded, stop fails closed.
        loaded_state.write_text("4242\n", encoding="utf-8")
        res_fail = subprocess.run(
            ["bash", str(LIVE_BOARD_CTL), "stop", "--workro-config", str(self.cfg_dir)],
            env=self._base_env(FAKE_BOOTOUT_FAIL="1"),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(res_fail.returncode, 0)
        self.assertIn("launchctl bootout failed", res_fail.stderr)

    def test_cmd_restart_under_launchd_calls_wait_healthy_and_fails_when_unhealthy(self) -> None:
        pid_state = self.root / "launchd-pid"
        spawned_pid_file = self.root / "spawned-pid"
        self.addCleanup(self._cleanup_pid_file, spawned_pid_file)

        delayed_server = self.root / "delayed_health_server.py"
        delayed_server.write_text(
            """import http.server, json, sys, time
port = int(sys.argv[1])
delay = float(sys.argv[2])
time.sleep(delay)
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/api/health":
            body = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()
    def log_message(self, *args):
        pass
http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
""",
            encoding="utf-8",
        )

        _write_exec(
            self.bin_dir / "launchctl",
            f"""#!/usr/bin/env bash
set -eu
if [ "$1" = "list" ] && [ "$2" = "{self.label}" ]; then
  pid=$(cat {str(pid_state)!r})
  printf '{{\\n\\t"PID" = %s;\\n}}\\n' "$pid"
  exit 0
fi
if [ "$1" = "kickstart" ] && [ "$2" = "-k" ]; then
  if [ "${{FAKE_MODE:-healthy}}" = "healthy" ]; then
    nohup {sys.executable} -I -B {str(delayed_server)!r} {self.port} 0.1 >/dev/null 2>&1 </dev/null &
    child=$!
  else
    nohup sleep 30 >/dev/null 2>&1 </dev/null &
    child=$!
  fi
  echo "$child" > {str(pid_state)!r}
  echo "$child" > {str(spawned_pid_file)!r}
  exit 0
fi
exit 1
""",
        )

        # Case 1: Kickstarted server becomes healthy after 0.1s -> restart waits and succeeds with 200 ready.
        pid_state.write_text("4242\n", encoding="utf-8")
        res = subprocess.run(
            ["bash", str(LIVE_BOARD_CTL), "restart", "--workro-config", str(self.cfg_dir)],
            env=self._base_env(FAKE_MODE="healthy"),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        real_pid = spawned_pid_file.read_text(encoding="utf-8").strip()
        self.assertIn(f"restarted under launchd pid={real_pid}", res.stdout)
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/health", timeout=2) as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(json.load(resp)["ok"])
        self._cleanup_pid_file(spawned_pid_file)

        # Case 2: Kickstarted process stays alive but never serves /api/health -> restart fails loudly.
        pid_state.write_text("4242\n", encoding="utf-8")
        res_bad = subprocess.run(
            ["bash", str(LIVE_BOARD_CTL), "restart", "--workro-config", str(self.cfg_dir)],
            env=self._base_env(FAKE_MODE="unhealthy", LIVE_BOARD_HEALTH_MAX_TRIES="2"),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(res_bad.returncode, 0)
        self.assertIn("did not become healthy", res_bad.stderr)

    def test_recovers_stale_empty_ctl_lock_and_zero_byte_pid(self) -> None:
        self.state_dir.mkdir(parents=True, mode=0o700)
        lock = self.state_dir / "ctl.lock"

        # 1. Empty ctl.lock dir (no pid file) must recover immediately instead of wedging 10s+.
        lock.mkdir(mode=0o700)
        t0 = time.monotonic()
        res = subprocess.run(
            ["bash", str(LIVE_BOARD_CTL), "stop", "--workro-config", str(self.cfg_dir)],
            env=self._base_env(),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertFalse(lock.exists())

        # 2. Empty 0-byte ctl.lock/pid must also recover cleanly.
        lock.mkdir(mode=0o700)
        (lock / "pid").write_text("", encoding="utf-8")
        res2 = subprocess.run(
            ["bash", str(LIVE_BOARD_CTL), "stop", "--workro-config", str(self.cfg_dir)],
            env=self._base_env(),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertFalse(lock.exists())

    def test_cmd_stop_fails_closed_when_launchd_label_disappears_but_pid_stays_alive(self) -> None:
        loaded_state = self.root / "launchd-loaded"
        lingering = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        def _cleanup_lingering() -> None:
            if lingering.poll() is None:
                lingering.terminate()
                try:
                    lingering.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    lingering.kill()
                    lingering.wait(timeout=3)

        self.addCleanup(_cleanup_lingering)
        loaded_state.write_text(f"{lingering.pid}\n", encoding="utf-8")

        _write_exec(
            self.bin_dir / "launchctl",
            f"""#!/usr/bin/env bash
set -eu
if [ "$1" = "list" ] && [ "$2" = "{self.label}" ]; then
  if [ ! -f {str(loaded_state)!r} ]; then
    exit 113
  fi
  pid=$(cat {str(loaded_state)!r})
  printf '{{\\n\\t"PID" = %s;\\n}}\\n' "$pid"
  exit 0
fi
if [ "$1" = "bootout" ]; then
  rm -f {str(loaded_state)!r}
  exit 0
fi
exit 1
""",
        )

        res = subprocess.run(
            ["bash", str(LIVE_BOARD_CTL), "stop", "--workro-config", str(self.cfg_dir)],
            env=self._base_env(),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("still alive after bootout", res.stderr)
        self.assertIn(str(lingering.pid), res.stderr)
        self.assertIsNone(lingering.poll())

    def test_cmd_restart_fails_closed_when_pid_unknown_and_launchctl_from_path_is_unhealthy(self) -> None:
        _write_exec(
            self.bin_dir / "launchctl",
            f"""#!/usr/bin/env bash
set -eu
if [ "$1" = "list" ] && [ "$2" = "{self.label}" ]; then
  printf '{{\\n\\t"Label" = "{self.label}";\\n}}\\n'
  exit 0
fi
if [ "$1" = "kickstart" ] && [ "$2" = "-k" ]; then
  exit 0
fi
exit 1
""",
        )

        # Case 1: Neither old nor new PID is parsed and launchctl resolves from PATH (not /bin/launchctl);
        # unhealthy service must fail closed nonzero!
        res_unhealthy = subprocess.run(
            ["bash", str(LIVE_BOARD_CTL), "restart", "--workro-config", str(self.cfg_dir)],
            env=self._base_env(LIVE_BOARD_HEALTH_MAX_TRIES="2"),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(res_unhealthy.returncode, 0)
        self.assertIn("did not become healthy", res_unhealthy.stderr)
        self.assertIn(self.label, res_unhealthy.stderr)

        # Case 2: Same unknown-PID PATH launchctl succeeds once /api/health returns 200.
        health_server = self.root / "health_server_nopid.py"
        health_server.write_text(
            """import http.server, json, sys
port = int(sys.argv[1])
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/api/health":
            body = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()
    def log_message(self, *args):
        pass
http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
""",
            encoding="utf-8",
        )
        srv = subprocess.Popen(
            [sys.executable, "-I", "-B", str(health_server), str(self.port)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        def _cleanup_srv() -> None:
            if srv.poll() is None:
                srv.terminate()
                try:
                    srv.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    srv.kill()
                    srv.wait(timeout=3)

        self.addCleanup(_cleanup_srv)
        res_healthy = subprocess.run(
            ["bash", str(LIVE_BOARD_CTL), "restart", "--workro-config", str(self.cfg_dir)],
            env=self._base_env(LIVE_BOARD_HEALTH_MAX_TRIES="20"),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(res_healthy.returncode, 0, res_healthy.stderr)
        self.assertIn(f"restarted under launchd label={self.label}", res_healthy.stdout)


class MergePrReliabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._td = tempfile.TemporaryDirectory(prefix="w6-merge-pr-")
        cls.root = Path(os.path.realpath(cls._td.name))
        cls.home = cls.root / "home"
        cls.home.mkdir()
        cls.fake_bin = cls.root / "bin"
        cls.fake_bin.mkdir()
        cls.cfg = cls.root / "cfg"
        cls.cfg.mkdir()
        (cls.cfg / "denylist.txt").write_text("synth-forbidden-word\n", encoding="utf-8")
        cls.droot = cls.root / "droot"
        state = cls.droot / "state" / "deploy-main"
        state.mkdir(parents=True)
        actors = state / "trusted-actors"
        actors.write_text("operator\nreviewer\n", encoding="utf-8")
        actors.chmod(0o600)

        cls.origin = cls.root / "origin.git"
        cls.origin.mkdir()
        _git(cls.origin, "init", "-q", "--bare", "-b", "main", home=cls.home)
        _git(cls.origin, "config", "uploadpack.allowAnySHA1InWant", "true", home=cls.home)

        cls.seed = cls.root / "seed"
        cls.seed.mkdir()
        _git(cls.seed, "init", "-q", "-b", "main", home=cls.home)
        (cls.seed / "README.md").write_text("base\n", encoding="utf-8")
        _git(cls.seed, "add", "-A", home=cls.home)
        _git(cls.seed, "commit", "-q", "-m", "base", home=cls.home)
        cls.base_sha = _git(cls.seed, "rev-parse", "HEAD", home=cls.home)
        _git(cls.seed, "remote", "add", "origin", str(cls.origin), home=cls.home)
        _git(cls.seed, "push", "-q", "origin", "main", home=cls.home)

        _git(cls.seed, "checkout", "-q", "-b", "feat", home=cls.home)
        (cls.seed / "feat.txt").write_text("clean feature\n", encoding="utf-8")
        _git(cls.seed, "add", "-A", home=cls.home)
        _git(cls.seed, "commit", "-q", "-m", "feature commit", home=cls.home)
        cls.head_sha = _git(cls.seed, "rev-parse", "HEAD", home=cls.home)
        _git(cls.seed, "push", "-q", "origin", "feat", home=cls.home)

        cls.engine = cls.root / "engine"
        _git(cls.root, "clone", "-q", str(cls.origin), str(cls.engine), home=cls.home)
        _git(cls.engine, "fetch", "-q", "origin", "main", cls.head_sha, home=cls.home)
        cls.tree_sha = _git(
            cls.engine, "merge-tree", "--write-tree", "origin/main", cls.head_sha, home=cls.home
        ).splitlines()[0]

    @classmethod
    def tearDownClass(cls) -> None:
        cls._td.cleanup()

    def setUp(self) -> None:
        _git(self.origin, "update-ref", "refs/heads/main", self.base_sha, home=self.home)
        _git(self.origin, "update-ref", "refs/heads/feat", self.head_sha, home=self.home)
        _git(self.seed, "checkout", "-q", "-f", "feat", home=self.home)
        _git(self.seed, "reset", "--hard", "-q", self.head_sha, home=self.home)
        _git(self.engine, "update-ref", "refs/remotes/origin/main", self.base_sha, home=self.home)
        for path in (
            self.fake_bin / "git",
            self.root / "pr-state.json",
            self.root / "merge-count",
            self.root / "git-fetch-count",
            self.root / "git-log-calls.jsonl",
        ):
            path.unlink(missing_ok=True)

    def _gate_body(self, tree_sha: str) -> str:
        return "\n".join([
            tree_sha,
            "10 passed in 1.00s",
            "2 passed in 0.20s",
            "leak=0",
            "suite_seconds=5",
        ]) + "\n"

    def _install_fake_gh(self, calls_log: Path) -> None:
        _write_exec(
            self.fake_bin / "gh",
            f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
calls_log = Path({str(calls_log)!r})
with calls_log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

repo = os.environ["WORKRO_OPS_REPO"]
head = os.environ["FAKE_HEAD"]
base = os.environ["FAKE_BASE"]
tree = os.environ["FAKE_TREE"]
state_file = Path(os.environ["FAKE_PR_STATE"])

if args[:2] == ["pr", "merge"]:
    cnt_path = Path(os.environ["FAKE_MERGE_COUNT"])
    n = int(cnt_path.read_text()) + 1 if cnt_path.exists() else 1
    cnt_path.write_text(str(n))
    mode = os.environ.get("FAKE_MERGE_MODE", "ok")
    if mode == "fail_but_merged":
        state_file.write_text(json.dumps({{"state": "closed", "merged": True, "merge_commit_sha": "c" * 40}}))
        sys.stderr.write("HTTP 502 Bad Gateway\\n")
        sys.exit(1)
    if mode == "fail_and_closed":
        state_file.write_text(json.dumps({{"state": "closed", "merged": False, "merge_commit_sha": None}}))
        sys.stderr.write("HTTP 502 Bad Gateway\\n")
        sys.exit(1)
    state_file.write_text(json.dumps({{"state": "closed", "merged": True, "merge_commit_sha": "c" * 40}}))
    sys.exit(0)

if args[:2] == ["api", "graphql"]:
    print(json.dumps({{"data": {{"repository": {{"pullRequest": {{"reviewThreads": {{
        "totalCount": 1,
        "pageInfo": {{"hasNextPage": False, "endCursor": "c1"}},
        "nodes": [{{"isResolved": True}}],
    }}}}}}}}}}))
    sys.exit(0)

if args[:2] == ["run", "download"]:
    dest = Path(args[args.index("-D") + 1])
    (dest / "record.txt").write_text(os.environ["FAKE_GATE_BODY"], encoding="utf-8")
    sys.exit(0)

ep = args[1]
if ep == "user":
    print(json.dumps({{"login": "operator", "type": "User"}}))
    sys.exit(0)
if ep == f"repos/{{repo}}/pulls/42":
    st = json.loads(state_file.read_text()) if state_file.exists() else {{"state": "open", "merged": False, "merge_commit_sha": None}}
    print(json.dumps({{
        "number": 42, "state": st["state"], "merged": st["merged"],
        "merge_commit_sha": st["merge_commit_sha"],
        "title": "synthetic pr", "body": "synthetic body",
        "base": {{"ref": "main", "repo": {{"full_name": repo}}}},
        "head": {{"sha": head}},
    }}))
    sys.exit(0)
if ep == f"repos/{{repo}}/commits/{{head.lower()}}/statuses?per_page=100":
    print(json.dumps([{{"context": "88/review", "state": "success", "creator": {{"login": "reviewer", "type": "User"}}}}]))
    sys.exit(0)
if ep == f"repos/{{repo}}/git/ref/heads/main":
    print(json.dumps({{"ref": "refs/heads/main", "object": {{"type": "commit", "sha": base}}}}))
    sys.exit(0)
if ep == f"repos/{{repo}}/actions/runs/7001":
    print(json.dumps({{
        "id": 7001, "path": ".github/workflows/merge-gate.yml", "event": "workflow_dispatch",
        "head_branch": "main", "status": "completed", "conclusion": "success",
        "repository": {{"full_name": repo}}, "head_repository": {{"full_name": repo}},
    }}))
    sys.exit(0)
if ep == f"repos/{{repo}}/git/commits/" + ("c" * 40):
    print(json.dumps({{"sha": "c" * 40, "parents": [{{"sha": base}}], "tree": {{"sha": tree}}}}))
    sys.exit(0)
sys.stderr.write("unexpected gh: " + repr(args) + "\\n")
sys.exit(1)
""",
        )

    def _base_env(self, calls_log: Path, **extra: str) -> dict:
        env = {
            "PATH": str(self.fake_bin) + os.pathsep + os.environ["PATH"],
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "WORKRO_OPS_REPO": REPO,
            "WORKRO_OPS_ENGINE": str(self.engine),
            "WORKRO_CONFIG_DIR": str(self.cfg),
            "WORKRO_DEPLOY_ROOT": str(self.droot),
            "WORKRO_MERGE_FETCH_DELAYS": "0 0",
            "WORKRO_MERGE_RETRY_DELAYS": "0 0 0",
            "FAKE_HEAD": self.head_sha,
            "FAKE_BASE": self.base_sha,
            "FAKE_TREE": self.tree_sha,
            "FAKE_MERGE_COUNT": str(self.root / "merge-count"),
            "FAKE_PR_STATE": str(self.root / "pr-state.json"),
            "FAKE_GATE_BODY": self._gate_body(self.tree_sha),
        }
        env.update(extra)
        return env

    def test_git_fetch_retries_on_transient_failure_and_rest_lag(self) -> None:
        calls_log = self.root / "gh-fetch.jsonl"
        calls_log.write_text("", encoding="utf-8")
        self._install_fake_gh(calls_log)
        fetch_count = self.root / "git-fetch-count"

        # Case 1: File-mode transient git fetch rc=128 fails once then succeeds on retry.
        _write_exec(
            self.fake_bin / "git",
            f"""#!{sys.executable}
import os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
real_git = {REAL_GIT!r}
origin = {str(self.origin)!r}
cnt_path = Path({str(fetch_count)!r})
if "fetch" in args:
    n = int(cnt_path.read_text()) + 1 if cnt_path.exists() else 1
    cnt_path.write_text(str(n))
    fail_times = int(os.environ.get("FAKE_FETCH_FAIL_TIMES", "0"))
    if n <= fail_times:
        sys.stderr.write("fatal: transient fetch failure\\n")
        sys.exit(128)
    adv_on = int(os.environ.get("FAKE_ADVANCE_MAIN_ON_FETCH", "0"))
    adv_sha = os.environ.get("FAKE_ADVANCE_MAIN_SHA", "")
    if adv_on and adv_sha and n >= adv_on:
        subprocess.run([real_git, "-C", origin, "update-ref", "refs/heads/main", adv_sha], check=True)
sys.exit(subprocess.run([real_git, *args]).returncode)
""",
        )

        gate = self.root / "gate.txt"
        gate.write_text(self._gate_body(self.tree_sha), encoding="utf-8")
        res = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", self.head_sha, str(gate)],
            env=self._base_env(calls_log, FAKE_FETCH_FAIL_TIMES="1"),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(int(fetch_count.read_text()), 2)

        # Case 2: --run mode GitHub REST main is ahead of git origin/main until fetch #3.
        _git(self.seed, "checkout", "-q", "main", home=self.home)
        (self.seed / "other.txt").write_text("main advance\n", encoding="utf-8")
        _git(self.seed, "add", "other.txt", home=self.home)
        _git(self.seed, "commit", "-q", "-m", "advance main", home=self.home)
        new_main = _git(self.seed, "rev-parse", "HEAD", home=self.home)
        _git(self.seed, "push", "-q", "origin", "refs/heads/main:refs/heads/next-main", home=self.home)
        _git(self.engine, "fetch", "-q", "origin", new_main, home=self.home)
        new_tree = _git(
            self.engine, "merge-tree", "--write-tree", new_main, self.head_sha, home=self.home
        ).splitlines()[0]

        fetch_count.unlink(missing_ok=True)
        (self.root / "pr-state.json").unlink(missing_ok=True)
        (self.root / "merge-count").unlink(missing_ok=True)
        res_run = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", self.head_sha, "--run", "7001"],
            env=self._base_env(
                calls_log,
                FAKE_BASE=new_main,
                FAKE_TREE=new_tree,
                FAKE_GATE_BODY=self._gate_body(new_tree),
                FAKE_ADVANCE_MAIN_ON_FETCH="3",
                FAKE_ADVANCE_MAIN_SHA=new_main,
            ),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res_run.returncode, 0, res_run.stdout + res_run.stderr)
        self.assertEqual(int(fetch_count.read_text()), 3)
        self.assertIn("lags behind GitHub main", res_run.stderr)

    def test_batched_git_log_scans_multi_commit_pr_in_one_subprocess(self) -> None:
        calls_log = self.root / "gh-log.jsonl"
        calls_log.write_text("", encoding="utf-8")
        self._install_fake_gh(calls_log)
        git_calls = self.root / "git-log-calls.jsonl"
        _write_exec(
            self.fake_bin / "git",
            f"""#!{sys.executable}
import json, subprocess, sys
with open({str(git_calls)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
sys.exit(subprocess.run([{REAL_GIT!r}, *sys.argv[1:]]).returncode)
""",
        )

        # Create 6 clean commits on feat branch.
        _git(self.seed, "checkout", "-q", "feat", home=self.home)
        for idx in range(5):
            (self.seed / f"c{idx}.txt").write_text(f"clean {idx}\n", encoding="utf-8")
            _git(self.seed, "add", f"c{idx}.txt", home=self.home)
            _git(self.seed, "commit", "-q", "-m", f"commit {idx}\n\nbody line {idx}", home=self.home)
        multi_head = _git(self.seed, "rev-parse", "HEAD", home=self.home)
        _git(self.seed, "push", "-q", "origin", "feat", home=self.home)
        _git(self.engine, "fetch", "-q", "origin", multi_head, home=self.home)

        res_clean = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", multi_head, "--pre-check-only", self.base_sha],
            env=self._base_env(calls_log, FAKE_HEAD=multi_head),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res_clean.returncode, 0, res_clean.stdout + res_clean.stderr)
        invocations = [json.loads(ln) for ln in git_calls.read_text(encoding="utf-8").splitlines() if ln.strip()]
        log_calls = [c for c in invocations if "log" in c]
        rev_list_calls = [c for c in invocations if "rev-list" in c]
        self.assertEqual(len(rev_list_calls), 0, rev_list_calls)
        self.assertEqual(len(log_calls), 1, log_calls)

        # Add a commit containing a denylist token in its commit message and verify batched log catches it.
        (self.seed / "c_bad.txt").write_text("clean content\n", encoding="utf-8")
        _git(self.seed, "add", "c_bad.txt", home=self.home)
        _git(self.seed, "commit", "-q", "-m", "bad commit\n\nmentions synth-forbidden-word here", home=self.home)
        bad_head = _git(self.seed, "rev-parse", "HEAD", home=self.home)
        _git(self.seed, "push", "-q", "origin", "feat", home=self.home)
        _git(self.engine, "fetch", "-q", "origin", bad_head, home=self.home)

        git_calls.unlink(missing_ok=True)
        res_bad = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", bad_head, "--pre-check-only", self.base_sha],
            env=self._base_env(calls_log, FAKE_HEAD=bad_head),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res_bad.returncode, 9, res_bad.stdout + res_bad.stderr)
        self.assertIn("denylist_hit", res_bad.stdout)
        invocations_bad = [json.loads(ln) for ln in git_calls.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len([c for c in invocations_bad if "log" in c]), 1)

    def test_batched_git_log_falls_back_to_rev_list_when_unsupported(self) -> None:
        calls_log = self.root / "gh-log-fallback.jsonl"
        calls_log.write_text("", encoding="utf-8")
        self._install_fake_gh(calls_log)
        _write_exec(
            self.fake_bin / "git",
            f"""#!{sys.executable}
import os, subprocess, sys
args = sys.argv[1:]
if "log" in args and "-z" in args:
    sys.exit(1)
if os.environ.get("FAKE_FAIL_REV_LIST") == "1" and "rev-list" in args:
    sys.exit(1)
sys.exit(subprocess.run([{REAL_GIT!r}, *args]).returncode)
""",
        )

        # Clean commit succeeds via legacy rev-list + log -1 fallback.
        res_clean = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", self.head_sha, "--pre-check-only", self.base_sha],
            env=self._base_env(calls_log),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res_clean.returncode, 0, res_clean.stdout + res_clean.stderr)
        self.assertEqual(res_clean.stderr, "")

        # Denylist hit in commit message is still caught via legacy fallback.
        _git(self.seed, "checkout", "-q", "feat", home=self.home)
        (self.seed / "fallback_bad.txt").write_text("clean content\n", encoding="utf-8")
        _git(self.seed, "add", "fallback_bad.txt", home=self.home)
        _git(self.seed, "commit", "-q", "-m", "fallback bad\n\nsynth-forbidden-word", home=self.home)
        bad_head = _git(self.seed, "rev-parse", "HEAD", home=self.home)
        _git(self.seed, "push", "-q", "origin", "feat", home=self.home)
        _git(self.engine, "fetch", "-q", "origin", bad_head, home=self.home)

        res_bad = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", bad_head, "--pre-check-only", self.base_sha],
            env=self._base_env(calls_log, FAKE_HEAD=bad_head),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res_bad.returncode, 9, res_bad.stdout + res_bad.stderr)
        self.assertIn("denylist_hit", res_bad.stdout)

        # Failing both batched log and rev-list still fails closed.
        res_fail = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", self.head_sha, "--pre-check-only", self.base_sha],
            env=self._base_env(calls_log, FAKE_FAIL_REV_LIST="1"),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res_fail.returncode, 9, res_fail.stdout + res_fail.stderr)
        self.assertIn("cannot read PR commits for denylist", res_fail.stdout)

    def test_file_mode_merge_retry_checks_already_merged_before_retrying(self) -> None:
        calls_log = self.root / "gh-merged-retry.jsonl"
        calls_log.write_text("", encoding="utf-8")
        self._install_fake_gh(calls_log)
        gate = self.root / "gate.txt"
        gate.write_text(self._gate_body(self.tree_sha), encoding="utf-8")

        # Case 1: Attempt 1 returns transient 502 after GitHub already merged the PR.
        # Retry must inspect PR status, detect merged=True, and exit 0 without calling pr merge again.
        res_ok = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", self.head_sha, str(gate)],
            env=self._base_env(calls_log, FAKE_MERGE_MODE="fail_but_merged"),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
        self.assertIn("already merged", res_ok.stdout)
        self.assertEqual(int((self.root / "merge-count").read_text()), 1)

        # Case 2: Attempt 1 returns transient 502 and PR was closed without merging -> refuse fail-closed.
        (self.root / "pr-state.json").unlink(missing_ok=True)
        (self.root / "merge-count").unlink(missing_ok=True)
        calls_log.write_text("", encoding="utf-8")
        res_closed = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", self.head_sha, str(gate)],
            env=self._base_env(calls_log, FAKE_MERGE_MODE="fail_and_closed"),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res_closed.returncode, 9, res_closed.stdout + res_closed.stderr)
        self.assertIn("no longer open", res_closed.stdout)
        self.assertEqual(int((self.root / "merge-count").read_text()), 1)


if __name__ == "__main__":
    unittest.main()
