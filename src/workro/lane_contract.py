"""Plane-independent validation and restart reconciliation for lane dispatch."""

from dataclasses import dataclass, field, fields
from math import isfinite
import re
from typing import Iterable, Literal, Mapping, Optional, Union
from uuid import uuid4

@dataclass(frozen=True)
class Attempt:
    lane_id: str
    task_id: str
    attempt: int
    base_sha: str
    deadline: float
    started_at: float
    attempt_token: str = field(default_factory=lambda: uuid4().hex)

@dataclass(frozen=True)
class Lease:
    attempt_token: str
    plane: str
    holder: str
    expires_at: float

@dataclass(frozen=True)
class Receipt:
    attempt_token: str
    kind: Literal["write", "review"]
    outcome: Literal["succeeded", "failed"]
    finished_at: float
    base_sha: Optional[str] = None
    head_sha: Optional[str] = None
    verdict: Optional[str] = None
    diff_sha256: Optional[str] = None

Status = Literal["done", "running", "stale", "orphaned"]

def _text(value: object) -> bool:
    return type(value) is str and bool(value) and value == value.strip() and value.isprintable()

def _time(value: object) -> bool:
    return (type(value) is int and value >= 0) or (type(value) is float and isfinite(value) and value >= 0)

def _hex(value: object, pattern: str) -> bool:
    return type(value) is str and re.fullmatch(pattern, value) is not None

def _read(value, cls):
    """Snapshot fields once so validation and reconciliation use the same data."""
    try:
        if isinstance(value, cls):
            return cls(**{item.name: getattr(value, item.name) for item in fields(cls)})
        if isinstance(value, Mapping):
            return cls(**{item.name: value[item.name] if item.name in value else None for item in fields(cls)})
    except Exception:
        return "unreadable record"
    return "expected a record or mapping"

def _attempt_error(record: Attempt) -> Optional[str]:
    if not all(map(_text, (record.lane_id, record.task_id, record.attempt_token))):
        return "invalid lane_id, task_id or attempt_token"
    if type(record.attempt) is not int or record.attempt < 1:
        return "invalid attempt number"
    if not _hex(record.base_sha, r"[0-9a-fA-F]{40}"):
        return "invalid base_sha"
    valid_times = _time(record.started_at) and _time(record.deadline) and record.started_at < record.deadline
    return None if valid_times else "invalid attempt time bounds"

def _lease_error(record: Lease) -> Optional[str]:
    if not all(map(_text, (record.attempt_token, record.plane, record.holder))):
        return "invalid attempt_token, plane or holder"
    return None if _time(record.expires_at) else "invalid expires_at"

def _receipt_error(record: Receipt, attempt: Attempt) -> Optional[str]:
    if not _text(record.attempt_token) or record.attempt_token != attempt.attempt_token:
        return "stale or invalid attempt_token"
    if type(record.outcome) is not str or record.outcome not in ("succeeded", "failed"):
        return "invalid outcome"
    if not _time(record.finished_at) or not attempt.started_at <= record.finished_at <= attempt.deadline:
        return "finished_at outside attempt time bounds"
    if type(record.kind) is not str or record.kind not in ("write", "review"):
        return "invalid kind"
    if record.kind == "write":
        if not _hex(record.base_sha, r"[0-9a-fA-F]{40}") or record.base_sha.lower() != attempt.base_sha.lower():
            return "invalid or mismatched base_sha"
        valid = _hex(record.head_sha, r"[0-9a-fA-F]{40}") and record.verdict is record.diff_sha256 is None
        return None if valid else "invalid write evidence"
    valid = (_text(record.verdict) and _hex(record.diff_sha256, r"[0-9a-fA-F]{64}")
             and record.base_sha is record.head_sha is None)
    return None if valid else "invalid review evidence"

def validate_attempt(value: object) -> Optional[str]:
    record = _read(value, Attempt)
    return record if isinstance(record, str) else _attempt_error(record)

def validate_lease(value: object) -> Optional[str]:
    record = _read(value, Lease)
    return record if isinstance(record, str) else _lease_error(record)

def validate_receipt(value: object, attempt: object) -> Optional[str]:
    current = _read(attempt, Attempt)
    if isinstance(current, str) or _attempt_error(current):
        return "invalid current attempt"
    record = _read(value, Receipt)
    return record if isinstance(record, str) else _receipt_error(record, current)

def lease_is_stale(value: object, now: float) -> Union[bool, str]:
    record = _read(value, Lease)
    if isinstance(record, str) or not _time(now):
        return "invalid lease or now"
    return _lease_error(record) or now >= record.expires_at

def reconcile(attempts: Iterable[object], leases: Iterable[object], receipts: Iterable[object],
              now: float) -> Union[dict[str, Status], str]:
    """Classify valid attempts as of now, ignoring unreadable or invalid records."""
    current, expiry, done = {}, {}, set()
    try:
        if not _time(now) or any(isinstance(items, (str, bytes, bytearray, Mapping)) for items in (attempts, leases, receipts)):
            return "invalid reconciliation time or collection"
        for item in attempts:
            record = _read(item, Attempt)
            if isinstance(record, Attempt) and not _attempt_error(record):
                if record.attempt_token in current:
                    return "duplicate attempt_token"
                current[record.attempt_token] = record
        for item in leases:
            lease = _read(item, Lease)
            if isinstance(lease, Lease) and not _lease_error(lease) and lease.attempt_token in current:
                expiry[lease.attempt_token] = max(lease.expires_at, expiry.get(lease.attempt_token, 0))
        for item in receipts:
            receipt = _read(item, Receipt)
            if isinstance(receipt, Receipt) and _text(receipt.attempt_token):
                attempt = current.get(receipt.attempt_token)
                if attempt and not _receipt_error(receipt, attempt) and receipt.finished_at <= now:
                    done.add(receipt.attempt_token)
    except Exception:
        return "unreadable record collection"
    leased = {token: "running" if now < end else "stale" for token, end in expiry.items() if current[token].started_at <= now}
    expired = dict.fromkeys((token for token, attempt in current.items() if now >= attempt.deadline), "stale")
    return dict.fromkeys(current, "orphaned") | leased | expired | dict.fromkeys(done, "done")

def lane_may_go_live(lane_doc: object) -> tuple[bool, str]:
    try:
        if isinstance(lane_doc, Mapping):
            deadline, signal = lane_doc["deadline_s"], lane_doc["cleanup_signal"]
            if _time(deadline) and deadline > 0 and type(signal) is str and signal == "SIGTERM":
                return True, "ok"
    except Exception:
        return False, "missing or unreadable deadline_s or cleanup_signal"
    return False, "lane requires a positive finite deadline_s and a SIGTERM cleanup_signal"
