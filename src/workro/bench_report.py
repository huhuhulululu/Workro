"""Read-only per-run bench report over ledger.jsonl and runs/."""

from __future__ import annotations

from datetime import timedelta
import json
import math
import os
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .exec_local import _KNOWN_REMOTE_PLACEMENTS
from .export import _ReadOnlyLedger, _open_regular_readonly, _parse_timestamp
from .gateway_snapshot import fetch_snapshot, load_gateway_snapshot_config, parse_time, summarize_usage
from .policy import ConfigFileError, read_config_object, resolve_config_dir
from .route import BASE_AGENT_ALLOWED_PLACEMENTS
from .scheduler import is_needs_human_receipt

_MISSING = object()
_USAGE_WINDOW_RE = re.compile(r"^[1-9][0-9]*[smhd]$")
_USAGE_WINDOW_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_MAX_USAGE_WINDOW_CHARS = 15  # timedelta.max is 86399999999999s (14 digits) + unit

_PLACEMENTS = _KNOWN_REMOTE_PLACEMENTS | {"local", "vm"} | set().union(*BASE_AGENT_ALLOWED_PLACEMENTS.values())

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

def _role(node: str, event: Mapping[str, Any]) -> Optional[str]:
    kind = event.get("node_type")
    if kind == "implement":
        return "writer"
    if kind == "review":
        return "reviewer"
    if node.endswith("-impl"):
        return "writer"
    return "reviewer" if "-rev" in node else None

def _route(events: Sequence[Mapping[str, Any]], node: str, attempt: Any, fence: Any):
    found = None
    for event in events:
        same = event.get("type") == "route" and event.get("node") == node
        if same and event.get("attempt") == attempt and event.get("fence") == fence:
            found = event
    return found

def _text(event: Optional[Mapping[str, Any]], key: str) -> Optional[str]:
    raw = event.get(key) if event else None
    return raw.strip() if isinstance(raw, str) and raw.strip() else None

def _slot(submit: Mapping[str, Any], route: Optional[Mapping[str, Any]]) -> Tuple[str, str]:
    if route:
        return _text(route, "lane") or "unknown", _text(route, "placement") or "unknown"
    place = _text(submit, "placement")
    return _text(submit, "lane") or "unknown", place if place in _PLACEMENTS else "unknown"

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
    if event.get("type") != "receipt":
        return False
    reason, lines = event.get("reason"), event.get("ask_lines")
    waiting = isinstance(reason, str) and reason.split(":", 1)[0] == "waiting_on_human"
    asked = isinstance(lines, list) and any(isinstance(line, str) and line.strip() for line in lines)
    return bool(is_needs_human_receipt(event) or waiting or asked)

def _spend(events: Sequence[Mapping[str, Any]]) -> Any:
    total = None
    unpriced = False
    for event in events:
        usage = event.get("usage")
        if not isinstance(usage, dict):
            continue
        cost = usage.get("cost_usd")
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost < 0:
            unpriced = True
            continue
        total = float(cost) if total is None else total + float(cost)
    if total is None or unpriced:
        return "unknown"
    return round(total, 6)

def _config_dir_refused(config_dir: Any) -> bool:
    """True when read_config_object refuses config_dir/config.json rather than reporting it missing."""
    try:
        cfg_path = resolve_config_dir(config_dir=config_dir) / "config.json"
        read_config_object(cfg_path)
    except ConfigFileError as exc:
        return exc.kind != "missing"
    except Exception:
        return True
    return True

def _configured_usage_snapshot(config_dir: Any) -> Any:
    """Gateway usage for an explicit config dir. None when absent, 'unknown' when rejected or fetch fails."""
    try:
        loaded, err = load_gateway_snapshot_config(config_dir=config_dir)
    except Exception:
        return "unknown"
    if loaded is None and err == "missing_gateway_config":
        return "unknown" if _config_dir_refused(config_dir) else None
    if loaded is None and err == "missing_gateway_cmd":
        return None
    if err or not isinstance(loaded, Mapping) or not loaded:
        return "unknown"
    try:
        snap = fetch_snapshot(config_dir=config_dir)
    except Exception:
        return "unknown"
    if not isinstance(snap, dict):
        return "unknown"
    body = dict(snap)
    providers = loaded.get("subscription_providers")
    if isinstance(providers, (list, tuple)):
        body["subscription_providers"] = list(providers)
    return body

def _snapshot_from_path(path: Any) -> Any:
    """A snapshot file drops cost validity, so the usage reading is unknown."""
    raw = os.fspath(path) if isinstance(path, os.PathLike) else path
    if not isinstance(raw, str) or not raw.strip():
        return "unknown"
    try:
        fd = _open_regular_readonly(raw)
    except Exception:
        return "unknown"
    if fd is None:
        return "unknown"
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            json.load(handle)
    except Exception:
        return "unknown"
    return "unknown"

def _resolve_usage_snapshot(snapshot: Any, config_dir: Any, snapshot_path: Any) -> Any:
    """Use gateway usage only when the caller names a snapshot, a snapshot file, or a config dir."""
    if snapshot is not _MISSING:
        return snapshot
    if snapshot_path is not None:
        return _snapshot_from_path(snapshot_path)
    if isinstance(config_dir, str) and not config_dir.strip():
        return None
    if config_dir is not None:
        return _configured_usage_snapshot(config_dir)
    return None

def _usage_rows(snapshot: Any) -> Any:
    """Return (rows, providers), 'unknown' when the usage reading is invalid, or None when absent."""
    if snapshot is None:
        return None
    if not isinstance(snapshot, Mapping):
        return "unknown"
    sources = snapshot.get("sources")
    state = sources.get("usage") if isinstance(sources, Mapping) else None
    if not isinstance(state, Mapping) or state.get("status") != "ok":
        return "unknown"
    rows = snapshot.get("usage")
    if not isinstance(rows, list):
        return "unknown"
    if "subscription_providers" not in snapshot:
        return "unknown"
    providers = snapshot.get("subscription_providers")
    if providers is None or isinstance(providers, str) or not isinstance(providers, (list, tuple)):
        return "unknown"
    if summarize_usage(rows, subscription_providers=providers).get("status") != "ok":
        return "unknown"
    return rows, tuple(providers)

def _bounds(events: Sequence[Mapping[str, Any]]) -> Optional[Tuple[Any, Any]]:
    """Positive ledger times only. Claim rows use timestamp 0 and must not open the window."""
    stamps = []
    for event in events:
        raw = event.get("timestamp")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw <= 0:
            continue
        stamp = _parse_timestamp(raw)
        if stamp is not None and stamp.timestamp() > 0:
            stamps.append(stamp)
    if not stamps:
        return None
    return min(stamps), max(stamps)

def _parse_snapshot_time(raw: Any) -> Optional[Any]:
    try:
        return parse_time(raw)
    except (OverflowError, ValueError):
        return None

def _snapshot_covers(snapshot: Any, bounds: Optional[Tuple[Any, Any]]) -> bool:
    if bounds is None or not isinstance(snapshot, Mapping):
        return False
    read_at = _parse_snapshot_time(snapshot.get("read_at"))
    window = snapshot.get("window")
    if (
        read_at is None
        or type(window) is not str
        or len(window) > _MAX_USAGE_WINDOW_CHARS
        or _USAGE_WINDOW_RE.fullmatch(window) is None
    ):
        return False
    try:
        span = timedelta(seconds=int(window[:-1]) * _USAGE_WINDOW_SECONDS[window[-1]])
        window_start = read_at - span
    except (OverflowError, ValueError):
        return False
    start, end = bounds
    return window_start <= start and end <= read_at

def _usage_row_malformed(row: Mapping[str, Any]) -> bool:
    if getattr(row, "cost_known", True) is False:
        return True
    provider, cost = row.get("p"), row.get("c")
    if type(provider) is not str or not provider:
        return True
    return isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost)

def _paid_window_cost(rows: Sequence[Mapping[str, Any]], providers: Sequence[str], events: Sequence[Mapping[str, Any]], snapshot: Any) -> Any:
    bounds = _bounds(events)
    if not _snapshot_covers(snapshot, bounds):
        return "unknown"
    start, end = bounds
    sub = {str(item) for item in providers}
    chosen: List[Mapping[str, Any]] = []
    for row in rows:
        stamp = _parse_snapshot_time(row.get("t")) if isinstance(row, Mapping) else None
        if stamp is None:
            return "unknown"
        if stamp < start or stamp > end:
            continue
        provider = row.get("p")
        # Subscription rows contribute nothing to paid, including unknown cost.
        if not (type(provider) is str and provider) or (provider not in sub and _usage_row_malformed(row)):
            return "unknown"
        if provider not in sub:
            chosen.append(row)
    summary = summarize_usage(chosen, subscription_providers=providers)
    paid = summary.get("paid") if summary.get("status") == "ok" and isinstance(summary.get("paid"), Mapping) else None
    cost = None if paid is None else paid.get("cost")
    if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost < 0:
        return "unknown"
    return round(float(cost), 6)

def _paid_spend(events: Sequence[Mapping[str, Any]], snapshot: Any) -> Any:
    """Ledger cost_usd when no gateway source was passed. Unknown when a receipt usage cost is missing or unusable, or the gateway reading cannot be used."""
    parsed = _usage_rows(snapshot)
    if parsed is None:
        return _spend(events)
    if parsed == "unknown":
        return "unknown"
    rows, providers = parsed
    return _paid_window_cost(rows, providers, events, snapshot)

def _timestamps(events):
    stages = {"handover": "intake", "intake": "intake", "write": "write", "review": "review",
              "pr_opened": "pr", "ci": "ci", "ci_passed": "ci", "merge": "merge", "merged": "merge",
              "deploy": "deployed", "deployed": "deployed"}
    times = {}
    for event in events:
        kind, status = event.get("type"), event.get("status")
        stage = stages.get(kind) if isinstance(kind, str) else None
        if kind == "handover" and _role(event["node"], event) == "reviewer":
            continue
        if kind == "submit":
            stage = {"writer": "write", "reviewer": "review"}.get(_role(event["node"], event))
        elif kind == "product_check":
            if status == "deployed" or (status == "passed" and event.get("sample_ref") == "check:deployed"):
                stage = "deployed"
            elif status in ("ci_passed", "passed"):
                stage = "ci"
        if kind == "merge" and status not in (None, "merged"):
            continue
        if stage and status not in ("failed", "stopped") and _parse_timestamp(event.get("timestamp")) is not None:
            times.setdefault(stage, event["timestamp"])
    return times


def _stamp(event: Mapping[str, Any]) -> Optional[float]:
    parsed = _parse_timestamp(event.get("timestamp"))
    return parsed.timestamp() if parsed is not None else None

def _closes(event: Mapping[str, Any], submit: Mapping[str, Any]) -> bool:
    """Terminal receipt or worker_release for the same node, attempt and fence."""
    if any(event.get(key) != submit.get(key) for key in ("node", "attempt", "fence")):
        return False
    kind, status, state, code = event.get("type"), event.get("status"), event.get("state"), event.get("exit_code")
    if kind == "worker_release":
        return status != "release_failed"
    if kind != "receipt" or status == "backpressure" or "before_submit_point" in (status, state):
        return False
    failed_code = isinstance(code, int) and not isinstance(code, bool) and code != 0
    return is_needs_human_receipt(event) or status in ("completed", "failed") or state == "failed" or failed_code

def _peak(events: Sequence[Mapping[str, Any]], submits: Sequence[Mapping[str, Any]]) -> int:
    """Max simultaneously open slots. Ends sort before starts at equal times; an unclosed
    slot stays open through the run's last finite timestamp (inclusive)."""
    stamps = [t for t in map(_stamp, events) if t is not None]
    marks = []
    for submit in submits:
        start = _stamp(submit)
        if start is None:
            continue
        closes = [t for t in (_stamp(e) for e in events if _closes(e, submit)) if t is not None and t >= start]
        if not closes:
            marks += [(start, 1, 1), (max(stamps), 2, -1)]
        elif min(closes) > start:
            marks += [(start, 1, 1), (min(closes), 0, -1)]
    active = peak = 0
    for _, _, step in sorted(marks):
        active += step
        peak = max(peak, active)
    return peak

def _summarize(run_id: str, events: Sequence[Mapping[str, Any]], snapshot: Any) -> Dict[str, Any]:
    writers: Dict[Tuple[str, str], int] = {}
    reviewers: Dict[Tuple[str, str], int] = {}
    local_writers = local_reviewers = off_writers = off_reviewers = 0
    local_slots: List[Mapping[str, Any]] = []
    off_slots: List[Mapping[str, Any]] = []
    for event in events:
        if event.get("type") != "submit":
            continue
        node = event.get("node")
        if not isinstance(node, str) or not node:
            continue
        role = _role(node, event)
        if role is None:
            continue
        lane, place = _slot(event, _route(events, node, event.get("attempt"), event.get("fence")))
        bucket = writers if role == "writer" else reviewers
        bucket[(lane, place)] = bucket.get((lane, place), 0) + 1
        if place == "local":
            local_writers += role == "writer"
            local_reviewers += role == "reviewer"
            local_slots.append(event)
        elif place in _PLACEMENTS and place != "unknown":
            off_writers += role == "writer"
            off_reviewers += role == "reviewer"
            off_slots.append(event)
    groups = lambda counts: [{"lane": lane, "placement": place, "count": counts[(lane, place)]} for lane, place in sorted(counts)]
    return {
        "run_id": run_id,
        "timestamps": _timestamps(events),
        "wall_clock_s": _wall_clock(events),
        "writers": groups(writers),
        "reviewers": groups(reviewers),
        "local_writers": local_writers,
        "local_reviewers": local_reviewers,
        "off_machine_writers": off_writers,
        "off_machine_reviewers": off_reviewers,
        "peak_off_machine_concurrency": _peak(events, off_slots),
        "peak_local_concurrency": _peak(events, local_slots),
        "rework_rounds": sum(1 for event in events if event.get("type") == "reject" and event.get("reason") == "review_rework"),
        "human_interrupts": sum(1 for event in events if _interrupt(event)),
        "prs_opened": sum(1 for event in events if event.get("type") == "pr_opened"),
        "paid_spend": _paid_spend(events, snapshot),
    }

def _load(path: str):
    fd = _open_regular_readonly(path)
    events, skipped = [], 0
    if fd is None:
        return events, skipped
    with os.fdopen(fd, "rb") as handle:
        for raw in handle:
            text = raw.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                event = json.loads(text)
            except json.JSONDecodeError:
                event = None
            if isinstance(event, dict):
                events.append(event)
            else:
                skipped += 1
    return events, skipped

def build_bench_report(
    state_dir: Any, *, snapshot: Any = _MISSING, config_dir: Any = None, snapshot_path: Any = None,
) -> Dict[str, Any]:
    usage_snapshot = _resolve_usage_snapshot(snapshot, config_dir, snapshot_path)
    raw = os.fspath(state_dir) if isinstance(state_dir, os.PathLike) else state_dir
    ledger = _ReadOnlyLedger(raw)
    root = ledger.state_dir
    events, skipped = _load(ledger.path) if os.path.isdir(root) else ([], 0)
    run_ids, bound = _discover(root)
    grouped: Dict[str, List[Mapping[str, Any]]] = {run_id: [] for run_id in run_ids}
    for event in events:
        node = event.get("node")
        if not isinstance(node, str) or not node:
            continue
        owned = [rid for rid in run_ids if _owns(node, rid)]
        run_id = bound[node] if node in bound else (max(owned, key=len) if owned else None)
        if run_id is not None:
            grouped[run_id].append(event)
    return {"runs": [_summarize(run_id, grouped[run_id], usage_snapshot) for run_id in run_ids], "skipped_lines": skipped}

def _num(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".") or "0"

def render_bench_report(
    state_dir: Any, *, as_json: bool = False, snapshot: Any = _MISSING,
    config_dir: Any = None, snapshot_path: Any = None,
) -> str:
    report = build_bench_report(state_dir, snapshot=snapshot, config_dir=config_dir, snapshot_path=snapshot_path)
    if as_json:
        return json.dumps(report, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n"
    trailer = f"skipped_lines: {report['skipped_lines']}\n"
    if not report["runs"]:
        return "runs: 0\n" + trailer
    blocks = []
    for row in report["runs"]:
        wall, spend = row["wall_clock_s"], row["paid_spend"]
        lines = [f"run_id: {row['run_id']}", f"wall_clock_s: {'none' if wall is None else _num(wall)}"]
        if row["timestamps"]:
            lines.append("timestamps: " + " ".join(f"{stage}={row['timestamps'][stage]}" for stage in
                ("intake", "write", "review", "pr", "ci", "merge", "deployed") if stage in row["timestamps"]))
        for label in ("writers", "reviewers"):
            rows = row[label]
            if not rows:
                lines.append(f"{label}: none")
            lines.extend(f"{label}: lane={item['lane']} placement={item['placement']} count={item['count']}" for item in rows)
        lines.extend([
            f"local_writers: {row['local_writers']}",
            f"local_reviewers: {row['local_reviewers']}",
            f"off_machine_writers: {row['off_machine_writers']}",
            f"off_machine_reviewers: {row['off_machine_reviewers']}",
            f"peak_off_machine_concurrency: {row['peak_off_machine_concurrency']}",
            f"peak_local_concurrency: {row['peak_local_concurrency']}",
            f"rework_rounds: {row['rework_rounds']}",
            f"human_interrupts: {row['human_interrupts']}",
            f"prs_opened: {row['prs_opened']}",
            f"paid_spend: {'unknown' if spend == 'unknown' else _num(spend)}",
        ])
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n\n" + trailer
