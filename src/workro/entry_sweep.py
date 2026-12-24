"""Find interrupted go drivers. Only the winning resume spends an attempt."""
from __future__ import annotations

import math
from pathlib import Path
import re
import subprocess
import sys
import time

from . import deploy_hosts, dispatch, entry, entry_wait, host_reservations, orca_probe, ship, split_worker
from .accept_core import _canonical_sha256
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
_READ_ERRORS = entry_wait._READ_ERRORS + (AttributeError, ship.Refused, split_worker.SplitRefused)


def _engines(directory):
    return [p for p in directory.iterdir() if _ENGINE.fullmatch(p.name)]


def _eligible(journal, repo):
    return (journal.get("repo") == repo and journal.get("auto_resume") is True
            and journal.get("status") != "done")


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


def _decision(directory, journal, repo):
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
    if journal["reason"] not in _RETRY.get(journal["status"], ()) and not _collect_limit_resume(journal, directory):
        return None, None
    path = directory / "resumes.json"
    last = entry_wait._read_regular_json(path) if path.exists() else None
    if last is not None and (type(last["count"]) is not int or last["count"] < 0 or not math.isfinite(last["last_resume"])):
        return "unreadable_journal", None
    progressed = bool(last and last["progress"] != mark)
    count = last["count"] if last and not progressed and journal["status"] != "waiting" else 0
    now = time.time()
    if count >= len(_DELAYS):
        return ("stuck", None) if now - last["last_resume"] >= _DELAYS[-1] else (None, None)
    delay = _DELAYS[count - 1] if count else 0
    if last and not progressed and now - last["last_resume"] < delay:
        return None, None
    return "resume", dict(count=count + 1, last_resume=now, progress=mark)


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
            elif action not in (None, "resume"):
                # _run already sent the phase outcome to the starter.
                (directory / "sweep-notified").touch(mode=0o600)
        except _READ_ERRORS:
            pass
    return result


def sweep(repo, deps, executable, session_error):
    roots = {p.parent for p in map(Path, deps.peer_state_dirs(timeout=0.25))
             if p.parent.parent.name == "entry" and _ENGINE.fullmatch(p.name)}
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
    for run, action in results.items():
        print(f"workro go: {run} {action}", file=sys.stderr)
    return results
