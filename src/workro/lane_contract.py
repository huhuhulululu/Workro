"""Per-lane dispatch contract. Stdlib only. Bad input returns an error and does not raise.
A receipt counts only for its attempt token. A lease is stale at expires_at and later.
Instances use the same field checks as mappings. One bad receipt row is skipped."""
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Optional

_SHA40, _SHA256 = re.compile(r"[0-9a-f]{40}"), re.compile(r"[0-9a-f]{64}")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{7,127}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_OUTCOMES, _VERDICTS = frozenset({"succeeded", "failed"}), frozenset({"approve", "reject", "needs-attention"})
_MAX = 9007199254740991

@dataclass(frozen=True)
class Attempt:
    lane_id: str; task_id: str; attempt_number: int; token: str; base_sha: str; deadline: int; started_at: int
@dataclass(frozen=True)
class Lease:
    token: str; plane: str; holder: str; expires_at: int
@dataclass(frozen=True)
class Receipt:
    token: str; outcome: str; finished_at: int; kind: str
    base_sha: Optional[str] = None; head_sha: Optional[str] = None; verdict: Optional[str] = None; diff_sha256: Optional[str] = None

def _text(raw, pattern): return type(raw) is str and pattern.fullmatch(raw) is not None
def _num(raw, low): return type(raw) is int and not isinstance(raw, bool) and low <= raw <= _MAX
def _iter(raw): return raw if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) else ()
def _attempt_map(raw):
    if not isinstance(raw, Attempt): return raw
    return {"lane_id": raw.lane_id, "task_id": raw.task_id, "attempt_number": raw.attempt_number, "token": raw.token, "base_sha": raw.base_sha, "deadline": raw.deadline, "started_at": raw.started_at}
def _lease_map(raw):
    if not isinstance(raw, Lease): return raw
    return {"token": raw.token, "plane": raw.plane, "holder": raw.holder, "expires_at": raw.expires_at}
def _receipt_map(raw):
    if not isinstance(raw, Receipt): return raw
    body = {"token": raw.token, "outcome": raw.outcome, "finished_at": raw.finished_at}
    write, review = raw.kind == "write", raw.kind == "review"
    if write or raw.base_sha is not None or raw.head_sha is not None:
        body["base_sha"], body["head_sha"] = raw.base_sha, raw.head_sha
    if review or raw.verdict is not None or raw.diff_sha256 is not None:
        body["verdict"], body["diff_sha256"] = raw.verdict, raw.diff_sha256
    if not write and not review: body["base_sha"] = body["verdict"] = None
    return body
def validate_attempt(raw):
    try:
        raw = _attempt_map(raw)
        if not isinstance(raw, Mapping): return None, "malformed_attempt"
        get = raw.get
        lane, task, number = get("lane_id"), get("task_id"), get("attempt_number")
        token, base, deadline, started = get("token"), get("base_sha"), get("deadline"), get("started_at")
        ok = (_text(lane, _NAME) and _text(task, _NAME) and _num(number, 1) and _text(token, _TOKEN)
              and _text(base, _SHA40) and _num(deadline, 0) and _num(started, 0) and started <= deadline)
        return (Attempt(lane, task, number, token, base, deadline, started), None) if ok else (None, "invalid_attempt")
    except Exception:
        return None, "malformed_attempt"
def validate_lease(raw):
    try:
        raw = _lease_map(raw)
        if not isinstance(raw, Mapping): return None, "malformed_lease"
        token, plane, holder, expires = (raw.get(key) for key in ("token", "plane", "holder", "expires_at"))
        good = _text(token, _TOKEN) and _text(plane, _NAME) and _text(holder, _NAME) and _num(expires, 0)
        return (Lease(token, plane, holder, expires), None) if good else (None, "invalid_lease")
    except Exception:
        return None, "malformed_lease"
def lease_is_stale(lease, now):
    try:
        parsed, _err = validate_lease(lease)
        return parsed is None or not _num(now, 0) or now >= parsed.expires_at
    except Exception:
        return True
def validate_receipt(raw, deadline=None):
    try:
        raw = _receipt_map(raw)
        if not isinstance(raw, Mapping): return None, "malformed_receipt"
        token, outcome, finished = raw.get("token"), raw.get("outcome"), raw.get("finished_at")
        limit = raw.get("deadline") if deadline is None else deadline
        bad = (not _text(token, _TOKEN) or type(outcome) is not str or outcome not in _OUTCOMES
               or not _num(finished, 0) or not _num(limit, 0))
        if bad: return None, "invalid_receipt"
        if finished > limit: return None, "deadline_overrun"
        write, review = ("base_sha" in raw or "head_sha" in raw), ("verdict" in raw or "diff_sha256" in raw)
        if write == review: return None, "invalid_receipt"
        if "kind" in raw and (type(raw.get("kind")) is not str or raw.get("kind") != ("write" if write else "review")):
            return None, "invalid_receipt"
        if write:
            base, head = raw.get("base_sha"), raw.get("head_sha")
            if not (_text(base, _SHA40) and _text(head, _SHA40)): return None, "invalid_receipt"
            return Receipt(token, outcome, finished, "write", base, head), None
        verdict, digest = raw.get("verdict"), raw.get("diff_sha256")
        if type(verdict) is not str or verdict not in _VERDICTS or not _text(digest, _SHA256):
            return None, "invalid_receipt"
        return Receipt(token, outcome, finished, "review", None, None, verdict, digest), None
    except Exception:
        return None, "malformed_receipt"
def bind_receipt(attempt, receipt):
    try:
        parsed, err = validate_attempt(attempt)
        if err or parsed is None: return None, err or "malformed_attempt"
        bound, err = validate_receipt(receipt, parsed.deadline)
        if err or bound is None: return None, err or "malformed_receipt"
        if bound.token != parsed.token: return None, "stale_attempt_token"
        if bound.kind == "write" and bound.base_sha != parsed.base_sha: return None, "base_mismatch"
        if bound.finished_at < parsed.started_at: return None, "receipt_before_start"
        return bound, None
    except Exception:
        return None, "malformed_receipt"
def _label(item, moment, done, held, live, duplicate):
    if duplicate or moment is None: return item.token, "stale"
    if item.token in done: return item.token, "done"
    if moment > item.deadline or (item.token in held and item.token not in live): return item.token, "stale"
    return item.token, ("running" if item.token in live else "orphaned")
def reconcile(attempts, leases, receipts, now):
    try:
        parsed, counts, held, live, done = [], {}, set(), set(), set()
        for item in _iter(attempts):
            att, err = validate_attempt(item)
            if err is None and att is not None:
                parsed.append(att); counts[att.token] = counts.get(att.token, 0) + 1
        moment = now if _num(now, 0) else None
        for item in _iter(leases):
            lease, err = validate_lease(item)
            if err or lease is None: continue
            held.add(lease.token)
            if moment is not None and moment < lease.expires_at: live.add(lease.token)
        owners = {row.token: row for row in parsed if counts[row.token] == 1}
        if moment is not None:
            for item in _iter(receipts):
                try:
                    token = item.get("token") if isinstance(item, Mapping) else getattr(item, "token", None)
                    owner = owners.get(token) if type(token) is str else None
                    if owner is None: continue
                    bound, err = bind_receipt(owner, item)
                    if err is None and bound is not None and bound.finished_at <= moment: done.add(owner.token)
                except Exception:
                    continue  # unreadable row must not drop classifications already made
        return tuple(_label(item, moment, done, held, live, counts[item.token] != 1) for item in parsed)
    except Exception:
        return ()
def lane_may_go_live(doc):
    try:
        if not isinstance(doc, Mapping): return False, "malformed_lane"
        if "deadline_s" not in doc: return False, "missing_deadline_s"
        if not _num(doc.get("deadline_s"), 1): return False, "invalid_deadline_s"
        if "cleanup_signal" not in doc: return False, "missing_cleanup_signal"
        if type(doc.get("cleanup_signal")) is not str or doc.get("cleanup_signal") != "SIGTERM": return False, "invalid_cleanup_signal"
        return True, "ok"
    except Exception:
        return False, "malformed_lane"
