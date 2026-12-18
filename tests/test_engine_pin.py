"""Tests for per-run engine version pinning via scripts/ops/workro-launch.sh."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = REPO_ROOT / "scripts" / "ops" / "workro-launch.sh"
HELPER_PY = REPO_ROOT / "scripts" / "ops" / "workro_launch.py"
REPO = "example-org/demo"

FAKE_GH = '''#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
actor = {"type": "User", "login": "operator"}
reviewer = {"type": "User", "login": "reviewer"}
pr = {
    "number": 7,
    "head": {"sha": "a" * 40},
    "base": {"ref": "main", "repo": {"full_name": os.environ["REPO"]}},
    "merged": True,
    "state": "closed",
    "merged_at": "2026-01-01",
    "merge_commit_sha": os.environ["TARGET"],
    "merged_by": actor,
}
assert args[0] == "api" and args[2:] == ["--hostname", "github.com"]
endpoint = args[1]
if endpoint == "user":
    print(json.dumps(actor))
elif endpoint.endswith("/pulls/7"):
    print(json.dumps(pr))
elif endpoint.endswith("/pulls"):
    print(json.dumps([pr]))
elif endpoint.endswith("/" + "a" * 40 + "/statuses?per_page=100"):
    print(json.dumps([{"context": "88/review", "creator": reviewer, "state": "success"}]))
else:
    sys.exit(1)
'''

SYNTH_WORKRO_BIN = '''#!/usr/bin/env python3
from pathlib import Path
import sys

root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(root / "src"))
import engine_mod

print(f"{root}|{engine_mod.VERSION}")
'''

SYNTH_WORKRO_RUN = '''#!/usr/bin/env python3
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
WORKRO_BIN = ROOT / "bin" / "workro"
sys.path.insert(0, str(ROOT / "src"))
import engine_mod


def call_sibling(env):
    cp = subprocess.run(
        [sys.executable, "-B", str(WORKRO_BIN)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return cp.stdout.strip()


def main():
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument("--state-dir", default="")
    p.add_argument("--config-dir", default="")
    p.add_argument("--ready-file", default="")
    p.add_argument("--go-file", default="")
    p.add_argument("--tag", default="default")
    args = p.parse_args()

    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    before = call_sibling(env)
    if args.ready_file:
        Path(args.ready_file).write_text(f"{os.getpid()}|{ROOT}|{before}\\n", encoding="utf-8")
    if args.go_file:
        deadline = time.monotonic() + 20.0
        while not Path(args.go_file).exists():
            if time.monotonic() >= deadline:
                sys.stderr.write("timed out waiting for go-file\\n")
                sys.exit(19)
            time.sleep(0.05)
    after = call_sibling(env)

    state_dir = args.state_dir or os.environ.get("WORKRO_STATE_DIR") or ""
    if state_dir:
        out_path = Path(state_dir) / "driver-output.json"
        out_path.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "driver_path": str(Path(__file__).resolve()),
                    "engine_root": str(ROOT),
                    "module_version": engine_mod.VERSION,
                    "before": before,
                    "after": after,
                    "tag": args.tag,
                },
                sort_keys=True,
            )
            + "\\n",
            encoding="utf-8",
        )


if __name__ == "__main__":
    main()
'''


def _compute_dir_digest(root: Path) -> str:
    """Independent tree hash helper for test assertions."""
    hasher = hashlib.sha256()
    entries = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        for name in dirnames:
            full = base / name
            st = os.lstat(full)
            if not stat.S_ISDIR(st.st_mode):
                raise AssertionError(f"non-dir entry: {full}")
            rel = full.relative_to(root).as_posix()
            entries.append(("D", rel, False, 0, b""))
        for name in filenames:
            full = base / name
            st = os.lstat(full)
            if not stat.S_ISREG(st.st_mode):
                raise AssertionError(f"non-file entry: {full}")
            rel = full.relative_to(root).as_posix()
            data = full.read_bytes()
            entries.append(("F", rel, bool(st.st_mode & 0o111), len(data), hashlib.sha256(data).digest()))
    entries.sort(key=lambda item: (item[1], item[0]))
    for kind, rel, is_exec, size, digest in entries:
        hasher.update(f"{kind}:{rel}:{int(is_exec)}:{size}:".encode("utf-8"))
        hasher.update(digest)
        hasher.update(b"\n")
    return hasher.hexdigest()


def _wait_for_file(path: Path, timeout: float = 15.0, proc: subprocess.Popen | None = None) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if proc is not None and proc.poll() is not None:
            out, err = proc.communicate(timeout=5)
            raise AssertionError(f"process exited early (rc={proc.returncode}) before creating {path}: {out}{err}")
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for {path}")
        time.sleep(0.05)


def _close_proc_pipes(proc: subprocess.Popen) -> None:
    for stream in (proc.stdout, proc.stderr, proc.stdin):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _make_writable_tree(root: Path) -> None:
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        os.chmod(dirpath, 0o700)
        for name in filenames:
            full = os.path.join(dirpath, name)
            if not os.path.islink(full):
                os.chmod(full, 0o600)


class EnginePinTest(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="workro-epin-")
        self.root = Path(os.path.realpath(self._td.name))
        self.src = self.root / "source"
        self.dest = self.root / "deployment"
        self.dest.mkdir(mode=0o700)
        self.src.mkdir()
        self.cfg = self.root / "config"
        self.cfg.mkdir(mode=0o700)
        (self.cfg / "deploy.json").write_text(json.dumps({"repo": REPO}), encoding="utf-8")

        self.fake_bin = self.root / "fake-bin"
        self.fake_bin.mkdir(mode=0o700)
        gh = self.fake_bin / "gh"
        gh.write_text(FAKE_GH, encoding="utf-8")
        gh.chmod(0o700)

        real_git = shutil.which("git")
        self.assertIsNotNone(real_git)
        wrapper = self.fake_bin / "git"
        wrapper.write_text(
            "#!/usr/bin/env bash\n"
            "set -eu\n"
            'if [[ ${1:-} == -C && ${3:-} == fetch ]]; then\n'
            '  set -- -C "$2" fetch -q --no-tags . refs/heads/main\n'
            "fi\n"
            'exec "$REAL_GIT" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o700)

        self.env = {
            "PATH": str(self.fake_bin) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
            "REAL_GIT": real_git,
            "REPO": REPO,
            "DEST_ROOT": str(self.dest),
            "WORKRO_CONFIG_DIR": str(self.cfg),
        }

        for folder in ("bin", "catalog", "config", "skills", "src", "vendor"):
            (self.src / folder).mkdir()
            (self.src / folder / "sample").write_text("base\n", encoding="utf-8")

        workro_bin = self.src / "bin" / "workro"
        workro_bin.write_text(SYNTH_WORKRO_BIN, encoding="utf-8")
        workro_bin.chmod(0o755)
        workro_run = self.src / "bin" / "workro-run"
        workro_run.write_text(SYNTH_WORKRO_RUN, encoding="utf-8")
        workro_run.chmod(0o755)
        (self.src / "src" / "engine_mod.py").write_text('VERSION = "v1"\n', encoding="utf-8")

        for name in ("deploy-main.sh", "drift-check.sh", "lib/deploy-gate.sh", "lib/deploy_gate.py"):
            target = self.src / "scripts" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO_ROOT / "scripts" / name, target)

        gate_py = self.src / "scripts" / "lib" / "deploy_gate.py"
        text = gate_py.read_text(encoding="utf-8")
        start = text.index("PRODUCTION_GH_PATHS =")
        end = text.index("SHA_RE =", start)
        gate_py.write_text(text[:start] + f"PRODUCTION_GH_PATHS = ({str(gh)!r},)\n" + text[end:], encoding="utf-8")

        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", f"https://github.com/{REPO}.git")
        self.c1 = self.commit("v1")
        self._install_gate(self.c1)

    def tearDown(self) -> None:
        engines = self.dest / "engines"
        if engines.exists():
            _make_writable_tree(engines)
        self._td.cleanup()

    def git(self, *args: str) -> str:
        return subprocess.check_output(
            [self.env["REAL_GIT"], "-C", str(self.src), *args],
            env=self.env,
            text=True,
        ).strip()

    def commit(self, msg: str) -> str:
        self.git("add", "-A")
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture.invalid",
            "commit",
            "-qm",
            msg,
        )
        sha = self.git("rev-parse", "HEAD")
        self.env["TARGET"] = sha
        return sha

    def _install_gate(self, sha: str) -> None:
        cp = subprocess.run(
            ["bash", str(REPO_ROOT / "scripts" / "deploy-main.sh"), "--install-gate", sha, str(self.src)],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        state = self.dest / "state" / "deploy-main"
        state.mkdir(parents=True, exist_ok=True)
        actors = state / "trusted-actors"
        actors.write_text("operator\nreviewer\n", encoding="utf-8")
        actors.chmod(0o600)

    def deploy(self, expected: int = 0) -> subprocess.CompletedProcess:
        entry = self.dest / "scripts" / "deploy-main.sh"
        cp = subprocess.run(
            ["bash", str(entry), str(self.src)],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(cp.returncode, expected, cp.stdout + cp.stderr)
        return cp

    def _launch_env(self, *, include_src: bool = True, extra: dict | None = None) -> dict:
        env = dict(self.env)
        if include_src:
            env["SRC_ROOT"] = str(self.src)
        else:
            env.pop("SRC_ROOT", None)
        if extra:
            env.update(extra)
        return env

    def launch(self, driver_args: list[str], *, launcher_args: list[str] | None = None,
               include_src: bool = True, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        cmd = ["bash", str(LAUNCHER)]
        if launcher_args:
            cmd.extend(launcher_args)
        cmd.append("--")
        cmd.extend(driver_args)
        return subprocess.run(
            cmd,
            env=self._launch_env(include_src=include_src, extra=extra_env),
            capture_output=True,
            text=True,
            timeout=30,
        )

    def launch_popen(self, driver_args: list[str], *, launcher_args: list[str] | None = None,
                     include_src: bool = True, extra_env: dict | None = None) -> subprocess.Popen:
        cmd = ["bash", str(LAUNCHER)]
        if launcher_args:
            cmd.extend(launcher_args)
        cmd.append("--")
        cmd.extend(driver_args)
        return subprocess.Popen(
            cmd,
            env=self._launch_env(include_src=include_src, extra=extra_env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def cleanup_cmd(self, *extra_args: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(LAUNCHER), "cleanup", *extra_args],
            env=self._launch_env(include_src=False, extra=extra_env),
            capture_output=True,
            text=True,
            timeout=30,
        )

    def _commit_version(self, label: str) -> str:
        (self.src / "src" / "engine_mod.py").write_text(f'VERSION = "{label}"\n', encoding="utf-8")
        (self.src / "src" / "sample").write_text(f"{label}\n", encoding="utf-8")
        return self.commit(label)

    def test_e1_two_deploys_and_launches_leave_two_engine_dirs_first_unchanged(self) -> None:
        self.deploy()
        st1 = self.root / "state-e1-1"
        res1 = self.launch(["--state-dir", str(st1), "--tag", "run1"])
        self.assertEqual(res1.returncode, 0, res1.stdout + res1.stderr)

        dir1 = self.dest / "engines" / self.c1
        hash_file1 = self.dest / "engines" / f"{self.c1}.sha256"
        self.assertTrue(dir1.is_dir())
        self.assertTrue(hash_file1.is_file())
        digest1_before = _compute_dir_digest(dir1)
        recorded1 = hash_file1.read_text(encoding="utf-8").strip()
        self.assertEqual(len(recorded1), 64)
        self.assertEqual(dir1.stat().st_mode & 0o222, 0)

        c2 = self._commit_version("v2")
        self.deploy()
        st2 = self.root / "state-e1-2"
        res2 = self.launch(["--state-dir", str(st2), "--tag", "run2"])
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)

        dir2 = self.dest / "engines" / c2
        hash_file2 = self.dest / "engines" / f"{c2}.sha256"
        self.assertTrue(dir1.is_dir())
        self.assertTrue(dir2.is_dir())
        self.assertTrue(hash_file2.is_file())

        last_deployed = (self.dest / "state" / "deploy-main" / "last-deployed").read_text(encoding="utf-8").strip()
        self.assertEqual(last_deployed, c2)

        ej1 = json.loads((st1 / "engine.json").read_text(encoding="utf-8"))
        ej2 = json.loads((st2 / "engine.json").read_text(encoding="utf-8"))
        self.assertEqual(ej1["commit"], self.c1)
        self.assertEqual(ej2["commit"], c2)
        self.assertEqual(ej2["directory"], str(dir2))
        self.assertEqual(ej2["tree_hash"], hash_file2.read_text(encoding="utf-8").strip())
        self.assertNotEqual(ej1["tree_hash"], ej2["tree_hash"])

        # First directory is completely unchanged.
        self.assertEqual(_compute_dir_digest(dir1), digest1_before)
        self.assertEqual(hash_file1.read_text(encoding="utf-8").strip(), recorded1)

    def test_e2_live_run_keeps_first_engine_across_second_deploy(self) -> None:
        self.deploy()
        st1 = self.root / "state-e2-1"
        ready = self.root / "e2-ready"
        go = self.root / "e2-go"

        proc = self.launch_popen(["--state-dir", str(st1), "--ready-file", str(ready), "--go-file", str(go)])
        try:
            _wait_for_file(ready, proc=proc)
            ej1 = json.loads((st1 / "engine.json").read_text(encoding="utf-8"))
            self.assertEqual(ej1["commit"], self.c1)
            self.assertEqual(ej1["directory"], str(self.dest / "engines" / self.c1))
            self.assertTrue(ej1["resolved_at"].endswith("Z"))

            # Deploy v2 while Run 1 is still live (must succeed and replace release/).
            c2 = self._commit_version("v2")
            self.deploy()
            self.assertEqual(
                (self.dest / "state" / "deploy-main" / "last-deployed").read_text(encoding="utf-8").strip(),
                c2,
            )
            self.assertIn('VERSION = "v2"', (self.dest / "release" / "src" / "engine_mod.py").read_text(encoding="utf-8"))

            go.write_text("proceed\n", encoding="utf-8")
            stdout, stderr = proc.communicate(timeout=20)
            self.assertEqual(proc.returncode, 0, stdout + stderr)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            _close_proc_pipes(proc)

        out = json.loads((st1 / "driver-output.json").read_text(encoding="utf-8"))
        dir1 = str(self.dest / "engines" / self.c1)
        self.assertEqual(out["engine_root"], dir1)
        self.assertEqual(out["module_version"], "v1")
        self.assertEqual(out["before"], f"{dir1}|v1")
        self.assertEqual(out["after"], f"{dir1}|v1")

        ej1_after = json.loads((st1 / "engine.json").read_text(encoding="utf-8"))
        self.assertEqual(ej1_after["commit"], self.c1)
        self.assertEqual(ej1_after["directory"], dir1)

    def test_e3_refuses_tree_hash_mismatch_and_uncreatable_commit(self) -> None:
        self.deploy()
        st1 = self.root / "state-e3-init"
        res1 = self.launch(["--state-dir", str(st1)])
        self.assertEqual(res1.returncode, 0, res1.stdout + res1.stderr)

        # Case A: recorded tree hash differs from directory's tree hash.
        hash_file = self.dest / "engines" / f"{self.c1}.sha256"
        hash_file.chmod(0o600)
        hash_file.write_text("0" * 64 + "\n", encoding="utf-8")
        hash_file.chmod(0o400)
        st_bad_hash = self.root / "state-e3-hash"
        res_hash = self.launch(["--state-dir", str(st_bad_hash)])
        self.assertNotEqual(res_hash.returncode, 0)
        self.assertIn("tree_hash_mismatch", res_hash.stderr)
        self.assertFalse((st_bad_hash / "engine.json").exists())
        self.assertFalse((st_bad_hash / "driver-output.json").exists())

        # Case B1: last-deployed names a commit absent from SRC_ROOT (cannot be made).
        cursor = self.dest / "state" / "deploy-main" / "last-deployed"
        missing_sha = "b" * 40
        cursor.write_text(missing_sha + "\n", encoding="utf-8")
        cursor.chmod(0o600)
        st_missing_sha = self.root / "state-e3-missing-sha"
        res_missing = self.launch(["--state-dir", str(st_missing_sha)])
        self.assertNotEqual(res_missing.returncode, 0)
        self.assertIn("src_commit_missing", res_missing.stderr)
        self.assertFalse((self.dest / "engines" / missing_sha).exists())
        self.assertFalse((st_missing_sha / "engine.json").exists())

        # Case B2: destination engine path is blocked by a regular file so directory cannot be made.
        cursor.write_text(self.c1 + "\n", encoding="utf-8")
        cursor.chmod(0o600)
        c2 = self._commit_version("v2")
        self.deploy()
        blocker = self.dest / "engines" / c2
        blocker.write_text("not a directory\n", encoding="utf-8")
        st_blocked = self.root / "state-e3-blocked"
        res_blocked = self.launch(["--state-dir", str(st_blocked)])
        self.assertNotEqual(res_blocked.returncode, 0)
        self.assertIn("engine_dir_invalid", res_blocked.stderr)
        self.assertFalse((st_blocked / "engine.json").exists())

    def test_e4_cleanup_keeps_in_use_and_last_deployed_removes_unused(self) -> None:
        self.deploy()
        st1 = self.root / "state-e4-1"
        ready = self.root / "e4-ready"
        go = self.root / "e4-go"

        # C1: launch and keep alive (in use).
        proc1 = self.launch_popen(["--state-dir", str(st1), "--ready-file", str(ready), "--go-file", str(go)])
        try:
            _wait_for_file(ready, proc=proc1)
            c2 = self._commit_version("v2")
            self.deploy()
            res2 = self.launch(["--state-dir", str(self.root / "state-e4-2")])
            self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)

            # C3: deploy, launch, and finish (last-deployed).
            c3 = self._commit_version("v3")
            self.deploy()
            res3 = self.launch(["--state-dir", str(self.root / "state-e4-3")])
            self.assertEqual(res3.returncode, 0, res3.stdout + res3.stderr)

            # Cleanup must keep C1 (in use) and C3 (last-deployed), remove C2 (unused).
            clean = self.cleanup_cmd()
            self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
            self.assertTrue((self.dest / "engines" / self.c1).is_dir())
            self.assertFalse((self.dest / "engines" / c2).exists())
            self.assertFalse((self.dest / "engines" / f"{c2}.sha256").exists())
            self.assertFalse((self.dest / "engines" / f"{c2}.lock").exists())
            self.assertTrue((self.dest / "engines" / c3).is_dir())

            go.write_text("done\n", encoding="utf-8")
            stdout, stderr = proc1.communicate(timeout=20)
            self.assertEqual(proc1.returncode, 0, stdout + stderr)
        finally:
            if proc1.poll() is None:
                proc1.kill()
                proc1.wait(timeout=5)
            _close_proc_pipes(proc1)

    def test_e5_second_launch_same_commit_does_not_rewrite_dir(self) -> None:
        self.deploy()
        st1 = self.root / "state-e5-1"
        res1 = self.launch(["--state-dir", str(st1)])
        self.assertEqual(res1.returncode, 0, res1.stdout + res1.stderr)

        dir1 = self.dest / "engines" / self.c1
        driver1 = dir1 / "bin" / "workro-run"
        hash1 = self.dest / "engines" / f"{self.c1}.sha256"
        before_dir_stat = os.lstat(dir1)
        before_drv_stat = os.lstat(driver1)
        before_hash_stat = os.lstat(hash1)

        # Second launch of the same commit (even without SRC_ROOT) must reuse existing dir untouched.
        st2 = self.root / "state-e5-2"
        res2 = self.launch(["--state-dir", str(st2)], include_src=False)
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)

        after_dir_stat = os.lstat(dir1)
        after_drv_stat = os.lstat(driver1)
        after_hash_stat = os.lstat(hash1)
        self.assertEqual(after_dir_stat.st_ino, before_dir_stat.st_ino)
        self.assertEqual(after_dir_stat.st_mtime_ns, before_dir_stat.st_mtime_ns)
        self.assertEqual(after_drv_stat.st_ino, before_drv_stat.st_ino)
        self.assertEqual(after_drv_stat.st_mtime_ns, before_drv_stat.st_mtime_ns)
        self.assertEqual(after_hash_stat.st_ino, before_hash_stat.st_ino)
        self.assertEqual(after_hash_stat.st_mtime_ns, before_hash_stat.st_mtime_ns)

        ej2 = json.loads((st2 / "engine.json").read_text(encoding="utf-8"))
        self.assertEqual(ej2["commit"], self.c1)

    def test_e6_tampered_copy_refused_on_next_launch(self) -> None:
        self.deploy()
        st1 = self.root / "state-e6-1"
        res1 = self.launch(["--state-dir", str(st1)])
        self.assertEqual(res1.returncode, 0, res1.stdout + res1.stderr)

        # Tamper with a file inside the pinned read-only engine copy.
        dir1 = self.dest / "engines" / self.c1
        mod_dir = dir1 / "src"
        mod_file = mod_dir / "engine_mod.py"
        mod_dir.chmod(0o700)
        mod_file.chmod(0o600)
        mod_file.write_text('VERSION = "tampered"\n', encoding="utf-8")
        mod_file.chmod(0o400)
        mod_dir.chmod(0o500)

        st2 = self.root / "state-e6-2"
        res2 = self.launch(["--state-dir", str(st2)])
        self.assertNotEqual(res2.returncode, 0)
        self.assertIn("tree_hash_mismatch", res2.stderr)
        self.assertFalse((st2 / "engine.json").exists())
        self.assertFalse((st2 / "driver-output.json").exists())
        # Tampered directory must not be silently overwritten.
        self.assertIn("tampered", mod_file.read_text(encoding="utf-8"))

    def test_e7_cleanup_respects_external_shared_lock_and_removes_after_release(self) -> None:
        self.deploy()
        res1 = self.launch(["--state-dir", str(self.root / "state-e7-1")])
        self.assertEqual(res1.returncode, 0, res1.stdout + res1.stderr)

        # Deploy C2 so C1 is no longer last-deployed.
        self._commit_version("v2")
        self.deploy()

        lock_path = self.dest / "engines" / f"{self.c1}.lock"
        self.assertTrue(lock_path.exists())
        ready = self.root / "e7-lock-ready"
        release = self.root / "e7-lock-release"

        holder_code = (
            "import fcntl, os, pathlib, sys, time\n"
            "lock_path, ready_path, rel_path = sys.argv[1:4]\n"
            "fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_SH)\n"
            "pathlib.Path(ready_path).write_text('locked\\n', encoding='utf-8')\n"
            "deadline = time.monotonic() + 20.0\n"
            "while not pathlib.Path(rel_path).exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.05)\n"
            "fcntl.flock(fd, fcntl.LOCK_UN)\n"
            "os.close(fd)\n"
        )
        holder = subprocess.Popen(
            [sys.executable, "-B", "-c", holder_code, str(lock_path), str(ready), str(release)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            _wait_for_file(ready, proc=holder)
            clean_locked = self.cleanup_cmd()
            self.assertEqual(clean_locked.returncode, 0, clean_locked.stdout + clean_locked.stderr)
            self.assertTrue((self.dest / "engines" / self.c1).is_dir())

            release.write_text("unlock\n", encoding="utf-8")
            h_out, h_err = holder.communicate(timeout=15)
            self.assertEqual(holder.returncode, 0, h_out + h_err)
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.wait(timeout=5)
            _close_proc_pipes(holder)

        clean_unlocked = self.cleanup_cmd()
        self.assertEqual(clean_unlocked.returncode, 0, clean_unlocked.stdout + clean_unlocked.stderr)
        self.assertFalse((self.dest / "engines" / self.c1).exists())
        self.assertFalse((self.dest / "engines" / f"{self.c1}.sha256").exists())
        self.assertFalse(lock_path.exists())

    def test_e8_t5_drifted_or_interrupted_release_never_copied(self) -> None:
        self.deploy()

        # Simulation 1: hand edit to release/ before first launch of C1.
        sample = self.dest / "release" / "src" / "sample"
        original_sample = sample.read_text(encoding="utf-8")
        sample.write_text("hand-edited\n", encoding="utf-8")
        st_edit = self.root / "state-e8-edit"
        res_edit = self.launch(["--state-dir", str(st_edit)])
        self.assertNotEqual(res_edit.returncode, 0)
        self.assertIn("release_drift", res_edit.stderr)
        self.assertFalse((self.dest / "engines" / self.c1).exists())
        self.assertFalse((st_edit / "engine.json").exists())
        sample.write_text(original_sample, encoding="utf-8")

        # Simulation 2: leftover .stage.* from an interrupted deploy.
        leftover_stage = self.dest / ".stage.interrupted"
        leftover_stage.mkdir(mode=0o700)
        st_stage = self.root / "state-e8-stage"
        res_stage = self.launch(["--state-dir", str(st_stage)])
        self.assertNotEqual(res_stage.returncode, 0)
        self.assertIn("deploy_interrupted", res_stage.stderr)
        self.assertFalse((self.dest / "engines" / self.c1).exists())
        self.assertFalse((st_stage / "engine.json").exists())
        leftover_stage.rmdir()

        # Simulation 3: interrupted deploy swapped release to C2 but never updated last-deployed (still C1).
        c2 = self._commit_version("v2")
        self.deploy()
        cursor = self.dest / "state" / "deploy-main" / "last-deployed"
        cursor.write_text(self.c1 + "\n", encoding="utf-8")
        cursor.chmod(0o600)
        st_mismatch = self.root / "state-e8-mismatch"
        res_mismatch = self.launch(["--state-dir", str(st_mismatch)])
        self.assertNotEqual(res_mismatch.returncode, 0)
        self.assertIn("release_drift", res_mismatch.stderr)
        self.assertFalse((self.dest / "engines" / self.c1).exists())
        self.assertFalse((self.dest / "engines" / c2).exists())
        self.assertFalse((st_mismatch / "engine.json").exists())

    def test_src_root_head_ahead_still_verifies_last_deployed_cleanly(self) -> None:
        self.deploy()
        # Source checkout advances to C2, while deployment still cleanly holds C1.
        self._commit_version("v2")
        st1 = self.root / "state-ahead-1"
        res = self.launch(["--state-dir", str(st1)])
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        ej = json.loads((st1 / "engine.json").read_text(encoding="utf-8"))
        self.assertEqual(ej["commit"], self.c1)

    def test_deploy_lock_held_refuses_when_timeout_zero(self) -> None:
        self.deploy()
        lock_dir = self.dest / ".deploy-lock"
        lock_dir.mkdir(mode=0o700)
        try:
            st = self.root / "state-lock-busy"
            res = self.launch(
                ["--state-dir", str(st)],
                launcher_args=["--deploy-lock-timeout", "0"],
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("deploy_lock_busy", res.stderr)
            self.assertFalse((st / "engine.json").exists())
        finally:
            lock_dir.rmdir()

    def test_cleanup_refuses_when_last_deployed_missing_or_corrupt(self) -> None:
        self.deploy()
        res1 = self.launch(["--state-dir", str(self.root / "state-cu-1")])
        self.assertEqual(res1.returncode, 0, res1.stdout + res1.stderr)
        cursor = self.dest / "state" / "deploy-main" / "last-deployed"
        cursor.write_text("not-a-sha\n", encoding="utf-8")
        cursor.chmod(0o600)
        clean = self.cleanup_cmd()
        self.assertNotEqual(clean.returncode, 0)
        self.assertIn("last_deployed_invalid", clean.stderr)
        self.assertTrue((self.dest / "engines" / self.c1).is_dir())

    def test_state_dir_env_fallback_and_direct_args_without_separator(self) -> None:
        self.deploy()
        st_env = self.root / "state-from-env"
        cp = subprocess.run(
            ["bash", str(LAUNCHER), "--dest-root", str(self.dest), "--src-root", str(self.src), "--tag", "env-sd"],
            env=self._launch_env(include_src=False, extra={"WORKRO_STATE_DIR": str(st_env)}),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        ej = json.loads((st_env / "engine.json").read_text(encoding="utf-8"))
        self.assertEqual(ej["commit"], self.c1)
        out = json.loads((st_env / "driver-output.json").read_text(encoding="utf-8"))
        self.assertEqual(out["tag"], "env-sd")


if __name__ == "__main__":
    unittest.main()
