"""Route a stronger writer and reopen that round after a placement change."""
from pathlib import Path
import sys

from . import accept_policy, ledger, policy, readings, route
from .accept_policy import ReviewNeedsHuman


_CAPACITY_REASONS = frozenset({"plane_inflight_cap", "lane_inflight_cap", "workro_inflight_cap"})
_NO_LEGAL_WRITER = frozenset({"no_legal_candidate", "all_lanes_failed", "data_level_local_only"})
_PLACEMENT_AT_STOP = "stronger_writer_placement"
_REROUTE_REASON = "implement_placement_changed"


class StrongerWriterUnavailable(ReviewNeedsHuman):
    def __init__(self, reason, placement):
        super().__init__(reason)
        self.placement = placement


class _ReplayWriterStop(ReviewNeedsHuman):
    pass


def _remote_load_can_clear(candidates, config_dir):
    try:
        lanes = policy.read_config_object(Path(config_dir, "lanes.json"))
        limits = policy.read_config_object(Path(config_dir, "limits.json"))
    except policy.ConfigFileError:
        return True
    placement_hosts, valid = readings.parse_placement_exec_hosts(limits)
    if not valid or not route._valid_lanes_config(lanes):
        return True
    classified = placement_hosts.keys() | route.OFF_REMOTE_HOST_PLACEMENTS
    for candidate in candidates:
        # The route command labels exclusions with lane ID, or lane ID/model.
        placements = [lane.get("placement") for lane in lanes["lanes"]
                      if isinstance(lane, dict) and isinstance(lane.get("id"), str)
                      and (candidate == lane["id"] or candidate.startswith(lane["id"] + "/"))]
        if not placements or any(not isinstance(place, str) or place in classified for place in placements):
            return True
    return False


def capacity_exclusion_can_clear(excluded, config_dir):
    load_candidates = []
    for item in excluded:
        if not isinstance(item, dict):
            continue
        reason = item.get("reason")
        if isinstance(reason, str) and reason in _CAPACITY_REASONS:
            return True
        if reason == route.REMOTE_HOST_LOAD_EXCLUSION:
            candidate = item.get("cand")
            if not isinstance(candidate, str) or not candidate:
                return True
            load_candidates.append(candidate)
    return bool(load_candidates) and _remote_load_can_clear(load_candidates, config_dir)


def _pin_excludes_codex(placement, config_dir):
    if placement is None:
        return False
    error, parsed = route.parse_run_placement_constraint(placement)
    if error or parsed[0] == "any":
        return False
    try:
        lanes = policy.read_config_object(Path(config_dir, "lanes.json"))
        routing = policy.read_config_object(Path(config_dir, "routing.json"))
    except policy.ConfigFileError:
        return False
    if not route._valid_lanes_config(lanes) or not isinstance(routing.get("ratings"), list):
        return False
    error, matched = route._resolve_run_constraint_lanes(parsed, lanes["lanes"])
    if error or any(lane["agent"] == "codex" for lane in matched):
        return False
    return (any(lane["agent"] == "codex" for lane in lanes["lanes"])
            and any(isinstance(rating, dict) and rating.get("task_type") == "implement"
                    and rating.get("agent") == "codex" and rating.get("family") == "openai"
                    for rating in routing["ratings"]))


def _unavailable(placement, config_dir, detail=None):
    reason = "no stronger writer available"
    if _pin_excludes_codex(placement, config_dir):
        reason = f"--implement-placement {placement!r} conflicts with the stronger rewrite"
    if detail is not None:
        reason += f": {detail}"
    return StrongerWriterUnavailable(reason, placement)


def check_route_failure(cmd, config_dir, doc, detail):
    if "--codex-rewrite" not in cmd:
        return
    reason = doc.get("reason")
    if isinstance(reason, str) and reason in _NO_LEGAL_WRITER:
        placement = cmd[cmd.index("--placement") + 1] if "--placement" in cmd else None
        raise _unavailable(placement, config_dir, detail)
    raise ReviewNeedsHuman(f"no stronger writer available: {detail}")


def writer_decision(decision, base, node, placement, rewrite, env, config_dir, status_cmd, *,
                    run_json, capacity_wait, wait_lock):
    if not decision.get("placement"):
        cmd = [*base, "route", node]
        if placement is not None:
            cmd.extend(("--placement", placement))
        if rewrite:
            cmd.append("--codex-rewrite")
        response = run_json(cmd, env, config_dir, f"route {node}", status_cmd,
                            capacity_wait=capacity_wait(), wait_lock=wait_lock)
        decision = response.get("decision") or {}
    if rewrite and (accept_policy.normalize_family(decision.get("family")) != "openai"
                    or decision.get("agent") != "codex"):
        raise _unavailable(placement, config_dir)
    return decision


def stop_review(path, state, error, status_cmd, fail):
    if not isinstance(error, _ReplayWriterStop):
        stopped = {**state, "status": "needs_human", "escalation": "needs_human", "reason": str(error)}
        if isinstance(error, StrongerWriterUnavailable):
            stopped[_PLACEMENT_AT_STOP] = error.placement
            if "started" in stopped:
                # Keep the spent coordination time while the operator changes the pin.
                elapsed = max(0.0, accept_policy.time.time() - stopped.pop("started"))
                stopped["spent"] = stopped.get("spent", 0.0) + elapsed
        try:
            accept_policy.write_json(path, stopped)
        except OSError:
            print("workro-run: could not persist the review stop", file=sys.stderr)
    fail(f"needs_human: {error}", status_cmd, rc=20)


def _writer_stop(state):
    return state.get("status") == state.get("escalation") == "needs_human" and _PLACEMENT_AT_STOP in state


def _changed_placement(state, placement):
    return _writer_stop(state) and placement is not None and placement != state[_PLACEMENT_AT_STOP]


def _reroute(path, state, history, writer, placement):
    with history.exclusive_lock():
        latest = accept_policy.load_review_state(path)
        if _changed_placement(latest, placement):
            previous = latest.pop(_PLACEMENT_AT_STOP)
            events = [event for event in history.read_events() if event.get("node") == writer]
            round_number = 1 + sum(event.get("type") == "reject" and event.get("reason") == "review_rework"
                                   for event in events)
            # Store requested constraints separately from a route decision's actual placement.
            event = {"type": "route", "node": writer, "reason": _REROUTE_REASON,
                     "review_round": round_number, "previous_placement": previous or "(unset)",
                     "new_placement": placement}
            last_reroute = next((row for row in reversed(events) if row.get("type") == "route"
                                 and row.get("reason") == _REROUTE_REASON), None)
            # Retry safely if the ledger append succeeded and the state write did not.
            if last_reroute != event:
                history.append(event)
            latest.pop("status")
            latest.pop("reason", None)
            latest["escalation"] = "escalated"
            if "spent" in latest:
                latest["started"] = accept_policy.time.time()
            accept_policy.write_json(path, latest)
        state.clear()
        state.update(latest)


def _review_deadline(path, state, budget, journal, writer):
    if _writer_stop(state):
        raise _ReplayWriterStop(state.get("reason") or "review stopped")
    return accept_policy.reconcile_review_clock(path, state, budget, journal, writer)


def review_deadline(path, state, budget, state_dir, writer, placement):
    if _changed_placement(state, placement):
        # Defer clearing the latch until preflight accepts the replacement placement.
        return None
    return _review_deadline(path, state, budget, state_dir, writer)


def resume_rewrite(path, state, budget, history, writer, placement, deadline, fail):
    if not _changed_placement(state, placement):
        return deadline
    try:
        _reroute(path, state, history, writer, placement)
    except (OSError, ledger.LedgerError) as exc:
        fail(str(exc))
    return _review_deadline(path, state, budget, history.state_dir, writer)
