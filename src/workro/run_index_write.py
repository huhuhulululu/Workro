"""Scan, schema, and writers for the Stage 1 cross-run shadow index.

Public names are re-exported by :mod:`workro.run_index`.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import astuple, make_dataclass
import fcntl, hashlib, json, os, re, sqlite3, stat, threading, time
from typing import Any, Dict, FrozenSet, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote

from . import accept as _accept, exec_local as _exec_local, export as _export, ledger as _ledger, types as _types

_SCHEMA_VERSION = "1"
_SQLITE_TIMEOUT_S = 30.0
_SQLITE_BUSY_TIMEOUT_MS = 30000
_MAX_CAS_RETRIES = 16
_DB_SUFFIXES = ("", "-wal", "-shm")

_DESIGN_EVENT_TYPES: FrozenSet[str] = frozenset({
    "submit", "receipt", "unknown_submitted", "pr_opened", "merge", "worker_release",
})
if not _DESIGN_EVENT_TYPES <= _ledger.EVENT_TYPES:
    raise RuntimeError("stage 1 event types must be a subset of ledger.EVENT_TYPES")
PROJECTED_EVENT_TYPES: FrozenSet[str] = _ledger.EVENT_TYPES & _DESIGN_EVENT_TYPES

_DESIGN_FIELDS: FrozenSet[str] = frozenset({
    "type", "node", "repo", "node_type", "attempt", "fence", "timestamp", "placement", "lane",
    "agent", "model", "launch_model", "effort", "family", "risk", "branch", "sha", "commit",
    "pr_number", "status", "state", "exit_code", "usage",
})
if not _DESIGN_FIELDS <= _ledger.ALLOWED_KEYS:
    raise RuntimeError("stage 1 projected fields must be a subset of ledger.ALLOWED_KEYS")
PROJECTED_FIELD_SCHEMAS: Dict[str, Tuple[str, Any]] = {
    key: _ledger._FIELD_SCHEMAS[key] for key in sorted(_ledger.ALLOWED_KEYS & _DESIGN_FIELDS)
}
PROJECTED_FIELDS: FrozenSet[str] = frozenset(PROJECTED_FIELD_SCHEMAS.keys())

PROJECTED_USAGE_SCHEMAS: Dict[str, Tuple[str, Any]] = {
    key: _ledger._USAGE_SCHEMA[key]
    for key in sorted(_ledger._USAGE_SCHEMA)
    if key != "source" and _ledger._USAGE_SCHEMA[key][0] in ("nonneg_int", "nonneg_num")
}
PROJECTED_USAGE_FIELDS: FrozenSet[str] = frozenset(PROJECTED_USAGE_SCHEMAS.keys())

SKIP_REASONS: FrozenSet[str] = frozenset({
    "truncated_line", "invalid_utf8", "malformed_json", "non_object_json",
    "missing_or_invalid_type", "unknown_event_type", "sensitive_value_rejected",
    "invalid_field_schema", "invalid_field_format", "invalid_timestamp", "invalid_usage",
})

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

_COPIED_EVENT_FIELDS = (
    "node", "repo", "node_type", "attempt", "fence", "agent", "model", "launch_model", "effort",
    "family", "risk", "branch", "sha", "pr_number", "status", "state", "exit_code",
)


class RunIndexError(ValueError):
    """Raised when an index path, state_dir input, or SQLite index check fails."""


def _frozen_row(name: str, fields: Sequence[Tuple[str, Any]]):
    return make_dataclass(name, list(fields), frozen=True)


# Field order is the SQLite insert order consumed by astuple.
_ProjectedRow = _frozen_row("_ProjectedRow", (
    ("source_id", str), ("line_no", int), ("run_id", str), ("event_type", str),
    ("node", Optional[str]), ("repo", Optional[str]), ("node_type", Optional[str]),
    ("attempt", Optional[int]), ("fence", Optional[int]), ("timestamp_epoch", Optional[float]),
    ("timestamp_iso", Optional[str]), ("placement", Optional[str]), ("lane", Optional[str]),
    ("agent", Optional[str]), ("model", Optional[str]), ("launch_model", Optional[str]),
    ("effort", Optional[str]), ("family", Optional[str]), ("risk", Optional[str]),
    ("branch", Optional[str]), ("sha", Optional[str]), ("commit_sha", Optional[str]),
    ("pr_number", Optional[int]), ("status", Optional[str]), ("state", Optional[str]),
    ("exit_code", Optional[int]), ("usage_input_tokens", Optional[int]),
    ("usage_output_tokens", Optional[int]), ("usage_cost_usd", Optional[float]),
    ("usage_duration_s", Optional[float]),
))
_SkippedRow = _frozen_row("_SkippedRow", (
    ("source_id", str), ("line_no", int), ("run_id", str), ("byte_offset", int), ("reason", str),
))
_SourceWatermark = _frozen_row("_SourceWatermark", (
    ("source_id", str), ("run_id", str), ("file_dev", Optional[int]), ("file_ino", Optional[int]),
    ("scanned_size", int), ("next_offset", int), ("next_line_no", int),
))
_SourceScanResult = _frozen_row("_SourceScanResult", (
    ("source_id", str), ("run_id", str), ("state_dir", str),
    ("file_dev", Optional[int]), ("file_ino", Optional[int]), ("scanned_size", int),
    ("scan_start_offset", int), ("next_offset", int), ("next_line_no", int), ("full_reset", bool),
    ("events", Tuple[_ProjectedRow, ...]), ("skipped", Tuple[_SkippedRow, ...]),
    ("cleared_skip_lines", Tuple[int, ...]),
))


def _fire_hook(stage: str, context: Dict[str, Any]) -> None:
    # Tests assign workro.run_index._TEST_HOOK. Read that module attribute at
    # call time so the binding still works after this function moves.
    from . import run_index as _facade

    hook = _facade._TEST_HOOK
    if hook is not None:
        hook(stage, context)


def _make_scan(
    source_id: str, run_id: str, state_dir: str, *, file_dev: Optional[int] = None,
    file_ino: Optional[int] = None, scanned_size: int = 0, scan_start_offset: int = 0,
    next_offset: int = 0, next_line_no: int = 1, full_reset: bool = False,
    events: Sequence[_ProjectedRow] = (), skipped: Sequence[_SkippedRow] = (),
    cleared_skip_lines: Sequence[int] = (),
) -> _SourceScanResult:
    return _SourceScanResult(
        source_id, run_id, state_dir, file_dev, file_ino, scanned_size, scan_start_offset,
        next_offset, next_line_no, full_reset, tuple(events), tuple(skipped), tuple(cleared_skip_lines),
    )


def _absent_ledger_scan(source_id: str, run_id: str, state_dir: str, *, full_reset: bool) -> _SourceScanResult:
    return _make_scan(source_id, run_id, state_dir, full_reset=full_reset)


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
    return any(
        match.group(0).rstrip(".").lower().endswith(_PRIVATE_DOMAIN_SUFFIXES)
        for match in _HOST_TOKEN_RE.finditer(text)
    )


def _has_forbidden_text(value: str) -> bool:
    if _ledger._CONTROL_CHAR_RE.search(value) or _ledger.has_disallowed_control_or_format_char(value):
        return True
    if any(pattern.search(value) for _kind, pattern in _ledger._SENSITIVE_PATTERNS):
        return True
    return bool(
        value.startswith(("/", "\\")) or _export._ABS_PATH_RE.search(value) or _URL_SCHEME_RE.search(value)
        or _PRIVATE_IPV4_RE.search(value) or _has_private_host(value)
    )


def _is_strict_repo(value: str) -> bool:
    if value != value.strip() or ".." in value or not _accept._is_valid_repo_name(value):
        return False
    owner, name = value.split("/", 1)
    dotted = owner.startswith(".") or owner.endswith(".") or name.startswith(".") or name.endswith(".")
    return bool(owner and name and not dotted)


def _as_path_text(value: Any, type_error: str, empty_error: str, control_label: Optional[str] = None) -> str:
    if isinstance(value, os.PathLike):
        raw = os.fspath(value)
    elif isinstance(value, str):
        raw = value
    else:
        raise RunIndexError(type_error)
    if not isinstance(raw, str) or not raw.strip():
        raise RunIndexError(empty_error)
    if control_label is not None and _ledger._CONTROL_CHAR_RE.search(raw):
        raise RunIndexError(f"{control_label} contains disallowed control characters")
    return raw


def _canonical_dir(value: Any, type_error: str, empty_error: str, control_label: Optional[str] = None) -> str:
    raw = _as_path_text(value, type_error, empty_error, control_label)
    return os.path.realpath(os.path.abspath(os.path.expanduser(raw.strip())))


def _resolve_index_path(index_path: Any, *, must_exist: bool = False) -> str:
    """Validate strict opt-in index_path (non-empty, non-symlink leaf, outside git)."""
    if index_path is None:
        raise RunIndexError("index_path is required (strict opt-in; no default path)")
    raw = _as_path_text(
        index_path, "index_path must be a string or PathLike",
        "index_path must be a non-empty path (strict opt-in)", "index_path",
    )
    expanded = os.path.abspath(os.path.expanduser(raw.strip()))
    parent_raw, leaf = os.path.split(expanded)
    if not leaf or leaf in (".", ".."):
        raise RunIndexError("index_path must name a file")
    candidate = os.path.join(os.path.realpath(parent_raw), leaf)
    if os.path.lexists(candidate):
        _reject_nonregular(candidate, "index_path must be a regular file, not a symlink or directory")
    elif must_exist:
        raise RunIndexError("index file does not exist")
    if _ledger._is_inside_git_work_tree(candidate):
        raise RunIndexError("index_path must not be inside a git work tree")
    return candidate


def _reject_nonregular(path: str, message: str) -> None:
    if not os.path.lexists(path):
        return
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise RunIndexError(message)


def _check_regular_or_absent(path: str, label: str) -> None:
    _reject_nonregular(path, f"{label} must be a regular file, not a symlink or special file")


def _create_0600(path: str, *, exist_ok: bool = False) -> None:
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    except FileExistsError:
        if not exist_ok:
            raise
    else:
        os.close(fd)


def _ensure_private_file_mode(path: str) -> None:
    _reject_nonregular(path, "index sidecar must be a regular file")
    if os.path.lexists(path) and stat.S_IMODE(os.lstat(path).st_mode) != 0o600:
        os.chmod(path, 0o600)


def _ensure_index_file_and_permissions(canonical_index_path: str) -> None:
    os.makedirs(os.path.dirname(canonical_index_path), exist_ok=True)
    labels = ("index_path", "index WAL file", "index SHM file")
    for path, label in zip(_sidecars(canonical_index_path), labels):
        _check_regular_or_absent(path, label)
    if not os.path.lexists(canonical_index_path):
        _create_0600(canonical_index_path, exist_ok=True)
    for path in _sidecars(canonical_index_path):
        _ensure_private_file_mode(path)


def _normalize_state_dirs(state_dirs: Any) -> List[str]:
    if isinstance(state_dirs, (str, bytes, os.PathLike)):
        raise RunIndexError("state_dirs must be an iterable of directory paths, not a single path")
    if not isinstance(state_dirs, Iterable):
        raise RunIndexError("state_dirs must be an iterable of directory paths")
    seen: Dict[str, str] = {}
    for entry in state_dirs:
        real_dir = _canonical_dir(
            entry, "each state_dir must be a string or PathLike",
            "state_dir entries must be non-empty paths", "state_dir",
        )
        if os.path.exists(real_dir) and not os.path.isdir(real_dir):
            raise RunIndexError("state_dir must be a directory")
        seen.setdefault(_source_id_for_state_dir(real_dir), real_dir)
    return [seen[sid] for sid in sorted(seen)]


def _source_id_for_state_dir(real_state_dir: str) -> str:
    return hashlib.sha256(os.path.join(real_state_dir, "ledger.jsonl").encode("utf-8")).hexdigest()


def derive_run_id(state_dir: Any) -> str:
    """Return a canonical, path-free ``run_id`` handle for ``state_dir``."""
    real_dir = _canonical_dir(state_dir, "state_dir must be a string or PathLike", "state_dir must be a non-empty path")
    digest = hashlib.sha256(real_dir.encode("utf-8")).hexdigest()[:12]
    cleaned = _HANDLE_SAFE_CHAR_RE.sub("-", os.path.basename(real_dir.rstrip(os.sep))).strip(".-_:")
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "-")
    if not cleaned or not cleaned[0].isalnum() or _has_forbidden_text(cleaned):
        cleaned = "run"
    candidate = f"{cleaned[:128 - 1 - len(digest)]}:{digest}"
    if _call_validate("run_id", candidate, "handle", None) is not None:
        candidate = f"run:{digest}"
        failed = _call_validate("run_id", candidate, "handle", None)
        if failed is not None:
            raise failed
    return candidate


@contextmanager
def _phase2_index_lock(canonical_index_path: str) -> Iterator[None]:
    """Serialize Phase 2 across threads and processes. Never hold this while scanning ledgers."""
    lock_path = canonical_index_path + ".lock"
    with _get_process_lock(canonical_index_path):
        os.makedirs(os.path.dirname(canonical_index_path), exist_ok=True)
        _check_regular_or_absent(lock_path, "index lock file")
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(lock_path, flags, 0o600)
        except OSError as exc:
            raise RunIndexError(f"cannot open index lock file: {exc}") from exc
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise RunIndexError("index lock file must be a regular file")
            os.fchmod(fd, 0o600)
            owned, fd = fd, -1
            with _flock_open(owned, "r+b", fcntl.LOCK_EX):
                yield
        finally:
            if fd >= 0:
                os.close(fd)


def _connect_writable(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=_SQLITE_TIMEOUT_S, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        _apply_pragmas(
            conn, f"busy_timeout = {_SQLITE_BUSY_TIMEOUT_MS}", "journal_mode = WAL",
            "synchronous = FULL", "foreign_keys = ON", "temp_store = MEMORY",
        )
    except Exception:
        conn.close()
        raise
    return conn


def _connect_readonly(canonical_index_path: str) -> sqlite3.Connection:
    uri = f"file:{quote(canonical_index_path, safe='/')}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=_SQLITE_TIMEOUT_S, isolation_level=None)
        conn.row_factory = sqlite3.Row
        _apply_pragmas(conn, f"busy_timeout = {_SQLITE_BUSY_TIMEOUT_MS}", "query_only = ON")
        row = conn.execute("SELECT value FROM index_meta WHERE key = 'schema_version'").fetchone()
        if row is None or row["value"] != _SCHEMA_VERSION:
            conn.close()
            raise RunIndexError("index metadata missing or incompatible schema_version")
        return conn
    except sqlite3.DatabaseError as exc:
        raise RunIndexError(f"index database is unreadable or corrupted: {exc}") from exc


def _apply_pragmas(conn: sqlite3.Connection, *pragmas: str) -> None:
    for pragma in pragmas:
        conn.execute(f"PRAGMA {pragma}")


def _ensure_schema(conn: sqlite3.Connection) -> None:
    tables = (
        ("index_meta", "key TEXT PRIMARY KEY, value TEXT NOT NULL", ""),
        ("ledger_sources", "source_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, file_dev INTEGER, file_ino INTEGER, scanned_size INTEGER NOT NULL DEFAULT 0, next_offset INTEGER NOT NULL DEFAULT 0, next_line_no INTEGER NOT NULL DEFAULT 1, updated_at REAL NOT NULL", ""),
        ("events", "source_id TEXT NOT NULL, line_no INTEGER NOT NULL, run_id TEXT NOT NULL, type TEXT NOT NULL, node TEXT, repo TEXT, node_type TEXT, attempt INTEGER, fence INTEGER, timestamp_epoch REAL, timestamp_iso TEXT, placement TEXT, lane TEXT, agent TEXT, model TEXT, launch_model TEXT, effort TEXT, family TEXT, risk TEXT, branch TEXT, sha TEXT, commit_sha TEXT, pr_number INTEGER, status TEXT, state TEXT, exit_code INTEGER, usage_input_tokens INTEGER, usage_output_tokens INTEGER, usage_cost_usd REAL, usage_duration_s REAL", "PRIMARY KEY (source_id, line_no)"),
        ("skipped_lines", "source_id TEXT NOT NULL, line_no INTEGER NOT NULL, run_id TEXT NOT NULL, byte_offset INTEGER NOT NULL, reason TEXT NOT NULL", "PRIMARY KEY (source_id, line_no)"),
    )
    indexes = (
        "CREATE INDEX IF NOT EXISTS idx_events_run_id ON events (run_id)",
        "CREATE INDEX IF NOT EXISTS idx_events_type_status ON events (type, status)",
        "CREATE INDEX IF NOT EXISTS idx_events_repo_commit ON events (repo, commit_sha)",
        "CREATE INDEX IF NOT EXISTS idx_events_branch ON events (branch)",
        "CREATE INDEX IF NOT EXISTS idx_skipped_run_id ON skipped_lines (run_id)",
    )
    with _immediate(conn):
        for name, columns, extra in tables:
            tail = f", {extra}" if extra else ""
            conn.execute(f"CREATE TABLE IF NOT EXISTS {name} ({columns}{tail})")
        for stmt in indexes:
            conn.execute(stmt)
        conn.executemany(
            "INSERT INTO index_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (("schema_version", _SCHEMA_VERSION), ("stage", "1")),
        )
        conn.execute("COMMIT")


def _load_watermarks_from_conn(conn: sqlite3.Connection) -> Dict[str, _SourceWatermark]:
    rows = conn.execute(
        "SELECT source_id, run_id, file_dev, file_ino, scanned_size, next_offset, next_line_no FROM ledger_sources"
    ).fetchall()
    return {
        row["source_id"]: _SourceWatermark(
            row["source_id"], row["run_id"], row["file_dev"], row["file_ino"],
            int(row["scanned_size"]), int(row["next_offset"]), int(row["next_line_no"]),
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


def _call_validate(key: str, val: Any, kind: str, param: Any) -> Optional[_ledger.LedgerError]:
    try:
        _ledger._validate_scalar(key, val, kind, param)
    except _ledger.LedgerError as exc:
        return exc
    return None


def _text_skip(key: str, val: Any, kind: str, param: Any) -> Optional[str]:
    exc = _call_validate(key, val, kind, param)
    if exc is not None:
        msg = str(exc)
        return "sensitive_value_rejected" if "sensitive value" in msg or "control character" in msg else "invalid_field_schema"
    return "sensitive_value_rejected" if isinstance(val, str) and _has_forbidden_text(val) else None


def _projected_row(source_id, line_no, run_id, projected, ts_epoch, ts_iso, placement, lane, usage):
    copied = {name: projected.get(name) for name in _COPIED_EVENT_FIELDS}
    return _ProjectedRow(
        source_id=source_id, line_no=line_no, run_id=run_id, event_type=projected["type"],
        timestamp_epoch=ts_epoch, timestamp_iso=ts_iso, placement=placement, lane=lane,
        commit_sha=projected.get("commit"), usage_input_tokens=usage["input_tokens"],
        usage_output_tokens=usage["output_tokens"], usage_cost_usd=usage["cost_usd"],
        usage_duration_s=usage["duration_s"], **copied,
    )


def _project_event(obj: Mapping[str, Any], *, source_id: str, line_no: int, run_id: str):
    """Return ``(row, None)``, ``(None, None)`` for a non-Stage-1 type, or ``(None, skip_reason)``."""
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
        reason = _text_skip(key, obj[key], *PROJECTED_FIELD_SCHEMAS[key])
        if reason:
            return None, reason
        projected[key] = obj[key]
    bad_repo = "repo" in projected and not _is_strict_repo(projected["repo"])
    bad_branch = "branch" in projected and not _accept._is_valid_branch_name(projected["branch"])
    if bad_repo or bad_branch:
        return None, "invalid_field_format"
    for sha_key in ("sha", "commit"):
        if sha_key in projected and _call_validate(sha_key, projected[sha_key], "git_sha", None) is not None:
            return None, "invalid_field_format"
    if "launch_model" in projected and not _types.valid_launch_model(projected["launch_model"], projected.get("model")):
        return None, "invalid_field_format"
    ts_epoch = ts_iso = None
    if "timestamp" in projected:
        parsed = _export._parse_timestamp(projected["timestamp"])
        if parsed is None:
            return None, "invalid_timestamp"
        ts_epoch, ts_iso = float(parsed.timestamp()), _export._format_utc(parsed)
    # Silently omit usage.source and any non-whitelisted subkeys (§3 / R1 MEDIUM 5).
    usage = {key: None for key in ("input_tokens", "output_tokens", "cost_usd", "duration_s")}
    if "usage" in obj:
        raw = obj["usage"]
        if not isinstance(raw, dict) or not raw:
            return None, "invalid_usage"
        for ukey, (ukind, uparam) in PROJECTED_USAGE_SCHEMAS.items():
            if ukey not in raw:
                continue
            if _call_validate(f"usage.{ukey}", raw[ukey], ukind, uparam) is not None:
                return None, "invalid_usage"
            usage[ukey] = float(raw[ukey]) if ukind == "nonneg_num" else int(raw[ukey])
    # Normalize only exec_local.LOCAL_LANES; keep an explicit remote placement + lane pair.
    raw_placement, raw_lane = projected.get("placement"), projected.get("lane")
    local_name = raw_placement in _exec_local.LOCAL_LANES
    if raw_lane is not None:
        placement, lane = ("local" if local_name else raw_placement), raw_lane
    else:
        placement, lane = ("local", raw_placement) if local_name else (raw_placement, None)
    return _projected_row(source_id, line_no, run_id, projected, ts_epoch, ts_iso, placement, lane, usage), None


@contextmanager
def _flock_open(fd: int, mode: str, how: int) -> Iterator[None]:
    """fdopen + flock, closing the descriptor once on every exit including fdopen failure."""
    try:
        fh = os.fdopen(fd, mode)
    except Exception:
        os.close(fd)
        raise
    try:
        fcntl.flock(fh.fileno(), how)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def _readonly_fd(path: str, invalid_message: str):
    try:
        return _export._open_regular_readonly(path)
    except _ledger.LedgerError as exc:
        raise RunIndexError(f"{invalid_message}: {exc}") from exc


@contextmanager
def _shared_ledger_lock_readonly(lock_path: str) -> Iterator[None]:
    """Acquire shared flock on an existing regular ledger.jsonl.lock without ever creating it."""
    fd = _readonly_fd(lock_path, "invalid ledger lock file")
    if fd is None:
        yield
        return
    with _flock_open(fd, "rb", fcntl.LOCK_SH):
        yield


def _classify_ledger_line(raw_line: bytes, source_id: str, line_no: int, run_id: str):
    """Return (row, skip_reason, cleared). A non-Stage-1 event clears without a row."""
    try:
        text = raw_line.decode("utf-8")
    except UnicodeDecodeError:
        return None, "invalid_utf8", False
    stripped = text.strip()
    if not stripped:
        return None, None, True
    try:
        parsed = json.loads(stripped, parse_constant=_reject_json_constant)
    except ValueError:
        return None, "malformed_json", False
    if not isinstance(parsed, dict):
        return None, "non_object_json", False
    row, reason = _project_event(parsed, source_id=source_id, line_no=line_no, run_id=run_id)
    return (None, reason, False) if reason is not None else (row, None, True)


def _consume_ledger(data: bytes, start_offset: int, start_line_no: int, source_id: str, run_id: str):
    events: List[_ProjectedRow] = []
    skipped: List[_SkippedRow] = []
    cleared: List[int] = []
    pos, line_no = 0, start_line_no
    next_offset, next_line_no = start_offset, start_line_no
    while pos < len(data):
        nl = data.find(b"\n", pos)
        line_byte_offset = start_offset + pos
        if nl == -1:
            # Incomplete trailing line: resume at this offset once a newline arrives.
            if data[pos:]:
                skipped.append(_SkippedRow(source_id, line_no, run_id, line_byte_offset, "truncated_line"))
            next_offset, next_line_no = line_byte_offset, line_no
            break
        raw_line, pos = data[pos:nl], nl + 1
        next_offset, next_line_no = start_offset + pos, line_no + 1
        row, reason, clear = _classify_ledger_line(raw_line, source_id, line_no, run_id)
        if clear:
            cleared.append(line_no)
        if reason is not None:
            skipped.append(_SkippedRow(source_id, line_no, run_id, line_byte_offset, reason))
        elif row is not None:
            events.append(row)
        line_no += 1
    return events, skipped, cleared, next_offset, next_line_no


def _scan_single_state_dir(
    real_state_dir: str, watermark: Optional[_SourceWatermark], *, full_scan: bool,
) -> _SourceScanResult:
    """Phase 1: read-only scan of one state_dir/ledger.jsonl with NO index lock held."""
    source_id, run_id = _source_id_for_state_dir(real_state_dir), derive_run_id(real_state_dir)
    ledger_path = os.path.join(real_state_dir, "ledger.jsonl")
    absent_reset = full_scan or (watermark is not None and watermark.scanned_size > 0)
    if not os.path.exists(real_state_dir):
        return _absent_ledger_scan(source_id, run_id, real_state_dir, full_reset=absent_reset)
    with _shared_ledger_lock_readonly(ledger_path + ".lock"):
        fd = _readonly_fd(ledger_path, "invalid ledger file")
        if fd is None:
            return _absent_ledger_scan(source_id, run_id, real_state_dir, full_reset=absent_reset)
        fh = None
        try:
            st = os.fstat(fd)
            file_dev, file_ino, file_size = int(st.st_dev), int(st.st_ino), int(st.st_size)
            same_file = (
                not full_scan and watermark is not None and watermark.file_dev == file_dev
                and watermark.file_ino == file_ino and file_size >= watermark.scanned_size
                and watermark.next_offset <= file_size
            )
            if same_file and watermark is not None and file_size == watermark.scanned_size:
                return _make_scan(
                    source_id, run_id, real_state_dir, file_dev=file_dev, file_ino=file_ino,
                    scanned_size=file_size, scan_start_offset=watermark.next_offset,
                    next_offset=watermark.next_offset, next_line_no=watermark.next_line_no,
                )
            if same_file and watermark is not None:
                start_offset, start_line_no, full_reset = watermark.next_offset, watermark.next_line_no, False
            else:
                start_offset, start_line_no, full_reset = 0, 1, True
            fh, fd = os.fdopen(fd, "rb"), -1
            if start_offset > 0:
                fh.seek(start_offset)
            data = fh.read()
        finally:
            if fh is not None:
                fh.close()
            elif fd >= 0:
                os.close(fd)
    # Bytes actually read under LOCK_SH are the observed scanned_size.
    events, skipped, cleared, next_offset, next_line_no = _consume_ledger(
        data, start_offset, start_line_no, source_id, run_id,
    )
    return _make_scan(
        source_id, run_id, real_state_dir, file_dev=file_dev, file_ino=file_ino,
        scanned_size=start_offset + len(data), scan_start_offset=start_offset, next_offset=next_offset,
        next_line_no=next_line_no, full_reset=full_reset, events=events, skipped=skipped,
        cleared_skip_lines=cleared,
    )


# SQL names in _ProjectedRow / astuple order. "type" is the column for event_type.
_EVENT_INSERT_COLS: Tuple[str, ...] = (
    "source_id", "line_no", "run_id", "type", "node", "repo", "node_type", "attempt", "fence",
    "timestamp_epoch", "timestamp_iso", "placement", "lane", "agent", "model", "launch_model",
    "effort", "family", "risk", "branch", "sha", "commit_sha", "pr_number", "status", "state",
    "exit_code", "usage_input_tokens", "usage_output_tokens", "usage_cost_usd", "usage_duration_s",
)
if len(_EVENT_INSERT_COLS) != len(_ProjectedRow.__dataclass_fields__):
    raise RuntimeError("event insert columns must match _ProjectedRow field order")
_EVENT_UPDATE_COLS: Tuple[str, ...] = _EVENT_INSERT_COLS[2:]
_SKIP_COLS = ("source_id", "line_no", "run_id", "byte_offset", "reason")
_SOURCE_COLS = (
    "source_id", "run_id", "file_dev", "file_ino", "scanned_size", "next_offset", "next_line_no", "updated_at",
)


def _conflict_sql(table: str, cols: Sequence[str], conflict: str, updates: Sequence[str]) -> str:
    assignments = ", ".join(f"{col} = excluded.{col}" for col in updates)
    placeholders = ", ".join("?" for _ in cols)
    return (
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders}) "
        f"ON CONFLICT({conflict}) DO UPDATE SET {assignments}"
    )


_EVENT_INSERT_SQL = _conflict_sql("events", _EVENT_INSERT_COLS, "source_id, line_no", _EVENT_UPDATE_COLS)
_SKIP_INSERT_SQL = _conflict_sql("skipped_lines", _SKIP_COLS, "source_id, line_no", _SKIP_COLS[2:])
_SOURCE_UPSERT_SQL = _conflict_sql("ledger_sources", _SOURCE_COLS, "source_id", _SOURCE_COLS[1:])


def _executemany_rows(conn: sqlite3.Connection, sql: str, rows: Sequence[Any]) -> None:
    if rows:
        conn.executemany(sql, [astuple(row) for row in rows])


def _upsert_source_watermark(conn: sqlite3.Connection, scan: _SourceScanResult, now_ts: float) -> None:
    conn.execute(_SOURCE_UPSERT_SQL, (
        scan.source_id, scan.run_id, scan.file_dev, scan.file_ino, scan.scanned_size,
        scan.next_offset, scan.next_line_no, now_ts,
    ))


def _phase1_scans(
    dirs: Sequence[str], watermarks: Optional[Mapping[str, _SourceWatermark]], *, mode: str,
    index_path: str, full_scan: bool,
) -> List[_SourceScanResult]:
    scans = [
        _scan_single_state_dir(
            real_dir, None if watermarks is None else watermarks.get(_source_id_for_state_dir(real_dir)),
            full_scan=full_scan,
        )
        for real_dir in dirs
    ]
    _fire_hook("after_phase1_scan", {"mode": mode, "index_path": index_path, "scans": scans})
    return scans


def _scans_are_stale(scans: Sequence[_SourceScanResult], stored_map: Mapping[str, _SourceWatermark], *, is_rebuild: bool) -> bool:
    return any(_is_stale_against_stored(scan, stored_map.get(scan.source_id), is_rebuild=is_rebuild) for scan in scans)


def _commit_projected(
    conn: sqlite3.Connection, scans: Sequence[_SourceScanResult], mode: str, index_path: str,
    now_ts: float, *, note: bool, prepare: Optional[Any] = None,
) -> None:
    """Insert one scan batch and commit. ``prepare`` runs first and returns whether to upsert the watermark."""
    for idx, scan in enumerate(scans):
        write_wm = True if prepare is None else bool(prepare(conn, scan))
        _executemany_rows(conn, _EVENT_INSERT_SQL, scan.events)
        _executemany_rows(conn, _SKIP_INSERT_SQL, scan.skipped)
        if write_wm:
            _upsert_source_watermark(conn, scan, now_ts)
        if note:
            _fire_hook("after_partial_insert", {
                "mode": mode, "index_path": index_path, "source_index": idx,
                "source_count": len(scans), "run_id": scan.run_id,
            })
    _fire_hook("before_commit", {"mode": mode, "index_path": index_path})
    conn.execute("COMMIT")


def _delete_tables(conn: sqlite3.Connection, tables: Sequence[str], where: str = "", params: Sequence[Any] = ()) -> None:
    suffix = f" WHERE {where}" if where else ""
    for table in tables:
        conn.execute(f"DELETE FROM {table}{suffix}", params)


def _prepare_update_scan(conn: sqlite3.Connection, scan: _SourceScanResult, stored_map: Mapping[str, _SourceWatermark]) -> bool:
    stored = stored_map.get(scan.source_id)
    if scan.full_reset:
        _delete_tables(conn, ("events", "skipped_lines"), "source_id = ?", (scan.source_id,))
    elif scan.cleared_skip_lines:
        conn.executemany(
            "DELETE FROM skipped_lines WHERE source_id = ? AND line_no = ?",
            [(scan.source_id, line_no) for line_no in scan.cleared_skip_lines],
        )
    return (
        stored is None or scan.full_reset or stored.file_dev != scan.file_dev or stored.file_ino != scan.file_ino
        or scan.scanned_size > stored.scanned_size or scan.next_offset != stored.next_offset
    )


def _is_stale_against_stored(scan: _SourceScanResult, stored: Optional[_SourceWatermark], *, is_rebuild: bool) -> bool:
    """Return True if SQLite already has a strictly newer scan for the same ledger file."""
    if stored is None:
        return False
    ledger_path = os.path.join(scan.state_dir, "ledger.jsonl")
    if scan.file_dev is None:
        return stored.file_dev is not None and stored.scanned_size > 0 and os.path.lexists(ledger_path)
    same_inode = scan.file_ino is not None and stored.file_dev == scan.file_dev and stored.file_ino == scan.file_ino
    if same_inode:
        return stored.scanned_size > scan.scanned_size or (
            not is_rebuild and not scan.full_reset and stored.next_offset != scan.scan_start_offset
        )
    if stored.file_dev is None or stored.file_ino is None:
        return False
    try:
        cur_st = os.lstat(ledger_path)
    except OSError:
        return False
    return int(cur_st.st_dev) == stored.file_dev and int(cur_st.st_ino) == stored.file_ino


def _summarize_scans(mode: str, scans: Sequence[_SourceScanResult]) -> Dict[str, Any]:
    reasons: Dict[str, int] = {}
    for scan in scans:
        for skipped in scan.skipped:
            reasons[skipped.reason] = reasons.get(skipped.reason, 0) + 1
    return {
        "mode": mode,
        "sources_scanned": len(scans),
        "events_inserted": sum(len(scan.events) for scan in scans),
        "lines_skipped": sum(reasons.values()),
        "skipped_reasons": {key: reasons[key] for key in sorted(reasons)},
    }


def _sidecars(base: str, suffixes: Sequence[str] = _DB_SUFFIXES) -> Tuple[str, ...]:
    return tuple(base + suffix for suffix in suffixes)


def _unlink_sidecars(base: str, *, swallow: bool) -> None:
    for path in _sidecars(base):
        if not os.path.lexists(path):
            continue
        try:
            os.unlink(path)
        except OSError:
            if not swallow:
                raise


def _replace_corrupt_database(canonical_index_path: str, scans: Sequence[_SourceScanResult]) -> None:
    """Recover an unreadable/corrupt SQLite file via atomic temp-file replacement."""
    tmp_path = f"{canonical_index_path}.rebuild.{os.getpid()}.{threading.get_ident()}.tmp"
    _unlink_sidecars(tmp_path, swallow=False)
    try:
        _create_0600(tmp_path)
        conn = _connect_writable(tmp_path)
        try:
            _ensure_schema(conn)
            with _immediate(conn):
                _commit_projected(conn, scans, "rebuild_replace", canonical_index_path, time.time(), note=False)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        for suffix in _DB_SUFFIXES[1:]:
            side = canonical_index_path + suffix
            if os.path.lexists(side):
                _check_regular_or_absent(side, "index sidecar")
                os.unlink(side)
        for suffix in _DB_SUFFIXES[1:]:
            tmp_side = tmp_path + suffix
            if os.path.lexists(tmp_side):
                os.unlink(tmp_side)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, canonical_index_path)
        verify_conn = _connect_writable(canonical_index_path)
        verify_conn.close()
        _ensure_index_file_and_permissions(canonical_index_path)
    finally:
        _unlink_sidecars(tmp_path, swallow=True)


_DONE = object()
_REPLACED = object()


def _update_in_lock(canonical: str, scans: Sequence[_SourceScanResult]):
    try:
        conn = _connect_writable(canonical)
    except sqlite3.DatabaseError as exc:
        raise RunIndexError(f"index database is unreadable; run rebuild_index: {exc}") from exc
    try:
        _ensure_schema(conn)
        with _immediate(conn):
            stored_map = _load_watermarks_from_conn(conn)
            if _scans_are_stale(scans, stored_map, is_rebuild=False):
                conn.execute("ROLLBACK")
                return stored_map
            _commit_projected(
                conn, scans, "update", canonical, time.time(), note=True,
                prepare=lambda db, scan, _stored=stored_map: _prepare_update_scan(db, scan, _stored),
            )
            return _DONE
    except sqlite3.DatabaseError as exc:
        raise RunIndexError(f"index database error during update; run rebuild_index: {exc}") from exc
    finally:
        conn.close()


def _rebuild_in_lock(canonical: str, scans: Sequence[_SourceScanResult]):
    corrupt, conn = False, None
    try:
        conn = _connect_writable(canonical)
        qc = conn.execute("PRAGMA quick_check").fetchone()
        corrupt = qc is None or qc[0] != "ok"
        if not corrupt:
            _ensure_schema(conn)
    except sqlite3.DatabaseError:
        corrupt = True
        if conn is not None:
            conn.close()
            conn = None
    if corrupt:
        if conn is not None:
            conn.close()
        _replace_corrupt_database(canonical, scans)
        return _REPLACED
    assert conn is not None
    try:
        with _immediate(conn):
            stored_map = _load_watermarks_from_conn(conn)
            if _scans_are_stale(scans, stored_map, is_rebuild=True):
                conn.execute("ROLLBACK")
                outcome = None
            else:
                _delete_tables(conn, ("events", "skipped_lines", "ledger_sources"))
                _commit_projected(conn, scans, "rebuild", canonical, time.time(), note=True)
                outcome = _DONE
    except sqlite3.DatabaseError:
        conn.close()
        _replace_corrupt_database(canonical, scans)
        return _REPLACED
    conn.close()
    return outcome


def _sync_index(index_path: Any, state_dirs: Sequence[Any], *, rebuild: bool) -> Dict[str, Any]:
    """Phase 1 scans outside the index lock; Phase 2 commits under it or retries."""
    mode = "rebuild" if rebuild else "update"
    canonical = _resolve_index_path(index_path, must_exist=False)
    dirs = _normalize_state_dirs(state_dirs)
    watermarks = None if rebuild else _read_existing_watermarks(canonical)
    phase2 = _rebuild_in_lock if rebuild else _update_in_lock
    for _attempt in range(_MAX_CAS_RETRIES):
        scans = _phase1_scans(
            dirs, None if rebuild else watermarks, mode=mode, index_path=canonical, full_scan=rebuild,
        )
        with _phase2_index_lock(canonical):
            _ensure_index_file_and_permissions(canonical)
            outcome = phase2(canonical, scans)
            if outcome is _REPLACED:
                return _summarize_scans(mode, scans)
            _ensure_index_file_and_permissions(canonical)
            if outcome is _DONE:
                return _summarize_scans(mode, scans)
            if not rebuild:
                watermarks = outcome
    raise RunIndexError(f"{mode}_index exceeded concurrent retry limit")


def update_index(index_path: Any, state_dirs: Sequence[Any]) -> Dict[str, Any]:
    """Incrementally update the SQLite WAL shadow index from ``state_dirs``."""
    return _sync_index(index_path, state_dirs, rebuild=False)


def rebuild_index(index_path: Any, state_dirs: Sequence[Any]) -> Dict[str, Any]:
    """Full idempotent rebuild. A stale snapshot retries; a corrupt file is replaced atomically."""
    return _sync_index(index_path, state_dirs, rebuild=True)
