#!/usr/bin/env python3
"""Loopback-only read-only board for Workro runs, seats, and bot items (Python 3.9+ stdlib only).

Every setting comes from WORKRO_CONFIG_DIR/live-board.json; a missing or invalid file stops the
start. The optional routing config API is off unless --enable-routing-write is given.
"""

from __future__ import annotations

import argparse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import copy
from datetime import datetime, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import stat
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qs

_SCRIPT_DIR = Path(__file__).resolve().parent
_RELEASE_ROOT = _SCRIPT_DIR.parents[1]
for _entry in (str(_RELEASE_ROOT / "src"), str(_SCRIPT_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from workro import dispatch, host_reservations, ops_config, policy, readings, route, schema  # noqa: E402
import routing_config_store as rcs  # noqa: E402

SCHEMA_VERSION = 1
SECURITY_HEADERS = (
    ("Content-Security-Policy",
     "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
     "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Cache-Control", "no-store"),
)
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
CSRF_HEADER = "X-Live-Board-CSRF"
SAVE_PATH = "/api/routing-config/save"
ROLLBACK_PATH = "/api/routing-config/rollback"
MAX_BODY_BYTES = 262144
MAX_UI_BYTES = 4 * 1024 * 1024
MAX_SOURCE_BYTES = 4 * 1024 * 1024
MAX_JOURNAL_BYTES = 1024 * 1024
LEDGER_TAIL_BYTES = 512 * 1024
MAX_RECENT_RUNS = 30
MAX_ORCA_PAGES = 10
REMOTE_BOT_TIMEOUT_S = 2.5
MIN_REFRESH_INTERVAL_S = 0.5
DAY_S = 86400

SEAT_STARVATION_S = 1800
FILES_LOCK_S = 900
REWORK_CHURN_ROUNDS = 3
STALE_WAITING_S = DAY_S
NEEDS_YOU_OVERDUE_S = 4 * 3600

DEFAULT_PLANE_LABELS = {
    "local": "本机", "claude_cloud": "Claude 云端", "codex_cloud": "GPT 云端",
    "cursor_cloud": "Cursor 云端", "agy_cloud": "AGY 云端", "agy_native_cloud": "AGY 原生云端",
    "remote-a": "远端节点", "vm_free": "免费虚拟机", "vm_pro": "专业虚拟机",
}
EFFORTS = ("low", "medium", "high", "xhigh")
CATALOG_FIELDS = ("model", "family", "vendor", "effort", "status", "positioning", "best_for", "avoid_for")
SAVE_KEYS = frozenset({
    "target", "doc", "ratings", "disabled_models", "lane_status", "expected_version_sha256", "expected_revision",
})
ROLLBACK_KEYS = frozenset({"target", "backup_name", "backup_ts", "expected_version_sha256", "expected_revision"})
PATCH_KEYS = {"routing": ("ratings", "disabled_models"), "lanes": ("lane_status",)}

_NEEDS_YOU = frozenset({"needs_you", "needs_input", "blocked_on_you", "awaiting_you"})
_IN_PROGRESS = frozenset({"in_progress", "running", "active", "started", "doing"})
_WAITING = frozenset({"waiting", "blocked", "paused", "on_hold"})
_PLANNED = frozenset({"planned", "todo", "backlog", "queued", "open", "ready"})

# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

REDACTED = "[redacted]"
_PATH_TAIL = r"[^\s\"'<>,;)\]]*"
_HOME_ROOTS = "|".join(("Us" + "ers", "ho" + "me"))
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_REDACTIONS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]+-----.*?(?:-----END [A-Z0-9 ]+-----|$)"),
    ops_config._CREDENTIAL_SHAPE_RE,
    ops_config._CRED_KV_RE,
    ops_config._EMAIL_RE,
    re.compile(r"(?<![A-Za-z0-9])acct-[A-Za-z0-9_-]+"),
    re.compile(r"(?i)(?<![A-Za-z0-9])MRN[\s:#-]*\d{4,}"),
    re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)"),
    re.compile(r"(?:/private)?/(?:" + _HOME_ROOTS + r")/" + _PATH_TAIL),
    re.compile(r"(?:/private)?/(?:tmp|var/tmp|var/folders)/" + _PATH_TAIL),
    re.compile(r"(?<![A-Za-z0-9_])~[^/\s]*/\." + _PATH_TAIL),
    re.compile(
        r"(?<![A-Za-z0-9.])(?:10(?:\." + _OCTET + r"){3}|172\.(?:1[6-9]|2\d|3[01])(?:\." + _OCTET + r"){2}"
        r"|192\.168(?:\." + _OCTET + r"){2}|169\.254(?:\." + _OCTET + r"){2})(?::\d{1,5})?"
        r"(?![A-Za-z0-9]|\.[A-Za-z0-9.])"),
    re.compile(r"(?i)(?<![0-9a-z:])(?:f[cd][0-9a-f]{2}|fe[89ab][0-9a-f])(?::[0-9a-f]{0,4}){1,7}"),
    ops_config._PRIVATE_HOST_RE,
)
_PR_URL_RE = re.compile(r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]{0,8}$")
_PR_REF_RE = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]{0,8})$")
_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CURSOR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:=+/-]{0,255}$")


def _redact_entropy(match: "re.Match[str]") -> str:
    return REDACTED if ops_config._is_high_entropy_token(match.group()) else match.group()


def sanitize_text(value: Any, limit: int = 240) -> str:
    """Drop control characters and replace secret, identity, path, and private-network shapes."""
    if type(value) is not str:
        return ""
    text = "".join(" " if ch in "\t\r\n" else ch for ch in value
                   if ch in "\t\r\n" or not (ord(ch) < 32 or 127 <= ord(ch) < 160 or 0xD800 <= ord(ch) <= 0xDFFF))
    for pattern in _REDACTIONS:
        text = pattern.sub(REDACTED, text)
    text = ops_config._HIGH_ENTROPY_SEG_RE.sub(_redact_entropy, text).strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def sanitize_json(value: Any) -> Any:
    if type(value) is str:
        return sanitize_text(value, 2000)
    if type(value) is list:
        return [sanitize_json(item) for item in value]
    if type(value) is dict:
        return {sanitize_text(key, 200) if type(key) is str else key: sanitize_json(item)
                for key, item in value.items()}
    return value


def safe_pr_url(value: Any) -> Optional[str]:
    """Accept only a plain GitHub pull request URL that redaction leaves untouched."""
    if type(value) is not str or _PR_URL_RE.fullmatch(value) is None or sanitize_text(value, 400) != value:
        return None
    return value


def _item_pr_url(raw: Mapping[str, Any]) -> Optional[str]:
    links = raw.get("links")
    if type(links) is not list:
        return None
    for entry in reversed(links):
        if type(entry) is not dict or entry.get("kind") != "pr":
            continue
        ref = entry.get("ref")
        match = _PR_REF_RE.fullmatch(ref) if type(ref) is str else None
        if match is None or any(part in (".", "..") for part in match.group(1).split("/")):
            return None
        return safe_pr_url(f"https://github.com/{match.group(1)}/pull/{match.group(2)}")
    return None


def _epoch(value: Any) -> Optional[float]:
    if type(value) in (int, float):
        number = float(value)
        if not math.isfinite(number) or number <= 0:
            return None
        return number / 1000.0 if number > 1e11 else number
    if type(value) is str and value:
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _iso(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))
    except (OverflowError, OSError, ValueError):
        return None


def _age(now: float, epoch: Optional[float]) -> Optional[int]:
    return None if epoch is None else max(0, int(now - epoch))


# ---------------------------------------------------------------------------
# Request guards
# ---------------------------------------------------------------------------

_HOST_HEADER_RE = re.compile(r"^(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+)(?::([1-9][0-9]{0,4}))?$")
_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_ORIGIN_RE = re.compile(r"^(https?)://([^/?#@\s]+)$")
_CONTENT_TYPE_RE = re.compile(r"^application/json(?:\s*;\s*charset\s*=\s*\"?utf-8\"?)?$", re.IGNORECASE)


def validate_loopback_bind(host: Any) -> str:
    """Return the normalized bind host, or raise ValueError for anything that is not loopback."""
    name = host.strip().lower() if type(host) is str else ""
    if name not in LOOPBACK_HOSTS:
        raise ValueError("bind_host_not_loopback")
    return name


def match_host(values: Sequence[str], allowed_hosts: Sequence[str], allowed_suffixes: Sequence[str]) -> Optional[str]:
    """Return the lowercase host name of one acceptable Host header, else None."""
    if len(values) != 1:
        return None
    match = _HOST_HEADER_RE.fullmatch(values[0])
    if match is None or (match.group(2) and int(match.group(2)) > 65535):
        return None
    name = match.group(1).lower()
    if name == "[::1]":
        return "::1"
    if name.startswith("[") or len(name) > 253:
        return None
    if name in LOOPBACK_HOSTS or name in allowed_hosts:
        return name
    for suffix in allowed_suffixes:
        if name.endswith("." + suffix):
            head = name[:-len(suffix) - 1]
            if head and all(_LABEL_RE.fullmatch(label) for label in head.split(".")):
                return name
    return None


def origin_matches(values: Sequence[str], raw_host: str, host_name: str) -> bool:
    """One Origin with no path, query, fragment, or userinfo, equal to Host; https unless loopback."""
    if len(values) != 1:
        return False
    match = _ORIGIN_RE.fullmatch(values[0])
    if match is None or match.group(2).lower() != raw_host.lower():
        return False
    return host_name in LOOPBACK_HOSTS or match.group(1) == "https"


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------

class CollectError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _read_regular(path: Path, limit: int, *, tail: bool = False) -> Optional[bytes]:
    """Read one regular file without following a symlink. None when it is absent or refused."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (st.st_size > limit and not tail):
            return None
        cut = st.st_size > limit
        if cut:
            os.lseek(fd, st.st_size - limit, os.SEEK_SET)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(limit)
        return data.split(b"\n", 1)[-1] if cut else data
    except OSError:
        return None
    finally:
        os.close(fd)


_CANONICAL_PLANES = frozenset(ops_config.CANONICAL_PLANE_IDS)
_PLANE_CAP_KEY = "plane_caps"
_TOTAL_CAP_KEY = "max_inflight_dispatches"
_PLACEMENT_CAP_KEY = "max_inflight_dispatches_by_placement"
_LANE_CAP_KEY = "max_inflight_dispatches_by_lane"
_HOST_RESERVATIONS_FILE = "host-reservations.json"
_INFLIGHT_EVENT_TYPES = frozenset({
    "route", "submit", "receipt", "worker_release", "unknown_submitted", "dispatch_unknown", "release",
})
_MAX_LEDGER_SEAT_CACHE = 2048
_MAX_LEDGER_SEAT_CACHE_CAP = 4096
_MAX_LEDGER_FACTS_CACHE = 512
_MAX_JOURNAL_CACHE = 4096
HANDLER_TIMEOUT_S = 10
_LEDGER_SEAT_CACHE_LOCK = threading.Lock()
_LEDGER_SEAT_CACHE_LIMIT = _MAX_LEDGER_SEAT_CACHE
_LEDGER_SEAT_CACHE: "OrderedDict[str, Tuple[Tuple[int, int, int, int, int], Tuple[Tuple[str, str, str, Optional[float], Optional[str]], ...]]]" = OrderedDict()
_LEDGER_FACTS_CACHE_LOCK = threading.Lock()
_LEDGER_FACTS_CACHE: "OrderedDict[Tuple[str, int, int, int, int, int], Dict[str, Any]]" = OrderedDict()


def _ledger_seat_cache_limit(candidate_count: int = 0) -> int:
    return min(_MAX_LEDGER_SEAT_CACHE_CAP, max(_MAX_LEDGER_SEAT_CACHE, int(candidate_count) * 2))


def _ensure_ledger_seat_cache_limit(candidate_count: int) -> int:
    global _LEDGER_SEAT_CACHE_LIMIT
    needed = _ledger_seat_cache_limit(candidate_count)
    with _LEDGER_SEAT_CACHE_LOCK:
        if needed > _LEDGER_SEAT_CACHE_LIMIT:
            _LEDGER_SEAT_CACHE_LIMIT = needed
        return min(_MAX_LEDGER_SEAT_CACHE_CAP, max(_MAX_LEDGER_SEAT_CACHE, _LEDGER_SEAT_CACHE_LIMIT))


def _stat_sig(st: os.stat_result) -> Tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def _ledger_facts_stat_key(raw_path: str, st: os.stat_result) -> Tuple[str, int, int, int, int, int]:
    return (raw_path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _read_regular_tail_checked(
    path: Path, limit: int,
) -> Tuple[Optional[bytes], Optional[Tuple[str, int, int, int, int, int]]]:
    """Read one regular file tail without following symlinks; return (data, stable_stat_key_or_None)."""
    raw_path = str(path)
    try:
        fd = os.open(raw_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None, None
    try:
        st_before = os.fstat(fd)
        if not stat.S_ISREG(st_before.st_mode):
            return None, None
        cut = st_before.st_size > limit
        if cut:
            os.lseek(fd, st_before.st_size - limit, os.SEEK_SET)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(limit)
        st_after = os.fstat(fd)
        stable_key: Optional[Tuple[str, int, int, int, int, int]] = None
        key_before = _ledger_facts_stat_key(raw_path, st_before)
        key_after = _ledger_facts_stat_key(raw_path, st_after)
        expected_len = limit if cut else st_before.st_size
        if key_before == key_after and len(data) == expected_len:
            try:
                lst_after = os.lstat(raw_path)
            except OSError:
                lst_after = None
            if (
                lst_after is not None
                and stat.S_ISREG(lst_after.st_mode)
                and _ledger_facts_stat_key(raw_path, lst_after) == key_after
            ):
                stable_key = key_after
        return (data.split(b"\n", 1)[-1] if cut else data), stable_key
    except OSError:
        return None, None
    finally:
        os.close(fd)


def _unique(
    values: List[str],
    value: Any,
    limit: int = 64,
    *,
    seen_raw: Optional[set] = None,
    seen_san: Optional[set] = None,
) -> None:
    if type(value) is not str or not value:
        return
    if seen_raw is not None:
        if value in seen_raw:
            return
        seen_raw.add(value)
    text = sanitize_text(value, limit)
    if not text:
        return
    if seen_san is not None:
        if text not in seen_san:
            seen_san.add(text)
            values.append(text)
    elif text not in values:
        values.append(text)


def _read_ledger_events(path: Path) -> List[Dict[str, Any]]:
    """Read whitelisted JSON event objects from one ledger tail. Never raises."""
    data = _read_regular(path, LEDGER_TAIL_BYTES, tail=True)
    events: List[Dict[str, Any]] = []
    for line in (data or b"").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if type(event) is dict and type(event.get("type")) is str:
            events.append(event)
    return events


def _has_manual_worker_release_after(
    events: Sequence[Mapping[str, Any]],
    start_idx: int,
    node: str,
    *,
    attempt: Any = None,
    fence: Any = None,
    placement: Optional[str] = None,
    lane: Optional[str] = None,
) -> bool:
    """Return True if a compatible manual worker_release follows an unknown_submitted event."""
    for ev in events[start_idx + 1:]:
        if ev.get("type") != "worker_release" or ev.get("node") != node:
            continue
        if ev.get("status") not in ("operator_override", "stopped_and_released", "released"):
            continue
        if attempt is not None and ev.get("attempt") is not None and ev.get("attempt") != attempt:
            continue
        if fence is not None and ev.get("fence") is not None and ev.get("fence") != fence:
            continue
        ev_pl = dispatch._normalize_event_placement(ev.get("placement"))
        if ev_pl is not None and placement is not None and ev_pl != placement:
            continue
        ev_lane = dispatch._strip_token(ev.get("lane"))
        if ev_lane is not None and lane is not None and ev_lane != lane:
            continue
        return True
    return False


def _extract_inflight_seat_records(
    events: Sequence[Mapping[str, Any]],
) -> Tuple[Tuple[str, str, str, Optional[float], Optional[str]], ...]:
    """Resolve open dispatches from parsed ledger events into immutable (plane, node, kind, ts, lane) records."""
    if not events:
        return ()
    normalized: List[Mapping[str, Any]] = []
    submit_ts: Dict[Tuple[str, Any, Any], Optional[float]] = {}
    submit_node_ts: Dict[str, Optional[float]] = {}
    unknown_ts: Dict[str, Optional[float]] = {}
    unknown_kind: Dict[str, str] = {}
    unknown_ev: Dict[str, Mapping[str, Any]] = {}
    unknown_idx: Dict[str, int] = {}
    for ev in events:
        if type(ev) is not dict or type(ev.get("type")) is not str:
            continue
        kind = ev["type"]
        if kind == "submit" and "status" not in ev and ev.get("state") in (None, "submitted"):
            ev = {**ev, "status": "submitted"}
        normalized.append(ev)
        node = ev.get("node")
        if type(node) is not str or not node:
            continue
        stamp = _epoch(ev.get("timestamp"))
        if dispatch._is_open_submit(ev, kind):
            submit_ts[(node, ev.get("fence"), ev.get("attempt"))] = stamp
            submit_node_ts[node] = stamp
    try:
        for idx, ev in host_reservations.replay_activity(normalized):
            if ev.get("type") != "unknown_submitted":
                continue
            node = ev.get("node")
            if type(node) is not str or not node:
                continue
            unknown_ts[node] = _epoch(ev.get("timestamp"))
            unknown_kind[node] = "light" if ev.get("node_type") == "review" else "heavy"
            unknown_ev[node] = ev
            unknown_idx[node] = idx
        inflight, unknown_nodes = dispatch._resolve_inflight_entries(normalized)
    except Exception:
        raise CollectError("ledger_unreadable") from None

    records: List[Tuple[str, str, str, Optional[float], Optional[str]]] = []
    for sub in inflight:
        placement = sub.get("resolved_placement")
        node = sub.get("node")
        if placement not in _CANONICAL_PLANES or type(node) is not str or not node:
            continue
        ts = submit_ts.get((node, sub.get("fence"), sub.get("attempt")))
        if ts is None:
            ts = submit_node_ts.get(node)
        raw_lane = sub.get("resolved_lane")
        lane = raw_lane.strip() if type(raw_lane) is str and raw_lane.strip() else None
        records.append((
            placement,
            sanitize_text(node, 96),
            "light" if sub.get("node_type") == "review" else "heavy",
            ts,
            lane,
        ))

    if unknown_nodes:
        try:
            unsettled = host_reservations._extract_unsettled_ledger_attempts(normalized, host_seats=True)
        except Exception:
            raise CollectError("ledger_unreadable") from None
        unsettled_unknown = [
            item["event"] for item in unsettled
            if isinstance(item, Mapping)
            and item.get("state") == "unknown"
            and isinstance(item.get("event"), Mapping)
        ]
        used_unsettled: List[bool] = [False] * len(unsettled_unknown)

        def _consume_unsettled_unknown(
            node: str,
            *,
            attempt: Any = None,
            fence: Any = None,
            sample_ref: Any = None,
        ) -> bool:
            for idx, uev in enumerate(unsettled_unknown):
                if used_unsettled[idx] or uev.get("node") != node:
                    continue
                if attempt is not None and uev.get("attempt") is not None and uev.get("attempt") != attempt:
                    continue
                if fence is not None and uev.get("fence") is not None and uev.get("fence") != fence:
                    continue
                if sample_ref is not None and uev.get("sample_ref") is not None and uev.get("sample_ref") != sample_ref:
                    continue
                used_unsettled[idx] = True
                return True
            return False

        for node, (placement, raw_lane) in unknown_nodes.items():
            if placement not in _CANONICAL_PLANES or type(node) is not str or not node:
                continue
            lane = raw_lane.strip() if type(raw_lane) is str and raw_lane.strip() else None
            uev = unknown_ev.get(node) or {}
            is_legacy_unknown = (
                uev.get("type") == "unknown_submitted"
                and not uev.get("dispatch_id")
                and not uev.get("sample_ref")
            )
            if (
                is_legacy_unknown
                and _has_manual_worker_release_after(
                    normalized,
                    unknown_idx.get(node, -1),
                    node,
                    attempt=uev.get("attempt"),
                    fence=uev.get("fence"),
                    placement=placement,
                    lane=lane,
                )
                and not _consume_unsettled_unknown(
                    node,
                    attempt=uev.get("attempt"),
                    fence=uev.get("fence"),
                    sample_ref=uev.get("sample_ref"),
                )
            ):
                continue
            records.append((
                placement,
                sanitize_text(node, 96),
                unknown_kind.get(node, "heavy"),
                unknown_ts.get(node),
                lane,
            ))
    return tuple(records)


def _materialize_inflight_seats(
    records: Sequence[Tuple[str, str, str, Optional[float], Optional[str]]],
    *,
    now: Optional[float] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    by_plane: Dict[str, List[Dict[str, Any]]] = {}
    for placement, node, kind, ts, lane in records:
        seat: Dict[str, Any] = {
            "node": node,
            "placement": placement,
            "kind": kind,
            "age_s": _age(now, ts) if now is not None else None,
        }
        if lane:
            seat["lane"] = lane
        by_plane.setdefault(placement, []).append(seat)
    return by_plane


def _extract_inflight_seats(
    events: Sequence[Mapping[str, Any]],
    *,
    now: Optional[float] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Resolve open dispatches from parsed ledger events into sanitized seats by placement."""
    return _materialize_inflight_seats(_extract_inflight_seat_records(events), now=now)


def _read_ledger_inflight_seats(path: Path, *, now: Optional[float] = None) -> Dict[str, List[Dict[str, Any]]]:
    """Stream a complete regular ledger file and replay open dispatches (stat-cached, fail-safe)."""
    raw_path = str(path)
    try:
        lst = os.lstat(raw_path)
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except OSError:
        raise CollectError("ledger_unreadable") from None
    if not stat.S_ISREG(lst.st_mode):
        raise CollectError("ledger_unreadable")
    lstat_sig = _stat_sig(lst)
    with _LEDGER_SEAT_CACHE_LOCK:
        cached = _LEDGER_SEAT_CACHE.get(raw_path)
        if cached is not None and cached[0] == lstat_sig:
            _LEDGER_SEAT_CACHE.move_to_end(raw_path)
            return _materialize_inflight_seats(cached[1], now=now)

    try:
        fd = os.open(raw_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise CollectError("ledger_unreadable") from None
    events: List[Dict[str, Any]] = []
    bytes_read = 0
    had_unstable = False
    st_before: Optional[os.stat_result] = None
    st_after: Optional[os.stat_result] = None
    try:
        st_before = os.fstat(fd)
        if not stat.S_ISREG(st_before.st_mode):
            raise CollectError("ledger_unreadable")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            for raw_line in stream:
                bytes_read += len(raw_line)
                stripped = raw_line.strip()
                if not stripped:
                    continue
                if not raw_line.endswith(b"\n"):
                    had_unstable = True
                try:
                    event = json.loads(stripped)
                except (ValueError, UnicodeDecodeError, RecursionError):
                    if not raw_line.endswith(b"\n"):
                        had_unstable = True
                        continue
                    raise CollectError("ledger_unreadable") from None
                if type(event) is not dict:
                    raise CollectError("ledger_unreadable")
                if event.get("type") in _INFLIGHT_EVENT_TYPES:
                    events.append(event)
            st_after = os.fstat(stream.fileno())
    except OSError:
        raise CollectError("ledger_unreadable") from None
    finally:
        if fd >= 0:
            os.close(fd)

    records = _extract_inflight_seat_records(events)
    if (
        not had_unstable
        and st_before is not None
        and st_after is not None
        and _stat_sig(st_before) == _stat_sig(st_after)
        and st_after.st_size == bytes_read
    ):
        sig = _stat_sig(st_after)
        with _LEDGER_SEAT_CACHE_LOCK:
            limit = min(_MAX_LEDGER_SEAT_CACHE_CAP, max(_MAX_LEDGER_SEAT_CACHE, _LEDGER_SEAT_CACHE_LIMIT))
            _LEDGER_SEAT_CACHE[raw_path] = (sig, records)
            _LEDGER_SEAT_CACHE.move_to_end(raw_path)
            while len(_LEDGER_SEAT_CACHE) > limit:
                _LEDGER_SEAT_CACHE.popitem(last=False)
    return _materialize_inflight_seats(records, now=now)


def _limit_host_planes(limits_doc: Optional[Mapping[str, Any]]) -> frozenset:
    """Return canonical plane IDs mapped to physical hosts in limits.json, if readable."""
    if not isinstance(limits_doc, Mapping):
        return frozenset()
    raw = limits_doc.get("hosts")
    if type(raw) is dict and "value" in raw:
        raw = raw.get("value")
    if type(raw) is not dict:
        return frozenset()
    out = set()
    for entry in raw.values():
        if type(entry) is dict and type(entry.get("placements")) is list:
            for item in entry["placements"]:
                if type(item) is str and item in _CANONICAL_PLANES:
                    out.add(item)
    return frozenset(out)


def _parse_limits_caps(
    limits_doc: Mapping[str, Any],
) -> Tuple[bool, Dict[str, int], Dict[str, int], Dict[str, int], Optional[int], frozenset, frozenset]:
    """Validate and extract plane/placement/lane/total caps and host-mapped placements from limits.json.

    Returns (ok, plane_caps, placement_caps, lane_caps, total_cap, limit_host_planes, host_mapped_placements).
    """
    plane_caps: Dict[str, int] = {}
    if _PLANE_CAP_KEY in limits_doc:
        raw_pc = limits_doc[_PLANE_CAP_KEY]
        if type(raw_pc) is not dict:
            return False, {}, {}, {}, None, frozenset(), frozenset()
        if "value" in raw_pc:
            if not route._valid_cap_wrapper(raw_pc):
                return False, {}, {}, {}, None, frozenset(), frozenset()
            raw_pc = raw_pc["value"]
        for key, val in raw_pc.items():
            if type(key) is not str or key not in route.PLANES:
                return False, {}, {}, {}, None, frozenset(), frozenset()
            if key == "cloud" and val is None:
                continue
            if type(val) is not int or val < 1:
                return False, {}, {}, {}, None, frozenset(), frozenset()
            plane_caps[key] = val

    placement_caps, pl_ok = route._parse_inflight_cap_map(limits_doc, _PLACEMENT_CAP_KEY, min_val=1)
    if not pl_ok or placement_caps is None:
        return False, {}, {}, {}, None, frozenset(), frozenset()

    lane_caps, ln_ok = route._parse_inflight_cap_map(limits_doc, _LANE_CAP_KEY, min_val=0)
    if not ln_ok or lane_caps is None:
        return False, {}, {}, {}, None, frozenset(), frozenset()

    if _TOTAL_CAP_KEY in limits_doc:
        raw_total, total_ok = readings._extract_limit_number(dict(limits_doc), (_TOTAL_CAP_KEY,), 0)
        if not total_ok or raw_total <= 0:
            return False, {}, {}, {}, None, frozenset(), frozenset()
        total_cap: Optional[int] = raw_total
    else:
        total_cap = sum(plane_caps.values()) if plane_caps else None

    exec_hosts, peh_ok = readings.parse_placement_exec_hosts(limits_doc)
    if not peh_ok or exec_hosts is None:
        return False, {}, {}, {}, None, frozenset(), frozenset()

    if "hosts" in limits_doc:
        raw_hosts = limits_doc["hosts"]
        if type(raw_hosts) is not dict:
            return False, {}, {}, {}, None, frozenset(), frozenset()
        if "value" in raw_hosts and type(raw_hosts.get("value")) is not dict:
            return False, {}, {}, {}, None, frozenset(), frozenset()
    limit_host_planes = _limit_host_planes(limits_doc)
    host_mapped = frozenset(exec_hosts) | limit_host_planes
    return True, plane_caps, placement_caps, lane_caps, total_cap, limit_host_planes, host_mapped


def _empty_ledger_facts() -> Dict[str, Any]:
    return {
        "nodes": [], "placements": [], "agents": [], "models": [], "rework_rounds": 0,
        "pr_number": None, "last_event": None, "last_event_at": None, "started_at": None,
    }


def _evict_ledger_facts_cache_for_path(raw_path: str) -> None:
    with _LEDGER_FACTS_CACHE_LOCK:
        stale = [key for key in _LEDGER_FACTS_CACHE if key[0] == raw_path]
        for key in stale:
            del _LEDGER_FACTS_CACHE[key]


def _clone_ledger_facts(entry: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "nodes": list(entry["nodes"]),
        "placements": list(entry["placements"]),
        "agents": list(entry["agents"]),
        "models": list(entry["models"]),
        "rework_rounds": entry["rework_rounds"],
        "pr_number": entry["pr_number"],
        "last_event": entry["last_event"],
        "last_event_at": entry["last_event_at"],
        "started_at": entry["started_at"],
    }


def _ledger_facts(
    path: Path,
    *,
    now: Optional[float] = None,
    collect_inflight: bool = False,
    raise_on_unreadable: bool = False,
) -> Dict[str, Any]:
    """Whitelisted facts from one run ledger tail (stat-cached, fail-closed), plus inflight seats when requested."""
    raw_path = str(path)
    try:
        lst = os.lstat(raw_path)
    except (FileNotFoundError, NotADirectoryError):
        facts = _empty_ledger_facts()
        if collect_inflight:
            facts["inflight_by_plane"] = {}
        return facts
    except OSError:
        _evict_ledger_facts_cache_for_path(raw_path)
        if raise_on_unreadable:
            raise CollectError("ledger_unreadable")
        facts = _empty_ledger_facts()
        if collect_inflight:
            facts["inflight_by_plane"] = {}
        return facts
    if not stat.S_ISREG(lst.st_mode):
        _evict_ledger_facts_cache_for_path(raw_path)
        if raise_on_unreadable:
            raise CollectError("ledger_unreadable")
        facts = _empty_ledger_facts()
        if collect_inflight:
            facts["inflight_by_plane"] = {}
        return facts

    lstat_key = _ledger_facts_stat_key(raw_path, lst)
    with _LEDGER_FACTS_CACHE_LOCK:
        cached = _LEDGER_FACTS_CACHE.get(lstat_key)
        if cached is not None:
            _LEDGER_FACTS_CACHE.move_to_end(lstat_key)
            facts = _clone_ledger_facts(cached)
            cached_hit = True
        else:
            cached_hit = False
    if cached_hit:
        if collect_inflight:
            facts["inflight_by_plane"] = _read_ledger_inflight_seats(path, now=now)
        return facts

    facts = _empty_ledger_facts()
    data, stable_key = _read_regular_tail_checked(path, LEDGER_TAIL_BYTES)
    if data is None:
        _evict_ledger_facts_cache_for_path(raw_path)
        if raise_on_unreadable:
            raise CollectError("ledger_unreadable")
        facts = _empty_ledger_facts()
        if collect_inflight:
            facts["inflight_by_plane"] = {}
        return facts

    seen_raw_nodes: set = set()
    seen_san_nodes: set = set()
    seen_raw_placements: set = set()
    seen_san_placements: set = set()
    seen_raw_agents: set = set()
    seen_san_agents: set = set()
    seen_raw_models: set = set()
    seen_san_models: set = set()
    last_kind: Optional[str] = None
    had_bad_line = False
    for line in data.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            had_bad_line = True
            continue
        if type(event) is not dict or type(event.get("type")) is not str:
            continue
        kind = event["type"]
        _unique(facts["nodes"], event.get("node"), 96, seen_raw=seen_raw_nodes, seen_san=seen_san_nodes)
        if kind in ("route", "submit"):
            _unique(facts["placements"], event.get("placement"), seen_raw=seen_raw_placements, seen_san=seen_san_placements)
            _unique(facts["agents"], event.get("agent"), seen_raw=seen_raw_agents, seen_san=seen_san_agents)
            _unique(facts["models"], event.get("model"), seen_raw=seen_raw_models, seen_san=seen_san_models)
        elif kind == "reject":
            facts["rework_rounds"] += 1
        elif kind == "pr_opened":
            number = event.get("pr_number", event.get("pr"))
            if type(number) is int and number > 0:
                facts["pr_number"] = number
        stamp = _epoch(event.get("timestamp"))
        if stamp is not None and facts["started_at"] is None:
            facts["started_at"] = stamp
        last_kind = kind
        facts["last_event_at"] = stamp
    if last_kind is not None:
        facts["last_event"] = sanitize_text(last_kind, 32)
    if collect_inflight:
        facts["inflight_by_plane"] = _read_ledger_inflight_seats(path, now=now)
    if stable_key is not None and not had_bad_line:
        with _LEDGER_FACTS_CACHE_LOCK:
            _LEDGER_FACTS_CACHE[stable_key] = _clone_ledger_facts(facts)
            _LEDGER_FACTS_CACHE.move_to_end(stable_key)
            while len(_LEDGER_FACTS_CACHE) > _MAX_LEDGER_FACTS_CACHE:
                _LEDGER_FACTS_CACHE.popitem(last=False)
    return facts


class Collector:
    """Builds the frozen v1 snapshot behind a TTL cache with single-flight collection."""

    def __init__(self, cfg: Mapping[str, Any], config_dir: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.cfg = cfg
        self.config_dir = Path(config_dir)
        self.state_root = self.config_dir / "state"
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: Optional[Dict[str, Any]] = None
        self._cache_at = -math.inf
        self._last_start = -math.inf
        self._generation = 0
        self._flight: Optional[threading.Event] = None
        self.collections = 0
        self._env = {name: os.environ[name] for name in rcs._CHILD_ENV_KEEP if name in os.environ}
        self._env.setdefault("PATH", "/usr/bin:/bin")
        self._env["WORKRO_CONFIG_DIR"] = str(self.config_dir)
        self._journal_cache_lock = threading.Lock()
        self._journal_cache: "OrderedDict[str, Tuple[Tuple[int, int, int, int, int], Dict[str, Any]]]" = OrderedDict()
        n_bots = len(cfg["local_bots"]) + len(cfg["remote_bots"])
        self._pool_workers = min(32, max(6, (3 + n_bots) * 2))
        self._pool: Optional[ThreadPoolExecutor] = None

    def _executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=self._pool_workers, thread_name_prefix="live-board")
            return self._pool

    def close(self) -> None:
        with self._lock:
            pool = self._pool
            self._pool = None
        if pool is not None:
            pool.shutdown(wait=False)

    # -- cache ------------------------------------------------------------

    def invalidate_cache(self) -> None:
        with self._lock:
            self._generation += 1
            self._cache = None

    def _cached(self, now: float) -> Dict[str, Any]:
        out = dict(self._cache or {})
        out["cached"] = True
        out["cache_age_ms"] = max(0, int((now - self._cache_at) * 1000)) if math.isfinite(self._cache_at) else 0
        return out

    def snapshot(self, force: bool = False) -> Dict[str, Any]:
        while True:
            with self._lock:
                now = time.monotonic()
                if self._cache is not None:
                    fresh = now - self._cache_at < float(self.cfg["cache_ttl_s"])
                    throttled = now - self._last_start < MIN_REFRESH_INTERVAL_S
                    if (fresh and not force) or (force and throttled):
                        return self._cached(now)
                flight = self._flight
                if flight is None:
                    flight = self._flight = threading.Event()
                    self._last_start = now
                    generation = self._generation
                    break
            if flight.wait(float(self.cfg["collection_budget_s"]) + 5.0):
                force = False
        try:
            snap = self.collect()
            with self._lock:
                if generation == self._generation:
                    self._cache = snap
                    self._cache_at = time.monotonic()
        finally:
            with self._lock:
                self._flight = None
            flight.set()
        return dict(snap)

    # -- sources ----------------------------------------------------------

    def _run_json(self, argv: Sequence[str], timeout_s: float) -> Any:
        if timeout_s <= 0:
            raise CollectError("timeout")
        state, returncode, stdout = rcs.run_bounded(
            argv, env=self._env, cwd="/", timeout_s=timeout_s, max_bytes=MAX_SOURCE_BYTES)
        if state != "ok":
            raise CollectError(state)
        if returncode != 0:
            raise CollectError("exit_nonzero")
        try:
            return rcs.strict_json_loads(stdout, require_object=False)
        except rcs.RoutingConfigError:
            raise CollectError("bad_output") from None

    def _occupancy(self, deadline: float) -> Dict[str, Any]:
        doc = self._run_json(
            [self.cfg["workro_bin"], "--state-dir", str(self.state_root), "occupancy", "show"],
            deadline - time.monotonic())
        hosts = doc.get("hosts") if type(doc) is dict else None
        if type(hosts) is not dict or doc.get("ok") is not True:
            raise CollectError("bad_output")
        return hosts

    def _bot_items(self, bot: str, environment: Optional[str], deadline: float) -> List[Dict[str, Any]]:
        if environment:
            deadline = min(deadline, time.monotonic() + REMOTE_BOT_TIMEOUT_S)
        rows: List[Dict[str, Any]] = []
        seen: set = set()
        cursor: Optional[str] = None
        for _ in range(MAX_ORCA_PAGES):
            argv = [self.cfg["orca_cmd"], "bot", "item", "list", "--bot", bot, "--json"]
            if environment:
                argv += ["--environment", environment]
            if cursor:
                argv += ["--cursor", cursor]
            doc = self._run_json(argv, deadline - time.monotonic())
            if type(doc) is dict:
                if "ok" in doc and doc["ok"] is not True:
                    raise CollectError("bad_output")
                box = doc["result"] if type(doc.get("result")) is dict else doc
                page = box.get("items")
                cursor = box.get("nextCursor") or box.get("next_cursor")
            else:
                page = doc
                cursor = None
            if type(page) is not list:
                raise CollectError("bad_output")
            rows.extend(row for row in page if type(row) is dict)
            if type(cursor) is not str or _CURSOR_RE.fullmatch(cursor) is None or cursor in seen:
                break
            seen.add(cursor)
        return rows

    def _read_config_object_with_error(self, filename: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Read one JSON object from config_dir without following symlinks, returning (doc, reason_or_None)."""
        path = self.config_dir / filename
        raw = _read_regular(path, MAX_SOURCE_BYTES)
        if raw is None:
            try:
                os.lstat(str(path))
            except (FileNotFoundError, NotADirectoryError):
                return None, "missing"
            except OSError:
                return None, "unreadable"
            return None, "unreadable"
        try:
            doc = rcs.strict_json_loads(raw, require_object=True)
        except (rcs.RoutingConfigError, ValueError, TypeError):
            return None, "malformed"
        if type(doc) is not dict:
            return None, "malformed"
        return doc, None

    def _read_config_object(self, filename: str) -> Optional[Dict[str, Any]]:
        """Read one optional JSON object from config_dir without following symlinks. Never raises."""
        doc, _ = self._read_config_object_with_error(filename)
        return doc

    def _reservation_inflight_seats(
        self, *, now: float, scanned_dirs: Optional[set] = None, deadline: Optional[float] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Collect open dispatches from ledgers registered in host-reservations.json under the collection budget."""
        if deadline is not None and time.monotonic() >= deadline:
            raise CollectError("timeout")
        doc, reason = self._read_config_object_with_error(_HOST_RESERVATIONS_FILE)
        if reason == "missing":
            return {}
        if reason is not None or doc is None:
            raise CollectError("reservations_unreadable")
        candidates: List[str] = []
        raw_dirs = doc.get("state_dirs")
        if type(raw_dirs) is list:
            candidates.extend(sd for sd in raw_dirs if type(sd) is str)
        raw_entries = doc.get("entries")
        if type(raw_entries) is dict:
            for entry in raw_entries.values():
                if type(entry) is dict and type(entry.get("state_dir")) is str:
                    candidates.append(entry["state_dir"])
        _ensure_ledger_seat_cache_limit(len(candidates))
        seen_dirs = set(scanned_dirs) if scanned_dirs is not None else set()
        by_plane: Dict[str, List[Dict[str, Any]]] = {}
        for sd in candidates:
            if deadline is not None and time.monotonic() >= deadline:
                raise CollectError("timeout")
            if not sd or not os.path.isabs(sd):
                continue
            try:
                resolved = os.path.realpath(sd)
            except OSError:
                continue
            if resolved in seen_dirs:
                continue
            seen_dirs.add(resolved)
            for plane, rows in _read_ledger_inflight_seats(Path(sd) / "ledger.jsonl", now=now).items():
                by_plane.setdefault(plane, []).extend(
                    {**row, "_state_dir": resolved} for row in rows if isinstance(row, Mapping)
                )
            if deadline is not None and time.monotonic() >= deadline:
                raise CollectError("timeout")
        return by_plane

    def _collect_runs(
        self, now: float, deadline: float,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], int, Dict[str, List[Dict[str, Any]]], set]:
        """Run cards and open ledger dispatches from journal.json and the ledger tail. goal.md is never opened."""
        runs_dir = self.state_root / "entry"
        try:
            names = [name for name in os.listdir(str(runs_dir)) if _RUN_ID_RE.fullmatch(name)]
        except FileNotFoundError:
            return [], [], 0, {}, set()
        except OSError:
            raise CollectError("runs_unreadable") from None
        stamped = []
        for name in names:
            if time.monotonic() >= deadline:
                raise CollectError("timeout")
            try:
                st = os.lstat(str(runs_dir / name / "journal.json"))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                stamped.append((st.st_mtime, name, _stat_sig(st)))
        active, recent = [], []
        total_24h = 0
        inflight_by_plane: Dict[str, List[Dict[str, Any]]] = {}
        scanned_dirs: set = set()
        for mtime, name, sig in sorted(stamped, reverse=True):
            if time.monotonic() >= deadline:
                raise CollectError("timeout")
            journal_path = runs_dir / name / "journal.json"
            raw_jpath = str(journal_path)
            journal: Optional[Dict[str, Any]] = None
            with self._journal_cache_lock:
                cached_j = self._journal_cache.get(raw_jpath)
                if cached_j is not None and cached_j[0] == sig:
                    self._journal_cache.move_to_end(raw_jpath)
                    journal = cached_j[1]
            if journal is None:
                raw = _read_regular(journal_path, MAX_JOURNAL_BYTES)
                try:
                    parsed = json.loads(raw) if raw is not None else None
                except ValueError:
                    parsed = None
                if type(parsed) is not dict:
                    continue
                journal = parsed
                if journal.get("status") not in ("running", "waiting"):
                    try:
                        st_after = os.lstat(raw_jpath)
                    except OSError:
                        st_after = None
                    if st_after is not None and stat.S_ISREG(st_after.st_mode) and _stat_sig(st_after) == sig:
                        compact = {k: journal.get(k) for k in ("repo", "risk", "phase", "status", "reason", "wave")}
                        with self._journal_cache_lock:
                            self._journal_cache[raw_jpath] = (sig, compact)
                            self._journal_cache.move_to_end(raw_jpath)
                            while len(self._journal_cache) > _MAX_JOURNAL_CACHE:
                                self._journal_cache.popitem(last=False)
            in_day = now - mtime < DAY_S
            if in_day:
                total_24h += 1
            is_active = journal.get("status") in ("running", "waiting")
            if is_active:
                cards = active
            elif in_day and len(recent) < MAX_RECENT_RUNS:
                cards = recent
            else:
                continue
            engine_dir = runs_dir / name / "engine"
            ledger_path = engine_dir / "ledger.jsonl"
            facts = _ledger_facts(
                ledger_path,
                now=now,
                collect_inflight=is_active,
                raise_on_unreadable=is_active,
            )
            if is_active:
                try:
                    scanned_dirs.add(os.path.realpath(str(engine_dir)))
                except OSError:
                    pass
                for plane, rows in facts.get("inflight_by_plane", {}).items():
                    inflight_by_plane.setdefault(plane, []).extend(rows)
            repo = journal.get("repo") if type(journal.get("repo")) is str else ""
            repo = repo if _OWNER_REPO_RE.fullmatch(repo) and sanitize_text(repo) == repo else ""
            number = facts["pr_number"]
            wave = journal.get("wave")
            cards.append({
                "run_id": sanitize_text(name, 128),
                "repo": repo,
                "risk": sanitize_text(journal.get("risk"), 16),
                "phase": sanitize_text(journal.get("phase"), 32),
                "status": sanitize_text(journal.get("status"), 32),
                "reason": sanitize_text(journal.get("reason"), 160),
                "wave": wave if type(wave) is int else None,
                "started_at": _iso(facts["started_at"]),
                "updated_at": _iso(mtime),
                "age_s": _age(now, mtime),
                "nodes": len(facts["nodes"]),
                "rework_rounds": facts["rework_rounds"],
                "placements": facts["placements"],
                "agents": facts["agents"],
                "models": facts["models"],
                "pr_number": number,
                "pr_url": safe_pr_url(f"https://github.com/{repo}/pull/{number}") if repo and number else None,
                "last_event": facts["last_event"],
                "last_event_at": _iso(facts["last_event_at"]),
            })
        return active, recent, total_24h, inflight_by_plane, scanned_dirs

    # -- assembly ---------------------------------------------------------

    def _item_card(self, raw: Mapping[str, Any], bot: str, now: float) -> Optional[Dict[str, Any]]:
        """One item card. The description field is never read."""
        status = raw.get("status", raw.get("state"))
        status = status.strip().lower().replace("-", "_").replace(" ", "_") if type(status) is str else ""
        if raw.get("needsYou") is True or raw.get("needs_you") is True or status in _NEEDS_YOU:
            bucket = "needs_you"
        elif status in _IN_PROGRESS:
            bucket = "in_progress"
        elif status in _WAITING:
            bucket = "waiting"
        elif status in _PLANNED:
            bucket = "planned"
        else:
            return None
        updated = _epoch(raw.get("updatedAt", raw.get("updated_at"))) or _epoch(
            raw.get("createdAt", raw.get("created_at")))
        ident = raw.get("number")
        if type(ident) is not int:
            ident = raw.get("id")
        return {
            "id": sanitize_text(ident if type(ident) is str else str(ident) if type(ident) is int else "", 64),
            "bot": bot,
            "repo": self.cfg["bot_repo_map"].get(bot, ""),
            "title": sanitize_text(raw.get("title"), 160),
            "status": sanitize_text(status, 32),
            "bucket": bucket,
            "updated_at": _iso(updated),
            "age_s": _age(now, updated),
            "pr_url": _item_pr_url(raw),
        }

    def _planes(
        self,
        hosts: Optional[Mapping[str, Any]],
        *,
        cloud_seats: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None,
        reservation_seats: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None,
        scanned_dirs: Optional[Iterable[str]] = None,
        now: Optional[float] = None,
        errors: Optional[List[Dict[str, str]]] = None,
    ) -> List[Dict[str, Any]]:
        labels = self.cfg["plane_labels"]
        eff_now = self._clock() if now is None else now
        try:
            now_dt: Optional[datetime] = datetime.fromtimestamp(eff_now, tz=timezone.utc)
        except (OverflowError, OSError, TypeError, ValueError):
            now_dt = None
        lanes_doc = self._read_config_object("lanes.json")
        limits_doc, limits_error = self._read_config_object_with_error("limits.json")
        lanes_rows = lanes_doc.get("lanes") if type(lanes_doc) is dict and type(lanes_doc.get("lanes")) is list else None

        if limits_doc is not None and limits_error is None:
            (
                limits_ok,
                plane_caps,
                placement_caps,
                lane_caps,
                total_cap,
                limit_host_planes,
                config_host_mapped,
            ) = _parse_limits_caps(limits_doc)
            if not limits_ok:
                limits_error = "invalid"
        else:
            limits_ok = False
            plane_caps = {}
            placement_caps = {}
            lane_caps = {}
            total_cap = None
            limit_host_planes = frozenset()
            config_host_mapped = frozenset()

        if not limits_ok and errors is not None:
            errors.append({"source": "limits", "reason": limits_error or "unreadable"})

        merged_cloud_seats: Dict[str, List[Dict[str, Any]]] = {}
        merged_cloud_seat_lanes: Dict[str, List[Optional[str]]] = {}
        lane_inflight: Dict[str, int] = {}
        scanned_set = set(scanned_dirs or ())

        def _add_cloud_seats(
            source: Optional[Mapping[str, Sequence[Mapping[str, Any]]]],
            *,
            dedup_scanned: bool = False,
        ) -> None:
            if not isinstance(source, Mapping):
                return
            for pl, rows in source.items():
                if pl not in _CANONICAL_PLANES or not isinstance(rows, Sequence):
                    continue
                for seat in rows:
                    if not isinstance(seat, Mapping):
                        continue
                    if dedup_scanned:
                        state_dir = seat.get("_state_dir")
                        if type(state_dir) is str and state_dir in scanned_set:
                            continue
                    age = seat.get("age_s")
                    merged_cloud_seats.setdefault(pl, []).append({
                        "node": sanitize_text(seat.get("node"), 96),
                        "placement": pl,
                        "kind": sanitize_text(seat.get("kind"), 16) or "heavy",
                        "age_s": age if type(age) is int else None,
                    })
                    raw_lane = seat.get("lane")
                    lane_name = raw_lane.strip() if type(raw_lane) is str and raw_lane.strip() else None
                    merged_cloud_seat_lanes.setdefault(pl, []).append(lane_name)
                    if lane_name:
                        lane_inflight[lane_name] = lane_inflight.get(lane_name, 0) + 1

        _add_cloud_seats(cloud_seats)
        if hosts is not None:
            _add_cloud_seats(reservation_seats, dedup_scanned=True)

        host_rows_by_plane: Dict[str, List[Mapping[str, Any]]] = {}
        host_seats_by_plane: Dict[str, List[Dict[str, Any]]] = {}
        bucket_inflight: Dict[str, int] = {}
        if hosts is not None:
            for plane in ops_config.CANONICAL_PLANE_IDS:
                mine = [host for host in hosts.values()
                        if type(host) is dict and type(host.get("placements")) is list and plane in host["placements"]]
                host_rows_by_plane[plane] = mine
                if mine:
                    seats = []
                    for host in mine:
                        for seat in host.get("engine_seats") or []:
                            if type(seat) is dict and seat.get("placement") == plane:
                                age = seat.get("age_s")
                                seats.append({
                                    "node": sanitize_text(seat.get("node"), 96), "placement": plane,
                                    "kind": sanitize_text(seat.get("kind"), 16),
                                    "age_s": age if type(age) is int else None,
                                })
                    host_seats_by_plane[plane] = seats
                    count = len(seats)
                else:
                    count = len(merged_cloud_seats.get(plane, ()))
                bucket = route._plane_of(plane)
                if bucket and count > 0:
                    bucket_inflight[bucket] = bucket_inflight.get(bucket, 0) + count

        eff_host_mapped = set(config_host_mapped)
        if hosts is not None:
            for pl, rows in host_rows_by_plane.items():
                if rows:
                    eff_host_mapped.add(pl)
        eff_host_mapped_frozen = frozenset(eff_host_mapped)

        capped_total = 0
        if hosts is not None and limits_ok:
            for pl in ops_config.CANONICAL_PLANE_IDS:
                if host_rows_by_plane.get(pl):
                    capped_total += len(host_seats_by_plane.get(pl, ()))
                else:
                    for seat_lane in merged_cloud_seat_lanes.get(pl, ()):
                        if not route._is_uncapped_pure_vendor_cloud(
                            pl,
                            plane_caps,
                            host_mapped_placements=eff_host_mapped_frozen,
                            placement_caps=placement_caps,
                            lane=seat_lane,
                            lane_caps=lane_caps,
                        ):
                            capped_total += 1

        planes = []
        for plane in ops_config.CANONICAL_PLANE_IDS:
            live_lane_rows = (
                [
                    lane for lane in lanes_rows
                    if type(lane) is dict and lane.get("placement") == plane
                    and lane.get("status") == "live" and not route._lane_paused(lane, now_dt)
                ]
                if lanes_rows is not None
                else []
            )
            live_lanes = len(live_lane_rows)

            if hosts is None:
                planes.append({
                    "id": plane, "label": labels.get(plane) or DEFAULT_PLANE_LABELS[plane], "placements": [plane],
                    "inflight": 0, "cap": 0, "heavy_inflight": 0, "heavy_cap": 0,
                    "full": False, "heavy_full": False, "status": "unknown", "seats": [],
                    "mode": "host" if plane in limit_host_planes else "cloud",
                    "live_lanes": live_lanes, "uncapped": False,
                })
                continue

            mine = host_rows_by_plane.get(plane, [])
            if mine:
                seats = host_seats_by_plane.get(plane, [])

                def total(key: str) -> int:
                    return sum(host[key] for host in mine if type(host.get(key)) is int)

                full = any(host.get("full") is True for host in mine)
                heavy_full = any(host.get("heavy_full") is True for host in mine)
                if seats:
                    status = "full" if full else "busy"
                elif lanes_rows is not None and live_lanes == 0:
                    status = "disabled"
                else:
                    status = "full" if full else "idle"
                placements = [p for p in ops_config.CANONICAL_PLANE_IDS
                              if any(p in host["placements"] for host in mine)] or [plane]
                planes.append({
                    "id": plane, "label": labels.get(plane) or DEFAULT_PLANE_LABELS[plane], "placements": placements,
                    "inflight": len(seats), "cap": total("max_total"),
                    "heavy_inflight": sum(1 for seat in seats if seat["kind"] == "heavy"), "heavy_cap": total("max_heavy"),
                    "full": full, "heavy_full": heavy_full, "status": status, "seats": seats,
                    "mode": "host", "live_lanes": live_lanes, "uncapped": False,
                })
                continue

            seats = list(merged_cloud_seats.get(plane, ()))
            inflight = len(seats)
            heavy_inflight = sum(1 for seat in seats if seat["kind"] == "heavy")
            if lanes_rows is None:
                cap: Optional[int] = 0
                uncapped = False
                full = False
                status = "unmapped"
            elif live_lanes == 0:
                cap = 0
                uncapped = False
                full = False
                status = "busy" if inflight > 0 else "disabled"
            elif not limits_ok:
                cap = None
                uncapped = False
                full = False
                status = "unknown"
            else:
                placement_cap = placement_caps.get(plane)
                live_lane_ids = [lane["id"] for lane in live_lane_rows if type(lane.get("id")) is str and lane["id"]]
                all_live_lanes_capped = len(live_lane_ids) == live_lanes and all(lid in lane_caps for lid in live_lane_ids)
                if all_live_lanes_capped:
                    lane_cap_sum: Optional[int] = sum(lane_caps[lid] for lid in live_lane_ids)
                else:
                    lane_cap_sum = None
                bucket = route._plane_of(plane)
                bucket_cap = plane_caps.get(bucket) if bucket else None
                if bucket_cap is not None and bucket in placement_caps:
                    bucket_cap = min(bucket_cap, placement_caps[bucket])
                live_lane_targets: List[Optional[str]] = list(live_lane_ids)
                if len(live_lane_targets) < live_lanes:
                    live_lane_targets.append(None)
                plane_exempt_from_total = any(
                    (lid is None or lane_caps.get(lid) != 0)
                    and route._is_uncapped_pure_vendor_cloud(
                        plane,
                        plane_caps,
                        host_mapped_placements=eff_host_mapped_frozen,
                        placement_caps=placement_caps,
                        lane=lid,
                        lane_caps=lane_caps,
                    )
                    for lid in live_lane_targets
                )
                eff_total_cap = None if plane_exempt_from_total else total_cap
                bound_caps = [c for c in (placement_cap, lane_cap_sum, bucket_cap, eff_total_cap) if c is not None]
                if bound_caps:
                    cap = min(bound_caps)
                    uncapped = False
                else:
                    cap = None
                    uncapped = True
                placement_full = placement_cap is not None and inflight >= placement_cap
                bucket_full = bucket_cap is not None and bucket_inflight.get(bucket, 0) >= bucket_cap
                all_live_lanes_full = all_live_lanes_capped and all(
                    lane_inflight.get(lid, 0) >= lane_caps[lid] for lid in live_lane_ids
                )
                total_full = eff_total_cap is not None and capped_total >= eff_total_cap
                full = placement_full or bucket_full or all_live_lanes_full or total_full
                status = "full" if full else ("busy" if inflight > 0 else "idle")
            planes.append({
                "id": plane, "label": labels.get(plane) or DEFAULT_PLANE_LABELS[plane], "placements": [plane],
                "inflight": inflight, "cap": cap,
                "heavy_inflight": heavy_inflight, "heavy_cap": 0,
                "full": full, "heavy_full": False, "status": status, "seats": seats,
                "mode": "cloud", "live_lanes": live_lanes, "uncapped": uncapped,
            })
        return planes

    def collect(self) -> Dict[str, Any]:
        """Collect every source in its own slot under one overall budget. Never raises."""
        self.collections += 1
        now = self._clock()
        deadline = time.monotonic() + float(self.cfg["collection_budget_s"])
        bots = [(bot, None) for bot in self.cfg["local_bots"]]
        bots += [(row["bot"], row["environment"]) for row in self.cfg["remote_bots"]]
        pool = self._executor()
        workro_job = pool.submit(self._collect_runs, now, deadline)
        jobs = {
            "occupancy": pool.submit(self._occupancy, deadline),
        }
        for bot, environment in bots:
            jobs["orca_items:" + bot] = pool.submit(self._bot_items, bot, environment, deadline)

        results: Dict[str, Any] = {}
        errors: List[Dict[str, str]] = []

        def _finish(name: str, job: Any) -> None:
            try:
                results[name] = job.result(timeout=max(0.0, deadline - time.monotonic()))
            except FutureTimeout:
                errors.append({"source": name, "reason": "timeout"})
            except CollectError as exc:
                errors.append({"source": name, "reason": exc.reason})
            except Exception:
                errors.append({"source": name, "reason": "failed"})

        _finish("workro", workro_job)
        active, recent, total_24h, entry_seats, scanned_dirs = results.get("workro", ([], [], 0, {}, set()))
        jobs["host_reservations"] = pool.submit(
            self._reservation_inflight_seats, now=now, scanned_dirs=scanned_dirs, deadline=deadline
        )
        for name, job in jobs.items():
            _finish(name, job)

        planes = self._planes(
            results.get("occupancy"),
            cloud_seats=entry_seats,
            reservation_seats=results.get("host_reservations"),
            scanned_dirs=scanned_dirs,
            now=now,
            errors=errors,
        )

        needs_you: List[Dict[str, Any]] = []
        groups = []
        failed = []
        for bot, environment in bots:
            rows = results.get("orca_items:" + bot)
            if rows is None:
                failed.append(bot)
            cards = [card for card in (self._item_card(row, bot, now) for row in rows or []) if card]
            needs_you += [card for card in cards if card["bucket"] == "needs_you"]
            groups.append({
                "bot": bot, "repo": self.cfg["bot_repo_map"].get(bot, ""), "remote": environment is not None,
                "ok": rows is not None,
                **{bucket: [card for card in cards if card["bucket"] == bucket]
                   for bucket in ("in_progress", "waiting", "planned")},
            })
        needs_you.sort(key=lambda card: -(card["age_s"] or 0))

        anomalies: List[Dict[str, Any]] = []

        def flag(kind: str, subject: str, detail: str, age: Optional[int] = None, severity: str = "warn") -> None:
            anomalies.append({"kind": kind, "severity": severity, "subject": subject, "detail": detail, "age_s": age})

        for plane in planes:
            oldest = max((seat["age_s"] or 0 for seat in plane["seats"]), default=0)
            if plane["full"] and oldest >= SEAT_STARVATION_S:
                flag("seat_full_starvation", plane["id"], "every seat is taken and the oldest has not moved", oldest)
        for run in active:
            age = run["age_s"] or 0
            if run["reason"] == "awaiting_files":
                if age >= FILES_LOCK_S:
                    flag("awaiting_files_lock", run["run_id"], "run is waiting for files held by another run", age)
            elif run["status"] == "waiting" and age >= STALE_WAITING_S:
                flag("stale_waiting", run["run_id"], "run has been waiting for over a day", age)
            if run["rework_rounds"] >= REWORK_CHURN_ROUNDS:
                flag("rework_churn", run["run_id"], f"{run['rework_rounds']} rejected rounds", age)
        for group in groups:
            for card in group["waiting"]:
                if (card["age_s"] or 0) >= STALE_WAITING_S:
                    flag("stale_waiting", card["id"], "item has been waiting for over a day", card["age_s"])
        for card in needs_you:
            if (card["age_s"] or 0) >= NEEDS_YOU_OVERDUE_S:
                flag("needs_you_overdue", card["id"], "item has needed a person for hours", card["age_s"], "error")
        for error in errors:
            flag("source_degraded", error["source"], error["reason"], None, "error")

        def count(bucket: str) -> int:
            return sum(len(group[bucket]) for group in groups)

        return {
            "schema_version": SCHEMA_VERSION,
            "generated_at": _iso(now),
            "cached": False,
            "cache_age_ms": 0,
            "read_only": True,
            "host": self.cfg["host_label"],
            "summary": {
                "needs_you_total": len(needs_you), "in_progress_items": count("in_progress"),
                "waiting_items": count("waiting"), "planned_items": count("planned"),
                "workro_active_runs": len(active),
                "workro_24h_runs": total_24h,
                "anomalies_count": len(anomalies),
            },
            "planes": planes,
            "anomalies": anomalies,
            "mainline": {"bots_queried": len(bots), "bots_failed": failed, "needs_you": needs_you, "groups": groups},
            "routing": {"active_runs": active, "recent_runs": recent},
            "sources": {
                "workro_ok": "workro" in results, "occupancy_ok": "occupancy" in results,
                "orca_items_ok": not failed, "errors": errors,
            },
        }


# ---------------------------------------------------------------------------
# Routing config API
# ---------------------------------------------------------------------------

def _bad(code: str, message: str) -> rcs.RoutingConfigError:
    return rcs.RoutingConfigError(400, code, message)


def _lane_view(lane: Mapping[str, Any]) -> Dict[str, Any]:
    status = lane.get("status")
    reason = None
    if status == "forbidden":
        reason = "lane_forbidden_locked"
    elif status == "entry_present_unprobed":
        reason = "lane_unprobed_locked"
    elif not rcs._lane_has_contract(lane):
        reason = "lane_contract_missing"
    return {**lane, "toggleable": reason is None, "toggle_block_reason": reason}


def _restore_redacted_value(incoming: Any, original: Any) -> Any:
    """Restore a field unchanged from the sanitized GET view without hiding real edits."""
    if type(incoming) is str and type(original) is str:
        sanitized = sanitize_text(original, 2000)
        if sanitized != original and incoming == sanitized:
            return original
        return incoming
    if type(incoming) is list and type(original) is list:
        sanitized = sanitize_json(original)
        if sanitized != original and incoming == sanitized:
            return copy.deepcopy(original)
        return incoming
    return incoming


def _restore_ratings(incoming: Sequence[Any], current: Any) -> List[Any]:
    if type(current) is not list:
        return list(incoming)
    exact: Dict[str, Mapping[str, Any]] = {}
    sanitized_ids: Dict[str, Optional[Mapping[str, Any]]] = {}
    for row in current:
        if type(row) is dict and type(row.get("id")) is str:
            exact[row["id"]] = row
            san_id = sanitize_text(row["id"], 2000)
            if san_id != row["id"]:
                sanitized_ids[san_id] = None if san_id in sanitized_ids else row
    out: List[Any] = []
    for item in incoming:
        if type(item) is not dict or type(item.get("id")) is not str:
            out.append(item)
            continue
        orig = exact.get(item["id"])
        if orig is None:
            orig = sanitized_ids.get(item["id"])
        if orig is None:
            out.append(item)
            continue
        restored = dict(item)
        for key, orig_val in orig.items():
            if key in restored:
                restored[key] = _restore_redacted_value(restored[key], orig_val)
        out.append(restored)
    return out


def _restore_disabled_models(incoming: Sequence[Any], current: Any) -> List[Any]:
    if type(current) is not list:
        return list(incoming)
    exact: Dict[str, Mapping[str, Any]] = {}
    lower: Dict[str, Optional[Mapping[str, Any]]] = {}
    sanitized_models: Dict[str, Optional[Mapping[str, Any]]] = {}
    for row in current:
        if type(row) is dict and type(row.get("model")) is str:
            model = row["model"]
            exact[model] = row
            low = model.lower()
            lower[low] = None if low in lower else row
            san_model = sanitize_text(model, 2000)
            if san_model != model:
                san_low = san_model.lower()
                sanitized_models[san_low] = None if san_low in sanitized_models else row
    out: List[Any] = []
    for item in incoming:
        if type(item) is not dict or type(item.get("model")) is not str:
            out.append(item)
            continue
        model = item["model"]
        orig = exact.get(model)
        if orig is None:
            orig = lower.get(model.lower())
        if orig is None:
            orig = sanitized_models.get(model.lower())
        if orig is None:
            out.append(item)
            continue
        restored = dict(item)
        for key in ("model", "source"):
            if key in restored and key in orig:
                restored[key] = _restore_redacted_value(restored[key], orig[key])
        out.append(restored)
    return out


class BoardApp:
    """Everything one server instance needs: config, collector, and the optional routing store."""

    def __init__(
        self, cfg: Mapping[str, Any], config_dir: Path, *, ui_file: Optional[Path] = None,
        enable_routing_write: bool = False, workro_src: Optional[str] = None, catalog_file: Optional[str] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cfg = cfg
        self.ui_file = Path(ui_file) if ui_file else _SCRIPT_DIR / "index.html"
        self.collector = Collector(cfg, config_dir, clock=clock)
        self.started = time.monotonic()
        self.quiet = False
        self.store: Optional[rcs.RoutingConfigStore] = None
        self.csrf_token = ""
        if enable_routing_write:
            self.store = rcs.RoutingConfigStore(
                config_dir, workro_bin=cfg["workro_bin"], workro_src=workro_src, catalog_file=catalog_file,
                on_change=lambda _target, _result: self.collector.invalidate_cache(),
            )
            self.csrf_token = secrets.token_hex(32)

    def health(self) -> Dict[str, Any]:
        return {
            "ok": True, "read_only": True, "schema_version": SCHEMA_VERSION,
            "routing_config_api": self.store is not None,
            "uptime_s": round(time.monotonic() - self.started, 3), "host": self.cfg["host_label"],
        }

    def routing_view(self) -> Dict[str, Any]:
        assert self.store is not None
        files = self.store.get_state()["files"]
        routing, lanes = files["routing"]["doc"], files["lanes"]["doc"]
        ratings = routing.get("ratings") if type(routing.get("ratings")) is list else []
        seen = [r.get("task_type") for r in ratings if type(r) is dict and type(r.get("task_type")) is str]
        task_types = list(rcs.REQUIRED_TASK_TYPES) + sorted(set(seen) - set(rcs.REQUIRED_TASK_TYPES))
        combined = hashlib.sha256((files["routing"]["sha256"] + files["lanes"]["sha256"]).encode()).hexdigest()
        view = sanitize_json({
            "task_types": task_types,
            "efforts": list(EFFORTS),
            "work_kinds_enum": sorted(schema.ALLOWED_WORK_KINDS),
            "groups": routing.get("groups", {}),
            "core_disabled_models": list(rcs.CORE_DISABLED_MODELS),
            "disabled_models": routing.get("disabled_models", []),
            "agent_placement_bans": routing.get("agent_placement_bans", []),
            "ratings": ratings,
            "lanes": [_lane_view(lane) for lane in lanes.get("lanes", []) if type(lane) is dict],
        })
        view.update({
            "ok": True, "schema_version": SCHEMA_VERSION, "csrf_token": self.csrf_token,
            "version_sha256": combined,
            "routing_sha256": files["routing"]["sha256"], "lanes_sha256": files["lanes"]["sha256"],
            "routing_revision": files["routing"]["revision"], "lanes_revision": files["lanes"]["revision"],
            "targets": {name: {key: entry[key] for key in ("revision", "sha256", "etag")}
                        for name, entry in files.items()},
            "backups": {name: entry["backups"] for name, entry in files.items()},
            "latest_backups": {name: (entry["backups"] or [None])[0] for name, entry in files.items()},
        })
        return view

    def catalog_view(self) -> Dict[str, Any]:
        assert self.store is not None
        path = self.store.catalog_file
        raw = _read_regular(Path(path), MAX_SOURCE_BYTES) if path else None
        if raw is None:
            raise rcs.RoutingConfigError(503, "catalog_unavailable", "the model catalog cannot be read")
        rows = rcs.strict_json_loads(raw, require_object=False)
        if type(rows) is not list:
            raise rcs.RoutingConfigError(503, "catalog_unavailable", "the model catalog is not a list")
        models = [sanitize_json({key: row[key] for key in CATALOG_FIELDS if key in row})
                  for row in rows if type(row) is dict]
        return {"ok": True, "schema_version": SCHEMA_VERSION, "models": models}

    def _preconditions(self, body: Mapping[str, Any], if_match: Optional[str]) -> Dict[str, Any]:
        return {"if_match": if_match, "expected_version_sha256": body.get("expected_version_sha256"),
                "expected_revision": body.get("expected_revision")}

    def save(self, body: Dict[str, Any], if_match: Optional[str]) -> Dict[str, Any]:
        assert self.store is not None
        if set(body) - SAVE_KEYS:
            raise _bad("unknown_key", "request has a key that is not allowed")
        target = body.get("target")
        if type(target) is not str or target not in rcs.TARGET_FILES:
            raise _bad("invalid_target", "target must be routing or lanes")
        wanted = self._preconditions(body, if_match)
        patch = [key for key in ("ratings", "disabled_models", "lane_status") if key in body]
        if "doc" in body:
            if type(body["doc"]) is not dict or patch:
                raise _bad("invalid_payload", "send either one complete doc object or a patch")
            return self.store.save(target, body["doc"], **wanted)
        if not patch or any(key not in PATCH_KEYS[target] for key in patch):
            raise _bad("invalid_payload", "the patch does not belong to this target")
        current = self.store.get_state()["files"][target]
        doc = copy.deepcopy(current["doc"])
        if target == "routing":
            for key in patch:
                if type(body[key]) is not list:
                    raise _bad("invalid_payload", "ratings and disabled_models must be lists")
                if key == "ratings":
                    doc[key] = _restore_ratings(body[key], current["doc"].get("ratings"))
                else:
                    doc[key] = _restore_disabled_models(body[key], current["doc"].get("disabled_models"))
        else:
            changes = body["lane_status"]
            lanes = {lane.get("id"): lane for lane in doc.get("lanes", []) if type(lane) is dict}
            if type(changes) is not dict or not changes or any(type(v) is not str for v in changes.values()):
                raise _bad("invalid_payload", "lane_status must map lane ids to a status")
            for lane_id, status in changes.items():
                if lane_id not in lanes:
                    raise _bad("unknown_lane", "lane_status names a lane that does not exist")
                lanes[lane_id]["status"] = status
        # The patch was merged into the bytes read above, so the save must apply to exactly those bytes.
        if wanted["expected_version_sha256"] is None and any(value is not None for value in wanted.values()):
            wanted["expected_version_sha256"] = current["sha256"]
        return self.store.save(target, doc, **wanted)

    def rollback(self, body: Dict[str, Any], if_match: Optional[str]) -> Dict[str, Any]:
        assert self.store is not None
        if set(body) - ROLLBACK_KEYS:
            raise _bad("unknown_key", "request has a key that is not allowed")
        target = body.get("target")
        if type(target) is not str or target not in rcs.TARGET_FILES:
            raise _bad("invalid_target", "target must be routing or lanes")
        name, stamp = body.get("backup_name"), body.get("backup_ts")
        if name is not None and stamp is not None:
            raise _bad("invalid_payload", "send backup_name or backup_ts, not both")
        if stamp is not None:
            if type(stamp) is not str:
                raise _bad("invalid_backup_name", "backup_ts must be text")
            name = rcs.TARGET_FILES[target] + rcs.BACKUP_MARK + stamp
        elif name is None:
            backups = self.store.list_backups(target)
            if not backups:
                raise rcs.RoutingConfigError(404, "backup_missing", "there is no backup to restore")
            name = backups[0]
        return self.store.rollback(target, name, **self._preconditions(body, if_match))


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "live-board"
    sys_version = ""
    timeout = HANDLER_TIMEOUT_S

    def end_headers(self) -> None:
        for name, value in SECURITY_HEADERS:
            self.send_header(name, value)
        super().end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        if not getattr(self.server.app, "quiet", False):
            sys.stderr.write("live-board: " + sanitize_text(format % args, 200) + "\n")

    def _send(self, status: int, body: bytes, content_type: str, headers: Sequence[Tuple[str, str]] = ()) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if getattr(self, "command", None) != "HEAD":
            try:
                self.wfile.write(body)
            except OSError:
                pass

    def _json(self, status: int, doc: Mapping[str, Any], headers: Sequence[Tuple[str, str]] = ()) -> None:
        body = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", headers)

    def _error(self, status: int, code: str, message: str, headers: Sequence[Tuple[str, str]] = ()) -> None:
        self.close_connection = True
        self._json(status, {"ok": False, "error": code, "code": code, "message": message}, headers)

    def send_error(self, code: int, message: Optional[str] = None, explain: Optional[str] = None) -> None:
        self._error(code, "http_error", "request rejected")

    def _cross_site_allowed(self, path: str, is_read: bool) -> bool:
        site = self.headers.get_all("Sec-Fetch-Site") or []
        if len(site) <= 1 and not any("cross-site" in value.lower() for value in site):
            return True
        return (is_read and path in ("/", "/index.html") and site == ["cross-site"]
                and self.headers.get_all("Sec-Fetch-Mode") == ["navigate"]
                and self.headers.get_all("Sec-Fetch-Dest") == ["document"])

    def _handle(self) -> None:
        app = self.server.app
        host = match_host(self.headers.get_all("Host") or [], app.cfg["allowed_hosts"],
                          app.cfg["allowed_host_suffixes"])
        if host is None:
            return self._error(403, "forbidden_host", "this Host is not allowed")
        if self.command == "POST" and self.path in (SAVE_PATH, ROLLBACK_PATH):
            return self._write(host)
        path, _, query = self.path.partition("?")
        is_read = self.command in ("GET", "HEAD")
        if not self._cross_site_allowed(path, is_read):
            return self._error(403, "cross_site_forbidden", "cross-site requests are refused")
        if not is_read:
            return self._error(405, "method_not_allowed", "only GET and HEAD are allowed", [("Allow", "GET, HEAD")])
        if path in ("/", "/index.html"):
            body = _read_regular(app.ui_file, MAX_UI_BYTES)
            if body is None:
                return self._error(404, "ui_missing", "the page file is not installed")
            return self._send(200, body, "text/html; charset=utf-8")
        if path == "/api/health":
            return self._json(200, app.health())
        if path == "/api/snapshot":
            refresh = parse_qs(query).get("refresh", [""])[-1].lower() in ("1", "true", "yes")
            return self._json(200, app.collector.snapshot(force=refresh))
        if app.store is not None and path in ("/api/routing-config", "/api/routing-config/catalog"):
            try:
                view = app.routing_view() if path == "/api/routing-config" else app.catalog_view()
            except rcs.RoutingConfigError as exc:
                return self._store_error(exc)
            return self._json(200, view)
        return self._error(404, "not_found", "no such resource")

    def _store_error(self, exc: rcs.RoutingConfigError) -> None:
        self.close_connection = True
        self._json(exc.http_status, sanitize_json({**exc.to_dict(), "error": exc.code}))

    def _write(self, host: str) -> None:
        app, headers = self.server.app, self.headers
        if app.store is None:
            return self._error(403, "routing_config_disabled", "the routing config API is not enabled")
        mode = headers.get_all("Sec-Fetch-Mode") or []
        if (headers.get_all("Sec-Fetch-Site") != ["same-origin"] or len(mode) > 1
                or (mode and mode[0] not in ("cors", "same-origin"))):
            return self._error(403, "cross_site_forbidden", "writes must come from this page")
        if not origin_matches(headers.get_all("Origin") or [], headers.get_all("Host")[0], host):
            return self._error(403, "origin_mismatch", "Origin does not match Host")
        if headers.get_all("Transfer-Encoding"):
            return self._error(411, "length_required", "Transfer-Encoding is refused")
        content_type = headers.get_all("Content-Type") or []
        if len(content_type) != 1 or _CONTENT_TYPE_RE.fullmatch(content_type[0].strip()) is None:
            return self._error(415, "unsupported_media_type", "Content-Type must be application/json")
        lengths = headers.get_all("Content-Length") or []
        if not lengths:
            return self._error(411, "length_required", "Content-Length is required")
        if len(lengths) != 1 or re.fullmatch(r"[0-9]{1,12}", lengths[0]) is None or int(lengths[0]) == 0:
            return self._error(400, "invalid_content_length", "Content-Length is not valid")
        if int(lengths[0]) > MAX_BODY_BYTES:
            return self._error(413, "payload_too_large", "request body is too large")
        token = headers.get_all(CSRF_HEADER) or []
        if len(token) != 1 or not hmac.compare_digest(token[0].encode("utf-8"), app.csrf_token.encode("utf-8")):
            return self._error(403, "csrf_invalid", "the CSRF token is missing or wrong")
        try:
            raw = self.rfile.read(int(lengths[0]))
        except (socket.timeout, TimeoutError, OSError):
            return self._error(408, "request_timeout", "request body timed out")
        if len(raw) != int(lengths[0]):
            return self._error(400, "incomplete_body", "request body is shorter than Content-Length")
        if_match = headers.get_all("If-Match") or []
        try:
            body = rcs.strict_json_loads(raw, require_object=True)
            if len(if_match) > 1:
                raise _bad("invalid_if_match", "send at most one If-Match header")
            action = app.save if self.path == SAVE_PATH else app.rollback
            result = action(body, if_match[0] if if_match else None)
        except rcs.RoutingConfigError as exc:
            return self._store_error(exc)
        self._json(200, result, [("ETag", result["etag"])])

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_TRACE = _handle


def make_server(app: BoardApp, host: str, port: int) -> ThreadingHTTPServer:
    bind = validate_loopback_bind(host)
    family = socket.AF_INET6 if bind == "::1" else socket.AF_INET
    cls = type("LiveBoardServer", (ThreadingHTTPServer,), {"address_family": family, "daemon_threads": True})
    server = cls((bind, port), Handler)
    server.app = app
    return server


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Loopback-only read-only Workro live board.")
    parser.add_argument("--host", "--bind", dest="host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--allowed-hosts", help="comma-separated exact Host names, replacing the configured list")
    parser.add_argument("--workro-config", help="config directory holding live-board.json")
    parser.add_argument("--workro-bin")
    parser.add_argument("--orca-cmd")
    parser.add_argument("--ui-file")
    parser.add_argument("--cache-ttl", type=float)
    parser.add_argument("--collection-budget", type=float)
    parser.add_argument("--catalog-file")
    parser.add_argument("--workro-src")
    parser.add_argument("--once-json", action="store_true", help="print one snapshot and exit")
    parser.add_argument("--enable-routing-write", action="store_true", default=False)
    return parser


def _apply_overrides(cfg: Dict[str, Any], args: argparse.Namespace) -> None:
    """CLI overrides pass the same checks as the file. Raises ValueError naming only the option."""
    if args.host is not None:
        cfg["bind_host"] = validate_loopback_bind(args.host)
    if args.port is not None:
        if not 1 <= args.port <= 65535:
            raise ValueError("--port out of range")
        cfg["port"] = args.port
    if args.allowed_hosts is not None:
        hosts = [item for item in args.allowed_hosts.split(",") if item]
        if any(len(host) > 253 or host not in LOOPBACK_HOSTS and not all(
                _LABEL_RE.fullmatch(label) for label in host.split(".")) for host in hosts):
            raise ValueError("--allowed-hosts has an invalid host")
        cfg["allowed_hosts"] = hosts
    for option, key in (("workro_bin", "workro_bin"), ("orca_cmd", "orca_cmd")):
        value = getattr(args, option)
        if value is not None:
            try:
                ops_config.verify_local_executable(value, filename="cli", field=key)
            except ops_config.OpsConfigError as exc:
                raise ValueError(f"--{key.replace('_', '-')} {exc.reason}") from None
            cfg[key] = value
    for option, key, high in (("cache_ttl", "cache_ttl_s", 60.0), ("collection_budget", "collection_budget_s", 30.0)):
        value = getattr(args, option)
        if value is not None:
            if not (math.isfinite(value) and 0.5 <= value <= high):
                raise ValueError(f"--{option.replace('_', '-')} out of range")
            cfg[key] = value


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        cfg = ops_config.load_live_board_config(config_dir=args.workro_config)
        _apply_overrides(cfg, args)
        validate_loopback_bind(cfg["bind_host"])
    except ops_config.OpsConfigError as exc:
        print(f"live-board: config rejected: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"live-board: option rejected: {exc}", file=sys.stderr)
        return 2
    except Exception:
        print("live-board: config could not be loaded", file=sys.stderr)
        return 2
    config_dir = policy.resolve_config_dir(config_dir=args.workro_config).expanduser().absolute()
    app = BoardApp(cfg, config_dir, ui_file=args.ui_file, enable_routing_write=args.enable_routing_write,
                   workro_src=args.workro_src, catalog_file=args.catalog_file)
    if args.once_json:
        try:
            json.dump(app.collector.snapshot(), sys.stdout, ensure_ascii=False)
            sys.stdout.write("\n")
        finally:
            app.collector.close()
        return 0
    try:
        server = make_server(app, cfg["bind_host"], cfg["port"])
    except OSError:
        app.collector.close()
        print("live-board: cannot bind the configured loopback port", file=sys.stderr)
        return 1

    def stop(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    print(f"live-board: listening on port {server.server_address[1]}", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.collector.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
