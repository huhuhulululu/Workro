"""Run and resume the entry phases under one run-directory lock."""
from __future__ import annotations

import json
import os
import secrets
import shutil
import stat
import sys
import time
from copy import deepcopy
from pathlib import Path

from . import entry_bot_repo, entry_parts, entry_wait, notify, sys_io
from .ledger import Ledger

# Unreadable notify.json must not look like success; sweep treats this like needs-resend.
_NOTIFY_UNREADABLE_RECORD = {"outcome": "unknown", "unanswered": 0}
_NOTIFY_VALID_OUTCOMES = frozenset({"sent", "unknown", "failed", "no_origin", "same_session"})

GO_REPOS = ("huhuhulululu/Workro",)
PHASE_ORDER = ("handoff", "split", "drive", "ship")
PINNED_VERIFY = ("PYTHONPATH=src python3 -B -m unittest tests.test_boundary", "python3 scripts/leak_scan.py")
RESULT_KEYS = {"phase", "status", "reason", "next_command", "updates"}
_RISKS = ("small", "normal", "high")


class PhaseRefused(Exception):
    def __init__(self, reason, next_command=""):
        super().__init__(reason)
        self.reason, self.next_command = reason, next_command


def exit_code(result):
    return {"done": 0, "waiting": 20}.get(result["status"], 1)


def _write_json(path, document):
    sys_io.atomic_write_text(
        path,
        json.dumps(document, sort_keys=True),
        mode=0o600,
        dir_fsync=True,
        mkdir=False,
    )


def _read_specs(plan_dir: Path, names) -> list[dict]:
    specs = []
    for name in names:
        if not isinstance(name, str) or Path(name).name != name or not name.endswith(".json"):
            raise ValueError("invalid spec name")
        path = plan_dir / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("missing spec")
        spec = json.loads(path.read_text(encoding="utf-8"))
        prompt = path.with_suffix(".md")
        if (not isinstance(spec, dict) or spec.get("id") != path.stem or spec.get("task_file") != prompt.name
                or prompt.is_symlink() or not prompt.is_file()):
            raise ValueError("missing task prompt")
        specs.append(dict(spec, task_file=str(prompt.relative_to(plan_dir.parent))))
    if not specs:
        raise ValueError("empty plan")
    return specs


def _spec_deps(spec: dict) -> list[str]:
    deps = []
    for key in ("depends_on", "hard_deps"):
        raw = spec.get(key)
        if not raw:
            continue
        if not isinstance(raw, list):
            raise ValueError(f"invalid {key}")
        for item in raw:
            dep = item.get("id") if isinstance(item, dict) else item
            if not isinstance(dep, str) or not dep.strip():
                raise ValueError(f"invalid {key} entry")
            if dep not in deps:
                deps.append(dep)
    return deps


def _write_wave_specs(run_dir: Path, specs: list[dict], risk_floor: str, existing=(), *, strip_deps: bool = False,
                      pinned: bool = True) -> list[str]:
    floor = _RISKS.index(risk_floor)
    seen = set(existing)
    paths = []
    for spec in specs:
        dest = run_dir / f"{spec['id']}.spec.json"
        if dest.parent != run_dir or str(dest) in seen:
            raise ValueError("invalid spec path")
        own = spec.get("risk")
        risk = risk_floor if own is None else _RISKS[max(floor, _RISKS.index(own))]
        doc = dict(spec, risk=risk)
        if pinned:
            doc["verify"] = list(dict.fromkeys((*PINNED_VERIFY, *spec.get("verify", []))))
        if strip_deps:
            doc.pop("hard_deps", None)
            if "depends_on" in spec or "hard_deps" in spec:
                doc["depends_on"] = []
        _write_json(dest, doc)
        seen.add(str(dest))
        paths.append(str(dest))
    return paths


def _wave_batch_id(journal: dict) -> str:
    wave = journal.get("wave", 1)
    return journal["run"] if wave == 1 else f"{journal['run']}-w{wave}"


def _wave_state_dir(run_dir: Path, wave: int, retry: str) -> str:
    directory = run_dir / f"engine-w{wave}"
    try:
        if directory.is_symlink():
            raise PhaseRefused("entry_state_unavailable", retry)
        directory.mkdir(mode=0o700, exist_ok=True)
        directory.chmod(0o700)
    except OSError as exc:
        raise PhaseRefused("entry_state_unavailable", retry) from exc
    return str(directory)


def _wave_started(journal: dict) -> bool:
    # A refused plan can leave a child directory and handover before any
    # dispatch. Once a worker might be active, resume with its original ledger.
    prefix = _wave_batch_id(journal) + "-"
    return any(event.get("node", "").startswith(prefix)
               and event.get("type") in ("claim", "submit", "unknown_submitted", "dispatch_unknown", "pr_opened")
               for event in Ledger(journal["state_dir"]).read_events())


def _prepare_wave_engine(run_dir: Path, journal: dict, *, deps, phase: str) -> dict:
    updates = {}
    prepare = getattr(deps, "prepare_engine", None)
    if callable(prepare):
        commit, prepared = prepare(run_dir, deepcopy(journal), phase=phase)
        if commit:
            updates.update(engine_commit=commit, engine_prepared=bool(prepared))

    # Old journals could reach drive before switching away from the shared
    # ledger. Read its batch pin first and keep any started children there.
    if (phase == "drive" and journal["wave"] > 1 and Path(journal["state_dir"]) == run_dir / "engine"
            and not _wave_started(journal)):
        updates["state_dir"] = _wave_state_dir(run_dir, journal["wave"], deps.manual_command("resume", journal))

    if any(journal[key] != value for key, value in updates.items()):
        journal.update(updates)
        _write_json(run_dir / "journal.json", journal)
    return updates


def _split(run_dir: Path, journal: dict, *, deps) -> dict:
    engine_updates = _prepare_wave_engine(run_dir, journal, deps=deps, phase="split")
    try:
        base = journal["base_sha"]
        if not base:
            pin = run_dir / "entry-base.json"
            if not pin.exists():
                _write_json(pin, deps.base_sha(journal["repo"]))
            base = json.loads(pin.read_text())
        specs = deps.split(run_dir / journal["goal_file"], journal["repo"], journal["checkout"], base,
                           Path(journal["plan_dir"]), journal["risk"])
        split_via = getattr(deps, "split_via", None) or "model"
        ready, deferred = [], []
        for spec in specs:
            if _spec_deps(spec):
                deferred.append(spec["id"])
            else:
                ready.append(spec)
        if not ready and deferred:
            raise PhaseRefused("deferred_unstartable")
        if len(specs) > 1 and getattr(deps, "parts_as_runs", False):
            parts = {spec["id"]: entry_parts.run_id(journal["run"], spec["id"]) for spec in specs}
            return dict(phase="split", status="done", reason="", next_command="",
                        updates=dict(base_sha=base, parts=parts, split_via=split_via, **engine_updates))
        paths = _write_wave_specs(run_dir, ready, journal["risk"], pinned=journal["repo"] in GO_REPOS)
        return dict(phase="split", status="done", reason="queued_after_merge" if deferred else "", next_command="",
                    updates=dict(base_sha=base, specs=paths, wave_specs=paths, deferred=deferred,
                                 split_via=split_via, **engine_updates))
    except PhaseRefused as exc:
        return dict(phase="split", status="refused", reason=exc.reason, next_command=exc.next_command,
                    updates=dict(engine_updates))
    except Exception as exc:
        return dict(_refused("split", type(exc).__name__), updates=dict(engine_updates))


def _drive(run_dir: Path, journal: dict, *, deps) -> dict:
    engine_updates = _prepare_wave_engine(run_dir, journal, deps=deps, phase="drive")
    drive_updates = dict(base_sha=journal["base_sha"], **engine_updates)
    wave_specs = list(journal["wave_specs"] if journal.get("wave_specs") is not None else journal["specs"])
    try:
        children = deps.drive(_wave_batch_id(journal), wave_specs, journal)
    except PhaseRefused as exc:
        return dict(phase="drive", status="refused", reason=exc.reason, next_command=exc.next_command,
                    updates=dict(drive_updates))
    except Exception as exc:
        return dict(_refused("drive", type(exc).__name__), updates=dict(drive_updates))
    if isinstance(children, dict):
        if isinstance(children.get("updates"), dict):
            children = dict(children, updates={**drive_updates, **children["updates"]})
        return children
    if len(children) != len(wave_specs) or any(not child.get("pr") for child in children):
        return dict(phase="drive", status="refused", reason="missing_pr",
                    next_command=deps.manual_command("resume", journal), updates=dict(drive_updates))
    stamped = [
        child if child.get("engine_state_dir") else dict(child, engine_state_dir=journal["state_dir"])
        for child in children
    ]
    prior = [child for child in journal["children"] if child.get("spec") not in set(wave_specs)]
    return dict(phase="drive", status="done", reason="", next_command="",
                updates=dict(children=[*prior, *stamped], phase="ship", **drive_updates))


def _next_wave(run_dir: Path, journal: dict, *, deps) -> dict:
    retry = deps.manual_command("resume", journal)
    _, refusal = entry_bot_repo.decide(journal["repo"])
    if refusal:
        raise PhaseRefused(refusal, retry)
    merges = journal["merges"]
    if any(str(child.get("pr")) not in merges for child in journal["children"]):
        raise PhaseRefused("missing_merge", retry)
    merged_tasks = {child.get("task") or Path(child["spec"]).stem.removesuffix(".spec") for child in journal["children"]}
    merged_commits = list(dict.fromkeys(merges[str(child["pr"])] for child in journal["children"]))
    reader = getattr(deps, "read_specs", _read_specs)
    try:
        deferred_specs = reader(Path(journal["plan_dir"]), [f"{name}.json" for name in journal["deferred"]])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise PhaseRefused("plan_dir_incomplete", retry) from exc
    ready, remaining = [], []
    for spec in deferred_specs:
        try:
            task_deps = _spec_deps(spec)
        except ValueError as exc:
            raise PhaseRefused("plan_dir_incomplete", retry) from exc
        if all(dep in merged_tasks for dep in task_deps):
            ready.append(spec)
        else:
            remaining.append(spec["id"])
    if not ready:
        raise PhaseRefused("deferred_unstartable")
    new_base = deps.base_sha(journal["repo"])
    contains = getattr(deps, "base_contains", None)
    if merged_commits and (not callable(contains) or not contains(journal["repo"], new_base, merged_commits)):
        raise PhaseRefused("base_missing_merge", retry)
    try:
        wave_specs = _write_wave_specs(run_dir, ready, journal["risk"], journal["specs"], strip_deps=True,
                                       pinned=journal["repo"] in GO_REPOS)
    except (OSError, ValueError) as exc:
        raise PhaseRefused("plan_dir_incomplete", retry) from exc
    next_wave = journal.get("wave", 1) + 1
    resolve_commit = getattr(deps, "engine_commit", None)
    next_commit = resolve_commit(deepcopy(journal)) if callable(resolve_commit) else ""
    next_state_dir = _wave_state_dir(run_dir, next_wave, retry)
    return dict(base_sha=new_base, wave=next_wave, wave_specs=wave_specs,
                specs=[*journal["specs"], *wave_specs], deferred=remaining,
                state_dir=next_state_dir, engine_commit=next_commit, engine_prepared=False,
                phase="drive", status="running",
                reason="queued_after_merge" if remaining else "", next_command="")


def _refused(phase, reason):
    return dict(phase=phase, status="refused", reason=reason, next_command="", updates={})


def _check_drive_policy(journal, deps):
    _, refusal = entry_bot_repo.decide(journal["repo"])
    if refusal:
        raise PhaseRefused(refusal, deps.manual_command("resume", journal))


class _HeldNotify:
    """Pass deps to the ship phase, but keep its message until the outcome of the wave is known."""

    def __init__(self, deps, known_stop):
        self._deps, self.known_stop, self.message = deps, known_stop, None

    def __getattr__(self, name):
        return getattr(self._deps, name)

    def notify(self, run_dir, fields, origin, message_type):
        self.message = (run_dir, fields, origin, message_type)


def _read_notify_record(path: Path):
    if not os.path.lexists(path):
        return None
    if os.path.islink(path):
        return None
    try:
        st = os.lstat(path)
    except OSError:
        return dict(_NOTIFY_UNREADABLE_RECORD)
    if not stat.S_ISREG(st.st_mode):
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return dict(_NOTIFY_UNREADABLE_RECORD)
    if not isinstance(data, dict):
        return dict(_NOTIFY_UNREADABLE_RECORD)
    outcome = data.get("outcome")
    if not (isinstance(outcome, str) and outcome in _NOTIFY_VALID_OUTCOMES):
        return dict(_NOTIFY_UNREADABLE_RECORD)
    return data


def outcome(journal, result):
    """Say what a finished run leaves behind, or return None. It reads only what the run recorded."""
    if (result.get("phase"), result.get("status")) != ("ship", "done"):
        return None
    if journal.get("parts"):
        told = journal.get("parts_told") or {}
        rows = [told.get(name) or {} for name in journal["parts"]]
        merged, reasons = [row.get("note") == "landed" for row in rows], [row.get("reason") for row in rows]
    else:
        merges = journal.get("merges") or {}
        merged = [str(child.get("pr")) in merges for child in journal.get("children") or []]
        reasons = [result.get("reason")]
    if not merged:
        return None
    if not all(merged):
        return "handed in, NOT merged: the bot of this repository must check and merge the open pull requests"
    return "live" if all(reason == "ok" for reason in reasons) else "merged, not deployed by this run"


def _with_outcome(fields, journal, result):
    text = outcome(journal, result)
    return dict(fields, outcome=text) if text else fields


def _report_fields(journal, result):
    state = "succeeded" if result["status"] == "done" else result["status"]
    fields = dict(phase=result["phase"], state=state, reason=result["reason"], repo=journal["repo"],
                  resume_command=result["next_command"] or None)
    children = journal.get("children") or []
    if journal.get("parts"):
        try:
            children = entry_parts.children(journal, for_report=True)
        except Exception:
            # A report that cannot name every part must not mark held reports sent.
            fields["next_step"] = None
    if children:
        child = children[-1]
        if child.get("pr") is not None:
            fields["pr"] = child["pr"]
        if child.get("head"):
            fields["head"] = child["head"]
        merge = (journal.get("merges") or {}).get(str(child["pr"]))
        if merge:
            fields["merge_commit"] = merge
    hosts = journal.get("hosts") or []
    if hosts:
        fields["hosts"] = [
            dict(label=host["name"], commit=host["commit"], drift=int(host["drift"]),
                 release_hash=host.get("release_sha256") or host.get("release_hash") or "unknown")
            for host in hosts if isinstance(host, dict)
        ]
    try:
        if journal.get("parts"):
            fields["next_step"] = entry_parts.summary(journal)
        else:
            entry_bot_repo.add_links(fields, journal["repo"], children)
    except Exception:
        pass
    return _with_outcome(fields, journal, result)


def _retry_failed_notify(run_dir, journal, result, deps):
    record = _read_notify_record(run_dir / "notify.json")
    origin = journal.get("origin")
    if not record or record.get("outcome") != "failed" or origin == notify.origin_from_env():
        return
    _send(deps, run_dir, _report_fields(journal, result), origin, "handoff")


def _plain(reason):
    """The report requires a reason, so keep the printable part of one that it would refuse."""
    text = notify._CTRL_RE.sub(" ", str(reason or "")).encode("utf-8", "replace").decode("utf-8")
    return text.strip() or "unspecified"


def _send(deps, run_dir, fields, origin, message_type="handoff"):
    """Send one report to the origin and return its fields. No failure here may change the outcome of the run."""
    try:
        send = getattr(deps, "notify", None)
        if not callable(send):
            return
        fields = dict(fields, reason=_plain(fields["reason"]))
        for key in ("resume_command", "next_step"):
            try:
                if fields.get(key) is not None:
                    notify._check_str(fields[key], key).encode("utf-8")
            except ValueError:
                del fields[key]
        send(run_dir, fields, origin, message_type)
        return fields
    except Exception:
        pass


def _announce_run(deps, run):
    """Tell the caller the run id as soon as the run can be resumed."""
    announce = getattr(deps, "announce_run", None)
    if callable(announce):
        announce(run)


def _tell(run_dir, journal, result, deps):
    # After a handoff the run goes on in another session, so that is not an end.
    if journal.get("parts"):
        fields = _send(deps, run_dir, _report_fields(journal, result), journal.get("origin"))
        try:
            entry_parts.mark_told(run_dir, journal, fields)
        except entry_wait._READ_ERRORS:
            pass  # The next scan tells the parts themselves.
    elif (result["phase"], result["status"]) != ("handoff", "waiting"):
        state = "succeeded" if result["status"] == "done" else result["status"]
        fields = dict(phase=result["phase"], state=state, reason=result["reason"], repo=journal["repo"],
                      resume_command=result["next_command"] or None)
        _send(deps, run_dir, _with_outcome(fields, journal, result), journal.get("origin"))
    return result


def _delete_copies(run_dir):
    """Delete the private repository copies of a done run. No failure here may change the outcome of the run."""
    from . import entry_sweep  # entry_sweep imports this module.
    try:
        for engine in entry_sweep._engines(run_dir):
            if engine.is_symlink():
                continue
            copies = engine / "clean-repos"
            try:
                mode = copies.lstat().st_mode
            except FileNotFoundError:
                continue
            # Some versions of rmtree open the target before rejecting a symlink.
            if not stat.S_ISDIR(mode):
                raise OSError("clean-repos must be a directory")
            shutil.rmtree(copies)
    except (OSError, RecursionError) as exc:  # Deep Git refs can exhaust rmtree's recursion limit.
        try:
            print(f"workro go: could not delete the repository copies of {run_dir.name} ({type(exc).__name__})", file=sys.stderr)
        except (OSError, ValueError):
            pass


def _run(run_dir, journal, deps, *, known_stop=None):
    path = run_dir / "journal.json"
    receipt = run_dir / "entry-ship-result.json"
    if journal["phase"] == "ship" and journal["status"] == "done":
        if receipt.exists():
            result = json.loads(receipt.read_text())
        else:
            result = {key: journal[key] for key in RESULT_KEYS - {"updates"}} | {"updates": {}}
        _retry_failed_notify(run_dir, journal, result, deps)
        _delete_copies(run_dir)
        return result
    journal.setdefault("wave", 1)
    journal.setdefault("wave_specs", list(journal.get("specs", [])))
    journal.setdefault("engine_commit", "")
    journal.setdefault("engine_prepared", False)
    journal.setdefault("split_via", "")
    # Resolve legacy children against the journal that still names their ledger.
    for child in journal["children"]:
        child.setdefault("engine_state_dir", journal["state_dir"])
    checkpoint = getattr(deps, "checkpoint", None)
    while True:
        name = journal["phase"]
        phase = {"split": _split, "drive": _drive}.get(name) or getattr(deps, "phases", {}).get(name)
        if journal.get("parts"):
            phase = {"drive": entry_parts.follow, "ship": entry_parts.finish}.get(name, phase)
        phase_deps = _HeldNotify(deps, known_stop) if name == "ship" else deps
        try:
            before_phase = getattr(deps, "before_phase", None)
            if callable(before_phase):
                before_phase()
            if name == "drive":
                _check_drive_policy(journal, deps)
            # Only the parts have files to wait for. After a registry timeout the order has no wave to recheck.
            result = None if journal.get("parts") else entry_wait.before_phase(
                run_dir, journal, deps=deps, save=_write_json, known_stop=known_stop)
            if name == "handoff" and "started_at" not in journal:
                # Assign the order only once peers can find the engine. A run that
                # died earlier gets a new time here on resume. A later phase without
                # the key is an old journal and keeps the time of its goal file.
                journal["started_at"] = getattr(deps, "clock", time.time)()
                _write_json(path, journal)
            work_journal = deepcopy(journal)
            if result is None:
                if callable(before_phase):
                    before_phase()
                if name == "drive":
                    _check_drive_policy(work_journal, deps)
                if not callable(phase):
                    result = dict(phase=name, status="waiting", reason="phase_not_installed",
                                  next_command=deps.manual_command(name, work_journal), updates={})
                else:
                    result = phase(run_dir, work_journal, deps=phase_deps)
        except PhaseRefused as exc:
            result = dict(phase=name, status="refused", reason=exc.reason, next_command=exc.next_command, updates={})
        except Exception as exc:
            result = _refused(name, type(exc).__name__)
        if checkpoint:
            checkpoint("after_result", phase=name, result=result, journal=dict(journal))
        if not (isinstance(result, dict) and result.keys() == RESULT_KEYS and result["phase"] == name
                and result["status"] in ("done", "waiting", "refused") and isinstance(result["updates"], dict)
                and result["updates"].keys() <= (journal.keys() | {"parts", "parts_told"}) - {"auto_resume"}):
            return _tell(run_dir, journal, _refused(name, "invalid_phase_result"), deps)
        phase_result = result
        journal.update(result["updates"])
        journal.update((key, result[key]) for key in ("status", "reason", "next_command"))
        advance = result["status"] == "done" and name != "ship"
        if name == "ship" and result["status"] == "done" and journal["deferred"]:
            try:
                wave_updates = _next_wave(run_dir, deepcopy(journal), deps=deps)
            except PhaseRefused as exc:
                result = dict(phase=name, status="refused", reason=exc.reason, next_command=exc.next_command, updates={})
                journal.update((key, result[key]) for key in ("status", "reason", "next_command"))
            except Exception as exc:
                result = _refused(name, type(exc).__name__)
                journal.update((key, result[key]) for key in ("status", "reason", "next_command"))
            else:
                journal.update(wave_updates)
                advance = True
        elif advance:
            journal["phase"] = PHASE_ORDER[PHASE_ORDER.index(name) + 1]
            # The next phase has yet to finish, even if its driver dies before its first write.
            journal["status"] = "running"
        # A refused next wave replaces the ship result. Sending both would repeat both on every resume.
        told = name == "ship" and phase_deps.message is not None and result is phase_result
        if told and not advance:
            # Before the journal write: a resume of a finished run only replays the receipt.
            directory, fields, origin, message_type = phase_deps.message
            _send(deps, directory, _with_outcome(fields, journal, result), origin, message_type)
        elif told and advance:
            try:
                notify.write_report(run_dir, _report_fields(journal, phase_result))
            except Exception:
                pass
        elif journal.get("parts") and not advance:
            # parts_told already holds this news, so a death after the write would lose the report.
            _tell(run_dir, journal, result, deps)
            told = True
        try:
            if name == "ship" and result["status"] == "done" and not advance:
                # The journal commits completion. Ignore any receipt until that write succeeds.
                _write_json(receipt, result)
            _write_json(path, journal)
        except OSError:
            failure = dict(_refused(name, "entry_state_unavailable"), next_command=deps.manual_command("resume", journal))
            return failure if told and journal.get("parts") else _tell(run_dir, journal, failure, deps)
        if checkpoint:
            checkpoint("after_write", phase=name, journal=dict(journal))
        if not advance:
            if not told:
                _tell(run_dir, journal, result, deps)
            if name == "ship" and result["status"] == "done":
                _delete_copies(run_dir)
            return result


def _new_folder(run_dir, goal: bytes, *, repo, checkout, origin, risk, phase="handoff", **extra) -> dict:
    """Make the folder of a new run and return its first journal. The caller holds the run lock and writes it."""
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    for subdir in ("plan", "engine"):
        (run_dir / subdir).mkdir(mode=0o700, exist_ok=True)
    path = run_dir / "goal.md"
    path.write_bytes(goal)
    path.chmod(0o600)
    return dict(run=run_dir.name, repo=repo, checkout=checkout, base_sha="", risk=risk, goal_file=path.name, origin=origin,
                phase=phase, status="running", reason="", next_command="", auto_resume=True,
                state_dir=str(run_dir / "engine"), plan_dir=str(run_dir / "plan"), specs=[], wave=1, wave_specs=[],
                deferred=[], children=[], merges={}, hosts=[], engine_commit="", engine_prepared=False,
                split_via="", **extra)


def start(requirement, repo, *, risk, state_root, deps) -> dict:
    _, refusal = entry_bot_repo.decide(repo)
    if refusal:
        return _refused("handoff", refusal)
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
        journal = _new_folder(run_dir, requirement.encode("utf-8"), repo=repo, checkout=checkout, origin=origin, risk=risk)
        try:
            # No started_at yet: _run sets it after the state directory is announced.
            _write_json(run_dir / "journal.json", journal)
            # Keep a destination for a warning even if the journal later becomes unreadable.
            _write_json(run_dir / "origin.json", dict(repo=repo, origin=origin, auto_resume=True))
        except OSError:
            return _tell(run_dir, journal, _refused("handoff", "entry_state_unavailable"), deps)
        _announce_run(deps, run)
        return _run(run_dir, journal, deps)


def resume(run, *, state_root, deps, auto_repo=None, part=False) -> dict:
    if not run or Path(run).name != run or run == "..":
        return _refused("handoff", "invalid_run")
    run_dir = Path(state_root).resolve() / "entry" / run
    lock = deps.lock(run_dir)
    if getattr(lock, "refusal", None) is not None:
        return lock.refusal
    with lock:
        known_stop = deps.known_stop = entry_wait.stop_time(run_dir)
        journal = json.loads((run_dir / "journal.json").read_text())
        _announce_run(deps, run)
        if hasattr(deps, "_bind"):
            deps._bind(journal)
        if part:
            def check_stop(*_):
                if entry_parts.stopped(run_dir):
                    raise PhaseRefused("stop_requested", deps.manual_command("resume", journal))

            deps.before_phase = deps.on_wait = check_stop
        elif auto_repo is None and entry_parts.stopped(run_dir):
            print(f"workro go: {run} has a stop file. Automatic resumes are disabled.", file=sys.stderr)
        _, refusal = entry_bot_repo.decide(journal["repo"])
        if refusal:
            return dict(_refused(journal["phase"], refusal), next_command=deps.manual_command("resume", journal))
        if auto_repo is not None:
            from . import entry_sweep
            return entry_sweep.resume_locked(run_dir, journal, deps, auto_repo)
        markers = [run_dir / name for name in ("stuck", "sweep-notified")]
        if journal["status"] != "done" and any(marker.exists() for marker in markers):
            # The record of the old end would make an equal new warning a repeat. It goes first, in case of a kill.
            (run_dir / "notify.json").unlink(missing_ok=True)
        for marker in markers:
            marker.unlink(missing_ok=True)
        return _run(run_dir, journal, deps, known_stop=known_stop)
