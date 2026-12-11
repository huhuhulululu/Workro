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
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from .policy import (ConfigFileError, load_json_config, read_config_object,
                     read_optional_config_object, resolve_config_dir)
from .readings import RunCmdFn
from .route import BANNED_MODEL_EFFORT

DEFAULT_GATEWAY_TIMEOUT_S = 10.0

_VALID_LANE_STATUSES = frozenset({"live", "stopped", "forbidden", "entry_present_unprobed"})
_STRICT_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_STRICT_GROUP_ID_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._:/-]*[A-Za-z0-9])?$")
_STRICT_MODE_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9_-]*(?:(?: · | )[A-Za-z][A-Za-z0-9_-]*)*$"
)
_MODEL_SPEC_RE = re.compile(
    r"^(?P<model>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"(?:@(?P<ctx>[A-Za-z0-9][A-Za-z0-9._-]*))?"
    r"(?::(?P<effort>[A-Za-z0-9][A-Za-z0-9._-]*))?$"
)
_RATED_MODEL_RE = re.compile(
    r"^(?P<model>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"(?:@(?P<ctx>[A-Za-z0-9][A-Za-z0-9._-]*))?$"
)
_MEMBER_SEP_RE = re.compile(r" (?:→|·) ")
_MULTI_SPACE_RE = re.compile(r" {2,}")
_LINE_INDENT = "  "
_FORBIDDEN_OUTPUT_CHARS_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x85\u00a0\u1680\u2000-\u200d\u2028\u2029\u202f\u205f\u3000\ufeff\ufffd]"
)
_FORBIDDEN_COMMAND_RE = re.compile(
    r"^(?:(?:sh|ash|bash|rbash|dash|fish|ksh|mksh|pdksh|yash|zsh|csh|tcsh|pwsh"
    r"|busybox|env|node|osascript)(?:[-.]?\d[A-Za-z0-9._+-]*)?"
    r"|(?:python|perl|ruby).*)$",
    re.IGNORECASE,
)
_NOT_SERVED_HEAD = "(not served: "

RouteKey = Tuple[Optional[str], str, str, Optional[str]]


@dataclass(frozen=True)
class GatewayMember:
    prefix: Optional[str]
    provider: str
    model: str
    ctx: Optional[str]
    effort: Optional[str]
    served: bool
    not_served_reason: Optional[str]


@dataclass(frozen=True)
class GatewayGroup:
    display_name: str
    group_id: str
    mode: str
    members: Tuple[GatewayMember, ...]


@dataclass(frozen=True)
class GatewayCatalog:
    groups: Tuple[GatewayGroup, ...]
    status_by_route: Tuple[Tuple[RouteKey, bool], ...]

    def status_map(self) -> Dict[RouteKey, bool]:
        return dict(self.status_by_route)


def _has_control_chars(value: str) -> bool:
    return any(
        ord(ch) < 32 or ord(ch) == 127 or (ch.isspace() and ch != " ")
        or ch in ("\u200b", "\u200c", "\u200d", "\ufeff", "\ufffd")
        for ch in value
    )


def _plain_str(value: Any) -> bool:
    return type(value) is str and bool(value) and value == value.strip()


def _is_strict_token(value: Any) -> bool:
    return _plain_str(value) and _STRICT_TOKEN_RE.fullmatch(value) is not None


def _is_strict_command(value: Any) -> bool:
    if not (_plain_str(value) and not _has_control_chars(value) and os.path.isabs(value)
            and ".." not in Path(value).parts):
        return False
    name = Path(value).name
    return bool(name) and _FORBIDDEN_COMMAND_RE.fullmatch(name) is None


def _is_strict_group_id(value: Any) -> bool:
    return (_plain_str(value) and "//" not in value
            and _STRICT_GROUP_ID_RE.fullmatch(value) is not None)


def _is_strict_mode(value: Any) -> bool:
    return _plain_str(value) and _STRICT_MODE_RE.fullmatch(value) is not None


def _is_strict_display_name(value: Any) -> bool:
    return _plain_str(value) and "  " not in value and not _has_control_chars(value)


def _parse_rated_model_id(value: Any) -> Optional[Tuple[str, Optional[str]]]:
    """Parse `<model>` or `<model>@<ctx>`; reject `:effort`, padding, and banned bases."""
    match = _RATED_MODEL_RE.fullmatch(value) if _plain_str(value) else None
    if match is None:
        return None
    base = match.group("model")
    if base.lower() in BANNED_MODEL_EFFORT or "fast" in base.lower():
        return None
    return base, match.group("ctx")


def _is_valid_timeout(timeout: Any) -> bool:
    return (not isinstance(timeout, bool) and isinstance(timeout, (int, float))
            and not math.isnan(timeout) and not math.isinf(timeout) and timeout > 0)


def _safe_invalid_handle(raw: Any) -> str:
    if type(raw) is not str or not raw:
        return "unknown"
    digest = hashlib.sha256(raw.encode("utf-8", errors="surrogatepass")).hexdigest()[:6]
    return "acct-%s" % digest


def _read_json_dict_strict(path: Path, *, report_symlink=False) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Read one JSON object, distinguishing missing from invalid."""
    try:
        return "ok", read_config_object(path)
    except ConfigFileError as exc:
        if report_symlink and exc.kind == "symlink rejected":
            raise
        return ("missing" if exc.kind == "missing" else "invalid"), None


def _config_field(field: str, check: Callable[[Any], bool], config_dir, env, *, report_symlink: bool):
    path = resolve_config_dir(config_dir=config_dir, env=env) / "config.json"
    status, doc = _read_json_dict_strict(path, report_symlink=report_symlink)
    if status != "ok" or doc is None or field not in doc or not check(doc[field]):
        return None
    return doc[field]


def load_gateway_cmd(config_dir: Optional[Union[str, Path]] = None,
                     env: Optional[Mapping[str, str]] = None, *,
                     report_symlink: bool = False) -> Optional[str]:
    """Load strict `gateway_cmd` from `WORKRO_CONFIG_DIR/config.json`."""
    return _config_field("gateway_cmd", _is_strict_command, config_dir, env, report_symlink=report_symlink)


def load_gateway_prefix(config_dir: Optional[Union[str, Path]] = None,
                        env: Optional[Mapping[str, str]] = None, *,
                        report_symlink: bool = False) -> Optional[str]:
    """Load strict `gateway_prefix` from `WORKRO_CONFIG_DIR/config.json`."""
    return _config_field("gateway_prefix", _is_strict_token, config_dir, env, report_symlink=report_symlink)


def _strict_token_dict(raw: Any) -> Optional[Dict[str, str]]:
    if type(raw) is not dict:
        return None
    out: Dict[str, str] = {}
    for lane, provider in raw.items():
        if not _is_strict_token(lane) or not _is_strict_token(provider):
            return None
        out[lane] = provider
    return out


def validate_keyallow_map(raw_map: Any) -> Optional[Dict[str, str]]:
    """Validate `{lanes: {lane: provider}}`; unknown keys or padding fail closed."""
    if type(raw_map) is not dict or set(raw_map) != {"lanes"}:
        return None
    return _strict_token_dict(raw_map["lanes"])


def load_keyallow_map(config_dir: Optional[Union[str, Path]] = None,
                      env: Optional[Mapping[str, str]] = None,
                      map_path: Optional[Union[str, Path]] = None, *,
                      report_symlink: bool = False) -> Optional[Dict[str, str]]:
    """Load `keyallow-map.json`. Missing file yields `{}`; unreadable or padded yields None."""
    path = (Path(map_path) if map_path is not None
            else resolve_config_dir(config_dir=config_dir, env=env) / "keyallow-map.json")
    status, doc = _read_json_dict_strict(path, report_symlink=report_symlink)
    if status == "missing":
        return {}
    if status != "ok" or doc is None:
        return None
    return validate_keyallow_map(doc)


def _append_new(groups: Dict[str, List[str]], key: str, value: str) -> None:
    bucket = groups.setdefault(key, [])
    if value not in bucket:
        bucket.append(value)


def _lane_identity(entry: Any) -> Optional[Tuple[str, str, str]]:
    """Return `(status, agent, account_lane)`, or None when the lane row is malformed."""
    if type(entry) is not dict:
        return None
    status = entry.get("status")
    agent = entry.get("agent")
    if type(status) is not str or status not in _VALID_LANE_STATUSES or not _is_strict_token(agent):
        return None
    if "account_lane" not in entry:
        return status, agent, agent
    acct_lane = entry["account_lane"]
    if not _is_strict_token(acct_lane):
        return None
    return status, agent, acct_lane


def _lane_rows(cfg: Any) -> Optional[list]:
    if type(cfg) is not dict:
        return None
    lanes = cfg.get("lanes")
    if type(lanes) is not list or not lanes:
        return None
    return lanes


def extract_lane_keys(lanes_cfg: Any) -> Optional[Dict[str, Tuple[str, ...]]]:
    """Extract `account_lane -> (trusted_key, ...)` strictly from trusted `lanes` config."""
    lanes = _lane_rows(lanes_cfg)
    if lanes is None:
        return None
    collected: Dict[str, List[str]] = {}
    for entry in lanes:
        ident = _lane_identity(entry)
        if ident is None:
            return None
        status, _agent, acct_lane = ident
        if status == "forbidden" or "key" not in entry:
            continue
        key_val = entry["key"]
        if not _is_strict_token(key_val):
            return None
        if key_val != "none":
            _append_new(collected, acct_lane, key_val)
    return {lane: tuple(keys) for lane, keys in collected.items()}


def _deduped_lane_sequences(raw: Any, item_ok: Callable[[Any], bool], *,
                            dict_only: bool) -> Optional[Dict[str, Tuple[str, ...]]]:
    if dict_only:
        ok_map = type(raw) is dict
    else:
        ok_map = isinstance(raw, Mapping)
    if not ok_map:
        return None
    out: Dict[str, Tuple[str, ...]] = {}
    for lane, raw_items in raw.items():
        if not _is_strict_token(lane) or type(raw_items) not in (list, tuple):
            return None
        deduped: List[str] = []
        for item in raw_items:
            if not item_ok(item):
                return None
            if item not in deduped:
                deduped.append(item)
        out[lane] = tuple(deduped)
    return out


def _validate_lane_keys_map(lane_keys: Any) -> Optional[Dict[str, Tuple[str, ...]]]:
    return _deduped_lane_sequences(
        lane_keys, lambda key: _is_strict_token(key) and key != "none", dict_only=True,
    )


def validate_rated_models(rated_models: Any) -> Optional[Dict[str, Tuple[str, ...]]]:
    """Validate `lane -> [model, ...]` strictly; padding or a bad model id fails closed."""
    return _deduped_lane_sequences(
        rated_models, lambda model: _parse_rated_model_id(model) is not None, dict_only=False,
    )


def _model_id_text(model: Any) -> bool:
    return _plain_str(model) and _RATED_MODEL_RE.fullmatch(model) is not None


def _extract_disabled_models(routing_cfg: Dict[str, Any]) -> Optional[frozenset]:
    raw = routing_cfg.get("disabled_models")
    if raw is None:
        return frozenset()
    if type(raw) is not list:
        return None
    disabled = set()
    for item in raw:
        if type(item) is str:
            model = item
        elif type(item) is dict:
            model = item.get("model")
        else:
            return None
        if not _model_id_text(model):
            return None
        disabled.add(model.lower())
    return frozenset(disabled)


def rated_models_from_config(routing_cfg: Any, lanes_cfg: Any) -> Optional[Dict[str, Tuple[str, ...]]]:
    """Derive `account_lane -> (rated_model, ...)` from trusted routing and lanes config."""
    if type(routing_cfg) is not dict or _lane_rows(lanes_cfg) is None:
        return None
    ratings = routing_cfg.get("ratings")
    if type(ratings) is not list:
        return None
    disabled = _extract_disabled_models(routing_cfg)
    if disabled is None:
        return None
    by_agent: Dict[str, List[str]] = {}
    for entry in lanes_cfg["lanes"]:
        ident = _lane_identity(entry)
        if ident is None:
            return None
        status, agent, acct_lane = ident
        if status != "forbidden":
            _append_new(by_agent, agent, acct_lane)
    by_lane: Dict[str, List[str]] = {}
    for rating in ratings:
        if type(rating) is not dict:
            return None
        agent = rating.get("agent")
        model = rating.get("model")
        if not _is_strict_token(agent) or not _model_id_text(model):
            return None
        parsed = _parse_rated_model_id(model)
        if parsed is None or model.lower() in disabled or parsed[0].lower() in disabled:
            continue
        for acct_lane in by_agent.get(agent, ()):
            _append_new(by_lane, acct_lane, model)
    return {lane: tuple(models) for lane, models in by_lane.items()}


def _balanced_parens(value: str) -> bool:
    depth = 0
    for ch in value:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _parse_not_served_suffix(suffix: str) -> Tuple[bool, Optional[str]]:
    """Parse exact `(not served)` or `(not served: <balanced non-padded reason>)`."""
    if suffix == "(not served)":
        return True, None
    if not (suffix.startswith(_NOT_SERVED_HEAD) and suffix.endswith(")")):
        return False, None
    reason = suffix[len(_NOT_SERVED_HEAD):-1]
    if (reason and reason == reason.strip() and "  " not in reason
            and not _has_control_chars(reason) and _balanced_parens(reason)):
        return True, reason
    return False, None


def _member_spec(spec_part: str) -> Optional[Tuple[Optional[str], str, str]]:
    segments = spec_part.split("/")
    if len(segments) == 3:
        prefix, provider, model_spec = segments
        if _is_strict_token(prefix) and _is_strict_token(provider):
            return prefix, provider, model_spec
    elif len(segments) == 2 and _is_strict_token(segments[0]):
        return None, segments[0], segments[1]
    return None


def _parse_member(raw_member: str) -> Optional[GatewayMember]:
    """Parse one member token; None on malformed, padded, or ambiguous syntax."""
    if (not _plain_str(raw_member) or "\t" in raw_member or "  " in raw_member
            or _has_control_chars(raw_member)):
        return None
    if " " in raw_member:
        spec_part, suffix_part = raw_member.split(" ", 1)
        ok_suffix, reason = _parse_not_served_suffix(suffix_part)
        if not ok_suffix:
            return None
        served = False
    else:
        spec_part, reason, served = raw_member, None, True
    if not spec_part or "(" in spec_part or ")" in spec_part:
        return None
    parsed_spec = _member_spec(spec_part)
    match = _MODEL_SPEC_RE.fullmatch(parsed_spec[2]) if parsed_spec is not None else None
    if parsed_spec is None or match is None:
        return None
    prefix, provider, _model_spec = parsed_spec
    return GatewayMember(
        prefix=prefix, provider=provider, model=match.group("model"), ctx=match.group("ctx"),
        effort=match.group("effort"), served=served, not_served_reason=reason,
    )


def _parse_group_line(raw_line: str) -> Optional[GatewayGroup]:
    """Parse one `<gw> groups` line: exactly two spaces of indent and four columns."""
    if type(raw_line) is not str or not raw_line:
        return None
    if (not raw_line.startswith(_LINE_INDENT) or raw_line.startswith("   ")
            or raw_line != raw_line.rstrip() or "\t" in raw_line or "\r" in raw_line
            or _FORBIDDEN_OUTPUT_CHARS_RE.search(raw_line)):
        return None
    cols = _MULTI_SPACE_RE.split(raw_line[len(_LINE_INDENT):])
    if len(cols) != 4:
        return None
    display_name, group_id, mode, members_raw = cols
    if (not _is_strict_display_name(display_name) or not _is_strict_group_id(group_id)
            or not _is_strict_mode(mode) or not _plain_str(members_raw)):
        return None
    members = []
    for part in _MEMBER_SEP_RE.split(members_raw):
        member = _parse_member(part)
        if member is None:
            return None
        members.append(member)
    if not members:
        return None
    return GatewayGroup(
        display_name=display_name, group_id=group_id, mode=mode, members=tuple(members),
    )


def _route_sort_key(item: Tuple[RouteKey, bool]):
    prefix, provider, model, ctx = item[0]
    return (prefix is not None, prefix or "", provider, model, ctx is not None, ctx or "")


def parse_groups_output(stdout: str) -> Optional[GatewayCatalog]:
    """Parse `<gw> groups` stdout. None on empty, malformed, duplicate, or contradictory rows."""
    if type(stdout) is not str or not stdout or _FORBIDDEN_OUTPUT_CHARS_RE.search(stdout):
        return None
    normalized = stdout.replace("\r\n", "\n")
    if "\r" in normalized:
        return None
    if normalized.endswith("\n"):
        normalized = normalized[:-1]
    if not normalized:
        return None
    groups: List[GatewayGroup] = []
    seen_group_ids = set()
    route_status: Dict[RouteKey, bool] = {}
    for raw_line in normalized.split("\n"):
        group = _parse_group_line(raw_line)
        if group is None or group.group_id in seen_group_ids:
            return None
        seen_group_ids.add(group.group_id)
        groups.append(group)
        for member in group.members:
            route_key: RouteKey = (member.prefix, member.provider, member.model, member.ctx)
            prev = route_status.get(route_key)
            if prev is not None and prev != member.served:
                return None
            route_status[route_key] = member.served
    ordered = tuple(sorted(route_status.items(), key=_route_sort_key))
    return GatewayCatalog(groups=tuple(groups), status_by_route=ordered)


def _default_run_cmd(argv: Sequence[str], timeout: Optional[float] = None,
                     env: Optional[Dict[str, str]] = None) -> Tuple[int, str]:
    proc = subprocess.run(
        list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, timeout=timeout, env=env,
    )
    return proc.returncode, proc.stdout.decode("utf-8", errors="strict")


def fetch_gateway_catalog(gateway_cmd: Optional[str], *, runner: Optional[RunCmdFn] = None,
                          timeout: float = DEFAULT_GATEWAY_TIMEOUT_S,
                          env: Optional[Dict[str, str]] = None) -> Optional[GatewayCatalog]:
    """Invoke `<gateway_cmd> groups` through the injectable runner and parse strictly."""
    if not _is_strict_command(gateway_cmd) or not _is_valid_timeout(timeout):
        return None
    exec_fn = runner if runner is not None else _default_run_cmd
    try:
        result = exec_fn([gateway_cmd, "groups"], timeout, env)
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError, ValueError, TypeError):
        return None
    if (not isinstance(result, tuple) or len(result) != 2 or type(result[0]) is not int
            or result[0] != 0 or type(result[1]) is not str):
        return None
    return parse_groups_output(result[1])


def _optional_token(value: Any) -> bool:
    return value is None or _is_strict_token(value)


def _validate_catalog(catalog: Any) -> Optional[Dict[RouteKey, bool]]:
    """Reject a hand-built catalog that skips the parser's token checks."""
    if type(catalog) is not GatewayCatalog:
        return None
    routes = catalog.status_by_route
    if type(routes) is not tuple or not routes:
        return None
    out: Dict[RouteKey, bool] = {}
    for entry in routes:
        if type(entry) is not tuple or len(entry) != 2:
            return None
        route_key, served = entry
        if type(route_key) is not tuple or len(route_key) != 4 or type(served) is not bool:
            return None
        prefix, provider, model, ctx = route_key
        if (not _optional_token(prefix) or not _is_strict_token(provider)
                or not _is_strict_token(model) or not _optional_token(ctx) or route_key in out):
            return None
        out[route_key] = served
    return out


def _models_for_account(acct: Mapping[str, Any], raw_lane: Any, lane_valid: bool,
                        lane_rated: Tuple[str, ...]) -> Tuple[Optional[Tuple[str, ...]], Optional[str]]:
    """Return `(target models, unknown label)`. A label means stamp unknown and skip."""
    if "model" not in acct or acct["model"] is None:
        if lane_rated:
            return lane_rated, None
        return None, ("%s/*" % raw_lane) if lane_valid else "*"
    raw_model = acct["model"]
    if not _plain_str(raw_model) or _has_control_chars(raw_model):
        return None, "*"
    wildcard = raw_model == "*" or (lane_valid and raw_model == ("%s/*" % raw_lane))
    if wildcard:
        return (lane_rated, None) if lane_rated else (None, raw_model)
    if _RATED_MODEL_RE.fullmatch(raw_model) is None:
        return None, "*"
    return (raw_model,), None


def _verdict(model_val: str, *, base_ok: bool, lane_rated: Tuple[str, ...], provider: Optional[str],
             prefix: Optional[str], status_map: Optional[Dict[RouteKey, bool]]) -> Tuple[Optional[bool], str]:
    if not base_ok:
        return None, "unknown"
    if model_val not in lane_rated:
        return False, "unknown"
    parsed = _parse_rated_model_id(model_val)
    if parsed is None:
        return None, "unknown"
    lookup: RouteKey = (prefix, provider, parsed[0], parsed[1])
    if lookup not in status_map:
        return False, "not_in_catalog"
    if status_map[lookup] is True:
        return True, "served"
    return False, "not_served"


def _remember(entries, key_val, acct_val, model_val, allowed_val, why_val) -> None:
    triple = (key_val, acct_val, model_val)
    prev = entries.get(triple)
    if prev is None:
        entries[triple] = (allowed_val, why_val)
        return
    prev_allowed, prev_why = prev
    if prev_allowed != allowed_val:
        entries[triple] = (None, "unknown")
    elif prev_why != why_val:
        entries[triple] = (allowed_val, "unknown")


def _fill_account(entries, acct, *, global_ok, valid_map, valid_keys, valid_rated, valid_prefix, status_map) -> None:
    raw_lane = acct.get("lane")
    raw_account = acct.get("account")
    lane_valid = _is_strict_token(raw_lane)
    acct_valid = _is_strict_token(raw_account) and raw_account != "unknown"
    acct_out = raw_account if _is_strict_token(raw_account) else _safe_invalid_handle(raw_account)
    trusted = valid_keys.get(raw_lane) if lane_valid and valid_keys is not None else None
    keys = trusted if trusted else ("unknown",)
    lane_rated = (valid_rated[raw_lane] if lane_valid and valid_rated is not None and raw_lane in valid_rated
                  else ())
    target_models, unknown_model = _models_for_account(acct, raw_lane, lane_valid, lane_rated)
    if unknown_model is not None:
        for key_val in keys:
            _remember(entries, key_val, acct_out, unknown_model, None, "unknown")
        return
    base_ok = global_ok and lane_valid and acct_valid and bool(trusted) and raw_lane in valid_map
    provider = valid_map[raw_lane] if base_ok else None
    for key_val in keys:
        for model_val in target_models:
            allowed_val, why_val = _verdict(
                model_val, base_ok=base_ok, lane_rated=lane_rated, provider=provider,
                prefix=valid_prefix, status_map=status_map,
            )
            _remember(entries, key_val, acct_out, model_val, allowed_val, why_val)


def evaluate_key_allow(
    accounts: Sequence[Dict[str, Any]],
    catalog: Optional[GatewayCatalog],
    lane_to_provider: Optional[Mapping[str, str]],
    lane_keys: Optional[Mapping[str, Sequence[str]]],
    rated_models: Optional[Mapping[str, Sequence[str]]],
    gateway_prefix: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Pure fail-closed evaluation of `key_allow` entries for account readings."""
    if type(accounts) not in (list, tuple):
        return []
    valid_map = _strict_token_dict(lane_to_provider)
    valid_keys = _validate_lane_keys_map(lane_keys)
    valid_rated = validate_rated_models(rated_models)
    valid_prefix = gateway_prefix if _is_strict_token(gateway_prefix) else None
    status_map = _validate_catalog(catalog)
    global_ok = all(type(item) is dict for item in accounts) and None not in (
        status_map, valid_map, valid_keys, valid_rated, valid_prefix,
    )
    entries: Dict[Tuple[str, str, str], Tuple[Optional[bool], str]] = {}
    for acct in accounts:
        if type(acct) is not dict:
            continue
        _fill_account(
            entries, acct, global_ok=global_ok, valid_map=valid_map, valid_keys=valid_keys,
            valid_rated=valid_rated, valid_prefix=valid_prefix, status_map=status_map,
        )
    return [
        {"key": key, "account": account, "model": model, "allowed": allowed, "why": why}
        for (key, account, model), (allowed, why) in entries.items()
    ]


def _load_gateway_config(config_dir, env, map_path, settings):
    root = resolve_config_dir(config_dir, env)
    if settings is None:
        settings = read_optional_config_object(root / "config.json")
    path = Path(map_path).expanduser() if map_path is not None else root / "keyallow-map.json"
    try:
        mapping = validate_keyallow_map(read_config_object(path))
    except ConfigFileError as exc:
        if exc.kind != "missing":
            raise
        mapping = {}
    if mapping is None:
        raise ConfigFileError("invalid mapping", path)
    return settings, mapping


def _required_config(name, config_dir, example_dir, env):
    return load_json_config(
        name, config_dir=config_dir, example_dir=example_dir, env=env,
        fallback_to_example=example_dir is not None, required=True,
    )


def _resolve_effective_rated(rated_models, routing_cfg, effective_lanes, config_dir, example_dir, env):
    if rated_models is not None and routing_cfg is not None:
        # Supplying both is fail-closed and must not invoke the gateway.
        return None
    if rated_models is not None:
        return validate_rated_models(rated_models)
    effective_routing = (routing_cfg if routing_cfg is not None
                         else _required_config("routing.json", config_dir, example_dir, env))
    return rated_models_from_config(effective_routing, effective_lanes)


def collect_key_allow(
    accounts: Sequence[Dict[str, Any]], *,
    lanes_cfg: Optional[Dict[str, Any]] = None,
    rated_models: Optional[Mapping[str, Sequence[str]]] = None,
    routing_cfg: Optional[Dict[str, Any]] = None,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    map_path: Optional[Union[str, Path]] = None,
    gateway_cmd: Optional[str] = None,
    gateway_prefix: Optional[str] = None,
    runner: Optional[RunCmdFn] = None,
    timeout: float = DEFAULT_GATEWAY_TIMEOUT_S,
    example_dir: Optional[Union[str, Path]] = None,
    _gateway_config=None,
) -> List[Dict[str, Any]]:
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
    if type(accounts) not in (list, tuple) or not accounts:
        return []
    cmd = settings.get("gateway_cmd") if gateway_cmd is None else gateway_cmd
    prefix = settings.get("gateway_prefix") if gateway_prefix is None else gateway_prefix
    strict_cmd = cmd if _is_strict_command(cmd) else None
    strict_prefix = prefix if _is_strict_token(prefix) else None
    if (strict_cmd is None or strict_prefix is None or not lane_to_provider
            or lane_keys is None or effective_rated is None):
        catalog: Optional[GatewayCatalog] = None
    else:
        catalog = fetch_gateway_catalog(
            strict_cmd, runner=runner, timeout=timeout,
            env=dict(env) if env is not None else None,
        )
    return evaluate_key_allow(
        accounts, catalog=catalog, lane_to_provider=lane_to_provider, lane_keys=lane_keys,
        rated_models=effective_rated, gateway_prefix=strict_prefix,
    )


def make_key_allow_provider(
    *,
    lanes_cfg: Optional[Dict[str, Any]] = None,
    rated_models: Optional[Mapping[str, Sequence[str]]] = None,
    routing_cfg: Optional[Dict[str, Any]] = None,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    map_path: Optional[Union[str, Path]] = None,
    gateway_cmd: Optional[str] = None,
    gateway_prefix: Optional[str] = None,
    runner: Optional[RunCmdFn] = None,
    timeout: float = DEFAULT_GATEWAY_TIMEOUT_S,
    example_dir: Optional[Union[str, Path]] = None,
    settings: Optional[Dict[str, Any]] = None,
) -> Callable[[Sequence[Dict[str, Any]]], List[Dict[str, Any]]]:
    """Build `callable(accounts) -> list` for `readings.snapshot(key_allow_provider=...)`."""
    gateway_config = _load_gateway_config(config_dir, env, map_path, settings)

    def _provider(accounts: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return collect_key_allow(
            accounts, lanes_cfg=lanes_cfg, rated_models=rated_models, routing_cfg=routing_cfg,
            config_dir=config_dir, env=env, map_path=map_path, gateway_cmd=gateway_cmd,
            gateway_prefix=gateway_prefix, runner=runner, timeout=timeout,
            example_dir=example_dir, _gateway_config=gateway_config,
        )

    return _provider
