"""In-process key leak scanner for VM writer artifacts.

Standalone stdlib-only module (Python 3.9+ compatible, Linux and macOS).
Reads the gateway key directly from a mode-0600-or-stricter regular file
owned by the current user, scans target files and directory trees in 1 MiB
chunks with ``len(key) - 1`` bytes of overlap without following symlinks,
and never exposes key bytes in argv, environment, return values, repr,
formatted records, or exceptions.

Every path (key file and targets) is resolved one component at a time from
directory descriptors with ``O_NOFOLLOW``; a symlink in any component is
skipped, never traversed, and a step that cannot be checked is an error.
Directory trees are walked the same way, each child opened relative to its
parent's descriptor. Where the platform offers ``O_PATH`` the intermediate
components are opened for search only, so a directory that permits search
but not listing can still be passed through.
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
# Hit names are echoed only when made of characters that every rendering
# (str, repr, ascii, JSON) emits verbatim; anything else is redacted.
# Printable ASCII (space included) except backslash, the escape character.
_SAFE_HIT_NAME_RE = re.compile(r"[\x20-\x5b\x5d-\x7e]{1,4096}")
REDACTED_RUN_ID: str = "<unverified-run-id>"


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


def _resolve_nofollow(raw_path: str) -> Tuple[Optional[_Resolved], Optional[str]]:
    """Resolve ``raw_path`` one component at a time without following symlinks.

    Every directory component is opened relative to its parent's descriptor
    with ``O_NOFOLLOW | O_DIRECTORY``, so no symlink anywhere in the path is
    ever traversed. A symlink component stops resolution and is reported as
    ``symlink`` (the caller skips it). Every ``..`` step is checked against the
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


def _load_key_bytes(key_file: PathLikeStr) -> Tuple[Optional[bytes], Optional[str]]:
    """Read and validate the key file, failing closed on any policy violation."""
    raw_path = _coerce_path_str(key_file)
    if raw_path is None:
        return None, "key_file_invalid"

    resolved, resolve_err = _resolve_nofollow(raw_path)
    if resolve_err is not None or resolved is None:
        return None, "key_file_unreadable"

    try:
        lst = resolved.st
        if (
            resolved.kind != _KIND_LEAF
            or resolved.had_dir_suffix
            or not stat.S_ISREG(lst.st_mode)
        ):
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
            fd = _open_readonly_nofollow(resolved.name, dir_fd=resolved.fd)
        except (OSError, ValueError):
            return None, "key_file_unreadable"
    finally:
        resolved.close()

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


def _rendered_forms(text: str) -> Tuple[bytes, ...]:
    """Every byte form in which ``text`` can surface from a result object."""
    forms = []
    renderings = (
        text,
        repr(text),
        ascii(text),
        json.dumps(text),
        json.dumps(text, ensure_ascii=False),
    )
    for rendered in renderings:
        forms.append(rendered.encode("utf-8", "surrogateescape"))
        forms.append(rendered.encode("utf-8", "backslashreplace"))
    return tuple(forms)


def _renders_key(text: str, key_bytes: bytes) -> bool:
    return any(key_bytes in form for form in _rendered_forms(text))


def _format_hit_name(rel_path: str, key_bytes: bytes) -> str:
    """Return ``rel_path`` only if no rendering of it can carry key bytes.

    Names outside printable ASCII (or holding a backslash) are replaced by the
    placeholder: escaping in ``repr``, ``ascii`` or JSON would otherwise turn
    a control, non-ASCII or undecodable character into text that can complete
    the key. Every remaining rendering is also checked for the key.
    """
    if not _SAFE_HIT_NAME_RE.fullmatch(rel_path):
        return REDACTED_PATH_PLACEHOLDER
    if _name_contains_key(rel_path, key_bytes) or _renders_key(rel_path, key_bytes):
        return REDACTED_PATH_PLACEHOLDER
    return rel_path


def _scan_regular_file(
    path: str,
    key_bytes: bytes,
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
                chunk = fh.read(CHUNK_SIZE)
                if not chunk:
                    return STATUS_HIT if found else STATUS_CLEAN
                buf = tail + chunk
                if not found and key_bytes in buf:
                    found = True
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


def _result_renders_key(result: KeyScanResult, key_bytes: bytes) -> bool:
    for text in (repr(result), str(result), ascii(result)):
        if _renders_key(text, key_bytes):
            return True
    for field_text in (result.status, result.error or "") + tuple(result.hits):
        if _renders_key(field_text, key_bytes):
            return True
    return False


def _finalize_result(
    status: str,
    hits: Sequence[str],
    file_count: int,
    error: Optional[str],
    key_bytes: bytes,
    fingerprint: _KeyFingerprint,
) -> KeyScanResult:
    """Build the result and prove no rendering of it carries key bytes.

    If one does, every hit name becomes the placeholder; if that still is not
    enough (the key is a substring of the fixed result text), the scan fails
    closed with a fixed error and nothing else.
    """
    result = KeyScanResult(
        status=status, hits=tuple(hits), file_count=file_count, error=error
    )
    if _result_renders_key(result, key_bytes):
        result = KeyScanResult(
            status=status,
            hits=tuple(REDACTED_PATH_PLACEHOLDER for _ in hits),
            file_count=file_count,
            error=error,
        )
    if _result_renders_key(result, key_bytes):
        result = KeyScanResult(status=STATUS_ERROR, error="redaction_failed")
    return _attach_fingerprint(result, fingerprint)


def scan_for_key(
    key_file: PathLikeStr,
    paths: Iterable[PathLikeStr],
) -> KeyScanResult:
    """Scan ``paths`` in process for key material loaded from ``key_file``.

    Returns a :class:`KeyScanResult` whose ``status`` is one of ``"clean"``,
    ``"hit"`` (with up to :data:`MAX_REPORTED_HITS` redacted relative names),
    or ``"error"``. Fails closed on unreadable or invalid key files, missing
    targets, unreadable files, unverifiable path steps, or directory walk
    errors; any error outranks any hit. No symlink is followed in any
    component of the key file path, a target path, or a walked tree.
    """
    key_bytes, key_err = _load_key_bytes(key_file)
    if key_bytes is None:
        return KeyScanResult(status=STATUS_ERROR, error=key_err or "key_file_invalid")

    fingerprint = _KeyFingerprint(key_bytes)

    target_paths = _coerce_scan_paths(paths)
    if target_paths is None:
        return _finalize_result(
            STATUS_ERROR, (), 0, "invalid_paths", key_bytes, fingerprint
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

    def _walk(root_fd: int, root_has_key: bool) -> None:
        """Walk the tree under ``root_fd``; takes ownership of ``root_fd``.

        Each subdirectory is opened relative to its parent's descriptor with
        no-follow and checked against the entry seen while listing, so a
        swapped ancestor or entry can never lead outside the tree.
        """
        nonlocal file_count
        # Frame: [dir_fd, rel_dir, dir_has_key, pending subdirectories]
        frames: List[list] = []

        def _enter(dir_fd: int, rel_dir: str, dir_has_key: bool) -> None:
            nonlocal file_count
            try:
                dfst = os.fstat(dir_fd)
                if (
                    not stat.S_ISDIR(dfst.st_mode)
                    or (stat.S_IMODE(dfst.st_mode) & 0o444) == 0
                ):
                    raise OSError("not a readable directory")
                names = sorted(os.listdir(dir_fd))
            except OSError:
                _record_error("walk_error")
                os.close(dir_fd)
                return

            subdirs: List[Tuple[str, str, bool, os.stat_result]] = []
            for name in names:
                rel_path = f"{rel_dir}/{name}" if rel_dir else name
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
                        (name, rel_path, dir_has_key or rel_newly_has_key, est)
                    )
                    continue

                if stat.S_ISREG(est.st_mode):
                    file_count += 1
                    if rel_newly_has_key:
                        _record_hit(REDACTED_PATH_PLACEHOLDER)
                    outcome = _scan_regular_file(
                        name, key_bytes, dir_fd=dir_fd, expected=est
                    )
                    if outcome == STATUS_ERROR:
                        _record_error("unreadable_file")
                    elif outcome == STATUS_HIT and not rel_newly_has_key:
                        _record_hit(_format_hit_name(rel_path, key_bytes))
                    continue

                if rel_newly_has_key:
                    _record_hit(REDACTED_PATH_PLACEHOLDER)
                _record_error("non_regular_entry")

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
                    _record_error("walk_error")
                    continue
                try:
                    same = os.path.samestat(est, os.fstat(child_fd))
                except OSError:
                    same = False
                if not same:
                    os.close(child_fd)
                    _record_error("walk_error")
                    continue
                _enter(child_fd, rel_path, has_key)
        finally:
            for frame in frames:
                try:
                    os.close(frame[0])
                except OSError:
                    pass

    for raw_target in target_paths:
        resolved, resolve_err = _resolve_nofollow(raw_target)
        if resolve_err is not None or resolved is None:
            _record_error(resolve_err or "walk_error")
            continue

        try:
            st = resolved.st
            target_base = resolved.name
            check_target_base = target_base not in ("", ".", "..")
            base_has_key = check_target_base and _name_contains_key(
                target_base, key_bytes
            )

            if resolved.kind == _KIND_SYMLINK:
                if base_has_key:
                    _record_hit(REDACTED_PATH_PLACEHOLDER)
                continue

            if resolved.kind == _KIND_DIR:
                if base_has_key:
                    _record_hit(REDACTED_PATH_PLACEHOLDER)
                root_fd = resolved.fd
                resolved.fd = None
                if root_fd is not None:
                    _walk(root_fd, base_has_key)
                continue

            if resolved.had_dir_suffix:
                if base_has_key:
                    _record_hit(REDACTED_PATH_PLACEHOLDER)
                _record_error("walk_error")
                continue

            if stat.S_ISREG(st.st_mode):
                file_count += 1
                if base_has_key:
                    _record_hit(REDACTED_PATH_PLACEHOLDER)
                outcome = _scan_regular_file(
                    target_base, key_bytes, dir_fd=resolved.fd, expected=st
                )
                if outcome == STATUS_ERROR:
                    _record_error("unreadable_file")
                elif outcome == STATUS_HIT and not base_has_key:
                    _record_hit(_format_hit_name(target_base, key_bytes))
                continue

            if base_has_key:
                _record_hit(REDACTED_PATH_PLACEHOLDER)
            _record_error("non_regular_entry")
        finally:
            resolved.close()

    if first_error is not None:
        return _finalize_result(
            STATUS_ERROR, hits, file_count, first_error, key_bytes, fingerprint
        )
    if found_hit:
        return _finalize_result(
            STATUS_HIT, hits, file_count, None, key_bytes, fingerprint
        )
    return _finalize_result(STATUS_CLEAN, (), file_count, None, key_bytes, fingerprint)


def format_zero_hit_record(
    run_id: str,
    result: KeyScanResult,
    *,
    artifact_classes: Sequence[str] = DEFAULT_ARTIFACT_CLASSES,
) -> str:
    """Format one single-line keyscan audit record for a run.

    Names ``run_id``, the scanned ``artifact_classes``, ``file_count``, and
    ``result`` status. Never includes key bytes, hit paths, or artifact
    contents. A run id is echoed only when the result carries the scan's key
    fingerprint and the id is proven not to contain the key; otherwise the
    line holds a fixed placeholder and nothing derived from the run id (any
    digest of it could itself equal the key), and accepts only the default
    artifact class names.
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
        if fingerprint is None and cls_name not in DEFAULT_ARTIFACT_CLASSES:
            raise ValueError("invalid artifact class name")
        if cls_name in seen:
            raise ValueError("duplicate artifact class name")
        seen.add(cls_name)
        validated_classes.append(cls_name)

    if fingerprint is not None:
        record = {
            "artifact_classes": validated_classes,
            "file_count": result.file_count,
            "result": result.status,
            "run_id": run_id,
        }
    else:
        # No key was loaded for this result (key file error, or a result not
        # produced by scan_for_key), so the run id cannot be proven key-free.
        # The line then holds nothing but fixed text, the default class
        # names and a count: no value computed from the run id at all.
        record = {
            "artifact_classes": validated_classes,
            "file_count": result.file_count,
            "result": result.status,
            "run_id": REDACTED_RUN_ID,
        }
    line = json.dumps(record, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    if fingerprint is not None and fingerprint.matches_bytes(line.encode("utf-8")):
        raise ValueError("audit record must not contain key material")
    return line
