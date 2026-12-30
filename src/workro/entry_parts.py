"""Run each part of a split order as a run of its own. The process of the order only watches them."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys

from . import entry, entry_bot_repo, entry_wait, notify
from .accept_core import _is_valid_branch_name, _normalize_git_sha

POLL_SECONDS = 15
SCAN_ROUNDS = 20  # About five minutes.
HELD_REPORT = "the split order tells this report"
DEFAULT_BASE_BRANCH = "main"


def run_id(order, name):
    return hashlib.sha256(f"{order} {name}".encode("utf-8")).hexdigest()[:16]


def _order_dir(journal):
    return Path(journal["state_dir"]).parent


def folders(journal):
    """Map each part of a split order to its run folder. Any other journal has none."""
    parts = journal.get("parts") or {}
    if any(not isinstance(run, str) or not run or Path(run).name != run or run == ".." for run in parts.values()):
        raise ValueError("invalid part")
    return {name: _order_dir(journal).parent / run for name, run in parts.items()} if parts else {}


def _read_journal(directory):
    try:
        return entry_wait._read_regular_json(directory / "journal.json")
    except FileNotFoundError:
        return None


def _parent_dir(directory):
    for name in ("journal.json", "origin.json"):
        try:
            parent = entry_wait._read_regular_json(directory / name).get("parent")
        except entry_wait._READ_ERRORS:
            continue
        valid = isinstance(parent, str) and parent and Path(parent).name == parent and parent != ".."
        return directory.parent / parent if valid else None
    return None


def stopped(directory):
    """True if the run, or the split order that it is a part of, has a stop file."""
    if (directory / "stop").exists():
        return True
    parent = _parent_dir(directory)
    return parent is not None and (parent / "stop").exists()


def _needs(journal):
    """Map each part to its prerequisites, read from the plan of the split order."""
    specs = entry._read_specs(Path(journal["plan_dir"]), [f"{name}.json" for name in journal["parts"]])
    return {spec["id"]: entry._spec_deps(spec) for spec in specs}


def _valid_base_branch(value):
    return value if _is_valid_branch_name(value) else None


def _read_recorded_base_branch(directory, *, repo=None, base_sha=None):
    if directory is None:
        return None
    try:
        data = entry_wait._read_regular_json(Path(directory) / "entry-base-branch.json")
    except entry_wait._READ_ERRORS:
        return None
    if repo and data.get("repo") != repo:
        return None
    if base_sha and data.get("base_sha") != base_sha:
        return None
    return _valid_base_branch(data.get("base_branch"))


def _journal_base_branch(doc, *, directory=None, match_base_sha=True):
    if not isinstance(doc, dict):
        return None
    for key in ("base_branch", "default_branch"):
        branch = _valid_base_branch(doc.get(key))
        if branch is not None:
            return branch
    if directory is None:
        state_dir = doc.get("state_dir")
        if isinstance(state_dir, str) and state_dir:
            directory = Path(state_dir).parent
    repo = doc.get("repo") if isinstance(doc.get("repo"), str) and doc.get("repo") else None
    sha = doc.get("base_sha") if match_base_sha and isinstance(doc.get("base_sha"), str) and doc.get("base_sha") else None
    return _read_recorded_base_branch(directory, repo=repo, base_sha=sha)


def _order_base_branch(run_dir, journal, deps=None):
    branch = _journal_base_branch(journal, directory=run_dir, match_base_sha=False)
    if branch is not None:
        return branch
    drive_base = getattr(deps, "_drive_base_branch", None)
    if callable(drive_base):
        try:
            branch = _valid_base_branch(drive_base(journal))
        except Exception:
            branch = None
        if branch is not None:
            return branch
    return None


def _landing(doc, pull, expected_base=None):
    """Return the merge commits of a finished part, or None and the state of the pull request that is missing.

    A pull request that cannot be read raises an exception: its state is unknown."""
    default_base = _journal_base_branch(doc) or _valid_base_branch(expected_base) or DEFAULT_BASE_BRANCH
    commits = []
    for child in doc["children"]:
        commit = doc["merges"].get(str(child["pr"]))
        if commit is None:
            info = pull(doc["repo"], child["pr"])
            if info.get("merged") is not True:
                if info.get("state") not in ("open", "closed"):
                    raise ValueError("unknown pull request state")
                return None, f"pull request {info['state']}"
            if info["head"]["sha"] != child["head"]:
                return None, "pull request merged with another head"
            target_base = _valid_base_branch(child.get("base_branch")) or default_base
            if info["base"]["ref"] != target_base:
                return None, "pull request merged into another branch"
            commit = _normalize_git_sha(info.get("merge_commit_sha"))
            if not commit:
                raise ValueError("missing merge commit")
        commits.append(commit)
    return (commits, "landed") if commits else (None, "no pull request")


def _look(directory, *, pull=None, alive=False, expected_base=None):
    """Describe one part. `told` is what a report says about it, and what the journal of the order keeps."""
    from . import entry_sweep

    # Observe the lock first: a part that is free here has written its last journal.
    held = alive or entry_sweep._observe_run_lock(directory) != "not_held"
    try:
        doc = _read_journal(directory)
    except entry_wait._READ_ERRORS:
        doc = dict(phase="", status="unreadable", reason="journal", repo="", base_sha="", engine_prepared=False)
    row = dict(doc=doc, working=False, commits=None, unknown=False, ended=False, free=False, waits=False)
    if doc is None:
        return dict(row, told=dict(note="not started"))
    done = doc["phase"] == "ship" and doc["status"] == "done"
    if done:
        note = "pull request not read"
        if pull is not None:
            part_base = _journal_base_branch(doc, directory=directory) or _valid_base_branch(expected_base)
            try:
                row["commits"], note = _landing(doc, pull, expected_base=part_base)
            except Exception:
                note = "pull request unreadable"
        row["unknown"] = note in ("pull request not read", "pull request unreadable")
        row["ended"] = row["commits"] is None and not row["unknown"]
    elif held or entry_sweep.will_retry(directory, doc, doc["repo"]):
        # Only a scan goes on with a part whose lock is free. One that waited in vain is news as well.
        row["working"], row["free"] = True, not held
        row["waits"] = not held and doc["reason"] in entry_sweep._WAIT
        note = "still waiting" if row["waits"] else "working"
    else:
        row["ended"], note = True, "stopped" if stopped(directory) else "ended"
    return dict(row, told=dict(phase=doc["phase"], status=doc["status"], reason=doc["reason"], note=note))


def _is_done(row):
    return row["doc"] is not None and row["doc"]["status"] == "done"


def _record_wait(row, previous):
    """Remember reported timeouts even when another part's news finds this one working again."""
    waits = previous.get("waits_told", [])
    if not waits and previous.get("note") == "still waiting":  # Older journals only have the note.
        waits = [previous["reason"]]
    new = row["waits"] and row["told"]["reason"] not in waits
    if new:
        waits = [*waits, row["told"]["reason"]]
    if waits:
        row["told"]["waits_told"] = waits
    return new


def _ready(rows, needs):
    return [name for name, row in rows.items() if row["doc"] is None
            and all(dep in rows and rows[dep]["commits"] is not None for dep in needs[name])]


def progress(journal):
    """The state of each part, for the comparison between two automatic resumes."""
    docs = {name: _read_journal(directory) for name, directory in folders(journal).items()}
    return {name: doc and [doc["phase"], doc["status"], doc["reason"]] for name, doc in docs.items()}


def due(journal, pull):
    """True if a split order that waits with parts_open has something to do or something new to tell."""
    parts, needs = folders(journal), _needs(journal)
    order_base = _order_base_branch(_order_dir(journal), journal)
    missing = [name for name, directory in parts.items() if _read_journal(directory) is None]
    awaited = {dep for name in missing for dep in needs[name]}
    rows = {
        name: _look(directory, pull=pull if name in awaited else None, expected_base=order_base)
        for name, directory in parts.items()
    }
    told = journal.get("parts_told") or {}
    return (all(map(_is_done, rows.values())) or bool(_ready(rows, needs))
            or any(_is_done(rows[name]) and rows[name]["ended"] and rows[name]["told"] != told.get(name)
                   for name in awaited & rows.keys()))


def _never_ran(doc):
    """The journal is still as _write_folder left it: the first step of the split phase changes it."""
    return (doc["phase"], doc["status"], doc["base_sha"], doc["engine_prepared"]) == ("split", "running", "", False)


def _write_folder(journal, name, directory, deps):
    """Create the run folder of a part, its journal last. Return False if the part may not start now."""
    order = _order_dir(journal)
    if stopped(order):
        return False
    lock = deps.part_lock(directory)
    if lock.refusal is not None:
        if lock.refusal["reason"] == "run_busy":
            return False
        raise entry.PhaseRefused(lock.refusal["reason"], deps.manual_command("resume", journal))
    with lock:
        if _read_journal(directory) is None:
            plan = Path(journal["plan_dir"])
            spec = json.loads((plan / f"{name}.json").read_text(encoding="utf-8"))
            risk = max(journal["risk"], spec.get("risk") or journal["risk"], key=entry._RISKS.index)
            extra = dict(parent=journal["run"], started_at=deps.clock())
            order_base = _order_base_branch(order, journal, deps)
            if order_base is not None:
                extra["base_branch"] = order_base
            doc = entry._new_folder(
                directory, (order / journal["goal_file"]).read_bytes(), repo=journal["repo"],
                checkout=journal["checkout"], origin=journal.get("origin"), risk=risk, phase="split",
                **extra)
            spec.pop("hard_deps", None)
            (directory / "plan" / f"{name}.md").write_bytes((plan / f"{name}.md").read_bytes())
            entry._write_json(directory / "plan" / f"{name}.json", dict(spec, depends_on=[]))
            entry._write_json(directory / "entry-plan.json", dict(tasks=[name]))
            bot = notify._read_record(order / notify.SESSION_BOT_FILENAME)
            if bot:  # A part that tells its own end needs the same second address.
                entry._write_json(directory / notify.SESSION_BOT_FILENAME, bot)
            entry._write_json(directory / "origin.json", dict(repo=doc["repo"], origin=doc["origin"], auto_resume=True,
                                                              parent=doc["parent"]))
            entry._write_json(directory / "journal.json", doc)
        deps.announce_state_dir(str(directory / "engine"))
        if stopped(order):
            (directory / "stop").touch(mode=0o600)
            return False
    return True


def follow(run_dir, journal, *, deps):
    """Start every part as soon as its prerequisites are on the base branch. Return when the starter has to know something."""
    retry = deps.manual_command("resume", journal)
    try:
        parts, needs = folders(journal), _needs(journal)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise entry.PhaseRefused("plan_dir_incomplete", retry) from exc
    if journal["status"] != "running":
        # A kill from here on must look like one, not like the earlier wait.
        journal.update(status="running", reason="", next_command="")
        entry._write_json(run_dir / "journal.json", journal)
    for directory in parts.values():
        if _read_journal(directory) is not None:
            deps.announce_state_dir(str(directory / "engine"))

    told, processes, landed, unread = journal.get("parts_told") or {}, {}, {}, set()

    def look(name):
        if name in landed:
            return landed[name]
        process = processes.get(name)
        expected_base = _order_base_branch(run_dir, journal, deps)
        row = _look(
            parts[name],
            pull=deps.pull,
            alive=process is not None and process.poll() is None,
            expected_base=expected_base,
        )
        previous = told.get(name, {})
        if row["working"]:
            row["news"] = _record_wait(row, previous)
        else:
            row["news"] = row["ended"] and row["told"] != previous
        if row["commits"] is not None:
            landed[name] = row
        if row["unknown"] and name not in unread:
            print(f"workro go: could not read the pull request of {name}", file=sys.stderr)
        (unread.add if row["unknown"] else unread.discard)(name)
        return row

    def start(name):
        processes[name] = deps.start_part(parts[name])
        rows[name] = look(name)

    def on_base(names):
        """Keep the parts whose prerequisites a fresh base branch contains."""
        found, base = [], None
        for name in names:
            commits = list(dict.fromkeys(commit for dep in needs[name] for commit in rows[dep]["commits"]))
            try:
                if commits:
                    base = base or deps.base_sha(journal["repo"])
                    if not deps.base_contains(journal["repo"], base, commits):
                        continue
            except Exception as exc:
                base_label = _order_base_branch(run_dir, journal, deps) or DEFAULT_BASE_BRANCH
                print(f"workro go: could not check {base_label} for {name} ({getattr(exc, 'reason', type(exc).__name__)})",
                      file=sys.stderr)
                continue
            found.append(name)
        return found

    first, free_rounds = True, 0
    while True:
        rows = {name: look(name) for name in parts}
        _, refusal = entry_bot_repo.decide(journal["repo"])
        if refusal:
            return dict(phase="drive", status="refused", reason=refusal, next_command=retry,
                        updates=dict(parts_told={name: row["told"] for name, row in rows.items()}))
        halted = stopped(run_dir)
        if first and not halted:
            # The sweep looks after a part that ran before. Only a person starts such a part again from here.
            for name, row in list(rows.items()):
                doc = row["doc"]
                if (doc is not None and doc["status"] != "done" and (not deps._auto or _never_ran(doc))
                        and not _is_held(parts[name]) and not stopped(parts[name])):
                    start(name)
        first = False
        ready = [] if halted else _ready(rows, needs)
        for name in on_base(ready):
            if _write_folder(journal, name, parts[name], deps):
                start(name)
            else:
                rows[name] = look(name)
        snapshot = {name: row["told"] for name, row in rows.items()}
        done = all(map(_is_done, rows.values()))
        news = any(row["news"] for row in rows.values())
        # A part that could not start in this round is looked at again, and so is an unread pull request.
        pending = (ready and not stopped(run_dir)) or any(row["working"] or row["unknown"] for row in rows.values())
        if done or news or not pending:
            return dict(phase="drive", status="done" if done else "waiting", reason="" if done else "parts_open",
                        next_command="" if done else retry, updates=dict(parts_told=snapshot))
        free_rounds = free_rounds + 1 if any(row["free"] for row in rows.values()) else 0
        if free_rounds and free_rounds % SCAN_ROUNDS == 0:
            deps.scan()
        deps.sleep(POLL_SECONDS)


def _is_held(directory):
    from . import entry_sweep
    return entry_sweep._observe_run_lock(directory) != "not_held"


def finish(run_dir, journal, *, deps):
    """The ship phase of a split order: each part has shipped and deployed itself."""
    return dict(phase="ship", status="done", reason="parts_done", next_command="", updates={})


def children(journal, *, for_report=False):
    """The command can list whatever it can read. A report must account for every part it acknowledges."""
    rows = [dict(child) for child in journal.get("children") or []]
    try:
        parts = folders(journal)
    except entry_wait._READ_ERRORS:
        if for_report:
            raise
        return rows
    for name, directory in parts.items():
        try:
            doc = _read_journal(directory) or {}
            rows.extend(dict(child, part=name) for child in doc.get("children") or [])
        except entry_wait._READ_ERRORS:
            if for_report:
                raise
            continue
    return rows


def summary(journal):
    """Name each part with its run, its state at the last look, its pull request and the parts that wait for it."""
    told, lines = journal.get("parts_told") or {}, []
    try:
        needs = _needs(journal)
    except entry_wait._READ_ERRORS:
        needs = {}  # Only the list of parts waiting for each other needs the plan.
    rows = children(journal, for_report=True)
    for name, run in journal["parts"].items():
        state = told.get(name) or dict(note="not started")
        words = [str(state[key]) for key in ("phase", "status", "reason") if state.get(key)]
        line = f"{name} (run {run}): {' '.join(words)[:200]}{', ' if words else ''}{state['note']}"
        if links := entry_bot_repo.pr_links(journal["repo"], [row for row in rows if row.get("part") == name]):
            line += " " + " ".join(links)
        waiting = [other for other, deps in needs.items() if name in deps and told.get(other, {}).get("phase") is None]
        if waiting and state["note"] != "landed":
            line += f", waited for by {', '.join(waiting)}"
        lines.append(line)
    return entry._plain("; ".join(lines))


def _report_key(status, reason):
    return ["succeeded" if status == "done" else status, entry._plain(reason)]


def hold_report(run_dir, fields, origin):
    """Keep the report of a part while its split order is at work. That one tells it, or else a later scan does."""
    parent = _parent_dir(run_dir)
    if parent is None or not _is_held(parent):
        return False
    if fields["state"] != "needs_human":  # The warning of a sweep is no report of the run.
        notify.write_report(run_dir, fields)
        entry._write_json(run_dir / "notify.json", dict(
            message_type="handoff", origin=origin, outcome="failed", error=HELD_REPORT,
            report_sha256=notify._report_digest(fields), report=_report_key(fields["state"], fields["reason"])))
    return True


def mark_told(run_dir, journal, fields):
    """The split order has told the states in its journal, so no scan has to send them again.

    Without a record of exactly this report nothing was told."""
    if not fields or not fields.get("next_step"):
        return  # A report with only the order's own status leaves each part for the next scan.
    record = notify._read_record(run_dir / "notify.json")
    if not record or record.get("report_sha256") != notify._report_digest(fields):
        return
    for name, directory in folders(journal).items():
        state = (journal.get("parts_told") or {}).get(name) or {}
        path = directory / "notify.json"
        record = notify._read_record(path)
        if (record and record.get("outcome") == "failed" and record.get("error") == HELD_REPORT
                and record.get("report") == _report_key(state.get("status"), state.get("reason"))):
            entry._write_json(path, dict(record, outcome="sent"))
        if state.get("note") in ("ended", "stopped"):
            for marker in ("stuck", "sweep-notified"):
                (directory / marker).touch(mode=0o600)
