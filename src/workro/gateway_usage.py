"""Gateway-wide usage export reader for codex seats (Python 3.9+ stdlib only).

Reads `<gateway_cmd> usage --csv --last <duration>` through the same local
config (`config.json`, `keyallow-map.json`) and injectable runner style as
`workro.keyallow`, with a bounded timeout and bounded output size.

Parses the CSV strictly by header name and keeps aggregate counts only (keyed
by provider class `own` or `fallback`, served model, and status), never rows.
Recorded counts are gateway-wide for the requested model during the seat's
window (submit time to receipt time) and are NOT proof for a single seat.
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from decimal import Decimal
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import selectors
import subprocess
import threading
import time
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Set, Tuple, Union

from . import keyallow, ledger as _ledger
from .policy import ConfigFileError, read_config_object, resolve_config_dir

DEFAULT_TIMEOUT_S: float = keyallow.DEFAULT_GATEWAY_TIMEOUT_S
DEFAULT_MAX_OUTPUT_BYTES: int = 4 * 1024 * 1024
REQUIRED_CSV_COLUMNS: Tuple[str, ...] = (
    "time",
    "requested_model",
    "provider",
    "served_model",
    "status",
)
GATEWAY_WIDE_SCOPE: str = "gateway_wide_model_window_not_seat_proof"
DERIVED_LINE_PREFIX: str = "served by fallback as "
USAGE_UNAVAILABLE_STATUS: str = "usage_unavailable"

_MIN_EPOCH_S: float = 946684800.0  # 2000-01-01T00:00:00Z
_DURATION_RE = re.compile(r"^[1-9][0-9]*[smhd]$")
_NUMERIC_TS_RE = re.compile(r"^\d+(?:\.\d+)?$", re.ASCII)
_ISO_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?"
    r"(Z|[+-](?:[01]\d|2[0-3]):?[0-5]\d)?$",
    re.ASCII,
)
_MAX_SERVED_MODELS = 256
_MAX_STATUSES_PER_MODEL = 64
_IN_FLIGHT_GUARD = threading.Lock()
_IN_FLIGHT_SEATS: Set[Tuple[str, str, Optional[int], Optional[int]]] = set()

RunnerFn = Callable[
    [Sequence[str], Optional[float], Optional[Mapping[str, str]]],
    Tuple[int, str],
]


class _OutputTooLargeError(RuntimeError):
    pass


def _is_strict_pos_int(val: Any) -> bool:
    return type(val) is int and val >= 1


def _is_safe_field_token(value: Any) -> bool:
    if (
        type(value) is not str
        or not value
        or len(value) > 256
        or value != value.strip()
        or any(ch.isspace() for ch in value)
        or _ledger.has_disallowed_control_or_format_char(value)
    ):
        return False
    return not any(pat.search(value) for _, pat in _ledger._SENSITIVE_PATTERNS)


def parse_timestamp(value: Any) -> Optional[Decimal]:
    """Keep fractional seconds exact until the inclusive window comparison is done."""
    if not isinstance(value, bool) and isinstance(value, (int, float)):
        try:
            val = float(value)
        except (ValueError, OverflowError):
            return None
        return Decimal(str(val)) if math.isfinite(val) and val >= 0.0 else None
    if type(value) is not str:
        return None
    text = value.strip()
    if not text:
        return None
    match = _ISO_TS_RE.fullmatch(text)
    if match is not None:
        date_part, time_part, frac_part, tz_part = match.groups()
        tz = tz_part or "Z"
        tz = "+00:00" if tz == "Z" else (tz if ":" in tz else f"{tz[:3]}:{tz[3:]}")
        try:
            dt = datetime.fromisoformat(f"{date_part}T{time_part}{tz}").astimezone(timezone.utc)
            if dt.year < 2000:
                return None
            # datetime only retains microseconds. Apply the export's fraction to whole UTC seconds.
            return Decimal(f"{int(dt.timestamp())}.{frac_part or '0'}")
        except (ValueError, OverflowError, OSError):
            return None
    if _NUMERIC_TS_RE.fullmatch(text):
        seconds = Decimal(text)
        return seconds if math.isfinite(seconds) and seconds >= _MIN_EPOCH_S else None
    return None


def _matches_requested_model(
    row_requested: str,
    requested_model: str,
    launch_model: Optional[str] = None,
) -> bool:
    target = launch_model if launch_model else requested_model
    return row_requested == target


def _default_run_cmd(
    argv: Sequence[str],
    timeout: Optional[float] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[int, str]:
    """Run gateway CLI with bounded wall-clock timeout and bounded stdout size."""
    eff_timeout = DEFAULT_TIMEOUT_S if timeout is None else float(timeout)
    proc = subprocess.Popen(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=None if env is None else dict(env),
        shell=False,
    )
    assert proc.stdout is not None
    deadline = time.monotonic() + eff_timeout
    buf = bytearray()
    sel = selectors.DefaultSelector()

    def _terminate() -> None:
        proc.kill()
        proc.wait()

    try:
        sel.register(proc.stdout, selectors.EVENT_READ)
        fd = proc.stdout.fileno()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not sel.select(remaining):
                _terminate()
                raise subprocess.TimeoutExpired(list(argv), eff_timeout)
            chunk = os.read(fd, min(8192, DEFAULT_MAX_OUTPUT_BYTES - len(buf) + 1))
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > DEFAULT_MAX_OUTPUT_BYTES:
                _terminate()
                raise _OutputTooLargeError("output_too_large")
        try:
            rc = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            _terminate()
            raise
    except BaseException:
        if proc.poll() is None:
            _terminate()
        raise
    finally:
        sel.close()
        proc.stdout.close()
    return rc, buf.decode("utf-8", errors="strict")


def fetch_gateway_usage_csv(
    gateway_cmd: str,
    last_duration: str,
    *,
    runner: Optional[RunnerFn] = None,
    timeout: Optional[float] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Invoke `<gateway_cmd> usage --csv --last <duration>` once with bounded timeout."""
    eff_timeout = DEFAULT_TIMEOUT_S if timeout is None else timeout
    if not keyallow._is_strict_command(gateway_cmd):
        return None, "invalid_gateway_cmd"
    if not keyallow._is_valid_timeout(eff_timeout):
        return None, "invalid_timeout"
    if type(last_duration) is not str or _DURATION_RE.fullmatch(last_duration) is None:
        return None, "invalid_duration"
    argv = [gateway_cmd, "usage", "--csv", "--last", last_duration]
    exec_fn = runner if runner is not None else _default_run_cmd
    try:
        result = exec_fn(argv, eff_timeout, env)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except _OutputTooLargeError:
        return None, "output_too_large"
    except UnicodeDecodeError:
        return None, "invalid_utf8"
    except Exception:
        return None, "exec_error"
    if (
        not isinstance(result, tuple)
        or len(result) != 2
        or type(result[0]) is not int
        or type(result[1]) is not str
    ):
        return None, "runner_error"
    rc, stdout = result
    if rc != 0:
        return None, f"exit_{rc}"
    if len(stdout.encode("utf-8", errors="replace")) > DEFAULT_MAX_OUTPUT_BYTES:
        return None, "output_too_large"
    return stdout, None


def _has_bare_quote(text: str) -> bool:
    """csv.reader(strict=True) still treats a quote inside an unquoted field as data."""
    in_quotes = False
    for match in re.finditer('"', text):
        pos = match.start()
        # Doubled quotes within a quoted field toggle twice, leaving the field open.
        if not in_quotes and pos and text[pos - 1] not in ',\r\n"':
            return True
        in_quotes = not in_quotes
    return in_quotes


def parse_usage_csv(
    csv_text: str,
    *,
    requested_model: str,
    own_provider: str,
    window_start: Union[float, Decimal],
    window_end: Union[float, Decimal],
    launch_model: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Dict[str, Dict[str, int]]]], Optional[str], Optional[str]]:
    """Parse gateway usage CSV strictly by header name and keep counts only (never rows).

    Returns `(counts, derived_line, error_reason)`.
    Any malformed CSV yields `(None, None, reason)` and never returns partial counts.
    """
    if type(csv_text) is not str or not csv_text or "\x00" in csv_text or _has_bare_quote(csv_text):
        return None, None, "malformed_csv"
    try:
        reader = csv.reader(io.StringIO(csv_text, newline=""), strict=True)
        header = next(reader, None)
    except csv.Error:
        return None, None, "malformed_csv"
    if not header or len(set(header)) != len(header):
        return None, None, "malformed_csv"
    col_idx = {name: idx for idx, name in enumerate(header)}
    if any(col not in col_idx for col in REQUIRED_CSV_COLUMNS):
        return None, None, "missing_required_column"

    i_time = col_idx["time"]
    i_req = col_idx["requested_model"]
    i_prov = col_idx["provider"]
    i_served = col_idx["served_model"]
    i_status = col_idx["status"]
    expected_len = len(header)

    counts: Dict[str, Dict[str, Dict[str, int]]] = {}
    fallback_200: Dict[str, int] = {}
    start, end = Decimal(str(window_start)), Decimal(str(window_end))

    try:
        for row in reader:
            if len(row) != expected_len:
                return None, None, "malformed_csv"
            row_ts = parse_timestamp(row[i_time])
            if row_ts is None:
                return None, None, "malformed_csv"
            req_val = row[i_req]
            prov_val = row[i_prov]
            served_val = row[i_served]
            status_val = row[i_status]
            if (
                not _is_safe_field_token(req_val)
                or not _is_safe_field_token(prov_val)
                or not _is_safe_field_token(status_val)
            ):
                return None, None, "malformed_csv"
            if served_val == "" and status_val != "200":
                served_val = "unknown"
            elif not _is_safe_field_token(served_val):
                return None, None, "malformed_csv"
            if row_ts < start or row_ts > end:
                continue
            if not _matches_requested_model(req_val, requested_model, launch_model):
                continue
            provider_class = "own" if prov_val == own_provider else "fallback"
            by_model = counts.setdefault(provider_class, {})
            if served_val not in by_model and len(by_model) >= _MAX_SERVED_MODELS:
                return None, None, "malformed_csv"
            by_status = by_model.setdefault(served_val, {})
            if status_val not in by_status and len(by_status) >= _MAX_STATUSES_PER_MODEL:
                return None, None, "malformed_csv"
            by_status[status_val] = by_status.get(status_val, 0) + 1
            if provider_class == "fallback" and status_val == "200":
                fallback_200[served_val] = fallback_200.get(served_val, 0) + 1
    except csv.Error:
        return None, None, "malformed_csv"

    ordered: Dict[str, Dict[str, Dict[str, int]]] = {}
    for pclass in ("own", "fallback"):
        if pclass in counts:
            ordered[pclass] = {
                model_key: {st_key: counts[pclass][model_key][st_key] for st_key in sorted(counts[pclass][model_key])}
                for model_key in sorted(counts[pclass])
            }
    derived_line: Optional[str] = None
    if fallback_200:
        top_model = min(fallback_200.items(), key=lambda item: (-item[1], item[0]))[0]
        derived_line = f"{DERIVED_LINE_PREFIX}{top_model}"
    return ordered, derived_line, None


def _load_usage_config(
    lane: Optional[str],
    agent: Optional[str],
    *,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[str, Optional[str], Optional[str], Optional[str]]:
    """Load gateway_cmd and seat lane's own provider from config.json and keyallow-map.json.

    Returns `(state, gateway_cmd, own_provider, error_reason)` where `state` is:
    - `"disabled"`: config.json is absent or has no `gateway_cmd` (append no event).
    - `"invalid"`: config is invalid or lane has no provider (record usage unavailable).
    - `"ok"`: `gateway_cmd` and `own_provider` are ready.
    """
    root = resolve_config_dir(config_dir=config_dir, env=env)
    cfg_path = root / "config.json"
    try:
        cfg_doc = read_config_object(cfg_path)
    except ConfigFileError as exc:
        if exc.kind == "missing":
            return "disabled", None, None, None
        if exc.kind == "config_dir_invalid":
            try:
                os.lstat(cfg_path)
            except FileNotFoundError:
                return "disabled", None, None, None
            except OSError:
                pass
        return "invalid", None, None, "invalid_config"

    if "gateway_cmd" not in cfg_doc:
        return "disabled", None, None, None
    gateway_cmd = cfg_doc["gateway_cmd"]
    if not keyallow._is_strict_command(gateway_cmd):
        return "invalid", None, None, "invalid_gateway_cmd"

    map_path = root / "keyallow-map.json"
    try:
        map_doc = read_config_object(map_path)
    except ConfigFileError as exc:
        if exc.kind == "missing":
            lane_map: Optional[Dict[str, str]] = {}
        else:
            return "invalid", gateway_cmd, None, "invalid_keyallow_map"
    else:
        lane_map = keyallow.validate_keyallow_map(map_doc)
        if lane_map is None:
            return "invalid", gateway_cmd, None, "invalid_keyallow_map"

    lanes_rows = None
    try:
        lanes_doc = read_config_object(root / "lanes.json")
    except ConfigFileError as exc:
        if exc.kind != "missing":
            return "invalid", gateway_cmd, None, "invalid_lanes_config"
    else:
        lanes_rows = keyallow._lane_table(lanes_doc)
        if lanes_rows is None:
            return "invalid", gateway_cmd, None, "invalid_lanes_config"

    if lanes_rows is not None and isinstance(lane, str):
        matched_acct_lanes = [
            acct_lane
            for entry, (_status, _entry_agent, acct_lane) in lanes_rows
            if entry.get("id") == lane
        ]
        if matched_acct_lanes:
            if len(set(matched_acct_lanes)) != 1:
                return "invalid", gateway_cmd, None, "invalid_lanes_config"
            acct_lane = matched_acct_lanes[0]
            if acct_lane in lane_map:
                return "ok", gateway_cmd, lane_map[acct_lane], None
            return "invalid", gateway_cmd, None, "missing_lane_provider"

    if isinstance(lane, str) and lane in lane_map:
        return "ok", gateway_cmd, lane_map[lane], None

    if lanes_rows is None and isinstance(agent, str) and agent in lane_map:
        return "ok", gateway_cmd, lane_map[agent], None
    return "invalid", gateway_cmd, None, "missing_lane_provider"


def _already_recorded(
    ledger: _ledger.Ledger,
    node_id: str,
    attempt: Optional[int],
    fence: Optional[int],
) -> bool:
    try:
        events = ledger.read_events()
    except (_ledger.LedgerError, OSError):
        return False
    return any(
        ev.get("type") == "gateway_usage"
        and ev.get("node") == node_id
        and ev.get("attempt") == attempt
        and ev.get("fence") == fence
        for ev in events
    )


def _window_duration_arg(
    window_start: float,
    window_end: float,
    *,
    query_ts: Optional[float] = None,
    timeout: Optional[float] = None,
) -> str:
    anchor = window_end
    for candidate in (time.time(), query_ts):
        if not isinstance(candidate, bool) and isinstance(candidate, (int, float)):
            try:
                val = float(candidate)
            except (ValueError, OverflowError):
                continue
            if math.isfinite(val):
                anchor = max(anchor, val)
    span_s = max(0.0, anchor - window_start)
    eff_timeout = DEFAULT_TIMEOUT_S if timeout is None else timeout
    buffer_s = 60
    if not isinstance(eff_timeout, bool) and isinstance(eff_timeout, (int, float)):
        try:
            tf = float(eff_timeout)
        except (ValueError, OverflowError):
            tf = 0.0
        if math.isfinite(tf) and tf > 0.0:
            buffer_s = max(60, math.ceil(tf) + 30)
    secs = max(60, math.ceil(span_s) + buffer_s)
    return f"{secs}s"


def record_seat_usage(
    ledger: _ledger.Ledger,
    *,
    node_id: Optional[str],
    attempt: Optional[int],
    fence: Optional[int],
    agent: Optional[str],
    lane: Optional[str],
    model: Optional[str],
    launch_model: Optional[str] = None,
    submit_ts: Any = None,
    receipt_ts: Any = None,
    query_ts: Optional[float] = None,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    runner: Optional[RunnerFn] = None,
    timeout: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Record one gateway-wide usage summary event after a codex seat's receipt is written.

    Never raises and never fails the seat or run. Appends nothing when `agent != "codex"`
    or when `config.json` has no `gateway_cmd`.
    """
    try:
        if agent != "codex":
            return None
        if not isinstance(node_id, str) or not node_id.strip():
            return None
        state, gateway_cmd, own_provider, cfg_err = _load_usage_config(
            lane, agent, config_dir=config_dir, env=env,
        )
        if state == "disabled":
            return None

        eff_attempt = attempt if _is_strict_pos_int(attempt) else None
        eff_fence = fence if _is_strict_pos_int(fence) else None
        state_real = os.path.realpath(ledger.state_dir)
        seat_key = (state_real, node_id, eff_attempt, eff_fence)
        with _IN_FLIGHT_GUARD:
            if seat_key in _IN_FLIGHT_SEATS:
                return None
            _IN_FLIGHT_SEATS.add(seat_key)
        lock_fd: Optional[int] = None
        lock_path: Optional[str] = None
        lock_acquired = False
        try:
            seat_hash = hashlib.sha256(
                json.dumps([node_id, eff_attempt, eff_fence], separators=(",", ":")).encode("utf-8")
            ).hexdigest()[:24]
            candidate_lock = os.path.join(state_real, f".gateway-usage-{seat_hash}.lock")
            open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            try:
                lock_fd = os.open(candidate_lock, open_flags, 0o600)
                lock_path = candidate_lock
            except OSError:
                lock_fd = None
                lock_path = None
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    lock_acquired = True
                except OSError:
                    return None

            if _already_recorded(ledger, node_id, eff_attempt, eff_fence):
                return None

            start_ts = parse_timestamp(submit_ts)
            end_ts = parse_timestamp(receipt_ts)
            event_ts = float(end_ts) if end_ts is not None else time.time()

            base: Dict[str, Any] = {
                "type": "gateway_usage",
                "node": node_id,
                "timestamp": event_ts,
                "gateway_wide_scope": GATEWAY_WIDE_SCOPE,
            }
            if eff_attempt is not None:
                base["attempt"] = eff_attempt
            if eff_fence is not None:
                base["fence"] = eff_fence
            if _is_safe_field_token(lane):
                base["lane"] = lane
            if _is_safe_field_token(model):
                base["model"] = model
            if start_ts is not None and end_ts is not None and 0.0 <= start_ts <= end_ts:
                base["gateway_wide_window"] = {"start": float(start_ts), "end": float(end_ts)}

            def _append_once(ev: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                with ledger.exclusive_lock():
                    if _already_recorded(ledger, node_id, eff_attempt, eff_fence):
                        return None
                    ledger.append(ev)
                    return ev

            def _append_unavailable(reason: str) -> Optional[Dict[str, Any]]:
                return _append_once({**base, "status": USAGE_UNAVAILABLE_STATUS, "reason": reason})

            if state != "ok" or gateway_cmd is None or own_provider is None:
                return _append_unavailable(cfg_err or "invalid_config")
            if not _is_safe_field_token(model):
                return _append_unavailable("missing_model")
            eff_launch = launch_model if isinstance(launch_model, str) and launch_model else None
            if eff_launch is not None and not _is_safe_field_token(eff_launch):
                return _append_unavailable("invalid_launch_model")
            if start_ts is None or end_ts is None or start_ts < 0.0 or end_ts < start_ts:
                return _append_unavailable("invalid_window")

            duration = _window_duration_arg(float(start_ts), float(end_ts), query_ts=query_ts, timeout=timeout)
            csv_text, fetch_err = fetch_gateway_usage_csv(
                gateway_cmd,
                duration,
                runner=runner,
                timeout=timeout,
                env=dict(env) if env is not None else None,
            )
            if fetch_err is not None or csv_text is None:
                return _append_unavailable(fetch_err or "fetch_failed")

            counts, derived_line, parse_err = parse_usage_csv(
                csv_text,
                requested_model=model,
                own_provider=own_provider,
                window_start=start_ts,
                window_end=end_ts,
                launch_model=eff_launch,
            )
            if parse_err is not None or counts is None:
                return _append_unavailable(parse_err or "malformed_csv")

            ev: Dict[str, Any] = {
                **base,
                "status": "ok",
                "gateway_wide_counts": counts,
            }
            if derived_line is not None:
                ev["gateway_usage_line"] = derived_line
            return _append_once(ev)
        finally:
            if lock_fd is not None:
                if lock_acquired:
                    try:
                        if lock_path is not None:
                            try:
                                os.unlink(lock_path)
                            except OSError:
                                pass
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    os.close(lock_fd)
                except OSError:
                    pass
            with _IN_FLIGHT_GUARD:
                _IN_FLIGHT_SEATS.discard(seat_key)
    except Exception:
        return None


def latest_derived_line(
    events: Sequence[Mapping[str, Any]],
    node_id: str,
    *,
    fence: Optional[int] = None,
) -> Optional[str]:
    """Return the derived fallback line from the latest gateway_usage event for a node, or None."""
    for ev in reversed(events):
        if ev.get("type") != "gateway_usage" or ev.get("node") != node_id:
            continue
        if fence and ev.get("fence") is not None and ev.get("fence") != fence:
            continue
        line = ev.get("gateway_usage_line")
        return line if isinstance(line, str) and line.startswith(DERIVED_LINE_PREFIX) else None
    return None
