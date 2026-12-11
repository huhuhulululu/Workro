"""Deterministic capability, placement, account routing."""

from collections.abc import Mapping
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import combinations
import math
from pathlib import Path
import re
from .model_lineage import infer_family_from_model
from .policy import (ConfigFileError, load_json_config, load_repo_policy, merge_repo_policies,
                     read_config_object, read_optional_config_object, resolve_config_dir,
                     validate_routing_catalog, _entry_explicitly_allows_egress)
from .scheduler import _resolve_claimed_and_model
from .types import STANDARD_ACCOUNT_WINDOW_KEYS, VALID_FAMILIES, blocked, parse_qualified_launch_model, strict_reading_token, valid_launch_model
from .readings import restrict_lane_accounts
from .schema import (valid_object, validate, ALLOWED_WORK_KINDS, WORK_KINDS,
                     GROUPS, MEMBERS, PAID_REGISTER, WINDOWS, ACCOUNT, LANE, LANES,
                     STAGE, ROUTING, RISK_EFFORT, NODE, STAGE_CONFIG, REPO_POLICY, LEGACY_POLICY)

ALLOWED_RISKS = frozenset(RISK_EFFORT["keys"])
ALLOWED_DATA_LEVELS = frozenset({"normal", "phi", "local_only"})
LANE_INFLIGHT_CAP_KEY = "max_inflight_dispatches_by_lane"
PLANE_CAP_KEY = "plane_caps"
PLANES = frozenset({"cloud", "remote", "vm", "local"})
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
        return None, f"{prefix}.value must be an object containing cloud, local, remote, vm"
    values = raw["value"]
    missing = PLANES - values.keys()
    if missing:
        return None, f"{prefix}.value missing " + ", ".join(sorted(missing))
    unexpected = values.keys() - PLANES
    if unexpected:
        return None, f"{prefix}.value has unexpected keys: " + ", ".join(sorted(map(str, unexpected)))
    for plane in sorted(PLANES):
        if type(values[plane]) is not int or values[plane] < 1:
            return None, f"{prefix}.value: {plane} must be a positive integer"
    if not _valid_cap_wrapper(raw):
        return None, f"{prefix} has invalid wrapper metadata"
    _, local_max, workers_ok = _parse_local_workers(limits)
    if not workers_ok or values["local"] != local_max:
        return None, f"{prefix}.value: local must match the valid local_workers hard cap"
    return dict(values), None


def _data_level_requires_local_only(node):
    return node.get("data_level", "normal") != "normal"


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
BASE_AGENT_ALLOWED_PLACEMENTS = {
    "claude": frozenset({"claude_cloud", "agy_cloud", "local"}),
    "agy": frozenset({"agy_cloud", "remote-a", "local"}),
    "cursor": frozenset({"cursor_cloud", "local"}),
}
# Placements that can deliver a review verdict; A2 lifts non-local lanes here one by one.
DELIVERABLE_REVIEW_PLACEMENTS = frozenset({"local", "remote-a", "agy_cloud"})
DEFAULT_ACCOUNT_WINDOWS = {
    "subscription": {"required": ("5h", "7d"), "optional": ("30d",)},
    "paid": {"required": (), "optional": ("5h", "7d", "30d")},
}
ROUTE_ITEM_KEYS = (
    "placement",
    "agent",
    "family",
    "model",
    "effort",
    "account",
    "lane_id",
    "entry",
    "submit_point",
    "reject_codes",
    "decided_by",
)


_NULLABLE_TEXT = {"any_of": [{"type": "str"}, {"type": "null"}]}
_LANE = {
    "any_of": [
        {**branch, "optional": {**branch.get("optional", {}), "paused_until": _NULLABLE_TEXT}}
        for branch in LANE["any_of"]
    ]
}
_LANES = {
    **LANES,
    "keys": {
        **LANES["keys"],
        "lanes": {**LANES["keys"]["lanes"], "item": _LANE},
    },
}
_STAGE_CONFIG = {
    **STAGE_CONFIG,
    "optional": {
        **STAGE_CONFIG["optional"],
        "lanes": _LANES["keys"]["lanes"],
    },
}


def _time(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result if result.tzinfo else None
    except ValueError:
        return None


def _reading_reset_stale(account, now_dt):
    reset_raw = account.get("reset_at")
    if reset_raw is None:
        return False
    reset_dt = _time(reset_raw)
    return reset_dt is None or now_dt is None or reset_dt <= now_dt


def _lane_paused(lane, now_dt):
    if "paused" in lane and lane["paused"] is not False:
        return True
    paused_until = lane.get("paused_until")
    if paused_until is None:
        return False
    pause_dt = _time(paused_until)
    return pause_dt is None or now_dt is None or pause_dt > now_dt

def _norm_str(value):
    if not isinstance(value, str):
        return None
    return value if value and value == value.strip() else None


_AGY_GROUPS = frozenset(("Gemini Models", "Claude and GPT models"))


def _strict_reading_token(value):
    return strict_reading_token(value)


def _reading_violations(rows):
    """Return structural validity and accounts violating exact uniqueness rules."""
    by_account = {}
    for row in rows:
        if not isinstance(row, dict):
            return False, set()
        lane = row.get("lane")
        account = row.get("account")
        group = row.get("group")
        paid = row.get("paid")
        if (not _strict_reading_token(lane) or not _strict_reading_token(account)
                or account == "unknown" or type(group) is not str
                or type(paid) is not bool):
            return False, set()
        by_account.setdefault(account, []).append(row)
    invalid = set()
    for account, account_rows in by_account.items():
        if len(account_rows) == 1:
            continue
        groups = [row.get("group") for row in account_rows]
        if (all(row.get("lane") == "agy" for row in account_rows)
                and len(groups) == len(set(groups))
                and all(group in _AGY_GROUPS for group in groups)
                and all(row.get("paid") is account_rows[0].get("paid") for row in account_rows)):
            continue
        invalid.add(account)
    return True, invalid


def _is_exact_bool(value):
    return value is True or value is False


def _is_finite_number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _is_nonneg_finite_number(value):
    return _is_finite_number(value) and value >= 0


def _valid_family(value):
    return isinstance(value, str) and value in VALID_FAMILIES


def _valid_reject_codes(codes):
    if not isinstance(codes, list) or not codes:
        return False
    for code in codes:
        is_int = not isinstance(code, bool) and isinstance(code, int) and code != 0
        is_str = _norm_str(code) is not None
        if not (is_int or is_str):
            return False
    return True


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


def _weekly_behind(account):
    windows = account.get("windows") if isinstance(account, dict) else None
    weekly = windows.get("7d") if isinstance(windows, dict) else None
    return _is_finite_number(weekly) and weekly < 20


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
        if isinstance(item, str):
            norm = _norm_str(item)
        elif isinstance(item, dict):
            norm = _norm_str(item.get("model"))
        else:
            return None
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


def _normalize_effort(effort):
    norm = _norm_str(effort)
    if norm is None:
        return None
    low = norm.lower()
    if low in BANNED_MODEL_EFFORT or "fast" in low:
        return None
    return norm


def _resolve_rating_effort(effort, risk):
    if isinstance(effort, dict):
        if isinstance(risk, str) and risk in ALLOWED_RISKS and validate(effort, RISK_EFFORT):
            return effort[risk], effort["normal"]
        return None, None
    normalized = _normalize_effort(effort)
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
    if not isinstance(constraint, str):
        return "invalid_placement_constraint", None
    if constraint in ("any", "local_only"):
        return None, constraint
    if constraint.startswith("host:"):
        alias = constraint[5:]
        if alias and alias == alias.strip() and not any(ch.isspace() for ch in alias) and (alias.lower() != "local" or alias == "local"):
            return None, constraint
    return "invalid_placement_constraint", None


def _valid_constraint_token(token):
    return (
        isinstance(token, str)
        and bool(token)
        and token == token.strip()
        and not token.startswith("-")
        and not any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in token)
        and ":" not in token
        and "@" not in token
    )


def parse_run_placement_constraint(constraint):
    """Validate and parse a per-run placement or lane constraint (fail-closed)."""
    if not isinstance(constraint, str) or not constraint or constraint != constraint.strip():
        return "invalid_placement_constraint", None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in constraint):
        return "invalid_placement_constraint", None
    if constraint == "any":
        return None, ("any", None)
    if constraint == "local_only":
        return None, ("placement", "local")
    if constraint.startswith("host:"):
        alias = constraint[5:]
        if _valid_constraint_token(alias) and (alias.lower() != "local" or alias == "local"):
            return None, ("placement", alias)
        return "invalid_placement_constraint", None
    if constraint.startswith("lane:"):
        lane_id = constraint[5:]
        if _valid_constraint_token(lane_id):
            return None, ("lane", lane_id)
        return "invalid_placement_constraint", None
    if ":" in constraint:
        return "invalid_placement_constraint", None
    if "@" in constraint:
        parts = constraint.split("@")
        if len(parts) != 2:
            return "invalid_placement_constraint", None
        agent, place = parts
        if _valid_constraint_token(agent) and _valid_constraint_token(place) and (place.lower() != "local" or place == "local"):
            return None, ("agent_placement", (agent, place))
        return "invalid_placement_constraint", None
    if (
        _valid_constraint_token(constraint)
        and (constraint.lower() != "local" or constraint == "local")
        and constraint.lower() not in ("any", "local_only")
    ):
        return None, ("auto", constraint)
    return "invalid_placement_constraint", None


def _resolve_run_constraint_lanes(parsed, raw_lanes):
    kind, val = parsed
    if kind == "any":
        return None, None
    lanes = [lane for lane in (raw_lanes or ()) if isinstance(lane, dict)]
    if kind == "placement":
        matched = [lane for lane in lanes if _norm_str(lane.get("placement")) == val]
    elif kind == "lane":
        matched = [lane for lane in lanes if _norm_str(lane.get("id")) == val]
    elif kind == "agent_placement":
        agent, place = val
        matched = [
            lane for lane in lanes
            if _norm_str(lane.get("agent")) == agent and _norm_str(lane.get("placement")) == place
        ]
    elif kind == "auto":
        by_place = [lane for lane in lanes if _norm_str(lane.get("placement")) == val]
        by_id = [lane for lane in lanes if _norm_str(lane.get("id")) == val]
        if by_place and by_id:
            if {_norm_str(l.get("id")) for l in by_place} != {_norm_str(l.get("id")) for l in by_id}:
                return "ambiguous_placement_constraint", None
            matched = by_place
        else:
            matched = by_place or by_id
    else:
        return "invalid_placement_constraint", None
    if not matched:
        return "unknown_placement_constraint", None
    return None, matched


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
        if (
            _norm_str(lane.get("id")) == lane_id
            and _norm_str(lane.get("placement")) == placement
            and _norm_str(lane.get("agent")) == agent
        ):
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


def _has_duplicate_lane_ids(lanes_cfg):
    lanes = lanes_cfg.get("lanes") if isinstance(lanes_cfg, dict) else None
    if not isinstance(lanes, list):
        return False
    seen = set()
    for lane in lanes:
        if not isinstance(lane, dict):
            continue
        lane_id = _norm_str(lane.get("id"))
        if lane_id is None:
            continue
        if lane_id in seen:
            return True
        seen.add(lane_id)
    return False


def _without_soft_caps(lanes_cfg):
    """Drop optional per-lane soft_cap so schema stays closed. None means the value is malformed."""
    if not isinstance(lanes_cfg, dict) or not isinstance(lanes_cfg.get("lanes"), list):
        return lanes_cfg
    cleaned, changed = [], False
    for lane in lanes_cfg["lanes"]:
        if isinstance(lane, dict) and "soft_cap" in lane:
            val = lane["soft_cap"]
            if type(val) is not int or val < 0:
                return None
            changed = True
            lane = {k: v for k, v in lane.items() if k != "soft_cap"}
        cleaned.append(lane)
    return {**lanes_cfg, "lanes": cleaned} if changed else lanes_cfg


def _valid_lanes_config(lanes_cfg):
    cleaned = _without_soft_caps(lanes_cfg)
    return cleaned is not None and validate(cleaned, _LANES) and not _has_duplicate_lane_ids(cleaned)


def _resolve_stage_constraint(node, lanes_cfg):
    """Allow-list gate: resolve stage placement constraint strictly from trusted stage register."""
    lane_register = {}
    if isinstance(lanes_cfg, dict) and "stages" in lanes_cfg:
        raw_lane_stages = lanes_cfg["stages"]
        if not isinstance(raw_lane_stages, list):
            return "invalid_stage", None
        indexed = _index_stage_register(raw_lane_stages)
        if indexed is None:
            return "invalid_stage", None
        lane_register = indexed

    # Placement constraints belong to the trusted register.
    if lane_register:
        node_stage_names = None
        if "stages" in node:
            raw_node_stages = node["stages"]
            if not isinstance(raw_node_stages, list) or not raw_node_stages:
                return "invalid_stage", None
            node_stage_names = []
            seen_names = set()
            for entry in raw_node_stages:
                if not isinstance(entry, dict):
                    return "invalid_stage", None
                if "placement_constraint" in entry:
                    return "invalid_placement_constraint", None
                name = _norm_str(entry.get("name"))
                if name is None or name in seen_names:
                    return "invalid_stage", None
                if name not in lane_register:
                    return "unregistered_stage", None
                seen_names.add(name)
                node_stage_names.append(name)

        if "stage" in node:
            explicit = node["stage"]
            if isinstance(explicit, str):
                stage_name = _norm_str(explicit)
            elif isinstance(explicit, dict):
                if "placement_constraint" in explicit:
                    return "invalid_placement_constraint", None
                stage_name = _norm_str(explicit.get("name"))
            else:
                return "invalid_stage", None
            if stage_name is None:
                return "invalid_stage", None
            if node_stage_names is not None and stage_name not in node_stage_names:
                return "invalid_stage", None
        elif node_stage_names is not None:
            if len(node_stage_names) > 1:
                return "ambiguous_stage", None
            stage_name = node_stage_names[0]
        else:
            return "stage_required", None

        if stage_name not in lane_register:
            return "unregistered_stage", None
        return None, lane_register[stage_name]["placement_constraint"]

    return "stage_required", None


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

    actual = writer.get("actual_family")
    families = writer.get("actual_families", ())
    if "actual_families" in writer and (
        not isinstance(families, (list, tuple, set, frozenset)) or not families
        or not all(_valid_family(family) for family in families)
    ):
        return "writer_group_unknown", None
    inferred = None
    if "served_model" in writer or "model" in writer:
        model = writer.get("served_model", writer.get("model"))
        inferred, error = _resolve_claimed_and_model(actual, model)
        if error is not None:
            return error, None
        actual = inferred
    if actual is not None and not _valid_family(actual):
        return "writer_group_unknown", None
    if actual is not None and families and actual not in families:
        return "contradictory_writer_family", None
    if _writer_actual_verified(writer):
        if families:
            return None, frozenset(families)
        if actual is not None:
            return None, frozenset({actual})

    group = writer.get("group")
    groups = routing.get("groups")
    if not isinstance(group, str) or not group.strip() or not isinstance(groups, dict) or group not in groups:
        return "writer_group_unknown", None
    group_families = groups[group]
    if not isinstance(group_families, list) or not group_families or not all(_valid_family(f) for f in group_families):
        return "writer_group_unknown", None

    forbidden = set(group_families)
    if inferred is not None:
        forbidden.add(inferred)
    requested = writer.get("requested_family")
    if requested is not None and requested != "":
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


def _invalid_launch_models(routing):
    ratings = routing.get("ratings") if isinstance(routing, dict) else None
    disabled = _disabled_model_set(routing)
    return [
        _norm_str(rating.get("id")) or f"ratings[{index}]"
        for index, rating in enumerate(ratings if isinstance(ratings, list) else ())
        if isinstance(rating, dict) and "launch_model" in rating
        and (not valid_launch_model(rating["launch_model"], rating.get("model"))
             or _launch_model_banned(rating["launch_model"], disabled))
    ]


def load_config(config_dir=None, example_dir=None, env=None):
    """Load operator routing config and expose the first unreadable required file."""
    from .readings import load_readings_map

    config = {}
    for name in ("routing", "lanes", "limits"):
        try:
            config[name] = load_json_config(
                f"{name}.json", config_dir=config_dir, example_dir=example_dir, env=env,
                fallback_to_example=example_dir is not None, required=True,
            )
        except ConfigFileError as exc:
            return {"reason": str(exc)}
        if name == "routing" and (invalid := _invalid_launch_models(config[name])):
            return {"reason": f"invalid_launch_model ({', '.join(invalid)})"}
        if name == "limits":
            limits = config[name]
            _, plane_error = _parse_plane_caps(limits)
            if plane_error:
                return {"reason": plane_error}
            if not _parse_inflight_cap_map(limits, LANE_INFLIGHT_CAP_KEY, min_val=0)[1]:
                return {"reason": "invalid threshold in limits.json"}
    local_dir = resolve_config_dir(config_dir, env)
    try:
        config["settings"] = read_optional_config_object(local_dir / "config.json")
    except ConfigFileError as exc:
        return {"reason": str(exc)}
    config["repo_policy"] = load_repo_policy(config_dir=local_dir, example_dir=example_dir,
                                             settings=config["settings"])
    readings_map = load_readings_map(local_dir / "readings-map.json")
    if not readings_map.get("valid"):
        return {"reason": readings_map.get("reason", "invalid readings-map.json")}
    config["readings_map"] = readings_map
    from . import orca_remote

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


def _review_placement_deliverable(lane, orca_config):
    placement = lane.get("placement")
    if placement not in DELIVERABLE_REVIEW_PLACEMENTS:
        return False
    if placement in ("local", "agy_cloud"):
        return True
    return orca_config is not None and lane.get("agent") in orca_config.agents


def _placement_banned(agent, placement, routing):
    norm_agent = _norm_str(agent)
    norm_placement = _norm_str(placement)
    if norm_agent is None or norm_placement is None:
        return False
    low_agent = norm_agent.lower()
    low_placement = norm_placement.lower()
    allowed_placements = BASE_AGENT_ALLOWED_PLACEMENTS.get(low_agent)
    if allowed_placements is not None and low_placement not in allowed_placements:
        return True
    extra = routing.get("agent_placement_bans")
    if isinstance(extra, list):
        for entry in extra:
            if not isinstance(entry, dict):
                continue
            ban_agent = _norm_str(entry.get("agent"))
            ban_place = _norm_str(entry.get("placement"))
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
        if (
            isinstance(req, (list, tuple))
            and isinstance(opt, (list, tuple))
            and all(_norm_str(k) is not None for k in req)
            and all(_norm_str(k) is not None for k in opt)
        ):
            return tuple(req), tuple(opt)
        return None
    default = DEFAULT_ACCOUNT_WINDOWS[acct_type]
    return default["required"], default["optional"]


def _window_storage_key(req_key: str) -> str:
    if req_key == "weekly":
        return "7d"
    if req_key in ("5 hours", "5h"):
        return "5h"
    if req_key in ("7 days", "7d"):
        return "7d"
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


def _window_spec_for_account(account, routing, readings_map=None):
    paid = account.get("paid")
    if paid is False:
        lane = _norm_str(account.get("lane"))
        if lane is None:
            return _routing_window_spec(routing, "subscription")
        if isinstance(readings_map, dict) and not readings_map.get("valid"):
            return None
        from .readings import subscription_required_windows

        req = subscription_required_windows(lane, readings_map=readings_map)
        if not req:
            return None
        opt_spec = _routing_window_spec(routing, "subscription")
        if opt_spec is None:
            return None
        return req, opt_spec[1]
    if paid is True:
        paid_spec = _routing_window_spec(routing, "paid")
        if paid_spec is None:
            return None
        req, opt = paid_spec
        if any(key == "balance" for key in req):
            return req, opt
        return req, opt
    return None


def _remaining_window(account, routing=None, readings_map=None):
    """Allow-list gate: every required window must be valid finite non-negative; optional windows may be None or valid; unknown keys rejected."""
    windows = account.get("windows")
    if not isinstance(windows, dict) or not windows:
        return None
    spec = _window_spec_for_account(account, routing, readings_map=readings_map)
    if spec is None:
        return None
    required, optional = spec
    allowed_keys = set(STANDARD_ACCOUNT_WINDOW_KEYS)
    for key in required + optional:
        allowed_keys.add(_window_storage_key(key))
    if any(key not in allowed_keys for key in windows):
        return None
    nums = []
    for key in required:
        val = _window_value(account, windows, key)
        if not _is_finite_number(val) or val < 0:
            return None
        nums.append(val)
    for key in optional:
        val = _window_value(account, windows, key)
        if val is None:
            continue
        if not _is_finite_number(val) or val < 0:
            return None
        nums.append(val)
    return min(nums) if nums else None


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
    if not validate(routing, ROUTING) or not isinstance(routing.get("paid_accounts"), dict):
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
    if not validate(routing, ROUTING):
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


def parse_accounts(raw_list, routing, lanes_cfg=None, now=None):
    if not validate(raw_list, {"type": "list", "item": ACCOUNT, "unique": True, "min": 1}) or not _valid_lanes_config(lanes_cfg):
        return None
    now_dt = None
    if now is not None:
        now_dt = _time(now)
        if now_dt is None:
            return None
    specs = parse_windows_spec(routing)
    if specs is None or not isinstance(raw_list, list) or not raw_list:
        return None
    lanes = lanes_cfg.get("lanes") if isinstance(lanes_cfg, dict) else None
    if not isinstance(lanes, list) or not lanes:
        return None
    account_lanes = {entry.get("account_lane", entry.get("agent")) for entry in lanes
                     if isinstance(entry, dict) and _norm_str(entry.get("account_lane", entry.get("agent"))) is not None}
    groups = routing.get("groups") if isinstance(routing, dict) else None
    if not validate(groups, GROUPS) or not groups:
        return None
    if any(_norm_str(group) is None or not isinstance(families, list) or not families
           or any(not _valid_family(family) for family in families)
           or len(set(families)) != len(families) for group, families in groups.items()):
        return None
    readings = []
    for raw in raw_list:
        if not validate(raw, ACCOUNT):
            return None
        if (not _strict_reading_token(raw.get("lane"))
                or not _strict_reading_token(raw.get("account"))
                or raw.get("account") == "unknown"):
            return None
        if raw["lane"] not in account_lanes or raw.get("family") not in groups.get(raw["group"], ()):
            return None
        if not _valid_family(raw.get("family")) or not _is_exact_bool(raw.get("paid")):
            return None
        if raw.get("state") not in ("enough", "exhausted", "unknown"):
            return None
        windows = raw.get("windows")
        required, optional = specs[raw["paid"]]
        if not isinstance(windows, dict) or not windows:
            return None
        allowed_keys = set(STANDARD_ACCOUNT_WINDOW_KEYS)
        for key in required + optional:
            allowed_keys.add(_window_storage_key(key))
        if any(key not in allowed_keys for key in windows):
            return None
        for key in required:
            val = _window_value(raw, windows, key)
            if not _is_nonneg_finite_number(val):
                return None
        for key, value in windows.items():
            if not _is_nonneg_finite_number(value):
                return None
        eff_state = "unknown" if (now_dt is not None and _reading_reset_stale(raw, now_dt)) else raw["state"]
        readings.append(AccountReading(raw["lane"], raw["account"], raw["family"], raw["group"],
                                       raw["paid"], eff_state, tuple(sorted(windows.items()))))
    valid, invalid = _reading_violations(raw_list)
    if not valid or invalid:
        return None
    return tuple(readings)


@dataclass(frozen=True)
class RepoPolicy:
    repos: tuple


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
    if not validate(policy, REPO_POLICY) or (legacy_policy is not None and not validate(legacy_policy, LEGACY_POLICY)):
        return None
    embedded = policy.get("legacy_policy")
    if legacy_policy is not None and "legacy_policy" in policy and legacy_policy != embedded:
        return None
    legacy = legacy_policy if legacy_policy is not None else embedded
    merged = merge_repo_policies(policy, legacy)
    if merged is None:
        return None
    repos = []
    for name, entry in merged["repos"].items():
        if _norm_str(name) is None:
            return None
        repos.append((name, not _entry_explicitly_allows_egress(entry)))
    return RepoPolicy(tuple(sorted(repos)))


def parse_stage_register(lanes):
    lanes = _without_soft_caps(lanes)
    if lanes is None or not validate(lanes, _STAGE_CONFIG) or _has_duplicate_lane_ids(lanes):
        return None
    indexed = _index_stage_register(lanes.get("stages"))
    if not indexed:
        return None
    return StageRegister(tuple((name, entry["placement_constraint"]) for name, entry in indexed.items()))


def parse_node_egress(node, lanes):
    lanes = _without_soft_caps(lanes)
    if lanes is None or not validate(node, NODE) or not validate(lanes, _STAGE_CONFIG) or _has_duplicate_lane_ids(lanes):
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
    if node.get("data_level") not in (None, "normal"):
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


def may_choose_paid(account, accounts, members, paid_register, windows_spec, groups):
    if (type(account) is not AccountReading or type(accounts) is not tuple
            or not accounts or any(type(item) is not AccountReading for item in accounts)
            or type(members) is not tuple or not members
            or any(_norm_str(name) is None for name in members)
            or len(set(members)) != len(members)
            or type(paid_register) is not PaidRegister or type(windows_spec) is not tuple
            or len(windows_spec) != 2):
        return False
    if any(
        _norm_str(item.lane) is None or _norm_str(item.account) is None
        or _norm_str(item.group) is None or not _valid_family(item.family)
        or not _is_exact_bool(item.paid) or item.state not in ("enough", "exhausted", "unknown")
        or type(item.windows) is not tuple or not item.windows
        or any(type(window) is not tuple or len(window) != 2
               or _norm_str(window[0]) is None or not _is_nonneg_finite_number(window[1])
               for window in item.windows)
        for item in (account,) + accounts
    ):
        return False
    if (type(paid_register.groups) is not tuple
            or any(type(entry) is not tuple or len(entry) != 2 or _norm_str(entry[0]) is None
                   or type(entry[1]) is not tuple or not entry[1]
                   or any(_norm_str(name) is None for name in entry[1])
                   for entry in paid_register.groups)):
        return False
    if any(type(spec) is not tuple or len(spec) != 2
           or any(type(part) is not tuple or any(_norm_str(name) is None for name in part)
                  for part in spec) for spec in windows_spec):
        return False
    for item in accounts:
        required, optional = windows_spec[item.paid]
        names = tuple(name for name, _ in item.windows)
        if (len(set(names)) != len(names) or not set(required).issubset(names)
                or any(name not in required + optional for name in names)):
            return False
    valid, invalid = _reading_violations(
        [{"lane": item.lane, "account": item.account, "group": item.group, "paid": item.paid}
         for item in accounts]
    )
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
    return (set(members) == {item.account for item in subscriptions}
            and all(item.state == "exhausted" for item in subscriptions))


def may_egress(node, policy, stages):
    if type(node) is not NodeEgressFacts or type(policy) is not RepoPolicy or type(stages) is not StageRegister:
        return False
    if (_norm_str(node.repo) is None or _norm_str(node.stage) is None
            or node.repo_class != "normal" or node.task_local_only is not False
            or node.no_model_read != ()):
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
    return (repos.get(node.repo) is False and constraint is not None
            and constraint not in ("local_only", "host:local"))


def _key_allow_match(allowed_list, key, account_name, model):
    if _norm_str(key) is None or account_name is None or _norm_str(model) is None:
        return None
    if not all(isinstance(entry, dict) for entry in allowed_list):
        return None
    matches = [
        entry
        for entry in allowed_list
        if entry.get("key") == key
        and entry.get("account") == account_name
        and entry.get("model") == model
    ]
    return matches[0] if len(matches) == 1 else None


def _key_allowed(allowed_list, key, account_name, model):
    match = _key_allow_match(allowed_list, key, account_name, model)
    return match is not None and match.get("allowed") is True


def _key_exclusion_reason(match):
    if (match is not None
            and match.get("allowed") is False
            and type(match.get("why")) is str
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


def _is_agy_claude(rating, lane, account):
    return rating.get("agent") == "claude" and (
        lane.get("id") == "agy-claude"
        or lane.get("account_lane") == "agy"
        or account.get("lane") == "agy"
    )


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


def _build_item(candidate):
    rating, lane, account, _, norm_model, norm_effort = candidate
    return {
        "placement": lane["placement"],
        "agent": rating["agent"],
        "family": rating["family"],
        "model": norm_model,
        **({"launch_model": rating["launch_model"]} if "launch_model" in rating else {}),
        "effort": norm_effort,
        "account": account["account"],
        "lane_id": lane["id"],
        "entry": lane["entry"],
        "submit_point": lane["submit_point"],
        "reject_codes": list(lane["reject_codes"]),
        "decided_by": {
            "capability_rating": rating["id"],
            "source": rating["source"],
        },
    }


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
    seen = set()
    for rating in ratings if isinstance(ratings, list) else ():
        if not isinstance(rating, dict):
            continue
        rid = _norm_str(rating.get("id"))
        if rid is None:
            continue
        if rid in seen:
            return True
        seen.add(rid)
    return False


def _bundle_task_precheck(node, routing):
    """Bundle task-level checks before candidate filtering; return refusal reason or None."""
    unk = _unknown_submitted_outcome(node)
    if unk is not None:
        return unk
    if "round" in node:
        round_num = node["round"]
        if isinstance(round_num, bool) or not isinstance(round_num, int) or round_num < 1:
            return "invalid_round"
    if node.get("round", 1) == 3:
        if _bundle_valid_prior_family(node.get("prior_writer_family")) is None:
            return "missing_prior_writer_family"
    return None


def _legal_tuple_to_bundle_candidate(entry, node_work_kinds=frozenset()):
    rating, lane, account, _remaining, norm_model, _norm_effort = entry
    metered = rating.get("metered") is True if isinstance(rating, dict) else False
    paid = account.get("paid") is True or metered
    rating_id = rating["id"]
    return {
        "id": rating_id,
        "slot": (rating_id, lane["id"], account["account"]),
        "family": rating["family"],
        "account": account["account"],
        "lane_id": lane["id"],
        "model": norm_model,
        "roles": list(rating.get("roles") or ()),
        "tiers": list(rating.get("tiers") or ()),
        "priority": rating.get("priority", 999),
        "lane_priority": _priority(lane),
        "work_kind_rank": _work_kind_rank(rating, node_work_kinds),
        "lane_vendor": _norm_str(rating.get("lane_vendor")) or _norm_str(lane.get("placement")),
        "paid": paid,
        "metered": metered,
        "rating": rating,
        "account_row": account,
        "_tuple": entry,
    }


def _bundle_apply_extra_exclusions(legal_candidates, routing):
    """Bundle-only exclusions on route-gated candidates (model_family, paid_allow, metered)."""
    excluded = []
    kept = []
    paid_allow = routing.get("paid_allow") if isinstance(routing, dict) else None
    for cand in legal_candidates:
        rating = cand.get("rating") or {}
        label = cand.get("id")
        if not isinstance(rating.get("roles"), list):
            continue
        if _rating_metered_type_invalid(rating):
            excluded.append({"cand": label, "reason": "invalid_paid_flag"})
            continue
        mf_reason = _model_family_gate_reason(cand.get("family"), cand.get("model"), routing)
        if mf_reason is not None:
            excluded.append({"cand": label, "reason": mf_reason})
            continue
        account_row = cand.get("account_row") or {}
        paid_lane = account_row.get("paid") is True or rating.get("metered") is True
        if paid_lane and not _paid_allow_matches(
            cand.get("family"), cand.get("model"), account_row.get("group"), paid_allow
        ):
            excluded.append({"cand": label, "reason": "paid_not_allowed"})
            continue
        kept.append(cand)
    return kept, excluded


def _partition_high_risk(candidates, task_id=None):
    primary = None
    second = None
    for idx, cand in enumerate(candidates):
        partner = next(
            (
                other
                for other in candidates[idx + 1 :]
                if other[0]["family"] != cand[0]["family"] and other[2]["account"] != cand[2]["account"]
            ),
            None,
        )
        if partner is not None:
            primary = cand
            second = partner
            break
    if primary is None or second is None:
        return None

    chosen = _build_item(primary)
    second_item = _build_item(second)
    chosen["single_legal_candidate"] = sum(
        candidate[0]["family"] != second[0]["family"]
        and candidate[2]["account"] != second[2]["account"]
        for candidate in candidates
    ) == 1
    second_item["single_legal_candidate"] = sum(
        candidate[0]["family"] != primary[0]["family"]
        and candidate[2]["account"] != primary[2]["account"]
        for candidate in candidates
    ) == 1
    second_item["task_id"] = task_id
    chosen["second_reviewer"] = second_item
    return chosen


def _invalid_lanes_excluded(lanes_cfg):
    """Collect offending lane/stage identifiers when lanes_cfg fails schema.LANES."""
    lanes_cfg = _without_soft_caps(lanes_cfg)
    if lanes_cfg is None or not isinstance(lanes_cfg, dict):
        return [{"cand": "lanes", "reason": "invalid_lanes_config"}]
    out = []
    for key, item_schema, id_field in (("lanes", _LANE, "id"), ("stages", STAGE, "name")):
        items = lanes_cfg.get(key)
        if isinstance(items, list) and items:
            seen = []
            seen_ids = set()
            for idx, item in enumerate(items):
                item_id = _norm_str(item.get(id_field)) if isinstance(item, dict) else None
                bad_stage = (
                    key == "stages"
                    and isinstance(item, dict)
                    and _validate_constraint_value(item.get("placement_constraint"))[0] is not None
                )
                dup_id = item_id is not None and item_id in seen_ids
                if not validate(item, item_schema) or item in seen or dup_id or bad_stage:
                    label = item_id or f"{key}[{idx}]"
                    out.append({"cand": label, "reason": "invalid_lanes_config"})
                if item_id is not None:
                    seen_ids.add(item_id)
                seen.append(item)
        else:
            out.append({"cand": key, "reason": "invalid_lanes_config"})
    for key in sorted(set(lanes_cfg) - {"stages", "lanes"}, key=str):
        out.append({"cand": f"lanes.{key}", "reason": "invalid_lanes_config"})
    return _dedupe_excluded(out) or [{"cand": "lanes", "reason": "invalid_lanes_config"}]


def preflight_lanes_config(config_dir, *, repo=None, catalog_path=None, placement_constraint=None, data_level=None):
    """Read-only startup check of lanes, rated catalog models, live status, and repo policy."""
    cfg_dir = Path(config_dir)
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
            if data_level in ("local_only", "phi") and not any(lane.get("placement") == "local" for lane in matched):
                cands = ", ".join(f"{lane['id']}: data_level_local_only" for lane in matched)
                return f"data_level_local_only ({cands})"
            now_dt = datetime.now(timezone.utc)
            live_matched = [
                lane for lane in matched
                if not _lane_paused(lane, now_dt)
                and lane.get("status") == "live"
                and all(_norm_str(lane.get(field)) is not None for field in ("id", "placement", "entry", "submit_point", "probe"))
                and _valid_reject_codes(lane.get("reject_codes"))
            ]
            if not live_matched:
                reasons = [
                    f"{lane['id']}: {'lane_paused' if _lane_paused(lane, now_dt) else ('lane_forbidden' if lane.get('status') == 'forbidden' else 'lane_not_live')}"
                    for lane in matched
                ]
                return f"no_legal_candidate ({', '.join(reasons)})"
            if repo is not None and not any(lane.get("placement") == "local" for lane in live_matched):
                repo_name = _norm_str(repo)
                effective = parse_repo_policy(load_repo_policy(config_dir=cfg_dir))
                allows_egress = (
                    repo_name is not None
                    and effective is not None
                    and dict(effective.repos).get(repo_name) is False
                )
                if not allows_egress:
                    cands = ", ".join(f"{lane['id']}: local_only" for lane in live_matched)
                    return f"no_legal_candidate ({cands})"
    try:
        routing_doc = read_config_object(cfg_dir / "routing.json")
    except ConfigFileError as exc:
        return None if exc.kind == "missing" else f"invalid_routing_config: {exc}"
    if invalid := _invalid_launch_models(routing_doc):
        return f"invalid_launch_model ({', '.join(invalid)})"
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
        repo_name = _norm_str(repo)
        effective = parse_repo_policy(load_repo_policy(config_dir=cfg_dir))
        allows_egress = (
            repo_name is not None
            and effective is not None
            and dict(effective.repos).get(repo_name) is False
        )
        if not allows_egress and rated_live and not any(lane.get("placement") == "local" for lane in rated_live):
            non_local = ", ".join(lane["id"] for lane in rated_live)
            return f"repo_local_only_no_local_lane ({repo_name or repo}: {non_local})"
    return None


def route(node, config, snapshot, now, inflight_by_lane=None, *, excluded_lanes=(),
          review_excluded_families=(), required_reviewer_families=None,
          placement_constraint=None, inflight_by_plane=None):
    if not isinstance(snapshot, dict):
        snapshot = {}
    taken = snapshot.get("taken_at") if isinstance(snapshot.get("taken_at"), str) else None

    if not isinstance(node, dict):
        return blocked("invalid_node", readings_at=taken)
    task_id = _norm_str(node.get("id"))
    run_constraint = None
    if placement_constraint is not None:
        rc_err, run_constraint = parse_run_placement_constraint(placement_constraint)
        if rc_err is not None:
            return blocked(rc_err, readings_at=taken, task_id=task_id)
    raw_data = node.get("data")
    if raw_data is not None and not isinstance(raw_data, dict):
        return blocked("invalid_node", readings_at=taken, task_id=task_id)
    data_level_local_only = _data_level_requires_local_only(node)
    if data_level_local_only:
        node = _apply_local_only_node_data(node)
        raw_data = node.get("data")
    bundle_assign = node.get("bundle_assign") is True
    data = raw_data if isinstance(raw_data, dict) else {}

    if "no_model_read" in data and data["no_model_read"] != []:
        return blocked("file_isolation_unavailable", readings_at=taken, task_id=task_id)

    if "round" in node:
        round_num = node["round"]
        if isinstance(round_num, bool) or not isinstance(round_num, int) or round_num < 0:
            return blocked("invalid_round", readings_at=taken, task_id=task_id)
        if round_num > 3:
            return blocked("round_limit", readings_at=taken, task_id=task_id)

    node_type = _norm_str(node.get("type"))
    if node_type is None:
        return blocked("invalid_task_type", readings_at=taken, task_id=task_id)

    if not isinstance(config, dict):
        config = {}

    raw_lanes_cfg = config.get("lanes")
    if data_level_local_only:
        lanes_cfg = raw_lanes_cfg
        if not isinstance(lanes_cfg, dict):
            return blocked("invalid_routing_config", readings_at=taken, task_id=task_id)
        lanes_raw = lanes_cfg.get("lanes")
        if not isinstance(lanes_raw, list):
            return blocked("invalid_routing_config", readings_at=taken, task_id=task_id)
        local_lanes = [lane for lane in lanes_raw if isinstance(lane, dict) and lane.get("placement") == "local" and lane.get("status") == "live"]
        if not local_lanes:
            return blocked("data_level_local_only", readings_at=taken, task_id=task_id)
        config = copy.deepcopy(config)
        config["lanes"]["lanes"] = local_lanes
        node = dict(node)
        node["data"] = dict(node.get("data") or {})
        node["data"].update({"task_local_only": True, "repo_class": "normal"})

    risk = node.get("risk", "normal")
    if not isinstance(risk, str) or risk not in ALLOWED_RISKS:
        return blocked("invalid_risk", readings_at=taken, task_id=task_id)
    wk_err, node_work_kinds = _validate_work_kinds(node)
    if wk_err is not None:
        return blocked(wk_err, readings_at=taken, task_id=task_id)
    routing = config.get("routing") if isinstance(config.get("routing"), dict) else {}
    lanes_cfg = config.get("lanes") if isinstance(config.get("lanes"), dict) else {}

    constraint_err, constraint = _resolve_stage_constraint(node, lanes_cfg)
    if constraint_err is not None:
        return blocked(constraint_err, readings_at=taken, task_id=task_id)
    if "host_verify" in node_work_kinds and constraint.startswith("host:") and constraint != "host:local":
        return blocked("host_verify_placement_conflict", readings_at=taken, task_id=task_id)

    disabled_models = _disabled_model_set(routing)
    if disabled_models is None:
        return blocked("invalid_routing_config", readings_at=taken, task_id=task_id)

    ratings = routing.get("ratings") if isinstance(routing.get("ratings"), list) else []
    if invalid := _invalid_launch_models(routing):
        return blocked("invalid_launch_model", [{"cand": name, "reason": "invalid_launch_model"} for name in invalid], taken, task_id=task_id)
    rating_work_kinds_map = {}
    invalid_work_kind_ratings = []
    for idx, rating in enumerate(ratings):
        if isinstance(rating, dict):
            r_wk_err, r_wk = _validate_work_kinds(rating)
            if r_wk_err is not None:
                rating_id = _norm_str(rating.get("id")) or f"ratings[{idx}]"
                invalid_work_kind_ratings.append({"cand": rating_id, "reason": r_wk_err})
            else:
                rating_work_kinds_map[idx] = r_wk
    if invalid_work_kind_ratings:
        return blocked("invalid_work_kinds", invalid_work_kind_ratings, taken, task_id=task_id)

    if not isinstance(review_excluded_families, (list, tuple, set, frozenset)) or not all(
        _valid_family(family) for family in review_excluded_families
    ):
        return blocked("invalid_review_excluded_families", readings_at=taken, task_id=task_id)
    if required_reviewer_families is not None and (
        type(required_reviewer_families) is not int or required_reviewer_families not in (1, 2)
    ):
        return blocked("invalid_required_reviewer_families", readings_at=taken, task_id=task_id)
    forbidden = frozenset()
    if node_type == "review":
        # For graph reviews the scheduler can supply all writer families without a single writer record.
        if "writer" in node or not review_excluded_families:
            writer_err, forbidden = _resolve_forbidden_families(node.get("writer"), routing)
            if writer_err is not None:
                return blocked(writer_err, readings_at=taken, task_id=task_id)
        forbidden = forbidden.union(review_excluded_families)

    needs_two = node_type == "review" and (
        required_reviewer_families == 2 if required_reviewer_families is not None else node.get("risk") == "high"
    )
    readings_map = config.get("readings_map") if isinstance(config.get("readings_map"), dict) else None
    if isinstance(readings_map, dict) and not readings_map.get("valid"):
        return blocked("readings_invalid", readings_at=taken, task_id=task_id)

    accounts = snapshot.get("accounts") if isinstance(snapshot.get("accounts"), list) else []
    readings_valid, invalid_accounts = _reading_violations(accounts)
    if not readings_valid:
        return blocked("readings_invalid", readings_at=taken, task_id=task_id)

    if bundle_assign:
        if _duplicate_rating_ids(ratings):
            return blocked("id_collision", readings_at=taken, task_id=task_id)
        bundle_task_err = _bundle_task_precheck(node, routing)
        if bundle_task_err is not None:
            return blocked(bundle_task_err, readings_at=taken, task_id=task_id)

    if not _valid_lanes_config(raw_lanes_cfg):
        return blocked("invalid_lanes_config", _invalid_lanes_excluded(raw_lanes_cfg), taken, task_id=task_id)

    matched_lanes = None
    matched_lane_ids = None
    if run_constraint is not None and run_constraint[0] != "any":
        rc_resolve_err, matched_lanes = _resolve_run_constraint_lanes(run_constraint, raw_lanes_cfg.get("lanes"))
        if rc_resolve_err is not None:
            return blocked(
                rc_resolve_err,
                [{"cand": placement_constraint, "reason": rc_resolve_err}],
                taken,
                task_id=task_id,
            )
        if data_level_local_only and not any(lane.get("placement") == "local" for lane in matched_lanes):
            return blocked(
                "data_level_local_only",
                [{"cand": lane["id"], "reason": "data_level_local_only"} for lane in matched_lanes],
                taken,
                task_id=task_id,
            )
        matched_lane_ids = frozenset(lane["id"] for lane in matched_lanes)

    limits = config.get("limits")
    lane_caps, lane_caps_ok = _parse_inflight_cap_map(limits, LANE_INFLIGHT_CAP_KEY, min_val=0)
    plane_caps, plane_error = _parse_plane_caps(limits)
    if plane_error:
        return blocked(plane_error, readings_at=taken, task_id=task_id)
    if not lane_caps_ok or lane_caps is None:
        return blocked("invalid threshold in limits.json", readings_at=taken, task_id=task_id)
    lane_inflight = inflight_by_lane if isinstance(inflight_by_lane, Mapping) else {}

    effective_policy = parse_repo_policy(config.get("repo_policy"), config.get("legacy_repo_policy"))
    if "legacy_repo_policy" in config and config["legacy_repo_policy"] is None:
        effective_policy = None
    restricted = not may_egress(
        parse_node_egress(node, lanes_cfg), effective_policy, parse_stage_register(lanes_cfg)
    )

    now_dt = _time(now)
    taken_dt = _time(taken)
    freshness = _limit_number(config, "freshness_s")
    fresh = bool(
        now_dt is not None
        and taken_dt is not None
        and freshness is not None
        and 0 <= (now_dt - taken_dt).total_seconds() <= freshness
    )
    local_ok = _local_capacity_ok(snapshot, config, fresh)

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
    parsed_accounts = parse_accounts(accounts, routing, lanes_cfg, now=now) if fresh else None
    paid_readings = {(item.lane, item.account, item.group): item for item in parsed_accounts or ()}
    paid_register = parse_paid_register(routing)
    windows_spec = parse_windows_spec(routing)

    excluded = []
    candidates = []
    local_capacity_blocked = []
    visited_matched_lanes = set()
    orca_remote_cfg = _resolve_orca_remote_config(config)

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
        rating_id = _norm_str(rating.get("id"))
        rating_source = rating.get("source")
        rating_family = rating.get("family")
        rating_group = _norm_str(rating.get("group"))
        lineage_reason = None
        derived_family = None
        if node_type == "review" and not bundle_assign and norm_model is not None:
            derived_family = infer_family_from_model(norm_model)
            if derived_family is None:
                lineage_reason = "unknown_model"
            elif derived_family != rating_family:
                lineage_reason = "family_mismatch"

        for lane in lane_list:
            if not isinstance(lane, dict) or _norm_str(lane.get("agent")) != rating_agent:
                continue
            lane_id_str = lane.get("id") if isinstance(lane.get("id"), str) else ""
            if matched_lane_ids is not None and lane_id_str in matched_lane_ids:
                visited_matched_lanes.add(lane_id_str)
            label = lane_id_str + "/" + str(norm_model if norm_model is not None else raw_model)
            reason = None
            if matched_lane_ids is not None and lane_id_str not in matched_lane_ids:
                reason = "placement_constraint"
            elif lane_id_str in excluded_lanes:
                reason = "previous_attempt_failed"
            elif norm_model is None or norm_effort is None:
                reason = "disabled_model"
            elif _lane_paused(lane, now_dt):
                reason = "lane_paused"
            elif lane.get("status") == "forbidden":
                reason = "lane_forbidden"
            elif rating_id is None or not is_allowed_rating_source(rating_source, norm_model, source_effort) or rating_group is None:
                reason = "capability_unrated"
            elif not _valid_family(rating_family):
                reason = "invalid_family"
            elif rating_family in forbidden:
                reason = "writer_family"
            elif node_work_kinds and rating_work_kinds and node_work_kinds.isdisjoint(rating_work_kinds):
                reason = "work_kind_mismatch"
            elif _placement_banned(rating_agent, lane.get("placement"), routing):
                reason = "agent_placement_banned"
            elif (
                lane.get("status") != "live"
                or any(_norm_str(lane.get(field)) is None for field in ("id", "placement", "entry", "submit_point", "probe"))
                or not _valid_reject_codes(lane.get("reject_codes"))
            ):
                reason = "lane_not_live"
            elif restricted and lane.get("placement") != "local":
                reason = "local_only"
            elif not restricted and constraint.startswith("host:") and lane.get("placement") != constraint[5:]:
                reason = "placement_constraint"
            elif node_type == "review" and not _review_placement_deliverable(lane, orca_remote_cfg):
                reason = "review_placement_not_deliverable"
            elif lane_id_str in lane_caps and lane_inflight.get(lane_id_str, 0) >= lane_caps[lane_id_str]:
                reason = "lane_inflight_cap"
            elif (
                (plane := _plane_of(lane.get("placement"))) not in ("", "local")
                and type(plane_caps.get(plane)) is int
                and _positive_count(plane_loads, plane) >= plane_caps[plane]
            ):
                reason = "plane_inflight_cap"
            else:
                reason = remote_dispatch_exclusion(
                    rating_agent, lane.get("placement"), orca_config=orca_remote_cfg
                )

            if reason:
                excluded.append({"cand": label, "reason": reason})
                continue

            group_accounts = [a for a in accounts if isinstance(a, dict) and a.get("group") == rating_group]

            expected_account_lane = _norm_str(lane.get("account_lane")) if "account_lane" in lane else rating_agent
            lane_accounts = (
                [a for a in group_accounts if _norm_str(a.get("lane")) == expected_account_lane]
                if expected_account_lane is not None
                else []
            )
            lane_accounts, availability = restrict_lane_accounts(
                lane, lane_accounts, fresh=fresh, now_dt=now_dt, capacity_fresh=snapshot.get("capacity_fresh"),
            )
            if availability is not None:
                excluded.append({"cand": label, "reason": f"lane_unavailable:{lane_id_str}:{availability}"})
                continue
            if not lane_accounts:
                excluded.append({"cand": label, "reason": "account_reading_missing"})
                continue
            direct = lane.get("key") == "direct"
            pair_survived = False

            for account in lane_accounts:
                acct_name = _norm_str(account.get("account"))
                entry_label = label + "/" + str(account.get("account"))
                acct_family = _account_family_for_model(account, norm_model, readings_map)
                paid_val = account.get("paid")

                if not fresh or _reading_reset_stale(account, now_dt):
                    state = "unknown"
                    remaining = None
                else:
                    raw_state = account.get("state")
                    if raw_state == "enough":
                        remaining = _remaining_window(account, routing, readings_map=readings_map)
                        state = "enough" if remaining is not None and remaining > 0 else "unknown"
                    elif raw_state == "exhausted":
                        state = "exhausted"
                        remaining = None
                    else:
                        state = "unknown"
                        remaining = None

                key_match = None if direct else _key_allow_match(allowed, lane.get("key"), acct_name, norm_model)
                key_ok = direct or (key_match is not None and key_match.get("allowed") is True)
                cooldown_raw = account.get("cooldown_until")
                in_cooldown = False
                if cooldown_raw is not None:
                    cd_dt = _time(cooldown_raw)
                    in_cooldown = cd_dt is None or now_dt is None or cd_dt > now_dt

                acct_reason = None
                paid_key = (account.get("lane"), account.get("account"), account.get("group"))
                if (acct_name is None or acct_name in invalid_accounts
                        or not _strict_reading_token(account.get("lane"))
                        or not _strict_reading_token(account.get("account"))
                        or acct_name == "unknown"):
                    acct_reason = "invalid_account"
                elif acct_family in forbidden or derived_family in forbidden:
                    acct_reason = "writer_family"
                elif not _valid_family(acct_family) or acct_family != rating_family:
                    acct_reason = "account_family_mismatch"
                elif lineage_reason is not None:
                    acct_reason = lineage_reason
                elif not _is_exact_bool(paid_val):
                    acct_reason = "payment_unknown"
                elif state != "enough":
                    acct_reason = "capacity_" + state
                elif not key_ok:
                    acct_reason = _key_exclusion_reason(key_match)
                elif in_cooldown:
                    acct_reason = "cooldown"
                elif paid_val is True and not may_choose_paid(
                    paid_readings.get(paid_key),
                    parsed_accounts, _trusted_group_members(routing, rating_group),
                    paid_register, windows_spec, routing.get("groups")):
                    acct_reason = "subscription_not_exhausted"
                elif node_type == "review" and _is_agy_claude(rating, lane, account) and not _agy_claude_5h_ok(account, config):
                    acct_reason = "agy_claude_5h_threshold"
                elif lane.get("placement") == "local" and not local_ok:
                    acct_reason = "local_capacity"
                elif _is_agy_claude(rating, lane, account) and not _agy_claude_5h_ok(account, config):
                    acct_reason = "agy_claude_5h_threshold"

                if acct_reason:
                    excluded.append({"cand": entry_label, "reason": acct_reason})
                    if acct_reason == "local_capacity":
                        local_capacity_blocked.append((rating, lane, account, remaining, norm_model, norm_effort))
                    continue

                pair_survived = True
                candidates.append((rating, lane, account, remaining, norm_model, norm_effort))

            if not direct and fresh and not pair_survived and lineage_reason is None:
                permitted = [
                    a
                    for a in lane_accounts
                    if _valid_family(af := _account_family_for_model(a, norm_model, readings_map))
                    and af == rating_family
                    and af not in forbidden
                    and _key_allowed(allowed, lane.get("key"), _norm_str(a.get("account")), norm_model)
                ]
                if permitted and all(a.get("state") == "exhausted" and not _reading_reset_stale(a, now_dt) for a in permitted):
                    excluded.append({"cand": label, "reason": "key_allows_only_exhausted"})

    def _off_machine(c):
        return _plane_of(c[1].get("placement")) not in ("", "local")

    def _rank_prefix(c):
        lane = c[1]
        return (
            node_type == "review" and lane.get("placement") != "remote-a",
            _work_kind_rank(c[0], node_work_kinds),
            _priority(lane) if node_type == "implement" else 0,
            _priority(c[0]),
            _priority(lane),
            c[2].get("paid") is True,
        )

    def _rank_tail(c):
        lane = c[1]
        lid = lane.get("id", "")
        return (-c[3], c[2].get("account", ""), _positive_count(lane_inflight, lid), lid, c[0].get("id", ""))

    # Spread only reorders off-machine candidates that already tie on kind, priority, and paid.
    healthy = {_plane_of(c[1].get("placement")) for c in candidates if _off_machine(c) and not _weekly_behind(c[2])}

    def _spread_tuple(c):
        lane = c[1]
        lid = lane.get("id", "")
        plane = _plane_of(lane.get("placement"))
        cap = lane.get("soft_cap")
        behind = _weekly_behind(c[2]) and any(other != plane for other in healthy)
        over = type(cap) is int and cap >= 0 and _positive_count(lane_inflight, lid) >= cap
        return (behind, _positive_count(plane_loads, plane), over)

    candidates.sort(key=lambda c: _rank_prefix(c) + _rank_tail(c))
    buckets = {}
    for idx, cand in enumerate(candidates):
        if _off_machine(cand):
            buckets.setdefault(_rank_prefix(cand), []).append(idx)
    for idxs in buckets.values():
        if len(idxs) < 2:
            continue
        ranked = sorted((candidates[i] for i in idxs), key=lambda c: _spread_tuple(c) + _rank_tail(c))
        for idx, cand in zip(idxs, ranked):
            candidates[idx] = cand

    if not candidates and matched_lanes:
        for lane in matched_lanes:
            lane_id_str = _norm_str(lane.get("id"))
            if lane_id_str is None or lane_id_str in visited_matched_lanes:
                continue
            if lane_id_str in excluded_lanes:
                unvisited_reason = "previous_attempt_failed"
            elif _lane_paused(lane, now_dt):
                unvisited_reason = "lane_paused"
            elif lane.get("status") == "forbidden":
                unvisited_reason = "lane_forbidden"
            elif (
                lane.get("status") != "live"
                or any(_norm_str(lane.get(field)) is None for field in ("id", "placement", "entry", "submit_point", "probe"))
                or not _valid_reject_codes(lane.get("reject_codes"))
            ):
                unvisited_reason = "lane_not_live"
            elif restricted and lane.get("placement") != "local":
                unvisited_reason = "local_only"
            elif not restricted and constraint.startswith("host:") and lane.get("placement") != constraint[5:]:
                unvisited_reason = "placement_constraint"
            elif node_type == "review" and not _review_placement_deliverable(lane, orca_remote_cfg):
                unvisited_reason = "review_placement_not_deliverable"
            else:
                unvisited_reason = "capability_unrated"
            excluded.append({"cand": lane_id_str, "reason": unvisited_reason})

    if not candidates:
        if node_type == "review" and local_capacity_blocked:
            if not needs_two or _partition_high_risk(local_capacity_blocked, task_id=task_id) is not None:
                return blocked("backpressure", excluded, taken, task_id=task_id)
        return blocked("no_legal_candidate", excluded, taken, task_id=task_id)

    if bundle_assign:
        bundle_legal = [_legal_tuple_to_bundle_candidate(entry, node_work_kinds) for entry in candidates]
        bundle_legal, bundle_extra_excluded = _bundle_apply_extra_exclusions(bundle_legal, routing)
        excluded.extend(bundle_extra_excluded)
        tier, tier_err = resolve_tier(node, routing)
        if tier is None:
            return blocked(tier_err or "unknown_task_tier", excluded, taken, task_id=task_id)
        bundle_pick = _select_bundle(node, bundle_legal, routing, tier)
        if not bundle_pick.get("ok"):
            return blocked(
                bundle_pick["reason"],
                _dedupe_excluded(excluded + bundle_pick.get("excluded", [])),
                taken,
                task_id=task_id,
            )
        writer_item = _build_item(bundle_pick["writer_tuple"])
        writer_item.update(
            {
                "task_id": task_id,
                "excluded": _dedupe_excluded(excluded + bundle_pick.get("excluded", [])),
                "readings_at": taken,
                "writer": bundle_pick["writer"],
                "reviewers": bundle_pick["reviewers"],
                "final_round_rescue": bundle_pick.get("final_round_rescue"),
                "fallback": bundle_pick["fallback"],
            }
        )
        return writer_item

    if needs_two:
        chosen = _partition_high_risk(
            candidates,
            task_id=task_id,
        )
        if chosen is None:
            return blocked("two_reviewer_families_unavailable", excluded, taken, task_id=task_id)
        chosen.update(
            {
                "task_id": task_id,
                "excluded": excluded,
                "readings_at": taken,
            }
        )
        return chosen

    chosen = _build_item(candidates[0])
    chosen.update(
        {
            "task_id": task_id,
            "excluded": excluded,
            "readings_at": taken,
            "single_legal_candidate": len(candidates) == 1,
        }
    )
    return chosen



# --- Bundle tier / topology / fallback selection (post-gate legal candidates only) ---


def _derive_family_from_model(model, rules):
    model_str = _norm_str(model)
    if model_str is None:
        return None
    mapping = rules.get("model_family") if isinstance(rules, dict) else None
    if not isinstance(mapping, list):
        return None
    matches = []
    for entry in mapping:
        if not isinstance(entry, dict):
            continue
        prefix = _norm_str(entry.get("prefix"))
        family = _norm_str(entry.get("family"))
        if prefix is None or family is None or not _valid_family(family):
            continue
        if model_str.startswith(prefix):
            matches.append(family)
    if not matches:
        return None
    unique = set(matches)
    if len(unique) != 1:
        return None
    return next(iter(unique))


def resolve_tier(task, rules):
    """Map task type and optional size to a capability tier via rules tier_table."""
    if not isinstance(task, dict) or not isinstance(rules, dict):
        return None, "unknown_task_tier"
    task_type = _norm_str(task.get("type"))
    if task_type is None:
        return None, "unknown_task_tier"
    size = task.get("size")
    lines = None
    if size is not None:
        if not isinstance(size, dict) or "estimate_lines" not in size:
            return None, "unknown_task_tier"
        raw = size.get("estimate_lines")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            return None, "unknown_task_tier"
        lines = raw
    table = rules.get("tier_table")
    if not isinstance(table, list):
        return None, "unknown_task_tier"
    matched = []
    for entry in table:
        if not isinstance(entry, dict):
            continue
        if _norm_str(entry.get("task_type")) != task_type:
            continue
        max_lines = entry.get("max_lines")
        min_lines = entry.get("min_lines")
        has_bounds = max_lines is not None or min_lines is not None
        if has_bounds and lines is None:
            continue
        if max_lines is not None:
            if isinstance(max_lines, bool) or not isinstance(max_lines, int) or max_lines < 0:
                continue
            if lines > max_lines:
                continue
        if min_lines is not None:
            if isinstance(min_lines, bool) or not isinstance(min_lines, int) or min_lines < 0:
                continue
            if lines < min_lines:
                continue
        tier = _norm_str(entry.get("tier"))
        if tier is None:
            continue
        matched.append(tier)
    if not matched:
        return None, "unknown_task_tier"
    if len(set(matched)) > 1:
        return None, "tier_ambiguous"
    return matched[0], None


def _dedupe_excluded(excluded):
    seen = set()
    out = []
    for item in excluded:
        if not isinstance(item, dict):
            continue
        key = (item.get("cand"), item.get("reason"))
        if key in seen:
            continue
        seen.add(key)
        out.append({"cand": item.get("cand"), "reason": item.get("reason")})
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
    return (
        candidate.get("work_kind_rank", 0),
        candidate.get("lane_priority", 999) if writer else 0,
        _priority({"priority": candidate.get("priority", 999)}),
        _bundle_cand_id(candidate) or "",
    )


def _bundle_role_ok(candidate, role):
    roles = candidate.get("roles") if isinstance(candidate, dict) else None
    return isinstance(roles, list) and role in roles


def _bundle_tier_ok(candidate, tier):
    tiers = candidate.get("tiers") if isinstance(candidate, dict) else None
    return isinstance(tiers, list) and tier in tiers


def _bundle_pick_refuse(reason, excluded=None):
    return {"ok": False, "reason": reason, "excluded": _dedupe_excluded(excluded) if excluded else []}


def _bundle_slot_assignment(candidate):
    return {
        "cand": _bundle_cand_id(candidate),
        "family": candidate.get("family"),
        "account": candidate.get("account"),
        "model": candidate.get("model"),
        "lane_vendor": candidate.get("lane_vendor"),
        "paid": candidate.get("paid") is True,
    }


def _bundle_filter_role_tier(legal_candidates, tier, role):
    excluded = []
    kept = []
    for raw in legal_candidates:
        cid = _bundle_cand_id(raw)
        if not _bundle_role_ok(raw, role):
            continue
        if not _bundle_tier_ok(raw, tier):
            excluded.append({"cand": cid, "reason": "tier_mismatch"})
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
    writer_fam = writer_cand.get("family")
    writer_acct = writer_cand.get("account")
    writer_slot = _bundle_slot(writer_cand)
    if writer_slot is None:
        return False
    if round_num == 3 and prior_family is not None and writer_fam == prior_family:
        return False
    if len(reviewer_cands) != _bundle_needed_reviewer_count(risk):
        return False
    seen_slots = {writer_slot}
    seen_families = {writer_fam}
    seen_accounts = {writer_acct}
    for reviewer in reviewer_cands:
        rev_slot = _bundle_slot(reviewer)
        rev_fam = reviewer.get("family")
        rev_acct = reviewer.get("account")
        if rev_slot is None or rev_slot in seen_slots:
            return False
        if rev_fam in seen_families or rev_acct in seen_accounts:
            return False
        seen_slots.add(rev_slot)
        seen_families.add(rev_fam)
        seen_accounts.add(rev_acct)
    return True


def _bundle_reviewer_combos(pool, needed, writer):
    writer_fam = writer.get("family")
    writer_acct = writer.get("account")
    combos = []
    if needed > len(pool):
        return combos
    for combo in combinations(pool, needed):
        fams = [item.get("family") for item in combo]
        accts = [item.get("account") for item in combo]
        if len(set(fams)) != needed or writer_fam in fams:
            continue
        if len(set(accts)) != needed or writer_acct in accts:
            continue
        combos.append(combo)
    combos.sort(key=lambda combo: tuple(_bundle_sort_key(item) for item in combo))
    return combos


def _bundle_search(writers, reviewers_pool, risk, round_num, prior_family):
    for writer in writers:
        needed = _bundle_needed_reviewer_count(risk)
        for combo in _bundle_reviewer_combos(reviewers_pool, needed, writer):
            if _bundle_validate_topology(writer, combo, risk, prior_family, round_num):
                return writer, list(combo)
    return None, None


def _bundle_assigned_slots(writer, reviewer_cands):
    slots = {_bundle_slot(writer)}
    for reviewer in reviewer_cands:
        slot = _bundle_slot(reviewer)
        if slot is not None:
            slots.add(slot)
    slots.discard(None)
    return slots


def _bundle_assigned_accounts(writer, reviewer_cands):
    accounts = {writer.get("account")}
    for reviewer in reviewer_cands:
        accounts.add(reviewer.get("account"))
    accounts.discard(None)
    return accounts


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
    risk = task.get("risk", "normal")
    round_num = task.get("round", 1)
    prior_family = _bundle_valid_prior_family(task.get("prior_writer_family")) if round_num == 3 else None

    all_excluded = []
    writers, ex_w = _bundle_filter_role_tier(legal_candidates, tier, "writer")
    all_excluded.extend(ex_w)
    reviewers_pool, ex_r = _bundle_filter_role_tier(legal_candidates, tier, "reviewer")
    all_excluded.extend(ex_r)

    if not writers:
        return _bundle_pick_refuse("no_writer_candidate", all_excluded)

    if round_num == 3:
        rescue_writers = [w for w in writers if w.get("family") != prior_family]
        if not rescue_writers:
            return _bundle_pick_refuse("insufficient_rescue_writer", all_excluded)
        search_writers = rescue_writers
    else:
        search_writers = writers

    writer, reviewer_cands = _bundle_search(search_writers, reviewers_pool, risk, round_num, prior_family)
    if writer is None:
        return _bundle_pick_refuse("insufficient_reviewers", all_excluded)

    assigned_slots = _bundle_assigned_slots(writer, reviewer_cands)
    assigned_accounts = _bundle_assigned_accounts(writer, reviewer_cands)

    def writer_substitution_ok(cand):
        slot = _bundle_slot(cand)
        if slot is None or slot in assigned_slots:
            return False
        if cand.get("account") in assigned_accounts:
            return False
        return _bundle_validate_topology(cand, reviewer_cands, risk, prior_family, round_num)

    fb_writer = [_bundle_slot_assignment(item) for item in _bundle_build_fallback(writer, writers, writer_substitution_ok)]

    fb_reviewers = []
    for slot_idx, primary in enumerate(reviewer_cands):
        def reviewer_substitution_ok(
            cand,
            slot_idx=slot_idx,
            writers_fixed=reviewer_cands,
            accounts=assigned_accounts,
        ):
            slot = _bundle_slot(cand)
            if slot is None:
                return False
            other_slots = _bundle_assigned_slots(writer, writers_fixed) - {_bundle_slot(writers_fixed[slot_idx])}
            if slot in other_slots:
                return False
            slot_acct = writers_fixed[slot_idx].get("account")
            other_accounts = accounts - ({slot_acct} if slot_acct is not None else set())
            if cand.get("account") in other_accounts:
                return False
            replaced = list(writers_fixed)
            replaced[slot_idx] = cand
            return _bundle_validate_topology(writer, replaced, risk, prior_family, round_num)

        fb_reviewers.append([
            _bundle_slot_assignment(item)
            for item in _bundle_build_fallback(primary, reviewers_pool, reviewer_substitution_ok)
        ])

    fb_rescue = []
    if round_num == 3:
        rescue_pool = [w for w in writers if w.get("family") != prior_family]
        fb_rescue = [_bundle_slot_assignment(item) for item in _bundle_build_fallback(writer, rescue_pool, writer_substitution_ok)]

    return {
        "ok": True,
        "writer": _bundle_slot_assignment(writer),
        "writer_tuple": writer["_tuple"],
        "reviewers": [_bundle_slot_assignment(r) for r in reviewer_cands],
        "final_round_rescue": _bundle_slot_assignment(writer) if round_num == 3 else None,
        "fallback": {"writer": fb_writer, "reviewers": fb_reviewers, "final_round_rescue": fb_rescue},
        "excluded": all_excluded,
    }
