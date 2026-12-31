"""Deterministic capability, placement, account routing."""

from collections.abc import Mapping
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import fnmatch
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
from .route_complexity import (  # noqa: F401
    BANNED_MODEL_EFFORT,
    CATALOG_RATING_SOURCE_PREFIX,
    COMPLEXITY_CLASSES,
    COMPLEXITY_ORDER,
    TRUSTED_VERIFICATION_SOURCES,
    _CATALOG_TIER_CACHE,
    _CLASS_BY_ORDER,
    _EXTENDED_NODE,
    _EXTENDED_RATING,
    _EXTENDED_ROUTING,
    _LANE,
    _LANES,
    _NULLABLE_TEXT,
    _ROUTE_RISK_TO_EFFORT,
    _SMALL_FIX_HEALTH_WINDOWS,
    _SMALL_FIX_KIND,
    _SMALL_FIX_MAX_FILES,
    _SMALL_FIX_MAX_LINES,
    _SMALL_FIX_MIN_WINDOW,
    _SMALL_FIX_RISKS,
    _STAGE_CONFIG,
    _STICKINESS_OBJ,
    _TEST_FILE_PATTERNS,
    _TIER_ENUM,
    _UNQUALIFIED_PROVIDER_TOKENS,
    _auto_launch,
    _catalog_bounded_fix_fit,
    _catalog_effort_tier,
    _deepseek_group_launch_ok,
    _deepseek_in_paid_accounts,
    _disabled_model_set,
    _effective_rating_tier,
    _evidence_has_1214,
    _expiring_first_key,
    _extract_est_lines,
    _extract_state_machine_paths,
    _has_duplicate_lane_ids,
    _has_provider_prefix,
    _index_stage_register,
    _invalid_launch_models,
    _is_test_path,
    _launch_model_banned,
    _load_catalog_data,
    _load_catalog_model_tiers,
    _norm_rel_path,
    _normalize_model,
    _parse_stickiness_obj,
    _parse_tier,
    _parse_writer_family_list,
    _partition_launch_models,
    _path_matches_pattern,
    _rating_launch_unqualified,
    _resolve_catalog_entries,
    _resolve_forbidden_families,
    _resolve_model_tiers_map,
    _resolve_node_writer_stickiness,
    _resolve_rating_effort,
    _resolve_run_constraint_lanes,
    _resolve_stage_constraint,
    _seen_duplicate,
    _small_fix_account_healthy,
    _small_fix_task,
    _stage_name_from,
    _tier_from_catalog_entry,
    _tiers_from_catalog_entries,
    _unqualified_for_node,
    _unqualified_launch_models,
    _valid_constraint_token,
    _valid_lanes_config,
    _validate_constraint_value,
    _validate_work_kinds,
    _weekly_band,
    _work_kind_rank,
    _writer_actual_verified,
    check_route_satisfies_constraint,
    classify_complexity,
    deepseek_1214_version_evidence_ok,
    escalate_min_tier_for_substantive_failures,
    model_tier_from_catalog,
    parse_run_placement_constraint,
    update_writer_stickiness,
)
from .route_paid import (  # noqa: F401
    BASE_AGENT_ALLOWED_PLACEMENTS,
    DEFAULT_ACCOUNT_WINDOWS,
    DELIVERABLE_REVIEW_PLACEMENTS,
    AccountReading,
    NodeEgressFacts,
    PaidRegister,
    RepoPolicy,
    StageRegister,
    _EXTENDED_SUBSCRIPTION_WINDOWS,
    _ORCA_OAUTH_ACCOUNT_SOURCE,
    _PAID_UNKNOWN_FALLBACK_GROUPS,
    _UNSET,
    _WINDOW_STORAGE_ALIASES,
    _account_family_for_model,
    _account_source_matches_lane,
    _agy_window_value,
    _denied_placements_for_repo,
    _exhausted_empty_paid,
    _exhausted_empty_reading,
    _index_raw_reading_rows,
    _invalid_lanes_excluded,
    _is_invalid_oauth_lane,
    _is_oauth_shadow_row,
    _is_trusted_local_oauth_lane,
    _key_allow_match,
    _key_allowed,
    _key_exclusion_reason,
    _lane_requires_balance,
    _lane_subscription_spec,
    _lane_subscription_windows,
    _oauth_shadow_lanes,
    _paid_allow_matches,
    _paid_gate_blocked,
    _paid_lane_launch_model,
    _parse_accounts_by_row,
    _placement_banned,
    _remaining_window,
    _repo_denied_placements,
    _repo_egress,
    _resolve_orca_remote_config,
    _review_placement_deliverable,
    _routing_window_spec,
    _schema_view,
    _subscription_windows_without_nulls,
    _trusted_group_members,
    _unknown_subscription_allowed_windows,
    _unknown_subscription_reading,
    _window_allowed,
    _window_spec_for_account,
    _window_storage_key,
    _window_value,
    may_choose_paid,
    may_egress,
    parse_accounts,
    parse_node_egress,
    parse_paid_register,
    parse_repo_policy,
    parse_stage_register,
    parse_windows_spec,
    preflight_lanes_config,
    remote_dispatch_exclusion,
)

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

ALLOWED_RATING_SOURCES = frozenset({"owner line", "benchmark"})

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
# Backup review placement: chosen only when every higher-priority review candidate is gone.
REVIEW_BACKUP_PLACEMENT = "claude_cloud"
VM_IMPLEMENT_EXCLUSION = "vm_implement_not_supported"
ROUTE_ITEM_KEYS = ( "placement", "agent", "family", "model", "effort", "account", "lane_id", "entry", "submit_point",
    "reject_codes", "decided_by", )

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
    if node_type == "review" and not _review_placement_deliverable(lane, orca_remote_cfg, cursor_environments):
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
    return isinstance(node, dict) and _norm_str(node.get("type")) == "review" and node.get("risk") == "high"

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
        if node_type == "review" and norm_model is not None:
            derived_family = inferred_model_family
            lineage_reason = ("unknown_model" if derived_family is None else
                              "family_mismatch" if derived_family != rating_family else None)
        writer_inferred_family = (
            inferred_model_family
            if node_type == "implement" and writer_excluded and norm_model is not None else None
        )
        catalog_tier, avoided = _catalog_effort_tier(
            model_tiers_map.get(norm_model), norm_effort,
            node_type, configured_tiers.get(norm_model),
        )
        rating_model_tier = _effective_rating_tier(catalog_tier, rating_tier_overrides.get(idx))
        tier_excess = 0
        below_min_tier = avoided or (deepseek_rating and node_type == "review")
        if not avoided and enforce_writer_tier and effective_min_tier is not None:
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
                    rating_family in writer_excluded or writer_inferred_family in writer_excluded) else None,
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
                excl_agent = (
                    lane.get("orca_agent") or rating_agent
                    if lane.get("placement") == "remote-a"
                    else rating_agent
                )
                reason = ((None if _capped_only else cap_reason)
                          or remote_dispatch_exclusion(excl_agent, lane.get("placement"), orca_config=orca_remote_cfg)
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
                agy_5h_blocked = _is_agy_claude(rating, lane, account) and not _agy_claude_5h_ok(account, config)
                local_excl = local_reason if lane.get("placement") == "local" else None
                acct_reason = _or_reason(
                    lambda: "invalid_account" if (
                        acct_name is None or _reading_identity_bad(account)
                        or acct_name == "unknown" or _family_unhashable(acct_family)) else None,
                    lambda: "oauth_lane_forbids_paid" if (trusted_oauth_lane and paid_val is not False) else None,
                    lambda: "invalid_account" if acct_name in invalid_accounts else None,
                    lambda: "sibling_account" if _last_resort and acct_name in _excluded_accounts else None,
                    lambda: "writer_family" if acct_family in forbidden or derived_family in forbidden else None,
                    lambda: "excluded_writer_family" if acct_family in writer_excluded else None,
                    lambda: "account_family_mismatch" if (
                        not _valid_family(acct_family) or acct_family != rating_family) else None,
                    lambda: lineage_reason,
                    lambda: "deepseek_forbids_paid" if is_deepseek_cand and (
                        paid_val is not False or _deepseek_in_paid_accounts(routing, rating_group, acct_name)) else None,
                    lambda: "deepseek_untrusted_member" if is_deepseek_cand and (
                        ds_members is None or acct_name not in ds_members) else None,
                    lambda: "oauth_account_source_mismatch" if not _account_source_matches_lane(trusted_oauth_lane, account) else None,
                    lambda: "payment_unknown" if not _is_exact_bool(paid_val) else None,
                    lambda: "capacity_" + state if state != "enough" else None,
                    lambda: _key_exclusion_reason(key_match) if not key_ok else None,
                    lambda: "cooldown" if in_cooldown else None,
                    lambda: "subscription_not_exhausted" if paid_val is True and _paid_gate_blocked(
                        paid_readings.get(paid_key), parsed_accounts, unread_rows, rating_group,
                        routing, paid_register, windows_spec, readings_map,
                        lane_list, invalid_accounts, raw_rows_by_key) else None,
                    lambda: (
                        ("agy_claude_5h_threshold" if agy_5h_blocked else local_excl)
                        if node_type == "review"
                        else (local_excl or ("agy_claude_5h_threshold" if agy_5h_blocked else None))
                    ),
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
