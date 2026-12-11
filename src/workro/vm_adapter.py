"""Stateless thin adapter for external VM lease entries (Python 3.9 stdlib only).

A leased LeaseResult is single-use for release: the first release attempt marks
that LeaseResult object consumed regardless of outcome and refuses reuse in any
adapter instance. A release that returns unknown leaves the lease for the
external entry/operator; persistence of 'release attempted' across process
restarts is the caller's ledger responsibility.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
import json
import math
import os
import selectors
import stat
import subprocess
import threading
import time
from types import MappingProxyType
from typing import Optional

from .keyallow import _is_strict_command
from .policy import read_config_object, resolve_config_dir
from .schema import unique_object

DEFAULT_LONG_RUNNING_RULES = MappingProxyType({
    "min_minutes": 15,
    "kinds": frozenset({"ci_overflow", "full_suite", "build_matrix", "long_test"}),
})
MAX_ESTIMATED_MINUTES = 10080
MAX_TIMEOUT_S = 3600.0
DEFAULT_MAX_OUTPUT_BYTES = 65536
MAX_OUTPUT_LIMIT = 1048576
QUIET_HTTP_CODES = frozenset({401, 403, 429})
DENY_HTTP_CODES = frozenset({400, 404, 422})
_VALID_STATUSES = frozenset({"leased", "denied", "cooling_down", "unknown", "released"})
_CONSUME_LOCK = threading.Lock()


@dataclass(frozen=True)
class LeaseResult:
    status: str
    handle: Optional[str] = None
    reason: str = ""
    http_status: Optional[int] = None
    _consumed: bool = field(default=False, init=False, repr=False, compare=False)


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


def load_lease_entry(config_dir=None, env=None):
    """Load and validate vm_lease_entry strictly from WORKRO_CONFIG_DIR/config.json."""
    cfg = read_config_object(resolve_config_dir(config_dir=config_dir, env=env) / "config.json")
    return _validate_entry(cfg.get("vm_lease_entry"))


def _build_env(source_env, allowlist):
    if (not isinstance(allowlist, (list, tuple, set, frozenset))
            or any(not _clean_token(k, True) or "=" in k for k in allowlist)):
        raise ValueError("env_allowlist must be a collection of clean variable names")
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


def _run_capped(argv, timeout, env, max_bytes):
    deadline = time.monotonic() + timeout
    try:
        proc = subprocess.Popen(
            argv, shell=False, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
        )
    except OSError:
        return None, None
    chunks, total = [], 0
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            fd = proc.stdout.fileno()
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0 or not sel.select(rem):
                    raise subprocess.TimeoutExpired(argv, timeout)
                data = os.read(fd, min(4096, max_bytes - total + 1))
                if not data:
                    break
                total += len(data)
                if total > max_bytes:
                    proc.kill()
                    proc.wait()
                    return None, None
                chunks.append(data)
        rc = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
    except (OSError, subprocess.TimeoutExpired):
        proc.kill()
        proc.wait()
        return None, None
    finally:
        proc.stdout.close()
    return rc, b"".join(chunks)


def _parse_output(raw):
    try:
        text = raw.decode("utf-8", errors="strict").strip()
        doc = json.loads(text, object_pairs_hook=unique_object) if text else {}
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if (type(doc) is not dict
            or ("ambiguous" in doc and type(doc["ambiguous"]) is not bool)
            or (doc.get("http_status") is not None and type(doc["http_status"]) is not int)
            or (doc.get("status") is not None
                and (type(doc["status"]) is not str or doc["status"] not in _VALID_STATUSES))
            or (doc.get("handle") is not None and not _clean_token(doc["handle"]))
            or (doc.get("reason") is not None and type(doc["reason"]) is not str)):
        return None
    return doc


def _map_result(mode, rc, doc, handle=None):
    if rc is None or doc is None or rc not in (0, 2, 3, 4) or doc.get("ambiguous"):
        code = doc.get("http_status") if isinstance(doc, dict) else None
        return LeaseResult("unknown", handle=handle, reason="unknown", http_status=code)
    st, code, reason = doc.get("status"), doc.get("http_status"), doc.get("reason") or ""
    body_h = doc.get("handle")
    if mode == "release" and body_h is not None and body_h != handle:
        return LeaseResult("unknown", handle=handle, reason="handle_mismatch", http_status=code)
    if mode == "acquire" and rc == 0 and st in (None, "leased") and code in (None, 200, 201, 202) and body_h:
        return LeaseResult("leased", handle=body_h, reason=reason, http_status=code)
    if mode == "release" and rc == 0 and st in (None, "released") and code in (None, 200, 202, 204, 404):
        return LeaseResult("released", handle=handle, reason=reason, http_status=code)
    if (mode == "release" or body_h is None) and (
        (rc == 3 and st in (None, "cooling_down") and code in (None, 401, 403, 429))
        or (rc == 4 and code in QUIET_HTTP_CODES and st in (None, "cooling_down", "denied"))
    ):
        return LeaseResult("cooling_down", handle=handle, reason=reason or "cooling_down", http_status=code)
    if (mode == "release" or body_h is None) and st in (None, "denied") and (
        (rc == 2 and code is None) or (rc == 4 and (code is None or code in DENY_HTTP_CODES))
    ):
        return LeaseResult("denied", handle=handle, reason=reason or f"{mode}_denied", http_status=code)
    return LeaseResult("unknown", handle=handle, reason=reason or f"contradictory_{mode}", http_status=code)


class VMLeaseAdapter:
    """Thin wrapper over an external VM lease entry loaded strictly from operator config."""

    def __init__(self, *, config_dir=None, env=None, timeout=30.0, env_allowlist=(),
                 max_output_bytes=DEFAULT_MAX_OUTPUT_BYTES):
        if not _valid_timeout(timeout):
            raise ValueError("timeout must be a finite number in (0, 3600]")
        if type(max_output_bytes) is not int or not (1 <= max_output_bytes <= MAX_OUTPUT_LIMIT):
            raise ValueError("max_output_bytes must be an int in [1, 1048576]")
        self.entry = load_lease_entry(config_dir=config_dir, env=env)
        self.timeout = float(timeout)
        self.max_output_bytes = max_output_bytes
        self._child_env = _build_env(env, env_allowlist)

    def _exec(self, cmd, args):
        argv = [_validate_entry(self.entry), cmd] + _validate_args(args)
        rc, raw = _run_capped(argv, self.timeout, self._child_env, self.max_output_bytes)
        return rc, (None if raw is None else _parse_output(raw))

    def acquire(self, args=()):
        """Statelessly call external acquire and map to leased/denied/cooling_down/unknown."""
        return _map_result("acquire", *self._exec("acquire", args))

    def release(self, lease, args=()):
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
        return _map_result("release", *self._exec("release", [lease.handle] + clean_args), handle=lease.handle)
