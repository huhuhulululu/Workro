"""Standalone harness guards. Not wired into the engine.

Relay script rules: handoff only when size is strictly greater than the
threshold; next hop is current + 1 and stops above the chain max; an
in-flight latch blocks a second start; state is temp file + os.replace
at mode 0600. Invalid positive integers fall back to 6 MiB and 6 hops
(only 1..2^53-1). One observation never stops a worker.
"""

import datetime
import json
import math
import os
import re
import secrets
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Optional, Tuple

MAX_SAFE_INT = 9007199254740991
DEFAULT_SIZE_THRESHOLD = 6 * 1024 * 1024
DEFAULT_MAX_HOPS = 6
DEFAULT_STALL_SECONDS = 90
DEFAULT_SPIN_REPEAT = 4
REASON_OVER, REASON_BELOW = "over_threshold", "at_or_below_threshold"
REASON_HOP, REASON_INFLIGHT = "hop_limit", "inflight"
REASON_INVALID_SIZE, REASON_INVALID_HOP = "invalid_size", "invalid_hop"
REASON_STALL, REASON_SPIN_OUTPUT = "stall", "spin_output"
REASON_SPIN_COMMAND, REASON_CONTINUE = "spin_command", "continue"
ACTION_PARK, ACTION_CONTINUE = "checkpoint_and_park", "continue"
# ASCII only: Unicode decimal digits are not accepted as numbers or clocks.
_CLOCK_RE = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", re.ASCII)
_DIGITS_RE = re.compile(r"\d+", re.ASCII)


@dataclass(frozen=True)
class HandoffDecision:
    handoff: bool
    reason: str
    measured: Optional[int]
    threshold: int
    current_hop: Optional[int]
    next_hop: Optional[int]
    max_hops: int
    latch_path: Optional[str] = None
    state_path: Optional[str] = None


@dataclass(frozen=True)
class Observation:
    timestamp: float
    output_digest: str
    files_digest: str
    commit_sha: str
    command: Optional[str] = None
    failed: bool = False


@dataclass(frozen=True)
class StopDecision:
    stop: bool
    reason: str
    repeats: int
    quiet_seconds: float


@dataclass(frozen=True)
class WrapItem:
    id: str
    priority: int
    age: int
    action: str


@dataclass(frozen=True)
class WrapPlan:
    in_window: bool
    wrap_up: Tuple[WrapItem, ...]
    continue_tasks: Tuple[WrapItem, ...]


def _bounded_int(raw, minimum: int) -> Optional[int]:
    # Digit string or int in minimum..MAX_SAFE_INT. Bool is not an integer.
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        number = raw
    elif isinstance(raw, str) and _DIGITS_RE.fullmatch(raw.strip()):
        # A digit string past the interpreter limit is invalid input, not a crash.
        try:
            number = int(raw.strip())
        except ValueError:
            return None
    else:
        return None
    if number < minimum or number > MAX_SAFE_INT:
        return None
    return number


def coerce_positive_int(raw, default: int) -> int:
    # Missing, zero, or an unsafe integer uses default, as the relay script does.
    parsed = _bounded_int(raw, 1)
    return default if parsed is None else parsed


def decide_handoff(measured, threshold, current_hop, max_hops, *, inflight: bool = False) -> HandoffDecision:
    limit = coerce_positive_int(threshold, DEFAULT_SIZE_THRESHOLD)
    hops = coerce_positive_int(max_hops, DEFAULT_MAX_HOPS)
    size = _bounded_int(measured, 0)
    hop = current_hop if isinstance(current_hop, int) and not isinstance(current_hop, bool) else None
    if hop is not None and (hop < 0 or hop > MAX_SAFE_INT):
        hop = None

    def decision(ok, reason, current, nxt):
        return HandoffDecision(ok, reason, size, limit, current, nxt, hops)

    if size is None:
        return HandoffDecision(False, REASON_INVALID_SIZE, None, limit, hop, None, hops)
    if hop is None:
        return decision(False, REASON_INVALID_HOP, None, None)
    if size <= limit:
        return decision(False, REASON_BELOW, hop, None)
    nxt = None if hop >= MAX_SAFE_INT else hop + 1
    if nxt is None or nxt > hops:
        return decision(False, REASON_HOP, hop, nxt)
    if inflight:
        return decision(False, REASON_INFLIGHT, hop, nxt)
    return decision(True, REASON_OVER, hop, nxt)


def _prepare_state_dir(directory) -> str:
    if not isinstance(directory, (str, os.PathLike)):
        raise TypeError("state directory must be a path")
    text = os.fspath(directory)
    if not text or "\x00" in text:
        raise ValueError("state directory is unsafe")
    os.makedirs(text, mode=0o700, exist_ok=True)
    if os.path.islink(text) or not stat.S_ISDIR(os.lstat(text).st_mode):
        raise OSError("state directory must be a real directory")
    os.chmod(text, 0o700)
    return text


def _safe_filename(name) -> str:
    unsafe = (
        not isinstance(name, str) or not name or name in (".", "..") or len(name) > 120
        or name.startswith(".") or any(char in name for char in "/\\\x00")
    )
    if unsafe:
        raise ValueError("unsafe state file name")
    return name


def _exclusive_flags() -> int:
    return os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)


def _json_body(payload) -> bytes:
    if not isinstance(payload, dict):
        raise TypeError("payload must be a dict")
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True)
    return (text + "\n").encode("utf-8")


def _fsync_write(fd: int, body: bytes) -> None:
    view = memoryview(body)
    while len(view):
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]
    os.fsync(fd)


def _rollback(fd: int, path: str) -> None:
    if fd >= 0:
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        os.unlink(path)
    except OSError:
        pass


def atomic_write_0600(directory, name, payload) -> str:
    directory = _prepare_state_dir(directory)
    name = _safe_filename(name)
    path = os.path.join(directory, name)
    if os.path.lexists(path):
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise OSError("state path is not a regular file")
    tmp = os.path.join(directory, ".hg-%d-%s.tmp" % (os.getpid(), secrets.token_hex(6)))
    fd = os.open(tmp, _exclusive_flags(), 0o600)
    try:
        _fsync_write(fd, _json_body(payload))
        os.close(fd)
        fd = -1
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except Exception:
        _rollback(fd, tmp)
        raise
    return path


def acquire_inflight_latch(directory, name, payload) -> bool:
    directory = _prepare_state_dir(directory)
    path = os.path.join(directory, _safe_filename(name))
    if os.path.lexists(path):
        return False
    fd = -1
    try:
        fd = os.open(path, _exclusive_flags(), 0o600)
    except FileExistsError:
        return False
    try:
        _fsync_write(fd, _json_body(payload))
        os.close(fd)
        fd = -1
        os.chmod(path, 0o600)
    except Exception:
        _rollback(fd, path)
        raise
    return True


def claim_handoff(state_dir, latch_name, state_name, measured, threshold, current_hop, max_hops) -> HandoffDecision:
    _safe_filename(latch_name)
    _safe_filename(state_name)
    decision = decide_handoff(measured, threshold, current_hop, max_hops)
    if not decision.handoff:
        return decision
    payload = {
        "version": 1, "measured": decision.measured, "threshold": decision.threshold,
        "hop": decision.next_hop, "max_hops": decision.max_hops,
    }
    latch_path = os.path.join(os.fspath(state_dir), latch_name)
    if not acquire_inflight_latch(state_dir, latch_name, payload):
        return replace(decision, handoff=False, reason=REASON_INFLIGHT)
    try:
        state_path = atomic_write_0600(state_dir, state_name, payload)
    except Exception:
        _drop_latch(latch_path)
        raise
    return replace(decision, latch_path=latch_path, state_path=state_path)


def _drop_latch(path: str) -> None:
    # A failed state write must not leave the in-flight latch held.
    try:
        info = os.lstat(path)
    except OSError:
        return
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def _is_finite_real(value) -> bool:
    # bool is an int. A huge int overflows when math.isfinite converts it to float.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, ValueError):
        return False


def _require_observation_values(timestamp, output_digest, files_digest, commit_sha, command, failed) -> None:
    # Mappings and already-built Observation values share one public check.
    if not isinstance(failed, bool):
        raise ValueError("failed must be a bool")
    if command is not None and not isinstance(command, str):
        raise ValueError("command must be a string")
    if not _is_finite_real(timestamp) or timestamp < 0:
        raise ValueError("timestamp must be a finite number")
    for label, value in (
        ("output_digest", output_digest),
        ("files_digest", files_digest),
        ("commit_sha", commit_sha),
    ):
        if not isinstance(value, str):
            raise ValueError("%s must be a string" % label)


def _observation(item) -> Observation:
    if isinstance(item, Observation):
        _require_observation_values(
            item.timestamp, item.output_digest, item.files_digest, item.commit_sha,
            item.command, item.failed,
        )
        return item
    if not isinstance(item, Mapping):
        raise TypeError("observation must be a mapping")
    failed = item.get("failed", False)
    command = item.get("command")
    timestamp = item.get("timestamp")
    output_digest = item.get("output_digest")
    files_digest = item.get("files_digest")
    commit_sha = item.get("commit_sha")
    _require_observation_values(timestamp, output_digest, files_digest, commit_sha, command, failed)
    return Observation(float(timestamp), output_digest, files_digest, commit_sha, command, failed)


def _command_spin(seq, count: int) -> bool:
    if count < 2 or len(seq) < count:
        return False
    tail = seq[-count:]
    if not tail[0].command:
        return False
    return all(
        item.failed and item.command == tail[0].command and item.files_digest == tail[0].files_digest
        for item in tail
    )


def _output_spin(seq, count: int, stall_seconds: float) -> bool:
    # Same output, files, and commit across the tail, and the window is at least stall_seconds.
    # A file or commit change resets the streak. Fewer than two observations never spin.
    if count < 2 or len(seq) < count:
        return False
    tail = seq[-count:]
    first = tail[0]
    if tail[-1].timestamp - first.timestamp < float(stall_seconds):
        return False
    return all(
        item.output_digest == first.output_digest
        and item.files_digest == first.files_digest
        and item.commit_sha == first.commit_sha
        for item in tail
    )


def _quiet_span(seq) -> Tuple[int, float]:
    # Suffix whose output, files, and commit are all unchanged. Any progress resets it.
    if not seq:
        return 0, 0.0
    last = seq[-1]
    start = len(seq) - 1
    while start > 0:
        prev = seq[start - 1]
        changed = (
            prev.output_digest != last.output_digest
            or prev.files_digest != last.files_digest
            or prev.commit_sha != last.commit_sha
        )
        if changed:
            break
        start -= 1
    return len(seq) - start, last.timestamp - seq[start].timestamp


def decide_stop(observations, *, stall_seconds=DEFAULT_STALL_SECONDS, spin_repeat=DEFAULT_SPIN_REPEAT) -> StopDecision:
    seconds = coerce_positive_int(stall_seconds, DEFAULT_STALL_SECONDS)
    repeat = coerce_positive_int(spin_repeat, DEFAULT_SPIN_REPEAT)
    if repeat < 2:
        repeat = 2
    if isinstance(observations, (str, bytes)) or not isinstance(observations, Sequence):
        raise TypeError("observations must be a sequence")
    seq = [_observation(item) for item in observations]
    seq = [seq[i] for i in sorted(range(len(seq)), key=lambda i: (seq[i].timestamp, i))]
    command_spin = _command_spin(seq, repeat)
    output_spin = _output_spin(seq, repeat, seconds)
    run_len, quiet = _quiet_span(seq)
    # stall-watch.sh stops only when idle is strictly greater than the threshold.
    stalled = len(seq) >= 2 and run_len >= 2 and quiet > float(seconds)
    if len(seq) < 2:
        return StopDecision(False, REASON_CONTINUE, run_len, quiet)
    if command_spin:
        return StopDecision(True, REASON_SPIN_COMMAND, repeat, quiet)
    if output_spin:
        return StopDecision(True, REASON_SPIN_OUTPUT, repeat, quiet)
    if stalled:
        return StopDecision(True, REASON_STALL, run_len, quiet)
    return StopDecision(False, REASON_CONTINUE, run_len, quiet)


def _clock_seconds(value) -> Optional[int]:
    # An int is minutes in 0..1440. A string is H:MM or H:MM:SS.
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value * 60 if 0 <= value <= 1440 else None
    match = _CLOCK_RE.fullmatch(value.strip()) if isinstance(value, str) else None
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    second = int(match.group(3) or "0")
    if hour == 24 and minute == 0 and second == 0:
        return 24 * 60 * 60
    if hour > 23 or minute > 59 or second > 59:
        return None
    return hour * 3600 + minute * 60 + second


def _local_seconds(now, offset) -> Optional[float]:
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < -840 or offset > 840:
        return None
    # Out-of-range epochs are invalid input, the same as NaN and infinity.
    # math.isfinite overflows on integers past the float range, before fromtimestamp.
    if not _is_finite_real(now):
        return None
    try:
        local = datetime.datetime.fromtimestamp(now, datetime.timezone.utc) + datetime.timedelta(minutes=offset)
    except (OverflowError, OSError, ValueError):
        return None
    return local.hour * 3600 + local.minute * 60 + local.second + local.microsecond / 1000000.0


def _inside_window(local_s: float, start: int, end: int) -> bool:
    if start == end:
        return False
    if start < end:
        return start <= local_s < end
    return local_s >= start or local_s < end


def _wrap_fields(raw):
    if not isinstance(raw, Mapping):
        raise TypeError("task must be a mapping")
    task_id, priority, age = raw.get("id"), raw.get("priority"), raw.get("age")
    priority_ok = isinstance(priority, int) and not isinstance(priority, bool) and abs(priority) <= MAX_SAFE_INT
    age_ok = isinstance(age, int) and not isinstance(age, bool) and 0 <= age <= MAX_SAFE_INT
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("task id must be a non-empty string")
    if not priority_ok:
        raise ValueError("task priority must be a safe integer")
    if not age_ok:
        raise ValueError("task age must be a non-negative safe integer")
    return task_id, priority, age


def plan_nightly_wrap(tasks, *, now, window_start, window_end, tz_offset_minutes) -> WrapPlan:
    # Half-open local window: start is inside, end is outside. start > end
    # wraps midnight. Equal bounds and any invalid clock park nothing.
    if isinstance(tasks, (str, bytes)) or not isinstance(tasks, Sequence):
        raise TypeError("tasks must be a sequence")
    rows = []
    for index, item in enumerate(tasks):
        task_id, priority, age = _wrap_fields(item)
        rows.append((priority, -age, task_id, index, task_id, priority, age))
    rows.sort()
    start, end = _clock_seconds(window_start), _clock_seconds(window_end)
    local = _local_seconds(now, tz_offset_minutes)
    in_window = None not in (start, end, local) and _inside_window(local, start, end)
    action = ACTION_PARK if in_window else ACTION_CONTINUE
    chosen = tuple(WrapItem(row[4], row[5], row[6], action) for row in rows)
    if in_window:
        return WrapPlan(True, chosen, ())
    return WrapPlan(False, (), chosen)
