"""Route a stronger writer and reopen that round after a placement change."""
import json
from pathlib import Path
import subprocess
import sys
import weakref

from . import accept_policy, dispatch, ledger, policy, readings, route
from .accept_policy import ReviewNeedsHuman
from .model_lineage import infer_family_from_model
from .types import VALID_FAMILIES


_CAPACITY_REASONS = frozenset({"plane_inflight_cap", "lane_inflight_cap", "workro_inflight_cap", "local_busy"})
_NO_LEGAL_WRITER = frozenset({"no_legal_candidate", "all_lanes_failed", "data_level_local_only"})
_CLAUDE_FAMILY = "anthropic"
_CODEX_REWRITE = "--codex-rewrite"
_PLACEMENT_AT_STOP = "stronger_writer_placement"
_REROUTE_REASON = "implement_placement_changed"
EXCLUDE_WRITER_FAMILY = "--exclude-writer-family"
_WRITER_FIELDS = ("family", "model", "effort")
_WRITER_MIN_TIER_PREFIX = "writer_min_tier:"
# Each drive of a node has its own capacity_wait callable; a drive gets its recorded route back only once.
_RESUMED_DRIVES = weakref.WeakSet()


class StrongerWriterUnavailable(ReviewNeedsHuman):
    refusal = None

    def __init__(self, reason, placement):
        super().__init__(reason)
        self.placement = placement


class _ReplayWriterStop(ReviewNeedsHuman):
    pass


class _PeerRouteRefused(ReviewNeedsHuman):
    refusal = None  # The route command's answer, only when it found no legal writer for this choice.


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
    peer = EXCLUDE_WRITER_FAMILY in cmd
    if not peer and _CODEX_REWRITE not in cmd:
        return
    reason = doc.get("reason")
    no_legal_writer = isinstance(reason, str) and reason in _NO_LEGAL_WRITER
    if peer:
        error = _PeerRouteRefused(f"no peer writer available: {detail}")
    elif no_legal_writer:
        placement = cmd[cmd.index("--placement") + 1] if "--placement" in cmd else None
        error = _unavailable(placement, config_dir, detail)
    else:
        raise ReviewNeedsHuman(f"no stronger writer available: {detail}")
    if no_legal_writer:
        error.refusal = doc
    raise error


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


def writer_decision(decision, base, node, placement, rewrite, env, config_dir, status_cmd, *,
                    run_json, capacity_wait, wait_lock, events, step):
    cmd = [*base, "route", node]
    if placement is not None:
        cmd.extend(("--placement", placement))

    def request():
        response = run_json(cmd, env, config_dir, step, status_cmd,
                            capacity_wait=capacity_wait(), wait_lock=wait_lock)
        return response.get("decision") or {}

    if not rewrite:
        return decision if decision.get("placement") else request()
    if not decision.get("placement") and placement is not None and capacity_wait not in _RESUMED_DRIVES:
        # The driver drops the recorded route whenever a pin is given.
        _RESUMED_DRIVES.add(capacity_wait)
        decision = _recorded_route(events, node, placement, config_dir)
    recorded = bool(decision.get("placement"))
    if recorded and decision.get("step") == "peer":
        return decision
    rejected = _last_rejected_writer(events, node)
    # A choice is the list of families it excludes; None is the codex rewrite.
    choices, stronger = [], None
    if not recorded and rejected is not None and _claude_can_write(events, node, config_dir):
        choices.append(sorted(VALID_FAMILIES - {_CLAUDE_FAMILY}))
    # A codex rewrite would route a rejected openai family again.
    if rejected is None or rejected["family"] != "openai":
        if not recorded:
            choices.append(None)
        elif _is_codex(decision):
            return decision
        else:
            stronger = _unavailable(placement, config_dir)
    if rejected is not None:
        choices.extend(_peer_exclusions(events, node, rejected))
    return _ask_in_turn(choices, stronger, cmd, events, node, placement, env, config_dir, status_cmd,
                        run_json=run_json, capacity_wait=capacity_wait, wait_lock=wait_lock, step=step)


def _is_codex(decision):
    return decision.get("family") == "openai" and decision.get("agent") == "codex"


def _recorded_route(events, node, placement, config_dir):
    """The undispatched route of the node's open claim if it satisfies the pin, else an empty decision."""
    claim = dispatch.latest_scheduler_claim_index(events, node)
    tail = [event for event in events[claim + 1:] if event.get("node") == node] if claim >= 0 else []
    index, recorded = dispatch.latest_route_event(tail, node)
    if (not recorded or not recorded.get("placement")
            or not (recorded.get("step") == "peer" or _is_codex(recorded))
            or any(event.get("type") in ("release", "reject") for event in tail)
            or any(event.get("type") in ("submit", "receipt", "unknown_submitted") for event in tail[index + 1:])):
        return {}
    try:
        lanes = policy.read_config_object(Path(config_dir, "lanes.json"))
    except policy.ConfigFileError:
        return {}
    return {} if route.check_route_satisfies_constraint(recorded, placement, lanes) else recorded


def _writer_family(submit):
    return accept_policy.normalize_family(submit.get("family")) or infer_family_from_model(submit.get("model"))


def _claude_can_write(events, node, config_dir):
    """True when no submitted round of this node is Claude's and the routing config rates a Claude writer."""
    if any(event.get("node") == node and event.get("type") == "submit"
           and _writer_family(event) == _CLAUDE_FAMILY for event in events):
        return False
    try:
        ratings = policy.read_config_object(Path(config_dir, "routing.json")).get("ratings")
    except policy.ConfigFileError:
        return True
    return not isinstance(ratings, list) or any(
        isinstance(rating, dict) and rating.get("task_type") == "implement"
        and accept_policy.normalize_family(rating.get("family")) == _CLAUDE_FAMILY for rating in ratings)


def _review_round(events, node):
    return 1 + sum(event.get("node") == node and event.get("type") == "reject"
                   and event.get("reason") == "review_rework" for event in events)


def _rejected_families(events, node):
    """Families of this node's writers already rejected for rework, oldest first."""
    submitted = {event.get("fence"): _writer_family(event) for event in events
                 if event.get("node") == node and event.get("type") == "submit"}
    families = (submitted.get(event.get("fence")) for event in events
                if event.get("node") == node and event.get("type") == "reject"
                and event.get("reason") == "review_rework")
    return list(dict.fromkeys(family for family in families if family))


def _peer_exclusions(events, node, rejected):
    excluded = [rejected["family"]]
    if rejected["family"] == "openai":
        # Prefer a family no earlier round used, then any family other than the rejected one.
        prior = [family for family in _rejected_families(events, node) if family != "openai"]
        if prior:
            return [[*prior, "openai"], excluded]
    return [excluded]


def _ask_in_turn(choices, stronger, cmd, events, node, placement, env, config_dir, status_cmd, *,
                 run_json, capacity_wait, wait_lock, step):
    """Ask every choice once per turn; pause between turns only while a refused choice can still clear."""
    peer, excluded = _PeerRouteRefused("no peer writer available: rejected writer identity unavailable"), []

    def choice_cmd(families):
        flags = [_CODEX_REWRITE] if families is None else [
            flag for family in families for flag in (EXCLUDE_WRITER_FAMILY, family)]
        return [*cmd, *flags]

    def turn(turn_cmd, _env):
        nonlocal stronger, peer, excluded
        refusals = []
        for families in choices:
            try:
                doc = run_json(choice_cmd(families), env, config_dir, step, status_cmd, capacity_wait=0)
                decision = doc.get("decision") or {}
                if families is None:
                    if not _is_codex(decision):
                        raise _unavailable(placement, config_dir)
                elif not decision.get("placement") or decision.get("family") not in VALID_FAMILIES - set(families):
                    raise _PeerRouteRefused("no peer writer available: invalid peer route")
                return subprocess.CompletedProcess(turn_cmd, 0, json.dumps(doc), "")
            except StrongerWriterUnavailable as error:
                stronger, refusal = error, error.refusal or {"reason": "no_legal_candidate"}
            except _PeerRouteRefused as error:
                peer, excluded, refusal = error, families, error.refusal
                if refusal is None:
                    # This answer is not about the choice of a writer, so no other choice is asked.
                    raise
            refusals.append(refusal)
        # run_json pauses and starts the next turn only for a refusal that can clear.
        shown = next((doc for doc in refusals if doc.get("reason") == "no_legal_candidate"
                      and capacity_exclusion_can_clear(doc.get("excluded") or (), config_dir)), refusals[-1])
        return subprocess.CompletedProcess(turn_cmd, 1, json.dumps(shown), "")

    try:
        if not choices:
            raise peer
        return run_json(choice_cmd(choices[-1]), env, config_dir, step, status_cmd, capacity_wait=capacity_wait(),
                        wait_lock=wait_lock, invoke=turn)["decision"]
    except (StrongerWriterUnavailable, _PeerRouteRefused):
        scope = (f"round {_review_round(events, node)} rewrite excluding writer family "
                 f"{', '.join(excluded) if excluded else '(unknown)'}")
        reason = f"{peer} ({scope})" if stronger is None else f"{stronger}. {peer} ({scope})"
        raise StrongerWriterUnavailable(reason, placement) from peer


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
