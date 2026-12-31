"""Account parsing, paid-routing gates, egress/placement policy checks, and lane preflight extracted from route.py."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sys
from typing import Any, Dict

from .model_lineage import infer_family_from_model
from .policy import (
    ConfigFileError,
    DATA_LEVEL_NO_MODEL_REASON,
    HOSTS_ABSENT,
    NO_MODEL_LEVEL,
    PLACEMENT_DENIED_BY_POLICY_REASON,
    REPO_PROVENANCE_KEY,
    _entry_explicitly_allows_egress,
    _valid_legacy_policy_schema,
    _valid_repo_policy_schema,
    deny_whole_hosts,
    load_repo_policy,
    merge_repo_policies,
    policy_denied_placements,
    policy_repo_is_phi,
    read_config_object,
    validate_routing_catalog,
)
from .schema import (
    ACCOUNT,
    GROUPS,
    MEMBERS,
    PAID_REGISTER,
    STAGE,
    WINDOWS,
    valid_object,
    validate,
)
from .types import (
    STANDARD_ACCOUNT_WINDOW_KEYS,
    is_group_launch_model,
    valid_launch_model,
)

_UNSET = object()

BASE_AGENT_ALLOWED_PLACEMENTS = {
    "claude": frozenset({"claude_cloud", "agy_cloud", "local"}),
    "agy": frozenset({"agy_cloud", "agy_native_cloud", "remote-a", "local"}),
    "cursor": frozenset({"cursor_cloud", "local"}),
}
# Placements that can deliver a review verdict; A2 lifts non-local lanes here one by one.
DELIVERABLE_REVIEW_PLACEMENTS = frozenset({"local", "remote-a", "agy_cloud", "agy_native_cloud", "claude_cloud", "codex_cloud"})
DEFAULT_ACCOUNT_WINDOWS = {
    "subscription": {"required": ("5h", "7d"), "optional": ("30d", "total_credits", "credits", "extra_credits")},
    "paid": {"required": (), "optional": ("5h", "7d", "30d")},
}

_WINDOW_STORAGE_ALIASES = {
    "5h": "5h",
    "5 hour": "5h",
    "5 hours": "5h",
    "7d": "7d",
    "7 day": "7d",
    "7 days": "7d",
    "weekly": "7d",
    "30d": "30d",
    "30 day": "30d",
    "30 days": "30d",
    "cursor_models": "cursor_models",
    "cursor models": "cursor_models",
    "total_credits": "total_credits",
    "total credits": "total_credits",
    "credits": "credits",
    "extra_credits": "extra_credits",
    "extra credits": "extra_credits",
    "balance": "balance",
}

_EXTENDED_SUBSCRIPTION_WINDOWS = frozenset({"30d", "total_credits", "credits", "extra_credits"})
_ORCA_OAUTH_ACCOUNT_SOURCE = "orca_oauth"
_PAID_UNKNOWN_FALLBACK_GROUPS = frozenset()

_MISSING = object()
_ORIG_ATTRS: Dict[str, Any] = {}


def _route_attr(name: str, default: Any = _MISSING) -> Any:
    """Resolve an attribute via workro.route when patched (or defined) there, preserving monkeypatch parity."""
    mod = sys.modules.get("workro.route")
    if mod is not None:
        val = getattr(mod, name, _MISSING)
        if val is not _MISSING:
            orig = _ORIG_ATTRS.get(name, _MISSING)
            if orig is _MISSING or val is not orig:
                return val
    if default is not _MISSING:
        return default
    from . import route as _route_mod
    return getattr(_route_mod, name)


def _resolve_orca_remote_config(config):
    if not isinstance(config, Mapping):
        return None
    from . import orca_remote

    raw = config.get("orca_remote")
    if raw is None and isinstance(config.get("local_exec"), Mapping):
        raw = config["local_exec"].get("orca")
    return orca_remote.coerce_valid_config(raw)


def remote_dispatch_exclusion(agent, placement, orca_config=None):
    if placement == "agy_native_cloud":
        return None if agent == "agy" else "agy_native_cloud_requires_agy"
    if placement == "codex_cloud":
        return None if agent == "codex" else "codex_cloud_requires_codex"
    if placement != "remote-a":
        return None
    if agent == "agy":
        return None
    from . import orca_remote

    if agent in orca_remote.SUPPORTED_AGENTS:
        cfg = orca_remote.coerce_valid_config(orca_config)
        if cfg is not None and agent in cfg.agents:
            return None
        return "remote_a_orca_unconfigured"
    return "remote_a_requires_agy"


def _review_placement_deliverable(lane, orca_config, cursor_environments=None):
    placement = lane.get("placement")
    if placement == "cursor_cloud":
        # A named environment starts at its own checkout, so only a lane without one can review a branch.
        return (lane.get("agent") == "cursor" and isinstance(cursor_environments, Mapping)
                and lane.get("id") not in cursor_environments)
    deliverable = _route_attr("DELIVERABLE_REVIEW_PLACEMENTS", DELIVERABLE_REVIEW_PLACEMENTS)
    if placement not in deliverable:
        return False
    if placement in ("local", "agy_cloud", "agy_native_cloud", "claude_cloud", "codex_cloud"):
        return True
    eff_agent = lane.get("orca_agent") or lane.get("agent")
    return orca_config is not None and eff_agent in orca_config.agents


def _placement_banned(agent, placement, routing):
    norm_str = _route_attr("_norm_str")
    norm_agent, norm_placement = norm_str(agent), norm_str(placement)
    if norm_agent is None or norm_placement is None:
        return False
    low_agent, low_placement = norm_agent.lower(), norm_placement.lower()
    allowed = _route_attr("BASE_AGENT_ALLOWED_PLACEMENTS", BASE_AGENT_ALLOWED_PLACEMENTS).get(low_agent)
    if allowed is not None and low_placement not in allowed:
        return True
    extra = routing.get("agent_placement_bans")
    if not isinstance(extra, list):
        return False
    for entry in extra:
        ban_agent = norm_str(entry.get("agent")) if isinstance(entry, dict) else None
        ban_place = norm_str(entry.get("placement")) if isinstance(entry, dict) else None
        if ban_agent and ban_place and ban_agent.lower() == low_agent and ban_place.lower() == low_placement:
            return True
    return False


def _routing_window_spec(routing, acct_type):
    custom = routing.get("account_windows") if isinstance(routing, dict) else None
    if isinstance(routing, dict) and "account_windows" in routing:
        if not isinstance(custom, dict) or not isinstance(custom.get(acct_type), dict):
            return None
        spec = custom[acct_type]
        if not _route_attr("valid_object", valid_object)(spec, ("required", "optional"), ("source",)):
            return None
        norm_str = _route_attr("_norm_str")
        req = spec.get("required")
        opt = spec.get("optional")
        if (isinstance(req, (list, tuple)) and isinstance(opt, (list, tuple))
                and all(norm_str(k) is not None for k in req) and all(norm_str(k) is not None for k in opt)):
            return tuple(req), tuple(opt)
        return None
    default = _route_attr("DEFAULT_ACCOUNT_WINDOWS", DEFAULT_ACCOUNT_WINDOWS)[acct_type]
    return default["required"], default["optional"]


def _window_storage_key(req_key: str) -> str:
    if type(req_key) is str:
        aliases = _route_attr("_WINDOW_STORAGE_ALIASES", _WINDOW_STORAGE_ALIASES)
        mapped = aliases.get(req_key.strip().lower())
        if mapped is not None:
            return mapped
    return req_key


def _agy_window_value(account, windows, req_key: str):
    if "/" not in req_key:
        return None
    group, win = req_key.rsplit("/", 1)
    if _route_attr("_norm_str")(account.get("group")) != group:
        return None
    win_low = win.lower()
    if win_low in ("5h", "5 hours"):
        return windows.get("5h")
    if win_low in ("weekly", "7d", "7 days"):
        return windows.get("7d")
    return None


def _window_value(account, windows, req_key: str):
    if req_key in _route_attr("STANDARD_ACCOUNT_WINDOW_KEYS", STANDARD_ACCOUNT_WINDOW_KEYS):
        return windows.get(req_key)
    if req_key == "weekly":
        return windows.get("7d")
    if "/" in req_key:
        return _route_attr("_agy_window_value", _agy_window_value)(account, windows, req_key)
    return windows.get(_route_attr("_window_storage_key", _window_storage_key)(req_key))


def _window_allowed(required, optional):
    allowed = set(_route_attr("STANDARD_ACCOUNT_WINDOW_KEYS", STANDARD_ACCOUNT_WINDOW_KEYS))
    storage_key = _route_attr("_window_storage_key", _window_storage_key)
    allowed.update(storage_key(key) for key in required + optional)
    return allowed


def _account_family_for_model(account, model, readings_map):
    lane = _route_attr("_norm_str")(account.get("lane"))
    if lane is not None and isinstance(readings_map, dict) and readings_map.get("valid"):
        lanes_cfg = readings_map.get("lanes")
        lcfg = lanes_cfg.get(lane) if isinstance(lanes_cfg, dict) else None
        if isinstance(lcfg, dict) and "model_families" in lcfg:
            mf = lcfg["model_families"]
            if not isinstance(mf, dict):
                return None
            if model in mf:
                return mf[model]
    return account.get("family")


def _window_spec_for_account(account, routing, readings_map=None):
    paid = account.get("paid")
    routing_win_spec = _route_attr("_routing_window_spec", _routing_window_spec)
    if paid is False:
        lane = _route_attr("_norm_str")(account.get("lane"))
        if lane is None:
            return routing_win_spec(routing, "subscription")
        if isinstance(readings_map, dict) and not readings_map.get("valid"):
            return None
        from .readings import subscription_required_windows

        global_spec = routing_win_spec(routing, "subscription")
        if global_spec is None:
            return None
        windows = account.get("windows")
        req = subscription_required_windows(lane, readings_map=readings_map, windows=windows)
        storage_key = _route_attr("_window_storage_key", _window_storage_key)
        ext_windows = _route_attr("_EXTENDED_SUBSCRIPTION_WINDOWS", _EXTENDED_SUBSCRIPTION_WINDOWS)
        if (isinstance(routing, dict) and "account_windows" in routing
                and (lane == "deepseek"
                     or (req and any(storage_key(key) in ext_windows for key in req)))):
            spec = _route_attr("_lane_subscription_spec", _lane_subscription_spec)(lane, global_spec, readings_map, windows)
            if spec is None or not isinstance(windows, dict) or not windows.keys() <= set(spec[0] + spec[1]):
                return None
            return spec
        return (req, global_spec[1]) if req else None
    return routing_win_spec(routing, "paid") if paid is True else None


def _lane_subscription_spec(lane, global_spec, readings_map, windows=None):
    """Per-lane subscription window spec, or None to fall back to the global spec.

    The lane's required windows must be a non-empty subset of the keys the global subscription spec
    allows; the remaining global keys become optional for the lane.
    """
    norm_str = _route_attr("_norm_str")
    if (norm_str(lane) is None or not isinstance(readings_map, dict) or readings_map.get("valid") is not True
            or type(global_spec) is not tuple or len(global_spec) != 2):
        return None
    from .readings import subscription_required_windows

    req = subscription_required_windows(lane, readings_map, windows=windows)
    g_req, g_opt = global_spec
    if (type(req) is not tuple or not req or any(norm_str(key) is None for key in req)
            or type(g_req) is not tuple or type(g_opt) is not tuple
            or any(norm_str(key) is None for key in g_req + g_opt)):
        return None
    # Only the global subscription keys themselves count, exactly as returned (before any alias
    # normalization); the standard keys (e.g. balance) do not. Repeated keys collapse to one.
    if not set(req).issubset(set(g_req + g_opt)):
        return None
    storage_key = _route_attr("_window_storage_key", _window_storage_key)
    global_keys = tuple(dict.fromkeys(storage_key(key) for key in g_req + g_opt))
    req = tuple(dict.fromkeys(storage_key(key) for key in req))
    return req, tuple(key for key in global_keys if key not in req)


def _lane_subscription_windows(raw, windows, spec):
    """Validate subscription windows against a lane spec; return the kept windows or None (fail closed)."""
    required, optional = spec
    if not isinstance(windows, dict) or not windows:
        return None
    if any(key not in required and key not in optional for key in windows):
        return None
    is_nonneg = _route_attr("_is_nonneg_finite_number")
    if any(not is_nonneg(windows.get(key)) for key in required):
        return None
    kept = {}
    for key, value in windows.items():
        if value is None:
            if key in required:
                return None
            continue
        if not is_nonneg(value):
            return None
        kept[key] = value
    return kept or None


def _exhausted_empty_paid(raw, windows, required):
    return raw.get("paid") is True and raw.get("state") == "exhausted" and not required and type(windows) is dict and not windows


def _remaining_window(account, routing=None, readings_map=None, *, recovering_from_bad_identity=False):
    """Allow-list gate: every required window must be valid finite non-negative; optional windows may be None or valid; unknown keys rejected."""
    if account.get("state") == "unknown":
        return None
    windows = account.get("windows")
    spec = _route_attr("_window_spec_for_account", _window_spec_for_account)(account, routing, readings_map=readings_map)
    if not isinstance(windows, dict) or not windows or spec is None:
        return None
    required, optional = spec
    if (account.get("paid") is True and "balance" in optional
            and _route_attr("_lane_requires_balance", _lane_requires_balance)(account.get("lane"), readings_map)):
        required += ("balance",)
    is_nonneg = _route_attr("_is_nonneg_finite_number")
    # Recovering rows from a previously unusable snapshot must not admit a corrupt observation.
    if recovering_from_bad_identity and account.get("paid") is False and any(
            value is not None and not is_nonneg(value) for value in windows.values()):
        return None
    allowed_wins = _route_attr("_window_allowed", _window_allowed)(required, optional)
    if any(key not in allowed_wins for key in windows):
        return None
    window_value = _route_attr("_window_value", _window_value)
    storage_key = _route_attr("_window_storage_key", _window_storage_key)
    found = []
    for key, required_key in [(key, True) for key in required] + [(key, False) for key in optional]:
        val = window_value(account, windows, key)
        if val is None and not required_key:
            continue
        if not is_nonneg(val):
            return None
        if not required_key and storage_key(key) == "extra_credits":
            continue
        found.append(val)
    return min(found) if found else None


def _lane_requires_balance(lane, readings_map):
    from .readings import _lookup_lane_required_windows

    return "balance" in (_lookup_lane_required_windows(lane, readings_map, paid=True) or ())


def _trusted_group_members(routing, group):
    """Allow-list gate: return authoritative subscription members ONLY from trusted routing config."""
    if not isinstance(routing, dict):
        return None
    norm_str = _route_attr("_norm_str")
    raw_map = routing.get("group_members")
    if norm_str(group) is None or not _route_attr("validate", validate)(raw_map, _route_attr("MEMBERS", MEMBERS)) or group not in raw_map:
        return None
    entry = raw_map[group]
    if isinstance(entry, dict):
        entry = entry.get("accounts")
    if not isinstance(entry, list) or not entry:
        return None
    members = []
    seen = set()
    for item in entry:
        norm = norm_str(item)
        if norm is None or norm in seen:
            return None
        seen.add(norm)
        members.append(norm)
    return tuple(members)


@dataclass(frozen=True)
class AccountReading:
    lane: str
    account: str
    family: str
    group: str
    paid: bool
    state: str
    windows: tuple


@dataclass(frozen=True)
class PaidRegister:
    groups: tuple


def parse_paid_register(routing):
    validate_fn = _route_attr("validate", validate)
    if not validate_fn(routing, _route_attr("_EXTENDED_ROUTING")) or not isinstance(routing.get("paid_accounts"), dict):
        return None
    if not validate_fn(routing["paid_accounts"], _route_attr("PAID_REGISTER", PAID_REGISTER)):
        return None
    if any(group not in routing["groups"] for group in routing["paid_accounts"]):
        return None
    norm_str = _route_attr("_norm_str")
    groups = []
    for group, names in routing["paid_accounts"].items():
        if norm_str(group) is None or not isinstance(names, list) or not names:
            return None
        if any(norm_str(name) is None for name in names) or len(set(names)) != len(names):
            return None
        groups.append((group, tuple(names)))
    return _route_attr("PaidRegister", PaidRegister)(tuple(groups)) if groups else None


def parse_windows_spec(routing):
    validate_fn = _route_attr("validate", validate)
    if not validate_fn(routing, _route_attr("_EXTENDED_ROUTING")):
        return None
    if "account_windows" in routing:
        specs = routing["account_windows"]
        if not validate_fn(specs, _route_attr("WINDOWS", WINDOWS)):
            return None
    win_spec_for = _route_attr("_window_spec_for_account", _window_spec_for_account)
    result = []
    for paid in (False, True):
        spec = win_spec_for({"paid": paid}, routing)
        if spec is None or (not paid and not spec[0]) or len(set(spec[0] + spec[1])) != len(spec[0] + spec[1]):
            return None
        result.append(spec)
    return tuple(result)


def _unknown_subscription_allowed_windows(raw, global_spec, readings_map):
    lane_spec = _route_attr("_lane_subscription_spec", _lane_subscription_spec)(
        raw.get("lane"), global_spec, readings_map, windows=raw.get("windows")
    )
    if lane_spec is not None:
        return lane_spec[0] + lane_spec[1]
    storage_key = _route_attr("_window_storage_key", _window_storage_key)
    return tuple(dict.fromkeys(storage_key(key) for key in global_spec[0] + global_spec[1]))


def _subscription_windows_without_nulls(windows, allowed_keys):
    """Drop missing values and reject unrecognized keys or invalid observations."""
    if type(windows) is not dict:
        return None
    is_nonneg = _route_attr("_is_nonneg_finite_number")
    kept = {}
    for key, value in windows.items():
        if key not in allowed_keys:
            return None
        if value is None:
            continue
        if not is_nonneg(value):
            return None
        kept[key] = value
    return kept


def _is_trusted_local_oauth_lane(lane):
    return (isinstance(lane, Mapping) and lane.get("agent") == "codex"
            and lane.get("key") == "oauth" and lane.get("placement") in ("local", "codex_cloud", "remote-a")
            and lane.get("orca_agent") in (None, "codex"))


def _is_invalid_oauth_lane(lane):
    return (isinstance(lane, Mapping) and lane.get("key") == "oauth"
            and not _route_attr("_is_trusted_local_oauth_lane", _is_trusted_local_oauth_lane)(lane))


def _account_source_matches_lane(trusted_oauth_lane, account):
    oauth_source = _route_attr("_ORCA_OAUTH_ACCOUNT_SOURCE", _ORCA_OAUTH_ACCOUNT_SOURCE)
    is_oauth_row = isinstance(account, Mapping) and account.get("account_source") == oauth_source
    return is_oauth_row if trusted_oauth_lane else not is_oauth_row


def _index_raw_reading_rows(accounts):
    """Map unique valid-identity (lane, account, group) keys to raw rows (None on duplicates)."""
    valid_identity = _route_attr("_valid_reading_identity")
    indexed = {}
    for row in accounts:
        if valid_identity(row):
            rkey = (row["lane"], row["account"], row["group"])
            indexed[rkey] = None if rkey in indexed else row
    return indexed


def _oauth_shadow_lanes(rating_group, members, lane_list, parsed_accounts, raw_rows_by_key):
    if not members or not parsed_accounts:
        return frozenset()
    is_trusted_oauth = _route_attr("_is_trusted_local_oauth_lane", _is_trusted_local_oauth_lane)
    norm_str = _route_attr("_norm_str")
    trusted_oauth_lanes = frozenset(
        lane_name
        for lane in lane_list
        if is_trusted_oauth(lane)
        and lane.get("status") == "live"
        and (lane_name := norm_str(lane.get("account_lane", lane.get("agent")))) is not None
    )
    if not trusted_oauth_lanes:
        return frozenset()
    oauth_source = _route_attr("_ORCA_OAUTH_ACCOUNT_SOURCE", _ORCA_OAUTH_ACCOUNT_SOURCE)
    member_set = frozenset(members)
    active = set()
    for item in parsed_accounts:
        if (item.group == rating_group and item.paid is False
                and item.account in member_set and item.lane in trusted_oauth_lanes):
            raw = raw_rows_by_key.get((item.lane, item.account, item.group))
            if raw is not None and raw.get("account_source") == oauth_source:
                active.add(item.lane)
    return frozenset(active)


def _is_oauth_shadow_row(row, rating_group, member_set, invalid_accounts, active_lanes):
    return (bool(active_lanes) and _route_attr("_valid_reading_identity")(row)
            and row.get("group") == rating_group and row.get("paid") is False
            and "account_source" not in row and row.get("lane") in active_lanes
            and row.get("account") not in member_set and row.get("account") not in invalid_accounts)


def _paid_gate_blocked(
    paid_item, parsed_accounts, unread_rows, rating_group,
    routing, paid_register, windows_spec, readings_map,
    lane_list, invalid_accounts, raw_rows_by_key,
):
    members = _route_attr("_trusted_group_members", _trusted_group_members)(routing, rating_group)
    active_lanes = _route_attr("_oauth_shadow_lanes", _oauth_shadow_lanes)(
        rating_group, members, lane_list, parsed_accounts, raw_rows_by_key
    )
    if active_lanes:
        is_shadow = _route_attr("_is_oauth_shadow_row", _is_oauth_shadow_row)
        member_set = frozenset(members)
        eff_unread = tuple(
            row for row in unread_rows
            if not is_shadow(row, rating_group, member_set, invalid_accounts, active_lanes)
        )
        eff_accounts = tuple(
            item for item in parsed_accounts
            if not ((raw := raw_rows_by_key.get((item.lane, item.account, item.group))) is not None
                    and is_shadow(raw, rating_group, member_set, invalid_accounts, active_lanes))
        )
    else:
        eff_accounts, eff_unread = parsed_accounts, unread_rows
    may_unread = _route_attr("_may_be_unread_subscription")
    paid_gate = _route_attr("may_choose_paid", may_choose_paid)
    return (
        any(may_unread(row, rating_group) for row in eff_unread)
        or not paid_gate(
            paid_item, eff_accounts, members, paid_register, windows_spec,
            routing.get("groups"), readings_map=readings_map,
        )
    )


def _schema_view(raw, routing, readings_map):
    """Row as checked by the ACCOUNT schema: lane-allowed None windows and valid account_source are dropped, everything else as-is."""
    if not isinstance(raw, dict):
        return raw
    view = raw
    oauth_source = _route_attr("_ORCA_OAUTH_ACCOUNT_SOURCE", _ORCA_OAUTH_ACCOUNT_SOURCE)
    if "account_source" in view and view["account_source"] == oauth_source:
        view = {key: value for key, value in view.items() if key != "account_source"}
    if view.get("paid") is not False or not isinstance(view.get("windows"), dict):
        return view
    global_spec = _route_attr("_window_spec_for_account", _window_spec_for_account)({"paid": False}, routing)
    if global_spec is None:
        return view
    if view.get("state") == "unknown":
        droppable = _route_attr("_unknown_subscription_allowed_windows", _unknown_subscription_allowed_windows)(
            view, global_spec, readings_map
        )
    else:
        lane_spec = _route_attr("_lane_subscription_spec", _lane_subscription_spec)(
            view.get("lane"), global_spec, readings_map, windows=view.get("windows")
        )
        if lane_spec is None:
            return view
        droppable = lane_spec[1]
    kept = {key: value for key, value in view["windows"].items() if value is not None or key not in droppable}
    return dict(view, windows=kept)


def parse_accounts(raw_list, routing, lanes_cfg=None, now=None, readings_map=None):
    validate_fn = _route_attr("validate", validate)
    schema_view = _route_attr("_schema_view", _schema_view)
    account_schema = _route_attr("ACCOUNT", ACCOUNT)
    if (not isinstance(raw_list, list) or not raw_list
            or not validate_fn([schema_view(raw, routing, readings_map) for raw in raw_list],
                               {"type": "list", "item": account_schema, "unique": True, "min": 1})
            or not _route_attr("_valid_lanes_config")(lanes_cfg)):
        return None
    now_dt = _route_attr("_time")(now) if now is not None else None
    if now is not None and now_dt is None:
        return None
    specs = _route_attr("parse_windows_spec", parse_windows_spec)(routing)
    lanes = lanes_cfg.get("lanes") if isinstance(lanes_cfg, dict) else None
    groups = routing.get("groups") if isinstance(routing, dict) else None
    if (specs is None or not isinstance(raw_list, list) or not raw_list
            or not isinstance(lanes, list) or not lanes
            or not validate_fn(groups, _route_attr("GROUPS", GROUPS)) or not groups):
        return None
    norm_str = _route_attr("_norm_str")
    valid_family = _route_attr("_valid_family")
    if any(norm_str(group) is None or not isinstance(families, list) or not families
           or any(not valid_family(family) for family in families)
           or len(set(families)) != len(families) for group, families in groups.items()):
        return None
    account_lanes = {entry.get("account_lane", entry.get("agent")) for entry in lanes
                     if isinstance(entry, dict) and norm_str(entry.get("account_lane", entry.get("agent"))) is not None}
    is_exact_bool = _route_attr("_is_exact_bool")
    lane_sub_spec = _route_attr("_lane_subscription_spec", _lane_subscription_spec)
    reading_identity_bad = _route_attr("_reading_identity_bad")
    unk_sub_allowed = _route_attr("_unknown_subscription_allowed_windows", _unknown_subscription_allowed_windows)
    sub_without_nulls = _route_attr("_subscription_windows_without_nulls", _subscription_windows_without_nulls)
    lane_sub_windows = _route_attr("_lane_subscription_windows", _lane_subscription_windows)
    exhausted_empty = _route_attr("_exhausted_empty_paid", _exhausted_empty_paid)
    win_allowed = _route_attr("_window_allowed", _window_allowed)
    is_nonneg = _route_attr("_is_nonneg_finite_number")
    win_value = _route_attr("_window_value", _window_value)
    reset_stale = _route_attr("_reading_reset_stale")
    reading_cls = _route_attr("AccountReading", AccountReading)
    readings = []
    for raw in raw_list:
        windows = raw.get("windows") if isinstance(raw, dict) else None
        required, optional = specs[raw["paid"]] if isinstance(raw, dict) and is_exact_bool(raw.get("paid")) else ((), ())
        lane_spec = (lane_sub_spec(raw.get("lane"), specs[False], readings_map, windows=windows)
                     if isinstance(raw, dict) and raw.get("paid") is False else None)
        if (not validate_fn(schema_view(raw, routing, readings_map), account_schema) or reading_identity_bad(raw)
                or raw["lane"] not in account_lanes or raw.get("family") not in groups.get(raw["group"], ())
                or not valid_family(raw.get("family")) or not is_exact_bool(raw.get("paid"))
                or raw.get("state") not in ("enough", "exhausted", "unknown")):
            return None
        if raw["paid"] is False and raw["state"] == "unknown":
            allowed_keys = unk_sub_allowed(raw, specs[False], readings_map)
            kept = sub_without_nulls(windows, allowed_keys)
            if kept is None:
                return None
        elif lane_spec is not None:
            kept = lane_sub_windows(raw, windows, lane_spec)
            if kept is None:
                return None
        elif exhausted_empty(raw, windows, required):
            kept = {}
        elif (not isinstance(windows, dict) or not windows
                or any(key not in win_allowed(required, optional) for key in windows)
                or any(not is_nonneg(win_value(raw, windows, key)) for key in required)
                or any(not is_nonneg(value) for value in windows.values())):
            return None
        else:
            kept = windows
        eff_state = "unknown" if now_dt is not None and reset_stale(raw, now_dt) else raw["state"]
        if not kept and eff_state != "exhausted" and not (raw["paid"] is False and eff_state == "unknown"):
            return None
        readings.append(reading_cls(raw["lane"], raw["account"], raw["family"], raw["group"],
                                    raw["paid"], eff_state, tuple(sorted(kept.items()))))
    valid, invalid = _route_attr("_reading_violations")(raw_list)
    if not valid or invalid:
        return None
    return tuple(readings)


def _parse_accounts_by_row(rows, invalid_accounts, routing, lanes_cfg, now, readings_map):
    """Return (readings, unreadable rows): a row parse_accounts refuses is left out, not the others."""
    parser = _route_attr("parse_accounts", parse_accounts)
    parsed = parser(rows, routing, lanes_cfg, now=now, readings_map=readings_map)
    if parsed is not None:
        return parsed, ()
    readings, unread = [], []
    for row in rows:
        single = parser([row], routing, lanes_cfg, now=now, readings_map=readings_map)
        if single is None or row["account"] in invalid_accounts:
            unread.append(row)
        else:
            readings.extend(single)
    return tuple(readings), tuple(unread)


@dataclass(frozen=True)
class RepoPolicy:
    repos: tuple
    denied_placements: tuple = ()
    repo_provenance: tuple = ()


@dataclass(frozen=True)
class StageRegister:
    stages: tuple


@dataclass(frozen=True)
class NodeEgressFacts:
    repo: str
    stage: str
    repo_class: str
    task_local_only: bool
    no_model_read: tuple


def parse_repo_policy(policy, legacy_policy=None):
    valid_repo = _route_attr("_valid_repo_policy_schema", _valid_repo_policy_schema)
    valid_legacy = _route_attr("_valid_legacy_policy_schema", _valid_legacy_policy_schema)
    if not valid_repo(policy) or (legacy_policy is not None and not valid_legacy(legacy_policy)):
        return None
    embedded = policy.get("legacy_policy")
    if legacy_policy is not None and "legacy_policy" in policy and legacy_policy != embedded:
        return None
    legacy = legacy_policy if legacy_policy is not None else embedded
    merged = _route_attr("merge_repo_policies", merge_repo_policies)(policy, legacy)
    if merged is None:
        return None
    norm_str = _route_attr("_norm_str")
    allows_egress = _route_attr("_entry_explicitly_allows_egress", _entry_explicitly_allows_egress)
    denied_for = _route_attr("policy_denied_placements", policy_denied_placements)
    repos = []
    denied = []
    for name, entry in merged["repos"].items():
        if norm_str(name) is None:
            return None
        repos.append((name, not allows_egress(entry)))
        denied_for_repo = denied_for(name, merged, legacy)
        if denied_for_repo:
            denied.append((name, tuple(sorted(denied_for_repo))))
    raw_prov = merged.get(_route_attr("REPO_PROVENANCE_KEY", REPO_PROVENANCE_KEY))
    provenance = (
        tuple(sorted((name, tag) for name, tag in raw_prov.items()
                     if norm_str(name) is not None and type(tag) is str))
        if isinstance(raw_prov, dict)
        else ()
    )
    return _route_attr("RepoPolicy", RepoPolicy)(tuple(sorted(repos)), tuple(sorted(denied)), provenance)


def _denied_placements_for_repo(effective_policy, repo, limits):
    name = _route_attr("_norm_str")(repo)
    if effective_policy is None or name is None:
        return frozenset()
    hosts_absent = _route_attr("HOSTS_ABSENT", HOSTS_ABSENT)
    hosts = limits.get("hosts", hosts_absent) if isinstance(limits, Mapping) else hosts_absent
    return _route_attr("deny_whole_hosts", deny_whole_hosts)(dict(effective_policy.denied_placements).get(name, ()), hosts)


def parse_stage_register(lanes):
    if (not _route_attr("validate", validate)(lanes, _route_attr("_STAGE_CONFIG"))
            or _route_attr("_has_duplicate_lane_ids")(lanes)):
        return None
    indexed = _route_attr("_index_stage_register")(lanes.get("stages"))
    if not indexed:
        return None
    return _route_attr("StageRegister", StageRegister)(
        tuple((name, entry["placement_constraint"]) for name, entry in indexed.items())
    )


def parse_node_egress(node, lanes):
    validate_fn = _route_attr("validate", validate)
    if (not validate_fn(node, _route_attr("_EXTENDED_NODE"))
            or not validate_fn(lanes, _route_attr("_STAGE_CONFIG"))
            or _route_attr("_has_duplicate_lane_ids")(lanes)):
        return None
    data = node.get("data")
    if not isinstance(data, dict) or data.get("no_model_read") != []:
        return None
    norm_str = _route_attr("_norm_str")
    repo = norm_str(node.get("repo"))
    if repo is None:
        return None
    for field in ("remote_repo", "target_repo"):
        value = node.get(field)
        if value is not None and value != "" and norm_str(value) != repo:
            return None
    if "data_level" in node and node["data_level"] != "normal":
        return None
    if "host_verify" in (node.get("work_kinds") or ()):
        return None
    if data.get("repo_class") != "normal" or data.get("task_local_only") is not False:
        return None
    error, _ = _route_attr("_resolve_stage_constraint")(node, lanes)
    if error is not None:
        return None
    stage = node.get("stage")
    if isinstance(stage, dict):
        stage = stage.get("name")
    elif stage is None:
        stage = node["stages"][0]["name"]
    return _route_attr("NodeEgressFacts", NodeEgressFacts)(repo, stage, "normal", False, ())


def _unknown_subscription_reading(item):
    return item.paid is False and item.state == "unknown"


def may_choose_paid(account, accounts, members, paid_register, windows_spec, groups, readings_map=None):
    reading_cls = _route_attr("AccountReading", AccountReading)
    paid_reg_cls = _route_attr("PaidRegister", PaidRegister)
    norm_str = _route_attr("_norm_str")
    if (type(account) is not reading_cls or type(accounts) is not tuple
            or not accounts or any(type(item) is not reading_cls for item in accounts)
            or type(members) is not tuple or not members or any(norm_str(name) is None for name in members)
            or len(set(members)) != len(members)
            or type(paid_register) is not paid_reg_cls or type(windows_spec) is not tuple or len(windows_spec) != 2):
        return False
    valid_family = _route_attr("_valid_family")
    is_exact_bool = _route_attr("_is_exact_bool")
    exhausted_empty = _route_attr("_exhausted_empty_reading", _exhausted_empty_reading)
    unk_sub_reading = _route_attr("_unknown_subscription_reading", _unknown_subscription_reading)
    is_nonneg = _route_attr("_is_nonneg_finite_number")
    if any(norm_str(item.lane) is None or norm_str(item.account) is None
           or norm_str(item.group) is None or not valid_family(item.family)
           or not is_exact_bool(item.paid) or item.state not in ("enough", "exhausted", "unknown")
           or type(item.windows) is not tuple
           or (not item.windows and not exhausted_empty(item, windows_spec)
               and not unk_sub_reading(item))
           or any(type(window) is not tuple or len(window) != 2
                  or norm_str(window[0]) is None or not is_nonneg(window[1]) for window in item.windows)
           for item in (account,) + accounts):
        return False
    if (type(paid_register.groups) is not tuple
            or any(type(entry) is not tuple or len(entry) != 2 or norm_str(entry[0]) is None
                   or type(entry[1]) is not tuple or not entry[1] or any(norm_str(name) is None for name in entry[1])
                   for entry in paid_register.groups)):
        return False
    if any(type(spec) is not tuple or len(spec) != 2
           or any(type(part) is not tuple or any(norm_str(name) is None for name in part)
                  for part in spec) for spec in windows_spec):
        return False
    if account.lane == "deepseek" or account.family == "deepseek":
        return False
    if _route_attr("_lane_requires_balance", _lane_requires_balance)(account.lane, readings_map) and "balance" not in dict(account.windows):
        return False
    lane_sub_spec = _route_attr("_lane_subscription_spec", _lane_subscription_spec)
    for item in accounts:
        if not item.windows or item.group != account.group or (item.paid and item != account):
            continue
        lane_spec = (
            lane_sub_spec(item.lane, windows_spec[False], readings_map, windows=dict(item.windows))
            if item.paid is False else None
        )
        required, optional = lane_spec if lane_spec is not None else windows_spec[item.paid]
        names = tuple(name for name, _ in item.windows)
        if (len(set(names)) != len(names)
                or (not unk_sub_reading(item) and not set(required).issubset(names))
                or any(name not in required + optional for name in names)):
            return False
    valid, invalid = _route_attr("_reading_violations")(
        [{"lane": item.lane, "account": item.account, "group": item.group, "paid": item.paid} for item in accounts]
    )
    if not valid or invalid:
        return False
    if (not _route_attr("validate", validate)(groups, _route_attr("GROUPS", GROUPS)) or account.group not in groups
            or any(item.family not in groups[account.group] for item in accounts if item.group == account.group)):
        return False
    if account not in accounts or account.paid is not True or account.state != "enough":
        return False
    if not account.windows or min(value for _, value in account.windows) <= 0:
        return False
    registered = dict(paid_register.groups).get(account.group, ())
    if account.account not in registered:
        return False
    subscriptions = [item for item in accounts if item.group == account.group and item.paid is False]
    fallback_groups = _route_attr("_PAID_UNKNOWN_FALLBACK_GROUPS", _PAID_UNKNOWN_FALLBACK_GROUPS)
    unavailable_states = ("exhausted", "unknown") if account.group in fallback_groups else ("exhausted",)
    return (set(members) == {item.account for item in subscriptions}
            and all(item.state in unavailable_states for item in subscriptions))


def _exhausted_empty_reading(item, windows_spec):
    spec = windows_spec[True] if type(windows_spec) is tuple and len(windows_spec) == 2 else None
    return (item.paid is True and item.state == "exhausted" and type(spec) is tuple and len(spec) == 2
            and spec[0] == ())


def may_egress(node, policy, stages):
    if (type(node) is not _route_attr("NodeEgressFacts", NodeEgressFacts)
            or type(policy) is not _route_attr("RepoPolicy", RepoPolicy)
            or type(stages) is not _route_attr("StageRegister", StageRegister)):
        return False
    norm_str = _route_attr("_norm_str")
    if (norm_str(node.repo) is None or norm_str(node.stage) is None
            or node.repo_class != "normal" or node.task_local_only is not False or node.no_model_read != ()):
        return False
    is_exact_bool = _route_attr("_is_exact_bool")
    validate_constraint = _route_attr("_validate_constraint_value")
    if (type(policy.repos) is not tuple or type(stages.stages) is not tuple
            or any(type(entry) is not tuple or len(entry) != 2 or norm_str(entry[0]) is None
                   or not is_exact_bool(entry[1]) for entry in policy.repos)
            or any(type(entry) is not tuple or len(entry) != 2 or norm_str(entry[0]) is None
                   or validate_constraint(entry[1])[0] is not None for entry in stages.stages)):
        return False
    repos = dict(policy.repos)
    registered_stages = dict(stages.stages)
    if len(repos) != len(policy.repos) or len(registered_stages) != len(stages.stages):
        return False
    constraint = registered_stages.get(node.stage)
    return (repos.get(node.repo) is False and constraint is not None and constraint not in ("local_only", "host:local"))


def _key_allow_match(allowed_list, key, account_name, model):
    norm_str = _route_attr("_norm_str")
    if norm_str(key) is None or key == "none" or account_name is None or norm_str(model) is None:
        return None
    if not all(isinstance(entry, dict) for entry in allowed_list):
        return None
    matches = [entry for entry in allowed_list if entry.get("key") == key and entry.get("account") == account_name
               and entry.get("model") == model]
    return matches[0] if len(matches) == 1 else None


def _key_allowed(allowed_list, key, account_name, model):
    match = _route_attr("_key_allow_match", _key_allow_match)(allowed_list, key, account_name, model)
    return match is not None and match.get("allowed") is True


def _key_exclusion_reason(match):
    if (match is not None and match.get("allowed") is False and type(match.get("why")) is str
            and match.get("why") == "not_in_catalog"):
        return "model_not_in_catalog"
    return "key_not_allowed"


def _paid_lane_launch_model(lane, model, disabled_models):
    """Lane launch_model usable for a paid account, or None when absent or failing lane validation."""
    if not isinstance(lane, Mapping) or "launch_model" not in lane:
        return None
    value = lane.get("launch_model")
    if (type(value) is not str
            or not _route_attr("valid_launch_model", valid_launch_model)(value, model)
            or not _route_attr("_has_provider_prefix")(value)
            or _route_attr("_launch_model_banned")(value, disabled_models)):
        return None
    return value


def _paid_allow_matches(family, model, quota_group, paid_allow):
    if not isinstance(paid_allow, list):
        return False
    norm_str = _route_attr("_norm_str")
    model_str = norm_str(model)
    quota = norm_str(quota_group)
    if model_str is None or quota is None or not _route_attr("_valid_family")(family):
        return False
    if family == "deepseek" or _route_attr("infer_family_from_model", infer_family_from_model)(model_str) == "deepseek":
        return False
    for entry in paid_allow:
        if not isinstance(entry, dict):
            continue
        entry_family = norm_str(entry.get("family"))
        entry_group = norm_str(entry.get("quota_group"))
        prefix = norm_str(entry.get("model_prefix"))
        if entry_family is None or entry_group is None or prefix is None:
            continue
        if entry_family == family and entry_group == quota and model_str.startswith(prefix):
            return True
    return False


def _invalid_lanes_excluded(lanes_cfg):
    """Collect offending lane/stage identifiers when lanes_cfg fails schema.LANES."""
    row = _route_attr("_row")
    if not isinstance(lanes_cfg, dict):
        return [row("lanes", "invalid_lanes_config")]
    norm_str = _route_attr("_norm_str")
    validate_fn = _route_attr("validate", validate)
    validate_constraint = _route_attr("_validate_constraint_value")
    lane_schema = _route_attr("_LANE")
    stage_schema = _route_attr("STAGE", STAGE)
    out = []
    for key, item_schema, id_field in (("lanes", lane_schema, "id"), ("stages", stage_schema, "name")):
        items = lanes_cfg.get(key)
        if not isinstance(items, list) or not items:
            out.append(row(key, "invalid_lanes_config"))
            continue
        seen, seen_ids = [], set()
        for idx, item in enumerate(items):
            item_id = norm_str(item.get(id_field)) if isinstance(item, dict) else None
            bad_stage = (key == "stages" and isinstance(item, dict)
                         and validate_constraint(item.get("placement_constraint"))[0] is not None)
            if not validate_fn(item, item_schema) or item in seen or (item_id is not None and item_id in seen_ids) or bad_stage:
                out.append(row(item_id or f"{key}[{idx}]", "invalid_lanes_config"))
            if item_id is not None:
                seen_ids.add(item_id)
            seen.append(item)
    out.extend(row(f"lanes.{key}", "invalid_lanes_config") for key in sorted(set(lanes_cfg) - {"stages", "lanes"}, key=str))
    return _route_attr("_dedupe_excluded")(out) or [row("lanes", "invalid_lanes_config")]


def _repo_egress(repo, config_dir, *, repo_policy=_UNSET):
    name = _route_attr("_norm_str")(repo)
    raw = _route_attr("load_repo_policy", load_repo_policy)(config_dir=config_dir) if repo_policy is _UNSET else repo_policy
    policy = _route_attr("parse_repo_policy", parse_repo_policy)(raw)
    return name, name is not None and policy is not None and dict(policy.repos).get(name) is False


def _repo_denied_placements(repo, config_dir, *, repo_policy=_UNSET):
    raw = _route_attr("load_repo_policy", load_repo_policy)(config_dir=config_dir) if repo_policy is _UNSET else repo_policy
    cfg_err_cls = _route_attr("ConfigFileError", ConfigFileError)
    path_cls = _route_attr("Path", Path)
    try:
        limits = _route_attr("read_config_object", read_config_object)(path_cls(config_dir) / "limits.json")
    except cfg_err_cls as exc:
        # An unreadable file may hold a hosts map: treat it like a map of a wrong form.
        limits = {} if exc.kind == "missing" else {"hosts": None}
    return _route_attr("_denied_placements_for_repo", _denied_placements_for_repo)(
        _route_attr("parse_repo_policy", parse_repo_policy)(raw), repo, limits
    )


def preflight_lanes_config(config_dir, *, repo=None, catalog_path=None, placement_constraint=None, data_level=None, repo_policy=_UNSET):
    """Read-only startup check of lanes, rated catalog models, live status, and repo policy."""
    cfg_dir = _route_attr("Path", Path)(config_dir)
    no_model_level = _route_attr("NO_MODEL_LEVEL", NO_MODEL_LEVEL)
    no_model_reason = _route_attr("DATA_LEVEL_NO_MODEL_REASON", DATA_LEVEL_NO_MODEL_REASON)
    if data_level == no_model_level:
        return no_model_reason
    load_policy = _route_attr("load_repo_policy", load_repo_policy)
    loaded_policy = (load_policy(config_dir=cfg_dir) if (repo is not None and repo_policy is _UNSET) else repo_policy)
    if repo is not None and _route_attr("policy_repo_is_phi", policy_repo_is_phi)(repo, None if loaded_policy is _UNSET else loaded_policy):
        return no_model_reason
    read_cfg = _route_attr("read_config_object", read_config_object)
    cfg_err_cls = _route_attr("ConfigFileError", ConfigFileError)
    try:
        lanes_doc = read_cfg(cfg_dir / "lanes.json")
    except cfg_err_cls as exc:
        if exc.kind != "missing":
            return f"invalid_lanes_config: {exc}"
        lanes_doc = None
    if lanes_doc is not None and not (
        _route_attr("_valid_lanes_config")(lanes_doc)
        and _route_attr("parse_stage_register", parse_stage_register)(lanes_doc) is not None
    ):
        bad = ", ".join(item["cand"] for item in _route_attr("_invalid_lanes_excluded", _invalid_lanes_excluded)(lanes_doc))
        return f"invalid_lanes_config ({bad})"
    repo_egress = _route_attr("_repo_egress", _repo_egress)
    repo_denied = _route_attr("_repo_denied_placements", _repo_denied_placements)
    denied_reason = _route_attr("PLACEMENT_DENIED_BY_POLICY_REASON", PLACEMENT_DENIED_BY_POLICY_REASON)
    if placement_constraint is not None:
        rc_err, parsed = _route_attr("parse_run_placement_constraint")(placement_constraint)
        if rc_err is not None:
            return f"{rc_err} ({placement_constraint!r})"
        if parsed[0] != "any":
            if lanes_doc is None:
                return f"unknown_placement_constraint ({placement_constraint})"
            res_err, matched = _route_attr("_resolve_run_constraint_lanes")(parsed, lanes_doc.get("lanes"))
            if res_err is not None:
                return f"{res_err} ({placement_constraint})"
            if data_level == "local_only" and not any(lane.get("placement") == "local" for lane in matched):
                cands = ", ".join(f"{lane['id']}: data_level_local_only" for lane in matched)
                return f"data_level_local_only ({cands})"
            if repo is not None and not any(lane.get("placement") == "local" for lane in matched):
                _repo_name, allows_egress = repo_egress(repo, cfg_dir, repo_policy=loaded_policy)
                if allows_egress:
                    denied = repo_denied(repo, cfg_dir, repo_policy=loaded_policy)
                    if denied and all(lane.get("placement") in denied for lane in matched):
                        cands = ", ".join(f"{lane['id']}: {denied_reason}" for lane in matched)
                        return f"{denied_reason} ({cands})"
            dt_cls = _route_attr("datetime", datetime)
            tz_cls = _route_attr("timezone", timezone)
            now_dt = dt_cls.now(tz_cls.utc)
            lane_paused = _route_attr("_lane_paused")
            lane_not_live = _route_attr("_lane_not_live")
            live_matched = [lane for lane in matched if not lane_paused(lane, now_dt) and not lane_not_live(lane)]
            if not live_matched:
                reasons = [
                    f"{lane['id']}: {'lane_paused' if lane_paused(lane, now_dt) else ('lane_forbidden' if lane.get('status') == 'forbidden' else 'lane_not_live')}"
                    for lane in matched]
                return f"no_legal_candidate ({', '.join(reasons)})"
            if repo is not None and not any(lane.get("placement") == "local" for lane in live_matched):
                _repo_name, allows_egress = repo_egress(repo, cfg_dir, repo_policy=loaded_policy)
                if not allows_egress:
                    cands = ", ".join(f"{lane['id']}: local_only" for lane in live_matched)
                    return f"no_legal_candidate ({cands})"
    try:
        routing_doc = read_cfg(cfg_dir / "routing.json")
    except cfg_err_cls as exc:
        return None if exc.kind == "missing" else f"invalid_routing_config: {exc}"
    _, ban_err = _route_attr("parse_native_cloud_local_ban")(routing_doc, default_when_missing=True)
    if ban_err is not None:
        return ban_err
    if invalid := _route_attr("_invalid_launch_models")(routing_doc):
        return f"invalid_launch_model ({', '.join(invalid)})"
    if unqualified := _route_attr("_unqualified_launch_models")(routing_doc, lanes_doc):
        return f"launch_model_unqualified ({', '.join(unqualified)})"
    catalog_err = _route_attr("validate_routing_catalog", validate_routing_catalog)(routing_doc, catalog_path=catalog_path)
    if catalog_err is not None:
        return catalog_err
    ratings = routing_doc.get("ratings") or []
    if lanes_doc is None or not ratings:
        return None
    norm_str = _route_attr("_norm_str")
    is_group_lm = _route_attr("is_group_launch_model", is_group_launch_model)
    infer_family = _route_attr("infer_family_from_model", infer_family_from_model)
    lanes_list = lanes_doc.get("lanes") or []
    not_live, rated_live, seen_live = [], [], set()
    for idx, rating in enumerate(ratings):
        if not isinstance(rating, dict):
            continue
        agent = norm_str(rating.get("agent"))
        matching = [lane for lane in lanes_list if norm_str(lane.get("agent")) == agent] if agent else []
        if rating.get("family") == "deepseek":
            matching = [lane for lane in matching if lane.get("account_lane", agent) == "deepseek"]
            # The public pool has neither registered accounts nor a dedicated lane.
            if (not matching and routing_doc.get("group_members") == {}
                    and is_group_lm(rating.get("launch_model"))
                    and infer_family(rating.get("model")) == "deepseek"):
                continue
        live_matching = [lane for lane in matching if lane.get("status") == "live"]
        if not live_matching:
            if matching:
                not_live.extend(f"{lane['id']}:{lane['status']}" for lane in matching)
            else:
                not_live.append(norm_str(rating.get("id")) or agent or f"ratings[{idx}]")
            continue
        for lane in live_matching:
            if lane["id"] not in seen_live:
                seen_live.add(lane["id"])
                rated_live.append(lane)
    if not_live:
        return f"rated_lane_not_live ({', '.join(dict.fromkeys(not_live))})"
    if repo is not None:
        repo_name, allows_egress = repo_egress(repo, cfg_dir, repo_policy=loaded_policy)
        if not allows_egress and rated_live and not any(lane.get("placement") == "local" for lane in rated_live):
            non_local = ", ".join(lane["id"] for lane in rated_live)
            return f"repo_local_only_no_local_lane ({repo_name or repo}: {non_local})"
        if allows_egress and rated_live:
            denied = repo_denied(repo, cfg_dir, repo_policy=loaded_policy)
            if denied and all(lane.get("placement") != "local" and lane.get("placement") in denied for lane in rated_live):
                cands = ", ".join(f"{lane['id']}: {denied_reason}" for lane in rated_live)
                return f"{denied_reason} ({cands})"
    return None


_ORIG_ATTRS.update(globals())
