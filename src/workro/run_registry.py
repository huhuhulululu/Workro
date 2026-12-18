"""Host-wide, flock-protected registry of live runs sharing a Workro config directory.

Each run registers its state directory under ``<config_dir>/run-registry.json`` the first
time it dispatches, along with an owner-process liveness signal and TTL.  Concurrent
dispatchers also record pending intents tied to the live ``dispatcher_pid`` while submitting
so two runs cannot race past a shared cap before writing their ``submit`` events.

Ledgers are always read strictly read-only without taking ledger locks, avoiding any
lock-order cycle with callers that hold their own ledger lock.
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

from .ledger import EVENT_TYPES
from .policy import resolve_config_dir
from .schema import unique_object

REGISTRY_FILENAME = "run-registry.json"
LOCK_FILENAME = "run-registry.lock"
REGISTRY_VERSION = 1
DEFAULT_LOCK_TIMEOUT_S = 5.0
DEFAULT_LIVENESS_TTL_S = 6 * 3600.0
DEFAULT_PENDING_TTL_S = 120.0
_LOCK_POLL_INTERVAL_S = 0.01

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_PENDING_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_LOCAL_LANES = frozenset({"local_orca_worker", "local_audit", "local_non_repo"})


class RunRegistryError(ValueError):
    """Fail-closed error raised when host run-registry state is unavailable or corrupt."""

    def __init__(self, message: str, *, code: str = "run_registry_error") -> None:
        self.code = code
        super().__init__(f"{code}: {message}" if code not in message else message)


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_finite_nonneg(val: Any) -> bool:
    try:
        return type(val) in (int, float) and val >= 0 and math.isfinite(val)
    except OverflowError:
        return False


def _is_positive_finite(val: Any) -> bool:
    return _is_finite_nonneg(val) and float(val) > 0.0


def _is_canonical_token(val: Any) -> bool:
    return (
        isinstance(val, str)
        and bool(val)
        and val == val.strip()
        and _CONTROL_CHAR_RE.search(val) is None
    )


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant: {token!r}")


def _resolve_now(now: Optional[float]) -> float:
    if now is None:
        return time.time()
    if not _is_finite_nonneg(now):
        raise RunRegistryError("timestamp must be a finite non-negative number", code="invalid_run_registry_input")
    return float(now)


def _validate_lock_timeout(lock_timeout_s: Any) -> float:
    if not _is_finite_nonneg(lock_timeout_s):
        raise RunRegistryError("lock_timeout_s must be a finite non-negative number", code="invalid_run_registry_input")
    return float(lock_timeout_s)


def _is_pid_zombie(pid: int) -> bool:
    """Return True if a local process is provably a zombie/dead process; fail closed on errors."""
    proc_stat = f"/proc/{pid}/stat"
    if os.path.exists("/proc"):
        try:
            with open(proc_stat, "r", encoding="utf-8", errors="replace") as fh:
                content = fh.read()
        except FileNotFoundError:
            return True
        except OSError:
            return False
        rparen = content.rfind(")")
        if rparen >= 0:
            rest = content[rparen + 1 :].lstrip()
            if rest and rest[0] in ("Z", "X", "x"):
                return True
        return False
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=2.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if proc.returncode != 0:
            return True
        state = proc.stdout.strip()
        return not state or state.startswith("Z")
    return False


def is_pid_dead(pid: Any) -> bool:
    """Return True iff local PID is provably absent or a zombie; fail closed on EPERM/other errors."""
    if not _is_strict_int(pid) or pid < 1:
        return False
    if pid == os.getpid() or pid == os.getppid():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OverflowError:
        return True
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return True
        return False
    return _is_pid_zombie(pid)


def _is_workro_cli_main() -> bool:
    """Return True when running as a short-lived ``bin/workro`` / ``python -m workro`` CLI process."""
    main_mod = sys.modules.get("__main__")
    main_file = getattr(main_mod, "__file__", None)
    if not isinstance(main_file, str) or not main_file:
        return False
    norm = os.path.normpath(main_file)
    base = os.path.basename(norm)
    parent = os.path.basename(os.path.dirname(norm))
    return (parent == "workro" and base in ("__main__.py", "cli.py")) or base == "workro"


def default_owner_pid() -> int:
    """Return the liveness owner PID for the current dispatch.

    ``bin/workro dispatch`` exits right after starting the worker while its parent driver
    (``bin/workro-run`` or caller) stays alive for the duration of the run, so CLI
    invocations track ``os.getppid()``.  In-process callers track ``os.getpid()``.
    """
    if _is_workro_cli_main():
        ppid = os.getppid()
        if _is_strict_int(ppid) and ppid > 1:
            return ppid
    return os.getpid()


def _normalize_state_dir(state_dir: Any) -> str:
    if isinstance(state_dir, Path):
        raw = os.fspath(state_dir)
    elif isinstance(state_dir, str):
        raw = state_dir
    else:
        raise RunRegistryError("state_dir must be a string or Path", code="invalid_run_registry_input")
    if not raw or raw != raw.strip() or _CONTROL_CHAR_RE.search(raw) is not None:
        raise RunRegistryError("state_dir must be a canonical non-empty path", code="invalid_run_registry_input")
    abs_path = os.path.abspath(os.path.expanduser(raw))
    if os.path.lexists(abs_path) and not os.path.isdir(abs_path):
        raise RunRegistryError("state_dir must be a directory", code="invalid_run_registry_input")
    return os.path.realpath(abs_path)


def _resolve_validated_config_dir(config_dir: Optional[Union[str, Path]], *, create: bool) -> Path:
    raw = resolve_config_dir(config_dir)
    if ".." in raw.parts:
        raise RunRegistryError("config_dir must not contain '..'", code="config_dir_invalid")
    abs_path = Path(os.path.abspath(os.fspath(raw)))
    if os.path.lexists(abs_path):
        if os.path.islink(abs_path) or not os.path.isdir(abs_path):
            raise RunRegistryError("config_dir must be a real directory", code="config_dir_invalid")
    elif create:
        try:
            os.makedirs(abs_path, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise RunRegistryError(f"cannot create config_dir: {exc}", code="config_dir_invalid") from exc
        if os.path.islink(abs_path) or not os.path.isdir(abs_path):
            raise RunRegistryError("config_dir must be a real directory", code="config_dir_invalid")
    return abs_path


def registry_path(config_dir: Optional[Union[str, Path]] = None) -> Path:
    """Return the path of the shared host run-registry file."""
    return resolve_config_dir(config_dir) / REGISTRY_FILENAME


def lock_path(config_dir: Optional[Union[str, Path]] = None) -> Path:
    """Return the path of the host-wide run-registry flock lock file."""
    return resolve_config_dir(config_dir) / LOCK_FILENAME


@contextmanager
def _registry_lock(cfg_dir: Path, lock_timeout_s: float) -> Iterator[None]:
    """Acquire the run-registry flock on an independent open file description."""
    deadline = time.monotonic() + lock_timeout_s
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(cfg_dir / LOCK_FILENAME, flags, 0o600)
    except OSError as exc:
        raise RunRegistryError("cannot open run registry lock", code="run_registry_lock_invalid") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RunRegistryError("invalid run registry lock", code="run_registry_lock_invalid")
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, InterruptedError):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RunRegistryError("timed out acquiring run registry lock", code="run_registry_lock_timeout")
                time.sleep(min(_LOCK_POLL_INTERVAL_S, remaining))
            except OSError as exc:
                raise RunRegistryError("cannot acquire run registry lock", code="run_registry_lock_invalid") from exc
        yield
    finally:
        os.close(fd)


def _pending_guard_path(cfg_dir: Path, guard_id: str) -> Path:
    return cfg_dir / f".run-registry-pending-{guard_id}.lock"


def _pending_guard_held(cfg_dir: Path, guard_id: Optional[str]) -> bool:
    if guard_id is None:
        return False
    path = _pending_guard_path(cfg_dir, guard_id)
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RunRegistryError("invalid pending guard lock", code="run_registry_lock_invalid")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        try:
            path.unlink()
        except OSError:
            pass
        return False
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise RunRegistryError("cannot check pending guard lock", code="run_registry_lock_invalid") from exc
    finally:
        if fd >= 0:
            os.close(fd)


def _cleanup_pending_guard(cfg_dir: Path, guard_id: Optional[str]) -> None:
    if not guard_id:
        return
    try:
        _pending_guard_held(cfg_dir, guard_id)
    except RunRegistryError:
        pass


@contextmanager
def pending_guard(config_dir: Optional[Union[str, Path]] = None) -> Iterator[str]:
    """Hold an exclusive lock for the exact lifetime of a single dispatch invocation."""
    cfg_dir = _resolve_validated_config_dir(config_dir, create=True)
    guard_id = os.urandom(16).hex()
    path = _pending_guard_path(cfg_dir, guard_id)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    except OSError as exc:
        raise RunRegistryError("cannot create pending guard lock", code="run_registry_lock_invalid") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RunRegistryError("cannot acquire pending guard lock", code="run_registry_lock_invalid") from exc
        yield guard_id
    finally:
        os.close(fd)
        try:
            _pending_guard_held(cfg_dir, guard_id)
        except RunRegistryError:
            pass


def _validate_run_entry(sd_key: Any, raw: Any) -> Dict[str, Any]:
    if not isinstance(sd_key, str) or not sd_key or not os.path.isabs(sd_key) or _CONTROL_CHAR_RE.search(sd_key) is not None:
        raise RunRegistryError("invalid state_dir key in run registry", code="run_registry_unreadable")
    if not isinstance(raw, dict):
        raise RunRegistryError("malformed run entry in run registry", code="run_registry_unreadable")
    for field in ("state_dir", "owner_pid", "registered_at", "updated_at", "expires_at"):
        if field not in raw:
            raise RunRegistryError(f"run entry missing {field!r}", code="run_registry_unreadable")
    sd = raw["state_dir"]
    owner_pid = raw["owner_pid"]
    registered_at = raw["registered_at"]
    updated_at = raw["updated_at"]
    expires_at = raw["expires_at"]
    if (
        sd != sd_key
        or not _is_strict_int(owner_pid)
        or owner_pid < 1
        or not _is_finite_nonneg(registered_at)
        or not _is_finite_nonneg(updated_at)
        or not _is_finite_nonneg(expires_at)
    ):
        raise RunRegistryError("invalid run entry field value", code="run_registry_unreadable")
    return {
        "state_dir": sd,
        "owner_pid": owner_pid,
        "registered_at": float(registered_at),
        "updated_at": float(updated_at),
        "expires_at": float(expires_at),
    }


def _validate_pending_entry(pid_key: Any, raw: Any) -> Dict[str, Any]:
    if not isinstance(pid_key, str) or not _PENDING_ID_RE.fullmatch(pid_key) or not isinstance(raw, dict):
        raise RunRegistryError("malformed pending entry in run registry", code="run_registry_unreadable")
    for field in (
        "pending_id", "state_dir", "placement", "node_id",
        "attempt", "fence", "dispatcher_pid", "created_at",
    ):
        if field not in raw:
            raise RunRegistryError(f"pending entry missing {field!r}", code="run_registry_unreadable")
    sd = raw["state_dir"]
    placement = raw["placement"]
    node_id = raw["node_id"]
    attempt = raw["attempt"]
    fence = raw["fence"]
    dispatcher_pid = raw["dispatcher_pid"]
    created_at = raw["created_at"]
    has_expires = "expires_at" in raw
    expires_at = raw.get("expires_at")
    if (
        raw["pending_id"] != pid_key
        or not isinstance(sd, str)
        or not sd
        or not os.path.isabs(sd)
        or _CONTROL_CHAR_RE.search(sd) is not None
        or not _is_canonical_token(placement)
        or not _is_canonical_token(node_id)
        or not _is_strict_int(attempt)
        or attempt < 1
        or not _is_strict_int(fence)
        or fence < 1
        or not _is_strict_int(dispatcher_pid)
        or dispatcher_pid < 1
        or not _is_finite_nonneg(created_at)
        or (has_expires and not _is_finite_nonneg(expires_at))
    ):
        raise RunRegistryError("invalid pending entry field value", code="run_registry_unreadable")
    entry: Dict[str, Any] = {
        "pending_id": pid_key,
        "state_dir": sd,
        "placement": placement,
        "node_id": node_id,
        "attempt": attempt,
        "fence": fence,
        "dispatcher_pid": dispatcher_pid,
        "created_at": float(created_at),
    }
    if has_expires:
        entry["expires_at"] = float(expires_at)
    lane = raw.get("lane")
    if lane is not None:
        if not _is_canonical_token(lane):
            raise RunRegistryError("invalid lane in pending entry", code="run_registry_unreadable")
        entry["lane"] = lane
    guard_id = raw.get("guard_id")
    if guard_id is not None:
        if not isinstance(guard_id, str) or not _PENDING_ID_RE.fullmatch(guard_id):
            raise RunRegistryError("invalid guard_id in pending entry", code="run_registry_unreadable")
        entry["guard_id"] = guard_id
    if "ledger_offset" in raw and raw["ledger_offset"] is not None:
        ledger_offset = raw["ledger_offset"]
        if not _is_strict_int(ledger_offset) or ledger_offset < 0:
            raise RunRegistryError("invalid ledger_offset in pending entry", code="run_registry_unreadable")
        entry["ledger_offset"] = ledger_offset
    return entry


def _read_registry_locked(cfg_dir: Path) -> Dict[str, Any]:
    rpath = cfg_dir / REGISTRY_FILENAME
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(rpath, flags)
    except FileNotFoundError:
        return {"version": REGISTRY_VERSION, "runs": {}, "pending": {}}
    except OSError as exc:
        raise RunRegistryError(f"cannot read run registry: {exc}", code="run_registry_unreadable") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RunRegistryError("run registry must be a regular file", code="run_registry_unreadable")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            raw_text = fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise RunRegistryError(f"failed reading run registry: {exc}", code="run_registry_unreadable") from exc
    finally:
        if fd >= 0:
            os.close(fd)

    if not raw_text.strip():
        raise RunRegistryError("run registry is empty", code="run_registry_unreadable")
    try:
        doc = json.loads(raw_text, object_pairs_hook=unique_object, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise RunRegistryError(f"corrupt run registry JSON: {exc}", code="run_registry_unreadable") from exc
    if not isinstance(doc, dict):
        raise RunRegistryError("run registry root must be an object", code="run_registry_unreadable")
    if set(doc.keys()) - {"version", "runs", "pending"}:
        raise RunRegistryError("unexpected keys in run registry", code="run_registry_unreadable")
    if not _is_strict_int(doc.get("version")) or doc["version"] != REGISTRY_VERSION:
        raise RunRegistryError("unsupported run registry version", code="run_registry_unreadable")
    raw_runs = doc.get("runs")
    raw_pending = doc.get("pending", {})
    if not isinstance(raw_runs, dict) or not isinstance(raw_pending, dict):
        raise RunRegistryError("run registry runs and pending must be objects", code="run_registry_unreadable")
    runs = {k: _validate_run_entry(k, v) for k, v in raw_runs.items()}
    pending = {k: _validate_pending_entry(k, v) for k, v in raw_pending.items()}
    return {"version": REGISTRY_VERSION, "runs": runs, "pending": pending}


def _atomic_write_registry_locked(cfg_dir: Path, doc: Mapping[str, Any]) -> None:
    rpath = cfg_dir / REGISTRY_FILENAME
    if os.path.lexists(rpath) and os.path.islink(rpath):
        raise RunRegistryError("run registry must not be a symlink", code="run_registry_unreadable")
    payload = (
        json.dumps(doc, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    tmp_path = os.path.join(os.fspath(cfg_dir), f".{REGISTRY_FILENAME}.tmp.{os.getpid()}.{time.time_ns()}")
    fd = -1
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, rpath)
    except OSError as exc:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise RunRegistryError(f"failed persisting run registry: {exc}", code="run_registry_write_failed") from exc
    dir_fd = -1
    try:
        dir_fd = os.open(cfg_dir, os.O_RDONLY)
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        if dir_fd >= 0:
            os.close(dir_fd)


def _read_ledger_events_readonly(state_dir: str) -> List[Dict[str, Any]]:
    """Read ``state_dir/ledger.jsonl`` strictly read-only without acquiring ledger flock."""
    ledger_file = os.path.join(state_dir, "ledger.jsonl")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(ledger_file, flags)
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as exc:
        raise RunRegistryError(f"cannot read peer ledger: {exc}", code="run_registry_ledger_unreadable") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RunRegistryError("peer ledger.jsonl must be a regular file", code="run_registry_ledger_unreadable")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            lines = fh.readlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise RunRegistryError(f"failed reading peer ledger: {exc}", code="run_registry_ledger_unreadable") from exc
    finally:
        if fd >= 0:
            os.close(fd)

    events: List[Dict[str, Any]] = []
    for lineno, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError) as exc:
            raise RunRegistryError(f"corrupt peer ledger JSONL at line {lineno}: {exc}", code="run_registry_ledger_unreadable") from exc
        if not isinstance(obj, dict):
            raise RunRegistryError(f"non-dict peer ledger line at {lineno}", code="run_registry_ledger_unreadable")
        ev_type = obj.get("type")
        if not isinstance(ev_type, str) or ev_type not in EVENT_TYPES:
            raise RunRegistryError(f"unknown peer ledger event type at line {lineno}", code="run_registry_ledger_unreadable")
        events.append(obj)
    return events


def _pending_event_matches_lane(pending_entry: Mapping[str, Any], ev: Mapping[str, Any]) -> bool:
    p_lane = pending_entry.get("lane")
    ev_lane = ev.get("lane")
    return not (isinstance(p_lane, str) and isinstance(ev_lane, str) and p_lane != ev_lane)


def _pending_ledger_outcome(
    pending_entry: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
) -> Optional[str]:
    """Classify definitive ledger evidence for a pending entry.

    Returns ``"settled"`` on a terminal post-submit receipt, ``"submitted"`` on an
    open ``submit`` or ``unknown_submitted``, ``"aborted"`` on pre-submit failure
    evidence with no submit, or ``None`` when no definitive outcome exists yet.
    """
    node = pending_entry["node_id"]
    attempt = pending_entry["attempt"]
    fence = pending_entry["fence"]
    offset = pending_entry.get("ledger_offset", 0)
    tail = events[offset:] if _is_strict_int(offset) and offset > 0 else events
    has_submitted = False
    has_aborted = False
    for ev in tail:
        if ev.get("node") != node:
            continue
        etype = ev.get("type")
        ev_attempt = ev.get("attempt")
        ev_fence = ev.get("fence")
        if etype == "claim":
            if (
                (ev.get("status") == "write_ahead" or ev.get("state") == "write_ahead")
                and ev_attempt == attempt
                and ev_fence == fence
                and _pending_event_matches_lane(pending_entry, ev)
            ):
                has_aborted = False
            continue
        if etype == "submit":
            if (
                ev_attempt == attempt
                and ev_fence == fence
                and ev.get("status") == "submitted"
                and ev.get("state") in (None, "submitted")
            ):
                has_submitted = True
            continue
        if etype == "unknown_submitted":
            if ev_attempt in (None, attempt) and ev_fence in (None, fence):
                has_submitted = True
            continue
        if etype == "receipt":
            state = ev.get("state")
            status = ev.get("status")
            if state == "before_submit_point":
                if (
                    status in ("submit_not_started", "before_submit_point", "backpressure")
                    and ev_attempt == attempt
                    and ev_fence in (None, fence)
                    and _pending_event_matches_lane(pending_entry, ev)
                ):
                    has_aborted = True
            elif status not in ("before_submit_point", "backpressure"):
                if ev_attempt == attempt and ev_fence == fence:
                    return "settled"
            continue
        if etype == "dispatch_failed":
            if (
                ev.get("status") == "pre_submit_failure"
                and ev_attempt == attempt
                and ev_fence == fence
                and _pending_event_matches_lane(pending_entry, ev)
            ):
                has_aborted = True
    if has_submitted:
        return "submitted"
    if has_aborted:
        return "aborted"
    return None


def _reconcile_locked(
    doc: Mapping[str, Any],
    *,
    now: float,
    cfg_dir: Optional[Path] = None,
    ledger_cache: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> Tuple[Dict[str, Any], bool]:
    live_runs: Dict[str, Dict[str, Any]] = {}
    dirty = False
    for sd, entry in doc["runs"].items():
        if not os.path.isdir(sd) or now >= entry["expires_at"] or is_pid_dead(entry["owner_pid"]):
            dirty = True
            continue
        live_runs[sd] = dict(entry)

    cache = ledger_cache if ledger_cache is not None else {}
    live_pending: Dict[str, Dict[str, Any]] = {}
    for pid_key, entry in doc["pending"].items():
        p_sd = entry["state_dir"]
        guard_id = entry.get("guard_id")
        if not os.path.isdir(p_sd) or is_pid_dead(entry["dispatcher_pid"]):
            if cfg_dir is not None:
                _cleanup_pending_guard(cfg_dir, guard_id)
            dirty = True
            continue
        if cfg_dir is not None and guard_id is not None and not _pending_guard_held(cfg_dir, guard_id):
            dirty = True
            continue
        p_events = cache.get(p_sd)
        if p_events is None:
            p_events = _read_ledger_events_readonly(p_sd)
            cache[p_sd] = p_events
        outcome = _pending_ledger_outcome(entry, p_events)
        if outcome in ("aborted", "settled") or (outcome == "submitted" and p_sd in live_runs):
            if cfg_dir is not None:
                _cleanup_pending_guard(cfg_dir, guard_id)
            dirty = True
            continue
        live_pending[pid_key] = dict(entry)

    return {"version": REGISTRY_VERSION, "runs": live_runs, "pending": live_pending}, dirty


def _normalize_placement(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val:
        return None
    return "local" if (val == "local" or val in _LOCAL_LANES) else val


def _pending_already_in_ledger(pending_entry: Mapping[str, Any], events: Sequence[Mapping[str, Any]]) -> bool:
    return _pending_ledger_outcome(pending_entry, events) is not None


def _pending_settled_in_ledger(pending_entry: Mapping[str, Any], events: Sequence[Mapping[str, Any]]) -> bool:
    return _pending_ledger_outcome(pending_entry, events) in ("aborted", "settled")


def _compute_combined_totals_locked(
    doc: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    totals_fn: Callable[[Sequence[Mapping[str, Any]]], Tuple[int, Dict[str, int], Dict[str, int]]],
    *,
    norm_self: Optional[str],
    exclude_pending_id: Optional[str],
    ledger_cache: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> Tuple[int, Dict[str, int], Dict[str, int]]:
    cur_total, cur_placements, cur_lanes = totals_fn(events)
    total = cur_total
    placements = dict(cur_placements)
    lanes = dict(cur_lanes)

    cache = ledger_cache if ledger_cache is not None else {}
    events_by_dir: Dict[str, Sequence[Mapping[str, Any]]] = {}
    if norm_self is not None:
        events_by_dir[norm_self] = events

    skipped_self = norm_self is not None
    events_list: Optional[List[Mapping[str, Any]]] = list(events) if (not skipped_self and cur_total > 0) else None

    for sd in doc["runs"]:
        if norm_self is not None and sd == norm_self:
            continue
        peer_events = cache.get(sd)
        if peer_events is None:
            peer_events = _read_ledger_events_readonly(sd)
            cache[sd] = peer_events
        if (
            not skipped_self
            and events_list is not None
            and len(peer_events) == len(events_list)
            and peer_events == events_list
        ):
            skipped_self = True
            events_by_dir[sd] = peer_events
            continue
        events_by_dir[sd] = peer_events
        pt, ppl, pln = totals_fn(peer_events)
        total += pt
        for k, v in ppl.items():
            placements[k] = placements.get(k, 0) + v
        for k, v in pln.items():
            lanes[k] = lanes.get(k, 0) + v

    for pid_key, p in doc["pending"].items():
        if exclude_pending_id is not None and pid_key == exclude_pending_id:
            continue
        p_sd = p["state_dir"]
        if p_sd in events_by_dir:
            if _pending_already_in_ledger(p, events_by_dir[p_sd]):
                continue
        else:
            p_events = cache.get(p_sd)
            if p_events is None:
                p_events = _read_ledger_events_readonly(p_sd)
                cache[p_sd] = p_events
            if _pending_settled_in_ledger(p, p_events):
                continue
        total += 1
        pl = _normalize_placement(p["placement"])
        if pl is not None:
            placements[pl] = placements.get(pl, 0) + 1
        ln = p.get("lane")
        if ln is not None:
            lanes[ln] = lanes.get(ln, 0) + 1

    return total, placements, lanes


# ---------- Public API ----------


def register_run(
    state_dir: Union[str, Path],
    *,
    config_dir: Optional[Union[str, Path]] = None,
    owner_pid: Optional[int] = None,
    now: Optional[float] = None,
    ttl_s: Optional[float] = None,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> Dict[str, Any]:
    """Register or refresh ``state_dir`` in the host run registry under ``config_dir``."""
    ts = _resolve_now(now)
    timeout = _validate_lock_timeout(lock_timeout_s)
    eff_ttl = DEFAULT_LIVENESS_TTL_S if ttl_s is None else float(ttl_s)
    if not _is_positive_finite(eff_ttl):
        raise RunRegistryError("ttl_s must be a positive finite number", code="invalid_run_registry_input")
    eff_pid = default_owner_pid() if owner_pid is None else owner_pid
    if not _is_strict_int(eff_pid) or eff_pid < 1:
        raise RunRegistryError("owner_pid must be a positive integer", code="invalid_run_registry_input")
    norm_sd = _normalize_state_dir(state_dir)
    cfg_dir = _resolve_validated_config_dir(config_dir, create=True)

    with _registry_lock(cfg_dir, timeout):
        doc = _read_registry_locked(cfg_dir)
        reconciled, _ = _reconcile_locked(doc, now=ts, cfg_dir=cfg_dir)
        prior = reconciled["runs"].get(norm_sd)
        entry: Dict[str, Any] = {
            "state_dir": norm_sd,
            "owner_pid": eff_pid,
            "registered_at": prior["registered_at"] if prior is not None else ts,
            "updated_at": ts,
            "expires_at": ts + eff_ttl,
        }
        reconciled["runs"][norm_sd] = entry
        _atomic_write_registry_locked(cfg_dir, reconciled)
        return dict(entry)


def list_live_runs(
    *,
    config_dir: Optional[Union[str, Path]] = None,
    now: Optional[float] = None,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> Dict[str, Dict[str, Any]]:
    """Return live registered runs under ``config_dir``, reclaiming dead/expired entries."""
    ts = _resolve_now(now)
    timeout = _validate_lock_timeout(lock_timeout_s)
    cfg_dir = _resolve_validated_config_dir(config_dir, create=False)
    if not (cfg_dir / REGISTRY_FILENAME).exists():
        return {}
    with _registry_lock(cfg_dir, timeout):
        doc = _read_registry_locked(cfg_dir)
        reconciled, dirty = _reconcile_locked(doc, now=ts, cfg_dir=cfg_dir)
        if dirty:
            _atomic_write_registry_locked(cfg_dir, reconciled)
        return {k: dict(v) for k, v in reconciled["runs"].items()}


def shared_inflight_totals(
    events: Sequence[Mapping[str, Any]],
    totals_fn: Callable[[Sequence[Mapping[str, Any]]], Tuple[int, Dict[str, int], Dict[str, int]]],
    *,
    state_dir: Optional[Union[str, Path]] = None,
    config_dir: Optional[Union[str, Path]] = None,
    exclude_pending_id: Optional[str] = None,
    now: Optional[float] = None,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> Tuple[int, Dict[str, int], Dict[str, int]]:
    """Sum in-flight totals across ``events`` and all other live runs sharing ``config_dir``."""
    ts = _resolve_now(now)
    timeout = _validate_lock_timeout(lock_timeout_s)
    cfg_dir = _resolve_validated_config_dir(config_dir, create=False)
    if not (cfg_dir / REGISTRY_FILENAME).exists():
        return totals_fn(events)
    norm_self = _normalize_state_dir(state_dir) if state_dir is not None else None
    with _registry_lock(cfg_dir, timeout):
        doc = _read_registry_locked(cfg_dir)
        ledger_cache: Dict[str, List[Dict[str, Any]]] = {}
        reconciled, dirty = _reconcile_locked(doc, now=ts, cfg_dir=cfg_dir, ledger_cache=ledger_cache)
        if dirty:
            _atomic_write_registry_locked(cfg_dir, reconciled)
        return _compute_combined_totals_locked(
            reconciled,
            events,
            totals_fn,
            norm_self=norm_self,
            exclude_pending_id=exclude_pending_id,
            ledger_cache=ledger_cache,
        )


def admit_dispatch(
    events: Sequence[Mapping[str, Any]],
    totals_fn: Callable[[Sequence[Mapping[str, Any]]], Tuple[int, Dict[str, int], Dict[str, int]]],
    cap_exceeded_fn: Callable[[int, Mapping[str, int], Mapping[str, int]], bool],
    *,
    state_dir: Union[str, Path],
    placement: str,
    lane: Optional[str],
    node_id: str,
    attempt: int,
    fence: int,
    config_dir: Optional[Union[str, Path]] = None,
    owner_pid: Optional[int] = None,
    now: Optional[float] = None,
    ttl_s: Optional[float] = None,
    pending_ttl_s: Optional[float] = None,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    guard_id: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Atomically register ``state_dir``, check shared caps, and reserve a pending dispatch intent."""
    if (
        not _is_canonical_token(placement)
        or (lane is not None and not _is_canonical_token(lane))
        or not _is_canonical_token(node_id)
        or not _is_strict_int(attempt)
        or attempt < 1
        or not _is_strict_int(fence)
        or fence < 1
        or (guard_id is not None and (not isinstance(guard_id, str) or not _PENDING_ID_RE.fullmatch(guard_id)))
    ):
        raise RunRegistryError("invalid dispatch admission input", code="invalid_run_registry_input")
    ts = _resolve_now(now)
    timeout = _validate_lock_timeout(lock_timeout_s)
    eff_ttl = DEFAULT_LIVENESS_TTL_S if ttl_s is None else float(ttl_s)
    eff_pending_ttl = DEFAULT_PENDING_TTL_S if pending_ttl_s is None else float(pending_ttl_s)
    if not _is_positive_finite(eff_ttl) or not _is_positive_finite(eff_pending_ttl):
        raise RunRegistryError("ttl values must be positive finite numbers", code="invalid_run_registry_input")
    eff_pid = default_owner_pid() if owner_pid is None else owner_pid
    if not _is_strict_int(eff_pid) or eff_pid < 1:
        raise RunRegistryError("owner_pid must be a positive integer", code="invalid_run_registry_input")
    norm_sd = _normalize_state_dir(state_dir)
    cfg_dir = _resolve_validated_config_dir(config_dir, create=True)

    with _registry_lock(cfg_dir, timeout):
        doc = _read_registry_locked(cfg_dir)
        ledger_cache: Dict[str, List[Dict[str, Any]]] = {}
        reconciled, _ = _reconcile_locked(doc, now=ts, cfg_dir=cfg_dir, ledger_cache=ledger_cache)
        prior = reconciled["runs"].get(norm_sd)
        reconciled["runs"][norm_sd] = {
            "state_dir": norm_sd,
            "owner_pid": eff_pid,
            "registered_at": prior["registered_at"] if prior is not None else ts,
            "updated_at": ts,
            "expires_at": ts + eff_ttl,
        }
        total, placements, lanes = _compute_combined_totals_locked(
            reconciled,
            events,
            totals_fn,
            norm_self=norm_sd,
            exclude_pending_id=None,
            ledger_cache=ledger_cache,
        )
        if cap_exceeded_fn(total, placements, lanes):
            _atomic_write_registry_locked(cfg_dir, reconciled)
            return False, None
        self_disk_events = ledger_cache.get(norm_sd)
        if self_disk_events is None:
            self_disk_events = _read_ledger_events_readonly(norm_sd)
        pending_id = os.urandom(16).hex()
        pending_entry: Dict[str, Any] = {
            "pending_id": pending_id,
            "state_dir": norm_sd,
            "placement": placement,
            "node_id": node_id,
            "attempt": attempt,
            "fence": fence,
            "dispatcher_pid": os.getpid(),
            "created_at": ts,
            "ledger_offset": len(self_disk_events),
        }
        if lane is not None:
            pending_entry["lane"] = lane
        if guard_id is not None:
            pending_entry["guard_id"] = guard_id
        reconciled["pending"][pending_id] = pending_entry
        _atomic_write_registry_locked(cfg_dir, reconciled)
        return True, pending_id


def release_pending(
    pending_id: Optional[str],
    *,
    config_dir: Optional[Union[str, Path]] = None,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> None:
    """Remove a pending dispatch intent once submit completes or aborts."""
    if not pending_id:
        return
    timeout = _validate_lock_timeout(lock_timeout_s)
    cfg_dir = _resolve_validated_config_dir(config_dir, create=False)
    if not (cfg_dir / REGISTRY_FILENAME).exists():
        return
    with _registry_lock(cfg_dir, timeout):
        doc = _read_registry_locked(cfg_dir)
        if pending_id in doc["pending"]:
            doc["pending"].pop(pending_id, None)
            _atomic_write_registry_locked(cfg_dir, doc)


__all__ = [
    "DEFAULT_LIVENESS_TTL_S",
    "DEFAULT_LOCK_TIMEOUT_S",
    "DEFAULT_PENDING_TTL_S",
    "LOCK_FILENAME",
    "REGISTRY_FILENAME",
    "REGISTRY_VERSION",
    "RunRegistryError",
    "admit_dispatch",
    "default_owner_pid",
    "is_pid_dead",
    "list_live_runs",
    "lock_path",
    "pending_guard",
    "register_run",
    "registry_path",
    "release_pending",
    "shared_inflight_totals",
]
