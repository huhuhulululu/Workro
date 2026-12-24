"""Read-only scan for go runs whose process is gone but journal is not done."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import stat
import time

from . import entry_wait


def resolve_state_root(state_dir_arg=None) -> str:
    if state_dir_arg:
        return str(Path(state_dir_arg).resolve())
    raw = os.environ.get("WORKRO_STATE_DIR") or os.path.join(
        os.path.expanduser("~/.config/workro"), "state"
    )
    return str(Path(raw).resolve())


def _workro_bin() -> str:
    cand = Path(os.path.realpath(__file__)).parents[2] / "bin" / "workro"
    return str(cand) if cand.is_file() and os.access(cand, os.X_OK) else "workro"


def resume_command(state_root: str, run_id: str) -> str:
    prefix = [_workro_bin(), "--state-dir", state_root]
    return shlex.join([*prefix, "go", "--resume", run_id])


def _is_real_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)


def _run_finished(journal: dict) -> bool:
    return journal.get("phase") == "ship" and journal.get("status") == "done"


def _ledger_mtime(run_dir: Path, journal: dict) -> float | None:
    state_dir = journal.get("state_dir")
    if isinstance(state_dir, str) and state_dir:
        ledger_path = Path(state_dir) / "ledger.jsonl"
    else:
        ledger_path = run_dir / "engine" / "ledger.jsonl"
    try:
        st = os.lstat(ledger_path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    return st.st_mtime


def _last_activity_mtime(run_dir: Path, journal: dict, journal_mtime: float) -> float:
    ledger_mt = _ledger_mtime(run_dir, journal)
    if ledger_mt is None:
        return journal_mtime
    return max(journal_mtime, ledger_mt)


def _journal_snapshot(run_dir: Path):
    path = run_dir / "journal.json"
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    try:
        doc = entry_wait._read_regular_json(path)
    except entry_wait._READ_ERRORS:
        return None
    if not isinstance(doc.get("status"), str):
        return None
    return doc, st.st_mtime


def scan(state_root: str, *, clock=None) -> list[dict]:
    clock_fn = time.time if clock is None else clock
    root = Path(state_root)
    entry = root / "entry"
    if not _is_real_dir(entry):
        return []
    found = []
    for name in os.listdir(entry):
        run_dir = entry / name
        if not _is_real_dir(run_dir):
            continue
        lock = entry_wait._probe_run_lock(run_dir)
        if lock != "not_held":
            continue
        snap = _journal_snapshot(run_dir)
        if snap is None:
            continue
        journal, mtime = snap
        if _run_finished(journal):
            continue
        run_id = journal.get("run")
        if not isinstance(run_id, str) or not run_id:
            run_id = name
        stopped_for_s = max(0, int(clock_fn() - _last_activity_mtime(run_dir, journal, mtime)))
        phase = journal.get("phase")
        if not isinstance(phase, str):
            continue
        reason = journal.get("reason")
        if not isinstance(reason, str):
            reason = ""
        found.append(
            {
                "run": run_id,
                "phase": phase,
                "stopped_for_s": stopped_for_s,
                "resume_command": resume_command(str(root), name),
                "reason": reason,
            }
        )
    return sorted(found, key=lambda row: row["run"])


def run_command(state_dir_arg=None, *, clock=None) -> tuple[int, dict]:
    state_root = resolve_state_root(state_dir_arg)
    try:
        os.listdir(state_root)
    except OSError:
        return 1, {"runs": []}
    runs = scan(state_root, clock=clock)
    return 0, {"runs": runs}