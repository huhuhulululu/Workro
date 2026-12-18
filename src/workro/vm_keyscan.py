"""In-process key leak scanner for VM writer artifacts.

Standalone stdlib-only module (Python 3.9+ compatible, Linux and macOS).
Reads the gateway key directly from a mode-0600-or-stricter regular file
owned by the current user, scans target files and directory trees in 1 MiB
chunks with ``len(key) - 1`` bytes of overlap without following symlinks,
and never exposes key bytes in argv, environment, return values, repr,
formatted records, or exceptions.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import json
import os
import re
import stat
from typing import List, Optional, Tuple, Union

PathLikeStr = Union[str, os.PathLike]

CHUNK_SIZE: int = 1024 * 1024
MAX_REPORTED_HITS: int = 5
MAX_KEY_BYTES: int = CHUNK_SIZE
REDACTED_PATH_PLACEHOLDER: str = "<redacted-path>"

STATUS_CLEAN: str = "clean"
STATUS_HIT: str = "hit"
STATUS_ERROR: str = "error"
VALID_STATUSES = frozenset({STATUS_CLEAN, STATUS_HIT, STATUS_ERROR})

DEFAULT_ARTIFACT_CLASSES: Tuple[str, ...] = (
    "patch",
    "run_json",
    "ledger",
    "spec",
    "tarball_base",
    "tarball_staged",
    "logs",
)

_OWNER_RW_MASK: int = 0o600
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ARTIFACT_CLASS_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


@dataclass(frozen=True)
class KeyScanResult:
    """Result of scanning VM writer artifacts for a gateway key."""

    status: str
    hits: Tuple[str, ...] = ()
    file_count: int = 0
    error: Optional[str] = None


def _coerce_path_str(value: object) -> Optional[str]:
    if isinstance(value, str):
        raw = value
    elif isinstance(value, os.PathLike):
        try:
            fspath = os.fspath(value)
        except TypeError:
            return None
        if not isinstance(fspath, str):
            return None
        raw = fspath
    else:
        return None
    if not raw or "\x00" in raw:
        return None
    return raw


def _open_readonly_nofollow(path: str) -> int:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    return os.open(path, flags)


def _strip_trailing_sep(raw: str) -> str:
    stripped = raw.rstrip(os.sep)
    if os.altsep:
        stripped = stripped.rstrip(os.altsep)
    return stripped if stripped else raw[0]


def _load_key_bytes(key_file: PathLikeStr) -> Tuple[Optional[bytes], Optional[str]]:
    """Read and validate the key file, failing closed on any policy violation."""
    raw_path = _coerce_path_str(key_file)
    if raw_path is None:
        return None, "key_file_invalid"
    raw_path = _strip_trailing_sep(raw_path)

    try:
        lst = os.lstat(raw_path)
    except OSError:
        return None, "key_file_unreadable"

    if not stat.S_ISREG(lst.st_mode):
        return None, "key_file_not_regular"

    current_uid = os.geteuid()
    if lst.st_uid != current_uid:
        return None, "key_file_owner"

    lmode = stat.S_IMODE(lst.st_mode)
    if (lmode & ~_OWNER_RW_MASK) != 0:
        return None, "key_file_permissions"
    if (lmode & stat.S_IRUSR) == 0:
        return None, "key_file_unreadable"

    try:
        fd = _open_readonly_nofollow(raw_path)
    except OSError:
        return None, "key_file_unreadable"

    try:
        fh = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return None, "key_file_unreadable"

    try:
        with fh:
            fst = os.fstat(fh.fileno())
            if not stat.S_ISREG(fst.st_mode) or not os.path.samestat(lst, fst):
                return None, "key_file_not_regular"
            if fst.st_uid != current_uid:
                return None, "key_file_owner"
            fmode = stat.S_IMODE(fst.st_mode)
            if (fmode & ~_OWNER_RW_MASK) != 0:
                return None, "key_file_permissions"
            if (fmode & stat.S_IRUSR) == 0:
                return None, "key_file_unreadable"
            if fst.st_size > MAX_KEY_BYTES:
                return None, "key_file_too_large"
            raw_bytes = fh.read(MAX_KEY_BYTES + 1)
    except OSError:
        return None, "key_file_unreadable"

    if len(raw_bytes) > MAX_KEY_BYTES:
        return None, "key_file_too_large"

    key_bytes = raw_bytes.strip()
    if not key_bytes:
        return None, "key_file_empty"
    return key_bytes, None


def _name_contains_key(name: str, key_bytes: bytes) -> bool:
    return key_bytes in os.fsencode(name)


def _format_hit_name(rel_path: str, key_bytes: bytes) -> str:
    if _name_contains_key(rel_path, key_bytes):
        return REDACTED_PATH_PLACEHOLDER
    safe = rel_path.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    if key_bytes in os.fsencode(safe):
        return REDACTED_PATH_PLACEHOLDER
    return safe


def _scan_regular_file(path: str, key_bytes: bytes) -> str:
    """Scan one regular file in 1 MiB overlapping chunks without following symlinks."""
    try:
        fd = _open_readonly_nofollow(path)
    except OSError:
        return STATUS_ERROR

    try:
        fh = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return STATUS_ERROR

    overlap = len(key_bytes) - 1
    try:
        with fh:
            fst = os.fstat(fh.fileno())
            if not stat.S_ISREG(fst.st_mode):
                return STATUS_ERROR
            if stat.S_IMODE(fst.st_mode) == 0:
                return STATUS_ERROR
            tail = b""
            while True:
                chunk = fh.read(CHUNK_SIZE)
                if not chunk:
                    return STATUS_CLEAN
                buf = tail + chunk
                if key_bytes in buf:
                    return STATUS_HIT
                if overlap > 0:
                    tail = buf[-overlap:]
    except OSError:
        return STATUS_ERROR


def _coerce_scan_paths(paths: Iterable[PathLikeStr]) -> Optional[List[str]]:
    if isinstance(paths, (str, bytes, bytearray, os.PathLike)) or not isinstance(
        paths, Iterable
    ):
        return None
    coerced: List[str] = []
    for item in paths:
        raw = _coerce_path_str(item)
        if raw is None:
            return None
        coerced.append(raw)
    if not coerced:
        return None
    return coerced


def scan_for_key(
    key_file: PathLikeStr,
    paths: Iterable[PathLikeStr],
) -> KeyScanResult:
    """Scan ``paths`` in process for key material loaded from ``key_file``.

    Returns a :class:`KeyScanResult` whose ``status`` is one of ``"clean"``,
    ``"hit"`` (with up to :data:`MAX_REPORTED_HITS` redacted relative names),
    or ``"error"``. Fails closed on unreadable or invalid key files, missing
    targets, unreadable files, or directory walk errors. Symlinks are never
    followed.
    """
    key_bytes, key_err = _load_key_bytes(key_file)
    if key_bytes is None:
        return KeyScanResult(status=STATUS_ERROR, error=key_err or "key_file_invalid")

    target_paths = _coerce_scan_paths(paths)
    if target_paths is None:
        return KeyScanResult(status=STATUS_ERROR, error="invalid_paths")

    hits: List[str] = []
    found_hit = False
    file_count = 0
    first_error: Optional[str] = None

    def _record_hit(label: str) -> None:
        nonlocal found_hit
        found_hit = True
        if len(hits) < MAX_REPORTED_HITS:
            hits.append(label)

    def _record_error(code: str) -> None:
        nonlocal first_error
        if first_error is None:
            first_error = code

    for raw_target in target_paths:
        target = _strip_trailing_sep(raw_target)
        try:
            st = os.lstat(target)
        except OSError:
            _record_error("walk_error")
            continue

        target_base = os.path.basename(os.path.normpath(target))
        check_target_base = target_base not in ("", ".", "..")
        if stat.S_ISLNK(st.st_mode):
            if check_target_base and _name_contains_key(target_base, key_bytes):
                _record_hit(REDACTED_PATH_PLACEHOLDER)
            continue

        if stat.S_ISREG(st.st_mode):
            file_count += 1
            if check_target_base and _name_contains_key(target_base, key_bytes):
                _record_hit(REDACTED_PATH_PLACEHOLDER)
                continue
            outcome = _scan_regular_file(target, key_bytes)
            if outcome == STATUS_HIT:
                _record_hit(_format_hit_name(target_base, key_bytes))
            elif outcome == STATUS_ERROR:
                _record_error("unreadable_file")
            continue

        if not stat.S_ISDIR(st.st_mode):
            if check_target_base and _name_contains_key(target_base, key_bytes):
                _record_hit(REDACTED_PATH_PLACEHOLDER)
            _record_error("non_regular_entry")
            continue

        root_has_key = check_target_base and _name_contains_key(target_base, key_bytes)
        if root_has_key:
            _record_hit(REDACTED_PATH_PLACEHOLDER)

        stack: List[Tuple[str, str, bool]] = [(target, "", root_has_key)]
        while stack:
            cur_dir, rel_dir, dir_has_key = stack.pop()
            try:
                with os.scandir(cur_dir) as it:
                    entries = sorted(it, key=lambda entry: entry.name)
            except OSError:
                _record_error("walk_error")
                continue

            subdirs: List[Tuple[str, str, bool]] = []
            for entry in entries:
                rel_path = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
                entry_name_has_key = _name_contains_key(entry.name, key_bytes)
                rel_newly_has_key = entry_name_has_key or (
                    not dir_has_key and _name_contains_key(rel_path, key_bytes)
                )
                try:
                    est = entry.stat(follow_symlinks=False)
                except OSError:
                    if rel_newly_has_key:
                        _record_hit(REDACTED_PATH_PLACEHOLDER)
                    _record_error("walk_error")
                    continue

                if stat.S_ISLNK(est.st_mode):
                    if rel_newly_has_key:
                        _record_hit(REDACTED_PATH_PLACEHOLDER)
                    continue

                if stat.S_ISDIR(est.st_mode):
                    if rel_newly_has_key:
                        _record_hit(REDACTED_PATH_PLACEHOLDER)
                    subdirs.append(
                        (entry.path, rel_path, dir_has_key or rel_newly_has_key)
                    )
                    continue

                if stat.S_ISREG(est.st_mode):
                    file_count += 1
                    if rel_newly_has_key:
                        _record_hit(REDACTED_PATH_PLACEHOLDER)
                        continue
                    outcome = _scan_regular_file(entry.path, key_bytes)
                    if outcome == STATUS_HIT:
                        _record_hit(_format_hit_name(rel_path, key_bytes))
                    elif outcome == STATUS_ERROR:
                        _record_error("unreadable_file")
                    continue

                if rel_newly_has_key:
                    _record_hit(REDACTED_PATH_PLACEHOLDER)
                _record_error("non_regular_entry")

            for sub in reversed(subdirs):
                stack.append(sub)

    if found_hit:
        return KeyScanResult(
            status=STATUS_HIT,
            hits=tuple(hits),
            file_count=file_count,
            error=None,
        )
    if first_error is not None:
        return KeyScanResult(
            status=STATUS_ERROR,
            hits=(),
            file_count=file_count,
            error=first_error,
        )
    return KeyScanResult(
        status=STATUS_CLEAN,
        hits=(),
        file_count=file_count,
        error=None,
    )


def format_zero_hit_record(
    run_id: str,
    result: KeyScanResult,
    *,
    artifact_classes: Sequence[str] = DEFAULT_ARTIFACT_CLASSES,
) -> str:
    """Format one single-line keyscan audit record for a run.

    Names ``run_id``, the scanned ``artifact_classes``, ``file_count``, and
    ``result`` status. Never includes key bytes, hit paths, or artifact
    contents.
    """
    if type(run_id) is not str or not _RUN_ID_RE.fullmatch(run_id):
        raise ValueError("invalid run_id")
    if not isinstance(result, KeyScanResult):
        raise ValueError("invalid KeyScanResult")
    if result.status not in VALID_STATUSES:
        raise ValueError("invalid KeyScanResult status")
    if type(result.file_count) is not int or result.file_count < 0:
        raise ValueError("invalid KeyScanResult file_count")
    if isinstance(artifact_classes, (str, bytes, bytearray)) or not isinstance(
        artifact_classes, Sequence
    ):
        raise ValueError("invalid artifact_classes")
    if len(artifact_classes) == 0:
        raise ValueError("artifact_classes must not be empty")

    validated_classes: List[str] = []
    seen = set()
    for cls_name in artifact_classes:
        if type(cls_name) is not str or not _ARTIFACT_CLASS_RE.fullmatch(cls_name):
            raise ValueError("invalid artifact class name")
        if cls_name in seen:
            raise ValueError("duplicate artifact class name")
        seen.add(cls_name)
        validated_classes.append(cls_name)

    record = {
        "artifact_classes": validated_classes,
        "file_count": result.file_count,
        "result": result.status,
        "run_id": run_id,
    }
    return json.dumps(record, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
