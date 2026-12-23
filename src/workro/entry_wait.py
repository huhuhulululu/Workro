"""Order concurrent ``workro go`` runs that share allowed files."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import errno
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
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from . import host_reservations, intake_split, plan_check

DEFAULT_WAIT_DEADLINE_S = 3600.0
DEFAULT_POLL_INTERVAL_S = 5.0

_WAVE_ENGINE_RE = re.compile(r"^engine-w[1-9]\d*$")


@dataclass(frozen=True)
class _Blocker:
    key: str
    run_id: str = ""
    phase: str = ""
    status: str = ""
    dead: bool = False
    lock_unknown: bool = False
    open_prs: Tuple[str, ...] = ()
    shared_files: Tuple[str, ...] = ()
    files_unknown: bool = False
    unreadable_path: str = ""
    unreadable_ledger_path: str = ""
    peer_run_dir: str = ""
    peer_journal: Optional[Mapping[str, Any]] = None


def _is_entry_engine_name(name: str) -> bool:
    return name == "engine" or _WAVE_ENGINE_RE.fullmatch(name) is not None


def _read_regular_json(path: os.PathLike[str] | str) -> Dict[str, Any]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            raw = fh.read()
    finally:
        if fd >= 0:
            os.close(fd)
    doc = json.loads(raw)
    if not isinstance(doc, dict):
        raise ValueError("JSON root must be an object")
    return doc


def _read_regular_text(path: os.PathLike[str] | str) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            return fh.read()
    finally:
        if fd >= 0:
            os.close(fd)


def _parse_timestamp(value: Any) -> float:
    if type(value) in (int, float) and math.isfinite(value):
        return float(value)
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            raise ValueError("timestamp missing timezone")
        ts = dt.astimezone(timezone.utc).timestamp()
        if math.isfinite(ts):
            return float(ts)
    raise ValueError("invalid started_at")


def _journal_order_time(journal: Mapping[str, Any], journal_path: os.PathLike[str] | str) -> float:
    if "started_at" in journal and journal["started_at"] is not None:
        return _parse_timestamp(journal["started_at"])
    return float(os.stat(journal_path).st_mtime)


def _pr_id(value: Any) -> Optional[str]:
    if type(value) is int and value > 0:
        return str(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned.isdigit() and int(cleaned) > 0:
            return str(int(cleaned))
    return None


def _wave_batch_id(journal: Mapping[str, Any]) -> str:
    wave = journal.get("wave", 1)
    run_id = str(journal.get("run", ""))
    return run_id if wave == 1 else f"{run_id}-w{wave}"


def _node_types_from_events(events: Sequence[Mapping[str, Any]]) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    for ev in events:
        node = ev.get("node")
        ntype = ev.get("node_type")
        if isinstance(node, str) and isinstance(ntype, str):
            mapping[node] = ntype
    return mapping


def _is_writer_event(ev: Mapping[str, Any], node_types: Mapping[str, str]) -> bool:
    node = ev.get("node")
    ntype = ev.get("node_type") or (node_types.get(node) if isinstance(node, str) else None)
    if ntype is not None:
        return ntype == "implement"
    if isinstance(node, str):
        _, sep, suffix = node.rpartition("-rev")
        if sep and (not suffix or suffix.startswith("-")):
            return False
    return True


def _events_have_writer_submission(
    events: Sequence[Mapping[str, Any]], *, node_prefix: Optional[str] = None
) -> bool:
    node_types = _node_types_from_events(events)
    for _, ev in host_reservations.replay_activity(events):
        if node_prefix and not str(ev.get("node") or "").startswith(node_prefix):
            continue
        if not _is_writer_event(ev, node_types):
            continue
        if host_reservations._activity_state(ev) is not None:
            return True
    return False


def _events_have_writer_in_flight(events: Sequence[Mapping[str, Any]]) -> bool:
    node_types = _node_types_from_events(events)
    unsettled = host_reservations._extract_unsettled_ledger_attempts(events)
    return any(_is_writer_event(item["event"], node_types) for item in unsettled)


def _events_opened_prs(events: Sequence[Mapping[str, Any]]) -> Set[str]:
    prs: Set[str] = set()
    for ev in events:
        if ev.get("type") != "pr_opened":
            continue
        pr = _pr_id(ev.get("pr_number")) or _pr_id(ev.get("pr"))
        if pr is not None:
            prs.add(pr)
    return prs


def _self_writer_started(run_dir: Path, journal: Mapping[str, Any]) -> bool:
    wave_specs = list(journal["wave_specs"] if journal.get("wave_specs") is not None else journal.get("specs", []))
    if wave_specs:
        child_specs = {
            c.get("spec")
            for c in (journal.get("children") or ())
            if isinstance(c, dict) and _pr_id(c.get("pr")) is not None
        }
        if all(spec in child_specs for spec in wave_specs):
            return True
    state_dir = journal.get("state_dir")
    if not isinstance(state_dir, str) or not state_dir or not os.path.isdir(state_dir):
        return False
    try:
        events = host_reservations._read_ledger_events_readonly(state_dir)
    except host_reservations.HostReservationError:
        return True
    wave = journal.get("wave", 1)
    shared_legacy = (
        type(wave) is int
        and wave > 1
        and os.path.realpath(state_dir) == os.path.realpath(run_dir / "engine")
    )
    prefix = (_wave_batch_id(journal) + "-") if shared_legacy else None
    return _events_have_writer_submission(events, node_prefix=prefix)


def _probe_run_lock(run_dir: os.PathLike[str] | str) -> str:
    """Return 'held', 'not_held', or 'unknown' without creating run.lock."""
    lock_path = os.path.join(os.fspath(run_dir), "run.lock")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(lock_path, flags)
    except FileNotFoundError:
        return "not_held"
    except OSError:
        return "unknown"
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return "unknown"
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "held"
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return "held"
            return "unknown"
        return "not_held"
    except OSError:
        return "unknown"
    finally:
        os.close(fd)


def _collect_run_files(run_dir: os.PathLike[str] | str, journal: Mapping[str, Any]) -> Optional[List[str]]:
    """Return allowed_files across plan_dir and wave/journal specs, or None if unknown."""
    if journal.get("phase") in ("handoff", "split") and journal.get("status") != "refused":
        return None
    spec_paths: List[Path] = []
    seen_paths: Set[str] = set()

    def add_path(p: Path) -> None:
        key = os.path.abspath(os.fspath(p))
        if key not in seen_paths:
            seen_paths.add(key)
            spec_paths.append(p)

    raw_plan_dir = journal.get("plan_dir")
    plan_dir: Optional[Path] = None
    if isinstance(raw_plan_dir, str) and raw_plan_dir.strip():
        plan_dir = Path(raw_plan_dir)
        if plan_dir.is_symlink():
            return None
        if plan_dir.is_dir():
            try:
                entries = sorted(plan_dir.iterdir(), key=lambda p: p.name)
            except OSError:
                return None
            for item in entries:
                if item.name.startswith(".") or not item.name.endswith(".json"):
                    continue
                add_path(item)
        elif journal.get("deferred"):
            return None

    deferred = journal.get("deferred") or ()
    if not isinstance(deferred, (list, tuple)):
        return None
    for tid in deferred:
        if not isinstance(tid, str) or not tid or Path(tid).name != tid or plan_dir is None:
            return None
        add_path(plan_dir / f"{tid}.json")

    for field in ("specs", "wave_specs"):
        raw_list = journal.get(field) or ()
        if not isinstance(raw_list, (list, tuple)):
            return None
        for item in raw_list:
            if not isinstance(item, str) or not item.strip():
                return None
            add_path(Path(item))

    if not spec_paths:
        return None

    files: List[str] = []
    seen_files: Set[str] = set()
    for sp in spec_paths:
        try:
            doc = _read_regular_json(sp)
            allowed = plan_check._spec_allowed_files(doc, str(sp))
        except (OSError, UnicodeDecodeError, ValueError, TypeError, RecursionError):
            return None
        for entry_path in allowed:
            if entry_path not in seen_files:
                seen_files.add(entry_path)
                files.append(entry_path)
    return files


def _conflicting_paths(my_files: Sequence[str], peer_files: Sequence[str]) -> List[str]:
    shared: List[str] = []
    seen: Set[str] = set()
    for mine in my_files:
        for theirs in peer_files:
            if plan_check.paths_conflict(mine, theirs):
                for path in ((mine,) if mine == theirs else (mine, theirs)):
                    if path not in seen:
                        seen.add(path)
                        shared.append(path)
    return sorted(shared)


def _journal_pr_sets(journal: Mapping[str, Any], ledger_prs: Set[str]) -> Tuple[Set[str], Set[str], Set[str], List[str]]:
    named: Set[str] = set(ledger_prs)
    merged: Set[str] = set()
    closed: Set[str] = set()

    raw_merges = journal.get("merges")
    if isinstance(raw_merges, Mapping):
        for k, v in raw_merges.items():
            pr = _pr_id(k)
            if pr is not None:
                named.add(pr)
                if v:
                    merged.add(pr)

    raw_children = journal.get("children")
    if isinstance(raw_children, (list, tuple)):
        for child in raw_children:
            if not isinstance(child, Mapping):
                continue
            pr = _pr_id(child.get("pr"))
            if pr is None:
                continue
            named.add(pr)
            state = child.get("state")
            status = child.get("status")
            if (
                child.get("closed") is True
                or (isinstance(state, str) and state.strip().lower() == "closed")
                or (isinstance(status, str) and status.strip().lower() == "closed")
            ):
                closed.add(pr)

    for key in ("closed", "closed_prs"):
        raw_closed = journal.get(key)
        if isinstance(raw_closed, (list, tuple)):
            for item in raw_closed:
                pr = _pr_id(item)
                if pr is not None:
                    named.add(pr)
                    closed.add(pr)
        elif isinstance(raw_closed, Mapping):
            for k, v in raw_closed.items():
                pr = _pr_id(k)
                if pr is not None:
                    named.add(pr)
                    if v:
                        closed.add(pr)

    open_prs = sorted(named - merged - closed, key=int)
    return named, merged, closed, open_prs


def _all_wave_specs_have_children(journal: Mapping[str, Any]) -> bool:
    wave_specs = journal.get("wave_specs")
    if wave_specs is None:
        wave_specs = journal.get("specs")
    if not isinstance(wave_specs, (list, tuple)) or not wave_specs:
        return False
    children = journal.get("children")
    if not isinstance(children, (list, tuple)):
        return False
    child_specs = {
        child.get("spec")
        for child in children
        if isinstance(child, Mapping) and _pr_id(child.get("pr")) is not None
    }
    return all(spec in child_specs for spec in wave_specs)


def _group_candidate_engine_dirs(
    raw_dirs: Iterable[Any], my_run_dir: str
) -> List[Tuple[str, str, List[str]]]:
    """Return list of (peer_run_dir, journal_path, engine_dirs) skipping non-entry dirs and self."""
    grouped: Dict[str, Tuple[str, List[str]]] = {}
    order: List[str] = []
    for raw in raw_dirs:
        if not isinstance(raw, str) or not raw.strip():
            continue
        abs_sd = os.path.abspath(raw)
        name = os.path.basename(abs_sd)
        if not _is_entry_engine_name(name):
            continue
        parent = os.path.dirname(abs_sd)
        jpath = os.path.join(parent, "journal.json")
        if not os.path.lexists(jpath):
            has_entry_marker = (
                os.path.basename(os.path.dirname(parent)) == "entry"
                and os.path.isdir(abs_sd)
                and os.path.lexists(os.path.join(parent, "goal.md"))
            )
            if not has_entry_marker:
                continue
        real_parent = os.path.realpath(parent) if os.path.exists(parent) else parent
        if real_parent == my_run_dir:
            continue
        norm_jpath = os.path.join(real_parent, "journal.json")
        if real_parent not in grouped:
            grouped[real_parent] = (norm_jpath, [])
            order.append(real_parent)
        dirs_list = grouped[real_parent][1]
        norm_sd = os.path.realpath(abs_sd) if os.path.exists(abs_sd) else abs_sd
        if norm_sd not in dirs_list:
            dirs_list.append(norm_sd)
    return [(rdir, grouped[rdir][0], grouped[rdir][1]) for rdir in order]


def _inspect_peer_ledgers(
    peer_run_dir: str, peer_journal: Mapping[str, Any], engine_dirs: Sequence[str]
) -> Tuple[bool, bool, bool, Set[str], str]:
    """Return (current_wave_writer_sent, any_writer_sent, writer_in_flight, opened_prs, unreadable_path)."""
    candidate_dirs: List[str] = []
    seen_dirs: Set[str] = set()

    def add_dir(raw: Any) -> None:
        if not isinstance(raw, str) or not raw.strip():
            return
        norm = os.path.realpath(os.path.abspath(raw)) if os.path.exists(raw) else os.path.abspath(raw)
        if norm not in seen_dirs:
            seen_dirs.add(norm)
            candidate_dirs.append(norm)

    cur_raw = peer_journal.get("state_dir")
    add_dir(cur_raw)
    cur_norm = (
        os.path.realpath(os.path.abspath(cur_raw)) if isinstance(cur_raw, str) and cur_raw.strip() and os.path.exists(cur_raw)
        else (os.path.abspath(cur_raw) if isinstance(cur_raw, str) and cur_raw.strip() else "")
    )
    for child in (peer_journal.get("children") or ()):
        if isinstance(child, Mapping):
            add_dir(child.get("engine_state_dir"))
    for sd in engine_dirs:
        add_dir(sd)

    wave = peer_journal.get("wave", 1)
    shared_legacy = (
        type(wave) is int
        and wave > 1
        and bool(cur_norm)
        and cur_norm == os.path.realpath(os.path.join(peer_run_dir, "engine"))
    )
    cur_prefix = (_wave_batch_id(peer_journal) + "-") if shared_legacy else None

    current_wave_writer_sent = False
    any_writer_sent = False
    writer_in_flight = False
    opened_prs: Set[str] = set()

    for sd in candidate_dirs:
        if not os.path.isdir(sd):
            continue
        try:
            events = host_reservations._read_ledger_events_readonly(sd)
        except host_reservations.HostReservationError:
            return False, False, False, set(), os.path.join(sd, "ledger.jsonl")
        if _events_have_writer_submission(events):
            any_writer_sent = True
        if sd == cur_norm and _events_have_writer_submission(events, node_prefix=cur_prefix):
            current_wave_writer_sent = True
        if _events_have_writer_in_flight(events):
            writer_in_flight = True
        opened_prs.update(_events_opened_prs(events))

    if not cur_norm:
        current_wave_writer_sent = any_writer_sent
    return current_wave_writer_sent, any_writer_sent, writer_in_flight, opened_prs, ""


def _find_blockers(
    run_dir: Path,
    journal: Mapping[str, Any],
    my_order: Tuple[float, str],
    my_files: Optional[List[str]],
    peer_dirs_fn: Callable[[], Iterable[Any]],
) -> List[_Blocker]:
    my_run_dir = os.path.realpath(run_dir)
    my_run_id = str(journal["run"])
    my_repo = str(journal["repo"])

    groups = _group_candidate_engine_dirs(peer_dirs_fn() or (), my_run_dir)
    blockers: List[_Blocker] = []
    readable_by_id: Dict[str, Tuple[str, str, Dict[str, Any], List[str]]] = {}

    for peer_run_dir, jpath, engine_dirs in groups:
        try:
            pdoc = _read_regular_json(jpath)
            prun = pdoc.get("run")
            prepo = pdoc.get("repo")
            pphase = pdoc.get("phase")
            if not (
                isinstance(prun, str) and prun.strip()
                and isinstance(prepo, str) and prepo.strip()
                and isinstance(pphase, str) and pphase.strip()
            ):
                raise ValueError("missing required journal fields")
            _journal_order_time(pdoc, jpath)
        except (OSError, UnicodeDecodeError, ValueError, TypeError, RecursionError):
            blockers.append(_Blocker(key=f"unreadable:{jpath}", unreadable_path=jpath))
            continue

        if prun == my_run_id:
            continue
        if prun in readable_by_id:
            existing_dirs = readable_by_id[prun][3]
            for sd in engine_dirs:
                if sd not in existing_dirs:
                    existing_dirs.append(sd)
        else:
            readable_by_id[prun] = (peer_run_dir, jpath, pdoc, list(engine_dirs))

    for prun, (peer_run_dir, jpath, pdoc, engine_dirs) in sorted(readable_by_id.items()):
        if pdoc["repo"] != my_repo:
            continue
        try:
            peer_ts = _journal_order_time(pdoc, jpath)
        except (OSError, ValueError):
            blockers.append(_Blocker(key=f"unreadable:{jpath}", unreadable_path=jpath))
            continue
        if not ((peer_ts, prun) < my_order):
            continue

        cur_sent, any_sent, in_flight, ledger_prs, bad_ledger = _inspect_peer_ledgers(
            peer_run_dir, pdoc, engine_dirs
        )
        peer_files = _collect_run_files(peer_run_dir, pdoc)
        if bad_ledger:
            if my_files is not None and peer_files is not None:
                shared = _conflicting_paths(my_files, peer_files)
                if not shared:
                    continue
            else:
                shared = []
            blockers.append(
                _Blocker(
                    key=prun,
                    run_id=prun,
                    phase=str(pdoc.get("phase") or ""),
                    status=str(pdoc.get("status") or ""),
                    shared_files=tuple(shared),
                    files_unknown=(peer_files is None or my_files is None),
                    unreadable_ledger_path=bad_ledger,
                    peer_run_dir=peer_run_dir,
                    peer_journal=pdoc,
                )
            )
            continue

        named_prs, _, _, open_prs = _journal_pr_sets(pdoc, ledger_prs)
        deferred = pdoc.get("deferred") or ()
        has_deferred = bool(deferred) if isinstance(deferred, (list, tuple)) else True

        # Finished condition 1: refused before a writer started.
        if pdoc.get("status") == "refused" and not any_sent and not open_prs and not in_flight:
            continue

        # Finished condition 2: every named PR is merged or closed and nothing is deferred.
        if not has_deferred and not open_prs and not in_flight:
            if (pdoc.get("phase") == "ship" and (bool(named_prs) or pdoc.get("status") == "done")) or (
                bool(named_prs) and _all_wave_specs_have_children(pdoc)
            ):
                continue

        lock_state = _probe_run_lock(peer_run_dir)
        dead = lock_state == "not_held"
        # Finished condition 3: dead, writer was sent, no PR is open, and no writer is in flight.
        if dead and cur_sent and not open_prs and not in_flight:
            continue

        if my_files is not None and peer_files is not None:
            shared = _conflicting_paths(my_files, peer_files)
            if not shared:
                continue
            files_unknown = False
        else:
            shared = []
            files_unknown = True

        blockers.append(
            _Blocker(
                key=prun,
                run_id=prun,
                phase=str(pdoc.get("phase") or ""),
                status=str(pdoc.get("status") or ""),
                dead=dead,
                lock_unknown=(lock_state == "unknown"),
                open_prs=tuple(open_prs),
                shared_files=tuple(shared),
                files_unknown=files_unknown,
                peer_run_dir=peer_run_dir,
                peer_journal=pdoc,
            )
        )

    blockers.sort(key=lambda b: b.key)
    return blockers


def _blocker_signature(blockers: Sequence[_Blocker]) -> Tuple[Any, ...]:
    return tuple(
        (b.key, b.dead, b.lock_unknown, b.shared_files, b.files_unknown, b.unreadable_path, b.unreadable_ledger_path)
        for b in blockers
    )


def _self_resume_command(deps: Any, journal: Mapping[str, Any]) -> str:
    manual = getattr(deps, "manual_command", None)
    if callable(manual):
        return str(manual("resume", journal))
    resume_cmd = getattr(deps, "resume_command", None)
    if callable(resume_cmd):
        return str(resume_cmd(journal))
    return shlex.join(["workro", "go", "--resume", str(journal.get("run", ""))])


def _go_refusal_command(deps: Any, journal: Mapping[str, Any]) -> str:
    manual = getattr(deps, "manual_command", None)
    if callable(manual):
        return str(manual("go", journal))
    go_cmd = getattr(deps, "go_command", None)
    if callable(go_cmd):
        return str(go_cmd(journal.get("repo", ""), journal.get("risk", "normal")))
    return ""


def _peer_resume_command(deps: Any, blocker: _Blocker, my_run_dir: Path) -> str:
    peer_journal = blocker.peer_journal or {"run": blocker.run_id}
    same_parent = (
        bool(blocker.peer_run_dir)
        and os.path.dirname(os.path.realpath(blocker.peer_run_dir)) == os.path.dirname(os.path.realpath(my_run_dir))
    )
    if same_parent:
        resume_cmd = getattr(deps, "resume_command", None)
        if callable(resume_cmd):
            return str(resume_cmd(peer_journal))
    if blocker.peer_run_dir:
        peer_parent = Path(blocker.peer_run_dir).parent
        if peer_parent.name == "entry":
            prefix = getattr(deps, "_prefix", None)
            exe = prefix()[0] if callable(prefix) and prefix() else "workro"
            return shlex.join([str(exe), "--state-dir", str(peer_parent.parent), "go", "--resume", blocker.run_id])
    return shlex.join(["workro", "go", "--resume", blocker.run_id])


def _format_wait_message(blockers: Sequence[_Blocker], *, deps: Any, my_run_dir: Path) -> str:
    lines: List[str] = []
    for b in blockers:
        if b.unreadable_path:
            lines.append(f"entry_wait: waiting on unreadable journal {b.unreadable_path}")
            continue
        files_part = ", ".join(b.shared_files) if b.shared_files else ("unknown (split unfinished)" if b.files_unknown else "unknown")
        details: List[str] = [f"phase={b.phase}", f"status={b.status}"]
        if b.unreadable_ledger_path:
            details.append(f"unreadable ledger={b.unreadable_ledger_path}")
        if b.lock_unknown:
            details.append("run.lock=unknown")
        if b.open_prs:
            details.append("pr=" + ",".join(f"#{pr}" for pr in b.open_prs))
        details.append(f"shared_files={files_part}")
        if b.dead:
            details.append(f"resume={_peer_resume_command(deps, b, my_run_dir)}")
            lines.append(f"entry_wait: waiting for dead run {b.run_id} ({'; '.join(details)})")
        else:
            lines.append(f"entry_wait: waiting for run {b.run_id} ({'; '.join(details)})")
    return "\n".join(lines)


def _resolve_number(deps: Any, attr: str, default: float) -> float:
    raw = getattr(deps, attr, None)
    if callable(raw):
        raw = raw()
    if raw is None:
        return default
    return float(raw)


def _load_plan_tasks_for_recheck(run_dir: Path, journal: Mapping[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Load (full_plan_tasks, scope_check_tasks) from existing plan_dir / wave specs without invoking split."""
    tasks_by_id: Dict[str, Dict[str, Any]] = {}
    ordered_ids: List[str] = []

    raw_plan_dir = journal.get("plan_dir")
    plan_dir = Path(raw_plan_dir) if isinstance(raw_plan_dir, str) and raw_plan_dir.strip() else None
    if plan_dir is not None and not plan_dir.is_symlink() and plan_dir.is_dir():
        real_plan = Path(os.path.realpath(plan_dir))
        for item in sorted(plan_dir.iterdir(), key=lambda p: p.name):
            if item.name.startswith(".") or not item.name.endswith(".json"):
                continue
            spec = _read_regular_json(item)
            tid = spec.get("id")
            if not isinstance(tid, str) or not tid.strip():
                raise ValueError("spec missing id")
            task_file = spec.get("task_file")
            if not isinstance(task_file, str) or not task_file.strip():
                raise ValueError("spec missing task_file")
            prompt_path = plan_dir / task_file
            if prompt_path.is_symlink() or Path(os.path.realpath(prompt_path)).parent != real_plan:
                raise ValueError("invalid task_file path")
            prompt = _read_regular_text(prompt_path)
            task = dict(spec, task_prompt=prompt)
            if "depends_on" not in task:
                task["depends_on"] = list(task["hard_deps"]) if isinstance(task.get("hard_deps"), list) else []
            tasks_by_id[tid] = task
            ordered_ids.append(tid)

    wave_spec_ids: Set[str] = set()
    real_run = Path(os.path.realpath(run_dir))
    wave_specs = journal.get("wave_specs")
    if wave_specs is None:
        wave_specs = journal.get("specs") or ()
    for raw_spec in (wave_specs or ()):
        sp = Path(raw_spec)
        spec = _read_regular_json(sp)
        tid = spec.get("id")
        if isinstance(tid, str) and tid.strip():
            wave_spec_ids.add(tid)
            if tid not in tasks_by_id:
                task_file = spec.get("task_file")
                if not isinstance(task_file, str) or not task_file.strip():
                    raise ValueError("spec missing task_file")
                prompt_path = run_dir / task_file
                if prompt_path.is_symlink() or not Path(os.path.realpath(prompt_path)).is_relative_to(real_run):
                    raise ValueError("invalid task_file path")
                prompt = _read_regular_text(prompt_path)
                task = dict(spec, task_prompt=prompt)
                if "depends_on" not in task:
                    task["depends_on"] = list(task["hard_deps"]) if isinstance(task.get("hard_deps"), list) else []
                tasks_by_id[tid] = task
                ordered_ids.append(tid)

    if not ordered_ids:
        raise ValueError("no specs to recheck")

    full_tasks = [tasks_by_id[tid] for tid in ordered_ids]
    wave = journal.get("wave", 1)
    if type(wave) is int and wave > 1:
        active_ids = set(wave_spec_ids)
        for tid in (journal.get("deferred") or ()):
            if isinstance(tid, str):
                active_ids.add(tid)
        scope_tasks = [tasks_by_id[tid] for tid in ordered_ids if tid in active_ids] or full_tasks
    else:
        scope_tasks = full_tasks
    return full_tasks, scope_tasks


def _recheck_after_wait(run_dir: Path, journal: Mapping[str, Any], new_base: str, *, deps: Any) -> Optional[dict]:
    checkout = journal.get("checkout")
    if not isinstance(checkout, str) or not checkout.strip() or not os.path.isdir(checkout):
        return dict(
            phase="drive",
            status="refused",
            reason="missing_repo_checkout",
            next_command=_self_resume_command(deps, journal),
            updates={},
        )
    try:
        full_tasks, scope_tasks = _load_plan_tasks_for_recheck(run_dir, journal)
    except (OSError, UnicodeDecodeError, ValueError, TypeError, KeyError, RecursionError):
        return dict(
            phase="drive",
            status="refused",
            reason="plan_dir_incomplete",
            next_command=_self_resume_command(deps, journal),
            updates={},
        )
    try:
        intake_split._check_plan({"tasks": full_tasks}, checkout)
        intake_split._check_scope({"tasks": scope_tasks}, checkout, new_base)
    except intake_split.SplitRefused as exc:
        print(intake_split.render_refusal(exc)[0], file=sys.stderr)
        return dict(
            phase="drive",
            status="refused",
            reason=exc.kind,
            next_command=_go_refusal_command(deps, journal),
            updates={},
        )
    return None


def before_phase(run_dir: Path, journal: dict, *, deps: Any) -> Optional[dict]:
    """Announce this run's engine directory and, before drive's first writer, wait for earlier conflicting runs."""
    announce = getattr(deps, "announce_state_dir", None)
    state_dir = journal.get("state_dir")
    if callable(announce) and isinstance(state_dir, str) and state_dir.strip():
        announce(state_dir)

    if journal.get("phase") != "drive":
        return None

    peer_dirs_fn = getattr(deps, "peer_state_dirs", None)
    if not callable(peer_dirs_fn):
        return None

    if _self_writer_started(run_dir, journal):
        return None

    my_order = (_journal_order_time(journal, run_dir / "journal.json"), str(journal["run"]))
    my_files = _collect_run_files(run_dir, journal)

    previously_waited = journal.get("status") == "waiting" and journal.get("reason") == "awaiting_files"
    blockers = _find_blockers(run_dir, journal, my_order, my_files, peer_dirs_fn)
    if not blockers and not previously_waited:
        return None

    if blockers:
        clock_fn = getattr(deps, "clock", None)
        clock = clock_fn if callable(clock_fn) else time.time
        sleep_fn = getattr(deps, "sleep", None)
        sleep = sleep_fn if callable(sleep_fn) else time.sleep
        deadline_s = _resolve_number(deps, "wait_deadline", DEFAULT_WAIT_DEADLINE_S)
        poll_s = _resolve_number(deps, "wait_poll_interval", DEFAULT_POLL_INTERVAL_S)
        limit = float(clock()) + deadline_s

        last_sig = None
        while True:
            sig = _blocker_signature(blockers)
            if sig != last_sig:
                print(_format_wait_message(blockers, deps=deps, my_run_dir=run_dir), file=sys.stderr)
                last_sig = sig
            remaining = limit - float(clock())
            if remaining <= 0:
                return dict(
                    phase="drive",
                    status="waiting",
                    reason="awaiting_files",
                    next_command=_self_resume_command(deps, journal),
                    updates={},
                )
            sleep(min(poll_s, remaining) if poll_s > 0 else remaining)
            blockers = _find_blockers(run_dir, journal, my_order, my_files, peer_dirs_fn)
            if not blockers:
                break

    new_base = deps.base_sha(journal["repo"])
    refusal = _recheck_after_wait(run_dir, journal, new_base, deps=deps)
    if refusal is not None:
        return refusal
    journal["base_sha"] = new_base
    return None
