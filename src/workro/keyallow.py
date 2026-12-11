"""Fail-closed gateway key-allow provider for Workro readings (Python 3.9 stdlib only).

Parses `<gw> groups` stdout strictly and produces `key_allow` entries compatible
with `workro.readings.snapshot(key_allow_provider=...)` and `workro.route.route(...)`:

    {"key": <trusted lane key>, "account": <handle>, "model": <model>, "allowed": True|False|None, "why": "served"|"not_served"|"not_in_catalog"|"unknown"}

Rules (all fail closed):
  - Gateway command path (`"gateway_cmd"`) and trusted prefix (`"gateway_prefix"`) are
    read from `WORKRO_CONFIG_DIR/config.json`. Missing or invalid config => `allowed=None`
    for every entry (runner is not invoked).
  - Lane -> gateway provider mapping is read from `WORKRO_CONFIG_DIR/keyallow-map.json`
    (`{"lanes": {"codex": "codex", ...}}`). Unmapped lane => `allowed=None`; corrupt map =>
    `allowed=None` for every entry.
  - Lane keys come strictly from trusted `lanes` config (skipping `forbidden` lanes and
    `key="none"`); malformed `lanes` config => `allowed=None` for every entry.
  - External command execution goes through a single injectable `runner(argv, timeout, env)`.
    Timeout, OSError, non-zero exit, invalid UTF-8, empty output, parse error, or
    contradictory duplicate lines/entries => `allowed=None` for every entry.
  - Prefix rule: a member counts ONLY when `member.prefix == gateway_prefix`; bare
    `<provider>/<model>` members (no prefix) and other prefixes never count toward `True`.
  - `@ctx` variant rule: a member with `@<ctx>` is a distinct variant and matches ONLY a
    rated model id carrying the exact same `@<ctx>` suffix (and vice versa).
  - `:effort` rule: `:effort` is a request parameter ignored for matching, but if the same
    `(prefix, provider, model, ctx)` is both served and not served across effort variants,
    that is a contradiction => `None` for all.
  - `allowed=True` ONLY when `(gateway_prefix, provider, model, ctx)` is served with no
    contradiction and the rated model id belongs to that lane's `rated_models`; otherwise
    `allowed=False` on a valid unambiguous catalog.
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
        ord(ch) < 32
        or ord(ch) == 127
        or (ch.isspace() and ch != " ")
        or ch in ("\u200b", "\u200c", "\u200d", "\ufeff", "\ufffd")
        for ch in value
    )


def _is_strict_token(value: Any) -> bool:
    return (
        type(value) is str
        and bool(value)
        and value == value.strip()
        and bool(_STRICT_TOKEN_RE.fullmatch(value))
    )


_FORBIDDEN_COMMAND_RE = re.compile(
    r"^(?:(?:sh|ash|bash|rbash|dash|fish|ksh|mksh|pdksh|yash|zsh|csh|tcsh|pwsh"
    r"|busybox|env|node|osascript)(?:[-.]?\d[A-Za-z0-9._+-]*)?"
    r"|(?:python|perl|ruby).*)$",
    re.IGNORECASE,
)


def _is_strict_command(value: Any) -> bool:
    if not (
        type(value) is str
        and bool(value)
        and value == value.strip()
        and not _has_control_chars(value)
        and os.path.isabs(value)
        and ".." not in Path(value).parts
    ):
        return False
    name = Path(value).name
    return bool(name) and not _FORBIDDEN_COMMAND_RE.fullmatch(name)


def _is_strict_group_id(value: Any) -> bool:
    return (
        type(value) is str
        and bool(value)
        and value == value.strip()
        and "//" not in value
        and bool(_STRICT_GROUP_ID_RE.fullmatch(value))
    )


def _is_strict_mode(value: Any) -> bool:
    return (
        type(value) is str
        and bool(value)
        and value == value.strip()
        and bool(_STRICT_MODE_RE.fullmatch(value))
    )


def _is_strict_display_name(value: Any) -> bool:
    return (
        type(value) is str
        and bool(value)
        and value == value.strip()
        and "  " not in value
        and not _has_control_chars(value)
    )


def _parse_rated_model_id(value: Any) -> Optional[Tuple[str, Optional[str]]]:
    """Parse strict rated model id (`<model>` or `<model>@<ctx>`, never `:effort`, never padded)."""
    if type(value) is not str or not value or value != value.strip():
        return None
    m = _RATED_MODEL_RE.fullmatch(value)
    if not m:
        return None
    base = m.group("model")
    ctx = m.group("ctx")
    low_base = base.lower()
    if low_base in BANNED_MODEL_EFFORT or "fast" in low_base:
        return None
    return base, ctx


def _is_valid_rated_model(value: Any) -> bool:
    return _parse_rated_model_id(value) is not None


def _is_valid_timeout(timeout: Any) -> bool:
    return (
        not isinstance(timeout, bool)
        and isinstance(timeout, (int, float))
        and not math.isnan(timeout)
        and not math.isinf(timeout)
        and timeout > 0
    )


def _safe_invalid_handle(raw: Any) -> str:
    if type(raw) is not str or not raw:
        return "unknown"
    digest = hashlib.sha256(raw.encode("utf-8", errors="surrogatepass")).hexdigest()[:6]
    return "acct-%s" % digest


def _read_json_dict_strict(path: Path, *, report_symlink=False) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Read a JSON dict strictly; distinguish 'missing' from 'invalid'."""
    try:
        return "ok", read_config_object(path)
    except ConfigFileError as exc:
        if report_symlink and exc.kind == "symlink rejected":
            raise
        return ("missing" if exc.kind == "missing" else "invalid"), None


def load_gateway_cmd(
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    *, report_symlink: bool = False,
) -> Optional[str]:
    """Load strict `gateway_cmd` string from `WORKRO_CONFIG_DIR/config.json`."""
    cfg_path = resolve_config_dir(config_dir=config_dir, env=env) / "config.json"
    status, doc = _read_json_dict_strict(cfg_path, report_symlink=report_symlink)
    if status != "ok" or doc is None:
        return None
    if "gateway_cmd" not in doc:
        return None
    cmd = doc["gateway_cmd"]
    if not _is_strict_command(cmd):
        return None
    return cmd


def load_gateway_prefix(
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    *, report_symlink: bool = False,
) -> Optional[str]:
    """Load strict `gateway_prefix` token from `WORKRO_CONFIG_DIR/config.json`."""
    cfg_path = resolve_config_dir(config_dir=config_dir, env=env) / "config.json"
    status, doc = _read_json_dict_strict(cfg_path, report_symlink=report_symlink)
    if status != "ok" or doc is None:
        return None
    if "gateway_prefix" not in doc:
        return None
    prefix = doc["gateway_prefix"]
    if not _is_strict_token(prefix):
        return None
    return prefix


def validate_keyallow_map(raw_map: Any) -> Optional[Dict[str, str]]:
    """Validate `lane -> gateway provider` mapping strictly (fail closed on any padding/unknown key)."""
    if type(raw_map) is not dict:
        return None
    if set(raw_map.keys()) == {"lanes"}:
        lanes_section = raw_map["lanes"]
    else:
        return None
    if type(lanes_section) is not dict:
        return None
    out: Dict[str, str] = {}
    for lane, provider in lanes_section.items():
        if not _is_strict_token(lane) or not _is_strict_token(provider):
            return None
        out[lane] = provider
    return out


def _validate_flat_lane_provider_map(raw_map: Any) -> Optional[Dict[str, str]]:
    """Validate an already-extracted `{lane: provider}` dict strictly."""
    if type(raw_map) is not dict:
        return None
    out: Dict[str, str] = {}
    for lane, provider in raw_map.items():
        if not _is_strict_token(lane) or not _is_strict_token(provider):
            return None
        out[lane] = provider
    return out


def load_keyallow_map(
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    map_path: Optional[Union[str, Path]] = None,
    *, report_symlink: bool = False,
) -> Optional[Dict[str, str]]:
    """Load `WORKRO_CONFIG_DIR/keyallow-map.json`.

    Returns `{}` when the file is absent (so all lanes are unmapped => `None`),
    and returns `None` when the file exists but is unreadable, malformed, or padded.
    """
    path = Path(map_path) if map_path is not None else resolve_config_dir(config_dir=config_dir, env=env) / "keyallow-map.json"
    status, doc = _read_json_dict_strict(path, report_symlink=report_symlink)
    if status == "missing":
        return {}
    if status != "ok" or doc is None:
        return None
    return validate_keyallow_map(doc)


def extract_lane_keys(lanes_cfg: Any) -> Optional[Dict[str, Tuple[str, ...]]]:
    """Extract `account_lane -> (trusted_key, ...)` strictly from trusted `lanes` config."""
    if type(lanes_cfg) is not dict:
        return None
    lanes = lanes_cfg.get("lanes")
    if type(lanes) is not list or not lanes:
        return None

    collected: Dict[str, List[str]] = {}
    for entry in lanes:
        if type(entry) is not dict:
            return None
        status = entry.get("status")
        if type(status) is not str or status not in _VALID_LANE_STATUSES:
            return None
        agent = entry.get("agent")
        if not _is_strict_token(agent):
            return None
        if "account_lane" in entry:
            acct_lane = entry["account_lane"]
            if not _is_strict_token(acct_lane):
                return None
        else:
            acct_lane = agent

        if status == "forbidden":
            continue

        if "key" not in entry:
            continue
        key_val = entry["key"]
        if not _is_strict_token(key_val):
            return None
        if key_val == "none":
            continue

        bucket = collected.setdefault(acct_lane, [])
        if key_val not in bucket:
            bucket.append(key_val)

    return {lane: tuple(keys) for lane, keys in collected.items()}


def _validate_lane_keys_map(lane_keys: Any) -> Optional[Dict[str, Tuple[str, ...]]]:
    if type(lane_keys) is not dict:
        return None
    out: Dict[str, Tuple[str, ...]] = {}
    for lane, raw_keys in lane_keys.items():
        if not _is_strict_token(lane):
            return None
        if type(raw_keys) not in (list, tuple):
            return None
        deduped: List[str] = []
        for key_val in raw_keys:
            if not _is_strict_token(key_val) or key_val == "none":
                return None
            if key_val not in deduped:
                deduped.append(key_val)
        out[lane] = tuple(deduped)
    return out


def validate_rated_models(rated_models: Any) -> Optional[Dict[str, Tuple[str, ...]]]:
    """Validate `lane -> [model, ...]` rated models mapping strictly."""
    if not isinstance(rated_models, Mapping):
        return None
    out: Dict[str, Tuple[str, ...]] = {}
    for lane, raw_models in rated_models.items():
        if not _is_strict_token(lane):
            return None
        if type(raw_models) not in (list, tuple):
            return None
        deduped: List[str] = []
        for model in raw_models:
            if not _is_valid_rated_model(model):
                return None
            if model not in deduped:
                deduped.append(model)
        out[lane] = tuple(deduped)
    return out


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
        if type(model) is not str or not model or model != model.strip() or not _RATED_MODEL_RE.fullmatch(model):
            return None
        disabled.add(model.lower())
    return frozenset(disabled)


def rated_models_from_config(
    routing_cfg: Any,
    lanes_cfg: Any,
) -> Optional[Dict[str, Tuple[str, ...]]]:
    """Derive `account_lane -> (rated_model, ...)` strictly from trusted routing + lanes config."""
    if type(routing_cfg) is not dict or type(lanes_cfg) is not dict:
        return None
    ratings = routing_cfg.get("ratings")
    lanes = lanes_cfg.get("lanes")
    if type(ratings) is not list or type(lanes) is not list or not lanes:
        return None

    disabled = _extract_disabled_models(routing_cfg)
    if disabled is None:
        return None

    agent_to_account_lanes: Dict[str, List[str]] = {}
    for lane_entry in lanes:
        if type(lane_entry) is not dict:
            return None
        status = lane_entry.get("status")
        if type(status) is not str or status not in _VALID_LANE_STATUSES:
            return None
        agent = lane_entry.get("agent")
        if not _is_strict_token(agent):
            return None
        if "account_lane" in lane_entry:
            acct_lane = lane_entry["account_lane"]
            if not _is_strict_token(acct_lane):
                return None
        else:
            acct_lane = agent
        if status == "forbidden":
            continue
        bucket = agent_to_account_lanes.setdefault(agent, [])
        if acct_lane not in bucket:
            bucket.append(acct_lane)

    by_lane: Dict[str, List[str]] = {}
    for rating in ratings:
        if type(rating) is not dict:
            return None
        agent = rating.get("agent")
        model = rating.get("model")
        if not _is_strict_token(agent):
            return None
        if type(model) is not str or not model or model != model.strip() or not _RATED_MODEL_RE.fullmatch(model):
            return None
        parsed_model = _parse_rated_model_id(model)
        if parsed_model is None or model.lower() in disabled or parsed_model[0].lower() in disabled:
            continue
        target_lanes = agent_to_account_lanes.get(agent, [])
        for acct_lane in target_lanes:
            bucket = by_lane.setdefault(acct_lane, [])
            if model not in bucket:
                bucket.append(model)

    return {lane: tuple(models) for lane, models in by_lane.items()}


def _has_balanced_parens(value: str) -> bool:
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
    if suffix.startswith("(not served: ") and suffix.endswith(")"):
        reason = suffix[len("(not served: ") : -1]
        if (
            reason
            and reason == reason.strip()
            and "  " not in reason
            and not _has_control_chars(reason)
            and _has_balanced_parens(reason)
        ):
            return True, reason
    return False, None


def _parse_member(raw_member: str) -> Optional[GatewayMember]:
    """Parse one member token strictly; return None on any malformed/padded/ambiguous syntax."""
    if type(raw_member) is not str or not raw_member:
        return None
    if raw_member != raw_member.strip():
        return None
    if "\t" in raw_member or "  " in raw_member or _has_control_chars(raw_member):
        return None

    if " " in raw_member:
        spec_part, suffix_part = raw_member.split(" ", 1)
        ok_suffix, reason = _parse_not_served_suffix(suffix_part)
        if not ok_suffix:
            return None
        served = False
    else:
        spec_part = raw_member
        reason = None
        served = True

    if not spec_part or "(" in spec_part or ")" in spec_part:
        return None

    segments = spec_part.split("/")
    if len(segments) == 3:
        prefix, provider, model_spec = segments
        if not _is_strict_token(prefix) or not _is_strict_token(provider):
            return None
    elif len(segments) == 2:
        prefix = None
        provider, model_spec = segments
        if not _is_strict_token(provider):
            return None
    else:
        return None

    m_model = _MODEL_SPEC_RE.fullmatch(model_spec)
    if not m_model:
        return None

    return GatewayMember(
        prefix=prefix,
        provider=provider,
        model=m_model.group("model"),
        ctx=m_model.group("ctx"),
        effort=m_model.group("effort"),
        served=served,
        not_served_reason=reason,
    )


def _parse_group_line(raw_line: str) -> Optional[GatewayGroup]:
    """Parse one `<gw> groups` line strictly: 2-space indent + 4 columns aligned by 2+ spaces."""
    if type(raw_line) is not str or not raw_line:
        return None
    if not raw_line.startswith(_LINE_INDENT) or raw_line.startswith("   "):
        return None
    if raw_line != raw_line.rstrip():
        return None
    if "\t" in raw_line or "\r" in raw_line or _FORBIDDEN_OUTPUT_CHARS_RE.search(raw_line):
        return None

    body = raw_line[len(_LINE_INDENT) :]
    cols = _MULTI_SPACE_RE.split(body)
    if len(cols) != 4:
        return None

    display_name, group_id, mode, members_raw = cols
    if (
        not _is_strict_display_name(display_name)
        or not _is_strict_group_id(group_id)
        or not _is_strict_mode(mode)
        or not members_raw
        or members_raw != members_raw.strip()
    ):
        return None

    raw_members = _MEMBER_SEP_RE.split(members_raw)
    if not raw_members:
        return None

    parsed_members: List[GatewayMember] = []
    for part in raw_members:
        member = _parse_member(part)
        if member is None:
            return None
        parsed_members.append(member)

    return GatewayGroup(
        display_name=display_name,
        group_id=group_id,
        mode=mode,
        members=tuple(parsed_members),
    )


def parse_groups_output(stdout: str) -> Optional[GatewayCatalog]:
    """Parse complete `<gw> groups` stdout strictly.

    Returns `None` on empty output, any malformed/padded line, duplicate group_id,
    or contradictory served/not-served entries for the same `(prefix, provider, model, ctx)`
    (including across `:effort` variants).
    """
    if type(stdout) is not str or not stdout:
        return None
    if _FORBIDDEN_OUTPUT_CHARS_RE.search(stdout):
        return None

    normalized = stdout.replace("\r\n", "\n")
    if "\r" in normalized:
        return None
    if normalized.endswith("\n"):
        normalized = normalized[:-1]
    if not normalized:
        return None

    lines = normalized.split("\n")
    groups: List[GatewayGroup] = []
    seen_group_ids = set()
    route_status: Dict[RouteKey, bool] = {}

    for raw_line in lines:
        group = _parse_group_line(raw_line)
        if group is None:
            return None
        if group.group_id in seen_group_ids:
            return None
        seen_group_ids.add(group.group_id)
        groups.append(group)

        for member in group.members:
            route_key: RouteKey = (member.prefix, member.provider, member.model, member.ctx)
            prev = route_status.get(route_key)
            if prev is not None and prev != member.served:
                return None
            route_status[route_key] = member.served

    sorted_routes = tuple(
        sorted(
            route_status.items(),
            key=lambda item: (
                item[0][0] is not None,
                item[0][0] or "",
                item[0][1],
                item[0][2],
                item[0][3] is not None,
                item[0][3] or "",
            ),
        )
    )
    return GatewayCatalog(
        groups=tuple(groups),
        status_by_route=sorted_routes,
    )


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
    return proc.returncode, proc.stdout.decode("utf-8", errors="strict")


def fetch_gateway_catalog(
    gateway_cmd: Optional[str],
    *,
    runner: Optional[RunCmdFn] = None,
    timeout: float = DEFAULT_GATEWAY_TIMEOUT_S,
    env: Optional[Dict[str, str]] = None,
) -> Optional[GatewayCatalog]:
    """Invoke `<gateway_cmd> groups` through the injectable runner and parse strictly."""
    if not _is_strict_command(gateway_cmd):
        return None
    if not _is_valid_timeout(timeout):
        return None

    exec_fn = runner if runner is not None else _default_run_cmd
    try:
        result = exec_fn([gateway_cmd, "groups"], timeout, env)
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError, ValueError, TypeError):
        return None

    if not isinstance(result, tuple) or len(result) != 2:
        return None
    rc, stdout = result
    if type(rc) is not int or rc != 0 or type(stdout) is not str:
        return None

    return parse_groups_output(stdout)


def _validate_catalog(catalog: Any) -> Optional[Dict[RouteKey, bool]]:
    """Validate an immutable GatewayCatalog defensively so manual construction cannot bypass checks."""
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
        if prefix is not None and not _is_strict_token(prefix):
            return None
        if not _is_strict_token(provider) or not _is_strict_token(model):
            return None
        if ctx is not None and not _is_strict_token(ctx):
            return None
        if route_key in out:
            return None
        out[route_key] = served
    return out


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

    valid_map = _validate_flat_lane_provider_map(lane_to_provider) if lane_to_provider is not None else None
    valid_keys = _validate_lane_keys_map(lane_keys) if lane_keys is not None else None
    valid_rated = validate_rated_models(rated_models) if rated_models is not None else None
    valid_prefix = gateway_prefix if _is_strict_token(gateway_prefix) else None
    status_map = _validate_catalog(catalog) if catalog is not None else None

    accounts_well_formed = all(type(item) is dict for item in accounts)
    global_ok = (
        accounts_well_formed
        and status_map is not None
        and valid_map is not None
        and valid_keys is not None
        and valid_rated is not None
        and valid_prefix is not None
    )

    entries: Dict[Tuple[str, str, str], Tuple[Optional[bool], str]] = {}

    def _record(
        key_val: str,
        acct_val: str,
        model_val: str,
        allowed_val: Optional[bool],
        why_val: str,
    ) -> None:
        triple = (key_val, acct_val, model_val)
        if triple in entries:
            prev_allowed, prev_why = entries[triple]
            if prev_allowed != allowed_val:
                entries[triple] = (None, "unknown")
            elif prev_why != why_val:
                entries[triple] = (False, "not_served") if allowed_val is False else (None, "unknown")
        else:
            entries[triple] = (allowed_val, why_val)

    for acct in accounts:
        if type(acct) is not dict:
            continue

        raw_lane = acct.get("lane")
        raw_account = acct.get("account")
        lane_valid = _is_strict_token(raw_lane)
        acct_valid = _is_strict_token(raw_account) and raw_account != "unknown"
        acct_out = raw_account if _is_strict_token(raw_account) else _safe_invalid_handle(raw_account)

        if lane_valid and valid_keys is not None and raw_lane in valid_keys and valid_keys[raw_lane]:
            keys: Tuple[str, ...] = valid_keys[raw_lane]
            has_trusted_key = True
        else:
            keys = ("unknown",)
            has_trusted_key = False

        lane_rated: Tuple[str, ...] = (
            valid_rated[raw_lane]
            if (lane_valid and valid_rated is not None and raw_lane in valid_rated)
            else ()
        )

        has_explicit_model = "model" in acct and acct["model"] is not None
        if has_explicit_model:
            raw_model = acct["model"]
            if type(raw_model) is not str or not raw_model or raw_model != raw_model.strip() or _has_control_chars(raw_model):
                for key_val in keys:
                    _record(key_val, acct_out, "*", None, "unknown")
                continue
            if raw_model == "*" or (lane_valid and raw_model == ("%s/*" % raw_lane)):
                if lane_rated:
                    target_models: Tuple[str, ...] = lane_rated
                else:
                    for key_val in keys:
                        _record(key_val, acct_out, raw_model, None, "unknown")
                    continue
            else:
                if not _RATED_MODEL_RE.fullmatch(raw_model):
                    for key_val in keys:
                        _record(key_val, acct_out, "*", None, "unknown")
                    continue
                target_models = (raw_model,)
        else:
            if lane_rated:
                target_models = lane_rated
            else:
                fallback_pattern = ("%s/*" % raw_lane) if lane_valid else "*"
                for key_val in keys:
                    _record(key_val, acct_out, fallback_pattern, None, "unknown")
                continue

        for key_val in keys:
            for model_val in target_models:
                if not (global_ok and lane_valid and acct_valid and has_trusted_key):
                    allowed_val: Optional[bool] = None
                    why_val = "unknown"
                elif raw_lane not in valid_map:
                    allowed_val = None
                    why_val = "unknown"
                elif model_val not in lane_rated:
                    allowed_val = False
                    why_val = "not_served"
                else:
                    parsed_rated = _parse_rated_model_id(model_val)
                    if parsed_rated is None:
                        allowed_val = None
                        why_val = "unknown"
                    else:
                        base_model, req_ctx = parsed_rated
                        provider = valid_map[raw_lane]
                        lookup_key: RouteKey = (valid_prefix, provider, base_model, req_ctx)
                        if lookup_key in status_map:
                            if status_map[lookup_key] is True:
                                allowed_val = True
                                why_val = "served"
                            else:
                                allowed_val = False
                                why_val = "not_served"
                        else:
                            allowed_val = False
                            why_val = "not_in_catalog"
                _record(key_val, acct_out, model_val, allowed_val, why_val)

    return [
        {"key": k, "account": a, "model": m, "allowed": allowed_val, "why": why_val}
        for (k, a, m), (allowed_val, why_val) in entries.items()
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


def collect_key_allow(
    accounts: Sequence[Dict[str, Any]],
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
    _gateway_config=None,
) -> List[Dict[str, Any]]:
    """Evaluate `key_allow`; raise ConfigFileError for missing or unreadable required config."""
    effective_lanes = (
        lanes_cfg
        if lanes_cfg is not None
        else load_json_config("lanes.json", config_dir=config_dir, example_dir=example_dir,
                              env=env, fallback_to_example=example_dir is not None, required=True)
    )
    lane_keys = extract_lane_keys(effective_lanes)

    if rated_models is not None and routing_cfg is not None:
        effective_rated: Optional[Dict[str, Tuple[str, ...]]] = None
    elif rated_models is not None:
        effective_rated = validate_rated_models(rated_models)
    else:
        effective_routing = (
            routing_cfg
            if routing_cfg is not None
            else load_json_config("routing.json", config_dir=config_dir, example_dir=example_dir,
                                  env=env, fallback_to_example=example_dir is not None, required=True)
        )
        effective_rated = rated_models_from_config(effective_routing, effective_lanes)

    if lanes_cfg is None or (routing_cfg is None and rated_models is None):
        load_json_config("limits.json", config_dir=config_dir, example_dir=example_dir,
                         env=env, fallback_to_example=example_dir is not None, required=True)

    if _gateway_config is None:
        _gateway_config = _load_gateway_config(config_dir, env, map_path, settings=None)
    settings, lane_to_provider = _gateway_config
    if type(accounts) not in (list, tuple) or not accounts:
        return []

    cmd = settings.get("gateway_cmd") if gateway_cmd is None else gateway_cmd
    prefix = settings.get("gateway_prefix") if gateway_prefix is None else gateway_prefix
    effective_cmd = cmd if _is_strict_command(cmd) else None
    effective_prefix = prefix if _is_strict_token(prefix) else None

    # Fail closed without invoking external command when command, prefix, or trusted config is missing/invalid.
    if (
        effective_cmd is None
        or effective_prefix is None
        or lane_to_provider is None
        or not lane_to_provider
        or lane_keys is None
        or effective_rated is None
    ):
        catalog: Optional[GatewayCatalog] = None
    else:
        cmd_env = dict(env) if env is not None else None
        catalog = fetch_gateway_catalog(
            effective_cmd,
            runner=runner,
            timeout=timeout,
            env=cmd_env,
        )

    return evaluate_key_allow(
        accounts,
        catalog=catalog,
        lane_to_provider=lane_to_provider,
        lane_keys=lane_keys,
        rated_models=effective_rated,
        gateway_prefix=effective_prefix,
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
    """Build a `callable(accounts) -> list` suitable for `readings.snapshot(key_allow_provider=...)`."""

    gateway_config = _load_gateway_config(config_dir, env, map_path, settings)

    def _provider(accounts: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return collect_key_allow(
            accounts,
            lanes_cfg=lanes_cfg,
            rated_models=rated_models,
            routing_cfg=routing_cfg,
            config_dir=config_dir,
            env=env,
            map_path=map_path,
            gateway_cmd=gateway_cmd,
            gateway_prefix=gateway_prefix,
            runner=runner,
            timeout=timeout,
            example_dir=example_dir,
            _gateway_config=gateway_config,
        )

    return _provider
