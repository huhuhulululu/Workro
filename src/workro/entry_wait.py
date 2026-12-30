"""Order concurrent go runs by start time before dispatching a writer."""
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

from . import cursor_cloud, dispatch, host_reservations, intake_split, plan_check

DEFAULT_WAIT_DEADLINE_S = 12 * 60 * 60
DEFAULT_POLL_INTERVAL_S = 5
_PR_POLL_INTERVAL_S = 60
_SETTLED_PR_POLL_INTERVAL_S = 600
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


def declared_files(run_dir, journal):
    if journal["phase"] in ("handoff", "split") and journal["status"] != "refused":
        try:
            text = _read_regular_text(Path(run_dir) / journal["goal_file"])
        except _READ_ERRORS:
            return None
        lines = [line for line in text.splitlines() if line.startswith("Allowed files:")]
        if len(lines) != 1:
            return None
        value = lines[0][len("Allowed files:"):]
        if not value.startswith(" "):
            return None
        value = value[1:]
        parts = value.split(", ")
        if not parts or any(
            not part or "," in part or any(ch.isspace() for ch in part)
            for part in parts
        ):
            return None
        return set(parts)
    return _collect_run_files(journal)


def _sleeping_peer(doc):
    return (doc["phase"], doc["status"], doc["reason"]) == ("drive", "waiting", "awaiting_files")


def _save_waiting_journal(path, journal, save, next_command):
    updates = dict(status="waiting", reason="awaiting_files", base_sha="", next_command=next_command)
    if any(journal.get(k) != v for k, v in updates.items()):
        journal.update(updates)
        save(path, journal)


def _later_peer_blocks(doc, lock, active, open_prs):
    if doc["phase"] in ("handoff", "split") or _sleeping_peer(doc):
        return False
    if active or open_prs:
        return True
    return lock == "held" and doc["phase"] == "drive"


def _cloud_claims(state_dir):
    claims = set()
    try:
        tasks = list((state_dir / "cursor_claims").iterdir())
    except FileNotFoundError:
        return claims
    for task in tasks:
        if not task.is_dir():
            continue
        for node in task.iterdir():
            if not cursor_cloud.has_inflight_claim(state_dir, task.name, node.name):
                continue
            try:
                attempt = _read_regular_json(node / "in-flight.json").get("attempt")
            except FileNotFoundError:
                continue  # The lane removed the file before the ledger read.
            except _READ_ERRORS:
                attempt = None
            claims.add((task.name, node.name, attempt if type(attempt) is int and attempt > 0 else None))
    return claims


def _writer_activity(state_dir, prefix=""):
    # Cloud lanes append the submit before removing the file. Reading the
    # ledger first could miss both sides of that handoff.
    cloud_claims = _cloud_claims(state_dir)
    events = host_reservations._read_ledger_events_readonly(str(state_dir))
    types = {e.get("node"): e["node_type"] for e in events if e.get("node_type")}

    def is_writer(node):
        if not isinstance(node, str) or not node.startswith(prefix):
            return False
        return types[node] == "implement" if node in types else node.endswith("-impl")

    # A released worker can confirm a failed receipt. An operator override
    # alone frees a seat without confirming the writer's terminal state.
    writers = []
    by_node = {}
    submitted_attempts = set()
    started = False
    for _, event in host_reservations.replay_activity(events):
        node = event.get("node")
        if not is_writer(node):
            continue
        if event["type"] == "worker_release" and event.get("status") == "operator_override":
            continue
        if dispatch._is_open_submit(event) and type(event.get("attempt")) is int:
            submitted_attempts.add((host_reservations._event_task_id(event), node, event["attempt"]))
        started |= host_reservations._activity_state(event) is not None
        writers.append(event)
        by_node.setdefault(node, []).append(event)

    # A refusal can precede another launch in the same attempt. Only a
    # matching submit supersedes the file. Older rows may omit the task.
    unknown = {node for _, node, attempt in cloud_claims - submitted_attempts
               if is_writer(node) and (None, node, attempt) not in submitted_attempts}
    unknown.update(node for node, rows in by_node.items() if dispatch.unresolved_write_ahead(rows, node))
    active = bool(unknown or host_reservations._extract_unsettled_ledger_attempts(writers))
    return events, started or bool(unknown), active, unknown


def _self_writer_started(run_dir, journal):
    wave_specs = journal["wave_specs"]
    if wave_specs and set(wave_specs) <= {c["spec"] for c in journal["children"] if c.get("pr")}:
        return True
    state_dir = Path(journal["state_dir"])
    prefix = ""
    if journal["wave"] > 1 and state_dir == run_dir / "engine":
        prefix = f"{journal['run']}-w{journal['wave']}-"
    _, started, _, _ = _writer_activity(state_dir, prefix)
    return started


def _inspect_peer_ledgers(journal, engine_dirs):
    dirs = set(engine_dirs)
    dirs.add(Path(journal["state_dir"]))
    dirs.update(Path(c["engine_state_dir"]) for c in journal["children"] if c.get("engine_state_dir"))
    started = in_flight = False
    prs, unreadable, unknown = set(), [], set()
    for directory in sorted(dirs):
        try:
            events, writer_started, active, launches = _writer_activity(directory)
        except host_reservations.HostReservationError:
            unreadable.append(str(directory / "ledger.jsonl"))
            continue
        unknown.update(launches)
        started |= writer_started
        in_flight |= active
        prs.update(e[k] for e in events for k in ("pr_number", "pr") if type(e.get(k)) is int and e[k] > 0)
    return started, in_flight, prs, unreadable, tuple(sorted(unknown))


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


def _pull_state(deps, repo, pr, cache, clock):
    now = clock()
    if pr not in cache or now >= cache[pr][0]:
        merged = False
        try:
            info = deps.pull(repo, pr)
            if info.get("merged") is True:
                state = "settled"
                merged = True
            elif info.get("state") == "closed":
                state = "settled"
            elif info.get("state") == "open":
                state = "open"
            else:
                raise ValueError("unknown pull request state")
        except Exception:
            state = "unreadable"
            if pr not in cache or cache[pr][1] != state:
                print(f"workro go: could not read pull request #{pr} for {repo}", file=sys.stderr)
        interval = _SETTLED_PR_POLL_INTERVAL_S if state == "settled" else _PR_POLL_INTERVAL_S
        cache[pr] = (clock() + interval, state, merged)
    return cache[pr][1]


def _pull_is_merged(cache, pr):
    entry = cache.get(pr)
    return bool(entry is not None and len(entry) >= 3 and entry[2] is True)


def _sweep_resumes(run_dir, journal):
    """True if the sweep takes up this stopped run by itself, so it still needs its files."""
    if journal["status"] != "running":
        return False
    from . import entry_sweep  # entry_sweep imports this module.
    return entry_sweep.will_retry(run_dir, journal, journal["repo"])


def _resolve_entry_peers_config_dir(deps):
    for attr in ("config_dir", "cfg_dir"):
        val = getattr(deps, attr, None)
        if val is not None:
            return Path(val)
    env = getattr(deps, "env", None)
    if isinstance(env, dict):
        return host_reservations.resolve_config_dir(env=env)
    return host_reservations.resolve_config_dir()


def _peer_is_terminal_for_entry_peers(doc, lock, active, open_prs, unreadable, named, *, all_prs_merged=True):
    if lock != "not_held" or active or open_prs or unreadable or doc.get("deferred"):
        return False
    if named and not all_prs_merged:
        return False
    if (doc["phase"], doc["status"]) == ("ship", "done"):
        return True
    if doc["status"] == "refused":
        return True
    return doc["status"] == "done" and bool(named)


def _find_blockers(run_dir, journal, my_order, my_files, deps, cache, clock):
    peers_cfg = _resolve_entry_peers_config_dir(deps)
    hot_dirs = list(deps.peer_state_dirs())
    entry_peer_dirs = host_reservations.read_entry_peers(config_dir=peers_cfg)
    entry_peer_set = set(entry_peer_dirs)
    groups = {}
    entry_raws_by_peer = {}
    prunable_peers = set()
    for raw in dict.fromkeys((*hot_dirs, *entry_peer_dirs)):
        engine = Path(raw)
        peer = engine.parent
        if peer == run_dir:
            continue
        if peer.parent.name != "entry" or not re.fullmatch(r"engine(?:-w[1-9][0-9]*)?", engine.name) or not peer.is_dir():
            if raw in entry_peer_set:
                prunable_peers.add(raw)
            continue
        groups.setdefault(peer, set()).add(engine)
        if raw in entry_peer_set:
            entry_raws_by_peer.setdefault(peer, set()).add(raw)

    blockers = {}
    for peer, dirs in groups.items():
        path = peer / "journal.json"
        # Probe before reading the snapshot. A live owner may publish a PR and
        # exit during the reads. Only a subsequent observation can call it dead.
        lock = _probe_run_lock(peer)
        try:
            try:
                doc = _read_regular_json(path)
            except FileNotFoundError:
                if lock == "not_held":
                    prunable_peers.update(entry_raws_by_peer.get(peer, ()))
                    continue
                raise
            if doc.get("parts"):
                if peer in entry_raws_by_peer and not host_reservations._peer_has_unsent_report(peer):
                    prunable_peers.update(entry_raws_by_peer[peer])
                continue  # Each part of a split order is a run and holds its own files.
            run, repo = doc["run"], doc["repo"]
            if run == journal["run"] or repo != journal["repo"]:
                continue
            peer_order = (_journal_order_time(doc, path), run)
            later = peer_order > my_order
            if later and doc["phase"] in ("handoff", "split"):
                continue
            if later and _sleeping_peer(doc):
                continue
            files = declared_files(peer, doc)
            shared = ()
            if my_files is not None and files is not None:
                conflicts = ((a, b) for a in my_files for b in files if plan_check.paths_conflict(a, b))
                shared = tuple(sorted({path for pair in conflicts for path in pair}))
                if not shared:
                    continue
            started, active, ledger_prs, unreadable, unknown = _inspect_peer_ledgers(doc, dirs)
            named, unmerged_prs = _journal_pr_sets(doc, ledger_prs)
            open_prs = set()
            all_prs_merged = True
            for pr in sorted(unmerged_prs):
                if _pull_state(deps, repo, pr, cache, clock) != "settled":
                    open_prs.add(pr)
                if not _pull_is_merged(cache, pr):
                    all_prs_merged = False
            if (
                peer in entry_raws_by_peer
                and not host_reservations._peer_has_unsent_report(peer)
                and _peer_is_terminal_for_entry_peers(
                    doc, lock, active, open_prs, unreadable, named, all_prs_merged=all_prs_merged,
                )
            ):
                prunable_peers.update(entry_raws_by_peer[peer])
            if later:
                if not _later_peer_blocks(doc, lock, active, open_prs):
                    continue
            elif peer_order >= my_order:
                continue
            elif not (open_prs or active or unreadable or lock == "unknown"):
                if doc["status"] == "refused" and not started:
                    continue
                if lock == "not_held" and not _sweep_resumes(peer, doc):
                    continue
                if not doc["deferred"] and (named or (doc["phase"], doc["status"]) == ("ship", "done")):
                    continue
            details = [f"phase={doc['phase']}", f"status={doc['status']}", "shared_files=" + (", ".join(shared) or "unknown")]
            details.extend(f"node={node} launch result unknown" for node in unknown)
            details.extend(f"#{pr}" for pr in sorted(open_prs or (named if lock == "not_held" and not later else ())))
            if not later:
                details.extend(f"unreadable ledger={p}" for p in unreadable)
            if lock == "unknown" and not later:
                details.append("run.lock=unknown")
            if lock == "not_held":
                if peer.parent == run_dir.parent:
                    command = deps.manual_command("resume", doc)
                else:
                    command = shlex.join(["workro", "--state-dir", str(peer.parent.parent), "go", "--resume", run])
                details.append(f"resume={command}")
            label = "dead run" if lock == "not_held" else "run"
            blockers[run] = ((shared, unknown), f"waiting for {label} {run} ({', '.join(details)})")
        except _READ_ERRORS:
            blockers[str(path)] = ((), f"waiting on unreadable journal {path}")
    if prunable_peers:
        try:
            host_reservations.prune_entry_peers(sorted(prunable_peers), config_dir=peers_cfg)
        except (host_reservations.HostReservationError, OSError):
            pass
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
            reason = exc.kind
            command = "resume" if reason == "scope_unverified" else "go"
        except _READ_ERRORS:
            reason = "plan_dir_incomplete"
    return dict(phase="drive", status="refused", reason=reason, next_command=deps.manual_command(command, journal), updates={})


def stop_time(run_dir):
    """Time of the stop file of a run in nanoseconds, or None without such a file."""
    try:
        return (Path(run_dir) / "stop").stat().st_mtime_ns
    except FileNotFoundError:
        return None


def before_phase(run_dir, journal, *, deps, save, known_stop=None):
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
    cache, previous = {}, None
    waiting = dict(phase="drive", status="waiting", reason="awaiting_files",
                   next_command=deps.manual_command("resume", journal), updates={})
    while True:
        blockers = {} if journal.get("parts") else _find_blockers(run_dir, journal, my_order, files, deps, cache, clock)
        # A stop file from before this process took up the run counts only once it is renewed.
        if stop_time(run_dir) not in (None, known_stop):
            return dict(waiting, status="refused", reason="stop_requested",
                        updates=dict(base_sha="", engine_commit="", engine_prepared=False))
        remaining = limit - clock()
        if not blockers:
            if previous is not None and remaining <= 0:
                return waiting
            break
        _save_waiting_journal(path, journal, save, waiting["next_command"])
        signature = {run: key for run, (key, _) in blockers.items()}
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
    ready = dict(status="running", reason="", next_command="", base_sha="")
    if journal["reason"] == "awaiting_files":
        ready.update(engine_commit="", engine_prepared=False)  # The live engine can have changed during the wait.
    if any(journal.get(k) != v for k, v in ready.items()):
        journal.update(ready)
        save(path, journal)
    base = deps.base_sha(journal["repo"])
    refusal = _recheck_after_wait(run_dir, journal, base, deps)
    if refusal is None:
        journal.update(base_sha=base, status="running", reason="", next_command="")
        save(path, journal)
    return refusal
