"""Read-only in-flight counts per plane and lane, plus plane caps from limits.json."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from .bench_report import _load
from .dispatch import count_inflight_dispatches_by_lane, count_inflight_dispatches_by_plane
from .export import _ReadOnlyLedger
from .ledger import LedgerError
from .policy import ConfigFileError, load_json_config
from .route import _parse_plane_caps

_PLANES = ("local", "remote", "vm", "cloud")


def _countable(event: Any) -> bool:
    """Leave out a row whose fence cannot key the dispatch tables.

    A list or object fence raises TypeError inside the counters and drops every
    later count. Clearing the fence would make that route match every submit.
    """
    if not isinstance(event, Mapping):
        return False
    fence = event.get("fence")
    if fence is None:
        return True
    try:
        hash(fence)
    except TypeError:
        return False
    return True


def _counts(events: Sequence[Mapping[str, Any]]) -> Tuple[Dict[str, int], Dict[str, int]]:
    """Occupied slots from the dispatch in-flight counters, folded into planes."""
    usable = [event for event in events if _countable(event)]
    by_plane = count_inflight_dispatches_by_plane(usable)
    by_lane = count_inflight_dispatches_by_lane(usable)
    planes = {plane: by_plane.get(plane, 0) for plane in _PLANES}
    lanes = {lane: count for lane, count in by_lane.items() if count}
    return planes, lanes


def _ledger_events(state_dir: Any) -> List[Mapping[str, Any]]:
    raw = os.fspath(state_dir) if isinstance(state_dir, os.PathLike) else state_dir
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("state_dir must be a non-empty path")
    ledger = _ReadOnlyLedger(raw)
    events, _skipped = _load(ledger.path)
    return events


def _caps(config_dir: Any) -> Dict[str, Any]:
    """Positive plane caps, or unknown. A missing limit must not look like zero."""
    unknown = {plane: "unknown" for plane in _PLANES}
    try:
        doc = load_json_config("limits.json", config_dir=config_dir)
    except (ConfigFileError, OSError, ValueError):
        return unknown
    if not isinstance(doc, dict):
        return unknown
    parsed, err = _parse_plane_caps(doc)
    if err or not isinstance(parsed, dict):
        return unknown
    found = {}
    for plane in _PLANES:
        cap = parsed.get(plane)
        found[plane] = cap if type(cap) is int and cap > 0 else "unknown"
    return found


def plane_status(state_dir: Any, config_dir: Any) -> Dict[str, Any]:
    """In-flight submit counts per plane and lane, plus each plane's cap."""
    inflight, lanes = _counts(_ledger_events(state_dir))
    caps = _caps(config_dir)
    planes = {
        plane: {"inflight": inflight.get(plane, 0), "cap": caps[plane]}
        for plane in _PLANES
    }
    return {"planes": planes, "lanes": {lane: lanes[lane] for lane in sorted(lanes)}}


def render_plane_status(state_dir: Any, config_dir: Any, *, as_json: bool = False) -> str:
    report = plane_status(state_dir, config_dir)
    if as_json:
        return json.dumps(report, ensure_ascii=True, separators=(",", ":")) + "\n"
    lines = [
        f"{plane}: inflight={row['inflight']} cap={row['cap']}"
        for plane, row in report["planes"].items()
    ]
    lines.extend(f"lane: {lane} inflight={count}" for lane, count in report["lanes"].items())
    return "\n".join(lines) + "\n"


def main(argv: Any = None) -> int:
    parser = argparse.ArgumentParser(prog="workro.plane_status")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--config-dir", default=None)
    parser.add_argument("--json", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return code if type(code) is int else 2
    try:
        sys.stdout.write(render_plane_status(args.state_dir, args.config_dir, as_json=args.json))
    except (LedgerError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
