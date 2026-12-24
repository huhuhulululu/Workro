"""Decide when bin/workro-run may pause and retry a busy local host or seat lock."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

PAUSE_S = 10.0

BACKPRESSURE_REASONS = (
    "external_procs_saturated",
    "active_workers_saturated",
    "local_saturated",
    "local_saturation_unknown",
    "reservation_lock_timeout",
)

# Reasons that prove a refusal was caused by capacity before submit. This is
# separate from BACKPRESSURE_REASONS, whose members also drive pause behavior.
UNSUBMITTED_CAPACITY_REASONS = frozenset({
    *BACKPRESSURE_REASONS,
    "ledger_submitted_saturated",
    "pool_cap_reached",
    "workro_inflight_cap",
    "lane_paused:vm_plane_breaker_open",
})


def unsubmitted_capacity_reason(reason: Any) -> str | None:
    if type(reason) is not str:
        return None
    bare = reason.removeprefix("before_submit_point:")
    return bare if bare in UNSUBMITTED_CAPACITY_REASONS else None

_FORM1_REASONS = frozenset(BACKPRESSURE_REASONS)
_FORM2_REASONS = frozenset({"seats_unreadable", "reservation_lock_timeout"})
_DRIVER_REFUSAL_KEYS = frozenset({"dispatched", "dispatch_outcome", "reason", "slot_reason"})
_SUBMITTED_WORDS = frozenset({"submission_unknown", "unknown_submitted", "submitted", "dispatched"})
_WORD_FIELDS = ("status", "reason", "slot_reason", "terminal_reason", "failure_class", "dispatch_outcome")
_REFUSED_ONLY = frozenset({"refused"})
_FORM1_OUTCOMES = frozenset({"refused", "dispatch_failed"})
_FORM1_TIMEOUT_OUTCOMES = frozenset({"refused", "dispatch_failed", "timed_out"})


def _clean_fields(obj: Mapping[str, Any], *, allowed_outcomes: frozenset[str]) -> bool:
    if not all(type(key) is str for key in obj):
        return False
    if "dispatched" in obj and obj["dispatched"] is not False:
        return False
    if "submitted" in obj and obj["submitted"] is not False:
        return False
    for id_key in ("dispatch_id", "dispatchId"):
        if id_key in obj and obj[id_key] is not None:
            return False
    if "dispatch_outcome" in obj:
        outcome = obj["dispatch_outcome"]
        if type(outcome) is not str or outcome not in allowed_outcomes:
            return False
    for field in _WORD_FIELDS:
        if field in obj:
            val = obj[field]
            if type(val) is not str or val in _SUBMITTED_WORDS:
                return False
    return True


def _valid_before_submit_receipt(receipt: Any, expected_reason: str | None = None) -> bool:
    if not isinstance(receipt, Mapping):
        return False
    if not _clean_fields(receipt, allowed_outcomes=_REFUSED_ONLY):
        return False
    if type(receipt.get("kind")) is not str or receipt["kind"] != "before_submit_point":
        return False
    if receipt.get("submitted") is not False or receipt.get("reached_submit_point") is not False:
        return False
    if "state" in receipt and (type(receipt["state"]) is not str or receipt["state"] != "before_submit_point"):
        return False
    if expected_reason is not None:
        rec_reason = receipt.get("reason")
        if type(rec_reason) is not str or rec_reason not in (
            expected_reason,
            f"before_submit_point:{expected_reason}",
        ):
            return False
    return True


def nothing_submitted(doc: Any) -> bool:
    """Whether a refused answer carries no sign that a worker was or may have been started."""
    if not isinstance(doc, Mapping) or not _clean_fields(doc, allowed_outcomes=_REFUSED_ONLY):
        return False
    return "receipt" not in doc or _valid_before_submit_receipt(doc["receipt"])


def pause_seconds(is_route: Any, doc: Any) -> float:
    """Return PAUSE_S when a non-zero driver response is safe to retry, else 0.0."""
    if type(is_route) is not bool or not isinstance(doc, Mapping):
        return 0.0
    reason = doc.get("reason")
    if type(reason) is not str:
        return 0.0

    # Form 1: pre-submit backpressure receipt from any command.
    status = doc.get("status")
    if type(status) is str and status == "backpressure" and doc.get("submitted") is False and reason in _FORM1_REASONS:
        allowed = _FORM1_TIMEOUT_OUTCOMES if reason == "reservation_lock_timeout" else _FORM1_OUTCOMES
        if _clean_fields(doc, allowed_outcomes=allowed) and _valid_before_submit_receipt(
            doc.get("receipt"), expected_reason=reason
        ):
            return PAUSE_S
        return 0.0

    # Form 2: seat lock or seat read failure on route, or driver pre-dispatch refusal.
    if reason not in _FORM2_REASONS:
        return 0.0
    if not nothing_submitted(doc):
        return 0.0
    if "slot_reason" in doc and doc["slot_reason"] == "ledger_unreadable":
        return 0.0

    if is_route:
        if "routed" in doc and doc["routed"] is not False:
            return 0.0
        if "excluded" in doc and not isinstance(doc["excluded"], (list, tuple)):
            return 0.0
        return PAUSE_S

    if (
        doc.get("dispatched") is False
        and doc.get("dispatch_outcome") == "refused"
        and doc.keys() <= _DRIVER_REFUSAL_KEYS
    ):
        return PAUSE_S
    return 0.0
