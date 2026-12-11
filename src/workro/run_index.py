"""Standalone, opt-in Stage 1 cross-run shadow index backed by SQLite WAL.

Implements Stage 1 of ``docs/design-cross-run-index.md`` as a strictly opt-in,
read-only-on-ledgers shadow projection. This module:

- Projects only the 6 Stage 1 event types and 23 whitelisted ledger fields
  (plus deterministic ``run_id``) by importing the existing schema whitelists
  directly from :mod:`workro.ledger` rather than duplicating them.
- Never writes into any run's ``state_dir`` and never creates ``ledger.jsonl``
  or ``ledger.jsonl.lock`` inside a ``state_dir``.
- Never participates in gating, routing, or acceptance decisions, and has zero
  wiring into ``bin/workro-run``, ``cli.py``, or any existing module.
- Uses stdlib ``sqlite3`` in WAL mode with two-phase lock-order discipline:
  Phase 1 scans per-run ledgers read-only with NO index lock held (preventing
  AB-BA deadlocks with executors holding ledger locks across I/O), and Phase 2
  commits inside a serialized ``BEGIN IMMEDIATE`` transaction guarded by a
  monotonic per-source watermark check so a concurrent ``rebuild_index`` cannot
  silently overwrite newer events already committed by ``update_index``
  (resolving Round 2 Review Finding HIGH 1).

Conservative choices for open questions in ``docs/design-cross-run-index.md`` §8:

1. **Orphan pre-claim cleanup (§8.1)**: Choose the most conservative option —
   require explicit operator ``worker_release``; ``rebuild_index`` never
   silently clears or fabricates release state for unresolved pre-claims or
   dispatches. Stage 1 projects committed ledger facts only and performs no
   gating or pre-claim cleanup.
2. **Index rotation and retention (§8.2)**: Choose the most conservative
   option — no automatic rotation, pruning, or silent deletion of historical
   rows. Every rebuild retains all projected events from the caller-supplied
   ``state_dirs`` deterministically so rebuilds remain idempotent and audit
   records are never dropped automatically.
3. **``max_inflight_dispatches_by_placement`` compatibility period (§8.3)**:
   Choose the most conservative option — retain the existing placement cap
   stacked alongside any future lane cap (stricter limit wins) during a
   compatibility period rather than dropping it on day one. In Stage 1 this
   module performs no gating at all and faithfully projects both ``placement``
   and ``lane`` (preserving non-local ``placement``/``lane`` pairs per Round 2
   LOW 2).
4. **Cross-run ``export.py`` handover correlation (§8.4)**: Choose the most
   conservative option — keep standalone cross-run summaries only and do not
   add ``handover`` correlation keys or modify/replace ``export.py``, keeping
   the Stage 1 privacy surface minimal.

Additional Round 2 review findings addressed conservatively:

- **HIGH 1**: Transactional SQLite WAL rebuild with monotonic watermark CAS
  check and Phase 1 re-scan retry prevents stale rebuild snapshots from
  clobbering newer concurrent updates.
- **MEDIUM 1**: ``update_index`` and ``rebuild_index`` share one canonical
  ``derive_run_id(state_dir)`` handle (no paths stored) and key rows by
  ``(source_id, line_no)`` where ``source_id`` is a SHA-256 of the real ledger
  path.
- **MEDIUM 2**: Recovery is exposed directly via ``rebuild_index`` in this
  standalone module without modifying ``cli.py``.
- **MEDIUM 3**: Strict format validation is enforced on ``repo``, ``branch``,
  ``sha``, ``commit``, and ``launch_model`` in addition to ``ledger`` schema
  and sensitive-pattern checks.
- **MEDIUM 4**: Stage 1 makes no gating inflight claims; per-run summaries
  report factual projected counts including ``worker_release`` statuses and
  terminal ``receipt`` counts separately.
- **MEDIUM 5**: ``query_verified_commits`` treats only ``merge`` events
  (``status="merged"``, ``exit_code=0``) and local driver-verified completed
  ``receipt`` events (``placement="local"``, ``status="completed"``,
  ``exit_code=0``) as verified by default. Non-local ``receipt.commit`` entries
  lack verification provenance in existing ledgers and are excluded unless
  callers explicitly opt in via ``include_unattested_remote_receipts=True``.
  Unverified ``submit`` events are never returned as verified commits.
- **LOW 1**: Process-wide mutex keyed by canonical ``index_path`` serializes
  multi-threaded callers alongside cross-process ``flock`` on
  ``<index_path>.lock`` during Phase 2 only.
- **LOW 2**: Local ``placement`` normalization applies only to
  ``exec_local.LOCAL_LANES`` values and never clobbers remote or
  ``cursor_cloud`` events carrying explicit ``placement`` and ``lane``.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import time
from typing import Any, Callable, Dict, FrozenSet, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple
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

# Optional deterministic test hook (None in production; never used for sleeping).
_TEST_HOOK: Optional[Callable[[str, Dict[str, Any]], None]] = None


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
    hook = _TEST_HOOK
    if hook is not None:
        hook(stage, context)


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
    conn.execute("BEGIN IMMEDIATE")
    try:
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
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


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
                    _SkippedRow(
                        source_id=source_id,
                        line_no=line_no,
                        run_id=run_id,
                        byte_offset=line_byte_offset,
                        reason="truncated_line",
                    )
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
            skipped.append(
                _SkippedRow(
                    source_id=source_id,
                    line_no=line_no,
                    run_id=run_id,
                    byte_offset=line_byte_offset,
                    reason="invalid_utf8",
                )
            )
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
            skipped.append(
                _SkippedRow(
                    source_id=source_id,
                    line_no=line_no,
                    run_id=run_id,
                    byte_offset=line_byte_offset,
                    reason="malformed_json",
                )
            )
            line_no += 1
            continue

        if not isinstance(parsed, dict):
            skipped.append(
                _SkippedRow(
                    source_id=source_id,
                    line_no=line_no,
                    run_id=run_id,
                    byte_offset=line_byte_offset,
                    reason="non_object_json",
                )
            )
            line_no += 1
            continue

        row, skip_reason = _project_event(
            parsed,
            source_id=source_id,
            line_no=line_no,
            run_id=run_id,
        )
        if skip_reason is not None:
            skipped.append(
                _SkippedRow(
                    source_id=source_id,
                    line_no=line_no,
                    run_id=run_id,
                    byte_offset=line_byte_offset,
                    reason=skip_reason,
                )
            )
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


def _insert_event_rows(conn: sqlite3.Connection, rows: Sequence[_ProjectedRow]) -> None:
    if not rows:
        return
    conn.executemany(
        """
        INSERT INTO events (
            source_id, line_no, run_id, type, node, repo, node_type, attempt, fence,
            timestamp_epoch, timestamp_iso, placement, lane, agent, model, launch_model,
            effort, family, risk, branch, sha, commit_sha, pr_number, status, state,
            exit_code, usage_input_tokens, usage_output_tokens, usage_cost_usd,
            usage_duration_s
        ) VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        )
        ON CONFLICT(source_id, line_no) DO UPDATE SET
            run_id = excluded.run_id,
            type = excluded.type,
            node = excluded.node,
            repo = excluded.repo,
            node_type = excluded.node_type,
            attempt = excluded.attempt,
            fence = excluded.fence,
            timestamp_epoch = excluded.timestamp_epoch,
            timestamp_iso = excluded.timestamp_iso,
            placement = excluded.placement,
            lane = excluded.lane,
            agent = excluded.agent,
            model = excluded.model,
            launch_model = excluded.launch_model,
            effort = excluded.effort,
            family = excluded.family,
            risk = excluded.risk,
            branch = excluded.branch,
            sha = excluded.sha,
            commit_sha = excluded.commit_sha,
            pr_number = excluded.pr_number,
            status = excluded.status,
            state = excluded.state,
            exit_code = excluded.exit_code,
            usage_input_tokens = excluded.usage_input_tokens,
            usage_output_tokens = excluded.usage_output_tokens,
            usage_cost_usd = excluded.usage_cost_usd,
            usage_duration_s = excluded.usage_duration_s
        """,
        [
            (
                r.source_id,
                r.line_no,
                r.run_id,
                r.event_type,
                r.node,
                r.repo,
                r.node_type,
                r.attempt,
                r.fence,
                r.timestamp_epoch,
                r.timestamp_iso,
                r.placement,
                r.lane,
                r.agent,
                r.model,
                r.launch_model,
                r.effort,
                r.family,
                r.risk,
                r.branch,
                r.sha,
                r.commit_sha,
                r.pr_number,
                r.status,
                r.state,
                r.exit_code,
                r.usage_input_tokens,
                r.usage_output_tokens,
                r.usage_cost_usd,
                r.usage_duration_s,
            )
            for r in rows
        ],
    )


def _insert_skipped_rows(conn: sqlite3.Connection, rows: Sequence[_SkippedRow]) -> None:
    if not rows:
        return
    conn.executemany(
        """
        INSERT INTO skipped_lines (source_id, line_no, run_id, byte_offset, reason)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(source_id, line_no) DO UPDATE SET
            run_id = excluded.run_id,
            byte_offset = excluded.byte_offset,
            reason = excluded.reason
        """,
        [(r.source_id, r.line_no, r.run_id, r.byte_offset, r.reason) for r in rows],
    )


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
            conn.execute("BEGIN IMMEDIATE")
            try:
                for scan in scans:
                    _insert_event_rows(conn, scan.events)
                    _insert_skipped_rows(conn, scan.skipped)
                    _upsert_source_watermark(conn, scan, now_ts)
                _fire_hook("before_commit", {"mode": "rebuild_replace", "index_path": canonical_index_path})
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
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
                conn.execute("BEGIN IMMEDIATE")
                try:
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
                            _fire_hook(
                                "after_partial_insert",
                                {
                                    "mode": "update",
                                    "index_path": canonical_index_path,
                                    "source_index": idx,
                                    "source_count": len(scans),
                                    "run_id": scan.run_id,
                                },
                            )
                        _fire_hook(
                            "before_commit",
                            {"mode": "update", "index_path": canonical_index_path},
                        )
                        conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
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
                conn.execute("BEGIN IMMEDIATE")
                try:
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
                            _fire_hook(
                                "after_partial_insert",
                                {
                                    "mode": "rebuild",
                                    "index_path": canonical_index_path,
                                    "source_index": idx,
                                    "source_count": len(scans),
                                    "run_id": scan.run_id,
                                },
                            )
                        _fire_hook(
                            "before_commit",
                            {"mode": "rebuild", "index_path": canonical_index_path},
                        )
                        conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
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


def _row_to_event_dict(row: sqlite3.Row) -> Dict[str, Any]:
    usage: Dict[str, Any] = {}
    if row["usage_input_tokens"] is not None:
        usage["input_tokens"] = row["usage_input_tokens"]
    if row["usage_output_tokens"] is not None:
        usage["output_tokens"] = row["usage_output_tokens"]
    if row["usage_cost_usd"] is not None:
        usage["cost_usd"] = row["usage_cost_usd"]
    if row["usage_duration_s"] is not None:
        usage["duration_s"] = row["usage_duration_s"]

    out: Dict[str, Any] = {
        "run_id": row["run_id"],
        "line_no": row["line_no"],
        "type": row["type"],
    }
    optional_pairs = (
        ("node", row["node"]),
        ("repo", row["repo"]),
        ("node_type", row["node_type"]),
        ("attempt", row["attempt"]),
        ("fence", row["fence"]),
        ("timestamp_epoch", row["timestamp_epoch"]),
        ("timestamp_iso", row["timestamp_iso"]),
        ("placement", row["placement"]),
        ("lane", row["lane"]),
        ("agent", row["agent"]),
        ("model", row["model"]),
        ("launch_model", row["launch_model"]),
        ("effort", row["effort"]),
        ("family", row["family"]),
        ("risk", row["risk"]),
        ("branch", row["branch"]),
        ("sha", row["sha"]),
        ("commit", row["commit_sha"]),
        ("pr_number", row["pr_number"]),
        ("status", row["status"]),
        ("state", row["state"]),
        ("exit_code", row["exit_code"]),
    )
    for key, val in optional_pairs:
        if val is not None:
            out[key] = val
    if usage:
        out["usage"] = usage
    return out


def query_events(
    index_path: Any,
    *,
    run_id: Optional[str] = None,
    event_type: Optional[str] = None,
    repo: Optional[str] = None,
    node: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Query projected events read-only with optional deterministic filters."""
    canonical_index_path = _resolve_index_path(index_path, must_exist=True)
    clauses: List[str] = []
    params: List[Any] = []
    if run_id is not None:
        clauses.append("run_id = ?")
        params.append(run_id)
    if event_type is not None:
        clauses.append("type = ?")
        params.append(event_type)
    if repo is not None:
        clauses.append("repo = ?")
        params.append(repo)
    if node is not None:
        clauses.append("node = ?")
        params.append(node)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM events {where} ORDER BY run_id ASC, line_no ASC"

    conn = _connect_readonly(canonical_index_path)
    try:
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_event_dict(r) for r in rows]
    except sqlite3.DatabaseError as exc:
        raise RunIndexError(f"failed to query events: {exc}") from exc
    finally:
        conn.close()


def query_skipped_lines(
    index_path: Any,
    *,
    run_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Query recorded skipped/corrupt/truncated ledger line reasons read-only."""
    canonical_index_path = _resolve_index_path(index_path, must_exist=True)
    params: List[Any] = []
    where = ""
    if run_id is not None:
        where = "WHERE run_id = ?"
        params.append(run_id)
    sql = (
        f"SELECT run_id, line_no, byte_offset, reason FROM skipped_lines {where} "
        "ORDER BY run_id ASC, line_no ASC"
    )
    conn = _connect_readonly(canonical_index_path)
    try:
        rows = conn.execute(sql, params).fetchall()
        return [
            {
                "run_id": r["run_id"],
                "line_no": r["line_no"],
                "byte_offset": r["byte_offset"],
                "reason": r["reason"],
            }
            for r in rows
        ]
    except sqlite3.DatabaseError as exc:
        raise RunIndexError(f"failed to query skipped lines: {exc}") from exc
    finally:
        conn.close()


def query_verified_commits(
    index_path: Any,
    *,
    repo: Optional[str] = None,
    run_id: Optional[str] = None,
    branch: Optional[str] = None,
    include_unattested_remote_receipts: bool = False,
) -> List[Dict[str, Any]]:
    """Return driver-verified commits from the index.

    By default (per Round 1 HIGH 3 and Round 2 MEDIUM 5):
    - Includes ``merge`` events with ``status='merged'``, ``exit_code=0``,
      ``state IN (NULL, 'merged')``, and a valid ``commit`` SHA
      (``provenance='merge'``).
    - Includes local driver-verified ``receipt`` events with
      ``placement='local'``, ``status='completed'``, ``exit_code=0``,
      ``state IN (NULL, 'completed')``, and a valid ``commit`` SHA
      (``provenance='local_receipt'``).
    - Excludes non-local ``receipt.commit`` entries unless
      ``include_unattested_remote_receipts=True`` (tagged
      ``provenance='remote_receipt_unattested'``) because existing ledgers do
      not record whether remote ``receipt.commit`` came from ``ls-remote`` or
      unverified script stdout.
    - Never includes ``submit``, ``unknown_submitted``, failed receipts, or
      unmerged ``merge`` events.
    """
    canonical_index_path = _resolve_index_path(index_path, must_exist=True)
    merge_clause = (
        "(type = 'merge' AND status = 'merged' AND exit_code = 0 "
        "AND (state IS NULL OR state = 'merged'))"
    )
    local_receipt_clause = (
        "(type = 'receipt' AND placement = 'local' AND status = 'completed' "
        "AND exit_code = 0 AND (state IS NULL OR state = 'completed'))"
    )
    remote_receipt_clause = (
        "(type = 'receipt' AND (placement IS NULL OR placement != 'local') "
        "AND status = 'completed' AND exit_code = 0 "
        "AND (state IS NULL OR state = 'completed'))"
    )
    if include_unattested_remote_receipts:
        kind_clause = f"({merge_clause} OR {local_receipt_clause} OR {remote_receipt_clause})"
    else:
        kind_clause = f"({merge_clause} OR {local_receipt_clause})"

    clauses = ["commit_sha IS NOT NULL", kind_clause]
    params: List[Any] = []
    if repo is not None:
        clauses.append("repo = ?")
        params.append(repo)
    if run_id is not None:
        clauses.append("run_id = ?")
        params.append(run_id)
    if branch is not None:
        clauses.append("branch = ?")
        params.append(branch)

    sql = (
        "SELECT * FROM events WHERE "
        + " AND ".join(clauses)
        + " ORDER BY COALESCE(timestamp_epoch, -1.0) ASC, run_id ASC, line_no ASC"
    )
    conn = _connect_readonly(canonical_index_path)
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.DatabaseError as exc:
        raise RunIndexError(f"failed to query verified commits: {exc}") from exc
    finally:
        conn.close()

    results: List[Dict[str, Any]] = []
    for r in rows:
        if r["type"] == "merge":
            provenance = "merge"
        elif r["placement"] == "local":
            provenance = "local_receipt"
        else:
            provenance = "remote_receipt_unattested"
        results.append(
            {
                "run_id": r["run_id"],
                "type": r["type"],
                "provenance": provenance,
                "node": r["node"],
                "repo": r["repo"],
                "branch": r["branch"],
                "commit": r["commit_sha"],
                "sha": r["sha"],
                "pr_number": r["pr_number"],
                "placement": r["placement"],
                "lane": r["lane"],
                "agent": r["agent"],
                "model": r["model"],
                "launch_model": r["launch_model"],
                "family": r["family"],
                "attempt": r["attempt"],
                "fence": r["fence"],
                "timestamp_iso": r["timestamp_iso"],
                "timestamp_epoch": r["timestamp_epoch"],
            }
        )
    return results


def query_merges(
    index_path: Any,
    *,
    repo: Optional[str] = None,
    run_id: Optional[str] = None,
    status: Optional[str] = None,
    merged_only: bool = False,
) -> List[Dict[str, Any]]:
    """Return projected ``merge`` events from the index."""
    canonical_index_path = _resolve_index_path(index_path, must_exist=True)
    clauses = ["type = 'merge'"]
    params: List[Any] = []
    if repo is not None:
        clauses.append("repo = ?")
        params.append(repo)
    if run_id is not None:
        clauses.append("run_id = ?")
        params.append(run_id)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if merged_only:
        clauses.append("status = 'merged'")
        clauses.append("exit_code = 0")
        clauses.append("(state IS NULL OR state = 'merged')")

    sql = (
        "SELECT * FROM events WHERE "
        + " AND ".join(clauses)
        + " ORDER BY COALESCE(timestamp_epoch, -1.0) ASC, run_id ASC, line_no ASC"
    )
    conn = _connect_readonly(canonical_index_path)
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.DatabaseError as exc:
        raise RunIndexError(f"failed to query merges: {exc}") from exc
    finally:
        conn.close()

    return [
        {
            "run_id": r["run_id"],
            "node": r["node"],
            "repo": r["repo"],
            "branch": r["branch"],
            "commit": r["commit_sha"],
            "sha": r["sha"],
            "pr_number": r["pr_number"],
            "risk": r["risk"],
            "status": r["status"],
            "state": r["state"],
            "exit_code": r["exit_code"],
            "timestamp_iso": r["timestamp_iso"],
            "timestamp_epoch": r["timestamp_epoch"],
        }
        for r in rows
    ]


def query_run_summaries(
    index_path: Any,
    *,
    run_id: Optional[str] = None,
    repo: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return factual per-run summaries across all indexed runs."""
    canonical_index_path = _resolve_index_path(index_path, must_exist=True)
    conn = _connect_readonly(canonical_index_path)
    try:
        src_params: List[Any] = []
        src_where = ""
        if run_id is not None:
            src_where = "WHERE run_id = ?"
            src_params.append(run_id)
        source_rows = conn.execute(
            f"SELECT DISTINCT run_id FROM ledger_sources {src_where} ORDER BY run_id ASC",
            src_params,
        ).fetchall()
        run_ids = [r["run_id"] for r in source_rows]

        ev_clauses: List[str] = []
        ev_params: List[Any] = []
        if run_id is not None:
            ev_clauses.append("run_id = ?")
            ev_params.append(run_id)
        if repo is not None:
            ev_clauses.append("repo = ?")
            ev_params.append(repo)
        ev_where = f"WHERE {' AND '.join(ev_clauses)}" if ev_clauses else ""
        event_rows = conn.execute(
            f"SELECT * FROM events {ev_where} ORDER BY run_id ASC, line_no ASC",
            ev_params,
        ).fetchall()

        skip_params: List[Any] = []
        skip_where = ""
        if run_id is not None:
            skip_where = "WHERE run_id = ?"
            skip_params.append(run_id)
        skip_rows = conn.execute(
            f"SELECT run_id, reason FROM skipped_lines {skip_where} ORDER BY run_id ASC, line_no ASC",
            skip_params,
        ).fetchall()
    except sqlite3.DatabaseError as exc:
        raise RunIndexError(f"failed to query run summaries: {exc}") from exc
    finally:
        conn.close()

    if repo is not None:
        # When filtered by repo, only include runs that have matching events.
        run_ids = sorted({r["run_id"] for r in event_rows})
    else:
        known = set(run_ids)
        for r in event_rows:
            known.add(r["run_id"])
        for r in skip_rows:
            known.add(r["run_id"])
        run_ids = sorted(known)

    by_run_events: Dict[str, List[sqlite3.Row]] = {rid: [] for rid in run_ids}
    for r in event_rows:
        if r["run_id"] in by_run_events:
            by_run_events[r["run_id"]].append(r)

    by_run_skips: Dict[str, Dict[str, int]] = {rid: {} for rid in run_ids}
    for r in skip_rows:
        rid = r["run_id"]
        if rid in by_run_skips:
            reason = r["reason"]
            by_run_skips[rid][reason] = by_run_skips[rid].get(reason, 0) + 1

    summaries: List[Dict[str, Any]] = []
    for rid in run_ids:
        evs = by_run_events[rid]
        event_counts: Dict[str, int] = {}
        nodes = set()
        repos = set()
        verified_commits = set()
        merge_count = 0
        pr_opened_count = 0
        worker_releases = {
            "released": 0,
            "stopped_and_released": 0,
            "release_failed": 0,
            "other": 0,
        }
        in_tok = 0
        out_tok = 0
        cost_usd = 0.0
        duration_s = 0.0
        first_ts: Optional[Tuple[float, str]] = None
        last_ts: Optional[Tuple[float, str]] = None

        for r in evs:
            etype = r["type"]
            event_counts[etype] = event_counts.get(etype, 0) + 1
            if r["node"] is not None:
                nodes.add(r["node"])
            if r["repo"] is not None:
                repos.add(r["repo"])
            if etype == "pr_opened":
                pr_opened_count += 1
            if (
                etype == "merge"
                and r["status"] == "merged"
                and r["exit_code"] == 0
                and r["state"] in (None, "merged")
            ):
                merge_count += 1
                if r["commit_sha"] is not None:
                    verified_commits.add((r["repo"], r["commit_sha"]))
            elif (
                etype == "receipt"
                and r["placement"] == "local"
                and r["status"] == "completed"
                and r["exit_code"] == 0
                and r["state"] in (None, "completed")
                and r["commit_sha"] is not None
            ):
                verified_commits.add((r["repo"], r["commit_sha"]))
            if etype == "worker_release":
                st = r["status"]
                if st in ("released", "stopped_and_released", "release_failed"):
                    worker_releases[st] += 1
                else:
                    worker_releases["other"] += 1

            if r["usage_input_tokens"] is not None:
                in_tok += int(r["usage_input_tokens"])
            if r["usage_output_tokens"] is not None:
                out_tok += int(r["usage_output_tokens"])
            if r["usage_cost_usd"] is not None:
                cost_usd += float(r["usage_cost_usd"])
            if r["usage_duration_s"] is not None:
                duration_s += float(r["usage_duration_s"])

            if r["timestamp_epoch"] is not None and r["timestamp_iso"] is not None:
                pair = (float(r["timestamp_epoch"]), str(r["timestamp_iso"]))
                if first_ts is None or pair[0] < first_ts[0]:
                    first_ts = pair
                if last_ts is None or pair[0] > last_ts[0]:
                    last_ts = pair

        skip_counts = by_run_skips[rid]
        summaries.append(
            {
                "run_id": rid,
                "total_events": len(evs),
                "event_counts": {k: event_counts[k] for k in sorted(event_counts)},
                "nodes": sorted(nodes),
                "repos": sorted(repos),
                "verified_commit_count": len(verified_commits),
                "merge_count": merge_count,
                "pr_opened_count": pr_opened_count,
                "worker_releases": worker_releases,
                "usage": {
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "cost_usd": round(cost_usd, 6),
                    "duration_s": round(duration_s, 6),
                },
                "skipped_line_count": sum(skip_counts.values()),
                "skipped_reasons": {k: skip_counts[k] for k in sorted(skip_counts)},
                "first_timestamp_iso": first_ts[1] if first_ts is not None else None,
                "last_timestamp_iso": last_ts[1] if last_ts is not None else None,
            }
        )
    return summaries
