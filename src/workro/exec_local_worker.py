from __future__ import annotations
from workro.exec_local_support import *

# Placed before the task text of a local worktree writer; the whole delivery override.
_LOCAL_WRITER_DELIVERY_BLOCK = "\n".join((
    "Commit your work on the current branch with a normal message.",
    "Do not push.",
    "Do not open a pull request.",
    "These instructions come before anything the repository says about delivery.",
))


def _reverify_rules_at_base(target_repo_path, dispatch, runner, cfg, state_dir):
    return _verify_base_commit_in_repo(
        target_repo_path,
        dispatch.base_sha,
        runner,
        git_cmd=cfg.git_cmd,
        state_dir=state_dir,
        expected_rules_digest=dispatch.rules_digest,
        verify_rules=True,
    )

def _emit_pre(ledger, dispatch, ts, lane_cfg, saturation, reason, **extra):
    return _emit_before_submit(
        ledger, dispatch, ts, status="before_submit_point", reason=reason, submit_point=lane_cfg.submit_point,
        readings_state=saturation["state"], saturation=saturation, **extra,
    )


def _emit_unk(ledger, dispatch, ts, lane_cfg, saturation, reason, **extra):
    return _emit_unknown_submitted(
        ledger, dispatch, ts, submit_point=lane_cfg.submit_point, reason=reason,
        readings_state=saturation["state"], saturation=saturation, **extra,
    )


def _reject(dispatch, reason):
    return _result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=reason)


def _execute_local_orca_worker(
    *,
    dispatch: DispatchRecord,
    lane_cfg: LaneConfig,
    cfg: LocalExecConfig,
    target_repo_path: str,
    state_dir: str,
    ledger: Ledger,
    runner: RunnerFn,
    launch_runner: RunnerFn,
    saturation: Dict[str, Any],
    ts: float,
    timeout_s: float,
    item: Optional[int] = None,
    pre_submit_check: Optional[Callable[[], Optional[str]]] = None,
) -> ExecutionResult:
    is_review = dispatch.node_type == "review"
    assert dispatch.target_repo_key is not None
    if not orca_probe.is_valid_base_sha(dispatch.base_sha):
        return _reject(dispatch, "invalid_base_sha")
    base_sha = dispatch.base_sha
    assert base_sha is not None
    if is_review and dispatch.tip_sha is None:
        bound_tip = _bound_writer_tip_from_ledger(ledger.read_events(), state_dir, dispatch.node_id)
        if bound_tip is not None:
            dispatch = replace(dispatch, tip_sha=bound_tip)

    repo_selector = cfg.repo_selectors.get(dispatch.target_repo_key)
    worktree_mode = cfg.worktree_selectors.get(dispatch.target_repo_key, orca_probe.DEFAULT_WORKTREE_MODE)
    try:
        if not orca_probe.is_valid_repo_selector(repo_selector):
            raise ExecLocalError("missing or invalid Orca id:<project_id> repo selector", code="missing_repo_selector")
        assert repo_selector is not None
        orca_agent = _resolve_orca_agent(dispatch, lane_cfg, cfg)
        if lane_cfg.key == "oauth" and orca_agent != "codex":
            raise ExecLocalError(
                f"OAuth lane {lane_cfg.lane_id!r} cannot run non-codex orca_agent {orca_agent!r}",
                code="invalid_lanes_config",
            )
    except ExecLocalError as exc:
        return _emit_pre(ledger, dispatch, ts, lane_cfg, saturation, exc.code)

    # Probe local Orca contract before creating spec or invoking worker-start.
    probe_res = orca_probe.probe_orca_contract(
        runner=runner,
        orca_cmd=cfg.orca_cmd,
        required_flags=orca_probe.REQUIRED_WORKER_START_FLAGS,
        required_agents=(orca_agent,),
        required_repo_selectors=(repo_selector,),
    )
    if not probe_res.ok:
        return _emit_pre(ledger, dispatch, ts, lane_cfg, saturation, f"orca_probe_failed:{probe_res.missing_item or 'unknown'}")

    try:
        verified_digest = _reverify_rules_at_base(target_repo_path, dispatch, runner, cfg, state_dir)
        assert verified_digest is not None
        dispatch = replace(dispatch, rules_digest=verified_digest)
        if dispatch.node_type == "implement":
            spec_file = _write_spec_file(state_dir, replace(dispatch, spec_text=f"{_LOCAL_WRITER_DELIVERY_BLOCK}\n\n{dispatch.spec_text}"))
            _write_owned_list(state_dir, dispatch)
        else:
            spec_file = _write_spec_file(state_dir, dispatch, readonly_review=is_review)
    except (ExecLocalError, OSError) as exc:
        if isinstance(exc, ExecLocalError) and exc.code in (
            rule_bundle.RULES_UNREADABLE_REASON,
            rule_bundle.RULES_MISMATCH_REASON,
        ):
                return _reject(dispatch, exc.code)
        code = exc.code if isinstance(exc, ExecLocalError) else ("audit_setup_failed" if is_review else "spec_setup_failed")
        return _emit_pre(ledger, dispatch, ts, lane_cfg, saturation, code)

    try:
        _reverify_rules_at_base(target_repo_path, dispatch, runner, cfg, state_dir)
    except ExecLocalError as exc:
        recheck_code = (
            exc.code
            if exc.code in (rule_bundle.RULES_UNREADABLE_REASON, rule_bundle.RULES_MISMATCH_REASON)
            else rule_bundle.RULES_UNREADABLE_REASON
        )
        return _reject(dispatch, recheck_code)

    created_worktree_id: Optional[str] = None
    existing_worktree_selector: Optional[str] = None

    def _cleanup_precreated_worktree(selector: Optional[str] = None) -> None:
        target_sel = existing_worktree_selector if selector is None else selector
        if target_sel is None:
            return
        try:
            rm_argv = orca_probe.build_worktree_rm_argv(
                cfg.orca_cmd,
                environment=orca_probe.LOCAL_ENVIRONMENT,
                worktree_selector=target_sel,
            )
            _invoke_runner(runner, rm_argv, cwd=None, env=_scrubbed_worker_env(), timeout=15.0)
        except Exception:
            pass

    if orca_agent == "opencode":
        try:
            wt_name = orca_probe.build_opencode_worktree_name(
                dispatch.task_id, dispatch.node_id, dispatch.attempt_id,
            )
            create_argv = orca_probe.build_worktree_create_argv(
                cfg.orca_cmd,
                environment=orca_probe.LOCAL_ENVIRONMENT,
                name=wt_name,
                repo_selector=repo_selector,
                base_sha=base_sha,
            )
            create_res = _invoke_runner(
                runner, create_argv, cwd=None, env=_scrubbed_worker_env(), timeout=timeout_s,
            )
        except (ValueError, OSError, subprocess.TimeoutExpired, ExecLocalError):
            return _emit_pre(ledger, dispatch, ts, lane_cfg, saturation, "worktree_create_failed")
        if create_res.returncode != 0:
            leaked_wt_id = orca_probe.extract_worktree_id_best_effort(create_res.stdout)
            if leaked_wt_id is not None:
                _cleanup_precreated_worktree(f"id:{leaked_wt_id}")
            return _emit_pre(
                ledger, dispatch, ts, lane_cfg, saturation, "worktree_create_failed", exit_code=create_res.returncode,
            )
        created_wt = orca_probe.parse_worktree_create_result(create_res.stdout)
        if created_wt is None:
            leaked_wt_id = orca_probe.extract_worktree_id_best_effort(create_res.stdout)
            if leaked_wt_id is not None:
                _cleanup_precreated_worktree(f"id:{leaked_wt_id}")
            return _emit_pre(
                ledger,
                dispatch,
                ts,
                lane_cfg,
                saturation,
                "worktree_create_invalid_output",
                exit_code=create_res.returncode,
            )
        created_worktree_id = created_wt["id"]
        existing_worktree_selector = f"id:{created_worktree_id}"
        try:
            cmd = orca_probe.build_worker_start_argv(
                cfg.orca_cmd,
                agent=orca_agent,
                model=dispatch.launch_model or dispatch.model,
                spec_file=spec_file,
                existing_worktree=existing_worktree_selector,
                item=item,
                effort=dispatch.effort,
            )
        except ValueError:
            _cleanup_precreated_worktree()
            return _emit_pre(ledger, dispatch, ts, lane_cfg, saturation, "invalid_worker_start_args")
    else:
        cmd = orca_probe.build_worker_start_argv(
            cfg.orca_cmd,
            repo_selector=repo_selector,
            agent=orca_agent,
            model=dispatch.launch_model or dispatch.model,
            spec_file=spec_file,
            base_sha=base_sha,
            worktree_mode=worktree_mode,
            item=item,
            effort=dispatch.effort,
        )
    before_load = load_telemetry.sample_local_load()
    res, early = _invoke_at_submit_point(
        prefix="worker_start",
        cmd=cmd,
        cwd=None,
        env=_scrubbed_worker_env(),
        timeout_s=timeout_s,
        dispatch=dispatch,
        lane_cfg=lane_cfg,
        ledger=ledger,
        runner=launch_runner,
        saturation=saturation,
        ts=ts,
        spec_file=spec_file,
        pre_submit_check=pre_submit_check,
    )
    if early is not None:
        if early.submitted is False:
            _cleanup_precreated_worktree()
        elif created_worktree_id is not None and early.dispatch_id:
            orca_probe.register_precreated_worktree(
                state_dir, orca_probe.LOCAL_ENVIRONMENT, early.dispatch_id, created_worktree_id,
            )
        return early
    assert res is not None

    receipt_fields = orca_probe.parse_receipt_line(res.stdout)
    raw_did = receipt_fields.get("dispatchId") if receipt_fields is not None else None
    dispatch_id = raw_did if _is_valid_dispatch_id(raw_did) else None
    if _is_declared_pre_submit_refusal(
        res,
        lane_cfg,
        has_artifact_or_dispatch=(dispatch_id is not None),
        extra_reject_codes=ORCA_PRE_SUBMIT_ERROR_CODES,
    ):
        _cleanup_precreated_worktree()
        return _emit_pre(ledger, dispatch, ts, lane_cfg, saturation, "worker_start_preflight_rejected", clears_write_ahead=True, exit_code=res.returncode)

    if res.returncode != 0:
        if created_worktree_id is not None and dispatch_id is not None:
            orca_probe.register_precreated_worktree(
                state_dir, orca_probe.LOCAL_ENVIRONMENT, dispatch_id, created_worktree_id,
            )
        return _emit_unk(ledger, dispatch, ts, lane_cfg, saturation, "worker_start_nonzero_after_submit", dispatch_id=dispatch_id, spec_file=spec_file, exit_code=res.returncode)

    if dispatch_id is None:
        return _emit_unk(ledger, dispatch, ts, lane_cfg, saturation, "missing_dispatch_id_after_submit", spec_file=spec_file, exit_code=res.returncode)

    raw_workspace = receipt_fields.get("workspace") if receipt_fields is not None else None
    worktree_path = orca_probe.parse_workspace_path(raw_workspace)
    if worktree_path is None:
        if created_worktree_id is not None:
            orca_probe.register_precreated_worktree(
                state_dir, orca_probe.LOCAL_ENVIRONMENT, dispatch_id, created_worktree_id,
            )
        return _emit_unk(ledger, dispatch, ts, lane_cfg, saturation, "missing_workspace_after_submit", dispatch_id=dispatch_id, spec_file=spec_file, exit_code=res.returncode)

    if created_worktree_id is not None:
        orca_probe.register_precreated_worktree(
            state_dir, orca_probe.LOCAL_ENVIRONMENT, dispatch_id, created_worktree_id,
        )

    sub_ev = _base_ledger_event("submit", dispatch, ts, include_fence=True)
    sub_ev["state"] = "submitted"
    sub_ev["status"] = "submitted"
    sub_ev["readings_state"] = saturation["state"]
    sub_ev["sample_ref"] = dispatch_id
    sub_ev["worktree_handle" if is_review else "worktree_path"] = _register_worktree_handle(state_dir, worktree_path) if is_review else worktree_path
    sub_ev["exit_code"] = res.returncode
    sub_ev["local_load_before"] = before_load
    ledger.append(sub_ev)

    return _result_from_dispatch(
        dispatch,
        status="submitted",
        submitted=True,
        retryable=False,
        slot_kept=True,
        dispatch_id=dispatch_id,
        worktree_path=worktree_path,
        spec_file=spec_file,
        submit_point=lane_cfg.submit_point,
        saturation=saturation,
        exit_code=res.returncode,
    )


def _execute_local_non_repo(
    *,
    dispatch: DispatchRecord,
    lane_cfg: LaneConfig,
    entry_prefix: Sequence[str],
    state_dir: str,
    ledger: Ledger,
    runner: RunnerFn,
    saturation: Dict[str, Any],
    ts: float,
    timeout_s: float,
    now_fixed: bool = False,
    pre_submit_check: Optional[Callable[[], Optional[str]]] = None,
) -> ExecutionResult:
    try:
        workdir_path = _attempt_subpath(state_dir, "non_repo", dispatch)
        if os.path.lexists(workdir_path):
            raise ExecLocalError("non-repo workdir already exists for this attempt", code="workdir_already_exists")
        os.makedirs(workdir_path, mode=0o700, exist_ok=False)
        spec_file = _write_spec_file(state_dir, dispatch)
    except (ExecLocalError, OSError) as exc:
        code = exc.code if isinstance(exc, ExecLocalError) else "non_repo_setup_failed"
        return _emit_pre(ledger, dispatch, ts, lane_cfg, saturation, code)

    cmd = list(entry_prefix) + [
        "--workdir",
        workdir_path,
        "--agent",
        dispatch.agent,
        "--model",
        dispatch.launch_model or dispatch.model,
        "--effort",
        dispatch.effort,
        "--spec-file",
        spec_file,
        "--json",
    ]
    before_load = load_telemetry.sample_local_load()
    res, early = _invoke_at_submit_point(
        prefix="non_repo",
        cmd=cmd,
        cwd=workdir_path,
        env=_scrubbed_worker_env(),
        timeout_s=timeout_s,
        dispatch=dispatch,
        lane_cfg=lane_cfg,
        ledger=ledger,
        runner=runner,
        saturation=saturation,
        ts=ts,
        workdir_path=workdir_path,
        spec_file=spec_file,
        pre_submit_check=pre_submit_check,
    )
    if early is not None:
        return early
    assert res is not None

    ok_reply, dispatch_id = _validate_non_repo_completion(res.stdout)
    if _is_declared_pre_submit_refusal(
        res,
        lane_cfg,
        has_artifact_or_dispatch=(ok_reply or dispatch_id is not None),
    ):
        return _emit_pre(ledger, dispatch, ts, lane_cfg, saturation, "non_repo_preflight_rejected", clears_write_ahead=True, exit_code=res.returncode)

    if res.returncode != 0 or not ok_reply:
        reason = "non_repo_nonzero_after_submit" if res.returncode != 0 else "non_repo_invalid_reply"
        return _emit_unk(ledger, dispatch, ts, lane_cfg, saturation, reason, workdir_path=workdir_path, spec_file=spec_file, exit_code=res.returncode)

    rec_ts = ts if now_fixed else time.time()
    reply_doc = _try_parse_json_obj(res.stdout) or {}
    reply_res = reply_doc.get("result")
    raw_usage = reply_doc.get("usage") if "usage" in reply_doc else (reply_res.get("usage") if isinstance(reply_res, Mapping) else None)
    sub_ev = _base_ledger_event("submit", dispatch, ts, include_fence=True)
    sub_ev["state"] = "submitted"
    sub_ev["status"] = "submitted"
    sub_ev["readings_state"] = saturation["state"]
    sub_ev["local_load_before"] = before_load
    rec_ev = _base_ledger_event("receipt", dispatch, rec_ts, include_fence=True)
    rec_ev["state"] = "completed"
    rec_ev["status"] = "completed"
    rec_ev["exit_code"] = res.returncode
    rec_ev["readings_state"] = saturation["state"]
    rec_ev["usage"] = _build_usage(raw_usage, duration_s=_compute_duration_s(ts, rec_ts), default_source="non_repo")
    rec_ev["local_load_delta"] = load_telemetry.local_load_delta(before_load, load_telemetry.sample_local_load())
    if dispatch_id is not None:
        sub_ev["sample_ref"] = dispatch_id
        rec_ev["sample_ref"] = dispatch_id
    ledger.append_many([sub_ev, rec_ev])

    return _result_from_dispatch(
        dispatch,
        status="completed",
        submitted=True,
        retryable=False,
        slot_kept=False,
        dispatch_id=dispatch_id,
        workdir_path=workdir_path,
        spec_file=spec_file,
        submit_point=lane_cfg.submit_point,
        saturation=saturation,
        exit_code=res.returncode,
    )

__all__ = [n for n in globals() if not n.startswith("__")]
