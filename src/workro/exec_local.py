"""Local execution engine for Workro's local lanes (Plan §7, §8, §10, §15.1 W2-2).

Supports operator-declared local lanes (``placement == "local"`` and
``status == "live"``) and derives execution mode from ``node_type``:
  - ``implement``: Orca local worker via ``orca orchestration worker-start``
  - ``review``: Orca ``worker-start`` or ``audit.sh review`` via ``review_entry``
  - ``diagnose`` / ``host_accept`` / ``replay``: local non-repo task entry

All external commands go through one injectable runner function.
Fail closed on any missing, unknown, malformed, or contradictory input or config.
Never accepts worker artifacts (hands off paths/ids to accept.py).
"""

from __future__ import annotations

from functools import partial

from workro import host_reservations
from workro.slot_hold import DRIVER_SLOT_ENV
from workro.exec_local_worker import *
from workro.exec_local_report import *

# ---------- Main Local Execution Entry ----------


def execute_local(
    dispatch_input: Union[DispatchRecord, Mapping[str, Any]],
    *,
    ledger: Ledger,
    runner: Optional[RunnerFn] = None,
    config_dir: Optional[Union[str, Path]] = None,
    exec_config: Optional[Union[LocalExecConfig, Mapping[str, Any]]] = None,
    lanes_config: Optional[Union[Mapping[str, LaneConfig], Mapping[str, Any]]] = None,
    lanes_path: Optional[Union[str, Path]] = None,
    state_dir: Optional[str] = None,
    limits_path: Optional[Union[str, Path]] = None,
    allowed_models_by_agent: Optional[Mapping[str, Sequence[str]]] = None,
    now: Optional[float] = None,
    timeout_s: Optional[float] = None,
    item: Optional[int] = None,
    pre_submit_check: Optional[Callable[[], Optional[str]]] = None,
    launch_slot: Optional[Callable[[], None]] = None,
) -> ExecutionResult:
    """Validate, probe Orca contract, check saturation, execute locally, and log to ledger."""
    if not isinstance(ledger, Ledger):
        raise TypeError("ledger must be a workro.ledger.Ledger instance")
    if timeout_s is not None and not _is_valid_timeout_s(timeout_s):
        raise ExecLocalError("timeout_s must be a positive finite number", code="invalid_timeout")
    if item is not None and (not _is_strict_int(item) or item < 1):
        raise ExecLocalError("item must be a positive integer", code="invalid_item")
    ts = _resolve_now(now)

    def _bare_reject(reason: str) -> ExecutionResult:
        return ExecutionResult(status="rejected", submitted=False, retryable=False, slot_kept=False, reason=reason)

    # WORKRO_STATE_DIR must stay strictly outside any git work tree.
    try:
        effective_state_dir = resolve_state_dir(state_dir if state_dir is not None else ledger.state_dir)
    except LedgerError:
        return _bare_reject("state_dir_inside_git_work_tree")
    try:
        dispatch = validate_dispatch(dispatch_input, allowed_models_by_agent=allowed_models_by_agent, config_dir=config_dir)
    except ExecLocalError as exc:
        return _bare_reject(exc.code)
    # Exclusive flock covers the read of this task's events through the submit/receipt/unknown_submitted append.
    try:
        with ledger.exclusive_lock():
            return _execute_local_locked(
                dispatch=dispatch, ledger=ledger, runner=runner, config_dir=config_dir, exec_config=exec_config,
                lanes_config=lanes_config, lanes_path=lanes_path, effective_state_dir=effective_state_dir,
                limits_path=limits_path, now=now, ts=ts, timeout_s=timeout_s, item=item,
                pre_submit_check=pre_submit_check, launch_slot=launch_slot,
            )
    except (LedgerError, OSError):
        return _result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason="ledger_unreadable")


def resolve_dispatch_environment(
    dispatch: DispatchRecord,
    *,
    config_dir: Optional[Union[str, Path]] = None,
    exec_config: Optional[Union[LocalExecConfig, Mapping[str, Any]]] = None,
    lanes_config: Optional[Union[Mapping[str, LaneConfig], Mapping[str, Any]]] = None,
    lanes_path: Optional[Union[str, Path]] = None,
    require_limits: bool = False,
) -> Tuple[Optional[LaneConfig], Optional[LocalExecConfig], Optional[str], Optional[List[str]], Optional[str]]:
    """Load and verify trusted lanes, local-exec, entry binding, and routing configs."""
    eff_config_dir = resolve_config_dir(config_dir)
    try:
        if lanes_config is None:
            lanes_map = load_lanes_config(config_dir=eff_config_dir, lanes_path=lanes_path)
        elif isinstance(lanes_config, Mapping) and "lanes" in lanes_config:
            lanes_map = _parse_lanes_config_doc(lanes_config)
        elif isinstance(lanes_config, Mapping) and all(isinstance(v, LaneConfig) for v in lanes_config.values()):
            lanes_map = dict(lanes_config)
        else:
            raise ExecLocalError("invalid lanes_config object", code="invalid_lanes_config")
        lane_cfg = _resolve_trusted_lane(dispatch, lanes_map)
    except ExecLocalError as exc:
        cause = exc.__cause__
        reason = str(cause) if isinstance(cause, ConfigFileError) and cause.kind in ("config_dir_invalid", "symlink rejected") else exc.code
        return None, None, None, None, reason
    try:
        if exec_config is None:
            cfg = load_local_exec_config(config_dir=eff_config_dir)
        elif isinstance(exec_config, LocalExecConfig):
            cfg = exec_config
        elif isinstance(exec_config, Mapping):
            cfg = _parse_local_exec_config_doc(exec_config)
        else:
            raise ExecLocalError("invalid exec_config object", code="invalid_exec_config")
    except ExecLocalError as exc:
        return lane_cfg, None, None, None, exc.code

    is_non_repo = dispatch.node_type in NON_REPO_NODE_TYPES
    script_review = (
        not is_non_repo and dispatch.node_type == "review" and lane_cfg.lane_id == LANE_AUDIT
        and lane_cfg.entry != "orca orchestration worker-start"
    )
    target_repo_path: Optional[str] = None
    entry_script_path: Optional[str] = None

    def _env(repo: Optional[str], prefix: Optional[List[str]], err: Optional[str]):
        return lane_cfg, cfg, repo, prefix, err

    if not is_non_repo:
        assert dispatch.target_repo_key is not None
        target_repo_path = cfg.repos.get(dispatch.target_repo_key)
        if not target_repo_path or not _is_canonical_str(target_repo_path) or not os.path.isabs(target_repo_path):
            return _env(None, None, "target_repo_missing_from_config")
        if not script_review:
            if not orca_probe.is_valid_repo_selector(cfg.repo_selectors.get(dispatch.target_repo_key)):
                return _env(target_repo_path, None, "missing_repo_selector")
            try:
                _resolve_orca_agent(dispatch, lane_cfg, cfg)
            except ExecLocalError as exc:
                return _env(target_repo_path, None, exc.code)
    elif not cfg.non_repo_entry or not _is_canonical_str(cfg.non_repo_entry) or not os.path.isabs(cfg.non_repo_entry):
        return _env(None, None, "non_repo_entry_missing_from_config")
    elif not os.path.isfile(cfg.non_repo_entry):
        return _env(None, None, "non_repo_entry_not_found")
    else:
        entry_script_path = cfg.non_repo_entry
    if script_review:
        try:
            entry_prefix = review_entry.script_lane_prefix(lane_cfg.entry, config_dir=eff_config_dir)
        except ValueError as exc:
            return _env(target_repo_path, None, str(exc))
    else:
        entry_prefix = [cfg.orca_cmd, "orchestration", "worker-start"] if not is_non_repo else [entry_script_path]  # type: ignore[list-item]
    try:
        _verify_entry_binding(entry_prefix, lane_cfg)
    except ExecLocalError as exc:
        return _env(target_repo_path, None, exc.code)
    try:
        read_config_object(eff_config_dir / "routing.json")
        if require_limits:
            read_config_object(eff_config_dir / "limits.json")
    except ConfigFileError as exc:
        return _env(target_repo_path, None, str(exc))
    return _env(target_repo_path, entry_prefix, None)


def _execute_local_locked(
    *, dispatch: DispatchRecord, ledger: Ledger, runner: Optional[RunnerFn], config_dir: Optional[Union[str, Path]],
    exec_config: Optional[Union[LocalExecConfig, Mapping[str, Any]]], lanes_config: Optional[Union[Mapping[str, LaneConfig], Mapping[str, Any]]],
    lanes_path: Optional[Union[str, Path]], effective_state_dir: str, limits_path: Optional[Union[str, Path]], now: Optional[float],
    ts: float, timeout_s: Optional[float], item: Optional[int], pre_submit_check: Optional[Callable[[], Optional[str]]] = None,
    launch_slot: Optional[Callable[[], None]] = None,
) -> ExecutionResult:
    # Refuse when the ledger is unreadable or this task already has a pending submit / unknown_submitted.
    ledger_block = _check_ledger_dispatch_allowed(ledger, dispatch)
    if ledger_block is not None:
        return _result_from_dispatch(
            dispatch, status="rejected", submitted=False, retryable=False, slot_kept=(ledger_block != "ledger_unreadable"), reason=ledger_block,
        )
    if pre_submit_check is not None and (check_err := pre_submit_check()) is not None:
        return _result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=check_err)
    eff_config_dir = resolve_config_dir(config_dir)
    lane_cfg, cfg, target_repo_path, entry_prefix, env_err = resolve_dispatch_environment(
        dispatch, config_dir=eff_config_dir, exec_config=exec_config, lanes_config=lanes_config, lanes_path=lanes_path,
    )
    if env_err is not None or lane_cfg is None or cfg is None or entry_prefix is None:
        return _emit_before_submit(
            ledger, dispatch, ts, status="before_submit_point", reason=env_err or "invalid_config",
            submit_point=(lane_cfg.submit_point if lane_cfg is not None else None),
        )
    is_script_review = (
        dispatch.node_type == "review"
        and lane_cfg.lane_id == LANE_AUDIT
        and lane_cfg.entry != "orca orchestration worker-start"
    )
    default_timeout_s = (
        DEFAULT_LOCAL_WORKER_START_TIMEOUT_S
        if dispatch.node_type not in NON_REPO_NODE_TYPES and not is_script_review
        else DEFAULT_EXEC_TIMEOUT_S
    )
    eff_timeout_s = float(timeout_s) if timeout_s is not None else (lane_cfg.timeout_s if lane_cfg.timeout_s is not None else default_timeout_s)
    active_runner = runner or default_runner
    eff_limits_path = limits_path if limits_path is not None else eff_config_dir / "limits.json"
    sat = check_local_saturation(
        active_runner, limits_path=eff_limits_path,
        orca_cmd=cfg.orca_cmd, capacity_script=cfg.capacity_script, readings_map_path=eff_config_dir / "readings-map.json",
        now=datetime.fromtimestamp(ts, tz=timezone.utc) if now is not None else None, ledger=ledger,
    )
    if not sat["ok"]:
        return _emit_before_submit(
            ledger, dispatch, ts, status="backpressure", reason=str(sat["reason"] or "local_saturated"),
            submit_point=lane_cfg.submit_point, readings_state=sat["state"], saturation=sat,
        )

    res_fence = dispatch.fence if dispatch.fence is not None else 1
    tok_digest = hashlib.sha256(
        json.dumps(
            [os.path.realpath(ledger.state_dir), dispatch.task_id, dispatch.node_id, dispatch.attempt_id],
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()[:24]
    attempt_token = f"local:{tok_digest}"
    receipt_fields = None

    def _run_reserved(launch_fd: int) -> ExecutionResult:
        nonlocal dispatch
        # The legacy reservation guard can outlive dispatch. The capacity slot stays with its owner.
        guarded_runner = runner or partial(default_runner, pass_fds=(launch_fd,))

        def launch_runner(argv, *, env, **kwargs):
            worker_env = {k: v for k, v in env.items() if k != DRIVER_SLOT_ENV}
            return guarded_runner(argv, env=worker_env, **kwargs)
        # 5. Dispatch by node_type: implement/review via Orca or script audit; non-repo via entry script.
        if dispatch.node_type not in NON_REPO_NODE_TYPES:
            assert target_repo_path is not None
            if is_script_review:
                forbidden_scratch = tuple(r for r in (target_repo_path, *cfg.repos.values()) if r)
                _prune_stale_review_scratch(effective_state_dir, ts, forbidden_roots=forbidden_scratch)
                evs = ledger.read_events()
                tip_from_dispatch = dispatch.tip_sha
                sub_w, rec_w = _bound_writer_completed_pair(evs, effective_state_dir, dispatch.node_id)
                tip = rec_w["commit"].lower() if rec_w is not None else None
                wid = resolve_writer_node_id(evs, dispatch.node_id, state_dir=effective_state_dir)
                cwd = next((e.get("worktree_path") for e in reversed(evs) if wid and e.get("type") == "submit" and e.get("node") == wid
                            and e.get("node_type") == "implement" and _is_canonical_str(e.get("worktree_path")) and os.path.isdir(e["worktree_path"])), None)
                bsub = lambda r: _emit_before_submit(ledger, dispatch, ts, status="before_submit_point", reason=r,
                    submit_point=lane_cfg.submit_point, readings_state=sat["state"], saturation=sat)
                if tip is None or (tip_from_dispatch is not None and tip_from_dispatch.lower() != tip):
                    return bsub("missing_writer_tip" if tip is None else "review_tip_mismatch")
                assert dispatch.base_sha is not None and dispatch.target_repo_key is not None
                scratch_root: Optional[str] = None
                try:
                    if not (isinstance(cwd, str) and os.path.isabs(cwd) and not os.path.islink(cwd)):
                        writer_branch = _remote_writer_branch(sub_w, rec_w)
                        if writer_branch is None or (sub_w is not None and sub_w.get("repo") not in (None, dispatch.target_repo_key)): return bsub("missing_writer_worktree")
                        scratch_root, cwd, scratch_err = _materialize_review_scratch(effective_state_dir, cfg, dispatch.target_repo_key, target_repo_path, writer_branch, tip, active_runner, eff_timeout_s)
                        if scratch_err is not None or cwd is None: return bsub(scratch_err or "review_scratch_fetch_failed")
                    diff_sha, _, diff_err = _compute_review_diff_sha256(
                        cwd,
                        dispatch.base_sha,
                        tip,
                        scratch_root=scratch_root,
                        git_cmd=cfg.git_cmd,
                        runner=active_runner,
                        timeout=eff_timeout_s,
                    )
                    if diff_err is not None or diff_sha is None: return bsub(diff_err or "diff_compute_failed")
                    ff, vf = _attempt_subpath(effective_state_dir, "review_findings", dispatch, "findings.json"), verdict_path_for(effective_state_dir, dispatch.task_id, dispatch.node_id, dispatch.attempt_id)
                    review_env = None if scratch_root is None else _scratch_review_git_env(scratch_root)
                    verified_audit_digest, recheck_rules_err = rule_bundle.verify_checkout_rules(cwd, dispatch.rules_digest)
                    if recheck_rules_err is not None or verified_audit_digest is None:
                        return _result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=recheck_rules_err or rule_bundle.RULES_UNREADABLE_REASON)
                    dispatch = replace(dispatch, rules_digest=verified_audit_digest)
                    if pre_submit_check is not None and (check_err := pre_submit_check()) is not None:
                        return bsub(check_err)
                    before_load = load_telemetry.sample_local_load()
                    rr = review_entry.run_review(base=dispatch.base_sha, cwd=cwd, findings_file=ff, verdict_file=vf,
                        repo=dispatch.target_repo_key, tip=tip, diff_sha256=diff_sha, config_dir=eff_config_dir,
                        env=review_env, runner=launch_runner, timeout=eff_timeout_s, cmd_prefix=entry_prefix)
                finally:
                    if scratch_root is not None: _scratch_note(_rmtree_scratch(scratch_root, effective_state_dir, forbidden_roots=forbidden_scratch))
                if rr.status == "refused":
                    return bsub(rr.reason)
                rec_ts = ts if now is not None else time.time()
                out = "completed" if rr.status == "completed" else "failed"
                rec_exit = rr.exit_code if isinstance(rr.exit_code, int) else 1
                if out == "failed" and rec_exit == 0: rec_exit = 1
                sub = _base_ledger_event("submit", dispatch, ts, include_fence=True)
                sub.update(state="submitted", status="submitted", readings_state=sat["state"], local_load_before=before_load,
                    **({} if scratch_root is not None else {"worktree_handle": _register_worktree_handle(effective_state_dir, cwd)}))
                if tip_from_dispatch is None:
                    sub["commit"] = tip
                raw_usage = _read_findings_usage(ff, effective_state_dir) if out == "completed" else None
                rec = _base_ledger_event("receipt", dispatch, rec_ts, include_fence=True)
                rec.update(state=out, status=out, exit_code=rec_exit, readings_state=sat["state"],
                    usage=_build_usage(raw_usage, duration_s=_compute_duration_s(ts, rec_ts), default_source="review_script"),
                    local_load_delta=load_telemetry.local_load_delta(before_load, load_telemetry.sample_local_load()))
                if out == "failed": rec["reason"] = rr.reason
                if rr.verdict_path: rec["report_path"] = os.path.relpath(rr.verdict_path, effective_state_dir)
                ledger.append_many([sub, rec])
                return _result_from_dispatch(dispatch, status=out, submitted=True, retryable=rr.retryable, slot_kept=False,
                    worktree_path=None if scratch_root is not None else cwd, verdict_file=rr.verdict_path, submit_point=lane_cfg.submit_point, saturation=sat,
                    exit_code=rec_exit, reason=rr.reason if out == "failed" else None)
            def _capture_worker_start(argv, **kwargs):
                nonlocal receipt_fields
                try:
                    reply = _invoke_runner(launch_runner, argv, **kwargs)
                except subprocess.TimeoutExpired as exc:
                    output = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else exc.stdout
                    receipt_fields = orca_probe.parse_receipt_line(output)
                    raise
                receipt_fields = orca_probe.parse_receipt_line(reply.stdout)
                return reply

            return _execute_local_orca_worker(
                dispatch=dispatch, lane_cfg=lane_cfg, cfg=cfg, target_repo_path=target_repo_path, state_dir=effective_state_dir,
                ledger=ledger, runner=active_runner, launch_runner=_capture_worker_start, saturation=sat, ts=ts,
                timeout_s=eff_timeout_s, item=item, pre_submit_check=pre_submit_check,
            )
        return _execute_local_non_repo(
            dispatch=dispatch, lane_cfg=lane_cfg, entry_prefix=entry_prefix, state_dir=effective_state_dir, ledger=ledger,
            runner=launch_runner, saturation=sat, ts=ts, timeout_s=eff_timeout_s, now_fixed=(now is not None), pre_submit_check=pre_submit_check,
        )

    def _reservation_blocked(reason: str) -> ExecutionResult:
        blocked = dict(sat, ok=False, saturated=True, reason=reason,
                       state="exhausted" if reason == "pool_cap_reached" else "unknown")
        return _emit_before_submit(
            ledger, dispatch, ts, status="backpressure", reason=reason,
            submit_point=lane_cfg.submit_point, readings_state=blocked["state"], saturation=blocked,
        )

    deadline_utc = datetime.fromtimestamp(ts + eff_timeout_s, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    result: Optional[ExecutionResult] = None
    launch_id = None
    if launch_slot is not None:
        launch_slot()
    try:
        with host_reservations.launch_guard(eff_config_dir) as (launch_id, launch_fd):
            ok, reason = host_reservations.reserve(
                "local", "local", attempt_token, res_fence, ledger.state_dir, config_dir=eff_config_dir,
                limits_path=eff_limits_path, now=ts, node_id=dispatch.node_id, task_id=dispatch.task_id,
                attempt_id=dispatch.attempt_id, launch_id=launch_id,
                deadline_utc=deadline_utc, runner=active_runner,
            )
            if not ok:
                return _reservation_blocked(reason or "pool_cap_reached")
            result = _run_reserved(launch_fd)
            if result.slot_kept and result.dispatch_id and receipt_fields:
                terminal = receipt_fields.get("terminal")
                if receipt_fields["dispatchId"] == result.dispatch_id and host_reservations.is_valid_terminal_handle(terminal):
                    host_reservations.bind_local_worker(
                        attempt_token, res_fence, launch_id, result.dispatch_id, terminal, config_dir=eff_config_dir,
                    )
            return result
    except host_reservations.HostReservationError as exc:
        if result is not None and result.slot_kept:
            return replace(result, reason=exc.code)
        return _reservation_blocked(exc.code)
    finally:
        if result is not None and not result.slot_kept:
            host_reservations.release(
                attempt_token, res_fence, config_dir=eff_config_dir, now=ts,
                launch_id=launch_id, runner=active_runner,
            )



def verify_agy_cloud_terminal_stopped(submit_event, *, state_dir, task_id, runner=None, config_dir=None):
    """Check the bound Agy terminal on its dispatch host and return a proof or refusal reason."""
    from workro import accept, remote_dispatch

    terminal = submit_event.get("sample_ref")
    if not host_reservations.is_valid_terminal_handle(terminal) or _contains_sensitive_ledger_value(terminal):
        return False, "invalid_remote_terminal"
    cfg, error = remote_dispatch.load_remote_config(
        config_dir=config_dir, lane=submit_event.get("lane"), repo=submit_event.get("repo"), require_worktree=False,
    )
    if error or cfg is None:
        return False, error or "invalid_exec_config"
    host = cfg["host"]
    binding = submit_event.get("reason")
    if not isinstance(binding, str) or not binding:
        return False, "missing_remote_host_binding"
    if binding.removesuffix(":attempt_task") != remote_dispatch._host_binding(host):
        return False, "remote_host_changed"

    rc, stdout, _, error = remote_dispatch._run_on_dispatch_host(
        host, ["orca", "terminal", "show", "--terminal", terminal, "--json"], 15.0, runner,
    )
    doc, _ = accept._loads_json_strict(stdout)
    unreadable = "remote_terminal_status_unreadable"
    if error or doc is None:
        return False, unreadable
    if rc == 0 and doc.get("ok") is True and "error" not in doc:
        result = doc.get("result")
        observed = result.get("terminal") if isinstance(result, dict) else None
        if not isinstance(observed, dict) or observed.get("handle") != terminal:
            return False, unreadable
        connected = observed.get("connected")
        writable = observed.get("writable")
        exit_cause = observed.get("exitCause")
        if connected is True or writable is True or exit_cause is None:
            return False, "remote_terminal_live"
        # A disconnected terminal alone can reflect a failed transport or an unconfirmed stop.
        if (connected is False and writable is False
                and isinstance(exit_cause, dict) and _is_canonical_str(exit_cause.get("kind"))):
            return True, "remote_terminal_closed"
        return False, "remote_terminal_stop_unconfirmed"

    failure = doc.get("error")
    if (rc not in (0, 1) or "result" in doc or doc.get("ok") is not False
            or not isinstance(failure, dict) or failure.get("code") != "terminal_handle_stale"):
        return False, unreadable

    # Orca can issue a replacement handle after a restart. Require a complete,
    # empty inventory of the attempt's dedicated worktree in addition to the stale reply.
    _, record = remote_dispatch._load_remote_worktree_record(
        state_dir, task_id, submit_event["node"], submit_event["attempt"],
    )
    worktree = record.get("worktree") if record else None
    if (not record or "host" not in record or record["host"] != host
            or record.get("branch") != submit_event.get("branch")
            or not remote_dispatch._valid_tok(worktree)
            or not orca_probe.is_valid_repo_selector(worktree.split("::", 1)[0])
            or "::" not in worktree or not orca_probe.parse_workspace_path(worktree)):
        return False, "remote_terminal_stop_unconfirmed"
    rc, stdout, _, error = remote_dispatch._run_on_dispatch_host(
        host, ["orca", "terminal", "list", "--worktree", worktree, "--limit", "1", "--json"], 15.0, runner,
    )
    inventory, _ = accept._loads_json_strict(stdout)
    if error or rc != 0 or not inventory or inventory.get("ok") is not True or "error" in inventory:
        return False, unreadable
    result = inventory.get("result")
    scope = result.get("hostScope") if isinstance(result, dict) else None
    if (isinstance(result, dict) and result.get("terminals") == []
            and _is_strict_int(result.get("totalCount")) and result["totalCount"] == 0
            and result.get("truncated") is False and isinstance(scope, dict)
            and isinstance(scope.get("hostIds"), list) and len(scope["hostIds"]) == 1
            and _is_canonical_str(scope["hostIds"][0]) and scope.get("omittedHostIds") == []):
        return True, "remote_terminal_absent"
    return False, "remote_terminal_stop_unconfirmed"


def timed_out_worker_start(events, node_id, task_id, state):
    """Find the local worker-start timeout bound to the node's current scheduler claim."""
    from workro import dispatch as dispatch_module

    if not state["unknown_submitted"]:
        return None
    attempt, fence = state["attempt"], state["fence"]
    claim_idx = dispatch_module.latest_scheduler_claim_index(events, node_id, fence)
    route_idx, route = dispatch_module.latest_route_event(events, node_id)
    if claim_idx < 0 or route_idx <= claim_idx or route.get("placement") != "local":
        return None
    bound = [
        event for event in events[route_idx + 1:]
        if event.get("graph") == task_id and dispatch_module._bound_ids(event, node_id, attempt, fence)
    ]
    claim_idx = dispatch_module._rfind(bound, _is_write_ahead_claim)
    if claim_idx < 0:
        return None
    subsequent = bound[claim_idx + 1:]
    if len(subsequent) < 2:
        return None
    submit, unknown = subsequent[:2]
    if (
        not dispatch_module._is_open_submit(submit)
        or submit.get("placement") not in (LANE_IMPLEMENT, LANE_AUDIT)
        or unknown.get("type") != "unknown_submitted"
        or unknown.get("reason") != "worker_start_timeout"
        or unknown.get("sample_ref") != submit.get("sample_ref")
        or any(submit.get(key) != bound[claim_idx].get(key) for key in dispatch_module._CLAIM_SUBMIT_KEYS)
    ):
        return None
    active = [
        item["event"] for item in host_reservations._extract_unsettled_ledger_attempts(events)
        if item["host"] == "local" and item["pool"] == "local"
        and dispatch_module._bound_ids(item["event"], node_id, attempt, fence)
        and item["event"].get("graph") == task_id
    ]
    if len(active) > 1:
        return None
    return submit, active[0] if active else None


def release_timed_out_worker_start(ledger, active, reason):
    """Record the operator's release of an uncertain launch's capacity slot."""
    if active is not None:
        identity = {key: active[key] for key in ("node", "graph", "attempt", "fence", "placement", "sample_ref") if key in active}
        ledger.append({"type": "worker_release", "status": "operator_override", "reason": reason, **identity})


def report_timed_out_worker_start(ledger, submit, active, report_file, *, runner=None):
    """Validate a late report against the timeout and use the usual worker cleanup."""
    from dataclasses import asdict
    from workro import accept, dispatch as dispatch_module

    refuse = dispatch_module._refuse_report
    if active is None:
        return refuse("already_reported")
    try:
        doc, error = accept._loads_json_strict(dispatch_module.read_regular_text(report_file))
    except (OSError, ValueError):
        return refuse("invalid_report_file")
    if error is not None or doc is None:
        return refuse("invalid_report_file")

    node, task_id, attempt, fence = (submit[key] for key in ("node", "graph", "attempt", "fence"))
    if "fence" in doc and (not _is_strict_int(doc["fence"]) or doc["fence"] != fence):
        return refuse("worker_report_identity_mismatch")
    dispatch_id = active.get("sample_ref") or submit.get("sample_ref")
    if dispatch_id is None:
        # Without a launch receipt, the operator's report must explicitly identify the fenced claim.
        if (doc.get("node_id"), doc.get("task_id"), doc.get("attempt_id", doc.get("attempt")), doc.get("fence")) != (node, task_id, attempt, fence):
            return refuse("unknown_submitted")
        dispatch_id = doc.get("dispatch_id")
    if not _is_valid_dispatch_id(dispatch_id):
        return refuse("worker_report_dispatch_id_mismatch")
    normalized, meta, error = dispatch_module._normalize_worker_done_payload(
        doc, expected_did=dispatch_id, require_report_path=(submit.get("node_type") == "review"),
    )
    if error is not None:
        return refuse(error)
    report = normalized if normalized is not None else doc
    error = dispatch_module._validate_report_doc(
        report, node_id=node, task_id=task_id, attempt=attempt, expected_did=dispatch_id, routed_family=submit["family"],
    )
    if error is not None:
        return refuse(error)
    if report.get("timeout") or report.get("lost_reply"):
        return refuse("unknown_submitted")

    execution = ExecutionResult(
        status="submitted", submitted=True, retryable=False, slot_kept=True,
        lane=submit["placement"], node_id=node, task_id=task_id, attempt_id=attempt, fence=fence,
        dispatch_id=dispatch_id, node_type=submit["node_type"], agent=submit["agent"], model=submit["model"],
        launch_model=submit.get("launch_model"), effort=submit["effort"], account_handle=submit["account"],
        family=submit["family"], branch=submit.get("branch"), base_sha=submit.get("sha"),
        target_repo_key=submit.get("repo"), rules_digest=submit.get("rules_digest"),
    )
    result = record_worker_report(
        execution, report, ledger=ledger, report_path=(meta or {}).get("reportPath"), runner=runner,
    )
    reported = result.status == "completed"
    return (0 if reported else 1), {"reported": reported, **asdict(result), **(meta or {})}


REVIEW_SCRATCH_MAX_FETCH_BYTES = 200 * 1024 * 1024
REVIEW_SCRATCH_MAX_FETCH_OBJECTS = 200_000


def _apply_scratch_git_isolation(env: Dict[str, str], scratch_root: str) -> Dict[str, str]:
    """Allowlisted git env plus the fixed hooksPath / protocol.ext deny pair. Does not loosen the allowlist."""
    env["GIT_CEILING_DIRECTORIES"] = scratch_root
    env.update({
        "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": os.devnull,
        "GIT_CONFIG_KEY_1": "protocol.ext.allow", "GIT_CONFIG_VALUE_1": "never",
    })
    return env


def _scratch_review_git_env(scratch_root: str) -> Optional[Dict[str, str]]:
    env, _ = _push_git_env(os.path.join(scratch_root, "home"), None)
    return None if env is None else _apply_scratch_git_isolation(env, scratch_root)


def _compute_review_diff_sha256(
    repo_path: str, base_sha: str, tip_sha: str, *, scratch_root: Optional[str], git_cmd: str, runner: RunnerFn, timeout: float,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    if scratch_root is None:
        return compute_diff_sha256(repo_path, base_sha, tip_sha, runner=_adapt_accept_runner(runner, default_timeout=timeout))
    norm_base, norm_tip = base_sha.lower(), tip_sha.lower()
    if not (_HEX40_RE.match(norm_base) and _HEX40_RE.match(norm_tip)):
        return None, None, "invalid_sha"
    env = _scratch_review_git_env(scratch_root)
    if env is None:
        return None, None, "diff_compute_failed"
    argv = [git_cmd, "-C", repo_path, "-c", f"core.hooksPath={os.devnull}", *diff_digest_args(norm_base, norm_tip)]
    try:
        res = _invoke_runner(runner, argv, cwd=os.path.join(scratch_root, "home"), env=env, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired, ExecLocalError):
        return None, None, "diff_compute_failed"
    return (None, None, "diff_compute_failed") if res.returncode != 0 else (hashlib.sha256(res.stdout.encode("utf-8")).hexdigest(), res.stdout, None)


def _review_scratch_parent(state_dir: str, *, forbidden_roots: Sequence[str] = ()) -> Optional[Tuple[str, str]]:
    """Return (tmp_base, scratch_parent) outside state_dir and forbidden_roots for this uid."""
    sr = os.path.realpath(os.path.abspath(state_dir))
    blocked = tuple({sr, *(os.path.realpath(os.path.abspath(r)) for r in forbidden_roots if r)})
    tag = hashlib.sha256(sr.encode("utf-8")).hexdigest()[:16]
    seen: set[str] = set()
    candidates = (
        os.environ.get("TMPDIR"),
        tempfile.gettempdir(),
        "/tmp" if os.name == "posix" else None,
        "/var/tmp" if os.name == "posix" else None,
    )
    for raw_tmp in candidates:
        if not raw_tmp or not os.path.isabs(raw_tmp): continue
        base = os.path.realpath(raw_tmp)
        if base in seen: continue
        seen.add(base)
        try: st = os.stat(base)
        except OSError: continue
        if not stat.S_ISDIR(st.st_mode) or not os.access(base, os.W_OK | os.X_OK): continue
        if (st.st_mode & stat.S_IWOTH) and not (st.st_mode & stat.S_ISVTX): continue
        if any(base == fr or _is_within_dir(base, fr) or _is_within_dir(fr, base) for fr in blocked): continue
        sp = os.path.join(base, f"workro-review-scratch-{os.getuid()}-{tag}")
        if _is_within_dir(sp, base) and not any(sp == fr or _is_within_dir(sp, fr) or _is_within_dir(fr, sp) for fr in blocked):
            return base, sp
    return None

def _lstat_real_scratch_dir(path: str, parent: str, *, require_private: bool = False) -> Optional[os.stat_result]:
    if not path or path.endswith(os.sep): return None
    try: st = os.lstat(path)
    except OSError: return None
    pr = os.path.realpath(os.path.abspath(parent))
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode): return None
    if require_private and (st.st_uid != os.getuid() or (stat.S_IMODE(st.st_mode) & 0o077) != 0): return None
    return st if (os.path.dirname(path) == pr and os.path.realpath(path) == path and _is_within_dir(path, pr)) else None

def _scratch_note(reason: Optional[str]) -> None:
    """Print a fixed cleanup reason to stderr only; a failing stderr never raises."""
    if reason is None: return
    try:
        err = sys.stderr
        if err is None: return
        print(f"review scratch note: {reason}", file=err)
    except Exception: pass

def _rmtree_scratch(path: str, state_dir: str, *, forbidden_roots: Sequence[str] = ()) -> Optional[str]:
    """Remove one scratch dir via the stdlib symlink-safe rmtree; return a fixed reason on refusal or failure."""
    if not getattr(shutil.rmtree, "avoids_symlink_attacks", False): return "review_scratch_cleanup_unsupported"
    loc = _review_scratch_parent(state_dir, forbidden_roots=forbidden_roots)
    if loc is None: return "review_scratch_cleanup_refused"
    base, sp = loc
    if _lstat_real_scratch_dir(sp, base, require_private=True) is None or _lstat_real_scratch_dir(path, sp) is None:
        return "review_scratch_cleanup_refused"
    failed = False

    def onerror(*_args: Any) -> None:
        nonlocal failed
        failed = True

    try: shutil.rmtree(path, ignore_errors=False, onerror=onerror)
    except Exception: failed = True
    return "review_scratch_cleanup_failed" if failed else None

def _prune_stale_review_scratch(state_dir: str, now_ts: float, *, forbidden_roots: Sequence[str] = ()) -> None:
    loc = _review_scratch_parent(state_dir, forbidden_roots=forbidden_roots)
    if loc is None: return
    base, sp = loc
    if _lstat_real_scratch_dir(sp, base, require_private=True) is None: return
    try: names = os.listdir(sp)
    except OSError: return
    for name in names:
        p = os.path.join(sp, name)
        if (st := _lstat_real_scratch_dir(p, sp)) is not None and (now_ts - st.st_mtime) > 86400.0:
            _scratch_note(_rmtree_scratch(p, state_dir, forbidden_roots=forbidden_roots))

def _scratch_objects_bytes(scratch_repo: str) -> Tuple[Optional[int], Optional[str]]:
    git_dir = os.path.join(scratch_repo, ".git")
    obj_dir = os.path.join(git_dir, "objects")
    if _lstat_real_scratch_dir(obj_dir, git_dir) is None: return None, "review_scratch_fetch_failed"
    total = 0
    for root, dirs, files in os.walk(obj_dir, topdown=True, followlinks=False):
        for n in (*dirs, *files):
            p = os.path.join(root, n)
            try: st = os.lstat(p)
            except OSError: return None, "review_scratch_fetch_failed"
            if stat.S_ISLNK(st.st_mode) or not _is_within_dir(os.path.realpath(p), obj_dir): return None, "review_scratch_symlink_rejected"
            if stat.S_ISREG(st.st_mode): total += st.st_size
    return total, None

def _parse_count_objects(stdout: str) -> Optional[Tuple[int, int]]:
    vals: Dict[str, int] = {}
    for line in stdout.splitlines():
        if ":" not in line: continue
        k, v = (s.strip() for s in line.split(":", 1))
        if k in ("count", "in-pack", "size", "size-pack", "size-garbage"):
            if not v.isdigit(): return None
            vals[k] = int(v)
    if "count" not in vals or "in-pack" not in vals: return None
    return vals["count"] + vals["in-pack"], (vals.get("size", 0) + vals.get("size-pack", 0) + vals.get("size-garbage", 0)) * 1024

def _materialize_review_scratch(state_dir: str, cfg: LocalExecConfig, repo_key: str, repo_path: str, branch: str, tip: str, runner: RunnerFn, timeout_s: float, *, for_accept: bool = False) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Materialise a remote writer's single pushed ref into a private 0700 scratch clone outside state_dir and repos.

    ``for_accept`` repeats a git call without an answer and then returns its ``git_no_answer_*`` reason as the error.
    """
    from workro import accept as _accept
    forbidden = tuple(r for r in (repo_path, *cfg.repos.values()) if r)
    loc, push_url = _review_scratch_parent(state_dir, forbidden_roots=forbidden), cfg.repo_push_urls.get(repo_key)
    if loc is None or push_url is None or not _is_valid_push_url(push_url): return None, None, "review_scratch_fetch_failed"
    tmp_base, sp = loc
    if os.path.islink(sp): return None, None, "review_scratch_fetch_failed"
    scratch_root: Optional[str] = None
    try:
        try: os.mkdir(sp, 0o700)
        except FileExistsError: pass
        if _lstat_real_scratch_dir(sp, tmp_base, require_private=True) is None: return None, None, "review_scratch_fetch_failed"
        raw_root = tempfile.mkdtemp(prefix="rev-", dir=sp)
        if _lstat_real_scratch_dir(raw_root, sp, require_private=True) is None:
            st_raw = _lstat_real_scratch_dir(raw_root, sp, require_private=False)
            if st_raw is not None and st_raw.st_uid == os.getuid():
                try: os.rmdir(raw_root)
                except OSError: pass
            return None, None, "review_scratch_fetch_failed"
        scratch_root = raw_root
        scratch_home, scratch_repo = os.path.join(scratch_root, "home"), os.path.join(scratch_root, "repo")
        os.mkdir(scratch_home, 0o700); os.mkdir(scratch_repo, 0o700)
    except OSError: return scratch_root, None, "review_scratch_fetch_failed"
    local_env, _ = _push_git_env(scratch_home, None)
    if local_env is None: return scratch_root, None, "review_scratch_fetch_failed"
    cred_args, fetch_env = [], local_env
    if cfg.push_credential is not None:
        cred, cred_err = parse_push_credential(cfg.push_credential, forbidden_roots=tuple(r for r in (repo_path, scratch_root, *cfg.repos.values()) if r), push_url=push_url)
        if cred_err is not None or cred is None: return scratch_root, None, cred_err or "invalid_push_credential"
        fetch_env, env_err = _push_git_env(scratch_home, cred)
        if env_err is not None or fetch_env is None: return scratch_root, None, "invalid_push_credential"
        cred_args = ["-c", f"credential.https://{cred.host}.helper=", "-c", f"credential.https://{cred.host}.helper={cred.helper}"]
    fetch_env["GIT_CEILING_DIRECTORIES"] = local_env["GIT_CEILING_DIRECTORIES"] = scratch_root
    deadline = time.monotonic() + float(timeout_s)
    def _git(args: Sequence[str], env: Mapping[str, str], *, return_res_on_fail: bool = False) -> Tuple[Optional[CommandResult], Optional[str]]:
        if (rem := deadline - time.monotonic()) <= 0 and not for_accept: return None, "review_scratch_timeout"
        call = _accept._AcceptGit(_adapt_accept_runner(runner), budget_s=rem, answered=_is_fsize_exceeded) if for_accept else runner
        try: res = _invoke_runner(call, [cfg.git_cmd, "-C", scratch_repo, "-c", f"core.hooksPath={os.devnull}", *args], cwd=scratch_home, env=env, timeout=min(rem, 120.0))
        except _accept._GitNoAnswer as exc: return None, exc.reason
        except subprocess.TimeoutExpired: return None, "review_scratch_timeout"
        except (OSError, ExecLocalError): return None, "review_scratch_fetch_failed"
        return (res, None) if res.returncode == 0 else (res if return_res_on_fail else None, "review_scratch_fetch_failed")
    if (err := _git(["init", "-q", "--template="], local_env)[1]) is not None: return scratch_root, None, err
    fetch_args = ["-c", "protocol.ext.allow=never", "-c", "fetch.unpackLimit=1", *cred_args, "fetch", "-q", "--no-tags", "--no-auto-gc", "--", push_url, f"+refs/heads/{branch}:refs/remotes/workro/target"]
    tok = _FETCH_RLIMIT_FSIZE.set(REVIEW_SCRATCH_MAX_FETCH_BYTES)
    try:
        fetch_res, fetch_err = _git(fetch_args, fetch_env, return_res_on_fail=True)
    finally:
        _FETCH_RLIMIT_FSIZE.reset(tok)
    if fetch_err is not None:
        if fetch_res is not None and _is_fsize_exceeded(fetch_res):
            return scratch_root, None, "review_scratch_fetch_too_large"
        return scratch_root, None, fetch_err
    obj_bytes, obj_err = _scratch_objects_bytes(scratch_repo)
    if obj_err is not None or obj_bytes is None: return scratch_root, None, obj_err or "review_scratch_fetch_failed"
    if obj_bytes > REVIEW_SCRATCH_MAX_FETCH_BYTES: return scratch_root, None, "review_scratch_fetch_too_large"
    cnt, err = _git(["count-objects", "-v"], local_env)
    if err is not None or cnt is None: return scratch_root, None, err or "review_scratch_fetch_failed"
    parsed_cnt = _parse_count_objects(cnt.stdout)
    if parsed_cnt is None: return scratch_root, None, "review_scratch_fetch_failed"
    if parsed_cnt[0] > REVIEW_SCRATCH_MAX_FETCH_OBJECTS or parsed_cnt[1] > REVIEW_SCRATCH_MAX_FETCH_BYTES: return scratch_root, None, "review_scratch_fetch_too_large"
    rev, err = _git(["rev-parse", "--verify", "refs/remotes/workro/target^{commit}"], local_env)
    if err is not None or rev is None: return scratch_root, None, err or "review_scratch_fetch_failed"
    actual = rev.stdout.strip().lower()
    if not (_HEX40_RE.match(actual) and actual == tip.lower()): return scratch_root, None, "review_scratch_tip_mismatch"
    tree, err = _git(["ls-tree", "-r", "-l", "-z", actual], local_env)
    if err is not None or tree is None: return scratch_root, None, err or "review_scratch_fetch_failed"
    tree_bytes = 0
    for e in tree.stdout.split("\0"):
        if not e: continue
        if e.startswith("120000 "): return scratch_root, None, "review_scratch_symlink_rejected"
        if e.startswith("160000 "): return scratch_root, None, "review_scratch_gitlink_rejected"
        parts = e.partition("\t")[0].split()
        if len(parts) >= 4 and parts[3].isdigit():
            tree_bytes += int(parts[3])
            if tree_bytes > REVIEW_SCRATCH_MAX_FETCH_BYTES: return scratch_root, None, "review_scratch_fetch_too_large"
    if (err := _git(["-c", "core.symlinks=false", "checkout", "-q", "--detach", actual], local_env)[1]) is not None: return scratch_root, None, err
    if _lstat_real_scratch_dir(scratch_repo, scratch_root) is None: return scratch_root, None, "review_scratch_symlink_rejected"
    for root, dirs, files in os.walk(scratch_repo, topdown=True, followlinks=False):
        for p in (os.path.join(root, n) for n in (*dirs, *files)):
            try:
                if stat.S_ISLNK(os.lstat(p).st_mode) or not _is_within_dir(os.path.realpath(p), scratch_repo): return scratch_root, None, "review_scratch_symlink_rejected"
            except OSError: return scratch_root, None, "review_scratch_symlink_rejected"
    return scratch_root, scratch_repo, None


# ---------- Accept guard for non-local writer lanes (on the #111 scratch snapshot) ----------


def _scratch_isolation_env(scratch_root: str, home: str) -> Dict[str, str]:
    """The #111 review-script isolation env: allowlisted vars, given HOME, no credential, no ambient git config."""
    env, _ = _push_git_env(home, None)
    assert env is not None
    return _apply_scratch_git_isolation(env, scratch_root)


def _decision_keeping(res: Any, reason: str) -> Any:
    from workro import accept as _accept
    return _accept._remote_decision(reason, **{k: v for k, v in res.decision.items() if k not in ("accepted", "reason")})


def _prior_accept_outcome(res: Any) -> Any:
    """A fresh guard pass found an accept already bound to the same node, repo, base and tip: refuse (no second accept)."""
    return _decision_keeping(res, "already_accepted")


def accept_remote_writer(
    *,
    state_dir: str,
    config_dir: Optional[Union[str, Path]],
    repo_key: str,
    branch: Any,
    expected_base: Any,
    tip_sha: Any,
    allowed_files: Sequence[str],
    verify_commands: Sequence[Any],
    timeout_s: float,
    ledger: Ledger,
    node: str,
    runner: Optional[RunnerFn] = None,
    now: Optional[float] = None,
    decision_path: Optional[Union[str, Path]] = None,
    ci_check: Optional[Callable[[Any], Any]] = None,
) -> Any:
    """Run the accept guard for a remote writer on a fresh scratch fetch of its receipt SHA.

    Base comes from the writer's first ledger submit (driver-recorded), never from the remote side.
    The decision is appended as an ``accept`` or a closed-set ``remote_accept_<code>`` reject (fixed fields only);
    there is no exit-0 fallback, and a failed ledger or decision write is a refusal. A git call without an answer
    ends as not accepted without any row. An accept already bound to
    the same (base, tip) is reused without appending a second one. ``timeout_s`` bounds fetch, git and verify
    together; verify runs with its own HOME, separate from the fetch HOME (as on the local verify path).
    ``ci_check`` maps an accepted decision to the one to record. It may wait long: ``timeout_s`` does not bound it,
    the ledger lock is not held, and no accept row exists yet.
    """
    from workro import accept as _accept

    ts = time.time() if now is None else now
    try:
        evs = ledger.read_events()
    except (LedgerError, OSError, ValueError):
        evs = []
    subs = [e for e in evs if e.get("node") == node and e.get("type") == "submit" and e.get("status") == "submitted"]
    last = subs[-1] if subs else {}
    base = _accept._normalize_git_sha(subs[0].get("sha")) if subs else None
    tip = _accept._normalize_git_sha(tip_sha)

    def _write_decision(res: Any) -> bool:
        if decision_path is None:
            return True
        try:
            _atomic_write_bytes(str(decision_path), (json.dumps(res.decision, sort_keys=True) + "\n").encode("utf-8"))
            return True
        except (OSError, ExecLocalError):
            return False

    def _record(res: Any) -> Optional[Dict[str, Any]]:
        return _accept.record_remote_accept_decision(ledger, node=node, repo=repo_key, attempt=last.get("attempt"), fence=last.get("fence"), result=res, timestamp=ts)

    def _append_decision(res: Any) -> Any:
        # Check-then-append under the ledger lock, as the local accept path does.
        if not res.accepted:
            _record(res)
            return res
        with ledger.exclusive_lock():
            try:
                now_evs = ledger.read_events()
            except (LedgerError, OSError, ValueError):
                return _decision_keeping(res, "ledger_write_failed")
            proof, review_error = _accept.remote_high_risk_review_proof(
                ledger, now_evs, node=node, repo=repo_key, base=base, tip=tip, diff=res.decision.get("diff_sha256"),
            )
            if review_error:
                res = _decision_keeping(res, review_error)
                _record(res)
                return res
            if proof:
                res.decision.update(proof)
            if _accept.find_remote_accept(now_evs, node=node, repo=repo_key, base_sha=base, tip_sha=tip) is not None:
                return _prior_accept_outcome(res)
            if _record(res) is None:
                res = _decision_keeping(res, "ledger_write_failed")
                _record(res)
        return res

    def _done(res: Any) -> Any:
        res = _append_decision(res)
        if not _write_decision(res) and res.accepted:
            res = _decision_keeping(res, "decision_write_failed")
            _record(res)
        return res

    def _no(reason: str) -> Any:
        return _done(_accept._remote_decision(reason, base_sha=base, tip_sha=tip))

    if base is None or _accept._normalize_git_sha(expected_base) != base:
        return _no("base_mismatch")
    if tip is None:
        return _done(_accept._remote_decision("invalid_sha", base_sha=base))
    if not _accept._is_valid_repo_name(repo_key):
        return _no("invalid_repo")
    if not _is_valid_branch_name(branch):
        return _no("invalid_branch")
    if isinstance(allowed_files, (str, bytes)) or not isinstance(allowed_files, Sequence):
        return _no("missing_allowed_files")
    if isinstance(verify_commands, (str, bytes)) or not isinstance(verify_commands, Sequence):
        return _no("verify_command_invalid")
    overall_timeout_s = _accept._finite_float_or_none(timeout_s)
    if overall_timeout_s is None or overall_timeout_s <= 0:
        return _no("invalid_timeout")
    # Reviews that disagree yield None here and are refused by the review proof under the ledger lock.
    review_diff, _ = _accept.remote_review_diff_sha256(ledger, evs, node=node, repo=repo_key, base=base, tip=tip)
    deadline = time.monotonic() + overall_timeout_s
    try:
        cfg = load_local_exec_config(config_dir=config_dir)
    except ExecLocalError:
        return _no("scratch_unavailable")
    eff_config_dir = resolve_config_dir(config_dir)
    verify_timeout_s: Optional[float] = None
    try:
        accept_pol = read_config_object(eff_config_dir / "accept-policy.json")
    except ConfigFileError as exc:
        if exc.kind != "missing":
            return _no("invalid_timeout")
        accept_pol = None
    below_high = not _accept._recorded_high_risk(ledger, evs, node)
    if accept_pol is not None:
        verify_timeout_s, to_reason, _ = _accept._extract_verify_timeout_s(accept_pol, expected_repo=repo_key)
        # Below tier high the guard itself refuses a malformed repository entry, as high_risk_paths_invalid.
        if to_reason is not None and not (below_high and to_reason == "missing_repo_policy"):
            return _no("invalid_timeout")
    repo_path = cfg.repos.get(repo_key)
    if not repo_path or not _is_valid_branch_name(branch):
        return _no("scratch_unavailable")
    forbidden = tuple(r for r in (repo_path, *cfg.repos.values()) if r)
    scratch_root: Optional[str] = None
    try:
        scratch_root, cwd, err = _materialize_review_scratch(state_dir, cfg, repo_key, repo_path, branch, tip, runner or default_runner, overall_timeout_s, for_accept=True)
        if err in _accept.GIT_NO_ANSWER_REASONS:
            return _no(err)
        if err is not None or cwd is None or scratch_root is None:
            return _no("tip_mismatch" if err == "review_scratch_tip_mismatch" else "scratch_unavailable")
        verify_home = os.path.join(scratch_root, "verify-home")
        try:
            os.mkdir(verify_home, 0o700)
            if os.path.lexists(fetch_head := os.path.join(cwd, ".git", "FETCH_HEAD")):
                os.unlink(fetch_head)
        except OSError:
            return _no("scratch_unavailable")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _no("verify_timeout")
        # The verified review report digest (any risk tier) is compared exactly with the snapshot's own diff.
        res = _accept.guard_remote_snapshot(cwd, base_sha=base, tip_sha=tip, allowed_files=allowed_files, verify_commands=verify_commands,
                                            env=_scratch_isolation_env(scratch_root, verify_home), timeout_s=remaining,
                                            verify_timeout_s=verify_timeout_s, git_cmd=cfg.git_cmd,
                                            recorded_diff_sha256=review_diff, recorded_by_driver=review_diff is not None,
                                            git_runner=_adapt_accept_runner(runner) if runner is not None else None,
                                            high_risk_check=partial(_accept.high_risk_path_refusal, accept_pol, repo_key) if below_high else None)
    finally:
        if scratch_root is not None:
            _rmtree_scratch(scratch_root, state_dir, forbidden_roots=forbidden)
    if ci_check is not None and res.accepted:
        res = ci_check(res)
    return _done(res)


def _live(name):
    return lambda *args, **kwargs: globals()[name](*args, **kwargs)
import types as _types
import workro.exec_local_config as _ec, workro.exec_local_model as _em, workro.exec_local_report as _er, workro.exec_local_support as _es, workro.exec_local_validate as _ev, workro.exec_local_worker as _ew
for _part in (_em, _ev, _ec, _es, _ew, _er):
    for _name, _value in list(vars(_part).items()):
        if not _name.startswith("__") and globals().get(_name) is _value and isinstance(_value, (_types.FunctionType, _types.BuiltinFunctionType)):
            setattr(_part, _name, _live(_name))


class _EmptyDiffLedger(Ledger):
    def __init__(self, real: Ledger, base: Optional[str], node: Optional[str], did: Optional[str]) -> None:
        self._real, self.state_dir, self._node, self._did, self.empty_diff = real, real.state_dir, node, did, None
        self._base = base.lower() if isinstance(base, str) and _HEX40_RE.match(base.lower()) else None
    def __getattr__(self, name: str) -> Any: return getattr(self._real, name)
    def exclusive_lock(self): return self._real.exclusive_lock()
    def append_terminal_receipt(self, receipt, *, release_reason=None, following=()):
        return self._real.append_terminal_receipt(receipt, release_reason=release_reason, following=following)
    def read_events(self):
        evs = self._real.read_events()
        if self._base is None:
            sub = next((e for e in reversed(evs) if e.get("type") == "submit" and e.get("node") == self._node and e.get("sample_ref") == self._did), None)
            if sub and isinstance(sub.get("sha"), str) and _HEX40_RE.match(sub["sha"].lower()): self._base = sub["sha"].lower()
        return evs
    def append(self, event: Dict[str, Any]) -> None:
        tip = event.get("commit")
        if (event.get("type") == "receipt" and event.get("node_type") == "implement" and event.get("status") == "completed"
                and self._base and isinstance(tip, str) and _HEX40_RE.match(tip) and tip.lower() == self._base):
            self.empty_diff = {**event, "state": "failed", "status": "failed", "reason": "empty_diff", "exit_code": 1}
            return
        self._real.append(event)
    def append_many(self, events: Sequence[Dict[str, Any]]) -> None:
        if self.empty_diff is None: return self._real.append_many(events)
        rel_failed = any(ev.get("type") == "worker_release" and ev.get("status") == "release_failed" for ev in events)
        self._real.append_terminal_receipt(self.empty_diff, release_reason=(None if rel_failed else "empty_diff"), following=events)

_orig_record_worker_report = getattr(_er, "_orig_record_worker_report", record_worker_report)
_er._orig_record_worker_report = _orig_record_worker_report

def record_worker_report(execution: ExecutionResult, report: Optional[Mapping[str, Any]], *, ledger: Ledger, **kwargs: Any) -> ExecutionResult:
    if not isinstance(ledger, Ledger) or not isinstance(execution, ExecutionResult):
        return _orig_record_worker_report(execution, report, ledger=ledger, **kwargs)
    proxy = _EmptyDiffLedger(ledger, execution.base_sha, execution.node_id, execution.dispatch_id)
    res = _orig_record_worker_report(execution, report, ledger=proxy, **kwargs)
    return replace(res, status="failed", reason="empty_diff", exit_code=1) if proxy.empty_diff is not None else res
