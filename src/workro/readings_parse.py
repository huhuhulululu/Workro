"""Parsing, normalization, and redaction helpers for Workro readings (Python 3.9 stdlib only).

Handles readings-map and limits schemas, capacity summary rows, gateway quota
snapshots, Orca OAuth / Claude usage payloads, key-allow sanitization, and
secret/handle redaction.
"""

from __future__ import annotations

from . import secret_patterns
from .policy import ConfigFileError, read_config_object, resolve_config_dir
from .types import VALID_FAMILIES, strict_reading_token
import hashlib
import json
import logging
import math
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AbstractSet, Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

SUPPORTED_LANES = ("codex", "grok", "cursor", "agy", "claude", "deepseek", "gemini", "openai", "anthropic")
SUPPORTED_LANE_SET = frozenset(SUPPORTED_LANES)
SUBSCRIPTION_LANES = frozenset({"codex", "grok", "cursor", "agy", "claude", "deepseek"})
KNOWN_AGY_GROUP_WINDOWS = frozenset({
    "Gemini Models/5h", "Gemini Models/weekly", "Claude and GPT models/5h", "Claude and GPT models/weekly",
})
VALID_REQUIRED_WINDOWS = (
    frozenset({"5h", "7d", "30d", "weekly", "balance", "cursor_models", "total_credits", "credits", "extra_credits"})
    | KNOWN_AGY_GROUP_WINDOWS
)

# Real lane->group/provider mappings live outside the repo in
# WORKRO_CONFIG_DIR/readings-map.json; with no local map, group is 'unknown'.
LANE_META: Dict[str, Tuple[str, str, bool]] = {
    # lane -> (default_family, default_group, default_paid)
    "codex": ("openai", "unknown", False),
    "grok": ("xai", "unknown", False),
    "cursor": ("cursor", "unknown", False),
    "agy": ("google", "unknown", False),
    "claude": ("anthropic", "unknown", False),
    "deepseek": ("deepseek", "unknown", False),
    "gemini": ("google", "unknown", True),
    "openai": ("openai", "unknown", True),
    "anthropic": ("anthropic", "unknown", True),
}

DEFAULT_FRESHNESS_S = 600
DEFAULT_MAX_EXTERNAL_PROCS = 12
DEFAULT_MAX_ACTIVE_WORKERS = 3
ORCA_OAUTH_ACCOUNT_SOURCE = "orca_oauth"
MAX_FUTURE_SKEW_S = 60

# Remote host load guard. Every lane whose work executes on the shared remote host is
# excluded by route() while this host's 1-minute load average is at or above the threshold
# for the node kind, or while the reading is missing or stale.
REMOTE_LOAD_HOST = "remote-a"
REMOTE_LOAD_LIMIT_KEY = "remote_host_load_max"
LOCAL_LOAD_LIMIT_KEY = "local_host_load_max"
DEFAULT_REMOTE_LOAD_MAX = {"writer": 3, "review": 4}
PLACEMENT_EXEC_HOST_KEY = "placement_exec_host"
DEFAULT_PLACEMENT_EXEC_HOST = {"remote-a": REMOTE_LOAD_HOST, "agy_cloud": REMOTE_LOAD_HOST}
_REMOTE_LOAD_WRAPPER_KEYS = frozenset({"value", "source", "trial_until"})

_HEADER_TS_RE = re.compile(
    r"生成于\s*(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))"
)
_HEADER_THRESHOLD_RE = re.compile(r"阈值\s*(\d+(?:\.\d+)?)%")
_ROW_TAIL_RE = re.compile(
    r"^(?P<detail>.+)\s+"
    r"(?P<status>可用|暂停|余量低|未知|部分受限)\s+"
    r"(?P<reset>-|\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?Z|\d{2}-\d{2}T\d{2}:\d{2}Z)\s+"
    r"(?P<source>\S.*)$"
)
_AGY_REPORT_RE = re.compile(r"够用的组：(?P<ok>[^（\n]+?)(?:（(?P<breakdown>[^）]+)）)?\s*$")
_AGY_BREAKDOWN_ITEM_RE = re.compile(r"^(?P<group>.+?)\s+(?P<word>确认够用|确认不够|未知)$")
_AGY_WIN_RE = re.compile(r"^(?P<group>.+?)/(?P<win>5h|5 hours|weekly|7d|7 days)\s+(?P<val>\S+)$", re.I)
_WIN_5H_RE = re.compile(r"(?:^|·)\s*(?:5\s*hours?|5h)\s+(\d+(?:\.\d+)?)%", re.I)
# Only account-total 7d labels count; per-model sub-buckets such as `weekly (Fable)` never do.
_WIN_7D_LABEL = (
    r"(?:7\s*days?|7d|weekly(?:\s*\(\s*all\s+models\s*\))?"
    r"|current\s+week\s*\(\s*all\s+models\s*\))\s*:?\s+"
)
_WIN_7D_RE = re.compile(r"(?:^|·)\s*" + _WIN_7D_LABEL + r"(\d+(?:\.\d+)?)%", re.I)
# A per-model weekly sub-bucket is never the 7d reading, but an explicit 0% still fails closed as exhausted.
_WIN_WEEKLY_SUBBUCKET_RE = re.compile(r"(?:^|·)\s*weekly\s*\([^)]*\)\s*:?\s+(\d+(?:\.\d+)?)%", re.I)
_WIN_5H_SEG_RE = re.compile(r"^(?:5\s*hours?|5h)\s+(\S+)$", re.I)
_WIN_7D_SEG_RE = re.compile(r"^" + _WIN_7D_LABEL + r"(\S+)(?:\s+used)?$", re.I)
_SEGMENT_VALUE = r"(?:(?:\s*:\s*|\s+)(.*))?$"
_WINDOW_SEG_PATTERNS: Dict[str, re.Pattern] = {
    "5h": _WIN_5H_SEG_RE,
    "7d": _WIN_7D_SEG_RE,
    "30d": re.compile(r"^(?:30\s*days?|30d)" + _SEGMENT_VALUE, re.I),
    "total_credits": re.compile(r"^total[\s_]+credits" + _SEGMENT_VALUE, re.I),
    "credits": re.compile(r"^credits" + _SEGMENT_VALUE, re.I),
    "extra_credits": re.compile(r"^extra[\s_]+credits" + _SEGMENT_VALUE, re.I),
    "cursor_models": re.compile(r"^cursor\s+models\s+(\S+)$", re.I),
}
_EXTRA_SEGMENT_WINDOWS = ("30d", "total_credits", "credits", "extra_credits")
_ZERO_KEY_WINDOWS = ("5h", "7d", "30d", "cursor_models", "total_credits", "credits")
_CLAUDE_PROBE_WEEK_ALL_HEAD_RE = re.compile(
    r"^Current\s+week\s*\(\s*all\s+models\s*\)\s*:\s*(?P<rest>.+)$",
    re.IGNORECASE,
)
_CLAUDE_PROBE_USED_RE = re.compile(
    r"^(?P<pct>\d+(?:\.\d+)?)%\s+used"
    r"(?:$|\s+(?:resets\b.*|day\s+\d+\s+of\s+\d+.*)|\s*(?:·|•|—|–|-|\||,|;|\().*)$",
    re.IGNORECASE,
)
_CURSOR_MODELS_RE = re.compile(r"(?:^|·)\s*Cursor\s+Models\s+(\S+)", re.I)
_CURSOR_TOTAL_ZERO_RE = re.compile(r"(?:^|·)\s*Total\s+0(?:\.0+)?%(?:\s|$|·)", re.I)
_BALANCE_RE = re.compile(r"余额\s*[≈=~:]?\s*([+-]?\$?\s*[+-]?\d+(?:,\d{3})*(?:\.\d+)?)")
_SHORT_RESET_RE = re.compile(r"^(\d{2})-(\d{2})T(\d{2}):(\d{2})Z$")
_FULL_ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$")
_SECRET_RE = re.compile(
    r"(?:^|\b)(?:"
    + secret_patterns.SK_PREFIX[:2] + r"[-_][A-Za-z0-9_-]{6,}"
    r"|" + re.escape(secret_patterns.IBK_PREFIX) + r"[A-Za-z0-9_-]+"
    r"|(?:" + secret_patterns.GH_PREFIXES_RE + r")_[A-Za-z0-9_-]+"
    r"|" + re.escape(secret_patterns.GHPAT_PREFIX) + r"[A-Za-z0-9_-]+"
    r"|" + secret_patterns.XOX_PREFIX + r"[baprs]-[A-Za-z0-9_-]+"
    r"|(?:" + secret_patterns.AKIA_PREFIX + r"|" + secret_patterns.ASIA_PREFIX + r")[0-9A-Z]{8,}"
    r"|eyJ[A-Za-z0-9_-]{8,})"
)

_LANE_SPEC_KEYS = frozenset({"group", "family", "paid", "required_windows", "model_families"})
_PROVIDER_SPEC_KEYS = frozenset({"lane", "family", "group", "paid", "required_windows"})
_STATUS_UNAVAILABLE = {"暂停": "paused", "余量低": "low_headroom", "未知": "unknown"}
_AGY_BREAKDOWN_STATE = {"确认够用": "enough", "确认不够": "exhausted"}
_KEPT_WINDOW_KEYS = ("5h", "7d", "cursor_models", "30d", "balance")
_ORCA_OAUTH_EXCLUDED_IDS = frozenset({"codex-system-default", "system"})
_GATEWAY_WINDOW_KEYS = {
    "5h": "5h", "5 hour": "5h", "5 hours": "5h", "7d": "7d", "7 day": "7d", "7 days": "7d", "weekly": "7d",
    "30d": "30d", "30 day": "30d", "30 days": "30d",
    "cursor_models": "cursor_models", "cursor models": "cursor_models",
    "total_credits": "total_credits", "total credits": "total_credits",
    "credits": "credits",
    "extra_credits": "extra_credits", "extra credits": "extra_credits",
    "balance": "balance",
}

_MISSING = object()
_ORIG_ATTRS: Dict[str, Any] = {}


def _readings_attr(name: str, default: Any) -> Any:
    """Resolve an attribute via workro.readings when patched there, preserving monkeypatch parity."""
    mod = sys.modules.get("workro.readings")
    if mod is None:
        return default
    val = getattr(mod, name, _MISSING)
    if val is _MISSING:
        return default
    orig = _ORIG_ATTRS.get(name, _MISSING)
    if orig is _MISSING or val is not orig:
        return val
    return default


def _as_dict(doc: Any, key: str) -> Dict[str, Any]:
    value = doc.get(key) if isinstance(doc, dict) else None
    return value if isinstance(value, dict) else {}


def _window_tuple(raw: Any) -> Optional[Tuple[str, ...]]:
    return tuple(raw) if isinstance(raw, (list, tuple)) and raw else None


def _stripped(value: Any) -> Optional[str]:
    text = value.strip() if isinstance(value, str) else ""
    return text or None


def _known_family(value: Any) -> Optional[str]:
    valid_families = _readings_attr("VALID_FAMILIES", VALID_FAMILIES)
    return value if isinstance(value, str) and value in valid_families else None


def _paid_allowed(lane: str, paid: Any) -> bool:
    sub_lanes = _readings_attr("SUBSCRIPTION_LANES", SUBSCRIPTION_LANES)
    return isinstance(paid, bool) and not (lane in sub_lanes and paid)


def _std_window_key(name: str) -> Optional[str]:
    if name == "5h":
        return "5h"
    return "7d" if name in ("7d", "weekly") else None


def _note_min(mapping: Dict[Any, Any], key: Any, value: Any) -> None:
    prev = mapping.get(key)
    mapping[key] = value if prev is None else min(prev, value)


def _min_over(pattern: re.Pattern, text: str, parse: Callable[[str], Optional[Any]]) -> Optional[Any]:
    vals = [item for match in pattern.finditer(text) for item in (parse(match.group(1)),) if item is not None]
    return min(vals) if vals else None


def _agy_parts(detail: str) -> Tuple[Optional[re.Match], str]:
    match = _readings_attr("_AGY_REPORT_RE", _AGY_REPORT_RE).search(detail)
    return match, (detail[: match.start()].rstrip(" ·") if match else detail)


def _try_utc(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> Optional[datetime]:
    dt_cls = _readings_attr("datetime", datetime)
    try:
        return dt_cls(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    except ValueError:
        return None


def _is_fresh_at(moment: Optional[datetime], now_dt: datetime, freshness_s: int) -> bool:
    if moment is None or freshness_s <= 0:
        return False
    skew = _readings_attr("MAX_FUTURE_SKEW_S", MAX_FUTURE_SKEW_S)
    age_s = (now_dt - moment).total_seconds()
    return (-skew) <= age_s <= float(freshness_s)


def _force_unknown(accounts: Sequence[Dict[str, Any]]) -> None:
    for acct in accounts:
        acct["state"] = "unknown"


def _attach_required_windows(entry: Dict[str, Any], spec: Mapping[str, Any], paid: bool, lane: str) -> bool:
    if "required_windows" not in spec:
        return True
    validated = _validate_required_windows(spec["required_windows"], paid, lane)
    if validated is None:
        return False
    entry["required_windows"] = validated
    return True


def _default_limits_path() -> Path:
    return _readings_attr("resolve_config_dir", resolve_config_dir)() / "limits.json"


def _default_readings_map_path() -> Path:
    return _readings_attr("resolve_config_dir", resolve_config_dir)() / "readings-map.json"


def _validate_required_windows(
    rw: Any,
    paid: bool,
    lane_name: str,
) -> Optional[Tuple[str, ...]]:
    if not isinstance(rw, list) or not rw:
        return None
    valid_windows = _readings_attr("VALID_REQUIRED_WINDOWS", VALID_REQUIRED_WINDOWS)
    sub_lanes = _readings_attr("SUBSCRIPTION_LANES", SUBSCRIPTION_LANES)
    out: List[str] = []
    for item in rw:
        if not isinstance(item, str) or item not in valid_windows:
            return None
        if item == "balance" and (lane_name in sub_lanes or not paid):
            return None
        out.append(item)
    return tuple(out)


def _validate_model_families(mf: Any) -> Optional[Dict[str, str]]:
    if not isinstance(mf, dict):
        return None
    out: Dict[str, str] = {}
    for model_id, family in mf.items():
        if _stripped(model_id) != model_id or _known_family(family) is None:
            return None
        out[model_id] = family
    return out


def _lane_map_entry(clean_lane: str, spec: Any) -> Optional[Dict[str, Any]]:
    if isinstance(spec, str):
        return {"group": spec.strip()} if spec.strip() else None
    lane_spec_keys = _readings_attr("_LANE_SPEC_KEYS", _LANE_SPEC_KEYS)
    if not isinstance(spec, dict) or spec.keys() - lane_spec_keys:
        return None
    entry: Dict[str, Any] = {}
    if "group" in spec:
        group = _stripped(spec["group"])
        if group is None:
            return None
        entry["group"] = group
    if "family" in spec:
        family = _known_family(spec["family"])
        if family is None:
            return None
        entry["family"] = family
    lane_meta = _readings_attr("LANE_META", LANE_META)
    eff_paid = lane_meta[clean_lane][2] if clean_lane in lane_meta else True
    if "paid" in spec:
        if not _paid_allowed(clean_lane, spec["paid"]):
            return None
        entry["paid"] = eff_paid = spec["paid"]
    if not _attach_required_windows(entry, spec, eff_paid, clean_lane):
        return None
    if "model_families" in spec:
        validated_mf = _validate_model_families(spec["model_families"])
        if validated_mf is None:
            return None
        entry["model_families"] = validated_mf
    return entry


def _provider_map_entry(prov_name: str, spec: Any) -> Optional[Dict[str, Any]]:
    provider_spec_keys = _readings_attr("_PROVIDER_SPEC_KEYS", _PROVIDER_SPEC_KEYS)
    if not isinstance(spec, dict) or spec.keys() - provider_spec_keys:
        return None
    lane, family = _stripped(spec.get("lane", prov_name)), _known_family(spec.get("family"))
    group, paid = _stripped(spec.get("group", "unknown")), spec.get("paid", True)
    if lane is None or family is None or group is None or not _paid_allowed(lane, paid):
        return None
    entry = {"lane": lane, "family": family, "group": group, "paid": paid}
    return entry if _attach_required_windows(entry, spec, paid, lane) else None


def _take_map_entries(raw: Mapping[str, Any], build: Callable[[str, Any], Optional[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    out: Dict[str, Any] = {}
    for name, spec in raw.items():
        clean = name.strip() if isinstance(name, str) else ""
        built = build(clean, spec) if clean and clean not in out else None
        if built is None:
            return None
        out[clean] = built
    return out


def load_readings_map(readings_map_path: Optional[Path] = None) -> Dict[str, Any]:
    default_path = _readings_attr("_default_readings_map_path", _default_readings_map_path)
    path = Path(readings_map_path) if readings_map_path is not None else default_path()
    empty: Dict[str, Any] = {"lanes": {}, "providers": {}, "valid": True}
    reader = _readings_attr("read_config_object", read_config_object)
    try:
        doc = reader(path)
    except ConfigFileError as exc:
        return empty if exc.kind == "missing" else dict(empty, valid=False, reason=str(exc))
    raw_lanes, raw_providers = doc.get("lanes", {}), doc.get("providers", {})
    lanes = providers = None
    if not (doc.keys() - {"lanes", "providers"}) and isinstance(raw_lanes, dict) and isinstance(raw_providers, dict):
        lanes = _take_map_entries(raw_lanes, _lane_map_entry)
        providers = None if lanes is None else _take_map_entries(raw_providers, _provider_map_entry)
    if lanes is None or providers is None:
        return dict(empty, valid=False, reason=f"invalid schema: {path.name}")
    return {"lanes": lanes, "providers": providers, "valid": True}


def _provider_required_window_sets(
    lane: str,
    readings_map: Optional[Dict[str, Any]],
    *,
    paid: bool = False,
) -> Tuple[Tuple[str, ...], ...]:
    seen: List[Tuple[str, ...]] = []
    for spec in _as_dict(readings_map, "providers").values():
        if (
            isinstance(spec, dict)
            and spec.get("lane") == lane
            and spec.get("paid") is paid
            and "required_windows" in spec
        ):
            tup = _window_tuple(spec["required_windows"])
            if tup is not None and tup not in seen:
                seen.append(tup)
    return tuple(seen)


def subscription_provider_window_sets(
    lane: str,
    readings_map: Optional[Dict[str, Any]] = None,
) -> Tuple[Tuple[str, ...], ...]:
    rmap = readings_map if readings_map is not None else {"lanes": {}, "providers": {}, "valid": True}
    if not isinstance(rmap, dict) or not rmap.get("valid"):
        return ()
    return _readings_attr("_provider_required_window_sets", _provider_required_window_sets)(lane, rmap, paid=False)


def _req_window_present(windows: Mapping[str, Any], key: str) -> bool:
    if key in windows and windows[key] is not None:
        return True
    std = _std_window_key(key)
    if std is not None and std in windows and windows[std] is not None:
        return True
    if isinstance(key, str):
        gw_keys = _readings_attr("_GATEWAY_WINDOW_KEYS", _GATEWAY_WINDOW_KEYS)
        norm = gw_keys.get(key.strip().lower())
        if norm is not None and norm in windows and windows[norm] is not None:
            return True
    return False


def _lookup_lane_required_windows(
    lane: str,
    readings_map: Optional[Dict[str, Any]],
    *,
    paid: bool = False,
    windows: Optional[Mapping[str, Any]] = None,
) -> Optional[Tuple[str, ...]]:
    lanes_cfg = _as_dict(readings_map, "lanes")
    lcfg = lanes_cfg.get(lane) if isinstance(lanes_cfg.get(lane), dict) else {}
    if "required_windows" in lcfg:
        return _window_tuple(lcfg["required_windows"])
    candidates = _readings_attr("_provider_required_window_sets", _provider_required_window_sets)(
        lane, readings_map, paid=paid
    )
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    if not isinstance(windows, Mapping):
        return None
    matched = [cand for cand in candidates if all(_req_window_present(windows, key) for key in cand)]
    if not matched:
        return None
    if len(matched) == 1:
        return matched[0]
    max_len = max(len(set(cand)) for cand in matched)
    best = [cand for cand in matched if len(set(cand)) == max_len]
    if len(best) == 1 and all(set(other).issubset(set(best[0])) for other in matched):
        return best[0]
    return None


def subscription_required_windows(
    lane: str,
    readings_map: Optional[Dict[str, Any]] = None,
    windows: Optional[Mapping[str, Any]] = None,
) -> Optional[Tuple[str, ...]]:
    rmap = readings_map if readings_map is not None else {"lanes": {}, "providers": {}, "valid": True}
    if not rmap.get("valid"):
        return None
    return _readings_attr("_lookup_lane_required_windows", _lookup_lane_required_windows)(
        lane, rmap, windows=windows
    )


def _parse_lane_required_windows(lane: str, paid: bool, readings_map: Optional[Dict[str, Any]]) -> Tuple[str, ...]:
    rw = (
        _readings_attr("_lookup_lane_required_windows", _lookup_lane_required_windows)(lane, readings_map, paid=paid)
        if isinstance(readings_map, dict) and readings_map.get("valid")
        else None
    )
    return rw if rw else (("balance",) if paid else ())


def _now_utc(now: Optional[datetime] = None) -> datetime:
    if now is None:
        dt_cls = _readings_attr("datetime", datetime)
        return dt_cls.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(raw: str) -> Optional[datetime]:
    full_iso_re = _readings_attr("_FULL_ISO_RE", _FULL_ISO_RE)
    match = full_iso_re.match(raw.strip()) if isinstance(raw, str) else None
    if not match:
        return None
    tz_raw = match.group(7) or "Z"
    if tz_raw == "Z":
        tz = timezone.utc
    else:
        tz_clean = tz_raw[1:].replace(":", "")
        hours, minutes = (int(tz_clean[:2]), int(tz_clean[2:])) if len(tz_clean) == 4 else (99, 99)
        if hours > 23 or minutes > 59:
            return None
        tz = timezone((1 if tz_raw[0] == "+" else -1) * timedelta(hours=hours, minutes=minutes))
    dt_cls = _readings_attr("datetime", datetime)
    try:
        dt = dt_cls(
            int(match.group(1)), int(match.group(2)), int(match.group(3)),
            int(match.group(4)), int(match.group(5)), int(match.group(6) or 0), tzinfo=tz,
        ).astimezone(timezone.utc)
    except ValueError:
        return None
    return dt if dt.year >= 2000 else None


def _parse_reset_at(raw: str, ref_dt: datetime) -> Optional[str]:
    text = (raw or "").strip()
    if not text or text == "-":
        return None
    iso_utc = _readings_attr("_iso_utc", _iso_utc)
    full = _readings_attr("_parse_iso", _parse_iso)(text)
    if full is not None:
        return iso_utc(full)
    match = _readings_attr("_SHORT_RESET_RE", _SHORT_RESET_RE).match(text)
    if not match:
        return None
    month, day, hour, minute = (int(match.group(i)) for i in range(1, 5))
    try_utc = _readings_attr("_try_utc", _try_utc)
    # Feb 29 rolls to the next year; a short date more than half a year behind rolls forward too.
    cand = try_utc(ref_dt.year, month, day, hour, minute) or try_utc(ref_dt.year + 1, month, day, hour, minute)
    if cand is not None and (ref_dt - cand).days > 180:
        cand = try_utc(ref_dt.year + 1, month, day, hour, minute)
    return None if cand is None else iso_utc(cand)


def _sensitive_string_reason(value: str) -> Optional[str]:
    from .ops_config import sensitive_string_reason

    reason = sensitive_string_reason(value)
    if reason is not None:
        return reason
    secret_re = _readings_attr("_SECRET_RE", _SECRET_RE)
    sp_mod = _readings_attr("secret_patterns", secret_patterns)
    if (
        secret_re.search(value)
        or any(pat.search(value) for pat in sp_mod.CANONICAL_SECRET_PATTERNS.values())
        or sp_mod.is_high_entropy_token(value)
    ):
        return "credential_shape_rejected"
    return None


def _sanitize_handle(raw: str) -> str:
    text = (raw or "").strip()
    if not text or text == "-":
        return "unknown"
    sensitive_fn = _readings_attr("_sensitive_string_reason", _sensitive_string_reason)
    unsafe = (
        any(ch in text for ch in "@/\\")
        or any(ch.isspace() for ch in text)
        or sensitive_fn(text) is not None
        or len(text) > 40
    )
    if unsafe:
        return "acct-%s" % hashlib.sha256(text.encode("utf-8")).hexdigest()[:6]
    return text


def _parse_pct_number(raw: str, *, clamp_negative: bool = False) -> Optional[Any]:
    text = (raw or "").strip().rstrip("%")
    if not text or text == "-":
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    if not math.isfinite(val) or val > 100:
        return None
    if val < 0:
        return 0 if clamp_negative else None
    return int(val) if val.is_integer() else val


def _extract_limit_number(doc: Dict[str, Any], keys: Sequence[str], default: int) -> Tuple[int, bool]:
    for key in keys:
        if key not in doc:
            continue
        val = doc[key]
        if isinstance(val, dict):
            for sub in ("value", "max", "limit"):
                if sub in val:
                    val = val[sub]
                    break
        if type(val) is not int or val <= 0:
            return default, False
        return val, True
    return default, True


def _parse_local_workers(doc: Dict[str, Any]) -> Tuple[Optional[int], Optional[int], bool]:
    if "local_workers" not in doc:
        return None, None, False
    val = doc["local_workers"]
    if isinstance(val, dict):
        if "value" not in val:
            return None, None, False
        val = val["value"]
    if not isinstance(val, list) or len(val) != 2:
        return None, None, False
    soft, hard = val[0], val[1]
    if type(soft) is not int or type(hard) is not int:
        return None, None, False
    if soft < 1 or hard < 1 or soft > hard:
        return None, None, False
    return soft, hard, True


def _clean_limit_text(value: Any) -> bool:
    return (isinstance(value, str) and bool(value) and value == value.strip()
            and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value))


def _finite_remote_load_number(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _load_limit_value(doc: Any, key: str, defaults: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(doc, Mapping) or key not in doc:
        return dict(defaults)
    raw = doc[key]
    wrapper_keys = _readings_attr("_REMOTE_LOAD_WRAPPER_KEYS", _REMOTE_LOAD_WRAPPER_KEYS)
    if type(raw) is not dict or not raw.keys() <= wrapper_keys or "value" not in raw:
        return None
    if not all(_clean_limit_text(val) for k, val in raw.items() if k != "value"):
        return None
    value = raw["value"]
    return value if type(value) is dict else None


def parse_placement_exec_hosts(doc: Any) -> Tuple[Optional[Dict[str, str]], bool]:
    key = _readings_attr("PLACEMENT_EXEC_HOST_KEY", PLACEMENT_EXEC_HOST_KEY)
    defaults = _readings_attr("DEFAULT_PLACEMENT_EXEC_HOST", DEFAULT_PLACEMENT_EXEC_HOST)
    value = _readings_attr("_load_limit_value", _load_limit_value)(doc, key, defaults)
    strict_tok = _readings_attr("strict_reading_token", strict_reading_token)
    if value is None or not all(strict_tok(placement) and strict_tok(host) for placement, host in value.items()):
        return None, False
    return dict(value), True


def _validate_load_limits(value: Optional[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], bool]:
    if value is None or set(value) != {"writer", "review"}:
        return None, False
    finite_num = _readings_attr("_finite_remote_load_number", _finite_remote_load_number)
    if not all(finite_num(val) and val > 0 for val in value.values()):
        return None, False
    return dict(value), True


def parse_remote_load_limits(doc: Any) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Return ({"writer": n, "review": n}, ok). An absent key means the defaults, never no limit."""
    key = _readings_attr("REMOTE_LOAD_LIMIT_KEY", REMOTE_LOAD_LIMIT_KEY)
    defaults = _readings_attr("DEFAULT_REMOTE_LOAD_MAX", DEFAULT_REMOTE_LOAD_MAX)
    load_val = _readings_attr("_load_limit_value", _load_limit_value)
    return _readings_attr("_validate_load_limits", _validate_load_limits)(load_val(doc, key, defaults))


def parse_local_load_limits(doc: Any) -> Tuple[Optional[Dict[str, Any]], bool]:
    """An absent local limit disables load sampling."""
    key = _readings_attr("LOCAL_LOAD_LIMIT_KEY", LOCAL_LOAD_LIMIT_KEY)
    if not isinstance(doc, Mapping) or key not in doc:
        return None, True
    load_val = _readings_attr("_load_limit_value", _load_limit_value)
    return _readings_attr("_validate_load_limits", _validate_load_limits)(load_val(doc, key, {}))


def parse_loadavg(text: Any) -> Optional[float]:
    """Return the 1-minute load if all three load averages are finite and non-negative."""
    if not isinstance(text, str):
        return None
    fields = text.strip().split()
    if len(fields) < 3:
        return None
    try:
        loads = [float(field) for field in fields[:3]]
    except ValueError:
        return None
    return loads[0] if all(math.isfinite(load) and load >= 0 for load in loads) else None


def load_limits(limits_path: Optional[Path] = None) -> Dict[str, Any]:
    default_path = _readings_attr("_default_limits_path", _default_limits_path)
    path = Path(limits_path) if limits_path is not None else default_path()
    defaults = {
        "freshness_s": _readings_attr("DEFAULT_FRESHNESS_S", DEFAULT_FRESHNESS_S),
        "max_external_procs": _readings_attr("DEFAULT_MAX_EXTERNAL_PROCS", DEFAULT_MAX_EXTERNAL_PROCS),
        "max_active_workers": _readings_attr("DEFAULT_MAX_ACTIVE_WORKERS", DEFAULT_MAX_ACTIVE_WORKERS),
        "valid": False,
    }
    reader = _readings_attr("read_config_object", read_config_object)
    try:
        doc = reader(path)
    except ConfigFileError as exc:
        return dict(defaults, reason=str(exc))

    return _readings_attr("parse_limits", parse_limits)(doc, path.name)


def parse_limits(doc: Dict[str, Any], filename: str = "limits.json") -> Dict[str, Any]:
    extract = _readings_attr("_extract_limit_number", _extract_limit_number)
    freshness_s, ok1 = extract(doc, ("freshness_s",), _readings_attr("DEFAULT_FRESHNESS_S", DEFAULT_FRESHNESS_S))
    max_procs, ok2 = extract(
        doc,
        ("local_external_procs_max", "max_external_procs", "external_procs_max", "external_procs"),
        _readings_attr("DEFAULT_MAX_EXTERNAL_PROCS", DEFAULT_MAX_EXTERNAL_PROCS),
    )
    soft_workers, hard_workers, ok3 = _readings_attr("_parse_local_workers", _parse_local_workers)(doc)
    remote_load_max, ok4 = _readings_attr("parse_remote_load_limits", parse_remote_load_limits)(doc)
    local_load_max, local_load_ok = _readings_attr("parse_local_load_limits", parse_local_load_limits)(doc)
    exec_hosts_ok = _readings_attr("parse_placement_exec_hosts", parse_placement_exec_hosts)(doc)[1]
    result = {
        "freshness_s": freshness_s,
        "max_external_procs": max_procs,
        "valid": bool(ok1 and ok2 and ok3 and ok4 and local_load_ok and exec_hosts_ok),
    }
    if ok4:
        result["remote_load_max"] = remote_load_max
    if local_load_max is not None:
        result["local_load_max"] = local_load_max
    if ok3:
        result["local_workers_soft"] = soft_workers
        result["max_active_workers"] = hard_workers
    if not result["valid"]:
        result["reason"] = f"invalid threshold in {filename}"
    return result


def _make_account(
    lane: str, account: str, state: str, family: Optional[str] = None, group: Optional[str] = None,
    paid: Optional[bool] = None, windows: Optional[Dict[str, Optional[Any]]] = None,
    cooldown_until: Optional[str] = None, reset_at: Optional[str] = None,
) -> Dict[str, Any]:
    lane_meta = _readings_attr("LANE_META", LANE_META)
    def_family, def_group, def_paid = lane_meta.get(lane, ("openai", "unknown", True))
    win = windows or {}
    kept_keys = _readings_attr("_KEPT_WINDOW_KEYS", _KEPT_WINDOW_KEYS)
    kept = {key: value for key, value in win.items() if value is not None or key in kept_keys}
    return {
        "lane": lane, "account": account, "family": family or def_family, "group": group or def_group,
        "paid": def_paid if paid is None else bool(paid),
        "state": state if state in ("enough", "exhausted", "unknown") else "unknown",
        "windows": kept or (dict(win) if win else {}),
        "cooldown_until": cooldown_until, "reset_at": reset_at,
    }


def _infer_agy_family(group_name: str) -> str:
    low = (group_name or "").lower()
    if "claude" in low:
        return "anthropic"
    if "gemini" in low or "google" in low:
        return "google"
    if "gpt" in low or "openai" in low:
        return "openai"
    if "grok" in low or "xai" in low:
        return "xai"
    return "google"


def _pct_token(raw: str, *, clamp_negative: bool = False) -> Optional[Any]:
    text = (raw or "").strip()
    parse_pct = _readings_attr("_parse_pct_number", _parse_pct_number)
    return parse_pct(text, clamp_negative=clamp_negative) if text.endswith("%") else None


def _min_pct(pattern: re.Pattern, detail: str) -> Optional[Any]:
    min_over = _readings_attr("_min_over", _min_over)
    parse_pct = _readings_attr("_parse_pct_number", _parse_pct_number)
    return min_over(pattern, detail, parse_pct)


def _note_agy_pct(
    group_windows: Dict[str, Dict[str, Optional[Any]]], group_order: List[str], group_zero: set,
    group_unparsed: set, gname: str, raw_val: str, wkey: Optional[str] = None,
) -> None:
    if gname not in group_windows:
        group_windows[gname] = {"5h": None, "7d": None}
        group_order.append(gname)
    val = _readings_attr("_pct_token", _pct_token)(raw_val)
    if val is None:
        group_unparsed.add(gname)
    elif wkey:
        _note_min(group_windows[gname], wkey, val)
    if val == 0:
        group_zero.add(gname)


def _agy_window_ok(req: str, detail: str, win: Mapping[str, Any], group_name: str, group_unparsed: Sequence[str]) -> bool:
    key = _std_window_key(req)
    if key:
        return win.get(key) is not None and group_name not in group_unparsed
    known_agy = _readings_attr("KNOWN_AGY_GROUP_WINDOWS", KNOWN_AGY_GROUP_WINDOWS)
    parse_agy_named = _readings_attr("_parse_agy_named_window_pct", _parse_agy_named_window_pct)
    return req in known_agy and parse_agy_named(detail, req) is not None


def _agy_required_windows_present(
    req_windows: Sequence[str],
    detail: str,
    group_windows: Dict[str, Dict[str, Optional[Any]]],
    group_unparsed: Sequence[str],
    group_name: str,
) -> bool:
    win = group_windows.get(group_name, {})
    return bool(req_windows) and all(_agy_window_ok(req, detail, win, group_name, group_unparsed) for req in req_windows)


def _agy_group_state(status, g, windows_complete, has_zero, ok_set, breakdown, has_report) -> str:
    if has_zero:
        return "exhausted"
    if status == "未知":
        return "unknown"
    if status in ("暂停", "余量低"):
        return "unknown" if breakdown.get(g) == "unknown" else "exhausted"
    if status == "部分受限":
        if has_report and g in ok_set and breakdown.get(g, "enough") == "enough":
            return "enough" if windows_complete else "unknown"
        return "exhausted" if breakdown.get(g) == "exhausted" else "unknown"
    if status != "可用":
        return "unknown"
    word = breakdown.get(g)
    if word == "exhausted":
        return "exhausted"
    if word == "unknown" or (has_report and g not in ok_set) or not windows_complete:
        return "unknown"
    return "enough"


def _remember_group(group_order: List[str], gname: str) -> None:
    if gname and gname not in group_order:
        group_order.append(gname)


def _parse_agy_row(
    account: str, detail: str, status: str, reset_at: Optional[str], req_windows: Sequence[str] = (),
) -> List[Dict[str, Any]]:
    group_windows: Dict[str, Dict[str, Optional[Any]]] = {}
    group_order: List[str] = []
    group_zero, group_unparsed = set(), set()
    report_match, win_part = _agy_parts(detail)
    agy_win_re = _readings_attr("_AGY_WIN_RE", _AGY_WIN_RE)
    for seg in win_part.split("·"):
        piece = seg.strip()
        matched = agy_win_re.match(piece) if piece else None
        if matched:
            wkey = "5h" if matched.group("win").lower().startswith("5") else "7d"
            _note_agy_pct(
                group_windows, group_order, group_zero, group_unparsed,
                matched.group("group").strip(), matched.group("val"), wkey,
            )
            continue
        if "/" not in piece:
            continue
        gname, rest = piece.rsplit("/", 1)
        tokens = rest.strip().split()
        if gname.strip() and len(tokens) >= 2:
            _note_agy_pct(group_windows, group_order, group_zero, group_unparsed, gname.strip(), tokens[-1])
    ok_groups: List[str] = []
    breakdown_states: Dict[str, str] = {}
    if report_match:
        ok_raw = report_match.group("ok").strip()
        if ok_raw and ok_raw != "无":
            for item in ok_raw.split("、"):
                gname = item.strip()
                if gname:
                    ok_groups.append(gname)
                    _remember_group(group_order, gname)
        breakdown = (report_match.group("breakdown") or "").strip()
        breakdown_item_re = _readings_attr("_AGY_BREAKDOWN_ITEM_RE", _AGY_BREAKDOWN_ITEM_RE)
        breakdown_state_map = _readings_attr("_AGY_BREAKDOWN_STATE", _AGY_BREAKDOWN_STATE)
        for item in breakdown.split("，") if breakdown else ():
            parsed = breakdown_item_re.match(item.strip())
            if not parsed:
                continue
            gname = parsed.group("group").strip()
            _remember_group(group_order, gname)
            breakdown_states[gname] = breakdown_state_map.get(parsed.group("word"), "unknown")
    make_account = _readings_attr("_make_account", _make_account)
    if not group_order:
        std_win = _readings_attr("_parse_standard_windows", _parse_standard_windows)(detail)
        has_zero = _readings_attr("_has_zero_key_window", _has_zero_key_window)
        # Unparsed or missing AGY windows must never fall back to status='可用' as enough.
        fallback = "exhausted" if has_zero("agy", detail, std_win) or status in ("暂停", "余量低") else "unknown"
        return [make_account(lane="agy", account=account, state=fallback, windows=std_win, reset_at=reset_at)]
    ok_set, has_report, results = set(ok_groups), bool(report_match), []
    infer_family = _readings_attr("_infer_agy_family", _infer_agy_family)
    for gname in group_order:
        win = group_windows.get(gname, {"5h": None, "7d": None})
        w5, w7 = win.get("5h"), win.get("7d")
        complete = (
            w5 is not None and w7 is not None and gname not in group_unparsed
            and _agy_required_windows_present(req_windows, detail, group_windows, group_unparsed, gname)
        )
        gstate = _agy_group_state(
            status, gname, complete, gname in group_zero or w5 == 0 or w7 == 0, ok_set, breakdown_states, has_report,
        )
        results.append(make_account(
            lane="agy", account=account, state=gstate, family=infer_family(gname), group=gname, paid=False,
            windows=win, reset_at=None if (status == "部分受限" and gstate == "enough") else reset_at,
        ))
    return results


def _is_finite_num(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _negative_exhausts(lane: str, key: str) -> bool:
    # Legacy subscription windows treat a negative measurement as unreadable.
    extra_seg = _readings_attr("_EXTRA_SEGMENT_WINDOWS", _EXTRA_SEGMENT_WINDOWS)
    return lane == "deepseek" or key in extra_seg


def _merge_segment_windows(
    lane: str, detail: str, windows: Dict[str, Any], req_windows: Sequence[str], probed_keys: AbstractSet[str],
) -> bool:
    """Merge minima and flag invalid observations even when a duplicate parsed successfully."""
    required = {_std_window_key(req) or req for req in req_windows}
    extra_seg = _readings_attr("_EXTRA_SEGMENT_WINDOWS", _EXTRA_SEGMENT_WINDOWS)
    if lane == "deepseek" or not required.isdisjoint(extra_seg):
        for key in ("5h", "7d"):
            if key not in required and windows.get(key) is None:
                windows.pop(key, None)
    seg_patterns = _readings_attr("_WINDOW_SEG_PATTERNS", _WINDOW_SEG_PATTERNS)
    pct_token = _readings_attr("_pct_token", _pct_token)
    invalid = False
    for segment in detail.split("·"):
        segment = segment.strip()
        for key, pattern in seg_patterns.items():
            match = pattern.match(segment)
            if not match or key in probed_keys or (key == "cursor_models" and key not in required):
                continue
            value = pct_token(match.group(1), clamp_negative=key in required and _negative_exhausts(lane, key))
            if value is None:
                if key in required or key == "extra_credits":
                    invalid = True
            elif key in extra_seg or value == 0:
                _note_min(windows, key, value)
            break
    return invalid


def _parse_standard_windows(detail: str) -> Dict[str, Optional[Any]]:
    min_pct = _readings_attr("_min_pct", _min_pct)
    win_5h_re = _readings_attr("_WIN_5H_RE", _WIN_5H_RE)
    win_7d_re = _readings_attr("_WIN_7D_RE", _WIN_7D_RE)
    return {"5h": min_pct(win_5h_re, detail), "7d": min_pct(win_7d_re, detail)}


def _has_unparsable_window_segment(detail: str, key: str) -> bool:
    pat = _readings_attr("_WINDOW_SEG_PATTERNS", _WINDOW_SEG_PATTERNS).get(key)
    if pat is None:
        return False
    pct_token = _readings_attr("_pct_token", _pct_token)
    return any(
        (m := pat.match(seg.strip())) is not None and pct_token(m.group(1)) is None
        for seg in detail.split("·")
    )


def _has_positive_primary_credit(windows: Mapping[str, Any]) -> bool:
    for key in ("total_credits", "credits"):
        val = windows.get(key)
        if _is_finite_num(val) and val > 0:
            return True
    return False


def _extra_credits_zero_exhausts(windows: Mapping[str, Any], req_windows: Sequence[str] = ()) -> bool:
    val = windows.get("extra_credits")
    if not (_is_finite_num(val) and val == 0):
        return False
    return ("extra_credits" in req_windows) or (not _has_positive_primary_credit(windows))


def _parse_cursor_models_pct(detail: str) -> Optional[Any]:
    min_over = _readings_attr("_min_over", _min_over)
    cursor_re = _readings_attr("_CURSOR_MODELS_RE", _CURSOR_MODELS_RE)
    pct_token = _readings_attr("_pct_token", _pct_token)
    return min_over(cursor_re, detail, pct_token)


def _parse_balance_value(detail: str) -> Optional[float]:
    m = _readings_attr("_BALANCE_RE", _BALANCE_RE).search(detail)
    if not m:
        return None
    try:
        value = float(m.group(1).replace(",", "").replace("$", "").replace(" ", ""))
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _balance_window_value(balance: Optional[float]) -> Optional[float]:
    """Routing-ready balance window: finite and non-negative (<= 0 collapses to 0.0)."""
    if balance is None or not math.isfinite(balance):
        return None
    return float(balance) if balance > 0 else 0.0


def _apply_paid_balance_window(
    windows: Dict[str, Optional[Any]], req_windows: Sequence[str], balance: Optional[float],
) -> None:
    value = _balance_window_value(balance)
    if value is not None:
        windows["balance"] = value
    if not any(_std_window_key(req) in ("5h", "7d") for req in req_windows):
        for key in ("5h", "7d"):
            if windows.get(key) is None:
                windows.pop(key, None)


def _has_zero_key_window(
    lane: str,
    detail: str,
    windows: Dict[str, Optional[Any]],
    req_windows: Sequence[str] = (),
) -> bool:
    for key in _readings_attr("_ZERO_KEY_WINDOWS", _ZERO_KEY_WINDOWS):
        val = windows.get(key)
        if _is_finite_num(val) and val == 0:
            return True
    for req in req_windows:
        key = _std_window_key(req) or req
        val = windows.get(key)
        if _is_finite_num(val) and val <= 0:
            return True
    if _extra_credits_zero_exhausts(windows, req_windows):
        return True
    if lane == "cursor" and _readings_attr("_CURSOR_TOTAL_ZERO_RE", _CURSOR_TOTAL_ZERO_RE).search(detail):
        return True
    min_pct = _readings_attr("_min_pct", _min_pct)
    weekly_sub_re = _readings_attr("_WIN_WEEKLY_SUBBUCKET_RE", _WIN_WEEKLY_SUBBUCKET_RE)
    if min_pct(weekly_sub_re, detail) == 0:
        return True
    cm = windows.get("cursor_models")
    if cm is None:
        cm = _readings_attr("_parse_cursor_models_pct", _parse_cursor_models_pct)(detail)
    return _is_finite_num(cm) and cm == 0


def _norm_agy_win_name(win: str) -> str:
    low = (win or "").strip().lower()
    if low in ("5h", "5 hours"):
        return "5h"
    if low in ("weekly", "7d", "7 days"):
        return "weekly"
    return low


def _parse_agy_named_window_pct(detail: str, named_window: str) -> Optional[Any]:
    if "/" not in named_window:
        return None
    target_group, target_win = named_window.rsplit("/", 1)
    target_key = (target_group.strip().lower(), _norm_agy_win_name(target_win))
    _match, win_part = _agy_parts(detail)
    agy_win_re = _readings_attr("_AGY_WIN_RE", _AGY_WIN_RE)
    parse_pct = _readings_attr("_parse_pct_number", _parse_pct_number)
    vals = []
    for seg in win_part.split("·"):
        matched = agy_win_re.match(seg.strip())
        if not matched:
            continue
        seg_key = (matched.group("group").strip().lower(), _norm_agy_win_name(matched.group("win")))
        if seg_key != target_key:
            continue
        raw_val = matched.group("val").strip()
        if not raw_val.endswith("%"):
            return None
        parsed = parse_pct(raw_val)
        if parsed is None:
            return None
        vals.append(parsed)
    return min(vals) if vals else None


def _configured_window_ok(
    req: str,
    detail: str,
    windows: Mapping[str, Any],
    probed_keys: AbstractSet[str] = frozenset(),
) -> bool:
    key = _std_window_key(req)
    has_unparsable = _readings_attr("_has_unparsable_window_segment", _has_unparsable_window_segment)
    if key:
        val = windows.get(key)
        return (
            _is_finite_num(val) and val > 0
            and (key in probed_keys or not has_unparsable(detail, key))
        )
    if req in _readings_attr("_EXTRA_SEGMENT_WINDOWS", _EXTRA_SEGMENT_WINDOWS):
        val = windows.get(req)
        return (
            _is_finite_num(val) and val > 0
            and not has_unparsable(detail, req)
        )
    if req == "cursor_models":
        cursor = windows.get("cursor_models")
        cursor = _readings_attr("_parse_cursor_models_pct", _parse_cursor_models_pct)(detail) if cursor is None else cursor
        return _is_finite_num(cursor) and cursor > 0
    if req == "balance":
        balance = _readings_attr("_parse_balance_value", _parse_balance_value)(detail)
        return _is_finite_num(balance) and balance > 0
    if req in _readings_attr("KNOWN_AGY_GROUP_WINDOWS", KNOWN_AGY_GROUP_WINDOWS):
        pct = _readings_attr("_parse_agy_named_window_pct", _parse_agy_named_window_pct)(detail, req)
        return _is_finite_num(pct) and pct > 0
    return False


def _required_windows_satisfied(
    req_windows: Sequence[str],
    detail: str,
    windows: Dict[str, Optional[Any]],
    probed_keys: AbstractSet[str] = frozenset(),
) -> bool:
    win_ok = _readings_attr("_configured_window_ok", _configured_window_ok)
    return bool(req_windows) and all(win_ok(req, detail, windows, probed_keys) for req in req_windows)


def _extract_capacity_generated_at(text: str) -> Optional[datetime]:
    header_ts_re = _readings_attr("_HEADER_TS_RE", _HEADER_TS_RE)
    parse_iso_fn = _readings_attr("_parse_iso", _parse_iso)
    for line in text.splitlines()[:5]:
        m = header_ts_re.search(line)
        if m:
            return parse_iso_fn(m.group(1))
    return None


def _normalize_account_handle(raw: str) -> Optional[str]:
    text = (raw or "").strip()
    if not text or text == "-":
        return None
    handle = _readings_attr("_sanitize_handle", _sanitize_handle)(text)
    strict_tok = _readings_attr("strict_reading_token", strict_reading_token)
    if handle == "unknown" or not strict_tok(handle):
        return None
    return handle


def _window_reading(window: str, detail: str, windows: Mapping[str, Any]) -> Any:
    if window in _readings_attr("KNOWN_AGY_GROUP_WINDOWS", KNOWN_AGY_GROUP_WINDOWS):
        return _readings_attr("_parse_agy_named_window_pct", _parse_agy_named_window_pct)(detail, window)
    return windows.get(_std_window_key(window) or window)


def _availability_reason(row, status, threshold, required_windows, detail):
    reason = _readings_attr("_STATUS_UNAVAILABLE", _STATUS_UNAVAILABLE).get(status)
    if reason is None and row["state"] == "exhausted":
        return "low_headroom"
    if reason is None and (row["state"] != "enough" or threshold is None):
        return "unknown"
    if reason is not None:
        return reason
    window_reading = _readings_attr("_window_reading", _window_reading)
    for window in required_windows:
        if window == "balance":
            continue
        value = window_reading(window, detail, row["windows"])
        if value is None:
            return "unknown"
        if value < threshold:
            return "low_headroom"
    return None


def _mark_capacity_availability(row, status, threshold, required_windows, detail):
    reason = _readings_attr("_availability_reason", _availability_reason)(row, status, threshold, required_windows, detail)
    if reason is not None:
        row["capacity_unavailable"] = reason


def restrict_lane_accounts(lane, accounts, *, fresh, now_dt, capacity_fresh):
    if "account_ref" not in lane:
        logging.getLogger("workro.readings").debug("lane %s: no_account_ref", lane["id"])
        return accounts, None
    bound = [row for row in accounts if row.get("account") == lane["account_ref"]]
    if not fresh or now_dt is None or capacity_fresh is not True or not bound:
        return [], "reading_stale"
    if len(bound) != 1:
        return [], "unknown"
    row = bound[0]
    parse_iso_fn = _readings_attr("_parse_iso", _parse_iso)
    reset_at = parse_iso_fn(row["reset_at"]) if row.get("reset_at") is not None else None
    if row.get("reset_at") is not None and (reset_at is None or reset_at <= now_dt):
        return [], "reading_stale"
    reason = row.get("capacity_unavailable")
    if reason in ("paused", "low_headroom", "unknown"):
        return [], reason
    if "capacity_unavailable" in row or row.get("state") != "enough":
        return [], "unknown"
    return bound, None


def parse_capacity_summary(
    text: str,
    now: Optional[datetime] = None,
    freshness_s: int = DEFAULT_FRESHNESS_S,
    readings_map: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    parser = _readings_attr("_parse_capacity_summary_with_meta", _parse_capacity_summary_with_meta)
    accounts, _gen_at, _fresh = parser(
        text, now=now, freshness_s=freshness_s, readings_map=readings_map
    )
    return accounts


def _channel_meta_row(
    lane: str,
    family: str,
    group: str,
    paid: bool,
    readings_map: Any,
    *,
    required_windows: Optional[Tuple[str, ...]] = None,
) -> Dict[str, Any]:
    if required_windows is None:
        required_windows = _readings_attr("_parse_lane_required_windows", _parse_lane_required_windows)(
            lane, paid, readings_map
        )
    return {
        "lane": lane,
        "family": family,
        "group": group,
        "paid": paid,
        "required_windows": required_windows,
    }


def _resolve_channel_meta(
    raw_channel: str,
    readings_map: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    rmap = readings_map or {}
    rmap_valid = isinstance(readings_map, dict) and bool(readings_map.get("valid"))
    sub_lanes = _readings_attr("SUBSCRIPTION_LANES", SUBSCRIPTION_LANES)
    providers = _as_dict(rmap, "providers")
    if raw_channel in providers:
        spec = providers[raw_channel]
        lane = spec["lane"]
        paid = False if lane in sub_lanes else spec["paid"]
        req: Optional[Tuple[str, ...]] = None
        if rmap_valid and "required_windows" in spec:
            req = _window_tuple(spec["required_windows"])
        if req is None and rmap_valid:
            lanes_cfg = _as_dict(rmap, "lanes")
            lcfg = lanes_cfg.get(lane) if isinstance(lanes_cfg.get(lane), dict) else {}
            if "required_windows" in lcfg:
                req = _window_tuple(lcfg["required_windows"])
        if req is None:
            req = ("balance",) if paid else ()
        return _channel_meta_row(
            lane, spec["family"], spec["group"], paid, rmap, required_windows=req,
        )
    supported_set = _readings_attr("SUPPORTED_LANE_SET", SUPPORTED_LANE_SET)
    if raw_channel not in supported_set:
        return None
    lanes_cfg = _as_dict(rmap, "lanes")
    lcfg = lanes_cfg.get(raw_channel) if isinstance(lanes_cfg.get(raw_channel), dict) else {}
    lane_meta = _readings_attr("LANE_META", LANE_META)
    def_family, def_group, def_paid = lane_meta[raw_channel]
    return _channel_meta_row(
        raw_channel,
        lcfg.get("family", def_family),
        lcfg.get("group", def_group),
        lcfg.get("paid", def_paid),
        rmap,
    )


def _summary_7d_missing_or_unknown(detail: str, windows: Mapping[str, Any]) -> bool:
    has_unparsable = _readings_attr("_has_unparsable_window_segment", _has_unparsable_window_segment)
    return windows.get("7d") is None or has_unparsable(detail, "7d")


def _orca_oauth_probe_meta(readings_map: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(readings_map, dict) or not readings_map.get("valid"):
        return None
    meta = _readings_attr("_resolve_channel_meta", _resolve_channel_meta)("codex", readings_map)
    if meta is None:
        return None
    family, group = meta.get("family"), meta.get("group")
    if (not isinstance(family, str) or not family or family == "unknown"
            or not isinstance(group, str) or not group or group == "unknown"):
        return None
    return meta


def _parse_epoch_ms(raw: Any) -> Optional[datetime]:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw <= 0:
        return None
    dt_cls = _readings_attr("datetime", datetime)
    try:
        dt = dt_cls.fromtimestamp(float(raw) / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return None if dt.year < 2000 else dt


def _parse_orca_oauth_window(raw_win: Any) -> Tuple[Optional[Any], Optional[datetime], bool]:
    if not isinstance(raw_win, dict):
        return None, None, True
    used = raw_win.get("usedPercent")
    if isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(used) or used < 0:
        return None, None, True
    rem_f = max(0.0, round(100.0 - float(used), 6))
    rem: Any = int(rem_f) if rem_f.is_integer() else rem_f
    raw_reset = raw_win.get("resetsAt")
    if raw_reset is None:
        return None, None, True
    reset_dt = _readings_attr("_parse_epoch_ms", _parse_epoch_ms)(raw_reset)
    if reset_dt is None:
        return None, None, True
    return rem, reset_dt, False


def _build_orca_oauth_row(
    account_id: Any,
    rl_obj: Any,
    now_dt: datetime,
    meta: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    raw_id = account_id.strip() if type(account_id) is str else ""
    if not raw_id:
        return None
    norm_handle = _readings_attr("_normalize_account_handle", _normalize_account_handle)
    handle = norm_handle("orca_oauth/%s" % raw_id)
    if handle is None:
        return None
    status = rl_obj.get("status") if isinstance(rl_obj, dict) else None
    status_ok = type(status) is str and status == "ok"
    parse_win = _readings_attr("_parse_orca_oauth_window", _parse_orca_oauth_window)
    rem_5h, reset_5h, bad_5h = parse_win(rl_obj.get("session") if isinstance(rl_obj, dict) else None)
    rem_7d, reset_7d, bad_7d = parse_win(rl_obj.get("weekly") if isinstance(rl_obj, dict) else None)
    windows: Dict[str, Any] = {}
    if rem_5h is not None:
        windows["5h"] = rem_5h
    if rem_7d is not None:
        windows["7d"] = rem_7d
    resets = [dt for dt in (reset_5h, reset_7d) if dt is not None]
    iso_utc = _readings_attr("_iso_utc", _iso_utc)
    reset_at = iso_utc(min(resets)) if resets else None
    any_reset_passed = any(dt <= now_dt for dt in resets)
    windows_valid = not bad_5h and not bad_7d and rem_5h is not None and rem_7d is not None
    if not status_ok or not windows_valid or any_reset_passed:
        state = "unknown"
    elif rem_5h <= 0 or rem_7d <= 0:
        exhausted_resets_ok = (
            (rem_5h > 0 or (reset_5h is not None and reset_5h > now_dt))
            and (rem_7d > 0 or (reset_7d is not None and reset_7d > now_dt))
        )
        state = "exhausted" if exhausted_resets_ok else "unknown"
    else:
        state = "enough"
    make_account = _readings_attr("_make_account", _make_account)
    row = make_account(
        lane="codex",
        account=handle,
        state=state,
        family=meta["family"],
        group=meta["group"],
        paid=False,
        windows=windows,
        reset_at=reset_at,
    )
    row["account_source"] = _readings_attr("ORCA_OAUTH_ACCOUNT_SOURCE", ORCA_OAUTH_ACCOUNT_SOURCE)
    if state != "enough":
        row["capacity_unavailable"] = "low_headroom" if state == "exhausted" else "unknown"
    return row


def _parse_orca_oauth_accounts(
    raw_stdout: str,
    now_dt: datetime,
    meta: Dict[str, Any],
) -> Optional[List[Dict[str, Any]]]:
    if not isinstance(raw_stdout, str) or not raw_stdout.strip():
        return None
    try:
        doc = json.loads(raw_stdout)
    except (ValueError, RecursionError):
        return None
    if not isinstance(doc, dict) or doc.get("ok") is not True:
        return None
    result = doc.get("result")
    if not isinstance(result, dict):
        return None
    codex_obj = result.get("codex")
    rate_limits = result.get("rateLimits")
    if not isinstance(codex_obj, dict) or not isinstance(rate_limits, dict):
        return None
    raw_accounts = codex_obj.get("accounts")
    if not isinstance(raw_accounts, list):
        return None
    excluded_ids = _readings_attr("_ORCA_OAUTH_EXCLUDED_IDS", _ORCA_OAUTH_EXCLUDED_IDS)
    managed_ids = set()
    for entry in raw_accounts:
        if not isinstance(entry, dict):
            continue
        aid = entry.get("id") if type(entry.get("id")) is str else entry.get("accountId")
        if type(aid) is str:
            cleaned = aid.strip()
            if cleaned and cleaned.lower() not in excluded_ids:
                managed_ids.add(cleaned)
    rows: List[Dict[str, Any]] = []
    seen_handles = set()
    build_row = _readings_attr("_build_orca_oauth_row", _build_orca_oauth_row)

    def _add_entry(aid: Any, rl: Any) -> None:
        built = build_row(aid, rl, now_dt, meta)
        if built is None or built["account"] in seen_handles:
            return
        seen_handles.add(built["account"])
        rows.append(built)

    active_id = codex_obj.get("activeAccountId")
    active_rl = rate_limits.get("codex")
    if type(active_id) is str and active_id.strip() in managed_ids and isinstance(active_rl, dict):
        _add_entry(active_id.strip(), active_rl)
    inactive = rate_limits.get("inactiveCodexAccounts")
    if inactive is not None:
        if not isinstance(inactive, list):
            return None
        for entry in inactive:
            if not isinstance(entry, dict):
                continue
            aid = entry.get("accountId") if type(entry.get("accountId")) is str else entry.get("id")
            if type(aid) is not str or aid.strip() not in managed_ids:
                continue
            rl = entry.get("rateLimits") if isinstance(entry.get("rateLimits"), dict) else entry
            _add_entry(aid.strip(), rl)
    return rows


def _merge_probed_accounts(
    accounts: List[Dict[str, Any]],
    probed_rows: Sequence[Dict[str, Any]],
) -> None:
    existing = {(row.get("lane"), row.get("account")) for row in accounts if isinstance(row, dict)}
    for row in probed_rows:
        pair = (row.get("lane"), row.get("account"))
        if pair in existing:
            continue
        existing.add(pair)
        accounts.append(row)


def _parse_claude_usage_probe(raw_stdout: str) -> Optional[Any]:
    if not isinstance(raw_stdout, str) or not raw_stdout.strip():
        return None
    try:
        doc = json.loads(raw_stdout)
    except (ValueError, RecursionError):
        return None
    if not isinstance(doc, dict) or doc.get("is_error") is True:
        return None
    result = doc.get("result")
    if type(result) is not str or not result.strip():
        return None
    head_re = _readings_attr("_CLAUDE_PROBE_WEEK_ALL_HEAD_RE", _CLAUDE_PROBE_WEEK_ALL_HEAD_RE)
    used_re = _readings_attr("_CLAUDE_PROBE_USED_RE", _CLAUDE_PROBE_USED_RE)
    parse_pct = _readings_attr("_parse_pct_number", _parse_pct_number)
    found: Optional[Any] = None
    for raw_line in result.splitlines():
        head = head_re.match(raw_line.strip())
        if head is None:
            continue
        used_match = used_re.match(head.group("rest").strip())
        if used_match is None:
            return None
        used = parse_pct(used_match.group("pct"))
        if used is None:
            return None
        rem = round(100.0 - float(used), 6)
        remaining: Any = int(rem) if rem.is_integer() else rem
        if found is not None and found != remaining:
            return None
        found = remaining
    return found


def _probe_supplied_required_windows(
    req_windows: Sequence[str],
    probed_keys: AbstractSet[str],
) -> bool:
    return bool(req_windows) and bool(probed_keys) and all(
        _std_window_key(req) in probed_keys for req in req_windows
    )


def _capacity_lane_row(
    meta,
    account,
    detail,
    status,
    reset_at,
    threshold,
    claude_7d_probe: Optional[Callable[[], Optional[Any]]] = None,
):
    lane = meta["lane"]
    sub_lanes = _readings_attr("SUBSCRIPTION_LANES", SUBSCRIPTION_LANES)
    paid = False if lane in sub_lanes else meta["paid"]
    windows = _readings_attr("_parse_standard_windows", _parse_standard_windows)(detail)
    probed_keys: AbstractSet[str] = frozenset()
    summary_7d_missing = _readings_attr("_summary_7d_missing_or_unknown", _summary_7d_missing_or_unknown)
    if lane == "claude" and claude_7d_probe is not None and summary_7d_missing(detail, windows):
        probed_7d = claude_7d_probe()
        if probed_7d is not None:
            windows["7d"] = probed_7d
            probed_keys = frozenset({"7d"})
    req_windows = meta["required_windows"]
    merge_segments = _readings_attr("_merge_segment_windows", _merge_segment_windows)
    invalid = merge_segments(lane, detail, windows, req_windows, probed_keys)
    if "cursor_models" in req_windows:
        cursor_models = _readings_attr("_parse_cursor_models_pct", _parse_cursor_models_pct)(detail)
        if cursor_models is not None:
            _note_min(windows, "cursor_models", cursor_models)
    if (lane in sub_lanes or not paid) and "balance" in req_windows:
        req_windows = ()
    parse_balance = _readings_attr("_parse_balance_value", _parse_balance_value)
    balance = parse_balance(detail) if (paid and "balance" in req_windows) else None
    has_zero = _readings_attr("_has_zero_key_window", _has_zero_key_window)
    zero = has_zero(lane, detail, windows, req_windows=req_windows) or (balance is not None and balance <= 0)
    if paid and "balance" in req_windows:
        _readings_attr("_apply_paid_balance_window", _apply_paid_balance_window)(windows, req_windows, balance)
    probe_supplied = _readings_attr("_probe_supplied_required_windows", _probe_supplied_required_windows)
    eff_status = (
        "可用"
        if lane == "claude" and status == "未知" and probe_supplied(req_windows, probed_keys)
        else status
    )
    req_satisfied = _readings_attr("_required_windows_satisfied", _required_windows_satisfied)
    if invalid:
        state = "unknown"
    elif zero or eff_status in ("暂停", "余量低"):
        state = "exhausted"
    elif eff_status == "可用":
        state = "enough" if req_satisfied(req_windows, detail, windows, probed_keys=probed_keys) else "unknown"
    else:
        state = "unknown"
    make_account = _readings_attr("_make_account", _make_account)
    row = make_account(
        lane=lane, account=account, state=state, family=meta["family"], group=meta["group"],
        paid=paid, windows=windows, reset_at=reset_at,
    )
    _readings_attr("_mark_capacity_availability", _mark_capacity_availability)(row, eff_status, threshold, req_windows, detail)
    return row


def _parse_capacity_summary_with_meta(
    text: str, now: Optional[datetime] = None, freshness_s: int = DEFAULT_FRESHNESS_S,
    readings_map: Optional[Dict[str, Any]] = None,
    claude_7d_probe: Optional[Callable[[], Optional[Any]]] = None,
) -> Tuple[List[Dict[str, Any]], Optional[datetime], bool]:
    now_dt = _readings_attr("_now_utc", _now_utc)(now)
    map_invalid = isinstance(readings_map, dict) and readings_map.get("valid") is False
    effective_map = None if map_invalid else readings_map
    generated_at = _readings_attr("_extract_capacity_generated_at", _extract_capacity_generated_at)(text or "")
    is_fresh = _readings_attr("_is_fresh_at", _is_fresh_at)(generated_at, now_dt, freshness_s)
    lines = (text or "").splitlines()
    threshold_re = _readings_attr("_HEADER_THRESHOLD_RE", _HEADER_THRESHOLD_RE)
    threshold_match = threshold_re.search("\n".join(lines[:5]))
    parse_pct = _readings_attr("_parse_pct_number", _parse_pct_number)
    threshold = parse_pct(threshold_match.group(1)) if threshold_match else None
    table_start = next(
        (idx + 1 for idx, line in enumerate(lines) if line.strip().startswith("通道") and "账户" in line and "状态" in line),
        None,
    )
    if table_start is None:
        return [], generated_at, False
    probe_ran = False
    probed_claude_7d: Optional[Any] = None

    def get_probed_claude_7d() -> Optional[Any]:
        nonlocal probe_ran, probed_claude_7d
        if not probe_ran:
            probe_ran = True
            if is_fresh and not map_invalid and claude_7d_probe is not None:
                probed_claude_7d = claude_7d_probe()
        return probed_claude_7d

    resolve_meta = _readings_attr("_resolve_channel_meta", _resolve_channel_meta)
    norm_handle = _readings_attr("_normalize_account_handle", _normalize_account_handle)
    parse_reset = _readings_attr("_parse_reset_at", _parse_reset_at)
    parse_agy = _readings_attr("_parse_agy_row", _parse_agy_row)
    mark_avail = _readings_attr("_mark_capacity_availability", _mark_capacity_availability)
    lane_row = _readings_attr("_capacity_lane_row", _capacity_lane_row)
    make_account = _readings_attr("_make_account", _make_account)
    row_tail_re = _readings_attr("_ROW_TAIL_RE", _ROW_TAIL_RE)

    accounts: List[Dict[str, Any]] = []
    ref_dt = generated_at or now_dt
    for line in lines[table_start:]:
        stripped = line.strip()
        if not stripped or stripped.startswith(("按服务商", "异常")):
            break
        parts = stripped.split(None, 2)
        meta = resolve_meta(parts[0], effective_map) if parts and parts[0] != "*" else None
        account = norm_handle(parts[1]) if meta is not None and len(parts) >= 2 else None
        if account is None:
            continue
        tail = row_tail_re.match(parts[2]) if len(parts) >= 3 else None
        if tail is None:
            accounts.append(make_account(
                lane=meta["lane"], account=account, state="unknown",
                family=meta["family"], group=meta["group"], paid=meta["paid"],
            ))
            continue
        detail, status = tail.group("detail").strip(), tail.group("status")
        reset_at = parse_reset(tail.group("reset"), ref_dt)
        if meta["lane"] == "agy":
            rows = parse_agy(account, detail, status, reset_at, req_windows=meta["required_windows"])
            for row in rows:
                mark_avail(row, status, threshold, meta["required_windows"], detail)
            accounts.extend(rows)
            continue
        accounts.append(lane_row(
            meta, account, detail, status, reset_at, threshold,
            claude_7d_probe=get_probed_claude_7d if (is_fresh and not map_invalid and claude_7d_probe is not None) else None,
        ))
    if not is_fresh or map_invalid:
        _readings_attr("_force_unknown", _force_unknown)(accounts)
    return accounts, generated_at, (is_fresh and not map_invalid)


def _normalize_key_allow_why(allowed_val: Optional[bool], raw_why: Any) -> str:
    if allowed_val is None or type(raw_why) is not str:
        return "unknown"
    if allowed_val is True:
        return "served" if raw_why == "served" else "unknown"
    if allowed_val is False:
        return raw_why if raw_why in ("not_served", "not_in_catalog") else "unknown"
    return "unknown"


def _key_allow_row(key: str, account: str, model: str, allowed: Optional[bool], why: str) -> Dict[str, Any]:
    return {"key": key, "account": account, "model": model, "allowed": allowed, "why": why}


def _build_key_allow(
    accounts: Sequence[Dict[str, Any]], is_fresh: bool,
    key_allow_provider: Optional[Callable[[Sequence[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    key_allow_row = _readings_attr("_key_allow_row", _key_allow_row)
    if key_allow_provider is not None:
        try:
            raw_rows = key_allow_provider(accounts)
        except ConfigFileError:
            raise
        except Exception:
            raw_rows = None
        if isinstance(raw_rows, list):
            sensitive_fn = _readings_attr("_sensitive_string_reason", _sensitive_string_reason)
            sanitize_fn = _readings_attr("_sanitize_handle", _sanitize_handle)
            norm_why = _readings_attr("_normalize_key_allow_why", _normalize_key_allow_why)
            out: List[Dict[str, Any]] = []
            for row in raw_rows:
                if not isinstance(row, dict):
                    continue
                allowed_val = row.get("allowed")
                if not is_fresh or not isinstance(allowed_val, bool):
                    allowed_val = None
                model_val = str(row.get("model") or "*").strip()
                if sensitive_fn(model_val) is not None:
                    model_val = "*"
                out.append(key_allow_row(
                    sanitize_fn(str(row.get("key") or "unknown")),
                    sanitize_fn(str(row.get("account") or "unknown")),
                    model_val or "*", allowed_val, norm_why(allowed_val, row.get("why")),
                ))
            return out
    seen, rows = set(), []
    for acct in accounts:
        pair = (acct["lane"], acct["account"])
        if pair in seen:
            continue
        seen.add(pair)
        rows.append(key_allow_row("unknown", acct["account"], "%s/*" % acct["lane"], None, "unknown"))
    return rows


def _gateway_key(raw: Any, group: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    if isinstance(raw, str) and "/" in raw:
        gname, win = raw.rsplit("/", 1)
        if raw in _readings_attr("KNOWN_AGY_GROUP_WINDOWS", KNOWN_AGY_GROUP_WINDOWS) or (gname and not win):
            if group not in (None, gname):
                return None, None
            if not win:
                return None, gname
            return ("5h" if win.lower().startswith("5") else "7d"), gname
    if not isinstance(raw, str):
        return None, None
    return _readings_attr("_GATEWAY_WINDOW_KEYS", _GATEWAY_WINDOW_KEYS).get(raw.strip().lower()), None


def _finite_nonneg(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    number = float(val)
    if number != number or number < 0 or number == float("inf"):
        return None
    return number


def _finite_negative(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    number = float(val)
    return number == number and number != float("-inf") and number < 0


def _gateway_number(row: Mapping[str, Any], key: Optional[str]) -> Optional[Any]:
    if key == "balance":
        return _finite_nonneg(row.get("balance"))
    number = _finite_nonneg(None if key is None else row.get("remaining"))
    if number is None:
        return None
    scaled = number * 100.0
    if scaled > 100:
        return None
    return int(scaled) if scaled.is_integer() else scaled


def _note_read(reads: Dict[Any, Any], key: Any, moment: Optional[datetime]) -> None:
    if key not in reads:
        reads[key] = moment
        return
    reads[key] = None if reads[key] is None or moment is None else min(reads[key], moment)


def _gateway_source_ok(sources: Any, name: str) -> bool:
    state = sources.get(name) if isinstance(sources, dict) else None
    return isinstance(state, dict) and state.get("status") == "ok"


def _claude_gateway_probe_meta(readings_map: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(readings_map, dict) or not readings_map.get("valid"):
        return None
    lookup_req = _readings_attr("_lookup_lane_required_windows", _lookup_lane_required_windows)
    probe_supplied = _readings_attr("_probe_supplied_required_windows", _probe_supplied_required_windows)
    req_windows = lookup_req("claude", readings_map)
    if not req_windows or not probe_supplied(req_windows, frozenset({"7d"})):
        return None
    return _readings_attr("_resolve_channel_meta", _resolve_channel_meta)("claude", readings_map)


def _claude_gateway_account(
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    from .policy import read_optional_config_object

    cfg_dir = _readings_attr("resolve_config_dir", resolve_config_dir)(config_dir=config_dir, env=env)
    try:
        doc = read_optional_config_object(cfg_dir / "lanes.json")
    except ConfigFileError:
        return "claude"
    lanes = doc.get("lanes") if isinstance(doc, dict) else None
    strict_tok = _readings_attr("strict_reading_token", strict_reading_token)
    found: List[str] = []
    for lane in lanes if isinstance(lanes, list) else ():
        if not isinstance(lane, dict):
            continue
        kind = lane.get("account_lane")
        if kind is None and lane.get("agent") == "claude":
            kind = "claude"
        if kind != "claude" or "account_ref" not in lane:
            continue
        ref = lane.get("account_ref")
        if type(ref) is not str or ref == "unknown" or not strict_tok(ref):
            return "claude"
        if ref not in found:
            found.append(ref)
    return found[0] if len(found) == 1 else "claude"


def _gateway_claude_row(
    meta: Dict[str, Any],
    account: str,
    probed_7d: Optional[Any],
) -> Dict[str, Any]:
    if probed_7d is None:
        state, windows, unavail = "unknown", {}, "unknown"
    elif probed_7d <= 0:
        state, windows, unavail = "exhausted", {"7d": probed_7d}, "low_headroom"
    else:
        state, windows, unavail = "enough", {"7d": probed_7d}, None
    make_account = _readings_attr("_make_account", _make_account)
    row = make_account(
        lane="claude",
        account=account,
        state=state,
        family=meta["family"],
        group=meta["group"],
        paid=False,
        windows=windows,
        reset_at=None,
    )
    if unavail is not None:
        row["capacity_unavailable"] = unavail
    return row


def _accounts_from_gateway_snapshot(
    snap: Dict[str, Any], readings_map: Optional[Dict[str, Any]], now_dt: datetime, freshness_s: int,
    claude_7d_probe: Optional[Callable[[], Optional[Any]]] = None,
    claude_account: Optional[str] = None,
    config_dir: Optional[Any] = None,
    orca_oauth_runner: Optional[Callable[..., Any]] = None,
) -> Tuple[List[Dict[str, Any]], Optional[datetime], bool]:
    from . import gateway_snapshot

    resolve_meta = _readings_attr("_resolve_channel_meta", _resolve_channel_meta)
    norm_handle = _readings_attr("_normalize_account_handle", _normalize_account_handle)
    is_fresh_at = _readings_attr("_is_fresh_at", _is_fresh_at)
    make_account = _readings_attr("_make_account", _make_account)
    sub_lanes = _readings_attr("SUBSCRIPTION_LANES", SUBSCRIPTION_LANES)
    gw_source_ok = _readings_attr("_gateway_source_ok", _gateway_source_ok)
    gw_key = _readings_attr("_gateway_key", _gateway_key)
    gw_number = _readings_attr("_gateway_number", _gateway_number)
    infer_family = _readings_attr("_infer_agy_family", _infer_agy_family)
    iso_utc = _readings_attr("_iso_utc", _iso_utc)
    strict_tok = _readings_attr("strict_reading_token", strict_reading_token)

    sources = snap.get("sources") if isinstance(snap, dict) else None
    rows = snap.get("quota") if isinstance(snap, dict) else None
    grouped: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    read_times: List[datetime] = []
    fresh_times: List[datetime] = []
    if isinstance(rows, list) and (gw_source_ok(sources, "quota") or gw_source_ok(sources, "agy")):
        for row in rows:
            if not isinstance(row, dict) or row.get("source") != "measured":
                continue
            raw_channel = str(row.get("channel") or "")
            meta = resolve_meta(raw_channel, readings_map)
            account = None if meta is None else norm_handle(str(row.get("account") or ""))
            if meta is None or account is None:
                continue
            read_at = gateway_snapshot.parse_time(row.get("read_at"))
            key, gname = gw_key("balance" if row.get("kind") == "balance" else row.get("window"))
            group = gname or meta["group"]
            bucket = grouped.setdefault((meta["lane"], account, group, raw_channel), {
                "meta": meta, "windows": {}, "held": False, "until": False, "resets": [], "reads": {}, "blocked": False, "times": [],
                "family": infer_family(group) if gname and meta["lane"] == "agy" else meta["family"],
            })
            if "required" not in bucket:
                bucket["required"] = tuple(gw_key(name, group)[0] for name in meta["required_windows"])
            if read_at is not None:
                bucket["times"].append(read_at)
            if row.get("unhealthy") is True or (row.get("kind") != "balance" and row.get("window") is None):
                bucket["blocked"] = True
            # norm_quota can round a small negative percentage to -0.0.
            if (key == "extra_credits" and key not in bucket["required"]
                    and row.get("remaining") == 0 and math.copysign(1, row["remaining"]) < 0):
                bucket["blocked"] = True
                continue
            # norm_quota also marks a zero window held. Evaluate that case against
            # the primary credits after all windows have been collected.
            zero_extra = (key == "extra_credits" and row.get("kind") == "subscription"
                          and row.get("remaining") == 0 and not row.get("held_why"))
            if row.get("held") is True and not zero_extra:
                bucket["held"] = True
            bucket["until"] = bucket["until"] or row.get("held_why") == "until"
            reset = gateway_snapshot.parse_time(row.get("resets_at"))
            if reset is not None:
                bucket["resets"].append(reset)
            if (key == "balance" and bucket["meta"]["paid"] is True and _finite_negative(row.get("balance"))
                    and is_fresh_at(read_at, now_dt, freshness_s)):
                # Only a fresh negative balance is a known fact; an untimed or stale one stays unknown.
                bucket["negative_balance"] = True
            number = gw_number(row, key)
            required = key is not None and key in bucket["required"]
            if (number is None and required and _negative_exhausts(meta["lane"], key)
                    and _finite_negative(row.get("remaining"))):
                number = 0
            if number is None:
                strict = meta["lane"] == "deepseek" or key in ("30d", "total_credits", "credits")
                if (required and strict) or key == "extra_credits":
                    bucket["blocked"] = True
                continue
            _note_min(bucket["windows"], key, number)
            _note_read(bucket["reads"], key, read_at)
    accounts: List[Dict[str, Any]] = []
    stale: List[Dict[str, Any]] = []
    for (lane, account, group, _channel), bucket in grouped.items():
        windows, req_keys = bucket["windows"], bucket["required"]
        req_ok = bool(req_keys) and all(
            key in windows and is_fresh_at(bucket["reads"].get(key), now_dt, freshness_s)
            for key in req_keys
        )
        nonpositive = (
            bucket["held"]
            or any(
                key != "extra_credits" and _is_finite_num(value) and value == 0
                for key, value in windows.items()
            )
            or _extra_credits_zero_exhausts(windows, req_keys)
        )
        # A missing, untimed, or stale required reading stays unknown and cannot borrow another account's clock.
        state = "unknown" if bucket["blocked"] or not req_ok else ("exhausted" if nonpositive else "enough")
        if bucket.get("negative_balance"):
            # A finite negative paid balance is a known fact: the row is exhausted and never routable.
            state, windows = "exhausted", {}
        paid = False if lane in sub_lanes else bucket["meta"]["paid"]
        built = make_account(
            lane=lane, account=account, state=state, family=bucket["family"], group=group,
            paid=paid, windows=windows,
            reset_at=iso_utc(min(bucket["resets"])) if bucket["resets"] else None,
        )
        if state != "enough":
            built["capacity_unavailable"] = ("paused" if bucket["until"] else "low_headroom") if state == "exhausted" else "unknown"
        accounts.append(built)
        # Each account is judged by its own oldest reading, never by that of another account.
        read_times.extend(bucket["times"])
        own_time = min(bucket["times"], default=None)
        if is_fresh_at(own_time, now_dt, freshness_s):
            fresh_times.append(own_time)
        elif own_time is not None:
            stale.append(built)
    gateway_ok = gw_source_ok(sources, "quota") or gw_source_ok(sources, "agy")
    primary_fresh_or_empty = bool(fresh_times) or not read_times
    claude_meta = (
        _readings_attr("_claude_gateway_probe_meta", _claude_gateway_probe_meta)(readings_map)
        if claude_7d_probe is not None and freshness_s > 0 and not any(a.get("lane") == "claude" for a in accounts)
        else None
    )
    if claude_meta is not None:
        probed_7d = claude_7d_probe()
        acct_handle = (
            claude_account
            if claude_account and claude_account != "unknown" and strict_tok(claude_account)
            else "claude"
        )
        accounts.append(_readings_attr("_gateway_claude_row", _gateway_claude_row)(claude_meta, acct_handle, probed_7d))
        if probed_7d is not None:
            fresh_times.append(now_dt)
    if gateway_ok and freshness_s > 0 and primary_fresh_or_empty:
        probe_orca = _readings_attr("_probe_orca_oauth_accounts", None)
        if probe_orca is None:
            from .readings_proc import _probe_orca_oauth_accounts as probe_orca
        probed = probe_orca(
            now_dt, readings_map, config_dir=config_dir, runner=orca_oauth_runner,
        )
        if probed:
            _readings_attr("_merge_probed_accounts", _merge_probed_accounts)(accounts, probed)
            fresh_times.append(now_dt)
    fresh = bool(fresh_times)
    generated = min(fresh_times or read_times, default=None)
    if not fresh:
        _readings_attr("_force_unknown", _force_unknown)(accounts)
    for row in stale if fresh else ():
        row.update(state="unknown", capacity_unavailable="unknown")
    return accounts, generated, fresh


_ORIG_ATTRS.update(globals())
