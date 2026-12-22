"""Run and resume the entry phases under one run-directory lock."""
from __future__ import annotations

import json
import os
import secrets
from copy import deepcopy
from pathlib import Path

GO_REPOS = ("huhuhulululu/Workro",)
PHASE_ORDER = ("handoff", "split", "drive", "ship")
PINNED_VERIFY = ("PYTHONPATH=src python3 -B -m unittest tests.test_boundary", "python3 scripts/leak_scan.py")
RESULT_KEYS = {"phase", "status", "reason", "next_command", "updates"}


class PhaseRefused(Exception):
    def __init__(self, reason, next_command=""):
        super().__init__(reason)
        self.reason, self.next_command = reason, next_command


def exit_code(result):
    return {"done": 0, "waiting": 20}.get(result["status"], 1)


def _write_json(path, document):
    # Writers hold the run lock. A retry can reuse a temporary file left by a stopped writer.
    tmp = path.with_name(path.name + ".tmp")
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as stream:
            json.dump(document, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _split(run_dir: Path, journal: dict, *, deps) -> dict:
    base = journal["base_sha"]
    if not base:
        pin = run_dir / "entry-base.json"
        if not pin.exists():
            _write_json(pin, deps.base_sha(journal["repo"]))
        base = json.loads(pin.read_text())
    specs = deps.split(run_dir / journal["goal_file"], journal["repo"], journal["checkout"], base,
                       Path(journal["plan_dir"]), journal["risk"])
    risks = ("small", "normal", "high")
    floor = risks.index(journal["risk"])
    paths, deferred = [], []
    for spec in specs:
        if spec.get("depends_on") or spec.get("hard_deps"):
            deferred.append(spec["id"])
            continue
        dest = run_dir / f"{spec['id']}.spec.json"
        if dest.parent != run_dir or str(dest) in paths:
            raise ValueError("invalid spec path")
        commands = dict.fromkeys((*PINNED_VERIFY, *spec.get("verify", [])))
        own = spec.get("risk")
        risk = journal["risk"] if own is None else risks[max(floor, risks.index(own))]
        _write_json(dest, dict(spec, risk=risk, verify=list(commands)))
        paths.append(str(dest))
    return dict(phase="split", status="done", reason="queued_after_merge" if deferred else "", next_command="",
                updates=dict(base_sha=base, specs=paths, deferred=deferred))


def _drive(run_dir: Path, journal: dict, *, deps) -> dict:
    children = deps.drive(journal["run"], journal["specs"], journal)
    if isinstance(children, dict):
        return children
    if len(children) != len(journal["specs"]) or any(not child.get("pr") for child in children):
        return dict(phase="drive", status="refused", reason="missing_pr",
                    next_command=deps.manual_command("resume", journal), updates={})
    return dict(phase="drive", status="waiting", reason="awaiting_ship", next_command=deps.manual_command("resume", journal),
                updates=dict(children=children, phase="ship"))


def _refused(phase, reason):
    return dict(phase=phase, status="refused", reason=reason, next_command="", updates={})


def _run(run_dir, journal, deps):
    path = run_dir / "journal.json"
    receipt = run_dir / "entry-ship-result.json"
    if journal["phase"] == "ship" and journal["status"] == "done":
        if receipt.exists():
            return json.loads(receipt.read_text())
        return {key: journal[key] for key in RESULT_KEYS - {"updates"}} | {"updates": {}}
    checkpoint = getattr(deps, "checkpoint", None)
    while True:
        name = journal["phase"]
        phase = {"split": _split, "drive": _drive}.get(name) or getattr(deps, "phases", {}).get(name)
        try:
            if not callable(phase):
                result = dict(phase=name, status="waiting", reason="phase_not_installed",
                              next_command=deps.manual_command(name, journal), updates={})
            else:
                result = phase(run_dir, deepcopy(journal), deps=deps)
        except PhaseRefused as exc:
            result = dict(phase=name, status="refused", reason=exc.reason, next_command=exc.next_command, updates={})
        except Exception as exc:
            result = _refused(name, type(exc).__name__)
        if checkpoint:
            checkpoint("after_result", phase=name, result=result, journal=dict(journal))
        if not (isinstance(result, dict) and result.keys() == RESULT_KEYS and result["phase"] == name
                and result["status"] in ("done", "waiting", "refused") and isinstance(result["updates"], dict)
                and result["updates"].keys() <= journal.keys()):
            return _refused(name, "invalid_phase_result")
        journal.update(result["updates"])
        journal.update((key, result[key]) for key in ("status", "reason", "next_command"))
        advance = result["status"] == "done" and name != "ship"
        if advance:
            journal["phase"] = PHASE_ORDER[PHASE_ORDER.index(name) + 1]
        try:
            if name == "ship" and result["status"] == "done":
                # The journal commits completion. Ignore any receipt until that write succeeds.
                _write_json(receipt, result)
            _write_json(path, journal)
        except OSError:
            return dict(_refused(name, "entry_state_unavailable"), next_command=deps.manual_command("resume", journal))
        if checkpoint:
            checkpoint("after_write", phase=name, journal=dict(journal))
        if not advance:
            return result


def start(requirement, repo, *, risk, state_root, deps) -> dict:
    if repo not in GO_REPOS:
        return _refused("handoff", "repo_not_enabled")
    checkout_src = getattr(deps, "checkout", "")
    origin_src = getattr(deps, "origin", None)
    try:
        checkout = checkout_src(repo) if callable(checkout_src) else (checkout_src or "")
        origin = origin_src() if callable(origin_src) else origin_src
    except PhaseRefused as exc:
        return dict(phase="handoff", status="refused", reason=exc.reason, next_command=exc.next_command, updates={})
    except Exception as exc:
        return _refused("handoff", type(exc).__name__)
    run = secrets.token_hex(8)
    run_dir = Path(state_root).resolve() / "entry" / run
    lock = deps.lock(run_dir)
    if getattr(lock, "refusal", None) is not None:
        return lock.refusal
    with lock:
        run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        for subdir in ("plan", "engine"):
            (run_dir / subdir).mkdir(mode=0o700, exist_ok=True)
        goal = run_dir / "goal.md"
        goal.write_text(requirement, encoding="utf-8")
        goal.chmod(0o600)
        journal = dict(run=run, repo=repo, checkout=checkout, base_sha="", risk=risk, goal_file=goal.name, origin=origin,
                       phase="handoff", status="running", reason="", next_command="", state_dir=str(run_dir / "engine"),
                       plan_dir=str(run_dir / "plan"), specs=[], deferred=[], children=[], merges={}, hosts=[])
        _write_json(run_dir / "journal.json", journal)
        return _run(run_dir, journal, deps)


def resume(run, *, state_root, deps) -> dict:
    if not run or Path(run).name != run or run == "..":
        return _refused("handoff", "invalid_run")
    run_dir = Path(state_root).resolve() / "entry" / run
    lock = deps.lock(run_dir)
    if getattr(lock, "refusal", None) is not None:
        return lock.refusal
    with lock:
        return _run(run_dir, json.loads((run_dir / "journal.json").read_text()), deps)
