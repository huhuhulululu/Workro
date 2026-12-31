"""Dispatch and worker-report wiring (Package 2) over workro.exec_local."""

from __future__ import annotations

from contextlib import ExitStack, nullcontext
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from typing import Any, Callable, Collection, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from . import accept, cursor_cloud, engine_pin, exec_local, exec_local_config, ledger as _ledger, orca_probe, policy, readings, remote_dispatch, route, rule_bundle, scheduler as _scheduler, slots, vm_adapter
from . import host_busy, host_reservations
from .dispatch_batch import (
    _CAP_WAIT_REASONS,
    _LANE_EXCLUSION_REASONS,
    _SEAT_CAP_REASONS,
    _VM_ACCEPT_ERROR_LIMIT,
    _VM_ACCEPT_PLACEMENTS,
    _VM_BREAKER_OPEN,
    _VM_UNCONFIRMED_REASONS,
    _claim_blocked_before_submit,
    _execute_vm_accept,
    _find_cycle_nodes,
    _full_lane_reasons,
    _held_ledger_dir,
    _is_vm_accept_lane,
    _live_lanes,
    _load_arguments,
    _mark_legal_with_free_seat,
    _name_full_lanes,
    _present_full_lanes,
    _record_cap_wait,
    _spec_is_cloud_eligible,
    _verification_results,
    _vm_accept_egress,
    _vm_accept_error,
    _vm_accept_reason,
    _vm_handover_binding,
    _vm_receipt_reason,
    _writer_cap_is_zero,
    batch_worker_cap,
    count_cloud_eligible_specs,
    drive_vm_accept,
    prepare_batch,
    route_after_dispatch_failures,
    validate_batch_specs,
)
from .dispatch_inflight import (
    LANE_INFLIGHT_CAP_KEY,
    PLACEMENT_INFLIGHT_CAP_KEY,
    _DONE_BLANK,
    _NON_REPO_NODE_TYPES,
    _NOT_LANE_FAILURE_REASONS,
    _ROUTE_BLANK,
    _SUBMIT_PROJECTION,
    _check_local_native_cloud_policy,
    _inflight_cap_exceeded,
    _inflight_totals,
    _load_all_inflight_caps,
    _load_dispatch_native_cloud_local_ban,
    _load_inflight_cap_bundle,
    _load_inflight_caps,
    _load_max_inflight_dispatches,
    _local_launch_configs,
    _normalize_event_placement,
    _releases_unknown_attempt,
    _resolve_inflight_entries,
    _resolve_local_launch_identity,
    completed_local_cleanup,
    count_inflight_dispatches,
    count_inflight_dispatches_by_lane,
    count_inflight_dispatches_by_placement,
    count_inflight_dispatches_by_plane,
    failed_lanes,
    replay_ledger_nodes,
    unresolved_write_ahead,
)
from .ledger import Ledger
from .scheduler import _resolve_claimed_and_model, classify_bound_receipt, is_unconfirmed_writer_receipt
from .slot_hold import DRIVER_SLOT_ENV, NONLOCAL_DISPATCH, Attempt, slot_key
from .types import blocked

_LOCAL_NODE_TYPES = frozenset({"implement", "review"}) | _NON_REPO_NODE_TYPES
_WORKER_DONE_REQUIRED_KEYS = frozenset({"taskId", "dispatchId", "outcome"})
_WORKER_DONE_KEYS = _WORKER_DONE_REQUIRED_KEYS | frozenset({"reportPath"})
_WORKER_DONE_OUTCOMES: Mapping[str, int] = {"succeeded": 0, "failed": 1}
REQUIRED_ROUTE_FIELDS: Tuple[str, ...] = ("lane", "placement", "agent", "model", "effort", "account", "family")
_CLAIM_SUBMIT_KEYS: Tuple[str, ...] = (
    "node", "graph", "feature", "node_type", "placement", "agent", "model", "launch_model",
    "effort", "account", "family", "attempt", "fence", "repo", "sha", "branch",
)
# Review workers that died without a verdict. Other orca_worker_* reasons stay terminal.
_LOCAL_DEAD_WITHOUT_REPORT_REASONS = frozenset({
    "worker_failed_without_report", "worker_stopped_without_report",
})
_REVIEW_DEAD_REASONS = frozenset({
    "orca_worker_dead", "orca_worker_errored", "orca_worker_stopped",
    "worker_failed_without_report", "worker_stopped_without_report",
    "review_verdict_missing", "review_verdict_late", "review_leg_timeout", "operator_stopped",
    "review_unparseable",
})
_REVIEW_LEG_FAILURE_COPY_FIELDS: Tuple[str, ...] = (
    "node", "graph", "feature", "node_type", "placement", "lane", "agent", "model",
    "launch_model", "effort", "account", "family", "attempt", "fence", "sample_ref",
    "branch", "repo", "sha", "rules_digest",
)
_FAILURE_EXCLUSION_REASONS = (
    "no_legal_candidate", "data_level_local_only", policy.PLACEMENT_DENIED_BY_POLICY_REASON,
    "unknown_placement_constraint", "ambiguous_placement_constraint", "invalid_placement_constraint",
)


def _rfind(events: Sequence[Mapping[str, Any]], pred: Callable[[Mapping[str, Any]], bool]) -> int:
    for idx in range(len(events) - 1, -1, -1):
        if pred(events[idx]): return idx
    return -1


def _policy_doc(name: str) -> Tuple[Any, Optional[BaseException]]:
    try: return policy.read_config_object(policy.resolve_config_dir() / name), None
    except policy.ConfigFileError as exc: return None, exc


def _pick(ev: Mapping[str, Any], fields: Sequence[str]) -> Dict[str, Any]:
    return {key: ev.get(key) for key in fields}


def _rename(ev: Mapping[str, Any], **cols: str) -> Dict[str, Any]:
    return {dest: ev.get(src) for dest, src in cols.items()}


def _strip_token(raw: Any) -> Optional[str]:
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _is_open_submit(ev: Mapping[str, Any], etype: Optional[str] = None) -> bool:
    kind = ev.get("type") if etype is None else etype
    return kind == "submit" and ev.get("status") == "submitted" and ev.get("state") in (None, "submitted")


def _bound_ids(ev: Mapping[str, Any], node_id: str, attempt: int, fence: int) -> bool:
    return ev.get("node") == node_id and ev.get("attempt") == attempt and ev.get("fence") == fence


def _route_fail(reason: str):
    return -1, None, None, reason


def _read_verdict(state_dir: str, full_path: str):
    path, _, err, detail = accept._validate_verdict_path(full_path, state_dir=state_dir)
    doc = None
    if not err: doc, _, err, detail = accept._load_and_validate_verdict_file(Path(path))
    return path, doc, err, detail


def _refuse_report(reason: str) -> Tuple[int, Dict[str, Any]]:
    return 1, {"reported": False, "reason": reason}


def read_regular_text(path: str) -> str:
    """Read a regular non-symlink UTF-8 file without blocking on FIFOs."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try: fd = os.open(path, flags)
    except OSError as exc: raise ValueError("file unreadable or symlink rejected") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode): raise ValueError("not a regular file")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            text = fh.read()
    finally:
        if fd >= 0: os.close(fd)
    if "\x00" in text: raise ValueError("null byte in file")
    return text


def adapt_command_runner(runner: Optional[Callable[..., Any]]) -> Optional[Callable[..., Any]]:
    if runner is None: return None

    def _wrapped(argv, *, cwd=None, env=None, timeout=None):
        raw = runner(argv, cwd=cwd, env=env, timeout=timeout)
        return (raw.returncode, raw.stdout, raw.stderr) if isinstance(raw, (exec_local.CommandResult, accept.CommandResult)) else raw

    return _wrapped


def node_task_id(node: Mapping[str, Any]) -> str:
    return str(node.get("graph") or node.get("feature") or node["id"])


def default_branch_for_node(node_id: str) -> str:
    return f"workro/{exec_local._safe_segment(node_id).strip('._-') or 'change'}"


def placement_of(rt_ev: dict, sub_ev: dict) -> str:
    pl = rt_ev.get("placement")
    if isinstance(pl, str) and pl.strip(): return pl.strip()
    sp = sub_ev.get("placement")
    return "local" if (not isinstance(sp, str) or not sp.strip() or sp == "local" or sp in exec_local.LOCAL_LANES or not sub_ev.get("lane")) else sp.strip()


def worktree_path_for(state_dir: str, task_id: str, node_id: str, attempt_id: int) -> str:
    path = os.path.join(state_dir, "worktrees", exec_local._safe_segment(task_id), exec_local._safe_segment(node_id), f"attempt-{attempt_id}")
    if not exec_local._is_within_dir(path, state_dir): raise ValueError("worktree path escapes state_dir")
    return path


def is_before_submit_receipt(ev: Mapping[str, Any]) -> bool:
    return ev.get("type") == "receipt" and (
        ev.get("state") == "before_submit_point" or ev.get("status") in ("before_submit_point", "backpressure")
    )


def latest_scheduler_claim_index(events: Sequence[Mapping[str, Any]], node_id: str, fence: Optional[int] = None) -> int:
    return _rfind(events, lambda ev: ev.get("type") == "claim" and ev.get("node") == node_id and ev.get("status") not in ("heartbeat", "write_ahead") and ev.get("state") != "write_ahead" and (fence is None or ev.get("fence") == fence))


def latest_route_event(events: Sequence[Mapping[str, Any]], node_id: str) -> Tuple[int, Optional[Mapping[str, Any]]]:
    idx = _rfind(events, lambda ev: ev.get("type") == "route" and ev.get("node") == node_id)
    return (idx, events[idx]) if idx >= 0 else (-1, None)


def load_node_state(
    ledger: Ledger,
    node_id: str,
    find_node_context: Callable[[Sequence[Mapping[str, Any]], Ledger, str], Tuple[Any, Any, Any]],
    *,
    require_active: bool = False,
    allow_superseded: bool = False,
    reject_done: bool = False,
    require_claim_reason: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Read ledger events + replayed node state under an already-held lock."""
    events = ledger.read_events()
    handover, node, scheduler = find_node_context(events, ledger, node_id)
    if node is None: return None, "unknown_node"
    replay = scheduler._replay_locked()
    state = replay["states"][node_id]
    if state["unknown_submitted"]: return None, "unknown_submitted"
    if reject_done and state["done"]: return None, "node_already_done"
    claim_idx = -1
    if require_claim_reason is not None:
        if (
            (require_active and (not state["active"] or (not allow_superseded and state.get("status") == "superseded")))
            or state["fence"] < 1
            or state["attempt"] < 1
        ):
            return None, require_claim_reason
        claim_idx = latest_scheduler_claim_index(events, node_id, state["fence"])
        if claim_idx < 0: return None, require_claim_reason
    return {
        "events": events, "handover": handover, "node": node, "scheduler": scheduler,
        "state": state, "claim_idx": claim_idx, "task_id": node_task_id(node),
        "completed_receipt": replay["completed_receipts"][node_id],
    }, None


def find_bound_submit_and_receipt(
    events: Sequence[Mapping[str, Any]], node_id: str, task_id: str, attempt: int, fence: int, claim_idx: int, *, require_write_ahead: bool = False,
) -> Tuple[Optional[Mapping[str, Any]], Optional[Mapping[str, Any]], Optional[str]]:
    """Find latest matching submit (and optional write-ahead claim + latest bound terminal receipt)."""
    search_start, wa_ev = claim_idx + 1, None
    if require_write_ahead:
        for idx in range(claim_idx + 1, len(events)):
            ev = events[idx]
            if _bound_ids(ev, node_id, attempt, fence) and exec_local._is_write_ahead_claim(ev): search_start, wa_ev = idx + 1, ev
        if wa_ev is None: return None, None, "missing_write_ahead_claim"
    sub_idx, sub_ev = -1, None
    for idx in range(search_start, len(events)):
        ev = events[idx]
        if ev.get("type") == "submit" and ev.get("state") == "submitted" and ev.get("status") == "submitted" and _bound_ids(ev, node_id, attempt, fence) and exec_local._is_canonical_str(ev.get("placement")) and exec_local._is_strict_int(ev.get("attempt")):
            sub_idx, sub_ev = idx, ev
    if sub_ev is None: return None, None, "missing_submit"
    if wa_ev is not None and any(sub_ev.get(k) != wa_ev.get(k) for k in _CLAIM_SUBMIT_KEYS): return None, None, "submit_claim_mismatch"
    if sub_ev.get("graph") != task_id: return None, None, "missing_submit"
    if (require_write_ahead or sub_ev.get("node_type") == "implement" or sub_ev["placement"] == exec_local.LANE_IMPLEMENT) and not exec_local._is_valid_dispatch_id(sub_ev.get("sample_ref")): return None, None, "missing_submit"
    pending = _rename(
        sub_ev, node="node", attempt="attempt", lane="placement", dispatch_id="sample_ref",
        node_type="node_type", fence="fence", repo="repo", sha="sha",
        submitted_lane="lane", submitted_agent="agent", submitted_family="family",
    )
    latest_rec = None
    for _, ev in host_reservations.replay_activity(events, start=sub_idx + 1):
        if ev.get("node") != node_id: continue
        if ev.get("type") == "unknown_submitted" and ev.get("fence") == fence: return sub_ev, None, "unknown_submitted"
        if exec_local._is_bound_terminal_receipt(ev, pending, task_id): latest_rec = ev
    return sub_ev, latest_rec, None


def _consume_route(
    events: Sequence[Mapping[str, Any]], node_id: str, fence: int, claim_idx: int, overrides: Mapping[str, Optional[str]], *, model_free=False
) -> Tuple[int, Optional[Mapping[str, Any]], Optional[Dict[str, Any]], Optional[str]]:
    ridx, rev = latest_route_event(events, node_id)
    if rev is None: return _route_fail("missing_route")
    if rev.get("fence") != fence or ridx <= claim_idx: return _route_fail("stale_route_fence")
    fields = REQUIRED_ROUTE_FIELDS[:3] if model_free else REQUIRED_ROUTE_FIELDS
    for field in fields:
        if not exec_local._is_canonical_str(rev.get(field)): return _route_fail(f"missing_route_{field}")
    consumed: Dict[str, Any] = {f: rev[f] for f in fields}
    if "launch_model" in rev:
        if not exec_local.valid_launch_model(rev["launch_model"], rev["model"]): return _route_fail("invalid_launch_model")
        consumed["launch_model"] = rev["launch_model"]
    # Optional explicit paid-lane fields; route writes them, dispatch never infers them.
    if "group" in rev:
        if not exec_local._is_canonical_str(rev["group"]): return _route_fail("invalid_route_group")
        consumed["group"] = rev["group"]
    if "paid" in rev:
        if type(rev["paid"]) is not bool: return _route_fail("invalid_route_paid")
        consumed["paid"] = rev["paid"]
    consumed["fence"] = fence
    if "review_plan" in rev:
        raw_plan = rev.get("review_plan")
        plan, err = accept._loads_json_strict(raw_plan) if isinstance(raw_plan, str) else (None, "invalid")
        if err is not None or not plan: return _route_fail("invalid_review_plan")
        consumed["review_plan"] = plan
    for key, val in overrides.items():
        if val is not None and val != consumed.get(key): return _route_fail(f"route_{key}_mismatch")
    return ridx, rev, consumed, None


def _rating_launch_error(matches, consumed) -> Optional[str]:
    """Rating launch_model equality check (today's rule); None when the consumed launch_model matches."""
    if (not matches and "launch_model" in consumed) or any(("launch_model" in rating) != ("launch_model" in consumed)
                          or rating.get("launch_model") != consumed.get("launch_model") for rating in matches):
        return "route_launch_model_mismatch"
    if any(route._rating_launch_unqualified(rating) for rating in matches):
        return "launch_model_unqualified"
    return None


def _rating_matches(ratings, consumed, node_type, risk, group=None):
    return [rating for rating in ratings if isinstance(rating, Mapping)
            and rating.get("task_type") == node_type and (group is None or rating.get("group") == group)
            and all(rating.get(key) == consumed[key] for key in ("agent", "model", "family"))
            and route._resolve_rating_effort(rating.get("effort"), risk)[0] == consumed["effort"]]


def _paid_lane_launch_error(routing, ratings, disabled, consumed, node_type, risk) -> Optional[str]:
    """Authorize a paid route's launch_model from its explicit group; None when accepted.

    The only acceptable launch_model is the valid, qualified one declared by the consumed lane for the
    consumed model. A lane without one (or with one route would not use) is refused; a rating launch_model
    match never authorizes a paid item.
    """
    mismatch = "route_launch_model_mismatch"
    if exec_local._is_deepseek_dispatch(
        model=consumed.get("model"), family=consumed.get("family"), lane=consumed.get("lane"),
    ):
        return mismatch
    group = consumed.get("group")
    if not exec_local._is_canonical_str(group): return mismatch
    matches = _rating_matches(ratings, consumed, node_type, risk, group)
    if not matches: return mismatch
    # The paid register, not the route event or group membership, decides whether this account may be paid.
    register = routing.get("paid_accounts")
    names = register.get(group) if isinstance(register, Mapping) else None
    if not isinstance(names, list) or consumed["account"] not in names: return mismatch
    lanes_doc, cfg_err = _policy_doc("lanes.json")
    if cfg_err is not None or not route._valid_lanes_config(lanes_doc): return "invalid_lanes_config"
    lane = next((row for row in lanes_doc["lanes"] if row.get("id") == consumed["lane"]), None)
    if lane is None or lane.get("agent") != consumed["agent"] or lane.get("key") == "oauth" or lane.get("account_lane") == "deepseek": return mismatch
    lane_launch = route._paid_lane_launch_model(lane, consumed["model"], disabled)
    if lane_launch is None or route.parse_qualified_launch_model(lane_launch) is None: return mismatch
    return None if consumed.get("launch_model") == lane_launch else mismatch


def _non_paid_launch_error(ratings, consumed, node_type, risk, *, routing=None) -> Optional[str]:
    """Authorize a non-paid route's launch_model, scoped by group when present."""
    group = consumed.get("group")
    matches = _rating_matches(ratings, consumed, node_type, risk, group=group)
    if exec_local._is_deepseek_dispatch(
        model=consumed.get("model"), family=consumed.get("family"), lane=consumed.get("lane"),
    ):
        if consumed.get("agent") == "codex":
            return "launch_model_unqualified"
        if consumed.get("paid") is not False:
            return "route_launch_model_mismatch"
        if (
            consumed.get("family") != "deepseek"
            or not isinstance(consumed.get("model"), str)
            or exec_local.infer_family_from_model(consumed["model"]) != "deepseek"
            or not isinstance(routing, Mapping)
            or not exec_local._is_canonical_str(group)
        ):
            return "route_launch_model_mismatch"
        members = route._trusted_group_members(routing, group)
        if members is None or consumed.get("account") not in members:
            return "route_launch_model_mismatch"
        if route._deepseek_in_paid_accounts(routing, group, consumed.get("account")):
            return "route_launch_model_mismatch"
        lanes_doc, cfg_err = _policy_doc("lanes.json")
        if cfg_err is not None:
            return "missing_lanes_config" if getattr(cfg_err, "kind", None) == "missing" else "invalid_lanes_config"
        if not route._valid_lanes_config(lanes_doc):
            return "invalid_lanes_config"
        lane = next((row for row in lanes_doc["lanes"] if row.get("id") == consumed.get("lane")), None)
        if (
            lane is None
            or lane.get("agent") != consumed.get("agent")
            or lane.get("account_lane") != "deepseek"
            or lane.get("key") != "gateway"
            or not matches
            or any(rating.get("metered") is True for rating in matches)
        ):
            return "route_launch_model_mismatch"
        lane_lm = lane.get("launch_model")
        if not exec_local.is_group_launch_model(lane_lm):
            return "launch_model_unqualified"
        if "launch_model" not in consumed:
            return "launch_model_unqualified"
        err = _rating_launch_error(matches, consumed)
        if err is not None:
            return err
        if not (
            exec_local.group_launch_model_matches(consumed["launch_model"], lane_lm)
            and exec_local.valid_launch_model(
                consumed["launch_model"], consumed["model"], allowed_groups=frozenset({lane_lm}),
            )
        ):
            return (
                "launch_model_unqualified"
                if not exec_local.is_group_launch_model(consumed["launch_model"])
                else "route_launch_model_mismatch"
            )
        catalog_entries = route._resolve_catalog_entries({})
        if not route.deepseek_1214_version_evidence_ok(
            catalog_entries, consumed.get("model"), consumed.get("effort"),
        ):
            return "deepseek_1214_evidence_required"
        return None
    if consumed.get("agent") == "codex":
        lanes_doc, cfg_err = _policy_doc("lanes.json")
        if cfg_err is not None:
            return "missing_lanes_config" if getattr(cfg_err, "kind", None) == "missing" else "invalid_lanes_config"
        if not route._valid_lanes_config(lanes_doc):
            return "invalid_lanes_config"
        lane = next((row for row in lanes_doc["lanes"] if row.get("id") == consumed.get("lane")), None)
        if lane is None or lane.get("agent") != consumed.get("agent"):
            return _rating_launch_error(matches, consumed)
        if "launch_model" not in consumed:
            if route._is_trusted_local_oauth_lane(lane):
                if consumed.get("paid") is not False or not matches:
                    return "route_launch_model_mismatch"
                if any(route._rating_launch_unqualified(rating) for rating in matches):
                    return "launch_model_unqualified"
                return None
            if lane.get("key") == "gateway":
                return ("route_launch_model_mismatch" if any("launch_model" in rating for rating in matches)
                        else "launch_model_unqualified")
            if lane.get("key") == "oauth":
                return "route_launch_model_mismatch"
        else:
            if lane.get("key") == "oauth":
                return "route_launch_model_mismatch"
            if lane.get("key") == "gateway":
                err = _rating_launch_error(matches, consumed)
                if err is not None:
                    return err
                if route.parse_qualified_launch_model(consumed["launch_model"]) is None:
                    return "launch_model_unqualified"
                return None
    return _rating_launch_error(matches, consumed)


def _load_allowed_models_by_agent(consumed=None, node_type=None, *, risk="normal") -> Tuple[Optional[Dict[str, Tuple[str, ...]]], Optional[str]]:
    routing, cfg_err = _policy_doc("routing.json")
    if cfg_err is not None: return None, str(cfg_err)
    disabled = route._disabled_model_set(routing)
    ratings = routing.get("ratings") if isinstance(routing, Mapping) else None
    if disabled is None or not isinstance(ratings, list): return None, "invalid_model_config"
    if route._invalid_launch_models(routing): return None, "invalid_launch_model"
    if consumed is not None and consumed.get("paid") is True:
        paid_err = _paid_lane_launch_error(routing, ratings, disabled, consumed, node_type, risk)
        if paid_err is not None: return None, paid_err
    elif consumed is not None:
        rating_err = _non_paid_launch_error(ratings, consumed, node_type, risk, routing=routing)
        if rating_err is not None: return None, rating_err
    by_agent: Dict[str, set] = {}
    for rating in ratings:
        if not isinstance(rating, Mapping): continue
        agent = rating.get("agent")
        model = route._normalize_model(rating.get("model"), disabled)
        if exec_local._is_canonical_str(agent) and agent in exec_local._AGENT_COMPAT_FAMILIES and model is not None and not any(ch.isspace() for ch in model): by_agent.setdefault(agent, set()).add(model)
    if not by_agent: return None, "invalid_model_config"
    return {agent: tuple(sorted(models)) for agent, models in by_agent.items()}, None


def _compose_spec(raw: str, *, node_id: str, task_id: str, attempt_id: int, branch: str) -> str:
    return (f"{raw.strip()}\n\n---\nnode_id: {node_id}\ntask_id: {task_id}\n"
            f"attempt_id: {attempt_id}\nbranch: {branch}")


def _scratch_rule(path: str) -> str:
    return (f"Temporary files: put every temporary file, folder or clone that you make outside the repository below this folder, "
            f"and create it first: {path}\nIt is deleted after your task, so leave no result there and stop what you started from it. "
            "Files whose path this task names stay where it says. If you cannot use that path, for example because it is "
            "too long for a socket, work as usual and delete what you made.")


def worker_done_from_inbox(doc: Mapping[str, Any], dispatch_id: str, limit: int) -> Dict[str, Any]:
    result = doc.get("result")
    if doc.get("ok") is False or not isinstance(result, dict) or not isinstance(result.get("messages"), list): raise ValueError(f"invalid inbox response for {dispatch_id}")
    messages = result["messages"]
    for message in messages:
        if not isinstance(message, dict) or message.get("type") != "worker_done": continue
        payload = message.get("payload")
        if isinstance(payload, str):
            try: payload = json.loads(payload)
            except ValueError: continue
        if isinstance(payload, dict) and payload.get("dispatchId") == dispatch_id: return {k: payload[k] for k in _WORKER_DONE_KEYS if payload.get(k) is not None}
    truncated = result.get("truncated") or len(messages) >= limit
    suffix = " (inbox may be truncated)" if truncated else ""
    raise ValueError(f"worker_done for {dispatch_id} not found{suffix}")


class _PostSeatRefused(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


def _refuse_dispatch(reason: str, **extra: Any) -> Tuple[int, Dict[str, Any]]:
    return 1, {"dispatched": False, "dispatch_outcome": "refused", "reason": reason, **extra}


def _dispatch_seat(locks, ledger, key, *, placement, lane, kind, driver_slot):
    """Acquire or verify a seat and make a non-local dispatch visible to host counts."""
    local = placement == "local"
    # A limits replacement must not split the host and placement decisions across two versions.
    caps = slots.load_caps()
    mapped = slots.host_of(caps, placement) is not None
    placement_only = slots.placement_takes_cap_seat(placement, caps=caps)
    # The driver holds seats only for local and mapped placements.
    owns_seat = placement_only or (driver_slot is None and (local or mapped))
    if owns_seat:
        locks.enter_context(slots.take(key, placement=placement, lane=lane, kind=kind,
                                       caps=caps, placement_only=placement_only))
    elif mapped:
        locks.enter_context(slots.share_driver_slot(key, placement=placement, lane=lane, kind=kind))
    elif local and not slots.is_held(key, placement=placement, lane=lane, kind=kind):
        raise slots.SlotError("the matching driver slot is absent", code="driver_slot_not_held")
    if not local:
        # Local execution registers the ledger through its launch reservation.
        host_reservations.register_state_dir(ledger.state_dir)
    return owns_seat


def _refuse_dispatch_seat(exc):
    if isinstance(exc, slots.SlotRefused):
        return _refuse_dispatch("workro_inflight_cap", slot_reason=exc.code)
    return _refuse_dispatch(exc.code)


def _resolve_dispatch_rules_digest(
    is_non_repo: bool,
    target_repo_key: Optional[str],
    cfg: Optional[exec_local.LocalExecConfig],
    *,
    resolved_base: Optional[str] = None,
    target_placement: Optional[str] = None,
    is_rework: bool = False,
) -> Tuple[Optional[str], Optional[exec_local.LocalExecConfig], Optional[str]]:
    if is_non_repo or not target_repo_key: return None, cfg, None
    if cfg is None:
        try: cfg = exec_local.load_local_exec_config()
        except exec_local.ExecLocalError as exc: return None, None, exc.code
    repo_path = cfg.repos.get(target_repo_key)
    if repo_path is None: return None, cfg, None
    if target_placement is not None and target_placement != "local" and is_rework: return None, cfg, None
    if resolved_base is not None:
        digest, err = rule_bundle.verify_git_commit_rules(repo_path, resolved_base)
        return digest, cfg, err
    digest, err = rule_bundle.verify_checkout_rules(repo_path)
    return digest, cfg, err


def _safe_optional_ledger_str(key: str, val: Any) -> Optional[str]:
    if not isinstance(val, str) or not val.strip(): return None
    try: _ledger._validate_scalar(key, val, *_ledger._FIELD_SCHEMAS[key])
    except _ledger.LedgerError: return None
    return val


def _check_dispatch_placement(consumed: Mapping[str, Any], placement_constraint: Optional[str]) -> Optional[str]:
    if placement_constraint is None: return None
    err, _ = route.parse_run_placement_constraint(placement_constraint)
    if err is not None: return err
    lanes_doc, cfg_err = _policy_doc("lanes.json")
    if cfg_err is not None: return "invalid_lanes_config"
    return route.check_route_satisfies_constraint(consumed, placement_constraint, lanes_doc)


def _dispatch_outcome(result: Any) -> str:
    if result.submitted is True and result.status in ("submitted", "completed"): return "dispatched"
    if "timeout" in (result.reason or ""): return "timed_out"
    if result.status in ("unknown_submitted", "before_submit_point", "backpressure"): return "dispatch_failed"
    return "refused"


def _resolve_claude_cloud_review_target(
    events: Sequence[Mapping[str, Any]],
    state_dir: str,
    validated: exec_local.DispatchRecord,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Resolve (receipt_sha, branch_to_review, err) for a cloud review node from the bound writer."""
    writer_sub, writer_rec = exec_local._bound_writer_completed_pair(events, state_dir, validated.node_id)
    tip = accept._normalize_git_sha(writer_rec.get("commit")) if writer_rec else None
    writer_branch, br_err = remote_dispatch._resolve_writer_target_branch(writer_sub, writer_rec)
    if br_err == "writer_branch_mismatch":
        return None, None, "writer_branch_mismatch"
    if (
        tip is None
        or not writer_sub
        or writer_sub.get("repo") != validated.target_repo_key
        or br_err is not None
        or not writer_branch
    ):
        return None, None, "missing_remote_writer_revision"
    if validated.tip_sha is not None and accept._normalize_git_sha(validated.tip_sha) != tip:
        return None, None, "review_tip_mismatch"
    w_fam = accept.normalize_family(writer_sub.get("family"))
    w_mod_fam = accept.infer_family_from_model(writer_sub.get("model")) if "model" in writer_sub else None
    if w_fam == validated.family or w_mod_fam == validated.family:
        return None, None, "same_family_reviewer"
    if "model" in writer_sub and (w_mod_fam is None or (w_fam is not None and w_fam != w_mod_fam)):
        return None, None, "writer_family_mismatch"
    if w_fam is None and w_mod_fam is None:
        return None, None, "unknown_writer_family"
    return tip, writer_branch, None


def _drop_unlaunched_files(ledger: Ledger, record: exec_local.DispatchRecord) -> None:
    """Remove the prompt that a stop before the launch record left for this rework attempt and lane.

    The caller holds the ledger lock. Any trace of a launch keeps the files, so the lane still refuses."""
    if exec_local._check_ledger_dispatch_allowed(ledger, record) is not None or any(
        ev.get("type") == "submit" and ev.get("node") == record.node_id and ev.get("attempt") == record.attempt_id
        for ev in ledger.read_events()
    ):
        return
    try:
        path = lambda kind, leaf: exec_local._attempt_subpath(ledger.state_dir, kind, record, leaf)
        if os.path.lexists(path("cursor_claims", "in-flight.json")):
            return
        for leftover in (path("specs", exec_local._spec_leaf(record)), path("vm_tarballs", f"attempt-{record.attempt_id}.tar.gz")):
            Path(leftover).unlink(missing_ok=True)
    except (exec_local.ExecLocalError, OSError):
        return  # The lane reports the file it cannot replace.


def dispatch_node(
    *, ledger: Ledger, node_id: str, spec_file: str,
    find_node_context: Callable[[Sequence[Mapping[str, Any]], Ledger, str], Tuple[Any, Any, Any]],
    handover_record_loader: Callable[[Mapping[str, Any], str], Dict[str, Any]],
    base_sha: Optional[str] = None, tip_sha: Optional[str] = None, diff_sha256: Optional[str] = None,
    branch: Optional[str] = None, lane_override: Optional[str] = None, agent_override: Optional[str] = None,
    account_override: Optional[str] = None, model_override: Optional[str] = None,
    placement_constraint: Optional[str] = None, timeout_s: Optional[float] = None,
    runner: Optional[Callable[..., Any]] = None, now: Optional[float] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Validate preconditions and execute the latest fenced route once."""
    from . import plane_status

    if timeout_s is not None and not vm_adapter._valid_timeout(timeout_s): return _refuse_dispatch("invalid_timeout")
    if placement_constraint is not None:
        pl_err, _ = route.parse_run_placement_constraint(placement_constraint)
        if pl_err is not None: return _refuse_dispatch(pl_err)
    driver_slot = os.environ.get(DRIVER_SLOT_ENV)
    with ExitStack() as vm_lock:
        vm_lock.enter_context(ledger.exclusive_lock())
        ctx, err = load_node_state(
            ledger, node_id, find_node_context,
            require_active=True, reject_done=True, require_claim_reason="node_not_claimed",
        )
        if err or ctx is None: return _refuse_dispatch(err or "unknown_node")
        handover, node, state, task_id = ctx["handover"], ctx["node"], ctx["state"], ctx["task_id"]
        node_type = node.get("type")
        model_free = node_type == "vm_accept"
        route_idx, route_ev, consumed, route_err = _consume_route(
            ctx["events"], node_id, state["fence"], ctx["claim_idx"],
            {"lane": lane_override, "agent": agent_override, "account": account_override, "model": model_override}, model_free=model_free,
        )
        if route_err or consumed is None or route_ev is None: return _refuse_dispatch(route_err or "missing_route")
        if pl_check_err := _check_dispatch_placement(consumed, placement_constraint): return _refuse_dispatch(pl_check_err)
        exec_lane, target_placement = consumed["lane"], consumed["placement"]
        if driver_slot is not None and (target_placement != "local") != (driver_slot == NONLOCAL_DISPATCH):
            return _refuse_dispatch("driver_slot_route_mismatch")
        if reason := (None if model_free and target_placement in _VM_ACCEPT_PLACEMENTS
                      else route.vm_placement_refusal(target_placement, node_type)):
            return _refuse_dispatch(reason)
        initial_fence, initial_attempt, initial_events = state["fence"], state["attempt"], ctx["events"]
        if exec_lane in failed_lanes(initial_events, node_id, initial_attempt, fence=initial_fence): return _refuse_dispatch("lane_already_failed", failure_class="pre_submit_failure")
        if model_free:
            sha = vm_adapter.vm_accept_sha(node.get("base_sha"))
            if sha is None or any(value is not None and vm_adapter.vm_accept_sha(value) != sha for value in (base_sha, tip_sha)):
                return _refuse_dispatch("invalid_vm_sha")
            if branch is not None or diff_sha256 is not None:
                return _refuse_dispatch("invalid_vm_accept_options")
            with ExitStack() as vm_seats:
                return _execute_vm_accept(ledger, ctx, consumed, route_ev, spec_file=spec_file,
                                          load_record=handover_record_loader, timeout_s=timeout_s, now=now, unlock=vm_lock.close,
                                          seats=vm_seats, driver_slot=driver_slot)
        if node_type not in _LOCAL_NODE_TYPES: return _refuse_dispatch("unsupported_local_node_type")
        if target_placement == "local":
            # Check non-repo launches here too, before model loading can mask
            # a missing or malformed routing policy.
            pre_lane_cfg, pre_local_cfg, pre_env_err = _local_launch_configs(exec_lane)
            _, pre_ban_err = _check_local_native_cloud_policy(
                cur=ctx, ledger=ledger, handover_record_loader=handover_record_loader,
                node_type=node_type, declared_agent=consumed["agent"],
                lane_cfg=pre_lane_cfg, local_cfg=pre_local_cfg,
            )
            if pre_ban_err is not None:
                return _refuse_dispatch(pre_ban_err)
        if target_placement == "local" and node_type in ("implement", "review"):
            if pre_env_err is not None and (base_sha or node.get("base_sha")):
                return _refuse_dispatch(pre_env_err)
            reason = exec_local.prepare_local_base(node.get("repo"), base_sha or node.get("base_sha"),
                                                  ledger.state_dir, adapt_command_runner(runner))
            if reason: return _refuse_dispatch(reason)
    try: raw_spec = read_regular_text(spec_file).strip()
    except (OSError, ValueError): return _refuse_dispatch("invalid_spec_file")
    if not raw_spec: return _refuse_dispatch("empty_spec_file")
    inflight_cap, plane_caps, placement_caps, lane_caps, host_mapped, cap_err = _load_inflight_cap_bundle()
    if (cap_err is not None or inflight_cap is None or plane_caps is None
            or placement_caps is None or lane_caps is None or host_mapped is None):
        return _refuse_dispatch(cap_err or "invalid_config")
    if _inflight_cap_exceeded(
        initial_events, target_placement, inflight_cap, placement_caps, exec_lane, lane_caps,
        plane_caps=plane_caps, host_mapped_placements=host_mapped,
    ):
        return _refuse_dispatch("workro_inflight_cap")
    risk = node.get("risk", "normal")
    allowed_models, models_err = _load_allowed_models_by_agent(consumed, node_type, risk=risk)
    if models_err is not None or allowed_models is None: return _refuse_dispatch(models_err or "invalid_model_config")
    resolved_branch = branch if branch is not None else default_branch_for_node(node_id)
    cmd_runner = adapt_command_runner(runner)
    is_non_repo = node_type in _NON_REPO_NODE_TYPES
    if target_placement == "local" and not is_non_repo:
        raw_spec += "\n\n" + _scratch_rule(exec_local.scratch_path(ledger.state_dir, task_id, node_id, initial_attempt, exec_lane))
    target_repo_key = None if is_non_repo else (node.get("repo") or handover.get("repo"))
    cfg: Optional[exec_local.LocalExecConfig] = None
    if is_non_repo: resolved_base = base_sha
    else:
        resolved_base = base_sha or node.get("base_sha") or handover_record_loader(handover, ledger.state_dir).get("base_sha")
        if resolved_base is None and target_repo_key:
            try: cfg = exec_local.load_local_exec_config()
            except exec_local.ExecLocalError as exc: return _refuse_dispatch(exc.code)
            repo_path = cfg.repos.get(target_repo_key)
            if repo_path and os.path.isdir(repo_path): resolved_base, _ = accept._read_head_commit(repo_path, cmd_runner, git_cmd=cfg.git_cmd)
        if not resolved_base: return _refuse_dispatch("missing_base_sha")
    is_rework = bool(node_type == "implement" and last_rework(initial_events, node_id))
    computed_rules_digest, cfg, rules_err = _resolve_dispatch_rules_digest(
        is_non_repo, target_repo_key, cfg, resolved_base=resolved_base,
        target_placement=target_placement, is_rework=is_rework,
    )
    if rules_err is not None: return _refuse_dispatch(rules_err)
    dispatch_record = exec_local.DispatchRecord(
            node_id=node_id, task_id=task_id, attempt_id=initial_attempt, lane=exec_lane,
            agent=consumed["agent"], model=consumed["model"], effort=consumed["effort"],
            launch_model=consumed.get("launch_model"), account_handle=consumed["account"],
            target_repo_key=target_repo_key, base_sha=resolved_base, owned_files=tuple(node.get("owned_files") or ()),
            spec_text=_compose_spec(raw_spec, node_id=node_id, task_id=task_id, attempt_id=initial_attempt, branch=resolved_branch),
            node_type=node_type, family=consumed["family"], fence=initial_fence,
            risk=node.get("risk") or handover.get("risk"), tip_sha=tip_sha, diff_sha256=diff_sha256,
            branch=resolved_branch, rules_digest=computed_rules_digest,
            review_task_text=(accept.load_review_task_text(ledger.state_dir, node_id, initial_attempt, raw_spec)
                              if node_type == "review" and target_placement in cursor_cloud._CLOUD_ROWS else None),
        )
    try:
        try:
            validated = exec_local.validate_dispatch(
                dispatch_record, allowed_models_by_agent=allowed_models, target_placement=target_placement,
            )
        except TypeError as exc:
            if "unexpected keyword argument 'target_placement'" not in str(exc):
                raise
            validated = exec_local.validate_dispatch(dispatch_record, allowed_models_by_agent=allowed_models)
    except exec_local.ExecLocalError as exc: return _refuse_dispatch(exc.code)

    tightest_data_level: List[Optional[str]] = [None]
    cached_launch_identity: List[Optional[Tuple[Any, ...]]] = [None]

    def _resolve_dispatch_data_level(cur: Mapping[str, Any]) -> Tuple[Optional[str], Any, Any]:
        from . import cli

        try:
            cur_record = handover_record_loader(cur["handover"], ledger.state_dir)
        except (OSError, ValueError, KeyError, TypeError, _scheduler.GraphError):
            return "malformed_handover_record", None, None
        eff_level, dl_err, merged_policy = cli.resolve_node_effective_data_level(
            cur["node"], cur_record, cur["handover"], None, cur["events"],
            ledger.state_dir, cur["scheduler"].nodes,
        )
        if eff_level is not None:
            tightest_data_level[0] = (
                eff_level if tightest_data_level[0] is None
                else policy._stricter_data_level(tightest_data_level[0], eff_level)
            )
        if dl_err is not None:
            return dl_err, cur_record, merged_policy
        if tightest_data_level[0] == policy.NO_MODEL_LEVEL:
            return policy.DATA_LEVEL_NO_MODEL_REASON, cur_record, merged_policy
        if tightest_data_level[0] == "local_only" and target_placement != "local":
            return "data_level_local_only", cur_record, merged_policy
        if target_placement != "local" and merged_policy is not None:
            repos_to_check = []
            own_repo = (cur["node"].get("repo") if isinstance(cur["node"], Mapping) else None) or (
                cur["handover"].get("repo") if isinstance(cur["handover"], Mapping) else None
            )
            if own_repo:
                repos_to_check.append(own_repo)
            for wrepo in cli._writer_repos_for_review(cur["node"], cur_record, None, cur["events"], ledger.state_dir):
                if wrepo and wrepo not in repos_to_check:
                    repos_to_check.append(wrepo)
            for check_repo in repos_to_check:
                if target_placement in policy.policy_denied_placements(check_repo, merged_policy):
                    return policy.PLACEMENT_DENIED_BY_POLICY_REASON, cur_record, merged_policy
        return None, cur_record, merged_policy

    def _check_dispatch_data_level(cur: Mapping[str, Any]) -> Optional[str]:
        return _resolve_dispatch_data_level(cur)[0]

    def _checked_local_environment(cur, cur_record, merged_policy, *, exec_config=None, expected_identity=None):
        lane, local, _, _, env_err = exec_local.resolve_dispatch_environment(
            validated, exec_config=exec_config, require_limits=True,
        )
        # Binding errors can themselves indicate drift. The resolver
        # discards the lane on contradiction, so recover it for the ban
        # check only. Never dispatch through a failed environment check.
        if env_err == "contradictory_lane_agent":
            lane, local, _ = _local_launch_configs(exec_lane)
        if lane is None or local is None:
            return None, None, None, env_err or "invalid_config"
        identity, ban_err = _check_local_native_cloud_policy(
            cur=cur, ledger=ledger, handover_record_loader=handover_record_loader,
            node_type=node_type, declared_agent=consumed["agent"],
            lane_cfg=lane, local_cfg=local, validated=validated, expected_identity=expected_identity,
            cur_record=cur_record, merged_policy=merged_policy, has_resolved_data_level=True,
        )
        return lane, local, identity, ban_err or env_err

    def _recheck_under_lock() -> Optional[str]:
        cur, cur_err = load_node_state(ledger, node_id, find_node_context, reject_done=True)
        if cur_err or cur is None: return cur_err or "unknown_node"
        st = cur["state"]
        if not st["active"] or st.get("status") == "superseded" or st["fence"] != initial_fence or st["attempt"] != initial_attempt: return "stale_fence_at_submit"
        cur_ridx, cur_rev = latest_route_event(cur["events"], node_id)
        if cur_ridx != route_idx or cur_rev != route_ev: return "route_changed_at_submit"
        if pl_recheck_err := _check_dispatch_placement(consumed, placement_constraint): return pl_recheck_err
        dl_recheck_err, cur_record, merged_policy = _resolve_dispatch_data_level(cur)
        if dl_recheck_err is not None: return dl_recheck_err
        if target_placement == "local":
            _, _, _, env_err = _checked_local_environment(
                cur, cur_record, merged_policy, expected_identity=cached_launch_identity[0],
            )
            if env_err is not None:
                return env_err
        _, config_err = _load_allowed_models_by_agent(consumed, node_type, risk=risk)
        if config_err: return config_err
        fresh_cap, fresh_plane_caps, fresh_placement_caps, fresh_lane_caps, fresh_host_mapped, fresh_cap_err = _load_inflight_cap_bundle()
        if (fresh_cap_err is not None or fresh_cap is None or fresh_plane_caps is None
                or fresh_placement_caps is None or fresh_lane_caps is None or fresh_host_mapped is None):
            return fresh_cap_err or "invalid_config"
        if _inflight_cap_exceeded(
            cur["events"], target_placement, fresh_cap, fresh_placement_caps, exec_lane, fresh_lane_caps,
            plane_caps=fresh_plane_caps, host_mapped_placements=fresh_host_mapped,
        ):
            return "workro_inflight_cap"
        return None

    def _recheck_vm_under_lock() -> Optional[str]:
        if check_err := _recheck_under_lock():
            return check_err
        fresh_events = ledger.read_events()
        if block_reason := plane_status.dispatch_block(
            fresh_events, route_ev, datetime.now(timezone.utc).timestamp(), ledger.state_dir,
        ):
            return block_reason
        if exec_lane in failed_lanes(fresh_events, node_id, initial_attempt, fence=initial_fence):
            return "lane_already_failed"
        if any(
            ev.get("type") == "submit" and ev.get("node") == node_id and ev.get("attempt") == initial_attempt
            for ev in fresh_events
        ):
            return "prior_attempt_pending_submit"
        return None

    if target_placement != "local":
        cloud_placement = target_placement in cursor_cloud._CLOUD_ROWS
        cloud_review = cloud_placement and node_type == "review"
        if cloud_review and target_placement == cursor_cloud.PLACEMENT and cursor_cloud.review_environments() is None:
            return _refuse_dispatch("cloud_review_not_routed")
        # A rework checkout must take precedence over the configured remote default base.
        remote_node = dict(node, base=resolved_base) if is_rework else node
        exec_fn = cursor_cloud.execute_cursor_cloud if cloud_placement else remote_dispatch.execute_remote
    elif target_placement == "local":
        cloud_review = False
        pre_dl_err, pre_record, pre_merged_policy = _resolve_dispatch_data_level(ctx)
        if pre_dl_err is not None:
            return _refuse_dispatch(pre_dl_err)
        lane_cfg, local_cfg, bound_identity, env_err = _checked_local_environment(
            ctx, pre_record, pre_merged_policy, exec_config=cfg,
        )
        if env_err is not None:
            return _refuse_dispatch(env_err)
        cached_launch_identity[0] = bound_identity
        exec_kwargs: Dict[str, Any] = {
            "ledger": ledger, "runner": cmd_runner, "exec_config": local_cfg,
            "lanes_config": {lane_cfg.lane_id: lane_cfg}, "allowed_models_by_agent": allowed_models,
            "now": now, "pre_submit_check": _recheck_under_lock,
            **({"timeout_s": float(timeout_s)} if timeout_s is not None else {}),
        }
    if target_placement != "local":
        if pre_dl_err := _check_dispatch_data_level(ctx):
            return _refuse_dispatch(pre_dl_err)
    vm_free_writer = False
    with ExitStack() as seats, ExitStack() as ledger_lock:
        ledger_lock.enter_context(ledger.exclusive_lock())
        if check_err := _recheck_under_lock(): return _refuse_dispatch(check_err)
        locked_events = ledger.read_events()
        reason = plane_status.dispatch_block(locked_events, route_ev, datetime.now(timezone.utc).timestamp(), ledger.state_dir)
        if reason: return _refuse_dispatch(reason)
        if exec_lane in failed_lanes(locked_events, node_id, initial_attempt, fence=initial_fence): return _refuse_dispatch("lane_already_failed", failure_class="pre_submit_failure")
        extra: Dict[str, Any] = {}
        if cloud_review:
            receipt_sha, branch_to_review, target_err = _resolve_claude_cloud_review_target(locked_events, ledger.state_dir, validated)
            if target_err or not receipt_sha or not branch_to_review:
                return _refuse_dispatch(target_err or "missing_remote_writer_revision")
        key = slot_key(ledger.state_dir, task_id, node_id, initial_attempt, initial_fence)
        kind = "light" if node_type == "review" else "heavy"
        if target_placement == "local" and driver_slot is not None and driver_slot != f"{key}:{exec_lane}":
            return _refuse_dispatch("driver_slot_route_mismatch")

        def launch_slot():
            if _dispatch_seat(seats, ledger, key, placement=target_placement, lane=exec_lane,
                              kind=kind, driver_slot=driver_slot):
                extra["slot_holder"] = "dispatch"
            if check_err := _recheck_under_lock():
                raise _PostSeatRefused(check_err)

        cursor_config = None
        if target_placement == cursor_cloud.PLACEMENT:
            cursor_config = cursor_cloud._load_cursor_dispatch_config(
                check_exec=cmd_runner is None, state_dir=ledger.state_dir,
            )
        try:
            if (target_placement != "local" or driver_slot is not None) and not (cursor_config and cursor_config.preflight_error):
                launch_slot()
            if target_placement == "local":
                result = exec_local.execute_local(
                    validated, launch_slot=launch_slot if driver_slot is None else None, **exec_kwargs,
                )
        except _PostSeatRefused as exc:
            return _refuse_dispatch(exc.reason)
        except (slots.SlotError, host_reservations.HostReservationError) as exc:
            return _refuse_dispatch_seat(exc)
        if cloud_review:
            rev_res = cursor_cloud.execute_cursor_cloud_review(
                validated,
                receipt_sha=receipt_sha,
                branch_to_review=branch_to_review,
                placement=target_placement,
                ledger=ledger,
                handover=handover,
                node=remote_node,
                runner=cmd_runner,
                now=now,
                timeout_s=timeout_s,
                pre_submit_check=_recheck_under_lock,
            )
            result = rev_res.execution or exec_local._result_from_dispatch(
                validated, status=rev_res.status, submitted=rev_res.submitted,
                retryable=rev_res.retryable, slot_kept=rev_res.slot_kept,
                dispatch_id=rev_res.dispatched_agent_id, reason=rev_res.reason,
                exit_code=rev_res.exit_code,
            )
            if rev_res.submitted is True and rev_res.status == "submitted":
                for key, val in (
                    ("review_branch", rev_res.review_branch),
                    ("receipt_sha", rev_res.receipt_sha),
                    ("verdict_file", rev_res.verdict_file),
                    ("expires_at", rev_res.expires_at),
                ):
                    if val is not None:
                        extra[key] = val
        elif target_placement != "local":
            if is_rework:
                _drop_unlaunched_files(ledger, validated)
            vm_free_writer = (not cloud_placement) and remote_dispatch._uses_vm_free_writer(validated, target_placement)
            if vm_free_writer:
                # Release the outer ledger lock before invoking the VM writer so its inner
                # critical sections release the flock across VM acquire, execution, and release.
                # The capacity seat stays held in `seats`.
                ledger_lock.close()
            result = exec_fn(
                validated, placement=target_placement, ledger=ledger, handover=handover, node=remote_node,
                runner=cmd_runner, now=now, timeout_s=timeout_s,
                pre_submit_check=_recheck_vm_under_lock if vm_free_writer else _recheck_under_lock,
                **({"_cursor_config": cursor_config} if cursor_config is not None else {}),
            )
        # A Cursor review that surely did not start leaves the lane, whatever status the refusal has.
        not_started = result.status == "before_submit_point" or (
            cloud_review and target_placement == cursor_cloud.PLACEMENT and result.submitted is False
            and not result.slot_kept and result.reason not in _NOT_LANE_FAILURE_REASONS)
        if not_started or result.status == "unknown_submitted":
            with (ledger.exclusive_lock() if vm_free_writer else nullcontext()):
                diagnostic: Dict[str, Any] = {
                    "node": node_id, "lane": exec_lane, "attempt": initial_attempt, "fence": initial_fence,
                    "reason": _safe_optional_ledger_str("reason", result.reason) or result.status,
                }
                if result.exit_code is not None: diagnostic["exit_code"] = result.exit_code
                has_submit = any(ev.get("type") == "submit" and ev.get("node") == node_id and ev.get("attempt") == initial_attempt for ev in ledger.read_events())
                pre_submit = not_started and result.submitted is False and not result.dispatch_id and not has_submit
                if pre_submit:
                    ledger.append({**diagnostic, "type": "dispatch_failed", "status": "pre_submit_failure"})
                    extra["failure_class"] = "pre_submit_failure"
                elif result.status != "rejected":
                    for key, val in (("sample_ref", result.dispatch_id), ("branch", result.branch)):
                        if safe := _safe_optional_ledger_str(key, val): diagnostic[key] = safe
                    ledger.append({**diagnostic, "type": "dispatch_unknown", "status": "submission_unknown"})
                    extra.update(failure_class="submission_unknown", terminal_reason="submission_unknown")
    accepted = result.submitted is True and result.status in ("submitted", "completed")
    return (0 if accepted else 1), {"dispatched": accepted, "dispatch_outcome": _dispatch_outcome(result), "route": consumed, **asdict(result), **extra}


def _identity_mismatch(report_doc: Mapping[str, Any], node_id: str, task_id: str, attempt: int) -> bool:
    for key, expected, as_int in (("node_id", node_id, False), ("task_id", task_id, False), ("attempt_id", attempt, True), ("attempt", attempt, True)):
        if key not in report_doc: continue
        got = report_doc[key]
        if (as_int and (not exec_local._is_strict_int(got) or got != expected)) or (not as_int and got != expected): return True
    return False


def _validate_report_doc(
    report_doc: Mapping[str, Any], *, node_id: str, task_id: str, attempt: int, expected_did: str, routed_family: str,
) -> Optional[str]:
    """Total pre-write report validation so malformed/mismatched reports write nothing."""
    if any(flag in report_doc and not isinstance(report_doc[flag], bool) for flag in ("timeout", "lost_reply")): return "invalid_report_file"
    rep_did = report_doc.get("dispatch_id")
    if not exec_local._is_valid_dispatch_id(rep_did) or rep_did != expected_did: return "worker_report_dispatch_id_mismatch"
    if _identity_mismatch(report_doc, node_id, task_id, attempt): return "worker_report_identity_mismatch"
    if "family" in report_doc:
        rfam = report_doc["family"]
        if not exec_local._is_canonical_str(rfam) or rfam not in exec_local.VALID_FAMILIES: return "worker_report_invalid_family"
        if rfam != routed_family: return "worker_report_family_mismatch"
    checks = (
        ("served_model", "worker_report_invalid_model", lambda val: val.lower() in exec_local.FORBIDDEN_MODELS or exec_local._contains_sensitive_ledger_value(val)),
        ("account_handle", "worker_report_invalid_account", lambda val: val.lower() == "unknown" or not exec_local._HANDLE_RE.match(val) or exec_local._contains_sensitive_ledger_value(val)),
    )
    for key, err, bad in checks:
        if key not in report_doc: continue
        val = report_doc[key]
        if not exec_local._is_canonical_str(val) or bad(val): return err
    is_lost = report_doc.get("timeout") is True or report_doc.get("lost_reply") is True
    exit_code = report_doc.get("exit_code")
    if (not is_lost and not exec_local._is_strict_int(exit_code)) or (
        is_lost and "exit_code" in report_doc and exit_code is not None and not exec_local._is_strict_int(exit_code)
    ):
        return "worker_report_missing_exit_code"
    return None


def _bad_worker_done(reason: str = "invalid_report_file"):
    return None, None, reason


def _normalize_worker_done_payload(
    report_doc: Mapping[str, Any], *, expected_did: str, require_report_path: bool = False,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, str]], Optional[str]]:
    """Validate and map an Orca worker_done JSON payload, or return (None, None, None) for legacy reports."""
    if not any(key in report_doc for key in _WORKER_DONE_KEYS): return None, None, None
    keys = set(report_doc)
    task_id, dispatch_id, outcome = report_doc.get("taskId"), report_doc.get("dispatchId"), report_doc.get("outcome")
    report_path = report_doc.get("reportPath")
    if not _WORKER_DONE_REQUIRED_KEYS.issubset(keys) or not keys.issubset(_WORKER_DONE_KEYS): return _bad_worker_done()
    if not exec_local._is_canonical_str(task_id) or not isinstance(dispatch_id, str): return _bad_worker_done()
    if not exec_local._is_valid_dispatch_id(dispatch_id) or dispatch_id != expected_did: return _bad_worker_done("worker_report_dispatch_id_mismatch")
    if not isinstance(outcome, str) or outcome not in _WORKER_DONE_OUTCOMES: return _bad_worker_done()
    if report_path is None and require_report_path: return _bad_worker_done()
    if report_path is not None and (not exec_local._is_canonical_str(report_path) or not os.path.isabs(report_path)): return _bad_worker_done()
    meta = {"taskId": task_id, **({"reportPath": report_path} if report_path is not None else {})}
    return {"dispatch_id": dispatch_id, "exit_code": _WORKER_DONE_OUTCOMES[outcome]}, meta, None


def report_node(
    *,
    ledger: Ledger,
    node_id: str,
    report_file: str,
    find_node_context: Callable[[Sequence[Mapping[str, Any]], Ledger, str], Tuple[Any, Any, Any]],
    now: Optional[float] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Bind a terminal worker report to its write-ahead claim and submit event."""
    with ledger.exclusive_lock():
        ctx, err = load_node_state(
            ledger, node_id, find_node_context,
            require_active=True, allow_superseded=True, reject_done=True, require_claim_reason="node_not_claimed",
        )
        if err or ctx is None: return _refuse_report(err or "unknown_node")
        state, task_id = ctx["state"], ctx["task_id"]
        sub_ev, existing_rec, sub_err = find_bound_submit_and_receipt(
            ctx["events"], node_id, task_id, state["attempt"], state["fence"], ctx["claim_idx"], require_write_ahead=True
        )
        if sub_err or sub_ev is None: return _refuse_report(sub_err or "missing_submit")
        if remote_dispatch.orca_remote.is_orca_submit_event(sub_ev):
            orca_cfg, orca_err = remote_dispatch.orca_remote.load_orca_remote_config(check_exec=False)
            if orca_err or orca_cfg is None or not orca_cfg.enabled: return _refuse_report("remote_a_orca_unconfigured")
            return _refuse_report("remote_collect_required")
        _, rt_ev = latest_route_event(ctx["events"], node_id)
        if placement_of(rt_ev or {}, sub_ev) != "local": return _refuse_report("remote_collect_required")
        if existing_rec is not None: return _refuse_report("already_reported")
        try: report_doc, json_err = accept._loads_json_strict(read_regular_text(report_file))
        except (OSError, ValueError): report_doc, json_err = None, "invalid_report_file"
        if json_err is not None or report_doc is None: return _refuse_report("invalid_report_file")

        submitted_family = sub_ev.get("family")
        if not exec_local._is_canonical_str(submitted_family) or submitted_family not in exec_local.VALID_FAMILIES: return _refuse_report("missing_submit_family")
        expected_did = sub_ev["sample_ref"]
        normalized_doc, worker_done_meta, wd_err = _normalize_worker_done_payload(
            report_doc,
            expected_did=expected_did,
            require_report_path=(sub_ev.get("node_type") == "review"),
        )
        if wd_err is not None: return _refuse_report(wd_err)
        eff_report_doc: Mapping[str, Any] = normalized_doc if normalized_doc is not None else report_doc
        if normalized_doc is None:
            val_err = _validate_report_doc(
                report_doc,
                node_id=node_id,
                task_id=task_id,
                attempt=sub_ev["attempt"],
                expected_did=expected_did,
                routed_family=submitted_family,
            )
            if val_err is not None: return _refuse_report(val_err)

        raw_wt = sub_ev.get("worktree_path")
        wt = raw_wt if exec_local._is_canonical_str(raw_wt) else None
        execution = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True,
            lane=sub_ev["placement"], node_id=sub_ev["node"], task_id=task_id,
            attempt_id=sub_ev["attempt"], dispatch_id=expected_did, worktree_path=wt,
            base_sha=sub_ev.get("sha"), target_repo_key=sub_ev.get("repo"),
            node_type=sub_ev["node_type"], agent=sub_ev["agent"], model=sub_ev["model"],
            launch_model=sub_ev.get("launch_model"),
            rules_digest=sub_ev.get("rules_digest"),
            effort=sub_ev["effort"], account_handle=sub_ev["account"],
            family=sub_ev["family"], fence=sub_ev.get("fence"), branch=sub_ev.get("branch"),
        )
        wd_report_path = worker_done_meta.get("reportPath") if worker_done_meta is not None else None
        is_superseded = state.get("status") == "superseded"
        is_lost = eff_report_doc.get("timeout") is True or eff_report_doc.get("lost_reply") is True
        record_doc: Mapping[str, Any] = (
            {**eff_report_doc, "exit_code": 1}
            if is_superseded and not is_lost and eff_report_doc.get("exit_code") == 0
            else eff_report_doc
        )
        result = exec_local.record_worker_report(
            execution, record_doc, ledger=ledger, report_path=wd_report_path, now=now
        )
        if is_superseded:
            settled = (
                result.status == "failed"
                and not result.slot_kept
                and result.release_status in ("released", "stopped_and_released")
            )
            if settled:
                rel_ev: Dict[str, Any] = {
                    "type": "release",
                    "node": node_id,
                    "node_type": sub_ev["node_type"],
                    "graph": task_id,
                    "attempt": sub_ev["attempt"],
                    "fence": sub_ev["fence"],
                    "status": "attempt_failed",
                    "reason": "superseded",
                    "timestamp": exec_local._resolve_now(now),
                }
                if expected_did:
                    rel_ev["sample_ref"] = expected_did
                ledger.append(rel_ev)
            payload: Dict[str, Any] = {
                "reported": settled,
                "superseded": True,
                **asdict(result),
                **({"reason": "superseded"} if settled and not result.reason else {}),
            }
            if worker_done_meta is not None: payload.update(worker_done_meta)
            return (0 if settled else 1), payload
    ok = result.status == "completed"
    payload = {"reported": ok, **asdict(result)}
    if worker_done_meta is not None: payload.update(worker_done_meta)
    return (0 if ok else 1), payload


def driver_review(state_dir, review_id, receipt, bad, repo, base, tip, *, diff_sha256=None):
    """Read the completed review artifact bound to this writer's exact revision."""
    path = receipt.get("report_path")
    rc = receipt.get("exit_code")
    if (bad or receipt.get("status") != "completed" or
            (rc is not None and (type(rc) is not int or rc != 0)) or
            not isinstance(path, str) or not path or os.path.isabs(path) or path.startswith("~")):
        raise ValueError(f"review {review_id} did not complete cleanly in ledger")
    path, doc, err, detail = _read_verdict(state_dir, os.path.join(state_dir, path))
    if err or (doc["repo"], doc["base"], doc["tip"]) != (repo, base, tip): raise ValueError(f"review {review_id} invalid/mismatched verdict: {detail or err or 'binding_mismatch'}")
    if diff_sha256 is not None and doc["diff_sha256"] != diff_sha256: raise ValueError(f"review {review_id} invalid/mismatched verdict: diff_sha256")
    if receipt.get("reason") == "review_no_go" and doc["verdict"].lower() in accept.PASSING_VERDICTS: raise ValueError(f"review {review_id} conflicts with ledger")
    return doc, path


def latest_node(events: list[dict], nid: str) -> tuple[dict, dict, bool]:
    si = _rfind(events, lambda ev: ev.get("node") == nid and ev.get("type") == "submit" and ev.get("status") == "submitted")
    bad = any(
        e.get("node") == nid and (e.get("type") == "unknown_submitted" or (e.get("type") == "reject" and i > si))
        for i, e in host_reservations.replay_activity(events)
    )
    rec = next((e for e in reversed(events[si + 1:] if si >= 0 else events) if e.get("node") == nid and e.get("type") == "receipt" and (e.get("status") not in ("before_submit_point", "backpressure") or _scheduler.is_needs_human_receipt(e))), {})
    return (events[si] if si >= 0 else {}), rec, bad


def record_review_leg_failure(
    history: Ledger,
    node_id: str,
    *,
    reason: str,
    attempt: Optional[int] = None,
    dispatch_id: Optional[str] = None,
    now: Optional[float] = None,
    worker_released: bool = False,
) -> Dict[str, Any]:
    """Append a bound failed receipt for a dead/timed-out review leg if not already receipted."""
    if reason not in _REVIEW_DEAD_REASONS:
        raise ValueError(f"unexpected review leg failure reason: {reason!r}")
    ts = exec_local._resolve_now(now)
    with history.exclusive_lock():
        events = history.read_events()
        ci = latest_scheduler_claim_index(events, node_id)
        tail = events[ci + 1:] if ci >= 0 else events
        match_sub = lambda ev: (
            ev.get("node") == node_id
            and _is_open_submit(ev)
            and (dispatch_id is None or ev.get("sample_ref") in (None, dispatch_id))
        )
        si = _rfind(tail, match_sub)
        if si >= 0:
            sub_ev = tail[si]
            post_sub = [ev for ev in tail[si + 1:] if ev.get("node") == node_id]
        else:
            gi = _rfind(events, match_sub)
            sub_ev = events[gi] if gi >= 0 else {}
            post_sub = [ev for ev in events[gi + 1:] if ev.get("node") == node_id] if gi >= 0 else []
        existing = next(
            (
                ev for ev in reversed(post_sub)
                if ev.get("type") == "receipt"
                and (not is_before_submit_receipt(ev) or _scheduler.is_needs_human_receipt(ev))
            ),
            None,
        )
        if existing is not None:
            return dict(existing)
        rt_ev = next((ev for ev in reversed(tail) if ev.get("node") == node_id and ev.get("type") == "route"), {})
        if not rt_ev:
            _, rt_found = latest_route_event(events, node_id)
            rt_ev = dict(rt_found) if rt_found else {}
        receipt: Dict[str, Any] = {
            key: sub_ev[key]
            for key in _REVIEW_LEG_FAILURE_COPY_FIELDS
            if key in sub_ev and sub_ev[key] is not None
        }
        receipt["type"] = "receipt"
        receipt["node"] = node_id
        receipt.setdefault("node_type", "review")
        eff_attempt = receipt.get("attempt")
        if not exec_local._is_strict_int(eff_attempt) or eff_attempt < 1:
            claim_att = events[ci].get("attempt") if ci >= 0 else None
            if exec_local._is_strict_int(claim_att) and claim_att >= 1:
                eff_attempt = claim_att
            elif exec_local._is_strict_int(attempt) and attempt >= 1:
                eff_attempt = attempt
            else:
                eff_attempt = 1
        receipt["attempt"] = eff_attempt
        if "fence" not in receipt and ci >= 0:
            claim_fence = events[ci].get("fence")
            if exec_local._is_strict_int(claim_fence) and claim_fence >= 1:
                receipt["fence"] = claim_fence
        if "sample_ref" not in receipt and isinstance(dispatch_id, str) and dispatch_id.strip():
            receipt["sample_ref"] = dispatch_id.strip()
        if "lane" not in receipt:
            lane_val = rt_ev.get("lane")
            if isinstance(lane_val, str) and lane_val.strip():
                receipt["lane"] = lane_val.strip()
        if "placement" not in receipt:
            pl_val = rt_ev.get("placement")
            if isinstance(pl_val, str) and pl_val.strip():
                receipt["placement"] = pl_val.strip()
        receipt["state"] = "failed"
        receipt["status"] = "failed"
        receipt["reason"] = reason
        receipt["exit_code"] = 1
        receipt["timestamp"] = ts
        if worker_released:
            base_fields = {
                k: v for k, v in receipt.items()
                if k not in ("type", "state", "status", "reason", "exit_code", "timestamp")
            }
            history.append_many([
                receipt,
                {
                    **base_fields,
                    "type": "worker_release",
                    "state": "stopped_and_released",
                    "status": "stopped_and_released",
                    "reason": reason,
                    "exit_code": 0,
                    "timestamp": ts,
                },
                {
                    **base_fields,
                    "type": "release",
                    "status": "attempt_failed",
                    "reason": reason,
                    "timestamp": ts,
                },
            ])
        else:
            history.append(receipt)
        return receipt


def settle_dead_local_worker(
    history: Ledger,
    node_id: str,
    *,
    reason: str,
    attempt: Optional[int] = None,
    dispatch_id: Optional[str] = None,
    now: Optional[float] = None,
    release_reason: str = "worker_terminal_released",
) -> Optional[Dict[str, Any]]:
    """Atomically settle an unsettled local submit confirmed dead+released without a worker_done message.

    Re-reads the ledger under ``history.exclusive_lock()`` so concurrent settlement never writes
    duplicate ``receipt`` or ``worker_release`` rows, and never settles ``unknown_submitted``.
    """
    if reason not in _LOCAL_DEAD_WITHOUT_REPORT_REASONS and reason not in _REVIEW_DEAD_REASONS:
        raise ValueError(f"unexpected dead local worker reason: {reason!r}")
    ts = exec_local._resolve_now(now)
    with history.exclusive_lock():
        events = history.read_events()
        ci = latest_scheduler_claim_index(events, node_id)
        tail = events[ci + 1:] if ci >= 0 else events
        match_sub = lambda ev: (
            ev.get("node") == node_id
            and _is_open_submit(ev)
            and (dispatch_id is None or ev.get("sample_ref") == dispatch_id)
            and (attempt is None or ev.get("attempt") in (None, attempt))
        )
        si = _rfind(tail, match_sub)
        if si >= 0:
            sub_ev = tail[si]
            post_sub = [ev for ev in tail[si + 1:] if ev.get("node") == node_id]
        else:
            gi = _rfind(events, match_sub)
            if gi < 0:
                return None
            sub_ev = events[gi]
            post_sub = [ev for ev in events[gi + 1:] if ev.get("node") == node_id]
        sub_att = sub_ev.get("attempt")
        sub_fence = sub_ev.get("fence")
        sub_did = sub_ev.get("sample_ref")

        def _matches_sub(ev: Mapping[str, Any]) -> bool:
            if sub_att is not None and ev.get("attempt") not in (None, sub_att):
                return False
            if sub_fence is not None and ev.get("fence") not in (None, sub_fence):
                return False
            if sub_did is not None and ev.get("sample_ref") not in (None, sub_did):
                return False
            return True

        if any(ev.get("type") == "unknown_submitted" and _matches_sub(ev) for ev in post_sub):
            return None
        existing_rec = next(
            (
                ev for ev in reversed(post_sub)
                if ev.get("type") == "receipt"
                and _matches_sub(ev)
                and (not is_before_submit_receipt(ev) or _scheduler.is_needs_human_receipt(ev))
            ),
            None,
        )
        if existing_rec is not None:
            return dict(existing_rec)
        if any(
            ev.get("type") == "worker_release"
            and ev.get("status") in _scheduler.CONFIRMED_WORKER_RELEASE_STATUSES
            and _matches_sub(ev)
            for ev in post_sub
        ):
            return None

        rt_ev = next((ev for ev in reversed(tail) if ev.get("node") == node_id and ev.get("type") == "route"), {})
        if not rt_ev:
            _, rt_found = latest_route_event(events, node_id)
            rt_ev = dict(rt_found) if rt_found else {}
        base_fields: Dict[str, Any] = {
            key: sub_ev[key]
            for key in _REVIEW_LEG_FAILURE_COPY_FIELDS
            if key in sub_ev and sub_ev[key] is not None
        }
        base_fields["node"] = node_id
        eff_attempt = base_fields.get("attempt")
        if not exec_local._is_strict_int(eff_attempt) or eff_attempt < 1:
            claim_att = events[ci].get("attempt") if ci >= 0 else None
            if exec_local._is_strict_int(claim_att) and claim_att >= 1:
                eff_attempt = claim_att
            elif exec_local._is_strict_int(attempt) and attempt >= 1:
                eff_attempt = attempt
            else:
                eff_attempt = 1
        base_fields["attempt"] = eff_attempt
        if "fence" not in base_fields and ci >= 0:
            claim_fence = events[ci].get("fence")
            if exec_local._is_strict_int(claim_fence) and claim_fence >= 1:
                base_fields["fence"] = claim_fence
        if "sample_ref" not in base_fields and isinstance(dispatch_id, str) and dispatch_id.strip():
            base_fields["sample_ref"] = dispatch_id.strip()
        if "lane" not in base_fields:
            lane_val = rt_ev.get("lane")
            if isinstance(lane_val, str) and lane_val.strip():
                base_fields["lane"] = lane_val.strip()
        if "placement" not in base_fields:
            pl_val = rt_ev.get("placement")
            if isinstance(pl_val, str) and pl_val.strip():
                base_fields["placement"] = pl_val.strip()
        receipt: Dict[str, Any] = {
            **base_fields,
            "type": "receipt",
            "state": "failed",
            "status": "failed",
            "reason": reason,
            "exit_code": 1,
            "timestamp": ts,
        }
        worker_release: Dict[str, Any] = {
            **base_fields,
            "type": "worker_release",
            "state": "released",
            "status": "released",
            "reason": release_reason,
            "exit_code": 0,
            "timestamp": ts,
        }
        attempt_release: Dict[str, Any] = {
            **base_fields,
            "type": "release",
            "status": "attempt_failed",
            "reason": reason,
            "timestamp": ts,
        }
        history.append_many([receipt, worker_release, attempt_release])
        return receipt


def review_feedback(state_dir, review_id, decision):
    segment = exec_local._safe_segment(review_id)
    path = Path(state_dir, "review_findings", segment, segment, "findings.json")
    if not os.path.lexists(path): return decision
    raw, err = accept._read_regular_bytes_nofollow(path, anchor_dir=Path(state_dir), max_bytes=1048576)
    if err: raise ValueError(f"unreadable review findings: {path} ({err})")
    return raw.decode("utf-8")


VERIFY_REWORK_REF = accept.VERIFY_REWORK_REF


def last_rework(events, writer):
    return next((e for e in reversed(events) if e.get("node") == writer and
                 e["type"] == "reject" and e.get("reason") == "review_rework"), None)


def pending_verify_rework(events, writer):
    """Return (submit, receipt, reject) for an unhandled red Verify command on writer's latest submit."""
    si = _rfind(events, lambda ev: ev.get("node") == writer and _is_open_submit(ev))
    if si < 0:
        return None
    sub = events[si]
    after = [e for e in events[si + 1:] if e.get("node") == writer]
    for ev in after:
        kind = ev.get("type")
        if kind in ("accept", "unknown_submitted", "dispatch_unknown"):
            return None
        if kind == "release" and ev.get("status") == "released":
            return None
        if kind == "claim" and ev.get("status") not in ("heartbeat", "write_ahead") and ev.get("state") != "write_ahead":
            return None
        if kind == "reject" and ev.get("reason") == "review_rework":
            return None
    rej_pos = _rfind(after, lambda ev: ev.get("type") == "reject")
    if rej_pos < 0 or not accept.is_verify_red(after[rej_pos]):
        return None
    rej = after[rej_pos]
    if sub.get("fence") is not None and rej.get("fence") is not None and rej.get("fence") != sub.get("fence"):
        return None
    if sub.get("attempt") is not None and rej.get("attempt") is not None and rej.get("attempt") != sub.get("attempt"):
        return None
    rec = next((e for e in reversed(after[:rej_pos]) if e.get("type") == "receipt" and not is_before_submit_receipt(e)), {})
    if not remote_writer_ok(rec, False):
        return None
    return sub, rec, rej


def resume_rework(state_dir, rejection, *, verify_commands=None):
    if rejection.get("sample_ref") == VERIFY_REWORK_REF:
        relative_path = rejection.get("report_path")
        if (not isinstance(relative_path, str) or len(relative_path.split("/")) < 2
                or os.path.isabs(relative_path) or relative_path.startswith("~")):
            raise ValueError(f"invalid saved rejection path: {relative_path!r}")
        doc = accept.read_verify_guard_decision(
            state_dir, os.path.join(os.path.abspath(state_dir), relative_path), rejection.get("commit"),
        )
        if doc is None:
            raise ValueError(f"invalid saved verify rejection {relative_path!r}")
        feedback, _ = accept.format_verify_failure_feedback(
            doc, verify_commands=verify_commands, failed_command=rejection.get("command"),
        )
        return rejection["commit"], feedback

    def load_rejection(relative_path):
        if (not isinstance(relative_path, str) or len(relative_path.split("/")) < 2
                or os.path.isabs(relative_path) or relative_path.startswith("~")):
            raise ValueError(f"invalid saved rejection path: {relative_path!r}")
        path, doc, err, detail = _read_verdict(state_dir, os.path.join(os.path.abspath(state_dir), relative_path))
        if err or doc["tip"] != rejection["commit"] or doc["verdict"].lower() in accept.PASSING_VERDICTS: raise ValueError(f"invalid saved rejection {relative_path!r}: {detail or err or 'binding_mismatch'}")
        return Path(relative_path).parts[-2], doc["verdict"]

    _, decision = load_rejection(rejection["report_path"])
    findings = review_feedback(state_dir, rejection["sample_ref"], decision)
    for relative_path in rejection.get("review_rework_paths", ()):
        review, decision = load_rejection(relative_path)
        findings += "\n" + review_feedback(state_dir, review, decision)
    return rejection["commit"], f"\nReview findings:\n{findings}"


def reject_for_rework(history, writer, submit, tip, path, review, *, other_reviews=(), now: Optional[float] = None, command: Optional[str] = None):
    with history.exclusive_lock():
        events = history.read_events()
        if review == VERIFY_REWORK_REF:
            if any(ev.get("node") == writer and ev.get("type") == "reject" and ev.get("reason") == "review_rework"
                   and ev.get("attempt") == submit["attempt"] and ev.get("fence") == submit["fence"] for ev in events):
                return
            # A manual local retry can turn infra_red into test_red. The first refusal already
            # cleared completed_fence, but only a final test_red can supersede earlier refusals.
            latest = next((ev for ev in reversed(events) if ev.get("node") == writer), {})
            local_red = accept.is_verify_red(latest) and latest["reason"] == "test_red"

            def guard_rejection(ev):
                return (ev.get("fence") == submit["fence"] and ev.get("attempt") in (None, submit["attempt"])
                        and (accept.is_verify_red(ev) or (local_red and ev.get("type") == "reject")))

            guard_idx = next((
                i for i, ev in enumerate(events) if ev.get("node") == writer and guard_rejection(ev)
            ), -1)
            if guard_idx < 0:
                raise ValueError(f"{writer} missing {VERIFY_REWORK_REF} rejection")
            state = replay_ledger_nodes(events[:guard_idx]).get(writer, {})
            after_guard = [ev for ev in events[guard_idx + 1:] if ev.get("node") == writer]
            if state.get("completed_fence") != submit["fence"] or any(
                not guard_rejection(ev) for ev in after_guard
            ):
                raise ValueError(f"{writer} changed during accept")
        else:
            state = replay_ledger_nodes(events)[writer]
            if state["completed_fence"] != submit["fence"]:
                raise ValueError(f"{writer} changed during review")
        ts = exec_local._resolve_now(now)
        rel_path = os.path.relpath(os.path.realpath(str(path)), history.state_dir)
        if rel_path == ".." or rel_path.startswith(".." + os.sep) or os.path.isabs(rel_path):
            raise ValueError(f"rejection path escapes state_dir: {path!r}")
        extra = {}
        if other_reviews:
            extra["review_rework_paths"] = [
                os.path.relpath(os.path.realpath(str(other_path)), history.state_dir)
                for _, other_path, _ in other_reviews
            ]
        if isinstance(command, str) and command.strip():
            extra["command"] = accept._ledger_command_display(command.strip())
        history.append({"type": "reject", "node": writer, "attempt": submit["attempt"],
                        "fence": submit["fence"], "reason": "review_rework", "commit": tip,
                        "timestamp": ts, "report_path": rel_path, "sample_ref": review,
                        **extra})


def remote_writer_ok(rec: dict, bad: bool) -> bool:
    return not bad and rec.get("status") == "completed" and type(rec.get("exit_code")) is int and rec["exit_code"] == 0


def format_git_failure(proc: Any) -> str:
    return accept._redact_error_text(proc.stderr.strip() or proc.stdout.strip() or f"rc={proc.returncode}")


def format_failure_detail(doc: Mapping[str, Any], proc: Any) -> str:
    reason = doc.get("reason")
    detail = (
        "non-local placement CLI dispatch is not available yet (non_local_placement)" if reason == "non_local_placement"
        else reason or doc.get("error") or proc.stderr.strip() or proc.stdout.strip() or f"rc={proc.returncode}"
    )
    if doc.get("terminal_reason") == "submission_unknown" and detail != "submission_unknown": detail = f"submission_unknown: {detail}"
    excluded = doc.get("excluded")
    if isinstance(excluded, list) and excluded and reason in _FAILURE_EXCLUSION_REASONS:
        items = [item for item in excluded if isinstance(item, Mapping) and isinstance(item.get("cand"), str) and isinstance(item.get("reason"), str)]
        focused = [item for item in items if item["reason"] != "placement_constraint"] or items
        summary = ", ".join(dict.fromkeys(f"{item['cand']}: {item['reason']}" for item in focused[:5]))
        if summary: detail = f"{detail} ({summary})"
    return detail
