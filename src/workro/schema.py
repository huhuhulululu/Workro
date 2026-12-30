"""Recursive validation for explicitly declared input schemas."""

import math

from .orca_probe import VALID_ORCA_AGENTS


def validate(value, schema):
    if "any_of" in schema:
        return any(validate(value, choice) for choice in schema["any_of"])
    kind = schema.get("type")
    if kind == "any":
        return True
    if kind == "dict":
        if type(value) is not dict:
            return False
        required = schema.get("keys", {})
        optional = schema.get("optional", {})
        if not set(required) <= set(value) or not set(value) <= set(required) | set(optional):
            return False
        return all(validate(item, (required if key in required else optional)[key])
                   for key, item in value.items())
    if kind == "map":
        return (type(value) is dict and len(value) >= schema.get("min", 0)
                and all(validate(key, schema["key"]) and validate(item, schema["value"])
                        for key, item in value.items()))
    if kind == "list":
        if type(value) is not list or len(value) < schema.get("min", 0) or ("max" in schema and len(value) > schema["max"]):
            return False
        if not all(validate(item, schema["item"]) for item in value):
            return False
        return not schema.get("unique") or all(value[index] not in value[:index] for index in range(len(value)))
    if kind == "str":
        return (type(value) is str and bool(value) and value == value.strip()
                and (schema.get("enum") is None or value in schema["enum"]))
    if kind == "int":
        return type(value) is int and value >= schema.get("min", float("-inf")) and value <= schema.get("max", float("inf"))
    if kind == "number":
        if type(value) is float:
            if not math.isfinite(value):
                return False
        elif type(value) is not int:
            return False
        if "gt" in schema and not (value > schema["gt"]):
            return False
        return value >= schema.get("min", float("-inf"))
    if kind == "null":
        return value is None
    if kind == "bool":
        return type(value) is bool
    return False


def valid_object(value, required, optional=()):
    if type(value) is not dict:
        return False
    keys = set(value)
    return set(required) <= keys and keys <= set(required) | set(optional)


ANY = {"type": "any"}
TEXT = {"type": "str"}
NULL = {"type": "null"}
NULLABLE_TEXT = {"any_of": [TEXT, NULL]}
BOOLEAN = {"type": "bool"}
INTEGER = {"type": "int", "min": 0}
NONNEG_NUMBER = {"type": "number", "min": 0}
TEXT_LIST = {"type": "list", "item": TEXT, "unique": True, "min": 1}
FAMILY_LIST = TEXT_LIST
GROUPS = {"type": "map", "key": TEXT, "value": FAMILY_LIST}
MEMBERS = {"type": "map", "key": TEXT, "value": {"any_of": [TEXT_LIST,
    {"type": "dict", "keys": {"accounts": TEXT_LIST}}]}}
PAID_REGISTER = {"type": "map", "key": TEXT, "value": TEXT_LIST}
WINDOW_PART = {"type": "list", "item": TEXT, "unique": True}
WINDOW_REQUIRED = {"type": "list", "item": TEXT, "unique": True, "min": 1}
WINDOWS = {"type": "dict", "keys": {
    "subscription": {"type": "dict", "keys": {"required": WINDOW_REQUIRED, "optional": WINDOW_PART}, "optional": {"source": TEXT}},
    "paid": {"type": "dict", "keys": {"required": WINDOW_PART, "optional": WINDOW_PART}, "optional": {"source": TEXT}}}}
ACCOUNT = {"type": "dict", "keys": {"lane": TEXT, "account": TEXT, "family": TEXT, "group": TEXT,
    "paid": BOOLEAN, "state": {"type": "str", "enum": {"enough", "exhausted", "unknown"}},
    "windows": {"type": "map", "key": TEXT, "value": NONNEG_NUMBER}},
    "optional": {"cooldown_until": NULLABLE_TEXT, "reset_at": NULLABLE_TEXT,
                 "capacity_unavailable": {"type": "str", "enum": {"paused", "low_headroom", "unknown"}}}}

POLICY_ENTRY = {"type": "dict", "keys": {"local_only": BOOLEAN}, "optional": {
    "repo_class": TEXT, "source": TEXT, "no_self_merge": BOOLEAN, "require_visual": BOOLEAN}}
LEGACY_POLICY = {"type": "dict", "keys": {}, "optional": {
    "repos": {"type": "map", "key": TEXT, "value": POLICY_ENTRY},
    "local_only": TEXT_LIST}}
REPO_POLICY = {"type": "dict", "keys": {"version": {"type": "int", "min": 1}, "sha256": TEXT,
    "repos": {"type": "map", "key": TEXT, "value": POLICY_ENTRY}},
    "optional": {"legacy_policy": LEGACY_POLICY, "legacy_policy_path": TEXT}}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result

REJECT_CODE = {"any_of": [TEXT, {"type": "int"}]}
REJECT_CODES = {"type": "list", "item": REJECT_CODE, "unique": True, "min": 1}
_LANE_BASE_KEYS = {"id": TEXT, "agent": TEXT, "placement": TEXT}
_LANE_BASE_OPTIONAL = {
    "account_lane": TEXT, "account_ref": TEXT, "priority": INTEGER, "key": TEXT, "source": TEXT,
    "paused": BOOLEAN, "timeout_s": {"type": "number", "gt": 0},
    "orca_agent": {"type": "str", "enum": VALID_ORCA_AGENTS},
    "launch_model": TEXT,
}
LANE = {"any_of": [
    {"type": "dict",
     "keys": {**_LANE_BASE_KEYS,
              "status": {"type": "str", "enum": {"live"}},
              "entry": TEXT, "submit_point": TEXT, "reject_codes": REJECT_CODES, "probe": TEXT},
     "optional": {**_LANE_BASE_OPTIONAL}},
    {"type": "dict",
     "keys": {**_LANE_BASE_KEYS,
              "status": {"type": "str", "enum": {"entry_present_unprobed"}},
              "entry": TEXT, "submit_point": TEXT, "reject_codes": REJECT_CODES},
     "optional": {**_LANE_BASE_OPTIONAL, "probe": TEXT}},
    {"type": "dict",
     "keys": {**_LANE_BASE_KEYS,
              "status": {"type": "str", "enum": {"stopped", "forbidden"}},
              "entry": NULLABLE_TEXT, "submit_point": NULLABLE_TEXT,
              "reject_codes": {"any_of": [REJECT_CODES, NULL]}},
     "optional": {**_LANE_BASE_OPTIONAL, "probe": NULLABLE_TEXT}},
]}
STAGE = {"type": "dict", "keys": {"name": TEXT, "placement_constraint": TEXT}}
LANES = {"type": "dict", "keys": {"stages": {"type": "list", "item": STAGE, "unique": True, "min": 1}, "lanes": {"type": "list", "item": LANE, "unique": True, "min": 1}}}
ALLOWED_WORK_KINDS = frozenset({"frontend", "plugin", "multi_file", "host_verify"})
WORK_KINDS = {"type": "list", "item": {"type": "str", "enum": ALLOWED_WORK_KINDS}, "unique": True, "min": 1}
OBSERVED_WORK_KINDS = frozenset({"frontend", "plugin", "multi_file", "host_verify", "backend", "docs_config", "tests", "infra_ops"})
OBSERVED_WORK_KINDS_SCHEMA = {"type": "list", "item": {"type": "str", "enum": OBSERVED_WORK_KINDS}, "unique": True, "min": 1, "max": len(OBSERVED_WORK_KINDS)}
MAX_OBSERVED_EST_LINES = 10_000_000
OBSERVED_EST_LINES_SCHEMA = {"type": "int", "min": 0, "max": MAX_OBSERVED_EST_LINES}
EFFORT = {"type": "str", "enum": {"low", "medium", "high", "xhigh"}}
RISK_EFFORT = {"type": "dict", "keys": {tier: EFFORT for tier in ("small", "normal", "high")}}
RATING = {"type": "dict", "keys": {"id": TEXT, "source": TEXT, "task_type": TEXT, "agent": TEXT, "family": TEXT, "group": TEXT, "model": TEXT, "effort": {"any_of": [EFFORT, RISK_EFFORT]}, "priority": INTEGER}, "optional": {"roles": TEXT_LIST, "tiers": TEXT_LIST, "lane_vendor": TEXT, "metered": BOOLEAN, "work_kinds": WORK_KINDS, "launch_model": TEXT}}
TIER_TABLE_ENTRY = {"type": "dict", "keys": {"task_type": TEXT, "tier": TEXT}, "optional": {"min_lines": INTEGER, "max_lines": INTEGER}}
PAID_ALLOW_ENTRY = {"type": "dict", "keys": {"family": TEXT, "quota_group": TEXT, "model_prefix": TEXT}}
MODEL_FAMILY_ENTRY = {"type": "dict", "keys": {"prefix": TEXT, "family": TEXT}}
LOCAL_BAN_AGENTS = frozenset({"claude", "cursor", "agy", "antigravity", "codex", "grok"})
LOCAL_BAN_ROLES = frozenset({"implement", "review", "diagnose", "host_accept", "replay"})
NATIVE_CLOUD_LOCAL_BAN = {
    "type": "map",
    "min": 1,
    "key": {"type": "str", "enum": LOCAL_BAN_AGENTS},
    "value": {"type": "list", "item": {"type": "str", "enum": LOCAL_BAN_ROLES}, "unique": True, "min": 1},
}
SHADOW_ROUTING = {"type": "dict", "keys": {"enabled": BOOLEAN, "until": TEXT}, "optional": {"timeout_ms": INTEGER}}
ROUTING = {"type": "dict", "keys": {"ratings": {"type": "list", "item": RATING, "unique": True}, "groups": GROUPS, "group_members": MEMBERS}, "optional": {"paid_accounts": PAID_REGISTER, "account_windows": WINDOWS, "group_sources": {"type": "map", "key": TEXT, "value": TEXT}, "disabled_models": {"type": "list", "item": {"type": "dict", "keys": {"model": TEXT, "source": TEXT}}, "unique": True}, "agent_placement_bans": {"type": "list", "item": {"type": "dict", "keys": {"agent": TEXT, "placement": TEXT, "source": TEXT}}, "unique": True}, "native_cloud_local_ban": NATIVE_CLOUD_LOCAL_BAN, "tier_table": {"type": "list", "item": TIER_TABLE_ENTRY}, "paid_allow": {"type": "list", "item": PAID_ALLOW_ENTRY}, "model_family": {"type": "list", "item": MODEL_FAMILY_ENTRY}, "shadow_routing": ANY}}

NODE_STAGE = {"type": "dict", "keys": {"name": TEXT}}
WRITER = {"type": "dict", "keys": {}, "optional": {"actual_family": TEXT, "actual_families": FAMILY_LIST, "verified": BOOLEAN, "actual_verified": BOOLEAN, "verified_by": TEXT, "status": TEXT, "model": TEXT, "served_model": TEXT}}
NODE_DATA = {"type": "dict", "keys": {"repo_class": TEXT, "task_local_only": BOOLEAN, "no_model_read": {"type": "list", "item": TEXT, "unique": True}}}
TASK_SIZE = {"type": "dict", "keys": {"estimate_lines": INTEGER}}
REVIEW_ROLE = {"type": "str", "enum": {"blind_accept", "blind_cross_family", "blind_primary", "blind_secondary", "security"}}
NODE = {"type": "dict", "keys": {"repo": TEXT, "data": NODE_DATA}, "optional": {"id": TEXT, "type": TEXT, "risk": TEXT, "round": INTEGER, "writer": WRITER, "review_role": REVIEW_ROLE, "remote_repo": TEXT, "target_repo": TEXT, "data_level": {"type": "str", "enum": {"normal", "phi", "local_only"}}, "work_kinds": WORK_KINDS, "observed_work_kinds": ANY, "observed_est_lines": ANY, "acceptance": {"type": "list", "item": TEXT, "min": 1}, "stages": {"type": "list", "item": NODE_STAGE, "unique": True, "min": 1}, "stage": {"any_of": [TEXT, NODE_STAGE]}, "bundle_assign": BOOLEAN, "size": TASK_SIZE, "prior_writer_family": TEXT, "submit_state": TEXT, "status": TEXT, "unknown_submitted": BOOLEAN}}
STAGE_CONFIG = {"type": "dict", "keys": {"stages": LANES["keys"]["stages"]}, "optional": {"lanes": LANES["keys"]["lanes"]}}
