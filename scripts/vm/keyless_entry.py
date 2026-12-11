#!/usr/bin/env python3
"""Keyless free-VM test-suite entry shim (Mode A, Python 3.9 stdlib only).

Implements `acquire`, `run`, `release`, and `reconcile` over an operator-configured
provider command (`PROVIDER_CMD`) per `docs/specs/keyless-vm-entry.md`.

Security invariants (all fail closed):
- Refuses legacy static SSH key env vars (`WORKRO_VM_SSH_KEY`, `VM_SSH_KEY`) with
  zero provider calls.
- Never reads or traverses `$HOME/.ssh`, `/etc/ssh`, owner keys, or `ssh-agent`;
  never invokes `ssh` or `scp`.
- Mode B (`issue-ssh-cert`) is out of scope: if provider caps report `accept: false`,
  denies with `mode_b_not_implemented` and zero create calls.
- Enforces fail-closed `caps` + `accounts` + `slots` + `PROVIDER_REPO` probe before
  any `create`.
- Enforces atomic reserve-then-create (`mkdir 0700` slot, `0600` fsync+rename
  `reservation.json` with `correlation_id` and `retained` marker written before
  `create`).
- Persists `401`/`403`/`429` cooldown across processes (`0600` fsync+rename under
  exclusive state lock); skips `release` delete and `reconcile` while active.
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import fcntl
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

MAX_ACQUIRE_TIMEOUT_S = 120.0
DEFAULT_ACQUIRE_TIMEOUT_S = 90.0
MAX_DELETE_TIMEOUT_S = 120.0
DEFAULT_DELETE_TIMEOUT_S = 90.0
MIN_SUITE_TIMEOUT_S = 1
MAX_SUITE_TIMEOUT_S = 600
PUSH_TIMEOUT_CAP_S = 30.0
EXEC_OVERHEAD_S = 30.0
DEFAULT_MAX_RUNTIME_S = 1800
MIN_MAX_RUNTIME_S = 60
MAX_MAX_RUNTIME_S = 86400
MIN_429_BACKOFF_S = 300
MAX_RETRY_AFTER_S = 86400

CONTROL_MAX_STDOUT_BYTES = 262144
EXEC_MAX_STDOUT_BYTES = 1048576
PROVIDER_MAX_STDERR_BYTES = 65536
STATE_FILE_MAX_BYTES = 262144

MAX_TAR_BYTES = 256 * 1024 * 1024
MAX_TAR_MEMBERS = 50000
MAX_TAR_EXTRACT_BYTES = 1024 * 1024 * 1024

QUIET_HTTP_CODES = frozenset({401, 403, 429})
DENY_HTTP_CODES = frozenset({400, 404, 422})
FORBIDDEN_LEGACY_KEY_VARS = frozenset({"WORKRO_VM_SSH_KEY", "VM_SSH_KEY"})
_VALID_RUN_STATUSES = frozenset({"exited", "timeout", "killed", "error"})

_PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_HANDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,95}$")
_VM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CORRELATION_ID_RE = re.compile(r"^workro-[0-9a-f]{32}$")
_DECIMAL_INT_RE = re.compile(r"^[0-9]+$")
_LOOPBACK_API_RE = re.compile(r"^http://(?:127\.0\.0\.1|localhost):([0-9]{1,5})(?:/[^\s\x00]*)?$")
_HTTP_STATUS_RE = re.compile(r"(?:http_status[=:]\s*|HTTP[/\s]+)(401|403|429)\b", re.IGNORECASE)
_RETRY_AFTER_RE = re.compile(r"retry[-_]after[=:]\s*([0-9]+)\b", re.IGNORECASE)
_URL_OR_IP_RE = re.compile(
    r"(?:https?://[^\s\"'<>]+|(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?)"
)
_FORBIDDEN_COMMAND_RE = re.compile(
    r"^(?:(?:sh|ash|bash|rbash|dash|fish|ksh|mksh|pdksh|yash|zsh|csh|tcsh|pwsh"
    r"|busybox|env|node|osascript)(?:[-.]?\d[A-Za-z0-9._+-]*)?"
    r"|(?:python|perl|ruby).*)$",
    re.IGNORECASE,
)

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

_REMOTE_EXTRACT_AND_RUN_PY = (
    "import os, shutil, subprocess, sys, tarfile, tempfile\n"
    "tar_path, suite_cmd = sys.argv[1], sys.argv[2]\n"
    "max_members, max_bytes = 50000, 1073741824\n"
    "if not hasattr(tarfile, 'data_filter'):\n"
    "    sys.stderr.write('tarfile data filter unavailable\\n')\n"
    "    sys.exit(125)\n"
    "root = tempfile.mkdtemp(prefix='workro-run-')\n"
    "work = os.path.join(root, 'work')\n"
    "empty_home = os.path.join(root, 'home')\n"
    "vm_tmp = os.path.join(root, 'tmp')\n"
    "os.makedirs(work, mode=0o700)\n"
    "os.makedirs(empty_home, mode=0o700)\n"
    "os.makedirs(vm_tmp, mode=0o700)\n"
    "try:\n"
    "    with tarfile.open(tar_path, 'r:*') as tf:\n"
    "        members = tf.getmembers()\n"
    "        if len(members) > max_members:\n"
    "            sys.stderr.write('tar member limit exceeded\\n')\n"
    "            sys.exit(125)\n"
    "        total = 0\n"
    "        for m in members:\n"
    "            if m.issym() or m.islnk() or m.isdev() or m.isfifo():\n"
    "                sys.stderr.write('unsafe tar member type\\n')\n"
    "                sys.exit(125)\n"
    "            total += max(0, m.size)\n"
    "            if total > max_bytes:\n"
    "                sys.stderr.write('tar size limit exceeded\\n')\n"
    "                sys.exit(125)\n"
    "        tf.extractall(path=work, filter='data')\n"
    "    proc = subprocess.run(\n"
    "        ['env', '-i', 'PATH=/usr/local/bin:/usr/bin:/bin',\n"
    "         'HOME=' + empty_home, 'LANG=C', 'TMPDIR=' + vm_tmp,\n"
    "         'sh', '-c', suite_cmd],\n"
    "        cwd=work,\n"
    "    )\n"
    "    sys.exit(proc.returncode)\n"
    "finally:\n"
    "    shutil.rmtree(root, ignore_errors=True)\n"
    "    try:\n"
    "        os.unlink(tar_path)\n"
    "    except OSError:\n"
    "        pass\n"
)


def _unique_object(pairs: Sequence[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise ValueError("duplicate JSON key")
        out[key] = val
    return out


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _has_ssh_path_component(raw: str) -> bool:
    parts = Path(raw).parts
    if ".ssh" in parts:
        return True
    norm = os.path.normpath(raw)
    return norm == "/etc/ssh" or norm.startswith("/etc/ssh/")


def _emit(payload: Dict[str, Any], rc: int) -> int:
    sys.stdout.write(json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n")
    sys.stdout.flush()
    return rc


def _redact(text: str, sensitive: Sequence[Optional[str]] = ()) -> str:
    if not text:
        return ""
    out = text
    for item in sensitive:
        if item and isinstance(item, str):
            out = out.replace(item, "[redacted]")
    out = _URL_OR_IP_RE.sub("[redacted]", out)
    out = " ".join(out.split())
    return out[:240]


def _validate_provider_cmd(raw: Optional[str]) -> Optional[str]:
    if type(raw) is not str or not raw or raw != raw.strip() or _has_control_chars(raw):
        return None
    if not os.path.isabs(raw) or ".." in Path(raw).parts or _has_ssh_path_component(raw):
        return None
    name = Path(raw).name
    if not name or _FORBIDDEN_COMMAND_RE.fullmatch(name):
        return None
    try:
        st = os.lstat(raw)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or not os.access(raw, os.X_OK):
        return None
    return raw


def _validate_provider_repo(raw: Optional[str]) -> Optional[str]:
    if type(raw) is not str or not raw or raw != raw.strip() or _has_control_chars(raw):
        return None
    if ".." in Path(raw).parts or _has_ssh_path_component(raw):
        return None
    return raw


def _validate_state_base(raw: Optional[str]) -> Optional[Path]:
    if type(raw) is not str or not raw or raw != raw.strip() or _has_control_chars(raw):
        return None
    if not os.path.isabs(raw) or ".." in Path(raw).parts or _has_ssh_path_component(raw):
        return None
    norm = os.path.normpath(raw)
    if norm == "/":
        return None
    path = Path(norm)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return path
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return None
    return path


def _ensure_sessions_dir(state_base: Path) -> Optional[Path]:
    try:
        if not state_base.exists():
            os.makedirs(state_base, mode=0o700, exist_ok=True)
        st_base = os.lstat(state_base)
        if stat.S_ISLNK(st_base.st_mode) or not stat.S_ISDIR(st_base.st_mode):
            return None
        sessions_dir = state_base / "vm-sessions"
        try:
            os.mkdir(sessions_dir, 0o700)
        except FileExistsError:
            pass
        st_sess = os.lstat(sessions_dir)
        if stat.S_ISLNK(st_sess.st_mode) or not stat.S_ISDIR(st_sess.st_mode):
            return None
        os.chmod(sessions_dir, 0o700)
        return sessions_dir
    except OSError:
        return None


def _path_within(root: Path, candidate: Path) -> bool:
    try:
        root_real = os.path.realpath(root)
        cand_real = os.path.realpath(candidate)
        return os.path.commonpath([root_real, cand_real]) == root_real
    except ValueError:
        return False


def _fsync_dir(directory: Path) -> None:
    if os.name != "posix":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    parent = path.parent
    st_parent = os.lstat(parent)
    if stat.S_ISLNK(st_parent.st_mode) or not stat.S_ISDIR(st_parent.st_mode):
        raise OSError("parent directory is not a real directory")
    tmp_path = parent / f".tmp.{os.getpid()}.{secrets.token_hex(8)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW
    fd = os.open(tmp_path, flags, mode)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write")
            written += n
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    os.close(fd)
    try:
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    _fsync_dir(parent)


def _atomic_write_json(path: Path, doc: Dict[str, Any], mode: int = 0o600) -> None:
    payload = (json.dumps(doc, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
    _atomic_write_bytes(path, payload, mode=mode)


def _read_bytes_nofollow(path: Path, max_bytes: int = STATE_FILE_MAX_BYTES) -> bytes:
    fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")
        if st.st_size > max_bytes:
            raise ValueError("file exceeds maximum size")
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("file exceeds maximum size")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _read_json_nofollow(path: Path, max_bytes: int = STATE_FILE_MAX_BYTES) -> Dict[str, Any]:
    raw = _read_bytes_nofollow(path, max_bytes=max_bytes)
    doc = json.loads(raw.decode("utf-8", errors="strict"), object_pairs_hook=_unique_object)
    if type(doc) is not dict:
        raise ValueError("JSON root must be an object")
    return doc


@contextmanager
def _state_lock(sessions_dir: Path) -> Iterator[None]:
    lock_path = sessions_dir / ".state.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | _O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _build_provider_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    raw_path = os.environ.get("PATH") or os.defpath
    env: Dict[str, str] = {
        "PATH": raw_path if ("\x00" not in raw_path) else os.defpath,
    }
    for key in ("PROVIDER_REPO", "VM_STATE", "TMPDIR", "LANG", "LC_ALL"):
        val = os.environ.get(key)
        if type(val) is str and "\x00" not in val:
            env[key] = val
    test_api = os.environ.get("VM_TEST_API")
    if type(test_api) is str and test_api:
        m = _LOOPBACK_API_RE.fullmatch(test_api)
        if m and 1 <= int(m.group(1)) <= 65535:
            env["VM_TEST_API"] = test_api
    if extra:
        for k, v in extra.items():
            if type(v) is str and "\x00" not in v:
                env[k] = v
    return env


def _kill_process_group(proc: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        pass
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _run_provider(
    argv: Sequence[str],
    *,
    timeout: float,
    max_stdout_bytes: int = CONTROL_MAX_STDOUT_BYTES,
    extra_env: Optional[Dict[str, str]] = None,
) -> Tuple[Optional[int], bytes, bytes, Optional[str]]:
    deadline = time.monotonic() + max(0.05, float(timeout))
    child_env = _build_provider_env(extra=extra_env)
    try:
        proc = subprocess.Popen(
            list(argv),
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
            start_new_session=(os.name == "posix"),
        )
    except OSError:
        return None, b"", b"", "provider_spawn_failed"

    assert proc.stdout is not None and proc.stderr is not None
    out_chunks: List[bytes] = []
    err_chunks: List[bytes] = []
    out_total = 0
    err_total = 0
    fail_reason: Optional[str] = None

    try:
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ, data="stdout")
            sel.register(proc.stderr, selectors.EVENT_READ, data="stderr")
            while sel.get_map():
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                events = sel.select(rem)
                if not events:
                    raise subprocess.TimeoutExpired(argv, timeout)
                for key, _ in events:
                    fd = key.fileobj.fileno()
                    if key.data == "stdout":
                        chunk = os.read(fd, min(4096, max_stdout_bytes - out_total + 1))
                        if not chunk:
                            sel.unregister(key.fileobj)
                            continue
                        out_total += len(chunk)
                        if out_total > max_stdout_bytes:
                            fail_reason = "output_overflow"
                            _kill_process_group(proc)
                            proc.wait()
                            return None, b"", b"".join(err_chunks), fail_reason
                        out_chunks.append(chunk)
                    else:
                        chunk = os.read(fd, 4096)
                        if not chunk:
                            sel.unregister(key.fileobj)
                            continue
                        if err_total < PROVIDER_MAX_STDERR_BYTES:
                            keep = chunk[: PROVIDER_MAX_STDERR_BYTES - err_total]
                            err_chunks.append(keep)
                            err_total += len(keep)
        rem = max(0.0, deadline - time.monotonic())
        rc = proc.wait(timeout=rem)
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        proc.wait()
        return None, b"", b"".join(err_chunks), "provider_timeout"
    except OSError:
        _kill_process_group(proc)
        proc.wait()
        return None, b"", b"".join(err_chunks), "provider_exec_failed"
    finally:
        proc.stdout.close()
        proc.stderr.close()

    return rc, b"".join(out_chunks), b"".join(err_chunks), None


def _parse_json_bytes(raw: bytes) -> Optional[Dict[str, Any]]:
    try:
        text = raw.decode("utf-8", errors="strict").strip()
        if not text:
            return None
        doc = json.loads(text, object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return doc if type(doc) is dict else None


def _extract_http_and_retry(
    stdout: bytes, stderr: bytes, *, allow_stderr: bool = True
) -> Tuple[Optional[int], Optional[int], Optional[Dict[str, Any]]]:
    doc = _parse_json_bytes(stdout)
    http_status: Optional[int] = None
    retry_after: Optional[int] = None
    if doc is not None:
        hs = doc.get("http_status")
        if type(hs) is int:
            http_status = hs
        ra = doc.get("retry_after")
        if type(ra) is int and 0 <= ra <= MAX_RETRY_AFTER_S:
            retry_after = ra
    if allow_stderr and (http_status is None or retry_after is None):
        err_doc = _parse_json_bytes(stderr)
        if err_doc is not None:
            if http_status is None and type(err_doc.get("http_status")) is int:
                http_status = err_doc["http_status"]
            if retry_after is None and type(err_doc.get("retry_after")) is int:
                val = err_doc["retry_after"]
                if 0 <= val <= MAX_RETRY_AFTER_S:
                    retry_after = val
        else:
            err_text = stderr.decode("utf-8", errors="replace")
            if http_status is None:
                m = _HTTP_STATUS_RE.search(err_text)
                if m:
                    http_status = int(m.group(1))
            if retry_after is None:
                m_ra = _RETRY_AFTER_RE.search(err_text)
                if m_ra:
                    val = int(m_ra.group(1))
                    if 0 <= val <= MAX_RETRY_AFTER_S:
                        retry_after = val
    return http_status, retry_after, doc


def _read_cooldown_state(sessions_dir: Path) -> Tuple[str, Optional[Dict[str, Any]]]:
    cpath = sessions_dir / "cooldown.json"
    if not _path_within(sessions_dir, cpath):
        return "corrupt", {"reason": "corrupt_cooldown_state"}
    try:
        st = os.lstat(cpath)
    except FileNotFoundError:
        return "none", None
    except OSError:
        return "corrupt", {"reason": "corrupt_cooldown_state"}
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return "corrupt", {"reason": "corrupt_cooldown_state"}
    try:
        doc = _read_json_nofollow(cpath)
    except (OSError, ValueError, UnicodeDecodeError):
        return "corrupt", {"reason": "corrupt_cooldown_state"}

    http_status = doc.get("http_status")
    recorded = doc.get("recorded_at_epoch")
    backoff_until = doc.get("backoff_until_epoch")
    if type(http_status) is not int or http_status not in QUIET_HTTP_CODES:
        return "corrupt", {"reason": "corrupt_cooldown_state"}
    if type(recorded) is not int or recorded < 0:
        return "corrupt", {"reason": "corrupt_cooldown_state"}
    if http_status in (401, 403):
        return "active", doc
    # 429: requires integer backoff_until_epoch
    if type(backoff_until) is not int or backoff_until < recorded:
        return "corrupt", {"reason": "corrupt_cooldown_state"}
    if time.time() < backoff_until:
        return "active", doc
    return "expired", doc


def _persist_cooldown(
    sessions_dir: Path,
    *,
    provider: str,
    account: Optional[str],
    http_status: int,
    handle: Optional[str],
    post_create: bool,
    reason: str,
    retry_after_s: Optional[int] = None,
) -> Dict[str, Any]:
    now = int(time.time())
    if http_status == 429:
        wait_s = MIN_429_BACKOFF_S
        if type(retry_after_s) is int and 0 <= retry_after_s <= MAX_RETRY_AFTER_S:
            wait_s = max(MIN_429_BACKOFF_S, retry_after_s)
        backoff_until: Optional[int] = now + wait_s
    else:
        backoff_until = None

    record: Dict[str, Any] = {
        "provider": provider,
        "account": account,
        "http_status": http_status,
        "recorded_at_epoch": now,
        "backoff_until_epoch": backoff_until,
        "handle": handle,
        "post_create": bool(post_create),
        "reason": reason,
    }
    with _state_lock(sessions_dir):
        existing_state, existing_doc = _read_cooldown_state(sessions_dir)
        if existing_state == "active" and isinstance(existing_doc, dict):
            prev_code = existing_doc.get("http_status")
            prev_until = existing_doc.get("backoff_until_epoch")
            # Never weaken a manual-clear 401/403 cooldown into a timed 429 cooldown.
            if prev_code in (401, 403) and http_status == 429:
                record["http_status"] = prev_code
                record["backoff_until_epoch"] = None
            elif (
                prev_code == 429
                and http_status == 429
                and type(prev_until) is int
                and type(backoff_until) is int
            ):
                record["backoff_until_epoch"] = max(prev_until, backoff_until)
        _atomic_write_json(sessions_dir / "cooldown.json", record, mode=0o600)
    return record


def _mark_handle_quiet_stop(
    sessions_dir: Path, handle: str, *, http_status: Optional[int]
) -> None:
    sess_path = sessions_dir / handle / "session.json"
    if not _path_within(sessions_dir, sess_path):
        return
    with _state_lock(sessions_dir):
        try:
            doc = _read_json_nofollow(sess_path)
        except (OSError, ValueError, UnicodeDecodeError):
            return
        doc["quiet_stop"] = True
        if type(http_status) is int:
            doc["quiet_stop_http_status"] = http_status
        try:
            _atomic_write_json(sess_path, doc, mode=0o600)
        except OSError:
            pass


def _is_pid_dead(pid: int) -> bool:
    if pid <= 0:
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


def _remove_dir_safe(path: Path) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError:
        return
    if stat.S_ISLNK(st.st_mode):
        return
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(path, ignore_errors=True)


def _clear_slot(sessions_dir: Path, expected_handle: Optional[str] = None) -> None:
    slot_dir = sessions_dir / "slot"
    if not _path_within(sessions_dir, slot_dir):
        return
    if expected_handle is not None:
        res_path = slot_dir / "reservation.json"
        try:
            res_doc = _read_json_nofollow(res_path)
        except (OSError, ValueError, UnicodeDecodeError):
            return
        if res_doc.get("handle") != expected_handle:
            return
    _remove_dir_safe(slot_dir)


def _slot_has_retained(sessions_dir: Path) -> bool:
    retained = sessions_dir / "slot" / "retained"
    try:
        os.lstat(retained)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _try_reserve_slot(sessions_dir: Path) -> Tuple[bool, str]:
    slot_dir = sessions_dir / "slot"
    try:
        os.mkdir(slot_dir, 0o700)
        os.chmod(slot_dir, 0o700)
        return True, ""
    except FileExistsError:
        pass
    except OSError:
        return False, "slot_reserve_failed"

    # EEXIST: fail closed unless confirmed unretained pre-create slot with dead pid.
    if _slot_has_retained(sessions_dir):
        return False, "slot_retained"

    with _state_lock(sessions_dir):
        if _slot_has_retained(sessions_dir):
            return False, "slot_retained"
        try:
            st_slot = os.lstat(slot_dir)
        except FileNotFoundError:
            try:
                os.mkdir(slot_dir, 0o700)
                os.chmod(slot_dir, 0o700)
                return True, ""
            except OSError:
                return False, "slot_busy"
        if stat.S_ISLNK(st_slot.st_mode) or not stat.S_ISDIR(st_slot.st_mode):
            return False, "slot_busy"

        res_path = slot_dir / "reservation.json"
        pid_path = slot_dir / "pid"
        try:
            res_doc = _read_json_nofollow(res_path)
            pid_raw = _read_bytes_nofollow(pid_path, max_bytes=64).decode("utf-8", errors="strict").strip()
        except (OSError, ValueError, UnicodeDecodeError):
            return False, "slot_busy"

        if res_doc.get("create_sent") is not False:
            return False, "slot_busy"
        if not _DECIMAL_INT_RE.fullmatch(pid_raw):
            return False, "slot_busy"
        pid = int(pid_raw)
        if not _is_pid_dead(pid):
            return False, "slot_busy"

        # Confirmed stale unretained pre-create slot with dead pid: reclaim safely.
        _remove_dir_safe(slot_dir)
        try:
            os.mkdir(slot_dir, 0o700)
            os.chmod(slot_dir, 0o700)
            return True, ""
        except OSError:
            return False, "slot_busy"


def _validate_caps_doc(caps: Dict[str, Any]) -> Tuple[str, str]:
    """Validate provider caps fail-closed.

    Returns ("mode_a", "") on verified Mode A contract,
    ("mode_b", "mode_b_not_implemented") when contract verified except accept=False,
    or ("denied", "provider_contract_unverified") on any missing/false/malformed field.
    """
    if caps.get("max_runtime") is not True:
        return "denied", "provider_contract_unverified"
    if caps.get("egress_enforced") is not True:
        return "denied", "provider_contract_unverified"
    corr_key = caps.get("correlation_key")
    strict_manual = caps.get("strict_manual_reconcile")
    if corr_key is not None and type(corr_key) is not bool:
        return "denied", "provider_contract_unverified"
    if strict_manual is not None and type(strict_manual) is not bool:
        return "denied", "provider_contract_unverified"
    if corr_key is not True and strict_manual is not True:
        return "denied", "provider_contract_unverified"
    if "max_concurrent" in caps and caps["max_concurrent"] is not None:
        mc = caps["max_concurrent"]
        if type(mc) is not int or mc < 1:
            return "denied", "provider_contract_unverified"
    if "issue_ssh_cert" in caps and caps["issue_ssh_cert"] is not None:
        if type(caps["issue_ssh_cert"]) is not bool:
            return "denied", "provider_contract_unverified"
    accept = caps.get("accept")
    if type(accept) is not bool:
        return "denied", "provider_contract_unverified"
    if accept is False:
        return "mode_b", "mode_b_not_implemented"
    return "mode_a", ""


def _validate_slots_doc(doc: Dict[str, Any]) -> Optional[Tuple[int, int, int]]:
    total = doc.get("total")
    labeled = doc.get("labeled")
    unlabeled = doc.get("unlabeled")
    if not all(type(v) is int and v >= 0 for v in (total, labeled, unlabeled)):
        return None
    if labeled + unlabeled != total:
        return None
    return total, labeled, unlabeled


def _discover_providers(provider_cmd: str, explicit_provider: Optional[str], deadline: float) -> Tuple[Optional[List[str]], str]:
    if explicit_provider is not None:
        if not _PROVIDER_ID_RE.fullmatch(explicit_provider):
            return None, "invalid_provider_id"
        return [explicit_provider], ""
    rem = deadline - time.monotonic()
    if rem <= 0:
        return None, "acquire_timeout"
    rc, stdout, _, _ = _run_provider([provider_cmd, "--list"], timeout=rem)
    if rc != 0:
        return None, "provider_contract_unverified"
    try:
        lines = [line.strip() for line in stdout.decode("utf-8", errors="strict").splitlines() if line.strip()]
    except UnicodeDecodeError:
        return None, "provider_contract_unverified"
    if not lines or not all(_PROVIDER_ID_RE.fullmatch(pid) for pid in lines):
        return None, "provider_contract_unverified"
    return lines, ""


def _parse_create_vm_id(stdout: bytes) -> Optional[str]:
    doc = _parse_json_bytes(stdout)
    if doc is not None:
        vid = doc.get("vm_id") or doc.get("id")
        if type(vid) is str and _VM_ID_RE.fullmatch(vid):
            return vid
        return None
    try:
        lines = [line.strip() for line in stdout.decode("utf-8", errors="strict").splitlines() if line.strip()]
    except UnicodeDecodeError:
        return None
    if not lines:
        return None
    first = lines[0]
    if _VM_ID_RE.fullmatch(first):
        return first
    return None


def _validate_tarball(raw_path: str) -> Optional[Path]:
    if type(raw_path) is not str or not raw_path or raw_path != raw_path.strip() or _has_control_chars(raw_path):
        return None
    if ".." in Path(raw_path).parts or _has_ssh_path_component(raw_path):
        return None
    try:
        fd = os.open(raw_path, os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > MAX_TAR_BYTES:
            return None
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            try:
                with tarfile.open(fileobj=fh, mode="r:*") as tf:
                    members = tf.getmembers()
                    if not members or len(members) > MAX_TAR_MEMBERS:
                        return None
                    total_bytes = 0
                    for member in members:
                        if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                            return None
                        if not (member.isreg() or member.isdir()):
                            return None
                        name = member.name
                        if not name or "\x00" in name or "\\" in name or name.startswith("/"):
                            return None
                        parts = PurePosixPath(name).parts
                        if any(part == ".." for part in parts):
                            return None
                        if member.size < 0:
                            return None
                        total_bytes += member.size
                        if total_bytes > MAX_TAR_EXTRACT_BYTES:
                            return None
            except (tarfile.TarError, OSError, EOFError, ValueError):
                return None
    finally:
        if fd >= 0:
            os.close(fd)
    return Path(raw_path)


def _cmd_acquire(argv: Sequence[str], provider_cmd: str, sessions_dir: Path) -> int:
    # Parse optional acquire flags strictly.
    explicit_provider: Optional[str] = os.environ.get("PROVIDER_ID")
    spec = "-"
    image = "default"
    task_label: Optional[str] = None
    max_runtime_s = DEFAULT_MAX_RUNTIME_S
    acquire_timeout_s = DEFAULT_ACQUIRE_TIMEOUT_S

    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok in ("--provider", "--spec", "--image", "--task", "--max-runtime-s", "--acquire-timeout"):
            if idx + 1 >= len(argv):
                return _emit({"status": "denied", "reason": "invalid_acquire_args"}, 2)
            val = argv[idx + 1]
            if _has_control_chars(val) or not val or val != val.strip():
                return _emit({"status": "denied", "reason": "invalid_acquire_args"}, 2)
            if tok == "--provider":
                explicit_provider = val
            elif tok == "--spec":
                spec = val
            elif tok == "--image":
                image = val
            elif tok == "--task":
                task_label = val
            elif tok == "--max-runtime-s":
                if not _DECIMAL_INT_RE.fullmatch(val):
                    return _emit({"status": "denied", "reason": "invalid_max_runtime"}, 2)
                max_runtime_s = int(val)
                if not (MIN_MAX_RUNTIME_S <= max_runtime_s <= MAX_MAX_RUNTIME_S):
                    return _emit({"status": "denied", "reason": "invalid_max_runtime"}, 2)
            elif tok == "--acquire-timeout":
                if not _DECIMAL_INT_RE.fullmatch(val):
                    return _emit({"status": "denied", "reason": "invalid_acquire_timeout"}, 2)
                t_val = int(val)
                if not (1 <= t_val <= int(MAX_ACQUIRE_TIMEOUT_S)):
                    return _emit({"status": "denied", "reason": "invalid_acquire_timeout"}, 2)
                acquire_timeout_s = float(t_val)
            idx += 2
            continue
        return _emit({"status": "denied", "reason": "unknown_acquire_flag"}, 2)

    deadline = time.monotonic() + min(MAX_ACQUIRE_TIMEOUT_S, acquire_timeout_s)

    # 1. Check persisted cooldown before any network call.
    cd_state, cd_doc = _read_cooldown_state(sessions_dir)
    if cd_state == "corrupt":
        return _emit({"status": "cooling_down", "reason": "corrupt_cooldown_state"}, 3)
    if cd_state == "active":
        code = cd_doc.get("http_status") if isinstance(cd_doc, dict) else None
        payload: Dict[str, Any] = {"status": "cooling_down", "reason": "cooldown_active"}
        if type(code) is int:
            payload["http_status"] = code
        return _emit(payload, 3)

    # 2. Check retained slot before any network call.
    if _slot_has_retained(sessions_dir):
        return _emit({"status": "denied", "reason": "slot_retained"}, 2)

    # 3. Require PROVIDER_REPO before create.
    provider_repo = _validate_provider_repo(os.environ.get("PROVIDER_REPO"))
    if provider_repo is None:
        return _emit({"status": "denied", "reason": "provider_repo_required"}, 2)

    # 4. Discover providers and run fail-closed caps + accounts + slots probe.
    providers, err = _discover_providers(provider_cmd, explicit_provider, deadline)
    if providers is None:
        return _emit({"status": "denied", "reason": err}, 2)

    chosen: Optional[Tuple[str, str, Dict[str, Any]]] = None
    saw_mode_b = False
    saw_saturated = False
    saw_contract_error = False

    for pid in providers:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return _emit({"status": "denied", "reason": "acquire_timeout"}, 2)
        rc, out, err_b, _ = _run_provider([provider_cmd, pid, "accounts"], timeout=rem)
        if rc != 0:
            code, ra, _ = _extract_http_and_retry(out, err_b)
            if code in QUIET_HTTP_CODES:
                _persist_cooldown(
                    sessions_dir, provider=pid, account=None, http_status=code,
                    handle=None, post_create=False, reason="accounts_cooldown", retry_after_s=ra,
                )
                return _emit({"status": "cooling_down", "http_status": code, "reason": "provider_cooldown"}, 3)
            saw_contract_error = True
            continue
        try:
            accounts = [
                line.strip()
                for line in out.decode("utf-8", errors="strict").splitlines()
                if line.strip()
            ]
        except UnicodeDecodeError:
            saw_contract_error = True
            continue
        if not accounts or not all(_ACCOUNT_RE.fullmatch(a) for a in accounts):
            saw_contract_error = True
            continue

        for account in accounts:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return _emit({"status": "denied", "reason": "acquire_timeout"}, 2)
            c_rc, c_out, c_err, _ = _run_provider([provider_cmd, pid, "caps", account], timeout=rem)
            if c_rc != 0:
                code, ra, _ = _extract_http_and_retry(c_out, c_err)
                if code in QUIET_HTTP_CODES:
                    _persist_cooldown(
                        sessions_dir, provider=pid, account=account, http_status=code,
                        handle=None, post_create=False, reason="caps_cooldown", retry_after_s=ra,
                    )
                    return _emit({"status": "cooling_down", "http_status": code, "reason": "provider_cooldown"}, 3)
                saw_contract_error = True
                continue
            caps_doc = _parse_json_bytes(c_out)
            if caps_doc is None:
                saw_contract_error = True
                continue
            mode_status, mode_reason = _validate_caps_doc(caps_doc)
            if mode_status == "mode_b":
                saw_mode_b = True
                continue
            if mode_status != "mode_a":
                saw_contract_error = True
                continue

            rem = deadline - time.monotonic()
            if rem <= 0:
                return _emit({"status": "denied", "reason": "acquire_timeout"}, 2)
            s_rc, s_out, s_err, _ = _run_provider([provider_cmd, pid, "slots", account], timeout=rem)
            if s_rc != 0:
                code, ra, _ = _extract_http_and_retry(s_out, s_err)
                if code in QUIET_HTTP_CODES:
                    _persist_cooldown(
                        sessions_dir, provider=pid, account=account, http_status=code,
                        handle=None, post_create=False, reason="slots_cooldown", retry_after_s=ra,
                    )
                    return _emit({"status": "cooling_down", "http_status": code, "reason": "provider_cooldown"}, 3)
                saw_contract_error = True
                continue
            slots_doc = _parse_json_bytes(s_out)
            parsed_slots = _validate_slots_doc(slots_doc) if slots_doc is not None else None
            if parsed_slots is None:
                saw_contract_error = True
                continue
            total_slots, _, _ = parsed_slots
            max_conc = caps_doc.get("max_concurrent")
            if type(max_conc) is int and total_slots >= max_conc:
                saw_saturated = True
                continue

            chosen = (pid, account, caps_doc)
            break
        if chosen is not None:
            break

    if chosen is None:
        if saw_saturated:
            return _emit({"status": "cooling_down", "reason": "pool_saturated"}, 3)
        if saw_mode_b and not saw_contract_error:
            return _emit({"status": "denied", "reason": "mode_b_not_implemented"}, 2)
        return _emit({"status": "denied", "reason": "provider_contract_unverified"}, 2)

    pid, account, caps_doc = chosen

    # 5. Atomic reserve-then-create.
    reserved, reserve_reason = _try_reserve_slot(sessions_dir)
    if not reserved:
        return _emit({"status": "denied", "reason": reserve_reason}, 2)

    slot_dir = sessions_dir / "slot"
    handle = f"h-{secrets.token_hex(16)}"
    correlation_id = f"workro-{secrets.token_hex(16)}"
    created_epoch = int(time.time())
    corr_supported = caps_doc.get("correlation_key") is True
    max_runtime_min = (max_runtime_s + 59) // 60
    effective_task = task_label or correlation_id

    reservation: Dict[str, Any] = {
        "handle": handle,
        "correlation_id": correlation_id,
        "provider": pid,
        "account": account,
        "created_at_epoch": created_epoch,
        "max_runtime_s": max_runtime_s,
        "create_sent": False,
        "correlation_key_supported": corr_supported,
    }
    try:
        _atomic_write_bytes(slot_dir / "pid", f"{os.getpid()}\n".encode("utf-8"), mode=0o600)
        _atomic_write_json(slot_dir / "reservation.json", reservation, mode=0o600)
    except OSError:
        _clear_slot(sessions_dir)
        return _emit({"status": "denied", "reason": "slot_write_failed"}, 2)

    rem = deadline - time.monotonic()
    if rem <= 0:
        _clear_slot(sessions_dir)
        return _emit({"status": "denied", "reason": "acquire_timeout"}, 2)

    # Mark create_sent=true and write slot/retained BEFORE invoking provider create.
    reservation["create_sent"] = True
    try:
        _atomic_write_json(slot_dir / "reservation.json", reservation, mode=0o600)
        _atomic_write_bytes(slot_dir / "retained", f"{correlation_id}\n".encode("utf-8"), mode=0o600)
    except OSError:
        return _emit({"ambiguous": True, "reason": "retained_write_failed"}, 5)

    create_argv = [
        provider_cmd,
        pid,
        "create",
        "--correlation-key",
        correlation_id,
        account,
        spec,
        image,
        effective_task,
        handle,
        str(max_runtime_min),
    ]
    c_rc, c_out, c_err, c_fail = _run_provider(
        create_argv,
        timeout=rem,
        extra_env={"PROVIDER_CALL": correlation_id},
    )

    if c_rc == 0:
        vm_id = _parse_create_vm_id(c_out)
        if vm_id is None:
            # Keep slot/retained: VM may have been created.
            return _emit({"ambiguous": True, "reason": "invalid_create_output"}, 5)
        reservation["vm_id"] = vm_id
        session_dir = sessions_dir / handle
        try:
            _atomic_write_json(slot_dir / "reservation.json", reservation, mode=0o600)
            os.mkdir(session_dir, 0o700)
            os.chmod(session_dir, 0o700)
            session_doc = {
                "handle": handle,
                "provider": pid,
                "account": account,
                "vm_id": vm_id,
                "correlation_id": correlation_id,
                "mode": "A",
                "created_at_epoch": created_epoch,
                "max_runtime_s": max_runtime_s,
                "quiet_stop": False,
            }
            _atomic_write_json(session_dir / "session.json", session_doc, mode=0o600)
        except OSError:
            return _emit({"ambiguous": True, "reason": "session_write_failed"}, 5)
        return _emit({"status": "leased", "handle": handle}, 0)

    http_status, retry_after, resp_doc = _extract_http_and_retry(c_out, c_err)
    is_ambiguous = bool(isinstance(resp_doc, dict) and resp_doc.get("ambiguous") is True)
    is_post_create = bool(isinstance(resp_doc, dict) and resp_doc.get("post_create") is True)

    if c_rc == 2 and not is_ambiguous and not is_post_create:
        # Provider confirmed zero external requests (local/egress refusal).
        _clear_slot(sessions_dir, expected_handle=handle)
        raw_reason = resp_doc.get("reason") if isinstance(resp_doc, dict) else None
        reason = _redact(raw_reason, (account, handle, correlation_id)) if type(raw_reason) is str else "create_denied"
        return _emit({"status": "denied", "reason": reason or "create_denied"}, 2)

    if c_rc in (3, 4) and (http_status in QUIET_HTTP_CODES or c_rc == 3):
        eff_code = http_status if http_status in QUIET_HTTP_CODES else 429
        if is_ambiguous or is_post_create:
            _persist_cooldown(
                sessions_dir, provider=pid, account=account, http_status=eff_code,
                handle=handle, post_create=True, reason="create_post_cooldown", retry_after_s=retry_after,
            )
            return _emit({"ambiguous": True, "http_status": eff_code, "reason": "create_ambiguous_cooldown"}, 4)
        # Confirmed pre-create 401/403/429: clear slot/retained and persist cooldown.
        _persist_cooldown(
            sessions_dir, provider=pid, account=account, http_status=eff_code,
            handle=None, post_create=False, reason="create_pre_cooldown", retry_after_s=retry_after,
        )
        _clear_slot(sessions_dir, expected_handle=handle)
        return _emit({"status": "cooling_down", "http_status": eff_code, "reason": "provider_cooldown"}, 3)

    if c_rc == 4 and not is_ambiguous and not is_post_create and (http_status is None or http_status in DENY_HTTP_CODES):
        _clear_slot(sessions_dir, expected_handle=handle)
        payload = {"status": "denied", "reason": "create_denied"}
        if http_status is not None:
            payload["http_status"] = http_status
        return _emit(payload, 4)

    # rc 5, timeout, signal, 5xx, or unexpected rc: KEEP slot/retained!
    if http_status in QUIET_HTTP_CODES:
        _persist_cooldown(
            sessions_dir, provider=pid, account=account, http_status=http_status,
            handle=handle, post_create=True, reason="create_unknown_cooldown", retry_after_s=retry_after,
        )
    out_payload: Dict[str, Any] = {
        "ambiguous": True,
        "reason": c_fail or "create_unknown",
    }
    if type(http_status) is int:
        out_payload["http_status"] = http_status
    return _emit(out_payload, 5)


def _validate_exec_json_doc(doc: Dict[str, Any], sensitive: Sequence[Optional[str]]) -> Optional[Dict[str, Any]]:
    status = doc.get("status")
    if type(status) is not str or status not in _VALID_RUN_STATUSES:
        return None
    for int_f in ("exit_code", "raw_rc", "http_status"):
        v = doc.get(int_f)
        if v is not None and type(v) is not int:
            return None
    dur = doc.get("duration_ms")
    if dur is not None and (type(dur) is not int or dur < 0):
        return None
    sig = doc.get("signal")
    if sig is not None and not (type(sig) is int or (type(sig) is str and bool(sig) and sig == sig.strip())):
        return None
    for bool_f in ("timed_out", "oom_killed", "truncated", "invalid_utf8", "ambiguous"):
        v = doc.get(bool_f)
        if v is not None and type(v) is not bool:
            return None
    for str_f in ("stdout", "stderr", "error"):
        v = doc.get(str_f)
        if v is not None and type(v) is not str:
            return None

    normalized: Dict[str, Any] = {
        "status": status,
        "exit_code": doc.get("exit_code"),
        "signal": sig,
        "timed_out": bool(doc.get("timed_out", status == "timeout")),
        "oom_killed": bool(doc.get("oom_killed", False)),
        "truncated": bool(doc.get("truncated", False)),
        "invalid_utf8": bool(doc.get("invalid_utf8", False)),
        "stdout": doc.get("stdout") or "",
        "stderr": doc.get("stderr") or "",
        "error": _redact(doc.get("error") or "", sensitive),
        "duration_ms": dur,
        "raw_rc": doc.get("raw_rc"),
        "http_status": doc.get("http_status"),
        "ambiguous": bool(doc.get("ambiguous", False)),
    }
    return normalized


def _cmd_run(argv: Sequence[str], provider_cmd: str, sessions_dir: Path) -> int:
    if not argv:
        return _emit({"status": "error", "error": "missing_handle"}, 2)
    handle = argv[0]
    if not _HANDLE_RE.fullmatch(handle):
        return _emit({"status": "error", "error": "invalid_handle"}, 2)

    tarball_raw: Optional[str] = None
    suite_cmd: Optional[str] = None
    timeout_raw: Optional[str] = None

    idx = 1
    while idx < len(argv):
        tok = argv[idx]
        if tok in ("--tarball", "--suite-cmd", "--timeout"):
            if idx + 1 >= len(argv):
                return _emit({"status": "error", "error": "missing_flag_value"}, 2)
            val = argv[idx + 1]
            if tok == "--tarball":
                tarball_raw = val
            elif tok == "--suite-cmd":
                suite_cmd = val
            elif tok == "--timeout":
                timeout_raw = val
            idx += 2
            continue
        return _emit({"status": "error", "error": "unknown_run_flag"}, 2)

    # Strict integer 1..600s validation (no clamping).
    if type(timeout_raw) is not str or not _DECIMAL_INT_RE.fullmatch(timeout_raw):
        return _emit({"status": "error", "error": "invalid_timeout"}, 2)
    suite_timeout = int(timeout_raw)
    if not (MIN_SUITE_TIMEOUT_S <= suite_timeout <= MAX_SUITE_TIMEOUT_S):
        return _emit({"status": "error", "error": "invalid_timeout"}, 2)

    if type(suite_cmd) is not str or not suite_cmd or "\x00" in suite_cmd:
        return _emit({"status": "error", "error": "invalid_suite_cmd"}, 2)

    tarball = _validate_tarball(tarball_raw or "")
    if tarball is None:
        return _emit({"status": "error", "error": "invalid_tarball"}, 2)

    provider_repo = _validate_provider_repo(os.environ.get("PROVIDER_REPO"))
    if provider_repo is None:
        return _emit({"status": "error", "error": "provider_repo_required"}, 2)

    # Check persisted cooldown BEFORE any provider call.
    cd_state, cd_doc = _read_cooldown_state(sessions_dir)
    if cd_state == "corrupt":
        return _emit({"status": "error", "error": "corrupt_cooldown_state", "ambiguous": True}, 3)
    if cd_state == "active":
        code = cd_doc.get("http_status") if isinstance(cd_doc, dict) else None
        payload: Dict[str, Any] = {"status": "error", "error": "cooldown_active"}
        if type(code) is int:
            payload["http_status"] = code
        return _emit(payload, 3)

    session_path = sessions_dir / handle / "session.json"
    if not _path_within(sessions_dir, session_path):
        return _emit({"status": "error", "error": "invalid_handle"}, 2)
    try:
        session = _read_json_nofollow(session_path)
    except (OSError, ValueError, UnicodeDecodeError):
        return _emit({"status": "error", "error": "unknown_handle"}, 2)

    if session.get("handle") != handle:
        return _emit({"status": "error", "error": "handle_mismatch"}, 2)
    if session.get("quiet_stop") is True:
        payload = {"status": "error", "error": "quiet_stop_active"}
        qs_code = session.get("quiet_stop_http_status")
        if type(qs_code) is int:
            payload["http_status"] = qs_code
        return _emit(payload, 3)
    if session.get("mode") != "A":
        return _emit({"status": "error", "error": "mode_b_not_implemented"}, 2)

    pid = session.get("provider")
    account = session.get("account")
    vm_id = session.get("vm_id")
    if (
        type(pid) is not str
        or not _PROVIDER_ID_RE.fullmatch(pid)
        or type(account) is not str
        or not _ACCOUNT_RE.fullmatch(account)
        or type(vm_id) is not str
        or not _VM_ID_RE.fullmatch(vm_id)
    ):
        return _emit({"status": "error", "error": "corrupt_session"}, 2)

    sensitive = (vm_id, account, handle, str(tarball), provider_cmd)
    deadline = time.monotonic() + float(suite_timeout) + EXEC_OVERHEAD_S

    # Step 1: push tarball.
    rem = deadline - time.monotonic()
    if rem <= 0:
        return _emit({"status": "error", "timed_out": True, "error": "run_budget_exhausted", "ambiguous": True}, 4)
    remote_tar = f"/tmp/workro-{handle}.tar"
    p_rc, p_out, p_err, p_fail = _run_provider(
        [provider_cmd, pid, "push", vm_id, str(tarball), remote_tar],
        timeout=min(PUSH_TIMEOUT_CAP_S, rem),
    )
    if p_rc != 0:
        code, ra, _ = _extract_http_and_retry(p_out, p_err)
        if code in QUIET_HTTP_CODES:
            _persist_cooldown(
                sessions_dir, provider=pid, account=account, http_status=code,
                handle=handle, post_create=True, reason="push_cooldown", retry_after_s=ra,
            )
            _mark_handle_quiet_stop(sessions_dir, handle, http_status=code)
            return _emit(
                {
                    "status": "error",
                    "error": "provider_cooldown_triggered",
                    "http_status": code,
                    "ambiguous": True,
                },
                3 if code == 429 else 4,
            )
        if p_rc == 2:
            return _emit({"status": "error", "error": "push_denied"}, 2)
        return _emit(
            {
                "status": "error",
                "error": p_fail or "push_failed",
                "http_status": code,
                "ambiguous": True,
            },
            4,
        )

    # Step 2: exec-json with isolated tarfile data-filter wrapper.
    rem = deadline - time.monotonic()
    if rem <= 0:
        return _emit({"status": "error", "timed_out": True, "error": "run_budget_exhausted", "ambiguous": True}, 4)
    wrapper_cmd = (
        f"python3 -c {shlex.quote(_REMOTE_EXTRACT_AND_RUN_PY)} "
        f"{shlex.quote(remote_tar)} {shlex.quote(suite_cmd)}"
    )
    e_rc, e_out, e_err, e_fail = _run_provider(
        [provider_cmd, pid, "exec-json", vm_id, str(suite_timeout), wrapper_cmd],
        timeout=rem,
        max_stdout_bytes=EXEC_MAX_STDOUT_BYTES,
    )

    # Check for 401/403/429 from top-level provider response (never from suite stdout!).
    e_doc = _parse_json_bytes(e_out)
    top_http: Optional[int] = None
    top_ra: Optional[int] = None
    if e_doc is not None:
        if type(e_doc.get("http_status")) is int:
            top_http = e_doc["http_status"]
        if type(e_doc.get("retry_after")) is int and 0 <= e_doc["retry_after"] <= MAX_RETRY_AFTER_S:
            top_ra = e_doc["retry_after"]
    if e_rc != 0 and top_http is None:
        top_http, top_ra, _ = _extract_http_and_retry(b"", e_err)

    if top_http in QUIET_HTTP_CODES and (
        e_rc != 0 or (isinstance(e_doc, dict) and e_doc.get("status") in (None, "error", "cooling_down"))
    ):
        _persist_cooldown(
            sessions_dir, provider=pid, account=account, http_status=top_http,
            handle=handle, post_create=True, reason="exec_cooldown", retry_after_s=top_ra,
        )
        _mark_handle_quiet_stop(sessions_dir, handle, http_status=top_http)
        return _emit(
            {
                "status": "error",
                "error": "provider_cooldown_triggered",
                "http_status": top_http,
                "ambiguous": True,
            },
            3 if top_http == 429 else 4,
        )

    if e_rc is None:
        return _emit(
            {
                "status": "error",
                "timed_out": (e_fail == "provider_timeout"),
                "truncated": (e_fail == "output_overflow"),
                "error": e_fail or "exec_failed",
                "ambiguous": True,
            },
            4,
        )

    if e_rc == 2:
        return _emit({"status": "error", "error": "exec_denied"}, 2)

    if e_rc == 0:
        if e_doc is None:
            return _emit({"status": "error", "error": "malformed_exec_json", "ambiguous": True}, 4)
        normalized = _validate_exec_json_doc(e_doc, sensitive)
        if normalized is None:
            return _emit({"status": "error", "error": "invalid_exec_json_schema", "ambiguous": True}, 4)
        return _emit(normalized, 0)

    err_msg = "exec_provider_error"
    if isinstance(e_doc, dict) and type(e_doc.get("error")) is str and e_doc["error"]:
        err_msg = _redact(e_doc["error"], sensitive) or err_msg
    return _emit(
        {
            "status": "error",
            "error": err_msg,
            "raw_rc": e_rc,
            "http_status": top_http,
            "ambiguous": True,
        },
        4,
    )


def _cmd_release(argv: Sequence[str], provider_cmd: str, sessions_dir: Path) -> int:
    # Ignore INT/TERM/HUP throughout teardown.
    for sig_name in ("SIGINT", "SIGTERM", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, signal.SIG_IGN)
            except (OSError, ValueError):
                pass

    if not argv:
        return _emit({"status": "denied", "reason": "invalid_handle"}, 2)
    handle = argv[0]
    if not _HANDLE_RE.fullmatch(handle):
        return _emit({"status": "denied", "reason": "invalid_handle"}, 2)

    delete_timeout_s = DEFAULT_DELETE_TIMEOUT_S
    idx = 1
    while idx < len(argv):
        tok = argv[idx]
        if tok == "--delete-timeout" and idx + 1 < len(argv) and _DECIMAL_INT_RE.fullmatch(argv[idx + 1]):
            val = int(argv[idx + 1])
            if 1 <= val <= int(MAX_DELETE_TIMEOUT_S):
                delete_timeout_s = float(val)
                idx += 2
                continue
        return _emit({"status": "denied", "reason": "invalid_release_args"}, 2)

    session_dir = sessions_dir / handle
    if not _path_within(sessions_dir, session_dir):
        return _emit({"status": "denied", "reason": "invalid_handle"}, 2)

    # Always wipe local run_tmp first (zero network calls).
    _remove_dir_safe(session_dir / "run_tmp")

    # Check persisted cooldown BEFORE any delete network call.
    cd_state, cd_doc = _read_cooldown_state(sessions_dir)
    if cd_state in ("active", "corrupt"):
        payload: Dict[str, Any] = {
            "ambiguous": True,
            "handle": handle,
            "reason": "cooldown_active" if cd_state == "active" else "corrupt_cooldown_state",
        }
        code = cd_doc.get("http_status") if isinstance(cd_doc, dict) else None
        if type(code) is int:
            payload["http_status"] = code
        return _emit(payload, 4)

    session_path = session_dir / "session.json"
    try:
        session = _read_json_nofollow(session_path)
    except (OSError, ValueError, UnicodeDecodeError):
        return _emit({"ambiguous": True, "handle": handle, "reason": "session_missing"}, 5)

    if session.get("handle") != handle:
        return _emit({"ambiguous": True, "handle": handle, "reason": "handle_mismatch"}, 5)

    if session.get("quiet_stop") is True:
        payload = {"ambiguous": True, "handle": handle, "reason": "quiet_stop_active"}
        qs_code = session.get("quiet_stop_http_status")
        if type(qs_code) is int:
            payload["http_status"] = qs_code
        return _emit(payload, 4)

    pid = session.get("provider")
    account = session.get("account")
    vm_id = session.get("vm_id")
    if (
        type(pid) is not str
        or not _PROVIDER_ID_RE.fullmatch(pid)
        or type(account) is not str
        or not _ACCOUNT_RE.fullmatch(account)
        or type(vm_id) is not str
        or not _VM_ID_RE.fullmatch(vm_id)
    ):
        return _emit({"ambiguous": True, "handle": handle, "reason": "corrupt_session"}, 5)

    # Single bounded delete (<= 120s), never retried.
    d_rc, d_out, d_err, d_fail = _run_provider(
        [provider_cmd, pid, "delete", vm_id, account],
        timeout=min(MAX_DELETE_TIMEOUT_S, delete_timeout_s),
    )

    if d_rc == 0:
        _clear_slot(sessions_dir, expected_handle=handle)
        _remove_dir_safe(session_dir)
        return _emit({"status": "released", "handle": handle}, 0)

    code, ra, _ = _extract_http_and_retry(d_out, d_err)
    if code in QUIET_HTTP_CODES:
        _persist_cooldown(
            sessions_dir, provider=pid, account=account, http_status=code,
            handle=handle, post_create=True, reason="delete_cooldown", retry_after_s=ra,
        )
        _mark_handle_quiet_stop(sessions_dir, handle, http_status=code)
        return _emit({"ambiguous": True, "http_status": code, "handle": handle, "reason": "delete_cooldown"}, 4)

    out_payload: Dict[str, Any] = {
        "ambiguous": True,
        "handle": handle,
        "reason": d_fail or "delete_unconfirmed",
    }
    if type(code) is int:
        out_payload["http_status"] = code
    return _emit(out_payload, 5)


def _parse_list_output(stdout: bytes) -> Optional[List[Tuple[str, str, str]]]:
    """Parse provider list output as either JSON or tab-separated `<vm_id>\\t<corr_id>\\t<own|foreign>`."""
    try:
        text = stdout.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError:
        return None
    if not text:
        return []
    if text.startswith("[") or text.startswith("{"):
        try:
            parsed = json.loads(text, object_pairs_hook=_unique_object)
        except (ValueError, RecursionError):
            return None
        items = parsed.get("machines") if type(parsed) is dict else parsed
        if type(items) is not list:
            return None
        rows: List[Tuple[str, str, str]] = []
        for item in items:
            if type(item) is not dict:
                return None
            vid = item.get("vm_id") or item.get("id")
            cid = item.get("correlation_id") or item.get("task") or ""
            own = item.get("ownership", "own")
            if type(vid) is not str or not _VM_ID_RE.fullmatch(vid):
                return None
            if type(cid) is not str or own not in ("own", "foreign"):
                return None
            rows.append((vid, cid, own))
        return rows

    rows = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = raw_line.split("\t")
        if len(parts) < 3:
            return None
        vid, cid, own = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if not _VM_ID_RE.fullmatch(vid) or own not in ("own", "foreign"):
            return None
        rows.append((vid, cid, own))
    return rows


def _cmd_reconcile(argv: Sequence[str], provider_cmd: str, sessions_dir: Path) -> int:
    if argv:
        return _emit({"status": "denied", "reason": "unknown_reconcile_args"}, 2)

    # Never reconcile while cooldown is active.
    cd_state, cd_doc = _read_cooldown_state(sessions_dir)
    if cd_state in ("active", "corrupt"):
        payload: Dict[str, Any] = {
            "status": "cooling_down",
            "reason": "cooldown_active" if cd_state == "active" else "corrupt_cooldown_state",
        }
        code = cd_doc.get("http_status") if isinstance(cd_doc, dict) else None
        if type(code) is int:
            payload["http_status"] = code
        return _emit(payload, 3)

    slot_dir = sessions_dir / "slot"
    try:
        st_slot = os.lstat(slot_dir)
    except FileNotFoundError:
        return _emit({"status": "reconciled", "deleted": 0, "reason": "no_slot"}, 0)
    except OSError:
        return _emit({"ambiguous": True, "reason": "slot_unreadable"}, 5)
    if stat.S_ISLNK(st_slot.st_mode) or not stat.S_ISDIR(st_slot.st_mode):
        return _emit({"ambiguous": True, "reason": "slot_invalid"}, 5)

    try:
        res = _read_json_nofollow(slot_dir / "reservation.json")
    except (OSError, ValueError, UnicodeDecodeError):
        return _emit({"ambiguous": True, "reason": "reservation_unreadable"}, 5)

    if res.get("correlation_key_supported") is not True:
        return _emit({"status": "denied", "reason": "manual_reconcile_required"}, 2)

    pid = res.get("provider")
    account = res.get("account")
    corr_id = res.get("correlation_id")
    handle = res.get("handle")
    recorded_vm_id = res.get("vm_id")
    if (
        type(pid) is not str
        or not _PROVIDER_ID_RE.fullmatch(pid)
        or type(account) is not str
        or not _ACCOUNT_RE.fullmatch(account)
        or type(corr_id) is not str
        or not _CORRELATION_ID_RE.fullmatch(corr_id)
    ):
        return _emit({"ambiguous": True, "reason": "reservation_invalid"}, 5)

    l_rc, l_out, l_err, l_fail = _run_provider(
        [provider_cmd, pid, "list", account, corr_id],
        timeout=DEFAULT_DELETE_TIMEOUT_S,
    )
    if l_rc != 0:
        code, ra, _ = _extract_http_and_retry(l_out, l_err)
        if code in QUIET_HTTP_CODES:
            _persist_cooldown(
                sessions_dir, provider=pid, account=account, http_status=code,
                handle=handle if type(handle) is str else None, post_create=True,
                reason="reconcile_list_cooldown", retry_after_s=ra,
            )
            return _emit({"ambiguous": True, "http_status": code, "reason": "reconcile_cooldown"}, 4)
        return _emit({"ambiguous": True, "reason": l_fail or "reconcile_list_failed"}, 5)

    rows = _parse_list_output(l_out)
    if rows is None:
        return _emit({"ambiguous": True, "reason": "reconcile_list_malformed"}, 5)

    matches = [
        vid
        for vid, row_cid, own in rows
        if own == "own" and (row_cid == corr_id or (recorded_vm_id is not None and vid == recorded_vm_id))
    ]

    deleted = 0
    for vid in matches:
        d_rc, d_out, d_err, d_fail = _run_provider(
            [provider_cmd, pid, "delete", vid, account],
            timeout=DEFAULT_DELETE_TIMEOUT_S,
        )
        if d_rc != 0:
            code, ra, _ = _extract_http_and_retry(d_out, d_err)
            if code in QUIET_HTTP_CODES:
                _persist_cooldown(
                    sessions_dir, provider=pid, account=account, http_status=code,
                    handle=handle if type(handle) is str else None, post_create=True,
                    reason="reconcile_delete_cooldown", retry_after_s=ra,
                )
                return _emit({"ambiguous": True, "http_status": code, "reason": "reconcile_delete_cooldown"}, 4)
            return _emit({"ambiguous": True, "reason": d_fail or "reconcile_delete_unconfirmed"}, 5)
        deleted += 1

    # Confirmed: either all matched VMs deleted with rc 0, or confirmed 0 matching VMs.
    if type(handle) is str and _HANDLE_RE.fullmatch(handle):
        _remove_dir_safe(sessions_dir / handle)
    _remove_dir_safe(slot_dir)
    return _emit({"status": "reconciled", "deleted": deleted}, 0)


def main(argv: Optional[Sequence[str]] = None) -> int:
    # Hard prohibition: reject legacy static SSH key env vars with zero provider calls.
    if any(k in os.environ for k in FORBIDDEN_LEGACY_KEY_VARS):
        return _emit({"status": "denied", "reason": "legacy_ssh_key_forbidden"}, 2)

    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return _emit({"status": "denied", "reason": "missing_verb"}, 2)
    verb, rest = args[0], args[1:]
    if verb not in ("acquire", "run", "release", "reconcile"):
        return _emit({"status": "denied", "reason": "unknown_verb"}, 2)

    provider_cmd = _validate_provider_cmd(os.environ.get("PROVIDER_CMD"))
    if provider_cmd is None:
        if verb == "run":
            return _emit({"status": "error", "error": "invalid_provider_cmd"}, 2)
        return _emit({"status": "denied", "reason": "invalid_provider_cmd"}, 2)

    state_base = _validate_state_base(os.environ.get("VM_STATE"))
    if state_base is None:
        if verb == "run":
            return _emit({"status": "error", "error": "invalid_vm_state"}, 2)
        return _emit({"status": "denied", "reason": "invalid_vm_state"}, 2)

    sessions_dir = _ensure_sessions_dir(state_base)
    if sessions_dir is None:
        if verb == "run":
            return _emit({"status": "error", "error": "vm_state_init_failed"}, 2)
        return _emit({"status": "denied", "reason": "vm_state_init_failed"}, 2)

    if verb == "acquire":
        return _cmd_acquire(rest, provider_cmd, sessions_dir)
    if verb == "run":
        return _cmd_run(rest, provider_cmd, sessions_dir)
    if verb == "release":
        return _cmd_release(rest, provider_cmd, sessions_dir)
    return _cmd_reconcile(rest, provider_cmd, sessions_dir)


if __name__ == "__main__":
    sys.exit(main())
