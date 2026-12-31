"""Local execution engine for Workro's local lanes (Plan §7, §8, §10, §15.1 W2-2).

Supports operator-declared local lanes (``placement == "local"`` and
``status == "live"``) and derives execution mode from ``node_type``:
  - ``implement`` / ``review``: Orca local worker via ``orca orchestration worker-start``
  - ``diagnose`` / ``host_accept`` / ``replay``: local non-repo task entry

All external commands go through one injectable runner function.
Fail closed on any missing, unknown, malformed, or contradictory input or config.
Never accepts worker artifacts (hands off paths/ids to accept.py).
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
from functools import partial
from typing import Iterator

from workro import host_reservations
from workro.slot_hold import DRIVER_SLOT_ENV
from workro.exec_local_worker import *
from workro.exec_local_report import *

# ---------- Host-Wide Orca Codex Account Select Lock & Pending Binding Guard ----------

_ORCA_OAUTH_SELECT_LOCK_FILENAME = ".orca-oauth-select.lock"
_ORCA_OAUTH_PENDING_FILENAME = ".orca-oauth-pending.json"
_ORCA_OAUTH_SELECT_LOCK_TIMEOUT_S = 30.0
_ORCA_OAUTH_LOCK_POLL_INTERVAL_S = 0.01
_ORCA_OAUTH_CMD_TIMEOUT_S = 30.0
_ORCA_OAUTH_READY_TIMEOUT_S = 30.0
_ORCA_OAUTH_READY_POLL_INTERVAL_S = 0.25
_ORCA_OAUTH_PENDING_MAX_BYTES = 16 * 1024

_ORCA_OAUTH_DISALLOWED_ACCOUNTS: FrozenSet[str] = frozenset({"system", "codex-system-default"})
_ORCA_WORKER_BOUND_STATES: FrozenSet[str] = frozenset({
    "ready", "running", "working", "waiting", "completed", "succeeded", "failed", "stopped", "exited",
})
_ORCA_WORKER_ABSENT_ERROR_CODES: FrozenSet[str] = frozenset({
    "dispatch_not_found", "not_found", "does_not_exist", "unknown_dispatch",
})

_oauth_sleep: Callable[[float], None] = time.sleep
_oauth_monotonic: Callable[[], float] = time.monotonic


def _try_parse_orca_oauth_json_obj(output: str) -> Optional[Dict[str, Any]]:
    """Parse an untrusted Orca response without letting parser failures escape.

    The shared parser normally handles malformed JSON, but deeply nested JSON
    can raise ``RecursionError`` before it returns.  Account rotation and the
    pending binding guard must fail closed in that case.
    """
    try:
        return _try_parse_json_obj(output)
    except (RecursionError, MemoryError, ValueError, TypeError, AttributeError):
        return None


def _check_orca_oauth_config_dir(config_dir: Path, *, tighten_mode: bool = False) -> None:
    """Verify config_dir is a real, non-symlink directory owned by current euid with 0700 mode."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
    dir_fd = os.open(Path(config_dir), flags)
    try:
        st = os.fstat(dir_fd)
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(errno.ENOTDIR, "config_dir is not a directory")
        if st.st_uid != os.geteuid():
            raise OSError(errno.EPERM, "config_dir owner mismatch")
        if stat.S_IMODE(st.st_mode) != 0o700:
            if not tighten_mode:
                raise OSError(errno.EPERM, "config_dir must have mode 0700")
            os.fchmod(dir_fd, 0o700)
            st = os.fstat(dir_fd)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:
                raise OSError(errno.EPERM, "config_dir mode tightening failed")
    finally:
        os.close(dir_fd)


def _is_valid_orca_oauth_account_handle(account_handle: Any) -> bool:
    return (
        _is_canonical_str(account_handle)
        and bool(_HANDLE_RE.match(account_handle))
        and not _contains_sensitive_ledger_value(account_handle)
    )


@contextmanager
def _orca_oauth_select_lock(config_dir: Path, timeout_s: Optional[float] = None) -> Iterator[None]:
    """Acquire exclusive host-wide flock protecting Orca's active Codex account selector."""
    eff_timeout = _ORCA_OAUTH_SELECT_LOCK_TIMEOUT_S if timeout_s is None else float(timeout_s)
    deadline = _oauth_monotonic() + eff_timeout
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    try:
        _check_orca_oauth_config_dir(config_dir, tighten_mode=True)
        fd = os.open(config_dir / _ORCA_OAUTH_SELECT_LOCK_FILENAME, flags, 0o600)
    except OSError:
        raise ExecLocalError("orca_oauth_select_lock_failed", code="orca_oauth_select_lock_failed") from None
    try:
        try:
            st = os.fstat(fd)
        except OSError:
            raise ExecLocalError("orca_oauth_select_lock_failed", code="orca_oauth_select_lock_failed") from None
        if not stat.S_ISREG(st.st_mode):
            raise ExecLocalError("orca_oauth_select_lock_failed", code="orca_oauth_select_lock_failed")
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, InterruptedError):
                remaining = deadline - _oauth_monotonic()
                if remaining <= 0:
                    raise ExecLocalError("orca_oauth_select_lock_failed", code="orca_oauth_select_lock_failed") from None
                _oauth_sleep(min(_ORCA_OAUTH_LOCK_POLL_INTERVAL_S, remaining))
            except OSError:
                raise ExecLocalError("orca_oauth_select_lock_failed", code="orca_oauth_select_lock_failed") from None
        yield
    finally:
        os.close(fd)


def _read_orca_oauth_pending(config_dir: Path) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Read .orca-oauth-pending.json safely (O_NOFOLLOW + regular file + schema check)."""
    try:
        _check_orca_oauth_config_dir(config_dir, tighten_mode=False)
    except OSError:
        return "invalid", None
    pending_path = config_dir / _ORCA_OAUTH_PENDING_FILENAME
    try:
        raw = sys_io.read_regular_nofollow(pending_path, max_bytes=_ORCA_OAUTH_PENDING_MAX_BYTES)
    except FileNotFoundError:
        return "absent", None
    except OSError:
        return "invalid", None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError, MemoryError, TypeError):
        return "invalid", None
    if not isinstance(doc, dict) or "dispatch_id" not in doc:
        return "invalid", None
    dispatch_id = doc.get("dispatch_id")
    if dispatch_id is not None and not _is_valid_dispatch_id(dispatch_id):
        return "invalid", None
    account_handle = doc.get("account_handle")
    if not _is_valid_orca_oauth_account_handle(account_handle):
        return "invalid", None
    reason = doc.get("reason")
    recorded_at = doc.get("recorded_at")
    try:
        if not _is_canonical_str(reason) or not _is_nonneg_num(recorded_at):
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


def _write_orca_oauth_pending(
    config_dir: Path,
    *,
    dispatch_id: Optional[str],
    account_handle: str,
    reason: str,
    recorded_at: float,
) -> None:
    """Atomically write sanitized .orca-oauth-pending.json, refusing symlinks/non-regular files."""
    _check_orca_oauth_config_dir(config_dir, tighten_mode=False)
    pending_path = config_dir / _ORCA_OAUTH_PENDING_FILENAME
    if os.path.lexists(pending_path):
        st = os.lstat(pending_path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise OSError(errno.ELOOP, "pending guard must be a regular file")
    safe_did = dispatch_id if (dispatch_id is not None and _is_valid_dispatch_id(dispatch_id)) else None
    payload = (
        json.dumps(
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
    _atomic_write_bytes(str(pending_path), payload)


def _clear_orca_oauth_pending(config_dir: Path) -> None:
    """Remove .orca-oauth-pending.json if present."""
    _check_orca_oauth_config_dir(config_dir, tighten_mode=False)
    pending_path = config_dir / _ORCA_OAUTH_PENDING_FILENAME
    try:
        os.unlink(pending_path)
    except FileNotFoundError:
        pass


def _query_orca_worker_show(
    runner: RunnerFn,
    orca_cmd: str,
    dispatch_id: str,
    *,
    timeout_s: float,
) -> str:
    """Query `orca orchestration worker-show` and return 'bound', 'absent', 'pending', or 'unconfirmed'.

    The response is untrusted: any unexpected shape or type classifies as
    'unconfirmed' (fail closed) and no exception ever escapes this helper.
    """
    try:
        argv = orca_probe.build_worker_show_argv(orca_cmd, dispatch_id)
        res = _invoke_runner(runner, argv, cwd=None, env=_scrubbed_worker_env(), timeout=timeout_s)
        return _classify_orca_worker_show(res, dispatch_id)
    except Exception:
        return "unconfirmed"


def _classify_orca_worker_show(res: Any, dispatch_id: str) -> str:
    rc = res.returncode
    stdout, stderr = res.stdout, res.stderr
    if type(rc) is not int or not isinstance(stdout, str):
        return "unconfirmed"
    doc = _try_parse_orca_oauth_json_obj(stdout)
    if doc is None and rc != 0 and isinstance(stderr, str) and stderr:
        doc = _try_parse_orca_oauth_json_obj(stderr)
    if not isinstance(doc, dict):
        return "unconfirmed"
    if rc == 0 and doc.get("ok") is True:
        result = doc.get("result")
        if not isinstance(result, dict):
            return "unconfirmed"
        obs_did = result.get("dispatchId")
        if obs_did is not None and (type(obs_did) is not str or obs_did != dispatch_id):
            return "unconfirmed"
        if _server_record(result):
            return "unconfirmed"
        state = result.get("state")
        liveness = result.get("liveness")
        # A present but non-string state/liveness is a malformed response, never a confirmation.
        if (state is not None and type(state) is not str) or (liveness is not None and type(liveness) is not str):
            return "unconfirmed"
        if state in _ORCA_WORKER_BOUND_STATES or liveness == "exited":
            return "bound"
        return "pending"
    if doc.get("ok") is False:
        err = doc.get("error")
        code = err.get("code") if isinstance(err, dict) else None
        if type(code) is str and code in _ORCA_WORKER_ABSENT_ERROR_CODES:
            return "absent"
    return "unconfirmed"


def _wait_for_orca_worker_bound(
    runner: RunnerFn,
    orca_cmd: str,
    dispatch_id: str,
    *,
    timeout_s: float,
) -> bool:
    """Poll `worker-show` inside the host lock until bound/exited or timeout expires."""
    deadline = _oauth_monotonic() + float(timeout_s)
    while True:
        remaining = deadline - _oauth_monotonic()
        if remaining <= 0:
            return False
        status = _query_orca_worker_show(
            runner, orca_cmd, dispatch_id, timeout_s=min(_ORCA_OAUTH_CMD_TIMEOUT_S, remaining),
        )
        if status == "bound":
            return True
        remaining = deadline - _oauth_monotonic()
        if remaining <= 0:
            return False
        _oauth_sleep(min(_ORCA_OAUTH_READY_POLL_INTERVAL_S, remaining))


def _select_managed_orca_oauth_codex_account(
    runner: RunnerFn,
    orca_cmd: str,
    account_handle: str,
    *,
    timeout_s: float,
) -> Tuple[Optional[str], Optional[int]]:
    """Resolve anonymized account_handle against managed Codex accounts and select it via Orca CLI."""
    try:
        list_argv = orca_probe.build_account_list_argv(orca_cmd, agent="codex")
        list_res = _invoke_runner(runner, list_argv, cwd=None, env=_scrubbed_worker_env(), timeout=timeout_s)
    except Exception:
        return "orca_oauth_account_list_failed", None
    if list_res.returncode != 0:
        return "orca_oauth_account_list_failed", list_res.returncode
    list_doc = _try_parse_orca_oauth_json_obj(list_res.stdout)
    list_result = list_doc.get("result") if isinstance(list_doc, dict) and list_doc.get("ok") is True else None
    raw_accounts = list_result.get("accounts") if isinstance(list_result, dict) else None
    if not isinstance(raw_accounts, list):
        return "orca_oauth_account_list_failed", None

    matched_ids: List[str] = []
    seen_raw: set = set()
    for entry in raw_accounts:
        if not isinstance(entry, dict):
            continue
        raw_id = entry.get("id") if type(entry.get("id")) is str else entry.get("accountId")
        if type(raw_id) is not str:
            continue
        stripped = raw_id.strip()
        if not stripped or stripped.lower() in _ORCA_OAUTH_DISALLOWED_ACCOUNTS or stripped in seen_raw:
            continue
        seen_raw.add(stripped)
        if readings._normalize_account_handle(f"orca_oauth/{stripped}") == account_handle:
            matched_ids.append(stripped)

    if not matched_ids:
        return "orca_oauth_account_not_found", None
    if len(matched_ids) > 1:
        return "orca_oauth_account_ambiguous", None
    matched_raw_id = matched_ids[0]

    try:
        select_argv = orca_probe.build_account_select_argv(orca_cmd, agent="codex", account=matched_raw_id)
        select_res = _invoke_runner(runner, select_argv, cwd=None, env=_scrubbed_worker_env(), timeout=timeout_s)
    except Exception:
        return "orca_oauth_select_failed", None
    if select_res.returncode != 0:
        return "orca_oauth_select_failed", select_res.returncode
    select_doc = _try_parse_orca_oauth_json_obj(select_res.stdout)
    select_result = select_doc.get("result") if isinstance(select_doc, dict) and select_doc.get("ok") is True else None
    if not isinstance(select_result, dict):
        return "orca_oauth_select_failed", None
    active_id = select_result.get("activeAccountId")
    if not _is_canonical_str(active_id) or active_id != matched_raw_id:
        return "orca_oauth_select_mismatch", None
    return None, None


def _prepare_orca_oauth_codex_launch(
    config_dir: Path,
    *,
    runner: RunnerFn,
    orca_cmd: str,
    lane_key: Optional[str],
    account_handle: str,
    recorded_at: float,
    timeout_s: float,
) -> Tuple[Optional[str], Optional[int]]:
    """Check pending guard, select managed OAuth account when needed, and write guard (caller holds select lock)."""
    cmd_timeout_s = min(_ORCA_OAUTH_CMD_TIMEOUT_S, float(timeout_s))
    guard_state, pending_doc = _read_orca_oauth_pending(config_dir)
    if guard_state == "invalid":
        return "orca_oauth_binding_unconfirmed", None
    if guard_state == "present":
        assert pending_doc is not None
        pending_did = pending_doc["dispatch_id"]
        if pending_did is None:
            return "orca_oauth_binding_unconfirmed", None
        show_status = _query_orca_worker_show(
            runner, orca_cmd, pending_did, timeout_s=cmd_timeout_s,
        )
        if show_status not in ("bound", "absent"):
            return "orca_oauth_binding_unconfirmed", None
        try:
            _clear_orca_oauth_pending(config_dir)
        except OSError:
            return "orca_oauth_binding_unconfirmed", None

    if lane_key == "oauth":
        if not _is_valid_orca_oauth_account_handle(account_handle):
            return "orca_oauth_account_not_found", None
        sel_err, sel_rc = _select_managed_orca_oauth_codex_account(
            runner, orca_cmd, account_handle, timeout_s=cmd_timeout_s,
        )
        if sel_err is not None:
            return sel_err, sel_rc

    try:
        _write_orca_oauth_pending(
            config_dir,
            dispatch_id=None,
            account_handle=account_handle,
            reason="orca_oauth_launch_in_progress",
            recorded_at=recorded_at,
        )
    except OSError:
        return "orca_oauth_guard_write_failed", None
    return None, None


def _finalize_orca_oauth_codex_launch(
    config_dir: Path,
    *,
    runner: RunnerFn,
    orca_cmd: str,
    status: str,
    submitted: Optional[bool],
    dispatch_id: Optional[str],
    receipt_fields: Optional[Mapping[str, Any]],
    account_handle: str,
    recorded_at: float,
    timeout_s: float,
) -> None:
    """Clear or update .orca-oauth-pending.json according to worker-start outcome (caller holds select lock)."""
    if (
        status in ("before_submit_point", "rejected")
        and submitted is False
        and not dispatch_id
    ):
        try:
            _clear_orca_oauth_pending(config_dir)
        except OSError:
            pass
    elif (
        status == "submitted"
        and dispatch_id
        and _is_valid_dispatch_id(dispatch_id)
    ):
        fast_ready = (
            receipt_fields is not None
            and receipt_fields.get("dispatchId") == dispatch_id
            and receipt_fields.get("state") == "ready"
        )
        confirmed = fast_ready or _wait_for_orca_worker_bound(
            runner,
            orca_cmd,
            dispatch_id,
            timeout_s=min(_ORCA_OAUTH_READY_TIMEOUT_S, float(timeout_s)),
        )
        if confirmed:
            try:
                _clear_orca_oauth_pending(config_dir)
            except OSError:
                pass
        else:
            try:
                _write_orca_oauth_pending(
                    config_dir,
                    dispatch_id=dispatch_id,
                    account_handle=account_handle,
                    reason="orca_oauth_binding_unconfirmed",
                    recorded_at=recorded_at,
                )
            except OSError:
                pass
    else:
        pending_did = dispatch_id if _is_valid_dispatch_id(dispatch_id) else None
        pending_reason = (
            "orca_oauth_worker_unknown_submitted"
            if status == "unknown_submitted"
            else "orca_oauth_binding_unconfirmed"
        )
        try:
            _write_orca_oauth_pending(
                config_dir,
                dispatch_id=pending_did,
                account_handle=account_handle,
                reason=pending_reason,
                recorded_at=recorded_at,
            )
        except OSError:
            pass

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
    target_repo_path: Optional[str] = None

    def _env(repo: Optional[str], prefix: Optional[List[str]], err: Optional[str]):
        return lane_cfg, cfg, repo, prefix, err

    if not is_non_repo:
        assert dispatch.target_repo_key is not None
        target_repo_path = cfg.repos.get(dispatch.target_repo_key)
        if not target_repo_path or not _is_canonical_str(target_repo_path) or not os.path.isabs(target_repo_path):
            return _env(None, None, "target_repo_missing_from_config")
        if not orca_probe.is_valid_repo_selector(cfg.repo_selectors.get(dispatch.target_repo_key)):
            return _env(target_repo_path, None, "missing_repo_selector")
        try:
            _resolve_orca_agent(dispatch, lane_cfg, cfg)
        except ExecLocalError as exc:
            return _env(target_repo_path, None, exc.code)
        entry_prefix = [cfg.orca_cmd, "orchestration", "worker-start"]
    elif not cfg.non_repo_entry or not _is_canonical_str(cfg.non_repo_entry) or not os.path.isabs(cfg.non_repo_entry):
        return _env(None, None, "non_repo_entry_missing_from_config")
    elif not os.path.isfile(cfg.non_repo_entry):
        return _env(None, None, "non_repo_entry_not_found")
    else:
        entry_prefix = [cfg.non_repo_entry]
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
    default_timeout_s = (
        DEFAULT_LOCAL_WORKER_START_TIMEOUT_S
        if dispatch.node_type not in NON_REPO_NODE_TYPES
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
        # The legacy reservation guard can outlive dispatch. The capacity slot stays with its owner.
        guarded_runner = runner or partial(default_runner, pass_fds=(launch_fd,))

        def launch_runner(argv, *, env, **kwargs):
            worker_env = {k: v for k, v in env.items() if k != DRIVER_SLOT_ENV}
            return guarded_runner(argv, env=worker_env, **kwargs)

        if dispatch.node_type not in NON_REPO_NODE_TYPES:
            assert target_repo_path is not None

            worker_start_entered = False

            def _capture_worker_start(argv, **kwargs):
                nonlocal receipt_fields, worker_start_entered
                worker_start_entered = True
                try:
                    reply = _invoke_runner(launch_runner, argv, **kwargs)
                except subprocess.TimeoutExpired as exc:
                    output = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else exc.stdout
                    receipt_fields = orca_probe.parse_receipt_line(output)
                    raise
                receipt_fields = orca_probe.parse_receipt_line(reply.stdout)
                return reply

            def _launch_worker() -> ExecutionResult:
                return _execute_local_orca_worker(
                    dispatch=dispatch, lane_cfg=lane_cfg, cfg=cfg, target_repo_path=target_repo_path, state_dir=effective_state_dir,
                    ledger=ledger, runner=active_runner, launch_runner=_capture_worker_start, saturation=sat, ts=ts,
                    timeout_s=eff_timeout_s, item=item, pre_submit_check=pre_submit_check,
                )

            def _fail_before_submit(reason: str, *, exit_code: Optional[int] = None) -> ExecutionResult:
                return _emit_before_submit(
                    ledger, dispatch, ts, status="before_submit_point", reason=reason,
                    submit_point=lane_cfg.submit_point, readings_state=sat["state"], saturation=sat, exit_code=exit_code,
                )

            resolved_orca_agent = _resolve_orca_agent(dispatch, lane_cfg, cfg)
            if lane_cfg.placement != "local" or resolved_orca_agent != "codex":
                return _launch_worker()

            try:
                lock_cm = _orca_oauth_select_lock(eff_config_dir)
                lock_cm.__enter__()
            except ExecLocalError:
                return _fail_before_submit("orca_oauth_select_lock_failed")
            try:
                prep_err, prep_rc = _prepare_orca_oauth_codex_launch(
                    eff_config_dir,
                    runner=active_runner,
                    orca_cmd=cfg.orca_cmd,
                    lane_key=lane_cfg.key,
                    account_handle=dispatch.account_handle,
                    recorded_at=ts,
                    timeout_s=eff_timeout_s,
                )
                if prep_err is not None:
                    return _fail_before_submit(prep_err, exit_code=prep_rc)

                try:
                    worker_res = _launch_worker()
                except BaseException:
                    if not worker_start_entered:
                        _finalize_orca_oauth_codex_launch(
                            eff_config_dir,
                            runner=active_runner,
                            orca_cmd=cfg.orca_cmd,
                            status="rejected",
                            submitted=False,
                            dispatch_id=None,
                            receipt_fields=None,
                            account_handle=dispatch.account_handle,
                            recorded_at=ts,
                            timeout_s=eff_timeout_s,
                        )
                    raise
                _finalize_orca_oauth_codex_launch(
                    eff_config_dir,
                    runner=active_runner,
                    orca_cmd=cfg.orca_cmd,
                    status=worker_res.status,
                    submitted=worker_res.submitted,
                    dispatch_id=worker_res.dispatch_id,
                    receipt_fields=receipt_fields,
                    account_handle=dispatch.account_handle,
                    recorded_at=ts,
                    timeout_s=eff_timeout_s,
                )
                return worker_res
            finally:
                lock_cm.__exit__(None, None, None)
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

_HEX2_RE = re.compile(r"^[0-9a-f]{2}$")
_HEX38_RE = re.compile(r"^[0-9a-f]{38}$")


def _is_network_remote_url(url: str) -> bool:
    """Return True only for network git remote URLs where local-seed delta fetch saves WAN transfer."""
    if not isinstance(url, str):
        return False
    return url.startswith(("https://", "http://", "ssh://", "git@"))


def _resolve_local_git_dir(repo_path: str) -> Optional[str]:
    """Return the local repository's real .git directory (or bare repo dir) without following symlinks."""
    if not isinstance(repo_path, str) or not repo_path:
        return None
    try:
        st_repo = os.lstat(repo_path)
    except OSError:
        return None
    if not stat.S_ISDIR(st_repo.st_mode):
        return None
    dot_git = os.path.join(repo_path, ".git")
    try:
        st_dot = os.lstat(dot_git)
    except OSError:
        st_dot = None
    if st_dot is not None:
        return dot_git if stat.S_ISDIR(st_dot.st_mode) else None
    head_path = os.path.join(repo_path, "HEAD")
    obj_path = os.path.join(repo_path, "objects")
    try:
        if stat.S_ISREG(os.lstat(head_path).st_mode) and stat.S_ISDIR(os.lstat(obj_path).st_mode):
            return repo_path
    except OSError:
        return None
    return None


def _read_pack_object_count(pack_path: str) -> Optional[int]:
    """Read object count from a regular git v2/v3 packfile header without following symlinks."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(pack_path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        hdr = os.read(fd, 12)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(hdr) != 12 or hdr[:4] != b"PACK":
        return None
    version = int.from_bytes(hdr[4:8], "big")
    if version not in (2, 3):
        return None
    return int.from_bytes(hdr[8:12], "big")


def _local_objects_within_seed_budget(src_git: str) -> bool:
    """Fast pre-seed guard: return False if local .git/objects already exceeds scratch fetch caps."""
    src_objects = os.path.join(src_git, "objects")
    try:
        if not stat.S_ISDIR(os.lstat(src_objects).st_mode):
            return False
        total_bytes = 0
        total_objects = 0
        src_pack_dir = os.path.join(src_objects, "pack")
        if os.path.lexists(src_pack_dir):
            if not stat.S_ISDIR(os.lstat(src_pack_dir).st_mode):
                return False
            for name in os.listdir(src_pack_dir):
                if name.endswith(".promisor"):
                    return False
                if not name.endswith((".pack", ".idx", ".rev")):
                    continue
                p = os.path.join(src_pack_dir, name)
                st = os.lstat(p)
                if not stat.S_ISREG(st.st_mode):
                    return False
                total_bytes += st.st_size
                if name.endswith(".pack"):
                    cnt = _read_pack_object_count(p)
                    if cnt is None:
                        return False
                    total_objects += cnt
                if total_bytes > REVIEW_SCRATCH_MAX_FETCH_BYTES or total_objects > REVIEW_SCRATCH_MAX_FETCH_OBJECTS:
                    return False
        for entry in os.listdir(src_objects):
            if not _HEX2_RE.match(entry):
                continue
            fanout = os.path.join(src_objects, entry)
            if not stat.S_ISDIR(os.lstat(fanout).st_mode):
                return False
            for obj_name in os.listdir(fanout):
                if not _HEX38_RE.match(obj_name):
                    continue
                st = os.lstat(os.path.join(fanout, obj_name))
                if not stat.S_ISREG(st.st_mode):
                    return False
                total_bytes += st.st_size
                total_objects += 1
                if total_bytes > REVIEW_SCRATCH_MAX_FETCH_BYTES or total_objects > REVIEW_SCRATCH_MAX_FETCH_OBJECTS:
                    return False
    except OSError:
        return False
    return True


def _can_seed_from_local_repo(repo_path: str) -> bool:
    """Return True when ``repo_path`` looks like a local git repository suitable for delta-fetch seeding."""
    src_git = _resolve_local_git_dir(repo_path)
    return src_git is not None and _local_objects_within_seed_budget(src_git)


def _resolve_local_git_head(git_dir: str) -> Optional[str]:
    """Resolve ``HEAD`` in ``git_dir`` to a 40-hex commit SHA without spawning git or following symlinks."""
    head_path = os.path.join(git_dir, "HEAD")
    try:
        if not stat.S_ISREG(os.lstat(head_path).st_mode):
            return None
        raw = Path(head_path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if _HEX40_RE.match(raw.lower()):
        return raw.lower()
    if not raw.startswith("ref: "):
        return None
    ref = raw[5:].strip()
    parts = ref.split("/")
    if not ref.startswith("refs/") or any(not p or p in (".", "..") for p in parts):
        return None
    ref_path = os.path.join(git_dir, *parts)
    try:
        if stat.S_ISREG(os.lstat(ref_path).st_mode) and _is_within_dir(os.path.realpath(ref_path), os.path.realpath(git_dir)):
            val = Path(ref_path).read_text(encoding="utf-8").strip().lower()
            return val if _HEX40_RE.match(val) else None
    except (OSError, UnicodeDecodeError):
        pass
    packed = os.path.join(git_dir, "packed-refs")
    try:
        if stat.S_ISREG(os.lstat(packed).st_mode):
            for line in Path(packed).read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith(("#", "^")):
                    continue
                entry = line.split(" ", 1)
                if len(entry) == 2 and entry[1] == ref and _HEX40_RE.match(entry[0].lower()):
                    return entry[0].lower()
    except (OSError, UnicodeDecodeError):
        return None
    return None


def _seed_scratch_objects_from_local(repo_path: str, scratch_repo: str) -> bool:
    """Copy local repo objects (without alternates, hardlinks, symlinks, or refs) to seed delta fetch.

    Writes only ``refs/remotes/workro/target`` pointing at the local repo's ``HEAD`` so the subsequent
    remote ``git fetch`` advertises ``have`` lines and force-updates ``refs/remotes/workro/target`` to
    the exact remote branch tip.
    """
    src_git = _resolve_local_git_dir(repo_path)
    if src_git is None:
        return False
    src_objects = os.path.join(src_git, "objects")
    dst_objects = os.path.join(scratch_repo, ".git", "objects")
    try:
        if not stat.S_ISDIR(os.lstat(src_objects).st_mode):
            return False
        if not stat.S_ISDIR(os.lstat(dst_objects).st_mode):
            return False
    except OSError:
        return False
    # Refuse incomplete object stores (alternates / shallow / promisor partial clones).
    if os.path.lexists(os.path.join(src_objects, "info", "alternates")):
        return False
    if os.path.lexists(os.path.join(src_git, "shallow")):
        return False
    if not _local_objects_within_seed_budget(src_git):
        return False
    head_sha = _resolve_local_git_head(src_git)
    if head_sha is None:
        return False
    src_pack_dir = os.path.join(src_objects, "pack")
    pack_stems: List[str] = []
    try:
        if os.path.lexists(src_pack_dir):
            if not stat.S_ISDIR(os.lstat(src_pack_dir).st_mode):
                return False
            pack_entries = set(os.listdir(src_pack_dir))
            if any(name.endswith(".promisor") for name in pack_entries):
                return False
            for name in sorted(pack_entries):
                if name.endswith(".pack"):
                    stem = name[:-5]
                    if f"{stem}.idx" in pack_entries:
                        pack_stems.append(stem)
        copied_bytes = 0
        copied_objects = 0
        # Copy loose objects before packs so concurrent git gc (which writes packs before pruning loose) cannot lose objects.
        for entry in sorted(os.listdir(src_objects)):
            if not _HEX2_RE.match(entry):
                continue
            src_fanout = os.path.join(src_objects, entry)
            if not stat.S_ISDIR(os.lstat(src_fanout).st_mode):
                return False
            dst_fanout = os.path.join(dst_objects, entry)
            os.makedirs(dst_fanout, mode=0o700, exist_ok=True)
            for obj_name in os.listdir(src_fanout):
                if not _HEX38_RE.match(obj_name):
                    continue
                src_obj = os.path.join(src_fanout, obj_name)
                st_obj = os.lstat(src_obj)
                if not stat.S_ISREG(st_obj.st_mode):
                    return False
                copied_bytes += st_obj.st_size
                copied_objects += 1
                if copied_bytes > REVIEW_SCRATCH_MAX_FETCH_BYTES or copied_objects > REVIEW_SCRATCH_MAX_FETCH_OBJECTS:
                    return False
                shutil.copyfile(src_obj, os.path.join(dst_fanout, obj_name))
        if pack_stems:
            dst_pack_dir = os.path.join(dst_objects, "pack")
            os.makedirs(dst_pack_dir, mode=0o700, exist_ok=True)
            for stem in pack_stems:
                for ext in (".pack", ".idx", ".rev"):
                    src_file = os.path.join(src_pack_dir, stem + ext)
                    if not os.path.lexists(src_file):
                        if ext == ".rev":
                            continue
                        return False
                    st_file = os.lstat(src_file)
                    if not stat.S_ISREG(st_file.st_mode):
                        return False
                    copied_bytes += st_file.st_size
                    if ext == ".pack":
                        pack_cnt = _read_pack_object_count(src_file)
                        if pack_cnt is None:
                            return False
                        copied_objects += pack_cnt
                    if copied_bytes > REVIEW_SCRATCH_MAX_FETCH_BYTES or copied_objects > REVIEW_SCRATCH_MAX_FETCH_OBJECTS:
                        return False
                    shutil.copyfile(src_file, os.path.join(dst_pack_dir, stem + ext))
        if os.path.lexists(os.path.join(dst_objects, "info", "alternates")):
            return False
        ref_dir = os.path.join(scratch_repo, ".git", "refs", "remotes", "workro")
        os.makedirs(ref_dir, mode=0o700, exist_ok=True)
        with open(os.path.join(ref_dir, "target"), "w", encoding="utf-8") as fh:
            fh.write(head_sha + "\n")
    except OSError:
        return False
    return True


def _reset_scratch_repo_dir(scratch_repo: str, scratch_root: str) -> bool:
    """Cleanly recreate an empty private 0700 scratch repo directory inside ``scratch_root``."""
    if os.path.lexists(scratch_repo):
        if not getattr(shutil.rmtree, "avoids_symlink_attacks", False):
            return False
        if _lstat_real_scratch_dir(scratch_repo, scratch_root) is None:
            return False
        try:
            shutil.rmtree(scratch_repo)
        except OSError:
            return False
    try:
        os.mkdir(scratch_repo, 0o700)
    except OSError:
        return False
    return _lstat_real_scratch_dir(scratch_repo, scratch_root, require_private=True) is not None


def _materialize_review_scratch(state_dir: str, cfg: LocalExecConfig, repo_key: str, repo_path: str, branch: str, tip: str, runner: RunnerFn, timeout_s: float, *, for_accept: bool = False, allow_local_seed_for_file_remote: bool = False) -> Tuple[Optional[str], Optional[str], Optional[str]]:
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
    seeded = False
    if (_is_network_remote_url(push_url) or allow_local_seed_for_file_remote) and _can_seed_from_local_repo(repo_path):
        if (deadline - time.monotonic()) > 0:
            if _seed_scratch_objects_from_local(repo_path, scratch_repo):
                seeded = True
            else:
                if not _reset_scratch_repo_dir(scratch_repo, scratch_root):
                    return scratch_root, None, "review_scratch_fetch_failed"
                if (err := _git(["init", "-q", "--template="], local_env)[1]) is not None:
                    return scratch_root, None, err
    fetch_args = ["-c", "protocol.ext.allow=never", "-c", "fetch.unpackLimit=1", *cred_args, "fetch", "-q", "--no-tags", "--no-auto-gc", "--", push_url, f"+refs/heads/{branch}:refs/remotes/workro/target"]

    def _fetch_and_check_limits() -> Optional[str]:
        tok = _FETCH_RLIMIT_FSIZE.set(REVIEW_SCRATCH_MAX_FETCH_BYTES)
        try:
            fetch_res, fetch_err = _git(fetch_args, fetch_env, return_res_on_fail=True)
        finally:
            _FETCH_RLIMIT_FSIZE.reset(tok)
        if fetch_err is not None:
            if fetch_res is not None and _is_fsize_exceeded(fetch_res):
                return "review_scratch_fetch_too_large"
            return fetch_err
        obj_bytes, obj_err = _scratch_objects_bytes(scratch_repo)
        if obj_err is not None or obj_bytes is None:
            return obj_err or "review_scratch_fetch_failed"
        if obj_bytes > REVIEW_SCRATCH_MAX_FETCH_BYTES:
            return "review_scratch_fetch_too_large"
        cnt, err = _git(["count-objects", "-v"], local_env)
        if err is not None or cnt is None:
            return err or "review_scratch_fetch_failed"
        parsed_cnt = _parse_count_objects(cnt.stdout)
        if parsed_cnt is None:
            return "review_scratch_fetch_failed"
        if parsed_cnt[0] > REVIEW_SCRATCH_MAX_FETCH_OBJECTS or parsed_cnt[1] > REVIEW_SCRATCH_MAX_FETCH_BYTES:
            return "review_scratch_fetch_too_large"
        return None

    fetch_limit_err = _fetch_and_check_limits()
    if fetch_limit_err == "review_scratch_fetch_too_large" and seeded:
        # Local-only objects copied into the seed can push the combined store over the
        # fetch caps even when the remote branch is within limits; retry once unseeded.
        if not _reset_scratch_repo_dir(scratch_repo, scratch_root):
            return scratch_root, None, "review_scratch_fetch_failed"
        if (err := _git(["init", "-q", "--template="], local_env)[1]) is not None:
            return scratch_root, None, err
        seeded = False
        fetch_limit_err = _fetch_and_check_limits()
    if fetch_limit_err is not None:
        return scratch_root, None, fetch_limit_err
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


def _resolve_remote_verify_groups(
    accept_pol: Optional[Mapping[str, Any]],
    repo_key: str,
    verify_commands: Sequence[Any],
    explicit_verify_groups: Optional[Sequence[Sequence[Any]]],
) -> Optional[Sequence[Sequence[Any]]]:
    """Resolve trusted verify_groups for guard_remote_snapshot without weakening flat verify_commands."""
    if explicit_verify_groups is not None:
        return explicit_verify_groups
    if accept_pol is None:
        return None
    from workro import accept as _accept
    entry, sel_err, _ = _accept._select_verify_policy_entry(accept_pol, repo_key, allow_missing_repo=True)
    if sel_err is not None or not isinstance(entry, Mapping):
        return None
    raw_groups = entry.get("verify_groups")
    if raw_groups is None:
        return None
    if isinstance(raw_groups, (str, bytes)) or not isinstance(raw_groups, Sequence):
        return raw_groups
    if not raw_groups or any(isinstance(g, (str, bytes)) or not isinstance(g, Sequence) or not g for g in raw_groups):
        return raw_groups
    norm = lambda cmd: list(cmd) if isinstance(cmd, tuple) else cmd
    flattened = [norm(cmd) for grp in raw_groups for cmd in grp]
    if not verify_commands or flattened == [norm(cmd) for cmd in verify_commands]:
        return raw_groups
    return None


def _validate_remote_verify_inputs(
    *,
    base: Optional[str],
    expected_base: Any,
    tip: Optional[str],
    repo_key: str,
    branch: Any,
    allowed_files: Any,
    verify_commands: Any,
    verify_groups: Any,
    timeout_s: Any,
    require_branch: bool = True,
) -> Tuple[Optional[float], Optional[str]]:
    """Validate common inputs for remote verify/accept paths; return ``(overall_timeout_s, err_reason)``."""
    from workro import accept as _accept

    if base is None or _accept._normalize_git_sha(expected_base) != base:
        return None, "base_mismatch"
    if tip is None:
        return None, "invalid_sha"
    if not _accept._is_valid_repo_name(repo_key):
        return None, "invalid_repo"
    if require_branch and not _is_valid_branch_name(branch):
        return None, "invalid_branch"
    if isinstance(allowed_files, (str, bytes)) or not isinstance(allowed_files, Sequence):
        return None, "missing_allowed_files"
    if isinstance(verify_commands, (str, bytes)) or not isinstance(verify_commands, Sequence):
        return None, "verify_command_invalid"
    if verify_groups is not None and (isinstance(verify_groups, (str, bytes)) or not isinstance(verify_groups, Sequence)):
        return None, "verify_command_invalid"
    overall_timeout_s = _accept._finite_float_or_none(timeout_s)
    if overall_timeout_s is None or overall_timeout_s <= 0:
        return None, "invalid_timeout"
    return overall_timeout_s, None


def _load_remote_verify_policy(
    config_dir: Optional[Union[str, Path]],
    repo_key: str,
    verify_commands: Sequence[Any],
    explicit_verify_groups: Optional[Sequence[Sequence[Any]]],
    *,
    high_risk: bool,
) -> Tuple[Optional[Dict[str, Any]], Optional[float], Optional[Sequence[Sequence[Any]]], Optional[str]]:
    """Load accept-policy.json timeout and verify_groups for remote verify/accept paths."""
    from workro import accept as _accept

    eff_config_dir = resolve_config_dir(config_dir)
    verify_timeout_s: Optional[float] = None
    try:
        accept_pol = read_config_object(eff_config_dir / "accept-policy.json")
    except ConfigFileError as exc:
        if exc.kind != "missing":
            return None, None, None, "invalid_timeout"
        accept_pol = None
    if accept_pol is not None:
        verify_timeout_s, to_reason, _ = _accept._extract_verify_timeout_s(accept_pol, expected_repo=repo_key)
        # Below tier high the guard itself refuses a malformed repository entry, as high_risk_paths_invalid.
        if to_reason is not None and (high_risk or to_reason != "missing_repo_policy"):
            return None, None, None, "invalid_timeout"
    effective_verify_groups = _resolve_remote_verify_groups(
        accept_pol, repo_key, verify_commands, explicit_verify_groups
    )
    return accept_pol, verify_timeout_s, effective_verify_groups, None


@contextmanager
def _open_remote_verify_scratch(
    *,
    state_dir: str,
    cfg: LocalExecConfig,
    repo_key: str,
    branch: str,
    tip: str,
    runner: Optional[RunnerFn],
    overall_timeout_s: float,
    deadline: float,
    isolate_tmpdir: bool = False,
) -> Iterator[Tuple[Optional[str], Optional[Dict[str, str]], float, Optional[str]]]:
    """Materialize a remote scratch checkout with isolated HOME (and optional TMPDIR) and always remove it on exit."""
    from workro import accept as _accept

    repo_path = cfg.repos.get(repo_key)
    if not repo_path or not _is_valid_branch_name(branch):
        yield None, None, 0.0, "scratch_unavailable"
        return
    forbidden = tuple(r for r in (repo_path, *cfg.repos.values()) if r)
    scratch_root: Optional[str] = None
    try:
        scratch_root, cwd, err = _materialize_review_scratch(
            state_dir, cfg, repo_key, repo_path, branch, tip,
            runner or default_runner, overall_timeout_s, for_accept=True,
        )
        if err in _accept.GIT_NO_ANSWER_REASONS:
            yield None, None, 0.0, err
            return
        if err is not None or cwd is None or scratch_root is None:
            yield None, None, 0.0, ("tip_mismatch" if err == "review_scratch_tip_mismatch" else "scratch_unavailable")
            return
        verify_home = os.path.join(scratch_root, "verify-home")
        verify_tmp = os.path.join(scratch_root, "verify-tmp") if isolate_tmpdir else None
        try:
            os.mkdir(verify_home, 0o700)
            if verify_tmp is not None:
                os.mkdir(verify_tmp, 0o700)
            fetch_head = os.path.join(cwd, ".git", "FETCH_HEAD")
            if os.path.lexists(fetch_head):
                os.unlink(fetch_head)
        except OSError:
            yield None, None, 0.0, "scratch_unavailable"
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            yield None, None, 0.0, "verify_timeout"
            return
        verify_env = _scratch_isolation_env(scratch_root, verify_home)
        if verify_tmp is not None:
            verify_env = {**verify_env, "TMPDIR": verify_tmp}
        yield cwd, verify_env, remaining, None
    finally:
        if scratch_root is not None:
            _rmtree_scratch(scratch_root, state_dir, forbidden_roots=forbidden)


def accept_remote_writer(
    *,
    state_dir: str,
    config_dir: Optional[Union[str, Path]],
    repo_key: str,
    branch: Any,
    expected_base: Any,
    tip_sha: Any,
    allowed_files: Sequence[str],
    verify_commands: Sequence[Any] = (),
    timeout_s: float,
    ledger: Ledger,
    node: str,
    runner: Optional[RunnerFn] = None,
    now: Optional[float] = None,
    decision_path: Optional[Union[str, Path]] = None,
    ci_check: Optional[Callable[[Any], Any]] = None,
    verify_groups: Optional[Sequence[Sequence[Any]]] = None,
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

    overall_timeout_s, val_err = _validate_remote_verify_inputs(
        base=base, expected_base=expected_base, tip=tip, repo_key=repo_key, branch=branch,
        allowed_files=allowed_files, verify_commands=verify_commands, verify_groups=verify_groups,
        timeout_s=timeout_s, require_branch=True,
    )
    if val_err == "invalid_sha":
        return _done(_accept._remote_decision("invalid_sha", base_sha=base))
    if val_err is not None or overall_timeout_s is None or base is None or tip is None:
        return _no(val_err or "invalid_timeout")
    # Reviews that disagree yield None here and are refused by the review proof under the ledger lock.
    review_diff, _, high_risk = _accept._remote_review_context(ledger, evs, node=node, repo=repo_key, base=base, tip=tip)
    deadline = time.monotonic() + overall_timeout_s
    try:
        cfg = load_local_exec_config(config_dir=config_dir)
    except ExecLocalError:
        return _no("scratch_unavailable")
    accept_pol, verify_timeout_s, effective_verify_groups, pol_err = _load_remote_verify_policy(
        config_dir, repo_key, verify_commands, verify_groups, high_risk=high_risk,
    )
    if pol_err is not None:
        return _no(pol_err)
    with _open_remote_verify_scratch(
        state_dir=state_dir, cfg=cfg, repo_key=repo_key, branch=branch, tip=tip,
        runner=runner, overall_timeout_s=overall_timeout_s, deadline=deadline,
    ) as (cwd, verify_env, remaining, scratch_err):
        if scratch_err is not None or cwd is None or verify_env is None:
            return _no(scratch_err or "scratch_unavailable")
        # The verified review report digest (any risk tier) is compared exactly with the snapshot's own diff.
        res = _accept.guard_remote_snapshot(
            cwd, base_sha=base, tip_sha=tip, allowed_files=allowed_files, verify_commands=verify_commands,
            env=verify_env, timeout_s=remaining, verify_timeout_s=verify_timeout_s, git_cmd=cfg.git_cmd,
            recorded_diff_sha256=review_diff, recorded_by_driver=review_diff is not None,
            git_runner=_adapt_accept_runner(runner) if runner is not None else None,
            high_risk_check=None if high_risk else partial(_accept.high_risk_path_refusal, accept_pol, repo_key),
            verify_groups=effective_verify_groups,
        )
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
