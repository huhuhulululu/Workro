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

from . import sys_io
from .host_res_ledger import (
    CompletedCleanup,
    _CONFIRMED_RELEASES,
    _DEFAULT_READ_LEDGER_EVENTS_READONLY,
    _EMPTY_LEDGER_SUMMARY,
    _ENTRY_ENGINE_RE,
    _LEDGER_CACHE_LOCK,
    _LEDGER_EVENTS_CACHE,
    _LEDGER_SUMMARY_CACHE,
    _LOCAL_LANE_NAMES,
    _LedgerSummary,
    _MAX_LEDGER_EVENTS_CACHE,
    _MAX_LEDGER_SUMMARY_CACHE,
    _RegistryLedgers,
    _WorkerAnswers,
    _activity_state,
    _entry_matches_event,
    _entry_peer_needs_preservation,
    _evaluate_entry_against_events,
    _event_candidate_tokens,
    _event_task_id,
    _extract_unsettled_ledger_attempts,
    _has_active_claims,
    _is_explicit_terminal_receipt,
    _is_local_placement,
    _is_non_submitted_unknown_marker,
    _is_pre_submit_terminal,
    _is_unknown_receipt,
    _ledger_event_host_pool,
    _ledger_lstat,
    _peer_has_unsent_report,
    _probe_entry_run_lock,
    _read_ledger_events_readonly,
    _read_ledger_events_with_meta,
    _read_ledger_summary_cached,
    _reconcile_registry,
    _record_activity,
    _registry_with_answers,
    _replay_entry_state,
    _same_attempt,
    _settles,
    _stat_sig,
    _state_dir_settled_mtime,
    _summarize_ledger_events,
    completed_worker_cleanups,
    count_local_attempts,
    is_settled_cleanup,
    replay_activity,
    unknown_submitted_nodes,
    unsettled_submissions_locked,
)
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

_VALID_ENTRY_STATES = frozenset({"reserved", "live", "unknown"})
_PLACEMENT_CAP_KEY = "max_inflight_dispatches_by_placement"
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_LAUNCH_ID_RE = re.compile(r"[0-9a-f]{32}")
_TERMINAL_HANDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SSH_HOST_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SENSITIVE_ENV_KEY_RE = re.compile(r"(?i)(?:TOKEN|SECRET|PASSWORD|PASSWD|PRIVATE_KEY|API_KEY|ACCESS_KEY|AUTH|CREDENTIAL|COOKIE)")
DEFAULT_TERMINAL_CLOSE_TIMEOUT_S = 30.0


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
        fd = os.open(
            path,
            os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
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


def _fsync_dir_best_effort(cfg_dir: Path) -> None:
    """Best-effort parent directory fsync for crash durability."""
    dfd = -1
    try:
        dfd = os.open(cfg_dir, os.O_RDONLY)
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        if dfd >= 0:
            try:
                os.close(dfd)
            except OSError:
                pass


def _atomic_write_registry_locked(cfg_dir: Path, doc: Mapping[str, Any]) -> None:
    rpath = cfg_dir / REGISTRY_FILENAME
    if os.path.lexists(rpath) and os.path.islink(rpath):
        raise HostReservationError("reservation registry must not be a symlink", code="registry_unreadable")
    payload = (
        json.dumps(doc, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    try:
        sys_io.atomic_write_bytes(
            rpath,
            payload,
            mode=0o600,
            mkdir=False,
            dir_fsync=False,
        )
    except OSError as exc:
        raise HostReservationError(f"failed persisting reservation registry: {exc}", code="registry_write_failed") from exc
    _fsync_dir_best_effort(cfg_dir)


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
    try:
        sys_io.atomic_write_bytes(
            ppath,
            payload,
            mode=0o600,
            mkdir=False,
            dir_fsync=False,
        )
    except OSError as exc:
        raise HostReservationError(f"failed persisting entry-peers registry: {exc}", code="registry_write_failed") from exc
    _fsync_dir_best_effort(cfg_dir)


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
