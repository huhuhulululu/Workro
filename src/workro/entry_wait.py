"""Order concurrent go runs by start time, after any run that already writes."""
from __future__ import annotations

import fcntl
import json
import math
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import time

from . import host_reservations, intake_split, plan_check

DEFAULT_WAIT_DEADLINE_S = 12 * 60 * 60
DEFAULT_POLL_INTERVAL_S = 5
_PR_POLL_INTERVAL_S = 60
_READ_ERRORS = (OSError, ValueError, KeyError, TypeError, RecursionError)


def _read_regular_text(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"expected a regular file: {path}")
        return stream.read()


def _read_regular_json(path):
    doc = json.loads(_read_regular_text(path))
    if not isinstance(doc, dict):
        raise ValueError(f"expected an object: {path}")
    return doc


def _journal_order_time(journal, path):
    if "started_at" not in journal:
        return path.with_name(journal["goal_file"]).stat().st_mtime
    value = journal["started_at"]
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("invalid started_at")
    return value


def _probe_run_lock(run_dir):
    try:
        fd = os.open(Path(run_dir) / "run.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return "not_held"
    except OSError:
        return "unknown"
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return "unknown"
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return "not_held"
    except BlockingIOError:
        return "held"
    except OSError:
        return "unknown"
    finally:
        os.close(fd)


def _plan_paths(journal):
    plan = Path(journal["plan_dir"])
    paths = {p for p in plan.iterdir() if p.suffix == ".json" and not p.name.startswith(".")} if plan.exists() else set()
    for task in journal.get("deferred", []):
        if not task or Path(task).name != task:
            raise ValueError("invalid deferred task")
        paths.add(plan / f"{task}.json")
    return sorted(paths)


def _collect_run_files(journal):
    if journal["phase"] in ("handoff", "split") and journal["status"] != "refused":
        return None
    try:
        listed = set(journal.get("specs", [])) | set(journal.get("wave_specs", []))
        if not listed:
            return None
        files = set()
        for path in set(_plan_paths(journal)).union(map(Path, listed)):
            files.update(plan_check._spec_allowed_files(_read_regular_json(path), str(path)))
        return files
    except _READ_ERRORS:
        return None


def _writer_activity(events, prefix=""):
    # A released worker can confirm a failed receipt. An operator override
    # alone frees a seat without confirming the writer's terminal state.
    types = {e.get("node"): e["node_type"] for e in events if e.get("node_type")}
    writers = []
    sent = False
    for _, event in host_reservations.replay_activity(events):
        node = event.get("node", "")
        if not isinstance(node, str) or not node.startswith(prefix):
            continue
        writer = types.get(node) == "implement" if node in types else node.endswith("-impl")
        if not writer or (event["type"] == "worker_release" and event.get("status") == "operator_override"):
            continue
        sent |= host_reservations._activity_state(event) is not None
        writers.append(event)
    return sent, bool(host_reservations._extract_unsettled_ledger_attempts(writers))


def _self_writer_started(run_dir, journal):
    wave_specs = journal["wave_specs"]
    if wave_specs and set(wave_specs) <= {c["spec"] for c in journal["children"] if c.get("pr")}:
        return True
    state_dir = Path(journal["state_dir"])
    prefix = ""
    if journal["wave"] > 1 and state_dir == run_dir / "engine":
        prefix = f"{journal['run']}-w{journal['wave']}-"
    events = host_reservations._read_ledger_events_readonly(str(state_dir))
    return _writer_activity(events, prefix)[0]


def _peer_wave_still_waits(peer, journal):
    # A later wave without a writer goes through this wait itself. Leftovers of
    # its earlier waves must not make both runs wait for each other.
    if journal["phase"] != "drive" or journal.get("wave", 1) == 1:
        return False
    try:
        return not _self_writer_started(peer, journal)
    except _READ_ERRORS:
        return False


def _inspect_peer_ledgers(journal, engine_dirs):
    dirs = set(engine_dirs)
    dirs.add(Path(journal["state_dir"]))
    dirs.update(Path(c["engine_state_dir"]) for c in journal["children"] if c.get("engine_state_dir"))
    sent = in_flight = False
    prs, unreadable = set(), []
    for directory in sorted(dirs):
        try:
            events = host_reservations._read_ledger_events_readonly(str(directory))
            prs.update(e[k] for e in events for k in ("pr_number", "pr") if type(e.get(k)) is int and e[k] > 0)
            submitted, active = _writer_activity(events)
        except _READ_ERRORS:
            unreadable.append(str(directory / "ledger.jsonl"))
            continue
        sent |= submitted
        in_flight |= active
    return sent, in_flight, prs, unreadable


def _journal_pr_sets(journal, ledger_prs):
    children = [c["pr"] for c in journal["children"] if c.get("pr")]
    settled = {int(pr) for pr in journal["merges"]}
    if (journal["phase"], journal["status"], journal["reason"]) == ("ship", "refused", "pr_not_open"):
        # Ship visits children in order and stops at the first unmerged, closed PR.
        for pr in children:
            if pr not in settled:
                settled.add(pr)
                break
    named = set(children) | ledger_prs | settled
    return named, named - settled


def _younger_journal(doc):
    # Each child can independently identify a PR, a spec and a ledger. A bad
    # field cannot discard the evidence from the others or the registered ledgers.
    children = []
    if isinstance(doc.get("children"), list):
        for child in doc["children"]:
            if not isinstance(child, dict):
                continue
            child = child.copy()
            if type(child.get("pr")) is not int:
                child.pop("pr", None)
            if not isinstance(child.get("engine_state_dir"), str):
                child.pop("engine_state_dir", None)
            children.append(child)
    return dict(doc, children=children)


def _pull_state(deps, repo, pr, cache, clock):
    now = clock()
    if pr not in cache or now >= cache[pr][0]:
        try:
            info = deps.pull(repo, pr)
            if info.get("merged") is True or info.get("state") == "closed":
                state = "settled"
            elif info.get("state") == "open":
                state = "open"
            else:
                raise ValueError("unknown pull request state")
        except Exception:
            # A failed read does not take back an open state seen before.
            state = "last_seen_open" if pr in cache and cache[pr][1] in ("open", "last_seen_open") else "unreadable"
            if pr not in cache or cache[pr][1] != state:
                print(f"workro go: could not read pull request #{pr} for {repo}", file=sys.stderr)
        cache[pr] = (clock() + _PR_POLL_INTERVAL_S, state)
    return cache[pr][1]


def _find_blockers(run_dir, journal, my_order, my_files, deps, cache, clock, younger_journals):
    groups = {}
    for raw in deps.peer_state_dirs():
        engine = Path(raw)
        peer = engine.parent
        if (peer == run_dir or peer.parent.name != "entry" or not re.fullmatch(r"engine(?:-w[1-9][0-9]*)?", engine.name)
                or not peer.is_dir()):
            continue
        groups.setdefault(peer, set()).add(engine)

    blockers = {}
    for peer, dirs in groups.items():
        path = peer / "journal.json"
        # Probe before reading the snapshot. A live owner may publish a PR and
        # exit during the reads. Only a subsequent observation can call it dead.
        lock = _probe_run_lock(peer)
        readable = True
        younger = peer in younger_journals
        try:
            try:
                doc = _read_regular_json(path)
            except _READ_ERRORS as exc:
                if not younger:
                    if isinstance(exc, FileNotFoundError) and lock == "not_held":
                        continue
                    raise
                # Keep the peer's known order and PR numbers across a failed poll.
                doc = younger_journals[peer]
                readable = False
            run, repo = doc["run"], doc["repo"]
            if run == journal["run"] or repo != journal["repo"]:
                continue
            if readable:
                younger = (_journal_order_time(doc, path), run) >= my_order
                if younger:
                    doc = younger_journals[peer] = _younger_journal(doc)
            files = _collect_run_files(doc)
            shared = ()
            if my_files is not None and files is not None:
                conflicts = ((a, b) for a in my_files for b in files if plan_check.paths_conflict(a, b))
                shared = tuple(sorted({path for pair in conflicts for path in pair}))
                if not shared:
                    continue
            sent, active, ledger_prs, unreadable = _inspect_peer_ledgers(doc, dirs)
            try:
                named, open_prs = _journal_pr_sets(doc, ledger_prs)
            except _READ_ERRORS:
                if not younger:
                    raise
                # A bad merge record cannot settle a PR. Check its state directly.
                named = open_prs = ledger_prs | {c["pr"] for c in doc["children"] if c.get("pr")}
            ignored = ("settled", "unreadable") if younger else ("settled",)
            open_prs = {pr for pr in sorted(open_prs) if _pull_state(deps, repo, pr, cache, clock) not in ignored}
            if younger:
                if not readable:
                    unreadable = []
                if not (open_prs or unreadable) and (not active or _peer_wave_still_waits(peer, doc)):
                    continue
            elif not (open_prs or active or unreadable or lock == "unknown"):
                if doc["status"] == "refused" and not sent:
                    continue
                if lock == "not_held":
                    continue
                if not doc["deferred"] and (named or (doc["phase"], doc["status"]) == ("ship", "done")):
                    continue
            details = [f"phase={doc['phase']}", f"status={doc['status']}", "shared_files=" + (", ".join(shared) or "unknown")]
            details.extend(f"#{pr}" for pr in sorted(open_prs or (named if lock == "not_held" else ())))
            details.extend(f"unreadable ledger={p}" for p in unreadable)
            if lock == "unknown":
                details.append("run.lock=unknown")
            if lock == "not_held":
                if peer.parent == run_dir.parent:
                    command = deps.manual_command("resume", doc)
                else:
                    command = shlex.join(["workro", "--state-dir", str(peer.parent.parent), "go", "--resume", run])
                details.append(f"resume={command}")
            label = "dead run" if lock == "not_held" else "run"
            blockers[run] = (shared, f"waiting for {label} {run} ({', '.join(details)})")
        except _READ_ERRORS:
            if younger:
                continue
            blockers[str(path)] = ((), f"waiting on unreadable journal {path}")
    return blockers


def _load_task(path, run_dir):
    spec = _read_regular_json(path)
    prompt = path.parent / spec["task_file"]
    if not prompt.resolve().is_relative_to(run_dir):
        raise ValueError("invalid prompt path")
    return dict(spec, task_prompt=_read_regular_text(prompt), depends_on=spec.get("depends_on", spec.get("hard_deps", [])))


def _recheck_after_wait(run_dir, journal, new_base, deps):
    checkout = journal["checkout"]
    reason = "missing_repo_checkout"
    command = "resume"
    if checkout and os.path.isdir(checkout):
        try:
            plan = [_load_task(path, run_dir) for path in _plan_paths(journal)]
            wave = [_load_task(Path(path), run_dir) for path in journal["wave_specs"]]
            if not wave:
                raise ValueError("no specs in this wave")
            pending = {t["id"] for t in wave} | set(journal["deferred"])
            if plan:
                intake_split._check_plan({"tasks": plan}, checkout)
            intake_split._check_plan({"tasks": wave}, checkout)
            intake_split._check_scope({"tasks": [t for t in plan if t["id"] in pending]}, checkout, new_base)
            intake_split._check_scope({"tasks": wave}, checkout, new_base)
            return None
        except intake_split.SplitRefused as exc:
            print(intake_split.render_refusal(exc)[0], file=sys.stderr)
            reason, command = exc.kind, "go"
        except _READ_ERRORS:
            reason = "plan_dir_incomplete"
    return dict(phase="drive", status="refused", reason=reason, next_command=deps.manual_command(command, journal), updates={})


def before_phase(run_dir, journal, *, deps, save):
    if not hasattr(deps, "announce_state_dir") or not hasattr(deps, "peer_state_dirs"):
        return None
    deps.announce_state_dir(journal["state_dir"])
    if journal["phase"] != "drive" or _self_writer_started(run_dir, journal):
        return None

    path = run_dir / "journal.json"
    my_order = (_journal_order_time(journal, path), journal["run"])
    files = _collect_run_files(journal)
    clock = getattr(deps, "clock", time.time)
    limit = clock() + deps.wait_deadline
    cache, younger_journals, previous = {}, {}, None
    waiting = dict(phase="drive", status="waiting", reason="awaiting_files",
                   next_command=deps.manual_command("resume", journal), updates={})
    while True:
        blockers = _find_blockers(run_dir, journal, my_order, files, deps, cache, clock, younger_journals)
        remaining = limit - clock()
        if not blockers:
            if previous is not None and remaining <= 0:
                return waiting
            break
        if journal["base_sha"]:
            # An empty drive base means validation is pending. It survives a
            # killed sleep, a fetch failure and a refused check without a new key.
            journal.update(base_sha="", status="waiting", reason="awaiting_files", next_command=waiting["next_command"])
            save(path, journal)
        signature = {run: shared for run, (shared, _) in blockers.items()}
        if signature != previous:
            for run in sorted(blockers):
                print(f"entry_wait: {blockers[run][1]}", file=sys.stderr)
            previous = signature
        if remaining <= 0:
            return waiting
        getattr(deps, "sleep", time.sleep)(min(deps.wait_poll_interval, remaining))
        if clock() >= limit:
            return waiting

    if journal["base_sha"] and journal["reason"] != "awaiting_files":
        return None
    # Older awaiting_files journals still have their split base. Invalidate it
    # before the fetch so even a failed refresh will be retried on resume.
    if journal["base_sha"]:
        journal["base_sha"] = ""
        save(path, journal)
    base = deps.base_sha(journal["repo"])
    refusal = _recheck_after_wait(run_dir, journal, base, deps)
    if refusal is None:
        journal.update(base_sha=base, status="running", reason="", next_command="")
        save(path, journal)
    return refusal
