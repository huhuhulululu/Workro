"""Read-only in-flight counts per plane and lane, plus plane caps from limits.json."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .bench_report import _load
from .export import _ReadOnlyLedger
from .ledger import LedgerError
from .policy import ConfigFileError, load_json_config
from .route import _parse_plane_caps, _plane_of

_PLANES = ("local", "remote", "vm", "cloud")


def _token(event: Optional[Mapping[str, Any]], key: str) -> Optional[str]:
    raw = event.get(key) if event else None
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _matching_route(events: Sequence[Mapping[str, Any]], submit: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    found = None
    node, attempt, fence = submit.get("node"), submit.get("attempt"), submit.get("fence")
    for event in events:
        same = event.get("type") == "route" and event.get("node") == node
        if same and event.get("attempt") == attempt and event.get("fence") == fence:
            found = event
    return found


def _open_submits(events: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """One slot per node and attempt. A later receipt closes that submit."""
    open_slots: Dict[Tuple[str, Any], Mapping[str, Any]] = {}
    for event in events:
        node = event.get("node")
        if not isinstance(node, str) or not node:
            continue
        key = (node, event.get("attempt"))
        kind = event.get("type")
        if kind == "submit":
            open_slots[key] = event
        elif kind == "receipt":
            open_slots.pop(key, None)
    return list(open_slots.values())


def _counts(events: Sequence[Mapping[str, Any]]) -> Tuple[Dict[str, int], Dict[str, int]]:
    planes = {plane: 0 for plane in _PLANES}
    lanes: Dict[str, int] = {}
    for submit in _open_submits(events):
        route = _matching_route(events, submit)
        lane = _token(route, "lane") or _token(submit, "lane")
        place = _token(route, "placement") or _token(submit, "placement")
        plane = _plane_of(place) if place else ""
        if plane in planes:
            planes[plane] += 1
        if lane:
            lanes[lane] = lanes.get(lane, 0) + 1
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
