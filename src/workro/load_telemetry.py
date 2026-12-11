"""Sample local load and compute changes for a ledger record."""

from __future__ import annotations

import os
from typing import List, Optional, TypedDict

from .readings import _collect_external_procs, _default_run_cmd


class LocalLoad(TypedDict):
    loadavg: Optional[List[float]]
    writer_processes: Optional[int]


def sample_local_load() -> LocalLoad:
    """Read the 1-, 5-, and 15-minute load averages and local agent process count.

    Process counts are best-effort and use the same process classification as
    local capacity checks. An unavailable metric is represented by ``None``.
    """
    try:
        loadavg = list(os.getloadavg())
    except (AttributeError, OSError):
        loadavg = None
    return {
        "loadavg": loadavg,
        "writer_processes": _collect_external_procs(_default_run_cmd),
    }


def local_load_delta(before: LocalLoad, after: LocalLoad) -> LocalLoad:
    """Return after-minus-before for metrics available in both samples."""
    before_load, after_load = before["loadavg"], after["loadavg"]
    before_writers, after_writers = before["writer_processes"], after["writer_processes"]
    return {
        "loadavg": (
            [end - start for start, end in zip(before_load, after_load)]
            if before_load is not None and after_load is not None
            and len(before_load) == len(after_load) == 3 else None
        ),
        "writer_processes": (
            after_writers - before_writers
            if before_writers is not None and after_writers is not None else None
        ),
    }
