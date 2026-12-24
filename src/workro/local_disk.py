"""Local filesystem free-space gate for local worker placements."""

from __future__ import annotations

import errno
import os
import stat
from typing import Optional

MIN_LOCAL_FREE_BYTES = 3 * 1024 * 1024 * 1024
LOCAL_DISK_LOW_REASON = "local_disk_low"
_UNSET = object()


def go_state_root() -> str:
    """Return the go state root: WORKRO_STATE_DIR when set, else ~/.config/workro/state."""
    raw = os.environ.get("WORKRO_STATE_DIR")
    if isinstance(raw, str) and raw.strip():
        return os.path.expanduser(raw.strip())
    return os.path.join(os.path.expanduser("~/.config/workro"), "state")


def _statvfs_for(path: str):
    """Call os.statvfs on path, walking up only past non-existent directories."""
    current = os.path.abspath(os.path.expanduser(path))
    walked = False
    while True:
        try:
            if walked:
                st = os.stat(current)
                if not stat.S_ISDIR(st.st_mode):
                    return None
            return os.statvfs(current)
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                return None
            try:
                os.lstat(current)
            except OSError as lexc:
                if lexc.errno != errno.ENOENT:
                    return None
            else:
                # Broken symlink or existing entry whose statvfs failed with ENOENT.
                return None
            parent = os.path.dirname(current)
            if parent == current:
                return None
            current = parent
            walked = True


def local_free_bytes(path: Optional[str] = None) -> Optional[int]:
    """Return available bytes on the go state root filesystem, or None if unreadable."""
    target = go_state_root() if path is None else path
    if not isinstance(target, str) or not target.strip():
        return None
    st = _statvfs_for(target.strip())
    if st is None:
        return None
    bavail = getattr(st, "f_bavail", None)
    frsize = getattr(st, "f_frsize", None)
    if type(frsize) is int and frsize == 0:
        frsize = getattr(st, "f_bsize", None)
    if type(bavail) is not int or type(frsize) is not int or bavail < 0 or frsize <= 0:
        return None
    return bavail * frsize


def local_disk_exclusion(
    free_bytes: object = _UNSET,
    *,
    threshold: int = MIN_LOCAL_FREE_BYTES,
) -> Optional[str]:
    """Return local_disk_low when free space is missing, invalid, or strictly below threshold."""
    if free_bytes is _UNSET:
        try:
            reading: object = local_free_bytes()
        except OSError:
            return LOCAL_DISK_LOW_REASON
    else:
        reading = free_bytes
    if type(reading) is not int or reading < threshold:
        return LOCAL_DISK_LOW_REASON
    return None
