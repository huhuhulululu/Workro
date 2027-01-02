"""Orca worker stop confirmation, dead/released worker-show inspection, and stop identity lookups.

Extracted from ``workro.exec_local_support`` (Card W9-1) with 100% monkeypatch facade parity:
every helper, constant, class, and module lookup resolves through ``_els_attr`` so patches on
``workro.exec_local_support`` (and ``workro.exec_local``) take effect identically.
"""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

from workro import orca_probe
from workro.exec_local_config import load_local_exec_config
from workro.exec_local_model import ExecLocalError, RunnerFn
from workro.exec_local_validate import _is_valid_dispatch_id
from workro.orca_probe import _is_canonical_str

_MISSING = object()
_ORIG_ATTRS: Dict[str, Any] = {}


def _els_attr(name: str) -> Any:
    """Resolve a symbol via workro.exec_local_support (and workro.exec_local) when patched."""
    els = sys.modules.get("workro.exec_local_support")
    orig = _ORIG_ATTRS.get(name, _MISSING)
    if els is not None:
        val = getattr(els, name, _MISSING)
        if val is not _MISSING:
            if orig is _MISSING or val is not orig:
                if (
                    orig is not _MISSING
                    and getattr(val, "__name__", None) == "<lambda>"
                    and getattr(val, "__module__", None) == "workro.exec_local"
                ):
                    el = sys.modules.get("workro.exec_local")
                    if el is not None and getattr(el, name, _MISSING) is orig:
                        local_val = globals().get(name, _MISSING)
                        if local_val is not _MISSING and local_val is not orig:
                            return local_val
                return val
    local_val = globals().get(name, _MISSING)
    if local_val is not _MISSING:
        return local_val
    from workro import exec_local_support as _els
    return getattr(_els, name)


def _get_orca_remote() -> Any:
    els = sys.modules.get("workro.exec_local_support")
    if els is not None:
        patched = getattr(els, "orca_remote", _MISSING)
        if patched is not _MISSING:
            return patched
    from workro import orca_remote
    return orca_remote


_LOCAL_DEAD_TERMINAL_STATES: FrozenSet[str] = frozenset({
    "failed", "stopped", "errored", "dead", "cancelled", "canceled",
})
_STOPPED_WORKER_STATES: FrozenSet[str] = frozenset({
    "stopped", "dead", "failed", "errored", "cancelled", "canceled", "abandoned", "exited", "killed", "terminated",
})
_SETTLED_TERMINAL_WORKER_STATES: FrozenSet[str] = frozenset({
    "succeeded", "completed",
})
_DEAD_WORKER_LIVENESS: FrozenSet[str] = frozenset({
    "exited", "dead", "stopped", "terminated", "not_running",
})
_RECLAIMABLE_TERMINAL_STATES: FrozenSet[str] = frozenset({
    "reclaimable", "released",
})


def _has_released_terminal_state(
    result: Mapping[str, Any],
    worker: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Return True only when at least one terminalState is present and every present value is 'released'."""
    values: List[Any] = []
    if result.get("terminalState") is not None:
        values.append(result.get("terminalState"))
    eff_worker = worker if worker is not None else (
        result.get("worker") if isinstance(result.get("worker"), Mapping) else None
    )
    if eff_worker is not None and eff_worker.get("terminalState") is not None:
        values.append(eff_worker.get("terminalState"))
    projection = result.get("projection")
    resource = projection.get("resource") if isinstance(projection, Mapping) else None
    if isinstance(resource, Mapping) and resource.get("terminalState") is not None:
        values.append(resource.get("terminalState"))
    is_canon = _els_attr("_is_canonical_str")
    released = _els_attr("_RELEASED_TERMINAL_STATE")
    return bool(values) and all(is_canon(v) and v.lower() == released for v in values)


def is_dead_released_worker_show(
    result: Mapping[str, Any],
    *,
    expected_dispatch_id: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Return ``(True, norm_state)`` only when worker-show proves a dead terminal state AND terminalState='released'."""
    if not isinstance(result, Mapping):
        return False, None
    raw_did = _els_attr("_shown_dispatch_id")(result)
    if expected_dispatch_id is not None and raw_did is not None and raw_did != expected_dispatch_id:
        return False, None
    raw_stage = _els_attr("_shown_field")(result, "stage")
    if isinstance(raw_stage, str) and raw_stage.strip().lower() == "server_record":
        return False, None
    worker = result.get("worker") if isinstance(result.get("worker"), Mapping) else None
    if result.get("waitingOnHuman") is True or (worker is not None and worker.get("waitingOnHuman") is True):
        return False, None
    is_canon = _els_attr("_is_canonical_str")
    dead_liveness = _els_attr("_DEAD_WORKER_LIVENESS")
    seen_liveness: Optional[str] = None
    for block in (result, worker):
        if not isinstance(block, Mapping) or block.get("liveness") is None:
            continue
        raw_lv = block["liveness"]
        if not is_canon(raw_lv):
            return False, None
        lv = raw_lv.lower()
        if lv not in dead_liveness and lv != "unverifiable":
            return False, None
        if seen_liveness is not None and lv != seen_liveness:
            return False, None
        seen_liveness = lv
    top_state = result.get("state")
    nested_state = worker.get("state") if worker is not None else None
    states = [s for s in (top_state, nested_state) if s is not None]
    if not states or not all(is_canon(s) for s in states):
        return False, None
    norm_states = {s.lower() for s in states}
    if len(norm_states) != 1:
        return False, None
    norm_state = next(iter(norm_states))
    if norm_state not in _els_attr("_LOCAL_DEAD_TERMINAL_STATES"):
        return False, None
    if not _els_attr("_has_released_terminal_state")(result, worker):
        return False, None
    return True, norm_state


def _resolve_orca_worker_show_argv(
    submit_event: Mapping[str, Any],
    *,
    resolved_placement: Optional[str] = None,
    config_dir: Optional[Union[str, Path]] = None,
) -> Optional[List[str]]:
    """Build ``orca orchestration worker-show`` argv for a local or remote-a Orca submit, else None."""
    dispatch_id = submit_event.get("sample_ref")
    if not _els_attr("_is_valid_dispatch_id")(dispatch_id):
        return None
    orca_remote = _get_orca_remote()

    if orca_remote.is_orca_submit_event(submit_event):
        orca_cfg, orca_err = orca_remote.load_orca_remote_config(config_dir=config_dir, check_exec=False)
        if orca_err or orca_cfg is None or not orca_cfg.enabled:
            return None
        recorded_env, _ = orca_remote.parse_environment_binding(submit_event.get("reason"))
        eff_cfg = (
            _els_attr("replace")(orca_cfg, environment=recorded_env)
            if (recorded_env and recorded_env != orca_cfg.environment)
            else orca_cfg
        )
        try:
            return orca_remote.build_worker_show_argv(eff_cfg, dispatch_id)
        except ValueError:
            return None

    if submit_event.get("placement") == "local_non_repo" or resolved_placement not in (None, "local"):
        return None
    try:
        orca_cmd = _els_attr("load_local_exec_config")(config_dir=config_dir).orca_cmd
    except _els_attr("ExecLocalError"):
        orca_cmd = (_els_attr("os").environ.get("ORCA_CLI_COMMAND") or "").strip() or "orca"
    return [
        orca_cmd,
        "orchestration",
        "worker-show",
        "--environment",
        _els_attr("orca_probe").LOCAL_ENVIRONMENT,
        "--dispatch",
        dispatch_id,
        "--json",
    ]


def _is_settled_terminal_worker(
    result: Mapping[str, Any],
    worker: Optional[Mapping[str, Any]],
    norm_state: str,
    liveness: Optional[str],
) -> bool:
    """Return True when a settled succeeded/completed worker has non-live liveness or reclaimable/released terminal state."""
    if norm_state not in _els_attr("_SETTLED_TERMINAL_WORKER_STATES"):
        return False
    if worker is not None and worker.get("waitingOnHuman") is True:
        return False
    is_canon = _els_attr("_is_canonical_str")
    raw_stage = result.get("stage")
    if raw_stage is None and worker is not None:
        raw_stage = worker.get("stage")
    if not (is_canon(raw_stage) and raw_stage.lower() == "settled"):
        return False
    if liveness != "live":
        return True
    raw_terminal = result.get("terminalState")
    if raw_terminal is None and worker is not None:
        raw_terminal = worker.get("terminalState")
    return is_canon(raw_terminal) and raw_terminal.lower() in _els_attr("_RECLAIMABLE_TERMINAL_STATES")


def verify_orca_worker_stopped(
    submit_event: Mapping[str, Any],
    *,
    resolved_placement: Optional[str] = None,
    runner: Optional[RunnerFn] = None,
    config_dir: Optional[Union[str, Path]] = None,
    timeout_s: float = 15.0,
) -> Tuple[bool, str]:
    """Return ``(True, state)`` only when Orca positively confirms the worker is stopped, dead, or settled."""
    stopped, detail, _ = _els_attr("_read_orca_worker_stopped")(
        submit_event, resolved_placement=resolved_placement, runner=runner, config_dir=config_dir, timeout_s=timeout_s,
    )
    return stopped, detail


def _read_orca_worker_stopped(
    submit_event: Mapping[str, Any],
    *,
    resolved_placement: Optional[str] = None,
    runner: Optional[RunnerFn] = None,
    config_dir: Optional[Union[str, Path]] = None,
    timeout_s: float = 15.0,
) -> Tuple[bool, str, Optional[Mapping[str, Any]]]:
    """Run check (a): the dispatch's own ``worker-show``. Also return its result for the later checks."""
    dispatch_id = submit_event.get("sample_ref")
    argv = _els_attr("_resolve_orca_worker_show_argv")(
        submit_event, resolved_placement=resolved_placement, config_dir=config_dir,
    )
    if argv is None or not isinstance(dispatch_id, str):
        return False, "worker_status_unreadable", None
    active_runner = runner or _els_attr("default_runner")
    try:
        res = _els_attr("_invoke_runner")(
            active_runner, argv, cwd=None, env=_els_attr("_scrubbed_worker_env")(), timeout=timeout_s,
        )
    except Exception:
        return False, "worker_status_unreadable", None
    if res.returncode != 0:
        return False, "worker_status_unreadable", None
    doc = _els_attr("_try_parse_json_obj")(res.stdout)
    if doc is None or doc.get("ok") is not True:
        return False, "worker_status_unreadable", None
    result = doc.get("result")
    if not isinstance(result, dict):
        return False, "worker_status_unreadable", None
    raw_did = result.get("dispatchId")
    if raw_did is None and isinstance(result.get("dispatch"), Mapping):
        raw_did = result["dispatch"].get("id")
    if raw_did is None and isinstance(result.get("worker"), Mapping):
        raw_did = result["worker"].get("dispatchId")
    if raw_did != dispatch_id:
        return False, "worker_status_dispatch_id_mismatch", result
    stage = result.get("stage")
    if isinstance(stage, str) and stage.strip().lower() == "server_record":
        return False, "worker_status_unverified", result
    if result.get("waitingOnHuman") is True:
        return False, "worker_still_live", result
    is_canon = _els_attr("_is_canonical_str")
    worker = result.get("worker") if isinstance(result.get("worker"), Mapping) else None
    raw_liveness = result.get("liveness")
    if raw_liveness is None and worker is not None:
        raw_liveness = worker.get("liveness")
    liveness: Optional[str] = None
    if raw_liveness is not None:
        if not is_canon(raw_liveness):
            return False, "worker_status_unreadable", result
        liveness = raw_liveness.lower()
    raw_state = result.get("state")
    if raw_state is None and worker is not None:
        raw_state = worker.get("state")
    stopped_states = _els_attr("_STOPPED_WORKER_STATES")
    is_settled = _els_attr("_is_settled_terminal_worker")
    if liveness is not None and liveness not in _els_attr("_DEAD_WORKER_LIVENESS"):
        if is_canon(raw_state):
            norm_state = raw_state.lower()
            if is_settled(result, worker, norm_state, liveness):
                return True, norm_state, result
            if (
                liveness == "unverifiable"
                and norm_state in stopped_states
                and not (worker is not None and worker.get("waitingOnHuman") is True)
                and _els_attr("_has_released_terminal_state")(result, worker)
            ):
                return True, norm_state, result
        return False, "worker_still_live", result
    if raw_state is not None:
        if not is_canon(raw_state):
            return False, "worker_status_unreadable", result
        norm_state = raw_state.lower()
        if norm_state in stopped_states:
            return True, norm_state, result
        if is_settled(result, worker, norm_state, liveness):
            return True, norm_state, result
        return False, "worker_still_live", result
    if liveness is not None:
        return True, liveness, result
    return False, "worker_status_unreadable", result


# ---------- Confirmed operator stop (workro stop, release --verify-stopped) ----------

_TERMINAL_TASK_STATUSES: FrozenSet[str] = frozenset({"completed", "failed", "cancelled", "canceled", "stopped"})
_RELEASED_TERMINAL_STATE = "released"
_WORKER_LIST_READS = 2
_WORKER_LIST_MAX_PAGES = 100
_WORKER_LIST_DEADLINE_SECONDS = 60.0
_WORKER_LIST_PAGE_LIMIT_EXCEEDED = "orca_worker_list_page_limit_exceeded"
_WORKER_LIST_DEADLINE_EXCEEDED = "orca_worker_list_deadline_exceeded"
_IDENTITY_LOOKUP_LIMIT = 400
_IDENTITY_LOOKUP_SECONDS = 90.0
_IDENTITY_BUDGET_EXCEEDED = "orca_worker_list_identity_lookup_budget_exceeded"
_IDENTITY_MISSING = "orca_worker_list_identity_missing"

STOP_CONFIRMED = "confirmed"
STOP_WORKER_LIVE = "worker_live"
STOP_UNCONFIRMED = "unconfirmed"


def _orca_stop_target(
    submit_event: Mapping[str, Any],
    *,
    resolved_placement: Optional[str],
    config_dir: Optional[Union[str, Path]],
) -> Tuple[Optional[str], Optional[str], bool, float]:
    """Return ``(command, environment, remote, timeout_s)`` for the dispatch's Orca, or ``(None, None, ...)``."""
    orca_remote = _get_orca_remote()

    if orca_remote.is_orca_submit_event(submit_event):
        orca_cfg, orca_err = orca_remote.load_orca_remote_config(config_dir=config_dir, check_exec=False)
        if orca_err or orca_cfg is None or not orca_cfg.enabled:
            return None, None, True, 15.0
        recorded_env, _ = orca_remote.parse_environment_binding(submit_event.get("reason"))
        return orca_cfg.command, recorded_env or orca_cfg.environment, True, float(orca_cfg.timeouts.release_s)
    if submit_event.get("placement") == "local_non_repo" or resolved_placement not in (None, "local"):
        return None, None, False, 15.0
    try:
        orca_cmd = _els_attr("load_local_exec_config")(config_dir=config_dir).orca_cmd
    except _els_attr("ExecLocalError"):
        orca_cmd = (_els_attr("os").environ.get("ORCA_CLI_COMMAND") or "").strip() or "orca"
    return orca_cmd, _els_attr("orca_probe").LOCAL_ENVIRONMENT, False, 15.0


def _orca_json_call(runner: RunnerFn, argv: Sequence[str], *, env: Mapping[str, str], timeout_s: float) -> Optional[Dict[str, Any]]:
    """Run one Orca call; return its parsed document only on exit 0 with ``ok`` true."""
    try:
        res = _els_attr("_invoke_runner")(runner, argv, cwd=None, env=env, timeout=timeout_s)
    except Exception:
        return None
    if res.returncode != 0:
        return None
    doc = _els_attr("_try_parse_json_obj")(res.stdout)
    if doc is None or doc.get("ok") is not True:
        return None
    return doc


def _canon(raw: Any) -> Optional[str]:
    return raw if _els_attr("_is_canonical_str")(raw) else None


def _terminal_handle(raw: Any) -> Optional[str]:
    if isinstance(raw, Mapping):
        raw = raw.get("handle")
    return _els_attr("_canon")(raw)


def _row_worktree_id(row: Mapping[str, Any]) -> Optional[str]:
    resource = row.get("resource")
    return _els_attr("_canon")(resource.get("worktreeId")) if isinstance(resource, Mapping) else None


def _row_handles(row: Mapping[str, Any]) -> List[str]:
    canon = _els_attr("_canon")
    terminal_handle = _els_attr("_terminal_handle")
    return [h for h in (canon(row.get("agentTerminalHandle")), terminal_handle(row.get("terminal"))) if h is not None]


def _task_rows(result: Any) -> Optional[List[Any]]:
    if isinstance(result, list):
        return result
    if isinstance(result, Mapping) and isinstance(result.get("tasks"), list):
        return result["tasks"]
    return None


_STOP_ORCA_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def _is_valid_orca_id(raw: Any) -> bool:
    """Validate an Orca task or run id read back from Orca before it goes on an argv."""
    return isinstance(raw, str) and bool(_els_attr("_STOP_ORCA_ID_RE").fullmatch(raw)) and ".." not in raw


def _require_orca_ids(**ids: Any) -> None:
    is_valid = _els_attr("_is_valid_orca_id")
    for name, val in ids.items():
        if not is_valid(val):
            raise ValueError(f"invalid {name}")


def _stop_check_origin_worker_show_argv(command: str, dispatch_id: str) -> List[str]:
    """``worker-show`` on the caller's side (no ``--environment``): reads the origin taskId and runId."""
    orca_remote = _get_orca_remote()

    if not orca_remote._is_valid_token(dispatch_id):
        raise ValueError("invalid dispatch_id")
    return orca_remote._assert_safe_argv([command, "orchestration", "worker-show", "--dispatch", dispatch_id, "--json"])


def _stop_check_task_update_argv(command: str, task_id: str, run_id: str, *, status: str = "failed") -> List[str]:
    """``task-update`` on the caller's side (no ``--environment``)."""
    orca_remote = _get_orca_remote()

    _els_attr("_require_orca_ids")(task_id=task_id, run_id=run_id, status=status)
    return orca_remote._assert_safe_argv([
        command, "orchestration", "task-update", "--id", task_id, "--status", status, "--run", run_id, "--json",
    ])


def _stop_check_task_list_argv(command: str, run_id: str) -> List[str]:
    """``task-list`` on the caller's side (no ``--environment``)."""
    orca_remote = _get_orca_remote()

    _els_attr("_require_orca_ids")(run_id=run_id)
    return orca_remote._assert_safe_argv([command, "orchestration", "task-list", "--run", run_id, "--json"])


def _stop_check_environment(environment: str) -> str:
    orca_remote = _get_orca_remote()

    if environment == _els_attr("orca_probe").LOCAL_ENVIRONMENT:
        env_val, env_err = environment, None
    else:
        env_val, env_err = orca_remote.validate_environment(environment)
    if env_err or env_val is None:
        raise ValueError(env_err or "invalid_orca_environment")
    return env_val


def _stop_check_destination_worker_show_argv(command: str, environment: str, dispatch_id: str) -> List[str]:
    """``worker-show --full`` in the dispatch's environment: reads the destination runId and resource."""
    orca_remote = _get_orca_remote()

    env_val = _els_attr("_stop_check_environment")(environment)
    if not orca_remote.is_valid_dispatch_id(dispatch_id):
        raise ValueError("invalid dispatch_id")
    return orca_remote._assert_safe_argv([
        command, "orchestration", "worker-show", "--environment", env_val, "--dispatch", dispatch_id, "--json", "--full",
    ])


def _stop_check_worker_list_argv(command: str, environment: str, run_id: str, *, cursor: Optional[str] = None) -> List[str]:
    """``worker-list --full`` for one run in the dispatch's environment, one page at a time."""
    orca_remote = _get_orca_remote()

    env_val = _els_attr("_stop_check_environment")(environment)
    _els_attr("_require_orca_ids")(run_id=run_id)
    argv = [command, "orchestration", "worker-list", "--environment", env_val, "--run", run_id, "--json", "--full"]
    if cursor is not None:
        if not orca_remote._is_valid_token(cursor):
            raise ValueError("invalid cursor")
        argv.extend(("--cursor", cursor))
    return orca_remote._assert_safe_argv(argv)


_BAD_PAGE = object()


def _worker_list_next_cursor(result: Mapping[str, Any]) -> Tuple[Any, bool]:
    """Return ``(next_cursor, has_more)`` from either page shape, or ``(_BAD_PAGE, True)``.

    The concise form carries ``result.nextCursor``; the ``--full`` form carries ``result.page.nextCursor``
    and ``result.page.hasMore``. Both shapes are read; a disagreement or an unreadable page block fails.
    """
    bad_page = _els_attr("_BAD_PAGE")
    cursors = []
    more = False
    raw_top = result.get("nextCursor")
    if raw_top not in (None, ""):
        cursors.append(raw_top)
    if "hasMore" in result:
        if not isinstance(result["hasMore"], bool):
            return bad_page, True
        more = more or result["hasMore"]
    page = result.get("page")
    if page is not None:
        if not isinstance(page, Mapping):
            return bad_page, True
        raw_page = page.get("nextCursor")
        if raw_page not in (None, ""):
            cursors.append(raw_page)
        if "hasMore" in page:
            if not isinstance(page["hasMore"], bool):
                return bad_page, True
            more = more or page["hasMore"]
    if not cursors:
        return None, more
    if any(c != cursors[0] for c in cursors) or not _els_attr("_is_canonical_str")(cursors[0]):
        return bad_page, True
    return cursors[0], True


def _read_worker_list(
    runner: RunnerFn,
    command: str,
    environment: str,
    run_id: str,
    *,
    timeout_s: float,
    max_pages: Optional[int] = None,
    deadline_s: Optional[float] = None,
    error_out: Optional[List[str]] = None,
) -> Optional[List[Mapping[str, Any]]]:
    """One complete ``worker-list`` read: every page until no next cursor, else None."""
    def _fail(reason: Optional[str] = None) -> None:
        if error_out is not None and reason is not None:
            error_out.append(reason)
        return None

    rows: List[Mapping[str, Any]] = []
    cursor: Optional[str] = None
    seen_cursors: set = set()
    bad_page = _els_attr("_BAD_PAGE")
    is_canon = _els_attr("_is_canonical_str")
    time_mod = _els_attr("time")
    page_limit = _els_attr("_WORKER_LIST_MAX_PAGES") if max_pages is None else max_pages
    total_deadline_s = _els_attr("_WORKER_LIST_DEADLINE_SECONDS") if deadline_s is None else deadline_s
    if not isinstance(page_limit, int) or isinstance(page_limit, bool) or page_limit < 1:
        return _fail(_els_attr("_WORKER_LIST_PAGE_LIMIT_EXCEEDED"))
    if isinstance(total_deadline_s, bool) or not isinstance(total_deadline_s, (int, float)) or total_deadline_s <= 0:
        return _fail(_els_attr("_WORKER_LIST_DEADLINE_EXCEEDED"))
    deadline = time_mod.monotonic() + float(total_deadline_s)
    pages = 0
    while True:
        if pages >= page_limit:
            return _fail(_els_attr("_WORKER_LIST_PAGE_LIMIT_EXCEEDED"))
        remaining = deadline - time_mod.monotonic()
        if remaining <= 0:
            return _fail(_els_attr("_WORKER_LIST_DEADLINE_EXCEEDED"))
        try:
            argv = _els_attr("_stop_check_worker_list_argv")(command, environment, run_id, cursor=cursor)
        except ValueError:
            return _fail()
        doc = _els_attr("_orca_json_call")(
            runner, argv, env=_els_attr("_scrubbed_worker_env")(), timeout_s=min(timeout_s, remaining),
        )
        pages += 1
        if time_mod.monotonic() >= deadline:
            return _fail(_els_attr("_WORKER_LIST_DEADLINE_EXCEEDED"))
        if doc is None:
            return _fail()
        result = doc.get("result")
        if not isinstance(result, Mapping) or not isinstance(result.get("workers"), list):
            return _fail()
        if not all(isinstance(row, Mapping) for row in result["workers"]):
            return _fail()
        rows.extend(result["workers"])
        nxt, more = _els_attr("_worker_list_next_cursor")(result)
        if nxt is bad_page:
            return _fail()
        if nxt is None:
            # hasMore without a cursor means pages remain that cannot be read: not a complete read.
            return _fail() if more else rows
        if not is_canon(nxt) or nxt in seen_cursors:
            return _fail()
        seen_cursors.add(nxt)
        cursor = nxt


_UNCONFIRMED_SHOW_REASONS: Dict[str, str] = {
    "worker_status_unreadable": "orca_worker_show_failed",
    "worker_status_dispatch_id_mismatch": "orca_worker_show_dispatch_mismatch",
    "worker_status_unverified": "orca_worker_show_unverified",
}


def _shown_dispatch_id(result: Mapping[str, Any]) -> Any:
    raw = result.get("dispatchId")
    if raw is None and isinstance(result.get("dispatch"), Mapping):
        raw = result["dispatch"].get("id")
    if raw is None and isinstance(result.get("worker"), Mapping):
        raw = result["worker"].get("dispatchId")
    return raw


def _shown_field(result: Mapping[str, Any], name: str) -> Any:
    """Read a field from a worker-show result, at the top level or under ``dispatch`` / ``worker``."""
    raw = result.get(name)
    for nested in ("dispatch", "worker"):
        if raw is None and isinstance(result.get(nested), Mapping):
            raw = result[nested].get(name)
    return raw


def _shown_worktree_ids(result: Mapping[str, Any]) -> List[str]:
    canon = _els_attr("_canon")
    found: List[str] = []
    projection = result.get("projection")
    for block in (
        result.get("terminalResource"),
        result.get("resource"),
        projection.get("resource") if isinstance(projection, Mapping) else None,
    ):
        if isinstance(block, Mapping) and canon(block.get("worktreeId")) is not None:
            found.append(block["worktreeId"])
    return found


def _shown_resource_states(result: Mapping[str, Any]) -> List[Any]:
    projection = result.get("projection")
    resource = projection.get("resource") if isinstance(projection, Mapping) else None
    if isinstance(resource, Mapping) and resource.get("terminalState") is not None:
        return [resource.get("terminalState")]
    return []


def _identity_marker(block: Mapping[str, Any], *markers: str) -> bool:
    return any(isinstance(value, str) and value.strip().lower() in markers
               for value in (block.get("stage"), block.get("source"), block.get("status")))


def _identity_result(doc: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """Reject partial or cached observations even if a nested block contains a complete identity."""
    result = doc.get("result")
    if not isinstance(result, Mapping):
        return None
    # Include the terminal and resource blocks from which _shown_identity takes evidence.
    blocks = [doc, doc.get("meta"), result.get("meta"), result.get("server"), result.get("observation")]
    for parent in (result, result.get("dispatch"), result.get("worker")):
        if not isinstance(parent, Mapping):
            continue
        blocks.extend((parent, parent.get("terminal"), parent.get("terminalResource"), parent.get("resource")))
        projection = parent.get("projection")
        if isinstance(projection, Mapping):
            blocks.extend((projection, projection.get("resource")))

    flags = ("cached", "isCached", "fromCache", "cacheHit", "partial", "isPartial")
    id_marker = _els_attr("_identity_marker")
    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        if any(block.get(key) for key in flags) or id_marker(block, "cached", "cache", "partial"):
            return None
        if id_marker(block, "server_record") and block is not result and block is not result.get("worker"):
            return None
    return result


def _server_record(result: Mapping[str, Any]) -> bool:
    id_marker = _els_attr("_identity_marker")
    worker = result.get("worker")
    return id_marker(result, "server_record") or (
        isinstance(worker, Mapping) and id_marker(worker, "server_record")
    )


def _dispatch_field(result: Mapping[str, Any], name: str) -> Optional[str]:
    """Require the full dispatch and concise forms to agree when both are present."""
    dispatch = result.get("dispatch")
    nested = "id" if name == "dispatchId" else name
    value = result.get(name)
    if isinstance(dispatch, Mapping) and nested in dispatch:
        if name in result and value != dispatch[nested]:
            return None
        value = dispatch[nested]
    worker = result.get("worker")
    if name != "runId" and isinstance(worker, Mapping) and worker.get(name) not in (None, value):
        return None
    return _els_attr("_canon")(value)


def _consistent_with_unmaterialized(record: Mapping[str, Any], dispatch_id: str, stage: Optional[str],
                                    task_id: Optional[str], *, concise: bool = False) -> bool:
    """Check every reported resource and activity against a worker that never started."""
    projection = record.get("projection")
    blocks = [record]
    while blocks:
        block = blocks.pop()
        if isinstance(block, Mapping):
            if concise and (block is record or block is record.get("worker")) and block.get("state", "failed") != "failed":
                return False
            if (block.get("dispatchId", dispatch_id) != dispatch_id or block.get("worktreeId") is not None
                    or block.get("taskId", task_id) != task_id or block.get("terminalState") is not None
                    or block.get("terminalHandle") is not None or block.get("agentTerminalHandle") is not None
                    or block.get("terminal") is not None):
                return False
            resource = block.get("resource")
            if resource is not None and (not isinstance(resource, Mapping) or resource.get("state") != "absent"
                                         or resource.get("reason") != "not_materialized"):
                return False
            if "observation" in block:
                observation = block["observation"]
                if (not isinstance(observation, Mapping) or observation.get("status") != "unattached"
                        or observation.get("exactWorker", False) is not False):
                    return False
            nested_projection = block.get("projection")
            if isinstance(nested_projection, Mapping):
                stages = nested_projection.get("stage", {})
                if (not isinstance(stages, Mapping) or stages.get("activity", "unknown") != "unknown"
                        or stages.get("worker", "failed") != "failed" or stages.get("dispatch", "failed") != "failed"
                        or nested_projection.get("outcome", "failed") != "failed"):
                    return False
            waiting = block.get("waitingOnHuman", False)
            if waiting is not False and waiting != "unknown":
                return False
            if "liveness" in block:
                value = block["liveness"]
                if block is projection:
                    if not isinstance(value, Mapping):
                        return False
                    missing = stage == "worktree_create" and value == {"verdict": "unverifiable", "reason": "missing_status"}
                    if not missing and value.get("verdict") not in ("dead", "exited"):
                        return False
                elif value not in ("dead", "exited") and not (concise and value == "unverifiable"):
                    return False
            blocks.extend(block.values())
        elif isinstance(block, list):
            blocks.extend(block)
    return True


def _unmaterialized_row(row: Mapping[str, Any], dispatch_id: str, stage: str, task_id: str) -> bool:
    return (row.get("workerState", "failed") == "failed" and row.get("dispatchStatus", "failed") == "failed"
            and _els_attr("_consistent_with_unmaterialized")(row, dispatch_id, stage, task_id))


def _unmaterialized_task(result: Mapping[str, Any], dispatch_id: str) -> Optional[str]:
    """Return the task only for a verified full show of a dispatch that never acquired a worker."""
    dispatch, worker, projection = (result.get(key) for key in ("dispatch", "worker", "projection"))
    if not all(isinstance(block, Mapping) for block in (dispatch, worker, projection)) or _els_attr("_server_record")(result):
        return None
    resource = projection.get("resource")
    if (dispatch.get("id") != dispatch_id or worker.get("dispatchId") != dispatch_id
            or projection.get("dispatchId") != dispatch_id or dispatch.get("status") != "failed"
            or worker.get("state") != "failed" or worker.get("stage") not in ("worktree_create", "released")
            or worker.get("effects") != [] or worker.get("residualResources") != []
            or not isinstance(resource, Mapping)):
        return None
    for block, keys in ((dispatch, ("assigneeHandle", "assigneePaneKey", "processIncarnation")),
                        (worker, ("agentTerminalHandle", "worktreeId")), (result, ("terminal", "terminalResource"))):
        if any(key not in block or block[key] is not None for key in keys):
            return None
    task = _els_attr("_dispatch_field")(result, "taskId")
    if task is None or result.get("state", "failed") != "failed" or not _els_attr("_consistent_with_unmaterialized")(
            result, dispatch_id, worker["stage"], task):
        return None
    return task


_StopIdentity = Tuple[str, str, str]
_ResolvedStopIdentity = Tuple[str, Optional[str], Optional[str]]
# Direct identities are triples. A routed entry keeps its origin binding even after verification.
_StopCacheEntry = Union[_StopIdentity, Dict[str, str]]
_StopIdentityCache = Dict[str, Dict[str, _StopCacheEntry]]


def _shown_identity(result: Mapping[str, Any], dispatch_id: str) -> Optional[_StopIdentity]:
    """Extract only a verified dispatch's immutable task, terminal handle and worktree."""
    if _els_attr("_server_record")(result) or _els_attr("_shown_dispatch_id")(result) != dispatch_id:
        return None
    blocks = [result]
    for key in ("dispatch", "worker"):
        if isinstance(result.get(key), Mapping):
            blocks.append(result[key])
    if any(block.get("dispatchId") not in (None, dispatch_id) for block in blocks):
        return None
    dispatch = result.get("dispatch")
    if isinstance(dispatch, Mapping) and dispatch.get("id") not in (None, dispatch_id):
        return None
    canon = _els_attr("_canon")
    row_handles = _els_attr("_row_handles")
    shown_worktree_ids = _els_attr("_shown_worktree_ids")
    tasks = {block["taskId"] for block in blocks if canon(block.get("taskId")) is not None}
    handles = {handle for block in blocks for handle in row_handles(block)}
    worktrees = {wt for block in blocks for wt in shown_worktree_ids(block)}
    worktrees.update(block["worktreeId"] for block in blocks if canon(block.get("worktreeId")) is not None)
    if len(tasks) != 1 or len(handles) != 1 or len(worktrees) != 1:
        return None
    return tasks.pop(), handles.pop(), worktrees.pop()


def _origin_entry(result: Mapping[str, Any], dispatch_id: str, environment: str) -> Optional[_StopCacheEntry]:
    """A server record can bind a dispatch to another environment, but cannot prove its resources."""
    orca_remote = _get_orca_remote()

    if not _els_attr("_server_record")(result):
        return _els_attr("_shown_identity")(result, dispatch_id)
    dispatch_field = _els_attr("_dispatch_field")
    server = result.get("server")
    if not isinstance(server, Mapping) or dispatch_field(result, "dispatchId") != dispatch_id:
        return None
    destination, _ = orca_remote.validate_environment(server.get("environmentId"))
    task_id = dispatch_field(result, "taskId")
    run_id = dispatch_field(result, "runId")
    if destination is None or destination == environment or task_id is None or run_id is None:
        return None
    return {"taskId": task_id, "runId": run_id, "environmentId": destination}


def _load_stop_identities(path: Optional[Path]) -> _StopIdentityCache:
    """Take malformed cache entries as misses so they require a fresh worker-show."""
    orca_remote = _get_orca_remote()

    try:
        if path is None or not _els_attr("stat").S_ISREG(path.lstat().st_mode):
            return {}
        cached = _els_attr("json").loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(cached, dict):
        return {}
    is_canon = _els_attr("_is_canonical_str")
    identities: _StopIdentityCache = {}
    binding_fields = {"environmentId", "runId", "taskId"}
    identity_fields = binding_fields | {"handle", "worktreeId"}
    for environment, entries in cached.items():
        # The old dispatch-only file has lists here, with no evidence of a source environment.
        if not isinstance(entries, dict):
            continue
        for did, entry in entries.items():
            if not orca_remote.is_valid_dispatch_id(did):
                continue
            if isinstance(entry, list) and len(entry) == 3 and all(is_canon(v) for v in entry):
                identities.setdefault(environment, {})[did] = (entry[0], entry[1], entry[2])
            elif isinstance(entry, dict) and set(entry) in (binding_fields, identity_fields):
                destination, _ = orca_remote.validate_environment(entry["environmentId"])
                if destination and destination != environment and all(is_canon(v) for v in entry.values()):
                    identities.setdefault(environment, {})[did] = entry
    return identities


class _StopIdentityLookups:
    """One lookup budget across all list reads. Both CLI callers hold the run's ledger lock."""

    def __init__(self, runner: RunnerFn, command: str, environment: str, run_id: str, timeout_s: float,
                 state_dir: Optional[Union[str, Path]]) -> None:
        self.runner = runner
        self.command = command
        self.environment = environment
        self.run_id = run_id
        # Local is a reserved selector. A saved remote selector can be a name or an id.
        self.environment_id = environment if environment == _els_attr("orca_probe").LOCAL_ENVIRONMENT else None
        self.timeout_s = timeout_s
        self.path = _els_attr("Path")(state_dir) / "orca-stop-identities.json" if state_dir is not None else None
        self.identities: Optional[_StopIdentityCache] = None
        self.unmaterialized: Dict[str, Tuple[str, str]] = {}  # task and worker stage from this snapshot
        self.count = 0
        self.deadline: Optional[float] = None
        self._dirty = False

    def _remember(self, dispatch_id: str, entry: _StopCacheEntry) -> None:
        assert self.identities is not None
        self.identities.setdefault(self.environment, {})[dispatch_id] = entry
        self._dirty = True

    def flush(self) -> None:
        if not self._dirty or self.path is None or self.identities is None:
            return
        try:
            _els_attr("_atomic_write_bytes")(str(self.path), _els_attr("json").dumps(self.identities).encode("utf-8"))
            self._dirty = False
        except OSError:
            # Persistence only saves work on retry. Later snapshots still use the in-memory entry.
            pass

    def expired(self) -> bool:
        return self.deadline is not None and _els_attr("time").monotonic() >= self.deadline

    def _call(self, argv: List[str]) -> Tuple[Optional[Mapping[str, Any]], str]:
        budget_exceeded = _els_attr("_IDENTITY_BUDGET_EXCEEDED")
        if self.count >= _els_attr("_IDENTITY_LOOKUP_LIMIT"):
            return None, budget_exceeded
        now = _els_attr("time").monotonic()
        if self.deadline is None:
            self.deadline = now + _els_attr("_IDENTITY_LOOKUP_SECONDS")
        remaining = self.deadline - now
        if remaining <= 0:
            return None, budget_exceeded
        if argv[1:3] == ["orchestration", "worker-show"]:
            self.count += 1
        doc = _els_attr("_orca_json_call")(
            self.runner, argv, env=_els_attr("_scrubbed_worker_env")(), timeout_s=min(self.timeout_s, remaining),
        )
        if self.expired():
            return None, budget_exceeded
        result = _els_attr("_identity_result")(doc) if doc is not None else None
        return (result, "") if result is not None else (None, _els_attr("_IDENTITY_MISSING"))

    def _show(self, environment: str, dispatch_id: str) -> Tuple[Optional[Mapping[str, Any]], str]:
        try:
            argv = _els_attr("_stop_check_destination_worker_show_argv")(self.command, environment, dispatch_id)
        except ValueError:
            return None, _els_attr("_IDENTITY_MISSING")
        return self._call(argv)

    def _check_unmaterialized(self, result: Mapping[str, Any], dispatch_id: str) -> Tuple[Optional[_ResolvedStopIdentity], str]:
        task = _els_attr("_unmaterialized_task")(result, dispatch_id)
        if task is None:
            return None, _els_attr("_IDENTITY_MISSING")
        self.unmaterialized[dispatch_id] = (task, result["worker"]["stage"])
        return (task, None, None), ""

    def _destination_identity(self, dispatch_id: str, binding: Dict[str, str]) -> Tuple[Optional[_ResolvedStopIdentity], str]:
        orca_remote = _get_orca_remote()
        id_missing = _els_attr("_IDENTITY_MISSING")

        if self.environment_id is None:
            argv = [self.command, "environment", "show", "--environment", self.environment, "--json"]
            result, reason = self._call(argv)
            if result is None:
                return None, reason
            saved = result.get("environment")
            if not isinstance(saved, Mapping):
                return None, id_missing
            self.environment_id, _ = orca_remote.validate_environment(saved.get("id"))
        destination = binding["environmentId"]
        if self.environment_id is None or destination == self.environment_id:
            return None, id_missing
        result, reason = self._show(destination, dispatch_id)
        if result is None:
            return None, reason
        dispatch_field = _els_attr("_dispatch_field")
        if (dispatch_field(result, "dispatchId") != dispatch_id
                or dispatch_field(result, "taskId") != binding["taskId"]):
            return None, id_missing
        identity = _els_attr("_shown_identity")(result, dispatch_id)
        if identity is None:
            return self._check_unmaterialized(result, dispatch_id)
        self._remember(dispatch_id, dict(binding, handle=identity[1], worktreeId=identity[2]))
        return identity, ""

    def resolve(self, row: Mapping[str, Any], *, final_read: bool) -> Tuple[Optional[_ResolvedStopIdentity], str]:
        dispatch_id = row["dispatchId"]
        if self.identities is None:
            self.identities = _els_attr("_load_stop_identities")(self.path)
        cached = self.identities.get(self.environment, {}).get(dispatch_id)
        entry = cached
        if entry is None and dispatch_id not in self.unmaterialized:
            if final_read:
                return None, _els_attr("_IDENTITY_BUDGET_EXCEEDED")
            result, reason = self._show(self.environment, dispatch_id)
            if result is None:
                return None, reason
            entry = _els_attr("_origin_entry")(result, dispatch_id, self.environment)
            if entry is None:
                return self._check_unmaterialized(result, dispatch_id)

        # Recheck the binding on every snapshot, including cache hits and retries.
        if isinstance(entry, dict) and (entry["runId"] != self.run_id or row.get("runId") not in (None, self.run_id)
                                       or row.get("taskId") not in (None, entry["taskId"])):
            return None, _els_attr("_IDENTITY_MISSING")
        if dispatch_id in self.unmaterialized:
            return (self.unmaterialized[dispatch_id][0], None, None), ""
        if cached is None:
            self._remember(dispatch_id, entry)
        if isinstance(entry, tuple):
            return entry, ""
        if "handle" in entry:
            return (entry["taskId"], entry["handle"], entry["worktreeId"]), ""
        if final_read:
            return None, _els_attr("_IDENTITY_BUDGET_EXCEEDED")
        return self._destination_identity(dispatch_id, entry)


def confirm_orca_operator_stop(
    submit_event: Mapping[str, Any],
    *,
    end_task: bool = False,
    resolved_placement: Optional[str] = None,
    runner: Optional[RunnerFn] = None,
    config_dir: Optional[Union[str, Path]] = None,
    state_dir: Optional[Union[str, Path]] = None,
) -> Tuple[str, str]:
    """Check that an operator-stopped Orca writer is really gone.

    Returns ``(STOP_WORKER_LIVE, detail)`` when the dispatch's own worker-show reads it still running (a),
    ``(STOP_UNCONFIRMED, reason)`` when that worker-show cannot be read, ending its Orca task (G1) fails or a
    later check fails (the reason names the failed read or check), and
    ``(STOP_CONFIRMED, state)`` only when (a) the dispatch is stopped, (b) its origin task reads terminal,
    (c) no other unreleased dispatch shares its task, terminal handle or worktree in at least two complete
    worker-list reads, and (d) for remote placements its own resource is released.

    Only the stop command sets ``end_task`` to end the origin task before reading its status.
    """
    stop_confirmed = _els_attr("STOP_CONFIRMED")
    stop_worker_live = _els_attr("STOP_WORKER_LIVE")
    stop_unconfirmed = _els_attr("STOP_UNCONFIRMED")
    unconfirmed_show_reasons = _els_attr("_UNCONFIRMED_SHOW_REASONS")
    id_missing = _els_attr("_IDENTITY_MISSING")
    id_budget_exceeded = _els_attr("_IDENTITY_BUDGET_EXCEEDED")
    released_state = _els_attr("_RELEASED_TERMINAL_STATE")
    worker_list_reads = _els_attr("_WORKER_LIST_READS")
    orca_json_call = _els_attr("_orca_json_call")
    consistent_unmat = _els_attr("_consistent_with_unmaterialized")
    unmat_task_fn = _els_attr("_unmaterialized_task")
    unmat_row_fn = _els_attr("_unmaterialized_row")
    shown_field = _els_attr("_shown_field")
    dispatch_field = _els_attr("_dispatch_field")
    is_valid_orca_id = _els_attr("_is_valid_orca_id")
    canon = _els_attr("_canon")
    terminal_handle = _els_attr("_terminal_handle")
    row_worktree_id = _els_attr("_row_worktree_id")
    row_handles = _els_attr("_row_handles")
    shown_resource_states = _els_attr("_shown_resource_states")

    active_runner = runner or _els_attr("default_runner")
    stopped, detail, shown = _els_attr("_read_orca_worker_stopped")(
        submit_event, resolved_placement=resolved_placement, runner=active_runner, config_dir=config_dir,
    )
    dispatch_id = submit_event.get("sample_ref")
    command, environment, remote, timeout_s = _els_attr("_orca_stop_target")(
        submit_event, resolved_placement=resolved_placement, config_dir=config_dir,
    )
    if command is None or environment is None or not isinstance(dispatch_id, str):
        if not stopped:
            return stop_unconfirmed, unconfirmed_show_reasons.get(detail, "orca_stop_target_unresolved")
        return stop_unconfirmed, "orca_stop_target_unresolved"
    lookups = _els_attr("_StopIdentityLookups")(active_runner, command, environment, "", timeout_s, state_dir)
    unmaterialized_task = None
    if (detail in ("worker_still_live", "worker_status_unreadable", "failed")
            and consistent_unmat(shown or {}, dispatch_id, shown_field(shown or {}, "stage"),
                                 dispatch_field(shown or {}, "taskId"), concise=True)):
        argv = _els_attr("_resolve_orca_worker_show_argv")(
            submit_event, resolved_placement=resolved_placement, config_dir=config_dir,
        )
        if argv is not None:
            own_full_argv = [*argv, "--full"]
            result, _ = lookups._call(own_full_argv)
            if result is not None:
                unmaterialized_task = unmat_task_fn(result, dispatch_id)
                if unmaterialized_task is not None:
                    stopped, detail = True, "failed"
    if not stopped:
        if detail in unconfirmed_show_reasons:
            return stop_unconfirmed, unconfirmed_show_reasons[detail]
        return stop_worker_live, detail
    # These calls target the originating runtime. Keep the caller's session identity and remove
    # the paired-runtime selectors that Orca uses when argv omits --environment.
    caller_env = dict(_els_attr("os").environ)
    caller_env.pop("ORCA_ENVIRONMENT", None)
    caller_env.pop("ORCA_PAIRING_CODE", None)
    try:
        show_argv = _els_attr("_stop_check_origin_worker_show_argv")(command, dispatch_id)
    except ValueError:
        return stop_unconfirmed, "orca_origin_worker_show_failed"
    origin_doc = orca_json_call(active_runner, show_argv, env=caller_env, timeout_s=timeout_s)
    origin = origin_doc.get("result") if origin_doc is not None else None
    if not isinstance(origin, Mapping):
        return stop_unconfirmed, "orca_origin_worker_show_failed"
    if origin.get("dispatchId") not in (None, dispatch_id):
        return stop_unconfirmed, "orca_origin_worker_show_failed"
    if unmaterialized_task is not None and not consistent_unmat(
            origin, dispatch_id, shown_field(origin, "stage"), unmaterialized_task, concise=True):
        return stop_unconfirmed, "orca_origin_worker_show_failed"
    task_id, run_id = origin.get("taskId"), origin.get("runId")
    if not is_valid_orca_id(task_id):
        return stop_unconfirmed, "orca_origin_task_id_missing"
    if not is_valid_orca_id(run_id):
        return stop_unconfirmed, "orca_origin_run_id_missing"
    task_update_failed = False
    if end_task:
        try:
            update_argv = _els_attr("_stop_check_task_update_argv")(command, task_id, run_id, status="failed")
        except ValueError:
            return stop_unconfirmed, "orca_task_update_failed"
        if orca_json_call(active_runner, update_argv, env=caller_env, timeout_s=timeout_s) is None:
            task_update_failed = True
    try:
        list_argv = _els_attr("_stop_check_task_list_argv")(command, run_id)
    except ValueError:
        return stop_unconfirmed, "orca_task_update_failed" if task_update_failed else "orca_task_list_failed"
    list_doc = orca_json_call(active_runner, list_argv, env=caller_env, timeout_s=timeout_s)
    task_rows = _els_attr("_task_rows")(list_doc.get("result")) if list_doc is not None else None
    if task_rows is None:
        return stop_unconfirmed, "orca_task_update_failed" if task_update_failed else "orca_task_list_failed"
    own_tasks = [row for row in task_rows if isinstance(row, Mapping) and row.get("id") == task_id]
    if not own_tasks:
        return stop_unconfirmed, "orca_task_update_failed" if task_update_failed else "orca_task_list_missing_task"
    is_canon = _els_attr("_is_canonical_str")
    terminal_statuses = _els_attr("_TERMINAL_TASK_STATUSES")
    for row in own_tasks:
        status = row.get("status")
        if not (is_canon(status) and status.lower() in terminal_statuses):
            return stop_unconfirmed, "orca_task_update_failed" if task_update_failed else "orca_task_not_terminal"

    # The dispatch's own run on the side that runs it. A remote dispatch lives in a destination run with
    # its own id on the remote server, so its full worker-show there names the run to list; a local
    # dispatch runs on the caller's side, in the origin run.
    task_ids = {task_id}
    if unmaterialized_task is not None:
        task_ids.add(unmaterialized_task)
    handles = {h for h in (terminal_handle((shown or {}).get("terminal")), terminal_handle(origin.get("terminal"))) if h}
    worktrees: set = set()
    process_states: List[Any] = []
    list_run_id = run_id
    if remote:
        try:
            dest_argv = _els_attr("_stop_check_destination_worker_show_argv")(command, environment, dispatch_id)
        except ValueError:
            return stop_unconfirmed, "orca_destination_worker_show_failed"
        dest_doc = orca_json_call(active_runner, dest_argv, env=_els_attr("_scrubbed_worker_env")(), timeout_s=timeout_s)
        dest = dest_doc.get("result") if dest_doc is not None else None
        if not isinstance(dest, Mapping) or _els_attr("_shown_dispatch_id")(dest) not in (None, dispatch_id):
            return stop_unconfirmed, "orca_destination_worker_show_failed"
        list_run_id = shown_field(dest, "runId")
        if not is_valid_orca_id(list_run_id):
            return stop_unconfirmed, "orca_destination_run_id_missing"
        dest_task = shown_field(dest, "taskId")
        if canon(dest_task) is not None:
            task_ids.add(dest_task)
        worktrees.update(_els_attr("_shown_worktree_ids")(dest))
        process_states.extend(shown_resource_states(dest))
    process_states.extend(shown_resource_states(shown or {}))

    # Resolve sparse rows between complete reads. A new lookup after read two requires a final snapshot.
    lookups.run_id = list_run_id
    other_rows: List[Mapping[str, Any]] = []
    read_worker_list = _els_attr("_read_worker_list")
    supports_error_out = read_worker_list is _read_worker_list or (
        getattr(read_worker_list, "__name__", None) == "<lambda>"
        and getattr(read_worker_list, "__module__", None) == "workro.exec_local"
    )
    try:
        for read_number in range(1, worker_list_reads + 2):
            list_err: List[str] = []
            if supports_error_out:
                rows = read_worker_list(
                    active_runner, command, environment, list_run_id, timeout_s=timeout_s, error_out=list_err,
                )
            else:
                rows = read_worker_list(active_runner, command, environment, list_run_id, timeout_s=timeout_s)
            if rows is None:
                reason = list_err[0] if list_err else "orca_worker_list_failed"
                if reason == _els_attr("_WORKER_LIST_DEADLINE_EXCEEDED") and lookups.expired():
                    return stop_unconfirmed, id_budget_exceeded
                return stop_unconfirmed, reason
            own_rows = [row for row in rows if row.get("dispatchId") == dispatch_id]
            if len(own_rows) != 1:
                return stop_unconfirmed, "orca_worker_list_missing_dispatch"
            row = own_rows[0]
            if unmaterialized_task is not None:
                fresh, reason = lookups._call(own_full_argv)
                if fresh is None:
                    return stop_unconfirmed, reason
                if (unmat_task_fn(fresh, dispatch_id) != unmaterialized_task
                        or not unmat_row_fn(row, dispatch_id, fresh["worker"]["stage"], unmaterialized_task)):
                    return stop_unconfirmed, id_missing
            handle = canon(row.get("agentTerminalHandle"))
            if handle is not None:
                handles.add(handle)
            wt = row_worktree_id(row)
            if wt is not None:
                worktrees.add(wt)
            if row.get("terminalState") is not None:
                process_states.append(row.get("terminalState"))
            if read_number >= worker_list_reads and unmaterialized_task is None:
                if not handles:
                    return stop_unconfirmed, "orca_terminal_handle_missing"
                if not worktrees:
                    return stop_unconfirmed, "orca_worktree_id_missing"

            # A later snapshot can reveal another handle or worktree for the stopped writer. Compare it
            # with every earlier unreleased row, including identities already resolved by worker-show.
            other_rows.extend(row for row in rows if row.get("dispatchId") != dispatch_id
                              and (row.get("terminalState") != released_state
                                   or canon(row.get("dispatchId")) in lookups.unmaterialized))
            before = lookups.count
            # Only the ids survive a snapshot. Each known absence needs another budgeted full show,
            # even on the final read where discovering a new sparse identity would require a fourth list.
            recheck = set(lookups.unmaterialized)
            lookups.unmaterialized.clear()
            for row in other_rows:
                other_dispatch = canon(row.get("dispatchId"))
                other_task = canon(row.get("taskId"))
                other_handles = row_handles(row)
                other_worktree = row_worktree_id(row)
                if other_task in task_ids or handles.intersection(other_handles) or other_worktree in worktrees:
                    return stop_unconfirmed, "orca_successor_dispatch_live"
                if other_dispatch is None:
                    return stop_unconfirmed, id_missing
                if other_dispatch in recheck or other_task is None or not other_handles or other_worktree is None:
                    final_read = read_number > worker_list_reads and other_dispatch not in recheck
                    identity, reason = lookups.resolve(row, final_read=final_read)
                    if identity is None:
                        return stop_unconfirmed, reason
                    task, handle, worktree = identity
                    if task in task_ids or handle in handles or worktree in worktrees:
                        return stop_unconfirmed, "orca_successor_dispatch_live"
                    if other_dispatch in recheck and handle is not None:
                        return stop_unconfirmed, id_missing
                    if handle is None:
                        stage = lookups.unmaterialized[other_dispatch][1]
                        if other_task != task or not unmat_row_fn(row, other_dispatch, stage, task):
                            return stop_unconfirmed, id_missing
            if lookups.expired():
                return stop_unconfirmed, id_budget_exceeded
            if read_number >= worker_list_reads and lookups.count - before == len(recheck):
                break
    finally:
        lookups.flush()
    if remote:
        if not process_states:
            return stop_unconfirmed, "orca_remote_process_state_missing"
        if any(state != released_state for state in process_states):
            return stop_unconfirmed, "orca_remote_process_present"
    return stop_confirmed, detail


__all__ = [
    "_LOCAL_DEAD_TERMINAL_STATES",
    "_STOPPED_WORKER_STATES",
    "_SETTLED_TERMINAL_WORKER_STATES",
    "_DEAD_WORKER_LIVENESS",
    "_RECLAIMABLE_TERMINAL_STATES",
    "_has_released_terminal_state",
    "is_dead_released_worker_show",
    "_resolve_orca_worker_show_argv",
    "_is_settled_terminal_worker",
    "verify_orca_worker_stopped",
    "_read_orca_worker_stopped",
    "_TERMINAL_TASK_STATUSES",
    "_RELEASED_TERMINAL_STATE",
    "_WORKER_LIST_READS",
    "_WORKER_LIST_MAX_PAGES",
    "_WORKER_LIST_DEADLINE_SECONDS",
    "_WORKER_LIST_PAGE_LIMIT_EXCEEDED",
    "_WORKER_LIST_DEADLINE_EXCEEDED",
    "_IDENTITY_LOOKUP_LIMIT",
    "_IDENTITY_LOOKUP_SECONDS",
    "_IDENTITY_BUDGET_EXCEEDED",
    "_IDENTITY_MISSING",
    "STOP_CONFIRMED",
    "STOP_WORKER_LIVE",
    "STOP_UNCONFIRMED",
    "_orca_stop_target",
    "_orca_json_call",
    "_canon",
    "_terminal_handle",
    "_row_worktree_id",
    "_row_handles",
    "_task_rows",
    "_STOP_ORCA_ID_RE",
    "_is_valid_orca_id",
    "_require_orca_ids",
    "_stop_check_origin_worker_show_argv",
    "_stop_check_task_update_argv",
    "_stop_check_task_list_argv",
    "_stop_check_environment",
    "_stop_check_destination_worker_show_argv",
    "_stop_check_worker_list_argv",
    "_BAD_PAGE",
    "_worker_list_next_cursor",
    "_read_worker_list",
    "_UNCONFIRMED_SHOW_REASONS",
    "_shown_dispatch_id",
    "_shown_field",
    "_shown_worktree_ids",
    "_shown_resource_states",
    "_identity_marker",
    "_identity_result",
    "_server_record",
    "_dispatch_field",
    "_consistent_with_unmaterialized",
    "_unmaterialized_row",
    "_unmaterialized_task",
    "_StopIdentity",
    "_ResolvedStopIdentity",
    "_StopCacheEntry",
    "_StopIdentityCache",
    "_shown_identity",
    "_origin_entry",
    "_load_stop_identities",
    "_StopIdentityLookups",
    "confirm_orca_operator_stop",
]

_ORIG_ATTRS.update({
    _name: _val
    for _name, _val in list(globals().items())
    if not _name.startswith("__") and _name not in ("_MISSING", "_ORIG_ATTRS", "_els_attr", "_get_orca_remote")
})
