"""Read-only local Orca worker ReplySource for ``workro split``."""
from __future__ import annotations

import errno
import fcntl
from functools import partial
import hashlib
import json
import os
import time
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace
from typing import Any, Callable, Dict, Mapping, Optional

from workro import accept_fs, accept_policy, exec_local, exec_local_model, exec_local_support, host_reservations, orca_probe, policy, route
from workro.intake_split import ReplySource, RevisionBrief, SplitRefused, _derive_split_data_level, parse_plan_reply
from workro.policy import resolve_config_dir
from workro.slot_hold import DRIVER_SLOT_ENV

# Seat wait keeps DEFAULT_TIMEOUT_S. The plan worker counts its own limit from when that wait starts.
DEFAULT_TIMEOUT_S, DEFAULT_WORKER_TIMEOUT_S, DEFAULT_POLL_S, MAX_REPLY_BYTES = 1800.0, 900.0, 2.0, 1024 * 1024
_START_TRIES, _RELEASE_REPEATS = 3, 5
_BIND_TIMEOUT_S, _BIND_RETRY_BASE_S, _BIND_RETRY_MAX_S = 30.0, 0.1, 2.0
_LOCK_BUSY = "reservation_lock_timeout"
_RELEASE_RETRY = frozenset({_LOCK_BUSY, "reservation_live"})
_BASE_RE = re.compile(r"^Base commit:\s*([0-9a-f]{40})\s*$", re.MULTILINE)
_DISPATCH_ID_RE = re.compile(r"dispatch_?id\"?\s*[:=](?!\s*(?:null\b|\"\"))", re.IGNORECASE)
_REQUEST_ID_RE = re.compile(r"orchestrationRequestId\"?\s*[:=](?!\s*(?:null\b|\"\"))", re.IGNORECASE)
_EMPTY_LANE = SimpleNamespace(reject_codes=())
_UNREADABLE_META = "Could not read Orca runtime metadata"
_REPLY_ERRS = {"symlink": "split_reply_symlink", "too_large": "split_reply_too_large"}


class _StartNotMade(SplitRefused):
    """The start command never ran, or Orca refused it before a dispatch."""


class _InboxUnread(SplitRefused):
    """The worker stopped, but its done message was not read within the limit."""


def _pause(poll_s: float, remaining: float) -> float:
    return min(poll_s, remaining) if poll_s > 0 else remaining


def _never_ran(exc: Exception, argv) -> bool:
    """Only a failed exec names the command in ``filename``. With blocking pipes, EAGAIN is a failed fork."""
    return isinstance(exc, BlockingIOError) or (
        isinstance(exc, OSError) and (exc.filename == argv[0] or exc.errno in (errno.EMFILE, errno.ENFILE))
    )


def _has_request_id(obj: Any) -> bool:
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, Mapping):
            for key, value in cur.items():
                if key == "orchestrationRequestId" and (
                    bool(value.strip()) if isinstance(value, str) else value not in (None, False)
                ):
                    return True
                if isinstance(value, (Mapping, list)):
                    stack.append(value)
        elif isinstance(cur, list):
            stack.extend(cur)
    return False


def _orca_refused(result) -> bool:
    """A process that ended by itself with positive proof that no dispatch was started."""
    doc = accept_policy.parse_driver_response(result.stdout if result.stdout.strip() else result.stderr)
    if result.returncode < 0 or doc.get("ok") is True or doc.get("result"):
        return False
    if _DISPATCH_ID_RE.search(result.stdout) or _DISPATCH_ID_RE.search(result.stderr):
        return False
    if exec_local_support._is_declared_pre_submit_refusal(
        result, _EMPTY_LANE, has_artifact_or_dispatch=False,
        extra_reject_codes=exec_local_model.ORCA_PRE_SUBMIT_ERROR_CODES,
    ):
        return True
    if doc.get("ok") is not False or exec_local._extract_error_code(result.stdout, result.stderr)[1]:
        return False
    err = doc.get("error") if isinstance(doc.get("error"), Mapping) else {}
    data = err.get("data") if isinstance(err.get("data"), Mapping) else {}
    if data.get("requestSent") is False:
        return True
    if (result.returncode != 0 and err.get("code") == "runtime_unavailable"
            and not (_has_request_id(doc) or _REQUEST_ID_RE.search(result.stdout) or _REQUEST_ID_RE.search(result.stderr))):
        message = err.get("message")
        return isinstance(message, str) and message.startswith(_UNREADABLE_META)
    return False


def _release_seat(token, fence, launch_id, cfg_dir, runner, poll_s, sleep):
    """Free the seat. Repeat while the host lock is busy or the entry is momentarily in use."""
    for repeats_left in reversed(range(_RELEASE_REPEATS + 1)):
        ok, reason = host_reservations.release(token, fence, config_dir=cfg_dir, launch_id=launch_id, runner=runner)
        if ok or reason not in _RELEASE_RETRY or not repeats_left:
            return ok, reason
        sleep(max(poll_s, 0.0))


def _load_state(work_dir: Path) -> Dict[str, Any]:
    path = work_dir / "state.json"
    if not os.path.lexists(path):
        return {}
    raw, err = accept_fs._read_small_regular_text(path, max_bytes=65536, anchor_dir=work_dir)
    doc = accept_policy.parse_driver_response(raw or "")
    if err or doc.get("status") not in ("starting", "running", "settled", "released", "finished", "closed"):
        raise SplitRefused("split_state_unreadable", f"invalid split state in {work_dir}")
    return doc


def _save_state(work_dir: Path, state: Mapping[str, Any]) -> None:
    accept_policy.write_json(work_dir / "state.json", state)


def _read_reply(work_dir: Path, reply_path: Path) -> str:
    if not os.path.lexists(reply_path):
        raise SplitRefused("split_reply_missing", f"split reply missing: {reply_path}")
    text, err = accept_fs._read_small_regular_text(reply_path, max_bytes=MAX_REPLY_BYTES, anchor_dir=work_dir)
    if err:
        raise SplitRefused(_REPLY_ERRS.get(err, "split_reply_unreadable"), f"split reply {err}: {reply_path}")
    return text


def _wait(did, done_file, cfg, cfg_dir, runner, command, timeout_s, poll_s, clock, sleep):
    """Return a failure code only after confirming the dispatch stopped."""
    deadline = clock() + timeout_s
    stopped_seen = False

    def unread():
        return _InboxUnread("split_inbox_unreadable", f"worker {did} stopped, but its done message could not be read")

    def read_inbox(cmd, timeout):
        while True:
            out = command(cmd, timeout) or ""
            doc = accept_policy.parse_driver_response(out)
            result = doc.get("result")
            if doc.get("ok") is not False and isinstance(result, dict) and isinstance(result.get("messages"), list):
                return out
            timeout = deadline - clock()
            if timeout > 0:
                sleep(_pause(poll_s, timeout))
                timeout = deadline - clock()
            if timeout <= 0:
                raise unread()

    def show(timeout=15.0):
        return exec_local._read_orca_worker_stopped({"sample_ref": did, "placement": "local"},
            resolved_placement="local", runner=runner, config_dir=cfg_dir, timeout_s=timeout)

    def run_ok(cmd, env, step, next_cmd, timeout):
        nonlocal stopped_seen
        if cmd[2] == "worker-show":
            stopped, _, result = show(timeout)
            # The collector polls through unknown status and recognizes 'stopped' for all terminal states.
            if not stopped:
                return "{}"
            stopped_seen = True
            return json.dumps({"result": {"state": "stopped", "runId": result.get("runId")}})
        return read_inbox(cmd, timeout)

    def fail(reason, next_cmd):
        if stopped_seen and "timed out" in reason:
            raise unread()
        kind = "split_worker_timeout" if "timed out" in reason else "split_worker_failed"
        raise SplitRefused(kind, reason)

    try:
        if not done_file.exists():
            accept_policy.collect_local_review_aware(cfg.orca_cmd, did, done_file, poll_s, timeout_s,
                exec_local._scrubbed_worker_env(), None, run_ok=run_ok, fail=fail,
                review_time_left=lambda: None, clock=clock, sleep=sleep)
    except _InboxUnread:
        raise
    except SplitRefused as exc:
        if not show()[0]:
            command([cfg.orca_cmd, "orchestration", "worker-stop", "--environment", "local", "--dispatch", did])
            if not show()[0]:
                raise
        return exc.kind
    done = accept_policy.parse_driver_response(done_file.read_text(encoding="utf-8"))
    if done.get("dispatchId") != did or done.get("outcome") != "succeeded":
        return "split_worker_failed"
    return None


def _cleanup_unremoved_worktree_best_effort(
    work_dir: Path,
    state: Dict[str, Any],
    cfg_dir: Path,
    runner: Any,
    *,
    cfg: Optional[exec_local.LocalExecConfig] = None,
) -> None:
    precreated_wt_id = state.get("worktree_id")
    if (
        not isinstance(precreated_wt_id, str)
        or not orca_probe.is_valid_worktree_id(precreated_wt_id)
        or state.get("worktree_removed") is True
    ):
        return
    removed = False
    try:
        eff_cfg = cfg if cfg is not None else exec_local.load_local_exec_config(config_dir=cfg_dir)
        rm_argv = orca_probe.build_worktree_rm_argv(
            eff_cfg.orca_cmd,
            environment=orca_probe.LOCAL_ENVIRONMENT,
            worktree_selector=f"id:{precreated_wt_id}",
        )
        env = exec_local._scrubbed_worker_env()
        if cfg is not None:
            rm_res = runner(rm_argv, cwd=None, env=env, timeout=15.0)
        else:
            rm_res = exec_local._invoke_runner(
                runner or exec_local.default_runner, rm_argv, cwd=None, env=env, timeout=15.0
            )
        removed = orca_probe.is_worktree_rm_confirmed(
            getattr(rm_res, "returncode", None),
            getattr(rm_res, "stdout", "") or "",
            getattr(rm_res, "stderr", "") or "",
        )
    except Exception:
        removed = False
    if removed:
        state["worktree_removed"] = True
        try:
            _save_state(work_dir, state)
        except OSError:
            pass


def _settle(work_dir, state, cfg, cfg_dir, runner, *, timeout_s, poll_s, clock, sleep, on_stage) -> str:
    did = state.get("dispatch_id")
    if not orca_probe.is_valid_dispatch_id(did):
        raise SplitRefused("split_state_unreadable", f"invalid dispatch id in {work_dir}")
    env = exec_local._scrubbed_worker_env()

    def command(argv, timeout=15.0):
        try:
            result = runner(argv, cwd=None, env=env, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired, exec_local.ExecLocalError):
            return None
        return result.stdout if result.returncode == 0 else None

    # Checkpoint both sides of release. A released worker may disappear from worker-show.
    if state["status"] == "running":
        done_file = work_dir / f"attempt-{state['attempt']}.worker-done.json"
        failure = _wait(did, done_file, cfg, cfg_dir, runner, command, timeout_s, poll_s, clock, sleep)
        state.update(status="settled", failure=failure)
        _save_state(work_dir, state)
    if state["status"] == "settled":
        if command(orca_probe.build_worker_release_argv(cfg.orca_cmd, did)) is None:
            raise SplitRefused("split_worker_release_failed", f"failed to release worker {did}")
        state["status"] = "released"
        _save_state(work_dir, state)
    ok, reason = _release_seat(state["attempt_token"], state["fence"], state["launch_id"], cfg_dir, runner, poll_s, sleep)
    if not ok and reason != "not_found":
        raise SplitRefused(reason, f"failed to free local seat for {did}: {reason}")
    _cleanup_unremoved_worktree_best_effort(work_dir, state, cfg_dir, runner, cfg=cfg)
    try:
        if state["failure"]:
            raise SplitRefused(state["failure"], f"worker {did} did not complete successfully in {work_dir}")
        reply = _read_reply(work_dir, Path(state["reply_path"]))
        parse_plan_reply(reply)
    except (SplitRefused, RecursionError) as exc:
        refusal = exc if isinstance(exc, SplitRefused) else SplitRefused("invalid_plan_reply", "plan JSON is too deeply nested")
        state.update(status="closed", closed_reason=refusal.kind)
        if refusal.kind == "invalid_plan_reply":
            state["finding"] = refusal.message
        _save_state(work_dir, state)
        raise refusal
    state["status"] = "finished"
    _save_state(work_dir, state)
    if on_stage is not None:
        on_stage("reply", work_dir)
    return reply


def _load_split_ban_map(cfg_dir: Path):
    try:
        routing_doc = policy.read_config_object(cfg_dir / "routing.json")
    except policy.ConfigFileError as exc:
        if exc.kind == "missing":
            return dict(route.DEFAULT_NATIVE_CLOUD_LOCAL_BAN)
        raise SplitRefused(route.INVALID_NATIVE_CLOUD_LOCAL_BAN_REASON, f"routing.json unreadable: {exc}") from exc
    ban_map, ban_err = route.parse_native_cloud_local_ban(routing_doc, default_when_missing=True)
    if ban_err is not None or ban_map is None:
        raise SplitRefused(route.INVALID_NATIVE_CLOUD_LOCAL_BAN_REASON, "invalid native_cloud_local_ban in routing.json")
    return ban_map


def _resolve_split_launch_identity(decision: Mapping[str, Any], cfg, cfg_dir: Path):
    lanes_map = None
    try:
        lanes_map = exec_local.load_lanes_config(config_dir=cfg_dir)
    except exec_local.ExecLocalError as exc:
        if exc.code != "missing_lanes_config":
            raise SplitRefused(exc.code, str(exc)) from exc
    lane_id = decision.get("lane_id") if isinstance(decision, Mapping) else None
    lane_cfg = lanes_map.get(lane_id) if (isinstance(lanes_map, Mapping) and isinstance(lane_id, str)) else None
    routed_agent = decision.get("agent") if isinstance(decision, Mapping) else None
    lane_agent = lane_cfg.agent if lane_cfg is not None else None
    if lane_cfg is not None and lane_cfg.orca_agent is not None:
        orca_agent = lane_cfg.orca_agent
    else:
        orca_agent = cfg.agents.get(routed_agent) if isinstance(routed_agent, str) else None
    return routed_agent, lane_agent, orca_agent, lane_cfg


def _validate_split_oauth_lane(lane_cfg: Optional[exec_local_model.LaneConfig], orca_agent: Optional[str]) -> None:
    if lane_cfg is not None and lane_cfg.key == "oauth":
        if (
            lane_cfg.placement != "local"
            or lane_cfg.status != "live"
            or lane_cfg.agent != "codex"
            or orca_agent != "codex"
        ):
            raise SplitRefused("invalid_split_config", "invalid_split_config")


def _split_verified_local_only(repo: str, level: str, merged_policy: Mapping[str, Any]) -> bool:
    pdec = policy.classify_repo_policy(repo, merged_policy)
    return bool(
        pdec.ok
        and pdec.provenance in ("trusted_local_only", "trusted_normal")
        and (pdec.trusted_local_only or level == "local_only")
    )


def _split_ban_applies(ban_map, agents, *, verified_local_only: bool) -> bool:
    return any(
        route.native_cloud_local_ban_applies(
            ban_map,
            placement="local",
            node_type="diagnose",
            declared_agent=agent,
            verified_local_only=verified_local_only,
            trusted_host_verify=False,
        )
        for agent in agents
        if agent is not None
    )


def _start(work_dir, attempt, brief, base_sha, node, decision, cfg, cfg_dir, runner, launch_runner, seat_timeout_s, worker_timeout_s, poll_s, clock, sleep, on_stage):
    repo = node["repo"]
    repo_selector = cfg.repo_selectors.get(repo)
    if not orca_probe.is_valid_repo_selector(repo_selector):
        raise SplitRefused("missing_repo_selector", f"missing repo_selector for {repo!r}")
    ban_map = _load_split_ban_map(cfg_dir)
    routed_agent, lane_agent, orca_agent, lane_cfg = _resolve_split_launch_identity(decision, cfg, cfg_dir)
    lane_key = lane_cfg.key if lane_cfg is not None else None
    pre_level, pre_merged_policy = _derive_split_data_level(repo, config_dir=cfg_dir)
    pre_verified_local_only = _split_verified_local_only(repo, pre_level, pre_merged_policy)
    if _split_ban_applies(ban_map, (routed_agent, lane_agent, orca_agent), verified_local_only=pre_verified_local_only):
        raise SplitRefused(route.NATIVE_CLOUD_LOCAL_BAN_REASON, f"native-cloud agent banned on local diagnose for {repo!r}")
    _validate_split_oauth_lane(lane_cfg, orca_agent)
    if not orca_probe.is_valid_orca_agent(orca_agent):
        raise SplitRefused("agent_unconfigured", f"no valid Orca agent for {routed_agent!r}")
    initial_identity = (orca_agent, cfg.orca_cmd, repo_selector, lane_key)
    spec_path = work_dir / f"attempt-{attempt}.spec.md"
    reply_path = work_dir / f"attempt-{attempt}.reply.json"
    split_model = decision.get("launch_model") or decision.get("model")
    split_effort = decision.get("effort")
    argv: Optional[list] = None
    wt_create_argv: Optional[list] = None
    try:
        if orca_agent == "opencode":
            orca_probe.worker_start_effort_args(split_model, split_effort)
            if not isinstance(split_model, str) or not split_model or split_model != split_model.strip() or any(ch.isspace() for ch in split_model):
                raise ValueError(f"invalid model: {split_model!r}")
            wt_name = orca_probe.build_opencode_worktree_name(
                repo, work_dir.name[:16], attempt, prefix="workro-oc-s",
            )
            wt_create_argv = orca_probe.build_worktree_create_argv(
                cfg.orca_cmd,
                environment=orca_probe.LOCAL_ENVIRONMENT,
                name=wt_name,
                repo_selector=repo_selector,
                base_sha=base_sha,
            )
        else:
            argv = orca_probe.build_worker_start_argv(cfg.orca_cmd, repo_selector=repo_selector, agent=orca_agent,
                model=split_model, effort=split_effort,
                spec_file=str(spec_path), base_sha=base_sha,
                worktree_mode=cfg.worktree_selectors.get(repo, orca_probe.DEFAULT_WORKTREE_MODE))
            argv.extend(["--setup", "skip"])
    except ValueError as exc:
        raise SplitRefused("invalid_split_config", str(exc)) from exc
    spec = (f"{brief.rstrip()}\n\n# Read-only worker contract\n\nRead only, no commit, no push. Do not edit repository files.\n"
            f"Write the plan JSON reply to: {reply_path}\n")
    exec_local._atomic_write_bytes(str(spec_path), spec.encode("utf-8"))
    token = f"split:{work_dir.name[:16]}:{attempt}"
    env = exec_local._scrubbed_worker_env()
    env.pop(DRIVER_SLOT_ENV, None)
    wait_deadline = clock() + seat_timeout_s
    while True:
        reserved = started = False
        try:
            with host_reservations.launch_guard(cfg_dir) as (launch_id, launch_fd):
                reserved, reason = host_reservations.reserve("local", "local", token, attempt, work_dir.parent.parent,
                    config_dir=cfg_dir, launch_id=launch_id, runner=runner)
                if reserved:
                    state = {"attempt": attempt, "status": "starting", "attempt_token": token, "fence": attempt,
                             "launch_id": launch_id, "reply_path": str(reply_path), "spec_path": str(spec_path)}
                    if on_stage is not None:
                        on_stage("intent", work_dir)
                    start = launch_runner or partial(exec_local.default_runner, pass_fds=(launch_fd,))
                    lock_cm = None
                    use_codex_lock = False
                    guard_account_handle = "split-worker"
                    guard_recorded_at = 0.0
                    try:
                        level, merged_policy = _derive_split_data_level(repo, config_dir=cfg_dir)
                        if level != node.get("data_level", level):
                            raise SplitRefused("split_policy_changed", "Repository policy changed after routing. Retry split.")
                        fresh_ban_map = _load_split_ban_map(cfg_dir)
                        fresh_cfg = exec_local.load_local_exec_config(config_dir=cfg_dir)
                        fresh_repo_selector = fresh_cfg.repo_selectors.get(repo)
                        if not orca_probe.is_valid_repo_selector(fresh_repo_selector):
                            raise SplitRefused("missing_repo_selector", f"missing repo_selector for {repo!r}")
                        fresh_routed_agent, fresh_lane_agent, fresh_orca_agent, fresh_lane_cfg = _resolve_split_launch_identity(
                            decision, fresh_cfg, cfg_dir,
                        )
                        fresh_lane_key = fresh_lane_cfg.key if fresh_lane_cfg is not None else None
                        fresh_verified_local_only = _split_verified_local_only(repo, level, merged_policy)
                        if _split_ban_applies(
                            fresh_ban_map,
                            (routed_agent, fresh_routed_agent, fresh_lane_agent, fresh_orca_agent, orca_agent),
                            verified_local_only=fresh_verified_local_only,
                        ):
                            raise SplitRefused(
                                route.NATIVE_CLOUD_LOCAL_BAN_REASON,
                                f"native-cloud agent banned on local diagnose for {repo!r}",
                            )
                        if not orca_probe.is_valid_orca_agent(fresh_orca_agent):
                            raise SplitRefused("agent_unconfigured", f"no valid Orca agent for {routed_agent!r}")
                        if (fresh_orca_agent, fresh_cfg.orca_cmd, fresh_repo_selector, fresh_lane_key) != initial_identity:
                            raise SplitRefused("split_policy_changed", "Split launch identity changed after routing. Retry split.")
                        _validate_split_oauth_lane(fresh_lane_cfg, fresh_orca_agent)
                        if fresh_orca_agent == "codex":
                            use_codex_lock = True
                            raw_account = decision.get("account") if isinstance(decision, Mapping) else None
                            if exec_local._is_valid_orca_oauth_account_handle(raw_account):
                                guard_account_handle = raw_account
                            elif fresh_lane_key == "oauth":
                                guard_account_handle = ""
                            else:
                                guard_account_handle = "split-worker"
                            guard_recorded_at = time.time()
                            try:
                                lock_cm = exec_local._orca_oauth_select_lock(cfg_dir)
                                lock_cm.__enter__()
                            except exec_local.ExecLocalError:
                                lock_cm = None
                                raise SplitRefused("orca_oauth_select_lock_failed", "orca_oauth_select_lock_failed") from None
                            try:
                                prep_err, _ = exec_local._prepare_orca_oauth_codex_launch(
                                    cfg_dir,
                                    runner=runner,
                                    orca_cmd=cfg.orca_cmd,
                                    lane_key=fresh_lane_key,
                                    account_handle=guard_account_handle,
                                    recorded_at=guard_recorded_at,
                                    timeout_s=worker_timeout_s,
                                )
                                if prep_err is not None:
                                    raise SplitRefused(prep_err, prep_err)
                            except BaseException:
                                lock_cm.__exit__(None, None, None)
                                lock_cm = None
                                raise
                    except (exec_local.ExecLocalError, SplitRefused) as exc:
                        refusal = exc if isinstance(exc, SplitRefused) else SplitRefused(exc.code, str(exc))
                        state.update(status="closed", closed_reason=refusal.kind)
                        _save_state(work_dir, state)
                        raise refusal from exc
                    created_wt_id: Optional[str] = None

                    def _cleanup_split_worktree(wt_id: Optional[str] = None) -> None:
                        target_wt_id = created_wt_id if wt_id is None else wt_id
                        if target_wt_id is None:
                            return
                        try:
                            rm_cmd = orca_probe.build_worktree_rm_argv(
                                cfg.orca_cmd,
                                environment=orca_probe.LOCAL_ENVIRONMENT,
                                worktree_selector=f"id:{target_wt_id}",
                            )
                            runner(rm_cmd, cwd=None, env=env, timeout=15.0)
                        except Exception:
                            pass

                    if wt_create_argv is not None:
                        try:
                            wt_res = runner(wt_create_argv, cwd=None, env=env, timeout=worker_timeout_s)
                        except (OSError, subprocess.TimeoutExpired, exec_local.ExecLocalError) as exc:
                            state.update(status="closed", closed_reason="split_worktree_create_failed")
                            _save_state(work_dir, state)
                            raise SplitRefused("split_worktree_create_failed", f"worktree create failed: {exc}") from exc
                        if wt_res.returncode != 0:
                            leaked_wt_id = orca_probe.extract_worktree_id_best_effort(wt_res.stdout)
                            if leaked_wt_id is not None:
                                _cleanup_split_worktree(leaked_wt_id)
                            state.update(status="closed", closed_reason="split_worktree_create_failed")
                            _save_state(work_dir, state)
                            raise SplitRefused("split_worktree_create_failed", "worktree create failed")
                        wt_parsed = orca_probe.parse_worktree_create_result(wt_res.stdout)
                        if wt_parsed is None:
                            leaked_wt_id = orca_probe.extract_worktree_id_best_effort(wt_res.stdout)
                            if leaked_wt_id is not None:
                                _cleanup_split_worktree(leaked_wt_id)
                            state.update(status="closed", closed_reason="worktree_create_invalid_output")
                            _save_state(work_dir, state)
                            raise SplitRefused("worktree_create_invalid_output", "worktree create returned invalid output")
                        created_wt_id = wt_parsed["id"]
                        state["worktree_id"] = created_wt_id
                        try:
                            argv = orca_probe.build_worker_start_argv(
                                cfg.orca_cmd,
                                agent=orca_agent,
                                model=split_model,
                                effort=split_effort,
                                spec_file=str(spec_path),
                                existing_worktree=f"id:{created_wt_id}",
                            )
                        except ValueError as exc:
                            _cleanup_split_worktree()
                            state.pop("worktree_id", None)
                            state.update(status="closed", closed_reason="invalid_split_config")
                            _save_state(work_dir, state)
                            raise SplitRefused("invalid_split_config", str(exc)) from exc
                    assert argv is not None
                    start_unknown_exc = None
                    runner_invoked = False
                    guard_finalized = False

                    def _finalize(
                        status: str,
                        submitted: Optional[bool],
                        dispatch_id: Optional[str] = None,
                        receipt_fields: Optional[Mapping[str, Any]] = None,
                    ) -> None:
                        exec_local._finalize_orca_oauth_codex_launch(
                            cfg_dir,
                            runner=runner,
                            orca_cmd=cfg.orca_cmd,
                            status=status,
                            submitted=submitted,
                            dispatch_id=dispatch_id,
                            receipt_fields=receipt_fields,
                            account_handle=guard_account_handle,
                            recorded_at=guard_recorded_at,
                            timeout_s=worker_timeout_s,
                        )

                    try:
                        _save_state(work_dir, state)
                        started = True
                        result = refused = None
                        try:
                            runner_invoked = True
                            result = exec_local._invoke_runner(start, argv, cwd=None, env=env, timeout=worker_timeout_s)
                            output = result.stdout
                        except subprocess.TimeoutExpired as exc:
                            output = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else exc.stdout
                        except (OSError, exec_local.ExecLocalError) as exc:
                            if not _never_ran(exc, argv):
                                start_unknown_exc = exc
                                output = ""
                            else:
                                output, refused = "", f"the start command could not be executed: {exc}"
                        receipt = None if start_unknown_exc is not None else orca_probe.parse_receipt_line(output)
                        if start_unknown_exc is None and not receipt and result is not None and _orca_refused(result):
                            refused = "Orca refused the start"
                        if use_codex_lock:
                            if refused:
                                _finalize("rejected", False)
                            elif start_unknown_exc is not None or not receipt:
                                _finalize("unknown_submitted", None)
                            else:
                                _finalize("submitted", True, dispatch_id=receipt["dispatchId"], receipt_fields=receipt)
                            guard_finalized = True
                    finally:
                        try:
                            if not runner_invoked:
                                _cleanup_split_worktree()
                            if use_codex_lock and not guard_finalized and not runner_invoked:
                                _finalize("rejected", False)
                        finally:
                            if lock_cm is not None:
                                lock_cm.__exit__(None, None, None)
                                lock_cm = None
                    if start_unknown_exc is not None:
                        raise SplitRefused("split_start_unknown", f"split worker start failed. Inspect {work_dir}") from start_unknown_exc
                    if refused:
                        # Nothing runs, so the seat goes back like after a policy change.
                        _cleanup_split_worktree()
                        started = False
                        state.pop("worktree_id", None)
                        state.update(status="closed", closed_reason="split_start_failed")
                        _save_state(work_dir, state)
                        raise _StartNotMade("split_start_failed", f"no split worker was started in {work_dir}: {refused}")
                    if not receipt:
                        raise SplitRefused("split_start_unknown", f"split start returned no dispatch id. Inspect {work_dir}")
                    did, terminal = receipt["dispatchId"], receipt.get("terminal")
                    if not host_reservations.is_valid_terminal_handle(terminal):
                        _, _, shown = exec_local._read_orca_worker_stopped({"sample_ref": did, "placement": "local"},
                            resolved_placement="local", runner=runner, config_dir=cfg_dir)
                        if shown and shown.get("dispatchId") == did:
                            terminal = shown.get("terminal")
                    state.update(status="running", dispatch_id=did, terminal=terminal)
                    state_saved = False

                    def _abort_bind_timeout(exc: host_reservations.HostReservationError) -> None:
                        nonlocal started
                        stop_argv = [
                            cfg.orca_cmd, "orchestration", "worker-stop",
                            "--environment", orca_probe.LOCAL_ENVIRONMENT,
                            "--dispatch", did,
                        ]
                        try:
                            runner(stop_argv, cwd=None, env=env, timeout=15.0)
                        except (OSError, subprocess.TimeoutExpired, exec_local.ExecLocalError):
                            pass
                        try:
                            stopped, stop_detail, _ = exec_local._read_orca_worker_stopped(
                                {"sample_ref": did, "placement": "local"},
                                resolved_placement="local",
                                runner=runner,
                                config_dir=cfg_dir,
                                timeout_s=15.0,
                            )
                        except (OSError, subprocess.TimeoutExpired, exec_local.ExecLocalError) as stop_exc:
                            stopped, stop_detail = False, f"worker_status_unreadable:{stop_exc.__class__.__name__}"
                        if stopped:
                            _cleanup_split_worktree()
                            started = False
                            state.pop("worktree_id", None)
                            state.update(status="closed", closed_reason="split_bind_timeout_stopped")
                            _save_state(work_dir, state)
                            raise SplitRefused(
                                exc.code,
                                f"timed out binding split worker {did} to host reservation; worker stopped ({stop_detail})",
                            ) from exc
                        final_bound = False
                        try:
                            host_reservations.bind_local_worker(
                                token, attempt, launch_id, did, terminal, config_dir=cfg_dir,
                            )
                            final_bound = True
                        except host_reservations.HostReservationError:
                            pass
                        bind_note = "final_bind=bound" if final_bound else "final_bind=unbound"
                        raise SplitRefused(
                            exc.code,
                            f"timed out binding split worker {did} to host reservation; "
                            f"stop_unconfirmed ({stop_detail}, {bind_note})",
                        ) from exc

                    # Keep the launch guard through bounded registry contention until the seat belongs to the worker.
                    if host_reservations.is_valid_terminal_handle(terminal):
                        bind_deadline = clock() + _BIND_TIMEOUT_S
                        backoff_s = _BIND_RETRY_BASE_S
                        while True:
                            try:
                                host_reservations.bind_local_worker(token, attempt, launch_id, did, terminal, config_dir=cfg_dir)
                                break
                            except host_reservations.HostReservationError as exc:
                                if not state_saved:
                                    _save_state(work_dir, state)
                                    state_saved = True
                                if exc.code != _LOCK_BUSY:
                                    raise
                                remaining = bind_deadline - clock()
                                if remaining <= 0:
                                    _abort_bind_timeout(exc)
                                sleep(min(backoff_s, remaining))
                                if clock() >= bind_deadline:
                                    _abort_bind_timeout(exc)
                                backoff_s = min(backoff_s * 2.0, _BIND_RETRY_MAX_S)
                    if not state_saved:
                        _save_state(work_dir, state)
                    break
        finally:
            # A held launch guard makes release treat the reservation as live.
            if reserved and not started:
                _release_seat(token, attempt, launch_id, cfg_dir, runner, poll_s, sleep)
        if reason not in ("pool_cap_reached", _LOCK_BUSY):
            raise SplitRefused(reason or "pool_cap_reached", f"local seat refused: {reason}")
        remaining = wait_deadline - clock()
        if remaining <= 0:
            raise SplitRefused(reason, f"local seat refused: {reason}")
        sleep(_pause(poll_s, remaining))
    if on_stage is not None:
        on_stage("dispatched", work_dir)
    return state


def _start_bounded(work_dir, attempt, *args, seat_timeout_s, poll_s, clock, sleep, **kwargs):
    """Try again, as a new attempt inside the same seat limit, only when nothing was started."""
    deadline, remaining = clock() + seat_timeout_s, seat_timeout_s
    for tries_left in reversed(range(_START_TRIES)):
        try:
            return _start(work_dir, attempt, *args, seat_timeout_s=remaining, poll_s=poll_s, clock=clock, sleep=sleep, **kwargs)
        except _StartNotMade:
            remaining = deadline - clock()
            if not tries_left or remaining <= 0:
                raise
            sleep(_pause(poll_s, remaining))
            remaining = deadline - clock()
            if remaining <= 0:
                raise
        attempt += 1


def worker_reply_source(root_dir: os.PathLike[str] | str, *, config_dir: Optional[os.PathLike[str] | str] = None,
                        runner: Optional[Callable[..., Any]] = None, timeout_s: Optional[float] = None,
                        seat_timeout_s: Optional[float] = None, worker_timeout_s: Optional[float] = None,
                        poll_s: float = DEFAULT_POLL_S, clock=None, sleep=None, on_stage=None) -> ReplySource:
    """Return an ``intake_split.ReplySource`` backed by one read-only local Orca worker.

    An omitted ``timeout_s`` leaves the seat default and the worker default. An explicit
    ``timeout_s`` sets both limits; ``seat_timeout_s`` or ``worker_timeout_s`` then replaces only its side.
    """
    # Resolve once per source. Each call below starts its own wait from this full limit.
    seat_limit = DEFAULT_TIMEOUT_S if timeout_s is None else timeout_s
    worker_limit = DEFAULT_WORKER_TIMEOUT_S if timeout_s is None else timeout_s
    if seat_timeout_s is not None:
        seat_limit = seat_timeout_s
    if worker_timeout_s is not None:
        worker_limit = worker_timeout_s

    def _resolve_work_dir(brief: str, node: Mapping[str, Any]):
        repo = node.get("repo") if isinstance(node, Mapping) else None
        if not isinstance(repo, str) or not repo.strip():
            raise SplitRefused("invalid_arguments", "decompose node missing repo")
        match = _BASE_RE.search(brief.split("\n# Goal\n", 1)[0])
        if not match:
            raise SplitRefused("invalid_base_sha", "brief missing 40-hex Base commit")
        base_sha = match.group(1)
        digest = hashlib.sha256(json.dumps([repo, base_sha, brief], ensure_ascii=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        work_dir = Path(os.path.realpath(root_dir)) / "split-workers" / digest
        if os.path.lexists(work_dir) and (work_dir.is_symlink() or not work_dir.is_dir()):
            raise SplitRefused("split_workdir_invalid", f"invalid work_dir: {work_dir}")
        return repo, base_sha, work_dir

    def _replay_invalid_reply(work_dir: Path, state: Mapping[str, Any]) -> None:
        finding = state.get("finding")
        if isinstance(finding, str) and finding.strip():
            raise SplitRefused("invalid_plan_reply", finding)
        # Older runs saved only the kind and the reply file.
        if isinstance(state.get("reply_path"), str):
            parse_plan_reply(_read_reply(work_dir, Path(state["reply_path"])))
        raise SplitRefused("split_state_unreadable", f"expected an invalid plan reply in {work_dir}")

    def recover_existing(brief: str, node: Mapping[str, Any]):
        _, _, work_dir = _resolve_work_dir(brief, node)
        if not os.path.lexists(work_dir):
            return False, None
        cfg_dir = resolve_config_dir(config_dir)
        now, pause = clock or time.monotonic, sleep or time.sleep
        try:
            with (work_dir / "split.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                state = _load_state(work_dir)
                status = state.get("status")
                if status == "finished":
                    _cleanup_unremoved_worktree_best_effort(work_dir, state, cfg_dir, runner)
                    return True, _read_reply(work_dir, Path(state["reply_path"]))
                if (status == "closed" and state.get("closed_reason") == "invalid_plan_reply"
                        and not isinstance(brief, RevisionBrief)):
                    _replay_invalid_reply(work_dir, state)
                if status == "starting":
                    raise SplitRefused("split_start_unknown", f"split start intent has no dispatch id. Inspect {work_dir}")
                if status in ("running", "settled", "released"):
                    cfg = exec_local.load_local_exec_config(config_dir=cfg_dir)

                    def run(argv, **kwargs):
                        if argv[0] == "orca":
                            argv = [cfg.orca_cmd, *argv[1:]]
                        return exec_local._invoke_runner(runner or exec_local.default_runner, argv, **kwargs)

                    reply = _settle(work_dir, state, cfg, cfg_dir, run, timeout_s=worker_limit, poll_s=poll_s,
                                    clock=now, sleep=pause, on_stage=on_stage)
                    return True, reply
                return False, None
        except (exec_local.ExecLocalError, host_reservations.HostReservationError) as exc:
            raise SplitRefused(exc.code, str(exc)) from exc
        except OSError as exc:
            raise SplitRefused("split_state_unreadable", f"split state error in {work_dir}: {exc}") from exc

    def source(brief: str, node: Mapping[str, Any], decision: Mapping[str, Any]) -> str:
        placement = decision.get("placement") if isinstance(decision, Mapping) else None
        if placement != "local":
            raise SplitRefused("split_placement_not_local", f"split worker requires local placement, got {placement!r}")
        _, base_sha, work_dir = _resolve_work_dir(brief, node)
        cfg_dir = resolve_config_dir(config_dir)
        now, pause = clock or time.monotonic, sleep or time.sleep

        def run(argv, **kwargs):
            if argv[0] == "orca":
                argv = [cfg.orca_cmd, *argv[1:]]
            return exec_local._invoke_runner(runner or exec_local.default_runner, argv, **kwargs)

        try:
            work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            with (work_dir / "split.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                state = _load_state(work_dir)
                if state.get("status") == "finished":
                    _cleanup_unremoved_worktree_best_effort(work_dir, state, cfg_dir, runner)
                    return _read_reply(work_dir, Path(state["reply_path"]))
                if (state.get("status") == "closed" and state.get("closed_reason") == "invalid_plan_reply"
                        and not isinstance(brief, RevisionBrief)):
                    # Replay the first finding to recover the exact revision key. Only the revision can retry.
                    _replay_invalid_reply(work_dir, state)
                if state.get("status") == "starting":
                    raise SplitRefused("split_start_unknown", f"split start intent has no dispatch id. Inspect {work_dir}")
                cfg = exec_local.load_local_exec_config(config_dir=cfg_dir)
                if not state or state["status"] == "closed":
                    state = _start_bounded(work_dir, state.get("attempt", 0) + 1, brief, base_sha, node, decision,
                                           cfg, cfg_dir, run, runner, seat_timeout_s=seat_limit, worker_timeout_s=worker_limit,
                                           poll_s=poll_s, clock=now, sleep=pause, on_stage=on_stage)
                return _settle(work_dir, state, cfg, cfg_dir, run, timeout_s=worker_limit, poll_s=poll_s,
                               clock=now, sleep=pause, on_stage=on_stage)
        except (exec_local.ExecLocalError, host_reservations.HostReservationError) as exc:
            raise SplitRefused(exc.code, str(exc)) from exc
        except OSError as exc:
            raise SplitRefused("split_state_unreadable", f"split state error in {work_dir}: {exc}") from exc
    source.recover_existing = recover_existing
    return source
