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

RunnerFn = Callable[
    [Sequence[str], float, int, Optional[Mapping[str, str]]],
    Tuple[Optional[int], str, Optional[str]],
]


def now_utc() -> datetime:
    """Return current UTC datetime."""
    return datetime.now(timezone.utc)


def iso(dt: Optional[datetime]) -> Optional[str]:
    """Format a datetime as UTC ISO-8601 seconds string, or None."""
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def parse_time(s: Any) -> Optional[datetime]:
    """Parse an ISO-like timestamp into UTC datetime; reject pre-2000 or invalid."""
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
    """Return a deterministic 6-hex-char digest over pipe-joined parts."""
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:6]


def scrub(v: Any) -> Any:
    """Replace any email-shaped substring in string values as a final safeguard."""
    if isinstance(v, str):
        return EMAIL_RE.sub("[redacted]", v)
    if isinstance(v, dict):
        return {k: scrub(x) for k, x in v.items()}
    if isinstance(v, list):
        return [scrub(x) for x in v]
    return v


def _redact(text: str) -> str:
    return EMAIL_RE.sub("[redacted]", text)


def row(
    channel: Any, account: Any, window: Any, remaining: Any, resets_at: Any,
    held: Any, read_at: Any, origin: Any, **extra: Any,
) -> Dict[str, Any]:
    """Construct a normalized measured quota row."""
    body = {
        "channel": channel, "account": account, "window": window, "remaining": remaining,
        "resets_at": resets_at, "held": held, "read_at": read_at, "source": "measured", "origin": origin,
    }
    body.update(extra)
    return body


def unknown_row(
    origin: Any, channel: Any, reason: Any, *, read_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Construct a normalized unknown quota row for failed/unreadable sources."""
    return row(
        channel, None, None, None, None, None,
        read_at if read_at is not None else iso(now_utc()), origin,
        source="unknown", error=reason,
    )


def load_json(text: str) -> Any:
    """Parse JSON text or raise RuntimeError on invalid JSON."""
    try:
        return json.loads(text)
    except ValueError:
        raise RuntimeError("corrupt JSON") from None


def _finite(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    num = float(val)
    if num != num or num == float("inf") or num == float("-inf"):
        return None
    return num


def parse_balance(s: Any) -> Optional[float]:
    """Parse a numeric or currency-formatted balance; 0/0.0 is preserved, None/bool/NaN/Inf -> None."""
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
    if val is True or (type(val) is int and val == 1):
        return True
    return isinstance(val, str) and val.strip().lower() in ("true", "yes", "1")


def _quota_row_unhealthy(entry: Mapping[str, Any]) -> bool:
    """Revoked, unhealthy, needs-sign-in, or a non-ok error/status fails closed."""
    blobs: List[Mapping[str, Any]] = [entry]
    windows = entry.get("windows")
    if isinstance(windows, list):
        blobs.extend(item for item in windows if isinstance(item, dict))
    healthy = {"ok", "active", "healthy"}
    for obj in blobs:
        seen: Dict[str, Any] = {}
        for key, val in obj.items():
            seen.setdefault(str(key).lower().replace("-", "").replace("_", ""), val)
        if any(_flag_true(seen[name]) for name in ("revoked", "unhealthy", "needssignin") if name in seen):
            return True
        if "status" in seen and (
            not isinstance(seen["status"], str) or seen["status"].strip().lower() not in healthy
        ):
            return True
        if "error" in seen:
            err = seen["error"]
            text = err.strip().lower() if isinstance(err, str) else None
            bad_text = text is not None and text not in ("", "ok", "none")
            bad_other = text is None and err not in (None, False, 0)
            if bad_text or bad_other:
                return True
    return False


def _mark_unhealthy(extra: Dict[str, Any], entry: Mapping[str, Any]) -> Dict[str, Any]:
    if _quota_row_unhealthy(entry):
        extra["unhealthy"] = True
    return extra


def _append_measured(
    rows: List[Dict[str, Any]], ch: Any, acct: Any, window: Any, remaining: Any,
    resets: Any, held: Any, read_at: Any, origin: str, entry: Mapping[str, Any],
    expired: bool, extra: Dict[str, Any],
) -> None:
    payload = _mark_unhealthy(extra, entry)
    if expired:
        payload["held_why"] = "until"
    rows.append(row(ch, acct, window, remaining, resets, held, read_at, origin, **payload))


def norm_quota(
    entries: Any, origin: str, *, channel_of: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Normalize gateway quota JSON entries into measured quota rows."""
    if not isinstance(entries, list):
        raise RuntimeError("JSON payload is not a list")
    ch_map = channel_of or {}
    rows: List[Dict[str, Any]] = []
    seen: Dict[Tuple[str, Any], int] = {}
    ref_now = now if now is not None else now_utc()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        prov = str(entry.get("provider") or "?")
        ch = ch_map.get(prov, prov)
        ident = entry.get("user")
        if not ident:
            name = entry.get("name")
            n = seen.get((prov, name), 0)
            seen[(prov, name)] = n + 1
            ident = "%s#%d" % (name, n)
        acct = code(prov, ident)
        until = parse_time(entry.get("until"))
        expired = bool(until and until < ref_now)
        read_at = iso(parse_time(entry.get("readAt")))
        if entry.get("kind") == "balance":
            bal = parse_balance(entry.get("balance"))
            _append_measured(
                rows, ch, acct, "balance", None, None,
                bool(expired or (bal is not None and bal <= 0)),
                read_at, origin, entry, expired, {"balance": bal, "kind": "balance"},
            )
            continue
        raw_windows = entry.get("windows")
        if raw_windows is None or isinstance(raw_windows, list):
            seq, keep_empty = raw_windows or [], True
        else:
            seq, keep_empty = raw_windows, False
        produced = 0
        for window in seq:
            if not isinstance(window, dict):
                continue
            rem = window.get("remaining")
            ratio = (
                round(float(rem) / 100, 4)
                if isinstance(rem, (int, float)) and not isinstance(rem, bool) else None
            )
            _append_measured(
                rows, ch, acct, str(window.get("name") or "?"), ratio,
                iso(parse_time(window.get("resetsAt"))),
                bool(expired or (ratio is not None and ratio <= 0)),
                read_at, origin, entry, expired, {"kind": "subscription"},
            )
            produced += 1
        if keep_empty and produced == 0:
            _append_measured(
                rows, ch, acct, None, None, None, bool(expired),
                read_at, origin, entry, expired, {"kind": "subscription"},
            )
    return rows


def _agy_account_token(value: Any) -> Optional[str]:
    if type(value) is str and value != "unknown" and strict_reading_token(value):
        return value
    return None


def _agy_lane_account(config_dir: Path) -> Tuple[Optional[str], Optional[str]]:
    """One shared agy account_ref from lanes.json, or an error when it is not unique."""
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


def norm_agy_usage(doc: Any, *, origin: str, read_at: str, account: str) -> List[Dict[str, Any]]:
    """Normalize `agy -p /usage --output-format json` into subscription rows."""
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
            rows.append(row(
                "agy", account, "%s/" % gname, None, None, False, read_at, origin, kind="subscription",
            ))
            continue
        for bucket in seq:
            num = _finite(bucket.get("remaining_fraction"))
            rem = None if num is None else round(num, 4)
            reset = bucket.get("reset_time")
            rows.append(row(
                "agy", account, "%s/%s" % (gname, bucket.get("window")), rem,
                reset if isinstance(reset, str) else None,
                rem is not None and rem <= 0, read_at, origin, kind="subscription",
            ))
    return rows


def parse_models(
    text: str, *, gateways: Iterable[str] = (), not_providers: Iterable[str] = DEFAULT_NOT_PROVIDERS,
) -> List[Dict[str, str]]:
    """Parse two-space indented gateway model lines into provider/model dicts.

    Strips any configured gateway prefix from `<gateway>/<provider>/<model>` lines
    and skips non-provider routing prefixes (default: `group`, `auto`).
    """
    gateway_set, blocked = set(gateways), set(not_providers)
    out: List[Dict[str, str]] = []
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


def parse_usage(text: str) -> List[Dict[str, Any]]:
    """Parse gateway usage CSV text into normalized usage rows."""
    if not isinstance(text, str) or "\x00" in text:
        raise RuntimeError("malformed usage CSV")
    try:
        reader = csv.DictReader(io.StringIO(text), strict=True)
        names = reader.fieldnames
        if not names or "provider" not in names or "time" not in names:
            raise RuntimeError("usage CSV missing required header")
        out: List[Dict[str, Any]] = []
        for rec in reader:
            stamp = parse_time(rec.get("time"))
            if not stamp:
                continue
            try:
                cost = float(rec.get("cost_usd") or 0)
            except ValueError:
                cost = 0.0
            out.append({
                "id": code(rec.get("request_id") or "", rec.get("time"), rec.get("model")),
                "t": iso(stamp),
                "p": rec.get("provider") or "?",
                "m": rec.get("model") or "?",
                "rp": (rec.get("requested_model") or "").split("/", 1)[0],
                "ok": rec.get("status") == "200" and rec.get("error") == "false",
                "c": round(cost, 6),
                "auto": rec.get("swapped") == "true" or rec.get("handed_on") == "true",
            })
    except csv.Error as exc:
        raise RuntimeError("malformed usage CSV") from exc
    return out


def usage_stats(usage_rows: Sequence[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Aggregate per-provider call count, cost, failure count, and last_ok timestamp."""
    st: Dict[str, Dict[str, Any]] = {}
    for rec in usage_rows:
        bucket = st.setdefault(rec["p"], {"calls": 0, "cost": 0.0, "fail": 0, "last_ok": None})
        bucket["calls"] += 1
        bucket["cost"] += rec["c"]
        if rec["ok"]:
            bucket["last_ok"] = max(bucket["last_ok"] or "", rec["t"])
        else:
            bucket["fail"] += 1
    return st


def _is_valid_timeout(value: Any) -> bool:
    return (
        not isinstance(value, bool) and isinstance(value, (int, float))
        and math.isfinite(value) and 0 < float(value) <= MAX_TIMEOUT_S
    )


def _is_valid_max_output_bytes(value: Any) -> bool:
    return type(value) is int and 1 <= value <= MAX_OUTPUT_BYTES_LIMIT


def _is_valid_window(value: Any) -> bool:
    return type(value) is str and bool(_WINDOW_RE.fullmatch(value))


def _is_valid_label(value: Any) -> bool:
    return type(value) is str and bool(_SAFE_LABEL_RE.fullmatch(value))


def _has_disallowed_arg_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _strict_text(value: Any) -> bool:
    return (
        type(value) is str and bool(value) and value == value.strip()
        and not _has_disallowed_arg_chars(value)
    )


def validate_gateway_argv(raw: Any) -> Tuple[Optional[Tuple[str, ...]], Optional[str]]:
    """Validate configured gateway command (single path or argv list), fail-closed."""
    if raw is None:
        return None, "missing_gateway_cmd"
    if isinstance(raw, str):
        items: Sequence[Any] = (raw,)
    elif isinstance(raw, (list, tuple)) and not isinstance(raw, (bytes, bytearray)):
        items = raw
    else:
        return None, "invalid_gateway_cmd"
    if not items or not keyallow._is_strict_command(items[0]):
        return None, "invalid_gateway_cmd"
    out = [items[0]]
    for tok in items[1:]:
        if type(tok) is not str or not tok or _has_disallowed_arg_chars(tok):
            return None, "invalid_gateway_cmd"
        out.append(tok)
    return tuple(out), None


def _validate_str_list(raw: Any) -> Optional[Tuple[str, ...]]:
    if not isinstance(raw, (list, tuple)):
        return None
    out: List[str] = []
    for item in raw:
        if not _strict_text(item):
            return None
        out.append(item)
    return tuple(out)


def _validate_str_mapping(raw: Any) -> Optional[Dict[str, str]]:
    if type(raw) is not dict:
        return None
    out: Dict[str, str] = {}
    for key, val in raw.items():
        if not _strict_text(key) or not _strict_text(val):
            return None
        out[key] = val
    return out


def _present(doc: Mapping[str, Any], key: str, default: Any, parse: Callable[[Any], Any], error: str):
    if key not in doc:
        return default, None
    parsed = parse(doc[key])
    if parsed is None:
        return None, error
    return parsed, None


def _when(check: Callable[[Any], bool], coerce: Optional[Callable[[Any], Any]] = None) -> Callable[[Any], Any]:
    def parse(raw: Any) -> Any:
        if not check(raw):
            return None
        return raw if coerce is None else coerce(raw)
    return parse


def load_gateway_snapshot_config(
    config_dir: Optional[Union[str, Path]] = None, env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Load gateway snapshot settings from WORKRO_CONFIG_DIR/config.json (fail-closed)."""
    cfg_path = resolve_config_dir(config_dir=config_dir, env=env) / "config.json"
    try:
        doc = read_config_object(cfg_path)
    except ConfigFileError as exc:
        if exc.kind == "missing":
            return None, "missing_gateway_config"
        if exc.kind == "config_dir_invalid":
            try:
                os.lstat(cfg_path)
            except FileNotFoundError:
                return None, "missing_gateway_config"
            except OSError:
                pass
        return None, "invalid_gateway_config"

    if "gateway_argv" in doc:
        argv, argv_err = validate_gateway_argv(doc["gateway_argv"])
    elif "gateway_cmd" in doc:
        argv, argv_err = validate_gateway_argv(doc["gateway_cmd"])
    else:
        return None, "missing_gateway_cmd"
    if argv_err or argv is None:
        return None, argv_err or "invalid_gateway_cmd"

    gateways: Tuple[str, ...] = ()
    if "gateway_gateways" in doc:
        parsed_gw = _validate_str_list(doc["gateway_gateways"])
        if parsed_gw is None:
            return None, "invalid_gateway_gateways"
        gateways = parsed_gw
    elif "gateway_prefix" in doc and doc["gateway_prefix"] is not None:
        prefix = doc["gateway_prefix"]
        if not keyallow._is_strict_token(prefix):
            return None, "invalid_gateway_prefix"
        gateways = (prefix,)

    chosen: Dict[str, Any] = {}
    specs = (
        ("gateway_not_providers", "not_providers", tuple(sorted(DEFAULT_NOT_PROVIDERS)), _validate_str_list, "invalid_gateway_not_providers"),
        ("gateway_channel_of", "channel_of", {}, _validate_str_mapping, "invalid_gateway_channel_of"),
        ("gateway_subscription_providers", "subscription_providers", (), _validate_str_list, "invalid_gateway_subscription_providers"),
        ("gateway_usage_window", "window", DEFAULT_USAGE_WINDOW, _when(_is_valid_window), "invalid_usage_window"),
        ("gateway_origin", "origin", DEFAULT_ORIGIN, _when(_is_valid_label), "invalid_gateway_origin"),
        ("gateway_timeout_s", "timeout_s", DEFAULT_TIMEOUT_S, _when(_is_valid_timeout, float), "invalid_timeout"),
        ("gateway_max_output_bytes", "max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES, _when(_is_valid_max_output_bytes), "invalid_max_output_bytes"),
    )
    for key, dest, default, parse, error in specs:
        value, err = _present(doc, key, default, parse, error)
        if err:
            return None, err
        chosen[dest] = value

    agy_enabled = "agy_quota_argv" in doc
    agy_argv: Optional[Tuple[str, ...]] = None
    agy_error: Optional[str] = None
    agy_account: Optional[str] = None
    if agy_enabled:
        agy_argv, agy_error = validate_gateway_argv(doc["agy_quota_argv"])
        if "agy_quota_account" in doc:
            agy_account = _agy_account_token(doc["agy_quota_account"])
            if agy_account is None and not agy_error:
                agy_error = "invalid_agy_quota_account"
        else:
            agy_account, lane_err = _agy_lane_account(cfg_path.parent)
            if not agy_error:
                agy_error = lane_err or (None if agy_account else "agy_account_missing")

    return {
        "gateway_argv": argv,
        "agy_enabled": agy_enabled,
        "agy_argv": agy_argv,
        "agy_error": agy_error,
        "agy_account": agy_account,
        "gateways": gateways,
        "not_providers": chosen["not_providers"],
        "channel_of": chosen["channel_of"],
        "subscription_providers": chosen["subscription_providers"],
        "window": chosen["window"],
        "origin": chosen["origin"],
        "timeout_s": chosen["timeout_s"],
        "max_output_bytes": chosen["max_output_bytes"],
    }, None


def _os_error_label(exc: BaseException) -> str:
    if isinstance(exc, FileNotFoundError):
        return "command_not_found"
    if isinstance(exc, PermissionError):
        return "exec_failed"
    return "exec_error"


def _run_bounded(
    argv: Sequence[str], timeout_s: float, max_output_bytes: int,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[int], str, Optional[str]]:
    """Run argv directly (shell=False) with strict timeout and stdout byte cap."""
    proc_env = dict(env) if env is not None else None
    try:
        proc = subprocess.Popen(
            list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=proc_env, shell=False,
        )
    except OSError as exc:
        return None, "", _os_error_label(exc)

    assert proc.stdout is not None
    deadline = time.monotonic() + timeout_s
    buf = bytearray()
    sel = selectors.DefaultSelector()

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
    """Invoke a single gateway subcommand and validate exit status and output size."""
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


def _all_unknown_snapshot(read_at: Optional[str], origin: str, window: str, error: str) -> Dict[str, Any]:
    clean = _redact(error)
    return {
        "read_at": read_at,
        "origin": origin,
        "window": window,
        "status": "unknown",
        "quota": [unknown_row(origin, "*", clean, read_at=read_at)],
        "models": None,
        "usage": None,
        "sources": {name: _status("unknown", clean) for name in ("quota", "models", "usage")},
    }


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
    if err is None and out is not None:
        try:
            return parse(out), _status("ok", None)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, RuntimeError) else parse_err
            return _fail_section(reason, fail)
    return _fail_section(err or fetch_err, fail)


def collect_agy_quota(
    argv: Optional[Sequence[str]], *, origin: str, read_at: str, timeout_s: float,
    max_output_bytes: int, env: Optional[Mapping[str, str]], runner: RunnerFn,
    argv_error: Optional[str] = None, account: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Run a configured agy usage argv. Missing argv, timeout, or bad JSON stays unknown."""
    def unknown(reason: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        rows, src = _fail_section(reason, lambda clean: [unknown_row(origin, "agy", clean, read_at=read_at)])
        return rows, src

    checked, verr = validate_gateway_argv(argv)
    if not argv and not argv_error:
        return unknown("agy_argv_missing")
    if argv_error or verr or not checked:
        return unknown(argv_error or verr or "invalid_gateway_cmd")
    if _agy_account_token(account) is None:
        return unknown("agy_account_missing")
    out, err = _invoke_source(runner, list(checked), float(timeout_s), max_output_bytes, env)
    if err is not None or out is None:
        return unknown(err or "agy_fetch_failed")
    try:
        rows = norm_agy_usage(load_json(out), origin=origin, read_at=read_at, account=account or "")
    except RuntimeError as exc:
        return unknown(str(exc))
    except Exception:
        return unknown("agy_parse_error")
    return rows, _status("ok", None)


def fetch_snapshot(
    gateway_cmd: Optional[Union[str, Sequence[str]]] = None, *,
    window: Optional[str] = None, origin: Optional[str] = None,
    channel_of: Optional[Mapping[str, str]] = None, gateways: Optional[Iterable[str]] = None,
    not_providers: Optional[Iterable[str]] = None, timeout_s: Optional[float] = None,
    max_output_bytes: Optional[int] = None, config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None, runner: Optional[RunnerFn] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch a read-only gateway snapshot (quota, models, usage) with per-source error state.

    Unknown or failed sources are always reported with status="unknown" (and an
    explicit unknown row for quota, or None for models/usage), never as zero or enough.
    """
    ref_now = now if now is not None else now_utc()
    read_at = iso(ref_now)
    cfg: Dict[str, Any] = {}
    if gateway_cmd is None:
        loaded, cfg_err = load_gateway_snapshot_config(config_dir=config_dir, env=env)
        if cfg_err or loaded is None:
            return _reject_snapshot(read_at, origin, window, cfg_err or "invalid_gateway_config")
        cfg = loaded
        argv: Optional[Tuple[str, ...]] = cfg["gateway_argv"]
    else:
        argv, argv_err = validate_gateway_argv(gateway_cmd)
        if argv_err or argv is None:
            return _reject_snapshot(read_at, origin, window, argv_err or "invalid_gateway_cmd")

    eff_window = cfg.get("window", DEFAULT_USAGE_WINDOW) if window is None else window
    eff_origin = cfg.get("origin", DEFAULT_ORIGIN) if origin is None else origin
    eff_timeout = cfg.get("timeout_s", DEFAULT_TIMEOUT_S) if timeout_s is None else timeout_s
    eff_max_bytes = (
        cfg.get("max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES)
        if max_output_bytes is None else max_output_bytes
    )
    checks = (
        (_is_valid_label(eff_origin), DEFAULT_ORIGIN, DEFAULT_USAGE_WINDOW, "invalid_gateway_origin"),
        (_is_valid_window(eff_window), eff_origin, DEFAULT_USAGE_WINDOW, "invalid_usage_window"),
        (_is_valid_timeout(eff_timeout), eff_origin, eff_window, "invalid_timeout"),
        (_is_valid_max_output_bytes(eff_max_bytes), eff_origin, eff_window, "invalid_max_output_bytes"),
    )
    for ok, bad_origin, bad_window, err in checks:
        if not ok:
            return _reject_snapshot(read_at, bad_origin, bad_window, err)

    eff_channel_of: Mapping[str, str] = channel_of if channel_of is not None else cfg.get("channel_of", {})
    eff_gateways = tuple(gateways) if gateways is not None else tuple(cfg.get("gateways", ()))
    eff_not_providers = (
        tuple(not_providers) if not_providers is not None
        else tuple(cfg.get("not_providers", DEFAULT_NOT_PROVIDERS))
    )
    exec_fn: RunnerFn = runner if runner is not None else _run_bounded
    sources: Dict[str, Dict[str, Any]] = {}

    def quota_fail(clean: str) -> List[Dict[str, Any]]:
        return [unknown_row(eff_origin, "*", clean, read_at=read_at)]

    quota_data, sources["quota"] = _load_section(
        exec_fn, [*argv, "quota", "--json"], eff_timeout, eff_max_bytes, env,
        lambda text: norm_quota(load_json(text), eff_origin, channel_of=eff_channel_of, now=ref_now),
        "quota_fetch_failed", "quota_parse_error", quota_fail,
    )
    models_data, sources["models"] = _load_section(
        exec_fn, [*argv, "models"], eff_timeout, eff_max_bytes, env,
        lambda text: parse_models(text, gateways=eff_gateways, not_providers=eff_not_providers),
        "models_fetch_failed", "models_parse_error", None,
    )
    usage_data, sources["usage"] = _load_section(
        exec_fn, [*argv, "usage", "--csv", "--last", eff_window], eff_timeout, eff_max_bytes, env,
        parse_usage, "usage_fetch_failed", "usage_parse_error", None,
    )
    if cfg.get("agy_enabled"):
        agy_rows, sources["agy"] = collect_agy_quota(
            cfg.get("agy_argv"), origin="agy", read_at=read_at or "",
            timeout_s=float(eff_timeout), max_output_bytes=int(eff_max_bytes),
            env=env, runner=exec_fn, argv_error=cfg.get("agy_error"), account=cfg.get("agy_account"),
        )
        quota_data.extend(agy_rows)
    ok_count = sum(1 for src in sources.values() if src["status"] == "ok")
    if ok_count == len(sources):
        overall = "ok"
    elif ok_count == 0:
        overall = "unknown"
    else:
        overall = "partial"
    return scrub({
        "read_at": read_at, "origin": eff_origin, "window": eff_window, "status": overall,
        "quota": quota_data, "models": models_data, "usage": usage_data, "sources": sources,
    })


def _usage_unknown(subs: List[str]) -> Dict[str, Any]:
    return {
        "status": "unknown", "subscription_providers": subs, "by_provider": {},
        "subscription": None, "paid": None, "total": None, "zero_paid_calls": None,
    }


def _blank_roll() -> Dict[str, Any]:
    return {
        "calls": 0, "ok_calls": 0, "failed_calls": 0, "auto_calls": 0, "cost": 0.0, "seen": set(),
    }


def _bump(bucket: Dict[str, Any], cost: float, ok: bool, auto: bool) -> None:
    bucket["calls"] += 1
    bucket["cost"] += cost
    bucket["ok_calls" if ok else "failed_calls"] += 1
    if auto:
        bucket["auto_calls"] += 1


def _side(bucket: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "calls": bucket["calls"], "ok_calls": bucket["ok_calls"], "failed_calls": bucket["failed_calls"],
        "auto_calls": bucket["auto_calls"], "cost": round(bucket["cost"], 6),
        "providers": sorted(bucket["seen"]),
    }


def summarize_usage(
    usage_rows: Optional[Sequence[Mapping[str, Any]]], *,
    subscription_providers: Iterable[str] = (),
) -> Dict[str, Any]:
    """Summarize usage rows per provider and split paid vs subscription calls and cost.

    If usage_rows is None or malformed, returns status="unknown" with None totals
    (never reports unknown usage as zero paid calls).
    """
    sub_set: Set[str] = {str(p) for p in subscription_providers}
    subs = sorted(sub_set)
    if usage_rows is None or not isinstance(usage_rows, (list, tuple)):
        return _usage_unknown(subs)
    by_provider: Dict[str, Dict[str, Any]] = {}
    rolls = {"subscription": _blank_roll(), "paid": _blank_roll()}
    for item in usage_rows:
        if not isinstance(item, Mapping):
            return _usage_unknown(subs)
        prov = item.get("p")
        cost_val = item.get("c")
        if (
            type(prov) is not str or not prov or isinstance(cost_val, bool)
            or not isinstance(cost_val, (int, float)) or not math.isfinite(float(cost_val))
        ):
            return _usage_unknown(subs)
        cost = float(cost_val)
        is_ok, is_auto = bool(item.get("ok")), bool(item.get("auto"))
        ts = item.get("t") if isinstance(item.get("t"), str) else None
        billing = "subscription" if prov in sub_set else "paid"
        entry = by_provider.setdefault(prov, {
            "calls": 0, "ok_calls": 0, "failed_calls": 0, "auto_calls": 0,
            "cost": 0.0, "last_ok": None, "billing": billing,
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
    return scrub({
        "status": "ok",
        "subscription_providers": subs,
        "by_provider": ordered,
        "subscription": _side(sub),
        "paid": _side(paid),
        "total": {
            "calls": sub["calls"] + paid["calls"],
            "ok_calls": sub["ok_calls"] + paid["ok_calls"],
            "failed_calls": sub["failed_calls"] + paid["failed_calls"],
            "auto_calls": sub["auto_calls"] + paid["auto_calls"],
            "cost": round(sub["cost"] + paid["cost"], 6),
        },
        "zero_paid_calls": paid["calls"] == 0,
    })


def _sort_key_tuple(key: Tuple[Any, ...]) -> Tuple[Tuple[bool, str], ...]:
    return tuple((part is not None, "" if part is None else str(part)) for part in key)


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
        if channel_filter is not None:
            ch = item.get("channel")
            if ch not in channel_filter and ch != "*":
                continue
        if split_unknown and item.get("source") == "unknown":
            unknowns.append(dict(item))
            continue
        key = tuple(item.get(field) for field in fields)
        if key in indexed:
            duplicates.append({field: key[i] for i, field in enumerate(fields)})
            continue
        indexed[key] = dict(item)
    return indexed, unknowns, duplicates


def compare_with_legacy(
    snapshot: Mapping[str, Any], legacy_rows: Sequence[Mapping[str, Any]], *,
    section: str = "quota", ignore_fields: Iterable[str] = ("origin",),
    channels: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Compare a native gateway snapshot against legacy collector rows (shadow-only).

    Pure, CLI-free reconciliation report; performs no automatic action.
    Default compares quota rows keyed by `(channel, account, window)`.
    Also supports `section="models"` and `section="usage"`.
    """
    if section not in _SECTION_FIELDS:
        raise ValueError("section must be 'quota', 'models', or 'usage'")
    ignored = set(ignore_fields)
    channel_filter = {str(c) for c in channels} if channels is not None else None
    snap_unknown: List[Dict[str, Any]] = []
    legacy_unknown: List[Dict[str, Any]] = []
    if not isinstance(snapshot, Mapping):
        snap_unknown.append({"error": "invalid_snapshot"})
        snap_raw: Any = None
    else:
        snap_raw = snapshot.get(section)
        sources = snapshot.get("sources")
        src_state = sources.get(section) if isinstance(sources, Mapping) else None
        if isinstance(src_state, Mapping) and src_state.get("status") != "ok":
            snap_unknown.append({
                "source": section, "status": src_state.get("status"), "error": src_state.get("error"),
            })
        if (snap_raw is None or not isinstance(snap_raw, (list, tuple))) and not snap_unknown:
            snap_unknown.append({"source": section, "error": "missing_snapshot_rows"})
    if legacy_rows is None or not isinstance(legacy_rows, (list, tuple)):
        legacy_unknown.append({"source": section, "error": "invalid_legacy_rows"})
        leg_raw: Sequence[Mapping[str, Any]] = ()
    else:
        leg_raw = legacy_rows
    snap_seq: Sequence[Mapping[str, Any]] = snap_raw if isinstance(snap_raw, (list, tuple)) else ()
    fields = _SECTION_FIELDS[section]
    filt = channel_filter if section == "quota" else None
    split = section == "quota"
    snap_idx, s_unk, s_dup = _index_rows(snap_seq, fields, filt, split)
    leg_idx, l_unk, l_dup = _index_rows(leg_raw, fields, filt, split)
    snap_unknown.extend(s_unk)
    legacy_unknown.extend(l_unk)

    def key_fmt(key: Tuple[Any, ...]) -> Dict[str, Any]:
        return {field: key[i] for i, field in enumerate(fields)}

    only_in_snapshot: List[Dict[str, Any]] = []
    only_in_legacy: List[Dict[str, Any]] = []
    value_diffs: List[Dict[str, Any]] = []
    matched = 0
    for key in sorted(set(snap_idx) | set(leg_idx), key=_sort_key_tuple):
        if key in snap_idx and key not in leg_idx:
            only_in_snapshot.append({"key": key_fmt(key), "row": snap_idx[key]})
            continue
        if key in leg_idx and key not in snap_idx:
            only_in_legacy.append({"key": key_fmt(key), "row": leg_idx[key]})
            continue
        s_row, l_row = snap_idx[key], leg_idx[key]
        field_diffs: Dict[str, Dict[str, Any]] = {}
        for field in sorted((set(s_row) | set(l_row)) - ignored):
            s_val, l_val = s_row.get(field), l_row.get(field)
            if s_val != l_val or type(s_val) is not type(l_val):
                field_diffs[field] = {"snapshot": s_val, "legacy": l_val}
        if field_diffs:
            value_diffs.append({"key": key_fmt(key), "diffs": field_diffs})
        else:
            matched += 1
    if snap_unknown or legacy_unknown:
        status = "unknown"
    elif only_in_snapshot or only_in_legacy or value_diffs or s_dup or l_dup:
        status = "diff"
    else:
        status = "match"
    return scrub({
        "section": section, "status": status, "matched": matched,
        "snapshot_count": len(snap_idx), "legacy_count": len(leg_idx),
        "only_in_snapshot": only_in_snapshot, "only_in_legacy": only_in_legacy,
        "value_diffs": value_diffs, "snapshot_unknown": snap_unknown,
        "legacy_unknown": legacy_unknown, "duplicates": {"snapshot": s_dup, "legacy": l_dup},
    })
