"""Read-only per-run bench report over ledger.jsonl and runs/."""

from __future__ import annotations

import json
import math
import os
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .dispatch import latest_route_event, placement_of
from .exec_local import LOCAL_LANES
from .export import _ReadOnlyLedger, _parse_timestamp

_SUFFIXES = ("-accept-guard.json", "-handover.json", "-report.json", "-spec.md")


def _owns(node: str, run_id: str) -> bool:
    return node == run_id or node.startswith(run_id + "-")


def _discover(state_dir: str):
    runs_dir = os.path.join(state_dir, "runs")
    if not os.path.isdir(runs_dir) or os.path.islink(runs_dir):
        return [], {}
    run_ids, bound = [], {}
    for name in sorted(os.listdir(runs_dir)):
        path = os.path.join(runs_dir, name)
        if not os.path.isdir(path) or os.path.islink(path):
            continue
        run_ids.append(name)
        for fname in os.listdir(path):
            full = os.path.join(path, fname)
            if not os.path.isfile(full) or os.path.islink(full):
                continue
            for suffix in _SUFFIXES:
                if not fname.endswith(suffix) or len(fname) <= len(suffix):
                    continue
                node = fname[: -len(suffix)]
                current = bound.get(node)
                better = _owns(node, name) and not (_owns(node, current or "") and len(current or "") >= len(name))
                if current is None or better:
                    bound[node] = name
                break
    return run_ids, bound


def _role(node: str, events: Sequence[Mapping[str, Any]]) -> Optional[str]:
    kind = None
    for event in events:
        if event.get("node_type") == "implement":
            kind = "writer"
        elif event.get("node_type") == "review":
            kind = "reviewer"
    if kind is not None:
        return kind
    if node.endswith("-impl"):
        return "writer"
    return "reviewer" if "-rev" in node else None


def _lane(route: Mapping[str, Any], submit: Mapping[str, Any]) -> str:
    for event in (route, submit):
        lane = event.get("lane")
        if isinstance(lane, str) and lane.strip():
            return lane.strip()
    placement = submit.get("placement")
    return placement if isinstance(placement, str) and placement in LOCAL_LANES else "unknown"


def _wall_clock(events: Sequence[Mapping[str, Any]]) -> Optional[float]:
    starts, ends = [], []
    for event in events:
        stamp = _parse_timestamp(event.get("timestamp"))
        kind = event.get("type")
        if stamp is None:
            continue
        if kind == "submit":
            starts.append(stamp)
        elif kind in ("receipt", "pr_opened"):
            ends.append(stamp)
    if not starts or not ends:
        return None
    return round((max(ends) - min(starts)).total_seconds(), 6)


def _interrupt(event: Mapping[str, Any]) -> bool:
    reason = event.get("reason")
    if isinstance(reason, str) and reason.split(":", 1)[0] == "waiting_on_human":
        return True
    lines = event.get("ask_lines")
    return isinstance(lines, list) and any(isinstance(line, str) and line.strip() for line in lines)


def _spend(events: Sequence[Mapping[str, Any]]) -> Any:
    total = None
    for event in events:
        usage = event.get("usage")
        cost = usage.get("cost_usd") if isinstance(usage, dict) else None
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost < 0:
            continue
        total = float(cost) if total is None else total + float(cost)
    return "unknown" if total is None else round(total, 6)


def _summarize(run_id: str, events: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    by_node: Dict[str, List[Mapping[str, Any]]] = {}
    for event in events:
        node = event.get("node")
        if isinstance(node, str):
            by_node.setdefault(node, []).append(event)
    writers, reviewers = {}, {}
    local_writers = local_reviewers = 0
    for node, node_events in by_node.items():
        role = _role(node, node_events)
        route = latest_route_event(node_events, node)[1] or {}
        submit = next((event for event in reversed(node_events) if event.get("type") == "submit"), {})
        if role is None or not (route or submit):
            continue
        placement = placement_of(route, submit)
        bucket = writers if role == "writer" else reviewers
        key = (_lane(route, submit), placement)
        bucket[key] = bucket.get(key, 0) + 1
        if placement != "local":
            continue
        if role == "writer":
            local_writers += 1
        else:
            local_reviewers += 1
    groups = lambda counts: [{"lane": lane, "placement": place, "count": counts[(lane, place)]} for lane, place in sorted(counts)]
    return {
        "run_id": run_id,
        "wall_clock_s": _wall_clock(events),
        "writers": groups(writers),
        "reviewers": groups(reviewers),
        "local_writers": local_writers,
        "local_reviewers": local_reviewers,
        "rework_rounds": sum(1 for event in events if event.get("type") == "reject" and event.get("reason") == "review_rework"),
        "human_interrupts": sum(1 for event in events if _interrupt(event)),
        "prs_opened": sum(1 for event in events if event.get("type") == "pr_opened"),
        "paid_spend": _spend(events),
    }


def build_bench_report(state_dir: Any) -> Dict[str, Any]:
    raw = os.fspath(state_dir) if isinstance(state_dir, os.PathLike) else state_dir
    ledger = _ReadOnlyLedger(raw)
    root = ledger.state_dir
    events = ledger.read_events() if os.path.isdir(root) else []
    run_ids, bound = _discover(root)
    grouped = {run_id: [] for run_id in run_ids}
    for event in events:
        node = event.get("node")
        if not isinstance(node, str) or not node:
            continue
        owned = [rid for rid in run_ids if _owns(node, rid)]
        run_id = bound[node] if node in bound else (max(owned, key=len) if owned else None)
        if run_id is not None:
            grouped[run_id].append(event)
    return {"runs": [_summarize(run_id, grouped[run_id]) for run_id in run_ids]}


def _num(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".") or "0"


def render_bench_report(state_dir: Any, *, as_json: bool = False) -> str:
    report = build_bench_report(state_dir)
    if as_json:
        return json.dumps(report, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n"
    if not report["runs"]:
        return "runs: 0\n"
    blocks = []
    for row in report["runs"]:
        wall, spend = row["wall_clock_s"], row["paid_spend"]
        lines = [f"run_id: {row['run_id']}", f"wall_clock_s: {'none' if wall is None else _num(wall)}"]
        for label in ("writers", "reviewers"):
            rows = row[label]
            if not rows:
                lines.append(f"{label}: none")
            lines.extend(f"{label}: lane={item['lane']} placement={item['placement']} count={item['count']}" for item in rows)
        lines.extend([
            f"local_writers: {row['local_writers']}",
            f"local_reviewers: {row['local_reviewers']}",
            f"rework_rounds: {row['rework_rounds']}",
            f"human_interrupts: {row['human_interrupts']}",
            f"prs_opened: {row['prs_opened']}",
            f"paid_spend: {'unknown' if spend == 'unknown' else _num(spend)}",
        ])
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n"
