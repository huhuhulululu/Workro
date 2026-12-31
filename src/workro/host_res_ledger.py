"""Read-only ledger scanning, attempt settlement, cleanup detection, and reconciliation helpers.

Extracted from :mod:`workro.host_reservations`. All cross-module and stdlib lookups resolve
through :func:`_hr_attr` so monkeypatches applied to :mod:`workro.host_reservations` (or
directly to this module) apply identically.
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import fcntl
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
import threading
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, Union

from .ledger import EVENT_TYPES, is_append_fragment
from .notify import needs_resend
from .orca_probe import is_valid_dispatch_id
from .route import _plane_of
from .scheduler_graph import (
    CONFIRMED_WORKER_RELEASE_STATUSES,
    classify_bound_receipt,
    is_needs_human_receipt,
    is_unconfirmed_writer_receipt,
)

_MAX_LEDGER_SUMMARY_CACHE = 2048
_MAX_LEDGER_EVENTS_CACHE = 256
_DEFAULT_LOCK_TIMEOUT_S = 5.0

_CONFIRMED_RELEASES = tuple(CONFIRMED_WORKER_RELEASE_STATUSES)
_LOCAL_LANE_NAMES = frozenset({"local_orca_worker", "local_audit", "local_non_repo"})
_ENTRY_ENGINE_RE = re.compile(r"engine(?:-w[1-9][0-9]*)?")


@dataclass(frozen=True)
class _LedgerSummary:
    sig: Optional[Tuple[int, int, int, int, int]]
    event_count: int
    unsettled_host_seats: Tuple[Tuple[str, Dict[str, Any]], ...]
    unsettled_reconcile: Tuple[Dict[str, Any], ...]
    has_write_ahead_claim: bool = False
    max_active_claim_lease_until: float = 0.0
    ledger_prs: Tuple[int, ...] = ()
    has_operator_override: bool = False


_EMPTY_LEDGER_SUMMARY = _LedgerSummary(
    sig=None,
    event_count=0,
    unsettled_host_seats=(),
    unsettled_reconcile=(),
)
_LEDGER_CACHE_LOCK = threading.Lock()
_LEDGER_SUMMARY_CACHE: "OrderedDict[Tuple[str, bool], _LedgerSummary]" = OrderedDict()
_LEDGER_EVENTS_CACHE: "OrderedDict[Tuple[str, bool], Tuple[Tuple[int, int, int, int, int], Tuple[Dict[str, Any], ...]]]" = OrderedDict()

_RegistryLedgers = Dict[str, Union[List[Dict[str, Any]], _LedgerSummary]]


@dataclass
class _WorkerAnswers:
    entries: Mapping[str, Mapping[str, Any]]  # all reservations from the first read
    exited: Dict[str, Optional[bool]]  # queried workers only, None for an unreadable observation


_MISSING = object()
_LOCAL_DEFAULTS: Dict[str, Any] = {}


def _hr_attr(name: str) -> Any:
    """Resolve a symbol through ``workro.host_reservations`` when loaded so monkeypatches apply."""
    mod_name = f"{__package__}.host_reservations" if __package__ else "workro.host_reservations"
    hr_mod = sys.modules.get(mod_name)
    local_val = globals().get(name, _MISSING)
    if hr_mod is not None:
        hr_val = getattr(hr_mod, name, _MISSING)
        if hr_val is not _MISSING:
            orig = _LOCAL_DEFAULTS.get(name, _MISSING)
            if orig is not _MISSING and hr_val is orig and local_val is not _MISSING and local_val is not orig:
                return local_val
            return hr_val
    if local_val is not _MISSING:
        return local_val
    from . import host_reservations as hr_mod_lazy
    return getattr(hr_mod_lazy, name)


def _is_non_submitted_unknown_marker(ev: Mapping[str, Any]) -> bool:
    """True for routing-only unknown_submitted markers where no worker was ever submitted."""
    return (
        ev.get("type") == "unknown_submitted"
        and ev.get("reason") == "needs_human: no_eligible_review_lane"
    )


def _is_unknown_receipt(ev: Mapping[str, Any]) -> bool:
    return ev.get("type") == "receipt" and (
        ev.get("status") == "unknown" or ev.get("state") in ("unknown", "unknown_submitted")
    )


def _stat_sig(st: os.stat_result) -> Tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def _ledger_lstat(ledger_file: str) -> Optional[os.stat_result]:
    os_mod = _hr_attr("os")
    stat_mod = _hr_attr("stat")
    err_cls = _hr_attr("HostReservationError")
    try:
        st = os_mod.lstat(ledger_file)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise err_cls(f"cannot read ledger {ledger_file}: {exc}", code="ledger_unreadable") from exc
    if stat_mod.S_ISLNK(st.st_mode) or not stat_mod.S_ISREG(st.st_mode):
        raise err_cls(f"ledger must be a regular file: {ledger_file}", code="ledger_unreadable")
    return st


def _read_ledger_events_with_meta(
    state_dir: str, *, ignore_fragment: bool = False,
) -> Tuple[List[Dict[str, Any]], Optional[os.stat_result], bool]:
    """Read state_dir/ledger.jsonl strictly read-only without acquiring ledger flock.

    Returns ``(events, stable_stat_or_None, had_fragment)``. ``stable_stat`` is populated only when
    the file's size and mtime did not change during the read and no torn fragment was trimmed.
    """
    os_mod = _hr_attr("os")
    stat_mod = _hr_attr("stat")
    io_mod = _hr_attr("io")
    json_mod = _hr_attr("json")
    err_cls = _hr_attr("HostReservationError")
    is_fragment_fn = _hr_attr("is_append_fragment")
    stat_sig_fn = _hr_attr("_stat_sig")
    reject_const_fn = _hr_attr("_reject_json_constant")
    event_types = _hr_attr("EVENT_TYPES")

    ledger_file = os_mod.path.join(state_dir, "ledger.jsonl")
    flags = os_mod.O_RDONLY | getattr(os_mod, "O_NOFOLLOW", 0) | getattr(os_mod, "O_NONBLOCK", 0)
    try:
        fd = os_mod.open(ledger_file, flags)
    except FileNotFoundError:
        return [], None, False
    except OSError as exc:
        raise err_cls(f"cannot read ledger {ledger_file}: {exc}", code="ledger_unreadable") from exc

    had_fragment = False
    stable_st: Optional[os.stat_result] = None
    try:
        st_before = os_mod.fstat(fd)
        if not stat_mod.S_ISREG(st_before.st_mode):
            raise err_cls(f"ledger must be a regular file: {ledger_file}", code="ledger_unreadable")
        with os_mod.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read()
            st_after = os_mod.fstat(fh.fileno())
        raw_len = len(data)
        tail = data.rpartition(b"\n")[2]
        if ignore_fragment and tail and is_fragment_fn(tail):
            had_fragment = True
            data = data[:-len(tail)]
        lines = io_mod.StringIO(data.decode("utf-8"), newline=None).readlines()
        if (
            not had_fragment
            and stat_sig_fn(st_before) == stat_sig_fn(st_after)
            and st_after.st_size == raw_len
        ):
            stable_st = st_after
    except (OSError, UnicodeDecodeError) as exc:
        raise err_cls(f"failed reading ledger {ledger_file}: {exc}", code="ledger_unreadable") from exc
    finally:
        if fd >= 0:
            os_mod.close(fd)

    events: List[Dict[str, Any]] = []
    for lineno, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json_mod.loads(line, parse_constant=reject_const_fn)
        except (ValueError, RecursionError) as exc:
            raise err_cls(f"corrupt JSONL at line {lineno} of {ledger_file}: {exc}", code="ledger_unreadable") from exc
        if not isinstance(obj, dict):
            raise err_cls(f"non-dict ledger line at {lineno} of {ledger_file}", code="ledger_unreadable")
        ev_type = obj.get("type")
        if not isinstance(ev_type, str) or ev_type not in event_types:
            raise err_cls(f"unknown ledger event type at line {lineno} of {ledger_file}", code="ledger_unreadable")
        events.append(obj)
    return events, stable_st, had_fragment


def _read_ledger_events_readonly(state_dir: str, *, ignore_fragment: bool = False) -> List[Dict[str, Any]]:
    """Read state_dir/ledger.jsonl strictly read-only without acquiring ledger flock.

    ``ignore_fragment`` drops a last line that an unfinished append left without its newline.
    Uses a stat-validated in-process cache keyed by ``(path, dev, ino, mtime_ns, ctime_ns, size)``.
    """
    os_mod = _hr_attr("os")
    stat_sig_fn = _hr_attr("_stat_sig")
    cache_lock = _hr_attr("_LEDGER_CACHE_LOCK")
    events_cache = _hr_attr("_LEDGER_EVENTS_CACHE")
    max_events_cache = _hr_attr("_MAX_LEDGER_EVENTS_CACHE")

    ledger_file = os_mod.path.join(state_dir, "ledger.jsonl")
    st = _hr_attr("_ledger_lstat")(ledger_file)
    if st is None:
        return []
    sig = stat_sig_fn(st)
    cache_key = (ledger_file, bool(ignore_fragment))
    with cache_lock:
        cached = events_cache.get(cache_key)
        if cached is not None and cached[0] == sig:
            events_cache.move_to_end(cache_key)
            return [dict(ev) for ev in cached[1]]

    events, stable_st, had_fragment = _hr_attr("_read_ledger_events_with_meta")(state_dir, ignore_fragment=ignore_fragment)
    if stable_st is not None and not had_fragment:
        frozen = tuple(dict(ev) for ev in events)
        with cache_lock:
            events_cache[cache_key] = (stat_sig_fn(stable_st), frozen)
            events_cache.move_to_end(cache_key)
            while len(events_cache) > max_events_cache:
                events_cache.popitem(last=False)
    return events


_DEFAULT_READ_LEDGER_EVENTS_READONLY = _read_ledger_events_readonly


def _event_task_id(ev: Mapping[str, Any]) -> Optional[str]:
    graph = ev.get("graph")
    if isinstance(graph, str) and graph:
        return graph
    feature = ev.get("feature")
    if isinstance(feature, str) and feature:
        return feature
    return None


def _event_candidate_tokens(ev: Mapping[str, Any]) -> Set[str]:
    is_strict_int = _hr_attr("_is_strict_int")
    tokens: Set[str] = set()
    sample_ref = ev.get("sample_ref")
    if isinstance(sample_ref, str) and sample_ref:
        tokens.add(sample_ref)
    node = ev.get("node")
    attempt = ev.get("attempt")
    task_id = _hr_attr("_event_task_id")(ev)
    if isinstance(node, str) and node:
        tokens.add(node)
        if is_strict_int(attempt) and attempt >= 1:
            tokens.add(f"{node}:{attempt}")
            tokens.add(f"{node}/{attempt}")
            if task_id:
                tokens.add(f"{task_id}:{node}:{attempt}")
                tokens.add(f"{task_id}/{node}/{attempt}")
    return tokens


def _entry_matches_event(
    entry: Mapping[str, Any], ev: Mapping[str, Any], *, require_fence: bool, observation: bool = True,
) -> bool:
    is_strict_int = _hr_attr("_is_strict_int")
    entry_fence = entry["fence"]
    ev_fence = ev.get("fence")
    if require_fence:
        if not is_strict_int(ev_fence) or ev_fence != entry_fence:
            return False
    elif (ev_fence is not None or entry_fence != 1) and (not is_strict_int(ev_fence) or ev_fence != entry_fence):
        return False

    e_did = entry.get("dispatch_id")
    e_node = entry.get("node_id")
    e_task = entry.get("task_id")
    e_att = entry.get("attempt_id")

    if e_did is not None or e_node is not None:
        if e_did is not None and ev.get("sample_ref") != e_did and (not observation or ev.get("sample_ref") is not None):
            return False
        if e_node is not None and ev.get("node") != e_node:
            return False
        if e_att is not None and ev.get("attempt") != e_att and (not observation or ev.get("attempt") is not None):
            return False
        ev_task = _hr_attr("_event_task_id")(ev)
        if e_task is not None and ev_task is not None and ev_task != e_task:
            return False
        return True

    return entry["attempt_token"] in _hr_attr("_event_candidate_tokens")(ev)


def _is_local_placement(raw_placement: Any, raw_lane: Any, route_placement: Optional[str]) -> bool:
    local_lanes = _hr_attr("_LOCAL_LANE_NAMES")
    if isinstance(route_placement, str) and route_placement.strip():
        rp = route_placement.strip()
        return rp == "local" or rp in local_lanes or rp.startswith("local_")
    if isinstance(raw_placement, str) and raw_placement.strip():
        pl = raw_placement.strip()
        if pl == "local" or pl in local_lanes or pl.startswith("local_"):
            return True
        if isinstance(raw_lane, str) and raw_lane.strip():
            return False
        low = pl.lower()
        return not any(tok in low for tok in ("cloud", "vm", "remote"))
    if isinstance(raw_lane, str) and raw_lane.strip():
        ln = raw_lane.strip()
        if ln == "local" or ln in local_lanes or ln.startswith("local_"):
            return True
        low = ln.lower()
        return not any(tok in low for tok in ("cloud", "vm", "remote"))
    return True


def _ledger_event_host_pool(ev: Mapping[str, Any], route_placement: Optional[str]) -> Tuple[str, str]:
    raw_pl = ev.get("placement")
    raw_ln = ev.get("lane")
    if _hr_attr("_is_local_placement")(raw_pl, raw_ln, route_placement):
        return "local", "local"
    eff_pl = (
        route_placement.strip()
        if isinstance(route_placement, str) and route_placement.strip()
        else (raw_pl.strip() if isinstance(raw_pl, str) and raw_pl.strip() else str(raw_ln).strip())
    )
    plane = _hr_attr("_plane_of")(eff_pl) or eff_pl
    return eff_pl, plane


def _is_explicit_terminal_receipt(ev: Mapping[str, Any], submit_ev: Optional[Mapping[str, Any]]) -> bool:
    if ev.get("type") != "receipt":
        return False
    state = ev.get("state")
    status = ev.get("status")
    if state == "before_submit_point" or status in ("before_submit_point", "backpressure"):
        return False
    if submit_ev is not None:
        if _hr_attr("is_unconfirmed_writer_receipt")(ev, submit_ev):
            return False
        if submit_ev.get("sample_ref") is not None:
            return _hr_attr("classify_bound_receipt")(ev, submit_ev) is not None
        sub_att = submit_ev.get("attempt")
        if sub_att is not None and ev.get("attempt") != sub_att:
            return False
    # No preceding submit with sample_ref (e.g. receipt-only record or submit timeout): require strict terminal shape.
    if state == "writer_unconfirmed":
        return False
    is_strict_int = _hr_attr("_is_strict_int")
    ec = ev.get("exit_code")
    if status == "completed" and state in (None, "completed") and is_strict_int(ec) and ec == 0:
        return True
    if _hr_attr("is_needs_human_receipt")(ev):
        return True
    if status == "failed" and state in (None, "failed") and is_strict_int(ec) and ec != 0:
        return True
    return False


def _is_pre_submit_terminal(ev: Mapping[str, Any]) -> bool:
    ev_type = ev.get("type")
    if ev_type == "dispatch_failed" and ev.get("status") == "pre_submit_failure":
        return True
    if ev_type == "receipt" and ev.get("state") == "before_submit_point":
        return ev.get("status") in ("submit_not_started", "before_submit_point", "backpressure")
    return False


def _same_attempt(first: Mapping[str, Any], second: Mapping[str, Any], *, observation: bool = False) -> bool:
    """Match ledger identity. Old observations may omit fields supplied by the submit."""
    if not _hr_attr("_is_canonical_token")(first.get("node")) or first.get("node") != second.get("node"):
        return False
    fields = ("attempt", "fence", "sample_ref")
    for name in fields:
        expected, actual = first.get(name), second.get(name)
        if expected != actual and expected is not None and (actual is not None or not observation):
            return False
    event_task_id = _hr_attr("_event_task_id")
    task, other_task = event_task_id(first), event_task_id(second)
    return task is None or other_task is None or task == other_task


@dataclass
class CompletedCleanup:
    submit_index: int
    receipt: Mapping[str, Any]
    released: bool = False


def completed_worker_cleanups(events: Sequence[Mapping[str, Any]]) -> Dict[int, CompletedCleanup]:
    """Index failed cleanups by their unknown row, keeping the original completed receipt.

    A verified stop after this sequence settles only the cleanup. Ordinary unknown attempts
    still require their own terminal receipt and attempt release.
    """
    if not any(ev.get("type") == "worker_release" and ev.get("status") == "release_failed" for ev in events):
        return {}
    is_canonical_token = _hr_attr("_is_canonical_token")
    valid_dispatch_id = _hr_attr("is_valid_dispatch_id")
    is_strict_int = _hr_attr("_is_strict_int")
    classify_receipt = _hr_attr("classify_bound_receipt")
    cleanup_cls = _hr_attr("CompletedCleanup")

    cleanups: Dict[int, CompletedCleanup] = {}
    submits: Dict[Tuple[Any, ...], int] = {}
    completed: Dict[Tuple[Any, ...], Mapping[str, Any]] = {}
    failed: Set[Tuple[Any, ...]] = set()
    pending: Dict[Tuple[Any, ...], CompletedCleanup] = {}
    for index, ev in enumerate(events):
        kind, status = ev.get("type"), ev.get("status")
        if kind not in ("submit", "receipt", "worker_release", "unknown_submitted"):
            continue
        node, graph, dispatch_id = ev.get("node"), ev.get("graph"), ev.get("sample_ref")
        attempt, fence = ev.get("attempt"), ev.get("fence")
        if not (is_canonical_token(node) and is_canonical_token(graph) and valid_dispatch_id(dispatch_id)
                and is_strict_int(attempt) and attempt > 0 and is_strict_int(fence) and fence > 0):
            continue
        key = (node, graph, attempt, fence, dispatch_id)
        if kind == "submit" and status == "submitted" and ev.get("state") in (None, "submitted"):
            submits[key] = index
            completed.pop(key, None)
            failed.discard(key)
            pending.pop(key, None)
        elif kind == "receipt" and key in submits:
            if classify_receipt(ev, events[submits[key]]) == "done":
                completed[key] = ev
                failed.discard(key)
        elif kind == "worker_release" and status == "release_failed" and key in completed:
            failed.add(key)
        elif kind == "unknown_submitted" and key in failed:
            cleanup = cleanup_cls(submits[key], completed[key])
            cleanups[index] = pending[key] = cleanup
            failed.remove(key)
        elif kind == "worker_release" and status == "stopped_and_released" and key in pending:
            if ev.get("command") == "proof:orca_worker_show":
                pending.pop(key).released = True
    return cleanups


def is_settled_cleanup(cleanups: Mapping[int, CompletedCleanup], index: int) -> bool:
    """Check an absolute ledger offset against the cleanup index for the same snapshot."""
    cleanup = cleanups.get(index)
    return cleanup is not None and cleanup.released


def replay_activity(
    events: Sequence[Mapping[str, Any]], *, start: int = 0,
) -> Iterator[Tuple[int, Mapping[str, Any]]]:
    """Omit verified cleanup markers using full-ledger offsets, even when replaying a suffix."""
    cleanups = _hr_attr("completed_worker_cleanups")(events)
    settled_cleanup = _hr_attr("is_settled_cleanup")
    rows = events[start:] if start else events
    for index, ev in enumerate(rows, start=start):
        if not settled_cleanup(cleanups, index):
            yield index, ev


def unknown_submitted_nodes(events: Sequence[Mapping[str, Any]]) -> Set[str]:
    """Nodes with an unknown submission in any attempt of this ledger snapshot."""
    return {
        ev["node"] for _, ev in _hr_attr("replay_activity")(events)
        if ev.get("type") == "unknown_submitted" and isinstance(ev.get("node"), str)
    }


def _activity_state(ev: Mapping[str, Any]) -> Optional[str]:
    kind = ev.get("type")
    if kind == "submit" and ev.get("status") in (None, "submitted") and ev.get("state") in (None, "submitted"):
        return "live"
    if (
        (kind in ("unknown_submitted", "dispatch_unknown") or _hr_attr("_is_unknown_receipt")(ev))
        and not _hr_attr("_is_non_submitted_unknown_marker")(ev)
    ):
        return "unknown"
    return None


def _record_activity(activity: Dict[str, Any], ev: Mapping[str, Any], state: str) -> None:
    current = activity["event"]
    identity = {
        key: ev[key] for key in ("graph", "feature", "attempt", "fence", "sample_ref")
        if current.get(key) is None and ev.get(key) is not None
    }
    activity["event"] = {**current, **identity}
    if state == "unknown":
        activity.update(state=state, failed=False, worker_released=False)


def _settles(activity: Dict[str, Any], ev: Mapping[str, Any], *, host_seat: bool = False) -> bool:
    confirmed_releases = _hr_attr("_CONFIRMED_RELEASES")
    needs_human_fn = _hr_attr("is_needs_human_receipt")
    explicit_terminal_fn = _hr_attr("_is_explicit_terminal_receipt")
    kind, status = ev.get("type"), ev.get("status")
    if kind == "worker_release" and status in confirmed_releases:
        if status == "operator_override" or (host_seat and status == "stopped_and_released"):
            return True
        activity["worker_released"] = True
    elif kind == "receipt":
        basis = activity["event"]
        if host_seat and ev.get("state") != "writer_unconfirmed" and needs_human_fn(ev):
            return True
        if explicit_terminal_fn(ev, basis if basis.get("node") is not None else None):
            return True
        if status == "failed" or needs_human_fn(ev):
            activity["failed"] = True
    return activity.get("failed", False) and activity.get("worker_released", False)


def _replay_entry_state(entry: Mapping[str, Any], events: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """Replay events for this reservation generation; return its state, or None once the ledger settled it."""
    non_submitted_fn = _hr_attr("_is_non_submitted_unknown_marker")
    activity_state_fn = _hr_attr("_activity_state")
    entry_matches_fn = _hr_attr("_entry_matches_event")
    record_activity_fn = _hr_attr("_record_activity")
    pre_submit_fn = _hr_attr("_is_pre_submit_terminal")
    settles_fn = _hr_attr("_settles")

    state = entry["state"]
    activity: Dict[str, Any] = {"event": {"sample_ref": entry.get("dispatch_id")}}
    for ev in events[entry.get("ledger_start", 0):]:
        if non_submitted_fn(ev):
            continue
        observation = activity_state_fn(ev)
        if not entry_matches_fn(entry, ev, require_fence=False, observation=observation is not None):
            continue
        known = activity["event"]
        if observation is not None:
            if (known.get("sample_ref") is not None and ev.get("sample_ref") is not None
                    and known["sample_ref"] != ev["sample_ref"]):
                continue
            if state == "reserved" or observation == "unknown":
                state = observation
            if known.get("node") is None:
                activity["event"] = {**ev, "sample_ref": known.get("sample_ref") or ev.get("sample_ref")}
            else:
                record_activity_fn(activity, ev, observation)
            continue
        if ev.get("type") not in ("receipt", "worker_release") or pre_submit_fn(ev):
            continue
        if ev.get("fence") is None and not (known.get("node") and known.get("fence") is None and entry["fence"] == 1):
            continue
        if known.get("sample_ref") is not None and ev.get("sample_ref") != known["sample_ref"]:
            continue
        if settles_fn(activity, ev):
            return None
    return state


def _evaluate_entry_against_events(
    entry: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    *,
    now: float,
    cfg_dir: Path,
    answers: _WorkerAnswers,
    runner: Optional[Callable[..., Any]] = None,
    terminal_closer: Optional[Callable[[str, str], bool]] = None,
    reap_report: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Replay events for this reservation generation; return (surviving_entry_or_None, needs_release_marker)."""
    token = entry["attempt_token"]
    if answers.entries.get(token) != entry or _hr_attr("_launch_lock_held")(cfg_dir, entry.get("launch_id")):
        return dict(entry), False

    state = _hr_attr("_replay_entry_state")(entry, events)
    if state is None:
        return None, False
    uses_local_liveness = _hr_attr("_uses_local_worker_liveness")
    observation = answers.exited.get(token)
    if observation is None and uses_local_liveness(entry):
        return dict(entry, state=state), False
    worker_exited = observation is True

    terminal_handle = entry.get("terminal_handle")
    if terminal_handle is not None and _hr_attr("_entry_is_expired_or_dead")(
        entry, now=now, state=state, worker_exited=worker_exited,
    ):
        closed = _hr_attr("_close_reservation_terminal")(
            entry["host"], terminal_handle, runner=runner, terminal_closer=terminal_closer, worker_exited=worker_exited,
        )
        info = {"attempt_token": entry["attempt_token"], "fence": entry["fence"], "host": entry["host"], "terminal_handle": terminal_handle}
        if not closed:
            if reap_report is not None:
                reap_report["close_failed"].append(info)
            return dict(entry, state=state), False
        if reap_report is not None:
            reap_report["closed"].append(info)
        return None, state in ("live", "unknown")

    if uses_local_liveness(entry):
        return dict(entry, state=state), False

    if state == "reserved" and (
        entry.get("launch_id") is not None
        or _hr_attr("_is_pid_dead")(entry.get("owner_pid"))
        or _hr_attr("_is_pgid_dead")(entry.get("pgid"))
        or now >= entry.get("expires_at", float("inf"))
        or (entry.get("deadline_utc") is not None and now >= (_hr_attr("_parse_deadline_utc")(entry["deadline_utc"]) or float("inf")))
    ):
        return None, False
    return dict(entry, state=state), False


def _extract_unsettled_ledger_attempts(
    events: Sequence[Mapping[str, Any]], *, host_seats: bool = False,
) -> List[Dict[str, Any]]:
    """Project submit and unknown observations into active attempts, in ledger order."""
    is_strict_int = _hr_attr("_is_strict_int")
    is_canonical_token = _hr_attr("_is_canonical_token")
    same_attempt_fn = _hr_attr("_same_attempt")
    replay_activity_fn = _hr_attr("replay_activity")
    activity_state_fn = _hr_attr("_activity_state")
    record_activity_fn = _hr_attr("_record_activity")
    host_pool_fn = _hr_attr("_ledger_event_host_pool")
    pre_submit_fn = _hr_attr("_is_pre_submit_terminal")
    settles_fn = _hr_attr("_settles")

    routes: Dict[Tuple[str, Optional[int]], str] = {}
    latest_routes: Dict[str, Tuple[Optional[int], str]] = {}
    active_by_id: Dict[int, Dict[str, Any]] = {}
    by_node: Dict[str, Dict[Optional[int], Dict[Optional[int], List[int]]]] = {}

    def _int_bucket_key(raw: Any) -> Optional[int]:
        return raw if is_strict_int(raw) else None

    def _index_add(node_name: str, att_key: Optional[int], fence_key: Optional[int], iid: int) -> None:
        by_node.setdefault(node_name, {}).setdefault(att_key, {}).setdefault(fence_key, []).append(iid)

    def _index_remove(node_name: str, att_key: Optional[int], fence_key: Optional[int], iid: int) -> None:
        att_buckets = by_node.get(node_name)
        if att_buckets is None:
            return
        fence_buckets = att_buckets.get(att_key)
        if fence_buckets is None:
            return
        bucket = fence_buckets.get(fence_key)
        if bucket is not None:
            bucket.remove(iid)
            if not bucket:
                del fence_buckets[fence_key]
        if not fence_buckets:
            del att_buckets[att_key]
        if not att_buckets:
            del by_node[node_name]

    def _select_subbuckets(
        mapping: Mapping[Optional[int], Any], raw_val: Any, *, observation: bool,
    ) -> Sequence[Any]:
        if raw_val is None:
            if observation:
                return tuple(mapping.values())
            exact_none = mapping.get(None)
            return (exact_none,) if exact_none is not None else ()
        key = _int_bucket_key(raw_val)
        if key is None:
            return tuple(mapping.values())
        exact = mapping.get(key)
        wildcard = mapping.get(None)
        if exact is not None and wildcard is not None:
            return (exact, wildcard)
        if exact is not None:
            return (exact,)
        if wildcard is not None:
            return (wildcard,)
        return ()

    def _find_matches(ev: Mapping[str, Any], node: Any, *, observation: bool) -> List[int]:
        if not is_canonical_token(node):
            return []
        att_buckets = by_node.get(node)
        if not att_buckets:
            return []
        fence_maps = _select_subbuckets(att_buckets, ev.get("attempt"), observation=observation)
        if not fence_maps:
            return []
        ev_fence = ev.get("fence")
        matched: List[int] = []
        for fence_map in fence_maps:
            for bucket in _select_subbuckets(fence_map, ev_fence, observation=observation):
                for iid in bucket:
                    if same_attempt_fn(active_by_id[iid]["event"], ev, observation=observation):
                        matched.append(iid)
                        if len(matched) == 2:
                            return matched
        return matched

    for index, ev in replay_activity_fn(events):
        kind, node, fence = ev.get("type"), ev.get("node"), ev.get("fence")
        if kind == "route":
            placement = ev.get("placement")
            if is_canonical_token(node) and is_canonical_token(placement) and (fence is None or is_strict_int(fence)):
                routes[node, fence] = placement
                latest_routes[node] = (fence, placement)
            continue

        state = activity_state_fn(ev)
        if state is not None:
            matches = _find_matches(ev, node, observation=True)
            if len(matches) == 1:
                iid = matches[0]
                item = active_by_id[iid]
                old_att = _int_bucket_key(item["event"].get("attempt"))
                old_fence = _int_bucket_key(item["event"].get("fence"))
                record_activity_fn(item, ev, state)
                new_att = _int_bucket_key(item["event"].get("attempt"))
                new_fence = _int_bucket_key(item["event"].get("fence"))
                if (new_att, new_fence) != (old_att, old_fence) and is_canonical_token(node):
                    _index_remove(node, old_att, old_fence, iid)
                    _index_add(node, new_att, new_fence, iid)
            elif not matches:
                route = None
                if is_canonical_token(node) and (fence is None or is_strict_int(fence)):
                    route = routes.get((node, fence))
                    last_fence, last_placement = latest_routes.get(node, (None, None))
                    if route is None and (last_fence is None or fence is None):
                        route = last_placement
                host, pool = host_pool_fn(ev, route)
                active_by_id[index] = {
                    "state": state, "event": ev, "host": host, "pool": pool,
                    "placement": route or host, "index": index,
                }
                if is_canonical_token(node):
                    _index_add(node, _int_bucket_key(ev.get("attempt")), _int_bucket_key(ev.get("fence")), index)
            continue

        if kind not in ("receipt", "worker_release") or pre_submit_fn(ev):
            continue
        matches = _find_matches(ev, node, observation=False)
        if len(matches) == 1:
            iid = matches[0]
            item = active_by_id[iid]
            if settles_fn(item, ev, host_seat=host_seats):
                att_key = _int_bucket_key(item["event"].get("attempt"))
                fence_key = _int_bucket_key(item["event"].get("fence"))
                del active_by_id[iid]
                if is_canonical_token(node):
                    _index_remove(node, att_key, fence_key, iid)
    return list(active_by_id.values())


def count_local_attempts(events: Sequence[Mapping[str, Any]]) -> int:
    event_types = _hr_attr("EVENT_TYPES")
    if any(not isinstance(ev.get("type"), str) or ev["type"] not in event_types for ev in events):
        raise _hr_attr("HostReservationError")("unknown ledger event type", code="ledger_unreadable")
    return sum(
        item["pool"] == "local" and item["host"] == "local"
        for item in _hr_attr("_extract_unsettled_ledger_attempts")(events)
    )


def _summarize_ledger_events(
    events: Sequence[Mapping[str, Any]], *, st: Optional[os.stat_result],
) -> _LedgerSummary:
    extract_fn = _hr_attr("_extract_unsettled_ledger_attempts")
    is_finite_nonneg = _hr_attr("_is_finite_nonneg")
    needs_human_fn = _hr_attr("is_needs_human_receipt")
    summary_cls = _hr_attr("_LedgerSummary")
    stat_sig_fn = _hr_attr("_stat_sig")

    unsettled_rec_list = extract_fn(events, host_seats=False)
    if unsettled_rec_list:
        unsettled_host_list = extract_fn(events, host_seats=True)
    else:
        # host_seats=True is strictly more permissive at settling, so empty host_seats=False implies empty host_seats=True.
        unsettled_host_list = []
    unsettled_host = tuple((att["placement"], dict(att["event"])) for att in unsettled_host_list)
    unsettled_rec = tuple(dict(att, event=dict(att["event"])) for att in unsettled_rec_list)
    pending_wa: Set[Tuple[Any, Any, Any, Any]] = set()
    active_leases: Dict[Tuple[Any, Any], float] = {}
    prs: Set[int] = set()
    has_operator_override = False
    for ev in events:
        kind = ev.get("type")
        node = ev.get("node")
        fence = ev.get("fence")
        if kind == "claim":
            if "write_ahead" in (ev.get("status"), ev.get("state")):
                pending_wa.add((node, ev.get("attempt"), fence, ev.get("placement")))
            lease = ev.get("lease_until")
            if is_finite_nonneg(lease) and float(lease) > 0.0:
                active_leases[(node, fence)] = float(lease)
        elif kind == "submit" and ev.get("status") in (None, "submitted") and ev.get("state") in (None, "submitted"):
            pending_wa.discard((node, ev.get("attempt"), fence, ev.get("placement")))
        elif kind == "receipt":
            if ev.get("state") == "before_submit_point" and ev.get("status") == "submit_not_started":
                pending_wa.discard((node, ev.get("attempt"), fence, ev.get("placement")))
            if ev.get("status") in ("completed", "failed") or needs_human_fn(ev):
                active_leases.pop((node, fence), None)
        elif kind == "release":
            if ev.get("status") in ("released", "ownership_released"):
                active_leases.pop((node, fence), None)
        elif kind == "worker_release" and ev.get("status") == "operator_override":
            has_operator_override = True
        for pr_key in ("pr_number", "pr"):
            val = ev.get(pr_key)
            if type(val) is int and val > 0:
                prs.add(val)
    return summary_cls(
        sig=stat_sig_fn(st) if st is not None else None,
        event_count=len(events),
        unsettled_host_seats=unsettled_host,
        unsettled_reconcile=unsettled_rec,
        has_write_ahead_claim=bool(pending_wa),
        max_active_claim_lease_until=max(active_leases.values(), default=0.0),
        ledger_prs=tuple(sorted(prs)),
        has_operator_override=has_operator_override,
    )


def _has_active_claims(state_dir: str) -> bool:
    """Return True if state_dir has any in-flight cloud claim file (fail-closed on I/O errors)."""
    os_mod = _hr_attr("os")
    claims_root = os_mod.path.join(state_dir, "cursor_claims")
    try:
        tasks = list(os_mod.scandir(claims_root))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    for task_entry in tasks:
        try:
            if not task_entry.is_dir(follow_symlinks=False):
                continue
            with os_mod.scandir(task_entry.path) as nodes:
                for node_entry in nodes:
                    if not node_entry.is_dir(follow_symlinks=False):
                        continue
                    if os_mod.path.lexists(os_mod.path.join(node_entry.path, "in-flight.json")):
                        return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


def _probe_entry_run_lock(run_dir: Path) -> str:
    """Non-blocking probe of an entry run's run.lock; returns 'not_held', 'held', or 'unknown'."""
    os_mod = _hr_attr("os")
    stat_mod = _hr_attr("stat")
    fcntl_mod = _hr_attr("fcntl")
    flags = os_mod.O_RDONLY | getattr(os_mod, "O_NOFOLLOW", 0) | getattr(os_mod, "O_NONBLOCK", 0)
    try:
        fd = os_mod.open(run_dir / "run.lock", flags)
    except FileNotFoundError:
        return "not_held"
    except OSError:
        return "unknown"
    try:
        if not stat_mod.S_ISREG(os_mod.fstat(fd).st_mode):
            return "unknown"
        fcntl_mod.flock(fd, fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
        return "not_held"
    except BlockingIOError:
        return "held"
    except OSError:
        return "unknown"
    finally:
        os_mod.close(fd)


def _state_dir_settled_mtime(state_dir: str) -> Optional[float]:
    """Return the settled activity mtime (ledger.jsonl if present, else state_dir), or None on error."""
    os_mod = _hr_attr("os")
    stat_mod = _hr_attr("stat")
    ledger_file = os_mod.path.join(state_dir, "ledger.jsonl")
    try:
        st = os_mod.lstat(ledger_file)
        if stat_mod.S_ISLNK(st.st_mode) or not stat_mod.S_ISREG(st.st_mode):
            return None
        return float(st.st_mtime)
    except FileNotFoundError:
        pass
    except OSError:
        return None
    try:
        st_dir = os_mod.lstat(state_dir)
        if stat_mod.S_ISLNK(st_dir.st_mode) or not stat_mod.S_ISDIR(st_dir.st_mode):
            return None
        return float(st_dir.st_mtime)
    except OSError:
        return None


def _peer_has_unsent_report(peer: Path) -> bool:
    """Return True if peer's notify.json still requires resend_report by entry_sweep."""
    os_mod = _hr_attr("os")
    errno_mod = _hr_attr("errno")
    stat_mod = _hr_attr("stat")
    json_mod = _hr_attr("json")
    npath = peer / "notify.json"
    flags = os_mod.O_RDONLY | getattr(os_mod, "O_NOFOLLOW", 0) | getattr(os_mod, "O_NONBLOCK", 0)
    try:
        fd = os_mod.open(npath, flags)
    except FileNotFoundError:
        return False
    except OSError as exc:
        return exc.errno != errno_mod.ELOOP  # Symlinks are ignored by entry_sweep; fail closed on transient I/O errors.
    try:
        if not stat_mod.S_ISREG(os_mod.fstat(fd).st_mode):
            return False
        with os_mod.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            record = json_mod.loads(fh.read())
    except (OSError, ValueError, RecursionError):
        return False
    finally:
        if fd >= 0:
            os_mod.close(fd)
    return isinstance(record, dict) and _hr_attr("needs_resend")(record)


def _entry_peer_needs_preservation(state_dir: str, summary: _LedgerSummary) -> bool:
    """Return True if an entry engine dir being pruned may still matter to entry_wait or entry_sweep."""
    path_cls = _hr_attr("Path")
    engine_re = _hr_attr("_ENTRY_ENGINE_RE")
    os_mod = _hr_attr("os")
    stat_mod = _hr_attr("stat")
    json_mod = _hr_attr("json")
    is_strict_int = _hr_attr("_is_strict_int")

    engine = path_cls(state_dir)
    peer = engine.parent
    if peer.parent.name != "entry" or not engine_re.fullmatch(engine.name) or not peer.is_dir():
        return False
    jpath = peer / "journal.json"
    flags = os_mod.O_RDONLY | getattr(os_mod, "O_NOFOLLOW", 0) | getattr(os_mod, "O_NONBLOCK", 0)
    try:
        fd = os_mod.open(jpath, flags)
    except FileNotFoundError:
        return False  # run.lock was already confirmed not_held; entry_wait skips missing journal.
    except OSError:
        return True  # Fail closed on unreadable journal.
    try:
        if not stat_mod.S_ISREG(os_mod.fstat(fd).st_mode):
            return True
        with os_mod.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            doc = json_mod.loads(fh.read())
    except (OSError, ValueError, RecursionError):
        return True  # Fail closed: entry_wait blocks on unreadable journal.
    finally:
        if fd >= 0:
            os_mod.close(fd)
    if not isinstance(doc, dict):
        return True
    if _hr_attr("_peer_has_unsent_report")(peer):
        return True  # Preserve for entry_sweep so a pending resend_report is never missed.
    if doc.get("parts"):
        return False  # Split-order umbrella doc; entry_wait ignores it.
    status = doc.get("status")
    phase = doc.get("phase")
    if status in ("running", "waiting") or status not in ("done", "refused"):
        return True
    if doc.get("deferred"):
        return True
    try:
        raw_children = doc.get("children") or []
        children = [
            c["pr"] for c in raw_children
            if isinstance(c, dict) and is_strict_int(c.get("pr")) and c["pr"] > 0
        ]
        raw_merges = doc.get("merges") or {}
        settled = {int(pr) for pr in raw_merges}
    except (TypeError, ValueError):
        return True
    if (phase, status, doc.get("reason")) == ("ship", "refused", "pr_not_open"):
        for pr in children:
            if pr not in settled:
                settled.add(pr)
                break
    named = set(children) | set(summary.ledger_prs) | settled
    return bool(named - settled)


def _read_ledger_summary_cached(state_dir: str, *, ignore_fragment: bool = True) -> _LedgerSummary:
    """Return a stat-validated cached summary of unsettled attempts for state_dir."""
    read_events_fn = _hr_attr("_read_ledger_events_readonly")
    if read_events_fn is not _hr_attr("_DEFAULT_READ_LEDGER_EVENTS_READONLY"):
        try:
            events = read_events_fn(state_dir, ignore_fragment=ignore_fragment)
        except TypeError:
            events = read_events_fn(state_dir)
        return _hr_attr("_summarize_ledger_events")(events, st=None)

    os_mod = _hr_attr("os")
    stat_sig_fn = _hr_attr("_stat_sig")
    cache_lock = _hr_attr("_LEDGER_CACHE_LOCK")
    summary_cache = _hr_attr("_LEDGER_SUMMARY_CACHE")
    max_summary_cache = _hr_attr("_MAX_LEDGER_SUMMARY_CACHE")

    ledger_file = os_mod.path.join(state_dir, "ledger.jsonl")
    st = _hr_attr("_ledger_lstat")(ledger_file)
    if st is None:
        return _hr_attr("_EMPTY_LEDGER_SUMMARY")
    sig = stat_sig_fn(st)
    cache_key = (ledger_file, bool(ignore_fragment))
    with cache_lock:
        cached = summary_cache.get(cache_key)
        if cached is not None and cached.sig == sig:
            summary_cache.move_to_end(cache_key)
            return cached

    events, stable_st, had_fragment = _hr_attr("_read_ledger_events_with_meta")(state_dir, ignore_fragment=ignore_fragment)
    summary = _hr_attr("_summarize_ledger_events")(events, st=stable_st)
    if stable_st is not None and not had_fragment:
        with cache_lock:
            summary_cache[cache_key] = summary
            summary_cache.move_to_end(cache_key)
            while len(summary_cache) > max_summary_cache:
                summary_cache.popitem(last=False)
    return summary


def unsettled_submissions_locked(cfg_fd: int) -> Iterator[Tuple[str, str, Mapping[str, Any]]]:
    """Yield state directory, resolved placement and submission under the caller's host lock.

    Pool reconciliation can close a terminal and mark its reservation released.
    Only matching ledger events can settle the submission for host occupancy.
    """
    doc = _hr_attr("_read_registry_locked")(cfg_fd)
    directories = set(doc["state_dirs"])
    directories.update(entry["state_dir"] for entry in doc["entries"].values())
    read_summary = _hr_attr("_read_ledger_summary_cached")
    for state_dir in sorted(directories):
        summary = read_summary(state_dir, ignore_fragment=True)
        for placement, event in summary.unsettled_host_seats:
            yield state_dir, placement, dict(event)


@contextmanager
def _registry_with_answers(
    cfg_dir: Path,
    lock_timeout_s: float,
    *,
    runner: Optional[Callable[..., Any]],
    launch_id: Optional[str] = None,
    only: Optional[Callable[[Mapping[str, Any]], bool]] = None,
    extra_state_dirs: Sequence[str] = (),
) -> Iterator[Tuple[Dict[str, Any], _WorkerAnswers, _RegistryLedgers]]:
    """Hold the host lock with a fresh registry and Orca's answers, which are asked for without the lock.

    With no local worker candidates, the first hold is the only one. The launcher must still own its lock
    in each hold. An explicit release selects its target with ``only``. Other callers check only the
    queried entries' ledgers before the first question and read all tracked ledgers (via stat-cached
    summaries for non-entry directories) with the registry for the seat decision.
    """
    def read() -> Dict[str, Any]:
        if launch_id is not None and not _hr_attr("_launch_lock_held")(cfg_dir, launch_id):
            raise _hr_attr("HostReservationError")("launch lock is not held", code="reservation_lock_invalid")
        return _hr_attr("_read_registry_locked")(cfg_dir)

    def read_ledgers(doc: Mapping[str, Any]) -> _RegistryLedgers:
        if only is not None:  # Explicit release reads its own ledger when writing a release marker.
            return {}
        os_mod = _hr_attr("os")
        read_events = _hr_attr("_read_ledger_events_readonly")
        read_summary = _hr_attr("_read_ledger_summary_cached")
        empty_summary = _hr_attr("_EMPTY_LEDGER_SUMMARY")
        entry_dir_set = {entry["state_dir"] for entry in doc["entries"].values()}
        directories = dict.fromkeys([*doc["state_dirs"], *entry_dir_set, *extra_state_dirs])
        out: _RegistryLedgers = {}
        for sd in directories:
            if sd in entry_dir_set:
                out[sd] = read_events(sd, ignore_fragment=True) if os_mod.path.isdir(sd) else []
            elif os_mod.path.isdir(sd):
                out[sd] = read_summary(sd, ignore_fragment=True)
            else:
                out[sd] = empty_summary
        return out

    with _hr_attr("_host_lock")(cfg_dir, lock_timeout_s):
        doc = read()
        answers = _hr_attr("_WorkerAnswers")(doc["entries"], {})
        uses_local = _hr_attr("_uses_local_worker_liveness")
        launch_held = _hr_attr("_launch_lock_held")
        to_ask = [
            entry for entry in doc["entries"].values()
            if uses_local(entry) and (only is None or only(entry))
            and not launch_held(cfg_dir, entry["launch_id"])
        ]
        if not to_ask:
            yield doc, answers, read_ledgers(doc)
            return

    os_mod = _hr_attr("os")
    read_events = _hr_attr("_read_ledger_events_readonly")
    ask_ledgers: Dict[str, List[Dict[str, Any]]] = {}
    if only is None:
        for sd in dict.fromkeys(entry["state_dir"] for entry in to_ask):
            ask_ledgers[sd] = read_events(sd, ignore_fragment=True) if os_mod.path.isdir(sd) else []
    replay_state = _hr_attr("_replay_entry_state")
    local_exited = _hr_attr("_local_worker_exited")
    for entry in to_ask:
        if only is None and replay_state(entry, ask_ledgers[entry["state_dir"]]) is None:
            continue
        answers.exited[entry["attempt_token"]] = local_exited(entry, runner=runner)

    with _hr_attr("_host_lock")(cfg_dir, lock_timeout_s):
        doc = read()
        yield doc, answers, read_ledgers(doc)


def _reconcile_registry(
    doc: Dict[str, Any],
    *,
    cfg_dir: Path,
    now: float,
    answers: _WorkerAnswers,
    events_by_dir: _RegistryLedgers,
    runner: Optional[Callable[..., Any]] = None,
    terminal_closer: Optional[Callable[[str, str], bool]] = None,
    reap_report: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    protected_dirs: Sequence[str] = (),
    lock_timeout_s: float = _DEFAULT_LOCK_TIMEOUT_S,
) -> Tuple[Dict[str, Any], Dict[Tuple[str, str], int], Dict[str, List[Dict[str, Any]]], Dict[str, int], bool]:
    """Reconcile reservations and count unsettled attempts across tracked ledgers."""
    os_mod = _hr_attr("os")
    path_cls = _hr_attr("Path")
    summary_cls = _hr_attr("_LedgerSummary")
    read_events = _hr_attr("_read_ledger_events_readonly")
    eval_entry = _hr_attr("_evaluate_entry_against_events")
    release_marker_fn = _hr_attr("_release_marker_for_entry")
    extract_unsettled = _hr_attr("_extract_unsettled_ledger_attempts")
    entry_matches = _hr_attr("_entry_matches_event")
    summarize_events = _hr_attr("_summarize_ledger_events")
    has_claims = _hr_attr("_has_active_claims")
    engine_re = _hr_attr("_ENTRY_ENGINE_RE")
    probe_run_lock = _hr_attr("_probe_entry_run_lock")
    settled_mtime = _hr_attr("_state_dir_settled_mtime")
    prune_age_s = _hr_attr("SETTLED_STATE_DIR_PRUNE_AGE_S")
    needs_preservation = _hr_attr("_entry_peer_needs_preservation")
    preserve_peers = _hr_attr("_preserve_entry_peers")
    err_cls = _hr_attr("HostReservationError")
    registry_version = _hr_attr("REGISTRY_VERSION")

    entries: Dict[str, Dict[str, Any]] = {k: dict(v) for k, v in doc["entries"].items()}
    tracked_dirs = list(events_by_dir)
    released_markers: List[Dict[str, Any]] = [dict(r) for r in doc.get("released", [])]
    dirty = tracked_dirs != doc["state_dirs"]

    # 1. Reconcile each registry entry against its own ledger.
    surviving_entries: Dict[str, Dict[str, Any]] = {}
    for token, entry in entries.items():
        sd = entry["state_dir"]
        raw_data = events_by_dir[sd]
        ev_for_entry = raw_data if isinstance(raw_data, list) else (
            read_events(sd, ignore_fragment=True) if os_mod.path.isdir(sd) else []
        )
        updated, add_marker = eval_entry(
            entry, ev_for_entry, now=now, cfg_dir=cfg_dir, answers=answers,
            runner=runner, terminal_closer=terminal_closer, reap_report=reap_report,
        )
        if updated is None:
            dirty = True
            if add_marker:
                marker = release_marker_fn(entry)
                if marker not in released_markers:
                    released_markers.append(marker)
            continue
        dirty |= updated != entry
        surviving_entries[token] = updated

    # Prune nonexistent state_dirs that have no surviving entries.
    active_entry_dirs = {e["state_dir"] for e in surviving_entries.values()}
    kept_dirs = [sd for sd in tracked_dirs if sd in active_entry_dirs or os_mod.path.isdir(sd)]
    if kept_dirs != tracked_dirs:
        dirty = True

    # 2. Count distinct active attempts per (host, pool) across registry entries + all ledgers.
    pair_counts: Dict[Tuple[str, str], int] = {}
    entries_by_dir: Dict[str, List[Dict[str, Any]]] = {}
    for entry in surviving_entries.values():
        key = (entry["host"], entry["pool"])
        pair_counts[key] = pair_counts.get(key, 0) + 1
        entries_by_dir.setdefault(entry["state_dir"], []).append(entry)

    # Add unsettled live/unknown ledger attempts not already represented by a surviving reservation
    # entry or an explicit matching-fence release marker.
    used_release_indices: Set[int] = set()
    unsettled_by_dir: Dict[str, List[Dict[str, Any]]] = {}
    for sd in kept_dirs:
        raw_data = events_by_dir.get(sd)
        if isinstance(raw_data, summary_cls):
            if not raw_data.unsettled_reconcile:
                continue
            unsettled = [dict(att, event=dict(att["event"])) for att in raw_data.unsettled_reconcile]
        else:
            ev_list = raw_data or ()
            if not ev_list:
                continue
            unsettled = extract_unsettled(ev_list)
        dir_entries = entries_by_dir.get(sd, ())
        counted_unsettled: List[Dict[str, Any]] = []
        for attempt in unsettled:
            if any(
                attempt["index"] >= ent.get("ledger_start", 0)
                and entry_matches(ent, attempt["event"], require_fence=False)
                for ent in dir_entries
            ):
                continue
            suppressed = False
            for ridx, rel in enumerate(released_markers):
                if rel["state_dir"] == sd and entry_matches(rel, attempt["event"], require_fence=True, observation=False):
                    used_release_indices.add(ridx)
                    suppressed = True
                    break
            if suppressed:
                continue
            key = (attempt["host"], attempt["pool"])
            pair_counts[key] = pair_counts.get(key, 0) + 1
            counted_unsettled.append(attempt)
        if counted_unsettled:
            unsettled_by_dir[sd] = counted_unsettled

    kept_released = [rel for ridx, rel in enumerate(released_markers) if ridx in used_release_indices]
    if kept_released != released_markers:
        dirty = True

    # 3. Safely prune aged settled state_dirs (0 active entries, 0 unsettled attempts, 0 active claims, mtime > 300s).
    #    Before removing any entry-wait-relevant peer, durably persist it into entry-peers.json (fail-closed).
    protected_set = set(protected_dirs)
    released_dirs = {rel["state_dir"] for rel in kept_released}
    prunable: List[str] = []
    to_preserve: List[str] = []
    for sd in kept_dirs:
        if sd in active_entry_dirs or sd in protected_set or sd in unsettled_by_dir or sd in released_dirs:
            continue
        raw_data = events_by_dir.get(sd)
        summary = raw_data if isinstance(raw_data, summary_cls) else summarize_events(raw_data or (), st=None)
        if summary.unsettled_reconcile or summary.unsettled_host_seats:
            continue
        if summary.has_write_ahead_claim or summary.max_active_claim_lease_until > now:
            continue
        if has_claims(sd):
            continue
        engine_path = path_cls(sd)
        if engine_path.parent.parent.name == "entry" and engine_re.fullmatch(engine_path.name):
            if probe_run_lock(engine_path.parent) != "not_held":
                continue
        mtime = settled_mtime(sd)
        if mtime is None or (now - mtime) <= prune_age_s:
            continue
        if needs_preservation(sd, summary):
            to_preserve.append(sd)
        prunable.append(sd)

    if to_preserve:
        try:
            preserve_peers(cfg_dir, to_preserve, lock_timeout_s=lock_timeout_s)
        except err_cls:
            # Fail closed: keep peers in host-reservations.json if entry-peers.json could not be updated.
            preserve_set = set(to_preserve)
            prunable = [sd for sd in prunable if sd not in preserve_set]
    if prunable:
        prunable_set = set(prunable)
        kept_dirs = [sd for sd in kept_dirs if sd not in prunable_set]
        dirty = True

    new_doc: Dict[str, Any] = {
        "version": registry_version,
        "entries": surviving_entries,
        "state_dirs": kept_dirs,
    }
    if kept_released:
        new_doc["released"] = kept_released
    ledger_sizes = {
        sd: (data.event_count if isinstance(data, summary_cls) else len(data))
        for sd, data in events_by_dir.items()
    }
    return new_doc, pair_counts, unsettled_by_dir, ledger_sizes, dirty


__all__ = [
    "CompletedCleanup",
    "_CONFIRMED_RELEASES",
    "_DEFAULT_READ_LEDGER_EVENTS_READONLY",
    "_EMPTY_LEDGER_SUMMARY",
    "_ENTRY_ENGINE_RE",
    "_LEDGER_CACHE_LOCK",
    "_LEDGER_EVENTS_CACHE",
    "_LEDGER_SUMMARY_CACHE",
    "_LOCAL_LANE_NAMES",
    "_LedgerSummary",
    "_MAX_LEDGER_EVENTS_CACHE",
    "_MAX_LEDGER_SUMMARY_CACHE",
    "_RegistryLedgers",
    "_WorkerAnswers",
    "_activity_state",
    "_entry_matches_event",
    "_entry_peer_needs_preservation",
    "_evaluate_entry_against_events",
    "_event_candidate_tokens",
    "_event_task_id",
    "_extract_unsettled_ledger_attempts",
    "_has_active_claims",
    "_is_explicit_terminal_receipt",
    "_is_local_placement",
    "_is_non_submitted_unknown_marker",
    "_is_pre_submit_terminal",
    "_is_unknown_receipt",
    "_ledger_event_host_pool",
    "_ledger_lstat",
    "_peer_has_unsent_report",
    "_probe_entry_run_lock",
    "_read_ledger_events_readonly",
    "_read_ledger_events_with_meta",
    "_read_ledger_summary_cached",
    "_reconcile_registry",
    "_record_activity",
    "_registry_with_answers",
    "_replay_entry_state",
    "_same_attempt",
    "_settles",
    "_stat_sig",
    "_state_dir_settled_mtime",
    "_summarize_ledger_events",
    "completed_worker_cleanups",
    "count_local_attempts",
    "is_settled_cleanup",
    "replay_activity",
    "unknown_submitted_nodes",
    "unsettled_submissions_locked",
]

_LOCAL_DEFAULTS.update(
    {
        **{name: globals()[name] for name in __all__},
        "EVENT_TYPES": EVENT_TYPES,
        "Path": Path,
        "_plane_of": _plane_of,
        "classify_bound_receipt": classify_bound_receipt,
        "errno": errno,
        "fcntl": fcntl,
        "io": io,
        "is_append_fragment": is_append_fragment,
        "is_needs_human_receipt": is_needs_human_receipt,
        "is_unconfirmed_writer_receipt": is_unconfirmed_writer_receipt,
        "is_valid_dispatch_id": is_valid_dispatch_id,
        "json": json,
        "needs_resend": needs_resend,
        "os": os,
        "stat": stat,
    }
)
