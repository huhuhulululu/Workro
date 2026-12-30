"""Host-wide, flock-protected capacity reservations for ledgers sharing a config directory.

An unlaunched reservation has a PID and deadline. A Workro launch additionally
holds a lock that the subprocess can inherit. Submitted and uncertain workers
hold capacity until matching ledger evidence settles them. The registry reads
ledgers without taking their locks, so callers can hold a ledger lock while
acquiring or releasing capacity.
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import fcntl
import io
import json
import math
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, Union

from .ledger import EVENT_TYPES, is_append_fragment
from .notify import needs_resend
from .orca_probe import is_valid_dispatch_id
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
ENTRY_PEERS_FILENAME = "entry-peers.json"
ENTRY_PEERS_LOCK_FILENAME = "entry-peers.lock"
ENTRY_PEERS_VERSION = 1
SETTLED_STATE_DIR_PRUNE_AGE_S = 300.0
DEFAULT_LOCK_TIMEOUT_S = 5.0
DEFAULT_RESERVE_TTL_S = 120.0
_LOCK_POLL_INTERVAL_S = 0.01
_MAX_LEDGER_SUMMARY_CACHE = 2048
_MAX_LEDGER_EVENTS_CACHE = 256

_VALID_ENTRY_STATES = frozenset({"reserved", "live", "unknown"})
_CONFIRMED_RELEASES = tuple(CONFIRMED_WORKER_RELEASE_STATUSES)
_PLACEMENT_CAP_KEY = "max_inflight_dispatches_by_placement"
_LOCAL_LANE_NAMES = frozenset({"local_orca_worker", "local_audit", "local_non_repo"})
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_LAUNCH_ID_RE = re.compile(r"[0-9a-f]{32}")
_ENTRY_ENGINE_RE = re.compile(r"engine(?:-w[1-9][0-9]*)?")
_TERMINAL_HANDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SSH_HOST_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SENSITIVE_ENV_KEY_RE = re.compile(r"(?i)(?:TOKEN|SECRET|PASSWORD|PASSWD|PRIVATE_KEY|API_KEY|ACCESS_KEY|AUTH|CREDENTIAL|COOKIE)")
DEFAULT_TERMINAL_CLOSE_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class _LedgerSummary:
    sig: Optional[Tuple[int, int, int, int, int]]
    event_count: int
    unsettled_host_seats: Tuple[Tuple[str, Dict[str, Any]], ...]
    unsettled_reconcile: Tuple[Dict[str, Any], ...]
    has_write_ahead_claim: bool = False
    max_active_claim_lease_until: float = 0.0
    ledger_prs: Tuple[int, ...] = ()
    has_operator_override: bool = False


_EMPTY_LEDGER_SUMMARY = _LedgerSummary(
    sig=None,
    event_count=0,
    unsettled_host_seats=(),
    unsettled_reconcile=(),
)
_LEDGER_CACHE_LOCK = threading.Lock()
_LEDGER_SUMMARY_CACHE: "OrderedDict[Tuple[str, bool], _LedgerSummary]" = OrderedDict()
_LEDGER_EVENTS_CACHE: "OrderedDict[Tuple[str, bool], Tuple[Tuple[int, int, int, int, int], Tuple[Dict[str, Any], ...]]]" = OrderedDict()

_RegistryLedgers = Dict[str, Union[List[Dict[str, Any]], _LedgerSummary]]


@dataclass
class _WorkerAnswers:
    entries: Mapping[str, Mapping[str, Any]]  # all reservations from the first read
    exited: Dict[str, Optional[bool]]  # queried workers only, None for an unreadable observation


class HostReservationError(ValueError):
    """Fail-closed error raised when host reservation state is ambiguous or unavailable."""

    def __init__(self, message: str, *, code: str = "host_reservation_error") -> None:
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
    except OverflowError:
        return True
    except OSError as exc:
        return exc.errno == errno.ESRCH


def _is_pgid_dead(pgid: Any) -> bool:
    """Return True iff local process group is provably absent (ESRCH); fail closed on EPERM/other errors."""
    if not _is_strict_int(pgid) or pgid < 1:
        return False
    try:
        os.killpg(pgid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OverflowError:
        return True
    except OSError as exc:
        return exc.errno == errno.ESRCH


def is_valid_terminal_handle(val: Any) -> bool:
    return (
        _is_canonical_token(val)
        and ".." not in val
        and not any(ch.isspace() for ch in val)
        and _TERMINAL_HANDLE_RE.fullmatch(val) is not None
    )


def _parse_deadline_utc(val: Any) -> Optional[float]:
    """Parse an ISO-8601 UTC timestamp string into a finite non-negative epoch float."""
    if not _is_canonical_token(val):
        return None
    raw = val[:-1] + "+00:00" if val.endswith("Z") else val
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    ts = dt.astimezone(timezone.utc).timestamp()
    return ts if _is_finite_nonneg(ts) else None


def _normalize_deadline_utc(val: Any) -> Optional[str]:
    ts = _parse_deadline_utc(val)
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _scrubbed_orca_env() -> Dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if not _SENSITIVE_ENV_KEY_RE.search(k)
        and not k.startswith(("AWS_", "GH_", "GITHUB_", "OPENAI_", "ANTHROPIC_", "XAI_", "GEMINI_", "CURSOR_API"))
    }
    if env.get("HOME"):
        env["PATH"] = os.pathsep.join((env.get("PATH", os.defpath), os.path.join(env["HOME"], ".local", "bin")))
    return env


def _close_reservation_terminal(
    host: str,
    terminal_handle: str,
    *,
    runner: Optional[Callable[..., Any]] = None,
    terminal_closer: Optional[Callable[[str, str], bool]] = None,
    timeout_s: float = DEFAULT_TERMINAL_CLOSE_TIMEOUT_S,
    worker_exited: bool = False,
) -> bool:
    """Close an Orca terminal before releasing its reservation fence; fail closed on any error."""
    if not is_valid_terminal_handle(terminal_handle) or not _is_canonical_token(host):
        return False
    if terminal_closer is not None:
        try:
            return bool(terminal_closer(host, terminal_handle))
        except Exception:
            return False
    base_argv = ["orca", "terminal", "close", "--terminal", terminal_handle, "--tab", "--json"]
    if host == "local":
        argv = [*base_argv, "--environment", "local"]
    else:
        if _SSH_HOST_ALIAS_RE.fullmatch(host) is None:
            return False
        remote_cmd = 'PATH="$PATH:$HOME/.local/bin" ' + shlex.join(base_argv)
        argv = ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", host, remote_cmd]
    env = _scrubbed_orca_env()
    if host == "local" and worker_exited:
        rc, doc = _run_orca_reply(argv, runner=runner, env=env, timeout_s=timeout_s, allowed_rcs=(0, 1))
        if _is_stale_terminal_reply(doc):
            # The caller confirmed via worker-show that this exact dispatch/terminal exited; Orca now reports
            # the handle no longer exists, so there is no terminal left to close.
            return True
        if rc != 0:
            return False
    else:
        doc = _run_orca_doc(argv, runner=runner, env=env, timeout_s=timeout_s)
    result = doc.get("result") if isinstance(doc, dict) and doc.get("ok") is True else None
    close = result.get("close") if isinstance(result, dict) else None
    return isinstance(close, dict) and close.get("handle") == terminal_handle and (
        close.get("ptyKilled") is True
        or (worker_exited and close.get("closeMode") == "tab" and close.get("ptyKilled") is False
            and close.get("ptyStopVerdict") is None)
    )


def _is_stale_terminal_reply(doc: Any) -> bool:
    if not isinstance(doc, dict) or doc.get("ok") is not False:
        return False
    error = doc.get("error")
    return isinstance(error, dict) and error.get("code") == "terminal_handle_stale"


def _run_orca_json(argv, *, runner, env, timeout_s):
    doc = _run_orca_doc(argv, runner=runner, env=env, timeout_s=timeout_s)
    return doc.get("result") if isinstance(doc, dict) and doc.get("ok") is True else None


def _run_orca_doc(argv, *, runner, env, timeout_s):
    """Run an Orca command; return its parsed JSON document only when rc is 0, else None."""
    _, doc = _run_orca_reply(argv, runner=runner, env=env, timeout_s=timeout_s)
    return doc


def _run_orca_reply(argv, *, runner, env, timeout_s, allowed_rcs=(0,)):
    """Run an Orca command; return (rc, parsed JSON) only when rc is in allowed_rcs."""
    try:
        if runner is not None:
            raw = runner(argv, cwd=None, env=env, timeout=timeout_s)
            if isinstance(raw, tuple) and len(raw) in (2, 3):
                rc, stdout = raw[:2]
            else:
                rc, stdout = getattr(raw, "returncode", None), getattr(raw, "stdout", "")
        else:
            proc = subprocess.run(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, timeout=timeout_s, check=False,
            )
            rc, stdout = proc.returncode, proc.stdout.decode("utf-8")
        if not _is_strict_int(rc) or rc not in allowed_rcs or not isinstance(stdout, str):
            return None, None
        return rc, json.loads(stdout, object_pairs_hook=unique_object, parse_constant=_reject_json_constant)
    except Exception:
        return None, None


def _uses_local_worker_liveness(entry: Mapping[str, Any]) -> bool:
    return (
        entry["host"] == "local" and entry.get("launch_id") is not None and entry.get("owner_pid") is None
        and is_valid_dispatch_id(entry.get("dispatch_id")) and entry.get("terminal_handle") is not None
    )


def _local_worker_exited(entry: Mapping[str, Any], *, runner: Optional[Callable[..., Any]]) -> Optional[bool]:
    dispatch_id = entry["dispatch_id"]
    result = _run_orca_json(
        ["orca", "orchestration", "worker-show", "--dispatch", dispatch_id, "--environment", "local", "--json"],
        runner=runner, env=_scrubbed_orca_env(), timeout_s=5.0,
    )
    if (not isinstance(result, dict) or result.get("dispatchId") != dispatch_id
            or result.get("terminal") != entry["terminal_handle"]):
        return None
    liveness = result.get("liveness")
    if liveness == "exited":
        return True
    if liveness in ("live", "alive", "running"):
        return False
    return None


def _entry_is_expired_or_dead(
    entry: Mapping[str, Any], *, now: float, state: str, worker_exited: bool,
) -> bool:
    deadline_ts = _parse_deadline_utc(entry.get("deadline_utc")) if entry.get("deadline_utc") is not None else None
    past_deadline = (
        (deadline_ts is not None and now >= deadline_ts)
        or (state == "reserved" and now >= entry.get("expires_at", float("inf")))
    )
    if _uses_local_worker_liveness(entry):
        return past_deadline or worker_exited
    proc_dead = _is_pgid_dead(entry.get("pgid")) or _is_pid_dead(entry.get("owner_pid"))
    return past_deadline or proc_dead


def _release_marker_for_entry(entry: Mapping[str, Any]) -> Dict[str, Any]:
    marker: Dict[str, Any] = {
        "attempt_token": entry["attempt_token"],
        "fence": entry["fence"],
        "state_dir": entry["state_dir"],
    }
    for opt_key in ("node_id", "task_id", "attempt_id", "dispatch_id"):
        if opt_key in entry:
            marker[opt_key] = entry[opt_key]
    return marker


def _is_non_submitted_unknown_marker(ev: Mapping[str, Any]) -> bool:
    """True for routing-only unknown_submitted markers where no worker was ever submitted."""
    return (
        ev.get("type") == "unknown_submitted"
        and ev.get("reason") == "needs_human: no_eligible_review_lane"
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


@contextmanager
def _host_lock(cfg_dir: Path, lock_timeout_s: float) -> Iterator[None]:
    """Take the registry flock on an independent open file description."""
    deadline = time.monotonic() + lock_timeout_s
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(cfg_dir / LOCK_FILENAME, flags, 0o600)
    except OSError as exc:
        raise HostReservationError("cannot open reservation lock", code="reservation_lock_invalid") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise HostReservationError("invalid reservation lock", code="reservation_lock_invalid")
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, InterruptedError):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise HostReservationError("timed out acquiring reservation lock", code="reservation_lock_timeout")
                time.sleep(min(_LOCK_POLL_INTERVAL_S, remaining))
            except OSError as exc:
                raise HostReservationError("cannot acquire reservation lock", code="reservation_lock_invalid") from exc
        yield
    finally:
        os.close(fd)


def _launch_path(cfg_dir: Path, launch_id: str) -> Path:
    return cfg_dir / f".host-reservation-{launch_id}.lock"


def _launch_lock_held(cfg_dir: Path, launch_id: Optional[str]) -> bool:
    if launch_id is None:
        return False
    path = _launch_path(cfg_dir, launch_id)
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise HostReservationError("invalid launch lock", code="reservation_lock_invalid")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        path.unlink(missing_ok=True)
        return False
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise HostReservationError("cannot check launch lock", code="reservation_lock_invalid") from exc
    finally:
        if fd is not None:
            os.close(fd)


@contextmanager
def launch_guard(config_dir: Union[str, Path]) -> Iterator[Tuple[str, int]]:
    """Hold an exclusive lock until the dispatcher and inheriting subprocesses exit."""
    cfg_dir = _resolve_validated_config_dir(config_dir, create=True)
    launch_id = os.urandom(16).hex()
    path = _launch_path(cfg_dir, launch_id)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    except OSError as exc:
        raise HostReservationError("cannot create launch lock", code="reservation_lock_invalid") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise HostReservationError("cannot acquire launch lock", code="reservation_lock_invalid") from exc
        yield launch_id, fd
    finally:
        os.close(fd)
        try:
            _launch_lock_held(cfg_dir, launch_id)
        except HostReservationError:
            # A later registry read can retry cleanup under the host lock.
            pass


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
    if "ledger_start" in raw:
        start = raw["ledger_start"]
        if not _is_strict_int(start) or start < 0:
            raise HostReservationError("invalid ledger position", code="registry_unreadable")
        entry["ledger_start"] = start
    if "launch_id" in raw:
        launch_id = raw["launch_id"]
        if not isinstance(launch_id, str) or not _LAUNCH_ID_RE.fullmatch(launch_id):
            raise HostReservationError("invalid launch identity", code="registry_unreadable")
        entry["launch_id"] = launch_id
    if "terminal_handle" in raw and raw["terminal_handle"] is not None:
        th = raw["terminal_handle"]
        if not is_valid_terminal_handle(th):
            raise HostReservationError("invalid terminal_handle in reservation entry", code="registry_unreadable")
        entry["terminal_handle"] = th
    if "deadline_utc" in raw and raw["deadline_utc"] is not None:
        norm_dl = _normalize_deadline_utc(raw["deadline_utc"])
        if norm_dl is None:
            raise HostReservationError("invalid deadline_utc in reservation entry", code="registry_unreadable")
        entry["deadline_utc"] = norm_dl
    if "pgid" in raw and raw["pgid"] is not None:
        pgid = raw["pgid"]
        if not _is_strict_int(pgid) or pgid < 1:
            raise HostReservationError("invalid pgid in reservation entry", code="registry_unreadable")
        entry["pgid"] = pgid
    return entry


def _read_registry_locked(cfg_dir: Union[Path, int]) -> Dict[str, Any]:
    dir_fd = cfg_dir if isinstance(cfg_dir, int) else None
    rpath = REGISTRY_FILENAME if dir_fd is not None else cfg_dir / REGISTRY_FILENAME
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(rpath, flags, dir_fd=dir_fd)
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


def entry_peers_path(config_dir: Optional[Union[str, Path]] = None) -> Path:
    """Return the path of the dedicated entry-peers registry file."""
    return resolve_config_dir(config_dir) / ENTRY_PEERS_FILENAME


def entry_peers_lock_path(config_dir: Optional[Union[str, Path]] = None) -> Path:
    """Return the path of the entry-peers flock lock file."""
    return resolve_config_dir(config_dir) / ENTRY_PEERS_LOCK_FILENAME


@contextmanager
def _entry_peers_lock(cfg_dir: Path, lock_timeout_s: float) -> Iterator[None]:
    """Take the entry-peers flock on an independent open file description.

    Lock ordering: callers that hold ``_host_lock`` may acquire ``_entry_peers_lock``
    inside it; callers holding ``_entry_peers_lock`` must never acquire ``_host_lock``.
    """
    deadline = time.monotonic() + lock_timeout_s
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(cfg_dir / ENTRY_PEERS_LOCK_FILENAME, flags, 0o600)
    except OSError as exc:
        raise HostReservationError("cannot open entry-peers lock", code="reservation_lock_invalid") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise HostReservationError("invalid entry-peers lock", code="reservation_lock_invalid")
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, InterruptedError):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise HostReservationError("timed out acquiring entry-peers lock", code="reservation_lock_timeout")
                time.sleep(min(_LOCK_POLL_INTERVAL_S, remaining))
            except OSError as exc:
                raise HostReservationError("cannot acquire entry-peers lock", code="reservation_lock_invalid") from exc
        yield
    finally:
        os.close(fd)


def _read_entry_peers_locked(cfg_dir: Path) -> List[str]:
    ppath = cfg_dir / ENTRY_PEERS_FILENAME
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(ppath, flags)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise HostReservationError(f"cannot read entry-peers registry: {exc}", code="registry_unreadable") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise HostReservationError("entry-peers registry must be a regular file", code="registry_unreadable")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            raw_text = fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise HostReservationError(f"failed reading entry-peers registry: {exc}", code="registry_unreadable") from exc
    finally:
        if fd >= 0:
            os.close(fd)

    if not raw_text.strip():
        raise HostReservationError("entry-peers registry is empty", code="registry_unreadable")
    try:
        doc = json.loads(raw_text, object_pairs_hook=unique_object, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise HostReservationError(f"corrupt entry-peers registry JSON: {exc}", code="registry_unreadable") from exc
    if not isinstance(doc, dict):
        raise HostReservationError("entry-peers registry root must be an object", code="registry_unreadable")
    if set(doc.keys()) - {"version", "state_dirs"}:
        raise HostReservationError("unexpected keys in entry-peers registry", code="registry_unreadable")
    if not _is_strict_int(doc.get("version")) or doc["version"] != ENTRY_PEERS_VERSION:
        raise HostReservationError("unsupported entry-peers registry version", code="registry_unreadable")
    raw_dirs = doc.get("state_dirs", [])
    if not isinstance(raw_dirs, list):
        raise HostReservationError("entry-peers registry state_dirs must be a list", code="registry_unreadable")
    out: List[str] = []
    seen: Set[str] = set()
    for item in raw_dirs:
        if not isinstance(item, str) or not item or not os.path.isabs(item) or _CONTROL_CHAR_RE.search(item) is not None:
            raise HostReservationError("invalid state_dir in entry-peers registry", code="registry_unreadable")
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _atomic_write_entry_peers_locked(cfg_dir: Path, state_dirs: Sequence[str]) -> None:
    ppath = cfg_dir / ENTRY_PEERS_FILENAME
    if os.path.lexists(ppath) and os.path.islink(ppath):
        raise HostReservationError("entry-peers registry must not be a symlink", code="registry_unreadable")
    doc = {"version": ENTRY_PEERS_VERSION, "state_dirs": list(dict.fromkeys(state_dirs))}
    payload = (
        json.dumps(doc, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    tmp_path = os.path.join(os.fspath(cfg_dir), f".{ENTRY_PEERS_FILENAME}.tmp.{os.getpid()}.{time.time_ns()}")
    fd = -1
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, ppath)
    except OSError as exc:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise HostReservationError(f"failed persisting entry-peers registry: {exc}", code="registry_write_failed") from exc
    dir_fd = -1
    try:
        dir_fd = os.open(cfg_dir, os.O_RDONLY)
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        if dir_fd >= 0:
            os.close(dir_fd)


def _preserve_entry_peers(cfg_dir: Path, state_dirs: Sequence[str], *, lock_timeout_s: float) -> None:
    """Persist peer state_dirs into entry-peers.json under its flock before pruning hot registry."""
    if not state_dirs:
        return
    with _entry_peers_lock(cfg_dir, lock_timeout_s):
        existing = _read_entry_peers_locked(cfg_dir)
        seen = set(existing)
        merged = list(existing)
        changed = False
        for sd in state_dirs:
            if sd not in seen:
                seen.add(sd)
                merged.append(sd)
                changed = True
        if changed:
            _atomic_write_entry_peers_locked(cfg_dir, merged)


def read_entry_peers(
    config_dir: Optional[Union[str, Path]] = None,
    *,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> List[str]:
    """Read preserved entry peer engine directories from entry-peers.json."""
    timeout = _validate_lock_timeout(lock_timeout_s)
    cfg_dir = _resolve_validated_config_dir(config_dir, create=False)
    if not cfg_dir.exists():
        return []
    if not os.path.lexists(cfg_dir / ENTRY_PEERS_FILENAME):
        return []
    with _entry_peers_lock(cfg_dir, timeout):
        return _read_entry_peers_locked(cfg_dir)


def peer_state_dirs(
    config_dir: Optional[Union[str, Path]] = None,
    *,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> List[str]:
    """Return deduplicated union of hot host-reservations.json and preserved entry-peers.json state_dirs."""
    timeout = _validate_lock_timeout(lock_timeout_s)
    cfg_dir = _resolve_validated_config_dir(config_dir, create=False)
    if not cfg_dir.exists():
        return []
    if not os.path.lexists(cfg_dir / REGISTRY_FILENAME) and not os.path.lexists(cfg_dir / ENTRY_PEERS_FILENAME):
        return []
    with _host_lock(cfg_dir, timeout):
        hot_dirs = list(_read_registry_locked(cfg_dir)["state_dirs"])
        if os.path.lexists(cfg_dir / ENTRY_PEERS_FILENAME):
            with _entry_peers_lock(cfg_dir, timeout):
                preserved = _read_entry_peers_locked(cfg_dir)
        else:
            preserved = []
    return list(dict.fromkeys((*hot_dirs, *preserved)))


def record_entry_peers(
    state_dirs: Sequence[Union[str, Path]],
    *,
    config_dir: Optional[Union[str, Path]] = None,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> None:
    """Add normalized state_dirs to entry-peers.json."""
    timeout = _validate_lock_timeout(lock_timeout_s)
    norm_dirs = [_normalize_state_dir(sd) for sd in state_dirs]
    if not norm_dirs:
        return
    cfg_dir = _resolve_validated_config_dir(config_dir, create=True)
    _preserve_entry_peers(cfg_dir, norm_dirs, lock_timeout_s=timeout)


def prune_entry_peers(
    state_dirs: Sequence[Union[str, Path]],
    *,
    config_dir: Optional[Union[str, Path]] = None,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> List[str]:
    """Remove confirmed-settled peer engine dirs from entry-peers.json. Returns removed paths."""
    timeout = _validate_lock_timeout(lock_timeout_s)
    if not state_dirs:
        return []
    cfg_dir = _resolve_validated_config_dir(config_dir, create=False)
    if not cfg_dir.exists() or not os.path.lexists(cfg_dir / ENTRY_PEERS_FILENAME):
        return []
    targets: Set[str] = set()
    for sd in state_dirs:
        raw = os.fspath(sd)
        targets.add(raw)
        try:
            targets.add(os.path.realpath(os.path.abspath(os.path.expanduser(raw))))
        except OSError:
            pass
    with _entry_peers_lock(cfg_dir, timeout):
        existing = _read_entry_peers_locked(cfg_dir)
        kept: List[str] = []
        removed: List[str] = []
        for item in existing:
            if item in targets:
                removed.append(item)
            else:
                kept.append(item)
        if removed:
            _atomic_write_entry_peers_locked(cfg_dir, kept)
        return removed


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
        if pool in plane_caps and type(plane_caps[pool]) is int:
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


def _stat_sig(st: os.stat_result) -> Tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def _ledger_lstat(ledger_file: str) -> Optional[os.stat_result]:
    try:
        st = os.lstat(ledger_file)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise HostReservationError(f"cannot read ledger {ledger_file}: {exc}", code="ledger_unreadable") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise HostReservationError(f"ledger must be a regular file: {ledger_file}", code="ledger_unreadable")
    return st


def _read_ledger_events_with_meta(
    state_dir: str, *, ignore_fragment: bool = False,
) -> Tuple[List[Dict[str, Any]], Optional[os.stat_result], bool]:
    """Read state_dir/ledger.jsonl strictly read-only without acquiring ledger flock.

    Returns ``(events, stable_stat_or_None, had_fragment)``. ``stable_stat`` is populated only when
    the file's size and mtime did not change during the read and no torn fragment was trimmed.
    """
    ledger_file = os.path.join(state_dir, "ledger.jsonl")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(ledger_file, flags)
    except FileNotFoundError:
        return [], None, False
    except OSError as exc:
        raise HostReservationError(f"cannot read ledger {ledger_file}: {exc}", code="ledger_unreadable") from exc

    had_fragment = False
    stable_st: Optional[os.stat_result] = None
    try:
        st_before = os.fstat(fd)
        if not stat.S_ISREG(st_before.st_mode):
            raise HostReservationError(f"ledger must be a regular file: {ledger_file}", code="ledger_unreadable")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read()
            st_after = os.fstat(fh.fileno())
        raw_len = len(data)
        tail = data.rpartition(b"\n")[2]
        if ignore_fragment and tail and is_append_fragment(tail):
            had_fragment = True
            data = data[:-len(tail)]
        lines = io.StringIO(data.decode("utf-8"), newline=None).readlines()
        if (
            not had_fragment
            and _stat_sig(st_before) == _stat_sig(st_after)
            and st_after.st_size == raw_len
        ):
            stable_st = st_after
    except (OSError, UnicodeDecodeError) as exc:
        raise HostReservationError(f"failed reading ledger {ledger_file}: {exc}", code="ledger_unreadable") from exc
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
            raise HostReservationError(f"corrupt JSONL at line {lineno} of {ledger_file}: {exc}", code="ledger_unreadable") from exc
        if not isinstance(obj, dict):
            raise HostReservationError(f"non-dict ledger line at {lineno} of {ledger_file}", code="ledger_unreadable")
        ev_type = obj.get("type")
        if not isinstance(ev_type, str) or ev_type not in EVENT_TYPES:
            raise HostReservationError(f"unknown ledger event type at line {lineno} of {ledger_file}", code="ledger_unreadable")
        events.append(obj)
    return events, stable_st, had_fragment


def _read_ledger_events_readonly(state_dir: str, *, ignore_fragment: bool = False) -> List[Dict[str, Any]]:
    """Read state_dir/ledger.jsonl strictly read-only without acquiring ledger flock.

    ``ignore_fragment`` drops a last line that an unfinished append left without its newline.
    Uses a stat-validated in-process cache keyed by ``(path, dev, ino, mtime_ns, ctime_ns, size)``.
    """
    ledger_file = os.path.join(state_dir, "ledger.jsonl")
    st = _ledger_lstat(ledger_file)
    if st is None:
        return []
    sig = _stat_sig(st)
    cache_key = (ledger_file, bool(ignore_fragment))
    with _LEDGER_CACHE_LOCK:
        cached = _LEDGER_EVENTS_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            _LEDGER_EVENTS_CACHE.move_to_end(cache_key)
            return [dict(ev) for ev in cached[1]]

    events, stable_st, had_fragment = _read_ledger_events_with_meta(state_dir, ignore_fragment=ignore_fragment)
    if stable_st is not None and not had_fragment:
        frozen = tuple(dict(ev) for ev in events)
        with _LEDGER_CACHE_LOCK:
            _LEDGER_EVENTS_CACHE[cache_key] = (_stat_sig(stable_st), frozen)
            _LEDGER_EVENTS_CACHE.move_to_end(cache_key)
            while len(_LEDGER_EVENTS_CACHE) > _MAX_LEDGER_EVENTS_CACHE:
                _LEDGER_EVENTS_CACHE.popitem(last=False)
    return events


_DEFAULT_READ_LEDGER_EVENTS_READONLY = _read_ledger_events_readonly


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


def _entry_matches_event(
    entry: Mapping[str, Any], ev: Mapping[str, Any], *, require_fence: bool, observation: bool = True,
) -> bool:
    entry_fence = entry["fence"]
    ev_fence = ev.get("fence")
    if require_fence:
        if not _is_strict_int(ev_fence) or ev_fence != entry_fence:
            return False
    elif (ev_fence is not None or entry_fence != 1) and (not _is_strict_int(ev_fence) or ev_fence != entry_fence):
        return False

    e_did = entry.get("dispatch_id")
    e_node = entry.get("node_id")
    e_task = entry.get("task_id")
    e_att = entry.get("attempt_id")

    if e_did is not None or e_node is not None:
        if e_did is not None and ev.get("sample_ref") != e_did and (not observation or ev.get("sample_ref") is not None):
            return False
        if e_node is not None and ev.get("node") != e_node:
            return False
        if e_att is not None and ev.get("attempt") != e_att and (not observation or ev.get("attempt") is not None):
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


def _same_attempt(first: Mapping[str, Any], second: Mapping[str, Any], *, observation: bool = False) -> bool:
    """Match ledger identity. Old observations may omit fields supplied by the submit."""
    if not _is_canonical_token(first.get("node")) or first.get("node") != second.get("node"):
        return False
    fields = ("attempt", "fence", "sample_ref")
    for name in fields:
        expected, actual = first.get(name), second.get(name)
        if expected != actual and expected is not None and (actual is not None or not observation):
            return False
    task, other_task = _event_task_id(first), _event_task_id(second)
    return task is None or other_task is None or task == other_task


@dataclass
class CompletedCleanup:
    submit_index: int
    receipt: Mapping[str, Any]
    released: bool = False


def completed_worker_cleanups(events: Sequence[Mapping[str, Any]]) -> Dict[int, CompletedCleanup]:
    """Index failed cleanups by their unknown row, keeping the original completed receipt.

    A verified stop after this sequence settles only the cleanup. Ordinary unknown attempts
    still require their own terminal receipt and attempt release.
    """
    if not any(ev.get("type") == "worker_release" and ev.get("status") == "release_failed" for ev in events):
        return {}
    cleanups = {}
    submits = {}
    completed = {}
    failed = set()
    pending = {}
    for index, ev in enumerate(events):
        kind, status = ev.get("type"), ev.get("status")
        if kind not in ("submit", "receipt", "worker_release", "unknown_submitted"):
            continue
        node, graph, dispatch_id = ev.get("node"), ev.get("graph"), ev.get("sample_ref")
        attempt, fence = ev.get("attempt"), ev.get("fence")
        if not (_is_canonical_token(node) and _is_canonical_token(graph) and is_valid_dispatch_id(dispatch_id)
                and _is_strict_int(attempt) and attempt > 0 and _is_strict_int(fence) and fence > 0):
            continue
        key = (node, graph, attempt, fence, dispatch_id)
        if kind == "submit" and status == "submitted" and ev.get("state") in (None, "submitted"):
            submits[key] = index
            completed.pop(key, None)
            failed.discard(key)
            pending.pop(key, None)
        elif kind == "receipt" and key in submits:
            if classify_bound_receipt(ev, events[submits[key]]) == "done":
                completed[key] = ev
                failed.discard(key)
        elif kind == "worker_release" and status == "release_failed" and key in completed:
            failed.add(key)
        elif kind == "unknown_submitted" and key in failed:
            cleanup = CompletedCleanup(submits[key], completed[key])
            cleanups[index] = pending[key] = cleanup
            failed.remove(key)
        elif kind == "worker_release" and status == "stopped_and_released" and key in pending:
            if ev.get("command") == "proof:orca_worker_show":
                pending.pop(key).released = True
    return cleanups


def is_settled_cleanup(cleanups: Mapping[int, CompletedCleanup], index: int) -> bool:
    """Check an absolute ledger offset against the cleanup index for the same snapshot."""
    cleanup = cleanups.get(index)
    return cleanup is not None and cleanup.released


def replay_activity(
    events: Sequence[Mapping[str, Any]], *, start: int = 0,
) -> Iterator[Tuple[int, Mapping[str, Any]]]:
    """Omit verified cleanup markers using full-ledger offsets, even when replaying a suffix."""
    cleanups = completed_worker_cleanups(events)
    rows = events[start:] if start else events
    for index, ev in enumerate(rows, start=start):
        if not is_settled_cleanup(cleanups, index):
            yield index, ev


def unknown_submitted_nodes(events: Sequence[Mapping[str, Any]]) -> Set[str]:
    """Nodes with an unknown submission in any attempt of this ledger snapshot."""
    return {
        ev["node"] for _, ev in replay_activity(events)
        if ev.get("type") == "unknown_submitted" and isinstance(ev.get("node"), str)
    }


def _activity_state(ev: Mapping[str, Any]) -> Optional[str]:
    kind = ev.get("type")
    if kind == "submit" and ev.get("status") in (None, "submitted") and ev.get("state") in (None, "submitted"):
        return "live"
    if (kind in ("unknown_submitted", "dispatch_unknown") or _is_unknown_receipt(ev)) and not _is_non_submitted_unknown_marker(ev):
        return "unknown"
    return None


def _record_activity(activity: Dict[str, Any], ev: Mapping[str, Any], state: str) -> None:
    current = activity["event"]
    identity = {
        key: ev[key] for key in ("graph", "feature", "attempt", "fence", "sample_ref")
        if current.get(key) is None and ev.get(key) is not None
    }
    activity["event"] = {**current, **identity}
    if state == "unknown":
        activity.update(state=state, failed=False, worker_released=False)


def _settles(activity: Dict[str, Any], ev: Mapping[str, Any], *, host_seat: bool = False) -> bool:
    kind, status = ev.get("type"), ev.get("status")
    if kind == "worker_release" and status in _CONFIRMED_RELEASES:
        if status == "operator_override" or (host_seat and status == "stopped_and_released"):
            return True
        activity["worker_released"] = True
    elif kind == "receipt":
        basis = activity["event"]
        if host_seat and ev.get("state") != "writer_unconfirmed" and is_needs_human_receipt(ev):
            return True
        if _is_explicit_terminal_receipt(ev, basis if basis.get("node") is not None else None):
            return True
        if status == "failed" or is_needs_human_receipt(ev):
            activity["failed"] = True
    return activity.get("failed", False) and activity.get("worker_released", False)


def _replay_entry_state(entry: Mapping[str, Any], events: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """Replay events for this reservation generation; return its state, or None once the ledger settled it."""
    state = entry["state"]
    activity: Dict[str, Any] = {"event": {"sample_ref": entry.get("dispatch_id")}}
    for ev in events[entry.get("ledger_start", 0):]:
        if _is_non_submitted_unknown_marker(ev):
            continue
        observation = _activity_state(ev)
        if not _entry_matches_event(entry, ev, require_fence=False, observation=observation is not None):
            continue
        known = activity["event"]
        if observation is not None:
            if (known.get("sample_ref") is not None and ev.get("sample_ref") is not None
                    and known["sample_ref"] != ev["sample_ref"]):
                continue
            if state == "reserved" or observation == "unknown":
                state = observation
            if known.get("node") is None:
                activity["event"] = {**ev, "sample_ref": known.get("sample_ref") or ev.get("sample_ref")}
            else:
                _record_activity(activity, ev, observation)
            continue
        if ev.get("type") not in ("receipt", "worker_release") or _is_pre_submit_terminal(ev):
            continue
        if ev.get("fence") is None and not (known.get("node") and known.get("fence") is None and entry["fence"] == 1):
            continue
        if known.get("sample_ref") is not None and ev.get("sample_ref") != known["sample_ref"]:
            continue
        if _settles(activity, ev):
            return None
    return state


def _evaluate_entry_against_events(
    entry: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    *,
    now: float,
    cfg_dir: Path,
    answers: _WorkerAnswers,
    runner: Optional[Callable[..., Any]] = None,
    terminal_closer: Optional[Callable[[str, str], bool]] = None,
    reap_report: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Replay events for this reservation generation; return (surviving_entry_or_None, needs_release_marker)."""
    token = entry["attempt_token"]
    if answers.entries.get(token) != entry or _launch_lock_held(cfg_dir, entry.get("launch_id")):
        return dict(entry), False

    state = _replay_entry_state(entry, events)
    if state is None:
        return None, False
    observation = answers.exited.get(token)
    if observation is None and _uses_local_worker_liveness(entry):
        return dict(entry, state=state), False
    worker_exited = observation is True

    terminal_handle = entry.get("terminal_handle")
    if terminal_handle is not None and _entry_is_expired_or_dead(entry, now=now, state=state, worker_exited=worker_exited):
        closed = _close_reservation_terminal(
            entry["host"], terminal_handle, runner=runner, terminal_closer=terminal_closer, worker_exited=worker_exited,
        )
        info = {"attempt_token": entry["attempt_token"], "fence": entry["fence"], "host": entry["host"], "terminal_handle": terminal_handle}
        if not closed:
            if reap_report is not None:
                reap_report["close_failed"].append(info)
            return dict(entry, state=state), False
        if reap_report is not None:
            reap_report["closed"].append(info)
        return None, state in ("live", "unknown")

    if _uses_local_worker_liveness(entry):
        return dict(entry, state=state), False

    if state == "reserved" and (
        entry.get("launch_id") is not None or _is_pid_dead(entry.get("owner_pid")) or _is_pgid_dead(entry.get("pgid"))
        or now >= entry.get("expires_at", float("inf"))
        or (entry.get("deadline_utc") is not None and now >= (_parse_deadline_utc(entry["deadline_utc"]) or float("inf")))
    ):
        return None, False
    return dict(entry, state=state), False


def _extract_unsettled_ledger_attempts(
    events: Sequence[Mapping[str, Any]], *, host_seats: bool = False,
) -> List[Dict[str, Any]]:
    """Project submit and unknown observations into active attempts, in ledger order."""
    routes: Dict[Tuple[str, Optional[int]], str] = {}
    latest_routes: Dict[str, Tuple[Optional[int], str]] = {}
    active_by_id: Dict[int, Dict[str, Any]] = {}
    by_node: Dict[str, Dict[Optional[int], Dict[Optional[int], List[int]]]] = {}

    def _int_bucket_key(raw: Any) -> Optional[int]:
        return raw if _is_strict_int(raw) else None

    def _index_add(node_name: str, att_key: Optional[int], fence_key: Optional[int], iid: int) -> None:
        by_node.setdefault(node_name, {}).setdefault(att_key, {}).setdefault(fence_key, []).append(iid)

    def _index_remove(node_name: str, att_key: Optional[int], fence_key: Optional[int], iid: int) -> None:
        att_buckets = by_node.get(node_name)
        if att_buckets is None:
            return
        fence_buckets = att_buckets.get(att_key)
        if fence_buckets is None:
            return
        bucket = fence_buckets.get(fence_key)
        if bucket is not None:
            bucket.remove(iid)
            if not bucket:
                del fence_buckets[fence_key]
        if not fence_buckets:
            del att_buckets[att_key]
        if not att_buckets:
            del by_node[node_name]

    def _select_subbuckets(
        mapping: Mapping[Optional[int], Any], raw_val: Any, *, observation: bool,
    ) -> Sequence[Any]:
        if raw_val is None:
            if observation:
                return tuple(mapping.values())
            exact_none = mapping.get(None)
            return (exact_none,) if exact_none is not None else ()
        key = _int_bucket_key(raw_val)
        if key is None:
            return tuple(mapping.values())
        exact = mapping.get(key)
        wildcard = mapping.get(None)
        if exact is not None and wildcard is not None:
            return (exact, wildcard)
        if exact is not None:
            return (exact,)
        if wildcard is not None:
            return (wildcard,)
        return ()

    def _find_matches(ev: Mapping[str, Any], node: Any, *, observation: bool) -> List[int]:
        if not _is_canonical_token(node):
            return []
        att_buckets = by_node.get(node)
        if not att_buckets:
            return []
        fence_maps = _select_subbuckets(att_buckets, ev.get("attempt"), observation=observation)
        if not fence_maps:
            return []
        ev_fence = ev.get("fence")
        matched: List[int] = []
        for fence_map in fence_maps:
            for bucket in _select_subbuckets(fence_map, ev_fence, observation=observation):
                for iid in bucket:
                    if _same_attempt(active_by_id[iid]["event"], ev, observation=observation):
                        matched.append(iid)
                        if len(matched) == 2:
                            return matched
        return matched

    for index, ev in replay_activity(events):
        kind, node, fence = ev.get("type"), ev.get("node"), ev.get("fence")
        if kind == "route":
            placement = ev.get("placement")
            if _is_canonical_token(node) and _is_canonical_token(placement) and (fence is None or _is_strict_int(fence)):
                routes[node, fence] = placement
                latest_routes[node] = (fence, placement)
            continue

        state = _activity_state(ev)
        if state is not None:
            matches = _find_matches(ev, node, observation=True)
            if len(matches) == 1:
                iid = matches[0]
                item = active_by_id[iid]
                old_att = _int_bucket_key(item["event"].get("attempt"))
                old_fence = _int_bucket_key(item["event"].get("fence"))
                _record_activity(item, ev, state)
                new_att = _int_bucket_key(item["event"].get("attempt"))
                new_fence = _int_bucket_key(item["event"].get("fence"))
                if (new_att, new_fence) != (old_att, old_fence) and _is_canonical_token(node):
                    _index_remove(node, old_att, old_fence, iid)
                    _index_add(node, new_att, new_fence, iid)
            elif not matches:
                route = None
                if _is_canonical_token(node) and (fence is None or _is_strict_int(fence)):
                    route = routes.get((node, fence))
                    last_fence, last_placement = latest_routes.get(node, (None, None))
                    if route is None and (last_fence is None or fence is None):
                        route = last_placement
                host, pool = _ledger_event_host_pool(ev, route)
                active_by_id[index] = {
                    "state": state, "event": ev, "host": host, "pool": pool,
                    "placement": route or host, "index": index,
                }
                if _is_canonical_token(node):
                    _index_add(node, _int_bucket_key(ev.get("attempt")), _int_bucket_key(ev.get("fence")), index)
            continue

        if kind not in ("receipt", "worker_release") or _is_pre_submit_terminal(ev):
            continue
        matches = _find_matches(ev, node, observation=False)
        if len(matches) == 1:
            iid = matches[0]
            item = active_by_id[iid]
            if _settles(item, ev, host_seat=host_seats):
                att_key = _int_bucket_key(item["event"].get("attempt"))
                fence_key = _int_bucket_key(item["event"].get("fence"))
                del active_by_id[iid]
                if _is_canonical_token(node):
                    _index_remove(node, att_key, fence_key, iid)
    return list(active_by_id.values())


def count_local_attempts(events: Sequence[Mapping[str, Any]]) -> int:
    if any(not isinstance(ev.get("type"), str) or ev["type"] not in EVENT_TYPES for ev in events):
        raise HostReservationError("unknown ledger event type", code="ledger_unreadable")
    return sum(item["pool"] == "local" and item["host"] == "local" for item in _extract_unsettled_ledger_attempts(events))


def _summarize_ledger_events(
    events: Sequence[Mapping[str, Any]], *, st: Optional[os.stat_result],
) -> _LedgerSummary:
    unsettled_rec_list = _extract_unsettled_ledger_attempts(events, host_seats=False)
    if unsettled_rec_list:
        unsettled_host_list = _extract_unsettled_ledger_attempts(events, host_seats=True)
    else:
        # host_seats=True is strictly more permissive at settling, so empty host_seats=False implies empty host_seats=True.
        unsettled_host_list = []
    unsettled_host = tuple((att["placement"], dict(att["event"])) for att in unsettled_host_list)
    unsettled_rec = tuple(dict(att, event=dict(att["event"])) for att in unsettled_rec_list)
    pending_wa: Set[Tuple[Any, Any, Any, Any]] = set()
    active_leases: Dict[Tuple[Any, Any], float] = {}
    prs: Set[int] = set()
    has_operator_override = False
    for ev in events:
        kind = ev.get("type")
        node = ev.get("node")
        fence = ev.get("fence")
        if kind == "claim":
            if "write_ahead" in (ev.get("status"), ev.get("state")):
                pending_wa.add((node, ev.get("attempt"), fence, ev.get("placement")))
            lease = ev.get("lease_until")
            if _is_finite_nonneg(lease) and float(lease) > 0.0:
                active_leases[(node, fence)] = float(lease)
        elif kind == "submit" and ev.get("status") in (None, "submitted") and ev.get("state") in (None, "submitted"):
            pending_wa.discard((node, ev.get("attempt"), fence, ev.get("placement")))
        elif kind == "receipt":
            if ev.get("state") == "before_submit_point" and ev.get("status") == "submit_not_started":
                pending_wa.discard((node, ev.get("attempt"), fence, ev.get("placement")))
            if ev.get("status") in ("completed", "failed") or is_needs_human_receipt(ev):
                active_leases.pop((node, fence), None)
        elif kind == "release":
            if ev.get("status") in ("released", "ownership_released"):
                active_leases.pop((node, fence), None)
        elif kind == "worker_release" and ev.get("status") == "operator_override":
            has_operator_override = True
        for pr_key in ("pr_number", "pr"):
            val = ev.get(pr_key)
            if type(val) is int and val > 0:
                prs.add(val)
    return _LedgerSummary(
        sig=_stat_sig(st) if st is not None else None,
        event_count=len(events),
        unsettled_host_seats=unsettled_host,
        unsettled_reconcile=unsettled_rec,
        has_write_ahead_claim=bool(pending_wa),
        max_active_claim_lease_until=max(active_leases.values(), default=0.0),
        ledger_prs=tuple(sorted(prs)),
        has_operator_override=has_operator_override,
    )


def _has_active_claims(state_dir: str) -> bool:
    """Return True if state_dir has any in-flight cloud claim file (fail-closed on I/O errors)."""
    claims_root = os.path.join(state_dir, "cursor_claims")
    try:
        tasks = list(os.scandir(claims_root))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    for task_entry in tasks:
        try:
            if not task_entry.is_dir(follow_symlinks=False):
                continue
            with os.scandir(task_entry.path) as nodes:
                for node_entry in nodes:
                    if not node_entry.is_dir(follow_symlinks=False):
                        continue
                    if os.path.lexists(os.path.join(node_entry.path, "in-flight.json")):
                        return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


def _probe_entry_run_lock(run_dir: Path) -> str:
    """Non-blocking probe of an entry run's run.lock; returns 'not_held', 'held', or 'unknown'."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(run_dir / "run.lock", flags)
    except FileNotFoundError:
        return "not_held"
    except OSError:
        return "unknown"
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return "unknown"
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return "not_held"
    except BlockingIOError:
        return "held"
    except OSError:
        return "unknown"
    finally:
        os.close(fd)


def _state_dir_settled_mtime(state_dir: str) -> Optional[float]:
    """Return the settled activity mtime (ledger.jsonl if present, else state_dir), or None on error."""
    ledger_file = os.path.join(state_dir, "ledger.jsonl")
    try:
        st = os.lstat(ledger_file)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        return float(st.st_mtime)
    except FileNotFoundError:
        pass
    except OSError:
        return None
    try:
        st_dir = os.lstat(state_dir)
        if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode):
            return None
        return float(st_dir.st_mtime)
    except OSError:
        return None


def _peer_has_unsent_report(peer: Path) -> bool:
    """Return True if peer's notify.json still requires resend_report by entry_sweep."""
    npath = peer / "notify.json"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(npath, flags)
    except FileNotFoundError:
        return False
    except OSError as exc:
        return exc.errno != errno.ELOOP  # Symlinks are ignored by entry_sweep; fail closed on transient I/O errors.
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            record = json.loads(fh.read())
    except (OSError, ValueError, RecursionError):
        return False
    finally:
        if fd >= 0:
            os.close(fd)
    return isinstance(record, dict) and needs_resend(record)


def _entry_peer_needs_preservation(state_dir: str, summary: _LedgerSummary) -> bool:
    """Return True if an entry engine dir being pruned may still matter to entry_wait or entry_sweep."""
    engine = Path(state_dir)
    peer = engine.parent
    if peer.parent.name != "entry" or not _ENTRY_ENGINE_RE.fullmatch(engine.name) or not peer.is_dir():
        return False
    jpath = peer / "journal.json"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(jpath, flags)
    except FileNotFoundError:
        return False  # run.lock was already confirmed not_held; entry_wait skips missing journal.
    except OSError:
        return True  # Fail closed on unreadable journal.
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return True
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            doc = json.loads(fh.read())
    except (OSError, ValueError, RecursionError):
        return True  # Fail closed: entry_wait blocks on unreadable journal.
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(doc, dict):
        return True
    if _peer_has_unsent_report(peer):
        return True  # Preserve for entry_sweep so a pending resend_report is never missed.
    if doc.get("parts"):
        return False  # Split-order umbrella doc; entry_wait ignores it.
    status = doc.get("status")
    phase = doc.get("phase")
    if status in ("running", "waiting") or status not in ("done", "refused"):
        return True
    if doc.get("deferred"):
        return True
    try:
        raw_children = doc.get("children") or []
        children = [
            c["pr"] for c in raw_children
            if isinstance(c, dict) and _is_strict_int(c.get("pr")) and c["pr"] > 0
        ]
        raw_merges = doc.get("merges") or {}
        settled = {int(pr) for pr in raw_merges}
    except (TypeError, ValueError):
        return True
    if (phase, status, doc.get("reason")) == ("ship", "refused", "pr_not_open"):
        for pr in children:
            if pr not in settled:
                settled.add(pr)
                break
    named = set(children) | set(summary.ledger_prs) | settled
    return bool(named - settled)


def _read_ledger_summary_cached(state_dir: str, *, ignore_fragment: bool = True) -> _LedgerSummary:
    """Return a stat-validated cached summary of unsettled attempts for state_dir."""
    if _read_ledger_events_readonly is not _DEFAULT_READ_LEDGER_EVENTS_READONLY:
        try:
            events = _read_ledger_events_readonly(state_dir, ignore_fragment=ignore_fragment)
        except TypeError:
            events = _read_ledger_events_readonly(state_dir)
        return _summarize_ledger_events(events, st=None)

    ledger_file = os.path.join(state_dir, "ledger.jsonl")
    st = _ledger_lstat(ledger_file)
    if st is None:
        return _EMPTY_LEDGER_SUMMARY
    sig = _stat_sig(st)
    cache_key = (ledger_file, bool(ignore_fragment))
    with _LEDGER_CACHE_LOCK:
        cached = _LEDGER_SUMMARY_CACHE.get(cache_key)
        if cached is not None and cached.sig == sig:
            _LEDGER_SUMMARY_CACHE.move_to_end(cache_key)
            return cached

    events, stable_st, had_fragment = _read_ledger_events_with_meta(state_dir, ignore_fragment=ignore_fragment)
    summary = _summarize_ledger_events(events, st=stable_st)
    if stable_st is not None and not had_fragment:
        with _LEDGER_CACHE_LOCK:
            _LEDGER_SUMMARY_CACHE[cache_key] = summary
            _LEDGER_SUMMARY_CACHE.move_to_end(cache_key)
            while len(_LEDGER_SUMMARY_CACHE) > _MAX_LEDGER_SUMMARY_CACHE:
                _LEDGER_SUMMARY_CACHE.popitem(last=False)
    return summary


def unsettled_submissions_locked(cfg_fd: int) -> Iterator[Tuple[str, str, Mapping[str, Any]]]:
    """Yield state directory, resolved placement and submission under the caller's host lock.

    Pool reconciliation can close a terminal and mark its reservation released.
    Only matching ledger events can settle the submission for host occupancy.
    """
    doc = _read_registry_locked(cfg_fd)
    directories = set(doc["state_dirs"])
    directories.update(entry["state_dir"] for entry in doc["entries"].values())
    for state_dir in sorted(directories):
        summary = _read_ledger_summary_cached(state_dir, ignore_fragment=True)
        for placement, event in summary.unsettled_host_seats:
            yield state_dir, placement, dict(event)


@contextmanager
def _registry_with_answers(
    cfg_dir: Path,
    lock_timeout_s: float,
    *,
    runner: Optional[Callable[..., Any]],
    launch_id: Optional[str] = None,
    only: Optional[Callable[[Mapping[str, Any]], bool]] = None,
    extra_state_dirs: Sequence[str] = (),
) -> Iterator[Tuple[Dict[str, Any], _WorkerAnswers, _RegistryLedgers]]:
    """Hold the host lock with a fresh registry and Orca's answers, which are asked for without the lock.

    With no local worker candidates, the first hold is the only one. The launcher must still own its lock
    in each hold. An explicit release selects its target with ``only``. Other callers check only the
    queried entries' ledgers before the first question and read all tracked ledgers (via stat-cached
    summaries for non-entry directories) with the registry for the seat decision.
    """
    def read() -> Dict[str, Any]:
        if launch_id is not None and not _launch_lock_held(cfg_dir, launch_id):
            raise HostReservationError("launch lock is not held", code="reservation_lock_invalid")
        return _read_registry_locked(cfg_dir)

    def read_ledgers(doc: Mapping[str, Any]) -> _RegistryLedgers:
        if only is not None:  # Explicit release reads its own ledger when writing a release marker.
            return {}
        entry_dir_set = {entry["state_dir"] for entry in doc["entries"].values()}
        directories = dict.fromkeys([*doc["state_dirs"], *entry_dir_set, *extra_state_dirs])
        out: _RegistryLedgers = {}
        for sd in directories:
            if sd in entry_dir_set:
                out[sd] = _read_ledger_events_readonly(sd, ignore_fragment=True) if os.path.isdir(sd) else []
            elif os.path.isdir(sd):
                out[sd] = _read_ledger_summary_cached(sd, ignore_fragment=True)
            else:
                out[sd] = _EMPTY_LEDGER_SUMMARY
        return out

    with _host_lock(cfg_dir, lock_timeout_s):
        doc = read()
        answers = _WorkerAnswers(doc["entries"], {})
        to_ask = [
            entry for entry in doc["entries"].values()
            if _uses_local_worker_liveness(entry) and (only is None or only(entry))
            and not _launch_lock_held(cfg_dir, entry["launch_id"])
        ]
        if not to_ask:
            yield doc, answers, read_ledgers(doc)
            return

    ask_ledgers: Dict[str, List[Dict[str, Any]]] = {}
    if only is None:
        for sd in dict.fromkeys(entry["state_dir"] for entry in to_ask):
            ask_ledgers[sd] = _read_ledger_events_readonly(sd, ignore_fragment=True) if os.path.isdir(sd) else []
    for entry in to_ask:
        if only is None and _replay_entry_state(entry, ask_ledgers[entry["state_dir"]]) is None:
            continue
        answers.exited[entry["attempt_token"]] = _local_worker_exited(entry, runner=runner)

    with _host_lock(cfg_dir, lock_timeout_s):
        doc = read()
        yield doc, answers, read_ledgers(doc)


def _reconcile_registry(
    doc: Dict[str, Any],
    *,
    cfg_dir: Path,
    now: float,
    answers: _WorkerAnswers,
    events_by_dir: _RegistryLedgers,
    runner: Optional[Callable[..., Any]] = None,
    terminal_closer: Optional[Callable[[str, str], bool]] = None,
    reap_report: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    protected_dirs: Sequence[str] = (),
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> Tuple[Dict[str, Any], Dict[Tuple[str, str], int], Dict[str, List[Dict[str, Any]]], Dict[str, int], bool]:
    """Reconcile reservations and count unsettled attempts across tracked ledgers."""
    entries: Dict[str, Dict[str, Any]] = {k: dict(v) for k, v in doc["entries"].items()}
    tracked_dirs = list(events_by_dir)
    released_markers: List[Dict[str, Any]] = [dict(r) for r in doc.get("released", [])]
    dirty = tracked_dirs != doc["state_dirs"]

    # 1. Reconcile each registry entry against its own ledger.
    surviving_entries: Dict[str, Dict[str, Any]] = {}
    for token, entry in entries.items():
        sd = entry["state_dir"]
        raw_data = events_by_dir[sd]
        ev_for_entry = raw_data if isinstance(raw_data, list) else (
            _read_ledger_events_readonly(sd, ignore_fragment=True) if os.path.isdir(sd) else []
        )
        updated, add_marker = _evaluate_entry_against_events(
            entry, ev_for_entry, now=now, cfg_dir=cfg_dir, answers=answers,
            runner=runner, terminal_closer=terminal_closer, reap_report=reap_report,
        )
        if updated is None:
            dirty = True
            if add_marker:
                marker = _release_marker_for_entry(entry)
                if marker not in released_markers:
                    released_markers.append(marker)
            continue
        dirty |= updated != entry
        surviving_entries[token] = updated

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
        raw_data = events_by_dir.get(sd)
        if isinstance(raw_data, _LedgerSummary):
            if not raw_data.unsettled_reconcile:
                continue
            unsettled = [dict(att, event=dict(att["event"])) for att in raw_data.unsettled_reconcile]
        else:
            ev_list = raw_data or ()
            if not ev_list:
                continue
            unsettled = _extract_unsettled_ledger_attempts(ev_list)
        dir_entries = entries_by_dir.get(sd, ())
        counted_unsettled: List[Dict[str, Any]] = []
        for attempt in unsettled:
            if any(
                attempt["index"] >= ent.get("ledger_start", 0)
                and _entry_matches_event(ent, attempt["event"], require_fence=False)
                for ent in dir_entries
            ):
                continue
            suppressed = False
            for ridx, rel in enumerate(released_markers):
                if rel["state_dir"] == sd and _entry_matches_event(rel, attempt["event"], require_fence=True, observation=False):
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

    # 3. Safely prune aged settled state_dirs (0 active entries, 0 unsettled attempts, 0 active claims, mtime > 300s).
    #    Before removing any entry-wait-relevant peer, durably persist it into entry-peers.json (fail-closed).
    protected_set = set(protected_dirs)
    released_dirs = {rel["state_dir"] for rel in kept_released}
    prunable: List[str] = []
    to_preserve: List[str] = []
    for sd in kept_dirs:
        if sd in active_entry_dirs or sd in protected_set or sd in unsettled_by_dir or sd in released_dirs:
            continue
        raw_data = events_by_dir.get(sd)
        summary = raw_data if isinstance(raw_data, _LedgerSummary) else _summarize_ledger_events(raw_data or (), st=None)
        if summary.unsettled_reconcile or summary.unsettled_host_seats:
            continue
        if summary.has_write_ahead_claim or summary.max_active_claim_lease_until > now:
            continue
        if _has_active_claims(sd):
            continue
        engine_path = Path(sd)
        if engine_path.parent.parent.name == "entry" and _ENTRY_ENGINE_RE.fullmatch(engine_path.name):
            if _probe_entry_run_lock(engine_path.parent) != "not_held":
                continue
        mtime = _state_dir_settled_mtime(sd)
        if mtime is None or (now - mtime) <= SETTLED_STATE_DIR_PRUNE_AGE_S:
            continue
        if _entry_peer_needs_preservation(sd, summary):
            to_preserve.append(sd)
        prunable.append(sd)

    if to_preserve:
        try:
            _preserve_entry_peers(cfg_dir, to_preserve, lock_timeout_s=lock_timeout_s)
        except HostReservationError:
            # Fail closed: keep peers in host-reservations.json if entry-peers.json could not be updated.
            preserve_set = set(to_preserve)
            prunable = [sd for sd in prunable if sd not in preserve_set]
    if prunable:
        prunable_set = set(prunable)
        kept_dirs = [sd for sd in kept_dirs if sd not in prunable_set]
        dirty = True

    new_doc: Dict[str, Any] = {
        "version": REGISTRY_VERSION,
        "entries": surviving_entries,
        "state_dirs": kept_dirs,
    }
    if kept_released:
        new_doc["released"] = kept_released
    ledger_sizes = {
        sd: (data.event_count if isinstance(data, _LedgerSummary) else len(data))
        for sd, data in events_by_dir.items()
    }
    return new_doc, pair_counts, unsettled_by_dir, ledger_sizes, dirty


# ---------- Public API ----------


def register_state_dir(
    state_dir: Union[str, Path],
    *,
    config_dir: Optional[Union[str, Path]] = None,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> None:
    """Track a dispatch ledger for host counts without creating a reservation."""
    norm_state_dir = _normalize_state_dir(state_dir)
    timeout = _validate_lock_timeout(lock_timeout_s)
    cfg_dir = _resolve_validated_config_dir(config_dir, create=True)
    with _host_lock(cfg_dir, timeout):
        doc = _read_registry_locked(cfg_dir)
        if norm_state_dir not in doc["state_dirs"]:
            doc["state_dirs"].append(norm_state_dir)
            _atomic_write_registry_locked(cfg_dir, doc)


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
    launch_id: Optional[str] = None,
    terminal_handle: Optional[str] = None,
    deadline_utc: Optional[str] = None,
    pgid: Optional[int] = None,
    runner: Optional[Callable[..., Any]] = None,
    terminal_closer: Optional[Callable[[str, str], bool]] = None,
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
        if launch_id is not None and (not isinstance(launch_id, str) or not _LAUNCH_ID_RE.fullmatch(launch_id)):
            return False, "invalid_reservation_input"
        if terminal_handle is not None and not is_valid_terminal_handle(terminal_handle):
            return False, "invalid_reservation_input"
        norm_deadline_utc: Optional[str] = None
        if deadline_utc is not None:
            norm_deadline_utc = _normalize_deadline_utc(deadline_utc)
            if norm_deadline_utc is None:
                return False, "invalid_reservation_input"
        if pgid is not None and (not _is_strict_int(pgid) or pgid < 1):
            return False, "invalid_reservation_input"
        ts = _resolve_now(now)
        hb_ts = ts if heartbeat_at is None else _resolve_now(heartbeat_at)
        eff_owner_pid = os.getpid() if owner_pid is None else owner_pid
        eff_ttl_s = DEFAULT_RESERVE_TTL_S if reserve_ttl_s is None else float(reserve_ttl_s)
        timeout = _validate_lock_timeout(lock_timeout_s)
        norm_state_dir = _normalize_state_dir(state_dir)
        cfg_dir = _resolve_validated_config_dir(config_dir, create=True)
        eff_cap = _resolve_pool_cap(host, pool, cap=cap, cfg_dir=cfg_dir, limits_path=limits_path)

        with _registry_with_answers(
            cfg_dir, timeout, runner=runner, launch_id=launch_id, extra_state_dirs=(norm_state_dir,),
        ) as (doc, answers, ledgers):
            reconciled, pair_counts, unsettled_by_dir, ledger_sizes, dirty = _reconcile_registry(
                doc, cfg_dir=cfg_dir, events_by_dir=ledgers, now=ts, answers=answers,
                runner=runner, terminal_closer=terminal_closer,
                protected_dirs=(norm_state_dir,), lock_timeout_s=timeout,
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
                if existing.get("launch_id") != launch_id:
                    if dirty:
                        _atomic_write_registry_locked(cfg_dir, reconciled)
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
                if terminal_handle is not None:
                    updated["terminal_handle"] = terminal_handle
                if norm_deadline_utc is not None:
                    updated["deadline_utc"] = norm_deadline_utc
                if pgid is not None:
                    updated["pgid"] = pgid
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
                "ledger_start": ledger_sizes[norm_state_dir],
            }
            if node_id is not None:
                new_entry["node_id"] = node_id
            if task_id is not None:
                new_entry["task_id"] = task_id
            if attempt_id is not None:
                new_entry["attempt_id"] = attempt_id
            if dispatch_id is not None:
                new_entry["dispatch_id"] = dispatch_id
            if launch_id is not None:
                new_entry["launch_id"] = launch_id
            if terminal_handle is not None:
                new_entry["terminal_handle"] = terminal_handle
            if norm_deadline_utc is not None:
                new_entry["deadline_utc"] = norm_deadline_utc
            if pgid is not None:
                new_entry["pgid"] = pgid

            adoptable = [
                att for att in unsettled_by_dir.get(norm_state_dir, ())
                if att["host"] == host and att["pool"] == pool
                and _entry_matches_event(new_entry, att["event"], require_fence=False)
            ]
            adopt = launch_id is None and len(adoptable) == 1
            if adopt:
                new_entry.update(state=adoptable[0]["state"], ledger_start=adoptable[0]["index"])
            if launch_id is not None and adoptable:
                if dirty:
                    _atomic_write_registry_locked(cfg_dir, reconciled)
                return False, "attempt_token_conflict"

            current_count = pair_counts.get((host, pool), 0) - int(adopt)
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


def bind_local_worker(
    attempt_token: str, fence: int, launch_id: str, dispatch_id: str, terminal_handle: str,
    *, config_dir: Union[str, Path],
) -> None:
    """Replace dispatcher ownership with the receipt's Orca worker identity."""
    if not is_valid_dispatch_id(dispatch_id) or not is_valid_terminal_handle(terminal_handle):
        raise HostReservationError("invalid worker identity", code="invalid_reservation_input")
    cfg_dir = _resolve_validated_config_dir(config_dir, create=False)
    with _host_lock(cfg_dir, DEFAULT_LOCK_TIMEOUT_S):
        doc = _read_registry_locked(cfg_dir)
        entry = doc["entries"].get(attempt_token)
        if (entry is None or entry["host"] != "local" or entry["fence"] != fence
                or entry.get("launch_id") != launch_id or not _launch_lock_held(cfg_dir, launch_id)):
            raise HostReservationError("local launch does not own the reservation", code="attempt_token_conflict")
        entry.update(dispatch_id=dispatch_id, terminal_handle=terminal_handle)
        entry.pop("owner_pid", None)
        entry.pop("pgid", None)
        entry.pop("expires_at", None)
        entry.pop("deadline_utc", None)
        _atomic_write_registry_locked(cfg_dir, doc)


def release(
    attempt_token: str,
    fence: int,
    *,
    config_dir: Optional[Union[str, Path]] = None,
    now: Optional[float] = None,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    launch_id: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
    terminal_closer: Optional[Callable[[str, str], bool]] = None,
    close_terminal: bool = False,
) -> Tuple[bool, Optional[str]]:
    """Release an active reservation iff ``fence`` exactly matches the recorded fence.

    Stale or mismatched fences are ignored without modifying the slot.
    When an entry has a ``terminal_handle`` and is past its deadline or its process is dead
    (or ``close_terminal=True``), closes the terminal before releasing the fence.
    """
    try:
        if not _is_canonical_token(attempt_token) or not _is_strict_int(fence) or fence < 1:
            return False, "invalid_reservation_input"
        ts = _resolve_now(now)
        timeout = _validate_lock_timeout(lock_timeout_s)
        cfg_dir = _resolve_validated_config_dir(config_dir, create=False)
        if not cfg_dir.exists():
            return False, "not_found"

        def releasing(entry: Mapping[str, Any]) -> bool:
            return (entry["attempt_token"] == attempt_token and entry["fence"] == fence
                    and (launch_id is None or entry["launch_id"] == launch_id))

        with _registry_with_answers(cfg_dir, timeout, runner=runner, only=releasing) as (doc, answers, _):
            entries = doc["entries"]
            existing = entries.get(attempt_token)
            if existing is None:
                return False, "not_found"
            if fence < existing["fence"]:
                return False, "stale_fence"
            if fence != existing["fence"]:
                return False, "fence_mismatch"
            if launch_id is not None and existing.get("launch_id") != launch_id:
                return False, "attempt_token_conflict"
            if _launch_lock_held(cfg_dir, existing.get("launch_id")):
                return False, "reservation_live"
            terminal_handle = existing.get("terminal_handle")
            snapshot = answers.entries[attempt_token]
            if _uses_local_worker_liveness(existing) and attempt_token not in answers.exited:
                return False, "reservation_live"
            worker_exited = answers.exited.get(attempt_token) is True
            should_close = terminal_handle is not None and (close_terminal or _entry_is_expired_or_dead(
                existing, now=ts, state=existing["state"], worker_exited=worker_exited,
            ))
            if existing != snapshot:
                # An explicit fenced release needs no liveness proof when no close is due.
                # A heartbeat or ledger state update alone does not change the release target.
                refreshed = dict(snapshot, state=existing["state"], heartbeat_at=existing["heartbeat_at"])
                if existing != refreshed or should_close:
                    return False, "reservation_live"
                if _entry_is_expired_or_dead(snapshot, now=ts, state=snapshot["state"], worker_exited=worker_exited):
                    return False, "reservation_live"
            if should_close:
                if not _close_reservation_terminal(
                    existing["host"], terminal_handle, runner=runner, terminal_closer=terminal_closer,
                    worker_exited=worker_exited,
                ):
                    return False, "terminal_close_failed"
            released_entry = entries.pop(attempt_token)
            # If the ledger still holds an unsettled submit/unknown event for this exact fence,
            # record a fence-scoped release marker so reconciliation honors this explicit release.
            rel_sd = released_entry["state_dir"]
            if launch_id is None and os.path.isdir(rel_sd):
                try:
                    sd_events = _read_ledger_events_readonly(rel_sd, ignore_fragment=True)
                except HostReservationError:
                    sd_events = []
                unsettled = _extract_unsettled_ledger_attempts(sd_events)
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
    runner: Optional[Callable[..., Any]] = None,
    terminal_closer: Optional[Callable[[str, str], bool]] = None,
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

    with _registry_with_answers(cfg_dir, timeout, runner=runner) as (doc, answers, ledgers):
        reconciled, pair_counts, _, _, dirty = _reconcile_registry(
            doc, cfg_dir=cfg_dir, now=ts, answers=answers, events_by_dir=ledgers,
            runner=runner, terminal_closer=terminal_closer, lock_timeout_s=timeout,
        )
        if dirty:
            _atomic_write_registry_locked(cfg_dir, reconciled)

    result: Dict[str, Dict[str, int]] = {}
    for (h, p), cnt in sorted(pair_counts.items()):
        if cnt <= 0:
            continue
        if host is not None and h != host:
            continue
        result.setdefault(h, {})[p] = cnt
    return result


def reap_expired_reservations(
    *,
    config_dir: Optional[Union[str, Path]] = None,
    now: Optional[float] = None,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    runner: Optional[Callable[..., Any]] = None,
    terminal_closer: Optional[Callable[[str, str], bool]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Close terminals of dead/past-deadline reservations before releasing their fences."""
    ts = _resolve_now(now)
    timeout = _validate_lock_timeout(lock_timeout_s)
    cfg_dir = _resolve_validated_config_dir(config_dir, create=False)
    report: Dict[str, List[Dict[str, Any]]] = {"closed": [], "close_failed": []}
    if not cfg_dir.exists():
        return report

    with _registry_with_answers(cfg_dir, timeout, runner=runner) as (doc, answers, ledgers):
        reconciled, _, _, _, dirty = _reconcile_registry(
            doc, cfg_dir=cfg_dir, now=ts, answers=answers, events_by_dir=ledgers,
            runner=runner, terminal_closer=terminal_closer, reap_report=report,
            lock_timeout_s=timeout,
        )
        if dirty:
            _atomic_write_registry_locked(cfg_dir, reconciled)
    return report


__all__ = [
    "DEFAULT_LOCK_TIMEOUT_S",
    "DEFAULT_RESERVE_TTL_S",
    "ENTRY_PEERS_FILENAME",
    "ENTRY_PEERS_LOCK_FILENAME",
    "ENTRY_PEERS_VERSION",
    "HostReservationError",
    "LOCK_FILENAME",
    "REGISTRY_FILENAME",
    "REGISTRY_VERSION",
    "SETTLED_STATE_DIR_PRUNE_AGE_S",
    "counts",
    "entry_peers_lock_path",
    "entry_peers_path",
    "heartbeat",
    "lock_path",
    "peer_state_dirs",
    "prune_entry_peers",
    "read_entry_peers",
    "reap_expired_reservations",
    "record_entry_peers",
    "registry_path",
    "release",
    "reserve",
]
