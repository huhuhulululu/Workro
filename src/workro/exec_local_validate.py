from __future__ import annotations
from workro.exec_local_model import *

# ---------- Validation Helpers ----------

def _contains_sensitive_ledger_value(text: str) -> bool:
    return any(pat.search(text) for _name, pat in _LEDGER_SENSITIVE_PATTERNS)


def _contains_secret_shape(text: str) -> bool:
    return any(pat.search(text) for _name, pat in _SECRET_PATTERNS)


def _is_valid_timeout_s(val: Any) -> bool:
    return (
        not isinstance(val, bool)
        and isinstance(val, (int, float))
        and math.isfinite(val)
        and 0 < val <= MAX_EXEC_TIMEOUT_S
    )


_VM_PLACEMENTS: Tuple[str, ...] = ("vm_pro", "vm_free")

_VM_AGENT_LANE_PLACEMENTS: Mapping[str, FrozenSet[str]] = {
    "instabox-vm": frozenset(_VM_PLACEMENTS),
    "deepseek-vm": frozenset({"vm_free"}),
}

_AGENT_COMPAT_FAMILIES: Mapping[str, FrozenSet[str]] = {
    "vm": VALID_FAMILIES,
    "codex": frozenset({"openai"}),
    "grok": frozenset({"xai"}),
    "cursor": frozenset({"cursor"}),
    "claude": frozenset({"anthropic"}),
    "agy": frozenset({"google", "anthropic"}),
}


def _is_valid_vm_agent_lane(agent: Any, lane_id: Any, placement: Any) -> bool:
    if agent != "vm" or type(lane_id) is not str or type(placement) is not str:
        return False
    allowed = _VM_AGENT_LANE_PLACEMENTS.get(lane_id)
    return allowed is not None and placement in allowed


def _vm_receipt_writer_agent(family: Any) -> Optional[str]:
    """The writer agent of a model family (openai -> codex), for a VM dispatch whose agent is the plane itself.

    None when the family has no single writer agent (e.g. deepseek).
    """
    if type(family) is not str:
        return None
    cands = sorted(a for a, fams in _AGENT_COMPAT_FAMILIES.items() if a in VALID_AGENTS and family in fams)
    exact = [a for a in cands if _AGENT_COMPAT_FAMILIES[a] == frozenset({family})]
    pick = exact if exact else cands
    return pick[0] if len(pick) == 1 else None


def _is_valid_vm_event_agent(
    lane_id: Any,
    placement: Any,
    ev_agent: Any,
    ev_family: Any,
    *,
    submitted_agent: Any = None,
    submitted_family: Any = None,
    is_receipt: bool = True,
) -> bool:
    if type(lane_id) is not str or type(placement) is not str:
        return False
    if lane_id == "deepseek-vm":
        if placement != "vm_free" or ev_agent != "vm":
            return False
        if submitted_agent is not None and submitted_agent != "vm":
            return False
        if ev_family is not None and ev_family != "deepseek":
            return False
        if submitted_family is not None and submitted_family != "deepseek":
            return False
        return True
    if lane_id == "instabox-vm":
        if placement not in _VM_PLACEMENTS:
            return False
        if is_receipt:
            if submitted_agent == "vm":
                writer = _vm_receipt_writer_agent(submitted_family)
                if writer is not None:
                    if ev_agent == writer:
                        return ev_family == submitted_family
                    if ev_agent == "vm":
                        return submitted_family is None or ev_family is None or ev_family == submitted_family
                    return False
                if ev_agent != "vm":
                    return False
                return submitted_family is None or ev_family is None or ev_family == submitted_family
            if type(submitted_agent) is str and submitted_agent in VALID_AGENTS:
                if ev_agent != submitted_agent:
                    return False
                if submitted_family is not None:
                    return ev_family == submitted_family
                return ev_family is None or (type(ev_family) is str and ev_family in _AGENT_COMPAT_FAMILIES[ev_agent])
            if submitted_agent is None:
                if type(ev_agent) is str and ev_agent in VALID_AGENTS:
                    if type(ev_family) is not str or ev_family not in _AGENT_COMPAT_FAMILIES[ev_agent]:
                        return False
                    return submitted_family is None or ev_family == submitted_family
                if ev_agent == "vm":
                    if ev_family is not None and (type(ev_family) is not str or ev_family not in VALID_FAMILIES):
                        return False
                    return submitted_family is None or ev_family is None or ev_family == submitted_family
                return False
            return False
        if submitted_agent is not None:
            if ev_agent != submitted_agent:
                return False
            return submitted_family is None or ev_family is None or ev_family == submitted_family
        if ev_agent is not None and ev_agent != "vm" and not (type(ev_agent) is str and ev_agent in VALID_AGENTS):
            return False
        return submitted_family is None or ev_family is None or ev_family == submitted_family
    return False


def _is_deepseek_dispatch(*, model: Any = None, family: Any = None, lane: Any = None) -> bool:
    return (
        family == "deepseek"
        or (type(model) is str and infer_family_from_model(model) == "deepseek")
        or lane in ("deepseek-vm", "deepseek-local")
    )


def _compatible_families(agent: str, model: str) -> FrozenSet[str]:
    allowed = _AGENT_COMPAT_FAMILIES.get(agent)
    if allowed is None:
        raise ExecLocalError(f"cannot infer family for agent {agent!r}", code="invalid_agent")
    inferred = infer_family_from_model(model)
    if inferred is not None:
        return frozenset({inferred})
    return allowed


def _infer_family(agent: str, model: str) -> str:
    allowed = _AGENT_COMPAT_FAMILIES.get(agent)
    if allowed is None:
        raise ExecLocalError(f"cannot infer family for agent {agent!r}", code="invalid_agent")
    inferred = infer_family_from_model(model)
    if inferred is not None:
        return inferred
    if agent == "vm":
        raise ExecLocalError("vm requires a model family", code="contradictory_family")
    return "google" if agent == "agy" else next(iter(allowed))


def _load_allowed_models_from_routing(
    config_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, FrozenSet[str]]:
    """Load allowed models per agent strictly from WORKRO_CONFIG_DIR/routing.json (G3)."""
    try:
        routing = read_config_object(resolve_config_dir(config_dir) / "routing.json")
    except ConfigFileError as exc:
        code = str(exc) if exc.kind in ("missing", "config_dir_invalid", "symlink rejected") else "invalid_model_config"
        raise ExecLocalError(f"failed to load routing.json for model allowlist: {exc}", code=code) from exc

    disabled: set = set()
    raw_disabled = routing.get("disabled_models", [])
    if raw_disabled is None:
        raw_disabled = []
    if not isinstance(raw_disabled, list):
        raise ExecLocalError("routing.json disabled_models must be a list", code="invalid_model_config")
    for item in raw_disabled:
        if isinstance(item, Mapping) and _is_canonical_str(item.get("model")):
            disabled.add(item["model"].lower())
        elif _is_canonical_str(item):
            disabled.add(item.lower())
        else:
            raise ExecLocalError("invalid disabled_models entry in routing.json", code="invalid_model_config")

    ratings = routing.get("ratings")
    if not isinstance(ratings, list):
        raise ExecLocalError("routing.json must contain a ratings list", code="invalid_model_config")

    by_agent: Dict[str, set] = {}
    for rating in ratings:
        if not isinstance(rating, Mapping):
            continue
        agent = rating.get("agent")
        model = rating.get("model")
        if (
            _is_canonical_str(agent)
            and agent in _AGENT_COMPAT_FAMILIES
            and _is_canonical_str(model)
            and model.lower() not in FORBIDDEN_MODELS
            and model.lower() not in disabled
            and not any(ch.isspace() for ch in model)
        ):
            by_agent.setdefault(agent, set()).add(model)
    if not by_agent:
        raise ExecLocalError("routing.json contains no valid allowed models", code="invalid_model_config")
    return {agent: frozenset(models) for agent, models in by_agent.items()}


def _validate_allowed_models_map(
    allowed_models_by_agent: Optional[Mapping[str, Sequence[str]]],
    *,
    config_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, FrozenSet[str]]:
    if allowed_models_by_agent is None:
        return _load_allowed_models_from_routing(config_dir=config_dir)
    if not isinstance(allowed_models_by_agent, Mapping) or not allowed_models_by_agent:
        raise ExecLocalError("allowed_models_by_agent must be a non-empty mapping", code="invalid_model_config")
    out: Dict[str, FrozenSet[str]] = {}
    for agent, models in allowed_models_by_agent.items():
        if not _is_canonical_str(agent) or agent not in _AGENT_COMPAT_FAMILIES:
            raise ExecLocalError(f"invalid agent in model config: {agent!r}", code="invalid_model_config")
        if not isinstance(models, (list, tuple, set, frozenset)) or not models:
            raise ExecLocalError(f"models for agent {agent!r} must be non-empty", code="invalid_model_config")
        cleaned = set()
        for m in models:
            if not _is_canonical_str(m) or m.lower() in FORBIDDEN_MODELS or any(ch.isspace() for ch in m):
                raise ExecLocalError(f"invalid model in model config: {m!r}", code="invalid_model_config")
            cleaned.add(m)
        out[agent] = frozenset(cleaned)
    return out


def _validate_identifier(val: Any, field: str) -> str:
    if not _is_canonical_str(val):
        raise ExecLocalError(f"{field} must be a canonical non-empty string", code=f"invalid_{field}")
    if ".." in val or not _ID_RE.match(val) or _contains_sensitive_ledger_value(val):
        raise ExecLocalError(f"{field} has invalid format: {val!r}", code=f"invalid_{field}")
    return val


def _validate_owned_file_entry(entry: Any) -> str:
    try:
        return validate_owned_entry(entry, strict_canonical=True)
    except GraphError as exc:
        raise ExecLocalError(str(exc), code="invalid_owned_files") from exc


def _expected_gateway_provider(
    *,
    lane: Any,
    config_dir: Optional[Union[str, Path]],
    lanes_config: Optional[Union[Mapping[str, LaneConfig], Mapping[str, Any]]],
    keyallow_map: Mapping[str, str],
) -> Optional[str]:
    # Resolve strictly from the lane. Never borrow the requesting agent's provider.
    lane_str = lane if _is_canonical_str(lane) else None
    if lane_str is None:
        return None
    lanes_map: Optional[Mapping[str, LaneConfig]] = None
    if lanes_config is not None:
        if isinstance(lanes_config, Mapping) and "lanes" in lanes_config:
            try:
                lanes_map = _parse_lanes_config_doc(lanes_config)
            except ExecLocalError:
                return None
        elif isinstance(lanes_config, Mapping) and all(isinstance(v, LaneConfig) for v in lanes_config.values()):
            lanes_map = lanes_config
        else:
            return None
    else:
        lanes_path = resolve_config_dir(config_dir) / "lanes.json"
        try:
            lanes_doc = read_config_object(lanes_path)
        except ConfigFileError as exc:
            if exc.kind != "missing":
                return None
            lanes_map = None
        else:
            try:
                lanes_map = _parse_lanes_config_doc(lanes_doc)
            except ExecLocalError:
                return None
    if lanes_map is not None and lane_str in lanes_map:
        entry = lanes_map[lane_str]
        acct_lane = entry.account_lane or entry.agent
        if acct_lane is not None:
            return keyallow_map.get(acct_lane)
        return keyallow_map.get(lane_str)
    if lane_str in keyallow_map:
        return keyallow_map[lane_str]
    return None


def _resolve_lane_entry_for_launch(
    *,
    lane: Any,
    config_dir: Optional[Union[str, Path]],
    lanes_config: Optional[Union[Mapping[str, LaneConfig], Mapping[str, Any]]],
) -> Tuple[Optional[LaneConfig], bool]:
    """Return (lane_entry, has_config). Raises ExecLocalError if config is present but invalid."""
    lane_str = lane if _is_canonical_str(lane) else None
    lanes_map: Optional[Mapping[str, LaneConfig]] = None
    if lanes_config is not None:
        if isinstance(lanes_config, Mapping) and "lanes" in lanes_config:
            lanes_map = _parse_lanes_config_doc(lanes_config)
        elif isinstance(lanes_config, Mapping) and all(isinstance(v, LaneConfig) for v in lanes_config.values()):
            lanes_map = lanes_config
        else:
            raise ExecLocalError("invalid lanes_config object", code="invalid_launch_model")
    else:
        lanes_path = resolve_config_dir(config_dir) / "lanes.json"
        try:
            lanes_doc = read_config_object(lanes_path)
        except ConfigFileError as exc:
            if exc.kind == "missing":
                return None, False
            raise ExecLocalError(str(exc), code="invalid_launch_model") from exc
        try:
            lanes_map = _parse_lanes_config_doc(lanes_doc)
        except ExecLocalError as exc:
            raise ExecLocalError(str(exc), code="invalid_launch_model") from exc
    if lane_str is None or lane_str not in lanes_map:
        return None, True
    return lanes_map[lane_str], True


def _validate_launch_model(value, model, config_dir=None, lane=None, *, agent=None, family=None, lanes_config=None):
    from . import keyallow
    from .route import _disabled_model_set, _normalize_model
    is_deepseek = _is_deepseek_dispatch(model=model, family=family, lane=lane)
    if is_deepseek:
        if not is_group_launch_model(value) or value in FORBIDDEN_MODELS:
            raise ExecLocalError("deepseek requires group launch_model", code="invalid_launch_model")
        if (type(model) is str and "1017" in model.lower()) or "1017" in value.lower():
            raise ExecLocalError("deepseek 1017 model rejected", code="invalid_launch_model")
    if not valid_launch_model(value, model) or value in FORBIDDEN_MODELS:
        raise ExecLocalError("invalid launch_model", code="invalid_launch_model")
    qualified = parse_qualified_launch_model(value)
    try:
        disabled = _disabled_model_set(read_config_object(resolve_config_dir(config_dir) / "routing.json"))
    except ConfigFileError as exc:
        raise ExecLocalError(str(exc), code="invalid_model_config") from exc
    if (
        disabled is None
        or _normalize_model(value, disabled) is None
        or (qualified is not None and _normalize_model(qualified[2], disabled) is None)
    ):
        raise ExecLocalError("disabled launch_model", code="invalid_launch_model")
    if is_deepseek:
        lane_entry, has_cfg = _resolve_lane_entry_for_launch(
            lane=lane, config_dir=config_dir, lanes_config=lanes_config,
        )
        if has_cfg:
            if (
                lane_entry is None
                or lane_entry.key != "gateway"
                or not is_group_launch_model(lane_entry.launch_model)
                or not valid_launch_model(value, model, allowed_groups=frozenset({lane_entry.launch_model}))
                or not group_launch_model_matches(value, lane_entry.launch_model)
            ):
                raise ExecLocalError("deepseek launch_model does not match bound gateway group", code="invalid_launch_model")
    if qualified is not None:
        prefix, provider, _launch = qualified
        gateway_prefix = keyallow.load_gateway_prefix(config_dir=config_dir)
        keyallow_map = keyallow.load_keyallow_map(config_dir=config_dir)
        if gateway_prefix is None or prefix != gateway_prefix or keyallow_map is None:
            raise ExecLocalError("invalid launch_model", code="invalid_launch_model")
        expected_provider = _expected_gateway_provider(
            lane=lane, config_dir=config_dir, lanes_config=lanes_config, keyallow_map=keyallow_map,
        )
        if expected_provider is None:
            raise ExecLocalError( "lane declares no gateway provider for qualified launch_model", code="invalid_launch_model", )
        if provider != expected_provider:
            raise ExecLocalError( "qualified launch_model provider does not match lane provider", code="invalid_launch_model", )


def validate_dispatch(
    record: Union[DispatchRecord, Mapping[str, Any]],
    *,
    allowed_models_by_agent: Optional[Mapping[str, Sequence[str]]] = None,
    config_dir: Optional[Union[str, Path]] = None,
    lanes_config: Optional[Union[Mapping[str, LaneConfig], Mapping[str, Any]]] = None,
    target_placement: str = "local",
) -> DispatchRecord:
    """Strictly validate a dispatch record against closed enums and canonical rules."""
    if isinstance(record, DispatchRecord):
        raw = {name: getattr(record, name) for name in ("node_id", "task_id", "attempt_id", "lane", "agent", "model", "effort", "account_handle", "target_repo_key", "base_sha", "spec_text", "node_type", "family")}
        raw["owned_files"] = list(record.owned_files)
        for name in ("fence", "risk", "tip_sha", "diff_sha256", "submit_point", "branch", "launch_model", "rules_digest", "review_task_text"):
            val = getattr(record, name)
            if val is not None:
                raw[name] = val
    elif isinstance(record, Mapping):
        raw = dict(record)
    else:
        raise ExecLocalError("dispatch record must be a mapping or DispatchRecord", code="invalid_dispatch")

    for k in raw:
        if not isinstance(k, str) or k not in _DISPATCH_ALLOWED_KEYS:
            raise ExecLocalError(f"unknown dispatch field: {k!r}", code="unknown_dispatch_field")

    missing = sorted(k for k in _DISPATCH_REQUIRED_KEYS if k not in raw)
    if missing:
        raise ExecLocalError(f"missing required dispatch fields: {missing!r}", code="missing_dispatch_field")

    model_map = _validate_allowed_models_map(allowed_models_by_agent, config_dir=config_dir)

    launch_model = raw.get("launch_model")
    if "launch_model" in raw or _is_deepseek_dispatch(
        model=raw.get("model"), family=raw.get("family"), lane=raw.get("lane"),
    ):
        _validate_launch_model(
            launch_model,
            raw.get("model"),
            config_dir,
            lane=raw.get("lane"),
            agent=raw.get("agent"),
            family=raw.get("family"),
            lanes_config=lanes_config,
        )

    node_id = _validate_identifier(raw["node_id"], "node_id")
    task_id = _validate_identifier(raw["task_id"], "task_id")

    attempt_id = raw["attempt_id"]
    if not _is_strict_int(attempt_id) or attempt_id < 1:
        raise ExecLocalError("attempt_id must be a positive integer >= 1", code="invalid_attempt_id")

    lane = raw["lane"]
    if (
        not _is_canonical_str(lane)
        or ".." in lane
        or not _ID_RE.match(lane)
        or _contains_sensitive_ledger_value(lane)
    ):
        raise ExecLocalError(f"invalid lane id: {lane!r}", code="invalid_lane")
    if lanes_config is not None:
        if isinstance(lanes_config, Mapping) and "lanes" in lanes_config:
            lanes_map = _parse_lanes_config_doc(lanes_config)
        elif isinstance(lanes_config, Mapping) and all(isinstance(v, LaneConfig) for v in lanes_config.values()):
            lanes_map = dict(lanes_config)
        else:
            raise ExecLocalError("invalid lanes_config object", code="invalid_lanes_config")
        lane_entry = lanes_map.get(lane)
        if lane_entry is None or lane_entry.placement != "local" or lane_entry.status != "live":
            raise ExecLocalError(f"lane {lane!r} is not a live local lane in registry", code="invalid_lane")

    agent = raw["agent"]
    vm_agent = _is_valid_vm_agent_lane(agent, lane, target_placement)
    if not _is_canonical_str(agent) or (agent not in VALID_AGENTS and not vm_agent):
        raise ExecLocalError(f"invalid agent: {agent!r}", code="invalid_agent")

    model = raw["model"]
    if (
        not _is_canonical_str(model)
        or model.lower() in FORBIDDEN_MODELS
        or model not in model_map.get(agent, frozenset())
    ):
        raise ExecLocalError(f"invalid model {model!r} for agent {agent!r}", code="invalid_model")

    effort = raw["effort"]
    if not _is_canonical_str(effort) or effort not in VALID_EFFORTS:
        raise ExecLocalError(f"invalid effort: {effort!r}", code="invalid_effort")

    account_handle = raw["account_handle"]
    if (
        not _is_canonical_str(account_handle)
        or account_handle.lower() == "unknown"
        or not _HANDLE_RE.match(account_handle)
        or _contains_sensitive_ledger_value(account_handle)
    ):
        raise ExecLocalError(f"invalid account_handle: {account_handle!r}", code="invalid_account_handle")

    if "placement" in raw:
        placement = raw["placement"]
        if not _is_canonical_str(placement) or placement != "local":
            raise ExecLocalError(f"contradictory non-local placement: {placement!r}", code="invalid_placement")

    raw_node_type = raw.get("node_type")
    if raw_node_type is None:
        if lane in LANE_DEFAULT_NODE_TYPE:
            node_type = LANE_DEFAULT_NODE_TYPE[lane]
        else:
            raise ExecLocalError( f"node_type is required for operator lane {lane!r}", code="contradictory_node_type", )
    else:
        allowed_types = LANE_ALLOWED_NODE_TYPES.get(lane, LOCAL_NODE_TYPES)
        if not _is_canonical_str(raw_node_type) or raw_node_type not in allowed_types:
            raise ExecLocalError( f"node_type {raw_node_type!r} is incompatible with lane {lane!r}", code="contradictory_node_type", )
        node_type = raw_node_type

    compat_families = _compatible_families(agent, model)
    raw_family = raw.get("family")
    if raw_family is None:
        family = _infer_family(agent, model)
    else:
        if not _is_canonical_str(raw_family) or raw_family not in VALID_FAMILIES or raw_family not in compat_families:
            raise ExecLocalError( f"family {raw_family!r} contradicts agent/model ({agent}/{model} -> {sorted(compat_families)})", code="contradictory_family", )
        family = raw_family

    is_non_repo = node_type in NON_REPO_NODE_TYPES
    raw_repo = raw["target_repo_key"]
    raw_base = raw["base_sha"]
    if is_non_repo:
        if raw_repo is not None:
            raise ExecLocalError(f"non-repo node_type {node_type!r} must have target_repo_key=None", code="contradictory_repo_key")
        if raw_base is not None:
            raise ExecLocalError(f"non-repo node_type {node_type!r} must have base_sha=None", code="contradictory_base_sha")
        target_repo_key = None
        base_sha = None
    else:
        if (
            not _is_canonical_str(raw_repo)
            or ".." in raw_repo
            or not _REPO_KEY_RE.match(raw_repo)
            or _contains_sensitive_ledger_value(raw_repo)
        ):
            raise ExecLocalError(f"invalid target_repo_key: {raw_repo!r}", code="invalid_target_repo_key")
        if not _is_canonical_str(raw_base) or not _HEX40_RE.match(raw_base):
            raise ExecLocalError(f"missing or non-canonical base_sha: {raw_base!r}", code="invalid_base_sha")
        target_repo_key = raw_repo
        base_sha = raw_base

    raw_owned = raw["owned_files"]
    if not isinstance(raw_owned, (list, tuple)):
        raise ExecLocalError("owned_files must be a list or tuple", code="invalid_owned_files")
    owned_files = tuple(_validate_owned_file_entry(item) for item in raw_owned)
    if node_type == "implement" and not owned_files:
        raise ExecLocalError("implement node requires non-empty owned_files", code="empty_owned_files")
    if node_type != "implement" and owned_files:
        raise ExecLocalError(f"node_type {node_type!r} requires empty owned_files", code="readonly_owned_files_non_empty")

    spec_text = raw["spec_text"]
    if (
        not isinstance(spec_text, str)
        or not spec_text
        or spec_text != spec_text.strip()
        or "\x00" in spec_text
    ):
        raise ExecLocalError("spec_text must be a canonical non-empty string without outer padding", code="invalid_spec_text")
    if _contains_secret_shape(spec_text):
        raise ExecLocalError("spec_text must not contain credentials or secret tokens", code="secret_in_spec_text")

    # Kept byte for byte: an empty or padded task text is still the complete text.
    review_task_text = raw.get("review_task_text")
    if review_task_text is not None:
        if node_type != "review" or not isinstance(review_task_text, str) or "\x00" in review_task_text:
            raise ExecLocalError("review_task_text must be a string on a review node", code="invalid_review_task_text")
        if _contains_secret_shape(review_task_text):
            raise ExecLocalError("review_task_text must not contain credentials or secret tokens", code="secret_in_spec_text")

    fence = raw.get("fence")
    if fence is not None and (not _is_strict_int(fence) or fence < 1):
        raise ExecLocalError("fence must be a positive integer >= 1", code="invalid_fence")

    risk = raw.get("risk")
    if risk is not None and (not _is_canonical_str(risk) or risk not in VALID_RISKS):
        raise ExecLocalError(f"invalid risk: {risk!r}", code="invalid_risk")

    tip_sha = raw.get("tip_sha")
    if tip_sha is not None:
        if node_type != "review":
            raise ExecLocalError("tip_sha is only valid for review nodes", code="contradictory_tip_sha")
        if not _is_canonical_str(tip_sha) or not _HEX40_RE.match(tip_sha):
            raise ExecLocalError(f"invalid tip_sha: {tip_sha!r}", code="invalid_tip_sha")

    diff_sha256 = raw.get("diff_sha256")
    if diff_sha256 is not None:
        if node_type != "review":
            raise ExecLocalError("diff_sha256 is only valid for review nodes", code="contradictory_diff_sha256")
        if not _is_canonical_str(diff_sha256) or not _HEX64_RE.match(diff_sha256):
            raise ExecLocalError(f"invalid diff_sha256: {diff_sha256!r}", code="invalid_diff_sha256")

    submit_point = raw.get("submit_point")
    if submit_point is not None and not _is_canonical_str(submit_point):
        raise ExecLocalError("submit_point must be a canonical string", code="invalid_submit_point")

    branch = raw.get("branch")
    if branch is not None:
        if not _is_valid_branch_name(branch) or _contains_sensitive_ledger_value(branch):
            raise ExecLocalError(f"invalid branch: {branch!r}", code="invalid_branch")

    rules_digest = raw.get("rules_digest")
    if rules_digest is not None:
        if is_non_repo:
            raise ExecLocalError("rules_digest is not valid for non-repo nodes", code="invalid_rules_digest")
        if not _is_canonical_str(rules_digest) or not _HEX64_RE.match(rules_digest):
            raise ExecLocalError(f"invalid rules_digest: {rules_digest!r}", code=rule_bundle.RULES_MISMATCH_REASON)

    return DispatchRecord(
        node_id=node_id, task_id=task_id, attempt_id=attempt_id, lane=lane, agent=agent, model=model,
        effort=effort, account_handle=account_handle, target_repo_key=target_repo_key, base_sha=base_sha,
        owned_files=owned_files, spec_text=spec_text, node_type=node_type, family=family, fence=fence,
        risk=risk, tip_sha=tip_sha, diff_sha256=diff_sha256, submit_point=submit_point, branch=branch,
        launch_model=launch_model, rules_digest=rules_digest, review_task_text=review_task_text,
    )


def _parse_lanes_config_doc(doc: Mapping[str, Any]) -> Dict[str, LaneConfig]:
    if not isinstance(doc, Mapping):
        raise ExecLocalError("lanes config must be a mapping", code="invalid_lanes_config")
    raw_lanes = doc.get("lanes")
    if not isinstance(raw_lanes, list) or not raw_lanes:
        raise ExecLocalError("lanes config must contain a non-empty 'lanes' list", code="invalid_lanes_config")

    result: Dict[str, LaneConfig] = {}
    for entry in raw_lanes:
        if not isinstance(entry, Mapping):
            raise ExecLocalError("each lane entry must be a mapping", code="invalid_lanes_config")
        lane_id = entry.get("id")
        if not _is_canonical_str(lane_id):
            raise ExecLocalError("lane entry missing canonical id", code="invalid_lanes_config")
        if lane_id in result:
            raise ExecLocalError(f"duplicate lane id in lanes config: {lane_id!r}", code="invalid_lanes_config")

        placement = entry.get("placement")
        status = entry.get("status")
        entry_cmd = entry.get("entry")
        submit_point = entry.get("submit_point")

        if not _is_canonical_str(placement) or not _is_canonical_str(status):
            raise ExecLocalError(f"lane {lane_id!r} missing canonical placement/status", code="invalid_lanes_config")

        # Non-live lanes (e.g. forbidden) may legitimately carry null entry/submit_point.
        clean_entry = entry_cmd if _is_canonical_str(entry_cmd) else ""
        clean_submit_point = submit_point if _is_canonical_str(submit_point) else ""
        if status == "live" and (not clean_entry or not clean_submit_point):
            raise ExecLocalError( f"live lane {lane_id!r} must declare canonical entry and submit_point", code="invalid_lanes_config", )

        raw_rcodes = entry.get("reject_codes", [])
        if raw_rcodes is None:
            raw_rcodes = []
        if not isinstance(raw_rcodes, list):
            raise ExecLocalError(f"lane {lane_id!r} reject_codes must be a list", code="invalid_lanes_config")
        reject_codes: List[Union[int, str]] = []
        for item in raw_rcodes:
            if _is_strict_int(item):
                if item == 0:
                    raise ExecLocalError("reject_codes must not include exit code 0", code="invalid_lanes_config")
                reject_codes.append(item)
            elif _is_canonical_str(item):
                reject_codes.append(item)
            else:
                raise ExecLocalError( f"lane {lane_id!r} has invalid reject_code {item!r}", code="invalid_lanes_config", )

        def _lane_opt(key, ok):
            raw = entry.get(key)
            if raw is None:
                return None
            if not ok(raw):
                raise ExecLocalError(f"lane {lane_id!r} has invalid {key} {raw!r}", code="invalid_lanes_config")
            return raw

        lane_agent = _lane_opt("agent", lambda raw: _is_canonical_str(raw) and (
            raw in VALID_AGENTS or _is_valid_vm_agent_lane(raw, lane_id, placement)))
        lane_account_lane = _lane_opt("account_lane", _is_canonical_str)
        lane_orca_agent = _lane_opt("orca_agent", orca_probe.is_valid_orca_agent)
        lane_key = _lane_opt("key", _is_canonical_str)
        lane_launch_model = _lane_opt("launch_model", _is_canonical_str)
        raw_timeout_s = _lane_opt("timeout_s", _is_valid_timeout_s)
        lane_timeout_s = None if raw_timeout_s is None else float(raw_timeout_s)

        result[lane_id] = LaneConfig(
            lane_id=lane_id,
            placement=placement,
            status=status,
            entry=clean_entry,
            submit_point=clean_submit_point,
            reject_codes=tuple(reject_codes),
            agent=lane_agent,
            orca_agent=lane_orca_agent,
            timeout_s=lane_timeout_s,
            account_lane=lane_account_lane,
            key=lane_key,
            launch_model=lane_launch_model,
        )
    return result


def _is_valid_dispatch_id(raw: Any) -> bool:
    return orca_probe.is_valid_dispatch_id(raw) and not _contains_sensitive_ledger_value(raw)

__all__ = [n for n in globals() if not n.startswith("__")]
