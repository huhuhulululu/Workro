"""Scan, schema, and writers for the Stage 1 cross-run shadow index.

Public names are re-exported by :mod:`workro.run_index`.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import astuple, dataclass
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import time
from typing import Any, Dict, FrozenSet, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote

from . import accept as _accept
from . import exec_local as _exec_local
from . import export as _export
from . import ledger as _ledger
from . import types as _types

_SCHEMA_VERSION = "1"
_SQLITE_TIMEOUT_S = 30.0
_SQLITE_BUSY_TIMEOUT_MS = 30000
_MAX_CAS_RETRIES = 16

_DESIGN_EVENT_TYPES: FrozenSet[str] = frozenset(
    {
        "submit",
        "receipt",
        "unknown_submitted",
        "pr_opened",
        "merge",
        "worker_release",
    }
)
if not _DESIGN_EVENT_TYPES <= _ledger.EVENT_TYPES:
    raise RuntimeError("stage 1 event types must be a subset of ledger.EVENT_TYPES")
PROJECTED_EVENT_TYPES: FrozenSet[str] = _ledger.EVENT_TYPES & _DESIGN_EVENT_TYPES

_DESIGN_FIELDS: FrozenSet[str] = frozenset(
    {
        "type",
        "node",
        "repo",
        "node_type",
        "attempt",
        "fence",
        "timestamp",
        "placement",
        "lane",
        "agent",
        "model",
        "launch_model",
        "effort",
        "family",
        "risk",
        "branch",
        "sha",
        "commit",
        "pr_number",
        "status",
        "state",
        "exit_code",
        "usage",
    }
)
if not _DESIGN_FIELDS <= _ledger.ALLOWED_KEYS:
    raise RuntimeError("stage 1 projected fields must be a subset of ledger.ALLOWED_KEYS")
PROJECTED_FIELD_SCHEMAS: Dict[str, Tuple[str, Any]] = {
    key: _ledger._FIELD_SCHEMAS[key]
    for key in sorted(_ledger.ALLOWED_KEYS & _DESIGN_FIELDS)
}
PROJECTED_FIELDS: FrozenSet[str] = frozenset(PROJECTED_FIELD_SCHEMAS.keys())

PROJECTED_USAGE_SCHEMAS: Dict[str, Tuple[str, Any]] = {
    key: _ledger._USAGE_SCHEMA[key]
    for key in sorted(_ledger._USAGE_SCHEMA)
    if key != "source" and _ledger._USAGE_SCHEMA[key][0] in ("nonneg_int", "nonneg_num")
}
PROJECTED_USAGE_FIELDS: FrozenSet[str] = frozenset(PROJECTED_USAGE_SCHEMAS.keys())

SKIP_REASONS: FrozenSet[str] = frozenset(
    {
        "truncated_line",
        "invalid_utf8",
        "malformed_json",
        "non_object_json",
        "missing_or_invalid_type",
        "unknown_event_type",
        "sensitive_value_rejected",
        "invalid_field_schema",
        "invalid_field_format",
        "invalid_timestamp",
        "invalid_usage",
    }
)

_URL_SCHEME_RE = re.compile(r"(?i)(?:https?|ssh|git|file|ftp)://")
_PRIVATE_DOMAIN_SUFFIXES = (
    "." + "loc" + "al",
    "." + "inter" + "nal",
    "." + "l" + "an",
)
_HOST_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])[A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)+(?![A-Za-z0-9_-])"
)
_IPV4_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_PRIVATE_IPV4_RE = re.compile(
    r"(?<![A-Za-z0-9.])(?:"
    + "1" + "0" + r"(?:\." + _IPV4_OCTET + r"){3}"
    + r"|" + "17" + "2" + r"\.(?:1[6-9]|2\d|3[01])(?:\." + _IPV4_OCTET + r"){2}"
    + r"|" + "19" + "2" + r"\." + "16" + "8" + r"(?:\." + _IPV4_OCTET + r"){2}"
    + r")(?::\d{1,5}(?![0-9]))?(?![A-Za-z0-9.])"
)
_HANDLE_SAFE_CHAR_RE = re.compile(r"[^A-Za-z0-9._:-]+")

# Process-wide mutex registry keyed by canonical index_path (Round 2 LOW 1).
_INDEX_LOCKS_GUARD = threading.Lock()
_INDEX_LOCKS: Dict[str, threading.RLock] = {}



class RunIndexError(ValueError):
    """Raised when an index path, state_dir input, or SQLite index check fails."""


@dataclass(frozen=True)
class _ProjectedRow:
    source_id: str
    line_no: int
    run_id: str
    event_type: str
    node: Optional[str]
    repo: Optional[str]
    node_type: Optional[str]
    attempt: Optional[int]
    fence: Optional[int]
    timestamp_epoch: Optional[float]
    timestamp_iso: Optional[str]
    placement: Optional[str]
    lane: Optional[str]
    agent: Optional[str]
    model: Optional[str]
    launch_model: Optional[str]
    effort: Optional[str]
    family: Optional[str]
    risk: Optional[str]
    branch: Optional[str]
    sha: Optional[str]
    commit_sha: Optional[str]
    pr_number: Optional[int]
    status: Optional[str]
    state: Optional[str]
    exit_code: Optional[int]
    usage_input_tokens: Optional[int]
    usage_output_tokens: Optional[int]
    usage_cost_usd: Optional[float]
    usage_duration_s: Optional[float]


@dataclass(frozen=True)
class _SkippedRow:
    source_id: str
    line_no: int
    run_id: str
    byte_offset: int
    reason: str


@dataclass(frozen=True)
class _SourceWatermark:
    source_id: str
    run_id: str
    file_dev: Optional[int]
    file_ino: Optional[int]
    scanned_size: int
    next_offset: int
    next_line_no: int


@dataclass(frozen=True)
class _SourceScanResult:
    source_id: str
    run_id: str
    state_dir: str
    file_dev: Optional[int]
    file_ino: Optional[int]
    scanned_size: int
    scan_start_offset: int
    next_offset: int
    next_line_no: int
    full_reset: bool
    events: Tuple[_ProjectedRow, ...]
    skipped: Tuple[_SkippedRow, ...]
    cleared_skip_lines: Tuple[int, ...]


def _fire_hook(stage: str, context: Dict[str, Any]) -> None:
    # Tests assign workro.run_index._TEST_HOOK. Read that module attribute at
    # call time so the binding still works after this function moves.
    from . import run_index as _facade

    hook = _facade._TEST_HOOK
    if hook is not None:
        hook(stage, context)


def _skip_row(
    source_id: str,
    line_no: int,
    run_id: str,
    byte_offset: int,
    reason: str,
) -> _SkippedRow:
    return _SkippedRow(source_id, line_no, run_id, byte_offset, reason)


def _absent_ledger_scan(
    source_id: str,
    run_id: str,
    state_dir: str,
    *,
    full_reset: bool,
) -> _SourceScanResult:
    return _SourceScanResult(
        source_id=source_id,
        run_id=run_id,
        state_dir=state_dir,
        file_dev=None,
        file_ino=None,
        scanned_size=0,
        scan_start_offset=0,
        next_offset=0,
        next_line_no=1,
        full_reset=full_reset,
        events=(),
        skipped=(),
        cleared_skip_lines=(),
    )


@contextmanager
def _immediate(conn: sqlite3.Connection) -> Iterator[None]:
    """BEGIN IMMEDIATE, and roll back if the body raises before COMMIT."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _note_partial(
    mode: str,
    index_path: str,
    idx: int,
    scans: Sequence[_SourceScanResult],
    scan: _SourceScanResult,
) -> None:
    _fire_hook(
        "after_partial_insert",
        {
            "mode": mode,
            "index_path": index_path,
            "source_index": idx,
            "source_count": len(scans),
            "run_id": scan.run_id,
        },
    )


def _get_process_lock(canonical_index_path: str) -> threading.RLock:
    with _INDEX_LOCKS_GUARD:
        lock = _INDEX_LOCKS.get(canonical_index_path)
        if lock is None:
            lock = threading.RLock()
            _INDEX_LOCKS[canonical_index_path] = lock
        return lock


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"disallowed JSON constant: {token!r}")


def _has_private_host(text: str) -> bool:
    for match in _HOST_TOKEN_RE.finditer(text):
        lowered = match.group(0).rstrip(".").lower()
        if any(lowered.endswith(suffix) for suffix in _PRIVATE_DOMAIN_SUFFIXES):
            return True
    return False


def _has_forbidden_text(value: str) -> bool:
    if _ledger._CONTROL_CHAR_RE.search(value) or _ledger.has_disallowed_control_or_format_char(value):
        return True
    for _kind, pattern in _ledger._SENSITIVE_PATTERNS:
        if pattern.search(value):
            return True
    if value.startswith(("/", "\\")) or _export._ABS_PATH_RE.search(value):
        return True
    if _URL_SCHEME_RE.search(value):
        return True
    if _PRIVATE_IPV4_RE.search(value) or _has_private_host(value):
        return True
    return False


def _is_strict_repo(value: str) -> bool:
    if value != value.strip() or ".." in value or not _accept._is_valid_repo_name(value):
        return False
    owner, name = value.split("/", 1)
    if not owner or not name:
        return False
    if owner.startswith(".") or owner.endswith(".") or name.startswith(".") or name.endswith("."):
        return False
    return True


def _resolve_index_path(index_path: Any, *, must_exist: bool = False) -> str:
    """Validate strict opt-in index_path (non-empty, non-symlink leaf, outside git)."""
    if index_path is None:
        raise RunIndexError("index_path is required (strict opt-in; no default path)")
    if isinstance(index_path, os.PathLike):
        raw = os.fspath(index_path)
    elif isinstance(index_path, str):
        raw = index_path
    else:
        raise RunIndexError("index_path must be a string or PathLike")
    if not isinstance(raw, str) or not raw.strip():
        raise RunIndexError("index_path must be a non-empty path (strict opt-in)")
    if _ledger._CONTROL_CHAR_RE.search(raw):
        raise RunIndexError("index_path contains disallowed control characters")

    expanded = os.path.abspath(os.path.expanduser(raw.strip()))
    parent_raw, leaf = os.path.split(expanded)
    if not leaf or leaf in (".", ".."):
        raise RunIndexError("index_path must name a file")
    real_parent = os.path.realpath(parent_raw)
    candidate = os.path.join(real_parent, leaf)

    if os.path.lexists(candidate):
        st = os.lstat(candidate)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise RunIndexError("index_path must be a regular file, not a symlink or directory")
    elif must_exist:
        raise RunIndexError("index file does not exist")

    if _ledger._is_inside_git_work_tree(candidate):
        raise RunIndexError("index_path must not be inside a git work tree")
    return candidate


def _check_regular_or_absent(path: str, label: str) -> None:
    if os.path.lexists(path):
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise RunIndexError(f"{label} must be a regular file, not a symlink or special file")


def _ensure_private_file_mode(path: str) -> None:
    if os.path.lexists(path):
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise RunIndexError("index sidecar must be a regular file")
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.chmod(path, 0o600)


def _ensure_index_file_and_permissions(canonical_index_path: str) -> None:
    parent = os.path.dirname(canonical_index_path)
    os.makedirs(parent, exist_ok=True)
    for suffix, label in (("", "index_path"), ("-wal", "index WAL file"), ("-shm", "index SHM file")):
        _check_regular_or_absent(canonical_index_path + suffix, label)
    if not os.path.lexists(canonical_index_path):
        try:
            fd = os.open(canonical_index_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    for suffix in ("", "-wal", "-shm"):
        _ensure_private_file_mode(canonical_index_path + suffix)


def _normalize_state_dirs(state_dirs: Any) -> List[str]:
    if isinstance(state_dirs, (str, bytes, os.PathLike)):
        raise RunIndexError("state_dirs must be an iterable of directory paths, not a single path")
    if not isinstance(state_dirs, Iterable):
        raise RunIndexError("state_dirs must be an iterable of directory paths")
    seen: Dict[str, str] = {}
    for entry in state_dirs:
        if isinstance(entry, os.PathLike):
            raw = os.fspath(entry)
        elif isinstance(entry, str):
            raw = entry
        else:
            raise RunIndexError("each state_dir must be a string or PathLike")
        if not isinstance(raw, str) or not raw.strip():
            raise RunIndexError("state_dir entries must be non-empty paths")
        if _ledger._CONTROL_CHAR_RE.search(raw):
            raise RunIndexError("state_dir contains disallowed control characters")
        real_dir = os.path.realpath(os.path.abspath(os.path.expanduser(raw.strip())))
        if os.path.exists(real_dir) and not os.path.isdir(real_dir):
            raise RunIndexError("state_dir must be a directory")
        source_id = _source_id_for_state_dir(real_dir)
        seen.setdefault(source_id, real_dir)
    return [seen[sid] for sid in sorted(seen)]


def _source_id_for_state_dir(real_state_dir: str) -> str:
    ledger_path = os.path.join(real_state_dir, "ledger.jsonl")
    return hashlib.sha256(ledger_path.encode("utf-8")).hexdigest()


def derive_run_id(state_dir: Any) -> str:
    """Return a canonical, path-free ``run_id`` handle for ``state_dir``."""
    if isinstance(state_dir, os.PathLike):
        raw = os.fspath(state_dir)
    elif isinstance(state_dir, str):
        raw = state_dir
    else:
        raise RunIndexError("state_dir must be a string or PathLike")
    if not isinstance(raw, str) or not raw.strip():
        raise RunIndexError("state_dir must be a non-empty path")
    real_dir = os.path.realpath(os.path.abspath(os.path.expanduser(raw.strip())))
    digest = hashlib.sha256(real_dir.encode("utf-8")).hexdigest()[:12]
    base = os.path.basename(real_dir.rstrip(os.sep))
    cleaned = _HANDLE_SAFE_CHAR_RE.sub("-", base).strip(".-_:")
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "-")
    if not cleaned or not cleaned[0].isalnum() or _has_forbidden_text(cleaned):
        cleaned = "run"
    max_prefix = 128 - 1 - len(digest)
    candidate = f"{cleaned[:max_prefix]}:{digest}"
    try:
        _ledger._validate_scalar("run_id", candidate, "handle", None)
    except _ledger.LedgerError:
        candidate = f"run:{digest}"
        _ledger._validate_scalar("run_id", candidate, "handle", None)
    return candidate


@contextmanager
def _phase2_index_lock(canonical_index_path: str) -> Iterator[None]:
    """Serialize Phase 2 SQLite mutations across threads and processes.

    NEVER acquired while scanning per-run ledgers (Phase 1), avoiding any
    AB-BA lock inversion with per-run ``ledger.jsonl.lock``.
    """
    lock_path = canonical_index_path + ".lock"
    proc_lock = _get_process_lock(canonical_index_path)
    with proc_lock:
        os.makedirs(os.path.dirname(canonical_index_path), exist_ok=True)
        _check_regular_or_absent(lock_path, "index lock file")
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(lock_path, flags, 0o600)
        except OSError as exc:
            raise RunIndexError(f"cannot open index lock file: {exc}") from exc
        fh = None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise RunIndexError("index lock file must be a regular file")
            os.fchmod(fd, 0o600)
            fh = os.fdopen(fd, "r+b")
            fd = -1
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            if fh is not None:
                fh.close()
            elif fd >= 0:
                os.close(fd)


def _connect_writable(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=_SQLITE_TIMEOUT_S, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA busy_timeout = {_SQLITE_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA temp_store = MEMORY")
    except Exception:
        conn.close()
        raise
    return conn


def _connect_readonly(canonical_index_path: str) -> sqlite3.Connection:
    uri = f"file:{quote(canonical_index_path, safe='/')}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=_SQLITE_TIMEOUT_S, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {_SQLITE_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA query_only = ON")
        row = conn.execute(
            "SELECT value FROM index_meta WHERE key = 'schema_version'"
        ).fetchone()
        if row is None or row["value"] != _SCHEMA_VERSION:
            conn.close()
            raise RunIndexError("index metadata missing or incompatible schema_version")
        return conn
    except sqlite3.DatabaseError as exc:
        raise RunIndexError(f"index database is unreadable or corrupted: {exc}") from exc


def _ensure_schema(conn: sqlite3.Connection) -> None:
    with _immediate(conn):
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS index_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ledger_sources (
                source_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                file_dev INTEGER,
                file_ino INTEGER,
                scanned_size INTEGER NOT NULL DEFAULT 0,
                next_offset INTEGER NOT NULL DEFAULT 0,
                next_line_no INTEGER NOT NULL DEFAULT 1,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                source_id TEXT NOT NULL,
                line_no INTEGER NOT NULL,
                run_id TEXT NOT NULL,
                type TEXT NOT NULL,
                node TEXT,
                repo TEXT,
                node_type TEXT,
                attempt INTEGER,
                fence INTEGER,
                timestamp_epoch REAL,
                timestamp_iso TEXT,
                placement TEXT,
                lane TEXT,
                agent TEXT,
                model TEXT,
                launch_model TEXT,
                effort TEXT,
                family TEXT,
                risk TEXT,
                branch TEXT,
                sha TEXT,
                commit_sha TEXT,
                pr_number INTEGER,
                status TEXT,
                state TEXT,
                exit_code INTEGER,
                usage_input_tokens INTEGER,
                usage_output_tokens INTEGER,
                usage_cost_usd REAL,
                usage_duration_s REAL,
                PRIMARY KEY (source_id, line_no)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS skipped_lines (
                source_id TEXT NOT NULL,
                line_no INTEGER NOT NULL,
                run_id TEXT NOT NULL,
                byte_offset INTEGER NOT NULL,
                reason TEXT NOT NULL,
                PRIMARY KEY (source_id, line_no)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_run_id ON events (run_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_type_status ON events (type, status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_repo_commit ON events (repo, commit_sha)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_branch ON events (branch)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_skipped_run_id ON skipped_lines (run_id)")
        conn.execute(
            "INSERT INTO index_meta (key, value) VALUES ('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_SCHEMA_VERSION,),
        )
        conn.execute(
            "INSERT INTO index_meta (key, value) VALUES ('stage', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        conn.execute("COMMIT")


def _load_watermarks_from_conn(conn: sqlite3.Connection) -> Dict[str, _SourceWatermark]:
    rows = conn.execute(
        "SELECT source_id, run_id, file_dev, file_ino, scanned_size, next_offset, next_line_no "
        "FROM ledger_sources"
    ).fetchall()
    return {
        row["source_id"]: _SourceWatermark(
            source_id=row["source_id"],
            run_id=row["run_id"],
            file_dev=row["file_dev"],
            file_ino=row["file_ino"],
            scanned_size=int(row["scanned_size"]),
            next_offset=int(row["next_offset"]),
            next_line_no=int(row["next_line_no"]),
        )
        for row in rows
    }


def _read_existing_watermarks(canonical_index_path: str) -> Dict[str, _SourceWatermark]:
    if not os.path.lexists(canonical_index_path):
        return {}
    try:
        conn = _connect_readonly(canonical_index_path)
    except RunIndexError:
        return {}
    try:
        return _load_watermarks_from_conn(conn)
    finally:
        conn.close()


def _project_event(
    obj: Mapping[str, Any],
    *,
    source_id: str,
    line_no: int,
    run_id: str,
) -> Tuple[Optional[_ProjectedRow], Optional[str]]:
    """Project one parsed JSON object against the Stage 1 whitelist.

    Returns ``(row, None)`` for a projected event, ``(None, None)`` for a valid
    ledger event type outside Stage 1's projected subset, or
    ``(None, skip_reason)`` for an invalid/rejected event.
    """
    raw_type = obj.get("type")
    if not isinstance(raw_type, str) or not raw_type:
        return None, "missing_or_invalid_type"
    if raw_type not in _ledger.EVENT_TYPES:
        return None, "unknown_event_type"
    if raw_type not in PROJECTED_EVENT_TYPES:
        return None, None

    projected: Dict[str, Any] = {}
    for key in PROJECTED_FIELDS:
        if key not in obj or key == "usage":
            continue
        val = obj[key]
        kind, param = PROJECTED_FIELD_SCHEMAS[key]
        try:
            _ledger._validate_scalar(key, val, kind, param)
        except _ledger.LedgerError as exc:
            msg = str(exc)
            if "sensitive value" in msg or "control character" in msg:
                return None, "sensitive_value_rejected"
            return None, "invalid_field_schema"
        if isinstance(val, str) and _has_forbidden_text(val):
            return None, "sensitive_value_rejected"
        projected[key] = val

    # Strict format checks beyond ledger._FIELD_SCHEMAS (Round 2 MEDIUM 3).
    if "repo" in projected and not _is_strict_repo(projected["repo"]):
        return None, "invalid_field_format"
    if "branch" in projected and not _accept._is_valid_branch_name(projected["branch"]):
        return None, "invalid_field_format"
    for sha_key in ("sha", "commit"):
        if sha_key in projected:
            try:
                _ledger._validate_scalar(sha_key, projected[sha_key], "git_sha", None)
            except _ledger.LedgerError:
                return None, "invalid_field_format"
    if "launch_model" in projected:
        if not _types.valid_launch_model(projected["launch_model"], projected.get("model")):
            return None, "invalid_field_format"

    ts_epoch: Optional[float] = None
    ts_iso: Optional[str] = None
    if "timestamp" in projected:
        parsed_ts = _export._parse_timestamp(projected["timestamp"])
        if parsed_ts is None:
            return None, "invalid_timestamp"
        ts_epoch = float(parsed_ts.timestamp())
        ts_iso = _export._format_utc(parsed_ts)

    usage_vals: Dict[str, Any] = {
        "input_tokens": None,
        "output_tokens": None,
        "cost_usd": None,
        "duration_s": None,
    }
    if "usage" in obj:
        raw_usage = obj["usage"]
        if not isinstance(raw_usage, dict) or not raw_usage:
            return None, "invalid_usage"
        # Silently omit usage.source and any non-whitelisted subkeys (§3 / R1 MEDIUM 5).
        for ukey, (ukind, uparam) in PROJECTED_USAGE_SCHEMAS.items():
            if ukey not in raw_usage:
                continue
            uval = raw_usage[ukey]
            try:
                _ledger._validate_scalar(f"usage.{ukey}", uval, ukind, uparam)
            except _ledger.LedgerError:
                return None, "invalid_usage"
            usage_vals[ukey] = float(uval) if ukind == "nonneg_num" else int(uval)

    # Placement/lane normalization (Round 2 LOW 2):
    # Only normalize local lane values from exec_local.LOCAL_LANES; preserve
    # explicit placement + lane on remote / cursor_cloud events.
    raw_placement: Optional[str] = projected.get("placement")
    raw_lane: Optional[str] = projected.get("lane")
    if raw_lane is not None:
        norm_placement = "local" if raw_placement in _exec_local.LOCAL_LANES else raw_placement
        norm_lane: Optional[str] = raw_lane
    elif raw_placement in _exec_local.LOCAL_LANES:
        norm_placement = "local"
        norm_lane = raw_placement
    else:
        norm_placement = raw_placement
        norm_lane = None

    row = _ProjectedRow(
        source_id=source_id,
        line_no=line_no,
        run_id=run_id,
        event_type=projected["type"],
        node=projected.get("node"),
        repo=projected.get("repo"),
        node_type=projected.get("node_type"),
        attempt=projected.get("attempt"),
        fence=projected.get("fence"),
        timestamp_epoch=ts_epoch,
        timestamp_iso=ts_iso,
        placement=norm_placement,
        lane=norm_lane,
        agent=projected.get("agent"),
        model=projected.get("model"),
        launch_model=projected.get("launch_model"),
        effort=projected.get("effort"),
        family=projected.get("family"),
        risk=projected.get("risk"),
        branch=projected.get("branch"),
        sha=projected.get("sha"),
        commit_sha=projected.get("commit"),
        pr_number=projected.get("pr_number"),
        status=projected.get("status"),
        state=projected.get("state"),
        exit_code=projected.get("exit_code"),
        usage_input_tokens=usage_vals["input_tokens"],
        usage_output_tokens=usage_vals["output_tokens"],
        usage_cost_usd=usage_vals["cost_usd"],
        usage_duration_s=usage_vals["duration_s"],
    )
    return row, None


@contextmanager
def _shared_ledger_lock_readonly(lock_path: str) -> Iterator[None]:
    """Acquire shared flock on an existing regular ledger.jsonl.lock without ever creating it."""
    try:
        fd = _export._open_regular_readonly(lock_path)
    except _ledger.LedgerError as exc:
        raise RunIndexError(f"invalid ledger lock file: {exc}") from exc
    if fd is None:
        yield
        return
    fh = None
    try:
        fh = os.fdopen(fd, "rb")
        fd = -1
        fcntl.flock(fh.fileno(), fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        if fh is not None:
            fh.close()
        elif fd >= 0:
            os.close(fd)


def _scan_single_state_dir(
    real_state_dir: str,
    watermark: Optional[_SourceWatermark],
    *,
    full_scan: bool,
) -> _SourceScanResult:
    """Phase 1: Read-only scan of one state_dir/ledger.jsonl with NO index lock held."""
    source_id = _source_id_for_state_dir(real_state_dir)
    run_id = derive_run_id(real_state_dir)
    ledger_path = os.path.join(real_state_dir, "ledger.jsonl")
    lock_path = ledger_path + ".lock"

    if not os.path.exists(real_state_dir):
        return _absent_ledger_scan(
            source_id,
            run_id,
            real_state_dir,
            full_reset=full_scan or (watermark is not None and watermark.scanned_size > 0),
        )

    with _shared_ledger_lock_readonly(lock_path):
        try:
            fd = _export._open_regular_readonly(ledger_path)
        except _ledger.LedgerError as exc:
            raise RunIndexError(f"invalid ledger file: {exc}") from exc
        if fd is None:
            return _SourceScanResult(
                source_id=source_id,
                run_id=run_id,
                state_dir=real_state_dir,
                file_dev=None,
                file_ino=None,
                scanned_size=0,
                scan_start_offset=0,
                next_offset=0,
                next_line_no=1,
                full_reset=full_scan or (watermark is not None and watermark.scanned_size > 0),
                events=(),
                skipped=(),
                cleared_skip_lines=(),
            )
        fh = None
        try:
            st = os.fstat(fd)
            file_dev = int(st.st_dev)
            file_ino = int(st.st_ino)
            file_size = int(st.st_size)

            same_file = (
                not full_scan
                and watermark is not None
                and watermark.file_dev == file_dev
                and watermark.file_ino == file_ino
                and file_size >= watermark.scanned_size
                and watermark.next_offset <= file_size
            )
            if same_file and watermark is not None and file_size == watermark.scanned_size:
                # Fast path: file unchanged since last scan.
                return _SourceScanResult(
                    source_id=source_id,
                    run_id=run_id,
                    state_dir=real_state_dir,
                    file_dev=file_dev,
                    file_ino=file_ino,
                    scanned_size=file_size,
                    scan_start_offset=watermark.next_offset,
                    next_offset=watermark.next_offset,
                    next_line_no=watermark.next_line_no,
                    full_reset=False,
                    events=(),
                    skipped=(),
                    cleared_skip_lines=(),
                )

            if same_file and watermark is not None:
                start_offset = watermark.next_offset
                start_line_no = watermark.next_line_no
                full_reset = False
            else:
                start_offset = 0
                start_line_no = 1
                full_reset = True

            fh = os.fdopen(fd, "rb")
            fd = -1
            if start_offset > 0:
                fh.seek(start_offset)
            data = fh.read()
        finally:
            if fh is not None:
                fh.close()
            elif fd >= 0:
                os.close(fd)

    # Actual bytes read determine the exact scanned_size we observed under LOCK_SH.
    observed_end = start_offset + len(data)
    events: List[_ProjectedRow] = []
    skipped: List[_SkippedRow] = []
    cleared_skip_lines: List[int] = []

    pos = 0
    line_no = start_line_no
    next_offset = start_offset
    next_line_no = start_line_no
    data_len = len(data)

    while pos < data_len:
        nl = data.find(b"\n", pos)
        line_byte_offset = start_offset + pos
        if nl == -1:
            trailing = data[pos:]
            if trailing:
                # Trailing incomplete line without newline: skip with closed-set
                # reason and keep next_offset at line_byte_offset so if the line
                # is later completed, incremental update resumes cleanly.
                skipped.append(
                    _skip_row(source_id, line_no, run_id, line_byte_offset, "truncated_line")
                )
            next_offset = line_byte_offset
            next_line_no = line_no
            break

        raw_line = data[pos:nl]
        pos = nl + 1
        next_offset = start_offset + pos
        next_line_no = line_no + 1

        try:
            text = raw_line.decode("utf-8")
        except UnicodeDecodeError:
            skipped.append(_skip_row(source_id, line_no, run_id, line_byte_offset, "invalid_utf8"))
            line_no += 1
            continue

        stripped = text.strip()
        if not stripped:
            cleared_skip_lines.append(line_no)
            line_no += 1
            continue

        try:
            parsed = json.loads(stripped, parse_constant=_reject_json_constant)
        except ValueError:
            skipped.append(_skip_row(source_id, line_no, run_id, line_byte_offset, "malformed_json"))
            line_no += 1
            continue

        if not isinstance(parsed, dict):
            skipped.append(_skip_row(source_id, line_no, run_id, line_byte_offset, "non_object_json"))
            line_no += 1
            continue

        row, skip_reason = _project_event(
            parsed,
            source_id=source_id,
            line_no=line_no,
            run_id=run_id,
        )
        if skip_reason is not None:
            skipped.append(_skip_row(source_id, line_no, run_id, line_byte_offset, skip_reason))
        else:
            cleared_skip_lines.append(line_no)
            if row is not None:
                events.append(row)
        line_no += 1

    return _SourceScanResult(
        source_id=source_id,
        run_id=run_id,
        state_dir=real_state_dir,
        file_dev=file_dev,
        file_ino=file_ino,
        scanned_size=observed_end,
        scan_start_offset=start_offset,
        next_offset=next_offset,
        next_line_no=next_line_no,
        full_reset=full_reset,
        events=tuple(events),
        skipped=tuple(skipped),
        cleared_skip_lines=tuple(cleared_skip_lines),
    )


# SQL names in _ProjectedRow / astuple order. "type" is the column for event_type.
_EVENT_INSERT_COLS: Tuple[str, ...] = (
    "source_id", "line_no", "run_id", "type", "node", "repo", "node_type",
    "attempt", "fence", "timestamp_epoch", "timestamp_iso", "placement", "lane",
    "agent", "model", "launch_model", "effort", "family", "risk", "branch", "sha",
    "commit_sha", "pr_number", "status", "state", "exit_code",
    "usage_input_tokens", "usage_output_tokens", "usage_cost_usd", "usage_duration_s",
)
if len(_EVENT_INSERT_COLS) != len(_ProjectedRow.__dataclass_fields__):
    raise RuntimeError("event insert columns must match _ProjectedRow field order")
_EVENT_UPDATE_COLS: Tuple[str, ...] = _EVENT_INSERT_COLS[2:]
_EVENT_INSERT_SQL = (
    "INSERT INTO events ("
    + ", ".join(_EVENT_INSERT_COLS)
    + ") VALUES ("
    + ", ".join("?" for _ in _EVENT_INSERT_COLS)
    + ") ON CONFLICT(source_id, line_no) DO UPDATE SET "
    + ", ".join(f"{col} = excluded.{col}" for col in _EVENT_UPDATE_COLS)
)


def _insert_event_rows(conn: sqlite3.Connection, rows: Sequence[_ProjectedRow]) -> None:
    if not rows:
        return
    conn.executemany(_EVENT_INSERT_SQL, [astuple(r) for r in rows])


_SKIP_INSERT_SQL = (
    "INSERT INTO skipped_lines (source_id, line_no, run_id, byte_offset, reason) "
    "VALUES (?, ?, ?, ?, ?) "
    "ON CONFLICT(source_id, line_no) DO UPDATE SET "
    "run_id = excluded.run_id, byte_offset = excluded.byte_offset, reason = excluded.reason"
)


def _insert_skipped_rows(conn: sqlite3.Connection, rows: Sequence[_SkippedRow]) -> None:
    if not rows:
        return
    conn.executemany(_SKIP_INSERT_SQL, [astuple(r) for r in rows])


def _upsert_source_watermark(conn: sqlite3.Connection, scan: _SourceScanResult, now_ts: float) -> None:
    conn.execute(
        """
        INSERT INTO ledger_sources (
            source_id, run_id, file_dev, file_ino, scanned_size, next_offset,
            next_line_no, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_id) DO UPDATE SET
            run_id = excluded.run_id,
            file_dev = excluded.file_dev,
            file_ino = excluded.file_ino,
            scanned_size = excluded.scanned_size,
            next_offset = excluded.next_offset,
            next_line_no = excluded.next_line_no,
            updated_at = excluded.updated_at
        """,
        (
            scan.source_id,
            scan.run_id,
            scan.file_dev,
            scan.file_ino,
            scan.scanned_size,
            scan.next_offset,
            scan.next_line_no,
            now_ts,
        ),
    )


def _is_stale_against_stored(
    scan: _SourceScanResult,
    stored: Optional[_SourceWatermark],
    *,
    is_rebuild: bool,
) -> bool:
    """Return True if SQLite already has a strictly newer scan for the same ledger file."""
    if stored is None:
        return False
    ledger_path = os.path.join(scan.state_dir, "ledger.jsonl")
    if scan.file_dev is None:
        if stored.file_dev is not None and stored.scanned_size > 0 and os.path.lexists(ledger_path):
            return True
        return False
    same_inode = (
        scan.file_ino is not None
        and stored.file_dev == scan.file_dev
        and stored.file_ino == scan.file_ino
    )
    if not same_inode:
        if stored.file_dev is not None and stored.file_ino is not None:
            try:
                cur_st = os.lstat(ledger_path)
            except OSError:
                return False
            if int(cur_st.st_dev) == stored.file_dev and int(cur_st.st_ino) == stored.file_ino:
                return True
        return False
    if stored.scanned_size > scan.scanned_size:
        return True
    if not is_rebuild and not scan.full_reset and stored.next_offset != scan.scan_start_offset:
        return True
    return False


def _summarize_scans(mode: str, scans: Sequence[_SourceScanResult]) -> Dict[str, Any]:
    reasons: Dict[str, int] = {}
    events_inserted = 0
    lines_skipped = 0
    for scan in scans:
        events_inserted += len(scan.events)
        for skipped in scan.skipped:
            lines_skipped += 1
            reasons[skipped.reason] = reasons.get(skipped.reason, 0) + 1
    return {
        "mode": mode,
        "sources_scanned": len(scans),
        "events_inserted": events_inserted,
        "lines_skipped": lines_skipped,
        "skipped_reasons": {k: reasons[k] for k in sorted(reasons)},
    }


def _replace_corrupt_database(
    canonical_index_path: str,
    scans: Sequence[_SourceScanResult],
) -> None:
    """Recover an unreadable/corrupt SQLite file via atomic temp-file replacement."""
    tmp_path = f"{canonical_index_path}.rebuild.{os.getpid()}.{threading.get_ident()}.tmp"
    for suffix in ("", "-wal", "-shm"):
        p = tmp_path + suffix
        if os.path.lexists(p):
            os.unlink(p)
    try:
        fd = os.open(tmp_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(fd)
        conn = _connect_writable(tmp_path)
        try:
            _ensure_schema(conn)
            now_ts = time.time()
            with _immediate(conn):
                for scan in scans:
                    _insert_event_rows(conn, scan.events)
                    _insert_skipped_rows(conn, scan.skipped)
                    _upsert_source_watermark(conn, scan, now_ts)
                _fire_hook("before_commit", {"mode": "rebuild_replace", "index_path": canonical_index_path})
                conn.execute("COMMIT")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        for suffix in ("-wal", "-shm"):
            side = canonical_index_path + suffix
            if os.path.lexists(side):
                _check_regular_or_absent(side, "index sidecar")
                os.unlink(side)
            tmp_side = tmp_path + suffix
            if os.path.lexists(tmp_side):
                os.unlink(tmp_side)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, canonical_index_path)
        # Re-open once to ensure WAL sidecars exist with 0o600 permissions.
        verify_conn = _connect_writable(canonical_index_path)
        verify_conn.close()
        _ensure_index_file_and_permissions(canonical_index_path)
    finally:
        for suffix in ("", "-wal", "-shm"):
            p = tmp_path + suffix
            if os.path.lexists(p):
                try:
                    os.unlink(p)
                except OSError:
                    pass


def update_index(index_path: Any, state_dirs: Sequence[Any]) -> Dict[str, Any]:
    """Incrementally update the SQLite WAL shadow index from ``state_dirs``.

    Reads per-run ``ledger.jsonl`` files read-only without holding any index
    lock (Phase 1), then applies projected rows inside a serialized SQLite
    ``BEGIN IMMEDIATE`` transaction with monotonic watermark checks (Phase 2).
    """
    canonical_index_path = _resolve_index_path(index_path, must_exist=False)
    dirs = _normalize_state_dirs(state_dirs)

    watermarks = _read_existing_watermarks(canonical_index_path)
    for _attempt in range(_MAX_CAS_RETRIES):
        # Phase 1: Scan all ledgers read-only with NO index lock held.
        scans = [
            _scan_single_state_dir(
                d,
                watermarks.get(_source_id_for_state_dir(d)),
                full_scan=False,
            )
            for d in dirs
        ]
        _fire_hook(
            "after_phase1_scan",
            {"mode": "update", "index_path": canonical_index_path, "scans": scans},
        )

        # Phase 2: Acquire index lock + SQLite BEGIN IMMEDIATE transaction.
        retry_watermarks: Optional[Dict[str, _SourceWatermark]] = None
        with _phase2_index_lock(canonical_index_path):
            _ensure_index_file_and_permissions(canonical_index_path)
            try:
                conn = _connect_writable(canonical_index_path)
            except sqlite3.DatabaseError as exc:
                raise RunIndexError(
                    f"index database is unreadable; run rebuild_index: {exc}"
                ) from exc
            try:
                _ensure_schema(conn)
                now_ts = time.time()
                with _immediate(conn):
                    stored_map = _load_watermarks_from_conn(conn)
                    if any(
                        _is_stale_against_stored(scan, stored_map.get(scan.source_id), is_rebuild=False)
                        for scan in scans
                    ):
                        conn.execute("ROLLBACK")
                        retry_watermarks = stored_map
                    else:
                        for idx, scan in enumerate(scans):
                            stored = stored_map.get(scan.source_id)
                            if scan.full_reset:
                                conn.execute(
                                    "DELETE FROM events WHERE source_id = ?",
                                    (scan.source_id,),
                                )
                                conn.execute(
                                    "DELETE FROM skipped_lines WHERE source_id = ?",
                                    (scan.source_id,),
                                )
                            elif scan.cleared_skip_lines:
                                conn.executemany(
                                    "DELETE FROM skipped_lines WHERE source_id = ? AND line_no = ?",
                                    [(scan.source_id, ln) for ln in scan.cleared_skip_lines],
                                )
                            _insert_event_rows(conn, scan.events)
                            _insert_skipped_rows(conn, scan.skipped)
                            should_update_wm = (
                                stored is None
                                or scan.full_reset
                                or stored.file_dev != scan.file_dev
                                or stored.file_ino != scan.file_ino
                                or scan.scanned_size > stored.scanned_size
                                or scan.next_offset != stored.next_offset
                            )
                            if should_update_wm:
                                _upsert_source_watermark(conn, scan, now_ts)
                            _note_partial("update", canonical_index_path, idx, scans, scan)
                        _fire_hook(
                            "before_commit",
                            {"mode": "update", "index_path": canonical_index_path},
                        )
                        conn.execute("COMMIT")
            except sqlite3.DatabaseError as exc:
                raise RunIndexError(
                    f"index database error during update; run rebuild_index: {exc}"
                ) from exc
            finally:
                conn.close()
            _ensure_index_file_and_permissions(canonical_index_path)

        if retry_watermarks is None:
            return _summarize_scans("update", scans)
        watermarks = retry_watermarks

    raise RunIndexError("update_index exceeded concurrent retry limit")


def rebuild_index(index_path: Any, state_dirs: Sequence[Any]) -> Dict[str, Any]:
    """Perform a full, idempotent rebuild of the SQLite WAL index from ``state_dirs``.

    Preserves Round 2 HIGH 1 safety: Phase 1 reads ledgers without holding any
    index lock, and Phase 2 verifies inside ``BEGIN IMMEDIATE`` that no
    concurrent updater committed a strictly higher offset for any scanned
    ledger before replacing index rows. If a concurrent updater moved ahead,
    ``rebuild_index`` rolls back, re-scans outside the index lock, and retries.
    If the existing SQLite file itself is corrupted, recovers via atomic
    temp-file replacement under the Phase 2 lock.
    """
    canonical_index_path = _resolve_index_path(index_path, must_exist=False)
    dirs = _normalize_state_dirs(state_dirs)

    for _attempt in range(_MAX_CAS_RETRIES):
        # Phase 1: Full read-only scan from byte offset 0 with NO index lock held.
        scans = [_scan_single_state_dir(d, None, full_scan=True) for d in dirs]
        _fire_hook(
            "after_phase1_scan",
            {"mode": "rebuild", "index_path": canonical_index_path, "scans": scans},
        )

        # Phase 2: Transactional replacement with monotonic CAS guard.
        stale_detected = False
        with _phase2_index_lock(canonical_index_path):
            _ensure_index_file_and_permissions(canonical_index_path)
            corrupt_db = False
            conn: Optional[sqlite3.Connection] = None
            try:
                conn = _connect_writable(canonical_index_path)
                qc = conn.execute("PRAGMA quick_check").fetchone()
                if qc is None or qc[0] != "ok":
                    corrupt_db = True
                else:
                    _ensure_schema(conn)
            except sqlite3.DatabaseError:
                corrupt_db = True
                if conn is not None:
                    conn.close()
                    conn = None

            if corrupt_db:
                if conn is not None:
                    conn.close()
                _replace_corrupt_database(canonical_index_path, scans)
                return _summarize_scans("rebuild", scans)

            assert conn is not None
            try:
                now_ts = time.time()
                with _immediate(conn):
                    stored_map = _load_watermarks_from_conn(conn)
                    if any(
                        _is_stale_against_stored(scan, stored_map.get(scan.source_id), is_rebuild=True)
                        for scan in scans
                    ):
                        conn.execute("ROLLBACK")
                        stale_detected = True
                    else:
                        conn.execute("DELETE FROM events")
                        conn.execute("DELETE FROM skipped_lines")
                        conn.execute("DELETE FROM ledger_sources")
                        for idx, scan in enumerate(scans):
                            _insert_event_rows(conn, scan.events)
                            _insert_skipped_rows(conn, scan.skipped)
                            _upsert_source_watermark(conn, scan, now_ts)
                            _note_partial("rebuild", canonical_index_path, idx, scans, scan)
                        _fire_hook(
                            "before_commit",
                            {"mode": "rebuild", "index_path": canonical_index_path},
                        )
                        conn.execute("COMMIT")
            except sqlite3.DatabaseError:
                conn.close()
                _replace_corrupt_database(canonical_index_path, scans)
                return _summarize_scans("rebuild", scans)
            else:
                conn.close()
            _ensure_index_file_and_permissions(canonical_index_path)

        if not stale_detected:
            return _summarize_scans("rebuild", scans)

    raise RunIndexError("rebuild_index exceeded concurrent retry limit")

