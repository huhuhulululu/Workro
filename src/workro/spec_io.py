"""Atomic, exclusive, strict-UTF-8 spec file writer (stdlib only)."""

from __future__ import annotations

import errno
import os
import secrets
import stat
from typing import Optional, Tuple, Union

PathLikeStr = Union[str, os.PathLike]
_DIR_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
_TMP_OPEN_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)


def _open_dir_nofollow(path: str, dir_fd: Optional[int] = None) -> int:
    try:
        if dir_fd is None:
            return os.open(path, _DIR_OPEN_FLAGS)
        return os.open(path, _DIR_OPEN_FLAGS, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ENOTDIR:
            try:
                st = os.lstat(path) if dir_fd is None else os.lstat(path, dir_fd=dir_fd)
            except OSError:
                pass
            else:
                if stat.S_ISLNK(st.st_mode):
                    raise OSError(errno.ELOOP, "parent directory must not be a symlink", path) from None
        raise


def _open_parent_dir(raw_parent: str) -> int:
    parent = raw_parent or "."
    norm_parent = os.path.normpath(parent)
    if norm_parent == parent:
        return _open_dir_nofollow(parent)

    try:
        check_fd = _open_dir_nofollow(norm_parent)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise
    else:
        os.close(check_fd)

    parts = [part for part in parent.split(os.sep) if part and part != "."]
    cur_fd = os.open(os.sep if parent.startswith(os.sep) else ".", os.O_RDONLY | os.O_DIRECTORY)
    symlink_stack = []
    try:
        for idx, part in enumerate(parts):
            if part == "..":
                if symlink_stack:
                    symlink_stack.pop()
                next_fd = os.open("..", os.O_RDONLY | os.O_DIRECTORY, dir_fd=cur_fd)
            else:
                is_link = stat.S_ISLNK(os.lstat(part, dir_fd=cur_fd).st_mode)
                symlink_stack.append(is_link)
                if idx == len(parts) - 1:
                    if is_link:
                        raise OSError(errno.ELOOP, "parent directory must not be a symlink", parent)
                    next_fd = _open_dir_nofollow(part, dir_fd=cur_fd)
                else:
                    next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY, dir_fd=cur_fd)
            old_fd, cur_fd = cur_fd, next_fd
            os.close(old_fd)
        if symlink_stack and symlink_stack[-1]:
            raise OSError(errno.ELOOP, "parent directory must not be a symlink", parent)
    except BaseException:
        os.close(cur_fd)
        raise
    return cur_fd


def _create_temp(dir_fd: int) -> Tuple[int, str]:
    for _ in range(64):
        name = f".spec-io.{secrets.token_hex(8)}.tmp"
        try:
            return os.open(name, _TMP_OPEN_FLAGS, 0o600, dir_fd=dir_fd), name
        except FileExistsError:
            continue
    raise FileExistsError(errno.EEXIST, "could not allocate unique temporary file")


def _unlink_owned(dir_fd: int, name: str, owner_id: Tuple[int, int]) -> None:
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    if (st.st_dev, st.st_ino) == owner_id:
        try:
            os.unlink(name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass


def write_exclusive_spec(path: PathLikeStr, text: str) -> None:
    """Write ``text`` as strict UTF-8 to ``path`` atomically without clobbering."""
    if not isinstance(text, str):
        raise TypeError("spec text must be str")
    payload = text.encode("utf-8", "strict")

    raw_path = os.fspath(path)
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        raise ValueError("spec path must be a non-empty string path")
    if raw_path.endswith(os.sep) or (os.altsep and raw_path.endswith(os.altsep)):
        raise IsADirectoryError(errno.EISDIR, "target path must name a file", raw_path)
    raw_parent, target_name = os.path.split(raw_path)
    if target_name in ("", ".", ".."):
        raise IsADirectoryError(errno.EISDIR, "target path must name a file", raw_path)

    dir_fd = _open_parent_dir(raw_parent)
    fd = -1
    fh = None
    tmp_name = None
    tmp_id = None
    link_attempted = False
    tmp_unlinked = False
    try:
        try:
            existing = os.lstat(target_name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISLNK(existing.st_mode):
                raise OSError(errno.ELOOP, "target path must not be a symlink", raw_path)
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), raw_path)

        fd, tmp_name = _create_temp(dir_fd)
        os.fchmod(fd, 0o600)
        tmp_st = os.fstat(fd)
        tmp_id = (tmp_st.st_dev, tmp_st.st_ino)
        fh = os.fdopen(fd, "wb")
        fd = -1
        with fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())

        link_attempted = True
        try:
            os.link(tmp_name, target_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except FileExistsError:
            try:
                if stat.S_ISLNK(os.lstat(target_name, dir_fd=dir_fd).st_mode):
                    raise OSError(errno.ELOOP, "target path must not be a symlink", raw_path) from None
            except FileNotFoundError:
                pass
            raise

        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        tmp_unlinked = True
    except BaseException:
        try:
            if link_attempted and tmp_id is not None:
                _unlink_owned(dir_fd, target_name, tmp_id)
        finally:
            if tmp_name is not None and not tmp_unlinked:
                if tmp_id is not None:
                    _unlink_owned(dir_fd, tmp_name, tmp_id)
                else:
                    try:
                        os.unlink(tmp_name, dir_fd=dir_fd)
                    except FileNotFoundError:
                        pass
        raise
    finally:
        try:
            if fh is not None and not getattr(fh, "closed", True):
                fh.close()
            elif fd >= 0:
                os.close(fd)
        finally:
            os.close(dir_fd)
