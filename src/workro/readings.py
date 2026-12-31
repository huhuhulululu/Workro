"""Resource readings snapshot for Workro routing (Python 3.9 stdlib only).

Produces the shared Readings snapshot JSON dict:
  - accounts: capacity-script summary when `WORKRO_CAPACITY_SCRIPT`, `local-exec.json` `entries.capacity_script`, or `capacity_script` is set; otherwise quota rows from `gateway_snapshot.fetch_snapshot`
  - key_allow: account gateway key->account/model allow list (unknown/null when unread)
  - local: Orca local active workers + external exec process count
  - remote_load: 1-minute load average of the shared remote host (cached briefly), present when
    local-exec.json has a remote dispatch entry; a failed read is recorded as missing with a reason
"""

from __future__ import annotations

from . import secret_patterns, sys_io
from .policy import ConfigFileError, read_config_object, resolve_config_dir
from .types import VALID_FAMILIES, strict_reading_token
import hashlib
import json
import logging
import math
import os
import re
import stat
import subprocess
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
DEFAULT_CAPACITY_TIMEOUT_S = 65
DEFAULT_CLAUDE_USAGE_TIMEOUT_S = 30.0
MAX_CLAUDE_USAGE_TIMEOUT_S = 30.0
DEFAULT_CLAUDE_USAGE_MAX_OUTPUT_BYTES = 256 * 1024
ORCA_OAUTH_ACCOUNT_SOURCE = "orca_oauth"
DEFAULT_ORCA_TIMEOUT_S = 30
DEFAULT_PS_TIMEOUT_S = 15
MAX_ORCA_PAGES = 10
MAX_FUTURE_SKEW_S = 60
_CLAUDE_PROBE_ENV_KEYS = ("PATH", "HOME", "USER", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE")

_TERMINAL_WORKER_STATES = frozenset({
    "succeeded", "failed", "stopped", "abandoned", "canceled", "cancelled", "closed",
    "done", "completed", "exited", "finished", "timeout", "timed_out",
})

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

# External process matching rules aligned with workflow scripts/cloud/local-run.sh (OPS-18).
_DIRECT_TARGETS = frozenset({"cursor-agent", "grok", "agy"})
_SHELL_INTERPS = frozenset({"sh", "bash", "zsh", "dash"})
_JS_INTERPS = frozenset({"node", "nodejs", "bun", "deno"})
_PY_INTERPS = frozenset({"python", "python3"})
_PERSISTENT_ACP_SUBCMDS = {
    "agy": ("acp",),
    "cursor-agent": ("acp",),
    "grok": ("agent",),
}
_CLI_TASK_FLAGS = {
    "agy": frozenset({"-p", "--print", "--prompt", "-i", "--prompt-interactive"}),
    "cursor-agent": frozenset({"-p", "--print"}),
}
_CLI_VALUE_FLAGS = {
    "agy": frozenset({
        "--add-dir", "--agent", "--conversation", "--effort", "--input-format", "--json-schema",
        "--log-file", "--mode", "--model", "--output-format", "--print-timeout", "--project", "--settings", "-r",
    }),
    "cursor-agent": frozenset({
        "--api-key", "-H", "--header", "-e", "--endpoint", "--output-format", "--mode", "--model",
        "--sandbox", "--workspace", "--add-dir", "--plugin-dir", "-w", "--worktree", "--worktree-base", "--resume",
    }),
}
_GLOBAL_TASK_MARKER_TOKENS = frozenset({
    "-p", "--print", "--prompt", "--prompt-interactive", "--prompt-file", "--message",
})
_GLOBAL_TASK_MARKER_PREFIXES = ("--prompt=", "--print=", "--message=")
_LANE_SPEC_KEYS = frozenset({"group", "family", "paid", "required_windows", "model_families"})
_PROVIDER_SPEC_KEYS = frozenset({"lane", "family", "group", "paid", "required_windows"})
_STATUS_UNAVAILABLE = {"暂停": "paused", "余量低": "low_headroom", "未知": "unknown"}
_AGY_BREAKDOWN_STATE = {"确认够用": "enough", "确认不够": "exhausted"}

RunCmdFn = Callable[[Sequence[str], Optional[float], Optional[Dict[str, str]]], Tuple[int, str]]


def _as_dict(doc: Any, key: str) -> Dict[str, Any]:
    value = doc.get(key) if isinstance(doc, dict) else None
    return value if isinstance(value, dict) else {}


def _window_tuple(raw: Any) -> Optional[Tuple[str, ...]]:
    return tuple(raw) if isinstance(raw, (list, tuple)) and raw else None


def _stripped(value: Any) -> Optional[str]:
    text = value.strip() if isinstance(value, str) else ""
    return text or None


def _known_family(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value in VALID_FAMILIES else None


def _paid_allowed(lane: str, paid: Any) -> bool:
    return isinstance(paid, bool) and not (lane in SUBSCRIPTION_LANES and paid)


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
    match = _AGY_REPORT_RE.search(detail)
    return match, (detail[: match.start()].rstrip(" ·") if match else detail)


def _ps_fields(text: str, width: int):
    for line in text.splitlines():
        parts = line.strip().split(None, width - 1)
        if len(parts) >= width and parts[0].isdigit():
            yield parts


def _try_utc(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> Optional[datetime]:
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    except ValueError:
        return None


def _is_fresh_at(moment: Optional[datetime], now_dt: datetime, freshness_s: int) -> bool:
    if moment is None or freshness_s <= 0:
        return False
    age_s = (now_dt - moment).total_seconds()
    return (-MAX_FUTURE_SKEW_S) <= age_s <= float(freshness_s)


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


def _env_capacity_script(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    src = os.environ if env is None else env
    raw = src.get("WORKRO_CAPACITY_SCRIPT")
    cleaned = raw.strip() if isinstance(raw, str) else ""
    return cleaned or None


def _load_config_capacity_script(
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Read and validate entries.capacity_script from effective local-exec.json.

    Returns (abs_path, None) when validly configured, (None, None) when unset,
    or (None, 'capacity_source_invalid') when local-exec.json or the entry is invalid.
    """
    from . import exec_local_config

    cfg_path = resolve_config_dir(config_dir=config_dir, env=env) / "local-exec.json"
    try:
        doc = read_config_object(cfg_path)
    except ConfigFileError as exc:
        if exc.kind == "missing":
            return None, None
        if exc.kind == "config_dir_invalid":
            try:
                os.lstat(cfg_path)
            except FileNotFoundError:
                return None, None
            except OSError:
                pass
        return None, "capacity_source_invalid"
    if "entries" not in doc:
        return None, None
    raw_entries = doc["entries"]
    if not isinstance(raw_entries, Mapping):
        return None, "capacity_source_invalid"
    cap_raw = raw_entries.get("capacity_script")
    if cap_raw is None:
        return None, None
    try:
        validated = exec_local_config._validate_abs_config_path(
            cap_raw, "entries.capacity_script", "invalid_exec_config"
        )
    except exec_local_config.ExecLocalError:
        return None, "capacity_source_invalid"
    return validated, None


def _validate_script_file(script: str, *, expand_user: bool = True) -> Tuple[Optional[str], Optional[str]]:
    if not script or "\x00" in script:
        return None, "capacity_source_missing"
    expanded = os.path.expanduser(script) if expand_user else script
    try:
        st = os.stat(expanded)
    except OSError:
        return None, "capacity_source_missing"
    if not stat.S_ISREG(st.st_mode):
        return None, "capacity_source_missing"
    if not (st.st_mode & 0o111) or not os.access(expanded, os.X_OK):
        return None, "capacity_source_not_executable"
    return expanded, None


def _default_capacity_script(
    *,
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    env_override = _env_capacity_script(env)
    if env_override is not None:
        return env_override
    cfg_script, cfg_err = _load_config_capacity_script(config_dir=config_dir, env=env)
    return None if cfg_err is not None else cfg_script


def _resolve_capacity_script(
    capacity_script: Optional[Any] = None,
    *,
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    if capacity_script is not None:
        raw = os.fspath(capacity_script) if isinstance(capacity_script, os.PathLike) else capacity_script
        cleaned = raw.strip() if isinstance(raw, str) else ""
        return cleaned or None
    return _default_capacity_script(config_dir=config_dir, env=env)


def _validate_capacity_script(
    capacity_script: Optional[Any] = None,
    *,
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    if capacity_script is not None:
        script = _resolve_capacity_script(capacity_script)
        if script is None:
            return None, "capacity_source_missing"
        return _validate_script_file(script, expand_user=True)
    env_script = _env_capacity_script(env)
    if env_script is not None:
        return _validate_script_file(env_script, expand_user=True)
    cfg_script, cfg_err = _load_config_capacity_script(config_dir=config_dir, env=env)
    if cfg_err is not None:
        return None, cfg_err
    if cfg_script is None:
        return None, "capacity_source_missing"
    return _validate_script_file(cfg_script, expand_user=False)


def _resolve_capacity_source(
    capacity_script: Optional[Any] = None,
    *,
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], Optional[str], str]:
    from . import gateway_snapshot

    if capacity_script is not None:
        text = _resolve_capacity_script(capacity_script)
        if text:
            return (*_validate_script_file(text, expand_user=True), "script")
    else:
        env_script = _env_capacity_script(env)
        if env_script is not None:
            return (*_validate_script_file(env_script, expand_user=True), "script")
        cfg_script, cfg_err = _load_config_capacity_script(config_dir=config_dir, env=env)
        if cfg_err is not None:
            return None, cfg_err, "script"
        if cfg_script is not None:
            return (*_validate_script_file(cfg_script, expand_user=False), "script")
    loaded, err = gateway_snapshot.load_gateway_snapshot_config(config_dir=config_dir, env=env)
    if err is None and loaded is not None:
        return None, None, "gateway"
    return None, "capacity_source_missing", "none"


def _default_limits_path() -> Path:
    return resolve_config_dir() / "limits.json"


def _default_readings_map_path() -> Path:
    return resolve_config_dir() / "readings-map.json"


def _validate_required_windows(
    rw: Any,
    paid: bool,
    lane_name: str,
) -> Optional[Tuple[str, ...]]:
    if not isinstance(rw, list) or not rw:
        return None
    out: List[str] = []
    for item in rw:
        if not isinstance(item, str) or item not in VALID_REQUIRED_WINDOWS:
            return None
        if item == "balance" and (lane_name in SUBSCRIPTION_LANES or not paid):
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
    if not isinstance(spec, dict) or spec.keys() - _LANE_SPEC_KEYS:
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
    eff_paid = LANE_META[clean_lane][2] if clean_lane in LANE_META else True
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
    if not isinstance(spec, dict) or spec.keys() - _PROVIDER_SPEC_KEYS:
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
    path = Path(readings_map_path) if readings_map_path is not None else _default_readings_map_path()
    empty: Dict[str, Any] = {"lanes": {}, "providers": {}, "valid": True}
    try:
        doc = read_config_object(path)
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
    return _provider_required_window_sets(lane, rmap, paid=False)


def _req_window_present(windows: Mapping[str, Any], key: str) -> bool:
    if key in windows and windows[key] is not None:
        return True
    std = _std_window_key(key)
    if std is not None and std in windows and windows[std] is not None:
        return True
    if isinstance(key, str):
        norm = _GATEWAY_WINDOW_KEYS.get(key.strip().lower())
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
    candidates = _provider_required_window_sets(lane, readings_map, paid=paid)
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
    return _lookup_lane_required_windows(lane, rmap, windows=windows)


def _parse_lane_required_windows(lane: str, paid: bool, readings_map: Optional[Dict[str, Any]]) -> Tuple[str, ...]:
    rw = (
        _lookup_lane_required_windows(lane, readings_map, paid=paid)
        if isinstance(readings_map, dict) and readings_map.get("valid")
        else None
    )
    return rw if rw else (("balance",) if paid else ())


def _now_utc(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(raw: str) -> Optional[datetime]:
    match = _FULL_ISO_RE.match(raw.strip()) if isinstance(raw, str) else None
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
    try:
        dt = datetime(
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
    full = _parse_iso(text)
    if full is not None:
        return _iso_utc(full)
    match = _SHORT_RESET_RE.match(text)
    if not match:
        return None
    month, day, hour, minute = (int(match.group(i)) for i in range(1, 5))
    # Feb 29 rolls to the next year; a short date more than half a year behind rolls forward too.
    cand = _try_utc(ref_dt.year, month, day, hour, minute) or _try_utc(ref_dt.year + 1, month, day, hour, minute)
    if cand is not None and (ref_dt - cand).days > 180:
        cand = _try_utc(ref_dt.year + 1, month, day, hour, minute)
    return None if cand is None else _iso_utc(cand)


def _sensitive_string_reason(value: str) -> Optional[str]:
    from .ops_config import sensitive_string_reason

    reason = sensitive_string_reason(value)
    if reason is not None:
        return reason
    if (
        _SECRET_RE.search(value)
        or any(pat.search(value) for pat in secret_patterns.CANONICAL_SECRET_PATTERNS.values())
        or secret_patterns.is_high_entropy_token(value)
    ):
        return "credential_shape_rejected"
    return None


def _sanitize_handle(raw: str) -> str:
    text = (raw or "").strip()
    if not text or text == "-":
        return "unknown"
    unsafe = (
        any(ch in text for ch in "@/\\")
        or any(ch.isspace() for ch in text)
        or _sensitive_string_reason(text) is not None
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


# Remote host load guard. Every lane whose work executes on the shared remote host is
# excluded by route() while this host's 1-minute load average is at or above the threshold
# for the node kind, or while the reading is missing or stale.
REMOTE_LOAD_HOST = "remote-a"
REMOTE_LOAD_LIMIT_KEY = "remote_host_load_max"
LOCAL_LOAD_LIMIT_KEY = "local_host_load_max"
DEFAULT_REMOTE_LOAD_MAX = {"writer": 3, "review": 4}
PLACEMENT_EXEC_HOST_KEY = "placement_exec_host"
DEFAULT_PLACEMENT_EXEC_HOST = {"remote-a": REMOTE_LOAD_HOST, "agy_cloud": REMOTE_LOAD_HOST}
REMOTE_LOAD_CACHE_S = 30
REMOTE_LOAD_TIMEOUT_S = 15
REMOTE_LOAD_CACHE_FILE = "remote-load-cache.json"
_REMOTE_LOAD_COMMAND = "cat /proc/loadavg"
_REMOTE_LOAD_WRAPPER_KEYS = frozenset({"value", "source", "trial_until"})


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
    if type(raw) is not dict or not raw.keys() <= _REMOTE_LOAD_WRAPPER_KEYS or "value" not in raw:
        return None
    if not all(_clean_limit_text(val) for key, val in raw.items() if key != "value"):
        return None
    value = raw["value"]
    return value if type(value) is dict else None


def parse_placement_exec_hosts(doc: Any) -> Tuple[Optional[Dict[str, str]], bool]:
    value = _load_limit_value(doc, PLACEMENT_EXEC_HOST_KEY, DEFAULT_PLACEMENT_EXEC_HOST)
    if value is None or not all(strict_reading_token(placement) and strict_reading_token(host) for placement, host in value.items()):
        return None, False
    return dict(value), True


def _validate_load_limits(value: Optional[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], bool]:
    if value is None or set(value) != {"writer", "review"}:
        return None, False
    if not all(_finite_remote_load_number(val) and val > 0 for val in value.values()):
        return None, False
    return dict(value), True


def parse_remote_load_limits(doc: Any) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Return ({"writer": n, "review": n}, ok). An absent key means the defaults, never no limit."""
    return _validate_load_limits(_load_limit_value(doc, REMOTE_LOAD_LIMIT_KEY, DEFAULT_REMOTE_LOAD_MAX))


def parse_local_load_limits(doc: Any) -> Tuple[Optional[Dict[str, Any]], bool]:
    """An absent local limit disables load sampling."""
    if not isinstance(doc, Mapping) or LOCAL_LOAD_LIMIT_KEY not in doc:
        return None, True
    return _validate_load_limits(_load_limit_value(doc, LOCAL_LOAD_LIMIT_KEY, {}))


def _remote_load_missing(now_dt: datetime, reason: str) -> Dict[str, Any]:
    return {"host": REMOTE_LOAD_HOST, "state": "missing", "load_1m": None,
            "taken_at": _iso_utc(now_dt), "reason": reason}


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


def _remote_load_host_alias(config_dir: Any = None) -> Tuple[Optional[str], Optional[str], bool]:
    """Return (alias, missing_reason, configured) from the remote_dispatch entry of local-exec.json.

    configured is False only when local-exec.json does not exist or has no remote dispatch entry
    at all (no remote_dispatch, remote_dispatch_by_lane or remote_host key): then there is no ssh
    alias to read the host through and the snapshot carries no remote load field. Any present but
    unreadable or invalid entry is configured and yields a missing reading (fail closed).
    """
    from . import remote_dispatch

    try:
        doc = read_config_object(resolve_config_dir(config_dir) / "local-exec.json")
    except ConfigFileError as exc:
        if exc.kind == "missing":
            return None, None, False
        return None, "remote_host_config_invalid", True
    if not any(key in doc for key in ("remote_dispatch", "remote_dispatch_by_lane", "remote_host")):
        return None, None, False
    cfg, err = remote_dispatch.load_remote_config(config_dir, require_worktree=False)
    if err == "missing_exec_config":
        return None, "remote_host_config_invalid", True
    if err is not None:
        return None, f"remote_host_config_invalid:{err}", True
    host = cfg.get("host") if isinstance(cfg, dict) else None
    if not isinstance(host, str) or not remote_dispatch._HOST_ALIAS_RE.fullmatch(host):
        return None, "remote_host_unconfigured", True
    return host, None, True


def _remote_load_cache_path(explicit: Optional[Path], config_dir: Any) -> Optional[Path]:
    if explicit is not None:
        return Path(explicit)
    raw = (os.environ.get("WORKRO_STATE_DIR") or "").strip()
    state_dir = Path(raw).expanduser() if raw else resolve_config_dir(config_dir) / "state"
    return state_dir / REMOTE_LOAD_CACHE_FILE if state_dir.is_dir() else None


def _remote_load_cache_key(alias: str) -> str:
    return hashlib.sha256(("remote-load:" + alias).encode("utf-8")).hexdigest()[:32]


def _valid_remote_load_reading(reading: Any) -> bool:
    if not isinstance(reading, dict) or reading.get("host") != REMOTE_LOAD_HOST:
        return False
    if not isinstance(reading.get("taken_at"), str) or _parse_iso(reading["taken_at"]) is None:
        return False
    load = reading.get("load_1m")
    if reading.get("state") == "ok":
        return _finite_remote_load_number(load) and load >= 0 and reading.get("reason") is None
    return reading.get("state") == "missing" and load is None and _clean_limit_text(reading.get("reason"))


def _read_remote_load_cache(path: Optional[Path], key: str, now_dt: datetime, cache_s: float) -> Optional[Dict[str, Any]]:
    if path is None:
        return None
    try:
        raw = sys_io.read_regular_nofollow(path, max_bytes=64 * 1024)
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("key") != key or not _valid_remote_load_reading(doc.get("reading")):
        return None
    reading = doc["reading"]
    taken = _parse_iso(reading["taken_at"])
    age = (now_dt - taken).total_seconds()
    return dict(reading) if 0 <= age < cache_s else None


def _write_remote_load_cache(path: Optional[Path], key: str, reading: Dict[str, Any]) -> None:
    """Best-effort atomic 0600 write with fsync; a failed write only costs a later fresh read."""
    if path is None:
        return
    try:
        sys_io.atomic_write_text(
            path,
            json.dumps({"key": key, "reading": reading}, sort_keys=True),
            mode=0o600,
            mkdir=False,
        )
    except OSError:
        pass


def remote_load_reading(
    now: Optional[datetime] = None, *, run_cmd: Optional[RunCmdFn] = None,
    reader: Optional[Callable[[], Tuple[int, str]]] = None, config_dir: Any = None,
    cache_path: Optional[Path] = None, cache_s: float = REMOTE_LOAD_CACHE_S,
) -> Optional[Dict[str, Any]]:
    """Read the remote host's 1-minute load average, cached for at most cache_s seconds.

    reader, when given, replaces the ssh call (tests inject it); otherwise the read runs over ssh
    with BatchMode and a connect timeout, the same call shape remote_dispatch uses, to the host
    alias of the remote_dispatch entry in local-exec.json. Returns None when no remote dispatch
    entry is configured. A failed, unparsable or timed-out read is recorded as missing with a reason.
    """
    now_dt = _now_utc(now)
    if reader is None:
        alias, missing_reason, configured = _remote_load_host_alias(config_dir)
        if not configured:
            return None
        if missing_reason is not None:
            return _remote_load_missing(now_dt, missing_reason)
        key = _remote_load_cache_key(alias)
        runner = run_cmd or _default_run_cmd
        argv = ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", alias, _REMOTE_LOAD_COMMAND]
        call = lambda: runner(argv, REMOTE_LOAD_TIMEOUT_S, None)  # noqa: E731
    else:
        key = _remote_load_cache_key("injected")
        call = reader
    path = _remote_load_cache_path(cache_path, config_dir)
    cached = _read_remote_load_cache(path, key, now_dt, min(cache_s, REMOTE_LOAD_CACHE_S))
    if cached is not None:
        return cached
    try:
        rc, out = call()
    except subprocess.TimeoutExpired:
        reading = _remote_load_missing(now_dt, "remote_load_timeout")
    except (OSError, ValueError, TypeError):
        reading = _remote_load_missing(now_dt, "remote_load_unreachable")
    else:
        load = parse_loadavg(out) if rc == 0 else None
        if rc != 0:
            reading = _remote_load_missing(now_dt, "remote_load_read_failed")
        elif load is None:
            reading = _remote_load_missing(now_dt, "remote_load_unparsable")
        else:
            reading = {"host": REMOTE_LOAD_HOST, "state": "ok", "load_1m": load,
                       "taken_at": _iso_utc(now_dt), "reason": None}
    _write_remote_load_cache(path, key, reading)
    return reading


def load_limits(limits_path: Optional[Path] = None) -> Dict[str, Any]:
    path = Path(limits_path) if limits_path is not None else _default_limits_path()
    defaults = {
        "freshness_s": DEFAULT_FRESHNESS_S,
        "max_external_procs": DEFAULT_MAX_EXTERNAL_PROCS,
        "max_active_workers": DEFAULT_MAX_ACTIVE_WORKERS,
        "valid": False,
    }
    try:
        doc = read_config_object(path)
    except ConfigFileError as exc:
        return dict(defaults, reason=str(exc))

    return parse_limits(doc, path.name)


def parse_limits(doc: Dict[str, Any], filename: str = "limits.json") -> Dict[str, Any]:
    freshness_s, ok1 = _extract_limit_number(doc, ("freshness_s",), DEFAULT_FRESHNESS_S)
    max_procs, ok2 = _extract_limit_number(
        doc,
        ("local_external_procs_max", "max_external_procs", "external_procs_max", "external_procs"),
        DEFAULT_MAX_EXTERNAL_PROCS,
    )
    soft_workers, hard_workers, ok3 = _parse_local_workers(doc)
    remote_load_max, ok4 = parse_remote_load_limits(doc)
    local_load_max, local_load_ok = parse_local_load_limits(doc)
    result = {
        "freshness_s": freshness_s,
        "max_external_procs": max_procs,
        "valid": bool(ok1 and ok2 and ok3 and ok4 and local_load_ok and parse_placement_exec_hosts(doc)[1]),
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


_KEPT_WINDOW_KEYS = ("5h", "7d", "cursor_models", "30d", "balance")


def _make_account(
    lane: str, account: str, state: str, family: Optional[str] = None, group: Optional[str] = None,
    paid: Optional[bool] = None, windows: Optional[Dict[str, Optional[Any]]] = None,
    cooldown_until: Optional[str] = None, reset_at: Optional[str] = None,
) -> Dict[str, Any]:
    def_family, def_group, def_paid = LANE_META.get(lane, ("openai", "unknown", True))
    win = windows or {}
    kept = {key: value for key, value in win.items() if value is not None or key in _KEPT_WINDOW_KEYS}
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
    return _parse_pct_number(text, clamp_negative=clamp_negative) if text.endswith("%") else None


def _min_pct(pattern: re.Pattern, detail: str) -> Optional[Any]:
    return _min_over(pattern, detail, _parse_pct_number)


def _note_agy_pct(
    group_windows: Dict[str, Dict[str, Optional[Any]]], group_order: List[str], group_zero: set,
    group_unparsed: set, gname: str, raw_val: str, wkey: Optional[str] = None,
) -> None:
    if gname not in group_windows:
        group_windows[gname] = {"5h": None, "7d": None}
        group_order.append(gname)
    val = _pct_token(raw_val)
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
    return req in KNOWN_AGY_GROUP_WINDOWS and _parse_agy_named_window_pct(detail, req) is not None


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
    for seg in win_part.split("·"):
        piece = seg.strip()
        matched = _AGY_WIN_RE.match(piece) if piece else None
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
        for item in breakdown.split("，") if breakdown else ():
            parsed = _AGY_BREAKDOWN_ITEM_RE.match(item.strip())
            if not parsed:
                continue
            gname = parsed.group("group").strip()
            _remember_group(group_order, gname)
            breakdown_states[gname] = _AGY_BREAKDOWN_STATE.get(parsed.group("word"), "unknown")
    if not group_order:
        std_win = _parse_standard_windows(detail)
        # Unparsed or missing AGY windows must never fall back to status='可用' as enough.
        fallback = "exhausted" if _has_zero_key_window("agy", detail, std_win) or status in ("暂停", "余量低") else "unknown"
        return [_make_account(lane="agy", account=account, state=fallback, windows=std_win, reset_at=reset_at)]
    ok_set, has_report, results = set(ok_groups), bool(report_match), []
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
        results.append(_make_account(
            lane="agy", account=account, state=gstate, family=_infer_agy_family(gname), group=gname, paid=False,
            windows=win, reset_at=None if (status == "部分受限" and gstate == "enough") else reset_at,
        ))
    return results


def _is_finite_num(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _negative_exhausts(lane: str, key: str) -> bool:
    # Legacy subscription windows treat a negative measurement as unreadable.
    return lane == "deepseek" or key in _EXTRA_SEGMENT_WINDOWS


def _merge_segment_windows(
    lane: str, detail: str, windows: Dict[str, Any], req_windows: Sequence[str], probed_keys: AbstractSet[str],
) -> bool:
    """Merge minima and flag invalid observations even when a duplicate parsed successfully."""
    required = {_std_window_key(req) or req for req in req_windows}
    if lane == "deepseek" or not required.isdisjoint(_EXTRA_SEGMENT_WINDOWS):
        for key in ("5h", "7d"):
            if key not in required and windows.get(key) is None:
                windows.pop(key, None)
    invalid = False
    for segment in detail.split("·"):
        segment = segment.strip()
        for key, pattern in _WINDOW_SEG_PATTERNS.items():
            match = pattern.match(segment)
            if not match or key in probed_keys or (key == "cursor_models" and key not in required):
                continue
            value = _pct_token(match.group(1), clamp_negative=key in required and _negative_exhausts(lane, key))
            if value is None:
                if key in required or key == "extra_credits":
                    invalid = True
            elif key in _EXTRA_SEGMENT_WINDOWS or value == 0:
                _note_min(windows, key, value)
            break
    return invalid


def _parse_standard_windows(detail: str) -> Dict[str, Optional[Any]]:
    return {"5h": _min_pct(_WIN_5H_RE, detail), "7d": _min_pct(_WIN_7D_RE, detail)}


def _has_unparsable_window_segment(detail: str, key: str) -> bool:
    pat = _WINDOW_SEG_PATTERNS.get(key)
    if pat is None:
        return False
    return any(
        (m := pat.match(seg.strip())) is not None and _pct_token(m.group(1)) is None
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
    return _min_over(_CURSOR_MODELS_RE, detail, _pct_token)


def _parse_balance_value(detail: str) -> Optional[float]:
    m = _BALANCE_RE.search(detail)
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
    for key in _ZERO_KEY_WINDOWS:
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
    if lane == "cursor" and _CURSOR_TOTAL_ZERO_RE.search(detail):
        return True
    if _min_pct(_WIN_WEEKLY_SUBBUCKET_RE, detail) == 0:
        return True
    cm = windows.get("cursor_models")
    if cm is None:
        cm = _parse_cursor_models_pct(detail)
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
    vals = []
    for seg in win_part.split("·"):
        matched = _AGY_WIN_RE.match(seg.strip())
        if not matched:
            continue
        seg_key = (matched.group("group").strip().lower(), _norm_agy_win_name(matched.group("win")))
        if seg_key != target_key:
            continue
        raw_val = matched.group("val").strip()
        if not raw_val.endswith("%"):
            return None
        parsed = _parse_pct_number(raw_val)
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
    if key:
        val = windows.get(key)
        return (
            _is_finite_num(val) and val > 0
            and (key in probed_keys or not _has_unparsable_window_segment(detail, key))
        )
    if req in _EXTRA_SEGMENT_WINDOWS:
        val = windows.get(req)
        return (
            _is_finite_num(val) and val > 0
            and not _has_unparsable_window_segment(detail, req)
        )
    if req == "cursor_models":
        cursor = windows.get("cursor_models")
        cursor = _parse_cursor_models_pct(detail) if cursor is None else cursor
        return _is_finite_num(cursor) and cursor > 0
    if req == "balance":
        balance = _parse_balance_value(detail)
        return _is_finite_num(balance) and balance > 0
    if req in KNOWN_AGY_GROUP_WINDOWS:
        pct = _parse_agy_named_window_pct(detail, req)
        return _is_finite_num(pct) and pct > 0
    return False


def _required_windows_satisfied(
    req_windows: Sequence[str],
    detail: str,
    windows: Dict[str, Optional[Any]],
    probed_keys: AbstractSet[str] = frozenset(),
) -> bool:
    return bool(req_windows) and all(_configured_window_ok(req, detail, windows, probed_keys) for req in req_windows)


def _extract_capacity_generated_at(text: str) -> Optional[datetime]:
    for line in text.splitlines()[:5]:
        m = _HEADER_TS_RE.search(line)
        if m:
            return _parse_iso(m.group(1))
    return None


def _normalize_account_handle(raw: str) -> Optional[str]:
    text = (raw or "").strip()
    if not text or text == "-":
        return None
    handle = _sanitize_handle(text)
    if handle == "unknown" or not strict_reading_token(handle):
        return None
    return handle


def _window_reading(window: str, detail: str, windows: Mapping[str, Any]) -> Any:
    if window in KNOWN_AGY_GROUP_WINDOWS:
        return _parse_agy_named_window_pct(detail, window)
    return windows.get(_std_window_key(window) or window)


def _availability_reason(row, status, threshold, required_windows, detail):
    reason = _STATUS_UNAVAILABLE.get(status)
    if reason is None and row["state"] == "exhausted":
        return "low_headroom"
    if reason is None and (row["state"] != "enough" or threshold is None):
        return "unknown"
    if reason is not None:
        return reason
    for window in required_windows:
        if window == "balance":
            continue
        value = _window_reading(window, detail, row["windows"])
        if value is None:
            return "unknown"
        if value < threshold:
            return "low_headroom"
    return None


def _mark_capacity_availability(row, status, threshold, required_windows, detail):
    reason = _availability_reason(row, status, threshold, required_windows, detail)
    if reason is not None:
        row["capacity_unavailable"] = reason


def restrict_lane_accounts(lane, accounts, *, fresh, now_dt, capacity_fresh):
    if "account_ref" not in lane:
        logging.getLogger(__name__).debug("lane %s: no_account_ref", lane["id"])
        return accounts, None
    bound = [row for row in accounts if row.get("account") == lane["account_ref"]]
    if not fresh or now_dt is None or capacity_fresh is not True or not bound:
        return [], "reading_stale"
    if len(bound) != 1:
        return [], "unknown"
    row = bound[0]
    reset_at = _parse_iso(row["reset_at"]) if row.get("reset_at") is not None else None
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
    accounts, _gen_at, _fresh = _parse_capacity_summary_with_meta(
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
        required_windows = _parse_lane_required_windows(lane, paid, readings_map)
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
    providers = _as_dict(rmap, "providers")
    if raw_channel in providers:
        spec = providers[raw_channel]
        lane = spec["lane"]
        paid = False if lane in SUBSCRIPTION_LANES else spec["paid"]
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
    if raw_channel not in SUPPORTED_LANE_SET:
        return None
    lanes_cfg = _as_dict(rmap, "lanes")
    lcfg = lanes_cfg.get(raw_channel) if isinstance(lanes_cfg.get(raw_channel), dict) else {}
    def_family, def_group, def_paid = LANE_META[raw_channel]
    return _channel_meta_row(
        raw_channel,
        lcfg.get("family", def_family),
        lcfg.get("group", def_group),
        lcfg.get("paid", def_paid),
        rmap,
    )


def _summary_7d_missing_or_unknown(detail: str, windows: Mapping[str, Any]) -> bool:
    return windows.get("7d") is None or _has_unparsable_window_segment(detail, "7d")


def _load_config_argv(
    key: str,
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[Tuple[str, ...]]:
    from . import gateway_snapshot

    cfg_path = resolve_config_dir(config_dir=config_dir, env=env) / "config.json"
    try:
        doc = read_config_object(cfg_path)
    except ConfigFileError:
        return None
    if key not in doc:
        return None
    argv, err = gateway_snapshot.validate_gateway_argv(doc[key])
    if err is not None or not argv:
        return None
    return argv


def _load_claude_usage_argv(
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[Tuple[str, ...]]:
    return _load_config_argv("claude_usage_argv", config_dir=config_dir, env=env)


def _load_orca_oauth_accounts_argv(
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[Tuple[str, ...]]:
    return _load_config_argv("orca_oauth_accounts_argv", config_dir=config_dir, env=env)


def _orca_oauth_probe_meta(readings_map: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(readings_map, dict) or not readings_map.get("valid"):
        return None
    meta = _resolve_channel_meta("codex", readings_map)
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
    try:
        dt = datetime.fromtimestamp(float(raw) / 1000.0, tz=timezone.utc)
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
    reset_dt = _parse_epoch_ms(raw_reset)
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
    handle = _normalize_account_handle("orca_oauth/%s" % raw_id)
    if handle is None:
        return None
    status = rl_obj.get("status") if isinstance(rl_obj, dict) else None
    status_ok = type(status) is str and status == "ok"
    rem_5h, reset_5h, bad_5h = _parse_orca_oauth_window(rl_obj.get("session") if isinstance(rl_obj, dict) else None)
    rem_7d, reset_7d, bad_7d = _parse_orca_oauth_window(rl_obj.get("weekly") if isinstance(rl_obj, dict) else None)
    windows: Dict[str, Any] = {}
    if rem_5h is not None:
        windows["5h"] = rem_5h
    if rem_7d is not None:
        windows["7d"] = rem_7d
    resets = [dt for dt in (reset_5h, reset_7d) if dt is not None]
    reset_at = _iso_utc(min(resets)) if resets else None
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
    row = _make_account(
        lane="codex",
        account=handle,
        state=state,
        family=meta["family"],
        group=meta["group"],
        paid=False,
        windows=windows,
        reset_at=reset_at,
    )
    row["account_source"] = ORCA_OAUTH_ACCOUNT_SOURCE
    if state != "enough":
        row["capacity_unavailable"] = "low_headroom" if state == "exhausted" else "unknown"
    return row


_ORCA_OAUTH_EXCLUDED_IDS = frozenset({"codex-system-default", "system"})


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
    managed_ids = set()
    for entry in raw_accounts:
        if not isinstance(entry, dict):
            continue
        aid = entry.get("id") if type(entry.get("id")) is str else entry.get("accountId")
        if type(aid) is str:
            cleaned = aid.strip()
            if cleaned and cleaned.lower() not in _ORCA_OAUTH_EXCLUDED_IDS:
                managed_ids.add(cleaned)
    rows: List[Dict[str, Any]] = []
    seen_handles = set()

    def _add_entry(aid: Any, rl: Any) -> None:
        built = _build_orca_oauth_row(aid, rl, now_dt, meta)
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


def _probe_orca_oauth_accounts(
    now_dt: datetime,
    readings_map: Optional[Dict[str, Any]],
    *,
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
    runner: Optional[Callable[..., Any]] = None,
    timeout_s: float = DEFAULT_CLAUDE_USAGE_TIMEOUT_S,
    max_output_bytes: int = DEFAULT_CLAUDE_USAGE_MAX_OUTPUT_BYTES,
) -> Optional[List[Dict[str, Any]]]:
    from . import gateway_snapshot

    argv = _load_orca_oauth_accounts_argv(config_dir=config_dir, env=env)
    if not argv:
        return None
    meta = _orca_oauth_probe_meta(readings_map)
    if meta is None:
        return None
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s <= 0:
        return None
    eff_timeout = min(float(timeout_s), MAX_CLAUDE_USAGE_TIMEOUT_S)
    if type(max_output_bytes) is not int or max_output_bytes <= 0:
        return None
    eff_max_bytes = min(max_output_bytes, DEFAULT_CLAUDE_USAGE_MAX_OUTPUT_BYTES)
    exec_fn = runner if runner is not None else gateway_snapshot._run_bounded
    child_env = _claude_probe_env(env)
    out, err = gateway_snapshot._invoke_source(exec_fn, list(argv), eff_timeout, eff_max_bytes, child_env)
    if err is not None or out is None:
        return None
    return _parse_orca_oauth_accounts(out, now_dt, meta)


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


def _claude_probe_env(base_env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    src = os.environ if base_env is None else base_env
    child_env: Dict[str, str] = {}
    for key in _CLAUDE_PROBE_ENV_KEYS:
        val = src.get(key)
        if isinstance(val, str) and val and "\x00" not in val:
            child_env[key] = val
    if "PATH" not in child_env:
        child_env["PATH"] = os.defpath
    return child_env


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
    found: Optional[Any] = None
    for raw_line in result.splitlines():
        head = _CLAUDE_PROBE_WEEK_ALL_HEAD_RE.match(raw_line.strip())
        if head is None:
            continue
        used_match = _CLAUDE_PROBE_USED_RE.match(head.group("rest").strip())
        if used_match is None:
            return None
        used = _parse_pct_number(used_match.group("pct"))
        if used is None:
            return None
        rem = round(100.0 - float(used), 6)
        remaining: Any = int(rem) if rem.is_integer() else rem
        if found is not None and found != remaining:
            return None
        found = remaining
    return found


def _probe_claude_usage_7d(
    *,
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
    runner: Optional[Callable[..., Any]] = None,
    timeout_s: float = DEFAULT_CLAUDE_USAGE_TIMEOUT_S,
    max_output_bytes: int = DEFAULT_CLAUDE_USAGE_MAX_OUTPUT_BYTES,
) -> Optional[Any]:
    from . import gateway_snapshot

    argv = _load_claude_usage_argv(config_dir=config_dir, env=env)
    if not argv:
        return None
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s <= 0:
        return None
    eff_timeout = min(float(timeout_s), MAX_CLAUDE_USAGE_TIMEOUT_S)
    if type(max_output_bytes) is not int or max_output_bytes <= 0:
        return None
    eff_max_bytes = min(max_output_bytes, DEFAULT_CLAUDE_USAGE_MAX_OUTPUT_BYTES)
    exec_fn = runner if runner is not None else gateway_snapshot._run_bounded
    child_env = _claude_probe_env(env)
    out, err = gateway_snapshot._invoke_source(exec_fn, list(argv), eff_timeout, eff_max_bytes, child_env)
    if err is not None or out is None:
        return None
    return _parse_claude_usage_probe(out)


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
    paid = False if lane in SUBSCRIPTION_LANES else meta["paid"]
    windows = _parse_standard_windows(detail)
    probed_keys: AbstractSet[str] = frozenset()
    if lane == "claude" and claude_7d_probe is not None and _summary_7d_missing_or_unknown(detail, windows):
        probed_7d = claude_7d_probe()
        if probed_7d is not None:
            windows["7d"] = probed_7d
            probed_keys = frozenset({"7d"})
    req_windows = meta["required_windows"]
    invalid = _merge_segment_windows(lane, detail, windows, req_windows, probed_keys)
    if "cursor_models" in req_windows:
        cursor_models = _parse_cursor_models_pct(detail)
        if cursor_models is not None:
            _note_min(windows, "cursor_models", cursor_models)
    if (lane in SUBSCRIPTION_LANES or not paid) and "balance" in req_windows:
        req_windows = ()
    balance = _parse_balance_value(detail) if (paid and "balance" in req_windows) else None
    zero = _has_zero_key_window(lane, detail, windows, req_windows=req_windows) or (balance is not None and balance <= 0)
    if paid and "balance" in req_windows:
        _apply_paid_balance_window(windows, req_windows, balance)
    eff_status = (
        "可用"
        if lane == "claude" and status == "未知" and _probe_supplied_required_windows(req_windows, probed_keys)
        else status
    )
    if invalid:
        state = "unknown"
    elif zero or eff_status in ("暂停", "余量低"):
        state = "exhausted"
    elif eff_status == "可用":
        state = "enough" if _required_windows_satisfied(req_windows, detail, windows, probed_keys=probed_keys) else "unknown"
    else:
        state = "unknown"
    row = _make_account(
        lane=lane, account=account, state=state, family=meta["family"], group=meta["group"],
        paid=paid, windows=windows, reset_at=reset_at,
    )
    _mark_capacity_availability(row, eff_status, threshold, req_windows, detail)
    return row


def _parse_capacity_summary_with_meta(
    text: str, now: Optional[datetime] = None, freshness_s: int = DEFAULT_FRESHNESS_S,
    readings_map: Optional[Dict[str, Any]] = None,
    claude_7d_probe: Optional[Callable[[], Optional[Any]]] = None,
) -> Tuple[List[Dict[str, Any]], Optional[datetime], bool]:
    now_dt = _now_utc(now)
    map_invalid = isinstance(readings_map, dict) and readings_map.get("valid") is False
    effective_map = None if map_invalid else readings_map
    generated_at = _extract_capacity_generated_at(text or "")
    is_fresh = _is_fresh_at(generated_at, now_dt, freshness_s)
    lines = (text or "").splitlines()
    threshold_match = _HEADER_THRESHOLD_RE.search("\n".join(lines[:5]))
    threshold = _parse_pct_number(threshold_match.group(1)) if threshold_match else None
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

    accounts: List[Dict[str, Any]] = []
    ref_dt = generated_at or now_dt
    for line in lines[table_start:]:
        stripped = line.strip()
        if not stripped or stripped.startswith(("按服务商", "异常")):
            break
        parts = stripped.split(None, 2)
        meta = _resolve_channel_meta(parts[0], effective_map) if parts and parts[0] != "*" else None
        account = _normalize_account_handle(parts[1]) if meta is not None and len(parts) >= 2 else None
        if account is None:
            continue
        tail = _ROW_TAIL_RE.match(parts[2]) if len(parts) >= 3 else None
        if tail is None:
            accounts.append(_make_account(
                lane=meta["lane"], account=account, state="unknown",
                family=meta["family"], group=meta["group"], paid=meta["paid"],
            ))
            continue
        detail, status = tail.group("detail").strip(), tail.group("status")
        reset_at = _parse_reset_at(tail.group("reset"), ref_dt)
        if meta["lane"] == "agy":
            rows = _parse_agy_row(account, detail, status, reset_at, req_windows=meta["required_windows"])
            for row in rows:
                _mark_capacity_availability(row, status, threshold, meta["required_windows"], detail)
            accounts.extend(rows)
            continue
        accounts.append(_capacity_lane_row(
            meta, account, detail, status, reset_at, threshold,
            claude_7d_probe=get_probed_claude_7d if (is_fresh and not map_invalid and claude_7d_probe is not None) else None,
        ))
    if not is_fresh or map_invalid:
        _force_unknown(accounts)
    return accounts, generated_at, (is_fresh and not map_invalid)


def _advance_option(tokens: Sequence[str], index: int, value_flags: Optional[Sequence[str]] = None, sticky: Sequence[str] = ()) -> int:
    token = tokens[index]
    if "=" in token or index + 1 >= len(tokens):
        return index + 1
    nxt = tokens[index + 1]
    takes_value = not nxt.startswith("-") and (nxt not in sticky if value_flags is None else token.split("=", 1)[0] in value_flags)
    return index + (2 if takes_value else 1)


def _option_before_positional(tokens: Sequence[str], hits: Sequence[str], sticky: Sequence[str] = ()) -> bool:
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return False
        if token in hits:
            return True
        if not token.startswith("-"):
            return False
        index = _advance_option(tokens, index, None, sticky)
    return False


def _has_task_marker_before_dash(tokens: Sequence[str]) -> bool:
    for token in tokens:
        if token == "--":
            return False
        if token in _GLOBAL_TASK_MARKER_TOKENS or token.startswith(_GLOBAL_TASK_MARKER_PREFIXES):
            return True
    return False


def _first_positional_subcmd(tokens: Sequence[str], exe_name: str) -> Optional[str]:
    task_flags = _CLI_TASK_FLAGS.get(exe_name, frozenset())
    value_flags = _CLI_VALUE_FLAGS.get(exe_name, frozenset())
    persistent = _PERSISTENT_ACP_SUBCMDS.get(exe_name, ())
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            nxt = tokens[index + 1] if index + 1 < len(tokens) else None
            return nxt if nxt in persistent else None
        if token.split("=", 1)[0] in task_flags:
            return None
        if not token.startswith("-"):
            return token
        index = _advance_option(tokens, index, value_flags)
    return None


def _rest_tokens_for_comm(comm_clean: str, comm_base: str, args_clean: str, tokens: Sequence[str]) -> List[str]:
    if comm_clean and args_clean.startswith(comm_clean):
        return args_clean[len(comm_clean):].split()
    if tokens and os.path.basename(tokens[0]).lstrip("-") == comm_base:
        return list(tokens[1:])
    marker = "/" + comm_base if comm_base and args_clean else ""
    idx = 0
    while marker:
        pos = args_clean.find(marker, idx)
        if pos < 0:
            break
        end = pos + len(marker)
        if end == len(args_clean) or args_clean[end] in " \t":
            return args_clean[end:].split()
        idx = pos + 1
    return list(tokens)


def _match_exec_and_args(exe_name: str, rest_tokens: Sequence[str]) -> bool:
    if exe_name == "cursor-agent-worker":
        return False
    persistent = _PERSISTENT_ACP_SUBCMDS.get(exe_name)
    if persistent is not None:
        if _has_task_marker_before_dash(rest_tokens):
            return True
        if exe_name == "grok":
            return list(rest_tokens) not in (["agent"], ["agent", "stdio"])
        return _first_positional_subcmd(rest_tokens, exe_name) not in persistent
    if exe_name in _DIRECT_TARGETS:
        return True
    if exe_name == "claude":
        return _option_before_positional(rest_tokens, ("-p", "--print"))
    return exe_name == "codex" and _option_before_positional(rest_tokens, ("exec",), ("exec",))


_INTERP_SKIP = {
    "env": (("-S", "--split-string"), ("-u", "--unset", "-C", "--chdir"), "", True),
    "shell": (("-c", "-s", "--command"), ("-o", "+o"), "cs", False),
    "js": (("-e", "--eval", "-p", "--print", "eval", "repl"), ("-r", "--require", "--import", "--loader"), "", False),
    "py": (("-c", "-m"), (), "cm", False),
}


def _interp_kind(head: str) -> Optional[str]:
    for kind, names in (("env", ("env",)), ("shell", _SHELL_INTERPS), ("js", _JS_INTERPS), ("py", _PY_INTERPS)):
        if head in names:
            return kind
    return None


def _skip_interp_flags(
    rest: Sequence[str], abort_flags: Sequence[str], value_flags: Sequence[str] = (),
    short_abort_chars: str = "", skip_assignments: bool = False,
) -> Optional[int]:
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "--":
            return index + 1
        if token in abort_flags:
            return None
        if token in value_flags:
            index += 2
            continue
        short = short_abort_chars and token.startswith("-") and not token.startswith("--") and len(token) > 1
        if short and any(ch in short_abort_chars for ch in token[1:]):
            return None
        if token.startswith("-") or (skip_assignments and "=" in token and not token.startswith("/")):
            index += 1
            continue
        return index
    return None


def _unwrap_interpreter(tokens: Sequence[str], depth: int = 0) -> Optional[Tuple[str, List[str]]]:
    if not tokens or depth > 3:
        return None
    head = os.path.basename(tokens[0]).lstrip("-")
    rest = list(tokens[1:])
    kind = _interp_kind(head)
    if kind is None:
        return head, rest
    abort, values, shorts, assignments = _INTERP_SKIP[kind]
    idx = _skip_interp_flags(rest, abort, values, short_abort_chars=shorts, skip_assignments=assignments)
    if idx is None or idx >= len(rest):
        return None
    if kind == "env":
        return _unwrap_interpreter(rest[idx:], depth + 1)
    return os.path.basename(rest[idx]), rest[idx + 1:]


def _direct_rest(comm_clean: str, args_clean: str, tokens: Sequence[str]) -> List[str]:
    if comm_clean and args_clean.startswith(comm_clean):
        return args_clean[len(comm_clean):].split()
    return list(tokens[1:])


def _is_external_exec_proc(comm: str, args: str) -> bool:
    comm_clean, args_clean = comm.strip(), args.strip()
    comm_base = os.path.basename(comm_clean).lstrip("-")
    tokens = args_clean.split() if args_clean else []
    if comm_base == "cursor-agent-worker":
        return False
    if comm_base in _DIRECT_TARGETS:
        if comm_base not in _PERSISTENT_ACP_SUBCMDS:
            return True
        return _match_exec_and_args(comm_base, _rest_tokens_for_comm(comm_clean, comm_base, args_clean, tokens))
    if comm_base in ("claude", "codex"):
        return _match_exec_and_args(comm_base, _direct_rest(comm_clean, args_clean, tokens))
    if _interp_kind(comm_base) is None or not tokens:
        return False
    unwrapped = _unwrap_interpreter(tokens)
    if unwrapped is None or unwrapped[0] == "cursor-agent-worker":
        return False
    exe_name, rest = unwrapped
    if _match_exec_and_args(exe_name, rest):
        return True
    if exe_name != "orca-provider-exec" or "--" not in rest:
        return False
    inner = rest[rest.index("--") + 1:]
    inner_unwrapped = _unwrap_interpreter(inner) if inner else None
    return inner_unwrapped is not None and _match_exec_and_args(inner_unwrapped[0], inner_unwrapped[1])


def count_external_procs_from_ps(
    comm_output: str, args_output: str, self_pid: Optional[int] = None,
) -> Optional[int]:
    if not isinstance(comm_output, str) or not isinstance(args_output, str):
        return None
    skip_pid = os.getpid() if self_pid is None else self_pid
    args_by_pid = {int(parts[0]): parts[1] for parts in _ps_fields(args_output, 2)}
    count = 0
    saw_row = False
    for parts in _ps_fields(comm_output, 3):
        saw_row = True
        pid = int(parts[0])
        if pid != skip_pid and not parts[1].startswith("Z") and _is_external_exec_proc(parts[2], args_by_pid.get(pid, "")):
            count += 1
    if not saw_row and comm_output.strip():
        return None
    return count


def _default_run_cmd(
    argv: Sequence[str], timeout: Optional[float] = None, env: Optional[Dict[str, str]] = None,
) -> Tuple[int, str]:
    proc = subprocess.run(
        list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, env=env,
    )
    return proc.returncode, proc.stdout.decode("utf-8", "replace")


def _collect_accounts(
    run_cmd: RunCmdFn, now_dt: datetime, freshness_s: int, capacity_script: Optional[str] = None,
    readings_map: Optional[Dict[str, Any]] = None,
    claude_usage_runner: Optional[Callable[..., Any]] = None,
    config_dir: Optional[Any] = None,
    orca_oauth_runner: Optional[Callable[..., Any]] = None,
) -> Tuple[List[Dict[str, Any]], Optional[datetime], bool]:
    eff_config_dir = config_dir.strip() or None if isinstance(config_dir, str) else config_dir
    script, err = _validate_capacity_script(capacity_script, config_dir=eff_config_dir)
    if err is not None or script is None:
        return [], None, False
    env = dict(os.environ)
    if eff_config_dir is not None:
        env["WORKRO_CONFIG_DIR"] = os.fspath(resolve_config_dir(config_dir=eff_config_dir))
    env["WF_CAPACITY_MAX_AGE_SEC"] = str(int(freshness_s))
    try:
        rc, out = run_cmd(["bash", script, "summary"], DEFAULT_CAPACITY_TIMEOUT_S, env)
    except (OSError, subprocess.TimeoutExpired):
        return [], None, False
    if not isinstance(out, str):
        return [], None, False
    probe_fn = (lambda: _probe_claude_usage_7d(config_dir=config_dir, runner=claude_usage_runner)) if rc == 0 else None
    accounts, generated_at, is_fresh = _parse_capacity_summary_with_meta(
        out, now=now_dt, freshness_s=freshness_s, readings_map=readings_map,
        claude_7d_probe=probe_fn,
    )
    if rc != 0:
        _force_unknown(accounts)
        return accounts, generated_at, False
    if is_fresh and freshness_s > 0:
        probed = _probe_orca_oauth_accounts(
            now_dt, readings_map, config_dir=config_dir, runner=orca_oauth_runner,
        )
        if probed:
            _merge_probed_accounts(accounts, probed)
    return accounts, generated_at, is_fresh


def _local_worker_kind(worker: Any) -> Optional[str]:
    if not isinstance(worker, dict) or str(worker.get("host") or "local").strip().lower() != "local":
        return None
    terminal = str(worker.get("terminalState") or "").strip().lower()
    if (terminal and terminal != "active") or str(worker.get("state") or "").strip().lower() in _TERMINAL_WORKER_STATES:
        return None
    liveness = str(worker.get("liveness") or "").strip().lower()
    if liveness == "exited":
        return None
    agent = worker.get("agent")
    if liveness == "unverifiable" and not (isinstance(agent, str) and bool(agent.strip())):
        return "orphan"
    return "active"


def _collect_active_workers(run_cmd: RunCmdFn, orca_cmd: Optional[str] = None) -> Tuple[Optional[int], Optional[int]]:
    exe = orca_cmd or (os.environ.get("ORCA_CLI_COMMAND") or "").strip() or "orca"
    active_ids, no_agent_ids = set(), set()
    active_anonymous = no_agent_anonymous = 0
    cursor: Optional[str] = None
    for _page in range(MAX_ORCA_PAGES):
        argv = [exe, "orchestration", "worker-list", "--environment", "local", "--terminal-state", "active", "--limit", "100", "--json"]
        if cursor:
            argv.extend(["--cursor", cursor])
        try:
            rc, out = run_cmd(argv, DEFAULT_ORCA_TIMEOUT_S, None)
            doc = json.loads(out) if rc == 0 else None
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None, None
        result = doc.get("result") if isinstance(doc, dict) and doc.get("ok") is True else None
        workers = result.get("workers") if isinstance(result, dict) else None
        if not isinstance(workers, list):
            return None, None
        for worker in workers:
            kind = _local_worker_kind(worker)
            if kind is None:
                continue
            wid = worker.get("dispatchId")
            bucket = no_agent_ids if kind == "orphan" else active_ids
            if isinstance(wid, str) and wid:
                bucket.add(wid)
            elif kind == "orphan":
                no_agent_anonymous += 1
            else:
                active_anonymous += 1
        next_cursor = result.get("nextCursor")
        if not next_cursor:
            return len(active_ids) + active_anonymous, len(no_agent_ids) + no_agent_anonymous
        if not isinstance(next_cursor, str) or next_cursor == cursor:
            return None, None
        cursor = next_cursor
    return None, None


def _invoke_text(run_cmd: RunCmdFn, argv: Sequence[str], timeout: float) -> Optional[str]:
    try:
        rc, out = run_cmd(argv, timeout, None)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out if rc == 0 else None


def _collect_external_procs(run_cmd: RunCmdFn) -> Optional[int]:
    comm_out = _invoke_text(run_cmd, ["ps", "-ww", "-eo", "pid=,stat=,comm="], DEFAULT_PS_TIMEOUT_S)
    args_out = None if comm_out is None else _invoke_text(run_cmd, ["ps", "-ww", "-eo", "pid=,args="], DEFAULT_PS_TIMEOUT_S)
    if comm_out is None or args_out is None:
        return None
    return count_external_procs_from_ps(comm_out, args_out)


def _collect_local(
    run_cmd: RunCmdFn, max_active_workers: int, max_external_procs: int,
    orca_cmd: Optional[str] = None, limits_valid: bool = True,
) -> Dict[str, Any]:
    active_workers, orphans_excluded = _collect_active_workers(run_cmd, orca_cmd=orca_cmd)
    external_procs = _collect_external_procs(run_cmd)
    missing = not limits_valid or active_workers is None or orphans_excluded is None or external_procs is None
    if missing:
        state = "unknown"
    elif active_workers >= max_active_workers or external_procs >= max_external_procs:
        state = "exhausted"
    else:
        state = "enough"
    return {
        "active_workers": active_workers, "orphans_excluded": orphans_excluded,
        "external_procs": external_procs, "state": state,
    }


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
    if key_allow_provider is not None:
        try:
            raw_rows = key_allow_provider(accounts)
        except ConfigFileError:
            raise
        except Exception:
            raw_rows = None
        if isinstance(raw_rows, list):
            out: List[Dict[str, Any]] = []
            for row in raw_rows:
                if not isinstance(row, dict):
                    continue
                allowed_val = row.get("allowed")
                if not is_fresh or not isinstance(allowed_val, bool):
                    allowed_val = None
                model_val = str(row.get("model") or "*").strip()
                if _sensitive_string_reason(model_val) is not None:
                    model_val = "*"
                out.append(_key_allow_row(
                    _sanitize_handle(str(row.get("key") or "unknown")),
                    _sanitize_handle(str(row.get("account") or "unknown")),
                    model_val or "*", allowed_val, _normalize_key_allow_why(allowed_val, row.get("why")),
                ))
            return out
    seen, rows = set(), []
    for acct in accounts:
        pair = (acct["lane"], acct["account"])
        if pair in seen:
            continue
        seen.add(pair)
        rows.append(_key_allow_row("unknown", acct["account"], "%s/*" % acct["lane"], None, "unknown"))
    return rows


_GATEWAY_WINDOW_KEYS = {
    "5h": "5h", "5 hour": "5h", "5 hours": "5h", "7d": "7d", "7 day": "7d", "7 days": "7d", "weekly": "7d",
    "30d": "30d", "30 day": "30d", "30 days": "30d",
    "cursor_models": "cursor_models", "cursor models": "cursor_models",
    "total_credits": "total_credits", "total credits": "total_credits",
    "credits": "credits",
    "extra_credits": "extra_credits", "extra credits": "extra_credits",
    "balance": "balance",
}


def _gateway_key(raw: Any, group: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    if isinstance(raw, str) and "/" in raw:
        gname, win = raw.rsplit("/", 1)
        if raw in KNOWN_AGY_GROUP_WINDOWS or (gname and not win):
            if group not in (None, gname):
                return None, None
            if not win:
                return None, gname
            return ("5h" if win.lower().startswith("5") else "7d"), gname
    if not isinstance(raw, str):
        return None, None
    return _GATEWAY_WINDOW_KEYS.get(raw.strip().lower()), None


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
    req_windows = _lookup_lane_required_windows("claude", readings_map)
    if not req_windows or not _probe_supplied_required_windows(req_windows, frozenset({"7d"})):
        return None
    return _resolve_channel_meta("claude", readings_map)


def _claude_gateway_account(
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    from .policy import read_optional_config_object

    cfg_dir = resolve_config_dir(config_dir=config_dir, env=env)
    try:
        doc = read_optional_config_object(cfg_dir / "lanes.json")
    except ConfigFileError:
        return "claude"
    lanes = doc.get("lanes") if isinstance(doc, dict) else None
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
        if type(ref) is not str or ref == "unknown" or not strict_reading_token(ref):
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
    row = _make_account(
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

    sources = snap.get("sources") if isinstance(snap, dict) else None
    rows = snap.get("quota") if isinstance(snap, dict) else None
    grouped: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    read_times: List[datetime] = []
    fresh_times: List[datetime] = []
    if isinstance(rows, list) and (_gateway_source_ok(sources, "quota") or _gateway_source_ok(sources, "agy")):
        for row in rows:
            if not isinstance(row, dict) or row.get("source") != "measured":
                continue
            raw_channel = str(row.get("channel") or "")
            meta = _resolve_channel_meta(raw_channel, readings_map)
            account = None if meta is None else _normalize_account_handle(str(row.get("account") or ""))
            if meta is None or account is None:
                continue
            read_at = gateway_snapshot.parse_time(row.get("read_at"))
            key, gname = _gateway_key("balance" if row.get("kind") == "balance" else row.get("window"))
            group = gname or meta["group"]
            bucket = grouped.setdefault((meta["lane"], account, group, raw_channel), {
                "meta": meta, "windows": {}, "held": False, "until": False, "resets": [], "reads": {}, "blocked": False, "times": [],
                "family": _infer_agy_family(group) if gname and meta["lane"] == "agy" else meta["family"],
            })
            if "required" not in bucket:
                bucket["required"] = tuple(_gateway_key(name, group)[0] for name in meta["required_windows"])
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
                    and _is_fresh_at(read_at, now_dt, freshness_s)):
                # Only a fresh negative balance is a known fact; an untimed or stale one stays unknown.
                bucket["negative_balance"] = True
            number = _gateway_number(row, key)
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
            key in windows and _is_fresh_at(bucket["reads"].get(key), now_dt, freshness_s)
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
        paid = False if lane in SUBSCRIPTION_LANES else bucket["meta"]["paid"]
        built = _make_account(
            lane=lane, account=account, state=state, family=bucket["family"], group=group,
            paid=paid, windows=windows,
            reset_at=_iso_utc(min(bucket["resets"])) if bucket["resets"] else None,
        )
        if state != "enough":
            built["capacity_unavailable"] = ("paused" if bucket["until"] else "low_headroom") if state == "exhausted" else "unknown"
        accounts.append(built)
        # Each account is judged by its own oldest reading, never by that of another account.
        read_times.extend(bucket["times"])
        own_time = min(bucket["times"], default=None)
        if _is_fresh_at(own_time, now_dt, freshness_s):
            fresh_times.append(own_time)
        elif own_time is not None:
            stale.append(built)
    gateway_ok = _gateway_source_ok(sources, "quota") or _gateway_source_ok(sources, "agy")
    primary_fresh_or_empty = bool(fresh_times) or not read_times
    claude_meta = (
        _claude_gateway_probe_meta(readings_map)
        if claude_7d_probe is not None and freshness_s > 0 and not any(a.get("lane") == "claude" for a in accounts)
        else None
    )
    if claude_meta is not None:
        probed_7d = claude_7d_probe()
        acct_handle = (
            claude_account
            if claude_account and claude_account != "unknown" and strict_reading_token(claude_account)
            else "claude"
        )
        accounts.append(_gateway_claude_row(claude_meta, acct_handle, probed_7d))
        if probed_7d is not None:
            fresh_times.append(now_dt)
    if gateway_ok and freshness_s > 0 and primary_fresh_or_empty:
        probed = _probe_orca_oauth_accounts(
            now_dt, readings_map, config_dir=config_dir, runner=orca_oauth_runner,
        )
        if probed:
            _merge_probed_accounts(accounts, probed)
            fresh_times.append(now_dt)
    fresh = bool(fresh_times)
    generated = min(fresh_times or read_times, default=None)
    if not fresh:
        _force_unknown(accounts)
    for row in stale if fresh else ():
        row.update(state="unknown", capacity_unavailable="unknown")
    return accounts, generated, fresh


def _blocked_snapshot(now_dt: datetime, reason: str) -> Dict[str, Any]:
    return {
        "taken_at": _iso_utc(now_dt), "accounts": [], "key_allow": [],
        "local": {"active_workers": None, "orphans_excluded": None, "external_procs": None, "state": "unknown"},
        "reason": reason,
    }


def _derive_capacity_config_dir(
    eff_config_dir: Optional[Any],
    limits_path: Optional[Path],
    readings_map_path: Optional[Path],
) -> Optional[Any]:
    if eff_config_dir is not None:
        return eff_config_dir
    env_cfg = os.environ.get("WORKRO_CONFIG_DIR")
    if isinstance(env_cfg, str) and env_cfg.strip():
        return None
    parents: List[Path] = []
    for raw_path in (limits_path, readings_map_path):
        if raw_path is None:
            continue
        parent = Path(raw_path).expanduser().absolute().parent
        if parent not in parents:
            parents.append(parent)
    return parents[0] if len(parents) == 1 else None


def snapshot(
    now: Optional[datetime] = None, limits_path: Optional[Path] = None, freshness_s: Optional[int] = None,
    capacity_script: Optional[str] = None, orca_cmd: Optional[str] = None,
    key_allow_provider: Optional[Callable[[Sequence[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    run_cmd: Optional[RunCmdFn] = None, readings_map_path: Optional[Path] = None, *,
    parsed_limits: Optional[Dict[str, Any]] = None, include_accounts: bool = True,
    config_dir: Any = None,
    gateway_runner: Optional[Callable[..., Any]] = None,
    claude_usage_runner: Optional[Callable[..., Any]] = None,
    orca_oauth_runner: Optional[Callable[..., Any]] = None,
    include_remote_load: Optional[bool] = None,
    remote_load_reader: Optional[Callable[[], Tuple[int, str]]] = None,
    remote_load_cache_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Collect readings, using config_dir for the remote load host and default cache root.

    A snapshot without a config directory or an injected remote load reader omits remote load.
    """
    now_dt = _now_utc(now)
    eff_config_dir = config_dir.strip() or None if isinstance(config_dir, str) else config_dir
    eff_limits_path = limits_path
    eff_readings_map_path = readings_map_path
    if eff_config_dir is not None:
        resolved_cfg_dir = resolve_config_dir(config_dir=eff_config_dir)
        if eff_limits_path is None:
            eff_limits_path = resolved_cfg_dir / "limits.json"
        if eff_readings_map_path is None:
            eff_readings_map_path = resolved_cfg_dir / "readings-map.json"
    limits = load_limits(eff_limits_path) if parsed_limits is None else parsed_limits
    if not limits["valid"]:
        return _blocked_snapshot(now_dt, limits["reason"])
    eff_freshness = limits["freshness_s"] if freshness_s is None else int(freshness_s)
    limits_valid = eff_freshness > 0
    readings_map = load_readings_map(eff_readings_map_path)
    if not readings_map["valid"]:
        return _blocked_snapshot(now_dt, readings_map["reason"])
    runner = run_cmd or _default_run_cmd
    accounts: List[Dict[str, Any]] = []
    cap_fresh, taken_dt, key_allow = False, now_dt, []
    if include_accounts:
        resolved_script, cap_err, source_kind = _resolve_capacity_source(capacity_script, config_dir=eff_config_dir)
        if cap_err is not None or (source_kind == "script" and resolved_script is None):
            return _blocked_snapshot(now_dt, cap_err or "capacity_source_missing")
        fresh_s = eff_freshness if limits_valid else 0
        if source_kind == "gateway":
            from . import gateway_snapshot
            probe_fn = (
                (lambda: _probe_claude_usage_7d(config_dir=eff_config_dir, runner=claude_usage_runner))
                if limits_valid and _load_claude_usage_argv(config_dir=eff_config_dir) is not None
                else None
            )
            claude_acct = _claude_gateway_account(config_dir=eff_config_dir) if probe_fn is not None else None
            accounts, generated_at, cap_fresh = _accounts_from_gateway_snapshot(
                gateway_snapshot.fetch_snapshot(
                    config_dir=eff_config_dir, now=now_dt, runner=gateway_runner, quota_only=True,
                ),
                readings_map, now_dt, fresh_s,
                claude_7d_probe=probe_fn,
                claude_account=claude_acct,
                config_dir=eff_config_dir,
                orca_oauth_runner=orca_oauth_runner,
            )
        else:
            capacity_config_dir = _derive_capacity_config_dir(eff_config_dir, limits_path, readings_map_path)
            accounts, generated_at, cap_fresh = _collect_accounts(
                runner, now_dt=now_dt, freshness_s=fresh_s,
                capacity_script=resolved_script, readings_map=readings_map,
                claude_usage_runner=claude_usage_runner,
                config_dir=capacity_config_dir,
                orca_oauth_runner=orca_oauth_runner,
            )
        if not limits_valid:
            cap_fresh = False
            _force_unknown(accounts)
        taken_dt = generated_at if generated_at is not None and generated_at <= now_dt else now_dt
        try:
            key_allow = _build_key_allow(
                accounts, is_fresh=cap_fresh, key_allow_provider=key_allow_provider if limits_valid else None,
            )
        except ConfigFileError as exc:
            return _blocked_snapshot(now_dt, str(exc))
    local = _collect_local(
        runner, max_active_workers=limits["max_active_workers"], max_external_procs=limits["max_external_procs"],
        orca_cmd=orca_cmd, limits_valid=limits_valid,
    )
    result = {
        "taken_at": _iso_utc(taken_dt), "capacity_fresh": cap_fresh,
        "accounts": accounts, "key_allow": key_allow, "local": local,
    }
    read_remote_load = include_accounts if include_remote_load is None else include_remote_load
    if read_remote_load and (eff_config_dir is not None or remote_load_reader is not None):
        remote_load = remote_load_reading(
            now_dt, run_cmd=runner, reader=remote_load_reader, config_dir=eff_config_dir,
            cache_path=remote_load_cache_path, cache_s=eff_freshness,
        )
        if remote_load is not None:
            result["remote_load"] = remote_load
    return result

def main() -> int:
    result = snapshot(config_dir=resolve_config_dir())
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if "reason" in result else 0


if __name__ == "__main__":
    raise SystemExit(main())
