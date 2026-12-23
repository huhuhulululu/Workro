"""Tests for the Mode A keyless VM entry shim (`scripts/vm/keyless_entry.py`).

All tests run strictly offline using a fake provider script in a temporary
directory, temporary `VM_STATE`/`HOME`/`TMPDIR`, and zero network/SSH calls.
"""

from __future__ import annotations

import ast
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import threading
import time
import unittest

from tests import config_test_dir
from workro.vm_adapter import (
    KEYLESS_ENV_ALLOWLIST,
    MAX_OUTPUT_LIMIT,
    LeaseResult,
    RunResult,
    VMLeaseAdapter,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIM_PATH = REPO_ROOT / "scripts" / "vm" / "keyless_entry.py"


def _make_tarball(path: Path, files: dict[str, bytes] | None = None, *, extra_members=None) -> Path:
    items = files if files is not None else {"hello.txt": b"ok\n"}
    with tarfile.open(path, "w") as tf:
        for name, data in items.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
        if extra_members:
            for info, payload in extra_members:
                if payload is None:
                    tf.addfile(info)
                else:
                    tf.addfile(info, io.BytesIO(payload))
    return path


def _repo_env(root: Path, *, existing_repo=False) -> dict:
    repo = root / "repo"
    policy = root / "repo-policy.json"
    cloud = root / "cloud.md"
    if not repo.exists() or existing_repo:
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                        "https://example.invalid/example/repo.git"], check=True)
        policy.write_text('{"example/repo":{"local_only":false}}', encoding="utf-8")
        cloud.write_text("| example/repo | synthetic |\n", encoding="utf-8")
    return {"PROVIDER_REPO": str(repo), "WORKRO_REPO_POLICY": str(policy),
            "WORKRO_CLOUD_LANE_FILE": str(cloud)}


def _default_provider_cfg() -> dict:
    return {
        "providers": ["fakeprov"],
        "accounts": ["acct-1"],
        "caps": {
            "max_runtime": True,
            "egress_enforced": True,
            "repo_allowed": True,
            "correlation_key": True,
            "accept": True,
            "max_concurrent": 2,
        },
        "slots": {"total": 0, "labeled": 0, "unlabeled": 0},
        "create": {"rc": 0, "doc": {"vm_id": "vm-001"}},
        "push": {"rc": 0},
        "exec_json": {
            "rc": 0,
            "doc": {
                "status": "exited",
                "exit_code": 0,
                "stdout": "suite passed\n",
                "stderr": "",
                "duration_ms": 42,
            },
        },
        "delete": {"rc": 0},
        "list": {"rc": 0, "doc": {"authoritative": True, "machines": []}},
    }


def _write_fake_provider(root: Path, cfg: dict, *, name: str = "fake-provider") -> tuple[Path, Path, Path]:
    """Create a fake executable provider script controlled by a JSON config file."""
    state_dir = root / f"{name}-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = state_dir / "provider_cfg.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    script = root / name
    body = f"""#!{sys.executable}
import json, os, shlex, shutil, signal, sqlite3, subprocess, sys, time
from pathlib import Path

STATE = Path({str(state_dir)!r})
CFG = json.loads((STATE / "provider_cfg.json").read_text(encoding="utf-8"))

argv = sys.argv[1:]
with (STATE / "calls.jsonl").open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "argv": argv,
        "env_keys": sorted(os.environ.keys()),
        "PROVIDER_REPO": os.environ.get("PROVIDER_REPO"),
        "PROVIDER_CALL": os.environ.get("PROVIDER_CALL"),
        "VM_TEST_API": os.environ.get("VM_TEST_API"),
    }}) + "\\n")

if argv == ["--list"]:
    if "list_providers_doc" in CFG:
        sys.stdout.write(json.dumps(CFG["list_providers_doc"]) + "\\n")
    else:
        sys.stdout.write(json.dumps({{"providers": CFG.get("providers", [])}}) + "\\n")
    sys.exit(CFG.get("list_providers_rc", 0))

if len(argv) < 2:
    sys.exit(2)

pid, act, rest = argv[0], argv[1], argv[2:]

def _spawn_grandchild(marker_name):
    gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    marker = STATE / marker_name
    temporary = marker.with_name(f".{{marker_name}}.{{os.getpid()}}.tmp")
    pids = {{"provider_pid": os.getpid(), "grandchild_pid": gc.pid}}
    try:
        temporary.write_text(json.dumps(pids), encoding="utf-8")
        os.replace(temporary, marker)
    finally:
        temporary.unlink(missing_ok=True)
    return gc

def _wait_to_finish(cfg, action):
    if cfg.get("finish_file"):
        deadline = time.monotonic() + 20
        while not Path(cfg["finish_file"]).exists():
            if time.monotonic() >= deadline:
                sys.exit(f"timed out waiting to finish the fixture {{action}}")
            time.sleep(0.01)

if act == "accounts":
    a_rc = CFG.get("accounts_rc", 0)
    if "accounts_doc" in CFG:
        sys.stdout.write(json.dumps(CFG["accounts_doc"]) + "\\n")
        sys.exit(a_rc)
    if a_rc != 0:
        sys.exit(a_rc)
    sys.stdout.write(json.dumps({{"accounts": CFG.get("accounts", [])}}) + "\\n")
    sys.exit(0)

if act == "caps":
    allowed = CFG.get("allowed_repos")
    repo = os.environ.get("PROVIDER_REPO")
    if allowed is not None and repo not in allowed:
        sys.stdout.write(json.dumps({{"egress_denied": True}}) + "\\n")
        sys.exit(2)
    if "caps_raw" in CFG:
        sys.stdout.write(CFG["caps_raw"])
        sys.exit(CFG.get("caps_rc", 0))
    sys.stdout.write(json.dumps(CFG["caps"]) + "\\n")
    sys.exit(CFG.get("caps_rc", 0))

if act == "slots":
    if CFG.get("slots_trigger_cooldown"):
        vm_state = os.environ.get("VM_STATE")
        if vm_state:
            conn = sqlite3.connect(str(Path(vm_state) / "vm-sessions" / "state.sqlite3"))
            conn.execute(
                "INSERT OR REPLACE INTO cooldown (id, provider, account, http_status, recorded_at_epoch, backoff_until_epoch, handle, post_create, reason) "
                "VALUES (1, 'fakeprov', 'acct-1', 429, ?, ?, NULL, 0, 'raced_during_probe')",
                (int(time.time()), int(time.time()) + 600),
            )
            conn.commit()
            conn.close()
    if "slots_raw" in CFG:
        sys.stdout.write(CFG["slots_raw"])
        sys.exit(CFG.get("slots_rc", 0))
    sys.stdout.write(json.dumps(CFG["slots"]) + "\\n")
    sys.exit(CFG.get("slots_rc", 0))

if act == "create":
    c = CFG.get("create", {{}})
    vm_state = os.environ.get("VM_STATE")
    if vm_state:
        db_path = Path(vm_state) / "vm-sessions" / "state.sqlite3"
        obs = {{"db_exists": db_path.is_file()}}
        if obs["db_exists"]:
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM slot WHERE id = 1").fetchone()
            obs["slot"] = dict(row) if row is not None else None
            conn.close()
        (STATE / "create_observed.json").write_text(json.dumps(obs), encoding="utf-8")
    if c.get("ready_file"):
        Path(c["ready_file"]).write_text(str(os.getpid()), encoding="utf-8")
    _wait_to_finish(c, "create")
    if c.get("spawn_grandchild_and_hang"):
        _spawn_grandchild("create_pids.json")
        time.sleep(60)
    if c.get("delay_s"):
        time.sleep(float(c["delay_s"]))
    if c.get("sigkill"):
        os.kill(os.getpid(), 9)
    if "raw" in c:
        sys.stdout.write(c["raw"])
        sys.exit(c.get("rc", 0))
    if "doc" in c:
        sys.stdout.write(json.dumps(c["doc"]) + "\\n")
    sys.exit(c.get("rc", 0))

if act == "push":
    p = CFG.get("push", {{}})
    if len(rest) == 3 and rest[2].endswith("/writer.prompt"):
        dest = Path(rest[2])
        assert dest.parent.parent == STATE / "vm-tmp"
        shutil.copyfile(rest[1], dest)
        sys.exit(0)
    if len(rest) >= 3:
        staged_path = Path(rest[1])
        resolved_path = staged_path.resolve()
        (STATE / "push_observed.json").write_text(json.dumps({{
            "pushed_argv": rest[1],
            "pushed_cwd": os.getcwd(),
            "pushed_path": str(resolved_path),
            "pushed_bytes": staged_path.read_bytes().hex() if staged_path.is_file() else None,
        }}), encoding="utf-8")
    if p.get("trigger_cooldown_after_push"):
        vm_state = os.environ.get("VM_STATE")
        if vm_state:
            conn = sqlite3.connect(str(Path(vm_state) / "vm-sessions" / "state.sqlite3"))
            conn.execute(
                "INSERT OR REPLACE INTO cooldown (id, provider, account, http_status, recorded_at_epoch, backoff_until_epoch, handle, post_create, reason) "
                "VALUES (1, 'fakeprov', 'acct-1', 429, ?, ?, NULL, 1, 'raced_after_push')",
                (int(time.time()), int(time.time()) + 600),
            )
            conn.commit()
            conn.close()
    if "doc" in p:
        sys.stdout.write(json.dumps(p["doc"]) + "\\n")
    sys.exit(p.get("rc", 0))

if act == "exec-stdin" and CFG.get("exec_json", {{}}).get("run_wrapper_locally"):
    command = rest[2]
    root = Path(shlex.split(command)[-1])
    assert root.parent == STATE / "vm-tmp"
    proc = subprocess.run(["sh", "-c", command], capture_output=True, timeout=int(rest[1]))
    if proc.returncode:
        sys.exit(proc.returncode)
    assert (root / "writer.key").stat().st_mode & 0o777 == 0o600
    (STATE / "key-mode-ok").touch()
    es = CFG.get("exec_stdin", {{}})
    if "doc" in es:
        sys.stdout.write(json.dumps(es["doc"]) + "\\n")
        sys.exit(es.get("rc", 0))
    if not CFG.get("drop_key_sentinel"):
        sys.stdout.buffer.write(proc.stdout)
    sys.exit(0)

if act == "exec-json":
    e = CFG.get("exec_json", {{}})
    if e.get("ready_file"):
        Path(e["ready_file"]).write_text(str(os.getpid()), encoding="utf-8")
    if e.get("spawn_grandchild_and_hang"):
        _spawn_grandchild("exec_pids.json")
        time.sleep(60)
    if e.get("delay_s"):
        time.sleep(float(e["delay_s"]))
    after_action = e.get("after_action_override")
    if isinstance(after_action, dict):
        target_act = after_action.get("after_action")
        logged_calls = [json.loads(line) for line in (STATE / "calls.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        if any(len(x["argv"]) >= 2 and x["argv"][1] == target_act for x in logged_calls):
            if "doc" in after_action:
                sys.stdout.write(json.dumps(after_action["doc"]) + "\\n")
            sys.exit(after_action.get("rc", 0))
    if e.get("run_wrapper_locally") and len(rest) >= 3:
        wrapper = rest[2]
        if e.get("kill_finish_without_running") and "writer.status.json" in wrapper:
            sys.stdout.write(json.dumps({{
                "status": "killed",
                "signal": int(e["kill_finish_without_running"]),
                "stdout": "",
                "stderr": "",
                "duration_ms": 10,
            }}) + "\\n")
            sys.exit(0)
        obs = json.loads((STATE / "push_observed.json").read_text(encoding="utf-8"))
        tar_copy = str(STATE / "pushed.tar")
        calls = [json.loads(line) for line in (STATE / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
        push_call = [x for x in calls if len(x["argv"]) >= 5 and x["argv"][1] == "push"
                     and x["argv"][4].endswith(".tar")][-1]
        remote_tar = push_call["argv"][4]
        if remote_tar in wrapper:
            Path(tar_copy).write_bytes(bytes.fromhex(obs["pushed_bytes"]))
            wrapper_local = wrapper.replace(remote_tar, tar_copy)
        else:
            wrapper_local = wrapper
        vm_tmp = STATE / "vm-tmp"
        vm_tmp.mkdir(parents=True, exist_ok=True)
        run_env = dict(os.environ, TMPDIR=str(vm_tmp))
        tmo = int(rest[1]) if rest[1].isdigit() else None
        try:
            proc = subprocess.run(["sh", "-c", wrapper_local], capture_output=True, text=True, env=run_env, timeout=tmo)
        except subprocess.TimeoutExpired:
            sys.stdout.write(json.dumps({{
                "status": "timeout",
                "timed_out": True,
                "stdout": "",
                "stderr": "",
                "duration_ms": 10,
            }}) + "\\n")
            sys.exit(0)
        if proc.returncode < 0:
            sys.stdout.write(json.dumps({{
                "status": "killed",
                "signal": -proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
                "duration_ms": 10,
            }}) + "\\n")
        else:
            sys.stdout.write(json.dumps({{
                "status": "exited",
                "exit_code": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
                "duration_ms": 10,
            }}) + "\\n")
        sys.exit(0)
    if "raw" in e:
        sys.stdout.write(e["raw"])
        sys.exit(e.get("rc", 0))
    if "doc" in e:
        sys.stdout.write(json.dumps(e["doc"]) + "\\n")
    sys.exit(e.get("rc", 0))

if act == "job-start":
    js = CFG.get("job_start", {{}})
    if "doc" in js:
        sys.stdout.write(json.dumps(js["doc"]) + "\\n")
        sys.exit(js.get("rc", 0))
    if CFG.get("exec_json", {{}}).get("run_wrapper_locally") and len(rest) >= 2:
        jobs_dir = STATE / "jobs"
        jobs_dir.mkdir(parents=True, exist_ok=True)
        vm_tmp = STATE / "vm-tmp"
        vm_tmp.mkdir(parents=True, exist_ok=True)
        job_id = f"job-{{os.getpid()}}-{{len(list(jobs_dir.glob('*.meta.json'))) + 1}}"
        done_path = jobs_dir / f"{{job_id}}.done.json"
        meta_path = jobs_dir / f"{{job_id}}.meta.json"
        helper_code = (
            "import json, os, signal, subprocess, sys\\n"
            "cmd, done_path = sys.argv[1], sys.argv[2]\\n"
            "proc = subprocess.Popen(['sh', '-c', cmd], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\\n"
            "def _on_term(sig, _frame):\\n"
            "    try: proc.kill()\\n"
            "    except OSError: pass\\n"
            "    try: proc.wait(timeout=1)\\n"
            "    except Exception: pass\\n"
            "    os._exit(128 + sig)\\n"
            "signal.signal(signal.SIGTERM, _on_term)\\n"
            "rc = proc.wait()\\n"
            "tmp = done_path + '.tmp'\\n"
            "with open(tmp, 'w', encoding='utf-8') as fh:\\n"
            "    json.dump({{'rc': rc, 'pid': os.getpid()}}, fh)\\n"
            "os.replace(tmp, done_path)\\n"
        )
        run_env = dict(os.environ, TMPDIR=str(vm_tmp))
        run_env["ANTHROPIC_" + "AUTH_TOKEN"] = "inherited-placeholder"
        proc = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", helper_code, rest[1], str(done_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            env=run_env,
        )
        meta_path.write_text(json.dumps({{"job_id": job_id, "pgid": proc.pid, "vm_id": rest[0]}}), encoding="utf-8")
        sys.stdout.write(job_id + "\\n")
        sys.exit(0)
    sys.exit(js.get("rc", 2))

if act == "job-wait":
    jw = CFG.get("job_wait", {{}})
    if jw.get("wait_for_file"):
        dl_f = time.monotonic() + 10.0
        while not Path(jw["wait_for_file"]).exists():
            if time.monotonic() >= dl_f:
                sys.exit("timed out waiting for job-wait ready file")
            time.sleep(0.01)
    if "raw" in jw:
        sys.stdout.write(jw["raw"])
        sys.exit(jw.get("rc", 0))
    if "doc" in jw:
        sys.stdout.write(json.dumps(jw["doc"]) + "\\n")
        sys.exit(jw.get("rc", 0))
    if CFG.get("exec_json", {{}}).get("run_wrapper_locally") and len(rest) >= 2:
        job_id = rest[1]
        wsec = int(rest[2]) if len(rest) >= 3 and rest[2].isdigit() else 60
        jobs_dir = STATE / "jobs"
        meta_path = jobs_dir / f"{{job_id}}.meta.json"
        done_path = jobs_dir / f"{{job_id}}.done.json"
        if not meta_path.is_file():
            sys.exit(2)
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        pgid = int(meta["pgid"])
        dl = time.monotonic() + float(wsec)
        while not done_path.exists():
            if time.monotonic() >= dl:
                sys.stdout.write(json.dumps({{"status": "timeout", "timed_out": True}}) + "\\n")
                sys.exit(124)
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                if done_path.exists():
                    break
                sys.stdout.write(json.dumps({{"status": "killed"}}) + "\\n")
                sys.exit(0)
            except PermissionError:
                pass
            time.sleep(0.01)
        done = json.loads(done_path.read_text(encoding="utf-8"))
        rc_val = int(done["rc"])
        result = {{"status": "exited", "exit_code": rc_val}}
        if jw.get("synthetic_stderr"):
            raw = jw["synthetic_stderr"]
            result["stderr"] = raw if isinstance(raw, str) else bytes(65 + (i * 7) % 26 for i in range(48)).decode()
        sys.stdout.write(json.dumps(result) + "\\n")
        if jw.get("propagate_rc"):
            sys.exit(rc_val if rc_val >= 0 else 128 + (-rc_val))
        sys.exit(0)
    sys.exit(jw.get("rc", 2))

if act == "job-kill":
    jk = CFG.get("job_kill", {{}})
    if "doc" in jk:
        sys.stdout.write(json.dumps(jk["doc"]) + "\\n")
        sys.exit(jk.get("rc", 0))
    if CFG.get("exec_json", {{}}).get("run_wrapper_locally") and len(rest) >= 2:
        job_id = rest[1]
        jobs_dir = STATE / "jobs"
        meta_path = jobs_dir / f"{{job_id}}.meta.json"
        if not meta_path.is_file():
            sys.exit(2)
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        pgid = int(meta["pgid"])
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
        dl = time.monotonic() + 0.2
        while time.monotonic() < dl:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                break
            except OSError:
                break
            time.sleep(0.01)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass
        dl = time.monotonic() + 1.0
        while time.monotonic() < dl:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                break
            except OSError:
                break
            time.sleep(0.01)
        (jobs_dir / f"{{job_id}}.killed").write_text(json.dumps({{"pgid": pgid}}), encoding="utf-8")
        sys.stdout.write(json.dumps({{"status": "killed", "job_id": job_id}}) + "\\n")
        sys.exit(0)
    sys.exit(jk.get("rc", 2))

if act == "delete":
    d = CFG.get("delete", {{}})
    if d.get("ready_file"):
        Path(d["ready_file"]).write_text(str(os.getpid()), encoding="utf-8")
    if d.get("spawn_grandchild_and_hang"):
        _spawn_grandchild("delete_pids.json")
        time.sleep(60)
    _wait_to_finish(d, "delete")
    if "doc" in d:
        sys.stdout.write(json.dumps(d["doc"]) + "\\n")
    sys.exit(d.get("rc", 0))

if act == "list":
    l = CFG.get("list", {{}})
    if "raw" in l:
        sys.stdout.write(l["raw"])
        sys.exit(l.get("rc", 0))
    if "doc" in l:
        sys.stdout.write(json.dumps(l["doc"]) + "\\n")
    sys.exit(l.get("rc", 0))

sys.exit(2)
"""
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return script, cfg_path, state_dir


def _read_provider_calls(state_dir: Path) -> list[dict]:
    path = state_dir / "calls.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _write_adapter_config(root: Path, *, entry: Path = SHIM_PATH, provider_cmd: Path | None = None) -> Path:
    cfg_dir = root / "workro-cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    doc = {"vm_lease_entry": str(entry)}
    if provider_cmd is not None:
        doc["vm_provider_cmd"] = str(provider_cmd)
    (cfg_dir / "config.json").write_text(json.dumps(doc), encoding="utf-8")
    return cfg_dir


def _run_shim_cli(argv: list[str], env: dict[str, str], timeout: float = 30.0) -> tuple[int, dict | None, str]:
    proc = subprocess.run(
        [str(SHIM_PATH)] + argv,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    doc = json.loads(proc.stdout.strip()) if proc.stdout.strip() else None
    return proc.returncode, doc, proc.stderr


def _db_query(vm_state: Path, sql: str, params=()):
    conn = sqlite3.connect(str(vm_state / "vm-sessions" / "state.sqlite3"))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _db_exec(vm_state: Path, sql: str, params=()):
    conn = sqlite3.connect(str(vm_state / "vm-sessions" / "state.sqlite3"))
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_for_file(path: Path, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if path.exists() and path.stat().st_size > 0:
            return
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for {path}")
        time.sleep(0.01)


class WaitForFileTests(unittest.TestCase):
    def test_wait_for_file_polls_until_nonempty(self):
        from unittest.mock import patch

        with config_test_dir() as td:
            path = Path(os.path.realpath(td)) / "marker"
            path.touch()

            saw_poll_while_empty = threading.Event()
            write_monotonic = [None]
            done_monotonic = [None]
            real_sleep = time.sleep

            def tracking_sleep(seconds: float) -> None:
                if path.exists() and path.stat().st_size == 0:
                    saw_poll_while_empty.set()
                real_sleep(seconds)

            def waiter() -> None:
                with patch("tests.test_keyless_entry.time.sleep", tracking_sleep):
                    _wait_for_file(path, timeout=2.0)
                done_monotonic[0] = time.monotonic()

            thread = threading.Thread(target=waiter)
            thread.start()
            self.assertTrue(
                saw_poll_while_empty.wait(timeout=1.5),
                "helper must poll while the file exists but is still empty",
            )
            write_monotonic[0] = time.monotonic()
            path.write_text("pid-12345")
            thread.join(timeout=2.0)
            self.assertFalse(thread.is_alive())
            self.assertIsNotNone(done_monotonic[0])
            self.assertGreaterEqual(done_monotonic[0], write_monotonic[0])
            self.assertEqual(path.read_bytes(), b"pid-12345")

    def test_wait_for_file_empty_file_times_out(self):
        with config_test_dir() as td:
            path = Path(os.path.realpath(td)) / "empty"
            path.touch()
            with self.assertRaises(AssertionError) as ctx:
                _wait_for_file(path, timeout=0.15)
            self.assertEqual(str(ctx.exception), f"timed out waiting for {path}")

    def test_wait_for_file_missing_times_out(self):
        with config_test_dir() as td:
            path = Path(os.path.realpath(td)) / "missing"
            with self.assertRaises(AssertionError) as ctx:
                _wait_for_file(path, timeout=0.15)
            self.assertEqual(str(ctx.exception), f"timed out waiting for {path}")


class InstaboxEntryTests(unittest.TestCase):
    def setUp(self):
        temp = config_test_dir()
        self.addCleanup(temp.cleanup)
        root = self.root = Path(os.path.realpath(temp.name))
        state = root / "vm"
        state.mkdir(mode=0o700)
        registry = root / "console" / "shared.json"
        registry.parent.mkdir()
        registry.write_text(json.dumps({"instabox": {"accounts": [
            {"id": name, "tier": "pro" if name == "paid" else "free"}
            for name in ("paid", "cooldown", "quarantine", "ready")
        ]}}))
        for name in ("cooldown", "quarantine"):
            (state / name).mkdir(parents=True)
            (state / name / name).write_text("4102444800\n")
        self.provider = root / "provider"
        self.provider.write_text(f"#!{sys.executable}\n" + r'''
import json, os, sqlite3, sys
from pathlib import Path
root = Path(__file__).parent
args = sys.argv[1:]
with (root / 'calls').open('a') as stream:
    print(json.dumps([args, sorted(os.environ)]), file=stream)
if args == ['--list']:
    print('instabox')
elif args == ['instabox', 'accounts']:
    print('paid\ncooldown\nquarantine\nready')
elif args == ['instabox', 'caps', 'ready']:
    print((root / 'caps').read_text())
elif args == ['instabox', 'slots', 'ready']:
    print('{"total":0,"labeled":0,"unlabeled":0}')
elif args[1] == 'create':
    with sqlite3.connect(root / 'vm/vm-sessions/state.sqlite3') as db:
        row = db.execute('SELECT state,correlation_id,correlation_key_supported,max_runtime_s FROM slot').fetchone()
        (root / 'reserved').write_text(json.dumps(row))
    print((root / 'result').read_text())
elif args[1] == 'exec-json':
    print('{"v":1,"status":"exited","exit_code":0,"error":null,"oom_killed":null}')
elif args == ['instabox', 'list', 'ready']:
    print((root / 'inventory').read_text())
elif args[1] not in ('push', 'delete'):
    sys.exit(2)
''')
        self.provider.chmod(0o700)
        self.caps = {"tier": "instabox", "max_runtime": False, "accept": True,
                     "labels": True, "max_concurrent": 1, "route_order_ok": True}
        (root / "caps").write_text(json.dumps(self.caps))
        (root / "result").write_text("m_synthetic")
        self.env = {**_repo_env(root), "WORKRO_VM_STATE_BASE": str(root), "VM_STATE": str(state),
                    "WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX": "synthetic", "HOME": str(root),
                    "WORKRO_INSTABOX_BIN": str(root / "stub"), "SSH_AGENT_PID": "1",
                    "SSH_AUTH_SOCK": "unused", "PROVIDER_CMD": str(self.provider),
                    "PATH": os.environ.get("PATH", os.defpath)}

    def test_writer_args_free_selection_and_plain_provider_lifecycle(self):
        cfg = _write_adapter_config(self.root, provider_cmd=self.provider)
        adapter = VMLeaseAdapter(config_dir=cfg, env=self.env, env_allowlist=KEYLESS_ENV_ALLOWLIST)
        args = ["--task-id", "test-a1-f1", "--max-turns", "40"]
        lease = adapter.acquire(args)
        self.assertEqual(lease.status, "leased", lease)
        reservation = json.loads((self.root / "reserved").read_text())
        self.assertEqual(reservation, ["creating", reservation[1], 0, 2700])
        self.assertRegex(reservation[1], r"^workro-[0-9a-f]{32}$")
        tar = _make_tarball(self.root / "repo.tar")
        result = adapter.run(lease, args + ["--tarball", str(tar), "--suite-cmd", "true"], suite_timeout=10)
        self.assertEqual(result.exit_code, 0, result)
        self.assertEqual(adapter.release(lease).status, "released")
        calls = [json.loads(line) for line in (self.root / "calls").read_text().splitlines()]
        self.assertEqual([argv[1] for argv, _ in calls[1:]],
                         ["accounts", "caps", "slots", "create", "push", "exec-json", "delete"])
        self.assertEqual(calls[4][0][2:], ["ready", "-", "template:agent-browser", args[1], lease.handle, "30"])
        self.assertEqual(calls[-1][0][2:], ["m_synthetic", "ready"])
        for _, keys in calls:
            self.assertTrue(set(KEYLESS_ENV_ALLOWLIST).issubset(keys))
            self.assertFalse(any(key.startswith("SSH_") for key in keys))
            self.assertNotIn("PROVIDER_CALL", keys)

    def test_acquire_passes_valid_image_and_rejects_malformed_image_before_provider(self):
        for image in ("default", "template:", "template:../base", "--tenant", "snapshot name", "snapshot:other"):
            with self.subTest(image=image):
                code, result, _ = _run_shim_cli(["acquire", f"--image={image}"], self.env)
                self.assertEqual((code, result["reason"]), (2, "invalid_vm_image"))
        self.assertFalse((self.root / "calls").exists())
        for image in ("snapshot_1", "template:my-base"):
            with self.subTest(image=image):
                code, result, _ = _run_shim_cli(["acquire", "--image", image], self.env)
                self.assertEqual(code, 0, result)
                calls = [json.loads(line)[0] for line in (self.root / "calls").read_text().splitlines()]
                self.assertEqual(calls[-1][4], image)
                self.assertEqual(_run_shim_cli(["release", result["handle"]], self.env)[0], 0)

    def test_a05_acquire_records_selected_image(self):
        code, result, _ = _run_shim_cli(["acquire", "--image", "snapshot_1"], self.env)
        self.assertEqual(code, 0, result)
        self.assertEqual(_db_query(Path(self.env["VM_STATE"]), "SELECT image FROM slot"), [{"image": "snapshot_1"}])

    def test_a05_revoked_egress_refuses_run_and_acquire_but_allows_release(self):
        code, result, _ = _run_shim_cli(["acquire"], self.env)
        self.assertEqual(code, 0, result)
        handle = result["handle"]
        Path(self.env["WORKRO_REPO_POLICY"]).write_text('{"example/repo":{"local_only":true}}')
        tarball = _make_tarball(self.root / "repo.tar")
        code, result, _ = _run_shim_cli(["run", handle, "--tarball", str(tarball), "--suite-cmd", "true", "--timeout", "10"], self.env)
        self.assertEqual((code, result["error"]), (2, "egress_denied"))
        code, result, _ = _run_shim_cli(["acquire"], self.env)
        self.assertEqual((code, result["reason"]), (2, "egress_denied"))
        code, result, _ = _run_shim_cli(["release", handle], self.env)
        self.assertEqual((code, result["status"]), (0, "released"))

    def test_writer_executes_with_snapshot_metadata_and_local_delivery(self):
        from tests.test_vm_adapter import _init_test_git_repos, _write_writer_config
        from workro.lane_contract import Attempt
        from workro.vm_adapter import VMWriterAdapter

        bare, base, base_sha = _init_test_git_repos(self.root)
        cfg = _write_adapter_config(self.root, provider_cmd=self.provider)
        _write_writer_config(cfg)
        writer = VMWriterAdapter(lease_adapter=VMLeaseAdapter(
            config_dir=cfg, env=self.env, env_allowlist=KEYLESS_ENV_ALLOWLIST))
        (self.root / "result").write_text("m_synthetic\nimage_id=snapshot_1")
        tar = _make_tarball(self.root / "repo.tar")
        result = writer.execute(
            Attempt("instabox-vm", "synthetic", 1, base_sha, 200.0, 100.0, "attempt"),
            task={"task_text": "Edit greeting"}, branch_out="workro/synthetic", base_repo=base,
            push_url=str(bare), now_fn=lambda: 110.0,
            extra_run_args=["--tarball", str(tar), "--suite-cmd", "true"],
            patch_text=("diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n"
                        "@@ -1,2 +1,2 @@\n def greet():\n-    return 'hi'\n+    return 'hello'\n"),
        )
        self.assertEqual(result.status, "succeeded", result)
        self.assertTrue(result.released)

    def test_local_denial_precedes_discovery(self):
        for key, text in (("WORKRO_REPO_POLICY", '{"example/repo":{"local_only":true}}'),
                          ("WORKRO_CLOUD_LANE_FILE", "| other/repo |")):
            path = Path(self.env[key])
            original = path.read_text()
            path.write_text(text)
            self.assertEqual(_run_shim_cli(["acquire"], self.env)[0], 2)
            self.assertFalse((self.root / "calls").exists())
            path.write_text(original)

    def test_unverified_free_contract_and_invalid_writer_arguments(self):
        for option, value in (("--task-id", "bad/name"), ("--max-turns", "0"), ("--max-turns", "61")):
            for args in (["acquire"], ["run", "h", "--timeout", "5", "--tarball", "x", "--suite-cmd", "true"]):
                self.assertEqual(_run_shim_cli(args + [option, value], self.env)[0], 2)
        self.assertFalse((self.root / "calls").exists())
        for field, value in (("tier", "other"), ("max_runtime", None), ("repo_allowed", False),
                             ("accept", 1), ("max_concurrent", True), ("route_order_ok", False)):
            (self.root / "caps").write_text(json.dumps({**self.caps, field: value}))
            self.assertEqual(_run_shim_cli(["acquire"], self.env)[0], 2)
        (self.root / "caps").write_text(json.dumps(self.caps))
        self.assertEqual(_run_shim_cli(["acquire", "--max-runtime-s", "7201"], self.env)[0], 2)
        (self.root / "console/shared.json").unlink()
        self.assertEqual(_run_shim_cli(["acquire"], self.env)[0], 2)
        self.assertNotIn('"create"', (self.root / "calls").read_text())

    def test_ambiguous_plain_id_requires_manual_reconcile(self):
        (self.root / "result").write_text("m_one\nm_two")
        self.assertEqual(_run_shim_cli(["acquire", "--max-runtime-s", "7200"], self.env)[0], 5)
        self.assertEqual(json.loads((self.root / "reserved").read_text())[-1], 7200)
        self.assertEqual(_run_shim_cli(["reconcile"], self.env)[1]["reason"], "manual_reconcile_required")
        self.assertNotIn('"list"', (self.root / "calls").read_text())
        (self.root / "inventory").write_text("m_one\tlabel\town\nm_two\tlabel\tforeign")
        rc, doc, _ = _run_shim_cli(["reconcile", "--inspect"], self.env)
        self.assertEqual((rc, doc), (2, {"status": "denied", "reason": "manual_reconcile_required", "own_count": 1}))
        (self.root / "inventory").write_text("m_one\tlabel\tunknown")
        self.assertEqual(_run_shim_cli(["reconcile", "--inspect"], self.env)[0], 5)
        self.assertEqual(_run_shim_cli(["acquire"], self.env)[1]["reason"], "slot_retained")
        self.assertNotIn('"delete"', (self.root / "calls").read_text())


class KeylessEntryTests(unittest.TestCase):
    def test_no_ssh_dir_or_owner_key_access(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            provider, _, p_state = _write_fake_provider(root, _default_provider_cfg())
            cfg_dir = _write_adapter_config(root, provider_cmd=provider)
            vm_state = root / "vm-state"
            tmp_dir = root / "tmp"
            tmp_dir.mkdir()
            tarball = _make_tarball(root / "repo.tar")

            fake_home = root / "empty-home"
            fake_home.mkdir(mode=0o700)
            decoy_ssh = fake_home / ".ssh"
            decoy_ssh.mkdir(mode=0o700)
            (decoy_ssh / "id_ed25519").write_text("decoy", encoding="utf-8")
            decoy_config = fake_home / ".config"
            decoy_config.mkdir(mode=0o700)
            decoy_ssh.chmod(0o000)
            decoy_config.chmod(0o000)

            trap_bin = root / "trap-bin"
            trap_bin.mkdir()
            trap_hit = root / "ssh-trap.hit"
            for tool in ("ssh", "scp", "ssh-agent", "ssh-add"):
                t = trap_bin / tool
                t.write_text(f"#!/bin/sh\necho {tool} >> {str(trap_hit)!r}\nexit 99\n", encoding="utf-8")
                t.chmod(0o755)

            poisoned_env = {
                "PATH": f"{trap_bin}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
                "WORKRO_CONFIG_DIR": str(cfg_dir),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
                "TMPDIR": str(tmp_dir),
                "LANG": "C",
                "LC_ALL": "C",
                "HOME": str(fake_home),
                "SSH_AUTH_SOCK": str(root / "fake-agent.sock"),
                "SSH_AGENT_PID": "99999",
            }
            try:
                adapter = VMLeaseAdapter(env=poisoned_env, timeout=30.0, env_allowlist=KEYLESS_ENV_ALLOWLIST)
                lease = adapter.acquire()
                self.assertEqual(lease.status, "leased")
                res = adapter.run(lease, ["--tarball", str(tarball), "--suite-cmd", "echo ok"], suite_timeout=30)
                self.assertEqual(res.status, "exited")
                self.assertEqual(res.exit_code, 0)
                self.assertEqual(adapter.release(lease).status, "released")

                direct_env = dict(poisoned_env, PROVIDER_CMD=str(provider))
                rc, doc, _ = _run_shim_cli(["acquire"], env=direct_env)
                self.assertEqual(rc, 0)
                rc_rel, doc_rel, _ = _run_shim_cli(["release", doc["handle"]], env=direct_env)
                self.assertEqual(rc_rel, 0)
                self.assertEqual(doc_rel["status"], "released")

                self.assertFalse(trap_hit.exists(), "ssh/scp/ssh-agent/ssh-add must never be invoked")
                calls = _read_provider_calls(p_state)
                self.assertTrue(calls)
                for call in calls:
                    self.assertIn("HOME", call["env_keys"])
                    for forbidden in ("SSH_AUTH_SOCK", "SSH_AGENT_PID", "WORKRO_VM_SSH_KEY", "VM_SSH_KEY"):
                        self.assertNotIn(forbidden, call["env_keys"])
            finally:
                decoy_ssh.chmod(0o700)
                decoy_config.chmod(0o700)

            tree = ast.parse(SHIM_PATH.read_text(encoding="utf-8"))
            doc_nodes = {
                node.body[0].value
                for node in ast.walk(tree)
                if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)
            }
            code_tokens = [
                node.value if isinstance(node, ast.Constant) else (node.id if isinstance(node, ast.Name) else node.attr)
                for node in ast.walk(tree)
                if (isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in doc_nodes)
                or isinstance(node, (ast.Name, ast.Attribute))
            ]
            joined = "\n".join(code_tokens)
            for forbidden_tok in ("id_rsa", "id_ed25519", "id_ecdsa", "ssh-agent", "ssh-add", "expanduser"):
                self.assertNotIn(forbidden_tok, joined)
            self.assertNotIn("Path.home", SHIM_PATH.read_text(encoding="utf-8"))

    def test_legacy_ssh_key_env_rejected_fail_closed(self):
        for var_name in ("WORKRO_VM_SSH_KEY", "VM_SSH_KEY"):
            with self.subTest(var=var_name), config_test_dir() as tmp:
                root = Path(tmp)
                provider, _, p_state = _write_fake_provider(root, _default_provider_cfg())
                cfg_dir = _write_adapter_config(root, provider_cmd=provider)
                tarball = _make_tarball(root / "repo.tar")
                base_env = {
                    "PATH": os.environ.get("PATH", os.defpath),
                    "WORKRO_CONFIG_DIR": str(cfg_dir),
                    "PROVIDER_CMD": str(provider),
                    **_repo_env(root),
                    "VM_STATE": str(root / "state"),
                    var_name: str(root / "owner-key"),
                }
                adapter = VMLeaseAdapter(env=base_env, env_allowlist=KEYLESS_ENV_ALLOWLIST)
                self.assertEqual(adapter.acquire(), LeaseResult("denied", reason="legacy_ssh_key_forbidden"))
                self.assertEqual(
                    adapter.run(LeaseResult("leased", handle="h-1"), ["--tarball", str(tarball), "--suite-cmd", "true"], suite_timeout=30),
                    RunResult(status="error", error="legacy_ssh_key_forbidden"),
                )
                for verb_argv in (
                    ["acquire"],
                    ["run", "h-1", "--tarball", str(tarball), "--suite-cmd", "true", "--timeout", "30"],
                    ["release", "h-1"],
                    ["reconcile"],
                ):
                    rc, doc, _ = _run_shim_cli(verb_argv, env=base_env)
                    self.assertEqual(rc, 2)
                    self.assertEqual(doc, {"status": "denied", "reason": "legacy_ssh_key_forbidden"})
                self.assertEqual(_read_provider_calls(p_state), [])

    def test_fail_closed_caps_probe_mode_b_egress_test_api_and_strict_manual(self):
        # Missing/false fields + accept:false without issue_ssh_cert -> provider_contract_unverified (Finding 8).
        bad_caps_cases = [
            ("missing_max_runtime", {"egress_enforced": True, "repo_allowed": True, "correlation_key": True, "accept": True}, "provider_contract_unverified"),
            ("false_max_runtime", {"max_runtime": False, "egress_enforced": True, "repo_allowed": True, "correlation_key": True, "accept": True}, "provider_contract_unverified"),
            ("missing_egress", {"max_runtime": True, "repo_allowed": True, "correlation_key": True, "accept": True}, "provider_contract_unverified"),
            ("false_egress", {"max_runtime": True, "egress_enforced": False, "repo_allowed": True, "correlation_key": True, "accept": True}, "provider_contract_unverified"),
            ("missing_repo_allowed", {"max_runtime": True, "egress_enforced": True, "correlation_key": True, "accept": True}, "provider_contract_unverified"),
            ("false_repo_allowed", {"max_runtime": True, "egress_enforced": True, "repo_allowed": False, "correlation_key": True, "accept": True}, "egress_denied"),
            ("missing_corr_and_manual", {"max_runtime": True, "egress_enforced": True, "repo_allowed": True, "accept": True}, "provider_contract_unverified"),
            ("accept_false_no_cert", {"max_runtime": True, "egress_enforced": True, "repo_allowed": True, "correlation_key": True, "accept": False}, "provider_contract_unverified"),
            ("accept_false_cert_false", {"max_runtime": True, "egress_enforced": True, "repo_allowed": True, "correlation_key": True, "accept": False, "issue_ssh_cert": False}, "provider_contract_unverified"),
            ("mode_b_with_cert", {"max_runtime": True, "egress_enforced": True, "repo_allowed": True, "correlation_key": True, "accept": False, "issue_ssh_cert": True}, "mode_b_not_implemented"),
        ]
        for label, caps, expected_reason in bad_caps_cases:
            with self.subTest(caps_case=label), config_test_dir() as tmp:
                root = Path(tmp)
                cfg = _default_provider_cfg()
                cfg["caps"] = caps
                provider, _, p_state = _write_fake_provider(root, cfg)
                env = {
                    "PATH": os.environ.get("PATH", os.defpath),
                    "PROVIDER_CMD": str(provider),
                    **_repo_env(root),
                    "VM_STATE": str(root / "state"),
                }
                rc, doc, _ = _run_shim_cli(["acquire"], env=env)
                self.assertEqual(rc, 2)
                self.assertEqual(doc, {"status": "denied", "reason": expected_reason})
                actions = [c["argv"][1] for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2]
                # Finding 6: caps MUST gate BEFORE any accounts, slots, or create call!
                self.assertNotIn("accounts", actions)
                self.assertNotIn("slots", actions)
                self.assertNotIn("create", actions)

        # Operator egress denial on unlisted repo (Finding 6): zero accounts, slots & create calls.
        with config_test_dir() as tmp:
            root = Path(tmp)
            provider, _, p_state = _write_fake_provider(root, _default_provider_cfg())
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                "PROVIDER_REPO": "private/local-only-repo",
                "VM_STATE": str(root / "state"),
            }
            rc, doc, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc, 2)
            self.assertEqual(doc, {"status": "denied", "reason": "egress_denied"})
            actions = [c["argv"][1] for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2]
            self.assertNotIn("accounts", actions)
            self.assertNotIn("slots", actions)
            self.assertNotIn("create", actions)

        # VM_TEST_API gating (Finding 6): refused without WORKRO_VM_TEST_MODE=1 or with non-loopback URL.
        with config_test_dir() as tmp:
            root = Path(tmp)
            provider, _, p_state = _write_fake_provider(root, _default_provider_cfg())
            base = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(root / "state"),
            }
            for label, extra in (
                ("without_test_mode", {"VM_TEST_API": "http://127.0.0.1:8080"}),
                ("non_loopback_with_mode", {"WORKRO_VM_TEST_MODE": "1", "VM_TEST_API": "https://example.invalid:443"}),
            ):
                with self.subTest(test_api=label):
                    rc, doc, _ = _run_shim_cli(["acquire"], env={**base, **extra})
                    self.assertEqual(rc, 2)
                    self.assertEqual(doc, {"status": "denied", "reason": "invalid_test_api"})
            self.assertEqual(_read_provider_calls(p_state), [])

            # Valid loopback WITH WORKRO_VM_TEST_MODE=1 succeeds and forwards VM_TEST_API.
            rc_ok, doc_ok, _ = _run_shim_cli(
                ["acquire"],
                env={**base, "WORKRO_VM_TEST_MODE": "1", "VM_TEST_API": "http://127.0.0.1:18080"},
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(_read_provider_calls(p_state)[-1]["VM_TEST_API"], "http://127.0.0.1:18080")
            _run_shim_cli(["release", doc_ok["handle"]], env={**base, "WORKRO_VM_TEST_MODE": "1", "VM_TEST_API": "http://127.0.0.1:18080"})

        # Strict-manual mode (correlation_key: false, strict_manual_reconcile: true) MUST NOT pass --correlation-key (Finding 6).
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["caps"]["correlation_key"] = False
            cfg["caps"]["strict_manual_reconcile"] = True
            provider, _, p_state = _write_fake_provider(root, cfg)
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(root / "state"),
            }
            rc, doc, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc, 0)
            create_call = [c for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "create"][0]
            self.assertNotIn("--correlation-key", create_call["argv"])
            # Mark retained and verify reconcile demands manual reconciliation.
            _db_exec(root / "state", "UPDATE slot SET state = 'retained' WHERE id = 1")
            calls_before = len(_read_provider_calls(p_state))
            rc_m, doc_m, _ = _run_shim_cli(["reconcile"], env=env)
            self.assertEqual(rc_m, 2)
            self.assertEqual(doc_m, {"status": "denied", "reason": "manual_reconcile_required"})
            self.assertEqual(len(_read_provider_calls(p_state)), calls_before)

    def test_fio02_ancestor_symlinks_fifo_tarball_and_fd_staging(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            provider, _, p_state = _write_fake_provider(root, _default_provider_cfg())
            real_parent = root / "real-parent"
            real_parent.mkdir()
            alias_parent = root / "alias-parent"
            alias_parent.symlink_to(real_parent)
            base_env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(alias_parent / "state"),
            }
            # 1. Ancestor symlink in VM_STATE rejected fail-closed with 0 provider calls (Finding 3).
            rc_a, doc_a, _ = _run_shim_cli(["acquire"], env=base_env)
            self.assertEqual(rc_a, 2)
            self.assertEqual(doc_a, {"status": "denied", "reason": "invalid_vm_state"})

            # 2. Symlinked state.sqlite3 rejected fail-closed with 0 provider calls.
            sym_state = root / "sym-db-state"
            sess = sym_state / "vm-sessions"
            sess.mkdir(parents=True, mode=0o700)
            # parents=True creates VM_STATE with the process umask (often 0775). The shim
            # refuses a group-writable state directory before it can see the symlink db.
            os.chmod(sym_state, 0o700)
            os.chmod(sess, 0o700)
            decoy_db = root / "outside.sqlite3"
            decoy_db.write_bytes(b"")
            (sess / "state.sqlite3").symlink_to(decoy_db)
            rc_db, doc_db, _ = _run_shim_cli(["acquire"], env={**base_env, "VM_STATE": str(sym_state)})
            self.assertEqual(rc_db, 3)
            self.assertEqual(doc_db, {"status": "cooling_down", "reason": "corrupt_state_db"})
            self.assertEqual(_read_provider_calls(p_state), [])

            # 3. Real VM_STATE: acquire succeeds; verify staged tarball path + FIFO rejection + ancestor symlink tarball + symlink run_tmp!
            real_state = root / "real-state"
            env = {**base_env, "VM_STATE": str(real_state)}
            rc_ok, acq, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_ok, 0)
            handle = acq["handle"]

            # FIFO tarball rejected immediately without hanging (Finding 5).
            fifo_path = root / "pipe.tar"
            os.mkfifo(fifo_path)
            calls_before = len(_read_provider_calls(p_state))
            rc_fifo, doc_fifo, _ = _run_shim_cli(
                ["run", handle, "--tarball", str(fifo_path), "--suite-cmd", "true", "--timeout=30"],
                env=env,
                timeout=5.0,
            )
            self.assertEqual(rc_fifo, 2)
            self.assertEqual(doc_fifo, {"status": "error", "error": "invalid_tarball"})

            # Ancestor symlink in --tarball rejected fail-closed (Finding 3).
            real_tar = _make_tarball(real_parent / "good.tar", {"x.txt": b"staged-ok\n"})
            rc_tsym, doc_tsym, _ = _run_shim_cli(
                ["run", handle, "--tarball", str(alias_parent / "good.tar"), "--suite-cmd", "true", "--timeout=30"],
                env=env,
            )
            self.assertEqual(rc_tsym, 2)
            self.assertEqual(doc_tsym, {"status": "error", "error": "invalid_tarball"})
            self.assertEqual(len(_read_provider_calls(p_state)), calls_before)

            # Valid tarball is staged from its validated fd into vm-sessions/stage/, NOT passed directly (Finding 3),
            # and --timeout=30 equals-form works (Finding 8).
            rc_run, doc_run, _ = _run_shim_cli(
                ["run", handle, "--tarball", str(real_tar), "--suite-cmd", "true", "--timeout=30"],
                env=env,
            )
            self.assertEqual(rc_run, 0)
            self.assertEqual(doc_run["status"], "exited")
            push_obs = json.loads((p_state / "push_observed.json").read_text(encoding="utf-8"))
            pushed_path = Path(push_obs["pushed_path"])
            self.assertFalse(os.path.isabs(push_obs["pushed_argv"]), "push must receive relative filename under pinned stage dir")
            self.assertEqual(Path(push_obs["pushed_cwd"]).resolve(), (real_state / "vm-sessions" / "stage").resolve())
            self.assertEqual(pushed_path.parent, (real_state / "vm-sessions" / "stage").resolve())
            self.assertNotEqual(pushed_path, real_tar)
            self.assertEqual(bytes.fromhex(push_obs["pushed_bytes"]), real_tar.read_bytes())
            # Staged file is cleaned up after push.
            self.assertFalse(pushed_path.exists())

            # Symlinked run_tmp inside vm-sessions is rejected fail-closed by release with 0 delete calls (Finding 3).
            outside_dir = root / "outside-victim"
            outside_dir.mkdir()
            (outside_dir / "keep.txt").write_text("safe", encoding="utf-8")
            (real_state / "vm-sessions" / "run_tmp").symlink_to(outside_dir)
            calls_before_rel = len(_read_provider_calls(p_state))
            rc_rt, doc_rt, _ = _run_shim_cli(["release", handle], env=env)
            self.assertEqual(rc_rt, 5)
            self.assertEqual(doc_rt["reason"], "state_path_tampered")
            self.assertTrue((outside_dir / "keep.txt").exists())
            self.assertEqual(len(_read_provider_calls(p_state)), calls_before_rel)

    def test_ambiguous_create_errors_retain_slot_and_persist_cooldown_on_any_rc(self):
        cases = [
            # Finding 2: bare rc 4, malformed rc 4, rc 4 without no_create, rc 3 without no_create, rc 2 with 429!
            ("bare_rc4", {"rc": 4}, 5, True, False),
            ("malformed_rc4", {"rc": 4, "raw": "{bad"}, 5, True, False),
            ("rc4_422_without_no_create", {"rc": 4, "doc": {"http_status": 422}}, 5, True, False),
            ("rc3_429_without_no_create", {"rc": 3, "doc": {"http_status": 429}}, 4, True, True),
            ("rc2_with_429_still_persists_cooldown", {"rc": 2, "doc": {"http_status": 429, "egress_denied": True}}, 4, True, True),
            ("rc2_bare_without_explicit_flag", {"rc": 2}, 5, True, False),
            # Explicit authoritative no_create / egress_denied DO clear slot.
            ("rc3_429_explicit_no_create", {"rc": 3, "doc": {"http_status": 429, "no_create": True, "retry_after": 360}}, 3, False, True),
            ("rc4_422_explicit_no_create", {"rc": 4, "doc": {"http_status": 422, "no_create": True}}, 4, False, False),
            ("rc2_explicit_egress_denied", {"rc": 2, "doc": {"egress_denied": True}}, 2, False, False),
        ]
        for label, create_cfg, expected_rc, expect_retained, expect_cooldown in cases:
            with self.subTest(case=label), config_test_dir() as tmp:
                root = Path(tmp)
                cfg = _default_provider_cfg()
                cfg["create"] = create_cfg
                provider, _, _ = _write_fake_provider(root, cfg)
                vm_state = root / "state"
                env = {
                    "PATH": os.environ.get("PATH", os.defpath),
                    "PROVIDER_CMD": str(provider),
                    **_repo_env(root),
                    "VM_STATE": str(vm_state),
                }
                rc, _, _ = _run_shim_cli(["acquire"], env=env)
                self.assertEqual(rc, expected_rc)
                slots = _db_query(vm_state, "SELECT * FROM slot")
                cooldowns = _db_query(vm_state, "SELECT * FROM cooldown")
                if expect_retained:
                    self.assertEqual(len(slots), 1)
                    self.assertEqual(slots[0]["state"], "retained")
                else:
                    self.assertEqual(slots, [])
                if expect_cooldown:
                    self.assertEqual(len(cooldowns), 1)
                    self.assertEqual(cooldowns[0]["http_status"], 429)
                else:
                    self.assertEqual(cooldowns, [])

    def test_shim_sigkill_in_flight_live_reconcile_refusal_and_authoritative_list(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            ready = root / "create.ready"
            cfg = _default_provider_cfg()
            cfg["create"] = {"rc": 0, "doc": {"vm_id": "vm-killed"}, "ready_file": str(ready), "delay_s": 10.0}
            provider, cfg_path, p_state = _write_fake_provider(root, cfg)
            vm_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }

            # Start acquire in a child process and wait until provider create is in flight.
            shim_proc = subprocess.Popen(
                [str(SHIM_PATH), "acquire"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                _wait_for_file(ready)
                prov_pid = int(ready.read_text(encoding="utf-8").strip())

                # 1. While shim is ALIVE with create in flight, reconcile MUST refuse (Finding 1)!
                calls_before = len(_read_provider_calls(p_state))
                rc_live, doc_live, _ = _run_shim_cli(["reconcile"], env=env)
                self.assertEqual(rc_live, 2)
                self.assertEqual(doc_live, {"status": "denied", "reason": "create_in_flight"})
                self.assertEqual(len(_read_provider_calls(p_state)), calls_before)

                # 2. Now SIGKILL the SHIM process itself while create is in flight!
                shim_proc.kill()
                shim_proc.wait(timeout=5)
                try:
                    os.kill(prov_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            finally:
                if shim_proc.poll() is None:
                    shim_proc.kill()
                    shim_proc.wait(timeout=5)
                if shim_proc.stdout is not None:
                    shim_proc.stdout.close()
                if shim_proc.stderr is not None:
                    shim_proc.stderr.close()

            # Verify SQLite durably recorded state='creating' + correlation_id + owner_pid=shim_proc.pid.
            rows = _db_query(vm_state, "SELECT * FROM slot")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["state"], "creating")
            self.assertEqual(rows[0]["owner_pid"], shim_proc.pid)
            corr_id = rows[0]["correlation_id"]
            self.assertRegex(corr_id, r"^workro-[0-9a-f]{32}$")

            # Next acquire is blocked by retained/creating reservation (0 creates).
            creates_before = len([c for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "create"])
            rc_blk, doc_blk, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_blk, 2)
            self.assertEqual(doc_blk, {"status": "denied", "reason": "slot_retained"})
            self.assertEqual(len([c for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "create"]), creates_before)

            # 3. Non-authoritative list or missing correlation_id/ownership MUST fail closed and keep slot (Finding 1).
            for label, bad_list in (
                ("not_authoritative", {"authoritative": False, "machines": []}),
                ("missing_authoritative", {"machines": []}),
                ("missing_correlation_id", {"authoritative": True, "machines": [{"vm_id": "vm-x", "ownership": "own"}]}),
                ("missing_ownership", {"authoritative": True, "machines": [{"vm_id": "vm-x", "correlation_id": corr_id}]}),
            ):
                with self.subTest(bad_list=label):
                    cfg["list"] = {"rc": 0, "doc": bad_list}
                    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
                    rc_b, doc_b, _ = _run_shim_cli(["reconcile"], env=env)
                    self.assertEqual(rc_b, 5)
                    self.assertEqual(doc_b["reason"], "reconcile_list_malformed")
                    self.assertEqual(len(_db_query(vm_state, "SELECT * FROM slot")), 1)

            # 4. Empty authoritative list before TTL elapsed on vm_id=NULL keeps slot retained (Finding 1).
            cfg["list"] = {"rc": 0, "doc": {"authoritative": True, "machines": []}}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            rc_ttl, doc_ttl, _ = _run_shim_cli(["reconcile"], env=env)
            self.assertEqual(rc_ttl, 5)
            self.assertEqual(doc_ttl["reason"], "create_ttl_not_elapsed")
            self.assertEqual(len(_db_query(vm_state, "SELECT * FROM slot")), 1)

            # 5. Authoritative list with matching own VM deletes own VM (ignores foreign), clears slot on rc 0.
            cfg["list"] = {
                "rc": 0,
                "doc": {
                    "authoritative": True,
                    "machines": [
                        {"vm_id": "vm-foreign-9", "correlation_id": corr_id, "ownership": "foreign"},
                        {"vm_id": "vm-orphan-7", "correlation_id": corr_id, "ownership": "own"},
                    ],
                },
            }
            Path(env["WORKRO_REPO_POLICY"]).write_text('{"example/repo":{"local_only":true}}')
            cfg["delete"] = {"rc": 0}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            rc_ok, doc_ok, _ = _run_shim_cli(["reconcile"], env=env)
            self.assertEqual(rc_ok, 0)
            self.assertEqual(doc_ok, {"status": "reconciled", "deleted": 1})
            self.assertEqual(_db_query(vm_state, "SELECT * FROM slot"), [])
            del_calls = [c["argv"] for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "delete"]
            self.assertEqual(del_calls, [["fakeprov", "delete", "vm-orphan-7", "acct-1"]])

    def test_fake_provider_publishes_pid_markers_atomically(self):
        import runpy
        from unittest.mock import patch

        for action, marker_name in (
            ("create", "create_pids.json"),
            ("exec-json", "exec_pids.json"),
            ("delete", "delete_pids.json"),
        ):
            with self.subTest(action=action), config_test_dir() as tmp:
                root = Path(os.path.realpath(tmp))
                cfg = {action.replace("-", "_"): {"spawn_grandchild_and_hang": True}}
                provider, _, state = _write_fake_provider(root, cfg)
                marker = state / marker_name

                def write_in_halves(path, data, encoding):
                    midpoint = len(data) // 2
                    with path.open("w", encoding=encoding) as stream:
                        stream.write(data[:midpoint])
                        stream.flush()
                        visible = marker.read_text(encoding=encoding) if marker.exists() else None
                        self.assertIn(visible, (None, data))
                        stream.write(data[midpoint:])
                    return len(data)

                with patch.dict(os.environ, clear=True), \
                        patch.object(sys, "argv", [str(provider), "fakeprov", action]), \
                        patch.object(os, "getpid", return_value=101), \
                        patch.object(subprocess, "Popen") as spawn, \
                        patch.object(time, "sleep"), \
                        patch.object(Path, "write_text", autospec=True, side_effect=write_in_halves) as write, \
                        self.assertRaises(SystemExit) as exit_status:
                    spawn.return_value.pid = 202
                    runpy.run_path(str(provider))
                self.assertEqual(exit_status.exception.code, 0)
                write.assert_called_once()
                self.assertEqual(json.loads(marker.read_text(encoding="utf-8")),
                                 {"provider_pid": 101, "grandchild_pid": 202})

    def test_provider_group_kill_and_adapter_nested_cancellation(self):
        # Surviving-revert #1 + Finding 5: BOTH shim timeout AND adapter outer timeout kill provider + grandchild!
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["create"] = {"rc": 0, "spawn_grandchild_and_hang": True}
            provider, cfg_path, p_state = _write_fake_provider(root, cfg)
            vm_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }

            # 1. Shim-level provider timeout kills BOTH provider AND its background grandchild!
            rc_to, doc_to, _ = _run_shim_cli(["acquire", "--acquire-timeout", "8"], env=env, timeout=30.0)
            self.assertEqual(rc_to, 5)
            self.assertTrue(doc_to["ambiguous"])
            pids = json.loads((p_state / "create_pids.json").read_text(encoding="utf-8"))
            # Give kernel a brief moment to reap the killed grandchild.
            deadline = time.monotonic() + 2.0
            while (_pid_alive(pids["provider_pid"]) or _pid_alive(pids["grandchild_pid"])) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(_pid_alive(pids["provider_pid"]), "provider process must be killed")
            self.assertFalse(_pid_alive(pids["grandchild_pid"]), "provider grandchild must be killed via os.killpg")

            # Clear retained slot for test 2.
            _db_exec(vm_state, "DELETE FROM slot")

            # 2. Adapter outer timeout on run cancels shim AND nested provider group + grandchild!
            cfg["create"] = {"rc": 0, "doc": {"vm_id": "vm-nested"}}
            cfg["exec_json"] = {"rc": 0, "spawn_grandchild_and_hang": True}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            cfg_dir = _write_adapter_config(root, provider_cmd=provider)
            tarball = _make_tarball(root / "repo.tar")
            adapter = VMLeaseAdapter(
                env={**env, "WORKRO_CONFIG_DIR": str(cfg_dir)},
                timeout=30.0,
                env_allowlist=KEYLESS_ENV_ALLOWLIST,
            )
            lease = adapter.acquire()
            self.assertEqual(lease.status, "leased")

            # Short outer deadline (1s + 0.0 overhead) triggers adapter outer timeout while provider exec hangs.
            res = adapter.run(
                lease,
                ["--tarball", str(tarball), "--suite-cmd", "sleep 60"],
                suite_timeout=1,
                run_overhead_s=0.0,
            )
            self.assertEqual(res.status, "error")
            self.assertTrue(res.timed_out)
            self.assertEqual(res.error, "outer_timeout")
            epids = json.loads((p_state / "exec_pids.json").read_text(encoding="utf-8"))
            deadline = time.monotonic() + 2.0
            while (_pid_alive(epids["provider_pid"]) or _pid_alive(epids["grandchild_pid"])) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(_pid_alive(epids["provider_pid"]), "nested provider must die on adapter outer timeout")
            self.assertFalse(_pid_alive(epids["grandchild_pid"]), "nested provider grandchild must die on adapter outer timeout")

    def test_release_ignores_sigterm_and_sigint_and_prevents_duplicate_delete(self):
        # Surviving-revert #2 + Finding 4 & 8: release ignores SIGTERM/SIGINT and serializes concurrent deletes!
        with config_test_dir() as tmp:
            root = Path(tmp)
            ready = root / "delete.ready"
            finish = root / "delete.finish"
            cfg = _default_provider_cfg()
            cfg["delete"] = {"rc": 0, "ready_file": str(ready), "finish_file": str(finish)}
            provider, _, p_state = _write_fake_provider(root, cfg)
            vm_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }
            rc, acq, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc, 0)
            handle = acq["handle"]

            # Launch release #1, wait until provider delete is in flight, then send SIGTERM+SIGINT AND race release #2!
            rel1 = subprocess.Popen(
                [str(SHIM_PATH), "release", handle],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                _wait_for_file(ready)
                rel1.send_signal(signal.SIGTERM)
                rel1.send_signal(signal.SIGINT)

                # Release #2 must see the claim held by release #1.
                rc2, doc2, _ = _run_shim_cli(["release", handle], env=env, timeout=10)
            finally:
                finish.touch()
                out1, _ = rel1.communicate(timeout=10)

            self.assertEqual(rc2, 5)
            self.assertEqual(doc2["reason"], "teardown_already_claimed")
            self.assertEqual(rel1.returncode, 0, "release must ignore SIGTERM/SIGINT and finish cleanly")
            self.assertEqual(json.loads(out1.strip()), {"status": "released", "handle": handle})
            self.assertEqual(_db_query(vm_state, "SELECT * FROM slot"), [])
            del_calls = [c for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "delete"]
            self.assertEqual(len(del_calls), 1, "exactly one delete must be dispatched across concurrent releases")

    def test_cross_process_cooldown_races_conflicting_rc0_429_and_rechecks(self):
        # Finding 4 & 8:
        # 1. Cooldown triggered during acquire probe blocks create (post-probe recheck).
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["slots_trigger_cooldown"] = True
            provider, _, p_state = _write_fake_provider(root, cfg)
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(root / "state"),
            }
            rc, doc, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc, 3)
            self.assertEqual(doc["status"], "cooling_down")
            self.assertEqual([c for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "create"], [])

        # 2. Cooldown triggered between push and exec-json blocks exec-json (post-push recheck).
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["push"] = {"rc": 0, "trigger_cooldown_after_push": True}
            provider, _, p_state = _write_fake_provider(root, cfg)
            tarball = _make_tarball(root / "repo.tar")
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(root / "state"),
            }
            _, acq, _ = _run_shim_cli(["acquire"], env=env)
            rc_r, doc_r, _ = _run_shim_cli(["run", acq["handle"], "--tarball", str(tarball), "--suite-cmd", "true", "--timeout", "30"], env=env)
            self.assertEqual(rc_r, 3)
            self.assertEqual(doc_r["error"], "cooldown_active")
            self.assertEqual([c for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "exec-json"], [])

        # 3. Conflicting rc 0 with status='exited' AND top-level http_status=429 STILL persists cooldown + quiet_stop (Finding 8).
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["exec_json"] = {"rc": 0, "doc": {"status": "exited", "exit_code": 0, "http_status": 429}}
            provider, _, p_state = _write_fake_provider(root, cfg)
            vm_state = root / "state"
            tarball = _make_tarball(root / "repo.tar")
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }
            _, acq, _ = _run_shim_cli(["acquire"], env=env)
            handle = acq["handle"]
            rc_c, doc_c, _ = _run_shim_cli(["run", handle, "--tarball", str(tarball), "--suite-cmd", "true", "--timeout", "30"], env=env)
            self.assertEqual(rc_c, 3)
            self.assertEqual(doc_c["error"], "provider_cooldown_triggered")
            self.assertEqual(_db_query(vm_state, "SELECT http_status FROM cooldown")[0]["http_status"], 429)
            self.assertEqual(_db_query(vm_state, "SELECT quiet_stop FROM slot")[0]["quiet_stop"], 1)

            # Separate release sends 0 delete calls; even after cooldown expires, quiet_stop STILL skips delete!
            calls_before = len(_read_provider_calls(p_state))
            rc_rel, doc_rel, _ = _run_shim_cli(["release", handle], env=env)
            self.assertEqual(rc_rel, 4)
            self.assertTrue(doc_rel["ambiguous"])
            self.assertEqual(doc_rel["reason"], "cooldown_active")
            self.assertEqual(len(_read_provider_calls(p_state)), calls_before)

            _db_exec(vm_state, "UPDATE cooldown SET backoff_until_epoch = 1 WHERE id = 1")
            rc_qrun, doc_qrun, _ = _run_shim_cli(["run", handle, "--tarball", str(tarball), "--suite-cmd", "true", "--timeout", "30"], env=env)
            self.assertEqual(rc_qrun, 3)
            self.assertEqual(doc_qrun["error"], "quiet_stop_active")
            rc_qrel, doc_qrel, _ = _run_shim_cli(["release", handle], env=env)
            self.assertEqual(rc_qrel, 4)
            self.assertEqual(doc_qrel["reason"], "quiet_stop_active")
            self.assertEqual(len(_read_provider_calls(p_state)), calls_before)

    def test_stable_local_refusal_codes_signal_wrapper_and_1mib_envelope(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            provider, cfg_path, _ = _write_fake_provider(root, cfg)
            vm_state = root / "state"
            tarball = _make_tarball(root / "repo.tar", {"marker.txt": b"hi\n"})
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }
            _, acq, _ = _run_shim_cli(["acquire"], env=env)
            handle = acq["handle"]

            # 1. Arbitrary provider error string + stdout/stderr on rc 0 status='error' MUST NOT leak (Finding 7).
            cfg["exec_json"] = {
                "rc": 0,
                "doc": {
                    "status": "error",
                    "error": "backend bare-host-secret.corp token=opaque_secret_abc",
                    "stdout": "secret-provider-stdout",
                    "stderr": "secret-provider-stderr",
                },
            }
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            rc_e, doc_e, _ = _run_shim_cli(["run", handle, "--tarball", str(tarball), "--suite-cmd", "true", "--timeout", "30"], env=env)
            self.assertEqual(rc_e, 4)
            self.assertEqual(doc_e["error"], "exec_provider_error")
            serialized = json.dumps(doc_e)
            for secret in ("bare-host-secret.corp", "opaque_secret_abc", "secret-provider-stdout", "secret-provider-stderr"):
                self.assertNotIn(secret, serialized)

            # 2. Remote wrapper preserves signal termination (Finding 8) AND extracts via tarfile data filter + env -i.
            cfg["exec_json"] = {"run_wrapper_locally": True}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            rc_env, doc_env, _ = _run_shim_cli(
                ["run", handle, "--tarball", str(tarball), "--suite-cmd",
                 'test -z "${VM_STATE-}${PROVIDER_REPO-}${PROVIDER_CMD-}${SSH_AUTH_SOCK-}" && test -d "$HOME"',
                 "--timeout", "30"], env=env,
            )
            self.assertEqual((rc_env, doc_env["status"], doc_env["exit_code"]), (0, "exited", 0))
            vm_task = _make_tarball(root / "verify.tar", {"task.json": json.dumps({
                "url": "file:///fixture", "sha": "a" * 40, "commands": ["true"],
            }).encode()})
            rc_verify, doc_verify, _ = _run_shim_cli(
                ["run", handle, "--tarball", str(vm_task), "--vm-accept", "--timeout", "30"], env=env,
            )
            self.assertEqual((rc_verify, doc_verify["status"], doc_verify["exit_code"]), (0, "exited", 1))
            self.assertIn("invalid checkout target", doc_verify["stderr"])
            rc_sig, doc_sig, _ = _run_shim_cli(
                ["run", handle, "--tarball", str(tarball), "--suite-cmd", "kill -9 $$", "--timeout", "30"],
                env=env,
            )
            self.assertEqual(rc_sig, 0)
            self.assertEqual(doc_sig["status"], "killed")
            self.assertEqual(doc_sig["signal"], 9)

            # 3. Provider JSON near 1 MiB whose normalized re-encoding exceeds MAX_OUTPUT_LIMIT fails closed <= 1 MiB (Finding 5).
            near_1mib_stdout = "a" * (MAX_OUTPUT_LIMIT - 64)
            cfg["exec_json"] = {"rc": 0, "doc": {"status": "exited", "exit_code": 0, "stdout": near_1mib_stdout}}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            proc = subprocess.run(
                [str(SHIM_PATH), "run", handle, "--tarball", str(tarball), "--suite-cmd", "true", "--timeout", "30"],
                env=env,
                capture_output=True,
                timeout=30,
            )
            self.assertLessEqual(len(proc.stdout), MAX_OUTPUT_LIMIT)
            self.assertEqual(proc.returncode, 4)
            doc_ov = json.loads(proc.stdout.decode("utf-8"))
            self.assertEqual(doc_ov["error"], "output_overflow")
            self.assertTrue(doc_ov["truncated"])

    def test_concurrent_acquire_and_malicious_tarball_and_timeout_rejection(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["create"] = {"rc": 0, "doc": {"vm_id": "vm-race"}, "delay_s": 0.25}
            provider, _, p_state = _write_fake_provider(root, cfg)
            vm_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }

            # Concurrent acquires: exactly 1 succeeds with 1 total create.
            barrier = threading.Barrier(4)

            def worker():
                barrier.wait(timeout=30)
                return _run_shim_cli(["acquire"], env=env)

            with ThreadPoolExecutor(max_workers=4) as pool:
                racers = [pool.submit(worker) for _ in range(4)]
                results = [racer.result() for racer in racers]

            leased = [doc for rc, doc, _ in results if rc == 0 and doc and doc.get("status") == "leased"]
            denied = [doc for rc, doc, _ in results if rc == 2 and doc and doc.get("status") == "denied"]
            self.assertEqual(len(leased), 1, results)
            self.assertEqual(len(denied), 3, results)
            self.assertEqual(len([c for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "create"]), 1)

            handle = leased[0]["handle"]
            calls_before = len(_read_provider_calls(p_state))
            good_tar = _make_tarball(root / "good.tar")
            for bad_to in ("0", "-1", "601", "10.5", "abc"):
                rc_t, doc_t, _ = _run_shim_cli(["run", handle, "--tarball", str(good_tar), "--suite-cmd", "true", f"--timeout={bad_to}"], env=env)
                self.assertEqual(rc_t, 2)
                self.assertEqual(doc_t["error"], "invalid_timeout")

            trav_tar = _make_tarball(root / "trav.tar", {"../escape.txt": b"bad"})
            abs_tar = _make_tarball(root / "abs.tar", {"/etc/evil": b"bad"})
            sym_info = tarfile.TarInfo(name="link")
            sym_info.type = tarfile.SYMTYPE
            sym_info.linkname = "/etc/passwd"
            sym_member_tar = _make_tarball(root / "sym_member.tar", {"ok.txt": b"1"}, extra_members=[(sym_info, None)])
            sym_file = root / "symlink.tar"
            sym_file.symlink_to(good_tar)
            for bad_tar in (trav_tar, abs_tar, sym_member_tar, sym_file):
                rc_b, doc_b, _ = _run_shim_cli(["run", handle, "--tarball", str(bad_tar), "--suite-cmd", "true", "--timeout", "30"], env=env)
                self.assertEqual(rc_b, 2)
                self.assertEqual(doc_b["error"], "invalid_tarball")
            self.assertEqual(len(_read_provider_calls(p_state)), calls_before)

    def test_concurrent_acquires_keep_sqlite_wal_locked_during_create(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            ready, finish = root / "create-ready", root / "create-finish"
            cfg = _default_provider_cfg()
            cfg["create"].update(ready_file=str(ready), finish_file=str(finish))
            provider, _, p_state = _write_fake_provider(root, cfg)
            vm_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }

            with ThreadPoolExecutor(max_workers=4) as pool:
                first = pool.submit(_run_shim_cli, ["acquire"], env)
                try:
                    _wait_for_file(ready, timeout=10)
                    # Leaving WAL mode needs an exclusive database lock. The
                    # shim must still hold its shared lock while create waits.
                    db = sqlite3.connect(vm_state / "vm-sessions" / "state.sqlite3", timeout=0)
                    try:
                        with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                            db.execute("PRAGMA journal_mode = DELETE").fetchone()
                    finally:
                        db.close()
                    racers = [pool.submit(_run_shim_cli, ["acquire"], env) for _ in range(3)]
                    denied = [racer.result() for racer in racers]
                finally:
                    finish.touch()
                rc, doc, stderr = first.result()

            self.assertEqual(rc, 0, (doc, stderr))
            self.assertEqual(doc["status"], "leased")
            self.assertEqual([r[:2] for r in denied], [(2, {"status": "denied", "reason": "slot_retained"})] * 3, denied)
            creates = [call for call in _read_provider_calls(p_state) if call["argv"][1:2] == ["create"]]
            self.assertEqual(len(creates), 1)

    def test_vendored_provider_dispatcher_and_free_breaker_smoke(self):
        provider_sh = REPO_ROOT / "vendor" / "legacy" / "scripts" / "vm" / "provider.sh"
        breaker_sh = REPO_ROOT / "vendor" / "legacy" / "scripts" / "vm" / "free-breaker.sh"
        self.assertTrue(provider_sh.is_file())
        self.assertTrue(breaker_sh.is_file())

        # provider.sh --list discovers vendored instabox provider.
        p_list = subprocess.run([str(provider_sh), "--list"], capture_output=True, text=True, timeout=10)
        self.assertEqual(p_list.returncode, 0)
        self.assertEqual(p_list.stdout.strip().splitlines(), ["instabox"])

        # provider.sh fails closed (rc 2) when WORKRO_REPO_POLICY / PROVIDER_REPO is missing on mutating action.
        p_deny = subprocess.run(
            [str(provider_sh), "instabox", "create", "acct-1"],
            env={"PATH": os.environ.get("PATH", os.defpath)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(p_deny.returncode, 2)

        # free-breaker.sh classifies create return codes cleanly.
        fb = subprocess.run(
            [
                "bash",
                "-c",
                f'. "{breaker_sh}" && for c in 0 2 3 4 5; do printf "%s:%s\\n" "$c" "$(free_breaker_classify_create "$c")"; done',
            ],
            env={"PATH": os.environ.get("PATH", os.defpath)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(fb.returncode, 0, fb.stderr)
        self.assertEqual(fb.stdout.strip().splitlines(), ["0:ok", "2:abort", "3:skip_account", "4:skip_account", "5:env_fail"])

    def _load_shim_module(self):
        spec = importlib.util.spec_from_file_location("workro_keyless_entry_mod", str(SHIM_PATH))
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        return mod

    def test_instabox_tsv_is_validated_separately_from_authoritative_json(self):
        shim = self._load_shim_module()
        raw = b"m_one\ttask-a\town\nm_two\ttask-b\tforeign\n"
        self.assertEqual(shim._parse_instabox_list(raw),
                         [("m_one", "task-a", "own"), ("m_two", "task-b", "foreign")])
        self.assertIsNone(shim._parse_authoritative_list(raw))
        for bad in (raw + raw, raw + b"bad", b"m_\tx\town", b"m_x\tx\tother", b"m_x\t\town", b"\xff"):
            self.assertIsNone(shim._parse_instabox_list(bad))

    def test_r2_finding3_db_inode_verification_and_copy_then_validate_staging(self):
        # Finding 3: post-connect SQLite inode verification + copy-then-validate staging against in-place source mutation.
        ke = self._load_shim_module()
        with config_test_dir() as tmp:
            root = Path(tmp)
            vm_state = root / "state"
            sess_fd, sess_path = ke._open_sessions_dir(str(vm_state))
            try:
                # 1. On Linux, _pinned_dir_path uses /proc/self/fd/<fd> so sqlite3 & mkstemp bypass ancestor walks.
                pinned = ke._pinned_dir_path(sess_fd, sess_path)
                if Path(f"/proc/self/fd/{sess_fd}").exists():
                    self.assertEqual(pinned, Path(f"/proc/self/fd/{sess_fd}"))

                conn = ke._open_state_db(sess_fd, sess_path, time.monotonic() + 10.0)
                conn.close()

                # Simulate sqlite3.connect landing on a swapped/decoy DB file -> _open_state_db MUST fail closed!
                decoy_db = root / "decoy.sqlite3"
                decoy_db.write_bytes(b"")
                orig_connect = ke.sqlite3.connect
                try:
                    ke.sqlite3.connect = lambda _path, *a, **kw: orig_connect(str(decoy_db), *a, **kw)
                    with self.assertRaises(OSError):
                        ke._open_state_db(sess_fd, sess_path, time.monotonic() + 10.0)
                finally:
                    ke.sqlite3.connect = orig_connect

                # 2. Copy-then-validate staging: source starts valid, but bytes change in-place during copy to a malicious
                # traversal tar -> MUST fail closed because validation runs on the private staged copy AFTER copyfileobj!
                good_tar = _make_tarball(root / "good.tar", {"ok.txt": b"safe\n"})
                evil_tar = _make_tarball(root / "evil.tar", {"../escape.txt": b"pwn\n"})
                evil_bytes = evil_tar.read_bytes()
                orig_reader = ke._BoundedReader

                class _MutatingReader(orig_reader):
                    def __init__(self, fh, max_bytes, deadline):
                        super().__init__(fh, max_bytes, deadline)
                        self._payload = io.BytesIO(evil_bytes)

                    def read(self, size=-1):
                        return self._payload.read(size)

                ke._BoundedReader = _MutatingReader
                try:
                    with ke._validated_staged_tarball(str(good_tar), sess_fd, sess_path, time.monotonic() + 10.0) as staged:
                        self.assertIsNone(staged, "staging must validate the copied private file, not pre-copy source")
                finally:
                    ke._BoundedReader = orig_reader
            finally:
                os.close(sess_fd)

    def test_f3_group_writable_vm_state_does_not_mint_fresh_sessions(self):
        # A group/other writer of VM_STATE can rename vm-sessions between calls.
        # The next acquire must refuse instead of creating a fresh database that
        # hides the previous slot. Owner-writable 0755 stays usable.
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            provider, _, p_state = _write_fake_provider(root, cfg)
            vm_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }
            rc, acq, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc, 0, acq)
            handle = acq["handle"]
            saved_slot = _db_query(vm_state, "SELECT handle, state FROM slot")
            self.assertEqual(saved_slot, [{"handle": handle, "state": "leased"}])
            calls_after_acquire = len(_read_provider_calls(p_state))

            os.chmod(vm_state, 0o755)
            rc_ro, doc_ro, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_ro, 2)
            self.assertEqual(doc_ro, {"status": "denied", "reason": "slot_busy"})
            self.assertEqual(_db_query(vm_state, "SELECT handle, state FROM slot"), saved_slot)
            self.assertEqual(len(_read_provider_calls(p_state)), calls_after_acquire)

            sessions = vm_state / "vm-sessions"
            hidden = vm_state / "vm-sessions.saved"
            os.chmod(vm_state, 0o770)
            os.rename(sessions, hidden)
            rc_bad, doc_bad, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_bad, 2)
            self.assertEqual(doc_bad, {"status": "denied", "reason": "invalid_vm_state"})
            self.assertFalse(sessions.exists())
            hidden_db = sqlite3.connect(str(hidden / "state.sqlite3"))
            hidden_db.row_factory = sqlite3.Row
            try:
                hidden_slot = [dict(r) for r in hidden_db.execute("SELECT handle, state FROM slot")]
            finally:
                hidden_db.close()
            self.assertEqual(hidden_slot, saved_slot)
            self.assertEqual(len(_read_provider_calls(p_state)), calls_after_acquire)

            os.chmod(vm_state, 0o700)
            os.rename(hidden, sessions)
            rc_back, doc_back, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_back, 2)
            self.assertEqual(doc_back, {"status": "denied", "reason": "slot_busy"})
            self.assertEqual(_db_query(vm_state, "SELECT handle, state FROM slot"), saved_slot)

    def test_f3_nonsticky_ancestor_rename_does_not_mint_state(self):
        # A peer who can rename in a non-sticky ancestor can move VM_STATE aside.
        # The next acquire must not create a replacement or talk to the provider.
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            provider, _, p_state = _write_fake_provider(root, cfg)
            safe_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(safe_state),
            }
            rc, acq, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc, 0, acq)
            saved_slot = _db_query(safe_state, "SELECT handle, state FROM slot")
            calls = len(_read_provider_calls(p_state))

            ancestor = root / "ancestor"
            ancestor.mkdir(mode=0o700)
            os.chmod(ancestor, 0o770)
            self.assertFalse(stat.S_ISVTX & os.stat(ancestor).st_mode)
            moved = ancestor / "state"
            os.rename(safe_state, moved)
            hidden = ancestor / "state.saved"
            os.rename(moved, hidden)
            env["VM_STATE"] = str(moved)
            rc_bad, doc_bad, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_bad, 2)
            self.assertEqual(doc_bad, {"status": "denied", "reason": "invalid_vm_state"})
            self.assertFalse(moved.exists())
            self.assertEqual(_db_query(hidden, "SELECT handle, state FROM slot"), saved_slot)
            self.assertEqual(len(_read_provider_calls(p_state)), calls)

            sticky = root / "sticky-parent"
            sticky.mkdir(mode=0o700)
            os.chmod(sticky, 0o1777)
            env["VM_STATE"] = str(sticky / "state")
            rc_ok, doc_ok, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_ok, 0, doc_ok)
            self.assertEqual(doc_ok["status"], "leased")

    def test_f3_peer_owned_0755_ancestor_and_state_replacement_fail_closed(self):
        from unittest.mock import patch

        ke = self._load_shim_module()
        with config_test_dir() as tmp:
            root = Path(tmp)
            provider, _, p_state = _write_fake_provider(root, _default_provider_cfg())
            ancestor = root / "ancestor"
            ancestor.mkdir()
            ancestor.chmod(0o755)
            vm_state = ancestor / "parent" / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }
            rc, doc, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc, 0, doc)
            marker, = vm_state.parent.glob(".workro-vm-state-*")
            self.assertEqual(stat.S_IMODE(marker.stat().st_mode), 0o600)
            saved_slot = _db_query(vm_state, "SELECT handle, state FROM slot")
            calls = _read_provider_calls(p_state)
            saved = vm_state.with_name("state.saved")
            vm_state.rename(saved)
            vm_state.mkdir(mode=0o700)

            ancestor_st, real_fstat = ancestor.stat(), os.fstat

            def peer_fstat(fd):
                st = real_fstat(fd)
                if os.path.samestat(st, ancestor_st):
                    fields = list(st)
                    fields[4] = os.geteuid() + 1
                    return os.stat_result(fields)
                return st

            with patch.dict(os.environ, env, clear=True), patch.object(ke.os, "fstat", peer_fstat), \
                    patch.object(ke.signal, "signal"), patch.object(ke, "_emit", return_value=2) as emit:
                for path in (vm_state, ancestor / "missing" / "state"):
                    os.environ["VM_STATE"] = str(path)
                    self.assertEqual(ke.main(["acquire"]), 2)
                    emit.assert_called_with({"status": "denied", "reason": "invalid_vm_state"}, 2)
            self.assertFalse((ancestor / "missing").exists())

            # The marker also rejects the replacement once the ancestor is trusted again.
            rc, doc, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual((rc, doc), (2, {"status": "denied", "reason": "invalid_vm_state"}))
            self.assertEqual(list(vm_state.iterdir()), [])
            vm_state.rmdir()
            rc, doc, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual((rc, doc), (2, {"status": "denied", "reason": "invalid_vm_state"}))
            self.assertFalse(vm_state.exists())
            saved.rename(vm_state)
            rc, doc, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual((rc, doc), (2, {"status": "denied", "reason": "slot_busy"}))
            self.assertEqual(_db_query(vm_state, "SELECT handle, state FROM slot"), saved_slot)
            self.assertEqual(_read_provider_calls(p_state), calls)

    def test_f3_group_or_other_writable_vm_state_rejected_without_creating_sessions(self):
        ke = self._load_shim_module()
        for mode in (0o770, 0o707):
            with self.subTest(mode=oct(mode)):
                with config_test_dir() as tmp:
                    vm_state = Path(tmp) / "state"
                    vm_state.mkdir(mode=0o700)
                    os.chmod(vm_state, mode)
                    with self.assertRaises(OSError):
                        sess_fd, _ = ke._open_sessions_dir(str(vm_state))
                        os.close(sess_fd)
                    self.assertFalse((vm_state / "vm-sessions").exists())

    def test_f3_transient_db_swap_rejected_by_open_fd_identity(self):
        # PRAGMA database_list is the pathname passed to sqlite, so restoring the
        # directory entry after connect hides a swapped inode. The open must fail
        # closed and leave the pre-open database readable.
        ke = self._load_shim_module()
        with config_test_dir() as tmp:
            root = Path(tmp)
            vm_state = root / "state"
            sess_fd, sess_path = ke._open_sessions_dir(str(vm_state))
            try:
                conn = ke._open_state_db(sess_fd, sess_path, time.monotonic() + 10.0)
                conn.execute("CREATE TABLE f3_marker (id INTEGER PRIMARY KEY, note TEXT)")
                conn.execute("INSERT INTO f3_marker (id, note) VALUES (1, 'real-slot')")
                conn.close()
                real_ino = os.stat(sess_path / "state.sqlite3").st_ino

                orig_connect = ke.sqlite3.connect

                def swapping_connect(path, *args, **kwargs):
                    pairs = []
                    for suf in ("", "-wal", "-shm"):
                        src = sess_path / f"state.sqlite3{suf}"
                        dst = sess_path / f"state.held{suf}"
                        if src.exists():
                            os.rename(src, dst)
                            pairs.append((dst, src))
                    try:
                        decoy = orig_connect(str(sess_path / "state.sqlite3"))
                        try:
                            decoy.execute("CREATE TABLE f3_marker (id INTEGER PRIMARY KEY, note TEXT)")
                            decoy.execute("INSERT INTO f3_marker (id, note) VALUES (1, 'decoy-slot')")
                        finally:
                            decoy.close()
                        opened = orig_connect(path, *args, **kwargs)
                    except BaseException:
                        for suf in ("", "-wal", "-shm"):
                            partial = sess_path / f"state.sqlite3{suf}"
                            if partial.exists():
                                os.rename(partial, sess_path / f"state.partial{suf}")
                        for dst, src in pairs:
                            if dst.exists() and not src.exists():
                                os.rename(dst, src)
                        raise
                    for suf in ("", "-wal", "-shm"):
                        partial = sess_path / f"state.sqlite3{suf}"
                        if partial.exists():
                            os.rename(partial, sess_path / f"state.decoy{suf}")
                    for dst, src in pairs:
                        os.rename(dst, src)
                    return opened

                ke.sqlite3.connect = swapping_connect
                try:
                    with self.assertRaises(OSError):
                        ke._open_state_db(sess_fd, sess_path, time.monotonic() + 10.0)
                finally:
                    ke.sqlite3.connect = orig_connect

                live = sess_path / "state.sqlite3"
                self.assertEqual(os.stat(live).st_ino, real_ino)
                check = sqlite3.connect(str(live))
                try:
                    self.assertEqual(check.execute("SELECT note FROM f3_marker").fetchone()[0], "real-slot")
                finally:
                    check.close()
                again = ke._open_state_db(sess_fd, sess_path, time.monotonic() + 10.0)
                try:
                    self.assertEqual(again.execute("SELECT note FROM f3_marker").fetchone()[0], "real-slot")
                finally:
                    again.close()
            finally:
                os.close(sess_fd)

    def test_r2_finding4_run_claim_blocks_release_and_cooldown_failure_leaves_blocker(self):
        # Finding 4a: live run_claim prevents concurrent release from dispatching delete!
        with config_test_dir() as tmp:
            root = Path(tmp)
            run_ready = root / "exec.ready"
            cfg = _default_provider_cfg()
            cfg["exec_json"] = {
                "rc": 0,
                "ready_file": str(run_ready),
                "delay_s": 5.0,
                "doc": {"status": "exited", "exit_code": 0, "stdout": "done\n", "stderr": ""},
            }
            provider, cfg_path, p_state = _write_fake_provider(root, cfg)
            vm_state = root / "state"
            tarball = _make_tarball(root / "repo.tar")
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }
            rc, acq, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc, 0)
            handle = acq["handle"]

            run_proc = subprocess.Popen(
                [str(SHIM_PATH), "run", handle, "--tarball", str(tarball), "--suite-cmd", "true", "--timeout", "30"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            _wait_for_file(run_ready)

            # While run is active, release MUST refuse with run_in_flight and dispatch 0 delete calls!
            rc_rel, doc_rel, _ = _run_shim_cli(["release", handle], env=env)
            self.assertEqual(rc_rel, 5)
            self.assertEqual(doc_rel["reason"], "run_in_flight")
            self.assertEqual([c for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "delete"], [])
            self.assertEqual(_db_query(vm_state, "SELECT state FROM slot")[0]["state"], "leased")

            run_out, _ = run_proc.communicate(timeout=15)
            self.assertEqual(run_proc.returncode, 0)
            self.assertEqual(json.loads(run_out.strip())["status"], "exited")
            self.assertEqual(_db_query(vm_state, "SELECT * FROM run_claim"), [])

            # Once run finishes cleanly, release succeeds with 1 delete call.
            rc_rel2, doc_rel2, _ = _run_shim_cli(["release", handle], env=env)
            self.assertEqual(rc_rel2, 0)
            self.assertEqual(doc_rel2, {"status": "released", "handle": handle})

        # Finding 4b: failed cooldown persistence rolls back AND leaves durable run_claim teardown blocker!
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            provider, cfg_path, p_state = _write_fake_provider(root, cfg)
            vm_state = root / "state"
            tarball = _make_tarball(root / "repo.tar")
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }
            rc, acq, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc, 0)
            handle = acq["handle"]

            # Simulate a durable write failure specifically when persisting cooldown!
            _db_exec(
                vm_state,
                "CREATE TRIGGER fail_cooldown_insert BEFORE INSERT ON cooldown "
                "BEGIN SELECT RAISE(ABORT, 'simulated_disk_full'); END",
            )
            cfg["exec_json"] = {"rc": 3, "doc": {"status": "error", "http_status": 429}}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

            rc_r, doc_r, _ = _run_shim_cli(["run", handle, "--tarball", str(tarball), "--suite-cmd", "true", "--timeout", "30"], env=env)
            self.assertEqual(rc_r, 4)
            self.assertEqual(doc_r["error"], "state_db_error")
            self.assertTrue(doc_r["ambiguous"])
            # Cooldown write rolled back, BUT durable run_claim blocker MUST remain in SQLite!
            self.assertEqual(_db_query(vm_state, "SELECT * FROM cooldown"), [])
            self.assertEqual(len(_db_query(vm_state, "SELECT * FROM run_claim")), 1)

            # Drop trigger; BOTH release AND reconcile must refuse with run_teardown_blocked and 0 provider calls!
            _db_exec(vm_state, "DROP TRIGGER fail_cooldown_insert")
            calls_before = len(_read_provider_calls(p_state))
            rc_rel, doc_rel, _ = _run_shim_cli(["release", handle], env=env)
            self.assertEqual(rc_rel, 5)
            self.assertEqual(doc_rel["reason"], "run_teardown_blocked")
            rc_rec, doc_rec, _ = _run_shim_cli(["reconcile"], env=env)
            self.assertEqual(rc_rec, 5)
            self.assertEqual(doc_rec["reason"], "run_teardown_blocked")
            self.assertEqual(len(_read_provider_calls(p_state)), calls_before)

    def test_r2_finding5_release_outer_timeout_kills_provider_group_and_db_deadline_bounded(self):
        # Finding 5a: adapter outer timeout on release kills shim, provider delete, AND provider grandchild!
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["delete"] = {"rc": 0, "spawn_grandchild_and_hang": True}
            provider, _, p_state = _write_fake_provider(root, cfg)
            cfg_dir = _write_adapter_config(root, provider_cmd=provider)
            vm_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "WORKRO_CONFIG_DIR": str(cfg_dir),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }
            acq_adapter = VMLeaseAdapter(env=env, timeout=30.0, env_allowlist=KEYLESS_ENV_ALLOWLIST)
            lease = acq_adapter.acquire()
            self.assertEqual(lease.status, "leased")

            # Short outer timeout on release -> adapter SIGKILLs shim's process group, taking provider + grandchild with it!
            rel_adapter = VMLeaseAdapter(env=env, timeout=1.0, env_allowlist=KEYLESS_ENV_ALLOWLIST)
            rel = rel_adapter.release(lease)
            self.assertEqual(rel.status, "unknown")
            dpids = json.loads((p_state / "delete_pids.json").read_text(encoding="utf-8"))
            deadline = time.monotonic() + 2.0
            while (_pid_alive(dpids["provider_pid"]) or _pid_alive(dpids["grandchild_pid"])) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(_pid_alive(dpids["provider_pid"]), "release provider delete must die on adapter outer timeout")
            self.assertFalse(_pid_alive(dpids["grandchild_pid"]), "release provider grandchild must die on adapter outer timeout")

        # Finding 5b: DB setup AND _tx outcome writes are strictly bounded by the single operation deadline!
        ke = self._load_shim_module()
        with config_test_dir() as tmp:
            root = Path(tmp)
            provider, _, _ = _write_fake_provider(root, _default_provider_cfg())
            vm_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }
            # Initialize DB once, then hold an exclusive lock in a separate connection.
            rc0, acq0, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc0, 0)
            _run_shim_cli(["release", acq0["handle"]], env=env)

            blocker = sqlite3.connect(str(vm_state / "vm-sessions" / "state.sqlite3"), isolation_level=None)
            try:
                blocker.execute("BEGIN EXCLUSIVE")
                t0 = time.monotonic()
                rc_locked, doc_locked, _ = _run_shim_cli(["acquire", "--acquire-timeout", "1"], env=env, timeout=10.0)
                elapsed = time.monotonic() - t0
                self.assertEqual(rc_locked, 3)
                self.assertEqual(doc_locked, {"status": "cooling_down", "reason": "corrupt_state_db"})
                self.assertLess(elapsed, 4.0, f"DB setup must respect 1s acquire deadline, took {elapsed:.2f}s")
            finally:
                blocker.execute("ROLLBACK")
                blocker.close()

            # Past-deadline _tx must raise OperationalError immediately (no +5s extension!).
            conn = sqlite3.connect(str(vm_state / "vm-sessions" / "state.sqlite3"), isolation_level=None)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    with ke._tx(conn, time.monotonic() - 0.1):
                        pass
            finally:
                conn.close()

    def test_f4_zero_exit_quiet_http_stops_quietly_no_exec_no_delete(self):
        # F4 regression: provider wrapper exiting 0 while reporting HTTP 401/403/429 on push
        # MUST stop quietly (record cooldown + quiet_stop, no exec-json, no delete on release).
        for code in (429, 401, 403):
            with self.subTest(push_http_status=code), config_test_dir() as tmp:
                root = Path(tmp)
                cfg = _default_provider_cfg()
                provider, cfg_path, p_state = _write_fake_provider(root, cfg)
                vm_state = root / "state"
                tarball = _make_tarball(root / "repo.tar")
                env = {
                    "PATH": os.environ.get("PATH", os.defpath),
                    "PROVIDER_CMD": str(provider),
                    **_repo_env(root),
                    "VM_STATE": str(vm_state),
                }
                rc_acq, acq, _ = _run_shim_cli(["acquire"], env=env)
                self.assertEqual(rc_acq, 0)
                handle = acq["handle"]

                # Provider wrapper exits 0 on push but reports quiet HTTP status in JSON payload.
                cfg["push"] = {"rc": 0, "doc": {"status": "ok", "http_status": code, "retry_after": 600}}
                cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

                rc_run, doc_run, _ = _run_shim_cli(
                    ["run", handle, "--tarball", str(tarball), "--suite-cmd", "true", "--timeout", "30"],
                    env=env,
                )
                expected_run_rc = 3 if code == 429 else 4
                self.assertEqual(rc_run, expected_run_rc, f"zero-exit push HTTP {code} must stop quietly: {doc_run}")
                self.assertEqual(doc_run["status"], "error")
                self.assertEqual(doc_run["error"], "provider_cooldown_triggered")
                self.assertEqual(doc_run["http_status"], code)
                self.assertTrue(doc_run["ambiguous"])

                # No exec-json call may be dispatched after push reports 401/403/429.
                calls = _read_provider_calls(p_state)
                self.assertEqual(
                    [c for c in calls if len(c["argv"]) >= 2 and c["argv"][1] == "exec-json"],
                    [],
                    "exec-json must not be called after zero-exit quiet HTTP status on push",
                )

                # Cooldown and quiet_stop must be persisted, and run_claim cleared.
                cd_rows = _db_query(vm_state, "SELECT http_status, post_create, reason FROM cooldown")
                self.assertEqual(len(cd_rows), 1)
                self.assertEqual(cd_rows[0]["http_status"], code)
                self.assertEqual(cd_rows[0]["post_create"], 1)
                self.assertEqual(cd_rows[0]["reason"], "push_cooldown")
                slot_rows = _db_query(vm_state, "SELECT quiet_stop, quiet_stop_http_status FROM slot")
                self.assertEqual(slot_rows[0]["quiet_stop"], 1)
                self.assertEqual(slot_rows[0]["quiet_stop_http_status"], code)
                self.assertEqual(_db_query(vm_state, "SELECT * FROM run_claim"), [])

                # Subsequent release MUST NOT dispatch delete and MUST keep slot retained.
                rc_rel, doc_rel, _ = _run_shim_cli(["release", handle], env=env)
                self.assertEqual(rc_rel, 4)
                self.assertTrue(doc_rel["ambiguous"])
                self.assertEqual(doc_rel["http_status"], code)
                self.assertEqual(doc_rel["reason"], "cooldown_active")
                calls_after_rel = _read_provider_calls(p_state)
                self.assertEqual(
                    [c for c in calls_after_rel if len(c["argv"]) >= 2 and c["argv"][1] == "delete"],
                    [],
                    "release must not dispatch delete after zero-exit quiet HTTP status on push",
                )
                self.assertEqual(len(_db_query(vm_state, "SELECT * FROM slot")), 1)

        # Also verify zero-exit HTTP 429 on probe steps (caps, accounts, slots) and reconcile list.
        for step in ("caps", "accounts", "slots"):
            with self.subTest(probe_step=step), config_test_dir() as tmp:
                root = Path(tmp)
                cfg = _default_provider_cfg()
                if step == "caps":
                    cfg["caps"]["http_status"] = 429
                elif step == "accounts":
                    cfg["accounts_doc"] = {"accounts": ["acct-1"], "http_status": 429}
                elif step == "slots":
                    cfg["slots"]["http_status"] = 429
                provider, _, p_state = _write_fake_provider(root, cfg)
                vm_state = root / "state"
                env = {
                    "PATH": os.environ.get("PATH", os.defpath),
                    "PROVIDER_CMD": str(provider),
                    **_repo_env(root),
                    "VM_STATE": str(vm_state),
                }
                rc_acq, doc_acq, _ = _run_shim_cli(["acquire"], env=env)
                self.assertEqual(rc_acq, 3, f"zero-exit {step} 429 must trigger cooldown: {doc_acq}")
                self.assertEqual(doc_acq["status"], "cooling_down")
                self.assertEqual(doc_acq["http_status"], 429)
                self.assertEqual(
                    [c for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "create"],
                    [],
                )
                self.assertEqual(_db_query(vm_state, "SELECT http_status FROM cooldown")[0]["http_status"], 429)

        with self.subTest(step="reconcile_list"), config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["create"] = {"rc": 5, "doc": {"ambiguous": True}}
            provider, cfg_path, p_state = _write_fake_provider(root, cfg)
            vm_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }
            rc_acq, _, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_acq, 5)
            corr_id = _db_query(vm_state, "SELECT correlation_id FROM slot")[0]["correlation_id"]
            cfg["list"] = {
                "rc": 0,
                "doc": {
                    "authoritative": True,
                    "machines": [{"vm_id": "vm-orphan", "correlation_id": corr_id, "ownership": "own"}],
                    "http_status": 429,
                },
            }
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            rc_rec, doc_rec, _ = _run_shim_cli(["reconcile"], env=env)
            self.assertEqual(rc_rec, 4)
            self.assertEqual(doc_rec["http_status"], 429)
            self.assertEqual(
                [c for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "delete"],
                [],
                "reconcile must not dispatch delete when list reports zero-exit 429",
            )
            self.assertEqual(_db_query(vm_state, "SELECT http_status FROM cooldown")[0]["http_status"], 429)

    def test_f5_shim_delete_timeout_kills_and_reaps_grandchild_delete_helper(self):
        # F5 regression: when shim's --delete-timeout expires first, the entire delete provider
        # process group (including its grandchild helper) MUST be killed and reaped before shim exits.
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["delete"] = {"rc": 0, "spawn_grandchild_and_hang": True}
            provider, _, p_state = _write_fake_provider(root, cfg)
            cfg_dir = _write_adapter_config(root, provider_cmd=provider)
            vm_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "WORKRO_CONFIG_DIR": str(cfg_dir),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }
            acq_adapter = VMLeaseAdapter(env=env, timeout=30.0, env_allowlist=KEYLESS_ENV_ALLOWLIST)
            lease = acq_adapter.acquire()
            self.assertEqual(lease.status, "leased")

            # Outer adapter timeout (15s) is much larger than shim's --delete-timeout (1s),
            # so shim's own delete timeout fires first.
            dpids = None
            try:
                rel_adapter = VMLeaseAdapter(env=env, timeout=15.0, env_allowlist=KEYLESS_ENV_ALLOWLIST)
                rel = rel_adapter.release(lease, args=["--delete-timeout", "1"])
                self.assertEqual(rel.status, "unknown")
                dpids = json.loads((p_state / "delete_pids.json").read_text(encoding="utf-8"))
                self.assertFalse(
                    _pid_alive(dpids["provider_pid"]),
                    "provider delete leader must be dead and reaped when --delete-timeout expires",
                )
                self.assertFalse(
                    _pid_alive(dpids["grandchild_pid"]),
                    "grandchild delete helper must be killed and reaped before shim exits on --delete-timeout",
                )
                self.assertIn(
                    _db_query(vm_state, "SELECT state FROM slot")[0]["state"],
                    ("retained", "releasing"),
                    "slot must remain occupied after delete timeout",
                )
            finally:
                if dpids:
                    for key in ("grandchild_pid", "provider_pid"):
                        try:
                            os.kill(dpids[key], signal.SIGKILL)
                        except OSError:
                            pass

    def test_f5_release_keyboard_interrupt_kills_provider_group_and_reconcile_guards_live_helper(self):
        # Grok review HIGH regression:
        # 1. KeyboardInterrupt during VMLeaseAdapter.release() must give release shim bounded
        #    grace + SIGUSR1 escalation so the shim kills and reaps the provider's own session
        #    group (including its grandchild delete helper) before SIGKILLing the shim.
        import workro.vm_adapter as vm_adapter_mod
        from unittest.mock import patch

        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["delete"] = {"rc": 0, "spawn_grandchild_and_hang": True}
            provider, _, p_state = _write_fake_provider(root, cfg)
            cfg_dir = _write_adapter_config(root, provider_cmd=provider)
            vm_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "WORKRO_CONFIG_DIR": str(cfg_dir),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }
            acq_adapter = VMLeaseAdapter(env=env, timeout=30.0, env_allowlist=KEYLESS_ENV_ALLOWLIST)
            lease = acq_adapter.acquire()
            self.assertEqual(lease.status, "leased")

            dpids_path = p_state / "delete_pids.json"
            real_selector_cls = vm_adapter_mod.selectors.DefaultSelector

            class _InterruptWhenDeleteLiveSelector:
                def __init__(self):
                    self._inner = real_selector_cls()

                def __enter__(self):
                    self._inner.__enter__()
                    return self

                def __exit__(self, *exc):
                    return self._inner.__exit__(*exc)

                def register(self, fileobj, events, data=None):
                    return self._inner.register(fileobj, events, data)

                def select(self, timeout=None):
                    deadline = time.monotonic() + 5.0
                    while not dpids_path.is_file() or not dpids_path.read_text(encoding="utf-8").strip():
                        if time.monotonic() >= deadline:
                            raise AssertionError("delete provider + grandchild did not start")
                        time.sleep(0.01)
                    raise KeyboardInterrupt("simulated cancel during release")

            dpids = None
            try:
                rel_adapter = VMLeaseAdapter(env=env, timeout=30.0, env_allowlist=KEYLESS_ENV_ALLOWLIST)
                with patch.object(vm_adapter_mod.selectors, "DefaultSelector", _InterruptWhenDeleteLiveSelector):
                    with self.assertRaises(KeyboardInterrupt):
                        rel_adapter.release(lease)
                dpids = json.loads(dpids_path.read_text(encoding="utf-8"))
                self.assertFalse(
                    _pid_alive(dpids["provider_pid"]),
                    "provider delete leader must be dead and reaped after KeyboardInterrupt cancel",
                )
                self.assertFalse(
                    _pid_alive(dpids["grandchild_pid"]),
                    "grandchild delete helper must be dead and reaped after KeyboardInterrupt cancel",
                )
                # Once provider + grandchild are dead, reconcile can clean up the retained slot.
                rc_rec, doc_rec, _ = _run_shim_cli(["reconcile"], env=env)
                self.assertEqual(rc_rec, 0)
                self.assertEqual(doc_rec, {"deleted": 0, "status": "reconciled"})
            finally:
                if dpids:
                    for key in ("grandchild_pid", "provider_pid"):
                        try:
                            os.kill(dpids[key], signal.SIGKILL)
                        except OSError:
                            pass

        # 2. Even if the release shim dies via hard SIGKILL leaving a delete helper alive in the
        #    provider's session group, reconcile MUST NOT report clean while that helper lives.
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["delete"] = {"rc": 0, "spawn_grandchild_and_hang": True}
            provider, _, p_state = _write_fake_provider(root, cfg)
            vm_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
            }
            rc_acq, acq, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_acq, 0)
            handle = acq["handle"]

            dpids_path = p_state / "delete_pids.json"
            rel_proc = subprocess.Popen(
                [str(SHIM_PATH), "release", handle],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            dpids = None
            try:
                _wait_for_file(dpids_path)
                dpids = json.loads(dpids_path.read_text(encoding="utf-8"))
                # Wait briefly for provider_pgid commit, then hard-kill ONLY the shim process group.
                wait_dl = time.monotonic() + 2.0
                while time.monotonic() < wait_dl:
                    rows = _db_query(vm_state, "SELECT * FROM slot")
                    if rows and rows[0].get("provider_pgid") == dpids["provider_pid"]:
                        break
                    time.sleep(0.01)
                os.killpg(rel_proc.pid, signal.SIGKILL)
                rel_proc.wait(timeout=5)
                self.assertTrue(_pid_alive(dpids["grandchild_pid"]), "test setup: delete helper must still be alive")

                rc_rec_busy, doc_rec_busy, _ = _run_shim_cli(["reconcile"], env=env)
                self.assertEqual(
                    rc_rec_busy,
                    2,
                    f"reconcile must refuse while delete helper is still alive, got rc={rc_rec_busy} doc={doc_rec_busy}",
                )
                self.assertEqual(doc_rec_busy, {"status": "denied", "reason": "teardown_in_flight"})
                self.assertEqual(len(_db_query(vm_state, "SELECT * FROM slot")), 1)

                # Once the delete helper's process group is killed and reaped, reconcile succeeds cleanly.
                os.killpg(dpids["provider_pid"], signal.SIGKILL)
                dead_dl = time.monotonic() + 2.0
                while (_pid_alive(dpids["provider_pid"]) or _pid_alive(dpids["grandchild_pid"])) and time.monotonic() < dead_dl:
                    time.sleep(0.01)
                rc_rec_ok, doc_rec_ok, _ = _run_shim_cli(["reconcile"], env=env)
                self.assertEqual(rc_rec_ok, 0)
                self.assertEqual(doc_rec_ok, {"deleted": 0, "status": "reconciled"})
            finally:
                if rel_proc.poll() is None:
                    try:
                        os.killpg(rel_proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    rel_proc.wait()
                for stream in (rel_proc.stdout, rel_proc.stderr):
                    if stream is not None:
                        stream.close()
                if dpids:
                    for key in ("grandchild_pid", "provider_pid"):
                        try:
                            os.kill(dpids[key], signal.SIGKILL)
                        except OSError:
                            pass

    def test_exec_json_decoded_once_and_reused(self):
        import argparse
        from unittest.mock import patch
        import workro.vm_adapter as vm_adapter_mod

        ke = self._load_shim_module()
        with config_test_dir() as tmp:
            root = Path(os.path.realpath(tmp))
            cfg = _default_provider_cfg()
            cfg["exec_json"] = {
                "rc": 0,
                "doc": {
                    "status": "exited",
                    "exit_code": 0,
                    "stdout": "decode-once-sentinel\n",
                    "stderr": "",
                    "duration_ms": 11,
                },
            }
            provider, cfg_path, _ = _write_fake_provider(root, cfg)
            vm_state = root / "state"
            tmp_dir = root / "tmp"
            tmp_dir.mkdir()
            fake_home = root / "empty-home"
            fake_home.mkdir(mode=0o700)
            tarball = _make_tarball(root / "repo.tar")
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
                "TMPDIR": str(tmp_dir),
                "HOME": str(fake_home),
            }
            rc_acq, acq, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_acq, 0)
            handle = acq["handle"]

            orig_decode = vm_adapter_mod._decode_json_object
            decoded_raws: list[bytes] = []

            def spy_decode(raw, *args, **kwargs):
                decoded_raws.append(raw)
                return orig_decode(raw, *args, **kwargs)

            emitted: list[tuple[dict, int]] = []

            def fake_emit(payload, rc):
                emitted.append((payload, rc))
                return rc

            sess_fd, sess_path = ke._open_sessions_dir(str(vm_state))
            conn = ke._open_state_db(sess_fd, sess_path, time.monotonic() + 30.0)
            try:
                ns = argparse.Namespace(handle=handle, tarball=str(tarball), suite_cmd="true", timeout="30")
                with patch.dict(os.environ, env, clear=True), \
                        patch.object(ke, "_decode_json_object", side_effect=spy_decode), \
                        patch.object(vm_adapter_mod, "_decode_json_object", side_effect=spy_decode), \
                        patch.object(ke, "_emit", side_effect=fake_emit):
                    rc_run = ke._cmd_run(ns, str(provider), conn, sess_fd, sess_path, time.monotonic() + 30.0, 30)
                self.assertEqual(rc_run, 0)
                self.assertEqual(len(emitted), 1)
                self.assertEqual(emitted[0][0]["status"], "exited")
                self.assertEqual(emitted[0][0]["exit_code"], 0)
                self.assertEqual(emitted[0][0]["stdout"], "decode-once-sentinel\n")
                self.assertEqual(emitted[0][0]["error"], "")
                exec_decodes = [raw for raw in decoded_raws if b"decode-once-sentinel" in raw]
                self.assertEqual(len(exec_decodes), 1, f"exec-json payload must be decoded once, got {len(exec_decodes)}")

                # Malformed schema after valid JSON decode must also decode once and fail closed.
                decoded_raws.clear()
                emitted.clear()
                cfg["exec_json"] = {
                    "rc": 0,
                    "doc": {
                        "status": "exited",
                        "exit_code": "not-an-int",
                        "stdout": "decode-once-malformed\n",
                    },
                }
                cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
                with patch.dict(os.environ, env, clear=True), \
                        patch.object(ke, "_decode_json_object", side_effect=spy_decode), \
                        patch.object(vm_adapter_mod, "_decode_json_object", side_effect=spy_decode), \
                        patch.object(ke, "_emit", side_effect=fake_emit):
                    rc_bad = ke._cmd_run(ns, str(provider), conn, sess_fd, sess_path, time.monotonic() + 30.0, 30)
                self.assertEqual(rc_bad, 4)
                self.assertEqual(len(emitted), 1)
                self.assertEqual(emitted[0][0]["error"], "malformed_exec_json")
                self.assertTrue(emitted[0][0]["ambiguous"])
                bad_decodes = [raw for raw in decoded_raws if b"decode-once-malformed" in raw]
                self.assertEqual(len(bad_decodes), 1)
            finally:
                conn.close()
                os.close(sess_fd)

            rc_rel, doc_rel, _ = _run_shim_cli(["release", handle], env=env)
            self.assertEqual(rc_rel, 0)
            self.assertEqual(doc_rel["status"], "released")

    def test_exec_json_preserves_nonempty_error_and_flags_contradictory_exited_zero(self):
        with config_test_dir() as tmp:
            root = Path(os.path.realpath(tmp))
            cfg = _default_provider_cfg()
            cfg["exec_json"] = {
                "rc": 0,
                "doc": {
                    "status": "exited",
                    "exit_code": 0,
                    "stdout": "suite passed\n",
                    "stderr": "",
                    "error": "provider_reported_exec_failure",
                    "duration_ms": 17,
                },
            }
            provider, cfg_path, _ = _write_fake_provider(root, cfg)
            cfg_dir = _write_adapter_config(root, provider_cmd=provider)
            vm_state = root / "state"
            tmp_dir = root / "tmp"
            tmp_dir.mkdir()
            fake_home = root / "empty-home"
            fake_home.mkdir(mode=0o700)
            tarball = _make_tarball(root / "repo.tar")
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "WORKRO_CONFIG_DIR": str(cfg_dir),
                "PROVIDER_CMD": str(provider),
                **_repo_env(root),
                "VM_STATE": str(vm_state),
                "TMPDIR": str(tmp_dir),
                "HOME": str(fake_home),
            }

            adapter = VMLeaseAdapter(env=env, timeout=30.0, env_allowlist=KEYLESS_ENV_ALLOWLIST)
            lease = adapter.acquire()
            self.assertEqual(lease.status, "leased")

            # Direct shim invocation must preserve nonempty "error" through remap.
            rc_cli, doc_cli, _ = _run_shim_cli(
                ["run", lease.handle, "--tarball", str(tarball), "--suite-cmd", "true", "--timeout", "30"],
                env=env,
            )
            self.assertEqual(rc_cli, 0)
            self.assertEqual(doc_cli["status"], "exited")
            self.assertEqual(doc_cli["exit_code"], 0)
            self.assertEqual(doc_cli["error"], "provider_reported_exec_failure")

            # Adapter's contradiction check must flag status=exited, exit_code=0 with nonempty error as failure.
            res_bad = adapter.run(lease, ["--tarball", str(tarball), "--suite-cmd", "true"], suite_timeout=30)
            self.assertEqual(res_bad.status, "error")
            self.assertTrue(res_bad.ambiguous)
            self.assertEqual(res_bad.error, "provider_reported_exec_failure")

            # Clean status=exited, exit_code=0 without error (and with empty error) must remain success.
            for label, doc in (
                ("omitted_error", {"status": "exited", "exit_code": 0, "stdout": "clean ok\n", "stderr": "", "duration_ms": 12}),
                ("empty_error", {"status": "exited", "exit_code": 0, "stdout": "clean ok\n", "stderr": "", "error": "", "duration_ms": 12}),
            ):
                with self.subTest(clean_case=label):
                    cfg["exec_json"] = {"rc": 0, "doc": doc}
                    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
                    res_ok = adapter.run(lease, ["--tarball", str(tarball), "--suite-cmd", "true"], suite_timeout=30)
                    self.assertEqual(res_ok.status, "exited")
                    self.assertEqual(res_ok.exit_code, 0)
                    self.assertEqual(res_ok.stdout, "clean ok\n")
                    self.assertEqual(res_ok.error, "")
                    self.assertFalse(res_ok.ambiguous)

            self.assertEqual(adapter.release(lease).status, "released")


# Prelude that simulates a Python whose tarfile module lacks data_filter (for example 3.9.6).
_NO_DATA_FILTER_PRELUDE = (
    "import tarfile\n"
    "if hasattr(tarfile, 'data_filter'):\n"
    "    del tarfile.data_filter\n"
    "assert not hasattr(tarfile, 'data_filter')\n"
)

# Plants a symlink inside the fresh extraction dir so a member resolves outside it.
_PLANT_ESCAPE_SYMLINK_PRELUDE = (
    "import os\n"
    "_real_makedirs = os.makedirs\n"
    "def _planting_makedirs(path, *a, **kw):\n"
    "    _real_makedirs(path, *a, **kw)\n"
    "    if os.path.basename(path) == 'work' and not os.path.lexists(os.path.join(path, 'link')):\n"
    "        os.symlink(os.environ['WORKRO_TEST_OUTSIDE'], os.path.join(path, 'link'))\n"
    "os.makedirs = _planting_makedirs\n"
)

# Records the extract call instead of extracting, so the data-filter branch is checked on any Python.
_RECORD_DATA_FILTER_PRELUDE = (
    "import sys, tarfile\n"
    "if not hasattr(tarfile, 'data_filter'):\n"
    "    tarfile.data_filter = lambda member, dest_path: member\n"
    "def _record_extract(self, member, path='', **kw):\n"
    "    sys.stderr.write('extract filter=%r\\n' % (kw.get('filter'),))\n"
    "tarfile.TarFile.extract = _record_extract\n"
)


class RemoteExtractFallbackTests(unittest.TestCase):
    """Run the remote extract snippet locally, through its fallback path when data_filter is absent."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("workro_keyless_entry_fallback_mod", str(SHIM_PATH))
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        self.snippet = mod._REMOTE_EXTRACT_AND_RUN_PY
        self._tmp = config_test_dir()
        self.root = Path(self._tmp.__enter__())
        self.addCleanup(self._tmp.__exit__, None, None, None)
        self.vm_tmp = self.root / "vm-tmp"
        self.vm_tmp.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.suite_marker = self.root / "suite-ran"

    def _run_snippet(self, tar_path: Path, suite_cmd: str, *, prelude: str = _NO_DATA_FILTER_PRELUDE):
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "TMPDIR": str(self.vm_tmp),
            "WORKRO_TEST_OUTSIDE": str(self.outside),
        }
        return subprocess.run(
            [sys.executable, "-c", prelude + self.snippet, str(tar_path), suite_cmd],
            env=env, capture_output=True, text=True, timeout=60,
        )

    def _assert_rejected(self, tar_path: Path, *, message: str = "unsafe tar member"):
        proc = self._run_snippet(tar_path, f"touch {self.suite_marker}")
        self.assertEqual(proc.returncode, 125, proc.stderr)
        self.assertIn(message, proc.stderr)
        self.assertFalse(self.suite_marker.exists(), "suite must not run after a rejected member")
        self.assertEqual(list(self.vm_tmp.iterdir()), [], "extraction root must be removed")
        self.assertFalse(tar_path.exists(), "pushed tarball must be removed")
        self.assertEqual(list(self.outside.iterdir()), [], "nothing may be written outside the extraction dir")

    def _special_member(self, name: str, kind: bytes, **attrs) -> tarfile.TarInfo:
        info = tarfile.TarInfo(name=name)
        info.type = kind
        info.mode = 0o644
        for key, value in attrs.items():
            setattr(info, key, value)
        return info

    def test_fallback_success_extracts_files_and_directories(self):
        tar_path = _make_tarball(self.root / "ok.tar", {"top.txt": b"top\n", "sub/nested.txt": b"payload\n"})
        proc = self._run_snippet(tar_path, "cat top.txt sub/nested.txt && test -d sub")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "top\npayload\n")
        self.assertEqual(list(self.vm_tmp.iterdir()), [])
        self.assertFalse(tar_path.exists())

    def test_fallback_strips_setuid_setgid_sticky_and_group_world_write(self):
        tar_path = self.root / "modes.tar"
        with tarfile.open(tar_path, "w") as tf:
            dir_info = tarfile.TarInfo(name="dir")
            dir_info.type = tarfile.DIRTYPE
            dir_info.mode = 0o7777
            tf.addfile(dir_info)
            for name, mode in (("dir/all.bin", 0o7777), ("open.txt", 0o666), ("none.txt", 0o000),
                               ("suid.bin", 0o4755), ("sgid.bin", 0o2755), ("sticky.txt", 0o1644)):
                info = tarfile.TarInfo(name=name)
                info.size = 1
                info.mode = mode
                tf.addfile(info, io.BytesIO(b"x"))
        names = ["dir", "dir/all.bin", "open.txt", "none.txt", "suid.bin", "sgid.bin", "sticky.txt"]
        proc = self._run_snippet(tar_path, "ls -ld " + " ".join(names))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        observed = {line.split()[-1]: line.split()[0][:10] for line in proc.stdout.splitlines()}
        self.assertEqual(observed, {
            "dir": "drwxr-xr-x",
            "dir/all.bin": "-rwxr-xr-x",
            "open.txt": "-rw-r--r--",
            "none.txt": "-rw-------",
            "suid.bin": "-rwxr-xr-x",
            "sgid.bin": "-rwxr-xr-x",
            "sticky.txt": "-rw-r--r--",
        })

    def test_fallback_creates_implicit_parent_directories_without_group_world_write(self):
        for umask in (0o002, 0o000):
            with self.subTest(umask=oct(umask)):
                tar_path = self.root / f"nested-{umask:o}.tar"
                with tarfile.open(tar_path, "w") as tf:
                    info = tarfile.TarInfo(name="first/second/file.txt")
                    info.size = 1
                    info.mode = 0o644
                    tf.addfile(info, io.BytesIO(b"x"))
                    dir_info = tarfile.TarInfo(name="top/mid/leaf")
                    dir_info.type = tarfile.DIRTYPE
                    dir_info.mode = 0o777
                    tf.addfile(dir_info)
                names = ["first", "first/second", "first/second/file.txt", "top", "top/mid", "top/mid/leaf"]
                prelude = _NO_DATA_FILTER_PRELUDE + f"import os\nos.umask(0o{umask:o})\n"
                proc = self._run_snippet(tar_path, "ls -ld " + " ".join(names), prelude=prelude)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                observed = {line.split()[-1]: line.split()[0][:10] for line in proc.stdout.splitlines()}
                self.assertEqual(observed, {
                    "first": "drwx------",
                    "first/second": "drwx------",
                    "first/second/file.txt": "-rw-r--r--",
                    "top": "drwx------",
                    "top/mid": "drwx------",
                    "top/mid/leaf": "drwxr-xr-x",
                })

    def test_fallback_rejects_absolute_names(self):
        target = self.outside / "abs.txt"
        info = tarfile.TarInfo(name=str(target))
        info.size = 1
        self._assert_rejected(_make_tarball(self.root / "abs.tar", {}, extra_members=[(info, b"x")]))

    def test_fallback_rejects_dotdot_components(self):
        for idx, name in enumerate(("../escape.txt", "sub/../../escape.txt", "sub/..", "a/../b.txt")):
            with self.subTest(name=name):
                tar_path = _make_tarball(self.root / f"dotdot-{idx}.tar", {"ok.txt": b"ok\n", name: b"x"})
                self._assert_rejected(tar_path)
                self.assertFalse((self.root / "escape.txt").exists())

    def test_fallback_rejects_symlinks(self):
        info = self._special_member("link", tarfile.SYMTYPE, linkname=str(self.outside))
        self._assert_rejected(_make_tarball(self.root / "sym.tar", {"ok.txt": b"ok\n"}, extra_members=[(info, None)]))

    def test_fallback_rejects_hardlinks(self):
        info = self._special_member("hard", tarfile.LNKTYPE, linkname="ok.txt")
        self._assert_rejected(_make_tarball(self.root / "hard.tar", {"ok.txt": b"ok\n"}, extra_members=[(info, None)]))

    def test_fallback_rejects_devices(self):
        for kind in (tarfile.CHRTYPE, tarfile.BLKTYPE):
            with self.subTest(kind=kind):
                info = self._special_member("dev", kind, devmajor=1, devminor=3)
                self._assert_rejected(_make_tarball(self.root / f"dev-{kind.decode()}.tar", {}, extra_members=[(info, None)]))

    def test_fallback_rejects_fifos(self):
        info = self._special_member("pipe", tarfile.FIFOTYPE)
        self._assert_rejected(_make_tarball(self.root / "fifo.tar", {}, extra_members=[(info, None)]))

    def test_fallback_rejects_resolved_destination_outside_extraction_dir(self):
        tar_path = _make_tarball(self.root / "resolved.tar", {"link/evil.txt": b"pwned\n"})
        proc = self._run_snippet(tar_path, f"touch {self.suite_marker}",
                                 prelude=_NO_DATA_FILTER_PRELUDE + _PLANT_ESCAPE_SYMLINK_PRELUDE)
        self.assertEqual(proc.returncode, 125, proc.stderr)
        self.assertIn("unsafe tar member", proc.stderr)
        self.assertFalse(self.suite_marker.exists())
        self.assertEqual(list(self.outside.iterdir()), [])
        self.assertEqual(list(self.vm_tmp.iterdir()), [])

    def test_fallback_keeps_member_count_and_byte_limits(self):
        self.assertIn("count > 50000", self.snippet)
        self.assertIn("total > 1073741824", self.snippet)
        big = tarfile.TarInfo(name="big.bin")
        big.size = 1073741825
        raw = io.BytesIO()
        raw.write(big.tobuf(tarfile.DEFAULT_FORMAT, tarfile.ENCODING, "surrogateescape"))
        raw.write(b"\0" * 1024)
        tar_path = self.root / "big.tar"
        tar_path.write_bytes(raw.getvalue())
        self._assert_rejected(tar_path, message="tar size limit exceeded")

    def test_data_filter_path_is_used_unchanged_when_available(self):
        tar_path = _make_tarball(self.root / "filtered.tar", {"ok.txt": b"ok\n"})
        proc = self._run_snippet(tar_path, "true", prelude=_RECORD_DATA_FILTER_PRELUDE)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "extract filter='data'\n")


class WriterModeTests(unittest.TestCase):
    """End-to-end tests for keyless_entry.py run --writer-cmd using the real shim and local fake provider."""

    def setUp(self):
        self._tmp = config_test_dir()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.cfg = _default_provider_cfg()
        self.cfg["exec_json"] = {"run_wrapper_locally": True}
        self.provider, self.cfg_path, self.p_state = _write_fake_provider(self.root, self.cfg)
        self.vm_state = self.root / "vm-state"
        self.fake_home = self.root / "home"
        self.fake_home.mkdir(mode=0o700)
        self.tmp_dir = self.root / "tmp"
        self.tmp_dir.mkdir(mode=0o700)
        self.cfg_dir = _write_adapter_config(self.root, provider_cmd=self.provider)
        self.env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "WORKRO_CONFIG_DIR": str(self.cfg_dir),
            "PROVIDER_CMD": str(self.provider),
            **_repo_env(self.root),
            "VM_STATE": str(self.vm_state),
            "TMPDIR": str(self.tmp_dir),
            "HOME": str(self.fake_home),
            "LANG": "C",
            "LC_ALL": "C",
        }
        self.addCleanup(self._cleanup_any_jobs)

    def _cleanup_any_jobs(self):
        jobs_dir = self.p_state / "jobs"
        if not jobs_dir.is_dir():
            return
        for meta_file in jobs_dir.glob("*.meta.json"):
            try:
                pgid = int(json.loads(meta_file.read_text(encoding="utf-8"))["pgid"])
                os.killpg(pgid, signal.SIGKILL)
            except (OSError, ValueError, KeyError):
                pass

    def _build_synthetic_repo(
        self,
        extra_files: dict[str, tuple[str, int]] | None = None,
        *,
        name: str = "synth-repo",
    ) -> tuple[Path, Path, str]:
        """Create a synthetic git repo with committed files and a gzip tarball built from HEAD."""
        from workro.vm_writer_cmd import build_vm_writer_tarball

        repo = self.root / name
        repo.mkdir()
        git_env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.fake_home),
            "TMPDIR": str(self.tmp_dir),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Workro Test",
            "GIT_AUTHOR_EMAIL": "workro-test.invalid",
            "GIT_COMMITTER_NAME": "Workro Test",
            "GIT_COMMITTER_EMAIL": "workro-test.invalid",
        }
        subprocess.run(["git", "init", "-q", str(repo)], env=git_env, check=True)
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("def answer():\n    return 41\n", encoding="utf-8")
        (repo / "tools").mkdir()
        stub = repo / "tools" / "stub_writer.py"
        stub.write_text(
            "from pathlib import Path\n"
            "p = Path('src/app.py')\n"
            "p.write_text(p.read_text(encoding='utf-8').replace('return 41', 'return 42'), encoding='utf-8')\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        if extra_files:
            for rel, (content, mode) in extra_files.items():
                dest = repo / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
                dest.chmod(mode)
        subprocess.run(["git", "-C", str(repo), "add", "-A"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "synthetic base"], env=git_env, check=True)
        base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], env=git_env, text=True).strip()
        tarball = self.root / f"{name}.tar.gz"
        self.assertTrue(build_vm_writer_tarball(repo, base_sha, tarball))
        return repo, tarball, base_sha

    def _acquire_handle(self) -> str:
        rc, doc, err = _run_shim_cli(["acquire"], env=self.env)
        self.assertEqual(rc, 0, (doc, err))
        assert doc is not None
        return doc["handle"]

    def _provider_actions(self) -> list[str]:
        return [c["argv"][1] for c in _read_provider_calls(self.p_state) if len(c["argv"]) >= 2]

    def _run_raw(self, argv: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(SHIM_PATH)] + argv,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def test_1_real_entry_writer_path_applies_patch_and_runs_suite_after_writer(self):
        repo, tarball, base_sha = self._build_synthetic_repo()
        handle = self._acquire_handle()
        marker = self.root / "suite-after-writer.marker"
        suite_cmd = (
            "python3 -I -B -c \"from pathlib import Path; "
            "assert 'return 42' in Path('src/app.py').read_text(encoding='utf-8'); "
            f"Path({str(marker)!r}).write_text('suite-ok', encoding='utf-8')\""
        )
        proc = self._run_raw([
            "run", handle,
            "--tarball", str(tarball),
            "--writer-cmd", "python3 -I -B tools/stub_writer.py",
            "--suite-cmd", suite_cmd,
            "--timeout", "30",
        ])
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["status"], "exited", doc)
        self.assertEqual(doc["exit_code"], 0, doc)
        self.assertTrue(marker.is_file(), "suite must have run after the writer")
        self.assertEqual(marker.read_text(encoding="utf-8"), "suite-ok")

        # Entry stdout payload must be exactly one JSON object with the patch.
        patch_doc = json.loads(doc["stdout"])
        self.assertEqual(set(patch_doc.keys()), {"patch_b64"})
        patch_b64 = patch_doc["patch_b64"]
        patch_bytes = base64.b64decode(patch_b64, validate=True)
        self.assertIn(b"return 41", patch_bytes)
        self.assertIn(b"return 42", patch_bytes)

        # Verify provider verbs included job-start and job-wait (and no job-kill).
        actions = self._provider_actions()
        self.assertIn("job-start", actions)
        self.assertIn("job-wait", actions)
        self.assertNotIn("job-kill", actions)

        # Apply the returned patch with git apply to a fresh copy of the base and verify the edit.
        fresh = self.root / "fresh-copy"
        git_env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.fake_home),
            "TMPDIR": str(self.tmp_dir),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        subprocess.run(["git", "clone", "-q", str(repo), str(fresh)], env=git_env, check=True)
        subprocess.run(["git", "-C", str(fresh), "checkout", "-q", "--detach", base_sha], env=git_env, check=True)
        apply_proc = subprocess.run(
            ["git", "-C", str(fresh), "apply", "-"],
            input=patch_bytes,
            capture_output=True,
            env=git_env,
        )
        self.assertEqual(apply_proc.returncode, 0, apply_proc.stderr)
        self.assertEqual((fresh / "src" / "app.py").read_text(encoding="utf-8"), "def answer():\n    return 42\n")

        # Also verify VMLeaseAdapter.run consumes the real entry output cleanly.
        adapter = VMLeaseAdapter(env=self.env, timeout=30.0, env_allowlist=KEYLESS_ENV_ALLOWLIST)
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)
        lease = adapter.acquire()
        self.assertEqual(lease.status, "leased")
        marker.unlink()
        run_res = adapter.run(
            lease,
            ["--tarball", str(tarball), "--writer-cmd", "python3 -I -B tools/stub_writer.py", "--suite-cmd", suite_cmd],
            suite_timeout=30,
        )
        self.assertEqual((run_res.status, run_res.exit_code), ("exited", 0), run_res)
        self.assertEqual(json.loads(run_res.stdout), {"patch_b64": patch_b64})
        self.assertTrue(marker.is_file())
        self.assertEqual(adapter.release(lease).status, "released")
        # Remote working tree must be cleaned up.
        self.assertEqual(list((self.p_state / "vm-tmp").iterdir()), [])

    def test_2_writer_exits_nonzero_reports_failure_no_patch_and_skips_suite(self):
        _, tarball, _ = self._build_synthetic_repo({
            "tools/fail_writer.py": (
                "from pathlib import Path; import sys\n"
                "Path('src/app.py').write_text('def answer():\\n    return 99\\n', encoding='utf-8')\n"
                "sys.stdout.write('{\"patch\": \"SHOULD_NOT_LEAK\"}\\n')\n"
                "sys.stderr.write('writer boom\\n')\n"
                "sys.exit(7)\n",
                0o755,
            ),
        })
        handle = self._acquire_handle()
        for propagate_rc in (False, True):
            with self.subTest(propagate_rc=propagate_rc):
                self.cfg["job_wait"] = {"propagate_rc": propagate_rc}
                self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
                marker = self.root / f"suite-should-not-run-{int(propagate_rc)}.marker"
                rc, doc, err = _run_shim_cli([
                    "run", handle,
                    "--tarball", str(tarball),
                    "--writer-cmd", "python3 -I -B tools/fail_writer.py",
                    "--suite-cmd", f"touch {marker}",
                    "--timeout", "30",
                ], env=self.env)
                self.assertEqual(rc, 0, (doc, err))
                assert doc is not None
                self.assertEqual(doc["status"], "exited", doc)
                self.assertEqual(doc["exit_code"], 7, doc)
                self.assertEqual(doc["stdout"], "", "no patch object may be printed when writer fails")
                self.assertNotIn("patch", doc)
                self.assertIn("writer boom", doc["stderr"])
                self.assertFalse(marker.exists(), "suite must not run when writer exits non-zero")
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    def test_3_suite_fails_after_successful_writer_reports_failure_and_no_patch(self):
        _, tarball, _ = self._build_synthetic_repo()
        handle = self._acquire_handle()
        marker = self.root / "suite-ran-and-failed.marker"
        suite_cmd = (
            "python3 -I -B -c \"from pathlib import Path; import sys; "
            "assert 'return 42' in Path('src/app.py').read_text(encoding='utf-8'); "
            f"Path({str(marker)!r}).write_text('checked', encoding='utf-8'); "
            "sys.stdout.write('suite failure detail\\n'); sys.exit(3)\""
        )
        rc, doc, err = _run_shim_cli([
            "run", handle,
            "--tarball", str(tarball),
            "--writer-cmd", "python3 -I -B tools/stub_writer.py",
            "--suite-cmd", suite_cmd,
            "--timeout", "30",
        ], env=self.env)
        self.assertEqual(rc, 0, (doc, err))
        assert doc is not None
        self.assertEqual(doc["status"], "exited", doc)
        self.assertEqual(doc["exit_code"], 3, doc)
        self.assertEqual(doc["stdout"], "", "no patch object may be printed when suite fails")
        self.assertNotIn("patch", doc)
        self.assertTrue(marker.is_file(), "suite must have run after successful writer")
        self.assertIn("suite failure detail", doc["stderr"])
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    def test_4_writer_exceeds_budget_calls_job_kill_reports_timeout_and_no_patch(self):
        ready = self.root / "hang-writer.ready"
        _, tarball, _ = self._build_synthetic_repo({
            "tools/hang_writer.sh": (
                "#!/bin/sh\n"
                f"printf '%s\\n' \"$$\" > {str(ready)!r}\n"
                "exec sleep 60\n",
                0o755,
            ),
        })
        handle = self._acquire_handle()
        suite_marker = self.root / "suite-after-timeout.marker"
        rc, doc, err = _run_shim_cli([
            "run", handle,
            "--tarball", str(tarball),
            "--writer-cmd", "./tools/hang_writer.sh",
            "--suite-cmd", f"touch {suite_marker}",
            "--timeout", "2",
        ], env=self.env, timeout=20.0)
        self.assertEqual(rc, 0, (doc, err))
        assert doc is not None
        self.assertEqual(doc["status"], "timeout", doc)
        self.assertTrue(doc["timed_out"], doc)
        self.assertEqual(doc["stdout"], "", "no patch object may be printed on timeout")
        self.assertNotIn("patch", doc)
        self.assertFalse(suite_marker.exists(), "suite must not run after writer timeout")

        actions = self._provider_actions()
        self.assertIn("job-start", actions)
        self.assertIn("job-wait", actions)
        self.assertIn("job-kill", actions, f"job-kill must be called on budget timeout; saw {actions}")

        # Verify the writer process itself was killed and remote tmp cleaned up.
        self.assertTrue(ready.is_file())
        writer_pid = int(ready.read_text(encoding="utf-8").strip())
        self.assertFalse(_pid_alive(writer_pid), "timed-out writer process must be dead after job-kill")
        self.assertEqual(list((self.p_state / "vm-tmp").iterdir()), [])
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    def test_5_writer_printing_to_stdout_does_not_corrupt_patch_object(self):
        _, tarball, _ = self._build_synthetic_repo({
            "tools/noisy_writer.py": (
                "from pathlib import Path; import sys\n"
                "sys.stdout.write('hello noisy stdout\\n')\n"
                "sys.stdout.write('{\"patch\": \"CORRUPTED_FAKE_PATCH\"}\\n')\n"
                "sys.stdout.write('not even json {{{\\n')\n"
                "sys.stderr.write('writer stderr line\\n')\n"
                "p = Path('src/app.py')\n"
                "p.write_text(p.read_text(encoding='utf-8').replace('return 41', 'return 42'), encoding='utf-8')\n",
                0o755,
            ),
        })
        handle = self._acquire_handle()
        proc = self._run_raw([
            "run", handle,
            "--tarball", str(tarball),
            "--writer-cmd", "python3 -I -B tools/noisy_writer.py",
            "--suite-cmd", "echo 'noisy suite stdout' && echo 'noisy suite stderr' >&2",
            "--timeout", "30",
        ])
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        # Outer entry stdout must be exactly one JSON object.
        outer_lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(outer_lines), 1, proc.stdout)
        doc = json.loads(proc.stdout)
        self.assertEqual((doc["status"], doc["exit_code"]), ("exited", 0), doc)

        # Inner run stdout must also be exactly one JSON object containing only the real patch.
        inner_lines = [line for line in doc["stdout"].splitlines() if line.strip()]
        self.assertEqual(len(inner_lines), 1, doc["stdout"])
        patch_doc = json.loads(doc["stdout"])
        self.assertEqual(set(patch_doc.keys()), {"patch_b64"})
        self.assertNotIn("CORRUPTED_FAKE_PATCH", doc["stdout"])
        self.assertNotIn("hello noisy stdout", doc["stdout"])
        self.assertNotIn("noisy suite stdout", doc["stdout"])
        noisy_patch = base64.b64decode(patch_doc["patch_b64"], validate=True)
        self.assertIn(b"return 42", noisy_patch)
        self.assertNotIn(b"CORRUPTED_FAKE_PATCH", noisy_patch)
        self.assertNotIn(b"hello noisy stdout", noisy_patch)
        self.assertIn("hello noisy stdout", doc["stderr"])
        self.assertIn("noisy suite stdout", doc["stderr"])
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    def test_6_no_writer_change_returns_empty_patch_only_if_suite_passed(self):
        _, tarball, _ = self._build_synthetic_repo()
        handle = self._acquire_handle()

        # Passing suite with no writer changes -> success with {"patch_b64": ""} (zero bytes).
        marker = self.root / "noop-suite.marker"
        rc_ok, doc_ok, err_ok = _run_shim_cli([
            "run", handle,
            "--tarball", str(tarball),
            "--writer-cmd", "true",
            "--suite-cmd", f"touch {marker}",
            "--timeout", "30",
        ], env=self.env)
        self.assertEqual(rc_ok, 0, (doc_ok, err_ok))
        assert doc_ok is not None
        self.assertEqual((doc_ok["status"], doc_ok["exit_code"]), ("exited", 0), doc_ok)
        self.assertEqual(json.loads(doc_ok["stdout"]), {"patch_b64": ""})
        self.assertEqual(base64.b64decode(json.loads(doc_ok["stdout"])["patch_b64"], validate=True), b"")
        self.assertTrue(marker.is_file())

        # Failing suite with no writer changes -> failure with no patch object.
        rc_fail, doc_fail, err_fail = _run_shim_cli([
            "run", handle,
            "--tarball", str(tarball),
            "--writer-cmd", "true",
            "--suite-cmd", "exit 4",
            "--timeout", "30",
        ], env=self.env)
        self.assertEqual(rc_fail, 0, (doc_fail, err_fail))
        assert doc_fail is not None
        self.assertEqual((doc_fail["status"], doc_fail["exit_code"]), ("exited", 4), doc_fail)
        self.assertEqual(doc_fail["stdout"], "")
        self.assertNotIn("patch", doc_fail)
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    def test_7_writer_cmd_with_vm_accept_or_empty_refused_with_invalid_writer_args(self):
        tarball = _make_tarball(self.root / "repo.tar")
        cases = (
            ("with_vm_accept", ["run", "h-1", "--tarball", str(tarball), "--vm-accept", "--writer-cmd", "true", "--timeout", "10"]),
            ("empty_value", ["run", "h-1", "--tarball", str(tarball), "--suite-cmd", "true", "--writer-cmd", "", "--timeout", "10"]),
            ("empty_equals", ["run", "h-1", "--tarball", str(tarball), "--suite-cmd", "true", "--writer-cmd=", "--timeout", "10"]),
            ("whitespace_only", ["run", "h-1", "--tarball", str(tarball), "--suite-cmd", "true", "--writer-cmd", "   ", "--timeout", "10"]),
        )
        for label, argv in cases:
            with self.subTest(case=label):
                rc, doc, _ = _run_shim_cli(argv, env=self.env)
                self.assertEqual(rc, 2, doc)
                self.assertEqual(doc, {"status": "error", "error": "invalid_writer_args"})
        self.assertEqual(_read_provider_calls(self.p_state), [], "refused writer args must make zero provider calls")

    def test_8_gitattributes_minus_diff_still_exports_applicable_unified_patch(self):
        handle = self._acquire_handle()
        git_env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.fake_home),
            "TMPDIR": str(self.tmp_dir),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        cases = (
            ("minus_diff", {".gitattributes": ("src/app.py -diff\n", 0o644)}),
            ("binary_macro", {".gitattributes": ("*.py binary\n", 0o644)}),
            ("nested_gitattributes", {"src/.gitattributes": ("app.py -diff\n", 0o644)}),
        )
        for label, extra in cases:
            with self.subTest(case=label):
                repo, tarball, base_sha = self._build_synthetic_repo(extra, name=f"repo-{label}")
                proc = self._run_raw([
                    "run", handle,
                    "--tarball", str(tarball),
                    "--writer-cmd", "python3 -I -B tools/stub_writer.py",
                    "--suite-cmd", "grep -q 'return 42' src/app.py",
                    "--timeout", "30",
                ])
                self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
                doc = json.loads(proc.stdout)
                self.assertEqual((doc["status"], doc["exit_code"]), ("exited", 0), doc)
                patch_doc = json.loads(doc["stdout"])
                self.assertEqual(set(patch_doc.keys()), {"patch_b64"})
                patch_bytes = base64.b64decode(patch_doc["patch_b64"], validate=True)
                self.assertNotIn(b"Binary files", patch_bytes)
                self.assertIn(b"-    return 41", patch_bytes)
                self.assertIn(b"+    return 42", patch_bytes)

                fresh = self.root / f"fresh-{label}"
                subprocess.run(["git", "clone", "-q", str(repo), str(fresh)], env=git_env, check=True)
                subprocess.run(["git", "-C", str(fresh), "checkout", "-q", "--detach", base_sha], env=git_env, check=True)
                check_proc = subprocess.run(
                    ["git", "-C", str(fresh), "apply", "--check", "-"],
                    input=patch_bytes,
                    capture_output=True,
                    env=git_env,
                )
                self.assertEqual(check_proc.returncode, 0, check_proc.stderr)
                apply_proc = subprocess.run(
                    ["git", "-C", str(fresh), "apply", "-"],
                    input=patch_bytes,
                    capture_output=True,
                    env=git_env,
                )
                self.assertEqual(apply_proc.returncode, 0, apply_proc.stderr)
                self.assertEqual(
                    (fresh / "src" / "app.py").read_text(encoding="utf-8"),
                    "def answer():\n    return 42\n",
                )
                self.assertEqual(list((self.p_state / "vm-tmp").iterdir()), [])
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    _BINARY_WRITER = (
        "import os\n"
        "from pathlib import Path\n"
        "Path('assets').mkdir(exist_ok=True)\n"
        "Path('assets/blob.bin').write_bytes(b'A' * 8192 + bytes([0x00, 0xff]))\n"
        "Path('data').mkdir(exist_ok=True)\n"
        "Path('data/invalid.txt').write_bytes(bytes([0xc3, 0x28]))\n"
        "p = Path('src/app.py')\n"
        "p.write_text(p.read_text(encoding='utf-8').replace('return 41', 'return 42'), encoding='utf-8')\n"
        "os.chmod('scripts/run.sh', 0o755)\n"
        "os.rename('docs/old_name.txt', 'docs/new_name.txt')\n"
    )
    _BINARY_FIXTURE_FILES = {
        "tools/bin_writer.py": (_BINARY_WRITER, 0o644),
        "scripts/run.sh": ("#!/bin/sh\necho ok\n", 0o644),
        "docs/old_name.txt": ("".join(f"synthetic line {i}\n" for i in range(20)), 0o644),
    }

    def _tree_snapshot(self, tree: Path) -> dict[str, tuple[bytes, bool]]:
        snap = {}
        for path in sorted(tree.rglob("*")):
            rel = path.relative_to(tree)
            if rel.parts[0] == ".git" or not path.is_file():
                continue
            snap[rel.as_posix()] = (path.read_bytes(), bool(path.stat().st_mode & stat.S_IXUSR))
        return snap

    def _ls_files_stage(self, tree: Path, git_env: dict[str, str]) -> str:
        subprocess.run(["git", "-C", str(tree), "add", "-A"], env=git_env, check=True)
        return subprocess.check_output(["git", "-C", str(tree), "ls-files", "-s"], env=git_env).decode("ascii")

    def test_8b_binary_invalid_utf8_mode_and_rename_patch_b64_reproduces_writer_tree(self):
        repo, tarball, base_sha = self._build_synthetic_repo(self._BINARY_FIXTURE_FILES, name="repo-binary")
        handle = self._acquire_handle()
        proc = self._run_raw([
            "run", handle,
            "--tarball", str(tarball),
            "--writer-cmd", "python3 -I -B tools/bin_writer.py",
            "--suite-cmd", "test -x scripts/run.sh && test -f docs/new_name.txt",
            "--timeout", "30",
        ])
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        doc = json.loads(proc.stdout)
        self.assertEqual((doc["status"], doc["exit_code"]), ("exited", 0), doc)
        patch_doc = json.loads(doc["stdout"])
        self.assertEqual(set(patch_doc.keys()), {"patch_b64"})
        patch_bytes = base64.b64decode(patch_doc["patch_b64"], validate=True)
        # git produced the exact bytes: renames, mode change, full index and raw invalid UTF-8 survive.
        self.assertIn(b"rename from docs/old_name.txt", patch_bytes)
        self.assertIn(b"rename to docs/new_name.txt", patch_bytes)
        self.assertIn(b"new mode 100755", patch_bytes)
        self.assertIn(b"\xc3\x28", patch_bytes)
        self.assertNotIn("\ufffd".encode("utf-8"), patch_bytes)
        self.assertRegex(patch_bytes, rb"index [0-9a-f]{40}\.\.[0-9a-f]{40}")

        git_env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.fake_home),
            "TMPDIR": str(self.tmp_dir),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        # The writer's tree: the same deterministic writer run on a local checkout of the base.
        expected = self.root / "expected-binary"
        subprocess.run(["git", "clone", "-q", str(repo), str(expected)], env=git_env, check=True)
        subprocess.run(["git", "-C", str(expected), "checkout", "-q", "--detach", base_sha], env=git_env, check=True)
        subprocess.run(["python3", "-I", "-B", "tools/bin_writer.py"], cwd=expected, env=git_env, check=True)

        fresh = self.root / "fresh-binary"
        subprocess.run(["git", "clone", "-q", str(repo), str(fresh)], env=git_env, check=True)
        subprocess.run(["git", "-C", str(fresh), "checkout", "-q", "--detach", base_sha], env=git_env, check=True)
        apply_proc = subprocess.run(
            ["git", "-C", str(fresh), "apply", "-"], input=patch_bytes, capture_output=True, env=git_env,
        )
        self.assertEqual(apply_proc.returncode, 0, apply_proc.stderr)

        self.assertEqual(self._tree_snapshot(fresh), self._tree_snapshot(expected))
        self.assertEqual((fresh / "assets" / "blob.bin").read_bytes(), b"A" * 8192 + b"\x00\xff")
        self.assertEqual((fresh / "data" / "invalid.txt").read_bytes(), b"\xc3\x28")
        self.assertFalse((fresh / "docs" / "old_name.txt").exists())
        self.assertTrue(os.access(fresh / "scripts" / "run.sh", os.X_OK))
        self.assertEqual(self._ls_files_stage(fresh, git_env), self._ls_files_stage(expected, git_env))
        self.assertEqual(list((self.p_state / "vm-tmp").iterdir()), [])
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    def test_9_writer_exit_124_and_exit_2_with_propagate_rc_not_misclassified(self):
        _, tarball, _ = self._build_synthetic_repo()
        self.cfg["job_wait"] = {"propagate_rc": True}
        self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
        handle = self._acquire_handle()
        for code in (124, 2):
            with self.subTest(exit_code=code):
                before_calls = len(_read_provider_calls(self.p_state))
                marker = self.root / f"suite-skipped-exit-{code}.marker"
                rc, doc, err = _run_shim_cli([
                    "run", handle,
                    "--tarball", str(tarball),
                    "--writer-cmd", f"exit {code}",
                    "--suite-cmd", f"touch {marker}",
                    "--timeout", "10",
                ], env=self.env)
                self.assertEqual(rc, 0, (doc, err))
                assert doc is not None
                self.assertEqual(doc["status"], "exited", doc)
                self.assertEqual(doc["exit_code"], code, doc)
                self.assertFalse(doc["timed_out"], doc)
                self.assertEqual(doc["stdout"], "", "no patch object may be emitted on writer failure")
                self.assertNotIn("patch", doc)
                self.assertFalse(marker.exists(), "suite must not run after nonzero writer exit")
                new_actions = [
                    c["argv"][1]
                    for c in _read_provider_calls(self.p_state)[before_calls:]
                    if len(c["argv"]) >= 2
                ]
                self.assertNotIn("job-kill", new_actions, f"completed writer must not trigger job-kill: {new_actions}")
                self.assertEqual(list((self.p_state / "vm-tmp").iterdir()), [])
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    def test_10_signal_termination_cleans_up_vm_work_tree(self):
        _, tarball, _ = self._build_synthetic_repo()
        handle = self._acquire_handle()

        # 1) Real entry, writer terminates via SIGTERM -> killed(15), no patch, suite skipped, vm-tmp clean.
        with self.subTest(case="writer_sigterm"):
            marker = self.root / "suite-after-writer-sigterm.marker"
            rc, doc, err = _run_shim_cli([
                "run", handle,
                "--tarball", str(tarball),
                "--writer-cmd", "kill -TERM $$",
                "--suite-cmd", f"touch {marker}",
                "--timeout", "10",
            ], env=self.env)
            self.assertEqual(rc, 0, (doc, err))
            assert doc is not None
            self.assertEqual(doc["status"], "killed", doc)
            self.assertEqual(doc["signal"], signal.SIGTERM, doc)
            self.assertEqual(doc["stdout"], "")
            self.assertNotIn("patch", doc)
            self.assertFalse(marker.exists())
            self.assertEqual(list((self.p_state / "vm-tmp").iterdir()), [])

        # 2) Real entry, suite terminates via SIGTERM -> killed(15), no patch, vm-tmp clean.
        with self.subTest(case="suite_sigterm"):
            rc, doc, err = _run_shim_cli([
                "run", handle,
                "--tarball", str(tarball),
                "--writer-cmd", "python3 -I -B tools/stub_writer.py",
                "--suite-cmd", "kill -TERM $$",
                "--timeout", "10",
            ], env=self.env)
            self.assertEqual(rc, 0, (doc, err))
            assert doc is not None
            self.assertEqual(doc["status"], "killed", doc)
            self.assertEqual(doc["signal"], signal.SIGTERM, doc)
            self.assertEqual(doc["stdout"], "")
            self.assertNotIn("patch", doc)
            self.assertEqual(list((self.p_state / "vm-tmp").iterdir()), [])

        # 3) Direct finish wrapper check: cleans up its own workro-run root BEFORE self-signaling.
        with self.subTest(case="finish_wrapper_cleans_before_self_signal"):
            spec = importlib.util.spec_from_file_location("workro_keyless_entry_sig_mod", str(SHIM_PATH))
            mod = importlib.util.module_from_spec(spec)
            assert spec and spec.loader
            spec.loader.exec_module(mod)
            run_root = self.root / "workro-run-sig-direct"
            run_root.mkdir(mode=0o700)
            (run_root / "writer.log").write_text("fatal writer note\n", encoding="utf-8")
            (run_root / "writer.status.json").write_text(
                json.dumps({"status": "killed", "signal": int(signal.SIGTERM)}),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", mod._REMOTE_WRITER_FINISH_PY, str(run_root), "true", "1"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, -signal.SIGTERM)
            self.assertFalse(run_root.exists(), "finish wrapper must remove root before sending itself SIGTERM")
            self.assertIn("fatal writer note", proc.stderr)

        # 4) Host defensive cleanup when Phase 3 is externally killed (e.g. SIGKILL/OOM) without running finally.
        with self.subTest(case="host_defensive_cleanup_on_external_kill"):
            self.cfg["exec_json"]["kill_finish_without_running"] = int(signal.SIGKILL)
            self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
            try:
                rc, doc, err = _run_shim_cli([
                    "run", handle,
                    "--tarball", str(tarball),
                    "--writer-cmd", "true",
                    "--suite-cmd", "true",
                    "--timeout", "10",
                ], env=self.env)
            finally:
                self.cfg["exec_json"].pop("kill_finish_without_running", None)
                self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
            self.assertEqual(rc, 0, (doc, err))
            assert doc is not None
            self.assertEqual(doc["status"], "killed", doc)
            self.assertEqual(doc["signal"], int(signal.SIGKILL), doc)
            self.assertEqual(doc["stdout"], "")
            self.assertNotIn("patch", doc)
            self.assertEqual(list((self.p_state / "vm-tmp").iterdir()), [])

        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    def test_11_f1_job_wait_error_or_unreadable_status_kills_job_and_retains_claim(self):
        # F1a: job-wait returns rc 5 with {"status": "error"} for a writer that sleeps past the budget;
        # entry keeps job id, calls job-kill, result is not a plain exit, and a second run on the same
        # handle is refused until the claim is resolved.
        with self.subTest(case="job_wait_rc5_status_error"):
            ready = self.root / "f1-sleep.ready"
            _, tarball, _ = self._build_synthetic_repo({
                "tools/sleep_writer.sh": (
                    "#!/bin/sh\n"
                    f"printf '%s\\n' \"$$\" > {str(ready)!r}\n"
                    "exec sleep 60\n",
                    0o755,
                ),
            }, name="repo-f1-rc5")
            handle = self._acquire_handle()
            suite_marker = self.root / "f1-suite.marker"
            self.cfg["job_wait"] = {
                "rc": 5,
                "doc": {"status": "error"},
                "wait_for_file": str(ready),
            }
            self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
            rc, doc, err = _run_shim_cli([
                "run", handle,
                "--tarball", str(tarball),
                "--writer-cmd", "./tools/sleep_writer.sh",
                "--suite-cmd", f"touch {suite_marker}",
                "--timeout", "2",
            ], env=self.env, timeout=20.0)
            self.assertEqual(rc, 4, (doc, err))
            assert doc is not None
            self.assertNotEqual(doc.get("status"), "exited", f"job-wait error must not be a plain exit: {doc}")
            self.assertEqual(doc["status"], "error", doc)
            self.assertEqual(doc["error"], "job_wait_failed", doc)
            self.assertTrue(doc.get("ambiguous"), doc)
            self.assertEqual(doc.get("raw_rc"), 5, doc)
            self.assertNotIn("patch", doc)
            self.assertFalse(suite_marker.exists(), "suite must not run after job-wait error")

            actions = self._provider_actions()
            self.assertIn("job-start", actions)
            self.assertIn("job-wait", actions)
            self.assertIn("job-kill", actions, f"job-kill must be called after job-wait error; saw {actions}")
            self.assertTrue(ready.is_file())
            writer_pid = int(ready.read_text(encoding="utf-8").strip())
            self.assertFalse(_pid_alive(writer_pid), "sleeping writer must be dead after job-kill")

            # Lease run_claim must remain until resolved, refusing both a second run and release with 0 calls.
            self.assertEqual(len(_db_query(self.vm_state, "SELECT * FROM run_claim")), 1)
            calls_before = len(_read_provider_calls(self.p_state))
            rc2, doc2, _ = _run_shim_cli([
                "run", handle,
                "--tarball", str(tarball),
                "--writer-cmd", "true",
                "--suite-cmd", "true",
                "--timeout", "10",
            ], env=self.env)
            self.assertEqual(rc2, 4, doc2)
            assert doc2 is not None
            self.assertEqual(doc2["status"], "error", doc2)
            self.assertEqual(doc2["error"], "prior_run_teardown_blocked", doc2)
            self.assertTrue(doc2.get("ambiguous"), doc2)
            rc_rel_blk, doc_rel_blk, _ = _run_shim_cli(["release", handle], env=self.env)
            self.assertEqual(rc_rel_blk, 5, doc_rel_blk)
            assert doc_rel_blk is not None
            self.assertEqual(doc_rel_blk["reason"], "run_teardown_blocked", doc_rel_blk)
            self.assertEqual(len(_read_provider_calls(self.p_state)), calls_before)

            # Once the claim is resolved and job-wait is healthy, run and release succeed again.
            _db_exec(self.vm_state, "DELETE FROM run_claim WHERE id = 1")
            self.cfg.pop("job_wait", None)
            self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
            rc_ok, doc_ok, err_ok = _run_shim_cli([
                "run", handle,
                "--tarball", str(tarball),
                "--writer-cmd", "true",
                "--suite-cmd", "true",
                "--timeout", "10",
            ], env=self.env)
            self.assertEqual(rc_ok, 0, (doc_ok, err_ok))
            self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

        # F1b: unreadable non-JSON job-wait status (even with rc 0) must still call job-kill and retain claim.
        with self.subTest(case="job_wait_unreadable_status"):
            ready = self.root / "f1-unreadable.ready"
            _, tarball, _ = self._build_synthetic_repo({
                "tools/sleep_writer_u.sh": (
                    "#!/bin/sh\n"
                    f"printf '%s\\n' \"$$\" > {str(ready)!r}\n"
                    "exec sleep 60\n",
                    0o755,
                ),
            }, name="repo-f1-unreadable")
            handle = self._acquire_handle()
            calls_start = len(_read_provider_calls(self.p_state))
            self.cfg["job_wait"] = {
                "rc": 0,
                "raw": "corrupted non-json status\n",
                "wait_for_file": str(ready),
            }
            self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
            rc, doc, err = _run_shim_cli([
                "run", handle,
                "--tarball", str(tarball),
                "--writer-cmd", "./tools/sleep_writer_u.sh",
                "--suite-cmd", "true",
                "--timeout", "2",
            ], env=self.env, timeout=20.0)
            self.assertEqual(rc, 4, (doc, err))
            assert doc is not None
            self.assertEqual(doc["status"], "error", doc)
            self.assertEqual(doc["error"], "job_wait_failed", doc)
            self.assertTrue(doc.get("ambiguous"), doc)
            new_actions = [
                c["argv"][1] for c in _read_provider_calls(self.p_state)[calls_start:] if len(c["argv"]) >= 2
            ]
            self.assertIn("job-kill", new_actions)
            self.assertEqual(len(_db_query(self.vm_state, "SELECT * FROM run_claim")), 1)
            rc2, doc2, _ = _run_shim_cli([
                "run", handle,
                "--tarball", str(tarball),
                "--writer-cmd", "true",
                "--suite-cmd", "true",
                "--timeout", "10",
            ], env=self.env)
            self.assertEqual(rc2, 4, doc2)
            assert doc2 is not None
            self.assertEqual(doc2["error"], "prior_run_teardown_blocked", doc2)
            _db_exec(self.vm_state, "DELETE FROM run_claim WHERE id = 1")
            self.cfg.pop("job_wait", None)
            self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
            self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

        # F1c: unconfirmed job-kill (both on budget timeout and on job-wait error) reports ambiguous
        # job_kill_unconfirmed and does not clear run_claim.
        for label, wait_cfg in (
            ("timeout_unconfirmed_kill", None),
            ("wait_err_unconfirmed_kill", {"rc": 5, "doc": {"status": "error"}}),
        ):
            with self.subTest(case=label):
                ready = self.root / f"f1-{label}.ready"
                _, tarball, _ = self._build_synthetic_repo({
                    "tools/sleep_writer_k.sh": (
                        "#!/bin/sh\n"
                        f"printf '%s\\n' \"$$\" > {str(ready)!r}\n"
                        "exec sleep 60\n",
                        0o755,
                    ),
                }, name=f"repo-f1-{label}")
                handle = self._acquire_handle()
                calls_start = len(_read_provider_calls(self.p_state))
                if wait_cfg is not None:
                    self.cfg["job_wait"] = {**wait_cfg, "wait_for_file": str(ready)}
                else:
                    self.cfg.pop("job_wait", None)
                self.cfg["job_kill"] = {"rc": 5, "doc": {"status": "error"}}
                self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
                try:
                    rc, doc, err = _run_shim_cli([
                        "run", handle,
                        "--tarball", str(tarball),
                        "--writer-cmd", "./tools/sleep_writer_k.sh",
                        "--suite-cmd", "true",
                        "--timeout", "2",
                    ], env=self.env, timeout=20.0)
                    self.assertEqual(rc, 4, (doc, err))
                    assert doc is not None
                    self.assertEqual(doc["status"], "error", doc)
                    self.assertEqual(doc["error"], "job_kill_unconfirmed", doc)
                    self.assertTrue(doc.get("ambiguous"), doc)
                    if wait_cfg is None:
                        self.assertTrue(doc.get("timed_out"), doc)
                    new_actions = [
                        c["argv"][1] for c in _read_provider_calls(self.p_state)[calls_start:] if len(c["argv"]) >= 2
                    ]
                    self.assertIn("job-kill", new_actions)
                    self.assertEqual(len(_db_query(self.vm_state, "SELECT * FROM run_claim")), 1)
                    rc2, doc2, _ = _run_shim_cli([
                        "run", handle,
                        "--tarball", str(tarball),
                        "--writer-cmd", "true",
                        "--suite-cmd", "true",
                        "--timeout", "10",
                    ], env=self.env)
                    self.assertEqual(rc2, 4, doc2)
                    assert doc2 is not None
                    self.assertEqual(doc2["error"], "prior_run_teardown_blocked", doc2)
                finally:
                    self._cleanup_any_jobs()
                    _db_exec(self.vm_state, "DELETE FROM run_claim WHERE id = 1")
                    self.cfg.pop("job_wait", None)
                    self.cfg.pop("job_kill", None)
                    self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
                    self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    def test_12_f2_cleanup_http_429_persists_cooldown_and_quiet_stop_for_release(self):
        # F2a: writer sleep 10, timeout 2, exec_json returns rc 4 with http_status 429 and retry_after 120
        # after job-wait is logged (i.e. during cleanup after job-kill); cooldown + quiet_stop persist
        # before run returns, so the following release makes zero provider calls.
        with self.subTest(case="cleanup_exec_json_429_after_job_kill"):
            _, tarball, _ = self._build_synthetic_repo(name="repo-f2-cleanup")
            handle = self._acquire_handle()
            self.cfg["exec_json"] = {
                "run_wrapper_locally": True,
                "after_action_override": {
                    "after_action": "job-wait",
                    "rc": 4,
                    "doc": {"status": "error", "http_status": 429, "retry_after": 120},
                },
            }
            self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
            rc, doc, err = _run_shim_cli([
                "run", handle,
                "--tarball", str(tarball),
                "--writer-cmd", "sleep 10",
                "--suite-cmd", "true",
                "--timeout", "2",
            ], env=self.env, timeout=20.0)
            self.assertEqual(rc, 3, (doc, err))
            assert doc is not None
            self.assertEqual(doc["status"], "error", doc)
            self.assertEqual(doc["error"], "provider_cooldown_triggered", doc)
            self.assertEqual(doc["http_status"], 429, doc)
            self.assertTrue(doc.get("ambiguous"), doc)

            actions = self._provider_actions()
            self.assertIn("job-start", actions)
            self.assertIn("job-wait", actions)
            self.assertIn("job-kill", actions)
            # Cleanup exec-json ran after job-kill and triggered the 429.
            kill_idx = actions.index("job-kill")
            self.assertIn("exec-json", actions[kill_idx + 1:], actions)

            # Cooldown and quiet_stop must be persisted on the handle, identical to a main-run 429.
            cd_rows = _db_query(self.vm_state, "SELECT http_status, post_create, recorded_at_epoch, backoff_until_epoch, reason FROM cooldown")
            self.assertEqual(len(cd_rows), 1, cd_rows)
            self.assertEqual(cd_rows[0]["http_status"], 429)
            self.assertEqual(cd_rows[0]["post_create"], 1)
            self.assertGreaterEqual(cd_rows[0]["backoff_until_epoch"] - cd_rows[0]["recorded_at_epoch"], 120)
            slot_rows = _db_query(self.vm_state, "SELECT quiet_stop, quiet_stop_http_status FROM slot")
            self.assertEqual(slot_rows[0]["quiet_stop"], 1)
            self.assertEqual(slot_rows[0]["quiet_stop_http_status"], 429)
            self.assertEqual(_db_query(self.vm_state, "SELECT * FROM run_claim"), [])

            # Immediate release MUST make zero provider calls.
            calls_before_release = len(_read_provider_calls(self.p_state))
            rc_rel, doc_rel, err_rel = _run_shim_cli(["release", handle], env=self.env)
            self.assertEqual(rc_rel, 4, (doc_rel, err_rel))
            assert doc_rel is not None
            self.assertTrue(doc_rel.get("ambiguous"), doc_rel)
            self.assertEqual(doc_rel["http_status"], 429, doc_rel)
            self.assertEqual(doc_rel["reason"], "cooldown_active", doc_rel)
            self.assertEqual(
                len(_read_provider_calls(self.p_state)),
                calls_before_release,
                "release after cleanup 429 must make zero provider calls",
            )
            # And a subsequent run also makes zero provider calls.
            rc_run2, doc_run2, _ = _run_shim_cli([
                "run", handle,
                "--tarball", str(tarball),
                "--writer-cmd", "true",
                "--suite-cmd", "true",
                "--timeout", "10",
            ], env=self.env)
            self.assertEqual(rc_run2, 3, doc_run2)
            self.assertEqual(len(_read_provider_calls(self.p_state)), calls_before_release)

        # F2b: HTTP 429 on job-kill itself also persists cooldown + quiet_stop and skips cleanup & release delete.
        with self.subTest(case="job_kill_429_skips_cleanup_and_release"):
            with config_test_dir() as tmp2:
                root2 = Path(os.path.realpath(tmp2))
                cfg2 = _default_provider_cfg()
                cfg2["exec_json"] = {"run_wrapper_locally": True}
                cfg2["job_kill"] = {"rc": 4, "doc": {"status": "error", "http_status": 429, "retry_after": 120}}
                prov2, _, p_state2 = _write_fake_provider(root2, cfg2)
                vm_state2 = root2 / "vm-state"
                home2 = root2 / "home"
                home2.mkdir(mode=0o700)
                tmp_dir2 = root2 / "tmp"
                tmp_dir2.mkdir(mode=0o700)
                env2 = {
                    "PATH": os.environ.get("PATH", os.defpath),
                    "PROVIDER_CMD": str(prov2),
                    **_repo_env(root2),
                    "VM_STATE": str(vm_state2),
                    "TMPDIR": str(tmp_dir2),
                    "HOME": str(home2),
                    "LANG": "C",
                    "LC_ALL": "C",
                }
                _, tarball, _ = self._build_synthetic_repo(name="repo-f2-jobkill")
                rc_acq, acq, _ = _run_shim_cli(["acquire"], env=env2)
                self.assertEqual(rc_acq, 0, acq)
                assert acq is not None
                handle2 = acq["handle"]
                try:
                    rc, doc, err = _run_shim_cli([
                        "run", handle2,
                        "--tarball", str(tarball),
                        "--writer-cmd", "sleep 10",
                        "--suite-cmd", "true",
                        "--timeout", "2",
                    ], env=env2, timeout=20.0)
                    self.assertEqual(rc, 3, (doc, err))
                    assert doc is not None
                    self.assertEqual(doc["error"], "provider_cooldown_triggered", doc)
                    self.assertEqual(doc["http_status"], 429, doc)
                    actions2 = [c["argv"][1] for c in _read_provider_calls(p_state2) if len(c["argv"]) >= 2]
                    kill_idx = actions2.index("job-kill")
                    self.assertEqual(actions2[kill_idx + 1:], [], f"no provider call may follow job-kill 429: {actions2}")
                    self.assertEqual(_db_query(vm_state2, "SELECT quiet_stop FROM slot")[0]["quiet_stop"], 1)
                    calls_before_rel2 = len(_read_provider_calls(p_state2))
                    rc_rel2, doc_rel2, _ = _run_shim_cli(["release", handle2], env=env2)
                    self.assertEqual(rc_rel2, 4, doc_rel2)
                    self.assertEqual(len(_read_provider_calls(p_state2)), calls_before_rel2)
                finally:
                    jobs_dir2 = p_state2 / "jobs"
                    if jobs_dir2.is_dir():
                        for mf in jobs_dir2.glob("*.meta.json"):
                            try:
                                os.killpg(int(json.loads(mf.read_text(encoding="utf-8"))["pgid"]), signal.SIGKILL)
                            except (OSError, ValueError, KeyError):
                                pass

        # F2c: HTTP 429 during cleanup after a job-start failure also persists cooldown + quiet_stop.
        with self.subTest(case="cleanup_429_after_job_start_failure"):
            with config_test_dir() as tmp3:
                root3 = Path(os.path.realpath(tmp3))
                cfg3 = _default_provider_cfg()
                cfg3["exec_json"] = {
                    "run_wrapper_locally": True,
                    "after_action_override": {
                        "after_action": "job-start",
                        "rc": 4,
                        "doc": {"status": "error", "http_status": 429, "retry_after": 120},
                    },
                }
                cfg3["job_start"] = {"rc": 5, "doc": {"status": "error"}}
                prov3, _, p_state3 = _write_fake_provider(root3, cfg3)
                vm_state3 = root3 / "vm-state"
                home3 = root3 / "home"
                home3.mkdir(mode=0o700)
                tmp_dir3 = root3 / "tmp"
                tmp_dir3.mkdir(mode=0o700)
                env3 = {
                    "PATH": os.environ.get("PATH", os.defpath),
                    "PROVIDER_CMD": str(prov3),
                    **_repo_env(root3),
                    "VM_STATE": str(vm_state3),
                    "TMPDIR": str(tmp_dir3),
                    "HOME": str(home3),
                    "LANG": "C",
                    "LC_ALL": "C",
                }
                _, tarball, _ = self._build_synthetic_repo(name="repo-f2-jobstart")
                rc_acq, acq, _ = _run_shim_cli(["acquire"], env=env3)
                self.assertEqual(rc_acq, 0, acq)
                assert acq is not None
                handle3 = acq["handle"]
                rc, doc, err = _run_shim_cli([
                    "run", handle3,
                    "--tarball", str(tarball),
                    "--writer-cmd", "true",
                    "--suite-cmd", "true",
                    "--timeout", "10",
                ], env=env3, timeout=20.0)
                self.assertEqual(rc, 3, (doc, err))
                assert doc is not None
                self.assertEqual(doc["error"], "provider_cooldown_triggered", doc)
                self.assertEqual(doc["http_status"], 429, doc)
                self.assertEqual(_db_query(vm_state3, "SELECT quiet_stop FROM slot")[0]["quiet_stop"], 1)
                calls_before_rel3 = len(_read_provider_calls(p_state3))
                rc_rel3, doc_rel3, _ = _run_shim_cli(["release", handle3], env=env3)
                self.assertEqual(rc_rel3, 4, doc_rel3)
                self.assertEqual(len(_read_provider_calls(p_state3)), calls_before_rel3)


class WriterJobProofTests(unittest.TestCase):
    """The run claim is released only after job-wait proves the writer job ended.

    Each writer records its PID in a marker file so the tests can check whether it still runs.
    """

    setUp = WriterModeTests.setUp
    _cleanup_any_jobs = WriterModeTests._cleanup_any_jobs
    _build_synthetic_repo = WriterModeTests._build_synthetic_repo
    _acquire_handle = WriterModeTests._acquire_handle
    _provider_actions = WriterModeTests._provider_actions
    _run_raw = WriterModeTests._run_raw

    def _set_cfg(self, **updates):
        for key, value in updates.items():
            if value is None:
                self.cfg.pop(key, None)
            else:
                self.cfg[key] = value
        self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")

    def _sleep_writer(self, name: str) -> tuple[Path, Path]:
        marker = self.root / f"{name}.pid"
        _, tarball, _ = self._build_synthetic_repo({
            "tools/sleep_writer.sh": (
                "#!/bin/sh\n"
                f"printf '%s\\n' \"$$\" > {str(marker)!r}\n"
                "exec sleep 60\n",
                0o755,
            ),
        }, name=f"repo-{name}")
        return marker, tarball

    def _run(self, handle: str, tarball: Path, writer: str, timeout_s: str) -> tuple[int, dict]:
        rc, doc, err = _run_shim_cli([
            "run", handle,
            "--tarball", str(tarball),
            "--writer-cmd", writer,
            "--suite-cmd", "true",
            "--timeout", timeout_s,
        ], env=self.env, timeout=30.0)
        self.assertIsNotNone(doc, err)
        assert doc is not None
        return rc, doc

    def _claims(self) -> list[dict]:
        return _db_query(self.vm_state, "SELECT * FROM run_claim")

    def _writer_pid(self, marker: Path) -> int:
        _wait_for_file(marker)
        return int(marker.read_text(encoding="utf-8").strip())

    def _wait_pid_gone(self, pid: int, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while _pid_alive(pid):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
        return True

    def _assert_second_run_refused(self, handle: str, tarball: Path, error: str, rc_expected: int) -> None:
        calls_before = len(_read_provider_calls(self.p_state))
        rc2, doc2 = self._run(handle, tarball, "true", "10")
        self.assertEqual(rc2, rc_expected, doc2)
        self.assertEqual(doc2["error"], error, doc2)
        self.assertEqual(len(_read_provider_calls(self.p_state)), calls_before)

    def test_1_wrong_job_id_on_job_wait_is_not_proof_of_end(self):
        marker, tarball = self._sleep_writer("wrong-id")
        handle = self._acquire_handle()
        # job-wait answers "exited 0" for another job; job-kill is acknowledged but kills nothing.
        self._set_cfg(
            job_wait={
                "rc": 0,
                "doc": {"status": "exited", "exit_code": 0, "job_id": "job-someone-else-1"},
                "wait_for_file": str(marker),
            },
            job_kill={"rc": 0, "doc": {"status": "killed"}},
        )
        rc, doc = self._run(handle, tarball, "./tools/sleep_writer.sh", "3")
        self.assertEqual(rc, 4, doc)
        self.assertEqual(doc["status"], "error", doc)
        self.assertNotEqual(doc.get("exit_code"), 0, doc)
        self.assertTrue(doc["ambiguous"], doc)
        self.assertNotIn("patch", doc)

        actions = self._provider_actions()
        self.assertIn("job-kill", actions)
        # The kill is followed by a job-wait confirmation, which also fails the job-id check.
        self.assertIn("job-wait", actions[actions.index("job-kill") + 1:], actions)

        writer_pid = self._writer_pid(marker)
        self.assertTrue(_pid_alive(writer_pid), "fixture: writer must still run")
        self.assertEqual(len(self._claims()), 1, "claim must stay while the writer may run")
        self._assert_second_run_refused(handle, tarball, "prior_run_teardown_blocked", 4)
        rc_rel, doc_rel, _ = _run_shim_cli(["release", handle], env=self.env)
        self.assertEqual((rc_rel, doc_rel["reason"]), (5, "run_teardown_blocked"), doc_rel)

        self._cleanup_any_jobs()
        self.assertTrue(self._wait_pid_gone(writer_pid))
        _db_exec(self.vm_state, "DELETE FROM run_claim WHERE id = 1")
        self._set_cfg(job_wait=None, job_kill=None)
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    def test_2_http_429_on_job_kill_persists_cooldown_and_keeps_claim(self):
        marker, tarball = self._sleep_writer("kill-429")
        handle = self._acquire_handle()
        self._set_cfg(
            job_wait={"rc": 5, "doc": {"status": "error"}, "wait_for_file": str(marker)},
            job_kill={"rc": 4, "doc": {"status": "error", "http_status": 429, "retry_after": 120}},
        )
        rc, doc = self._run(handle, tarball, "./tools/sleep_writer.sh", "2")
        self.assertEqual(rc, 3, doc)
        self.assertEqual(doc["error"], "provider_cooldown_triggered", doc)
        self.assertEqual(doc["http_status"], 429, doc)
        self.assertTrue(doc["ambiguous"], doc)

        actions = self._provider_actions()
        self.assertEqual(actions[actions.index("job-kill") + 1:], [], actions)
        cd_rows = _db_query(self.vm_state, "SELECT http_status, recorded_at_epoch, backoff_until_epoch FROM cooldown")
        self.assertEqual(len(cd_rows), 1, cd_rows)
        self.assertEqual(cd_rows[0]["http_status"], 429)
        self.assertGreaterEqual(cd_rows[0]["backoff_until_epoch"] - cd_rows[0]["recorded_at_epoch"], 120)
        slot = _db_query(self.vm_state, "SELECT quiet_stop, quiet_stop_http_status FROM slot")[0]
        self.assertEqual((slot["quiet_stop"], slot["quiet_stop_http_status"]), (1, 429))

        writer_pid = self._writer_pid(marker)
        self.assertTrue(_pid_alive(writer_pid), "fixture: writer must still run after the 429 kill")
        self.assertEqual(len(self._claims()), 1, "a 429 must not clear the claim while the writer may run")
        self._assert_second_run_refused(handle, tarball, "cooldown_active", 3)

        self._cleanup_any_jobs()
        self.assertTrue(self._wait_pid_gone(writer_pid))

    def test_3_job_wait_error_kills_job_and_keeps_claim(self):
        marker, tarball = self._sleep_writer("wait-error")
        handle = self._acquire_handle()
        self._set_cfg(job_wait={"rc": 5, "doc": {"status": "error"}, "wait_for_file": str(marker)})
        rc, doc = self._run(handle, tarball, "./tools/sleep_writer.sh", "2")
        self.assertEqual(rc, 4, doc)
        self.assertNotEqual(doc["status"], "exited", doc)
        self.assertEqual(doc["error"], "job_wait_failed", doc)
        self.assertTrue(doc["ambiguous"], doc)

        actions = self._provider_actions()
        self.assertIn("job-kill", actions)
        self.assertIn("job-wait", actions[actions.index("job-kill") + 1:], actions)
        self.assertEqual(len(self._claims()), 1)
        self._assert_second_run_refused(handle, tarball, "prior_run_teardown_blocked", 4)

        # Resolving the claim lets the handle run and release again.
        self._cleanup_any_jobs()
        _db_exec(self.vm_state, "DELETE FROM run_claim WHERE id = 1")
        self._set_cfg(job_wait=None)
        rc_ok, doc_ok = self._run(handle, tarball, "true", "10")
        self.assertEqual(rc_ok, 0, doc_ok)
        self.assertEqual(self._claims(), [])
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    def test_4_http_429_during_cleanup_after_confirmed_kill(self):
        marker, tarball = self._sleep_writer("cleanup-429")
        handle = self._acquire_handle()
        self._set_cfg(exec_json={
            "run_wrapper_locally": True,
            "after_action_override": {
                "after_action": "job-wait",
                "rc": 4,
                "doc": {"status": "error", "http_status": 429, "retry_after": 120},
            },
        })
        rc, doc = self._run(handle, tarball, "./tools/sleep_writer.sh", "2")
        self.assertEqual(rc, 3, doc)
        self.assertEqual(doc["error"], "provider_cooldown_triggered", doc)
        self.assertEqual(doc["http_status"], 429, doc)

        actions = self._provider_actions()
        kill_idx = actions.index("job-kill")
        self.assertEqual(actions[kill_idx + 1:], ["job-wait", "exec-json"], actions)
        cd_rows = _db_query(self.vm_state, "SELECT http_status, recorded_at_epoch, backoff_until_epoch FROM cooldown")
        self.assertEqual(len(cd_rows), 1, cd_rows)
        self.assertGreaterEqual(cd_rows[0]["backoff_until_epoch"] - cd_rows[0]["recorded_at_epoch"], 120)
        self.assertEqual(_db_query(self.vm_state, "SELECT quiet_stop FROM slot")[0]["quiet_stop"], 1)
        # The kill was confirmed by job-wait, so the writer is proven ended and the claim released.
        self.assertTrue(self._wait_pid_gone(self._writer_pid(marker)))
        self.assertEqual(self._claims(), [])

        calls_before = len(_read_provider_calls(self.p_state))
        rc_rel, doc_rel, _ = _run_shim_cli(["release", handle], env=self.env)
        self.assertEqual(rc_rel, 4, doc_rel)
        self.assertEqual(doc_rel["reason"], "cooldown_active", doc_rel)
        self.assertEqual(len(_read_provider_calls(self.p_state)), calls_before)

    def _pid_running(self, pid: int) -> bool:
        # A zombie has ended; it only waits for a parent that may never reap it.
        try:
            data = Path(f"/proc/{pid}/stat").read_bytes()
        except OSError:
            return _pid_alive(pid)
        return data[data.rindex(b")") + 2:].split()[0] not in (b"Z", b"X")

    def _wait_not_running(self, pid: int, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while self._pid_running(pid):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
        return True

    def test_5_writer_signalling_its_wrapper_cleans_tree_and_releases_proven_claim(self):
        _, tarball, _ = self._build_synthetic_repo(name="repo-sig-wrapper")
        handle = self._acquire_handle()
        for label, writer_fmt in (
            ("exec_sleep", "printf '%s\\n' \"$$\" > {m}; kill -TERM \"$PPID\"; exec sleep 30"),
            # A background child of the writer must not outlive the wrapper's SIGTERM either.
            ("background_child", "sleep 30 & printf '%s\\n' \"$!\" > {m}; kill -TERM \"$PPID\"; wait"),
        ):
            with self.subTest(case=label):
                marker = self.root / f"sig-wrapper-{label}.pid"
                calls_start = len(_read_provider_calls(self.p_state))
                rc, doc = self._run(handle, tarball, writer_fmt.format(m=shlex.quote(str(marker))), "10")
                writer_pid = self._writer_pid(marker)
                # The wrapper killed every descendant before it wrote the exit sentinel.
                self.assertFalse(self._pid_running(writer_pid), "writer process must be gone when run returns")
                self.assertEqual(rc, 0, doc)
                self.assertEqual((doc["status"], doc["signal"], doc["ambiguous"]), ("killed", signal.SIGTERM, False), doc)
                self.assertEqual(doc["stdout"], "", "no patch may be emitted for a signalled writer")
                new_actions = [c["argv"][1] for c in _read_provider_calls(self.p_state)[calls_start:]]
                self.assertIn("job-wait", new_actions)
                self.assertNotIn("job-kill", new_actions)
                self.assertEqual(list((self.p_state / "vm-tmp").iterdir()), [])
                # job-wait proved the job ended and the exit sentinel was read: the claim is released.
                self.assertEqual(self._claims(), [])
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    def test_7_missing_exit_sentinel_keeps_claim_while_writer_runs(self):
        # The writer leaves its process group (setsid) and SIGKILLs its wrapper, so no exit sentinel
        # is written while the writer goes on, out of reach of the wrapper's group kill.
        # job-wait proves the wrapper job ended, but without the sentinel the writer is not proven ended.
        marker = self.root / "no-sentinel.pid"
        _, tarball, _ = self._build_synthetic_repo(name="repo-no-sentinel")
        handle = self._acquire_handle()
        escape = (
            "import os, signal, sys, time\n"
            "os.setsid()\n"
            "open(sys.argv[1], 'w').write('%d\\n' % os.getpid())\n"
            "os.kill(os.getppid(), signal.SIGKILL)\n"
            "time.sleep(30)\n"
        )
        writer = (
            f"exec python3 -I -B -c {shlex.quote(escape)} {shlex.quote(str(marker))} >/dev/null 2>&1"
        )
        rc, doc = self._run(handle, tarball, writer, "10")
        self.assertEqual(rc, 4, doc)
        self.assertEqual((doc["status"], doc["error"], doc["ambiguous"]), ("error", "writer_status_unproven", True), doc)
        self.assertNotIn("exit_code", doc)
        actions = self._provider_actions()
        self.assertIn("job-wait", actions)
        self.assertEqual(list((self.p_state / "vm-tmp").iterdir()), [])

        writer_pid = self._writer_pid(marker)
        self.assertTrue(self._pid_running(writer_pid), "fixture: writer must still run")
        self.assertEqual(len(self._claims()), 1, "claim must stay while the writer may run")
        self._assert_second_run_refused(handle, tarball, "prior_run_teardown_blocked", 4)
        rc_rel, doc_rel, _ = _run_shim_cli(["release", handle], env=self.env)
        self.assertEqual((rc_rel, doc_rel["reason"]), (5, "run_teardown_blocked"), doc_rel)

        os.kill(writer_pid, signal.SIGKILL)
        self.assertTrue(self._wait_not_running(writer_pid))
        _db_exec(self.vm_state, "DELETE FROM run_claim WHERE id = 1")
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    def test_8_job_wait_and_exit_sentinel_disagreeing_keeps_claim(self):
        # job-wait reports this job exited 1 (rc 1) while the writer itself exits 0: the two proofs
        # disagree (or the sentinel is not written yet), so nothing is proven and the claim stays.
        marker = self.root / "disagree.pid"
        _, tarball, _ = self._build_synthetic_repo(name="repo-disagree")
        handle = self._acquire_handle()
        self._set_cfg(job_wait={
            "rc": 1,
            "doc": {"status": "exited", "exit_code": 1},
            "wait_for_file": str(marker),
        })
        rc, doc = self._run(handle, tarball, f"printf '%s\\n' \"$$\" > {shlex.quote(str(marker))}", "10")
        self.assertEqual(rc, 4, doc)
        self.assertEqual(doc["status"], "error", doc)
        self.assertIn(doc["error"], ("job_wait_failed", "writer_status_unproven"), doc)
        self.assertTrue(doc["ambiguous"], doc)
        self.assertEqual(doc.get("raw_rc"), 1, doc)
        self.assertNotIn("job-kill", self._provider_actions())
        self.assertEqual(len(self._claims()), 1)
        self._assert_second_run_refused(handle, tarball, "prior_run_teardown_blocked", 4)

        self._cleanup_any_jobs()
        _db_exec(self.vm_state, "DELETE FROM run_claim WHERE id = 1")
        self._set_cfg(job_wait=None)
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    def test_9_writer_background_child_is_ended_before_the_sentinel(self):
        # A writer that exits 0 but leaves a detached background child: the wrapper kills the child
        # before it writes the exit sentinel, so the claim is released only once nothing of the writer runs.
        marker = self.root / "bg-child.pid"
        _, tarball, _ = self._build_synthetic_repo(name="repo-bg-child")
        handle = self._acquire_handle()
        writer = f"sleep 30 >/dev/null 2>&1 & printf '%s\\n' \"$!\" > {shlex.quote(str(marker))}; exit 0"
        rc, doc = self._run(handle, tarball, writer, "20")
        writer_pid = self._writer_pid(marker)
        self.assertFalse(self._pid_running(writer_pid), "background child must be gone when run returns")
        self.assertEqual(rc, 0, doc)
        self.assertEqual((doc["status"], doc["exit_code"], doc["ambiguous"]), ("exited", 0, False), doc)
        self.assertEqual(json.loads(doc["stdout"]), {"patch_b64": ""}, doc)
        self.assertNotIn("job-kill", self._provider_actions())
        self.assertEqual(self._claims(), [])
        self.assertEqual(list((self.p_state / "vm-tmp").iterdir()), [])
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    _BG_PROBE_PY = (
        # A background child of the writer that keeps the writer's stdout open and records, while
        # it is still alive, whether the exit sentinel exists or the run claim is already gone.
        "import os, sqlite3, sys, time\n"
        "db, seen_path, pid_path = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "sentinel = os.path.abspath(os.path.join('..', 'writer.status.json'))\n"
        "with open(pid_path + '.tmp', 'w') as fh:\n"
        "    fh.write('%d\\n' % os.getpid())\n"
        "os.replace(pid_path + '.tmp', pid_path)\n"
        "while True:\n"
        "    seen = []\n"
        "    if os.path.exists(sentinel):\n"
        "        seen.append('sentinel')\n"
        "    try:\n"
        "        conn = sqlite3.connect(db, timeout=0.05)\n"
        "        try:\n"
        "            if conn.execute('SELECT COUNT(*) FROM run_claim').fetchone()[0] == 0:\n"
        "                seen.append('claim_released')\n"
        "        finally:\n"
        "            conn.close()\n"
        "    except sqlite3.Error:\n"
        "        pass\n"
        "    if seen:\n"
        "        with open(seen_path, 'a') as fh:\n"
        "            fh.write(' '.join(seen) + '\\n')\n"
        "    time.sleep(0.01)\n"
    )

    def _bg_probe_writer(self, name: str, tail: str) -> tuple[Path, Path, Path, str]:
        pid_path = self.root / f"{name}.pid"
        seen_path = self.root / f"{name}.seen"
        _, tarball, _ = self._build_synthetic_repo({
            "tools/bg_probe.py": (self._BG_PROBE_PY, 0o644),
        }, name=f"repo-{name}")
        db = self.vm_state / "vm-sessions" / "state.sqlite3"
        q = shlex.quote
        writer = (
            f"python3 -I -B tools/bg_probe.py {q(str(db))} {q(str(seen_path))} {q(str(pid_path))} & "
            f"while [ ! -s {q(str(pid_path))} ]; do sleep 0.01; done; {tail}"
        )
        return tarball, pid_path, seen_path, writer

    def test_10_f1_background_child_of_writer_ends_before_sentinel_and_claim_release(self):
        # The writer exits 0 and leaves a background child that still holds its stdout. The wrapper
        # ends the child through the writer's process group before it writes the exit sentinel, and
        # the claim is released only after that: the child never saw either while it was alive.
        tarball, pid_path, seen_path, writer = self._bg_probe_writer("f1-bg-exit0", "exit 0")
        handle = self._acquire_handle()
        rc, doc = self._run(handle, tarball, writer, "30")
        child_pid = self._writer_pid(pid_path)
        self.assertFalse(self._pid_running(child_pid), "background child must be gone when run returns")
        self.assertEqual(rc, 0, doc)
        self.assertEqual((doc["status"], doc["exit_code"], doc["ambiguous"]), ("exited", 0, False), doc)
        self.assertEqual(json.loads(doc["stdout"]), {"patch_b64": ""}, doc)
        self.assertFalse(seen_path.exists(), seen_path.read_text() if seen_path.exists() else "")
        self.assertNotIn("job-kill", self._provider_actions())
        self.assertEqual(self._claims(), [])
        self.assertEqual(list((self.p_state / "vm-tmp").iterdir()), [])
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    def test_11_f1_sigterm_to_wrapper_with_background_child_returns_killed_promptly(self):
        # The writer starts a background child, then SIGTERMs its wrapper. The wrapper ends the whole
        # group, proves it empty, and reports killed by SIGTERM well inside the run timeout.
        tarball, pid_path, seen_path, writer = self._bg_probe_writer(
            "f1-bg-sigterm", "kill -TERM \"$PPID\"; wait",
        )
        handle = self._acquire_handle()
        started = time.monotonic()
        rc, doc = self._run(handle, tarball, writer, "30")
        elapsed = time.monotonic() - started
        child_pid = self._writer_pid(pid_path)
        self.assertFalse(self._pid_running(child_pid), "background child must be gone when run returns")
        self.assertEqual(rc, 0, doc)
        self.assertEqual((doc["status"], doc["signal"], doc["ambiguous"]), ("killed", signal.SIGTERM, False), doc)
        self.assertEqual(doc["stdout"], "", "no patch may be emitted for a signalled writer")
        self.assertLess(elapsed, 15.0, "the wrapper must return promptly after SIGTERM, not at the timeout")
        self.assertFalse(seen_path.exists(), seen_path.read_text() if seen_path.exists() else "")
        actions = self._provider_actions()
        self.assertIn("job-wait", actions)
        self.assertNotIn("job-kill", actions)
        # Both proofs held (job-wait for this job id and the killed sentinel): the claim is released.
        self.assertEqual(self._claims(), [])
        self.assertEqual(list((self.p_state / "vm-tmp").iterdir()), [])
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)

    def test_6_normal_writer_is_proven_ended_and_patch_is_unchanged(self):
        marker = self.root / "normal.pid"
        repo, tarball, base_sha = self._build_synthetic_repo({
            "tools/pid_writer.py": (
                "import os\n"
                "from pathlib import Path\n"
                f"Path({str(marker)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
                "p = Path('src/app.py')\n"
                "p.write_text(p.read_text(encoding='utf-8').replace('return 41', 'return 42'), encoding='utf-8')\n"
                "Path('data').mkdir()\n"
                "Path('data/blob.bin').write_bytes(bytes(range(256)))\n",
                0o644,
            ),
        }, name="repo-normal")
        handle = self._acquire_handle()
        rc, doc = self._run(handle, tarball, "python3 -I -B tools/pid_writer.py", "30")
        self.assertEqual(rc, 0, doc)
        self.assertEqual((doc["status"], doc["exit_code"], doc["ambiguous"]), ("exited", 0, False), doc)
        actions = self._provider_actions()
        self.assertIn("job-wait", actions)
        self.assertNotIn("job-kill", actions)
        self.assertTrue(self._wait_pid_gone(self._writer_pid(marker)))
        self.assertEqual(self._claims(), [])

        # Byte-exact patch export from (a2): the same git diff run locally over the writer's tree.
        git_env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.fake_home),
            "TMPDIR": str(self.tmp_dir),
            "LANG": "C",
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        expected = self.root / "expected-normal"
        subprocess.run(["git", "clone", "-q", str(repo), str(expected)], env=git_env, check=True)
        subprocess.run(["git", "-C", str(expected), "checkout", "-q", "--detach", base_sha], env=git_env, check=True)
        subprocess.run(["python3", "-I", "-B", "tools/pid_writer.py"], cwd=expected, env=git_env, check=True)
        subprocess.run(["git", "-C", str(expected), "add", "-A"], env=git_env, check=True)
        expected_patch = subprocess.run(
            ["git", "-C", str(expected), "-c", "core.quotepath=off", "-c", "core.autocrlf=false",
             "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false",
             "diff", "--cached", "--binary", "--full-index", "-M",
             "--no-color", "--no-ext-diff", "--no-textconv", "HEAD", "--"],
            env=git_env, check=True, capture_output=True,
        ).stdout
        self.assertTrue(expected_patch)
        self.assertEqual(json.loads(doc["stdout"]), {"patch_b64": base64.b64encode(expected_patch).decode("ascii")})
        self.assertEqual(list((self.p_state / "vm-tmp").iterdir()), [])
        self.assertEqual(_run_shim_cli(["release", handle], env=self.env)[0], 0)


class WriterWrapperGroupTests(unittest.TestCase):
    """The remote writer wrapper, run directly: it ends the writer's process group with os.killpg
    and writes the exit sentinel only once the group is proven empty (no /proc, no prctl)."""

    _pid_running = WriterJobProofTests._pid_running

    def setUp(self):
        spec = importlib.util.spec_from_file_location("workro_keyless_entry_wrapper_mod", str(SHIM_PATH))
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        self.wrapper_py = mod._REMOTE_WRITER_RUN_PY
        self._tmp = config_test_dir()
        self.root = Path(self._tmp.__enter__())
        self.addCleanup(self._tmp.__exit__, None, None, None)
        self.run_root = self.root / "run"
        for d in ("work", "home", "tmp"):
            (self.run_root / d).mkdir(parents=True)
        self.bg_pid = self.root / "bg.pid"
        self.addCleanup(self._kill_bg)

    def _kill_bg(self):
        try:
            os.kill(int(self.bg_pid.read_text(encoding="utf-8").strip()), signal.SIGKILL)
        except (OSError, ValueError):
            pass

    def _start(self, writer: str) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", self.wrapper_py, str(self.run_root), writer],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def _bg_writer(self, tail: str) -> str:
        q = shlex.quote(str(self.bg_pid))
        return f"sleep 30 & printf '%s\\n' \"$!\" > {q}; {tail}"

    def _status(self):
        path = self.run_root / "writer.status.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def _wait_not_running(self, pid: int, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while self._pid_running(pid):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
        return True

    def test_background_sleep_of_exiting_writer_is_ended_before_the_sentinel(self):
        proc = self._start(self._bg_writer("exit 0"))
        self.assertEqual(proc.wait(timeout=30), 0)
        bg = int(self.bg_pid.read_text(encoding="utf-8").strip())
        self.assertFalse(self._pid_running(bg), "background sleep must be ended before the sentinel")
        self.assertEqual(self._status(), {"status": "exited", "exit_code": 0})

    def test_sigterm_to_wrapper_returns_killed_promptly_and_ends_background_sleep(self):
        started = time.monotonic()
        proc = self._start(self._bg_writer("kill -TERM \"$PPID\"; wait"))
        self.assertEqual(proc.wait(timeout=30), 128 + signal.SIGTERM)
        self.assertLess(time.monotonic() - started, 15.0)
        bg = int(self.bg_pid.read_text(encoding="utf-8").strip())
        self.assertFalse(self._pid_running(bg), "background sleep must be ended before the sentinel")
        self.assertEqual(self._status(), {"status": "killed", "signal": int(signal.SIGTERM)})

    def test_sigkilled_wrapper_leaves_no_sentinel_and_its_group_is_still_ended(self):
        # A wrapper killed outright (e.g. by job-kill) cannot prove anything: no sentinel is written.
        # The watcher in the writer's group sees the wrapper go and ends the group on its own.
        proc = self._start(self._bg_writer("kill -KILL \"$PPID\"; wait"))
        self.assertEqual(proc.wait(timeout=30), -signal.SIGKILL)
        _wait_for_file(self.bg_pid)
        bg = int(self.bg_pid.read_text(encoding="utf-8").strip())
        self.assertTrue(self._wait_not_running(bg, 10.0), "writer group must end when its wrapper is killed")
        self.assertIsNone(self._status())


class WriterKeyCooldownRemovalTests(unittest.TestCase):
    """F2/A3: 429 cooldown paths after VM key write issue best-effort key removal before quiet stop."""

    def _run_gateway_429(self, *, stage_name: str, fail_removal: str = ""):
        from tests.test_vm_adapter import _write_writer_config

        with config_test_dir() as td:
            root = Path(os.path.realpath(td))
            vm_state = root / "vm-state"
            cfg_dir = root / "config"
            cfg_dir.mkdir(mode=0o700)
            tools = root / "tools"
            tools.mkdir(mode=0o700)
            cli = tools / "claude"
            cli.write_text(
                f"#!{sys.executable}\nimport sys\n"
                "if sys.argv[1:] == ['--version']:\n"
                "    print('fixture version 1')\n"
                "    sys.exit(0)\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            cli.chmod(0o700)
            prefix = hashlib.sha256(cli.read_bytes()).hexdigest()[:16]
            _write_writer_config(cfg_dir, prefix=prefix)

            p_cfg = _default_provider_cfg()
            p_cfg["exec_json"] = {"run_wrapper_locally": True}
            if stage_name == "key_write_429":
                p_cfg["exec_stdin"] = {
                    "rc": 3,
                    "doc": {"status": "error", "http_status": 429, "retry_after": 120},
                }
                override_after = "exec-stdin"
            elif stage_name == "job_start_429":
                p_cfg["job_start"] = {
                    "rc": 3,
                    "doc": {"status": "error", "http_status": 429, "retry_after": 120},
                }
                override_after = "job-start"
            else:
                raise AssertionError(stage_name)

            if fail_removal == "error":
                p_cfg["exec_json"]["after_action_override"] = {
                    "after_action": override_after,
                    "rc": 5,
                    "doc": {"status": "error", "error": "removal failed"},
                }
            elif fail_removal == "429":
                p_cfg["exec_json"]["after_action_override"] = {
                    "after_action": override_after,
                    "rc": 3,
                    "doc": {"status": "error", "http_status": 429, "retry_after": 60},
                }

            provider, _, p_state = _write_fake_provider(root, p_cfg)
            env = {
                **_repo_env(root),
                "PROVIDER_CMD": str(provider),
                "VM_STATE": str(vm_state),
                "WORKRO_CONFIG_DIR": str(cfg_dir),
                "PATH": str(tools) + os.pathsep + os.environ.get("PATH", os.defpath),
            }
            rc_acq, doc_acq, err_acq = _run_shim_cli(["acquire", "--vm-writer"], env=env)
            self.assertEqual(rc_acq, 0, (doc_acq, err_acq))
            handle = doc_acq["handle"]

            tar_path = _make_tarball(root / "repo.tar", {"app.py": b"print(1)\n"})
            spec_path = root / "writer.spec.txt"
            spec_path.write_text("synthetic task\n", encoding="utf-8")
            stage_parent = root / "workro-vm-writer-stage"
            stage_parent.mkdir(mode=0o700)
            stage_dir = stage_parent / "stage"
            stage_dir.mkdir(mode=0o700)
            (stage_dir / ".git").mkdir(mode=0o700)

            rc_run, doc_run, err_run = _run_shim_cli(
                [
                    "run", handle,
                    "--tarball", str(tar_path),
                    "--suite-cmd", "true",
                    "--timeout", "60",
                    "--max-turns", "40",
                    "--vm-writer",
                    "--writer-spec", str(spec_path),
                    "--writer-stage", str(stage_dir),
                ],
                env=env,
            )
            calls = _read_provider_calls(p_state)
            actions = [c["argv"][1] for c in calls if len(c["argv"]) > 1]
            cooldowns = _db_query(vm_state, "SELECT http_status, reason FROM cooldown")
            slots = _db_query(vm_state, "SELECT quiet_stop, quiet_stop_http_status FROM slot")
            claims = _db_query(vm_state, "SELECT * FROM run_claim")
            key_left = list((p_state / "vm-tmp").rglob("writer.key")) if (p_state / "vm-tmp").exists() else []
            key_mode_ok = (p_state / "key-mode-ok").exists()

            # Verify subsequent release stays quiet and makes zero provider calls.
            calls_before_rel = len(calls)
            rc_rel, doc_rel, _ = _run_shim_cli(["release", handle], env=env)
            calls_after_rel = _read_provider_calls(p_state)

            return {
                "rc_run": rc_run,
                "doc_run": doc_run,
                "err_run": err_run,
                "calls": calls,
                "actions": actions,
                "cooldowns": cooldowns,
                "slots": slots,
                "claims": claims,
                "key_left": key_left,
                "key_mode_ok": key_mode_ok,
                "rc_rel": rc_rel,
                "doc_rel": doc_rel,
                "release_added_calls": len(calls_after_rel) - calls_before_rel,
            }

    def test_key_write_429_removes_vm_key_before_quiet_stop(self):
        obs = self._run_gateway_429(stage_name="key_write_429")
        self.assertTrue(obs["key_mode_ok"])
        self.assertEqual(obs["rc_run"], 3, (obs["doc_run"], obs["err_run"]))
        self.assertEqual(obs["doc_run"]["error"], "provider_cooldown_triggered")
        self.assertEqual(obs["doc_run"]["http_status"], 429)
        self.assertNotIn("job-start", obs["actions"])
        self.assertEqual(obs["actions"][-2:], ["exec-stdin", "exec-json"], obs["actions"])
        self.assertIn("writer.key", obs["calls"][-1]["argv"][-1])
        self.assertEqual(obs["key_left"], [], "VM key file must be removed before quiet stop")
        self.assertEqual(obs["cooldowns"], [{"http_status": 429, "reason": "exec_cooldown"}])
        self.assertEqual(obs["slots"], [{"quiet_stop": 1, "quiet_stop_http_status": 429}])
        self.assertEqual(obs["claims"], [], "no writer job started before key_write_429")
        self.assertEqual(obs["release_added_calls"], 0)

    def test_job_start_429_removes_vm_key_before_quiet_stop(self):
        obs = self._run_gateway_429(stage_name="job_start_429")
        self.assertTrue(obs["key_mode_ok"])
        self.assertEqual(obs["rc_run"], 3, (obs["doc_run"], obs["err_run"]))
        self.assertEqual(obs["doc_run"]["error"], "provider_cooldown_triggered")
        self.assertEqual(obs["doc_run"]["http_status"], 429)
        self.assertEqual(obs["actions"][-3:], ["exec-stdin", "job-start", "exec-json"], obs["actions"])
        self.assertIn("writer.key", obs["calls"][-1]["argv"][-1])
        self.assertEqual(obs["key_left"], [], "VM key file must be removed before quiet stop")
        self.assertEqual(obs["cooldowns"], [{"http_status": 429, "reason": "job_start_cooldown"}])
        self.assertEqual(obs["slots"], [{"quiet_stop": 1, "quiet_stop_http_status": 429}])
        self.assertEqual(len(obs["claims"]), 1, "job_start_429 keeps claim because job start is unsettled")
        self.assertEqual(obs["release_added_calls"], 0)

    def test_failed_key_removal_still_ends_in_quiet_stop(self):
        for stage_name, expected_reason, expected_claims in (
            ("key_write_429", "exec_cooldown", 0),
            ("job_start_429", "job_start_cooldown", 1),
        ):
            for fail_mode in ("error", "429"):
                with self.subTest(stage=stage_name, fail_mode=fail_mode):
                    obs = self._run_gateway_429(stage_name=stage_name, fail_removal=fail_mode)
                    self.assertTrue(obs["key_mode_ok"])
                    self.assertEqual(obs["rc_run"], 3, (obs["doc_run"], obs["err_run"]))
                    self.assertEqual(obs["doc_run"]["error"], "provider_cooldown_triggered")
                    self.assertEqual(obs["doc_run"]["http_status"], 429)
                    self.assertEqual(obs["actions"][-1], "exec-json", obs["actions"])
                    self.assertIn("writer.key", obs["calls"][-1]["argv"][-1])
                    self.assertEqual(obs["cooldowns"], [{"http_status": 429, "reason": expected_reason}])
                    self.assertEqual(obs["slots"], [{"quiet_stop": 1, "quiet_stop_http_status": 429}])
                    self.assertEqual(len(obs["claims"]), expected_claims)
                    self.assertEqual(obs["release_added_calls"], 0)

    def test_acquire_refuses_key_shorter_than_min_key_bytes_before_provider_or_slot(self):
        from tests.test_vm_adapter import _write_writer_config

        for label, raw_key in (
            ("len-22-lf", (b"k" * 22) + b"\n"),
            ("len-23-raw", b"k" * 23),
            ("len-23-lf", (b"k" * 23) + b"\n"),
            ("len-23-crlf", (b"k" * 23) + b"\r\n"),
            ("len-47-raw", b"k" * 47),
            ("len-47-lf", (b"k" * 47) + b"\n"),
            ("len-47-crlf", (b"k" * 47) + b"\r\n"),
            ("leading-space", b" " + b"Z" * 23 + b"Y" * 24),
            ("trailing-space", b"k" * 48 + b" \n"),
            ("embedded-tab", b"k" * 24 + b"\t" + b"y" * 24),
            ("vertical-tab", b"k" * 24 + b"\v" + b"y" * 24),
            ("form-feed", b"k" * 24 + b"\f" + b"y" * 24),
        ):
            with self.subTest(case=label), config_test_dir() as td:
                root = Path(os.path.realpath(td))
                vm_state = root / "vm-state"
                cfg_dir = root / "config"
                cfg_dir.mkdir(mode=0o700)
                key_path = _write_writer_config(cfg_dir)
                key_path.write_bytes(raw_key)
                key_path.chmod(0o600)

                provider, _, p_state = _write_fake_provider(root, _default_provider_cfg())
                env = {
                    **_repo_env(root),
                    "PROVIDER_CMD": str(provider),
                    "VM_STATE": str(vm_state),
                    "WORKRO_CONFIG_DIR": str(cfg_dir),
                }
                rc_acq, doc_acq, err_acq = _run_shim_cli(["acquire", "--vm-writer"], env=env)
                self.assertEqual(rc_acq, 2, (doc_acq, err_acq))
                self.assertEqual(doc_acq, {"status": "denied", "reason": "vm_writer_key_invalid"})
                self.assertEqual(_read_provider_calls(p_state), [])
                self.assertFalse((vm_state / "vm-sessions" / "state.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
