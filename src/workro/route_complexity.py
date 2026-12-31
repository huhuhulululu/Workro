"""Complexity classification, catalog model tiers, writer stickiness, and stage/family constraints extracted from route.py."""

from __future__ import annotations

from collections.abc import Mapping
import fnmatch
import json
import math
import os
from pathlib import Path
import stat
import sys
from typing import Any, Dict

from .model_lineage import infer_family_from_model
from .policy import default_catalog_path
from .scheduler import _resolve_claimed_and_model
from .schema import (
    EFFORT,
    INTEGER,
    LANE,
    LANES,
    NODE,
    RATING,
    RISK_EFFORT,
    ROUTING,
    STAGE_CONFIG,
    TEXT,
    WORK_KINDS,
    unique_object,
    validate,
)
from .types import (
    group_launch_model_matches,
    is_group_launch_model,
    parse_qualified_launch_model,
    valid_launch_model,
)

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

BANNED_MODEL_EFFORT = frozenset({"auto", "fast", "default", "inherit"})
CATALOG_RATING_SOURCE_PREFIX = "catalog/model-info.json#"
TRUSTED_VERIFICATION_SOURCES = frozenset({"gateway_usage", "ledger", "audit"})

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
_LANE = {
    "any_of": [
        {**branch, "optional": {**branch.get("optional", {}), "paused_until": _NULLABLE_TEXT, "image": TEXT}}
        for branch in LANE["any_of"]
    ]
}
_LANES = {**LANES, "keys": {**LANES["keys"], "lanes": {**LANES["keys"]["lanes"], "item": _LANE}}}
_STAGE_CONFIG = {**STAGE_CONFIG, "optional": {**STAGE_CONFIG["optional"], "lanes": _LANES["keys"]["lanes"]}}

_CATALOG_TIER_CACHE = {}

_SMALL_FIX_KIND = "bounded_fix"
_SMALL_FIX_MAX_LINES = 40
_SMALL_FIX_MAX_FILES = 2  # files that are no tests
_TEST_FILE_PATTERNS = ("test_*.py", "*_test.py", "*.test.*", "*.spec.*")
_SMALL_FIX_MIN_WINDOW = 20
# Only the literal small/normal risks qualify; aliases such as "low" or "medium" do not.
_SMALL_FIX_RISKS = frozenset({"small", "normal"})
_SMALL_FIX_HEALTH_WINDOWS = ("7d", "cursor_models", "30d", "total_credits", "credits")

# Bare names and auto/... have no provider segment, so Codex sends them to a paid gateway group.
_UNQUALIFIED_PROVIDER_TOKENS = frozenset({"auto", "fast", "default", "inherit", "group"})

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


def _weekly_band(account, readings_map=None):
    """Return (weekly_low_or_unknown, weekly_unknown) from the 7d window.

    A subscription without one uses the lowest of its lane's required windows.
    """
    is_nonneg = _route_attr("_is_nonneg_finite_number")
    window_value = _route_attr("_window_value")
    windows = account.get("windows") if isinstance(account, dict) else None
    weekly = windows.get("7d") if isinstance(windows, dict) else None
    if weekly is None and isinstance(windows, dict) and account.get("paid") is False:
        from .readings import subscription_required_windows

        values = [window_value(account, windows, key)
                  for key in subscription_required_windows(account.get("lane"), readings_map, windows=windows) or ()]
        if values and all(is_nonneg(value) for value in values):
            weekly = min(values)
    if not is_nonneg(weekly):
        return True, True
    return weekly < 20, False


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
    math_mod = _route_attr("math", math)
    if not isinstance(account, dict) or account.get("paid") is not False or weekly_low_or_unk:
        return (2, math_mod.inf)
    windows = account.get("windows")
    if not isinstance(windows, dict):
        return (2, math_mod.inf)
    is_nonneg = _route_attr("_is_nonneg_finite_number")
    window_value = _route_attr("_window_value")
    if is_nonneg(window_value(account, windows, "7d")):
        cadence_rank = 0
    elif any(
        is_nonneg(window_value(account, windows, key))
        for key in ("cursor_models", "30d", "total_credits", "credits")
    ):
        cadence_rank = 1
    else:
        cadence_rank = 2
    reset_dt = _route_attr("_time")(account.get("reset_at"))
    if reset_dt is not None and now_dt is not None:
        horizon_s = (reset_dt - now_dt).total_seconds()
        if horizon_s > 0:
            return (cadence_rank, horizon_s)
    return (cadence_rank, math_mod.inf)


def _parse_tier(value):
    order = _route_attr("COMPLEXITY_ORDER", COMPLEXITY_ORDER)
    if type(value) is str and value in order:
        return order[value]
    return None


def _norm_rel_path(path):
    cleaned = _route_attr("_norm_str")(path)
    if cleaned is None:
        return None
    norm = cleaned.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _path_matches_pattern(owned, pattern):
    norm_rel = _route_attr("_norm_rel_path", _norm_rel_path)
    owned_norm = norm_rel(owned)
    pat_norm = norm_rel(pattern)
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
    fnmatch_mod = _route_attr("fnmatch", fnmatch)
    return fnmatch_mod.fnmatchcase(owned_clean, pat_clean) or fnmatch_mod.fnmatchcase(pat_clean, owned_clean)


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
    norm_str = _route_attr("_norm_str")
    out = []
    for item in raw:
        norm = norm_str(item)
        if norm is None:
            return None, False
        out.append(norm)
    return tuple(out), True


def _extract_est_lines(node):
    count_ok = _route_attr("_count_ok")
    has_direct = "est_lines" in node
    direct = node.get("est_lines")
    if has_direct and not count_ok(direct):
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
            if not count_ok(size_val):
                return None, False
        elif "est_lines" in size:
            has_size_est = True
            size_val = size.get("est_lines")
            if not count_ok(size_val):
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
    sm_paths, sm_ok = _route_attr("_extract_state_machine_paths", _extract_state_machine_paths)(config, state_machine_paths)
    if not sm_ok:
        return "L"
    risk_map = _route_attr("_ROUTE_RISK_TO_EFFORT", _ROUTE_RISK_TO_EFFORT)
    raw_risk = node.get("risk") if "risk" in node else None
    if type(raw_risk) is not str or raw_risk not in risk_map:
        return "L"
    if raw_risk == "high":
        return "L"
    norm_str = _route_attr("_norm_str")
    if "kind" in node:
        raw_kind = node.get("kind")
        if type(raw_kind) is str:
            if norm_str(raw_kind) is None or raw_kind == "multi_file":
                return "L"
        elif isinstance(raw_kind, (list, tuple, set, frozenset)):
            if not raw_kind or any(norm_str(item) is None for item in raw_kind) or "multi_file" in raw_kind:
                return "L"
        else:
            return "L"
    if "work_kinds" in node:
        wk_err, wk_set = _route_attr("_validate_work_kinds", _validate_work_kinds)(node)
        if wk_err is not None or "multi_file" in wk_set:
            return "L"
    est_lines, est_ok = _route_attr("_extract_est_lines", _extract_est_lines)(node)
    if not est_ok or est_lines is None or est_lines > 350:
        return "L"
    if "owned_files" not in node:
        return "L"
    raw_files = node.get("owned_files")
    if not isinstance(raw_files, (list, tuple)) or not raw_files:
        return "L"
    owned_files = []
    for item in raw_files:
        norm = norm_str(item)
        if norm is None:
            return "L"
        owned_files.append(norm)

    norm_rel = _route_attr("_norm_rel_path", _norm_rel_path)

    def _owned_is_test_file(path):
        first, separator, _ = norm_rel(path).partition("/")
        return separator == "/" and first.casefold() == "tests"

    source_count = sum(1 for path in owned_files if not _owned_is_test_file(path))
    only_test_owned = source_count == 0
    if not only_test_owned and source_count >= 3:
        return "L"
    path_matches = _route_attr("_path_matches_pattern", _path_matches_pattern)
    if sm_paths and any(path_matches(path, pat) for path in owned_files for pat in sm_paths):
        return "L"
    if only_test_owned:
        return "M"
    if raw_risk == "medium" or source_count == 2 or est_lines > 100:
        return "M"
    return "S"


def _tier_from_catalog_entry(entry, avoid_for):
    if "tier" in entry and entry["tier"] is not None:
        return _route_attr("_parse_tier", _parse_tier)(entry["tier"])
    norm_str = _route_attr("_norm_str")
    best_for = entry.get("best_for")
    evidence = entry.get("evidence", [])
    if (not isinstance(best_for, list) or any(norm_str(kind) is None for kind in best_for)
            or "avoid_for" not in entry or not isinstance(evidence, list)):
        return None
    order = _route_attr("COMPLEXITY_ORDER", COMPLEXITY_ORDER)
    if "block_impl" in best_for and "block_impl" not in avoid_for:
        return order["L"]
    if "implement" in best_for and "implement" not in avoid_for:
        return order["M"]
    is_finite = _route_attr("_is_finite_number")
    if "implement" not in avoid_for and "block_impl" in avoid_for:
        aa_vals = [
            ev.get("value") for ev in evidence
            if isinstance(ev, Mapping)
            and ev.get("benchmark") == "Artificial Analysis Intelligence Index"
            and is_finite(ev.get("value"))
        ]
        if aa_vals and max(aa_vals) >= 50:
            return order["M"]
    return order["S"]


def _tiers_from_catalog_entries(entries):
    if not isinstance(entries, list) or not entries:
        return None
    norm_str = _route_attr("_norm_str")
    validate_fn = _route_attr("validate", validate)
    effort_schema = _route_attr("EFFORT", EFFORT)
    tier_from_entry = _route_attr("_tier_from_catalog_entry", _tier_from_catalog_entry)
    tiers = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            return None
        model = norm_str(entry.get("model"))
        effort = entry.get("effort")
        avoid_for = entry.get("avoid_for", [])
        if (model is None or not validate_fn(effort, effort_schema) or not isinstance(avoid_for, list)
                or any(norm_str(kind) is None for kind in avoid_for)):
            return None
        avoided_kinds = frozenset(avoid_for)
        tier = tier_from_entry(entry, avoided_kinds)
        by_effort = tiers.setdefault(model, {})
        if tier is None or effort in by_effort:
            return None
        by_effort[effort] = (tier, avoided_kinds, frozenset(entry.get("best_for") or ()))
    return tiers


def _load_catalog_data(catalog_path=None):
    path_cls = _route_attr("Path", Path)
    default_cat = _route_attr("default_catalog_path", default_catalog_path)
    os_mod = _route_attr("os", os)
    stat_mod = _route_attr("stat", stat)
    json_mod = _route_attr("json", json)
    uniq_obj = _route_attr("unique_object", unique_object)
    cache = _route_attr("_CATALOG_TIER_CACHE", _CATALOG_TIER_CACHE)
    path = path_cls(catalog_path) if catalog_path is not None else default_cat()
    try:
        fd = os_mod.open(path, os_mod.O_RDONLY | os_mod.O_NOFOLLOW | os_mod.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os_mod.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode):
            return None
        cache_key = (str(path), st.st_ino, st.st_mtime_ns, st.st_size)
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
        with os_mod.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = None
            data = json_mod.load(stream, object_pairs_hook=uniq_obj)
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        if fd is not None:
            os_mod.close(fd)
    tiers = _route_attr("_tiers_from_catalog_entries", _tiers_from_catalog_entries)(data)
    if tiers is None:
        return None
    pair = (tiers, data)
    cache.clear()
    cache[cache_key] = pair
    return pair


def _load_catalog_model_tiers(catalog_path=None):
    loaded = _route_attr("_load_catalog_data", _load_catalog_data)(catalog_path)
    return None if loaded is None else loaded[0]


def _resolve_catalog_entries(config, catalog_path=None):
    if isinstance(config, Mapping) and "catalog" in config:
        raw = config.get("catalog")
        return raw if isinstance(raw, list) else None
    loaded = _route_attr("_load_catalog_data", _load_catalog_data)(catalog_path)
    return None if loaded is None else loaded[1]


def _evidence_has_1214(entry):
    evidence = entry.get("evidence")
    if not isinstance(evidence, list):
        return False
    norm_str = _route_attr("_norm_str")
    is_finite = _route_attr("_is_finite_number")
    for ev in evidence:
        if (
            isinstance(ev, Mapping)
            and ev.get("checkpoint") == "1214"
            and norm_str(ev.get("benchmark")) is not None
            and norm_str(ev.get("metric")) is not None
            and is_finite(ev.get("value"))
            and norm_str(ev.get("url")) is not None
            and norm_str(ev.get("checked")) is not None
        ):
            return True
    return False


def deepseek_1214_version_evidence_ok(catalog_entries, model, effort=None):
    """Verify DeepSeek model has current 1214 catalog entry and 1214 evidence (rejects 1017)."""
    norm_str = _route_attr("_norm_str")
    norm_model = norm_str(model)
    if norm_model is None or "1017" in norm_model.lower():
        return False
    if _route_attr("infer_family_from_model", infer_family_from_model)(norm_model) != "deepseek":
        return False
    validate_fn = _route_attr("validate", validate)
    effort_schema = _route_attr("EFFORT", EFFORT)
    if effort is not None and not validate_fn(effort, effort_schema):
        return False
    if not isinstance(catalog_entries, (list, tuple)) or not catalog_entries:
        return False
    allowed_source = _route_attr("is_allowed_rating_source")
    source_prefix = _route_attr("CATALOG_RATING_SOURCE_PREFIX", CATALOG_RATING_SOURCE_PREFIX)
    has_1214 = _route_attr("_evidence_has_1214", _evidence_has_1214)
    target_matched = False
    evidence_matched = False
    for entry in catalog_entries:
        if not isinstance(entry, Mapping):
            continue
        if norm_str(entry.get("model")) != norm_model:
            continue
        entry_effort = entry.get("effort")
        if not validate_fn(entry_effort, effort_schema) or not allowed_source(
                f"{source_prefix}{norm_model}/{entry_effort}", norm_model, entry_effort):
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
        if is_current_1214 and has_1214(entry):
            evidence_matched = True
    return target_matched and evidence_matched


def _deepseek_group_launch_ok(lane, rating, norm_model, disabled_models):
    if not isinstance(lane, Mapping) or not isinstance(rating, Mapping):
        return False
    if "launch_model" not in lane or "launch_model" not in rating:
        return False
    lane_lm = lane.get("launch_model")
    rating_lm = rating.get("launch_model")
    if (not _route_attr("is_group_launch_model", is_group_launch_model)(lane_lm)
            or _route_attr("_launch_model_banned", _launch_model_banned)(lane_lm, disabled_models)):
        return False
    return (
        _route_attr("valid_launch_model", valid_launch_model)(rating_lm, norm_model, allowed_groups=frozenset({lane_lm}))
        and _route_attr("group_launch_model_matches", group_launch_model_matches)(rating_lm, lane_lm)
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
        cat_tiers = _route_attr("_tiers_from_catalog_entries", _tiers_from_catalog_entries)(config.get("catalog"))
    else:
        cat_tiers = _route_attr("_load_catalog_model_tiers", _load_catalog_model_tiers)(catalog_path)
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
        norm_str = _route_attr("_norm_str")
        parse_tier = _route_attr("_parse_tier", _parse_tier)
        for model_name, raw_tier in raw_map.items():
            norm_m, parsed_t = norm_str(model_name), parse_tier(raw_tier)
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
    return _route_attr("_effective_rating_tier", _effective_rating_tier)(tier, configured_tier), task_type in avoided_kinds


def _small_fix_account_healthy(account):
    """True when the weekly (7d) window or the model window (cursor_models) is at or above 20%."""
    windows = account.get("windows")
    if not isinstance(windows, dict):
        return False
    is_nonneg = _route_attr("_is_nonneg_finite_number")
    window_value = _route_attr("_window_value")
    min_window = _route_attr("_SMALL_FIX_MIN_WINDOW", _SMALL_FIX_MIN_WINDOW)
    health_windows = _route_attr("_SMALL_FIX_HEALTH_WINDOWS", _SMALL_FIX_HEALTH_WINDOWS)
    return any(
        is_nonneg(val := window_value(account, windows, key)) and val >= min_window
        for key in health_windows
    )


def _catalog_bounded_fix_fit(by_effort, effort):
    """True when the catalog lists bounded_fix in best_for and not in avoid_for for this model/effort.

    An effort missing from the catalog falls back to the model's listed efforts, which must all agree."""
    if not by_effort:
        return False
    small_fix_kind = _route_attr("_SMALL_FIX_KIND", _SMALL_FIX_KIND)
    rows = [by_effort[effort]] if effort in by_effort else list(by_effort.values())
    return all(len(row) > 2 and small_fix_kind in row[2] and small_fix_kind not in row[1] for row in rows)


def _is_test_path(path):
    """True for a path below a folder ``tests`` or a file with a common test file name."""
    norm_rel = _route_attr("_norm_rel_path", _norm_rel_path)
    fnmatch_mod = _route_attr("fnmatch", fnmatch)
    patterns = _route_attr("_TEST_FILE_PATTERNS", _TEST_FILE_PATTERNS)
    *folders, name = norm_rel(path).split("/")
    return any(folder.casefold() == "tests" for folder in folders) or any(
        fnmatch_mod.fnmatchcase(name, pattern) for pattern in patterns)


def _small_fix_task(node, risk, base_class):
    """Task-side gate for the implement small-fix preference (bounded size, not high risk, S/M class)."""
    small_fix_risks = _route_attr("_SMALL_FIX_RISKS", _SMALL_FIX_RISKS)
    if risk not in small_fix_risks or base_class not in ("S", "M"):
        return False
    est_lines, est_ok = _route_attr("_extract_est_lines", _extract_est_lines)(node)
    norm_str = _route_attr("_norm_str")
    files = node.get("owned_files")
    if not isinstance(files, (list, tuple)) or any(norm_str(path) is None for path in files):
        return False
    is_test_path = _route_attr("_is_test_path", _is_test_path)
    source_count = sum(1 for path in files if not is_test_path(path))
    max_lines = _route_attr("_SMALL_FIX_MAX_LINES", _SMALL_FIX_MAX_LINES)
    max_files = _route_attr("_SMALL_FIX_MAX_FILES", _SMALL_FIX_MAX_FILES)
    return (est_ok and est_lines is not None and est_lines <= max_lines
            and 0 < source_count <= max_files)


def model_tier_from_catalog(model, config=None, *, effort=None, task_type=None, rating=None, catalog_path=None):
    """Return the tier for an effort, or the common tier if the model's efforts agree."""
    norm_str = _route_attr("_norm_str")
    norm_model = norm_str(model)
    if norm_model is None or (task_type is not None and norm_str(task_type) is None):
        return None
    parse_tier = _route_attr("_parse_tier", _parse_tier)
    rating_override = None
    if isinstance(rating, Mapping):
        if effort is None:
            effort = norm_str(rating.get("effort"))
        if task_type is None:
            task_type = norm_str(rating.get("task_type"))
        for field in ("tier", "model_tier"):
            if field in rating and rating[field] is not None:
                parsed = parse_tier(rating[field])
                if parsed is None:
                    return None
                rating_override = parsed if rating_override is None else min(rating_override, parsed)
    tier_map, configured_tiers, _ = _route_attr("_resolve_model_tiers_map", _resolve_model_tiers_map)(config, catalog_path=catalog_path)
    validate_fn = _route_attr("validate", validate)
    effort_schema = _route_attr("EFFORT", EFFORT)
    if tier_map is None or (effort is not None and not validate_fn(effort, effort_schema)):
        return None
    by_effort = tier_map.get(norm_model)
    configured_tier = configured_tiers.get(norm_model)
    efforts = by_effort if effort is None and by_effort is not None else (effort,)
    catalog_effort_tier = _route_attr("_catalog_effort_tier", _catalog_effort_tier)
    tiers = set()
    for selected_effort in efforts:
        tier, avoided = catalog_effort_tier(by_effort, selected_effort, task_type, configured_tier)
        tiers.add(None if avoided else tier)
    if len(tiers) != 1:
        return None
    tier = _route_attr("_effective_rating_tier", _effective_rating_tier)(tiers.pop(), rating_override)
    by_order = _route_attr("_CLASS_BY_ORDER", _CLASS_BY_ORDER)
    return by_order[tier] if tier is not None else None


def _parse_writer_family_list(raw):
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return None
    valid_family = _route_attr("_valid_family")
    if any(not valid_family(item) for item in raw):
        return None
    return frozenset(raw)


def _parse_stickiness_obj(raw):
    if raw is None:
        return {"spec_revision": None, "excluded_writer_families": frozenset(), "min_tier": None}, True
    if not isinstance(raw, Mapping):
        return None, False
    if not set(raw).issubset({"spec_revision", "excluded_writer_families", "min_tier", "min_model_tier"}):
        return None, False
    norm_str = _route_attr("_norm_str")
    rev = None
    if "spec_revision" in raw and raw["spec_revision"] is not None:
        rev = norm_str(raw["spec_revision"])
        if rev is None:
            return None, False
    excluded = frozenset()
    if "excluded_writer_families" in raw:
        parsed_fams = _route_attr("_parse_writer_family_list", _parse_writer_family_list)(raw["excluded_writer_families"])
        if parsed_fams is None:
            return None, False
        excluded = parsed_fams
    parse_tier = _route_attr("_parse_tier", _parse_tier)
    min_tier = None
    for field in ("min_tier", "min_model_tier"):
        if field in raw and raw[field] is not None:
            parsed_t = parse_tier(raw[field])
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
    prior_parsed, ok = _route_attr("_parse_stickiness_obj", _parse_stickiness_obj)(prior)
    if not ok:
        raise ValueError("invalid prior writer stickiness")
    norm_str = _route_attr("_norm_str")
    rev = None
    if spec_revision is not None:
        rev = norm_str(spec_revision)
        if rev is None:
            raise ValueError("invalid spec_revision")
    extra_fams = _route_attr("_parse_writer_family_list", _parse_writer_family_list)(excluded_writer_families)
    if extra_fams is None:
        raise ValueError("invalid excluded_writer_families")
    inc_tier = None
    if raised_min_tier is not None:
        inc_tier = _route_attr("_parse_tier", _parse_tier)(raised_min_tier)
        if inc_tier is None:
            raise ValueError("invalid raised_min_tier")
    if block_family is not None and not _route_attr("_valid_family")(block_family):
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
        out["min_tier"] = _route_attr("_CLASS_BY_ORDER", _CLASS_BY_ORDER)[eff_tier]
    return out


def escalate_min_tier_for_substantive_failures(base_tier, substantive_failure_count, prior=None):
    """Raise the writer floor one tier per substantive failure, up to L; a prior floor never drops."""
    base = _route_attr("_parse_tier", _parse_tier)(base_tier)
    if base is None:
        raise ValueError("invalid base_tier")
    if type(substantive_failure_count) is not int or substantive_failure_count < 0:
        raise ValueError("invalid substantive_failure_count")
    updater = _route_attr("update_writer_stickiness", update_writer_stickiness)
    if substantive_failure_count == 0:
        return updater(prior)
    order = _route_attr("COMPLEXITY_ORDER", COMPLEXITY_ORDER)
    by_order = _route_attr("_CLASS_BY_ORDER", _CLASS_BY_ORDER)
    raised = by_order[min(base + substantive_failure_count, order["L"])]
    return updater(prior, raised_min_tier=raised)


def _resolve_node_writer_stickiness(node, extra_stickiness=None):
    """Extract and monotonically merge writer stickiness from node and optional extra state."""
    norm_str = _route_attr("_norm_str")
    node_rev = None
    if "spec_revision" in node:
        node_rev = norm_str(node.get("spec_revision"))
        if node_rev is None:
            return "invalid_writer_stickiness", frozenset(), None
    node_excl = frozenset()
    if "excluded_writer_families" in node:
        parsed_excl = _route_attr("_parse_writer_family_list", _parse_writer_family_list)(node.get("excluded_writer_families"))
        if parsed_excl is None:
            return "invalid_excluded_writer_families", frozenset(), None
        node_excl = parsed_excl
    parse_tier = _route_attr("_parse_tier", _parse_tier)
    node_min_tier = None
    for field in ("min_tier", "min_model_tier"):
        if field in node:
            parsed_t = parse_tier(node.get(field))
            if parsed_t is None:
                return "invalid_min_tier", frozenset(), None
            node_min_tier = parsed_t if node_min_tier is None else max(node_min_tier, parsed_t)

    parse_stickiness = _route_attr("_parse_stickiness_obj", _parse_stickiness_obj)
    sources = []
    for raw_src in (node.get("prior_writer_stickiness"), node.get("writer_stickiness"), extra_stickiness):
        if raw_src is None:
            continue
        parsed_src, ok = parse_stickiness(raw_src)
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


def _disabled_model_set(routing):
    raw = routing.get("disabled_models")
    if raw is None:
        return frozenset()
    if not isinstance(raw, list):
        return None
    norm_str = _route_attr("_norm_str")
    disabled = set()
    for item in raw:
        source = item if isinstance(item, str) else item.get("model") if isinstance(item, dict) else None
        norm = norm_str(source)
        if norm is None:
            return None
        disabled.add(norm.lower())
    return frozenset(disabled)


def _normalize_model(model, disabled_models):
    norm = _route_attr("_norm_str")(model)
    if norm is None:
        return None
    low = norm.lower()
    banned = _route_attr("BANNED_MODEL_EFFORT", BANNED_MODEL_EFFORT)
    if low in banned or "fast" in low or low in disabled_models:
        return None
    return norm


def _resolve_rating_effort(effort, risk):
    if isinstance(effort, dict):
        risk_map = _route_attr("_ROUTE_RISK_TO_EFFORT", _ROUTE_RISK_TO_EFFORT)
        mapped = risk_map.get(risk) if isinstance(risk, str) else None
        if mapped is not None and _route_attr("validate", validate)(effort, _route_attr("RISK_EFFORT", RISK_EFFORT)):
            return effort[mapped], effort["normal"]
        return None, None
    normalized = _route_attr("_normalize_model", _normalize_model)(effort, ())
    return normalized, normalized


def _validate_work_kinds(obj):
    if "work_kinds" not in obj:
        return None, frozenset()
    raw = obj["work_kinds"]
    if not _route_attr("validate", validate)(raw, _route_attr("WORK_KINDS", WORK_KINDS)):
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
    if alias and alias == alias.strip() and not any(ch.isspace() for ch in alias) and _route_attr("_local_token_ok")(alias):
        return None, constraint
    return "invalid_placement_constraint", None


def _valid_constraint_token(token):
    return (isinstance(token, str) and bool(token) and token == token.strip() and not token.startswith("-")
            and not _route_attr("_space_or_ctrl")(token) and ":" not in token and "@" not in token)


def parse_run_placement_constraint(constraint):
    """Validate and parse a per-run placement or lane constraint (fail-closed)."""
    if (not isinstance(constraint, str) or not constraint or constraint != constraint.strip()
            or _route_attr("_space_or_ctrl")(constraint)):
        return "invalid_placement_constraint", None
    if constraint == "any":
        return None, ("any", None)
    if constraint == "local_only":
        return None, ("placement", "local")
    valid_token = _route_attr("_valid_constraint_token", _valid_constraint_token)
    local_ok = _route_attr("_local_token_ok")
    for prefix, kind in (("host:", "placement"), ("lane:", "lane")):
        if constraint.startswith(prefix):
            token = constraint[len(prefix):]
            if valid_token(token) and (kind == "lane" or local_ok(token)):
                return None, (kind, token)
            return "invalid_placement_constraint", None
    if ":" in constraint:
        return "invalid_placement_constraint", None
    if "@" in constraint:
        parts = constraint.split("@")
        if len(parts) == 2 and all(valid_token(part) for part in parts) and local_ok(parts[1]):
            return None, ("agent_placement", tuple(parts))
        return "invalid_placement_constraint", None
    if (valid_token(constraint) and local_ok(constraint)
            and constraint.lower() not in ("any", "local_only")):
        return None, ("auto", constraint)
    return "invalid_placement_constraint", None


def _resolve_run_constraint_lanes(parsed, raw_lanes):
    kind, val = parsed
    if kind == "any":
        return None, None
    norm_str = _route_attr("_norm_str")
    lanes = [lane for lane in (raw_lanes or ()) if isinstance(lane, dict)]
    field = {"placement": "placement", "lane": "id"}.get(kind)
    if field is not None:
        matched = [lane for lane in lanes if norm_str(lane.get(field)) == val]
    elif kind == "agent_placement":
        agent, place = val
        matched = [lane for lane in lanes if norm_str(lane.get("agent")) == agent and norm_str(lane.get("placement")) == place]
    elif kind == "auto":
        by_place = [lane for lane in lanes if norm_str(lane.get("placement")) == val]
        by_id = [lane for lane in lanes if norm_str(lane.get("id")) == val]
        if by_place and by_id and {norm_str(lane.get("id")) for lane in by_place} != {norm_str(lane.get("id")) for lane in by_id}:
            return "ambiguous_placement_constraint", None
        matched = by_place or by_id
    else:
        return "invalid_placement_constraint", None
    return (None, matched) if matched else ("unknown_placement_constraint", None)


def check_route_satisfies_constraint(consumed, placement_constraint, lanes_cfg):
    """Verify a consumed route decision satisfies placement_constraint against lanes_cfg (fail-closed)."""
    err, parsed = _route_attr("parse_run_placement_constraint", parse_run_placement_constraint)(placement_constraint)
    if err is not None:
        return err
    if parsed[0] == "any":
        return None
    if not _route_attr("_valid_lanes_config", _valid_lanes_config)(lanes_cfg):
        return "invalid_lanes_config"
    res_err, matched = _route_attr("_resolve_run_constraint_lanes", _resolve_run_constraint_lanes)(parsed, lanes_cfg.get("lanes"))
    if res_err is not None:
        return res_err
    norm_str = _route_attr("_norm_str")
    lane_id = consumed.get("lane") if isinstance(consumed, Mapping) else None
    placement = consumed.get("placement") if isinstance(consumed, Mapping) else None
    agent = consumed.get("agent") if isinstance(consumed, Mapping) else None
    for lane in matched:
        if (norm_str(lane.get("id")) == lane_id and norm_str(lane.get("placement")) == placement
                and norm_str(lane.get("agent")) == agent):
            return None
    return "route_placement_constraint_mismatch"


def _index_stage_register(entries):
    if not isinstance(entries, list):
        return None
    norm_str = _route_attr("_norm_str")
    validate_constraint = _route_attr("_validate_constraint_value", _validate_constraint_value)
    by_name = {}
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        name = norm_str(entry.get("name"))
        if name is None or name in by_name:
            return None
        err, _ = validate_constraint(entry.get("placement_constraint"))
        if err is not None:
            return None
        by_name[name] = entry
    return by_name


def _seen_duplicate(items, field):
    norm_str = _route_attr("_norm_str")
    seen = set()
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict):
            continue
        item_id = norm_str(item.get(field))
        if item_id is None:
            continue
        if item_id in seen:
            return True
        seen.add(item_id)
    return False


def _has_duplicate_lane_ids(lanes_cfg):
    lanes = lanes_cfg.get("lanes") if isinstance(lanes_cfg, dict) else None
    return _route_attr("_seen_duplicate", _seen_duplicate)(lanes, "id")


def _valid_lanes_config(lanes_cfg):
    return (_route_attr("validate", validate)(lanes_cfg, _route_attr("_LANES", _LANES))
            and not _route_attr("_has_duplicate_lane_ids", _has_duplicate_lane_ids)(lanes_cfg))


def _stage_name_from(explicit):
    norm_str = _route_attr("_norm_str")
    if isinstance(explicit, str):
        return norm_str(explicit)
    if isinstance(explicit, dict):
        return norm_str(explicit.get("name"))
    return None


def _resolve_stage_constraint(node, lanes_cfg):
    """Allow-list gate: resolve stage placement constraint strictly from trusted stage register."""
    lane_register = None
    if isinstance(lanes_cfg, dict) and "stages" in lanes_cfg:
        raw_lane_stages = lanes_cfg["stages"]
        if not isinstance(raw_lane_stages, list):
            return "invalid_stage", None
        lane_register = _route_attr("_index_stage_register", _index_stage_register)(raw_lane_stages)
        if lane_register is None:
            return "invalid_stage", None
    if not lane_register:
        return "stage_required", None
    norm_str = _route_attr("_norm_str")
    node_stage_names = None
    if "stages" in node:
        raw_node_stages = node["stages"]
        if not isinstance(raw_node_stages, list) or not raw_node_stages:
            return "invalid_stage", None
        node_stage_names, seen_names = [], set()
        for entry in raw_node_stages:
            if isinstance(entry, dict) and "placement_constraint" in entry:
                return "invalid_placement_constraint", None
            name = norm_str(entry.get("name")) if isinstance(entry, dict) else None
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
        stage_name = _route_attr("_stage_name_from", _stage_name_from)(explicit)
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
    norm_str = _route_attr("_norm_str")
    if "status" in writer:
        status = norm_str(writer.get("status"))
        if status is None or status.lower() != "verified":
            return False
    source = norm_str(writer.get("verified_by"))
    trusted_sources = _route_attr("TRUSTED_VERIFICATION_SOURCES", TRUSTED_VERIFICATION_SOURCES)
    if source is None or source.lower() not in trusted_sources:
        return False
    return True


def _resolve_forbidden_families(writer, routing):
    if not isinstance(writer, dict):
        return "writer_group_unknown", None
    family_seq_ok = _route_attr("_family_seq_ok")
    valid_family = _route_attr("_valid_family")
    actual, families, inferred = writer.get("actual_family"), writer.get("actual_families", ()), None
    if "actual_families" in writer and not family_seq_ok(families):
        return "writer_group_unknown", None
    if "served_model" in writer or "model" in writer:
        inferred, error = _route_attr("_resolve_claimed_and_model", _resolve_claimed_and_model)(
            actual, writer.get("served_model", writer.get("model"))
        )
        if error is not None:
            return error, None
        actual = inferred
    if actual is not None and not valid_family(actual):
        return "writer_group_unknown", None
    if actual is not None and families and actual not in families:
        return "contradictory_writer_family", None
    if _route_attr("_writer_actual_verified", _writer_actual_verified)(writer) and (families or actual is not None):
        return None, frozenset(families if families else {actual})
    group, groups = writer.get("group"), routing.get("groups")
    if not isinstance(group, str) or not group.strip() or not isinstance(groups, dict) or group not in groups:
        return "writer_group_unknown", None
    group_families = groups[group]
    if not family_seq_ok(group_families, (list,)):
        return "writer_group_unknown", None
    forbidden = set(group_families)
    if inferred is not None:
        forbidden.add(inferred)
    requested = writer.get("requested_family")
    if requested not in (None, ""):
        if valid_family(requested):
            forbidden.add(requested)
        elif not (isinstance(requested, str) and requested.strip().lower() in ("unknown", "unverified")):
            return "writer_group_unknown", None
    return None, frozenset(forbidden)


def _launch_model_banned(value, disabled):
    if disabled is None:
        return False
    normalize_model = _route_attr("_normalize_model", _normalize_model)
    if normalize_model(value, disabled) is None:
        return True
    qualified = _route_attr("parse_qualified_launch_model", parse_qualified_launch_model)(value)
    return qualified is not None and normalize_model(qualified[2], disabled) is None


def _auto_launch(value):
    return type(value) is str and (value == "auto" or value.startswith("auto/"))


def _has_provider_prefix(value):
    if type(value) is not str or _route_attr("_auto_launch", _auto_launch)(value):
        return False
    parsed = _route_attr("parse_qualified_launch_model", parse_qualified_launch_model)(value)
    unqual_tokens = _route_attr("_UNQUALIFIED_PROVIDER_TOKENS", _UNQUALIFIED_PROVIDER_TOKENS)
    if parsed is not None:
        prefix, provider, launch = parsed
        if not prefix or not provider or not launch:
            return False
        if prefix in unqual_tokens or provider in unqual_tokens:
            return False
        if "fast" in prefix or "fast" in provider:
            return False
        return True
    return bool(value.startswith("group/") and _route_attr("valid_launch_model", valid_launch_model)(value, "model"))


def _partition_launch_models(routing, lanes=None):
    """Split bad launch_model entries into invalid vs codex-unqualified ids."""
    disabled = _route_attr("_disabled_model_set", _disabled_model_set)(routing) if isinstance(routing, dict) else None
    norm_str = _route_attr("_norm_str")
    valid_lm = _route_attr("valid_launch_model", valid_launch_model)
    lm_banned = _route_attr("_launch_model_banned", _launch_model_banned)
    auto_launch = _route_attr("_auto_launch", _auto_launch)
    has_provider = _route_attr("_has_provider_prefix", _has_provider_prefix)
    invalid, unqualified = [], []
    ratings = routing.get("ratings") if isinstance(routing, dict) else None
    for index, rating in enumerate(ratings if isinstance(ratings, list) else ()):
        if not isinstance(rating, dict) or "launch_model" not in rating:
            continue
        value = rating["launch_model"]
        name = norm_str(rating.get("id")) or f"ratings[{index}]"
        codex = rating.get("agent") == "codex"
        invalid_shape = (
            not valid_lm(value, rating.get("model"))
            or lm_banned(value, disabled)
        )
        if codex and auto_launch(value):
            unqualified.append(name)
        elif invalid_shape:
            invalid.append(name)
        elif codex and not has_provider(value):
            unqualified.append(name)
    lane_items = lanes.get("lanes") if isinstance(lanes, dict) else None
    for index, lane in enumerate(lane_items if isinstance(lane_items, list) else ()):
        if not isinstance(lane, dict) or lane.get("agent") != "codex" or "launch_model" not in lane:
            continue
        if has_provider(lane["launch_model"]):
            continue
        unqualified.append(norm_str(lane.get("id")) or f"lanes[{index}]")
    return invalid, unqualified


def _invalid_launch_models(routing):
    return _route_attr("_partition_launch_models", _partition_launch_models)(routing)[0]


def _unqualified_launch_models(routing, lanes=None):
    return _route_attr("_partition_launch_models", _partition_launch_models)(routing, lanes)[1]


def _rating_launch_unqualified(rating):
    """True when this codex rating's own launch_model has no provider prefix."""
    if not isinstance(rating, Mapping) or rating.get("agent") != "codex" or "launch_model" not in rating:
        return False
    value = rating.get("launch_model")
    if _route_attr("_auto_launch", _auto_launch)(value):
        return True
    if not _route_attr("valid_launch_model", valid_launch_model)(value, rating.get("model")):
        return False
    return not _route_attr("_has_provider_prefix", _has_provider_prefix)(value)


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
    return _route_attr("_partition_launch_models", _partition_launch_models)({"ratings": scoped}, scoped_lanes)[1]


_ORIG_ATTRS.update(globals())
