from __future__ import annotations
import errno
import shutil
from types import MappingProxyType
from workro.exec_local_validate import *
from workro import host_reservations

# ---------- Config Loading (WORKRO_CONFIG_DIR) ----------

def _read_regular_json(path: Path, *, missing_code: str, invalid_code: str) -> Dict[str, Any]:
    try:
        return read_config_object(path)
    except ConfigFileError as exc:
        if exc.kind == "config_dir_invalid":
            code = exc.kind
        else:
            code = missing_code if exc.kind == "missing" else invalid_code
        raise ExecLocalError(str(exc), code=code) from exc


def _validate_abs_config_path(raw: Any, field: str, code: str) -> str:
    if not _is_canonical_str(raw) or not os.path.isabs(raw):
        raise ExecLocalError(f"{field} must be a canonical absolute path", code=code)
    return raw


def _config_mapping(doc: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    raw = doc.get(key, {})
    if not isinstance(raw, Mapping):
        raise ExecLocalError(f"exec config {key!r} must be a mapping", code="invalid_exec_config")
    return raw


def _require_repo_key(key: Any, where: str) -> None:
    if not _is_canonical_str(key) or ".." in key or not _REPO_KEY_RE.match(key):
        raise ExecLocalError(f"invalid repo key in {where}: {key!r}", code="invalid_exec_config")


def _parse_remote_worktrees(raw: Any, valid_selector: Callable[[Any], bool]) -> Dict[str, str]:
    if not isinstance(raw, dict):
        raise ExecLocalError("remote worktree selectors must be a mapping", code="invalid_remote_worktree")
    for repo, selector in raw.items():
        _require_repo_key(repo, "remote worktree selectors")
        if not valid_selector(selector):
            raise ExecLocalError("invalid remote worktree selector", code="invalid_remote_worktree")
    return dict(raw)


def _parse_local_exec_config_doc(doc: Mapping[str, Any]) -> LocalExecConfig:
    if not isinstance(doc, Mapping):
        raise ExecLocalError("local exec config must be a mapping", code="invalid_exec_config")

    repos: Dict[str, str] = {}
    for key, path_val in _config_mapping(doc, "repos").items():
        _require_repo_key(key, "exec config")
        repos[key] = _validate_abs_config_path(path_val, f"repos[{key!r}]", "invalid_exec_config")

    raw_entries = _config_mapping(doc, "entries")
    non_repo_raw = raw_entries.get("local_non_repo")
    non_repo_entry = (
        _validate_abs_config_path(non_repo_raw, "entries.local_non_repo", "invalid_non_repo_entry_path")
        if non_repo_raw is not None else None
    )
    orca_raw = raw_entries.get("orca_cmd")
    if orca_raw is None:
        orca_cmd = (os.environ.get("ORCA_CLI_COMMAND") or "").strip() or "orca"
    elif not _is_canonical_str(orca_raw):
        raise ExecLocalError("entries.orca_cmd must be a canonical string", code="invalid_exec_config")
    else:
        orca_cmd = orca_raw
    git_raw = raw_entries.get("git_cmd")
    if git_raw is None:
        git_cmd = "git"
    elif not _is_canonical_str(git_raw):
        raise ExecLocalError("entries.git_cmd must be a canonical string", code="invalid_exec_config")
    else:
        git_cmd = git_raw
    cap_raw = raw_entries.get("capacity_script")
    capacity_script = (
        _validate_abs_config_path(cap_raw, "entries.capacity_script", "invalid_exec_config")
        if cap_raw is not None else None
    )

    repo_selectors: Dict[str, str] = {}
    for key, sel_val in _config_mapping(doc, "repo_selectors").items():
        _require_repo_key(key, "repo_selectors")
        if not orca_probe.is_valid_repo_selector(sel_val):
            raise ExecLocalError( f"repo_selectors[{key!r}] must use Orca id:<project_id> format: {sel_val!r}", code="invalid_exec_config", )
        repo_selectors[key] = sel_val

    worktree_selectors: Dict[str, str] = {}
    for key, wt_val in _config_mapping(doc, "worktree_selectors").items():
        _require_repo_key(key, "worktree_selectors")
        if not _is_canonical_str(wt_val) or wt_val not in orca_probe.VALID_WORKTREE_MODES:
            raise ExecLocalError( f"worktree_selectors[{key!r}] must be one of {sorted(orca_probe.VALID_WORKTREE_MODES)}", code="invalid_exec_config", )
        worktree_selectors[key] = wt_val

    agents: Dict[str, str] = {}
    for agent_key, orca_agent_val in _config_mapping(doc, "agents").items():
        if not _is_canonical_str(agent_key) or agent_key not in VALID_AGENTS:
            raise ExecLocalError(f"invalid agent key in exec config: {agent_key!r}", code="invalid_exec_config")
        if not orca_probe.is_valid_orca_agent(orca_agent_val):
            raise ExecLocalError(f"invalid Orca agent id for {agent_key!r}: {orca_agent_val!r}", code="invalid_exec_config")
        agents[agent_key] = orca_agent_val

    repo_push_urls: Dict[str, str] = {}
    for key, url_val in _config_mapping(doc, "repo_push_urls").items():
        _require_repo_key(key, "repo_push_urls")
        if not _is_valid_push_url(url_val):
            raise ExecLocalError(f"invalid push URL for {key!r} in repo_push_urls", code="invalid_exec_config")
        repo_push_urls[key] = url_val

    push_credential: Optional[PushCredential] = None
    if "push_credential" in doc:
        push_credential, cred_err = parse_push_credential(doc["push_credential"], forbidden_roots=tuple(repos.values()))
        if cred_err is not None or push_credential is None:
            raise ExecLocalError(f"invalid push_credential in local-exec.json: {cred_err}", code="invalid_exec_config")

    return LocalExecConfig(
        repos=repos, non_repo_entry=non_repo_entry, orca_cmd=orca_cmd, git_cmd=git_cmd,
        capacity_script=capacity_script, repo_selectors=repo_selectors, worktree_selectors=worktree_selectors,
        agents=agents, repo_push_urls=repo_push_urls, push_credential=push_credential,
    )


def load_local_exec_config(
    config_dir: Optional[Union[str, Path]] = None,
    *,
    config_path: Optional[Union[str, Path]] = None,
) -> LocalExecConfig:
    """Load local repo paths and external entry scripts from WORKRO_CONFIG_DIR/local-exec.json."""
    if config_path is not None:
        path = Path(config_path)
    else:
        base = resolve_config_dir(config_dir)
        path = base / "local-exec.json"
    doc = _read_regular_json(path, missing_code="missing_exec_config", invalid_code="invalid_exec_config")
    return _parse_local_exec_config_doc(doc)


def prepare_local_base(repo, base, state_dir, runner):
    """Make origin-only commits available to both checkout and clean-repo rule checks."""
    from . import accept, cursor_cloud

    if not base or accept._normalize_git_sha(base) != base:
        return None
    try:
        cfg = load_local_exec_config()
    except ExecLocalError as exc:
        return exc.code
    source, url = cfg.repos.get(repo), cfg.repo_push_urls.get(repo)
    if not source or not url or not os.path.isdir(source):
        return None

    def git(directory, *args, env=None):
        result, error = accept._invoke_runner(runner, [cfg.git_cmd, "-C", str(directory), "-c", "protocol.ext.allow=never",
            "-c", f"core.hooksPath={os.devnull}", *args], env=env or accept._clean_git_env(), timeout=15)
        return result.stdout.strip() if not error and result.returncode == 0 else None

    checkout, _, _ = accept.resolve_worktree_git_source(Path(source))
    if checkout and checkout.head_sha == base:
        return None
    clean, home, error, _ = accept._ensure_and_fetch_clean_repo(Path(source), state_dir=state_dir, runner=runner,
        snapshot_roots=[], git_cmd=cfg.git_cmd, include_source_head=accept._source_head_is_resolvable(Path(source)))
    if error or not clean or not home:
        return "base_commit_unverified"
    if accept._verify_tip_in_clean_repo(clean, base, clean_home=home, runner=runner, git_cmd=cfg.git_cmd)[0]:
        options, env, error = cursor_cloud._remote_git_opts(url, cfg.push_credential, home, state_dir, tuple(cfg.repos.values()) + (state_dir,))
        if error:
            return error
        if git(clean, *options, "fetch", "--no-tags", "--prune", "--", url,
               "+refs/heads/*:refs/remotes/origin/*", env=env) is None:
            return "base_commit_unverified"
        if not git(clean, "for-each-ref", "--contains", base, "--count=1", "refs/remotes/origin"):
            return "base_commit_not_found"
    if git(source, "rev-parse", "--verify", f"{base}^{{commit}}") != base:
        if git(source, "fetch", "--no-tags", "--no-auto-maintenance", "--no-write-fetch-head", "--no-recurse-submodules", "--", str(clean), base) is None:
            return "base_commit_unverified"
    return None


def load_lanes_config(
    config_dir: Optional[Union[str, Path]] = None,
    *,
    lanes_path: Optional[Union[str, Path]] = None,
) -> Dict[str, LaneConfig]:
    """Load trusted lanes from an explicit path or the operator config directory."""
    path = Path(lanes_path) if lanes_path is not None else resolve_config_dir(config_dir) / "lanes.json"
    doc = _read_regular_json(path, missing_code="missing_lanes_config", invalid_code="invalid_lanes_config")
    return _parse_lanes_config_doc(doc)


def _resolve_trusted_lane(
    dispatch: DispatchRecord,
    lanes_map: Mapping[str, LaneConfig],
) -> LaneConfig:
    lane_cfg = lanes_map.get(dispatch.lane)
    if lane_cfg is None:
        raise ExecLocalError(f"lane {dispatch.lane!r} missing from trusted lanes config", code="lane_not_configured")
    if lane_cfg.placement != "local":
        raise ExecLocalError( f"trusted lane {dispatch.lane!r} placement is {lane_cfg.placement!r}, not 'local'", code="lane_not_local", )
    if lane_cfg.status != "live":
        raise ExecLocalError( f"trusted lane {dispatch.lane!r} status is {lane_cfg.status!r}, not 'live'", code="lane_not_live", )
    if not _is_canonical_str(lane_cfg.submit_point):
        raise ExecLocalError( f"trusted lane {dispatch.lane!r} missing submit_point", code="missing_submit_point", )
    if dispatch.submit_point is not None and dispatch.submit_point != lane_cfg.submit_point:
        raise ExecLocalError( f"dispatch submit_point {dispatch.submit_point!r} contradicts trusted lane {lane_cfg.submit_point!r}", code="contradictory_submit_point", )
    for item in lane_cfg.reject_codes:
        if not ((_is_strict_int(item) and item != 0) or _is_canonical_str(item)):
            raise ExecLocalError( f"trusted lane {dispatch.lane!r} has invalid reject_code {item!r}", code="invalid_lanes_config", )
    if lane_cfg.agent is not None and lane_cfg.agent != dispatch.agent:
        raise ExecLocalError( f"dispatch agent {dispatch.agent!r} contradicts trusted lane agent {lane_cfg.agent!r}", code="contradictory_lane_agent", )
    if lane_cfg.orca_agent is not None and not orca_probe.is_valid_orca_agent(lane_cfg.orca_agent):
        raise ExecLocalError( f"trusted lane {dispatch.lane!r} has invalid orca_agent {lane_cfg.orca_agent!r}", code="invalid_lanes_config", )
    if lane_cfg.key == "oauth" and lane_cfg.orca_agent is not None and lane_cfg.orca_agent != "codex":
        raise ExecLocalError( f"trusted OAuth lane {dispatch.lane!r} conflicts with orca_agent {lane_cfg.orca_agent!r}", code="invalid_lanes_config", )
    if lane_cfg.timeout_s is not None and not _is_valid_timeout_s(lane_cfg.timeout_s):
        raise ExecLocalError( f"trusted lane {dispatch.lane!r} has invalid timeout_s {lane_cfg.timeout_s!r}", code="invalid_lanes_config", )
    return lane_cfg


def _resolve_orca_agent(dispatch: DispatchRecord, lane_cfg: LaneConfig, cfg: LocalExecConfig) -> str:
    """Resolve Orca --agent id strictly from lane registry, exec config, or valid identity."""
    candidate = lane_cfg.orca_agent
    if candidate is None:
        candidate = cfg.agents.get(dispatch.agent)
    if candidate is None and orca_probe.is_valid_orca_agent(dispatch.agent):
        candidate = dispatch.agent
    if not orca_probe.is_valid_orca_agent(candidate):
        raise ExecLocalError( f"no valid Orca agent configured for {dispatch.agent!r} on lane {lane_cfg.lane_id!r}", code="agent_unconfigured", )
    if lane_cfg.key == "oauth" and candidate != "codex":
        raise ExecLocalError( f"OAuth lane {lane_cfg.lane_id!r} cannot run non-codex orca_agent {candidate!r}", code="invalid_lanes_config", )
    assert candidate is not None
    return candidate


def _is_trusted_executable(exe: str) -> bool:
    """Return True iff exe is a clean absolute path or a bare command name (no relative paths)."""
    if not _is_canonical_str(exe) or "\\" in exe:
        return False
    if os.path.isabs(exe):
        if exe.endswith("/"):
            return False
        parts = exe.split("/")
        return all(p not in (".", "..") for p in parts)
    if "/" in exe:
        return False
    return bool(_BARE_CMD_RE.match(exe))


def _verify_entry_binding(cmd_prefix: Sequence[str], lane_cfg: LaneConfig) -> None:
    """Bind the invoked command prefix strictly to the trusted lane's declared entry."""
    if not cmd_prefix or not _is_canonical_str(cmd_prefix[0]) or not _is_canonical_str(lane_cfg.entry):
        raise ExecLocalError("invalid command or trusted lane entry", code="entry_binding_mismatch")

    if cmd_prefix[0] == lane_cfg.entry:
        declared_exe = lane_cfg.entry
    else:
        entry_tokens = lane_cfg.entry.split()
        if (
            len(entry_tokens) > 1
            and cmd_prefix[0] == entry_tokens[0]
            and list(cmd_prefix[: len(entry_tokens)]) == entry_tokens
        ):
            declared_exe = entry_tokens[0]
        else:
            raise ExecLocalError( f"runner argv[0] {cmd_prefix[0]!r} does not match trusted lane entry {lane_cfg.entry!r}", code="entry_binding_mismatch", )

    if not _is_trusted_executable(declared_exe) or not _is_trusted_executable(cmd_prefix[0]):
        raise ExecLocalError( f"trusted lane entry executable {declared_exe!r} must be an absolute path or bare command name", code="untrusted_lane_entry", )


def _event_matches_task(ev: Mapping[str, Any], dispatch: DispatchRecord) -> bool:
    graph = ev.get("graph")
    feature = ev.get("feature")
    if graph is not None or feature is not None:
        return graph == dispatch.task_id or feature == dispatch.task_id
    return ev.get("node") == dispatch.node_id


def _is_valid_ledger_timestamp(val: Any) -> bool:
    if isinstance(val, str):
        return _is_canonical_str(val)
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val >= 0


def _is_bound_terminal_receipt(
    ev: Mapping[str, Any],
    pending_submit: Mapping[str, Any],
    task_id: str,
) -> bool:
    """Return True iff ev is a complete, terminal receipt strictly bound to pending_submit."""
    if ev.get("type") != "receipt":
        return False

    state = ev.get("state")
    status = ev.get("status")
    if is_unconfirmed_writer_receipt(ev, {**pending_submit, "placement": pending_submit["lane"]}):
        return False
    if is_needs_human_receipt(ev):
        state = status = "failed"
    if state == "before_submit_point" or status in ("before_submit_point", "backpressure"):
        return False
    if status not in ("completed", "failed") or state != status:
        return False

    exit_code = ev.get("exit_code")
    if not _is_strict_int(exit_code):
        return False
    if (status == "completed" and exit_code != 0) or (status == "failed" and exit_code == 0):
        return False

    # Required schema fields must all be present and valid.
    if not (
        _is_canonical_str(ev.get("node"))
        and ev.get("node") == pending_submit["node"]
        and ev.get("graph") == task_id
        and ev.get("feature") == task_id
        and _is_strict_int(ev.get("attempt"))
        and ev.get("attempt") >= 1
        and ev.get("attempt") == pending_submit["attempt"]
        and _is_canonical_str(ev.get("placement"))
        and ev.get("placement") == pending_submit["lane"]
        and _is_canonical_str(ev.get("node_type"))
        and ev.get("node_type") == pending_submit["node_type"]
        and (ev.get("agent") in VALID_AGENTS or _is_valid_vm_agent_lane(
            ev.get("agent"), ev.get("lane"), ev.get("placement")))
        and _is_canonical_str(ev.get("model"))
        and ev["model"].lower() not in FORBIDDEN_MODELS
        and ev.get("effort") in VALID_EFFORTS
        and _is_canonical_str(ev.get("account"))
        and ev["account"].lower() != "unknown"
        and bool(_HANDLE_RE.match(ev["account"]))
        and ev.get("family") in VALID_FAMILIES
        and _is_valid_ledger_timestamp(ev.get("timestamp"))
    ):
        return False

    # Bind to the exact dispatch_id (sample_ref) recorded by the submit event.
    sub_dispatch_id = pending_submit["dispatch_id"]
    rec_dispatch_id = ev.get("sample_ref")
    if (
        pending_submit.get("node_type") == "implement"
        or pending_submit["lane"] == LANE_IMPLEMENT
        or sub_dispatch_id is not None
    ):
        if not _is_valid_dispatch_id(sub_dispatch_id) or rec_dispatch_id != sub_dispatch_id:
            return False
    elif rec_dispatch_id is not None:
        return False

    # Bind optional provenance fields when present on the submit event.
    for opt_key in ("fence", "repo", "sha"):
        if pending_submit[opt_key] is not None and ev.get(opt_key) != pending_submit[opt_key]:
            return False

    return _matches_pending_lane_and_agent(ev, pending_submit, is_receipt=True)


def _entry_binding_tag(entry: str) -> str:
    digest = hashlib.sha256(entry.encode("utf-8")).hexdigest()[:16]
    return f"write_ahead_entry:{digest}"


def _is_write_ahead_claim(ev: Mapping[str, Any]) -> bool:
    reason = ev.get("reason")
    return (
        ev.get("type") == "claim"
        and ev.get("state") == "write_ahead"
        and ev.get("status") == "write_ahead"
        and isinstance(reason, str)
        and reason.startswith("write_ahead_entry:")
    )


def _matches_pending_submit_identity(ev: Mapping[str, Any], pending_submit: Mapping[str, Any]) -> bool:
    if ev.get("node") != pending_submit["node"]:
        return False
    if pending_submit["attempt"] is not None and ev.get("attempt") != pending_submit["attempt"]:
        return False
    if pending_submit["fence"] is not None and ev.get("fence") != pending_submit["fence"]:
        return False
    sub_did = pending_submit["dispatch_id"]
    return bool(_is_valid_dispatch_id(sub_did) and ev.get("sample_ref") == sub_did)


def _matches_pending_lane_and_agent(
    ev: Mapping[str, Any],
    pending_submit: Mapping[str, Any],
    *,
    is_receipt: bool,
    allow_override_omit: bool = False,
) -> bool:
    submitted_lane = pending_submit.get("submitted_lane")
    submitted_agent = pending_submit.get("submitted_agent")
    submitted_family = pending_submit.get("submitted_family")
    ev_lane = ev.get("lane")
    ev_agent = ev.get("agent")
    ev_family = ev.get("family")
    ev_placement = ev.get("placement")
    pending_placement = pending_submit.get("lane")

    is_vm = (
        (type(submitted_lane) is str and submitted_lane in _VM_AGENT_LANE_PLACEMENTS)
        or (type(ev_lane) is str and ev_lane in _VM_AGENT_LANE_PLACEMENTS)
        or submitted_agent == "vm"
        or ev_agent == "vm"
    )
    is_override = allow_override_omit and ev.get("status") == "operator_override"

    if is_vm and not is_override:
        if not _is_canonical_str(ev_placement) or ev_placement != pending_placement:
            return False
    elif ev_placement is not None:
        if ev_placement != pending_placement:
            return False

    if is_override:
        if submitted_lane is not None and ev_lane is not None and ev_lane != submitted_lane:
            return False
        return True

    if is_vm:
        if not _is_canonical_str(ev_lane):
            return False
        if submitted_lane is not None or ev_agent == "vm" or ev_lane == "deepseek-vm":
            if not _is_canonical_str(submitted_lane) or ev_lane != submitted_lane:
                return False
        return _is_valid_vm_event_agent(
            ev_lane,
            ev_placement,
            ev_agent,
            ev_family,
            submitted_agent=submitted_agent,
            submitted_family=submitted_family,
            is_receipt=is_receipt,
        )

    if submitted_lane is not None and ev_lane is not None and ev_lane != submitted_lane:
        return False
    return True


def _is_bound_failed_receipt_for_release(ev: Mapping[str, Any], pending_submit: Mapping[str, Any]) -> bool:
    """True when ev is a bound failed receipt for pending_submit awaiting confirmed worker_release."""
    if ev.get("type") != "receipt" or ev.get("status") != "failed":
        return False
    if not _matches_pending_submit_identity(ev, pending_submit):
        return False
    return _matches_pending_lane_and_agent(ev, pending_submit, is_receipt=True)


def _is_bound_worker_release(ev: Mapping[str, Any], pending_submit: Mapping[str, Any]) -> bool:
    """True when ev is a confirmed worker_release (or operator override) settling a failed submitted attempt."""
    if ev.get("type") != "worker_release" or ev.get("status") not in ("released", "stopped_and_released", "operator_override"):
        return False
    if not pending_submit.get("failed_receipt_seen"):
        return False
    if not _matches_pending_submit_identity(ev, pending_submit):
        return False
    return _matches_pending_lane_and_agent(ev, pending_submit, is_receipt=False, allow_override_omit=True)


def _count_ledger_submitted_unsettled(ledger: Ledger) -> Optional[int]:
    """Count ledger-wide submitted-but-not-settled attempts (submits + unknown_submitted)."""
    try:
        events = ledger.read_events()
    except (LedgerError, OSError):
        return None

    pending_submits: List[Dict[str, Any]] = []
    unsettled_unknown = 0
    for ev in events:
        if not isinstance(ev, Mapping):
            return None
        ev_type = ev.get("type")
        if not isinstance(ev_type, str) or ev_type not in EVENT_TYPES:
            return None
        if ev_type == "unknown_submitted":
            unsettled_unknown += 1
            continue
        if ev_type == "submit":
            task_id = ev.get("graph") if isinstance(ev.get("graph"), str) else ev.get("feature")
            if not isinstance(task_id, str):
                continue
            pending_submits.append({
                "node": ev.get("node"),
                "attempt": ev.get("attempt"),
                "lane": ev.get("placement"),
                "submitted_lane": ev.get("lane"),
                "submitted_agent": ev.get("agent"),
                "submitted_family": ev.get("family"),
                "dispatch_id": ev.get("sample_ref"),
                "node_type": ev.get("node_type"),
                "fence": ev.get("fence"),
                "repo": ev.get("repo"),
                "sha": ev.get("sha"),
                "task_id": task_id,
                "failed_receipt_seen": False,
            })
            continue
        if ev_type == "worker_release":
            for idx, sub in enumerate(pending_submits):
                if _is_bound_worker_release(ev, sub):
                    pending_submits.pop(idx)
                    break
            continue
        if ev_type != "receipt":
            continue
        task_id = ev.get("graph") if isinstance(ev.get("graph"), str) else ev.get("feature")
        if not isinstance(task_id, str):
            continue
        for idx, sub in enumerate(pending_submits):
            if sub["task_id"] == task_id and _is_bound_terminal_receipt(ev, sub, task_id):
                pending_submits.pop(idx)
                break
            if sub["task_id"] == task_id and _is_bound_failed_receipt_for_release(ev, sub):
                sub["failed_receipt_seen"] = True
                break

    return unsettled_unknown + len(pending_submits)


def _pop_matching_claim(pending_claims: List[Dict[str, Any]], matched: Mapping[str, Any]) -> None:
    for cidx, cl in enumerate(pending_claims):
        if (
            cl["node"] == matched["node"]
            and cl["attempt"] == matched["attempt"]
            and cl["lane"] == matched["lane"]
        ):
            pending_claims.pop(cidx)
            break


def _check_ledger_dispatch_allowed(ledger: Ledger, dispatch: DispatchRecord) -> Optional[str]:
    """Block dispatch on an unreadable ledger, an in-flight cloud file or a pending ledger attempt."""
    from workro import cursor_cloud

    try:
        events = ledger.read_events()
    except (LedgerError, OSError):
        return "ledger_unreadable"

    if not all(isinstance(ev, Mapping) for ev in events):
        return "ledger_unreadable"
    if cursor_cloud.has_inflight_claim(ledger.state_dir, dispatch.task_id, dispatch.node_id):
        return "prior_attempt_pending_claim"
    pending_claims: List[Dict[str, Any]] = []
    pending_submits: List[Dict[str, Any]] = []
    for _, ev in host_reservations.replay_activity(events):
        ev_type = ev.get("type")
        if not isinstance(ev_type, str) or ev_type not in EVENT_TYPES:
            return "ledger_unreadable"
        if not _event_matches_task(ev, dispatch):
            continue
        if ev_type == "unknown_submitted":
            return "prior_attempt_unknown_submitted"
        if _is_write_ahead_claim(ev):
            pending_claims.append({
                "node": ev.get("node"),
                "attempt": ev.get("attempt"),
                "lane": ev.get("placement"),
                "fence": ev.get("fence"),
            })
        elif ev_type == "submit":
            pending_submits.append({
                "node": ev.get("node"),
                "attempt": ev.get("attempt"),
                "lane": ev.get("placement"),
                "submitted_lane": ev.get("lane"),
                "submitted_agent": ev.get("agent"),
                "submitted_family": ev.get("family"),
                "dispatch_id": ev.get("sample_ref"),
                "node_type": ev.get("node_type"),
                "fence": ev.get("fence"),
                "repo": ev.get("repo"),
                "sha": ev.get("sha"),
                "failed_receipt_seen": False,
            })
        elif ev_type == "worker_release":
            for idx, sub in enumerate(pending_submits):
                if _is_bound_worker_release(ev, sub):
                    matched = pending_submits.pop(idx)
                    _pop_matching_claim(pending_claims, matched)
                    break
        elif ev_type == "receipt":
            if ev.get("state") == "before_submit_point" and ev.get("status") == "submit_not_started":
                pending_claims = [claim for claim in pending_claims if (claim["node"], claim["attempt"], claim["lane"], claim["fence"]) != (ev.get("node"), ev.get("attempt"), ev.get("placement"), ev.get("fence"))]
                continue
            for idx, sub in enumerate(pending_submits):
                if _is_bound_terminal_receipt(ev, sub, dispatch.task_id):
                    matched = pending_submits.pop(idx)
                    _pop_matching_claim(pending_claims, matched)
                    break
                if _is_bound_failed_receipt_for_release(ev, sub):
                    sub["failed_receipt_seen"] = True
                    break

    if pending_submits:
        return "prior_attempt_pending_submit"
    if pending_claims:
        return "prior_attempt_pending_claim"
    return None


# ---------- Codex Cloud Config (remote_dispatch_by_lane["codex-cloud"]) ----------

CODEX_CLOUD_DEFAULT_LANE = "codex-cloud"
CODEX_CLOUD_DEFAULT_BIN = "codex"
CODEX_CLOUD_DEFAULT_WAIT_TIMEOUT_S = 5400.0
CODEX_CLOUD_DEFAULT_IDENTITY_NAME = "Workro"
CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL = "@".join(("noreply", "users.noreply.github.com"))
_CODEX_CLOUD_ENV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CODEX_CLOUD_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CODEX_CLOUD_IDENTITY_KEYS: FrozenSet[str] = frozenset({"name", "email"})
_CODEX_CLOUD_IDENTITY_NAME_BANNED: FrozenSet[str] = frozenset({
    "<", ">", '"', "'", "`", "$", "\\", ";", "|", "&", "(", ")", "{", "}", "[", "]", "*", "?", "~", "!", "#",
    "\n", "\r", "\x00",
})
_CODEX_CLOUD_IDENTITY_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
CODEX_CLOUD_ONLY_KEYS: FrozenSet[str] = frozenset({
    "codex_bin",
    "env_id",
    "env_id_by_repo",
    "codex_homes",
    "account_homes",
    "accounts_root",
    "account_ids",
})
CODEX_CLOUD_LANE_KEYS: FrozenSet[str] = frozenset({
    "codex_bin",
    "worktree",
    "worktree_by_repo",
    "env_id",
    "env_id_by_repo",
    "codex_homes",
    "account_homes",
    "accounts_root",
    "account_ids",
    "wait_timeout_s",
    "base",
    "worker_identity",
})


@dataclass(frozen=True)
class CodexCloudConfig:
    codex_bin: str
    worktree: Optional[str]
    env_id: Optional[str]
    codex_homes: Tuple[str, ...]
    account_homes: Mapping[str, str]
    wait_timeout_s: float = CODEX_CLOUD_DEFAULT_WAIT_TIMEOUT_S
    base: Optional[str] = None
    identity_name: str = CODEX_CLOUD_DEFAULT_IDENTITY_NAME
    identity_email: str = CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL


def is_codex_cloud_lane_entry(lane_key: Any, entry: Any) -> bool:
    """True when a remote_dispatch_by_lane entry targets the codex-cloud adapter."""
    return lane_key == CODEX_CLOUD_DEFAULT_LANE or (
        type(entry) is dict and bool(set(entry).intersection(CODEX_CLOUD_ONLY_KEYS))
    )


def _validate_no_symlink_dir(raw: Any, *, check_exists: bool, code: str) -> str:
    """Validate an absolute directory path with no '..' segments and (when checked) no symlink components."""
    if not _is_canonical_str(raw) or "\\" in raw or not os.path.isabs(raw) or _contains_secret_shape(raw):
        raise ExecLocalError(f"invalid directory path for {code}", code=code)
    p = Path(raw)
    if ".." in p.parts:
        raise ExecLocalError(f"parent traversal rejected for {code}", code=code)
    if check_exists:
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            fd = os.open(p.anchor, dir_flags)
        except OSError as exc:
            raise ExecLocalError(f"directory anchor unreadable for {code}", code=code) from exc
        try:
            for component in p.parts[1:]:
                if component in ("", "."):
                    continue
                try:
                    child = os.open(component, dir_flags, dir_fd=fd)
                except OSError as exc:
                    if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                        raise ExecLocalError(f"symlink or non-directory rejected for {code}", code=code) from exc
                    raise ExecLocalError(f"directory missing or unreadable for {code}", code=code) from exc
                os.close(fd)
                fd = child
        finally:
            os.close(fd)
    norm = os.path.normpath(raw)
    if not os.path.isabs(norm) or ".." in Path(norm).parts:
        raise ExecLocalError(f"invalid normalized directory path for {code}", code=code)
    return norm


def _validate_codex_env_id(raw: Any) -> str:
    if (
        not _is_canonical_str(raw)
        or ".." in raw
        or not _CODEX_CLOUD_ENV_ID_RE.fullmatch(raw)
        or _contains_secret_shape(raw)
    ):
        raise ExecLocalError("invalid codex cloud env_id", code="invalid_codex_env_id")
    return raw


def _validate_codex_account_id(raw: Any) -> str:
    if (
        not _is_canonical_str(raw)
        or "/" in raw
        or "\\" in raw
        or ".." in raw
        or not _CODEX_CLOUD_ACCOUNT_ID_RE.fullmatch(raw)
        or not _HANDLE_RE.match(raw)
        or _contains_secret_shape(raw)
    ):
        raise ExecLocalError("invalid codex cloud account id", code="invalid_codex_home")
    return raw


def _validate_codex_worker_identity(raw: Any) -> Tuple[str, str]:
    if type(raw) is not dict or set(raw) != _CODEX_CLOUD_IDENTITY_KEYS:
        raise ExecLocalError("invalid codex-cloud worker_identity", code="invalid_codex_worker_identity")
    name = raw.get("name")
    email = raw.get("email")
    if (
        not _is_canonical_str(name)
        or len(name) > 120
        or any(ch in _CODEX_CLOUD_IDENTITY_NAME_BANNED or ord(ch) < 32 or ord(ch) == 127 for ch in name)
        or _contains_secret_shape(name)
    ):
        raise ExecLocalError("invalid codex-cloud worker_identity name", code="invalid_codex_worker_identity")
    if (
        not _is_canonical_str(email)
        or len(email) > 254
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in email)
        or not _CODEX_CLOUD_IDENTITY_EMAIL_RE.fullmatch(email)
        or _contains_secret_shape(email)
    ):
        raise ExecLocalError("invalid codex-cloud worker_identity email", code="invalid_codex_worker_identity")
    return name, email


def parse_codex_cloud_lane_config(
    entry: Any,
    *,
    repo: Optional[str] = None,
    repos_map: Optional[Mapping[str, str]] = None,
    fallback_worker_identity: Any = None,
    check_exec: bool = False,
    check_dirs: bool = True,
    require_worktree: bool = True,
) -> CodexCloudConfig:
    """Parse and fail-closed validate one remote_dispatch_by_lane['codex-cloud'] entry."""
    if type(entry) is not dict or set(entry).difference(CODEX_CLOUD_LANE_KEYS):
        raise ExecLocalError("invalid codex-cloud lane config", code="invalid_codex_cloud_config")

    raw_bin = entry.get("codex_bin")
    if raw_bin is None:
        codex_bin = CODEX_CLOUD_DEFAULT_BIN
    else:
        if (
            not _is_canonical_str(raw_bin)
            or any(c.isspace() for c in raw_bin)
            or _contains_secret_shape(raw_bin)
            or not _is_trusted_executable(raw_bin)
        ):
            raise ExecLocalError("invalid codex_bin", code="invalid_codex_bin")
        codex_bin = raw_bin
    if check_exec:
        if os.path.isabs(codex_bin):
            if not os.path.isfile(codex_bin) or not os.access(codex_bin, os.X_OK):
                raise ExecLocalError("codex_bin is not executable", code="codex_bin_not_executable")
        elif shutil.which(codex_bin) is None:
            raise ExecLocalError("codex_bin not found on PATH", code="codex_bin_not_executable")

    wt_by_repo: Dict[str, str] = {}
    if "worktree_by_repo" in entry and entry["worktree_by_repo"] is not None:
        raw_wt_map = entry["worktree_by_repo"]
        if type(raw_wt_map) is not dict:
            raise ExecLocalError("worktree_by_repo must be a mapping", code="invalid_codex_worktree")
        for rkey, rpath in raw_wt_map.items():
            _require_repo_key(rkey, "codex-cloud worktree_by_repo")
            wt_by_repo[rkey] = _validate_no_symlink_dir(rpath, check_exists=False, code="invalid_codex_worktree")

    raw_wt = entry.get("worktree")
    base_wt = (
        _validate_no_symlink_dir(raw_wt, check_exists=False, code="invalid_codex_worktree")
        if raw_wt is not None else None
    )
    eff_worktree: Optional[str] = None
    if isinstance(repo, str) and repo in wt_by_repo:
        eff_worktree = wt_by_repo[repo]
    elif base_wt is not None:
        eff_worktree = base_wt
    elif isinstance(repo, str) and isinstance(repos_map, Mapping) and repo in repos_map:
        eff_worktree = repos_map[repo]
    if eff_worktree is None:
        if require_worktree:
            raise ExecLocalError("missing codex-cloud worktree", code="missing_codex_worktree")
    else:
        eff_worktree = _validate_no_symlink_dir(eff_worktree, check_exists=check_dirs, code="invalid_codex_worktree")

    raw_env_id = entry.get("env_id")
    base_env_id = _validate_codex_env_id(raw_env_id) if raw_env_id is not None else None
    env_by_repo: Dict[str, str] = {}
    if "env_id_by_repo" in entry and entry["env_id_by_repo"] is not None:
        raw_env_map = entry["env_id_by_repo"]
        if type(raw_env_map) is not dict:
            raise ExecLocalError("env_id_by_repo must be a mapping", code="invalid_codex_env_id")
        for rkey, eid in raw_env_map.items():
            _require_repo_key(rkey, "codex-cloud env_id_by_repo")
            env_by_repo[rkey] = _validate_codex_env_id(eid)
    eff_env_id = env_by_repo.get(repo, base_env_id) if isinstance(repo, str) else base_env_id

    raw_timeout = entry.get("wait_timeout_s")
    if raw_timeout is None:
        wait_timeout_s = CODEX_CLOUD_DEFAULT_WAIT_TIMEOUT_S
    elif type(raw_timeout) not in (int, float) or not math.isfinite(raw_timeout) or not (0 < raw_timeout <= 86400.0):
        raise ExecLocalError("invalid codex-cloud wait_timeout_s", code="invalid_wait_timeout_s")
    else:
        wait_timeout_s = float(raw_timeout)

    raw_base = entry.get("base")
    eff_base: Optional[str] = None
    if raw_base is not None:
        if (
            not _is_canonical_str(raw_base)
            or ".." in raw_base
            or raw_base.startswith("-")
            or any(c.isspace() for c in raw_base)
            or _contains_secret_shape(raw_base)
        ):
            raise ExecLocalError("invalid codex-cloud base", code="invalid_remote_base")
        eff_base = raw_base

    merged_homes: List[str] = []
    seen_homes: set = set()
    merged_account_homes: Dict[str, str] = {}

    if "codex_homes" in entry and entry["codex_homes"] is not None:
        raw_homes = entry["codex_homes"]
        if type(raw_homes) is not list:
            raise ExecLocalError("codex_homes must be a list", code="invalid_codex_home")
        for item in raw_homes:
            valid_dir = _validate_no_symlink_dir(item, check_exists=check_dirs, code="invalid_codex_home")
            if valid_dir not in seen_homes:
                seen_homes.add(valid_dir)
                merged_homes.append(valid_dir)

    if "account_homes" in entry and entry["account_homes"] is not None:
        raw_ah = entry["account_homes"]
        if type(raw_ah) is not dict:
            raise ExecLocalError("account_homes must be a mapping", code="invalid_codex_home")
        for aid, hpath in raw_ah.items():
            clean_aid = _validate_codex_account_id(aid)
            valid_dir = _validate_no_symlink_dir(hpath, check_exists=check_dirs, code="invalid_codex_home")
            merged_account_homes[clean_aid] = valid_dir

    raw_root = entry.get("accounts_root")
    raw_ids = entry.get("account_ids")
    if (raw_root is None) != (raw_ids is None):
        raise ExecLocalError("accounts_root and account_ids must be set together", code="invalid_codex_home")
    if raw_root is not None and raw_ids is not None:
        valid_root = _validate_no_symlink_dir(raw_root, check_exists=check_dirs, code="invalid_codex_home")
        if type(raw_ids) is not list or not raw_ids:
            raise ExecLocalError("account_ids must be a non-empty list", code="invalid_codex_home")
        root_real = os.path.realpath(valid_root).rstrip(os.sep) + os.sep
        seen_ids: set = set()
        for raw_aid in raw_ids:
            clean_aid = _validate_codex_account_id(raw_aid)
            if clean_aid in seen_ids:
                raise ExecLocalError("duplicate account_id in codex-cloud config", code="invalid_codex_home")
            seen_ids.add(clean_aid)
            child = os.path.join(valid_root, clean_aid)
            valid_child = _validate_no_symlink_dir(child, check_exists=check_dirs, code="invalid_codex_home")
            if check_dirs and not os.path.realpath(valid_child).startswith(root_real):
                raise ExecLocalError("codex account home escapes accounts_root", code="invalid_codex_home")
            merged_account_homes.setdefault(clean_aid, valid_child)
            if valid_child not in seen_homes:
                seen_homes.add(valid_child)
                merged_homes.append(valid_child)

    if not merged_homes and not merged_account_homes:
        raise ExecLocalError("codex-cloud requires at least one validated CODEX_HOME", code="missing_codex_home")

    raw_identity = entry.get("worker_identity")
    if raw_identity is not None:
        identity_name, identity_email = _validate_codex_worker_identity(raw_identity)
    elif fallback_worker_identity is not None:
        try:
            identity_name, identity_email = _validate_codex_worker_identity(fallback_worker_identity)
        except ExecLocalError:
            identity_name = CODEX_CLOUD_DEFAULT_IDENTITY_NAME
            identity_email = CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL
    else:
        identity_name = CODEX_CLOUD_DEFAULT_IDENTITY_NAME
        identity_email = CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL

    return CodexCloudConfig(
        codex_bin=codex_bin,
        worktree=eff_worktree,
        env_id=eff_env_id,
        codex_homes=tuple(merged_homes),
        account_homes=MappingProxyType(merged_account_homes),
        wait_timeout_s=wait_timeout_s,
        base=eff_base,
        identity_name=identity_name,
        identity_email=identity_email,
    )


def load_codex_cloud_config(
    config_dir: Optional[Union[str, Path]] = None,
    *,
    lane: Optional[str] = None,
    repo: Optional[str] = None,
    check_exec: bool = False,
    check_dirs: bool = True,
    require_worktree: bool = True,
) -> Tuple[Optional[CodexCloudConfig], Optional[str]]:
    """Load and validate remote_dispatch_by_lane['codex-cloud'] (or lane override) from local-exec.json."""
    try:
        base = resolve_config_dir(config_dir)
        doc = _read_regular_json(base / "local-exec.json", missing_code="missing_exec_config", invalid_code="invalid_exec_config")
        repos_map: Dict[str, str] = {}
        if "repos" in doc:
            for rkey, rpath in _config_mapping(doc, "repos").items():
                _require_repo_key(rkey, "exec config")
                repos_map[rkey] = _validate_abs_config_path(rpath, f"repos[{rkey!r}]", "invalid_exec_config")
        by_lane = doc.get("remote_dispatch_by_lane")
        if by_lane is None:
            return None, "missing_codex_cloud_config"
        if type(by_lane) is not dict:
            return None, "invalid_exec_config"
        entry = None
        if isinstance(lane, str) and lane in by_lane:
            entry = by_lane[lane]
        elif CODEX_CLOUD_DEFAULT_LANE in by_lane:
            entry = by_lane[CODEX_CLOUD_DEFAULT_LANE]
        if entry is None:
            return None, "missing_codex_cloud_config"
        raw_orca = doc.get("orca")
        orca_identity = raw_orca.get("worker_identity") if type(raw_orca) is dict else None
        cfg = parse_codex_cloud_lane_config(
            entry,
            repo=repo,
            repos_map=repos_map,
            fallback_worker_identity=orca_identity,
            check_exec=check_exec,
            check_dirs=check_dirs,
            require_worktree=require_worktree,
        )
        return cfg, None
    except ExecLocalError as exc:
        return None, exc.code

__all__ = [n for n in globals() if not n.startswith("__")]
