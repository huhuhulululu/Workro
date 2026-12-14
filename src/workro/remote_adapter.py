"""Thin remote dispatch & watch adapter (Python 3.9 stdlib only)."""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import tempfile
import time
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from .keyallow import _is_strict_command
from .policy import read_config_object, resolve_config_dir
from .schema import unique_object

DEFAULT_FAILED_RCS: FrozenSet[int] = frozenset({2, 3, 4, 8, 10, 17, 64, 65, 66, 69})
DEFAULT_STILL_RUNNING_RCS: FrozenSet[int] = frozenset({75})
NEEDS_HUMAN_RCS: FrozenSet[int] = frozenset({1, 2, 11, 13, 20, 21, 22, 23, 24, 124})
DEFAULT_TIMEOUT_S: float = 60.0
MAX_TIMEOUT_S: float = 86400.0
DEFAULT_MAX_OUTPUT_BYTES: int = 65536
DEFAULT_ENV_ALLOWLIST: FrozenSet[str] = frozenset({"PATH"})

_BLOCKED = frozenset({"", "env", "sh", "bash", "zsh", "dash", "ash", "ksh", "csh", "tcsh", "fish", "python", "python3"})
_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_KV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)=([^\s]+)$")
_HANDLE_KEYS = ("handle", "dispatch_id", "agent_id", "terminal_handle", "terminal", "id")
_STRUCT_KEYS = frozenset(_HANDLE_KEYS) | {"status", "state", "wake", "submitted"}
_ACCEPTED_STATUSES = frozenset({"accepted", "submitted"})
_FAILED_STATUSES = frozenset({"not_submitted", "rejected", "failed"})
_DONE_STATUSES = frozenset({"done", "completed", "returned"})
_RUNNING_STATUSES = frozenset({"still_running", "running", "pending", "in_progress", "watching"})


@dataclass(frozen=True)
class SubmitResult:
    state: str
    handle: Optional[str] = None
    rc: Optional[int] = None
    can_redispatch: bool = False
    reason: str = ""
    invoked: bool = True
    registered: bool = False


@dataclass(frozen=True)
class WatchResult:
    state: str
    handle: str
    rc: Optional[int] = None
    can_redispatch: bool = False
    reason: str = ""


def validate_entry_path(entry: Any) -> str:
    """Validate an external entry path like gateway_cmd (absolute, no .., no launcher)."""
    bad = lambda n: n.lower() in _BLOCKED or bool(re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", n.lower()))
    if not _is_strict_command(entry) or entry.endswith(("/", os.sep)) or bad(Path(entry).name):
        raise ValueError("invalid external entry path")
    if os.path.lexists(entry) and bad(Path(os.path.realpath(entry)).name):
        raise ValueError("external entry resolves to blocked launcher")
    return entry


def _finite_positive_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except (OverflowError, ValueError, TypeError):
        return None
    if math.isnan(out) or math.isinf(out) or out <= 0:
        return None
    return out


def validate_timeout(value: Any, *, max_timeout_s: Any = MAX_TIMEOUT_S) -> float:
    """Return ``value`` as a bounded positive finite float or raise ValueError.

    Rejects bool, non-numeric values, ints too large for float, NaN, inf, ``<= 0``
    and anything above ``max_timeout_s`` (itself validated the same way).
    """
    bound = _finite_positive_float(max_timeout_s)
    if bound is None:
        raise ValueError("max_timeout_s must be a positive finite number")
    out = _finite_positive_float(value)
    if out is None or out > bound:
        raise ValueError("timeout must be a positive finite number")
    return out


def validate_handle(value: Any) -> str:
    if type(value) is not str or ".." in value or not _TOKEN_RE.fullmatch(value):
        raise ValueError("invalid handle or identifier")
    return value


def _check_env_allowlist(names: Any) -> FrozenSet[str]:
    if isinstance(names, (str, bytes)) or not isinstance(names, (list, tuple, set, frozenset)):
        raise ValueError("env_allowlist must be a collection of env variable names")
    out = set()
    for name in names:
        if type(name) is not str or not _ENV_NAME_RE.fullmatch(name):
            raise ValueError(f"invalid env variable name: {name!r}")
        out.add(name)
    return frozenset(out)


def load_lane_config(
    lane_id: str,
    *,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    filename: str = "remote.json",
) -> Tuple[str, FrozenSet[str]]:
    """Load validated external entry path and explicit env allowlist from WORKRO_CONFIG_DIR."""
    validate_handle(lane_id)
    if type(filename) is not str or not filename or any(s in filename for s in ("/", "\\", "..", "\x00")):
        raise ValueError("invalid remote config filename")
    doc = read_config_object(resolve_config_dir(config_dir=config_dir, env=env) / filename)
    if not set(doc) <= {"lanes", "env_allowlist"}:
        raise ValueError("unexpected key in remote config")
    top_allow = _check_env_allowlist(doc["env_allowlist"]) if "env_allowlist" in doc else frozenset()
    lanes = doc.get("lanes")
    if type(lanes) is not dict or lane_id not in lanes:
        raise ValueError(f"remote lane not configured: {lane_id!r}")
    spec = lanes[lane_id]
    if type(spec) is str:
        return validate_entry_path(spec), top_allow
    if type(spec) is dict and "entry" in spec and set(spec) <= {"entry", "env_allowlist"}:
        lane_allow = _check_env_allowlist(spec["env_allowlist"]) if "env_allowlist" in spec else frozenset()
        return validate_entry_path(spec["entry"]), top_allow | lane_allow
    raise ValueError(f"invalid remote lane config: {lane_id!r}")


def load_lane_entry(
    lane_id: str,
    *,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    filename: str = "remote.json",
) -> str:
    """Load and validate an external lane entry path from WORKRO_CONFIG_DIR."""
    return load_lane_config(lane_id, config_dir=config_dir, env=env, filename=filename)[0]


def _check_codes(codes: Iterable[int], forbidden: FrozenSet[int]) -> FrozenSet[int]:
    items = list(codes)
    if any(type(c) is not int or c <= 0 or c >= 128 or c in forbidden for c in items):
        raise ValueError("invalid exit code in mapping table")
    return frozenset(items)


def _check_call(entry: Any, args: Any, timeout: Any, max_output_bytes: Any, env: Any, env_allowlist: Any) -> Tuple[str, List[str], Dict[str, str], float]:
    valid = validate_entry_path(entry)
    if isinstance(args, (str, bytes)) or not isinstance(args, (list, tuple)) or any(type(a) is not str or "\x00" in a for a in args):
        raise ValueError("args must be a list or tuple of NUL-free strings")
    bounded_timeout = validate_timeout(timeout)
    if type(max_output_bytes) is not int or max_output_bytes <= 0:
        raise ValueError("max_output_bytes must be a positive int")
    allowed = DEFAULT_ENV_ALLOWLIST | _check_env_allowlist(env_allowlist)
    if env is not None and not isinstance(env, Mapping):
        raise ValueError("env must be a mapping")
    source = os.environ if env is None else env
    child_env: Dict[str, str] = {}
    for key in allowed:
        if key in source:
            val = source[key]
            if type(val) is not str or "\x00" in val:
                raise ValueError(f"invalid env value for {key!r}")
            child_env[key] = val
    return valid, list(args), child_env, bounded_timeout


def _open_hdir(handle_dir: Any, *, create: bool = True) -> Optional[Path]:
    if not isinstance(handle_dir, (str, Path)) or not str(handle_dir) or "\x00" in str(handle_dir):
        raise ValueError("invalid handle_dir")
    p = Path(handle_dir)
    if os.path.lexists(p):
        if not stat.S_ISDIR(os.lstat(p).st_mode):
            raise ValueError("handle_dir must be a non-symlink directory")
        return p.resolve()
    if not create:
        return None
    p.mkdir(parents=True, exist_ok=True)
    return p.resolve()


def _write_json(path: Path, obj: Mapping[str, Any], *, exclusive: bool = False) -> bool:
    if os.path.islink(path):
        raise ValueError("handle file must not be a symlink")
    fd, tmp = tempfile.mkstemp(prefix=".tmp.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, path) if exclusive else os.replace(tmp, path)
        return True
    except FileExistsError:
        read_config_object(path, allow_checkout=True)
        return False
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def list_handles(handle_dir: Union[str, Path]) -> List[Dict[str, Any]]:
    hdir = _open_hdir(handle_dir, create=False)
    if hdir is None:
        return []
    return [read_config_object(hdir / n, allow_checkout=True) for n in sorted(os.listdir(hdir)) if n.endswith(".json") and not n.startswith(".")]


def register_handle(handle_dir: Union[str, Path], handle: str, *, task_id: Optional[str] = None, state: str = "accepted") -> bool:
    """Idempotently register a handle in handle_dir (same handle twice -> one record)."""
    validate_handle(handle)
    if state not in ("accepted", "unknown"):
        raise ValueError("registered handle state must be 'accepted' or 'unknown'")
    hdir = _open_hdir(handle_dir)
    assert hdir is not None
    tid = validate_handle(task_id) if task_id is not None else None
    created = _write_json(hdir / f"{handle}.json", {"handle": handle, "state": state, **({"task_id": tid} if tid else {})}, exclusive=True)
    if tid is not None:
        _write_json(hdir / f".task.{tid}.json", {"state": state, "handle": handle}, exclusive=True)
    return created


def _parse_output(stdout: str) -> Tuple[Dict[str, Any], bool]:
    """Parse strictly structured JSON object or pure key=value lines; reject any prose."""
    text = stdout.strip()
    if not text:
        return {}, True
    if text.startswith("{"):
        try:
            doc = json.loads(text, object_pairs_hook=unique_object)
        except (ValueError, RecursionError):
            return {}, False
        if type(doc) is not dict:
            return {}, False
        fields: Dict[str, Any] = {}
        for k in _STRUCT_KEYS:
            if k not in doc:
                continue
            v = doc[k]
            if k == "submitted":
                if type(v) is not bool:
                    return {}, False
            elif type(v) is not str:
                return {}, False
            fields[k] = v
        return fields, True
    raw_fields: Dict[str, Any] = {}
    for line in text.splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        for tok in parts:
            m = _KV_RE.fullmatch(tok)
            if not m:
                return {}, False
            k, raw_v = m.group(1), m.group(2)
            if k == "submitted":
                if raw_v == "false":
                    val: Any = False
                elif raw_v == "true":
                    val = True
                else:
                    return {}, False
            else:
                val = raw_v
            if k in raw_fields and raw_fields[k] != val:
                return {}, False
            raw_fields[k] = val
    return {k: raw_fields[k] for k in raw_fields if k in _STRUCT_KEYS}, True


def _run_entry(argv: List[str], timeout: float, env: Dict[str, str], max_output_bytes: int) -> Tuple[Optional[int], str, Optional[str]]:
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, shell=False)
    except (FileNotFoundError, PermissionError):
        return None, "", "entry_exec_failed"
    except OSError:
        return None, "", "exec_error"
    assert proc.stdout is not None
    deadline = time.monotonic() + timeout
    buf = bytearray()
    sel = selectors.DefaultSelector()
    try:
        sel.register(proc.stdout, selectors.EVENT_READ)
        fd = proc.stdout.fileno()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not sel.select(remaining):
                proc.kill()
                proc.wait()
                return None, "", "timeout"
            chunk = os.read(fd, min(8192, max_output_bytes - len(buf) + 1))
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_output_bytes:
                proc.kill()
                proc.wait()
                return None, "", "output_too_large"
        try:
            rc = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            return None, "", "timeout"
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        sel.close()
        proc.stdout.close()
    try:
        return rc, buf.decode("utf-8", errors="strict"), None
    except UnicodeDecodeError:
        return rc, "", "invalid_utf8"


def submit(
    lane_entry: str,
    spec_path: Union[str, Path],
    handle_dir: Union[str, Path],
    *,
    args: Sequence[str] = (),
    task_id: Optional[str] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    failed_codes: Iterable[int] = DEFAULT_FAILED_RCS,
    env: Optional[Mapping[str, str]] = None,
    env_allowlist: Iterable[str] = (),
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> SubmitResult:
    """Invoke external dispatch entry and map to accepted / failed / unknown."""
    entry, extra, child_env, timeout = _check_call(lane_entry, args, timeout, max_output_bytes, env, env_allowlist)
    if not isinstance(spec_path, (str, Path)) or not str(spec_path) or "\x00" in str(spec_path):
        raise ValueError("invalid spec_path")
    try:
        if not stat.S_ISREG(os.lstat(spec_path).st_mode):
            raise ValueError("spec_path must be a regular non-symlink file")
    except OSError as exc:
        raise ValueError("spec_path missing or unreadable") from exc
    failed_set, hdir = _check_codes(failed_codes, frozenset({0, 124})), _open_hdir(handle_dir)
    assert hdir is not None
    task_file = (hdir / f".task.{validate_handle(task_id)}.json") if task_id is not None else None
    if task_file is not None and not _write_json(task_file, {"state": "unknown", "handle": None, "reason": "in_flight"}, exclusive=True):
        ex = read_config_object(task_file, allow_checkout=True)
        if ex.get("state") not in ("accepted", "unknown"):
            raise ValueError("corrupt task state record")
        return SubmitResult(ex["state"], ex.get("handle"), None, False, "already_accepted" if ex["state"] == "accepted" else "prior_unknown", False, True)

    rc, stdout, err = _run_entry([entry, str(Path(spec_path).resolve()), *extra], timeout, child_env, max_output_bytes)
    handle: Optional[str] = None
    if err is not None or rc is None:
        state, reason = ("failed", err) if err == "entry_exec_failed" else ("unknown", err or "exec_error")
    else:
        fields, ok = _parse_output(stdout)
        raw = [fields[k] for k in _HANDLE_KEYS if k in fields]
        if ok and raw:
            valid = len(set(raw)) == 1 and all(".." not in h and _TOKEN_RE.fullmatch(h) for h in raw)
            handle, ok = (raw[0], True) if valid else (None, False)
        unarmed = fields.get("wake") == "unarmed"
        submitted_flag = fields.get("submitted")
        statuses = {fields[k] for k in ("status", "state") if k in fields}
        st_conflict = len(statuses) > 1
        st = next(iter(statuses), None) if not st_conflict else None
        if rc < 0 or rc >= 128 or rc == 124:
            state, reason = "unknown", ("timeout" if rc == 124 else "signal")
        elif rc == 0:
            clean_accept = ok and handle is not None and not unarmed and not st_conflict and submitted_flag is not False and (st is None or st in _ACCEPTED_STATUSES)
            state, reason = ("accepted", "accepted") if clean_accept else ("unknown", "wake_unarmed" if unarmed else "unparsable_output")
        elif rc in failed_set:
            explicit_not_sub = (submitted_flag is False or st == "not_submitted") and submitted_flag is not True
            clean_fail = ok and not st_conflict and handle is None and not unarmed and explicit_not_sub and (st is None or st in _FAILED_STATUSES)
            state, reason = ("failed", "rejected") if clean_fail else ("unknown", "post_submit_error" if (handle or unarmed) else "contradictory_output")
        else:
            state, reason = "unknown", ("post_submit_error" if (handle or unarmed) else "unknown_rc")

    reg = False
    try:
        if state == "failed":
            if task_file is not None and os.path.exists(task_file):
                os.unlink(task_file)
        else:
            if handle is not None:
                _write_json(hdir / f"{handle}.json", {"handle": handle, "state": state, **({"task_id": task_id} if task_id else {})}, exclusive=True)
                reg = True
            if task_file is not None:
                _write_json(task_file, {"state": state, "handle": handle, **({"reason": reason} if state == "unknown" else {})})
                reg = True
    except (OSError, ValueError):
        reg = False
    return SubmitResult(state, handle, rc, state == "failed", "accepted_register_warn" if (state == "accepted" and not reg) else reason, True, reg)


def map_watch_result(
    handle: str,
    rc: Optional[int],
    stdout: str = "",
    *,
    timed_out: bool = False,
    still_running_codes: Iterable[int] = DEFAULT_STILL_RUNNING_RCS,
) -> WatchResult:
    """Map an external watcher result to done / needs_human / still_running (never re-dispatch)."""
    validate_handle(handle)
    running_set = _check_codes(still_running_codes, NEEDS_HUMAN_RCS | {0, 124})
    out = lambda state, reason, code=rc: WatchResult(state, handle, code, False, reason)
    if timed_out or rc is None:
        return out("needs_human", "timeout")
    if type(rc) is not int:
        raise ValueError("rc must be an int or None")
    if rc < 0 or rc >= 128 or rc == 124:
        return out("needs_human", "timeout" if rc == 124 else "signal")
    if rc in running_set:
        return out("still_running", f"rc_{rc}")
    if rc != 0:
        return out("needs_human", f"rc_{rc}" if rc in NEEDS_HUMAN_RCS else "unknown_rc")
    fields, ok = _parse_output(stdout) if type(stdout) is str else ({}, False)
    if not ok or fields.get("wake") == "unarmed":
        return out("needs_human", "wake_unarmed" if fields.get("wake") == "unarmed" else "unparsable_output", 0)
    statuses = {fields[k] for k in ("status", "state") if k in fields}
    if len(statuses) > 1:
        return out("needs_human", "conflicting_status", 0)
    st = next(iter(statuses), None)
    if st is None:
        return out("needs_human", "missing_status", 0)
    if st in _DONE_STATUSES:
        return out("done", "done", 0)
    return out("still_running" if st in _RUNNING_STATUSES else "needs_human", st, 0)


def watch(
    watch_entry: str,
    handle: str,
    handle_dir: Optional[Union[str, Path]] = None,
    *,
    args: Sequence[str] = (),
    timeout: float = DEFAULT_TIMEOUT_S,
    still_running_codes: Iterable[int] = DEFAULT_STILL_RUNNING_RCS,
    env: Optional[Mapping[str, str]] = None,
    env_allowlist: Iterable[str] = (),
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> WatchResult:
    """Invoke an external watcher for an accepted handle and map its outcome."""
    entry, extra, child_env, timeout = _check_call(watch_entry, args, timeout, max_output_bytes, env, env_allowlist)
    validate_handle(handle)
    running_set = _check_codes(still_running_codes, NEEDS_HUMAN_RCS | {0, 124})
    hdir = _open_hdir(handle_dir, create=False) if handle_dir is not None else None
    hpath = (hdir / f"{handle}.json") if hdir is not None else None
    if hpath is not None and os.path.lexists(hpath):
        read_config_object(hpath, allow_checkout=True)
    rc, stdout, err = _run_entry([entry, handle, *extra], timeout, child_env, max_output_bytes)
    res = (map_watch_result(handle, None, timed_out=True, still_running_codes=running_set) if err == "timeout"
           else WatchResult("needs_human", handle, rc, False, err) if err
           else map_watch_result(handle, rc, stdout, still_running_codes=running_set))
    if hpath is not None and os.path.lexists(hpath):
        try:
            rec = read_config_object(hpath, allow_checkout=True)
            rec["watch_state"] = res.state
            _write_json(hpath, rec)
        except OSError:
            pass
    return res
