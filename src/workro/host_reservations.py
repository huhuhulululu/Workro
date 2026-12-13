"""Host-wide durable capacity reservation registry across Workro ledgers (stdlib only).

Maintains a single durable JSON registry and a single host-wide ``fcntl.flock``
lock file under ``WORKRO_CONFIG_DIR`` so multiple concurrent ledgers / runs
sharing a host enforce pool capacity caps atomically without over-committing.

Core invariants:
- Fail closed on any ambiguity: unreadable/corrupt/symlinked registry, lock
  timeout, malformed limits, unknown pool cap, or unreadable/corrupt ledger.
- Distinct attempt counting: each reserved, live, or unknown attempt is counted
  at most once per ``(host, pool)`` across all tracked ledgers, even when both
  a reservation entry, a ``submit`` event, and an ``unknown_submitted`` event
  exist for the same attempt.
- Stale heartbeats NEVER free a slot by themselves; only ``release`` with the
  exact matching ``fence`` or an explicit terminal ledger record with the exact
  matching ``fence`` frees a slot.
- Never acquires per-ledger locks while holding the host-wide reservation lock
  (prevents AB-BA deadlocks with callers holding a ledger lock); ledgers are
  scanned strictly read-only.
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
import threading
import time
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, Union

from .ledger import EVENT_TYPES
from .policy import ConfigFileError, read_config_object, resolve_config_dir
from .readings import _parse_local_workers
from .route import (
    LANE_INFLIGHT_CAP_KEY,
    PLANE_CAP_KEY,
    _parse_inflight_cap_map,
    _parse_plane_caps,
    _plane_of,
)
from .scheduler_graph import (
    CONFIRMED_WORKER_RELEASE_STATUSES,
    classify_bound_receipt,
    is_needs_human_receipt,
    is_unconfirmed_writer_receipt,
)
from .schema import unique_object

REGISTRY_FILENAME = "host-reservations.json"
LOCK_FILENAME = "host-reservations.lock"
REGISTRY_VERSION = 1
DEFAULT_LOCK_TIMEOUT_S = 5.0
DEFAULT_RESERVE_TTL_S = 120.0
_LOCK_POLL_INTERVAL_S = 0.01

_VALID_ENTRY_STATES = frozenset({"reserved", "live", "unknown"})
_NON_SUBMITTED_UNKNOWN_REASONS = frozenset({"needs_human: no_eligible_review_lane"})
_PLACEMENT_CAP_KEY = "max_inflight_dispatches_by_placement"
_LOCAL_LANE_NAMES = frozenset({"local_orca_worker", "local_audit", "local_non_repo"})
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: Dict[str, threading.Lock] = {}


class HostReservationError(ValueError):
    """Fail-closed error raised when host reservation state is ambiguous or unavailable."""

    def __init__(self, message: str, *, code: str = "host_reservation_error") -> None:
        self.code = code
        super().__init__(f"{code}: {message}" if code not in message else message)


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_finite_nonneg(val: Any) -> bool:
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(val)
        and val >= 0
    )


def _is_positive_finite(val: Any) -> bool:
    return _is_finite_nonneg(val) and float(val) > 0.0


def _is_pid_dead(pid: Any) -> bool:
    """Return True iff local PID is provably absent (ESRCH); fail closed on EPERM/other errors."""
    if not _is_strict_int(pid) or pid < 1:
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


def _is_non_submitted_unknown_marker(ev: Mapping[str, Any]) -> bool:
    """True for routing-only unknown_submitted markers where no worker was ever submitted."""
    return (
        ev.get("type") == "unknown_submitted"
        and ev.get("reason") in _NON_SUBMITTED_UNKNOWN_REASONS
    )


def _is_unknown_receipt(ev: Mapping[str, Any]) -> bool:
    return ev.get("type") == "receipt" and (
        ev.get("status") == "unknown" or ev.get("state") in ("unknown", "unknown_submitted")
    )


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
        raise HostReservationError("timestamp must be a finite non-negative number", code="invalid_reservation_input")
    return float(now)


def _validate_lock_timeout(lock_timeout_s: Any) -> float:
    if not _is_finite_nonneg(lock_timeout_s):
        raise HostReservationError("lock_timeout_s must be a finite non-negative number", code="invalid_reservation_input")
    return float(lock_timeout_s)


def _resolve_validated_config_dir(config_dir: Optional[Union[str, Path]], *, create: bool) -> Path:
    raw = resolve_config_dir(config_dir)
    if ".." in raw.parts:
        raise HostReservationError("config_dir must not contain '..'", code="config_dir_invalid")
    abs_path = Path(os.path.abspath(os.fspath(raw)))
    if os.path.lexists(abs_path):
        if os.path.islink(abs_path) or not os.path.isdir(abs_path):
            raise HostReservationError("config_dir must be a real directory", code="config_dir_invalid")
    elif create:
        try:
            os.makedirs(abs_path, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise HostReservationError(f"cannot create config_dir: {exc}", code="config_dir_invalid") from exc
        if os.path.islink(abs_path) or not os.path.isdir(abs_path):
            raise HostReservationError("config_dir must be a real directory", code="config_dir_invalid")
    return abs_path


def registry_path(config_dir: Optional[Union[str, Path]] = None) -> Path:
    """Return the path of the shared host reservation registry file."""
    return resolve_config_dir(config_dir) / REGISTRY_FILENAME


def lock_path(config_dir: Optional[Union[str, Path]] = None) -> Path:
    """Return the path of the single host-wide flock lock file."""
    return resolve_config_dir(config_dir) / LOCK_FILENAME


def _get_thread_lock(canonical_lock_path: str) -> threading.Lock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(canonical_lock_path)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[canonical_lock_path] = lock
        return lock


@contextmanager
def _host_lock(cfg_dir: Path, lock_timeout_s: float) -> Iterator[None]:
    """Acquire process-wide thread lock + host-wide fcntl.flock with bounded timeout."""
    lpath = cfg_dir / LOCK_FILENAME
    canonical = os.path.join(os.path.realpath(os.fspath(cfg_dir)), LOCK_FILENAME)
    deadline = time.monotonic() + lock_timeout_s
    tlock = _get_thread_lock(canonical)

    acquired_thread = tlock.acquire(timeout=lock_timeout_s)
    if not acquired_thread:
        raise HostReservationError("timed out waiting for host reservation thread lock", code="reservation_lock_timeout")

    fd = -1
    flocked = False
    try:
        if os.path.lexists(lpath) and os.path.islink(lpath):
            raise HostReservationError("lock file must not be a symlink", code="reservation_lock_invalid")
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(lpath, flags, 0o600)
        except OSError as exc:
            code = "reservation_lock_invalid" if exc.errno == errno.ELOOP else "reservation_lock_invalid"
            raise HostReservationError(f"cannot open host reservation lock file: {exc}", code=code) from exc
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise HostReservationError("host reservation lock file must be a regular file", code="reservation_lock_invalid")

        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                flocked = True
                break
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    if time.monotonic() >= deadline:
                        raise HostReservationError("timed out acquiring host reservation flock", code="reservation_lock_timeout") from exc
                    continue
                if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise HostReservationError("timed out acquiring host reservation flock", code="reservation_lock_timeout") from exc
                    time.sleep(min(_LOCK_POLL_INTERVAL_S, remaining))
                    continue
                raise HostReservationError(f"flock failed: {exc}", code="reservation_lock_invalid") from exc
        yield
    finally:
        if fd >= 0:
            if flocked:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
        tlock.release()


def _normalize_state_dir(state_dir: Any) -> str:
    if isinstance(state_dir, Path):
        raw = os.fspath(state_dir)
    elif isinstance(state_dir, str):
        raw = state_dir
    else:
        raise HostReservationError("state_dir must be a string or Path", code="invalid_reservation_input")
    if not raw or raw != raw.strip() or _CONTROL_CHAR_RE.search(raw) is not None:
        raise HostReservationError("state_dir must be a canonical non-empty path", code="invalid_reservation_input")
    expanded = os.path.expanduser(raw)
    abs_path = os.path.abspath(expanded)
    if os.path.lexists(abs_path) and not os.path.isdir(abs_path):
        raise HostReservationError("state_dir must be a directory", code="invalid_reservation_input")
    return os.path.realpath(abs_path)


def _validate_entry_dict(token_key: Any, raw: Any) -> Dict[str, Any]:
    if not _is_canonical_token(token_key) or not isinstance(raw, dict):
        raise HostReservationError("malformed reservation entry", code="registry_unreadable")
    required = ("host", "pool", "attempt_token", "fence", "state_dir", "state", "reserved_at", "heartbeat_at")
    for field in required:
        if field not in raw:
            raise HostReservationError(f"reservation entry missing {field!r}", code="registry_unreadable")
    host = raw["host"]
    pool = raw["pool"]
    attempt_token = raw["attempt_token"]
    fence = raw["fence"]
    state_dir = raw["state_dir"]
    state = raw["state"]
    reserved_at = raw["reserved_at"]
    heartbeat_at = raw["heartbeat_at"]
    if (
        not _is_canonical_token(host)
        or not _is_canonical_token(pool)
        or not _is_canonical_token(attempt_token)
        or attempt_token != token_key
        or not _is_strict_int(fence)
        or fence < 1
        or not isinstance(state_dir, str)
        or not state_dir
        or not os.path.isabs(state_dir)
        or _CONTROL_CHAR_RE.search(state_dir) is not None
        or not isinstance(state, str)
        or state not in _VALID_ENTRY_STATES
        or not _is_finite_nonneg(reserved_at)
        or not _is_finite_nonneg(heartbeat_at)
    ):
        raise HostReservationError("invalid reservation entry field value", code="registry_unreadable")
    entry: Dict[str, Any] = {
        "host": host,
        "pool": pool,
        "attempt_token": attempt_token,
        "fence": fence,
        "state_dir": state_dir,
        "state": state,
        "reserved_at": float(reserved_at),
        "heartbeat_at": float(heartbeat_at),
    }
    for opt_str in ("node_id", "task_id", "dispatch_id"):
        val = raw.get(opt_str)
        if val is not None:
            if not _is_canonical_token(val):
                raise HostReservationError(f"invalid {opt_str} in reservation entry", code="registry_unreadable")
            entry[opt_str] = val
    att_id = raw.get("attempt_id")
    if att_id is not None:
        if not _is_strict_int(att_id) or att_id < 1:
            raise HostReservationError("invalid attempt_id in reservation entry", code="registry_unreadable")
        entry["attempt_id"] = att_id
    owner_pid = raw.get("owner_pid")
    if owner_pid is not None:
        if not _is_strict_int(owner_pid) or owner_pid < 1:
            raise HostReservationError("invalid owner_pid in reservation entry", code="registry_unreadable")
        entry["owner_pid"] = owner_pid
    expires_at = raw.get("expires_at")
    if expires_at is not None:
        if not _is_finite_nonneg(expires_at):
            raise HostReservationError("invalid expires_at in reservation entry", code="registry_unreadable")
        entry["expires_at"] = float(expires_at)
    return entry


def _read_registry_locked(cfg_dir: Path) -> Dict[str, Any]:
    rpath = cfg_dir / REGISTRY_FILENAME
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(rpath, flags)
    except FileNotFoundError:
        return {"version": REGISTRY_VERSION, "entries": {}, "state_dirs": [], "released": []}
    except OSError as exc:
        raise HostReservationError(f"cannot read reservation registry: {exc}", code="registry_unreadable") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise HostReservationError("reservation registry must be a regular file", code="registry_unreadable")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            raw_text = fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise HostReservationError(f"failed reading reservation registry: {exc}", code="registry_unreadable") from exc
    finally:
        if fd >= 0:
            os.close(fd)

    if not raw_text.strip():
        raise HostReservationError("reservation registry is empty", code="registry_unreadable")
    try:
        doc = json.loads(raw_text, object_pairs_hook=unique_object, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise HostReservationError(f"corrupt reservation registry JSON: {exc}", code="registry_unreadable") from exc
    if not isinstance(doc, dict):
        raise HostReservationError("reservation registry root must be an object", code="registry_unreadable")
    allowed_root = {"version", "entries", "state_dirs", "released"}
    if set(doc.keys()) - allowed_root:
        raise HostReservationError("unexpected keys in reservation registry", code="registry_unreadable")
    if not _is_strict_int(doc.get("version")) or doc["version"] != REGISTRY_VERSION:
        raise HostReservationError("unsupported reservation registry version", code="registry_unreadable")
    raw_entries = doc.get("entries")
    if not isinstance(raw_entries, dict):
        raise HostReservationError("reservation registry entries must be an object", code="registry_unreadable")
    entries = {k: _validate_entry_dict(k, v) for k, v in raw_entries.items()}
    raw_dirs = doc.get("state_dirs", [])
    if not isinstance(raw_dirs, list):
        raise HostReservationError("reservation registry state_dirs must be a list", code="registry_unreadable")
    state_dirs: List[str] = []
    seen_dirs: Set[str] = set()
    for item in raw_dirs:
        if not isinstance(item, str) or not item or not os.path.isabs(item) or _CONTROL_CHAR_RE.search(item) is not None:
            raise HostReservationError("invalid state_dir in reservation registry", code="registry_unreadable")
        if item not in seen_dirs:
            seen_dirs.add(item)
            state_dirs.append(item)
    raw_released = doc.get("released", [])
    if not isinstance(raw_released, list):
        raise HostReservationError("reservation registry released must be a list", code="registry_unreadable")
    released: List[Dict[str, Any]] = []
    for item in raw_released:
        if not isinstance(item, dict):
            raise HostReservationError("invalid released marker in reservation registry", code="registry_unreadable")
        r_tok = item.get("attempt_token")
        r_fence = item.get("fence")
        r_sd = item.get("state_dir")
        if (
            not _is_canonical_token(r_tok)
            or not _is_strict_int(r_fence)
            or r_fence < 1
            or not isinstance(r_sd, str)
            or not r_sd
            or not os.path.isabs(r_sd)
            or _CONTROL_CHAR_RE.search(r_sd) is not None
        ):
            raise HostReservationError("invalid released marker fields in reservation registry", code="registry_unreadable")
        cleaned_rel: Dict[str, Any] = {"attempt_token": r_tok, "fence": r_fence, "state_dir": r_sd}
        for opt_str in ("node_id", "task_id", "dispatch_id"):
            val = item.get(opt_str)
            if val is not None:
                if not _is_canonical_token(val):
                    raise HostReservationError(f"invalid {opt_str} in released marker", code="registry_unreadable")
                cleaned_rel[opt_str] = val
        att_id = item.get("attempt_id")
        if att_id is not None:
            if not _is_strict_int(att_id) or att_id < 1:
                raise HostReservationError("invalid attempt_id in released marker", code="registry_unreadable")
            cleaned_rel["attempt_id"] = att_id
        released.append(cleaned_rel)
    return {"version": REGISTRY_VERSION, "entries": entries, "state_dirs": state_dirs, "released": released}


def _atomic_write_registry_locked(cfg_dir: Path, doc: Mapping[str, Any]) -> None:
    rpath = cfg_dir / REGISTRY_FILENAME
    if os.path.lexists(rpath) and os.path.islink(rpath):
        raise HostReservationError("reservation registry must not be a symlink", code="registry_unreadable")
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
        raise HostReservationError(f"failed persisting reservation registry: {exc}", code="registry_write_failed") from exc
    # Best-effort parent directory fsync for crash durability.
    dir_fd = -1
    try:
        dir_fd = os.open(cfg_dir, os.O_RDONLY)
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        if dir_fd >= 0:
            os.close(dir_fd)


# ---------- Pool Cap Resolution ----------


def _unwrap_cap_mapping(raw: Any) -> Optional[Mapping[str, Any]]:
    if not isinstance(raw, dict):
        return None
    if "value" in raw:
        if set(raw.keys()) - {"value", "source", "trial_until"}:
            return None
        inner = raw["value"]
        return inner if isinstance(inner, dict) else None
    return raw


def _resolve_pool_cap(
    host: str,
    pool: str,
    *,
    cap: Optional[int],
    cfg_dir: Path,
    limits_path: Optional[Union[str, Path]],
) -> int:
    if cap is not None:
        if not _is_strict_int(cap) or cap < 0:
            raise HostReservationError("cap must be a non-negative integer", code="invalid_pool_cap")
        return cap

    lpath = Path(limits_path) if limits_path is not None else (cfg_dir / "limits.json")
    try:
        limits_doc = read_config_object(lpath)
    except ConfigFileError as exc:
        raise HostReservationError(str(exc), code="limits_unreadable") from exc

    # 1. Explicit per-(host, pool) cap map: host_pool_caps[host][pool].
    if "host_pool_caps" in limits_doc:
        hpc = _unwrap_cap_mapping(limits_doc["host_pool_caps"])
        if hpc is None:
            raise HostReservationError("invalid host_pool_caps in limits.json", code="invalid_pool_cap")
        host_map = hpc.get(host)
        if host_map is not None:
            if not isinstance(host_map, dict):
                raise HostReservationError("invalid host entry in host_pool_caps", code="invalid_pool_cap")
            if pool in host_map:
                val = host_map[pool]
                if not _is_strict_int(val) or val < 0:
                    raise HostReservationError("invalid cap value in host_pool_caps", code="invalid_pool_cap")
                return val

    # 2. Explicit pool_caps: supports {pool: int}, {"host:pool": int}, or {host: {pool: int}}.
    if "pool_caps" in limits_doc:
        pc = _unwrap_cap_mapping(limits_doc["pool_caps"])
        if pc is None:
            raise HostReservationError("invalid pool_caps in limits.json", code="invalid_pool_cap")
        composite = f"{host}:{pool}"
        if composite in pc:
            val = pc[composite]
            if not _is_strict_int(val) or val < 0:
                raise HostReservationError("invalid composite cap value in pool_caps", code="invalid_pool_cap")
            return val
        host_entry = pc.get(host)
        if isinstance(host_entry, dict) and pool in host_entry:
            val = host_entry[pool]
            if not _is_strict_int(val) or val < 0:
                raise HostReservationError("invalid nested cap value in pool_caps", code="invalid_pool_cap")
            return val
        if pool in pc:
            val = pc[pool]
            if not _is_strict_int(val) or val < 0:
                raise HostReservationError("invalid pool cap value in pool_caps", code="invalid_pool_cap")
            return val

    # 3. Standard Workro limits.json caps (plane_caps, placement/lane inflight caps, local_workers).
    candidates: List[int] = []
    if PLANE_CAP_KEY in limits_doc:
        plane_caps, plane_err = _parse_plane_caps(limits_doc)
        if plane_err is not None or plane_caps is None:
            raise HostReservationError(plane_err or "invalid plane_caps in limits.json", code="invalid_pool_cap")
        if pool in plane_caps:
            candidates.append(plane_caps[pool])

    if _PLACEMENT_CAP_KEY in limits_doc:
        pl_caps, pl_ok = _parse_inflight_cap_map(limits_doc, _PLACEMENT_CAP_KEY, min_val=1)
        if not pl_ok or pl_caps is None:
            raise HostReservationError("invalid max_inflight_dispatches_by_placement", code="invalid_pool_cap")
        if pool in pl_caps:
            candidates.append(pl_caps[pool])

    if LANE_INFLIGHT_CAP_KEY in limits_doc:
        ln_caps, ln_ok = _parse_inflight_cap_map(limits_doc, LANE_INFLIGHT_CAP_KEY, min_val=0)
        if not ln_ok or ln_caps is None:
            raise HostReservationError("invalid max_inflight_dispatches_by_lane", code="invalid_pool_cap")
        if pool in ln_caps:
            candidates.append(ln_caps[pool])

    if pool == "local" and "local_workers" in limits_doc:
        _soft, hard, lw_ok = _parse_local_workers(limits_doc)
        if not lw_ok or hard is None:
            raise HostReservationError("invalid local_workers in limits.json", code="invalid_pool_cap")
        candidates.append(hard)

    if candidates:
        return min(candidates)

    raise HostReservationError(f"no configured cap for host={host!r} pool={pool!r}", code="pool_cap_unknown")


# ---------- Read-Only Ledger Scanning & Reconciliation ----------


def _read_ledger_events_readonly(state_dir: str) -> List[Dict[str, Any]]:
    """Read state_dir/ledger.jsonl strictly read-only without acquiring ledger flock."""
    ledger_file = os.path.join(state_dir, "ledger.jsonl")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(ledger_file, flags)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise HostReservationError(f"cannot read ledger: {exc}", code="ledger_unreadable") from exc

    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise HostReservationError("ledger.jsonl must be a regular file", code="ledger_unreadable")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            lines = fh.readlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise HostReservationError(f"failed reading ledger: {exc}", code="ledger_unreadable") from exc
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
            raise HostReservationError(f"corrupt JSONL at line {lineno}: {exc}", code="ledger_unreadable") from exc
        if not isinstance(obj, dict):
            raise HostReservationError(f"non-dict ledger line at {lineno}", code="ledger_unreadable")
        ev_type = obj.get("type")
        if not isinstance(ev_type, str) or ev_type not in EVENT_TYPES:
            raise HostReservationError(f"unknown ledger event type at line {lineno}", code="ledger_unreadable")
        events.append(obj)
    return events


def _event_task_id(ev: Mapping[str, Any]) -> Optional[str]:
    graph = ev.get("graph")
    if isinstance(graph, str) and graph:
        return graph
    feature = ev.get("feature")
    if isinstance(feature, str) and feature:
        return feature
    return None


def _event_candidate_tokens(ev: Mapping[str, Any]) -> Set[str]:
    tokens: Set[str] = set()
    sample_ref = ev.get("sample_ref")
    if isinstance(sample_ref, str) and sample_ref:
        tokens.add(sample_ref)
    node = ev.get("node")
    attempt = ev.get("attempt")
    task_id = _event_task_id(ev)
    if isinstance(node, str) and node:
        tokens.add(node)
        if _is_strict_int(attempt) and attempt >= 1:
            tokens.add(f"{node}:{attempt}")
            tokens.add(f"{node}/{attempt}")
            if task_id:
                tokens.add(f"{task_id}:{node}:{attempt}")
                tokens.add(f"{task_id}/{node}/{attempt}")
    return tokens


def _entry_matches_event(entry: Mapping[str, Any], ev: Mapping[str, Any], *, require_fence: bool) -> bool:
    entry_fence = entry["fence"]
    ev_fence = ev.get("fence")
    if require_fence:
        if not _is_strict_int(ev_fence) or ev_fence != entry_fence:
            return False
    elif ev_fence is not None and (not _is_strict_int(ev_fence) or ev_fence != entry_fence):
        return False

    e_did = entry.get("dispatch_id")
    e_node = entry.get("node_id")
    e_task = entry.get("task_id")
    e_att = entry.get("attempt_id")

    if e_did is not None or e_node is not None:
        if e_did is not None and ev.get("sample_ref") != e_did:
            return False
        if e_node is not None and ev.get("node") != e_node:
            return False
        if e_att is not None and ev.get("attempt") is not None and ev.get("attempt") != e_att:
            return False
        ev_task = _event_task_id(ev)
        if e_task is not None and ev_task is not None and ev_task != e_task:
            return False
        return True

    return entry["attempt_token"] in _event_candidate_tokens(ev)


def _is_local_placement(raw_placement: Any, raw_lane: Any, route_placement: Optional[str]) -> bool:
    if isinstance(route_placement, str) and route_placement.strip():
        rp = route_placement.strip()
        return rp == "local" or rp in _LOCAL_LANE_NAMES or rp.startswith("local_")
    if isinstance(raw_placement, str) and raw_placement.strip():
        pl = raw_placement.strip()
        if pl == "local" or pl in _LOCAL_LANE_NAMES or pl.startswith("local_"):
            return True
        if isinstance(raw_lane, str) and raw_lane.strip():
            return False
        low = pl.lower()
        return not any(tok in low for tok in ("cloud", "vm", "remote"))
    if isinstance(raw_lane, str) and raw_lane.strip():
        ln = raw_lane.strip()
        if ln == "local" or ln in _LOCAL_LANE_NAMES or ln.startswith("local_"):
            return True
        low = ln.lower()
        return not any(tok in low for tok in ("cloud", "vm", "remote"))
    return True


def _ledger_event_host_pool(ev: Mapping[str, Any], route_placement: Optional[str]) -> Tuple[str, str]:
    raw_pl = ev.get("placement")
    raw_ln = ev.get("lane")
    if _is_local_placement(raw_pl, raw_ln, route_placement):
        return "local", "local"
    eff_pl = (
        route_placement.strip()
        if isinstance(route_placement, str) and route_placement.strip()
        else (raw_pl.strip() if isinstance(raw_pl, str) and raw_pl.strip() else str(raw_ln).strip())
    )
    plane = _plane_of(eff_pl) or eff_pl
    return eff_pl, plane


def _is_explicit_terminal_receipt(ev: Mapping[str, Any], submit_ev: Optional[Mapping[str, Any]]) -> bool:
    if ev.get("type") != "receipt":
        return False
    state = ev.get("state")
    status = ev.get("status")
    if state == "before_submit_point" or status in ("before_submit_point", "backpressure"):
        return False
    if submit_ev is not None:
        if is_unconfirmed_writer_receipt(ev, submit_ev):
            return False
        if submit_ev.get("sample_ref") is not None:
            return classify_bound_receipt(ev, submit_ev) is not None
        sub_att = submit_ev.get("attempt")
        if sub_att is not None and ev.get("attempt") != sub_att:
            return False
    # No preceding submit with sample_ref (e.g. receipt-only record or submit timeout): require strict terminal shape.
    if state == "writer_unconfirmed":
        return False
    ec = ev.get("exit_code")
    if status == "completed" and state in (None, "completed") and _is_strict_int(ec) and ec == 0:
        return True
    if is_needs_human_receipt(ev):
        return True
    if status == "failed" and state in (None, "failed") and _is_strict_int(ec) and ec != 0:
        return True
    return False


def _is_pre_submit_terminal(ev: Mapping[str, Any]) -> bool:
    ev_type = ev.get("type")
    if ev_type == "dispatch_failed" and ev.get("status") == "pre_submit_failure":
        return True
    if ev_type == "receipt" and ev.get("state") == "before_submit_point":
        return ev.get("status") in ("submit_not_started", "before_submit_point", "backpressure")
    return False


def _allows_unfenced_settlement(entry: Mapping[str, Any], matched_submit: Optional[Mapping[str, Any]]) -> bool:
    return (
        matched_submit is not None
        and matched_submit.get("fence") is None
        and entry["fence"] == 1
    )


def _evaluate_entry_against_events(
    entry: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    *,
    now: Optional[float] = None,
) -> Optional[str]:
    """Return reconciled entry state ('reserved'|'live'|'unknown'), or None if explicitly terminal or orphaned."""
    state: Optional[str] = entry["state"]
    saw_failed_receipt = False
    saw_worker_release = False
    has_uncleared_write_ahead = False
    matched_submit: Optional[Mapping[str, Any]] = None
    known_sample_ref: Optional[str] = entry.get("dispatch_id")

    for ev in events:
        ev_type = ev.get("type")
        if ev_type == "claim":
            if ev.get("state") == "write_ahead" and _entry_matches_event(entry, ev, require_fence=False):
                has_uncleared_write_ahead = True
            continue
        if ev_type in ("unknown_submitted", "dispatch_unknown"):
            if _is_non_submitted_unknown_marker(ev):
                continue
            if _entry_matches_event(entry, ev, require_fence=False):
                if known_sample_ref is None and isinstance(ev.get("sample_ref"), str) and ev.get("sample_ref"):
                    known_sample_ref = ev["sample_ref"]
                state = "unknown"
                saw_failed_receipt = False
                saw_worker_release = False
            continue
        if ev_type == "submit":
            if ev.get("status") in (None, "submitted") and ev.get("state") in (None, "submitted"):
                if _entry_matches_event(entry, ev, require_fence=False):
                    matched_submit = ev
                    if known_sample_ref is None and isinstance(ev.get("sample_ref"), str) and ev.get("sample_ref"):
                        known_sample_ref = ev["sample_ref"]
                    if state == "reserved":
                        state = "live"
            continue
        if ev_type == "dispatch_failed":
            if _is_pre_submit_terminal(ev) and _entry_matches_event(entry, ev, require_fence=True):
                has_uncleared_write_ahead = False
                if state == "reserved":
                    state = None
            continue
        if ev_type == "worker_release":
            req_fence = not _allows_unfenced_settlement(entry, matched_submit)
            if ev.get("status") in CONFIRMED_WORKER_RELEASE_STATUSES and _entry_matches_event(entry, ev, require_fence=req_fence):
                if known_sample_ref is not None and ev.get("status") != "operator_override" and ev.get("sample_ref") != known_sample_ref:
                    continue
                if ev.get("status") == "operator_override":
                    state = None
                    saw_failed_receipt = False
                    saw_worker_release = False
                else:
                    saw_worker_release = True
                    if saw_failed_receipt:
                        state = None
                        saw_failed_receipt = False
                        saw_worker_release = False
            continue
        if ev_type == "receipt":
            if _is_unknown_receipt(ev):
                if _entry_matches_event(entry, ev, require_fence=False):
                    if known_sample_ref is None and isinstance(ev.get("sample_ref"), str) and ev.get("sample_ref"):
                        known_sample_ref = ev["sample_ref"]
                    state = "unknown"
                    saw_failed_receipt = False
                    saw_worker_release = False
                continue
            req_fence = not _allows_unfenced_settlement(entry, matched_submit)
            if _is_pre_submit_terminal(ev):
                if _entry_matches_event(entry, ev, require_fence=req_fence):
                    has_uncleared_write_ahead = False
                    if state == "reserved":
                        state = None
                continue
            if not _entry_matches_event(entry, ev, require_fence=req_fence):
                continue
            if known_sample_ref is not None and ev.get("sample_ref") != known_sample_ref:
                continue
            if _is_explicit_terminal_receipt(ev, matched_submit):
                state = None
                saw_failed_receipt = False
                saw_worker_release = False
            elif ev.get("status") == "failed" or is_needs_human_receipt(ev):
                saw_failed_receipt = True
                if saw_worker_release:
                    state = None
                    saw_failed_receipt = False
                    saw_worker_release = False

    if state == "reserved" and not has_uncleared_write_ahead:
        owner_pid = entry.get("owner_pid")
        if owner_pid is not None and _is_pid_dead(owner_pid):
            return None
        expires_at = entry.get("expires_at")
        if expires_at is not None and now is not None and now >= expires_at:
            return None
    return state


def _extract_unsettled_ledger_attempts(
    state_dir: str,
    events: Sequence[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    """Return distinct unsettled live/unknown attempts from one ledger's events."""
    routes_by_fence: Dict[Tuple[str, Any], str] = {}
    latest_route_by_node: Dict[str, Tuple[Any, str]] = {}
    pending_submits: List[Dict[str, Any]] = []
    unknown_by_key: Dict[Tuple[Any, ...], Dict[str, Any]] = {}

    def _route_pl(node: Any, fence: Any) -> Optional[str]:
        if not isinstance(node, str) or not node:
            return None
        if fence is not None and (node, fence) in routes_by_fence:
            return routes_by_fence[(node, fence)]
        latest = latest_route_by_node.get(node)
        if latest is not None and (fence is None or latest[0] is None or latest[0] == fence):
            return latest[1]
        return None

    def _match_unknown_key(node_val: Any, task_val: Optional[str], att_val: Any, fence_val: Any) -> Optional[Tuple[Any, ...]]:
        if not isinstance(node_val, str) or not node_val:
            return None
        for k in unknown_by_key:
            if len(k) != 5:
                continue
            _sd, k_task, k_node, k_att, k_fence = k
            if k_node != node_val:
                continue
            if task_val is not None and k_task is not None and k_task != task_val:
                continue
            if att_val is not None and k_att is not None and k_att != att_val:
                continue
            if fence_val is not None and k_fence is not None and k_fence != fence_val:
                continue
            return k
        return None

    for idx, ev in enumerate(events):
        ev_type = ev.get("type")
        node = ev.get("node")
        fence = ev.get("fence")
        task_id = _event_task_id(ev)

        if ev_type == "route":
            pl = ev.get("placement")
            if isinstance(node, str) and node and isinstance(pl, str) and pl.strip():
                if fence is not None:
                    routes_by_fence[(node, fence)] = pl.strip()
                latest_route_by_node[node] = (fence, pl.strip())
            continue

        if ev_type in ("unknown_submitted", "dispatch_unknown") or _is_unknown_receipt(ev):
            if _is_non_submitted_unknown_marker(ev):
                continue
            matched_sub: Optional[Dict[str, Any]] = None
            kept: List[Dict[str, Any]] = []
            for sub in pending_submits:
                same_node = isinstance(node, str) and sub["node"] == node
                same_task = task_id is None or sub["task_id"] is None or sub["task_id"] == task_id
                same_att = ev.get("attempt") is None or sub["attempt"] is None or sub["attempt"] == ev.get("attempt")
                same_fence = fence is None or sub["fence"] is None or sub["fence"] == fence
                if matched_sub is None and same_node and same_task and same_att and same_fence:
                    matched_sub = sub
                else:
                    kept.append(sub)
            pending_submits = kept
            if matched_sub is not None:
                key = matched_sub["attempt_key"]
                host, pool = matched_sub["host"], matched_sub["pool"]
                rep_ev = matched_sub["event"]
                ev_tokens = matched_sub["tokens"] | _event_candidate_tokens(ev)
                eff_fence = matched_sub["fence"] if matched_sub["fence"] is not None else fence
                eff_sample = matched_sub["sample_ref"] if matched_sub["sample_ref"] is not None else ev.get("sample_ref")
                unknown_by_key[key] = {
                    "state_dir": state_dir,
                    "host": host,
                    "pool": pool,
                    "state": "unknown",
                    "node": matched_sub["node"],
                    "task_id": matched_sub["task_id"],
                    "attempt": matched_sub["attempt"],
                    "fence": eff_fence,
                    "sample_ref": eff_sample,
                    "submit_event": matched_sub["event"],
                    "event": rep_ev,
                    "tokens": ev_tokens,
                    "failed_receipt_seen": False,
                    "worker_release_seen": False,
                }
            else:
                existing_uk = _match_unknown_key(node, task_id, ev.get("attempt"), fence)
                if existing_uk is not None:
                    unknown_by_key[existing_uk]["tokens"] |= _event_candidate_tokens(ev)
                    if unknown_by_key[existing_uk]["sample_ref"] is None and ev.get("sample_ref") is not None:
                        unknown_by_key[existing_uk]["sample_ref"] = ev.get("sample_ref")
                else:
                    host, pool = _ledger_event_host_pool(ev, _route_pl(node, fence))
                    key = (
                        (state_dir, task_id, node, ev.get("attempt"), fence)
                        if isinstance(node, str) and node
                        else (state_dir, "__anon__", idx)
                    )
                    unknown_by_key[key] = {
                        "state_dir": state_dir,
                        "host": host,
                        "pool": pool,
                        "state": "unknown",
                        "node": node,
                        "task_id": task_id,
                        "attempt": ev.get("attempt"),
                        "fence": fence,
                        "sample_ref": ev.get("sample_ref"),
                        "submit_event": None,
                        "event": ev,
                        "tokens": _event_candidate_tokens(ev),
                        "failed_receipt_seen": False,
                        "worker_release_seen": False,
                    }
            continue

        if ev_type == "submit":
            if ev.get("status") not in (None, "submitted") or ev.get("state") not in (None, "submitted"):
                continue
            key = (
                (state_dir, task_id, node, ev.get("attempt"), fence)
                if isinstance(node, str) and node
                else (state_dir, "__submit__", idx)
            )
            if _match_unknown_key(node, task_id, ev.get("attempt"), fence) is not None:
                continue
            host, pool = _ledger_event_host_pool(ev, _route_pl(node, fence))
            pending_submits.append({
                "attempt_key": key,
                "state_dir": state_dir,
                "host": host,
                "pool": pool,
                "state": "live",
                "node": node,
                "task_id": task_id,
                "attempt": ev.get("attempt"),
                "fence": fence,
                "sample_ref": ev.get("sample_ref"),
                "event": ev,
                "tokens": _event_candidate_tokens(ev),
                "failed_receipt_seen": False,
                "worker_release_seen": False,
            })
            continue

        if ev_type == "worker_release":
            if ev.get("status") not in CONFIRMED_WORKER_RELEASE_STATUSES:
                continue
            for k, unk in list(unknown_by_key.items()):
                if not isinstance(node, str) or unk["node"] != node:
                    continue
                if unk["fence"] is not None and fence != unk["fence"]:
                    continue
                if unk["attempt"] is not None and ev.get("attempt") is not None and ev.get("attempt") != unk["attempt"]:
                    continue
                if unk["sample_ref"] is not None and ev.get("sample_ref") != unk["sample_ref"]:
                    continue
                unk["worker_release_seen"] = True
                if unk["failed_receipt_seen"] or ev.get("status") == "operator_override":
                    del unknown_by_key[k]
            for sidx, sub in enumerate(pending_submits):
                if sub["node"] != node:
                    continue
                if sub["fence"] is not None and fence != sub["fence"]:
                    continue
                if sub["attempt"] is not None and ev.get("attempt") is not None and ev.get("attempt") != sub["attempt"]:
                    continue
                if sub["sample_ref"] is not None and ev.get("sample_ref") != sub["sample_ref"]:
                    continue
                sub["worker_release_seen"] = True
                if sub["failed_receipt_seen"] or ev.get("status") == "operator_override":
                    pending_submits.pop(sidx)
                break
            continue

        if ev_type == "receipt":
            if _is_pre_submit_terminal(ev):
                continue
            matched_pending = False
            for sidx, sub in enumerate(pending_submits):
                if sub["node"] != node:
                    continue
                if sub["fence"] is not None and fence != sub["fence"]:
                    continue
                if sub["task_id"] is not None and task_id is not None and sub["task_id"] != task_id:
                    continue
                if _is_explicit_terminal_receipt(ev, sub["event"]):
                    pending_submits.pop(sidx)
                    matched_pending = True
                    break
                if (ev.get("status") == "failed" or is_needs_human_receipt(ev)) and (
                    sub["attempt"] is None or ev.get("attempt") == sub["attempt"]
                ) and (sub["sample_ref"] is None or ev.get("sample_ref") == sub["sample_ref"]):
                    sub["failed_receipt_seen"] = True
                    if sub["worker_release_seen"]:
                        pending_submits.pop(sidx)
                    matched_pending = True
                    break
            if matched_pending:
                continue
            for k, unk in list(unknown_by_key.items()):
                if not isinstance(node, str) or unk["node"] != node:
                    continue
                if unk["fence"] is not None and fence != unk["fence"]:
                    continue
                if unk["task_id"] is not None and task_id is not None and unk["task_id"] != task_id:
                    continue
                if unk["attempt"] is not None and ev.get("attempt") != unk["attempt"]:
                    continue
                if unk["sample_ref"] is not None and ev.get("sample_ref") != unk["sample_ref"]:
                    continue
                if _is_explicit_terminal_receipt(ev, unk["submit_event"]):
                    del unknown_by_key[k]
                    break
                if ev.get("status") == "failed" or is_needs_human_receipt(ev):
                    unk["failed_receipt_seen"] = True
                    if unk["worker_release_seen"]:
                        del unknown_by_key[k]
                    break

    return [*pending_submits, *unknown_by_key.values()]


def _reconcile_registry(
    doc: Dict[str, Any],
    *,
    extra_state_dirs: Sequence[str] = (),
    now: Optional[float] = None,
) -> Tuple[Dict[str, Any], Dict[Tuple[str, str], int], Dict[str, List[Dict[str, Any]]], bool]:
    """Reconcile registry entries against all tracked ledgers; return (new_doc, host_pool_counts, unsettled_by_dir, dirty)."""
    entries: Dict[str, Dict[str, Any]] = {k: dict(v) for k, v in doc["entries"].items()}
    tracked_dirs: List[str] = list(doc.get("state_dirs", []))
    released_markers: List[Dict[str, Any]] = [dict(r) for r in doc.get("released", [])]
    seen_dirs: Set[str] = set(tracked_dirs)
    dirty = False

    for sd in [e["state_dir"] for e in entries.values()] + list(extra_state_dirs):
        if sd not in seen_dirs:
            seen_dirs.add(sd)
            tracked_dirs.append(sd)
            dirty = True

    events_by_dir: Dict[str, List[Dict[str, Any]]] = {}
    for sd in tracked_dirs:
        if not os.path.isdir(sd):
            # Missing directory never frees an active entry; if no entries reference it we prune below.
            events_by_dir[sd] = []
            continue
        events_by_dir[sd] = _read_ledger_events_readonly(sd)

    # 1. Reconcile each registry entry against its own ledger.
    surviving_entries: Dict[str, Dict[str, Any]] = {}
    for token, entry in entries.items():
        sd = entry["state_dir"]
        new_state = _evaluate_entry_against_events(entry, events_by_dir.get(sd, ()), now=now)
        if new_state is None:
            dirty = True
            continue
        if new_state != entry["state"]:
            entry = dict(entry, state=new_state)
            dirty = True
        surviving_entries[token] = entry

    # Prune nonexistent state_dirs that have no surviving entries.
    active_entry_dirs = {e["state_dir"] for e in surviving_entries.values()}
    kept_dirs = [sd for sd in tracked_dirs if sd in active_entry_dirs or os.path.isdir(sd)]
    if kept_dirs != tracked_dirs:
        dirty = True

    # 2. Count distinct active attempts per (host, pool) across registry entries + all ledgers.
    pair_counts: Dict[Tuple[str, str], int] = {}
    entries_by_dir: Dict[str, List[Dict[str, Any]]] = {}
    for entry in surviving_entries.values():
        key = (entry["host"], entry["pool"])
        pair_counts[key] = pair_counts.get(key, 0) + 1
        entries_by_dir.setdefault(entry["state_dir"], []).append(entry)

    # Add unsettled live/unknown ledger attempts not already represented by a surviving reservation
    # entry or an explicit matching-fence release marker.
    used_release_indices: Set[int] = set()
    unsettled_by_dir: Dict[str, List[Dict[str, Any]]] = {}
    for sd in kept_dirs:
        ev_list = events_by_dir.get(sd, ())
        if not ev_list:
            continue
        dir_entries = entries_by_dir.get(sd, ())
        unsettled = _extract_unsettled_ledger_attempts(sd, ev_list)
        counted_unsettled: List[Dict[str, Any]] = []
        for attempt in unsettled:
            if any(_entry_matches_event(ent, attempt["event"], require_fence=False) for ent in dir_entries):
                continue
            suppressed = False
            for ridx, rel in enumerate(released_markers):
                if rel["state_dir"] == sd and _entry_matches_event(rel, attempt["event"], require_fence=True):
                    used_release_indices.add(ridx)
                    suppressed = True
                    break
            if suppressed:
                continue
            key = (attempt["host"], attempt["pool"])
            pair_counts[key] = pair_counts.get(key, 0) + 1
            counted_unsettled.append(attempt)
        if counted_unsettled:
            unsettled_by_dir[sd] = counted_unsettled

    kept_released = [rel for ridx, rel in enumerate(released_markers) if ridx in used_release_indices]
    if kept_released != released_markers:
        dirty = True

    new_doc: Dict[str, Any] = {
        "version": REGISTRY_VERSION,
        "entries": surviving_entries,
        "state_dirs": kept_dirs,
    }
    if kept_released:
        new_doc["released"] = kept_released
    return new_doc, pair_counts, unsettled_by_dir, dirty


# ---------- Public API ----------


def reserve(
    host: str,
    pool: str,
    attempt_token: str,
    fence: int,
    state_dir: Union[str, Path],
    *,
    cap: Optional[int] = None,
    config_dir: Optional[Union[str, Path]] = None,
    limits_path: Optional[Union[str, Path]] = None,
    now: Optional[float] = None,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    node_id: Optional[str] = None,
    task_id: Optional[str] = None,
    attempt_id: Optional[int] = None,
    dispatch_id: Optional[str] = None,
    heartbeat_at: Optional[float] = None,
    owner_pid: Optional[int] = None,
    reserve_ttl_s: Optional[float] = None,
) -> Tuple[bool, Optional[str]]:
    """Atomically reserve one capacity slot for ``(host, pool)`` under the host-wide flock.

    Returns ``(True, None)`` on success or ``(False, reason)`` when refused or
    unable to verify capacity safely (fail-closed).
    """
    try:
        if (
            not _is_canonical_token(host)
            or not _is_canonical_token(pool)
            or not _is_canonical_token(attempt_token)
            or not _is_strict_int(fence)
            or fence < 1
        ):
            return False, "invalid_reservation_input"
        for opt_val in (node_id, task_id, dispatch_id):
            if opt_val is not None and not _is_canonical_token(opt_val):
                return False, "invalid_reservation_input"
        if attempt_id is not None and (not _is_strict_int(attempt_id) or attempt_id < 1):
            return False, "invalid_reservation_input"
        if owner_pid is not None and (not _is_strict_int(owner_pid) or owner_pid < 1):
            return False, "invalid_reservation_input"
        if reserve_ttl_s is not None and not _is_positive_finite(reserve_ttl_s):
            return False, "invalid_reservation_input"
        ts = _resolve_now(now)
        hb_ts = ts if heartbeat_at is None else _resolve_now(heartbeat_at)
        eff_owner_pid = os.getpid() if owner_pid is None else owner_pid
        eff_ttl_s = DEFAULT_RESERVE_TTL_S if reserve_ttl_s is None else float(reserve_ttl_s)
        timeout = _validate_lock_timeout(lock_timeout_s)
        norm_state_dir = _normalize_state_dir(state_dir)
        cfg_dir = _resolve_validated_config_dir(config_dir, create=True)
        eff_cap = _resolve_pool_cap(host, pool, cap=cap, cfg_dir=cfg_dir, limits_path=limits_path)

        with _host_lock(cfg_dir, timeout):
            doc = _read_registry_locked(cfg_dir)
            reconciled, pair_counts, unsettled_by_dir, dirty = _reconcile_registry(
                doc, extra_state_dirs=(norm_state_dir,), now=ts,
            )
            entries = reconciled["entries"]
            existing = entries.get(attempt_token)

            if existing is not None:
                if fence < existing["fence"]:
                    if dirty:
                        _atomic_write_registry_locked(cfg_dir, reconciled)
                    return False, "stale_fence"
                if existing["host"] != host or existing["pool"] != pool or existing["state_dir"] != norm_state_dir:
                    if dirty:
                        _atomic_write_registry_locked(cfg_dir, reconciled)
                    return False, "attempt_token_conflict"
                if fence != existing["fence"]:
                    # Higher fence must never subtract or overwrite a still-active older fence slot.
                    if dirty:
                        _atomic_write_registry_locked(cfg_dir, reconciled)
                    if pair_counts.get((host, pool), 0) >= eff_cap:
                        return False, "pool_cap_reached"
                    return False, "attempt_token_conflict"
                current_other = pair_counts.get((host, pool), 0) - 1
                if current_other >= eff_cap:
                    if dirty:
                        _atomic_write_registry_locked(cfg_dir, reconciled)
                    return False, "pool_cap_reached"
                updated = dict(existing)
                updated["heartbeat_at"] = hb_ts
                updated["owner_pid"] = eff_owner_pid
                if updated["state"] == "reserved":
                    updated["expires_at"] = ts + eff_ttl_s
                if node_id is not None:
                    updated["node_id"] = node_id
                if task_id is not None:
                    updated["task_id"] = task_id
                if attempt_id is not None:
                    updated["attempt_id"] = attempt_id
                if dispatch_id is not None:
                    updated["dispatch_id"] = dispatch_id
                entries[attempt_token] = updated
                _atomic_write_registry_locked(cfg_dir, reconciled)
                return True, None

            # Check if this attempt already exists as an unreserved live/unknown attempt in its ledger.
            new_entry: Dict[str, Any] = {
                "host": host,
                "pool": pool,
                "attempt_token": attempt_token,
                "fence": fence,
                "state_dir": norm_state_dir,
                "state": "reserved",
                "reserved_at": ts,
                "heartbeat_at": hb_ts,
                "owner_pid": eff_owner_pid,
                "expires_at": ts + eff_ttl_s,
            }
            if node_id is not None:
                new_entry["node_id"] = node_id
            if task_id is not None:
                new_entry["task_id"] = task_id
            if attempt_id is not None:
                new_entry["attempt_id"] = attempt_id
            if dispatch_id is not None:
                new_entry["dispatch_id"] = dispatch_id

            already_counted_in_ledger = False
            for att in unsettled_by_dir.get(norm_state_dir, ()):
                if att["host"] == host and att["pool"] == pool and _entry_matches_event(new_entry, att["event"], require_fence=False):
                    already_counted_in_ledger = True
                    new_entry["state"] = att["state"]
                    break

            current_count = pair_counts.get((host, pool), 0) - (1 if already_counted_in_ledger else 0)
            if current_count >= eff_cap:
                if dirty:
                    _atomic_write_registry_locked(cfg_dir, reconciled)
                return False, "pool_cap_reached"

            entries[attempt_token] = new_entry
            if "released" in reconciled:
                filtered_rel = [
                    r for r in reconciled["released"]
                    if not (r["attempt_token"] == attempt_token and r["fence"] == fence)
                ]
                if filtered_rel:
                    reconciled["released"] = filtered_rel
                else:
                    reconciled.pop("released", None)
            _atomic_write_registry_locked(cfg_dir, reconciled)
            return True, None
    except HostReservationError as exc:
        return False, exc.code


def release(
    attempt_token: str,
    fence: int,
    *,
    config_dir: Optional[Union[str, Path]] = None,
    now: Optional[float] = None,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> Tuple[bool, Optional[str]]:
    """Release an active reservation iff ``fence`` exactly matches the recorded fence.

    Stale or mismatched fences are ignored without modifying the slot.
    """
    try:
        if not _is_canonical_token(attempt_token) or not _is_strict_int(fence) or fence < 1:
            return False, "invalid_reservation_input"
        _resolve_now(now)
        timeout = _validate_lock_timeout(lock_timeout_s)
        cfg_dir = _resolve_validated_config_dir(config_dir, create=False)
        if not cfg_dir.exists():
            return False, "not_found"

        with _host_lock(cfg_dir, timeout):
            doc = _read_registry_locked(cfg_dir)
            entries = doc["entries"]
            existing = entries.get(attempt_token)
            if existing is None:
                return False, "not_found"
            if fence < existing["fence"]:
                return False, "stale_fence"
            if fence != existing["fence"]:
                return False, "fence_mismatch"
            released_entry = entries.pop(attempt_token)
            # If the ledger still holds an unsettled submit/unknown event for this exact fence,
            # record a fence-scoped release marker so reconciliation honors this explicit release.
            rel_sd = released_entry["state_dir"]
            if os.path.isdir(rel_sd):
                try:
                    sd_events = _read_ledger_events_readonly(rel_sd)
                except HostReservationError:
                    sd_events = []
                unsettled = _extract_unsettled_ledger_attempts(rel_sd, sd_events)
                if any(_entry_matches_event(released_entry, att["event"], require_fence=True) for att in unsettled):
                    marker: Dict[str, Any] = {
                        "attempt_token": released_entry["attempt_token"],
                        "fence": released_entry["fence"],
                        "state_dir": rel_sd,
                    }
                    for opt_key in ("node_id", "task_id", "attempt_id", "dispatch_id"):
                        if opt_key in released_entry:
                            marker[opt_key] = released_entry[opt_key]
                    rel_list = list(doc.get("released", []))
                    if marker not in rel_list:
                        rel_list.append(marker)
                    doc["released"] = rel_list
            _atomic_write_registry_locked(cfg_dir, doc)
            return True, None
    except HostReservationError as exc:
        return False, exc.code


def heartbeat(
    attempt_token: str,
    fence: int,
    *,
    config_dir: Optional[Union[str, Path]] = None,
    now: Optional[float] = None,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> Tuple[bool, Optional[str]]:
    """Update heartbeat timestamp for an active reservation with matching fence."""
    try:
        if not _is_canonical_token(attempt_token) or not _is_strict_int(fence) or fence < 1:
            return False, "invalid_reservation_input"
        ts = _resolve_now(now)
        timeout = _validate_lock_timeout(lock_timeout_s)
        cfg_dir = _resolve_validated_config_dir(config_dir, create=False)
        if not cfg_dir.exists():
            return False, "not_found"

        with _host_lock(cfg_dir, timeout):
            doc = _read_registry_locked(cfg_dir)
            existing = doc["entries"].get(attempt_token)
            if existing is None:
                return False, "not_found"
            if fence < existing["fence"]:
                return False, "stale_fence"
            if fence != existing["fence"]:
                return False, "fence_mismatch"
            existing["heartbeat_at"] = ts
            _atomic_write_registry_locked(cfg_dir, doc)
            return True, None
    except HostReservationError as exc:
        return False, exc.code


def counts(
    host: Optional[str] = None,
    *,
    config_dir: Optional[Union[str, Path]] = None,
    now: Optional[float] = None,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> Dict[str, Dict[str, int]]:
    """Read out reconciled active attempt counts as ``{host: {pool: count}}``.

    Fails closed by raising :class:`HostReservationError` on unreadable
    registry, unreadable ledger, invalid arguments, or lock timeout.
    """
    if host is not None and not _is_canonical_token(host):
        raise HostReservationError("host must be a canonical non-empty string", code="invalid_reservation_input")
    ts = _resolve_now(now)
    timeout = _validate_lock_timeout(lock_timeout_s)
    cfg_dir = _resolve_validated_config_dir(config_dir, create=False)
    if not cfg_dir.exists():
        return {}

    with _host_lock(cfg_dir, timeout):
        doc = _read_registry_locked(cfg_dir)
        _reconciled, pair_counts, _unsettled, _dirty = _reconcile_registry(doc, now=ts)

    result: Dict[str, Dict[str, int]] = {}
    for (h, p), cnt in sorted(pair_counts.items()):
        if cnt <= 0:
            continue
        if host is not None and h != host:
            continue
        result.setdefault(h, {})[p] = cnt
    return result


__all__ = [
    "DEFAULT_LOCK_TIMEOUT_S",
    "DEFAULT_RESERVE_TTL_S",
    "HostReservationError",
    "LOCK_FILENAME",
    "REGISTRY_FILENAME",
    "REGISTRY_VERSION",
    "counts",
    "heartbeat",
    "lock_path",
    "registry_path",
    "release",
    "reserve",
]
