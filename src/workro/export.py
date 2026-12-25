"""Timestamp parsing and read-only ledger access for other modules."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import math
import os
import re
import stat
import threading
from typing import Any, Optional

from .ledger import Ledger, LedgerError, resolve_state_dir

_ISO_TS_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|z|[+-]\d{2}:?\d{2})$"
)


def _non_empty_str(value: Any) -> Optional[str]:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _parse_timestamp(value: Any) -> Optional[datetime]:
    """Parse a finite non-negative epoch or timezone-aware ISO-8601 timestamp into UTC datetime."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = _non_empty_str(value)
    match = _ISO_TS_RE.match(text) if text is not None else None
    if match is None:
        return None
    year, month, day, hour, minute, second = (int(match.group(i)) for i in range(1, 7))
    frac = match.group(7) or ""
    microsecond = int((frac + "000000")[:6]) if frac else 0
    tz_raw = match.group(8)
    if tz_raw in ("Z", "z"):
        tz = timezone.utc
    else:
        sign = 1 if tz_raw[0] == "+" else -1
        digits = tz_raw[1:].replace(":", "")
        tz_h, tz_m = int(digits[:2]), int(digits[2:])
        if tz_h > 23 or tz_m > 59:
            return None
        tz = timezone(timedelta(hours=sign * tz_h, minutes=sign * tz_m))
    try:
        dt = datetime(year, month, day, hour, minute, second, microsecond, tzinfo=tz).astimezone(timezone.utc)
        epoch = dt.timestamp()
    except (OverflowError, OSError, ValueError):
        return None
    return dt if math.isfinite(epoch) and epoch >= 0 else None


def _open_regular_readonly(path: str) -> Optional[int]:
    """Open an existing regular file read-only without following symlinks or blocking on FIFOs."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise LedgerError(f"cannot open file read-only: {exc}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LedgerError("ledger path must be a regular file")
    except Exception:
        os.close(fd)
        raise
    return fd


class _ReadOnlyLedger(Ledger):
    """Read-only Ledger adapter reusing Ledger.read_events without creating or modifying state_dir."""

    def __init__(self, state_dir: Optional[str] = None) -> None:
        self.state_dir = resolve_state_dir(state_dir)
        self.path = os.path.join(self.state_dir, "ledger.jsonl")
        self.lock_path = self.path + ".lock"
        self._thread_lock = threading.RLock()
        self.last_lock_wait_s = 0.0

    @contextmanager
    def exclusive_lock(self):
        with self._thread_lock:
            fd = _open_regular_readonly(self.lock_path)
            if fd is None:
                yield self
                return
            fh = None
            try:
                fh = os.fdopen(fd, "rb")
                fcntl.flock(fh.fileno(), fcntl.LOCK_SH)
                try:
                    yield self
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                if fh is not None:
                    fh.close()
                else:
                    os.close(fd)

    def append(self, event: Any) -> None:
        raise LedgerError("read-only ledger cannot append")

    def append_many(self, events: Any) -> None:
        raise LedgerError("read-only ledger cannot append")
