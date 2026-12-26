"""In-process gateway key matcher for VM writer artifacts.

Standalone stdlib-only module (Python 3.9+ compatible, Linux and macOS).
:func:`_read_key_fd` reads the key from an open descriptor, which it closes;
the caller checks the file's type, owner and mode, and refuses a key shorter
than :data:`MIN_KEY_BYTES`. :class:`_KeyMatcher` looks for the key and its
encoded forms in one buffer, or in a :class:`_KeyStream` fed in pieces of
:data:`CHUNK_SIZE`. :func:`_wipe` clears a key buffer.

Errors carry only an :class:`ErrorClass` member, never the key or any text
derived from it.
"""

from __future__ import annotations

import base64
import binascii
import enum
import os
import re
from typing import List, Optional, Tuple, Union

CHUNK_SIZE: int = 1024 * 1024
MAX_KEY_BYTES: int = CHUNK_SIZE
# Shortest key accepted for scanning.
MIN_KEY_BYTES: int = 48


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


assert all(len(repr(member)) < MIN_KEY_BYTES for member in ErrorClass)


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


def _wipe(buf: bytearray) -> None:
    buf[:] = bytes(len(buf))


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
