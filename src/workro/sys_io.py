"""Zero-dependency OS I/O and process-group helpers (Python 3.9+ stdlib only, Linux + macOS)."""

from __future__ import annotations

import errno
import os
import re
import signal
import stat
import subprocess
import time
from typing import Any, Optional, Union

PathLikeStr = Union[str, "os.PathLike[str]"]

_OPEN_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_OPEN_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_OPEN_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def is_strict_int(value: Any) -> bool:
    """Return True iff ``value`` is an exact ``int`` (rejects ``bool`` and other ``int`` subclasses)."""
    return type(value) is int


def has_control_chars(text: str) -> bool:
    """Return True iff ``text`` contains any ASCII C0 control character (0x00-0x1F) or DEL (0x7F)."""
    return _CONTROL_CHAR_RE.search(text) is not None


def _fsync_dir(dir_path: str) -> None:
    """Best-effort fsync of a parent directory for rename durability."""
    flags = os.O_RDONLY | _OPEN_DIRECTORY
    try:
        dir_fd = os.open(dir_path, flags)
    except OSError:
        return
    try:
        try:
            os.fsync(dir_fd)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.EBADF, errno.EPERM, errno.EROFS):
                raise
    finally:
        os.close(dir_fd)


def _check_not_symlink(path: str, *, dir_fd: Optional[int] = None) -> None:
    try:
        st = os.lstat(path) if dir_fd is None else os.lstat(path, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise OSError(errno.ELOOP, "symlink destination rejected", path)


def atomic_write_bytes(
    dest: PathLikeStr,
    payload: bytes,
    *,
    mode: int = 0o600,
    dir_mode: int = 0o700,
    mkdir: bool = True,
    dir_fsync: bool = False,
    dir_fd: Optional[int] = None,
    reject_symlink_dest: bool = True,
    tmp_prefix: Optional[str] = None,
    tmp_suffix: Optional[str] = None,
) -> None:
    """Atomically write bytes to ``dest`` via a sibling temp file, fsync, and ``os.replace``.

    Creates the temp file with ``O_CREAT | O_EXCL | O_NOFOLLOW``, enforces ``mode`` via
    ``os.fchmod`` before closing, calls ``os.fsync`` on the file descriptor, rejects symlink
    destinations when ``reject_symlink_dest`` is True, and optionally fsyncs the parent
    directory after ``os.replace``. When ``dir_fd`` is given, ``dest`` must be a single
    filename inside that directory descriptor.
    """
    dest_path = os.fspath(dest)
    if not isinstance(dest_path, str):
        raise TypeError("dest must be a str or str PathLike")
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise TypeError("payload must be bytes-like")
    if dir_fd is not None:
        if not is_strict_int(dir_fd) or dir_fd < 0:
            raise ValueError("dir_fd must be a non-negative file descriptor")
        if not dest_path or "/" in dest_path or "\\" in dest_path or dest_path in (".", ".."):
            raise ValueError("dest must be a single filename when dir_fd is provided")
        parent = ""
        base = dest_path
    else:
        parent = os.path.dirname(dest_path) or "."
        base = os.path.basename(dest_path) or "file"
        if mkdir and parent != ".":
            os.makedirs(parent, mode=dir_mode, exist_ok=True)

    if reject_symlink_dest:
        _check_not_symlink(dest_path, dir_fd=dir_fd)

    pid = os.getpid()
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _OPEN_NOFOLLOW
    fd = -1
    tmp_path = ""
    for attempt in range(16):
        suffix = f"{pid}.{time.time_ns()}" if attempt == 0 else f"{pid}.{time.time_ns()}.{attempt}"
        if tmp_prefix is None and tmp_suffix is None:
            tmp_name = f".{base}.tmp.{suffix}"
        else:
            pfx = f".{base}.tmp." if tmp_prefix is None else tmp_prefix
            sfx = "" if tmp_suffix is None else tmp_suffix
            tmp_name = f"{pfx}{suffix}{sfx}"
        tmp_path = tmp_name if dir_fd is not None else os.path.join(parent, tmp_name)
        try:
            fd = os.open(tmp_path, open_flags, mode) if dir_fd is None else os.open(tmp_path, open_flags, mode, dir_fd=dir_fd)
            break
        except FileExistsError:
            continue
    else:
        raise FileExistsError(f"could not create unique temp file next to {dest_path}")

    try:
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(payload)
            fh.flush()
            os.fchmod(fh.fileno(), mode)
            os.fsync(fh.fileno())
        if reject_symlink_dest:
            _check_not_symlink(dest_path, dir_fd=dir_fd)
        if dir_fd is None:
            os.replace(tmp_path, dest_path)
        else:
            os.replace(tmp_path, dest_path, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        tmp_path = ""
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path:
            try:
                if dir_fd is None:
                    os.unlink(tmp_path)
                else:
                    os.unlink(tmp_path, dir_fd=dir_fd)
            except OSError:
                pass
        raise

    if dir_fsync:
        if dir_fd is None:
            _fsync_dir(parent)
        else:
            try:
                os.fsync(dir_fd)
            except OSError as exc:
                if exc.errno not in (errno.EINVAL, errno.EBADF, errno.EPERM, errno.EROFS):
                    raise


def atomic_write_text(
    dest: PathLikeStr,
    text: str,
    *,
    encoding: str = "utf-8",
    mode: int = 0o600,
    dir_mode: int = 0o700,
    mkdir: bool = True,
    dir_fsync: bool = False,
    dir_fd: Optional[int] = None,
    reject_symlink_dest: bool = True,
    tmp_prefix: Optional[str] = None,
    tmp_suffix: Optional[str] = None,
) -> None:
    """Atomically write text to ``dest`` using ``atomic_write_bytes``."""
    if not isinstance(text, str):
        raise TypeError("text must be a str")
    atomic_write_bytes(
        dest,
        text.encode(encoding),
        mode=mode,
        dir_mode=dir_mode,
        mkdir=mkdir,
        dir_fsync=dir_fsync,
        dir_fd=dir_fd,
        reject_symlink_dest=reject_symlink_dest,
        tmp_prefix=tmp_prefix,
        tmp_suffix=tmp_suffix,
    )


def read_regular_nofollow(
    path: PathLikeStr,
    *,
    max_bytes: Optional[int] = None,
) -> bytes:
    """Open ``path`` with ``O_NOFOLLOW | O_NONBLOCK``, verify regular file, and read bounded bytes."""
    path_str = os.fspath(path)
    if not isinstance(path_str, str):
        raise TypeError("path must be a str or str PathLike")
    if max_bytes is not None and (not is_strict_int(max_bytes) or max_bytes < 0):
        raise ValueError("max_bytes must be a non-negative int or None")

    flags = os.O_RDONLY | _OPEN_NOFOLLOW | _OPEN_NONBLOCK
    fd = os.open(path_str, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", path_str)
        if max_bytes is not None and st.st_size > max_bytes:
            raise OSError(errno.EFBIG, "file exceeds max_bytes", path_str)
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read() if max_bytes is None else fh.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)

    if max_bytes is not None and len(data) > max_bytes:
        raise OSError(errno.EFBIG, "file exceeds max_bytes", path_str)
    return data


def _pgrp_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _reap_popen(proc: Optional[subprocess.Popen[Any]]) -> None:
    if proc is None:
        return
    try:
        proc.poll()
        if proc.returncode is None:
            proc.wait(timeout=0.05)
    except (OSError, subprocess.TimeoutExpired):
        pass


def reap_process_group(
    pgid_or_proc: Union[int, subprocess.Popen[Any]],
    *,
    term_grace_s: float = 0.5,
    kill_grace_s: float = 0.2,
    poll_interval_s: float = 0.01,
) -> bool:
    """Terminate and reap a POSIX process group (SIGTERM -> grace -> SIGKILL -> poll).

    Returns ``True`` when the process group is confirmed gone, ``False`` if it remains alive
    or cannot be signaled.
    """
    proc: Optional[subprocess.Popen[Any]] = None
    if isinstance(pgid_or_proc, subprocess.Popen):
        proc = pgid_or_proc
        pgid = proc.pid
    elif is_strict_int(pgid_or_proc):
        pgid = pgid_or_proc
    else:
        raise TypeError("pgid_or_proc must be an int pgid or subprocess.Popen")
    if pgid <= 0:
        raise ValueError(f"pgid must be positive, got {pgid!r}")

    interval = max(0.001, float(poll_interval_s))
    term_grace = max(0.0, float(term_grace_s))
    kill_grace = max(0.0, float(kill_grace_s))

    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        _reap_popen(proc)
        return True
    except PermissionError:
        return False

    term_deadline = time.monotonic() + term_grace
    while True:
        _reap_popen(proc)
        if not _pgrp_alive(pgid):
            return True
        remaining = term_deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))

    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        _reap_popen(proc)
        return True
    except PermissionError:
        return False

    kill_deadline = time.monotonic() + kill_grace
    while True:
        _reap_popen(proc)
        if not _pgrp_alive(pgid):
            return True
        remaining = kill_deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(interval, remaining))


__all__ = [
    "atomic_write_bytes",
    "atomic_write_text",
    "has_control_chars",
    "is_strict_int",
    "read_regular_nofollow",
    "reap_process_group",
]
