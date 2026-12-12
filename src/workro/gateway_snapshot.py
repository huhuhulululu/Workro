"""Read-only gateway quota, model catalog, and usage snapshot module (shadow-only).

Python 3.9+ stdlib only. Not wired into routing or dispatch.
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import selectors
import subprocess
import time
from typing import (
    Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union,
)

from . import keyallow
from .policy import ConfigFileError, read_config_object, read_optional_config_object, resolve_config_dir
from .types import strict_reading_token

DEFAULT_TIMEOUT_S: float = 30.0
MAX_TIMEOUT_S: float = 600.0
DEFAULT_MAX_OUTPUT_BYTES: int = 4 * 1024 * 1024
MAX_OUTPUT_BYTES_LIMIT: int = 16 * 1024 * 1024
DEFAULT_USAGE_WINDOW: str = "24h"
DEFAULT_ORIGIN: str = "gateway"
DEFAULT_NOT_PROVIDERS: FrozenSet[str] = frozenset({"group", "auto"})

EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"
)
_WINDOW_RE = re.compile(r"^[1-9][0-9]*[smhd]$")
_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_TIME_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$"
)
_BALANCE_RE = re.compile(r"-?\$?\s*(-?[0-9][0-9,]*\.?[0-9]*)")
_MODEL_LINE_RE = re.compile(r"^  ([a-z][A-Za-z0-9_.-]*)/(\S+)\s")
_SECTION_FIELDS = {
    "quota": ("channel", "account", "window"),
    "models": ("provider", "model"),
    "usage": ("id",),
}
_HEALTHY_STATES = {"ok", "active", "healthy"}
_QUOTA_FLAGS = ("revoked", "unhealthy", "needssignin")
_ROLL_FIELDS = ("calls", "ok_calls", "failed_calls", "auto_calls")
_SOURCE_NAMES = ("quota", "models", "usage")

RunnerFn = Callable[
    [Sequence[str], float, int, Optional[Mapping[str, str]]],
    Tuple[Optional[int], str, Optional[str]],
]
def now_utc() -> datetime:
    return datetime.now(timezone.utc)
def iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None
def parse_time(s: Any) -> Optional[datetime]:
    if not isinstance(s, str) or not s:
        return None
    m = _TIME_RE.match(s.strip())
    if not m:
        return None
    tz = m.group(3) or "Z"
    tz = "+00:00" if tz == "Z" else (tz if ":" in tz else tz[:3] + ":" + tz[3:])
    try:
        dt = datetime.fromisoformat(m.group(1) + "T" + m.group(2) + tz).astimezone(timezone.utc)
    except ValueError:
        return None
    return None if dt.year < 2000 else dt
def code(*parts: Any) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:6]
def _redact(text: str) -> str:
    return EMAIL_RE.sub("[redacted]", text)
def scrub(v: Any) -> Any:
    if isinstance(v, str):
        return _redact(v)
    if isinstance(v, dict):
        out = {k: scrub(x) for k, x in v.items()}
        known = getattr(v, "cost_known", None)
        if known is not None:
            marked = _UsageRow(out)
            marked.cost_known = known
            return marked
        return out
    if isinstance(v, list):
        return [scrub(x) for x in v]
    return v
def row(
    channel: Any, account: Any, window: Any, remaining: Any, resets_at: Any,
    held: Any, read_at: Any, origin: Any, **extra: Any,
) -> Dict[str, Any]:
    body = {
        "channel": channel, "account": account, "window": window, "remaining": remaining,
        "resets_at": resets_at, "held": held, "read_at": read_at, "source": "measured", "origin": origin,
    }
    body.update(extra)
    return body
def unknown_row(
    origin: Any, channel: Any, reason: Any, *, read_at: Optional[str] = None,
) -> Dict[str, Any]:
    return row(
        channel, None, None, None, None, None,
        read_at if read_at is not None else iso(now_utc()), origin, source="unknown", error=reason,
    )
def load_json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        raise RuntimeError("corrupt JSON") from None
def _finite(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    num = float(val)
    return None if not math.isfinite(num) else num
def parse_balance(s: Any) -> Optional[float]:
    if s is None or isinstance(s, bool):
        return None
    if isinstance(s, (int, float)):
        return _finite(s)
    text = str(s)
    m = _BALANCE_RE.search(text)
    if not m:
        return None
    neg = "-" in text.split(m.group(1))[0] or m.group(1).startswith("-")
    try:
        val = abs(float(m.group(1).replace(",", "")))
    except ValueError:
        return None
    return -val if neg else val
def _flag_true(val: Any) -> bool:
    return val is True or (type(val) is int and val == 1) or (
        isinstance(val, str) and val.strip().lower() in ("true", "yes", "1")
    )
def _folded_keys(obj: Mapping[str, Any]) -> Dict[str, Any]:
    seen: Dict[str, Any] = {}
    for key, val in obj.items():
        seen.setdefault(str(key).lower().replace("-", "").replace("_", ""), val)
    return seen
def _error_unhealthy(err: Any) -> bool:
    if isinstance(err, str):
        return err.strip().lower() not in ("", "ok", "none")
    return err not in (None, False, 0)
def _quota_row_unhealthy(entry: Mapping[str, Any]) -> bool:
    blobs: List[Mapping[str, Any]] = [entry]
    windows = entry.get("windows")
    if isinstance(windows, list):
        blobs.extend(item for item in windows if isinstance(item, dict))
    for seen in (_folded_keys(obj) for obj in blobs):
        if any(_flag_true(seen[name]) for name in _QUOTA_FLAGS if name in seen):
            return True
        status = seen.get("status")
        if "status" in seen and (not isinstance(status, str) or status.strip().lower() not in _HEALTHY_STATES):
            return True
        if "error" in seen and _error_unhealthy(seen["error"]):
            return True
    return False
def _append_measured(
    rows: List[Dict[str, Any]], ch: Any, acct: Any, window: Any, remaining: Any,
    resets: Any, held: Any, read_at: Any, origin: str, entry: Mapping[str, Any],
    expired: bool, extra: Dict[str, Any],
) -> None:
    if _quota_row_unhealthy(entry):
        extra["unhealthy"] = True
    if expired:
        extra["held_why"] = "until"
    rows.append(row(ch, acct, window, remaining, resets, held, read_at, origin, **extra))
def _window_specs(entry: Mapping[str, Any], expired: bool) -> List[Tuple[Any, Any, Any, bool, Dict[str, Any]]]:
    raw = entry.get("windows")
    seq, keep_empty = (raw or [], True) if raw is None or isinstance(raw, list) else (raw, False)
    specs: List[Tuple[Any, Any, Any, bool, Dict[str, Any]]] = []
    for window in seq:
        if not isinstance(window, dict):
            continue
        rem = window.get("remaining")
        ratio = (
            round(float(rem) / 100, 4)
            if isinstance(rem, (int, float)) and not isinstance(rem, bool) else None
        )
        specs.append((
            str(window.get("name") or "?"), ratio, iso(parse_time(window.get("resetsAt"))),
            bool(expired or (ratio is not None and ratio <= 0)), {"kind": "subscription"},
        ))
    if keep_empty and not specs:
        specs.append((None, None, None, bool(expired), {"kind": "subscription"}))
    return specs
def norm_quota(
    entries: Any, origin: str, *, channel_of: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    if not isinstance(entries, list):
        raise RuntimeError("JSON payload is not a list")
    ch_map, rows, seen = channel_of or {}, [], {}
    ref_now = now if now is not None else now_utc()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        prov = str(entry.get("provider") or "?")
        ident = entry.get("user")
        if not ident:
            name = entry.get("name")
            n = seen.get((prov, name), 0)
            seen[(prov, name)] = n + 1
            ident = "%s#%d" % (name, n)
        until = parse_time(entry.get("until"))
        expired = bool(until and until < ref_now)
        read_at, acct, ch = iso(parse_time(entry.get("readAt"))), code(prov, ident), ch_map.get(prov, prov)
        if entry.get("kind") == "balance":
            bal = parse_balance(entry.get("balance"))
            specs = [(
                "balance", None, None, bool(expired or (bal is not None and bal <= 0)),
                {"balance": bal, "kind": "balance"},
            )]
        else:
            specs = _window_specs(entry, expired)
        for window, remaining, resets, held, extra in specs:
            _append_measured(
                rows, ch, acct, window, remaining, resets, held, read_at, origin, entry, expired, extra,
            )
    return rows
def _agy_account_token(value: Any) -> Optional[str]:
    if type(value) is str and value != "unknown" and strict_reading_token(value):
        return value
    return None
def _agy_lane_account(config_dir: Path) -> Tuple[Optional[str], Optional[str]]:
    try:
        doc = read_optional_config_object(Path(config_dir) / "lanes.json")
    except ConfigFileError:
        return None, "agy_account_missing"
    lanes = doc.get("lanes") if isinstance(doc, dict) else None
    found: List[str] = []
    for lane in lanes if isinstance(lanes, list) else ():
        if not isinstance(lane, dict):
            continue
        kind = lane.get("account_lane")
        if kind is None and lane.get("agent") == "agy":
            kind = "agy"
        if kind != "agy" or "account_ref" not in lane:
            continue
        token = _agy_account_token(lane.get("account_ref"))
        if token is None:
            return None, "agy_account_missing"
        if token not in found:
            found.append(token)
    if len(found) == 1:
        return found[0], None
    return (None, "agy_account_ambiguous") if found else (None, None)
def _subscription_row(
    channel: str, account: Any, window: Any, remaining: Any, resets: Any,
    held: bool, read_at: Any, origin: str,
) -> Dict[str, Any]:
    return row(channel, account, window, remaining, resets, held, read_at, origin, kind="subscription")
def norm_agy_usage(doc: Any, *, origin: str, read_at: str, account: str) -> List[Dict[str, Any]]:
    if _agy_account_token(account) is None:
        raise RuntimeError("agy_account")
    if not isinstance(doc, dict) or doc.get("status") != "SUCCESS":
        raise RuntimeError("agy_status")
    command = doc.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list) or not groups:
        raise RuntimeError("agy_groups")
    rows: List[Dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            raise RuntimeError("agy_groups")
        gname = group.get("name") if isinstance(group.get("name"), str) else ""
        buckets = group.get("buckets")
        seq = [b for b in buckets if isinstance(b, dict)] if isinstance(buckets, list) else []
        if not seq:
            rows.append(_subscription_row("agy", account, "%s/" % gname, None, None, False, read_at, origin))
            continue
        for bucket in seq:
            num = _finite(bucket.get("remaining_fraction"))
            rem = None if num is None else round(num, 4)
            reset = bucket.get("reset_time")
            rows.append(_subscription_row(
                "agy", account, "%s/%s" % (gname, bucket.get("window")), rem,
                reset if isinstance(reset, str) else None, rem is not None and rem <= 0, read_at, origin,
            ))
    return rows
def parse_models(
    text: str, *, gateways: Iterable[str] = (), not_providers: Iterable[str] = DEFAULT_NOT_PROVIDERS,
) -> List[Dict[str, str]]:
    gateway_set, blocked, out = set(gateways), set(not_providers), []
    for line in text.splitlines():
        m = _MODEL_LINE_RE.match(line + " ")
        if not m:
            continue
        prov, model = m.group(1), m.group(2)
        if prov in gateway_set:
            parts = model.split("/", 1)
            if len(parts) != 2 or not parts[0] or not parts[1]:
                continue
            prov, model = parts
        if prov in blocked or prov in gateway_set:
            continue
        out.append({"provider": prov, "model": model})
    if not out:
        raise RuntimeError("model catalog is empty or unrecognized")
    return out
class _UsageRow(dict):
    """Legacy usage dict plus cost_known. Equality ignores the attribute."""

def _usage_cost(raw: Any) -> Optional[float]:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)) or raw == "":
        return None
    try:
        num = float(raw)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None
def _usage_record(rec: Mapping[str, Any], stamp: datetime) -> Dict[str, Any]:
    raw = rec.get("cost_usd")
    known = _usage_cost(raw) is not None
    try:
        cost = float(raw or 0)
    except (TypeError, ValueError):
        cost = 0.0
    body = {
        "id": code(rec.get("request_id") or "", rec.get("time"), rec.get("model")),
        "t": iso(stamp), "p": rec.get("provider") or "?", "m": rec.get("model") or "?",
        "rp": (rec.get("requested_model") or "").split("/", 1)[0],
        "ok": rec.get("status") == "200" and rec.get("error") == "false",
        "c": round(cost, 6),
        "auto": rec.get("swapped") == "true" or rec.get("handed_on") == "true",
    }
    if known:
        return body
    marked = _UsageRow(body)
    marked.cost_known = False
    return marked
def parse_usage(text: str) -> List[Dict[str, Any]]:
    if not isinstance(text, str) or "\x00" in text:
        raise RuntimeError("malformed usage CSV")
    try:
        reader = csv.DictReader(io.StringIO(text), strict=True)
        names = reader.fieldnames
        if not names or "provider" not in names or "time" not in names:
            raise RuntimeError("usage CSV missing required header")
        out = []
        for rec in reader:
            stamp = parse_time(rec.get("time"))
            if not stamp:
                raise RuntimeError("unparseable usage timestamp")
            out.append(_usage_record(rec, stamp))
    except csv.Error as exc:
        raise RuntimeError("malformed usage CSV") from exc
    return out
def usage_stats(usage_rows: Sequence[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    st: Dict[str, Dict[str, Any]] = {}
    for rec in usage_rows:
        bucket = st.setdefault(rec["p"], {"calls": 0, "cost": 0.0, "fail": 0, "last_ok": None})
        bucket["calls"] += 1
        cost = _finite(rec.get("c"))
        if cost is not None:
            bucket["cost"] += cost
        if rec["ok"]:
            bucket["last_ok"] = max(bucket["last_ok"] or "", rec["t"])
        else:
            bucket["fail"] += 1
    return st
def _matches(pattern: re.Pattern) -> Callable[[Any], bool]:
    return lambda value: type(value) is str and bool(pattern.fullmatch(value))

_is_valid_window = _matches(_WINDOW_RE)
_is_valid_label = _matches(_SAFE_LABEL_RE)
def _is_valid_timeout(value: Any) -> bool:
    return (
        not isinstance(value, bool) and isinstance(value, (int, float))
        and math.isfinite(value) and 0 < float(value) <= MAX_TIMEOUT_S
    )
def _is_valid_max_output_bytes(value: Any) -> bool:
    return type(value) is int and 1 <= value <= MAX_OUTPUT_BYTES_LIMIT
def _has_disallowed_arg_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
def _strict_text(value: Any) -> bool:
    return (
        type(value) is str and bool(value) and value == value.strip()
        and not _has_disallowed_arg_chars(value)
    )
def validate_gateway_argv(raw: Any) -> Tuple[Optional[Tuple[str, ...]], Optional[str]]:
    if raw is None:
        return None, "missing_gateway_cmd"
    if isinstance(raw, str):
        items: Sequence[Any] = (raw,)
    elif isinstance(raw, (list, tuple)) and not isinstance(raw, (bytes, bytearray)):
        items = raw
    else:
        return None, "invalid_gateway_cmd"
    tail_bad = any(type(tok) is not str or not tok or _has_disallowed_arg_chars(tok) for tok in items[1:])
    if not items or not keyallow._is_strict_command(items[0]) or tail_bad:
        return None, "invalid_gateway_cmd"
    return tuple(items), None
def _validate_str_list(raw: Any) -> Optional[Tuple[str, ...]]:
    if not isinstance(raw, (list, tuple)) or any(not _strict_text(item) for item in raw):
        return None
    return tuple(raw)
def _validate_str_mapping(raw: Any) -> Optional[Dict[str, str]]:
    if type(raw) is not dict or any(not _strict_text(k) or not _strict_text(v) for k, v in raw.items()):
        return None
    return dict(raw)
def _present(doc: Mapping[str, Any], key: str, default: Any, parse: Callable[[Any], Any], error: str):
    if key not in doc:
        return default, None
    parsed = parse(doc[key])
    return (None, error) if parsed is None else (parsed, None)
def _when(check: Callable[[Any], bool], coerce: Optional[Callable[[Any], Any]] = None) -> Callable[[Any], Any]:
    def parse(raw: Any) -> Any:
        if not check(raw):
            return None
        return raw if coerce is None else coerce(raw)
    return parse
def _config_failure(cfg_path: Path, exc: ConfigFileError) -> str:
    if exc.kind == "missing":
        return "missing_gateway_config"
    if exc.kind == "config_dir_invalid":
        try:
            os.lstat(cfg_path)
        except FileNotFoundError:
            return "missing_gateway_config"
        except OSError:
            pass
    return "invalid_gateway_config"
def _configured_argv(doc: Mapping[str, Any]) -> Tuple[Optional[Tuple[str, ...]], Optional[str]]:
    if "gateway_argv" in doc:
        return validate_gateway_argv(doc["gateway_argv"])
    if "gateway_cmd" in doc:
        return validate_gateway_argv(doc["gateway_cmd"])
    return None, "missing_gateway_cmd"
def _gateway_names(doc: Mapping[str, Any]) -> Tuple[Optional[Tuple[str, ...]], Optional[str]]:
    if "gateway_gateways" in doc:
        parsed = _validate_str_list(doc["gateway_gateways"])
        return (None, "invalid_gateway_gateways") if parsed is None else (parsed, None)
    if "gateway_prefix" in doc and doc["gateway_prefix"] is not None:
        prefix = doc["gateway_prefix"]
        if not keyallow._is_strict_token(prefix):
            return None, "invalid_gateway_prefix"
        return (prefix,), None
    return (), None
def _optional_settings(doc: Mapping[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    specs = (
        ("gateway_not_providers", "not_providers", tuple(sorted(DEFAULT_NOT_PROVIDERS)), _validate_str_list, "invalid_gateway_not_providers"),
        ("gateway_channel_of", "channel_of", {}, _validate_str_mapping, "invalid_gateway_channel_of"),
        ("gateway_subscription_providers", "subscription_providers", None, _validate_str_list, "invalid_gateway_subscription_providers"),
        ("gateway_usage_window", "window", DEFAULT_USAGE_WINDOW, _when(_is_valid_window), "invalid_usage_window"),
        ("gateway_origin", "origin", DEFAULT_ORIGIN, _when(_is_valid_label), "invalid_gateway_origin"),
        ("gateway_timeout_s", "timeout_s", DEFAULT_TIMEOUT_S, _when(_is_valid_timeout, float), "invalid_timeout"),
        ("gateway_max_output_bytes", "max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES, _when(_is_valid_max_output_bytes), "invalid_max_output_bytes"),
    )
    chosen: Dict[str, Any] = {}
    for key, dest, default, parse, error in specs:
        value, err = _present(doc, key, default, parse, error)
        if err:
            return None, err
        chosen[dest] = value
    return chosen, None
def _agy_settings(
    doc: Mapping[str, Any], config_dir: Path,
) -> Tuple[bool, Optional[Tuple[str, ...]], Optional[str], Optional[str]]:
    if "agy_quota_argv" not in doc:
        return False, None, None, None
    agy_argv, agy_error = validate_gateway_argv(doc["agy_quota_argv"])
    if "agy_quota_account" in doc:
        agy_account = _agy_account_token(doc["agy_quota_account"])
        if agy_account is None and not agy_error:
            agy_error = "invalid_agy_quota_account"
    else:
        agy_account, lane_err = _agy_lane_account(config_dir)
        if not agy_error:
            agy_error = lane_err or (None if agy_account else "agy_account_missing")
    return True, agy_argv, agy_error, agy_account
def load_gateway_snapshot_config(
    config_dir: Optional[Union[str, Path]] = None, env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    cfg_path = resolve_config_dir(config_dir=config_dir, env=env) / "config.json"
    try:
        doc = read_config_object(cfg_path)
    except ConfigFileError as exc:
        return None, _config_failure(cfg_path, exc)
    argv, argv_err = _configured_argv(doc)
    if argv_err or argv is None:
        return None, argv_err or "invalid_gateway_cmd"
    gateways, gw_err = _gateway_names(doc)
    if gw_err or gateways is None:
        return None, gw_err or "invalid_gateway_gateways"
    chosen, field_err = _optional_settings(doc)
    if field_err or chosen is None:
        return None, field_err or "invalid_gateway_config"
    agy_enabled, agy_argv, agy_error, agy_account = _agy_settings(doc, cfg_path.parent)
    return {
        "gateway_argv": argv, "agy_enabled": agy_enabled, "agy_argv": agy_argv,
        "agy_error": agy_error, "agy_account": agy_account, "gateways": gateways,
        "not_providers": chosen["not_providers"], "channel_of": chosen["channel_of"],
        "subscription_providers": chosen["subscription_providers"], "window": chosen["window"],
        "origin": chosen["origin"], "timeout_s": chosen["timeout_s"],
        "max_output_bytes": chosen["max_output_bytes"],
    }, None
def _os_error_label(exc: BaseException) -> str:
    if isinstance(exc, FileNotFoundError):
        return "command_not_found"
    return "exec_failed" if isinstance(exc, PermissionError) else "exec_error"
def _run_bounded(
    argv: Sequence[str], timeout_s: float, max_output_bytes: int,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[int], str, Optional[str]]:
    try:
        proc = subprocess.Popen(
            list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=None if env is None else dict(env), shell=False,
        )
    except OSError as exc:
        return None, "", _os_error_label(exc)
    assert proc.stdout is not None
    deadline, buf, sel = time.monotonic() + timeout_s, bytearray(), selectors.DefaultSelector()

    def stop(reason: str) -> Tuple[Optional[int], str, str]:
        proc.kill()
        proc.wait()
        return None, "", reason

    try:
        sel.register(proc.stdout, selectors.EVENT_READ)
        fd = proc.stdout.fileno()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not sel.select(remaining):
                return stop("timeout")
            chunk = os.read(fd, min(8192, max_output_bytes - len(buf) + 1))
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_output_bytes:
                return stop("output_too_large")
        try:
            rc = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            return stop("timeout")
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        sel.close()
        proc.stdout.close()
    try:
        return rc, buf.decode("utf-8", errors="strict"), None
    except UnicodeDecodeError:
        return rc, "", "invalid_utf8"
def _invoke_source(
    exec_fn: RunnerFn, argv: Sequence[str], timeout_s: float, max_output_bytes: int,
    env: Optional[Mapping[str, str]],
) -> Tuple[Optional[str], Optional[str]]:
    try:
        result = exec_fn(argv, timeout_s, max_output_bytes, env)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except OSError as exc:
        return None, _os_error_label(exc)
    except Exception:
        return None, "runner_error"
    if not isinstance(result, tuple) or len(result) != 3:
        return None, "runner_error"
    rc, stdout, err = result
    if err is not None:
        return None, str(err)
    if type(rc) is not int or type(stdout) is not str:
        return None, "runner_error"
    if rc != 0:
        return None, "exit_code_%d" % rc
    if len(stdout.encode("utf-8", errors="replace")) > max_output_bytes:
        return None, "output_too_large"
    return stdout, None
def _status(status: str, error: Optional[str]) -> Dict[str, Any]:
    return {"status": status, "error": error}
def _snapshot_body(
    read_at: Optional[str], origin: Any, window: Any, status: str, quota: Any,
    models: Any, usage: Any, sources: Mapping[str, Any],
) -> Dict[str, Any]:
    return {
        "read_at": read_at, "origin": origin, "window": window, "status": status,
        "quota": quota, "models": models, "usage": usage, "sources": sources,
    }
def _all_unknown_snapshot(read_at: Optional[str], origin: str, window: str, error: str) -> Dict[str, Any]:
    clean = _redact(error)
    return _snapshot_body(
        read_at, origin, window, "unknown",
        [unknown_row(origin, "*", clean, read_at=read_at)], None, None,
        {name: _status("unknown", clean) for name in _SOURCE_NAMES},
    )
def _reject_snapshot(read_at: Optional[str], origin: Any, window: Any, error: str) -> Dict[str, Any]:
    return _all_unknown_snapshot(
        read_at,
        origin if _is_valid_label(origin) else DEFAULT_ORIGIN,
        window if _is_valid_window(window) else DEFAULT_USAGE_WINDOW,
        error,
    )
def _fail_section(reason: str, fail: Optional[Callable[[str], Any]]) -> Tuple[Any, Dict[str, Any]]:
    clean = _redact(reason)
    return (None if fail is None else fail(clean)), _status("unknown", clean)
def _load_section(
    exec_fn: RunnerFn, argv: Sequence[str], timeout_s: float, max_output_bytes: int,
    env: Optional[Mapping[str, str]], parse: Callable[[str], Any], fetch_err: str,
    parse_err: str, fail: Optional[Callable[[str], Any]],
) -> Tuple[Any, Dict[str, Any]]:
    out, err = _invoke_source(exec_fn, argv, float(timeout_s), max_output_bytes, env)
    if err is not None or out is None:
        return _fail_section(err or fetch_err, fail)
    try:
        return parse(out), _status("ok", None)
    except RuntimeError as exc:
        return _fail_section(str(exc), fail)
    except Exception:
        return _fail_section(parse_err, fail)
def _agy_unknown(origin: str, read_at: str, reason: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    rows, src = _fail_section(reason, lambda clean: [unknown_row(origin, "agy", clean, read_at=read_at)])
    return rows, src
def collect_agy_quota(
    argv: Optional[Sequence[str]], *, origin: str, read_at: str, timeout_s: float,
    max_output_bytes: int, env: Optional[Mapping[str, str]], runner: RunnerFn,
    argv_error: Optional[str] = None, account: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    checked, verr = validate_gateway_argv(argv)
    if not argv and not argv_error:
        reason: Optional[str] = "agy_argv_missing"
    elif argv_error or verr or not checked:
        reason = argv_error or verr or "invalid_gateway_cmd"
    elif _agy_account_token(account) is None:
        reason = "agy_account_missing"
    else:
        reason = None
    if reason:
        return _agy_unknown(origin, read_at, reason)
    out, err = _invoke_source(runner, list(checked), float(timeout_s), max_output_bytes, env)
    if err is not None or out is None:
        return _agy_unknown(origin, read_at, err or "agy_fetch_failed")
    try:
        rows = norm_agy_usage(load_json(out), origin=origin, read_at=read_at, account=account or "")
    except RuntimeError as exc:
        return _agy_unknown(origin, read_at, str(exc))
    except Exception:
        return _agy_unknown(origin, read_at, "agy_parse_error")
    return rows, _status("ok", None)
def _override(given: Any, cfg: Mapping[str, Any], key: str, default: Any) -> Any:
    return cfg.get(key, default) if given is None else given
def _overall_status(sources: Mapping[str, Mapping[str, Any]]) -> str:
    ok_count = sum(src["status"] == "ok" for src in sources.values())
    if ok_count == len(sources):
        return "ok"
    return "unknown" if ok_count == 0 else "partial"
def fetch_snapshot(
    gateway_cmd: Optional[Union[str, Sequence[str]]] = None, *,
    window: Optional[str] = None, origin: Optional[str] = None,
    channel_of: Optional[Mapping[str, str]] = None, gateways: Optional[Iterable[str]] = None,
    not_providers: Optional[Iterable[str]] = None, timeout_s: Optional[float] = None,
    max_output_bytes: Optional[int] = None, config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None, runner: Optional[RunnerFn] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    ref_now = now if now is not None else now_utc()
    read_at = iso(ref_now)
    cfg: Dict[str, Any] = {}
    if gateway_cmd is None:
        loaded, cfg_err = load_gateway_snapshot_config(config_dir=config_dir, env=env)
        if cfg_err or loaded is None:
            return _reject_snapshot(read_at, origin, window, cfg_err or "invalid_gateway_config")
        cfg, argv = loaded, loaded["gateway_argv"]
    else:
        argv, argv_err = validate_gateway_argv(gateway_cmd)
        if argv_err or argv is None:
            return _reject_snapshot(read_at, origin, window, argv_err or "invalid_gateway_cmd")
    eff_window = _override(window, cfg, "window", DEFAULT_USAGE_WINDOW)
    eff_origin = _override(origin, cfg, "origin", DEFAULT_ORIGIN)
    eff_timeout = _override(timeout_s, cfg, "timeout_s", DEFAULT_TIMEOUT_S)
    eff_max_bytes = _override(max_output_bytes, cfg, "max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES)
    checks = (
        (_is_valid_label(eff_origin), DEFAULT_ORIGIN, DEFAULT_USAGE_WINDOW, "invalid_gateway_origin"),
        (_is_valid_window(eff_window), eff_origin, DEFAULT_USAGE_WINDOW, "invalid_usage_window"),
        (_is_valid_timeout(eff_timeout), eff_origin, eff_window, "invalid_timeout"),
        (_is_valid_max_output_bytes(eff_max_bytes), eff_origin, eff_window, "invalid_max_output_bytes"),
    )
    for ok, bad_origin, bad_window, err in checks:
        if not ok:
            return _reject_snapshot(read_at, bad_origin, bad_window, err)
    eff_channel_of = channel_of if channel_of is not None else cfg.get("channel_of", {})
    eff_gateways = tuple(gateways) if gateways is not None else tuple(cfg.get("gateways", ()))
    eff_not_providers = (
        tuple(not_providers) if not_providers is not None
        else tuple(cfg.get("not_providers", DEFAULT_NOT_PROVIDERS))
    )
    exec_fn: RunnerFn = runner if runner is not None else _run_bounded
    sources: Dict[str, Dict[str, Any]] = {}

    def quota_fail(clean: str) -> List[Dict[str, Any]]:
        return [unknown_row(eff_origin, "*", clean, read_at=read_at)]

    jobs = (
        ("quota", [*argv, "quota", "--json"],
         lambda text: norm_quota(load_json(text), eff_origin, channel_of=eff_channel_of, now=ref_now),
         "quota_fetch_failed", "quota_parse_error", quota_fail),
        ("models", [*argv, "models"],
         lambda text: parse_models(text, gateways=eff_gateways, not_providers=eff_not_providers),
         "models_fetch_failed", "models_parse_error", None),
        ("usage", [*argv, "usage", "--csv", "--last", eff_window],
         parse_usage, "usage_fetch_failed", "usage_parse_error", None),
    )
    loaded_parts: Dict[str, Any] = {}
    for name, cmd, parse, fetch_err, parse_err, fail in jobs:
        loaded_parts[name], sources[name] = _load_section(
            exec_fn, cmd, eff_timeout, eff_max_bytes, env, parse, fetch_err, parse_err, fail,
        )
    if cfg.get("agy_enabled"):
        agy_rows, sources["agy"] = collect_agy_quota(
            cfg.get("agy_argv"), origin="agy", read_at=read_at or "",
            timeout_s=float(eff_timeout), max_output_bytes=int(eff_max_bytes),
            env=env, runner=exec_fn, argv_error=cfg.get("agy_error"), account=cfg.get("agy_account"),
        )
        loaded_parts["quota"].extend(agy_rows)
    body = _snapshot_body(
        read_at, eff_origin, eff_window, _overall_status(sources),
        loaded_parts["quota"], loaded_parts["models"], loaded_parts["usage"], sources,
    )
    return scrub(body)
def _usage_unknown(subs: List[str]) -> Dict[str, Any]:
    return {
        "status": "unknown", "subscription_providers": subs, "by_provider": {},
        "subscription": None, "paid": None, "total": None, "zero_paid_calls": None,
    }
def _blank_roll() -> Dict[str, Any]:
    roll: Dict[str, Any] = {name: 0 for name in _ROLL_FIELDS}
    roll["cost"] = 0.0
    roll["seen"] = set()
    return roll
def _bump(bucket: Dict[str, Any], cost: float, ok: bool, auto: bool) -> None:
    bucket["calls"] += 1
    bucket["cost"] += cost
    bucket["ok_calls" if ok else "failed_calls"] += 1
    if auto:
        bucket["auto_calls"] += 1
def _side(bucket: Dict[str, Any]) -> Dict[str, Any]:
    out = {name: bucket[name] for name in _ROLL_FIELDS}
    out["cost"] = round(bucket["cost"], 6)
    out["providers"] = sorted(bucket["seen"])
    return out
def _usage_item_bad(item: Any) -> bool:
    if not isinstance(item, Mapping):
        return True
    prov, cost_val = item.get("p"), item.get("c")
    return (
        type(prov) is not str or not prov or _finite(cost_val) is None
    )
def summarize_usage(
    usage_rows: Optional[Sequence[Mapping[str, Any]]], *,
    subscription_providers: Iterable[str] = (),
) -> Dict[str, Any]:
    subs = sorted({str(p) for p in subscription_providers})
    if not isinstance(usage_rows, (list, tuple)):
        return _usage_unknown(subs)
    by_provider: Dict[str, Dict[str, Any]] = {}
    rolls = {"subscription": _blank_roll(), "paid": _blank_roll()}
    sub_set = set(subs)
    for item in usage_rows:
        if _usage_item_bad(item):
            return _usage_unknown(subs)
        prov, cost = item.get("p"), float(item.get("c"))
        is_ok, is_auto = bool(item.get("ok")), bool(item.get("auto"))
        ts = item.get("t") if isinstance(item.get("t"), str) else None
        billing = "subscription" if prov in sub_set else "paid"
        entry = by_provider.setdefault(prov, {
            **{name: 0 for name in _ROLL_FIELDS}, "cost": 0.0, "last_ok": None, "billing": billing,
        })
        _bump(entry, cost, is_ok, is_auto)
        if is_ok and ts is not None:
            entry["last_ok"] = max(entry["last_ok"] or "", ts)
        _bump(rolls[billing], cost, is_ok, is_auto)
        rolls[billing]["seen"].add(prov)
    ordered: Dict[str, Dict[str, Any]] = {}
    for prov in sorted(by_provider):
        entry = by_provider[prov]
        entry["cost"] = round(entry["cost"], 6)
        ordered[prov] = entry
    sub, paid = rolls["subscription"], rolls["paid"]
    total = {name: sub[name] + paid[name] for name in _ROLL_FIELDS}
    total["cost"] = round(sub["cost"] + paid["cost"], 6)
    return scrub({
        "status": "ok", "subscription_providers": subs, "by_provider": ordered,
        "subscription": _side(sub), "paid": _side(paid), "total": total,
        "zero_paid_calls": paid["calls"] == 0,
    })
def _sort_key_tuple(key: Tuple[Any, ...]) -> Tuple[Tuple[bool, str], ...]:
    return tuple((part is not None, "" if part is None else str(part)) for part in key)
def _keyed(fields: Tuple[str, ...], key: Tuple[Any, ...]) -> Dict[str, Any]:
    return {field: key[i] for i, field in enumerate(fields)}
def _index_rows(
    rows: Sequence[Mapping[str, Any]], fields: Tuple[str, ...],
    channel_filter: Optional[Set[str]] = None, split_unknown: bool = False,
) -> Tuple[Dict[Tuple[Any, ...], Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    indexed: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    unknowns: List[Dict[str, Any]] = []
    duplicates: List[Dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, Mapping):
            unknowns.append({"error": "malformed_row"})
            continue
        if channel_filter is not None and item.get("channel") not in channel_filter and item.get("channel") != "*":
            continue
        if split_unknown and item.get("source") == "unknown":
            unknowns.append(dict(item))
            continue
        key = tuple(item.get(field) for field in fields)
        if key in indexed:
            duplicates.append(_keyed(fields, key))
            continue
        indexed[key] = dict(item)
    return indexed, unknowns, duplicates
def _snapshot_rows(snapshot: Any, section: str) -> Tuple[Any, List[Dict[str, Any]]]:
    unknown: List[Dict[str, Any]] = []
    if not isinstance(snapshot, Mapping):
        unknown.append({"error": "invalid_snapshot"})
        return None, unknown
    raw = snapshot.get(section)
    sources = snapshot.get("sources")
    state = sources.get(section) if isinstance(sources, Mapping) else None
    if isinstance(state, Mapping) and state.get("status") != "ok":
        unknown.append({"source": section, "status": state.get("status"), "error": state.get("error")})
    if not isinstance(raw, (list, tuple)) and not unknown:
        unknown.append({"source": section, "error": "missing_snapshot_rows"})
    return raw, unknown
def _legacy_rows(legacy_rows: Any, section: str) -> Tuple[Sequence[Mapping[str, Any]], List[Dict[str, Any]]]:
    if not isinstance(legacy_rows, (list, tuple)):
        return (), [{"source": section, "error": "invalid_legacy_rows"}]
    return legacy_rows, []
def compare_with_legacy(
    snapshot: Mapping[str, Any], legacy_rows: Sequence[Mapping[str, Any]], *,
    section: str = "quota", ignore_fields: Iterable[str] = ("origin",),
    channels: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    if section not in _SECTION_FIELDS:
        raise ValueError("section must be 'quota', 'models', or 'usage'")
    ignored, channel_filter = set(ignore_fields), None if channels is None else {str(c) for c in channels}
    snap_raw, snap_unknown = _snapshot_rows(snapshot, section)
    leg_raw, legacy_unknown = _legacy_rows(legacy_rows, section)
    fields = _SECTION_FIELDS[section]
    filt, split = (channel_filter, True) if section == "quota" else (None, False)
    snap_idx, s_unk, s_dup = _index_rows(snap_raw if isinstance(snap_raw, (list, tuple)) else (), fields, filt, split)
    leg_idx, l_unk, l_dup = _index_rows(leg_raw, fields, filt, split)
    snap_unknown.extend(s_unk)
    legacy_unknown.extend(l_unk)
    only_in_snapshot: List[Dict[str, Any]] = []
    only_in_legacy: List[Dict[str, Any]] = []
    value_diffs: List[Dict[str, Any]] = []
    matched = 0
    for key in sorted(set(snap_idx) | set(leg_idx), key=_sort_key_tuple):
        formatted = _keyed(fields, key)
        if key not in leg_idx:
            only_in_snapshot.append({"key": formatted, "row": snap_idx[key]})
            continue
        if key not in snap_idx:
            only_in_legacy.append({"key": formatted, "row": leg_idx[key]})
            continue
        s_row, l_row = snap_idx[key], leg_idx[key]
        field_diffs = {
            field: {"snapshot": s_row.get(field), "legacy": l_row.get(field)}
            for field in sorted((set(s_row) | set(l_row)) - ignored)
            if s_row.get(field) != l_row.get(field) or type(s_row.get(field)) is not type(l_row.get(field))
        }
        if field_diffs:
            value_diffs.append({"key": formatted, "diffs": field_diffs})
        else:
            matched += 1
    drift = only_in_snapshot or only_in_legacy or value_diffs or s_dup or l_dup
    status = "unknown" if snap_unknown or legacy_unknown else ("diff" if drift else "match")
    return scrub({
        "section": section, "status": status, "matched": matched,
        "snapshot_count": len(snap_idx), "legacy_count": len(leg_idx),
        "only_in_snapshot": only_in_snapshot, "only_in_legacy": only_in_legacy,
        "value_diffs": value_diffs, "snapshot_unknown": snap_unknown,
        "legacy_unknown": legacy_unknown, "duplicates": {"snapshot": s_dup, "legacy": l_dup},
    })
