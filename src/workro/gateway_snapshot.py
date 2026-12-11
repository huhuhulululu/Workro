"""Read-only gateway quota, model catalog, and usage snapshot module (shadow-only).

Extracts and thin-wraps the proven parsing logic from the legacy fleet capacity
collector without hard-coded hostnames, containers, accounts, or product names.
Not wired into Workro routing or dispatch; intended for read-only snapshots,
subscription-vs-paid usage verification, and shadow reconciliation.

Python 3.9+ stdlib only.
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
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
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

RunnerFn = Callable[
    [Sequence[str], float, int, Optional[Mapping[str, str]]],
    Tuple[Optional[int], str, Optional[str]],
]


# ---------- Ported parsing primitives ----------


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
        dt = datetime.fromisoformat(m.group(1) + "T" + m.group(2) + tz).astimezone(
            timezone.utc
        )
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


def row(
    channel: Any,
    account: Any,
    window: Any,
    remaining: Any,
    resets_at: Any,
    held: Any,
    read_at: Any,
    origin: Any,
    **extra: Any,
) -> Dict[str, Any]:
    """Construct a normalized measured quota row."""
    r: Dict[str, Any] = {
        "channel": channel,
        "account": account,
        "window": window,
        "remaining": remaining,
        "resets_at": resets_at,
        "held": held,
        "read_at": read_at,
        "source": "measured",
        "origin": origin,
    }
    r.update(extra)
    return r


def unknown_row(
    origin: Any,
    channel: Any,
    reason: Any,
    *,
    read_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Construct a normalized unknown quota row for failed/unreadable sources."""
    return {
        "channel": channel,
        "account": None,
        "window": None,
        "remaining": None,
        "resets_at": None,
        "held": None,
        "read_at": read_at if read_at is not None else iso(now_utc()),
        "source": "unknown",
        "origin": origin,
        "error": reason,
    }


def load_json(text: str) -> Any:
    """Parse JSON text or raise RuntimeError on invalid JSON."""
    try:
        return json.loads(text)
    except ValueError:
        raise RuntimeError("corrupt JSON") from None


def parse_balance(s: Any) -> Optional[float]:
    """Parse a numeric or currency-formatted balance; 0/0.0 is preserved, None/bool/NaN/Inf -> None."""
    if s is None or isinstance(s, bool):
        return None
    if isinstance(s, (int, float)):
        val = float(s)
        if val != val or val == float("inf") or val == float("-inf"):
            return None
        return val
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
            if (text is None and err not in (None, False, 0)) or (text is not None and text not in ("", "ok", "none")):
                return True
    return False


def _mark_unhealthy(extra: Dict[str, Any], entry: Mapping[str, Any]) -> Dict[str, Any]:
    if _quota_row_unhealthy(entry):
        extra["unhealthy"] = True
    return extra


def norm_quota(
    entries: Any,
    origin: str,
    *,
    channel_of: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Normalize gateway quota JSON entries into measured quota rows."""
    if not isinstance(entries, list):
        raise RuntimeError("JSON payload is not a list")
    ch_map = channel_of or {}
    rows: List[Dict[str, Any]] = []
    seen: Dict[Tuple[str, Any], int] = {}
    ref_now = now if now is not None else now_utc()
    for e in entries:
        if not isinstance(e, dict):
            continue
        prov = str(e.get("provider") or "?")
        ch = ch_map.get(prov, prov)
        ident = e.get("user")
        if not ident:
            n = seen.get((prov, e.get("name")), 0)
            seen[(prov, e.get("name"))] = n + 1
            ident = "%s#%d" % (e.get("name"), n)
        acct = code(prov, ident)
        until = parse_time(e.get("until"))
        expired = bool(until and until < ref_now)
        read_at = iso(parse_time(e.get("readAt")))
        if e.get("kind") == "balance":
            bal = parse_balance(e.get("balance"))
            extra = _mark_unhealthy({"balance": bal, "kind": "balance"}, e)
            if expired:
                extra["held_why"] = "until"
            rows.append(
                row(
                    ch,
                    acct,
                    "balance",
                    None,
                    None,
                    bool(expired or (bal is not None and bal <= 0)),
                    read_at,
                    origin,
                    **extra,
                )
            )
            continue
        raw_windows = e.get("windows")
        if raw_windows is None or isinstance(raw_windows, list):
            seq, keep_empty = raw_windows or [], True
        else:
            seq, keep_empty = raw_windows, False
        produced = 0
        for w in seq:
            if not isinstance(w, dict):
                continue
            rem = w.get("remaining")
            ratio = (
                round(float(rem) / 100, 4)
                if isinstance(rem, (int, float)) and not isinstance(rem, bool)
                else None
            )
            extra = _mark_unhealthy({"kind": "subscription"}, e)
            if expired:
                extra["held_why"] = "until"
            rows.append(
                row(
                    ch,
                    acct,
                    str(w.get("name") or "?"),
                    ratio,
                    iso(parse_time(w.get("resetsAt"))),
                    bool(expired or (ratio is not None and ratio <= 0)),
                    read_at,
                    origin,
                    **extra,
                )
            )
            produced += 1
        if keep_empty and produced == 0:
            extra = _mark_unhealthy({"kind": "subscription"}, e)
            if expired:
                extra["held_why"] = "until"
            rows.append(
                row(
                    ch,
                    acct,
                    None,
                    None,
                    None,
                    bool(expired),
                    read_at,
                    origin,
                    **extra,
                )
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
        acct = account
        if not seq:
            rows.append(row("agy", acct, "%s/" % gname, None, None, False, read_at, origin, kind="subscription"))
            continue
        for bucket in seq:
            frac = bucket.get("remaining_fraction")
            rem = None
            if not isinstance(frac, bool) and isinstance(frac, (int, float)):
                num = float(frac)
                if num == num and num != float("inf") and num != float("-inf"):
                    rem = round(num, 4)
            reset = bucket.get("reset_time")
            rows.append(row(
                "agy", acct, "%s/%s" % (gname, bucket.get("window")), rem,
                reset if isinstance(reset, str) else None,
                rem is not None and rem <= 0, read_at, origin, kind="subscription",
            ))
    return rows


def parse_models(
    text: str,
    *,
    gateways: Iterable[str] = (),
    not_providers: Iterable[str] = DEFAULT_NOT_PROVIDERS,
) -> List[Dict[str, str]]:
    """Parse two-space indented gateway model lines into provider/model dicts.

    Strips any configured gateway prefix from `<gateway>/<provider>/<model>` lines
    and skips non-provider routing prefixes (default: `group`, `auto`).
    """
    gateway_set = set(gateways)
    not_provider_set = set(not_providers)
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
        if prov in not_provider_set or prov in gateway_set:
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
        fieldnames = reader.fieldnames
        if not fieldnames or "provider" not in fieldnames or "time" not in fieldnames:
            raise RuntimeError("usage CSV missing required header")
        out: List[Dict[str, Any]] = []
        for r in reader:
            t = parse_time(r.get("time"))
            if not t:
                continue
            try:
                cost = float(r.get("cost_usd") or 0)
            except ValueError:
                cost = 0.0
            out.append(
                {
                    "id": code(r.get("request_id") or "", r.get("time"), r.get("model")),
                    "t": iso(t),
                    "p": r.get("provider") or "?",
                    "m": r.get("model") or "?",
                    "rp": (r.get("requested_model") or "").split("/", 1)[0],
                    "ok": r.get("status") == "200" and r.get("error") == "false",
                    "c": round(cost, 6),
                    "auto": r.get("swapped") == "true" or r.get("handed_on") == "true",
                }
            )
    except csv.Error as exc:
        raise RuntimeError("malformed usage CSV") from exc
    return out


def usage_stats(usage_rows: Sequence[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Aggregate per-provider call count, cost, failure count, and last_ok timestamp."""
    st: Dict[str, Dict[str, Any]] = {}
    for r in usage_rows:
        s = st.setdefault(r["p"], {"calls": 0, "cost": 0.0, "fail": 0, "last_ok": None})
        s["calls"] += 1
        s["cost"] += r["c"]
        if r["ok"]:
            s["last_ok"] = max(s["last_ok"] or "", r["t"])
        else:
            s["fail"] += 1
    return st


# ---------- Config validation & loading ----------


def _is_valid_timeout(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and 0 < float(value) <= MAX_TIMEOUT_S
    )


def _is_valid_max_output_bytes(value: Any) -> bool:
    return (
        type(value) is int
        and 1 <= value <= MAX_OUTPUT_BYTES_LIMIT
    )


def _is_valid_window(value: Any) -> bool:
    return type(value) is str and bool(_WINDOW_RE.fullmatch(value))


def _is_valid_label(value: Any) -> bool:
    return type(value) is str and bool(_SAFE_LABEL_RE.fullmatch(value))


def _has_disallowed_arg_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def validate_gateway_argv(
    raw: Any,
) -> Tuple[Optional[Tuple[str, ...]], Optional[str]]:
    """Validate configured gateway command (single path or argv list), fail-closed."""
    if raw is None:
        return None, "missing_gateway_cmd"
    if isinstance(raw, str):
        items: Sequence[Any] = (raw,)
    elif isinstance(raw, (list, tuple)) and not isinstance(raw, (bytes, bytearray)):
        items = raw
    else:
        return None, "invalid_gateway_cmd"
    if not items:
        return None, "invalid_gateway_cmd"
    cmd = items[0]
    if not keyallow._is_strict_command(cmd):
        return None, "invalid_gateway_cmd"
    out: List[str] = [cmd]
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
        if type(item) is not str or not item or item != item.strip() or _has_disallowed_arg_chars(item):
            return None
        out.append(item)
    return tuple(out)


def _validate_str_mapping(raw: Any) -> Optional[Dict[str, str]]:
    if type(raw) is not dict:
        return None
    out: Dict[str, str] = {}
    for k, v in raw.items():
        if (
            type(k) is not str
            or not k
            or k != k.strip()
            or _has_disallowed_arg_chars(k)
            or type(v) is not str
            or not v
            or v != v.strip()
            or _has_disallowed_arg_chars(v)
        ):
            return None
        out[k] = v
    return out


def load_gateway_snapshot_config(
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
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

    not_providers: Tuple[str, ...] = tuple(sorted(DEFAULT_NOT_PROVIDERS))
    if "gateway_not_providers" in doc:
        parsed_np = _validate_str_list(doc["gateway_not_providers"])
        if parsed_np is None:
            return None, "invalid_gateway_not_providers"
        not_providers = parsed_np

    channel_of: Dict[str, str] = {}
    if "gateway_channel_of" in doc:
        parsed_ch = _validate_str_mapping(doc["gateway_channel_of"])
        if parsed_ch is None:
            return None, "invalid_gateway_channel_of"
        channel_of = parsed_ch

    subscription_providers: Tuple[str, ...] = ()
    if "gateway_subscription_providers" in doc:
        parsed_sub = _validate_str_list(doc["gateway_subscription_providers"])
        if parsed_sub is None:
            return None, "invalid_gateway_subscription_providers"
        subscription_providers = parsed_sub

    window = DEFAULT_USAGE_WINDOW
    if "gateway_usage_window" in doc:
        raw_win = doc["gateway_usage_window"]
        if not _is_valid_window(raw_win):
            return None, "invalid_usage_window"
        window = raw_win

    origin = DEFAULT_ORIGIN
    if "gateway_origin" in doc:
        raw_orig = doc["gateway_origin"]
        if not _is_valid_label(raw_orig):
            return None, "invalid_gateway_origin"
        origin = raw_orig

    timeout_s = DEFAULT_TIMEOUT_S
    if "gateway_timeout_s" in doc:
        raw_to = doc["gateway_timeout_s"]
        if not _is_valid_timeout(raw_to):
            return None, "invalid_timeout"
        timeout_s = float(raw_to)

    max_output_bytes = DEFAULT_MAX_OUTPUT_BYTES
    if "gateway_max_output_bytes" in doc:
        raw_max = doc["gateway_max_output_bytes"]
        if not _is_valid_max_output_bytes(raw_max):
            return None, "invalid_max_output_bytes"
        max_output_bytes = raw_max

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
        "not_providers": not_providers,
        "channel_of": channel_of,
        "subscription_providers": subscription_providers,
        "window": window,
        "origin": origin,
        "timeout_s": timeout_s,
        "max_output_bytes": max_output_bytes,
    }, None


# ---------- Fetch layer (no shell, bounded output, timeout) ----------


def _run_bounded(
    argv: Sequence[str],
    timeout_s: float,
    max_output_bytes: int,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[int], str, Optional[str]]:
    """Run argv directly (shell=False) with strict timeout and stdout byte cap."""
    proc_env = dict(env) if env is not None else None
    try:
        proc = subprocess.Popen(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=proc_env,
            shell=False,
        )
    except FileNotFoundError:
        return None, "", "command_not_found"
    except PermissionError:
        return None, "", "exec_failed"
    except OSError:
        return None, "", "exec_error"

    assert proc.stdout is not None
    deadline = time.monotonic() + timeout_s
    buf = bytearray()
    sel = selectors.DefaultSelector()
    try:
        sel.register(proc.stdout, selectors.EVENT_READ)
        fd = proc.stdout.fileno()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not sel.select(remaining):
                proc.kill()
                proc.wait()
                return None, "", "timeout"
            chunk = os.read(fd, min(8192, max_output_bytes - len(buf) + 1))
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_output_bytes:
                proc.kill()
                proc.wait()
                return None, "", "output_too_large"
        try:
            rc = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            return None, "", "timeout"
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
    exec_fn: RunnerFn,
    argv: Sequence[str],
    timeout_s: float,
    max_output_bytes: int,
    env: Optional[Mapping[str, str]],
) -> Tuple[Optional[str], Optional[str]]:
    """Invoke a single gateway subcommand and validate exit status and output size."""
    try:
        result = exec_fn(argv, timeout_s, max_output_bytes, env)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except FileNotFoundError:
        return None, "command_not_found"
    except PermissionError:
        return None, "exec_failed"
    except OSError:
        return None, "exec_error"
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


def _all_unknown_snapshot(
    read_at: Optional[str],
    origin: str,
    window: str,
    error: str,
) -> Dict[str, Any]:
    clean_err = EMAIL_RE.sub("[redacted]", error)
    return {
        "read_at": read_at,
        "origin": origin,
        "window": window,
        "status": "unknown",
        "quota": [unknown_row(origin, "*", clean_err, read_at=read_at)],
        "models": None,
        "usage": None,
        "sources": {
            "quota": {"status": "unknown", "error": clean_err},
            "models": {"status": "unknown", "error": clean_err},
            "usage": {"status": "unknown", "error": clean_err},
        },
    }


def collect_agy_quota(
    argv: Optional[Sequence[str]],
    *,
    origin: str,
    read_at: str,
    timeout_s: float,
    max_output_bytes: int,
    env: Optional[Mapping[str, str]],
    runner: RunnerFn,
    argv_error: Optional[str] = None,
    account: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Run a configured agy usage argv. Missing argv, timeout, or bad JSON stays unknown."""
    def unknown(reason: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        clean = EMAIL_RE.sub("[redacted]", reason)
        return [unknown_row(origin, "agy", clean, read_at=read_at)], {"status": "unknown", "error": clean}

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
        return norm_agy_usage(load_json(out), origin=origin, read_at=read_at, account=account or ""), {
            "status": "ok", "error": None,
        }
    except RuntimeError as exc:
        return unknown(str(exc))
    except Exception:
        return unknown("agy_parse_error")


def fetch_snapshot(
    gateway_cmd: Optional[Union[str, Sequence[str]]] = None,
    *,
    window: Optional[str] = None,
    origin: Optional[str] = None,
    channel_of: Optional[Mapping[str, str]] = None,
    gateways: Optional[Iterable[str]] = None,
    not_providers: Optional[Iterable[str]] = None,
    timeout_s: Optional[float] = None,
    max_output_bytes: Optional[int] = None,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    runner: Optional[RunnerFn] = None,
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
            eff_origin = origin if _is_valid_label(origin) else DEFAULT_ORIGIN
            eff_window = window if _is_valid_window(window) else DEFAULT_USAGE_WINDOW
            return _all_unknown_snapshot(read_at, eff_origin, eff_window, cfg_err or "invalid_gateway_config")
        cfg = loaded
        argv: Optional[Tuple[str, ...]] = cfg["gateway_argv"]
    else:
        argv, argv_err = validate_gateway_argv(gateway_cmd)
        if argv_err or argv is None:
            eff_origin = origin if _is_valid_label(origin) else DEFAULT_ORIGIN
            eff_window = window if _is_valid_window(window) else DEFAULT_USAGE_WINDOW
            return _all_unknown_snapshot(read_at, eff_origin, eff_window, argv_err or "invalid_gateway_cmd")

    eff_window = window if window is not None else cfg.get("window", DEFAULT_USAGE_WINDOW)
    eff_origin = origin if origin is not None else cfg.get("origin", DEFAULT_ORIGIN)
    eff_timeout = timeout_s if timeout_s is not None else cfg.get("timeout_s", DEFAULT_TIMEOUT_S)
    eff_max_bytes = (
        max_output_bytes
        if max_output_bytes is not None
        else cfg.get("max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES)
    )

    if not _is_valid_label(eff_origin):
        return _all_unknown_snapshot(read_at, DEFAULT_ORIGIN, DEFAULT_USAGE_WINDOW, "invalid_gateway_origin")
    if not _is_valid_window(eff_window):
        return _all_unknown_snapshot(read_at, eff_origin, DEFAULT_USAGE_WINDOW, "invalid_usage_window")
    if not _is_valid_timeout(eff_timeout):
        return _all_unknown_snapshot(read_at, eff_origin, eff_window, "invalid_timeout")
    if not _is_valid_max_output_bytes(eff_max_bytes):
        return _all_unknown_snapshot(read_at, eff_origin, eff_window, "invalid_max_output_bytes")

    eff_channel_of: Mapping[str, str] = (
        channel_of if channel_of is not None else cfg.get("channel_of", {})
    )
    eff_gateways: Tuple[str, ...] = (
        tuple(gateways) if gateways is not None else tuple(cfg.get("gateways", ()))
    )
    eff_not_providers: Tuple[str, ...] = (
        tuple(not_providers)
        if not_providers is not None
        else tuple(cfg.get("not_providers", DEFAULT_NOT_PROVIDERS))
    )

    exec_fn: RunnerFn = runner if runner is not None else _run_bounded
    sources: Dict[str, Dict[str, Any]] = {}

    # 1. quota
    q_out, q_err = _invoke_source(
        exec_fn, [*argv, "quota", "--json"], float(eff_timeout), eff_max_bytes, env
    )
    if q_err is not None or q_out is None:
        clean = EMAIL_RE.sub("[redacted]", q_err or "quota_fetch_failed")
        quota_data: List[Dict[str, Any]] = [unknown_row(eff_origin, "*", clean, read_at=read_at)]
        sources["quota"] = {"status": "unknown", "error": clean}
    else:
        try:
            quota_data = norm_quota(
                load_json(q_out), eff_origin, channel_of=eff_channel_of, now=ref_now
            )
            sources["quota"] = {"status": "ok", "error": None}
        except Exception as exc:
            msg = str(exc) if isinstance(exc, RuntimeError) else "quota_parse_error"
            clean = EMAIL_RE.sub("[redacted]", msg)
            quota_data = [unknown_row(eff_origin, "*", clean, read_at=read_at)]
            sources["quota"] = {"status": "unknown", "error": clean}

    # 2. models
    m_out, m_err = _invoke_source(
        exec_fn, [*argv, "models"], float(eff_timeout), eff_max_bytes, env
    )
    if m_err is not None or m_out is None:
        clean = EMAIL_RE.sub("[redacted]", m_err or "models_fetch_failed")
        models_data: Optional[List[Dict[str, str]]] = None
        sources["models"] = {"status": "unknown", "error": clean}
    else:
        try:
            models_data = parse_models(
                m_out, gateways=eff_gateways, not_providers=eff_not_providers
            )
            sources["models"] = {"status": "ok", "error": None}
        except Exception as exc:
            msg = str(exc) if isinstance(exc, RuntimeError) else "models_parse_error"
            clean = EMAIL_RE.sub("[redacted]", msg)
            models_data = None
            sources["models"] = {"status": "unknown", "error": clean}

    # 3. usage
    u_out, u_err = _invoke_source(
        exec_fn,
        [*argv, "usage", "--csv", "--last", eff_window],
        float(eff_timeout),
        eff_max_bytes,
        env,
    )
    if u_err is not None or u_out is None:
        clean = EMAIL_RE.sub("[redacted]", u_err or "usage_fetch_failed")
        usage_data: Optional[List[Dict[str, Any]]] = None
        sources["usage"] = {"status": "unknown", "error": clean}
    else:
        try:
            usage_data = parse_usage(u_out)
            sources["usage"] = {"status": "ok", "error": None}
        except Exception as exc:
            msg = str(exc) if isinstance(exc, RuntimeError) else "usage_parse_error"
            clean = EMAIL_RE.sub("[redacted]", msg)
            usage_data = None
            sources["usage"] = {"status": "unknown", "error": clean}

    if cfg.get("agy_enabled"):
        agy_rows, agy_src = collect_agy_quota(
            cfg.get("agy_argv"), origin="agy", read_at=read_at or "",
            timeout_s=float(eff_timeout), max_output_bytes=int(eff_max_bytes),
            env=env, runner=exec_fn, argv_error=cfg.get("agy_error"),
            account=cfg.get("agy_account"),
        )
        quota_data.extend(agy_rows)
        sources["agy"] = agy_src

    ok_count = sum(1 for s in sources.values() if s["status"] == "ok")
    if ok_count == len(sources):
        overall_status = "ok"
    elif ok_count == 0:
        overall_status = "unknown"
    else:
        overall_status = "partial"

    snapshot: Dict[str, Any] = {
        "read_at": read_at,
        "origin": eff_origin,
        "window": eff_window,
        "status": overall_status,
        "quota": quota_data,
        "models": models_data,
        "usage": usage_data,
        "sources": sources,
    }
    return scrub(snapshot)


# ---------- Pure usage summary ----------


def summarize_usage(
    usage_rows: Optional[Sequence[Mapping[str, Any]]],
    *,
    subscription_providers: Iterable[str] = (),
) -> Dict[str, Any]:
    """Summarize usage rows per provider and split paid vs subscription calls and cost.

    If usage_rows is None or malformed, returns status="unknown" with None totals
    (never reports unknown usage as zero paid calls).
    """
    sub_set: Set[str] = {str(p) for p in subscription_providers}
    sorted_subs = sorted(sub_set)

    if usage_rows is None or not isinstance(usage_rows, (list, tuple)):
        return {
            "status": "unknown",
            "subscription_providers": sorted_subs,
            "by_provider": {},
            "subscription": None,
            "paid": None,
            "total": None,
            "zero_paid_calls": None,
        }

    by_provider: Dict[str, Dict[str, Any]] = {}
    sub_calls = sub_ok = sub_fail = sub_auto = 0
    sub_cost = 0.0
    sub_seen: Set[str] = set()

    paid_calls = paid_ok = paid_fail = paid_auto = 0
    paid_cost = 0.0
    paid_seen: Set[str] = set()

    for item in usage_rows:
        if not isinstance(item, Mapping):
            return {
                "status": "unknown",
                "subscription_providers": sorted_subs,
                "by_provider": {},
                "subscription": None,
                "paid": None,
                "total": None,
                "zero_paid_calls": None,
            }
        prov = item.get("p")
        cost_val = item.get("c")
        if (
            type(prov) is not str
            or not prov
            or isinstance(cost_val, bool)
            or not isinstance(cost_val, (int, float))
            or not math.isfinite(float(cost_val))
        ):
            return {
                "status": "unknown",
                "subscription_providers": sorted_subs,
                "by_provider": {},
                "subscription": None,
                "paid": None,
                "total": None,
                "zero_paid_calls": None,
            }

        cost = float(cost_val)
        is_ok = bool(item.get("ok"))
        is_auto = bool(item.get("auto"))
        ts = item.get("t") if isinstance(item.get("t"), str) else None
        is_sub = prov in sub_set
        billing = "subscription" if is_sub else "paid"

        entry = by_provider.setdefault(
            prov,
            {
                "calls": 0,
                "ok_calls": 0,
                "failed_calls": 0,
                "auto_calls": 0,
                "cost": 0.0,
                "last_ok": None,
                "billing": billing,
            },
        )
        entry["calls"] += 1
        entry["cost"] += cost
        if is_ok:
            entry["ok_calls"] += 1
            if ts is not None:
                entry["last_ok"] = max(entry["last_ok"] or "", ts)
        else:
            entry["failed_calls"] += 1
        if is_auto:
            entry["auto_calls"] += 1

        if is_sub:
            sub_calls += 1
            sub_cost += cost
            sub_seen.add(prov)
            if is_ok:
                sub_ok += 1
            else:
                sub_fail += 1
            if is_auto:
                sub_auto += 1
        else:
            paid_calls += 1
            paid_cost += cost
            paid_seen.add(prov)
            if is_ok:
                paid_ok += 1
            else:
                paid_fail += 1
            if is_auto:
                paid_auto += 1

    ordered_providers: Dict[str, Dict[str, Any]] = {}
    for prov in sorted(by_provider):
        entry = by_provider[prov]
        entry["cost"] = round(entry["cost"], 6)
        ordered_providers[prov] = entry

    return scrub(
        {
            "status": "ok",
            "subscription_providers": sorted_subs,
            "by_provider": ordered_providers,
            "subscription": {
                "calls": sub_calls,
                "ok_calls": sub_ok,
                "failed_calls": sub_fail,
                "auto_calls": sub_auto,
                "cost": round(sub_cost, 6),
                "providers": sorted(sub_seen),
            },
            "paid": {
                "calls": paid_calls,
                "ok_calls": paid_ok,
                "failed_calls": paid_fail,
                "auto_calls": paid_auto,
                "cost": round(paid_cost, 6),
                "providers": sorted(paid_seen),
            },
            "total": {
                "calls": sub_calls + paid_calls,
                "ok_calls": sub_ok + paid_ok,
                "failed_calls": sub_fail + paid_fail,
                "auto_calls": sub_auto + paid_auto,
                "cost": round(sub_cost + paid_cost, 6),
            },
            "zero_paid_calls": paid_calls == 0,
        }
    )


# ---------- Shadow reconciliation ----------


def _quota_key_dict(key: Tuple[Any, Any, Any]) -> Dict[str, Any]:
    return {"channel": key[0], "account": key[1], "window": key[2]}


def _sort_key_tuple(key: Tuple[Any, ...]) -> Tuple[Tuple[bool, str], ...]:
    return tuple((part is not None, "" if part is None else str(part)) for part in key)


def _index_quota_rows(
    rows: Sequence[Mapping[str, Any]],
    channel_filter: Optional[Set[str]],
) -> Tuple[
    Dict[Tuple[Any, Any, Any], Dict[str, Any]],
    List[Dict[str, Any]],
    List[Dict[str, Any]],
]:
    indexed: Dict[Tuple[Any, Any, Any], Dict[str, Any]] = {}
    unknowns: List[Dict[str, Any]] = []
    duplicates: List[Dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, Mapping):
            unknowns.append({"error": "malformed_row"})
            continue
        ch = item.get("channel")
        if channel_filter is not None and ch not in channel_filter and ch != "*":
            continue
        if item.get("source") == "unknown":
            unknowns.append(dict(item))
            continue
        key = (ch, item.get("account"), item.get("window"))
        if key in indexed:
            duplicates.append(_quota_key_dict(key))
            continue
        indexed[key] = dict(item)
    return indexed, unknowns, duplicates


def _index_generic_rows(
    rows: Sequence[Mapping[str, Any]],
    key_fields: Tuple[str, ...],
) -> Tuple[
    Dict[Tuple[Any, ...], Dict[str, Any]],
    List[Dict[str, Any]],
    List[Dict[str, Any]],
]:
    indexed: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    unknowns: List[Dict[str, Any]] = []
    duplicates: List[Dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, Mapping):
            unknowns.append({"error": "malformed_row"})
            continue
        key = tuple(item.get(f) for f in key_fields)
        if key in indexed:
            duplicates.append({f: item.get(f) for f in key_fields})
            continue
        indexed[key] = dict(item)
    return indexed, unknowns, duplicates


def compare_with_legacy(
    snapshot: Mapping[str, Any],
    legacy_rows: Sequence[Mapping[str, Any]],
    *,
    section: str = "quota",
    ignore_fields: Iterable[str] = ("origin",),
    channels: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Compare a native gateway snapshot against legacy collector rows (shadow-only).

    Pure, CLI-free reconciliation report; performs no automatic action.
    Default compares quota rows keyed by `(channel, account, window)`.
    Also supports `section="models"` and `section="usage"`.
    """
    if section not in ("quota", "models", "usage"):
        raise ValueError("section must be 'quota', 'models', or 'usage'")

    ignored = set(ignore_fields)
    channel_filter: Optional[Set[str]] = (
        {str(c) for c in channels} if channels is not None else None
    )

    snap_unknown: List[Dict[str, Any]] = []
    legacy_unknown: List[Dict[str, Any]] = []

    if not isinstance(snapshot, Mapping):
        snap_unknown.append({"error": "invalid_snapshot"})
        snap_raw: Any = None
        src_state: Any = None
    else:
        snap_raw = snapshot.get(section)
        sources = snapshot.get("sources")
        src_state = sources.get(section) if isinstance(sources, Mapping) else None
        if isinstance(src_state, Mapping) and src_state.get("status") != "ok":
            snap_unknown.append(
                {
                    "source": section,
                    "status": src_state.get("status"),
                    "error": src_state.get("error"),
                }
            )
        if snap_raw is None or not isinstance(snap_raw, (list, tuple)):
            if not snap_unknown:
                snap_unknown.append({"source": section, "error": "missing_snapshot_rows"})

    if legacy_rows is None or not isinstance(legacy_rows, (list, tuple)):
        legacy_unknown.append({"source": section, "error": "invalid_legacy_rows"})
        leg_raw: Sequence[Mapping[str, Any]] = ()
    else:
        leg_raw = legacy_rows

    snap_seq: Sequence[Mapping[str, Any]] = (
        snap_raw if isinstance(snap_raw, (list, tuple)) else ()
    )

    if section == "quota":
        snap_idx, s_unk, s_dup = _index_quota_rows(snap_seq, channel_filter)
        leg_idx, l_unk, l_dup = _index_quota_rows(leg_raw, channel_filter)
        key_fmt: Callable[[Tuple[Any, ...]], Dict[str, Any]] = _quota_key_dict
    elif section == "models":
        snap_idx, s_unk, s_dup = _index_generic_rows(snap_seq, ("provider", "model"))
        leg_idx, l_unk, l_dup = _index_generic_rows(leg_raw, ("provider", "model"))
        key_fmt = lambda k: {"provider": k[0], "model": k[1]}
    else:
        snap_idx, s_unk, s_dup = _index_generic_rows(snap_seq, ("id",))
        leg_idx, l_unk, l_dup = _index_generic_rows(leg_raw, ("id",))
        key_fmt = lambda k: {"id": k[0]}

    snap_unknown.extend(s_unk)
    legacy_unknown.extend(l_unk)

    only_in_snapshot: List[Dict[str, Any]] = []
    only_in_legacy: List[Dict[str, Any]] = []
    value_diffs: List[Dict[str, Any]] = []
    matched = 0

    all_keys = sorted(set(snap_idx) | set(leg_idx), key=_sort_key_tuple)
    for key in all_keys:
        in_snap = key in snap_idx
        in_leg = key in leg_idx
        if in_snap and not in_leg:
            only_in_snapshot.append({"key": key_fmt(key), "row": snap_idx[key]})
            continue
        if in_leg and not in_snap:
            only_in_legacy.append({"key": key_fmt(key), "row": leg_idx[key]})
            continue

        s_row = snap_idx[key]
        l_row = leg_idx[key]
        field_diffs: Dict[str, Dict[str, Any]] = {}
        for field in sorted((set(s_row) | set(l_row)) - ignored):
            s_val = s_row.get(field)
            l_val = l_row.get(field)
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

    return scrub(
        {
            "section": section,
            "status": status,
            "matched": matched,
            "snapshot_count": len(snap_idx),
            "legacy_count": len(leg_idx),
            "only_in_snapshot": only_in_snapshot,
            "only_in_legacy": only_in_legacy,
            "value_diffs": value_diffs,
            "snapshot_unknown": snap_unknown,
            "legacy_unknown": legacy_unknown,
            "duplicates": {
                "snapshot": s_dup,
                "legacy": l_dup,
            },
        }
    )
