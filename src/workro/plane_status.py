"""Project lane availability and plane usage from the dispatch ledger."""

from pathlib import Path

from . import accept, dispatch, policy, route
from .export import _parse_timestamp


TRIAL_SECONDS = 24 * 60 * 60
COOLDOWN_SECONDS = 60 * 60
# Pre-submit refusals made locally or by the scheduler before any VM or lane work: they say
# nothing about the lane's health, so they must not start a trial cooldown.
_LOCAL_REFUSAL_REASONS = frozenset({"stale_fence_at_submit", "workro_inflight_cap", "lane_cooldown", "lane_paused"})
_AMBIGUOUS_VERIFY_EXIT_CODES = frozenset({124, 126, 127})


def _reason_head(reason):
    if not isinstance(reason, str):
        return ""
    return reason.split(":", 1)[0]


def _ordinary_test_exit_code(code):
    if type(code) is not int or not -255 <= code <= 255 or code == 0:
        return False
    if code in _AMBIGUOUS_VERIFY_EXIT_CODES or code < 0 or code >= 128:
        return False
    return True


def _vm_free_clear_red_test(event):
    """A vm_free vm_accept receipt that ran verify and failed only on ordinary test exits."""
    if (event.get("type") != "receipt" or event.get("status") != "failed"
            or event.get("node_type") != "vm_accept" or event.get("placement") != "vm_free"):
        return False
    if _reason_head(event.get("reason")) != "verify_failed":
        return False
    results = event.get("verification_results")
    if not isinstance(results, list) or not results:
        return False
    saw_red_test = False
    for result in results:
        if not isinstance(result, dict):
            return False
        code = result.get("exit_code")
        if code == 0:
            continue
        if _ordinary_test_exit_code(code):
            saw_red_test = True
        else:
            return False
    return saw_red_test


def _timestamp(value):
    """Parse a timestamp, treating numbers too large to convert to float as invalid."""
    try:
        return _parse_timestamp(value)
    except OverflowError:
        return None


def plane_counts(events):
    counts = dispatch.count_inflight_dispatches_by_plane(events)
    return {plane: counts.get(plane, 0) for plane in ("local", "remote", "vm", "cloud")}


def _activation_times(state_dir, lanes, now):
    """Remember enable transitions under the ledger lock, retaining pre-existing live lanes."""
    path = Path(state_dir, "lane-activation.json")
    prior = policy.read_optional_config_object(path)
    previous = prior.get("enabled", {})
    if not isinstance(previous, dict) or any(type(value) not in (int, float) or _timestamp(value) is None for value in previous.values()):
        raise ValueError("invalid lane activation state")
    enabled = {}
    for row in lanes:
        if row.get("status") != "live" or row.get("paused"):
            continue
        lane = row["id"]
        pause = _timestamp(row.get("paused_until"))
        start = previous.get(lane, now if prior else 0)
        enabled[lane] = max(start, pause.timestamp()) if pause else start
    if prior != {"enabled": enabled}:
        accept.write_json(path, {"enabled": enabled})
    return enabled


def _local_refusal(event):
    if event.get("type") != "receipt" or event.get("status") != "submit_not_started":
        return False
    reason = event.get("reason")
    return isinstance(reason, str) and reason.split(":", 1)[0] in _LOCAL_REFUSAL_REASONS


def lane_limits(events, lanes, now, *, enabled=None):
    """Restart the 24-hour trial on breaker expiry or after a trial failure."""
    starts, bindings = dict(enabled or {}), {}
    for row in lanes:
        pause = _timestamp(row.get("paused_until"))
        if pause:
            starts[row["id"]] = max(starts.get(row["id"], 0), pause.timestamp())
    for event in events:
        kind = event.get("type")
        key = (event.get("node"), event.get("fence"), event.get("attempt"))
        lane = event.get("lane") or bindings.get(key) or event.get("placement")
        if not lane:
            continue
        if kind in ("route", "submit"):
            bindings[key] = lane
        if kind not in ("receipt", "submit", "unknown_submitted"):
            continue
        stamp = _timestamp(event.get("timestamp"))
        if stamp is None:
            continue
        instant = stamp.timestamp()
        if dispatch._is_open_submit(event):
            starts.setdefault(lane, instant)
        elif _local_refusal(event):
            continue
        elif _vm_free_clear_red_test(event):
            continue
        elif kind == "unknown_submitted" or (kind == "receipt" and event.get("status") in ("failed", "before_submit_point", "submit_not_started")):
            start = starts.get(lane, instant)
            if start <= instant < start + TRIAL_SECONDS:
                starts[lane] = instant + COOLDOWN_SECONDS
    limits = {}
    for row in lanes:
        lane = row["id"]
        start = starts.get(lane, now)
        if row.get("paused") or start > now or (row.get("paused_until") is not None and not _timestamp(row["paused_until"])):
            limits[lane] = 0
        elif now < start + TRIAL_SECONDS:
            limits[lane] = 1
    return limits


def routing_config(config, events, now, state_dir):
    limits = config.get("limits", {})
    caps, valid = route._parse_inflight_cap_map(limits, route.LANE_INFLIGHT_CAP_KEY, min_val=0)
    if not valid or not isinstance(limits, dict):
        return config
    lanes = config.get("lanes", {}).get("lanes", [])
    enabled = _activation_times(state_dir, lanes, now)
    gates = lane_limits(events, lanes, now, enabled=enabled)
    for lane, cap in gates.items():
        if cap:
            caps[lane] = min(caps.get(lane, cap), cap)
    available = [dict(row, paused=True) if gates.get(row["id"]) == 0 else row for row in lanes]
    return {**config, "limits": {**limits, route.LANE_INFLIGHT_CAP_KEY: caps},
            "lanes": {**config["lanes"], "lanes": available}}


def dispatch_block(events, decision, now, state_dir):
    lane = decision.get("lane")
    doc, error = dispatch._policy_doc("lanes.json")
    if error or not lane:
        return None
    rows = doc.get("lanes")
    if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("id"), str) for row in rows):
        return "invalid_lanes_config"
    enabled = _activation_times(state_dir, rows, now)
    cap = lane_limits(events, rows, now, enabled=enabled).get(lane)
    inflight, unknown = dispatch._resolve_inflight_entries(events)
    if any(item["node"] == decision["node"] for item in inflight):
        return None
    if cap == 0:
        return "lane_cooldown"
    if cap and (any(item["resolved_lane"] == lane for item in inflight) or any(bound == lane for _, bound in unknown.values())):
        return "workro_inflight_cap"
    return None
