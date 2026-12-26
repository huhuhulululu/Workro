"""Shared checks for remote entries: entry path, timeout and handle validation, output cap, atomic JSON write."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Mapping, Optional

from .keyallow import _is_strict_command
from .policy import read_config_object

MAX_TIMEOUT_S: float = 86400.0
DEFAULT_MAX_OUTPUT_BYTES: int = 65536

_BLOCKED = frozenset({"", "env", "sh", "bash", "zsh", "dash", "ash", "ksh", "csh", "tcsh", "fish", "python", "python3"})
_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def validate_entry_path(entry: Any) -> str:
    """Validate an external entry path like gateway_cmd (absolute, no .., no launcher)."""
    bad = lambda n: n.lower() in _BLOCKED or bool(re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", n.lower()))
    if not _is_strict_command(entry) or entry.endswith(("/", os.sep)) or bad(Path(entry).name):
        raise ValueError("invalid external entry path")
    if os.path.lexists(entry) and bad(Path(os.path.realpath(entry)).name):
        raise ValueError("external entry resolves to blocked launcher")
    return entry


def _finite_positive_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except (OverflowError, ValueError, TypeError):
        return None
    if math.isnan(out) or math.isinf(out) or out <= 0:
        return None
    return out


def validate_timeout(value: Any, *, max_timeout_s: Any = MAX_TIMEOUT_S) -> float:
    """Return ``value`` as a bounded positive finite float or raise ValueError.

    Rejects bool, non-numeric values, ints too large for float, NaN, inf, ``<= 0``
    and anything above ``max_timeout_s`` (itself validated the same way).
    """
    bound = _finite_positive_float(max_timeout_s)
    if bound is None:
        raise ValueError("max_timeout_s must be a positive finite number")
    out = _finite_positive_float(value)
    if out is None or out > bound:
        raise ValueError("timeout must be a positive finite number")
    return out


def validate_handle(value: Any) -> str:
    if type(value) is not str or ".." in value or not _TOKEN_RE.fullmatch(value):
        raise ValueError("invalid handle or identifier")
    return value


def _write_json(path: Path, obj: Mapping[str, Any], *, exclusive: bool = False) -> bool:
    if os.path.islink(path):
        raise ValueError("handle file must not be a symlink")
    fd, tmp = tempfile.mkstemp(prefix=".tmp.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, path) if exclusive else os.replace(tmp, path)
        return True
    except FileExistsError:
        read_config_object(path, allow_checkout=True)
        return False
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
