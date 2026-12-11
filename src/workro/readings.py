"""Resource readings snapshot for Workro routing (Python 3.9 stdlib only).

Produces the shared Readings snapshot JSON dict:
  - accounts: capacity-script summary when `WORKRO_CAPACITY_SCRIPT` or `capacity_script` is set; otherwise quota rows from `gateway_snapshot.fetch_snapshot`
  - key_allow: account gateway key->account/model allow list (unknown/null when unread)
  - local: Orca local active workers + external exec process count
"""

from __future__ import annotations

from .policy import ConfigFileError, read_config_object, resolve_config_dir
from .types import strict_reading_token
import hashlib
import json
import logging
import os
import re
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

SUPPORTED_LANES = (
    "codex",
    "grok",
    "cursor",
    "agy",
    "claude",
    "gemini",
    "openai",
    "anthropic",
)
SUPPORTED_LANE_SET = frozenset(SUPPORTED_LANES)
SUBSCRIPTION_LANES = frozenset({"codex", "grok", "cursor", "agy", "claude"})
REMOTE_LANES = ("cursor", "grok", "codex", "anthropic", "openai", "gemini")
VALID_FAMILIES = frozenset({"openai", "anthropic", "google", "xai", "cursor"})
KNOWN_AGY_GROUP_WINDOWS = frozenset({
    "Gemini Models/5h",
    "Gemini Models/weekly",
    "Claude and GPT models/5h",
    "Claude and GPT models/weekly",
})
VALID_REQUIRED_WINDOWS = frozenset({
    "5h",
    "7d",
    "weekly",
    "balance",
    "cursor_models",
}) | KNOWN_AGY_GROUP_WINDOWS

# Real lane->group/provider mappings live outside the repo in
# WORKRO_CONFIG_DIR/readings-map.json; with no local map, group is 'unknown'.
LANE_META: Dict[str, Tuple[str, str, bool]] = {
    # lane -> (default_family, default_group, default_paid)
    "codex": ("openai", "unknown", False),
    "grok": ("xai", "unknown", False),
    "cursor": ("cursor", "unknown", False),
    "agy": ("google", "unknown", False),
    "claude": ("anthropic", "unknown", False),
    "gemini": ("google", "unknown", True),
    "openai": ("openai", "unknown", True),
    "anthropic": ("anthropic", "unknown", True),
}

DEFAULT_FRESHNESS_S = 600
DEFAULT_MAX_EXTERNAL_PROCS = 12
DEFAULT_MAX_ACTIVE_WORKERS = 3
DEFAULT_CAPACITY_TIMEOUT_S = 65
DEFAULT_ORCA_TIMEOUT_S = 10
DEFAULT_PS_TIMEOUT_S = 5
MAX_ORCA_PAGES = 10
MAX_FUTURE_SKEW_S = 60

_TERMINAL_WORKER_STATES = frozenset({
    "succeeded",
    "failed",
    "stopped",
    "abandoned",
    "canceled",
    "cancelled",
    "closed",
    "done",
    "completed",
    "exited",
    "finished",
    "timeout",
    "timed_out",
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
_WIN_7D_RE = re.compile(r"(?:^|·)\s*(?:7\s*days?|weekly(?:\s*\([^)]*\))?|7d)\s+(\d+(?:\.\d+)?)%", re.I)
_WIN_5H_SEG_RE = re.compile(r"^(?:5\s*hours?|5h)\s+(\S+)$", re.I)
_WIN_7D_SEG_RE = re.compile(r"^(?:7\s*days?|weekly(?:\s*\([^)]*\))?|7d)\s+(\S+)$", re.I)
_CURSOR_MODELS_RE = re.compile(r"(?:^|·)\s*Cursor\s+Models\s+(\S+)", re.I)
_CURSOR_TOTAL_ZERO_RE = re.compile(r"(?:^|·)\s*Total\s+0(?:\.0+)?%(?:\s|$|·)", re.I)
_BALANCE_RE = re.compile(r"余额\s*[≈=~:]?\s*([+-]?\$?\s*[+-]?\d+(?:,\d{3})*(?:\.\d+)?)")
_SHORT_RESET_RE = re.compile(r"^(\d{2})-(\d{2})T(\d{2}):(\d{2})Z$")
_FULL_ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_SECRET_RE = re.compile(
    r"(?:^|\b)(?:sk[-_][A-Za-z0-9_-]{6,}|ibk_[A-Za-z0-9_-]+|ghp_[A-Za-z0-9_-]+|"
    r"github_pat_[A-Za-z0-9_-]+|xox[bp]-[A-Za-z0-9_-]+|AKIA[0-9A-Z]{8,}|eyJ[A-Za-z0-9_-]{8,})"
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
        "--add-dir", "--agent", "--conversation", "--effort", "--input-format",
        "--json-schema", "--log-file", "--mode", "--model", "--output-format",
        "--print-timeout", "--project", "--settings", "-r",
    }),
    "cursor-agent": frozenset({
        "--api-key", "-H", "--header", "-e", "--endpoint", "--output-format",
        "--mode", "--model", "--sandbox", "--workspace", "--add-dir",
        "--plugin-dir", "-w", "--worktree", "--worktree-base", "--resume",
    }),
}
_GLOBAL_TASK_MARKER_TOKENS = frozenset({
    "-p", "--print", "--prompt", "--prompt-interactive", "--prompt-file", "--message",
})
_GLOBAL_TASK_MARKER_PREFIXES = ("--prompt=", "--print=", "--message=")

RunCmdFn = Callable[[Sequence[str], Optional[float], Optional[Dict[str, str]]], Tuple[int, str]]


def _default_capacity_script() -> Optional[str]:
    env_override = (os.environ.get("WORKRO_CAPACITY_SCRIPT") or "").strip()
    return env_override or None


def _resolve_capacity_script(capacity_script: Optional[Any] = None) -> Optional[str]:
    if capacity_script is not None:
        raw = os.fspath(capacity_script) if isinstance(capacity_script, os.PathLike) else capacity_script
        cleaned = raw.strip() if isinstance(raw, str) else ""
        return cleaned or None
    return _default_capacity_script()


def _validate_capacity_script(capacity_script: Optional[Any] = None) -> Tuple[Optional[str], Optional[str]]:
    script = _resolve_capacity_script(capacity_script)
    if script is None or "\x00" in script:
        return None, "capacity_source_missing"
    expanded = os.path.expanduser(script)
    try:
        st = os.stat(expanded)
    except OSError:
        return None, "capacity_source_missing"
    if not stat.S_ISREG(st.st_mode):
        return None, "capacity_source_missing"
    if not (st.st_mode & 0o111) or not os.access(expanded, os.X_OK):
        return None, "capacity_source_not_executable"
    return expanded, None


def _resolve_capacity_source(
    capacity_script: Optional[Any] = None,
    *,
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], Optional[str], str]:
    """Script path wins; else a loadable gateway config; else capacity_source_missing."""
    from . import gateway_snapshot

    text = _resolve_capacity_script(capacity_script)
    if text:
        return (*_validate_capacity_script(text), "script")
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
        if not isinstance(model_id, str) or not model_id or model_id != model_id.strip():
            return None
        if not isinstance(family, str) or family not in VALID_FAMILIES:
            return None
        out[model_id] = family
    return out


def load_readings_map(readings_map_path: Optional[Path] = None) -> Dict[str, Any]:
    """Load local lane->group and custom provider mappings from WORKRO_CONFIG_DIR/readings-map.json.

    When the file does not exist, returns an empty valid map so unmapped lanes get group='unknown'.
    When the file exists but is malformed (including unknown required_windows names),
    returns valid=False so callers fail closed.
    """
    path = Path(readings_map_path) if readings_map_path is not None else _default_readings_map_path()
    empty = {"lanes": {}, "providers": {}, "valid": True}
    try:
        doc = read_config_object(path)
    except ConfigFileError as exc:
        return empty if exc.kind == "missing" else dict(empty, valid=False, reason=str(exc))

    invalid = dict(empty, valid=False, reason=f"invalid schema: {path.name}")
    if doc.keys() - {"lanes", "providers"}:
        return invalid
    raw_lanes = doc.get("lanes", {})
    raw_providers = doc.get("providers", {})
    if not isinstance(raw_lanes, dict) or not isinstance(raw_providers, dict):
        return invalid

    lanes: Dict[str, Dict[str, Any]] = {}
    for lane_name, spec in raw_lanes.items():
        if not isinstance(lane_name, str) or not lane_name.strip():
            return invalid
        clean_lane = lane_name.strip()
        if clean_lane in lanes:
            return invalid
        if isinstance(spec, str):
            if not spec.strip():
                return invalid
            lanes[clean_lane] = {"group": spec.strip()}
        elif isinstance(spec, dict):
            if spec.keys() - {"group", "family", "paid", "required_windows", "model_families"}:
                return invalid
            entry: Dict[str, Any] = {}
            if "group" in spec:
                if not isinstance(spec["group"], str) or not spec["group"].strip():
                    return invalid
                entry["group"] = spec["group"].strip()
            if "family" in spec:
                if not isinstance(spec["family"], str) or spec["family"] not in VALID_FAMILIES:
                    return invalid
                entry["family"] = spec["family"]
            eff_paid = LANE_META[clean_lane][2] if clean_lane in LANE_META else True
            if "paid" in spec:
                if not isinstance(spec["paid"], bool):
                    return invalid
                if clean_lane in SUBSCRIPTION_LANES and spec["paid"]:
                    return invalid
                entry["paid"] = spec["paid"]
                eff_paid = spec["paid"]
            if "required_windows" in spec:
                validated_rw = _validate_required_windows(spec["required_windows"], eff_paid, clean_lane)
                if validated_rw is None:
                    return invalid
                entry["required_windows"] = validated_rw
            if "model_families" in spec:
                validated_mf = _validate_model_families(spec["model_families"])
                if validated_mf is None:
                    return invalid
                entry["model_families"] = validated_mf
            lanes[clean_lane] = entry
        else:
            return invalid

    providers: Dict[str, Dict[str, Any]] = {}
    for prov_name, spec in raw_providers.items():
        if not isinstance(prov_name, str) or not prov_name.strip() or not isinstance(spec, dict):
            return invalid
        if spec.keys() - {"lane", "family", "group", "paid", "required_windows"}:
            return invalid
        lane_out = spec.get("lane", prov_name.strip())
        family_out = spec.get("family")
        group_out = spec.get("group", "unknown")
        paid_out = spec.get("paid", True)
        if (
            not isinstance(lane_out, str)
            or not lane_out.strip()
            or not isinstance(family_out, str)
            or family_out not in VALID_FAMILIES
            or not isinstance(group_out, str)
            or not group_out.strip()
            or not isinstance(paid_out, bool)
        ):
            return invalid
        clean_lane_out = lane_out.strip()
        if clean_lane_out in SUBSCRIPTION_LANES and paid_out:
            return invalid
        p_entry: Dict[str, Any] = {
            "lane": clean_lane_out,
            "family": family_out,
            "group": group_out.strip(),
            "paid": paid_out,
        }
        if "required_windows" in spec:
            validated_rw = _validate_required_windows(spec["required_windows"], paid_out, clean_lane_out)
            if validated_rw is None:
                return invalid
            p_entry["required_windows"] = validated_rw
        if prov_name.strip() in providers:
            return invalid
        providers[prov_name.strip()] = p_entry

    return {"lanes": lanes, "providers": providers, "valid": True}


def _lookup_lane_required_windows(
    lane: str,
    readings_map: Dict[str, Any],
) -> Optional[Tuple[str, ...]]:
    lanes_cfg = readings_map.get("lanes") if isinstance(readings_map.get("lanes"), dict) else {}
    lcfg = lanes_cfg.get(lane) if isinstance(lanes_cfg.get(lane), dict) else {}
    if "required_windows" in lcfg:
        rw = lcfg["required_windows"]
        return tuple(rw) if isinstance(rw, (list, tuple)) and rw else None
    providers = readings_map.get("providers") if isinstance(readings_map.get("providers"), dict) else {}
    for spec in providers.values():
        if not isinstance(spec, dict) or spec.get("lane") != lane:
            continue
        if spec.get("paid") is not False:
            continue
        if "required_windows" in spec:
            rw = spec["required_windows"]
            return tuple(rw) if isinstance(rw, (list, tuple)) and rw else None
    return None


def subscription_required_windows(
    lane: str,
    readings_map: Optional[Dict[str, Any]] = None,
) -> Optional[Tuple[str, ...]]:
    """Return required window keys for a subscription lane from readings-map config only."""
    rmap = readings_map if readings_map is not None else {"lanes": {}, "providers": {}, "valid": True}
    if not rmap.get("valid"):
        return None
    return _lookup_lane_required_windows(lane, rmap)


def _parse_lane_required_windows(
    lane: str,
    paid: bool,
    readings_map: Optional[Dict[str, Any]],
) -> Tuple[str, ...]:
    """Config-defined required windows for capacity parsing; empty tuple when undefined."""
    if paid:
        rw = _lookup_lane_required_windows(lane, readings_map) if (
            isinstance(readings_map, dict) and readings_map.get("valid")
        ) else None
        return rw if rw else ("balance",)
    rw = _lookup_lane_required_windows(lane, readings_map) if (
        isinstance(readings_map, dict) and readings_map.get("valid")
    ) else None
    return rw if rw else ()


def _now_utc(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(raw: str) -> Optional[datetime]:
    if not isinstance(raw, str):
        return None
    m = _FULL_ISO_RE.match(raw.strip())
    if not m:
        return None
    year, month, day, hour, minute = (int(m.group(i)) for i in range(1, 6))
    second = int(m.group(6) or 0)
    tz_raw = m.group(7) or "Z"
    if tz_raw == "Z":
        tz = timezone.utc
    else:
        sign = 1 if tz_raw[0] == "+" else -1
        tz_clean = tz_raw[1:].replace(":", "")
        if len(tz_clean) != 4:
            return None
        hours, minutes = int(tz_clean[:2]), int(tz_clean[2:])
        if hours > 23 or minutes > 59:
            return None
        tz = timezone(sign * timedelta(hours=hours, minutes=minutes))
    try:
        dt = datetime(year, month, day, hour, minute, second, tzinfo=tz).astimezone(timezone.utc)
    except ValueError:
        return None
    return None if dt.year < 2000 else dt


def _parse_reset_at(raw: str, ref_dt: datetime) -> Optional[str]:
    text = (raw or "").strip()
    if not text or text == "-":
        return None
    full = _parse_iso(text)
    if full is not None:
        return _iso_utc(full)
    m = _SHORT_RESET_RE.match(text)
    if not m:
        return None
    month, day, hour, minute = (int(m.group(i)) for i in range(1, 5))
    year = ref_dt.year
    try:
        cand = datetime(year, month, day, hour, minute, 0, tzinfo=timezone.utc)
    except ValueError:
        # Handle Feb 29 across leap-year boundary.
        try:
            cand = datetime(year + 1, month, day, hour, minute, 0, tzinfo=timezone.utc)
        except ValueError:
            return None
    # Handle Dec -> Jan rollover when capacity.sh omits YYYY-.
    if (ref_dt - cand).days > 180:
        try:
            cand = datetime(year + 1, month, day, hour, minute, 0, tzinfo=timezone.utc)
        except ValueError:
            return None
    return _iso_utc(cand)


def _sanitize_handle(raw: str) -> str:
    text = (raw or "").strip()
    if not text or text == "-":
        return "unknown"
    unsafe = (
        "@" in text
        or "/" in text
        or "\\" in text
        or any(ch.isspace() for ch in text)
        or bool(_EMAIL_RE.search(text))
        or bool(_SECRET_RE.search(text))
        or len(text) > 40
    )
    if unsafe:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:6]
        return "acct-%s" % digest
    return text


def _parse_pct_number(raw: str) -> Optional[Any]:
    text = (raw or "").strip().rstrip("%")
    if not text or text == "-":
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    if val < 0 or val > 100:
        return None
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
    """Validate local_workers as exactly [soft, hard] ints with 1 <= soft <= hard."""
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


def load_limits(limits_path: Optional[Path] = None) -> Dict[str, Any]:
    """Load threshold limits from the operator's limits.json or an explicit path."""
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
    """Validate thresholds from an already loaded limits document."""
    freshness_s, ok1 = _extract_limit_number(doc, ("freshness_s",), DEFAULT_FRESHNESS_S)
    max_procs, ok2 = _extract_limit_number(
        doc,
        ("local_external_procs_max", "max_external_procs", "external_procs_max", "external_procs"),
        DEFAULT_MAX_EXTERNAL_PROCS,
    )
    soft_workers, hard_workers, ok3 = _parse_local_workers(doc)
    result = {
        "freshness_s": freshness_s,
        "max_external_procs": max_procs,
        "valid": bool(ok1 and ok2 and ok3),
    }
    if ok3:
        result["local_workers_soft"] = soft_workers
        result["max_active_workers"] = hard_workers
    if not result["valid"]:
        result["reason"] = f"invalid threshold in {filename}"
    return result


def _make_account(
    lane: str,
    account: str,
    state: str,
    family: Optional[str] = None,
    group: Optional[str] = None,
    paid: Optional[bool] = None,
    windows: Optional[Dict[str, Optional[Any]]] = None,
    cooldown_until: Optional[str] = None,
    reset_at: Optional[str] = None,
) -> Dict[str, Any]:
    def_family, def_group, def_paid = LANE_META.get(lane, ("openai", "unknown", True))
    win = windows if windows is not None else {}
    out_windows = {k: v for k, v in win.items() if v is not None or k in ("5h", "7d", "cursor_models", "30d", "balance")}
    if not out_windows and win:
        out_windows = dict(win)
    return {
        "lane": lane,
        "account": account,
        "family": family or def_family,
        "group": group or def_group,
        "paid": def_paid if paid is None else bool(paid),
        "state": state if state in ("enough", "exhausted", "unknown") else "unknown",
        "windows": out_windows,
        "cooldown_until": cooldown_until,
        "reset_at": reset_at,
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


def _agy_required_windows_present(
    req_windows: Sequence[str],
    detail: str,
    group_windows: Dict[str, Dict[str, Optional[Any]]],
    group_unparsed: Sequence[str],
    group_name: str,
) -> bool:
    if not req_windows:
        return False
    win = group_windows.get(group_name, {})
    for req in req_windows:
        if req == "5h":
            if win.get("5h") is None or group_name in group_unparsed:
                return False
        elif req in ("7d", "weekly"):
            if win.get("7d") is None or group_name in group_unparsed:
                return False
        elif req in KNOWN_AGY_GROUP_WINDOWS:
            if _parse_agy_named_window_pct(detail, req) is None:
                return False
        else:
            return False
    return True


def _parse_agy_row(
    account: str,
    detail: str,
    status: str,
    reset_at: Optional[str],
    req_windows: Sequence[str] = (),
) -> List[Dict[str, Any]]:
    group_windows: Dict[str, Dict[str, Optional[Any]]] = {}
    group_order: List[str] = []
    group_zero = set()
    group_unparsed = set()

    report_match = _AGY_REPORT_RE.search(detail)
    win_part = detail[: report_match.start()].rstrip(" ·") if report_match else detail

    for seg in win_part.split("·"):
        s = seg.strip()
        if not s:
            continue
        m = _AGY_WIN_RE.match(s)
        if m:
            gname = m.group("group").strip()
            wkey = "5h" if m.group("win").lower().startswith("5") else "7d"
            if gname not in group_windows:
                group_windows[gname] = {"5h": None, "7d": None}
                group_order.append(gname)
            raw_val = m.group("val").strip()
            val = _parse_pct_number(raw_val) if raw_val.endswith("%") else None
            if val is None:
                group_unparsed.add(gname)
            else:
                prev = group_windows[gname][wkey]
                group_windows[gname][wkey] = val if prev is None else min(prev, val)
                if val == 0:
                    group_zero.add(gname)
            continue
        if "/" in s:
            gname, rest = s.rsplit("/", 1)
            gname = gname.strip()
            rtoks = rest.strip().split()
            if gname and len(rtoks) >= 2:
                if gname not in group_windows:
                    group_windows[gname] = {"5h": None, "7d": None}
                    group_order.append(gname)
                raw_val = rtoks[-1]
                val = _parse_pct_number(raw_val) if raw_val.endswith("%") else None
                if val is None:
                    group_unparsed.add(gname)
                elif val == 0:
                    group_zero.add(gname)

    ok_groups: List[str] = []
    breakdown_states: Dict[str, str] = {}
    if report_match:
        ok_raw = report_match.group("ok").strip()
        if ok_raw and ok_raw != "无":
            for item in ok_raw.split("、"):
                g = item.strip()
                if g:
                    ok_groups.append(g)
                    if g not in group_order:
                        group_order.append(g)
        bd_raw = (report_match.group("breakdown") or "").strip()
        if bd_raw:
            for item in bd_raw.split("，"):
                im = _AGY_BREAKDOWN_ITEM_RE.match(item.strip())
                if not im:
                    continue
                g = im.group("group").strip()
                word = im.group("word")
                if g not in group_order:
                    group_order.append(g)
                if word == "确认够用":
                    breakdown_states[g] = "enough"
                elif word == "确认不够":
                    breakdown_states[g] = "exhausted"
                else:
                    breakdown_states[g] = "unknown"

    if not group_order:
        std_win = _parse_standard_windows(detail)
        if _has_zero_key_window("agy", detail, std_win) or status in ("暂停", "余量低"):
            fallback_state = "exhausted"
        else:
            # Unparsed or missing AGY windows must never fall back to status='可用' as enough.
            fallback_state = "unknown"
        return [
            _make_account(
                lane="agy",
                account=account,
                state=fallback_state,
                windows=std_win,
                reset_at=reset_at,
            )
        ]

    ok_set = set(ok_groups)
    has_group_report = bool(report_match)
    results: List[Dict[str, Any]] = []
    for g in group_order:
        win = group_windows.get(g, {"5h": None, "7d": None})
        w5, w7 = win.get("5h"), win.get("7d")
        has_zero = (g in group_zero) or (w5 == 0) or (w7 == 0)
        req_ok = _agy_required_windows_present(req_windows, detail, group_windows, group_unparsed, g)
        windows_complete = (w5 is not None) and (w7 is not None) and (g not in group_unparsed) and req_ok

        if has_zero:
            gstate = "exhausted"
        elif status == "未知":
            gstate = "unknown"
        elif status in ("暂停", "余量低"):
            gstate = "unknown" if breakdown_states.get(g) == "unknown" else "exhausted"
        elif status == "部分受限":
            if has_group_report and g in ok_set and breakdown_states.get(g, "enough") == "enough":
                gstate = "enough" if windows_complete else "unknown"
            elif breakdown_states.get(g) == "exhausted":
                gstate = "exhausted"
            else:
                gstate = "unknown"
        elif status == "可用":
            if breakdown_states.get(g) == "exhausted":
                gstate = "exhausted"
            elif breakdown_states.get(g) == "unknown":
                gstate = "unknown"
            elif has_group_report and g not in ok_set:
                gstate = "unknown"
            elif not windows_complete:
                gstate = "unknown"
            else:
                gstate = "enough"
        else:
            gstate = "unknown"

        g_reset = None if (status == "部分受限" and gstate == "enough") else reset_at
        results.append(
            _make_account(
                lane="agy",
                account=account,
                state=gstate,
                family=_infer_agy_family(g),
                group=g,
                paid=False,
                windows=win,
                reset_at=g_reset,
            )
        )
    return results


def _parse_standard_windows(detail: str) -> Dict[str, Optional[Any]]:
    vals_5h = [v for m in _WIN_5H_RE.finditer(detail) for v in (_parse_pct_number(m.group(1)),) if v is not None]
    vals_7d = [v for m in _WIN_7D_RE.finditer(detail) for v in (_parse_pct_number(m.group(1)),) if v is not None]
    return {
        "5h": min(vals_5h) if vals_5h else None,
        "7d": min(vals_7d) if vals_7d else None,
    }


def _has_unparsable_window_segment(detail: str, key: str) -> bool:
    pat = _WIN_5H_SEG_RE if key == "5h" else _WIN_7D_SEG_RE
    for seg in detail.split("·"):
        m = pat.match(seg.strip())
        if not m:
            continue
        raw_val = m.group(1).strip()
        if not raw_val.endswith("%") or _parse_pct_number(raw_val) is None:
            return True
    return False


def _parse_cursor_models_pct(detail: str) -> Optional[Any]:
    vals = []
    for m in _CURSOR_MODELS_RE.finditer(detail):
        raw_val = m.group(1).strip()
        if not raw_val.endswith("%"):
            continue
        parsed = _parse_pct_number(raw_val)
        if parsed is not None:
            vals.append(parsed)
    return min(vals) if vals else None


def _parse_balance_value(detail: str) -> Optional[float]:
    m = _BALANCE_RE.search(detail)
    if not m:
        return None
    raw = m.group(1).replace(",", "").replace("$", "").replace(" ", "")
    try:
        return float(raw)
    except ValueError:
        return None


def _has_zero_key_window(lane: str, detail: str, windows: Dict[str, Optional[Any]]) -> bool:
    if windows.get("5h") == 0 or windows.get("7d") == 0:
        return True
    if windows.get("cursor_models") == 0:
        return True
    if lane == "cursor" and _CURSOR_TOTAL_ZERO_RE.search(detail):
        return True
    cm = windows.get("cursor_models")
    if cm is None:
        cm = _parse_cursor_models_pct(detail)
    if cm == 0:
        return True
    return False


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
    report_match = _AGY_REPORT_RE.search(detail)
    win_part = detail[: report_match.start()].rstrip(" ·") if report_match else detail

    vals = []
    for seg in win_part.split("·"):
        s = seg.strip()
        m = _AGY_WIN_RE.match(s)
        if not m:
            continue
        seg_key = (m.group("group").strip().lower(), _norm_agy_win_name(m.group("win")))
        if seg_key != target_key:
            continue
        raw_val = m.group("val").strip()
        if not raw_val.endswith("%"):
            return None
        parsed = _parse_pct_number(raw_val)
        if parsed is None:
            return None
        vals.append(parsed)
    return min(vals) if vals else None


def _required_windows_satisfied(
    req_windows: Sequence[str],
    detail: str,
    windows: Dict[str, Optional[Any]],
) -> bool:
    if not req_windows:
        return False
    for req in req_windows:
        if req == "5h":
            if windows.get("5h") is None or _has_unparsable_window_segment(detail, "5h"):
                return False
        elif req in ("7d", "weekly"):
            if windows.get("7d") is None or _has_unparsable_window_segment(detail, "7d"):
                return False
        elif req == "cursor_models":
            cm = windows.get("cursor_models")
            if cm is None:
                cm = _parse_cursor_models_pct(detail)
            if cm is None or cm <= 0:
                return False
        elif req == "balance":
            bal = _parse_balance_value(detail)
            if bal is None or bal <= 0:
                return False
        elif req in KNOWN_AGY_GROUP_WINDOWS:
            pct = _parse_agy_named_window_pct(detail, req)
            if pct is None or pct <= 0:
                return False
        else:
            # Unknown window name => fail closed, never skip.
            return False
    return True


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


def _mark_capacity_availability(row, status, threshold, required_windows, detail):
    if status == "暂停":
        row["capacity_unavailable"] = "paused"
    elif status == "余量低":
        row["capacity_unavailable"] = "low_headroom"
    elif status == "未知":
        row["capacity_unavailable"] = "unknown"
    elif row["state"] == "exhausted":
        row["capacity_unavailable"] = "low_headroom"
    elif row["state"] != "enough" or threshold is None:
        row["capacity_unavailable"] = "unknown"
    else:
        for window in required_windows:
            if window == "balance":
                continue
            if window in KNOWN_AGY_GROUP_WINDOWS:
                value = _parse_agy_named_window_pct(detail, window)
            else:
                value = row["windows"].get("7d" if window == "weekly" else window)
            if value is None:
                row["capacity_unavailable"] = "unknown"
                break
            if value < threshold:
                row["capacity_unavailable"] = "low_headroom"
                break


def restrict_lane_accounts(lane, accounts, *, fresh, now_dt, capacity_fresh):
    """Bind a lane to its configured summary account without falling back to another account."""
    if "account_ref" not in lane:
        logging.getLogger(__name__).debug("lane %s: no_account_ref", lane["id"])
        return accounts, None
    account_ref = lane["account_ref"]
    bound = [row for row in accounts if row.get("account") == account_ref]
    if not fresh or now_dt is None or capacity_fresh is not True or not bound:
        return [], "reading_stale"
    if len(bound) != 1:
        return [], "unknown"
    row = bound[0]
    reset = row.get("reset_at")
    if reset is not None:
        reset_at = _parse_iso(reset)
        if reset_at is None or reset_at <= now_dt:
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
    """Parse `capacity.sh summary` stdout into the shared accounts list."""
    accounts, _gen_at, _fresh = _parse_capacity_summary_with_meta(
        text, now=now, freshness_s=freshness_s, readings_map=readings_map
    )
    return accounts


def _resolve_channel_meta(
    raw_channel: str,
    readings_map: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    rmap = readings_map or {}
    providers = rmap.get("providers") if isinstance(rmap.get("providers"), dict) else {}
    lanes_cfg = rmap.get("lanes") if isinstance(rmap.get("lanes"), dict) else {}

    if raw_channel in providers:
        spec = providers[raw_channel]
        lane_name = spec["lane"]
        paid = spec["paid"]
        req_win = _parse_lane_required_windows(lane_name, paid, rmap)
        return {
            "lane": lane_name,
            "family": spec["family"],
            "group": spec["group"],
            "paid": paid,
            "required_windows": req_win,
        }

    if raw_channel not in SUPPORTED_LANE_SET:
        return None

    def_family, def_group, def_paid = LANE_META[raw_channel]
    lcfg = lanes_cfg.get(raw_channel) if isinstance(lanes_cfg.get(raw_channel), dict) else {}
    paid = lcfg.get("paid", def_paid)
    req_win = _parse_lane_required_windows(raw_channel, paid, rmap)
    return {
        "lane": raw_channel,
        "family": lcfg.get("family", def_family),
        "group": lcfg.get("group", def_group),
        "paid": paid,
        "required_windows": req_win,
    }


def _parse_capacity_summary_with_meta(
    text: str,
    now: Optional[datetime] = None,
    freshness_s: int = DEFAULT_FRESHNESS_S,
    readings_map: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], Optional[datetime], bool]:
    now_dt = _now_utc(now)
    map_invalid = isinstance(readings_map, dict) and readings_map.get("valid") is False
    effective_map = None if map_invalid else readings_map
    generated_at = _extract_capacity_generated_at(text or "")
    if generated_at is None or freshness_s <= 0:
        is_fresh = False
    else:
        age_s = (now_dt - generated_at).total_seconds()
        is_fresh = (-MAX_FUTURE_SKEW_S) <= age_s <= float(freshness_s)

    ref_dt = generated_at or now_dt
    lines = (text or "").splitlines()
    threshold_match = _HEADER_THRESHOLD_RE.search("\n".join(lines[:5]))
    threshold = _parse_pct_number(threshold_match.group(1)) if threshold_match else None
    table_start = None
    for idx, line in enumerate(lines):
        if line.strip().startswith("通道") and "账户" in line and "状态" in line:
            table_start = idx + 1
            break

    if table_start is None:
        return [], generated_at, False

    accounts: List[Dict[str, Any]] = []

    for line in lines[table_start:]:
        stripped = line.strip()
        if not stripped or stripped.startswith("按服务商") or stripped.startswith("异常"):
            break
        parts = stripped.split(None, 2)
        if not parts:
            continue
        raw_channel = parts[0]
        if raw_channel == "*":
            continue
        meta = _resolve_channel_meta(raw_channel, effective_map)
        if meta is None:
            continue

        lane = meta["lane"]
        if len(parts) < 2:
            continue

        raw_account = parts[1]
        account = _normalize_account_handle(raw_account)
        if account is None:
            continue
        if len(parts) < 3:
            accounts.append(
                _make_account(
                    lane=lane,
                    account=account,
                    state="unknown",
                    family=meta["family"],
                    group=meta["group"],
                    paid=meta["paid"],
                )
            )
            continue

        m = _ROW_TAIL_RE.match(parts[2])
        if not m:
            accounts.append(
                _make_account(
                    lane=lane,
                    account=account,
                    state="unknown",
                    family=meta["family"],
                    group=meta["group"],
                    paid=meta["paid"],
                )
            )
            continue

        detail = m.group("detail").strip()
        status = m.group("status")
        reset_at = _parse_reset_at(m.group("reset"), ref_dt)

        if lane == "agy":
            rows = _parse_agy_row(account, detail, status, reset_at, req_windows=meta["required_windows"])
            for row in rows:
                _mark_capacity_availability(row, status, threshold, meta["required_windows"], detail)
            accounts.extend(rows)
            continue

        # Required windows and paid flag come strictly from the lane and trusted local map,
        # never from free text like '余额' in the detail column.
        paid = False if lane in SUBSCRIPTION_LANES else meta["paid"]
        windows = _parse_standard_windows(detail)
        req_windows = meta["required_windows"]
        if "cursor_models" in req_windows:
            cursor_models = _parse_cursor_models_pct(detail)
            if cursor_models is not None:
                windows["cursor_models"] = cursor_models
        if (lane in SUBSCRIPTION_LANES or not paid) and "balance" in req_windows:
            req_windows = ()
        bal_val = _parse_balance_value(detail) if (paid and "balance" in req_windows) else None

        if _has_zero_key_window(lane, detail, windows) or (bal_val is not None and bal_val <= 0):
            state = "exhausted"
        elif status in ("暂停", "余量低"):
            state = "exhausted"
        elif status == "可用":
            state = "enough" if _required_windows_satisfied(req_windows, detail, windows) else "unknown"
        else:
            # '未知', '部分受限' on non-agy lane, or anything unexpected => unknown.
            state = "unknown"

        row = _make_account(lane=lane, account=account, state=state, family=meta["family"],
                            group=meta["group"], paid=paid, windows=windows, reset_at=reset_at)
        _mark_capacity_availability(row, status, threshold, req_windows, detail)
        accounts.append(row)

    if not is_fresh or map_invalid:
        for acct in accounts:
            acct["state"] = "unknown"

    return accounts, generated_at, (is_fresh and not map_invalid)


# ---------- External process counting (aligned with local-run.sh OPS-18) ----------

def _has_claude_print_flag(tokens: Sequence[str]) -> bool:
    i, n = 0, len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--":
            break
        if tok in ("-p", "--print"):
            return True
        if tok.startswith("-"):
            if "=" not in tok and i + 1 < n and not tokens[i + 1].startswith("-"):
                i += 2
            else:
                i += 1
        else:
            break
    return False


def _has_codex_exec_subcmd(tokens: Sequence[str]) -> bool:
    i, n = 0, len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--":
            break
        if tok == "exec":
            return True
        if tok.startswith("-"):
            if "=" not in tok and i + 1 < n and not tokens[i + 1].startswith("-") and tokens[i + 1] != "exec":
                i += 2
            else:
                i += 1
        else:
            break
    return False


def _has_task_marker_before_dash(tokens: Sequence[str]) -> bool:
    for tok in tokens:
        if tok == "--":
            break
        if tok in _GLOBAL_TASK_MARKER_TOKENS or any(tok.startswith(p) for p in _GLOBAL_TASK_MARKER_PREFIXES):
            return True
    return False


def _first_positional_subcmd(tokens: Sequence[str], exe_name: str) -> Optional[str]:
    task_flags = _CLI_TASK_FLAGS.get(exe_name, frozenset())
    value_flags = _CLI_VALUE_FLAGS.get(exe_name, frozenset())
    persistent = _PERSISTENT_ACP_SUBCMDS.get(exe_name, ())
    i, n = 0, len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--":
            return tokens[i + 1] if (i + 1 < n and tokens[i + 1] in persistent) else None
        flag_name = tok.split("=", 1)[0]
        if flag_name in task_flags:
            return None
        if tok.startswith("-"):
            if "=" not in tok and flag_name in value_flags and i + 1 < n and not tokens[i + 1].startswith("-"):
                i += 2
            else:
                i += 1
        else:
            return tok
    return None


def _rest_tokens_for_comm(comm_clean: str, comm_base: str, args_clean: str, tokens: Sequence[str]) -> List[str]:
    if comm_clean and args_clean.startswith(comm_clean):
        rest = args_clean[len(comm_clean) :].strip()
        return rest.split() if rest else []
    if tokens and os.path.basename(tokens[0]).lstrip("-") == comm_base:
        return list(tokens[1:])
    if comm_base and args_clean:
        marker = "/" + comm_base
        idx = 0
        while True:
            pos = args_clean.find(marker, idx)
            if pos < 0:
                break
            end = pos + len(marker)
            if end == len(args_clean) or args_clean[end] in (" ", "\t"):
                rest = args_clean[end:].strip()
                return rest.split() if rest else []
            idx = pos + 1
    return list(tokens)


def _match_exec_and_args(exe_name: str, rest_tokens: Sequence[str]) -> bool:
    if exe_name == "cursor-agent-worker":
        return False
    if exe_name in _PERSISTENT_ACP_SUBCMDS:
        if _has_task_marker_before_dash(rest_tokens):
            return True
        if exe_name == "grok":
            return list(rest_tokens) not in (["agent"], ["agent", "stdio"])
        subcmd = _first_positional_subcmd(rest_tokens, exe_name)
        return subcmd not in _PERSISTENT_ACP_SUBCMDS[exe_name]
    if exe_name in _DIRECT_TARGETS:
        return True
    if exe_name == "claude":
        return _has_claude_print_flag(rest_tokens)
    if exe_name == "codex":
        return _has_codex_exec_subcmd(rest_tokens)
    return False


def _skip_interp_flags(
    rest: Sequence[str],
    abort_flags: Sequence[str],
    value_flags: Sequence[str] = (),
    short_abort_chars: str = "",
    skip_assignments: bool = False,
) -> Optional[int]:
    i = 0
    while i < len(rest):
        t = rest[i]
        if t == "--":
            return i + 1
        if t in abort_flags:
            return None
        if t in value_flags:
            i += 2
            continue
        if short_abort_chars and t.startswith("-") and len(t) > 1 and not t.startswith("--"):
            if any(ch in t[1:] for ch in short_abort_chars):
                return None
            i += 1
            continue
        if t.startswith("-") or (skip_assignments and "=" in t and not t.startswith("/")):
            i += 1
            continue
        return i
    return None


def _unwrap_interpreter(tokens: Sequence[str], depth: int = 0) -> Optional[Tuple[str, List[str]]]:
    if not tokens or depth > 3:
        return None
    head = os.path.basename(tokens[0]).lstrip("-")
    rest = list(tokens[1:])

    if head == "env":
        idx = _skip_interp_flags(
            rest, ("-S", "--split-string"), ("-u", "--unset", "-C", "--chdir"), skip_assignments=True
        )
        return _unwrap_interpreter(rest[idx:], depth + 1) if (idx is not None and idx < len(rest)) else None
    if head in _SHELL_INTERPS:
        idx = _skip_interp_flags(rest, ("-c", "-s", "--command"), ("-o", "+o"), short_abort_chars="cs")
    elif head in _JS_INTERPS:
        idx = _skip_interp_flags(
            rest, ("-e", "--eval", "-p", "--print", "eval", "repl"), ("-r", "--require", "--import", "--loader")
        )
    elif head in _PY_INTERPS:
        idx = _skip_interp_flags(rest, ("-c", "-m"), short_abort_chars="cm")
    else:
        return head, rest
    return (os.path.basename(rest[idx]), rest[idx + 1 :]) if (idx is not None and idx < len(rest)) else None


def _is_external_exec_proc(comm: str, args: str) -> bool:
    comm_clean = comm.strip()
    comm_base = os.path.basename(comm_clean).lstrip("-")
    args_clean = args.strip()
    tokens = args_clean.split() if args_clean else []

    if comm_base == "cursor-agent-worker":
        return False
    if comm_base in _DIRECT_TARGETS:
        if comm_base in _PERSISTENT_ACP_SUBCMDS:
            rest = _rest_tokens_for_comm(comm_clean, comm_base, args_clean, tokens)
            return _match_exec_and_args(comm_base, rest)
        return True
    if comm_base in ("claude", "codex"):
        if comm_clean and args_clean.startswith(comm_clean):
            rest = args_clean[len(comm_clean) :].split()
        else:
            rest = tokens[1:]
        return _match_exec_and_args(comm_base, rest)

    if comm_base in _SHELL_INTERPS or comm_base in _JS_INTERPS or comm_base in _PY_INTERPS or comm_base == "env":
        if not tokens:
            return False
        unwrapped = _unwrap_interpreter(tokens)
        if unwrapped is None:
            return False
        exe_name, rest = unwrapped
        if exe_name == "cursor-agent-worker":
            return False
        if _match_exec_and_args(exe_name, rest):
            return True
        if exe_name == "orca-provider-exec" and "--" in rest:
            inner = rest[rest.index("--") + 1 :]
            inner_unwrapped = _unwrap_interpreter(inner) if inner else None
            if inner_unwrapped is not None:
                return _match_exec_and_args(inner_unwrapped[0], inner_unwrapped[1])
        return False

    return False


def count_external_procs_from_ps(
    comm_output: str,
    args_output: str,
    self_pid: Optional[int] = None,
) -> Optional[int]:
    """Count external agent execution processes from `ps` comm/args outputs."""
    if not isinstance(comm_output, str) or not isinstance(args_output, str):
        return None
    skip_pid = os.getpid() if self_pid is None else self_pid
    args_by_pid: Dict[int, str] = {}
    for line in args_output.splitlines():
        s = line.strip()
        if not s:
            continue
        parts = s.split(None, 1)
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        args_by_pid[int(parts[0])] = parts[1]

    count = 0
    saw_row = False
    for line in comm_output.splitlines():
        s = line.strip()
        if not s:
            continue
        parts = s.split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        saw_row = True
        pid = int(parts[0])
        if pid == skip_pid:
            continue
        if parts[1].startswith("Z"):
            continue
        if _is_external_exec_proc(parts[2], args_by_pid.get(pid, "")):
            count += 1

    if not saw_row and comm_output.strip():
        return None
    return count


# ---------- Subprocess execution & collectors ----------

def _default_run_cmd(
    argv: Sequence[str],
    timeout: Optional[float] = None,
    env: Optional[Dict[str, str]] = None,
) -> Tuple[int, str]:
    proc = subprocess.run(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        env=env,
    )
    return proc.returncode, proc.stdout.decode("utf-8", "replace")


def _collect_accounts(
    run_cmd: RunCmdFn,
    now_dt: datetime,
    freshness_s: int,
    capacity_script: Optional[str] = None,
    readings_map: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], Optional[datetime], bool]:
    script, err = _validate_capacity_script(capacity_script)
    if err is not None or script is None:
        return [], None, False
    env = dict(os.environ)
    env["WF_CAPACITY_MAX_AGE_SEC"] = str(int(freshness_s))
    try:
        rc, out = run_cmd(["bash", script, "summary"], DEFAULT_CAPACITY_TIMEOUT_S, env)
    except (OSError, subprocess.TimeoutExpired):
        return [], None, False

    if not isinstance(out, str):
        return [], None, False
    accounts, generated_at, is_fresh = _parse_capacity_summary_with_meta(
        out, now=now_dt, freshness_s=freshness_s, readings_map=readings_map
    )
    if rc != 0:
        for acct in accounts:
            acct["state"] = "unknown"
        return accounts, generated_at, False
    return accounts, generated_at, is_fresh


def _collect_active_workers(
    run_cmd: RunCmdFn,
    orca_cmd: Optional[str] = None,
) -> Tuple[Optional[int], Optional[int]]:
    """Return (active worker count, orphans_excluded count) from Orca worker-list."""
    exe = orca_cmd or (os.environ.get("ORCA_CLI_COMMAND") or "").strip() or "orca"
    active_ids: set = set()
    active_anonymous = 0
    no_agent_ids: set = set()
    no_agent_anonymous = 0
    cursor: Optional[str] = None

    for _page in range(MAX_ORCA_PAGES):
        argv = [
            exe,
            "orchestration",
            "worker-list",
            "--environment",
            "local",
            "--terminal-state",
            "active",
            "--limit",
            "100",
            "--json",
        ]
        if cursor:
            argv.extend(["--cursor", cursor])
        try:
            rc, out = run_cmd(argv, DEFAULT_ORCA_TIMEOUT_S, None)
        except (OSError, subprocess.TimeoutExpired):
            return None, None
        if rc != 0:
            return None, None
        try:
            doc = json.loads(out)
        except ValueError:
            return None, None
        if not isinstance(doc, dict) or doc.get("ok") is not True:
            return None, None
        result = doc.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("workers"), list):
            return None, None

        for w in result["workers"]:
            if not isinstance(w, dict):
                continue
            host = str(w.get("host") or "local").strip().lower()
            if host != "local":
                continue
            tstate = str(w.get("terminalState") or "").strip().lower()
            if tstate and tstate != "active":
                continue
            state = str(w.get("state") or "").strip().lower()
            if state in _TERMINAL_WORKER_STATES:
                continue
            liveness = str(w.get("liveness") or "").strip().lower()
            if liveness == "exited":
                continue
            agent = w.get("agent")
            has_agent = isinstance(agent, str) and bool(agent.strip())
            wid = w.get("dispatchId")
            if liveness == "unverifiable" and not has_agent:
                if isinstance(wid, str) and wid:
                    no_agent_ids.add(wid)
                else:
                    no_agent_anonymous += 1
                continue
            if isinstance(wid, str) and wid:
                active_ids.add(wid)
            else:
                active_anonymous += 1

        next_cursor = result.get("nextCursor")
        if not next_cursor:
            return (
                len(active_ids) + active_anonymous,
                len(no_agent_ids) + no_agent_anonymous,
            )
        if not isinstance(next_cursor, str) or next_cursor == cursor:
            return None, None
        cursor = next_cursor

    # Pagination did not finish within page cap => fail-closed.
    return None, None


def _collect_external_procs(run_cmd: RunCmdFn) -> Optional[int]:
    try:
        rc1, comm_out = run_cmd(["ps", "-ww", "-eo", "pid=,stat=,comm="], DEFAULT_PS_TIMEOUT_S, None)
        if rc1 != 0:
            return None
        rc2, args_out = run_cmd(["ps", "-ww", "-eo", "pid=,args="], DEFAULT_PS_TIMEOUT_S, None)
        if rc2 != 0:
            return None
    except (OSError, subprocess.TimeoutExpired):
        return None
    return count_external_procs_from_ps(comm_out, args_out)


def _collect_local(
    run_cmd: RunCmdFn,
    max_active_workers: int,
    max_external_procs: int,
    orca_cmd: Optional[str] = None,
    limits_valid: bool = True,
) -> Dict[str, Any]:
    active_workers, orphans_excluded = _collect_active_workers(run_cmd, orca_cmd=orca_cmd)
    external_procs = _collect_external_procs(run_cmd)
    if not limits_valid or active_workers is None or orphans_excluded is None:
        state = "unknown"
    elif external_procs is None:
        state = "unknown"
    elif active_workers >= max_active_workers or external_procs >= max_external_procs:
        state = "exhausted"
    else:
        state = "enough"
    return {
        "active_workers": active_workers,
        "orphans_excluded": orphans_excluded,
        "external_procs": external_procs,
        "state": state,
    }


def _normalize_key_allow_why(allowed_val: Optional[bool], raw_why: Any) -> str:
    if allowed_val is None or type(raw_why) is not str:
        return "unknown"
    if allowed_val is True:
        return "served" if raw_why == "served" else "unknown"
    if allowed_val is False:
        return raw_why if raw_why in ("not_served", "not_in_catalog") else "unknown"
    return "unknown"


def _build_key_allow(
    accounts: Sequence[Dict[str, Any]],
    is_fresh: bool,
    key_allow_provider: Optional[Callable[[Sequence[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    """Build key_allow entries.

    No read-only gateway key->account allow reader is available from the legacy
    scripts, so default emits allowed=None (unknown) for every account handle.
    """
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
                why_val = _normalize_key_allow_why(allowed_val, row.get("why"))
                model_val = str(row.get("model") or "*").strip()
                if _EMAIL_RE.search(model_val) or _SECRET_RE.search(model_val):
                    model_val = "*"
                out.append({
                    "key": _sanitize_handle(str(row.get("key") or "unknown")),
                    "account": _sanitize_handle(str(row.get("account") or "unknown")),
                    "model": model_val or "*",
                    "allowed": allowed_val,
                    "why": why_val,
                })
            return out

    seen = set()
    rows: List[Dict[str, Any]] = []
    for acct in accounts:
        pair = (acct["lane"], acct["account"])
        if pair in seen:
            continue
        seen.add(pair)
        rows.append({
            "key": "unknown",
            "account": acct["account"],
            "model": "%s/*" % acct["lane"],
            "allowed": None,
            "why": "unknown",
        })
    return rows


_GATEWAY_WINDOW_KEYS = {
    "5h": "5h", "5 hour": "5h", "5 hours": "5h", "7d": "7d", "7 day": "7d", "7 days": "7d", "weekly": "7d",
    "30d": "30d", "30 days": "30d", "cursor_models": "cursor_models", "cursor models": "cursor_models", "balance": "balance",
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


def _accounts_from_gateway_snapshot(
    snap: Dict[str, Any], readings_map: Optional[Dict[str, Any]], now_dt: datetime, freshness_s: int,
) -> Tuple[List[Dict[str, Any]], Optional[datetime], bool]:
    """Map fetch_snapshot quota rows onto readings accounts."""
    from . import gateway_snapshot

    sources = snap.get("sources") if isinstance(snap, dict) else None
    quota_state = sources.get("quota") if isinstance(sources, dict) else None
    agy_state = sources.get("agy") if isinstance(sources, dict) else None
    rows = snap.get("quota") if isinstance(snap, dict) else None
    quota_ok = isinstance(quota_state, dict) and quota_state.get("status") == "ok"
    agy_ok = isinstance(agy_state, dict) and agy_state.get("status") == "ok"
    if not isinstance(rows, list) or not (quota_ok or agy_ok):
        return [], None, False
    grouped: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    read_times: List[datetime] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("source") != "measured":
            continue
        meta = _resolve_channel_meta(str(row.get("channel") or ""), readings_map)
        account = None if meta is None else _normalize_account_handle(str(row.get("account") or ""))
        if meta is None or account is None:
            continue
        read_at = gateway_snapshot.parse_time(row.get("read_at"))
        if read_at is not None:
            read_times.append(read_at)
        key, gname = _gateway_key("balance" if row.get("kind") == "balance" else row.get("window"))
        group = gname or meta["group"]
        bucket = grouped.setdefault((meta["lane"], account, group), {
            "meta": meta, "windows": {}, "held": False, "until": False, "resets": [], "reads": {},
            "blocked": False,
            "family": _infer_agy_family(group) if gname and meta["lane"] == "agy" else meta["family"],
        })
        if row.get("unhealthy") is True or (row.get("kind") != "balance" and row.get("window") is None):
            bucket["blocked"] = True
        bucket["held"] = bucket["held"] or row.get("held") is True
        bucket["until"] = bucket["until"] or row.get("held_why") == "until"
        reset = gateway_snapshot.parse_time(row.get("resets_at"))
        if reset is not None:
            bucket["resets"].append(reset)
        if key == "balance":
            val = row.get("balance")
            number = float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None
            if number is None or number != number or number < 0 or number == float("inf"):
                continue
        else:
            rem = None if key is None else row.get("remaining")
            if isinstance(rem, bool) or not isinstance(rem, (int, float)):
                continue
            number = float(rem) * 100.0
            if number != number or number < 0 or number > 100:
                continue
            number = int(number) if number.is_integer() else number
        prev = bucket["windows"].get(key)
        bucket["windows"][key] = number if prev is None else min(prev, number)
        seen_read = bucket["reads"]
        if key in seen_read and (seen_read[key] is None or read_at is None):
            seen_read[key] = None
        elif key not in seen_read:
            seen_read[key] = read_at
        else:
            seen_read[key] = min(seen_read[key], read_at)
    accounts: List[Dict[str, Any]] = []
    for (lane, account, group), bucket in grouped.items():
        windows, req = bucket["windows"], bucket["meta"].get("required_windows") or ()
        seen_read = bucket["reads"]
        req_ok = bool(req)
        nonpositive = bucket["held"] or any(v == 0 for v in windows.values())
        for name in req:
            wkey, _gname = _gateway_key(name, group)
            val = None if wkey is None else windows.get(wkey)
            moment = None if wkey is None else seen_read.get(wkey)
            age = None if moment is None else (now_dt - moment).total_seconds()
            row_fresh = age is not None and freshness_s > 0 and (-MAX_FUTURE_SKEW_S) <= age <= float(freshness_s)
            if val is None or not row_fresh:
                req_ok = False
                break
            if val <= 0:
                nonpositive = True
        # A missing, untimed, or stale required reading stays unknown and cannot borrow another account's clock.
        state = "unknown" if bucket["blocked"] or not req_ok else ("exhausted" if nonpositive else "enough")
        built = _make_account(
            lane=lane, account=account, state=state, family=bucket["family"], group=group,
            paid=bucket["meta"]["paid"], windows=windows,
            reset_at=_iso_utc(min(bucket["resets"])) if bucket["resets"] else None,
        )
        if state != "enough":
            built["capacity_unavailable"] = ("paused" if bucket["until"] else "low_headroom") if state == "exhausted" else "unknown"
        accounts.append(built)
    generated = min(read_times) if read_times else None
    age_s = None if generated is None else (now_dt - generated).total_seconds()
    fresh = generated is not None and freshness_s > 0 and (-MAX_FUTURE_SKEW_S) <= age_s <= float(freshness_s)
    if not fresh:
        for acct in accounts:
            acct["state"] = "unknown"
    return accounts, generated, fresh


def snapshot(
    now: Optional[datetime] = None,
    limits_path: Optional[Path] = None,
    freshness_s: Optional[int] = None,
    capacity_script: Optional[str] = None,
    orca_cmd: Optional[str] = None,
    key_allow_provider: Optional[Callable[[Sequence[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    run_cmd: Optional[RunCmdFn] = None,
    readings_map_path: Optional[Path] = None,
    *,
    parsed_limits: Optional[Dict[str, Any]] = None,
    include_accounts: bool = True,
    gateway_runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Collect a full Readings snapshot conforming to Workro's shared interface."""
    now_dt = _now_utc(now)

    def blocked_snapshot(reason):
        return {
            "taken_at": _iso_utc(now_dt), "accounts": [], "key_allow": [],
            "local": {
                "active_workers": None,
                "orphans_excluded": None,
                "external_procs": None,
                "state": "unknown",
            },
            "reason": reason,
        }

    limits = load_limits(limits_path) if parsed_limits is None else parsed_limits
    if not limits["valid"]:
        return blocked_snapshot(limits["reason"])
    eff_freshness = limits["freshness_s"] if freshness_s is None else int(freshness_s)
    limits_valid = eff_freshness > 0

    readings_map = load_readings_map(readings_map_path)
    if not readings_map["valid"]:
        return blocked_snapshot(readings_map["reason"])

    runner = run_cmd or _default_run_cmd
    if include_accounts:
        resolved_capacity_script, cap_err, source_kind = _resolve_capacity_source(capacity_script)
        if cap_err is not None or (source_kind == "script" and resolved_capacity_script is None):
            return blocked_snapshot(cap_err or "capacity_source_missing")
        if source_kind == "gateway":
            from . import gateway_snapshot
            accounts, generated_at, cap_fresh = _accounts_from_gateway_snapshot(
                gateway_snapshot.fetch_snapshot(now=now_dt, runner=gateway_runner),
                readings_map, now_dt, eff_freshness if limits_valid else 0,
            )
        else:
            accounts, generated_at, cap_fresh = _collect_accounts(
                runner, now_dt=now_dt, freshness_s=eff_freshness if limits_valid else 0,
                capacity_script=resolved_capacity_script, readings_map=readings_map,
            )
        if not limits_valid:
            cap_fresh = False
            for acct in accounts:
                acct["state"] = "unknown"

        if generated_at is not None and generated_at <= now_dt:
            taken_dt = generated_at
        else:
            taken_dt = now_dt

        try:
            key_allow = _build_key_allow(
                accounts,
                is_fresh=cap_fresh,
                key_allow_provider=key_allow_provider if limits_valid else None,
            )
        except ConfigFileError as exc:
            return blocked_snapshot(str(exc))
    else:
        accounts = []
        cap_fresh = False
        taken_dt = now_dt
        key_allow = []

    local = _collect_local(
        runner,
        max_active_workers=limits["max_active_workers"],
        max_external_procs=limits["max_external_procs"],
        orca_cmd=orca_cmd,
        limits_valid=limits_valid,
    )
    result = {
        "taken_at": _iso_utc(taken_dt),
        "capacity_fresh": cap_fresh,
        "accounts": accounts,
        "key_allow": key_allow,
        "local": local,
    }
    return result


def main() -> int:
    result = snapshot()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if "reason" in result else 0


if __name__ == "__main__":
    raise SystemExit(main())
