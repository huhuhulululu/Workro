"""Tests for workro.remote_suite (synthetic git repos & fake entries, stdlib only)."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from tests import config_test_dir
from workro import remote_suite as rs

REPO_ROOT = Path(__file__).resolve().parent.parent
FAKE_ENTRY = Path(os.path.realpath(str(REPO_ROOT / "tests" / "fixtures" / "remote_suite" / "fake_entry.sh")))
_SYNTH_ENV_VAL = "synthetic-placeholder"
_GIT_ENV_BASE = {
    "GIT_AUTHOR_NAME": "workro-test",
    "GIT_AUTHOR_EMAIL": "workro-test.invalid",
    "GIT_COMMITTER_NAME": "workro-test",
    "GIT_COMMITTER_EMAIL": "workro-test.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


def _git(repo: Path, *args: str) -> str:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(repo.parent), **_GIT_ENV_BASE}
    proc = subprocess.run(["git", "-C", str(repo), *args], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    return proc.stdout.decode("utf-8").strip()


def _make_synthetic_repo(root: Path, test_body: str, *, src_body: str = "VALUE = 42\n") -> tuple[Path, str]:
    repo = root / "repo"
    (repo / "src" / "samplepkg").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "samplepkg" / "__init__.py").write_text(src_body, encoding="utf-8")
    (repo / "tests" / "test_sample.py").write_text(test_body, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial synthetic commit")
    tree_sha = _git(repo, "rev-parse", "HEAD^{tree}")
    return repo, tree_sha


def _write_cfg(cfg_dir: Path, payload: dict) -> Path:
    cfg_dir.mkdir(parents=True, exist_ok=True)
    path = cfg_dir / "local-exec.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_script(directory: Path, name: str, body: str, *, mode: int = 0o755) -> Path:
    script = directory / name
    script.write_text("#!/bin/sh\nset -eu\n" + body + "\n", encoding="utf-8")
    script.chmod(mode)
    return script


def _write_env_dump_entry(directory: Path, name: str, dump_path: Path) -> Path:
    """Create a non-shell python3 -I executable that writes the exact child environ (NUL-delimited)."""
    py = os.path.abspath(sys.executable) if sys.executable else ""
    if not py or not os.access(py, os.X_OK):
        raise AssertionError(f"non-shell env probe requires executable python3, got {py!r}")
    entry = directory / name
    entry.write_text(
        f"#!{py} -I\n"
        "import json, os, sys\n"
        "try:\n"
        "    with open('/proc/self/environ', 'rb') as ef:\n"
        "        raw = ef.read()\n"
        "except OSError:\n"
        "    raw = b''.join(\n"
        "        f'{k}={v}\\0'.encode('utf-8', 'surrogateescape')\n"
        "        for k, v in sorted(os.environ.items())\n"
        "    )\n"
        f"with open({str(dump_path)!r}, 'wb') as out:\n"
        "    out.write(raw)\n"
        "tarball = sys.argv[2] if len(sys.argv) > 2 else ''\n"
        "print(json.dumps({'cwd': os.path.realpath(os.getcwd()), 'tarball': os.path.realpath(tarball)}))\n",
        encoding="utf-8",
    )
    entry.chmod(0o755)
    return entry


class TestRemoteSuite(unittest.TestCase):
    def setUp(self) -> None:
        self._td = config_test_dir()
        self.root = Path(os.path.realpath(self._td.name))
        self.cfg_dir = self.root / "config"
        self.tmp_root = self.root / "tmp"
        self.tmp_root.mkdir(mode=0o700)
        self.fake_home = self.root / "home"
        self.fake_home.mkdir(mode=0o700)
        self._env_patch = patch.dict(
            os.environ,
            {
                "TMPDIR": str(self.tmp_root),
                "HOME": str(self.fake_home),
                "WORKRO_CONFIG_DIR": str(self.cfg_dir),
                "LANG": "C",
            },
            clear=False,
        )
        self._env_patch.start()
        self._orig_tempdir = tempfile.tempdir
        tempfile.tempdir = str(self.tmp_root)

    def tearDown(self) -> None:
        tempfile.tempdir = self._orig_tempdir
        self._env_patch.stop()
        self._td.cleanup()

    def _scratch_leftovers(self) -> list[str]:
        return [p.name for p in self.tmp_root.iterdir() if p.name.startswith("workro-rsuite-")]

    def test_pass_with_fake_entry_and_repo_untouched(self) -> None:
        repo, tree_sha = _make_synthetic_repo(
            self.root,
            "import unittest\nfrom samplepkg import VALUE\n"
            "class T(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertEqual(VALUE, 42)\n",
        )
        # Untracked file must NOT be exported by git archive, and repo must remain untouched.
        (repo / "untracked.txt").write_text("do-not-export\n", encoding="utf-8")
        before = sorted(str(p.relative_to(repo)) for p in repo.rglob("*"))
        _write_cfg(self.cfg_dir, {"remote_suite": {"script": str(FAKE_ENTRY), "timeout_s": 30, "log_limit_bytes": 4096}})

        status, exit_code, log, reason = rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir)

        self.assertEqual((status, exit_code, reason), ("passed", 0, "suite_passed"))
        self.assertIn("OK", log)
        self.assertEqual(before, sorted(str(p.relative_to(repo)) for p in repo.rglob("*")))
        self.assertEqual([], self._scratch_leftovers())

    def test_fail_returns_nonzero_and_cleans_scratch(self) -> None:
        repo, tree_sha = _make_synthetic_repo(
            self.root,
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_boom(self):\n"
            "        self.fail('synthetic_suite_failure')\n",
        )
        _write_cfg(self.cfg_dir, {"remote_suite": {"script": str(FAKE_ENTRY), "timeout_s": 30, "log_limit_bytes": 4096}})

        runs = []
        status, exit_code, log, reason = rs.run_remote_suite(
            tree_sha, repo_path=repo, config_dir=self.cfg_dir, on_complete=runs.append,
        )

        self.assertEqual(status, "failed")
        self.assertEqual(reason, "suite_failed")
        self.assertIsInstance(exit_code, int)
        self.assertNotEqual(exit_code, 0)
        self.assertIn("synthetic_suite_failure", log)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["status"], "failed")
        self.assertEqual(runs[0]["tree_sha"], tree_sha)
        self.assertLessEqual(runs[0]["started_at"], runs[0]["completed_at"])
        self.assertEqual([], self._scratch_leftovers())

    def test_timeout_kills_entire_process_group_and_cleans_scratch(self) -> None:
        repo, tree_sha = _make_synthetic_repo(
            self.root,
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        lock_file = self.root / "grandchild.lock"
        pid_file = self.root / "grandchild.pid"
        # Entry spawns a background grandchild holding an exclusive flock and blocks in wait.
        grandchild_py = self.root / "grandchild.py"
        grandchild_py.write_text(
            "import fcntl, os, sys, time\n"
            "fh = open(sys.argv[1], 'wb')\n"
            "fcntl.flock(fh, fcntl.LOCK_EX)\n"
            "tmp = sys.argv[2] + '.tmp'\n"
            "with open(tmp, 'w', encoding='utf-8') as pf:\n"
            "    pf.write(str(os.getpid()))\n"
            "os.replace(tmp, sys.argv[2])\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        entry = _write_script(
            self.root,
            "hang_entry.sh",
            f"{shlex.quote(sys.executable)} -I -B {shlex.quote(str(grandchild_py))} "
            f"{shlex.quote(str(lock_file))} {shlex.quote(str(pid_file))} &\n"
            f"printf 'started-hanging-suite\\n'\n"
            f"wait\n",
        )
        _write_cfg(self.cfg_dir, {"remote_suite": {"script": str(entry), "timeout_s": 10, "log_limit_bytes": 4096}})

        status, exit_code, log, reason = rs.run_remote_suite(
            tree_sha, repo_path=repo, config_dir=self.cfg_dir, timeout_s=0.6
        )

        self.assertEqual((status, exit_code, reason), ("timeout", None, "suite_timeout"))
        self.assertTrue(pid_file.is_file(), "grandchild did not start before timeout")
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())

        def _cleanup_child() -> None:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        self.addCleanup(_cleanup_child)

        # Kernel releases flock immediately when SIGKILL terminates the grandchild (even if PID 1 delays reaping).
        lock_released = False
        deadline = time.monotonic() + 2.0
        with open(lock_file, "rb") as probe:
            while time.monotonic() < deadline:
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(probe, fcntl.LOCK_UN)
                    lock_released = True
                    break
                except BlockingIOError:
                    time.sleep(0.02)
        self.assertTrue(lock_released, f"grandchild pid {child_pid} still holds lock (survived timeout)")
        # Also confirm process is either gone (ESRCH) or a dead zombie (Linux PID-namespace container).
        dead = False
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                dead = True
                break
            proc_stat = Path(f"/proc/{child_pid}/stat")
            try:
                if proc_stat.is_file() and proc_stat.read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0] == "Z":
                    dead = True
                    break
            except (FileNotFoundError, ProcessLookupError):
                dead = True
                break
            time.sleep(0.02)
        self.assertTrue(dead, f"grandchild pid {child_pid} still alive after timeout")
        self.assertEqual([], self._scratch_leftovers())

    def test_missing_config_file_and_missing_key(self) -> None:
        repo, tree_sha = _make_synthetic_repo(
            self.root,
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        # Case 1: local-exec.json absent
        runs = []
        self.assertEqual(
            rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir, on_complete=runs.append),
            ("refused", None, "", "suite_config_missing"),
        )
        # Case 2: local-exec.json exists without remote_suite key
        _write_cfg(self.cfg_dir, {"repos": {}})
        self.assertEqual(
            rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir),
            ("refused", None, "", "suite_config_missing"),
        )
        self.assertEqual([], self._scratch_leftovers())
        self.assertEqual(runs, [])

    def test_symlinked_entry_and_symlinked_parent_refused(self) -> None:
        repo, tree_sha = _make_synthetic_repo(
            self.root,
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        marker = self.root / "must-not-run"
        real_script = _write_script(self.root, "real_entry.sh", f"touch '{marker}'")
        link_script = self.root / "linked_entry.sh"
        link_script.symlink_to(real_script)

        _write_cfg(self.cfg_dir, {"remote_suite": {"script": str(link_script), "timeout_s": 10, "log_limit_bytes": 1024}})
        self.assertEqual(
            rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir),
            ("refused", None, "", "suite_entry_invalid"),
        )
        self.assertFalse(marker.exists())

        # Symlinked parent directory also refused
        real_dir = self.root / "real_bin"
        real_dir.mkdir()
        inner_script = _write_script(real_dir, "entry.sh", f"touch '{marker}'")
        sym_dir = self.root / "sym_bin"
        sym_dir.symlink_to(real_dir)
        _write_cfg(
            self.cfg_dir,
            {"remote_suite": {"script": str(sym_dir / inner_script.name), "timeout_s": 10, "log_limit_bytes": 1024}},
        )
        self.assertEqual(
            rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir),
            ("refused", None, "", "suite_entry_invalid"),
        )
        self.assertFalse(marker.exists())

        # Symlinked local-exec.json is also refused
        real_cfg = self.root / "real_local_exec.json"
        real_cfg.write_text(
            json.dumps({"remote_suite": {"script": str(real_script), "timeout_s": 10, "log_limit_bytes": 1024}}),
            encoding="utf-8",
        )
        cfg_file = self.cfg_dir / "local-exec.json"
        cfg_file.unlink()
        cfg_file.symlink_to(real_cfg)
        self.assertEqual(
            rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir),
            ("refused", None, "", "suite_entry_invalid"),
        )
        self.assertFalse(marker.exists())
        self.assertEqual([], self._scratch_leftovers())

    def test_non_executable_and_invalid_entries_refused(self) -> None:
        repo, tree_sha = _make_synthetic_repo(
            self.root,
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        non_exec = _write_script(self.root, "no_exec.sh", "exit 0", mode=0o644)
        for bad_rs in (
            {"script": str(non_exec), "timeout_s": 10, "log_limit_bytes": 1024},
            {"script": str(self.root / "missing.sh"), "timeout_s": 10, "log_limit_bytes": 1024},
            {"script": "relative/entry.sh", "timeout_s": 10, "log_limit_bytes": 1024},
            {"script": "/bin/sh", "timeout_s": 10, "log_limit_bytes": 1024},
            {"script": str(FAKE_ENTRY), "timeout_s": True, "log_limit_bytes": 1024},
            {"script": str(FAKE_ENTRY), "timeout_s": -1, "log_limit_bytes": 1024},
            {"script": str(FAKE_ENTRY), "timeout_s": 10, "log_limit_bytes": 0},
            {"script": str(FAKE_ENTRY), "timeout_s": 10, "log_limit_bytes": True},
            {"script": str(FAKE_ENTRY), "unknown_key": 1},
            "not-a-dict",
        ):
            with self.subTest(bad_rs=bad_rs):
                _write_cfg(self.cfg_dir, {"remote_suite": bad_rs})
                self.assertEqual(
                    rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir),
                    ("refused", None, "", "suite_entry_invalid"),
                )
        self.assertEqual([], self._scratch_leftovers())

    def test_log_truncated_to_log_limit_bytes(self) -> None:
        repo, tree_sha = _make_synthetic_repo(
            self.root,
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        # Emit > 4 KiB of mixed ASCII + UTF-8 output and exit 0 (must not SIGPIPE).
        entry = _write_script(
            self.root,
            "noisy_entry.sh",
            "i=0\n"
            "while [ \"$i\" -lt 200 ]; do\n"
            "    printf 'line-%03d-ABCDEFGHIJKLMNOPQRSTUVWXYZ-中文\\n' \"$i\"\n"
            "    i=$((i + 1))\n"
            "done\n",
        )
        limit = 128
        _write_cfg(self.cfg_dir, {"remote_suite": {"script": str(entry), "timeout_s": 15, "log_limit_bytes": limit}})

        status, exit_code, log, reason = rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir)

        self.assertEqual((status, exit_code, reason), ("passed", 0, "suite_passed"))
        self.assertLessEqual(len(log.encode("utf-8")), limit)
        self.assertGreater(len(log.encode("utf-8")), 0)
        self.assertTrue(log.startswith("line-000-"))
        self.assertEqual([], self._scratch_leftovers())

    def test_no_credential_env_reaches_entry_and_scratch_mode_is_0700(self) -> None:
        repo, tree_sha = _make_synthetic_repo(
            self.root,
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        env_dump = self.root / "entry_env.txt"
        meta_dump = self.root / "entry_meta.txt"
        entry = _write_script(
            self.root,
            "inspect_entry.sh",
            f"env > {shlex.quote(str(env_dump))}\n"
            f"printf 'HOME=%s\\nTMPDIR=%s\\nARGC=%s\\nA1=%s\\nA2=%s\\nA3=%s\\nA4=%s\\n' "
            f"\"${{HOME:-}}\" \"${{TMPDIR:-}}\" \"$#\" \"${{1:-}}\" \"${{2:-}}\" \"${{3:-}}\" \"${{4:-}}\" > {shlex.quote(str(meta_dump))}\n"
            f"mode=$(stat -c '%a' \"$HOME\" 2>/dev/null || stat -f '%Lp' \"$HOME\")\n"
            f"printf 'MODE=%s\\n' \"$mode\" >> {shlex.quote(str(meta_dump))}\n",
        )
        _write_cfg(self.cfg_dir, {"remote_suite": {"script": str(entry), "timeout_s": 15, "log_limit_bytes": 4096}})

        cred_names = (
            "AWS_SECRET_ACCESS_KEY",
            "GITHUB_TOKEN",
            "GH_TOKEN",
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "SSH_AUTH_SOCK",
            "WORKRO_PRIVATE_CRED",
            "PYTHONPATH",
        )
        cred_env = {name: _SYNTH_ENV_VAL for name in cred_names}
        with patch.dict(os.environ, cred_env, clear=False):
            status, exit_code, _log, reason = rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir)

        self.assertEqual((status, exit_code, reason), ("passed", 0, "suite_passed"))
        seen_keys = {
            line.split("=", 1)[0]
            for line in env_dump.read_text(encoding="utf-8").splitlines()
            if "=" in line
        }
        # Shells may inject PWD/SHLVL/_ internally, but ZERO credential vars or extra env may pass through.
        for forbidden in cred_env:
            self.assertNotIn(forbidden, seen_keys)
        self.assertTrue({"PATH", "HOME", "LANG", "TMPDIR"}.issubset(seen_keys))

        meta = dict(
            line.split("=", 1) for line in meta_dump.read_text(encoding="utf-8").splitlines() if "=" in line
        )
        self.assertEqual(meta["HOME"], meta["TMPDIR"])
        self.assertEqual(meta["MODE"], "700")
        self.assertEqual(meta["ARGC"], "4")
        self.assertEqual(meta["A1"], "--tarball")
        self.assertTrue(meta["A2"].startswith(meta["HOME"] + os.sep))
        self.assertEqual(meta["A3"], "--suite-cmd")
        self.assertEqual(meta["A4"], rs.SUITE_CMD)
        self.assertFalse(Path(meta["HOME"]).exists(), "scratch dir was not removed after pass")
        self.assertEqual([], self._scratch_leftovers())

    def test_scratch_dir_removed_on_every_error_path_and_runner_readonly_git(self) -> None:
        repo, tree_sha = _make_synthetic_repo(
            self.root,
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        _write_cfg(self.cfg_dir, {"remote_suite": {"script": str(FAKE_ENTRY), "timeout_s": 15, "log_limit_bytes": 256}})

        # 1. Unknown tree_sha causes git archive failure -> suite_entry_failed + scratch cleaned.
        bad_sha = "1" * 40
        status, exit_code, _log, reason = rs.run_remote_suite(bad_sha, repo_path=repo, config_dir=self.cfg_dir)
        self.assertEqual((status, exit_code, reason), ("failed", None, "suite_entry_failed"))
        self.assertEqual([], self._scratch_leftovers())

        # 2. Runner captures exact argv and reduced env; verifies git only runs -C repo archive.
        calls: list[dict] = []

        def fake_runner(argv, *, cwd=None, env=None, timeout=None):
            calls.append({"argv": list(argv), "cwd": cwd, "env": dict(env or {}), "timeout": timeout})
            if argv[0] == "git":
                return (0, "", "")
            raise RuntimeError("boom-runner")

        with patch.dict(os.environ, {"GITHUB_TOKEN": _SYNTH_ENV_VAL, "AWS_ACCESS_KEY_ID": _SYNTH_ENV_VAL}, clear=False):
            status, exit_code, _log, reason = rs.run_remote_suite(
                tree_sha, repo_path=repo, config_dir=self.cfg_dir, runner=fake_runner
            )
        self.assertEqual((status, exit_code, reason), ("failed", None, "suite_entry_failed"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["argv"][:5], ["git", "-C", str(repo), "archive", "--format=tar"])
        self.assertEqual(calls[0]["argv"][-1], tree_sha)
        self.assertEqual(calls[1]["argv"][0], str(FAKE_ENTRY))
        self.assertEqual(calls[1]["argv"][1], "--tarball")
        self.assertEqual(calls[1]["argv"][3:], ["--suite-cmd", rs.SUITE_CMD])
        self.assertEqual(set(calls[1]["env"].keys()), {"PATH", "HOME", "LANG", "TMPDIR"})
        self.assertEqual(calls[1]["env"]["HOME"], calls[1]["cwd"])
        self.assertEqual(calls[1]["env"]["TMPDIR"], calls[1]["cwd"])
        self.assertFalse(Path(calls[1]["cwd"]).exists(), "scratch dir not removed on runner error")
        self.assertEqual([], self._scratch_leftovers())

        # 3. Runner TimeoutExpired -> suite_timeout + bounded log + scratch cleaned.
        def timeout_runner(argv, *, cwd=None, env=None, timeout=None):
            if argv[0] == "git":
                return (0, "", "")
            raise subprocess.TimeoutExpired(argv, timeout, output=b"X" * 1000)

        status, exit_code, log, reason = rs.run_remote_suite(
            tree_sha, repo_path=repo, config_dir=self.cfg_dir, runner=timeout_runner
        )
        self.assertEqual((status, exit_code, reason), ("timeout", None, "suite_timeout"))
        self.assertEqual(len(log.encode("utf-8")), 256)
        self.assertEqual([], self._scratch_leftovers())

        # 4. Scratch dir placed inside repo_path via TMPDIR is refused and removed.
        inner_tmp = repo / "inner_tmp"
        inner_tmp.mkdir()
        self.addCleanup(shutil.rmtree, inner_tmp, True)
        prev_tmp = tempfile.tempdir
        tempfile.tempdir = str(inner_tmp)
        try:
            status, exit_code, _log, reason = rs.run_remote_suite(
                tree_sha, repo_path=repo, config_dir=self.cfg_dir
            )
        finally:
            tempfile.tempdir = prev_tmp
        self.assertEqual((status, exit_code, reason), ("failed", None, "suite_entry_failed"))
        self.assertEqual([], list(inner_tmp.iterdir()))

    def test_timeout_s_zero_nan_and_above_max_refused(self) -> None:
        repo, tree_sha = _make_synthetic_repo(
            self.root,
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        calls: list[list[str]] = []

        def fake_runner(argv, *, cwd=None, env=None, timeout=None):
            calls.append(list(argv))
            return (0, "", "")

        bad_timeouts = (0, 0.0, float("nan"), 86400.1, 86401, float("inf"))
        for bad_t in bad_timeouts:
            with self.subTest(source="config", timeout_s=bad_t):
                _write_cfg(
                    self.cfg_dir,
                    {"remote_suite": {"script": str(FAKE_ENTRY), "timeout_s": bad_t, "log_limit_bytes": 1024}},
                )
                self.assertEqual(
                    rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir, runner=fake_runner),
                    ("refused", None, "", "suite_entry_invalid"),
                )
        _write_cfg(self.cfg_dir, {"remote_suite": {"script": str(FAKE_ENTRY), "timeout_s": 30, "log_limit_bytes": 1024}})
        for bad_t in bad_timeouts:
            with self.subTest(source="arg", timeout_s=bad_t):
                self.assertEqual(
                    rs.run_remote_suite(
                        tree_sha, repo_path=repo, config_dir=self.cfg_dir, runner=fake_runner, timeout_s=bad_t
                    ),
                    ("refused", None, "", "suite_entry_invalid"),
                )
        self.assertEqual([], calls)
        self.assertEqual([], self._scratch_leftovers())

    def test_huge_int_bool_and_out_of_range_timeouts_refused_without_exec(self) -> None:
        repo, tree_sha = _make_synthetic_repo(
            self.root,
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        calls: list[list[str]] = []

        def fake_runner(argv, *, cwd=None, env=None, timeout=None):
            calls.append(list(argv))
            return (0, "", "")

        refused = ("refused", None, "", "suite_entry_invalid")
        bad_timeouts = (10**400, -(10**400), True, False, -1, -0.5, 86401, 86400.0001, float("-inf"))
        for bad_t in bad_timeouts:
            with self.subTest(source="config", timeout_s=bad_t):
                _write_cfg(
                    self.cfg_dir,
                    {"remote_suite": {"script": str(FAKE_ENTRY), "timeout_s": bad_t, "log_limit_bytes": 1024}},
                )
                self.assertEqual(rs._load_suite_config(self.cfg_dir), (None, "suite_entry_invalid"))
                self.assertEqual(
                    rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir, runner=fake_runner), refused
                )
                # No runner: refusal must happen before git or the entry script is spawned.
                with patch.object(rs.subprocess, "Popen", side_effect=AssertionError("must not exec")):
                    self.assertEqual(rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir), refused)
        _write_cfg(self.cfg_dir, {"remote_suite": {"script": str(FAKE_ENTRY), "timeout_s": 30, "log_limit_bytes": 1024}})
        for bad_t in bad_timeouts:
            with self.subTest(source="arg", timeout_s=bad_t):
                self.assertEqual(
                    rs.run_remote_suite(
                        tree_sha, repo_path=repo, config_dir=self.cfg_dir, runner=fake_runner, timeout_s=bad_t
                    ),
                    refused,
                )
                with patch.object(rs.subprocess, "Popen", side_effect=AssertionError("must not exec")):
                    self.assertEqual(
                        rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir, timeout_s=bad_t), refused
                    )
        self.assertEqual([], calls)
        self.assertEqual([], self._scratch_leftovers())

    def test_valid_timeouts_up_to_max_accepted(self) -> None:
        repo, tree_sha = _make_synthetic_repo(
            self.root,
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        seen: list[float] = []

        def fake_runner(argv, *, cwd=None, env=None, timeout=None):
            seen.append(timeout)
            return (0, "ok", "")

        for good_t in (86400, 86400.0, 1, 0.5, 30):
            with self.subTest(source="config", timeout_s=good_t):
                _write_cfg(
                    self.cfg_dir,
                    {"remote_suite": {"script": str(FAKE_ENTRY), "timeout_s": good_t, "log_limit_bytes": 1024}},
                )
                cfg, err = rs._load_suite_config(self.cfg_dir)
                self.assertIsNone(err)
                self.assertEqual(cfg["timeout_s"], float(good_t))
                self.assertIs(type(cfg["timeout_s"]), float)
                seen.clear()
                status, rc, _out, reason = rs.run_remote_suite(
                    tree_sha, repo_path=repo, config_dir=self.cfg_dir, runner=fake_runner
                )
                self.assertEqual((status, rc, reason), ("passed", 0, "suite_passed"))
                self.assertEqual(seen, [float(good_t), float(good_t)])
        _write_cfg(self.cfg_dir, {"remote_suite": {"script": str(FAKE_ENTRY), "timeout_s": 30, "log_limit_bytes": 1024}})
        for good_t in (86400, 86400.0, 1, 0.25):
            with self.subTest(source="arg", timeout_s=good_t):
                seen.clear()
                status, rc, _out, reason = rs.run_remote_suite(
                    tree_sha, repo_path=repo, config_dir=self.cfg_dir, runner=fake_runner, timeout_s=good_t
                )
                self.assertEqual((status, rc, reason), ("passed", 0, "suite_passed"))
                self.assertEqual(seen, [float(good_t), float(good_t)])
        self.assertEqual([], self._scratch_leftovers())

    def test_timeout_validation_delegates_to_remote_adapter_validate_timeout(self) -> None:
        received: list[tuple] = []

        def fake_validate(value, *, max_timeout_s):
            received.append((value, max_timeout_s))
            if value == 7:
                raise ValueError("refused by adapter")
            return float(value)

        with patch.object(rs.remote_adapter, "validate_timeout", fake_validate, create=True):
            self.assertEqual(rs._validated_timeout(5), 5.0)
            self.assertIsNone(rs._validated_timeout(7))
        self.assertEqual(received, [(5, 86400.0), (7, 86400.0)])

    def test_all_zero_tree_sha_rejected_before_exec(self) -> None:
        repo, _tree_sha = _make_synthetic_repo(
            self.root,
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        _write_cfg(self.cfg_dir, {"remote_suite": {"script": str(FAKE_ENTRY), "timeout_s": 30, "log_limit_bytes": 1024}})
        calls: list[list[str]] = []

        def fake_runner(argv, *, cwd=None, env=None, timeout=None):
            calls.append(list(argv))
            return (0, "", "")

        for zero_sha in ("0" * 40, "0" * 64):
            with self.subTest(tree_sha=zero_sha):
                self.assertEqual(
                    rs.run_remote_suite(zero_sha, repo_path=repo, config_dir=self.cfg_dir, runner=fake_runner),
                    ("failed", None, "", "suite_entry_failed"),
                )
        self.assertEqual([], calls)
        self.assertEqual(
            rs.run_remote_suite("0" * 40, repo_path=repo, config_dir=self.cfg_dir),
            ("failed", None, "", "suite_entry_failed"),
        )
        self.assertEqual([], self._scratch_leftovers())

    def test_root_repo_path_containing_scratch_fails(self) -> None:
        _write_cfg(self.cfg_dir, {"remote_suite": {"script": str(FAKE_ENTRY), "timeout_s": 30, "log_limit_bytes": 1024}})
        calls: list[list[str]] = []

        def fake_runner(argv, *, cwd=None, env=None, timeout=None):
            calls.append(list(argv))
            return (0, "", "")

        for root_repo in (os.sep, "/."):
            with self.subTest(repo_path=root_repo):
                status, exit_code, log, reason = rs.run_remote_suite(
                    "a" * 40, repo_path=root_repo, config_dir=self.cfg_dir, runner=fake_runner
                )
                self.assertEqual((status, exit_code, log, reason), ("failed", None, "", "suite_entry_failed"))
        self.assertEqual([], calls)
        self.assertEqual([], self._scratch_leftovers())

    def test_nonzero_entry_exit_code_preserved_exactly(self) -> None:
        repo, tree_sha = _make_synthetic_repo(
            self.root,
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        for code in (7, 42):
            with self.subTest(exit_code=code):
                entry = _write_script(self.root, f"exit_{code}.sh", f"printf 'rc-{code}\\n'\nexit {code}")
                _write_cfg(self.cfg_dir, {"remote_suite": {"script": str(entry), "timeout_s": 15, "log_limit_bytes": 1024}})
                status, exit_code, log, reason = rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir)
                self.assertEqual(status, "failed")
                self.assertNotEqual(status, "passed")
                self.assertEqual(exit_code, code)
                self.assertEqual(reason, "suite_failed")
                self.assertIn(f"rc-{code}", log)
        self.assertEqual([], self._scratch_leftovers())

    def test_entry_receives_only_allowed_env_vars(self) -> None:
        repo, tree_sha = _make_synthetic_repo(
            self.root,
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        env_dump = self.root / "strict_entry_env.bin"
        entry = _write_env_dump_entry(self.root, "dump_env_only", env_dump)
        _write_cfg(self.cfg_dir, {"remote_suite": {"script": str(entry), "timeout_s": 15, "log_limit_bytes": 4096}})
        expected_lang = "C.UTF-8"
        expected_path = os.pathsep.join([str(self.root / "sentinel-bin"), os.environ.get("PATH") or "/usr/bin:/bin"])
        extra_env = {
            "LANG": expected_lang,
            "PATH": expected_path,
            "WORKRO_EXTRA_PROBE": _SYNTH_ENV_VAL,
            "CUSTOM_UNLISTED_VAR": _SYNTH_ENV_VAL,
            "LC_ALL": "C",
            "LC_CTYPE": "POSIX",
            "SHLVL": "99",
            "PWD": str(self.root),
            "_": "sentinel-underscore",
        }
        with patch.dict(os.environ, extra_env, clear=False):
            status, exit_code, log, reason = rs.run_remote_suite(tree_sha, repo_path=repo, config_dir=self.cfg_dir)

        self.assertEqual((status, exit_code, reason), ("passed", 0, "suite_passed"))
        meta = json.loads(log.strip())
        expected_scratch = str(Path(meta["tarball"]).parent)
        self.assertEqual(meta["cwd"], expected_scratch)
        self.assertEqual(Path(expected_scratch).parent, self.tmp_root)
        self.assertTrue(Path(expected_scratch).name.startswith("workro-rsuite-"))
        self.assertNotEqual(expected_scratch, str(self.fake_home))
        self.assertNotEqual(expected_scratch, str(self.tmp_root))

        env_map = dict(
            chunk.decode("utf-8", "surrogateescape").split("=", 1)
            for chunk in env_dump.read_bytes().split(b"\x00")
            if chunk
        )
        if sys.platform == "darwin":
            # macOS CoreFoundation injects __CF_USER_TEXT_ENCODING into every Python process at startup.
            env_map.pop("__CF_USER_TEXT_ENCODING", None)
        self.assertEqual(set(env_map), {"PATH", "HOME", "LANG", "TMPDIR"})
        self.assertEqual(env_map["PATH"], expected_path)
        self.assertEqual(env_map["HOME"], expected_scratch)
        self.assertEqual(env_map["TMPDIR"], expected_scratch)
        self.assertEqual(env_map["LANG"], expected_lang)
        self.assertFalse(Path(expected_scratch).exists(), "scratch dir was not removed after pass")
        self.assertEqual([], self._scratch_leftovers())


if __name__ == "__main__":
    unittest.main()
