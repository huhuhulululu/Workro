"""Atomic, exclusive, strict-UTF-8 spec file writer (stdlib only)."""

from __future__ import annotations

import errno
import os
import secrets
import stat
from typing import Union

PathLikeStr = Union[str, os.PathLike]
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_TMP_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


class _Temp:
    """Records the temp name before it is opened and the fd as soon as it exists."""

    name = None
    fd = -1


def _close_quietly(fd: int) -> None:
    if fd >= 0:
        try:
            os.close(fd)
        except Exception:
            pass


def _unlink_quietly(dir_fd: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass


def _open_parent(parent: str) -> int:
    """Walk ``parent`` one component at a time, refusing any symlink component."""
    fd = os.open("/" if parent.startswith("/") else ".", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parent.split("/"):
            if part in ("", "."):
                continue
            prev, fd = fd, -1
            try:
                fd = os.open(part, _DIR_FLAGS, dir_fd=prev)
            except OSError as exc:
                if exc.errno in (errno.ENOTDIR, errno.ELOOP) and stat.S_ISLNK(
                    os.lstat(part, dir_fd=prev).st_mode
                ):
                    raise OSError(errno.ELOOP, "parent path must not contain a symlink", parent) from None
                raise
            finally:
                _close_quietly(prev)
    except BaseException:
        _close_quietly(fd)
        raise
    return fd


def _open_temp(dir_fd: int, tmp: _Temp) -> None:
    for _ in range(64):
        tmp.name = f".spec-io.{secrets.token_hex(8)}.tmp"
        try:
            tmp.fd = os.open(tmp.name, _TMP_FLAGS, 0o600, dir_fd=dir_fd)
            return
        except FileExistsError:
            tmp.name = None
    raise FileExistsError(errno.EEXIST, "could not allocate unique temporary file")


def write_exclusive_spec(path: PathLikeStr, text: str) -> None:
    """Write ``text`` as strict UTF-8 to ``path`` atomically without clobbering."""
    if not isinstance(text, str):
        raise TypeError("spec text must be str")
    payload = text.encode("utf-8", "strict")

    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ValueError("spec path must be a non-empty string path")
    if ".." in raw.split("/") or ".." in os.path.normpath(raw).split("/"):
        raise ValueError("spec path must not contain '..' components")
    parent, name = os.path.split(raw)
    if name in ("", "."):
        raise IsADirectoryError(errno.EISDIR, "target path must name a file", raw)

    dir_fd = _open_parent(parent)
    tmp = _Temp()
    link_attempted = False
    try:
        try:
            existing = os.lstat(name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISLNK(existing.st_mode):
                raise OSError(errno.ELOOP, "target path must not be a symlink", raw)
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), raw)

        _open_temp(dir_fd, tmp)
        os.fchmod(tmp.fd, 0o600)
        view = memoryview(payload)
        while view:
            view = view[os.write(tmp.fd, view):]
        os.fsync(tmp.fd)
        mine = os.fstat(tmp.fd)

        link_attempted = True
        try:
            os.link(tmp.name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except FileExistsError:
            link_attempted = False
            try:
                if stat.S_ISLNK(os.lstat(name, dir_fd=dir_fd).st_mode):
                    raise OSError(errno.ELOOP, "target path must not be a symlink", raw) from None
            except FileNotFoundError:
                pass
            raise

        published = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if (published.st_dev, published.st_ino) != (mine.st_dev, mine.st_ino):
            # The temp name was swapped; the target did not exist before (no-clobber
            # link), so the name we just created holds foreign bytes: remove it.
            _unlink_quietly(dir_fd, name)
            raise OSError(errno.ESTALE, "published file is not the written temp file", raw)
        if stat.S_IMODE(published.st_mode) != 0o600:
            raise OSError(errno.EPERM, "published file mode is not 0o600", raw)

        _unlink_quietly(dir_fd, tmp.name)
        tmp.name = None
    except BaseException:
        try:
            if link_attempted and tmp.fd >= 0:
                try:
                    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                    ours = os.fstat(tmp.fd)
                except FileNotFoundError:
                    pass
                else:
                    if (st.st_dev, st.st_ino) == (ours.st_dev, ours.st_ino):
                        _unlink_quietly(dir_fd, name)
        finally:
            if tmp.name is not None:
                _unlink_quietly(dir_fd, tmp.name)
        raise
    finally:
        try:
            _close_quietly(tmp.fd)
        finally:
            _close_quietly(dir_fd)
