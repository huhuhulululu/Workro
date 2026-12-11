"""Sample local load and compute changes for a ledger record."""

from __future__ import annotations

import math
import os
import subprocess
import threading
from typing import Dict, List, Optional, Sequence, Tuple, TypedDict

from .readings import _collect_external_procs


def _default_run_cmd(
    argv: Sequence[str],
    timeout: Optional[float] = None,
    env: Optional[Dict[str, str]] = None,
) -> Tuple[int, str]:
    """Run a short read-only probe command without relying on Python time.sleep polling."""
    proc = subprocess.Popen(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    timed_out = False
    timer: Optional[threading.Timer] = None
    if timeout is not None:
        def _kill() -> None:
            nonlocal timed_out
            timed_out = True
            try:
                proc.kill()
            except OSError:
                pass
        timer = threading.Timer(timeout, _kill)
        timer.daemon = True
        timer.start()
    try:
        stdout, _ = proc.communicate()
    finally:
        if timer is not None:
            timer.cancel()
    if timed_out:
        raise subprocess.TimeoutExpired(list(argv), timeout if timeout is not None else 0.0)
    return proc.returncode, stdout.decode("utf-8", "replace")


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


def parse_local_load(raw: object) -> Optional[LocalLoad]:
    """Validate a stored LocalLoad mapping (e.g. from a ledger submit event), or return None."""
    if not isinstance(raw, dict) or set(raw.keys()) != {"loadavg", "writer_processes"}:
        return None
    loadavg = raw["loadavg"]
    if loadavg is not None:
        if (
            not isinstance(loadavg, list)
            or len(loadavg) != 3
            or not all(
                isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
                for x in loadavg
            )
        ):
            return None
        loadavg = [float(x) for x in loadavg]
    writers = raw["writer_processes"]
    if writers is not None and (not isinstance(writers, int) or isinstance(writers, bool)):
        return None
    return {"loadavg": loadavg, "writer_processes": writers}


def delta_from_before(raw_before: object) -> Optional[LocalLoad]:
    """Sample local load now and return delta from a stored before-dispatch sample, or None."""
    before = parse_local_load(raw_before)
    if before is None:
        return None
    return local_load_delta(before, sample_local_load())
