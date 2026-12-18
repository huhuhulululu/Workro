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
import hmac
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


class _KeyFingerprint:
    """Per-scan salted HMAC fingerprint for detecting key bytes in audit lines.

    Never retains key bytes; stores only a fresh random salt, the key byte
    length, and the HMAC-SHA256 digest of the key bytes.
    """

    __slots__ = ("_salt", "_key_len", "_digest")

    def __init__(self, key_bytes: bytes) -> None:
        salt = os.urandom(16)
        self._salt = salt
        self._key_len = len(key_bytes)
        self._digest = hmac.digest(salt, key_bytes, "sha256")

    def matches_bytes(self, data: bytes) -> bool:
        key_len = self._key_len
        data_len = len(data)
        if key_len <= 0 or data_len < key_len:
            return False
        salt = self._salt
        expected = self._digest
        end = data_len - key_len + 1
        for offset in range(end):
            candidate = hmac.digest(salt, data[offset : offset + key_len], "sha256")
            if hmac.compare_digest(candidate, expected):
                return True
        return False

    def __repr__(self) -> str:
        return "<KeyFingerprint>"


def _attach_fingerprint(
    result: KeyScanResult, fingerprint: _KeyFingerprint
) -> KeyScanResult:
    object.__setattr__(result, "_key_fingerprint", fingerprint)
    return result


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


def _open_readonly_nofollow(path: str, *, dir_fd: Optional[int] = None) -> int:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    if dir_fd is not None:
        return os.open(path, flags, dir_fd=dir_fd)
    return os.open(path, flags)


def _open_dir_nofollow(path: str) -> int:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return os.open(path, flags)


def _split_path_parts(raw: str) -> Tuple[bool, List[str], bool]:
    """Split a path into ``(is_abs, components, had_dir_suffix)``.

    ``had_dir_suffix`` is True when a non-root, non-dot path ends with a
    directory-forcing suffix such as ``/`` or ``/.``.
    """
    sep = os.sep
    normalized = raw.replace(os.altsep, sep) if os.altsep else raw
    is_abs = normalized.startswith(sep)
    raw_parts = [part for part in normalized.split(sep) if part != ""]
    ends_with_sep = normalized.endswith(sep)
    ends_with_dot = len(raw_parts) > 0 and raw_parts[-1] == "."
    has_non_dot = any(part != "." for part in raw_parts)
    had_dir_suffix = has_non_dot and (ends_with_sep or ends_with_dot)
    return is_abs, raw_parts, had_dir_suffix


def _join_path_parts(is_abs: bool, parts: Sequence[str]) -> str:
    if is_abs:
        return os.sep + os.sep.join(parts) if parts else os.sep
    return os.sep.join(parts) if parts else "."


def _resolve_target_nofollow(
    raw_path: str,
) -> Tuple[Optional[str], Optional[os.stat_result], bool, Optional[str]]:
    """Inspect ``raw_path`` without following a symlink at target or across ``..``.

    Strips trailing separators and ``.`` segments so paths such as
    ``tree/link/``, ``tree/link/.``, and ``tree/link/./.`` are inspected as
    ``tree/link`` via ``os.lstat`` rather than dereferencing ``link``. Also
    verifies ``..`` steps so ``tree/link/..`` and ``tree/link/sub/..`` detect
    the symlink without following it.
    """
    is_abs, raw_parts, had_dir_suffix = _split_path_parts(raw_path)
    resolved: List[str] = []

    for part in raw_parts:
        if part == ".":
            continue
        if part == "..":
            if resolved and resolved[-1] != "..":
                if len(resolved) >= 2 and resolved[-2] != "..":
                    parent_path = _join_path_parts(is_abs, resolved[:-1])
                    try:
                        parent_st = os.lstat(parent_path)
                    except (OSError, ValueError):
                        return None, None, had_dir_suffix, "walk_error"
                    if stat.S_ISLNK(parent_st.st_mode):
                        return parent_path, parent_st, had_dir_suffix, None

                cur_path = _join_path_parts(is_abs, resolved)
                try:
                    cur_st = os.lstat(cur_path)
                except (OSError, ValueError):
                    return None, None, had_dir_suffix, "walk_error"
                if stat.S_ISLNK(cur_st.st_mode):
                    return cur_path, cur_st, had_dir_suffix, None
                if not stat.S_ISDIR(cur_st.st_mode):
                    return None, None, had_dir_suffix, "walk_error"
                resolved.pop()
            elif not is_abs:
                resolved.append("..")
            continue
        resolved.append(part)

    final_path = _join_path_parts(is_abs, resolved)
    try:
        st = os.lstat(final_path)
    except (OSError, ValueError):
        return None, None, had_dir_suffix, "walk_error"
    return final_path, st, had_dir_suffix, None


def _load_key_bytes(key_file: PathLikeStr) -> Tuple[Optional[bytes], Optional[str]]:
    """Read and validate the key file, failing closed on any policy violation."""
    raw_path = _coerce_path_str(key_file)
    if raw_path is None:
        return None, "key_file_invalid"

    resolved_path, lst, had_dir_suffix, resolve_err = _resolve_target_nofollow(raw_path)
    if resolve_err is not None or resolved_path is None or lst is None:
        return None, "key_file_unreadable"

    if had_dir_suffix or not stat.S_ISREG(lst.st_mode):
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
        fd = _open_readonly_nofollow(resolved_path)
    except (OSError, ValueError):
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


def _scan_regular_file(
    path: str,
    key_bytes: bytes,
    *,
    dir_fd: Optional[int] = None,
) -> str:
    """Scan one regular file in 1 MiB overlapping chunks without following symlinks."""
    try:
        fd = _open_readonly_nofollow(path, dir_fd=dir_fd)
    except (OSError, ValueError):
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
            if (stat.S_IMODE(fst.st_mode) & 0o444) == 0:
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

    fingerprint = _KeyFingerprint(key_bytes)

    target_paths = _coerce_scan_paths(paths)
    if target_paths is None:
        return _attach_fingerprint(
            KeyScanResult(status=STATUS_ERROR, error="invalid_paths"),
            fingerprint,
        )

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
        target, st, had_dir_suffix, resolve_err = _resolve_target_nofollow(raw_target)
        if resolve_err is not None or target is None or st is None:
            _record_error(resolve_err or "walk_error")
            continue

        target_base = os.path.basename(target)
        check_target_base = target_base not in ("", ".", "..")
        if stat.S_ISLNK(st.st_mode):
            if check_target_base and _name_contains_key(target_base, key_bytes):
                _record_hit(REDACTED_PATH_PLACEHOLDER)
            continue

        if had_dir_suffix and not stat.S_ISDIR(st.st_mode):
            if check_target_base and _name_contains_key(target_base, key_bytes):
                _record_hit(REDACTED_PATH_PLACEHOLDER)
            _record_error("walk_error")
            continue

        if stat.S_ISREG(st.st_mode):
            file_count += 1
            name_has_key = check_target_base and _name_contains_key(
                target_base, key_bytes
            )
            if name_has_key:
                _record_hit(REDACTED_PATH_PLACEHOLDER)
            outcome = _scan_regular_file(target, key_bytes)
            if outcome == STATUS_ERROR:
                _record_error("unreadable_file")
            elif outcome == STATUS_HIT and not name_has_key:
                _record_hit(_format_hit_name(target_base, key_bytes))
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
                dir_fd = _open_dir_nofollow(cur_dir)
            except (OSError, ValueError):
                _record_error("walk_error")
                continue

            try:
                try:
                    dfst = os.fstat(dir_fd)
                    if (
                        not stat.S_ISDIR(dfst.st_mode)
                        or (stat.S_IMODE(dfst.st_mode) & 0o444) == 0
                    ):
                        _record_error("walk_error")
                        continue
                    names = sorted(os.listdir(dir_fd))
                except OSError:
                    _record_error("walk_error")
                    continue

                subdirs: List[Tuple[str, str, bool]] = []
                for name in names:
                    rel_path = f"{rel_dir}/{name}" if rel_dir else name
                    entry_path = os.path.join(cur_dir, name)
                    entry_name_has_key = _name_contains_key(name, key_bytes)
                    rel_newly_has_key = entry_name_has_key or (
                        not dir_has_key and _name_contains_key(rel_path, key_bytes)
                    )
                    try:
                        est = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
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
                            (entry_path, rel_path, dir_has_key or rel_newly_has_key)
                        )
                        continue

                    if stat.S_ISREG(est.st_mode):
                        file_count += 1
                        if rel_newly_has_key:
                            _record_hit(REDACTED_PATH_PLACEHOLDER)
                        outcome = _scan_regular_file(name, key_bytes, dir_fd=dir_fd)
                        if outcome == STATUS_ERROR:
                            _record_error("unreadable_file")
                        elif outcome == STATUS_HIT and not rel_newly_has_key:
                            _record_hit(_format_hit_name(rel_path, key_bytes))
                        continue

                    if rel_newly_has_key:
                        _record_hit(REDACTED_PATH_PLACEHOLDER)
                    _record_error("non_regular_entry")

                for sub in reversed(subdirs):
                    stack.append(sub)
            finally:
                os.close(dir_fd)

    if first_error is not None:
        return _attach_fingerprint(
            KeyScanResult(
                status=STATUS_ERROR,
                hits=tuple(hits),
                file_count=file_count,
                error=first_error,
            ),
            fingerprint,
        )
    if found_hit:
        return _attach_fingerprint(
            KeyScanResult(
                status=STATUS_HIT,
                hits=tuple(hits),
                file_count=file_count,
                error=None,
            ),
            fingerprint,
        )
    return _attach_fingerprint(
        KeyScanResult(
            status=STATUS_CLEAN,
            hits=(),
            file_count=file_count,
            error=None,
        ),
        fingerprint,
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
    if not isinstance(result, KeyScanResult):
        raise ValueError("invalid KeyScanResult")
    if result.status not in VALID_STATUSES:
        raise ValueError("invalid KeyScanResult status")
    if type(result.file_count) is not int or result.file_count < 0:
        raise ValueError("invalid KeyScanResult file_count")

    fingerprint = getattr(result, "_key_fingerprint", None)
    if not isinstance(fingerprint, _KeyFingerprint):
        fingerprint = None

    if type(run_id) is not str or not _RUN_ID_RE.fullmatch(run_id):
        raise ValueError("invalid run_id")
    if fingerprint is not None and fingerprint.matches_bytes(run_id.encode("utf-8")):
        raise ValueError("invalid run_id")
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
        if fingerprint is not None and fingerprint.matches_bytes(
            cls_name.encode("utf-8")
        ):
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
    line = json.dumps(record, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    if fingerprint is not None and fingerprint.matches_bytes(line.encode("utf-8")):
        raise ValueError("audit record must not contain key material")
    return line
