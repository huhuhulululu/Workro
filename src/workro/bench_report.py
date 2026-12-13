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
from .route import BASE_AGENT_ALLOWED_PLACEMENTS
from .scheduler import is_needs_human_receipt

_MISSING = object()
_USAGE_WINDOW_RE = re.compile(r"^[1-9][0-9]*[smhd]$")
_USAGE_WINDOW_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

_PLACEMENTS = _KNOWN_REMOTE_PLACEMENTS | {"local", "vm"} | set().union(*BASE_AGENT_ALLOWED_PLACEMENTS.values())

_SUFFIXES = ("-accept-guard.json", "-handover.json", "-report.json", "-spec.md")
_LIFECYCLE = (
    "intake", "write_submit", "write_receipt", "review_submit", "verdict",
    "pr_opened", "ci_finished", "merged", "deployed",
)
_VERDICTS = frozenset({"approve", "reject", "unparseable", "missing", "late"})
_CHECK_OK = frozenset({"passed", "ok", "accepted", "completed"})

def _owns(node: str, run_id: str) -> bool:
    return node == run_id or node.startswith(run_id + "-")

def _assign_run(event: Mapping[str, Any], run_ids: Sequence[str], bound: Mapping[str, str]) -> Optional[str]:
    node = event.get("node")
    if not isinstance(node, str) or not node:
        return None
    if node in bound:
        return bound[node]
    owned = [run_id for run_id in run_ids if _owns(node, run_id)]
    return max(owned, key=len) if owned else None

def _group_events(events: Sequence[Mapping[str, Any]], run_ids: Sequence[str], bound: Mapping[str, str]):
    grouped: Dict[str, List[Mapping[str, Any]]] = {run_id: [] for run_id in run_ids}
    for event in events:
        run_id = _assign_run(event, run_ids, bound)
        if run_id is not None:
            grouped[run_id].append(event)
    return grouped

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

def _configured_usage_snapshot(config_dir: Any) -> Optional[Mapping[str, Any]]:
    """Gateway usage for an explicit config dir. None when that dir has no gateway source."""
    try:
        loaded, err = load_gateway_snapshot_config(config_dir=config_dir)
        if err or not loaded:
            return None
        snap = fetch_snapshot(config_dir=config_dir)
    except Exception:
        return None
    if not isinstance(snap, dict):
        return None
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

def _snapshot_covers(snapshot: Any, bounds: Optional[Tuple[Any, Any]]) -> bool:
    if bounds is None or not isinstance(snapshot, Mapping):
        return False
    read_at = parse_time(snapshot.get("read_at"))
    window = snapshot.get("window")
    if read_at is None or type(window) is not str or _USAGE_WINDOW_RE.fullmatch(window) is None:
        return False
    try:
        span = timedelta(seconds=int(window[:-1]) * _USAGE_WINDOW_SECONDS[window[-1]])
    except OverflowError:
        return False
    start, end = bounds
    return read_at - span <= start and end <= read_at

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
        stamp = parse_time(row.get("t")) if isinstance(row, Mapping) else None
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

def _exit_clean(event: Mapping[str, Any]) -> bool:
    code = event.get("exit_code")
    return code is None or type(code) is int and code == 0

def _check_passed(event: Mapping[str, Any]) -> bool:
    status = event.get("status")
    return isinstance(status, str) and status.strip().lower() in _CHECK_OK and _exit_clean(event)

def _names_check(event: Mapping[str, Any], name: str) -> bool:
    """Same check identity the delivery gate uses: feature or ``check:<name>``."""
    return event.get("feature") == name or event.get("sample_ref") == f"check:{name}"

def _deploy_check(event: Mapping[str, Any]) -> bool:
    return _names_check(event, "deploy")

def _ci_check(event: Mapping[str, Any]) -> bool:
    return _names_check(event, "ci")

def _is_merged(event: Mapping[str, Any]) -> bool:
    if event.get("type") not in ("merge", "receipt"):
        return False
    code = event.get("exit_code")
    return event.get("status") == "merged" and event.get("state") in (None, "merged") and type(code) is int and code == 0

def _is_verdict(event: Mapping[str, Any]) -> bool:
    node = event.get("node") if isinstance(event.get("node"), str) else ""
    if event.get("type") == "receipt" and _role(node, event) == "reviewer":
        verdict = event.get("review_verdict")
        if isinstance(verdict, str) and verdict in _VERDICTS:
            return True
        return event.get("status") == "completed" and _exit_clean(event)
    return event.get("type") == "accept" and _role(node, event) == "reviewer"

def _lifecycle_stage(event: Mapping[str, Any]) -> Optional[str]:
    kind = event.get("type")
    node = event.get("node") if isinstance(event.get("node"), str) else ""
    role = _role(node, event)
    if kind == "handover":
        return "intake"
    if kind == "submit" and role == "writer":
        return "write_submit"
    if kind == "receipt" and role == "writer" and event.get("status") == "completed" and _exit_clean(event):
        return "write_receipt"
    if kind == "submit" and role == "reviewer":
        return "review_submit"
    if _is_verdict(event):
        return "verdict"
    if kind == "pr_opened":
        return "pr_opened"
    if kind == "product_check" and _check_passed(event) and _ci_check(event) and not _deploy_check(event):
        return "ci_finished"
    if _is_merged(event):
        return "merged"
    deployed = event.get("status") == "deployed" or (kind == "product_check" and _check_passed(event) and _deploy_check(event))
    return "deployed" if deployed else None

def _raw_time(event: Mapping[str, Any]) -> Any:
    raw = event.get("timestamp")
    if raw is not None:
        return raw
    iso = event.get("timestamp_iso")
    if isinstance(iso, str) and iso.strip():
        return iso.strip()
    return event.get("timestamp_epoch")

def _kept_time(raw: Any) -> Any:
    """Positive ledger time only. Zero is a claim placeholder, not a missing stage."""
    parsed = _parse_timestamp(raw)
    if parsed is None:
        return None
    try:
        epoch = parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return None
    if isinstance(raw, bool) or not math.isfinite(epoch) or epoch <= 0:
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw) if raw.is_integer() else raw
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None

def _time_before(left: Any, right: Any) -> bool:
    earlier, later = _parse_timestamp(left), _parse_timestamp(right)
    if earlier is None:
        return False
    if later is None:
        return True
    return earlier < later

def _lifecycle_map(events: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    chosen: Dict[str, Any] = {}
    for event in events:
        stage = _lifecycle_stage(event)
        stamp = None if stage is None else _kept_time(_raw_time(event))
        if stamp is None:
            continue
        current = chosen.get(stage)
        if current is None or _time_before(stamp, current):
            chosen[stage] = stamp
    return {stage: chosen.get(stage, "unknown") for stage in _LIFECYCLE}

def _filled_lifecycle(events: Sequence[Mapping[str, Any]], index_events: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    life = _lifecycle_map(events)
    if "unknown" not in life.values():
        return life
    extra = _lifecycle_map(index_events)
    for stage in _LIFECYCLE:
        if life[stage] == "unknown" and extra[stage] != "unknown":
            life[stage] = extra[stage]
    return life

def _show_life(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return "unknown"
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value <= 0:
            return "unknown"
        return _num(float(value))
    text = value.strip()
    return "unknown" if not text or text in ("unknown", "0") else text

def _chosen_index(index_path: Any) -> Optional[str]:
    if index_path is not None:
        raw = os.fspath(index_path) if isinstance(index_path, os.PathLike) else index_path
        return raw.strip() if isinstance(raw, str) and raw.strip() else None
    env = os.environ.get("WORKRO_INDEX_PATH")
    return env.strip() if isinstance(env, str) and env.strip() else None

def _stamp_from_index(event: Mapping[str, Any]) -> Dict[str, Any]:
    if event.get("timestamp") is not None:
        return dict(event)
    iso, epoch = event.get("timestamp_iso"), event.get("timestamp_epoch")
    stamped = dict(event)
    if isinstance(iso, str) and iso.strip():
        stamped["timestamp"] = iso.strip()
    elif epoch is not None:
        stamped["timestamp"] = epoch
    return stamped

def _index_groups(state_dir: str, run_ids: Sequence[str], bound: Mapping[str, str], index_path: Any):
    empty: Dict[str, List[Mapping[str, Any]]] = {run_id: [] for run_id in run_ids}
    path = _chosen_index(index_path)
    if path is None:
        return empty
    try:
        from .run_index import derive_run_id, query_events
        rows = query_events(path, run_id=derive_run_id(state_dir))
    except (OSError, ValueError, ImportError):
        # An absent or unreadable opt-in index must not hide the ledger report.
        return empty
    stamped = [_stamp_from_index(row) for row in rows if isinstance(row, dict)]
    return _group_events(stamped, run_ids, bound)

def _paid_spend(events: Sequence[Mapping[str, Any]], snapshot: Any) -> Any:
    """Ledger cost_usd when no gateway source was passed. Unknown when a receipt usage cost is missing or unusable, or the gateway reading cannot be used."""
    parsed = _usage_rows(snapshot)
    if parsed is None:
        return _spend(events)
    if parsed == "unknown":
        return "unknown"
    rows, providers = parsed
    return _paid_window_cost(rows, providers, events, snapshot)

def _summarize(
    run_id: str, events: Sequence[Mapping[str, Any]], snapshot: Any,
    index_events: Sequence[Mapping[str, Any]] = (),
) -> Dict[str, Any]:
    writers: Dict[Tuple[str, str], int] = {}
    reviewers: Dict[Tuple[str, str], int] = {}
    local_writers = local_reviewers = 0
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
        "paid_spend": _paid_spend(events, snapshot),
        "lifecycle": _filled_lifecycle(events, index_events),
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
    index_path: Any = None,
) -> Dict[str, Any]:
    usage_snapshot = _resolve_usage_snapshot(snapshot, config_dir, snapshot_path)
    raw = os.fspath(state_dir) if isinstance(state_dir, os.PathLike) else state_dir
    ledger = _ReadOnlyLedger(raw)
    root = ledger.state_dir
    events, skipped = _load(ledger.path) if os.path.isdir(root) else ([], 0)
    run_ids, bound = _discover(root)
    grouped = _group_events(events, run_ids, bound)
    indexed = _index_groups(root, run_ids, bound, index_path)
    rows = [
        _summarize(run_id, grouped[run_id], usage_snapshot, indexed.get(run_id, ()))
        for run_id in run_ids
    ]
    return {"runs": rows, "skipped_lines": skipped}

def _num(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".") or "0"

def render_bench_report(
    state_dir: Any, *, as_json: bool = False, snapshot: Any = _MISSING,
    config_dir: Any = None, snapshot_path: Any = None, index_path: Any = None,
) -> str:
    report = build_bench_report(
        state_dir, snapshot=snapshot, config_dir=config_dir, snapshot_path=snapshot_path, index_path=index_path,
    )
    if as_json:
        return json.dumps(report, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n"
    trailer = f"skipped_lines: {report['skipped_lines']}\n"
    if not report["runs"]:
        return "runs: 0\n" + trailer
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
        life = row.get("lifecycle") if isinstance(row.get("lifecycle"), Mapping) else {}
        lines.extend(f"{stage}: {_show_life(life.get(stage, 'unknown'))}" for stage in _LIFECYCLE)
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n\n" + trailer
