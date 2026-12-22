from __future__ import annotations

import json, os, secrets, time
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, MutableMapping

GO_REPOS = ("huhuhulululu/Workro",)
PHASE_ORDER = ("handoff", "split", "drive", "ship")
PINNED_VERIFY = ("PYTHONPATH=src python3 -B -m unittest tests.test_boundary", "python3 scripts/leak_scan.py")
_RK = frozenset({"phase", "status", "reason", "next_command", "updates"})
_ST = frozenset({"done", "waiting", "refused"})

def exit_code(r: Mapping[str, Any]) -> int:
    return { "done": 0, "waiting": 20}.get(r.get("status"), 1)

def _aw(path: Path, doc: Mapping[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{time.time_ns()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    body = (json.dumps(doc, sort_keys=True) + "\n").encode("utf-8")
    try:
        with os.fdopen(fd, "wb") as fh:
            fd = -1; fh.write(body); fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if fd >= 0: os.close(fd)
        try: os.unlink(tmp)
        except OSError: pass
        raise

def _chk(deps: Any, stage: str, **kw: Any) -> None:
    fn = getattr(deps, "checkpoint", None)
    if fn: fn(stage, **kw)

def _fn(name: str, deps: Any) -> Callable[..., Dict[str, Any]] | None:
    if name in ("split", "drive"): return {"split": _split, "drive": _drive}[name]
    ph = getattr(deps, "phases", None) or {}
    f = ph.get(name) if isinstance(ph, Mapping) else None
    return f if callable(f) else None

def _pin(spec: MutableMapping[str, Any]) -> None:
    v = spec.get("verify"); v = v if isinstance(v, list) else []
    seen, out = set(), []
    for c in (*PINNED_VERIFY, *v):
        if isinstance(c, str) and c not in seen: seen.add(c); out.append(c)
    spec["verify"] = out

def _split(run_dir: Path, journal: MutableMapping[str, Any], *, deps: Any) -> Dict[str, Any]:
    up: Dict[str, Any] = {}
    base = journal.get("base_sha") or ""
    if not base: base = deps.base_sha(journal["repo"]); up["base_sha"] = base
    specs_in = deps.split(run_dir / journal["goal_file"], journal["repo"], journal["checkout"], base, Path(journal["plan_dir"]), journal["risk"])
    wave, defer = [], []
    for s in specs_in:
        if not isinstance(s, Mapping): continue
        if s.get("depends_on"): defer.append(str(s.get("id", ""))); continue
        wave.append(s)
    paths = []
    for s in wave:
        adj = dict(s); _pin(adj)
        dest = run_dir / f"{adj.get('id', 'task')}.spec.json"
        _aw(dest, adj); paths.append(str(dest.resolve()))
    up["specs"], up["deferred"] = paths, [x for x in defer if x]
    return {"phase": "split", "status": "done", "reason": "queued_after_merge" if up["deferred"] else "", "next_command": "", "updates": up}

def _drive(run_dir: Path, journal: MutableMapping[str, Any], *, deps: Any) -> Dict[str, Any]:
    kids = deps.drive(journal["run"], journal["specs"], journal)
    return {"phase": "drive", "status": "waiting", "reason": "awaiting_ship", "next_command": deps.manual_command("resume", journal),
            "updates": {"children": kids, "phase": "ship"}}

def _ok(res: Any) -> bool:
    return isinstance(res, Mapping) and set(res) == _RK and res["status"] in _ST and isinstance(res["updates"], Mapping)

def _next(journal: MutableMapping[str, Any]) -> None:
    i = PHASE_ORDER.index(journal["phase"])
    if i + 1 < len(PHASE_ORDER): journal["phase"] = PHASE_ORDER[i + 1]

def _run(run_dir: Path, journal: MutableMapping[str, Any], deps: Any) -> Dict[str, Any]:
    jp = run_dir / "journal.json"
    while True:
        name = journal["phase"]; fn = _fn(name, deps)
        if fn is None:
            cmd = deps.manual_command(name, journal)
            out = {"phase": name, "status": "waiting", "reason": "phase_not_installed", "next_command": cmd, "updates": {}}
            journal.update(status="waiting", reason="phase_not_installed", next_command=cmd)
            _aw(jp, journal); return out
        try: res = fn(run_dir, journal, deps=deps)
        except Exception as e:
            journal.update(status="refused", reason=type(e).__name__, next_command="")
            _aw(jp, journal); return {"phase": name, "status": "refused", "reason": type(e).__name__, "next_command": "", "updates": {}}
        _chk(deps, "after_result", phase=name, result=res, journal=dict(journal))
        if not _ok(res): return {"phase": name, "status": "refused", "reason": "invalid_phase_result", "next_command": "", "updates": {}}
        if res["status"] == "done":
            journal.update(res["updates"]); journal["status"], journal["reason"], journal["next_command"] = "done", res["reason"], res["next_command"]; _next(journal)
            _aw(jp, journal); _chk(deps, "after_write", phase=name, journal=dict(journal)); continue
        journal.update(res["updates"]); journal.update(phase=res["updates"].get("phase", journal["phase"]), status=res["status"], reason=res["reason"], next_command=res["next_command"])
        _aw(jp, journal); _chk(deps, "after_write", phase=name, journal=dict(journal)); return dict(res)

def _refused(reason: str, phase: str = "handoff") -> Dict[str, Any]:
    return {"phase": phase, "status": "refused", "reason": reason, "next_command": "", "updates": {}}

def _boot(run: str, repo: str, risk: str, run_dir: Path) -> Dict[str, Any]:
    return {"run": run, "repo": repo, "checkout": "", "base_sha": "", "risk": risk, "goal_file": "goal.md", "origin": None,
            "phase": "handoff", "status": "running", "reason": "", "next_command": "",
            "state_dir": str((run_dir / "engine").resolve()), "plan_dir": str((run_dir / "plan").resolve()),
            "specs": [], "deferred": [], "children": [], "merges": {}, "hosts": []}

def start(requirement: str, repo: str, *, risk: str, state_root: os.PathLike[str] | str, deps: Any) -> Dict[str, Any]:
    if repo not in GO_REPOS: return _refused("repo_not_enabled")
    run = secrets.token_hex(8); run_dir = Path(state_root).resolve() / "entry" / run
    lock = deps.lock(run_dir); ref = getattr(lock, "refusal", None)
    if ref is not None: return ref
    with lock:
        run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (run_dir / "plan").mkdir(mode=0o700, exist_ok=True); (run_dir / "engine").mkdir(mode=0o700, exist_ok=True)
        gp = run_dir / "goal.md"; gp.write_text(requirement, encoding="utf-8"); gp.chmod(0o600)
        journal = _boot(run, repo, risk, run_dir); _aw(run_dir / "journal.json", journal); return _run(run_dir, journal, deps)

def resume(run: str, *, state_root: os.PathLike[str] | str, deps: Any) -> Dict[str, Any]:
    run_dir = Path(state_root).resolve() / "entry" / run
    lock = deps.lock(run_dir); ref = getattr(lock, "refusal", None)
    if ref is not None: return ref
    with lock:
        journal = json.loads((run_dir / "journal.json").read_text(encoding="utf-8"))
        return _run(run_dir, journal, deps)