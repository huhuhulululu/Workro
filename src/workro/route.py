"""Deterministic capability, placement, account routing."""

from collections.abc import Mapping
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import fnmatch
from itertools import combinations
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
from . import local_disk
from .model_lineage import infer_family_from_model
from .policy import (ConfigFileError, DATA_LEVEL_NO_MODEL_REASON, HOSTS_ABSENT, INVALID_DATA_LEVEL_REASON, NO_MODEL_LEVEL,
                     PLACEMENT_DENIED_BY_POLICY_REASON, REPO_PROVENANCE_KEY, _entry_explicitly_allows_egress, _is_phi_token,
                     _valid_legacy_policy_schema, _valid_repo_policy_schema, default_catalog_path, deny_whole_hosts,
                     load_json_config, load_repo_policy, merge_repo_policies, policy_denied_placements,
                     policy_repo_is_phi, read_config_object, read_optional_config_object, resolve_config_dir,
                     validate_routing_catalog)
from .scheduler import _resolve_claimed_and_model
from .types import (STANDARD_ACCOUNT_WINDOW_KEYS, VALID_FAMILIES, blocked, group_launch_model_matches,
                    is_group_launch_model, parse_qualified_launch_model, strict_reading_token, valid_launch_model)
from .readings import (REMOTE_LOAD_HOST, _finite_remote_load_number, parse_local_load_limits,
                       parse_placement_exec_hosts, parse_remote_load_limits, restrict_lane_accounts)
from .schema import (valid_object, validate, ALLOWED_WORK_KINDS, NATIVE_CLOUD_LOCAL_BAN, WORK_KINDS,
                     GROUPS, MEMBERS, PAID_REGISTER, WINDOWS, ACCOUNT, LANE, LANES,
                     STAGE, ROUTING, RATING, RISK_EFFORT, NODE, STAGE_CONFIG, REPO_POLICY,
                     LEGACY_POLICY, EFFORT, INTEGER, TEXT, unique_object)

NATIVE_CLOUD_LOCAL_BAN_REASON = "native_cloud_local_ban"
INVALID_NATIVE_CLOUD_LOCAL_BAN_REASON = "invalid_native_cloud_local_ban"
DEFAULT_NATIVE_CLOUD_LOCAL_BAN_CONFIG = {
    agent: ["implement", "review", "diagnose"] for agent in ("claude", "cursor", "agy")
}
DEFAULT_NATIVE_CLOUD_LOCAL_BAN = {
    agent: frozenset(roles) for agent, roles in DEFAULT_NATIVE_CLOUD_LOCAL_BAN_CONFIG.items()
}
_NATIVE_CLOUD_BAN_AGENTS = frozenset({"claude", "cursor", "agy", "codex", "grok"})


def normalize_agent_for_local_ban(agent):
    if type(agent) is not str or not agent or agent != agent.strip():
        return None
    low = agent.lower()
    return "agy" if low == "antigravity" else low


def parse_native_cloud_local_ban(routing, *, default_when_missing=True):
    if not isinstance(routing, Mapping):
        return None, INVALID_NATIVE_CLOUD_LOCAL_BAN_REASON
    if "native_cloud_local_ban" not in routing:
        if default_when_missing:
            return dict(DEFAULT_NATIVE_CLOUD_LOCAL_BAN), None
        return {}, None
    raw = routing["native_cloud_local_ban"]
    if not validate(raw, NATIVE_CLOUD_LOCAL_BAN):
        return None, INVALID_NATIVE_CLOUD_LOCAL_BAN_REASON
    parsed = {}
    for raw_agent, raw_roles in raw.items():
        norm_agent = normalize_agent_for_local_ban(raw_agent)
        if norm_agent not in _NATIVE_CLOUD_BAN_AGENTS or norm_agent in parsed:
            return None, INVALID_NATIVE_CLOUD_LOCAL_BAN_REASON
        parsed[norm_agent] = frozenset(raw_roles)
    return parsed, None


def local_native_cloud_necessity_allowed(*, verified_local_only, trusted_host_verify):
    return bool(verified_local_only or trusted_host_verify)


def native_cloud_local_ban_applies(
    ban_map,
    *,
    placement,
    node_type,
    declared_agent,
    resolved_orca_agent=None,
    verified_local_only=False,
    trusted_host_verify=False,
):
    if not ban_map or placement != "local":
        return False
    if local_native_cloud_necessity_allowed(
        verified_local_only=verified_local_only,
        trusted_host_verify=trusted_host_verify,
    ):
        return False
    for raw_agent in (declared_agent, resolved_orca_agent):
        norm = normalize_agent_for_local_ban(raw_agent)
        if norm is not None and node_type in ban_map.get(norm, ()):
            return True
    return False

ALLOWED_RISKS = frozenset(RISK_EFFORT["keys"])
COMPLEXITY_CLASSES = ("S", "M", "L")
COMPLEXITY_ORDER = {"S": 0, "M": 1, "L": 2}
_CLASS_BY_ORDER = {0: "S", 1: "M", 2: "L"}
_ROUTE_RISK_TO_EFFORT = {
    "small": "small",
    "low": "small",
    "normal": "normal",
    "medium": "normal",
    "high": "high",
}
LANE_INFLIGHT_CAP_KEY = "max_inflight_dispatches_by_lane"
PLACEMENT_INFLIGHT_CAP_KEY = "max_inflight_dispatches_by_placement"
PLANE_CAP_KEY = "plane_caps"
PLANES = frozenset({"cloud", "remote", "vm", "local"})
REQUIRED_PLANES = frozenset({"local", "remote", "vm"})
PURE_VENDOR_CLOUD_PLACEMENTS = frozenset({"cursor_cloud", "claude_cloud", "agy_native_cloud", "codex_cloud"})
_LIMIT_MAP_WRAPPER_KEYS = frozenset({"value", "source", "trial_until"})

def _clean_cap_string(value):
    return (isinstance(value, str) and bool(value) and value == value.strip()
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))

def _valid_cap_wrapper(raw):
    return (raw.keys() <= _LIMIT_MAP_WRAPPER_KEYS and type(raw.get("value")) is dict
            and all(_clean_cap_string(value) for key, value in raw.items() if key != "value"))

def _parse_inflight_cap_map(limits_doc, key, min_val=1):
    if not isinstance(limits_doc, Mapping) or key not in limits_doc:
        return {}, True
    raw = limits_doc[key]
    if type(raw) is not dict:
        return None, False
    if "value" in raw:
        if not _valid_cap_wrapper(raw):
            return None, False
        raw = raw["value"]
    caps = {}
    for k, val in raw.items():
        if not _clean_cap_string(k) or any(ch.isspace() for ch in k) or type(val) is not int or val < min_val:
            return None, False
        caps[k] = val
    return caps, True

def _parse_plane_caps(limits):
    from .readings import _parse_local_workers

    prefix = "invalid threshold in limits.json: plane_caps"
    raw = limits.get(PLANE_CAP_KEY) if isinstance(limits, Mapping) else None
    if type(raw) is not dict or type(raw.get("value")) is not dict:
        return None, f"{prefix}.value must be an object containing local, remote, vm (optional cloud)"
    values = raw["value"]
    missing, unexpected = REQUIRED_PLANES - values.keys(), values.keys() - PLANES
    if missing:
        return None, f"{prefix}.value missing " + ", ".join(sorted(missing))
    if unexpected:
        return None, f"{prefix}.value has unexpected keys: " + ", ".join(sorted(map(str, unexpected)))
    parsed = {}
    for plane in sorted(PLANES):
        if plane not in values:
            continue
        val = values[plane]
        if plane == "cloud" and val is None:
            continue
        if type(val) is not int or val < 1:
            return None, f"{prefix}.value: {plane} must be a positive integer"
        parsed[plane] = val
    if not _valid_cap_wrapper(raw):
        return None, f"{prefix} has invalid wrapper metadata"
    _, local_max, workers_ok = _parse_local_workers(limits)
    if not workers_ok or parsed["local"] != local_max:
        return None, f"{prefix}.value: local must match the valid local_workers hard cap"
    return parsed, None

def _parse_host_mapped_placements(limits_doc):
    """Return (frozenset of host-mapped placements, error_or_None) from placement_exec_host union hosts."""
    placement_hosts, valid = parse_placement_exec_hosts(limits_doc)
    if not valid or placement_hosts is None:
        return None, "invalid threshold in limits.json"
    mapped = set(placement_hosts)
    if isinstance(limits_doc, Mapping) and "hosts" in limits_doc:
        from . import slots

        try:
            hosts = slots.parse_hosts(limits_doc["hosts"])
        except slots.SlotError as exc:
            return None, str(exc)
        for host in hosts.values():
            mapped.update(host.placements)
    return frozenset(mapped), None

def _is_uncapped_pure_vendor_cloud(
    placement,
    plane_caps,
    *,
    host_mapped_placements,
    placement_caps=None,
    lane=None,
    lane_caps=None,
):
    """Whether a vendor submission is exempt from the shared total and cloud load penalty."""
    if not isinstance(plane_caps, Mapping) or "cloud" in plane_caps:
        return False
    if placement not in PURE_VENDOR_CLOUD_PLACEMENTS:
        return False
    if host_mapped_placements is None or placement in host_mapped_placements:
        return False
    if isinstance(placement_caps, Mapping):
        pl_cap = placement_caps.get(placement)
        if type(pl_cap) is int and pl_cap > 0:
            return False
    if lane is not None and isinstance(lane_caps, Mapping):
        # Zero closes the lane to new work without charging existing submissions to the shared total.
        ln_cap = lane_caps.get(lane)
        if type(ln_cap) is int and ln_cap > 0:
            return False
    return True

REMOTE_HOST_LOAD_EXCLUSION = "remote_host_load"
LOCAL_HOST_LOAD_EXCLUSION = "local_host_load"
LOCAL_HOST_MEMORY_EXCLUSION = "local_host_memory"
LOCAL_DISK_LOW_REASON = local_disk.LOCAL_DISK_LOW_REASON
# VM leases and providers run on the operator host; writers and suites run on the per-task VM.
OFF_REMOTE_HOST_PLACEMENTS = frozenset({"local", "claude_cloud", "cursor_cloud", "agy_native_cloud", "codex_cloud", "vm_free", "vm_pro"})

def _config_dir_from_config(config):
    if not isinstance(config, Mapping):
        return None
    raw = config.get("config_dir")
    return raw if isinstance(raw, (str, Path)) and str(raw).strip() else None

def _vm_verify_exclusion(lane, node, node_type, *, config_dir=None):
    """The VM writer dispatch's verify command refusal, asked before a free VM lane is chosen."""
    if node_type != "implement" or lane.get("placement") != "vm_free":
        return None
    from . import remote_dispatch, vm_adapter  # remote_dispatch imports this module

    task = {"type": "implement", "verify_commands": remote_dispatch._remote_verify_commands(None, node)}
    repo = _norm_str(node.get("repo")) if isinstance(node, Mapping) else None
    if repo is not None:
        task["repo"] = repo
    reason = vm_adapter.check_vm_suitability(task, config_dir=config_dir).reason
    return reason if reason == "vm_unsuitable_verify_env" else None

def _placement_load_exclusion(placement, placement_hosts, remote_host_blocked):
    """Unclassified placements are excluded even when the shared host has headroom."""
    if placement in placement_hosts:
        blocked = placement_hosts[placement] == REMOTE_LOAD_HOST and remote_host_blocked
    else:
        blocked = placement not in OFF_REMOTE_HOST_PLACEMENTS
    return REMOTE_HOST_LOAD_EXCLUSION if blocked else None

def _remote_load_value(reading, now_dt, freshness):
    """Load of a valid reading no older than freshness seconds, else None (missing or stale)."""
    if not isinstance(reading, Mapping) or reading.get("state") != "ok" or reading.get("host") != REMOTE_LOAD_HOST:
        return None
    load = reading.get("load_1m")
    taken_dt = _time(reading.get("taken_at"))
    if not _finite_remote_load_number(load) or load < 0:
        return None
    if now_dt is None or taken_dt is None or freshness is None:
        return None
    age = (now_dt - taken_dt).total_seconds()
    return load if 0 <= age <= freshness else None

def remote_host_load_blocked(snapshot, limits, now_dt, freshness, node_type):
    """Return (blocked, invalid-limits reason or None) for the node's remote host load gate."""
    thresholds, ok = parse_remote_load_limits(limits)
    if not ok:
        return True, "invalid threshold in limits.json"
    reading = snapshot.get("remote_load") if isinstance(snapshot, Mapping) else None
    load = _remote_load_value(reading, now_dt, freshness)
    threshold = thresholds["review" if node_type == "review" else "writer"]
    return (load is None or load >= threshold), None

_UNSET = object()


def _data_level_is_invalid(node):
    return "data_level" in node and node["data_level"] is None


def _data_level_is_phi(node, config=None):
    if node.get("data_level") == NO_MODEL_LEVEL:
        return True
    raw_data = node.get("data")
    if isinstance(raw_data, Mapping) and _is_phi_token(raw_data.get("repo_class")):
        return True
    if isinstance(config, Mapping) and policy_repo_is_phi(node.get("repo"), config.get("repo_policy"), config.get("legacy_repo_policy")):
        return True
    return False


def _data_level_requires_local_only(node):
    if "data_level" not in node:
        return False
    return node["data_level"] != "normal"

def _apply_local_only_node_data(node):
    node = dict(node)
    node["data"] = dict(node.get("data") or {})
    node["data"]["task_local_only"] = True
    return node

BANNED_MODEL_EFFORT = frozenset({"auto", "fast", "default", "inherit"})
ALLOWED_RATING_SOURCES = frozenset({"owner line", "benchmark"})
CATALOG_RATING_SOURCE_PREFIX = "catalog/model-info.json#"

def is_allowed_rating_source(source, model=None, effort=None):
    if not isinstance(source, str) or not source or source != source.strip():
        return False
    if source in ALLOWED_RATING_SOURCES:
        return True
    if not source.startswith(CATALOG_RATING_SOURCE_PREFIX):
        return False
    ref = source[len(CATALOG_RATING_SOURCE_PREFIX):]
    if not ref or any(ch.isspace() for ch in ref):
        return False
    if model is not None and effort is not None:
        return ref == f"{model}/{effort}"
    parts = ref.split("/")
    return len(parts) == 2 and all(parts)
TRUSTED_VERIFICATION_SOURCES = frozenset({"gateway_usage", "ledger", "audit"})
BASE_AGENT_ALLOWED_PLACEMENTS = { "claude": frozenset({"claude_cloud", "agy_cloud", "local"}),
    "agy": frozenset({"agy_cloud", "agy_native_cloud", "remote-a", "local"}), "cursor": frozenset({"cursor_cloud", "local"}), }
# Placements that can deliver a review verdict; A2 lifts non-local lanes here one by one.
DELIVERABLE_REVIEW_PLACEMENTS = frozenset({"local", "remote-a", "agy_cloud", "agy_native_cloud", "claude_cloud", "codex_cloud"})
# Backup review placement: chosen only when every higher-priority review candidate is gone.
REVIEW_BACKUP_PLACEMENT = "claude_cloud"
VM_IMPLEMENT_EXCLUSION = "vm_implement_not_supported"
DEFAULT_ACCOUNT_WINDOWS = {
    "subscription": {"required": ("5h", "7d"), "optional": ("30d", "total_credits", "credits", "extra_credits")},
    "paid": {"required": (), "optional": ("5h", "7d", "30d")},
}
ROUTE_ITEM_KEYS = ( "placement", "agent", "family", "model", "effort", "account", "lane_id", "entry", "submit_point",
    "reject_codes", "decided_by", )

_NULLABLE_TEXT = {"any_of": [{"type": "str"}, {"type": "null"}]}
_TIER_ENUM = {"type": "str", "enum": frozenset(COMPLEXITY_CLASSES)}
_STICKINESS_OBJ = {
    "type": "dict",
    "keys": {},
    "optional": {
        "spec_revision": TEXT,
        "excluded_writer_families": {"type": "list", "item": TEXT},
        "min_tier": _TIER_ENUM,
        "min_model_tier": _TIER_ENUM,
    },
}
_EXTENDED_RATING = {
    **RATING,
    "optional": {
        **RATING.get("optional", {}),
        "tier": _TIER_ENUM,
        "model_tier": _TIER_ENUM,
        "last_resort": {"type": "bool"},
    },
}
_EXTENDED_ROUTING = {
    **ROUTING,
    "keys": {
        **ROUTING["keys"],
        "ratings": {**ROUTING["keys"]["ratings"], "item": _EXTENDED_RATING},
    },
    "optional": {
        **ROUTING.get("optional", {}),
        "state_machine_paths": {"type": "list", "item": TEXT},
        "model_tiers": {"type": "map", "key": TEXT, "value": _TIER_ENUM},
    },
}
_EXTENDED_NODE = {
    **NODE,
    "optional": {
        **NODE.get("optional", {}),
        "owned_files": {"type": "list", "item": TEXT},
        "est_lines": INTEGER,
        "kind": {"any_of": [TEXT, {"type": "list", "item": TEXT, "min": 1}]},
        "excluded_writer_families": {"type": "list", "item": TEXT},
        "min_tier": _TIER_ENUM,
        "min_model_tier": _TIER_ENUM,
        "spec_revision": TEXT,
        "writer_stickiness": _STICKINESS_OBJ,
        "prior_writer_stickiness": _STICKINESS_OBJ,
        "placement_constraint": {"type": "str", "enum": {"host:local"}},
    },
}
_LANE = { "any_of": [ {**branch, "optional": {**branch.get("optional", {}), "paused_until": _NULLABLE_TEXT, "image": TEXT}}
        for branch in LANE["any_of"] ] }
_LANES = { **LANES, "keys": { **LANES["keys"], "lanes": {**LANES["keys"]["lanes"], "item": _LANE}, }, }
_STAGE_CONFIG = { **STAGE_CONFIG, "optional": { **STAGE_CONFIG["optional"], "lanes": _LANES["keys"]["lanes"], }, }

def _time(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result if result.tzinfo else None
    except ValueError:
        return None

def _reading_reset_stale(account, now_dt):
    return _unparsed_or(account.get("reset_at"), now_dt, lambda instant, now: instant <= now)

def _lane_paused(lane, now_dt):
    return ("paused" in lane and lane["paused"] is not False) or _unparsed_or(
        lane.get("paused_until"), now_dt, lambda instant, now: instant > now)

def _norm_str(value):
    if not isinstance(value, str):
        return None
    return value if value and value == value.strip() else None

def _row(cand, reason):
    return {"cand": cand, "reason": reason}

def _count_ok(value, minimum=0):
    return not isinstance(value, bool) and isinstance(value, int) and value >= minimum

def _space_or_ctrl(text):
    return any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text)

def _local_token_ok(token):
    return token.lower() != "local" or token == "local"

def _reading_identity_bad(row):
    account = row.get("account") if isinstance(row, dict) else None
    return (not isinstance(row, dict) or not strict_reading_token(row.get("lane"))
            or not strict_reading_token(account) or account == "unknown")

def _family_seq_ok(values, kinds=(list, tuple, set, frozenset)):
    return isinstance(values, kinds) and bool(values) and all(_valid_family(item) for item in values)

def _unparsed_or(raw, now_dt, op):
    if raw is None:
        return False
    instant = _time(raw)
    return instant is None or now_dt is None or op(instant, now_dt)

_AGY_GROUPS = frozenset(("Gemini Models", "Claude and GPT models"))

def _valid_reading_identity(row):
    return not _reading_identity_bad(row) and type(row.get("group")) is str and type(row.get("paid")) is bool

def _reading_violations(rows):
    """Return structural validity and accounts violating exact uniqueness rules."""
    by_account = {}
    for row in rows:
        if not _valid_reading_identity(row):
            return False, set()
        by_account.setdefault(row.get("account"), []).append(row)
    invalid = set()
    for account, account_rows in by_account.items():
        if len(account_rows) == 1:
            continue
        groups = [row.get("group") for row in account_rows]
        agy_ok = (all(row.get("lane") == "agy" for row in account_rows) and len(groups) == len(set(groups))
                  and all(group in _AGY_GROUPS for group in groups)
                  and all(row.get("paid") is account_rows[0].get("paid") for row in account_rows))
        if not agy_ok:
            invalid.add(account)
    return True, invalid

def _may_be_unread_subscription(row, group):
    """An unreadable row blocks group's paid accounts unless it is clearly paid or of another group."""
    row_group = _norm_str(row.get("group")) if isinstance(row, dict) else None
    return row_group in (None, "unknown") or (row_group == group and row.get("paid") is not True)

def _route_reading_violations(rows):
    """Check uniqueness across the snapshot, including garbled spellings of the same account."""
    readable, garbled_names = [], set()
    for row in rows:
        if _valid_reading_identity(row):
            readable.append(row)
        elif isinstance(row, dict) and isinstance(row.get("account"), str):
            garbled_names.add(row["account"].strip().lower())
    _, duplicates = _reading_violations(readable)
    return bool(readable) or not rows, duplicates | garbled_names

def _is_exact_bool(value):
    return value is True or value is False

def _is_finite_number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))

def _is_nonneg_finite_number(value):
    return _is_finite_number(value) and value >= 0

def _valid_family(value):
    return isinstance(value, str) and value in VALID_FAMILIES

def _family_unhashable(value):
    try:
        hash(value)
    except TypeError:
        return True
    return False

def _valid_reject_codes(codes):
    if not isinstance(codes, list) or not codes:
        return False
    for code in codes:
        is_int = not isinstance(code, bool) and isinstance(code, int) and code != 0
        if not (is_int or _norm_str(code) is not None):
            return False
    return True

_LANE_TEXT = ("id", "placement", "entry", "submit_point", "probe")

def _lane_not_live(lane):
    return (lane.get("status") != "live" or any(_norm_str(lane.get(field)) is None for field in _LANE_TEXT)
            or not _valid_reject_codes(lane.get("reject_codes")))

def _or_reason(*checks):
    """Return the first reason whose check matches. Each check runs only after earlier ones miss."""
    for check in checks:
        reason = check()
        if reason:
            return reason
    return None

def _placement_rule_reason(lane, *, restricted, constraint, node_type, orca_remote_cfg, denied_placements=frozenset(),
                           cursor_environments=None, native_cloud_local_ban=None, allow_local_native_cloud=False):
    placement = lane.get("placement")
    if _lane_not_live(lane):
        return "lane_not_live"
    if restricted and placement != "local":
        return "local_only"
    if placement != "local" and placement in denied_placements:
        return PLACEMENT_DENIED_BY_POLICY_REASON
    if not restricted and constraint.startswith("host:") and placement != constraint[5:]:
        return "placement_constraint"
    if native_cloud_local_ban_applies(
        native_cloud_local_ban,
        placement=placement,
        node_type=node_type,
        declared_agent=lane.get("agent"),
        resolved_orca_agent=lane.get("orca_agent"),
        verified_local_only=allow_local_native_cloud,
        trusted_host_verify=False,
    ):
        return NATIVE_CLOUD_LOCAL_BAN_REASON
    if node_type == "review" and (placement == "vm_pro" or not _review_placement_deliverable(lane, orca_remote_cfg, cursor_environments)):
        return "review_placement_not_deliverable"
    return vm_placement_refusal(placement, node_type)

def vm_placement_refusal(placement, node_type):
    if placement == "vm_pro":
        return {"implement": VM_IMPLEMENT_EXCLUSION, "review": "vm_review_not_routed",
                "vm_accept": None}.get(node_type, "unsupported_vm_node_type")
    if node_type == "vm_accept":
        return None if placement == "vm_free" else "vm_accept_requires_vm_pro"
    return None

def _vm_accept_lane(lane):
    return (lane.get("placement") in ("vm_pro", "vm_free") and lane.get("id") == "instabox-vm"
            and lane.get("agent") == "vm" and lane.get("submit_point") == "lease acquired"
            and lane.get("key") == "none" and lane.get("account_lane") == "instabox" and "account_ref" not in lane)

def _priority(obj):
    val = obj.get("priority", 999)
    return val if _is_finite_number(val) else 999

def _plane_of(placement):
    if not isinstance(placement, str) or not placement:
        return ""
    if placement == "local" or placement.startswith("local_"):
        return "local"
    low = placement.lower()
    for name in ("cloud", "vm", "remote"):
        if name in low:
            return name
    return low

def _weekly_band(account, readings_map=None):
    """Return (weekly_low_or_unknown, weekly_unknown) from the 7d window.

    A subscription without one uses the lowest of its lane's required windows.
    """
    windows = account.get("windows") if isinstance(account, dict) else None
    weekly = windows.get("7d") if isinstance(windows, dict) else None
    if weekly is None and isinstance(windows, dict) and account.get("paid") is False:
        from .readings import subscription_required_windows

        values = [_window_value(account, windows, key)
                  for key in subscription_required_windows(account.get("lane"), readings_map, windows=windows) or ()]
        if values and all(_is_nonneg_finite_number(value) for value in values):
            weekly = min(values)
    if not _is_nonneg_finite_number(weekly):
        return True, True
    return weekly < 20, False

def _weekly_behind(account):
    return _weekly_band(account)[0]

def _expiring_first_key(account, now_dt, readings_map, weekly_low_or_unk):
    """Order healthy subscription pools by expiry cadence, then nearest future reset_at.

    Returns ``(cadence_rank, reset_horizon_s)`` where:
    - ``cadence_rank`` is 0 for healthy subscriptions (``paid is False`` and
      ``not weekly_low_or_unk``) with a valid non-negative ``7d`` window,
    - 1 for healthy subscriptions without ``7d`` that carry a valid non-negative
      ``cursor_models`` or ``30d`` window,
    - 2 otherwise.
    - ``reset_horizon_s`` is ``(reset_dt - now_dt).total_seconds()`` when ``reset_at``
      is strictly in the future relative to ``now_dt``, else ``math.inf``.
    """
    if not isinstance(account, dict) or account.get("paid") is not False or weekly_low_or_unk:
        return (2, math.inf)
    windows = account.get("windows")
    if not isinstance(windows, dict):
        return (2, math.inf)
    if _is_nonneg_finite_number(_window_value(account, windows, "7d")):
        cadence_rank = 0
    elif any(
        _is_nonneg_finite_number(_window_value(account, windows, key))
        for key in ("cursor_models", "30d", "total_credits", "credits")
    ):
        cadence_rank = 1
    else:
        cadence_rank = 2
    reset_dt = _time(account.get("reset_at"))
    if reset_dt is not None and now_dt is not None:
        horizon_s = (reset_dt - now_dt).total_seconds()
        if horizon_s > 0:
            return (cadence_rank, horizon_s)
    return (cadence_rank, math.inf)

_CATALOG_TIER_CACHE = {}

def _parse_tier(value):
    if type(value) is str and value in COMPLEXITY_ORDER:
        return COMPLEXITY_ORDER[value]
    return None

def _norm_rel_path(path):
    cleaned = _norm_str(path)
    if cleaned is None:
        return None
    norm = cleaned.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm

def _path_matches_pattern(owned, pattern):
    owned_norm = _norm_rel_path(owned)
    pat_norm = _norm_rel_path(pattern)
    if owned_norm is None or pat_norm is None:
        return False
    owned_clean = owned_norm.rstrip("/")
    pat_clean = pat_norm.rstrip("/")
    if not owned_clean or not pat_clean:
        return False
    if owned_clean == pat_clean:
        return True
    if pat_norm.endswith("/") and (owned_clean == pat_clean or owned_clean.startswith(pat_clean + "/")):
        return True
    if pat_clean.endswith("/**"):
        prefix = pat_clean[:-3].rstrip("/")
        if not prefix or owned_clean == prefix or owned_clean.startswith(prefix + "/"):
            return True
    if owned_clean.endswith("/**"):
        prefix = owned_clean[:-3].rstrip("/")
        if not prefix or pat_clean == prefix or pat_clean.startswith(prefix + "/"):
            return True
    return fnmatch.fnmatchcase(owned_clean, pat_clean) or fnmatch.fnmatchcase(pat_clean, owned_clean)

def _extract_state_machine_paths(config, explicit_paths=None):
    raw = explicit_paths
    if raw is None and isinstance(config, Mapping):
        routing = config.get("routing") if isinstance(config.get("routing"), Mapping) else config
        if isinstance(routing, Mapping) and "state_machine_paths" in routing:
            raw = routing["state_machine_paths"]
    if raw is None:
        return (), True
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return None, False
    out = []
    for item in raw:
        norm = _norm_str(item)
        if norm is None:
            return None, False
        out.append(norm)
    return tuple(out), True

def _extract_est_lines(node):
    has_direct = "est_lines" in node
    direct = node.get("est_lines")
    if has_direct and not _count_ok(direct):
        return None, False
    size_val = None
    has_size_est = False
    if "size" in node:
        size = node.get("size")
        if not isinstance(size, Mapping):
            return None, False
        if "estimate_lines" in size:
            has_size_est = True
            size_val = size.get("estimate_lines")
            if not _count_ok(size_val):
                return None, False
        elif "est_lines" in size:
            has_size_est = True
            size_val = size.get("est_lines")
            if not _count_ok(size_val):
                return None, False
    if has_direct and has_size_est:
        return (direct, True) if direct == size_val else (None, False)
    if has_direct:
        return direct, True
    if has_size_est:
        return size_val, True
    return None, False

def classify_complexity(node, config=None, *, state_machine_paths=None):
    """Closed S/M/L complexity classifier for a node (missing/invalid inputs mean L)."""
    if not isinstance(node, Mapping):
        return "L"
    sm_paths, sm_ok = _extract_state_machine_paths(config, state_machine_paths)
    if not sm_ok:
        return "L"
    raw_risk = node.get("risk") if "risk" in node else None
    if type(raw_risk) is not str or raw_risk not in _ROUTE_RISK_TO_EFFORT:
        return "L"
    if raw_risk == "high":
        return "L"
    if "kind" in node:
        raw_kind = node.get("kind")
        if type(raw_kind) is str:
            if _norm_str(raw_kind) is None or raw_kind == "multi_file":
                return "L"
        elif isinstance(raw_kind, (list, tuple, set, frozenset)):
            if not raw_kind or any(_norm_str(item) is None for item in raw_kind) or "multi_file" in raw_kind:
                return "L"
        else:
            return "L"
    if "work_kinds" in node:
        wk_err, wk_set = _validate_work_kinds(node)
        if wk_err is not None or "multi_file" in wk_set:
            return "L"
    est_lines, est_ok = _extract_est_lines(node)
    if not est_ok or est_lines is None or est_lines > 350:
        return "L"
    if "owned_files" not in node:
        return "L"
    raw_files = node.get("owned_files")
    if not isinstance(raw_files, (list, tuple)) or not raw_files:
        return "L"
    owned_files = []
    for item in raw_files:
        norm = _norm_str(item)
        if norm is None:
            return "L"
        owned_files.append(norm)

    def _owned_is_test_file(path):
        first, separator, _ = _norm_rel_path(path).partition("/")
        return separator == "/" and first.casefold() == "tests"

    source_count = sum(1 for path in owned_files if not _owned_is_test_file(path))
    only_test_owned = source_count == 0
    if not only_test_owned and source_count >= 3:
        return "L"
    if sm_paths and any(_path_matches_pattern(path, pat) for path in owned_files for pat in sm_paths):
        return "L"
    if only_test_owned:
        return "M"
    if raw_risk == "medium" or source_count == 2 or est_lines > 100:
        return "M"
    return "S"

def _tier_from_catalog_entry(entry, avoid_for):
    if "tier" in entry and entry["tier"] is not None:
        return _parse_tier(entry["tier"])
    best_for = entry.get("best_for")
    evidence = entry.get("evidence", [])
    if (not isinstance(best_for, list) or any(_norm_str(kind) is None for kind in best_for)
            or "avoid_for" not in entry or not isinstance(evidence, list)):
        return None
    if "block_impl" in best_for and "block_impl" not in avoid_for:
        return COMPLEXITY_ORDER["L"]
    if "implement" in best_for and "implement" not in avoid_for:
        return COMPLEXITY_ORDER["M"]
    if "implement" not in avoid_for and "block_impl" in avoid_for:
        aa_vals = [
            ev.get("value") for ev in evidence
            if isinstance(ev, Mapping)
            and ev.get("benchmark") == "Artificial Analysis Intelligence Index"
            and _is_finite_number(ev.get("value"))
        ]
        if aa_vals and max(aa_vals) >= 50:
            return COMPLEXITY_ORDER["M"]
    return COMPLEXITY_ORDER["S"]

def _tiers_from_catalog_entries(entries):
    if not isinstance(entries, list) or not entries:
        return None
    tiers = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            return None
        model = _norm_str(entry.get("model"))
        effort = entry.get("effort")
        avoid_for = entry.get("avoid_for", [])
        if (model is None or not validate(effort, EFFORT) or not isinstance(avoid_for, list)
                or any(_norm_str(kind) is None for kind in avoid_for)):
            return None
        avoided_kinds = frozenset(avoid_for)
        tier = _tier_from_catalog_entry(entry, avoided_kinds)
        by_effort = tiers.setdefault(model, {})
        if tier is None or effort in by_effort:
            return None
        by_effort[effort] = (tier, avoided_kinds, frozenset(entry.get("best_for") or ()))
    return tiers

def _load_catalog_data(catalog_path=None):
    path = Path(catalog_path) if catalog_path is not None else default_catalog_path()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        cache_key = (str(path), st.st_ino, st.st_mtime_ns, st.st_size)
        cached = _CATALOG_TIER_CACHE.get(cache_key)
        if cached is not None:
            return cached
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = None
            data = json.load(stream, object_pairs_hook=unique_object)
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        if fd is not None:
            os.close(fd)
    tiers = _tiers_from_catalog_entries(data)
    if tiers is None:
        return None
    pair = (tiers, data)
    _CATALOG_TIER_CACHE.clear()
    _CATALOG_TIER_CACHE[cache_key] = pair
    return pair

def _load_catalog_model_tiers(catalog_path=None):
    loaded = _load_catalog_data(catalog_path)
    return None if loaded is None else loaded[0]

def _resolve_catalog_entries(config, catalog_path=None):
    if isinstance(config, Mapping) and "catalog" in config:
        raw = config.get("catalog")
        return raw if isinstance(raw, list) else None
    loaded = _load_catalog_data(catalog_path)
    return None if loaded is None else loaded[1]

def _evidence_has_1214(entry):
    evidence = entry.get("evidence")
    if not isinstance(evidence, list):
        return False
    for ev in evidence:
        if (
            isinstance(ev, Mapping)
            and ev.get("checkpoint") == "1214"
            and _norm_str(ev.get("benchmark")) is not None
            and _norm_str(ev.get("metric")) is not None
            and _is_finite_number(ev.get("value"))
            and _norm_str(ev.get("url")) is not None
            and _norm_str(ev.get("checked")) is not None
        ):
            return True
    return False

def deepseek_1214_version_evidence_ok(catalog_entries, model, effort=None):
    """Verify DeepSeek model has current 1214 catalog entry and 1214 evidence (rejects 1017)."""
    norm_model = _norm_str(model)
    if norm_model is None or "1017" in norm_model.lower():
        return False
    if infer_family_from_model(norm_model) != "deepseek":
        return False
    if effort is not None and not validate(effort, EFFORT):
        return False
    if not isinstance(catalog_entries, (list, tuple)) or not catalog_entries:
        return False
    target_matched = False
    evidence_matched = False
    for entry in catalog_entries:
        if not isinstance(entry, Mapping):
            continue
        if _norm_str(entry.get("model")) != norm_model:
            continue
        entry_effort = entry.get("effort")
        if not validate(entry_effort, EFFORT) or not is_allowed_rating_source(
                f"{CATALOG_RATING_SOURCE_PREFIX}{norm_model}/{entry_effort}", norm_model, entry_effort):
            continue
        entry_checkpoint = entry.get("checkpoint")
        if type(entry_checkpoint) is str and "1017" in entry_checkpoint:
            return False
        is_current_1214 = (
            entry.get("family") == "deepseek"
            and entry.get("status") == "current"
            and entry_checkpoint == "1214"
        )
        if effort is not None:
            if entry_effort == effort:
                if not is_current_1214:
                    return False
                target_matched = True
        else:
            if entry.get("status") == "current" and not is_current_1214:
                return False
            if is_current_1214:
                target_matched = True
        if is_current_1214 and _evidence_has_1214(entry):
            evidence_matched = True
    return target_matched and evidence_matched

def _deepseek_group_launch_ok(lane, rating, norm_model, disabled_models):
    if not isinstance(lane, Mapping) or not isinstance(rating, Mapping):
        return False
    if "launch_model" not in lane or "launch_model" not in rating:
        return False
    lane_lm = lane.get("launch_model")
    rating_lm = rating.get("launch_model")
    if not is_group_launch_model(lane_lm) or _launch_model_banned(lane_lm, disabled_models):
        return False
    return (
        valid_launch_model(rating_lm, norm_model, allowed_groups=frozenset({lane_lm}))
        and group_launch_model_matches(rating_lm, lane_lm)
    )

def _deepseek_in_paid_accounts(routing, rating_group, acct_name=None):
    if not isinstance(routing, Mapping) or "paid_accounts" not in routing:
        return False
    raw = routing.get("paid_accounts")
    if raw is None:
        return False
    if not isinstance(raw, Mapping):
        return True
    if rating_group in raw:
        return True
    if acct_name is not None:
        for members in raw.values():
            if not isinstance(members, (list, tuple, set, frozenset)):
                return True
            if acct_name in members:
                return True
    return False

def _resolve_model_tiers_map(config, catalog_path=None):
    if isinstance(config, Mapping) and "catalog" in config:
        cat_tiers = _tiers_from_catalog_entries(config.get("catalog"))
    else:
        cat_tiers = _load_catalog_model_tiers(catalog_path)
    if cat_tiers is None:
        return None, None, False
    configured = {}
    routing = (config.get("routing") if isinstance(config, Mapping) and isinstance(config.get("routing"), Mapping)
               else (config if isinstance(config, Mapping) else {}))
    explicit = False
    if isinstance(routing, Mapping) and "model_tiers" in routing:
        raw_map = routing.get("model_tiers")
        if not isinstance(raw_map, Mapping):
            return None, None, False
        explicit = True
        for model_name, raw_tier in raw_map.items():
            norm_m, parsed_t = _norm_str(model_name), _parse_tier(raw_tier)
            if norm_m is None or parsed_t is None:
                return None, None, False
            configured[norm_m] = parsed_t
    return cat_tiers, configured, explicit

def _effective_rating_tier(catalog_tier, rating_override_tier):
    """Apply an optional rating tier override strictly: a rating may only lower, never raise, the catalog tier."""
    if catalog_tier is None:
        return None
    if rating_override_tier is None:
        return catalog_tier
    return min(catalog_tier, rating_override_tier)

def _catalog_effort_tier(by_effort, effort, task_type, configured_tier):
    # A model-wide configuration supplies a tier for unlisted models and caps known catalog rows.
    if by_effort is None:
        return configured_tier, False
    tier, avoided_kinds = by_effort.get(effort, (None, ()))[:2]
    return _effective_rating_tier(tier, configured_tier), task_type in avoided_kinds

_SMALL_FIX_KIND = "bounded_fix"
_SMALL_FIX_MAX_LINES = 40
_SMALL_FIX_MAX_FILES = 2  # files that are no tests
_TEST_FILE_PATTERNS = ("test_*.py", "*_test.py", "*.test.*", "*.spec.*")
_SMALL_FIX_MIN_WINDOW = 20
# Only the literal small/normal risks qualify; aliases such as "low" or "medium" do not.
_SMALL_FIX_RISKS = frozenset({"small", "normal"})
_SMALL_FIX_HEALTH_WINDOWS = ("7d", "cursor_models", "30d", "total_credits", "credits")

def _small_fix_account_healthy(account):
    """True when the weekly (7d) window or the model window (cursor_models) is at or above 20%."""
    windows = account.get("windows")
    if not isinstance(windows, dict):
        return False
    return any(
        _is_nonneg_finite_number(val := _window_value(account, windows, key)) and val >= _SMALL_FIX_MIN_WINDOW
        for key in _SMALL_FIX_HEALTH_WINDOWS
    )

def _catalog_bounded_fix_fit(by_effort, effort):
    """True when the catalog lists bounded_fix in best_for and not in avoid_for for this model/effort.

    An effort missing from the catalog falls back to the model's listed efforts, which must all agree."""
    if not by_effort:
        return False
    rows = [by_effort[effort]] if effort in by_effort else list(by_effort.values())
    return all(len(row) > 2 and _SMALL_FIX_KIND in row[2] and _SMALL_FIX_KIND not in row[1] for row in rows)

def _is_test_path(path):
    """True for a path below a folder ``tests`` or a file with a common test file name."""
    *folders, name = _norm_rel_path(path).split("/")
    return any(folder.casefold() == "tests" for folder in folders) or any(
        fnmatch.fnmatchcase(name, pattern) for pattern in _TEST_FILE_PATTERNS)

def _small_fix_task(node, risk, base_class):
    """Task-side gate for the implement small-fix preference (bounded size, not high risk, S/M class)."""
    if risk not in _SMALL_FIX_RISKS or base_class not in ("S", "M"):
        return False
    est_lines, est_ok = _extract_est_lines(node)
    files = node.get("owned_files")
    if not isinstance(files, (list, tuple)) or any(_norm_str(path) is None for path in files):
        return False
    source_count = sum(1 for path in files if not _is_test_path(path))
    return (est_ok and est_lines is not None and est_lines <= _SMALL_FIX_MAX_LINES
            and 0 < source_count <= _SMALL_FIX_MAX_FILES)

def model_tier_from_catalog(model, config=None, *, effort=None, task_type=None, rating=None, catalog_path=None):
    """Return the tier for an effort, or the common tier if the model's efforts agree."""
    norm_model = _norm_str(model)
    if norm_model is None or (task_type is not None and _norm_str(task_type) is None):
        return None
    rating_override = None
    if isinstance(rating, Mapping):
        if effort is None:
            effort = _norm_str(rating.get("effort"))
        if task_type is None:
            task_type = _norm_str(rating.get("task_type"))
        for field in ("tier", "model_tier"):
            if field in rating and rating[field] is not None:
                parsed = _parse_tier(rating[field])
                if parsed is None:
                    return None
                rating_override = parsed if rating_override is None else min(rating_override, parsed)
    tier_map, configured_tiers, _ = _resolve_model_tiers_map(config, catalog_path=catalog_path)
    if tier_map is None or (effort is not None and not validate(effort, EFFORT)):
        return None
    by_effort = tier_map.get(norm_model)
    configured_tier = configured_tiers.get(norm_model)
    efforts = by_effort if effort is None and by_effort is not None else (effort,)
    tiers = set()
    for selected_effort in efforts:
        tier, avoided = _catalog_effort_tier(by_effort, selected_effort, task_type, configured_tier)
        tiers.add(None if avoided else tier)
    if len(tiers) != 1:
        return None
    tier = _effective_rating_tier(tiers.pop(), rating_override)
    return _CLASS_BY_ORDER[tier] if tier is not None else None

def _parse_writer_family_list(raw):
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return None
    if any(not _valid_family(item) for item in raw):
        return None
    return frozenset(raw)

def _parse_stickiness_obj(raw):
    if raw is None:
        return {"spec_revision": None, "excluded_writer_families": frozenset(), "min_tier": None}, True
    if not isinstance(raw, Mapping):
        return None, False
    if not set(raw).issubset({"spec_revision", "excluded_writer_families", "min_tier", "min_model_tier"}):
        return None, False
    rev = None
    if "spec_revision" in raw and raw["spec_revision"] is not None:
        rev = _norm_str(raw["spec_revision"])
        if rev is None:
            return None, False
    excluded = frozenset()
    if "excluded_writer_families" in raw:
        parsed_fams = _parse_writer_family_list(raw["excluded_writer_families"])
        if parsed_fams is None:
            return None, False
        excluded = parsed_fams
    min_tier = None
    for field in ("min_tier", "min_model_tier"):
        if field in raw and raw[field] is not None:
            parsed_t = _parse_tier(raw[field])
            if parsed_t is None:
                return None, False
            min_tier = parsed_t if min_tier is None else max(min_tier, parsed_t)
    return {"spec_revision": rev, "excluded_writer_families": excluded, "min_tier": min_tier}, True

def update_writer_stickiness(
    prior=None,
    *,
    spec_revision=None,
    block_family=None,
    substantive_block=False,
    raised_min_tier=None,
    excluded_writer_families=(),
):
    """Monotonically update writer family exclusions and raised min_tier within a spec revision."""
    prior_parsed, ok = _parse_stickiness_obj(prior)
    if not ok:
        raise ValueError("invalid prior writer stickiness")
    rev = None
    if spec_revision is not None:
        rev = _norm_str(spec_revision)
        if rev is None:
            raise ValueError("invalid spec_revision")
    extra_fams = _parse_writer_family_list(excluded_writer_families)
    if extra_fams is None:
        raise ValueError("invalid excluded_writer_families")
    inc_tier = None
    if raised_min_tier is not None:
        inc_tier = _parse_tier(raised_min_tier)
        if inc_tier is None:
            raise ValueError("invalid raised_min_tier")
    if block_family is not None and not _valid_family(block_family):
        raise ValueError("invalid block_family")
    if type(substantive_block) is not bool:
        raise ValueError("invalid substantive_block")

    revision_changed = (
        prior_parsed["spec_revision"] is not None
        and rev is not None
        and prior_parsed["spec_revision"] != rev
    )
    if revision_changed:
        eff_rev, fams, eff_tier = rev, set(), None
    else:
        eff_rev = rev if rev is not None else prior_parsed["spec_revision"]
        fams = set(prior_parsed["excluded_writer_families"])
        eff_tier = prior_parsed["min_tier"]

    fams.update(extra_fams)
    if substantive_block and block_family is not None:
        fams.add(block_family)
    if inc_tier is not None:
        eff_tier = inc_tier if eff_tier is None else max(eff_tier, inc_tier)

    out = {"excluded_writer_families": sorted(fams)}
    if eff_rev is not None:
        out["spec_revision"] = eff_rev
    if eff_tier is not None:
        out["min_tier"] = _CLASS_BY_ORDER[eff_tier]
    return out

def escalate_min_tier_for_substantive_failures(base_tier, substantive_failure_count, prior=None):
    """Raise the writer floor one tier per substantive failure, up to L; a prior floor never drops."""
    base = _parse_tier(base_tier)
    if base is None:
        raise ValueError("invalid base_tier")
    if type(substantive_failure_count) is not int or substantive_failure_count < 0:
        raise ValueError("invalid substantive_failure_count")
    if substantive_failure_count == 0:
        return update_writer_stickiness(prior)
    raised = _CLASS_BY_ORDER[min(base + substantive_failure_count, COMPLEXITY_ORDER["L"])]
    return update_writer_stickiness(prior, raised_min_tier=raised)

def _resolve_node_writer_stickiness(node, extra_stickiness=None):
    """Extract and monotonically merge writer stickiness from node and optional extra state."""
    node_rev = None
    if "spec_revision" in node:
        node_rev = _norm_str(node.get("spec_revision"))
        if node_rev is None:
            return "invalid_writer_stickiness", frozenset(), None
    node_excl = frozenset()
    if "excluded_writer_families" in node:
        parsed_excl = _parse_writer_family_list(node.get("excluded_writer_families"))
        if parsed_excl is None:
            return "invalid_excluded_writer_families", frozenset(), None
        node_excl = parsed_excl
    node_min_tier = None
    for field in ("min_tier", "min_model_tier"):
        if field in node:
            parsed_t = _parse_tier(node.get(field))
            if parsed_t is None:
                return "invalid_min_tier", frozenset(), None
            node_min_tier = parsed_t if node_min_tier is None else max(node_min_tier, parsed_t)

    sources = []
    for raw_src in (node.get("prior_writer_stickiness"), node.get("writer_stickiness"), extra_stickiness):
        if raw_src is None:
            continue
        parsed_src, ok = _parse_stickiness_obj(raw_src)
        if not ok:
            return "invalid_writer_stickiness", frozenset(), None
        sources.append(parsed_src)

    eff_excl = set(node_excl)
    eff_tier = node_min_tier
    for src in sources:
        src_rev = src["spec_revision"]
        if src_rev is not None and node_rev is not None and src_rev != node_rev:
            continue
        eff_excl.update(src["excluded_writer_families"])
        if src["min_tier"] is not None:
            eff_tier = src["min_tier"] if eff_tier is None else max(eff_tier, src["min_tier"])
    return None, frozenset(eff_excl), eff_tier

def _positive_count(mapping, key):
    val = mapping.get(key, 0) if isinstance(mapping, Mapping) else 0
    return val if type(val) is int and val > 0 else 0

def _limit_number(config, key):
    if not isinstance(config, dict):
        return None
    limits = config.get("limits")
    if not isinstance(limits, dict):
        return None
    entry = limits.get(key)
    if not isinstance(entry, dict):
        return None
    val = entry.get("value")
    return val if _is_finite_number(val) and val >= 0 else None

def _disabled_model_set(routing):
    raw = routing.get("disabled_models")
    if raw is None:
        return frozenset()
    if not isinstance(raw, list):
        return None
    disabled = set()
    for item in raw:
        source = item if isinstance(item, str) else item.get("model") if isinstance(item, dict) else None
        norm = _norm_str(source)
        if norm is None:
            return None
        disabled.add(norm.lower())
    return frozenset(disabled)

def _normalize_model(model, disabled_models):
    norm = _norm_str(model)
    if norm is None:
        return None
    low = norm.lower()
    if low in BANNED_MODEL_EFFORT or "fast" in low or low in disabled_models:
        return None
    return norm

def _resolve_rating_effort(effort, risk):
    if isinstance(effort, dict):
        mapped = _ROUTE_RISK_TO_EFFORT.get(risk) if isinstance(risk, str) else None
        if mapped is not None and validate(effort, RISK_EFFORT):
            return effort[mapped], effort["normal"]
        return None, None
    normalized = _normalize_model(effort, ())
    return normalized, normalized

def _validate_work_kinds(obj):
    if "work_kinds" not in obj:
        return None, frozenset()
    raw = obj["work_kinds"]
    if not validate(raw, WORK_KINDS):
        return "invalid_work_kinds", None
    return None, frozenset(raw)

def _work_kind_rank(rating, node_work_kinds):
    if not node_work_kinds:
        return 0
    raw = rating.get("work_kinds")
    return 0 if raw and not node_work_kinds.isdisjoint(raw) else 1

def _validate_constraint_value(constraint):
    if isinstance(constraint, str) and constraint in ("any", "local_only"):
        return None, constraint
    alias = constraint[5:] if isinstance(constraint, str) and constraint.startswith("host:") else ""
    if alias and alias == alias.strip() and not any(ch.isspace() for ch in alias) and _local_token_ok(alias):
        return None, constraint
    return "invalid_placement_constraint", None

def _valid_constraint_token(token):
    return (isinstance(token, str) and bool(token) and token == token.strip() and not token.startswith("-")
            and not _space_or_ctrl(token) and ":" not in token and "@" not in token)

def parse_run_placement_constraint(constraint):
    """Validate and parse a per-run placement or lane constraint (fail-closed)."""
    if (not isinstance(constraint, str) or not constraint or constraint != constraint.strip()
            or _space_or_ctrl(constraint)):
        return "invalid_placement_constraint", None
    if constraint == "any":
        return None, ("any", None)
    if constraint == "local_only":
        return None, ("placement", "local")
    for prefix, kind in (("host:", "placement"), ("lane:", "lane")):
        if constraint.startswith(prefix):
            token = constraint[len(prefix):]
            if _valid_constraint_token(token) and (kind == "lane" or _local_token_ok(token)):
                return None, (kind, token)
            return "invalid_placement_constraint", None
    if ":" in constraint:
        return "invalid_placement_constraint", None
    if "@" in constraint:
        parts = constraint.split("@")
        if len(parts) == 2 and all(_valid_constraint_token(part) for part in parts) and _local_token_ok(parts[1]):
            return None, ("agent_placement", tuple(parts))
        return "invalid_placement_constraint", None
    if (_valid_constraint_token(constraint) and _local_token_ok(constraint)
            and constraint.lower() not in ("any", "local_only")):
        return None, ("auto", constraint)
    return "invalid_placement_constraint", None

def _resolve_run_constraint_lanes(parsed, raw_lanes):
    kind, val = parsed
    if kind == "any":
        return None, None
    lanes = [lane for lane in (raw_lanes or ()) if isinstance(lane, dict)]
    field = {"placement": "placement", "lane": "id"}.get(kind)
    if field is not None:
        matched = [lane for lane in lanes if _norm_str(lane.get(field)) == val]
    elif kind == "agent_placement":
        agent, place = val
        matched = [lane for lane in lanes if _norm_str(lane.get("agent")) == agent and _norm_str(lane.get("placement")) == place]
    elif kind == "auto":
        by_place = [lane for lane in lanes if _norm_str(lane.get("placement")) == val]
        by_id = [lane for lane in lanes if _norm_str(lane.get("id")) == val]
        if by_place and by_id and {_norm_str(lane.get("id")) for lane in by_place} != {_norm_str(lane.get("id")) for lane in by_id}:
            return "ambiguous_placement_constraint", None
        matched = by_place or by_id
    else:
        return "invalid_placement_constraint", None
    return (None, matched) if matched else ("unknown_placement_constraint", None)

def check_route_satisfies_constraint(consumed, placement_constraint, lanes_cfg):
    """Verify a consumed route decision satisfies placement_constraint against lanes_cfg (fail-closed)."""
    err, parsed = parse_run_placement_constraint(placement_constraint)
    if err is not None:
        return err
    if parsed[0] == "any":
        return None
    if not _valid_lanes_config(lanes_cfg):
        return "invalid_lanes_config"
    res_err, matched = _resolve_run_constraint_lanes(parsed, lanes_cfg.get("lanes"))
    if res_err is not None:
        return res_err
    lane_id = consumed.get("lane") if isinstance(consumed, Mapping) else None
    placement = consumed.get("placement") if isinstance(consumed, Mapping) else None
    agent = consumed.get("agent") if isinstance(consumed, Mapping) else None
    for lane in matched:
        if ( _norm_str(lane.get("id")) == lane_id and _norm_str(lane.get("placement")) == placement
            and _norm_str(lane.get("agent")) == agent ):
            return None
    return "route_placement_constraint_mismatch"

def _index_stage_register(entries):
    if not isinstance(entries, list):
        return None
    by_name = {}
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        name = _norm_str(entry.get("name"))
        if name is None or name in by_name:
            return None
        err, _ = _validate_constraint_value(entry.get("placement_constraint"))
        if err is not None:
            return None
        by_name[name] = entry
    return by_name

def _seen_duplicate(items, field):
    seen = set()
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict):
            continue
        item_id = _norm_str(item.get(field))
        if item_id is None:
            continue
        if item_id in seen:
            return True
        seen.add(item_id)
    return False

def _has_duplicate_lane_ids(lanes_cfg):
    lanes = lanes_cfg.get("lanes") if isinstance(lanes_cfg, dict) else None
    return _seen_duplicate(lanes, "id")

def _valid_lanes_config(lanes_cfg):
    return validate(lanes_cfg, _LANES) and not _has_duplicate_lane_ids(lanes_cfg)

def _stage_name_from(explicit):
    if isinstance(explicit, str):
        return _norm_str(explicit)
    if isinstance(explicit, dict):
        return _norm_str(explicit.get("name"))
    return None

def _resolve_stage_constraint(node, lanes_cfg):
    """Allow-list gate: resolve stage placement constraint strictly from trusted stage register."""
    lane_register = None
    if isinstance(lanes_cfg, dict) and "stages" in lanes_cfg:
        raw_lane_stages = lanes_cfg["stages"]
        if not isinstance(raw_lane_stages, list):
            return "invalid_stage", None
        lane_register = _index_stage_register(raw_lane_stages)
        if lane_register is None:
            return "invalid_stage", None
    if not lane_register:
        return "stage_required", None
    node_stage_names = None
    if "stages" in node:
        raw_node_stages = node["stages"]
        if not isinstance(raw_node_stages, list) or not raw_node_stages:
            return "invalid_stage", None
        node_stage_names, seen_names = [], set()
        for entry in raw_node_stages:
            if isinstance(entry, dict) and "placement_constraint" in entry:
                return "invalid_placement_constraint", None
            name = _norm_str(entry.get("name")) if isinstance(entry, dict) else None
            if name is None or name in seen_names:
                return "invalid_stage", None
            if name not in lane_register:
                return "unregistered_stage", None
            seen_names.add(name)
            node_stage_names.append(name)
    if "stage" in node:
        explicit = node["stage"]
        if isinstance(explicit, dict) and "placement_constraint" in explicit:
            return "invalid_placement_constraint", None
        stage_name = _stage_name_from(explicit)
        if stage_name is None or (node_stage_names is not None and stage_name not in node_stage_names):
            return "invalid_stage", None
    elif node_stage_names is None:
        return "stage_required", None
    elif len(node_stage_names) > 1:
        return "ambiguous_stage", None
    else:
        stage_name = node_stage_names[0]
    if stage_name not in lane_register:
        return "unregistered_stage", None
    return None, lane_register[stage_name]["placement_constraint"]

def _writer_actual_verified(writer):
    """Allow-list gate: return True ONLY when actual_family carries an explicit trusted non-conflicting verified marker."""
    has_marker = writer.get("verified") is True or writer.get("actual_verified") is True
    if not has_marker:
        return False
    if "verified" in writer and writer["verified"] is not True:
        return False
    if "actual_verified" in writer and writer["actual_verified"] is not True:
        return False
    if "status" in writer:
        status = _norm_str(writer.get("status"))
        if status is None or status.lower() != "verified":
            return False
    source = _norm_str(writer.get("verified_by"))
    if source is None or source.lower() not in TRUSTED_VERIFICATION_SOURCES:
        return False
    return True

def _resolve_forbidden_families(writer, routing):
    if not isinstance(writer, dict):
        return "writer_group_unknown", None
    actual, families, inferred = writer.get("actual_family"), writer.get("actual_families", ()), None
    if "actual_families" in writer and not _family_seq_ok(families):
        return "writer_group_unknown", None
    if "served_model" in writer or "model" in writer:
        inferred, error = _resolve_claimed_and_model(actual, writer.get("served_model", writer.get("model")))
        if error is not None:
            return error, None
        actual = inferred
    if actual is not None and not _valid_family(actual):
        return "writer_group_unknown", None
    if actual is not None and families and actual not in families:
        return "contradictory_writer_family", None
    if _writer_actual_verified(writer) and (families or actual is not None):
        return None, frozenset(families if families else {actual})
    group, groups = writer.get("group"), routing.get("groups")
    if not isinstance(group, str) or not group.strip() or not isinstance(groups, dict) or group not in groups:
        return "writer_group_unknown", None
    group_families = groups[group]
    if not _family_seq_ok(group_families, (list,)):
        return "writer_group_unknown", None
    forbidden = set(group_families)
    if inferred is not None:
        forbidden.add(inferred)
    requested = writer.get("requested_family")
    if requested not in (None, ""):
        if _valid_family(requested):
            forbidden.add(requested)
        elif not (isinstance(requested, str) and requested.strip().lower() in ("unknown", "unverified")):
            return "writer_group_unknown", None
    return None, frozenset(forbidden)

def _launch_model_banned(value, disabled):
    if disabled is None:
        return False
    if _normalize_model(value, disabled) is None:
        return True
    qualified = parse_qualified_launch_model(value)
    return qualified is not None and _normalize_model(qualified[2], disabled) is None

# Bare names and auto/... have no provider segment, so Codex sends them to a paid gateway group.
_UNQUALIFIED_PROVIDER_TOKENS = frozenset({"auto", "fast", "default", "inherit", "group"})

def _auto_launch(value):
    return type(value) is str and (value == "auto" or value.startswith("auto/"))

def _has_provider_prefix(value):
    if type(value) is not str or _auto_launch(value):
        return False
    parsed = parse_qualified_launch_model(value)
    if parsed is not None:
        prefix, provider, launch = parsed
        if not prefix or not provider or not launch:
            return False
        if prefix in _UNQUALIFIED_PROVIDER_TOKENS or provider in _UNQUALIFIED_PROVIDER_TOKENS:
            return False
        if "fast" in prefix or "fast" in provider:
            return False
        return True
    return bool(value.startswith("group/") and valid_launch_model(value, "model"))

def _partition_launch_models(routing, lanes=None):
    """Split bad launch_model entries into invalid vs codex-unqualified ids."""
    disabled = _disabled_model_set(routing) if isinstance(routing, dict) else None
    invalid, unqualified = [], []
    ratings = routing.get("ratings") if isinstance(routing, dict) else None
    for index, rating in enumerate(ratings if isinstance(ratings, list) else ()):
        if not isinstance(rating, dict) or "launch_model" not in rating:
            continue
        value = rating["launch_model"]
        name = _norm_str(rating.get("id")) or f"ratings[{index}]"
        codex = rating.get("agent") == "codex"
        invalid_shape = (
            not valid_launch_model(value, rating.get("model"))
            or _launch_model_banned(value, disabled)
        )
        if codex and _auto_launch(value):
            unqualified.append(name)
        elif invalid_shape:
            invalid.append(name)
        elif codex and not _has_provider_prefix(value):
            unqualified.append(name)
    lane_items = lanes.get("lanes") if isinstance(lanes, dict) else None
    for index, lane in enumerate(lane_items if isinstance(lane_items, list) else ()):
        if not isinstance(lane, dict) or lane.get("agent") != "codex" or "launch_model" not in lane:
            continue
        if _has_provider_prefix(lane["launch_model"]):
            continue
        unqualified.append(_norm_str(lane.get("id")) or f"lanes[{index}]")
    return invalid, unqualified

def _invalid_launch_models(routing):
    return _partition_launch_models(routing)[0]

def _unqualified_launch_models(routing, lanes=None):
    return _partition_launch_models(routing, lanes)[1]

def _rating_launch_unqualified(rating):
    """True when this codex rating's own launch_model has no provider prefix."""
    if not isinstance(rating, Mapping) or rating.get("agent") != "codex" or "launch_model" not in rating:
        return False
    value = rating.get("launch_model")
    if _auto_launch(value):
        return True
    if not valid_launch_model(value, rating.get("model")):
        return False
    return not _has_provider_prefix(value)

def _unqualified_for_node(routing, lanes, node_type):
    """Unqualified codex launch ids for this node's ratings and the lanes those ratings use."""
    ratings = routing.get("ratings") if isinstance(routing, dict) else None
    scoped, agents = [], set()
    for rating in ratings if isinstance(ratings, list) else ():
        if isinstance(rating, dict) and rating.get("task_type") == node_type:
            scoped.append(rating)
            if isinstance(rating.get("agent"), str):
                agents.add(rating["agent"])
    lane_items = lanes.get("lanes") if isinstance(lanes, dict) else None
    if isinstance(lane_items, list):
        scoped_lanes = {"lanes": [
            lane for lane in lane_items
            if isinstance(lane, dict) and isinstance(lane.get("agent"), str) and lane.get("agent") in agents
        ]}
    else:
        scoped_lanes = None
    return _partition_launch_models({"ratings": scoped}, scoped_lanes)[1]

def load_config(config_dir=None, example_dir=None, env=None, *, enforce_launch_qualification=True, model_free=False, _repo_policy=_UNSET):
    """Load operator routing config and expose the first unreadable required file.

    Catalog-wide launch qualification stays on for preflight. The CLI route command
    turns it off and lets route() check only the rating chosen for that node.
    """
    from .readings import load_readings_map

    config = {}
    for name in (("lanes", "limits") if model_free else ("routing", "lanes", "limits")):
        try:
            config[name] = load_json_config( f"{name}.json", config_dir=config_dir, example_dir=example_dir, env=env,
                fallback_to_example=example_dir is not None, required=True, )
        except ConfigFileError as exc:
            return {"reason": str(exc)}
        if name == "routing":
            _, ban_err = parse_native_cloud_local_ban(config[name], default_when_missing=True)
            if ban_err is not None:
                return {"reason": ban_err}
            if "native_cloud_local_ban" not in config[name]:
                config[name] = {
                    **config[name],
                    "native_cloud_local_ban": {
                        agent: list(roles) for agent, roles in DEFAULT_NATIVE_CLOUD_LOCAL_BAN_CONFIG.items()
                    },
                }
        if name == "routing" and (invalid := _invalid_launch_models(config[name])):
            return {"reason": f"invalid_launch_model ({', '.join(invalid)})"}
        if enforce_launch_qualification and name == "routing" and (unqualified := _unqualified_launch_models(config[name])):
            return {"reason": f"launch_model_unqualified ({', '.join(unqualified)})"}
        if enforce_launch_qualification and name == "lanes" and (unqualified := _unqualified_launch_models(None, config[name])):
            return {"reason": f"launch_model_unqualified ({', '.join(unqualified)})"}
        if name == "limits":
            limits = config[name]
            plane_caps, plane_error = _parse_plane_caps(limits)
            if plane_error:
                return {"reason": plane_error}
            if (not _parse_inflight_cap_map(limits, LANE_INFLIGHT_CAP_KEY, min_val=0)[1]
                    or not _parse_inflight_cap_map(limits, PLACEMENT_INFLIGHT_CAP_KEY, min_val=1)[1]):
                return {"reason": "invalid threshold in limits.json"}
            if (not parse_remote_load_limits(limits)[1] or not parse_local_load_limits(limits)[1]
                    or not parse_placement_exec_hosts(limits)[1]):
                return {"reason": "invalid threshold in limits.json"}
            if "cloud" not in plane_caps:
                _, host_mapped_err = _parse_host_mapped_placements(limits)
                if host_mapped_err is not None:
                    return {"reason": host_mapped_err}
    local_dir = resolve_config_dir(config_dir, env)
    config["config_dir"] = str(local_dir)
    try:
        config["settings"] = read_optional_config_object(local_dir / "config.json")
    except ConfigFileError as exc:
        return {"reason": str(exc)}
    config["repo_policy"] = (load_repo_policy(config_dir=local_dir, example_dir=example_dir, settings=config["settings"])
                             if _repo_policy is _UNSET else _repo_policy)
    if model_free:
        return config
    readings_map = load_readings_map(local_dir / "readings-map.json")
    if not readings_map.get("valid"):
        return {"reason": readings_map.get("reason", "invalid readings-map.json")}
    config["readings_map"] = readings_map
    from . import cursor_cloud, orca_remote

    config["cursor_environments"] = cursor_cloud.review_environments(local_dir)
    orca_cfg, _ = orca_remote.load_orca_remote_config(config_dir=local_dir, check_exec=False)
    config["orca_remote"] = orca_cfg
    return config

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
    if placement not in DELIVERABLE_REVIEW_PLACEMENTS:
        return False
    if placement in ("local", "agy_cloud", "agy_native_cloud", "claude_cloud", "codex_cloud"):
        return True
    return orca_config is not None and lane.get("agent") in orca_config.agents

def _placement_banned(agent, placement, routing):
    norm_agent, norm_placement = _norm_str(agent), _norm_str(placement)
    if norm_agent is None or norm_placement is None:
        return False
    low_agent, low_placement = norm_agent.lower(), norm_placement.lower()
    allowed = BASE_AGENT_ALLOWED_PLACEMENTS.get(low_agent)
    if allowed is not None and low_placement not in allowed:
        return True
    extra = routing.get("agent_placement_bans")
    if not isinstance(extra, list):
        return False
    for entry in extra:
        ban_agent = _norm_str(entry.get("agent")) if isinstance(entry, dict) else None
        ban_place = _norm_str(entry.get("placement")) if isinstance(entry, dict) else None
        if ban_agent and ban_place and ban_agent.lower() == low_agent and ban_place.lower() == low_placement:
            return True
    return False

def _routing_window_spec(routing, acct_type):
    custom = routing.get("account_windows") if isinstance(routing, dict) else None
    if isinstance(routing, dict) and "account_windows" in routing:
        if not isinstance(custom, dict) or not isinstance(custom.get(acct_type), dict):
            return None
        spec = custom[acct_type]
        if not valid_object(spec, ("required", "optional"), ("source",)):
            return None
        req = spec.get("required")
        opt = spec.get("optional")
        if ( isinstance(req, (list, tuple)) and isinstance(opt, (list, tuple))
            and all(_norm_str(k) is not None for k in req) and all(_norm_str(k) is not None for k in opt) ):
            return tuple(req), tuple(opt)
        return None
    default = DEFAULT_ACCOUNT_WINDOWS[acct_type]
    return default["required"], default["optional"]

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

def _window_storage_key(req_key: str) -> str:
    if type(req_key) is str:
        mapped = _WINDOW_STORAGE_ALIASES.get(req_key.strip().lower())
        if mapped is not None:
            return mapped
    return req_key

def _agy_window_value(account, windows, req_key: str):
    if "/" not in req_key:
        return None
    group, win = req_key.rsplit("/", 1)
    if _norm_str(account.get("group")) != group:
        return None
    win_low = win.lower()
    if win_low in ("5h", "5 hours"):
        return windows.get("5h")
    if win_low in ("weekly", "7d", "7 days"):
        return windows.get("7d")
    return None

def _window_value(account, windows, req_key: str):
    if req_key in STANDARD_ACCOUNT_WINDOW_KEYS:
        return windows.get(req_key)
    if req_key == "weekly":
        return windows.get("7d")
    if "/" in req_key:
        return _agy_window_value(account, windows, req_key)
    return windows.get(_window_storage_key(req_key))

def _window_allowed(required, optional):
    allowed = set(STANDARD_ACCOUNT_WINDOW_KEYS)
    allowed.update(_window_storage_key(key) for key in required + optional)
    return allowed

def _account_family_for_model(account, model, readings_map):
    lane = _norm_str(account.get("lane"))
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

_EXTENDED_SUBSCRIPTION_WINDOWS = frozenset({"30d", "total_credits", "credits", "extra_credits"})

def _window_spec_for_account(account, routing, readings_map=None):
    paid = account.get("paid")
    if paid is False:
        lane = _norm_str(account.get("lane"))
        if lane is None:
            return _routing_window_spec(routing, "subscription")
        if isinstance(readings_map, dict) and not readings_map.get("valid"):
            return None
        from .readings import subscription_required_windows

        global_spec = _routing_window_spec(routing, "subscription")
        if global_spec is None:
            return None
        windows = account.get("windows")
        req = subscription_required_windows(lane, readings_map=readings_map, windows=windows)
        if (isinstance(routing, dict) and "account_windows" in routing
                and (lane == "deepseek"
                     or (req and any(_window_storage_key(key) in _EXTENDED_SUBSCRIPTION_WINDOWS for key in req)))):
            spec = _lane_subscription_spec(lane, global_spec, readings_map, windows)
            if spec is None or not isinstance(windows, dict) or not windows.keys() <= set(spec[0] + spec[1]):
                return None
            return spec
        return (req, global_spec[1]) if req else None
    return _routing_window_spec(routing, "paid") if paid is True else None

def _lane_subscription_spec(lane, global_spec, readings_map, windows=None):
    """Per-lane subscription window spec, or None to fall back to the global spec.

    The lane's required windows must be a non-empty subset of the keys the global subscription spec
    allows; the remaining global keys become optional for the lane.
    """
    if (_norm_str(lane) is None or not isinstance(readings_map, dict) or readings_map.get("valid") is not True
            or type(global_spec) is not tuple or len(global_spec) != 2):
        return None
    from .readings import subscription_required_windows

    req = subscription_required_windows(lane, readings_map, windows=windows)
    g_req, g_opt = global_spec
    if (type(req) is not tuple or not req or any(_norm_str(key) is None for key in req)
            or type(g_req) is not tuple or type(g_opt) is not tuple
            or any(_norm_str(key) is None for key in g_req + g_opt)):
        return None
    # Only the global subscription keys themselves count, exactly as returned (before any alias
    # normalization); the standard keys (e.g. balance) do not. Repeated keys collapse to one.
    if not set(req).issubset(set(g_req + g_opt)):
        return None
    global_keys = tuple(dict.fromkeys(_window_storage_key(key) for key in g_req + g_opt))
    req = tuple(dict.fromkeys(_window_storage_key(key) for key in req))
    return req, tuple(key for key in global_keys if key not in req)

def _lane_subscription_windows(raw, windows, spec):
    """Validate subscription windows against a lane spec; return the kept windows or None (fail closed)."""
    required, optional = spec
    if not isinstance(windows, dict) or not windows:
        return None
    if any(key not in required and key not in optional for key in windows):
        return None
    if any(not _is_nonneg_finite_number(windows.get(key)) for key in required):
        return None
    kept = {}
    for key, value in windows.items():
        if value is None:
            if key in required:
                return None
            continue
        if not _is_nonneg_finite_number(value):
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
    spec = _window_spec_for_account(account, routing, readings_map=readings_map)
    if not isinstance(windows, dict) or not windows or spec is None:
        return None
    required, optional = spec
    if (account.get("paid") is True and "balance" in optional
            and _lane_requires_balance(account.get("lane"), readings_map)):
        required += ("balance",)
    # Recovering rows from a previously unusable snapshot must not admit a corrupt observation.
    if recovering_from_bad_identity and account.get("paid") is False and any(
            value is not None and not _is_nonneg_finite_number(value) for value in windows.values()):
        return None
    if any(key not in _window_allowed(required, optional) for key in windows):
        return None
    found = []
    for key, required_key in [(key, True) for key in required] + [(key, False) for key in optional]:
        val = _window_value(account, windows, key)
        if val is None and not required_key:
            continue
        if not _is_nonneg_finite_number(val):
            return None
        if not required_key and _window_storage_key(key) == "extra_credits":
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
    raw_map = routing.get("group_members")
    if _norm_str(group) is None or not validate(raw_map, MEMBERS) or group not in raw_map:
        return None
    entry = raw_map[group]
    if isinstance(entry, dict):
        entry = entry.get("accounts")
    if not isinstance(entry, list) or not entry:
        return None
    members = []
    seen = set()
    for item in entry:
        norm = _norm_str(item)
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
    if not validate(routing, _EXTENDED_ROUTING) or not isinstance(routing.get("paid_accounts"), dict):
        return None
    if not validate(routing["paid_accounts"], PAID_REGISTER):
        return None
    if any(group not in routing["groups"] for group in routing["paid_accounts"]):
        return None
    groups = []
    for group, names in routing["paid_accounts"].items():
        if _norm_str(group) is None or not isinstance(names, list) or not names:
            return None
        if any(_norm_str(name) is None for name in names) or len(set(names)) != len(names):
            return None
        groups.append((group, tuple(names)))
    return PaidRegister(tuple(groups)) if groups else None

def parse_windows_spec(routing):
    if not validate(routing, _EXTENDED_ROUTING):
        return None
    if "account_windows" in routing:
        specs = routing["account_windows"]
        if not validate(specs, WINDOWS):
            return None
    result = []
    for paid in (False, True):
        spec = _window_spec_for_account({"paid": paid}, routing)
        if spec is None or (not paid and not spec[0]) or len(set(spec[0] + spec[1])) != len(spec[0] + spec[1]):
            return None
        result.append(spec)
    return tuple(result)

def _unknown_subscription_allowed_windows(raw, global_spec, readings_map):
    lane_spec = _lane_subscription_spec(raw.get("lane"), global_spec, readings_map, windows=raw.get("windows"))
    if lane_spec is not None:
        return lane_spec[0] + lane_spec[1]
    return tuple(dict.fromkeys(_window_storage_key(key) for key in global_spec[0] + global_spec[1]))

def _subscription_windows_without_nulls(windows, allowed_keys):
    """Drop missing values and reject unrecognized keys or invalid observations."""
    if type(windows) is not dict:
        return None
    kept = {}
    for key, value in windows.items():
        if key not in allowed_keys:
            return None
        if value is None:
            continue
        if not _is_nonneg_finite_number(value):
            return None
        kept[key] = value
    return kept

_ORCA_OAUTH_ACCOUNT_SOURCE = "orca_oauth"

def _is_trusted_local_oauth_lane(lane):
    return (isinstance(lane, Mapping) and lane.get("agent") == "codex"
            and lane.get("key") == "oauth" and lane.get("placement") in ("local", "codex_cloud", "remote-a"))

def _is_invalid_oauth_lane(lane):
    return isinstance(lane, Mapping) and lane.get("key") == "oauth" and not _is_trusted_local_oauth_lane(lane)

def _account_source_matches_lane(trusted_oauth_lane, account):
    is_oauth_row = isinstance(account, Mapping) and account.get("account_source") == _ORCA_OAUTH_ACCOUNT_SOURCE
    return is_oauth_row if trusted_oauth_lane else not is_oauth_row

def _index_raw_reading_rows(accounts):
    """Map unique valid-identity (lane, account, group) keys to raw rows (None on duplicates)."""
    indexed = {}
    for row in accounts:
        if _valid_reading_identity(row):
            rkey = (row["lane"], row["account"], row["group"])
            indexed[rkey] = None if rkey in indexed else row
    return indexed

def _oauth_shadow_lanes(rating_group, members, lane_list, parsed_accounts, raw_rows_by_key):
    if not members or not parsed_accounts:
        return frozenset()
    trusted_oauth_lanes = frozenset(
        lane_name
        for lane in lane_list
        if _is_trusted_local_oauth_lane(lane)
        and lane.get("status") == "live"
        and (lane_name := _norm_str(lane.get("account_lane", lane.get("agent")))) is not None
    )
    if not trusted_oauth_lanes:
        return frozenset()
    member_set = frozenset(members)
    active = set()
    for item in parsed_accounts:
        if (item.group == rating_group and item.paid is False
                and item.account in member_set and item.lane in trusted_oauth_lanes):
            raw = raw_rows_by_key.get((item.lane, item.account, item.group))
            if raw is not None and raw.get("account_source") == _ORCA_OAUTH_ACCOUNT_SOURCE:
                active.add(item.lane)
    return frozenset(active)

def _is_oauth_shadow_row(row, rating_group, member_set, invalid_accounts, active_lanes):
    return (bool(active_lanes) and _valid_reading_identity(row)
            and row.get("group") == rating_group and row.get("paid") is False
            and "account_source" not in row and row.get("lane") in active_lanes
            and row.get("account") not in member_set and row.get("account") not in invalid_accounts)

def _paid_gate_blocked(
    paid_item, parsed_accounts, unread_rows, rating_group,
    routing, paid_register, windows_spec, readings_map,
    lane_list, invalid_accounts, raw_rows_by_key,
):
    members = _trusted_group_members(routing, rating_group)
    active_lanes = _oauth_shadow_lanes(rating_group, members, lane_list, parsed_accounts, raw_rows_by_key)
    if active_lanes:
        member_set = frozenset(members)
        eff_unread = tuple(
            row for row in unread_rows
            if not _is_oauth_shadow_row(row, rating_group, member_set, invalid_accounts, active_lanes)
        )
        eff_accounts = tuple(
            item for item in parsed_accounts
            if not ((raw := raw_rows_by_key.get((item.lane, item.account, item.group))) is not None
                    and _is_oauth_shadow_row(raw, rating_group, member_set, invalid_accounts, active_lanes))
        )
    else:
        eff_accounts, eff_unread = parsed_accounts, unread_rows
    return (
        any(_may_be_unread_subscription(row, rating_group) for row in eff_unread)
        or not may_choose_paid(
            paid_item, eff_accounts, members, paid_register, windows_spec,
            routing.get("groups"), readings_map=readings_map,
        )
    )

def _schema_view(raw, routing, readings_map):
    """Row as checked by the ACCOUNT schema: lane-allowed None windows and valid account_source are dropped, everything else as-is."""
    if not isinstance(raw, dict):
        return raw
    view = raw
    if "account_source" in view and view["account_source"] == _ORCA_OAUTH_ACCOUNT_SOURCE:
        view = {key: value for key, value in view.items() if key != "account_source"}
    if view.get("paid") is not False or not isinstance(view.get("windows"), dict):
        return view
    global_spec = _window_spec_for_account({"paid": False}, routing)
    if global_spec is None:
        return view
    if view.get("state") == "unknown":
        droppable = _unknown_subscription_allowed_windows(view, global_spec, readings_map)
    else:
        lane_spec = _lane_subscription_spec(view.get("lane"), global_spec, readings_map, windows=view.get("windows"))
        if lane_spec is None:
            return view
        droppable = lane_spec[1]
    kept = {key: value for key, value in view["windows"].items() if value is not None or key not in droppable}
    return dict(view, windows=kept)

def parse_accounts(raw_list, routing, lanes_cfg=None, now=None, readings_map=None):
    if (not isinstance(raw_list, list) or not raw_list
            or not validate([_schema_view(raw, routing, readings_map) for raw in raw_list],
                            {"type": "list", "item": ACCOUNT, "unique": True, "min": 1})
            or not _valid_lanes_config(lanes_cfg)):
        return None
    now_dt = _time(now) if now is not None else None
    if now is not None and now_dt is None:
        return None
    specs = parse_windows_spec(routing)
    lanes = lanes_cfg.get("lanes") if isinstance(lanes_cfg, dict) else None
    groups = routing.get("groups") if isinstance(routing, dict) else None
    if (specs is None or not isinstance(raw_list, list) or not raw_list
            or not isinstance(lanes, list) or not lanes or not validate(groups, GROUPS) or not groups):
        return None
    if any(_norm_str(group) is None or not isinstance(families, list) or not families
           or any(not _valid_family(family) for family in families)
           or len(set(families)) != len(families) for group, families in groups.items()):
        return None
    account_lanes = {entry.get("account_lane", entry.get("agent")) for entry in lanes
                     if isinstance(entry, dict) and _norm_str(entry.get("account_lane", entry.get("agent"))) is not None}
    readings = []
    for raw in raw_list:
        windows = raw.get("windows") if isinstance(raw, dict) else None
        required, optional = specs[raw["paid"]] if isinstance(raw, dict) and _is_exact_bool(raw.get("paid")) else ((), ())
        lane_spec = (_lane_subscription_spec(raw.get("lane"), specs[False], readings_map, windows=windows)
                     if isinstance(raw, dict) and raw.get("paid") is False else None)
        if (not validate(_schema_view(raw, routing, readings_map), ACCOUNT) or _reading_identity_bad(raw)
                or raw["lane"] not in account_lanes or raw.get("family") not in groups.get(raw["group"], ())
                or not _valid_family(raw.get("family")) or not _is_exact_bool(raw.get("paid"))
                or raw.get("state") not in ("enough", "exhausted", "unknown")):
            return None
        if raw["paid"] is False and raw["state"] == "unknown":
            allowed_keys = _unknown_subscription_allowed_windows(raw, specs[False], readings_map)
            kept = _subscription_windows_without_nulls(windows, allowed_keys)
            if kept is None:
                return None
        elif lane_spec is not None:
            kept = _lane_subscription_windows(raw, windows, lane_spec)
            if kept is None:
                return None
        elif _exhausted_empty_paid(raw, windows, required):
            kept = {}
        elif (not isinstance(windows, dict) or not windows
                or any(key not in _window_allowed(required, optional) for key in windows)
                or any(not _is_nonneg_finite_number(_window_value(raw, windows, key)) for key in required)
                or any(not _is_nonneg_finite_number(value) for value in windows.values())):
            return None
        else:
            kept = windows
        eff_state = "unknown" if now_dt is not None and _reading_reset_stale(raw, now_dt) else raw["state"]
        if not kept and eff_state != "exhausted" and not (raw["paid"] is False and eff_state == "unknown"):
            return None
        readings.append(AccountReading(raw["lane"], raw["account"], raw["family"], raw["group"],
                                       raw["paid"], eff_state, tuple(sorted(kept.items()))))
    valid, invalid = _reading_violations(raw_list)
    if not valid or invalid:
        return None
    return tuple(readings)

def _parse_accounts_by_row(rows, invalid_accounts, routing, lanes_cfg, now, readings_map):
    """Return (readings, unreadable rows): a row parse_accounts refuses is left out, not the others."""
    parsed = parse_accounts(rows, routing, lanes_cfg, now=now, readings_map=readings_map)
    if parsed is not None:
        return parsed, ()
    readings, unread = [], []
    for row in rows:
        single = parse_accounts([row], routing, lanes_cfg, now=now, readings_map=readings_map)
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
    if not _valid_repo_policy_schema(policy) or (legacy_policy is not None and not _valid_legacy_policy_schema(legacy_policy)):
        return None
    embedded = policy.get("legacy_policy")
    if legacy_policy is not None and "legacy_policy" in policy and legacy_policy != embedded:
        return None
    legacy = legacy_policy if legacy_policy is not None else embedded
    merged = merge_repo_policies(policy, legacy)
    if merged is None:
        return None
    repos = []
    denied = []
    for name, entry in merged["repos"].items():
        if _norm_str(name) is None:
            return None
        repos.append((name, not _entry_explicitly_allows_egress(entry)))
        denied_for_repo = policy_denied_placements(name, merged, legacy)
        if denied_for_repo:
            denied.append((name, tuple(sorted(denied_for_repo))))
    raw_prov = merged.get(REPO_PROVENANCE_KEY)
    provenance = (
        tuple(sorted((name, tag) for name, tag in raw_prov.items()
                     if _norm_str(name) is not None and type(tag) is str))
        if isinstance(raw_prov, dict)
        else ()
    )
    return RepoPolicy(tuple(sorted(repos)), tuple(sorted(denied)), provenance)

def _denied_placements_for_repo(effective_policy, repo, limits):
    name = _norm_str(repo)
    if effective_policy is None or name is None:
        return frozenset()
    hosts = limits.get("hosts", HOSTS_ABSENT) if isinstance(limits, Mapping) else HOSTS_ABSENT
    return deny_whole_hosts(dict(effective_policy.denied_placements).get(name, ()), hosts)

def parse_stage_register(lanes):
    if not validate(lanes, _STAGE_CONFIG) or _has_duplicate_lane_ids(lanes):
        return None
    indexed = _index_stage_register(lanes.get("stages"))
    if not indexed:
        return None
    return StageRegister(tuple((name, entry["placement_constraint"]) for name, entry in indexed.items()))

def parse_node_egress(node, lanes):
    if not validate(node, _EXTENDED_NODE) or not validate(lanes, _STAGE_CONFIG) or _has_duplicate_lane_ids(lanes):
        return None
    data = node.get("data")
    if not isinstance(data, dict) or data.get("no_model_read") != []:
        return None
    repo = _norm_str(node.get("repo"))
    if repo is None:
        return None
    for field in ("remote_repo", "target_repo"):
        value = node.get(field)
        if value is not None and value != "" and _norm_str(value) != repo:
            return None
    if "data_level" in node and node["data_level"] != "normal":
        return None
    if "host_verify" in (node.get("work_kinds") or ()):
        return None
    if data.get("repo_class") != "normal" or data.get("task_local_only") is not False:
        return None
    error, _ = _resolve_stage_constraint(node, lanes)
    if error is not None:
        return None
    stage = node.get("stage")
    if isinstance(stage, dict):
        stage = stage.get("name")
    elif stage is None:
        stage = node["stages"][0]["name"]
    return NodeEgressFacts(repo, stage, "normal", False, ())

_PAID_UNKNOWN_FALLBACK_GROUPS = frozenset()

def _unknown_subscription_reading(item):
    return item.paid is False and item.state == "unknown"

def may_choose_paid(account, accounts, members, paid_register, windows_spec, groups, readings_map=None):
    if (type(account) is not AccountReading or type(accounts) is not tuple
            or not accounts or any(type(item) is not AccountReading for item in accounts)
            or type(members) is not tuple or not members or any(_norm_str(name) is None for name in members)
            or len(set(members)) != len(members)
            or type(paid_register) is not PaidRegister or type(windows_spec) is not tuple or len(windows_spec) != 2):
        return False
    if any( _norm_str(item.lane) is None or _norm_str(item.account) is None
        or _norm_str(item.group) is None or not _valid_family(item.family)
        or not _is_exact_bool(item.paid) or item.state not in ("enough", "exhausted", "unknown")
        or type(item.windows) is not tuple
        or (not item.windows and not _exhausted_empty_reading(item, windows_spec)
            and not _unknown_subscription_reading(item))
        or any(type(window) is not tuple or len(window) != 2
               or _norm_str(window[0]) is None or not _is_nonneg_finite_number(window[1]) for window in item.windows)
        for item in (account,) + accounts ):
        return False
    if (type(paid_register.groups) is not tuple
            or any(type(entry) is not tuple or len(entry) != 2 or _norm_str(entry[0]) is None
                   or type(entry[1]) is not tuple or not entry[1] or any(_norm_str(name) is None for name in entry[1])
                   for entry in paid_register.groups)):
        return False
    if any(type(spec) is not tuple or len(spec) != 2
           or any(type(part) is not tuple or any(_norm_str(name) is None for name in part)
                  for part in spec) for spec in windows_spec):
        return False
    if account.lane == "deepseek" or account.family == "deepseek":
        return False
    if _lane_requires_balance(account.lane, readings_map) and "balance" not in dict(account.windows):
        return False
    for item in accounts:
        if not item.windows or item.group != account.group or (item.paid and item != account):
            continue
        lane_spec = (
            _lane_subscription_spec(item.lane, windows_spec[False], readings_map, windows=dict(item.windows))
            if item.paid is False else None
        )
        required, optional = lane_spec if lane_spec is not None else windows_spec[item.paid]
        names = tuple(name for name, _ in item.windows)
        if (len(set(names)) != len(names)
                or (not _unknown_subscription_reading(item) and not set(required).issubset(names))
                or any(name not in required + optional for name in names)):
            return False
    valid, invalid = _reading_violations(
        [{"lane": item.lane, "account": item.account, "group": item.group, "paid": item.paid} for item in accounts] )
    if not valid or invalid:
        return False
    if (not validate(groups, GROUPS) or account.group not in groups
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
    unavailable_states = ("exhausted", "unknown") if account.group in _PAID_UNKNOWN_FALLBACK_GROUPS else ("exhausted",)
    return (set(members) == {item.account for item in subscriptions}
            and all(item.state in unavailable_states for item in subscriptions))

def _exhausted_empty_reading(item, windows_spec):
    spec = windows_spec[True] if type(windows_spec) is tuple and len(windows_spec) == 2 else None
    return (item.paid is True and item.state == "exhausted" and type(spec) is tuple and len(spec) == 2
            and spec[0] == ())

def may_egress(node, policy, stages):
    if type(node) is not NodeEgressFacts or type(policy) is not RepoPolicy or type(stages) is not StageRegister:
        return False
    if (_norm_str(node.repo) is None or _norm_str(node.stage) is None
            or node.repo_class != "normal" or node.task_local_only is not False or node.no_model_read != ()):
        return False
    if (type(policy.repos) is not tuple or type(stages.stages) is not tuple
            or any(type(entry) is not tuple or len(entry) != 2 or _norm_str(entry[0]) is None
                   or not _is_exact_bool(entry[1]) for entry in policy.repos)
            or any(type(entry) is not tuple or len(entry) != 2 or _norm_str(entry[0]) is None
                   or _validate_constraint_value(entry[1])[0] is not None for entry in stages.stages)):
        return False
    repos = dict(policy.repos)
    registered_stages = dict(stages.stages)
    if len(repos) != len(policy.repos) or len(registered_stages) != len(stages.stages):
        return False
    constraint = registered_stages.get(node.stage)
    return (repos.get(node.repo) is False and constraint is not None and constraint not in ("local_only", "host:local"))

def _key_allow_match(allowed_list, key, account_name, model):
    if _norm_str(key) is None or key == "none" or account_name is None or _norm_str(model) is None:
        return None
    if not all(isinstance(entry, dict) for entry in allowed_list):
        return None
    matches = [ entry for entry in allowed_list if entry.get("key") == key and entry.get("account") == account_name
        and entry.get("model") == model ]
    return matches[0] if len(matches) == 1 else None

def _key_allowed(allowed_list, key, account_name, model):
    match = _key_allow_match(allowed_list, key, account_name, model)
    return match is not None and match.get("allowed") is True

def _key_exclusion_reason(match):
    if (match is not None and match.get("allowed") is False and type(match.get("why")) is str
            and match.get("why") == "not_in_catalog"):
        return "model_not_in_catalog"
    return "key_not_allowed"

def _local_capacity_ok(snapshot, config, fresh):
    if not fresh:
        return False
    local_info = snapshot.get("local")
    if not isinstance(local_info, dict) or local_info.get("state") != "enough":
        return False
    external_procs = local_info.get("external_procs")
    if external_procs is not None:
        if isinstance(external_procs, bool) or not isinstance(external_procs, int) or external_procs < 0:
            return False
        max_procs = _limit_number(config, "external_procs")
        if max_procs is not None and external_procs > max_procs:
            return False
    return True

def _local_busy(snapshot, config, fresh):
    """True when a fresh, well-formed local reading meets or exceeds a positive worker or process cap."""
    from .readings import _parse_local_workers

    local_info = snapshot.get("local")
    if not fresh or not isinstance(local_info, dict) or local_info.get("state") not in ("enough", "exhausted"):
        return False
    workers, procs = local_info.get("active_workers"), local_info.get("external_procs")
    if any(type(count) is not int or count < 0 for count in (workers, procs)):
        return False
    _, worker_cap, workers_ok = _parse_local_workers(config["limits"])
    proc_cap = _limit_number(config, "external_procs")
    if not workers_ok or proc_cap is None or proc_cap <= 0:
        return False
    return workers >= worker_cap or procs >= proc_cap

def _local_memory_pressure():
    """Return True only when macOS reports critical memory pressure; an unreadable value is False."""
    if sys.platform != "darwin":
        return False
    try:
        proc = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=True)
        return int(proc.stdout) == 4
    except (OSError, subprocess.SubprocessError, ValueError):
        return False

def _local_exclusion(snapshot, config, fresh, node_type, load_limits=None):
    """Return the first local exclusion in disk, load, memory, then worker capacity order."""
    disk_reason = local_disk.local_disk_exclusion()
    if disk_reason is not None:
        return disk_reason
    if load_limits is not None and node_type != "diagnose":
        try:
            load = os.getloadavg()[0]
        except (AttributeError, OSError, IndexError, TypeError):
            return LOCAL_HOST_LOAD_EXCLUSION
        threshold = load_limits["review" if node_type == "review" else "writer"]
        if not _is_nonneg_finite_number(load) or load >= threshold:
            return LOCAL_HOST_LOAD_EXCLUSION
        if _local_memory_pressure():
            return LOCAL_HOST_MEMORY_EXCLUSION
    if _local_capacity_ok(snapshot, config, fresh):
        return None
    return "local_busy" if node_type in ("implement", "diagnose") and _local_busy(snapshot, config, fresh) else "local_capacity"

def _is_agy_claude(rating, lane, account):
    return rating.get("agent") == "claude" and ( lane.get("id") == "agy-claude" or lane.get("account_lane") == "agy"
        or account.get("lane") == "agy" )

def _agy_claude_5h_ok(account, config):
    threshold = _limit_number(config, "agy_claude_5h_percent")
    if threshold is None:
        return False
    windows = account.get("windows")
    if not isinstance(windows, dict):
        return False
    w5h = windows.get("5h")
    if not _is_finite_number(w5h) or w5h < 0:
        return False
    return w5h > threshold

def _paid_lane_launch_model(lane, model, disabled_models):
    """Lane launch_model usable for a paid account, or None when absent or failing lane validation."""
    if not isinstance(lane, Mapping) or "launch_model" not in lane:
        return None
    value = lane.get("launch_model")
    if (type(value) is not str or not valid_launch_model(value, model) or not _has_provider_prefix(value)
            or _launch_model_banned(value, disabled_models)):
        return None
    return value

def _build_item(candidate, disabled_models=frozenset()):
    rating, lane, account, _, norm_model, norm_effort = candidate[:6]
    paid = account.get("paid") is True
    group = _norm_str(rating.get("group"))
    lane_launch = _paid_lane_launch_model(lane, norm_model, disabled_models) if paid else None
    if lane_launch is not None:
        launch, include_launch = lane_launch, True
    elif _is_trusted_local_oauth_lane(lane) and account.get("paid") is False:
        launch, include_launch = None, False
    else:
        launch = rating.get("launch_model") if "launch_model" in rating else None
        parsed = parse_qualified_launch_model(launch) if type(launch) is str else None
        include_launch = "launch_model" in rating and not (parsed is not None and not all(parsed))
    return { "placement": lane["placement"], "agent": rating["agent"], "family": rating["family"], "model": norm_model,
        **({"launch_model": launch} if include_launch else {}), "effort": norm_effort,
        "account": account["account"], **({"group": group} if group is not None else {}), "paid": paid,
        "lane_id": lane["id"], "entry": lane["entry"],
        "submit_point": lane["submit_point"], "reject_codes": list(lane["reject_codes"]), "decided_by": {
            "capability_rating": rating["id"], "source": rating["source"], }, }

def _model_family_gate_reason(family, model, routing):
    if type(family) is not str or family != family.strip() or not _valid_family(family):
        return "missing_family"
    derived = _derive_family_from_model(model, routing)
    if derived is None:
        return "unknown_model"
    if derived != family:
        return "family_mismatch"
    return None

def _rating_metered_type_invalid(rating):
    if not isinstance(rating, dict) or "metered" not in rating:
        return False
    metered = rating.get("metered")
    return metered is not None and type(metered) is not bool

def _paid_allow_matches(family, model, quota_group, paid_allow):
    if not isinstance(paid_allow, list):
        return False
    model_str = _norm_str(model)
    quota = _norm_str(quota_group)
    if model_str is None or quota is None or not _valid_family(family):
        return False
    if family == "deepseek" or infer_family_from_model(model_str) == "deepseek":
        return False
    for entry in paid_allow:
        if not isinstance(entry, dict):
            continue
        entry_family = _norm_str(entry.get("family"))
        entry_group = _norm_str(entry.get("quota_group"))
        prefix = _norm_str(entry.get("model_prefix"))
        if entry_family is None or entry_group is None or prefix is None:
            continue
        if entry_family == family and entry_group == quota and model_str.startswith(prefix):
            return True
    return False

def _duplicate_rating_ids(ratings):
    return _seen_duplicate(ratings, "id")

def _bundle_task_precheck(node, routing):
    """Bundle task-level checks before candidate filtering; return refusal reason or None."""
    unk = _unknown_submitted_outcome(node)
    if unk is not None:
        return unk
    if "round" in node and not _count_ok(node["round"], 1):
        return "invalid_round"
    if node.get("round", 1) == 3 and _bundle_valid_prior_family(node.get("prior_writer_family")) is None:
        return "missing_prior_writer_family"
    return None

def _legal_tuple_to_bundle_candidate(entry, node_work_kinds=frozenset()):
    rating, lane, account, _remaining, norm_model, _norm_effort = entry[:6]
    metered = rating.get("metered") is True if isinstance(rating, dict) else False
    paid = account.get("paid") is True or metered
    rating_id = rating["id"]
    return { "id": rating_id, "slot": (rating_id, lane["id"], account["account"]), "family": rating["family"],
        "account": account["account"], "lane_id": lane["id"], "model": norm_model,
        "roles": list(rating.get("roles") or ()), "tiers": list(rating.get("tiers") or ()),
        "priority": rating.get("priority", 999), "lane_priority": _priority(lane),
        "work_kind_rank": _work_kind_rank(rating, node_work_kinds),
        "lane_vendor": _norm_str(rating.get("lane_vendor")) or _norm_str(lane.get("placement")), "paid": paid,
        "metered": metered, "rating": rating, "account_row": account, "_tuple": entry, }

def _bundle_apply_extra_exclusions(legal_candidates, routing):
    """Bundle-only exclusions on route-gated candidates (model_family, paid_allow, metered)."""
    excluded, kept = [], []
    paid_allow = routing.get("paid_allow") if isinstance(routing, dict) else None
    for cand in legal_candidates:
        rating, label = cand.get("rating") or {}, cand.get("id")
        if not isinstance(rating.get("roles"), list):
            continue
        account_row = cand.get("account_row") or {}
        paid_lane = account_row.get("paid") is True or rating.get("metered") is True
        reason = ("invalid_paid_flag" if _rating_metered_type_invalid(rating) else
                  _model_family_gate_reason(cand.get("family"), cand.get("model"), routing))
        if reason is None and paid_lane and not _paid_allow_matches(
                cand.get("family"), cand.get("model"), account_row.get("group"), paid_allow):
            reason = "paid_not_allowed"
        if reason is not None:
            excluded.append(_row(label, reason))
            continue
        kept.append(cand)
    return kept, excluded

def _partition_high_risk(candidates, task_id=None, disabled_models=frozenset(), first_seat_ok=None):
    primary = second = None
    for idx, cand in enumerate(candidates):
        if first_seat_ok is not None and not first_seat_ok(cand):
            continue
        partner = next(( other for other in candidates[idx + 1:]
            if other[0]["family"] != cand[0]["family"] and other[2]["account"] != cand[2]["account"] ), None)
        if partner is not None:
            primary, second = cand, partner
            break
    if primary is None or second is None:
        return None

    def marked(item, other, pool):
        built = _build_item(item, disabled_models)
        built["single_legal_candidate"] = sum(
            row[0]["family"] != other[0]["family"] and row[2]["account"] != other[2]["account"] for row in pool
        ) == 1
        return built

    # Seat one counts only candidates legal for seat one; seat two counts every candidate.
    first_pool = candidates if first_seat_ok is None else [c for c in candidates if first_seat_ok(c)]
    chosen, second_item = marked(primary, second, first_pool), marked(second, primary, candidates)
    second_item["task_id"] = task_id
    chosen["second_reviewer"] = second_item
    return chosen

def _invalid_lanes_excluded(lanes_cfg):
    """Collect offending lane/stage identifiers when lanes_cfg fails schema.LANES."""
    if not isinstance(lanes_cfg, dict):
        return [_row("lanes", "invalid_lanes_config")]
    out = []
    for key, item_schema, id_field in (("lanes", _LANE, "id"), ("stages", STAGE, "name")):
        items = lanes_cfg.get(key)
        if not isinstance(items, list) or not items:
            out.append(_row(key, "invalid_lanes_config"))
            continue
        seen, seen_ids = [], set()
        for idx, item in enumerate(items):
            item_id = _norm_str(item.get(id_field)) if isinstance(item, dict) else None
            bad_stage = (key == "stages" and isinstance(item, dict)
                         and _validate_constraint_value(item.get("placement_constraint"))[0] is not None)
            if not validate(item, item_schema) or item in seen or (item_id is not None and item_id in seen_ids) or bad_stage:
                out.append(_row(item_id or f"{key}[{idx}]", "invalid_lanes_config"))
            if item_id is not None:
                seen_ids.add(item_id)
            seen.append(item)
    out.extend(_row(f"lanes.{key}", "invalid_lanes_config") for key in sorted(set(lanes_cfg) - {"stages", "lanes"}, key=str))
    return _dedupe_excluded(out) or [_row("lanes", "invalid_lanes_config")]

def _repo_egress(repo, config_dir, *, repo_policy=_UNSET):
    name = _norm_str(repo)
    raw = load_repo_policy(config_dir=config_dir) if repo_policy is _UNSET else repo_policy
    policy = parse_repo_policy(raw)
    return name, name is not None and policy is not None and dict(policy.repos).get(name) is False

def _repo_denied_placements(repo, config_dir, *, repo_policy=_UNSET):
    raw = load_repo_policy(config_dir=config_dir) if repo_policy is _UNSET else repo_policy
    try:
        limits = read_config_object(Path(config_dir) / "limits.json")
    except ConfigFileError as exc:
        # An unreadable file may hold a hosts map: treat it like a map of a wrong form.
        limits = {} if exc.kind == "missing" else {"hosts": None}
    return _denied_placements_for_repo(parse_repo_policy(raw), repo, limits)

def preflight_lanes_config(config_dir, *, repo=None, catalog_path=None, placement_constraint=None, data_level=None, repo_policy=_UNSET):
    """Read-only startup check of lanes, rated catalog models, live status, and repo policy."""
    cfg_dir = Path(config_dir)
    if data_level == NO_MODEL_LEVEL:
        return DATA_LEVEL_NO_MODEL_REASON
    loaded_policy = (load_repo_policy(config_dir=cfg_dir) if (repo is not None and repo_policy is _UNSET) else repo_policy)
    if repo is not None and policy_repo_is_phi(repo, None if loaded_policy is _UNSET else loaded_policy):
        return DATA_LEVEL_NO_MODEL_REASON
    try:
        lanes_doc = read_config_object(cfg_dir / "lanes.json")
    except ConfigFileError as exc:
        if exc.kind != "missing":
            return f"invalid_lanes_config: {exc}"
        lanes_doc = None
    if lanes_doc is not None and not (_valid_lanes_config(lanes_doc) and parse_stage_register(lanes_doc) is not None):
        bad = ", ".join(item["cand"] for item in _invalid_lanes_excluded(lanes_doc))
        return f"invalid_lanes_config ({bad})"
    if placement_constraint is not None:
        rc_err, parsed = parse_run_placement_constraint(placement_constraint)
        if rc_err is not None:
            return f"{rc_err} ({placement_constraint!r})"
        if parsed[0] != "any":
            if lanes_doc is None:
                return f"unknown_placement_constraint ({placement_constraint})"
            res_err, matched = _resolve_run_constraint_lanes(parsed, lanes_doc.get("lanes"))
            if res_err is not None:
                return f"{res_err} ({placement_constraint})"
            if data_level == "local_only" and not any(lane.get("placement") == "local" for lane in matched):
                cands = ", ".join(f"{lane['id']}: data_level_local_only" for lane in matched)
                return f"data_level_local_only ({cands})"
            if repo is not None and not any(lane.get("placement") == "local" for lane in matched):
                _repo_name, allows_egress = _repo_egress(repo, cfg_dir, repo_policy=loaded_policy)
                if allows_egress:
                    denied = _repo_denied_placements(repo, cfg_dir, repo_policy=loaded_policy)
                    if denied and all(lane.get("placement") in denied for lane in matched):
                        cands = ", ".join(f"{lane['id']}: {PLACEMENT_DENIED_BY_POLICY_REASON}" for lane in matched)
                        return f"{PLACEMENT_DENIED_BY_POLICY_REASON} ({cands})"
            now_dt = datetime.now(timezone.utc)
            live_matched = [lane for lane in matched if not _lane_paused(lane, now_dt) and not _lane_not_live(lane)]
            if not live_matched:
                reasons = [
                    f"{lane['id']}: {'lane_paused' if _lane_paused(lane, now_dt) else ('lane_forbidden' if lane.get('status') == 'forbidden' else 'lane_not_live')}"
                    for lane in matched ]
                return f"no_legal_candidate ({', '.join(reasons)})"
            if repo is not None and not any(lane.get("placement") == "local" for lane in live_matched):
                _repo_name, allows_egress = _repo_egress(repo, cfg_dir, repo_policy=loaded_policy)
                if not allows_egress:
                    cands = ", ".join(f"{lane['id']}: local_only" for lane in live_matched)
                    return f"no_legal_candidate ({cands})"
    try:
        routing_doc = read_config_object(cfg_dir / "routing.json")
    except ConfigFileError as exc:
        return None if exc.kind == "missing" else f"invalid_routing_config: {exc}"
    _, ban_err = parse_native_cloud_local_ban(routing_doc, default_when_missing=True)
    if ban_err is not None:
        return ban_err
    if invalid := _invalid_launch_models(routing_doc):
        return f"invalid_launch_model ({', '.join(invalid)})"
    if unqualified := _unqualified_launch_models(routing_doc, lanes_doc):
        return f"launch_model_unqualified ({', '.join(unqualified)})"
    catalog_err = validate_routing_catalog(routing_doc, catalog_path=catalog_path)
    if catalog_err is not None:
        return catalog_err
    ratings = routing_doc.get("ratings") or []
    if lanes_doc is None or not ratings:
        return None
    lanes_list = lanes_doc.get("lanes") or []
    not_live, rated_live, seen_live = [], [], set()
    for idx, rating in enumerate(ratings):
        if not isinstance(rating, dict):
            continue
        agent = _norm_str(rating.get("agent"))
        matching = [lane for lane in lanes_list if _norm_str(lane.get("agent")) == agent] if agent else []
        if rating.get("family") == "deepseek":
            matching = [lane for lane in matching if lane.get("account_lane", agent) == "deepseek"]
            # The public pool has neither registered accounts nor a dedicated lane.
            if (not matching and routing_doc.get("group_members") == {}
                    and is_group_launch_model(rating.get("launch_model"))
                    and infer_family_from_model(rating.get("model")) == "deepseek"):
                continue
        live_matching = [lane for lane in matching if lane.get("status") == "live"]
        if not live_matching:
            if matching:
                not_live.extend(f"{lane['id']}:{lane['status']}" for lane in matching)
            else:
                not_live.append(_norm_str(rating.get("id")) or agent or f"ratings[{idx}]")
            continue
        for lane in live_matching:
            if lane["id"] not in seen_live:
                seen_live.add(lane["id"])
                rated_live.append(lane)
    if not_live:
        return f"rated_lane_not_live ({', '.join(dict.fromkeys(not_live))})"
    if repo is not None:
        repo_name, allows_egress = _repo_egress(repo, cfg_dir, repo_policy=loaded_policy)
        if not allows_egress and rated_live and not any(lane.get("placement") == "local" for lane in rated_live):
            non_local = ", ".join(lane["id"] for lane in rated_live)
            return f"repo_local_only_no_local_lane ({repo_name or repo}: {non_local})"
        if allows_egress and rated_live:
            denied = _repo_denied_placements(repo, cfg_dir, repo_policy=loaded_policy)
            if denied and all(lane.get("placement") != "local" and lane.get("placement") in denied for lane in rated_live):
                cands = ", ".join(f"{lane['id']}: {PLACEMENT_DENIED_BY_POLICY_REASON}" for lane in rated_live)
                return f"{PLACEMENT_DENIED_BY_POLICY_REASON} ({cands})"
    return None

def _route_vm_accept(node, config, snapshot, now, constraint, excluded_lanes, lane_loads, plane_loads, stop):
    lanes = config.get("lanes")
    if not _valid_lanes_config(lanes):
        return stop("invalid_lanes_config")
    error, stage = _resolve_stage_constraint(node, lanes)
    if error:
        return stop(error)
    policy = parse_repo_policy(config.get("repo_policy"), config.get("legacy_repo_policy"))
    if config.get("legacy_repo_policy", policy) is None or not may_egress(parse_node_egress(node, lanes), policy, parse_stage_register(lanes)):
        return stop("data_level_local_only")
    denied_placements = _denied_placements_for_repo(policy, node.get("repo"), config.get("limits"))
    matched = lanes["lanes"]
    if constraint and constraint[0] != "any":
        error, matched = _resolve_run_constraint_lanes(constraint, matched)
        if error:
            return stop(error)
        if denied_placements and matched and all(
            lane.get("placement") != "local" and lane.get("placement") in denied_placements for lane in matched
        ):
            return stop(PLACEMENT_DENIED_BY_POLICY_REASON,
                        [_row(lane["id"], PLACEMENT_DENIED_BY_POLICY_REASON) for lane in matched])
    limits = config.get("limits")
    lane_caps, valid = _parse_inflight_cap_map(limits, LANE_INFLIGHT_CAP_KEY, min_val=0)
    plane_caps, error = _parse_plane_caps(limits)
    if error or not valid:
        return stop(error or "invalid threshold in limits.json")
    now_dt = _time(now)
    remote_host_blocked, error = remote_host_load_blocked(snapshot, limits, now_dt, _limit_number(config, "freshness_s"), "vm_accept")
    placement_hosts, valid = parse_placement_exec_hosts(limits)
    if error or not valid:
        return stop(error or "invalid threshold in limits.json")
    lane_loads = lane_loads if isinstance(lane_loads, Mapping) else {}
    vm_load = (_positive_count(plane_loads, "vm") if isinstance(plane_loads, Mapping) else
               sum(_positive_count(lane_loads, lane["id"]) for lane in lanes["lanes"] if _plane_of(lane["placement"]) == "vm"))
    excluded = []
    for lane in matched:
        lid = lane["id"]
        reason = _placement_rule_reason(lane, restricted=False, constraint=stage, node_type="vm_accept",
                                        orca_remote_cfg=None, denied_placements=denied_placements)
        if not reason:
            reason = _or_reason(
                lambda: "invalid_vm_accept_lane" if not _vm_accept_lane(lane) else None,
                lambda: "previous_attempt_failed" if lid in excluded_lanes else None,
                lambda: "lane_paused" if _lane_paused(lane, now_dt) else None,
                lambda: _placement_load_exclusion(lane["placement"], placement_hosts, remote_host_blocked),
                lambda: "lane_inflight_cap" if _positive_count(lane_loads, lid) >= lane_caps.get(lid, math.inf) else None,
                lambda: "plane_inflight_cap" if vm_load >= plane_caps["vm"] else None,
            )
        if not reason:
            return {**{key: lane[key] for key in ("placement", "agent", "entry", "submit_point", "reject_codes")},
                    "lane_id": lid, "single_legal_candidate": True, "task_id": node.get("id"), "excluded": excluded}
        excluded.append(_row(lid, reason))
    return stop("no_legal_candidate", excluded)

def _is_last_resort(rating):
    return isinstance(rating, dict) and rating.get("last_resort") is True

def _without_last_resort(config):
    """Copy of config with every last_resort rating removed; the input is never mutated."""
    routing = config.get("routing") if isinstance(config, dict) else None
    ratings = routing.get("ratings") if isinstance(routing, dict) else None
    if not isinstance(ratings, list) or not any(_is_last_resort(r) for r in ratings):
        return config
    return {**config, "routing": {**routing, "ratings": [r for r in ratings if not _is_last_resort(r)]}}

def _high_risk_review_node(node):
    return (isinstance(node, dict) and _norm_str(node.get("type")) == "review"
            and node.get("risk") == "high" and node.get("bundle_assign") is not True)

_INFLIGHT_CAP_REASONS = frozenset({"lane_inflight_cap", "plane_inflight_cap"})

def route(node, config, snapshot, now, inflight_by_lane=None, *, excluded_lanes=(),
          review_excluded_families=(), required_reviewer_families=None,
          placement_constraint=None, inflight_by_plane=None, writer_stickiness=None,
          allow_single_seat_last_resort=False, review_excluded_accounts=(), static_preflight=False,
          load_by_lane=None, load_by_plane=None, trusted_local_only=None):
    """Route a node. A rating with last_resort true is used only to fill the second seat of a
    high-risk review when the result without last_resort ratings (R0) is
    two_reviewer_families_unavailable, or when R0 is no_legal_candidate for a single high-risk
    seat routed alone: either a blind review seat whose non-last_resort sibling seat is live, or
    the security seat once both blind receipts are in and no blind seat took last_resort (at most
    one seat of a revision may take last_resort); every other result is exactly R0. Static writer
    preflight checks placement eligibility without live readings. load_by_lane and load_by_plane
    are the dispatches in flight of all runs. They only order candidates and never count toward a cap."""
    kwargs = {"excluded_lanes": excluded_lanes, "review_excluded_families": review_excluded_families,
              "required_reviewer_families": required_reviewer_families,
              "placement_constraint": placement_constraint, "inflight_by_plane": inflight_by_plane,
              "writer_stickiness": writer_stickiness,
              "load_by_lane": load_by_lane, "load_by_plane": load_by_plane,
              "trusted_local_only": trusted_local_only}
    if static_preflight is True and isinstance(node, dict) and node.get("type") == "implement":
        # Preflight must never return a dispatchable writer, even if passed live accounts.
        snapshot = {}
        kwargs["static_preflight"] = True
    stripped = _without_last_resort(config)
    base = _route_core(node, stripped, snapshot, now, inflight_by_lane, **kwargs)
    if not _high_risk_review_node(node) or stripped is config:
        return base
    base_reason = base.get("reason")
    pair_retry = base_reason == "two_reviewer_families_unavailable"
    single_seat_retry = (
        allow_single_seat_last_resort is True
        and required_reviewer_families == 1
        and base_reason == "no_legal_candidate"
    )
    if not (pair_retry or single_seat_retry):
        return base
    if any(isinstance(row, dict) and row.get("reason") in _INFLIGHT_CAP_REASONS
           for row in (base.get("excluded") or ())):
        # Probe each capped ordinary seat independently, even if its family cannot fill a pair.
        uncapped = _route_core(
            node, stripped, snapshot, now, inflight_by_lane,
            _capped_only=True, **{**kwargs, "required_reviewer_families": 1},
        )
        if uncapped.get("reason") is None and uncapped.get("placement"):
            return base
    if single_seat_retry:
        if not isinstance(review_excluded_accounts, (list, tuple, set, frozenset)) or any(
            not isinstance(acct, str) or not acct.strip() for acct in review_excluded_accounts
        ):
            return base
        excluded_accounts = frozenset(acct.strip() for acct in review_excluded_accounts)
    else:
        excluded_accounts = frozenset()
    retry = _route_core(
        node, config, snapshot, now, inflight_by_lane,
        _last_resort=True, _excluded_accounts=excluded_accounts, **kwargs,
    )
    if retry.get("reason") is not None or not retry.get("placement"):
        return base
    if pair_retry and not isinstance(retry.get("second_reviewer"), dict):
        return base
    retry["excluded"] = list(base.get("excluded") or [])
    return retry

def _route_core(node, config, snapshot, now, inflight_by_lane=None, *, excluded_lanes=(),
          review_excluded_families=(), required_reviewer_families=None,
          placement_constraint=None, inflight_by_plane=None, writer_stickiness=None,
          _last_resort=False, _excluded_accounts=frozenset(), _capped_only=False, static_preflight=False,
          load_by_lane=None, load_by_plane=None, trusted_local_only=None):
    if not isinstance(snapshot, dict):
        snapshot = {}
    taken = snapshot.get("taken_at") if isinstance(snapshot.get("taken_at"), str) else None

    if not isinstance(node, dict):
        return blocked("invalid_node", readings_at=taken)
    task_id = _norm_str(node.get("id"))

    def stop(reason, rows=None):
        return blocked(reason, rows, taken, task_id=task_id)

    run_constraint = None
    if placement_constraint is None:
        placement_constraint = node.get("placement_constraint")
    if placement_constraint is not None:
        rc_err, run_constraint = parse_run_placement_constraint(placement_constraint)
        if rc_err is not None:
            return stop(rc_err)
    raw_data_before_downgrade = node.get("data")
    raw_data_level = node.get("data_level")
    bad_data_level = "data_level" in node and raw_data_level not in ("normal", "local_only")
    raw_data = raw_data_before_downgrade
    if raw_data is not None and not isinstance(raw_data, dict):
        return stop("invalid_node")
    if _data_level_is_invalid(node):
        return stop(INVALID_DATA_LEVEL_REASON)
    if _data_level_is_phi(node, config if isinstance(config, Mapping) else None):
        return stop(DATA_LEVEL_NO_MODEL_REASON)
    data_level_local_only = _data_level_requires_local_only(node)
    if data_level_local_only:
        node = _apply_local_only_node_data(node)
        raw_data = node.get("data")
    bundle_assign = node.get("bundle_assign") is True
    data = raw_data if isinstance(raw_data, dict) else {}

    if "no_model_read" in data and data["no_model_read"] != []:
        return stop("file_isolation_unavailable")

    if "round" in node and not _count_ok(node["round"]):
        return stop("invalid_round")
    if "round" in node and node["round"] > 3:
        return stop("round_limit")

    node_type = _norm_str(node.get("type"))
    if node_type is None:
        return stop("invalid_task_type")

    if not isinstance(config, dict):
        config = {}
    if node_type == "vm_accept":
        if data_level_local_only:
            return stop("data_level_local_only")
        return _route_vm_accept(node, config, snapshot, now, run_constraint, excluded_lanes, inflight_by_lane, inflight_by_plane, stop)

    raw_routing = config.get("routing") if isinstance(config.get("routing"), Mapping) else {}
    ban_map, ban_err = parse_native_cloud_local_ban(raw_routing, default_when_missing=False)
    if ban_err is not None:
        return stop(ban_err)

    raw_lanes_cfg = config.get("lanes")
    if data_level_local_only:
        lanes_raw = raw_lanes_cfg.get("lanes") if isinstance(raw_lanes_cfg, dict) else None
        if not isinstance(lanes_raw, list):
            return stop("invalid_routing_config")
        local_lanes = [lane for lane in lanes_raw if isinstance(lane, dict)
                       and lane.get("placement") == "local" and lane.get("status") == "live"]
        if not local_lanes:
            return stop("data_level_local_only")
        config = copy.deepcopy(config)
        config["lanes"]["lanes"] = local_lanes
        node = dict(node)
        node["data"] = {**dict(node.get("data") or {}), "task_local_only": True, "repo_class": "normal"}

    risk = node.get("risk", "normal")
    if not isinstance(risk, str) or risk not in _ROUTE_RISK_TO_EFFORT:
        return stop("invalid_risk")
    wk_err, node_work_kinds = _validate_work_kinds(node)
    if wk_err is not None:
        return stop(wk_err)
    routing = config.get("routing") if isinstance(config.get("routing"), dict) else {}
    lanes_cfg = config.get("lanes") if isinstance(config.get("lanes"), dict) else {}

    _, sm_ok = _extract_state_machine_paths(config)
    if not sm_ok:
        return stop("invalid_routing_config")
    model_tiers_map, configured_tiers, explicit_model_tiers = _resolve_model_tiers_map(config)
    if model_tiers_map is None:
        return stop("invalid_routing_config")
    catalog_entries = _resolve_catalog_entries(config)

    stick_err, writer_excluded, stickiness_min_tier = _resolve_node_writer_stickiness(node, writer_stickiness)
    if stick_err is not None:
        return stop(stick_err)
    base_class = None
    if node_type == "implement":
        base_class = classify_complexity(node, config)
        base_min_tier = COMPLEXITY_ORDER[base_class]
        effective_min_tier = base_min_tier if stickiness_min_tier is None else max(base_min_tier, stickiness_min_tier)
        enforce_writer_tier = True
    elif node_type == "diagnose" and risk == "high":
        base_class = "M"
        base_min_tier = COMPLEXITY_ORDER["M"]
        effective_min_tier = base_min_tier if stickiness_min_tier is None else max(base_min_tier, stickiness_min_tier)
        enforce_writer_tier = True
        writer_excluded = frozenset()
    else:
        effective_min_tier = stickiness_min_tier
        enforce_writer_tier = stickiness_min_tier is not None
        writer_excluded = frozenset()

    constraint_err, constraint = _resolve_stage_constraint(node, lanes_cfg)
    if constraint_err is not None:
        return stop(constraint_err)
    if "host_verify" in node_work_kinds and constraint.startswith("host:") and constraint != "host:local":
        return stop("host_verify_placement_conflict")

    disabled_models = _disabled_model_set(routing)
    if disabled_models is None:
        return stop("invalid_routing_config")

    ratings = routing.get("ratings") if isinstance(routing.get("ratings"), list) else []
    if invalid := _invalid_launch_models(routing):
        return stop("invalid_launch_model", [_row(name, "invalid_launch_model") for name in invalid])
    if unqualified := _unqualified_for_node(routing, lanes_cfg, node_type):
        return stop("launch_model_unqualified", [_row(name, "launch_model_unqualified") for name in unqualified])
    rating_work_kinds_map, rating_tier_overrides, invalid_work_kind_ratings = {}, {}, []
    for idx, rating in enumerate(ratings):
        if not isinstance(rating, dict):
            continue
        if "last_resort" in rating and not _is_exact_bool(rating["last_resort"]):
            return stop("invalid_routing_config")
        r_wk_err, r_wk = _validate_work_kinds(rating)
        if r_wk_err is not None:
            invalid_work_kind_ratings.append(_row(_norm_str(rating.get("id")) or f"ratings[{idx}]", r_wk_err))
        else:
            rating_work_kinds_map[idx] = r_wk
        for tfield in ("tier", "model_tier"):
            if tfield in rating:
                parsed_rt = _parse_tier(rating.get(tfield))
                if parsed_rt is None:
                    return stop("invalid_routing_config")
                prev_rt = rating_tier_overrides.get(idx)
                rating_tier_overrides[idx] = parsed_rt if prev_rt is None else min(prev_rt, parsed_rt)
    if invalid_work_kind_ratings:
        return stop("invalid_work_kinds", invalid_work_kind_ratings)

    if not isinstance(review_excluded_families, (list, tuple, set, frozenset)) or not all(
        _valid_family(family) for family in review_excluded_families ):
        return stop("invalid_review_excluded_families")
    if required_reviewer_families is not None and (
        type(required_reviewer_families) is not int or required_reviewer_families not in (1, 2) ):
        return stop("invalid_required_reviewer_families")
    forbidden = frozenset()
    if node_type == "review":
        # For graph reviews the scheduler can supply all writer families without a single writer record.
        if "writer" in node or not review_excluded_families:
            writer_err, forbidden = _resolve_forbidden_families(node.get("writer"), routing)
            if writer_err is not None:
                return stop(writer_err)
        forbidden = forbidden.union(review_excluded_families)

    needs_two = node_type == "review" and (
        required_reviewer_families == 2 if required_reviewer_families is not None else node.get("risk") == "high" )
    readings_map = config.get("readings_map") if isinstance(config.get("readings_map"), dict) else None
    if isinstance(readings_map, dict) and not readings_map.get("valid"):
        return stop("readings_invalid")

    accounts = snapshot.get("accounts") if isinstance(snapshot.get("accounts"), list) else []
    paid_register = parse_paid_register(routing)
    readings_valid, invalid_accounts = _route_reading_violations(accounts)
    raw_lanes = raw_lanes_cfg.get("lanes") if isinstance(raw_lanes_cfg, dict) and isinstance(raw_lanes_cfg.get("lanes"), list) else ()
    oauth_paid_only_invalid = (
        not readings_valid
        and any(_is_trusted_local_oauth_lane(lane) for lane in raw_lanes)
        and any(
            isinstance(row, dict) and not _reading_identity_bad(row)
            and type(row.get("group")) is str and not _is_exact_bool(row.get("paid"))
            for row in accounts
        )
    )
    if not readings_valid and not oauth_paid_only_invalid:
        return stop("readings_invalid")

    if bundle_assign:
        if _duplicate_rating_ids(ratings):
            return stop("id_collision")
        bundle_task_err = _bundle_task_precheck(node, routing)
        if bundle_task_err is not None:
            return stop(bundle_task_err)

    if not _valid_lanes_config(raw_lanes_cfg):
        return stop("invalid_lanes_config", _invalid_lanes_excluded(raw_lanes_cfg))

    matched_lanes = None
    matched_lane_ids = None
    if run_constraint is not None and run_constraint[0] != "any":
        rc_resolve_err, matched_lanes = _resolve_run_constraint_lanes(run_constraint, raw_lanes_cfg.get("lanes"))
        if rc_resolve_err is not None:
            return stop(rc_resolve_err, [_row(placement_constraint, rc_resolve_err)])
        if data_level_local_only and not any(lane.get("placement") == "local" for lane in matched_lanes):
            return stop("data_level_local_only", [_row(lane["id"], "data_level_local_only") for lane in matched_lanes])
        matched_lane_ids = frozenset(lane["id"] for lane in matched_lanes)

    limits = config.get("limits")
    lane_caps, lane_caps_ok = _parse_inflight_cap_map(limits, LANE_INFLIGHT_CAP_KEY, min_val=0)
    placement_caps, placement_caps_ok = _parse_inflight_cap_map(limits, PLACEMENT_INFLIGHT_CAP_KEY, min_val=1)
    plane_caps, plane_error = _parse_plane_caps(limits)
    if plane_error:
        return stop(plane_error)
    if not lane_caps_ok or lane_caps is None or not placement_caps_ok or placement_caps is None:
        return stop("invalid threshold in limits.json")
    lane_inflight = inflight_by_lane if isinstance(inflight_by_lane, Mapping) else {}

    effective_policy = parse_repo_policy(config.get("repo_policy"), config.get("legacy_repo_policy"))
    if "legacy_repo_policy" in config and config["legacy_repo_policy"] is None:
        effective_policy = None
    repo_str = _norm_str(node.get("repo"))
    if trusted_local_only is not None:
        verified_local_only = (not bad_data_level) and bool(trusted_local_only)
    else:
        prov = (
            dict(effective_policy.repo_provenance).get(repo_str)
            if type(effective_policy) is RepoPolicy and repo_str is not None
            else None
        )
        verified_local_only = (not bad_data_level) and (
            prov == "trusted_local_only"
            or (raw_data_level == "local_only" and prov in ("trusted_local_only", "trusted_normal"))
            or (
                prov in ("trusted_local_only", "trusted_normal")
                and isinstance(raw_data_before_downgrade, Mapping)
                and raw_data_before_downgrade.get("task_local_only") is True
            )
        )
    trusted_host_verify = (not bad_data_level) and ("host_verify" in node_work_kinds)
    allow_local_native_cloud = local_native_cloud_necessity_allowed(
        verified_local_only=verified_local_only,
        trusted_host_verify=trusted_host_verify,
    )
    restricted = not may_egress( parse_node_egress(node, lanes_cfg), effective_policy, parse_stage_register(lanes_cfg) )
    denied_placements = frozenset() if restricted else _denied_placements_for_repo(effective_policy, node.get("repo"), limits)
    if denied_placements and matched_lanes and all(
        lane.get("placement") != "local" and lane.get("placement") in denied_placements
        for lane in matched_lanes
    ):
        return stop(
            PLACEMENT_DENIED_BY_POLICY_REASON,
            [_row(lane["id"], PLACEMENT_DENIED_BY_POLICY_REASON) for lane in matched_lanes],
        )
    if denied_placements and constraint.startswith("host:") and constraint[5:] != "local" and constraint[5:] in denied_placements:
        pinned = [lane for lane in (lanes_cfg.get("lanes") or ()) if isinstance(lane, dict) and lane.get("placement") == constraint[5:]]
        rows = [_row(lane["id"], PLACEMENT_DENIED_BY_POLICY_REASON) for lane in pinned if _norm_str(lane.get("id"))]
        return stop(PLACEMENT_DENIED_BY_POLICY_REASON, rows or [_row(constraint, PLACEMENT_DENIED_BY_POLICY_REASON)])

    now_dt = _time(now)
    taken_dt = _time(taken)
    freshness = _limit_number(config, "freshness_s")
    fresh = bool( now_dt is not None and taken_dt is not None and freshness is not None
        and 0 <= (now_dt - taken_dt).total_seconds() <= freshness )
    local_load_max, local_load_ok = parse_local_load_limits(limits)
    remote_host_blocked, error = remote_host_load_blocked(snapshot, limits, now_dt, freshness, node_type)
    placement_hosts, valid = parse_placement_exec_hosts(limits)
    if error or not valid or not local_load_ok:
        return stop(error or "invalid threshold in limits.json")
    if "cloud" not in plane_caps:
        host_mapped_placements, host_mapped_err = _parse_host_mapped_placements(limits)
        if host_mapped_err is not None or host_mapped_placements is None:
            return stop(host_mapped_err or "invalid threshold in limits.json")
    else:
        host_mapped_placements = frozenset(placement_hosts)
    if static_preflight:
        remote_host_blocked = False
        local_load_max = None
    local_reason = _local_exclusion(snapshot, config, fresh, node_type, local_load_max)

    lane_list = lanes_cfg.get("lanes") if isinstance(lanes_cfg.get("lanes"), list) else []
    if isinstance(inflight_by_plane, Mapping):
        plane_loads = inflight_by_plane
    else:
        plane_loads = {}
        for lane in lane_list:
            if isinstance(lane, dict):
                n = _positive_count(lane_inflight, lane.get("id"))
                if n:
                    plane = _plane_of(lane.get("placement"))
                    plane_loads[plane] = plane_loads.get(plane, 0) + n
    allowed = snapshot.get("key_allow") if isinstance(snapshot.get("key_allow"), list) else []
    parsed_accounts, unread_rows = (
        _parse_accounts_by_row(accounts, invalid_accounts, routing, lanes_cfg, now, readings_map) if fresh else (None, ()))
    raw_rows_by_key = _index_raw_reading_rows(accounts) if fresh else {}
    paid_readings = {(item.lane, item.account, item.group): item for item in parsed_accounts or ()}
    recovering_from_bad_identity = any(not _valid_reading_identity(row) for row in unread_rows)
    windows_spec = parse_windows_spec(routing)

    excluded, candidates, local_capacity_blocked, visited_matched_lanes = [], [], [], set()
    orca_remote_cfg = _resolve_orca_remote_config(config)
    config_dir = _config_dir_from_config(config)
    rule_args = {
        "restricted": restricted, "constraint": constraint, "node_type": node_type,
        "orca_remote_cfg": orca_remote_cfg, "denied_placements": denied_placements,
        "cursor_environments": config.get("cursor_environments"),
        "native_cloud_local_ban": ban_map,
        "allow_local_native_cloud": allow_local_native_cloud,
    }

    for idx, rating in enumerate(ratings):
        if not isinstance(rating, dict) or rating.get("task_type") != node_type:
            continue
        rating_agent = _norm_str(rating.get("agent"))
        if rating_agent is None:
            continue
        rating_work_kinds = rating_work_kinds_map[idx]
        raw_model = rating.get("model")
        norm_model = _normalize_model(raw_model, disabled_models)
        norm_effort, source_effort = _resolve_rating_effort(rating.get("effort"), risk)
        rating_id, rating_source = _norm_str(rating.get("id")), rating.get("source")
        rating_family, rating_group = rating.get("family"), _norm_str(rating.get("group"))
        inferred_model_family = infer_family_from_model(norm_model) if norm_model is not None else None
        deepseek_rating = rating_family == "deepseek" or inferred_model_family == "deepseek"
        lineage_reason = derived_family = None
        if node_type == "review" and not bundle_assign and norm_model is not None:
            derived_family = inferred_model_family
            lineage_reason = ("unknown_model" if derived_family is None else
                              "family_mismatch" if derived_family != rating_family else None)
        writer_inferred_family = (
            inferred_model_family
            if node_type == "implement" and writer_excluded and norm_model is not None else None
        )
        bundle_reviewer_only = bundle_assign and "writer" not in (rating.get("roles") or ())
        catalog_tier, avoided = _catalog_effort_tier(
            model_tiers_map.get(norm_model), norm_effort,
            "review" if bundle_reviewer_only else node_type, configured_tiers.get(norm_model),
        )
        rating_model_tier = _effective_rating_tier(catalog_tier, rating_tier_overrides.get(idx))
        tier_excess = 0
        below_min_tier = avoided or (deepseek_rating and node_type == "review")
        if not avoided and enforce_writer_tier and effective_min_tier is not None and not bundle_reviewer_only:
            if rating_model_tier is not None:
                if rating_model_tier < effective_min_tier:
                    below_min_tier = True
                else:
                    tier_excess = rating_model_tier - effective_min_tier
            elif effective_min_tier > COMPLEXITY_ORDER["S"] or stickiness_min_tier is not None or explicit_model_tiers:
                below_min_tier = True

        for lane in lane_list:
            if not isinstance(lane, dict) or _norm_str(lane.get("agent")) != rating_agent:
                continue
            lane_id_str = lane.get("id") if isinstance(lane.get("id"), str) else ""
            if matched_lane_ids is not None and lane_id_str in matched_lane_ids:
                visited_matched_lanes.add(lane_id_str)
            label = lane_id_str + "/" + str(norm_model if norm_model is not None else raw_model)
            reason = _or_reason(
                lambda: "placement_constraint" if matched_lane_ids is not None and lane_id_str not in matched_lane_ids else None,
                lambda: "previous_attempt_failed" if lane_id_str in excluded_lanes else None,
                lambda: "disabled_model" if norm_model is None or norm_effort is None else None,
                lambda: "lane_paused" if _lane_paused(lane, now_dt) else None,
                lambda: "lane_forbidden" if lane.get("status") == "forbidden" else None,
                lambda: "oauth_lane_forbids_paid" if _is_invalid_oauth_lane(lane) else None,
                lambda: "capability_unrated" if (
                    rating_id is None or not is_allowed_rating_source(rating_source, norm_model, source_effort)
                    or rating_group is None) else None,
                lambda: "invalid_family" if not _valid_family(rating_family) else None,
                lambda: "writer_family" if rating_family in forbidden else None,
                lambda: "excluded_writer_family" if (
                    not bundle_reviewer_only
                    and (rating_family in writer_excluded or writer_inferred_family in writer_excluded)) else None,
                lambda: "work_kind_mismatch" if (
                    node_work_kinds and rating_work_kinds and node_work_kinds.isdisjoint(rating_work_kinds)) else None,
                lambda: "agent_placement_banned" if _placement_banned(rating_agent, lane.get("placement"), routing) else None,
            ) or _placement_rule_reason(lane, **rule_args) or _vm_verify_exclusion(
                lane, node, node_type, config_dir=config_dir) or _placement_load_exclusion(
                lane["placement"], placement_hosts, remote_host_blocked)
            expected_account_lane = _norm_str(lane.get("account_lane")) if "account_lane" in lane else rating_agent
            is_deepseek_pair = deepseek_rating or expected_account_lane == "deepseek"
            if reason is None:
                plane = _plane_of(lane.get("placement"))
                lane_capped = lane_id_str in lane_caps and lane_inflight.get(lane_id_str, 0) >= lane_caps[lane_id_str]
                plane_capped = (plane not in ("", "local") and type(plane_caps.get(plane)) is int
                                and _positive_count(plane_loads, plane) >= plane_caps[plane])
                cap_reason = "lane_inflight_cap" if lane_capped else "plane_inflight_cap" if plane_capped else None
                if _capped_only and cap_reason is None:
                    continue
                reason = ((None if _capped_only else cap_reason)
                          or remote_dispatch_exclusion(rating_agent, lane.get("placement"), orca_config=orca_remote_cfg)
                          or ("below_min_tier" if below_min_tier else None))
            if reason is None and is_deepseek_pair:
                reason = _or_reason(
                    lambda: "deepseek_requires_gateway" if lane.get("key") != "gateway" else None,
                    lambda: "deepseek_invalid_group_launch_model" if not _deepseek_group_launch_ok(
                        lane, rating, norm_model, disabled_models) else None,
                    lambda: "deepseek_account_lane_mismatch" if expected_account_lane != "deepseek" else None,
                    lambda: "deepseek_family_mismatch" if (
                        rating_family != "deepseek" or inferred_model_family != "deepseek") else None,
                    lambda: "deepseek_forbids_paid" if (
                        rating.get("metered") is True or _deepseek_in_paid_accounts(routing, rating_group)) else None,
                    lambda: "deepseek_untrusted_member" if _trusted_group_members(routing, rating_group) is None else None,
                    lambda: "deepseek_1214_evidence_required" if not deepseek_1214_version_evidence_ok(
                        catalog_entries, norm_model, norm_effort) else None,
                )
            if reason:
                excluded.append(_row(label, reason))
                continue

            group_accounts = [a for a in accounts if isinstance(a, dict) and a.get("group") == rating_group]

            lane_accounts = ( [a for a in group_accounts if _norm_str(a.get("lane")) == expected_account_lane]
                if expected_account_lane is not None else [] )
            lane_accounts, availability = restrict_lane_accounts(
                lane, lane_accounts, fresh=fresh, now_dt=now_dt, capacity_fresh=snapshot.get("capacity_fresh"), )
            if availability is not None:
                excluded.append(_row(label, f"lane_unavailable:{lane_id_str}:{availability}"))
                continue
            if not lane_accounts:
                excluded.append(_row(label, "account_reading_missing"))
                continue
            trusted_oauth_lane = _is_trusted_local_oauth_lane(lane)
            skips_key_allow = (lane.get("key") == "direct" or trusted_oauth_lane) and not is_deepseek_pair
            pair_survived = False

            for account in lane_accounts:
                acct_name = _norm_str(account.get("account"))
                entry_label = label + "/" + str(account.get("account"))
                acct_family, paid_val = _account_family_for_model(account, norm_model, readings_map), account.get("paid")
                is_deepseek_cand = (
                    is_deepseek_pair
                    or _norm_str(account.get("lane")) == "deepseek"
                    or acct_family == "deepseek"
                )
                acct_skips_key_allow = skips_key_allow and not is_deepseek_cand
                raw_state = account.get("state")
                if not fresh or _reading_reset_stale(account, now_dt):
                    state, remaining = "unknown", None
                elif raw_state == "enough":
                    remaining = _remaining_window(account, routing, readings_map=readings_map,
                                                  recovering_from_bad_identity=recovering_from_bad_identity)
                    state = "enough" if remaining is not None and remaining > 0 else "unknown"
                elif raw_state == "exhausted":
                    state, remaining = "exhausted", None
                else:
                    state, remaining = "unknown", None

                key_match = None if acct_skips_key_allow else _key_allow_match(
                    allowed, "gateway" if is_deepseek_cand else lane.get("key"), acct_name, norm_model)
                key_ok = acct_skips_key_allow or (key_match is not None and key_match.get("allowed") is True)
                in_cooldown = _unparsed_or(account.get("cooldown_until"), now_dt, lambda instant, now: instant > now)
                paid_key = (account.get("lane"), account.get("account"), account.get("group"))
                ds_members = _trusted_group_members(routing, rating_group) if is_deepseek_cand else None
                acct_reason = _or_reason(
                    lambda: "invalid_account" if (
                        acct_name is None or _reading_identity_bad(account)
                        or acct_name == "unknown" or _family_unhashable(acct_family)) else None,
                    lambda: "oauth_lane_forbids_paid" if (trusted_oauth_lane and paid_val is not False) else None,
                    lambda: "invalid_account" if acct_name in invalid_accounts else None,
                    lambda: "sibling_account" if _last_resort and acct_name in _excluded_accounts else None,
                    lambda: "writer_family" if acct_family in forbidden or derived_family in forbidden else None,
                    lambda: "excluded_writer_family" if (
                        not bundle_reviewer_only and acct_family in writer_excluded) else None,
                    lambda: "account_family_mismatch" if (
                        not _valid_family(acct_family) or acct_family != rating_family) else None,
                    lambda: lineage_reason,
                    lambda: "deepseek_requires_gateway" if is_deepseek_cand and lane.get("key") != "gateway" else None,
                    lambda: "deepseek_invalid_group_launch_model" if is_deepseek_cand and not _deepseek_group_launch_ok(
                        lane, rating, norm_model, disabled_models) else None,
                    lambda: "deepseek_account_lane_mismatch" if is_deepseek_cand and (
                        expected_account_lane != "deepseek" or _norm_str(account.get("lane")) != "deepseek") else None,
                    lambda: "deepseek_family_mismatch" if is_deepseek_cand and (
                        rating_family != "deepseek" or inferred_model_family != "deepseek") else None,
                    lambda: "deepseek_forbids_paid" if is_deepseek_cand and (
                        paid_val is not False or _deepseek_in_paid_accounts(routing, rating_group, acct_name)) else None,
                    lambda: "deepseek_untrusted_member" if is_deepseek_cand and (
                        ds_members is None or acct_name not in ds_members) else None,
                    lambda: "deepseek_1214_evidence_required" if is_deepseek_cand and not deepseek_1214_version_evidence_ok(
                        catalog_entries, norm_model, norm_effort) else None,
                    lambda: "oauth_account_source_mismatch" if not _account_source_matches_lane(trusted_oauth_lane, account) else None,
                    lambda: "payment_unknown" if not _is_exact_bool(paid_val) else None,
                    lambda: "capacity_" + state if state != "enough" else None,
                    lambda: _key_exclusion_reason(key_match) if not key_ok else None,
                    lambda: "cooldown" if in_cooldown else None,
                    lambda: "subscription_not_exhausted" if paid_val is True and _paid_gate_blocked(
                        paid_readings.get(paid_key), parsed_accounts, unread_rows, rating_group,
                        routing, paid_register, windows_spec, readings_map,
                        lane_list, invalid_accounts, raw_rows_by_key) else None,
                    lambda: "agy_claude_5h_threshold" if (
                        node_type == "review" and _is_agy_claude(rating, lane, account)
                        and not _agy_claude_5h_ok(account, config)) else None,
                    lambda: local_reason if lane.get("placement") == "local" else None,
                    lambda: "agy_claude_5h_threshold" if (
                        _is_agy_claude(rating, lane, account) and not _agy_claude_5h_ok(account, config)) else None,
                )

                if acct_reason:
                    excluded.append(_row(entry_label, acct_reason))
                    if acct_reason == "local_capacity":
                        local_capacity_blocked.append((rating, lane, account, remaining, norm_model, norm_effort, tier_excess))
                    continue

                pair_survived = True
                candidates.append((rating, lane, account, remaining, norm_model, norm_effort, tier_excess))

            if not skips_key_allow and fresh and not pair_survived and lineage_reason is None:
                permitted = [ a for a in lane_accounts
                    if _account_source_matches_lane(trusted_oauth_lane, a)
                    and not (trusted_oauth_lane and a.get("paid") is not False)
                    and _valid_family(af := _account_family_for_model(a, norm_model, readings_map))
                    and af == rating_family and af not in forbidden
                    and _key_allowed(allowed, lane.get("key"), _norm_str(a.get("account")), norm_model) ]
                if permitted and all(a.get("state") == "exhausted" and not _reading_reset_stale(a, now_dt) for a in permitted):
                    excluded.append(_row(label, "key_allows_only_exhausted"))

    # Small-fix preference gate (implement only): off for restricted/local_only data and when an
    # explicit stage or run placement constraint forces the task off-machine.
    forced_off_machine = (
        (constraint.startswith("host:") and constraint != "host:local")
        or (matched_lanes is not None and any(_plane_of(l.get("placement")) != "local" for l in matched_lanes))
    )
    small_fix_active = (
        node_type == "implement" and not restricted and not data_level_local_only
        and not forced_off_machine and _small_fix_task(node, risk, base_class)
    )

    # S-tier promotion: an S-class task may use an M-tier bounded-fix candidate (tier_excess exactly 1,
    # model tier exactly M, never L) when no exact-fit fast lane is available, before spilling to L tier.
    s_tier_promotion = (
        small_fix_active and base_class == "S" and effective_min_tier == COMPLEXITY_ORDER["S"]
    )

    def _small_fix_tier_ok(cand_tier_excess):
        return cand_tier_excess == 0 or (
            s_tier_promotion and cand_tier_excess == 1
            and effective_min_tier + cand_tier_excess == COMPLEXITY_ORDER["M"])

    def _small_fix_level(lane, account, remaining, cand_model, cand_effort, cand_tier_excess):
        """0: exact-fit fast lane; 1: promoted M-tier fast lane for an S task; 2: not eligible."""
        if not _small_fix_eligible(lane, account, remaining, cand_model, cand_effort, cand_tier_excess):
            return 2
        return 0 if cand_tier_excess == 0 else 1

    def _small_fix_eligible(lane, account, remaining, cand_model, cand_effort, cand_tier_excess):
        if not small_fix_active or not _small_fix_tier_ok(cand_tier_excess) or lane.get("status") != "live":
            return False
        if not _catalog_bounded_fix_fit(model_tiers_map.get(cand_model), cand_effort):
            return False
        if not _is_finite_number(remaining) or not _small_fix_account_healthy(account):
            return False
        # A promoted M-tier lane (tier_excess 1) also needs at least 20% remaining on the routed window.
        if cand_tier_excess != 0 and remaining < _SMALL_FIX_MIN_WINDOW:
            return False
        lid = lane.get("id", "")
        if lid in lane_caps and _positive_count(lane_inflight, lid) >= lane_caps[lid]:
            return False
        plane = _plane_of(lane.get("placement"))
        plane_cap = plane_caps.get(plane) if isinstance(plane_caps, Mapping) else None
        return not (type(plane_cap) is int and _positive_count(plane_loads, plane) >= plane_cap)

    def _uncapped_cloud_count(lane_ids):
        """Load of these cloud lanes; a source without any lane count falls back to its plane count."""
        def source_count(by_lane, by_plane):
            if lane_ids and by_lane:
                return sum(_positive_count(by_lane, lane_id) for lane_id in lane_ids)
            return _positive_count(by_plane, "cloud")

        return max(
            source_count(by_lane, by_plane)
            for by_lane, by_plane in ((lane_inflight, plane_loads), (load_by_lane, load_by_plane))
        )

    def _plane_ratio(plane, placement=None, lid=None):
        if not plane or not isinstance(plane_loads, Mapping):
            return math.inf
        raw = plane_loads.get(plane, 0)
        if type(raw) is not int or raw < 0:
            return math.inf
        raw = max(raw, _positive_count(load_by_plane, plane))
        if _is_uncapped_pure_vendor_cloud(
            placement, plane_caps,
            host_mapped_placements=host_mapped_placements,
            placement_caps=placement_caps,
            lane=lid,
            lane_caps=lane_caps,
        ):
            return 0.0
        cap = plane_caps.get(plane) if isinstance(plane_caps, Mapping) else None
        if cap is None and plane == "cloud":
            # No cap covers the whole plane, so compare each explicit cap with the load it limits.
            ratios = []
            if lid in lane_caps:
                if lane_caps[lid] < 1:
                    return math.inf
                ratios.append(_uncapped_cloud_count({lid}) / lane_caps[lid])
            if placement in placement_caps:
                peers = {row.get("id") for row in lane_list
                         if isinstance(row, dict) and row.get("placement") == placement}
                ratios.append(_uncapped_cloud_count(peers) / placement_caps[placement])
            if not ratios:
                return raw / 1
            return max(ratios)
        if cap is None:
            return raw / 1
        return raw / cap if type(cap) is int and cap > 0 else math.inf

    def _ranked_lane_count(lid):
        return max(_positive_count(lane_inflight, lid), _positive_count(load_by_lane, lid))

    def _lane_load_ratio(lid, plane, placement=None):
        if plane == "cloud" and plane not in plane_caps and placement in placement_caps:
            # Writers and reviewers share the placement's load, even when a lane also has its own cap.
            return _plane_ratio(plane, placement=placement, lid=lid)
        if _is_uncapped_pure_vendor_cloud(
            placement, plane_caps,
            host_mapped_placements=host_mapped_placements,
            placement_caps=placement_caps,
            lane=lid,
            lane_caps=lane_caps,
        ):
            return 0.0
        cap = lane_caps.get(lid) if lid in lane_caps else (
            plane_caps.get(plane) if isinstance(plane_caps, Mapping) else None
        )
        if cap is None and placement is not None and placement in placement_caps:
            cap = placement_caps[placement]
        if cap is None:
            cap = 1
        if type(cap) is not int or cap <= 0:
            return math.inf
        in_lane = _ranked_lane_count(lid)
        if not lane_inflight and isinstance(inflight_by_plane, Mapping):
            raw_plane = inflight_by_plane.get(plane, 0)
            if type(raw_plane) is int and raw_plane > 0:
                return max(raw_plane, in_lane) / cap
        return in_lane / cap

    def _rank_key(cand):
        rating, lane, account, remaining, _norm_model, _norm_effort, cand_tier_excess = cand
        lid = lane.get("id", "")
        placement = lane.get("placement")
        plane = _plane_of(placement)
        weekly_low_or_unk, weekly_unk = _weekly_band(account, readings_map)
        rem_known = _is_finite_number(remaining)
        unknown_in_band = weekly_unk or not rem_known
        neg_rem = -remaining if rem_known else math.inf
        if node_type == "implement":
            # Implement rank key order (owner rule: subscription first, pay-per-use only as fallback):
            # 1. account paid is True ranks last
            # 2. small-fix preference: within a payment tier that holds an eligible exact-fit fast lane,
            #    every candidate that is not itself eligible ranks after the eligible ones. Eligibility is
            #    judged per candidate, so an ineligible exact fit (avoid_for bounded_fix, unhealthy,
            #    capped, not live) is never promoted over an over-provisioned lane; between ineligible
            #    candidates today's order below decides.
            #    Active only for implement, risk small/normal, classify_complexity S or M,
            #    est_lines <= 40, 1 or 2 owned_files that are no tests, repo not restricted/local_only, and no placement
            #    constraint forcing off-machine. Eligible fast lane: catalog best_for has bounded_fix
            #    (not in avoid_for), cand_tier_excess == 0, live lane, weekly (7d) or model
            #    (cursor_models) window >= 20%,
            #    below its lane and plane cap. So an eligible fast lane beats every over-provisioned
            #    candidate; with no eligible fast lane (capped, not live, unhealthy) this level is
            #    constant and today's order applies, which spills off-machine.
            #    S-tier promotion: for a class S task (minimum tier S), an M-tier model
            #    (cand_tier_excess exactly 1, never L) passing the same fast-lane checks is eligible
            #    at level 1 (exact fit is level 0), so an exact fit stays first and an M-tier fast
            #    lane is preferred over spilling to an L-tier lane.
            # 3. plane == "local" ranks after off-machine within the same payment tier
            # 4. weekly_low_or_unk
            # 5. cand_tier_excess
            # 6. work-kind rank
            # 7. lane load ratio
            # 8. rating priority
            # 9. rating priority of the lane
            # 10. expiring/weekly-first cadence (7d > cursor_models/30d > other) then nearest future reset_at
            # then the existing tiebreakers: unknown_in_band, neg_rem, lane id, account, rating id
            return (
                account.get("paid") is True,
                (_small_fix_level(lane, account, remaining, _norm_model, _norm_effort, cand_tier_excess)
                 if (account.get("paid") is True) in small_fix_paid_tiers else 2),
                plane == "local",
                weekly_low_or_unk,
                cand_tier_excess,
                _work_kind_rank(rating, node_work_kinds),
                _lane_load_ratio(lid, plane, placement=placement),
                _priority(rating),
                _priority(lane),
                _expiring_first_key(account, now_dt, readings_map, weekly_low_or_unk),
                unknown_in_band,
                neg_rem,
                lid,
                account.get("account", ""),
                rating.get("id", ""),
            )
        # The review backup rank sits after the payment tier, the local plane flag and the
        # work-kind rank, so it never moves a paid candidate ahead of a subscription one (or the
        # reverse) and never overrides a work-kind specialist. For every other node type, and for
        # every non-backup review candidate, it is the constant 0, so their order is the base order.
        return (
            account.get("paid") is True,
            plane == "local",
            _work_kind_rank(rating, node_work_kinds),
            _review_backup_rank(rating, lane, account) if node_type == "review" else 0,
            weekly_low_or_unk,
            _plane_ratio(plane, placement=placement, lid=lid),
            _priority(rating),
            _priority(lane),
            unknown_in_band,
            neg_rem,
            account.get("account", ""),
            _ranked_lane_count(lid),
            lid,
            rating.get("id", ""),
        )

    # claude_cloud is a backup review placement: within its payment tier it ranks after every other
    # review candidate whose rating priority is better, and before them only when its own rating
    # priority is better than all of them. The best other priority is taken per payment tier, so a
    # candidate in the other tier never decides the backup's rank. Only claude_cloud candidates get a
    # non-zero rank, so the order among the other review candidates is exactly the base order.
    review_backup_others = {}
    if node_type == "review":
        for c in candidates:
            if _last_resort and _is_last_resort(c[0]):
                continue
            if c[1].get("placement") != REVIEW_BACKUP_PLACEMENT:
                review_backup_others.setdefault(c[2].get("paid") is True, []).append(_priority(c[0]))

    def _review_backup_rank(rating, lane, account):
        others = review_backup_others.get(account.get("paid") is True)
        if lane.get("placement") != REVIEW_BACKUP_PLACEMENT or not others:
            return 0
        own = _priority(rating)
        best_other = min(others)
        if best_other < own:
            return 1
        return -1 if own < best_other else 0

    # Payment tiers (paid True/False) that hold an eligible fast lane; level 2 compares within a tier.
    small_fix_paid_tiers = frozenset(
        c[2].get("paid") is True for c in candidates
        if small_fix_active and _small_fix_level(c[1], c[2], c[3], c[4], c[5], c[6]) < 2)
    if _last_resort:
        # Retry mode: last_resort candidates rank after every normal candidate.
        candidates.sort(key=lambda c: (_is_last_resort(c[0]), _rank_key(c)))
    else:
        candidates.sort(key=_rank_key)

    if not candidates and matched_lanes:
        for lane in matched_lanes:
            lane_id_str = _norm_str(lane.get("id"))
            if lane_id_str is None or lane_id_str in visited_matched_lanes:
                continue
            hold = _or_reason(
                lambda: "previous_attempt_failed" if lane_id_str in excluded_lanes else None,
                lambda: "lane_paused" if _lane_paused(lane, now_dt) else None,
                lambda: "lane_forbidden" if lane.get("status") == "forbidden" else None,
            )
            excluded.append(_row(lane_id_str, hold or _placement_rule_reason(lane, **rule_args) or "capability_unrated"))

    def stamped(item, rows=None, **extra):
        item.update({"task_id": task_id, "excluded": excluded if rows is None else rows, "readings_at": taken, **extra})
        return item

    if not candidates:
        backpressure = (node_type == "review" and local_capacity_blocked and (
            not needs_two or _partition_high_risk(local_capacity_blocked, task_id=task_id, disabled_models=disabled_models) is not None))
        return stop("backpressure" if backpressure else "no_legal_candidate", excluded)

    if bundle_assign:
        bundle_legal = [_legal_tuple_to_bundle_candidate(entry, node_work_kinds) for entry in candidates]
        bundle_legal, bundle_extra_excluded = _bundle_apply_extra_exclusions(bundle_legal, routing)
        excluded.extend(bundle_extra_excluded)
        tier, tier_err = resolve_tier(node, routing)
        if tier is None:
            return stop(tier_err or "unknown_task_tier", excluded)
        bundle_pick = _select_bundle(node, bundle_legal, routing, tier)
        rows = _dedupe_excluded(excluded + bundle_pick.get("excluded", []))
        if not bundle_pick.get("ok"):
            return stop(bundle_pick["reason"], rows)
        return stamped(_build_item(bundle_pick["writer_tuple"], disabled_models), rows, writer=bundle_pick["writer"],
                       reviewers=bundle_pick["reviewers"], final_round_rescue=bundle_pick.get("final_round_rescue"),
                       fallback=bundle_pick["fallback"])

    if needs_two:
        chosen = _partition_high_risk(candidates, task_id=task_id, disabled_models=disabled_models,
                                      first_seat_ok=(lambda c: not _is_last_resort(c[0])) if _last_resort else None)
        if chosen is None:
            return stop("two_reviewer_families_unavailable", excluded)
        return stamped(chosen)
    chosen = _build_item(candidates[0], disabled_models)
    if _last_resort and _is_last_resort(candidates[0][0]):
        chosen["last_resort"] = True
    return stamped(chosen, single_legal_candidate=len(candidates) == 1)

# --- Bundle tier / topology / fallback selection (post-gate legal candidates only) ---

def _derive_family_from_model(model, rules):
    model_str = _norm_str(model)
    mapping = rules.get("model_family") if isinstance(rules, dict) else None
    if model_str is None or not isinstance(mapping, list):
        return None
    matches = []
    for entry in mapping:
        if not isinstance(entry, dict):
            continue
        prefix, family = _norm_str(entry.get("prefix")), _norm_str(entry.get("family"))
        if prefix and family and _valid_family(family) and model_str.startswith(prefix):
            matches.append(family)
    unique = set(matches)
    return next(iter(unique)) if len(unique) == 1 else None

def resolve_tier(task, rules):
    """Map task type and optional size to a capability tier via rules tier_table."""
    bad = (None, "unknown_task_tier")
    if not isinstance(task, dict) or not isinstance(rules, dict):
        return bad
    task_type = _norm_str(task.get("type"))
    size, lines = task.get("size"), None
    if task_type is None:
        return bad
    if size is not None:
        raw = size.get("estimate_lines") if isinstance(size, dict) else None
        if not isinstance(size, dict) or "estimate_lines" not in size or not _count_ok(raw):
            return bad
        lines = raw
    table = rules.get("tier_table")
    if not isinstance(table, list):
        return bad
    matched = []
    for entry in table:
        if not isinstance(entry, dict) or _norm_str(entry.get("task_type")) != task_type:
            continue
        max_lines, min_lines = entry.get("max_lines"), entry.get("min_lines")
        if (max_lines is not None or min_lines is not None) and lines is None:
            continue
        if (max_lines is not None and (not _count_ok(max_lines) or lines > max_lines)
                or min_lines is not None and (not _count_ok(min_lines) or lines < min_lines)):
            continue
        tier = _norm_str(entry.get("tier"))
        if tier is not None:
            matched.append(tier)
    if len(set(matched)) > 1:
        return None, "tier_ambiguous"
    return (matched[0], None) if matched else bad

def _dedupe_excluded(excluded):
    seen, out = set(), []
    for item in excluded:
        if not isinstance(item, dict):
            continue
        key = (item.get("cand"), item.get("reason"))
        if key in seen:
            continue
        seen.add(key)
        out.append(_row(*key))
    return out

def _unknown_submitted_outcome(task):
    """Refuse unknown-submitted tasks; idle/normal status values stay legal."""
    if not isinstance(task, dict):
        return None
    val = task.get("unknown_submitted")
    if val is True:
        return "unknown_submitted"
    if val is not None and val is not False:
        return "invalid_task"
    for field in ("submit_state", "status"):
        if field not in task:
            continue
        field_val = task[field]
        if field_val is None or field_val is False:
            continue
        if field_val == "unknown_submitted":
            return "unknown_submitted"
        if not isinstance(field_val, str):
            return "invalid_task"
    return None

def _bundle_cand_id(candidate):
    return _norm_str(candidate.get("id")) if isinstance(candidate, dict) else None

def _bundle_slot(candidate):
    slot = candidate.get("slot") if isinstance(candidate, dict) else None
    return slot if isinstance(slot, tuple) and len(slot) == 3 else None

def _bundle_sort_key(candidate, *, writer=False):
    return ( candidate.get("work_kind_rank", 0), candidate.get("lane_priority", 999) if writer else 0,
        _priority({"priority": candidate.get("priority", 999)}), _bundle_cand_id(candidate) or "", )

def _bundle_list_has(candidate, key, value):
    items = candidate.get(key) if isinstance(candidate, dict) else None
    return isinstance(items, list) and value in items

def _bundle_pick_refuse(reason, excluded=None):
    return {"ok": False, "reason": reason, "excluded": _dedupe_excluded(excluded) if excluded else []}

def _bundle_slot_assignment(candidate):
    return { "cand": _bundle_cand_id(candidate), "family": candidate.get("family"), "account": candidate.get("account"),
        "model": candidate.get("model"), "lane_vendor": candidate.get("lane_vendor"),
        "paid": candidate.get("paid") is True, }

def _bundle_filter_role_tier(legal_candidates, tier, role):
    excluded, kept = [], []
    for raw in legal_candidates:
        if not _bundle_list_has(raw, "roles", role):
            continue
        if role == "reviewer" and raw.get("family") == "deepseek":
            excluded.append(_row(_bundle_cand_id(raw), "below_min_tier"))
            continue
        if not _bundle_list_has(raw, "tiers", tier):
            excluded.append(_row(_bundle_cand_id(raw), "tier_mismatch"))
            continue
        kept.append(raw)
    kept.sort(key=lambda candidate: _bundle_sort_key(candidate, writer=role == "writer"))
    return kept, excluded

def _bundle_needed_reviewer_count(risk):
    return 1 if risk in ("small", "normal") else 2

def _bundle_valid_prior_family(value):
    fam = _norm_str(value)
    if fam is None or not _valid_family(fam):
        return None
    return fam

def _bundle_validate_topology(writer_cand, reviewer_cands, risk, prior_family, round_num):
    writer_fam, writer_acct = writer_cand.get("family"), writer_cand.get("account")
    writer_slot = _bundle_slot(writer_cand)
    if writer_slot is None:
        return False
    if round_num == 3 and prior_family is not None and writer_fam == prior_family:
        return False
    if len(reviewer_cands) != _bundle_needed_reviewer_count(risk):
        return False
    seen_slots, seen_families, seen_accounts = {writer_slot}, {writer_fam}, {writer_acct}
    for reviewer in reviewer_cands:
        rev_slot, rev_fam, rev_acct = _bundle_slot(reviewer), reviewer.get("family"), reviewer.get("account")
        if rev_slot is None or rev_slot in seen_slots or rev_fam in seen_families or rev_acct in seen_accounts:
            return False
        seen_slots.add(rev_slot)
        seen_families.add(rev_fam)
        seen_accounts.add(rev_acct)
    return True

def _bundle_reviewer_combos(pool, needed, writer):
    if needed > len(pool):
        return []
    writer_fam, writer_acct = writer.get("family"), writer.get("account")
    combos = [ combo for combo in combinations(pool, needed)
        if len(set(fams := [item.get("family") for item in combo])) == needed and writer_fam not in fams
        and len(set(accts := [item.get("account") for item in combo])) == needed and writer_acct not in accts ]
    combos.sort(key=lambda combo: tuple(_bundle_sort_key(item) for item in combo))
    return combos

def _bundle_search(writers, reviewers_pool, risk, round_num, prior_family):
    for writer in writers:
        needed = _bundle_needed_reviewer_count(risk)
        for combo in _bundle_reviewer_combos(reviewers_pool, needed, writer):
            if _bundle_validate_topology(writer, combo, risk, prior_family, round_num):
                return writer, list(combo)
    return None, None

def _bundle_value_set(writer, reviewers, getter):
    values = {getter(writer)}
    values.update(getter(reviewer) for reviewer in reviewers)
    values.discard(None)
    return values

def _bundle_assigned_slots(writer, reviewer_cands):
    return _bundle_value_set(writer, reviewer_cands, _bundle_slot)

def _bundle_assigned_accounts(writer, reviewer_cands):
    return _bundle_value_set(writer, reviewer_cands, lambda cand: cand.get("account"))

def _bundle_build_fallback(primary, pool, substitution_ok):
    primary_slot = _bundle_slot(primary)
    used_slots = {primary_slot}
    alternates = []
    for cand in pool:
        slot = _bundle_slot(cand)
        if slot in used_slots:
            continue
        if not substitution_ok(cand):
            continue
        alternates.append(cand)
        used_slots.add(slot)
    return alternates

def _select_bundle(task, legal_candidates, routing, tier):
    """Pick writer/reviewers/rescue/fallback from route-gated legal candidates."""
    risk, round_num = task.get("risk", "normal"), task.get("round", 1)
    prior_family = _bundle_valid_prior_family(task.get("prior_writer_family")) if round_num == 3 else None
    writers, ex_w = _bundle_filter_role_tier(legal_candidates, tier, "writer")
    reviewers_pool, ex_r = _bundle_filter_role_tier(legal_candidates, tier, "reviewer")
    all_excluded = ex_w + ex_r
    if not writers:
        return _bundle_pick_refuse("no_writer_candidate", all_excluded)
    search_writers = [writer for writer in writers if writer.get("family") != prior_family] if round_num == 3 else writers
    if round_num == 3 and not search_writers:
        return _bundle_pick_refuse("insufficient_rescue_writer", all_excluded)
    writer, reviewer_cands = _bundle_search(search_writers, reviewers_pool, risk, round_num, prior_family)
    if writer is None:
        return _bundle_pick_refuse("insufficient_reviewers", all_excluded)
    assigned_slots = _bundle_assigned_slots(writer, reviewer_cands)
    assigned_accounts = _bundle_assigned_accounts(writer, reviewer_cands)

    def writer_substitution_ok(cand):
        slot = _bundle_slot(cand)
        return (slot is not None and slot not in assigned_slots and cand.get("account") not in assigned_accounts
                and _bundle_validate_topology(cand, reviewer_cands, risk, prior_family, round_num))

    def assigned_rows(pool, primary, ok):
        return [_bundle_slot_assignment(item) for item in _bundle_build_fallback(primary, pool, ok)]

    def reviewer_ok(slot_idx):
        def ok(cand, slot_idx=slot_idx, fixed=reviewer_cands, accounts=assigned_accounts):
            slot, current = _bundle_slot(cand), fixed[slot_idx]
            slot_acct = current.get("account")
            other_slots = _bundle_assigned_slots(writer, fixed) - {_bundle_slot(current)}
            other_accounts = accounts - ({slot_acct} if slot_acct is not None else set())
            if slot is None or slot in other_slots or cand.get("account") in other_accounts:
                return False
            replaced = list(fixed)
            replaced[slot_idx] = cand
            return _bundle_validate_topology(writer, replaced, risk, prior_family, round_num)
        return ok

    rescue_pool = search_writers if round_num == 3 else ()
    return {"ok": True, "writer": _bundle_slot_assignment(writer), "writer_tuple": writer["_tuple"],
            "reviewers": [_bundle_slot_assignment(item) for item in reviewer_cands],
            "final_round_rescue": _bundle_slot_assignment(writer) if round_num == 3 else None,
            "fallback": {"writer": assigned_rows(writers, writer, writer_substitution_ok),
                         "reviewers": [assigned_rows(reviewers_pool, primary, reviewer_ok(idx))
                                       for idx, primary in enumerate(reviewer_cands)],
                         "final_round_rescue": assigned_rows(rescue_pool, writer, writer_substitution_ok) if round_num == 3 else []},
            "excluded": all_excluded}
