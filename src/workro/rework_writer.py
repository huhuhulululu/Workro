"""Route a stronger writer and reopen that round after a placement change."""
from pathlib import Path
import sys

from . import accept_policy, dispatch, ledger, policy, readings, route
from .accept_policy import ReviewNeedsHuman


_CAPACITY_REASONS = frozenset({
    "plane_inflight_cap", "lane_inflight_cap", "workro_inflight_cap", "local_busy",
    route.LOCAL_DISK_LOW_REASON, route.LOCAL_HOST_LOAD_EXCLUSION, route.LOCAL_HOST_MEMORY_EXCLUSION,
})
_NO_LEGAL_WRITER = frozenset({"no_legal_candidate", "all_lanes_failed", "data_level_local_only"})
_PLACEMENT_AT_STOP = "stronger_writer_placement"
_REROUTE_REASON = "implement_placement_changed"
EXCLUDE_WRITER_FAMILY = "--exclude-writer-family"
_WRITER_FIELDS = ("family", "model", "effort")
_WRITER_MIN_TIER_PREFIX = "writer_min_tier:"
_CLAUDE_FAMILY = "anthropic"
_CLAUDE_EXCLUDE_FLAGS = tuple(
    flag for family in sorted(route.VALID_FAMILIES - {_CLAUDE_FAMILY})
    for flag in (EXCLUDE_WRITER_FAMILY, family)
)


class StrongerWriterUnavailable(ReviewNeedsHuman):
    def __init__(self, reason, placement, *, seat_wait=False):
        super().__init__(reason)
        self.placement = placement
        self.seat_wait = seat_wait  # Only a shared seat was missing in the last peer answer.


class _ReplayWriterStop(ReviewNeedsHuman):
    pass


class _PeerRouteRefused(ReviewNeedsHuman):
    def __init__(self, reason, *, no_writer=False, seat_wait=False):
        super().__init__(reason)
        self.seat_wait = seat_wait  # A writer is legal as soon as its shared seat is free.
        self.no_writer = no_writer  # No writer is legal, and no cap that can clear hides one.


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
    if EXCLUDE_WRITER_FAMILY in cmd:
        reason, excluded = doc.get("reason"), doc.get("excluded")
        no_writer = (isinstance(reason, str) and reason in _NO_LEGAL_WRITER
                     and not capacity_exclusion_can_clear(excluded if isinstance(excluded, list) else (), config_dir))
        seat_wait = (reason == "no_legal_candidate" and isinstance(excluded, list)
                     and any(isinstance(row, dict) and row.get("legal_with_free_seat") is True for row in excluded))
        raise _PeerRouteRefused(f"no peer writer available: {detail}", no_writer=no_writer, seat_wait=seat_wait)
    if "--codex-rewrite" not in cmd:
        return
    reason = doc.get("reason")
    if isinstance(reason, str) and reason in _NO_LEGAL_WRITER:
        placement = cmd[cmd.index("--placement") + 1] if "--placement" in cmd else None
        raise _unavailable(placement, config_dir, detail)
    raise ReviewNeedsHuman(f"no stronger writer available: {detail}")


def _last_rejected_writer(events, node):
    rejection = dispatch.last_rework(events, node)
    if rejection is None:
        return None
    previous = events[:events.index(rejection)]
    completed = dispatch.replay_ledger_nodes(previous).get(node, {})
    submitted, _, _ = dispatch.latest_node(previous, node)
    if (completed.get("unknown_submitted") or not completed.get("completed_family")
            or completed.get("completed_fence") != rejection.get("fence")
            or submitted.get("fence") != rejection.get("fence")
            or submitted.get("attempt") != rejection.get("attempt")):
        return None
    writer = dict(family=completed["completed_family"], model=completed.get("completed_model"),
                  effort=submitted.get("effort"))
    return writer if all(isinstance(value, str) and value.strip() for value in writer.values()) else None


def peer_route_fields(events, node, result, exclusions):
    """Describe a peer choice made under the same claim lock as the route event."""
    rejected = _last_rejected_writer(events, node)
    if rejected is None or rejected["family"] not in exclusions:
        return {}
    return {"step": "peer", "rejected_writer": rejected,
            "chosen_writer": {field: result[field] for field in _WRITER_FIELDS}}


def round_one_route_fields(min_tier):
    # The existing route state field records the floor, independently of the chosen model's tier.
    return {"state": _WRITER_MIN_TIER_PREFIX + min_tier}


def round_one_min_tier(events, node):
    """Keep the strictest minimum recorded on a successful route in round one."""
    tiers = []
    for event in events:
        if event.get("node") != node:
            continue
        if event.get("type") == "reject" and event.get("reason") == "review_rework":
            break
        if event.get("type") == "route" and event.get("reason") == "routed":
            state = event.get("state")
            if isinstance(state, str) and state.startswith(_WRITER_MIN_TIER_PREFIX):
                tier = state[len(_WRITER_MIN_TIER_PREFIX):]
                if tier in route.COMPLEXITY_ORDER:
                    tiers.append(tier)
    return max(tiers, key=route.COMPLEXITY_ORDER.__getitem__, default=None)


def review_route_step(events, writer, node):
    route_index, selection = dispatch.latest_route_event(events, writer)
    submitted, _, _ = dispatch.latest_node(events, writer)
    if (selection and selection.get("step") == "peer"
            and selection.get("fence") == submitted.get("fence")):
        round_number = 1 + sum(event.get("node") == writer and event.get("type") == "reject"
                               and event.get("reason") == "review_rework" for event in events[:route_index])
        return f"route {node} (peer round {round_number})"
    return f"route {node}"


def seat_wait_recovery(events, node, state=None):
    """Whether a proved peer seat wait permits the writer receipt to be retried."""
    if isinstance(state, dict) and state.get("status") == state.get("escalation") == "needs_human":
        return False
    return any(
        event.get("node") == node
        and event.get("type") == "supervisor_message"
        and event.get("status") == "waiting"
        and isinstance(event.get("reason"), str)
        and event["reason"].endswith(":peer_seat_wait")
        for event in events
    )


def _peer_route_waited(events, node, decision):
    if not (isinstance(decision, dict) and decision.get("placement")
            and decision.get("step") == "peer"):
        return False
    attempt, fence = decision.get("attempt"), decision.get("fence")
    return any(
        event.get("node") == node
        and event.get("type") == "supervisor_message"
        and event.get("status") == "waiting"
        and isinstance(event.get("reason"), str)
        and event["reason"].endswith(":peer_seat_wait")
        and (attempt is None or event.get("attempt") == attempt)
        and (fence is None or event.get("fence") == fence)
        for event in events
    )


def _submitted_family(event):
    return (accept_policy.normalize_family(event.get("family"))
            or accept_policy.infer_family_from_model(event.get("model")))


def _has_submitted_family(events, node, family):
    return any(
        event.get("node") == node
        and event.get("type") == "submit"
        and event.get("status") in (None, "submitted")
        and event.get("state") in (None, "submitted")
        and _submitted_family(event) == family
        for event in events
    )


def _try_claude_first(request, events, node, rejected):
    if (rejected is None or rejected["family"] == _CLAUDE_FAMILY
            or _has_submitted_family(events, node, _CLAUDE_FAMILY)):
        return None
    try:
        candidate = request(*_CLAUDE_EXCLUDE_FLAGS, wait=0)
    except ReviewNeedsHuman:
        return None
    placement = candidate.get("placement")
    if isinstance(placement, str) and placement.strip() and candidate.get("family") == _CLAUDE_FAMILY:
        return candidate
    return None


def writer_decision(decision, base, node, placement, rewrite, env, config_dir, status_cmd, *,
                    run_json, capacity_wait, wait_lock, events, step):
    cmd = [*base, "route", node]
    if placement is not None:
        cmd.extend(("--placement", placement))

    def request(*flags, wait=None):
        response = run_json([*cmd, *flags], env, config_dir, step, status_cmd,
                            capacity_wait=capacity_wait() if wait is None else wait, wait_lock=wait_lock)
        return response.get("decision") or {}

    if not rewrite:
        return decision if decision.get("placement") else request()
    retry_peer = _peer_route_waited(events, node, decision)
    if decision.get("placement") and decision.get("step") == "peer" and not retry_peer:
        return decision
    if retry_peer:
        decision = {}
    rejected = _last_rejected_writer(events, node)
    if not decision.get("placement"):
        claude = _try_claude_first(request, events, node, rejected)
        if claude is not None:
            return claude
    if retry_peer or (rejected is not None and rejected["family"] == "openai") or "openai" in _rejected_families(events, node):
        # A codex rewrite would route a rejected family again, so go straight to a peer.
        return _peer_decision(request, events, node, rejected, placement, None)
    try:
        if not decision.get("placement"):
            decision = request("--codex-rewrite")
        if decision.get("family") == "openai" and decision.get("agent") == "codex":
            return decision
        raise _unavailable(placement, config_dir)
    except StrongerWriterUnavailable as stronger:
        return _peer_decision(request, events, node, rejected, placement, stronger)


def _review_round(events, node):
    return 1 + sum(event.get("node") == node and event.get("type") == "reject"
                   and event.get("reason") == "review_rework" for event in events)


def _rejected_families(events, node):
    """Families of this node's writers already rejected for rework, oldest first."""
    submitted = {event.get("fence"): _submitted_family(event) for event in events
                 if event.get("node") == node and event.get("type") == "submit"}
    families = (submitted.get(event.get("fence")) for event in events
                if event.get("node") == node and event.get("type") == "reject"
                and event.get("reason") == "review_rework")
    return list(dict.fromkeys(family for family in families if family))


def _peer_exclusions(events, node, rejected):
    """Prefer a family no earlier round rejected, then any family other than the last rejected one."""
    last = rejected["family"]
    prior = [family for family in _rejected_families(events, node) if family != last]
    return [[*prior, last], [last]] if prior else [[last]]


def _peer_decision(request, events, node, rejected, placement, stronger):
    round_number = _review_round(events, node)
    excluded = [rejected["family"]] if rejected is not None else []
    try:
        if rejected is None:
            raise _PeerRouteRefused("no peer writer available: rejected writer identity unavailable")
        options = _peer_exclusions(events, node, rejected)
        for index, excluded in enumerate(options):
            flags = [flag for family in excluded for flag in (EXCLUDE_WRITER_FAMILY, family)]
            last = index + 1 == len(options)
            try:
                # Each choice waits for capacity that can clear, so a transient cap on the preferred
                # family never hands the round to a fallback; only a route without a legal writer
                # in that choice falls through.
                decision = request(*flags)
            except _PeerRouteRefused as refused:
                if last or not refused.no_writer:
                    raise
                continue
            if not decision.get("placement") or decision.get("family") in excluded:
                raise _PeerRouteRefused("no peer writer available: invalid peer route")
            return decision
        raise _PeerRouteRefused("no peer writer available")
    except _PeerRouteRefused as peer:
        scope = (f"round {round_number} rewrite excluding writer family "
                 f"{', '.join(excluded) if excluded else '(unknown)'}")
        reason = f"{peer} ({scope})" if stronger is None else f"{stronger}. {peer} ({scope})"
        raise StrongerWriterUnavailable(reason, placement, seat_wait=peer.seat_wait) from peer


def _keeps_review_open(error, deadline):
    """Whether the stop is a pure seat wait that ended before the driver's review deadline."""
    if not (isinstance(error, StrongerWriterUnavailable) and error.seat_wait):
        return False
    try:
        accept_policy.review_time_remaining(deadline)
    except ReviewNeedsHuman:
        return False
    return True


def stop_review(path, state, error, status_cmd, fail, deadline=None):
    if _keeps_review_open(error, deadline):
        # The saved state stays as it is, so the next resume asks for a writer of the same round.
        return fail(str(error), status_cmd, rc=20)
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
    return _writer_stop(state) and placement != state[_PLACEMENT_AT_STOP]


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
                     "new_placement": placement or "(unset)"}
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
