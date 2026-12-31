"""Batch preparation, post-failure re-routing, and VM accept execution/driving for Workro dispatch."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from . import (
    accept,
    dispatch_inflight as _dispatch_inflight,
    engine_pin,
    exec_local,
    host_reservations,
    ledger as _ledger,
    policy,
    readings,
    remote_dispatch,
    route,
    scheduler as _scheduler,
    slots,
    vm_adapter,
)
from .slot_hold import Attempt, slot_key
from .types import blocked

_LANE_EXCLUSION_REASONS = (
    "no_legal_candidate", "data_level_local_only", "two_reviewer_families_unavailable",
)
_SEAT_CAP_REASONS = ("lane_inflight_cap", "plane_inflight_cap")
# Refusals a driver polls while a cap exclusion is present.
_CAP_WAIT_REASONS = ("no_legal_candidate", "backpressure")

_VM_ACCEPT_ERROR_LIMIT = 200
_VM_UNCONFIRMED_REASONS = ("vm_acquire_unconfirmed", "vm_release_unconfirmed")
_VM_ACCEPT_PLACEMENTS = frozenset({"vm_pro", "vm_free"})
_VM_BREAKER_OPEN = "vm_plane_breaker_open"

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


def _held_ledger_dir(events: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """Find the state directory of the ledger that the route command read ``events`` from under its lock.

    The route command does not pass its ledger, so look where its command line and defaults point. Only a
    ledger that holds exactly these events is accepted.
    """
    from . import cli

    _sys = _dispatch_attr("sys", sys)
    _mod_ledger = _dispatch_attr("_ledger", _ledger)
    _hr = _dispatch_attr("host_reservations", host_reservations)

    option, argv = "--state-dir", _sys.argv[1:]
    named = [value for flag, value in zip(argv, argv[1:]) if flag == option]
    named += [arg[len(option) + 1:] for arg in argv if arg.startswith(option + "=")]
    for raw in (*named, cli._state_dir()):
        if not raw: continue
        try:
            state_dir = _mod_ledger.resolve_state_dir(raw)
            if _hr._read_ledger_events_readonly(state_dir) == list(events): return state_dir
        except (_mod_ledger.LedgerError, _hr.HostReservationError): continue
    return None


def _record_cap_wait(events: Sequence[Mapping[str, Any]], state_dir: Optional[str], node_id: str, attempt: int, fence: int, reason: str) -> None:
    """Append one line when a claim starts to wait for a full seat. The caller holds the ledger lock."""
    _latest_claim = _dispatch_attr("latest_scheduler_claim_index")
    if state_dir is None or _latest_claim(events, node_id, fence) < 0: return
    _seat_cap_reasons = _dispatch_attr("_SEAT_CAP_REASONS", _SEAT_CAP_REASONS)
    _rfind_fn = _dispatch_attr("_rfind")
    _bound_ids_fn = _dispatch_attr("_bound_ids")
    _mod_ledger = _dispatch_attr("_ledger", _ledger)
    _datetime = _dispatch_attr("datetime", datetime)
    _timezone = _dispatch_attr("timezone", timezone)
    _os = _dispatch_attr("os", os)
    _json = _dispatch_attr("json", json)

    waiting = lambda ev: ev.get("type") == "supervisor_message" and ev.get("status") == "waiting" and ev.get("reason") in _seat_cap_reasons
    last = _rfind_fn(events, lambda ev: _bound_ids_fn(ev, node_id, attempt, fence) and (ev.get("type") == "route" or waiting(ev)))
    if last >= 0 and waiting(events[last]): return
    event = _mod_ledger.validate_event({
        "type": "supervisor_message", "node": node_id, "attempt": attempt, "fence": fence,
        "status": "waiting", "reason": reason, "timestamp": _datetime.now(_timezone.utc).timestamp(),
    })
    # Ledger.append would take the flock through a second file description and block on this process.
    with open(_os.path.join(state_dir, "ledger.jsonl"), "a", encoding="utf-8") as out:
        out.write(_json.dumps(event, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n")
        out.flush()
        _os.fsync(out.fileno())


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
    _slots = _dispatch_attr("slots", slots)
    try: refused = _slots.probe(key, lanes, kind=kind, caps=caps)
    except OSError as exc: raise _slots.SlotError(f"cannot read seats: {exc}", code="seats_unreadable") from exc
    return {
        lane: "plane_inflight_cap" if exc.cap_kind == "plane" and exc.cap_target != "local" else "lane_inflight_cap"
        for lane, exc in refused.items()
    }


def _load_arguments() -> Dict[str, Dict[str, int]]:
    """Return the router arguments for the load of all runs, or none without a load.

    The load only orders candidates, so an unreadable one leaves the counts of this run.
    The probe of the seats is what refuses a route over unreadable seats.
    """
    _slots = _dispatch_attr("slots", slots)
    try: by_lane, by_plane = _slots.inflight_loads()
    except (_slots.SlotError, OSError): return {}
    return {"load_by_lane": by_lane, "load_by_plane": by_plane} if by_lane or by_plane else {}


def _present_full_lanes(config, lanes, full, by_lane, by_plane):
    """Return a config and counts for one router call whose cap comparisons exclude the full lanes."""
    _route = _dispatch_attr("route", route)
    lane_cap_key = _dispatch_attr("LANE_INFLIGHT_CAP_KEY", _dispatch_inflight.LANE_INFLIGHT_CAP_KEY)
    limits = config.get("limits")
    lane_caps, lanes_ok = _route._parse_inflight_cap_map(limits, lane_cap_key, min_val=0)
    plane_caps, plane_error = _route._parse_plane_caps(limits)
    if not full or not lanes_ok or plane_error: return config, by_lane, by_plane
    lane_caps, by_lane, by_plane = dict(lane_caps), dict(by_lane), dict(by_plane)
    # A plane count excludes every lane of the plane, so use it only if no lane there can still be dispatched.
    open_planes = {_route._plane_of(placement) for lane, placement in lanes.items() if lane not in full}
    for lane, reason in full.items():
        plane = _route._plane_of(lanes[lane])
        if reason == "plane_inflight_cap" and plane not in open_planes and plane in plane_caps:
            by_plane[plane] = max(by_plane.get(plane, 0), plane_caps[plane])
        elif not any(ch.isspace() for ch in lane):  # The router reads any other lane ID as an invalid cap map.
            by_lane[lane] = max(by_lane.get(lane, 0), lane_caps.setdefault(lane, 1))
    return {**config, "limits": {**limits, lane_cap_key: {"value": lane_caps}}}, by_lane, by_plane


def _name_full_lanes(result: Mapping[str, Any], full: Mapping[str, str], failed) -> Dict[str, Any]:
    """Name exclusions without replacing a prior dispatch failure or a cap with a quota hold."""
    _seat_cap_reasons = _dispatch_attr("_SEAT_CAP_REASONS", _SEAT_CAP_REASONS)
    # A candidate is a lane or lane/model, and lane IDs can themselves contain slashes.
    lanes = sorted(full.keys() | failed, key=len, reverse=True)

    def named(row):
        cand = row.get("cand")
        if row.get("reason") not in (*_seat_cap_reasons, "previous_attempt_failed") or not isinstance(cand, str): return row
        lane = next((lane for lane in lanes if cand == lane or cand.startswith(lane + "/")), None)
        if lane is None or lane in failed: return row
        if row["reason"] in _seat_cap_reasons and full[lane] not in _seat_cap_reasons: return row
        return {**row, "reason": full[lane]}

    return {**result, "excluded": [named(row) for row in result.get("excluded") or ()]}


def _writer_cap_is_zero(lane: str, placement: Optional[str], caps: slots.SlotCaps) -> bool:
    """True when any cap that applies to a writer on ``lane`` is 0, so the seat can never clear."""
    if placement is None:
        return True
    _route = _dispatch_attr("route", route)
    _slots = _dispatch_attr("slots", slots)
    plane = _route._plane_of(placement)
    if (caps.total == 0 or caps.plane.get(plane) == 0
            or caps.placement.get(placement) == 0 or caps.lane.get(lane) == 0):
        return True
    label = _slots.host_of(caps, placement)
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
    _accept = _dispatch_attr("accept", accept)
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
            if not _accept.is_unsubmitted_backpressure(events, ev, node=node_id, attempt=attempt, fence=fence):
                return True
    return False


def _mark_legal_with_free_seat(result: Mapping[str, Any], lane: str, model: Any) -> Dict[str, Any]:
    """Add ``legal_with_free_seat: True`` to the cap rows of ``lane`` or ``lane/model``."""
    _seat_cap_reasons = _dispatch_attr("_SEAT_CAP_REASONS", _SEAT_CAP_REASONS)
    targets = {lane}
    if isinstance(model, str) and model:
        targets.add(f"{lane}/{model}")
    rows = [
        {**row, "legal_with_free_seat": True}
        if isinstance(row, Mapping) and row.get("reason") in _seat_cap_reasons and row.get("cand") in targets
        else row
        for row in result.get("excluded") or ()
    ]
    return {**result, "excluded": rows}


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
    _failed_lanes = _dispatch_attr("failed_lanes", _dispatch_inflight.failed_lanes)
    _by_lane_fn = _dispatch_attr("count_inflight_dispatches_by_lane", _dispatch_inflight.count_inflight_dispatches_by_lane)
    _by_plane_fn = _dispatch_attr("count_inflight_dispatches_by_plane", _dispatch_inflight.count_inflight_dispatches_by_plane)
    _rd = _dispatch_attr("remote_dispatch", remote_dispatch)
    _slots = _dispatch_attr("slots", slots)
    _blocked = _dispatch_attr("blocked", blocked)
    _load_args = _dispatch_attr("_load_arguments", _load_arguments)
    _held_dir = _dispatch_attr("_held_ledger_dir", _held_ledger_dir)
    _latest_claim = _dispatch_attr("latest_scheduler_claim_index")
    _Attempt = _dispatch_attr("Attempt", Attempt)
    _slot_key = _dispatch_attr("slot_key", slot_key)
    _live_lanes_fn = _dispatch_attr("_live_lanes", _live_lanes)
    _present_full = _dispatch_attr("_present_full_lanes", _present_full_lanes)
    _full_reasons = _dispatch_attr("_full_lane_reasons", _full_lane_reasons)
    _seat_cap_reasons = _dispatch_attr("_SEAT_CAP_REASONS", _SEAT_CAP_REASONS)
    _claim_blocked = _dispatch_attr("_claim_blocked_before_submit", _claim_blocked_before_submit)
    _writer_zero = _dispatch_attr("_writer_cap_is_zero", _writer_cap_is_zero)
    _name_full = _dispatch_attr("_name_full_lanes", _name_full_lanes)
    _route = _dispatch_attr("route", route)
    _lane_exclusion = _dispatch_attr("_LANE_EXCLUSION_REASONS", _LANE_EXCLUSION_REASONS)
    _mark_free_seat = _dispatch_attr("_mark_legal_with_free_seat", _mark_legal_with_free_seat)
    _cap_wait_reasons = _dispatch_attr("_CAP_WAIT_REASONS", _CAP_WAIT_REASONS)
    _record_wait = _dispatch_attr("_record_cap_wait", _record_cap_wait)

    target_id = node_id if isinstance(node_id, str) and node_id else node.get("id")
    excluded = _failed_lanes(events, target_id, attempt, fence=fence) if isinstance(target_id, str) and target_id else set()
    extra: Dict[str, Any] = {"placement_constraint": placement_constraint} if placement_constraint is not None else {}
    if trusted_local_only is not None:
        extra["trusted_local_only"] = trusted_local_only
    by_lane, by_plane = _by_lane_fn(events), _by_plane_fn(events)
    full: Dict[str, str] = {}
    refused_again: set[str] = set()
    now_dt = _rd.parse_quota_time(now)
    quota_lanes = set() if now_dt is None else set(_rd.read_quota_holds(None, now_dt.timestamp()))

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
        caps = _slots.load_caps()
    except _slots.SlotError as exc:
        # The router and dispatch already name invalid limits.
        caps = None
        if exc.code == "config_dir_invalid": return _blocked("seats_unreadable", task_id=target_id)
    extra.update(_load_args())
    state_dir = _held_dir(events)
    free_seat_proof: Optional[Tuple[str, Any]] = None
    if caps is None:
        result = ask(config, by_lane, by_plane, required_reviewer_families)
    else:
        claim_idx = _latest_claim(events, target_id, fence)
        held = (_Attempt.from_event(target_id, events[claim_idx]) if claim_idx >= 0 else None) or _Attempt(str(target_id), str(target_id), attempt, fence)
        key = _slot_key(state_dir or "", held.task, held.node, held.number, held.fence)
        kind = "light" if node.get("type") == "review" else "heavy"
        lanes = _live_lanes_fn(config)

        def ask_free(required):
            """Ask until the router names a lane with a free seat, or none."""
            while True:
                answer = ask(*_present_full(config, lanes, full, by_lane, by_plane), required)
                lane, placement = answer.get("lane_id"), answer.get("placement")
                if not placement or not isinstance(lane, str): return answer
                now_full = _full_reasons(key, {lane: placement}, kind, caps)
                if not now_full: return answer
                if lane in refused_again:
                    rows = [*(answer.get("excluded") or ()), {"cand": lane, "reason": now_full[lane]}]
                    return _blocked("no_legal_candidate", rows, answer.get("readings_at"), answer.get("task_id"))
                lanes.setdefault(lane, placement)
                full.update(now_full)
                refused_again.add(lane)

        try:
            full.update(_full_reasons(key, lanes, kind, caps))
            result = ask_free(required_reviewer_families)
            if full and not result.get("placement"):
                refused_again.clear()
                without_shared_caps = ask(config, by_lane, by_plane, required_reviewer_families)
                if without_shared_caps.get("placement"):
                    if result.get("reason") == "two_reviewer_families_unavailable":
                        # Both families are legal. Seat this reviewer in a free family if possible.
                        result = ask_free(1)
                    lane = without_shared_caps.get("lane_id")
                    if not result.get("placement") and isinstance(lane, str) and lane in full:
                        rows = list(result.get("excluded") or ())
                        # The router can omit the cap row when its last-resort retry fails.
                        if not any(row.get("reason") in (*_seat_cap_reasons, "previous_attempt_failed")
                                   and str(row.get("cand", "")).split("/")[0] == lane for row in rows):
                            rows.append({"cand": lane, "reason": full[lane]})
                        result = _blocked("no_legal_candidate", rows, result.get("readings_at"), result.get("task_id"))
                if (not result.get("placement") and node.get("type") == "implement"
                        and not _claim_blocked(events, target_id, attempt, fence, claim_idx)):
                    permanent_full = {lane for lane in full if _writer_zero(lane, lanes.get(lane), caps)}
                    proved = ask(config, {}, {}, required_reviewer_families, extra_excluded=permanent_full)
                    proved_lane = proved.get("lane_id")
                    if (proved.get("placement") and isinstance(proved_lane, str)
                            and proved_lane in full and proved_lane not in permanent_full
                            and proved_lane not in excluded and proved_lane not in quota_lanes):
                        free_seat_proof = (proved_lane, proved.get("model"))
        except _slots.SlotError:
            return _blocked("seats_unreadable", task_id=target_id)
        if full: result = _name_full(result, full, excluded | quota_lanes)
    if quota_lanes: result = _name_full(result, dict.fromkeys(quota_lanes, "remote_dispatch_quota_low"), excluded)
    if excluded:
        prior = [item for item in (result.get("excluded") or ()) if item.get("reason") != "previous_attempt_failed"]
        result = dict(result)
        result["excluded"] = [
            *prior,
            *({"cand": lane, "reason": f"lane_excluded:{lane}:dispatch_failed"} for lane in sorted(excluded)),
        ]
        cap = (
            "plane_inflight_cap", "lane_inflight_cap", "workro_inflight_cap", "local_busy",
            _route.LOCAL_DISK_LOW_REASON, _route.LOCAL_HOST_LOAD_EXCLUSION, _route.LOCAL_HOST_MEMORY_EXCLUSION,
            _route.REMOTE_HOST_LOAD_EXCLUSION,
        )
        if (not result.get("placement") and result.get("reason") in _lane_exclusion
                and not any(item.get("reason") in cap for item in prior)):
            result["reason"] = "all_lanes_failed"
    if free_seat_proof is not None and not result.get("placement"):
        result = _mark_free_seat(result, *free_seat_proof)
    if not result.get("placement") and result.get("reason") in _cap_wait_reasons and isinstance(target_id, str):
        cap_reason = next((row.get("reason") for row in result.get("excluded") or () if row.get("reason") in _seat_cap_reasons), None)
        if cap_reason: _record_wait(events, state_dir, target_id, attempt, fence, cap_reason)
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
    _policy = _dispatch_attr("policy", policy)
    _route = _dispatch_attr("route", route)
    spec_dl = spec.get("data_level") if "data_level" in spec else None
    if cli_data_level is not None and spec_dl is not None:
        if cli_data_level not in _policy.VALID_DATA_LEVELS or spec_dl not in _policy.VALID_DATA_LEVELS:
            return False
        eff_dl = _policy._stricter_data_level(cli_data_level, spec_dl)
    else:
        eff_dl = spec_dl if spec_dl is not None else (cli_data_level if cli_data_level is not None else "normal")
    if eff_dl != "normal":
        return False
    constraint = spec.get("placement_constraint", default_placement)
    if constraint is None:
        return True
    err, parsed = _route.parse_run_placement_constraint(constraint)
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
        err, matched = _route._resolve_run_constraint_lanes(parsed, resolved_lanes)
        return err is None and any(
            _route._norm_str(row.get("placement")) in allowed_cloud_placements for row in matched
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
    _os = _dispatch_attr("os", os)
    _policy = _dispatch_attr("policy", policy)
    _route = _dispatch_attr("route", route)
    _spec_eligible = _dispatch_attr("_spec_is_cloud_eligible", _spec_is_cloud_eligible)

    resolved_cfg = _os.path.realpath(str(_policy.resolve_config_dir(config_dir)))
    merged, err_reason, _ = _policy.load_repo_policy_checked(config_dir=resolved_cfg)
    if merged is None or err_reason is not None:
        return 0
    pdec = _policy.classify_repo_policy(repo, merged)
    if not pdec.ok or pdec.policy_level != "normal":
        return 0
    allowed_cloud = _route.PURE_VENDOR_CLOUD_PLACEMENTS - _policy.policy_denied_placements(repo, merged)
    try:
        limits_doc = _policy.load_json_config(
            "limits.json",
            config_dir=resolved_cfg,
            example_dir=example_dir,
            fallback_to_example=example_dir is not None,
            required=True,
        )
    except _policy.ConfigFileError:
        return 0
    host_mapped, host_err = _route._parse_host_mapped_placements(limits_doc)
    if host_err is not None or host_mapped is None:
        return 0
    allowed_cloud = allowed_cloud - host_mapped
    try:
        lanes_doc = _policy.load_json_config(
            "lanes.json",
            config_dir=resolved_cfg,
            example_dir=example_dir,
            fallback_to_example=example_dir is not None,
            required=True,
        )
    except _policy.ConfigFileError as exc:
        if exc.kind != "missing":
            return 0
        lanes_doc = None
    if isinstance(lanes_doc, Mapping) and "stages" in lanes_doc:
        # The writer of every batch task runs in the build stage, so that stage binds each spec.
        stage_err, stage_constraint = _route._resolve_stage_constraint({"stage": "build"}, lanes_doc)
        if stage_err is not None or stage_constraint is None or stage_constraint == "local_only":
            return 0
        if stage_constraint.startswith("host:"):
            allowed_cloud = allowed_cloud & {stage_constraint[len("host:"):]}
    lanes = lanes_doc.get("lanes", []) if isinstance(lanes_doc, Mapping) else []
    if not allowed_cloud or not isinstance(lanes, list):
        return 0
    return sum(
        1 for index, _, spec in specs
        if _spec_eligible(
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
    _os = _dispatch_attr("os", os)
    _policy = _dispatch_attr("policy", policy)
    _route = _dispatch_attr("route", route)
    _readings = _dispatch_attr("readings", readings)
    try:
        limits = _policy.load_json_config(
            "limits.json",
            config_dir=_os.path.realpath(str(_policy.resolve_config_dir(config_dir))),
            example_dir=example_dir,
            fallback_to_example=example_dir is not None,
            required=True,
        )
    except _policy.ConfigFileError as exc: raise ValueError(f"batch: {exc}") from exc
    if _route.PLANE_CAP_KEY in limits:
        caps, error = _route._parse_plane_caps(limits)
        if error: raise ValueError(f"batch: {error}")
        base = sum(caps.values())
        if "cloud" not in caps and type(cloud_eligible_specs) is int and cloud_eligible_specs > 0:
            return max(base, min(64, base + cloud_eligible_specs))
        return base
    _, hard, valid = _readings._parse_local_workers(limits)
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
    _Path = _dispatch_attr("Path", Path)
    _sched = _dispatch_attr("_scheduler", _scheduler)
    _accept = _dispatch_attr("accept", accept)
    _find_cycle = _dispatch_attr("_find_cycle_nodes", _find_cycle_nodes)

    unnamed_bases = [_Path(fn).name for _, fn, sp in specs if "id" not in sp]
    dup_bases = {b for b in unnamed_bases if unnamed_bases.count(b) > 1}
    id_to_file: Dict[str, str] = {}
    nodes: List[Dict[str, Any]] = []
    for _, filename, spec in specs:
        nid = spec["id"] if "id" in spec else (filename if _Path(filename).name in dup_bases else _Path(filename).name)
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
        _sched.validate_graph(nodes)
        _sched.validate_graph([{**node, "hard_deps": []} for node in nodes])
        for i, node_a in enumerate(nodes):
            aid = node_a["id"]
            for node_b in nodes[i + 1 :]:
                bid = node_b["id"]
                for pa in node_a["owned_files"]:
                    for pb in node_b["owned_files"]:
                        if _accept.owned_patterns_overlap(pa, pb):
                            raise _sched.GraphError(
                                f"nodes {aid!r} and {bid!r} have overlapping owned_files ({pa!r}, {pb!r}) without hard_deps ordering",
                                code="overlapping_owned_files",
                            )
    except _sched.GraphError as exc:
        if exc.code == "cyclic_dependencies":
            cycle = _find_cycle(nodes)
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
    _json = _dispatch_attr("json", json)
    _Path = _dispatch_attr("Path", Path)
    _route = _dispatch_attr("route", route)
    _validate_specs = _dispatch_attr("validate_batch_specs", validate_batch_specs)
    _count_cloud = _dispatch_attr("count_cloud_eligible_specs", count_cloud_eligible_specs)
    _worker_cap = _dispatch_attr("batch_worker_cap", batch_worker_cap)

    specs: List[Tuple[int, str, Dict[str, Any]]] = []
    for index, filename in enumerate(task_specs, 1):
        try: spec: object = _json.loads(_Path(filename).read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc: raise ValueError(f"{filename}: {exc}") from exc
        if not isinstance(spec, dict): raise ValueError(f"{filename}: expected a task spec object")
        if "data_level" in spec and (type(spec["data_level"]) is not str or spec["data_level"] not in levels): raise ValueError(f"{filename}: invalid data_level {spec['data_level']!r} (expected {', '.join(levels)})")
        if "placement_constraint" in spec and _route.parse_run_placement_constraint(spec["placement_constraint"])[0] is not None: raise ValueError(f"{filename}: invalid placement_constraint {spec['placement_constraint']!r}")
        allowed, verify = spec.get("allowed_files"), spec.get("verify", [])
        if not allowed or not all(
            isinstance(values, list) and all(isinstance(value, str) and value.strip() for value in values)
            for values in (allowed, verify)
        ):
            raise ValueError(f"{filename}: expected allowed_files and verify as lists of non-empty strings")
        if any(not isinstance(value, str) or not value.strip() for value in (spec.get("task_file"), spec.get("title"), spec.get("id", _Path(filename).name))): raise ValueError(f"{filename}: expected non-empty task_file, title and spec id")
        specs.append((index, filename, spec))
    _validate_specs(specs, repo)
    cloud_eligible = _count_cloud(
        specs, repo, config_dir, example_dir=example_dir, data_level=data_level, default_placement=default_placement,
    )
    return specs, _worker_cap(config_dir, example_dir=example_dir, cloud_eligible_specs=cloud_eligible)


def _verification_results(run, sha, count):
    if not run or run.status != "exited" or run.exit_code != 0 or run.truncated or run.invalid_utf8:
        return []
    _accept = _dispatch_attr("accept", accept)
    _rd = _dispatch_attr("remote_dispatch", remote_dispatch)
    _mod_ledger = _dispatch_attr("_ledger", _ledger)

    doc, error = _accept._loads_json_strict(run.stdout)
    results = doc.get("results") if not error and isinstance(doc, dict) and doc.get("sha") == sha else None
    if not isinstance(results, list) or len(results) != count:
        return []
    for result in results:
        if (not isinstance(result, dict) or result.keys() != {"exit_code", "duration_ms", "output_tail"}
                or type(result["exit_code"]) is not int or not -255 <= result["exit_code"] <= 255
                or type(result["duration_ms"]) is not int or not 0 <= result["duration_ms"] <= 3_600_000
                or not isinstance(result["output_tail"], str)):
            return []
        text = _rd._scrub_stderr_tail(result["output_tail"], limit=1024)
        text = _rd._truncate_utf8_bytes(text, 1024)
        try:
            _mod_ledger._validate_scalar("output_tail", text, "output_tail", None)
        except _mod_ledger.LedgerError:
            text = "[redacted]"
        result["output_tail"] = text
    return results


def _vm_accept_error(detail):
    """Redact and bound the provider lease reason / run error kept on a vm_accept receipt."""
    _limit = _dispatch_attr("_VM_ACCEPT_ERROR_LIMIT", _VM_ACCEPT_ERROR_LIMIT)
    _rd = _dispatch_attr("remote_dispatch", remote_dispatch)
    _mod_ledger = _dispatch_attr("_ledger", _ledger)
    parts = []
    for key in ("reason", "error"):
        value = detail.get(key) if isinstance(detail, Mapping) else None
        if not isinstance(value, str) or not value.strip():
            continue
        text = _rd._scrub_stderr_tail(value, limit=_limit)
        text = _rd._truncate_utf8_bytes(text, _limit)
        try:
            _mod_ledger._validate_scalar("reason", text, "str", None)
        except _mod_ledger.LedgerError:
            text = "[redacted]"
        if text not in parts:
            parts.append(text)
    return "; ".join(parts)


def _is_vm_accept_lane(lane: Mapping[str, Any]) -> bool:
    _placements = _dispatch_attr("_VM_ACCEPT_PLACEMENTS", _VM_ACCEPT_PLACEMENTS)
    _route = _dispatch_attr("route", route)
    return (lane.get("placement") in _placements
            and _route._vm_accept_lane(dict(lane, placement="vm_pro")))


def _vm_accept_reason(reason, error):
    return f"{reason}: {error}" if error and error != reason else reason


def _vm_receipt_reason(reason, error):
    """Ledger reason for a pre-submit vm_accept receipt.

    A breaker refusal happens before any VM is acquired. It is recorded under the
    ``lane_paused`` local-refusal class (the whole VM plane is paused) so it clears the
    write_ahead claim without starting a lane trial cooldown.
    """
    _breaker_open = _dispatch_attr("_VM_BREAKER_OPEN", _VM_BREAKER_OPEN)
    if reason == _breaker_open:
        return f"lane_paused:{_breaker_open}"
    return _dispatch_attr("_vm_accept_reason", _vm_accept_reason)(reason, error)


def _vm_handover_binding(ctx, state_dir, spec_file, load_record):
    """Bind the supplied handover to the admitted ledger record before staging commands."""
    from . import cli

    _accept = _dispatch_attr("accept", accept)
    _read_text = _dispatch_attr("read_regular_text")
    _hashlib = _dispatch_attr("hashlib", hashlib)
    _rfind_fn = _dispatch_attr("_rfind")

    handover = ctx["handover"]
    try:
        supplied, error = _accept._loads_json_strict(_read_text(spec_file))
        record = load_record(handover, state_dir)
        if error or not cli.validate(supplied, cli.HANDOVER):
            return None, None
        if record["kind"] != "implement":
            supplied.pop("source", None)
        expected = dict(record, repo=handover["repo"], handed_at=handover["timestamp"])
        if "risk" in handover:
            expected["risk_tier"] = handover["risk"]
        digest = _hashlib.sha256(cli._ascii(expected, sort=True).encode()).hexdigest()
        if (_hashlib.sha256(cli._ascii(supplied, sort=True).encode()).hexdigest() != digest
                or record["acceptance"] != handover["acceptance"]):
            return None, None
        if handover.get("split_sha256"):
            binding = _rfind_fn(ctx["events"], lambda ev: ev.get("type") == "graph_accepted" and ev.get("node") == handover["node"])
            nodes = cli._nodes_from_handover(handover, state_dir, record=record)
            if binding < 0 or cli._accepted_plan_digest(ctx["events"][binding]) != cli._plan_content_digest(handover, nodes, record):
                return None, None
        return record, digest
    except (OSError, ValueError, KeyError, TypeError):
        return None, None


def _vm_accept_egress(ctx, record, lane):
    from . import cli

    _route = _dispatch_attr("route", route)
    _policy = _dispatch_attr("policy", policy)
    _is_vm_lane = _dispatch_attr("_is_vm_accept_lane", _is_vm_accept_lane)
    _placements = _dispatch_attr("_VM_ACCEPT_PLACEMENTS", _VM_ACCEPT_PLACEMENTS)

    config = _route.load_config(model_free=True, enforce_launch_qualification=False)
    lanes = config.get("lanes")
    if not _route._valid_lanes_config(lanes):
        return "invalid_lanes_config"
    if "reason" in config:
        return "invalid_vm_config"
    projected = cli._project_node_for_route(ctx["node"], record, ctx["handover"], config)
    if _policy.local_only(projected, config.get("repo_policy"), lanes_cfg=lanes):
        return "data_level_local_only"
    error, stage = _route._resolve_stage_constraint(projected, lanes)
    current_lane = next((row for row in lanes["lanes"] if row["id"] == lane["id"]), {})
    if not _is_vm_lane(current_lane) or current_lane.get("placement") != lane.get("placement"):
        return "invalid_vm_accept_lane"
    if error:
        return error
    denied = _policy.policy_denied_placements(projected.get("repo"), config.get("repo_policy"))
    reason = _route._placement_rule_reason(current_lane, restricted=False, constraint=stage,
                                           node_type="vm_accept", orca_remote_cfg=None,
                                           denied_placements=denied)
    if reason == "vm_accept_requires_vm_pro" and current_lane.get("placement") in _placements:
        return None
    return reason


def _execute_vm_accept(ledger, ctx, consumed, route_ev, *, spec_file, load_record, timeout_s, now, unlock, seats, driver_slot):
    from . import plane_status

    _rd = _dispatch_attr("remote_dispatch", remote_dispatch)
    _refuse = _dispatch_attr("_refuse_dispatch")
    _binding = _dispatch_attr("_vm_handover_binding", _vm_handover_binding)
    _pol_doc = _dispatch_attr("_policy_doc")
    _route = _dispatch_attr("route", route)
    _is_vm_lane = _dispatch_attr("_is_vm_accept_lane", _is_vm_accept_lane)
    _exec_local = _dispatch_attr("exec_local", exec_local)
    _load_caps = _dispatch_attr("_load_inflight_cap_bundle", _dispatch_inflight._load_inflight_cap_bundle)
    _cap_exceeded = _dispatch_attr("_inflight_cap_exceeded", _dispatch_inflight._inflight_cap_exceeded)
    _resolve_inflight = _dispatch_attr("_resolve_inflight_entries", _dispatch_inflight._resolve_inflight_entries)
    _unresolved_wa = _dispatch_attr("unresolved_write_ahead", _dispatch_inflight.unresolved_write_ahead)
    _vm = _dispatch_attr("vm_adapter", vm_adapter)
    _os = _dispatch_attr("os", os)
    _datetime = _dispatch_attr("datetime", datetime)
    _timezone = _dispatch_attr("timezone", timezone)
    _egress = _dispatch_attr("_vm_accept_egress", _vm_accept_egress)
    _time = _dispatch_attr("time", time)
    _tempfile = _dispatch_attr("tempfile", tempfile)
    _breaker_open = _dispatch_attr("_VM_BREAKER_OPEN", _VM_BREAKER_OPEN)
    _slot_key = _dispatch_attr("slot_key", slot_key)
    _take_seat = _dispatch_attr("_dispatch_seat")
    _slots = _dispatch_attr("slots", slots)
    _hr = _dispatch_attr("host_reservations", host_reservations)
    _refuse_seat = _dispatch_attr("_refuse_dispatch_seat")
    _vm_err = _dispatch_attr("_vm_accept_error", _vm_accept_error)
    _unconfirmed = _dispatch_attr("_VM_UNCONFIRMED_REASONS", _VM_UNCONFIRMED_REASONS)
    _acc_reason = _dispatch_attr("_vm_accept_reason", _vm_accept_reason)
    _rec_reason = _dispatch_attr("_vm_receipt_reason", _vm_receipt_reason)
    _pick_fn = _dispatch_attr("_pick")
    _sub_proj = _dispatch_attr("_SUBMIT_PROJECTION", _dispatch_inflight._SUBMIT_PROJECTION)
    _verify_res = _dispatch_attr("_verification_results", _verification_results)

    node, handover, events = ctx["node"], ctx["handover"], ctx["events"]
    if _rd._is_restricted(handover, node, events, node["id"]):
        return _refuse("data_level_local_only")
    record, digest = _binding(ctx, ledger.state_dir, spec_file, load_record)
    if record is None:
        return _refuse("vm_handover_digest_mismatch")
    if any(key in route_ev for key in ("model", "launch_model", "family", "effort", "account")):
        return _refuse("invalid_vm_route")
    doc, error = _pol_doc("lanes.json")
    if error or not _route._valid_lanes_config(doc):
        return _refuse("invalid_lanes_config")
    lane = next((row for row in doc["lanes"] if row["id"] == consumed["lane"]), {})
    if (not _is_vm_lane(lane) or _route._lane_not_live(lane)
            or consumed["agent"] != lane["agent"] or consumed["placement"] != lane["placement"]):
        return _refuse("invalid_vm_accept_lane")
    lane_placement = lane["placement"]
    if error := plane_status.dispatch_block(events, route_ev, _exec_local._resolve_now(now), ledger.state_dir):
        return _refuse(error)
    total_cap, plane_caps, placement_caps, lane_caps, host_mapped, error = _load_caps()
    if error:
        return _refuse(error)
    if _cap_exceeded(
        events, lane_placement, total_cap, placement_caps, consumed["lane"], lane_caps,
        plane_caps=plane_caps, host_mapped_placements=host_mapped,
    ):
        return _refuse("workro_inflight_cap")
    inflight, _ = _resolve_inflight(events)
    if _unresolved_wa(events, node["id"]) or any(row["node"] == node["id"] for row in inflight):
        return _refuse("prior_attempt_pending_submit")
    sha, commands, repo = _vm.vm_accept_sha(node.get("base_sha")), record["acceptance"], node.get("repo")
    budget = timeout_s or lane.get("timeout_s", _vm.VM_WRITER_DEFAULT_DEADLINE_S)
    if not _vm._valid_timeout(budget):
        return _refuse("invalid_vm_config")
    image = lane.get("image")
    if image is not None and not _vm.valid_vm_image(image):
        return _refuse("invalid_vm_image")
    repos, error = _pol_doc("local-exec.json")
    repo_path = (repos.get("repos") or {}).get(repo) if not error and isinstance(repos.get("repos"), dict) else None
    if not isinstance(repo_path, str) or not _os.path.isabs(repo_path):
        return _refuse("missing_repo")
    if not _vm.valid_vm_verify_commands(commands) or any(_exec_local._contains_secret_shape(cmd) for cmd in commands):
        return _refuse("invalid_verify_commands")
    state = ctx["state"]
    identity = dict(node=node["id"], graph=ctx["task_id"], node_type="vm_accept", placement=lane_placement,
                    lane=lane["id"], agent=lane["agent"], attempt=state["attempt"], fence=state["fence"], repo=repo, sha=sha,
                    plan_digest=digest)

    def event(kind, **fields):
        return dict(identity, type=kind, timestamp=_exec_local._resolve_now(now), **fields)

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
            fresh, instant = ledger.read_events(), _exec_local._resolve_now(now)
            lanes_doc, error = _pol_doc("lanes.json")
            if error or not _route._valid_lanes_config(lanes_doc):
                return "invalid_lanes_config"
            fresh_lane = next((row for row in lanes_doc["lanes"] if row["id"] == consumed["lane"]), {})
            if _route._lane_paused(fresh_lane, _datetime.fromtimestamp(instant, _timezone.utc)):
                return "lane_paused"
            if error := plane_status.dispatch_block(fresh, route_ev, instant, ledger.state_dir):
                return error
            total_cap, plane_caps, placement_caps, lane_caps, host_mapped, error = _load_caps()
            if error:
                return error
            if _cap_exceeded(
                fresh, lane_placement, total_cap, placement_caps, consumed["lane"], lane_caps,
                plane_caps=plane_caps, host_mapped_placements=host_mapped,
            ):
                return "workro_inflight_cap"
            if error := _egress(ctx, record, lane):
                return error
            if not ctx["scheduler"].heartbeat(node["id"], lease_seconds=budget + 30, now=now, fence=state["fence"]):
                return "stale_fence_at_submit"
            ledger.append(event("submit", state="submitted", status="submitted", sample_ref=task_id))
            submitted = True

    started = _time.monotonic()
    with _tempfile.TemporaryDirectory(prefix="workro-vm-accept-") as directory:
        directory = _os.path.realpath(directory)
        try:
            archive = _vm.prepare_vm_accept(directory, repo, sha, commands)
            task_id = _vm.build_vm_task_id(node["id"], attempt=state["attempt"], fence=state["fence"])
            lease = _vm.VMLeaseAdapter(env=dict(_os.environ, PROVIDER_REPO=repo_path), env_allowlist=_vm.KEYLESS_ENV_ALLOWLIST)
            lease._validated_entry()
            breaker = _vm.VMPlaneBreaker(state_base=ledger.state_dir)
        except (ValueError, OSError) as exc:
            reason = str(exc) if str(exc) in {"invalid_vm_repo", "invalid_vm_sha", "invalid_verify_commands"} else "vm_entry_failed"
            return _refuse(reason)
        if error := _egress(ctx, record, lane):
            return _refuse(error)
        # An open VM plane breaker refuses before any claim or ledger row, so the refusal says
        # nothing about the lane and cannot start a lane trial cooldown. dry_run keeps the
        # breaker state untouched; run_vm_accept performs the authoritative check.
        try:
            breaker_ok = breaker.check(_vm.VM_PLANE, now=int(_exec_local._resolve_now(now)), dry_run=True).allow_routing
        except (ValueError, OSError):
            breaker_ok = False
        if not breaker_ok:
            return _refuse(_breaker_open)
        key = _slot_key(ledger.state_dir, ctx["task_id"], node["id"], state["attempt"], state["fence"])
        try:
            _take_seat(seats, ledger, key, placement=lane_placement, lane=lane["id"],
                       kind="heavy", driver_slot=driver_slot)
        except (_slots.SlotError, _hr.HostReservationError) as exc:
            return _refuse_seat(exc)
        # Acquiring the lease invokes the provider before on_submit can recheck policy.
        if error := _egress(ctx, record, lane):
            return _refuse(error)
        ledger.append(event("claim", state="write_ahead", status="write_ahead", reason="vm_acquire"))
        # Never hold the global ledger lock while a VM is acquired or provisioned.
        unlock()
        run, reason, released, detail = _vm.run_vm_accept(
            lease, task_id, archive, budget, on_submit, image=image,
            breaker=breaker, now_fn=lambda: _exec_local._resolve_now(now),
        )
    error = _vm_err(detail)
    extra = {"error": error} if error else {}
    with ledger.exclusive_lock():
        snap = ctx["scheduler"]._replay_locked()
        current = snap["states"][node["id"]]
        same_claim = (current["attempt"], current["fence"]) == (state["attempt"], state["fence"])
        is_superseded = current.get("status") == "superseded"
        if not current["active"] or current["done"] or current["unknown_submitted"] or not same_claim:
            if submitted:
                return _refuse("stale_fence_at_receipt")
            if reason in _unconfirmed:
                if is_superseded and same_claim and not current["done"] and not current["unknown_submitted"]:
                    row = event("unknown_submitted", state="unknown_submitted", status="needs_you",
                                reason=_acc_reason(reason, error), sample_ref=task_id)
                    ledger.append(row)
                    return _refuse(reason, status="unknown_submitted", receipt=row, **extra)
                return _refuse(reason)
            # No submit was written and no VM is left behind: resolve this attempt's write_ahead claim
            # so the newer claim is not blocked by prior_attempt_pending_submit.
            row = event("receipt", state="before_submit_point", status="submit_not_started", reason=_rec_reason(reason, error))
            ledger.append(row)
            return _refuse(reason, status="before_submit_point", receipt=row, **extra)
        if submitted:
            bound = snap["active_submits"].get(node["id"])
            if not bound or _pick_fn(bound, _sub_proj) != _pick_fn(dict(identity, sample_ref=task_id), _sub_proj):
                return _refuse("stale_fence_at_receipt")
        if reason in _unconfirmed or (submitted and not released):
            unconfirmed_reason = reason if reason in _unconfirmed else "vm_release_unconfirmed"
            row = event("unknown_submitted", state="unknown_submitted", status="needs_you",
                        reason=_acc_reason(unconfirmed_reason, error), sample_ref=task_id)
            ledger.append(row)
            return _refuse(unconfirmed_reason, status="unknown_submitted", receipt=row, **extra)
        if not submitted:
            row = event("receipt", state="before_submit_point", status="submit_not_started", reason=_rec_reason(reason, error))
            ledger.append(row)
            return _refuse(reason, status="before_submit_point", receipt=row, **extra)
        if is_superseded:
            row = event(
                "receipt", state="superseded", status="superseded", reason="superseded",
                sample_ref=task_id, exit_code=1,
                usage={"duration_s": _time.monotonic() - started},
            )
            ledger.append_terminal_receipt(row)
            return _refuse("superseded", submitted=True, superseded=True, status="superseded", receipt=row)
        results = _verify_res(run, sha, len(commands))
        passed = bool(results) and all(result["exit_code"] == 0 for result in results)
        status = "completed" if passed else "failed"
        reason = "ok" if passed else "verify_failed" if results else reason
        if passed or results:
            extra = {}
        row = event("receipt", state=status, status=status, reason=_acc_reason(reason, extra.get("error")), sample_ref=task_id,
                    exit_code=0 if passed else 1, verification_results=results,
                    usage={"duration_s": _time.monotonic() - started})
        ledger.append_terminal_receipt(row)
    return (0 if passed else 1), {"dispatched": passed, "submitted": True, "status": status, "reason": reason,
                                 "dispatch_outcome": "dispatched" if passed else "dispatch_failed", "receipt": row, "route": consumed,
                                 **extra}


def drive_vm_accept(spec_entry, dag, batch, a, history, run_json):
    """Run the model-free operator commands for a task-spec node."""
    from . import cli

    _exec_local = _dispatch_attr("exec_local", exec_local)
    _policy = _dispatch_attr("policy", policy)
    _engine_pin = _dispatch_attr("engine_pin", engine_pin)
    _Path = _dispatch_attr("Path", Path)
    _vm = _dispatch_attr("vm_adapter", vm_adapter)
    _shutil = _dispatch_attr("shutil", shutil)
    _os = _dispatch_attr("os", os)
    _latest_node = _dispatch_attr("latest_node")
    _remote_ok = _dispatch_attr("remote_writer_ok")
    _accept = _dispatch_attr("accept", accept)
    _datetime = _dispatch_attr("datetime", datetime)
    _timezone = _dispatch_attr("timezone", timezone)

    index, _, spec = spec_entry
    rid = f"{batch}-{index}"
    _exec_local._validate_identifier(rid, "run_id")
    cli_dl = getattr(a, "data_level", "normal")
    has_spec_dl = "data_level" in spec
    spec_dl = spec.get("data_level")
    if cli_dl not in _policy.VALID_DATA_LEVELS or (has_spec_dl and spec_dl not in _policy.VALID_DATA_LEVELS):
        raise ValueError(f"{rid}: vm_accept requires normal data_level")
    if (_policy._stricter_data_level(cli_dl, spec_dl) if has_spec_dl else cli_dl) != "normal":
        raise ValueError(f"{rid}: vm_accept requires normal data_level")
    _engine_pin.hold_run_lock(_Path(history.state_dir, "runs", rid))
    events = history.read_events()
    if "sha" in spec:
        sha = _vm.vm_accept_sha(spec["sha"])
    else:
        entries, deps = dag
        writer = deps[spec["id"].strip()][0]
        writer_node = f"{batch}-{entries[writer][0]}-impl"
        published = next((event for event in reversed(events) if event.get("type") == "pr_opened"
                          and event.get("status") == "opened" and event.get("node") == writer_node
                          and event.get("repo") == a.repo), {})
        sha = _vm.vm_accept_sha(published.get("sha"))
    if not sha:
        raise ValueError(f"{rid}: implement dependency did not publish a commit")
    cfg_dir, sd = str(_policy.resolve_config_dir(a.config_dir)), history.state_dir
    node = f"{rid}-vm-accept"
    base = [_shutil.which("workro") or str(_Path(__file__).resolve().parents[2] / "bin" / "workro"), "--state-dir", sd]
    status = [*base, "status"]
    engine_src = str(_Path(__file__).resolve().parents[1])
    pythonpath = _os.pathsep.join(p for p in (engine_src, _os.environ.get("PYTHONPATH", "")) if p)
    env = dict(_os.environ, WORKRO_CONFIG_DIR=cfg_dir, PYTHONPATH=pythonpath)
    handover = {"item_ref": node, "repo": a.repo, "acceptance": spec["verify"], "risk_tier": a.risk,
                "kind": "vm_accept", "data_level": "normal", "base_sha": sha}
    path = _Path(sd, "runs", rid, f"{node}-handover.json")
    previous = next((event for event in events if event.get("node") == node and event["type"] == "handover"), None)
    if previous:
        recorded = cli._handover_record(previous, sd)
        if previous.get("repo") != a.repo or any(recorded.get(key) != handover[key] for key in ("base_sha", "acceptance", "data_level", "kind")):
            raise ValueError(f"{node} already has a different verification handover")
        _, receipt, bad = _latest_node(events, node)
        if _remote_ok(receipt, bad): return True
        if any(event.get("node") == node and event["type"] in ("submit", "unknown_submitted") for event in events):
            raise ValueError(f"{node} has a prior VM submission")
    else:
        if _accept._has_symlink_component(path.parent): raise ValueError(f"unsafe run directory for {node}")
        _accept.write_json(path, dict(handover, handed_at=_datetime.now(_timezone.utc).isoformat()))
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


_ORIG_ATTRS.update(globals())
_ORIG_ATTRS.update({
    "LANE_INFLIGHT_CAP_KEY": _dispatch_inflight.LANE_INFLIGHT_CAP_KEY,
    "_SUBMIT_PROJECTION": _dispatch_inflight._SUBMIT_PROJECTION,
    "failed_lanes": _dispatch_inflight.failed_lanes,
    "count_inflight_dispatches_by_lane": _dispatch_inflight.count_inflight_dispatches_by_lane,
    "count_inflight_dispatches_by_plane": _dispatch_inflight.count_inflight_dispatches_by_plane,
    "_load_inflight_cap_bundle": _dispatch_inflight._load_inflight_cap_bundle,
    "_inflight_cap_exceeded": _dispatch_inflight._inflight_cap_exceeded,
    "_resolve_inflight_entries": _dispatch_inflight._resolve_inflight_entries,
    "unresolved_write_ahead": _dispatch_inflight.unresolved_write_ahead,
})
