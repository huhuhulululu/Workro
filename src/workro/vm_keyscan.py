"""In-process key leak scanner for VM writer artifacts.

Standalone stdlib-only module (Python 3.9+ compatible, Linux and macOS).
Reads the gateway key directly from a mode-0600-or-stricter regular file
owned by the current user, scans target files and directory trees in 1 MiB
chunks with overlapping views without following symlinks,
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
directory descriptors with ``O_NOFOLLOW``. Symlinks are never traversed. The
target bytes of a leaf symlink are checked with readlink.
Directory trees are walked the same way, each child opened relative to its
parent's descriptor. Where the platform offers ``O_PATH`` the intermediate
components are opened for search only, so a directory that permits search
but not listing can still be passed through.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Iterable
import enum
import json
import os
import re
import stat
from typing import List, Optional, Tuple, Union

PathLikeStr = Union[str, os.PathLike]

CHUNK_SIZE: int = 1024 * 1024
MAX_KEY_BYTES: int = CHUNK_SIZE
# Shortest key accepted for scanning. Every text a result can render is
# either built from its fixed fields (and checked against the key) or the
# withheld constant below, which is shorter than this and so can never
# contain an accepted key.
MIN_KEY_BYTES: int = 48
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
    WALK_ERROR = "walk_error"
    UNREADABLE_FILE = "unreadable_file"
    NON_REGULAR_ENTRY = "non_regular_entry"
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
    ``leaf`` and leaf symlinks it is the parent directory holding ``name``.
    An intermediate symlink stops resolution and has no descriptor.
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


def _resolve_nofollow(raw_path: str) -> Tuple[Optional[_Resolved], Optional[str]]:
    """Resolve ``raw_path`` one component at a time without following symlinks.

    Every directory component is opened relative to its parent's descriptor
    with ``O_NOFOLLOW | O_DIRECTORY``, so no symlink anywhere in the path is
    ever traversed. A symlink component stops resolution and is reported as
    ``symlink``. Every ``..`` step is checked against the
    directory it leaves: the lookup of ``..`` must succeed there and must land
    on the parent already held open, otherwise the result is an error. Any
    component that cannot be checked is an error, never dropped.
    """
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
                parent_fd, _ = stack.pop()
                return _Resolved(_KIND_SYMLINK, parent_fd, part, leaf_st, had_dir_suffix), None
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



def _read_key_fd(fd: int) -> Tuple[Optional[bytearray], Optional[ErrorClass]]:
    """Read the key file into a buffer that is wiped before returning."""
    try:
        fh = os.fdopen(fd, "rb", buffering=0)
    except OSError:
        os.close(fd)
        return None, ErrorClass.KEY_FILE_UNREADABLE

    buf = bytearray(MAX_KEY_BYTES + 1)
    try:
        with fh:
            total = 0
            view = memoryview(buf)
            try:
                while total < len(buf):
                    count = fh.readinto(view[total:])
                    if not count:
                        break
                    total += count
            finally:
                view.release()
    except OSError:
        _wipe(buf)
        return None, ErrorClass.KEY_FILE_UNREADABLE

    try:
        if total > MAX_KEY_BYTES:
            return None, ErrorClass.KEY_FILE_TOO_LARGE
        end = total
        if end > 0 and buf[end - 1] == ord("\n"):
            end -= 1
            if end > 0 and buf[end - 1] == ord("\r"):
                end -= 1
        if end == 0:
            return None, ErrorClass.KEY_FILE_EMPTY
        return bytearray(buf[:end]), None
    finally:
        _wipe(buf)


def _load_key_bytes(
    key_file: PathLikeStr,
) -> Tuple[Optional[bytearray], Optional[ErrorClass]]:
    """Read and validate the key file, failing closed on any policy violation."""
    raw_path = _coerce_path_str(key_file)
    if raw_path is None:
        return None, ErrorClass.KEY_FILE_INVALID

    resolved, resolve_err = _resolve_nofollow(raw_path)
    if resolve_err is not None or resolved is None:
        return None, ErrorClass.KEY_FILE_UNREADABLE

    try:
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
    return _read_key_fd(fd)


# A fragment still counts at 24 bytes, independently of the key load policy.
_WINDOW_BYTES: int = 24
_ANCHOR_BYTES: int = _WINDOW_BYTES // 2
_DIRECT_WINDOW_KEY_LIMIT: int = 512
_ASCII_WS: bytes = b" \t\r\n\v\f"
_MIN_HEX_RUN: int = _WINDOW_BYTES * 2
_MIN_B64_RUN: int = (_WINDOW_BYTES * 4 + 2) // 3
_HEX_RUN_RE = re.compile(rb"[0-9A-Fa-f]{48,}")
_B64_STD_RUN_RE = re.compile(rb"[A-Za-z0-9+/]{32,}")
_B64_URL_RUN_RE = re.compile(rb"[A-Za-z0-9\-_]{32,}")
# A 24-byte window can span three 16-byte rows, including offsets and gutters.
_DUMP_OVERLAP = 256
_DUMP_ROW_RE = re.compile(
    rb"(?m)^[0-9A-Fa-f]{8,16}(?:: ([0-9A-Fa-f ]{39})  [^\r\n]{1,16}"
    rb"|  ([0-9A-Fa-f ]{48})  \|[^\r\n]{1,16}\|(?:\r?\n(\*))?)\r?$"
)
_HEX_PREFIX_RE = re.compile(rb"[0\\][xX]")


def _dump_column(row: re.Match[bytes]) -> bytes:
    # A '*' line in hexdump -C guarantees at least one repeated 16-byte row.
    if row[3]:
        return row[2] * 2
    return row[1] or row[2]


class _KeyStream:
    """Keep overlap after each filter so long runs of removed bytes cannot evict it."""

    __slots__ = ("_matcher", "_raw_tail", "_nows_tail", "_nonul_tail", "_path_tail", "_hit")

    def __init__(self, matcher: _KeyMatcher) -> None:
        self._matcher = matcher
        self._raw_tail: bytes = b""
        self._nows_tail: bytes = b""
        self._nonul_tail: bytes = b""
        self._path_tail: bytes = b""
        self._hit: bool = False

    @property
    def hit(self) -> bool:
        return self._hit

    def feed(self, chunk: Union[bytes, bytearray]) -> bool:
        if self._matcher._closed:
            raise KeyScanError(ErrorClass.INTERNAL_ERROR)
        if not chunk or self._hit:
            return self._hit
        ov = self._matcher.overlap_len
        raw_buf = self._raw_tail + chunk
        nows_chunk = chunk.translate(None, _ASCII_WS)
        nows_buf = self._nows_tail + nows_chunk
        nonul_buf = self._nonul_tail + nows_chunk.replace(b"\x00", b"")
        path_buf = self._path_tail + nows_chunk.replace(b"/", b"")
        if self._matcher._matches_views(raw_buf, nows_buf, nonul_buf, path_buf):
            self._hit = True
            self._raw_tail = self._nows_tail = b""
            self._nonul_tail = self._path_tail = b""
            return True
        self._raw_tail = raw_buf[-ov:]
        self._nows_tail = nows_buf[-ov:]
        self._nonul_tail = nonul_buf[-ov:]
        self._path_tail = path_buf[-ov:]
        return False


class _KeyMatcher:
    """Ephemeral deterministic variant matcher over raw and whitespace-stripped streams.

    Matches exact bytes, any contiguous 24-byte-or-longer key window in raw,
    reversed, hex (lower/upper, wrapped or whitespace-separated), and standard
    or URL-safe base64 at all 3 alignments (padded, unpadded, or wrapped), plus
    UTF-16LE / UTF-16BE windows of 24 encoded bytes. Holds no persistent
    state, never prints, logs or hashes the key or any variant, and wipes
    all pattern buffers on close().
    """

    __slots__ = (
        "_raw_windows",
        "_rev_windows",
        "_extra_patterns",
        "_max_len",
        "_anchored",
        "_closed",
    )

    def __init__(self, key_bytes: Union[bytes, bytearray]) -> None:
        self._raw_windows: List[bytearray] = []
        self._rev_windows: List[bytearray] = []
        self._extra_patterns: List[bytearray] = []
        self._max_len: int = 0
        self._anchored: List[Tuple[bytearray, List[int], bool]] = []
        self._closed: bool = False
        if not key_bytes:
            return
        try:
            self._build(key_bytes)
        except BaseException:
            self.close()
            raise

    def _add_unique(self, target: List[bytearray], buf: bytearray) -> None:
        if not buf:
            return
        for existing in target:
            if existing == buf:
                _wipe(buf)
                return
        target.append(buf)
        if len(buf) > self._max_len:
            self._max_len = len(buf)

    def _add_anchored(self, pattern: bytearray, *, needs_nul: bool = False) -> None:
        if len(pattern) < _WINDOW_BYTES:
            self._add_unique(self._extra_patterns, pattern)
            return
        offsets = list(range(len(pattern) - _ANCHOR_BYTES + 1))
        self._anchored.append((pattern, offsets, needs_nul))
        offsets.sort(key=lambda pos: pattern[pos : pos + _ANCHOR_BYTES])
        self._max_len = max(self._max_len, _WINDOW_BYTES)

    def _build(self, key_bytes: Union[bytes, bytearray]) -> None:
        n = len(key_bytes)
        rev = bytearray(key_bytes)
        rev.reverse()
        try:
            if n < _WINDOW_BYTES:
                self._add_unique(self._raw_windows, bytearray(key_bytes))
                self._add_unique(self._rev_windows, bytearray(rev))
            elif n <= _DIRECT_WINDOW_KEY_LIMIT:
                for start in range(n - _WINDOW_BYTES + 1):
                    self._add_unique(self._raw_windows, bytearray(key_bytes[start : start + _WINDOW_BYTES]))
                    self._add_unique(self._rev_windows, bytearray(rev[start : start + _WINDOW_BYTES]))
            else:
                self._add_anchored(bytearray(key_bytes))
                self._add_anchored(bytearray(rev))
            try:
                text = bytes(key_bytes).decode("utf-8")
                utf8_valid = True
            except UnicodeDecodeError:
                text = bytes(key_bytes).decode("latin-1")
                utf8_valid = False
            if utf8_valid:
                rev_utf8 = bytearray(text[::-1].encode("utf-8"))
                if rev_utf8 != rev:
                    self._add_unique(self._extra_patterns, rev_utf8)
                else:
                    _wipe(rev_utf8)
            for encoding in ("utf-16-le", "utf-16-be"):
                self._add_anchored(bytearray(text.encode(encoding)), needs_nul=text.isascii())
        finally:
            _wipe(rev)

    @property
    def max_pattern_len(self) -> int:
        return max(self._max_len, _MIN_HEX_RUN)

    @property
    def overlap_len(self) -> int:
        return max(self._max_len - 1, _DUMP_OVERLAP)

    def stream(self) -> _KeyStream:
        if self._closed:
            raise KeyScanError(ErrorClass.INTERNAL_ERROR)
        return _KeyStream(self)

    @staticmethod
    def _has_large_window(
        data: Union[bytes, bytearray],
        key: bytearray,
        offsets: List[int],
    ) -> bool:
        if len(data) < _WINDOW_BYTES:
            return False
        dlen = len(data)
        for q in range(0, dlen - _ANCHOR_BYTES + 1, _ANCHOR_BYTES):
            block = bytes(data[q : q + _ANCHOR_BYTES])
            lo = 0
            hi = len(offsets)
            while lo < hi:
                mid = (lo + hi) // 2
                pos = offsets[mid]
                if key[pos : pos + _ANCHOR_BYTES] < block:
                    lo = mid + 1
                else:
                    hi = mid
            if lo < len(offsets) and key[offsets[lo] : offsets[lo] + _ANCHOR_BYTES] == block:
                p_lo = max(0, q - _ANCHOR_BYTES)
                p_hi = min(dlen - _WINDOW_BYTES, q)
                for p in range(p_lo, p_hi + 1):
                    if data[p : p + _WINDOW_BYTES] in key:
                        return True
        return False

    def _matches_raw_only(self, data: Union[bytes, bytearray]) -> bool:
        for bucket in (self._raw_windows, self._rev_windows, self._extra_patterns):
            for pattern in bucket:
                if pattern in data:
                    return True
        for pattern, offsets, needs_nul in self._anchored:
            if needs_nul and b"\x00" not in data:
                continue
            if self._has_large_window(data, pattern, offsets):
                return True
        return False

    def _decode_b64_run(self, run: Union[bytes, bytearray], urlsafe: bool) -> bool:
        decode_fn = base64.urlsafe_b64decode if urlsafe else base64.b64decode
        rlen = len(run)
        for off in (0, 1, 2, 3):
            rem = rlen - off
            if rem < _MIN_B64_RUN:
                continue
            mod = rem & 3
            if mod == 1:
                sub = run[off : off + rem - 1]
                pad = b""
            elif mod == 2:
                sub = run[off:]
                pad = b"=="
            elif mod == 3:
                sub = run[off:]
                pad = b"="
            else:
                sub = run[off:]
                pad = b""
            if len(sub) < _MIN_B64_RUN:
                continue
            decoded = bytearray(decode_fn(sub + pad))
            try:
                if self._matches_raw_only(decoded):
                    return True
            finally:
                _wipe(decoded)
        return False

    def _has_hex_run(self, data: Union[bytes, bytearray]) -> bool:
        for match in _HEX_RUN_RE.finditer(data):
            run = match.group(0)
            for off in (0, 1):
                sub_len = (len(run) - off) & ~1
                if sub_len < _MIN_HEX_RUN:
                    continue
                decoded = bytearray(binascii.unhexlify(run[off : off + sub_len]))
                try:
                    if self._matches_raw_only(decoded):
                        return True
                finally:
                    _wipe(decoded)
        return False

    def _has_decoded_run(self, nows: Union[bytes, bytearray]) -> bool:
        if len(nows) < _MIN_B64_RUN:
            return False
        if self._has_hex_run(nows):
            return True
        for match in _B64_STD_RUN_RE.finditer(nows):
            if self._decode_b64_run(match.group(0), False):
                return True
        for match in _B64_URL_RUN_RE.finditer(nows):
            run = match.group(0)
            if b"-" not in run and b"_" not in run:
                continue
            if self._decode_b64_run(run, True):
                return True
        return False

    def _matches_views(self, raw: bytes, nows: bytes, nonul: bytes, path: bytes) -> bool:
        if self._matches_raw_only(raw) or (raw != nows and self._matches_raw_only(nows)):
            return True
        if path != nows and self._matches_raw_only(path):
            return True
        if nonul != nows and self._has_decoded_run(nonul):
            return True
        if self._has_decoded_run(nows):
            return True
        if len(nows) < _MIN_HEX_RUN:
            return False
        # Keep only the hex column of xxd and hexdump -C before joining rows.
        if b": " in raw or b"  |" in raw:
            columns = _DUMP_ROW_RE.sub(_dump_column, raw)
            if columns != raw and self._has_hex_run(columns.translate(None, _ASCII_WS)):
                return True
        compact = _HEX_PREFIX_RE.sub(b"", nows).translate(None, b":,")
        return compact != nows and self._has_hex_run(compact)

    def matches(self, data: Union[bytes, bytearray]) -> bool:
        return self.stream().feed(data)

    def close(self) -> None:
        self._closed = True
        for bucket in (self._raw_windows, self._rev_windows, self._extra_patterns):
            for pattern in bucket:
                _wipe(pattern)
            bucket.clear()
        for pattern, offsets, _ in self._anchored:
            _wipe(pattern)
            offsets.clear()
        self._anchored.clear()
        self._max_len = 0

    def __enter__(self) -> _KeyMatcher:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _name_contains_key(name: str, matcher: _KeyMatcher) -> bool:
    return matcher.matches(os.fsencode(name))


def _scan_regular_file(
    path: str,
    matcher: _KeyMatcher,
    *,
    dir_fd: Optional[int] = None,
    expected: Optional[os.stat_result] = None,
) -> str:
    """Scan one regular file in 1 MiB overlapping chunks without following symlinks.

    The whole file is always read, even after a hit, so a read error anywhere
    in the file makes the outcome an error rather than a hit.
    """
    try:
        fd = _open_readonly_nofollow(path, dir_fd=dir_fd)
    except (OSError, ValueError):
        return STATUS_ERROR

    try:
        fh = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return STATUS_ERROR

    stream = matcher.stream()
    try:
        with fh:
            fst = os.fstat(fh.fileno())
            if not stat.S_ISREG(fst.st_mode):
                return STATUS_ERROR
            if expected is not None and not os.path.samestat(expected, fst):
                return STATUS_ERROR
            if (stat.S_IMODE(fst.st_mode) & 0o444) == 0:
                return STATUS_ERROR
            while True:
                chunk = fh.read(CHUNK_SIZE)
                if not chunk:
                    return STATUS_HIT if stream.hit else STATUS_CLEAN
                stream.feed(chunk)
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


def _scan_link(parent_fd: int, name: str, name_hit: bool, matcher: _KeyMatcher, tally: _Tally) -> None:
    try:
        target = os.readlink(os.fsencode(name), dir_fd=parent_fd)
    except (OSError, ValueError):
        tally.error(ErrorClass.WALK_ERROR)
        target = b""
    if name_hit or matcher.matches(target):
        tally.hit()


def _walk(root_fd: int, root_has_key: bool, matcher: _KeyMatcher, tally: _Tally,
          *, worktree: bool = False) -> None:
    """Walk the tree under ``root_fd``; takes ownership of ``root_fd``.

    Each subdirectory is opened relative to its parent's descriptor with
    no-follow and checked against the entry seen while listing, so a swapped
    ancestor or entry can never lead outside the tree. Relative paths are
    kept only to detect a key that spans a path separator; they never leave
    this function.
    """
    # Frame: [dir_fd, pending subdirectories]
    frames: List[list] = []

    def _enter(dir_fd: int, rel_dir: str, dir_has_key: bool) -> None:
        try:
            dfst = os.fstat(dir_fd)
            if (
                not stat.S_ISDIR(dfst.st_mode)
                or (stat.S_IMODE(dfst.st_mode) & 0o444) == 0
            ):
                raise OSError("not a readable directory")
            names = sorted(os.listdir(dir_fd))
        except OSError:
            tally.error(ErrorClass.WALK_ERROR)
            os.close(dir_fd)
            return

        subdirs: List[Tuple[str, str, bool, os.stat_result]] = []
        for name in names:
            if worktree and not rel_dir and name == ".git":
                continue
            rel_path = f"{rel_dir}/{name}" if rel_dir else name
            name_hit = _name_contains_key(name, matcher) or (
                not dir_has_key and _name_contains_key(rel_path, matcher)
            )
            try:
                est = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                if name_hit:
                    tally.hit()
                tally.error(ErrorClass.WALK_ERROR)
                continue

            if stat.S_ISLNK(est.st_mode):
                _scan_link(dir_fd, name, name_hit, matcher, tally)
                continue

            if stat.S_ISDIR(est.st_mode):
                if name_hit:
                    tally.hit()
                subdirs.append((name, rel_path, dir_has_key or name_hit, est))
                continue

            if stat.S_ISREG(est.st_mode):
                tally.file_count += 1
                outcome = _scan_regular_file(name, matcher, dir_fd=dir_fd, expected=est)
                if name_hit or outcome == STATUS_HIT:
                    tally.hit()
                if outcome == STATUS_ERROR:
                    tally.error(ErrorClass.UNREADABLE_FILE)
                continue

            if name_hit:
                tally.hit()
            tally.error(ErrorClass.NON_REGULAR_ENTRY)

        subdirs.reverse()
        frames.append([dir_fd, subdirs])

    _enter(root_fd, "", root_has_key)
    try:
        while frames:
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


def _scan_target(raw_target: str, matcher: _KeyMatcher, tally: _Tally) -> None:
    resolved, resolve_err = _resolve_nofollow(raw_target)
    if resolve_err is not None or resolved is None:
        tally.error(ErrorClass.WALK_ERROR)
        return

    try:
        st = resolved.st
        target_base = resolved.name
        base_hit = target_base not in ("", ".", "..") and _name_contains_key(
            target_base, matcher
        )

        if resolved.kind == _KIND_SYMLINK:
            if resolved.fd is not None:
                _scan_link(resolved.fd, target_base, base_hit, matcher, tally)
            elif base_hit:
                tally.hit()
            return

        if resolved.kind == _KIND_DIR:
            if base_hit:
                tally.hit()
            root_fd = resolved.fd
            resolved.fd = None
            if root_fd is not None:
                _walk(root_fd, base_hit, matcher, tally)
            return

        if resolved.had_dir_suffix:
            if base_hit:
                tally.hit()
            tally.error(ErrorClass.WALK_ERROR)
            return

        if stat.S_ISREG(st.st_mode):
            tally.file_count += 1
            outcome = _scan_regular_file(
                target_base, matcher, dir_fd=resolved.fd, expected=st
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


def scan_worktree(root: str, key_bytes: bytearray) -> KeyScanResult:
    """Scan a private Git worktree using the writer entry's live key buffer."""
    try:
        if not key_bytes:
            return _withheld(_error_result(ErrorClass.KEY_FILE_EMPTY))
        if len(key_bytes) < MIN_KEY_BYTES:
            return _withheld(_error_result(ErrorClass.KEY_TOO_SHORT))
        resolved, error = _resolve_nofollow(root)
        if error or resolved is None:
            return _withheld(_error_result(ErrorClass.WALK_ERROR))
        if resolved.kind != _KIND_DIR or resolved.fd is None:
            resolved.close()
            return _withheld(_error_result(ErrorClass.WALK_ERROR))
        tally = _Tally()
        with _KeyMatcher(key_bytes) as matcher:
            _walk(resolved.fd, False, matcher, tally, worktree=True)
        return _withhold_if_rendered(tally.result(), key_bytes)
    except Exception:
        return _withheld(_error_result(ErrorClass.INTERNAL_ERROR))


def _scan(key_file: PathLikeStr, paths: Iterable[PathLikeStr]) -> KeyScanResult:
    key_bytes, key_err = _load_key_bytes(key_file)
    if key_bytes is None:
        result = _error_result(key_err or ErrorClass.KEY_FILE_INVALID)
        if key_err is ErrorClass.KEY_FILE_EMPTY:
            # The key file holds no key bytes: there is no key.
            return result
        # The key was not read (or not fully), so its bytes cannot be checked
        # against the rendering: withhold it unconditionally.
        return _withheld(result)

    try:
        if len(key_bytes) < MIN_KEY_BYTES:
            return _error_result(ErrorClass.KEY_TOO_SHORT)
        target_paths = _coerce_scan_paths(paths)
        if target_paths is None:
            result = _error_result(ErrorClass.INVALID_PATHS)
        else:
            tally = _Tally()
            with _KeyMatcher(key_bytes) as matcher:
                for raw_target in target_paths:
                    _scan_target(raw_target, matcher, tally)
            result = tally.result()
        return _withhold_if_rendered(result, key_bytes)
    finally:
        _wipe(key_bytes)


def scan_for_key(
    key_file: PathLikeStr,
    paths: Iterable[PathLikeStr],
) -> KeyScanResult:
    """Scan ``paths`` in process for key material loaded from ``key_file``.

    Returns a :class:`KeyScanResult` holding only its fixed fields. The status
    is ``error`` on an unreadable, empty, too short or badly protected key
    file, a missing target, an unreadable file, an unverifiable path step or
    a walk error, even when another file hits. No symlink is followed in any
    component of the key file path, a target path, or a walked tree.

    A file, directory or symlink whose name holds the key counts as a hit, as
    does a regular file whose contents or a symlink whose target holds it.
    Each entry counts once.

    A key shorter than :data:`MIN_KEY_BYTES` gives an ``error`` result with
    ``ErrorClass.KEY_TOO_SHORT`` before any target is scanned, rendered
    without reading the key bytes. When an accepted key occurs in the repr,
    str or audit text of a result, all three render as
    :data:`WITHHELD_RENDERING`; the fields stay correct. Results for key files
    refused before their key was read, and internal errors, are always
    withheld. This function never raises.
    """
    try:
        return _scan(key_file, paths)
    except Exception:  # noqa: BLE001 - fail closed; never let detail escape.
        # Leaving this block drops the exception and its traceback, whose
        # frames may reference paths or the key buffer.
        pass
    return _withheld(_error_result(ErrorClass.INTERNAL_ERROR))
