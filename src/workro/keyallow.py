"""Fail-closed gateway key-allow provider for Workro readings (Python 3.9 stdlib only).

Parses `<gw> groups` stdout into `key_allow` rows for
`readings.snapshot(key_allow_provider=...)` and `route.route(...)`:

    {"key", "account", "model", "allowed": True|False|None,
     "why": "served"|"not_served"|"not_in_catalog"|"unknown"}

Fail closed (every entry `allowed=None`, runner not invoked) when config,
the lane map, or `lanes` is missing or invalid, or the runner times out,
errors, or returns a contradictory catalog. A member counts only when its
prefix equals `gateway_prefix`. `@ctx` matches only the same suffix.
`:effort` is ignored, but served and not-served for one
`(prefix, provider, model, ctx)` contradicts. `allowed=True` only when that
route is served and the rated model id is in the lane's `rated_models`.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Dict, Mapping, Optional, Tuple

from .policy import (ConfigFileError, load_json_config, read_config_object,
                     read_optional_config_object, resolve_config_dir)
from .route import BANNED_MODEL_EFFORT

DEFAULT_GATEWAY_TIMEOUT_S = 60.0
_VALID_LANE_STATUSES = frozenset({"live", "stopped", "forbidden", "entry_present_unprobed"})
_STRICT_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_STRICT_GROUP_ID_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._:/-]*[A-Za-z0-9])?$")
_STRICT_MODE_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9_-]*(?:(?: · | )[A-Za-z][A-Za-z0-9_-]*| · [1-9][0-9]* rules?)*$"
)
_MODEL_SPEC_RE = re.compile(
    r"^(?P<model>[A-Za-z0-9][A-Za-z0-9._-]*)(?:@(?P<ctx>[A-Za-z0-9][A-Za-z0-9._-]*))?"
    r"(?::(?P<effort>[A-Za-z0-9][A-Za-z0-9._-]*))?$"
)
_RATED_MODEL_RE = re.compile(
    r"^(?P<model>[A-Za-z0-9][A-Za-z0-9._-]*)(?:@(?P<ctx>[A-Za-z0-9][A-Za-z0-9._-]*))?$"
)
_MEMBER_SEP_RE = re.compile(r" (?:→|·) ")
_MULTI_SPACE_RE = re.compile(r" {2,}")
_PATTERN_HIT_RE = re.compile(r"^(?P<pat>\S+) \((?:[1-9][0-9]*|matches nothing)\)$")
_NOTE_SUBLINE_RE = re.compile(r"^  note:\s*\S|^ {3,}note(?::| +\S)", re.IGNORECASE)
_FOOTER_LINE_RE = re.compile(
    r"^(?:  )?(?:removed: \S|found groups are (?:on|off)(?:$| · )|magpie group \S|[1-9][0-9]* groups?(?:$| · ))"
)
_LINE_INDENT = "  "
_PICKED_PREFIX = "● "
_USES_PREFIX = "← "
_FORBIDDEN_OUTPUT_CHARS_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x85\u00a0\u1680\u2000-\u200d\u2028\u2029\u202f\u205f\u3000\ufeff\ufffd]"
)
_FORBIDDEN_COMMAND_RE = re.compile(
    r"^(?:(?:sh|ash|bash|rbash|dash|fish|ksh|mksh|pdksh|yash|zsh|csh|tcsh|pwsh"
    r"|busybox|env|node|osascript)(?:[-.]?\d[A-Za-z0-9._+-]*)?|(?:python|perl|ruby).*)$",
    re.IGNORECASE,
)
_NOT_SERVED_HEAD = "(not served: "
RouteKey = Tuple[Optional[str], str, str, Optional[str]]


@dataclass(frozen=True)
class GatewayMember:
    prefix: Optional[str]; provider: str; model: str; ctx: Optional[str]
    effort: Optional[str]; served: bool; not_served_reason: Optional[str]


@dataclass(frozen=True)
class GatewayGroup:
    display_name: str; group_id: str; mode: str; members: Tuple["GatewayMember", ...]


@dataclass(frozen=True)
class GatewayCatalog:
    groups: Tuple[GatewayGroup, ...]
    status_by_route: Tuple[Tuple[RouteKey, bool], ...]
    degraded_routes: Tuple[RouteKey, ...] = ()
    degraded_groups: Tuple[str, ...] = ()
    degraded_member_count: int = 0

    def status_map(self):
        return dict(self.status_by_route)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or (ch.isspace() and ch != " ")
               or ch in "\u200b\u200c\u200d\ufeff\ufffd" for ch in value)

def _plain_str(value: Any) -> bool:
    return type(value) is str and bool(value) and value == value.strip()

def _fullmatch(value: Any, pattern: re.Pattern):
    return pattern.fullmatch(value) if _plain_str(value) else None

def _keep(value: Any, check):
    return value if check(value) else None

def _is_strict_token(value: Any) -> bool:
    return _fullmatch(value, _STRICT_TOKEN_RE) is not None

def _is_strict_command(value: Any) -> bool:
    if not (_plain_str(value) and not _has_control_chars(value) and os.path.isabs(value)
            and ".." not in Path(value).parts):
        return False
    name = Path(value).name
    return bool(name) and _FORBIDDEN_COMMAND_RE.fullmatch(name) is None

def _is_strict_group_id(value: Any) -> bool:
    return _fullmatch(value, _STRICT_GROUP_ID_RE) is not None and "//" not in value

def _is_strict_mode(value: Any) -> bool:
    return _fullmatch(value, _STRICT_MODE_RE) is not None

def _is_strict_display_name(value: Any) -> bool:
    return _plain_str(value) and "  " not in value and not _has_control_chars(value)

def _parse_rated_model_id(value: Any):
    """Parse `<model>` or `<model>@<ctx>`; reject `:effort`, padding, and banned bases."""
    match = _fullmatch(value, _RATED_MODEL_RE)
    if match is None: return None
    base = match.group("model")
    if base.lower() in BANNED_MODEL_EFFORT or "fast" in base.lower(): return None
    return base, match.group("ctx")

def _is_valid_timeout(timeout: Any) -> bool:
    return (not isinstance(timeout, bool) and isinstance(timeout, (int, float))
            and not math.isnan(timeout) and not math.isinf(timeout) and timeout > 0)

def _safe_invalid_handle(raw: Any) -> str:
    if type(raw) is not str or not raw: return "unknown"
    return "acct-%s" % hashlib.sha256(raw.encode("utf-8", errors="surrogatepass")).hexdigest()[:6]

def _read_json_dict_strict(path: Path, *, report_symlink=False):
    """Read one JSON object, distinguishing missing from invalid."""
    try:
        return "ok", read_config_object(path)
    except ConfigFileError as exc:
        if report_symlink and exc.kind == "symlink rejected": raise
        return ("missing" if exc.kind == "missing" else "invalid"), None

def _config_field(field, check, config_dir, env, *, report_symlink):
    status, doc = _read_json_dict_strict(
        resolve_config_dir(config_dir=config_dir, env=env) / "config.json", report_symlink=report_symlink,
    )
    if status != "ok" or doc is None or field not in doc or not check(doc[field]): return None
    return doc[field]

def load_gateway_cmd(config_dir=None, env=None, *, report_symlink=False):
    """Load strict `gateway_cmd` from `WORKRO_CONFIG_DIR/config.json`."""
    return _config_field("gateway_cmd", _is_strict_command, config_dir, env, report_symlink=report_symlink)

def load_gateway_prefix(config_dir=None, env=None, *, report_symlink=False):
    """Load strict `gateway_prefix` from `WORKRO_CONFIG_DIR/config.json`."""
    return _config_field("gateway_prefix", _is_strict_token, config_dir, env, report_symlink=report_symlink)

def _strict_token_dict(raw: Any):
    if type(raw) is not dict: return None
    out: Dict[str, str] = {}
    for lane, provider in raw.items():
        if not _is_strict_token(lane) or not _is_strict_token(provider): return None
        out[lane] = provider
    return out

def validate_keyallow_map(raw_map: Any):
    """Validate `{lanes: {lane: provider}}`; unknown keys or padding fail closed."""
    if type(raw_map) is not dict or set(raw_map) != {"lanes"}: return None
    return _strict_token_dict(raw_map["lanes"])

def load_keyallow_map(config_dir=None, env=None, map_path=None, *, report_symlink=False):
    """Load `keyallow-map.json`. Missing file yields `{}`; unreadable or padded yields None."""
    path = (Path(map_path) if map_path is not None
            else resolve_config_dir(config_dir=config_dir, env=env) / "keyallow-map.json")
    status, doc = _read_json_dict_strict(path, report_symlink=report_symlink)
    if status == "missing": return {}
    return None if status != "ok" or doc is None else validate_keyallow_map(doc)

def _append_new(groups: Dict[str, list], key: str, value: str) -> None:
    bucket = groups.setdefault(key, [])
    if value not in bucket: bucket.append(value)

def _freeze(groups: Dict[str, list]):
    return {key: tuple(values) for key, values in groups.items()}

def _dedupe(items, item_ok):
    deduped = []
    for item in items:
        if not item_ok(item): return None
        if item not in deduped: deduped.append(item)
    return deduped

def _lane_identity(entry: Any):
    """Return `(status, agent, account_lane)`, or None when the lane row is malformed."""
    if type(entry) is not dict: return None
    status, agent = entry.get("status"), entry.get("agent")
    if type(status) is not str or status not in _VALID_LANE_STATUSES or not _is_strict_token(agent):
        return None
    if "account_lane" not in entry: return status, agent, agent
    acct_lane = entry["account_lane"]
    return (status, agent, acct_lane) if _is_strict_token(acct_lane) else None

def _lane_table(cfg: Any):
    """Return `[(entry, identity), ...]` or None when lanes are missing or malformed."""
    lanes = cfg.get("lanes") if type(cfg) is dict else None
    if type(lanes) is not list or not lanes: return None
    rows = []
    for entry in lanes:
        ident = _lane_identity(entry)
        if ident is None: return None
        rows.append((entry, ident))
    return rows

def _is_trusted_local_oauth_lane(entry: Any) -> bool:
    return (
        type(entry) is dict
        and entry.get("agent") == "codex"
        and entry.get("key") == "oauth"
        and entry.get("placement") in ("local", "codex_cloud", "remote-a")
        and entry.get("orca_agent") in (None, "codex")
    )

def extract_lane_keys(lanes_cfg: Any):
    """Extract `account_lane -> (trusted_key, ...)` strictly from trusted `lanes` config."""
    rows = _lane_table(lanes_cfg)
    if rows is None: return None
    collected: Dict[str, list] = {}
    for entry, (status, _agent, acct_lane) in rows:
        if status == "forbidden" or "key" not in entry: continue
        key_val = entry["key"]
        if not _is_strict_token(key_val): return None
        if key_val == "oauth":
            if _is_trusted_local_oauth_lane(entry): continue
            return None
        if key_val != "none": _append_new(collected, acct_lane, key_val)
    return _freeze(collected)

def _deduped_lane_sequences(raw: Any, item_ok, *, dict_only: bool):
    if not (type(raw) is dict if dict_only else isinstance(raw, Mapping)): return None
    out = {}
    for lane, raw_items in raw.items():
        if not _is_strict_token(lane) or type(raw_items) not in (list, tuple): return None
        deduped = _dedupe(raw_items, item_ok)
        if deduped is None: return None
        out[lane] = tuple(deduped)
    return out

def validate_rated_models(rated_models: Any):
    """Validate `lane -> [model, ...]` strictly; padding or a bad model id fails closed."""
    return _deduped_lane_sequences(
        rated_models, lambda model: _parse_rated_model_id(model) is not None, dict_only=False,
    )

def _model_id_text(model: Any) -> bool:
    return _fullmatch(model, _RATED_MODEL_RE) is not None

def _extract_disabled_models(routing_cfg):
    raw = routing_cfg.get("disabled_models")
    if raw is None: return frozenset()
    if type(raw) is not list: return None
    disabled = set()
    for item in raw:
        model = item if type(item) is str else item.get("model") if type(item) is dict else None
        if not _model_id_text(model): return None
        disabled.add(model.lower())
    return frozenset(disabled)

def rated_models_from_config(routing_cfg: Any, lanes_cfg: Any):
    """Derive `account_lane -> (rated_model, ...)` from trusted routing and lanes config."""
    rows = _lane_table(lanes_cfg) if type(routing_cfg) is dict else None
    ratings = routing_cfg.get("ratings") if rows is not None else None
    if rows is None or type(ratings) is not list: return None
    disabled = _extract_disabled_models(routing_cfg)
    if disabled is None: return None
    by_agent: Dict[str, list] = {}
    for _entry, (status, agent, acct_lane) in rows:
        if status != "forbidden": _append_new(by_agent, agent, acct_lane)
    by_lane: Dict[str, list] = {}
    for rating in ratings:
        if type(rating) is not dict: return None
        agent, model = rating.get("agent"), rating.get("model")
        if not _is_strict_token(agent) or not _model_id_text(model): return None
        parsed = _parse_rated_model_id(model)
        if parsed is None or model.lower() in disabled or parsed[0].lower() in disabled: continue
        for acct_lane in by_agent.get(agent, ()): _append_new(by_lane, acct_lane, model)
    return _freeze(by_lane)

def _balanced_parens(value: str) -> bool:
    depth = 0
    for ch in value:
        if ch == "(": depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0: return False
    return depth == 0

def _parse_not_served_suffix(suffix: str):
    """Parse exact `(not served)` or `(not served: <balanced non-padded reason>)`."""
    if suffix == "(not served)": return True, None
    if not (suffix.startswith(_NOT_SERVED_HEAD) and suffix.endswith(")")): return False, None
    reason = suffix[len(_NOT_SERVED_HEAD):-1]
    ok = (reason and reason == reason.strip() and "  " not in reason
          and not _has_control_chars(reason) and _balanced_parens(reason))
    return (True, reason) if ok else (False, None)

def _member_spec(spec_part: str):
    segments = spec_part.split("/")
    if len(segments) == 3 and _is_strict_token(segments[0]) and _is_strict_token(segments[1]):
        return segments[0], segments[1], segments[2]
    if len(segments) == 2 and _is_strict_token(segments[0]):
        return None, segments[0], segments[1]
    return None

def _is_valid_uses_col(value: Any) -> bool:
    if not (_plain_str(value) and value.startswith(_USES_PREFIX)
            and not _has_control_chars(value) and "  " not in value):
        return False
    agents_str = value[len(_USES_PREFIX):]
    if not _plain_str(agents_str): return False
    return all(_plain_str(part) for part in agents_str.split(", "))

def _is_note_subline(raw_line: str) -> bool:
    if (not raw_line or raw_line != raw_line.rstrip() or "\t" in raw_line
            or "\r" in raw_line or _FORBIDDEN_OUTPUT_CHARS_RE.search(raw_line)):
        return False
    if not raw_line.strip() or _is_table_shaped_group_line(raw_line): return False
    return raw_line.startswith("    ") or _NOTE_SUBLINE_RE.match(raw_line) is not None

def _is_footer_line(raw_line: str) -> bool:
    if (not raw_line or raw_line != raw_line.rstrip() or "\t" in raw_line
            or "\r" in raw_line or _FORBIDDEN_OUTPUT_CHARS_RE.search(raw_line)):
        return False
    return _FOOTER_LINE_RE.match(raw_line) is not None

def _split_members(members_raw: str):
    """Split members on top-level ' · ' or ' → ' without splitting inside balanced parens."""
    parts, depth, start, idx, length = [], 0, 0, 0, len(members_raw)
    while idx < length:
        ch = members_raw[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0: return None
        elif depth == 0 and idx + 3 <= length and members_raw[idx:idx + 3] in (" · ", " → "):
            parts.append(members_raw[start:idx])
            idx += 3
            start = idx
            continue
        idx += 1
    if depth != 0: return None
    parts.append(members_raw[start:])
    return parts

def _is_pattern_hit(raw_member: str) -> bool:
    if (not _plain_str(raw_member) or "\t" in raw_member or "  " in raw_member
            or _has_control_chars(raw_member)):
        return False
    match = _PATTERN_HIT_RE.fullmatch(raw_member)
    return match is not None and _balanced_parens(match.group("pat"))

def _extract_member_route_key_best_effort(raw_member: str) -> Optional[RouteKey]:
    if type(raw_member) is not str: return None
    text = raw_member.strip()
    if text.startswith(_PICKED_PREFIX): text = text[len(_PICKED_PREFIX):].strip()
    if not text: return None
    head = text.split(" ", 1)[0].split("(", 1)[0]
    parsed = _member_spec(head)
    if parsed is None: return None
    model_spec = parsed[2].split(":", 1)[0]
    match = _MODEL_SPEC_RE.fullmatch(model_spec)
    if match is None: return None
    return parsed[0], parsed[1], match.group("model"), match.group("ctx")

def _extract_route_keys_best_effort_counts(members_raw: str):
    out = []
    if type(members_raw) is not str or not members_raw: return out, 0
    chunks = _split_members(members_raw)
    if chunks is None:
        chunks = _MEMBER_SEP_RE.split(members_raw)
    unidentified = 0
    for chunk in chunks:
        stripped = chunk.strip()
        if not stripped:
            unidentified += 1
            continue
        if _is_pattern_hit(stripped):
            continue
        rk = _extract_member_route_key_best_effort(stripped)
        if rk is None:
            unidentified += 1
            continue
        if rk not in out: out.append(rk)
    return out, unidentified

def _extract_route_keys_best_effort_checked(members_raw: str):
    out, unidentified = _extract_route_keys_best_effort_counts(members_raw)
    return out, unidentified == 0

def _extract_route_keys_best_effort(members_raw: str):
    return _extract_route_keys_best_effort_counts(members_raw)[0]

def _parse_member(raw_member: str):
    """Parse one member token; None on malformed, padded, or ambiguous syntax."""
    if not _plain_str(raw_member) or "\t" in raw_member or "  " in raw_member or _has_control_chars(raw_member):
        return None
    if raw_member.startswith(_PICKED_PREFIX):
        raw_member = raw_member[len(_PICKED_PREFIX):]
        if not _plain_str(raw_member): return None
    spec_part, reason, served = raw_member, None, True
    if " " in raw_member:
        spec_part, suffix_part = raw_member.split(" ", 1)
        ok_suffix, reason = _parse_not_served_suffix(suffix_part)
        if not ok_suffix: return None
        served = False
    if not spec_part or "(" in spec_part or ")" in spec_part: return None
    parsed = _member_spec(spec_part)
    match = _MODEL_SPEC_RE.fullmatch(parsed[2]) if parsed is not None else None
    if match is None: return None
    return GatewayMember(
        prefix=parsed[0], provider=parsed[1], model=match.group("model"), ctx=match.group("ctx"),
        effort=match.group("effort"), served=served, not_served_reason=reason,
    )

def _parse_group_line_detailed(raw_line: str):
    """Parse one `<gw> groups` line.

    Returns None on structural corruption (wrong indent, column count, or bad
    display_name/group_id), or `(group_id, group_or_None, degraded_routes,
    degraded_member_count, group_degraded)`. An unidentifiable degraded member
    fails closed for that single group without voiding healthy sibling groups.
    """
    if (type(raw_line) is not str or not raw_line or not raw_line.startswith(_LINE_INDENT)
            or raw_line.startswith("   ") or raw_line != raw_line.rstrip() or "\t" in raw_line
            or "\r" in raw_line or _FORBIDDEN_OUTPUT_CHARS_RE.search(raw_line)):
        return None
    cols = _MULTI_SPACE_RE.split(raw_line[len(_LINE_INDENT):])
    if len(cols) == 5:
        if not _is_valid_uses_col(cols[4]): return None
        display_name, group_id, mode, members_raw = cols[:4]
    elif len(cols) == 4:
        display_name, group_id, mode, members_raw = cols
        if _is_valid_uses_col(members_raw): members_raw = ""
    else:
        return None
    if not _is_strict_display_name(display_name) or not _is_strict_group_id(group_id):
        return None
    if not _is_strict_mode(mode):
        rks, unidentified = _extract_route_keys_best_effort_counts(members_raw)
        return group_id, None, rks, unidentified, True
    if members_raw == "":
        return group_id, GatewayGroup(display_name, group_id, mode, ()), [], 0, False
    if not _plain_str(members_raw):
        rks, unidentified = _extract_route_keys_best_effort_counts(members_raw)
        return group_id, None, rks, unidentified, True
    parts = _split_members(members_raw)
    if parts is None:
        rks, unidentified = _extract_route_keys_best_effort_counts(members_raw)
        return group_id, None, rks, unidentified, True
    members, degraded_routes, degraded_count, saw_pattern, has_unidentifiable = [], [], 0, False, False
    for part in parts:
        if _is_pattern_hit(part):
            saw_pattern = True
            continue
        member = _parse_member(part)
        if member is None:
            degraded_count += 1
            rk = _extract_member_route_key_best_effort(part)
            if rk is None:
                has_unidentifiable = True
            elif rk not in degraded_routes:
                degraded_routes.append(rk)
            continue
        members.append(member)
    if has_unidentifiable:
        for member in members:
            rk = (member.prefix, member.provider, member.model, member.ctx)
            if rk not in degraded_routes:
                degraded_routes.append(rk)
        return group_id, None, degraded_routes, degraded_count, True
    if not members and not saw_pattern:
        return group_id, None, degraded_routes, degraded_count, True
    return group_id, GatewayGroup(display_name, group_id, mode, tuple(members)), degraded_routes, degraded_count, False

def _parse_group_line(raw_line: str):
    """Parse one clean `<gw> groups` line without degradation; None otherwise."""
    res = _parse_group_line_detailed(raw_line)
    if res is None: return None
    _group_id, group, degraded_routes, degraded_count, group_degraded = res
    if group is None or degraded_routes or degraded_count or group_degraded: return None
    return group

def _is_table_shaped_group_line(raw_line: str) -> bool:
    """Detect multi-column group rows regardless of indentation or column corruption."""
    if (type(raw_line) is not str or not raw_line or raw_line != raw_line.rstrip()
            or "\t" in raw_line or "\r" in raw_line or _FORBIDDEN_OUTPUT_CHARS_RE.search(raw_line)):
        return False
    stripped = raw_line.lstrip(" ")
    if not stripped: return False
    if _parse_group_line_detailed(_LINE_INDENT + stripped) is not None: return True
    cols = _MULTI_SPACE_RE.split(stripped)
    if len(cols) < 3: return False
    display_name, group_id = cols[0], cols[1]
    if not _is_strict_display_name(display_name): return False
    if not (_is_strict_group_id(group_id) or (" " not in group_id and "/" in group_id)): return False
    if len(cols) == 3:
        third = cols[2]
        if _extract_route_keys_best_effort(third) or _is_valid_uses_col(third): return True
        return "/" in group_id and _is_strict_mode(third)
    mode, members_raw = cols[2], cols[3]
    if "/" in group_id: return True
    if _is_strict_mode(mode) or _is_valid_uses_col(members_raw): return True
    if _extract_route_keys_best_effort(members_raw): return True
    return any(_is_valid_uses_col(col) for col in cols[4:])

def _route_key_sort_key(route_key):
    prefix, provider, model, ctx = route_key
    return (prefix is not None, prefix or "", provider, model, ctx is not None, ctx or "")

def _route_sort_key(item):
    return _route_key_sort_key(item[0])

def parse_groups_output(stdout: str):
    """Parse `<gw> groups` stdout. None on empty, structural corruption, duplicate group, or contradiction."""
    if type(stdout) is not str or not stdout or _FORBIDDEN_OUTPUT_CHARS_RE.search(stdout): return None
    normalized = stdout.replace("\r\n", "\n")
    if "\r" in normalized: return None
    if normalized.endswith("\n"): normalized = normalized[:-1]
    if not normalized: return None
    groups, seen_group_ids, route_status = [], set(), {}
    degraded_routes, degraded_groups, degraded_member_count = set(), [], 0
    seen_any_group, in_footer = False, False
    for raw_line in normalized.split("\n"):
        if raw_line == "":
            if not seen_any_group: return None
            in_footer = True
            continue
        parsed = _parse_group_line_detailed(raw_line)
        if in_footer:
            if parsed is not None or _is_table_shaped_group_line(raw_line): return None
            if _is_footer_line(raw_line) or _is_note_subline(raw_line): continue
            return None
        if parsed is None:
            if _is_table_shaped_group_line(raw_line): return None
            if seen_any_group and _is_note_subline(raw_line): continue
            if seen_any_group and _is_footer_line(raw_line):
                in_footer = True
                continue
            return None
        group_id, group, line_degraded_routes, line_degraded_count, group_degraded = parsed
        if group_id in seen_group_ids: return None
        seen_group_ids.add(group_id)
        seen_any_group = True
        degraded_routes.update(line_degraded_routes)
        degraded_member_count += line_degraded_count
        if group_degraded: degraded_groups.append(group_id)
        if group is not None:
            groups.append(group)
            for member in group.members:
                route_key = (member.prefix, member.provider, member.model, member.ctx)
                prev = route_status.get(route_key)
                if prev is not None and prev != member.served: return None
                route_status[route_key] = member.served
    for rk in degraded_routes:
        route_status.pop(rk, None)
    if not route_status: return None
    ordered = tuple(sorted(route_status.items(), key=_route_sort_key))
    ordered_degraded = tuple(sorted(degraded_routes, key=_route_key_sort_key))
    return GatewayCatalog(
        tuple(groups),
        ordered,
        degraded_routes=ordered_degraded,
        degraded_groups=tuple(degraded_groups),
        degraded_member_count=degraded_member_count,
    )

def _default_run_cmd(argv, timeout=None, env=None):
    proc = subprocess.run(
        list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, timeout=timeout, env=env,
    )
    return proc.returncode, proc.stdout.decode("utf-8", errors="strict")

def fetch_gateway_catalog_result(gateway_cmd, *, runner=None, timeout=DEFAULT_GATEWAY_TIMEOUT_S, env=None):
    """Invoke `<gateway_cmd> groups` and return `(catalog, error_kind)`.

    `error_kind` is None on success, `"command_failed"` on runner/config/exit failure,
    or `"parse_failed"` when the command exited 0 but stdout failed to parse.
    """
    if not _is_strict_command(gateway_cmd) or not _is_valid_timeout(timeout):
        return None, "command_failed"
    try:
        result = (runner if runner is not None else _default_run_cmd)([gateway_cmd, "groups"], timeout, env)
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError, ValueError, TypeError):
        return None, "command_failed"
    if (not isinstance(result, tuple) or len(result) != 2 or type(result[0]) is not int
            or result[0] != 0 or type(result[1]) is not str):
        return None, "command_failed"
    catalog = parse_groups_output(result[1])
    if catalog is None:
        return None, "parse_failed"
    return catalog, None

def fetch_gateway_catalog(gateway_cmd, *, runner=None, timeout=DEFAULT_GATEWAY_TIMEOUT_S, env=None):
    """Invoke `<gateway_cmd> groups` through the injectable runner and parse strictly."""
    return fetch_gateway_catalog_result(gateway_cmd, runner=runner, timeout=timeout, env=env)[0]

def _optional_token(value: Any) -> bool:
    return value is None or _is_strict_token(value)

def _is_valid_route_key(route_key: Any) -> bool:
    if type(route_key) is not tuple or len(route_key) != 4: return False
    prefix, provider, model, ctx = route_key
    return (_optional_token(prefix) and _is_strict_token(provider)
            and _is_strict_token(model) and _optional_token(ctx))

def _validate_catalog(catalog: Any):
    """Reject a hand-built catalog that skips the parser's token checks."""
    routes = catalog.status_by_route if type(catalog) is GatewayCatalog else None
    if type(routes) is not tuple or not routes: return None
    raw_degraded = catalog.degraded_routes
    if type(raw_degraded) is not tuple: return None
    out: Dict[RouteKey, bool] = {}
    for entry in routes:
        if type(entry) is not tuple or len(entry) != 2: return None
        route_key, served = entry
        if not _is_valid_route_key(route_key) or type(served) is not bool or route_key in out:
            return None
        out[route_key] = served
    degraded = set()
    for route_key in raw_degraded:
        if not _is_valid_route_key(route_key) or route_key in degraded or route_key in out:
            return None
        degraded.add(route_key)
    return out, frozenset(degraded)

def _models_for_account(acct, raw_lane, lane_valid, lane_rated):
    """Return `(target models, unknown label)`. A label means stamp unknown and skip."""
    if "model" not in acct or acct["model"] is None:
        return (lane_rated, None) if lane_rated else (None, ("%s/*" % raw_lane) if lane_valid else "*")
    raw_model = acct["model"]
    if not _plain_str(raw_model) or _has_control_chars(raw_model): return None, "*"
    wildcard = raw_model == "*" or (lane_valid and raw_model == ("%s/*" % raw_lane))
    if wildcard: return (lane_rated, None) if lane_rated else (None, raw_model)
    if _RATED_MODEL_RE.fullmatch(raw_model) is None: return None, "*"
    return (raw_model,), None

def _verdict(model_val, *, base_ok, lane_rated, provider, prefix, status_map, degraded_routes=frozenset()):
    if not base_ok: return None, "unknown"
    if model_val not in lane_rated: return False, "unknown"
    parsed = _parse_rated_model_id(model_val)
    if parsed is None: return None, "unknown"
    lookup = (prefix, provider, parsed[0], parsed[1])
    if lookup in degraded_routes: return None, "unknown"
    if lookup not in status_map: return False, "not_in_catalog"
    return (True, "served") if status_map[lookup] is True else (False, "not_served")

def _remember(entries, key_val, acct_val, model_val, allowed_val, why_val) -> None:
    triple = (key_val, acct_val, model_val)
    prev = entries.get(triple)
    if prev is None:
        entries[triple] = (allowed_val, why_val)
        return
    prev_allowed, prev_why = prev
    if prev_allowed != allowed_val: entries[triple] = (None, "unknown")
    elif prev_why != why_val: entries[triple] = (allowed_val, "unknown")

def _stamp(entries, keys, acct_out, models, decide) -> None:
    for key_val in keys:
        for model_val in models:
            _remember(entries, key_val, acct_out, model_val, *decide(model_val))

def _fill_account(
    entries, acct, *, global_ok, valid_map, valid_keys, valid_rated, valid_prefix,
    status_map, degraded_routes=frozenset(),
) -> None:
    raw_lane, raw_account = acct.get("lane"), acct.get("account")
    lane_valid, acct_token = _is_strict_token(raw_lane), _is_strict_token(raw_account)
    acct_out = raw_account if acct_token else _safe_invalid_handle(raw_account)
    trusted = valid_keys.get(raw_lane) if lane_valid and valid_keys is not None else None
    keys = trusted if trusted else ("unknown",)
    lane_rated = valid_rated[raw_lane] if lane_valid and valid_rated is not None and raw_lane in valid_rated else ()
    target_models, unknown_model = _models_for_account(acct, raw_lane, lane_valid, lane_rated)
    if unknown_model is not None:
        _stamp(entries, keys, acct_out, (unknown_model,), lambda _model: (None, "unknown"))
        return
    base_ok = global_ok and lane_valid and acct_token and raw_account != "unknown" and bool(trusted) and raw_lane in valid_map
    provider = valid_map[raw_lane] if base_ok else None
    _stamp(entries, keys, acct_out, target_models, lambda model_val: _verdict(
        model_val, base_ok=base_ok, lane_rated=lane_rated, provider=provider,
        prefix=valid_prefix, status_map=status_map, degraded_routes=degraded_routes,
    ))

def _allow_row(key, account, model, allowed, why):
    return {"key": key, "account": account, "model": model, "allowed": allowed, "why": why}

def evaluate_key_allow(accounts, catalog, lane_to_provider, lane_keys, rated_models, gateway_prefix=None):
    """Pure fail-closed evaluation of `key_allow` entries for account readings."""
    if type(accounts) not in (list, tuple): return []
    valid_map = _strict_token_dict(lane_to_provider)
    valid_keys = _deduped_lane_sequences(
        lane_keys, lambda key: _is_strict_token(key) and key != "none", dict_only=True,
    )
    valid_rated, valid_prefix = validate_rated_models(rated_models), _keep(gateway_prefix, _is_strict_token)
    validated_catalog = _validate_catalog(catalog)
    status_map = validated_catalog[0] if validated_catalog is not None else None
    degraded_routes = validated_catalog[1] if validated_catalog is not None else frozenset()
    global_ok = all(type(item) is dict for item in accounts) and None not in (
        status_map, valid_map, valid_keys, valid_rated, valid_prefix,
    )
    entries = {}
    for acct in accounts:
        if type(acct) is dict:
            _fill_account(
                entries, acct, global_ok=global_ok, valid_map=valid_map, valid_keys=valid_keys,
                valid_rated=valid_rated, valid_prefix=valid_prefix, status_map=status_map,
                degraded_routes=degraded_routes,
            )
    return [_allow_row(*triple, *verdict) for triple, verdict in entries.items()]

def _load_gateway_config(config_dir, env, map_path, settings):
    root = resolve_config_dir(config_dir, env)
    if settings is None: settings = read_optional_config_object(root / "config.json")
    path = Path(map_path).expanduser() if map_path is not None else root / "keyallow-map.json"
    try:
        mapping = validate_keyallow_map(read_config_object(path))
    except ConfigFileError as exc:
        if exc.kind != "missing": raise
        mapping = {}
    if mapping is None: raise ConfigFileError("invalid mapping", path)
    return settings, mapping

def _required_config(name, config_dir, example_dir, env):
    return load_json_config(
        name, config_dir=config_dir, example_dir=example_dir, env=env,
        fallback_to_example=example_dir is not None, required=True,
    )

def _resolve_effective_rated(rated_models, routing_cfg, effective_lanes, config_dir, example_dir, env):
    if rated_models is not None and routing_cfg is not None:
        return None  # both supplied is fail-closed and must not invoke the gateway
    if rated_models is not None: return validate_rated_models(rated_models)
    routing = (routing_cfg if routing_cfg is not None
               else _required_config("routing.json", config_dir, example_dir, env))
    return rated_models_from_config(routing, effective_lanes)

def collect_key_allow(
    accounts, *, lanes_cfg=None, rated_models=None, routing_cfg=None, config_dir=None, env=None,
    map_path=None, gateway_cmd=None, gateway_prefix=None, runner=None,
    timeout=DEFAULT_GATEWAY_TIMEOUT_S, example_dir=None, _gateway_config=None,
):
    """Evaluate `key_allow`; raise ConfigFileError when required config is missing or unreadable."""
    effective_lanes = (lanes_cfg if lanes_cfg is not None
                       else _required_config("lanes.json", config_dir, example_dir, env))
    lane_keys = extract_lane_keys(effective_lanes)
    effective_rated = _resolve_effective_rated(
        rated_models, routing_cfg, effective_lanes, config_dir, example_dir, env,
    )
    if lanes_cfg is None or (routing_cfg is None and rated_models is None):
        _required_config("limits.json", config_dir, example_dir, env)
    if _gateway_config is None:
        _gateway_config = _load_gateway_config(config_dir, env, map_path, settings=None)
    settings, lane_to_provider = _gateway_config
    if type(accounts) not in (list, tuple) or not accounts: return []
    cmd = _keep(settings.get("gateway_cmd") if gateway_cmd is None else gateway_cmd, _is_strict_command)
    prefix = _keep(settings.get("gateway_prefix") if gateway_prefix is None else gateway_prefix, _is_strict_token)
    catalog = None
    if cmd is not None and prefix is not None and lane_to_provider and lane_keys is not None and effective_rated is not None:
        catalog = fetch_gateway_catalog(
            cmd, runner=runner, timeout=timeout, env=dict(env) if env is not None else None,
        )
    return evaluate_key_allow(
        accounts, catalog, lane_to_provider, lane_keys, effective_rated, prefix,
    )

def make_key_allow_provider(
    *, lanes_cfg=None, rated_models=None, routing_cfg=None, config_dir=None, env=None, map_path=None,
    gateway_cmd=None, gateway_prefix=None, runner=None, timeout=DEFAULT_GATEWAY_TIMEOUT_S,
    example_dir=None, settings=None,
):
    """Build `callable(accounts) -> list` for `readings.snapshot(key_allow_provider=...)`."""
    gateway_config = _load_gateway_config(config_dir, env, map_path, settings)

    def _provider(accounts):
        return collect_key_allow(
            accounts, lanes_cfg=lanes_cfg, rated_models=rated_models, routing_cfg=routing_cfg,
            config_dir=config_dir, env=env, map_path=map_path, gateway_cmd=gateway_cmd,
            gateway_prefix=gateway_prefix, runner=runner, timeout=timeout, example_dir=example_dir,
            _gateway_config=gateway_config,
        )
    return _provider
