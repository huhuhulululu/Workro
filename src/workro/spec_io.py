"""Atomic, exclusive, strict-UTF-8 spec file writer (stdlib only)."""

from __future__ import annotations

import errno
import os
from pathlib import Path
import tempfile
from typing import Union

PathLikeStr = Union[str, os.PathLike]


def write_exclusive_spec(path: PathLikeStr, text: str) -> None:
    """Write ``text`` as strict UTF-8 to ``path`` atomically without clobbering."""
    if not isinstance(text, str):
        raise TypeError("spec text must be str")
    payload = text.encode("utf-8", "strict")

    raw_path = os.fspath(path)
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        raise ValueError("spec path must be a non-empty string path")
    target = Path(raw_path)
    parent = target.parent
    if os.path.islink(parent):
        raise OSError(errno.ELOOP, "parent directory must not be a symlink", str(parent))
    if os.path.islink(target):
        raise OSError(errno.ELOOP, "target path must not be a symlink", str(target))
    if not target.name or raw_path.endswith(os.sep) or (os.altsep and raw_path.endswith(os.altsep)):
        raise IsADirectoryError(errno.EISDIR, "target path must name a file", raw_path)
    if os.path.lexists(target):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(target))

    fd, tmp_path = tempfile.mkstemp(prefix=".spec-io.", suffix=".tmp", dir=str(parent))
    fh = None
    try:
        os.fchmod(fd, 0o600)
        fh = os.fdopen(fd, "wb")
        with fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp_path, str(target))
    finally:
        try:
            if fh is None:
                os.close(fd)
            elif not getattr(fh, "closed", True):
                fh.close()
        finally:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
