"""Tests for W2-1 ops & deploy reliability improvements (synthetic fixtures only)."""
from __future__ import annotations

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
DEPLOY_HOST_SH = ROOT / "scripts" / "deploy-host.sh"
DEPLOY_MAIN_SH = ROOT / "scripts" / "deploy-main.sh"
MERGE_PR_SH = ROOT / "scripts" / "ops" / "merge-pr.sh"
CAPACITY_PY = ROOT / "scripts" / "fleet" / "capacity.py"
LIVE_BOARD_CTL = ROOT / "scripts" / "live-board" / "live-board-ctl.sh"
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


class DeployHostReliabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="w2-deploy-host-")
        self.addCleanup(self._td.cleanup)
        self.root = Path(os.path.realpath(self._td.name))
        self.home = self.root / "home"
        self.home.mkdir()
        self.dest = self.home / "dest"
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.origin = self.root / "origin.git"
        self.origin.mkdir()
        _git(self.origin, "init", "-q", "--bare", "-b", "main", home=self.home)

        self.seed = self.root / "seed"
        self.seed.mkdir()
        _git(self.seed, "init", "-q", "-b", "main", home=self.home)
        _git(self.seed, "remote", "add", "origin", str(self.origin), home=self.home)

        # Install real deploy-host.sh and synthetic gate/deploy/drift scripts into both repo and dest.
        self.deploy_stub = (
            "#!/bin/sh\nset -eu\n"
            'if test -e "$HOME/refuse"; then echo "refused by fixture" >&2; exit 3; fi\n'
            'mkdir -p "$DEST_ROOT/state/deploy-main" "$HOME/.local/state/workro"\n'
            'git -C "$3" rev-parse HEAD > "$DEST_ROOT/state/deploy-main/last-deployed"\n'
            'printf "%s\\n" "$DEST_ROOT" > "$HOME/.local/state/workro/deploy-root"\n'
        )
        self.drift_stub = "#!/bin/sh\nexit 0\n"
        self.gate_stub = "#!/bin/sh\nexit 0\n"
        self.host_src = DEPLOY_HOST_SH.read_text(encoding="utf-8")

        files = {
            "deploy-main.sh": self.deploy_stub,
            "lib/deploy-gate.sh": self.gate_stub,
            "lib/deploy_gate.py": self.gate_stub,
            "drift-check.sh": self.drift_stub,
            "deploy-host.sh": self.host_src,
        }
        for rel, body in files.items():
            p_seed = self.seed / "scripts" / rel
            p_seed.parent.mkdir(parents=True, exist_ok=True)
            p_seed.write_text(body, encoding="utf-8")
            p_seed.chmod(0o700)
            p_dest = self.dest / "scripts" / rel
            _write_exec(p_dest, body)
        (self.dest / "scripts" / "repository").write_text(REPO + "\n", encoding="utf-8")
        (self.dest / "state" / "deploy-main").mkdir(parents=True, exist_ok=True)

        pkg = self.dest / "release" / "src" / "workro"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "__main__.py").write_text(
            "import json, sys\nprint(json.dumps({'enforced': True, 'source': 'marker'}))\n",
            encoding="utf-8",
        )
        for name in ("engine_pin.py", "policy.py", "schema.py", "orca_probe.py"):
            shutil.copyfile(ROOT / "src" / "workro" / name, pkg / name)

        _git(self.seed, "add", "-A", home=self.home)
        _git(self.seed, "commit", "-q", "-m", "initial", home=self.home)
        self.old_sha = _git(self.seed, "rev-parse", "HEAD", home=self.home)
        _git(self.seed, "push", "-q", "origin", "main", home=self.home)

        (self.seed / "README.md").write_text("new commit\n", encoding="utf-8")
        _git(self.seed, "add", "README.md", home=self.home)
        _git(self.seed, "commit", "-q", "-m", "advance", home=self.home)
        self.new_sha = _git(self.seed, "rev-parse", "HEAD", home=self.home)
        _git(self.seed, "push", "-q", "origin", "refs/heads/main:refs/heads/staged", home=self.home)

        self.git_log = self.home / "git-calls.jsonl"
        self.fetch_count = self.home / "fetch-count"
        _write_exec(
            self.bin / "git",
            f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
with open({str(self.git_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

real_git = {REAL_GIT!r}
origin = {str(self.origin)!r}
new_sha = {self.new_sha!r}
publish_on = int(os.environ.get("PUBLISH_ON_FETCH", "0"))

if args and args[0] == "clone":
    rewritten = [origin if a == f"https://github.com/{REPO}.git" else a for a in args]
    sys.exit(subprocess.run([real_git, *rewritten]).returncode)

if len(args) >= 3 and args[0] == "-C" and args[2] == "fetch":
    counter_path = Path({str(self.fetch_count)!r})
    n = int(counter_path.read_text()) + 1 if counter_path.exists() else 1
    counter_path.write_text(str(n))
    if publish_on and n >= publish_on:
        subprocess.run([real_git, "-C", origin, "update-ref", "refs/heads/main", new_sha], check=True)
    sys.exit(subprocess.run([real_git, *args]).returncode)

sys.exit(subprocess.run([real_git, *args]).returncode)
""",
        )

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
            timeout=60,
        )
        data = json.loads(cp.stdout)
        return data, cp

    def test_single_branch_no_tags_clone_and_retry_recovers_main_moved_race(self) -> None:
        # origin/main is still at old_sha on initial clone; it advances to new_sha on fetch retry #1.
        data, cp = self._invoke(self.new_sha, extra_env={"PUBLISH_ON_FETCH": "1"})
        self.assertTrue(data["ok"], cp.stderr)
        self.assertEqual(data["reason"], "ok")
        self.assertEqual(data["pointer"], self.new_sha)

        calls = [json.loads(ln) for ln in self.git_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        clone_calls = [c for c in calls if c and c[0] == "clone"]
        self.assertEqual(len(clone_calls), 1, clone_calls)
        self.assertIn("--single-branch", clone_calls[0])
        self.assertIn("--no-tags", clone_calls[0])
        self.assertIn("--branch", clone_calls[0])
        fetch_calls = [c for c in calls if len(c) >= 3 and c[2] == "fetch"]
        self.assertEqual(len(fetch_calls), 1, fetch_calls)
        self.assertIn("--no-tags", fetch_calls[0])

    def test_persistent_main_moved_retries_3x_and_prints_diagnostic_stderr(self) -> None:
        data, cp = self._invoke(self.new_sha, extra_env={"PUBLISH_ON_FETCH": "0"})
        self.assertFalse(data["ok"])
        self.assertEqual(data["reason"], "main_moved")
        self.assertEqual(int(self.fetch_count.read_text()), 3)
        self.assertIn("main_moved", cp.stderr)
        self.assertIn(self.new_sha, cp.stderr)
        self.assertIn(self.old_sha, cp.stderr)

    def test_deploy_refused_prints_diagnostic_stderr(self) -> None:
        (self.home / "refuse").write_text("", encoding="utf-8")
        data, cp = self._invoke(self.old_sha)
        self.assertFalse(data["ok"])
        self.assertEqual(data["reason"], "deploy_refused")
        self.assertIn("deploy_refused", cp.stderr)


class DeployMainLockTests(unittest.TestCase):
    def setUp(self) -> None:
        from tests import test_deploy_gate
        self.gate = test_deploy_gate.DeployGateTest()
        self.addCleanup(self.gate.doCleanups)
        self.gate.setUp()
        self.gate.install()

    def test_stale_pid_lock_is_recovered_and_manual_or_live_lock_is_refused(self) -> None:
        lock = self.gate.dest / ".deploy-lock"
        # 1. Manual lock without pid file must be refused.
        lock.mkdir()
        self.gate.deploy(expected=3)
        self.assertTrue(lock.is_dir())
        lock.rmdir()

        # 2. Lock with live PID must be refused.
        lock.mkdir()
        (lock / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
        self.gate.deploy(expected=3)
        self.assertTrue((lock / "pid").exists())
        (lock / "pid").unlink()
        lock.rmdir()

        # 3. Stale PID with pending .stage.*/previous must be refused for operator inspection.
        lock.mkdir()
        (lock / "pid").write_text("99999999\n", encoding="utf-8")
        pending_prev = self.gate.dest / ".stage.test1234" / "previous"
        pending_prev.mkdir(parents=True)
        self.gate.deploy(expected=3)
        shutil.rmtree(self.gate.dest / ".stage.test1234")

        # 4. Stale PID without pending rollback is cleanly reclaimed and deploy succeeds.
        res = self.gate.deploy(expected=0)
        self.assertIn("deploy-main: drift rc=0", res.stdout)
        self.assertFalse(lock.exists())

    def test_empty_preexisting_deploy_lock_dir_reports_refusal_on_stderr(self) -> None:
        lock = self.gate.dest / ".deploy-lock"
        lock.mkdir()
        res = self.gate.deploy(expected=3)
        self.assertIn("部署目录被锁定", res.stderr)
        self.assertTrue(lock.is_dir())

    def test_live_process_holding_deploy_lock_reports_refusal_on_stderr(self) -> None:
        lock = self.gate.dest / ".deploy-lock"
        lock.mkdir()
        (lock / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
        # 1. Held via exclusive flock on DEST_ROOT (exercises flock refusal path).
        dest_fd = os.open(self.gate.dest, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(dest_fd, fcntl.LOCK_EX)
            res_flock = self.gate.deploy(expected=3)
            self.assertIn("部署目录被锁定", res_flock.stderr)
        finally:
            os.close(dest_fd)
        # 2. Held via live PID in .deploy-lock/pid without flock (exercises stale-check refusal path).
        res_pid = self.gate.deploy(expected=3)
        self.assertIn("部署目录被锁定", res_pid.stderr)
        self.assertTrue((lock / "pid").exists())

    def test_cleanup_unconditionally_releases_lock_even_when_rollback_fails(self) -> None:
        self.gate.deploy(expected=0)
        (self.gate.src / "bin" / "sample").write_text("broken\n", encoding="utf-8")
        self.gate.commit()
        # Make drift-check fail on verify AND remove release so rollback mv fails inside cleanup().
        checker = self.gate.dest / "scripts" / "drift-check.sh"
        original = checker.read_text(encoding="utf-8")
        checker.write_text(
            'if [ "$#" = 0 ]; then rm -rf "$DEST_ROOT/release"; exit 1; fi\n' + original,
            encoding="utf-8",
        )
        self.gate.deploy(expected=2)
        self.assertFalse((self.gate.dest / ".deploy-lock").exists())

    def _run_sigterm_after_pointer_update(
        self, gate, target_sha: str, *, signal_group: bool
    ) -> int:
        state_dir = Path(gate.env["HOME"]) / ".local" / "state" / "workro"
        state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        entry = gate.dest / "scripts" / "deploy-main.sh"
        real_python3 = shutil.which("python3", path=gate.env["PATH"]) or sys.executable
        shim_dir = Path(tempfile.mkdtemp(prefix="w2-py-shim-", dir=gate.root))
        marker = shim_dir / "record-deploy-root.ready"
        _write_exec(
            shim_dir / "python3",
            "#!/bin/sh\n"
            'if [ "$#" = 4 ] && [ "$1" = "-I" ] && [ "$2" = "-B" ] && [ "$3" = "-" ] && [ "$4" = "$WORKRO_TEST_RECORD_DEST" ]; then\n'
            '  if [ -f "$WORKRO_TEST_POINTER_PATH" ] && [ "$(cat "$WORKRO_TEST_POINTER_PATH" 2>/dev/null)" = "$WORKRO_TEST_TARGET_SHA" ]; then\n'
            '    printf "%s\\n" "$$" > "${WORKRO_TEST_MARKER}.tmp" && mv -f "${WORKRO_TEST_MARKER}.tmp" "$WORKRO_TEST_MARKER"\n'
            "  fi\n"
            "fi\n"
            'exec "$WORKRO_TEST_REAL_PYTHON3" "$@"\n',
        )
        run_env = dict(gate.env)
        run_env["PATH"] = str(shim_dir) + os.pathsep + gate.env["PATH"]
        run_env["WORKRO_TEST_REAL_PYTHON3"] = real_python3
        run_env["WORKRO_TEST_RECORD_DEST"] = str(gate.dest)
        run_env["WORKRO_TEST_POINTER_PATH"] = str(gate.cursor)
        run_env["WORKRO_TEST_TARGET_SHA"] = target_sha
        run_env["WORKRO_TEST_MARKER"] = str(marker)

        dir_fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY)
        lock_held = False
        proc = None
        try:
            fcntl.flock(dir_fd, fcntl.LOCK_EX)
            lock_held = True
            proc = subprocess.Popen(
                ["bash", str(entry), str(gate.src)],
                env=run_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            deadline = time.monotonic() + 60.0
            while time.monotonic() < deadline:
                if marker.exists():
                    break
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=10)
                    self.fail(f"deploy exited before entering record_deploy_root: rc={proc.returncode}\n{out}{err}")
                time.sleep(0.01)
            else:
                self.fail("timed out waiting for record_deploy_root after last-deployed advanced to target_sha")

            if signal_group:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.communicate(timeout=60)
            else:
                # Signal deploy-main.sh PID while dir_fd lock holds record_deploy_root blocked;
                # kill(2) synchronously posts SIGTERM to bash before LOCK_UN lets python3 finish.
                proc.terminate()
                fcntl.flock(dir_fd, fcntl.LOCK_UN)
                lock_held = False
                proc.communicate(timeout=60)
            return proc.returncode
        finally:
            if lock_held:
                try:
                    fcntl.flock(dir_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(dir_fd)
            if proc is not None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
                reap_deadline = time.monotonic() + 2.0
                while time.monotonic() < reap_deadline:
                    try:
                        os.killpg(proc.pid, 0)
                    except ProcessLookupError:
                        break
                    except PermissionError:
                        pass
                    except OSError:
                        break
                    time.sleep(0.01)
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()
            shutil.rmtree(shim_dir, ignore_errors=True)

    def test_sigterm_after_pointer_update_keeps_release_and_pointer_consistent(self) -> None:
        from tests import test_deploy_gate

        # 1. Re-deploy interrupted by SIGTERM (process group) while blocked on state dir lock:
        #    both last-deployed and release/ must atomically roll back to the previous release.
        self.gate.deploy(expected=0)
        first_sha = self.gate.env["TARGET"]
        (self.gate.src / "bin" / "sample").write_text("two", encoding="utf-8")
        self.gate.commit()
        second_sha = self.gate.env["TARGET"]

        rc_pg = self._run_sigterm_after_pointer_update(self.gate, second_sha, signal_group=True)
        self.assertEqual(rc_pg, 143)
        self.assertEqual(self.gate.cursor.read_text(encoding="utf-8").strip(), first_sha)
        self.assertEqual((self.gate.dest / "release" / "bin" / "sample").read_text(encoding="utf-8"), "one")
        self.assertFalse((self.gate.dest / ".deploy-lock").exists())
        self.assertEqual([p.name for p in self.gate.dest.glob(".stage.*")], [])
        self.assertEqual(
            [p.name for p in (self.gate.dest / "state" / "deploy-main").glob("*.previous-pointer")],
            [],
        )

        # 2. Re-deploy interrupted by SIGTERM to deploy-main.sh PID only, then lock released:
        #    bash runs the TERM trap before complete=1 and rolls back both pointer and release/.
        rc_pid = self._run_sigterm_after_pointer_update(self.gate, second_sha, signal_group=False)
        self.assertEqual(rc_pid, 143)
        self.assertEqual(self.gate.cursor.read_text(encoding="utf-8").strip(), first_sha)
        self.assertEqual((self.gate.dest / "release" / "bin" / "sample").read_text(encoding="utf-8"), "one")
        self.assertFalse((self.gate.dest / ".deploy-lock").exists())

        # 3. Re-deploy where hardlink backup is unavailable: cannot restore old pointer,
        #    so cleanup keeps both pointer and release/ at the new release (never split-brain).
        ln_stub = self.gate.root / "ln"
        _write_exec(ln_stub, "#!/bin/sh\nexit 1\n")
        try:
            rc_nobak = self._run_sigterm_after_pointer_update(self.gate, second_sha, signal_group=True)
        finally:
            ln_stub.unlink(missing_ok=True)
        self.assertEqual(rc_nobak, 143)
        self.assertEqual(self.gate.cursor.read_text(encoding="utf-8").strip(), second_sha)
        self.assertEqual((self.gate.dest / "release" / "bin" / "sample").read_text(encoding="utf-8"), "two")
        self.assertFalse((self.gate.dest / ".deploy-lock").exists())

        # 4. First deploy (no prior pointer) interrupted by SIGTERM after pointer creation:
        #    both last-deployed and release/ are removed cleanly.
        fresh = test_deploy_gate.DeployGateTest()
        self.addCleanup(fresh.doCleanups)
        fresh.setUp()
        fresh.install()
        fresh_sha = fresh.env["TARGET"]
        rc_first = self._run_sigterm_after_pointer_update(fresh, fresh_sha, signal_group=True)
        self.assertEqual(rc_first, 143)
        self.assertFalse(fresh.cursor.exists())
        self.assertFalse((fresh.dest / "release").exists())
        self.assertFalse((fresh.dest / ".deploy-lock").exists())


class MergePrEnhancementTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="w2-merge-pr-")
        self.addCleanup(self._td.cleanup)
        self.root = Path(os.path.realpath(self._td.name))
        self.home = self.root / "home"
        self.home.mkdir()
        self.fake_bin = self.root / "bin"
        self.fake_bin.mkdir()
        self.cfg = self.root / "cfg"
        self.cfg.mkdir()
        (self.cfg / "denylist.txt").write_text("# clean\n", encoding="utf-8")
        self.droot = self.root / "droot"
        state = self.droot / "state" / "deploy-main"
        state.mkdir(parents=True)
        actors = state / "trusted-actors"
        actors.write_text("operator\nreviewer\n", encoding="utf-8")
        actors.chmod(0o600)

        self.origin = self.root / "origin.git"
        self.origin.mkdir()
        _git(self.origin, "init", "-q", "--bare", "-b", "main", home=self.home)
        _git(self.origin, "config", "uploadpack.allowAnySHA1InWant", "true", home=self.home)

        self.seed = self.root / "seed"
        self.seed.mkdir()
        _git(self.seed, "init", "-q", "-b", "main", home=self.home)
        (self.seed / "README.md").write_text("base\n", encoding="utf-8")
        _git(self.seed, "add", "-A", home=self.home)
        _git(self.seed, "commit", "-q", "-m", "base", home=self.home)
        self.base_sha = _git(self.seed, "rev-parse", "HEAD", home=self.home)
        _git(self.seed, "remote", "add", "origin", str(self.origin), home=self.home)
        _git(self.seed, "push", "-q", "origin", "main", home=self.home)

        _git(self.seed, "checkout", "-q", "-b", "feat", home=self.home)
        (self.seed / "feat.txt").write_text("clean feature\n", encoding="utf-8")
        _git(self.seed, "add", "-A", home=self.home)
        _git(self.seed, "commit", "-q", "-m", "feature commit", home=self.home)
        self.head_sha = _git(self.seed, "rev-parse", "HEAD", home=self.home)
        _git(self.seed, "push", "-q", "origin", "feat", home=self.home)

        self.engine = self.root / "engine"
        _git(self.root, "clone", "-q", str(self.origin), str(self.engine), home=self.home)
        _git(self.engine, "fetch", "-q", "origin", "main", self.head_sha, home=self.home)
        self.tree_sha = _git(
            self.engine, "merge-tree", "--write-tree", "origin/main", self.head_sha, home=self.home
        ).splitlines()[0]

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
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
calls_log = Path({str(calls_log)!r})
with calls_log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

repo = os.environ["WORKRO_OPS_REPO"]
head = os.environ["FAKE_HEAD"]
base = os.environ["FAKE_BASE"]
tree = os.environ["FAKE_TREE"]

if args[:2] == ["pr", "merge"]:
    cnt_path = Path(os.environ["FAKE_MERGE_COUNT"])
    n = int(cnt_path.read_text()) + 1 if cnt_path.exists() else 1
    cnt_path.write_text(str(n))
    fail_times = int(os.environ.get("FAKE_MERGE_FAIL_TIMES", "0"))
    if n <= fail_times:
        sys.stderr.write(os.environ.get("FAKE_MERGE_ERR", "Pull Request is not mergeable; try again\\n"))
        sys.exit(1)
    sys.exit(0)

if args[:2] == ["api", "graphql"]:
    after = None
    for idx, tok in enumerate(args):
        if tok == "-f" and idx + 1 < len(args) and args[idx + 1].startswith("after="):
            after = args[idx + 1].split("=", 1)[1]
    pages = json.loads(os.environ["FAKE_THREAD_PAGES"])
    key = after or "FIRST"
    print(json.dumps({{"data": {{"repository": {{"pullRequest": {{"reviewThreads": pages[key]}}}}}}}}))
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
    merged = any(
        json.loads(ln)[:2] == ["pr", "merge"]
        for ln in calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()
    ) and int(Path(os.environ["FAKE_MERGE_COUNT"]).read_text()) > int(os.environ.get("FAKE_MERGE_FAIL_TIMES", "0"))
    print(json.dumps({{
        "number": 42, "state": "closed" if merged else "open", "merged": merged,
        "merge_commit_sha": "c" * 40 if merged else None,
        "title": "synthetic pr", "body": os.environ.get("FAKE_PR_BODY", "synthetic body"),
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
            "FAKE_HEAD": self.head_sha,
            "FAKE_BASE": self.base_sha,
            "FAKE_TREE": self.tree_sha,
            "FAKE_MERGE_COUNT": str(self.root / "merge-count"),
            "FAKE_GATE_BODY": self._gate_body(self.tree_sha),
            "FAKE_THREAD_PAGES": json.dumps({
                "FIRST": {
                    "totalCount": 1,
                    "pageInfo": {"hasNextPage": False, "endCursor": "c1"},
                    "nodes": [{"isResolved": True}],
                }
            }),
        }
        env.update(extra)
        return env

    def test_paginated_review_threads_over_100_and_unresolved_on_page_2(self) -> None:
        calls_log = self.root / "gh-page.jsonl"
        calls_log.write_text("", encoding="utf-8")
        self._install_fake_gh(calls_log)
        gate = self.root / "gate.txt"
        gate.write_text(self._gate_body(self.tree_sha), encoding="utf-8")

        pages_ok = {
            "FIRST": {
                "totalCount": 150,
                "pageInfo": {"hasNextPage": True, "endCursor": "cur-100"},
                "nodes": [{"isResolved": True}] * 100,
            },
            "cur-100": {
                "totalCount": 150,
                "pageInfo": {"hasNextPage": False, "endCursor": "cur-150"},
                "nodes": [{"isResolved": True}] * 50,
            },
        }
        res_ok = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", self.head_sha, str(gate)],
            env=self._base_env(calls_log, FAKE_THREAD_PAGES=json.dumps(pages_ok)),
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
        self.assertIn("threads 150, unresolved 0", res_ok.stdout)

        # Unresolved thread on page 2 must still refuse fail-closed.
        pages_unres = {
            "FIRST": pages_ok["FIRST"],
            "cur-100": {
                "totalCount": 150,
                "pageInfo": {"hasNextPage": False, "endCursor": "cur-150"},
                "nodes": [{"isResolved": True}] * 49 + [{"isResolved": False}],
            },
        }
        (self.root / "merge-count").unlink(missing_ok=True)
        calls_log.write_text("", encoding="utf-8")
        res_bad = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", self.head_sha, str(gate)],
            env=self._base_env(calls_log, FAKE_THREAD_PAGES=json.dumps(pages_unres)),
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(res_bad.returncode, 9, res_bad.stdout + res_bad.stderr)
        self.assertIn("1 unresolved review thread", res_bad.stdout)

    def test_transient_squash_merge_retries_and_permanent_error_does_not_retry(self) -> None:
        calls_log = self.root / "gh-retry.jsonl"
        calls_log.write_text("", encoding="utf-8")
        self._install_fake_gh(calls_log)
        gate = self.root / "gate.txt"
        gate.write_text(self._gate_body(self.tree_sha), encoding="utf-8")

        # Transient error fails once then succeeds on retry #1.
        res_ok = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", self.head_sha, str(gate)],
            env=self._base_env(calls_log, FAKE_MERGE_FAIL_TIMES="1", FAKE_MERGE_ERR="Base branch was modified\n"),
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
        self.assertEqual(int((self.root / "merge-count").read_text()), 2)

        # Permanent head-mismatch error must NOT retry.
        (self.root / "merge-count").unlink(missing_ok=True)
        calls_log.write_text("", encoding="utf-8")
        res_perm = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", self.head_sha, str(gate)],
            env=self._base_env(
                calls_log,
                FAKE_MERGE_FAIL_TIMES="3",
                FAKE_MERGE_ERR="Head branch was modified. Review and try the merge again.\n",
            ),
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(res_perm.returncode, 1)
        self.assertEqual(int((self.root / "merge-count").read_text()), 1)

    def test_run_mode_eliminates_redundant_double_git_fetch(self) -> None:
        calls_log = self.root / "gh-single-fetch.jsonl"
        calls_log.write_text("", encoding="utf-8")
        self._install_fake_gh(calls_log)
        git_fetch_log = self.root / "git-fetches.log"
        _write_exec(
            self.fake_bin / "git",
            f"""#!{sys.executable}
import os, subprocess, sys
args = sys.argv[1:]
if "fetch" in args:
    with open({str(git_fetch_log)!r}, "a", encoding="utf-8") as fh:
        fh.write(" ".join(args) + "\\n")
sys.exit(subprocess.run([{REAL_GIT!r}, *args]).returncode)
""",
        )
        res = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", self.head_sha, "--run", "7001"],
            env=self._base_env(calls_log),
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        fetches = [ln for ln in git_fetch_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(fetches), 1, f"expected single fetch, got: {fetches}")

    def test_denylist_prefilter_fast_and_exact_parity(self) -> None:
        calls_log = self.root / "gh-deny-perf.jsonl"
        calls_log.write_text("", encoding="utf-8")
        self._install_fake_gh(calls_log)

        # Build a multi-file tree (80 files * 300 lines = 24,000 lines) + 80 denylist entries (literals + regexes).
        _git(self.seed, "checkout", "-q", "feat", home=self.home)
        for i in range(80):
            body = "".join(f"line {j} normal content for file {i}\n" for j in range(300))
            (self.seed / f"bulk_{i:02d}.txt").write_text(body, encoding="utf-8")
        _git(self.seed, "add", "-A", home=self.home)
        _git(self.seed, "commit", "-q", "-m", "bulk clean files", home=self.home)
        bulk_head = _git(self.seed, "rev-parse", "HEAD", home=self.home)
        _git(self.seed, "push", "-q", "origin", "feat", home=self.home)
        _git(self.engine, "fetch", "-q", "origin", "main", bulk_head, home=self.home)

        deny_lines = [f"synth-forbidden-token-{k:03d}" for k in range(60)]
        deny_lines += [f"S{k:02d}" for k in range(10)]  # short-upper case-sensitive literals
        deny_lines += [f"re:^synth_regex_marker_{k:02d}$" for k in range(10)]
        (self.cfg / "denylist.txt").write_text("\n".join(deny_lines) + "\n", encoding="utf-8")

        t0 = time.monotonic()
        res_clean = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", bulk_head, "--pre-check-only", self.base_sha],
            env=self._base_env(calls_log, FAKE_HEAD=bulk_head),
            capture_output=True, text=True, timeout=60,
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(res_clean.returncode, 0, res_clean.stdout + res_clean.stderr)
        self.assertLess(elapsed, 2.0, f"expected fast denylist scan, took {elapsed:.2f}s")

        # Exact parity checks: short-upper lowercase must NOT match; uppercase MUST match; re:^...$ MUST match.
        (self.seed / "bulk_00.txt").write_text("lowercase s05 should pass\n", encoding="utf-8")
        _git(self.seed, "add", "bulk_00.txt", home=self.home)
        _git(self.seed, "commit", "-q", "-m", "lower s05", home=self.home)
        low_head = _git(self.seed, "rev-parse", "HEAD", home=self.home)
        _git(self.seed, "push", "-q", "origin", "feat", home=self.home)
        _git(self.engine, "fetch", "-q", "origin", low_head, home=self.home)
        res_low = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", low_head, "--pre-check-only", self.base_sha],
            env=self._base_env(calls_log, FAKE_HEAD=low_head),
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(res_low.returncode, 0, res_low.stdout + res_low.stderr)

        (self.seed / "bulk_00.txt").write_text("uppercase S05 must hit\n", encoding="utf-8")
        _git(self.seed, "add", "bulk_00.txt", home=self.home)
        _git(self.seed, "commit", "-q", "-m", "upper S05", home=self.home)
        hit_head = _git(self.seed, "rev-parse", "HEAD", home=self.home)
        _git(self.seed, "push", "-q", "origin", "feat", home=self.home)
        _git(self.engine, "fetch", "-q", "origin", hit_head, home=self.home)
        res_hit = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", hit_head, "--pre-check-only", self.base_sha],
            env=self._base_env(calls_log, FAKE_HEAD=hit_head),
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(res_hit.returncode, 9, res_hit.stdout + res_hit.stderr)
        self.assertIn("denylist_hit", res_hit.stdout)

    def test_denylist_lookaround_regex_preserves_line_local_semantics_in_both_scanners(self) -> None:
        calls_log = self.root / "gh-lookaround.jsonl"
        calls_log.write_text("", encoding="utf-8")
        self._install_fake_gh(calls_log)
        (self.cfg / "denylist.txt").write_text(
            "re:synth_eol_tok(?!\\s)\nre:(?<!\\s)synth_bol_tok\n",
            encoding="utf-8",
        )

        # 1. Clean lines where same-line whitespace satisfies the negative lookarounds must NOT trigger.
        _git(self.seed, "checkout", "-q", "feat", home=self.home)
        (self.seed / "feat.txt").write_text(
            "synth_eol_tok trailing\nleading synth_bol_tok\n",
            encoding="utf-8",
        )
        _git(self.seed, "add", "feat.txt", home=self.home)
        _git(self.seed, "commit", "-q", "-m", "clean lookaround context", home=self.home)
        clean_head = _git(self.seed, "rev-parse", "HEAD", home=self.home)
        _git(self.seed, "push", "-q", "origin", "feat", home=self.home)
        _git(self.engine, "fetch", "-q", "origin", clean_head, home=self.home)
        clean_tree = _git(
            self.engine, "merge-tree", "--write-tree", "origin/main", clean_head, home=self.home
        ).splitlines()[0]
        clean_gate = self.root / "gate-clean.txt"
        clean_gate.write_text(self._gate_body(clean_tree), encoding="utf-8")

        res_clean = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", clean_head, "--pre-check-only", self.base_sha],
            env=self._base_env(
                calls_log,
                FAKE_HEAD=clean_head,
                FAKE_TREE=clean_tree,
                FAKE_PR_BODY="synth_eol_tok trailing\nleading synth_bol_tok\n",
            ),
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(res_clean.returncode, 0, res_clean.stdout + res_clean.stderr)

        # 2. _denylist_text_hits (PR body): adjacent \n must NOT hide end-of-line (?!\s) or start-of-line (?<!\s).
        res_body = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", clean_head, str(clean_gate)],
            env=self._base_env(
                calls_log,
                FAKE_HEAD=clean_head,
                FAKE_TREE=clean_tree,
                FAKE_PR_BODY="intro\nsynth_eol_tok\nsynth_bol_tok\noutro\n",
            ),
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(res_body.returncode, 9, res_body.stdout + res_body.stderr)
        self.assertIn(
            "merge-pr: denylist refused: pr_title=0 pr_body=2 commits=0 tree_files=0",
            res_body.stdout,
        )

        # 3. _denylist_text_any_hit (tree blob): end-of-line (?!\s) followed by \n must still hit.
        (self.seed / "feat.txt").write_text("header\nsynth_eol_tok\ntrailer\n", encoding="utf-8")
        _git(self.seed, "add", "feat.txt", home=self.home)
        _git(self.seed, "commit", "-q", "-m", "eol lookaround hit", home=self.home)
        eol_head = _git(self.seed, "rev-parse", "HEAD", home=self.home)
        _git(self.seed, "push", "-q", "origin", "feat", home=self.home)
        _git(self.engine, "fetch", "-q", "origin", eol_head, home=self.home)
        eol_tree = _git(
            self.engine, "merge-tree", "--write-tree", "origin/main", eol_head, home=self.home
        ).splitlines()[0]
        eol_gate = self.root / "gate-eol.txt"
        eol_gate.write_text(self._gate_body(eol_tree), encoding="utf-8")

        res_eol = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", eol_head, str(eol_gate)],
            env=self._base_env(calls_log, FAKE_HEAD=eol_head, FAKE_TREE=eol_tree),
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(res_eol.returncode, 9, res_eol.stdout + res_eol.stderr)
        self.assertIn(
            "merge-pr: denylist refused: pr_title=0 pr_body=0 commits=0 tree_files=1",
            res_eol.stdout,
        )

        # 4. _denylist_text_any_hit (tree blob): start-of-line (?<!\s) preceded by \n must still hit.
        (self.seed / "feat.txt").write_text("header\nsynth_bol_tok\ntrailer\n", encoding="utf-8")
        _git(self.seed, "add", "feat.txt", home=self.home)
        _git(self.seed, "commit", "-q", "-m", "bol lookaround hit", home=self.home)
        bol_head = _git(self.seed, "rev-parse", "HEAD", home=self.home)
        _git(self.seed, "push", "-q", "origin", "feat", home=self.home)
        _git(self.engine, "fetch", "-q", "origin", bol_head, home=self.home)
        bol_tree = _git(
            self.engine, "merge-tree", "--write-tree", "origin/main", bol_head, home=self.home
        ).splitlines()[0]
        bol_gate = self.root / "gate-bol.txt"
        bol_gate.write_text(self._gate_body(bol_tree), encoding="utf-8")

        res_bol = subprocess.run(
            ["bash", str(MERGE_PR_SH), "42", bol_head, str(bol_gate)],
            env=self._base_env(calls_log, FAKE_HEAD=bol_head, FAKE_TREE=bol_tree),
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(res_bol.returncode, 9, res_bol.stdout + res_bol.stderr)
        self.assertIn(
            "merge-pr: denylist refused: pr_title=0 pr_body=0 commits=0 tree_files=1",
            res_bol.stdout,
        )


class CapacityErrorCacheDoneDtTests(unittest.TestCase):
    def _load_capacity_fixture(self, td: str):
        spec = importlib.util.spec_from_file_location("w2_capacity_mod", CAPACITY_PY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        from workro import ops_config

        root = Path(os.path.realpath(td))
        cache_dir = root / "cache"
        stub = root / "stub.sh"
        _write_exec(stub, "#!/bin/sh\nexit 1\n")
        cfg = ops_config.validate_capacity_config({
            "version": 1,
            "remote": {
                "ssh_bin": str(stub),
                "host": "synth-gw-host",
                "runtime": "/usr/bin/docker",
                "container": "synth-gw-box",
                "cli": "/opt/workro-example/bin/gateway-cli",
            },
            "local_argv": [str(stub)],
            "agy_argv": [str(stub)],
            "claude_argv": [str(stub)],
            "cache_dir": str(cache_dir),
            "timeout_s": 20,
            "max_output_bytes": 65536,
            "gateways": ["gw-primary"],
            "not_providers": ["group"],
            "channel_of": {"google": "gemini"},
            "provider_of": {"gemini": "google"},
            "subscription_providers": ["codex"],
            "denied_model_fragments": ["glm"],
        })
        cache_root = mod._prepare_cache_root(cfg)
        return mod, cfg, cache_root

    def test_error_cache_stamps_done_dt_for_15s_backoff(self) -> None:
        with tempfile.TemporaryDirectory(prefix="w2-cap-err-") as td:
            mod, cfg, cache_root = self._load_capacity_fixture(td)
            start_dt = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
            finish_dt = start_dt + timedelta(seconds=18)

            call_count = [0]

            def fake_run_bounded(*_args, **_kwargs):
                call_count[0] += 1
                return 1, "", "timeout"

            with patch.object(mod.gateway_snapshot, "_run_bounded", side_effect=fake_run_bounded), \
                    patch.object(mod, "datetime", wraps=datetime) as mock_dt:
                mock_dt.now.return_value = finish_dt
                r1 = mod.fetch_route("remote", cfg, cache_root, deadline=time.monotonic() + 30, now_dt=start_dt)
                self.assertFalse(r1["ok"])
                self.assertEqual(call_count[0], 1)

                err_doc = json.loads((cache_root / "remote.err.json").read_text(encoding="utf-8"))
                self.assertEqual(err_doc["fetched_at"], mod.gateway_snapshot.iso(finish_dt))

                # 2s after finish_dt (20s after start_dt): must hit 15s error cache and NOT re-invoke SSH!
                next_dt = finish_dt + timedelta(seconds=2)
                mock_dt.now.return_value = next_dt
                r2 = mod.fetch_route("remote", cfg, cache_root, deadline=time.monotonic() + 30, now_dt=next_dt)
                self.assertFalse(r2["ok"])
                self.assertEqual(r2["error"], "timeout")
                self.assertEqual(call_count[0], 1)

    def test_waiting_collector_refreshes_clock_post_lock_for_cache_hit_and_error_backoff(self) -> None:
        with tempfile.TemporaryDirectory(prefix="w2-cap-lock-clock-") as td:
            mod, cfg, cache_root = self._load_capacity_fixture(td)
            pre_lock_dt = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
            peer_done_dt = pre_lock_dt + timedelta(seconds=5)
            post_lock_dt = peer_done_dt + timedelta(milliseconds=100)

            # Case 1: peer writes fresh cache stamped at peer_done_dt (> pre_lock_dt) while we wait on lock.
            expected_rows = [{
                "route": "remote",
                "channel": "codex",
                "account": "acct-a",
                "window": "5h",
                "remaining": 0.8,
                "source": "measured",
                "read_at": mod.gateway_snapshot.iso(peer_done_dt),
            }]
            call_count = [0]

            def fake_run_bounded(*_args, **_kwargs):
                call_count[0] += 1
                return 0, "{}", None

            real_acquire = mod._acquire_lock_until

            with patch.object(mod.gateway_snapshot, "_run_bounded", side_effect=fake_run_bounded), \
                    patch.object(mod, "datetime", wraps=datetime) as mock_dt:
                mock_dt.now.return_value = pre_lock_dt

                def acquire_after_peer_caches(lock_path: Path, dl: float):
                    mod._atomic_write_json(
                        cache_root / "remote.json",
                        {"fetched_at": mod.gateway_snapshot.iso(peer_done_dt), "rows": expected_rows},
                    )
                    mock_dt.now.return_value = post_lock_dt
                    return real_acquire(lock_path, dl)

                with patch.object(mod, "_acquire_lock_until", side_effect=acquire_after_peer_caches):
                    r_hit = mod.fetch_route(
                        "remote", cfg, cache_root, deadline=time.monotonic() + 30, now_dt=pre_lock_dt
                    )
                self.assertTrue(r_hit["ok"], r_hit)
                self.assertEqual(r_hit["rows"], expected_rows)
                self.assertEqual(call_count[0], 0)

            # Case 2: peer writes error backoff stamped at peer_done_dt (> pre_lock_dt) while we wait on lock.
            (cache_root / "remote.json").unlink()
            with patch.object(mod.gateway_snapshot, "_run_bounded", side_effect=fake_run_bounded), \
                    patch.object(mod, "datetime", wraps=datetime) as mock_dt:
                mock_dt.now.return_value = pre_lock_dt

                def acquire_after_peer_errors(lock_path: Path, dl: float):
                    mod._atomic_write_json(
                        cache_root / "remote.err.json",
                        {"fetched_at": mod.gateway_snapshot.iso(peer_done_dt), "error": "timeout"},
                    )
                    mock_dt.now.return_value = post_lock_dt
                    return real_acquire(lock_path, dl)

                with patch.object(mod, "_acquire_lock_until", side_effect=acquire_after_peer_errors):
                    r_err = mod.fetch_route(
                        "remote", cfg, cache_root, deadline=time.monotonic() + 30, now_dt=pre_lock_dt
                    )
                self.assertFalse(r_err["ok"])
                self.assertEqual(r_err["error"], "timeout")
                self.assertEqual(call_count[0], 0)
                self.assertEqual(r_err["rows"][0]["read_at"], mod.gateway_snapshot.iso(post_lock_dt))


class LiveBoardCtlLaunchdRestartTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="w2-live-board-")
        self.addCleanup(self._td.cleanup)
        self.root = Path(os.path.realpath(self._td.name))
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir(mode=0o700)
        self.state_dir = self.root / "state"
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.label = "org.example.workro.live-board"
        fake_workro = self.bin_dir / "workro"
        fake_orca = self.bin_dir / "orca"
        _write_exec(fake_workro, "#!/bin/sh\nexit 0\n")
        _write_exec(fake_orca, "#!/bin/sh\nexit 0\n")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.free_port = probe.getsockname()[1]
        cfg_file = self.cfg_dir / "live-board.json"
        cfg_file.write_text(
            json.dumps({
                "version": 1,
                "host_label": "host-test",
                "bind_host": "127.0.0.1",
                "port": self.free_port,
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

    def test_restart_kickstarts_active_launchd_job_without_pid_file(self) -> None:
        log = self.root / "launchctl.log"
        pid_state = self.root / "launchd-pid"
        pid_state.write_text("4242\n", encoding="utf-8")
        server_pid_file = self.root / "health-server.pid"
        health_script = self.root / "health_server.py"
        health_script.write_text(
            "import http.server, json, signal, sys\n"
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
            "    def log_message(self, *args):\n"
            "        pass\n"
            "srv = Server(('127.0.0.1', int(sys.argv[1])), Handler)\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            "srv.serve_forever()\n",
            encoding="utf-8",
        )

        def _cleanup_server() -> None:
            if not server_pid_file.exists():
                return
            try:
                pid = int(server_pid_file.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                return
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.kill(pid, sig)
                except OSError:
                    return
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    try:
                        os.kill(pid, 0)
                    except OSError:
                        return
                    time.sleep(0.05)

        self.addCleanup(_cleanup_server)

        _write_exec(
            self.bin_dir / "launchctl",
            f"""#!/usr/bin/env bash
set -eu
echo "$*" >> {str(log)!r}
if [ "$1" = "list" ] && [ "$2" = "{self.label}" ]; then
  pid=$(cat {str(pid_state)!r})
  printf '{{\\n\\t"PID" = %s;\\n}}\\n' "$pid"
  exit 0
fi
if [ "$1" = "kickstart" ] && [ "$2" = "-k" ]; then
  if [ "${{FAKE_KICKSTART_FAIL:-0}}" = "1" ]; then
    echo "kickstart error" >&2
    exit 1
  fi
  if [ -f {str(server_pid_file)!r} ]; then
    old=$(cat {str(server_pid_file)!r} 2>/dev/null || true)
    [ -n "$old" ] && kill "$old" 2>/dev/null || true
  fi
  {sys.executable!r} -I -B {str(health_script)!r} {self.free_port} </dev/null >/dev/null 2>&1 9<&- &
  new_pid=$!
  echo "$new_pid" > {str(server_pid_file)!r}
  echo "$new_pid" > {str(pid_state)!r}
  exit 0
fi
exit 1
""",
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith("LIVE_BOARD_")}
        env["PATH"] = str(self.bin_dir) + os.pathsep + env["PATH"]

        # Without server.pid, restart must kickstart launchd and wait for /api/health 200.
        res = subprocess.run(
            ["bash", str(LIVE_BOARD_CTL), "restart", "--workro-config", str(self.cfg_dir)],
            env=env, capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("not running", res.stdout)
        new_pid = pid_state.read_text(encoding="utf-8").strip()
        self.assertIn(f"restarted under launchd pid={new_pid}", res.stdout)
        uid = os.getuid()
        logged = log.read_text(encoding="utf-8").splitlines()
        self.assertIn(f"kickstart -k gui/{uid}/{self.label}", logged)

        # If kickstart fails, restart must exit non-zero.
        env_fail = dict(env, FAKE_KICKSTART_FAIL="1")
        res_fail = subprocess.run(
            ["bash", str(LIVE_BOARD_CTL), "restart", "--workro-config", str(self.cfg_dir)],
            env=env_fail, capture_output=True, text=True, timeout=90,
        )
        self.assertNotEqual(res_fail.returncode, 0)
        self.assertIn("kickstart -k failed", res_fail.stderr)


if __name__ == "__main__":
    unittest.main()
