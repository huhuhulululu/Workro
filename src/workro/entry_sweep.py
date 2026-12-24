"""Find interrupted go drivers. Only the winning resume spends an attempt."""
from __future__ import annotations

import fcntl
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

from . import deploy_hosts, dispatch, entry, entry_wait, host_reservations, orca_probe, ship, split_worker
from .accept_core import _canonical_sha256
from .accept_policy import ReviewRejected, load_review_state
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
    "refused": _BUSY | {"run_busy", "pr_unverified", "engine start check refused: run_busy: another driver holds run.lock"},
}
_HUMAN = (deploy_hosts.REASONS | deploy_hosts.RETRY_REASONS | {
    "invalid_hosts", "release_mismatch", "deploy_by_hand", "deploy_unconfirmed", "needs_human",
    "head_moved", "pr_not_open", "handoff_start_unknown", "split_start_unknown", "prior_attempt_pending_claim",
    "unknown_submitted", "writer_unconfirmed", "dispatch_unconfirmed", "dispatch_unknown",
}) - {"ok", "host_busy"}
_DELAYS = (60, 300, 1500)
_JOURNAL_HORIZON = 24 * 3600
_EXTENDED_TRIES = 50
_READ_ERRORS = entry_wait._READ_ERRORS + (AttributeError, ship.Refused, split_worker.SplitRefused)


def _engines(directory):
    return [p for p in directory.iterdir() if _ENGINE.fullmatch(p.name)]


def _eligible(journal, repo):
    return (journal.get("repo") == repo and journal.get("auto_resume") is True
            and journal.get("status") != "done")


def _journal_fresh(path):
    try:
        return path.stat().st_mtime >= time.time() - _JOURNAL_HORIZON
    except OSError:
        return False


def _next_command_resumes(next_command):
    if not next_command:
        return True
    if not isinstance(next_command, str):
        return False
    if "--resume" in next_command:
        return True
    if re.search(r"(?:^|\s)go(?:\s|$)", next_command):
        return False
    return False


def _supply_resume(journal):
    if journal.get("status") != "refused":
        return False
    reason = journal.get("reason") or ""
    if reason == "base_sha_unavailable":
        return True
    if journal.get("phase") == "drive":
        return "no_legal_candidate" in reason or "two_reviewer_families_unavailable" in reason
    return False


def _legacy_retry_reason(journal, directory):
    return (journal.get("reason") in _RETRY.get(journal.get("status"), ())
            or _collect_limit_resume(journal, directory))


def _engine_refused_resume(journal, directory):
    if journal.get("status") != "refused":
        return False
    if journal.get("phase") not in ("handoff", "split", "drive"):
        return False
    if not _journal_fresh(directory / "journal.json"):
        return False
    return _next_command_resumes(journal.get("next_command") or "")


def _uses_hard_cap(journal, directory):
    return _supply_resume(journal) or _engine_refused_resume(journal, directory)


def _resume_eligible(journal, directory):
    status = journal.get("status")
    if status == "waiting":
        return journal.get("reason") in _WAIT
    if status == "running":
        return journal.get("reason") in _RETRY["running"]
    if status != "refused":
        return False
    if journal.get("phase") == "ship":
        return _legacy_retry_reason(journal, directory)
    if _legacy_retry_reason(journal, directory):
        return True
    if _supply_resume(journal) and _journal_fresh(directory / "journal.json"):
        return True
    return _engine_refused_resume(journal, directory)


def _resumes_meta(last, now):
    if last is None:
        return now, 0
    total = last.get("total", 0)
    first = last.get("first", now)
    if type(total) is not int or total < 0:
        return None
    if type(first) not in (int, float) or not math.isfinite(first):
        return None
    return first, total


def _delay_for(count, extended):
    if count <= 0:
        return 0
    if not extended:
        return _DELAYS[min(count - 1, len(_DELAYS) - 1)]
    if count < len(_DELAYS):
        return _DELAYS[count - 1]
    return _DELAYS[-1]


def _review_stopped_for_human(directory):
    for engine in _engines(directory):
        runs = engine / "runs"
        if not runs.is_dir():
            continue
        for task in runs.iterdir():
            if not task.is_dir():
                continue
            path = task / "review-state.json"
            if not path.is_file():
                continue
            try:
                state = load_review_state(path)
            except (ReviewRejected, OSError):
                return True
            if state.get("status") == "needs_human" and state.get("escalation") == "needs_human":
                return True
    return False


def _idle(directory, *, locked=False):
    if (directory / "stop").exists() or (not locked and entry_wait._probe_run_lock(directory) != "not_held"):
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
        for parent in (engine / "batch-locks", engine / "runs"):
            try:
                if any(entry_wait._probe_run_lock(child) != "not_held" for child in parent.iterdir()):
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
    (directory / "stop").touch(mode=0o600)
    live = set()
    for engine in _engines(directory):
        try:
            events, _, _, unknown = entry_wait._writer_activity(engine)
            live.update(unknown)
            for attempt in _unsettled_attempts(events):
                event = attempt["event"]
                node = event["node"]
                if event.get("node_type") == "implement" or node.endswith("-impl"):
                    live.add(node)
        except _READ_ERRORS:
            print(f"workro go: {run} unreadable ledger", file=sys.stderr)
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
        rows = host_reservations._read_ledger_events_readonly(str(engine))
        last = _writer_last_row(rows, node)
        if last is not None and _open_collect_timeout_receipt(last):
            if last.get("node_type") == "review":
                return False
            return True
    return False


def _progress_row(event):
    if event.get("type") == "supervisor_message":
        return False
    if _open_collect_timeout_receipt(event):
        return False
    if (event.get("type") == "receipt" and event.get("state") == "retryable_failed"
            and event.get("status") == "backpressure"):
        return False
    return True


def _ledger(engine):
    # Both cloud lanes write the same claim before appending their submit.
    claims = entry_wait._cloud_claims(engine)
    rows = host_reservations._read_ledger_events_readonly(str(engine))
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
            event = dict(event, state="unknown")
        activity.append(event)
        # A released node was explicitly stopped by an operator.  The
        # release frees capacity, but does not make this run safe to relaunch.
        if (event.get("type") == "release" and event.get("status") == "released"
                and event.get("reason") in {"operator_stop", "operator_stopped"}):
            return progress_rows, "operator_stopped"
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
    if _review_stopped_for_human(directory):
        return "needs_human"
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


def _decision_record(last, mark, count, now):
    first, total = _resumes_meta(last, now)
    if first is None:
        return None
    total += 1
    if last is None or "first" not in last:
        first = now
    return dict(count=count + 1, last_resume=now, progress=mark, first=first, total=total)


def _decision(directory, journal, repo, *, treat_pause_as_resume=False):
    if not _eligible(journal, repo):
        return None, None
    engines = _engines(directory)
    if (journal.get("run") != directory.name or journal["phase"] not in entry.PHASE_ORDER
            or Path(journal["state_dir"]) not in engines
            or any(c.get("engine_state_dir") and Path(c["engine_state_dir"]) not in engines for c in journal["children"])):
        return "unreadable_journal", None
    mark = dict(phase=journal["phase"], rows=0, ship={}, merges=journal["merges"], deploy={})
    if problem := _evidence(directory, journal, mark):
        return problem, None
    if not _resume_eligible(journal, directory):
        return None, None
    path = directory / "resumes.json"
    last = entry_wait._read_regular_json(path) if path.exists() else None
    if last is not None and (type(last.get("count")) is not int or last["count"] < 0
                             or not math.isfinite(last.get("last_resume", float("nan")))):
        return "unreadable_journal", None
    if _resumes_meta(last, time.time()) is None:
        return "unreadable_journal", None
    now = time.time()
    if _uses_hard_cap(journal, directory):
        first, total = _resumes_meta(last, now)
        if total >= _EXTENDED_TRIES or now - first > _JOURNAL_HORIZON:
            return "stuck", None
    progressed = bool(last and last.get("progress") != mark)
    count = last["count"] if last and not progressed and journal["status"] != "waiting" else 0
    extended = _supply_resume(journal)
    ceiling = _EXTENDED_TRIES if extended else len(_DELAYS)
    if count >= ceiling:
        delay = _delay_for(count, extended)
        if now - (last or {}).get("last_resume", 0) >= delay:
            return "stuck", None
        return None, None
    delay = _delay_for(count, extended)
    if last and not progressed and now - last["last_resume"] < delay:
        if treat_pause_as_resume:
            return "resume", None
        return None, None
    record = _decision_record(last, mark, count, now)
    if record is None:
        return "unreadable_journal", None
    return "resume", record


def will_retry(directory, journal, repo):
    """True when a sweep would resume this run now or after the current pause."""
    if (directory / "stop").exists() or journal.get("status") == "done":
        return False
    try:
        action, _ = _decision(directory, journal, repo, treat_pause_as_resume=True)
    except _READ_ERRORS:
        return False
    return action == "resume"


def _notice(directory, journal, deps, reason):
    marker = directory / ("stuck" if reason == "stuck" else "sweep-notified")
    try:
        # Another sweep can arrive before notify records the in-flight report.
        with ship.file_lock(directory / "sweep-notice.lock", readonly=False):
            if marker.exists():
                return
            fields = dict(repo=journal["repo"], phase=journal.get("phase", "go"), state="needs_human", reason=reason,
                          next_step=f"Inspect run {directory.name}")
            outcome = deps.notify(directory, fields, journal.get("origin"), "handoff")
            if outcome in ("sent", "unknown", "no_origin", "same_session"):
                marker.touch(mode=0o600, exist_ok=False)
    except Exception:
        pass  # A busy lock or notification failure leaves the sweep decision intact.


def _notify_failed(directory):
    record = entry._read_notify_record(directory / "notify.json")
    return record is not None and record.get("outcome") == "failed"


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

    def check_stop():
        if (directory / "stop").exists():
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
    deps.on_wait = on_wait
    deps.before_phase = check_stop
    try:
        result = entry._run(directory, journal, deps)
    finally:
        deps.on_wait = deps.before_phase = None
    if result["reason"] in _BUSY:
        if previous:
            entry._write_json(path, previous)
        else:
            path.unlink()
    elif result["reason"] in _WAIT and result["reason"] != deps.notified_wait:
        record_wait(result["reason"])
    if result["reason"] not in _BUSY | _WAIT and result["status"] != "done":
        try:
            current = entry_wait._read_regular_json(directory / "journal.json")
            action, _ = _decision(directory, current, repo)
            if action == "stuck":
                _notice(directory, current, deps, "stuck")
            elif action not in (None, "resume") and not _notify_failed(directory):
                # _run already sent the phase outcome to the starter.
                (directory / "sweep-notified").touch(mode=0o600)
        except _READ_ERRORS:
            pass
    return result


def _state_roots(deps):
    return {p.parent for p in map(Path, deps.peer_state_dirs(timeout=0.25))
            if p.parent.parent.name == "entry" and _ENGINE.fullmatch(p.name)}


def _try_hold_run_lock(directory):
    try:
        fd = os.open(directory / "run.lock", os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK)
    except FileNotFoundError:
        try:
            fd = os.open(directory / "run.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK, 0o600)
        except OSError:
            return None
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except (BlockingIOError, OSError):
        os.close(fd)
        return None


def _resend_failed_reports(repo, deps, results):
    now = time.time()
    candidates = []
    try:
        state_roots = sorted(_state_roots(deps))
    except Exception:
        return
    for directory in state_roots:
        try:
            run = directory.name
            if results.get(run) is not None:
                continue
            if (directory / "stop").exists() or not directory.is_dir():
                continue
            if entry_wait._probe_run_lock(directory) != "not_held":
                continue
            journal = entry_wait._read_regular_json(directory / "journal.json")
            if journal.get("auto_resume") is not True or journal.get("repo") != repo:
                continue
            if not _journal_fresh(directory / "journal.json"):
                continue
            notify_path = directory / "notify.json"
            record = entry._read_notify_record(notify_path)
            if not record or record.get("outcome") != "failed":
                continue
            notify_mtime = notify_path.stat().st_mtime
            if now - notify_mtime < 300:
                continue
            candidates.append((notify_mtime, directory, journal))
        except Exception:
            continue
    candidates.sort(key=lambda row: row[0])
    for _, directory, journal in candidates[:2]:
        fd = _try_hold_run_lock(directory)
        if fd is None:
            continue
        try:
            try:
                current = entry_wait._read_regular_json(directory / "journal.json")
                record = entry._read_notify_record(directory / "notify.json")
                if not record or record.get("outcome") != "failed":
                    continue
                fields = entry._report_fields(current, current)
            except Exception:
                continue
            try:
                entry._send(deps, directory, fields, current.get("origin"))
            except Exception:
                pass
        finally:
            os.close(fd)


def sweep(repo, deps, executable, session_error):
    roots = _state_roots(deps)
    env = {k: v for k, v in deps.env.items() if not k.startswith("WORKRO_")}
    env["WORKRO_CONFIG_DIR"] = str(resolve_config_dir().resolve())
    pending, results = {}, {}
    for directory in sorted(roots):
        try:
            if (directory / "stop").exists() or not directory.is_dir():
                continue
            try:
                journal = entry_wait._read_regular_json(directory / "journal.json")
            except _READ_ERRORS:
                # The immutable destination can authorize a warning only.
                journal = entry_wait._read_regular_json(directory / "origin.json")
            if _eligible(journal, repo) and _idle(directory):
                pending[directory] = journal
        except FileNotFoundError:
            if not (directory / "journal.json").exists():
                continue
            results[directory.name] = "unreadable_journal"
        except _READ_ERRORS:
            results[directory.name] = "unreadable_journal"
    if pending:
        time.sleep(0.05)
    for directory, journal in pending.items():
        run = directory.name
        try:
            if not _idle(directory):
                continue
            try:
                action, _ = _decision(directory, journal, repo)
            except _READ_ERRORS as exc:
                action = getattr(exc, "code", None) or (str(exc) if isinstance(exc, ship.Refused) else "unreadable_journal")
            if not action:
                continue
            if action != "resume":
                _notice(directory, journal, deps, action)
            elif (journal["phase"] in ("split", "drive") or journal.get("deferred")) and session_error(env["WORKRO_CONFIG_DIR"], env):
                action = "orca_session_env_missing"
            else:
                cmd = [executable, "--state-dir", str(directory.parent.parent), "go", "--resume", run, "--auto-resume", repo]
                with (directory / "resume.log").open("ab") as output:
                    subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=output,
                                     stderr=subprocess.STDOUT, start_new_session=True)
        except Exception as exc:
            action = f"sweep failed ({type(exc).__name__})"
        results[run] = action
    _resend_failed_reports(repo, deps, results)
    for run, action in results.items():
        print(f"workro go: {run} {action}", file=sys.stderr)
    return results
