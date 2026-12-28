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
_STRICT_MODE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*(?:(?: · | )[A-Za-z][A-Za-z0-9_-]*)*$")
_MODEL_SPEC_RE = re.compile(
    r"^(?P<model>[A-Za-z0-9][A-Za-z0-9._-]*)(?:@(?P<ctx>[A-Za-z0-9][A-Za-z0-9._-]*))?"
    r"(?::(?P<effort>[A-Za-z0-9][A-Za-z0-9._-]*))?$"
)
_RATED_MODEL_RE = re.compile(
    r"^(?P<model>[A-Za-z0-9][A-Za-z0-9._-]*)(?:@(?P<ctx>[A-Za-z0-9][A-Za-z0-9._-]*))?$"
)
_MEMBER_SEP_RE = re.compile(r" (?:→|·) ")
_MULTI_SPACE_RE = re.compile(r" {2,}")
_LINE_INDENT = "  "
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
    groups: Tuple[GatewayGroup, ...]; status_by_route: Tuple[Tuple[RouteKey, bool], ...]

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
        and entry.get("placement") == "local"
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

def _parse_member(raw_member: str):
    """Parse one member token; None on malformed, padded, or ambiguous syntax."""
    if not _plain_str(raw_member) or "\t" in raw_member or "  " in raw_member or _has_control_chars(raw_member):
        return None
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

def _parse_group_line(raw_line: str):
    """Parse one `<gw> groups` line: exactly two spaces of indent and four columns."""
    if (type(raw_line) is not str or not raw_line or not raw_line.startswith(_LINE_INDENT)
            or raw_line.startswith("   ") or raw_line != raw_line.rstrip() or "\t" in raw_line
            or "\r" in raw_line or _FORBIDDEN_OUTPUT_CHARS_RE.search(raw_line)):
        return None
    cols = _MULTI_SPACE_RE.split(raw_line[len(_LINE_INDENT):])
    if len(cols) != 4: return None
    display_name, group_id, mode, members_raw = cols
    if (not _is_strict_display_name(display_name) or not _is_strict_group_id(group_id)
            or not _is_strict_mode(mode) or not _plain_str(members_raw)):
        return None
    members = []
    for part in _MEMBER_SEP_RE.split(members_raw):
        member = _parse_member(part)
        if member is None: return None
        members.append(member)
    if not members: return None
    return GatewayGroup(display_name, group_id, mode, tuple(members))

def _route_sort_key(item):
    prefix, provider, model, ctx = item[0]
    return (prefix is not None, prefix or "", provider, model, ctx is not None, ctx or "")

def parse_groups_output(stdout: str):
    """Parse `<gw> groups` stdout. None on empty, malformed, duplicate, or contradictory rows."""
    if type(stdout) is not str or not stdout or _FORBIDDEN_OUTPUT_CHARS_RE.search(stdout): return None
    normalized = stdout.replace("\r\n", "\n")
    if "\r" in normalized: return None
    if normalized.endswith("\n"): normalized = normalized[:-1]
    if not normalized: return None
    groups, seen_group_ids, route_status = [], set(), {}
    for raw_line in normalized.split("\n"):
        group = _parse_group_line(raw_line)
        if group is None or group.group_id in seen_group_ids: return None
        seen_group_ids.add(group.group_id)
        groups.append(group)
        for member in group.members:
            route_key = (member.prefix, member.provider, member.model, member.ctx)
            prev = route_status.get(route_key)
            if prev is not None and prev != member.served: return None
            route_status[route_key] = member.served
    ordered = tuple(sorted(route_status.items(), key=_route_sort_key))
    return GatewayCatalog(tuple(groups), ordered)

def _default_run_cmd(argv, timeout=None, env=None):
    proc = subprocess.run(
        list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, timeout=timeout, env=env,
    )
    return proc.returncode, proc.stdout.decode("utf-8", errors="strict")

def fetch_gateway_catalog(gateway_cmd, *, runner=None, timeout=DEFAULT_GATEWAY_TIMEOUT_S, env=None):
    """Invoke `<gateway_cmd> groups` through the injectable runner and parse strictly."""
    if not _is_strict_command(gateway_cmd) or not _is_valid_timeout(timeout): return None
    try:
        result = (runner if runner is not None else _default_run_cmd)([gateway_cmd, "groups"], timeout, env)
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError, ValueError, TypeError):
        return None
    if (not isinstance(result, tuple) or len(result) != 2 or type(result[0]) is not int
            or result[0] != 0 or type(result[1]) is not str):
        return None
    return parse_groups_output(result[1])

def _optional_token(value: Any) -> bool:
    return value is None or _is_strict_token(value)

def _validate_catalog(catalog: Any):
    """Reject a hand-built catalog that skips the parser's token checks."""
    routes = catalog.status_by_route if type(catalog) is GatewayCatalog else None
    if type(routes) is not tuple or not routes: return None
    out: Dict[RouteKey, bool] = {}
    for entry in routes:
        if type(entry) is not tuple or len(entry) != 2: return None
        route_key, served = entry
        if type(route_key) is not tuple or len(route_key) != 4 or type(served) is not bool: return None
        prefix, provider, model, ctx = route_key
        if (not _optional_token(prefix) or not _is_strict_token(provider) or not _is_strict_token(model)
                or not _optional_token(ctx) or route_key in out):
            return None
        out[route_key] = served
    return out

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

def _verdict(model_val, *, base_ok, lane_rated, provider, prefix, status_map):
    if not base_ok: return None, "unknown"
    if model_val not in lane_rated: return False, "unknown"
    parsed = _parse_rated_model_id(model_val)
    if parsed is None: return None, "unknown"
    lookup = (prefix, provider, parsed[0], parsed[1])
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

def _fill_account(entries, acct, *, global_ok, valid_map, valid_keys, valid_rated, valid_prefix, status_map) -> None:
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
        prefix=valid_prefix, status_map=status_map,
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
    status_map = _validate_catalog(catalog)
    global_ok = all(type(item) is dict for item in accounts) and None not in (
        status_map, valid_map, valid_keys, valid_rated, valid_prefix,
    )
    entries = {}
    for acct in accounts:
        if type(acct) is dict:
            _fill_account(
                entries, acct, global_ok=global_ok, valid_map=valid_map, valid_keys=valid_keys,
                valid_rated=valid_rated, valid_prefix=valid_prefix, status_map=status_map,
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
