"""Find interrupted go drivers. Only the winning resume spends an attempt."""
from __future__ import annotations

import errno
import fcntl
import itertools
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import struct
import subprocess
import sys
from threading import local as _thread_state
import time

from . import deploy_hosts, dispatch, entry, entry_bot_repo, entry_parts, entry_wait, exec_local, host_reservations, notify, orca_probe, ship, split_worker
from .accept_core import _canonical_sha256
from .accept_policy import ReviewRejected, load_review_state
from .ledger import Ledger
from .policy import resolve_config_dir

_ENGINE = re.compile(r"engine(?:-w[1-9][0-9]*)?")
_COLLECT_LIMIT_REFUSED = re.compile(
    r"^collect (?P<node>[^\s]+) did not complete \(status='needs_human', rc=\d+\): collect_timeout"
)
_WAIT = {"awaiting_signature", "awaiting_files"}
_BUSY = {"host_busy", "ship_refused: workro-ship: ship_busy"}
_RETRY = {
    "running": {"", "session_env_present", "queued_after_merge"},
    "waiting": _WAIT,
    "refused": _BUSY | {"run_busy", "pr_unverified", "host_unconfirmed", "main_unconfirmed",
                         "engine start check refused: run_busy: another driver holds run.lock"},
}
_HUMAN = (deploy_hosts.REASONS | deploy_hosts.RETRY_REASONS | {
    "invalid_hosts", "release_mismatch", "deploy_by_hand", "deploy_unconfirmed", "needs_human",
    "head_moved", "pr_not_open", "handoff_start_unknown", "split_start_unknown", "prior_attempt_pending_claim",
    "unknown_submitted", "writer_unconfirmed", "dispatch_unconfirmed", "dispatch_unknown",
}) - {"ok", "host_busy", "host_unconfirmed", "main_unconfirmed"}
_DELAYS = (60, 300, 1500, 1800, 1800)
_HORIZON = 24 * 3600
_SUPPLY_TRIES = 50
_NOTICE_PAUSE = 300
_MAX_RELEASE_ATTEMPTS = 3
_RELEASE_ATTEMPTS_FILE = "release-attempts.json"
_RELEASE_LOCK_FILE = "sweep-release.lock"
_RELEASE_SPAWNED = _thread_state()
_READ_ERRORS = entry_wait._READ_ERRORS + (AttributeError, ship.Refused, split_worker.SplitRefused)


def _read_ledger_events(engine):
    """Read ledger events tolerating a torn trailing fragment after prior committed rows."""
    rows = host_reservations._read_ledger_events_readonly(str(engine), ignore_fragment=True)
    if rows:
        return rows
    try:
        st = os.lstat(Path(engine) / "ledger.jsonl")
    except OSError:
        return rows
    if stat.S_ISREG(st.st_mode) and st.st_size > 0:
        # Match Ledger.read_events(): whitespace-only files return [], while a lone corrupt
        # fragment with zero prior valid events fails closed as ledger_unreadable.
        return host_reservations._read_ledger_events_readonly(str(engine), ignore_fragment=False)
    return rows


def _engines(directory):
    return [p for p in directory.iterdir() if _ENGINE.fullmatch(p.name)]


def _eligible(journal, repo):
    return (journal.get("repo") == repo and journal.get("auto_resume") is True
            and journal.get("status") != "done")


def _journal_fresh(path):
    try:
        return path.stat().st_mtime >= time.time() - _HORIZON
    except OSError:
        return False


def _supply_resume(journal):
    reason = journal["reason"]
    return reason == "base_sha_unavailable" or journal["phase"] == "drive" and (
        "no_legal_candidate" in reason or "two_reviewer_families_unavailable" in reason)


def _busy_resume(journal):
    """A busy computer can cause these two for half an hour, so they get the long budget."""
    reason = journal["reason"]
    return (journal["phase"] == "drive" and "all_lanes_failed" in reason
            or journal["phase"] == "split" and reason == "no_decompose_route")


def _stop_refusal(journal):
    """Recognize the journal reason and workro-run's dispatch error, even after the stop file is gone."""
    reason = journal.get("reason", "")
    return journal.get("status") == "refused" and (
        reason == "stop_requested" or re.fullmatch(r"dispatch \S+ failed \(rc=1\): stop_requested", reason) is not None)


def _engine_resume(journal, directory):
    """The engine recorded its own resume, or nothing, as the next step of a recent refusal."""
    if _stop_refusal(journal):
        return False  # A person made the stop, so a person resumes the run.
    command = journal.get("next_command") or ""
    return (journal["status"] == "refused" and journal["phase"] in ("handoff", "split", "drive")
            and (not command or "--resume" in command) and _journal_fresh(directory / "journal.json"))


def _resumes_meta(last, now):
    """Time of the first automatic resume and number of all of them. An older file has neither."""
    first, total = (last or {}).get("first", now), (last or {}).get("total", 0)
    if type(total) is not int or total < 0 or type(first) not in (int, float) or not math.isfinite(first):
        raise ValueError("invalid resume record")
    return first, total


def _person_stop(directory):
    """Name a stop for a person that the journal does not show, in any task of the run."""
    for engine in _engines(directory):
        # The driver refuses a released node whatever reason the operator gave.
        if any(event.get("type") == "release" and event.get("status") == "released"
               for event in _read_ledger_events(engine)):
            return "operator_stopped"
        for path in (engine / "runs").glob("*/review-state.json"):
            try:
                state = load_review_state(path)
            except ReviewRejected:
                return "needs_human"
            if state.get("status") == state.get("escalation") == "needs_human":
                return "needs_human"
    return None


def _observe_run_lock(directory):
    """Check for a conflicting flock without briefly locking out a driver."""
    try:
        fd = os.open(directory / "run.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return "not_held"
    except OSError:
        return "unknown"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return "unknown"
        if sys.platform == "darwin":
            # Darwin shares the lock table. struct flock has start, length, pid, type and whence.
            query = struct.pack("qqihh", 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
            reply = fcntl.fcntl(fd, fcntl.F_GETLK, query)
            return "not_held" if struct.unpack("qqihh", reply)[3] == fcntl.F_UNLCK else "held"
        if sys.platform == "linux":
            # Linux F_GETLK cannot see flock locks. /proc/locks names files by device and inode.
            key = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
            with open("/proc/locks", encoding="ascii") as locks:
                return "held" if any(key in row.split() for row in locks) else "not_held"
        return "unknown"
    except OSError:
        return "unknown"
    finally:
        os.close(fd)


def _locks_free(directory, *, check=False, locked=False):
    probe = _observe_run_lock if check else entry_wait._probe_run_lock
    if not locked and probe(directory) != "not_held":
        return False
    for engine in _engines(directory):
        for parent in (engine / "batch-locks", engine / "runs"):
            try:
                if any(probe(child) != "not_held" for child in parent.iterdir()):
                    return False
            except FileNotFoundError:
                pass
    return True


def _idle(directory, *, check=False, locked=False):
    if entry_parts.stopped(directory) or not _locks_free(directory, check=check, locked=locked):
        return False
    cutoff = time.time() - 120
    journal = directory / "journal.json"
    if (journal if journal.exists() else directory / "origin.json").stat().st_mtime >= cutoff:
        return False
    for engine in _engines(directory):
        try:
            if (engine / "ledger.jsonl").stat().st_mtime >= cutoff:
                return False
        except FileNotFoundError:
            pass
    return True


def _unsettled_attempts(events):
    # An operator override frees a seat without confirming the worker stopped.
    active = [e for e in events if not (e["type"] == "worker_release" and e.get("status") == "operator_override")]
    return host_reservations._extract_unsettled_ledger_attempts(active)


def stop(root, run):
    if not run or Path(run).name != run or run == "..":
        return 1, dict(reason="invalid_run")
    directory = root / "entry" / run
    journal = directory / "journal.json"
    if directory.is_symlink() or journal.is_symlink() or not journal.is_file():
        return 1, dict(reason="unknown_run")
    # The stop file of a split order counts for its parts too, so it comes before theirs.
    (directory / "stop").touch(mode=0o600)
    live, engines = set(), _engines(directory)
    try:
        parts = [part for part in entry_parts.folders(entry_wait._read_regular_json(journal)).values()
                 if part.is_dir() and not part.is_symlink()]
    except _READ_ERRORS:
        parts = []
    for part in parts:
        (part / "stop").touch(mode=0o600)
        engines.extend(_engines(part))
    for engine in engines:
        try:
            events, _, _, unknown = entry_wait._writer_activity(engine)
            live.update(unknown)
            for attempt in _unsettled_attempts(events):
                event = attempt["event"]
                node = event["node"]
                if event.get("node_type") == "implement" or node.endswith("-impl"):
                    live.add(node)
        except _READ_ERRORS:
            print(f"workro go: {engine.parent.name} unreadable ledger", file=sys.stderr)
    return 0, dict(run=run, stop=True, live_writers=sorted(live))


def _open_collect_timeout_receipt(event):
    return (event.get("type") == "receipt" and event.get("state") == "retryable_failed"
            and event.get("status") == "backpressure" and event.get("reason") == "collect_timeout")


def _writer_last_row(rows, node):
    for event in reversed(rows):
        if event.get("node") == node:
            return event
    return None


def _collect_limit_resume(journal, directory):
    """True when a refused drive ended at collect limit while the writer ledger row is still open."""
    if journal.get("phase") != "drive" or journal.get("status") != "refused":
        return False
    match = _COLLECT_LIMIT_REFUSED.match(journal.get("reason") or "")
    if match is None:
        return False
    node = match.group("node")
    if node.endswith("-rev") or node == "review":
        return False
    for engine in _engines(directory):
        rows = _read_ledger_events(engine)
        last = _writer_last_row(rows, node)
        if last is not None and _open_collect_timeout_receipt(last):
            if last.get("node_type") == "review":
                return False
            return True
    return False


def _progress_row(event):
    if event.get("type") == "supervisor_message":
        return False
    return not (event.get("type") == "receipt" and event.get("state") == "retryable_failed"
                and event.get("status") == "backpressure")


def _ledger(engine):
    # Both cloud lanes write the same claim before appending their submit.
    claims = entry_wait._cloud_claims(engine)
    rows = _read_ledger_events(engine)
    progress_rows = sum(1 for event in rows if _progress_row(event))
    pending, submitted = set(), set()
    activity = []
    for _, event in host_reservations.replay_activity(rows):
        if event["type"] in ("unknown_submitted", "dispatch_unknown") and (
                not isinstance(event.get("node"), str) or type(event.get("attempt")) is not int
                or event.get("attempt", 0) < 1):
            return progress_rows, "unknown_submitted"
        # Paired hosts free the slot on a lost reply. Replay both failure
        # receipts as unknown so only later evidence can settle that launch.
        if event["type"] == "receipt" and (event.get("reason") or "").partition(":")[0] == "orca_submit_unknown":
            event = dict(event, status="unknown")
        activity.append(event)
        for key in ("type", "state", "status", "reason"):
            reason = event.get(key)
            if reason in ("dispatch_unknown", "unknown_submitted") and host_reservations._activity_state(event) == "unknown":
                continue  # The full replay below accounts for later receipts.
            if reason in _HUMAN:
                return progress_rows, reason
        if host_reservations.is_needs_human_receipt(event):
            return progress_rows, "needs_human"
        node = event.get("node")
        if event["type"] == "claim" and "write_ahead" in (event.get("status"), event.get("state")):
            pending.add(node)
        if dispatch._is_open_submit(event) and type(event.get("attempt")) is int:
            submitted.add((host_reservations._event_task_id(event), node, event["attempt"]))
    if (any((None, node, attempt) not in submitted for _, node, attempt in claims - submitted)
            or any(dispatch.unresolved_write_ahead(rows, node) for node in pending)):
        return progress_rows, "prior_attempt_pending_claim"
    if any(attempt["state"] == "unknown" for attempt in _unsettled_attempts(activity)):
        return progress_rows, "unknown_submitted"
    return progress_rows, None


def _evidence(directory, journal, mark):
    reason = journal["reason"].removeprefix("ship_refused: workro-ship: ").partition(" ")[0].rstrip(":")
    if reason in _HUMAN:
        return reason
    handoff = directory / "handoff.json"
    if handoff.exists():
        session = entry_wait._read_regular_json(handoff).get("session_id")
        if not isinstance(session, str) or not session.strip():
            return "handoff_start_unknown"
    workers = directory / "split-workers"
    if workers.exists():
        for worker in workers.iterdir():
            state = split_worker._load_state(worker)
            if state.get("status") == "starting" or (state.get("status") in ("running", "settled", "released")
                                                      and not orca_probe.is_valid_dispatch_id(state.get("dispatch_id"))):
                return "split_start_unknown"
    for engine in _engines(directory):
        count, problem = _ledger(engine)
        mark["rows"] += count
        if problem:
            return problem
    if journal["repo"] in entry.GO_REPOS:
        for child in journal["children"]:
            head = ship.sha(child["head"], "invalid_head")
            if type(child["pr"]) is not int or child["pr"] <= 0:
                raise ValueError("invalid pull request")
            args = ship.parse_args(["--repo", journal["repo"], "--pr", str(child["pr"]), "--head", head,
                                    "--risk", "normal", "--engine-state-dir", ".", "--verdict", ".", "--allowed-file", "."])
            folder = Path(args.state_dir) / _canonical_sha256(args.repo.lower())
            record = ship.Journal(folder, args, None)
            if record.record is not None:
                mark["ship"][head] = record.phase()
                if mark["ship"][head] == "dispatching":
                    record.find_dispatched_run(ship.GateBinding.parse(record.record))
    for receipt in directory.glob("deploy-*.json"):
        # An empty reservation is safe to retry, just as on a manual resume.
        if not receipt.stat().st_size:
            mark["deploy"][receipt.name] = None
            continue
        answers = entry_wait._read_regular_json(receipt)
        if any(answer.get("reason") != "ok" for answer in answers.values()):
            return "deploy_unconfirmed"
        mark["deploy"][receipt.name] = _canonical_sha256(answers)


def _read_pull(repo, pr):
    return ship.Hosted(repo).api(f"pulls/{pr}", reason="pr_unverified")


def _budget_reset(directory, last, journal, mark):
    """True when forward progress or clean recovery warrants a fresh overall retry budget."""
    if not last:
        return False
    if last.get("waiting") and journal["status"] != "waiting":
        return True
    if last.get("busy_only") and journal["reason"] not in _BUSY:
        return True
    if last.get("stuck_notified") and not (directory / "stuck").exists():
        return True
    wave = journal.get("wave", 1)
    last_wave = last.get("wave", 1)
    if type(wave) is int and type(last_wave) is int and wave > last_wave:
        return True
    progress = last.get("progress")
    if isinstance(progress, dict):
        last_phase = progress.get("phase")
        if (last_phase in entry.PHASE_ORDER and journal["phase"] in entry.PHASE_ORDER
                and entry.PHASE_ORDER.index(journal["phase"]) > entry.PHASE_ORDER.index(last_phase)):
            return True
        last_merges = progress.get("merges")
        if isinstance(last_merges, dict) and len(journal["merges"]) > len(last_merges):
            return True
        parts = mark.get("parts")
        last_parts = progress.get("parts")
        if isinstance(parts, dict) and isinstance(last_parts, dict):
            done_now = sum(1 for item in parts.values() if isinstance(item, list) and len(item) >= 2 and item[1] == "done")
            done_prev = sum(1 for item in last_parts.values() if isinstance(item, list) and len(item) >= 2 and item[1] == "done")
            if done_now > done_prev:
                return True
    return False


def _decision(directory, journal, repo, *, in_pause="paused"):
    if not _eligible(journal, repo):
        return None, None
    engines = _engines(directory)
    if (journal.get("run") != directory.name or journal["phase"] not in entry.PHASE_ORDER
            or Path(journal["state_dir"]) not in engines
            or any(c.get("engine_state_dir") and Path(c["engine_state_dir"]) not in engines for c in journal["children"])):
        return "unreadable_journal", None
    mark = dict(phase=journal["phase"], rows=0, ship={}, merges=journal["merges"], deploy={})
    waits_for_parts = False
    if journal.get("parts"):
        mark["parts"] = entry_parts.progress(journal)
        waits_for_parts = (journal["status"], journal["reason"]) == ("waiting", "parts_open")
    if problem := _evidence(directory, journal, mark):
        return problem, None
    if waits_for_parts and not entry_parts.due(journal, _read_pull):
        return None, None
    by_engine = _engine_resume(journal, directory)
    if (not waits_for_parts and not by_engine and journal["reason"] not in _RETRY.get(journal["status"], ())
            and not _collect_limit_resume(journal, directory)):
        return None, None
    # A ship phase and a waiting run keep their own rules.
    if journal["phase"] != "ship" and journal["status"] != "waiting" and (problem := _person_stop(directory)):
        return problem, None
    path = directory / "resumes.json"
    last = entry_wait._read_regular_json(path) if path.exists() else None
    if last is not None and (type(last["count"]) is not int or last["count"] < 0 or not math.isfinite(last["last_resume"])):
        return "unreadable_journal", None
    now = time.time()
    first, total = _resumes_meta(last, now)
    reset = _budget_reset(directory, last, journal, mark)
    if reset:
        first, total = now, 0
    long_budget = by_engine and _busy_resume(journal)
    # Progress resets the consecutive count, but never extends the overall time or attempt limits
    # within the same unrecovered stall.
    if by_engine and now - first > _HORIZON:
        return "stuck", None
    if by_engine and total >= _SUPPLY_TRIES:
        if long_budget and now - last["last_resume"] < _DELAYS[-1]:
            return "paused", None
        return "stuck", None
    progressed = reset or bool(last and last["progress"] != mark)
    count = last["count"] if last and not progressed and journal["status"] != "waiting" else 0
    delay = _DELAYS[min(count, len(_DELAYS)) - 1] if count else 0
    paused = bool(count) and now - last["last_resume"] < delay
    if count >= (_SUPPLY_TRIES if long_budget or by_engine and _supply_resume(journal) else len(_DELAYS)):
        return ("paused", None) if paused else ("stuck", None)
    if paused:
        return in_pause, None
    record = dict(count=count + 1, last_resume=now, progress=mark, first=first, total=total + 1,
                  wave=journal.get("wave", 1))
    if waits_for_parts:
        record["waiting"] = "parts_open"
    return "resume", record


def will_retry(directory, journal, repo):
    """True if the sweep takes this run up now or after a pause that is not over. Writes nothing."""
    try:
        return (not entry_parts.stopped(directory)
                and _decision(directory, journal, repo, in_pause="resume")[0] == "resume")
    except _READ_ERRORS:
        return False


def _detached_own_chat(deps, journal_origin):
    """True when a detached scan must not record or resend for its own starter chat."""
    if not deps.detached:
        return False
    session = deps.origin()
    if session is None:
        return False
    return notify._valid_session_id(journal_origin, "origin", None) == session


def _notice_exhausted(record, fields, origin):
    """Only a recorded third unknown for this warning counts as told."""
    return (record.get("outcome") == "unknown" and not notify.needs_resend(record)
            and record.get("origin") == origin and record.get("report_sha256") == notify._report_digest(fields))


def _notice_due(directory, journal, reason):
    """Return the marker to write, the warning to send, and whether a legacy marker must be removed."""
    marker = directory / ("stuck" if reason == "stuck" else "sweep-notified")
    path = directory / "notify.json"
    record = entry._read_notify_record(path) or {}
    # Older sweeps wrote a marker after the first unanswered report or warning, without a count.
    has_marker = marker.exists()
    legacy_unknown = record.get("outcome") == "unknown" and "unanswered" not in record
    if has_marker and not legacy_unknown:
        return None, None, False
    if notify.needs_resend(record) and time.time() - path.stat().st_mtime < _NOTICE_PAUSE:
        return None, None, False
    fields = dict(repo=journal["repo"], phase=journal.get("phase", "go"), state="needs_human", reason=reason,
                  next_step=f"Inspect run {directory.name}")
    # A sweep interrupted after the third write only needs to restore the marker.
    if _notice_exhausted(record, fields, journal.get("origin")):
        return marker, None, False
    return marker, fields, has_marker


def _send_notice(directory, fields, origin, deps):
    outcome = deps.notify(directory, fields, origin, "handoff")
    if outcome == "unknown":
        record = entry._read_notify_record(directory / "notify.json") or {}
        return _notice_exhausted(record, fields, origin)
    return outcome in ("sent", "no_origin", "same_session")


def _mark_stuck_notified(directory):
    path = directory / "resumes.json"
    try:
        if not path.exists():
            return
        record = entry_wait._read_regular_json(path)
        if not record.get("stuck_notified"):
            entry._write_json(path, dict(record, stuck_notified=True))
    except Exception:
        pass


def _notice(directory, journal, deps, reason):
    if entry_parts.stopped(directory) or _detached_own_chat(deps, journal.get("origin")):
        return
    try:
        if _notice_due(directory, journal, reason)[0] is None:
            return
        # Another sweep can arrive before notify records the in-flight report.
        with ship.file_lock(directory / "sweep-notice.lock", readonly=False):
            if entry_parts.stopped(directory):
                return
            marker, fields, discard_marker = _notice_due(directory, journal, reason)
            if marker is None:
                return
            if fields is not None:
                if discard_marker:
                    marker.unlink(missing_ok=True)  # Discard a legacy marker before replacing its record.
                if not _send_notice(directory, fields, journal.get("origin"), deps):
                    return
            marker.touch(mode=0o600, exist_ok=False)
            if reason == "stuck":
                _mark_stuck_notified(directory)
    except Exception:
        pass  # A busy lock or notification failure leaves the sweep decision intact.


def _notify_failed(directory):
    """True if the last report failed or got no answer and has to be sent again."""
    record = entry._read_notify_record(directory / "notify.json")
    return record is not None and notify.needs_resend(record)


def resume_locked(directory, journal, deps, repo):
    # Another driver could have finished between the second probe and this lock.
    skip = entry._refused(journal["phase"], "sweep_skipped")
    if not _idle(directory, locked=True):
        return skip
    action, record = _decision(directory, journal, repo)
    if action != "resume":
        return skip
    path = directory / "resumes.json"
    previous = entry_wait._read_regular_json(path) if path.exists() else {}
    budget_reset = _budget_reset(directory, previous, journal, record["progress"])

    def check_stop():
        if entry_parts.stopped(directory):
            raise entry.PhaseRefused("stop_requested", deps.manual_command("resume", journal))

    def on_wait(reason=None, pr=None):
        check_stop()
        record_wait(reason, pr)

    def record_wait(reason=None, pr=None):
        # File waits checkpoint the entry journal before sleeping. Signature
        # polling can spend hours in a running ship phase without a checkpoint.
        if reason is None and journal["status"] == "waiting":
            reason = journal["reason"]
        wave = journal.get("wave", 1)
        if reason not in _WAIT or (deps.notified_wait == reason and record.get("wave") == wave):
            return
        record.update(count=0, waiting=reason, wave=wave)
        entry._write_json(path, record)
        deps.notified_wait = None
        if previous.get("waiting") != reason or previous.get("wave") != wave:
            need = "a signature" if reason == "awaiting_signature" else "files"
            fields = dict(phase=journal["phase"], repo=repo, reason=reason, state="waiting", pr=pr,
                          next_step=f"Run {directory.name} is still waiting for {need} in wave {wave}")
            entry._send(deps, directory, fields, journal.get("origin"))
        deps.notified_wait = reason

    if journal["status"] == "waiting":
        record_wait()
    else:
        entry._write_json(path, record)
    (directory / "stuck").unlink(missing_ok=True)
    had_sweep_notified = (directory / "sweep-notified").exists()
    prior_notify = entry._read_notify_record(directory / "notify.json") if had_sweep_notified else None
    deps.on_wait = on_wait
    deps.before_phase = check_stop
    try:
        result = entry._run(directory, journal, deps)
    finally:
        deps.on_wait = deps.before_phase = None
    # Clear stale sweep notice and release-attempt markers once a resumed run finishes cleanly,
    # so a future unrelated needs_human failure is not silently suppressed.
    (directory / "sweep-notified").unlink(missing_ok=True)
    (directory / _RELEASE_ATTEMPTS_FILE).unlink(missing_ok=True)
    if had_sweep_notified and prior_notify is not None and not notify.needs_resend(prior_notify):
        if entry._read_notify_record(directory / "notify.json") == prior_notify:
            (directory / "notify.json").unlink(missing_ok=True)
    if result["reason"] in _BUSY:
        # A busy host spends no try, but never restore stale recovery indicators that _decision()
        # already consumed (otherwise an unrecovered busy loop could reset first/total forever).
        if not previous:
            spared = dict(count=0, last_resume=record["last_resume"], progress=record["progress"],
                          wave=record["wave"], busy_only=True)
        elif budget_reset:
            spared = dict(count=0, last_resume=record["last_resume"], progress=record["progress"],
                          wave=record["wave"])
        else:
            spared = dict(previous)
            if journal["status"] != "waiting":
                spared.pop("waiting", None)
            if journal["reason"] not in _BUSY:
                spared.pop("busy_only", None)
            spared.pop("stuck_notified", None)
        entry._write_json(path, dict(spared, first=record["first"], total=record["total"]))
    elif result["reason"] in _WAIT and result["reason"] != deps.notified_wait:
        record_wait(result["reason"])
    if result["reason"] not in _BUSY | _WAIT and result["status"] != "done":
        try:
            current = entry_wait._read_regular_json(directory / "journal.json")
            action, _ = _decision(directory, current, repo)
            if action == "stuck":
                _notice(directory, current, deps, "stuck")
            elif action not in (None, "resume", "paused") and not _notify_failed(directory):
                # _run already sent the phase outcome to the starter.
                (directory / "sweep-notified").touch(mode=0o600)
        except _READ_ERRORS:
            pass
    return result


def _failed_report(directory, journal):
    """Only a report that can be built from the journal can spend a retry slot."""
    try:
        if (journal.get("auto_resume") is not True or entry_parts.stopped(directory) or _stop_refusal(journal)
                or not isinstance(journal.get("repo"), str) or not journal["repo"].strip()
                or not _notify_failed(directory) or not _journal_fresh(directory / "journal.json")
                or time.time() - (directory / "notify.json").stat().st_mtime <= _NOTICE_PAUSE):
            return None
        return entry._report_fields(journal, journal)
    except Exception:
        return None


def _resend_report(deps, directory, journal):
    if entry_parts.stopped(directory):
        return False
    # A resume writes its journal and report under this lock. Leave a changed run to the next scan.
    with deps.lock(directory) as lock:
        if (entry_parts.stopped(directory) or lock.refusal is not None or not _locks_free(directory, locked=True)
                or journal != entry_wait._read_regular_json(directory / "journal.json")):
            return False
        fields = _failed_report(directory, journal)
        if fields is None:
            return False
        entry._send(deps, directory, fields, journal.get("origin"))
        return True


def _due_reports(folders, *, deps=None):
    """List the two longest-waiting retries and send them only for a real sweep."""
    pending = []
    for directory in folders:
        try:
            tried = (directory / "notify.json").stat().st_mtime
            if time.time() - tried > _NOTICE_PAUSE and _notify_failed(directory):
                pending.append((tried, directory))
        except OSError:
            continue
    due = {}
    for _, directory in sorted(pending):
        try:
            journal, action = _look(directory, check=deps is None)
            if action != "resend_report":
                continue
            if deps is not None and _detached_own_chat(deps, journal.get("origin")):
                continue
            if deps is not None:
                if not _resend_report(deps, directory, journal):
                    continue
                print(f"workro go: {directory.name} {action}", file=sys.stderr, flush=True)
            due[directory.name] = action
            if len(due) == 2:
                break
        except Exception:
            continue
    return due


def _entry_peer_state_dirs(env=None):
    cfg_dir = resolve_config_dir(env=env) if isinstance(env, dict) else resolve_config_dir()
    return host_reservations.read_entry_peers(config_dir=cfg_dir, lock_timeout_s=0.25)


def _run_folders(state_dirs, default_entry):
    """All run folders of the registered and the default entry folders, the newest journal first."""
    folders = {p.parent for p in map(Path, state_dirs) if p.parent.parent.name == "entry" and _ENGINE.fullmatch(p.name)}
    # A run that was killed before its registration has only its folder.
    for parent in {folder.parent for folder in folders} | {default_entry}:
        try:
            folders.update(p for p in parent.iterdir() if p.is_dir() and not p.is_symlink())
        except OSError:
            continue

    def age(folder):
        try:
            return -(folder / "journal.json").stat().st_mtime
        except OSError:
            return 0

    return sorted(folders, key=lambda folder: (age(folder), folder))


def _look(directory, *, check=False):
    """Look twice at one run. Return its journal and what to do, or None for each that does not exist."""
    if entry_parts.stopped(directory) or not directory.is_dir():
        return None, None
    try:
        try:
            journal = entry_wait._read_regular_json(directory / "journal.json")
        except _READ_ERRORS:
            # The immutable destination can authorize a warning only.
            journal = entry_wait._read_regular_json(directory / "origin.json")
            if journal.get("parent") and not (directory / "journal.json").exists():
                return None, None  # The split order was stopped while it made this folder, and makes it again.
        repo = journal.get("repo")
        if journal.get("status") == "done":
            if _failed_report(directory, journal) and _locks_free(directory, check=check):
                return journal, "resend_report"
            return None, None
        if not _eligible(journal, repo) or not _idle(directory, check=check):
            return None, None
        if not isinstance(repo, str) or not repo:
            raise ValueError("invalid repo")
    except FileNotFoundError:
        return None, "unreadable_journal" if (directory / "journal.json").exists() else None
    except _READ_ERRORS:
        return None, "unreadable_journal"
    try:
        action, _ = _decision(directory, journal, repo)
        if action == "paused":
            return None, None
        if action is None:
            if _failed_report(directory, journal):
                action = "resend_report"
            else:
                if journal.get("status") != "refused":
                    time.sleep(0.05)
                return None, None
    except _READ_ERRORS as exc:
        action = getattr(exc, "code", None) or (str(exc) if isinstance(exc, ship.Refused) else "unreadable_journal")
    # Sleep only before taking a live action; skip on already-settled notices whose marker is written.
    if action in ("resume", "resend_report", "unknown_submitted"):
        needs_double_look = True
    else:
        try:
            needs_double_look = _notice_due(directory, journal, action)[0] is not None
        except Exception:
            needs_double_look = True
    if needs_double_look:
        time.sleep(0.05)
        if not _idle(directory, check=check):
            return None, None
    return journal, action


def _launch(directory, journal, executable, env, session_error):
    if (journal["phase"] in ("split", "drive") or journal.get("deferred")) and session_error(env["WORKRO_CONFIG_DIR"], env):
        return "orca_session_env_missing"
    spawn(directory, executable, env, "--auto-resume", journal["repo"])
    return "resume"


def without_orca_provider_tree(env):
    """Drop ORCA_PROVIDER_TREE so background work is not stopped when its starter chat ends."""
    return {k: v for k, v in env.items() if k != "ORCA_PROVIDER_TREE"}


def _open_resume_log(path):
    """Open resume.log for append without following symlinks or non-regular files."""
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)

    def _opener(target, _flags):
        fd = os.open(target, flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "resume.log must be a regular file", os.fspath(target))
        except Exception:
            os.close(fd)
            raise
        return fd

    return open(path, "ab", opener=_opener)


def spawn(directory, executable, env, *options):
    """Start a detached resume of one run, with its output in the folder of the run."""
    cmd = [executable, "--state-dir", str(directory.parent.parent), "go", "--resume", directory.name, *options]
    with _open_resume_log(directory / "resume.log") as output:
        return subprocess.Popen(cmd, env=without_orca_provider_tree(env), stdin=subprocess.DEVNULL, stdout=output,
                                stderr=subprocess.STDOUT, start_new_session=True)


def check(deps):
    """Return what a sweep would do now. Start, send and write nothing."""
    due, checked_reports = {}, False
    state_dirs = list(deps.read_state_dirs()) + _entry_peer_state_dirs(getattr(deps, "env", None))
    folders = _run_folders(state_dirs, deps.default_entry_dir())
    for directory in folders:
        try:
            journal, action = _look(directory, check=True)
            if not action or journal is None:
                continue
            if action == "resend_report":
                if not checked_reports:
                    checked_reports = True
                    due.update(_due_reports(folders))
                continue
            if action == "resume":
                if entry_bot_repo.decide(journal["repo"])[1] is not None:
                    continue
            elif _notice_due(directory, journal, action)[1] is None:
                continue
            due[directory.name] = action
        except Exception:
            continue
    return due


def child_env(env):
    """Drop the WORKRO_ variables of the caller from env, but keep its configuration folder."""
    return without_orca_provider_tree({**{k: v for k, v in env.items() if not k.startswith("WORKRO_")},
                                       "WORKRO_CONFIG_DIR": str(resolve_config_dir(env=env).resolve())})


def _engine_may_have_unsettled_seats(engine):
    """Stat-cached lock-free pre-check: False guarantees _unsettled_attempts(rows) is empty."""
    try:
        summary = host_reservations._read_ledger_summary_cached(str(engine), ignore_fragment=False)
    except host_reservations.HostReservationError:
        return True  # Fail closed: let the locked path inspect/report the ledger.
    return bool(summary.unsettled_reconcile or summary.has_operator_override)


def _release_seats(directory, executable, env, *, stopped):
    """Ask the strict release for each finished local worker whose seat is taken, and for each open local review
    of a stopped run. Only Orca's proof frees a seat. Return True if a release was started."""
    candidates = [engine for engine in _engines(directory) if _engine_may_have_unsettled_seats(engine)]
    if not candidates or not _locks_free(directory):
        return False  # Already settled, or a driver that still runs collects its workers itself.
    started = False
    for engine in candidates:
        ledger = Ledger(str(engine))
        # A start by hand holds this lock until its submission and its timeout are both written.
        with ledger.exclusive_lock():
            rows = ledger.read_events()
        cleanups = host_reservations.completed_worker_cleanups(rows)
        finished = [rows[cleanup.submit_index] for cleanup in cleanups.values() if not cleanup.released]
        # The release works on the node, and frees one with a timed out start without asking Orca.
        unknown = host_reservations.unknown_submitted_nodes([row for i, row in enumerate(rows) if i not in cleanups])
        for attempt in _unsettled_attempts(rows):
            event = attempt["event"]
            wanted = (stopped and event.get("node_type") == "review"
                      or any(host_reservations._same_attempt(submit, event) for submit in finished))
            if attempt["host"] != "local" or not wanted or event["node"] in unknown:
                continue
            cmd = [executable, "--state-dir", str(engine), "release", event["node"], "--verify-stopped",
                   "--reason", "the run was stopped" if stopped else "the worker has finished"]
            subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
            started = True
            _RELEASE_SPAWNED.value = True
    return started


def _unknown_release_key(directory):
    """Stable signature of currently unsettled attempts so repeated failed releases are bounded per target."""
    targets = []
    for engine in sorted(_engines(directory), key=lambda p: p.name):
        try:
            rows = _read_ledger_events(engine)
        except _READ_ERRORS:
            return None
        for attempt in _unsettled_attempts(rows):
            event = attempt["event"]
            targets.append([engine.name, event.get("node"), event.get("attempt"), event.get("sample_ref")])
    targets.sort(key=lambda item: tuple("" if x is None else str(x) for x in item))
    return targets


def _read_release_attempts(directory, key):
    path = directory / _RELEASE_ATTEMPTS_FILE
    try:
        record = entry_wait._read_regular_json(path)
    except FileNotFoundError:
        return 0
    except _READ_ERRORS:
        return _MAX_RELEASE_ATTEMPTS
    if record.get("key") != key:
        return 0
    attempts = record.get("attempts")
    return attempts if type(attempts) is int and attempts >= 0 else _MAX_RELEASE_ATTEMPTS


def _write_release_attempts(directory, key, attempts):
    entry._write_json(directory / _RELEASE_ATTEMPTS_FILE, dict(key=key, attempts=attempts))


def _rollback_release_attempts(directory, key, attempts):
    try:
        if attempts > 0:
            _write_release_attempts(directory, key, attempts)
        else:
            (directory / _RELEASE_ATTEMPTS_FILE).unlink(missing_ok=True)
    except Exception:
        pass


def _try_release_unknown(directory, executable, env):
    """Serialize release attempts per run directory, persisting the incremented cap before spawning.

    Returns "started" if a release was spawned, "busy" if another sweep holds the release lock,
    or "not_started" if no release was started (cap exhausted, nothing releasable, or error).
    """
    try:
        with ship.file_lock(directory / _RELEASE_LOCK_FILE, readonly=False):
            release_key = _unknown_release_key(directory)
            attempts = _read_release_attempts(directory, release_key)
            if attempts >= _MAX_RELEASE_ATTEMPTS:
                return "not_started"
            try:
                _write_release_attempts(directory, release_key, attempts + 1)
            except Exception:
                return "not_started"
            _RELEASE_SPAWNED.value = False
            try:
                started = _release_seats(directory, executable, env, stopped=False)
            except Exception:
                if not getattr(_RELEASE_SPAWNED, "value", False):
                    _rollback_release_attempts(directory, release_key, attempts)
                return "not_started"  # Asking for the release must never cost the person the notice.
            if not started:
                _rollback_release_attempts(directory, release_key, attempts)
                return "not_started"
            return "started"
    except ship.Refused as exc:
        return "busy" if str(exc) == "ship_busy" else "not_started"
    except Exception:
        return "not_started"


def _record_stop(directory, deps, executable):
    """Record the stop of a run whose process ended without a last write. Tell nobody: a person made the stop."""
    try:
        journal = entry_wait._read_regular_json(directory / "journal.json")
    except FileNotFoundError:
        return  # The split order was stopped while it made this folder.
    if journal.get("status") not in ("running", "waiting"):
        return
    command = [executable, "--state-dir", str(directory.parent.parent), "go", "--resume", directory.name]
    updates = dict(status="refused", reason="stop_requested", next_command=shlex.join(command))
    if entry_wait._sleeping_peer(journal):
        # The new reason hides the wait for files, so clear what a resume after that wait reads again.
        updates.update(base_sha="", engine_commit="", engine_prepared=False)
    entry_bot_repo._write_merged_journal(deps, directory, journal, updates)


def sweep(_repo, deps, executable, session_error):
    """Resume or report the stopped runs of all repos. The repo of the caller does not narrow the scan."""
    env = child_env(deps.env)
    results, checked_reports = {}, False
    state_dirs = list(deps.peer_state_dirs(timeout=0.25)) + _entry_peer_state_dirs(deps.env)
    folders = _run_folders(state_dirs, deps.default_entry_dir())
    for directory in folders:
        try:
            if entry_parts.stopped(directory):
                release_error = None
                try:
                    _release_seats(directory, executable, env, stopped=True)
                except Exception as exc:
                    release_error = exc
                    print(
                        f"workro go: {directory.name} release_seats failed ({getattr(exc, 'code', type(exc).__name__)})",
                        file=sys.stderr,
                        flush=True,
                    )
                _record_stop(directory, deps, executable)
                if release_error is not None:
                    raise release_error
                continue
            journal, action = _look(directory)
            if not action:
                continue
            started = False
            if action == "unknown_submitted" and _journal_fresh(directory / "journal.json"):
                outcome = _try_release_unknown(directory, executable, env)
                if outcome == "busy":
                    continue
                started = outcome == "started"
                if not started:
                    # Another release can have freed the seat while this scan waited for the ledger.
                    journal, again = _look(directory)
                    if again != action:
                        continue  # The next scan acts on the new answer.
            if action == "resend_report":
                # Retry as soon as the newest due journal is reached, before older idle probes.
                if not checked_reports:
                    checked_reports = True
                    _due_reports(folders, deps=deps)
                continue
            if action == "resume":
                _, refusal = entry_bot_repo.decide(journal["repo"])
                action = refusal or _launch(directory, journal, executable, env, session_error)
            elif journal is not None and not started:
                _notice(directory, journal, deps, action)
        except Exception as exc:
            action = f"sweep failed ({type(exc).__name__})"
        results[directory.name] = action
        # A scan can be cut short, so show each action at once.
        print(f"workro go: {directory.name} {action}", file=sys.stderr, flush=True)
    try:
        entry_bot_repo.record_merges(folders, deps)
    except Exception:
        pass  # Recording bot merges must not change what the sweep returns.
    return results


def _delete_folder(path):
    """Delete one folder, also one with read-only folders in it, but nothing below a mount."""
    # os.walk lists a folder only after the loop body has set its mode.
    for root, names, _ in itertools.chain([("", [path], [])], os.walk(path)):
        for folder in (os.path.join(root, name) for name in names):
            if os.path.islink(folder):
                continue  # os.walk names a link to a folder too, and chmod would follow it.
            if os.path.ismount(folder):
                raise OSError(errno.EBUSY, "something is mounted there")
            os.chmod(folder, 0o700)
    shutil.rmtree(path)


def _scratch_kept(path, exc):
    err = sys.stderr
    if err is None:
        return
    try:
        reason = getattr(exc, "strerror", None) or type(exc).__name__
        line = f"workro go: {path} not deleted ({reason})\n"
        try:
            fd = err.fileno()
        except (AttributeError, OSError):  # In-memory stderr.
            err.write(line)
        else:
            # A failed buffered write would be retried at interpreter exit and change the exit code.
            os.write(fd, line.encode("utf-8", "backslashreplace"))
    except Exception:
        pass  # A closed stderr must not change the end of the scan.


def delete_scratch(deps):
    """Delete the temporary files of each local attempt whose release the ledger confirms. Never raise."""
    try:
        state_dirs = deps.read_state_dirs()
    except Exception as exc:
        return _scratch_kept("temporary files", exc)
    for state_dir in state_dirs:
        parent = os.path.join(state_dir, "tmp")
        try:
            try:
                present = {os.path.join(parent, name) for name in os.listdir(parent)}
            except FileNotFoundError:
                continue
            if not present:
                continue
            events = host_reservations._read_ledger_events_readonly(state_dir, ignore_fragment=True)
        except Exception as exc:
            _scratch_kept(parent, exc)
            continue
        for row in events:
            if row["type"] != "worker_release" or row.get("status") not in ("released", "stopped_and_released"):
                continue
            path = parent
            try:
                path = exec_local.scratch_path(state_dir, row.get("graph"), row.get("node"),
                                               row.get("attempt"), row.get("placement"))
                if path not in present:
                    continue
                present.remove(path)
                if exec_local._lstat_real_scratch_dir(path, parent) is not None:
                    _delete_folder(path)
            except Exception as exc:
                _scratch_kept(path, exc)
