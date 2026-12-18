"""Detects accidental leaks of the scoped key in artifacts returned from the
VM, provides no defense against a writer that deliberately encodes the key,
and must never be relied on for that purpose.

Base64, gzip and keys split across lines are out of scope.

Standalone stdlib-only module (Python 3.9+ compatible, Linux and macOS).
Reads the scoped key directly from a mode-0600-or-stricter regular file
owned by the current user, scans target files and directory trees in 1 MiB
chunks with ``len(key) - 1`` bytes of overlap without following symlinks,
and reports only whether the artifacts contain the key.

Output channels are fixed fields only. A :class:`KeyScanResult` holds a
status (``clean``, ``hit`` or ``error``), a hit count, a file count and an
:class:`ErrorClass` member; it stores no file name, path, caller text or
anything derived from the key or from file contents. Counts are bounded
ints, so rendering never raises. Exceptions raised out of this module are
:class:`KeyScanError` instances carrying only an :class:`ErrorClass`. The key
is never placed in argv, the environment, a return value or an exception.

A key shorter than :data:`MIN_KEY_BYTES` is refused before scanning
(``key_too_short``) without inspecting its bytes for rendering. Whenever an
accepted key occurs in the repr, str or audit text of a result, those render
as :data:`WITHHELD_RENDERING` instead, shorter than any accepted key.

Every path (key file and targets) is resolved one component at a time from
directory descriptors with ``O_NOFOLLOW``. A symlink in a supplied path or a
step that cannot be checked is an error. Directory trees are walked the same
way, each child opened relative to its parent's descriptor. Symlinks inside
the tree are scanned as link text. Where the platform offers ``O_PATH`` the
intermediate components are opened for search only, so a directory that
permits search but not listing can still be passed through.
"""

from __future__ import annotations

from collections.abc import Iterable
import enum
import json
import math
import os
import stat
import time
from typing import List, Optional, Tuple, Union

PathLikeStr = Union[str, os.PathLike]

CHUNK_SIZE: int = 1024 * 1024
MAX_KEY_BYTES: int = CHUNK_SIZE
DEFAULT_TIMEOUT_SECONDS: float = 30.0
DEFAULT_MAX_BYTES: int = 1024 * 1024 * 1024
DEFAULT_MAX_ENTRIES: int = 100_000
# Shortest key accepted for scanning. Every text a result can render is
# either built from its fixed fields (and checked against the key) or the
# withheld constant below, which is shorter than this and so can never
# contain an accepted key.
MIN_KEY_BYTES: int = 24
# Inclusive upper bound for hit_count and file_count.
MAX_COUNT: int = 10**12

STATUS_CLEAN: str = "clean"
STATUS_HIT: str = "hit"
STATUS_ERROR: str = "error"
VALID_STATUSES = frozenset({STATUS_CLEAN, STATUS_HIT, STATUS_ERROR})

RESULT_FIELDS: Tuple[str, ...] = ("status", "hit_count", "file_count", "error_class")

# The single replacement for repr, str and audit_record of a withheld result.
WITHHELD_RENDERING: str = "KeyScanResult(withheld)"

_OWNER_RW_MASK: int = 0o600
_ASCII_WHITESPACE = b" \t\n\r\v\f"


class ErrorClass(str, enum.Enum):
    """Fixed set of error classes; the only error detail ever reported.

    ``str``, ``repr`` and ``format`` of a member render its value only, so no
    rendering of a member is as long as :data:`MIN_KEY_BYTES`.
    """

    KEY_FILE_INVALID = "key_file_invalid"
    KEY_FILE_UNREADABLE = "key_file_unreadable"
    KEY_FILE_NOT_REGULAR = "key_file_not_regular"
    KEY_FILE_SYMLINK = "key_file_symlink"
    KEY_FILE_OWNER = "key_file_owner"
    KEY_FILE_PERMISSIONS = "key_file_permissions"
    KEY_FILE_TOO_LARGE = "key_file_too_large"
    KEY_FILE_EMPTY = "key_file_empty"
    KEY_TOO_SHORT = "key_too_short"
    INVALID_PATHS = "invalid_paths"
    INVALID_LIMITS = "invalid_limits"
    TARGET_SYMLINK = "target_symlink"
    WALK_ERROR = "walk_error"
    UNREADABLE_FILE = "unreadable_file"
    UNREADABLE_LINK = "unreadable_link"
    NON_REGULAR_ENTRY = "non_regular_entry"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    BYTE_LIMIT_EXCEEDED = "byte_limit_exceeded"
    ENTRY_LIMIT_EXCEEDED = "entry_limit_exceeded"
    INTERNAL_ERROR = "internal_error"
    INVALID_RESULT = "invalid_result"

    def __str__(self) -> str:
        return str.__str__(self.value)

    def __repr__(self) -> str:
        return repr(str.__str__(self.value))

    def __format__(self, format_spec: str) -> str:
        return format(str.__str__(self.value), format_spec)


_ERROR_CLASS_BY_VALUE = {member.value: member for member in ErrorClass}

assert len(WITHHELD_RENDERING) < MIN_KEY_BYTES
assert all(len(repr(member)) < MIN_KEY_BYTES for member in ErrorClass)
assert len(str(MAX_COUNT)) < MIN_KEY_BYTES


class KeyScanError(Exception):
    """The only exception raised out of this module; carries an ErrorClass only."""

    def __init__(self, error_class: ErrorClass) -> None:
        if not isinstance(error_class, ErrorClass):
            error_class = ErrorClass.INTERNAL_ERROR
        super().__init__(error_class.value)
        self.error_class = error_class

    def __str__(self) -> str:
        return self.error_class.value

    def __repr__(self) -> str:
        return f"KeyScanError({self.error_class.value!r})"


def _invalid_result() -> KeyScanError:
    return KeyScanError(ErrorClass.INVALID_RESULT)


def _coerce_count(value: object) -> int:
    if type(value) is not int or not 0 <= value <= MAX_COUNT:
        raise _invalid_result()
    return value


def _coerce_error_class(value: object) -> Optional[ErrorClass]:
    if value is None:
        return None
    if isinstance(value, ErrorClass):
        return value
    if type(value) is str and value in _ERROR_CLASS_BY_VALUE:
        return _ERROR_CLASS_BY_VALUE[value]
    raise _invalid_result()


_Fields = Tuple[str, int, int, Optional[str]]


def _render_repr(fields: _Fields) -> str:
    status, hit_count, file_count, error_class = fields
    return (
        f"KeyScanResult(status={status!r}, hit_count={hit_count}, "
        f"file_count={file_count}, error_class={error_class!r})"
    )


def _render_audit(fields: _Fields) -> str:
    status, hit_count, file_count, error_class = fields
    record = {
        "error_class": error_class,
        "file_count": file_count,
        "hit_count": hit_count,
        "status": status,
    }
    return json.dumps(record, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


class KeyScanResult:
    """Immutable scan result made of the fixed fields in :data:`RESULT_FIELDS`.

    ``status`` is ``clean``, ``hit`` or ``error``; ``error_class`` is an
    :class:`ErrorClass` member exactly when ``status`` is ``error``. An error
    result may still carry a non-zero ``hit_count``: any error outranks any
    hit. Counts are ints from 0 to :data:`MAX_COUNT`. ``repr`` and ``str``
    render these four fields and nothing else, or, for a withheld result, the
    constant :data:`WITHHELD_RENDERING`. Rendering never raises.
    """

    __slots__ = RESULT_FIELDS
    _withheld = False

    def __init__(
        self,
        status: str,
        hit_count: int = 0,
        file_count: int = 0,
        error_class: Optional[ErrorClass] = None,
    ) -> None:
        if type(status) is not str or status not in VALID_STATUSES:
            raise _invalid_result()
        hit_count = _coerce_count(hit_count)
        file_count = _coerce_count(file_count)
        error_class = _coerce_error_class(error_class)
        if (status == STATUS_ERROR) != (error_class is not None):
            raise _invalid_result()
        if status == STATUS_CLEAN and hit_count != 0:
            raise _invalid_result()
        if status == STATUS_HIT and hit_count == 0:
            raise _invalid_result()
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "hit_count", hit_count)
        object.__setattr__(self, "file_count", file_count)
        object.__setattr__(self, "error_class", error_class)

    def __setattr__(self, name: str, value: object) -> None:
        raise _invalid_result()

    def __delattr__(self, name: str) -> None:
        raise _invalid_result()

    def _fields(self) -> _Fields:
        error_class = self.error_class
        return (
            self.status,
            self.hit_count,
            self.file_count,
            None if error_class is None else error_class.value,
        )

    def __repr__(self) -> str:
        if self._withheld:
            return WITHHELD_RENDERING
        return _render_repr(self._fields())

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, KeyScanResult):
            return NotImplemented
        return self._fields() == other._fields()

    def __hash__(self) -> int:
        return hash(self._fields())

    def __reduce__(self):
        return (type(self), (self.status, self.hit_count, self.file_count, self.error_class))


class _WithheldKeyScanResult(KeyScanResult):
    """A result whose repr, str and audit text are :data:`WITHHELD_RENDERING`.

    Same fields, same validation; adds no attribute.
    """

    __slots__ = ()
    _withheld = True


def audit_record(result: KeyScanResult) -> str:
    """Return one JSON object line holding exactly the result's fixed fields.

    Takes a result only; the caller adds its own context (run id and so on)
    outside this record. For a withheld result it returns
    :data:`WITHHELD_RENDERING` instead.
    """
    if type(result) not in (KeyScanResult, _WithheldKeyScanResult):
        raise _invalid_result()
    if result._withheld:
        return WITHHELD_RENDERING
    return _render_audit(result._fields())


def _withheld(result: KeyScanResult) -> KeyScanResult:
    return _WithheldKeyScanResult(
        result.status, result.hit_count, result.file_count, result.error_class
    )


def _withhold_if_rendered(result: KeyScanResult, key_bytes: bytearray) -> KeyScanResult:
    """Withhold every rendering of ``result`` when any of them holds the key.

    The renderings are pure ASCII without backslashes, so an escaped form of
    the key (which adds a backslash or non-ASCII bytes) cannot occur in them
    unless the raw key does.
    """
    fields = result._fields()
    for text in (_render_repr(fields), _render_audit(fields)):
        if bytes(key_bytes) in text.encode("ascii"):
            return _withheld(result)
    return result


def _error_result(
    error_class: ErrorClass, hit_count: int = 0, file_count: int = 0
) -> KeyScanResult:
    return KeyScanResult(
        status=STATUS_ERROR,
        hit_count=hit_count,
        file_count=file_count,
        error_class=error_class,
    )


def _wipe(buf: bytearray) -> None:
    buf[:] = bytes(len(buf))


class _ScanBudget:
    """Shared limits for the entire call."""

    __slots__ = ("deadline", "bytes_left", "entries_left")

    def __init__(self, timeout_seconds: float, max_bytes: int, max_entries: int) -> None:
        if (
            type(timeout_seconds) not in (int, float)
            or timeout_seconds < 0
            or type(max_bytes) is not int
            or max_bytes < 0
            or type(max_entries) is not int
            or not 0 <= max_entries <= MAX_COUNT
        ):
            raise KeyScanError(ErrorClass.INVALID_LIMITS)
        try:
            deadline = time.monotonic() + timeout_seconds
        except OverflowError:
            raise KeyScanError(ErrorClass.INVALID_LIMITS) from None
        if not math.isfinite(deadline):
            raise KeyScanError(ErrorClass.INVALID_LIMITS)
        self.deadline = deadline
        self.bytes_left = max_bytes
        self.entries_left = max_entries

    def check_time(self) -> None:
        if time.monotonic() >= self.deadline:
            raise KeyScanError(ErrorClass.DEADLINE_EXCEEDED)

    def visit_entry(self) -> None:
        self.check_time()
        if self.entries_left == 0:
            raise KeyScanError(ErrorClass.ENTRY_LIMIT_EXCEEDED)
        self.entries_left -= 1

    def read_size(self, size: int) -> int:
        self.check_time()
        # Probe at most one byte beyond the budget to distinguish EOF from
        # a file that exceeds the remaining allowance.
        return min(size, self.bytes_left + 1)

    def add_bytes(self, size: int) -> None:
        self.check_time()
        if size > self.bytes_left:
            raise KeyScanError(ErrorClass.BYTE_LIMIT_EXCEEDED)
        self.bytes_left -= size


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


def _cloexec(flags: int) -> int:
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    return flags


def _open_readonly_nofollow(path: str, *, dir_fd: Optional[int] = None) -> int:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    flags = _cloexec(flags)
    if dir_fd is not None:
        return os.open(path, flags, dir_fd=dir_fd)
    return os.open(path, flags)


def _open_dir_nofollow(path: str, *, dir_fd: Optional[int] = None) -> int:
    """Open one directory, relative to ``dir_fd`` when given, never via a symlink."""
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    flags = _cloexec(flags)
    if dir_fd is not None:
        return os.open(path, flags, dir_fd=dir_fd)
    return os.open(path, flags)


def _open_search_nofollow(path: str, *, dir_fd: Optional[int] = None) -> int:
    """Open one directory for path lookups only, never via a symlink.

    Uses ``O_PATH`` where available, which needs search permission on the
    parent but no read permission on the directory itself; elsewhere falls
    back to a read-only open (which then fails closed on unlistable steps).
    """
    o_path = getattr(os, "O_PATH", 0)
    if not o_path:
        return _open_dir_nofollow(path, dir_fd=dir_fd)
    flags = o_path
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    flags = _cloexec(flags)
    fd = os.open(path, flags, dir_fd=dir_fd) if dir_fd is not None else os.open(path, flags)
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise NotADirectoryError(20, "Not a directory")
    except OSError:
        os.close(fd)
        raise
    return fd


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


_KIND_DIR = "dir"
_KIND_LEAF = "leaf"
_KIND_SYMLINK = "symlink"


class _Resolved:
    """Outcome of a no-follow path resolution.

    ``fd`` is owned by the caller: for ``dir`` it is the directory itself, for
    ``leaf`` it is the parent directory holding ``name``; ``symlink`` has none.
    """

    __slots__ = ("kind", "fd", "name", "st", "had_dir_suffix")

    def __init__(
        self,
        kind: str,
        fd: Optional[int],
        name: str,
        st: os.stat_result,
        had_dir_suffix: bool,
    ) -> None:
        self.kind = kind
        self.fd = fd
        self.name = name
        self.st = st
        self.had_dir_suffix = had_dir_suffix

    def close(self) -> None:
        fd = self.fd
        self.fd = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def __repr__(self) -> str:
        return "<_Resolved>"


def _resolve_nofollow(
    raw_path: str, budget: _ScanBudget
) -> Tuple[Optional[_Resolved], Optional[str]]:
    """Resolve ``raw_path`` one component at a time without following symlinks.

    Every directory component is opened relative to its parent's descriptor
    with ``O_NOFOLLOW | O_DIRECTORY``, so no symlink anywhere in the path is
    ever traversed. A symlink component stops resolution and is reported as
    ``symlink``. Every ``..`` step is checked against the directory it leaves.
    The lookup of ``..`` must succeed there and land on the parent already
    held open. Any component that cannot be checked is an error.
    """
    budget.check_time()
    is_abs, raw_parts, had_dir_suffix = _split_path_parts(raw_path)
    parts = [part for part in raw_parts if part != "."]

    try:
        base_fd = _open_search_nofollow(os.sep if is_abs else ".")
    except (OSError, ValueError):
        return None, "walk_error"

    stack: List[Tuple[int, str]] = [(base_fd, "")]
    try:
        last_index = len(parts) - 1
        for index, part in enumerate(parts):
            budget.check_time()
            top_fd = stack[-1][0]
            if part == "..":
                try:
                    up_st = os.stat("..", dir_fd=top_fd, follow_symlinks=False)
                except (OSError, ValueError):
                    return None, "walk_error"
                if len(stack) > 1:
                    try:
                        parent_st = os.fstat(stack[-2][0])
                    except OSError:
                        return None, "walk_error"
                    if not os.path.samestat(up_st, parent_st):
                        return None, "walk_error"
                    os.close(stack.pop()[0])
                else:
                    try:
                        up_fd = _open_search_nofollow("..", dir_fd=top_fd)
                    except (OSError, ValueError):
                        return None, "walk_error"
                    stack.append((up_fd, ""))
                    try:
                        opened_st = os.fstat(up_fd)
                    except OSError:
                        return None, "walk_error"
                    if not os.path.samestat(up_st, opened_st):
                        return None, "walk_error"
                    stack.pop(0)
                    os.close(top_fd)
                continue

            if index != last_index:
                # Intermediate component: it must be a real directory. The
                # no-follow open is atomic, so a symlink is never traversed.
                try:
                    child_fd = _open_search_nofollow(part, dir_fd=top_fd)
                except (OSError, ValueError):
                    try:
                        part_st = os.stat(part, dir_fd=top_fd, follow_symlinks=False)
                    except (OSError, ValueError):
                        return None, "walk_error"
                    if stat.S_ISLNK(part_st.st_mode):
                        return (
                            _Resolved(_KIND_SYMLINK, None, part, part_st, had_dir_suffix),
                            None,
                        )
                    return None, "walk_error"
                stack.append((child_fd, part))
                continue

            try:
                leaf_st = os.lstat(part, dir_fd=top_fd)
            except (OSError, ValueError):
                return None, "walk_error"
            if stat.S_ISLNK(leaf_st.st_mode):
                return (
                    _Resolved(_KIND_SYMLINK, None, part, leaf_st, had_dir_suffix),
                    None,
                )
            if stat.S_ISDIR(leaf_st.st_mode):
                try:
                    child_fd = _open_dir_nofollow(part, dir_fd=top_fd)
                except (OSError, ValueError):
                    return None, "walk_error"
                stack.append((child_fd, part))
                try:
                    opened_st = os.fstat(child_fd)
                except OSError:
                    return None, "walk_error"
                if not os.path.samestat(leaf_st, opened_st):
                    return None, "walk_error"
                continue
            parent_fd, _ = stack.pop()
            return _Resolved(_KIND_LEAF, parent_fd, part, leaf_st, had_dir_suffix), None

        # The final directory is walked, so it must be open for reading: reopen
        # it through its own entry "." and check it is the same directory.
        budget.check_time()
        top_fd, dir_name = stack[-1]
        try:
            dir_fd = _open_dir_nofollow(".", dir_fd=top_fd)
        except (OSError, ValueError):
            return None, "walk_error"
        try:
            dir_st = os.fstat(dir_fd)
            same = os.path.samestat(dir_st, os.fstat(top_fd))
        except OSError:
            same = False
        if not same:
            os.close(dir_fd)
            return None, "walk_error"
        return _Resolved(_KIND_DIR, dir_fd, dir_name, dir_st, had_dir_suffix), None
    finally:
        for fd, _ in stack:
            try:
                os.close(fd)
            except OSError:
                pass

def _read_key_fd(
    fd: int, budget: _ScanBudget
) -> Tuple[Optional[bytearray], Optional[ErrorClass]]:
    """Read and validate the key, wiping the read buffer before returning."""
    try:
        fh = os.fdopen(fd, "rb", buffering=0)
    except OSError:
        os.close(fd)
        return None, ErrorClass.KEY_FILE_UNREADABLE

    buf = bytearray(MAX_KEY_BYTES + 1)
    try:
        with fh:
            total = 0
            with memoryview(buf) as view:
                while total < len(buf):
                    size = budget.read_size(len(buf) - total)
                    count = fh.readinto(view[total:total + size])
                    budget.add_bytes(count or 0)
                    if not count:
                        break
                    total += count

        if total > MAX_KEY_BYTES:
            return None, ErrorClass.KEY_FILE_TOO_LARGE
        end = total
        while end > 0 and buf[end - 1] in _ASCII_WHITESPACE:
            end -= 1
        if end == 0:
            return None, ErrorClass.KEY_FILE_EMPTY
        with memoryview(buf)[:end] as key:
            if any(byte <= 0x20 or byte == 0x7F or byte == ord("=") for byte in key):
                return None, ErrorClass.KEY_FILE_INVALID
            return bytearray(key), None
    except OSError:
        return None, ErrorClass.KEY_FILE_UNREADABLE
    finally:
        _wipe(buf)


def _load_key_bytes(
    key_file: PathLikeStr, budget: _ScanBudget
) -> Tuple[Optional[bytearray], Optional[ErrorClass]]:
    """Read and validate the key file, failing closed on any policy violation."""
    raw_path = _coerce_path_str(key_file)
    if raw_path is None:
        return None, ErrorClass.KEY_FILE_INVALID

    resolved, resolve_err = _resolve_nofollow(raw_path, budget)
    if resolve_err is not None or resolved is None:
        return None, ErrorClass.KEY_FILE_UNREADABLE

    try:
        budget.check_time()
        lst = resolved.st
        if resolved.kind == _KIND_SYMLINK:
            return None, ErrorClass.KEY_FILE_SYMLINK
        if (
            resolved.kind != _KIND_LEAF
            or resolved.had_dir_suffix
            or not stat.S_ISREG(lst.st_mode)
        ):
            return None, ErrorClass.KEY_FILE_NOT_REGULAR

        current_uid = os.geteuid()
        if lst.st_uid != current_uid:
            return None, ErrorClass.KEY_FILE_OWNER

        lmode = stat.S_IMODE(lst.st_mode)
        if (lmode & ~_OWNER_RW_MASK) != 0:
            return None, ErrorClass.KEY_FILE_PERMISSIONS
        if (lmode & stat.S_IRUSR) == 0:
            return None, ErrorClass.KEY_FILE_UNREADABLE

        try:
            fd = _open_readonly_nofollow(resolved.name, dir_fd=resolved.fd)
        except (OSError, ValueError):
            return None, ErrorClass.KEY_FILE_UNREADABLE
    finally:
        resolved.close()

    try:
        fst = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None, ErrorClass.KEY_FILE_UNREADABLE
    check: Optional[ErrorClass] = None
    if not stat.S_ISREG(fst.st_mode) or not os.path.samestat(lst, fst):
        check = ErrorClass.KEY_FILE_NOT_REGULAR
    elif fst.st_uid != current_uid:
        check = ErrorClass.KEY_FILE_OWNER
    elif (stat.S_IMODE(fst.st_mode) & ~_OWNER_RW_MASK) != 0:
        check = ErrorClass.KEY_FILE_PERMISSIONS
    elif (stat.S_IMODE(fst.st_mode) & stat.S_IRUSR) == 0:
        check = ErrorClass.KEY_FILE_UNREADABLE
    elif fst.st_size > MAX_KEY_BYTES:
        check = ErrorClass.KEY_FILE_TOO_LARGE
    if check is not None:
        os.close(fd)
        return None, check
    return _read_key_fd(fd, budget)


def _name_contains_key(name: str, key_bytes: bytearray) -> bool:
    return key_bytes in os.fsencode(name)


def _scan_regular_file(
    path: str,
    key_bytes: bytearray,
    budget: _ScanBudget,
    *,
    dir_fd: Optional[int] = None,
    expected: Optional[os.stat_result] = None,
) -> str:
    """Scan one regular file in 1 MiB overlapping chunks without following symlinks.

    Reading continues after a hit, subject to the scan limits, so a later
    read error still makes the outcome an error.
    """
    budget.check_time()
    try:
        fd = _open_readonly_nofollow(path, dir_fd=dir_fd)
    except (OSError, ValueError):
        return STATUS_ERROR

    try:
        fh = os.fdopen(fd, "rb", buffering=0)
    except OSError:
        os.close(fd)
        return STATUS_ERROR

    overlap = len(key_bytes) - 1
    found = False
    try:
        with fh:
            fst = os.fstat(fh.fileno())
            if not stat.S_ISREG(fst.st_mode):
                return STATUS_ERROR
            if expected is not None and not os.path.samestat(expected, fst):
                return STATUS_ERROR
            if (stat.S_IMODE(fst.st_mode) & 0o444) == 0:
                return STATUS_ERROR
            tail = b""
            while True:
                chunk = fh.read(budget.read_size(CHUNK_SIZE))
                budget.add_bytes(len(chunk))
                if not chunk:
                    return STATUS_HIT if found else STATUS_CLEAN
                buf = tail + chunk
                if not found and key_bytes in buf:
                    found = True
                tail = buf[-overlap:] if overlap > 0 else b""
    except OSError:
        return STATUS_ERROR


def _coerce_scan_paths(
    paths: Iterable[PathLikeStr], budget: _ScanBudget
) -> Optional[List[str]]:
    if isinstance(paths, (str, bytes, bytearray, os.PathLike)) or not isinstance(
        paths, Iterable
    ):
        return None
    coerced: List[str] = []
    for item in paths:
        budget.visit_entry()
        raw = _coerce_path_str(item)
        if raw is None:
            return None
        coerced.append(raw)
    if not coerced:
        return None
    return coerced


class _Tally:
    """Mutable scan counters; never holds names, paths or key bytes."""

    __slots__ = ("hit_count", "file_count", "first_error")

    def __init__(self) -> None:
        self.hit_count = 0
        self.file_count = 0
        self.first_error: Optional[ErrorClass] = None

    def hit(self) -> None:
        self.hit_count += 1

    def error(self, error_class: ErrorClass) -> None:
        if self.first_error is None:
            self.first_error = error_class

    def result(self) -> KeyScanResult:
        if self.first_error is not None:
            return _error_result(self.first_error, self.hit_count, self.file_count)
        if self.hit_count:
            return KeyScanResult(
                status=STATUS_HIT,
                hit_count=self.hit_count,
                file_count=self.file_count,
            )
        return KeyScanResult(status=STATUS_CLEAN, file_count=self.file_count)


def _walk(
    root_fd: int,
    root_has_key: bool,
    key_bytes: bytearray,
    tally: _Tally,
    budget: _ScanBudget,
) -> None:
    """Walk the tree under ``root_fd``; takes ownership of ``root_fd``.

    Each subdirectory is opened relative to its parent's descriptor with
    no-follow and checked against the entry seen while listing, so a swapped
    ancestor or entry can never lead outside the tree. Relative paths are
    kept only to detect a key that spans a path separator; they never leave
    this function.
    """
    frames: List[Tuple[int, List[Tuple[str, str, bool, os.stat_result]]]] = []

    def _enter(dir_fd: int, rel_dir: str, dir_has_key: bool) -> None:
        subdirs: List[Tuple[str, str, bool, os.stat_result]] = []
        frames.append((dir_fd, subdirs))
        try:
            budget.check_time()
            dfst = os.fstat(dir_fd)
            if (
                not stat.S_ISDIR(dfst.st_mode)
                or (stat.S_IMODE(dfst.st_mode) & 0o444) == 0
            ):
                raise OSError("not a readable directory")
            names = []
            with os.scandir(dir_fd) as entries:
                for entry in entries:
                    budget.visit_entry()
                    names.append(entry.name)
        except OSError:
            tally.error(ErrorClass.WALK_ERROR)
            return

        for name in sorted(names):
            budget.check_time()
            rel_path = f"{rel_dir}/{name}" if rel_dir else name
            name_hit = _name_contains_key(name, key_bytes) or (
                not dir_has_key and _name_contains_key(rel_path, key_bytes)
            )
            try:
                est = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                if name_hit:
                    tally.hit()
                tally.error(ErrorClass.WALK_ERROR)
                continue

            if stat.S_ISLNK(est.st_mode):
                budget.check_time()
                try:
                    link_text = os.readlink(os.fsencode(name), dir_fd=dir_fd)
                except OSError:
                    tally.error(ErrorClass.UNREADABLE_LINK)
                else:
                    budget.add_bytes(len(link_text))
                    name_hit = name_hit or key_bytes in link_text
                if name_hit:
                    tally.hit()
                continue

            if stat.S_ISDIR(est.st_mode):
                if name_hit:
                    tally.hit()
                subdirs.append((name, rel_path, dir_has_key or name_hit, est))
                continue

            if stat.S_ISREG(est.st_mode):
                tally.file_count += 1
                outcome = _scan_regular_file(
                    name, key_bytes, budget, dir_fd=dir_fd, expected=est
                )
                if name_hit or outcome == STATUS_HIT:
                    tally.hit()
                if outcome == STATUS_ERROR:
                    tally.error(ErrorClass.UNREADABLE_FILE)
                continue

            if name_hit:
                tally.hit()
            tally.error(ErrorClass.NON_REGULAR_ENTRY)

        subdirs.reverse()

    try:
        _enter(root_fd, "", root_has_key)
        while frames:
            budget.check_time()
            parent_fd, pending = frames[-1]
            if not pending:
                frames.pop()
                os.close(parent_fd)
                continue
            name, rel_path, has_key, est = pending.pop()
            try:
                child_fd = _open_dir_nofollow(name, dir_fd=parent_fd)
            except (OSError, ValueError):
                tally.error(ErrorClass.WALK_ERROR)
                continue
            try:
                same = os.path.samestat(est, os.fstat(child_fd))
            except OSError:
                same = False
            if not same:
                os.close(child_fd)
                tally.error(ErrorClass.WALK_ERROR)
                continue
            _enter(child_fd, rel_path, has_key)
    finally:
        for frame in frames:
            try:
                os.close(frame[0])
            except OSError:
                pass


def _scan_target(
    raw_target: str, key_bytes: bytearray, tally: _Tally, budget: _ScanBudget
) -> None:
    resolved, resolve_err = _resolve_nofollow(raw_target, budget)
    if resolve_err is not None or resolved is None:
        tally.error(ErrorClass.WALK_ERROR)
        return

    try:
        budget.check_time()
        st = resolved.st
        target_base = resolved.name
        base_hit = target_base not in ("", ".", "..") and _name_contains_key(
            target_base, key_bytes
        )

        if resolved.kind == _KIND_SYMLINK:
            if base_hit:
                tally.hit()
            tally.error(ErrorClass.TARGET_SYMLINK)
            return

        if resolved.kind == _KIND_DIR:
            if base_hit:
                tally.hit()
            root_fd = resolved.fd
            resolved.fd = None
            if root_fd is not None:
                _walk(root_fd, base_hit, key_bytes, tally, budget)
            return

        if resolved.had_dir_suffix:
            if base_hit:
                tally.hit()
            tally.error(ErrorClass.WALK_ERROR)
            return

        if stat.S_ISREG(st.st_mode):
            tally.file_count += 1
            outcome = _scan_regular_file(
                target_base, key_bytes, budget, dir_fd=resolved.fd, expected=st
            )
            if base_hit or outcome == STATUS_HIT:
                tally.hit()
            if outcome == STATUS_ERROR:
                tally.error(ErrorClass.UNREADABLE_FILE)
            return

        if base_hit:
            tally.hit()
        tally.error(ErrorClass.NON_REGULAR_ENTRY)
    finally:
        resolved.close()


def _scan(
    key_file: PathLikeStr, paths: Iterable[PathLikeStr], budget: _ScanBudget
) -> KeyScanResult:
    budget.check_time()
    key_bytes, key_err = _load_key_bytes(key_file, budget)
    if key_bytes is None:
        budget.check_time()
        result = _error_result(key_err or ErrorClass.KEY_FILE_INVALID)
        if key_err is ErrorClass.KEY_FILE_EMPTY:
            # The key file holds no key bytes: there is no key.
            return result
        # The key was not read (or not fully), so its bytes cannot be checked
        # against the rendering: withhold it unconditionally.
        return _withheld(result)

    try:
        budget.check_time()
        if len(key_bytes) < MIN_KEY_BYTES:
            return _error_result(ErrorClass.KEY_TOO_SHORT)
        tally = _Tally()
        try:
            target_paths = _coerce_scan_paths(paths, budget)
            budget.check_time()
            if target_paths is None:
                result = _error_result(ErrorClass.INVALID_PATHS)
            else:
                for raw_target in target_paths:
                    _scan_target(raw_target, key_bytes, tally, budget)
                budget.check_time()
                result = tally.result()
        except KeyScanError as exc:
            result = _error_result(exc.error_class, tally.hit_count, tally.file_count)
        return _withhold_if_rendered(result, key_bytes)
    finally:
        _wipe(key_bytes)


def scan_for_key(
    key_file: PathLikeStr,
    paths: Iterable[PathLikeStr],
    *,
    timeout_seconds: Optional[float] = None,
    max_bytes: Optional[int] = None,
    max_entries: Optional[int] = None,
) -> KeyScanResult:
    """Scan ``paths`` in process for key material loaded from ``key_file``.

    Returns a :class:`KeyScanResult` holding only its fixed fields. The status
    is ``error`` on an unreadable, empty, too short or badly protected key
    file, a missing target, an unreadable file, an unverifiable path step or
    a walk error, even when another file hits. A symlink in any component of
    a supplied key or target path is refused. Trailing ASCII whitespace is
    removed from the key. The remaining key must be free of equals signs,
    spaces and ASCII control bytes.

    A file, directory or symlink whose name holds the key counts as a hit, as
    does a regular file whose contents hold it or a symlink whose link text
    holds it. Each entry counts as a hit at most once. Only regular files
    contribute to the file count.

    The monotonic timeout and byte and entry caps default to
    :data:`DEFAULT_TIMEOUT_SECONDS`, :data:`DEFAULT_MAX_BYTES` and
    :data:`DEFAULT_MAX_ENTRIES`. The byte cap covers the key file, regular
    artifacts and link text. The entry cap covers supplied targets and
    their descendants. Exceeding a limit stops the scan with its own error
    class. A file read may probe one byte past the byte cap to confirm EOF,
    and link text arrives in a single OS-bounded read. The timeout is
    checked around scan operations and cannot interrupt a filesystem call
    already in progress.

    A key shorter than :data:`MIN_KEY_BYTES` gives an ``error`` result with
    ``ErrorClass.KEY_TOO_SHORT`` before any target is scanned, rendered
    without reading the key bytes. When an accepted key occurs in the repr,
    str or audit text of a result, all three render as
    :data:`WITHHELD_RENDERING`; the fields stay correct. Results for key files
    refused before their key was read, and internal errors, are always
    withheld. This function never raises.
    """
    try:
        budget = _ScanBudget(
            DEFAULT_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds,
            DEFAULT_MAX_BYTES if max_bytes is None else max_bytes,
            DEFAULT_MAX_ENTRIES if max_entries is None else max_entries,
        )
        return _scan(key_file, paths, budget)
    except KeyScanError as exc:
        return _withheld(_error_result(exc.error_class))
    except Exception:  # noqa: BLE001 - fail closed; never let detail escape.
        # Leaving this block drops the exception and its traceback, whose
        # frames may reference paths or the key buffer.
        pass
    return _withheld(_error_result(ErrorClass.INTERNAL_ERROR))
