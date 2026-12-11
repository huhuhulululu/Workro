#!/usr/bin/env python3
"""Keyless free-VM test-suite entry shim (Mode A, Python 3.9 stdlib only).

Implements `acquire`, `run`, `release`, and `reconcile` over an operator
provider command (`PROVIDER_CMD`) backed by a single SQLite WAL state database
and SEI CERT FIO02-C `dir_fd`-pinned path operations.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shlex
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

_REPO_SRC = str(Path(__file__).resolve().parents[2] / "src")
if _REPO_SRC not in sys.path:
    sys.path.insert(0, _REPO_SRC)

from workro.keyallow import _is_strict_command
from workro.schema import unique_object
from workro.vm_adapter import (
    DENY_HTTP_CODES,
    FORBIDDEN_LEGACY_KEY_VARS,
    MAX_OUTPUT_LIMIT,
    MAX_SUITE_TIMEOUT_S,
    MIN_SUITE_TIMEOUT_S,
    QUIET_HTTP_CODES,
    _kill_process_group,
    _parse_run_output,
    _run_proc_capped,
)

MAX_ACQUIRE_TIMEOUT_S = 120.0
DEFAULT_ACQUIRE_TIMEOUT_S = 90.0
MAX_DELETE_TIMEOUT_S = 120.0
DEFAULT_DELETE_TIMEOUT_S = 90.0
PUSH_TIMEOUT_CAP_S = 30.0
EXEC_OVERHEAD_S = 30.0
DEFAULT_MAX_RUNTIME_S = 1800
MIN_MAX_RUNTIME_S = 60
MAX_MAX_RUNTIME_S = 86400
MIN_429_BACKOFF_S = 300
MAX_RETRY_AFTER_S = 86400
MAX_DB_BUSY_MS = 5000
CONTROL_MAX_STDOUT_BYTES = 262144
MAX_TAR_BYTES = 256 * 1024 * 1024
MAX_TAR_MEMBERS = 50000
MAX_TAR_EXTRACT_BYTES = 1024 * 1024 * 1024

_PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_HANDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,95}$")
_VM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CORRELATION_ID_RE = re.compile(r"^workro-[0-9a-f]{32}$")
_DECIMAL_INT_RE = re.compile(r"^[0-9]+$")
_LOOPBACK_API_RE = re.compile(r"^http://(?:127\.0\.0\.1|localhost):([0-9]{1,5})(?:/[^\s\x00]*)?$")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_ACTIVE_PROVIDER_PROC: Optional[subprocess.Popen] = None

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS slot (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    handle TEXT NOT NULL UNIQUE,
    correlation_id TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL,
    account TEXT NOT NULL,
    vm_id TEXT,
    mode TEXT NOT NULL CHECK (mode = 'A'),
    state TEXT NOT NULL CHECK (state IN ('creating', 'leased', 'retained', 'releasing', 'reconciling')),
    owner_pid INTEGER NOT NULL,
    owner_token TEXT NOT NULL,
    created_at_epoch INTEGER NOT NULL,
    max_runtime_s INTEGER NOT NULL,
    correlation_key_supported INTEGER NOT NULL CHECK (correlation_key_supported IN (0, 1)),
    quiet_stop INTEGER NOT NULL DEFAULT 0 CHECK (quiet_stop IN (0, 1)),
    quiet_stop_http_status INTEGER,
    claim_pid INTEGER,
    claim_token TEXT
);
CREATE TABLE IF NOT EXISTS cooldown (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    provider TEXT NOT NULL,
    account TEXT,
    http_status INTEGER NOT NULL CHECK (http_status IN (401, 403, 429)),
    recorded_at_epoch INTEGER NOT NULL,
    backoff_until_epoch INTEGER,
    handle TEXT,
    post_create INTEGER NOT NULL CHECK (post_create IN (0, 1)),
    reason TEXT NOT NULL
);
"""

_REMOTE_EXTRACT_AND_RUN_PY = (
    "import os, shutil, signal, subprocess, sys, tarfile, tempfile\n"
    "tar_path, suite_cmd = sys.argv[1], sys.argv[2]\n"
    "if not hasattr(tarfile, 'data_filter'):\n"
    "    sys.stderr.write('tarfile data filter unavailable\\n'); sys.exit(125)\n"
    "root = tempfile.mkdtemp(prefix='workro-run-')\n"
    "work, empty_home, vm_tmp = (os.path.join(root, d) for d in ('work', 'home', 'tmp'))\n"
    "for d in (work, empty_home, vm_tmp): os.makedirs(d, mode=0o700)\n"
    "try:\n"
    "    with tarfile.open(tar_path, 'r:*') as tf:\n"
    "        count, total = 0, 0\n"
    "        for m in tf:\n"
    "            count += 1\n"
    "            if count > 50000 or m.size < 0 or m.issym() or m.islnk() or m.isdev() or m.isfifo():\n"
    "                sys.stderr.write('unsafe tar member\\n'); sys.exit(125)\n"
    "            total += m.size\n"
    "            if total > 1073741824:\n"
    "                sys.stderr.write('tar size limit exceeded\\n'); sys.exit(125)\n"
    "            tf.extract(m, path=work, filter='data')\n"
    "    rc = subprocess.run(\n"
    "        ['env', '-i', 'PATH=/usr/local/bin:/usr/bin:/bin', 'HOME=' + empty_home,\n"
    "         'LANG=C', 'TMPDIR=' + vm_tmp, 'sh', '-c', suite_cmd], cwd=work\n"
    "    ).returncode\n"
    "finally:\n"
    "    shutil.rmtree(root, ignore_errors=True)\n"
    "    try: os.unlink(tar_path)\n"
    "    except OSError: pass\n"
    "if rc < 0:\n"
    "    sig = -rc\n"
    "    try: signal.signal(sig, signal.SIG_DFL)\n"
    "    except OSError: pass\n"
    "    os.kill(os.getpid(), sig)\n"
    "    sys.exit(128 + sig)\n"
    "sys.exit(rc)\n"
)


class _CliError(Exception):
    pass


class _JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _CliError(message)

    def exit(self, status: int = 0, message: Optional[str] = None) -> None:
        raise _CliError(message or "")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _has_ssh_path_component(raw: str) -> bool:
    norm = os.path.normpath(raw)
    return ".ssh" in Path(raw).parts or norm == "/etc/ssh" or norm.startswith("/etc/ssh/")


def _parse_int_range(raw: Optional[str], default: int, lo: int, hi: int) -> Optional[int]:
    if raw is None:
        return default
    if type(raw) is not str or not _DECIMAL_INT_RE.fullmatch(raw):
        return None
    val = int(raw)
    return val if lo <= val <= hi else None


def _emit(payload: Dict[str, Any], rc: int) -> int:
    data = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    if len(data) > MAX_OUTPUT_LIMIT:
        data = (json.dumps(
            {"status": "error", "truncated": True, "error": "output_overflow", "ambiguous": True},
            separators=(",", ":"), sort_keys=True,
        ) + "\n").encode("utf-8")
        rc = 4
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    return rc


def _is_pid_dead(pid: int) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError as exc:
        return exc.errno == errno.ESRCH


# --- SEI CERT FIO02-C: component-wise O_DIRECTORY | O_NOFOLLOW path operations ---

def _open_or_mkdir_at(parent_fd: int, name: str, *, create: bool) -> int:
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        if not create:
            raise
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        return os.open(name, _DIR_FLAGS, dir_fd=parent_fd)


def _open_dir_chain(raw_path: str, *, create_missing: bool, check_owner: bool) -> Tuple[int, Path]:
    if (type(raw_path) is not str or not raw_path or raw_path != raw_path.strip()
            or _has_control_chars(raw_path) or not os.path.isabs(raw_path)
            or ".." in Path(raw_path).parts or _has_ssh_path_component(raw_path)):
        raise OSError("unsafe directory path")
    norm = os.path.normpath(raw_path)
    if norm == "/":
        raise OSError("root path rejected")
    parts = Path(norm).parts
    cur_fd = os.open(parts[0], _DIR_FLAGS)
    try:
        for comp in parts[1:]:
            nxt = _open_or_mkdir_at(cur_fd, comp, create=create_missing)
            os.close(cur_fd)
            cur_fd = nxt
        st = os.fstat(cur_fd)
        if not stat.S_ISDIR(st.st_mode) or (check_owner and st.st_uid != os.geteuid()):
            raise OSError("directory type/owner invalid")
        return cur_fd, Path(norm)
    except BaseException:
        os.close(cur_fd)
        raise


def _open_regular_nofollow(raw_path: str, *, require_exec: bool = False) -> Tuple[int, os.stat_result]:
    if (type(raw_path) is not str or not raw_path or raw_path != raw_path.strip()
            or _has_control_chars(raw_path) or not os.path.isabs(raw_path)
            or ".." in Path(raw_path).parts or _has_ssh_path_component(raw_path)):
        raise OSError("unsafe file path")
    norm = os.path.normpath(raw_path)
    parent, name = os.path.dirname(norm), os.path.basename(norm)
    if not name or name in (".", ".."):
        raise OSError("invalid file name")
    parent_fd = os.open("/", _DIR_FLAGS) if parent == "/" else _open_dir_chain(parent, create_missing=False, check_owner=False)[0]
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")
        if require_exec:
            if not os.path.samestat(st, os.lstat(norm)) or not os.access(norm, os.X_OK):
                raise OSError("file is not executable")
        return fd, st
    except BaseException:
        os.close(fd)
        raise


def _validate_provider_cmd(raw: Optional[str]) -> Optional[str]:
    if not _is_strict_command(raw) or _has_ssh_path_component(raw):
        return None
    try:
        fd, _ = _open_regular_nofollow(raw, require_exec=True)
        os.close(fd)
    except OSError:
        return None
    return raw


def _validate_provider_repo(raw: Optional[str]) -> Optional[str]:
    if (type(raw) is not str or not raw or raw != raw.strip() or _has_control_chars(raw)
            or ".." in Path(raw).parts or _has_ssh_path_component(raw)):
        return None
    return raw


def _open_sessions_dir(raw_state: Optional[str]) -> Tuple[int, Path]:
    state_fd, state_path = _open_dir_chain(raw_state or "", create_missing=True, check_owner=True)
    try:
        sess_fd = _open_or_mkdir_at(state_fd, "vm-sessions", create=True)
    finally:
        os.close(state_fd)
    try:
        st = os.fstat(sess_fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
            raise OSError("vm-sessions type/owner invalid")
        os.fchmod(sess_fd, 0o700)
        sess_path = state_path / "vm-sessions"
        if not os.path.samestat(st, os.lstat(sess_path)):
            raise OSError("vm-sessions replaced")
        return sess_fd, sess_path
    except BaseException:
        os.close(sess_fd)
        raise


def _remove_tree_at(parent_fd: int, name: str) -> None:
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise OSError("symlink rejected")
    if not stat.S_ISDIR(st.st_mode):
        os.unlink(name, dir_fd=parent_fd)
        return
    sub_fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    try:
        for entry in os.listdir(sub_fd):
            _remove_tree_at(sub_fd, entry)
    finally:
        os.close(sub_fd)
    os.rmdir(name, dir_fd=parent_fd)


def _wipe_run_tmp_at(sess_fd: int, handle: str) -> bool:
    try:
        st = os.stat("run_tmp", dir_fd=sess_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    try:
        rt_fd = os.open("run_tmp", _DIR_FLAGS, dir_fd=sess_fd)
    except OSError:
        return False
    try:
        _remove_tree_at(rt_fd, handle)
        return True
    except OSError:
        return False
    finally:
        os.close(rt_fd)


# --- SQLite WAL state store ---

def _validate_db_files(sess_fd: int, *, chmod_0600: bool = False) -> None:
    euid = os.geteuid()
    for fname in ("state.sqlite3", "state.sqlite3-wal", "state.sqlite3-shm"):
        try:
            fd = os.open(fname, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=sess_fd)
        except FileNotFoundError:
            continue
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != euid:
                raise OSError(f"invalid state db file: {fname}")
            if chmod_0600:
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)


def _open_state_db(sess_fd: int, sess_path: Path, deadline: float) -> sqlite3.Connection:
    _validate_db_files(sess_fd)
    try:
        db_fd = os.open("state.sqlite3", os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=sess_fd)
        try:
            os.fchmod(db_fd, 0o600)
        finally:
            os.close(db_fd)
    except FileExistsError:
        _validate_db_files(sess_fd, chmod_0600=True)
    if not os.path.samestat(os.fstat(sess_fd), os.lstat(sess_path)):
        raise OSError("vm-sessions replaced")

    rem_ms = min(MAX_DB_BUSY_MS, max(50, int((deadline - time.monotonic()) * 1000)))
    conn = sqlite3.connect(str(sess_path / "state.sqlite3"), timeout=rem_ms / 1000.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA busy_timeout = {rem_ms}")
        init_limit = min(deadline, time.monotonic() + 3.0)
        stmts = [s.strip() for s in _SCHEMA_SQL.strip().split(";") if s.strip()]
        while True:
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = FULL")
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for stmt in stmts:
                        conn.execute(stmt)
                    conn.execute("COMMIT")
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                break
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and time.monotonic() < init_limit:
                    time.sleep(0.02)
                    continue
                raise
        _validate_db_files(sess_fd, chmod_0600=True)
        return conn
    except BaseException:
        conn.close()
        raise


@contextmanager
def _tx(conn: sqlite3.Connection, deadline: float) -> Iterator[sqlite3.Connection]:
    rem_ms = min(MAX_DB_BUSY_MS, max(50, int((deadline - time.monotonic()) * 1000)))
    conn.execute(f"PRAGMA busy_timeout = {rem_ms}")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _cooldown_status_in_tx(conn: sqlite3.Connection) -> Tuple[str, Optional[int]]:
    row = conn.execute("SELECT http_status, backoff_until_epoch FROM cooldown WHERE id = 1").fetchone()
    if row is None:
        return "none", None
    code, until = row["http_status"], row["backoff_until_epoch"]
    if code in (401, 403) or until is None or time.time() < until:
        return "active", code
    return "expired", code


def _persist_cooldown_in_tx(
    conn: sqlite3.Connection, *, provider: str, account: Optional[str], http_status: int,
    handle: Optional[str], post_create: bool, reason: str, retry_after_s: Optional[int] = None,
) -> None:
    now = int(time.time())
    if http_status == 429:
        wait_s = max(MIN_429_BACKOFF_S, retry_after_s) if (type(retry_after_s) is int and 0 <= retry_after_s <= MAX_RETRY_AFTER_S) else MIN_429_BACKOFF_S
        backoff_until: Optional[int] = now + wait_s
    else:
        backoff_until = None
    eff_code = http_status
    existing = conn.execute("SELECT http_status, backoff_until_epoch FROM cooldown WHERE id = 1").fetchone()
    if existing is not None:
        if existing["http_status"] in (401, 403) and http_status == 429:
            eff_code, backoff_until = existing["http_status"], None
        elif existing["http_status"] == 429 and http_status == 429 and type(existing["backoff_until_epoch"]) is int and type(backoff_until) is int:
            backoff_until = max(existing["backoff_until_epoch"], backoff_until)
    conn.execute(
        """INSERT INTO cooldown (id, provider, account, http_status, recorded_at_epoch, backoff_until_epoch, handle, post_create, reason)
           VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET provider=excluded.provider, account=excluded.account,
             http_status=excluded.http_status, recorded_at_epoch=excluded.recorded_at_epoch,
             backoff_until_epoch=excluded.backoff_until_epoch, handle=excluded.handle,
             post_create=excluded.post_create, reason=excluded.reason""",
        (provider, account, eff_code, now, backoff_until, handle, int(bool(post_create)), reason),
    )
    if post_create and handle is not None:
        conn.execute("UPDATE slot SET quiet_stop = 1, quiet_stop_http_status = ? WHERE id = 1 AND handle = ?", (http_status, handle))


def _valid_slot_ids(row: sqlite3.Row) -> Optional[Tuple[str, str, str]]:
    pid, account, vm_id = row["provider"], row["account"], row["vm_id"]
    if (type(pid) is str and _PROVIDER_ID_RE.fullmatch(pid)
            and type(account) is str and _ACCOUNT_RE.fullmatch(account)
            and type(vm_id) is str and _VM_ID_RE.fullmatch(vm_id)):
        return pid, account, vm_id
    return None


# --- Provider environment & invocation ---

def _build_provider_env(extra: Optional[Dict[str, str]] = None) -> Tuple[Optional[Dict[str, str]], str]:
    raw_path = os.environ.get("PATH") or os.defpath
    env: Dict[str, str] = {"PATH": raw_path if ("\x00" not in raw_path) else os.defpath}
    for key in ("PROVIDER_REPO", "VM_STATE", "TMPDIR", "LANG", "LC_ALL"):
        val = os.environ.get(key)
        if type(val) is str and "\x00" not in val:
            env[key] = val
    test_mode = os.environ.get("WORKRO_VM_TEST_MODE")
    test_api = os.environ.get("VM_TEST_API")
    if test_api is not None and test_api != "":
        m = _LOOPBACK_API_RE.fullmatch(test_api)
        if test_mode != "1" or not m or not (1 <= int(m.group(1)) <= 65535):
            return None, "invalid_test_api"
        env["VM_TEST_API"] = test_api
        env["WORKRO_VM_TEST_MODE"] = "1"
    elif test_mode is not None and test_mode not in ("", "0", "1"):
        return None, "invalid_test_api"
    if extra:
        for k, v in extra.items():
            if type(v) is str and "\x00" not in v:
                env[k] = v
    return env, ""


def _set_active_provider(proc: Optional[subprocess.Popen]) -> None:
    global _ACTIVE_PROVIDER_PROC
    _ACTIVE_PROVIDER_PROC = proc


def _handle_term_signal(signum: int, _frame: Any) -> None:
    if _ACTIVE_PROVIDER_PROC is not None:
        _kill_process_group(_ACTIVE_PROVIDER_PROC, graceful_s=0.0)
    os._exit(128 + signum)


def _run_provider(
    argv: Sequence[str], *, deadline: float, cap_s: Optional[float] = None,
    max_stdout_bytes: int = CONTROL_MAX_STDOUT_BYTES, extra_env: Optional[Dict[str, str]] = None,
) -> Tuple[Optional[int], bytes, Optional[str]]:
    rem = deadline - time.monotonic()
    if rem <= 0:
        return None, b"", "provider_timeout"
    child_env, env_err = _build_provider_env(extra=extra_env)
    if child_env is None:
        return None, b"", env_err
    rc, out, _, fail = _run_proc_capped(
        argv, min(rem, cap_s) if cap_s is not None else rem, child_env, max_stdout_bytes,
        capture_stderr=False, on_spawn=_set_active_provider, graceful_kill_s=0.0,
    )
    return rc, (out or b""), ("provider_timeout" if fail == "outer_timeout" else fail)


def _parse_json_obj(raw: bytes) -> Optional[Dict[str, Any]]:
    try:
        text = raw.decode("utf-8", errors="strict").strip()
        doc = json.loads(text, object_pairs_hook=unique_object) if text else None
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return doc if type(doc) is dict else None


def _http_and_retry(doc: Optional[Dict[str, Any]]) -> Tuple[Optional[int], Optional[int]]:
    if not isinstance(doc, dict):
        return None, None
    hs, ra = doc.get("http_status"), doc.get("retry_after")
    return (hs if type(hs) is int else None), (ra if type(ra) is int and 0 <= ra <= MAX_RETRY_AFTER_S else None)


# --- Tarball streaming validation & fd-relative staging ---

@contextmanager
def _validated_staged_tarball(raw_path: str, sess_fd: int, sess_path: Path, deadline: float) -> Iterator[Optional[Path]]:
    stage_fd: Optional[int] = None
    staged_name: Optional[str] = None
    try:
        tar_fd, st = _open_regular_nofollow(raw_path, require_exec=False)
    except OSError:
        yield None
        return
    try:
        if st.st_size <= 0 or st.st_size > MAX_TAR_BYTES:
            yield None
            return
        with os.fdopen(tar_fd, "rb") as fh:
            tar_fd = -1
            try:
                with tarfile.open(fileobj=fh, mode="r:*") as tf:
                    count, total_bytes = 0, 0
                    for m in tf:
                        count += 1
                        if ((count & 0xFF) == 0 and time.monotonic() >= deadline) or count > MAX_TAR_MEMBERS:
                            yield None; return
                        if (m.issym() or m.islnk() or m.isdev() or m.isfifo()
                                or not (m.isreg() or m.isdir()) or m.size < 0
                                or not m.name or "\x00" in m.name or "\\" in m.name or m.name.startswith("/")
                                or any(p == ".." for p in PurePosixPath(m.name).parts)):
                            yield None; return
                        total_bytes += m.size
                        if total_bytes > MAX_TAR_EXTRACT_BYTES:
                            yield None; return
                    if count == 0:
                        yield None; return
            except (tarfile.TarError, OSError, EOFError, ValueError):
                yield None; return

            stage_fd = _open_or_mkdir_at(sess_fd, "stage", create=True)
            os.fchmod(stage_fd, 0o700)
            staged_name = f"tar-{os.getpid()}-{secrets.token_hex(8)}.tar"
            out_fd = os.open(staged_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=stage_fd)
            try:
                os.fchmod(out_fd, 0o600)
                with os.fdopen(out_fd, "wb") as out_fh:
                    out_fd = -1
                    fh.seek(0)
                    copied = 0
                    while True:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("staging deadline exceeded")
                        buf = fh.read(65536)
                        if not buf:
                            break
                        copied += len(buf)
                        if copied > MAX_TAR_BYTES:
                            raise ValueError("tar grew past cap")
                        out_fh.write(buf)
                    out_fh.flush()
                    os.fsync(out_fh.fileno())
            finally:
                if out_fd >= 0:
                    os.close(out_fd)
        yield sess_path / "stage" / staged_name
    except (OSError, TimeoutError, ValueError):
        yield None
    finally:
        if tar_fd >= 0:
            os.close(tar_fd)
        if stage_fd is not None:
            if staged_name is not None:
                try:
                    os.unlink(staged_name, dir_fd=stage_fd)
                except OSError:
                    pass
            os.close(stage_fd)


# --- Contract validators ---

def _validate_caps_doc(caps: Dict[str, Any]) -> Tuple[str, str]:
    if caps.get("max_runtime") is not True or caps.get("egress_enforced") is not True:
        return "denied", "provider_contract_unverified"
    if caps.get("repo_allowed") is not True:
        return "denied", "egress_denied" if caps.get("repo_allowed") is False else "provider_contract_unverified"
    corr, manual = caps.get("correlation_key"), caps.get("strict_manual_reconcile")
    if (corr is not None and type(corr) is not bool) or (manual is not None and type(manual) is not bool):
        return "denied", "provider_contract_unverified"
    if corr is not True and manual is not True:
        return "denied", "provider_contract_unverified"
    if caps.get("max_concurrent") is not None and (type(caps["max_concurrent"]) is not int or caps["max_concurrent"] < 1):
        return "denied", "provider_contract_unverified"
    issue_cert, accept = caps.get("issue_ssh_cert"), caps.get("accept")
    if (issue_cert is not None and type(issue_cert) is not bool) or type(accept) is not bool:
        return "denied", "provider_contract_unverified"
    if accept is True:
        return "mode_a", ""
    return ("mode_b", "mode_b_not_implemented") if issue_cert is True else ("denied", "provider_contract_unverified")


def _validate_slots_doc(doc: Optional[Dict[str, Any]]) -> Optional[int]:
    if doc is None:
        return None
    total, labeled, unlabeled = doc.get("total"), doc.get("labeled"), doc.get("unlabeled")
    if all(type(v) is int and v >= 0 for v in (total, labeled, unlabeled)) and labeled + unlabeled == total:
        return total
    return None


def _parse_authoritative_list(raw: bytes) -> Optional[List[Tuple[str, str, str]]]:
    doc = _parse_json_obj(raw)
    if doc is None or doc.get("authoritative") is not True or type(doc.get("machines")) is not list:
        return None
    rows: List[Tuple[str, str, str]] = []
    for item in doc["machines"]:
        if type(item) is not dict:
            return None
        vid, cid, own = item.get("vm_id"), item.get("correlation_id"), item.get("ownership")
        if (type(vid) is not str or not _VM_ID_RE.fullmatch(vid)
                or type(cid) is not str or not cid or cid != cid.strip()
                or own not in ("own", "foreign")):
            return None
        rows.append((vid, cid, own))
    return rows


# --- Verbs ---

def _cmd_acquire(args: argparse.Namespace, provider_cmd: str, conn: sqlite3.Connection, entry_start: float) -> int:
    max_runtime_s = _parse_int_range(args.max_runtime_s, DEFAULT_MAX_RUNTIME_S, MIN_MAX_RUNTIME_S, MAX_MAX_RUNTIME_S)
    if max_runtime_s is None:
        return _emit({"status": "denied", "reason": "invalid_max_runtime"}, 2)
    acq_timeout = _parse_int_range(args.acquire_timeout, int(DEFAULT_ACQUIRE_TIMEOUT_S), 1, int(MAX_ACQUIRE_TIMEOUT_S))
    if acq_timeout is None:
        return _emit({"status": "denied", "reason": "invalid_acquire_timeout"}, 2)
    if any(opt is not None and (not opt or opt != opt.strip() or _has_control_chars(opt))
           for opt in (args.provider, args.spec, args.image, args.task)):
        return _emit({"status": "denied", "reason": "invalid_acquire_args"}, 2)

    deadline = entry_start + float(acq_timeout)

    def _check_pre_or_post_slot() -> Optional[int]:
        cd_state, cd_code = _cooldown_status_in_tx(conn)
        if cd_state == "active":
            p: Dict[str, Any] = {"status": "cooling_down", "reason": "cooldown_active"}
            if type(cd_code) is int:
                p["http_status"] = cd_code
            return _emit(p, 3)
        existing = conn.execute("SELECT state FROM slot WHERE id = 1").fetchone()
        if existing is not None:
            return _emit({"status": "denied", "reason": "slot_retained" if existing["state"] in ("retained", "creating") else "slot_busy"}, 2)
        return None

    with _tx(conn, deadline):
        blocked = _check_pre_or_post_slot()
        if blocked is not None:
            return blocked

    if _validate_provider_repo(os.environ.get("PROVIDER_REPO")) is None:
        return _emit({"status": "denied", "reason": "provider_repo_required"}, 2)
    _, env_err = _build_provider_env()
    if env_err:
        return _emit({"status": "denied", "reason": env_err}, 2)

    explicit = args.provider or os.environ.get("PROVIDER_ID")
    if explicit is not None:
        if not _PROVIDER_ID_RE.fullmatch(explicit):
            return _emit({"status": "denied", "reason": "invalid_provider_id"}, 2)
        providers = [explicit]
    else:
        rc, out, _ = _run_provider([provider_cmd, "--list"], deadline=deadline)
        try:
            providers = [l.strip() for l in out.decode("utf-8", errors="strict").splitlines() if l.strip()] if rc == 0 else []
        except UnicodeDecodeError:
            providers = []
        if not providers or not all(_PROVIDER_ID_RE.fullmatch(p) for p in providers):
            return _emit({"status": "denied", "reason": "provider_contract_unverified"}, 2)

    chosen: Optional[Tuple[str, str, Dict[str, Any]]] = None
    saw_mode_b = saw_saturated = saw_egress = saw_contract_err = False

    def _probe_cooldown(pid: str, account: Optional[str], doc: Optional[Dict[str, Any]], reason: str) -> Optional[int]:
        code, ra = _http_and_retry(doc)
        if code in QUIET_HTTP_CODES:
            with _tx(conn, deadline):
                _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=code, handle=None, post_create=False, reason=reason, retry_after_s=ra)
            return _emit({"status": "cooling_down", "http_status": code, "reason": "provider_cooldown"}, 3)
        return None

    for pid in providers:
        rc, out, _ = _run_provider([provider_cmd, pid, "accounts"], deadline=deadline)
        if rc != 0:
            doc = _parse_json_obj(out)
            cd_rc = _probe_cooldown(pid, None, doc, "accounts_cooldown")
            if cd_rc is not None:
                return cd_rc
            if rc == 2 and isinstance(doc, dict) and doc.get("egress_denied") is True:
                saw_egress = True
            else:
                saw_contract_err = True
            continue
        try:
            accounts = [l.strip() for l in out.decode("utf-8", errors="strict").splitlines() if l.strip()]
        except UnicodeDecodeError:
            saw_contract_err = True; continue
        if not accounts or not all(_ACCOUNT_RE.fullmatch(a) for a in accounts):
            saw_contract_err = True; continue

        for account in accounts:
            c_rc, c_out, _ = _run_provider([provider_cmd, pid, "caps", account], deadline=deadline)
            c_doc = _parse_json_obj(c_out)
            if c_rc != 0:
                cd_rc = _probe_cooldown(pid, account, c_doc, "caps_cooldown")
                if cd_rc is not None:
                    return cd_rc
                if c_rc == 2 and isinstance(c_doc, dict) and c_doc.get("egress_denied") is True:
                    saw_egress = True
                else:
                    saw_contract_err = True
                continue
            mode_status, mode_reason = _validate_caps_doc(c_doc) if c_doc is not None else ("denied", "provider_contract_unverified")
            if mode_status == "mode_b":
                saw_mode_b = True; continue
            if mode_reason == "egress_denied":
                saw_egress = True; continue
            if mode_status != "mode_a":
                saw_contract_err = True; continue

            s_rc, s_out, _ = _run_provider([provider_cmd, pid, "slots", account], deadline=deadline)
            s_doc = _parse_json_obj(s_out)
            if s_rc != 0:
                cd_rc = _probe_cooldown(pid, account, s_doc, "slots_cooldown")
                if cd_rc is not None:
                    return cd_rc
                saw_contract_err = True; continue
            total_slots = _validate_slots_doc(s_doc)
            if total_slots is None:
                saw_contract_err = True; continue
            max_conc = c_doc.get("max_concurrent")
            if type(max_conc) is int and total_slots >= max_conc:
                saw_saturated = True; continue
            chosen = (pid, account, c_doc)
            break
        if chosen is not None:
            break

    if chosen is None:
        if saw_saturated:
            return _emit({"status": "cooling_down", "reason": "pool_saturated"}, 3)
        if saw_egress and not saw_contract_err:
            return _emit({"status": "denied", "reason": "egress_denied"}, 2)
        if saw_mode_b and not saw_contract_err:
            return _emit({"status": "denied", "reason": "mode_b_not_implemented"}, 2)
        return _emit({"status": "denied", "reason": "provider_contract_unverified"}, 2)

    pid, account, caps_doc = chosen
    handle, correlation_id, owner_token = f"h-{secrets.token_hex(16)}", f"workro-{secrets.token_hex(16)}", secrets.token_hex(16)
    corr_supported = 1 if caps_doc.get("correlation_key") is True else 0

    if time.monotonic() >= deadline:
        return _emit({"status": "denied", "reason": "acquire_timeout"}, 2)
    with _tx(conn, deadline):
        blocked = _check_pre_or_post_slot()
        if blocked is not None:
            return blocked
        conn.execute(
            """INSERT INTO slot (id, handle, correlation_id, provider, account, vm_id, mode, state,
               owner_pid, owner_token, created_at_epoch, max_runtime_s, correlation_key_supported, quiet_stop)
               VALUES (1, ?, ?, ?, ?, NULL, 'A', 'creating', ?, ?, ?, ?, ?, 0)""",
            (handle, correlation_id, pid, account, os.getpid(), owner_token, int(time.time()), max_runtime_s, corr_supported),
        )

    create_argv = [provider_cmd, pid, "create"] + (["--correlation-key", correlation_id] if corr_supported else []) + [
        account, args.spec, args.image, args.task or correlation_id, handle, str((max_runtime_s + 59) // 60),
    ]
    c_rc, c_out, c_fail = _run_provider(create_argv, deadline=deadline, extra_env={"PROVIDER_CALL": correlation_id})
    resp_doc = _parse_json_obj(c_out)
    http_status, retry_after = _http_and_retry(resp_doc)

    with _tx(conn, max(deadline, time.monotonic() + 5.0)):
        if c_rc == 0 and isinstance(resp_doc, dict) and http_status not in QUIET_HTTP_CODES:
            vm_id = resp_doc.get("vm_id")
            if type(vm_id) is str and _VM_ID_RE.fullmatch(vm_id):
                if conn.execute("UPDATE slot SET vm_id = ?, state = 'leased' WHERE id = 1 AND owner_token = ? AND state = 'creating'", (vm_id, owner_token)).rowcount == 1:
                    return _emit({"status": "leased", "handle": handle}, 0)

        is_ambig = isinstance(resp_doc, dict) and (resp_doc.get("ambiguous") is True or resp_doc.get("post_create") is True)
        explicit_no_create = isinstance(resp_doc, dict) and resp_doc.get("no_create") is True and not is_ambig
        explicit_egress = isinstance(resp_doc, dict) and resp_doc.get("egress_denied") is True and not is_ambig

        if http_status in QUIET_HTTP_CODES:
            if c_rc in (3, 4) and explicit_no_create:
                _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=http_status, handle=None, post_create=False, reason="create_pre_cooldown", retry_after_s=retry_after)
                conn.execute("DELETE FROM slot WHERE id = 1 AND owner_token = ?", (owner_token,))
                return _emit({"status": "cooling_down", "http_status": http_status, "reason": "provider_cooldown"}, 3)
            conn.execute("UPDATE slot SET state = 'retained' WHERE id = 1 AND owner_token = ?", (owner_token,))
            _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=http_status, handle=handle, post_create=True, reason="create_ambiguous_cooldown", retry_after_s=retry_after)
            return _emit({"ambiguous": True, "http_status": http_status, "reason": "create_ambiguous_cooldown"}, 4)

        if c_rc == 2 and (explicit_egress or explicit_no_create):
            conn.execute("DELETE FROM slot WHERE id = 1 AND owner_token = ?", (owner_token,))
            return _emit({"status": "denied", "reason": "egress_denied" if explicit_egress else "create_denied"}, 2)
        if c_rc == 4 and explicit_no_create and (http_status is None or http_status in DENY_HTTP_CODES):
            conn.execute("DELETE FROM slot WHERE id = 1 AND owner_token = ?", (owner_token,))
            p = {"status": "denied", "reason": "create_denied"}
            if http_status is not None:
                p["http_status"] = http_status
            return _emit(p, 4)

        conn.execute("UPDATE slot SET state = 'retained' WHERE id = 1 AND owner_token = ?", (owner_token,))
        out_p: Dict[str, Any] = {"ambiguous": True, "reason": c_fail or "create_unknown"}
        if type(http_status) is int:
            out_p["http_status"] = http_status
        return _emit(out_p, 5)


def _cmd_run(args: argparse.Namespace, provider_cmd: str, conn: sqlite3.Connection, sess_fd: int, sess_path: Path, entry_start: float) -> int:
    if not _HANDLE_RE.fullmatch(args.handle):
        return _emit({"status": "error", "error": "invalid_handle"}, 2)
    suite_timeout = _parse_int_range(args.timeout, -1, MIN_SUITE_TIMEOUT_S, MAX_SUITE_TIMEOUT_S)
    if suite_timeout is None:
        return _emit({"status": "error", "error": "invalid_timeout"}, 2)
    if not args.suite_cmd or "\x00" in args.suite_cmd:
        return _emit({"status": "error", "error": "invalid_suite_cmd"}, 2)
    if _validate_provider_repo(os.environ.get("PROVIDER_REPO")) is None:
        return _emit({"status": "error", "error": "provider_repo_required"}, 2)
    _, env_err = _build_provider_env()
    if env_err:
        return _emit({"status": "error", "error": env_err}, 2)

    deadline = entry_start + float(suite_timeout) + EXEC_OVERHEAD_S

    def _check_runnable() -> Tuple[Optional[Tuple[str, str, str]], Optional[int]]:
        cd_state, cd_code = _cooldown_status_in_tx(conn)
        if cd_state == "active":
            p: Dict[str, Any] = {"status": "error", "error": "cooldown_active"}
            if type(cd_code) is int:
                p["http_status"] = cd_code
            return None, _emit(p, 3)
        row = conn.execute("SELECT * FROM slot WHERE id = 1 AND handle = ?", (args.handle,)).fetchone()
        if row is None:
            return None, _emit({"status": "error", "error": "unknown_handle"}, 2)
        if row["quiet_stop"] == 1:
            p = {"status": "error", "error": "quiet_stop_active"}
            if type(row["quiet_stop_http_status"]) is int:
                p["http_status"] = row["quiet_stop_http_status"]
            return None, _emit(p, 3)
        if row["state"] != "leased":
            return None, _emit({"status": "error", "error": "slot_not_leased"}, 2)
        ids = _valid_slot_ids(row)
        return (ids, None) if ids is not None else (None, _emit({"status": "error", "error": "corrupt_session"}, 2))

    with _tx(conn, deadline):
        ids, err_rc = _check_runnable()
        if err_rc is not None or ids is None:
            return err_rc if err_rc is not None else 2
        pid, account, vm_id = ids

    with _validated_staged_tarball(args.tarball, sess_fd, sess_path, deadline) as staged_tar:
        if staged_tar is None:
            return _emit({"status": "error", "error": "invalid_tarball"}, 2)
        remote_tar = f"/tmp/workro-{args.handle}.tar"
        p_rc, p_out, p_fail = _run_provider([provider_cmd, pid, "push", vm_id, str(staged_tar), remote_tar], deadline=deadline, cap_s=PUSH_TIMEOUT_CAP_S)
        if p_rc != 0:
            p_doc = _parse_json_obj(p_out)
            code, ra = _http_and_retry(p_doc)
            if code in QUIET_HTTP_CODES:
                with _tx(conn, max(deadline, time.monotonic() + 5.0)):
                    _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=code, handle=args.handle, post_create=True, reason="push_cooldown", retry_after_s=ra)
                return _emit({"status": "error", "error": "provider_cooldown_triggered", "http_status": code, "ambiguous": True}, 3 if code == 429 else 4)
            if p_rc == 2:
                return _emit({"status": "error", "error": "egress_denied" if (isinstance(p_doc, dict) and p_doc.get("egress_denied") is True) else "push_denied"}, 2)
            return _emit({"status": "error", "error": p_fail or "push_failed", "http_status": code, "ambiguous": True}, 4)

    with _tx(conn, deadline):
        _, err_rc = _check_runnable()
        if err_rc is not None:
            return err_rc

    wrapper = f"exec python3 -c {shlex.quote(_REMOTE_EXTRACT_AND_RUN_PY)} {shlex.quote(remote_tar)} {shlex.quote(args.suite_cmd)}"
    e_rc, e_out, e_fail = _run_provider([provider_cmd, pid, "exec-json", vm_id, str(suite_timeout), wrapper], deadline=deadline, max_stdout_bytes=MAX_OUTPUT_LIMIT)
    e_doc = _parse_json_obj(e_out)
    top_http, top_ra = _http_and_retry(e_doc)

    if top_http in QUIET_HTTP_CODES:
        with _tx(conn, max(deadline, time.monotonic() + 5.0)):
            _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=top_http, handle=args.handle, post_create=True, reason="exec_cooldown", retry_after_s=top_ra)
        return _emit({"status": "error", "error": "provider_cooldown_triggered", "http_status": top_http, "ambiguous": True}, 3 if top_http == 429 else 4)
    if e_rc is None:
        return _emit({"status": "error", "timed_out": e_fail == "provider_timeout", "truncated": e_fail == "output_overflow", "error": e_fail or "exec_failed", "ambiguous": True}, 4)
    if e_rc == 2:
        return _emit({"status": "error", "error": "egress_denied" if (isinstance(e_doc, dict) and e_doc.get("egress_denied") is True) else "exec_denied"}, 2)
    if e_rc == 0:
        parsed = _parse_run_output(e_out)
        if parsed is None:
            return _emit({"status": "error", "error": "malformed_exec_json", "ambiguous": True}, 4)
        st = parsed["status"]
        if st == "error" or parsed.get("ambiguous") is True:
            return _emit({"status": "error", "error": "exec_provider_error", "http_status": top_http, "ambiguous": True}, 4)
        return _emit({
            "status": st, "exit_code": parsed.get("exit_code"), "signal": parsed.get("signal"),
            "timed_out": bool(parsed.get("timed_out", st == "timeout")), "oom_killed": bool(parsed.get("oom_killed", False)),
            "truncated": bool(parsed.get("truncated", False)), "invalid_utf8": bool(parsed.get("invalid_utf8", False)),
            "stdout": parsed.get("stdout") or "", "stderr": parsed.get("stderr") or "", "error": "",
            "duration_ms": parsed.get("duration_ms"), "raw_rc": parsed.get("raw_rc"), "http_status": parsed.get("http_status"), "ambiguous": False,
        }, 0)
    return _emit({"status": "error", "error": "exec_provider_error", "raw_rc": e_rc, "http_status": top_http, "ambiguous": True}, 4)


def _cmd_release(args: argparse.Namespace, provider_cmd: str, conn: sqlite3.Connection, sess_fd: int, entry_start: float) -> int:
    if not _HANDLE_RE.fullmatch(args.handle):
        return _emit({"status": "denied", "reason": "invalid_handle"}, 2)
    del_timeout = _parse_int_range(args.delete_timeout, int(DEFAULT_DELETE_TIMEOUT_S), 1, int(MAX_DELETE_TIMEOUT_S))
    if del_timeout is None:
        return _emit({"status": "denied", "reason": "invalid_release_args"}, 2)
    deadline = entry_start + float(del_timeout)

    if not _wipe_run_tmp_at(sess_fd, args.handle):
        return _emit({"ambiguous": True, "handle": args.handle, "reason": "state_path_tampered"}, 5)

    claim_token = secrets.token_hex(16)
    with _tx(conn, deadline):
        cd_state, cd_code = _cooldown_status_in_tx(conn)
        if cd_state == "active":
            p: Dict[str, Any] = {"ambiguous": True, "handle": args.handle, "reason": "cooldown_active"}
            if type(cd_code) is int:
                p["http_status"] = cd_code
            return _emit(p, 4)
        row = conn.execute("SELECT * FROM slot WHERE id = 1 AND handle = ?", (args.handle,)).fetchone()
        if row is None:
            return _emit({"ambiguous": True, "handle": args.handle, "reason": "session_missing"}, 5)
        if row["quiet_stop"] == 1:
            p = {"ambiguous": True, "handle": args.handle, "reason": "quiet_stop_active"}
            if type(row["quiet_stop_http_status"]) is int:
                p["http_status"] = row["quiet_stop_http_status"]
            return _emit(p, 4)
        if row["state"] in ("releasing", "reconciling"):
            return _emit({"ambiguous": True, "handle": args.handle, "reason": "teardown_already_claimed"}, 5)
        if row["state"] != "leased":
            return _emit({"ambiguous": True, "handle": args.handle, "reason": "slot_not_leased"}, 5)
        ids = _valid_slot_ids(row)
        if ids is None:
            return _emit({"ambiguous": True, "handle": args.handle, "reason": "corrupt_session"}, 5)
        pid, account, vm_id = ids
        conn.execute("UPDATE slot SET state = 'releasing', claim_pid = ?, claim_token = ? WHERE id = 1 AND handle = ? AND state = 'leased'", (os.getpid(), claim_token, args.handle))

    d_rc, d_out, d_fail = _run_provider([provider_cmd, pid, "delete", vm_id, account], deadline=deadline)
    code, ra = _http_and_retry(_parse_json_obj(d_out))

    with _tx(conn, max(deadline, time.monotonic() + 5.0)):
        if d_rc == 0 and code not in QUIET_HTTP_CODES:
            conn.execute("DELETE FROM slot WHERE id = 1 AND handle = ? AND claim_token = ?", (args.handle, claim_token))
            return _emit({"status": "released", "handle": args.handle}, 0)
        conn.execute("UPDATE slot SET state = 'retained', claim_pid = NULL, claim_token = NULL WHERE id = 1 AND handle = ? AND claim_token = ?", (args.handle, claim_token))
        if code in QUIET_HTTP_CODES:
            _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=code, handle=args.handle, post_create=True, reason="delete_cooldown", retry_after_s=ra)
            return _emit({"ambiguous": True, "http_status": code, "handle": args.handle, "reason": "delete_cooldown"}, 4)
        out_p: Dict[str, Any] = {"ambiguous": True, "handle": args.handle, "reason": d_fail or "delete_unconfirmed"}
        if type(code) is int:
            out_p["http_status"] = code
        return _emit(out_p, 5)


def _cmd_reconcile(provider_cmd: str, conn: sqlite3.Connection, entry_start: float) -> int:
    deadline = entry_start + DEFAULT_DELETE_TIMEOUT_S
    claim_token = secrets.token_hex(16)

    with _tx(conn, deadline):
        cd_state, cd_code = _cooldown_status_in_tx(conn)
        if cd_state == "active":
            p: Dict[str, Any] = {"status": "cooling_down", "reason": "cooldown_active"}
            if type(cd_code) is int:
                p["http_status"] = cd_code
            return _emit(p, 3)
        row = conn.execute("SELECT * FROM slot WHERE id = 1").fetchone()
        if row is None:
            return _emit({"status": "reconciled", "deleted": 0, "reason": "no_slot"}, 0)
        st = row["state"]
        if st == "leased":
            return _emit({"status": "denied", "reason": "slot_live"}, 2)
        if st == "creating" and not _is_pid_dead(row["owner_pid"]):
            return _emit({"status": "denied", "reason": "create_in_flight"}, 2)
        if st in ("releasing", "reconciling") and row["claim_pid"] is not None and not _is_pid_dead(row["claim_pid"]):
            return _emit({"status": "denied", "reason": "teardown_in_flight"}, 2)
        if row["correlation_key_supported"] != 1:
            return _emit({"status": "denied", "reason": "manual_reconcile_required"}, 2)
        pid, account, corr_id = row["provider"], row["account"], row["correlation_id"]
        handle, recorded_vm_id, owner_token = row["handle"], row["vm_id"], row["owner_token"]
        created_at, max_rt = row["created_at_epoch"], row["max_runtime_s"]
        if (type(pid) is not str or not _PROVIDER_ID_RE.fullmatch(pid)
                or type(account) is not str or not _ACCOUNT_RE.fullmatch(account)
                or type(corr_id) is not str or not _CORRELATION_ID_RE.fullmatch(corr_id)):
            return _emit({"ambiguous": True, "reason": "reservation_invalid"}, 5)
        conn.execute("UPDATE slot SET state = 'reconciling', claim_pid = ?, claim_token = ? WHERE id = 1 AND owner_token = ?", (os.getpid(), claim_token, owner_token))

    def _revert_retained() -> None:
        conn.execute("UPDATE slot SET state = 'retained', claim_pid = NULL, claim_token = NULL WHERE id = 1 AND owner_token = ? AND claim_token = ?", (owner_token, claim_token))

    l_rc, l_out, l_fail = _run_provider([provider_cmd, pid, "list", account, corr_id], deadline=deadline)
    if l_rc != 0:
        code, ra = _http_and_retry(_parse_json_obj(l_out))
        with _tx(conn, max(deadline, time.monotonic() + 5.0)):
            _revert_retained()
            if code in QUIET_HTTP_CODES:
                _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=code, handle=handle, post_create=True, reason="reconcile_list_cooldown", retry_after_s=ra)
                return _emit({"ambiguous": True, "http_status": code, "reason": "reconcile_cooldown"}, 4)
        return _emit({"ambiguous": True, "reason": l_fail or "reconcile_list_failed"}, 5)

    rows = _parse_authoritative_list(l_out)
    if rows is None:
        with _tx(conn, max(deadline, time.monotonic() + 5.0)):
            _revert_retained()
        return _emit({"ambiguous": True, "reason": "reconcile_list_malformed"}, 5)

    matches = [vid for vid, rcid, own in rows if own == "own" and (rcid == corr_id or (recorded_vm_id is not None and vid == recorded_vm_id))]
    if not matches and recorded_vm_id is None and time.time() < (created_at + max_rt):
        with _tx(conn, max(deadline, time.monotonic() + 5.0)):
            _revert_retained()
        return _emit({"ambiguous": True, "reason": "create_ttl_not_elapsed"}, 5)
    deleted = 0
    for vid in matches:
        with _tx(conn, deadline):
            cd_state, cd_code = _cooldown_status_in_tx(conn)
            if cd_state == "active":
                _revert_retained()
                return _emit({"ambiguous": True, "http_status": cd_code, "reason": "reconcile_cooldown"}, 4)
        d_rc, d_out, d_fail = _run_provider([provider_cmd, pid, "delete", vid, account], deadline=deadline)
        code, ra = _http_and_retry(_parse_json_obj(d_out))
        if d_rc != 0 or code in QUIET_HTTP_CODES:
            with _tx(conn, max(deadline, time.monotonic() + 5.0)):
                _revert_retained()
                if code in QUIET_HTTP_CODES:
                    _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=code, handle=handle, post_create=True, reason="reconcile_delete_cooldown", retry_after_s=ra)
                    return _emit({"ambiguous": True, "http_status": code, "reason": "reconcile_delete_cooldown"}, 4)
            return _emit({"ambiguous": True, "reason": d_fail or "reconcile_delete_unconfirmed"}, 5)
        deleted += 1

    with _tx(conn, max(deadline, time.monotonic() + 5.0)):
        if conn.execute("DELETE FROM slot WHERE id = 1 AND owner_token = ? AND claim_token = ?", (owner_token, claim_token)).rowcount != 1:
            return _emit({"ambiguous": True, "reason": "reconcile_claim_lost"}, 5)
    return _emit({"status": "reconciled", "deleted": deleted}, 0)


def _build_parser() -> _JsonArgumentParser:
    parser = _JsonArgumentParser(prog="keyless_entry", add_help=False)
    sub = parser.add_subparsers(dest="verb", required=True)
    p_acq = sub.add_parser("acquire", add_help=False)
    for opt, default in (("--provider", None), ("--spec", "-"), ("--image", "default"), ("--task", None), ("--max-runtime-s", None), ("--acquire-timeout", None)):
        p_acq.add_argument(opt, default=default)
    p_run = sub.add_parser("run", add_help=False)
    p_run.add_argument("handle")
    p_run.add_argument("--tarball", required=True)
    p_run.add_argument("--suite-cmd", dest="suite_cmd", required=True)
    p_run.add_argument("--timeout", required=True)
    p_rel = sub.add_parser("release", add_help=False)
    p_rel.add_argument("handle")
    p_rel.add_argument("--delete-timeout", dest="delete_timeout", default=None)
    sub.add_parser("reconcile", add_help=False)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    entry_start = time.monotonic()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    verb_hint = raw_args[0] if raw_args else ""

    if verb_hint == "release":
        for sig_name in ("SIGINT", "SIGTERM", "SIGHUP"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, signal.SIG_IGN)
                except (OSError, ValueError):
                    pass
    else:
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, _handle_term_signal)
                except (OSError, ValueError):
                    pass

    if any(k in os.environ for k in FORBIDDEN_LEGACY_KEY_VARS):
        return _emit({"status": "denied", "reason": "legacy_ssh_key_forbidden"}, 2)

    try:
        parsed = _build_parser().parse_args(raw_args)
    except _CliError:
        return _emit({"status": "error", "error": "invalid_run_args"}, 2) if verb_hint == "run" else _emit({"status": "denied", "reason": "invalid_args"}, 2)

    verb = parsed.verb
    err_out = (lambda c: _emit({"status": "error", "error": c}, 2)) if verb == "run" else (lambda c: _emit({"status": "denied", "reason": c}, 2))

    provider_cmd = _validate_provider_cmd(os.environ.get("PROVIDER_CMD"))
    if provider_cmd is None:
        return err_out("invalid_provider_cmd")
    try:
        sess_fd, sess_path = _open_sessions_dir(os.environ.get("VM_STATE"))
    except OSError:
        return err_out("invalid_vm_state")

    conn: Optional[sqlite3.Connection] = None
    try:
        try:
            conn = _open_state_db(sess_fd, sess_path, entry_start + 15.0)
        except (OSError, sqlite3.Error):
            if verb == "run":
                return _emit({"status": "error", "error": "corrupt_state_db", "ambiguous": True}, 3)
            if verb == "release":
                return _emit({"ambiguous": True, "handle": parsed.handle, "reason": "corrupt_state_db"}, 4)
            return _emit({"status": "cooling_down", "reason": "corrupt_state_db"}, 3)
        try:
            if verb == "acquire":
                return _cmd_acquire(parsed, provider_cmd, conn, entry_start)
            if verb == "run":
                return _cmd_run(parsed, provider_cmd, conn, sess_fd, sess_path, entry_start)
            if verb == "release":
                return _cmd_release(parsed, provider_cmd, conn, sess_fd, entry_start)
            return _cmd_reconcile(provider_cmd, conn, entry_start)
        except sqlite3.Error:
            return _emit({"status": "error", "error": "state_db_error", "ambiguous": True}, 4) if verb == "run" else _emit({"ambiguous": True, "reason": "state_db_error"}, 5)
    finally:
        if conn is not None:
            conn.close()
        os.close(sess_fd)


if __name__ == "__main__":
    sys.exit(main())
