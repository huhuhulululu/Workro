"""Review-leg subprocess bounding, polling, and collection helpers (Python 3.9+ stdlib only)."""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
import dataclasses
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
from threading import local
import time
from typing import Any, Optional

from .accept_core import DEFAULT_CMD_TIMEOUT_S, Ledger, _is_strict_int, _loads_json_strict


REVIEW_TERM_GRACE_S = 5.0
_MISSING = object()


def _ap_attr(name: str, default: Any) -> Any:
    """Resolve a symbol through ``workro.accept_policy`` when loaded so monkeypatches apply."""
    policy_mod = sys.modules.get(f"{__package__}.accept_policy" if __package__ else "workro.accept_policy")
    if policy_mod is None:
        return default
    val = getattr(policy_mod, name, _MISSING)
    if val is _MISSING:
        return default
    orig = _LOCAL_DEFAULTS.get(name, _MISSING)
    if orig is not _MISSING and val is orig and default is not orig:
        return default
    return val


def _policy_time():
    """Return ``workro.accept_policy.time`` when loaded so tests patching it affect leg clocks."""
    return _ap_attr("time", time)


def _terminate_review_group(proc, grace_s=None) -> None:
    """SIGTERM the bounded CLI's group, give its finally blocks a grace window, then SIGKILL.

    The CLI may own separate-session children (a remote wait) that only its own
    finally block can reap, so an immediate SIGKILL would orphan them.
    """
    os_mod = _ap_attr("os", os)
    timeout_s = _ap_attr("REVIEW_TERM_GRACE_S", REVIEW_TERM_GRACE_S) if grace_s is None else grace_s
    try:
        with suppress(ProcessLookupError, PermissionError):
            os_mod.killpg(proc.pid, signal.SIGTERM)
        with suppress(subprocess.TimeoutExpired, OSError, ValueError):
            proc.communicate(timeout=timeout_s)
    finally:
        with suppress(ProcessLookupError, PermissionError):
            os_mod.killpg(proc.pid, signal.SIGKILL)


_call_timeouts = local()


def run_review_bounded(cmd, env, cwd, timeout, review_time_left) -> subprocess.CompletedProcess[str]:
    """Run cmd bounded by timeout and the review budget; failures become a CompletedProcess.

    Inside collect_local_review_aware a timeout set by the caller's own deadline is
    re-raised as TimeoutExpired so the poller can report it as a deadline expiry.
    """
    subproc = _ap_attr("subprocess", subprocess)
    remaining = review_time_left()
    try:
        if remaining is None and timeout is None:
            return subproc.run(cmd, cwd=cwd, env=env, text=True, capture_output=True, check=False, timeout=timeout)
        # A CLI may have started children holding pipes or the ledger lock.
        with subproc.Popen(cmd, cwd=cwd, env=env, text=True, stdout=subproc.PIPE, stderr=subproc.PIPE, start_new_session=True) as proc:
            try:
                out, err = proc.communicate(timeout=min(value for value in (remaining, timeout) if value is not None))
            except subprocess.TimeoutExpired:
                _ap_attr("_terminate_review_group", _terminate_review_group)(proc)
                raise
        review_time_left()
        return subproc.CompletedProcess(cmd, proc.returncode, out, err)
    except (OSError, subprocess.TimeoutExpired) as exc:
        review_time_left()
        caller_bound = timeout is not None and (remaining is None or timeout <= remaining)
        call_timeouts = _ap_attr("_call_timeouts", _call_timeouts)
        if isinstance(exc, subprocess.TimeoutExpired) and caller_bound and getattr(call_timeouts, "propagate", False):
            raise
        return subproc.CompletedProcess(cmd, 127, "", str(exc))


def _has_valid_assigned_verdict(state_dir: str, vp: str) -> bool:
    """True when vp is a regular file containing a strict 5-key review verdict JSON."""
    from .accept_fs import _has_symlink_component, _read_regular_bytes_nofollow
    from .accept_policy import _validate_strict_verdict

    os_mod = _ap_attr("os", os)
    if not vp or _has_symlink_component(vp) or not os_mod.path.isfile(vp) or os_mod.path.islink(vp):
        return False
    raw, err = _read_regular_bytes_nofollow(
        Path(vp), anchor_dir=Path(os_mod.path.realpath(state_dir)), max_bytes=1048576, reject_dir_symlinks=True,
    )
    if err or raw is None:
        return False
    try:
        doc, detail = _ap_attr("_loads_json_strict", _loads_json_strict)(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return False
    if detail or doc is None:
        return False
    verdict, v_err, _ = _validate_strict_verdict(doc, expected_binding=None)
    return verdict is not None and v_err is None


def is_remote_orca_review_submit(sub_ev: Optional[Mapping[str, Any]], placement: Optional[str] = None) -> bool:
    """True when sub_ev belongs to the remote-a Orca supervised-worker path (not agy-dispatch.sh)."""
    from . import orca_remote

    if placement is not None and placement != orca_remote.PLACEMENT:
        return False
    return orca_remote.is_orca_submit_event(sub_ev)


def wait_remote_orca_review_leg(
    cfg_dir: str | Path,
    sub_ev: Mapping[str, Any],
    did: Optional[str],
    poll_s: float,
    timeout_s: float,
    env: dict[str, str],
    *,
    run_ok,
    sh,
    fail,
    review_time_left,
    clock=None,
    sleep=None,
    leg_deadline_s: float,
    history: Optional[Ledger] = None,
    node_id: Optional[str] = None,
    attempt: Optional[int] = None,
) -> tuple[Optional[str], bool]:
    """Bound a remote-a Orca review leg by its per-leg deadline; stop and release on expiry.

    Returns ``("review_leg_timeout", released)`` or ``("orca_worker_stopped", released)`` when
    the leg is ended here, or ``(None, False)`` when ``workro collect`` should finish it.
    """
    from . import orca_remote, remote_dispatch

    orca_cfg, orca_err = orca_remote.load_orca_remote_config(config_dir=cfg_dir, check_exec=False)
    if orca_err or orca_cfg is None or not orca_cfg.enabled:
        return None, False
    recorded_env, _ = orca_remote.parse_environment_binding(sub_ev.get("reason"))
    if recorded_env is None or recorded_env != orca_cfg.environment:
        return None, False
    sample_ref = sub_ev.get("sample_ref")
    eff_did = sample_ref if isinstance(sample_ref, str) and sample_ref else did
    if not orca_remote.is_valid_dispatch_id(eff_did):
        return None, False
    eff_cfg = dataclasses.replace(orca_cfg, environment=recorded_env)
    show_argv = orca_remote.build_worker_show_argv(eff_cfg, eff_did)
    policy_time = _policy_time()
    clock = clock or policy_time.monotonic
    sleep = sleep or policy_time.sleep
    now0 = clock()
    run_deadline = now0 + timeout_s
    leg_deadline = now0 + leg_deadline_s
    eff_poll_s = min(float(poll_s), float(eff_cfg.poll_interval_s)) if poll_s > 0 else float(eff_cfg.poll_interval_s)
    state = ""

    def run_left() -> float:
        return max(0.0, run_deadline - clock())

    def leg_left() -> float:
        return max(0.0, leg_deadline - clock())

    def timed_out(cmd) -> None:
        fail(f"timed out waiting for {eff_did} (state={state or 'unknown'})", shlex.join(cmd))

    def gate_error() -> Optional[str]:
        cur_cfg, cur_err = orca_remote.load_orca_remote_config(config_dir=cfg_dir, check_exec=False)
        if cur_err or cur_cfg is None or not cur_cfg.enabled:
            return "remote_a_orca_unconfigured"
        return "orca_environment_changed" if cur_cfg.environment != recorded_env else None

    def cleanup(verb, spawn):
        if history is None or node_id is None or attempt is None:
            return None, "dispatch_not_in_ledger"
        events = history.read_events()
        if sub_ev not in events or sub_ev.get("node") != node_id or sub_ev.get("attempt") != attempt:
            return None, "dispatch_not_in_ledger"
        if error := gate_error():
            return None, error
        return orca_remote.run_worker_cleanup(
            eff_cfg, events=events, graph=sub_ev.get("graph"), node=node_id, attempt=attempt,
            fence=sub_ev.get("fence"), dispatch_id=sample_ref, verb=verb, env=env, spawn=spawn,
        )

    def stop(cmd, child_env):
        step = f"worker-stop {eff_did}"
        rl_stop = run_left()
        if rl_stop <= 0.0:
            timed_out(cmd)
            return 1
        limit_s = min(rl_stop, float(eff_cfg.timeouts.release_s))
        call_timeouts = _ap_attr("_call_timeouts", _call_timeouts)
        prior = getattr(call_timeouts, "propagate", False)
        call_timeouts.propagate = True
        try:
            result = run_ok(cmd, child_env, step, shlex.join(cmd), timeout=limit_s)
            return 1 if result is None else 0
        except subprocess.TimeoutExpired:
            rl_after = run_left()
            if rl_after <= 0.0:
                timed_out(cmd)
                return 1
            fail(f"{step} call timed out with {rl_after:.3g}s of the poll budget left", shlex.join(cmd))
            return 1
        finally:
            call_timeouts.propagate = prior

    def release_remote_worker(reason) -> tuple[Optional[str], bool]:
        def release(argv, child_env):
            # A cleanup refusal must keep the seat even when the run budget is exhausted.
            rl_rel = run_left()
            if rl_rel <= 0.0:
                return None
            return sh(argv, child_env, timeout=min(rl_rel, float(eff_cfg.timeouts.release_s))).returncode

        rc, error = cleanup("worker-release", release)
        if rc == 0 and history is not None and getattr(history, "state_dir", None):
            from . import orca_probe
            wt_id = orca_probe.load_precreated_worktree(history.state_dir, eff_cfg.environment, sample_ref)
            if wt_id is not None:
                removed = False
                try:
                    rm_argv = orca_remote.build_worktree_rm_argv(eff_cfg, f"id:{wt_id}")
                    rl_rm = run_left()
                    if rl_rm > 0.0:
                        rm_res = sh(rm_argv, env, timeout=min(rl_rm, float(eff_cfg.timeouts.release_s)))
                        removed = orca_probe.is_worktree_rm_confirmed(
                            getattr(rm_res, "returncode", None),
                            getattr(rm_res, "stdout", "") or "",
                            getattr(rm_res, "stderr", "") or "",
                        )
                except Exception:
                    removed = False
                if removed:
                    orca_probe.clear_precreated_worktree(history.state_dir, eff_cfg.environment, sample_ref)
        return error or reason, rc == 0

    def stop_for_leg_timeout() -> tuple[Optional[str], bool]:
        rc, error = cleanup("worker-stop", stop)
        if rc != 0:
            return error, False
        return release_remote_worker("review_leg_timeout")

    polls = 0
    while True:
        if gate_error():
            return None, False
        rl = run_left()
        if rl <= 0.0:
            timed_out(show_argv)
            return None, False
        ll = leg_left()
        check_leg_before = polls > 0 or ll > 0.0
        if check_leg_before and ll <= 0.0:
            return stop_for_leg_timeout()
        call_limit = min(rl, float(eff_cfg.timeouts.poll_s))
        if check_leg_before:
            call_limit = min(call_limit, ll)
        call_timeouts = _ap_attr("_call_timeouts", _call_timeouts)
        prior = getattr(call_timeouts, "propagate", False)
        call_timeouts.propagate = True
        try:
            proc = sh(show_argv, env, timeout=call_limit)
        except subprocess.TimeoutExpired:
            if run_left() <= 0.0:
                timed_out(show_argv)
                return None, False
            if check_leg_before and leg_left() <= 0.0:
                return stop_for_leg_timeout()
            return None, False
        finally:
            call_timeouts.propagate = prior
        if proc.returncode != 0:
            return None, False
        polls += 1
        poll = orca_remote.parse_worker_show_response(proc.stdout, expected_dispatch_id=eff_did)
        state = poll.raw_state or poll.status or ""
        dead_unknown = poll.status == "unknown" and poll.reason == "waiting_on_human_unknown"
        if poll.raw_state in remote_dispatch._DEAD_REVIEW_STATES and (poll.status == "running" or dead_unknown):
            return None, False
        if poll.raw_state == "exited" and (poll.status == "running" or dead_unknown):
            br = sub_ev.get("branch")
            if isinstance(br, str) and br:
                sha, sha_err = remote_dispatch._ls_remote_commit(
                    sub_ev.get("repo"), br, config_dir=cfg_dir, git_runner=None,
                    timeout_s=min(run_left(), float(_ap_attr("DEFAULT_CMD_TIMEOUT_S", DEFAULT_CMD_TIMEOUT_S))),
                )
                if sha_err == "remote_commit_not_found" and not sha:
                    return release_remote_worker("orca_worker_stopped")
            return None, False
        contradictory_waiting = poll.status == "needs_human" and poll.raw_state in orca_remote._FAILED_STATES
        non_terminal_unknown = orca_remote.is_non_terminal_unknown_poll(poll)
        if poll.status != "running" and not contradictory_waiting and not non_terminal_unknown:
            return None, False
        review_left = review_time_left()
        rl = run_left()
        if rl <= 0.0:
            timed_out(show_argv)
            return None, False
        ll = leg_left()
        if ll <= 0.0:
            return stop_for_leg_timeout()
        nap = min(eff_poll_s, rl, ll, review_left if review_left is not None else eff_poll_s)
        if nap > 0.0:
            sleep(nap)


_LEG_EXPIRED = object()


def collect_local_review_aware(
    orca_cmd: str, did: str, rfile: Path, poll_s: float, timeout_s: float, env: dict[str, str],
    verdict_ref: tuple[str, str, int] | None, *, run_ok, fail, review_time_left,
    clock=None, sleep=None, leg_deadline_s: float | None = None,
) -> Optional[str]:
    """Poll a local dispatch to completion; overall and per-leg review deadlines bound calls and sleeps."""
    from . import dispatch, exec_local, orca_remote, remote_dispatch
    from .accept_fs import _has_symlink_component
    from .accept_policy import parse_driver_response, verdictless_report, write_json

    policy_time = _policy_time()
    clock = clock or policy_time.monotonic
    sleep = sleep or policy_time.sleep
    show_cmd = [orca_cmd, "orchestration", "worker-show", "--environment", "local", "--dispatch", did, "--json"]
    now0 = clock()
    deadline = now0 + timeout_s
    leg_deadline = (now0 + leg_deadline_s) if (verdict_ref is not None and leg_deadline_s is not None) else None
    state = ""

    def run_left() -> float:
        return max(0.0, deadline - clock())

    def leg_left() -> Optional[float]:
        return max(0.0, leg_deadline - clock()) if leg_deadline is not None else None

    def timed_out(cmd) -> None:
        fail(f"timed out waiting for {did} (state={state or 'unknown'})", shlex.join(cmd))

    def bounded_call(cmd, step: str, *, check_leg: bool = True):
        # The remaining budget is checked before the call and is the call's timeout.
        rl = run_left()
        if rl <= 0.0:
            timed_out(cmd)
            return None
        ll = leg_left() if check_leg else None
        if ll is not None and ll <= 0.0:
            return _ap_attr("_LEG_EXPIRED", _LEG_EXPIRED)
        limit_s = min(rl, ll) if ll is not None else rl
        call_timeouts = _ap_attr("_call_timeouts", _call_timeouts)
        prior = getattr(call_timeouts, "propagate", False)
        call_timeouts.propagate = True
        try:
            return run_ok(cmd, env, step, shlex.join(cmd), timeout=limit_s)
        except subprocess.TimeoutExpired:
            rl_after = run_left()
            if rl_after <= 0.0:
                # The overall deadline ran out during the call: same report as an expiry between polls.
                timed_out(cmd)
                return None
            ll_after = leg_left() if check_leg else None
            if ll_after is not None and ll_after <= 0.0:
                return _ap_attr("_LEG_EXPIRED", _LEG_EXPIRED)
            fail(f"{step} call timed out with {rl_after:.3g}s of the poll budget left", shlex.join(cmd))
            return None
        finally:
            call_timeouts.propagate = prior

    def stop_for_leg_timeout() -> Optional[str]:
        stop_cmd = [orca_cmd, "orchestration", "worker-stop", "--environment", "local", "--dispatch", did]
        if bounded_call(stop_cmd, f"worker-stop {did}", check_leg=False) is None:
            return None
        return "review_leg_timeout"

    polls = dead_polls = 0
    dead_released_state: Optional[str] = None
    while True:
        check_leg_before = polls > 0 or leg_deadline is None or (leg_left() or 0.0) > 0.0
        out = bounded_call(show_cmd, f"worker-show {did}", check_leg=check_leg_before)
        if out is _ap_attr("_LEG_EXPIRED", _LEG_EXPIRED):
            return stop_for_leg_timeout()
        if out is None:
            return None
        polls += 1
        show_doc = parse_driver_response(out)
        raw_res = show_doc.get("result")
        res = raw_res if isinstance(raw_res, dict) else {}
        state = str(res.get("state") or "")
        norm_state = state.strip().lower()
        dead_released, dead_state = (
            exec_local.is_dead_released_worker_show(res, expected_dispatch_id=did)
            if show_doc.get("ok") is True and not show_doc.get("error")
            else (False, None)
        )
        terminal = (
            norm_state.startswith(("succeeded", "failed", "stopped", "cancel", "exited"))
            if verdict_ref is not None
            else state.startswith(("succeeded", "failed", "stopped", "cancel"))
        )
        if terminal or dead_released:
            dead_polls = 0
            dead_released_state = dead_state if dead_released else None
            break
        # After a restart Orca can keep the last state of a worker whose process is gone; only liveness tells.
        poll = orca_remote.parse_worker_show_response(out, expected_dispatch_id=did)
        raw_lv = res.get("liveness")
        liveness_is_dead = isinstance(raw_lv, str) and raw_lv.lower() in exec_local._DEAD_WORKER_LIVENESS
        dead = poll.liveness_allows_death and (
            poll.raw_state in remote_dispatch._DEAD_WRITER_STATES or liveness_is_dead)
        dead_polls = dead_polls + 1 if dead else 0
        if dead_polls >= remote_dispatch._WRITER_DEAD_POLLS:
            break
        # The review callback may itself take time, so sample the overall budget after it.
        review_left = review_time_left()
        rl = run_left()
        if rl <= 0.0:
            timed_out(show_cmd)
            return None
        ll = leg_left()
        if ll is not None and ll <= 0.0:
            return stop_for_leg_timeout()
        limit_s = min(rl, ll) if ll is not None else rl
        nap = min(poll_s, limit_s, review_left if review_left is not None else poll_s)
        if nap > 0.0:
            sleep(nap)
    stopped_or_exited = verdict_ref is not None and (dead_polls > 0 or norm_state.startswith(("stopped", "exited")))
    dead_without_report_reason = (
        ("worker_stopped_without_report" if dead_released_state == "stopped" else "worker_failed_without_report")
        if dead_released_state is not None
        else None
    )
    limit = 50
    inbox = [orca_cmd, "orchestration", "inbox", "--environment", "local", *(("--run", res["runId"]) if res.get("runId") else ()), "--limit", str(limit), "--full", "--json"]
    out = bounded_call(inbox, f"inbox {did}", check_leg=False)
    if out is None:
        return None
    doc = parse_driver_response(out)
    os_mod = _ap_attr("os", os)
    try:
        payload = dispatch.worker_done_from_inbox(doc, did, limit)
    except ValueError as exc:
        missing_done = str(exc).startswith(f"worker_done for {did} not found")
        if missing_done and (stopped_or_exited or dead_without_report_reason is not None):
            if verdict_ref is not None:
                try:
                    vp = exec_local.verdict_path_for(verdict_ref[0], verdict_ref[1], verdict_ref[1], verdict_ref[2])
                except exec_local.ExecLocalError:
                    vp = ""
                if vp and (_has_symlink_component(vp) or os_mod.path.islink(vp) or (os_mod.path.lexists(vp) and not os_mod.path.isfile(vp))):
                    fail(f"review {verdict_ref[1]}: invalid_report_file at assigned verdict path")
                    return None
                if _ap_attr("_has_valid_assigned_verdict", _has_valid_assigned_verdict)(verdict_ref[0], vp):
                    state_dir, node, attempt = verdict_ref
                    events = _ap_attr("Ledger", Ledger)(state_dir).read_events()
                    submit_idx = dispatch._rfind(
                        events,
                        lambda ev: dispatch._is_open_submit(ev)
                        and ev.get("node") == node
                        and ev.get("attempt") == attempt
                        and ev.get("sample_ref") == did,
                    )
                    fence = events[submit_idx].get("fence") if submit_idx >= 0 else None
                    if _ap_attr("_is_strict_int", _is_strict_int)(fence) and fence >= 1 and any(
                        ev.get("type") == "receipt"
                        and ev.get("status") == "failed"
                        and ev.get("reason") == "operator_stopped"
                        and dispatch._bound_ids(ev, node, attempt, fence)
                        and ev.get("sample_ref") == did
                        for ev in events[submit_idx + 1:]
                    ):
                        return "operator_stopped"
                    raw_tid = res.get("taskId")
                    task_id = (
                        raw_tid.strip()
                        if isinstance(raw_tid, str) and raw_tid.strip() and exec_local._is_canonical_str(raw_tid.strip())
                        else verdict_ref[1]
                    )
                    payload = {"taskId": task_id, "dispatchId": did, "outcome": "succeeded", "reportPath": vp}
                else:
                    return dead_without_report_reason or "orca_worker_stopped"
            else:
                return dead_without_report_reason
        else:
            fail(f"local_worker_dead: {exc}" if dead_polls else str(exc), shlex.join(inbox))
            return None
    if verdict_ref:
        try:
            vp = exec_local.verdict_path_for(verdict_ref[0], verdict_ref[1], verdict_ref[1], verdict_ref[2])
        except exec_local.ExecLocalError:
            vp = ""
        if payload.get("reportPath") in (None, "", vp):
            if vp and os_mod.path.isfile(vp) and not os_mod.path.islink(vp):
                payload["reportPath"] = vp
            elif vp and not _has_symlink_component(vp) and not os_mod.path.lexists(vp):
                if stopped_or_exited:
                    return "orca_worker_stopped"
                payload = verdictless_report(payload, did, fail)
            else:
                fail(f"review {verdict_ref[1]}: invalid_report_file at assigned verdict path")
    write_json(rfile, payload)
    return None


class ReviewLegCollection:
    """Bind collection to the current submit and retain its run budget for rerouting."""

    def __init__(
        self, history: Ledger, nid: str, attempt: int, *, cfg_dir: str, placement: str,
        did: object, is_review: bool, pending_submit: Mapping[str, Any] | None,
        timeout_s: float, run_deadline: float | None, clock,
    ):
        from . import dispatch
        from .accept_policy import review_leg_remaining_s, review_leg_run_deadline

        submit = pending_submit
        if submit is None:
            latest, _, _ = dispatch.latest_node(history.read_events(), nid)
            if (
                latest
                and (not isinstance(did, str) or not did.strip() or latest.get("sample_ref") in (None, did))
                and latest.get("attempt") in (None, attempt)
            ):
                submit = latest
        self._submit = submit if submit is not None else {}
        self._leg_deadline_s = review_leg_remaining_s(cfg_dir, placement, sub_ev=self._submit) if is_review else None
        self._collect_timeout_s = timeout_s if run_deadline is None else max(0.0, run_deadline - clock())
        self.retry_deadline = review_leg_run_deadline(self._collect_timeout_s, run_deadline, clock=clock)
        self._history, self._nid, self._attempt = history, nid, attempt
        self._cfg_dir, self._placement, self._is_review = cfg_dir, placement, is_review
        self._did = did if isinstance(did, str) else None
        self.dead_without_report_reason: Optional[str] = None

    def _record_seat_usage(self, receipt: Mapping[str, Any]) -> None:
        from . import gateway_usage

        gateway_usage.record_seat_usage(
            self._history,
            node_id=self._nid,
            attempt=receipt.get("attempt"),
            fence=receipt.get("fence"),
            agent=receipt.get("agent") or self._submit.get("agent"),
            lane=receipt.get("lane") or self._submit.get("lane"),
            model=receipt.get("model") or self._submit.get("model"),
            launch_model=receipt.get("launch_model") or self._submit.get("launch_model"),
            submit_ts=self._submit.get("timestamp"),
            receipt_ts=receipt.get("timestamp"),
            config_dir=self._cfg_dir,
        )

    def _settle_local_dead_without_report(self, reason: str, did: Optional[str]) -> bool:
        from . import dispatch

        self.dead_without_report_reason = reason
        receipt = dispatch.settle_dead_local_worker(
            self._history,
            self._nid,
            reason=reason,
            attempt=self._attempt,
            dispatch_id=did,
        )
        if receipt is not None:
            self._record_seat_usage(receipt)
        return self._is_review

    def _record_failure(self, reason: Optional[str], did: Optional[str], *, worker_released: bool = False) -> bool:
        from . import dispatch

        if not self._is_review or not isinstance(reason, str) or reason not in dispatch._REVIEW_DEAD_REASONS:
            return False
        receipt = dispatch.record_review_leg_failure(
            self._history, self._nid, reason=reason, attempt=self._attempt,
            dispatch_id=did, worker_released=worker_released,
        )
        self._record_seat_usage(receipt)
        return True

    def wait_remote(self, poll_s: float, env: dict[str, str], *, run_ok, sh, fail, review_time_left) -> bool:
        """Return whether the remote review leg ended and should be rerouted."""
        from . import dispatch, remote_dispatch

        is_remote_orca = _ap_attr("is_remote_orca_review_submit", is_remote_orca_review_submit)
        if self._leg_deadline_s is None or not is_remote_orca(self._submit, self._placement):
            return False
        wait_remote_leg = _ap_attr("wait_remote_orca_review_leg", wait_remote_orca_review_leg)
        reason, released = wait_remote_leg(
            self._cfg_dir, self._submit, self._did, poll_s, self._collect_timeout_s, env,
            run_ok=run_ok, sh=sh, fail=fail, review_time_left=review_time_left, leg_deadline_s=self._leg_deadline_s,
            history=self._history, node_id=self._nid, attempt=self._attempt,
        )
        if reason and reason not in dispatch._REVIEW_DEAD_REASONS:
            remote_dispatch.record_orca_cleanup_refusal(self._history, self._nid, self._attempt, reason)
            return False
        return self._record_failure(reason, self._submit.get("sample_ref"), worker_released=released)

    def collect_local(self, orca_cmd: str, did: str, rfile: Path, poll_s: float, env: dict[str, str], *, collect) -> bool:
        """Collect locally and return whether a failed review leg should be rerouted."""
        from . import dispatch

        self.dead_without_report_reason = None
        verdict_ref = (self._history.state_dir, self._nid, self._attempt) if self._is_review else None
        deadline_args = {"leg_deadline_s": self._leg_deadline_s} if self._leg_deadline_s is not None else {}
        reason = collect(orca_cmd, did, rfile, poll_s, self._collect_timeout_s, env, verdict_ref, **deadline_args)
        if isinstance(reason, str) and reason in dispatch._LOCAL_DEAD_WITHOUT_REPORT_REASONS:
            return self._settle_local_dead_without_report(reason, did)
        return self._record_failure(reason, did)


__all__ = [
    "REVIEW_TERM_GRACE_S",
    "ReviewLegCollection",
    "_LEG_EXPIRED",
    "_call_timeouts",
    "_has_valid_assigned_verdict",
    "_terminate_review_group",
    "collect_local_review_aware",
    "is_remote_orca_review_submit",
    "run_review_bounded",
    "wait_remote_orca_review_leg",
]

_LOCAL_DEFAULTS: dict[str, Any] = {
    **{name: globals()[name] for name in __all__},
    "DEFAULT_CMD_TIMEOUT_S": DEFAULT_CMD_TIMEOUT_S,
    "Ledger": Ledger,
    "_is_strict_int": _is_strict_int,
    "_loads_json_strict": _loads_json_strict,
    "os": os,
    "subprocess": subprocess,
    "time": time,
}
