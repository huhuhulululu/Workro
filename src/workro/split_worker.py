"""Read-only local Orca worker ReplySource for ``workro split``."""
from __future__ import annotations

import fcntl
from functools import partial
import hashlib
import json
import os
import time
from pathlib import Path
import re
import subprocess
from typing import Any, Callable, Dict, Mapping, Optional

from workro import accept_fs, accept_policy, exec_local, host_reservations, orca_probe
from workro.intake_split import ReplySource, SplitRefused, _derive_split_data_level, parse_plan_reply
from workro.policy import resolve_config_dir
from workro.slot_hold import DRIVER_SLOT_ENV

# Seat wait keeps DEFAULT_TIMEOUT_S. The plan worker counts its own limit from when that wait starts.
DEFAULT_TIMEOUT_S, DEFAULT_WORKER_TIMEOUT_S, DEFAULT_POLL_S, MAX_REPLY_BYTES = 1800.0, 900.0, 2.0, 1024 * 1024
_BASE_RE = re.compile(r"^Base commit:\s*([0-9a-f]{40})\s*$", re.MULTILINE)
_REPLY_ERRS = {"symlink": "split_reply_symlink", "too_large": "split_reply_too_large"}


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
    def show(timeout=15.0):
        return exec_local._read_orca_worker_stopped({"sample_ref": did, "placement": "local"},
            resolved_placement="local", runner=runner, config_dir=cfg_dir, timeout_s=timeout)

    def run_ok(cmd, env, step, next_cmd, timeout):
        if cmd[2] == "worker-show":
            stopped, _, result = show(timeout)
            # The collector polls through unknown status and recognizes 'stopped' for all terminal states.
            if not stopped:
                return "{}"
            return json.dumps({"result": {"state": "stopped", "runId": result.get("runId")}})
        return command(cmd, timeout) or ""

    def fail(reason, next_cmd):
        kind = "split_worker_timeout" if "timed out" in reason else "split_worker_failed"
        raise SplitRefused(kind, reason)

    try:
        if not done_file.exists():
            accept_policy.collect_local_review_aware(cfg.orca_cmd, did, done_file, poll_s, timeout_s,
                exec_local._scrubbed_worker_env(), None, run_ok=run_ok, fail=fail,
                review_time_left=lambda: None, clock=clock, sleep=sleep)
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
    ok, reason = host_reservations.release(state["attempt_token"], state["fence"], config_dir=cfg_dir,
                                           launch_id=state["launch_id"], runner=runner)
    if not ok and reason != "not_found":
        raise SplitRefused(reason, f"failed to free local seat for {did}: {reason}")
    try:
        if state["failure"]:
            raise SplitRefused(state["failure"], f"worker {did} did not complete successfully in {work_dir}")
        reply = _read_reply(work_dir, Path(state["reply_path"]))
        parse_plan_reply(reply)
    except (SplitRefused, RecursionError) as exc:
        refusal = exc if isinstance(exc, SplitRefused) else SplitRefused("invalid_plan_reply", "plan JSON is too deeply nested")
        state.update(status="closed", closed_reason=refusal.kind)
        _save_state(work_dir, state)
        raise refusal
    state["status"] = "finished"
    _save_state(work_dir, state)
    if on_stage is not None:
        on_stage("reply", work_dir)
    return reply


def _start(work_dir, attempt, brief, base_sha, node, decision, cfg, cfg_dir, runner, launch_runner, seat_timeout_s, worker_timeout_s, poll_s, clock, sleep, on_stage):
    repo = node["repo"]
    repo_selector = cfg.repo_selectors.get(repo)
    if not orca_probe.is_valid_repo_selector(repo_selector):
        raise SplitRefused("missing_repo_selector", f"missing repo_selector for {repo!r}")
    routed_agent = decision.get("agent")
    orca_agent = cfg.agents.get(routed_agent) if isinstance(routed_agent, str) else None
    if not orca_probe.is_valid_orca_agent(orca_agent):
        raise SplitRefused("agent_unconfigured", f"no valid Orca agent for {routed_agent!r}")
    spec_path = work_dir / f"attempt-{attempt}.spec.md"
    reply_path = work_dir / f"attempt-{attempt}.reply.json"
    try:
        argv = orca_probe.build_worker_start_argv(cfg.orca_cmd, repo_selector=repo_selector, agent=orca_agent,
            model=decision.get("launch_model") or decision.get("model"), effort=decision.get("effort"),
            spec_file=str(spec_path), base_sha=base_sha,
            worktree_mode=cfg.worktree_selectors.get(repo, orca_probe.DEFAULT_WORKTREE_MODE))
    except ValueError as exc:
        raise SplitRefused("invalid_split_config", str(exc)) from exc
    spec = (f"{brief.rstrip()}\n\n# Read-only worker contract\n\nRead only, no commit, no push. Do not edit repository files.\n"
            f"Write the plan JSON reply to: {reply_path}\n")
    exec_local._atomic_write_bytes(str(spec_path), spec.encode("utf-8"))
    token = f"split:{work_dir.name[:16]}:{attempt}"
    env = exec_local._scrubbed_worker_env()
    env.pop(DRIVER_SLOT_ENV, None)
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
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
                    _save_state(work_dir, state)
                    if on_stage is not None:
                        on_stage("intent", work_dir)
                    start = launch_runner or partial(exec_local.default_runner, pass_fds=(launch_fd,))
                    try:
                        level, _ = _derive_split_data_level(repo)
                        if level != node.get("data_level", level):
                            raise SplitRefused("split_policy_changed", "Repository policy changed after routing. Retry split.")
                    except SplitRefused as exc:
                        state.update(status="closed", closed_reason=exc.kind)
                        _save_state(work_dir, state)
                        raise
                    started = True
                    try:
                        output = exec_local._invoke_runner(start, argv, cwd=None, env=env, timeout=worker_timeout_s).stdout
                    except subprocess.TimeoutExpired as exc:
                        output = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else exc.stdout
                    except (OSError, exec_local.ExecLocalError) as exc:
                        raise SplitRefused("split_start_unknown", f"split worker start failed. Inspect {work_dir}") from exc
                    receipt = orca_probe.parse_receipt_line(output)
                    if not receipt:
                        raise SplitRefused("split_start_unknown", f"split start returned no dispatch id. Inspect {work_dir}")
                    did, terminal = receipt["dispatchId"], receipt.get("terminal")
                    if not host_reservations.is_valid_terminal_handle(terminal):
                        _, _, shown = exec_local._read_orca_worker_stopped({"sample_ref": did, "placement": "local"},
                            resolved_placement="local", runner=runner, config_dir=cfg_dir)
                        if shown and shown.get("dispatchId") == did:
                            terminal = shown.get("terminal")
                    state.update(status="running", dispatch_id=did, terminal=terminal)
                    # Keep the launch guard through registry contention until the seat belongs to the worker.
                    if host_reservations.is_valid_terminal_handle(terminal):
                        while True:
                            try:
                                host_reservations.bind_local_worker(token, attempt, launch_id, did, terminal, config_dir=cfg_dir)
                                break
                            except host_reservations.HostReservationError as exc:
                                if exc.code != "reservation_lock_timeout":
                                    _save_state(work_dir, state)
                                    raise
                    _save_state(work_dir, state)
                    break
        finally:
            # A held launch guard makes release treat the reservation as live.
            if reserved and not started:
                host_reservations.release(token, attempt, config_dir=cfg_dir, launch_id=launch_id, runner=runner)
        if reason != "pool_cap_reached":
            raise SplitRefused(reason or "pool_cap_reached", f"local seat refused: {reason}")
        remaining = wait_deadline - clock()
        if remaining <= 0:
            raise SplitRefused("pool_cap_reached", "local seat refused: pool_cap_reached")
        sleep(min(poll_s, remaining) if poll_s > 0 else remaining)
    if on_stage is not None:
        on_stage("dispatched", work_dir)
    return state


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

    def source(brief: str, node: Mapping[str, Any], decision: Mapping[str, Any]) -> str:
        placement = decision.get("placement") if isinstance(decision, Mapping) else None
        if placement != "local":
            raise SplitRefused("split_placement_not_local", f"split worker requires local placement, got {placement!r}")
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
        cfg_dir = resolve_config_dir(config_dir)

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
                    return _read_reply(work_dir, Path(state["reply_path"]))
                if state.get("status") == "starting":
                    raise SplitRefused("split_start_unknown", f"split start intent has no dispatch id. Inspect {work_dir}")
                cfg = exec_local.load_local_exec_config(config_dir=cfg_dir)
                if not state or state["status"] == "closed":
                    state = _start(work_dir, state.get("attempt", 0) + 1, brief, base_sha, node, decision,
                                   cfg, cfg_dir, run, runner, seat_limit, worker_limit, poll_s, clock, sleep, on_stage)
                return _settle(work_dir, state, cfg, cfg_dir, run, timeout_s=worker_limit, poll_s=poll_s,
                               clock=clock, sleep=sleep, on_stage=on_stage)
        except (exec_local.ExecLocalError, host_reservations.HostReservationError) as exc:
            raise SplitRefused(exc.code, str(exc)) from exc
        except OSError as exc:
            raise SplitRefused("split_state_unreadable", f"split state error in {work_dir}: {exc}") from exc
    return source
