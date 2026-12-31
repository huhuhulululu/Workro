"""Inflight ledger replay, cap evaluation, and local/native-cloud policy checks for Workro dispatch."""

from __future__ import annotations

import sys
from typing import Any, Callable, Collection, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from . import (
    cursor_cloud,
    exec_local,
    exec_local_config,
    host_busy,
    host_reservations,
    orca_probe,
    policy,
    readings,
    remote_dispatch,
    route,
    scheduler as _scheduler,
)
from .ledger import Ledger
from .scheduler import _resolve_claimed_and_model, classify_bound_receipt, is_unconfirmed_writer_receipt

PLACEMENT_INFLIGHT_CAP_KEY = "max_inflight_dispatches_by_placement"
LANE_INFLIGHT_CAP_KEY = route.LANE_INFLIGHT_CAP_KEY
_NON_REPO_NODE_TYPES = frozenset({"diagnose", "host_accept", "replay"})
_DONE_BLANK: Dict[str, Any] = {
    "completed_family": None, "completed_model": None, "has_completed_model": False,
    "completed_raw_family": None, "completed_family_error": None,
    "completed_attempt": None, "completed_fence": None,
}
_ROUTE_BLANK: Dict[str, Any] = {"routed_family": None, "active_submit": None, **_DONE_BLANK}
_SUBMIT_PROJECTION = ("attempt", "fence", "sample_ref", "placement", "node_type")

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

_MISSING = object()
_ORIG_ATTRS: Dict[str, Any] = {}


def _dispatch_attr(name: str, default: Any = _MISSING) -> Any:
    """Resolve an attribute via workro.dispatch when patched there, preserving monkeypatch parity."""
    mod = sys.modules.get("workro.dispatch")
    if mod is None:
        if default is not _MISSING:
            return default
        from . import dispatch as mod
    val = getattr(mod, name, _MISSING)
    if val is _MISSING:
        if default is not _MISSING:
            return default
        raise AttributeError(f"workro.dispatch has no attribute {name!r}")
    if default is _MISSING:
        return val
    orig = _ORIG_ATTRS.get(name, _MISSING)
    if orig is _MISSING or val is not orig:
        return val
    return default


def _load_inflight_cap_bundle() -> Tuple[
    Optional[int],
    Optional[Dict[str, int]],
    Optional[Dict[str, int]],
    Optional[Dict[str, int]],
    Optional[FrozenSet[str]],
    Optional[str],
]:
    _route = _dispatch_attr("route", route)
    _readings = _dispatch_attr("readings", readings)
    limits_doc, cfg_err = _dispatch_attr("_policy_doc")("limits.json")
    if cfg_err is not None: return None, None, None, None, None, str(cfg_err)
    placement_caps, map_ok = _route._parse_inflight_cap_map(
        limits_doc, _dispatch_attr("PLACEMENT_INFLIGHT_CAP_KEY", PLACEMENT_INFLIGHT_CAP_KEY), min_val=1,
    )
    plane_caps, plane_error = _route._parse_plane_caps(limits_doc)
    if plane_error: return None, None, None, None, None, plane_error
    lane_caps, lane_ok = _route._parse_inflight_cap_map(
        limits_doc, _dispatch_attr("LANE_INFLIGHT_CAP_KEY", LANE_INFLIGHT_CAP_KEY), min_val=0,
    )
    total_cap, total_ok = _readings._extract_limit_number(limits_doc, ("max_inflight_dispatches",), sum(plane_caps.values()))
    if not total_ok or not map_ok or not lane_ok or placement_caps is None or lane_caps is None:
        return None, None, None, None, None, "invalid threshold in limits.json"
    host_mapped, host_err = _route._parse_host_mapped_placements(limits_doc)
    if host_err is not None or host_mapped is None:
        return None, None, None, None, None, host_err or "invalid threshold in limits.json"
    return total_cap, dict(plane_caps), dict(placement_caps), dict(lane_caps), host_mapped, None


def _load_all_inflight_caps() -> Tuple[Optional[int], Optional[Dict[str, int]], Optional[Dict[str, int]], Optional[str]]:
    total_cap, plane_caps, placement_caps, lane_caps, _, err = _dispatch_attr(
        "_load_inflight_cap_bundle", _load_inflight_cap_bundle,
    )()
    if err is not None or plane_caps is None or placement_caps is None: return None, None, None, err
    merged = dict(placement_caps)
    for key, cap in plane_caps.items(): merged[key] = min(merged[key], cap) if key in merged else cap
    return total_cap, merged, lane_caps, None


def _load_inflight_caps() -> Tuple[Optional[int], Optional[Dict[str, int]], Optional[str]]:
    total_cap, placement_caps, _, err = _dispatch_attr("_load_all_inflight_caps", _load_all_inflight_caps)()
    return total_cap, placement_caps, err


def _load_max_inflight_dispatches() -> Tuple[Optional[int], Optional[str]]:
    total_cap, _, err = _dispatch_attr("_load_inflight_caps", _load_inflight_caps)()
    return total_cap, err


def _releases_unknown_attempt(ev: Mapping[str, Any], unknown: Mapping[str, Any]) -> bool:
    dispatch_id = unknown.get("sample_ref")
    attempt, fence = ev.get("attempt"), ev.get("fence")
    return (
        ev.get("type") == "release" and ev.get("status") == "attempt_failed"
        and _dispatch_attr("_strip_token")(dispatch_id) is not None and ev.get("sample_ref") == dispatch_id
        and attempt is not None and attempt == unknown.get("attempt", attempt)
        and fence is not None and fence == unknown.get("fence")
        and ev.get("graph") == unknown.get("graph", ev.get("graph"))
    )


def replay_ledger_nodes(events: Sequence[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Ledger node replay shared by status and writer-receipt lookup."""
    _hr = _dispatch_attr("host_reservations", host_reservations)
    _exec_local = _dispatch_attr("exec_local", exec_local)
    _route = _dispatch_attr("route", route)
    _route_blank = _dispatch_attr("_ROUTE_BLANK", _ROUTE_BLANK)
    _done_blank = _dispatch_attr("_DONE_BLANK", _DONE_BLANK)
    _submit_projection = _dispatch_attr("_SUBMIT_PROJECTION", _SUBMIT_PROJECTION)
    _releases_unknown = _dispatch_attr("_releases_unknown_attempt", _releases_unknown_attempt)
    _open_submit = _dispatch_attr("_is_open_submit")
    _pick_fn = _dispatch_attr("_pick")
    _resolve_claimed = _dispatch_attr("_resolve_claimed_and_model", _resolve_claimed_and_model)
    _classify_receipt = _dispatch_attr("classify_bound_receipt", classify_bound_receipt)

    nodes: Dict[str, Dict[str, Any]] = {}
    unknown_attempts: Dict[str, Mapping[str, Any]] = {}
    for _, ev in _hr.replay_activity(events):
        node_id = ev.get("node")
        if not isinstance(node_id, str) or not node_id: continue
        st = nodes.setdefault(node_id, {
            "state": "idle", "lease_holder": None, "lease_until": None, "fence": 0,
            "unknown_submitted": False, "attempt": None, **_route_blank,
        })
        etype = ev.get("type")
        if etype == "unknown_submitted":
            unknown_attempts[node_id] = ev
            st.update({"state": "unknown_submitted", "unknown_submitted": True, **_route_blank})
            continue
        if st["unknown_submitted"]:
            if _releases_unknown(ev, unknown_attempts[node_id]):
                del unknown_attempts[node_id]
                st.update(state="released", unknown_submitted=False, lease_holder=None, lease_until=None)
            continue
        if etype == "claim":
            write_ahead = ev.get("status") == "write_ahead" or ev.get("state") == "write_ahead"
            holder = ev.get("agent", (st["lease_holder"] or node_id) if write_ahead else node_id)
            st.update({"state": "claimed", "lease_holder": holder, "fence": ev.get("fence", st["fence"])})
            if not write_ahead:
                st["lease_until"] = ev.get("lease_until")
                if _exec_local._is_strict_int(ev.get("attempt")): st["attempt"] = ev["attempt"]
                if ev.get("status") != "heartbeat": st["routed_family"] = st["active_submit"] = None
        elif etype == "route" and st["active_submit"] is None and (not st["fence"] or ev.get("fence") is None or ev.get("fence") == st["fence"]) and (st["attempt"] is None or ev.get("attempt") is None or ev.get("attempt") == st["attempt"]) and _route._valid_family(ev.get("family")):
            st["routed_family"] = ev["family"]
        elif _open_submit(ev, etype) and (not st["fence"] or ev.get("fence") == st["fence"]) and (st["attempt"] is None or ev.get("attempt") == st["attempt"]):
            has_model, raw_family, family_err = "model" in ev, ev.get("family"), None
            if has_model:
                resolved, family_err = _resolve_claimed(raw_family, ev.get("model"))
                sub_family = resolved if family_err is None and _route._valid_family(resolved) else None
            else: sub_family = raw_family if _route._valid_family(raw_family) else None
            routed = st["routed_family"]
            active = {
                **_pick_fn(ev, _submit_projection), "raw_family": raw_family, "family_error": family_err,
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
            verdict = _classify_receipt(ev, sub)
            if verdict is None: continue
            receipt_state = "superseded" if ev.get("status") == "superseded" and verdict != "done" else verdict
            st.update({"state": receipt_state, "lease_holder": None, "lease_until": None, "active_submit": None})
            if verdict != "done": continue
            has_model = sub is not None and "model" in sub
            err = None if sub is None else sub.get("family_error")
            family = None if sub is None else sub.get("family")
            valid = _route._valid_family(family)
            keep = valid or err is not None
            got = (lambda key: None if sub is None else sub.get(key))
            st.update({**_done_blank, "has_completed_model": has_model, "completed_model": sub["model"] if has_model else None, "completed_raw_family": got("raw_family"), "completed_family_error": err, "completed_family": family if valid else None, "completed_attempt": got("attempt") if keep else None, "completed_fence": got("fence") if keep else None})
        elif etype == "reject" and not (ev.get("fence") is not None and st["fence"] and ev.get("fence") != st["fence"]): st.update({"state": "rejected", "lease_holder": None, "lease_until": None, **_route_blank})
    return nodes


def failed_lanes(events, node_id, attempt, *, fence=None):
    _cursor_cloud = _dispatch_attr("cursor_cloud", cursor_cloud)
    _not_lane_failure = _dispatch_attr("_NOT_LANE_FAILURE_REASONS", _NOT_LANE_FAILURE_REASONS)
    _classify_receipt = _dispatch_attr("classify_bound_receipt", classify_bound_receipt)
    _is_unconfirmed = _dispatch_attr("is_unconfirmed_writer_receipt", is_unconfirmed_writer_receipt)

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
            if _cursor_cloud.is_rate_limit_receipt(event): continue
            if (number, event.get("fence")) in superseded: continue
            submit = submits.get(number)
            if (event.get("state") == "before_submit_point" and submit is None
                    and event.get("reason") not in _not_lane_failure) or (
                submit and event.get("fence") == submit.get("fence") and (
                    _classify_receipt(event, submit) in ("failed", "needs_human")
                    or _is_unconfirmed(event, submit) and event.get("sample_ref") == submit.get("sample_ref")
                )
            ):
                lane = event.get("lane") or (submit or {}).get("lane") or routes.get(number)
                if lane: failed.add(lane)
    return failed


def unresolved_write_ahead(events, node_id):
    _open_submit = _dispatch_attr("_is_open_submit")
    pending = set()
    for event in events:
        if event.get("node") != node_id: continue
        key = (event.get("attempt"), event.get("fence"), event.get("placement"))
        if event.get("type") == "claim" and "write_ahead" in (event.get("status"), event.get("state")): pending.add(key)
        elif _open_submit(event): pending.discard(key)
        elif event.get("type") == "receipt" and event.get("state") == "before_submit_point" and event.get("status") == "submit_not_started": pending.discard(key)
    return bool(pending)


def _normalize_event_placement(raw: Any) -> Optional[str]:
    val = _dispatch_attr("_strip_token")(raw)
    _exec_local = _dispatch_attr("exec_local", exec_local)
    return None if val is None else ("local" if (val == "local" or val in _exec_local.LOCAL_LANES) else val)


def completed_local_cleanup(events: Sequence[Mapping[str, Any]], ctx: Mapping[str, Any]) -> Optional[host_reservations.CompletedCleanup]:
    """Find the current completion's cleanup and resolve placement at submit time."""
    _rfind_fn = _dispatch_attr("_rfind")
    _hr = _dispatch_attr("host_reservations", host_reservations)
    _bound_ids_fn = _dispatch_attr("_bound_ids")
    _exec_local = _dispatch_attr("exec_local", exec_local)
    _rd = _dispatch_attr("remote_dispatch", remote_dispatch)
    _norm_pl = _dispatch_attr("_normalize_event_placement", _normalize_event_placement)

    state, node = ctx["state"], ctx["node"]["id"]
    unknown_index = _rfind_fn(events, lambda ev: ev.get("node") == node and ev.get("type") == "unknown_submitted")
    if unknown_index < 0:
        return None
    cleanup = _hr.completed_worker_cleanups(events).get(unknown_index)
    if cleanup is None or cleanup.receipt != ctx["completed_receipt"]:
        return None
    submit = events[cleanup.submit_index]
    if (not _bound_ids_fn(submit, node, state["attempt"], state["fence"]) or submit.get("graph") != ctx["task_id"]
            or not _exec_local._is_valid_dispatch_id(submit.get("sample_ref"))
            or _rd.orca_remote.is_orca_submit_event(submit)):
        return None
    placement = submit.get("placement")
    if (not _exec_local._is_canonical_str(placement) or placement in _exec_local._KNOWN_REMOTE_PLACEMENTS
            or placement == _exec_local.LANE_NON_REPO or submit.get("lane") == _exec_local.LANE_NON_REPO
            or submit.get("node_type", ctx["node"]["type"]) not in ("implement", "review")):
        return None
    route_event = next((
        ev for ev in reversed(events[:cleanup.submit_index])
        if ev.get("type") == "route" and ev.get("node") == node and ev.get("fence") in (None, state["fence"])
    ), None)
    if route_event and (route_event.get("placement") != "local" or route_event.get("lane") == _exec_local.LANE_NON_REPO):
        return None
    # Local workers record their lane id in placement, including operator-defined lanes.
    if _norm_pl(placement) != "local" and not (
        route_event and route_event.get("lane") == placement and route_event.get("graph", ctx["task_id"]) == ctx["task_id"]
        and _bound_ids_fn(route_event, node, state["attempt"], state["fence"])
    ):
        return None
    return cleanup


def _resolve_inflight_entries(
    events: Sequence[Mapping[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, Tuple[Optional[str], Optional[str]]]]:
    _elc = _dispatch_attr("exec_local_config", exec_local_config)
    _hr = _dispatch_attr("host_reservations", host_reservations)
    _strip = _dispatch_attr("_strip_token")
    _norm_pl = _dispatch_attr("_normalize_event_placement", _normalize_event_placement)
    _releases_unknown = _dispatch_attr("_releases_unknown_attempt", _releases_unknown_attempt)
    _open_submit = _dispatch_attr("_is_open_submit")
    _pick_fn = _dispatch_attr("_pick")
    _classify_receipt = _dispatch_attr("classify_bound_receipt", classify_bound_receipt)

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
        if not _elc._matches_pending_lane_and_agent(
            ev, pending, is_receipt=is_receipt, allow_override_omit=allow_override_omit,
        ):
            return False
        if (
            sub.get("submitted_lane") is None
            and ev.get("lane") is not None
            and sub.get("resolved_lane") is not None
            and _strip(ev.get("lane")) != sub["resolved_lane"]
        ):
            return False
        return True

    for _, ev in _hr.replay_activity(events):
        node = ev.get("node")
        if not isinstance(node, str) or not node: continue
        etype, fence = ev.get("type"), ev.get("fence")
        if etype == "route":
            rpl, rlane = _norm_pl(ev.get("placement")), _strip(ev.get("lane"))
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
                matched_pl or rpl or _norm_pl(ev.get("placement")) or prev_pl,
                matched_lane or rlane or _strip(ev.get("lane")) or _strip(ev.get("placement")) or prev_lane,
                ev,
            )
            continue
        if etype == "release" and node in unknown_nodes and _releases_unknown(ev, unknown_nodes[node][2]):
            del unknown_nodes[node]
            continue
        if _open_submit(ev, etype):
            rpl, rlane = _route_info(node, fence)
            inflight.append({
                "node": node, **_pick_fn(ev, ("attempt",)), "fence": fence, **_pick_fn(ev, ("sample_ref", "placement", "node_type")),
                "submitted_lane": _strip(ev.get("lane")),
                "submitted_placement": ev.get("placement"),
                "submitted_agent": ev.get("agent"),
                "submitted_family": ev.get("family"),
                "resolved_placement": rpl or _norm_pl(ev.get("placement")),
                "resolved_lane": rlane or _strip(ev.get("lane")) or _strip(ev.get("placement")),
                "failed_receipt_seen": False, "worker_release_seen": False,
            })
            continue
        if etype == "receipt":
            for idx, sub in _bound(node, ev):
                if _classify_receipt(ev, sub) is not None:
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
    inflight, unknown_nodes = _dispatch_attr("_resolve_inflight_entries", _resolve_inflight_entries)(events)
    counts: Dict[str, int] = {}
    lanes: Dict[str, int] = {}
    for pl, ln in [(sub["resolved_placement"], sub["resolved_lane"]) for sub in inflight] + list(unknown_nodes.values()):
        if pl is not None: counts[pl] = counts.get(pl, 0) + 1
        if ln is not None: lanes[ln] = lanes.get(ln, 0) + 1
    return len(inflight) + len(unknown_nodes), counts, lanes


def count_inflight_dispatches_by_placement(events: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    return _dispatch_attr("_inflight_totals", _inflight_totals)(events)[1]


def count_inflight_dispatches_by_lane(events: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    return _dispatch_attr("_inflight_totals", _inflight_totals)(events)[2]


def count_inflight_dispatches_by_plane(events: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    """Fold placement inflight counts into route plane buckets (cloud, remote, vm, local)."""
    _route = _dispatch_attr("route", route)
    _by_placement = _dispatch_attr("count_inflight_dispatches_by_placement", count_inflight_dispatches_by_placement)
    totals: Dict[str, int] = {}
    for placement, count in _by_placement(events).items():
        plane = _route._plane_of(placement)
        totals[plane] = totals.get(plane, 0) + count
    return totals


def count_inflight_dispatches(
    events: Sequence[Mapping[str, Any]],
    placement: Optional[str] = None,
) -> int:
    """Count submitted dispatches not yet freed by a terminal receipt or worker_release."""
    total, counts, _ = _dispatch_attr("_inflight_totals", _inflight_totals)(events)
    if placement is None: return total
    target = _dispatch_attr("_normalize_event_placement", _normalize_event_placement)(placement)
    return 0 if target is None else counts.get(target, 0)


def _inflight_cap_exceeded(
    events: Sequence[Mapping[str, Any]], placement: str, total_cap: int, placement_caps: Mapping[str, int],
    lane: Optional[str] = None, lane_caps: Optional[Mapping[str, int]] = None,
    *, plane_caps: Optional[Mapping[str, int]] = None, host_mapped_placements: Optional[Collection[str]] = None,
) -> bool:
    _readings = _dispatch_attr("readings", readings)
    _route = _dispatch_attr("route", route)
    _norm_pl = _dispatch_attr("_normalize_event_placement", _normalize_event_placement)
    inflight, unknown_nodes = _dispatch_attr("_resolve_inflight_entries", _resolve_inflight_entries)(events)
    entries = [(sub["resolved_placement"], sub["resolved_lane"]) for sub in inflight] + list(unknown_nodes.values())
    counts: Dict[str, int] = {}
    lane_counts: Dict[str, int] = {}
    eff_plane_caps = placement_caps if plane_caps is None else plane_caps
    eff_host_mapped = (
        frozenset(_readings.DEFAULT_PLACEMENT_EXEC_HOST)
        if host_mapped_placements is None
        else frozenset(host_mapped_placements)
    )
    uncapped_cloud_inflight = 0
    for pl, ln in entries:
        if pl is not None: counts[pl] = counts.get(pl, 0) + 1
        if ln is not None: lane_counts[ln] = lane_counts.get(ln, 0) + 1
        if _route._is_uncapped_pure_vendor_cloud(
            pl, eff_plane_caps, host_mapped_placements=eff_host_mapped,
            placement_caps=placement_caps, lane=ln, lane_caps=lane_caps,
        ):
            uncapped_cloud_inflight += 1
    capped_total = len(entries) - uncapped_cloud_inflight
    target = _norm_pl(placement)
    target_uncapped_cloud = _route._is_uncapped_pure_vendor_cloud(
        target, eff_plane_caps, host_mapped_placements=eff_host_mapped,
        placement_caps=placement_caps, lane=lane, lane_caps=lane_caps,
    )
    if not target_uncapped_cloud and capped_total >= total_cap: return True
    if target is not None:
        pl_cap = placement_caps.get(placement)
        if pl_cap is None and target != placement: pl_cap = placement_caps.get(target)
        if pl_cap is not None and counts.get(target, 0) >= pl_cap: return True
        # Plane caps (incl. plane_caps.remote) only fold placements on the target's own plane.
        plane = _route._plane_of(target)
        if plane:
            folded = sum(n for pl, n in counts.items() if _route._plane_of(pl) == plane and type(n) is int and n > 0)
            plane_cap = eff_plane_caps.get(plane)
            # A placement cap named like a plane tightens a configured plane cap; it never creates one.
            if type(plane_cap) is int and folded >= min(plane_cap, placement_caps.get(plane, plane_cap)): return True
    if lane is not None and lane_caps is not None and lane_caps.get(lane) is not None and lane_counts.get(lane, 0) >= lane_caps[lane]: return True
    return False


def _load_dispatch_native_cloud_local_ban() -> Tuple[Optional[Dict[str, FrozenSet[str]]], Optional[str]]:
    _policy = _dispatch_attr("policy", policy)
    _route = _dispatch_attr("route", route)
    routing, cfg_err = _dispatch_attr("_policy_doc")("routing.json")
    if cfg_err is not None:
        if isinstance(cfg_err, _policy.ConfigFileError) and cfg_err.kind == "missing":
            return dict(_route.DEFAULT_NATIVE_CLOUD_LOCAL_BAN), None
        return None, "invalid_config"
    ban_map, ban_err = _route.parse_native_cloud_local_ban(routing, default_when_missing=True)
    if ban_err is not None:
        return None, ban_err
    return ban_map, None


def _local_launch_configs(lane):
    """Read both identities even when the dispatch no longer matches its lane."""
    _exec_local = _dispatch_attr("exec_local", exec_local)
    lane_cfg = local_cfg = error = None
    try:
        lane_cfg = _exec_local.load_lanes_config().get(lane)
    except _exec_local.ExecLocalError as exc:
        error = exc.code
    try:
        local_cfg = _exec_local.load_local_exec_config()
    except _exec_local.ExecLocalError as exc:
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
    _non_repo = _dispatch_attr("_NON_REPO_NODE_TYPES", _NON_REPO_NODE_TYPES)
    _exec_local = _dispatch_attr("exec_local", exec_local)
    _orca_probe = _dispatch_attr("orca_probe", orca_probe)
    if node_type in _non_repo:
        agents = (declared_agent, lane_cfg.agent, lane_cfg.orca_agent)
        identity = (lane_cfg.lane_id, lane_cfg.agent, lane_cfg.orca_agent, local_cfg.non_repo_entry)
        return identity, agents, None
    if validated is not None:
        try:
            orca_agent = _exec_local._resolve_orca_agent(validated, lane_cfg, local_cfg)
        except _exec_local.ExecLocalError as exc:
            return None, (declared_agent, lane_cfg.agent, lane_cfg.orca_agent), exc.code
    else:
        orca_agent = lane_cfg.orca_agent
        if orca_agent is None:
            orca_agent = local_cfg.agents.get(declared_agent)
        if orca_agent is None and _orca_probe.is_valid_orca_agent(declared_agent):
            orca_agent = declared_agent
        if not _orca_probe.is_valid_orca_agent(orca_agent):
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

    _sched = _dispatch_attr("_scheduler", _scheduler)
    _route = _dispatch_attr("route", route)
    _non_repo = _dispatch_attr("_NON_REPO_NODE_TYPES", _NON_REPO_NODE_TYPES)
    _load_ban = _dispatch_attr("_load_dispatch_native_cloud_local_ban", _load_dispatch_native_cloud_local_ban)
    _resolve_id = _dispatch_attr("_resolve_local_launch_identity", _resolve_local_launch_identity)

    ban_map, ban_err = _load_ban()
    if ban_err is not None or ban_map is None:
        return None, ban_err or "invalid_config"
    if not has_resolved_data_level:
        try:
            cur_record = handover_record_loader(cur["handover"], ledger.state_dir)
        except (OSError, ValueError, KeyError, TypeError, _sched.GraphError):
            cur_record = None
            dl_err = "malformed_handover_record"
            merged_policy = None
        else:
            _, dl_err, merged_policy = cli.resolve_node_effective_data_level(
                cur["node"], cur_record, cur["handover"], None, cur["events"],
                ledger.state_dir, cur["scheduler"].nodes,
            )
    cur_node = cur["node"]
    wk_err, node_work_kinds = _route._validate_work_kinds(cur_node)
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
        identity, resolved_agents, id_err = _resolve_id(
            node_type, declared_agent, lane_cfg, local_cfg, validated=validated,
        )
        agents_to_check.extend(resolved_agents)
    else:
        if lane_cfg is not None:
            agents_to_check.extend((lane_cfg.agent, lane_cfg.orca_agent))
        if local_cfg is not None and node_type not in _non_repo:
            agents_to_check.append(local_cfg.agents.get(declared_agent))
    if expected_identity is not None:
        agents_to_check.extend((expected_identity[1], expected_identity[2]))
        if node_type not in _non_repo and len(expected_identity) >= 4:
            agents_to_check.append(expected_identity[3])
    for agent_candidate in agents_to_check:
        if agent_candidate is not None and _route.native_cloud_local_ban_applies(
            ban_map,
            placement="local",
            node_type=node_type,
            declared_agent=agent_candidate,
            verified_local_only=verified_local_only,
            trusted_host_verify=trusted_host_verify,
        ):
            return None, _route.NATIVE_CLOUD_LOCAL_BAN_REASON
    if id_err is not None:
        return None, id_err
    if expected_identity is not None and identity != expected_identity:
        return None, "launch_identity_changed"
    return identity, None


_ORIG_ATTRS.update(globals())
