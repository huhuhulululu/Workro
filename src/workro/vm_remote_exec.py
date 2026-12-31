"""VM free writer remote execution subsystem extracted from remote_dispatch."""
from __future__ import annotations

import dataclasses
import importlib
import os
import sys
import tempfile
import time
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import accept, exec_local, ledger as _ledger, load_telemetry, orca_probe, policy, vm_adapter


_ORIG_SYMS: Dict[str, Any] = {}
_MISSING = object()


def _rd():
    rd = sys.modules.get("workro.remote_dispatch")
    if rd is None:
        from . import remote_dispatch as rd
    return rd


def _rd_attr(name: str) -> Any:
    """Resolve `name` while honoring patches on either `workro.remote_dispatch` or this module."""
    rd = sys.modules.get("workro.remote_dispatch")
    if name in _ORIG_SYMS:
        if rd is not None:
            rd_val = getattr(rd, name, _MISSING)
            if rd_val is not _MISSING and rd_val is not _ORIG_SYMS[name]:
                return rd_val
        return globals()[name]
    if rd is None:
        rd = _rd()
    return getattr(rd, name)


def _lazy_mod(name: str) -> Any:
    rd = sys.modules.get("workro.remote_dispatch")
    if rd is not None and hasattr(rd, name):
        return getattr(rd, name)
    return importlib.import_module(f".{name}", __package__)


VM_FREE_PLACEMENT = "vm_free"
VM_WRITER_SUBMIT_POINT = "vm_writer_lease_acquired"
_VM_WRITER_TIMEOUT_REASON = "vm_submit_timeout"
# VMWriterResult statuses reached before any VM was leased; the provider text that comes with them is
# sanitized before it reaches the ledger.
_VM_WRITER_STATUS_REASONS = MappingProxyType({
    "denied": "vm_acquire_denied",
    "cooling_down": "vm_acquire_cooling_down",
    "unknown": "vm_acquire_unconfirmed",
    "breaker_open": "vm_plane_breaker_open",
    "breaker_tripped": "vm_plane_breaker_open",
    "refused": "vm_unsuitable",
    "timeout": "vm_writer_timeout",
    "terminated": "vm_writer_terminated",
    "failed": "vm_writer_failed",
    "rejected": "vm_writer_rejected",
    "reviewed": "vm_writer_failed",
})
_VM_WRITER_UNCERTAIN_STATUSES = frozenset({"breaker_tripped", "terminated"})
_VM_COLLECT_PLACEMENTS = frozenset({VM_FREE_PLACEMENT, "vm_pro"})
_VM_WRITER_BINDING_PREFIX = "vm_writer:"


def _uses_vm_free_writer(dispatch: exec_local.DispatchRecord, placement: Optional[str]) -> bool:
    return placement == _rd_attr("VM_FREE_PLACEMENT") and dispatch.node_type == "implement"


class _VMWriterRunLease(vm_adapter.VMLeaseAdapter):
    """Track create and release outcomes across the writer's lease lifecycle.

    An acquire that answered rc 5 comes back as breaker_tripped without a lease
    although the VM may exist."""

    acquire_started = False
    last_acquire: Optional[vm_adapter.LeaseResult] = None
    last_release: Optional[vm_adapter.LeaseResult] = None

    def acquire(self, args=(), **kwargs):
        self.acquire_started, self.last_acquire = True, None
        res = super().acquire(args, **kwargs)
        self.last_acquire = res
        return res

    def release(self, lease, args=(), **kwargs):
        self.last_release = None
        res = super().release(lease, args, **kwargs)
        self.last_release = res
        return res

    def vm_state(self, res: vm_adapter.VMWriterResult) -> Tuple[bool, bool]:
        """(leased, uncertain): uncertain when an acquire did not answer clearly or a leased VM's release is unconfirmed.

        breaker_tripped (acquire or run exit 5) and terminated (SIGTERM mid-call) without a contract
        lease and without a confirmed release are uncertain whatever the acquire body said: exit 5
        is the provider's ambiguous-create answer, so the VM may exist."""
        acq = self.last_acquire
        leased = res.contract_lease is not None or (acq is not None and acq.status == "leased")
        released = res.released or (self.last_release is not None and self.last_release.status == "released")
        if leased:
            return True, not released
        if res.status in _rd_attr("_VM_WRITER_UNCERTAIN_STATUSES") and not released:
            return False, True
        return False, self.acquire_started and (acq is None or acq.status == "unknown")


def _vm_writer_components(config_dir, repo_path: str, state_dir: str):
    """Lease adapter, plane breaker and writer adapter for the vm_free writer lane."""
    os_mod = _rd_attr("os")
    vm_mod = _rd_attr("vm_adapter")
    lease_cls = _rd_attr("_VMWriterRunLease")
    lease = lease_cls(
        config_dir=config_dir,
        env=dict(os_mod.environ, PROVIDER_REPO=repo_path),
        env_allowlist=vm_mod.KEYLESS_ENV_ALLOWLIST,
    )
    lease._validated_entry()
    breaker = vm_mod.VMPlaneBreaker(state_base=state_dir)
    return lease, breaker, vm_mod.VMWriterAdapter(lease_adapter=lease, breaker=breaker)


def _vm_provider_text(*values: Any) -> str:
    """Provider reason/error text through the existing vm_accept sanitizer (one bounded, redacted line)."""
    dispatch_mod = _lazy_mod("dispatch")
    texts = [v for v in values if isinstance(v, str) and v.strip()]
    return dispatch_mod._vm_accept_error({"reason": texts[0] if texts else None, "error": texts[1] if len(texts) > 1 else None})


def _vm_ledger_reason(code: str, detail: str) -> str:
    dispatch_mod = _lazy_mod("dispatch")
    return dispatch_mod._vm_receipt_reason(code, detail)


def _ensure_vm_pinned_base(
    lcfg,
    repo_path: str,
    push_url: str,
    base_sha: str,
    *,
    state_dir: str,
    git_runner,
    timeout_s: float,
) -> bool:
    """Make the pinned base commit readable in the checkout the tarball builder reads.

    A base that is already a local commit is used as is. Otherwise the exact commit is fetched from
    the configured push URL into repo_path's object store: no refs or FETCH_HEAD are written, hooks
    are off, objects are fsck-checked and push credentials stay scoped to a scratch HOME."""
    cursor_cloud = _lazy_mod("cursor_cloud")
    probe_mod = _rd_attr("orca_probe")
    os_mod = _rd_attr("os")
    tempfile_mod = _rd_attr("tempfile")
    accept_mod = _rd_attr("accept")
    if not (probe_mod.is_valid_base_sha(base_sha) and base_sha.strip("0")):
        return False
    fn, git = cursor_cloud._wrap_git_runner(git_runner), lcfg.git_cmd
    parent = os_mod.path.join(state_dir, "vm_fetch_scratch")
    os_mod.makedirs(parent, mode=0o700, exist_ok=True)
    repo_roots = tuple(lcfg.repos.values())
    with tempfile_mod.TemporaryDirectory(prefix="base-", dir=parent) as tmp:
        scratch = os_mod.path.realpath(tmp)
        home = os_mod.path.join(scratch, "home")
        os_mod.mkdir(home, 0o700)
        if cursor_cloud._in_repo(scratch, repo_roots):
            return False
        env = cursor_cloud._git_env(home, scratch)
        ok = lambda pair: not pair[1] and pair[0] is not None and pair[0].returncode == 0
        has_commit = lambda: ok(
            accept_mod._invoke_runner(
                fn,
                [git, "-C", repo_path, "-c", f"core.hooksPath={os_mod.devnull}", "cat-file", "-e", f"{base_sha}^{{commit}}"],
                cwd=home,
                env=env,
                timeout=timeout_s,
            )
        )
        if has_commit():
            return True
        cred_args, fetch_env, cred_err = cursor_cloud._remote_git_opts(
            push_url, lcfg.push_credential, home, scratch, (*repo_roots, scratch)
        )
        if cred_err:
            return False
        fetched = accept_mod._invoke_runner(
            fn,
            [
                git,
                "-C",
                repo_path,
                "-c",
                f"core.hooksPath={os_mod.devnull}",
                "-c",
                "protocol.ext.allow=never",
                "-c",
                "transfer.fsckObjects=true",
                *cred_args,
                "fetch",
                "--no-tags",
                "--no-write-fetch-head",
                "--",
                push_url,
                base_sha,
            ],
            cwd=home,
            env=fetch_env,
            timeout=timeout_s,
        )
        return ok(fetched) and has_commit()


def _derived_vm_writer_data_level(
    dispatch: exec_local.DispatchRecord,
    handover: Optional[Mapping[str, Any]],
    node: Optional[Mapping[str, Any]],
    events: Sequence[Mapping[str, Any]],
    *,
    config_dir: Any = None,
    state_dir: Optional[str] = None,
) -> Any:
    """Derive the effective data_level for vm_free writer_task from handover/node/events and current policy."""
    cli = _lazy_mod("cli")
    policy_mod = _rd_attr("policy")

    levels: List[str] = []
    if isinstance(handover, Mapping):
        if "graph" in handover:
            try:
                lv = cli._effective_handover_data_level(cli._handover_record(handover, state_dir), handover)
            except (OSError, ValueError, KeyError, TypeError, cli.GraphError):
                return None
            if type(lv) is not str or lv not in policy_mod.VALID_DATA_LEVELS:
                return lv
            levels.append(lv)
        elif "data_level" in handover:
            lv = handover["data_level"]
            if type(lv) is not str or lv not in policy_mod.VALID_DATA_LEVELS:
                return lv
            levels.append(lv)
    if isinstance(node, Mapping):
        if "data_level" in node:
            lv = node["data_level"]
            if type(lv) is not str or lv not in policy_mod.VALID_DATA_LEVELS:
                return lv
            levels.append(lv)
        if (nd := cli._data_restriction_level(node.get("data"))) is not None:
            levels.append(nd)
    nids = {x for x in (dispatch.node_id, handover.get("node") if isinstance(handover, Mapping) else None) if x}
    for ev in events:
        if ev.get("type") in ("handover", "graph_accepted") and ev.get("node") in nids and "data_level" in ev:
            lv = ev["data_level"]
            if type(lv) is not str or lv not in policy_mod.VALID_DATA_LEVELS:
                return lv
            levels.append(lv)
    merged, _, _ = policy_mod.load_repo_policy_checked(config_dir=config_dir)
    if merged is None:
        return policy_mod._stricter_data_level(*levels) if any(lv in ("local_only", "phi") for lv in levels) else None
    pdec = policy_mod.classify_repo_policy(dispatch.target_repo_key, merged)
    if pdec.policy_level in policy_mod.VALID_DATA_LEVELS:
        levels.append(pdec.policy_level)
    else:
        return policy_mod._stricter_data_level(*levels) if any(lv in ("local_only", "phi") for lv in levels) else None
    return policy_mod._stricter_data_level(*levels)


def _execute_vm_free_writer(
    dispatch: exec_local.DispatchRecord,
    *,
    placement: str,
    ledger: _ledger.Ledger,
    handover=None,
    node=None,
    purpose=None,
    config_dir=None,
    git_runner=None,
    now=None,
    clock: Optional[Callable[[], float]] = None,
    timeout_s=None,
    pre_submit_check=None,
    monotonic: Optional[Callable[[], float]] = None,
) -> exec_local.ExecutionResult:
    """vm_free implement writer: the orca-remote lane steps, with a leased free VM as the worker."""
    vm_writer_cmd = _lazy_mod("vm_writer_cmd")
    vm_mod = _rd_attr("vm_adapter")
    exec_mod = _rd_attr("exec_local")
    ledger_mod = _rd_attr("_ledger")
    accept_mod = _rd_attr("accept")
    load_mod = _rd_attr("load_telemetry")
    probe_mod = _rd_attr("orca_probe")
    dc_mod = _rd_attr("dataclasses")
    os_mod = _rd_attr("os")
    time_mod = _rd_attr("time")
    done_fn = _rd_attr("_done")
    timeout_reason = _rd_attr("_VM_WRITER_TIMEOUT_REASON")
    vm_free_placement = _rd_attr("VM_FREE_PLACEMENT")
    vm_submit_point = _rd_attr("VM_WRITER_SUBMIT_POINT")

    if (lm := _rd_attr("_launch_model_err")(dispatch, config_dir)):
        return done_fn(dispatch, "rejected", lm)
    eff_timeout = vm_mod.VM_WRITER_DEFAULT_DEADLINE_S if timeout_s is None else timeout_s
    eff_purpose = purpose if purpose is not None else ((node.get("purpose") if isinstance(node, Mapping) and node.get("purpose") is not None else None) or f"{dispatch.node_type}:{dispatch.node_id}")
    with ledger.exclusive_lock():
        block = exec_mod._check_ledger_dispatch_allowed(ledger, dispatch)
        events = [] if block == "ledger_unreadable" else ledger.read_events()
        eff_base = (node.get("base") if isinstance(node, Mapping) and node.get("base") is not None else None) or dispatch.base_sha
        policy_err, initial_policy_snap = _rd_attr("_remote_placement_policy_error")(dispatch, placement, handover, node, config_dir)
        err = _rd_attr("_remote_pre_gate")(
            dispatch,
            placement=placement,
            block=block,
            handover=handover,
            node=node,
            events=events,
            eff_timeout=eff_timeout,
            eff_base=eff_base,
            eff_purpose=eff_purpose,
            policy_err=policy_err,
            before_files=None,
            terminal_reason="vm_submit_unknown",
            pre_submit_check=pre_submit_check,
        )
        if err:
            return done_fn(dispatch, "rejected", err, slot_kept=(err == block and block != "ledger_unreadable"))
        # Validation before any write: push URL, branch, VM task id, verify commands, local repo, VM entry.
        try:
            lcfg = exec_mod.load_local_exec_config(config_dir=config_dir)
        except exec_mod.ExecLocalError as exc:
            return done_fn(dispatch, "rejected", exc.code)
        push_url = lcfg.repo_push_urls.get(dispatch.target_repo_key)
        if push_url is None:
            return done_fn(dispatch, "rejected", "missing_push_url")
        branch_out = f"workro/{_rd_attr('_cloud_task')(dispatch.task_id, dispatch.attempt_id)}"
        if bad := (vm_mod._validate_push_url(push_url) or vm_mod._validate_branch_out(branch_out)):
            return done_fn(dispatch, "rejected", bad)
        try:
            vm_task_id = vm_mod.build_vm_task_id(dispatch.task_id, attempt=dispatch.attempt_id, fence=dispatch.fence or 1)
        except ValueError:
            return done_fn(dispatch, "rejected", "invalid_task_id")
        # The same source and order as the prompt header (_compose_remote_prompt), so they cannot diverge.
        verify = _rd_attr("_remote_verify_commands")(handover, node)
        if not verify:
            return done_fn(dispatch, "rejected", "missing_verify_commands")
        if not vm_mod.valid_vm_verify_commands(verify) or any(exec_mod._contains_secret_shape(cmd) for cmd in verify):
            return done_fn(dispatch, "rejected", "invalid_verify_commands")
        try:
            suite_cmd = vm_writer_cmd.build_vm_writer_suite_cmd(verify)
        except ValueError:
            return done_fn(dispatch, "rejected", "invalid_verify_commands")
        writer_task = {
            "type": "implement",
            "repo": dispatch.target_repo_key,
            "verify_commands": list(verify),
            "data_level": _rd_attr("_derived_vm_writer_data_level")(
                dispatch, handover, node, events, config_dir=config_dir, state_dir=ledger.state_dir,
            ),
        }
        suitability = vm_mod.check_vm_suitability(writer_task, config_dir=config_dir)
        if not suitability.suitable:
            return done_fn(dispatch, "rejected", suitability.reason or "vm_unsuitable")
        repo_path = lcfg.repos.get(dispatch.target_repo_key)
        if not isinstance(repo_path, str) or not os_mod.path.isabs(repo_path) or not os_mod.path.isdir(repo_path):
            return done_fn(dispatch, "rejected", "missing_repo")
        try:
            state_dir = ledger_mod.resolve_state_dir(ledger.state_dir)
            lease, breaker, writer = _rd_attr("_vm_writer_components")(config_dir, repo_path, state_dir)
        except ledger_mod.LedgerError:
            return done_fn(dispatch, "rejected", "state_dir_inside_git_work_tree")
        except (ValueError, OSError):
            return done_fn(dispatch, "rejected", "vm_entry_failed")
        expected_launch_group: Optional[str] = None
        if exec_mod._is_deepseek_dispatch(model=dispatch.model, family=dispatch.family, lane=dispatch.lane):
            try:
                lanes_map = exec_mod.load_lanes_config(config_dir=config_dir)
            except exec_mod.ExecLocalError as exc:
                return done_fn(dispatch, "rejected", exc.code)
            lane_entry = lanes_map.get(dispatch.lane)
            if (
                lane_entry is None
                or lane_entry.key != "gateway"
                or lane_entry.account_lane != "deepseek"
                or lane_entry.agent != dispatch.agent
                or lane_entry.placement != placement
                or not exec_mod.is_group_launch_model(lane_entry.launch_model)
                or not exec_mod.group_launch_model_matches(dispatch.launch_model, lane_entry.launch_model)
            ):
                return done_fn(dispatch, "rejected", "invalid_launch_model")
            expected_launch_group = lane_entry.launch_model
        try:
            writer_config = vm_writer_cmd.load_vm_writer_config(
                lease.config_dir,
                repo_path,
                expected_model=dispatch.model,
                expected_family=dispatch.family,
                require_expected=True,
                launch_model=dispatch.launch_model,
                expected_launch_group=expected_launch_group,
            )
        except ValueError as exc:
            return done_fn(dispatch, "rejected", str(exc))
        assert initial_policy_snap is not None
        final_gate = _rd_attr("_safe_final_gate")(
            lambda: _rd_attr("_recheck_remote_egress_policy")(
                dispatch,
                handover=handover,
                node=node,
                ledger=ledger,
                config_dir=config_dir,
                repo_policy_snap=initial_policy_snap,
                placement=placement,
            )
        )
        mono = monotonic or time_mod.monotonic
        submit_deadline = mono() + float(eff_timeout)
        dispatch, eff_base, remote_digest, rules_fail = _rd_attr("_resolve_remote_base_and_rules")(
            dispatch,
            events,
            eff_base,
            ledger=ledger,
            config_dir=config_dir,
            git_runner=git_runner,
            eff_timeout=float(eff_timeout),
            submit_deadline=submit_deadline,
            mono=mono,
            timeout_reason=timeout_reason,
        )
        if rules_fail:
            return done_fn(dispatch, "rejected", rules_fail)
        if post_fetch_err := _rd_attr("_gate_and_deadline")(final_gate, submit_deadline, mono, timeout_reason):
            return done_fn(dispatch, "rejected", post_fetch_err)
        dispatch = dc_mod.replace(dispatch, rules_digest=remote_digest)
        if not (probe_mod.is_valid_base_sha(eff_base) and eff_base.strip("0")):
            return done_fn(dispatch, "rejected", "invalid_base_sha")
        try:
            breaker_ok = breaker.check(vm_mod.VM_PLANE, now=int(_rd_attr("_resolve_clock_ts")(now, clock)), dry_run=True).allow_routing
        except (ValueError, OSError):
            breaker_ok = False
        if not breaker_ok:
            return done_fn(dispatch, "rejected", "vm_plane_breaker_open")
        try:
            ts = _rd_attr("_resolve_clock_ts")(now, clock)
            prompt = _rd_attr("_compose_remote_prompt")(
                dispatch, handover, node, events, float(eff_timeout), now=ts, verify_commands=verify
            )
        except (exec_mod.ExecLocalError, ledger_mod.LedgerError, OSError, ValueError) as exc:
            return done_fn(dispatch, "rejected", _rd_attr("_spec_setup_reason")(exc))
        spec_file, spec_err = _rd_attr("_write_remote_spec")(ledger, dispatch, prompt)
        if spec_err or spec_file is None:
            return done_fn(dispatch, "rejected", spec_err or "spec_setup_failed")
        tarball: Optional[str] = None
        try:
            tarball = exec_mod._attempt_subpath(state_dir, "vm_tarballs", dispatch, f"attempt-{dispatch.attempt_id}.tar.gz")
            os_mod.makedirs(os_mod.path.dirname(tarball), mode=0o700, exist_ok=True)
            # A pinned (rework) base that exists only on the remote is fetched into the checkout the builder reads.
            built = (
                (not os_mod.path.lexists(tarball))
                and _rd_attr("_ensure_vm_pinned_base")(
                    lcfg,
                    repo_path,
                    push_url,
                    eff_base,
                    state_dir=state_dir,
                    git_runner=git_runner,
                    timeout_s=min(float(eff_timeout), float(accept_mod.DEFAULT_CMD_TIMEOUT_S)),
                )
                and vm_writer_cmd.build_vm_writer_tarball(
                    repo_path, eff_base, tarball, timeout_s=min(float(eff_timeout), vm_writer_cmd.DEFAULT_TARBALL_TIMEOUT_S)
                )
            )
        except (exec_mod.ExecLocalError, OSError, ValueError):
            built = False
        if not built:
            # The builder never leaves a partial tarball, and a pre-existing one is not this call's to remove.
            return _rd_attr("_reject_unlinking")(dispatch, "vm_missing_pinned_base", spec_file)
        before_load = load_mod.sample_local_load()
        if pre_claim_err := _rd_attr("_gate_and_deadline")(final_gate, submit_deadline, mono, timeout_reason):
            return _rd_attr("_reject_unlinking")(dispatch, pre_claim_err, spec_file, tarball)
        try:
            _rd_attr("_append_write_ahead_claim")(ledger, dispatch, placement, ts, lease.entry)
        except (ledger_mod.LedgerError, OSError):
            # No VM call is made. A claim that landed before the error is closed durably so a retry of
            # this attempt is not blocked by its own write-ahead claim; if that cannot be recorded
            # either, the slot is reported as kept.
            claim_state = _rd_attr("_rows_landed_state")(
                ledger, [_rd_attr("_write_ahead_claim_row")(dispatch, placement, ts, lease.entry)]
            )
            if claim_state is not False:
                try:
                    _rd_attr("_append_terminal_rows")(
                        ledger, [_rd_attr("_before_submit_receipt")(dispatch, placement, ts, "ledger_write_failed")]
                    )
                except (ledger_mod.LedgerError, OSError):
                    _rd_attr("_unlink_quiet")(spec_file, tarball)
                    return done_fn(dispatch, "rejected", "ledger_write_failed", slot_kept=True)
            return _rd_attr("_reject_unlinking")(dispatch, "ledger_write_failed", spec_file, tarball)

    # Release ledger.exclusive_lock() before invoking writer.execute() so concurrent readers/writers
    # on this run's ledger are never blocked during VM acquire, execution, or release.
    submit_kw = dict(sample_ref=vm_task_id, branch=branch_out, binding=f"vm_writer:{vm_free_placement}", before_load=before_load)
    # submitted: True (submit row durable), False (not written) or None (written state unknown).
    state: Dict[str, Any] = {"submitted": False, "sub": dispatch, "ledger_error": None, "ledger_fault": False}

    def on_submit() -> Optional[str]:
        # The last gate before the VM runs: engine recheck, then the shared final policy gate.
        final_gate_io_reason = _rd_attr("_FINAL_GATE_IO_REASON")
        try:
            with ledger.exclusive_lock():
                if pre_submit_check is not None and (gate_err := pre_submit_check()):
                    return gate_err
                if gate_err := _rd_attr("_gate_and_deadline")(final_gate, submit_deadline, mono, timeout_reason):
                    state["ledger_fault"] = gate_err == final_gate_io_reason
                    return gate_err
                try:
                    state["sub"] = _rd_attr("_append_submit")(ledger, dispatch, placement, ts, **submit_kw)
                except (ledger_mod.LedgerError, OSError):
                    # Never run the VM on a ledger that just failed. A submit row that landed before the
                    # error is settled against the VM release like any other submitted attempt.
                    state["ledger_error"], state["ledger_fault"] = "ledger_write_failed", True
                    sub, row = _rd_attr("_submit_row")(dispatch, placement, ts, **submit_kw)
                    landed = _rd_attr("_rows_landed_state")(ledger, [row])
                    state["sub"], state["submitted"] = (sub if landed is not False else dispatch), landed
                    return "ledger_write_failed"
                state["submitted"] = True
                return None
        except (ledger_mod.LedgerError, OSError):
            state["ledger_fault"] = True
            return final_gate_io_reason

    started = _rd_attr("_resolve_clock_ts")(now, clock)
    attempt = vm_mod.Attempt(
        lane_id=dispatch.lane,
        task_id=dispatch.task_id,
        attempt=dispatch.attempt_id,
        base_sha=eff_base,
        deadline=started + float(eff_timeout),
        started_at=started,
    )
    try:
        res = writer.execute(
            attempt,
            task=writer_task,
            branch_out=branch_out,
            base_repo=repo_path,
            push_url=push_url,
            fence=dispatch.fence or 1,
            writer_spec=spec_file,
            image=writer_config.image,
            extra_run_args=["--tarball", tarball, "--suite-cmd", suite_cmd],
            owned_files=list(dispatch.owned_files),
            now_fn=lambda: _rd_attr("_resolve_clock_ts")(now, clock),
            git_cmd=lcfg.git_cmd,
            on_submit=on_submit,
            push_credential=lcfg.push_credential,
            credential_repo_roots=tuple(lcfg.repos.values()),
            expected_model=dispatch.model,
            expected_family=dispatch.family,
            require_identity=True,
            launch_model=dispatch.launch_model,
        )
    except (OSError, ValueError):
        # The adapter's own cleanup ran; the lease adapter's recorded acquire/release outcomes decide the slot.
        res = vm_mod.VMWriterResult(status="failed", reason="vm_entry_failed", vm_task_id=vm_task_id)
    finally:
        _rd_attr("_unlink_quiet")(tarball)
    if res.status == "succeeded":
        id_ok, id_reason, canon_model, canon_family = vm_writer_cmd.verify_vm_writer_identity(
            expected_model=dispatch.model,
            expected_family=dispatch.family,
            actual_model=res.actual_model,
            actual_family=res.actual_family,
        )
        if not id_ok or not canon_model or not canon_family:
            res = dc_mod.replace(
                res,
                status="failed",
                reason=id_reason or vm_writer_cmd.VM_WRITER_IDENTITY_MISSING,
                receipt=None,
                delivery=None,
                actual_model=canon_model,
                actual_family=canon_family,
            )
        else:
            res = dc_mod.replace(res, actual_model=canon_model, actual_family=canon_family)
    if (
        lease.last_acquire is not None
        and lease.last_acquire.status == "leased"
        and not lease.last_acquire._consumed
    ):
        try:
            rel = lease.release(lease.last_acquire, timeout=writer.cleanup_timeout_s)
            if rel.status == "released":
                res = dc_mod.replace(res, released=True)
        except (OSError, ValueError):
            pass
    elif (
        lease.last_acquire is None
        and lease.last_release is None
        and not res.released
        and res.contract_lease is not None
        and vm_mod._clean_token(res.contract_lease.holder)
    ):
        try:
            rel = lease.release(
                vm_mod.LeaseResult("leased", handle=res.contract_lease.holder),
                timeout=writer.cleanup_timeout_s,
            )
            if rel.status == "released":
                res = dc_mod.replace(res, released=True)
        except (OSError, ValueError):
            pass
    try:
        with ledger.exclusive_lock():
            if state["submitted"] is None:
                # The submit append raised and the ledger could not be read back then: read it again now.
                state["submitted"] = _rd_attr("_rows_landed_state")(
                    ledger, [_rd_attr("_submit_row")(dispatch, placement, ts, **submit_kw)[1]]
                )
            return _rd_attr("_record_vm_writer_outcome")(
                res,
                lease=lease,
                dispatch=dispatch,
                sub=state["sub"],
                submitted=state["submitted"],
                ledger_error=state["ledger_error"],
                ledger_fault=state["ledger_fault"],
                ledger=ledger,
                placement=placement,
                ts=ts,
                vm_task_id=vm_task_id,
                branch_out=branch_out,
                spec_file=spec_file,
            )
    except (ledger_mod.LedgerError, OSError):
        _, vm_uncertain = lease.vm_state(res)
        if state["submitted"] is None:
            vm_uncertain = True
        rec = state["sub"] if state["submitted"] is not False else dispatch
        held = state["submitted"] or vm_uncertain
        return done_fn(
            rec,
            "unknown_submitted" if held else "before_submit_point",
            "ledger_write_failed",
            dispatch_id=vm_task_id if held else None,
            spec_file=spec_file,
            submit_point=vm_submit_point,
        )


def _record_vm_writer_outcome(
    res,
    *,
    lease: _VMWriterRunLease,
    dispatch,
    sub,
    submitted: Optional[bool],
    ledger_error: Optional[str],
    ledger: _ledger.Ledger,
    placement: str,
    ts: float,
    vm_task_id: str,
    branch_out: str,
    spec_file: str,
    ledger_fault: bool = False,
) -> exec_local.ExecutionResult:
    """Receipt rows for a VM writer run through the shared terminal writer; provider text is sanitized first.

    submitted is None when a submit append raised and whether its row landed is still unknown: the
    slot is then held like an uncertain VM."""
    vm_writer_cmd = _lazy_mod("vm_writer_cmd")
    vm_mod = _rd_attr("vm_adapter")
    ledger_mod = _rd_attr("_ledger")
    done_fn = _rd_attr("_done")
    status_reasons = _rd_attr("_VM_WRITER_STATUS_REASONS")
    vm_submit_point = _rd_attr("VM_WRITER_SUBMIT_POINT")

    leased, vm_uncertain = lease.vm_state(res)
    if submitted is None:
        vm_uncertain = True
    identity_reasons = (
        vm_writer_cmd.VM_WRITER_IDENTITY_MISSING,
        vm_writer_cmd.VM_WRITER_IDENTITY_MISMATCH,
    )
    code = (
        res.reason
        if res.reason
        in {
            vm_mod.VM_LEASE_RUNTIME_EXCEEDED_REASON,
            "vm_writer_key_hit_rotate_key",
            "vm_writer_config_invalid",
            "vm_writer_image_invalid",
            "vm_writer_key_invalid",
            "vm_writer_key_has_slash",
            "vm_writer_model_not_allowed",
            "vm_writer_cli_unverified",
            "vm_writer_key_write_failed",
            "vm_writer_scan_unconfirmed",
            *identity_reasons,
        }
        else status_reasons.get(res.status, "vm_writer_failed")
    )
    detail = _rd_attr("_vm_provider_text")(res.reason, res.detail)
    common = dict(spec_file=spec_file, submit_point=vm_submit_point)
    rec = sub if submitted is not False else dispatch
    try:
        if vm_uncertain:
            # The VM may still exist: keep the slot until an operator confirms.
            uncertain = "vm_release_unconfirmed" if leased else "vm_acquire_unconfirmed"
            _rd_attr("_append_terminal_rows")(
                ledger,
                [
                    _rd_attr("_unknown_submitted_row")(
                        rec, placement, ts, _rd_attr("_vm_ledger_reason")(uncertain, detail), sample_ref=vm_task_id
                    )
                ],
            )
            return done_fn(rec, "unknown_submitted", uncertain, dispatch_id=vm_task_id, **common)
        if submitted and ledger_error:
            # The submit row landed but its append raised; the VM never ran and its release is confirmed.
            _rd_attr("_append_terminal_rows")(
                ledger,
                _rd_attr("_failed_terminal_rows")(
                    sub,
                    placement,
                    ts,
                    ledger_error,
                    sample_ref=vm_task_id,
                    branch=branch_out,
                    exit_code=1,
                    worker_release_reason="vm_released",
                ),
            )
            return done_fn(sub, "failed", ledger_error, dispatch_id=vm_task_id, exit_code=1, submitted=True, **common)
        if not submitted:
            if res.status == "rejected" and leased:
                # Refused by on_submit (engine recheck, final policy gate, deadline or ledger write).
                reason = ledger_error or res.reason or code
                rows = [_rd_attr("_before_submit_receipt")(dispatch, placement, ts, reason)]
                if ledger_fault:
                    # A ledger fault between acquire and submit: the confirmed VM release is recorded too.
                    rows.append(_rd_attr("_worker_release_row")(dispatch, placement, ts, sample_ref=vm_task_id, reason="vm_released"))
                _rd_attr("_append_terminal_rows")(ledger, rows)
                return done_fn(dispatch, "rejected", reason, **common)
            if res.status == "failed" and code in identity_reasons:
                _rd_attr("_append_terminal_rows")(
                    ledger,
                    _rd_attr("_failed_terminal_rows")(
                        dispatch,
                        placement,
                        ts,
                        _rd_attr("_vm_ledger_reason")(code, detail),
                        sample_ref=vm_task_id,
                        branch=branch_out,
                        exit_code=1,
                        before_submit=True,
                        worker_release_reason=("vm_released" if res.released else None),
                    ),
                )
                return done_fn(dispatch, "failed", code, dispatch_id=vm_task_id, exit_code=1, **common)
            _rd_attr("_append_terminal_rows")(
                ledger, [_rd_attr("_before_submit_receipt")(dispatch, placement, ts, _rd_attr("_vm_ledger_reason")(code, detail))]
            )
            return done_fn(dispatch, "before_submit_point", code, **common)
        delivery = res.delivery
        if res.status == "succeeded" and delivery is not None and delivery.ok and delivery.sha:
            if not (
                isinstance(res.actual_model, str)
                and res.actual_model
                and isinstance(res.actual_family, str)
                and res.actual_family
            ):
                code = vm_writer_cmd.VM_WRITER_IDENTITY_MISSING
                detail = _rd_attr("_vm_provider_text")(code, res.detail)
            else:
                _rd_attr("_append_terminal_rows")(
                    ledger,
                    _rd_attr("_completed_terminal_rows")(
                        sub,
                        placement,
                        ts,
                        sample_ref=vm_task_id,
                        branch=branch_out,
                        commit=delivery.sha,
                        worker_release_reason="vm_released",
                    ),
                )
                receipt_meta = {
                    "actual_model": res.actual_model,
                    "actual_family": res.actual_family,
                    "commit": delivery.sha,
                    "branch": branch_out,
                }
                return done_fn(
                    sub, "completed", None, dispatch_id=vm_task_id, exit_code=0, receipt=receipt_meta, **common
                )
        _rd_attr("_append_terminal_rows")(
            ledger,
            _rd_attr("_failed_terminal_rows")(
                sub,
                placement,
                ts,
                _rd_attr("_vm_ledger_reason")(code, detail),
                sample_ref=vm_task_id,
                branch=branch_out,
                exit_code=1,
                worker_release_reason="vm_released",
            ),
        )
        return done_fn(sub, "failed", code, dispatch_id=vm_task_id, exit_code=1, **common)
    except (ledger_mod.LedgerError, OSError):
        # The writer adapter ran its release on every exit path; the ledger cannot record the outcome.
        held = submitted or vm_uncertain
        return done_fn(
            rec,
            "unknown_submitted" if held else "before_submit_point",
            "ledger_write_failed",
            dispatch_id=vm_task_id if held else None,
            **common,
        )


_ORIG_SYMS.update(
    {
        name: obj
        for name, obj in list(globals().items())
        if not name.startswith("__") and name not in ("_ORIG_SYMS", "_MISSING", "_rd", "_rd_attr", "_lazy_mod")
    }
)
