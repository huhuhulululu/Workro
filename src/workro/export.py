"""Timestamp parsing for other modules."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
import re
from typing import Any, Optional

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
