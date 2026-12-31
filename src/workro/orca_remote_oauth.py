"""Remote Orca Codex OAuth lock, pending guard, and account-resolution subsystem extracted from orca_remote_exec."""
from __future__ import annotations

from contextlib import contextmanager
import pathlib
import sys
from typing import Any, Callable, Dict, Optional, Tuple

from . import exec_local, orca_remote

_ORIG_SYMS: Dict[str, Any] = {}
_MISSING = object()


def _ore():
    ore = sys.modules.get("workro.orca_remote_exec")
    if ore is None:
        from . import orca_remote_exec as ore
    return ore


def _ore_attr(name: str) -> Any:
    """Resolve `name` while honoring patches on remote_dispatch, orca_remote_exec, or this module."""
    rd = sys.modules.get("workro.remote_dispatch")
    if name in _ORIG_SYMS:
        if rd is not None:
            rd_val = getattr(rd, name, _MISSING)
            if rd_val is not _MISSING and rd_val is not _ORIG_SYMS[name]:
                return rd_val
        ore = sys.modules.get("workro.orca_remote_exec")
        if ore is not None:
            ore_val = getattr(ore, name, _MISSING)
            if ore_val is not _MISSING and ore_val is not _ORIG_SYMS[name]:
                return ore_val
        return globals()[name]
    ore = _ore()
    return ore._rd_attr(name)


class _RemoteOAuthLockTimeout(Exception):
    pass


def _remote_orca_oauth_lock_path(config_dir: pathlib.Path, environment: str) -> pathlib.Path:
    env_val, err = _ore_attr("orca_remote").validate_environment(environment)
    if err or env_val is None:
        raise _ore_attr("exec_local").ExecLocalError("remote_oauth_select_lock_failed", code="remote_oauth_select_lock_failed")
    return config_dir / f".remote-codex-oauth-{env_val}.lock"


@contextmanager
def _remote_orca_oauth_select_lock(
    config_dir: pathlib.Path,
    environment: str,
    *,
    deadline: Optional[float] = None,
    monotonic: Optional[Callable[[], float]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    timeout_s: Optional[float] = None,
):
    """Acquire exclusive host-wide flock protecting remote-a Orca Codex OAuth account selection and spawn."""
    time_mod = _ore_attr("time")
    os_mod = _ore_attr("os")
    stat_mod = _ore_attr("stat")
    fcntl_mod = _ore_attr("fcntl")
    exec_mod = _ore_attr("exec_local")
    mono = monotonic or time_mod.monotonic
    slp = sleep or time_mod.sleep
    eff_timeout = exec_mod._ORCA_OAUTH_SELECT_LOCK_TIMEOUT_S if timeout_s is None else float(timeout_s)
    lock_deadline = mono() + eff_timeout
    if deadline is not None:
        lock_deadline = min(lock_deadline, deadline)
    lock_path = _ore_attr("_remote_orca_oauth_lock_path")(config_dir, environment)
    flags = os_mod.O_CREAT | os_mod.O_RDWR | os_mod.O_NOFOLLOW | getattr(os_mod, "O_NONBLOCK", 0)
    try:
        exec_mod._check_orca_oauth_config_dir(config_dir, tighten_mode=True)
        fd = os_mod.open(lock_path, flags, 0o600)
    except OSError:
        raise exec_mod.ExecLocalError("remote_oauth_select_lock_failed", code="remote_oauth_select_lock_failed") from None
    try:
        try:
            st = os_mod.fstat(fd)
        except OSError:
            raise exec_mod.ExecLocalError("remote_oauth_select_lock_failed", code="remote_oauth_select_lock_failed") from None
        if not stat_mod.S_ISREG(st.st_mode):
            raise exec_mod.ExecLocalError("remote_oauth_select_lock_failed", code="remote_oauth_select_lock_failed")
        while True:
            try:
                fcntl_mod.flock(fd, fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
                break
            except (BlockingIOError, InterruptedError):
                remaining = lock_deadline - mono()
                if remaining <= 0:
                    if deadline is not None and (deadline - mono()) <= 0:
                        raise _ore_attr("_RemoteOAuthLockTimeout")() from None
                    raise exec_mod.ExecLocalError("remote_oauth_select_lock_failed", code="remote_oauth_select_lock_failed") from None
                slp(min(exec_mod._ORCA_OAUTH_LOCK_POLL_INTERVAL_S, remaining))
            except OSError:
                raise exec_mod.ExecLocalError("remote_oauth_select_lock_failed", code="remote_oauth_select_lock_failed") from None
        yield
    finally:
        os_mod.close(fd)


_REMOTE_ORCA_WORKER_BOUND_STATES = (
    exec_local._ORCA_WORKER_BOUND_STATES
    | frozenset({"done", "cancelled", "canceled", "abandoned"})
)


def _remote_orca_oauth_pending_path(config_dir: pathlib.Path, environment: str) -> pathlib.Path:
    env_val, err = _ore_attr("orca_remote").validate_environment(environment)
    if err or env_val is None:
        raise _ore_attr("exec_local").ExecLocalError("remote_oauth_pending_unconfirmed", code="remote_oauth_pending_unconfirmed")
    return config_dir / f".remote-orca-oauth-pending-{env_val}.json"


def _read_remote_orca_oauth_pending(config_dir: pathlib.Path, environment: str) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Read .remote-orca-oauth-pending-<env>.json safely (O_NOFOLLOW + regular file + schema check)."""
    exec_mod = _ore_attr("exec_local")
    os_mod = _ore_attr("os")
    stat_mod = _ore_attr("stat")
    json_mod = _ore_attr("json")
    orca_mod = _ore_attr("orca_remote")
    try:
        exec_mod._check_orca_oauth_config_dir(config_dir, tighten_mode=False)
        pending_path = _ore_attr("_remote_orca_oauth_pending_path")(config_dir, environment)
    except (OSError, exec_mod.ExecLocalError):
        return "invalid", None
    flags = os_mod.O_RDONLY | os_mod.O_NOFOLLOW | getattr(os_mod, "O_NONBLOCK", 0)
    fd = -1
    try:
        fd = os_mod.open(pending_path, flags)
    except FileNotFoundError:
        return "absent", None
    except OSError:
        return "invalid", None
    try:
        st = os_mod.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_size > exec_mod._ORCA_OAUTH_PENDING_MAX_BYTES:
            return "invalid", None
        with os_mod.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(exec_mod._ORCA_OAUTH_PENDING_MAX_BYTES + 1)
    except OSError:
        return "invalid", None
    finally:
        if fd >= 0:
            os_mod.close(fd)
    if len(raw) > exec_mod._ORCA_OAUTH_PENDING_MAX_BYTES:
        return "invalid", None
    try:
        doc = json_mod.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError, MemoryError, TypeError):
        return "invalid", None
    if not isinstance(doc, dict) or "dispatch_id" not in doc:
        return "invalid", None
    dispatch_id = doc.get("dispatch_id")
    if dispatch_id is not None and not orca_mod.is_valid_dispatch_id(dispatch_id):
        return "invalid", None
    account_handle = doc.get("account_handle")
    if not exec_mod._is_valid_orca_oauth_account_handle(account_handle):
        return "invalid", None
    reason = doc.get("reason")
    recorded_at = doc.get("recorded_at")
    try:
        if not exec_mod._is_canonical_str(reason) or not exec_mod._is_nonneg_num(recorded_at):
            return "invalid", None
        recorded_at_f = float(recorded_at)
    except OverflowError:
        return "invalid", None
    return "present", {
        "dispatch_id": dispatch_id,
        "account_handle": account_handle,
        "reason": reason,
        "recorded_at": recorded_at_f,
    }


def _write_remote_orca_oauth_pending(
    config_dir: pathlib.Path,
    environment: str,
    *,
    dispatch_id: Optional[str],
    account_handle: str,
    reason: str,
    recorded_at: float,
) -> None:
    """Atomically write sanitized .remote-orca-oauth-pending-<env>.json, refusing symlinks/non-regular files."""
    exec_mod = _ore_attr("exec_local")
    os_mod = _ore_attr("os")
    stat_mod = _ore_attr("stat")
    errno_mod = _ore_attr("errno")
    json_mod = _ore_attr("json")
    orca_mod = _ore_attr("orca_remote")
    exec_mod._check_orca_oauth_config_dir(config_dir, tighten_mode=False)
    pending_path = _ore_attr("_remote_orca_oauth_pending_path")(config_dir, environment)
    if os_mod.path.lexists(pending_path):
        st = os_mod.lstat(pending_path)
        if stat_mod.S_ISLNK(st.st_mode) or not stat_mod.S_ISREG(st.st_mode):
            raise OSError(errno_mod.ELOOP, "pending guard must be a regular file")
    safe_did = dispatch_id if (dispatch_id is not None and orca_mod.is_valid_dispatch_id(dispatch_id)) else None
    payload = (
        json_mod.dumps(
            {
                "dispatch_id": safe_did,
                "account_handle": account_handle,
                "reason": reason,
                "recorded_at": float(recorded_at),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    exec_mod._atomic_write_bytes(str(pending_path), payload)


def _clear_remote_orca_oauth_pending(config_dir: pathlib.Path, environment: str) -> None:
    """Remove .remote-orca-oauth-pending-<env>.json if present."""
    _ore_attr("exec_local")._check_orca_oauth_config_dir(config_dir, tighten_mode=False)
    pending_path = _ore_attr("_remote_orca_oauth_pending_path")(config_dir, environment)
    try:
        _ore_attr("os").unlink(pending_path)
    except FileNotFoundError:
        pass


def _remote_worker_start_is_bound(stdout: str, dispatch_id: str) -> bool:
    """Return True only when worker-start --json explicitly confirms dispatch_id is already bound."""
    exec_mod = _ore_attr("exec_local")
    doc = exec_mod._try_parse_orca_oauth_json_obj(stdout)
    if not isinstance(doc, dict) or doc.get("ok") is False:
        return False
    if doc.get("ok") is not None and doc.get("ok") is not True:
        return False
    container = doc.get("result") if "result" in doc else doc
    if not isinstance(container, dict):
        return False
    if exec_mod._server_record(container):
        return False
    if container.get("dispatchId") != dispatch_id:
        return False
    state = container.get("state")
    if state is None and isinstance(container.get("worker"), dict):
        state = container["worker"].get("state")
    return exec_mod._is_canonical_str(state) and state.lower() in _ore_attr("_REMOTE_ORCA_WORKER_BOUND_STATES")


def _classify_remote_orca_worker_show(
    rc: Optional[int],
    stdout: str,
    stderr: str,
    run_err: Optional[str],
    dispatch_id: str,
) -> str:
    """Classify remote `worker-show --json` into 'bound', 'absent', 'pending', or 'unconfirmed'."""
    exec_mod = _ore_attr("exec_local")
    if run_err is not None or type(rc) is not int or not isinstance(stdout, str):
        return "unconfirmed"
    doc = exec_mod._try_parse_orca_oauth_json_obj(stdout)
    if doc is None and rc != 0 and isinstance(stderr, str) and stderr:
        doc = exec_mod._try_parse_orca_oauth_json_obj(stderr)
    if not isinstance(doc, dict):
        return "unconfirmed"
    if rc == 0 and doc.get("ok") is True:
        result = doc.get("result")
        if not isinstance(result, dict):
            return "unconfirmed"
        for cand in (
            result.get("dispatchId"),
            result["dispatch"].get("id") if isinstance(result.get("dispatch"), dict) else None,
            result["worker"].get("dispatchId") if isinstance(result.get("worker"), dict) else None,
        ):
            if cand is not None and (type(cand) is not str or cand != dispatch_id):
                return "unconfirmed"
        if exec_mod._server_record(result):
            return "unconfirmed"
        worker = result.get("worker") if isinstance(result.get("worker"), dict) else None
        state = result.get("state")
        if state is None and worker is not None:
            state = worker.get("state")
        liveness = result.get("liveness")
        if liveness is None and worker is not None:
            liveness = worker.get("liveness")
        if (state is not None and type(state) is not str) or (liveness is not None and type(liveness) is not str):
            return "unconfirmed"
        if (
            exec_mod._is_canonical_str(state) and state.lower() in _ore_attr("_REMOTE_ORCA_WORKER_BOUND_STATES")
        ) or (exec_mod._is_canonical_str(liveness) and liveness.lower() == "exited"):
            return "bound"
        return "pending"
    if doc.get("ok") is False:
        err = doc.get("error")
        code = err.get("code") if isinstance(err, dict) else None
        if type(code) is str and code in exec_mod._ORCA_WORKER_ABSENT_ERROR_CODES:
            return "absent"
    return "unconfirmed"


def _query_remote_orca_worker_show(
    runner: Any,
    orca_cfg: orca_remote.OrcaRemoteConfig,
    dispatch_id: str,
    *,
    timeout_s: float,
    deadline: Optional[float] = None,
    monotonic: Optional[Callable[[], float]] = None,
) -> str:
    """Query remote `orca orchestration worker-show` and return 'bound', 'absent', 'pending', or 'unconfirmed'."""
    try:
        argv = _ore_attr("orca_remote").build_worker_show_argv(orca_cfg, dispatch_id)
        rc, stdout, stderr, run_err = _ore_attr("_spawn_orca_subprocess")(
            argv,
            runner=runner,
            timeout_s=float(timeout_s),
            deadline=deadline,
            monotonic=monotonic,
            require_complete_stderr=False,
        )
        return _ore_attr("_classify_remote_orca_worker_show")(rc, stdout, stderr, run_err, dispatch_id)
    except Exception:
        return "unconfirmed"


def _wait_for_remote_orca_worker_bound(
    runner: Any,
    orca_cfg: orca_remote.OrcaRemoteConfig,
    dispatch_id: str,
    *,
    timeout_s: float,
    monotonic: Optional[Callable[[], float]] = None,
    sleep: Optional[Callable[[float], None]] = None,
) -> bool:
    """Poll remote `worker-show` inside the selector lock until bound/exited or timeout expires."""
    time_mod = _ore_attr("time")
    exec_mod = _ore_attr("exec_local")
    mono = monotonic or time_mod.monotonic
    slp = sleep or time_mod.sleep
    deadline = mono() + float(timeout_s)
    while True:
        remaining = deadline - mono()
        if remaining <= 0:
            return False
        status = _ore_attr("_query_remote_orca_worker_show")(
            runner,
            orca_cfg,
            dispatch_id,
            timeout_s=min(exec_mod._ORCA_OAUTH_CMD_TIMEOUT_S, remaining),
            deadline=deadline,
            monotonic=mono,
        )
        if status == "bound":
            return True
        remaining = deadline - mono()
        if remaining <= 0:
            return False
        slp(min(exec_mod._ORCA_OAUTH_READY_POLL_INTERVAL_S, remaining))


def _check_remote_orca_oauth_pending_before_select(
    config_dir: pathlib.Path,
    orca_cfg: orca_remote.OrcaRemoteConfig,
    *,
    runner: Any,
    submit_deadline: float,
    monotonic: Callable[[], float],
) -> Optional[str]:
    """Fail closed before `account select` if a prior remote-a Codex OAuth launch is unconfirmed."""
    exec_mod = _ore_attr("exec_local")
    guard_state, pending_doc = _ore_attr("_read_remote_orca_oauth_pending")(config_dir, orca_cfg.environment)
    if guard_state == "absent":
        return None
    if guard_state != "present" or pending_doc is None:
        return "remote_oauth_pending_unconfirmed"
    pending_did = pending_doc["dispatch_id"]
    if pending_did is None:
        return "remote_oauth_pending_unconfirmed"
    remaining = submit_deadline - monotonic()
    if remaining <= 0:
        return "remote_oauth_pending_unconfirmed"
    show_status = _ore_attr("_query_remote_orca_worker_show")(
        runner,
        orca_cfg,
        pending_did,
        timeout_s=min(exec_mod._ORCA_OAUTH_CMD_TIMEOUT_S, remaining),
        deadline=submit_deadline,
        monotonic=monotonic,
    )
    if show_status not in ("bound", "absent"):
        return "remote_oauth_pending_unconfirmed"
    try:
        _ore_attr("_clear_remote_orca_oauth_pending")(config_dir, orca_cfg.environment)
    except (OSError, exec_mod.ExecLocalError):
        return "remote_oauth_pending_unconfirmed"
    return None


def _finalize_remote_orca_oauth_codex_launch(
    config_dir: pathlib.Path,
    orca_cfg: orca_remote.OrcaRemoteConfig,
    *,
    runner: Any,
    status: str,
    submitted: Optional[bool],
    dispatch_id: Optional[str],
    stdout: str,
    account_handle: str,
    recorded_at: float,
    submit_deadline: float,
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
) -> None:
    """Clear or persist .remote-orca-oauth-pending-<env>.json according to worker-start outcome (caller holds select lock)."""
    exec_mod = _ore_attr("exec_local")
    orca_mod = _ore_attr("orca_remote")
    if (
        status in ("before_submit_point", "rejected")
        and submitted is False
        and not dispatch_id
    ):
        try:
            _ore_attr("_clear_remote_orca_oauth_pending")(config_dir, orca_cfg.environment)
        except (OSError, exec_mod.ExecLocalError):
            pass
    elif (
        status == "submitted"
        and dispatch_id
        and orca_mod.is_valid_dispatch_id(dispatch_id)
    ):
        fast_ready = _ore_attr("_remote_worker_start_is_bound")(stdout, dispatch_id)
        remaining_s = max(0.0, submit_deadline - monotonic())
        confirmed = fast_ready or _ore_attr("_wait_for_remote_orca_worker_bound")(
            runner,
            orca_cfg,
            dispatch_id,
            timeout_s=min(exec_mod._ORCA_OAUTH_READY_TIMEOUT_S, remaining_s),
            monotonic=monotonic,
            sleep=sleep,
        )
        if confirmed:
            try:
                _ore_attr("_clear_remote_orca_oauth_pending")(config_dir, orca_cfg.environment)
            except (OSError, exec_mod.ExecLocalError):
                pass
        else:
            try:
                _ore_attr("_write_remote_orca_oauth_pending")(
                    config_dir,
                    orca_cfg.environment,
                    dispatch_id=dispatch_id,
                    account_handle=account_handle,
                    reason="remote_oauth_binding_unconfirmed",
                    recorded_at=recorded_at,
                )
            except (OSError, exec_mod.ExecLocalError):
                pass
    else:
        pending_did = dispatch_id if orca_mod.is_valid_dispatch_id(dispatch_id) else None
        pending_reason = (
            "remote_oauth_worker_unknown_submitted"
            if status == "unknown_submitted"
            else "remote_oauth_binding_unconfirmed"
        )
        try:
            _ore_attr("_write_remote_orca_oauth_pending")(
                config_dir,
                orca_cfg.environment,
                dispatch_id=pending_did,
                account_handle=account_handle,
                reason=pending_reason,
                recorded_at=recorded_at,
            )
        except (OSError, exec_mod.ExecLocalError):
            pass


def _resolve_remote_codex_oauth_account(
    dispatch: exec_local.DispatchRecord,
    orca_cfg: orca_remote.OrcaRemoteConfig,
    config_dir: Any,
) -> Tuple[Optional[str], Optional[str]]:
    """Return ``(remote_account_id, err)`` for a remote-a Codex OAuth dispatch, or ``(None, None)`` otherwise."""
    exec_mod = _ore_attr("exec_local")
    orca_mod = _ore_attr("orca_remote")
    if dispatch.agent != "codex" or dispatch.launch_model is not None:
        return None, None
    lane_key: Optional[str] = None
    lane_orca_agent: Optional[str] = None
    try:
        lanes_map = exec_mod.load_lanes_config(config_dir=config_dir)
    except exec_mod.ExecLocalError as exc:
        if exc.code != "missing_lanes_config":
            return None, exc.code
        lanes_map = None
    if lanes_map is not None:
        lane_entry = lanes_map.get(dispatch.lane)
        if lane_entry is not None:
            lane_key = lane_entry.key
            lane_orca_agent = lane_entry.orca_agent
    if lane_orca_agent is not None and lane_orca_agent != "codex":
        if lane_key == "oauth":
            return None, "invalid_lanes_config"
        return None, None
    is_oauth_handle = orca_mod.is_valid_oauth_account_handle(dispatch.account_handle)
    if lane_key != "oauth" and not is_oauth_handle:
        return None, None
    if not is_oauth_handle:
        return None, "remote_oauth_account_unmapped"
    remote_id = orca_cfg.oauth_remote_accounts.get(dispatch.account_handle)
    if remote_id is None or not orca_mod.is_valid_remote_oauth_account_id(remote_id):
        return None, "remote_oauth_account_unmapped"
    return remote_id, None


_ORIG_SYMS.update(
    {
        name: obj
        for name, obj in list(globals().items())
        if not name.startswith("__") and name not in ("_ORIG_SYMS", "_MISSING", "_ore", "_ore_attr")
    }
)
