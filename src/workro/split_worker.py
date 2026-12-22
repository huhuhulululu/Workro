"""Read-only local Orca worker ReplySource for ``workro split``."""
from __future__ import annotations

from datetime import datetime, timezone
from functools import partial
import hashlib, json, os, re, time
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional

from workro import accept_fs, accept_policy, exec_local, host_reservations, orca_probe
from workro.intake_split import ReplySource, SplitRefused, _derive_split_data_level, parse_plan_reply
from workro.policy import resolve_config_dir
from workro.slot_hold import DRIVER_SLOT_ENV

DEFAULT_TIMEOUT_S, DEFAULT_POLL_S, MAX_REPLY_BYTES = 1800.0, 2.0, 1024 * 1024
_BASE_RE = re.compile(r"^Base commit:\s*([0-9a-f]{40})\s*$", re.MULTILINE)
_REPLY_ERRS = {"symlink": ("split_reply_symlink", "must not be a symlink"), "too_large": ("split_reply_too_large", "exceeds 1 MiB")}

class _CollectFailed(Exception): pass

def _load_state(work_dir: Path) -> Optional[Dict[str, Any]]:
    path = work_dir / "state.json"
    if not os.path.lexists(path): return None
    raw, err = accept_fs._read_regular_bytes_nofollow(path, max_bytes=65536, anchor_dir=work_dir, reject_dir_symlinks=True)
    if err or raw is None: raise SplitRefused("split_state_unreadable", f"split state unreadable ({err}) in {work_dir}")
    try: doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc: raise SplitRefused("split_state_unreadable", f"corrupt split state in {work_dir}: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("status") not in ("starting", "running", "finished", "closed"): raise SplitRefused("split_state_unreadable", f"invalid split state in {work_dir}")
    return doc

def _save_state(work_dir: Path, state: Mapping[str, Any]) -> None:
    exec_local._atomic_write_bytes(str(work_dir / "state.json"), (json.dumps(state, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"))

def _read_reply(work_dir: Path, reply_path: Path) -> str:
    if not os.path.lexists(reply_path): raise SplitRefused("split_reply_missing", f"split reply missing: {reply_path}")
    raw, err = accept_fs._read_regular_bytes_nofollow(reply_path, max_bytes=MAX_REPLY_BYTES, anchor_dir=work_dir, reject_dir_symlinks=True)
    if err or raw is None: kind, msg = _REPLY_ERRS.get(err or "", ("split_reply_unreadable", f"unreadable ({err})")); raise SplitRefused(kind, f"split reply {msg}: {reply_path}")
    try: return raw.decode("utf-8")
    except UnicodeDecodeError as exc: raise SplitRefused("split_reply_unreadable", f"split reply is not UTF-8: {reply_path}") from exc

def _settle(work_dir: Path, state: Dict[str, Any], cfg: exec_local.LocalExecConfig, cfg_dir: Path, runner, hr_run, *,
            timeout_s: float, poll_s: float, clock, sleep, on_stage) -> str:
    did = state.get("dispatch_id")
    if not orca_probe.is_valid_dispatch_id(did): raise SplitRefused("split_state_unreadable", f"invalid dispatch id in {work_dir}")
    reply_path, done_file, env = Path(state["reply_path"]), work_dir / f"attempt-{state['attempt']}.worker-done.json", exec_local._scrubbed_worker_env()
    def run_cmd(argv: list[str], timeout: float = 15.0):
        try: return exec_local._invoke_runner(runner, argv, cwd=None, env=env, timeout=timeout)
        except Exception: return None
    free_seat = lambda: host_reservations.release(state["attempt_token"], state["fence"], config_dir=cfg_dir, launch_id=state.get("launch_id"), runner=hr_run)
    def stop_and_release() -> tuple[bool, bool]:
        sub = {"sample_ref": did, "placement": "local"}
        stopped, _ = exec_local.verify_orca_worker_stopped(sub, resolved_placement="local", runner=runner, config_dir=cfg_dir)
        if not stopped:
            run_cmd([cfg.orca_cmd, "orchestration", "worker-stop", "--environment", "local", "--dispatch", did])
            stopped, _ = exec_local.verify_orca_worker_stopped(sub, resolved_placement="local", runner=runner, config_dir=cfg_dir)
        if not stopped: return False, False
        rel = run_cmd(orca_probe.build_worker_release_argv(cfg.orca_cmd, did))
        return True, bool(rel is not None and rel.returncode == 0)
    def run_ok(cmd, call_env, step, _next_cmd, timeout=None):
        try: res = exec_local._invoke_runner(runner, cmd, cwd=None, env=call_env, timeout=timeout)
        except (OSError, exec_local.ExecLocalError) as exc: raise _CollectFailed(f"{step}: {exc}") from exc
        if res.returncode != 0: raise _CollectFailed(f"{step} exited {res.returncode}")
        return res.stdout
    collect_err, done_doc = None, None
    try: accept_policy.collect_local_review_aware(cfg.orca_cmd, did, done_file, poll_s, timeout_s, env, None, run_ok=run_ok,
            fail=lambda reason, _c=None: (_ for _ in ()).throw(_CollectFailed(reason)), review_time_left=lambda: None, clock=clock, sleep=sleep)
    except _CollectFailed as exc: collect_err = str(exc)
    if collect_err is None:
        try: done_doc = json.loads(done_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc: collect_err = f"worker_done unreadable: {exc}"
    if collect_err is None and isinstance(done_doc, dict) and done_doc.get("outcome") == "succeeded":
        rel = run_cmd(orca_probe.build_worker_release_argv(cfg.orca_cmd, did))
        if rel is not None and rel.returncode == 0: free_seat()
        else:
            stopped, released = stop_and_release()
            if stopped: free_seat()
            if not released: raise SplitRefused("split_worker_release_failed", f"failed to release worker {did}")
        try: reply_text = _read_reply(work_dir, reply_path); parse_plan_reply(reply_text)
        except SplitRefused as exc: state.update(status="closed", closed_reason=exc.kind); _save_state(work_dir, state); raise
        state["status"] = "finished"; _save_state(work_dir, state)
        if on_stage is not None: on_stage("reply", work_dir)
        return reply_text
    kind = "split_worker_timeout" if (collect_err and "timed out" in collect_err.lower()) else "split_worker_failed"
    stopped, released = stop_and_release()
    if stopped:
        free_seat()
        if released: state.update(status="closed", closed_reason=kind); _save_state(work_dir, state)
    raise SplitRefused(kind, f"{collect_err or f'worker {did} failed'} (work_dir={work_dir})")

def worker_reply_source(root_dir: os.PathLike[str] | str, *, config_dir: Optional[os.PathLike[str] | str] = None,
                        runner: Optional[Callable[..., Any]] = None, timeout_s: float = DEFAULT_TIMEOUT_S, poll_s: float = DEFAULT_POLL_S,
                        clock=None, sleep=None, on_stage=None) -> ReplySource:
    """Return an ``intake_split.ReplySource`` backed by one read-only local Orca worker."""
    def source(brief: str, node: Mapping[str, Any], decision: Mapping[str, Any]) -> str:
        repo = node.get("repo") if isinstance(node, Mapping) else None
        if not isinstance(repo, str) or not repo.strip(): raise SplitRefused("invalid_arguments", "decompose node missing repo")
        m = _BASE_RE.search(brief.split("\n# Goal\n", 1)[0]); base_sha = m.group(1) if m else ""
        if not orca_probe.is_valid_base_sha(base_sha): raise SplitRefused("invalid_base_sha", "brief missing 40-hex Base commit")
        root = Path(os.path.realpath(os.path.abspath(os.fspath(root_dir))))
        digest = hashlib.sha256(json.dumps([repo, base_sha, brief], ensure_ascii=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        work_dir = root / "split-workers" / digest
        if os.path.lexists(work_dir) and (work_dir.is_symlink() or not work_dir.is_dir()): raise SplitRefused("split_workdir_invalid", f"invalid work_dir: {work_dir}")
        cfg_dir, active_runner, state = resolve_config_dir(config_dir), runner or exec_local.default_runner, _load_state(work_dir)
        def load_cfg() -> exec_local.LocalExecConfig:
            try: return exec_local.load_local_exec_config(config_dir=cfg_dir)
            except exec_local.ExecLocalError as exc: raise SplitRefused(exc.code, str(exc)) from exc
        mk_hr = lambda cmd: (lambda argv, *, cwd=None, env=None, timeout=None: exec_local._invoke_runner(
            active_runner, [cmd, *argv[1:]] if argv and argv[0] == "orca" else list(argv), cwd=cwd, env=env, timeout=timeout))
        if state is not None:
            if state["status"] == "finished": return _read_reply(work_dir, Path(state["reply_path"]))
            if state["status"] == "starting": raise SplitRefused("split_start_unknown", f"split start intent has no dispatch id; inspect {work_dir}")
            if state["status"] == "running":
                cfg = load_cfg(); return _settle(work_dir, state, cfg, cfg_dir, active_runner, mk_hr(cfg.orca_cmd), timeout_s=timeout_s, poll_s=poll_s, clock=clock, sleep=sleep, on_stage=on_stage)
        placement = decision.get("placement") if isinstance(decision, Mapping) else None
        if placement != "local": raise SplitRefused("split_placement_not_local", f"split worker requires local placement, got {placement!r}")
        cfg = load_cfg(); repo_selector = cfg.repo_selectors.get(repo)
        if not orca_probe.is_valid_repo_selector(repo_selector): raise SplitRefused("missing_repo_selector", f"missing repo_selector for {repo!r}")
        routed_agent = decision.get("agent"); orca_agent = cfg.agents.get(routed_agent) if isinstance(routed_agent, str) else None
        if orca_agent is None and orca_probe.is_valid_orca_agent(routed_agent): orca_agent = routed_agent
        if not orca_probe.is_valid_orca_agent(orca_agent): raise SplitRefused("agent_unconfigured", f"no valid Orca agent for {routed_agent!r}")
        _derive_split_data_level(repo)
        attempt = int(state["attempt"]) + 1 if state is not None else 1
        spec_path, reply_path = work_dir / f"attempt-{attempt}.spec.md", work_dir / f"attempt-{attempt}.reply.json"
        try: start_argv = orca_probe.build_worker_start_argv(cfg.orca_cmd, repo_selector=repo_selector, agent=orca_agent, model=decision.get("launch_model") or decision.get("model"),
                spec_file=str(spec_path), base_sha=base_sha, worktree_mode=cfg.worktree_selectors.get(repo, orca_probe.DEFAULT_WORKTREE_MODE), effort=decision.get("effort"))
        except ValueError as exc: raise SplitRefused("invalid_split_config", str(exc)) from exc
        exec_local._atomic_write_bytes(str(spec_path), f"{brief.rstrip()}\n\n# Read-only worker contract\n\nRead only, no commit, no push. Do not edit repository files.\nWrite the plan JSON reply to: {reply_path}\n".encode("utf-8"))
        hr_run, token, now_ts = mk_hr(cfg.orca_cmd), f"split:{digest[:16]}:{attempt}", time.time()
        deadline_utc, reserved, intent_written, launch_id, new_state = datetime.fromtimestamp(now_ts + timeout_s, tz=timezone.utc).isoformat().replace("+00:00", "Z"), False, False, None, {}
        try:
            with host_reservations.launch_guard(cfg_dir) as (launch_id, launch_fd):
                ok, reason = host_reservations.reserve("local", "local", token, attempt, root, config_dir=cfg_dir, now=now_ts, launch_id=launch_id, deadline_utc=deadline_utc, runner=hr_run)
                if not ok: raise SplitRefused(reason or "pool_cap_reached", f"local seat refused: {reason or 'pool_cap_reached'}")
                reserved, new_state = True, {"attempt": attempt, "status": "starting", "attempt_token": token, "fence": attempt, "launch_id": launch_id, "reply_path": str(reply_path), "spec_path": str(spec_path)}
                _save_state(work_dir, new_state); intent_written = True
                if on_stage is not None: on_stage("intent", work_dir)
                start_env = {k: v for k, v in exec_local._scrubbed_worker_env().items() if k != DRIVER_SLOT_ENV}
                try: res = exec_local._invoke_runner(runner or partial(exec_local.default_runner, pass_fds=(launch_fd,)), start_argv, cwd=None, env=start_env, timeout=timeout_s)
                except Exception as exc: raise SplitRefused("split_start_unknown", f"split worker start failed; inspect {work_dir}: {exc}") from exc
                receipt = orca_probe.parse_receipt_line(res.stdout); did = receipt.get("dispatchId") if receipt else None
                if res.returncode != 0 or not orca_probe.is_valid_dispatch_id(did): raise SplitRefused("split_start_unknown", f"split worker start returned no dispatch id; inspect {work_dir}")
                terminal = receipt.get("terminal") if receipt else None
                new_state.update(status="running", dispatch_id=did, **({"terminal": terminal} if host_reservations.is_valid_terminal_handle(terminal) else {}))
                _save_state(work_dir, new_state)
                if "terminal" in new_state: host_reservations.bind_local_worker(token, attempt, launch_id, did, terminal, config_dir=cfg_dir)
        except host_reservations.HostReservationError as exc: raise SplitRefused(exc.code, str(exc)) from exc
        finally:
            if reserved and not intent_written: host_reservations.release(token, attempt, config_dir=cfg_dir, launch_id=launch_id, runner=hr_run)
        if on_stage is not None: on_stage("dispatched", work_dir)
        return _settle(work_dir, new_state, cfg, cfg_dir, active_runner, hr_run, timeout_s=timeout_s, poll_s=poll_s, clock=clock, sleep=sleep, on_stage=on_stage)
    return source
