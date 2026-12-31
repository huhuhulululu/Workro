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
from .ledger import Ledger
from .scheduler import _resolve_claimed_and_model, classify_bound_receipt, is_unconfirmed_writer_receipt
from .slot_hold import DRIVER_SLOT_ENV, NONLOCAL_DISPATCH, Attempt, slot_key
from .types import blocked

PLACEMENT_INFLIGHT_CAP_KEY = "max_inflight_dispatches_by_placement"
LANE_INFLIGHT_CAP_KEY = route.LANE_INFLIGHT_CAP_KEY
_NON_REPO_NODE_TYPES = frozenset({"diagnose", "host_accept", "replay"})
_LOCAL_NODE_TYPES = frozenset({"implement", "review"}) | _NON_REPO_NODE_TYPES
_WORKER_DONE_REQUIRED_KEYS = frozenset({"taskId", "dispatchId", "outcome"})
_WORKER_DONE_KEYS = _WORKER_DONE_REQUIRED_KEYS | frozenset({"reportPath"})
_WORKER_DONE_OUTCOMES: Mapping[str, int] = {"succeeded": 0, "failed": 1}
REQUIRED_ROUTE_FIELDS: Tuple[str, ...] = ("lane", "placement", "agent", "model", "effort", "account", "family")
_CLAIM_SUBMIT_KEYS: Tuple[str, ...] = (
    "node", "graph", "feature", "node_type", "placement", "agent", "model", "launch_model",
    "effort", "account", "family", "attempt", "fence", "repo", "sha", "branch",
)
_DONE_BLANK: Dict[str, Any] = {
    "completed_family": None, "completed_model": None, "has_completed_model": False,
    "completed_raw_family": None, "completed_family_error": None,
    "completed_attempt": None, "completed_fence": None,
}
_ROUTE_BLANK: Dict[str, Any] = {"routed_family": None, "active_submit": None, **_DONE_BLANK}
_LANE_EXCLUSION_REASONS = (
    "no_legal_candidate", "data_level_local_only", "two_reviewer_families_unavailable",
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
_SEAT_CAP_REASONS = ("lane_inflight_cap", "plane_inflight_cap")
# Refusals a driver polls while a cap exclusion is present.
_CAP_WAIT_REASONS = ("no_legal_candidate", "backpressure")
_SUBMIT_PROJECTION = ("attempt", "fence", "sample_ref", "placement", "node_type")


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


def _load_inflight_cap_bundle() -> Tuple[
    Optional[int],
    Optional[Dict[str, int]],
    Optional[Dict[str, int]],
    Optional[Dict[str, int]],
    Optional[FrozenSet[str]],
    Optional[str],
]:
    limits_doc, cfg_err = _policy_doc("limits.json")
    if cfg_err is not None: return None, None, None, None, None, str(cfg_err)
    placement_caps, map_ok = route._parse_inflight_cap_map(limits_doc, PLACEMENT_INFLIGHT_CAP_KEY, min_val=1)
    plane_caps, plane_error = route._parse_plane_caps(limits_doc)
    if plane_error: return None, None, None, None, None, plane_error
    lane_caps, lane_ok = route._parse_inflight_cap_map(limits_doc, LANE_INFLIGHT_CAP_KEY, min_val=0)
    total_cap, total_ok = readings._extract_limit_number(limits_doc, ("max_inflight_dispatches",), sum(plane_caps.values()))
    if not total_ok or not map_ok or not lane_ok or placement_caps is None or lane_caps is None:
        return None, None, None, None, None, "invalid threshold in limits.json"
    host_mapped, host_err = route._parse_host_mapped_placements(limits_doc)
    if host_err is not None or host_mapped is None:
        return None, None, None, None, None, host_err or "invalid threshold in limits.json"
    return total_cap, dict(plane_caps), dict(placement_caps), dict(lane_caps), host_mapped, None


def _load_all_inflight_caps() -> Tuple[Optional[int], Optional[Dict[str, int]], Optional[Dict[str, int]], Optional[str]]:
    total_cap, plane_caps, placement_caps, lane_caps, _, err = _load_inflight_cap_bundle()
    if err is not None or plane_caps is None or placement_caps is None: return None, None, None, err
    merged = dict(placement_caps)
    for key, cap in plane_caps.items(): merged[key] = min(merged[key], cap) if key in merged else cap
    return total_cap, merged, lane_caps, None


def _load_inflight_caps() -> Tuple[Optional[int], Optional[Dict[str, int]], Optional[str]]:
    total_cap, placement_caps, _, err = _load_all_inflight_caps()
    return total_cap, placement_caps, err


def _load_max_inflight_dispatches() -> Tuple[Optional[int], Optional[str]]:
    total_cap, _, err = _load_inflight_caps()
    return total_cap, err


def _releases_unknown_attempt(ev: Mapping[str, Any], unknown: Mapping[str, Any]) -> bool:
    dispatch_id = unknown.get("sample_ref")
    attempt, fence = ev.get("attempt"), ev.get("fence")
    return (
        ev.get("type") == "release" and ev.get("status") == "attempt_failed"
        and _strip_token(dispatch_id) is not None and ev.get("sample_ref") == dispatch_id
        and attempt is not None and attempt == unknown.get("attempt", attempt)
        and fence is not None and fence == unknown.get("fence")
        and ev.get("graph") == unknown.get("graph", ev.get("graph"))
    )


def replay_ledger_nodes(events: Sequence[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Ledger node replay shared by status and writer-receipt lookup."""
    nodes: Dict[str, Dict[str, Any]] = {}
    unknown_attempts: Dict[str, Mapping[str, Any]] = {}
    for _, ev in host_reservations.replay_activity(events):
        node_id = ev.get("node")
        if not isinstance(node_id, str) or not node_id: continue
        st = nodes.setdefault(node_id, {
            "state": "idle", "lease_holder": None, "lease_until": None, "fence": 0,
            "unknown_submitted": False, "attempt": None, **_ROUTE_BLANK,
        })
        etype = ev.get("type")
        if etype == "unknown_submitted":
            unknown_attempts[node_id] = ev
            st.update({"state": "unknown_submitted", "unknown_submitted": True, **_ROUTE_BLANK})
            continue
        if st["unknown_submitted"]:
            if _releases_unknown_attempt(ev, unknown_attempts[node_id]):
                del unknown_attempts[node_id]
                st.update(state="released", unknown_submitted=False, lease_holder=None, lease_until=None)
            continue
        if etype == "claim":
            write_ahead = ev.get("status") == "write_ahead" or ev.get("state") == "write_ahead"
            holder = ev.get("agent", (st["lease_holder"] or node_id) if write_ahead else node_id)
            st.update({"state": "claimed", "lease_holder": holder, "fence": ev.get("fence", st["fence"])})
            if not write_ahead:
                st["lease_until"] = ev.get("lease_until")
                if exec_local._is_strict_int(ev.get("attempt")): st["attempt"] = ev["attempt"]
                if ev.get("status") != "heartbeat": st["routed_family"] = st["active_submit"] = None
        elif etype == "route" and st["active_submit"] is None and (not st["fence"] or ev.get("fence") is None or ev.get("fence") == st["fence"]) and (st["attempt"] is None or ev.get("attempt") is None or ev.get("attempt") == st["attempt"]) and route._valid_family(ev.get("family")):
            st["routed_family"] = ev["family"]
        elif _is_open_submit(ev, etype) and (not st["fence"] or ev.get("fence") == st["fence"]) and (st["attempt"] is None or ev.get("attempt") == st["attempt"]):
            has_model, raw_family, family_err = "model" in ev, ev.get("family"), None
            if has_model:
                resolved, family_err = _resolve_claimed_and_model(raw_family, ev.get("model"))
                sub_family = resolved if family_err is None and route._valid_family(resolved) else None
            else: sub_family = raw_family if route._valid_family(raw_family) else None
            routed = st["routed_family"]
            active = {
                **_pick(ev, _SUBMIT_PROJECTION), "raw_family": raw_family, "family_error": family_err,
                "family": None if sub_family is None or (routed is not None and routed != sub_family) else sub_family,
            }
            if has_model: active["model"] = ev.get("model")
            st["active_submit"] = active
        elif etype == "release":
            if ev.get("status") == "ownership_released" or (ev.get("status") == "released" and st["state"] == "done"): continue
            if ev.get("fence") is None or not st["fence"] or ev.get("fence") == st["fence"]: st.update({"state": "released" if ev.get("status") == "released" else "idle", "lease_holder": None, "lease_until": None, "routed_family": None})
            sub = st["active_submit"]
            if sub is not None and (sub.get("fence") is None or ev.get("fence") == sub.get("fence")): st["active_submit"] = None
        elif etype == "receipt":
            if st["fence"] and ev.get("fence") != st["fence"]: continue
            sub = st["active_submit"]
            if sub is not None and sub.get("fence") is not None and ev.get("fence") != sub.get("fence"): continue
            verdict = classify_bound_receipt(ev, sub)
            if verdict is None: continue
            receipt_state = "superseded" if ev.get("status") == "superseded" and verdict != "done" else verdict
            st.update({"state": receipt_state, "lease_holder": None, "lease_until": None, "active_submit": None})
            if verdict != "done": continue
            has_model = sub is not None and "model" in sub
            err = None if sub is None else sub.get("family_error")
            family = None if sub is None else sub.get("family")
            valid = route._valid_family(family)
            keep = valid or err is not None
            got = (lambda key: None if sub is None else sub.get(key))
            st.update({**_DONE_BLANK, "has_completed_model": has_model, "completed_model": sub["model"] if has_model else None, "completed_raw_family": got("raw_family"), "completed_family_error": err, "completed_family": family if valid else None, "completed_attempt": got("attempt") if keep else None, "completed_fence": got("fence") if keep else None})
        elif etype == "reject" and not (ev.get("fence") is not None and st["fence"] and ev.get("fence") != st["fence"]): st.update({"state": "rejected", "lease_holder": None, "lease_until": None, **_ROUTE_BLANK})
    return nodes


# Pre-submit receipts for refusals that say nothing about the lane itself (the claim moved on, or
# capacity was taken while the ledger lock was released) must not exclude the lane from a retry.
# "lane_paused:vm_plane_breaker_open" is a VM plane breaker refusal made before any VM was acquired.
# "pool_cap_reached" is a full host reservation pool, refused before submit; the driver waits for a slot.
_NOT_LANE_FAILURE_REASONS = frozenset({
    "stale_fence_at_submit",
    "before_submit_point:stale_fence_at_submit",
    *host_busy.UNSUBMITTED_CAPACITY_REASONS,
    *(f"before_submit_point:{reason}" for reason in host_busy.UNSUBMITTED_CAPACITY_REASONS),
})


def failed_lanes(events, node_id, attempt, *, fence=None):
    routes, submits, failed = {}, {}, set()
    superseded = {
        (ev.get("attempt"), ev.get("fence"))
        for ev in events
        if ev.get("node") == node_id
        and ev.get("reason") == "superseded"
        and (
            (ev.get("type") == "release" and ev.get("status") == "attempt_failed")
            or ev.get("type") == "receipt"
        )
    }
    for event in events:
        number = event.get("attempt")
        if event.get("node") != node_id or type(number) is not int or number > attempt: continue
        if event.get("type") == "dispatch_failed" and event.get("status") == "pre_submit_failure":
            lane = event.get("lane")
            if isinstance(lane, str) and lane.strip() and (number < attempt or fence is None or event.get("fence") == fence): failed.add(lane)
        elif event.get("type") == "route": routes[number] = event.get("lane")
        elif event.get("type") == "submit" and event.get("status") == "submitted": submits[number] = event
        elif event.get("type") == "receipt":
            if cursor_cloud.is_rate_limit_receipt(event): continue
            if (number, event.get("fence")) in superseded: continue
            submit = submits.get(number)
            if (event.get("state") == "before_submit_point" and submit is None
                    and event.get("reason") not in _NOT_LANE_FAILURE_REASONS) or (
                submit and event.get("fence") == submit.get("fence") and (
                    classify_bound_receipt(event, submit) in ("failed", "needs_human")
                    or is_unconfirmed_writer_receipt(event, submit) and event.get("sample_ref") == submit.get("sample_ref")
                )
            ):
                lane = event.get("lane") or (submit or {}).get("lane") or routes.get(number)
                if lane: failed.add(lane)
    return failed


def unresolved_write_ahead(events, node_id):
    pending = set()
    for event in events:
        if event.get("node") != node_id: continue
        key = (event.get("attempt"), event.get("fence"), event.get("placement"))
        if event.get("type") == "claim" and "write_ahead" in (event.get("status"), event.get("state")): pending.add(key)
        elif _is_open_submit(event): pending.discard(key)
        elif event.get("type") == "receipt" and event.get("state") == "before_submit_point" and event.get("status") == "submit_not_started": pending.discard(key)
    return bool(pending)


def _normalize_event_placement(raw: Any) -> Optional[str]:
    val = _strip_token(raw)
    return None if val is None else ("local" if (val == "local" or val in exec_local.LOCAL_LANES) else val)


def completed_local_cleanup(events: Sequence[Mapping[str, Any]], ctx: Mapping[str, Any]) -> Optional[host_reservations.CompletedCleanup]:
    """Find the current completion's cleanup and resolve placement at submit time."""
    state, node = ctx["state"], ctx["node"]["id"]
    unknown_index = _rfind(events, lambda ev: ev.get("node") == node and ev.get("type") == "unknown_submitted")
    if unknown_index < 0:
        return None
    cleanup = host_reservations.completed_worker_cleanups(events).get(unknown_index)
    if cleanup is None or cleanup.receipt != ctx["completed_receipt"]:
        return None
    submit = events[cleanup.submit_index]
    if (not _bound_ids(submit, node, state["attempt"], state["fence"]) or submit.get("graph") != ctx["task_id"]
            or not exec_local._is_valid_dispatch_id(submit.get("sample_ref"))
            or remote_dispatch.orca_remote.is_orca_submit_event(submit)):
        return None
    placement = submit.get("placement")
    if (not exec_local._is_canonical_str(placement) or placement in exec_local._KNOWN_REMOTE_PLACEMENTS
            or placement == exec_local.LANE_NON_REPO or submit.get("lane") == exec_local.LANE_NON_REPO
            or submit.get("node_type", ctx["node"]["type"]) not in ("implement", "review")):
        return None
    route_event = next((
        ev for ev in reversed(events[:cleanup.submit_index])
        if ev.get("type") == "route" and ev.get("node") == node and ev.get("fence") in (None, state["fence"])
    ), None)
    if route_event and (route_event.get("placement") != "local" or route_event.get("lane") == exec_local.LANE_NON_REPO):
        return None
    # Local workers record their lane id in placement, including operator-defined lanes.
    if _normalize_event_placement(placement) != "local" and not (
        route_event and route_event.get("lane") == placement and route_event.get("graph", ctx["task_id"]) == ctx["task_id"]
        and _bound_ids(route_event, node, state["attempt"], state["fence"])
    ):
        return None
    return cleanup


def _resolve_inflight_entries(
    events: Sequence[Mapping[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, Tuple[Optional[str], Optional[str]]]]:
    inflight: List[Dict[str, Any]] = []
    unknown_nodes: Dict[str, Tuple[Optional[str], Optional[str], Mapping[str, Any]]] = {}
    routes_by_fence: Dict[Tuple[str, Any], Tuple[Optional[str], Optional[str]]] = {}
    latest_route_by_node: Dict[str, Tuple[Any, Optional[str], Optional[str]]] = {}

    def _route_info(node: str, fence: Any) -> Tuple[Optional[str], Optional[str]]:
        if fence is not None and (node, fence) in routes_by_fence: return routes_by_fence[(node, fence)]
        latest = latest_route_by_node.get(node)
        return (latest[1], latest[2]) if latest is not None and (fence is None or latest[0] is None or latest[0] == fence) else (None, None)

    def _bound(node: str, ev: Mapping[str, Any]):
        for idx, sub in enumerate(inflight):
            if sub["node"] == node and (sub["fence"] is None or ev.get("fence") == sub["fence"]): yield idx, sub

    def _matches_sub_lane_agent(
        ev: Mapping[str, Any],
        sub: Mapping[str, Any],
        *,
        is_receipt: bool,
        allow_override_omit: bool = False,
    ) -> bool:
        pending = {
            "lane": sub.get("submitted_placement"),
            "submitted_lane": sub.get("submitted_lane"),
            "submitted_agent": sub.get("submitted_agent"),
            "submitted_family": sub.get("submitted_family"),
        }
        if not exec_local_config._matches_pending_lane_and_agent(
            ev, pending, is_receipt=is_receipt, allow_override_omit=allow_override_omit,
        ):
            return False
        if (
            sub.get("submitted_lane") is None
            and ev.get("lane") is not None
            and sub.get("resolved_lane") is not None
            and _strip_token(ev.get("lane")) != sub["resolved_lane"]
        ):
            return False
        return True

    for _, ev in host_reservations.replay_activity(events):
        node = ev.get("node")
        if not isinstance(node, str) or not node: continue
        etype, fence = ev.get("type"), ev.get("fence")
        if etype == "route":
            rpl, rlane = _normalize_event_placement(ev.get("placement")), _strip_token(ev.get("lane"))
            if rpl is None and rlane is None: continue
            if fence is not None: routes_by_fence[(node, fence)] = (rpl, rlane)
            latest_route_by_node[node] = (fence, rpl, rlane)
            continue
        if etype == "unknown_submitted":
            matched_pl = matched_lane = None
            kept: List[Dict[str, Any]] = []
            for sub in inflight:
                if sub["node"] == node and (fence is None or sub["fence"] is None or sub["fence"] == fence):
                    matched_pl = matched_pl or sub["resolved_placement"]
                    matched_lane = matched_lane or sub["resolved_lane"]
                else: kept.append(sub)
            inflight = kept
            rpl, rlane = _route_info(node, fence)
            prev_pl, prev_lane = unknown_nodes[node][:2] if node in unknown_nodes else (None, None)
            unknown_nodes[node] = (
                matched_pl or rpl or _normalize_event_placement(ev.get("placement")) or prev_pl,
                matched_lane or rlane or _strip_token(ev.get("lane")) or _strip_token(ev.get("placement")) or prev_lane,
                ev,
            )
            continue
        if etype == "release" and node in unknown_nodes and _releases_unknown_attempt(ev, unknown_nodes[node][2]):
            del unknown_nodes[node]
            continue
        if _is_open_submit(ev, etype):
            rpl, rlane = _route_info(node, fence)
            inflight.append({
                "node": node, **_pick(ev, ("attempt",)), "fence": fence, **_pick(ev, ("sample_ref", "placement", "node_type")),
                "submitted_lane": _strip_token(ev.get("lane")),
                "submitted_placement": ev.get("placement"),
                "submitted_agent": ev.get("agent"),
                "submitted_family": ev.get("family"),
                "resolved_placement": rpl or _normalize_event_placement(ev.get("placement")),
                "resolved_lane": rlane or _strip_token(ev.get("lane")) or _strip_token(ev.get("placement")),
                "failed_receipt_seen": False, "worker_release_seen": False,
            })
            continue
        if etype == "receipt":
            for idx, sub in _bound(node, ev):
                if classify_bound_receipt(ev, sub) is not None:
                    if not _matches_sub_lane_agent(ev, sub, is_receipt=True):
                        continue
                    inflight.pop(idx)
                    break
                if (
                    ev.get("status") == "failed"
                    and (sub["attempt"] is None or ev.get("attempt") == sub["attempt"])
                    and (sub["sample_ref"] is None or ev.get("sample_ref") == sub["sample_ref"])
                    and _matches_sub_lane_agent(ev, sub, is_receipt=True)
                ):
                    sub["failed_receipt_seen"] = True
                    if sub.get("worker_release_seen"): inflight.pop(idx)
                    break
            continue
        if etype == "worker_release" and ev.get("status") in ("released", "stopped_and_released", "operator_override"):
            for idx, sub in _bound(node, ev):
                if sub["attempt"] is not None and ev.get("attempt") is not None and ev.get("attempt") != sub["attempt"]: continue
                if sub["sample_ref"] is not None and ev.get("sample_ref") != sub["sample_ref"]: continue
                if not _matches_sub_lane_agent(ev, sub, is_receipt=False, allow_override_omit=True): continue
                sub["worker_release_seen"] = True
                if sub.get("failed_receipt_seen"): inflight.pop(idx)
                break
    return inflight, {node: (pl, lane) for node, (pl, lane, _) in unknown_nodes.items()}


def _inflight_totals(events: Sequence[Mapping[str, Any]]) -> Tuple[int, Dict[str, int], Dict[str, int]]:
    inflight, unknown_nodes = _resolve_inflight_entries(events)
    counts: Dict[str, int] = {}
    lanes: Dict[str, int] = {}
    for pl, ln in [(sub["resolved_placement"], sub["resolved_lane"]) for sub in inflight] + list(unknown_nodes.values()):
        if pl is not None: counts[pl] = counts.get(pl, 0) + 1
        if ln is not None: lanes[ln] = lanes.get(ln, 0) + 1
    return len(inflight) + len(unknown_nodes), counts, lanes


def count_inflight_dispatches_by_placement(events: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    return _inflight_totals(events)[1]


def count_inflight_dispatches_by_lane(events: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    return _inflight_totals(events)[2]


def count_inflight_dispatches_by_plane(events: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    """Fold placement inflight counts into route plane buckets (cloud, remote, vm, local)."""
    totals: Dict[str, int] = {}
    for placement, count in count_inflight_dispatches_by_placement(events).items():
        plane = route._plane_of(placement)
        totals[plane] = totals.get(plane, 0) + count
    return totals


def count_inflight_dispatches(
    events: Sequence[Mapping[str, Any]],
    placement: Optional[str] = None,
) -> int:
    """Count submitted dispatches not yet freed by a terminal receipt or worker_release."""
    total, counts, _ = _inflight_totals(events)
    if placement is None: return total
    target = _normalize_event_placement(placement)
    return 0 if target is None else counts.get(target, 0)


def _inflight_cap_exceeded(
    events: Sequence[Mapping[str, Any]], placement: str, total_cap: int, placement_caps: Mapping[str, int],
    lane: Optional[str] = None, lane_caps: Optional[Mapping[str, int]] = None,
    *, plane_caps: Optional[Mapping[str, int]] = None, host_mapped_placements: Optional[Collection[str]] = None,
) -> bool:
    inflight, unknown_nodes = _resolve_inflight_entries(events)
    entries = [(sub["resolved_placement"], sub["resolved_lane"]) for sub in inflight] + list(unknown_nodes.values())
    counts: Dict[str, int] = {}
    lane_counts: Dict[str, int] = {}
    eff_plane_caps = placement_caps if plane_caps is None else plane_caps
    eff_host_mapped = (
        frozenset(readings.DEFAULT_PLACEMENT_EXEC_HOST)
        if host_mapped_placements is None
        else frozenset(host_mapped_placements)
    )
    uncapped_cloud_inflight = 0
    for pl, ln in entries:
        if pl is not None: counts[pl] = counts.get(pl, 0) + 1
        if ln is not None: lane_counts[ln] = lane_counts.get(ln, 0) + 1
        if route._is_uncapped_pure_vendor_cloud(
            pl, eff_plane_caps, host_mapped_placements=eff_host_mapped,
            placement_caps=placement_caps, lane=ln, lane_caps=lane_caps,
        ):
            uncapped_cloud_inflight += 1
    capped_total = len(entries) - uncapped_cloud_inflight
    target = _normalize_event_placement(placement)
    target_uncapped_cloud = route._is_uncapped_pure_vendor_cloud(
        target, eff_plane_caps, host_mapped_placements=eff_host_mapped,
        placement_caps=placement_caps, lane=lane, lane_caps=lane_caps,
    )
    if not target_uncapped_cloud and capped_total >= total_cap: return True
    if target is not None:
        pl_cap = placement_caps.get(placement)
        if pl_cap is None and target != placement: pl_cap = placement_caps.get(target)
        if pl_cap is not None and counts.get(target, 0) >= pl_cap: return True
        # Plane caps (incl. plane_caps.remote) only fold placements on the target's own plane.
        plane = route._plane_of(target)
        if plane:
            folded = sum(n for pl, n in counts.items() if route._plane_of(pl) == plane and type(n) is int and n > 0)
            plane_cap = eff_plane_caps.get(plane)
            # A placement cap named like a plane tightens a configured plane cap; it never creates one.
            if type(plane_cap) is int and folded >= min(plane_cap, placement_caps.get(plane, plane_cap)): return True
    if lane is not None and lane_caps is not None and lane_caps.get(lane) is not None and lane_counts.get(lane, 0) >= lane_caps[lane]: return True
    return False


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


def _held_ledger_dir(events: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """Find the state directory of the ledger that the route command read ``events`` from under its lock.

    The route command does not pass its ledger, so look where its command line and defaults point. Only a
    ledger that holds exactly these events is accepted.
    """
    from . import cli

    option, argv = "--state-dir", sys.argv[1:]
    named = [value for flag, value in zip(argv, argv[1:]) if flag == option]
    named += [arg[len(option) + 1:] for arg in argv if arg.startswith(option + "=")]
    for raw in (*named, cli._state_dir()):
        if not raw: continue
        try:
            state_dir = _ledger.resolve_state_dir(raw)
            if host_reservations._read_ledger_events_readonly(state_dir) == list(events): return state_dir
        except (_ledger.LedgerError, host_reservations.HostReservationError): continue
    return None


def _record_cap_wait(events: Sequence[Mapping[str, Any]], state_dir: Optional[str], node_id: str, attempt: int, fence: int, reason: str) -> None:
    """Append one line when a claim starts to wait for a full seat. The caller holds the ledger lock."""
    if state_dir is None or latest_scheduler_claim_index(events, node_id, fence) < 0: return
    waiting = lambda ev: ev.get("type") == "supervisor_message" and ev.get("status") == "waiting" and ev.get("reason") in _SEAT_CAP_REASONS
    last = _rfind(events, lambda ev: _bound_ids(ev, node_id, attempt, fence) and (ev.get("type") == "route" or waiting(ev)))
    if last >= 0 and waiting(events[last]): return
    event = _ledger.validate_event({
        "type": "supervisor_message", "node": node_id, "attempt": attempt, "fence": fence,
        "status": "waiting", "reason": reason, "timestamp": datetime.now(timezone.utc).timestamp(),
    })
    # Ledger.append would take the flock through a second file description and block on this process.
    with open(os.path.join(state_dir, "ledger.jsonl"), "a", encoding="utf-8") as out:
        out.write(json.dumps(event, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n")
        out.flush()
        os.fsync(out.fileno())


def _live_lanes(config: Mapping[str, Any]) -> Dict[str, str]:
    """Map the config's live lane IDs to their placements."""
    doc = config.get("lanes") if isinstance(config, Mapping) else None
    rows = doc.get("lanes") if isinstance(doc, Mapping) else None
    return {
        row["id"]: row["placement"] for row in (rows if isinstance(rows, list) else ())
        if isinstance(row, Mapping) and row.get("status") == "live"
        and isinstance(row.get("id"), str) and isinstance(row.get("placement"), str)
    }


def _full_lane_reasons(key: str, lanes: Mapping[str, str], kind: str, caps: slots.SlotCaps) -> Dict[str, str]:
    """Map each lane whose shared seat is full to the router's exclusion for that cap."""
    try: refused = slots.probe(key, lanes, kind=kind, caps=caps)
    except OSError as exc: raise slots.SlotError(f"cannot read seats: {exc}", code="seats_unreadable") from exc
    return {
        lane: "plane_inflight_cap" if exc.cap_kind == "plane" and exc.cap_target != "local" else "lane_inflight_cap"
        for lane, exc in refused.items()
    }


def _load_arguments() -> Dict[str, Dict[str, int]]:
    """Return the router arguments for the load of all runs, or none without a load.

    The load only orders candidates, so an unreadable one leaves the counts of this run.
    The probe of the seats is what refuses a route over unreadable seats.
    """
    try: by_lane, by_plane = slots.inflight_loads()
    except (slots.SlotError, OSError): return {}
    return {"load_by_lane": by_lane, "load_by_plane": by_plane} if by_lane or by_plane else {}


def _caps_snapshot_from_scan(
    load_snap: slots.SlotSnapshot,
    held_metas: Sequence[Mapping[str, str]],
) -> slots.SlotSnapshot:
    """Derive the ``for_caps=True`` snapshot from one ``for_caps=False`` scan without re-reading disk."""
    if not any(meta.get("scope") == "placement" for meta in held_metas):
        return load_snap
    by_lane: Dict[str, int] = {}
    by_plane: Dict[str, int] = {}
    for meta in held_metas:
        if meta.get("scope") == "placement":
            continue
        ln = meta["lane"]
        pn = route._plane_of(meta["placement"])
        by_lane[ln] = by_lane.get(ln, 0) + 1
        by_plane[pn] = by_plane.get(pn, 0) + 1
    return slots.SlotSnapshot(
        total=sum(by_plane.values()),
        placement=load_snap.placement,
        lane=dict(sorted(by_lane.items())),
        plane=dict(sorted(by_plane.items())),
        keys=load_snap.keys,
        heavy_placement=load_snap.heavy_placement,
    )


def _snapshot_seats_and_loads(
    key: str,
    lanes: Mapping[str, str],
    kind: str,
    caps: slots.SlotCaps,
) -> Tuple[Dict[str, Dict[str, int]], Callable[[Mapping[str, str]], Dict[str, str]]]:
    """Read host-wide inflight loads and seat occupancy under a single ``_host_lock`` acquisition.

    Returns ``(load_args, probe_fn)`` where ``probe_fn(check_lanes)`` checks cap refusals
    against the captured snapshot without re-acquiring ``_host_lock`` or re-scanning slots/ledgers.
    """
    validated_key = slots._validate_token(key, "key")
    validated_kind = slots._validate_kind(kind)
    eff_caps = slots._normalize_caps(caps)
    seats = {
        lane: placement for lane, placement in lanes.items()
        if slots._is_canonical_token(lane) and slots._is_canonical_token(placement)
        and route._plane_of(placement) in slots.PLANES
        and (placement == "local" or slots._counts_ledgers(eff_caps, placement))
    }
    mapped = any(slots.host_of(eff_caps, placement) is not None for placement in seats.values())
    need_ledgers = any(slots._counts_ledgers(eff_caps, placement) for placement in seats.values())

    empty_snap = slots.SlotSnapshot(total=0, placement={}, lane={}, plane={})
    caps_snap = empty_snap
    holds: Tuple[Dict[str, Any], ...] = ()
    ledger_seats: Tuple[Tuple[str, str], ...] = ()
    load_args: Dict[str, Dict[str, int]] = {}
    ledger_err: Optional[BaseException] = None
    snapshot_err: Optional[BaseException] = None
    cfg_present = False
    holds_loaded = False

    try:
        with slots._open_config_dir(None, create=False) as cfg_fd:
            if cfg_fd is not None:
                cfg_present = True
                has_state = slots._has_reservation_state(cfg_fd)
                if seats or has_state:
                    with slots._host_lock(cfg_fd, slots.DEFAULT_LOCK_TIMEOUT_S, create=bool(seats)), \
                            slots._open_capacity_dir(cfg_fd, create=False) as cap_fd:
                        if cap_fd is not None:
                            scanned = slots._scan_slots_locked(cap_fd, prune_stale=False, collect_held=True)
                            assert isinstance(scanned, tuple)
                            load_snap, held_metas = scanned
                            caps_snap = _caps_snapshot_from_scan(load_snap, held_metas)
                            if mapped:
                                holds = tuple(slots._live_holds_locked(cap_fd, time.time(), prune=False))
                                holds_loaded = True
                        else:
                            load_snap = empty_snap
                            holds_loaded = mapped
                        if has_state or need_ledgers:
                            try:
                                packed = slots._ledger_seats_locked(cfg_fd, load_snap, detail=True)
                                assert isinstance(packed, tuple) and len(packed) == 3
                                ledger_seats, rows, _by_key = packed
                            except (slots.SlotError, OSError) as exc:
                                ledger_err = exc
                                if need_ledgers:
                                    raise
                            else:
                                by_lane, by_plane = dict(load_snap.lane), dict(load_snap.plane)
                                for row in rows:
                                    ln, pn = row["lane"], route._plane_of(row["placement"])
                                    if slots._is_canonical_token(ln):
                                        by_lane[ln] = by_lane.get(ln, 0) + 1
                                    by_plane[pn] = by_plane.get(pn, 0) + 1
                                if by_lane or by_plane:
                                    load_args = {"load_by_lane": by_lane, "load_by_plane": by_plane}
    except (slots.SlotError, OSError) as exc:
        if seats:
            if isinstance(exc, OSError):
                raise slots.SlotError(f"cannot read seats: {exc}", code="seats_unreadable") from exc
            raise
        snapshot_err = exc

    def _probe_from_snapshot(check_lanes: Mapping[str, str]) -> Dict[str, str]:
        check_seats = {
            lane: placement for lane, placement in check_lanes.items()
            if slots._is_canonical_token(lane) and slots._is_canonical_token(placement)
            and route._plane_of(placement) in slots.PLANES
            and (placement == "local" or slots._counts_ledgers(eff_caps, placement))
        }
        if not cfg_present or not check_seats:
            return {}
        if snapshot_err is not None:
            if isinstance(snapshot_err, OSError):
                raise slots.SlotError(f"cannot read seats: {snapshot_err}", code="seats_unreadable") from snapshot_err
            raise snapshot_err
        refused: Dict[str, str] = {}
        missing_holds: Dict[str, str] = {}
        for lane, placement in check_seats.items():
            if slots._counts_ledgers(eff_caps, placement) and ledger_err is not None:
                if isinstance(ledger_err, OSError):
                    raise slots.SlotError(f"cannot read seats: {ledger_err}", code="seats_unreadable") from ledger_err
                raise ledger_err
            if slots.host_of(eff_caps, placement) is not None and not holds_loaded:
                missing_holds[lane] = placement
                continue
            try:
                slots._check_duplicate_and_caps(
                    caps_snap,
                    key=validated_key,
                    placement=placement,
                    lane=lane,
                    plane=route._plane_of(placement),
                    caps=eff_caps,
                    require_plane_cap=False,
                    kind=validated_kind,
                    holds=holds,
                    ledger_seats=ledger_seats,
                    placement_only=slots._placement_seat_only(eff_caps, placement),
                )
            except slots.SlotRefused as exc:
                if exc.cap_kind is not None:
                    refused[lane] = (
                        "plane_inflight_cap"
                        if exc.cap_kind == "plane" and exc.cap_target != "local"
                        else "lane_inflight_cap"
                    )
        if missing_holds:
            refused.update(_full_lane_reasons(key, missing_holds, kind, caps))
        return refused

    return load_args, _probe_from_snapshot


_ORIG_SLOTS_INFLIGHT_LOADS = slots.inflight_loads
_ORIG_SLOTS_PROBE = slots.probe
_ORIG_FULL_LANE_REASONS = _full_lane_reasons
_ORIG_LOAD_ARGUMENTS = _load_arguments
_ORIG_COUNT_BY_LANE = count_inflight_dispatches_by_lane
_ORIG_COUNT_BY_PLANE = count_inflight_dispatches_by_plane


def _present_full_lanes(config, lanes, full, by_lane, by_plane):
    """Return a config and counts for one router call whose cap comparisons exclude the full lanes."""
    limits = config.get("limits")
    lane_caps, lanes_ok = route._parse_inflight_cap_map(limits, LANE_INFLIGHT_CAP_KEY, min_val=0)
    plane_caps, plane_error = route._parse_plane_caps(limits)
    if not full or not lanes_ok or plane_error: return config, by_lane, by_plane
    lane_caps, by_lane, by_plane = dict(lane_caps), dict(by_lane), dict(by_plane)
    # A plane count excludes every lane of the plane, so use it only if no lane there can still be dispatched.
    open_planes = {route._plane_of(placement) for lane, placement in lanes.items() if lane not in full}
    for lane, reason in full.items():
        plane = route._plane_of(lanes[lane])
        if reason == "plane_inflight_cap" and plane not in open_planes and plane in plane_caps:
            by_plane[plane] = max(by_plane.get(plane, 0), plane_caps[plane])
        elif not any(ch.isspace() for ch in lane):  # The router reads any other lane ID as an invalid cap map.
            by_lane[lane] = max(by_lane.get(lane, 0), lane_caps.setdefault(lane, 1))
    return {**config, "limits": {**limits, LANE_INFLIGHT_CAP_KEY: {"value": lane_caps}}}, by_lane, by_plane


def _name_full_lanes(result: Mapping[str, Any], full: Mapping[str, str], failed) -> Dict[str, Any]:
    """Name exclusions without replacing a prior dispatch failure or a cap with a quota hold."""
    # A candidate is a lane or lane/model, and lane IDs can themselves contain slashes.
    lanes = sorted(full.keys() | failed, key=len, reverse=True)

    def named(row):
        cand = row.get("cand")
        if row.get("reason") not in (*_SEAT_CAP_REASONS, "previous_attempt_failed") or not isinstance(cand, str): return row
        lane = next((lane for lane in lanes if cand == lane or cand.startswith(lane + "/")), None)
        if lane is None or lane in failed: return row
        if row["reason"] in _SEAT_CAP_REASONS and full[lane] not in _SEAT_CAP_REASONS: return row
        return {**row, "reason": full[lane]}

    return {**result, "excluded": [named(row) for row in result.get("excluded") or ()]}


def _writer_cap_is_zero(lane: str, placement: Optional[str], caps: slots.SlotCaps) -> bool:
    """True when any cap that applies to a writer on ``lane`` is 0, so the seat can never clear."""
    if placement is None:
        return True
    plane = route._plane_of(placement)
    if (caps.total == 0 or caps.plane.get(plane) == 0
            or caps.placement.get(placement) == 0 or caps.lane.get(lane) == 0):
        return True
    label = slots.host_of(caps, placement)
    if label is not None:
        host = caps.hosts[label]
        return host.total == 0 or host.heavy == 0
    return False


def _claim_blocked_before_submit(
    events: Sequence[Mapping[str, Any]],
    node_id: Optional[str],
    attempt: int,
    fence: int,
    claim_idx: int,
) -> bool:
    """True when the present claim failed before submit and cannot resume without --retry-failed."""
    if not isinstance(node_id, str) or not node_id:
        return False
    tail = events[claim_idx + 1:] if claim_idx >= 0 else events
    for ev in tail:
        if (ev.get("node") != node_id
                or type(ev.get("attempt")) is not int or ev.get("attempt") != attempt
                or ev.get("fence") not in (None, fence)):
            continue
        etype = ev.get("type")
        if etype == "dispatch_failed":
            return True
        if etype == "receipt" and ev.get("state") == "before_submit_point":
            if not accept.is_unsubmitted_backpressure(events, ev, node=node_id, attempt=attempt, fence=fence):
                return True
    return False


def _mark_legal_with_free_seat(result: Mapping[str, Any], lane: str, model: Any) -> Dict[str, Any]:
    """Add ``legal_with_free_seat: True`` to the cap rows of ``lane`` or ``lane/model``."""
    targets = {lane}
    if isinstance(model, str) and model:
        targets.add(f"{lane}/{model}")
    rows = [
        {**row, "legal_with_free_seat": True}
        if isinstance(row, Mapping) and row.get("reason") in _SEAT_CAP_REASONS and row.get("cand") in targets
        else row
        for row in result.get("excluded") or ()
    ]
    return {**result, "excluded": rows}


def _load_dispatch_native_cloud_local_ban() -> Tuple[Optional[Dict[str, FrozenSet[str]]], Optional[str]]:
    routing, cfg_err = _policy_doc("routing.json")
    if cfg_err is not None:
        if isinstance(cfg_err, policy.ConfigFileError) and cfg_err.kind == "missing":
            return dict(route.DEFAULT_NATIVE_CLOUD_LOCAL_BAN), None
        return None, "invalid_config"
    ban_map, ban_err = route.parse_native_cloud_local_ban(routing, default_when_missing=True)
    if ban_err is not None:
        return None, ban_err
    return ban_map, None


def _local_launch_configs(lane):
    """Read both identities even when the dispatch no longer matches its lane."""
    lane_cfg = local_cfg = error = None
    try:
        lane_cfg = exec_local.load_lanes_config().get(lane)
    except exec_local.ExecLocalError as exc:
        error = exc.code
    try:
        local_cfg = exec_local.load_local_exec_config()
    except exec_local.ExecLocalError as exc:
        error = error or exc.code
    return lane_cfg, local_cfg, error


def _resolve_local_launch_identity(
    node_type: str,
    declared_agent: str,
    lane_cfg: Any,
    local_cfg: Any,
    *,
    validated: Optional[exec_local.DispatchRecord] = None,
) -> Tuple[Optional[Tuple[Any, ...]], Tuple[Any, ...], Optional[str]]:
    if node_type in _NON_REPO_NODE_TYPES:
        agents = (declared_agent, lane_cfg.agent, lane_cfg.orca_agent)
        identity = (lane_cfg.lane_id, lane_cfg.agent, lane_cfg.orca_agent, local_cfg.non_repo_entry)
        return identity, agents, None
    if validated is not None:
        try:
            orca_agent = exec_local._resolve_orca_agent(validated, lane_cfg, local_cfg)
        except exec_local.ExecLocalError as exc:
            return None, (declared_agent, lane_cfg.agent, lane_cfg.orca_agent), exc.code
    else:
        orca_agent = lane_cfg.orca_agent
        if orca_agent is None:
            orca_agent = local_cfg.agents.get(declared_agent)
        if orca_agent is None and orca_probe.is_valid_orca_agent(declared_agent):
            orca_agent = declared_agent
        if not orca_probe.is_valid_orca_agent(orca_agent):
            return None, (declared_agent, lane_cfg.agent, lane_cfg.orca_agent), "agent_unconfigured"
    agents = (declared_agent, lane_cfg.agent, lane_cfg.orca_agent, orca_agent)
    identity = (lane_cfg.lane_id, lane_cfg.agent, lane_cfg.orca_agent, orca_agent, local_cfg.orca_cmd)
    return identity, agents, None


def _check_local_native_cloud_policy(
    *,
    cur: Mapping[str, Any],
    ledger: Ledger,
    handover_record_loader: Callable[[Mapping[str, Any], str], Dict[str, Any]],
    node_type: str,
    declared_agent: str,
    lane_cfg: Any,
    local_cfg: Any,
    validated: Optional[exec_local.DispatchRecord] = None,
    expected_identity: Optional[Tuple[Any, ...]] = None,
    cur_record: Any = None,
    merged_policy: Any = None,
    dl_err: Optional[str] = None,
    has_resolved_data_level: bool = False,
) -> Tuple[Optional[Tuple[Any, ...]], Optional[str]]:
    from . import cli

    ban_map, ban_err = _load_dispatch_native_cloud_local_ban()
    if ban_err is not None or ban_map is None:
        return None, ban_err or "invalid_config"
    if not has_resolved_data_level:
        try:
            cur_record = handover_record_loader(cur["handover"], ledger.state_dir)
        except (OSError, ValueError, KeyError, TypeError, _scheduler.GraphError):
            cur_record = None
            dl_err = "malformed_handover_record"
            merged_policy = None
        else:
            _, dl_err, merged_policy = cli.resolve_node_effective_data_level(
                cur["node"], cur_record, cur["handover"], None, cur["events"],
                ledger.state_dir, cur["scheduler"].nodes,
            )
    cur_node = cur["node"]
    wk_err, node_work_kinds = route._validate_work_kinds(cur_node)
    bad_data_level = (
        isinstance(cur_node, Mapping)
        and "data_level" in cur_node
        and cur_node["data_level"] not in ("normal", "local_only")
    )
    verified_local_only = (
        dl_err is None
        and not bad_data_level
        and cur_record is not None
        and cli.resolve_trusted_local_only_necessity(
            cur_node, cur_record, cur["handover"], None, cur["events"],
            ledger.state_dir, cur["scheduler"].nodes, merged_policy,
        )
    )
    trusted_host_verify = (
        dl_err is None
        and not bad_data_level
        and wk_err is None
        and ("host_verify" in node_work_kinds)
    )
    identity: Optional[Tuple[Any, ...]] = None
    id_err: Optional[str] = None
    agents_to_check: List[Any] = [declared_agent]
    if lane_cfg is not None and local_cfg is not None:
        identity, resolved_agents, id_err = _resolve_local_launch_identity(
            node_type, declared_agent, lane_cfg, local_cfg, validated=validated,
        )
        agents_to_check.extend(resolved_agents)
    else:
        if lane_cfg is not None:
            agents_to_check.extend((lane_cfg.agent, lane_cfg.orca_agent))
        if local_cfg is not None and node_type not in _NON_REPO_NODE_TYPES:
            agents_to_check.append(local_cfg.agents.get(declared_agent))
    if expected_identity is not None:
        agents_to_check.extend((expected_identity[1], expected_identity[2]))
        if node_type not in _NON_REPO_NODE_TYPES and len(expected_identity) >= 4:
            agents_to_check.append(expected_identity[3])
    for agent_candidate in agents_to_check:
        if agent_candidate is not None and route.native_cloud_local_ban_applies(
            ban_map,
            placement="local",
            node_type=node_type,
            declared_agent=agent_candidate,
            verified_local_only=verified_local_only,
            trusted_host_verify=trusted_host_verify,
        ):
            return None, route.NATIVE_CLOUD_LOCAL_BAN_REASON
    if id_err is not None:
        return None, id_err
    if expected_identity is not None and identity != expected_identity:
        return None, "launch_identity_changed"
    return identity, None


def route_after_dispatch_failures(
    router: Callable[..., Dict[str, Any]],
    node: Mapping[str, Any],
    config: Mapping[str, Any],
    snapshot: Mapping[str, Any],
    now: str,
    *,
    events: Sequence[Mapping[str, Any]],
    fence: int,
    attempt: int,
    node_id: Optional[str] = None,
    review_excluded_families: Sequence[str] | set[str] | frozenset[str] = (),
    required_reviewer_families: Optional[int] = None,
    placement_constraint: Optional[str] = None,
    trusted_local_only: Optional[bool] = None,
) -> Dict[str, Any]:
    target_id = node_id if isinstance(node_id, str) and node_id else node.get("id")
    excluded = failed_lanes(events, target_id, attempt, fence=fence) if isinstance(target_id, str) and target_id else set()
    extra: Dict[str, Any] = {"placement_constraint": placement_constraint} if placement_constraint is not None else {}
    if trusted_local_only is not None:
        extra["trusted_local_only"] = trusted_local_only
    if count_inflight_dispatches_by_lane is _ORIG_COUNT_BY_LANE and count_inflight_dispatches_by_plane is _ORIG_COUNT_BY_PLANE:
        _, by_placement, by_lane = _inflight_totals(events)
        by_plane: Dict[str, int] = {}
        for placement, count in by_placement.items():
            plane = route._plane_of(placement)
            by_plane[plane] = by_plane.get(plane, 0) + count
    else:
        by_lane, by_plane = count_inflight_dispatches_by_lane(events), count_inflight_dispatches_by_plane(events)
    full: Dict[str, str] = {}
    refused_again: set[str] = set()
    now_dt = remote_dispatch.parse_quota_time(now)
    quota_lanes = set() if now_dt is None else set(remote_dispatch.read_quota_holds(None, now_dt.timestamp()))

    def ask(cfg, lane_counts, plane_counts, required, extra_excluded=()):
        return router(
            node, cfg, snapshot, now,
            inflight_by_lane=lane_counts,
            inflight_by_plane=plane_counts,
            review_excluded_families=review_excluded_families,
            excluded_lanes=excluded | refused_again | quota_lanes | set(extra_excluded),
            required_reviewer_families=required,
            **extra,
        )

    try:
        caps = slots.load_caps()
    except slots.SlotError as exc:
        # The router and dispatch already name invalid limits.
        caps = None
        if exc.code == "config_dir_invalid": return blocked("seats_unreadable", task_id=target_id)
    state_dir = _held_ledger_dir(events)
    free_seat_proof: Optional[Tuple[str, Any]] = None
    if caps is None:
        extra.update(_load_arguments())
        result = ask(config, by_lane, by_plane, required_reviewer_families)
    else:
        claim_idx = latest_scheduler_claim_index(events, target_id, fence)
        held = (Attempt.from_event(target_id, events[claim_idx]) if claim_idx >= 0 else None) or Attempt(str(target_id), str(target_id), attempt, fence)
        key = slot_key(state_dir or "", held.task, held.node, held.number, held.fence)
        kind = "light" if node.get("type") == "review" else "heavy"
        lanes = _live_lanes(config)
        use_unified_seats = (
            slots.inflight_loads is _ORIG_SLOTS_INFLIGHT_LOADS
            and slots.probe is _ORIG_SLOTS_PROBE
            and _full_lane_reasons is _ORIG_FULL_LANE_REASONS
            and _load_arguments is _ORIG_LOAD_ARGUMENTS
        )

        def ask_free(required, probe_lanes):
            """Ask until the router names a lane with a free seat, or none."""
            while True:
                answer = ask(*_present_full_lanes(config, lanes, full, by_lane, by_plane), required)
                lane, placement = answer.get("lane_id"), answer.get("placement")
                if not placement or not isinstance(lane, str): return answer
                now_full = probe_lanes({lane: placement})
                if not now_full: return answer
                if lane in refused_again:
                    rows = [*(answer.get("excluded") or ()), {"cand": lane, "reason": now_full[lane]}]
                    return blocked("no_legal_candidate", rows, answer.get("readings_at"), answer.get("task_id"))
                lanes.setdefault(lane, placement)
                full.update(now_full)
                refused_again.add(lane)

        try:
            if use_unified_seats:
                load_args, probe_lanes = _snapshot_seats_and_loads(key, lanes, kind, caps)
                extra.update(load_args)
            else:
                extra.update(_load_arguments())
                probe_lanes = lambda check_lanes: _full_lane_reasons(key, check_lanes, kind, caps)
            full.update(probe_lanes(lanes))
            result = ask_free(required_reviewer_families, probe_lanes)
            if full and not result.get("placement"):
                refused_again.clear()
                without_shared_caps = ask(config, by_lane, by_plane, required_reviewer_families)
                if without_shared_caps.get("placement"):
                    if result.get("reason") == "two_reviewer_families_unavailable":
                        # Both families are legal. Seat this reviewer in a free family if possible.
                        result = ask_free(1, probe_lanes)
                    lane = without_shared_caps.get("lane_id")
                    if not result.get("placement") and isinstance(lane, str) and lane in full:
                        rows = list(result.get("excluded") or ())
                        # The router can omit the cap row when its last-resort retry fails.
                        if not any(row.get("reason") in (*_SEAT_CAP_REASONS, "previous_attempt_failed")
                                   and str(row.get("cand", "")).split("/")[0] == lane for row in rows):
                            rows.append({"cand": lane, "reason": full[lane]})
                        result = blocked("no_legal_candidate", rows, result.get("readings_at"), result.get("task_id"))
                if (not result.get("placement") and node.get("type") == "implement"
                        and not _claim_blocked_before_submit(events, target_id, attempt, fence, claim_idx)):
                    permanent_full = {lane for lane in full if _writer_cap_is_zero(lane, lanes.get(lane), caps)}
                    proved = ask(config, {}, {}, required_reviewer_families, extra_excluded=permanent_full)
                    proved_lane = proved.get("lane_id")
                    if (proved.get("placement") and isinstance(proved_lane, str)
                            and proved_lane in full and proved_lane not in permanent_full
                            and proved_lane not in excluded and proved_lane not in quota_lanes):
                        free_seat_proof = (proved_lane, proved.get("model"))
        except slots.SlotError:
            return blocked("seats_unreadable", task_id=target_id)
        if full: result = _name_full_lanes(result, full, excluded | quota_lanes)
    if quota_lanes: result = _name_full_lanes(result, dict.fromkeys(quota_lanes, "remote_dispatch_quota_low"), excluded)
    if excluded:
        prior = [item for item in (result.get("excluded") or ()) if item.get("reason") != "previous_attempt_failed"]
        result = dict(result)
        result["excluded"] = [
            *prior,
            *({"cand": lane, "reason": f"lane_excluded:{lane}:dispatch_failed"} for lane in sorted(excluded)),
        ]
        cap = (
            "plane_inflight_cap", "lane_inflight_cap", "workro_inflight_cap", "local_busy",
            route.LOCAL_DISK_LOW_REASON, route.LOCAL_HOST_LOAD_EXCLUSION, route.LOCAL_HOST_MEMORY_EXCLUSION,
            route.REMOTE_HOST_LOAD_EXCLUSION,
        )
        if (not result.get("placement") and result.get("reason") in _LANE_EXCLUSION_REASONS
                and not any(item.get("reason") in cap for item in prior)):
            result["reason"] = "all_lanes_failed"
    if free_seat_proof is not None and not result.get("placement"):
        result = _mark_legal_with_free_seat(result, *free_seat_proof)
    if not result.get("placement") and result.get("reason") in _CAP_WAIT_REASONS and isinstance(target_id, str):
        cap_reason = next((row.get("reason") for row in result.get("excluded") or () if row.get("reason") in _SEAT_CAP_REASONS), None)
        if cap_reason: _record_cap_wait(events, state_dir, target_id, attempt, fence, cap_reason)
    return result


def _spec_is_cloud_eligible(
    spec: Mapping[str, Any],
    *,
    cli_data_level: Optional[str],
    default_placement: Optional[str],
    lanes: Optional[Sequence[Mapping[str, Any]]] = None,
    allowed_cloud_placements: FrozenSet[str] = frozenset(),
    lane_placements: Optional[Mapping[str, str]] = None,
) -> bool:
    if not allowed_cloud_placements or spec.get("type") == "vm_accept":
        return False
    spec_dl = spec.get("data_level") if "data_level" in spec else None
    if cli_data_level is not None and spec_dl is not None:
        if cli_data_level not in policy.VALID_DATA_LEVELS or spec_dl not in policy.VALID_DATA_LEVELS:
            return False
        eff_dl = policy._stricter_data_level(cli_data_level, spec_dl)
    else:
        eff_dl = spec_dl if spec_dl is not None else (cli_data_level if cli_data_level is not None else "normal")
    if eff_dl != "normal":
        return False
    constraint = spec.get("placement_constraint", default_placement)
    if constraint is None:
        return True
    err, parsed = route.parse_run_placement_constraint(constraint)
    if err is not None or parsed is None:
        return False
    kind, val = parsed
    if kind == "any":
        return True
    resolved_lanes = lanes
    if resolved_lanes is None and isinstance(lane_placements, Mapping):
        resolved_lanes = [
            {"id": lane, "placement": placement}
            for lane, placement in lane_placements.items()
        ]
    if isinstance(resolved_lanes, Sequence) and not isinstance(resolved_lanes, (str, bytes)) and resolved_lanes:
        # A bare vendor name may identify a lane on a different placement. Resolve it as preflight does.
        err, matched = route._resolve_run_constraint_lanes(parsed, resolved_lanes)
        return err is None and any(
            route._norm_str(row.get("placement")) in allowed_cloud_placements for row in matched
        )
    # Without a lane register only a placement named by the constraint can be counted.
    if kind == "agent_placement":
        return val[1] in allowed_cloud_placements
    return kind in ("placement", "auto") and val in allowed_cloud_placements


def count_cloud_eligible_specs(
    specs: Sequence[Tuple[int, str, Mapping[str, Any]]],
    repo: str,
    config_dir: Optional[str],
    *,
    example_dir: Optional[Path] = None,
    data_level: Optional[str] = None,
    default_placement: Optional[str] = None,
    effective_levels: Optional[Mapping[int, str]] = None,
) -> int:
    """Count specs in a batch eligible for uncapped pure vendor cloud execution.

    ``effective_levels`` maps a spec index to its decided run level, which can be stricter than ``data_level``
    because of an existing handover. Configuration that cannot be read or parsed makes no spec eligible.
    """
    resolved_cfg = os.path.realpath(str(policy.resolve_config_dir(config_dir)))
    merged, err_reason, _ = policy.load_repo_policy_checked(config_dir=resolved_cfg)
    if merged is None or err_reason is not None:
        return 0
    pdec = policy.classify_repo_policy(repo, merged)
    if not pdec.ok or pdec.policy_level != "normal":
        return 0
    allowed_cloud = route.PURE_VENDOR_CLOUD_PLACEMENTS - policy.policy_denied_placements(repo, merged)
    try:
        limits_doc = policy.load_json_config(
            "limits.json",
            config_dir=resolved_cfg,
            example_dir=example_dir,
            fallback_to_example=example_dir is not None,
            required=True,
        )
    except policy.ConfigFileError:
        return 0
    host_mapped, host_err = route._parse_host_mapped_placements(limits_doc)
    if host_err is not None or host_mapped is None:
        return 0
    allowed_cloud = allowed_cloud - host_mapped
    try:
        lanes_doc = policy.load_json_config(
            "lanes.json",
            config_dir=resolved_cfg,
            example_dir=example_dir,
            fallback_to_example=example_dir is not None,
            required=True,
        )
    except policy.ConfigFileError as exc:
        if exc.kind != "missing":
            return 0
        lanes_doc = None
    if isinstance(lanes_doc, Mapping) and "stages" in lanes_doc:
        # The writer of every batch task runs in the build stage, so that stage binds each spec.
        stage_err, stage_constraint = route._resolve_stage_constraint({"stage": "build"}, lanes_doc)
        if stage_err is not None or stage_constraint is None or stage_constraint == "local_only":
            return 0
        if stage_constraint.startswith("host:"):
            allowed_cloud = allowed_cloud & {stage_constraint[len("host:"):]}
    lanes = lanes_doc.get("lanes", []) if isinstance(lanes_doc, Mapping) else []
    if not allowed_cloud or not isinstance(lanes, list):
        return 0
    return sum(
        1 for index, _, spec in specs
        if _spec_is_cloud_eligible(
            spec,
            cli_data_level=(effective_levels or {}).get(index, data_level),
            default_placement=default_placement,
            lanes=lanes,
            allowed_cloud_placements=allowed_cloud,
        )
    )


def batch_worker_cap(
    config_dir: Optional[str],
    *,
    example_dir: Optional[Path] = None,
    cloud_eligible_specs: Optional[int] = None,
) -> int:
    """Return batch pool max_workers cap from limits.json (plane_caps sum, else local_workers upper bound)."""
    try:
        limits = policy.load_json_config(
            "limits.json",
            config_dir=os.path.realpath(str(policy.resolve_config_dir(config_dir))),
            example_dir=example_dir,
            fallback_to_example=example_dir is not None,
            required=True,
        )
    except policy.ConfigFileError as exc: raise ValueError(f"batch: {exc}") from exc
    if route.PLANE_CAP_KEY in limits:
        caps, error = route._parse_plane_caps(limits)
        if error: raise ValueError(f"batch: {error}")
        base = sum(caps.values())
        if "cloud" not in caps and type(cloud_eligible_specs) is int and cloud_eligible_specs > 0:
            return max(base, min(64, base + cloud_eligible_specs))
        return base
    _, hard, valid = readings._parse_local_workers(limits)
    if not valid or hard is None: raise ValueError("batch: invalid local_workers in limits.json")
    return hard


def _find_cycle_nodes(nodes: Sequence[Mapping[str, Any]]) -> List[str]:
    ids = {n["id"] for n in nodes}
    deps_by_id = {n["id"]: [dep for dep in (n.get("hard_deps") or ()) if dep in ids] for n in nodes}
    state: Dict[str, int] = {}
    stack: List[str] = []

    def dfs(nid: str) -> Optional[List[str]]:
        state[nid] = 1
        stack.append(nid)
        for dep in deps_by_id[nid]:
            if state.get(dep, 0) == 1: return [*stack[stack.index(dep):], dep]
            if state.get(dep, 0) == 0 and (found := dfs(dep)) is not None: return found
        stack.pop()
        state[nid] = 2
        return None

    for nid in deps_by_id:
        if state.get(nid, 0) == 0 and (found := dfs(nid)) is not None: return found
    return []


def validate_batch_specs(specs: Sequence[Tuple[int, str, Mapping[str, Any]]], repo: str) -> None:
    """Reject overlapping allowed_files, shared resources, and hard_deps cycles across batch specs."""
    unnamed_bases = [Path(fn).name for _, fn, sp in specs if "id" not in sp]
    dup_bases = {b for b in unnamed_bases if unnamed_bases.count(b) > 1}
    id_to_file: Dict[str, str] = {}
    nodes: List[Dict[str, Any]] = []
    for _, filename, spec in specs:
        nid = spec["id"] if "id" in spec else (filename if Path(filename).name in dup_bases else Path(filename).name)
        vm_accept = spec.get("type") == "vm_accept"
        if nid in id_to_file: raise ValueError(f"batch conflict: duplicate spec id {nid!r} ({id_to_file[nid]}, {filename})")
        id_to_file[nid] = filename
        nodes.append({
            "id": nid,
            "type": "vm_accept" if vm_accept else "implement",
            "repo": repo,
            "owned_files": list(spec.get("allowed_files", ())) if vm_accept else list(spec["allowed_files"]),
            "shared_resources": spec.get("shared_resources"),
            "source": {"plan_sha256": "0" * 64, "approval": "batch-validation"},
            "hard_deps": spec.get("hard_deps"),
        })
    try:
        _scheduler.validate_graph(nodes)
        _scheduler.validate_graph([{**node, "hard_deps": []} for node in nodes])
        for i, node_a in enumerate(nodes):
            aid = node_a["id"]
            for node_b in nodes[i + 1 :]:
                bid = node_b["id"]
                for pa in node_a["owned_files"]:
                    for pb in node_b["owned_files"]:
                        if accept.owned_patterns_overlap(pa, pb):
                            raise _scheduler.GraphError(
                                f"nodes {aid!r} and {bid!r} have overlapping owned_files ({pa!r}, {pb!r}) without hard_deps ordering",
                                code="overlapping_owned_files",
                            )
    except _scheduler.GraphError as exc:
        if exc.code == "cyclic_dependencies":
            cycle = _find_cycle_nodes(nodes)
            if cycle:
                chain = " -> ".join(
                    f"{nid} ({id_to_file[nid]})" if id_to_file.get(nid) != nid else nid
                    for nid in cycle
                )
                raise ValueError(f"batch conflict: hard_deps cycle ({chain}): {exc}") from exc
        involved = [
            f"{nid}={fn}" for nid, fn in id_to_file.items()
            if f"{nid!r}" in str(exc) and fn != nid
        ]
        prefix = f"batch conflict ({', '.join(involved)})" if involved else "batch conflict"
        raise ValueError(f"{prefix}: {exc}") from exc


def prepare_batch(
    task_specs: Sequence[str],
    repo: str,
    levels: Sequence[str],
    config_dir: Optional[str],
    *,
    example_dir: Optional[Path] = None,
    data_level: Optional[str] = None,
    default_placement: Optional[str] = None,
) -> Tuple[List[Tuple[int, str, Dict[str, Any]]], int]:
    """Load, schema-check, conflict-check, and compute worker cap for a --task-spec batch."""
    specs: List[Tuple[int, str, Dict[str, Any]]] = []
    for index, filename in enumerate(task_specs, 1):
        try: spec: object = json.loads(Path(filename).read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc: raise ValueError(f"{filename}: {exc}") from exc
        if not isinstance(spec, dict): raise ValueError(f"{filename}: expected a task spec object")
        if "data_level" in spec and (type(spec["data_level"]) is not str or spec["data_level"] not in levels): raise ValueError(f"{filename}: invalid data_level {spec['data_level']!r} (expected {', '.join(levels)})")
        if "placement_constraint" in spec and route.parse_run_placement_constraint(spec["placement_constraint"])[0] is not None: raise ValueError(f"{filename}: invalid placement_constraint {spec['placement_constraint']!r}")
        allowed, verify = spec.get("allowed_files"), spec.get("verify", [])
        if not allowed or not all(
            isinstance(values, list) and all(isinstance(value, str) and value.strip() for value in values)
            for values in (allowed, verify)
        ):
            raise ValueError(f"{filename}: expected allowed_files and verify as lists of non-empty strings")
        if any(not isinstance(value, str) or not value.strip() for value in (spec.get("task_file"), spec.get("title"), spec.get("id", Path(filename).name))): raise ValueError(f"{filename}: expected non-empty task_file, title and spec id")
        specs.append((index, filename, spec))
    validate_batch_specs(specs, repo)
    cloud_eligible = count_cloud_eligible_specs(
        specs, repo, config_dir, example_dir=example_dir, data_level=data_level, default_placement=default_placement,
    )
    return specs, batch_worker_cap(config_dir, example_dir=example_dir, cloud_eligible_specs=cloud_eligible)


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


def _verification_results(run, sha, count):
    if not run or run.status != "exited" or run.exit_code != 0 or run.truncated or run.invalid_utf8:
        return []
    doc, error = accept._loads_json_strict(run.stdout)
    results = doc.get("results") if not error and isinstance(doc, dict) and doc.get("sha") == sha else None
    if not isinstance(results, list) or len(results) != count:
        return []
    for result in results:
        if (not isinstance(result, dict) or result.keys() != {"exit_code", "duration_ms", "output_tail"}
                or type(result["exit_code"]) is not int or not -255 <= result["exit_code"] <= 255
                or type(result["duration_ms"]) is not int or not 0 <= result["duration_ms"] <= 3_600_000
                or not isinstance(result["output_tail"], str)):
            return []
        text = remote_dispatch._scrub_stderr_tail(result["output_tail"], limit=1024)
        text = remote_dispatch._truncate_utf8_bytes(text, 1024)
        try:
            _ledger._validate_scalar("output_tail", text, "output_tail", None)
        except _ledger.LedgerError:
            text = "[redacted]"
        result["output_tail"] = text
    return results


_VM_ACCEPT_ERROR_LIMIT = 200


def _vm_accept_error(detail):
    """Redact and bound the provider lease reason / run error kept on a vm_accept receipt."""
    parts = []
    for key in ("reason", "error"):
        value = detail.get(key) if isinstance(detail, Mapping) else None
        if not isinstance(value, str) or not value.strip():
            continue
        text = remote_dispatch._scrub_stderr_tail(value, limit=_VM_ACCEPT_ERROR_LIMIT)
        text = remote_dispatch._truncate_utf8_bytes(text, _VM_ACCEPT_ERROR_LIMIT)
        try:
            _ledger._validate_scalar("reason", text, "str", None)
        except _ledger.LedgerError:
            text = "[redacted]"
        if text not in parts:
            parts.append(text)
    return "; ".join(parts)


_VM_UNCONFIRMED_REASONS = ("vm_acquire_unconfirmed", "vm_release_unconfirmed")
_VM_ACCEPT_PLACEMENTS = frozenset({"vm_pro", "vm_free"})


def _is_vm_accept_lane(lane: Mapping[str, Any]) -> bool:
    return (lane.get("placement") in _VM_ACCEPT_PLACEMENTS
            and route._vm_accept_lane(dict(lane, placement="vm_pro")))


def _vm_accept_reason(reason, error):
    return f"{reason}: {error}" if error and error != reason else reason


_VM_BREAKER_OPEN = "vm_plane_breaker_open"


def _vm_receipt_reason(reason, error):
    """Ledger reason for a pre-submit vm_accept receipt.

    A breaker refusal happens before any VM is acquired. It is recorded under the
    ``lane_paused`` local-refusal class (the whole VM plane is paused) so it clears the
    write_ahead claim without starting a lane trial cooldown.
    """
    if reason == _VM_BREAKER_OPEN:
        return f"lane_paused:{_VM_BREAKER_OPEN}"
    return _vm_accept_reason(reason, error)


def _vm_handover_binding(ctx, state_dir, spec_file, load_record):
    """Bind the supplied handover to the admitted ledger record before staging commands."""
    from . import cli

    handover = ctx["handover"]
    try:
        supplied, error = accept._loads_json_strict(read_regular_text(spec_file))
        record = load_record(handover, state_dir)
        if error or not cli.validate(supplied, cli.HANDOVER):
            return None, None
        if record["kind"] != "implement":
            supplied.pop("source", None)
        expected = dict(record, repo=handover["repo"], handed_at=handover["timestamp"])
        if "risk" in handover:
            expected["risk_tier"] = handover["risk"]
        digest = hashlib.sha256(cli._ascii(expected, sort=True).encode()).hexdigest()
        if (hashlib.sha256(cli._ascii(supplied, sort=True).encode()).hexdigest() != digest
                or record["acceptance"] != handover["acceptance"]):
            return None, None
        if handover.get("split_sha256"):
            binding = _rfind(ctx["events"], lambda ev: ev.get("type") == "graph_accepted" and ev.get("node") == handover["node"])
            nodes = cli._nodes_from_handover(handover, state_dir, record=record)
            if binding < 0 or cli._accepted_plan_digest(ctx["events"][binding]) != cli._plan_content_digest(handover, nodes, record):
                return None, None
        return record, digest
    except (OSError, ValueError, KeyError, TypeError):
        return None, None


def _vm_accept_egress(ctx, record, lane):
    from . import cli

    config = route.load_config(model_free=True, enforce_launch_qualification=False)
    lanes = config.get("lanes")
    if not route._valid_lanes_config(lanes):
        return "invalid_lanes_config"
    if "reason" in config:
        return "invalid_vm_config"
    projected = cli._project_node_for_route(ctx["node"], record, ctx["handover"], config)
    if policy.local_only(projected, config.get("repo_policy"), lanes_cfg=lanes):
        return "data_level_local_only"
    error, stage = route._resolve_stage_constraint(projected, lanes)
    current_lane = next((row for row in lanes["lanes"] if row["id"] == lane["id"]), {})
    if not _is_vm_accept_lane(current_lane) or current_lane.get("placement") != lane.get("placement"):
        return "invalid_vm_accept_lane"
    if error:
        return error
    denied = policy.policy_denied_placements(projected.get("repo"), config.get("repo_policy"))
    reason = route._placement_rule_reason(current_lane, restricted=False, constraint=stage,
                                          node_type="vm_accept", orca_remote_cfg=None,
                                          denied_placements=denied)
    if reason == "vm_accept_requires_vm_pro" and current_lane.get("placement") in _VM_ACCEPT_PLACEMENTS:
        return None
    return reason


def _execute_vm_accept(ledger, ctx, consumed, route_ev, *, spec_file, load_record, timeout_s, now, unlock, seats, driver_slot):
    from . import plane_status

    node, handover, events = ctx["node"], ctx["handover"], ctx["events"]
    if remote_dispatch._is_restricted(handover, node, events, node["id"]):
        return _refuse_dispatch("data_level_local_only")
    record, digest = _vm_handover_binding(ctx, ledger.state_dir, spec_file, load_record)
    if record is None:
        return _refuse_dispatch("vm_handover_digest_mismatch")
    if any(key in route_ev for key in ("model", "launch_model", "family", "effort", "account")):
        return _refuse_dispatch("invalid_vm_route")
    doc, error = _policy_doc("lanes.json")
    if error or not route._valid_lanes_config(doc):
        return _refuse_dispatch("invalid_lanes_config")
    lane = next((row for row in doc["lanes"] if row["id"] == consumed["lane"]), {})
    if (not _is_vm_accept_lane(lane) or route._lane_not_live(lane)
            or consumed["agent"] != lane["agent"] or consumed["placement"] != lane["placement"]):
        return _refuse_dispatch("invalid_vm_accept_lane")
    lane_placement = lane["placement"]
    if error := plane_status.dispatch_block(events, route_ev, exec_local._resolve_now(now), ledger.state_dir):
        return _refuse_dispatch(error)
    total_cap, plane_caps, placement_caps, lane_caps, host_mapped, error = _load_inflight_cap_bundle()
    if error:
        return _refuse_dispatch(error)
    if _inflight_cap_exceeded(
        events, lane_placement, total_cap, placement_caps, consumed["lane"], lane_caps,
        plane_caps=plane_caps, host_mapped_placements=host_mapped,
    ):
        return _refuse_dispatch("workro_inflight_cap")
    inflight, _ = _resolve_inflight_entries(events)
    if unresolved_write_ahead(events, node["id"]) or any(row["node"] == node["id"] for row in inflight):
        return _refuse_dispatch("prior_attempt_pending_submit")
    sha, commands, repo = vm_adapter.vm_accept_sha(node.get("base_sha")), record["acceptance"], node.get("repo")
    budget = timeout_s or lane.get("timeout_s", vm_adapter.VM_WRITER_DEFAULT_DEADLINE_S)
    if not vm_adapter._valid_timeout(budget):
        return _refuse_dispatch("invalid_vm_config")
    image = lane.get("image")
    if image is not None and not vm_adapter.valid_vm_image(image):
        return _refuse_dispatch("invalid_vm_image")
    repos, error = _policy_doc("local-exec.json")
    repo_path = (repos.get("repos") or {}).get(repo) if not error and isinstance(repos.get("repos"), dict) else None
    if not isinstance(repo_path, str) or not os.path.isabs(repo_path):
        return _refuse_dispatch("missing_repo")
    if not vm_adapter.valid_vm_verify_commands(commands) or any(exec_local._contains_secret_shape(cmd) for cmd in commands):
        return _refuse_dispatch("invalid_verify_commands")
    state = ctx["state"]
    identity = dict(node=node["id"], graph=ctx["task_id"], node_type="vm_accept", placement=lane_placement,
                    lane=lane["id"], agent=lane["agent"], attempt=state["attempt"], fence=state["fence"], repo=repo, sha=sha,
                    plan_digest=digest)

    def event(kind, **fields):
        return dict(identity, type=kind, timestamp=exec_local._resolve_now(now), **fields)

    submitted = False

    def on_submit():
        # The ledger lock was released while the VM was acquired; re-take it only for this
        # short critical section and re-verify the claim before any submit is written.
        nonlocal submitted
        with ledger.exclusive_lock():
            current = ctx["scheduler"]._replay_locked()["states"].get(node["id"])
            if (not current or not current["active"] or current["done"] or current["unknown_submitted"]
                    or current.get("status") == "superseded"
                    or (current["attempt"], current["fence"]) != (state["attempt"], state["fence"])):
                return "stale_fence_at_submit"
            # Other dispatches could submit, fail or pause the lane while the lock was released;
            # re-check the lane gates on fresh events before submit.
            fresh, instant = ledger.read_events(), exec_local._resolve_now(now)
            lanes_doc, error = _policy_doc("lanes.json")
            if error or not route._valid_lanes_config(lanes_doc):
                return "invalid_lanes_config"
            fresh_lane = next((row for row in lanes_doc["lanes"] if row["id"] == consumed["lane"]), {})
            if route._lane_paused(fresh_lane, datetime.fromtimestamp(instant, timezone.utc)):
                return "lane_paused"
            if error := plane_status.dispatch_block(fresh, route_ev, instant, ledger.state_dir):
                return error
            total_cap, plane_caps, placement_caps, lane_caps, host_mapped, error = _load_inflight_cap_bundle()
            if error:
                return error
            if _inflight_cap_exceeded(
                fresh, lane_placement, total_cap, placement_caps, consumed["lane"], lane_caps,
                plane_caps=plane_caps, host_mapped_placements=host_mapped,
            ):
                return "workro_inflight_cap"
            if error := _vm_accept_egress(ctx, record, lane):
                return error
            if not ctx["scheduler"].heartbeat(node["id"], lease_seconds=budget + 30, now=now, fence=state["fence"]):
                return "stale_fence_at_submit"
            ledger.append(event("submit", state="submitted", status="submitted", sample_ref=task_id))
            submitted = True

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="workro-vm-accept-") as directory:
        directory = os.path.realpath(directory)
        try:
            archive = vm_adapter.prepare_vm_accept(directory, repo, sha, commands)
            task_id = vm_adapter.build_vm_task_id(node["id"], attempt=state["attempt"], fence=state["fence"])
            lease = vm_adapter.VMLeaseAdapter(env=dict(os.environ, PROVIDER_REPO=repo_path), env_allowlist=vm_adapter.KEYLESS_ENV_ALLOWLIST)
            lease._validated_entry()
            breaker = vm_adapter.VMPlaneBreaker(state_base=ledger.state_dir)
        except (ValueError, OSError) as exc:
            reason = str(exc) if str(exc) in {"invalid_vm_repo", "invalid_vm_sha", "invalid_verify_commands"} else "vm_entry_failed"
            return _refuse_dispatch(reason)
        if error := _vm_accept_egress(ctx, record, lane):
            return _refuse_dispatch(error)
        # An open VM plane breaker refuses before any claim or ledger row, so the refusal says
        # nothing about the lane and cannot start a lane trial cooldown. dry_run keeps the
        # breaker state untouched; run_vm_accept performs the authoritative check.
        try:
            breaker_ok = breaker.check(vm_adapter.VM_PLANE, now=int(exec_local._resolve_now(now)), dry_run=True).allow_routing
        except (ValueError, OSError):
            breaker_ok = False
        if not breaker_ok:
            return _refuse_dispatch(_VM_BREAKER_OPEN)
        key = slot_key(ledger.state_dir, ctx["task_id"], node["id"], state["attempt"], state["fence"])
        try:
            _dispatch_seat(seats, ledger, key, placement=lane_placement, lane=lane["id"],
                           kind="heavy", driver_slot=driver_slot)
        except (slots.SlotError, host_reservations.HostReservationError) as exc:
            return _refuse_dispatch_seat(exc)
        # Acquiring the lease invokes the provider before on_submit can recheck policy.
        if error := _vm_accept_egress(ctx, record, lane):
            return _refuse_dispatch(error)
        ledger.append(event("claim", state="write_ahead", status="write_ahead", reason="vm_acquire"))
        # Never hold the global ledger lock while a VM is acquired or provisioned.
        unlock()
        run, reason, released, detail = vm_adapter.run_vm_accept(
            lease, task_id, archive, budget, on_submit, image=image,
            breaker=breaker, now_fn=lambda: exec_local._resolve_now(now),
        )
    error = _vm_accept_error(detail)
    extra = {"error": error} if error else {}
    with ledger.exclusive_lock():
        snap = ctx["scheduler"]._replay_locked()
        current = snap["states"][node["id"]]
        same_claim = (current["attempt"], current["fence"]) == (state["attempt"], state["fence"])
        is_superseded = current.get("status") == "superseded"
        if not current["active"] or current["done"] or current["unknown_submitted"] or not same_claim:
            if submitted:
                return _refuse_dispatch("stale_fence_at_receipt")
            if reason in _VM_UNCONFIRMED_REASONS:
                if is_superseded and same_claim and not current["done"] and not current["unknown_submitted"]:
                    row = event("unknown_submitted", state="unknown_submitted", status="needs_you",
                                reason=_vm_accept_reason(reason, error), sample_ref=task_id)
                    ledger.append(row)
                    return _refuse_dispatch(reason, status="unknown_submitted", receipt=row, **extra)
                return _refuse_dispatch(reason)
            # No submit was written and no VM is left behind: resolve this attempt's write_ahead claim
            # so the newer claim is not blocked by prior_attempt_pending_submit.
            row = event("receipt", state="before_submit_point", status="submit_not_started", reason=_vm_receipt_reason(reason, error))
            ledger.append(row)
            return _refuse_dispatch(reason, status="before_submit_point", receipt=row, **extra)
        if submitted:
            bound = snap["active_submits"].get(node["id"])
            if not bound or _pick(bound, _SUBMIT_PROJECTION) != _pick(dict(identity, sample_ref=task_id), _SUBMIT_PROJECTION):
                return _refuse_dispatch("stale_fence_at_receipt")
        if reason in _VM_UNCONFIRMED_REASONS or (submitted and not released):
            unconfirmed_reason = reason if reason in _VM_UNCONFIRMED_REASONS else "vm_release_unconfirmed"
            row = event("unknown_submitted", state="unknown_submitted", status="needs_you",
                        reason=_vm_accept_reason(unconfirmed_reason, error), sample_ref=task_id)
            ledger.append(row)
            return _refuse_dispatch(unconfirmed_reason, status="unknown_submitted", receipt=row, **extra)
        if not submitted:
            row = event("receipt", state="before_submit_point", status="submit_not_started", reason=_vm_receipt_reason(reason, error))
            ledger.append(row)
            return _refuse_dispatch(reason, status="before_submit_point", receipt=row, **extra)
        if is_superseded:
            row = event(
                "receipt", state="superseded", status="superseded", reason="superseded",
                sample_ref=task_id, exit_code=1,
                usage={"duration_s": time.monotonic() - started},
            )
            ledger.append_terminal_receipt(row)
            return _refuse_dispatch("superseded", submitted=True, superseded=True, status="superseded", receipt=row)
        results = _verification_results(run, sha, len(commands))
        passed = bool(results) and all(result["exit_code"] == 0 for result in results)
        status = "completed" if passed else "failed"
        reason = "ok" if passed else "verify_failed" if results else reason
        if passed or results:
            extra = {}
        row = event("receipt", state=status, status=status, reason=_vm_accept_reason(reason, extra.get("error")), sample_ref=task_id,
                    exit_code=0 if passed else 1, verification_results=results,
                    usage={"duration_s": time.monotonic() - started})
        ledger.append_terminal_receipt(row)
    return (0 if passed else 1), {"dispatched": passed, "submitted": True, "status": status, "reason": reason,
                                 "dispatch_outcome": "dispatched" if passed else "dispatch_failed", "receipt": row, "route": consumed,
                                 **extra}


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


def drive_vm_accept(spec_entry, dag, batch, a, history, run_json):
    """Run the model-free operator commands for a task-spec node."""
    from . import cli

    index, _, spec = spec_entry
    rid = f"{batch}-{index}"
    exec_local._validate_identifier(rid, "run_id")
    cli_dl = getattr(a, "data_level", "normal")
    has_spec_dl = "data_level" in spec
    spec_dl = spec.get("data_level")
    if cli_dl not in policy.VALID_DATA_LEVELS or (has_spec_dl and spec_dl not in policy.VALID_DATA_LEVELS):
        raise ValueError(f"{rid}: vm_accept requires normal data_level")
    if (policy._stricter_data_level(cli_dl, spec_dl) if has_spec_dl else cli_dl) != "normal":
        raise ValueError(f"{rid}: vm_accept requires normal data_level")
    engine_pin.hold_run_lock(Path(history.state_dir, "runs", rid))
    events = history.read_events()
    if "sha" in spec:
        sha = vm_adapter.vm_accept_sha(spec["sha"])
    else:
        entries, deps = dag
        writer = deps[spec["id"].strip()][0]
        writer_node = f"{batch}-{entries[writer][0]}-impl"
        published = next((event for event in reversed(events) if event.get("type") == "pr_opened"
                          and event.get("status") == "opened" and event.get("node") == writer_node
                          and event.get("repo") == a.repo), {})
        sha = vm_adapter.vm_accept_sha(published.get("sha"))
    if not sha:
        raise ValueError(f"{rid}: implement dependency did not publish a commit")
    cfg_dir, sd = str(policy.resolve_config_dir(a.config_dir)), history.state_dir
    node = f"{rid}-vm-accept"
    base = [shutil.which("workro") or str(Path(__file__).resolve().parents[2] / "bin" / "workro"), "--state-dir", sd]
    status = [*base, "status"]
    engine_src = str(Path(__file__).resolve().parents[1])
    pythonpath = os.pathsep.join(p for p in (engine_src, os.environ.get("PYTHONPATH", "")) if p)
    env = dict(os.environ, WORKRO_CONFIG_DIR=cfg_dir, PYTHONPATH=pythonpath)
    handover = {"item_ref": node, "repo": a.repo, "acceptance": spec["verify"], "risk_tier": a.risk,
                "kind": "vm_accept", "data_level": "normal", "base_sha": sha}
    path = Path(sd, "runs", rid, f"{node}-handover.json")
    previous = next((event for event in events if event.get("node") == node and event["type"] == "handover"), None)
    if previous:
        recorded = cli._handover_record(previous, sd)
        if previous.get("repo") != a.repo or any(recorded.get(key) != handover[key] for key in ("base_sha", "acceptance", "data_level", "kind")):
            raise ValueError(f"{node} already has a different verification handover")
        _, receipt, bad = latest_node(events, node)
        if remote_writer_ok(receipt, bad): return True
        if any(event.get("node") == node and event["type"] in ("submit", "unknown_submitted") for event in events):
            raise ValueError(f"{node} has a prior VM submission")
    else:
        if accept._has_symlink_component(path.parent): raise ValueError(f"unsafe run directory for {node}")
        accept.write_json(path, dict(handover, handed_at=datetime.now(timezone.utc).isoformat()))
        run_json([*base, "intake-handover", str(path)], env, cfg_dir, f"intake-handover {node}", status)
    if not any(event.get("node") == node and event["type"] == "graph_accepted" for event in events):
        run_json([*base, "plan", node], env, cfg_dir, f"plan {node}", status)
    if not any(event.get("node") == node and event["type"] == "claim" for event in events):
        claim = run_json([*base, "next"], dict(env, WORKRO_NEXT_NODE=node), cfg_dir, f"next {node}", status)
        if claim.get("node") != node: raise ValueError(f"next did not claim {node}")
    raw_placement = spec.get("placement_constraint")
    placement = ["--placement", "vm_pro" if raw_placement is None else raw_placement]
    run_json([*base, "route", node, *placement], env, cfg_dir, f"route {node}", status, capacity_wait=a.timeout)
    run_json([*base, "dispatch", node, "--spec-file", str(path), *placement, "--timeout-s", str(a.timeout)],
             env, cfg_dir, f"dispatch {node}", status, capacity_wait=a.timeout)
    return True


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
