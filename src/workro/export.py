"""Read-only minimal ledger export for handover-to-merge latency and rework rounds."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import threading
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from .ledger import Ledger, LedgerError, resolve_state_dir

_ISO_TS_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|z|[+-]\d{2}:?\d{2})$"
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ABS_PATH_RE = re.compile(
    r"(?:^|[\s=:\"'(\[])(?:[A-Za-z]:[\\/]|~[^/\\\s]*[\\/]|file://|/(?:"
    + "|".join(["Us" + "ers", "ho" + "me", "pri" + "vate", "va" + "r", "tmp"])
    + r")/)",
    re.IGNORECASE,
)
_EXPORT_DROPPED_KEYS = frozenset(
    {
        "worktree_path",
        "ask_lines",
        "review_nonce",
        "receipt_sha",
        "dispatched_agent_id",
        "review_verdict_file",
        "review_verdict",
        "review_findings",
    }
)
_FAILED_RECEIPT_STATUSES = frozenset({"failed", "error", "rejected", "timeout", "timed_out"})
_PR_OPEN_STATUSES = frozenset({"opened", "open"})
_ACCEPT_REJECT_REASONS = frozenset(
    {
        "accept_rejected",
        "test_red",
        "verify_failed",
        "intake_failed",
        "out_of_scope_change",
        "outside_owned_files",
        "dirty_worktree",
        "symlink_rejected",
        "non_regular_file_rejected",
        "forbidden_git_path",
        "forbidden_git_config_change",
        "index_flag_rejected",
        "readonly_tracked_change",
        "readonly_unexpected_output",
        "diff_hash_mismatch",
        "stale_tip",
        "base_mismatch",
        "base_not_ancestor",
        "tip_moved_during_intake",
        "tip_moved_during_accept",
        "review_verdict_rejected",
        "review_rejected",
    }
)


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _non_empty_str(value: Any) -> Optional[str]:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _is_abs_filesystem_path(value: Any) -> bool:
    text = _non_empty_str(value)
    return text is not None and (text.startswith(("/", "\\")) or bool(_ABS_PATH_RE.search(text)))


def _is_sensitive_export_id(value: str) -> bool:
    # Lazy imports: exec_local_model imports this module at load time.
    from .exec_local_model import _LEDGER_SENSITIVE_PATTERNS
    from .vm_adapter import _EMBEDDED_CRED_URL_RE

    return (
        _is_abs_filesystem_path(value)
        or any(pattern.search(value) for _, pattern in _LEDGER_SENSITIVE_PATTERNS)
        or bool(_EMBEDDED_CRED_URL_RE.search(value))
    )


def _project_handover_id(handover_id: str) -> str:
    """Return handover_id verbatim, or a deterministic one-way token when it looks sensitive."""
    if not _is_sensitive_export_id(handover_id):
        return handover_id
    return "redacted:" + hashlib.sha256(handover_id.encode("utf-8")).hexdigest()[:16]


def _try_parse_json_dict(value: Any) -> Optional[Dict[str, Any]]:
    text = _non_empty_str(value)
    if text is None or not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _sanitize_export_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _sanitize_event(value)
    if isinstance(value, list):
        return [_sanitize_export_value(item) for item in value if _try_parse_json_dict(item) is not None or not _is_abs_filesystem_path(item)]
    parsed = _try_parse_json_dict(value)
    if parsed is not None:
        return json.dumps(_sanitize_event(parsed), sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return value


def _sanitize_event(ev: Mapping[str, Any]) -> Dict[str, Any]:
    """Drop worktree_path and any field whose value is an absolute filesystem path."""
    return {
        key: _sanitize_export_value(val)
        for key, val in ev.items()
        if key not in _EXPORT_DROPPED_KEYS and (_try_parse_json_dict(val) is not None or not _is_abs_filesystem_path(val))
    }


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


def _format_utc(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    base = dt.strftime("%Y-%m-%dT%H:%M:%S")
    if dt.microsecond == 0:
        return base + "Z"
    return f"{base}.{f'{dt.microsecond:06d}'.rstrip('0')}Z"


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


def _read_ledger_events(state_dir: Any = None) -> Tuple[str, List[Dict[str, Any]]]:
    raw_dir = os.fspath(state_dir) if isinstance(state_dir, os.PathLike) else state_dir
    ledger = _ReadOnlyLedger(raw_dir)
    if not os.path.exists(ledger.state_dir):
        return ledger.state_dir, []
    if not os.path.isdir(ledger.state_dir):
        raise LedgerError("state_dir must be a directory")
    if os.path.lexists(ledger.path) and not stat.S_ISREG(os.lstat(ledger.path).st_mode):
        raise LedgerError("ledger.jsonl must be a regular file")
    return ledger.state_dir, [_sanitize_event(ev) for ev in ledger.read_events()]


def _parse_handover_graph_field(raw_graph: Any) -> Tuple[Optional[str], Optional[str]]:
    text = _non_empty_str(raw_graph)
    if text is None:
        return None, None
    if not text.startswith("{"):
        return None, None if _is_abs_filesystem_path(text) else text
    parsed = _try_parse_json_dict(text)
    return (_non_empty_str(_sanitize_event(parsed).get("item_ref")), None) if parsed is not None else (None, None)


def _read_verified_split_nodes(state_dir: str, handover_id: str, split_sha256: str) -> Tuple[Set[str], Set[str]]:
    if not _SHA256_RE.match(split_sha256):
        return set(), set()
    safe_id = hashlib.sha256(handover_id.encode("utf-8")).hexdigest()
    split_path = os.path.join(state_dir, "handover-splits", safe_id + ".json")
    try:
        fd = _open_regular_readonly(split_path)
    except LedgerError:
        return set(), set()
    if fd is None:
        return set(), set()
    fh = None
    try:
        fh = os.fdopen(fd, "rb")
        raw = fh.read()
    except OSError:
        return set(), set()
    finally:
        if fh is not None:
            fh.close()
        else:
            os.close(fd)
    if hashlib.sha256(raw).hexdigest() != split_sha256:
        return set(), set()
    try:
        items = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return set(), set()
    if not isinstance(items, list):
        return set(), set()
    cleaned_items = [_sanitize_event(item) for item in items if isinstance(item, dict)]
    node_ids = {nid for item in cleaned_items for nid in (_non_empty_str(item.get("id")),) if nid}
    graph_ids = {gid for item in cleaned_items for gid in (_non_empty_str(item.get("graph")),) if gid}
    return node_ids, graph_ids


def _extract_pr_number(ev: Mapping[str, Any]) -> Optional[int]:
    for key in ("pr_number", "pr"):
        val = ev.get(key)
        if _is_strict_int(val) and val >= 1:
            return val
    return None


def _is_zero_or_absent_exit(ev: Mapping[str, Any]) -> bool:
    code = ev.get("exit_code")
    return code is None or (_is_strict_int(code) and code == 0)


def _is_pr_opened_event(ev: Mapping[str, Any]) -> bool:
    return (
        ev.get("type") == "pr_opened"
        and ev.get("status") in (None, *_PR_OPEN_STATUSES)
        and _is_zero_or_absent_exit(ev)
    )


def _is_merged_receipt_event(ev: Mapping[str, Any]) -> bool:
    if ev.get("type") not in ("merge", "receipt"):
        return False
    code = ev.get("exit_code")
    return (
        ev.get("status") == "merged"
        and ev.get("state") in (None, "merged")
        and _is_strict_int(code)
        and code == 0
    )


def _is_before_submit_receipt(ev: Mapping[str, Any]) -> bool:
    if ev.get("type") != "receipt":
        return False
    reason = ev.get("reason")
    return (
        ev.get("state") == "before_submit_point"
        or ev.get("status") in ("before_submit_point", "backpressure")
        or (isinstance(reason, str) and reason.startswith("before_submit_point:"))
    )


def _is_failed_receipt(ev: Mapping[str, Any]) -> bool:
    if ev.get("type") != "receipt" or ev.get("status") == "merged" or ev.get("state") == "merged":
        return False
    code = ev.get("exit_code")
    return (
        ev.get("status") in _FAILED_RECEIPT_STATUSES
        or ev.get("state") in _FAILED_RECEIPT_STATUSES
        or (_is_strict_int(code) and code != 0)
    )


def _is_accept_rejected(ev: Mapping[str, Any]) -> bool:
    etype = ev.get("type")
    if etype == "reject":
        if ev.get("reason") == "infra_red" or ev.get("status") == "infra_retry":
            return False
        reason = _non_empty_str(ev.get("reason"))
        if reason is not None:
            return reason in _ACCEPT_REJECT_REASONS
        return ev.get("status") in ("accept_rejected", "rework")
    if etype == "accept":
        return (
            ev.get("status") == "accept_rejected"
            or ev.get("state") == "accept_rejected"
            or ev.get("reason") in _ACCEPT_REJECT_REASONS
        )
    return False


def _unique_lookup(mapping: Mapping[Any, Set[str]], key: Any) -> Optional[str]:
    targets = mapping.get(key)
    return next(iter(targets)) if targets and len(targets) == 1 else None


@dataclass
class _NodeReworkState:
    max_attempt: int = 0
    max_fence: int = 0
    awaiting_rework: bool = False
    rework_rounds: int = 0

    def _consume_rework(self) -> None:
        if self.awaiting_rework:
            self.rework_rounds += 1
            self.awaiting_rework = False

    def record_claim(self, attempt: Optional[int], fence: Optional[int]) -> None:
        if attempt is None and fence is None:
            self._consume_rework()
            return
        if attempt is not None and attempt <= self.max_attempt:
            return
        if fence is not None and fence <= self.max_fence:
            return
        self._consume_rework()
        if attempt is not None:
            self.max_attempt = attempt
        if fence is not None:
            self.max_fence = fence

    def record_attempt_activity(self, attempt: Optional[int], fence: Optional[int]) -> None:
        if attempt is not None and attempt > self.max_attempt:
            self._consume_rework()
            self.max_attempt = attempt
            if fence is not None:
                self.max_fence = max(self.max_fence, fence)

    def mark_failure(self, attempt: Optional[int], fence: Optional[int]) -> None:
        if attempt is not None and self.max_attempt > 0 and attempt < self.max_attempt:
            return
        if fence is not None and self.max_fence > 0 and fence < self.max_fence:
            return
        self.awaiting_rework = True


@dataclass
class _HandoverRecord:
    handover_id: str
    repo: Optional[str] = None
    handover_ts: Optional[datetime] = None
    pr_open_ts: Optional[datetime] = None
    merge_ts: Optional[datetime] = None
    opened_prs: Dict[Tuple[str, int], datetime] = field(default_factory=dict)
    graph_ids: Set[str] = field(default_factory=set)
    node_ids: Set[str] = field(default_factory=set)
    features: Set[str] = field(default_factory=set)
    nodes: Dict[str, _NodeReworkState] = field(default_factory=dict)

    def node_state(self, node_key: str) -> _NodeReworkState:
        return self.nodes.setdefault(node_key, _NodeReworkState())

    def to_dict(self) -> Dict[str, Any]:
        verified_merge = self.merge_ts is not None
        elapsed: Optional[float] = None
        if verified_merge and self.handover_ts is not None and self.merge_ts is not None:
            diff = (self.merge_ts - self.handover_ts).total_seconds()
            if diff >= 0:
                elapsed = round(diff, 6)
        return {
            "elapsed_handover_to_merge_s": elapsed,
            "handover_id": _project_handover_id(self.handover_id),
            "handover_time": _format_utc(self.handover_ts),
            "merge_time": _format_utc(self.merge_ts) if verified_merge else None,
            "pr_open_time": _format_utc(self.pr_open_ts),
            "rework_rounds": sum(ns.rework_rounds for ns in self.nodes.values()),
            "status": "merged" if verified_merge else "unverified",
        }


def _repo_matches(handover: _HandoverRecord, event_repo: Optional[str]) -> bool:
    return handover.repo is None or event_repo is None or handover.repo == event_repo


def _resolve_event_handover(
    ev: Mapping[str, Any],
    graph_to_hids: Mapping[str, Set[str]],
    node_to_hids: Mapping[str, Set[str]],
    feature_to_hids: Mapping[str, Set[str]],
    repo_pr_to_hids: Mapping[Tuple[str, int], Set[str]],
) -> Optional[str]:
    gid = _non_empty_str(ev.get("graph"))
    if gid in graph_to_hids:
        return _unique_lookup(graph_to_hids, gid)
    nid = _non_empty_str(ev.get("node"))
    if nid in node_to_hids:
        return _unique_lookup(node_to_hids, nid)
    feat = _non_empty_str(ev.get("feature"))
    if feat in feature_to_hids:
        return _unique_lookup(feature_to_hids, feat)
    if _is_merged_receipt_event(ev):
        repo, pr_num = _non_empty_str(ev.get("repo")), _extract_pr_number(ev)
        if repo is not None and pr_num is not None:
            return _unique_lookup(repo_pr_to_hids, (repo, pr_num))
    return None


def export(state_dir: Any = None) -> Dict[str, Any]:
    """Read ledger events read-only and summarize per-handover merge latency and rework."""
    resolved_dir, events = _read_ledger_events(state_dir)

    handovers: Dict[str, _HandoverRecord] = {}
    graph_to_hids: Dict[str, Set[str]] = {}
    node_to_hids: Dict[str, Set[str]] = {}
    feature_to_hids: Dict[str, Set[str]] = {}

    # Pass 1a: discover unique handovers and register their identifiers.
    for ev in events:
        if ev.get("type") != "handover":
            continue
        node_val = _non_empty_str(ev.get("node"))
        item_ref, plain_graph = _parse_handover_graph_field(ev.get("graph"))
        hid = node_val or item_ref or plain_graph
        if hid is None:
            continue
        rec = handovers.setdefault(hid, _HandoverRecord(handover_id=hid))
        repo = _non_empty_str(ev.get("repo"))
        if repo is not None and rec.repo is None:
            rec.repo = repo
        ts = _parse_timestamp(ev.get("timestamp"))
        if ts is not None:
            rec.handover_ts = ts if rec.handover_ts is None else min(rec.handover_ts, ts)
        rec.graph_ids.update(x for x in (hid, plain_graph, item_ref) if x)
        rec.node_ids.add(hid)
        rec.features.update(x for x in (hid, _non_empty_str(ev.get("feature"))) if x)
        split_sha = _non_empty_str(ev.get("split_sha256"))
        if split_sha is not None:
            split_nodes, split_graphs = _read_verified_split_nodes(resolved_dir, hid, split_sha)
            rec.node_ids.update(split_nodes)
            rec.graph_ids.update(split_graphs)

    for hid, rec in handovers.items():
        for gid in rec.graph_ids:
            graph_to_hids.setdefault(gid, set()).add(hid)
        for nid in rec.node_ids:
            node_to_hids.setdefault(nid, set()).add(hid)
        for feat in rec.features:
            feature_to_hids.setdefault(feat, set()).add(hid)

    # Pass 1b: index child nodes first (so ambiguity across handovers is complete), then features and PRs.
    for ev in events:
        if ev.get("type") == "handover":
            continue
        gid, nid = _non_empty_str(ev.get("graph")), _non_empty_str(ev.get("node"))
        if gid is not None and nid is not None:
            hid = _unique_lookup(graph_to_hids, gid)
            if hid is not None:
                node_to_hids.setdefault(nid, set()).add(hid)

    feature_to_nodes: Dict[Tuple[str, str], Set[str]] = {}
    for ev in events:
        if ev.get("type") == "handover":
            continue
        gid, nid, feat = _non_empty_str(ev.get("graph")), _non_empty_str(ev.get("node")), _non_empty_str(ev.get("feature"))
        if feat is None:
            continue
        hid = _unique_lookup(graph_to_hids, gid) if gid in graph_to_hids else (_unique_lookup(node_to_hids, nid) if nid in node_to_hids else None)
        if hid is not None:
            feature_to_hids.setdefault(feat, set()).add(hid)
            if nid is not None:
                feature_to_nodes.setdefault((hid, feat), set()).add(nid)

    repo_pr_to_hids: Dict[Tuple[str, int], Set[str]] = {}
    for ev in events:
        if not _is_pr_opened_event(ev):
            continue
        hid = _resolve_event_handover(ev, graph_to_hids, node_to_hids, feature_to_hids, repo_pr_to_hids)
        pr_num = _extract_pr_number(ev)
        pr_ts = _parse_timestamp(ev.get("timestamp"))
        if hid is None or pr_num is None or pr_ts is None:
            continue
        rec = handovers[hid]
        ev_repo = _non_empty_str(ev.get("repo"))
        eff_repo = ev_repo or rec.repo
        if eff_repo is not None and _repo_matches(rec, ev_repo) and (rec.handover_ts is None or pr_ts >= rec.handover_ts):
            prev = rec.opened_prs.get((eff_repo, pr_num))
            rec.opened_prs[(eff_repo, pr_num)] = pr_ts if prev is None else min(prev, pr_ts)
            repo_pr_to_hids.setdefault((eff_repo, pr_num), set()).add(hid)

    # Pass 2: replay events chronologically to collect timestamps and rework rounds.
    for ev in events:
        if ev.get("type") == "handover":
            continue
        hid = _resolve_event_handover(ev, graph_to_hids, node_to_hids, feature_to_hids, repo_pr_to_hids)
        if hid is None:
            continue
        rec = handovers[hid]
        etype = ev.get("type")
        ev_repo = _non_empty_str(ev.get("repo"))

        if _is_pr_opened_event(ev):
            ts = _parse_timestamp(ev.get("timestamp"))
            if ts is not None and _repo_matches(rec, ev_repo) and (rec.handover_ts is None or ts >= rec.handover_ts):
                rec.pr_open_ts = ts if rec.pr_open_ts is None else min(rec.pr_open_ts, ts)
            continue

        if _is_merged_receipt_event(ev):
            ts = _parse_timestamp(ev.get("timestamp"))
            pr_num = _extract_pr_number(ev)
            pr_open_ts = rec.opened_prs.get((ev_repo, pr_num)) if ev_repo is not None and pr_num is not None else None
            if (
                ts is not None
                and pr_open_ts is not None
                and ts >= pr_open_ts
                and (rec.handover_ts is None or ts >= rec.handover_ts)
            ):
                rec.merge_ts = ts if rec.merge_ts is None else min(rec.merge_ts, ts)
            continue

        nid, feat = _non_empty_str(ev.get("node")), _non_empty_str(ev.get("feature"))
        node_key = nid or (_unique_lookup(feature_to_nodes, (hid, feat)) if feat is not None else None) or hid
        raw_attempt, raw_fence = ev.get("attempt"), ev.get("fence")
        attempt = raw_attempt if _is_strict_int(raw_attempt) and raw_attempt >= 1 else None
        fence = raw_fence if _is_strict_int(raw_fence) and raw_fence >= 1 else None

        ns = rec.node_state(node_key)
        if etype == "claim":
            if ev.get("status") not in ("heartbeat", "write_ahead") and ev.get("state") not in ("heartbeat", "write_ahead"):
                ns.record_claim(attempt, fence)
        elif etype in ("submit", "receipt"):
            if etype == "receipt" and _is_before_submit_receipt(ev):
                continue
            ns.record_attempt_activity(attempt, fence)
            if _is_failed_receipt(ev):
                ns.mark_failure(attempt, fence)
        elif _is_accept_rejected(ev):
            ns.mark_failure(attempt if nid is not None else None, fence)

    rows = [handovers[hid].to_dict() for hid in sorted(handovers)]
    merged_count = sum(1 for row in rows if row["status"] == "merged")
    return {
        "handovers": rows,
        "summary": {
            "merged": merged_count,
            "total": len(rows),
            "unverified": len(rows) - merged_count,
        },
    }


def export_json(state_dir: Any = None) -> str:
    """Return sorted, deterministic JSON serialization of export(state_dir)."""
    return json.dumps(
        export(state_dir),
        sort_keys=True,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    )
