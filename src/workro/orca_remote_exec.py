"""Orca remote execution, OAuth binding, reconciliation, and collection extracted from remote_dispatch."""
from __future__ import annotations

from contextlib import contextmanager
import dataclasses
import errno
import fcntl
import importlib
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import (
    accept,
    exec_local,
    gateway_usage,
    ledger as _ledger,
    load_telemetry,
    orca_probe,
    orca_remote,
    policy,
    rule_bundle,
)
from .host_reservations import unknown_submitted_nodes
from .route import remote_dispatch_exclusion

if TYPE_CHECKING:
    from .remote_dispatch import CollectResult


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


def _orca_review_branch(node_id: str, attempt: int) -> str:
    suffix = "" if attempt == 1 else f"%a{attempt}"
    return f"workro/rev-{node_id.replace(':', '%3A')}{suffix}"


_CONFIRMED_RELEASE_STATUSES = frozenset({"released", "stopped_and_released", "operator_override"})


def _confirmed_orca_release(
    after_events: Sequence[Mapping[str, Any]], sub_att, sub_did, sub_fence
) -> Optional[Mapping[str, Any]]:
    statuses = _rd_attr("_CONFIRMED_RELEASE_STATUSES")
    return next(
        (
            ev
            for ev in reversed(after_events)
            if ev.get("type") == "worker_release"
            and ev.get("status") in statuses
            and (sub_att is None or ev.get("attempt") == sub_att)
            and (sub_did is None or ev.get("sample_ref") == sub_did)
            and (sub_fence is None or ev.get("fence") == sub_fence)
        ),
        None,
    )


def _pending_orca_failed_release_receipt(
    after_events: Sequence[Mapping[str, Any]],
    sub_ev: Optional[Mapping[str, Any]],
) -> Optional[Mapping[str, Any]]:
    """Return the bound failed receipt if an Orca submit still has a pending worker-release."""
    if not isinstance(sub_ev, Mapping) or not _rd_attr("orca_remote").is_orca_submit_event(sub_ev):
        return None
    sub_att, sub_did, sub_fence = sub_ev.get("attempt"), sub_ev.get("sample_ref"), sub_ev.get("fence")
    if (
        _rd_attr("_confirmed_orca_release")(after_events, sub_att, sub_did, sub_fence) is not None
        or _rd_attr("_has_attempt_failed_release")(after_events, sub_fence)
    ):
        return None
    return _rd_attr("_bound_failed_receipt")(after_events, sub_att, sub_did, sub_fence)


def has_pending_orca_release(events: Sequence[Mapping[str, Any]], node_id: str) -> bool:
    """Include cleanup refusals recorded while the submit still holds its seat."""
    if not _rd_attr("exec_local")._is_canonical_str(node_id):
        return False
    if node_id in _rd_attr("unknown_submitted_nodes")(events):
        return False
    tail, _, sub_pair = _rd_attr("_latest_claim_submit")(events, node_id)
    if sub_pair is None:
        return False
    sub_idx, sub_ev = sub_pair
    after = [ev for ev in tail[sub_idx + 1:] if ev.get("node") == node_id]
    if _rd_attr("_pending_orca_failed_release_receipt")(after, sub_ev) is not None:
        return True
    # A terminal review receipt would settle the seat. A refusal alone keeps it
    # open for a fresh collect, which must poll again before attempting release.
    if (
        not _rd_attr("orca_remote").is_orca_submit_event(sub_ev)
        or _rd_attr("_has_attempt_failed_release")(after, sub_ev.get("fence"))
    ):
        return False
    statuses = _rd_attr("_CONFIRMED_RELEASE_STATUSES")
    for ev in reversed(after):
        if any(ev.get(key) != sub_ev.get(key) for key in ("graph", "attempt", "fence", "sample_ref")):
            continue
        if ev.get("type") == "worker_release" and ev.get("status") in statuses:
            return False
        if ev.get("type") == "receipt" and ev.get("status") == "completed":
            return False
    return any(
        ev.get("type") == "worker_release"
        and ev.get("status") == "release_failed"
        and ev.get("state") == "release_pending"
        and all(ev.get(key) == sub_ev.get(key) for key in ("graph", "attempt", "fence", "sample_ref"))
        for ev in after
    )


def record_orca_cleanup_refusal(ledger, node_id, attempt, reason, *, now=None):
    """Only copy dispatch identity from the ledger, even if polling used a fallback id."""
    dispatch = _lazy_mod("dispatch")

    with ledger.exclusive_lock():
        _, _, pair = _rd_attr("_latest_claim_submit")(ledger.read_events(), node_id)
        submit = pair[1] if pair and pair[1].get("attempt") == attempt else {}
        fields = {key: submit[key] for key in dispatch._REVIEW_LEG_FAILURE_COPY_FIELDS if key in submit}
        row = {
            **fields,
            "type": "worker_release",
            "node": node_id,
            "attempt": attempt,
            "state": "release_pending",
            "status": "release_failed",
            "reason": reason,
            "timestamp": _rd_attr("exec_local")._resolve_now(now),
        }
        _rd_attr("_append_terminal_rows")(ledger, [row])


def _unsettled_released_orca_failure(
    after_events: Sequence[Mapping[str, Any]], sub_ev: Optional[Mapping[str, Any]]
) -> Optional[Tuple[Optional[Mapping[str, Any]], Mapping[str, Any]]]:
    """Return (failed_receipt_or_None, worker_release_ev) when a confirmed Orca worker_release lacks its follow-up receipt/release."""
    if not isinstance(sub_ev, Mapping) or not _rd_attr("orca_remote").is_orca_submit_event(sub_ev):
        return None
    sub_att, sub_did, sub_fence = sub_ev.get("attempt"), sub_ev.get("sample_ref"), sub_ev.get("fence")
    rel_ev = _rd_attr("_confirmed_orca_release")(after_events, sub_att, sub_did, sub_fence)
    if rel_ev is None:
        return None
    same = lambda ev: (ev.get("attempt"), ev.get("sample_ref"), ev.get("fence")) == (sub_att, sub_did, sub_fence)
    loose = lambda ev: sub_fence is None or ev.get("fence") in (None, sub_fence)
    if any(ev.get("type") == "receipt" and ev.get("status") == "completed" and same(ev) for ev in after_events):
        return None
    if any(
        ((ev.get("type") == "release" and ev.get("status") == "released") or ev.get("type") == "reject")
        and loose(ev)
        for ev in after_events
    ):
        return None
    failed_rec = _rd_attr("_bound_failed_receipt")(after_events, sub_att, sub_did, sub_fence)
    if failed_rec is not None and _rd_attr("_has_attempt_failed_release")(after_events, sub_fence):
        return None
    return failed_rec, rel_ev


def _collect_unsettled_released_orca_events(
    events: Sequence[Mapping[str, Any]],
    *,
    node_id: Optional[str] = None,
    now: Optional[float] = None,
    usage_windows: Optional[List[Tuple[Mapping[str, Any], Any]]] = None,
) -> List[Dict[str, Any]]:
    target_nodes = (
        [node_id]
        if isinstance(node_id, str) and node_id
        else sorted({ev["node"] for ev in events if isinstance(ev.get("node"), str) and ev["node"]})
    )
    to_append: List[Dict[str, Any]] = []
    kept = (
        "node",
        "graph",
        "feature",
        "node_type",
        "placement",
        "lane",
        "agent",
        "model",
        "launch_model",
        "effort",
        "account",
        "family",
        "attempt",
        "fence",
        "sample_ref",
        "branch",
        "repo",
        "sha",
        "rules_digest",
    )
    unknown_nodes = _rd_attr("unknown_submitted_nodes")(events)
    time_mod = _rd_attr("time")
    for nid in target_nodes:
        if nid in unknown_nodes:
            continue
        tail, _, sub_pair = _rd_attr("_latest_claim_submit")(events, nid)
        if sub_pair is None:
            continue
        sub_idx, sub_ev = sub_pair
        after = [ev for ev in tail[sub_idx + 1:] if ev.get("node") == nid]
        unsettled = _rd_attr("_unsettled_released_orca_failure")(after, sub_ev)
        if unsettled is None:
            continue
        failed_rec, rel_ev = unsettled
        ts_val = (
            now
            if now is not None
            else (rel_ev.get("timestamp") if isinstance(rel_ev.get("timestamp"), (int, float)) else time_mod.time())
        )
        fail_reason = str((failed_rec.get("reason") if failed_rec else None) or rel_ev.get("reason") or "orca_worker_failed")
        base_fields = {k: sub_ev[k] for k in kept if k in sub_ev and sub_ev[k] is not None}
        if failed_rec is None:
            to_append.append(
                {**base_fields, "type": "receipt", "state": "failed", "status": "failed", "reason": fail_reason, "exit_code": 1, "timestamp": ts_val}
            )
        if not _rd_attr("_has_attempt_failed_release")(after, sub_ev.get("fence")):
            to_append.append(
                {**base_fields, "type": "release", "status": "attempt_failed", "reason": fail_reason, "timestamp": ts_val}
            )
        if usage_windows is not None and sub_ev.get("agent") == "codex":
            receipt_ts = failed_rec.get("timestamp") if failed_rec is not None else None
            usage_windows.append((sub_ev, receipt_ts if receipt_ts is not None else ts_val))
    return to_append


def reconcile_released_orca_failures(
    ledger: _ledger.Ledger,
    *,
    node_id: Optional[str] = None,
    now: Optional[float] = None,
    config_dir=None,
    gateway_runner: Optional[gateway_usage.RunnerFn] = None,
) -> int:
    """Idempotently complete missing failed receipt / attempt_failed release after a durable Orca worker_release."""
    if not _rd_attr("os").path.exists(ledger.path):
        return 0
    if not _rd_attr("_collect_unsettled_released_orca_events")(ledger.read_events(), node_id=node_id, now=now):
        return 0
    usage_windows: List[Tuple[Mapping[str, Any], Any]] = []
    with ledger.exclusive_lock():
        to_append = _rd_attr("_collect_unsettled_released_orca_events")(
            ledger.read_events(), node_id=node_id, now=now, usage_windows=usage_windows,
        )
        if not to_append:
            return 0
        ledger.append_many(to_append)
    # Status and the run driver can settle these seats before collect gets a turn.
    # Read only after persisting the recovery and releasing the reconciliation lock.
    for submit, receipt_ts in usage_windows:
        _rd_attr("_record_remote_gateway_usage")(
            ledger, None, submit, receipt_ts, config_dir=config_dir, gateway_runner=gateway_runner, query_ts=now,
        )
    return len(to_append)


def _uses_orca_remote(agent: Optional[str], placement: Optional[str]) -> bool:
    orca_mod = _rd_attr("orca_remote")
    return placement == orca_mod.PLACEMENT and agent in orca_mod.SUPPORTED_AGENTS


@dataclasses.dataclass(frozen=True)
class _OrcaSubmitGateSnapshot:
    repo_policy_snap: Tuple[Tuple[str, bool], ...]
    orca_environment: str
    orca_agents: frozenset
    orca_command: str
    repo_selector: str
    orca_agent: Optional[str] = None
    oauth_remote_account_id: Optional[str] = None
    oauth_select_ssh_host: Optional[str] = None


def _recheck_orca_egress_policy(
    dispatch: exec_local.DispatchRecord,
    *,
    handover: Optional[Mapping[str, Any]],
    node: Optional[Mapping[str, Any]],
    ledger: _ledger.Ledger,
    config_dir: Any,
    snapshot: _OrcaSubmitGateSnapshot,
    placement: str = orca_remote.PLACEMENT,
) -> Optional[str]:
    """Re-read every other input first; repo policy read and comparison are the VERY LAST operation before spawn."""
    def _orca_backend() -> Optional[str]:
        orca_mod = _rd_attr("orca_remote")
        cur, err = orca_mod.load_orca_remote_config(config_dir=config_dir, check_exec=False)
        if err or cur is None or not cur.enabled:
            return "remote_a_orca_unconfigured"
        if cur.environment != snapshot.orca_environment:
            return "orca_environment_changed"
        expected_agent = snapshot.orca_agent or dispatch.agent
        cur_agent, cur_agent_err = orca_mod.resolve_remote_orca_agent(dispatch.lane, dispatch.agent, config_dir)
        if (
            cur_agent_err
            or cur_agent != expected_agent
            or expected_agent not in cur.agents
            or cur.agents != snapshot.orca_agents
            or cur.command != snapshot.orca_command
            or cur.resolve_repo_selector(dispatch.target_repo_key) != snapshot.repo_selector
        ):
            return "remote_a_orca_unconfigured"
        if snapshot.oauth_remote_account_id is not None:
            cur_remote_id = cur.oauth_remote_accounts.get(dispatch.account_handle)
            cur_ssh_host = cur.oauth_select_ssh_host if cur.oauth_select_ssh_host is not None else cur.environment
            if cur_remote_id != snapshot.oauth_remote_account_id or cur_ssh_host != snapshot.oauth_select_ssh_host:
                return "remote_a_orca_unconfigured"
        return None
    return _rd_attr("_recheck_remote_egress_policy")(
        dispatch,
        handover=handover,
        node=node,
        ledger=ledger,
        config_dir=config_dir,
        repo_policy_snap=snapshot.repo_policy_snap,
        backend_check=_orca_backend,
        placement=placement,
    )


def _spawn_orca_subprocess(
    argv: Sequence[str],
    *,
    runner: Any,
    timeout_s: float,
    deadline: Optional[float] = None,
    monotonic: Optional[Callable[[], float]] = None,
    require_complete_stderr: bool = False,
    pre_spawn_gate: Optional[Callable[[], Optional[str]]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[int], str, str, Optional[str]]:
    """Unified Orca spawn helper: build env and compute deadline first; final gate (ending in repo policy check) is last before spawn."""
    if env is None:
        env = _rd_attr("exec_local")._scrubbed_worker_env()
    mono, eff = monotonic or _rd_attr("time").monotonic, float(timeout_s)
    if deadline is not None:
        rem = deadline - mono()
        if rem <= 0:
            return None, "", "", "deadline_exceeded"
        eff = min(eff, rem)
    elif eff <= 0:
        return None, "", "", "deadline_exceeded"
    if pre_spawn_gate is not None and (gate_err := pre_spawn_gate()):
        return None, "", "", f"pre_spawn_gate:{gate_err}"
    return _rd_attr("_run_wait")(argv, eff, runner, require_complete_stderr=require_complete_stderr, env=env)


def _verify_orca_rules_digest_bounded(
    git_cmd: str,
    url: str,
    base_ref: Optional[str],
    base_sha: Optional[str],
    state_dir: Optional[str],
    repo_roots: Sequence[str],
    git_runner,
    timeout: float,
    *,
    expected_digest: Optional[str] = None,
    push_credential=None,
    deadline: Optional[float] = None,
    monotonic: Optional[Callable[[], float]] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Orca-only deadline-aware remote rules verifier (leaves cursor_cloud._verify_remote_rules_digest untouched for Agy/Cursor)."""
    cursor_cloud = _lazy_mod("cursor_cloud")
    rb_mod = _rd_attr("rule_bundle")
    os_mod = _rd_attr("os")
    time_mod = _rd_attr("time")
    subproc_mod = _rd_attr("subprocess")
    tempfile_mod = _rd_attr("tempfile")
    accept_mod = _rd_attr("accept")
    if not state_dir or not url:
        return None, None, rb_mod.RULES_UNREADABLE_REASON
    mono = monotonic or time_mod.monotonic
    eff_deadline = (mono() + float(timeout)) if deadline is None else deadline
    expired = [False]

    def _rem():
        rem = eff_deadline - mono()
        if rem <= 0:
            expired[0] = True
            return None
        return min(float(timeout), rem)

    def _fail(reason):
        return None, None, ("deadline_exceeded" if expired[0] else reason)

    start_sha = cursor_cloud._valid_sha(base_ref) if isinstance(base_ref, str) else None
    fetch_ref = start_sha
    if start_sha is None:
        if not isinstance(base_ref, str) or not base_ref:
            start_sha = fetch_ref = cursor_cloud._valid_sha(base_sha)
        else:
            ls_t = _rem()
            if ls_t is None:
                return None, None, "deadline_exceeded"
            resolved_sha, ls_err = cursor_cloud._poll_ls_remote(
                git_cmd, url, base_ref, git_runner, ls_t, repo_roots, strict=True, push_credential=push_credential
            )
            if ls_err in cursor_cloud._CRED_REFUSE_ERRORS:
                return None, None, ls_err
            if ls_err or not resolved_sha:
                return None, None, ("deadline_exceeded" if (expired[0] or eff_deadline - mono() <= 0) else rb_mod.RULES_UNREADABLE_REASON)
            start_sha, fetch_ref = resolved_sha, f"refs/heads/{base_ref}"
    if not start_sha or not fetch_ref:
        return None, None, rb_mod.RULES_UNREADABLE_REASON
    fn = cursor_cloud._wrap_git_runner(git_runner)
    parent = os_mod.path.join(state_dir, "remote_scratch")
    os_mod.makedirs(parent, mode=0o700, exist_ok=True)
    if cursor_cloud._in_repo(parent, repo_roots):
        return None, None, "tmpdir_inside_repo"
    with tempfile_mod.TemporaryDirectory(prefix="rules-", dir=parent) as tmp:
        scratch = os_mod.path.realpath(tmp)
        home, bare = os_mod.path.join(scratch, "home"), os_mod.path.join(scratch, "repo.git")
        os_mod.mkdir(home, 0o700)
        os_mod.mkdir(bare, 0o700)
        if cursor_cloud._in_repo(scratch, repo_roots) or home == os_mod.path.realpath(os_mod.getcwd()):
            return None, None, "tmpdir_inside_repo"
        cred_args, fetch_env, cred_err = cursor_cloud._remote_git_opts(url, push_credential, home, scratch, (*repo_roots, scratch))
        if cred_err:
            return None, None, (cred_err if cred_err in cursor_cloud._CRED_REFUSE_ERRORS else rb_mod.RULES_UNREADABLE_REASON)

        def _invoke_git(argv, *, env):
            t = _rem()
            return (None, "timeout") if t is None else accept_mod._invoke_runner(fn, argv, cwd=home, env=env, timeout=t)

        run = lambda *a: _invoke_git([git_cmd, "-c", f"core.hooksPath={os_mod.devnull}", *a], env=cursor_cloud._git_env(home, scratch))
        ok = lambda pair: not pair[1] and pair[0] is not None and pair[0].returncode == 0
        fetch_argv = [
            git_cmd,
            "-C",
            bare,
            "-c",
            f"core.hooksPath={os_mod.devnull}",
            "-c",
            "protocol.ext.allow=never",
            "-c",
            "transfer.fsckObjects=true",
            *cred_args,
            "fetch",
            "--depth=1",
            "--no-tags",
            f"--filter=blob:limit={rb_mod.MAX_RULE_BYTES + 1}",
            "--",
            url,
            fetch_ref,
        ]
        if not ok(run("init", "--bare", "-q", bare)) or not ok(_invoke_git(fetch_argv, env=fetch_env)):
            return _fail(rb_mod.RULES_UNREADABLE_REASON)
        if not ok(rev := run("-C", bare, "rev-parse", "--verify", "FETCH_HEAD^{commit}")):
            return _fail(rb_mod.RULES_MISMATCH_REASON)
        if cursor_cloud._valid_sha(rev[0].stdout.strip()) != start_sha:
            return None, None, rb_mod.RULES_MISMATCH_REASON

        def _rules_runner(argv, **kw):
            t = _rem()
            if t is None:
                raise subproc_mod.TimeoutExpired(argv, 0)
            clamped = min(float(kw.get("timeout", t)), t)
            if fn is not None:
                return fn(argv, **{**kw, "timeout": clamped})
            proc = subproc_mod.run(
                list(argv),
                cwd=kw.get("cwd"),
                env=kw.get("env"),
                stdin=subproc_mod.DEVNULL,
                stdout=subproc_mod.PIPE,
                stderr=subproc_mod.PIPE,
                timeout=clamped,
                check=False,
            )
            return proc.returncode, proc.stdout, proc.stderr

        t_rules = _rem()
        if t_rules is None:
            return None, None, "deadline_exceeded"
        digest, rerr = rb_mod.verify_git_commit_rules(
            bare,
            start_sha,
            expected_digest,
            runner=_rules_runner,
            git_cmd=git_cmd,
            cwd=home,
            env=cursor_cloud._git_env(home, scratch),
            timeout=t_rules,
        )
        if expired[0]:
            return None, None, "deadline_exceeded"
        if rerr or not digest:
            return None, None, (rerr or rb_mod.RULES_UNREADABLE_REASON)
        return start_sha, digest, None


def _verify_orca_base_rules_digest(
    dispatch: exec_local.DispatchRecord,
    base_ref: str,
    *,
    ledger: _ledger.Ledger,
    config_dir: Optional[str],
    git_runner,
    timeout_s: float,
    expected_digest: Optional[str],
    base_sha_override: Optional[str] = None,
    deadline: Optional[float] = None,
    monotonic: Optional[Callable[[], float]] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Verify committed AGENTS.md on remote push URL for base_ref in an isolated scratch bare repo (Orca-only bounded verifier)."""
    loaded, err = _rd_attr("_load_remote_push")(dispatch, ledger, config_dir)
    if err:
        return None, None, err
    state_dir, lcfg, url = loaded
    accept_mod = _rd_attr("accept")
    return _rd_attr("_verify_orca_rules_digest_bounded")(
        lcfg.git_cmd,
        url,
        base_ref,
        base_sha_override if base_sha_override is not None else dispatch.base_sha,
        state_dir,
        tuple(lcfg.repos.values()),
        git_runner,
        min(accept_mod.DEFAULT_CMD_TIMEOUT_S, timeout_s),
        expected_digest=expected_digest,
        push_credential=lcfg.push_credential,
        deadline=deadline,
        monotonic=monotonic,
    )



def _execute_orca_remote(
    dispatch: exec_local.DispatchRecord,
    *,
    placement: str,
    ledger: _ledger.Ledger,
    handover=None,
    node=None,
    purpose=None,
    config_dir=None,
    runner=None,
    account_select_runner=None,
    git_runner=None,
    now=None,
    clock: Optional[Callable[[], float]] = None,
    timeout_s=None,
    pre_submit_check=None,
    monotonic: Optional[Callable[[], float]] = None,
    sleep: Optional[Callable[[float], None]] = None,
) -> exec_local.ExecutionResult:
    """Invoke Orca supervised worker CLI for remote-a Codex/Grok and record in ledger."""
    orca_mod = _rd_attr("orca_remote")
    exec_mod = _rd_attr("exec_local")
    ledger_mod = _rd_attr("_ledger")
    policy_mod = _rd_attr("policy")
    probe_mod = _rd_attr("orca_probe")
    load_mod = _rd_attr("load_telemetry")
    dc_mod = _rd_attr("dataclasses")
    time_mod = _rd_attr("time")
    done_fn = _rd_attr("_done")
    orca_cfg, orca_err = orca_mod.load_orca_remote_config(config_dir=config_dir, check_exec=(runner is None))
    if orca_err == "orca_command_not_executable":
        return done_fn(dispatch, "rejected", orca_err)
    orca_agent, orca_agent_err = orca_mod.resolve_remote_orca_agent(dispatch.lane, dispatch.agent, config_dir)
    if orca_agent_err or not orca_agent:
        return done_fn(dispatch, "rejected", orca_agent_err or "remote_a_orca_unconfigured")
    excl_agent = orca_agent if placement == orca_mod.PLACEMENT else dispatch.agent
    if reason := _rd_attr("remote_dispatch_exclusion")(excl_agent, placement, orca_config=orca_cfg):
        return done_fn(dispatch, "rejected", reason)
    if orca_err or orca_cfg is None or not orca_cfg.enabled:
        return done_fn(dispatch, "rejected", orca_err or "remote_a_orca_unconfigured")
    if orca_agent not in orca_mod.SUPPORTED_AGENTS or orca_agent not in orca_cfg.agents:
        return done_fn(dispatch, "rejected", "remote_a_orca_unconfigured")
    if (lm := _rd_attr("_launch_model_err")(dispatch, config_dir)):
        return done_fn(dispatch, "rejected", lm)
    eff_timeout = orca_cfg.timeouts.submit_s if timeout_s is None else timeout_s
    eff_purpose = purpose if purpose is not None else ((node.get("purpose") if isinstance(node, Mapping) and node.get("purpose") is not None else None) or f"{dispatch.node_type}:{dispatch.node_id}")
    with ledger.exclusive_lock():
        block = exec_mod._check_ledger_dispatch_allowed(ledger, dispatch)
        events = [] if block == "ledger_unreadable" else ledger.read_events()
        eff_base = (node.get("base") if isinstance(node, Mapping) and node.get("base") is not None else None) or orca_cfg.base or dispatch.base_sha
        repo_selector = orca_cfg.resolve_repo_selector(dispatch.target_repo_key)
        policy_err, initial_policy_snap = _rd_attr("_remote_placement_policy_error")(dispatch, placement, handover, node, config_dir)
        err = _rd_attr("_remote_pre_gate")(
            dispatch, placement=placement, block=block, handover=handover, node=node, events=events,
            eff_timeout=eff_timeout, eff_base=eff_base, eff_purpose=eff_purpose, policy_err=policy_err,
            before_files=("missing_orca_repo_selector" if not repo_selector else None),
            terminal_reason="orca_submit_unknown", pre_submit_check=pre_submit_check,
        )
        if err:
            return done_fn(dispatch, "rejected", err, slot_kept=(err == block and block != "ledger_unreadable"))
        # Fail closed before any remote fetch, spec write, write-ahead claim, or spawn if a Codex OAuth account is unmapped.
        remote_oauth_account_id, oauth_err = _rd_attr("_resolve_remote_codex_oauth_account")(dispatch, orca_cfg, config_dir)
        if oauth_err:
            return done_fn(dispatch, "rejected", oauth_err)
        select_argv: Optional[List[str]] = None
        oauth_ssh_host: Optional[str] = None
        if remote_oauth_account_id is not None:
            try:
                select_argv = orca_mod.build_remote_account_select_argv(orca_cfg, remote_oauth_account_id)
            except ValueError:
                return done_fn(dispatch, "rejected", "invalid_orca_config")
            oauth_ssh_host = orca_cfg.oauth_select_ssh_host if orca_cfg.oauth_select_ssh_host is not None else orca_cfg.environment
        # The verify command list is read once; the prompt header uses this same list. A dispatched
        # implement handover without verify commands is refused like the vm_free writer lane refuses it.
        verify = _rd_attr("_remote_verify_commands")(handover, node)
        if dispatch.node_type == "implement" and isinstance(handover, Mapping) and not verify:
            return done_fn(dispatch, "rejected", "missing_verify_commands")
        assert initial_policy_snap is not None and repo_selector is not None
        gate_snapshot = _rd_attr("_OrcaSubmitGateSnapshot")(
            repo_policy_snap=initial_policy_snap, orca_environment=orca_cfg.environment,
            orca_agents=orca_cfg.agents, orca_command=orca_cfg.command, repo_selector=repo_selector,
            orca_agent=orca_agent, oauth_remote_account_id=remote_oauth_account_id,
            oauth_select_ssh_host=oauth_ssh_host,
        )
        final_gate = _rd_attr("_safe_final_gate")(
            lambda: _rd_attr("_recheck_orca_egress_policy")(
                dispatch, handover=handover, node=node, ledger=ledger,
                config_dir=config_dir, snapshot=gate_snapshot, placement=placement,
            )
        )
        mono, slp = monotonic or time_mod.monotonic, sleep or time_mod.sleep
        submit_deadline = mono() + float(eff_timeout)
        review, expected_branch = None, f"workro/{_rd_attr('_cloud_task')(dispatch.task_id, dispatch.attempt_id)}"
        if dispatch.node_type == "review":
            expected_branch = _rd_attr("_orca_review_branch")(dispatch.node_id, dispatch.attempt_id)
            tip, writer_branch, reason = _rd_attr("_review_target")(
                dispatch, events, ledger.state_dir, expected_branch, config_dir, git_runner,
                branch_collision="invalid", deadline=submit_deadline, monotonic=mono,
            )
            if reason:
                return done_fn(dispatch, "before_submit_point", reason)
            review = (dispatch.target_repo_key, writer_branch, tip)
            dispatch = dc_mod.replace(dispatch, tip_sha=tip)
        dispatch, eff_base, remote_digest, rules_fail = _rd_attr("_resolve_remote_base_and_rules")(
            dispatch, events, eff_base, ledger=ledger, config_dir=config_dir, git_runner=git_runner,
            eff_timeout=float(eff_timeout), submit_deadline=submit_deadline, mono=mono, timeout_reason="orca_submit_timeout",
        )
        if rules_fail:
            return done_fn(dispatch, "rejected", rules_fail)
        if dispatch.node_type == "review":
            assert review is not None
            r_repo, r_writer_branch, r_tip = review[:3]
            review_diff_sha256, diff_err = _rd_attr("_compute_remote_review_diff_sha256")(
                r_repo, r_writer_branch, eff_base, r_tip, state_dir=ledger.state_dir, config_dir=config_dir,
                git_runner=git_runner, expected_diff_sha256=dispatch.diff_sha256, deadline=submit_deadline, monotonic=mono,
            )
            if diff_err == "deadline_exceeded":
                return done_fn(dispatch, "rejected", "orca_submit_timeout")
            if diff_err or not review_diff_sha256:
                return done_fn(dispatch, "before_submit_point", diff_err or "review_diff_compute_failed")
            review = (r_repo, r_writer_branch, r_tip, review_diff_sha256)
            dispatch = dc_mod.replace(dispatch, diff_sha256=review_diff_sha256)
        # Re-check policy, data_level, Orca enabled/agents, and deadline right after git fetch (before writing spec).
        if post_fetch_err := _rd_attr("_gate_and_deadline")(final_gate, submit_deadline, mono, "orca_submit_timeout"):
            return done_fn(dispatch, "rejected", post_fetch_err)
        dispatch = dc_mod.replace(dispatch, rules_digest=remote_digest)
        if not (probe_mod.is_valid_base_sha(eff_base) and eff_base.strip("0")):
            return done_fn(dispatch, "rejected", "invalid_base_sha")
        try:
            ts = _rd_attr("_resolve_clock_ts")(now, clock)
            base_prompt = dispatch.spec_text if review else _rd_attr("_compose_remote_prompt")(
                dispatch, handover, node, events, orca_cfg.timeouts.collect_s, now=ts, verify_commands=verify
            )
            worker_spec = orca_mod.compose_worker_spec(
                base_prompt, branch=expected_branch, base_ref=eff_base, identity=orca_cfg.worker_identity, review=review
            )
        except (exec_mod.ExecLocalError, ledger_mod.LedgerError, OSError, ValueError) as exc:
            return done_fn(dispatch, "rejected", _rd_attr("_spec_setup_reason")(exc))
        spec_file, spec_err = _rd_attr("_write_remote_spec")(
            ledger, dispatch, worker_spec, readonly_review=(dispatch.node_type == "review")
        )
        if spec_err or spec_file is None:
            return done_fn(dispatch, "rejected", spec_err or "spec_setup_failed")
        binding = orca_mod.format_environment_binding(orca_cfg.environment, attempt_id=dispatch.attempt_id)
        before_load = load_mod.sample_local_load()
        # Re-check policy, data_level, Orca enabled/agents, and deadline after spec/telemetry I/O and before worktree/claim.
        if pre_claim_err := _rd_attr("_gate_and_deadline")(final_gate, submit_deadline, mono, "orca_submit_timeout"):
            return _rd_attr("_reject_unlinking")(dispatch, pre_claim_err, spec_file)
        created_wt_id: Optional[str] = None
        spawn_fn = _rd_attr("_spawn_orca_subprocess")
        if orca_agent == "opencode":
            assert dispatch.target_repo_key is not None
            created_wt_id, wt_err = orca_mod.precreate_remote_worktree(
                orca_cfg, repo_key=dispatch.target_repo_key, task_id=dispatch.task_id, node_id=dispatch.node_id,
                attempt_id=dispatch.attempt_id, base_sha=eff_base, spawn_fn=spawn_fn, runner=runner,
                timeout_s=float(eff_timeout), deadline=submit_deadline, monotonic=mono, pre_spawn_gate=final_gate,
            )
            if wt_err or not created_wt_id:
                return _rd_attr("_reject_unlinking")(dispatch, wt_err or "orca_worktree_create_failed", spec_file)
        try:
            task_title = orca_mod.build_task_title(dispatch.task_id, dispatch.node_id, dispatch.attempt_id)
            if created_wt_id is not None:
                argv = orca_mod.build_worker_start_argv(
                    orca_cfg, agent=orca_agent, task_title=task_title, spec_file=spec_file,
                    model=dispatch.launch_model or dispatch.model, existing_worktree=f"id:{created_wt_id}",
                    effort=dispatch.effort,
                )
            else:
                argv = orca_mod.build_worker_start_argv(
                    orca_cfg, repo_key=dispatch.target_repo_key, agent=orca_agent, task_title=task_title,
                    spec_file=spec_file, model=dispatch.launch_model or dispatch.model,
                    base_sha=eff_base, effort=dispatch.effort,
                )
        except (exec_mod.ExecLocalError, ledger_mod.LedgerError, OSError, ValueError) as exc:
            if created_wt_id is not None:
                orca_mod.remove_remote_worktree_best_effort(orca_cfg, created_wt_id, spawn_fn=spawn_fn, runner=runner)
            return _rd_attr("_reject_unlinking")(dispatch, _rd_attr("_spec_setup_reason")(exc), spec_file)
        # Lock order is ledger.exclusive_lock() -> remote_orca_oauth_select_lock; inside the selector lock
        # we check the pending guard, run remote account select, persist the write-ahead pending guard,
        # record the ledger write_ahead claim, spawn worker-start, and confirm binding (or persist pending)
        # before releasing the selector lock.
        select_lock_cm = None
        resolved_oauth_cfg_dir: Optional[pathlib.Path] = None
        if remote_oauth_account_id is not None:
            resolved_oauth_cfg_dir = policy_mod.resolve_config_dir(config_dir)
            try:
                select_lock_cm = _rd_attr("_remote_orca_oauth_select_lock")(
                    resolved_oauth_cfg_dir, orca_cfg.environment, deadline=submit_deadline, monotonic=mono, sleep=slp,
                )
                select_lock_cm.__enter__()
            except _rd_attr("_RemoteOAuthLockTimeout"):
                return _rd_attr("_reject_unlinking")(dispatch, "orca_submit_timeout", spec_file)
            except exec_mod.ExecLocalError:
                return _rd_attr("_reject_unlinking")(dispatch, "remote_oauth_select_lock_failed", spec_file)
        worker_start_entered = False
        oauth_guard_written = False
        oauth_finalized = False
        observed_dispatch_id: Optional[str] = None
        try:
            if remote_oauth_account_id is not None:
                assert select_argv is not None and resolved_oauth_cfg_dir is not None
                if post_lock_err := _rd_attr("_gate_and_deadline")(final_gate, submit_deadline, mono, "orca_submit_timeout"):
                    return _rd_attr("_reject_unlinking")(dispatch, post_lock_err, spec_file)
                pending_err = _rd_attr("_check_remote_orca_oauth_pending_before_select")(
                    resolved_oauth_cfg_dir, orca_cfg, runner=runner, submit_deadline=submit_deadline, monotonic=mono,
                )
                if pending_err is not None:
                    return _rd_attr("_reject_unlinking")(dispatch, pending_err, spec_file)
                sel_runner = account_select_runner if account_select_runner is not None else runner
                sel_rc, sel_stdout, _sel_stderr, sel_run_err = spawn_fn(
                    select_argv, runner=sel_runner, timeout_s=float(eff_timeout), deadline=submit_deadline,
                    monotonic=mono, require_complete_stderr=False, pre_spawn_gate=final_gate,
                )
                if isinstance(sel_run_err, str) and sel_run_err.startswith("pre_spawn_gate:"):
                    return _rd_attr("_reject_unlinking")(dispatch, sel_run_err.split(":", 1)[1], spec_file)
                if sel_run_err in ("deadline_exceeded", "timeout"):
                    return _rd_attr("_reject_unlinking")(dispatch, "orca_submit_timeout", spec_file)
                if sel_run_err is not None or sel_rc != 0:
                    return _rd_attr("_reject_unlinking")(dispatch, "remote_oauth_account_select_failed", spec_file)
                sel_parse_err = orca_mod.parse_remote_account_select_output(sel_stdout, remote_oauth_account_id)
                if sel_parse_err is not None:
                    return _rd_attr("_reject_unlinking")(dispatch, sel_parse_err, spec_file)
                if post_select_err := _rd_attr("_gate_and_deadline")(final_gate, submit_deadline, mono, "orca_submit_timeout"):
                    return _rd_attr("_reject_unlinking")(dispatch, post_select_err, spec_file)
                try:
                    _rd_attr("_write_remote_orca_oauth_pending")(
                        resolved_oauth_cfg_dir, orca_cfg.environment, dispatch_id=None,
                        account_handle=dispatch.account_handle, reason="remote_oauth_launch_in_progress", recorded_at=ts,
                    )
                    oauth_guard_written = True
                except (OSError, exec_mod.ExecLocalError):
                    return _rd_attr("_reject_unlinking")(dispatch, "remote_oauth_pending_unconfirmed", spec_file)
            _rd_attr("_append_write_ahead_claim")(ledger, dispatch, placement, ts, orca_cfg.command)
            worker_start_entered = True
            # Spawn builds scrubbed env, then runs final_gate and the deadline check as the last step before Popen.
            rc, stdout, stderr, run_err = spawn_fn(
                argv, runner=runner, timeout_s=float(eff_timeout), deadline=submit_deadline,
                monotonic=mono, require_complete_stderr=True, pre_spawn_gate=final_gate,
            )

            def _finalize_oauth(status: str, *, submitted: Optional[bool], dispatch_id: Optional[str], out: str = "") -> None:
                nonlocal oauth_finalized
                if remote_oauth_account_id is not None:
                    assert resolved_oauth_cfg_dir is not None
                    oauth_finalized = True
                    _rd_attr("_finalize_remote_orca_oauth_codex_launch")(
                        resolved_oauth_cfg_dir, orca_cfg, runner=runner, status=status, submitted=submitted,
                        dispatch_id=dispatch_id, stdout=out, account_handle=dispatch.account_handle,
                        recorded_at=ts, submit_deadline=submit_deadline, monotonic=mono, sleep=slp,
                    )

            def _gate_reject(reason, *, exit_code=None, oauth_status="rejected"):
                if created_wt_id is not None:
                    orca_mod.remove_remote_worktree_best_effort(orca_cfg, created_wt_id, spawn_fn=spawn_fn, runner=runner)
                _finalize_oauth(oauth_status, submitted=False, dispatch_id=None)
                extra = {} if exit_code is None else {"exit_code": exit_code}
                _rd_attr("_append_terminal_rows")(
                    ledger, [_rd_attr("_before_submit_receipt")(dispatch, placement, ts, reason, **extra)]
                )
                return done_fn(dispatch, "rejected", reason, spec_file=spec_file, submit_point=orca_mod.SUBMIT_POINT, **extra)

            if isinstance(run_err, str) and run_err.startswith("pre_spawn_gate:"):
                return _gate_reject(run_err.split(":", 1)[1], oauth_status="before_submit_point")
            if run_err == "deadline_exceeded":
                return _gate_reject("orca_submit_timeout", oauth_status="before_submit_point")
            verdict = orca_mod.classify_submit_outcome(rc, stdout, stderr, run_err)
            if verdict.dispatch_id and orca_mod.is_valid_dispatch_id(verdict.dispatch_id):
                observed_dispatch_id = verdict.dispatch_id
            if verdict.outcome == "rejected":
                return _gate_reject(verdict.reason or "orca_submit_rejected", exit_code=rc, oauth_status="rejected")
            if verdict.outcome == "submitted" and verdict.dispatch_id:
                if created_wt_id is not None:
                    probe_mod.register_precreated_worktree(
                        ledger.state_dir, orca_cfg.environment, verdict.dispatch_id, created_wt_id,
                    )
                sub = _rd_attr("_append_submit")(
                    ledger, dispatch, placement, ts, sample_ref=verdict.dispatch_id,
                    branch=expected_branch, binding=binding, before_load=before_load,
                )
                _finalize_oauth("submitted", submitted=True, dispatch_id=verdict.dispatch_id, out=stdout)
                return done_fn(
                    sub, "submitted", dispatch_id=verdict.dispatch_id, spec_file=spec_file,
                    submit_point=orca_mod.SUBMIT_POINT, exit_code=0,
                )
            # Terminal failure: record dispatch_id (if seen) and Orca environment, never resubmit, release the slot.
            if created_wt_id is not None and verdict.dispatch_id and orca_mod.is_valid_dispatch_id(verdict.dispatch_id):
                probe_mod.register_precreated_worktree(
                    ledger.state_dir, orca_cfg.environment, verdict.dispatch_id, created_wt_id,
                )
            unk_ledger_reason, fail_rc = f"orca_submit_unknown:env={orca_cfg.environment}", (rc if (isinstance(rc, int) and rc != 0) else 1)
            failed_disp = dc_mod.replace(dispatch, branch=expected_branch)
            _rd_attr("_append_terminal_rows")(
                ledger,
                _rd_attr("_failed_terminal_rows")(
                    failed_disp, placement, ts, unk_ledger_reason, sample_ref=verdict.dispatch_id,
                    branch=expected_branch, exit_code=fail_rc, before_submit=True,
                ),
            )
            _finalize_oauth("unknown_submitted", submitted=None, dispatch_id=verdict.dispatch_id, out=stdout)
            return done_fn(
                failed_disp, "failed", "orca_submit_unknown", dispatch_id=verdict.dispatch_id,
                spec_file=spec_file, submit_point=orca_mod.SUBMIT_POINT, exit_code=rc,
            )
        except BaseException:
            if created_wt_id is not None and not worker_start_entered:
                orca_mod.remove_remote_worktree_best_effort(orca_cfg, created_wt_id, spawn_fn=spawn_fn, runner=runner)
            if remote_oauth_account_id is not None and oauth_guard_written and not oauth_finalized:
                assert resolved_oauth_cfg_dir is not None
                if not worker_start_entered:
                    try:
                        _rd_attr("_clear_remote_orca_oauth_pending")(resolved_oauth_cfg_dir, orca_cfg.environment)
                    except (OSError, exec_mod.ExecLocalError):
                        pass
                else:
                    try:
                        _rd_attr("_write_remote_orca_oauth_pending")(
                            resolved_oauth_cfg_dir, orca_cfg.environment, dispatch_id=observed_dispatch_id,
                            account_handle=dispatch.account_handle, reason="remote_oauth_binding_unconfirmed", recorded_at=ts,
                        )
                    except (OSError, exec_mod.ExecLocalError):
                        pass
            raise
        finally:
            if select_lock_cm is not None:
                select_lock_cm.__exit__(None, None, None)


def _release_orca_worker(
    orca_cfg: orca_remote.OrcaRemoteConfig,
    execution: exec_local.ExecutionResult,
    dispatch_id: str,
    *,
    eff_placement: str,
    ledger: _ledger.Ledger,
    runner,
    rec_ts: float,
    timeout_s: Optional[float] = None,
    deadline: Optional[float] = None,
    monotonic: Optional[Callable[[], float]] = None,
    config_dir: Any = None,
    release_claim_reason: Optional[str] = None,
    receipt: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    orca_mod = _rd_attr("orca_remote")
    exec_mod = _rd_attr("exec_local")
    if orca_cfg is None or not orca_cfg.enabled:
        return {"released": False, "status": "refused", "reason": "remote_a_orca_unconfigured"}
    eff_timeout = float(orca_cfg.timeouts.release_s) if timeout_s is None else float(timeout_s)

    def _release_gate() -> Optional[str]:
        if config_dir is None:
            return None if orca_cfg.enabled else "remote_a_orca_unconfigured"
        cur_orca, cur_err = orca_mod.load_orca_remote_config(config_dir=config_dir, check_exec=False)
        if cur_err or cur_orca is None or not cur_orca.enabled:
            return "remote_a_orca_unconfigured"
        return "orca_environment_changed" if cur_orca.environment != orca_cfg.environment else None

    run_err = None

    def spawn(argv, env):
        nonlocal run_err
        rc, _, _, run_err = _rd_attr("_spawn_orca_subprocess")(
            argv,
            runner=runner,
            timeout_s=eff_timeout,
            deadline=deadline,
            monotonic=monotonic,
            pre_spawn_gate=_release_gate,
            env=env,
        )
        return rc

    if dispatch_id != execution.dispatch_id or eff_placement != orca_mod.PLACEMENT:
        rc, refusal = None, "dispatch_not_in_ledger"
    else:
        rc, refusal = orca_mod.run_worker_cleanup(
            orca_cfg,
            events=ledger.read_events(),
            graph=execution.task_id,
            node=execution.node_id,
            attempt=execution.attempt_id,
            fence=execution.fence,
            dispatch_id=dispatch_id,
            verb="worker-release",
            env=exec_mod._scrubbed_worker_env(),
            spawn=spawn,
        )
    if run_err and run_err.startswith("pre_spawn_gate:"):
        refusal = run_err.split(":", 1)[1]
    if refusal:
        _rd_attr("record_orca_cleanup_refusal")(ledger, execution.node_id, execution.attempt_id, refusal, now=rec_ts)
        return {"released": False, "status": "refused", "reason": refusal}
    if run_err == "deadline_exceeded":
        rc, rel_state, rel_status, rel_reason = None, "release_pending", "release_failed", "orca_worker_release_deadline_exceeded"
    elif run_err is None and rc == 0:
        rel_state, rel_status, rel_reason = "released", "released", None
    else:
        rel_state, rel_status, rel_reason = "release_pending", "release_failed", f"orca_worker_release_{run_err or f'exit_{rc}'}"
    ev = _rd_attr("_worker_release_row")(
        execution, eff_placement, rec_ts, sample_ref=dispatch_id, state=rel_state, status=rel_status, reason=rel_reason, exit_code=rc
    )
    rows = [receipt, ev] if receipt is not None else [ev]
    if release_claim_reason is not None and rel_status == "released":
        rows.append(
            _rd_attr("_attempt_failed_release_row")(
                execution, eff_placement, rec_ts, release_claim_reason, sample_ref=dispatch_id, branch=execution.branch
            )
        )
    _rd_attr("_append_terminal_rows")(ledger, rows)
    if rel_status == "released":
        probe_mod = _rd_attr("orca_probe")
        wt_id = probe_mod.load_precreated_worktree(ledger.state_dir, orca_cfg.environment, dispatch_id)
        if wt_id is not None:
            removed = orca_mod.remove_remote_worktree_best_effort(
                orca_cfg, wt_id, spawn_fn=_rd_attr("_spawn_orca_subprocess"), runner=runner,
                timeout_s=eff_timeout, deadline=deadline, monotonic=monotonic, pre_spawn_gate=_release_gate,
            )
            if removed:
                probe_mod.clear_precreated_worktree(ledger.state_dir, orca_cfg.environment, dispatch_id)
    return ev


def _read_orca_review_verdict(sub, branch, commit, state_dir, config_dir, git_runner, deadline, mono):
    """Read the verdict and rehash the writer diff from an isolated collect clone."""
    cursor_cloud = _lazy_mod("cursor_cloud")
    exec_mod = _rd_attr("exec_local")
    accept_mod = _rd_attr("accept")
    subproc_mod = _rd_attr("subprocess")
    orca_mod = _rd_attr("orca_remote")

    try:
        cfg = exec_mod.load_local_exec_config(config_dir=config_dir)
        url = cfg.repo_push_urls.get(sub["repo"])
        if not accept_mod._is_valid_push_url(url):
            return None, "missing_push_url"

        def bounded_git(argv, *, cwd, env, timeout):
            remaining = deadline - mono()
            if remaining <= 0:
                raise subproc_mod.TimeoutExpired(argv, 0)
            fn = git_runner or exec_mod.default_runner
            return fn(argv, cwd=cwd, env=env, timeout=min(timeout, remaining))

        tip, filename = sub["commit"], orca_mod.REVIEW_VERDICT_FILE
        obj = f"{commit}:{filename}"
        timeout = float(accept_mod.DEFAULT_CMD_TIMEOUT_S)
        with cursor_cloud._fetched_bare(
            cfg.git_cmd,
            url,
            branch,
            commit,
            state_dir,
            tuple(cfg.repos.values()),
            bounded_git,
            timeout,
            push_credential=cfg.push_credential,
        ) as (bare, home, scratch, run, err):
            if err:
                return None, "review_fetch_failed" if err == "cursor_fetch_failed" else err

            def git_output(*args):
                result, err = run("-C", bare, *args)
                return result.stdout if not err and result.returncode == 0 else ""

            if git_output("rev-list", "--parents", "-n", "1", commit).split() != [commit, tip]:
                return None, "review_verdict_wrong_parent"
            changes = git_output("diff-tree", "-r", "--raw", "-z", "--no-renames", "--no-commit-id", tip, commit)
            rows, err = accept_mod._parse_git_diff_raw_z(changes)
            if err or rows != [("000000", "100644", "A", filename)]:
                return None, "review_verdict_wrong_files"
            size = git_output("cat-file", "-s", obj).strip()
            if not size.isdecimal() or not 0 < int(size) <= cursor_cloud.REVIEW_VERDICT_MAX_BYTES:
                return None, "invalid_review_verdict_size"
            raw, err = cursor_cloud._read_git_blob_bytes(cfg.git_cmd, bare, obj, home, scratch, bounded_git, timeout)
            if err or raw is None:
                return None, "invalid_review_verdict" if err == "invalid_utf8" else "review_fetch_failed"
            if len(raw) != int(size):
                return None, "invalid_review_verdict_size"
            doc, _ = accept_mod._loads_json_strict(raw.decode("utf-8"))
            verdict, v_err_code, _ = accept_mod._validate_strict_verdict(doc, expected_binding=(sub["repo"], sub["sha"], tip))
            if verdict is None:
                if v_err_code == "invalid_binding":
                    return None, "review_verdict_incomplete"
                return None, "invalid_review_verdict"
            if verdict["repo"] != sub["repo"] or (verdict["base"], verdict["tip"]) != (sub["sha"], tip):
                return None, "review_verdict_incomplete"
            digest, _, err = accept_mod.compute_diff_sha256(bare, sub["sha"], tip, runner=lambda argv, **_: run(*argv[1:])[0])
            if err or digest != verdict["diff_sha256"] or sub.get("diff_sha256", digest) != digest:
                return None, "review_diff_hash_mismatch"
            return raw, None
    except (OSError, ValueError, exec_mod.ExecLocalError):
        return None, "invalid_review_verdict"


def _record_remote_gateway_usage(
    ledger: _ledger.Ledger,
    execution: Optional[exec_local.ExecutionResult],
    sub_ev: Optional[Mapping[str, Any]],
    rec_ts: Any,
    *,
    config_dir: Any = None,
    gateway_runner: Optional[gateway_usage.RunnerFn] = None,
    query_ts: Optional[float] = None,
) -> None:
    submit = sub_ev or {}
    _rd_attr("gateway_usage").record_seat_usage(
        ledger,
        node_id=execution.node_id if execution else submit.get("node"),
        attempt=execution.attempt_id if execution else submit.get("attempt"),
        fence=execution.fence if execution else submit.get("fence"),
        agent=(execution.agent if execution else None) or submit.get("agent"),
        lane=submit.get("lane") or (execution.lane if execution else None),
        model=submit.get("model") or (execution.model if execution else None),
        launch_model=submit.get("launch_model") or (execution.launch_model if execution else None),
        submit_ts=submit.get("timestamp"),
        receipt_ts=rec_ts,
        query_ts=query_ts,
        config_dir=config_dir,
        runner=gateway_runner,
    )


# During a collection a failed worker-show is a missing observation, not an answer: this long in a row ends it.
MAX_MISSING_POLL_S = 120.0
_NO_DISPATCH_CODES = frozenset({"dispatch_not_found", "worker_not_found", "unknown_dispatch"})
_MESSAGE_DISPATCH_ID = r"[\"'`]?ctx_[a-z0-9]{1,64}[\"'`]?"
_NO_DISPATCH_TEXT_RE = re.compile(
    r"(?:(?:no such|unknown) dispatch(?: id)?"
    rf"|dispatch(?: context)?(?: id)?(?::? {_MESSAGE_DISPATCH_ID})? (?:was )?(?:not found|does not exist))"
    rf"(?::? {_MESSAGE_DISPATCH_ID})?[.!]?",
    re.IGNORECASE,
)


_DEAD_REVIEW_STATES = frozenset({"errored", "dead", "stopped", "failed", "cancelled", "canceled"})
_DEAD_WRITER_STATES = _DEAD_REVIEW_STATES | {"exited"}
_WRITER_DEAD_POLLS = 2  # A writer session that is just being restarted is not dead: one such answer does not count.


def _is_missing_poll(rc: Optional[int], run_err: Optional[str], stdout: str, poll: orca_remote.WorkerPollResult) -> bool:
    """True when a worker-show call told nothing about the dispatch; another dispatch or "no such dispatch" is an answer."""
    orca_mod = _rd_attr("orca_remote")
    if run_err is not None or rc is None:
        return True
    if poll.dispatch_id is not None:
        if poll.reason == "dispatch_id_mismatch":
            return False
        return rc != 0 or poll.reason == "missing_worker_state"
    doc, _ = orca_mod._parse_bounded_json_obj(stdout)
    if doc is None or doc.get("ok") is not False:
        return True
    error = doc.get("error")
    text = error.get("message") if isinstance(error, Mapping) else error
    return not (
        orca_mod._extract_error_code(doc) in _rd_attr("_NO_DISPATCH_CODES")
        or (isinstance(text, str) and _rd_attr("_NO_DISPATCH_TEXT_RE").fullmatch(text.strip()))
    )


def _collect_orca_remote(
    execution: exec_local.ExecutionResult,
    *,
    ledger: _ledger.Ledger,
    timeout_s: Optional[float] = None,
    placement=None,
    config_dir=None,
    runner=None,
    git_runner=None,
    now=None,
    sleep: Optional[Callable[[float], None]] = None,
    monotonic: Optional[Callable[[], float]] = None,
    gateway_runner: Optional[gateway_usage.RunnerFn] = None,
) -> CollectResult:
    """Poll Orca worker-show within one shared deadline, resolve SHA via ls-remote, record receipt, and release worker."""
    orca_mod = _rd_attr("orca_remote")
    exec_mod = _rd_attr("exec_local")
    accept_mod = _rd_attr("accept")
    load_mod = _rd_attr("load_telemetry")
    dc_mod = _rd_attr("dataclasses")
    time_mod = _rd_attr("time")
    collect_result = _rd_attr("CollectResult")

    did, tid, br = execution.dispatch_id, execution.task_id, execution.branch
    refuse = lambda r: collect_result("refused", did, tid, br, None, r)
    orca_cfg, orca_err = orca_mod.load_orca_remote_config(config_dir=config_dir, check_exec=(runner is None))
    try:
        ts = exec_mod._resolve_now(now)
        ids_ok = bool(
            did
            and tid
            and br
            and orca_mod.is_valid_dispatch_id(did)
            and exec_mod._validate_identifier(tid, "task_id")
            and accept_mod._is_valid_branch_name(br)
            and not exec_mod._contains_sensitive_ledger_value(br)
        )
    except (ValueError, exec_mod.ExecLocalError):
        ts, ids_ok = None, False
    eff_t = (orca_cfg.timeouts.collect_s if orca_cfg else None) if timeout_s is None else timeout_s
    err = (
        "not_submitted"
        if (execution.status != "submitted" or execution.submitted is not True or not (did and tid and br))
        else "invalid_timeout"
        if (timeout_s is not None and not _rd_attr("_valid_wait_timeout")(timeout_s))
        else "invalid_collect_args"
        if (not ids_ok or ts is None)
        else ("remote_a_orca_unconfigured" if (orca_err in (None, "missing_orca_config") or not orca_cfg or not orca_cfg.enabled) else orca_err)
        if (orca_err or not orca_cfg or not orca_cfg.enabled)
        else None
    )
    if err:
        return refuse(err)
    assert orca_cfg is not None and did is not None and tid is not None and br is not None and eff_t is not None and ts is not None

    def refuse_cleanup(reason):
        _rd_attr("record_orca_cleanup_refusal")(ledger, execution.node_id, execution.attempt_id, reason, now=ts)
        return refuse(reason)

    pending_failed_rec: Optional[Mapping[str, Any]] = None
    unsettled_released: Optional[Tuple[Optional[Mapping[str, Any]], Mapping[str, Any]]] = None
    with ledger.exclusive_lock():
        all_events = ledger.read_events()
        sub_ev, st_err = _rd_attr("_submit_state")(all_events, execution)
        if st_err:
            return refuse(st_err)
        if sub_ev is None:
            return refuse("missing_submit")
        sub_pl, sub_agent = sub_ev.get("placement"), sub_ev.get("agent")
        if not _rd_attr("_uses_orca_remote")(sub_agent, sub_pl):
            return refuse("remote_backend_mismatch")
        if placement is not None and placement != sub_pl:
            return refuse("remote_placement_mismatch")
        if execution.agent is not None and execution.agent != sub_agent:
            return refuse("remote_agent_mismatch")
        if (
            orca_mod.cleanup_submit(
                all_events,
                graph=tid,
                node=execution.node_id,
                attempt=execution.attempt_id,
                fence=execution.fence,
                dispatch_id=did,
            )
            is not sub_ev
        ):
            return refuse_cleanup("dispatch_not_in_ledger")
        recorded_env, is_attempt_task = orca_mod.parse_environment_binding(sub_ev.get("reason"), expected_env=orca_cfg.environment)
        if recorded_env is None:
            return refuse_cleanup("missing_recorded_orca_environment")
        if recorded_env != orca_cfg.environment:
            return refuse_cleanup("orca_environment_changed")
        task = _rd_attr("_cloud_task")(tid, execution.attempt_id) if is_attempt_task else tid
        is_review = sub_ev.get("node_type") == "review"
        expected_branch = _rd_attr("_orca_review_branch")(execution.node_id, execution.attempt_id) if is_review else f"workro/{task}"
        if br != expected_branch or (is_review and br != sub_ev.get("branch")):
            return refuse("invalid_remote_branch")
        if (record_err := _rd_attr("_review_record_reason")(execution, sub_ev, br)):
            return refuse(record_err)
        eff_cfg, eff_placement = dc_mod.replace(orca_cfg, environment=recorded_env), sub_pl
        submit_ts, before_load = sub_ev.get("timestamp"), sub_ev.get("local_load_before")
        raw_rd = execution.rules_digest or sub_ev.get("rules_digest")
        eff_rules_digest = raw_rd if (isinstance(raw_rd, str) and exec_mod._HEX64_RE.match(raw_rd)) else None
        sub_idx = next((i for i in range(len(all_events) - 1, -1, -1) if all_events[i] is sub_ev or all_events[i] == sub_ev), -1)
        after_sub = [e for e in all_events[sub_idx + 1:] if e.get("node") == execution.node_id] if sub_idx >= 0 else []
        unsettled_released = _rd_attr("_unsettled_released_orca_failure")(after_sub, sub_ev)
        pending_failed_rec = None if unsettled_released is not None else _rd_attr("_pending_orca_failed_release_receipt")(after_sub, sub_ev)
    mono, slp = monotonic or time_mod.monotonic, sleep or time_mod.sleep
    deadline = mono() + float(eff_t)

    def _release(when, reason, receipt=None):
        return _rd_attr("_release_orca_worker")(
            eff_cfg,
            execution,
            did,
            eff_placement=eff_placement,
            ledger=ledger,
            runner=runner,
            rec_ts=when,
            timeout_s=float(eff_cfg.timeouts.release_s),
            deadline=deadline,
            monotonic=mono,
            config_dir=config_dir,
            release_claim_reason=reason,
            receipt=receipt,
        )

    # Crash recovery: durable worker_release=released without its follow-up receipt/release. Complete once, do not re-invoke Orca.
    if unsettled_released is not None:
        rec_ts = ts if now is not None else time_mod.time()
        failed_rec, rel_ev_prev = unsettled_released
        fail_reason = str((failed_rec.get("reason") if failed_rec else None) or rel_ev_prev.get("reason") or "orca_worker_failed")
        _rd_attr("reconcile_released_orca_failures")(
            ledger, node_id=execution.node_id, now=rec_ts, config_dir=config_dir, gateway_runner=gateway_runner,
        )
        return collect_result("failed", did, tid, br, 1, fail_reason)
    # A verified failed receipt whose worker-release stayed release_pending: retry release and free the slot once confirmed.
    if pending_failed_rec is not None:
        rec_ts = ts if now is not None else time_mod.time()
        fail_reason = str(pending_failed_rec.get("reason") or "orca_worker_failed")
        rel_t0 = mono()
        rel_ev = _release(rec_ts, fail_reason)
        rel_elapsed = max(0.0, mono() - rel_t0)
        if rel_ev.get("status") == "refused":
            return refuse(str(rel_ev.get("reason") or "remote_a_orca_unconfigured"))
        eff_rec_ts = pending_failed_rec.get("timestamp") if pending_failed_rec.get("timestamp") is not None else rec_ts
        _rd_attr("_record_remote_gateway_usage")(
            ledger,
            execution,
            sub_ev,
            eff_rec_ts,
            config_dir=config_dir,
            gateway_runner=gateway_runner,
            query_ts=max(time_mod.time(), rec_ts + rel_elapsed),
        )
        if rel_ev.get("status") == "released":
            return collect_result("failed", did, tid, br, 1, fail_reason)
        return collect_result("failed", did, tid, br, 1, str(rel_ev.get("reason") or "orca_worker_release_failed"))

    def _collect_gate() -> Optional[str]:
        cur_orca, cur_err = orca_mod.load_orca_remote_config(config_dir=config_dir, check_exec=False)
        if cur_err or cur_orca is None or not cur_orca.enabled:
            return "remote_a_orca_unconfigured"
        return "orca_environment_changed" if cur_orca.environment != recorded_env else None

    show_argv = orca_mod.build_worker_show_argv(eff_cfg, did)
    poll, poll_rc, poll_err, timed_out, early_commit_err, early_commit_sha = None, None, None, False, None, None
    poll_deadline, dead_polls, dead_state = deadline, 0, None
    missing_poll_exhausted, last_missing_reason = False, None
    dead_states = _rd_attr("_DEAD_REVIEW_STATES") if is_review else _rd_attr("_DEAD_WRITER_STATES")
    max_missing_poll_s = _rd_attr("MAX_MISSING_POLL_S")
    writer_dead_polls = _rd_attr("_WRITER_DEAD_POLLS")
    while True:
        rc, stdout, _, run_err = _rd_attr("_spawn_orca_subprocess")(
            show_argv, runner=runner, timeout_s=float(eff_cfg.timeouts.poll_s), deadline=poll_deadline, monotonic=mono, pre_spawn_gate=_collect_gate
        )
        if isinstance(run_err, str) and run_err.startswith("pre_spawn_gate:"):
            return refuse(run_err.split(":", 1)[1])
        if run_err == "deadline_exceeded":
            # No command was started: poll and poll_err still describe the last one that was.
            if poll_deadline < deadline:
                missing_poll_exhausted = True
            timed_out = poll_deadline == deadline
            break
        observation = orca_mod.parse_worker_show_response(stdout, expected_dispatch_id=did)
        missing = _rd_attr("_is_missing_poll")(rc, run_err, stdout, observation)
        seen_at = mono()
        timed_out = seen_at >= poll_deadline and poll_deadline == deadline
        if seen_at >= poll_deadline and not timed_out and not missing:
            # This answer arrived after the missing observations had already expired.
            if poll_deadline < deadline:
                missing_poll_exhausted = True
            break
        poll, poll_rc, poll_err = observation, rc, None
        if run_err is not None or rc is None:
            poll_err = f"orca_poll_{run_err or 'error'}"
        elif rc != 0:
            poll_err = f"orca_poll_exit_{rc}"
        if timed_out:
            break
        if missing:
            dead_polls = 0
            dead_state = None
            last_missing_reason = f"collect_{poll_err or (poll.reason if poll else 'orca_poll_unknown') or 'orca_poll_unknown'}"
            poll_deadline = min(poll_deadline, seen_at + max_missing_poll_s)
            if seen_at >= poll_deadline:
                if poll_deadline < deadline:
                    missing_poll_exhausted = True
                break
            slp(min(float(eff_cfg.poll_interval_s), poll_deadline - seen_at))
            continue
        if poll_err is not None:
            break
        poll_deadline = deadline
        # Workers that are already dead must not wait out collect_timeout. A pushed branch still collects; a missing one reuses the failed-receipt path.
        # waitingOnHuman "unknown" hides a dead state as a non-terminal poll; treat that the same way. Live running/working stays on the re-poll path.
        dead_unknown = poll.status == "unknown" and poll.reason == "waiting_on_human_unknown"
        dead = poll.raw_state in dead_states and (poll.status == "running" or dead_unknown)
        if is_review:
            dead_polls = dead_polls + 1 if dead else 0
        elif dead and poll.liveness_allows_death:
            dead_polls = dead_polls + 1 if poll.raw_state == dead_state else 1
            dead_state = poll.raw_state
        else:
            dead_polls, dead_state = 0, None
        if dead_polls >= (1 if is_review else writer_dead_polls):
            sha, sha_err = _rd_attr("_ls_remote_commit_at_collect")(
                execution.target_repo_key,
                br,
                config_dir=config_dir,
                git_runner=git_runner,
                deadline=deadline,
                mono=mono,
                slp=slp,
                pause_s=float(eff_cfg.poll_interval_s),
            )
            if sha_err == "deadline_exceeded" or mono() > deadline:
                timed_out = True
                break
            unreadable = sha_err is not None and sha_err != "remote_commit_not_found"
            if sha_err in ("ls_remote_failed", "ls_remote_malformed") or (unreadable and not is_review):
                early_commit_err = sha_err
                poll = orca_mod.WorkerPollResult(status="done", raw_state=poll.raw_state, dispatch_id=poll.dispatch_id, task_title=poll.task_title)
                break
            if sha or sha_err == "remote_commit_not_found":
                if not is_review:
                    early_commit_sha = sha
                poll = orca_mod.WorkerPollResult(
                    status="done" if sha else "failed",
                    raw_state=poll.raw_state,
                    dispatch_id=poll.dispatch_id,
                    task_title=poll.task_title,
                    reason=None if sha else f"orca_worker_{poll.raw_state}",
                )
                break
        contradictory_waiting = poll.status == "needs_human" and poll.raw_state in orca_mod._FAILED_STATES
        non_terminal_unknown = orca_mod.is_non_terminal_unknown_poll(poll)
        if poll.status != "running" and not contradictory_waiting and not non_terminal_unknown and not (not is_review and dead):
            break
        remaining = deadline - mono()
        if remaining <= 0:
            timed_out = True
            break
        slp(min(float(eff_cfg.poll_interval_s), remaining))
    rec_ts = ts if now is not None else time_mod.time()
    load_delta = load_mod.delta_from_before(before_load)
    usage = exec_mod._build_usage(None, duration_s=exec_mod._compute_duration_s(submit_ts, rec_ts), default_source="remote_script")
    commit_sha, commit_err, verdict_raw = None, early_commit_err, None
    if not timed_out and poll_err is None and poll is not None and poll.status == "done" and commit_err is None:
        if early_commit_sha is not None:
            commit_sha = early_commit_sha
        else:
            commit_sha, commit_err = _rd_attr("_ls_remote_commit_at_collect")(
                execution.target_repo_key, br, config_dir=config_dir, git_runner=git_runner, deadline=deadline, mono=mono, slp=slp
            )
        if is_review and commit_sha and commit_err is None:
            writer_err = _rd_attr("_verify_writer_ref_at_collect")(
                all_events, ledger.state_dir, sub_ev, config_dir=config_dir, git_runner=git_runner, deadline=deadline, mono=mono, slp=slp,
            )
            if writer_err:
                commit_err = writer_err
            else:
                verdict_raw, commit_err = _rd_attr("_read_orca_review_verdict")(
                    sub_ev, br, commit_sha, ledger.state_dir, config_dir, git_runner, deadline, mono
                )
        if commit_err == "deadline_exceeded" or mono() > deadline:
            timed_out, commit_sha, commit_err = True, None, None
    receipt, release_claim_reason = None, None
    with ledger.exclusive_lock():
        if (re_err := _rd_attr("_submit_state")(ledger.read_events(), execution)[1]):
            return refuse(re_err)
        report: Dict[str, Any] = {}
        if verdict_raw is not None and not timed_out and commit_err is None:
            stored, fin_err = _rd_attr("_commit_recorded_verdict")(ledger, execution, sub_ev, verdict_raw)
            commit_err, verdict_raw, report["report_path"] = (fin_err, None, None) if fin_err else (None, verdict_raw, stored)
        common = {"usage": usage, "rules_digest": eff_rules_digest, "local_load_delta": load_delta}
        if timed_out:
            if (
                not is_review
                and poll_err is None
                and poll is not None
                and poll.raw_state not in dead_states
                and (poll.status == "running" or (poll.status == "unknown" and poll.reason == "waiting_on_human_unknown"))
                and not poll.liveness_allows_death
            ):
                # The last poll saw the writer at work: keep the attempt open, so that a resume collects the same dispatch.
                ledger.append(
                    _rd_attr("_event")(
                        execution, eff_placement, rec_ts, "receipt", state="retryable_failed", status="backpressure", reason="collect_timeout", exit_code=20, **common
                    )
                )
            else:
                _rd_attr("_append_terminal_rows")(
                    ledger, [_rd_attr("_unknown_submitted_row")(execution, eff_placement, rec_ts, "collect_timeout", exit_code=poll_rc)]
                )
            result = collect_result("needs_human", did, tid, br, poll_rc, "collect_timeout")
        elif missing_poll_exhausted:
            reason = last_missing_reason or "collect_orca_poll_unknown"
            exit_code = 24
            ledger.append(
                _rd_attr("_event")(
                    execution, eff_placement, rec_ts, "receipt", state="retryable_failed", status="backpressure", reason=reason, exit_code=exit_code, **common
                )
            )
            result = collect_result("failed", did, tid, br, exit_code, reason)
        elif poll_err is not None or poll is None or poll.status == "unknown":
            reason = f"collect_{poll_err or (poll.reason if poll else 'orca_poll_unknown') or 'orca_poll_unknown'}"
            _rd_attr("_append_terminal_rows")(
                ledger, [_rd_attr("_unknown_submitted_row")(execution, eff_placement, rec_ts, reason, exit_code=poll_rc)]
            )
            result = collect_result("failed", did, tid, br, poll_rc, reason)
        elif poll.status == "needs_human":
            # Non-terminal resumable receipt: backpressure/waiting_on_human stays re-pollable and unreleased.
            ledger.append(
                _rd_attr("_event")(
                    execution, eff_placement, rec_ts, "receipt", state="retryable_failed", status="backpressure", reason="waiting_on_human", exit_code=20, **common
                )
            )
            result = collect_result("needs_human", did, tid, br, 20, "waiting_on_human")
        elif poll.status == "failed":
            fail_reason = poll.reason or "orca_worker_failed"
            receipt = _rd_attr("_terminal_receipt_row")(execution, eff_placement, rec_ts, "failed", fail_reason, exit_code=1, **common)
            result, release_claim_reason = collect_result("failed", did, tid, br, 1, fail_reason), fail_reason
        elif commit_err in ("ls_remote_failed", "ls_remote_malformed", "review_fetch_failed", "review_verdict_write_failed"):
            reason, exit_code = f"collect_{commit_err}", (23 if commit_err in ("ls_remote_failed", "ls_remote_malformed") else 24)
            ledger.append(
                _rd_attr("_event")(
                    execution, eff_placement, rec_ts, "receipt", state="retryable_failed", status="backpressure", reason=reason, exit_code=exit_code, **common
                )
            )
            result = collect_result("failed", did, tid, br, exit_code, reason)
        elif is_review and commit_err:
            receipt = _rd_attr("_terminal_receipt_row")(execution, eff_placement, rec_ts, "failed", commit_err, exit_code=1, **common)
            result, release_claim_reason = collect_result("failed", did, tid, br, 1, commit_err), commit_err
        elif commit_err is not None or not commit_sha:
            # Unsuccessful SHA collection: fail closed and never release the worker.
            reason = f"collect_{commit_err or 'remote_commit_not_found'}"
            _rd_attr("_append_terminal_rows")(
                ledger, [_rd_attr("_unknown_submitted_row")(execution, eff_placement, rec_ts, reason, exit_code=0)]
            )
            result = collect_result("failed", did, tid, br, 0, reason)
        else:
            receipt = _rd_attr("_terminal_receipt_row")(
                execution, eff_placement, rec_ts, "completed", "pushed", exit_code=0, commit=commit_sha, **common, **report
            )
            result = collect_result("pushed", did, tid, br, 0, "pushed", commit_sha)
        if receipt is not None:
            # A completed or failed review receipt settles the seat. Commit it with
            # the cleanup outcome only after authorization and the final gate pass.
            rel_t0 = mono()
            release = _release(rec_ts, release_claim_reason, receipt)
            rel_elapsed = max(0.0, mono() - rel_t0)
            if release.get("status") == "refused":
                return refuse(release["reason"])
    if receipt is not None:
        _rd_attr("_record_remote_gateway_usage")(
            ledger,
            execution,
            sub_ev,
            rec_ts,
            config_dir=config_dir,
            gateway_runner=gateway_runner,
            query_ts=max(time_mod.time(), rec_ts + rel_elapsed),
        )
    return result


from . import orca_remote_oauth as _oro  # noqa: E402

def _bootstrap_orca_oauth_reexports() -> None:
    _g = globals()
    for _k in (
        "_REMOTE_ORCA_WORKER_BOUND_STATES",
        "_RemoteOAuthLockTimeout",
        "_check_remote_orca_oauth_pending_before_select",
        "_classify_remote_orca_worker_show",
        "_clear_remote_orca_oauth_pending",
        "_finalize_remote_orca_oauth_codex_launch",
        "_query_remote_orca_worker_show",
        "_read_remote_orca_oauth_pending",
        "_remote_orca_oauth_lock_path",
        "_remote_orca_oauth_pending_path",
        "_remote_orca_oauth_select_lock",
        "_remote_worker_start_is_bound",
        "_resolve_remote_codex_oauth_account",
        "_wait_for_remote_orca_worker_bound",
        "_write_remote_orca_oauth_pending",
    ):
        _obj = getattr(_oro, _k)
        if getattr(_obj, "__module__", None):
            _obj.__module__ = __name__  # type: ignore[attr-defined]
        _g[_k] = _obj

_bootstrap_orca_oauth_reexports()
del _bootstrap_orca_oauth_reexports

_ORIG_SYMS.update(
    {
        name: obj
        for name, obj in list(globals().items())
        if not name.startswith("__") and name not in ("_ORIG_SYMS", "_MISSING", "_rd", "_rd_attr", "_lazy_mod", "_oro")
    }
)
