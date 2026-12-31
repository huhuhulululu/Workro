"""Stateless thin adapter for external VM lease entries (Python 3.9 stdlib only).

A leased LeaseResult is single-use for release: the first release attempt marks
that LeaseResult object consumed regardless of outcome and refuses reuse in any
adapter instance. A release that returns unknown leaves the lease for the
external entry/operator; persistence of 'release attempted' across process
restarts is the caller's ledger responsibility.
"""

import base64
import binascii
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
import errno
import fcntl
import fnmatch
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
from types import MappingProxyType
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from .accept_core import _redact_error_text
from .keyallow import _is_strict_command
from .lane_contract import (
    Attempt,
    Lease,
    Receipt,
    lane_may_go_live,
    lease_is_stale,
    validate_attempt,
    validate_lease,
    validate_receipt,
)
from .model_lineage import infer_family_from_model
from .policy import read_config_object, resolve_config_dir
from .schema import unique_object
from .vm_writer_cmd import (
    VM_WRITER_IDENTITY_MISMATCH,
    VM_WRITER_IDENTITY_MISSING,
    VM_WRITER_MODEL_NOT_ALLOWED,
    load_vm_writer_config,
    normalize_vm_writer_family,
    normalize_vm_writer_model,
    verify_vm_writer_identity,
)

DEFAULT_LONG_RUNNING_RULES = MappingProxyType({
    "min_minutes": 15,
    "kinds": frozenset({"ci_overflow", "full_suite", "build_matrix", "long_test"}),
})
MAX_ESTIMATED_MINUTES = 10080
MAX_TIMEOUT_S = 3600.0
MIN_SUITE_TIMEOUT_S = 1
MAX_SUITE_TIMEOUT_S = 600
DEFAULT_ACQUIRE_TIMEOUT_S = 90.0
MAX_ACQUIRE_TIMEOUT_S = 120.0
DEFAULT_RUN_OVERHEAD_S = 60.0
MIN_LEASE_MAX_RUNTIME_S = 60
MAX_LEASE_MAX_RUNTIME_S = 86400
INSTABOX_MAX_TTL_S = 7200
INSTABOX_TTL_MARGIN_S = 15 * 60
VM_LEASE_RUNTIME_EXCEEDED_REASON = "vm_lease_runtime_exceeds_max"
DEFAULT_MAX_OUTPUT_BYTES = 65536
MAX_OUTPUT_LIMIT = 1048576
QUIET_HTTP_CODES = frozenset({401, 403, 429})
DENY_HTTP_CODES = frozenset({400, 404, 422})
KEYLESS_ENV_ALLOWLIST = (
    "WORKRO_VM_STATE_BASE", "VM_STATE", "WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX",
    "WORKRO_REPO_POLICY", "WORKRO_CLOUD_LANE_FILE", "WORKRO_INSTABOX_BIN", "PROVIDER_REPO", "HOME",
)
FORBIDDEN_LEGACY_KEY_VARS = frozenset({"WORKRO_VM_SSH_KEY", "VM_SSH_KEY"})
FORBIDDEN_ENV_ALLOWLIST_VARS = frozenset({
    "SSH_AUTH_SOCK", "SSH_AGENT_PID", "WORKRO_VM_SSH_KEY", "VM_SSH_KEY",
})
_VALID_STATUSES = frozenset({"leased", "denied", "cooling_down", "unknown", "released"})
_VALID_RUN_STATUSES = frozenset({"exited", "timeout", "killed", "error"})
_CONSUME_LOCK = threading.Lock()


@dataclass(frozen=True)
class LeaseResult:
    status: str
    handle: Optional[str] = None
    reason: str = ""
    http_status: Optional[int] = None
    _consumed: bool = field(default=False, init=False, repr=False, compare=False)
    _raw_rc: Optional[int] = field(default=None, init=False, repr=False, compare=False)


@dataclass(frozen=True)
class RunResult:
    status: str
    exit_code: Optional[int] = None
    signal: Optional[Union[int, str]] = None
    timed_out: bool = False
    oom_killed: bool = False
    truncated: bool = False
    invalid_utf8: bool = False
    stdout: str = ""
    stderr: str = ""
    error: str = ""
    duration_ms: Optional[int] = None
    raw_rc: Optional[int] = None
    http_status: Optional[int] = None
    ambiguous: bool = False
    actual_model: Optional[str] = None
    actual_family: Optional[str] = None


def _clean_token(v, allow_dash=False):
    return (type(v) is str and bool(v) and v == v.strip() and (allow_dash or not v.startswith("-"))
            and not any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in v))


def _valid_timeout(v):
    if type(v) not in (int, float):
        return False
    try:
        val = float(v)
    except OverflowError:
        return False
    return math.isfinite(val) and 0 < val <= MAX_TIMEOUT_S


def _validate_args(args):
    if not isinstance(args, (list, tuple)) or any(type(x) is not str or "\x00" in x for x in args):
        raise ValueError("args must be a list or tuple of NUL-free strings")
    return list(args)


def valid_vm_image(image):
    """Allow template:<id> or a bare snapshot ID, not provider options or sentinel names."""
    return (type(image) is str and image != "default"
            and re.fullmatch(r"(?:template:)?[A-Za-z0-9][A-Za-z0-9._-]{0,127}", image) is not None)


def is_long_running(task, rules=DEFAULT_LONG_RUNNING_RULES):
    """Classify long-running tasks via explicit rule table; unknown/invalid -> False."""
    if not isinstance(task, Mapping) or not isinstance(rules, Mapping):
        return False
    minutes = task.get("estimated_minutes")
    if minutes is not None and (type(minutes) is not int or not (0 <= minutes <= MAX_ESTIMATED_MINUTES)):
        return False
    kinds = rules.get("kinds")
    if (isinstance(kinds, (list, tuple, set, frozenset))
            and _clean_token(task.get("kind"), True) and task["kind"] in kinds):
        return True
    threshold = rules.get("min_minutes")
    return (type(threshold) is int and 1 <= threshold <= MAX_ESTIMATED_MINUTES
            and minutes is not None and minutes >= threshold)


def _validate_entry(entry):
    if not _is_strict_command(entry):
        raise ValueError("lease entry rejected by strict command validator")
    try:
        st = os.lstat(entry)
    except OSError as exc:
        raise ValueError("lease entry is missing or unreadable") from exc
    if not stat.S_ISREG(st.st_mode) or not os.access(entry, os.X_OK):
        raise ValueError("lease entry must be a regular executable file")
    return entry


def load_lease_config(config_dir=None, env=None):
    """Load vm_lease_entry and optional vm_provider_cmd from WORKRO_CONFIG_DIR/config.json."""
    cfg = read_config_object(resolve_config_dir(config_dir=config_dir, env=env) / "config.json")
    entry = _validate_entry(cfg.get("vm_lease_entry"))
    raw_provider = cfg.get("vm_provider_cmd")
    provider_cmd = None if raw_provider is None else _validate_entry(raw_provider)
    return entry, provider_cmd


def load_lease_entry(config_dir=None, env=None):
    """Load and validate vm_lease_entry strictly from WORKRO_CONFIG_DIR/config.json."""
    return load_lease_config(config_dir=config_dir, env=env)[0]


def _has_forbidden_legacy_key_env(source_env):
    if source_env is None:
        return False
    return any(
        key in source_env and source_env.get(key) is not None
        for key in FORBIDDEN_LEGACY_KEY_VARS
    )


def _valid_suite_timeout(v):
    return type(v) is int and MIN_SUITE_TIMEOUT_S <= v <= MAX_SUITE_TIMEOUT_S


def _valid_run_overhead(v):
    if type(v) not in (int, float):
        return False
    try:
        val = float(v)
    except OverflowError:
        return False
    return math.isfinite(val) and 0.0 <= val <= MAX_TIMEOUT_S


def _resolve_acquire_max_runtime_s(
    remaining_s: Optional[float],
    *,
    margin_s: float = DEFAULT_RUN_OVERHEAD_S,
    provider: Optional[str] = None,
) -> Tuple[Optional[int], Optional[str]]:
    """Derive --max-runtime-s from remaining deadline time, refusing if above provider max.

    The instabox ceiling (with the entry's 15 minute margin) is applied only when the
    caller names ``provider="instabox"``; otherwise only the entry's accepted range
    (at most MAX_LEASE_MAX_RUNTIME_S) is checked and provider selection is left to the
    entry. The adapter never lists or probes providers itself.

    Returns ``(max_runtime_s, refusal_reason)``. When ``remaining_s`` is ``None`` (no
    deadline known), returns ``(None, None)`` so callers keep the entry's default behavior.
    Never silently clamps a lease below the dispatch (nor, for an explicit instabox
    request, inside instabox's entry margin).
    """
    if remaining_s is None or type(remaining_s) not in (int, float):
        return None, None
    rem = float(remaining_s)
    if not math.isfinite(rem):
        return (None, VM_LEASE_RUNTIME_EXCEEDED_REASON) if rem > 0 else (None, None)
    if rem <= 0:
        return None, None
    margin = max(0, int(math.ceil(float(margin_s))))
    requested = max(MIN_LEASE_MAX_RUNTIME_S, int(math.ceil(rem)) + margin)
    # Only an explicit instabox request is checked here. With automatic selection the
    # entry's provider loop decides which provider can grant the runtime (it skips
    # instabox when its capped lease is too short and moves on to later providers).
    if provider == "instabox":
        minutes = (requested + 59) // 60
        if minutes * 60 + INSTABOX_TTL_MARGIN_S > INSTABOX_MAX_TTL_S:
            return None, VM_LEASE_RUNTIME_EXCEEDED_REASON
    elif requested > MAX_LEASE_MAX_RUNTIME_S:
        return None, VM_LEASE_RUNTIME_EXCEEDED_REASON
    return requested, None


def _prepare_run_args(args, suite_timeout):
    clean = _validate_args(args)
    expected = str(suite_timeout)
    found = False
    idx = 0
    while idx < len(clean):
        tok = clean[idx]
        if tok == "--":
            break
        if tok == "--timeout":
            if idx + 1 >= len(clean) or clean[idx + 1] != expected:
                raise ValueError("conflicting --timeout in run args")
            found = True
            idx += 2
            continue
        if tok.startswith("--timeout="):
            if tok[len("--timeout="):] != expected:
                raise ValueError("conflicting --timeout in run args")
            found = True
        idx += 1
    if not found:
        clean.extend(["--timeout", expected])
    return clean


def _build_env(source_env, allowlist):
    if (not isinstance(allowlist, (list, tuple, set, frozenset))
            or any(not _clean_token(k, True) or "=" in k for k in allowlist)):
        raise ValueError("env_allowlist must be a collection of clean variable names")
    if any(k in FORBIDDEN_ENV_ALLOWLIST_VARS or k.startswith("SSH_") for k in allowlist):
        raise ValueError("env_allowlist contains forbidden variable")
    src = os.environ if source_env is None else source_env
    raw_path = src.get("PATH") or os.environ.get("PATH") or os.defpath
    out = {"PATH": raw_path if (type(raw_path) is str and "\x00" not in raw_path) else os.defpath}
    for key in allowlist:
        if key == "PATH":
            continue
        val = src.get(key)
        if type(val) is str and "\x00" not in val:
            out[key] = val
    return out


def _reap_process_group(proc, *, reap_timeout_s=2.0):
    """SIGKILL every process in proc's process group and wait/reap before returning."""
    deadline = time.monotonic() + max(0.0, float(reap_timeout_s))
    if os.name == "posix":
        pgid = proc.pid
        while True:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                break
            except PermissionError:
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError:
                        pass
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
                break
            if proc.poll() is None:
                try:
                    proc.wait(timeout=0.05)
                except subprocess.TimeoutExpired:
                    pass
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                break
            except PermissionError:
                pass
            except OSError:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)
    else:
        try:
            proc.kill()
        except OSError:
            pass
    if proc.poll() is None:
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()) + 0.1)
        except subprocess.TimeoutExpired:
            pass
        except OSError:
            pass


def _kill_process_group(proc, *, graceful_s=0.5, escalate_sig=None, reap_timeout_s=2.0):
    """Terminate a child process group cleanly (graceful signal, then SIGKILL + reap)."""
    if os.name != "posix":
        _reap_process_group(proc, reap_timeout_s=reap_timeout_s)
        return
    if graceful_s > 0:
        if escalate_sig is not None:
            term_s = min(0.1, graceful_s / 2.0)
            esc_s = max(0.0, graceful_s - term_s)
        else:
            term_s = graceful_s
            esc_s = 0.0
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            if proc.poll() is None:
                try:
                    proc.wait()
                except OSError:
                    pass
            return
        except OSError:
            pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=term_s)
            except subprocess.TimeoutExpired:
                pass
        else:
            try:
                _wait_process_group_exit(proc.pid, time.monotonic() + term_s, [], term_s)
            except subprocess.TimeoutExpired:
                pass
        if escalate_sig is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, escalate_sig)
            except ProcessLookupError:
                if proc.poll() is None:
                    try:
                        proc.wait()
                    except OSError:
                        pass
                return
            except OSError:
                pass
            if esc_s > 0 and proc.poll() is None:
                try:
                    proc.wait(timeout=esc_s)
                except subprocess.TimeoutExpired:
                    pass
    _reap_process_group(proc, reap_timeout_s=reap_timeout_s)


def _wait_process_group_exit(pgid, deadline, argv, timeout):
    """Wait until no processes remain in pgid; raise TimeoutExpired if deadline elapses."""
    while True:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass
        except OSError:
            return
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise subprocess.TimeoutExpired(argv, timeout)
        time.sleep(min(0.01, rem))


def _run_proc_capped(
    argv, timeout, env, max_stdout_bytes, *,
    capture_stderr=False, max_stderr_bytes=65536, on_spawn=None,
    graceful_kill_s=0.5, escalate_sig=None, cwd=None, write_stdin=None,
):
    """Run argv in its own process group/session with monotonic timeout, capped output, and full group reap."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    stderr_target = subprocess.PIPE if capture_stderr else subprocess.DEVNULL
    use_new_session = os.name == "posix"
    eff_escalate = (
        getattr(signal, "SIGUSR1", None)
        if (escalate_sig is None and graceful_kill_s > 0 and use_new_session)
        else escalate_sig
    )
    try:
        proc = subprocess.Popen(
            list(argv), shell=False, stdin=subprocess.PIPE if write_stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=stderr_target, env=env,
            cwd=cwd, start_new_session=use_new_session,
        )
    except OSError:
        return None, None, b"", "spawn_failed"
    out_chunks, err_chunks = [], []
    out_total, err_total = 0, 0
    try:
        if on_spawn is not None:
            on_spawn(proc)
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ, data="stdout")
            active_fds = 1
            if proc.stdin is not None:
                os.set_blocking(proc.stdin.fileno(), False)
                sel.register(proc.stdin, selectors.EVENT_WRITE, data="stdin")
                active_fds += 1
            if capture_stderr and proc.stderr is not None:
                sel.register(proc.stderr, selectors.EVENT_READ, data="stderr")
                active_fds += 1
            while active_fds > 0:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                events = sel.select(rem)
                if not events:
                    raise subprocess.TimeoutExpired(argv, timeout)
                for key, _ in events:
                    fd = key.fileobj.fileno()
                    if key.data == "stdin":
                        if write_stdin(fd):
                            sel.unregister(key.fileobj)
                            key.fileobj.close()
                            active_fds -= 1
                    elif key.data == "stdout":
                        data = os.read(fd, min(4096, max_stdout_bytes - out_total + 1))
                        if not data:
                            active_fds -= 1
                            sel.unregister(key.fileobj)
                            continue
                        out_total += len(data)
                        if out_total > max_stdout_bytes:
                            _kill_process_group(proc, graceful_s=graceful_kill_s, escalate_sig=eff_escalate)
                            return None, None, b"".join(err_chunks), "output_overflow"
                        out_chunks.append(data)
                    else:
                        data = os.read(fd, 4096)
                        if not data:
                            active_fds -= 1
                            sel.unregister(key.fileobj)
                            continue
                        if err_total < max_stderr_bytes:
                            keep = data[: max_stderr_bytes - err_total]
                            err_chunks.append(keep)
                            err_total += len(keep)
        rc = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        if use_new_session:
            _wait_process_group_exit(proc.pid, deadline, argv, timeout)
    except subprocess.TimeoutExpired:
        _kill_process_group(proc, graceful_s=graceful_kill_s, escalate_sig=eff_escalate)
        return None, None, b"".join(err_chunks), "outer_timeout"
    except OSError:
        _kill_process_group(proc, graceful_s=graceful_kill_s, escalate_sig=eff_escalate)
        return None, None, b"".join(err_chunks), "exec_failed"
    except BaseException:
        try:
            _kill_process_group(proc, graceful_s=graceful_kill_s, escalate_sig=eff_escalate)
        except BaseException:
            _reap_process_group(proc)
        raise
    finally:
        if on_spawn is not None:
            on_spawn(None)
        if proc.stdin is not None:
            proc.stdin.close()
        proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
    return rc, b"".join(out_chunks), b"".join(err_chunks), None


def _run_capped_detail(argv, timeout, env, max_bytes):
    rc, raw, _, fail_reason = _run_proc_capped(argv, timeout, env, max_bytes)
    return rc, raw, fail_reason


def _run_capped(argv, timeout, env, max_bytes):
    rc, raw, _ = _run_capped_detail(argv, timeout, env, max_bytes)
    return rc, raw


def _decode_json_object(raw, *, allow_empty=False):
    """Strictly decode UTF-8 bytes into a single duplicate-key-free JSON object."""
    try:
        text = raw.decode("utf-8", errors="strict").strip()
        if not text:
            return {} if allow_empty else None
        doc = json.loads(text, object_pairs_hook=unique_object)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return doc if type(doc) is dict else None


def _parse_output(raw):
    doc = _decode_json_object(raw, allow_empty=True)
    if (doc is None
            or ("ambiguous" in doc and type(doc["ambiguous"]) is not bool)
            or (doc.get("http_status") is not None and type(doc["http_status"]) is not int)
            or (doc.get("status") is not None
                and (type(doc["status"]) is not str or doc["status"] not in _VALID_STATUSES))
            or (doc.get("handle") is not None and not _clean_token(doc["handle"]))
            or (doc.get("reason") is not None and type(doc["reason"]) is not str)):
        return None
    return doc


def _validate_run_output(doc):
    if type(doc) is not dict:
        return None
    status = doc.get("status")
    if type(status) is not str or status not in _VALID_RUN_STATUSES:
        return None
    sig = doc.get("signal")
    if sig is not None and not (type(sig) is int or (type(sig) is str and bool(sig) and sig == sig.strip())):
        return None
    if any(doc.get(k) is not None and type(doc.get(k)) is not int for k in ("exit_code", "raw_rc", "http_status")):
        return None
    if doc.get("duration_ms") is not None and (type(doc["duration_ms"]) is not int or doc["duration_ms"] < 0):
        return None
    if doc.get("v") is not None and (type(doc["v"]) is not int or doc["v"] < 1):
        return None
    if any(doc.get(k) is not None and type(doc.get(k)) is not bool
           for k in ("timed_out", "oom_killed", "truncated", "invalid_utf8", "ambiguous")):
        return None
    if any(doc.get(k) is not None and type(doc.get(k)) is not str
           for k in ("stdout", "stderr", "error", "reason", "actual_model", "actual_family")):
        return None
    return doc


def _parse_run_output(raw):
    return _validate_run_output(_decode_json_object(raw, allow_empty=False))


def _map_run_result(rc, doc, *, fail_reason=None):
    if rc is None:
        err = fail_reason or "run_failed"
        return RunResult(
            status="error", timed_out=(err == "outer_timeout"),
            truncated=(err == "output_overflow"), error=err, ambiguous=True,
        )
    if rc not in (0, 2, 3, 4):
        code = doc.get("http_status") if isinstance(doc, dict) else None
        return RunResult(status="error", error=f"unexpected_rc_{rc}", raw_rc=rc, http_status=code, ambiguous=True)
    if doc is None:
        return RunResult(status="error", error="malformed_run_output", raw_rc=rc, ambiguous=True)

    st = doc["status"]
    timed_out_raw = doc.get("timed_out")
    base = {
        "exit_code": doc.get("exit_code"),
        "signal": doc.get("signal"),
        "timed_out": timed_out_raw if timed_out_raw is not None else (st == "timeout"),
        "oom_killed": bool(doc.get("oom_killed", False)),
        "truncated": bool(doc.get("truncated", False)),
        "invalid_utf8": bool(doc.get("invalid_utf8", False)),
        "stdout": doc.get("stdout") or "",
        "stderr": doc.get("stderr") or "",
        "error": doc.get("error") or doc.get("reason") or "",
        "duration_ms": doc.get("duration_ms"),
        "raw_rc": doc.get("raw_rc") if doc.get("raw_rc") is not None else rc,
        "http_status": doc.get("http_status"),
        "ambiguous": bool(doc.get("ambiguous", False)),
        "actual_model": doc.get("actual_model"),
        "actual_family": doc.get("actual_family"),
    }

    def _build(status, **overrides):
        return RunResult(status=status, **{**base, **overrides})

    if base["ambiguous"]:
        return _build("error", error=base["error"] or "ambiguous_run_result", ambiguous=True)
    if rc in (2, 3, 4):
        contradictory = st != "error"
        default_err = f"contradictory_run_rc_{rc}" if contradictory else f"run_rc_{rc}"
        return _build("error", error=base["error"] or default_err, ambiguous=contradictory)

    # rc == 0 and not ambiguous
    bad_http = base["http_status"] not in (None, 200)
    if st == "exited":
        if base["exit_code"] is None or base["timed_out"] or base["oom_killed"] or base["error"] or bad_http:
            return _build("error", error=base["error"] or "contradictory_exited_result", ambiguous=True)
        return _build("exited", timed_out=False, oom_killed=False, error="", ambiguous=False)
    if st == "timeout":
        if timed_out_raw is False or bad_http:
            return _build("error", error=base["error"] or "contradictory_timeout_result", ambiguous=True)
        return _build("timeout", timed_out=True, ambiguous=False)
    if st == "killed":
        if bad_http:
            return _build("error", error=base["error"] or "contradictory_killed_result", ambiguous=True)
        return _build("killed", ambiguous=False)
    return _build("error", error=base["error"] or "run_error", ambiguous=False)


def _with_raw_rc(res: LeaseResult, rc: Optional[int]) -> LeaseResult:
    object.__setattr__(res, "_raw_rc", rc)
    return res


def _map_result(mode, rc, doc, handle=None):
    if rc is None or doc is None or rc not in (0, 2, 3, 4) or doc.get("ambiguous"):
        code = doc.get("http_status") if isinstance(doc, dict) else None
        return _with_raw_rc(LeaseResult("unknown", handle=handle, reason="unknown", http_status=code), rc)
    st, code, reason = doc.get("status"), doc.get("http_status"), doc.get("reason") or ""
    body_h = doc.get("handle")
    if mode == "release" and body_h is not None and body_h != handle:
        return _with_raw_rc(LeaseResult("unknown", handle=handle, reason="handle_mismatch", http_status=code), rc)
    if mode == "acquire" and rc == 0 and st in (None, "leased") and code in (None, 200, 201, 202) and body_h:
        return _with_raw_rc(LeaseResult("leased", handle=body_h, reason=reason, http_status=code), rc)
    if mode == "release" and rc == 0 and st in (None, "released") and code in (None, 200, 202, 204, 404):
        return _with_raw_rc(LeaseResult("released", handle=handle, reason=reason, http_status=code), rc)
    if (mode == "release" or body_h is None) and (
        (rc == 3 and st in (None, "cooling_down") and code in (None, 401, 403, 429))
        or (rc == 4 and code in QUIET_HTTP_CODES and st in (None, "cooling_down", "denied"))
    ):
        return _with_raw_rc(LeaseResult("cooling_down", handle=handle, reason=reason or "cooling_down", http_status=code), rc)
    if (mode == "release" or body_h is None) and st in (None, "denied") and (
        (rc == 2 and code is None) or (rc == 4 and (code is None or code in DENY_HTTP_CODES))
    ):
        return _with_raw_rc(LeaseResult("denied", handle=handle, reason=reason or f"{mode}_denied", http_status=code), rc)
    return _with_raw_rc(LeaseResult("unknown", handle=handle, reason=reason or f"contradictory_{mode}", http_status=code), rc)


class VMLeaseAdapter:
    """Thin wrapper over an external VM lease entry loaded strictly from operator config."""

    def __init__(self, *, config_dir=None, env=None, timeout=None, env_allowlist=(),
                 max_output_bytes=DEFAULT_MAX_OUTPUT_BYTES):
        if timeout is not None and not _valid_timeout(timeout):
            raise ValueError("timeout must be a finite number in (0, 3600]")
        if type(max_output_bytes) is not int or not (1 <= max_output_bytes <= MAX_OUTPUT_LIMIT):
            raise ValueError("max_output_bytes must be an int in [1, 1048576]")
        self._env_is_implicit = env is None
        src_env = os.environ if env is None else env
        self._legacy_ssh_key_present = _has_forbidden_legacy_key_env(src_env)
        self.config_dir = resolve_config_dir(config_dir=config_dir, env=env).absolute()
        self.entry, self.provider_cmd = load_lease_config(config_dir=config_dir, env=env)
        self.timeout = 30.0 if timeout is None else float(timeout)
        self.acquire_timeout = DEFAULT_ACQUIRE_TIMEOUT_S if timeout is None else min(float(timeout), MAX_ACQUIRE_TIMEOUT_S)
        self.max_output_bytes = max_output_bytes
        self._child_env = _build_env(env, env_allowlist)
        if self.provider_cmd is not None:
            self._child_env["PROVIDER_CMD"] = self.provider_cmd

    def _has_legacy_ssh_key(self):
        return self._legacy_ssh_key_present or (
            self._env_is_implicit and _has_forbidden_legacy_key_env(os.environ)
        )

    def _validated_entry(self):
        entry = _validate_entry(self.entry)
        if self.provider_cmd is not None:
            _validate_entry(self.provider_cmd)
        return entry

    def _entry_env(self, args):
        if "--vm-writer" in args:
            return {**self._child_env, "WORKRO_CONFIG_DIR": str(self.config_dir)}
        return self._child_env

    def _exec(self, cmd, args, *, timeout=None):
        eff_timeout = self.timeout if timeout is None else float(timeout)
        if not _valid_timeout(eff_timeout):
            raise ValueError("timeout must be a finite number in (0, 3600]")
        argv = [self._validated_entry(), cmd] + _validate_args(args)
        rc, raw = _run_capped(argv, eff_timeout, self._entry_env(args), self.max_output_bytes)
        return rc, (None if raw is None else _parse_output(raw))

    def acquire(self, args=(), *, timeout=None):
        """Statelessly call external acquire and map to leased/denied/cooling_down/unknown."""
        if self._has_legacy_ssh_key():
            return LeaseResult("denied", reason="legacy_ssh_key_forbidden")
        if timeout is not None and not _valid_timeout(timeout):
            raise ValueError("timeout must be a finite number in (0, 3600]")
        budget = self.acquire_timeout if timeout is None else min(float(timeout), MAX_ACQUIRE_TIMEOUT_S)
        return _map_result("acquire", *self._exec("acquire", args, timeout=budget))

    def run(self, lease, args=(), *, suite_timeout, run_overhead_s=DEFAULT_RUN_OVERHEAD_S,
            max_output_bytes=MAX_OUTPUT_LIMIT):
        """Run a test suite on an unconsumed leased handle with dedicated timeout/output budgets."""
        if type(lease) is not LeaseResult:
            raise ValueError("run requires a LeaseResult")
        if self._has_legacy_ssh_key():
            return RunResult(status="error", error="legacy_ssh_key_forbidden")
        if not _valid_suite_timeout(suite_timeout):
            raise ValueError("suite_timeout must be an int in [1, 600]")
        if not _valid_run_overhead(run_overhead_s):
            raise ValueError("run_overhead_s must be a finite number in [0, 3600]")
        if type(max_output_bytes) is not int or not (1 <= max_output_bytes <= MAX_OUTPUT_LIMIT):
            raise ValueError("max_output_bytes must be an int in [1, 1048576]")
        if lease.status != "leased":
            return RunResult(status="error", error="not_definitively_leased")
        if not _clean_token(lease.handle):
            raise ValueError("leased handle must be a clean non-empty token")
        with _CONSUME_LOCK:
            if lease._consumed:
                return RunResult(status="error", error="lease_already_consumed")
        run_args = _prepare_run_args(args, suite_timeout)
        outer_timeout = min(MAX_TIMEOUT_S, float(suite_timeout) + float(run_overhead_s))
        argv = [self._validated_entry(), "run", lease.handle] + run_args
        rc, raw, fail_reason = _run_capped_detail(argv, outer_timeout, self._entry_env(run_args), max_output_bytes)
        doc = None if raw is None else _parse_run_output(raw)
        return _map_run_result(rc, doc, fail_reason=fail_reason)

    def release(self, lease, args=(), *, timeout=None):
        """Send release once for a fresh leased LeaseResult; refuse reuse in any adapter."""
        if type(lease) is not LeaseResult:
            raise ValueError("release requires a LeaseResult")
        if lease.status != "leased":
            return LeaseResult("unknown", handle=lease.handle if _clean_token(lease.handle) else None,
                               reason="not_definitively_leased")
        if not _clean_token(lease.handle):
            raise ValueError("leased handle must be a clean non-empty token")
        clean_args = _validate_args(args)
        with _CONSUME_LOCK:
            if lease._consumed:
                return LeaseResult("unknown", handle=lease.handle, reason="lease_already_consumed")
            object.__setattr__(lease, "_consumed", True)
        return _map_result(
            "release",
            *self._exec("release", [lease.handle] + clean_args, timeout=timeout),
            handle=lease.handle,
        )


# ---------------------------------------------------------------------------
# Free-VM Writer Lane Adapter (suitability, Tier M budget, retry task IDs,
# per-plane legacy breaker wrapper, T06-safe patch precheck, commit export/push,
# and typed lane_contract Attempt/Lease/Receipt + deadline/SIGTERM lifecycle).
# ---------------------------------------------------------------------------

VM_PLANE = "vm"
VM_WRITER_TIER_M_TURNS = 40
VM_WRITER_TURN_BUDGETS = MappingProxyType({"S": 20, "M": VM_WRITER_TIER_M_TURNS, "L": 60})
VM_WRITER_DEFAULT_DEADLINE_S = 1800.0
VM_WRITER_LANE_CONTRACT = MappingProxyType({
    "deadline_s": VM_WRITER_DEFAULT_DEADLINE_S,
    "cleanup_signal": "SIGTERM",
})
MAX_VM_TASK_ID_LEN = 48
VM_SUITABILITY_REFUSAL_REASONS = frozenset({
    "invalid_task_spec",
    "vm_unsuitable_data_level",
    "vm_unsuitable_task_kind",
    "vm_unsuitable_verify_env",
    "vm_unsuitable_task_env",
})
_UNSUITABLE_TASK_KINDS = frozenset({
    "ci_overflow", "full_suite", "build_matrix", "long_test", "shell_heavy", "test_heavy",
})
_PROTECTED_BRANCHES = frozenset({"main", "master", "head", "fetch_head", "orig_head", "merge_head"})
_FORBIDDEN_BRANCH_PREFIXES = ("origin/", "refs/", "remotes/", "tags/")
_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_SAFE_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
_EMBEDDED_CRED_URL_RE = re.compile(r"://[^/\s@]+@")
_LEGACY_VM_DIR = Path(__file__).resolve().parents[2] / "vendor" / "legacy" / "scripts" / "vm"

_VERIFY_HEAVY_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("shell_chain", re.compile(r"&&|\|\||[;|`]|\$\(")),
    ("shell_runner", re.compile(r"(?i)(?:^|[\s/])(?:bash|sh|zsh|dash|ksh|bats|shellcheck)(?=$|\s)")),
    ("shell_script", re.compile(r"(?i)(?:^|[\s\"'/])[^\s\"']+\.sh(?=$|[\s\"'])")),
    ("test_runner", re.compile(
        r"(?i)\b(?:pytest|unittest|tox|nox|vitest|jest|mocha|playwright|cypress|selenium|rspec|ctest)\b"
        r"|\b(?:npm|pnpm|yarn)\s+(?:run\s+)?test\b"
        r"|\b(?:cargo|go|dotnet|swift)\s+test\b"
        r"|\b(?:mvn|gradle)\s+(?:test|check)\b"
        r"|\bmake\s+(?:test|check)\b"
        r"|\bsmoke-[A-Za-z0-9_-]*"
        r"|\b(?:e2e|integration)[_-]?tests?\b"
    )),
    ("heavy_runtime", re.compile(
        r"(?i)\b(?:docker|docker-compose|podman|kubectl|helm|xcodebuild|brew|sudo|systemctl|launchctl|qemu|vagrant|osascript)\b"
    )),
)

_VERIFY_SINGLE_UNITTEST_RE = re.compile(
    r"^(PYTHONPATH=src )?(?:nice -n (?:[0-9]|1[0-9]) )?python3( -B)? -m unittest tests\.test_[A-Za-z0-9_]+$"
)
DEFAULT_VM_VERIFY_PATTERNS: Tuple[re.Pattern, ...] = (_VERIFY_SINGLE_UNITTEST_RE,)
_VM_VERIFY_REPO_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)?$")
_MAX_VM_VERIFY_CMD_LEN = 1024

_TASK_TEXT_HEAVY_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("shell_heavy_text", re.compile(
        r"(?i)\b(?:shell[- ]heavy|bash\s*3\.2|bash\s+script|shell\s+script|interactive\s+shell|requires\s+shell|bats|shellcheck|pty|tty)\b"
    )),
    ("test_heavy_text", re.compile(
        r"(?i)\b(?:test[- ]heavy|full\s+(?:test\s+)?suite|smoke[- ]?tests?|integration\s+tests?|(?:e2e|end-to-end)\s+tests?|run\s+pytest|pytest|run\s+unittest|build\s+matrix|test\s+matrix)\b"
    )),
    ("heavy_env_text", re.compile(
        r"(?i)\b(?:playwright|cypress|selenium|headless\s+browser|docker|docker-compose|podman|kubernetes|kubectl|xcode|macos\s+only|local\s+database|postgres|redis|systemd)\b"
    )),
)

_SH_PORTABILITY_CHECKS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("readlink -f", re.compile(r"\breadlink\s+-f\b")),
    ("date -d", re.compile(r"\bdate\s+-d\b")),
    ("grep -P", re.compile(r"\bgrep\s+-[A-Za-z]*P\b")),
    ("find -printf", re.compile(r"\bfind\b.*-printf\b")),
    ("mapfile", re.compile(r"(?:^|[;&|]\s*)mapfile\b")),
    ("declare -A", re.compile(r"\bdeclare\s+-[A-Za-z]*A\b")),
    ("${var,,}", re.compile(r"\$\{[^}]*,,[^}]*\}")),
    ("&>>", re.compile(r"&>>")),
)
_SH_SED_I_RE = re.compile(r"\bsed\s+-i(?![.\w]|(?:\s+['\"]\s*['\"]))")
_SH_UNPROTECTED_ARR_RE = re.compile(r'"\$\{[A-Za-z_][A-Za-z0-9_]*\[@\]\}"')
_SH_PROTECTED_ARR_RE = re.compile(r'\$\{[A-Za-z_][A-Za-z0-9_]*\[@\]\+')


@dataclass(frozen=True)
class VMSuitabilityResult:
    suitable: bool
    reason: Optional[str] = None
    fallthrough: bool = False
    matched_signals: Tuple[str, ...] = ()


@dataclass(frozen=True)
class PlaneBreakerStatus:
    plane: str
    open: bool
    allow_routing: bool
    global_abort: bool = False
    reason: str = "ok"
    classification: Optional[str] = None
    tripped_by_rc: Optional[int] = None


@dataclass(frozen=True)
class VMPrecheckResult:
    ok: bool
    reason: str = "ok"
    details: Tuple[str, ...] = ()
    changed_files: Tuple[str, ...] = ()
    smokes_skipped: bool = False


@dataclass(frozen=True)
class VMDeliveryResult:
    ok: bool
    branch: str
    sha: Optional[str] = None
    reason: str = "ok"
    precheck: Optional[VMPrecheckResult] = None


@dataclass(frozen=True)
class VMWriteReceipt(Receipt):
    branch: Optional[str] = None
    sha: Optional[str] = None


@dataclass(frozen=True)
class VMWriterResult:
    status: str
    reason: str
    fallthrough: bool = False
    global_abort: bool = False
    vm_task_id: Optional[str] = None
    turn_budget: Optional[int] = None
    contract_lease: Optional[Lease] = None
    receipt: Optional[VMWriteReceipt] = None
    delivery: Optional[VMDeliveryResult] = None
    suitability: Optional[VMSuitabilityResult] = None
    breaker_status: Optional[PlaneBreakerStatus] = None
    released: bool = False
    detail: str = ""
    review_output: Optional[str] = field(default=None, repr=False)
    actual_model: Optional[str] = None
    actual_family: Optional[str] = None


class _VMSigtermInterrupt(BaseException):
    """Scoped BaseException raised by VMWriterAdapter's SIGTERM handler."""


def default_legacy_vm_dir() -> Path:
    return _LEGACY_VM_DIR


def _plane_of_placement(placement: Any) -> str:
    if not isinstance(placement, str) or not placement:
        return ""
    if placement == "local" or placement.startswith("local_"):
        return "local"
    low = placement.lower()
    for name in ("cloud", "vm", "remote"):
        if name in low:
            return name
    return low


def _validate_script_file(path: Union[str, Path], *, require_exec: bool = False) -> str:
    raw = os.fspath(path)
    if type(raw) is not str or not raw or raw != raw.strip() or "\x00" in raw:
        raise ValueError("script path must be a clean non-empty string")
    if not os.path.isabs(raw) or ".." in Path(raw).parts:
        raise ValueError("script path must be absolute without '..'")
    if require_exec:
        return _validate_entry(raw)
    try:
        st = os.lstat(raw)
    except OSError as exc:
        raise ValueError("script path is missing or unreadable") from exc
    if not stat.S_ISREG(st.st_mode) or not os.access(raw, os.R_OK):
        raise ValueError("script path must be a readable regular non-symlink file")
    return raw


def _validate_state_base(path: Union[str, Path]) -> str:
    raw = os.fspath(path)
    if type(raw) is not str or not raw or "\x00" in raw or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise ValueError("state_base must be a clean non-empty path")
    if not os.path.isabs(raw) or ".." in Path(raw).parts or raw.rstrip("/") == "":
        raise ValueError("state_base must be a non-root absolute path without '..'")
    clean = raw.rstrip("/")
    if os.path.lexists(clean):
        st = os.lstat(clean)
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError("state_base must be a real directory, not a symlink or file")
    return clean


def instabox_free_accounts(env: Mapping[str, str]) -> Dict[str, str]:
    """Return unique free account names and key sources from the provider registry."""
    try:
        base = _validate_state_base(env.get("WORKRO_VM_STATE_BASE", ""))
        if ".." in base or ".ssh" in Path(base).parts or base.startswith("/etc/ssh"):
            return {}
        registry = read_config_object(Path(base) / "console" / "shared.json")
    except (OSError, TypeError, ValueError):
        return {}
    provider = registry.get("instabox")
    accounts = provider.get("accounts") if isinstance(provider, dict) else None
    if not isinstance(accounts, list):
        return {}
    seen = set()
    free = {}
    for entry in accounts:
        name = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name) or name in seen:
            return {}
        seen.add(name)
        source = entry.get("key_source", "keychain")
        if entry.get("tier") == "free" and source in ("file", "keychain"):
            free[name] = source
    return free


def resolve_writer_turn_budget(tier: str = "M", *, requested_turns: Optional[int] = None) -> int:
    """Resolve turn budget for a writer complexity tier (Tier M budget is 40 turns)."""
    if type(tier) is not str or tier not in VM_WRITER_TURN_BUDGETS:
        raise ValueError(f"unsupported writer tier: {tier!r}")
    cap = VM_WRITER_TURN_BUDGETS[tier]
    if requested_turns is None:
        return cap
    if type(requested_turns) is not int or requested_turns < 1 or requested_turns > cap:
        raise ValueError(f"requested_turns for tier {tier} must be an int in [1, {cap}]")
    return requested_turns


def build_vm_task_id(task_id: str, *, attempt: int, fence: int = 1) -> str:
    """Build a deterministic, retry-unique VM task_id encoding attempt and fence."""
    if type(task_id) is not str or not _SAFE_TASK_ID_RE.fullmatch(task_id):
        raise ValueError("task_id must be a clean token matching [A-Za-z0-9][A-Za-z0-9._:-]*")
    if type(attempt) is not int or attempt < 1:
        raise ValueError("attempt must be an int >= 1")
    if type(fence) is not int or fence < 1:
        raise ValueError("fence must be an int >= 1")
    # Bound magnitude numerically before decimal formatting: the suffix
    # "-a{attempt}-f{fence}" has 4 fixed chars and each integer takes at least
    # one digit, so any value with more than MAX_VM_TASK_ID_LEN - 6 digits can
    # never fit. Rejecting it here avoids unbounded int->str conversion.
    max_component = 10 ** (MAX_VM_TASK_ID_LEN - 6)
    if attempt >= max_component or fence >= max_component:
        raise ValueError("attempt/fence suffix exceeds MAX_VM_TASK_ID_LEN")
    suffix = f"-a{attempt}-f{fence}"
    if len(suffix) >= MAX_VM_TASK_ID_LEN:
        raise ValueError("attempt/fence suffix exceeds MAX_VM_TASK_ID_LEN")
    candidate = f"{task_id}{suffix}"
    if len(candidate) <= MAX_VM_TASK_ID_LEN:
        return candidate
    digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:12]
    head_budget = MAX_VM_TASK_ID_LEN - len(suffix) - len(digest) - 1
    if head_budget >= 1:
        head = task_id[:head_budget].rstrip("._:-") or "t"
        return f"{head}-{digest}{suffix}"
    if len(digest) + len(suffix) > MAX_VM_TASK_ID_LEN:
        raise ValueError("attempt/fence suffix leaves insufficient room for task digest")
    return f"{digest}{suffix}"


def _extract_verify_commands(task: Optional[Mapping[str, Any]], explicit: Any) -> Tuple[Optional[List[str]], bool]:
    raw = explicit
    if raw is None and isinstance(task, Mapping):
        if "verify_commands" in task:
            raw = task.get("verify_commands")
        elif "verify" in task:
            raw = task.get("verify")
    if raw is None:
        return [], True
    if type(raw) is str:
        return ([raw] if raw.strip() else []), True
    if isinstance(raw, (list, tuple)):
        out: List[str] = []
        for item in raw:
            if type(item) is not str:
                return None, False
            if item.strip():
                out.append(item)
        return out, True
    return None, False


def _extract_task_texts(task: Optional[Mapping[str, Any]], explicit: Any) -> Tuple[Optional[List[str]], bool]:
    texts: List[str] = []
    if explicit is not None:
        if type(explicit) is not str:
            return None, False
        if explicit.strip():
            texts.append(explicit)
    if isinstance(task, Mapping):
        for key in ("task_text", "spec_text", "goal", "prompt", "description", "title"):
            if key in task and task[key] is not None:
                val = task[key]
                if type(val) is not str:
                    return None, False
                if val.strip():
                    texts.append(val)
    return texts, True


def _is_valid_vm_verify_cmd(raw: Any) -> bool:
    if type(raw) is not str or not raw or raw != raw.strip() or len(raw) > _MAX_VM_VERIFY_CMD_LEN:
        return False
    return not any(ord(ch) < 32 or ord(ch) == 127 for ch in raw)


def _parse_vm_verify_commands_map(raw: Any) -> Optional[Dict[str, Tuple[str, ...]]]:
    """Strictly validate `local-exec.json` `vm_verify_commands` mapping `{repo: [cmd, ...]}`."""
    if type(raw) is not dict:
        return None
    out: Dict[str, Tuple[str, ...]] = {}
    for repo_key, cmds in raw.items():
        if (
            type(repo_key) is not str
            or not repo_key
            or repo_key != repo_key.strip()
            or ".." in repo_key
            or _VM_VERIFY_REPO_KEY_RE.fullmatch(repo_key) is None
        ):
            return None
        if type(cmds) is not list or not cmds:
            return None
        if not all(_is_valid_vm_verify_cmd(item) for item in cmds):
            return None
        out[repo_key] = tuple(cmds)
    return out


def load_repo_vm_verify_commands(
    repo: str,
    *,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[str, ...]:
    """Load operator-configured VM-suitable verify commands for `repo` from `local-exec.json` (fail closed)."""
    if (
        type(repo) is not str
        or not repo
        or repo != repo.strip()
        or ".." in repo
        or _VM_VERIFY_REPO_KEY_RE.fullmatch(repo) is None
    ):
        return ()
    src_env = os.environ if env is None else env
    if config_dir is None and not (isinstance(src_env.get("WORKRO_CONFIG_DIR"), str) and src_env.get("WORKRO_CONFIG_DIR", "").strip()):
        return ()
    cfg_path = resolve_config_dir(config_dir=config_dir, env=env) / "local-exec.json"
    try:
        doc = read_config_object(cfg_path)
    except Exception:
        return ()
    if "vm_verify_commands" not in doc:
        return ()
    parsed = _parse_vm_verify_commands_map(doc["vm_verify_commands"])
    if parsed is None:
        return ()
    return parsed.get(repo, ())


def _resolve_allowed_verify_patterns(allowed_verify_patterns: Any) -> Tuple[Optional[Tuple[re.Pattern, ...]], bool]:
    if allowed_verify_patterns is None:
        return DEFAULT_VM_VERIFY_PATTERNS, True
    if not isinstance(allowed_verify_patterns, (list, tuple)):
        return None, False
    compiled: List[re.Pattern] = []
    for item in allowed_verify_patterns:
        if isinstance(item, re.Pattern):
            compiled.append(item)
        elif _is_valid_vm_verify_cmd(item):
            try:
                compiled.append(re.compile(item))
            except re.error:
                return None, False
        else:
            return None, False
    return tuple(compiled), True


def _resolve_allowed_verify_commands(
    allowed_verify_commands: Any,
    task: Optional[Mapping[str, Any]],
    *,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[Tuple[str, ...]], bool]:
    if allowed_verify_commands is not None:
        if not isinstance(allowed_verify_commands, (list, tuple, set, frozenset)):
            return None, False
        out: List[str] = []
        for item in allowed_verify_commands:
            if not _is_valid_vm_verify_cmd(item):
                return None, False
            out.append(item)
        return tuple(out), True
    if isinstance(task, Mapping):
        repo = task.get("repo")
        if type(repo) is str and repo.strip():
            return load_repo_vm_verify_commands(repo, config_dir=config_dir, env=env), True
    return (), True


def check_vm_suitability(
    task: Optional[Mapping[str, Any]],
    *,
    verify_commands: Any = None,
    task_text: Any = None,
    allowed_verify_commands: Optional[Sequence[str]] = None,
    allowed_verify_patterns: Optional[Sequence[Union[str, re.Pattern]]] = None,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> VMSuitabilityResult:
    """Keep shell/test-heavy or restricted tasks off the free-VM writer lane (router falls through)."""
    if task is None:
        if verify_commands is None and task_text is None:
            return VMSuitabilityResult(False, "invalid_task_spec", True, ("missing_task",))
    elif not isinstance(task, Mapping):
        return VMSuitabilityResult(False, "invalid_task_spec", True, ("non_mapping_task",))

    if isinstance(task, Mapping):
        if "data_level" in task:
            data_level = task["data_level"]
            if data_level != "normal":
                return VMSuitabilityResult(False, "vm_unsuitable_data_level", True, (f"data_level:{data_level}",))
        data_block = task.get("data")
        if isinstance(data_block, Mapping) and data_block.get("task_local_only") is True:
            return VMSuitabilityResult(False, "vm_unsuitable_data_level", True, ("task_local_only",))
        raw_kinds: List[str] = []
        for kfield in ("kind", "work_kinds"):
            val = task.get(kfield)
            if type(val) is str:
                raw_kinds.append(val)
            elif isinstance(val, (list, tuple, set, frozenset)):
                raw_kinds.extend(x for x in val if type(x) is str)
        bad_kinds = tuple(sorted({k for k in raw_kinds if k in _UNSUITABLE_TASK_KINDS}))
        if bad_kinds:
            return VMSuitabilityResult(False, "vm_unsuitable_task_kind", True, bad_kinds)

    cmds, cmds_ok = _extract_verify_commands(task, verify_commands)
    if not cmds_ok or cmds is None:
        return VMSuitabilityResult(False, "invalid_task_spec", True, ("invalid_verify_commands",))
    patterns, patterns_ok = _resolve_allowed_verify_patterns(allowed_verify_patterns)
    if not patterns_ok or patterns is None:
        return VMSuitabilityResult(False, "invalid_task_spec", True, ("invalid_allowed_verify_patterns",))
    exact_cmds, exact_ok = _resolve_allowed_verify_commands(
        allowed_verify_commands, task, config_dir=config_dir, env=env,
    )
    if not exact_ok or exact_cmds is None:
        return VMSuitabilityResult(False, "invalid_task_spec", True, ("invalid_allowed_verify_commands",))
    exact_cmd_set = frozenset(exact_cmds)
    relaxed_runner = [
        (any(pat.fullmatch(cmd) is not None for pat in patterns) or cmd in exact_cmd_set)
        for cmd in cmds
    ]
    allow_single_runner = sum(relaxed_runner) == 1
    verify_hits: List[str] = []
    for cmd, is_relaxed_runner in zip(cmds, relaxed_runner):
        relax_test_runner = allow_single_runner and is_relaxed_runner
        for label, pat in _VERIFY_HEAVY_PATTERNS:
            if label == "test_runner" and relax_test_runner:
                continue
            if pat.search(cmd) and label not in verify_hits:
                verify_hits.append(label)
    if verify_hits:
        return VMSuitabilityResult(False, "vm_unsuitable_verify_env", True, tuple(verify_hits))

    texts, text_ok = _extract_task_texts(task, task_text)
    if not text_ok or texts is None:
        return VMSuitabilityResult(False, "invalid_task_spec", True, ("invalid_task_text",))
    text_hits: List[str] = []
    joined = "\n".join(texts)
    for label, pat in _TASK_TEXT_HEAVY_PATTERNS:
        if pat.search(joined) and label not in text_hits:
            text_hits.append(label)
    if text_hits:
        return VMSuitabilityResult(False, "vm_unsuitable_task_env", True, tuple(text_hits))

    return VMSuitabilityResult(True, None, False, ())


_BREAKER_NUM_RE = re.compile(r"^[0-9]{1,18}$")
_BREAKER_TS_RE = re.compile(r"^[0-9]{1,18}(?: [0-9]{1,18})*$")
_BREAKER_RC_MAP = {0: "ok", 2: "abort", 3: "skip_account", 4: "skip_account"}
_BREAKER_LOCK_POLL_S = 0.01
_BREAKER_LOCK_BUSY_ERRNOS = frozenset({errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK})


class VMPlaneBreaker:
    """Inlined stdlib Python VM-plane circuit breaker using fcntl locking and 2-line state file.

    rc 5 from the VM provider trips the VM-plane breaker only; other planes (cloud, remote, local)
    continue routing, and no global abort (no exit 23) is ever raised.
    """

    def __init__(
        self,
        *,
        state_base: Union[str, Path],
        breaker_script: Optional[Union[str, Path]] = None,
        window_s: int = 600,
        threshold: int = 1,
        cooldown_s: int = 300,
        lock_name: str = "vm-plane-breaker",
        timeout: float = 15.0,
    ):
        del breaker_script
        self.state_base = _validate_state_base(state_base)
        self.vm_state = os.path.join(self.state_base, "vm")
        os.makedirs(self.state_base, mode=0o700, exist_ok=True)
        os.makedirs(self.vm_state, mode=0o700, exist_ok=True)
        for name, val in (("window_s", window_s), ("threshold", threshold), ("cooldown_s", cooldown_s)):
            if type(val) is not int or val < 1:
                raise ValueError(f"{name} must be an int >= 1")
        if not _clean_token(lock_name):
            raise ValueError("lock_name must be a clean non-empty token")
        if not _valid_timeout(timeout):
            raise ValueError("timeout must be a finite number in (0, 3600]")
        self.window_s = window_s
        self.threshold = threshold
        self.cooldown_s = cooldown_s
        self.lock_name = lock_name
        self.timeout = float(timeout)
        self.state_file = Path(self.vm_state) / "vm-plane-breaker.state"
        self._lock_dir = Path(self.vm_state) / "locks"
        self._lock_file = self._lock_dir / f"{self.lock_name}.lock"

    @contextmanager
    def _locked(self):
        fd: Optional[int] = None
        locked = False
        try:
            if os.path.islink(self._lock_dir):
                raise OSError("breaker lock dir is symlink")
            os.makedirs(self._lock_dir, mode=0o700, exist_ok=True)
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(self._lock_file), flags, 0o600)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("breaker lock is not a regular file")
            deadline = time.monotonic() + self.timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except (BlockingIOError, InterruptedError) as exc:
                    now = time.monotonic()
                    if now >= deadline:
                        raise TimeoutError("breaker lock acquisition timed out") from exc
                    time.sleep(min(_BREAKER_LOCK_POLL_S, deadline - now))
                except OSError as exc:
                    if exc.errno in _BREAKER_LOCK_BUSY_ERRNOS:
                        now = time.monotonic()
                        if now >= deadline:
                            raise TimeoutError("breaker lock acquisition timed out") from exc
                        time.sleep(min(_BREAKER_LOCK_POLL_S, deadline - now))
                        continue
                    raise
            yield
        finally:
            if fd is not None:
                try:
                    if locked:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_UN)
                        except OSError:
                            pass
                finally:
                    os.close(fd)

    def _read_state(self) -> Optional[Tuple[int, List[int]]]:
        try:
            st = os.lstat(self.state_file)
        except FileNotFoundError:
            return 0, []
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        if not os.access(self.state_file, os.R_OK | os.W_OK):
            return None
        try:
            fd = os.open(str(self.state_file), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return None
                raw = os.read(fd, 65537)
            finally:
                os.close(fd)
        except OSError:
            return None
        if len(raw) > 65536 or not raw.endswith(b"\n"):
            return None
        parts = raw.split(b"\n")
        if len(parts) != 3 or parts[2] != b"":
            return None
        try:
            l1 = parts[0].decode("ascii")
            l2 = parts[1].decode("ascii")
        except UnicodeDecodeError:
            return None
        if not _BREAKER_NUM_RE.match(l1):
            return None
        if l2 and not _BREAKER_TS_RE.match(l2):
            return None
        return int(l1), ([int(t) for t in l2.split(" ")] if l2 else [])

    def _write_state(self, open_until: int, ts_list: Sequence[int]) -> bool:
        if os.path.islink(self.state_file) or os.path.isdir(self.state_file):
            return False
        payload = f"{open_until}\n{' '.join(str(t) for t in ts_list)}\n".encode("ascii")
        tmp_path: Optional[str] = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix=self.state_file.name + ".", dir=str(self.state_file.parent))
            try:
                os.write(fd, payload)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp_path, self.state_file)
            tmp_path = None
            return True
        except OSError:
            return False
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    @staticmethod
    def _status_from_open(open_until: int, ts: int) -> PlaneBreakerStatus:
        if open_until > 0 and ts < open_until:
            return PlaneBreakerStatus(
                plane=VM_PLANE, open=True, allow_routing=False, global_abort=False, reason="vm_plane_breaker_open"
            )
        return PlaneBreakerStatus(plane=VM_PLANE, open=False, allow_routing=True, global_abort=False, reason="ok")

    def classify_rc(self, rc: int) -> str:
        if type(rc) is not int:
            return "env_fail"
        return _BREAKER_RC_MAP.get(rc, "env_fail")

    def check(self, plane: str = VM_PLANE, *, now: Optional[int] = None, dry_run: bool = False) -> PlaneBreakerStatus:
        if plane != VM_PLANE:
            return PlaneBreakerStatus(plane=plane, open=False, allow_routing=True, global_abort=False, reason="ok")
        if dry_run and not os.path.lexists(self.state_file):
            return PlaneBreakerStatus(plane=VM_PLANE, open=False, allow_routing=True, global_abort=False, reason="ok")
        ts = int(time.time()) if now is None else int(now)
        try:
            with self._locked():
                parsed = self._read_state()
                if parsed is None:
                    return PlaneBreakerStatus(
                        plane=VM_PLANE, open=True, allow_routing=False, global_abort=False, reason="vm_plane_breaker_error"
                    )
                open_until, _ = parsed
                if open_until > 0:
                    if ts < open_until:
                        return self._status_from_open(open_until, ts)
                    if not dry_run and not self._write_state(0, ()):
                        return PlaneBreakerStatus(
                            plane=VM_PLANE, open=True, allow_routing=False, global_abort=False, reason="vm_plane_breaker_error"
                        )
                return PlaneBreakerStatus(plane=VM_PLANE, open=False, allow_routing=True, global_abort=False, reason="ok")
        except OSError:
            return PlaneBreakerStatus(
                plane=VM_PLANE, open=True, allow_routing=False, global_abort=False, reason="vm_plane_breaker_error"
            )

    def record_provider_rc(self, rc: int, *, now: Optional[int] = None) -> PlaneBreakerStatus:
        ts = int(time.time()) if now is None else int(now)
        cls = self.classify_rc(rc)
        if cls == "ok":
            if self.state_file.is_file() and not self.state_file.is_symlink():
                try:
                    with self._locked():
                        parsed = self._read_state()
                        if parsed is not None and parsed[1]:
                            self._write_state(parsed[0], ())
                except OSError:
                    return PlaneBreakerStatus(
                        plane=VM_PLANE, open=True, allow_routing=False,
                        global_abort=False, reason="vm_plane_breaker_error", classification="ok", tripped_by_rc=None,
                    )
            st = self.check(VM_PLANE, now=ts, dry_run=True)
            return PlaneBreakerStatus(
                plane=VM_PLANE, open=st.open, allow_routing=st.allow_routing,
                global_abort=False, reason=st.reason, classification="ok", tripped_by_rc=None,
            )
        if cls == "env_fail":
            try:
                with self._locked():
                    parsed = self._read_state()
                    if parsed is None:
                        return PlaneBreakerStatus(
                            plane=VM_PLANE, open=True, allow_routing=False, global_abort=False,
                            reason="vm_plane_breaker_error", classification="env_fail", tripped_by_rc=rc,
                        )
                    open_until, ts_list = parsed
                    ou = open_until if open_until > ts else 0
                    kept = [t for t in ts_list if max(0, ts - t) < self.window_s]
                    kept.append(ts)
                    if len(kept) >= self.threshold:
                        ou = max(ou, ts + self.cooldown_s)
                    if not self._write_state(ou, kept):
                        return PlaneBreakerStatus(
                            plane=VM_PLANE, open=True, allow_routing=False, global_abort=False,
                            reason="vm_plane_breaker_error", classification="env_fail", tripped_by_rc=rc,
                        )
                    st = self._status_from_open(ou, ts)
                    return PlaneBreakerStatus(
                        plane=VM_PLANE, open=st.open, allow_routing=st.allow_routing, global_abort=False,
                        reason=st.reason, classification="env_fail", tripped_by_rc=(rc if st.open else None),
                    )
            except OSError:
                return PlaneBreakerStatus(
                    plane=VM_PLANE, open=True, allow_routing=False, global_abort=False,
                    reason="vm_plane_breaker_error", classification="env_fail", tripped_by_rc=rc,
                )
        st = self.check(VM_PLANE, now=ts, dry_run=True)
        return PlaneBreakerStatus(
            plane=VM_PLANE, open=st.open, allow_routing=st.allow_routing,
            global_abort=False, reason=st.reason, classification=cls, tripped_by_rc=None,
        )

    def can_route_plane(self, plane: str, *, now: Optional[int] = None) -> bool:
        return self.check(plane, now=now).allow_routing

    def filter_routable_lanes(
        self,
        lanes: Iterable[Mapping[str, Any]],
        *,
        now: Optional[int] = None,
    ) -> Tuple[List[Mapping[str, Any]], List[Dict[str, str]]]:
        """Filter out VM-plane lanes when the VM breaker is open; other planes keep routing."""
        vm_status = self.check(VM_PLANE, now=now)
        routable: List[Mapping[str, Any]] = []
        skipped: List[Dict[str, str]] = []
        for lane in lanes:
            plane = _plane_of_placement(lane.get("placement")) if isinstance(lane, Mapping) else ""
            if plane == VM_PLANE and not vm_status.allow_routing:
                skipped.append({
                    "lane_id": str(lane.get("id") or ""),
                    "plane": VM_PLANE,
                    "reason": vm_status.reason,
                })
            else:
                routable.append(lane)
        return routable, skipped


def _validate_branch_out(branch: Any) -> Optional[str]:
    if type(branch) is not str or not branch or not _BRANCH_RE.fullmatch(branch):
        return "invalid_branch_out"
    if branch.startswith(("-", "/")) or branch.endswith(("/", ".")):
        return "invalid_branch_out"
    if ".." in branch or "//" in branch or "@{" in branch or branch.endswith(".lock"):
        return "invalid_branch_out"
    segs = branch.split("/")
    if any(not s or s.startswith(".") or s.endswith(".lock") for s in segs):
        return "invalid_branch_out"
    low = branch.lower()
    if low in _PROTECTED_BRANCHES:
        return "protected_branch_forbidden"
    if low.startswith(_FORBIDDEN_BRANCH_PREFIXES):
        return "invalid_branch_out"
    return None


def _validate_push_url(url: Any) -> Optional[str]:
    if type(url) is not str or not url or url != url.strip() or "\x00" in url:
        return "invalid_push_url"
    if url.startswith("-") or any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in url):
        return "invalid_push_url"
    if _EMBEDDED_CRED_URL_RE.search(url):
        return "push_url_embedded_credentials"
    return None


def _isolated_git_env(home_dir: str) -> Dict[str, str]:
    return {
        "PATH": os.environ.get("PATH") or os.defpath,
        "HOME": home_dir,
        "TMPDIR": home_dir,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Workro VM Writer",
        "GIT_AUTHOR_EMAIL": "workro-vm-writer.invalid",
        "GIT_COMMITTER_NAME": "Workro VM Writer",
        "GIT_COMMITTER_EMAIL": "workro-vm-writer.invalid",
    }


def _run_git(
    argv: Sequence[str],
    *,
    cwd: str,
    env: Dict[str, str],
    timeout: float,
    max_stdout_bytes: int = MAX_OUTPUT_LIMIT,
) -> Tuple[Optional[int], bytes, bytes, Optional[str]]:
    return _run_proc_capped(
        list(argv),
        timeout,
        env,
        max_stdout_bytes,
        capture_stderr=True,
        cwd=cwd,
    )


def _path_matches_owned(path: str, owned_files: Sequence[str]) -> bool:
    norm = path.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    for pat in owned_files:
        if type(pat) is not str or not pat.strip():
            continue
        p = pat.strip().replace("\\", "/")
        while p.startswith("./"):
            p = p[2:]
        if norm == p:
            return True
        if p.endswith("/") and (norm == p.rstrip("/") or norm.startswith(p)):
            return True
        if p.endswith("/**"):
            pref = p[:-3].rstrip("/")
            if norm == pref or norm.startswith(pref + "/"):
                return True
        if fnmatch.fnmatchcase(norm, p):
            return True
    return False


def _check_shell_portability_lines(rel_path: str, text: str) -> List[str]:
    """Check macOS/bash3.2 traps while avoiding false positives on indented comments and flags."""
    issues: List[str] = []
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        stripped = raw_line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        if "guard-patterns:allow=" in raw_line:
            continue
        for label, pat in _SH_PORTABILITY_CHECKS:
            if pat.search(raw_line):
                issues.append(f"{rel_path}:{lineno}: {label}")
        if re.search(r"\bstat\s+-c\b", raw_line) and not re.search(r"\bstat\s+-f\b", raw_line):
            issues.append(f"{rel_path}:{lineno}: stat -c without stat -f")
        if _SH_SED_I_RE.search(raw_line):
            issues.append(f"{rel_path}:{lineno}: sed -i without backup suffix")
        if _SH_UNPROTECTED_ARR_RE.search(raw_line) and not _SH_PROTECTED_ARR_RE.search(raw_line):
            issues.append(f"{rel_path}:{lineno}: unprotected array expansion")
    return issues


def _precheck_commit_in_repo(
    repo_dir: str,
    *,
    base_sha: str,
    head_sha: str,
    owned_files: Optional[Sequence[str]],
    env: Dict[str, str],
    timeout: float,
    git_cmd: str,
) -> VMPrecheckResult:
    deadline = time.monotonic() + float(timeout)

    def _rem() -> float:
        return max(0.05, deadline - time.monotonic())

    rc, _, _, err = _run_git(
        [git_cmd, "-C", repo_dir, "merge-base", "--is-ancestor", base_sha, head_sha],
        cwd=repo_dir, env=env, timeout=_rem(),
    )
    if err or rc != 0:
        return VMPrecheckResult(False, "head_not_descendant", (err or "base_sha is not ancestor of head_sha",))

    rc, raw_status, _, err = _run_git(
        [git_cmd, "-C", repo_dir, "-c", "core.quotepath=off", "diff", "--name-status", "-z", "--no-renames", f"{base_sha}..{head_sha}"],
        cwd=repo_dir, env=env, timeout=_rem(),
    )
    if err or rc != 0 or raw_status is None:
        return VMPrecheckResult(False, "diff_failed", (err or "git diff --name-status failed",))

    tokens = raw_status.decode("utf-8", errors="strict").split("\x00")
    if tokens and tokens[-1] == "":
        tokens.pop()
    if not tokens or len(tokens) % 2 != 0:
        return VMPrecheckResult(False, "empty_patch", ("patch contains no changed files",))

    changed: List[Tuple[str, str]] = []
    for idx in range(0, len(tokens), 2):
        status_tok, rel = tokens[idx], tokens[idx + 1]
        if not rel or rel.startswith(("/", '"')) or "\\" in rel or ".." in Path(rel).parts:
            return VMPrecheckResult(False, "invalid_path", (f"unsafe path: {rel}",))
        if ".git" in Path(rel).parts:
            return VMPrecheckResult(False, "forbidden_git_path", (f"forbidden path: {rel}",))
        changed.append((status_tok, rel))

    changed_paths = tuple(rel for _, rel in changed)
    if owned_files is not None:
        oos = tuple(rel for rel in changed_paths if not _path_matches_owned(rel, owned_files))
        if oos:
            return VMPrecheckResult(False, "out_of_scope", oos, changed_paths)

    rc, raw_modes, _, err = _run_git(
        [git_cmd, "-C", repo_dir, "-c", "core.quotepath=off", "diff", "--raw", "-z", "--no-renames", f"{base_sha}..{head_sha}"],
        cwd=repo_dir, env=env, timeout=_rem(),
    )
    if err or rc != 0 or raw_modes is None:
        return VMPrecheckResult(False, "diff_failed", (err or "git diff --raw failed",), changed_paths)
    allowed_modes = frozenset({"000000", "100644", "100755"})
    mode_toks = raw_modes.decode("utf-8", errors="strict").split("\x00")
    if mode_toks and mode_toks[-1] == "":
        mode_toks.pop()
    for idx in range(0, len(mode_toks) - 1, 2):
        meta = mode_toks[idx].lstrip(":").split()
        if len(meta) >= 2 and (meta[0] not in allowed_modes or meta[1] not in allowed_modes):
            return VMPrecheckResult(False, "forbidden_file_mode", (f"disallowed git mode for {mode_toks[idx + 1]}",), changed_paths)

    rc, raw_diff, _, err = _run_git(
        [git_cmd, "-C", repo_dir, "-c", "core.quotepath=off", "diff", "-U0", "--no-renames", f"{base_sha}..{head_sha}"],
        cwd=repo_dir, env=env, timeout=_rem(),
    )
    if err or rc != 0 or raw_diff is None:
        return VMPrecheckResult(False, "diff_failed", (err or "git diff failed",), changed_paths)

    has_left_marker = False
    has_right_marker = False
    # Scan the diff as bytes: patch content is never decoded as text.
    for line in raw_diff.splitlines():
        if line.startswith(b"+++ "):
            continue
        if line.startswith(b"+"):
            body = line[1:]
            if body.startswith(b"<<<<<<<"):
                has_left_marker = True
            elif body.startswith(b">>>>>>>"):
                has_right_marker = True
    if has_left_marker or has_right_marker:
        return VMPrecheckResult(False, "conflict_markers", ("unresolved merge conflict markers in added lines",), changed_paths)

    details: List[str] = []
    for status_tok, rel in changed:
        if status_tok.startswith("D"):
            continue
        if not (rel.endswith(".py") or rel.endswith(".sh")):
            continue
        rc, blob, _, err = _run_git(
            [git_cmd, "-C", repo_dir, "show", f"{head_sha}:{rel}"],
            cwd=repo_dir, env=env, timeout=_rem(),
        )
        if err or rc != 0 or blob is None:
            return VMPrecheckResult(False, "read_blob_failed", (f"cannot read {rel}",), changed_paths)
        if rel.endswith(".py"):
            try:
                compile(blob.decode("utf-8", errors="strict"), rel, "exec")
            except (UnicodeDecodeError, SyntaxError, ValueError) as exc:
                details.append(_redact_error_text(f"py_compile {rel}: {exc}"))
        elif rel.endswith(".sh"):
            with tempfile.NamedTemporaryFile(mode="wb", suffix=".sh", delete=False) as tf:
                tf.write(blob)
                tmp_sh = tf.name
            try:
                src_rc, _, src_err, s_fail = _run_proc_capped(
                    ["/bin/bash", "-n", tmp_sh], _rem(), env, 4096, capture_stderr=True
                )
            finally:
                try:
                    os.unlink(tmp_sh)
                except OSError:
                    pass
            if s_fail or src_rc != 0:
                msg = src_err.decode("utf-8", errors="replace").strip().splitlines()[:1]
                details.append(_redact_error_text(f"bash -n {rel}: {msg[0] if msg else (s_fail or src_rc)}"))
            else:
                details.extend(_check_shell_portability_lines(rel, blob.decode("utf-8", errors="replace")))

    if details:
        return VMPrecheckResult(
            False, "static_check_failed", tuple(_redact_error_text(d) for d in details), changed_paths
        )

    # Legacy T06 fix: clean patches touching normal source files with no matching
    # legacy smoke-*.sh scripts MUST pass rather than failing with "no smoke selected".
    return VMPrecheckResult(True, "ok", (), changed_paths, smokes_skipped=True)


def _stage_base_repo(
    stage: str, home: str, base_repo: str, base_sha: str, env: Dict[str, str], rem_fn: Callable[[], float], git_cmd: str,
    *, preserve_bytes: bool = False,
) -> Optional[str]:
    if preserve_bytes:
        # Match the VM's index from the initial checkout through git apply, even
        # if the base or the returned patch contains its own .gitattributes.
        info = Path(stage, ".git", "info")
        info.mkdir(parents=True)
        (info / "attributes").write_text("* !diff !text !eol !crlf !ident !filter !working-tree-encoding\n", encoding="ascii")
    for cmd in (
        [git_cmd, "-c", f"core.hooksPath={os.devnull}", "init", "-q", stage],
        [git_cmd, "-C", stage, "-c", f"core.hooksPath={os.devnull}", "-c", "protocol.ext.allow=never",
         "fetch", "--no-tags", base_repo, base_sha],
        [git_cmd, "-C", stage, "-c", f"core.hooksPath={os.devnull}", "checkout", "-q", "--detach", base_sha],
    ):
        rc, _, _, err = _run_git(cmd, cwd=home, env=env, timeout=rem_fn())
        if err or rc != 0:
            return _redact_error_text(err) if err else f"git setup failed: {cmd[-1]}"
    return None


def decode_patch_b64(value: Any) -> Optional[bytes]:
    """Strictly decode a canonical base64 patch string; None when invalid.

    Only the standard alphabet with correct padding is accepted (no whitespace,
    no newlines, no non-zero trailing bits), so one string maps to one byte string.
    """
    if type(value) is not str:
        return None
    try:
        raw = value.encode("ascii")
        decoded = base64.b64decode(raw, validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        return None
    if base64.b64encode(decoded) != raw:
        return None
    return decoded


def _apply_patch_to_stage(
    stage: str, tmp: str, patch: Union[str, bytes], commit_message: str,
    home: str, env: Dict[str, str], rem_fn: Callable[[], float], git_cmd: str,
) -> Tuple[Optional[str], Optional[str], str]:
    pfile = os.path.join(tmp, "candidate.patch")
    if type(patch) is bytes:
        # Binary patch: the exact bytes git produced are written and applied as-is.
        if not patch.strip():
            return None, "empty_patch", "patch is empty"
        with open(pfile, "wb") as bfh:
            bfh.write(patch)
    else:
        if type(patch) is not str or not patch.strip():
            return None, "empty_patch", "patch_text is empty"
        with open(pfile, "w", encoding="utf-8") as fh:
            fh.write(patch)
    for apply_flag in ("--check", "--index"):
        rc, _, stderr_b, err = _run_git(
            [git_cmd, "-C", stage, "apply", apply_flag, pfile],
            cwd=home, env=env, timeout=rem_fn(),
        )
        if err or rc != 0:
            msg = stderr_b.decode("utf-8", errors="replace").strip() if stderr_b else (err or "git apply failed")
            return None, "patch_apply_failed", _redact_error_text(msg)
    rc, _, _, err = _run_git(
        [git_cmd, "-C", stage, "-c", f"core.hooksPath={os.devnull}", "commit", "-q", "-m", commit_message],
        cwd=home, env=env, timeout=rem_fn(),
    )
    if err or rc != 0:
        return None, "empty_patch", _redact_error_text(err) if err else "patch produced no staged changes"
    rc, rev_b, _, err = _run_git(
        [git_cmd, "-C", stage, "rev-parse", "--verify", "HEAD^{commit}"],
        cwd=home, env=env, timeout=rem_fn(),
    )
    new_head = (rev_b or b"").decode("utf-8", errors="replace").strip()
    if err or rc != 0 or not _HEX40_RE.fullmatch(new_head):
        return None, "staging_failed", "failed to resolve applied commit SHA"
    return new_head, None, ""


def precheck_vm_patch(
    repo_dir: Union[str, Path],
    *,
    base_sha: str,
    head_sha: Optional[str] = None,
    patch_text: Optional[str] = None,
    owned_files: Optional[Sequence[str]] = None,
    timeout: float = 30.0,
    git_cmd: str = "git",
    patch_bytes: Optional[bytes] = None,
) -> VMPrecheckResult:
    """Validate a VM commit or patch against base_sha without legacy T06 false failures.

    patch_bytes carries the exact bytes git produced (for example a decoded
    patch_b64 export); they are applied without any text decoding.
    """
    if not _valid_timeout(timeout):
        raise ValueError("timeout must be a finite number in (0, 3600]")
    if type(base_sha) is not str or not _HEX40_RE.fullmatch(base_sha):
        return VMPrecheckResult(False, "invalid_base_sha", ("base_sha must be a 40-hex commit SHA",))
    repo_path = os.fspath(repo_dir)
    if not os.path.isdir(repo_path):
        return VMPrecheckResult(False, "invalid_repo", ("repo_dir is missing",))
    if patch_bytes is None and (head_sha is None) == (patch_text is None):
        reason = "missing_precheck_input" if head_sha is None else "ambiguous_precheck_input"
        return VMPrecheckResult(False, reason, ("provide exactly one of head_sha or patch_text",))
    if patch_bytes is not None:
        if head_sha is not None or patch_text is not None:
            return VMPrecheckResult(False, "ambiguous_precheck_input",
                                    ("provide exactly one of head_sha, patch_text or patch_bytes",))
        if type(patch_bytes) is not bytes:
            return VMPrecheckResult(False, "patch_apply_failed", ("patch_bytes must be bytes",))

    with tempfile.TemporaryDirectory(prefix="workro-vm-precheck-") as tmp:
        home = os.path.join(tmp, "home")
        os.makedirs(home, mode=0o700)
        env = _isolated_git_env(home)
        if head_sha is not None:
            if type(head_sha) is not str or not _HEX40_RE.fullmatch(head_sha):
                return VMPrecheckResult(False, "invalid_head_sha", ("head_sha must be a 40-hex commit SHA",))
            return _precheck_commit_in_repo(
                repo_path, base_sha=base_sha, head_sha=head_sha,
                owned_files=owned_files, env=env, timeout=timeout, git_cmd=git_cmd,
            )

        stage = os.path.join(tmp, "stage")
        os.makedirs(stage, mode=0o700)
        deadline = time.monotonic() + float(timeout)
        rem_fn = lambda: max(0.05, deadline - time.monotonic())
        setup_err = _stage_base_repo(stage, home, repo_path, base_sha, env, rem_fn, git_cmd)
        if setup_err:
            return VMPrecheckResult(False, "staging_failed", (setup_err,))
        patch_in: Union[str, bytes, None] = patch_bytes if patch_bytes is not None else patch_text
        assert patch_in is not None
        new_head, perr, pdetail = _apply_patch_to_stage(
            stage, tmp, patch_in, "vm precheck snapshot", home, env, rem_fn, git_cmd,
        )
        if perr or not new_head:
            return VMPrecheckResult(False, perr or "staging_failed", (pdetail,))
        return _precheck_commit_in_repo(
            stage, base_sha=base_sha, head_sha=new_head,
            owned_files=owned_files, env=env, timeout=rem_fn(), git_cmd=git_cmd,
        )


def _prepare_writer_stage(directory: str, repo: str, base: str, timeout: float, git_cmd: str) -> Optional[str]:
    """Keep the stage alive in the parent so timeout cleanup also covers a killed entry."""
    home = os.path.join(directory, "home")
    stage = os.path.join(directory, "stage")
    os.mkdir(home, 0o700)
    os.mkdir(stage, 0o700)
    deadline = time.monotonic() + timeout
    error = _stage_base_repo(stage, home, repo, base, _isolated_git_env(home),
                             lambda: max(0.05, deadline - time.monotonic()), git_cmd, preserve_bytes=True)
    return None if error else stage


def export_and_push_vm_commit(
    *,
    base_repo: Union[str, Path],
    base_sha: str,
    branch_out: str,
    push_url: str,
    bundle_path: Optional[Union[str, Path]] = None,
    patch_text: Optional[str] = None,
    commit_message: str = "workro: vm writer commit",
    owned_files: Optional[Sequence[str]] = None,
    timeout: float = 60.0,
    git_cmd: str = "git",
    push_credential=None,
    credential_repo_roots: Sequence[str] = (),
    patch_b64: Optional[str] = None,
    scanned_tree: Optional[Tuple[str, str]] = None,
) -> VMDeliveryResult:
    """Export a VM commit (from git bundle or patch), run precheck, and push to branch_out.

    A gateway run supplies only its private stage and scanned Git tree ID. Other
    callers supply exactly one of bundle_path, patch_text or patch_b64. patch_b64 is the
    base64 of the exact bytes git produced; it is decoded strictly (invalid base64 is a
    patch error) and the bytes are applied without any text decoding.
    """
    if not _valid_timeout(timeout):
        raise ValueError("timeout must be a finite number in (0, 3600]")
    if type(base_sha) is not str or not _HEX40_RE.fullmatch(base_sha):
        return VMDeliveryResult(False, str(branch_out), reason="invalid_base_sha")
    br_err = _validate_branch_out(branch_out)
    if br_err is not None:
        return VMDeliveryResult(False, str(branch_out), reason=br_err)
    url_err = _validate_push_url(push_url)
    if url_err is not None:
        return VMDeliveryResult(False, branch_out, reason=url_err)
    base_path = os.fspath(base_repo)
    if not os.path.isdir(base_path):
        return VMDeliveryResult(False, branch_out, reason="invalid_base_repo")
    if scanned_tree is not None:
        if any(value is not None for value in (bundle_path, patch_text, patch_b64)):
            return VMDeliveryResult(False, branch_out, reason="ambiguous_vm_export_artifact")
        if not vm_accept_sha(scanned_tree[1]):
            return VMDeliveryResult(False, branch_out, reason="vm_writer_scan_unconfirmed")
    elif patch_b64 is None:
        if (bundle_path is None) == (patch_text is None):
            return VMDeliveryResult(False, branch_out, reason="missing_vm_export_artifact")
        patch_in: Union[str, bytes, None] = patch_text
    else:
        if bundle_path is not None or patch_text is not None:
            return VMDeliveryResult(False, branch_out, reason="missing_vm_export_artifact")
        patch_in = decode_patch_b64(patch_b64)
        if patch_in is None:
            return VMDeliveryResult(False, branch_out, reason="patch_apply_failed")

    deadline = time.monotonic() + float(timeout)

    def _rem() -> float:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("deadline_exceeded")
        return rem

    try:
        with tempfile.TemporaryDirectory(prefix="workro-vm-deliver-") as tmp:
            home = os.path.join(tmp, "home")
            stage = scanned_tree[0] if scanned_tree else os.path.join(tmp, "stage")
            os.makedirs(home, mode=0o700)
            if scanned_tree is None:
                os.makedirs(stage, mode=0o700)
            env = _isolated_git_env(home)
            push_env, cred_args = env, []
            if push_credential is not None:
                from . import accept

                cred, cred_err = accept.parse_push_credential(
                    push_credential, forbidden_roots=(base_path, tmp, stage, *credential_repo_roots), push_url=push_url,
                )
                if cred_err or cred is None:
                    return VMDeliveryResult(False, branch_out, reason=cred_err or "invalid_push_credential")
                cred_env, env_err = accept._push_git_env(home, cred)
                if env_err or cred_env is None:
                    return VMDeliveryResult(False, branch_out, reason="invalid_push_credential")
                push_env = {**env, **cred_env, "TMPDIR": home, "GIT_CEILING_DIRECTORIES": tmp}
                cred_args = ["-c", f"credential.https://{cred.host}.helper=",
                             "-c", f"credential.https://{cred.host}.helper={cred.helper}"]
            if scanned_tree is None and _stage_base_repo(stage, home, base_path, base_sha, env, _rem, git_cmd):
                return VMDeliveryResult(False, branch_out, reason="base_fetch_failed")

            if scanned_tree is not None:
                # Reject a stale scan result, then commit that immutable tree directly.
                rc, tree, _, err = _run_git(
                    [git_cmd, "-C", stage, "write-tree"], cwd=home, env=env, timeout=_rem(),
                )
                if err or rc != 0 or tree != (scanned_tree[1] + "\n").encode("ascii"):
                    return VMDeliveryResult(False, branch_out, reason="vm_writer_scan_unconfirmed")
                rc, rev, _, err = _run_git(
                    [git_cmd, "-C", stage, "commit-tree", scanned_tree[1], "-p", base_sha, "-m", commit_message],
                    cwd=home, env=env, timeout=_rem(),
                )
                head_sha = vm_accept_sha((rev or b"").decode("ascii", "replace").strip())
                if err or rc != 0 or not head_sha:
                    return VMDeliveryResult(False, branch_out, reason="invalid_exported_commit")
            elif bundle_path is not None:
                bpath = os.fspath(bundle_path)
                try:
                    bst = os.lstat(bpath)
                except OSError:
                    return VMDeliveryResult(False, branch_out, reason="invalid_bundle_path")
                if not stat.S_ISREG(bst.st_mode):
                    return VMDeliveryResult(False, branch_out, reason="invalid_bundle_path")
                rc, _, _, err = _run_git([git_cmd, "-C", stage, "bundle", "verify", bpath], cwd=home, env=env, timeout=_rem())
                if err or rc != 0:
                    return VMDeliveryResult(False, branch_out, reason="invalid_bundle")
                rc, heads_b, _, err = _run_git([git_cmd, "-C", stage, "bundle", "list-heads", bpath], cwd=home, env=env, timeout=_rem())
                head_lines = [ln.strip() for ln in (heads_b or b"").decode("utf-8", errors="replace").splitlines() if ln.strip()]
                if err or rc != 0 or not head_lines or len(head_lines[0].split()) < 2:
                    return VMDeliveryResult(False, branch_out, reason="invalid_bundle")
                bundle_ref = head_lines[0].split()[1]
                rc, _, _, err = _run_git(
                    [git_cmd, "-C", stage, "-c", f"core.hooksPath={os.devnull}", "-c", "protocol.ext.allow=never",
                     "fetch", "--no-tags", bpath, f"{bundle_ref}:refs/heads/vm-export"],
                    cwd=home, env=env, timeout=_rem(),
                )
                if err or rc != 0:
                    return VMDeliveryResult(False, branch_out, reason="bundle_fetch_failed")
                rc, rev_b, _, err = _run_git([git_cmd, "-C", stage, "rev-parse", "--verify", "refs/heads/vm-export^{commit}"], cwd=home, env=env, timeout=_rem())
                head_sha = (rev_b or b"").decode("utf-8", errors="replace").strip()
                if err or rc != 0 or not _HEX40_RE.fullmatch(head_sha):
                    return VMDeliveryResult(False, branch_out, reason="invalid_exported_commit")
            else:
                assert patch_in is not None
                head_sha, perr, _ = _apply_patch_to_stage(
                    stage, tmp, patch_in, commit_message, home, env, _rem, git_cmd,
                )
                if perr or not head_sha:
                    return VMDeliveryResult(False, branch_out, reason=perr or "invalid_exported_commit")

            if head_sha.lower() == base_sha.lower():
                return VMDeliveryResult(False, branch_out, sha=head_sha, reason="empty_patch")

            precheck = _precheck_commit_in_repo(
                stage, base_sha=base_sha, head_sha=head_sha,
                owned_files=owned_files, env=env, timeout=_rem(), git_cmd=git_cmd,
            )
            if not precheck.ok:
                return VMDeliveryResult(False, branch_out, sha=head_sha, reason=precheck.reason, precheck=precheck)

            rc, _, _, err = _run_git(
                [git_cmd, "-C", stage, "-c", f"core.hooksPath={os.devnull}", "-c", "protocol.ext.allow=never",
                 *cred_args, "push", "--", push_url, f"{head_sha}:refs/heads/{branch_out}"],
                cwd=home, env=push_env, timeout=_rem(),
            )
            if err or rc != 0:
                return VMDeliveryResult(False, branch_out, sha=head_sha, reason="push_failed", precheck=precheck)
            return VMDeliveryResult(True, branch_out, sha=head_sha, reason="ok", precheck=precheck)
    except TimeoutError:
        return VMDeliveryResult(False, branch_out, reason="deadline_exceeded")


def _extract_vm_artifact_from_stdout(stdout: str) -> Tuple[Optional[str], Optional[str]]:
    if not stdout or not stdout.strip():
        return None, None
    try:
        doc = json.loads(stdout.strip(), object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        return None, None
    if type(doc) is not dict:
        return None, None
    bpath = doc.get("bundle_path") if type(doc.get("bundle_path")) is str else None
    ptext = doc.get("patch") if type(doc.get("patch")) is str else None
    return bpath, ptext


def _extract_vm_patch_b64_from_stdout(stdout: str) -> Tuple[Optional[str], bool]:
    """Return (patch_b64, malformed) for a writer stdout object.

    Documents without a patch_b64 key keep the existing text contract and yield
    (None, False). A document carrying both patch and patch_b64, or a patch_b64 that
    is not a string, is malformed. The string is returned undecoded; delivery decodes it.
    """
    if not stdout or not stdout.strip():
        return None, False
    try:
        doc = json.loads(stdout.strip(), object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        return None, False
    if type(doc) is not dict or "patch_b64" not in doc:
        return None, False
    value = doc["patch_b64"]
    if "patch" in doc or type(value) is not str:
        return None, True
    return value, False


def _models_canonically_agree(left: Any, right: Any) -> bool:
    if type(left) is not str or type(right) is not str:
        return False
    norm_l = normalize_vm_writer_model(left)
    norm_r = normalize_vm_writer_model(right)
    fam_l = infer_family_from_model(left)
    fam_r = infer_family_from_model(right)
    if norm_l is not None and norm_r is not None and fam_l is not None and fam_r is not None:
        return norm_l == norm_r and fam_l == fam_r
    return left == right


def _families_canonically_agree(left: Any, right: Any) -> bool:
    if type(left) is not str or type(right) is not str:
        return False
    norm_l = normalize_vm_writer_family(left)
    norm_r = normalize_vm_writer_family(right)
    if norm_l is not None and norm_r is not None:
        return norm_l == norm_r
    return left.strip().lower() == right.strip().lower()


def _extract_vm_writer_identity(
    run_res: RunResult,
    stdout_doc: Optional[Dict[str, Any]],
) -> Tuple[Any, Any, bool]:
    """Extract (raw_actual_model, raw_actual_family, conflict) strictly from run output."""
    top_model = run_res.actual_model
    top_family = run_res.actual_family
    doc_model = stdout_doc.get("actual_model") if isinstance(stdout_doc, dict) else None
    doc_family = stdout_doc.get("actual_family") if isinstance(stdout_doc, dict) else None
    conflict = False
    if top_model is not None and doc_model is not None and not _models_canonically_agree(top_model, doc_model):
        conflict = True
    if top_family is not None and doc_family is not None and not _families_canonically_agree(top_family, doc_family):
        conflict = True
    raw_model = top_model if top_model is not None else doc_model
    raw_family = top_family if top_family is not None else doc_family
    return raw_model, raw_family, conflict


def vm_accept_sha(value):
    return (value.lower() if isinstance(value, str) and _HEX40_RE.fullmatch(value)
            and value.strip("0") else None)


def valid_vm_verify_commands(commands):
    return (isinstance(commands, list) and 1 <= len(commands) <= 16
            and all(isinstance(cmd, str) and cmd.strip() and "\x00" not in cmd and len(cmd) <= 4096 for cmd in commands))


def prepare_vm_accept(directory, repo, sha, commands):
    if (not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", repo)
            or repo.split("/")[1] in (".", "..")):
        raise ValueError("invalid_vm_repo")
    if not vm_accept_sha(sha):
        raise ValueError("invalid_vm_sha")
    if not valid_vm_verify_commands(commands):
        raise ValueError("invalid_verify_commands")
    archive = Path(os.path.realpath(directory)) / "task.tar"
    data = json.dumps({"url": f"https://github.com/{repo}.git", "sha": sha.lower(), "commands": commands}).encode("utf-8")
    with tarfile.open(archive, "w") as package:
        info = tarfile.TarInfo("task.json")
        info.size = len(data)
        package.addfile(info, io.BytesIO(data))
    return str(archive)


VM_ACCEPT_DETAIL_MAX = 256
_VM_ACCEPT_DETAIL_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def _vm_accept_detail_text(value):
    """Bound a provider diagnostic to one printable line; callers still redact before persisting."""
    if not isinstance(value, str):
        return ""
    return " ".join(_VM_ACCEPT_DETAIL_CTRL_RE.sub(" ", value).split())[:VM_ACCEPT_DETAIL_MAX]


def run_vm_accept(lease_adapter, task_id, archive, budget, on_submit, *, image=None, breaker=None, now_fn=time.time):
    """Lease and run the fixed verification program, releasing on every exit path.

    Returns ``(run, reason, released, detail)`` where ``detail`` keeps the bounded
    lease ``reason`` and run ``error`` diagnostics when present.
    """
    if breaker is not None and not breaker.check(VM_PLANE, now=int(now_fn())).allow_routing:
        return None, "vm_plane_breaker_open", False, {}
    max_runtime_s, runtime_err = _resolve_acquire_max_runtime_s(
        budget, margin_s=DEFAULT_RUN_OVERHEAD_S, provider="instabox",
    )
    if runtime_err is not None:
        return None, runtime_err, False, {}
    deadline = time.monotonic() + budget
    install_signal = threading.current_thread() is threading.main_thread()

    def interrupt(_sig, _frame):
        raise _VMSigtermInterrupt()

    previous = signal.signal(signal.SIGTERM, interrupt) if install_signal else None
    lease, run, released = None, None, False
    reason = "vm_acquire_unconfirmed"
    try:
        args = ["--provider", "instabox", "--task-id", task_id]
        if max_runtime_s is not None:
            args.extend(["--max-runtime-s", str(max_runtime_s)])
        if image is not None:
            args.extend(["--image", image])
        lease = lease_adapter.acquire(args, timeout=min(lease_adapter.acquire_timeout, budget))
        if lease.status != "leased":
            raw_rc = getattr(lease, "_raw_rc", None)
            if breaker is not None and raw_rc is not None:
                breaker.record_provider_rc(raw_rc, now=int(now_fn()))
            reason = lease.status if lease.status in ("denied", "cooling_down") else reason
        elif not (reason := on_submit()):
            rem = deadline - time.monotonic()
            if rem >= MIN_SUITE_TIMEOUT_S:
                suite = min(MAX_SUITE_TIMEOUT_S, int(rem))
                run = lease_adapter.run(lease, ["--tarball", archive, "--vm-accept"],
                    suite_timeout=suite, run_overhead_s=min(DEFAULT_RUN_OVERHEAD_S, rem - suite))
            reason = "vm_timeout" if run is None or run.timed_out else "vm_run_failed"
    except (OSError, ValueError, _VMSigtermInterrupt):
        if lease is not None and lease.status == "leased":
            reason = "vm_run_failed"
    finally:
        if install_signal:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            if lease is not None and lease.status == "leased":
                released = lease_adapter.release(lease, ["--delete-timeout", "25"], timeout=30).status == "released"
        except (OSError, ValueError):
            pass
        finally:
            if install_signal:
                signal.signal(signal.SIGTERM, previous)
    if lease is not None and lease.status == "leased":
        if not released:
            reason = "vm_release_unconfirmed"
        elif breaker is not None:
            breaker.record_provider_rc(0, now=int(now_fn()))
    detail = {}
    if lease is not None and lease.status != "leased" and (text := _vm_accept_detail_text(lease.reason)):
        detail["reason"] = text
    if run is not None and (text := _vm_accept_detail_text(run.error)):
        detail["error"] = text
    return run, reason, released, detail


class VMWriterAdapter:
    """Free-VM writer lane adapter combining lease, breaker, suitability, delivery, and lane_contract."""

    def __init__(
        self,
        *,
        lease_adapter: VMLeaseAdapter,
        breaker: Optional[VMPlaneBreaker] = None,
        tier: str = "M",
        turn_budget: Optional[int] = None,
        cleanup_timeout_s: float = 30.0,
    ):
        if not isinstance(lease_adapter, VMLeaseAdapter):
            raise ValueError("lease_adapter must be a VMLeaseAdapter")
        if breaker is not None and not isinstance(breaker, VMPlaneBreaker):
            raise ValueError("breaker must be a VMPlaneBreaker or None")
        if not _valid_timeout(cleanup_timeout_s):
            raise ValueError("cleanup_timeout_s must be a finite number in (0, 3600]")
        self.lease_adapter = lease_adapter
        self.breaker = breaker
        self.tier = tier
        self.turn_budget = resolve_writer_turn_budget(tier, requested_turns=turn_budget)
        self.cleanup_timeout_s = float(cleanup_timeout_s)
        self.lane_contract = VM_WRITER_LANE_CONTRACT
        allowed, reason = lane_may_go_live(self.lane_contract)
        if not allowed:
            raise ValueError(f"invalid lane contract: {reason}")

    def execute(
        self,
        attempt: Attempt,
        *,
        task: Optional[Mapping[str, Any]],
        branch_out: str,
        base_repo: Union[str, Path],
        push_url: str,
        fence: int = 1,
        extra_run_args: Sequence[str] = (),
        writer_spec: Optional[str] = None,
        bundle_path: Optional[Union[str, Path]] = None,
        patch_text: Optional[str] = None,
        owned_files: Optional[Sequence[str]] = None,
        now_fn: Callable[[], float] = time.time,
        git_cmd: str = "git",
        on_submit: Optional[Callable[[], Optional[str]]] = None,
        image: Optional[str] = None,
        provider: Optional[str] = None,
        push_credential=None,
        credential_repo_roots: Sequence[str] = (),
        expected_model: Optional[str] = None,
        expected_family: Optional[str] = None,
        require_identity: bool = False,
        launch_model: Optional[str] = None,
    ) -> VMWriterResult:
        attempt_err = validate_attempt(attempt)
        if attempt_err is not None:
            return VMWriterResult(status="rejected", reason="invalid_attempt", detail=attempt_err)
        for bad in (_validate_branch_out(branch_out), _validate_push_url(push_url)):
            if bad is not None:
                return VMWriterResult(status="rejected", reason=bad)
        if image is not None and not valid_vm_image(image):
            return VMWriterResult(status="rejected", reason="invalid_vm_image")
        try:
            vm_task_id = build_vm_task_id(attempt.task_id, attempt=attempt.attempt, fence=fence)
        except ValueError as exc:
            return VMWriterResult(status="rejected", reason="invalid_task_id", detail=str(exc))

        lease_res: Optional[LeaseResult] = None
        contract_lease: Optional[Lease] = None
        stage_dir = None
        stage = None
        released = False
        kind = task.get("type") if isinstance(task, Mapping) else None
        enforce_identity = bool(require_identity or expected_model is not None or expected_family is not None)

        def _make_res(status: str, reason: str, **kw: Any) -> VMWriterResult:
            return VMWriterResult(
                status=status, reason=reason, global_abort=False, vm_task_id=vm_task_id,
                turn_budget=self.turn_budget, contract_lease=contract_lease, released=released, **kw,
            )

        now_start = float(now_fn())
        if now_start >= attempt.deadline:
            return _make_res("timeout", "deadline_exceeded", fallthrough=True)

        suitability = check_vm_suitability(task, config_dir=getattr(self.lease_adapter, "config_dir", None))
        if not suitability.suitable:
            return _make_res("refused", suitability.reason or "vm_unsuitable", fallthrough=True, suitability=suitability)

        if self.breaker is not None:
            bstat = self.breaker.check(VM_PLANE, now=int(now_start))
            if not bstat.allow_routing:
                return _make_res("breaker_open", bstat.reason, fallthrough=True, breaker_status=bstat)

        install_sigterm = os.name == "posix" and threading.current_thread() is threading.main_thread()
        prev_sigterm = None

        def _on_sigterm(_signum, _frame):
            raise _VMSigtermInterrupt("SIGTERM received")

        def _release_lease_bounded() -> bool:
            nonlocal released
            if lease_res is None or lease_res.status != "leased" or lease_res._consumed:
                return released
            saved = signal.signal(signal.SIGTERM, signal.SIG_IGN) if install_sigterm else None
            try:
                rel = self.lease_adapter.release(lease_res, timeout=self.cleanup_timeout_s)
                released = rel.status == "released"
            finally:
                if install_sigterm and saved is not None:
                    signal.signal(signal.SIGTERM, saved)
            return released

        def _trip_rc5() -> VMWriterResult:
            bstat = (
                self.breaker.record_provider_rc(5, now=int(now_fn()))
                if self.breaker is not None
                else PlaneBreakerStatus(
                    plane=VM_PLANE, open=True, allow_routing=False, global_abort=False,
                    reason="vm_plane_breaker_open", classification="env_fail", tripped_by_rc=5,
                )
            )
            _release_lease_bounded()
            return _make_res("breaker_tripped", "vm_plane_breaker_open", fallthrough=True, breaker_status=bstat)

        if install_sigterm:
            prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)

        try:
            rem = attempt.deadline - float(now_fn())
            if rem <= 0:
                return _make_res("timeout", "deadline_exceeded", fallthrough=True)
            max_runtime_s, runtime_err = _resolve_acquire_max_runtime_s(
                rem,
                margin_s=max(DEFAULT_RUN_OVERHEAD_S, self.cleanup_timeout_s),
                provider=provider,
            )
            if runtime_err is not None:
                return _make_res("refused", runtime_err, fallthrough=True)

            common_args = ["--task-id", vm_task_id, "--max-turns", str(self.turn_budget)]
            eff_expected_family = expected_family
            if launch_model is not None and (
                type(launch_model) is not str
                or not launch_model
                or launch_model != launch_model.strip()
                or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in launch_model)
            ):
                return _make_res("refused", VM_WRITER_MODEL_NOT_ALLOWED, fallthrough=True)
            if kind != "review":
                try:
                    load_vm_writer_config(
                        self.lease_adapter.config_dir,
                        self.lease_adapter._child_env.get("PROVIDER_REPO"),
                        expected_model=expected_model,
                        expected_family=expected_family,
                        require_expected=enforce_identity,
                        launch_model=launch_model,
                    )
                except ValueError as exc:
                    return _make_res("refused", str(exc), fallthrough=True)
            if enforce_identity:
                if type(expected_model) is not str or not expected_model.strip():
                    return _make_res("refused", VM_WRITER_IDENTITY_MISSING, fallthrough=True)
                if eff_expected_family is None:
                    eff_expected_family = infer_family_from_model(expected_model)
                if type(eff_expected_family) is not str or not eff_expected_family.strip():
                    return _make_res("refused", VM_WRITER_IDENTITY_MISSING, fallthrough=True)
                common_args.extend([
                    "--expected-model", expected_model.strip(),
                    "--expected-family", eff_expected_family.strip().lower(),
                ])
            if launch_model is not None:
                common_args.extend(["--launch-model", launch_model])
            acquire_args = list(common_args)
            if kind != "review":
                acquire_args.append("--vm-writer")
            if max_runtime_s is not None:
                acquire_args.extend(["--max-runtime-s", str(max_runtime_s)])
            if provider is not None:
                acquire_args.extend(["--provider", provider])
            if image is not None:
                acquire_args.extend(["--image", image])
            lease_res = self.lease_adapter.acquire(args=acquire_args, timeout=min(self.lease_adapter.acquire_timeout, rem))
            if lease_res._raw_rc == 5:
                return _trip_rc5()
            if lease_res.status != "leased":
                if self.breaker is not None and lease_res._raw_rc is not None:
                    self.breaker.record_provider_rc(lease_res._raw_rc, now=int(now_fn()))
                return _make_res(lease_res.status, lease_res.reason or lease_res.status, fallthrough=True)

            contract_lease = Lease(
                attempt_token=attempt.attempt_token, plane=VM_PLANE,
                holder=lease_res.handle or "", expires_at=attempt.deadline,
            )
            if validate_lease(contract_lease) is not None or lease_is_stale(contract_lease, float(now_fn())) is not False:
                _release_lease_bounded()
                return _make_res("timeout", "lease_invalid_or_stale", fallthrough=True)

            rem = attempt.deadline - float(now_fn())
            if rem < float(MIN_SUITE_TIMEOUT_S):
                _release_lease_bounded()
                return _make_res("timeout", "deadline_exceeded", fallthrough=True)

            if on_submit is not None and (reason := on_submit()):
                _release_lease_bounded()
                return _make_res("rejected", reason)

            run_args = common_args + list(extra_run_args)
            if kind == "implement":
                if not writer_spec or bundle_path is not None or patch_text is not None:
                    _release_lease_bounded()
                    return _make_res("failed", "invalid_writer_args")
                stage_dir = tempfile.TemporaryDirectory(prefix="workro-vm-writer-")
                stage = _prepare_writer_stage(os.path.realpath(stage_dir.name), os.fspath(base_repo),
                                              attempt.base_sha, min(60.0, rem), git_cmd)
                if stage is None:
                    _release_lease_bounded()
                    return _make_res("failed", "base_fetch_failed")
                run_args.extend(["--vm-writer", "--writer-spec", writer_spec, "--writer-stage", stage])
                rem = attempt.deadline - float(now_fn())
                if rem < MIN_SUITE_TIMEOUT_S:
                    _release_lease_bounded()
                    return _make_res("timeout", "deadline_exceeded", fallthrough=True)
            eff_suite_timeout = min(MAX_SUITE_TIMEOUT_S, int(math.floor(rem)))
            eff_overhead = max(0.0, min(DEFAULT_RUN_OVERHEAD_S, rem - float(eff_suite_timeout)))
            run_res = self.lease_adapter.run(
                lease_res, run_args,
                suite_timeout=eff_suite_timeout, run_overhead_s=eff_overhead,
            )
            if run_res.raw_rc == 5:
                return _trip_rc5()
            if run_res.status == "timeout" or run_res.timed_out or float(now_fn()) > attempt.deadline:
                _release_lease_bounded()
                return _make_res("timeout", run_res.error or "deadline_exceeded", fallthrough=True)
            if run_res.status != "exited" or run_res.exit_code != 0:
                _release_lease_bounded()
                return _make_res(
                    "failed",
                    run_res.error or f"writer_exit_{run_res.exit_code}",
                    actual_model=run_res.actual_model,
                    actual_family=run_res.actual_family,
                )

            if self.breaker is not None:
                self.breaker.record_provider_rc(0, now=int(now_fn()))

            if kind == "review":
                _release_lease_bounded()
                return _make_res("reviewed", "ok", review_output=run_res.stdout)
            scanned_tree = None
            out_bundle = out_patch = out_patch_b64 = None
            stdout_doc: Optional[Dict[str, Any]] = None
            if kind == "implement":
                proof = _decode_json_object(run_res.stdout.encode("utf-8"))
                allowed_proof_keys = {"scanned_tree", "actual_model", "actual_family"}
                if (not proof or "scanned_tree" not in proof or not set(proof).issubset(allowed_proof_keys)
                        or not vm_accept_sha(proof["scanned_tree"])
                        or run_res.stderr or run_res.truncated or run_res.invalid_utf8
                        or run_res.raw_rc not in (None, 0) or run_res.signal is not None):
                    _release_lease_bounded()
                    return _make_res("failed", "vm_writer_scan_unconfirmed")
                if not enforce_identity:
                    for id_key in ("actual_model", "actual_family"):
                        if id_key in proof and proof[id_key] is not None and type(proof[id_key]) is not str:
                            _release_lease_bounded()
                            return _make_res("failed", "vm_writer_scan_unconfirmed")
                stdout_doc = proof
                scanned_tree = (stage, proof["scanned_tree"])
            else:
                stdout_doc = _decode_json_object(run_res.stdout.encode("utf-8")) if run_res.stdout else None
                out_bundle, out_patch = _extract_vm_artifact_from_stdout(run_res.stdout)
                out_patch_b64, out_malformed = _extract_vm_patch_b64_from_stdout(run_res.stdout)
                if out_malformed:
                    _release_lease_bounded()
                    return _make_res("failed", "malformed_run_output")
                if on_submit is not None and out_bundle is not None:
                    _release_lease_bounded()
                    return _make_res("failed", "vm_bundle_path_forbidden")

            raw_actual_model, raw_actual_family, identity_conflict = _extract_vm_writer_identity(run_res, stdout_doc)
            verified_model: Optional[str] = None
            verified_family: Optional[str] = None
            if enforce_identity:
                if identity_conflict:
                    _release_lease_bounded()
                    return _make_res(
                        "failed",
                        VM_WRITER_IDENTITY_MISMATCH,
                        actual_model=raw_actual_model if type(raw_actual_model) is str else None,
                        actual_family=raw_actual_family if type(raw_actual_family) is str else None,
                    )
                id_ok, id_reason, verified_model, verified_family = verify_vm_writer_identity(
                    expected_model=expected_model,
                    expected_family=eff_expected_family,
                    actual_model=raw_actual_model,
                    actual_family=raw_actual_family,
                )
                if not id_ok:
                    _release_lease_bounded()
                    return _make_res(
                        "failed",
                        id_reason or VM_WRITER_IDENTITY_MISSING,
                        actual_model=verified_model,
                        actual_family=verified_family,
                    )
            elif not identity_conflict:
                if type(raw_actual_model) is str and raw_actual_model.strip():
                    verified_model = raw_actual_model.strip()
                if type(raw_actual_family) is str and raw_actual_family.strip():
                    verified_family = raw_actual_family.strip()

            rem = attempt.deadline - float(now_fn())
            if rem <= 0:
                _release_lease_bounded()
                return _make_res(
                    "timeout", "deadline_exceeded", fallthrough=True,
                    actual_model=verified_model, actual_family=verified_family,
                )

            delivery = export_and_push_vm_commit(
                base_repo=base_repo, base_sha=attempt.base_sha, branch_out=branch_out, push_url=push_url,
                bundle_path=(bundle_path if bundle_path is not None else out_bundle),
                patch_text=(patch_text if patch_text is not None else out_patch),
                owned_files=owned_files, timeout=min(60.0, rem), git_cmd=git_cmd,
                push_credential=push_credential, credential_repo_roots=credential_repo_roots,
                # Explicit caller artifacts keep precedence over the writer's stdout object.
                patch_b64=(out_patch_b64 if bundle_path is None and patch_text is None else None),
                scanned_tree=scanned_tree,
            )
            finished_at = float(now_fn())
            if finished_at > attempt.deadline:
                _release_lease_bounded()
                return _make_res(
                    "timeout", "deadline_exceeded", fallthrough=True, delivery=delivery,
                    actual_model=verified_model, actual_family=verified_family,
                )
            clamped_finish = max(attempt.started_at, finished_at)
            if not delivery.ok or not delivery.sha:
                fail_sha = delivery.sha if (delivery.sha and _HEX40_RE.fullmatch(delivery.sha)) else attempt.base_sha
                fail_receipt = VMWriteReceipt(
                    attempt_token=attempt.attempt_token, kind="write", outcome="failed",
                    finished_at=clamped_finish, base_sha=attempt.base_sha, head_sha=fail_sha,
                    branch=branch_out, sha=fail_sha,
                )
                _release_lease_bounded()
                return _make_res(
                    "failed", delivery.reason, receipt=fail_receipt, delivery=delivery,
                    actual_model=verified_model, actual_family=verified_family,
                )

            receipt = VMWriteReceipt(
                attempt_token=attempt.attempt_token, kind="write", outcome="succeeded",
                finished_at=clamped_finish, base_sha=attempt.base_sha, head_sha=delivery.sha,
                branch=branch_out, sha=delivery.sha,
            )
            rec_err = validate_receipt(receipt, attempt)
            _release_lease_bounded()
            if rec_err is not None:
                return _make_res(
                    "failed", "invalid_receipt", detail=rec_err, delivery=delivery,
                    actual_model=verified_model, actual_family=verified_family,
                )
            return _make_res(
                "succeeded", "ok", receipt=receipt, delivery=delivery,
                actual_model=verified_model, actual_family=verified_family,
            )
        except _VMSigtermInterrupt:
            _release_lease_bounded()
            return _make_res("terminated", "sigterm_cleanup", fallthrough=True)
        finally:
            _release_lease_bounded()
            if install_sigterm and prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if stage_dir is not None:
                stage_dir.cleanup()
